# Design Document — Plan Utilization and Pool Simulation

## Overview

The feature answers one question before an admin enables credit pooling: do people consume the credits of their individual plan? It adds a new dashboard tab "Plan governance" with three views inspired by the customer dashboard (governance table, utilization by plan as horizontal stacked bars, active users by band and plan as vertical stacked bars), a drill-down, and a pool simulation. It also adds the full Kiro plan catalogue (Pro, Pro+, Pro Max, Power) to the tier configuration.

**Backend decision.** A new read-only aggregation endpoint is needed. The existing `/api/usage` returns lifetime or range totals per user, not per calendar month, and has no bucket, pending or simulation logic. Doing the bucketing in the browser would require shipping every user's per-month credits to the client and would duplicate the tier/limit rules of `finalize_user_entry`. The ETL and the stored schema do not change: every number comes from existing `STATS#DAILY#` items (including per-row pooled/individual segments written by the credit-pooling feature).

---

## Architecture

```mermaid
flowchart TD
    subgraph Backend API
        H[handler.py routes] --> U[plan_utilization_handler.py]
        U -->|scan_user_stats month range| R[analytics_repository.py]
        U -->|read| S[SSM tier-pricing + pool-pricing]
        U -->|pure functions| E[plan_utilization_engine.py]
        U -->|batch read| A[ACTIVITY_SUMMARY and lifetime scan]
    end
    subgraph Frontend
        T[PlanGovernanceTab] --> G[PlanGovernanceTable]
        T --> HB[UtilizationByPlanChart]
        T --> VB[ActiveUsersByBandChart]
        T --> D[BucketDrilldownTable]
        T --> P[PoolSimulationPanel]
        P --> PS[PoolSettingsPanel]
    end
    T -->|GET /api/usage/plan-utilization| U
    D -->|GET ...?bucket=&tier=| U
    P -->|GET /api/usage/pool-simulation| U
```

### Data flow

1. The handler resolves `month` (default: latest month with data) and calls `scan_user_stats(start_date=first_day, end_date=last_day, limit=large)`. Each returned user already has `individualCredits`, `pooledCredits`, `subscriptionTier`, `usageLimit`, `overageEnabled`, `planAmbiguous`, `daysActive`. `scan_user_stats` scans the whole table and aggregates all users before paging, so the handler pages through `nextToken` until done.
2. Pending subscribers come from a second scan of earlier months (the lifetime scan used by recommendations): users whose latest known tier is an Individual_Tier and who are absent from step 1.
3. `plan_utilization_engine` (pure, no I/O) builds the buckets, the governance rows and the simulation.
4. The response contains only aggregates, plus a user list for a drill-down request.

### Why not a stored monthly summary item

A pre-computed `STATS#MONTHLY#` item would be faster but needs an ETL change and a backfill (re-ingestion is not allowed for existing data). The scan is already used by `/api/usage` and recommendations. **Shortcut:** compute at read time; upgrade to a monthly summary item when the user count makes the scan slow (about 10k users or 3 s).

---

## Components and Interfaces

### 1. Plan catalogue (Requirement 11)

- `backend/handlers/recommendation_engine.py`: no change to `TierConfig` or validation; only the default catalogue is added.
- Default catalogue constant `DEFAULT_PLAN_CATALOGUE` (one place, in `recommendation_engine.py`), used by the new handler as a fallback hint only. It is not written to SSM automatically.
- `frontend/src/components/PricingSettingsPanel.tsx`: the "Add Tier" empty-state defaults become the catalogue, a "Load Kiro defaults" button fills the form without saving, and validation is unchanged. Overage rate default `0.04`.
- `etl/normalizer.py`: no schema change. A shared helper `normalize_tier_code(raw)` in `layers/shared/shared/` (upper, trim, `Pro Max`/`PRO-MAX` to `PRO_MAX`, `Pro+` to `PRO_PLUS`) is used by the engine when matching Pricing_Config. Stored data is not rewritten.
- `frontend/src/utils/tierNames.ts`: `tierDisplayName(code, t)` with i18n keys `planUtilization.tier.PRO|PRO_PLUS|PRO_MAX|POWER|POOLING`. Used by the new views, by `UsageTable` and by the recommendation texts. `TierBadge` shows an upgrade/downgrade badge and carries no tier name, so it only needs its recommendation text to resolve Pro Max (no code change besides the shared name helper where the tier is displayed).

### 2. Utilization_Engine (`backend/handlers/plan_utilization_engine.py`)

```python
BUCKETS = ("0-25", "25-50", "50-75", "75-100", "100+")

def bucket_for(credits: float, allowance: float) -> str: ...           # 100+ starts at exactly 100%
def classify_users(users, pricing, pending_ids) -> Classification: ...  # per tier counts, lists, pooled, ambiguous, unknownTier
def tier_totals(classification) -> list[TierRow]: ...                   # total/active/used/overage/unused
def simulate_pool(classification, pricing, pool_cfg, include_pending) -> Simulation: ...
```

