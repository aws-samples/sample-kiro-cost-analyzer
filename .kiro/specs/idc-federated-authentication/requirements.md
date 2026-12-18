# Requirements Document — IDC Federated Authentication

## Introduction

Kiro Cost Analyzer stops holding its own user directory. IAM Identity Center becomes the single place a person is provisioned, deprovisioned, and granted access, federating into the existing Cognito user pool over SAML 2.0. Cognito keeps no passwords, no sign-up, no password reset, and no administrator-maintained link between a KCA account and a Kiro identity — it is reduced to the component that validates the SAML assertion.

**Why this shape and not direct OAuth against IDC.** The obvious design — KCA as a customer managed OAuth 2.0 application with the authorization code grant — was specified in `.kiro/specs/idc-oauth-authentication/` and killed by its own validation spike on 2026-12-17. IAM Identity Center refuses that grant on a customer managed application:

```
put-application-grant --grant-type authorization_code  -> ValidationException: Grant type: authorization_code not supported
put-application-grant --grant-type refresh_token       -> accepted
put-application-grant --grant-type ...jwt-bearer       -> accepted
```

The same instance's AWS-managed Kiro application *does* carry an `authorization_code` grant, so the grant type works — it is gated to AWS-managed application providers. `jwt-bearer` requires an external OAuth 2.0 authorization server by construction. Per the customer managed applications guide, a third-party application gets either JWT exchange from an external authorization server, or **SAML 2.0**. This specification takes the SAML path, and Cognito is the service provider because hand-writing SAML assertion validation — XML canonicalization and signature verification — does not belong in a published sample.

**What this buys.** Every user-scoped datum KCA stores is keyed by the IDC user UUID: `AnalyticsTable` partitions are `USER#{idcUserId}`, `UserNamesTable` is keyed by it, and the Kiro activity CSV's `UserId` column *is* it. Today an administrator bridges Cognito's `sub` to that UUID by typing it into `custom:kiro_user_id`, which is a standing source of silent empty-dashboard bugs and double provisioning. After this change the identity that authenticates resolves to the identity that owns the data, automatically.

Authorization tiers beyond administrator / own-data-only are specified separately in `.kiro/specs/user-group-scoping/`; this specification must leave an authorization contract that carries that tier without rework (Requirement 9).

## Glossary

- **IDC** — AWS IAM Identity Center. Organization instance, possibly in a different account from KCA.
- **IDC_User_Id** — the identity store user UUID. The canonical `userId` of every KCA data item.
- **SAML_Application** — the customer managed SAML 2.0 application registered in IDC that represents KCA. Console-created: `sso-admin:CreateApplication` rejects the `custom-saml` provider.
- **Pool_Idp** — the SAML identity provider registered in the Cognito user pool, with IDC as its metadata source.
- **Auth_Lambda** — the backend-for-frontend Lambda that completes the hosted-UI authorization code exchange, resolves the caller's IDC identity, and issues the KCA_Session.
- **KCA_Session** — the credential the SPA presents to the Backend API. An opaque, server-side-revocable identifier in an `HttpOnly` cookie. Not a Cognito token; Cognito tokens never reach the browser.
- **Token_Authorizer** — the API Gateway Lambda authorizer that replaces `CognitoAuthorizer` and validates the KCA_Session.
- **Authorization_Context** — the per-request identity and permission facts the Token_Authorizer hands to the Backend API: at minimum `userId`, `scope`, `groupIds`, `displayName`.
- **Scope** — the breadth of data a caller may read. This specification defines `global` and `self`; `.kiro/specs/user-group-scoping/` adds `group`.
- **Admin_Group** — the IDC group whose members receive `scope = global`. Configured per deployment; replaces the Cognito `Admins` group.

## Requirements

### Requirement 1: IDC as the only identity source

**User Story:** As a Kiro administrator, I want KCA users to sign in with the Identity Center credentials they already use for Kiro, so that I provision and deprovision a person in exactly one place.

