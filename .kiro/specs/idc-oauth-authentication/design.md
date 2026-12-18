# Design Document — IAM Identity Center OAuth Authentication

> ## STATUS: NOT IMPLEMENTABLE — superseded by the fallback
>
> **Task 1 ran on 2026-12-17 and failed its exit criteria.** The design below cannot be built, because IAM Identity Center refuses the `authorization_code` grant on a customer managed application. Measured against organization instance `ssoins-70859432807b0001` (`sa-east-1`), with a real application created from the `applicationProvider/custom` provider:
>
> ```
> $ aws sso-admin put-application-grant --grant-type authorization_code \
>     --grant '{"AuthorizationCode":{"RedirectUris":["http://localhost:8080/callback"]}}' ...
> ValidationException: Grant type: authorization_code not supported
>
> $ ... --grant-type urn:ietf:params:oauth:grant-type:token-exchange ...
> ValidationException: Grant type token-exchange not supported
>
> $ ... --grant-type refresh_token --grant '{"RefreshToken":{}}' ...
> (accepted)
>
> $ ... --grant-type urn:ietf:params:oauth:grant-type:jwt-bearer ...
> (accepted as a grant type; rejected only on the fake trustedTokenIssuerArn's format)
> ```
>
> So the `custom` provider supports **`jwt-bearer` and `refresh_token` only**. The browser leg is not merely undocumented, as this document previously assumed — it is **validated against and refused**.
>
> The contrast that settles it: the AWS-managed Kiro application on the `codewhisperer` provider, in the same instance, *does* carry an `authorization_code` grant with real redirect URIs (`https://app.kiro.dev/signin/oauth`). The grant type works; it is gated to AWS-managed application providers. The user-guide sentence this document flagged as "unqualified" — "OAuth 2.0 grant flows are only available through AWS managed applications that support the flows" — turns out to be enforced by the API, not loose prose.
>
> **Consequence.** `jwt-bearer` is the only usable grant, and by construction it requires an external OAuth 2.0 authorization server registered as a trusted token issuer. There is no configuration in which IDC is itself the login identity provider for a customer-managed web application. The work moves to the fallback named in "Rejected Alternatives": **IDC as a SAML 2.0 identity provider federating into the Cognito user pool**, respecified in `.kiro/specs/idc-federated-authentication/`.
>
> The spike application was deleted after the test; the instance is back to its previous 7 applications.
>
> This document is retained, rather than deleted, because the negative result is the valuable part: it records what was measured and why the obvious design does not work, so nobody re-derives it. Everything below the status block describes the design as it stood when the spike ran.

## Overview

KCA stops authenticating against Amazon Cognito and starts authenticating against the IAM Identity Center instance it already reads user names from. The browser never speaks to IDC's token endpoint and never holds an IDC token: a backend-for-frontend (BFF) Lambda runs the OAuth 2.0 authorization code exchange with the Lambda's own IAM identity, and hands the browser an opaque, revocable session cookie. API Gateway stops using a Cognito authorizer and starts using a Lambda authorizer over that cookie.

The identity the flow yields — the `sub` claim of the IDC ID token — *is* the `USER#{userId}` partition key of `AnalyticsTable` and the `userId` key of `UserNamesTable`. The `custom:kiro_user_id` bridge, the three helpers that translated across it, and the administrative linking surface that maintained it all disappear.

### Why the browser cannot talk to IDC directly

This constraint shapes everything below, so it is stated first.

IDC exposes two token endpoints:

| API | Auth | `authorization_code` | Returns `idToken`? |
|---|---|---|---|
| `sso-oidc:CreateToken` | public client (`clientId`/`clientSecret` from `RegisterClient`) | yes | **no** — the API reference states "The `idToken` is not implemented or supported" |
| `sso-oauth:CreateTokenWithIAM` | SigV4 (any IAM principal) | yes | **yes** — plus `awsAdditionalDetails.identityContext` |

The public-client path is additionally restricted: "OAuth 2.0 grant flows are only available through AWS managed applications that support the flows", and the registrable scopes are a fixed AWS-defined list (`sso:account:access`, `codewhisperer:*`, …) with no slot for a third-party application.

So the code-for-token exchange must happen somewhere that can sign a SigV4 request — a Lambda. That is the BFF, and it is the right shape for a single-page application regardless: no client secret in the browser, no IDC refresh token in `localStorage`.

### Key design decisions

