"""Credit pooling regressions: CSV -> writer -> repository -> recommendations.

All data is synthetic. Kiro marks shared-pool users with Subscription_Tier
``POOLING`` and Usage_Limit ``999999`` (no individual limit); an absent
Usage_Limit is unknown, not zero.
"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

from backend.handlers.recommendation_handler import handle_get_recommendations
from backend.handlers.usage_handler import handle_usage
from backend.repository.analytics_repository import AnalyticsRepository
from etl.csv_schema_validator import validate_schema
from etl.normalizer import normalize_records
from etl.processors.csv_processor import process_csv
from etl.writer_handler import _write_activity_record
from shared.analytics_writer import AnalyticsWriter
from shared.structured_logger import StructuredLogger

TABLE_NAME = "Analytics_Table"
HEADER = (
    "Date,UserId,Client_Type,Chat_Conversations,Credits_Used,Overage_Cap,"
    "Overage_Credits_Used,Overage_Enabled,ProfileId,Subscription_Tier,"
    "Total_Messages,Usage_Limit"
)
LEGACY_HEADER = HEADER.rsplit(",", 2)[0].replace(",Overage_Enabled", "") + ",Total_Messages"


def _row(date, user, credits, tier, overage="true", limit="", client="KIRO_IDE", profile="arn:p"):
    return f"{date},{user},{client},1,{credits},0,0,{overage},{profile},{tier},5,{limit}"


@pytest.fixture
def env():
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
        dynamodb.create_table(
            TableName=TABLE_NAME,
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="test-data-bucket")
        writer = AnalyticsWriter(TABLE_NAME, "test-data-bucket", dynamodb_resource=dynamodb, s3_client=s3)
        yield dynamodb, writer


def _ingest(writer, header, rows):
    # The ETL hands records to the writer as JSON, so round-trip like it does.
    records = json.loads(json.dumps(process_csv("\n".join([header, *rows]), "new", {})))
    for rec in records:
        _write_activity_record(writer, rec, StructuredLogger("test"))


def _ssm():
    ssm = MagicMock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": json.dumps({
        "tiers": {
            "PRO": {"monthlyPrice": 20, "includedCredits": 1000},
            "PRO_PLUS": {"monthlyPrice": 40, "includedCredits": 2000},
            "POWER": {"monthlyPrice": 200, "includedCredits": 10000},
        },
        "overagePricePerCredit": 0.04,
    })}}
    ssm.exceptions.ParameterNotFound = type("ParameterNotFound", (Exception,), {})
    return ssm


class TestNormalizer:
    def test_usage_limit_999999_is_preserved(self):
        rec = normalize_records([{"Usage_Limit": "999999", "Subscription_Tier": "POOLING"}])[0]
        assert rec.usageLimit == 999999.0

    @pytest.mark.parametrize("raw", [{}, {"Usage_Limit": ""}, {"Usage_Limit": "n/a"}, {"Usage_Limit": "nan"}])
    def test_absent_or_invalid_usage_limit_is_unknown_not_zero(self, raw):
        assert normalize_records([raw])[0].usageLimit is None

    def test_overage_reported_flag(self):
        assert normalize_records([{"Overage_Enabled": "false"}])[0].overageReported is True
        assert normalize_records([{}])[0].overageReported is False

    def test_usage_limit_is_a_known_column(self):
        headers = HEADER.split(",")
        assert validate_schema(headers, "user_report").warnings == []

    def test_processor_omits_unreported_fields(self):
        rec = process_csv(LEGACY_HEADER + "\n2026-04-01,u,KIRO_IDE,1,5,0,0,arn:p,PRO,5", "new", {})[0]
        assert "usageLimit" not in rec and "overageEnabled" not in rec


class TestWriterPersistence:
    def test_per_day_attributes_set_only_when_reported(self, env):
        dynamodb, writer = env
        _ingest(writer, HEADER, [_row("2026-04-01", "u", 5, "POOLING", "false", "999999")])
        _ingest(writer, LEGACY_HEADER, ["2026-04-02,u,KIRO_IDE,1,5,0,0,arn:p,PRO,5"])
        t = dynamodb.Table(TABLE_NAME)
        d1 = t.get_item(Key={"PK": "USER#u", "SK": "STATS#DAILY#2026-04-01"})["Item"]
        d2 = t.get_item(Key={"PK": "USER#u", "SK": "STATS#DAILY#2026-04-02"})["Item"]
        assert d1["overageEnabled"] is False and int(d1["usageLimit"]) == 999999
        assert "overageEnabled" not in d2 and "usageLimit" not in d2


class TestMidMonthMigration:
    ROWS = (
        [_row(f"2026-04-{d:02d}", "mig", 100, "PRO_PLUS", "true") for d in range(1, 11)]
        + [_row(f"2026-04-{d:02d}", "mig", 50, "POOLING", "false", "999999") for d in range(11, 16)]
    )

    def test_each_credit_counted_once_and_split_by_day(self, env):
        dynamodb, writer = env
        _ingest(writer, HEADER, self.ROWS)
        res = AnalyticsRepository(TABLE_NAME, dynamodb_resource=dynamodb).scan_user_stats(
            start_date="2026-04-01", end_date="2026-04-30"
        )
        u = res["users"][0]
        assert u["totalCredits"] == 1250
        assert u["pooledCredits"] == 250 and u["individualCredits"] == 1000
        assert u["pooledCredits"] + u["individualCredits"] == u["totalCredits"]
        assert (u["pooledDaysActive"], u["individualDaysActive"]) == (5, 10)
        assert u["subscriptionModel"] == "mixed"
        assert u["subscriptionTier"] == "POOLING"
        assert u["usageLimit"] == 999999 and u["hasIndividualLimit"] is False
        assert res["summary"]["totalPooledCredits"] == 250
        assert res["summary"]["totalIndividualCredits"] == 1000

    def test_window_before_migration_is_individual_only(self, env):
        dynamodb, writer = env
        _ingest(writer, HEADER, self.ROWS)
        u = AnalyticsRepository(TABLE_NAME, dynamodb_resource=dynamodb).scan_user_stats(
            start_date="2026-04-01", end_date="2026-04-10"
        )["users"][0]
        assert u["subscriptionModel"] == "individual" and u["pooledCredits"] == 0
        assert u["usageLimit"] is None and u["hasIndividualLimit"] is None

    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_migrated_user_gets_no_individual_recommendation_or_idle_flag(self, env):
        dynamodb, writer = env
        _ingest(writer, HEADER, self.ROWS)
        resp = handle_get_recommendations(
            {"startDate": "2026-04-01", "endDate": "2026-04-30"},
            dynamodb_resource=dynamodb, ssm_client=_ssm(),
        )
        assert resp["recommendations"] == []
        assert resp["inactiveSubscribers"] == []
        assert resp["pooling"]["pooledUsersExcluded"] == 1

    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_usage_api_reports_observed_split_without_balance_fields(self, env):
        dynamodb, writer = env
        _ingest(writer, HEADER, self.ROWS)
        resp = handle_usage(
            {"startDate": "2026-04-01", "endDate": "2026-04-30"}, dynamodb_resource=dynamodb
        )
        user = resp["users"][0]
        assert user["pooledCredits"] == 250 and user["individualCredits"] == 1000
        text = json.dumps(resp).lower()
        for invented in ("balance", "seat", "forecast", "projected"):
            assert invented not in text

    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_single_user_usage_matches_scan(self, env):
        dynamodb, writer = env
        _ingest(writer, HEADER, self.ROWS)
        resp = handle_usage(
            {"userId": "mig", "startDate": "2026-04-01", "endDate": "2026-04-30"},
            dynamodb_resource=dynamodb,
        )
        user = resp["users"][0]
        assert (user["pooledCredits"], user["individualCredits"]) == (250, 1000)
        assert user["subscriptionModel"] == "mixed" and user["hasIndividualLimit"] is False
        assert resp["summary"]["totalPooledCredits"] == 250


class TestIndividualRecommendations:
    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_real_overage_enabled_and_legacy_fallback(self, env):
        dynamodb, writer = env
        heavy = 100  # 100/day * 30 = 3000 projected vs 1000 included on PRO
        days = [f"2026-04-{d:02d}" for d in range(1, 11)]
        _ingest(writer, HEADER, [_row(d, "on", heavy, "PRO", "true") for d in days])
        _ingest(writer, HEADER, [_row(d, "off", heavy, "PRO", "false") for d in days])
        # Pre-pooling rows: no Overage_Enabled / Usage_Limit stored.
        _ingest(writer, LEGACY_HEADER, [
            f"{d},legacy,KIRO_IDE,1,{heavy},0,0,arn:p,PRO,5" for d in days
        ])
        resp = handle_get_recommendations(
            {"startDate": "2026-04-01", "endDate": "2026-04-30"},
            dynamodb_resource=dynamodb, ssm_client=_ssm(),
        )
        recommended = {r["userId"] for r in resp["recommendations"]}
        assert recommended == {"on", "legacy"}

    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_pool_days_do_not_dilute_or_inflate_individual_projection(self, env):
        dynamodb, writer = env
        # Individual days first, then pooled days; user is back on PRO today.
        rows = (
            [_row(f"2026-04-{d:02d}", "back", 100, "PRO", "true") for d in range(1, 6)]
            + [_row(f"2026-04-{d:02d}", "back", 900, "POOLING", "false", "999999") for d in range(6, 11)]
            + [_row("2026-04-11", "back", 100, "PRO", "true")]
        )
        _ingest(writer, HEADER, rows)
        resp = handle_get_recommendations(
            {"startDate": "2026-04-01", "endDate": "2026-04-30"},
            dynamodb_resource=dynamodb, ssm_client=_ssm(),
        )
        rec = resp["recommendations"][0]
        # 600 individual credits over 6 individual days -> 100/day -> 3000/month.
        assert rec["projectedMonthlyUsage"] == pytest.approx(3000)


PERIOD = {"startDate": "2026-04-01", "endDate": "2026-04-30"}


def _scan_user(dynamodb):
    return AnalyticsRepository(TABLE_NAME, dynamodb_resource=dynamodb).scan_user_stats(
        start_date="2026-04-01", end_date="2026-04-30"
    )["users"][0]


class TestSameDayRowsKeepTheirOwnModel:
    """One user/day written by several rows (clients/profiles) in any order."""

    PRO = _row("2026-04-01", "m", 100, "PRO", "true", "1000", client="KIRO_IDE", profile="arn:a")
    POOL = _row("2026-04-01", "m", 40, "POOLING", "false", "999999", client="KIRO_CLI", profile="arn:b")

    @pytest.mark.parametrize("order", [("PRO", "POOL"), ("POOL", "PRO")])
    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_100_individual_and_40_pooled_in_any_order(self, env, order):
        dynamodb, writer = env
        for name in order:  # separate files, as the ETL receives them
            _ingest(writer, HEADER, [getattr(self, name)])
        u = _scan_user(dynamodb)
        assert (u["pooledCredits"], u["individualCredits"], u["totalCredits"]) == (40, 100, 140)
        assert (u["pooledDaysActive"], u["individualDaysActive"]) == (1, 1)
        assert u["subscriptionModel"] == "mixed"
        # The persisted day mixes models: tier/limit/overage are unknown, not guessed.
        assert u["subscriptionTier"] == "" and u["planAmbiguous"] is True
        assert u["usageLimit"] is None and u["hasIndividualLimit"] is None
        assert u["overageEnabled"] is None
        # Same answer through the API list and the single-user API.
        api = handle_usage(PERIOD, dynamodb_resource=dynamodb)
        assert api["summary"]["totalPooledCredits"] == 40
        assert api["summary"]["totalIndividualCredits"] == 100
        one = handle_usage({**PERIOD, "userId": "m"}, dynamodb_resource=dynamodb)["users"][0]
        assert (one["pooledCredits"], one["individualCredits"]) == (40, 100)
        assert one["usageLimit"] is None and one["hasIndividualLimit"] is None

    @pytest.mark.parametrize("order", [("PRO", "POOL"), ("POOL", "PRO")])
    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_mixed_day_user_gets_no_recommendation_or_idle_flag(self, env, order):
        dynamodb, writer = env
        heavy = _row("2026-04-01", "m", 3000, "PRO", "true", "1000", profile="arn:a")
        for row in (heavy, self.POOL) if order[0] == "PRO" else (self.POOL, heavy):
            _ingest(writer, HEADER, [row])
        resp = handle_get_recommendations(PERIOD, dynamodb_resource=dynamodb, ssm_client=_ssm())
        assert resp["recommendations"] == [] and resp["inactiveSubscribers"] == []
        assert resp["pooling"]["ambiguousUsersExcluded"] == 1

    @pytest.mark.parametrize("flip", [False, True])
    def test_conflicting_limits_and_overage_across_profiles_are_unknown(self, env, flip):
        dynamodb, writer = env
        rows = [
            _row("2026-04-01", "c", 10, "PRO", "true", "500", profile="arn:a"),
            _row("2026-04-01", "c", 10, "PRO", "false", "1000", profile="arn:b"),
        ]
        for row in reversed(rows) if flip else rows:
            _ingest(writer, HEADER, [row])
        u = _scan_user(dynamodb)
        assert u["individualCredits"] == 20 and u["pooledCredits"] == 0
        assert u["usageLimit"] is None and u["overageEnabled"] is None
        assert u["planAmbiguous"] is True

    @pytest.mark.parametrize("flip", [False, True])
    def test_agreeing_profiles_keep_limit_and_overage(self, env, flip):
        dynamodb, writer = env
        rows = [
            _row("2026-04-01", "a", 10, "PRO", "false", "500", client="KIRO_IDE"),
            _row("2026-04-01", "a", 5, "PRO", "false", "500", client="KIRO_CLI"),
        ]
        for row in reversed(rows) if flip else rows:
            _ingest(writer, HEADER, [row])
        u = _scan_user(dynamodb)
        assert u["individualCredits"] == 15 and u["usageLimit"] == 500
        assert u["overageEnabled"] is False and u["planAmbiguous"] is False
        assert u["subscriptionTier"] == "PRO" and u["hasIndividualLimit"] is True

    def test_each_row_is_persisted_per_model_not_per_day(self, env):
        dynamodb, writer = env
        _ingest(writer, HEADER, [self.POOL, self.PRO])
        item = dynamodb.Table(TABLE_NAME).get_item(
            Key={"PK": "USER#m", "SK": "STATS#DAILY#2026-04-01"}
        )["Item"]
        assert (item["pooledCredits"], item["individualCredits"], item["totalCredits"]) == (40, 100, 140)
        assert {int(x) for x in item["pooledUsageLimits"]} == {999999}
        assert {int(x) for x in item["individualUsageLimits"]} == {1000}

    def test_latest_day_decides_limit_and_a_pure_pool_day_has_no_individual_limit(self, env):
        dynamodb, writer = env
        _ingest(writer, HEADER, [
            self.PRO, self.POOL,
            _row("2026-04-02", "m", 30, "POOLING", "false", "999999"),
        ])
        u = _scan_user(dynamodb)
        assert u["subscriptionTier"] == "POOLING" and u["planAmbiguous"] is False
        assert u["usageLimit"] == 999999 and u["hasIndividualLimit"] is False
        assert (u["pooledCredits"], u["individualCredits"]) == (70, 100)

    def test_history_without_segments_is_not_backfilled_or_reinferred(self, env):
        dynamodb, writer = env
        t = dynamodb.Table(TABLE_NAME)
        # Rows stored before segments existed: only the day's last tier is known.
        t.put_item(Item={"PK": "USER#old", "SK": "STATS#DAILY#2026-04-01", "totalCredits": 70,
                         "subscriptionTier": "PRO", "usageLimit": 500})
        t.put_item(Item={"PK": "USER#old", "SK": "STATS#DAILY#2026-04-02", "totalCredits": 30,
                         "subscriptionTier": "POOLING"})
        u = _scan_user(dynamodb)
        assert (u["individualCredits"], u["pooledCredits"]) == (70, 30)
        assert u["usageLimit"] is None  # latest day reported none; no look-back
        stored = t.get_item(Key={"PK": "USER#old", "SK": "STATS#DAILY#2026-04-01"})["Item"]
        assert "individualCredits" not in stored


class TestLegacyDayKeepsItsAttributionOnFirstUpdate:
    """A day stored before segments, then updated the same day."""

    @staticmethod
    def _put_legacy(dynamodb, tier, total=100):
        dynamodb.Table(TABLE_NAME).put_item(Item={
            "PK": "USER#m", "SK": "STATS#DAILY#2026-04-01",
            "totalCredits": total, "subscriptionTier": tier, "usageLimit": 1000,
        })

    @pytest.mark.parametrize("old,new,want", [
        ("PRO", "POOLING", (40, 100)),
        ("POOLING", "PRO", (100, 40)),
    ])
    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_old_tier_and_total_survive_either_direction(self, env, old, new, want):
        dynamodb, writer = env
        self._put_legacy(dynamodb, old)
        _ingest(writer, HEADER, [_row("2026-04-01", "m", 40, new, "false", "999999")])
        u = _scan_user(dynamodb)
        assert (u["pooledCredits"], u["individualCredits"]) == want
        assert u["totalCredits"] == 140
        # Ambiguous: no false limit, no recommendation, no idle flag.
        assert u["planAmbiguous"] is True and u["usageLimit"] is None
        resp = handle_get_recommendations(PERIOD, dynamodb_resource=dynamodb, ssm_client=_ssm())
        assert resp["recommendations"] == [] and resp["inactiveSubscribers"] == []
        api = handle_usage({**PERIOD, "userId": "m"}, dynamodb_resource=dynamodb)["users"][0]
        assert (api["pooledCredits"], api["individualCredits"]) == want
        assert api["usageLimit"] is None

    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_same_tier_and_many_later_writes_are_counted_once(self, env):
        dynamodb, writer = env
        self._put_legacy(dynamodb, "PRO")
        for credits in (10, 20, 30):
            _ingest(writer, HEADER, [_row("2026-04-01", "m", credits, "PRO", "true", "1000")])
        item = dynamodb.Table(TABLE_NAME).get_item(
            Key={"PK": "USER#m", "SK": "STATS#DAILY#2026-04-01"})["Item"]
        assert (item["legacyCredits"], item["legacyTier"]) == (100, "PRO")  # taken once
        u = _scan_user(dynamodb)
        assert (u["individualCredits"], u["pooledCredits"], u["totalCredits"]) == (160, 0, 160)
        assert u["planAmbiguous"] is False and u["subscriptionTier"] == "PRO"

    @patch.dict(os.environ, {"ANALYTICS_TABLE": TABLE_NAME, "USER_NAMES_TABLE": ""})
    def test_later_writes_after_a_mixed_first_update_keep_the_split(self, env):
        dynamodb, writer = env
        self._put_legacy(dynamodb, "PRO")
        for tier, limit in (("POOLING", "999999"), ("PRO", "1000"), ("POOLING", "999999")):
            _ingest(writer, HEADER, [_row("2026-04-01", "m", 5, tier, "false", limit)])
        u = _scan_user(dynamodb)
        assert (u["pooledCredits"], u["individualCredits"], u["totalCredits"]) == (10, 105, 115)

    def test_day_without_stored_tier_or_new_day_is_not_snapshotted(self, env):
        dynamodb, writer = env
        t = dynamodb.Table(TABLE_NAME)
        t.put_item(Item={"PK": "USER#a", "SK": "STATS#DAILY#2026-04-01", "totalCredits": 7})
        writer.increment_daily_stats("a", "2026-04-01", 3, 0, 1, 1, 1, "PRO")
        writer.increment_daily_stats("b", "2026-04-01", 3, 0, 1, 1, 1, "PRO")
        for uid in "ab":
            item = t.get_item(Key={"PK": f"USER#{uid}", "SK": "STATS#DAILY#2026-04-01"})["Item"]
            assert "legacyCredits" not in item
