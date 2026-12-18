# Implementation Plan — IAM Identity Center OAuth Authentication

> **STATUS: halted at the Task 1 gate on 2026-12-17.** The spike failed its exit criteria — IDC refuses the `authorization_code` grant on a customer managed application (`ValidationException: Grant type: authorization_code not supported`). See the status block at the top of `design.md` for the measurement. Tasks 2–22 were never started and are not to be started; the work moved to `.kiro/specs/idc-federated-authentication/`.

Tasks marked `*` are optional for a fast MVP. Tasks reference the requirements they implement.

**Task 1 is a gate.** No task below it starts until it reports, because the browser leg of this flow is not documented by AWS (see "Status of the AWS documentation" in `design.md`). If Task 1 fails its exit criteria, the work stops and the fallback in "Rejected Alternatives" is re-specified instead.

---

## Phase 0 — Validation spike

- [ ] 1. Validate the IDC authorization code flow against the reference Identity Center instance
  - **Run the `sso-admin` calls in the IDC account (`673826570926`), not the KCA account** — "Already validated in the reference deployment" in `design.md` records that instance-scoped `sso-admin` calls are denied from the member account.
  - Create a throwaway application: `aws sso-admin create-application --application-provider-arn arn:aws:sso::aws:applicationProvider/custom --instance-arn arn:aws:sso:::instance/ssoins-70859432807b0001 --name kca-spike --region sa-east-1`, then `put-application-grant` (`authorization_code`, `{"AuthorizationCode":{"RedirectUris":["http://localhost:8080/callback"]}}`), `put-application-authentication-method` (IAM, ActorPolicy naming the principal that will run the exchange), and `put-application-assignment-configuration`.
  - Open `https://oidc.sa-east-1.amazonaws.com/authorize` with `response_type=code`, `client_id=<application ARN>`, `redirect_uri`, `state`, **and** `code_challenge` + `code_challenge_method=S256`. Record whether the request is accepted with the PKCE parameters present, and whether the ARN needs percent-encoding. Repeat without the PKCE parameters to isolate their effect.
  - Exchange the code with `aws sso-oidc create-token-with-iam --grant-type authorization_code --client-id <app arn> --code <code> --code-verifier <verifier> --redirect-uri <uri>`. Record the full response shape and whether a `refreshToken` comes back.
  - Decode the `idToken` and record its **actual** claim set. Confirm `sub` is the identity store user UUID by cross-checking `aws identitystore describe-user --user-id <sub>` — `53ecfaaa-80a1-7073-9432-e0d2acdbd172` is the one user in this store that also has KCA data, so sign in as that user to verify Requirement 3.3 in the same pass.
  - Record what an **unassigned** user sees at `/authorize` with `AssignmentRequired=true` — the error, the redirect, or the portal message. The second store user (`e33cda6a-2041-707e-ecc4-c9a31556fd66`) has no KCA data and makes a clean unassigned subject.
  - Confirm the exchange works **cross-account**: run `create-token-with-iam` from a principal in `433939225102` against the application owned by `673826570926`, with the ActorPolicy naming that principal. This is the configuration the design depends on and the one the blog's single-account example does not cover.
  - Delete the throwaway application when done.
  - **Exit criteria:** the chain completes end to end, `idToken.sub` equals a real identity store user id, and the cross-account exchange succeeds. Note separately, as inputs to the design, whether PKCE was accepted, whether a refresh token was issued, and the unassigned-user behaviour.
  - Write the findings back into `design.md` — the status table, the `build_authorize_url` docstring, the refresh-token open decision, and the Requirement 2.6 error mapping — before Task 2.
  - _Requirements: 1.1, 2.3, 2.4, 2.6, 3.1, 3.3, 7.1, 7.2_

**Checkpoint:** design.md reflects measured behaviour rather than inference. Decide: proceed, or re-spec the SAML-to-Cognito fallback.

---

## Phase 1 — Backend identity and authorization core

