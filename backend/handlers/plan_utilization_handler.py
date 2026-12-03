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
DEFAULT_SIM_MONTHS = 3
# shortcut: one whole-table scan per request (folded per month); add a stored
# monthly summary item when the user count makes this slower than ~3 s.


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


def _month_index(month: str) -> int:
    return int(month[:4]) * 12 + int(month[5:7]) - 1


def _is_partial(month: str, today: date | None = None) -> bool:
    """A month is partial while it is still in progress (or in the future)."""
    return month >= (today or date.today()).isoformat()[:7]


def _default_month(available: list[str]) -> str:
    """Latest closed month with data; else the latest month with data; else this month."""
    closed = [m for m in available if not _is_partial(m)]
    if closed:
        return closed[-1]
    return available[-1] if available else date.today().isoformat()[:7]


def _periods(query: dict, available: list[str]) -> list[str]:
    """Resolve the query into the ordered calendar months of the period."""
    start_q, end_q, month_q = query.get("startDate"), query.get("endDate"), query.get("month")
    if start_q or end_q:
        if not (start_q and end_q):
            raise _BadRequest("startDate and endDate must be given together")
        start, end = _parse_date(start_q), _parse_date(end_q)
        if end < start:
            raise _BadRequest("endDate must not be before startDate")
        first, last = start.isoformat()[:7], end.isoformat()[:7]
    else:
        if month_q is None:
            month_q = _default_month(available)
        if not MONTH_RE.match(str(month_q)):
            raise _BadRequest("month must be YYYY-MM")
        first = last = str(month_q)
    out = []
    y, m = int(first[:4]), int(first[5:])
    while f"{y:04d}-{m:02d}" <= last:
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    if len(out) > MAX_MONTHS:
        raise _BadRequest(f"range is limited to {MAX_MONTHS} months")
    return out


def _int_param(q: dict, name: str, default: int, low: int, high: int) -> int:
    raw = q.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise _BadRequest(f"{name} must be an integer")
    if not low <= value <= high:
        raise _BadRequest(f"{name} must be between {low} and {high}")
    return value


def _pending_for(timeline: dict, period: list[str]) -> list[dict]:
    """Subscribers seen in an earlier month and absent from the period.

    The plan is the one of their last month of use; people whose last known
    plan is pooled or unclear are not pending. ``monthsSinceLastUse`` counts
    from that month to the end of the period.
    """
    end = period[-1]
    active = {uid for m in period for uid in timeline.get(m, {})}
    last: dict[str, tuple[str, dict]] = {}
    for m in sorted(timeline):
        if m >= period[0]:
            break
        for uid, entry in timeline[m].items():
            if uid not in active:
                last[uid] = (m, entry)
    out = []
    for uid, (m, e) in last.items():
        if e.get("planAmbiguous") or is_pooling_tier(e.get("subscriptionTier")):
            continue
        out.append({
            **e, "lastUseMonth": m,
            "monthsSinceLastUse": _month_index(end) - _month_index(m),
        })
    return out


def _tomb_filter(users: list[dict], meta: dict) -> list[dict]:
    return [u for u in users if meta.get(u["userId"], {}).get("status", "ACTIVE") != "TOMBSTONED"]


def _named(u: dict, meta: dict) -> dict:
    m = meta.get(u["userId"], {})
    return {**u, "displayName": m.get("displayName") or u.get("displayName") or u.get("userName") or u["userId"]}


def _classify_period(timeline: dict, period: list[str], pricing, meta: dict) -> dict:
    active = engine.merge_months([list(timeline.get(m, {}).values()) for m in period])
    pending = _pending_for(timeline, period)
    return engine.classify_users(
        [_named(u, meta) for u in _tomb_filter(active, meta)],
        pricing,
        [_named(u, meta) for u in _tomb_filter(pending, meta)],
    )


