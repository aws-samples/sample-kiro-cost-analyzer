"""Server-side session and OAuth transaction records.

The browser holds an opaque 256-bit identifier in an ``HttpOnly`` cookie; the
authority is the DynamoDB item this module reads and writes. That is what
makes sign-out actually invalidate a session, which a self-issued JWT cannot
do without a denylist -- at which point the denylist is the authority and the
JWT is redundant complexity.

Both record types live in AnalyticsTable, which already carries TTL-bearing
items (cached correlation analyses expire after 7 days).

    OAUTHSTATE#{state}    / STATE    -- codeVerifier, returnTo, TTL 10 min
    SESSION#{sessionId}   / SESSION  -- userId, groupIds, scope, TTL 8 h

The session id is never logged. Structured log lines carry a SHA-256 prefix
of it instead, which is enough to correlate requests and useless to an
attacker reading logs.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import time
from dataclasses import dataclass, field

import boto3

SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", "28800"))  # 8 h
STATE_TTL_SECONDS = int(os.environ.get("STATE_TTL_SECONDS", "600"))  # 10 min
GROUP_REFRESH_SECONDS = int(os.environ.get("GROUP_REFRESH_SECONDS", "900"))  # 15 min

SESSION_COOKIE = "kca_session"  # nosec B105 - cookie name, not a secret
CSRF_COOKIE = "kca_csrf"  # nosec B105 - cookie name, not a secret
CSRF_HEADER = "X-CSRF-Token"  # nosec B105 - header name, not a secret


def _table_name() -> str:
    return os.environ.get("ANALYTICS_TABLE", "").strip()


def _resource(dynamodb_resource=None):
    return dynamodb_resource or boto3.resource("dynamodb")


def new_session_id() -> str:
    """Generate an opaque session identifier (32 bytes, URL-safe)."""
    return secrets.token_urlsafe(32)


def new_csrf_token() -> str:
    """Generate a CSRF token for the double-submit check."""
    return secrets.token_urlsafe(24)


def session_fingerprint(session_id: str) -> str:
    """A log-safe, non-reversible prefix identifying a session.

    Args:
        session_id: The opaque session identifier.

    Returns:
        The first 12 hex characters of the SHA-256 digest, or an empty string.
    """
    if not session_id:
        return ""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class SessionRecord:
    """A live session.

    Attributes:
        session_id: The opaque identifier the cookie carries.
        user_id: Identity Center user UUID -- the data partition key.
        display_name: Human-readable name, best effort.
        group_ids: Identity Center group ids resolved at sign-in or refresh.
        scope: The caller's visibility scope.
        csrf_token: Expected value of the ``X-CSRF-Token`` header.
        groups_resolved_at: Epoch seconds when group_ids was last refreshed.
        expires_at: Epoch seconds when the session expires.
    """

    session_id: str
    user_id: str
    display_name: str = ""
    group_ids: tuple[str, ...] = field(default_factory=tuple)
    scope: str = "self"
    csrf_token: str = ""
    groups_resolved_at: int = 0
    expires_at: int = 0

    @property
    def groups_are_stale(self) -> bool:
        """True when the cached group membership should be re-resolved."""
        return (int(time.time()) - self.groups_resolved_at) > GROUP_REFRESH_SECONDS


def create_session(
    *,
    user_id: str,
    display_name: str,
    group_ids,
    scope: str,
    dynamodb_resource=None,
) -> SessionRecord:
    """Create and persist a session.

    Args:
        user_id: Identity Center user UUID.
        display_name: Human-readable name; may be empty.
        group_ids: Identity Center group ids.
        scope: The resolved visibility scope.
        dynamodb_resource: Optional boto3 resource, injected in tests.

    Returns:
        The persisted SessionRecord, including its new id and CSRF token.
    """
    now = int(time.time())
    record = SessionRecord(
        session_id=new_session_id(),
        user_id=user_id,
        display_name=display_name or "",
        group_ids=tuple(group_ids or ()),
        scope=scope,
        csrf_token=new_csrf_token(),
        groups_resolved_at=now,
        expires_at=now + SESSION_TTL_SECONDS,
    )

    item = {
        "PK": f"SESSION#{record.session_id}",
        "SK": "SESSION",
        "userId": record.user_id,
        "displayName": record.display_name,
        "scope": record.scope,
        "csrfToken": record.csrf_token,
        "groupsResolvedAt": record.groups_resolved_at,
        "createdAt": now,
        "TTL": record.expires_at,
    }
    # DynamoDB rejects an empty string set, so the attribute is simply absent
    # for a user in no groups. Absence means "resolved, empty"; the presence of
    # groupsResolvedAt is what distinguishes it from "never resolved".
    if record.group_ids:
        item["groupIds"] = set(record.group_ids)

    _resource(dynamodb_resource).Table(_table_name()).put_item(Item=item)
    return record


def read_session(session_id: str, *, dynamodb_resource=None) -> SessionRecord | None:
    """Read a live session by id.

    Args:
        session_id: The opaque identifier from the cookie.
        dynamodb_resource: Optional boto3 resource, injected in tests.

    Returns:
        The SessionRecord, or None when it is absent or expired. DynamoDB's
        TTL deletion is eventual, so expiry is also checked here rather than
        trusted to the table.
    """
    if not session_id or not _table_name():
        return None
    try:
        response = _resource(dynamodb_resource).Table(_table_name()).get_item(
            Key={"PK": f"SESSION#{session_id}", "SK": "SESSION"},
        )
    except Exception:  # noqa: BLE001 - an unreadable session is no session
        return None

    item = response.get("Item")
    if not item:
        return None

    expires_at = int(item.get("TTL", 0) or 0)
    if expires_at and expires_at <= int(time.time()):
        return None

    raw_groups = item.get("groupIds") or set()
    return SessionRecord(
        session_id=session_id,
        user_id=item.get("userId", ""),
        display_name=item.get("displayName", "") or "",
        group_ids=tuple(sorted(raw_groups)),
        scope=item.get("scope", "self") or "self",
        csrf_token=item.get("csrfToken", "") or "",
        groups_resolved_at=int(item.get("groupsResolvedAt", 0) or 0),
        expires_at=expires_at,
    )


def touch_groups(
    session_id: str,
    group_ids,
    scope: str,
    *,
    dynamodb_resource=None,
) -> None:
    """Write refreshed group membership and scope back onto a session.

    Called by the authorizer when the cached copy has gone stale, so that an
    administrator whose group membership was revoked loses the wider scope
    within the refresh window rather than at session expiry.
    """
    if not session_id or not _table_name():
        return
    now = int(time.time())
    table = _resource(dynamodb_resource).Table(_table_name())
    key = {"PK": f"SESSION#{session_id}", "SK": "SESSION"}
    groups = tuple(group_ids or ())
    try:
        if groups:
            table.update_item(
                Key=key,
                UpdateExpression="SET groupIds = :g, #s = :sc, groupsResolvedAt = :t",
                ExpressionAttributeNames={"#s": "scope"},
                ExpressionAttributeValues={":g": set(groups), ":sc": scope, ":t": now},
            )
        else:
            table.update_item(
                Key=key,
                UpdateExpression="REMOVE groupIds SET #s = :sc, groupsResolvedAt = :t",
                ExpressionAttributeNames={"#s": "scope"},
                ExpressionAttributeValues={":sc": scope, ":t": now},
            )
    except Exception:  # noqa: BLE001 - a failed refresh serves the stale copy
        return


def delete_session(session_id: str, *, dynamodb_resource=None) -> None:
    """Invalidate a session server-side. Idempotent."""
    if not session_id or not _table_name():
        return
    try:
        _resource(dynamodb_resource).Table(_table_name()).delete_item(
            Key={"PK": f"SESSION#{session_id}", "SK": "SESSION"},
        )
    except Exception:  # noqa: BLE001
        return


def put_state(state: str, code_verifier: str, return_to: str, *, dynamodb_resource=None) -> None:
    """Persist an in-flight OAuth transaction.

    The PKCE verifier stays server-side for the whole flow; only the challenge
    ever travels through the browser.
    """
    now = int(time.time())
    _resource(dynamodb_resource).Table(_table_name()).put_item(
        Item={
            "PK": f"OAUTHSTATE#{state}",
            "SK": "STATE",
            "codeVerifier": code_verifier,
            "returnTo": return_to or "/",
            "createdAt": now,
            "TTL": now + STATE_TTL_SECONDS,
        },
    )


def consume_state(state: str, *, dynamodb_resource=None) -> dict | None:
    """Atomically consume an OAuth transaction, exactly once.

    The conditional delete is what makes ``state`` single-use: a replayed
    callback fails the condition and is rejected before any token exchange
    happens. Returns the record so the caller gets the PKCE verifier.

    Args:
        state: The ``state`` value echoed back by the identity provider.
        dynamodb_resource: Optional boto3 resource, injected in tests.

    Returns:
        The consumed record, or None when the state is unknown, already
        consumed, or expired.
    """
    if not state or not _table_name():
        return None
    try:
        response = _resource(dynamodb_resource).Table(_table_name()).delete_item(
            Key={"PK": f"OAUTHSTATE#{state}", "SK": "STATE"},
            ConditionExpression="attribute_exists(PK)",
            ReturnValues="ALL_OLD",
        )
    except Exception:  # noqa: BLE001 - ConditionalCheckFailed means replayed
        return None

    item = response.get("Attributes")
    if not item:
        return None

    expires_at = int(item.get("TTL", 0) or 0)
    if expires_at and expires_at <= int(time.time()):
        return None
    return {
        "codeVerifier": item.get("codeVerifier", ""),
        "returnTo": item.get("returnTo", "/") or "/",
    }


def parse_cookies(header_value: str) -> dict[str, str]:
    """Parse a ``Cookie`` request header into a mapping.

    Tolerant by design: a malformed header yields whatever pairs could be
    read rather than raising, and the authorizer denies when the session
    cookie is not among them.

    Args:
        header_value: Raw ``Cookie`` header, possibly empty or malformed.

    Returns:
        Cookie name to value. Values are not URL-decoded; the tokens this
        application sets are URL-safe by construction.
    """
    cookies: dict[str, str] = {}
    if not header_value:
        return cookies
    for part in header_value.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            cookies[name.strip()] = value.strip()
    return cookies
