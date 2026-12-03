# Requirements — credit pooling compatibility

1. WHEN a CSV row has `Subscription_Tier` = `POOLING` THEN the system SHALL count its credits as pooled consumption for that day and never as individual-plan consumption.
2. WHEN a user changes model within a period THEN each daily credit SHALL be counted exactly once under the model active that day.
3. THE system SHALL preserve `Usage_Limit`; `999999` SHALL mean no individual limit and an absent value SHALL be unknown, not zero.
4. THE recommendation handler SHALL use the reported `Overage_Enabled`. IF it was never stored (pre-pooling rows) THEN the previous assumption SHALL apply.
5. THE system SHALL NOT produce upgrade, downgrade or inactive-subscriber savings for pooled users.
6. THE API and dashboard (EN and PT-BR) SHALL show observed pooled and individual consumption only: no balance, seats or forecasts.
7. THE documentation SHALL state historical coverage and limits. Existing data SHALL NOT be reprocessed.
