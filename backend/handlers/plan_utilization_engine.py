"""Pure logic for the plan-utilization view and the pool simulation.

No I/O. Inputs are the per-user dicts produced by
``AnalyticsRepository.scan_user_stats`` and a ``PricingConfig``.
Unknown facts are returned as ``None``, never as 0.
"""

from __future__ import annotations

import math
from typing import Iterable

try:
    from handlers.recommendation_engine import PricingConfig
    from repository.analytics_repository import is_pooling_tier
    from shared.tier_codes import normalize_tier_code
except ImportError:  # package-qualified imports (tests, tooling)
    from backend.handlers.recommendation_engine import PricingConfig
    from backend.repository.analytics_repository import is_pooling_tier
    from shared.tier_codes import normalize_tier_code

BUCKETS = ("0-25", "25-50", "50-75", "75-100", "100+")
PENDING = "pending"
FREE_TIER = "FREE"  # Kiro Free is out of scope for KCA (spec Requirement 11.8)
NO_INDIVIDUAL_LIMIT = 999999

DEFAULT_POOL_CONFIG = {"seatPrice": 20.0, "creditsPerSeat": 500, "poolOveragePricePerCredit": 0.04}


def bucket_for(credits: float, allowance: float) -> str:
    """Bucket of ``credits / allowance``; lower bound inclusive, 100+ starts at 100%."""
    if allowance <= 0:
        raise ValueError("allowance must be positive")
    pct = credits / allowance * 100
    if pct < 25:
        return BUCKETS[0]
    if pct < 50:
        return BUCKETS[1]
    if pct < 75:
        return BUCKETS[2]
    if pct < 100:
        return BUCKETS[3]
    return BUCKETS[4]


def _credits(u: dict) -> float:
    """Individual credits of a user; rows from before pooling carry only totals."""
    return float(u.get("individualCredits", u.get("totalCredits", 0)) or 0)


def merge_months(months: list[list[dict]]) -> list[dict]:
    """Merge per-month user lists into one list with monthly-average credits.

    Credits are averaged over the months in which the user was present; tier
    and plan facts come from the user's latest month. ``months`` is ordered
    oldest first.
    """
    if len(months) == 1:
        return months[0]
    seen: dict[str, list[dict]] = {}
    for users in months:
        for u in users:
            seen.setdefault(u.get("userId", ""), []).append(u)
    merged = []
    for rows in seen.values():
        out = dict(rows[-1])
        n = len(rows)
        out["individualCredits"] = sum(_credits(r) for r in rows) / n
        out["pooledCredits"] = sum(float(r.get("pooledCredits", 0) or 0) for r in rows) / n
        out["tierChanged"] = bool(out.get("tierChanged")) or len({
            normalize_tier_code(r.get("subscriptionTier")) for r in rows} - {""}) > 1
        merged.append(out)
    return merged


def _tier_index(pricing: PricingConfig) -> dict[str, tuple[str, float, float]]:
    """Normalized code -> (configured name, allowance, monthly price), ascending price."""
    return {
        normalize_tier_code(t.name): (t.name, float(t.included_credits), float(t.monthly_price))
        for t in sorted(pricing.tiers, key=lambda t: t.monthly_price)
    }


