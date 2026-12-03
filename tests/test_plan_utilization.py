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
POWER_ONLY = parse_pricing_config({**DEFAULT_PLAN_CATALOGUE})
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
        assert r["unusedCredits"] >= 0 and r["unusedValue"] >= 0
        # no credit counted twice: used + overage == credits of the tier's users
        credits = sum(u["credits"] for b in eng.BUCKETS for u in cls["tiers"][r["tier"]]["buckets"][b])
        assert r["usedCredits"] + r["overageCredits"] == pytest.approx(credits, abs=0.05)
        # unused counts active users only; pending seats are reported apart
        assert r["usedCredits"] + r["unusedCredits"] == pytest.approx(r["allowanceCredits"] * r["active"], abs=0.05)
    placed = sum(r["active"] for r in rows) + cls["pooled"]["users"] + cls["unknownTier"]["users"] \
        + cls["ambiguousUsers"] + sum(1 for u in cls["groups"]["excluded"] if u["userId"].startswith("u"))
    assert placed == len(users)
    assert cls["excludedOutOfScope"] == sum(
        1 for x in list(users) + pending
        if normalize_tier_code(x["subscriptionTier"]) == "FREE"
        or (normalize_tier_code(x["subscriptionTier"]) == "" and x.get("usageLimit") == 50))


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


def test_probable_free_blank_tier_with_limit_50_is_out_of_scope():
    cls = eng.classify_users([user("f", "", 185, usageLimit=50.0), user("x", "", 10, usageLimit=None)], PRICING)
    assert cls["excludedOutOfScope"] == 1 and cls["unknownTier"]["users"] == 1
    assert cls["excludedCredits"] == 185.0
    assert [u["userId"] for u in eng.group_users(cls, "excluded")] == ["f"]
    assert [u["userId"] for u in eng.group_users(cls, "unknown")] == ["x"]
    assert eng.group_users(cls, "nope") is None


def test_drilldown_merged_75_up_and_suggested_plan():
    cls = eng.classify_users([user("hi", "POWER", 9000), user("lo", "POWER", 70), user("m", "POWER", 7500)], PRICING)
    assert {u["userId"] for u in eng.bucket_users(cls, "POWER", "75+")} == {"hi", "m"}
    low = {u["userId"]: u for u in eng.bucket_users(cls, "POWER", "0-25", PRICING)}["lo"]
    assert low["suggestedTier"] == "PRO" and low["monthlySaving"] == 180.0
    assert "suggestedTier" not in eng.bucket_users(cls, "POWER", "75+", PRICING)[0]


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

def _pend(tier="PRO", n=1, months=4):
    return [{"userId": f"p{i}", "subscriptionTier": tier, "lastUseMonth": "2026-05",
             "monthsSinceLastUse": months} for i in range(n)]


def test_m1_both_sides_use_the_same_consumption_base():
    """A Power user above the allowance: the overage is charged on the current side too."""
    cls = eng.classify_users([user("a", "POWER", 20198.67, usageLimit=10000.0, overageEnabled=False)], PRICING)
    sim = eng.simulate_pool(cls, PRICING, POOL)
    over = (20198.67 - 10000) * 0.04
    assert sim["current"]["overageCost"] == pytest.approx(over, abs=0.01)
    assert sim["current"]["cost"] == pytest.approx(200 + over, abs=0.01)
    assert sim["current"]["usersAboveAllowance"] == 1
    assert sim["pooled"]["consumedCredits"] == pytest.approx(20198.67)  # same credits on the pool side
    extra = 20198.67 - 500
    assert sim["pooled"]["totalCost"] == pytest.approx(20 + extra * 0.04, abs=0.01)
    assert sim["delta"] == pytest.approx(sim["pooled"]["totalCost"] - sim["current"]["cost"], abs=0.01)


@given(st.lists(user_st, max_size=30, unique_by=lambda u: u["userId"]), st.floats(1, 5000), st.booleans())
@settings(max_examples=50)
def test_m1_property_current_and_pool_consume_the_same_credits(users, per_seat, inc):
    cls = eng.classify_users(users, PRICING, _pend())
    sim = eng.simulate_pool(cls, PRICING, {**POOL, "creditsPerSeat": per_seat}, inc)
    rows = eng.tier_rows(cls)
    credits = sum(r["usedCredits"] + r["overageCredits"] for r in rows)
    assert sim["pooled"]["consumedCredits"] == pytest.approx(credits, abs=0.05)
    assert sim["current"]["overageCost"] == pytest.approx(sum(r["overageCredits"] for r in rows) * 0.04, abs=0.05)
    p = sim["pooled"]
    assert p["spareCredits"] - p["extraCreditsNeeded"] == pytest.approx(p["capacityCredits"] - p["consumedCredits"], abs=0.05)
    assert p["spareCredits"] == 0 or p["extraCreditsNeeded"] == 0
    assert sim["seats"] == sim["activeSeats"] + (sim["pendingSeats"] if inc else 0)


