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

# Pool add-on credits are bought separately (valid 12 months); 0.04 is the price of
# the individual add-on credit and is an assumption for the pool.
DEFAULT_POOL_CONFIG = {"seatPrice": 20.0, "creditsPerSeat": 500, "poolAddOnPricePerCredit": 0.04}
# A user with no tier and this usage limit is the Free plan, which is out of scope.
FREE_USAGE_LIMIT = 50
# Merged display bucket: 75-100 and 100+ together (customer dashboard layout).
BUCKET_75_UP = "75+"
DRILL_GROUPS = ("unknown", "ambiguous", "pooled", "excluded")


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


def _is_probable_free(u: dict, code: str) -> bool:
    lim = u.get("usageLimit")
    return code == "" and lim is not None and float(lim) == FREE_USAGE_LIMIT


def _brief(u: dict, credits: float | None = None) -> dict:
    return {
        "userId": u.get("userId", ""),
        "displayName": u.get("displayName") or u.get("userName") or u.get("userId", ""),
        "credits": _credits(u) if credits is None else credits,
        "tier": u.get("subscriptionTier") or "",
        "usageLimit": None if u.get("usageLimit") is None else float(u["usageLimit"]),
    }


def classify_users(
    users: Iterable[dict],
    pricing: PricingConfig,
    pending: Iterable[dict] = (),
) -> dict:
    """Bucket every individual-plan user and count the groups left out.

    ``users`` have activity in the month. ``pending`` are subscribers without
    activity in it (``userId``, ``displayName``, ``subscriptionTier``,
    ``lastUseMonth``, ``monthsSinceLastUse``). Each user lands in exactly one
    place: a tier bucket, pending, ``pooled``, ``ambiguous``, ``unknownTier``
    or ``excluded`` (Free, or a blank tier with the Free usage limit).
    """
    index = _tier_index(pricing)
    tiers = {
        code: {"tier": code, "name": name, "allowanceCredits": allow, "monthlyPrice": price,
               "buckets": {b: [] for b in BUCKETS}, PENDING: []}
        for code, (name, allow, price) in index.items()
    }
    groups: dict[str, list[dict]] = {g: [] for g in DRILL_GROUPS}
    out = {
        "tiers": tiers,
        "groups": groups,
        "pooled": {"users": 0, "pooledCredits": 0.0, "priorIndividualCredits": 0.0},
        "ambiguousUsers": 0,
        "unknownTier": {"users": 0, "credits": 0.0},
        "excludedOutOfScope": 0,
        "excludedCredits": 0.0,
    }
    for u in users:
        code = normalize_tier_code(u.get("subscriptionTier"))
        if code == FREE_TIER or _is_probable_free(u, code):
            out["excludedOutOfScope"] += 1
            out["excludedCredits"] += _credits(u)
            groups["excluded"].append(_brief(u))
        elif is_pooling_tier(code):
            pooled = float(u.get("pooledCredits", 0) or 0)
            out["pooled"]["users"] += 1
            out["pooled"]["pooledCredits"] += pooled
            out["pooled"]["priorIndividualCredits"] += float(u.get("individualCredits", 0) or 0)
            groups["pooled"].append(_brief(u, pooled))
        elif u.get("planAmbiguous"):
            out["ambiguousUsers"] += 1
            groups["ambiguous"].append(_brief(u))
        elif code not in tiers:
            out["unknownTier"]["users"] += 1
            out["unknownTier"]["credits"] += _credits(u)
            groups["unknown"].append(_brief(u))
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
        if code == FREE_TIER or _is_probable_free(p, code):
            out["excludedOutOfScope"] += 1
        elif code in tiers:
            tiers[code][PENDING].append({
                "userId": p.get("userId", ""),
                "displayName": p.get("displayName") or p.get("userId", ""),
                "credits": 0.0, "utilizationPct": 0.0, "tierChanged": False,
                "usageLimit": None, "overageEnabled": None,
                "lastUseMonth": p.get("lastUseMonth"),
                "monthsSinceLastUse": p.get("monthsSinceLastUse"),
            })
    return out


