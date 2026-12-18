# Design Document — IDC Federated Authentication

## Overview

IAM Identity Center federates into the Cognito user pool over SAML 2.0. The browser completes a hosted-UI authorization code flow whose code is exchanged **server-side** by a backend-for-frontend Lambda; the browser receives an opaque, revocable session cookie and never holds a Cognito token. The Lambda resolves the caller's IAM Identity Center user UUID and group membership once, at sign-in, and stores them on the session. API Gateway authorizes with a Lambda authorizer over that session.

Cognito's role collapses to one job: validating a signed SAML assertion. It holds no password, issues no sign-up, resolves no groups, and is never the authority on who a user is.

### Relationship to the abandoned OAuth design

`.kiro/specs/idc-oauth-authentication/` died at its validation gate: IDC refuses `authorization_code` on a customer managed application (`ValidationException: Grant type: authorization_code not supported`), because that grant is gated to AWS-managed application providers. See the status block at the top of that document for the measurement.

Almost all of that design survives here, because only the *upstream* changed. The session store, the single-use `state` record, the cookie, the CloudFront `/api/*` behaviour, the Lambda authorizer, the scope module, and the CSRF scheme are carried over unchanged. What is replaced:

| Previously | Now |
|---|---|
| IDC `/authorize` endpoint | Cognito hosted UI `/oauth2/authorize` with `identity_provider` preset |
| `sso-oauth:CreateTokenWithIAM` | Cognito `/oauth2/token` with the app client secret |
| `AWS::SSO::Application` + grants custom resource + `idc-application.yaml` | `AWS::Cognito::UserPoolIdentityProvider` (SAML) + a console-created SAML application in IDC |
| ID token `sub` is the IDC user id | the federated subject may or may not be; resolved defensively (see below) |

### Key design decisions

- **BFF over a browser-held token.** Requirement 2.5 and 4.2. The app client is confidential (it has a secret), which a SPA cannot hold, so the exchange has to be server-side regardless.
- **Lambda authorizer over `CognitoAuthorizer`.** Keeping the Cognito authorizer would require the browser to hold and send a Cognito JWT, which contradicts Requirement 4.2. Dropping it costs one small Lambda and buys server-side revocation (Requirement 2.7), which a JWT cannot give.
- **No pre-token-generation Lambda.** An earlier sketch injected `idc_user_id` and group membership into the Cognito ID token with a pre-token trigger, which is the standard trick when `CognitoAuthorizer` is the gate. With a BFF, the Lambda resolves identity and groups itself, directly from the identity store, and the Cognito token is never inspected by anything downstream. The trigger would be a second place where identity is computed. Dropped.
- **Identity resolution does not trust the SAML subject's format.** See below.
- **Group membership resolved at sign-in, refreshed on staleness.** The Cognito token carries no IDC group claim and never will. Resolving per request would put a directory call on the hot path.

### Resolving the IDC user id — the one genuinely unknown

AWS documents `${user:subject}` as a mappable Identity Center attribute but **nowhere documents what it resolves to**. Neither the attribute mappings page nor the application attribute mapping page defines it, and it cannot be measured without creating the SAML application, which `sso-admin:CreateApplication` refuses for the `custom-saml` provider ("The application provider ... is not supported for this action") — it is console-only.

Rather than block on that, the design makes the answer irrelevant:

```python
def resolve_idc_user_id(subject: str, email: str, *, identity_client, cache) -> str:
    """Resolve the identity store user UUID for a federated sign-in.

    1. If `subject` has the identity store UUID shape, CONFIRM it with
       identitystore:DescribeUser. The shape alone proves nothing.
    2. Otherwise, or if the confirmation fails, resolve by email through
       identitystore:ListUsers with a UserName filter, then a paginated match
       on the primary email.
    3. Cache the mapping in UserNamesTable.

    AWS does not document the format of ${user:subject}, so branch 1 is an
    optimisation and branch 2 is the contract. Never fall back to the Cognito
    `sub` -- that is the bridge this feature exists to delete.
    """
```

**Why the shape test is not sufficient on its own.** A first draft of this design used `is_idc_user_id(subject)` as the decision and went straight to using the subject. A test written against it caught the flaw: **a Cognito `sub` is also a UUID**, as is any other opaque NameID a directory might emit. The shape test cannot tell an identity store id from an unrelated identifier that happens to look like one, and getting that wrong keys the user's data by an id no partition uses — which the user experiences as a silently empty dashboard, the exact bug this feature exists to delete.

So the shape test now only decides whether a confirmation call is worth making, and `DescribeUser` is what actually decides. The cost is one directory call on the fast path; the alternative was a silent correctness bug whose blast radius is every user whose NameID is not the UUID. If `DescribeUser` fails for any reason — not found, throttled, denied — the code falls through to the email path rather than trusting an unconfirmed id.