- [ ] 2. Move the identity store client factory into the shared layer
  - Move `get_identity_store_client` and `_assume_role` from `etl/sts_session.py` to `layers/shared/shared/sts_session.py`, leaving `etl/sts_session.py` as a re-export so `etl/parse_handler.py` is untouched.
  - Keep the empty-ARN → `None` contract and the `RoleSessionName` format exactly as they are.
  - Verify the existing cross-account properties still pass unchanged.
  - _Requirements: 7.1, 7.2, 7.4_

- [ ] 3. Implement `backend/auth/scope.py`
  - `resolve_scope(group_ids, *, admin_group_id) -> str` returning `"global"` or `"self"`, total and non-raising.
  - `visible_user_ids(scope, user_id) -> set[str] | None`.
  - `CallerIdentity` dataclass.
  - _Requirements: 6.1, 6.6, 9.1, 9.2_

- [ ] 3.1* Property tests for scope resolution
  - Hypothesis, 100+ iterations: totality (Property 1), no escalation (Property 2), subset visibility (Property 3).
  - _Requirements: 10.4_

- [ ] 4. Implement `backend/auth/identity.py`
  - Decode the ID token payload without signature verification, with a module docstring stating why (no JWKS exists) and that the token must only ever come from the Lambda's own `CreateTokenWithIAM` response.
  - Extract `sub` and `aws:identity_store_id`; reject a payload missing either.
  - Resolve group ids via `identitystore:ListGroupMembershipsForMember` with pagination, and the display name via the existing `UserNamesTable` cache path, falling back to `identitystore:DescribeUser` — the ID token carries no `email` or `name`.
  - _Requirements: 3.1, 3.4, 6.5_

- [ ] 5. Implement the session store in `backend/auth/session.py`
  - `create_session`, `read_session`, `touch_groups`, `delete_session` over `AnalyticsTable` items `SESSION#{sessionId}` / `SESSION` with a TTL.
  - `sessionId` from `secrets.token_urlsafe(32)`. Log only a SHA-256 prefix, never the value.
  - `put_state` / `consume_state` over `OAUTHSTATE#{state}` / `STATE`, where `consume_state` is a `DeleteItem` with `ConditionExpression="attribute_exists(PK)"` returning the old item, so consumption is atomic and single-use.
  - _Requirements: 2.3, 2.7, 4.6_

- [ ] 5.1* Property test for single-use state
  - Property 4: for any sequence of callbacks carrying the same `state`, at most one consumption succeeds.
  - _Requirements: 10.3_

---

## Phase 2 — The BFF and the authorizer

- [ ] 6. Implement `backend/handlers/auth_handler.py`
  - `GET /api/auth/login`: generate `state` and `code_verifier`, derive the `S256` challenge, store the pair, return `{"authorizeUrl"}`. Validate an optional `returnTo` as a same-site absolute path and store it with the state rather than in the URL.
  - `GET /api/auth/callback`: consume the state, exchange the code, resolve identity and groups, create the session, return `302` with `Set-Cookie: kca_session=…; HttpOnly; Secure; SameSite=Lax; Path=/` and the readable `kca_csrf` cookie.
  - `POST /api/auth/logout`: delete the session, expire both cookies, `204` even when there was no session.
  - Inject the boto3 clients as optional parameters, per section 4.1 of the development standards.
  - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.7, 4.1, 4.6_

- [ ] 7. Implement `backend/session_authorizer.py`
  - Parse the `Cookie` header, read the session, return `Allow` with context `{userId, scope, groupIds, displayName}` or `Deny`.
  - Re-resolve group membership when `groupsResolvedAt` is older than `GROUP_REFRESH_SECONDS`, writing back; serve the stale copy and log a warning when re-resolution fails.
  - Return the API-wide `*/*` resource ARN, since the result is cached across routes.
  - _Requirements: 5.1, 5.2, 5.3, 5.4, 6.3_