#### Acceptance Criteria

1. THE system SHALL authenticate users only through Pool_Idp, and the user pool app client SHALL NOT list `COGNITO` as a supported identity provider.
2. THE system SHALL NOT provision, store, or validate any password, and SHALL NOT expose sign-up, password-reset, or new-password flows.
3. WHEN a user's IDC account is disabled, deleted, or unassigned from SAML_Application THEN that user SHALL lose the ability to obtain a new KCA_Session with no KCA-side configuration change.
4. THE deployed stack SHALL retain no Cognito user pool group, no administrator-bootstrap custom resource, and no Cognito administrative API permission on the backend role.
5. THE `GET /api/kiro-users` autocomplete, the administrative user-linking surface, and every read and write of `custom:kiro_user_id` SHALL be removed. THE attribute itself SHALL remain declared on the user pool, because Cognito rejects its deletion ("Existing schema attributes cannot be modified or deleted") and dropping it would require replacing the pool; an unreferenced custom attribute is inert.
6. IF the deployment has not been configured with Pool_Idp metadata and an Admin_Group THEN the stack SHALL fail validation at deploy time rather than deploy an application nobody can administer.

### Requirement 2: Browser sign-in flow

**User Story:** As a KCA user, I want to click "Sign in" and land on my dashboard, so that authentication is one step and reuses my existing Identity Center session.

#### Acceptance Criteria

1. WHEN an unauthenticated user opens the SPA THEN the frontend SHALL present a single sign-in action and no credential fields.
2. WHEN the user invokes the sign-in action THEN the frontend SHALL obtain an authorization request URL from Auth_Lambda and navigate the browser to the Cognito hosted UI with `identity_provider` preset to Pool_Idp, so no provider-selection screen is shown.
3. THE authorization request SHALL include a PKCE code challenge using the `S256` method and a cryptographically random `state`, and Auth_Lambda SHALL reject any callback whose `state` it did not issue or has already consumed.
4. WHEN Cognito redirects back to the registered callback URI with an authorization code THEN Auth_Lambda SHALL exchange that code for Cognito tokens server-side, authenticating the exchange with the app client secret.
5. THE Cognito ID, access, and refresh tokens SHALL NOT be transmitted to or stored in the browser.
6. IF the exchange or the identity resolution fails THEN the frontend SHALL display an error distinguishing "you are not authorized to use this application" from a transient failure, and SHALL NOT leave the user on a blank screen.
7. WHEN the user signs out THEN the system SHALL invalidate the KCA_Session server-side such that a replayed session credential is rejected, and SHALL redirect through the Cognito logout endpoint.

### Requirement 3: Caller identity equals data identity

**User Story:** As a KCA user, I want my dashboard to show my data on my first sign-in, so that nobody has to link my account to my Kiro usage records.

#### Acceptance Criteria

1. THE Authorization_Context SHALL carry the caller's IDC_User_Id as `userId`.
2. THE `userId` SHALL be the value used as the `USER#{userId}` partition key in `AnalyticsTable` and as the `userId` key of `UserNamesTable`, with no translation step at request time.
3. WHEN a user signs in for the first time and Kiro usage records already exist for their IDC_User_Id THEN their own data SHALL be visible on that first request, with no administrative action.
4. THE system SHALL resolve IDC_User_Id as follows: IF the federated subject matches the identity store UUID shape THEN use it directly; ELSE resolve it from the user's email address through the identity store. The format of the SAML subject is not documented by AWS, so the system SHALL NOT depend on it being the UUID.
5. IF IDC_User_Id cannot be resolved by either path THEN sign-in SHALL fail with an explicit error, and the system SHALL NOT issue a session bound to a Cognito `sub`.
6. THE resolved IDC_User_Id SHALL be cached in `UserNamesTable`, reusing the existing cache rather than introducing a second one.
7. THE helpers that translated a Cognito `sub` to a Kiro userId (`_resolve_kiro_user_id`, `_resolve_self_kiro_user_id`) SHALL be removed rather than retained as no-ops, and the frontend SHALL navigate user-scoped routes with the IDC_User_Id.