def _load(query: dict, dynamodb_resource, ssm_client, dynamodb_client, extra_months: int = 0) -> dict:
    """Read pricing and usage once; shared by every endpoint.

    ``extra_months`` asks for that many closed months up to the selected one
    (for the simulation average); the names/tombstones of every user in them
    are looked up once.
    """
    try:
        config = _read_pricing_config(ssm_client)
    except ValueError:
        raise _BadRequest("Pricing configuration is corrupted. Please reconfigure.")
    repo = AnalyticsRepository(
        os.environ.get("ANALYTICS_TABLE", "Analytics_Table"), dynamodb_resource=dynamodb_resource
    )
    timeline = repo.scan_user_months()
    available = sorted(timeline)
    period = _periods(query, available)
    base = {
        "month": period[-1], "periodMonths": len(period),
        "partialMonth": _is_partial(period[-1]),
        "defaultMonth": _default_month(available),
        "availableMonths": [{"month": m, "partial": _is_partial(m)} for m in reversed(available)],
        "pricingConfigured": config is not None,
    }
    if config is None:
        return {"base": base, "pricing": None}
    pricing = parse_pricing_config(config)

    window: list[str] = []
    if extra_months:
        closed = [m for m in available if m <= period[-1] and not _is_partial(m)]
        window = closed[-extra_months:]
        if _is_partial(period[-1]) and period[-1] not in window:
            window.append(period[-1])
    needed = set(period) | set(window)
    ids = {uid for m in needed for uid in timeline.get(m, {})}
    for m in needed:
        ids |= {u["userId"] for u in _pending_for(timeline, [m])}
    meta = _lookup_user_metadata(sorted(ids), dynamodb_client)
    return {
        "base": base, "pricing": pricing, "timeline": timeline, "period": period,
        "window": window, "meta": meta,
        "classification": _classify_period(timeline, period, pricing, meta),
    }


def _history_for_user(timeline: dict, pricing, user_id: str, months: int) -> list[dict]:
    index = {normalize_tier_code(t.name): t for t in pricing.tiers} if pricing else {}
    rows = []
    for m in sorted(timeline, reverse=True):
        e = timeline[m].get(user_id)
        if e is None:
            continue
        code = normalize_tier_code(e.get("subscriptionTier"))
        t = index.get(code)
        credits = float(e.get("individualCredits", e.get("totalCredits", 0)) or 0)
        allow = float(t.included_credits) if t else None
        rows.append({
            "month": m, "partial": _is_partial(m), "tier": code or None,
            "allowanceCredits": allow, "credits": round(credits, 2),
            "pooledCredits": round(float(e.get("pooledCredits", 0) or 0), 2),
            "utilizationPct": round(credits / allow * 100, 1) if allow else None,
            "band": engine.bucket_for(credits, allow) if allow else None,
            "overageCredits": round(max(credits - allow, 0.0), 2) if allow else None,
            "pooled": is_pooling_tier(code),
        })
        if len(rows) >= months:
            break
    return rows


def handle_get_plan_utilization(
    query_params: dict | None, dynamodb_resource=None, ssm_client=None, dynamodb_client=None
) -> dict:
    """GET /api/usage/plan-utilization.

    Aggregates by default. ``bucket``+``tier`` lists one bucket's users,
    ``group`` lists a group left out of the charts, ``userId`` returns that
    user's plan history.
    """
    q = query_params or {}
    try:
        bucket, tier, group, user_id = q.get("bucket"), q.get("tier"), q.get("group"), q.get("userId")
        if (bucket is None) != (tier is None):
            raise _BadRequest("bucket and tier must be given together")
        if user_id is not None and (not isinstance(user_id, str) or not user_id or len(user_id) > 128):
            raise _BadRequest("userId is invalid")
        history_months = _int_param(q, "months", 6, 1, 24)
        ctx = _load(q, dynamodb_resource, ssm_client, dynamodb_client)
    except _BadRequest as exc:
        return _err(400, "BadRequest", str(exc))
    except Exception:
        logger.exception("plan utilization failed")
        return _err(500, "InternalError", "Could not compute plan utilization.")
    base = ctx["base"]
    if user_id is not None:
        timeline = ctx.get("timeline")
        if timeline is None:  # pricing missing: the history still shows credits
            try:
                timeline = AnalyticsRepository(
                    os.environ.get("ANALYTICS_TABLE", "Analytics_Table"), dynamodb_resource=dynamodb_resource
                ).scan_user_months()
            except Exception:
                logger.exception("plan history failed")
                return _err(500, "InternalError", "Could not compute plan utilization.")
        return {"userId": user_id, "pricingConfigured": base["pricingConfigured"],
                "history": _history_for_user(timeline, ctx["pricing"], user_id, history_months)}
    if ctx["pricing"] is None:
        return {**base, "tiers": [], "pooled": None, "ambiguousUsers": 0,
                "unknownTier": None, "excludedOutOfScope": 0}
    cls = ctx["classification"]
    if group is not None:
        users = engine.group_users(cls, group)
        if users is None:
            return _err(400, "BadRequest", "Unknown group")
        return {"month": base["month"], "group": group, "users": users}
    if bucket is not None:
        users = engine.bucket_users(cls, tier, bucket, ctx["pricing"])
        if users is None:
            return _err(400, "BadRequest", "Unknown bucket or tier")
        return {"month": base["month"], "tier": normalize_tier_code(tier), "bucket": bucket, "users": users}
    return {
        **base,
        "tiers": engine.tier_rows(cls),
        "pooled": {k: round(v, 2) if isinstance(v, float) else v for k, v in cls["pooled"].items()},
        "ambiguousUsers": cls["ambiguousUsers"],
        "unknownTier": {"users": cls["unknownTier"]["users"], "credits": round(cls["unknownTier"]["credits"], 2)},
        "excludedOutOfScope": cls["excludedOutOfScope"],
        "excludedCredits": round(cls["excludedCredits"], 2),
    }


