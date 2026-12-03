# Requirements Document

## Introduction

Before enabling credit pooling, an admin needs to know whether people actually consume the credits of their individual plan. If everyone uses about 100% of the plan, pooling brings no gain. If a user with 5,000 credits uses 1,000, credits are wasted and pooling can help. This feature adds (1) a plan-utilization view per individual tier and (2) a pool simulation that compares the observed cost with a pooled cost. The UI is inspired by a customer dashboard (tab "Governança por plano Kiro") with a plan governance table, a horizontal stacked bar chart of utilization buckets by plan, and a vertical stacked bar chart of active users per plan. It uses only data the ETL already stores. No existing data is reprocessed.

## Glossary

- **Analytics_Repository**: Data access layer (`backend/repository/analytics_repository.py`) that aggregates `STATS#DAILY#` items per user (`scan_user_stats`, `fold_daily_item`).
- **Utilization_Handler**: New API handler for `GET /api/usage/plan-utilization` and `GET /api/usage/pool-simulation`.
- **Utilization_Engine**: New pure module (`backend/handlers/plan_utilization_engine.py`) with bucketing and simulation logic. No I/O.
- **Pricing_Config**: Tier configuration in SSM (`/kiro-cost-analyzer/tier-pricing`): per tier `monthlyPrice`, `includedCredits`, plus `overagePricePerCredit`.
- **Pool_Config**: New optional SSM configuration (`/kiro-cost-analyzer/pool-pricing`): `seatPrice` (default 20), `creditsPerSeat` (default 500), `poolOveragePricePerCredit` (default 0.04).
- **Individual_Tier**: Any tier in Pricing_Config. `POOLING` is never an Individual_Tier.
- **Allowance**: `includedCredits` of the user's Individual_Tier for the selected month.
- **Utilization**: `individualCredits in the month / Allowance`. Pooled credits are never part of it.
- **Bucket**: One of `0-25`, `25-50`, `50-75`, `75-100`, `100+` (percent of Allowance). Lower bound inclusive, upper bound exclusive; `100+` starts at exactly 100%.
- **Pending_Activation**: A subscriber of an Individual_Tier with no activity (zero credits and no daily item) in the selected month.
- **Governance_Table**: Per tier table with Total and Active subscriber counts.
- **Utilization_Widget**: Frontend component group (Cloudscape) that renders the governance table, the horizontal stacked bar chart and the vertical stacked bar chart.
- **Simulation_Panel**: Frontend component that renders the pool simulation.

---

## Requirements

### Requirement 1: Month selection and normalization

**User Story:** As an admin, I want to pick a month, so that utilization compares one billing period of allowance with one month of usage.

#### Acceptance Criteria

1. THE Utilization_Handler SHALL accept `month` (`YYYY-MM`) and default to the latest month that has data.
2. THE Utilization_Handler SHALL accept an optional `startDate`/`endDate` range. WHEN a range spans more than one calendar month THEN THE Utilization_Engine SHALL compute utilization for each calendar month and report the monthly average of credits per user over the months in which the user was active, and the response SHALL state `periodMonths`.
3. WHEN the selected month is the current, incomplete month THEN THE response SHALL include `partialMonth: true` and the UI SHALL show a notice that utilization is month-to-date. THE system SHALL NOT extrapolate credits to a full month in this view.
4. THE UI SHALL provide a month selector (Cloudscape `Select`) listing months that have data, newest first.

### Requirement 2: Tier and credit source per user

**User Story:** As an admin, I want each credit counted once and under the right plan, so that the percentages are trustworthy.

#### Acceptance Criteria

1. THE Utilization_Engine SHALL compute Utilization from `individualCredits` only, as already split per row by the credit-pooling aggregation. Pooled credits SHALL NOT enter any numerator.
2. THE Utilization_Engine SHALL take the user's tier and `usageLimit` from the latest day of the month that reported plan facts, using the same rule as `finalize_user_entry`.
3. WHEN a user's latest tier is `POOLING` THEN THE user SHALL be excluded from Governance_Table rows and buckets and SHALL be counted in `pooledUsers` with their observed `pooledCredits`.
4. WHEN a user changed tier within the month THEN THE Utilization_Engine SHALL use the tier of the latest day as the Allowance and SHALL set `tierChanged: true` for that user. The UI SHALL flag these users.
5. WHEN a user is `planAmbiguous` THEN THE user SHALL be counted in `ambiguousUsers`, excluded from buckets and shown in a separate row, never guessed.
6. WHEN the tier is empty or not present in Pricing_Config THEN THE user SHALL be counted under `unknownTier` with credits shown, and SHALL NOT be assigned an Allowance of zero or any default.
7. WHEN Pricing_Config is missing THEN THE Utilization_Handler SHALL return `pricingConfigured: false` and the UI SHALL link to the pricing settings.
8. THE Utilization_Engine SHALL exclude tombstoned users, consistent with the recommendation handler.

