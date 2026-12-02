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


def _row(date, user, credits, tier, overage="true", limit=""):
    return f"{date},{user},KIRO_IDE,1,{credits},0,0,{overage},arn:p,{tier},5,{limit}"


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
