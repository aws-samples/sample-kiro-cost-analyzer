# Implementation Plan — IDC Federated Authentication

Tasks marked `*` are optional for a fast MVP. Tasks reference the requirements they implement.

Unlike `.kiro/specs/idc-oauth-authentication/`, this plan has **no validation gate**, because every mechanism it uses is documented and supported: SAML 2.0 customer managed applications, Cognito SAML federation, and the hosted-UI authorization code flow. The one unknown — the format of `${user:subject}` — is designed around rather than blocked on (Requirement 3.4).

---

## Phase 0 — Establish the federation by hand

- [ ] 1. Configure the SAML trust end to end in the reference deployment, manually
  - In the IDC account (`673826570926` — instance-scoped `sso-admin` is denied from the KCA account), create the SAML 2.0 customer managed application via the console: Applications → Add application → *I have an application I want to set up* → SAML 2.0. The API cannot do this; `CreateApplication` rejects the `custom-saml` provider.
  - ACS URL `https://kiro-cost-analyzer-433939225102.auth.sa-east-1.amazoncognito.com/saml2/idpresponse`, audience `urn:amazon:cognito:sp:sa-east-1_vdprGuoa7` (from the deployed stack outputs).
  - Map `Subject` → `${user:subject}` (Persistent) and `email` → `${user:email}` (Basic). Assign the `admin` group, and the user `53ecfaaa-80a1-7073-9432-e0d2acdbd172` — the one identity store user that also has KCA data.
  - Register the IdP in the pool and sign in once through the hosted UI.
  - **Record what `identities[0].userId` actually contains in the resulting Cognito ID token.** This decides which branch of `resolve_idc_user_id` runs in practice; it does not change the code, which handles both.
  - Write the finding into `design.md` under "Resolving the IDC user id".
  - _Requirements: 1.1, 3.4, 7.5_

**Checkpoint:** a human can sign in to the hosted UI with IDC credentials and a Cognito ID token comes back. Everything after this is code.

---

## Phase 1 — Shared identity primitives

- [ ] 2. Move the shared identity helpers into the layer
  - `get_identity_store_client` and `_assume_role` from `etl/sts_session.py` to `layers/shared/shared/sts_session.py`, leaving `etl/sts_session.py` as a re-export so `etl/parse_handler.py` is untouched. Preserve the empty-ARN → `None` contract and the `RoleSessionName` format.
  - `_IDC_ID_RE` from `etl/reconcile_users_handler.py:70` to `layers/shared/shared/idc_ids.py`, so the UUID shape has one definition.
  - Verify the existing cross-account correctness properties still pass unchanged.
  - _Requirements: 7.1, 7.2, 7.4_

- [ ] 3. Implement `backend/auth/identity.py`
  - `resolve_idc_user_id(subject, email, ...)`: UUID-shape branch, then `identitystore:ListUsers` by email, then cache in `UserNamesTable`. Raise explicitly when neither resolves — never return the Cognito `sub`.
  - Resolve group ids via paginated `identitystore:ListGroupMembershipsForMember`.
  - Resolve the display name through the existing `UserNamesTable` cache, falling back to `identitystore:DescribeUser`.
  - boto3 clients injected as optional parameters, per section 4.1 of the development standards.
  - _Requirements: 3.1, 3.4, 3.5, 3.6, 6.5_

- [ ] 3.1 Identity-resolution tests
  - UUID-shaped subject used directly; non-UUID subject resolved by email; neither resolvable → raises; cache hit avoids the directory call.
  - Property 7: for every `(subject, email)` pair the result is an identity-store UUID or an exception, never the Cognito subject.
  - _Requirements: 10.4_

- [ ] 4. Implement `backend/auth/scope.py`
  - `resolve_scope(group_ids, *, admin_group_id) -> str` returning `"global"` or `"self"`, total and non-raising; `visible_user_ids(scope, user_id)`; `CallerIdentity` dataclass.
  - This is the single module Requirement 9.2 asks for, and the only thing `.kiro/specs/user-group-scoping/` extends.
  - _Requirements: 6.1, 6.6, 9.1, 9.2_