def test_m3_pending_excluded_by_default_and_share_reported():
    cls = eng.classify_users([user("a", "PRO", 100)], PRICING, _pend("PRO", 3) + _pend("PRO_PLUS", 1))
    off = eng.simulate_pool(cls, PRICING, POOL)  # default: pending are not seats
    on = eng.simulate_pool(cls, PRICING, POOL, include_pending=True)
    assert off["seats"] == 1 and off["current"]["cost"] == 20
    assert on["seats"] == 5 and on["current"]["cost"] == 20 + 3 * 20 + 40
    assert off["pendingShare"] == {"seats": 4, "currentCost": 100.0, "pooledCost": 80.0, "included": False}
    assert on["pendingShare"]["included"] is True
    assert eng.tier_rows(cls)[0]["unusedCredits"] == 900  # active only; pending not counted


def test_m2_average_over_closed_months_and_verdict():
    def month(name, partial, credits):
        cls = eng.classify_users([user("a", "POWER", credits)], PRICING)
        return {"month": name, "partial": partial, "sim": eng.simulate_pool(cls, PRICING, POOL)}
    ms = [month("2026-09", False, 20198.67), month("2026-10", False, 627), month("2026-11", False, 742),
          month("2026-12", True, 0)]
    avg = eng.summarize_months(ms)
    cur = [m["sim"]["current"]["cost"] for m in ms[:3]]
    pool = [m["sim"]["pooled"]["totalCost"] for m in ms[:3]]
    assert avg["basisMonths"] == ["2026-09", "2026-10", "2026-11"]
    assert avg["monthsAveraged"] == 3  # the partial month is shown but not averaged
    assert avg["currentCost"] == pytest.approx(sum(cur) / 3, abs=0.01)
    assert avg["pooledCost"] == pytest.approx(sum(pool) / 3, abs=0.01)
    assert avg["delta"] == pytest.approx(avg["pooledCost"] - avg["currentCost"], abs=0.01)
    assert avg["verdict"] == "saves" and avg["amount"] == abs(avg["delta"])
    only_partial = eng.summarize_months([month("2026-12", True, 5)])
    assert only_partial["basisPartial"] is True
    assert eng.summarize_months([])["verdict"] is None


def test_verdict_costs_and_even():
    def one(credits, tier="PRO"):
        cls = eng.classify_users([user("a", tier, credits)], PRICING)
        return {"month": "m", "partial": False, "sim": eng.simulate_pool(cls, PRICING, POOL)}
    assert eng.summarize_months([one(900)])["verdict"] == "costs"  # 900 > 500: add-on credits
    assert eng.summarize_months([one(100)])["verdict"] == "even"  # $20 vs $20, fits the pool


def test_simulation_avg_per_seat_and_validate_pool_config():
    cls = eng.classify_users([user("a", "PRO", 100), user("b", "PRO", 200)], PRICING)
    assert eng.simulate_pool(cls, PRICING, POOL)["pooled"]["avgCreditsPerSeat"] == 150
    assert eng.validate_pool_config(POOL) == (True, "")
    assert eng.validate_pool_config({"seatPrice": 20, "creditsPerSeat": 500, "poolOveragePricePerCredit": 0.04})[0]  # old key
    assert not eng.validate_pool_config({**POOL, "seatPrice": 0})[0]
    assert not eng.validate_pool_config({**POOL, "creditsPerSeat": True})[0]
    assert not eng.validate_pool_config({"seatPrice": 1})[0]


def test_plan_facts_for_the_users_tab():
    f = eng.plan_facts(user("a", "PRO_PLUS", 1500), PRICING)
    assert f == {"planCode": "PRO_PLUS", "allowanceCredits": 2000.0, "planUtilizationPct": 75.0, "planBand": "75-100"}
    assert eng.plan_facts(user("a", "Weird", 5), PRICING)["allowanceCredits"] is None
    assert eng.plan_facts(user("a", "PRO", 1000), PRICING, months=2)["planUtilizationPct"] == 50.0


# --- handler -----------------------------------------------------------------------

@pytest.fixture
def ssm():
    m = MagicMock()
    m.exceptions.ParameterNotFound = type("ParameterNotFound", (Exception,), {})
    m.get_parameter.return_value = {"Parameter": {"Value": json.dumps(DEFAULT_PLAN_CATALOGUE)}}
    return m