Per user: `allowance = includedCredits(tier)`; `used = min(credits, allowance)`; `overage = max(credits - allowance, 0)`; `unused = allowance - used`. Bucket by `credits / allowance`.

### 3. API

`GET /api/usage/plan-utilization?month=YYYY-MM[&startDate=&endDate=]`

```json
{
  "month": "2026-11", "partialMonth": false, "periodMonths": 1, "pricingConfigured": true,
  "tiers": [{
    "tier": "PRO", "name": "PRO", "allowanceCredits": 1000, "monthlyPrice": 20,
    "total": 898, "active": 682, "pending": 216,
    "buckets": {"0-25": 88, "25-50": 66, "50-75": 66, "75-100": 74, "100+": 42},
    "usedCredits": 0, "overageCredits": 0, "unusedCredits": 0,
    "tierChangedUsers": 0
  }],
  "pooled": {"users": 0, "pooledCredits": 0},
  "ambiguousUsers": 0, "unknownTier": {"users": 0, "credits": 0}
}
```

(Values above show shape only.) Drill-down: same path with `bucket` (one of `BUCKETS` or `pending`) and `tier`, returns `{"users": [{userId, displayName, credits, utilizationPct, tierChanged, usageLimit}]}`; invalid `bucket` or `tier` gives 400.

`GET /api/usage/pool-simulation?month=&includePending=true&seatPrice=&creditsPerSeat=&poolOveragePrice=` returns:

```json
{
  "month": "2026-11", "partialMonth": false, "seats": 0,
  "current": {"cost": 0, "overageCost": null, "overageKnown": false, "costRange": {"min": 0, "max": 0}, "cappedUsers": 0},
  "pooled": {"seatCost": 0, "capacityCredits": 0, "consumedCredits": 0,
             "spareCredits": 0, "extraCreditsNeeded": 0, "overageCost": 0, "totalCost": 0,
             "breakEvenCreditsPerSeat": 0, "addOnCredits": "not_included"},
  "delta": 0,
  "perTier": [{"tier": "PRO", "seats": 0, "consumedCredits": 0, "currentCost": 0}],
  "assumptions": ["observedUsageUnchanged", "addOnCreditsUnknown", "limitsUnknownNotCapped"]
}
```

Query overrides are validated (positive numbers, bounded) and never saved. Saved defaults: `GET/PUT /api/config/pool-pricing` (SSM `/kiro-cost-analyzer/pool-pricing`), same handler pattern, validation and admin-only guard as `/api/config/tier-pricing`. Routes are added in `backend/handler.py`; IAM for the new SSM parameter in `template.yaml` follows the tier-pricing statement (read, write) with the same least privilege.

### 4. Frontend (Cloudscape, EN and pt-BR)

New tab "Plan governance" in `DashboardPage.tsx` (existing `Tabs`), component `PlanGovernanceTab.tsx`:

| Customer view | KCA component | Cloudscape |
|---|---|---|
| "Governança por plano Kiro" (Plano, Total, Ativos) | `PlanGovernanceTable` | `Table` with `Header counter`, tier name via `tierDisplayName` |
| "Utilização da franquia por plano" (horizontal stacked bars, one row per bucket, stacked by plan, legend per plan; note: one bucket per user, pending from tier data) | `UtilizationByPlanChart` | `@cloudscape-design/chart-components` `BarChart` with `horizontalBars`, `stackedBars`, `series` per tier, `xTitle`/`yTitle`, `detailPopoverFooter`, `ariaLabel`, `onHighlightChange` and series click for drill-down |
| "Usuários ativos por faixa de utilização e plano" (vertical stacked columns per plan, totals on top, pending excluded, month selector) | `ActiveUsersByBandChart` | `BarChart` `stackedBars`, x = tier, series = bucket, total as a text above the column via `detailPopoverSeries` and an accessible table in `i18nStrings`; `Select` for month |
| drill-down | `BucketDrilldownTable` | `Table` in a `Modal`, link to `/users/{id}` |
| pooled users | summary `Container` with `ColumnLayout` | |
| simulation | `PoolSimulationPanel` | `ColumnLayout` of `Box` KPIs, `KeyValuePairs`, `Alert` for assumptions, `Toggle` include pending, `Form` for overrides |
| settings | `PoolSettingsPanel` in `SettingsPage` next to `PricingSettingsPanel` | same validation pattern |

