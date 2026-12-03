"""Tests for the plan-utilization engine, handler and plan catalogue."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from backend.handlers import plan_utilization_engine as eng
from backend.handlers.recommendation_engine import (
    DEFAULT_PLAN_CATALOGUE,
    parse_pricing_config,
    validate_pricing_config,
)
from shared.tier_codes import normalize_tier_code

PRICING = parse_pricing_config(DEFAULT_PLAN_CATALOGUE)
POOL = dict(eng.DEFAULT_POOL_CONFIG)
TIERS = ["PRO", "PRO_PLUS", "PRO_MAX", "POWER"]


def user(uid="u", tier="PRO", credits=0.0, **kw):
    d = {"userId": uid, "displayName": uid, "subscriptionTier": tier, "individualCredits": credits,
         "pooledCredits": 0.0, "usageLimit": 999999, "overageEnabled": True, "planAmbiguous": False,
         "tierChanged": False}
    d.update(kw)
    return d


# --- catalogue / normalization ------------------------------------------------

def test_default_catalogue_is_valid_and_ordered():
    assert validate_pricing_config(DEFAULT_PLAN_CATALOGUE) == (True, "")
    assert [t.name for t in PRICING.tiers] == TIERS
    assert "FREE" not in DEFAULT_PLAN_CATALOGUE["tiers"]


@pytest.mark.parametrize("raw,code", [
    ("Pro Max", "PRO_MAX"), ("PRO-MAX", "PRO_MAX"), ("pro+", "PRO_PLUS"), (" power ", "POWER"),
    ("PRO_PLUS", "PRO_PLUS"), (None, ""), ("", ""),
])
def test_normalize_tier_code(raw, code):
    assert normalize_tier_code(raw) == code


# --- buckets --------------------------------------------------------------------

@pytest.mark.parametrize("credits,bucket", [
    (0, "0-25"), (249.99, "0-25"), (250, "25-50"), (500, "50-75"), (750, "75-100"),
    (999.99, "75-100"), (1000, "100+"), (5000, "100+"),
])
def test_bucket_boundaries(credits, bucket):
    assert eng.bucket_for(credits, 1000) == bucket


@given(st.floats(0, 1e6), st.floats(0, 1e6), st.floats(1, 1e5))
def test_bucket_monotonic(a, b, allowance):
    lo, hi = sorted((a, b))
    assert eng.BUCKETS.index(eng.bucket_for(lo, allowance)) <= eng.BUCKETS.index(eng.bucket_for(hi, allowance))


# --- classification invariants ---------------------------------------------------

user_st = st.builds(
    lambda i, t, c, f: user(f"u{i}", t, c, usageLimit=None if f else 999999),
    st.integers(0, 10**6), st.sampled_from(TIERS + ["POOLING", "FREE", "Weird", ""]),
    st.floats(0, 20000), st.booleans(),
)


@settings(max_examples=60)
@given(st.lists(user_st, max_size=40, unique_by=lambda u: u["userId"]),
       st.lists(st.sampled_from(TIERS + ["FREE"]), max_size=10))
def test_invariants(users, pending_tiers):
    pending = [{"userId": f"p{i}", "subscriptionTier": t} for i, t in enumerate(pending_tiers)]
    cls = eng.classify_users(users, PRICING, pending)
    rows = eng.tier_rows(cls)
    for r in rows:
        assert sum(r["buckets"].values()) == r["active"]
        assert r["total"] == r["active"] + r["pending"]
        assert r["unusedCredits"] >= 0
        # no credit counted twice: used + overage == credits of the tier's users
        credits = sum(u["credits"] for b in eng.BUCKETS for u in cls["tiers"][r["tier"]]["buckets"][b])
        assert r["usedCredits"] + r["overageCredits"] == pytest.approx(credits, abs=0.05)
        assert r["usedCredits"] + r["unusedCredits"] == pytest.approx(r["allowanceCredits"] * r["total"], abs=0.05)
    placed = sum(r["active"] for r in rows) + cls["pooled"]["users"] + cls["unknownTier"]["users"] \
        + cls["ambiguousUsers"] + sum(1 for u in users if normalize_tier_code(u["subscriptionTier"]) == "FREE")
    assert placed == len(users)
    assert cls["excludedOutOfScope"] == sum(
        1 for x in list(users) + pending if normalize_tier_code(x["subscriptionTier"]) == "FREE")


def test_pooled_ambiguous_unknown_free_and_zero_usage():
    users = [
        user("a", "PRO", 0),  # active with zero credits -> 0-25, not pending
        user("b", "POOLING", 0, pooledCredits=300.0, individualCredits=40.0),
        user("c", "", 10, planAmbiguous=True),
        user("d", "Mystery", 70),
        user("e", "FREE", 5),
        user("f", "PRO_MAX", 2500, tierChanged=True),
    ]
    cls = eng.classify_users(users, PRICING, [{"userId": "p", "subscriptionTier": "PRO"}])
    rows = {r["tier"]: r for r in eng.tier_rows(cls)}
    assert rows["PRO"]["buckets"]["0-25"] == 1 and rows["PRO"]["pending"] == 1 and rows["PRO"]["total"] == 2
    assert rows["PRO_MAX"]["buckets"]["50-75"] == 1 and rows["PRO_MAX"]["buckets"]["25-50"] == 0
    assert rows["PRO_MAX"]["tierChangedUsers"] == 1
    assert cls["pooled"] == {"users": 1, "pooledCredits": 300.0, "priorIndividualCredits": 40.0}
    assert cls["ambiguousUsers"] == 1 and cls["unknownTier"] == {"users": 1, "credits": 70.0}
    assert cls["excludedOutOfScope"] == 1
    assert "FREE" not in rows


def test_bucket_users_drilldown_matches_count_and_rejects_bad_input():
    cls = eng.classify_users([user("a", "PRO", 100), user("b", "PRO", 300)], PRICING)
    assert len(eng.bucket_users(cls, "pro", "0-25")) == eng.tier_rows(cls)[0]["buckets"]["0-25"] == 1
    assert eng.bucket_users(cls, "NOPE", "0-25") is None
    assert eng.bucket_users(cls, "PRO", "bogus") is None


def test_merge_months_averages_over_active_months():
    m1 = [user("a", "PRO", 600)]
    m2 = [user("a", "PRO_PLUS", 200), user("b", "PRO", 100)]
    merged = {u["userId"]: u for u in eng.merge_months([m1, m2])}
    assert merged["a"]["individualCredits"] == 400 and merged["a"]["subscriptionTier"] == "PRO_PLUS"
    assert merged["a"]["tierChanged"] is True and merged["b"]["individualCredits"] == 100


# --- simulation -------------------------------------------------------------------

def test_simulation_known_overage_and_pool_math():
    users = [user("a", "PRO", 1500), user("b", "PRO", 100)]
    cls = eng.classify_users(users, PRICING, [{"userId": "p", "subscriptionTier": "PRO"}])
    sim = eng.simulate_pool(cls, PRICING, POOL, include_pending=True)
    assert sim["seats"] == 3
    assert sim["current"]["cost"] == pytest.approx(3 * 20 + 500 * 0.04)
    p = sim["pooled"]
    assert p["capacityCredits"] == 1500 and p["consumedCredits"] == 1600
    assert p["extraCreditsNeeded"] == 100 and p["spareCredits"] == 0
    assert p["totalCost"] == pytest.approx(60 + 100 * 0.04)
    assert p["breakEvenCreditsPerSeat"] == 534 and p["addOnCredits"] == "not_included"
    assert sim["delta"] == pytest.approx(p["totalCost"] - sim["current"]["cost"])
    assert eng.simulate_pool(cls, PRICING, POOL, include_pending=False)["seats"] == 2


def test_simulation_unknown_overage_is_range_not_zero():
    cls = eng.classify_users([user("a", "PRO", 1500, overageEnabled=None, usageLimit=None)], PRICING)
    sim = eng.simulate_pool(cls, PRICING, POOL)
    assert sim["current"]["cost"] is None and sim["delta"] is None
    assert sim["current"]["costRange"] == {"min": 20.0, "max": 40.0}
    assert sim["current"]["overageKnown"] is False
    assert "limitsUnknownNotCapped" in sim["assumptions"]


def test_simulation_limit_caps_and_overage_off():
    cls = eng.classify_users([
        user("a", "PRO", 1500, usageLimit=1200.0),
        user("b", "PRO", 1500, overageEnabled=False),
    ], PRICING)
    sim = eng.simulate_pool(cls, PRICING, POOL)
    assert sim["current"]["cappedUsers"] == 1
    assert sim["current"]["cost"] == pytest.approx(40 + 200 * 0.04)


@given(st.lists(user_st, max_size=30, unique_by=lambda u: u["userId"]),
       st.floats(1, 5000), st.booleans())
@settings(max_examples=50)
def test_simulation_conservation(users, per_seat, inc):
    cls = eng.classify_users(users, PRICING)
    sim = eng.simulate_pool(cls, PRICING, {**POOL, "creditsPerSeat": per_seat}, inc)
    p = sim["pooled"]
    assert p["consumedCredits"] == pytest.approx(sum(t["consumedCredits"] for t in sim["perTier"]), abs=0.05)
    assert p["spareCredits"] - p["extraCreditsNeeded"] == pytest.approx(
        p["capacityCredits"] - p["consumedCredits"], abs=0.05)
    assert p["spareCredits"] == 0 or p["extraCreditsNeeded"] == 0


def test_validate_pool_config():
    assert eng.validate_pool_config(POOL) == (True, "")
    assert not eng.validate_pool_config({**POOL, "seatPrice": 0})[0]
    assert not eng.validate_pool_config({**POOL, "creditsPerSeat": True})[0]
    assert not eng.validate_pool_config({"seatPrice": 1})[0]


# --- handler -----------------------------------------------------------------------

@pytest.fixture
def ssm():
    m = MagicMock()
    m.exceptions.ParameterNotFound = type("ParameterNotFound", (Exception,), {})
    m.get_parameter.return_value = {"Parameter": {"Value": json.dumps(DEFAULT_PLAN_CATALOGUE)}}
    return m


def _repo(by_month: dict, lifetime: list, summaries: dict):
    def scan(limit=50, start_date=None, end_date=None, **_):
        if start_date is None:
            return {"users": lifetime}
        return {"users": by_month.get(start_date[:7], [])}
    repo = MagicMock()
    repo.scan_user_stats.side_effect = scan
    repo.scan_activity_summaries.return_value = summaries
    return repo


SUMMARIES = {
    "a": {"firstActiveDate": "2026-09-02", "lastActiveDate": "2026-11-20"},
    "idle": {"firstActiveDate": "2026-09-02", "lastActiveDate": "2026-09-30"},
    "later": {"firstActiveDate": "2026-12-01", "lastActiveDate": "2026-12-02"},
}


@patch.dict(os.environ, {"ANALYTICS_TABLE": "T", "USER_NAMES_TABLE": ""})
def test_handler_default_month_pending_and_drilldown(ssm):
    from backend.handlers import plan_utilization_handler as h
    nov = [user("a", "PRO", 900)]
    lifetime = [user("a", "PRO", 900), user("idle", "PRO_PLUS", 50), user("later", "PRO", 10),
                user("pooled", "POOLING", 0)]
    repo = _repo({"2026-11": nov}, lifetime, SUMMARIES)
    with patch.object(h, "AnalyticsRepository", return_value=repo):
        assert h.handle_get_plan_utilization({}, ssm_client=ssm)["month"] == "2026-12"  # latest with data
        r = h.handle_get_plan_utilization({"month": "2026-11"}, ssm_client=ssm)
        assert r["availableMonths"][0] == "2026-12" and not r["partialMonth"]
        rows = {t["tier"]: t for t in r["tiers"]}
        assert rows["PRO"]["buckets"]["75-100"] == 1 and rows["PRO"]["pending"] == 0
        assert rows["PRO_PLUS"]["pending"] == 1  # 'later' was not a subscriber yet
        d = h.handle_get_plan_utilization({"month": "2026-11", "bucket": "pending", "tier": "PRO_PLUS"}, ssm_client=ssm)
        assert [u["userId"] for u in d["users"]] == ["idle"]
        assert h.handle_get_plan_utilization({"bucket": "x", "tier": "PRO"}, ssm_client=ssm)["_status_code"] == 400
        assert h.handle_get_plan_utilization({"bucket": "0-25"}, ssm_client=ssm)["_status_code"] == 400
        assert h.handle_get_plan_utilization({"month": "2026-13"}, ssm_client=ssm)["_status_code"] == 400
        assert h.handle_get_plan_utilization({"startDate": "2020-01-01", "endDate": "2026-01-01"},
                                             ssm_client=ssm)["_status_code"] == 400


@patch.dict(os.environ, {"ANALYTICS_TABLE": "T", "USER_NAMES_TABLE": ""})
def test_handler_without_pricing_and_tombstone(ssm):
    from backend.handlers import plan_utilization_handler as h
    none = MagicMock()
    none.exceptions.ParameterNotFound = type("PNF", (Exception,), {})
    none.get_parameter.side_effect = none.exceptions.ParameterNotFound()
    with patch.object(h, "AnalyticsRepository", return_value=_repo({}, [], {})):
        r = h.handle_get_plan_utilization({"month": "2026-11"}, ssm_client=none)
        assert r["pricingConfigured"] is False and r["tiers"] == []
    repo = _repo({"2026-11": [user("a", "PRO", 10), user("t", "PRO", 10)]}, [], SUMMARIES)
    with patch.object(h, "AnalyticsRepository", return_value=repo), patch.object(
        h, "_lookup_user_metadata", return_value={"t": {"status": "TOMBSTONED", "displayName": "T"}}
    ):
        r = h.handle_get_plan_utilization({"month": "2026-11"}, ssm_client=ssm)
        assert {t["tier"]: t["active"] for t in r["tiers"]}["PRO"] == 1


@patch.dict(os.environ, {"ANALYTICS_TABLE": "T", "USER_NAMES_TABLE": ""})
def test_handler_simulation_overrides_and_validation(ssm):
    from backend.handlers import plan_utilization_handler as h
    ssm.get_parameter.side_effect = lambda Name: (
        (_ for _ in ()).throw(ssm.exceptions.ParameterNotFound()) if "pool" in Name
        else {"Parameter": {"Value": json.dumps(DEFAULT_PLAN_CATALOGUE)}})
    repo = _repo({"2026-11": [user("a", "PRO", 900)]}, [], SUMMARIES)
    with patch.object(h, "AnalyticsRepository", return_value=repo):
        r = h.handle_get_pool_simulation({"month": "2026-11"}, ssm_client=ssm)
        assert r["poolConfig"] == POOL and r["seats"] == 1
        r = h.handle_get_pool_simulation({"month": "2026-11", "seatPrice": "30"}, ssm_client=ssm)
        assert r["pooled"]["seatCost"] == 30
        for bad in ({"seatPrice": "abc"}, {"creditsPerSeat": "-1"}, {"includePending": "maybe"}):
            assert h.handle_get_pool_simulation({"month": "2026-11", **bad}, ssm_client=ssm)["_status_code"] == 400


def test_pool_pricing_put_validates_and_saves():
    from backend.handlers import plan_utilization_handler as h
    ssm = MagicMock()
    assert h.handle_put_pool_pricing({"seatPrice": -1}, ssm_client=ssm)["_status_code"] == 400
    ssm.put_parameter.assert_not_called()
    r = h.handle_put_pool_pricing({**POOL, "extra": 1}, ssm_client=ssm)
    assert r["status"] == "valid" and json.loads(ssm.put_parameter.call_args.kwargs["Value"]) == POOL


# --- routing -----------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("GET", "/api/usage/plan-utilization"), ("GET", "/api/usage/pool-simulation"),
    ("GET", "/api/config/pool-pricing"), ("PUT", "/api/config/pool-pricing"),
])
def test_routes_are_admin_only_and_routed(method, path):
    from backend.handler import lambda_handler
    from tests.test_backend_handler import _make_event

    with patch("backend.handler.plan_utilization_handler") as mod:
        assert lambda_handler(_make_event(method, path, groups="Viewers"), None)["statusCode"] == 403
        for fn in ("handle_get_plan_utilization", "handle_get_pool_simulation",
                   "handle_get_pool_pricing", "handle_put_pool_pricing"):
            getattr(mod, fn).return_value = {"ok": True}
            getattr(mod, fn).assert_not_called()
        resp = lambda_handler(_make_event(method, path, groups="Admins"), None)
        assert resp["statusCode"] == 200
