# Requirements Document — IAM Identity Center OAuth Authentication

## Introduction

This feature replaces Amazon Cognito as the authentication and authorization provider of Kiro Cost Analyzer (KCA) with AWS IAM Identity Center (IDC), using the OAuth 2.0 authorization code grant with PKCE.

The rationale is identity coherence. Every user-scoped datum KCA stores is already keyed by the IDC user UUID: `AnalyticsTable` partitions are `USER#{idcUserId}`, `UserNamesTable` is keyed by `userId` (the IDC UUID), and the Kiro activity CSV's `UserId` column *is* that UUID. Cognito contributes no identity of its own to this model — it contributes a second, unrelated identity namespace (`sub`) that an administrator must manually bridge to the first by typing a UUID into the `custom:kiro_user_id` attribute. That bridge is a standing source of silent data-visibility bugs (a user with no linked attribute sees an empty dashboard, Requirement 7.4 of the current behaviour) and of operational toil (every new hire is provisioned twice: once in IDC for Kiro, once in Cognito for KCA).

After this change the identity that authenticates is the identity that owns the data, with no mapping step.

This specification covers authentication and the two authorization tiers that exist today (administrator / own-data-only). The group-scoped visibility tier — where a *group administrator* sees the data of every member of their group — is specified separately in `.kiro/specs/user-group-scoping/`; this specification is required to leave an authorizer contract that can carry that tier without rework (Requirement 9).

## Glossary

- **IDC** — AWS IAM Identity Center. May run in the KCA account or, under the existing opt-in variant, in a different account of the same organization (see `.kiro/specs/cross-account-identity-center/`).
- **Identity_Store_Id** — the `d-xxxxxxxxxx` identifier of the IDC identity store, already configured at SSM `/kiro-cost-analyzer/identity-store-id`.
- **IDC_User_Id** — the identity store's user UUID. The canonical `userId` of every KCA data item. Formerly reached only through the `custom:kiro_user_id` Cognito attribute.
- **IDC_Application** — a customer managed OAuth 2.0 application registered in IDC (`AWS::SSO::Application`) that represents KCA and holds the authorization code grant configuration.
- **Auth_Lambda** — the new backend Lambda that terminates the OAuth flow: it builds the authorization request, exchanges the authorization code for IDC tokens, resolves the caller's IDC identity, and issues the KCA session.
- **KCA_Session** — the credential the SPA presents to the Backend API after login. Issued by Auth_Lambda as an opaque, server-side-revocable session carried in an `httpOnly` cookie, and validated by Token_Authorizer. Not an IDC token; IDC tokens never reach the browser.
- **Token_Authorizer** — the API Gateway Lambda authorizer that replaces `CognitoAuthorizer`, validates the KCA_Session, and returns the authorization context consumed by `backend/handler.py`.
- **Authorization_Context** — the per-request identity and permission facts the Token_Authorizer hands to the Backend API: at minimum `userId`, `scope`, `displayName`.
- **Scope** — the breadth of data a caller may read. This specification defines two values: `global` (all users) and `self` (own data only). `.kiro/specs/user-group-scoping/` adds a third.
- **Admin_Group** — the IDC group whose members receive `scope = global`. Configured per deployment; replaces the Cognito `Admins` group.

## Requirements

### Requirement 1: IDC as the only identity provider

**User Story:** As a Kiro administrator, I want KCA users to sign in with the same IAM Identity Center credentials they already use for Kiro, so that I provision and deprovision a person in exactly one place.

#### Acceptance Criteria

1. THE system SHALL authenticate users exclusively against the configured IDC instance using the OAuth 2.0 authorization code grant with PKCE.
2. THE system SHALL NOT provision, store, or validate any password, and SHALL NOT expose sign-up, password-reset, or new-password flows.
3. WHEN a user whose IDC account has been disabled or deleted attempts to sign in THEN the system SHALL deny authentication without any KCA-side configuration change.
4. THE deployed stack SHALL contain no Cognito user pool, user pool client, user pool domain, user pool group, or Cognito-backed custom resource.
5. THE `custom:kiro_user_id` attribute, the `GET /api/kiro-users` autocomplete that populated it, and the administrative user-linking surface that wrote it SHALL be removed.
6. IF the deployment has not been configured with an IDC instance ARN THEN the stack SHALL fail validation at deploy time rather than deploy an application that cannot authenticate anyone.

### Requirement 2: Browser sign-in flow

**User Story:** As a KCA user, I want to click "Sign in" and land on my dashboard, so that authentication is one step and uses my existing session.

#### Acceptance Criteria

