"""API Gateway Lambda authorizer over the KCA session cookie.

Replaces the Cognito authorizer. The browser holds no Cognito token -- it
holds an opaque session id in an ``HttpOnly`` cookie -- so the gate has to be
a function that can read the session record.

Two decisions worth knowing about:

**Deny, never allow-with-empty-context.** An unparseable cookie, an absent
session, an expired session or a failed directory call all return Deny. An
allow carrying no identity would reach ``backend/handler.py`` as a caller with
an empty userId, which the self-scope path would then happily serve.

**The returned policy is API-wide, not per-method.** API Gateway caches an
authorizer result across routes keyed by the identity source, so a
method-specific resource ARN would be wrong the moment it is reused. The
authorization that matters is the ``scope`` in the context, which
``backend/handler.py`` re-evaluates on every single request.
"""

from __future__ import annotations

from auth import identity as identity_mod
from auth import scope as scope_mod
from auth import session as session_mod

try:
    from shared.structured_logger import StructuredLogger
except ImportError:  # pragma: no cover
    from layers.shared.shared.structured_logger import StructuredLogger


def _api_wide_resource(method_arn: str) -> str:
    """Widen a method ARN to cover every method and path of the same stage.

    ``arn:aws:execute-api:region:acct:apiId/stage/GET/api/usage``
    becomes
    ``arn:aws:execute-api:region:acct:apiId/stage/*/*``
    """
    parts = method_arn.split("/")
    if len(parts) >= 2:
        return "/".join(parts[:2]) + "/*/*"
    return method_arn


def _deny(method_arn: str) -> dict:
    return {
        "principalId": "anonymous",
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [{
                "Action": "execute-api:Invoke",
                "Effect": "Deny",
                "Resource": method_arn or "*",
            }],
        },
    }


def _allow(record: session_mod.SessionRecord, method_arn: str) -> dict:
    # API Gateway flattens the authorizer context to strings, so the group list
    # travels comma-separated and backend/handler.py splits it on read -- the
    # same shape the Cognito authorizer used for cognito:groups.
    return {
        "principalId": record.user_id,
        "policyDocument": {
            "Version": "2012-10-17",
            "Statement": [{
                "Action": "execute-api:Invoke",
                "Effect": "Allow",
                "Resource": _api_wide_resource(method_arn),
            }],
        },
        "context": {
            "userId": record.user_id,
            "displayName": record.display_name or "",
            "scope": record.scope,
            "groupIds": ",".join(record.group_ids),
            "csrfToken": record.csrf_token or "",
            "sessionId": record.session_id,
        },
    }


def _cookie_header(event: dict) -> str:
    """Read the Cookie header case-insensitively.

    API Gateway REST preserves the client's casing, and browsers send
    ``Cookie`` while some proxies normalise to lowercase.
    """
    headers = event.get("headers") or {}
    for name, value in headers.items():
        if name and name.lower() == "cookie":
            return value or ""
    return ""


def lambda_handler(event: dict, context) -> dict:  # noqa: ARG001
    """Authorize an API Gateway request from the session cookie.

    Args:
        event: API Gateway REQUEST authorizer event.
        context: Lambda context (unused).

    Returns:
        An IAM policy document, with an identity context on allow.
    """
    method_arn = event.get("methodArn", "")
    correlation_id = (event.get("requestContext") or {}).get("requestId", "")
    logger = StructuredLogger("session-authorizer", correlation_id)

    cookies = session_mod.parse_cookies(_cookie_header(event))
    session_id = cookies.get(session_mod.SESSION_COOKIE, "")
    if not session_id:
        logger.info("Denied: no session cookie")
        return _deny(method_arn)

    record = session_mod.read_session(session_id)
    if record is None or not record.user_id:
        logger.info(
            "Denied: session absent or expired",
            session=session_mod.session_fingerprint(session_id),
        )
        return _deny(method_arn)

    if record.groups_are_stale:
        group_ids = identity_mod.resolve_group_ids(
            record.user_id, correlation_id=correlation_id,
        )
        if group_ids:
            new_scope = scope_mod.resolve_scope(group_ids)
            session_mod.touch_groups(session_id, group_ids, new_scope)
            record = session_mod.SessionRecord(
                session_id=record.session_id,
                user_id=record.user_id,
                display_name=record.display_name,
                group_ids=group_ids,
                scope=new_scope,
                csrf_token=record.csrf_token,
                groups_resolved_at=record.groups_resolved_at,
                expires_at=record.expires_at,
            )
        else:
            # Availability over freshness: a bad minute in the directory must
            # not sign everyone out. The stale copy is served and logged.
            logger.warning(
                "Group refresh returned nothing; serving stale membership",
                session=session_mod.session_fingerprint(session_id),
            )

    logger.info(
        "Allowed",
        session=session_mod.session_fingerprint(session_id),
        scope=record.scope,
    )
    return _allow(record, method_arn)


# Exposed for tests that need to assert the widening rule directly.
api_wide_resource = _api_wide_resource

__all__ = ["lambda_handler", "api_wide_resource"]