- **BFF over public client.** Forced by the table above, and independently correct for a SPA.
- **Opaque session cookie over a self-issued JWT.** Requirement 2.7 asks for sign-out that actually invalidates. A self-issued JWT cannot be revoked without a server-side denylist, at which point the denylist is the authority and the JWT is redundant complexity. An opaque 256-bit identifier whose authority is a DynamoDB item is simpler and strictly stronger. The per-request `GetItem` is the same order of cost as the `GetItem` the request already makes.
- **API Gateway behind CloudFront.** Making `/api/*` a CloudFront behaviour over the API Gateway origin turns the session cookie first-party, which is what allows `SameSite=Lax` instead of `SameSite=None`, and removes the CORS configuration from the stack entirely. It also removes the `ALLOWED_ORIGIN` environment variable and the `execute-api` hostname from the frontend build.
- **Group membership resolved at session establishment, not per request.** The ID token carries no group claim. Resolving it per request would put a paginated directory call on the hot path. It is resolved when the session is created and re-resolved when the session's copy goes stale, which also bounds how long a revoked administrator keeps their privilege.
- **The ID token is trusted because of its transport, not a signature check.** IDC publishes no JWKS: `iss` is `https://identitycenter.amazonaws.com/ssoins-<id>`, and `/.well-known/openid-configuration`, `/.well-known/jwks.json` and `/keys` on `oidc.<region>.amazonaws.com` all return `AccessDeniedException`. The token arrives in the body of a SigV4-signed, TLS-protected `CreateTokenWithIAM` response to a call the Lambda itself made. That response *is* the authentication of the token. Auth_Lambda therefore decodes the payload without verifying the signature, and MUST NOT accept an ID token from any other source.
- **No `sts:AssumeRole` with the identity context.** `sts:identity_context` exists to let AWS services authorize the end user against AWS resources. KCA authorizes against its own DynamoDB data with its own role; it has no use for an identity-enhanced session. The claim is read for the audit trail and otherwise ignored.

### Status of the AWS documentation — read before implementing

The API surface for this flow is complete and self-consistent, and parts of it are documented, but the **browser leg on an application created with `applicationProvider/custom` is not documented by AWS**. Specifically:

| Fact | Status |
|---|---|
| `arn:aws:sso::aws:applicationProvider/custom` is a valid OAuth application provider | **Verified live** via `sso-admin list-application-providers` / `describe-application-provider`; also used in the S3 Access Grants user guide and the AWS Storage Blog walkthrough |
| `https://oidc.<region>.amazonaws.com/authorize` is the authorization endpoint | **Documented** (AWS CLI User Guide, Amazon Q index for ISVs). Confirmed live: an unauthenticated `GET` returns OAuth-shaped `{"error":"invalid_request"}` |
| `response_type`, `client_id` (the application ARN), `redirect_uri`, `state` | **Documented** — Amazon Q index for ISVs, *Auth code* tab |
| `code_challenge` / `code_challenge_method` at `/authorize` | **Not documented.** Inferred only from `CreateTokenWithIAM` accepting `codeVerifier` |
| A `scope` or `scopes` parameter at `/authorize` | **Not documented.** Scopes are attached to the application with `PutApplicationAccessScope`, not requested at authorize time |
| `CreateTokenWithIAM` ID token claims | **One** decoded example, in the S3 user guide. No normative claim list |
| Behaviour for a user not assigned to the application | **Not documented** |
| JWKS / discovery document | **Not available** |

