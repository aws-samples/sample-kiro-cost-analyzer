"""Authorization scope — the single place a visibility decision is made.

A caller's *scope* is the breadth of usage data they may read. This module
defines two values:

- ``global`` -- every user's data. Granted only to members of the configured
  Identity Center administrator group.
- ``self``   -- the caller's own data and nothing else. The default.

Every route gate in ``backend/handler.py`` goes through this module rather
than comparing group names inline, so that adding a third scope is a change
here and nowhere else. ``.kiro/specs/user-group-scoping/`` adds ``group``
between the two by extending ``resolve_scope`` and ``visible_user_ids``; it
does not change the authorizer's contract, the session record, or any route
declaration.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

SCOPE_GLOBAL = "global"
SCOPE_SELF = "self"

#: Every scope this module can return. A caller's scope is always a member.
ALL_SCOPES = frozenset({SCOPE_GLOBAL, SCOPE_SELF})


@dataclass(frozen=True)
class CallerIdentity:
    """The authenticated caller, as resolved by the Lambda authorizer.

    Attributes:
        user_id: The Identity Center user UUID. This is the same value used as
            the ``USER#{userId}`` partition key in AnalyticsTable and as the
            ``userId`` key of UserNamesTable -- there is no translation step.
        display_name: Human-readable name, best effort. May be empty.
        group_ids: Identity Center group ids the caller belongs to.
        scope: One of ``ALL_SCOPES``.
    """

    user_id: str
    display_name: str = ""
    group_ids: tuple[str, ...] = field(default_factory=tuple)
    scope: str = SCOPE_SELF

    @property
    def is_global(self) -> bool:
        """True when this caller may read every user's data."""
        return self.scope == SCOPE_GLOBAL


def admin_group_id() -> str:
    """Return the configured Identity Center administrator group id.

    Returns an empty string when unset, which makes ``resolve_scope`` return
    ``self`` for everyone -- a deployment nobody can administer, which the
    template parameter's pattern is meant to prevent at deploy time.
    """
    return os.environ.get("ADMIN_GROUP_ID", "").strip()


def resolve_scope(group_ids, *, admin_group: str | None = None) -> str:
    """Map Identity Center group membership to a scope.

    Total by construction: every input returns a member of ``ALL_SCOPES`` and
    none raises. In particular an empty ``admin_group``, a ``None``
    ``group_ids``, or group ids referencing groups deleted in IDC all yield
    ``self`` -- never ``global``. Requirement 6.6 of the spec: unresolvable
    membership degrades to the narrow scope, never to the wide one.

    Args:
        group_ids: Iterable of Identity Center group ids, or None.
        admin_group: The administrator group id. Defaults to the configured
            value; pass explicitly in tests.

    Returns:
        ``global`` if and only if *admin_group* is non-empty and present in
        *group_ids*; ``self`` otherwise.
    """
    admin = (admin_group if admin_group is not None else admin_group_id()) or ""
    admin = admin.strip()
    if not admin:
        return SCOPE_SELF
    if not group_ids:
        return SCOPE_SELF
    for gid in group_ids:
        if isinstance(gid, str) and gid.strip() == admin:
            return SCOPE_GLOBAL
    return SCOPE_SELF


def visible_user_ids(scope: str, user_id: str) -> set[str] | None:
    """The set of user ids a caller may read.

    Args:
        scope: One of ``ALL_SCOPES``. An unrecognised value is treated as
            ``self``, so a bug upstream narrows access rather than widening it.
        user_id: The caller's Identity Center user id.

    Returns:
        ``None`` when the caller may read every user (``global``), otherwise
        the explicit set of readable user ids.
    """
    if scope == SCOPE_GLOBAL:
        return None
    return {user_id} if user_id else set()


def may_read_user(identity: CallerIdentity, target_user_id: str) -> bool:
    """Whether *identity* may read *target_user_id*'s data.

    Args:
        identity: The authenticated caller.
        target_user_id: The user id being requested.

    Returns:
        True when the target is inside the caller's visible set.
    """
    visible = visible_user_ids(identity.scope, identity.user_id)
    if visible is None:
        return True
    return target_user_id in visible
