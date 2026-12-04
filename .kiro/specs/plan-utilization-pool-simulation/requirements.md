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

1. THE Utilization_Handler SHALL accept `month` (`YYYY-MM`) and default to the latest **closed** month that has data (the month in progress is a choice marked "(partial)"; if only a partial month exists it is the default). THE response SHALL return `defaultMonth` and `availableMonths` as `{month, partial}`.
2. THE Utilization_Handler SHALL accept an optional `startDate`/`endDate` range. WHEN a range spans more than one calendar month THEN THE Utilization_Engine SHALL compute utilization for each calendar month and report the monthly average of credits per user over the months in which the user was active, and the response SHALL state `periodMonths`.
3. WHEN the selected month is the current, incomplete month THEN THE response SHALL include `partialMonth: true` and the UI SHALL show a notice that utilization is month-to-date. THE system SHALL NOT extrapolate credits to a full month in this view.
4. THE UI SHALL provide a month selector (Cloudscape `Select`) listing months that have data, newest first, formatted "nov/2026" (pt-BR) or "Nov 2026" (en), with "(parcial)"/"(partial)" on the month in progress. WHEN the user picks another month THEN the selector SHALL show it at once and the content SHALL show a loading indicator (dimmed) until the data arrives.

### Requirement 2: Tier and credit source per user

**User Story:** As an admin, I want each credit counted once and under the right plan, so that the percentages are trustworthy.

#### Acceptance Criteria

1. THE Utilization_Engine SHALL compute Utilization from `individualCredits` only, as already split per row by the credit-pooling aggregation. Pooled credits SHALL NOT enter any numerator.
2. THE Utilization_Engine SHALL take the user's tier and `usageLimit` from the latest day of the month that reported plan facts, using the same rule as `finalize_user_entry`.
3. WHEN a user's latest tier is `POOLING` THEN THE user SHALL be excluded from Governance_Table rows and buckets and SHALL be counted in `pooledUsers` with their observed `pooledCredits`.
4. WHEN a user changed tier within the month THEN THE Utilization_Engine SHALL use the tier of the latest day as the Allowance and SHALL set `tierChanged: true` for that user. The UI SHALL flag these users.
5. WHEN a user is `planAmbiguous` THEN THE user SHALL be counted in `ambiguousUsers`, excluded from buckets and shown in a separate row, never guessed.
6. WHEN the tier is empty and the reported `Usage_Limit` is 50 THEN THE user SHALL be treated as a probable Free user and excluded as out of scope (Requirement 11.8). WHEN the tier is empty with another limit, or not present in Pricing_Config THEN THE user SHALL be counted under `unknownTier` with credits shown, and SHALL NOT be assigned an Allowance of zero or any default.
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

### Requirement 4: Pending activation (no use this month)

**User Story:** As an admin, I want to see subscribers with no use this month apart from low users, and to know how long they have been idle.

#### Acceptance Criteria

1. THE Utilization_Engine SHALL count as Pending_Activation each person whose last known plan is an Individual_Tier, who appeared in an earlier month and has no activity in the selected period. People whose last known plan is `POOLING` or ambiguous are not pending.
2. THE bucket label SHALL be "Sem uso no mês (assinou antes)" / "No use this month (subscribed before)". It SHALL appear as its own row in the horizontal chart and SHALL NOT appear in the vertical chart.
3. EACH pending person SHALL carry `lastUseMonth` and `monthsSinceLastUse`; the drill-down SHALL show both.
4. Pending people SHALL be left out of the pool simulation by default (Requirement 7.4), and unused credits and their value SHALL count active people only.
5. THE UI SHALL state that KCA cannot read console subscriptions and that people who never used Kiro do not show; it SHALL tell the admin to check the console.

---

### Requirement 5: Governance table, horizontal chart and vertical chart

**User Story:** As an admin, I want the same three views my customer uses, so that I read plans the way they do.

#### Acceptance Criteria