### Requirement 4: Session transport

**User Story:** As a security reviewer, I want the session credential unreachable from page JavaScript and the API same-origin with the SPA, so that a cross-site scripting defect cannot exfiltrate a session and the deployment has no cross-origin surface.

#### Acceptance Criteria

1. THE KCA_Session SHALL be carried in a cookie marked `HttpOnly`, `Secure`, and `SameSite=Lax`, scoped to the application's path.
2. THE KCA_Session SHALL NOT be readable by page JavaScript, and the frontend SHALL NOT persist any credential in `localStorage` or `sessionStorage`.
3. THE Backend API SHALL be served to the browser from the same origin as the SPA, by exposing API Gateway as an additional CloudFront origin behind a dedicated path behaviour.
4. WHEN the API is same-origin with the SPA THEN the stack SHALL NOT configure a cross-origin resource sharing policy for browser traffic, and the `ALLOWED_ORIGIN` configuration it replaces SHALL be removed.
5. THE CloudFront behaviour fronting the API SHALL disable caching and SHALL forward the session cookie, every query string, all viewer headers except `Host`, and the HTTP method to the origin.
6. THE KCA_Session SHALL be an opaque identifier whose authority is a server-side record, so that sign-out and administrative revocation take effect without waiting for a token to expire.
7. THE frontend SHALL send credentialed requests, and SHALL carry a protection against cross-site request forgery for every state-changing method.

### Requirement 5: Request authorization

**User Story:** As a security reviewer, I want every API route authorized by a verified credential before the business handler runs, so that replacing the Cognito authorizer does not weaken the perimeter.

#### Acceptance Criteria

1. THE API SHALL authorize every business route with Token_Authorizer as the default authorizer, and SHALL expose no business route without an authorizer. Only the `/api/auth/*` routes SHALL be unauthenticated.
2. THE Token_Authorizer SHALL verify the KCA_Session's existence and expiry, and SHALL deny the request when either check fails.
3. WHEN Token_Authorizer denies a request THEN the API SHALL return `401`, and the frontend SHALL clear local state and return the user to the sign-in screen.
4. THE Token_Authorizer SHALL return a deny decision rather than an allow-with-empty-context when it cannot establish the caller's identity.
5. THE Backend API SHALL re-derive every authorization decision from the Authorization_Context on each request and SHALL NOT trust any client-supplied identity, scope, or group value.
6. THE Token_Authorizer result SHALL be cached by API Gateway for no longer than 60 seconds, so that revocation is near-immediate.

### Requirement 6: Administrator determination

**User Story:** As a Kiro administrator, I want KCA administrators defined by membership of an Identity Center group, so that the administrator list is managed where every other access decision is managed.

#### Acceptance Criteria

1. THE system SHALL grant `scope = global` to a caller IF AND ONLY IF that caller is a member of the configured Admin_Group in IDC.
2. THE Admin_Group SHALL be configured per deployment as an identity store group ID, and the deployment SHALL fail validation if it is unset.
3. WHEN a user's Admin_Group membership is revoked in IDC THEN the user SHALL lose `scope = global` within a bounded refresh interval that SHALL NOT exceed one hour, without waiting for session expiry.
4. THE routes gated today by the Cognito `Admins` group SHALL be gated by `scope = global`, with no change to which routes are administrative.
5. THE system SHALL resolve group membership through the identity store API, directly where the deployment permits it and through the existing assumed role where configured.
6. IF group membership cannot be resolved for a caller THEN the system SHALL treat that caller as `scope = self` rather than failing open or failing the request.

### Requirement 7: Cross-account and single-account parity

**User Story:** As an operator of a cross-account deployment, I want federated authentication to work whether Identity Center lives in my KCA account or in the organization's management account, so that the existing deployment variants keep working.