### Requirement 3: Utilization buckets per tier

**User Story:** As an admin, I want to see how many people use about 25%, 50% or 100% of their plan, so that I can judge whether pooling helps.

#### Acceptance Criteria

1. FOR EACH Individual_Tier THE Utilization_Handler SHALL return the user count in each of the five Buckets and the Pending_Activation count.
2. THE sum of the five Bucket counts plus Pending_Activation SHALL equal the tier's subscriber total (Requirement 5.1).
3. FOR EACH tier THE Utilization_Handler SHALL return `allowanceCredits` (Allowance times subscribers), `usedCredits` (individual credits, capped per user at Allowance), `overageCredits` (credits above Allowance, summed) and `unusedCredits` (Allowance minus capped use, summed over all subscribers including pending).
4. FOR EACH user, `min(credits, Allowance) + unused = Allowance` and `overage = max(credits - Allowance, 0)`; no credit SHALL be counted in both used and overage.
5. THE Utilization_Handler SHALL return, per bucket and tier, the list of users on demand (`bucket` and `tier` query parameters) with `userId`, `displayName`, `credits`, `utilizationPct`, `tierChanged` and `usageLimit`. WHEN a bucket is requested THEN the list length SHALL equal the bucket count.
6. A user with zero credits in the month who has a daily item for that month (activity with 0 credits) SHALL fall in bucket `0-25`. A subscriber with no item SHALL be Pending_Activation.

### Requirement 4: Pending activation

**User Story:** As an admin, I want to see subscribers who have not started using the plan, so that I do not mix them with low users.

#### Acceptance Criteria

1. THE Utilization_Engine SHALL count as Pending_Activation each subscriber of an Individual_Tier (known from earlier months of data, or from the inactive-subscriber scan) with no activity in the selected month.
2. THE Pending_Activation bucket SHALL appear as its own row in the horizontal chart and SHALL NOT appear in the vertical chart (users active in the month only).
3. THE UI SHALL state that KCA has no subscription console status; pending is derived from the logs of previous months, and subscribers who never logged any activity cannot be known (see Open Question 1). The UI SHALL never present that count as exact when the source is incomplete.

### Requirement 5: Governance table, horizontal chart and vertical chart

**User Story:** As an admin, I want the same three views my customer uses, so that I read plans the way they do.

#### Acceptance Criteria

1. THE Governance_Table SHALL list one row per Individual_Tier with `total` (subscribers of the tier in the month: active plus pending) and `active` (subscribers with activity in the month). `active <= total` SHALL hold for every row.
2. THE horizontal chart (title "Plan allowance utilization") SHALL have one row per bucket in this order: `75-100+`, `50-75`, `25-50`, up to 25, pending. Each row is stacked by tier with the user count as label and one legend entry per tier. THE buckets `75-100` and `100+` SHALL be shown as separate rows, or merged in the display row `>75%` with a toggle, with the same totals.
3. THE chart description SHALL say that each user with activity in the month falls into a single bucket, by accumulated credits divided by the current plan allowance, and that pending comes from tier data of earlier months and not from the logs of the month.
4. THE vertical chart (title "Active users by utilization band and plan") SHALL have one column per tier, stacked by bucket, with the total active users on top. Pending SHALL be excluded. THE column total SHALL equal the tier's `active` in the Governance_Table.
5. THE charts SHALL be built with Cloudscape components and the existing chart pattern (see design), SHALL have text alternatives, SHALL NOT rely on color alone (counts as labels, a legend with names) and SHALL support keyboard focus on segments.
6. WHEN the user selects a bar segment THEN THE UI SHALL open a drill-down table (Cloudscape `Table`) of the users in that tier and bucket, with link to the user detail page.
7. THE tier set SHALL come from Pricing_Config, including a tier named for "Pro Max" when the admin configures it. THE system SHALL NOT hard-code tier names or the number of tiers; tier order SHALL follow ascending `monthlyPrice`.
8. THE plan catalogue of Requirement 11 SHALL supply the tiers, so that the customer's four paid tiers (Pro, Pro+, Pro Max, Power) are available without manual setup.

