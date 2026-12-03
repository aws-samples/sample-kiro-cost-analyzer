"""Handlers for the plan-utilization view and the pool simulation.

GET /api/usage/plan-utilization, GET /api/usage/pool-simulation and
GET/PUT /api/config/pool-pricing. All numbers come from the existing
STATS#DAILY# items through ``scan_user_stats``; nothing is written to the
analytics table.
"""

from __future__ import annotations

import calendar
import json
import logging
import os
import re
from datetime import date

import boto3

try:
    from handlers import plan_utilization_engine as engine
    from handlers.recommendation_engine import parse_pricing_config
    from handlers.recommendation_handler import _read_pricing_config
    from handlers.usage_handler import _lookup_user_metadata
    from repository.analytics_repository import AnalyticsRepository, is_pooling_tier
except ImportError:
    from backend.handlers import plan_utilization_engine as engine
    from backend.handlers.recommendation_engine import parse_pricing_config
    from backend.handlers.recommendation_handler import _read_pricing_config
    from backend.handlers.usage_handler import _lookup_user_metadata
    from backend.repository.analytics_repository import AnalyticsRepository, is_pooling_tier
from shared.tier_codes import normalize_tier_code

logger = logging.getLogger(__name__)

POOL_SSM_PATH = "/kiro-cost-analyzer/pool-pricing"
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
MAX_MONTHS = 12
# shortcut: one whole-table scan per month plus one lifetime scan; add a stored
# monthly summary item when the user count makes this slower than ~3 s.
SCAN_LIMIT = 1_000_000


class _BadRequest(Exception):
    pass


def _err(status: int, error: str, message: str) -> dict:
    return {"_status_code": status, "error": error, "message": message}


def _month_bounds(month: str) -> tuple[date, date]:
    y, m = int(month[:4]), int(month[5:])
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise _BadRequest("startDate and endDate must be YYYY-MM-DD") from exc


def _periods(query: dict, summaries: dict) -> list[tuple[str, date, date]]:
    """Resolve the query into ordered (label, start, end) calendar-month periods."""
    start_q, end_q, month_q = query.get("startDate"), query.get("endDate"), query.get("month")
    if start_q or end_q:
        if not (start_q and end_q):
            raise _BadRequest("startDate and endDate must be given together")
        start, end = _parse_date(start_q), _parse_date(end_q)
        if end < start:
            raise _BadRequest("endDate must not be before startDate")
    else:
        if month_q is None:
            lasts = [s.get("lastActiveDate") for s in summaries.values() if s.get("lastActiveDate")]
            month_q = max(lasts)[:7] if lasts else date.today().isoformat()[:7]
        if not MONTH_RE.match(str(month_q)):
            raise _BadRequest("month must be YYYY-MM")
        start, end = _month_bounds(month_q)
    out = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        first, last = _month_bounds(f"{y:04d}-{m:02d}")
        out.append((f"{y:04d}-{m:02d}", max(first, start), min(last, end)))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    if len(out) > MAX_MONTHS:
        raise _BadRequest(f"range is limited to {MAX_MONTHS} months")
    return out


def _available_months(summaries: dict) -> list[str]:
    months: set[str] = set()
    for s in summaries.values():
        first, last = s.get("firstActiveDate"), s.get("lastActiveDate")
        if not (first and last):
            continue
        y, m = int(first[:4]), int(first[5:7])
        while f"{y:04d}-{m:02d}" <= last[:7]:
            months.add(f"{y:04d}-{m:02d}")
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return sorted(months, reverse=True)


def _load(query: dict, dynamodb_resource, ssm_client, dynamodb_client) -> dict:
    """Read pricing and usage and classify users; shared by every endpoint."""
    try:
        config = _read_pricing_config(ssm_client)
    except ValueError:
        raise _BadRequest("Pricing configuration is corrupted. Please reconfigure.")
    repo = AnalyticsRepository(
        os.environ.get("ANALYTICS_TABLE", "Analytics_Table"), dynamodb_resource=dynamodb_resource
    )
    summaries = repo.scan_activity_summaries()
    periods = _periods(query, summaries)
    base = {
        "month": periods[-1][0], "periodMonths": len(periods),
        "partialMonth": periods[-1][2] >= date.today(),
        "availableMonths": _available_months(summaries),
        "pricingConfigured": config is not None,
    }
    if config is None:
        return {"base": base, "pricing": None}
    pricing = parse_pricing_config(config)

    months = [
        repo.scan_user_stats(limit=SCAN_LIMIT, start_date=s.isoformat(), end_date=e.isoformat())["users"]
        for _, s, e in periods
    ]
    active = engine.merge_months(months)
    active_ids = {u["userId"] for u in active}
    end_all = periods[-1][2].isoformat()
    pending_raw = []
    for u in repo.scan_user_stats(limit=SCAN_LIMIT, end_date=end_all)["users"]:
        uid = u["userId"]
        if uid in active_ids or u.get("planAmbiguous") or is_pooling_tier(u.get("subscriptionTier")):
            continue
        first = (summaries.get(uid) or {}).get("firstActiveDate")
        if first and first > end_all:
            continue  # not a subscriber yet in the selected period
        pending_raw.append(u)

    meta = _lookup_user_metadata([u["userId"] for u in active + pending_raw], dynamodb_client)

    def live(u: dict) -> bool:
        return meta.get(u["userId"], {}).get("status", "ACTIVE") != "TOMBSTONED"

    def named(u: dict) -> dict:
        m = meta.get(u["userId"], {})
        return {**u, "displayName": m.get("displayName") or u.get("displayName") or u.get("userName") or u["userId"]}

    classification = engine.classify_users(
        [named(u) for u in active if live(u)], pricing, [named(u) for u in pending_raw if live(u)]
    )
    return {"base": base, "pricing": pricing, "classification": classification}