The UUID shape test reuses the regex from `etl/reconcile_users_handler.py`, the repository's existing and only formal characterisation of an IDC user id; it moves to `layers/shared/shared/idc_ids.py` so both callers share one definition. If neither branch resolves, sign-in fails loudly (Requirement 3.5).

Cognito surfaces both inputs on the federated ID token: `identities[0].userId` is the SAML subject, and `email` comes from the assertion's mapped email attribute.

## Architecture

### Sign-in sequence

```mermaid
sequenceDiagram
    participant B as Browser (SPA)
    participant CF as CloudFront
    participant A as AuthFunction
    participant D as AnalyticsTable
    participant C as Cognito (hosted UI)
    participant I as IAM Identity Center

    B->>CF: GET /api/auth/login
    CF->>A: (origin: API Gateway)
    A->>A: generate state, code_verifier, code_challenge
    A->>D: PutItem OAUTHSTATE#{state} (TTL 10 min)
    A-->>B: 200 {authorizeUrl}
    B->>C: /oauth2/authorize?identity_provider=IdcSaml&response_type=code&code_challenge=...
    C->>I: SAML AuthnRequest (redirect)
    I->>B: user authenticates against IDC
    I-->>C: SAML assertion -> /saml2/idpresponse
    C-->>B: 302 /api/auth/callback?code&state
    B->>CF: GET /api/auth/callback?code&state
    CF->>A: (origin: API Gateway)
    A->>D: DeleteItem OAUTHSTATE#{state} (ConditionExpression attribute_exists)
    A->>C: POST /oauth2/token (code, code_verifier, client secret)
    C-->>A: {id_token, access_token, refresh_token}
    A->>A: decode id_token -> identities[0].userId, email
    A->>I: resolve IDC user id (UUID shape, else ListUsers by email)
    A->>I: ListGroupMembershipsForMember(MemberId.UserId=<idc user id>)
    A->>D: PutItem SESSION#{sessionId} (userId, groupIds, scope, TTL)
    A-->>B: 302 / + Set-Cookie: kca_session=...; HttpOnly; Secure; SameSite=Lax
```

The `DeleteItem` with `ConditionExpression="attribute_exists(PK)"` before the token exchange makes `state` single-use: a replayed callback fails the condition and is rejected before any Cognito call.

### Authorized request sequence

Unchanged from the abandoned design. The browser sends the cookie; CloudFront forwards it to API Gateway; the Lambda authorizer reads `SESSION#{sessionId}`, re-resolves group membership when the stored copy is older than `GROUP_REFRESH_SECONDS` (default 900), and returns `Allow` with `{userId, scope, groupIds, displayName}` or `Deny`. Authorizer result cached 60 s (Requirement 5.6).

### IDC configuration — console, by the operator

`CreateApplication` cannot create a SAML 2.0 customer managed application, so this is not infrastructure-as-code. `docs/deploy.md` carries the steps:

1. IAM Identity Center → Applications → **Add application** → *I have an application I want to set up* → **SAML 2.0**.
2. Application ACS URL: `https://<cognito-domain>/saml2/idpresponse`
   Application SAML audience: `urn:amazon:cognito:sp:<userPoolId>`
3. Attribute mappings:
   | Application attribute | Maps to | Format |
   |---|---|---|
   | `Subject` | `${user:subject}` | Persistent |
   | `email` | `${user:email}` | Basic |
4. Assign the users or groups that may use KCA. **Nested groups are not supported for application assignment** — assign the immediate group.
5. Download the IdP metadata and hand it to the stack as `SamlMetadataUrl` or `SamlMetadataFile`.

This is a genuine wart: a console step in the middle of an otherwise scripted deploy, and it is documented as such rather than glossed. It also creates an ordering constraint — the Cognito domain and user pool id are stack outputs, so the application is configured after the first `make deploy-infra`, and the stack is updated afterwards with the metadata. `docs/deploy.md` spells out the two-pass order.

### Cognito configuration

```yaml
  IdcSamlProvider:
    Type: AWS::Cognito::UserPoolIdentityProvider
    Properties:
      UserPoolId: !Ref CognitoUserPool
      ProviderName: IdcSaml
      ProviderType: SAML
      ProviderDetails:
        MetadataURL: !Ref SamlMetadataUrl
        IDPSignout: "true"
      AttributeMapping:
        email: email
```

The app client changes materially:

```yaml
  CognitoUserPoolClient:
    Properties:
      GenerateSecret: true                      # was false — confidential client for the BFF
      SupportedIdentityProviders: [IdcSaml]     # was [COGNITO]
      ExplicitAuthFlows: [ALLOW_REFRESH_TOKEN_AUTH]   # SRP and USER_PASSWORD removed
      AllowedOAuthFlows: [code]
      AllowedOAuthScopes: [openid, email, profile]
      CallbackURLs: [!Sub "https://${CloudFrontDistribution.DomainName}/api/auth/callback"]
      LogoutURLs: [!Sub "https://${CloudFrontDistribution.DomainName}/"]
```

`GenerateSecret: true` is the change that forces the BFF and forbids a browser-side flow — the secret is read by `AuthFunction` from the pool, never emitted to the frontend build.

**Removed from the pool:** `AdminGroup`, `AdminUserCreatorFunction`, `AdminUserCreation`, the `AdminEmail` parameter, the password policy's relevance (kept only because the pool requires one; no user ever has a password), and `CognitoAdminAccess` from the backend role.

The `kiro_user_id` custom schema attribute **stays**, unreferenced. Removing it was attempted and rejected by the service: `Existing schema attributes cannot be modified or deleted`. Dropping it would mean replacing the user pool, which buys nothing — nothing reads or writes the attribute any more, and an unreferenced custom attribute is inert. It disappears whenever this pool is next created from scratch.

### Data model

Carried over unchanged from the abandoned design. Both item types live in `AnalyticsTable`, which already holds TTL-bearing items.

| Entity | PK | SK | Attributes |
|---|---|---|---|
| OAuth transaction | `OAUTHSTATE#{state}` | `STATE` | `codeVerifier`, `returnTo`, `createdAt`, `TTL` (10 min) |
| Session | `SESSION#{sessionId}` | `SESSION` | `userId`, `displayName`, `groupIds` (SS), `scope`, `createdAt`, `groupsResolvedAt`, `TTL` (8 h) |

`sessionId` is 32 bytes from `secrets.token_urlsafe`. The structured logger records only a SHA-256 prefix of it.

The Cognito refresh token is **not** stored. The abandoned design kept an IDC refresh token to extend sessions without a browser round trip; here, re-entering the hosted UI is silent for a user with a live IDC session, so storing a credential at rest buys nothing. Sessions expire at 8 hours and the user is redirected through a flow they do not perceive.

### Components

| Component | Change |
|---|---|
| `backend/handlers/auth_handler.py` | **new** — `GET /api/auth/login`, `GET /api/auth/callback`, `POST /api/auth/logout` |
| `backend/auth/identity.py` | **new** — `resolve_idc_user_id`, group resolution, display-name resolution |
| `backend/auth/scope.py` | **new** — `resolve_scope`, `visible_user_ids`, `CallerIdentity` |
| `backend/auth/session.py` | **new** — session and state records |
| `backend/session_authorizer.py` | **new** — the Lambda authorizer |
| `backend/handler.py` | `_extract_claims` → `_extract_identity`; admin checks route through `backend/auth/scope.py`; `_is_admin`, `_resolve_kiro_user_id`, `_resolve_self_kiro_user_id`, `_list_kiro_users` deleted |
| `backend/handlers/users_handler.py` | **deleted** with its routes — there is no local directory to administer |
| `layers/shared/shared/sts_session.py` | `get_identity_store_client` moved here from `etl/`, `etl/sts_session.py` left as a re-export |
| `layers/shared/shared/idc_ids.py` | **new** — `_IDC_ID_RE` moved from `etl/reconcile_users_handler.py`, one definition for both callers |

`GET /api/me` returns `{userId, displayName, scope, groups}`. `cognitoSub`, `kiroUserId` and `isAdmin` are gone.

### Frontend

- `AuthProvider` loses token decoding, `localStorage`, the storage-event guard, refresh logic and `isTokenExpired`. Session established by `GET /api/me`; `login()` redirects; `logout()` posts then redirects through Cognito logout.
- `amazon-cognito-identity-js` is removed from `package.json`.
- `api/client.ts`: `BASE_URL = '/api'`, `credentials: 'same-origin'`, no `Authorization` header, `X-CSRF-Token` on every non-`GET`.
- Deleted: `SignupPage`, `ForgotPasswordPage`, `ResetPasswordPage`, `NewPasswordPage`. `LoginPage` becomes a single button. Their keys leave both catalogs; `scripts/check-locales.ts` enforces parity.
- `isAdmin` becomes `scope === 'global'` from `GET /api/me`.

**CSRF.** `SameSite=Lax` blocks cross-site state-changing methods. Requirement 4.7 adds an independent check: `AuthFunction` issues a script-readable `kca_csrf` cookie, the SPA echoes it in `X-CSRF-Token`, and `backend/handler.py` compares it against the session record for every non-`GET`. Double-submit, independent of `SameSite` being honoured.