---

### Requirement 6: Pooled users shown separately

**User Story:** As an admin, I want users already on the pool listed apart, so that they do not distort individual utilization.

#### Acceptance Criteria

1. THE response SHALL contain `pooled`: `users`, `pooledCredits` observed in the month.
2. THE UI SHALL show it as a summary card below the chart, not as a tier column.
3. THE pooled credits SHALL NOT be compared with any Allowance in this view.

### Requirement 7: Pool simulation

**User Story:** As an admin, I want to compare my current cost with a pooled cost for the same observed usage, so that I can decide whether to enable pooling.

#### Acceptance Criteria

1. THE Simulation_Panel SHALL be computed for the same month and the same set of individual-plan users as the utilization view (pooled users and ambiguous users excluded).
2. THE current cost SHALL be, per user, `monthlyPrice(tier) + overage credits * overagePricePerCredit`, where the overage term applies only when the stored `overageEnabled` is true. WHEN `overageEnabled` is unknown THEN overage SHALL be shown as "unknown" and a range (without and with overage) SHALL be returned; it SHALL NOT be assumed zero.
3. WHEN a user has an individual `usageLimit` below the consumed credits THEN THE engine SHALL treat credits above the limit as not consumable in the current scenario (capped) and SHALL list the number of such users. WHEN the limit is unknown THEN no cap SHALL be applied and the assumption SHALL be shown.
4. THE pooled cost SHALL be `seats * seatPrice`, with `seats` = subscribers simulated (default: all individual-plan subscribers, including pending; a toggle SHALL exclude pending).
5. THE pool capacity SHALL be `seats * creditsPerSeat` (default 500, per the Kiro credit pooling documentation, https://kiro.dev/docs/enterprise/credit-pooling). Add-on pool credits that an organization bought are not in the data and SHALL be shown as "not included", never as zero.
6. THE pooled consumption SHALL be the sum of observed individual credits of the simulated users. THE panel SHALL show capacity, consumption, `extraCreditsNeeded = max(consumption - capacity, 0)`, `spareCredits = max(capacity - consumption, 0)`, and the pooled overage cost `extraCreditsNeeded * poolOveragePricePerCredit`. THE default `poolOveragePricePerCredit` is 0.04 (the add-on price of the plan table) and SHALL be labelled as an assumption, because the pool overage price is not published in the data.
7. THE panel SHALL show the delta `pooledCost - currentCost` (negative means saving) and per-tier contribution of credits, with the minimum pool credits per seat at which pooled consumption fits (break-even `creditsPerSeat`).
8. THE seat price, credits per seat and pool overage price SHALL be configurable in a Cloudscape form following the `PricingSettingsPanel` pattern (validation, save to SSM, defaults prefilled). THE simulation page SHALL also accept temporary what-if overrides that are not saved.
9. THE panel SHALL show an assumptions list: observed usage is not changed by pooling, individual limits, overage flag status, add-on credits unknown, partial month, pending seats included or not, and that prices come from configuration and not from billing.
10. THE simulation SHALL NOT claim a forecast. It is an observed-usage comparison for a closed month; for a partial month it SHALL show the notice of Requirement 1.3 and compare month-to-date credits with the full-month seat price only after an explicit notice.

### Requirement 8: Data sources and performance

**User Story:** As an admin, I want the view to load quickly without changing the ETL.

#### Acceptance Criteria

1. THE feature SHALL use the existing `STATS#DAILY#` items and the existing `scan_user_stats` aggregation with a month range. THE ETL and the stored schema SHALL NOT change.
2. THE Utilization_Handler SHALL compute all numbers server-side with the Utilization_Engine and return aggregated counts; user lists SHALL be fetched only for a drill-down request.
3. WHEN the scan fails THEN THE handler SHALL return a 5xx with a generic message and log the details (no user data in logs).
4. THE endpoints SHALL be admin-only, like `/api/recommendations/tier-optimization`, and SHALL return no prompt content.

### Requirement 9: Internationalization and accessibility

**User Story:** As an admin in Brazil, I want the view in Portuguese.

#### Acceptance Criteria

1. ALL new strings SHALL exist in `en.json` and `pt-BR.json` under the namespace `planUtilization`, with key parity (existing `keyParity.property.test.ts`) and `keys.d.ts` updated.
2. NUMBERS, percentages and currency SHALL use `useI18n().formatNumber`.
3. Bucket labels SHALL be: EN "Up to 25%", "25-50%", "50-75%", "75-100%", "Over 100%", "Pending activation"; PT-BR "Até 25%", ">25% a 50%", ">50% a 75%", ">75% a 100%", "Acima de 100%", "Pendentes de ativação".

### Requirement 10: Documentation

1. THE docs (`docs/features.md`, `docs/changelog.md`) SHALL describe the view, the bucket rule, the simulation formulas and their limits.

### Requirement 11: Plan catalogue (tiers and pricing defaults)

**User Story:** As an admin, I want all current Kiro plans in KCA with their official prices and credits, so that utilization and simulation work out of the box.

#### Acceptance Criteria

1. THE default plan catalogue SHALL be, per the Kiro plan table (source: owner screenshot of the Kiro pricing page, 2026-12-03):

   | Tier code | Name | Price (USD/user/month) | Included credits | Add-on credits |
   |---|---|---|---|---|
   | `FREE` (code unconfirmed) | Kiro Free | 0 | 50 | not available |
   | `PRO` | Kiro Pro | 20 | 1,000 | 0.04/credit |
   | `PRO_PLUS` | Kiro Pro+ | 40 | 2,000 | 0.04/credit |
   | `PRO_MAX` | Kiro Pro Max | 100 | 5,000 | 0.04/credit |
   | `POWER` | Kiro Power | 200 | 10,000 | 0.04/credit |

2. THE default `overagePricePerCredit` SHALL be 0.04 and SHALL apply to paid tiers only. A tier with no add-on (Free) SHALL have `overageAllowed: false`: credits above its allowance SHALL be shown as "not purchasable", never priced.
3. THE backend (`validate_pricing_config`, `parse_pricing_config`, `TierConfig`) SHALL accept `monthlyPrice` 0 and the optional field `overageAllowed` (default true) without breaking existing stored configs. Existing SSM values SHALL NOT be overwritten; the catalogue is a default and a "Load Kiro defaults" action.
4. THE `PricingSettingsPanel` defaults SHALL offer the full catalogue (replacing the three-tier suggestion) and its validation SHALL allow a price of 0 for a tier with `overageAllowed` false.
5. THE recommendation engine SHALL keep its behavior: Free SHALL NOT be a recommended target and SHALL NOT receive upgrade or inactive-subscriber savings (a $0 seat wastes nothing). Tier order SHALL follow ascending `monthlyPrice`, so Pro Max sits between Pro+ and Power.
6. THE ETL normalizer SHALL keep passing the raw tier through; tier matching SHALL be case-insensitive and trim whitespace, and SHALL accept display-style names (`Pro Max`, `PRO-MAX`) by mapping to the code via one shared function `normalize_tier_code` (space, hyphen and `+` mapped to `_`, `+` to `_PLUS`).
7. THE frontend SHALL show the tier display name (i18n, EN and PT-BR) wherever a tier code is shown in the new views, and the `UsageTable` tier column and `TierBadge`-related recommendation texts SHALL resolve Pro Max and Free names the same way. An unknown code SHALL be shown as received.
8. THE free trial of Pro (500 trial credits, 12 months) SHALL NOT be modelled (Open Question 2a).

---

## Open Questions (with defaults)

1. **Pending source.** KCA has no console subscription status. Default: Pending = subscribers whose latest known tier (any earlier month, or the lifetime scan) is an Individual_Tier and who have no activity in the selected month. People who never appeared in any CSV are invisible. A later option is a user-list source (IAM Identity Center / Kiro user list export).
2. **CSV tier codes.** The ETL normalizer comment lists `PRO`, `PRO_PLUS`, `PRO_MAX`, `POWER`, `POOLING`. The code for Kiro Free is not known (`FREE` is assumed). Default: match tier names case-insensitively against Pricing_Config; an unseen code goes to `unknownTier` (Requirement 2.6), never to a plan. Confirm both codes with a real CSV.
2a. **Free trial.** The plan page shows 500 trial credits for 12 months on the first upgrade to Pro. Default: out of scope. The CSV is not known to expose trial credits, so a trial user's allowance would be unknown. Such users are not detected; the assumption is listed in the UI (Requirement 7.9).
3. **Multi-month range.** Default: month-by-month average of per-user credits (Requirement 1.2). Option: only single month in the first release.
4. **Pool overage price.** Default 0.04/credit (add-on price), shown as an assumption and configurable.
5. **Seats for the simulation.** Default: all individual subscribers including pending; toggle to active only.
