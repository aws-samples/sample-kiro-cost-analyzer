# Features

> Back to [README](../README.md)

This document walks through the Kiro Cost Analyzer feature set with screenshots. The README keeps a condensed list; this page is the full tour.

## Contents

- [Dashboard and analytics](#dashboard-and-analytics)
- [Tier optimization](#tier-optimization)
- [Credit pooling](#credit-pooling)
- [User engagement and segmentation](#user-engagement-and-segmentation)
- [AI-powered analysis](#ai-powered-analysis)
- [Internationalization and UX](#internationalization-and-ux)
- [Multi-account deployment](#multi-account-deployment)
- [Administration](#administration)

---

## Dashboard and analytics

- **Account Overview** — Total credits consumed, daily/weekly timeline charts, breakdown by tier (Free/Pro/Enterprise) and client type (IDE/CLI/Web).
- **Per-User Usage Table** — Sortable, filterable table with search, pagination, and export to CSV/JSON.
- **Model Distribution** — Pie chart showing which AI models are being used and how often.
- **Trigger Distribution** — Breakdown of how prompts are initiated (manual, auto-complete, inline, etc.).

<!--
SCREENSHOT — hero
File: screenshots/dashboard.png
Replace via the workflow in screenshots/README.md (anonymize per the rules there).
-->
![Kiro Cost Analyzer dashboard — overview cards showing total credits, active users, daily average, and last-updated timestamp; a daily-usage timeline chart; and tier and client-type breakdowns segmented across the active period.](screenshots/dashboard.png)

<!--
SCREENSHOT — per-user usage table
File: screenshots/users.png
-->
![Per-user usage table on the Users tab showing user, email, subscription tier, total credits, overage credits, last-active date, and a status badge column. The toolbar above the table shows search, filter, and pagination controls.](screenshots/users.png)

<!--
SCREENSHOT — tier and client-type breakdowns
File: screenshots/breakdown-by-tier.png
-->
![Breakdown view segmenting account-wide credit consumption by subscription tier (Free, Pro, Pro Plus, Power) and by client type (IDE, CLI, Web), each rendered as a stacked bar with credit totals and percentage share.](screenshots/breakdown-by-tier.png)

## Tier optimization

- **Upgrade/downgrade recommendations** — Projects monthly credit trajectory per user, identifies who would benefit from a tier change.
- **Annual savings calculator** — Estimates cost savings from right-sizing tiers across the organization.
- **Visual indicators** — Inline badges on user rows mark candidates for upgrade, downgrade, or already-optimal tier.

<!--
SCREENSHOT — tier optimization recommendations
File: screenshots/recommendations.png
-->
![Tier optimization recommendations tab. A summary card displays total recommended changes, projected annual savings, and users analyzed. Below it, a table lists per-user recommendations with current tier, recommended tier, projected monthly cost delta, and a colored badge marking each row as upgrade, downgrade, or optimal.](screenshots/recommendations.png)

## Credit pooling

Kiro [credit pooling](https://kiro.dev/docs/enterprise/credit-pooling/) replaces per-user allowances with one shared pool. The [CSV report](https://kiro.dev/docs/enterprise/monitor-and-track/user-activity/csv/) marks pooled users with `Subscription_Tier` = `POOLING`.

- **Observed consumption, split per row** — every ingested row adds its credits to the `pooledCredits` or `individualCredits` attribute of that user/day according to its own `Subscription_Tier`, so rows of one user and day from different clients or profiles never overwrite each other and the result does not depend on file order (100 individual + 40 pooled is always 100/40). The Overview adds *Individual Plan Credits (observed)* and *Pooled Credits (observed)* cards when pooled usage exists, and `/api/usage` returns `pooledCredits`, `individualCredits` and `subscriptionModel` (`pooling`, `individual`, `mixed`, `unknown`) per user. A user who migrates mid-month keeps each credit once, under the model active that day.
- **`Usage_Limit`** — shown per user in the Users table (EN/PT-BR): the number, *No individual limit (shared pool)* for `999999` (`hasIndividualLimit: false`), or *Unknown* (`usageLimit: null`) when not reported, never `0`. It comes from the user's latest day that reported plan facts. If that day holds several limits, tiers, overage values or both models (other clients/profiles), the value is unknown and the user is `planAmbiguous`; nothing is taken from another day.
- **Recommendations** — pooled users get no upgrade/downgrade and no inactive-subscriber flag, because the pool, not the user, is the spending boundary and an idle pooled seat is not an individual saving. The response reports how many were excluded (`pooling.pooledUsersExcluded`). Users with an ambiguous latest day are also excluded from both lists (`pooling.ambiguousUsersExcluded`) instead of being guessed. For users who changed model, only their individual-plan days feed the projection. `Overage_Enabled` is the value Kiro reported.
- **Not provided** — pool balance, seat counts, purchased credits, expiry and consumption forecasts. The CSV does not carry them, so the dashboard does not invent them. Per-model `*_credits` and `unallocated_credits` columns are ignored.

### Historical coverage and limits

- Data ingested before this change has no `Overage_Enabled` or `Usage_Limit` on its daily rows and is **not reprocessed**. For those rows recommendations keep the previous assumption (a set tier implies overage enabled) until newer rows arrive; `usageLimit` stays unknown.
- Days ingested before this change have no per-model attributes and are **not backfilled**. Such a day is read as a whole by its stored tier (`POOLING` = pooled, otherwise individual) and gives no limit or overage beyond what was stored. If a mixed day was stored before this change, the split is lost and is not inferred. **Preservable:** when a day stored that way receives its next row, the same atomic update copies the day's old tier and total to `legacyTier`/`legacyCredits` first, so a later row of another tier no longer reassigns them (old PRO 100 + new pool 40 stays 100 individual / 40 pooled, and the mirror). That day's limit and overage are then unknown and it is flagged ambiguous (no recommendation, no limit shown). **Lost:** a day already updated before this snapshot existed, or a day that was mixed before segments, is not recovered.
- Rows without a tier count as individual.
- Re-ingesting a file adds its credits again (existing ETL behavior, unchanged); the per-model tier, limit and overage sets are unions, so they do not grow.

## User engagement and segmentation

- **Engagement funnel** — Visual funnel segmenting users into Power / Active / Light / Idle / Dormant based on configurable thresholds.
- **Churn risk detection** — Flags users trending toward inactivity with declining usage patterns.
- **Dormant user detection** — Identifies users inactive for 30+ days with frequency badges and last-active timestamps.
- **Configurable thresholds** — Adjust engagement segment boundaries via the Settings page.

<!--
SCREENSHOT — engagement funnel and segmentation
File: screenshots/user-engagement.png
-->
![User engagement view showing a five-stage funnel from total users down to power users alongside a segmentation panel that classifies the active user base into Power, Active, Light, Idle, and Dormant tiers, each with its count and percentage of the total.](screenshots/user-engagement.png)

## AI-powered analysis

- **Git-Kiro correlation** — On-demand AI agent (Claude Sonnet 4.6 via Amazon Bedrock AgentCore) semantically correlates Kiro prompts with commits and pull/merge requests from GitHub and GitLab (including self-hosted GitLab CE instances) and produces an Impact Score (0–100) with per-item confidence.
- **Bilingual insights** — Insights are generated in English and Brazilian Portuguese in a single LLM call, so switching the UI locale renders the same recommendations in the active language with no additional cost.
- **Prompt categorization** — Automatic classification via Amazon Bedrock Claude Haiku 4.5 across 14 categories (Code Generation, Debugging, Refactoring, Documentation, Testing, etc.).
- **Feedback loop** — Users correct categories via modal; admins approve corrections; approved examples enrich the classifier's few-shot prompt dynamically.

<!--
SCREENSHOT — per-user productivity report with Git-Kiro Impact Score
File: screenshots/user-activity-report-1.png
-->
![Per-user productivity report showing the Activity Overview cards (total interactions, prompts, days active, daily average), a daily activity timeline chart, an activities-by-category table, and the AI-generated Impact Score block with bilingual insights summarizing the developer's recent work.](screenshots/user-activity-report-1.png)

<!--
SCREENSHOT — bilingual AI-generated insights
File: screenshots/insights.png
-->
![AI-generated insights panel from the productivity report showing the Impact Score progress bar with a Very High classification and a list of titled insights — Excellent Productivity, Excellent Thematic Coverage, Real Security Priority, and so on — each with a short paragraph explaining the observed pattern.](screenshots/insights.png)

## Internationalization and UX

- **Multi-language** — English (default) plus Brazilian Portuguese, runtime switching with no page reload.
- **Dark mode** — Full Cloudscape dark theme support.
- **Locale-aware formatting** — Numbers, dates, and times formatted per active locale.
- **Cron humanizer** — Translates cron/rate expressions into human-readable schedule descriptions.

## Multi-account deployment

- **Cross-account S3** — AWS STS AssumeRole for reading logs from S3 buckets in other AWS accounts.
- **Cross-account Identity Center** — Resolves user names from IAM Identity Center in a separate account.
- **Defense-in-depth** — Cognito + API Gateway authorizer + JWT claim scoping + CSP headers + CORS restriction.

See [deploy.md](deploy.md#scenario-b--cross-account) for the cross-account setup steps.

## Administration

- **ETL management** — Manual trigger, schedule configuration (cron/rate), execution history with status.
- **User management** — Cognito user CRUD, admin group assignment, custom attribute mapping.
- **Git repository config** — Add/remove GitHub or GitLab repos for correlation analysis, user-to-git-username mapping per provider.
- **Settings** — Source bucket, prefixes, cross-account role ARNs, engagement thresholds.
