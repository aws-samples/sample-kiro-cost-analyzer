# Implementation Plan — User Group Scoping

Tasks marked `*` are optional for a fast MVP. Tasks reference the requirements they implement.

**Prerequisite:** `.kiro/specs/idc-federated-authentication/` is implemented and deployed. This plan assumes `CallerIdentity`, `resolve_scope`, the session record, and the authorization context already exist.

---

## Phase 1 — The registry

- [ ] 1. Implement `backend/auth/groups.py` — registry read and write
  - `GroupBinding` dataclass; `load_registry()` returning `{slug: GroupBinding}` from `GROUP#{slug}` / `CONFIG` items.
  - Slug validation against `^[a-z0-9][a-z0-9-]{0,62}$`, uniqueness on write.
  - boto3 resources injected as optional parameters, per section 4.1 of the development standards.
  - _Requirements: 1.1, 1.2, 1.5, 1.6_

- [ ] 2. Implement Member_Set resolution and caching
  - `resolve_member_set(member_group_id)` reading `GROUPMEMBERS#{memberGroupId}` / `MEMBERS`, refreshing via paginated `identitystore:ListGroupMemberships` when `resolvedAt` is older than `GROUP_MEMBERS_TTL_SECONDS`.
  - Refresh **after** serving a stale set, never before, so no request waits on pagination.
  - Distinguish "resolved, empty" from "never resolved" by the presence of `resolvedAt`; an empty set stores no `userIds` attribute.
  - No cached set and a failed refresh reduces the caller to `self` for that request.
  - Cache key is the IDC group id alone — no account id, no role ARN.
  - Resolve the identity store client through the shared `get_identity_store_client`, so the cross-account path is inherited rather than reimplemented.
  - `invalidate_member_set(member_group_id)` for use after a binding update.
  - _Requirements: 1.7, 4.1, 4.2, 4.3, 4.4, 4.5, 4.6_

- [ ] 2.1* Member_Set cache tests
  - Fresh hit, stale hit with successful refresh, stale hit with failed refresh, cold miss with failed refresh, empty group, group deleted in IDC.
  - A moto-mocked table and an injected identity store client, following `tests/test_user_name_resolver.py`.

---

## Phase 2 — Scope and visibility

- [ ] 3. Extend `resolve_scope` with the `group` branch
  - Add the keyword-only `group_registry` parameter defaulting to `None`, so existing call sites and group-less deployments are unchanged.
  - Return `ScopeDecision(scope, admin_of)`; first-match order `global` → `group` → `self`.
  - _Requirements: 2.1, 2.2, 2.3, 2.4, 2.5_

- [ ] 3.1 Property tests for scope resolution
  - Hypothesis, 100+ iterations: Property 1 (totality), Property 2 (`admin_of` consistent with `scope`), Property 3 (no escalation through Member_Group membership), Property 6 (precedence stable).
  - _Requirements: 7.4_

- [ ] 4. Extend `visible_user_ids` with the `group` case
  - Union of the administered Member_Sets plus the caller's own id; `None` only for `global`; `{user_id}` for `self`.
  - _Requirements: 3.1, 2.4_

- [ ] 4.1 Property test for the Visible_Set
  - Property 4, 100+ iterations: for `scope == "group"` the Visible_Set is always a subset of the union of the administered Member_Sets plus the caller's own id.
  - _Requirements: 7.5_

- [ ] 5. Carry `adminOf` through the session and the authorization context
  - `backend/auth/session.py`: store `adminOf` on the session record.
  - `backend/session_authorizer.py`: emit `adminOf` as a comma-separated context value; recompute the **scope**, not only the group ids, during staleness re-resolution, so an Admin_Group revocation takes effect within the refresh window.
  - No change to the authorizer's return shape.
  - _Requirements: 2.6_

---

## Phase 3 — Enforcement

- [ ] 6. Gate the single-user routes on the Visible_Set
  - In `backend/handler.py`, replace the `scope == "global"` or self comparison at `GET /api/usage/{userId}/details` and `GET /api/productivity/{userId}/correlation` with a Visible_Set membership test; `403` before dispatch.
  - Keep the configuration, group-registry and Git routes restricted to `global`.
  - _Requirements: 3.2, 3.6_

- [ ] 7. Scope the list and aggregate handlers
  - Pass the Visible_Set into `usage_handler`, `plan_utilization_handler`, `recommendation_handler` and the engagement handler; compute every total, average, count and percentage over it.
  - Read the `GLOBAL` partition only on `global`-scope routes. A `group`-scope caller's totals are recomputed from the per-user `STATS#DAILY#` items of the Visible_Set — never derived from a global figure.
  - Open `GET /api/usage/engagement`, `GET /api/usage/account` and `GET /api/usage/export` to `group` scope with a narrowed result, rather than keeping them `global`-only.
  - _Requirements: 3.3, 3.4, 3.5_