def _repo(timeline: dict):
    repo = MagicMock()
    repo.scan_user_months.return_value = timeline
    return repo


def _tl():
    """Sep: a(POWER 20k), p(PRO). Oct/Nov: a only. Dec (partial): nobody active."""
    return {
        "2026-09": {"a": user("a", "POWER", 20198.67), "p": user("p", "PRO", 50)},
        "2026-10": {"a": user("a", "POWER", 627)},
        "2026-11": {"a": user("a", "POWER", 742)},
        "2026-12": {"z": user("z", "PRO", 1)},
    }


@pytest.fixture(autouse=True)
def _frozen_today(monkeypatch):
    from backend.handlers import plan_utilization_handler as h

    class D(h.date):
        @classmethod
        def today(cls):
            return h.date(2026, 12, 3)
    monkeypatch.setattr(h, "date", D)


@patch.dict(os.environ, {"ANALYTICS_TABLE": "T", "USER_NAMES_TABLE": ""})
def test_m4_default_month_is_last_closed_and_current_is_partial(ssm):
    from backend.handlers import plan_utilization_handler as h
    with patch.object(h, "AnalyticsRepository", return_value=_repo(_tl())):
        r = h.handle_get_plan_utilization({}, ssm_client=ssm)
        assert r["month"] == "2026-11" and r["defaultMonth"] == "2026-11" and r["partialMonth"] is False
        assert r["availableMonths"][0] == {"month": "2026-12", "partial": True}
        dec = h.handle_get_plan_utilization({"month": "2026-12"}, ssm_client=ssm)
        assert dec["month"] == "2026-12" and dec["partialMonth"] is True
    assert h._default_month(["2026-12"]) == "2026-12"  # only a partial month exists
    assert h._default_month([]) == "2026-12"


@patch.dict(os.environ, {"ANALYTICS_TABLE": "T", "USER_NAMES_TABLE": ""})
def test_handler_pending_months_since_last_use_and_drilldown(ssm):
    from backend.handlers import plan_utilization_handler as h
    with patch.object(h, "AnalyticsRepository", return_value=_repo(_tl())):
        r = h.handle_get_plan_utilization({"month": "2026-11"}, ssm_client=ssm)
        rows = {t["tier"]: t for t in r["tiers"]}
        assert rows["POWER"]["buckets"]["0-25"] == 1 and rows["POWER"]["pending"] == 0
        assert rows["PRO"]["pending"] == 1 and rows["PRO"]["total"] == 1
        d = h.handle_get_plan_utilization({"month": "2026-11", "bucket": "pending", "tier": "PRO"}, ssm_client=ssm)
        assert d["users"][0]["userId"] == "p"
        assert d["users"][0]["lastUseMonth"] == "2026-09" and d["users"][0]["monthsSinceLastUse"] == 2
        sep = h.handle_get_plan_utilization({"month": "2026-09", "bucket": "75+", "tier": "POWER"}, ssm_client=ssm)
        assert [u["userId"] for u in sep["users"]] == ["a"]
        for bad in ({"bucket": "x", "tier": "PRO"}, {"bucket": "0-25"}, {"month": "2026-13"}, {"group": "nope"},
                    {"startDate": "2020-01-01", "endDate": "2026-01-01"}):
            assert h.handle_get_plan_utilization(bad, ssm_client=ssm)["_status_code"] == 400
        g = h.handle_get_plan_utilization({"month": "2026-11", "group": "pooled"}, ssm_client=ssm)
        assert g["users"] == []


@patch.dict(os.environ, {"ANALYTICS_TABLE": "T", "USER_NAMES_TABLE": ""})
def test_handler_without_pricing_tombstone_and_user_history(ssm):
    from backend.handlers import plan_utilization_handler as h
    none = MagicMock()
    none.exceptions.ParameterNotFound = type("PNF", (Exception,), {})
    none.get_parameter.side_effect = none.exceptions.ParameterNotFound()
    with patch.object(h, "AnalyticsRepository", return_value=_repo({})):
        r = h.handle_get_plan_utilization({"month": "2026-11"}, ssm_client=none)
        assert r["pricingConfigured"] is False and r["tiers"] == []
    with patch.object(h, "AnalyticsRepository", return_value=_repo(_tl())), patch.object(
        h, "_lookup_user_metadata", return_value={"a": {"status": "TOMBSTONED", "displayName": "A"}}
    ):
        r = h.handle_get_plan_utilization({"month": "2026-11"}, ssm_client=ssm)
        assert {t["tier"]: t["active"] for t in r["tiers"]}["POWER"] == 0
    with patch.object(h, "AnalyticsRepository", return_value=_repo(_tl())):
        hist = h.handle_get_plan_utilization({"userId": "a", "months": "2"}, ssm_client=ssm)["history"]
        assert [x["month"] for x in hist] == ["2026-11", "2026-10"]
        assert hist[0]["allowanceCredits"] == 10000 and hist[0]["utilizationPct"] == 7.4 and hist[0]["band"] == "0-25"
        assert h.handle_get_plan_utilization({"userId": ""}, ssm_client=ssm)["_status_code"] == 400