Every documented example of the `/authorize` → `CreateTokenWithIAM` chain rides on an IDC application that an AWS service created for the customer (Amazon Q Business's data accessor), not one the customer created. Meanwhile the only documented *setup* path for a customer managed OAuth 2.0 application is the console wizard, which requires a trusted token issuer and offers no way to set redirect URIs.

**Consequence for this spec:** Task 1 is a validation spike against a real IDC instance, and no implementation task starts until it reports. The spike's findings are written back into this document before the rest of the work begins. Task 1 also defines the decision point at which this design is abandoned for the documented fallback (IDC as a SAML 2.0 identity provider federating into a Cognito user pool, with a pre-token-generation Lambda injecting IDC group membership) — see "Rejected alternatives".

### Already validated in the reference deployment

The reference deployment is KCA stack `kiro-cost-analyzer` in account `433939225102` / `sa-east-1`, against organization instance `ssoins-70859432807b0001` (identity store `d-94671e1709`) owned by `673826570926`, primary Region `sa-east-1`. The following were measured there and need not be re-established by Task 1:

| Question | Answer |
|---|---|
| Does `applicationProvider/custom` exist and speak OAuth? | Yes — `FederationProtocol: OAUTH`, "SSO Custom Application Provider", no `ResourceServerConfig` scopes of its own |
| Does `oidc.<region>.amazonaws.com/authorize` exist? | Yes — an unauthenticated `GET` returns OAuth-shaped `{"error":"invalid_request"}`, while a bogus path returns `AccessDeniedException` |
| Can the KCA account administer the IDC instance? | **No** — see "Where the IDC application is created" |
| Can the KCA account read the identity store without a role? | **Yes** — `ListUsers`, `ListGroups`, `ListGroupMemberships` all succeed |
| Is a JWKS or discovery document available? | **No** — `/.well-known/openid-configuration`, `/.well-known/jwks.json` and `/keys` all return `AccessDeniedException` |
| Is the IDC instance in the same Region as KCA? | Yes in this deployment, both `sa-east-1`. Not guaranteed in general, hence `IdcRegion` |

Two facts about the reference data shape the test plan:

- The identity store holds **2 users and 4 groups** (`admin`, `devs`, `quickadmins`, `quickusers`), and `devs` has **no members**. Exercising group scoping requires populating a group first.
- `UserNamesTable` holds **10 user ids, of which 1 still exists in the identity store**. Eight are IDC-shaped UUIDs of removed users and one is a non-IDC `crew-…` id. So after this change only one of those ten can sign in, which is correct — their data stays visible to a `global`-scope caller — but it means Requirement 3.3 is verifiable with exactly one account, and the acceptance test must not assume a user with data can always authenticate.

## Architecture

### Component changes

| Component | Before | After |
|---|---|---|
| Identity provider | `CognitoUserPool` + `CognitoUserPoolClient` + `CognitoUserPoolDomain` + `AdminGroup` + `AdminUserCreation` custom resource | `IdcApplication` (`AWS::SSO::Application`) + `IdcApplicationConfig` custom resource |
| Token exchange | browser → Cognito (SRP, `amazon-cognito-identity-js`) | browser → `AuthFunction` → `sso-oauth:CreateTokenWithIAM` |
| API authorizer | `CognitoAuthorizer` (`UserPoolArn`) | `SessionAuthorizer` (`AWS::Serverless::Function`, REQUEST type) |
| Session credential | Cognito ID token in `localStorage.kiro_id_token` | opaque session id in an `HttpOnly` cookie |
| Browser → API path | `https://<api-id>.execute-api.<region>.amazonaws.com/prod` with CORS | `https://<cloudfront-domain>/api/*`, same origin |
| Caller's data identity | `custom:kiro_user_id`, set by an administrator | ID token `sub`, i.e. the identity store user id |
| Administrator test | `"Admins" in cognito:groups` | membership of the configured IDC group |

### Sign-in sequence

```mermaid
sequenceDiagram
    participant B as Browser (SPA)
    participant CF as CloudFront
    participant A as AuthFunction
    participant D as AnalyticsTable
    participant I as IAM Identity Center

    B->>CF: GET /api/auth/login
    CF->>A: (origin: API Gateway)
    A->>A: generate state, code_verifier, code_challenge
    A->>D: PutItem OAUTHSTATE#{state} (TTL 10 min)
    A-->>B: 200 {authorizeUrl}
    B->>I: GET /authorize?response_type=code&client_id={appArn}&redirect_uri&state&code_challenge
    I->>B: user authenticates and consents
    I-->>B: 302 /api/auth/callback?code&state
    B->>CF: GET /api/auth/callback?code&state
    CF->>A: (origin: API Gateway)
    A->>D: DeleteItem OAUTHSTATE#{state} (ConditionExpression attribute_exists)
    A->>I: CreateTokenWithIAM(authorization_code, code, codeVerifier, redirectUri)
    I-->>A: {accessToken, idToken, refreshToken, awsAdditionalDetails}
    A->>A: decode idToken -> sub, aws:identity_store_id
    A->>I: ListGroupMembershipsForMember(MemberId.UserId=sub)
    I-->>A: GroupMemberships[].GroupId
    A->>D: PutItem SESSION#{sessionId} (userId, groupIds, scope, TTL)
    A-->>B: 302 / + Set-Cookie: kca_session=...; HttpOnly; Secure; SameSite=Lax
```

The `DeleteItem` with `ConditionExpression: attribute_exists(PK)` before the token exchange is what makes `state` single-use: a replayed callback fails the condition and is rejected before any IDC call.

### Authorized request sequence

```mermaid
sequenceDiagram
    participant B as Browser (SPA)
    participant CF as CloudFront
    participant GW as API Gateway
    participant SA as SessionAuthorizer
    participant D as AnalyticsTable
    participant BE as BackendFunction

    B->>CF: GET /api/usage (Cookie: kca_session)
    CF->>GW: forward (no cache, cookie + query string forwarded)
    GW->>SA: REQUEST authorizer (identity source: Cookie header)
    SA->>D: GetItem SESSION#{sessionId}
    alt missing, expired, or revoked
        SA-->>GW: Deny
        GW-->>B: 401
    else valid but group copy is stale
        SA->>SA: re-resolve group membership, recompute scope
        SA->>D: UpdateItem SESSION#{sessionId}
    end
    SA-->>GW: Allow + context {userId, scope, groupIds, displayName}
    GW->>BE: event.requestContext.authorizer.{userId, scope, ...}
    BE-->>B: 200
```

### Where the IDC application is created — measured, not assumed

**The application cannot be created from the KCA account.** Verified in the reference deployment (KCA in `433939225102`, organization instance `ssoins-70859432807b0001` owned by `673826570926`), using a principal with `AdministratorAccess`:

| Call, from the KCA member account | Result |
|---|---|
| `sso-admin:ListInstances`, `DescribeInstance` | allowed |
| `sso-admin:ListApplicationProviders` | allowed |
| `sso:ListApplications` on the instance | `AccessDeniedException` — "no resource-based policies allow access" |
| `sso:ListPermissionSets` on the instance | `AccessDeniedException`, same shape |
| `identitystore:ListUsers`, `ListGroups`, `ListGroupMemberships` | **allowed, with no assumed role** |

Instance discovery and the provider catalogue are readable from a member account; anything scoped to the *instance resource* is not, and an administrator policy does not change that, because the denial is on the resource side — the instance belongs to the IDC account. With no delegated administrator registered for `sso.amazonaws.com`, there is no path for the member account to administer the instance.

This contradicts the AWS Storage Blog's claim that `create-application` "can be made from the AWS account into which you deploy application". Treat the measurement as authoritative over the blog.

**Consequence:** the IDC application is **not** a resource of the main stack. It moves to `idc-application.yaml`, a helper template deployed in the IDC account, joining `identity-store-role.yaml` and `source-account-role.yaml` — the pattern this repository already uses for exactly this situation. The main stack takes the resulting ARN as the `IdcApplicationArn` parameter.

**Two circular dependencies, resolved differently.**

*The ActorPolicy needs a role that does not exist yet.* The policy must name `AuthFunction`'s role; the main stack creates it; the main stack needs the application ARN first. The repository already solves this shape by pinning names — `identity-store-role.yaml` hard-codes `kiro-cost-analyzer-identity-store-read` so the KCA stack can reference it before it exists. Same here: `AuthFunction`'s role name is pinned to `${StackName}-auth`, and `idc-application.yaml` takes `KcaAccountId` and `KcaStackName` and composes `arn:aws:iam::${KcaAccountId}:role/${KcaStackName}-auth` without the role existing.

*The redirect URI needs a CloudFront domain that does not exist yet.* This one cannot be resolved by pinning, because CloudFront assigns the domain. The KCA account cannot call `sso-admin`, so the main stack cannot patch the grant afterwards either. The honest answer is that `idc-application.yaml` is deployed twice:

```
Deploy order (first-time)
  1. make deploy-idc-application     (IDC account)  CallbackUrl=https://placeholder.invalid/api/auth/callback
                                                    -> outputs IdcApplicationArn
  2. make deploy-identity-store-role (IDC account)  optional, pre-existing
  3. make deploy-infra               (KCA account)  IdcApplicationArn=<from step 1>
                                                    -> outputs CloudFrontDomainName
  4. make deploy-idc-application     (IDC account)  CallbackUrl=https://<domain>/api/auth/callback
                                                    -> updates the grant in place
  5. make deploy-frontend            (KCA account)

Deploy order (subsequent)
  make deploy   — steps 1 and 4 are idempotent and only re-run when the domain changes
```

Step 4 is an `UpdateApplicationGrant` on an existing application, so it does not replace the application and does not invalidate the ARN. `make deploy-idc-application` reads `CloudFrontDomainName` from the KCA stack when it exists and falls back to the placeholder when it does not, so the operator runs the same command both times and the two-pass structure is mechanical rather than something to remember. This wart is documented in `docs/deploy.md` rather than hidden: it is the direct consequence of the application living in another account.

### IDC configuration (one-time, in `idc-application.yaml`)

`AWS::SSO::Application` creates the application, but CloudFormation has **no** properties for grants, authentication methods, or assignment configuration, and neither does the Terraform provider. Those three calls are made by `IdcApplicationConfig`, a custom resource deployed **alongside the application in the IDC account**, following the existing pattern of `custom_resources/admin_user_creator.py` (the resource it replaces):

1. `sso-admin:PutApplicationGrant` — `GrantType: authorization_code`, `Grant: {"AuthorizationCode": {"RedirectUris": ["https://<cloudfront-domain>/api/auth/callback"]}}`.
   Note the union member is **`AuthorizationCode`**, whose *type* is `AuthorizationCodeGrant`. Writing `AuthorizationCodeGrant` as the key fails validation.
2. `sso-admin:PutApplicationGrant` — `GrantType: refresh_token`, so a session can be extended without a fresh browser redirect.
   `GrantType` accepts exactly `authorization_code | refresh_token | urn:ietf:params:oauth:grant-type:jwt-bearer | urn:ietf:params:oauth:grant-type:token-exchange`. There is no `urn:…:grant-type:authorization_code` form; at least one public sample uses it and is wrong.
3. `sso-admin:PutApplicationAuthenticationMethod` — `AuthenticationMethodType: IAM`, `AuthenticationMethod: {"Iam": {"ActorPolicy": …}}`. **This is mandatory**: "Every application that works with IAM Identity Center and uses OAuth 2.0 requires a resource-based policy… defines which IAM principals are authorized to call IAM authentication method API actions such as `CreateTokenWithIAM`." It is mandatory even when the application and the Lambda are in the same account.

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Sid": "AllowAuthFunctionToCreateTokens",
       "Effect": "Allow",
       "Principal": { "AWS": "<AuthFunctionRole ARN>" },
       "Action": "sso-oauth:CreateTokenWithIAM",
       "Resource": "*"
     }]
   }
   ```
   `Resource` must be `"*"`, which the service reads as "this application".
4. `sso-admin:PutApplicationAssignmentConfiguration` — see "Who may sign in" below.

On `Delete`, the custom resource removes the grants and the authentication method; `AWS::SSO::Application` handles the application itself.

### Who may sign in

Assignment is required by default: "If `AssignmentsRequired` is `true` (default value), users don't have access to the application unless an assignment is created using the `CreateApplicationAssignment` API." (The request field is spelled `AssignmentRequired`, singular — the prose and the field disagree.)

Two postures, selected by the `RequireApplicationAssignment` template parameter:

- **`true` (default)** — an administrator assigns users or groups to the KCA application in IDC. KCA access is then a deliberate grant, separate from Kiro access. **Nested groups are not supported for application assignment**; assign the immediate group.
- **`false`** — every user in the identity store may sign in, and what they see is governed entirely by scope: a user with no Kiro usage data sees an empty dashboard. This is the posture the AWS walkthroughs use, and it is the one that matches "everyone who uses Kiro can see their own numbers".

The behaviour presented to an unassigned user at `/authorize` is undocumented; Task 1 establishes it, and Requirement 2.6 depends on the answer (the frontend must distinguish "not authorized for this application" from a transient failure).

### Cross-account topology

The existing opt-in variant puts IDC in a different account from KCA. Two facts govern how this feature behaves there:

- **The application resource lives in the IDC account, and must be created there** — see "Where the IDC application is created" above, which measures this rather than taking the blog's word for it. The `ApplicationArn` carries the IDC account id, and the KCA stack consumes it as a parameter.
- **Identity store reads do not need the assumed role** — documented, and measured in the reference deployment: `ListUsers`, `ListGroups` and `ListGroupMemberships` all succeed from the KCA member account against `d-94671e1709` with no role assumption. An organization SCP denying `identitystore:*` would break this, so the design keeps the existing assumed-role path as the configured override rather than removing it.

Therefore `AuthFunction` and `SessionAuthorizer` resolve their identity store client through the existing `etl/sts_session.py:get_identity_store_client` contract: assume the role when `/kiro-cost-analyzer/identity-store-role-arn` is set, use the function's own credentials otherwise. That helper moves from `etl/` to `layers/shared/` so the backend can use it without a cross-package import. Its behaviour, including returning `None` for an empty ARN, is unchanged — the correctness properties of `.kiro/specs/cross-account-identity-center/design.md` continue to hold.

**Region.** The IDC instance, the application, and every `sso-oidc`/`sso-admin` call must be in one Region; `CreateTokenWithIAM` raises `InvalidRequestRegionException` otherwise. KCA deploys to `sa-east-1` by default while an organization's IDC instance commonly lives elsewhere, so the Region of the IDC endpoints is a separate template parameter (`IdcRegion`) and not `AWS::Region`.

## Components and Interfaces

### `backend/handlers/auth_handler.py` (new) — the BFF

Three routes, all unauthenticated at the API Gateway level (the only routes in the stack that are):

| Route | Behaviour |
|---|---|
| `GET /api/auth/login` | Generates `state` (32 random bytes, base64url) and `code_verifier` (43–128 chars per RFC 7636), derives `code_challenge = BASE64URL(SHA256(code_verifier))`, stores the pair with a 10-minute TTL, returns `{"authorizeUrl": …}`. Accepts an optional `returnTo` path, validated to be a same-site absolute path, stored alongside the state rather than put in the URL. |
| `GET /api/auth/callback` | Consumes `state` single-use, exchanges `code`, decodes the ID token, resolves identity and groups, creates the session, returns `302` to `returnTo` with `Set-Cookie`. |
| `POST /api/auth/logout` | Deletes the session item and returns `Set-Cookie: kca_session=; Max-Age=0`. Idempotent: an unknown or absent session still returns `204`. |

`GET /api/me` stays, now served from the authorizer context, and returns `{userId, displayName, scope, groups}`. The `cognitoSub` and `kiroUserId` fields are gone; `isAdmin` is replaced by `scope`.

```python
def build_authorize_url(state: str, code_challenge: str, *, config: AuthConfig) -> str:
    """Build the IDC authorization URL.

    Parameters documented by AWS: response_type, client_id, redirect_uri, state.
    code_challenge / code_challenge_method are not documented at this endpoint
    and are included on the strength of CreateTokenWithIAM accepting
    codeVerifier. Task 1 validates them; if IDC rejects the request with them
    present, PKCE is dropped and the single-use server-side state record
    remains the only CSRF binding (see "Risks").
    """