def classify_users(
    users: Iterable[dict],
    pricing: PricingConfig,
    pending: Iterable[dict] = (),
) -> dict:
    """Bucket every individual-plan user and count the groups left out.

    ``users`` have activity in the month. ``pending`` are subscribers without
    activity in it (``userId``, ``displayName``, ``subscriptionTier``). Each
    user lands in exactly one place: a tier bucket, pending, ``pooled``,
    ``ambiguous``, ``unknownTier`` or ``excluded`` (Free).
    """
    index = _tier_index(pricing)
    tiers = {
        code: {"tier": code, "name": name, "allowanceCredits": allow, "monthlyPrice": price,
               "buckets": {b: [] for b in BUCKETS}, PENDING: []}
        for code, (name, allow, price) in index.items()
    }
    out = {
        "tiers": tiers,
        "pooled": {"users": 0, "pooledCredits": 0.0, "priorIndividualCredits": 0.0},
        "ambiguousUsers": 0,
        "unknownTier": {"users": 0, "credits": 0.0},
        "excludedOutOfScope": 0,
    }
    for u in users:
        code = normalize_tier_code(u.get("subscriptionTier"))
        if code == FREE_TIER:
            out["excludedOutOfScope"] += 1
        elif is_pooling_tier(code):
            out["pooled"]["users"] += 1
            out["pooled"]["pooledCredits"] += float(u.get("pooledCredits", 0) or 0)
            out["pooled"]["priorIndividualCredits"] += float(u.get("individualCredits", 0) or 0)
        elif u.get("planAmbiguous"):
            out["ambiguousUsers"] += 1
        elif code not in tiers:
            out["unknownTier"]["users"] += 1
            out["unknownTier"]["credits"] += _credits(u)
        else:
            c = _credits(u)
            allow = tiers[code]["allowanceCredits"]
            limit = u.get("usageLimit")
            tiers[code]["buckets"][bucket_for(c, allow)].append({
                "userId": u.get("userId", ""),
                "displayName": u.get("displayName") or u.get("userName") or u.get("userId", ""),
                "credits": c,
                "utilizationPct": round(c / allow * 100, 1),
                "tierChanged": bool(u.get("tierChanged")),
                "usageLimit": None if limit is None else float(limit),
                "overageEnabled": u.get("overageEnabled"),
            })
    for p in pending:
        code = normalize_tier_code(p.get("subscriptionTier"))
        if code == FREE_TIER:
            out["excludedOutOfScope"] += 1
        elif code in tiers:
            tiers[code][PENDING].append({
                "userId": p.get("userId", ""),
                "displayName": p.get("displayName") or p.get("userId", ""),
                "credits": 0.0, "utilizationPct": 0.0, "tierChanged": False,
                "usageLimit": None, "overageEnabled": None,
            })
    return out


def tier_rows(classification: dict) -> list[dict]:
    """Per-tier counts and credit totals (no user lists), cheapest tier first."""
    rows = []
    for t in classification["tiers"].values():
        allow = t["allowanceCredits"]
        active = [u for b in BUCKETS for u in t["buckets"][b]]
        pending = len(t[PENDING])
        used = sum(min(u["credits"], allow) for u in active)
        over = sum(max(u["credits"] - allow, 0.0) for u in active)
        rows.append({
            "tier": t["tier"], "name": t["name"], "allowanceCredits": allow,
            "monthlyPrice": t["monthlyPrice"],
            "total": len(active) + pending, "active": len(active), "pending": pending,
            "buckets": {b: len(t["buckets"][b]) for b in BUCKETS},
            "usedCredits": round(used, 2), "overageCredits": round(over, 2),
            "unusedCredits": round(allow * (len(active) + pending) - used, 2),
            "tierChangedUsers": sum(1 for u in active if u["tierChanged"]),
        })
    return rows


def bucket_users(classification: dict, tier: str, bucket: str) -> list[dict] | None:
    """Users of one tier and bucket (or ``pending``); None for an unknown tier/bucket."""
    t = classification["tiers"].get(normalize_tier_code(tier))
    if t is None or (bucket != PENDING and bucket not in BUCKETS):
        return None
    users = t[PENDING] if bucket == PENDING else t["buckets"][bucket]
    return sorted(users, key=lambda u: -u["credits"])


def _limit(u: dict) -> float | None:
    """Known individual limit, or None (unknown or no limit)."""
    lim = u.get("usageLimit")
    return None if lim is None or float(lim) == NO_INDIVIDUAL_LIMIT else float(lim)