def tier_rows(classification: dict) -> list[dict]:
    """Per-tier counts and credit totals (no user lists), cheapest tier first.

    Unused credits and their dollar value count active users only: a pending
    subscriber may not hold a seat any more, so it is reported apart.
    """
    rows = []
    for t in classification["tiers"].values():
        allow, price = t["allowanceCredits"], t["monthlyPrice"]
        active = [u for b in BUCKETS for u in t["buckets"][b]]
        pending = len(t[PENDING])
        used = sum(min(u["credits"], allow) for u in active)
        total_credits = sum(u["credits"] for u in active)
        over = sum(max(u["credits"] - allow, 0.0) for u in active)
        unused = allow * len(active) - used
        rows.append({
            "tier": t["tier"], "name": t["name"], "allowanceCredits": allow,
            "monthlyPrice": price,
            "total": len(active) + pending, "active": len(active), "pending": pending,
            "buckets": {b: len(t["buckets"][b]) for b in BUCKETS},
            "usedCredits": round(used, 2), "overageCredits": round(over, 2),
            "unusedCredits": round(unused, 2),
            "unusedValue": round(unused / allow * price, 2) if allow else 0.0,
            "avgUtilizationPct": round(total_credits / (allow * len(active)) * 100, 1) if active else None,
            "pendingMonthlyCost": round(price * pending, 2),
            "tierChangedUsers": sum(1 for u in active if u["tierChanged"]),
        })
    return rows


def _suggest(credits: float, current_code: str, pricing: PricingConfig) -> dict | None:
    """Cheapest tier for this month's credits, when it beats the current one."""
    rate = float(pricing.overage_price_per_credit)

    def cost(t) -> float:
        return float(t.monthly_price) + max(credits - t.included_credits, 0.0) * rate

    tiers = {normalize_tier_code(t.name): t for t in pricing.tiers}
    cur = tiers.get(current_code)
    if cur is None:
        return None
    best = min(tiers.values(), key=lambda t: (cost(t), float(t.monthly_price)))
    saving = cost(cur) - cost(best)
    if normalize_tier_code(best.name) == current_code or saving <= 0.005:
        return None
    return {"suggestedTier": normalize_tier_code(best.name), "monthlySaving": round(saving, 2)}


def bucket_users(classification: dict, tier: str, bucket: str, pricing: PricingConfig | None = None) -> list[dict] | None:
    """Users of one tier and bucket (``pending``, or ``75+`` for 75-100 and 100+).

    Each user may carry ``suggestedTier`` and ``monthlySaving`` when another
    plan would have cost less for this month's credits. None for an unknown tier/bucket.
    """
    code = normalize_tier_code(tier)
    t = classification["tiers"].get(code)
    valid = (PENDING, BUCKET_75_UP, *BUCKETS)
    if t is None or bucket not in valid:
        return None
    if bucket == PENDING:
        users = t[PENDING]
    elif bucket == BUCKET_75_UP:
        users = t["buckets"]["75-100"] + t["buckets"]["100+"]
    else:
        users = t["buckets"][bucket]
    out = []
    for u in users:
        row = {k: v for k, v in u.items() if k != "overageEnabled"}
        if pricing is not None and bucket != PENDING:
            row.update(_suggest(u["credits"], code, pricing) or {})
        out.append(row)
    return sorted(out, key=lambda u: -u["credits"])


def group_users(classification: dict, group: str) -> list[dict] | None:
    """Users left out of the plan charts (unknown plan, unclear plan, pooled, Free)."""
    users = classification["groups"].get(group)
    return None if users is None else sorted(users, key=lambda u: -u["credits"])


