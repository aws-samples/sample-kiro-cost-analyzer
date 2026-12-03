# Implementation Plan: Plan Utilization and Pool Simulation

## Overview

Backend first: plan catalogue and the pure engine, then API and SSM config, then frontend views, then i18n, tests and docs. No ETL change, no reprocessing.

## Tasks

- [x] 1. Plan catalogue and tier normalization
  - [x] 1.1 Confirm validation and parsing need no change; old configs stay valid (no change needed)
    - _Requirements: 11.3_
  - [x] 1.2 Add `DEFAULT_PLAN_CATALOGUE` (Pro 20/1000, Pro+ 40/2000, Pro Max 100/5000, Power 200/10000, add-on 0.04) in `backend/handlers/recommendation_engine.py`
    - _Requirements: 11.1_
  - [x] 1.3 Keep recommendations and inactive subscribers unchanged (regression test)
    - _Requirements: 11.5_
  - [x] 1.4 Add shared `normalize_tier_code` in `layers/shared/shared/`; engine excludes Free-tier users and returns `excludedOutOfScope`
    - _Requirements: 11.6, 11.8_
  - [x] 1.5 Write tests for validation, catalogue and `normalize_tier_code`
    - _Requirements: 11.1-11.6_

- [x] 2. Utilization engine (pure)
  - [x] 2.1 Implement `bucket_for`, `classify_users`, `tier_totals` in `backend/handlers/plan_utilization_engine.py`
    - _Requirements: 2, 3, 4_
  - [x] 2.2 Implement `simulate_pool`
    - _Requirements: 7_
  - [x]* 2.3 Property tests: bucket sum, no double count, unused identity, monotonic boundaries, pooled and pending exclusion, unknown is not zero, simulation conservation
    - **Properties 1-8**
    - _Requirements: 3.2, 3.4, 5.4, 7.6_

- [x] 3. API and configuration
  - [x] 3.1 `plan_utilization_handler.py`: `GET /api/usage/plan-utilization` with month range, pending scan, drill-down, input validation; register routes in `backend/handler.py`
    - _Requirements: 1, 3.5, 4, 8_
  - [x] 3.2 `GET /api/usage/pool-simulation` with validated what-if overrides
    - _Requirements: 7_
  - [x] 3.3 `GET/PUT /api/config/pool-pricing` (SSM `/kiro-cost-analyzer/pool-pricing`), IAM in `template.yaml`
    - _Requirements: 7.8_
  - [x] 3.4 Handler tests: defaults, 400s, admin-only, partial month, mid-month migration, no PII in logs
    - _Requirements: 1, 2, 8_

- [x] 4. Frontend views
  - [x] 4.1 Types in `frontend/src/types/index.ts` and API client functions
    - _Requirements: 3, 7_
  - [x] 4.2 `tierNames.ts` helper; use it in `UsageTable` and recommendation texts; Pro Max name
    - _Requirements: 11.7_
  - [x] 4.3 `PlanGovernanceTable`, `UtilizationByPlanChart`, `ActiveUsersByBandChart`, month selector, pooled summary card
    - _Requirements: 1.4, 5, 6_
  - [x] 4.4 `BucketDrilldownTable` modal opened from a bar segment
    - _Requirements: 5.6, 3.5_
  - [x] 4.5 `PoolSimulationPanel` with assumptions, what-if form and `PoolSettingsPanel` in Settings
    - _Requirements: 7_
  - [x] 4.6 `PricingSettingsPanel`: catalogue defaults, "Load Kiro defaults", four-tier defaults
    - _Requirements: 11.4_
  - [x] 4.7 New "Plan governance" tab in `DashboardPage.tsx`; check `chart-components` dependency
    - _Requirements: 5_

- [x] 5. i18n
  - [x] 5.1 `planUtilization.*` keys in `en.json` and `pt-BR.json`, update `keys.d.ts`, bucket labels per Requirement 9.3
    - _Requirements: 9_

- [x] 6. Frontend tests (vitest)
  - [x]* 6.1 Render tests in EN and pt-BR, count invariants, drill-down count, unknown values, notices, pricing panel defaults
    - _Requirements: 5, 7, 9, 11.4_

- [x] 7. Documentation
  - [x] 7.1 `docs/features.md` (section "Plan utilization and pool simulation"), `docs/changelog.md`; state formulas, limits, open questions
    - _Requirements: 10_

- [x] 8. Checkpoint: backend `pytest`, frontend `vitest` and `tsc` pass; demo deploy only with `make deploy` and owner approval