```

```python
def exchange_code(code: str, code_verifier: str, *, config: AuthConfig, sso_oidc_client=None) -> TokenExchange:
    """Exchange an authorization code for IDC tokens.

    Calls sso-oidc:CreateTokenWithIAM with grantType="authorization_code",
    clientId=<application ARN>, code, codeVerifier and redirectUri. The boto3
    client is injected for testability, per section 4.1 of the development
    standards.
    """
```

The boto3 client is `boto3.client("sso-oidc", region_name=idc_region)`; the IAM action it requires is `sso-oauth:CreateTokenWithIAM` — the service prefix for IAM policy purposes is `sso-oauth`, not `sso-oidc`.

### `backend/auth/` (new package) — identity and scope

```python
@dataclass(frozen=True)
class CallerIdentity:
    user_id: str            # ID token `sub` — the identity store user UUID
    identity_store_id: str  # ID token `aws:identity_store_id`
    group_ids: tuple[str, ...]
    display_name: str
```

```python
def resolve_scope(group_ids: Sequence[str], *, admin_group_id: str) -> str:
    """Map IDC group membership to a scope.

    Total by construction: returns "global" when admin_group_id is non-empty
    and present in group_ids, and "self" otherwise. Never raises, including
    for an empty admin_group_id (Requirement 6.6 — unresolvable membership
    degrades to "self", never to "global").
    """