1. THE Governance_Table SHALL list one row per Individual_Tier with `total` (subscribers of the tier in the month: active plus pending) and `active` (subscribers with activity in the month). `active <= total` SHALL hold for every row.
2. THE horizontal chart (title "Plan allowance utilization") SHALL have one row per bucket in this order: `>75% to 100%+` (75-100 and 100+ merged by default), `50-75`, `25-50`, up to 25, pending. A toggle "Show Over 100% apart" splits the merged row and the vertical bands the same way, with the same totals. Each row is stacked by tier, with the user count printed inside each segment and the row total at its end, and one legend entry per tier.
3. THE chart description SHALL say that each user with activity in the month falls into a single bucket, by accumulated credits divided by the current plan allowance, and that pending comes from tier data of earlier months and not from the logs of the month.
4. THE vertical chart (title "Active users by utilization band and plan") SHALL have one column per tier, stacked by band, with the count inside each segment and the total active users above the column (not in the axis label). The axis SHALL use whole numbers only. Pending SHALL be excluded. THE column total SHALL equal the tier's `active` in the Governance_Table.
5. THE charts SHALL be drawn with Cloudscape design tokens (a custom stacked-bar component, because the Cloudscape bar chart cannot print counts inside segments), SHALL have text alternatives (a data table, an accessible name per segment), SHALL NOT rely on color alone and SHALL support keyboard focus on segments (each segment is a button).
6. WHEN the user clicks a bar segment THEN THE UI SHALL open a drill-down table (Cloudscape `Table`) of the users in that tier and bucket, linking to the user page at its Plan card. A cell or segment with zero people SHALL NOT be clickable; an empty list says "No one in this band." (never "no data for this month"). THE drill-down SHALL show a cheaper plan (`suggestedTier`, monthly saving) when one exists, and a link to Recommendations.
7. COLORS: each plan SHALL have one fixed color in every chart (Pro blue, Pro+ purple, Pro Max pink, Power wine), and the utilization bands SHALL use a separate sequential palette (light to dark) that shares no color with the plan palette.
8. THE governance table SHALL show: plan, total, active, pending, allowance (credits/month), average plan use, unused credits (active), unused value in USD, and overage used (credits). Tier order follows ascending `monthlyPrice`.
9. THE tier set SHALL come from Pricing_Config, including a tier named for "Pro Max" when the admin configures it. THE system SHALL NOT hard-code tier names or the number of tiers.
10. THE plan catalogue of Requirement 11 SHALL supply the tiers, so that the customer's four paid tiers (Pro, Pro+, Pro Max, Power) are available without manual setup.

---

### Requirement 6: Pooled users shown separately

**User Story:** As an admin, I want users already on the pool listed apart, so that they do not distort individual utilization.

#### Acceptance Criteria

1. THE response SHALL contain `pooled`: `users`, `pooledCredits` observed in the month.
2. THE UI SHALL show it in a "Not counted" card below the charts (pooled, plan not identified, plan has no price set, out of scope), not as a tier column. EACH count above zero SHALL be a link to the list of those people with their credits.
3. THE pooled credits SHALL NOT be compared with any Allowance in this view.

### Requirement 7: Pool simulation

**User Story:** As an admin, I want a clear answer to "does the pool save money, and how much per month", based on several closed months, so that I can decide whether to enable pooling.

#### Acceptance Criteria

1. THE simulation SHALL use the same individual-plan people as the utilization view (pooled, ambiguous, unknown-plan and out-of-scope people excluded).
2. SAME CONSUMPTION BASE: both sides SHALL use the same observed credits. Current cost per person: `monthlyPrice + max(credits - allowance, 0) * overagePricePerCredit` (the use happened, so the extra credits were paid). Pooled cost: `seats * seatPrice + max(consumed - seats * creditsPerSeat, 0) * poolAddOnPricePerCredit`. The individual `Usage_Limit` and the `Overage_Enabled` flag SHALL NOT change the consumption of either side. THE panel SHALL print this rule.
3. VERDICT: THE panel SHALL open with a card reading "O pool economiza US$ X/mês" / "Pool saves $X/month", or "O pool custa US$ X a mais/mês" / "Pool costs $X more/month", or "costs the same", computed from the average of the last N closed months up to the selected month (N = 1, 3, 6 or 12; default 3). A month in progress SHALL be shown but not averaged (unless every month is in progress, which SHALL be stated). THE card SHALL state the basis: number of months, average current cost and average pool cost.
4. PENDING: people with no use in the month SHALL NOT be counted as seats by default. A toggle "Count people with no use as seats (+$20 each)" adds them (seat price on the pool side, plan price on the current side). THE panel SHALL show their share of the result: how many are left out (or counted) and how much they would add to current cost and pool cost.
5. THE panel SHALL show a per-month chart of current cost against pool cost for the months considered.
6. THE panel SHALL show for the selected month: current cost split into plans and extra credits; pool cost split into seats and add-on credits; use against pool capacity (extra credits needed or spare); average use per seat as "X of 500 (Y%)"; and a per-plan table (seats, credits used, average use per seat, current cost).
7. POOL ADD-ON CREDITS: the pool has no overage; when the pool runs short the company buys add-on credits (separate purchase, valid 12 months). THE label SHALL be "Pool add-on credit (USD/credit)", the default 0.04 SHALL be shown as an assumption, and the assumptions list SHALL say so. Add-on credits already bought are not in the data and are not included.
8. THE seat price, credits per seat and pool add-on price SHALL be configurable in Settings (key `poolAddOnPricePerCredit`; a saved old `poolOveragePricePerCredit` is read as the add-on price) and as what-if values on the page that are not saved ("Simulate with these values").
9. THE panel SHALL show an assumptions list: observed usage is not changed by pooling, add-on credit pricing, prices from configuration and not billing, and how many people went above their allowance (their extra credits are charged in the current cost).
10. THE simulation SHALL NOT claim a forecast. For a month in progress it SHALL warn that credits are month-to-date while the seat price is for a full month.