#### Acceptance Criteria

1. THE authentication flow SHALL function in both the single-account and the cross-account IDC topologies the stack already supports.
2. WHEN the deployment is cross-account THEN identity store reads SHALL use the direct member-account path where permitted and the existing assumed role where configured, and the cross-account role's permissions SHALL be extended only with the actions this feature requires.
3. THE cross-account IAM role template SHALL remain least-privilege, granting no write action against IDC.
4. THE caching behaviour and the DynamoDB call sequence of the existing name-resolution path SHALL be unchanged by this feature in both topologies.
5. SAML_Application SHALL be created in the IDC account, and the deployment documentation SHALL state that instance-scoped `sso-admin` operations are denied from a member account absent a delegated administrator.

### Requirement 8: Documentation, deployment, and migration

**User Story:** As someone deploying this sample, I want the documentation to describe the authentication the template actually deploys, so that I can set it up without reading the template.

#### Acceptance Criteria

1. `README.md`, `docs/architecture.md`, `docs/security.md`, and `docs/deploy.md` SHALL describe IDC-federated authentication and SHALL contain no instruction, output name, parameter, or diagram element referring to a Cognito resource or flow this feature removes.
2. `docs/deploy.md` SHALL document the console steps to create SAML_Application, the ACS URL and audience values, the attribute mappings, the assignment step, the new template parameters, and the ordering constraint between creating the application and deploying the stack.
3. THE documentation SHALL state why Cognito remains in the stack — as the SAML service provider only — so a reader does not mistake it for a second user directory.
4. THE architecture diagram sources SHALL be updated alongside their exported images.
5. THE change SHALL be recorded under `Unreleased` in `docs/changelog.md`, stating explicitly that it is a breaking change requiring operator action, and that existing Cognito-native accounts stop working.
6. THE `make deploy-frontend` target SHALL stop emitting the Cognito user pool and client variables and SHALL emit whatever configuration the new flow requires.

### Requirement 9: Extensibility toward group scoping

**User Story:** As the maintainer, I want the authorization contract introduced here to admit a group-administrator tier without being redesigned, so that the follow-up feature is additive.

#### Acceptance Criteria

1. THE Authorization_Context SHALL represent the caller's permission as a named scope rather than a boolean administrator flag.
2. THE Backend API SHALL concentrate the mapping from Authorization_Context to a data-visibility decision in a single module, rather than repeating inline comparisons at each route.
3. THE Authorization_Context SHALL carry the caller's resolved IDC group identifiers, so that a later feature can derive a group scope without adding an identity store call to the request path.
4. THE addition of a third scope value SHALL NOT require changing the Token_Authorizer's contract with API Gateway, the KCA_Session format, or any route declaration in `template.yaml`.

### Requirement 10: Testing

**User Story:** As a contributor, I want the authentication change covered at the same depth as the code it replaces, so that regressions surface in CI.

#### Acceptance Criteria

1. THE route gating table SHALL be covered by tests asserting that a `self`-scope caller receives `403` and that the business handler is not invoked, for every route requiring `scope = global`.
2. THE Token_Authorizer SHALL be covered by tests for a valid session, an expired session, a tampered cookie, and a missing cookie.
3. THE OAuth callback SHALL be covered by tests for a valid code, an unknown `state`, a replayed `state`, and a failed token exchange.
4. THE identity-resolution function SHALL be covered by tests for a UUID-shaped subject, a non-UUID subject resolved by email, and a subject resolvable by neither.
5. THE scope-resolution function SHALL be covered by a property-based test asserting totality: for every input it returns a defined scope and never raises, with at least 100 iterations.
6. THE tests asserting the removed Cognito-native behaviour SHALL be deleted rather than skipped, and no test SHALL reference `custom:kiro_user_id`.
7. THE English-only backend invariant SHALL continue to be enforced on the new handlers' responses.