```

This is the single module Requirement 9.2 asks for. `.kiro/specs/user-group-scoping/` extends exactly this function and nothing else: it inserts a `group` branch between the two, and the authorizer, the session record, the API Gateway contract and `template.yaml` are untouched.

```python
def visible_user_ids(scope: str, user_id: str) -> set[str] | None:
    """The set of user ids a caller may read; None means 'all users'."""
```

`backend/handler.py` replaces every `if not _is_admin(claims)` with a call through this module. `_extract_claims` becomes `_extract_identity`, reading the authorizer context rather than Cognito claims:

```python
def _extract_identity(event: dict) -> CallerIdentity:
    ctx = event.get("requestContext", {}).get("authorizer", {}) or {}
```

API Gateway flattens the authorizer context to strings, so `groupIds` travels as a comma-separated value and is split on read — the same shape the Cognito authorizer used for `cognito:groups`, and the reason the existing comma-splitting test is adapted rather than deleted.

### `backend/session_authorizer.py` (new) — the Lambda authorizer

A REQUEST-type authorizer with `Identity Source: method.request.header.Cookie`. It parses the cookie, reads `SESSION#{sessionId}`, and returns an IAM policy plus context. Decisions:

- **Deny, never allow-with-empty-context.** Requirement 5.4. An unparseable cookie, a missing item, an expired item, or a failed directory call all return `Deny`.
- **Wildcard resource in the returned policy.** The policy's `Resource` is the API's `*/*` ARN rather than the exact method ARN, because the result is cached across routes; the authorization that matters is the scope in the context, re-evaluated by `backend/handler.py` on every request (Requirement 5.5).
- **Cache TTL 60 seconds.** Short enough that revocation is near-immediate, long enough to absorb the burst of parallel calls a dashboard page makes. Requirement 5.6 is satisfied because 60 s is always less than a live session's remaining lifetime.
- **Staleness re-resolution.** When `groupsResolvedAt` is older than `GROUP_REFRESH_SECONDS` (default 900), the authorizer re-resolves membership and writes it back before answering. This bounds administrator revocation to 15 minutes rather than the 8-hour session lifetime (Requirement 6.3), and pre-satisfies `user-group-scoping` Requirement 4.2. If the re-resolution call fails, the authorizer serves the stale copy and logs it — availability over freshness, because the alternative is logging everyone out when the directory has a bad minute.