- [ ] 7.1 Aggregate scoping tests
  - Property 5: a `group`-scope caller's totals equal the sum over the Visible_Set and not over all users.
  - A caller administering two groups sees the union by default and either group when selected.
  - A user in no group and not a global administrator sees exactly their own data — byte-identical to the pre-feature response.
  - _Requirements: 7.7, 3.7_

- [ ] 7.2 Route gating tests
  - A `group`-scope caller receives `403` on every `global`-only route and the business handler is not invoked.
  - _Requirements: 7.6_

---

## Phase 4 — Registry API

- [ ] 8. Implement `backend/handlers/groups_handler.py`
  - `GET|POST /api/groups`, `PUT|DELETE /api/groups/{slug}`, all `global`-only.
  - Validate each referenced IDC group with `identitystore:DescribeGroup` and reject an unknown id with `400`.
  - Invalidate the Member_Set cache on update.
  - Resolved member counts on list.
  - _Requirements: 1.3, 1.4, 1.5, 3.6_

- [ ] 9. Implement `GET /api/idc-groups`
  - Search IDC groups via `identitystore:ListGroups` for the registry picker; `global`-only.
  - _Requirements: 5.3_

- [ ] 9.1 Registry handler tests
  - Create, list, update, delete; malformed slug; duplicate slug; unknown IDC group id; same group as both Member_Group and Admin_Group; binding with no Admin_Group.
  - English-only response assertion over the new handlers.
  - _Requirements: 1.5, 1.6_

- [ ] 10. Wire the routes and permissions in `template.yaml`
  - Add the five API events; add `identitystore:ListGroupMemberships`, `identitystore:ListGroups`, `identitystore:DescribeGroup` **and** the paired `sso-directory:ListGroupMembers`, `sso-directory:ListMembersInGroup`, `sso-directory:ListGroups`, `sso-directory:SearchGroups`, `sso-directory:DescribeGroup`, `sso-directory:DescribeGroups` — each identity store operation needs actions from both namespaces.
  - Add `GROUP_MEMBERS_TTL_SECONDS` to the backend and authorizer environments.
  - _Requirements: 4.1, 7.2_

- [ ] 11. Extend `identity-store-role.yaml` for the cross-account topology
  - Add only the new read actions, in both namespaces; no write action against IDC.
  - Update `tests/test_identity_store_role_template.py`, keeping the no-write-action assertion.
  - _Requirements: 4.1_

**Checkpoint:** create a KCA group in a scratch deployment and verify, with three real IDC users, that the group administrator sees the group, a plain member sees only themselves, and a non-member sees nothing of the group.

---

## Phase 5 — Frontend

- [ ] 12. Build the group registry surface in Settings
  - A Cloudscape table of bindings with slug, display name, resolved member count and whether an Admin_Group is set; visible only to `scope === 'global'`.
  - Create/edit modal with an IDC group picker backed by `GET /api/idc-groups`, not a free-text UUID field.
  - Delete modal requiring the group name to be typed, following the existing `GitSettingsPage` confirmation pattern.
  - Copy stating that membership is managed in IAM Identity Center, not in KCA.
  - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5_

- [ ] 13. Add the group view to the dashboard
  - Render the existing components over whatever the API returns for a `group`-scope caller.
  - A scope banner naming the groups whose data is shown.
  - A group selector when `adminOf.length > 1`, defaulting to the union.
  - Filter the navigation by scope.
  - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5_

- [ ] 14. Translations
  - Add every new key to `en.json` and `pt-BR.json`, alphabetically sorted; `npm run build` must pass the parity check.
  - _Requirements: 5.6_

- [ ] 14.1* Frontend tests
  - Registry CRUD against a mocked API; the selector appearing only for multiple administered groups; the navigation filtered for a `group`-scope caller.
  - pt-BR snapshot for the new surface.

---

## Phase 6 — Documentation

- [ ] 15. Document the model
  - `docs/architecture.md`: the three scopes, the Visible_Set rule, the two new key-schema rows, and that membership is authoritative in IDC.
  - `docs/security.md`: the scope table and the fan-out-not-subtraction rule for group aggregates.
  - `docs/deploy.md`: how to create a KCA group, the IDC permissions required in both namespaces, and the nested-group limitation.
  - Section 5.1 of `.kiro/steering/development-standards.md`: the two new item types.
  - _Requirements: 7.1, 7.2, 7.3_

- [ ] 16. Changelog entry
  - Under `Unreleased`, describing the new tier and that it is additive — a deployment with no KCA groups behaves exactly as before.