Chart pattern note: the repository has `D3FunnelChart.tsx` and `HourlyDistributionChart.tsx` (Cloudscape chart). The implementation checks which chart package is installed (`frontend/package.json`) and uses it; if `@cloudscape-design/chart-components` is not installed it is added as the single new dependency, since it has accessibility built in. Colors come from Cloudscape chart palette tokens; values are always printed in labels, so color alone carries nothing. The bucket order in the horizontal chart is top-down from high to low, pending last, as in the customer view.

Empty states: no pricing configured shows an `Alert` with a link to settings; no data for the month shows `Box` "No usage for this month". Loading uses `SkeletonLoader`. Errors use the existing error banner pattern.

### 5. i18n

Namespace `planUtilization` in `en.json`/`pt-BR.json` (title, descriptions, buckets, tiers, assumptions, notices, simulation labels), `keys.d.ts` regenerated by the existing script, parity checked by `keyParity.property.test.ts`.

### 6. Security

Admin-only routes; the response never contains prompts. `bucket`/`tier`/`month` are validated against allow-lists and patterns. SSM writes validated like tier pricing. Logs hold counts, never user ids or names.

---

## Data Model

No new DynamoDB attribute. Existing fields used: `STATS#DAILY#` items (`individualCredits`, `pooledCredits`, tiers, `usageLimit`, `overageEnabled`), `ACTIVITY_SUMMARY`. New SSM parameter `/kiro-cost-analyzer/pool-pricing`:

```json
{"seatPrice": 20, "creditsPerSeat": 500, "poolOveragePricePerCredit": 0.04}
```

`tier-pricing` is unchanged; existing values stay valid.

### Formulas

- `utilization = individualCredits / includedCredits(tier)`.
- Current cost (user) = `monthlyPrice + overage * rate` when `overageEnabled`; `monthlyPrice` when overage is disabled (credits beyond the limit are not consumed, so `credits = min(credits, limit)` if the limit is known); a range when `overageEnabled` is unknown.
- Pooled cost = `seats * seatPrice + extraCreditsNeeded * poolOveragePrice`, with `capacity = seats * creditsPerSeat`.
- `breakEvenCreditsPerSeat = ceil(consumed / seats)`.
- Delta = pooled total minus current cost.

A rough illustration of the effect to be explained in the UI: a seat of Pro costs $20 for 1,000 credits and a pool seat costs $20 for 500 credits, so the pool saves only when the pooled capacity plus its overage is cheaper than the sum of individual overages and wasted plan credits. That is why consumption by tier matters.

### Partial months and mid-month migration

- Current month: `partialMonth: true`, no extrapolation.
- A user who moved to POOLING in the month: their individual credits before the move are counted in the individual view only if their latest tier is individual; users whose latest tier is POOLING are in `pooled` (their earlier individual credits are not in any bucket and are reported as `pooled.priorIndividualCredits`, so no credit disappears and none is counted twice).
- A user who moved between individual tiers: latest tier decides, flagged `tierChanged`.

---

## Correctness Properties

1. **Bucket sum**: for every tier, the five bucket counts plus pending equal `total`; `active` equals the sum of the five buckets.
2. **No double count**: `usedCredits + overageCredits` per tier equals the sum of the individual credits of the tier's users; `pooledCredits + individual credits = total credits` of the month across `pooled`, tiers, `ambiguous` and `unknownTier`.
3. **Unused identity**: per user `min(c, A) + unused = A`; unused is never negative.
4. **Bucket monotonic**: `bucket_for` is monotonic in credits for a fixed allowance, and exact boundaries 25, 50, 75 and 100 percent fall in the higher bucket.
5. **Pooled exclusion**: a user whose latest tier is `POOLING` is in no tier row and no bucket.
6. **Pending exclusion**: pending users appear in the horizontal chart only; the vertical column total equals `active`.
7. **Unknown is not zero**: unknown tier, limit, overage flag or add-on credits yield `null`/"unknown" fields, never 0.
8. **Simulation conservation**: `consumed` in the pool equals the sum of tier consumed credits; `spare - extra = capacity - consumed`; `spare > 0` implies `extra = 0`.
9. **Catalogue and scope**: tiers are sorted by price; a Free-tier user is in no tier row, bucket, pending count or simulation seat, and not in `unknownTier`; `excludedOutOfScope` counts them.

---

## Testing Strategy

**Backend (pytest, `tests/test_plan_utilization.py`, with hypothesis property tests if the repo already uses them, else parametrized tables):**
- Properties 1 to 9 over generated users (random tier, credits, allowances, flags).
- Boundaries 24.99, 25, 50, 75, 100 percent; zero-credit user with a daily item vs pending.
- Mid-month tier change, mid-month move to POOLING, ambiguous plan, unknown tier, missing pricing, tombstoned user.
- Simulation: overage known/unknown, limit known/unknown, pool overage default 0.04, break-even.
- Pricing: old configs still valid; recommendation tests unchanged and green. A Free-tier row is excluded and counted in `excludedOutOfScope`.
- Handler: month default, invalid `month`/`bucket`/`tier` give 400, admin-only, no PII in logs.
- `normalize_tier_code` table (`Pro Max`, `PRO-MAX`, `pro+`, ` power `).

