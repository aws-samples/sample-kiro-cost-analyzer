# Requirements Document — User Group Scoping

## Introduction

This feature adds a third data-visibility tier to Kiro Cost Analyzer, between "sees everything" and "sees only my own numbers": a **group administrator** sees the usage data of every member of the groups they administer, and nothing else.

The motivating case: an organization runs several product teams on Kiro. `app1` has ten developers. Vinícius leads `app1` and needs its aggregate cost and per-member breakdown to manage the team's spend. Ricardo is an `app1` developer: he sees his own metrics and nothing more. Neither of them is a KCA global administrator, and neither should need to be — today, answering "what is app1 spending?" requires granting someone global visibility over the whole organization's data.

Group membership is **not** a KCA concept. It is IAM Identity Center group membership, read at authentication time. KCA stores only the mapping that says which IDC group plays which role for KCA, so that the authority over "who is in app1" stays in the same directory that answers "who is this person" and "whose Kiro usage is this". This spec depends on `.kiro/specs/idc-federated-authentication/`, which establishes IDC as the identity provider and a scope-based authorization context.

## Glossary

- **KCA_Group** — a unit of data visibility in KCA, identified by a slug (for example `app1`). Not a directory object: a KCA_Group is a record that binds a slug to one or two IDC groups.
- **Member_Group** — the IDC group whose members are the members of a KCA_Group. Authoritative for membership.
- **Admin_Group** — the IDC group whose members administer a KCA_Group. Optional; a KCA_Group with no Admin_Group has members but no group administrator.
- **Group_Admin** — a caller who is a member of some KCA_Group's Admin_Group.
- **Group_Member** — a caller who is a member of some KCA_Group's Member_Group and is not that group's Group_Admin.
- **Member_Set** — the set of IDC user UUIDs resolved from a KCA_Group's Member_Group.
- **Scope** — the breadth of data a caller may read, as introduced by `.kiro/specs/idc-federated-authentication/`. This feature adds `group` to the existing `global` and `self`.
- **Visible_Set** — the set of IDC user UUIDs whose data a given caller may read on a given request.

## Requirements

### Requirement 1: Group registry

**User Story:** As a KCA global administrator, I want to declare that a KCA group named `app1` is backed by specific Identity Center groups, so that visibility follows the directory instead of a second membership list I have to maintain.

#### Acceptance Criteria

1. THE system SHALL store a KCA_Group as a record binding a slug, a display name, a Member_Group identity store group ID, and an optional Admin_Group identity store group ID.
2. THE system SHALL NOT store the membership of a KCA_Group; membership SHALL be resolved from IDC at authentication time.
3. A global administrator SHALL be able to create, list, update, and delete KCA_Group records.
4. WHEN a global administrator creates or updates a KCA_Group THEN the system SHALL verify that each referenced identity store group ID exists, and SHALL reject the write with a `400` when it does not.
5. THE system SHALL reject a KCA_Group whose slug is not unique, and SHALL reject a slug that does not match `^[a-z0-9][a-z0-9-]{0,62}$`.
6. THE system SHALL permit the same IDC group to back more than one KCA_Group, and SHALL permit a KCA_Group whose Member_Group and Admin_Group are the same IDC group.
7. WHEN a KCA_Group's Member_Group no longer exists in IDC THEN resolution SHALL yield an empty Member_Set and SHALL NOT fail the caller's request.

### Requirement 2: Scope resolution

**User Story:** As Ricardo, a developer in `app1` who does not administer it, I want to see only my own metrics, so that group membership alone grants me nothing extra.

#### Acceptance Criteria

1. THE system SHALL resolve a caller's scope by the first matching rule, in order: IF the caller is a member of the KCA administrator group THEN `global`; ELSE IF the caller is a member of at least one KCA_Group's Admin_Group THEN `group`; ELSE `self`.
2. WHEN a caller's scope is `group` THEN the Authorization_Context SHALL carry the set of KCA_Group slugs that caller administers, and that set SHALL be non-empty.
3. THE system SHALL NOT grant any additional visibility on the basis of Member_Group membership alone.
4. WHEN a caller administers a KCA_Group and is not a member of its Member_Group THEN that caller SHALL still have `group` scope over it.
5. THE scope resolution SHALL be a total function: for every combination of group memberships and registry contents it SHALL return exactly one scope value and SHALL NOT raise.
6. WHEN a caller's Admin_Group membership is revoked in IDC THEN the caller SHALL lose `group` scope no later than the expiry of their current session.

### Requirement 3: Data visibility

**User Story:** As Vinícius, the administrator of `app1`, I want to see the usage of every `app1` member, so that I can manage my team's Kiro spend without being able to see other teams.

#### Acceptance Criteria

