# Design — credit pooling compatibility

- **ETL**: `normalizer` adds `usageLimit` (None when absent) and `overageReported`; `csv_processor` emits `usageLimit`/`overageEnabled` only when reported; `AnalyticsWriter.increment_daily_stats` SETs them on `STATS#DAILY#` (no ADD, so re-ingestion cannot sum them).
- **Aggregation**: `scan_user_stats` classifies each daily row by its own tier into `pooledCredits`/`individualCredits` (+ day counts), derives `subscriptionModel`, latest `overageEnabled`/`usageLimit` and `hasIndividualLimit`. Summary gains `totalPooledCredits`/`totalIndividualCredits`.
- **Recommendations**: skip users whose latest tier is `POOLING`; project from individual days only; `overage_enabled` from the stored value with legacy fallback; lifetime inactive scan skips pooled users; `pooling.pooledUsersExcluded` reports the count.
- **Per-row segments**: `increment_daily_stats` also ADDs credits and set-unions tier/limit/overage into `pooled*`/`individual*` attributes by the row's own tier. `fold_daily_item` reads them; days without them follow their stored tier (no backfill). Latest day with plan facts decides tier/limit/overage; conflicts give unknown and `planAmbiguous`, which excludes the user from recommendations.
- **Rejected**: inferring the split of days stored before segments existed; inventing pool capacity from seats x 500 (not in the CSV).

## Correctness properties
- pooled + individual = total for every user and summary.
- A pooled latest-tier user never appears in recommendations or inactive subscribers.
