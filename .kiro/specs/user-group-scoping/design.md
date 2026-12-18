# Design Document — User Group Scoping

## Overview

This feature adds a third data-visibility tier between "sees the whole organization" and "sees only my own numbers": a group administrator sees the usage of every member of the groups they administer.

It is deliberately small, because `.kiro/specs/idc-federated-authentication/` was built to receive it. That feature put the caller's resolved IDC group ids into the authorization context and concentrated the permission decision in one module, specifically so that this one inserts a branch rather than redesigning a contract. Nothing here changes the Lambda authorizer's contract with API Gateway, the session record's format, or any route declaration in `template.yaml`.

**Prerequisite:** `.kiro/specs/idc-federated-authentication/` must be implemented. This design reads its `CallerIdentity`, its `resolve_scope`, and its session record.

### The central decision: membership lives in IDC, roles live in KCA

A KCA group could have been a KCA object with its own member list. It is not, for the same reason the authentication feature exists: a second membership list is a second thing to provision, a second thing to deprovision, and a second thing to be wrong.

So a **KCA_Group is a binding, not a container**. It stores a slug, a display name, and the ids of one or two IDC groups:

- the **Member_Group**, whose IDC membership *is* the KCA group's membership;
- an optional **Admin_Group**, whose IDC membership determines who administers it.

Adding someone to `app1` means adding them to an IDC group. Making someone an administrator of `app1` means adding them to the other IDC group. KCA is never the place where that is recorded.

The alternative considered and rejected was a naming convention — `kca-app1` and `kca-app1-admins` discovered by prefix, with no registry at all. Rejected because it forces an organization to rename its existing groups to KCA's taste, and because a typo in a group name silently produces a group with no administrators rather than an error. An explicit binding costs one small DynamoDB item and lets an organization point KCA at the groups it already has.

### Two IDC groups per KCA group, not a role attribute

IDC has no concept of a role within a group, and its SAML/OAuth surface exposes no per-member attribute KCA could read. The only membership fact available is "is user X in group Y". Expressing "administrator of app1" therefore requires a second group. A deployment that does not want group administrators simply omits the Admin_Group, and the KCA group is then a visibility unit nobody can see across — which is a coherent state, not a broken one.

### Worked example

Given IDC groups `app1-developers` (Vinícius, Ricardo, +8) and `app1-leads` (Vinícius), and a KCA_Group:

```json
{ "slug": "app1", "displayName": "App 1", "memberGroupId": "<app1-developers>", "adminGroupId": "<app1-leads>" }
```

- **Vinícius** is in `app1-leads` → `scope = "group"`, `adminOf = ["app1"]`, Visible_Set = the ten `app1-developers` members. He sees the team's totals and each member's breakdown.
- **Ricardo** is in `app1-developers` only → `scope = "self"`, Visible_Set = `{Ricardo}`. Member_Group membership grants him nothing beyond what he already had (Requirement 2.3).
- Neither sees the `GLOBAL` aggregates, and neither sees `app2`.

## Architecture

### What changes

| Component | Change |
|---|---|
| `backend/auth/scope.py` | `resolve_scope` gains a `group` branch; `visible_user_ids` gains a `group` case |
| `backend/auth/groups.py` | **new** — the registry, Member_Set resolution, and the membership cache |
| `backend/session_authorizer.py` | puts `adminOf` into the authorization context alongside the existing fields |
| `backend/handlers/groups_handler.py` | **new** — the registry CRUD routes |
| Aggregate handlers | accept a Visible_Set and compute over it |
| `AnalyticsTable` | two new item types: the registry record and the Member_Set cache |
| Frontend | a group registry surface in Settings, a group selector in the dashboard |

### Scope resolution

```python
def resolve_scope(
    group_ids: Sequence[str],
    *,
    admin_group_id: str,
    group_registry: Mapping[str, GroupBinding] | None = None,
) -> ScopeDecision:
    """Map IDC group membership to a scope.

    Order is fixed and first-match (Requirement 2.1):
      1. admin_group_id present in group_ids          -> "global"
      2. any registry entry whose adminGroupId is in group_ids -> "group"
      3. otherwise                                     -> "self"

    Total by construction: every path returns a ScopeDecision and none
    raises, including for an empty registry, a None registry, an empty
    admin_group_id, or group ids referencing deleted IDC groups.
    """
```

The keyword-only `group_registry` defaults to `None`, so the authentication feature's call sites keep working unchanged and a deployment with no groups behaves exactly as before.