- [ ] 4.1* Property tests for scope resolution
  - Hypothesis, 100+ iterations: Property 1 (totality), Property 2 (no escalation), Property 3 (subset visibility).
  - _Requirements: 10.5_

- [ ] 5. Implement `backend/auth/session.py`
  - `create_session`, `read_session`, `touch_groups`, `delete_session` over `SESSION#{sessionId}` / `SESSION` with a TTL; `sessionId` from `secrets.token_urlsafe(32)`, logged only as a SHA-256 prefix.
  - `put_state` / `consume_state` over `OAUTHSTATE#{state}` / `STATE`, with `consume_state` a `DeleteItem` carrying `ConditionExpression="attribute_exists(PK)"` and returning the old item, so consumption is atomic and single-use.
  - Do not store the Cognito refresh token.
  - _Requirements: 2.3, 2.7, 4.6_

- [ ] 5.1* Property test for single-use state
  - Property 4: for any sequence of callbacks carrying the same `state`, at most one consumption succeeds.
  - _Requirements: 10.3_

---

## Phase 2 — The BFF and the authorizer

- [ ] 6. Implement `backend/handlers/auth_handler.py`
  - `GET /api/auth/login`: generate `state` and `code_verifier`, derive the `S256` challenge, store the pair, return `{"authorizeUrl"}` pointing at the hosted UI with `identity_provider=IdcSaml` preset so no provider picker appears. Validate an optional `returnTo` as a same-site absolute path and store it with the state, not in the URL.
  - `GET /api/auth/callback`: consume the state, exchange the code at `/oauth2/token` with the app client secret, decode the ID token for `identities[0].userId` and `email`, resolve identity and groups, create the session, return `302` with the `kca_session` and `kca_csrf` cookies.
  - `POST /api/auth/logout`: delete the session, expire both cookies, redirect through the Cognito logout endpoint; `204`-equivalent behaviour even when there was no session.
  - Read the app client secret from Cognito at cold start, not from an environment variable.
  - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5, 2.6, 2.7, 5.1_

- [ ] 7. Implement `backend/session_authorizer.py`
  - REQUEST authorizer, identity source `method.request.header.Cookie`. Parse the cookie, read the session, return `Allow` with context `{userId, scope, groupIds, displayName}` or `Deny`.
  - Re-resolve group membership when `groupsResolvedAt` exceeds `GROUP_REFRESH_SECONDS`, writing back; serve the stale copy and log a warning when re-resolution fails.
  - Return the API-wide `*/*` resource ARN, since the result is cached across routes; the authorization that matters is the scope, re-evaluated per request by `backend/handler.py`.
  - _Requirements: 5.1, 5.2, 5.3, 5.4, 6.3_

- [ ] 7.1 Authorizer tests
  - Valid session, expired session, tampered cookie, absent cookie, malformed `Cookie` header, stale group copy.
  - Property 6: every input that is not a well-formed cookie naming a live session yields `Deny`.
  - _Requirements: 10.2_

- [ ] 8. Rewire `backend/handler.py`
  - Replace `_extract_claims` with `_extract_identity` reading the authorizer context; split the comma-separated `groupIds`.
  - Replace every `if not _is_admin(claims)` with the `backend/auth/scope.py` check. Delete `_is_admin`, `_resolve_kiro_user_id`, `_resolve_self_kiro_user_id`, `_list_kiro_users`.
  - `GET /api/me` returns `{userId, displayName, scope, groups}`.
  - Scope `GET /api/usage` to the caller directly; drop the dual-identity comparison at the two `/user/{id}` routes.
  - Enforce the `X-CSRF-Token` double-submit check on every non-`GET` method.
  - _Requirements: 3.1, 3.2, 3.3, 3.7, 4.7, 5.5, 6.4, 9.2_

- [ ] 8.1 Route gating tests
  - For every `global`-only route: a `self`-scope caller gets `403` and the business handler is not invoked.
  - Property 5: fuzz the request shape around a fixed session and assert `userId` is constant.
  - Delete the tests for removed Cognito-native behaviour; no test references `custom:kiro_user_id`.
  - Keep the English-only banned-strings regression over the new handlers.
  - _Requirements: 10.1, 10.6, 10.7_