1. THE system SHALL compute a Visible_Set per request as: the caller's own IDC user UUID for `self` scope; the union of the Member_Sets of the KCA_Groups the caller administers, plus the caller's own UUID, for `group` scope; and every user for `global` scope.
2. WHEN a caller requests a user-scoped resource for a user outside their Visible_Set THEN the system SHALL return `403` and SHALL NOT invoke the business handler.
3. WHEN a caller with `group` scope requests a list or aggregate resource THEN the response SHALL include only users within the Visible_Set, and every total, average, count, and percentage SHALL be computed over the Visible_Set alone.
4. THE system SHALL NOT expose an organization-wide aggregate to a `group`-scope caller, and SHALL NOT allow a `group`-scope caller to infer one from the difference between an exposed aggregate and their own share.
5. WHEN a `group`-scope caller administers more than one KCA_Group THEN they SHALL be able to select which group's data to view, and the default view SHALL be the union of all groups they administer.
6. THE administrative routes that configure the deployment, manage the group registry, or manage Git integration SHALL remain restricted to `global` scope.
7. WHEN a user belongs to no KCA_Group and is not a global administrator THEN their visibility SHALL be exactly their own data, identical to the behaviour before this feature.

### Requirement 4: Membership resolution and freshness

**User Story:** As a KCA global administrator, I want membership changes made in Identity Center to take effect in KCA without my touching KCA, so that there is one place to grant and revoke access.

#### Acceptance Criteria

1. THE system SHALL resolve a Member_Set through the identity store API, using the same credential path as the existing IDC reads, including the cross-account assumed role when configured.
2. THE system SHALL cache a resolved Member_Set, and a cached Member_Set SHALL be considered stale after a configurable interval whose default SHALL NOT exceed one hour.
3. THE system SHALL NOT place an unbounded identity store call on the hot request path; a request SHALL resolve membership from cache or from the caller's session, not by paginating the directory per request.
4. WHEN a Member_Set resolution fails THEN the system SHALL serve the last known Member_Set if it is available, and SHALL otherwise reduce the caller to `self` scope rather than failing open.
5. THE Member_Set cache SHALL be keyed such that it survives a change between the single-account and cross-account IDC topologies.
6. THE system SHALL tolerate a Member_Group containing users who have no KCA usage data, and SHALL tolerate a KCA_Group whose Member_Set is empty.

### Requirement 5: Group registry administration UI

**User Story:** As a KCA global administrator, I want to manage KCA groups from the Settings area, so that I do not have to call the API by hand.

#### Acceptance Criteria

1. THE Settings area SHALL present a group registry surface, visible only to `global` scope callers.
2. THE surface SHALL list each KCA_Group with its slug, display name, the resolved member count, and whether it has an Admin_Group.
3. WHEN a global administrator creates or edits a KCA_Group THEN the surface SHALL let them pick the backing IDC groups from a searchable list rather than typing a group UUID.
4. WHEN a global administrator deletes a KCA_Group THEN the surface SHALL require an explicit confirmation naming the group, consistent with the existing delete-confirmation pattern.
5. THE surface SHALL state plainly that membership is managed in IAM Identity Center and not in KCA.
6. ALL user-facing strings SHALL resolve through `t(key)` and SHALL exist in both `en.json` and `pt-BR.json`.

### Requirement 6: Group view in the dashboard

**User Story:** As Vinícius, I want the dashboard to show me `app1` as a unit, so that I can read the team's consumption the way a global administrator reads the organization's.

#### Acceptance Criteria

1. WHEN a `group`-scope caller opens the dashboard THEN it SHALL present the usage of their Visible_Set, using the same components the global view uses.
2. THE dashboard SHALL make the active scope explicit, naming the group or groups whose data is shown.
3. WHEN a `group`-scope caller administers more than one KCA_Group THEN the dashboard SHALL offer a group selector.
4. THE frontend SHALL NOT decide visibility; it SHALL render what the API returns, and a `group`-scope caller requesting a view they may not see SHALL be refused by the API, not only hidden by the UI.
5. THE navigation SHALL show a `group`-scope caller only the routes their scope permits.

### Requirement 7: Documentation and testing

**User Story:** As a contributor, I want the group model documented and its boundaries tested, so that a change to scope resolution cannot silently widen visibility.

#### Acceptance Criteria

1. `docs/architecture.md` and `docs/security.md` SHALL document the three scopes, the Visible_Set rule, and the fact that membership is authoritative in IDC.
2. `docs/deploy.md` SHALL document how to create a KCA_Group and what IDC permissions the deployment requires to read group membership.
3. THE DynamoDB key schema table in the steering standards and in `docs/architecture.md` SHALL be updated with the group registry item.
4. THE scope-resolution function SHALL be covered by a property-based test asserting that it is total and that `self` is the result for every caller with no administrator membership, with at least 100 iterations.
5. THE Visible_Set computation SHALL be covered by a property-based test asserting that a `group`-scope caller's Visible_Set is always a subset of the union of their administered Member_Sets plus their own UUID, with at least 100 iterations.
6. THE route tests SHALL assert that a `group`-scope caller receives `403` on every `global`-only route and that the business handler is not invoked.
7. THE aggregate handlers SHALL be covered by tests asserting that a `group`-scope caller's totals equal the sum over the Visible_Set and not over all users.