- [ ] 7.1 Authorizer tests
  - Valid session, expired session, tampered cookie, absent cookie, malformed `Cookie` header, session whose group copy is stale.
  - Property 6: every input that is not a well-formed cookie naming a live session yields `Deny`.
  - _Requirements: 10.2_

- [ ] 8. Rewire `backend/handler.py`
  - Replace `_extract_claims` with `_extract_identity` reading the authorizer context; split the comma-separated `groupIds`.
  - Replace every `if not _is_admin(claims)` with the `backend/auth/scope.py` check. Delete `_is_admin`, `_resolve_kiro_user_id`, `_resolve_self_kiro_user_id` and `_list_kiro_users`.
  - `GET /api/me` returns `{userId, displayName, scope, groups}`.
  - Scope `GET /api/usage` to the caller directly, with no translation step; drop the `/user/{sub}` dual-identity comparison at the two routes that carried it.
  - Enforce the `X-CSRF-Token` double-submit check on every non-`GET` method.
  - _Requirements: 3.1, 3.2, 3.3, 3.5, 4.7, 5.5, 6.4, 9.2_

- [ ] 8.1 Route gating tests
  - For every `global`-only route: a `self`-scope caller gets `403` and the business handler is not invoked.
  - Property 5: fuzz the request shape around a fixed session and assert `userId` is constant.
  - Delete the tests for the removed Cognito behaviour; no test references `custom:kiro_user_id` or `cognito:groups`.
  - Keep the English-only banned-strings regression over the new handlers.
  - _Requirements: 10.1, 10.5, 10.6_

- [ ] 9. Delete `backend/handlers/users_handler.py` and its routes
  - Remove `GET|POST /api/users`, `PUT|DELETE /api/users/{userId}`, `GET /api/kiro-users` and their tests. There is no longer a user directory to administer — IDC is it.
  - _Requirements: 1.5, 3.5_

---

## Phase 3 — Infrastructure

- [ ] 10. Create `idc-application.yaml` — the IDC-account helper template
  - `AWS::SSO::Application` with `ApplicationProviderArn: arn:aws:sso::aws:applicationProvider/custom`, plus the `IdcApplicationConfig` custom resource and its execution role.
  - Parameters: `IdcInstanceArn` (required, patterned so an empty value fails validation), `KcaAccountId`, `KcaStackName`, `CallbackUrl`, `KcaApplicationUrl`, `RequireApplicationAssignment`.
  - Compose the `AuthFunction` role ARN as `arn:aws:iam::${KcaAccountId}:role/${KcaStackName}-auth` — the role does not exist yet, which is why the name is pinned on the KCA side.
  - Output and export `IdcApplicationArn`.
  - Least-privilege, following `identity-store-role.yaml`: the custom resource's role gets only `sso:PutApplicationGrant`, `sso:PutApplicationAuthenticationMethod`, `sso:PutApplicationAssignmentConfiguration`, `sso:DeleteApplicationGrant`, `sso:DeleteApplicationAuthenticationMethod` on the application ARN.
  - _Requirements: 1.1, 1.6, 7.1, 7.2, 7.3_

- [ ] 10.1 Implement `custom_resources/idc_application_config.py`
  - On `Create`/`Update`: `PutApplicationGrant` (`authorization_code` with the redirect URI, then `refresh_token`), `PutApplicationAuthenticationMethod` (IAM, ActorPolicy naming the `AuthFunction` role, `Resource: "*"`), `PutApplicationAssignmentConfiguration`.
  - On `Delete`: remove the grants and the authentication method; the application itself is CloudFormation's.
  - Idempotent, like `admin_user_creator.py` before it, and validating the CFN `ResponseURL` scheme the same way.
  - Mind the union key: `{"AuthorizationCode": {...}}`, not `{"AuthorizationCodeGrant": {...}}`. And the grant type is `authorization_code`, not `urn:ietf:params:oauth:grant-type:authorization_code`.
  - _Requirements: 1.1_