```python
@dataclass(frozen=True)
class ScopeDecision:
    scope: str                   # "global" | "group" | "self"
    admin_of: tuple[str, ...]    # KCA_Group slugs; non-empty iff scope == "group"
```

### Visible_Set

```python
def visible_user_ids(decision: ScopeDecision, user_id: str, *, member_sets: Mapping[str, frozenset[str]]) -> frozenset[str] | None:
    """The user ids a caller may read. None means 'all users'."""
```

- `global` → `None`
- `group` → the union of the Member_Sets of `admin_of`, plus `user_id`
- `self` → `{user_id}`

The caller's own id is always included, so a group administrator who is not a member of the group they administer still sees their own data (Requirement 2.4, Requirement 3.1).

### Where the Visible_Set is enforced

Two layers, and both are needed:

1. **Route gate** — `backend/handler.py` rejects a request for a user outside the Visible_Set with `403` before dispatching (Requirement 3.2). This covers the single-user routes.
2. **Query scoping** — the aggregate handlers receive the Visible_Set and filter at the data layer (Requirement 3.3). This covers the list and summary routes, where a `403` is the wrong answer and a narrowed result is the right one.

Requirement 3.4 — not leaking an organization-wide aggregate — is met structurally rather than by filtering: the `GLOBAL` partition is read only by routes gated to `scope = "global"`. A `group`-scope caller's totals are recomputed from the per-user `STATS#DAILY#` items of the Visible_Set, never derived by subtracting from a global figure. The cost is real: a group aggregate is a fan-out over the Member_Set instead of a single `GLOBAL` read.

> **Deliberately deferred:** precomputed `GROUP#{slug}` / `STATS#DAILY#{date}` aggregates written by the ETL. For a group of tens of members a per-request fan-out over `USER#{id}` partitions is a handful of parallel queries. Precomputation becomes worthwhile at hundreds of members, and it is additive — it changes the read path only. Not in this spec.

### Membership resolution

`ListGroupMembershipsForMember` answers "which groups is this user in" and is what the authorizer already calls, at sign-in, for the caller. That is the cheap direction.

A Member_Set needs the expensive direction — "who is in this group" — which is `identitystore:ListGroupMemberships`, paginated. Requirement 4.3 forbids that on the request path, so:

- Member_Sets are resolved **lazily and cached**, keyed `GROUPMEMBERS#{memberGroupId}` with a `resolvedAt` timestamp, mirroring the `UserNamesTable` cache pattern already in the codebase.
- The cache is stale after `GROUP_MEMBERS_TTL_SECONDS` (default 900, maximum 3600 per Requirement 4.2).
- A stale read triggers a refresh **after** serving, not before, so a request never waits on directory pagination.
- When no cached Member_Set exists at all and a refresh fails, the caller drops to `self` scope for that request (Requirement 4.4) — never to a wider set.
- The cache key is the IDC group id alone, with no account id and no role ARN, so it survives a single-account ↔ cross-account switch (Requirement 4.5), exactly as `.kiro/specs/cross-account-identity-center/design.md` requires of `UserNamesTable`.

IAM additions, in both namespaces as that service requires: `identitystore:ListGroupMemberships` + `sso-directory:ListGroupMembers` / `sso-directory:ListMembersInGroup`, and `identitystore:ListGroups` + `sso-directory:ListGroups` / `sso-directory:SearchGroups` for the registry UI's group picker.

**Nested groups are not supported by IDC for application assignment**, and `ListGroupMemberships` returns direct members only. A Member_Group that contains another group yields a Member_Set missing the nested members. Documented in `docs/deploy.md`; not worked around.

## Components and Interfaces

### `backend/auth/groups.py`

```python
@dataclass(frozen=True)
class GroupBinding:
    slug: str
    display_name: str
    member_group_id: str
    admin_group_id: str | None

def load_registry(*, dynamodb_resource=None) -> dict[str, GroupBinding]: ...
def resolve_member_set(member_group_id: str, *, identity_client=None, dynamodb_resource=None) -> frozenset[str]: ...
def invalidate_member_set(member_group_id: str, *, dynamodb_resource=None) -> None: ...
```

The registry is small and read on every authorizer invocation whose session is being created or refreshed — not per request, since the resolved `adminOf` is carried in the session and the authorization context.

### `backend/handlers/groups_handler.py`

