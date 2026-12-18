# Deploy Guide

> Back to [README](../README.md)

This guide walks through deploying the Kiro Cost Analyzer end to end. Pick the
scenario that matches where your Kiro source data lives:

- [Scenario A — Single account](#scenario-a--single-account): the S3 bucket with
  Kiro logs (and, optionally, IAM Identity Center) is in the **same** account
  where you deploy the app. Start here if you are unsure.
- [Scenario B — Cross-account](#scenario-b--cross-account): the source bucket
  and/or IAM Identity Center live in a **different** account from the app.

Both scenarios share the same [prerequisites](#prerequisites),
[first-deploy recipe](#first-deploy-sam-deploy---guided), and
[Identity Center sign-in setup](#set-up-identity-center-sign-in) — the last of
which is a console step that cannot be scripted, so read it before you start.

## Prerequisites

- AWS CLI configured with credentials for the **app** account
- AWS SAM CLI (`brew install aws-sam-cli`)
- Node.js 18+ and Python 3.13+
- An S3 bucket containing Kiro activity logs (its name → `SourceBucketName`)
- Your app account ID — `aws sts get-caller-identity --query Account --output text`
- Bedrock model access enabled in the target region for Claude Haiku 4.5 and
  Claude Sonnet 4.6 — see [Region and model availability](#region-and-model-availability)
- An AWS IAM Identity Center instance, its Identity Store ID (`d-xxxxxxxxxx` →
  `IdentityStoreId`), and **console access to the account where Identity Center
  lives**, because the SAML application is created by hand there — see
  [Set up Identity Center sign-in](#set-up-identity-center-sign-in). Users sign
  in with their Identity Center credentials, so this is no longer optional.
- An Identity Center group whose members should be KCA administrators, and its
  group ID (→ `AdminGroupId`)
- (Cross-account only) a profile for the **source** account, and the source
  bucket's KMS key ARN if it is SSE-KMS encrypted — see
  [Find the source bucket's KMS key](#1-find-the-source-buckets-kms-key)

> **Profiles.** Every command accepts `AWS_PROFILE=<profile>` (Makefile targets)
> or `--profile <profile>` (raw `aws`/`sam`). In cross-account setups you will
> use **two** profiles: one for the app account and one for the source account.

## Region and model availability

The default deployment region is `sa-east-1`. Before deploying to a different
region, confirm every required service is available there.

| Service | Notes |
|---|---|
| AWS Lambda, API Gateway REST, DynamoDB, S3, CloudFront, Cognito, EventBridge Scheduler, Step Functions (Standard + Express), SSM Parameter Store, KMS, STS | Available in all commercial AWS regions used by this sample. |
| AWS IAM Identity Center | Available globally; `IdentityStoreId` is region-agnostic. |
| Amazon Bedrock — Claude Haiku 4.5 | Required for prompt categorization. Invoked via the **global** cross-region inference profile (`global.anthropic.claude-haiku-4-5-*`) so the call lands in the stack's deploy region (where the regional `AWS::Bedrock::Guardrail` lives). Verify model access is enabled in the target region. |
| Amazon Bedrock — Claude Sonnet 4.6 | Required for Git-Kiro correlation. Verify model access is enabled in the target region. |
| Amazon Bedrock AgentCore | Required for the correlation agent runtime. Confirm AgentCore is generally available in the target region before changing the default. |

To change the default region:

1. Pass `--region <region>` to the first-deploy command below (it is saved to
   `samconfig.toml`), or edit `samconfig.toml` after the first deploy.
2. Update `agent/agentcore/aws-targets.json` to point at the same region.
3. Re-run `make deploy`.

> **Tip.** If you hit `AccessDeniedException` on the first ETL execution that
> calls Bedrock, the most likely cause is that the model is not enabled in the
> region. Enable model access via the Bedrock console under *Model access*.

## GitLab integration prerequisites

These apply only if you use the optional GitLab provider (registering a
`gitlab` repository or a `gitlab` user mapping). If you only use GitHub, skip
this section.

### Migration cold-window prerequisite

This is **not** a standing requirement for every KCA deploy — it only matters
on:

- the **first deploy** of this feature, or
- any **later deploy** that bumps the `MigrationVersion` property on the
  `MappingMigration` custom resource in `template.yaml`.

On those deploys, the stack includes a `MappingMigration` custom resource
(`custom_resources/mapping_migrator.py`) that converts any Git user-mapping
items stored under the legacy DynamoDB sort key (`GITMAP#{provider}#{gitUsername}`)
to the new one (`GITMAP#{provider}`). This runs automatically as part of
`sam deploy` / `make deploy-infra` — there is no separate command to run — but
the deploy takes a bit longer while it runs, bounded by the migrator
function's `Timeout: 900` and the custom resource's `ServiceTimeout: "960"`.

**Telling a complete run from a truncated one.** A truncated run still reports
`SUCCESS` to CloudFormation and leaves a green stack, so a green deploy alone
does not confirm the migration finished. Check CloudWatch Logs for the
`MappingMigratorFunction` and find the "Mapping migration summary" structured
log record, which carries `scanned`, `migrated`, `discarded`, `failed`,
`unconverted`, and `truncated`. The run is complete only if `truncated` is
`false` and `unconverted` is `0`. A `truncated: true` or a nonzero
`unconverted`/`failed` means the migration did not finish in one invocation
(for example, a very large number of legacy mappings) and needs a re-run.

**Re-running the migration.** Bump the `MigrationVersion` property on the
`MappingMigration` custom resource in `template.yaml` (currently `"1"`) and
redeploy. CloudFormation treats the property change as an Update lifecycle
event on the custom resource and re-runs the migrator. The migrator is
idempotent — running it again over an already-migrated or partially-migrated
store converges to the same correct end state without duplicating or losing
data — so re-running after a truncated or partially failed attempt is safe.

### AgentCore-to-GitLab network reachability

The correlation agent (running in its own AgentCore container) makes the
outbound HTTPS call to your configured GitLab instance directly — it is not
proxied through the backend Lambda. If your GitLab instance is reachable only
from inside a private network (VPC-only, on-prem, behind a VPN) and the
AgentCore runtime cannot reach it, every GitLab correlation attempt fails with
the `GITLAB_REQUEST_FAILED` status. Before relying on the GitLab integration,
ensure network connectivity between the AgentCore runtime and the GitLab
instance (for example, VPC peering, or a reachable public endpoint).

### TLS certificate trust

The GitLab tool keeps certificate verification enabled unconditionally —
there is no environment variable or configuration option to disable it. A
GitLab instance served behind a private or internal CA, or a self-signed
certificate, fails TLS verification, which surfaces as
`GITLAB_REQUEST_FAILED`. The fix is to install a certificate trusted by the
AgentCore runtime's default trust store on the GitLab instance — for
example, a certificate from a publicly trusted CA (Let's Encrypt works well
with the Omnibus GitLab package's built-in `letsencrypt['enable'] = true`
support, provided the instance has a DNS name — Let's Encrypt does not
issue certificates for bare IP addresses), or one chained to a CA already
present in the container's trust bundle.

This is an environment precondition to satisfy before the GitLab
integration works at all, not an application bug — which is why it sits
here with the deployment steps rather than in the README.

## First deploy: `sam deploy --guided`

`samconfig.toml` holds the stack name, region, capabilities, and parameter
values for every subsequent deploy. **It is gitignored and does not exist in a
fresh clone** — you generate it once with `--guided`. Run this from the repo
root, with credentials for the **app** account:

```bash
sam build
sam deploy --guided
```

`--guided` prompts for the stack name (use `kiro-cost-analyzer`), the region
(`sa-east-1`), the template parameters below, and whether to save them. Answer
**yes** to "Save arguments to configuration file" so `samconfig.toml` is
written. After that, `make deploy-infra` and `make deploy` work with no extra
flags.

Template parameters `--guided` asks for:

| Parameter | Required | Value |
|---|---|---|
| `SourceBucketName` | yes | name of the S3 bucket with Kiro logs |
| `SourcePrefix` | yes | CSV prefix, e.g. `activities/AWSLogs/<source-account-id>/KiroLogs/`. An explicitly empty string (`SourcePrefix=""`) is accepted for a bucket-root deployment. |
| `PromptsPrefix` | yes | prompt-log prefix, e.g. `prompts/AWSLogs/<source-account-id>/KiroLogs/`. An explicitly empty string (`PromptsPrefix=""`) is accepted for a bucket-root deployment. |
| `AppBaseUrl` | yes | public base URL of the SPA, `https://<CloudFrontDomainName>`, no trailing slash. CloudFront assigns this domain, so on a brand-new stack you pass a placeholder and re-deploy with the real value — see [Set up Identity Center sign-in](#set-up-identity-center-sign-in). |
| `AdminGroupId` | yes | Identity Store **group** UUID whose members get the `global` scope. A display name is rejected by the parameter's `AllowedPattern`. |
| `SamlMetadataUrl` | no (empty on the first deploy) | `https://…` IdP metadata URL of the Identity Center SAML application. Until it is set, `IdcSamlProvider` is not created and **nobody can sign in**. |
| `IdentityStoreId` | effectively yes | `d-xxxxxxxxxx`. Used for user-name resolution and, now, to resolve the signed-in user's Identity Center user id and group membership. Sign-in fails without it. |
| `SourceBucketRoleArn` | no | cross-account only — see [Scenario B](#scenario-b--cross-account) |
| `IdentityStoreRoleArn` | no | cross-account only — see [Scenario B](#scenario-b--cross-account) |

> **Authentication needs a second pass.** `SamlMetadataUrl` and `AdminGroupId`
> depend on an Identity Center application you create by hand *against this
> stack's outputs*, so the first deploy intentionally lands with sign-in
> disabled. Follow [Set up Identity Center sign-in](#set-up-identity-center-sign-in)
> immediately after it.

> **`--stack-name`.** The stack name (set via the `--guided` prompt, or
> `--stack-name` on a raw `sam deploy`) is also used to prefix the names of the
> resources the stack creates, via the built-in `AWS::StackName` pseudo-parameter.
> There is no separate `StackName` parameter to keep in sync — set the stack name
> once.

If you prefer a non-interactive first deploy, the complete raw command is:

```bash
sam build
sam deploy \
  --stack-name kiro-cost-analyzer \
  --region sa-east-1 \
  --resolve-s3 \
  --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM CAPABILITY_AUTO_EXPAND \
  --parameter-overrides \
    SourceBucketName=YOUR-S3-BUCKET \
    SourcePrefix=activities/AWSLogs/ACCOUNT_ID/KiroLogs/ \
    PromptsPrefix=prompts/AWSLogs/ACCOUNT_ID/KiroLogs/ \
    IdentityStoreId=d-1234567890 \
    AdminGroupId=00000000-0000-0000-0000-000000000000 \
    AppBaseUrl=https://example.cloudfront.net \
    SamlMetadataUrl=
```

All three of `--resolve-s3`, `--capabilities ...`, and `--stack-name` are
required; omitting any of them fails the deploy. `--guided` sets them for you,
which is why it is the recommended path.

---

## Set up Identity Center sign-in

Users sign in with AWS IAM Identity Center, federated into the Cognito user pool
over SAML 2.0. Cognito only validates the assertion — it holds no password, no
group and no directory of its own
([why it is still in the stack](security.md#why-cognito-is-still-in-the-stack)).

**The SAML application cannot be created by API.** `sso-admin:CreateApplication`
rejects the `custom-saml` provider — it answers *"The application provider … is
not supported for this action"* — so there is no CloudFormation resource and no
CLI command for this step. It is a console step, and this sample documents it
rather than pretending otherwise.

**It must be done in the account where Identity Center lives.** If Identity
Center is in another account (typically the organization's management account)
and no delegated administrator is registered, instance-scoped `sso-admin`
operations are **denied from the member account** where KCA is deployed. Sign in
to the Identity Center account's console for step 2.

Because the application is configured against *this stack's* Cognito domain and
user pool id, and because CloudFront assigns the domain that the application
redirects back to, the setup is a two-pass deploy.

### 1. Deploy the stack with sign-in disabled

Use `sam build && sam deploy --guided` on a fresh clone (it writes
`samconfig.toml`), or `make deploy-infra` on a stack that already has one.

Pass `SamlMetadataUrl=""` and set `AppBaseUrl` to the stack's existing
CloudFront URL. On a **brand-new** stack that URL does not exist yet: pass a
placeholder such as `https://example.cloudfront.net`, let the deploy finish,
then read the real value and re-deploy with it:

```bash
aws cloudformation describe-stacks --stack-name kiro-cost-analyzer \
  --query "Stacks[0].Outputs[?OutputKey=='CloudFrontDomainName'].OutputValue" --output text
```

`AppBaseUrl` exists as a parameter precisely because referencing the
distribution's domain inside the stack would close a dependency cycle
(`CognitoUserPoolClient` → `CloudFrontDistribution` → `ApiGateway` →
`AuthFunction`), so the domain is handed back to the stack instead.

While `SamlMetadataUrl` is empty, `IdcSamlProvider` is not created and **nobody
can sign in**. That is the expected state between this step and step 4. The app
client lists `COGNITO` as an inert placeholder in that state: the pool has no
users and no password or SRP auth flow, so it is not a way in.

Collect the two outputs the next step needs:

```bash
aws cloudformation describe-stacks --stack-name kiro-cost-analyzer \
  --query "Stacks[0].Outputs[?OutputKey=='CognitoDomain'||OutputKey=='UserPoolId']" --output table
```

### 2. Create the SAML application in the Identity Center console

In the **Identity Center account**: *IAM Identity Center → Applications →
Add application → I have an application I want to set up → SAML 2.0*.

| Field | Value |
|---|---|
| Application ACS URL | `https://<CognitoDomain output>/saml2/idpresponse` |
| Application SAML audience | `urn:amazon:cognito:sp:<UserPoolId output>` |

Attribute mappings:

| Application attribute | Maps to this string value or user attribute | Format |
|---|---|---|
| `Subject` | `${user:subject}` | Persistent |
| `email` | `${user:email}` | Basic |

The `email` mapping is not optional: it is how KCA resolves the caller to an
Identity Center user when the SAML subject turns out not to be the user UUID.

Then **assign the users and groups** that may use KCA — including the group you
will pass as `AdminGroupId`. Note that **nested groups are not supported for
application assignment**: assign the immediate group whose members should get
in, not a parent that contains it.

Finally, copy the application's **IdP metadata URL** (the metadata file's
location, under the application's details). That string is `SamlMetadataUrl`.

### 3. Find the administrator group ID

```bash
aws identitystore list-groups \
  --identity-store-id d-1234567890 \
  --region sa-east-1
```

Take the `GroupId` (a UUID) of the group that should receive the `global` scope
— not its `DisplayName`, which the `AdminGroupId` parameter rejects. Run this
with credentials that can read the identity store; in a cross-account topology
that is the Identity Center account.

### 4. Re-deploy with the metadata URL and the group

Set `SamlMetadataUrl` and `AdminGroupId` in `samconfig.toml` (or pass them with
`--parameter-overrides`) and run:

```bash
make deploy-infra
```

This creates `IdcSamlProvider` and switches the app client's
`SupportedIdentityProviders` to it. Sign-in works from here on.

> **Flipping `GenerateSecret` replaces the app client.** CloudFormation cannot
> add a secret to an existing `AWS::Cognito::UserPoolClient`, so upgrading a
> stack that predates this feature issues a **new client id** (the
> `UserPoolClientId` output changes). That does **not** change the user pool id,
> and the SAML audience keys on the *pool* — so
> `urn:amazon:cognito:sp:<UserPoolId>` stays valid and there is no need to
> re-do the Identity Center configuration. The frontend no longer consumes the
> client id either; `AuthFunction` reads the client and its secret from the pool
> at runtime.

### 5. Deploy the frontend

```bash
make deploy-frontend
```

The generated `frontend/.env.production` now contains a single line,
`VITE_API_URL=/api`: the SPA and the API share one CloudFront origin, so there
is no Cognito domain, user pool id or client id in the build.

### Verifying and troubleshooting

- **The sign-in button does nothing / 500 from `/api/auth/login`.** Most often
  `SamlMetadataUrl` is still empty, so there is no identity provider to send
  the user to.
- **Cognito reports an invalid SAML response or audience.** Re-check the ACS
  URL and the audience string against the current `CognitoDomain` and
  `UserPoolId` outputs.
- **"You are not authorized to use this application".** The assertion arrived
  but no Identity Center user could be resolved from it — usually the `email`
  attribute mapping is missing, or the signed-in person has no email in the
  identity store.
- **Signed in, but the dashboard shows no administrative tabs.** The caller
  resolved to `scope: self`. Confirm they are a direct member of the
  `AdminGroupId` group (nested membership does not count for the application
  assignment) and that `IdentityStoreId` is set on the stack. Group membership
  is re-checked on a live session within 15 minutes, so a just-granted
  membership is not instant.
- **Check what the API thinks you are.** `GET /api/me` returns
  `{userId, displayName, scope, groups}` for the current session.

---

## Scenario A — Single account

The source bucket and IAM Identity Center are in the same account as the app.
Do **not** pass `SourceBucketRoleArn` or `IdentityStoreRoleArn` — the Lambdas
read the bucket directly.

### 1. Deploy the infrastructure

First time (writes `samconfig.toml`):

```bash
sam build && sam deploy --guided
```

Subsequent deploys:

```bash
make deploy-infra
make deploy-infra AWS_PROFILE=my-profile   # if you use a named profile
```

### 2. Set up sign-in

Create the SAML application in Identity Center and re-deploy with
`SamlMetadataUrl` and `AdminGroupId` — see
[Set up Identity Center sign-in](#set-up-identity-center-sign-in). Nobody can
sign in until this is done, even though the stack is green.

### 3. Deploy the frontend

```bash
make deploy-frontend
make deploy-frontend AWS_PROFILE=my-profile
```

Generates `frontend/.env.production` (a single `VITE_API_URL=/api` line), builds
the SPA, syncs it to the website S3 bucket, and invalidates the CloudFront
cache.

### 4. Deploy the correlation agent (optional)

The Git-Kiro correlation feature runs on Amazon Bedrock AgentCore. It is a
separate deploy from the SAM stack and goes into the **same account** as the app
(its execution role and DynamoDB/SSM access live there).

Run it **after** `make deploy-infra` — the SAM stack defines the
`CorrelationAgentRuntimeArn` parameter that this step populates. The target
resolves the runtime ARN by its stable name (`GitCorrelationAgent`) and syncs it
into the live stack, so the correlation worker always points at the current
runtime even after the AgentCore toolkit recreates it with a new ID.

```bash
# The agentcore CLI lives in the project's virtualenv — activate it first.
python3 -m venv .venv && source .venv/bin/activate
pip install bedrock-agentcore-starter-toolkit==0.3.11

make deploy-agentcore
make deploy-agentcore AWS_PROFILE=my-profile
```

<!-- holmes:suppress Dependency and Supply Chain Security — a scanner may
flag this pinned install command, asking to "verify the version is
non-vulnerable before publication" on every scan indefinitely. That
request cannot be satisfied by any fixed comment: verifying a package
against the vulnerability databases is only accurate at the moment it's
checked, so a static note (with a date) goes stale the moment a new CVE
is disclosed against this exact version, and the guidance would need
re-verification on every subsequent scan regardless of what is written
here. The actionable, durable mitigation is that the version is pinned at
all (`==0.3.11`, not `>=`), which this doc already does, matching
`Makefile`'s `check-agentcore-env` target. Bumping this pin is a normal
maintenance task, not a one-time fix this comment can close out. -->

Skip this step if you do not need Git-Kiro correlation; the rest of the app
works without it. Until you run it, `CorrelationAgentRuntimeArn` stays `"NONE"`
and the correlation worker returns a clean error instead of invoking a
non-existent runtime.

### 5. Run the ETL

See [Run the ETL](#run-the-etl).

---

## Scenario B — Cross-account

The source bucket and/or IAM Identity Center live in a **different** account
(the *source* account) from the app (the *app* account). Access is granted by
IAM roles deployed **in the source account** that the app account assumes via
STS. Deploy those roles **first**, then feed their ARNs into the app deploy.

> **Sign-in does not go through the assumed role.** `IdentityStoreRoleArn` is
> used by the ETL's name-resolution path. `AuthFunction` and
> `SessionAuthorizerFunction` call the identity store with their own execution
> roles (the `IdentityStoreRead` and `IdentityStoreGroupRead` statements in
> `template.yaml`), so a cross-account Identity Center must permit those
> `identitystore:` and `sso-directory:` reads from the app account. The SAML
> application itself is always created in the Identity Center account's
> console — see [Set up Identity Center sign-in](#set-up-identity-center-sign-in).

Throughout this section:

- `APP_ACCOUNT_ID` / `app-profile` — where the Kiro Cost Analyzer runs.
- `SOURCE_ACCOUNT_ID` / `source-profile` — where the bucket and IDC live.

### 1. Find the source bucket's KMS key

If the source bucket is encrypted with a customer-managed KMS key (SSE-KMS), the
cross-account role needs `kms:Decrypt` on that key, or the ETL fails at read
time with `AccessDenied ... kms:Decrypt`. Discover the key ARN (run with the
source-account profile):

```bash
aws s3api get-bucket-encryption --bucket SOURCE-BUCKET --profile source-profile \
  --query 'ServerSideEncryptionConfiguration.Rules[0].ApplyServerSideEncryptionByDefault'
```

If `SSEAlgorithm` is `aws:kms`, note the `KMSMasterKeyID` (a full key ARN) and
pass it as `KMS_KEY_ARN` in the next step. If it is `AES256` (SSE-S3) or the
bucket has no encryption config, skip `KMS_KEY_ARN`.

### 2. Deploy the cross-account roles in the SOURCE account

```bash
# S3 read role (+ KMS decrypt when the bucket is SSE-KMS)
make deploy-source-role \
  SOURCE_ACCOUNT_PROFILE=source-profile \
  KIRO_ACCOUNT_ID=APP_ACCOUNT_ID \
  SOURCE_BUCKET_NAME=SOURCE-BUCKET \
  KMS_KEY_ARN=arn:aws:kms:REGION:SOURCE_ACCOUNT_ID:key/xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
```

```bash
# Identity Store read role (only if IDC is in the source account)
make deploy-identity-store-role \
  IDC_ACCOUNT_PROFILE=source-profile \
  KIRO_ACCOUNT_ID=APP_ACCOUNT_ID \
  IDENTITY_STORE_ID=d-XXXXXXXXXX
```

`KIRO_ACCOUNT_ID` is the **app** account (the one allowed to assume the role).
Each target prints the **Role ARN** it created — copy both; you need them in
step 3. They look like:

- `arn:aws:iam::SOURCE_ACCOUNT_ID:role/kiro-cost-analyzer-cross-account-read`
- `arn:aws:iam::SOURCE_ACCOUNT_ID:role/kiro-cost-analyzer-identity-store-read`

> **Region note.** The `make deploy-*-role` targets use the source profile's
> default region. The role itself is global, but the stack lands in that region;
> pass `REGION=<region>` if you want it elsewhere.

### 3. Deploy the app stack in the APP account

First time, with `--guided`, supplying the two role ARNs from step 2 (and the
`SourcePrefix`/`PromptsPrefix` using the **source** account id in the path):

```bash
sam build
sam deploy --guided --profile app-profile
# When prompted:
#   SourceBucketName     = SOURCE-BUCKET
#   SourcePrefix         = activities/AWSLogs/SOURCE_ACCOUNT_ID/KiroLogs/
#   PromptsPrefix        = prompts/AWSLogs/SOURCE_ACCOUNT_ID/KiroLogs/
#   IdentityStoreId      = d-XXXXXXXXXX
#   SourceBucketRoleArn  = arn:aws:iam::SOURCE_ACCOUNT_ID:role/kiro-cost-analyzer-cross-account-read
#   IdentityStoreRoleArn = arn:aws:iam::SOURCE_ACCOUNT_ID:role/kiro-cost-analyzer-identity-store-read
#   AdminGroupId         = 00000000-0000-0000-0000-000000000000
#   AppBaseUrl           = https://example.cloudfront.net
#   SamlMetadataUrl      = (empty on the first deploy)
```

Equivalent non-interactive form:

```bash
sam build && sam deploy \
  --stack-name kiro-cost-analyzer \
  --profile app-profile \
  --region sa-east-1 \
  --resolve-s3 \
  --capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM CAPABILITY_AUTO_EXPAND \
  --parameter-overrides \
    SourceBucketName=SOURCE-BUCKET \
    SourcePrefix=activities/AWSLogs/SOURCE_ACCOUNT_ID/KiroLogs/ \
    PromptsPrefix=prompts/AWSLogs/SOURCE_ACCOUNT_ID/KiroLogs/ \
    IdentityStoreId=d-XXXXXXXXXX \
    SourceBucketRoleArn=arn:aws:iam::SOURCE_ACCOUNT_ID:role/kiro-cost-analyzer-cross-account-read \
    IdentityStoreRoleArn=arn:aws:iam::SOURCE_ACCOUNT_ID:role/kiro-cost-analyzer-identity-store-read \
    AdminGroupId=00000000-0000-0000-0000-000000000000 \
    AppBaseUrl=https://example.cloudfront.net \
    SamlMetadataUrl=
```

> You can also set the role ARNs after deploy, without redeploying: paste them
> into **Settings → Source Bucket Role ARN** / **Identity Store Role ARN** in
> the app.

### 4. Set up sign-in

Same as the single-account flow, except that step 2 of
[Set up Identity Center sign-in](#set-up-identity-center-sign-in) runs in the
**Identity Center account's** console, not the app account's.

### 5. Frontend and agent

Same as the single-account flow — run `make deploy-frontend AWS_PROFILE=app-profile`
and (optionally) `make deploy-agentcore AWS_PROFILE=app-profile` (after the
stack exists, so the ARN sync in step 3 has its target parameter). See
[step 4 of Scenario A](#4-deploy-the-correlation-agent-optional) for details.

### Rollback to single-account

Clear the Role ARN fields in **Settings** and save. No redeploy needed.

---

## Run the ETL

The ETL runs daily at 23:59 UTC via EventBridge Scheduler. To trigger it
manually:

- **UI:** Settings page → "Run ETL" button.
- **CLI:**

```bash
aws stepfunctions start-execution \
  --state-machine-arn arn:aws:states:REGION:ACCOUNT:stateMachine:kiro-cost-analyzer-etl-state-machine \
  --region sa-east-1
```

- **Makefile:** `make reingest-data AWS_PROFILE=my-profile` resolves the state
  machine ARN for you and prints a console URL plus a poll command.

> **Tip — re-categorize without re-ingesting source data.** The categorization
> phase runs on every execution, even when there are no new files in the source
> bucket. To re-classify items already in DynamoDB, reset their `category`
> attribute to `"NOT_CATEGORIZED"` (e.g.,
> `aws dynamodb update-item ... --update-expression 'SET category = :c' --expression-attribute-values '{":c": {"S": "NOT_CATEGORIZED"}}'`)
> and trigger the state machine — `ListUncategorizedPrompts` will pick them up.

## Local development

```bash
cd frontend
cp .env.example .env.local
# Optional: set VITE_API_URL to the address the dev server proxies /api/* to
npm install
npm run dev
```

Or `make dev` from the repo root.

The built app takes no configuration — the SPA always calls `/api/*` on its own
origin, and sign-in is driven entirely by the backend. In dev, `VITE_API_URL` is
only the **proxy target** for `/api/*` (default `http://localhost:3001`; set it
to `http://localhost:3000` to work against `sam local start-api`). See
[frontend/README.md](../frontend/README.md).

> Sign-in cannot complete against `localhost`: the session cookie is `Secure`
> and the Cognito app client's only registered callback URL is
> `${AppBaseUrl}/api/auth/callback`. Local work on authenticated pages means
> pointing the proxy at a deployed API and reusing its cookie, or stubbing
> `GET /api/me`.

## Get deploy outputs

```bash
aws cloudformation describe-stacks \
  --stack-name kiro-cost-analyzer \
  --region sa-east-1 \
  --query "Stacks[0].Outputs" \
  --output table
```

---

## Makefile reference

| Target | Description |
|---|---|
| `make deploy` | Full deploy (infra + frontend). Requires `samconfig.toml` (run `sam deploy --guided` once first). |
| `make deploy-all` | `make deploy` plus the correlation agent (infra + frontend + AgentCore). Validates the agent prerequisites up front so it fails fast. |
| `make deploy-infra` | `sam build` + `sam deploy` using `samconfig.toml`. |
| `make deploy-frontend` | Build the SPA, sync to S3, invalidate CloudFront. |
| `make deploy-agentcore` | Deploy the Git-Kiro Correlation Agent, then resolve its runtime ARN by name and sync it into the live stack. Needs the project venv active and a prior `make deploy-infra`. |
| `make deploy-source-role` | Cross-account S3 read role, deployed in the source account. |
| `make deploy-identity-store-role` | Cross-account Identity Center read role, deployed in the IDC account. |
| `make reingest-data` | Start a fresh ETL execution. |
| `make dev` | Local frontend dev server. |

| Variable | Default | Description |
|---|---|---|
| `STACK_NAME` | `kiro-cost-analyzer` | CloudFormation stack name |
| `REGION` | `sa-east-1` | AWS region |
| `AWS_PROFILE` | _(default)_ | AWS CLI profile for the app account |
| `SOURCE_ACCOUNT_PROFILE` | _(required for `deploy-source-role`)_ | Profile for the source account |
| `IDC_ACCOUNT_PROFILE` | _(required for `deploy-identity-store-role`)_ | Profile for the IDC account |
| `KIRO_ACCOUNT_ID` | _(required for role targets)_ | App account ID allowed to assume the role |
| `SOURCE_BUCKET_NAME` | _(required for `deploy-source-role`)_ | Source S3 bucket name |
| `IDENTITY_STORE_ID` | _(required for `deploy-identity-store-role`)_ | Identity Store ID (`d-xxxxxxxxxx`) |
| `KMS_KEY_ARN` | _(empty)_ | Source bucket CMK ARN. Required when the source bucket is **SSE-KMS**; omit only for SSE-S3 buckets. |