**Frontend (vitest + Testing Library):**
- Governance table, both charts and the simulation render from fixtures in EN and pt-BR; bucket labels exact (Requirement 9.3).
- Property: sum of rendered bucket counts equals row total; vertical column total equals active.
- Click on a segment opens the drill-down with the same count.
- Unknown values render "unknown", not 0; partial-month and no-pricing notices.
- `PricingSettingsPanel`: "Load Kiro defaults" fills four tiers.
- Key parity test passes.

**Manual:** deploy to the demo with `make deploy` only after approval; compare tier counts with the Users tab.

---

## Rejected

- Browser-side bucketing (data volume, duplicate rules).
- ETL monthly summary item (needs backfill).
- Inventing add-on pool credits, Pro Max behavior in CSV, trial credits.
- A single combined chart: the customer separates the pending view from the active view on purpose.

---

## Implementation notes

- Charts use `@cloudscape-design/components/bar-chart` (already installed); no new dependency. Cloudscape draws no label above a stack, so the vertical chart shows the plan total in the column label, e.g. "Kiro Pro (682)". Drill-down opens from the count link in the chart popover or from the data table under the horizontal chart.
- `scan_user_stats` entries gain `tierChanged` (more than one individual tier seen in the window).
- Validation and parsing of `tier-pricing` needed no change after Free was removed.


## Revision 2: review fixes

- **One scan, per month.** `AnalyticsRepository.scan_user_months()` folds `STATS#DAILY#` items into `{month: {userId: entry}}` with the same fold rules as `scan_user_stats`. The utilization, pending, simulation and per-user history all read this one structure (the earlier design scanned once per month plus a lifetime scan and an activity-summary scan).
- **Months.** Default month is the latest closed month with data; `availableMonths` carries `{month, partial}`.
- **Pending.** Built from the same structure: people in an earlier month and absent from the period; plan and `lastUseMonth` from their last month; `monthsSinceLastUse` counted to the end of the period; pooled or unclear last plans are skipped.
- **Free.** `FREE` and a blank tier with `Usage_Limit` 50 go to `excluded`; the drill-down supports `group=unknown|ambiguous|pooled|excluded`.
- **Simulation** (`GET /api/usage/pool-simulation?month&months=3&includePending=false&seatPrice&creditsPerSeat&poolAddOnPrice`): per month `simulate_pool` (same credits on both sides, see Formulas), then `summarize_months` averages closed months and returns `verdict` (`saves|costs|even`), `amount`, `monthsAveraged`, `pendingCurrentCost`. The response carries `months` (for the chart), `selected` (detail with `perTier`, `pendingShare`) and `poolConfig`. `Usage_Limit` and `Overage_Enabled` no longer change the cost.
- **Formulas (replace the earlier ones).** Current = sum over seats of `price + max(credits - allowance, 0) * rate`. Pool = `seats * seatPrice + max(consumed - seats * creditsPerSeat, 0) * poolAddOnPrice`. Delta = pool - current; negative means the pool saves. Average use per seat = consumed / seats.
- **Tier rows** add `unusedValue` (unused credits / allowance x price, active people only), `avgUtilizationPct` and `pendingMonthlyCost`.
- **Drill-down** adds `suggestedTier` and `monthlySaving` (cheapest plan for that month's credits, with overage) and the merged bucket `75+`.
- **Charts.** `StackedBarChart` (HTML/CSS, Cloudscape design tokens): segments are buttons with the count inside, only drawn when above zero; totals at the end of a row or above a column; whole-number axis (`integerTicks`). Plan colors and band colors come from `utils/planColors.ts` (Pro `#3b4fd8`, Pro+ `#8a3ffc`, Pro Max `#d6336c`, Power `#7a1030`; bands: cyan ramp light to dark). The month-by-month cost chart in the simulation keeps the Cloudscape `BarChart` (dollars, grouped).
- **Plan facts.** `plan_facts()` feeds `/api/usage` (Users tab columns and band filter). `GET /api/usage/plan-utilization?userId=&months=6` feeds the user page Plan card.
- **Properties added.** (10) The consumed credits are the same on both sides of one simulation. (11) Unused credits plus used credits equal allowance x active people (pending are not in the unused total). (12) The average is over closed months only. (13) Pending are not seats unless the toggle is on. (14) `75+` equals `75-100` plus `100+`. (15) A segment or table cell with zero people is not clickable.
