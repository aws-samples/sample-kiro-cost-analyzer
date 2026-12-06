"""Guardrail-blocked prompts: rule capture, storage and read-path separation.

Invariants: (a) a blocked prompt's stored record has the rule name and no
prompt text; (b) category totals exclude blocked prompts and the blocked count
equals the number blocked; (c) old records without the field read as "unknown".
"""

import json
import os
from decimal import Decimal
from unittest.mock import MagicMock, patch

import boto3
import pytest
from moto import mock_aws

from backend.handlers.prompts_handler import handle_list_prompts
from backend.handlers.user_details_handler import handle_user_details
from etl.prompt_categorizer import PromptCategorizer, extract_guardrail_rules
from shared.analytics_writer import AnalyticsWriter
from shared.categories import CATEGORY_BLOCKED, guardrail_rules_of

SECRET = "SECRET-PROMPT-TEXT-4711"  # test fixture, not a real secret  # nosec B105
TABLE = "GuardrailTable"


def _trace(**policies):
    return {"trace": {"guardrail": {"inputAssessment": {"gr-1": policies}}}}


def _blocked_response(**policies):
    return {"stopReason": "guardrail_intervened", **_trace(**policies)}


# ---------------------------------------------------------------- extraction
class TestExtractRules:
    def test_content_filter(self):
        r = _trace(contentPolicy={"filters": [
            {"type": "PROMPT_ATTACK", "confidence": "HIGH", "action": "BLOCKED"},
            {"type": "HATE", "confidence": "LOW", "action": "NONE"},
        ]})
        assert extract_guardrail_rules(r) == ["CONTENT:PROMPT_ATTACK:HIGH"]

    def test_topic_pii_regex_word(self):
        r = _trace(
            topicPolicy={"topics": [{"name": "InstructionOverride", "type": "DENY", "action": "BLOCKED"}]},
            sensitiveInformationPolicy={
                "piiEntities": [{"type": "AWS_ACCESS_KEY", "match": SECRET, "action": "BLOCKED"},
                                {"type": "EMAIL", "match": SECRET, "action": "ANONYMIZED"}],
                "regexes": [{"name": "my-regex", "regex": "x", "match": SECRET, "action": "BLOCKED"}],
            },
            wordPolicy={"customWords": [{"match": SECRET, "action": "BLOCKED"}],
                        "managedWordLists": [{"match": SECRET, "type": "PROFANITY", "action": "BLOCKED"}]},
        )
        rules = extract_guardrail_rules(r)
        assert rules == ["TOPIC:InstructionOverride", "PII:AWS_ACCESS_KEY", "REGEX:my-regex",
                         "WORD:custom", "WORD:PROFANITY"]
        assert SECRET not in json.dumps(rules)

    @pytest.mark.parametrize("response", [
        {}, {"trace": None}, {"trace": {}}, {"trace": {"guardrail": {}}},
        {"trace": {"guardrail": {"inputAssessment": None}}},
        {"trace": {"guardrail": {"inputAssessment": {"g": None}}}},
        {"trace": {"guardrail": {"inputAssessment": {"g": {"contentPolicy": {"filters": None}}}}}},
    ])
    def test_missing_or_odd_trace_gives_no_rules(self, response):
        assert extract_guardrail_rules(response) == []

    def test_dedup_and_cap(self):
        filters = [{"type": f"T{i}", "confidence": "HIGH", "action": "BLOCKED"} for i in range(50)]
        filters += filters[:3]
        assert len(extract_guardrail_rules(_trace(contentPolicy={"filters": filters}))) == 20


# --------------------------------------------------------------- categorizer
def _categorizer(response):
    client = MagicMock()
    client.converse.return_value = response
    return PromptCategorizer("m", "r", bedrock_client=client, guardrail_id="g", guardrail_version="1"), client