### Session and state records

Both live in `AnalyticsTable`, which already carries TTL-bearing items (`ANALYSIS#` entries expire after 7 days).

| Entity | PK | SK | Attributes |
|---|---|---|---|
| OAuth transaction | `OAUTHSTATE#{state}` | `STATE` | `codeVerifier`, `returnTo`, `createdAt`, `TTL` (10 min) |
| Session | `SESSION#{sessionId}` | `SESSION` | `userId`, `displayName`, `groupIds` (SS), `scope`, `createdAt`, `groupsResolvedAt`, `idcRefreshToken`, `TTL` (8 h) |

`sessionId` is 32 bytes from `secrets.token_urlsafe`, and is the cookie's entire value. It is not derived from anything about the user, so it leaks nothing if logged — but the structured logger redacts it anyway, logging only a SHA-256 prefix for correlation.

The IDC refresh token is stored on the session item so a session can be extended without another browser round trip. It is a credential at rest: the item is in the same table as everything else, which is encrypted with the account's default key.

> **Open decision for Task 1 to inform:** whether to store the refresh token at all. If the spike shows `CreateTokenWithIAM` does not return a usable refresh token for this grant, or that re-authentication through `/authorize` is silent for an already-signed-in IDC user, the field is dropped and sessions simply expire at 8 hours. Dropping it is the preferred outcome — storing no credential beats storing one well.

### `template.yaml`

**Removed:** `CognitoUserPool`, `CognitoUserPoolClient`, `CognitoUserPoolDomain`, `AdminGroup`, `AdminUserCreatorFunction`, `AdminUserCreation`, the `AdminEmail` parameter, the `CognitoAdminAccess` policy on `BackendFunction`, the `USER_POOL_ID` and `ALLOWED_ORIGIN` environment variables, the `Cors` block on `ApiGateway`, the `UserPoolId` / `UserPoolClientId` / `CognitoDomain` outputs, and `cognito-idp.*` from the CSP `connect-src`.

**Added:** `AuthFunction` (role name pinned to `${AWS::StackName}-auth`), `SessionAuthorizerFunction`, and four parameters:

| Parameter | Notes |
|---|---|
| `IdcApplicationArn` | Required. Output of `idc-application.yaml`. Pattern `^arn:aws(-[a-z]{1,5}){0,3}:sso::\d{12}:application/(sso)?ins-[a-zA-Z0-9-.]{16}/apl-[a-zA-Z0-9]{16}$`, which rejects the empty string and so satisfies Requirement 1.6 at validation time |
| `IdcRegion` | The IDC instance's Region. Equals `AWS::Region` in the reference deployment (both `sa-east-1`), but an organization's instance commonly lives elsewhere, and `CreateTokenWithIAM` raises `InvalidRequestRegionException` on a mismatch |
| `AdminGroupId` | Identity store group UUID, not a display name — no extra `ListGroups` permission, no ambiguity. `docs/deploy.md` shows the `aws identitystore list-groups` one-liner that finds it |
| `IdentityStoreId` | Already a parameter; unchanged |

The application itself is declared in `idc-application.yaml`:

```yaml
  IdcApplication:
    Type: AWS::SSO::Application
    Properties:
      ApplicationProviderArn: arn:aws:sso::aws:applicationProvider/custom
      InstanceArn: !Ref IdcInstanceArn
      Name: !Ref KcaStackName
      Description: Kiro Cost Analyzer
      Status: ENABLED
      PortalOptions:
        SignInOptions:
          Origin: APPLICATION
          ApplicationUrl: !Ref KcaApplicationUrl
        Visibility: ENABLED
```

`PortalOptions.Visibility: ENABLED` puts KCA as a tile in the AWS access portal, so users reach it the same way they reach everything else IDC fronts.

The authorizer block becomes:

```yaml
      Auth:
        DefaultAuthorizer: SessionAuthorizer
        Authorizers:
          SessionAuthorizer:
            FunctionArn: !GetAtt SessionAuthorizerFunction.Arn
            FunctionPayloadType: REQUEST
            Identity:
              Headers: [Cookie]
              ReauthorizeEvery: 60
        AddDefaultAuthorizerToCorsPreflight: false
```

and the three `/api/auth/*` routes carry `Auth: { Authorizer: NONE }` — the only routes in the stack that do, and the reason Requirement 5.1 says "business route" rather than "route".

### CloudFront

A second origin and a second behaviour:

```yaml
        Origins:
          - Id: S3Origin            # unchanged
          - Id: ApiOrigin
            DomainName: !Sub "${ApiGateway}.execute-api.${AWS::Region}.amazonaws.com"
            OriginPath: /prod
            CustomOriginConfig:
              OriginProtocolPolicy: https-only
              OriginSSLProtocols: [TLSv1.2]
        CacheBehaviors:
          - PathPattern: /api/*
            TargetOriginId: ApiOrigin
            ViewerProtocolPolicy: redirect-to-https
            AllowedMethods: [GET, HEAD, OPTIONS, PUT, POST, PATCH, DELETE]
            CachePolicyId: 4135ea2d-6df8-44a3-9df3-4b5a84be39ad          # Managed-CachingDisabled
            OriginRequestPolicyId: b689b0a8-53d0-40ab-baf2-68738e2966ac  # Managed-AllViewerExceptHostHeader
```

`AllViewerExceptHostHeader` forwards cookies, query strings and all viewer headers except `Host`, which must be the API Gateway hostname for the request to route. `CachingDisabled` is required: a cached authenticated response is a cross-user data leak.

The frontend's `VITE_API_URL` becomes `/api`, so `make deploy-frontend` stops reading the `ApiUrl` output and stops emitting the two Cognito variables.

### Frontend

`frontend/src/auth/AuthProvider.tsx` loses its reason to be large. `amazon-cognito-identity-js` is removed from `package.json`. The provider becomes:

- on mount, `GET /api/me`; a `200` establishes the session, a `401` means signed out;
- `login()` → `GET /api/auth/login` → `window.location.assign(authorizeUrl)`;
- `logout()` → `POST /api/auth/logout` → reload;
- no token decoding, no `localStorage`, no storage-event guard, no refresh logic, no `isTokenExpired`.

`frontend/src/api/client.ts` drops `getToken()` and the `Authorization` header, and sets `credentials: 'same-origin'`. The four `kiro_*` keys are gone; a one-time cleanup on boot removes them from returning browsers.

Deleted pages: `SignupPage`, `ForgotPasswordPage`, `ResetPasswordPage`, `NewPasswordPage`. `LoginPage` becomes a single button. Their translation keys are removed from both catalogs, which `scripts/check-locales.ts` verifies stay in parity.

**CSRF.** `SameSite=Lax` already blocks cross-site `POST`, `PUT`, `PATCH` and `DELETE`, which covers every state-changing route. Requirement 4.7 is met by a second, independent check: `AuthFunction` issues a `kca_csrf` cookie (readable by script, unlike the session cookie), and the SPA echoes it in an `X-CSRF-Token` header that `backend/handler.py` compares against the session record for every non-`GET` method. Double-submit, which does not depend on `SameSite` being honoured.

## Data Models