- [ ] 9. Delete `backend/handlers/users_handler.py` and its routes
  - Remove `GET|POST /api/users`, `PUT|DELETE /api/users/{userId}` and `GET /api/kiro-users` with their tests. IDC is the directory.
  - _Requirements: 1.5, 3.7_

---

## Phase 3 — Infrastructure

- [ ] 10. Rework the Cognito resources in `template.yaml`
  - Add `IdcSamlProvider` (`AWS::Cognito::UserPoolIdentityProvider`, SAML, `MetadataURL` from the new `SamlMetadataUrl` parameter, `IDPSignout: true`, `AttributeMapping.email: email`).
  - App client: `GenerateSecret: true`, `SupportedIdentityProviders: [IdcSaml]`, `ExplicitAuthFlows: [ALLOW_REFRESH_TOKEN_AUTH]`, `AllowedOAuthFlows: [code]`, scopes `openid email profile`, callback `/api/auth/callback`, logout the site root.
  - Remove `AdminGroup`, `AdminUserCreatorFunction`, `AdminUserCreation`, the `AdminEmail` parameter, and `CognitoAdminAccess` from the backend role. Leave the `kiro_user_id` schema attribute declared and unreferenced: Cognito rejects its deletion, so removing it would mean replacing the user pool.
  - Add the `SamlMetadataUrl` and `AdminGroupId` parameters, both patterned so an empty value fails validation.
  - Remove the `UserPoolClientId` output; the client id is no longer a frontend input.
  - _Requirements: 1.1, 1.2, 1.4, 1.6, 6.2_

- [ ] 11. Add `AuthFunction` and `SessionAuthorizerFunction`
  - Swap `DefaultAuthorizer` to `SessionAuthorizer` with `ReauthorizeEvery: 60`; mark the three `/api/auth/*` routes `Authorizer: NONE`.
  - Grant both functions `identitystore:ListUsers`, `ListGroupMembershipsForMember`, `DescribeUser`, `DescribeGroup` **and** the paired `sso-directory:ListGroupsForMember`, `ListGroupsForUser`, `DescribeGroup`, `DescribeGroups`, `SearchUsers` — each identity store operation needs actions from both namespaces. Plus `cognito-idp:DescribeUserPoolClient` to read the client secret.
  - Remove `USER_POOL_ID` from the backend function and `ALLOWED_ORIGIN` from everywhere; remove the `Cors` block.
  - _Requirements: 4.4, 5.1, 5.6, 6.5_

- [ ] 11.1 Template tests
  - Assert `SupportedIdentityProviders` excludes `COGNITO`, that `GenerateSecret` is true, that no user pool group resource remains, that `DefaultAuthorizer` is the session authorizer, that only `/api/auth/*` is unauthenticated, and that the IDC permissions name both namespaces.

- [ ] 12. Add the API origin and behaviour to CloudFront
  - Second origin at `${ApiGateway}.execute-api.${AWS::Region}.amazonaws.com` with `OriginPath: /prod`; a `/api/*` behaviour with managed `CachingDisabled` and `AllViewerExceptHostHeader`.
  - Update the CSP: drop `cognito-idp.*` from `connect-src`, and allow the hosted-UI domain as a navigation target.
  - Confirm no authenticated response is cacheable.
  - _Requirements: 4.3, 4.5_

- [ ] 13. Extend `identity-store-role.yaml`
  - Add only the read actions this feature needs, in both namespaces; no write action against IDC.
  - Note in the description that the role is optional for reads — measured: a member account reads the identity store directly. It remains the escape hatch for an organization whose SCPs deny `identitystore:*` in member accounts.
  - Update `tests/test_identity_store_role_template.py` for the new action set, keeping the no-write assertion.
  - _Requirements: 7.2, 7.3_