- [ ] 10.2 Custom resource and template tests
  - Create, update, delete, and a failure path that sends `FAILED` — mirroring `tests/test_admin_user_creator.py`, which this replaces.
  - A template test over `idc-application.yaml` asserting the provider ARN, that the custom resource role holds no action outside the five above, and that `IdcApplicationArn` is exported — following `tests/test_identity_store_role_template.py`.

- [ ] 10.3 Add `make deploy-idc-application`
  - Require an `IDC_ACCOUNT_PROFILE` and `KCA_ACCOUNT_ID`, with a hard `$(error …)` guard, as `deploy-identity-store-role` does.
  - Read `CloudFrontDomainName` from the KCA stack when it exists and derive `CallbackUrl` from it; fall back to the documented placeholder when it does not, so the same command serves both passes.
  - _Requirements: 8.2_

- [ ] 11. Rework `template.yaml`
  - Add `AuthFunction` (role name pinned to `${AWS::StackName}-auth`) and `SessionAuthorizerFunction`; add the `IdcApplicationArn`, `IdcRegion` and `AdminGroupId` parameters, with `IdcApplicationArn` patterned so an empty value fails validation.
  - Swap `DefaultAuthorizer` to `SessionAuthorizer` with `ReauthorizeEvery: 60`; mark the three `/api/auth/*` routes `Authorizer: NONE`.
  - Grant `AuthFunction` and `SessionAuthorizerFunction`: `sso-oauth:CreateTokenWithIAM` on the application ARN, `identitystore:ListGroupMembershipsForMember` + `identitystore:DescribeUser` + `identitystore:DescribeGroup` **and** the paired `sso-directory:ListGroupsForMember`, `sso-directory:ListGroupsForUser`, `sso-directory:DescribeGroup`, `sso-directory:DescribeGroups` — each identity store operation needs actions from both namespaces.
  - Remove every Cognito resource, the `AdminEmail` parameter, `CognitoAdminAccess`, `USER_POOL_ID`, `ALLOWED_ORIGIN`, the `Cors` block, the three Cognito outputs, and `cognito-idp.*` from the CSP.
  - Add a `CallbackUrl` output, which `make deploy-idc-application` reads on its second pass.
  - _Requirements: 1.4, 1.5, 1.6, 4.4, 5.1, 6.2, 7.2_

- [ ] 11.1 Template tests
  - Assert no Cognito resource type remains, that `DefaultAuthorizer` is the session authorizer, that only `/api/auth/*` is unauthenticated, and that the IDC permissions name both namespaces — following `tests/test_identity_store_role_template.py`.

- [ ] 12. Add the API origin and behaviour to CloudFront
  - Second origin pointing at `${ApiGateway}.execute-api.${AWS::Region}.amazonaws.com` with `OriginPath: /prod`; a `/api/*` behaviour using managed `CachingDisabled` and `AllViewerExceptHostHeader`.
  - Confirm no authenticated response is cacheable.
  - _Requirements: 4.3, 4.5_

- [ ] 13. Extend `identity-store-role.yaml` for the cross-account topology
  - Add only the actions this feature needs, in both namespaces; no write action against IDC.
  - Keep the `aws:PrincipalAccount` trust condition and the pinned role name.
  - Note in the template's description that this role is now optional for reads — measured: a member account reads the identity store directly. It remains the escape hatch for an organization whose SCPs deny `identitystore:*` in member accounts.
  - Update `tests/test_identity_store_role_template.py` for the new action set, keeping the assertion that no write action is present.
  - _Requirements: 7.2, 7.3_

**Checkpoint:** deploy end to end in the reference deployment (KCA `433939225102`, IDC `673826570926`, both `sa-east-1`) and sign in as `53ecfaaa-80a1-7073-9432-e0d2acdbd172` — the one identity store user that also has KCA data — confirming Requirement 3.3 with no linking step. Then sign in as the second store user and confirm an empty dashboard rather than an error. Verify both passes of `make deploy-idc-application` and that the second pass updates the grant without replacing the application.