| Route | Scope | Behaviour |
|---|---|---|
| `GET /api/groups` | `global` | List bindings with resolved member counts |
| `POST /api/groups` | `global` | Create; validates slug shape and uniqueness, and that each referenced IDC group exists via `DescribeGroup` |
| `PUT /api/groups/{slug}` | `global` | Update display name and bindings; same validation; invalidates the Member_Set cache |
| `DELETE /api/groups/{slug}` | `global` | Delete |
| `GET /api/idc-groups?q=` | `global` | Search IDC groups for the picker, via `ListGroups` |

A slug that fails `^[a-z0-9][a-z0-9-]{0,62}$`, a duplicate slug, or an unknown IDC group id all return `400` with a stable English `error` slug the frontend maps to a translation key.

### Data model

| Entity | PK | SK | Attributes |
|---|---|---|---|
| Group binding | `GROUP#{slug}` | `CONFIG` | `displayName`, `memberGroupId`, `adminGroupId`, `createdAt`, `createdBy` |
| Member set cache | `GROUPMEMBERS#{memberGroupId}` | `MEMBERS` | `userIds` (SS), `resolvedAt` |

An empty Member_Set cannot be stored in a DynamoDB string set, so an empty group is stored with `userIds` absent and `resolvedAt` present — the distinction between "resolved, empty" and "never resolved" is the presence of `resolvedAt` (Requirement 1.7, Requirement 4.6).

### Session and authorization context

The session record gains `adminOf` (SS). The authorization context gains `adminOf` as a comma-separated string, read and split the same way `groupIds` already is. No change to the authorizer's return shape, so Requirement 9.4 of the authentication spec holds.

A group administrator's privilege is revoked within `GROUP_REFRESH_SECONDS` of their IDC Admin_Group membership being removed, because the authorizer's staleness re-resolution recomputes the scope, not just the group ids (Requirement 2.6).

### Frontend

- **`GroupSettingsTab`** in `SettingsPage`, visible only to `scope === 'global'`, following the `GitSettingsPage` patterns: a Cloudscape table, a create/edit modal with an IDC group picker backed by `GET /api/idc-groups`, and the existing named-confirmation delete modal. Copy states that membership is managed in IAM Identity Center.
- **Group selector** in the dashboard header, rendered only when `me.adminOf.length > 1`, defaulting to the union.
- **Scope banner** naming the groups whose data is shown, so a `group`-scope caller is never left guessing whether a number is the organization's or their team's (Requirement 6.2).
- Navigation filtered by scope. The UI hides what the API already refuses; it is not the enforcement (Requirement 6.4).
- All strings via `t(key)`, present in both catalogs.

## Error Handling

| Condition | Response | Behaviour |
|---|---|---|
| Slug malformed or duplicate | `400` | No write |
| Referenced IDC group not found | `400` | No write |
| Member_Group deleted in IDC | — | Member_Set resolves empty; the group lists with 0 members and a warning in the UI |
| `ListGroupMemberships` fails, cache present | — | Stale Member_Set served, `warn` logged |
| `ListGroupMemberships` fails, no cache | — | Caller reduced to `self` for that request, `error` logged |
| User outside the Visible_Set requested | `403` | Business handler not invoked |

## Correctness Properties

1. **Scope resolution is total.** For every `(group_ids, admin_group_id, registry)` — including empty, `None`, and ids referencing absent groups — `resolve_scope` returns a `ScopeDecision` and does not raise.
2. **`admin_of` is consistent with `scope`.** `admin_of` is non-empty if and only if `scope == "group"`.
3. **No escalation through membership.** Membership of a Member_Group alone never yields a scope other than `self`.
4. **Visible_Set is bounded.** For `scope == "group"`, the Visible_Set is always a subset of the union of the administered Member_Sets plus the caller's own id.
5. **Aggregates match the Visible_Set.** For a `group`-scope caller, every total returned equals the sum over the Visible_Set, and never over all users.
6. **Precedence is stable.** A caller in both the KCA administrator group and some Admin_Group always resolves to `global`.

Properties 1–4 and 6 are Hypothesis tests at 100+ iterations; Property 5 is an integration test over a mocked table.

## Rejected Alternatives

**Naming convention instead of a registry.** Discussed under "The central decision": forces renaming existing IDC groups, and turns a typo into silent misconfiguration.

**Group membership stored in KCA.** Reintroduces the second membership list that the move off Cognito exists to eliminate.

**A `role` attribute on a membership record.** IDC exposes no per-member attribute KCA can read; the only available fact is group membership, so a second group is the only way to express a role.

**Precomputed group aggregates in the ETL.** Deferred, not rejected — additive to the read path, and unnecessary at the group sizes this feature targets.