1. WHEN an unauthenticated user opens the SPA THEN the frontend SHALL present a single sign-in action and no credential fields.
2. WHEN the user invokes the sign-in action THEN the frontend SHALL obtain an authorization request URL from Auth_Lambda and navigate the browser to the IDC authorization endpoint.
3. THE authorization request SHALL include a PKCE code challenge using the `S256` method and a cryptographically random `state` value, and Auth_Lambda SHALL reject any callback whose `state` it did not issue or has already consumed.
4. WHEN IDC redirects back to the registered callback URI with an authorization code THEN Auth_Lambda SHALL exchange that code for IDC tokens server-side, authenticating the exchange with the Lambda's IAM identity.
5. THE IDC access token, refresh token, and ID token SHALL NOT be transmitted to or stored in the browser.
6. IF the token exchange fails THEN the frontend SHALL display an error that distinguishes "you are not authorized to use this application" from a transient failure, and SHALL NOT leave the user on a blank screen.
7. WHEN the user signs out THEN the system SHALL invalidate the KCA_Session server-side such that a replayed session credential is rejected.

### Requirement 3: Caller identity equals data identity

**User Story:** As a KCA user, I want my dashboard to show my data immediately after my first sign-in, so that nobody has to link my account to my Kiro usage records.

#### Acceptance Criteria

1. THE Authorization_Context SHALL carry the caller's IDC_User_Id as `userId`.
2. THE `userId` in the Authorization_Context SHALL be the same value used as the `USER#{userId}` partition key in `AnalyticsTable` and as the `userId` key of `UserNamesTable`, with no translation step.
3. WHEN a user signs in for the first time and Kiro usage records already exist for their IDC_User_Id THEN their own data SHALL be visible on that first request, with no administrative action.
4. THE system SHALL derive `userId` from the IDC token exchange result and never from a value supplied by the client.
5. THE helpers that translated a Cognito `sub` to a Kiro userId (`_resolve_kiro_user_id`, `_resolve_self_kiro_user_id`) SHALL be removed rather than retained as no-ops, and the frontend SHALL navigate user-scoped routes with the IDC_User_Id.

### Requirement 4: Session transport

**User Story:** As a security reviewer, I want the session credential to be unreachable from page JavaScript and the API to be same-origin with the SPA, so that a cross-site scripting defect cannot exfiltrate a session and the deployment has no cross-origin surface.

#### Acceptance Criteria

1. THE KCA_Session SHALL be carried in a cookie marked `HttpOnly`, `Secure`, and `SameSite=Lax`, scoped to the application's path.
2. THE KCA_Session SHALL NOT be readable by page JavaScript, and the frontend SHALL NOT persist any credential in `localStorage` or `sessionStorage`.
3. THE Backend API SHALL be served to the browser from the same origin as the SPA, by exposing API Gateway as an additional CloudFront origin behind a dedicated path behaviour.
4. WHEN the API is same-origin with the SPA THEN the stack SHALL NOT configure a cross-origin resource sharing policy for browser traffic, and the `ALLOWED_ORIGIN` configuration it replaces SHALL be removed.
5. THE CloudFront behaviour that fronts the API SHALL disable caching and SHALL forward the `Authorization` header, the session cookie, every query string, and the HTTP method to the origin.
6. THE KCA_Session SHALL be an opaque identifier whose authority is a server-side record, so that sign-out and administrative revocation take effect without waiting for a token to expire.
7. THE frontend SHALL send credentialed requests, and SHALL carry a protection against cross-site request forgery for every state-changing method.

### Requirement 5: Request authorization

**User Story:** As a security reviewer, I want every API route to be authorized by a verified token before the business handler runs, so that removing Cognito does not weaken the perimeter.

#### Acceptance Criteria

1. THE API SHALL authorize every route with Token_Authorizer as the default authorizer, and SHALL NOT expose any business route without an authorizer.
2. THE Token_Authorizer SHALL verify the KCA_Session's integrity and expiry, and SHALL deny the request when either check fails.
3. WHEN Token_Authorizer denies a request THEN the API SHALL return `401`, and the frontend SHALL clear local session state and return the user to the sign-in screen.
4. THE Token_Authorizer SHALL return a deny decision rather than an allow-with-empty-context when it cannot establish the caller's identity.
5. THE Backend API SHALL re-derive every authorization decision from the Authorization_Context on each request and SHALL NOT trust any client-supplied identity, scope, or group value.
6. THE Token_Authorizer result SHALL be cached by API Gateway for no longer than the KCA_Session's remaining lifetime.

### Requirement 6: Administrator determination

**User Story:** As a Kiro administrator, I want KCA administrators to be defined by membership of an Identity Center group, so that the administrator list is managed where every other access decision is managed.