---

## Phase 4 — Frontend

- [ ] 14. Rewrite `frontend/src/auth/AuthProvider.tsx`
  - Session established by `GET /api/me`; `login()` redirects to the authorize URL; `logout()` posts and reloads.
  - Remove `amazon-cognito-identity-js` from `package.json`, all token decoding, all `localStorage` use, the storage guard and the refresh logic.
  - Clear any legacy `kiro_*` keys once on boot.
  - _Requirements: 2.1, 2.2, 4.2_

- [ ] 15. Rework `frontend/src/api/client.ts`
  - `BASE_URL = '/api'`; `credentials: 'same-origin'`; no `Authorization` header; send `X-CSRF-Token` on every non-`GET`.
  - Keep the `401` → clear state → sign-in behaviour.
  - _Requirements: 4.2, 4.7, 5.3_

- [ ] 16. Reduce the auth pages
  - `LoginPage` becomes a single sign-in action with an error region that distinguishes "not authorized for this application" from a transient failure.
  - Delete `SignupPage`, `ForgotPasswordPage`, `ResetPasswordPage`, `NewPasswordPage` and their routes.
  - Remove their keys from `en.json` and `pt-BR.json`; `npm run build` must pass the parity check.
  - _Requirements: 1.2, 2.1, 2.6_

- [ ] 17. Replace the admin gate and the identity in the UI
  - `isAdmin` becomes `scope === 'global'`, from `GET /api/me`.
  - User-scoped routes navigate with the IDC user id; remove the `me.kiroUserId || user.sub` fallback in `ProductivityPage`.
  - Delete the users-administration page and its navigation entry.
  - _Requirements: 3.5, 6.4_

- [ ] 17.1* Update the frontend tests
  - Replace the `useAuth` stubs' `groups: ['Admins']` with `scope: 'global'`; drop the seeded `kiro_id_token` from the test localStorage.
  - Update the pt-BR snapshots for the removed pages.

- [ ] 18. Update `make deploy-frontend`
  - Emit `VITE_API_URL=/api`; stop reading `UserPoolId`, `UserPoolClientId` and `ApiUrl`.
  - _Requirements: 8.6_

---

## Phase 5 — Documentation

- [ ] 19. Rewrite the authentication documentation
  - `docs/security.md`: the control table, and an explicit note that the browser leg of this flow is not documented by AWS, with what that means for someone adopting the sample.
  - `docs/architecture.md`: the surface table, the stack line, the structure tree, and the `SESSION#` / `OAUTHSTATE#` rows in the key schema table.
  - `docs/deploy.md`: the IDC prerequisites, the new parameters, how to find the admin group's id (`aws identitystore list-groups`), the assignment posture, the same-Region constraint, and that changing `IdcInstanceArn` recreates the application and invalidates sessions. State plainly that **the IDC application is deployed in the Identity Center account, not the KCA account**, that instance-scoped `sso-admin` calls are denied from a member account with no delegated administrator, and document the two-pass `make deploy-idc-application` order with the placeholder callback URL.
  - `README.md`: remove the Cognito references and the admin-email prerequisite.
  - _Requirements: 8.1, 8.2, 8.5_

- [ ] 20. Update the diagrams
  - Edit `docs/architecture.drawio` and re-export `docs/architecture.png`; update the `alt` text, which names Cognito today.
  - _Requirements: 8.3_

- [ ] 21. Update the steering standards
  - Section 6.3 (security), section 4.2 (frontend authentication), section 8.2 (dependencies — `amazon-cognito-identity-js` is gone), and the section 5.1 key schema table.

- [ ] 22. Changelog entry
  - Under `Unreleased`, stating plainly that this is a breaking change: existing Cognito accounts stop working and access derives from IDC membership.
  - _Requirements: 8.4_