@patch.dict(os.environ, {"ANALYTICS_TABLE": "T", "USER_NAMES_TABLE": ""})
def test_handler_simulation_average_months_and_defaults(ssm):
    from backend.handlers import plan_utilization_handler as h
    ssm.get_parameter.side_effect = lambda Name: (
        (_ for _ in ()).throw(ssm.exceptions.ParameterNotFound()) if "pool" in Name
        else {"Parameter": {"Value": json.dumps(DEFAULT_PLAN_CATALOGUE)}})
    with patch.object(h, "AnalyticsRepository", return_value=_repo(_tl())):
        r = h.handle_get_pool_simulation({}, ssm_client=ssm)
        assert r["month"] == "2026-11" and r["includePending"] is False  # pending excluded by default
        assert r["poolConfig"] == POOL and r["monthsRequested"] == 3
        assert [m["month"] for m in r["months"]] == ["2026-09", "2026-10", "2026-11"]
        assert r["average"]["monthsAveraged"] == 3 and r["average"]["verdict"] == "saves"
        # September: one big Power user, the pool costs more; October and November: it saves.
        assert [m["delta"] > 0 for m in r["months"]] == [True, False, False]
        one = h.handle_get_pool_simulation({"months": "1", "includePending": "true", "seatPrice": "30"}, ssm_client=ssm)
        assert [m["month"] for m in one["months"]] == ["2026-11"] and one["poolConfig"]["seatPrice"] == 30
        dec = h.handle_get_pool_simulation({"month": "2026-12"}, ssm_client=ssm)
        assert dec["months"][-1] == {**dec["months"][-1], "month": "2026-12", "partial": True}
        assert dec["average"]["monthsAveraged"] == 3  # the partial month is shown, not averaged
        for bad in ({"seatPrice": "abc"}, {"creditsPerSeat": "-1"}, {"includePending": "maybe"}, {"months": "0"},
                    {"months": "x"}, {"months": "99"}):
            assert h.handle_get_pool_simulation(bad, ssm_client=ssm)["_status_code"] == 400


def test_pool_pricing_put_validates_saves_and_reads_old_key():
    from backend.handlers import plan_utilization_handler as h
    ssm = MagicMock()
    assert h.handle_put_pool_pricing({"seatPrice": -1}, ssm_client=ssm)["_status_code"] == 400
    ssm.put_parameter.assert_not_called()
    r = h.handle_put_pool_pricing({**POOL, "extra": 1}, ssm_client=ssm)
    assert r["status"] == "valid" and json.loads(ssm.put_parameter.call_args.kwargs["Value"]) == POOL
    ssm2 = MagicMock()
    ssm2.get_parameter.return_value = {"Parameter": {"Value": json.dumps(
        {"seatPrice": 25, "creditsPerSeat": 500, "poolOveragePricePerCredit": 0.05})}}
    assert h.handle_get_pool_pricing(ssm_client=ssm2)["config"]["poolAddOnPricePerCredit"] == 0.05


def test_repository_scan_user_months_folds_per_month():
    from backend.repository.analytics_repository import AnalyticsRepository
    table = MagicMock()
    table.scan.return_value = {"Items": [
        {"PK": "USER#a", "SK": "STATS#DAILY#2026-10-30", "totalCredits": 10, "subscriptionTier": "PRO"},
        {"PK": "USER#a", "SK": "STATS#DAILY#2026-11-01", "totalCredits": 5, "subscriptionTier": "PRO_PLUS"},
        {"PK": "USER#a", "SK": "STATS#DAILY#2026-11-02", "totalCredits": 7, "subscriptionTier": "PRO_PLUS"},
        {"PK": "GLOBAL", "SK": "STATS#DAILY#2026-11-02", "totalCredits": 99},
    ]}
    res = MagicMock()
    res.Table.return_value = table
    out = AnalyticsRepository("T", dynamodb_resource=res).scan_user_months()
    assert sorted(out) == ["2026-10", "2026-11"]
    assert out["2026-10"]["a"]["totalCredits"] == 10 and out["2026-11"]["a"]["totalCredits"] == 12
    assert out["2026-11"]["a"]["subscriptionTier"] == "PRO_PLUS" and out["2026-11"]["a"]["tierChanged"] is False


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