def simulate_pool(
    classification: dict,
    pricing: PricingConfig,
    pool: dict,
    include_pending: bool = True,
) -> dict:
    """Compare the observed individual cost with a pooled cost for the same usage."""
    rate = float(pricing.overage_price_per_credit)
    seat_price = float(pool["seatPrice"])
    per_seat = float(pool["creditsPerSeat"])
    pool_rate = float(pool["poolOveragePricePerCredit"])

    seats = 0
    consumed = 0.0
    base = 0.0
    over_known = 0.0   # overage cost of users whose flag is known
    over_unknown = 0.0  # extra overage cost if every unknown flag were enabled
    unknown_users = 0
    capped = 0
    limits_unknown = False
    per_tier = []
    for t in classification["tiers"].values():
        allow, price = t["allowanceCredits"], t["monthlyPrice"]
        users = [u for b in BUCKETS for u in t["buckets"][b]]
        n_pending = len(t[PENDING]) if include_pending else 0
        t_consumed = sum(u["credits"] for u in users)
        t_cost = price * (len(users) + n_pending)
        t_over_known = t_over_unknown = 0.0
        for u in users:
            eff = u["credits"]
            lim = _limit(u)
            limits_unknown = limits_unknown or (u["usageLimit"] is None)
            if lim is not None and eff > lim:
                eff, capped = lim, capped + 1
            over = max(eff - allow, 0.0) * rate
            flag = u["overageEnabled"]
            if flag is True:
                t_over_known += over
            elif flag is None and over > 0:
                t_over_unknown += over
                unknown_users += 1
        seats += len(users) + n_pending
        consumed += t_consumed
        base += t_cost
        over_known += t_over_known
        over_unknown += t_over_unknown
        per_tier.append({"tier": t["tier"], "seats": len(users) + n_pending,
                         "consumedCredits": round(t_consumed, 2),
                         "currentCost": round(t_cost + t_over_known, 2)})

    known = unknown_users == 0
    cur_min = base + over_known
    cur_max = cur_min + over_unknown
    capacity = seats * per_seat
    extra = max(consumed - capacity, 0.0)
    pooled_total = seats * seat_price + extra * pool_rate
    return {
        "seats": seats,
        "current": {
            "cost": round(cur_min, 2) if known else None,
            "overageCost": round(over_known, 2) if known else None,
            "overageKnown": known,
            "costRange": {"min": round(cur_min, 2), "max": round(cur_max, 2)},
            "cappedUsers": capped,
            "unknownOverageUsers": unknown_users,
        },
        "pooled": {
            "seatCost": round(seats * seat_price, 2),
            "capacityCredits": round(capacity, 2),
            "consumedCredits": round(consumed, 2),
            "spareCredits": round(max(capacity - consumed, 0.0), 2),
            "extraCreditsNeeded": round(extra, 2),
            "overageCost": round(extra * pool_rate, 2),
            "totalCost": round(pooled_total, 2),
            "breakEvenCreditsPerSeat": math.ceil(consumed / seats) if seats else None,
            "addOnCredits": "not_included",
        },
        "delta": round(pooled_total - cur_min, 2) if known else None,
        "deltaRange": {"min": round(pooled_total - cur_max, 2), "max": round(pooled_total - cur_min, 2)},
        "perTier": per_tier,
        "assumptions": ["observedUsageUnchanged", "addOnCreditsUnknown", "pricesFromConfiguration"]
        + (["limitsUnknownNotCapped"] if limits_unknown else []),
    }


def validate_pool_config(cfg: dict) -> tuple[bool, str]:
    """Validate a pool configuration dict (all three fields are required and positive)."""
    if not isinstance(cfg, dict):
        return False, "Body must be an object"
    for key in DEFAULT_POOL_CONFIG:
        v = cfg.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
            return False, f"{key} must be a positive number"
        if v > 1_000_000:
            return False, f"{key} is too large"
    return True, ""