#### Acceptance Criteria

1. THE system SHALL grant `scope = global` to a caller IF AND ONLY IF that caller is a member of the configured Admin_Group in IDC.
2. THE Admin_Group SHALL be configurable per deployment, and the deployment SHALL fail validation if it is required but unset.
3. WHEN a user's membership of the Admin_Group is revoked in IDC THEN the user SHALL lose `scope = global` no later than the expiry of their current KCA_Session.
4. THE routes gated today by the Cognito `Admins` group SHALL be gated by `scope = global`, with no change to which routes are administrative.
5. THE system SHALL resolve group membership through the identity store API using the same credential path as existing IDC reads, including the cross-account assumed role when configured.
6. IF group membership cannot be resolved for a caller THEN the system SHALL treat that caller as `scope = self` rather than failing open or failing the request.

### Requirement 7: Cross-account and single-account parity

**User Story:** As an operator of a cross-account deployment, I want IDC authentication to work the same way whether Identity Center lives in my KCA account or in the organization's management account, so that the existing deployment variants keep working.

#### Acceptance Criteria

1. THE authentication flow SHALL function in both the single-account and the cross-account IDC topologies already supported by the stack.
2. WHEN the deployment is cross-account THEN all IDC calls made by Auth_Lambda and Token_Authorizer SHALL use the existing assumed-role path, and the role's permissions SHALL be extended only with the actions this feature requires.
3. THE cross-account IAM role template SHALL remain least-privilege, granting no write action against IDC and no permission beyond token exchange and the group and user reads this feature needs.
4. THE caching behaviour and the DynamoDB call sequence of the existing name-resolution path SHALL be unchanged by this feature in both topologies.

### Requirement 8: Documentation, deployment, and migration

**User Story:** As someone deploying this sample, I want the documentation to describe the authentication that the template actually deploys, so that I can set it up without reading the template.

#### Acceptance Criteria

1. `README.md`, `docs/architecture.md`, `docs/security.md`, and `docs/deploy.md` SHALL describe IDC authentication and SHALL contain no instruction, output name, parameter, or diagram element that refers to a Cognito resource this feature removes.
2. `docs/deploy.md` SHALL document the prerequisites an operator must satisfy in IDC, the new template parameters, and the post-deploy steps required before the first sign-in.
3. THE architecture diagram sources SHALL be updated alongside their exported images.
4. THE change SHALL be recorded under `Unreleased` in `docs/changelog.md`, and SHALL state explicitly that it is a breaking change requiring operator action.
5. THE existing Cognito user population SHALL NOT be migrated; the documentation SHALL state that KCA access after this change derives entirely from IDC membership and that Cognito accounts become irrelevant.
6. THE `make deploy-frontend` target SHALL stop emitting Cognito environment variables and SHALL emit whatever configuration the new flow requires.

### Requirement 9: Extensibility toward group scoping

**User Story:** As the maintainer, I want the authorization contract introduced here to admit a group-administrator tier without being redesigned, so that the follow-up feature is additive.

#### Acceptance Criteria

1. THE Authorization_Context SHALL represent the caller's permission as a named scope rather than a boolean administrator flag.
2. THE Backend API SHALL concentrate the mapping from Authorization_Context to a data-visibility decision in a single module, rather than repeating inline comparisons at each route.
3. THE Authorization_Context SHALL carry the caller's resolved IDC group identifiers, so that a later feature can derive a group scope without adding an identity store call to the request path.
4. THE addition of a third scope value SHALL NOT require changing the Token_Authorizer's contract with API Gateway, the KCA_Session format, or any route declaration in `template.yaml`.

### Requirement 10: Testing

**User Story:** As a contributor, I want the authentication change to be covered by tests at the same depth as the code it replaces, so that regressions surface in CI.

#### Acceptance Criteria

1. THE route gating table SHALL be covered by tests asserting that a `self`-scope caller receives `403` and that the business handler is not invoked, for every route that requires `scope = global`.
2. THE Token_Authorizer SHALL be covered by tests for a valid session, an expired session, a tampered session, and a missing session.
3. THE OAuth callback SHALL be covered by tests for a valid code, an unknown `state`, a replayed `state`, and a failed token exchange.
4. THE scope-resolution function SHALL be covered by a property-based test asserting totality: for every input it returns a defined scope and never raises, with at least 100 iterations.
5. THE tests asserting the removed Cognito behaviour SHALL be deleted rather than skipped, and no test SHALL reference `custom:kiro_user_id` or `cognito:groups`.
6. THE English-only backend invariant SHALL continue to be enforced on the new handlers' responses.