- [ ] 14. Add `make print-saml-settings`
  - Print the ACS URL, SAML audience, attribute mappings and callback URL, filled in from the deployed stack's outputs, so the operator copies values rather than composing them.
  - _Requirements: 8.2_

**Checkpoint:** deploy in the reference deployment and sign in end to end as `53ecfaaa-80a1-7073-9432-e0d2acdbd172`, confirming Requirement 3.3 with no linking step. Then sign in as the second store user and confirm an empty dashboard rather than an error. Then remove that user's assignment in IDC and confirm sign-in is refused.

---

## Phase 4 — Frontend

- [ ] 15. Rewrite `frontend/src/auth/AuthProvider.tsx`
  - Session established by `GET /api/me`; `login()` redirects to the authorize URL; `logout()` posts then redirects through Cognito logout.
  - Remove `amazon-cognito-identity-js` from `package.json`, all token decoding, all `localStorage` use, the storage guard and the refresh logic. Clear legacy `kiro_*` keys once on boot.
  - _Requirements: 2.1, 2.2, 4.2_

- [ ] 16. Rework `frontend/src/api/client.ts`
  - `BASE_URL = '/api'`, `credentials: 'same-origin'`, no `Authorization` header, `X-CSRF-Token` on every non-`GET`. Keep the `401` → clear state → sign-in behaviour.
  - _Requirements: 4.2, 4.7, 5.3_

- [ ] 17. Reduce the auth pages
  - `LoginPage` becomes a single sign-in action with an error region distinguishing "not authorized for this application" from a transient failure.
  - Delete `SignupPage`, `ForgotPasswordPage`, `ResetPasswordPage`, `NewPasswordPage` and their routes; remove their keys from both catalogs so `npm run build` passes the parity check.
  - _Requirements: 1.2, 2.1, 2.6_

- [ ] 18. Replace the admin gate and the identity in the UI
  - `isAdmin` becomes `scope === 'global'` from `GET /api/me`; user-scoped routes navigate with the IDC user id; remove the `me.kiroUserId || user.sub` fallback in `ProductivityPage`; delete the users-administration page and its navigation entry.
  - _Requirements: 3.7, 6.4_

- [ ] 18.1* Update the frontend tests
  - Replace the `useAuth` stubs' `groups: ['Admins']` with `scope: 'global'`; drop the seeded `kiro_id_token`; update the pt-BR snapshots for the removed pages.

- [ ] 19. Update `make deploy-frontend`
  - Emit `VITE_API_URL=/api`; stop reading `UserPoolId`, `UserPoolClientId` and `ApiUrl`.
  - _Requirements: 8.6_

---

## Phase 5 — Documentation

- [ ] 20. Rewrite the authentication documentation
  - `docs/deploy.md`: the console steps for the SAML application with exact ACS URL and audience, the attribute mappings, the assignment step and the nested-group limitation, the two-pass ordering (deploy → configure IDC → update stack with metadata), that instance-scoped `sso-admin` is denied from a member account, and how to find the admin group id with `aws identitystore list-groups`.
  - `docs/security.md`: the control table, and an explicit statement of **why Cognito is still here** — SAML service provider only, no passwords, no directory (Requirement 8.3).
  - `docs/architecture.md`: the surface table, the stack line, the structure tree, and the `SESSION#` / `OAUTHSTATE#` rows in the key schema table.
  - `README.md`: remove the Cognito sign-in framing and the admin-email prerequisite.
  - _Requirements: 8.1, 8.2, 8.3_

- [ ] 21. Update the diagrams
  - Edit `docs/architecture.drawio` and re-export `docs/architecture.png`; update the `alt` text, which names Cognito as the sign-in provider today.
  - _Requirements: 8.4_

- [ ] 22. Update the steering standards
  - Section 6.3 (security), section 4.2 (frontend authentication), section 8.2 (dependencies — `amazon-cognito-identity-js` is gone), and the section 5.1 key schema table.

- [ ] 23. Changelog entry
  - Under `Unreleased`, stating that this is a breaking change: Cognito-native accounts stop working and access derives from IDC membership and application assignment.
  - _Requirements: 8.5_