## Error Handling

| Condition | Response | Log |
|---|---|---|
| `state` unknown or already consumed | `400`, generic message | `warn` with a hash of the state, never the value |
| Cognito `/oauth2/token` → `invalid_grant` | `400` → "sign-in expired, try again" | `warn` |
| IDC user id unresolvable by subject or email | `403` → "not authorized to use this application" | `error` with the email domain only |
| `ListGroupMembershipsForMember` → `AccessDeniedException` at sign-in | session created with `scope = self` | `error` naming the missing actions |
| Group re-resolution fails for a live session | stale copy served | `warn` |
| Session missing or expired | `401` | `info` |
| CSRF token mismatch | `403` | `warn` |

Every human-readable field is English; the frontend maps the stable `error` slug to a translation key.

## Correctness Properties

1. **Scope resolution is total.** For every `(group_ids, admin_group_id)` including empty and malformed values, `resolve_scope` returns a member of `{"global", "self"}` and does not raise.
2. **Scope resolution never escalates.** `"global"` only when `admin_group_id` is non-empty and present in `group_ids`.
3. **Visibility is a subset.** For `scope = "self"`, `visible_user_ids` returns exactly `{user_id}`; `None` only for `"global"`.
4. **State is single-use.** For any sequence of callbacks carrying the same `state`, at most one reaches the token exchange.
5. **No client-controlled identity.** No request field other than the session cookie can change the `userId` the authorizer reports.
6. **Deny is the default.** Every authorizer input that is not a well-formed cookie naming a live session yields `Deny`.
7. **Identity resolution never yields a Cognito `sub`.** For every `(subject, email)` pair, `resolve_idc_user_id` returns an identity-store UUID or raises; it never returns the Cognito subject.

Properties 1–3, 6 and 7 are Hypothesis tests at 100+ iterations.

## Risks

- **A console step sits in the middle of the deploy.** Unavoidable: the SAML application cannot be created by API. Mitigated by documenting the exact field values and the two-pass order, and by a `make` target that prints them filled in from stack outputs.
- **`${user:subject}` format is unknown.** Neutralised by resolving from email as the contract rather than the fallback. The cost if the subject *is* the UUID is one avoided API call; the cost if it is not is nothing.
- **Email must be unique and present in the identity store.** The email-based branch assumes it. AWS states the IDC email attribute must be unique within the directory, so this holds, but a user with no email mapped cannot be resolved — hence the explicit sign-in failure in Requirement 3.5 rather than a silent empty dashboard.
- **Flipping `GenerateSecret` replaces the app client.** CloudFormation cannot add a secret to an existing `AWS::Cognito::UserPoolClient`, so the update issues a new client id. Harmless here — the frontend no longer consumes the client id, and every existing session is invalidated anyway by this change — but it means the SAML application's audience (`urn:amazon:cognito:sp:<userPoolId>`) must be checked after the update, since it keys on the *pool* id, which does not change. Worth stating in `docs/deploy.md` so an operator does not re-do the IDC configuration unnecessarily.
- **Cognito remains in the stack** and a future reader may mistake it for a user directory. Addressed by Requirement 8.3 as a documentation obligation, not a code one.
- **Users present in KCA data but absent from the identity store cannot sign in.** In the reference deployment that is 9 of 10 `UserNamesTable` entries. Correct behaviour — their data stays visible to a `global`-scope caller — but it means acceptance testing must not assume a user with data can authenticate.

## Rejected Alternatives

**Direct OAuth 2.0 against IDC.** Specified in `.kiro/specs/idc-oauth-authentication/` and refuted by measurement. Retained there as a negative result.

**IDC `jwt-bearer` grant with Cognito as trusted token issuer.** Technically available — `jwt-bearer` is the one OAuth grant the `custom` provider accepts. Rejected because it buys nothing: its purpose is to obtain identity-enhanced AWS sessions so an AWS service can authorize the end user, and KCA authorizes against its own DynamoDB with its own role. It would add a trusted token issuer, a second token exchange, and no capability.

**Hand-written SAML service provider in Lambda.** Removes Cognito entirely, which is the stated goal. Rejected because SAML assertion validation — XML canonicalisation, signature verification, replay and wrapping defences — is among the most defect-prone code in security engineering, and a published `aws-samples` repository is the worst possible place to demonstrate a bespoke implementation of it.

**Keeping `CognitoAuthorizer` with a pre-token-generation Lambda injecting IDC groups.** Smaller diff: no BFF, no Lambda authorizer, no session store. Rejected because it requires the browser to hold a Cognito JWT, contradicting the session-transport requirements, and because it cannot revoke a session before token expiry. Worth revisiting only if the BFF proves disproportionate.