class TestCategorizeDetailed:
    def test_blocked_returns_rules_and_trace_enabled(self):
        cat, client = _categorizer(_blocked_response(contentPolicy={"filters": [
            {"type": "PROMPT_ATTACK", "confidence": "HIGH", "action": "BLOCKED"}]}))
        assert cat.categorize_detailed(SECRET) == (CATEGORY_BLOCKED, ["CONTENT:PROMPT_ATTACK:HIGH"])
        assert client.converse.call_args.kwargs["guardrailConfig"]["trace"] == "enabled"
        assert cat.categorize(SECRET) == CATEGORY_BLOCKED

    def test_blocked_without_trace(self):
        cat, _ = _categorizer({"stopReason": "guardrail_intervened"})
        assert cat.categorize_detailed("x") == (CATEGORY_BLOCKED, [])

    def test_normal_and_empty_and_error(self):
        ok = {"stopReason": "end_turn", "output": {"message": {"content": [{"text": "Debugging"}]}}}
        assert _categorizer(ok)[0].categorize_detailed("x") == ("Debugging", [])
        assert _categorizer(ok)[0].categorize_detailed("  ") == ("Empty", [])
        cat, client = _categorizer(ok)
        client.converse.side_effect = RuntimeError("boom")
        assert cat.categorize_detailed("x") == ("Classification Error", [])

    def test_log_has_rules_not_prompt(self, caplog):
        cat, _ = _categorizer(_blocked_response(topicPolicy={"topics": [
            {"name": "InstructionOverride", "action": "BLOCKED"}]}))
        with caplog.at_level("WARNING"):
            cat.categorize_detailed(SECRET)
        assert "InstructionOverride" in caplog.text and SECRET not in caplog.text