def simulate_pool(
    classification: dict,
    pricing: PricingConfig,
    pool: dict,
    include_pending: bool = False,
) -> dict:
    """One month: observed individual cost against a pooled cost, same credits.

    Both sides use the same consumption. Current cost: plan price plus the
    add-on rate for every credit above the plan allowance (the use happened,
    so it was paid). Pooled cost: seats x seat price, plus the add-on rate for
    credits above the pool capacity. Pending subscribers (no use in the month)
    are seats only when ``include_pending``.
    """
    rate = float(pricing.overage_price_per_credit)
    seat_price = float(pool["seatPrice"])
    per_seat = float(pool["creditsPerSeat"])
    add_on = float(pool["poolAddOnPricePerCredit"])

    active_seats = pending_seats = 0
    consumed = base = over_cost = pending_cost = 0.0
    over_users = 0
    per_tier = []
    for t in classification["tiers"].values():
        allow, price = t["allowanceCredits"], t["monthlyPrice"]
        users = [u for b in BUCKETS for u in t["buckets"][b]]
        n_pending = len(t[PENDING])
        t_consumed = sum(u["credits"] for u in users)
        t_over = sum(max(u["credits"] - allow, 0.0) for u in users) * rate
        over_users += sum(1 for u in users if u["credits"] > allow)
        t_cost = price * len(users) + t_over
        active_seats += len(users)
        pending_seats += n_pending
        pending_cost += price * n_pending
        consumed += t_consumed
        base += price * len(users)
        over_cost += t_over
        per_tier.append({
            "tier": t["tier"], "seats": len(users), "pendingSeats": n_pending,
            "monthlyPrice": price, "consumedCredits": round(t_consumed, 2),
            "avgCreditsPerSeat": round(t_consumed / len(users), 2) if users else None,
            "currentCost": round(t_cost, 2),
        })

    seats = active_seats + (pending_seats if include_pending else 0)
    current = base + over_cost + (pending_cost if include_pending else 0.0)
    capacity = seats * per_seat
    extra = max(consumed - capacity, 0.0)
    pooled_total = seats * seat_price + extra * add_on
    return {
        "seats": seats,
        "activeSeats": active_seats,
        "pendingSeats": pending_seats,
        "current": {
            "cost": round(current, 2),
            "planCost": round(base + (pending_cost if include_pending else 0.0), 2),
            "overageCost": round(over_cost, 2),
            "usersAboveAllowance": over_users,
            "pendingCost": round(pending_cost, 2),
        },
        "pooled": {
            "seatCost": round(seats * seat_price, 2),
            "capacityCredits": round(capacity, 2),
            "consumedCredits": round(consumed, 2),
            "spareCredits": round(max(capacity - consumed, 0.0), 2),
            "extraCreditsNeeded": round(extra, 2),
            "addOnCost": round(extra * add_on, 2),
            "totalCost": round(pooled_total, 2),
            "avgCreditsPerSeat": round(consumed / seats, 2) if seats else None,
            "addOnCredits": "not_included",
        },
        "delta": round(pooled_total - current, 2),
        "pendingShare": {
            "seats": pending_seats,
            "currentCost": round(pending_cost, 2),
            "pooledCost": round(pending_seats * seat_price, 2),
            "included": include_pending,
        },
        "perTier": per_tier,
    }


def summarize_months(months: list[dict]) -> dict:
    """Average the per-month simulations and give the verdict (negative delta = pool saves).

    ``months`` are ``{"month", "partial", "sim"}`` dicts. Partial months are
    shown but never averaged, unless every month is partial.
    """
    closed = [m for m in months if not m["partial"]]
    basis = closed or months
    n = len(basis)
    if n == 0:
        return {"monthsAveraged": 0, "currentCost": None, "pooledCost": None, "delta": None, "verdict": None, "amount": None}
    cur = sum(m["sim"]["current"]["cost"] for m in basis) / n
    pooled = sum(m["sim"]["pooled"]["totalCost"] for m in basis) / n
    delta = round(pooled - cur, 2)
    return {
        "monthsAveraged": n,
        "basisMonths": sorted(m["month"] for m in basis),
        "basisPartial": not closed,
        "currentCost": round(cur, 2),
        "pooledCost": round(pooled, 2),
        "delta": delta,
        "verdict": "saves" if delta < -0.005 else "costs" if delta > 0.005 else "even",
        "amount": round(abs(delta), 2),
        "pendingCurrentCost": round(sum(m["sim"]["pendingShare"]["currentCost"] for m in basis) / n, 2),
        "pendingSeats": round(sum(m["sim"]["pendingShare"]["seats"] for m in basis) / n, 1),
    }


def plan_facts(user: dict, pricing: PricingConfig, months: float = 1.0) -> dict:
    """Plan, allowance, % used and band for one user; None for anything unknown.

    ``months`` scales the allowance for a window longer than one month.
    """
    code = normalize_tier_code(user.get("subscriptionTier"))
    index = _tier_index(pricing)
    if code not in index:
        return {"planCode": code or None, "allowanceCredits": None, "planUtilizationPct": None, "planBand": None}
    _, allow, _ = index[code]
    credits = _credits(user)
    return {
        "planCode": code,
        "allowanceCredits": allow,
        "planUtilizationPct": round(credits / (allow * months) * 100, 1),
        "planBand": bucket_for(credits, allow * months),
    }


def normalize_pool_config(cfg: dict) -> dict:
    """Map the old key ``poolOveragePricePerCredit`` to ``poolAddOnPricePerCredit``."""
    if isinstance(cfg, dict) and "poolAddOnPricePerCredit" not in cfg and "poolOveragePricePerCredit" in cfg:
        cfg = {**cfg, "poolAddOnPricePerCredit": cfg["poolOveragePricePerCredit"]}
    return cfg


def validate_pool_config(cfg: dict) -> tuple[bool, str]:
    """Validate a pool configuration dict (all three fields are required and positive)."""
    if not isinstance(cfg, dict):
        return False, "Body must be an object"
    cfg = normalize_pool_config(cfg)
    for key in DEFAULT_POOL_CONFIG:
        v = cfg.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
            return False, f"{key} must be a positive number"
        if v > 1_000_000:
            return False, f"{key} is too large"
    return True, ""