def _read_pool_config(ssm_client=None) -> dict:
    ssm = ssm_client or boto3.client("ssm")
    try:
        resp = ssm.get_parameter(Name=os.environ.get("SSM_POOL_PRICING", POOL_SSM_PATH))
        saved = engine.normalize_pool_config(json.loads(resp["Parameter"]["Value"]))
    except ssm.exceptions.ParameterNotFound:
        return dict(engine.DEFAULT_POOL_CONFIG)
    except json.JSONDecodeError:
        logger.error("Invalid JSON in pool pricing SSM parameter")
        return dict(engine.DEFAULT_POOL_CONFIG)
    return {**engine.DEFAULT_POOL_CONFIG, **{k: saved[k] for k in engine.DEFAULT_POOL_CONFIG if k in saved}}


def _override(q: dict, cfg: dict) -> dict:
    """Apply what-if overrides (never saved), validating each value."""
    names = {"seatPrice": "seatPrice", "creditsPerSeat": "creditsPerSeat", "poolAddOnPrice": "poolAddOnPricePerCredit"}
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
    """GET /api/usage/pool-simulation.

    Simulates the last ``months`` (default 3) closed months up to the selected
    one, month by month, and averages them for the verdict. Pending subscribers
    are left out unless ``includePending=true``.
    """
    q = query_params or {}
    try:
        pending_flag = str(q.get("includePending", "false")).lower()
        if pending_flag not in ("true", "false"):
            raise _BadRequest("includePending must be true or false")
        n_months = _int_param(q, "months", DEFAULT_SIM_MONTHS, 1, MAX_MONTHS)
        pool = _override(q, _read_pool_config(ssm_client))
        ctx = _load(q, dynamodb_resource, ssm_client, dynamodb_client, extra_months=n_months)
    except _BadRequest as exc:
        return _err(400, "BadRequest", str(exc))
    except Exception:
        logger.exception("pool simulation failed")
        return _err(500, "InternalError", "Could not compute the pool simulation.")
    base = ctx["base"]
    if ctx["pricing"] is None:
        return {**base, "simulation": None}
    include = pending_flag == "true"
    results = []
    for m in ctx["window"]:
        cls = _classify_period(ctx["timeline"], [m], ctx["pricing"], ctx["meta"])
        results.append({"month": m, "partial": _is_partial(m),
                        "sim": engine.simulate_pool(cls, ctx["pricing"], pool, include)})
    selected = engine.simulate_pool(ctx["classification"], ctx["pricing"], pool, include)
    return {
        **base, "includePending": include, "monthsRequested": n_months, "poolConfig": pool,
        "selected": selected,
        "months": [{"month": r["month"], "partial": r["partial"],
                    "currentCost": r["sim"]["current"]["cost"],
                    "pooledCost": r["sim"]["pooled"]["totalCost"], "delta": r["sim"]["delta"]}
                   for r in results],
        "average": engine.summarize_months(results),
        "assumptions": ["sameConsumptionBase", "observedUsageUnchanged", "addOnCreditsAssumed",
                        "pricesFromConfiguration"],
    }


def handle_get_pool_pricing(ssm_client=None) -> dict:
    """GET /api/config/pool-pricing (saved values merged over the defaults)."""
    return {"config": _read_pool_config(ssm_client)}


def handle_put_pool_pricing(body: dict, ssm_client=None) -> dict:
    """PUT /api/config/pool-pricing."""
    ok, msg = engine.validate_pool_config(body)
    if not ok:
        return _err(400, "BadRequest", msg)
    body = engine.normalize_pool_config(body)
    cfg = {k: body[k] for k in engine.DEFAULT_POOL_CONFIG}
    (ssm_client or boto3.client("ssm")).put_parameter(
        Name=os.environ.get("SSM_POOL_PRICING", POOL_SSM_PATH),
        Value=json.dumps(cfg), Type="String", Overwrite=True,
    )
    return {"status": "valid", "config": cfg}