def handle_get_plan_utilization(
    query_params: dict | None, dynamodb_resource=None, ssm_client=None, dynamodb_client=None
) -> dict:
    """GET /api/usage/plan-utilization (aggregates, or one bucket's users)."""
    q = query_params or {}
    try:
        bucket, tier = q.get("bucket"), q.get("tier")
        if (bucket is None) != (tier is None):
            raise _BadRequest("bucket and tier must be given together")
        ctx = _load(q, dynamodb_resource, ssm_client, dynamodb_client)
    except _BadRequest as exc:
        return _err(400, "BadRequest", str(exc))
    except Exception:
        logger.exception("plan utilization failed")
        return _err(500, "InternalError", "Could not compute plan utilization.")
    base = ctx["base"]
    if ctx["pricing"] is None:
        return {**base, "tiers": [], "pooled": None, "ambiguousUsers": 0,
                "unknownTier": None, "excludedOutOfScope": 0}
    cls = ctx["classification"]
    if bucket is not None:
        users = engine.bucket_users(cls, tier, bucket)
        if users is None:
            return _err(400, "BadRequest", "Unknown bucket or tier")
        return {"month": base["month"], "tier": normalize_tier_code(tier), "bucket": bucket,
                "users": [{k: v for k, v in u.items() if k != "overageEnabled"} for u in users]}
    return {
        **base,
        "tiers": engine.tier_rows(cls),
        "pooled": {k: round(v, 2) if isinstance(v, float) else v for k, v in cls["pooled"].items()},
        "ambiguousUsers": cls["ambiguousUsers"],
        "unknownTier": {"users": cls["unknownTier"]["users"], "credits": round(cls["unknownTier"]["credits"], 2)},
        "excludedOutOfScope": cls["excludedOutOfScope"],
    }


def _read_pool_config(ssm_client=None) -> dict:
    ssm = ssm_client or boto3.client("ssm")
    try:
        resp = ssm.get_parameter(Name=os.environ.get("SSM_POOL_PRICING", POOL_SSM_PATH))
        saved = json.loads(resp["Parameter"]["Value"])
    except ssm.exceptions.ParameterNotFound:
        return dict(engine.DEFAULT_POOL_CONFIG)
    except json.JSONDecodeError:
        logger.error("Invalid JSON in pool pricing SSM parameter")
        return dict(engine.DEFAULT_POOL_CONFIG)
    return {**engine.DEFAULT_POOL_CONFIG, **{k: saved[k] for k in engine.DEFAULT_POOL_CONFIG if k in saved}}


def _override(q: dict, cfg: dict) -> dict:
    """Apply what-if overrides (never saved), validating each value."""
    names = {"seatPrice": "seatPrice", "creditsPerSeat": "creditsPerSeat", "poolOveragePrice": "poolOveragePricePerCredit"}
    out = dict(cfg)
    for param, key in names.items():
        if param in q:
            try:
                out[key] = float(q[param])
            except (TypeError, ValueError):
                raise _BadRequest(f"{param} must be a number")
    ok, msg = engine.validate_pool_config(out)
    if not ok:
        raise _BadRequest(msg)
    return out


def handle_get_pool_simulation(
    query_params: dict | None, dynamodb_resource=None, ssm_client=None, dynamodb_client=None
) -> dict:
    """GET /api/usage/pool-simulation."""
    q = query_params or {}
    try:
        pending_flag = str(q.get("includePending", "true")).lower()
        if pending_flag not in ("true", "false"):
            raise _BadRequest("includePending must be true or false")
        pool = _override(q, _read_pool_config(ssm_client))
        ctx = _load(q, dynamodb_resource, ssm_client, dynamodb_client)
    except _BadRequest as exc:
        return _err(400, "BadRequest", str(exc))
    except Exception:
        logger.exception("pool simulation failed")
        return _err(500, "InternalError", "Could not compute the pool simulation.")
    base = ctx["base"]
    if ctx["pricing"] is None:
        return {**base, "simulation": None}
    sim = engine.simulate_pool(ctx["classification"], ctx["pricing"], pool, pending_flag == "true")
    return {**base, "includePending": pending_flag == "true", "poolConfig": pool, **sim}


def handle_get_pool_pricing(ssm_client=None) -> dict:
    """GET /api/config/pool-pricing (saved values merged over the defaults)."""
    return {"config": _read_pool_config(ssm_client)}


def handle_put_pool_pricing(body: dict, ssm_client=None) -> dict:
    """PUT /api/config/pool-pricing."""
    ok, msg = engine.validate_pool_config(body)
    if not ok:
        return _err(400, "BadRequest", msg)
    cfg = {k: body[k] for k in engine.DEFAULT_POOL_CONFIG}
    (ssm_client or boto3.client("ssm")).put_parameter(
        Name=os.environ.get("SSM_POOL_PRICING", POOL_SSM_PATH),
        Value=json.dumps(cfg), Type="String", Overwrite=True,
    )
    return {"status": "valid", "config": cfg}
