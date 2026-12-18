# Architecture

> Back to [README](../README.md)

This document describes the architecture of the Kiro Cost Analyzer sample: the high-level component layout, the two main runtime flows (ETL and Git-Kiro correlation), the DynamoDB schema, and the design decisions behind the choices that are most likely to surprise a reader. The goal is to make the code easier to read, fork, and adapt.

## Contents

- [High-level overview](#high-level-overview)
- [Authentication and session flow](#authentication-and-session-flow)
- [ETL pipeline](#etl-pipeline)
- [Git-Kiro correlation agent](#git-kiro-correlation-agent)
- [DynamoDB schema](#dynamodb-schema)
- [Project structure](#project-structure)
- [Design decisions](#design-decisions)

---

## High-level overview

![Architecture diagram: users reach the frontend on Amazon CloudFront and Amazon S3 and sign in with Amazon Cognito; Amazon API Gateway, authorized by Cognito, calls the Backend API Lambda, which reads and writes Amazon DynamoDB, the S3 data bucket and SSM Parameter Store and invokes a Correlation Worker Lambda; the worker calls the Git-Kiro Correlation Agent on Amazon Bedrock AgentCore Runtime with Claude Sonnet 4.6, a GitHub Tool through AgentCore Gateway, a GitLab Tool over HTTPS and a Kiro Data Tool Lambda that queries DynamoDB; an EventBridge Scheduler starts the Step Functions ETL pipeline, which reads the Kiro source S3 bucket and runs ListFiles, a Distributed Map of Parse and Writer, RecordStatus, ListUncategorized, a Map of CategorizePrompt calling Bedrock Claude Haiku 4.5 with a guardrail, and ReconcileUsers against IAM Identity Center](architecture.png)

> **The diagram above is stale on one point: sign-in.** It still labels Amazon Cognito as the sign-in provider and shows Amazon API Gateway authorized by a Cognito authorizer, with the API as a separate public endpoint. The deployed stack signs users in through **AWS IAM Identity Center federated into Cognito over SAML 2.0**, authorizes requests with a **session-cookie Lambda authorizer** (`SessionAuthorizerFunction`), and serves API Gateway as a **second CloudFront origin** behind `/api/*` so the API is same-origin with the SPA. Re-exporting `architecture.png` from `architecture.drawio` is a manual draw.io step left to the maintainer; the `.drawio` source carries the same stale sign-in labels. The [Authentication and session flow](#authentication-and-session-flow) section below is authoritative.

**Stack:** AWS SAM · Python 3.13 · React 19 · TypeScript · Cloudscape · AWS Step Functions · Amazon DynamoDB · Amazon S3 · AWS IAM Identity Center (SAML federation) · Amazon Cognito (SAML service provider) · Amazon CloudFront · Amazon Bedrock · Amazon Bedrock AgentCore.

The system is composed of four runtime surfaces:

| Surface | Technology | Responsibility |
|---|---|---|
| **Frontend SPA** | React 19, TypeScript, Cloudscape, `react-i18next` | Dashboard behind an Identity Center sign-in. Holds no credential: the session lives in an `HttpOnly` cookie and "who am I" is the answer to `GET /api/me`. Consumes the Backend API and renders metrics, tier optimization, engagement, and Git correlation. |
| **Backend API** | AWS Lambda (Python 3.13), API Gateway REST, `SessionAuthorizerFunction` (REQUEST Lambda authorizer) | Stateless request/response. Re-derives the caller's scope from the authorizer context on every request. Reads from DynamoDB, writes feature-flag and threshold values to SSM, triggers ETL on demand, calls AgentCore for correlation. |
| **Sign-in BFF** | AWS Lambda (Python 3.13), Amazon Cognito hosted UI, AWS IAM Identity Center | `AuthFunction` serves the three unauthenticated `/api/auth/*` routes: it builds the hosted-UI authorization URL, exchanges the authorization code server-side with the app client secret, resolves the caller's Identity Center user id and group membership, and issues the session cookie. |
| **ETL pipeline** | AWS Step Functions Standard + Distributed Map Express, AWS Lambda, EventBridge Scheduler | Daily (or on-demand) ingestion of Kiro activity CSVs and prompt logs from S3 into DynamoDB. Runs a categorization phase backed by Bedrock and a reconcile pass against Identity Center. |
| **Correlation agent** | Amazon Bedrock AgentCore, Claude Sonnet 4.6, MCP and direct-HTTPS tools | On-demand semantic correlation between a developer's Kiro prompts and their Git activity on GitHub and/or GitLab, selected per repository by that repository's configured provider. Result is cached in DynamoDB for 7 days. |

All of them sit inside a single AWS account by default, with an opt-in cross-account variant for the source S3 bucket and IAM Identity Center.

---

## Authentication and session flow

Identity Center is the only identity source. Cognito is the SAML service
provider and holds no password, no group, and no directory of its own — see
[Why Cognito is still in the stack](security.md#why-cognito-is-still-in-the-stack).

The browser never holds a Cognito token. `AuthFunction` is a
backend-for-frontend: the app client is confidential (`GenerateSecret: true`),
so the code exchange has to happen server-side, and what the browser gets back
is an opaque session id.

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser (SPA)
    participant CF as CloudFront
    participant A as AuthFunction
    participant D as AnalyticsTable
    participant C as Cognito hosted UI
    participant I as IAM Identity Center

    B->>CF: GET /api/auth/login
    CF->>A: (ApiOrigin behind /api/*)
    A->>D: PutItem OAUTHSTATE#{state} (PKCE verifier, TTL 10 min)
    A-->>B: 200 { authorizeUrl }
    B->>C: /oauth2/authorize?identity_provider=IdcSaml&code_challenge=…
    C->>I: SAML AuthnRequest
    I-->>C: signed assertion -> /saml2/idpresponse
    C-->>B: 302 /api/auth/callback?code&state
    B->>CF: GET /api/auth/callback
    CF->>A: (ApiOrigin behind /api/*)
    A->>D: DeleteItem OAUTHSTATE#{state} (ConditionExpression)
    A->>C: POST /oauth2/token (code, verifier, client secret)
    C-->>A: id_token, access_token, refresh_token
    A->>I: resolve Identity Center user id + group membership
    A->>D: PutItem SESSION#{sessionId} (TTL 8 h)
    A-->>B: 302 / + Set-Cookie kca_session (HttpOnly) + kca_csrf
```

The conditional `DeleteItem` before the token exchange is what makes `state`
single-use: a replayed callback fails the condition and is rejected before any
Cognito call.

On every subsequent request CloudFront forwards the cookie to API Gateway,
`SessionAuthorizerFunction` reads `SESSION#{sessionId}`, refreshes the stored
group membership when it is stale, and returns `Allow` with
`{userId, scope, groupIds, displayName}` or `Deny`.

**The caller's `userId` is the Identity Center user UUID, and that is the same
value as the `USER#{userId}` partition key** — there is no translation step at
request time. Resolving it does not trust the format of the SAML subject, which
AWS does not document: if the subject has the identity store UUID shape it is
*confirmed* with `identitystore:DescribeUser` (a Cognito `sub` is a UUID too, so
the shape alone proves nothing), and otherwise, or if that confirmation fails,
it is resolved from the federated email through `identitystore:ListUsers`. The
mapping is then cached in `UserNamesTable`, whose `EmailIndex` GSI keeps that
lookup off a table scan. If neither path resolves, sign-in fails explicitly
rather than issuing a session bound to a Cognito `sub`.

Administrator access is membership of the Identity Store group named by the
`AdminGroupId` parameter, surfaced as `scope: "global"`; every other caller is
`scope: "self"`. `backend/auth/scope.py` is the single place that maps a scope
to a data-visibility decision.

Full design, rejected alternatives and correctness properties:
[`.kiro/specs/idc-federated-authentication/`](../.kiro/specs/idc-federated-authentication/design.md).

---

## ETL pipeline

![ETL pipeline data flow diagram showing five phases: List Phase, Parse and Write Phase with Distributed Map Express, Record Status phase, Categorization Phase using Amazon Bedrock Claude Haiku 4.5, and Reconcile Users Phase that compares the local cache against IAM Identity Center](etl-data-flow.png)

### Step Functions topology (Standard + Distributed Map Express)

A Standard state machine wraps a **Distributed Map** that runs **Express** child workflows. The combination is intentional — see [Distributed Map Express](#why-distributed-map-express) under Design Decisions.

| # | Lambda | Responsibility |
|---|---|---|
| 1 | **ListFiles** | Asks the ordered source-adapter registry to discover and claim objects, queries `ProcessedFilesTable` to skip already-processed entries, and returns up to 500 new files per batch. When `hasMore=true`, the state machine loops back. |
| 2 | **Parse** | Resolves the adapter from `fileType`, reads/parses/normalizes through it, resolves `userId → displayName` via IAM Identity Center with a `UserNamesTable` cache, and offloads prompt content over 4 KB to S3 before it can cross the Step Functions payload boundary. |
| 3 | **Writer** | Dispatches by the adapter's record kind and persists normalized records to DynamoDB: dynamic `UpdateItem ADD` for source-present daily/global metrics, `PutItem` for prompt metadata, and `UpdateItem ADD` for model/trigger/category distributions. |
| 4 | **MarkProcessed** | Direct Step Functions → DynamoDB `PutItem` task — no Lambda code. Marks the file processed with timestamp and record count. |
| 5 | **RecordStatus** | Reads every batch manifest written to S3 by `ResultWriter`, unwraps each child execution's JSON-string `Output`, summarizes whole-execution processed/failed/write counts, and writes the result to SSM Parameter Store and execution history. |

Before the first ListFiles call, the state machine initializes a small manifest-reference accumulator. Each `ProcessFiles` pass adds its `{bucket, key}` after the Distributed Map completes and before `hasMore` loops, so runs larger than the 500-file batch cap retain every batch without carrying child outputs in the Step Functions payload. `RecordStatus` also accepts the previous single-manifest event fields for executions already in flight during a deployment.

### Source-adapter seam

Source-specific discovery, path claiming, S3 reading, parsing, and normalization live in `etl/sources/`. `ListFiles`, `Parse`, and `Writer` depend only on the ordered registry and the `SourceAdapter` contract; adding a source requires one adapter module and one registry entry rather than edits to all three handlers. To extend the pipeline: implement the contract in a new module, add one instance to the ordered `REGISTRY` tuple, then add golden adapter and registry-dispatch tests for its canonical name, aliases, claims, and normalized output.

Each adapter declares a canonical source type, deploy-window aliases, its Step Functions wire type, record kind (`activity` or `prompt`), and source capabilities such as prompt-content placement. The current Kiro adapters use canonical names `kiro_csv` and `kiro_prompt_log`, while `ListFiles` continues emitting the legacy wire values `csv` and `prompt`. `Parse` and `Writer` accept both forms, and `Parse` preserves the incoming `fileType`, so executions already in flight remain compatible while Lambda versions roll out.

Discovery is deterministic: adapters are consulted in registry order, the first claim wins, and duplicate aliases or wire types fail registry construction. The analytics writer adds only metrics present in the normalized record. This preserves the existing Kiro credit/message attributes while allowing a future activity adapter to supply token/cache/cost metrics without changing shared writer dispatch; absent metrics are not materialized as zero.

When `ListFiles` returns zero new files, the state machine takes a short-circuit path that writes a `RecordStatusNoFiles` SSM summary and then **rejoins the categorization and reconcile phases** below. The categorization pass runs on every execution so an admin can re-categorize prompts already in the table by manually resetting their `category` to `NOT_CATEGORIZED`, without re-ingesting source data.

### Categorization phase (Standard Map, post-ETL)

Runs on every execution, regardless of whether the ingestion phase processed any new files:

| # | Lambda | Responsibility |
|---|---|---|
| 6 | **ListUncategorized** | Scans DynamoDB for prompts where `category = "NOT_CATEGORIZED"` and writes the list to S3 for the Map iterator. |
| 7 | **CategorizePrompt** | Loads the prompt content (inline or from S3), invokes Bedrock Claude Haiku 4.5 via the `global.anthropic.claude-haiku-4-5-*` cross-region inference profile (Global CRIS) so the call lands in the same region as the regional `AWS::Bedrock::Guardrail`. Classifies into one of 14 categories and updates the DynamoDB item. Transient errors (throttling, service exception) retry with exponential backoff up to 6 times; fatal errors propagate without catch. |

The Standard Map runs with `MaxConcurrency=50`. Errors are tagged `"Classification Error"` instead of being silently coerced to `"Other"`, so they remain visible in the dashboard.

### Reconcile phase (terminal step)

After the categorization pass, the state machine invokes the **ReconcileUsers** Lambda. It paginates `identitystore:ListUsers`, scans the `UserNamesTable`, and updates each row's `status` / `tombstonedAt` / `lastSeenInIdc` based on whether the user still exists in IDC. It also scans the analytics table (`ACTIVITY_SUMMARY` rows) so that users who left IDC before their name was ever resolved get a names row and are tombstoned like any other. It never tombstones a user whose last activity was within the last 90 days, or whose id is not in Identity Center format (for example `crew-...` ids), because their absence from `ListUsers` proves nothing. If the analytics scan fails, the run skips those extra users and continues. The step is wrapped in `Catch: ["States.ALL"]` so reconcile failures cannot fail the pipeline. See `.kiro/specs/user-tombstoning/` for the full design and the four correctness properties (idempotence, no false tombstones on errors, history preservation, restore symmetry).

### Sequence diagram — happy path

```mermaid
sequenceDiagram
    autonumber
    participant ESch as EventBridge Scheduler
    participant SF as Step Functions (Standard)
    participant LF as ListFiles Lambda
    participant PF as ProcessedFilesTable
    participant DM as Distributed Map (Express)
    participant Pa as Parse Lambda
    participant S3 as Source S3 / Data S3
    participant W as Writer Lambda
    participant AT as AnalyticsTable
    participant SSM as SSM Parameter Store

    ESch->>SF: StartExecution (cron)
    SF->>LF: invoke
    LF->>S3: ListObjectsV2
    LF->>PF: BatchGet (skip processed)
    LF-->>SF: { files[], hasMore }
    SF->>DM: iterate files
    par per-file child execution
        DM->>Pa: invoke (s3Key)
        Pa->>S3: GetObject
        Pa-->>DM: normalized records
        DM->>W: invoke (records)
        W->>AT: UpdateItem ADD (daily + distributions)
        W->>AT: PutItem (prompt metadata)
        W->>S3: PutObject (large prompts > 4 KB)
        DM->>PF: PutItem (mark processed)
    end
    SF->>SSM: PutParameter (etl-status summary)
```

---

## Git-Kiro correlation agent

On-demand semantic correlation powered by Amazon Bedrock AgentCore (Claude Sonnet 4.6), across GitHub and GitLab repositories.

![Git-Kiro correlation data flow diagram showing cache check, agent invocation with GitHub and GitLab tools, and result persistence](git-kiro-correlation-flow.png)

> The `.drawio` source now adds the GitLab egress path (repository descriptor → GitLab Tool → GitLab instance) alongside the existing GitHub path. Re-exporting `git-kiro-correlation-flow.png` from the updated source is a manual draw.io step left to the maintainer — the image above still shows the GitHub-only correlation flow.

### How a correlation request is served

1. The user opens the Productivity page and selects a developer.
2. The Backend API checks `AnalyticsTable` for a cached `ANALYSIS#…` item with TTL still valid (7 days).
3. On cache miss, the backend builds a provider-tagged repository descriptor per configured repository (provider, location parameters, and a repository-scoped SSM token identifier — never the token value itself) and invokes the AgentCore runtime, which orchestrates three tools:
   - **GitHub Tool** — calls the GitHub REST API. Lists commits and PRs for the developer's mapped GitHub username.
   - **GitLab Tool** — calls the configured GitLab instance's REST API v4 directly (no gateway hop), authenticating with the `PRIVATE-TOKEN` header. Lists commits and merge requests for the developer's mapped GitLab username.
   - **Kiro Data Tool** — a Lambda invoked with IAM auth. Returns the developer's prompts and daily stats from DynamoDB.

   The agent calls the tool matching each repository descriptor's provider; a repository with no user mapping for its provider is excluded from the analysis rather than guessed at.
4. Claude Sonnet 4.6 reasons over all datasets and produces a structured response: `impactScore` (0–100), individual `correlations` (prompt ↔ commit/PR/MR with confidence), and natural-language `insights`. GitLab merge requests and GitHub pull requests are treated as the same concept for correlation purposes.
5. The result is written back to `AnalyticsTable` with a 7-day TTL and returned to the client.

### Sequence diagram — cache miss

```mermaid
sequenceDiagram
    autonumber
    participant FE as Frontend (Productivity page)
    participant API as Backend Lambda
    participant AT as AnalyticsTable
    participant AC as Bedrock AgentCore Runtime
    participant GH as GitHub Tool
    participant GL as GitLab Tool (direct REST API v4)
    participant KD as Kiro Data Tool (Lambda)
    participant Be as Bedrock Claude Sonnet 4.6

    FE->>API: GET /api/productivity/{userId}/correlation
    API->>AT: Query ANALYSIS#{date}#…
    AT-->>API: no item (cache miss)
    API->>AC: InvokeAgentRuntime(userId, period, repos[] with provider)
    AC->>GH: get_github_activity (per GitHub repository)
    GH-->>AC: commits[], pull_requests[]
    AC->>GL: get_gitlab_activity (per GitLab repository)
    GL-->>AC: commits[], pull_requests[] (merge requests)
    AC->>KD: get_prompts + get_daily_stats
    KD->>AT: Query USER#{userId}
    AT-->>KD: prompts[], dailyStats[]
    KD-->>AC: prompts[], dailyStats[]
    AC->>Be: reason(commits, prs/mrs, prompts)
    Be-->>AC: { impactScore, correlations[], insights }
    AC-->>API: structured response
    API->>AT: PutItem ANALYSIS# (TTL +7d)
    API-->>FE: 200 OK
```

### GitHub token permissions

| Permission | Access | Reason |
|---|---|---|
| Contents | Read-only | List commits |
| Pull requests | Read-only | List PRs |
| Metadata | Read-only | Required by GitHub for any repo access |

Restrict the token to only the repositories you intend to analyze. `Administration` and `Commit statuses` are not required.

### GitLab token scopes

The GitLab integration uses a GitLab Personal Access Token, sent on the `PRIVATE-TOKEN` header rather than `Authorization` — a distinct authentication mechanism from GitHub's OAuth-style token header, not a variant of it.

| Scope | Reason |
|---|---|
| `read_api` | List commits and merge requests via the REST API v4 |
| `read_repository` | Read commit history for the configured project |

Personal Access Tokens only — GitLab OAuth apps are out of scope for this sample. The token is stored per repository in SSM Parameter Store (`SecureString`, path `/kiro-cost-analyzer/git-tokens/{repoId}`), the same layout used for GitHub tokens — provider-independent. Certificate verification is always enabled for GitLab requests, with no opt-out — see [TLS certificate trust](deploy.md#tls-certificate-trust). See [GitLab integration prerequisites](deploy.md#gitlab-integration-prerequisites) for the self-hosted network-reachability precondition.

---

## DynamoDB schema

The project uses a single-table design for analytics data, plus a small auxiliary table for category-correction feedback. See [Single-table design](#why-single-table-design) under Design Decisions.

### AnalyticsTable

| PK | SK | Description | Key attributes |
|---|---|---|---|
| `USER#{userId}` | `STATS#DAILY#{YYYY-MM-DD}` | Daily per-user stats | `totalCredits`, `overageCredits`, `totalMessages`, `totalConversations`, `totalInteractions`, `subscriptionTier`, `clientType`, `modelMessages` (Map) |
| `USER#{userId}` | `STATS#MODEL#{normalizedModelId}` | Distribution by model | `count`, `rawModelId` |
| `USER#{userId}` | `STATS#TRIGGER#{normalizedTrigger}` | Distribution by trigger | `count`, `rawTriggerType` |
| `USER#{userId}` | `STATS#CATEGORY#{normalizedCategory}` | Distribution by category | `count`, `rawCategory` |
| `USER#{userId}` | `PROMPT#{timestamp}#{requestId}` | Prompt metadata | `requestId`, `modelId`, `triggerType`, `promptLength`, `responseLength`, `displayName`, `userName`, `region`, `accountId`, `conversationId`, `utteranceId`, `customizationArn`, `contentInS3`, `category`, `[prompt, response]` |
| `USER#{userId}` | `ACTIVITY_SUMMARY` | User activity frequency tracking | `firstActiveDate`, `lastActiveDate`, `activeDays` |
| `USER#{userId}` | `ANALYSIS#{date}#{time}#{id}` | Cached correlation analysis | `impactScore`, `impactLevel`, `correlations`, `insights`, `period`, `model`, `tokensUsed`, `analyzedAt`, `TTL` |
| `USER#{userId}` | `GITMAP#{provider}#{gitUsername}` | Git username mapping | `provider`, `gitUsername`, `gitEmail`, `createdAt`, `createdBy` |
| `USER#{userId}` | `GITCOMMIT#{date}#{commitHash}` | Git commit activity | `repoId`, `repository`, `message`, `filesChanged`, `linesAdded`, `linesRemoved`, `authorDate` |
| `USER#{userId}` | `GITPR#{date}#{prId}` | Git pull request activity | `prId`, `repoId`, `repository`, `title`, `state`, `createdAt`, `mergedAt`, `commitsCount`, `reviewsCount` |
| `USER#{userId}` | `GITREVIEW#{date}#{reviewId}` | Git review activity | `repoId`, `repository`, `prId`, `reviewType`, `createdAt` |
| `GLOBAL` | `STATS#DAILY#{YYYY-MM-DD}` | Global daily stats | `totalCredits`, `overageCredits`, `totalMessages`, `totalConversations`, `totalUsers` (SS) |
| `GLOBAL` | `STATS#TIER#{tier}#{date}` | Breakdown by subscription tier | `totalCredits`, `overageCredits`, `totalMessages`, `totalConversations` |
| `GLOBAL` | `STATS#CLIENT#{clientType}#{date}` | Breakdown by client type | `totalCredits`, `overageCredits`, `totalMessages`, `totalConversations` |
| `ETL_STATUS` | `EXEC#{executionName}` | ETL execution status | `status`, `filesProcessed`, `recordsWritten`, `timestamp`, `executionArn` |
| `SESSION#{sessionId}` | `SESSION` | Sign-in session — the authority behind the `kca_session` cookie | `userId`, `displayName`, `scope`, `groupIds` (SS, absent when the user is in no group), `csrfToken`, `createdAt`, `groupsResolvedAt`, `TTL` (8 h) |
| `OAUTHSTATE#{state}` | `STATE` | In-flight sign-in transaction, consumed exactly once by a conditional delete | `codeVerifier`, `returnTo`, `createdAt`, `TTL` (10 min) |
| `GITREPO#{repoId}` | `CONFIG` | Git repository configuration | `name`, `url`, `provider`, `ssmTokenPath`, `status`, `createdAt`, `createdBy`, `lastSyncAt`, `lastManualSyncAt` |
| `GITREPO#{repoId}` | `SYNC#{date}` | Git sync run statistics | `commitsCount`, `prsCount`, `reviewsCount`, `duration`, `status` |

**GSI:** `requestId-index` (PK: `requestId`, Projection: `ALL`) — lookup prompts by `requestId`.

### FeedbackTable

| PK | SK | Description |
|---|---|---|
| `FEEDBACK#{requestId}` | `FEEDBACK#{timestamp}` | Category-correction feedback submitted by users for admin review |

### UserNamesTable

A small auxiliary table populated by the **Parse** Lambda's `name_resolver` (cache write on first sight), refreshed by the **ReconcileUsers** Lambda (status flip and timestamp refresh), and also written at sign-in by `AuthFunction` when it resolves an Identity Center user id from a federated email address:

| PK | Description | Key attributes |
|---|---|---|
| `userId` | One row per Kiro user that has ever generated activity or signed in | `email`, `displayName`, `userName`, `resolvedAt`, `status` (`ACTIVE` or `TOMBSTONED`), `tombstonedAt` (set when flipped to `TOMBSTONED`), `lastSeenInIdc` (last reconcile date that confirmed presence) |

**GSI:** `EmailIndex` (PK: `email`, Projection: `INCLUDE` with `displayName` and `userName`) — resolves a federated email address to an Identity Center user id at sign-in without scanning the table.

Read paths default a missing `status` field to `ACTIVE` for backward compatibility with rows written before tombstoning. Tombstoned users stay in the table forever — the row preserves the `displayName` so historical analytics keep human-readable names. See `.kiro/specs/user-tombstoning/` for the full design.

### Sort-key normalization

Distribution items use a normalized sort-key suffix produced by `normalize_sk_value()` from `layers/shared/shared/sk_normalizer.py` (imported as `shared.sk_normalizer` through `SharedLayer`): lowercase → trim → replace special characters with hyphens → collapse hyphens → truncate at 128 chars. The original raw value is preserved in a `raw…` attribute (e.g., `rawModelId`) via `SET if_not_exists` so the dashboard can display the un-normalized form.

---

## Project structure

```
├── template.yaml              # SAM — full infrastructure
├── source-account-role.yaml   # CloudFormation helper — cross-account IAM Role
├── agent/                     # Git-Kiro Correlation Agent (Amazon Bedrock AgentCore)
│   ├── agentcore/             #   AgentCore configuration (model, tools, credentials)
│   └── app/                   #   Agent code (entrypoint, prompts, MCP tools)
├── etl/                       # ETL pipeline Lambdas (Python)
│   ├── *_handler.py           #   Lambda entry points (list, parse, writer, …)
│   ├── processors/            #   csv_processor, prompt_processor
│   └── repository/            #   analytics_writer (DynamoDB writes)
├── backend/                   # Backend API Lambda (Python)
│   ├── handler.py             #   Router — API Gateway → handlers
│   ├── session_authorizer.py  #   API Gateway REQUEST Lambda authorizer (session cookie)
│   ├── auth/                  #   identity.py (IDC user id), scope.py, session.py
│   ├── handlers/              #   One handler per domain (incl. auth_handler.py — the sign-in BFF)
│   ├── repository/            #   Data access layer (DynamoDB)
│   └── models/                #   Dataclasses for typing
├── layers/shared/shared/      # SharedLayer — code shared between backend and etl
│                              #   (structured_logger, sk_normalizer, idc_ids, …)
├── frontend/                  # React SPA (Cloudscape)
│   └── src/
│       ├── pages/             #   Dashboard, User, AccountUsage, Productivity, Admin, Settings, GitSettings, Login
│       ├── components/        #   Reusable UI components
│       ├── i18n/              #   i18n runtime (provider, hook, formatters, resolver)
│       ├── locales/           #   Translation catalogs (en.json, pt-BR.json)
│       ├── theme/             #   Visual mode (light/dark)
│       ├── auth/              #   AuthProvider — session state from GET /api/me, no stored credential
│       └── api/               #   Same-origin HTTP client (cookie credentials + CSRF header)
├── custom_resources/          # CloudFormation Custom Resources
├── scripts/                   # Build-time scripts (check-locales.ts, etc.)
└── tests/                     # Python tests (pytest + moto + hypothesis)
```

---

## Design decisions

This section explains the choices that are likely to look surprising at first glance. Each subsection states the decision, why it was made, and what was rejected.

### Why Distributed Map Express

**Decision.** The fan-out across files uses a Distributed Map with **Express** child workflows, wrapped in a Standard parent state machine.

**Why.**
- The parent stays Standard so its execution history is durable for audit and debugging.
- The fan-out uses a Distributed Map (not Map Inline) because Map Inline caps at 25K events per execution and 256 KB of payload — limits that 7K+ child executions would exceed.
- The children are Express because each one is short, idempotent, and high-volume; Express bills per request and avoids the per-state-transition cost of Standard. Express children also keep the Distributed Map's per-iteration overhead low.

**Rejected alternatives.**
- *Single Standard state machine with Map Inline.* Hits the 25K event limit at this volume.
- *All-Express.* Loses durable audit history at the parent level for the daily ETL run.
- *Lambda fan-out via SQS.* Works, but reproduces orchestration logic the Step Functions Distributed Map already provides (concurrency, retries, error catching, ResultWriter), and is harder to monitor.

### Why single-table design

**Decision.** All analytics data lives in `AnalyticsTable`. Different entities are partitioned by PK prefix (`USER#`, `GLOBAL`, `ETL_STATUS`, `GITREPO#`) and discriminated by SK prefix (`STATS#DAILY#`, `PROMPT#`, `ANALYSIS#`, …). A separate `FeedbackTable` exists only because feedback has a different lifecycle and access pattern (write-once, admin-reviewed, periodically purged).

**Why.**
- Most dashboard queries fetch one user's full timeline plus their distributions. Single-table keeps these on the same partition, reducing reads to one or two `Query` calls.
- Atomic counters via `UpdateItem ADD` work on per-item basis; co-locating per-user distributions with per-user stats keeps writes atomic and ordered.
- On-demand billing makes single-table cheap: no overprovisioned capacity per table.
- Hot-key risk is mitigated because `USER#{userId}` partitions are naturally distributed across users.

**Rejected alternatives.**
- *One table per entity (multi-table relational style).* Triples the read count for the most common dashboard view, multiplies operational surface, and complicates cross-entity transactions.
- *Aurora Serverless v2.* More flexible queries, but at this volume the cost would dominate the bill. Single-table DynamoDB on-demand stays under $1/month for the reference workload.

### Why Bedrock AgentCore for correlation, not a direct Bedrock InvokeModel call

**Decision.** Git-Kiro correlation runs on Amazon Bedrock AgentCore with three tools: GitHub (via the AgentCore Gateway), GitLab (a direct HTTPS call to the configured instance, no gateway hop), and Kiro data (via Lambda).

**Why.**
- The correlation requires **independent data sources per provider plus Kiro's own data** (one or more Git providers + DynamoDB). Giving Claude a tool-use contract instead of having the backend pre-stuff a single mega-prompt lets the model decide which calls to issue, for which repositories, and in what order — including calling both the GitHub and GitLab tools in the same run when a developer has repositories on both.
- AgentCore handles OAuth credential rotation for the GitHub Tool through the Gateway, so the backend never sees the GitHub PAT directly. The GitLab Tool does not go through the Gateway — GitLab authenticates with a static Personal Access Token on the `PRIVATE-TOKEN` header, resolved by the agent from a repository-scoped SSM parameter rather than an OAuth flow — so gateway-mediated rotation does not apply there.
- AgentCore Runtime scales to zero when idle, which matches the on-demand usage pattern (a handful of invocations per week per organization).

**Rejected alternatives.**
- *Direct Bedrock `InvokeModel`.* The backend would need to (a) pre-fetch all Git provider data and all Kiro data, (b) pre-format the prompt, and (c) parse the response. Larger prompt, brittle JSON formatting requirements, no tool-use loop.
- *Periodic Pearson correlation in a scheduled Lambda.* Was the v2.x approach. Statistical correlation is fast and cheap but produces brittle results — Kiro prompts and Git commits do not co-occur on the same day for many real workflows. Semantic correlation produces actionable insights.

### Why a session cookie and a Lambda authorizer, not the Cognito authorizer

**Decision.** The browser holds an opaque session id in an `HttpOnly` cookie, and API Gateway gates requests with `SessionAuthorizerFunction` instead of a built-in Cognito authorizer.

**Why.**
- The app client is confidential (`GenerateSecret: true`), which a SPA cannot hold, so the authorization code exchange has to happen server-side regardless. Once there is a backend-for-frontend, handing the Cognito token back to the browser buys nothing.
- A session whose authority is a DynamoDB record can be revoked. Sign-out deletes `SESSION#{sessionId}` and the next request fails within the authorizer's 60-second cache window; a JWT stays valid until it expires no matter what the server thinks.
- An `HttpOnly` cookie is unreachable from page JavaScript, so an XSS defect cannot read the credential out of `localStorage` — there is nothing in `localStorage` to read.
- Identity Center group membership is not in the Cognito token and never will be. The BFF resolves it from the identity store at sign-in and stores it on the session, so no route pays a directory call.

**Rejected alternatives.**
- *Keep `CognitoAuthorizer` and inject Identity Center groups with a pre-token-generation trigger.* Smaller diff, but it requires the browser to hold a Cognito JWT and cannot revoke a session before the token expires. It also makes the trigger a second place where identity is computed.
- *Direct OAuth 2.0 against Identity Center, with no Cognito at all.* Specified in `.kiro/specs/idc-oauth-authentication/` and refuted by measurement: Identity Center rejects the `authorization_code` grant on a customer managed application. That spec is kept as a negative result.
- *A hand-written SAML service provider in Lambda.* Removes Cognito entirely, but XML canonicalization, signature verification and replay defences are among the most defect-prone code in security engineering — not something to demonstrate bespoke in a published sample.

### Why Cloudscape

**Decision.** The SPA uses Cloudscape Design System exclusively.

**Why.**
- The audience for this sample (AWS customers analyzing Kiro spend) already recognizes Cloudscape from the AWS Console. Familiar patterns lower the cognitive load.
- Cloudscape ships accessible components (keyboard navigation, ARIA, screen-reader semantics) so the sample does not have to re-implement them.
- Cloudscape themes light and dark modes natively.

**Rejected alternatives.**
- *MUI / Chakra / shadcn-ui.* Each requires hand-rolling a design system on top, building tables/charts, and validating accessibility — none of which are the focus of this sample.
- *Plain Tailwind.* Same downside, plus no out-of-the-box table primitive.

### Why two Bedrock models (Haiku and Sonnet)

**Decision.** Categorization uses Claude Haiku 4.5; correlation uses Claude Sonnet 4.6.

**Why.**
- Categorization runs on every prompt ingested by the daily ETL — high volume, narrow task, structured output (one of 14 labels). Haiku 4.5 hits ~95% accuracy on the labeled validation set at $1/$5 per 1M input/output tokens.
- Correlation runs on demand (a few times per week per organization), reasons over a heterogeneous mixed corpus (commits + PRs + prompts), and produces nuanced narrative insights. Sonnet 4.6 is meaningfully better at this kind of multi-source synthesis at $3/$15 per 1M tokens; the lower volume keeps the bill bounded.

**Rejected alternatives.**
- *Sonnet for both.* Triples the categorization cost line for marginal accuracy gain.
- *Haiku for both.* Correlation quality drops noticeably; insights become generic.

### Why English-default i18n with pt-BR as a first-class locale

**Decision.** UI strings flow through `react-i18next`. English is the default; Brazilian Portuguese is a first-class locale (no string is allowed to exist in one catalog and not the other). The build fails if catalogs diverge.

**Why.**
- The repository ships an English README to a global audience. The UI must match.
- The original codebase started in pt-BR. Removing pt-BR would lose work and signal that "first-class non-English locale" support is unrealistic; keeping it documents the migration pattern other adopters can follow.
- The build-time parity check catches divergence in CI rather than at runtime, where users would see an English fallback.

**Rejected alternatives.**
- *English-only.* Closes the door on the i18n pattern this sample is partly meant to illustrate.
- *No build-time check.* Catalogs drift within weeks; the sample loses its claim that pt-BR is first-class.

### Why region defaults to `sa-east-1`

**Decision.** `samconfig.toml` ships with `region = "sa-east-1"`.

**Why.**
- The original deployment target was a São Paulo–based team and `sa-east-1` is closer for that workload.
- All services used by the sample (Bedrock Claude Haiku 4.5 / Sonnet 4.6, AgentCore, Cognito user pools with SAML federation, Step Functions Distributed Map, EventBridge Scheduler) are available in `sa-east-1` at the time of this writing.

**To deploy elsewhere.** Override `region` and verify each Bedrock model is available there. See [docs/deploy.md](deploy.md#region-and-model-availability).