# ------------------------------------------------------------------- handler
def _table():
    res = boto3.resource("dynamodb", region_name="us-east-1")
    res.create_table(
        TableName=TABLE,
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    return res, res.Table(TABLE)


def _put_daily(table, uid):
    table.put_item(Item={"PK": f"USER#{uid}", "SK": "STATS#DAILY#2026-04-10", "totalCredits": Decimal("1")})


def _put_prompt(table, uid, n, category=None, rules=None):
    item = {"PK": f"USER#{uid}", "SK": f"PROMPT#2026-04-1{n}T00:00:00Z#r{n}", "requestId": f"r{n}",
            "timestamp": f"2026-04-1{n}T00:00:00Z", "prompt": SECRET, "promptLength": 5}
    if category:
        item["category"] = category
    if rules is not None:
        item["guardrailRules"] = rules
    table.put_item(Item=item)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("ANALYTICS_TABLE", TABLE)
    monkeypatch.setenv("DATA_BUCKET", "b")


class TestHandlerStores:
    @mock_aws
    def test_blocked_record_has_rule_and_no_text(self, env):
        from etl import categorize_prompt_handler as h
        _, table = _table()
        _put_prompt(table, "u1", 1)
        _put_prompt(table, "u1", 2)
        cat = MagicMock()
        cat.categorize_detailed.side_effect = [
            (CATEGORY_BLOCKED, ["CONTENT:PROMPT_ATTACK:HIGH", "TOPIC:InstructionOverride"]),
            (CATEGORY_BLOCKED, []),
        ]
        with patch.object(h, "_get_categorizer", return_value=cat):
            for n in (1, 2):
                ev = {"PK": "USER#u1", "SK": f"PROMPT#2026-04-1{n}T00:00:00Z#r{n}", "requestId": f"r{n}"}
                assert h.categorize_prompt_handler(ev, None)["category"] == CATEGORY_BLOCKED
        one = table.get_item(Key={"PK": "USER#u1", "SK": "PROMPT#2026-04-11T00:00:00Z#r1"})["Item"]
        two = table.get_item(Key={"PK": "USER#u1", "SK": "PROMPT#2026-04-12T00:00:00Z#r2"})["Item"]
        assert one["guardrailRules"] == ["CONTENT:PROMPT_ATTACK:HIGH", "TOPIC:InstructionOverride"]
        assert two["guardrailRules"] == ["unknown"]
        assert SECRET not in json.dumps(one["guardrailRules"]) + json.dumps(two["guardrailRules"])
        # rule counters carry only names
        stats = table.scan()["Items"]
        rule_items = [i for i in stats if i["SK"].startswith("STATS#GUARDRAIL#")]
        assert {i["ruleName"]: int(i["count"]) for i in rule_items} == {"CONTENT:PROMPT_ATTACK:HIGH": 1, "unknown": 1}
        assert SECRET not in json.dumps(rule_items, default=str)

    @mock_aws
    def test_work_category_has_no_rules(self, env):
        from etl import categorize_prompt_handler as h
        _, table = _table()
        _put_prompt(table, "u1", 1)
        cat = MagicMock()
        cat.categorize_detailed.return_value = ("Debugging", [])
        with patch.object(h, "_get_categorizer", return_value=cat):
            h.categorize_prompt_handler({"PK": "USER#u1", "SK": "PROMPT#2026-04-11T00:00:00Z#r1", "requestId": "r1"}, None)
        item = table.get_item(Key={"PK": "USER#u1", "SK": "PROMPT#2026-04-11T00:00:00Z#r1"})["Item"]
        assert item["category"] == "Debugging" and "guardrailRules" not in item
        assert not [i for i in table.scan()["Items"] if i["SK"].startswith("STATS#GUARDRAIL#")]


# ----------------------------------------------------------------- read path
class TestReadPath:
    def test_guardrail_rules_of(self):
        assert guardrail_rules_of({"category": "Debugging", "guardrailRules": ["x"]}) == []
        assert guardrail_rules_of({"category": CATEGORY_BLOCKED}) == ["unknown"]
        assert guardrail_rules_of({"category": CATEGORY_BLOCKED, "guardrailRules": []}) == ["unknown"]
        assert guardrail_rules_of({"category": CATEGORY_BLOCKED, "guardrailRules": ["A", "B"]}) == ["A", "B"]
        assert guardrail_rules_of({}) == []

    @mock_aws
    def test_details_exclude_blocked_from_categories(self, env):
        res, table = _table()
        w = AnalyticsWriter(TABLE, "b")
        _put_daily(table, "u1")
        for _ in range(3):
            w.increment_category_count("u1", "debugging", "Debugging")
        for _ in range(2):
            w.increment_category_count("u1", "testing", "Testing")
        for _ in range(4):
            w.increment_category_count("u1", "blocked-by-guardrail", CATEGORY_BLOCKED)
        w.increment_guardrail_rule_count("u1", "CONTENT:PROMPT_ATTACK:HIGH")
        w.increment_guardrail_rule_count("u1", "CONTENT:PROMPT_ATTACK:HIGH")
        # 2 of 4 blocked are old records without a rule counter
        _put_prompt(table, "u1", 1, CATEGORY_BLOCKED, ["CONTENT:PROMPT_ATTACK:HIGH"])
        _put_prompt(table, "u1", 2, CATEGORY_BLOCKED)  # legacy
        _put_prompt(table, "u1", 3, "Debugging")
        r = handle_user_details("u1", {}, dynamodb_resource=res)
        cats = {c["category"]: c for c in r["categoryDistribution"]}
        assert set(cats) == {"Debugging", "Testing"}
        assert sum(c["count"] for c in r["categoryDistribution"]) == 5
        assert cats["Debugging"]["percentage"] == 60.0
        assert r["guardrailBlocked"]["count"] == 4
        assert {x["rule"]: x["count"] for x in r["guardrailBlocked"]["rules"]} == {
            "CONTENT:PROMPT_ATTACK:HIGH": 2, "unknown": 2}
        by_id = {p["requestId"]: p["guardrailRules"] for p in r["recentPrompts"]}
        assert by_id == {"r1": ["CONTENT:PROMPT_ATTACK:HIGH"], "r2": ["unknown"], "r3": []}

    @mock_aws
    def test_details_with_only_legacy_blocked_and_none(self, env):
        res, table = _table()
        _put_daily(table, "legacy")
        _put_daily(table, "nobody")
        w = AnalyticsWriter(TABLE, "b")
        w.increment_category_count("legacy", "blocked-by-guardrail", CATEGORY_BLOCKED)
        r = handle_user_details("legacy", {}, dynamodb_resource=res)
        assert r["categoryDistribution"] == []
        assert r["guardrailBlocked"] == {"count": 1, "rules": [{"rule": "unknown", "count": 1}]}
        r = handle_user_details("nobody", {}, dynamodb_resource=res)
        assert r["guardrailBlocked"] == {"count": 0, "rules": []}

    @mock_aws
    def test_prompt_list_has_rules(self, env, monkeypatch):
        res, table = _table()
        _put_prompt(table, "u1", 1, CATEGORY_BLOCKED, ["TOPIC:InstructionOverride"])
        _put_prompt(table, "u1", 2, CATEGORY_BLOCKED)
        _put_prompt(table, "u1", 3, "Testing")
        with patch("backend.handlers.prompts_handler._FeatureFlagCache.is_enabled", return_value=True):
            out = handle_list_prompts({"userId": "u1"}, dynamodb_resource=res)
        by_id = {i["requestId"]: i["guardrailRules"] for i in out["items"]}
        assert by_id == {"r1": ["TOPIC:InstructionOverride"], "r2": ["unknown"], "r3": []}
        assert SECRET not in json.dumps(by_id)