```python
@dataclass(frozen=True)
class AuthConfig:
    application_arn: str
    idc_region: str
    identity_store_id: str
    admin_group_id: str
    redirect_uri: str
    session_ttl_seconds: int = 28800
    group_refresh_seconds: int = 900
```

```python
@dataclass(frozen=True)
class SessionRecord:
    session_id: str
    user_id: str
    display_name: str
    group_ids: tuple[str, ...]
    scope: str
    created_at: str
    groups_resolved_at: str
    expires_at: int
```

## Error Handling

| Condition | Response | Log |
|---|---|---|
| `state` unknown or already consumed | `400`, generic message | `warn` with a hash of the state, never the value |
| `CreateTokenWithIAM` → `InvalidGrantException` | `400` → frontend "sign-in expired, try again" | `warn` |
| `CreateTokenWithIAM` → `AccessDeniedException` | `403` → frontend "not authorized for this application" | `error` with the application ARN |
| `CreateTokenWithIAM` → `InvalidRequestRegionException` | `500` | `error` naming the misconfigured Region — a deployment defect, not a user error |
| `ListGroupMembershipsForMember` → `AccessDeniedException` at sign-in | session created with `scope = self` | `error` naming the missing actions |
| `ListGroupMembershipsForMember` fails during re-resolution | stale copy served | `warn` |
| Session item missing or expired | `401` | `info` |
| CSRF token mismatch | `403` | `warn` |

Every human-readable field is English; the frontend maps the stable `error` slug to a translation key, per section 4.1 of the development standards.

## Correctness Properties

1. **Scope resolution is total.** For every `(group_ids, admin_group_id)` including empty and malformed values, `resolve_scope` returns a member of `{"global", "self"}` and does not raise.
2. **Scope resolution never escalates.** `resolve_scope` returns `"global"` only when `admin_group_id` is non-empty and appears in `group_ids`.
3. **Visibility is a subset.** For `scope = "self"`, `visible_user_ids` returns exactly `{user_id}`; it returns `None` only for `"global"`.
4. **State is single-use.** For any sequence of callback requests carrying the same `state`, at most one reaches the token exchange.
5. **No client-controlled identity.** No field of the request — query string, body, header, or cookie other than the session id — can change the `userId` the authorizer reports. Expressed as a test that fuzzes the request shape around a fixed session and asserts a constant `userId`.
6. **Deny is the default.** For every authorizer input that is not a well-formed cookie naming a live session, the result is `Deny`.
7. **Cross-topology equivalence.** The identity store call sequence and the `UserNamesTable` cache behaviour are identical whether or not `identity-store-role-arn` is set — the property already asserted by `.kiro/specs/cross-account-identity-center/design.md`, re-asserted over the new call sites.

Properties 1–3 and 6 are Hypothesis tests at 100+ iterations.

## Risks

- **The flow depends on undocumented behaviour.** Mitigated by Task 1 and by naming the fallback before starting. Recorded in `docs/security.md` so a reader of the sample is not misled into thinking this is a supported integration.
- **PKCE may be rejected at `/authorize`.** If so, the CSRF binding rests on the single-use server-side `state` record alone. That is the pre-PKCE OAuth norm and is acceptable for a confidential client whose redirect URI is registered, but it must be stated rather than quietly dropped.
- **No signature verification is possible.** Contained by never accepting an ID token from anywhere except the Lambda's own `CreateTokenWithIAM` response.
- **`AWS::SSO::Application` replaces on `InstanceArn` change**, and the custom resource's grants hang off the application ARN. A Region or instance change is a recreate, which invalidates every live session. Documented in `docs/deploy.md`.
- **An organization SCP denying `identitystore:*` in member accounts** breaks group resolution in a cross-account deployment. The failure is visible — everyone becomes `scope = self` — and the operator's remedy is to set `identity-store-role-arn`, which already exists.

## Rejected Alternatives

**IDC as a SAML 2.0 identity provider federating into the existing Cognito user pool.** Fully documented, including the exact ACS URL, audience and attribute mappings. Cognito would keep the API Gateway authorizer and stop being an identity store: no passwords, no sign-up, no reset, no manual linking, with a pre-token-generation Lambda calling `identitystore:ListGroupMembershipsForMember` to inject IDC groups into `cognito:groups`. It delivers most of this feature's value on documented ground.

Rejected because it keeps a Cognito user pool in the stack for no identity of its own, which is the thing this feature exists to remove, and because the SAML assertion cannot carry groups — the Identity Store call has to happen anyway, so Cognito's remaining contribution is token signing alone. **Retained as the explicit fallback** if Task 1 finds the native flow unworkable; the group model in `.kiro/specs/user-group-scoping/` is unaffected either way, because in both designs scope derives from an Identity Store group lookup.

**Trusted token issuer with an external IdP.** The documented customer-managed OAuth path. Rejected because it requires an external OAuth authorization server, which reintroduces the component this feature removes.

**Self-issued JWT session instead of an opaque cookie.** Rejected under "Key design decisions": it cannot satisfy Requirement 2.7 without a denylist that makes the JWT redundant.