---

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
   | `PRO` | Kiro Pro | 20 | 1,000 | 0.04/credit |
   | `PRO_PLUS` | Kiro Pro+ | 40 | 2,000 | 0.04/credit |
   | `PRO_MAX` | Kiro Pro Max | 100 | 5,000 | 0.04/credit |
   | `POWER` | Kiro Power | 200 | 10,000 | 0.04/credit |

2. THE default `overagePricePerCredit` SHALL be 0.04.
3. THE backend validation and parsing SHALL keep their current rules; existing stored configs SHALL stay valid and SHALL NOT be overwritten. The catalogue is a default and a "Load Kiro defaults" action only.
4. THE `PricingSettingsPanel` defaults SHALL offer the four-tier catalogue (replacing the three-tier suggestion).
5. THE recommendation engine SHALL keep its behavior. Tier order SHALL follow ascending `monthlyPrice`, so Pro Max sits between Pro+ and Power.
6. THE ETL normalizer SHALL keep passing the raw tier through; tier matching SHALL be case-insensitive and trim whitespace, and SHALL accept display-style names (`Pro Max`, `PRO-MAX`) by mapping to the code via one shared function `normalize_tier_code` (space, hyphen and `+` mapped to `_`, `+` to `_PLUS`).
7. THE frontend SHALL show the tier display name (i18n, EN and PT-BR) wherever a tier code is shown in the new views, and the `UsageTable` tier column and `TierBadge`-related recommendation texts SHALL resolve the Pro Max name the same way. An unknown code SHALL be shown as received.
8. Kiro Free is out of scope for KCA. WHEN a CSV row carries the Free tier (`FREE`, matched after `normalize_tier_code`) THEN THE Utilization_Engine SHALL exclude that user from every count, chart, table and simulation of this feature, and SHALL NOT show Free as a plan or add it to `unknownTier`. THE response SHALL expose `excludedOutOfScope` (user count only) so totals can be reconciled with `/api/usage`.
9. THE free trial of Pro (500 trial credits, 12 months) SHALL NOT be modelled (Open Question 2a).

### Requirement 12: Plan facts per person

**User Story:** As an admin, I want to see each person's plan and how much of it they use where I already look at people.

#### Acceptance Criteria

1. THE Users tab SHALL show the plan by its display name (never the raw code, also for `POOLING`), the allowance, the share of plan used and the band, and SHALL filter by band. `/api/usage` SHALL return `planCode`, `allowanceCredits`, `planUtilizationPct` and `planBand` per user (null when the plan, its price or the data is unknown, and for pooled or unclear users). For a window of more than about a month the allowance is scaled by whole months (shortcut: a window under 45 days counts as one month).
2. THE user page SHALL show a Plan card (allowance, credits used in the latest month, share-of-plan bar, overage, last 6 months) and the page header SHALL show the plan display name. The card is read from `GET /api/usage/plan-utilization?userId=` and is hidden when the caller cannot read it (admin only).
3. THE drill-down SHALL link a person's name to the user page at `#plan`.

### Requirement 13: Copy and labels

1. THE texts of the governance table, charts, not-counted card, notes, simulation and settings SHALL follow the review text table (plain words; "Allowance (credits/month)", "Overage used (credits)", "Plan not identified", "Plan has no price set", "Not counted"; month labels; one name per concept). THE EN and pt-BR band labels SHALL use the same format (">25–50%" / ">25% a 50%").
2. THE Plan Pricing settings SHALL say the prices feed Recommendations and Plan governance, name each card by the plan ("Kiro Pro (PRO)"), and the panel title SHALL be "Plan pricing" in English.

---

## Open Questions (with defaults)

1. **Pending source.** KCA has no console subscription status. Default: Pending = subscribers whose latest known tier (any earlier month, or the lifetime scan) is an Individual_Tier and who have no activity in the selected month. People who never appeared in any CSV are invisible. A later option is a user-list source (IAM Identity Center / Kiro user list export).
2. **CSV tier codes.** The ETL normalizer comment lists `PRO`, `PRO_PLUS`, `PRO_MAX`, `POWER`, `POOLING`. Default: match tier names case-insensitively against Pricing_Config; an unseen code goes to `unknownTier` (Requirement 2.6), never to a plan. Confirm the codes with a real CSV.
2a. **Free trial.** The plan page shows 500 trial credits for 12 months on the first upgrade to Pro. Default: out of scope. The CSV is not known to expose trial credits, so a trial user's allowance would be unknown. Such users are not detected; the assumption is listed in the UI (Requirement 7.9).
3. **Multi-month range.** Default: month-by-month average of per-user credits (Requirement 1.2). Option: only single month in the first release.
4. **Pool add-on credit price.** Default 0.04/credit (the individual add-on price), shown as an assumption and configurable. Add-on credits are bought once and last 12 months; the simulation prices the credits above capacity month by month.
5. **Seats for the simulation.** Default: all individual subscribers including pending; toggle to active only.
