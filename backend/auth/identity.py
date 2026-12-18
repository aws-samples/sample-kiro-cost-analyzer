"""Resolve a federated sign-in to an IAM Identity Center identity.

Cognito authenticates the user against Identity Center over SAML and hands
back an ID token. That token carries the SAML subject (as
``identities[0].userId``) and the mapped email address -- but **not** the
Identity Center user UUID that every KCA data item is keyed by.

AWS does not document the format of ``${user:subject}``: it appears in the
list of mappable Identity Center attributes with no definition, and it cannot
be measured without creating the SAML application, which the API refuses
(``CreateApplication`` rejects the ``custom-saml`` provider -- console only).

So the subject is treated as an optimisation and the email address as the
contract:

1. If the subject already has the Identity Center id shape, use it.
2. Otherwise resolve the id from the email address via ``ListUsers``.
3. Cache the result in UserNamesTable, reusing the cache the ETL already
   populates rather than adding a second one.

If neither path resolves, sign-in fails loudly. Falling back to the Cognito
``sub`` would reproduce exactly the bug this feature exists to delete: a
session whose identity does not match any data partition, presented to the
user as a silently empty dashboard.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import boto3

try:
    from shared.idc_ids import is_idc_user_id
    from shared.structured_logger import StructuredLogger
except ImportError:  # pragma: no cover - exercised only outside Lambda
    from layers.shared.shared.idc_ids import is_idc_user_id
    from layers.shared.shared.structured_logger import StructuredLogger


class IdentityResolutionError(Exception):
    """Raised when a federated sign-in cannot be mapped to an IDC user id.

    Carries a stable machine-readable ``code`` the HTTP layer turns into a
    response slug; the frontend maps that slug to a translation key.
    """

    def __init__(self, message: str, code: str = "IdentityNotResolved") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ResolvedIdentity:
    """A federated caller mapped onto Identity Center.

    Attributes:
        user_id: The Identity Center user UUID.
        display_name: Human-readable name, best effort; may be empty.
        group_ids: Identity Center group ids the user belongs to.
    """

    user_id: str
    display_name: str
    group_ids: tuple[str, ...]


def _identity_store_id() -> str:
    return os.environ.get("IDENTITY_STORE_ID", "").strip()


def _user_names_table() -> str:
    return os.environ.get("USER_NAMES_TABLE", "").strip()


def _cached_user_id_for_email(email: str, dynamodb_client) -> str:
    """Look up a previously resolved email -> IDC user id mapping.

    The mapping is stored on the UserNamesTable item itself, under the
    ``email`` attribute, so no second table is needed. A scan would be wrong
    here (the table grows with the organization), so the lookup is by the
    dedicated ``EmailIndex`` GSI.
    """
    table_name = _user_names_table()
    if not table_name or not email:
        return ""
    try:
        response = dynamodb_client.query(
            TableName=table_name,
            IndexName="EmailIndex",
            KeyConditionExpression="email = :e",
            ExpressionAttributeValues={":e": {"S": email.lower()}},
            Limit=1,
        )
        items = response.get("Items", [])
        if items:
            return items[0].get("userId", {}).get("S", "")
    except Exception:  # noqa: BLE001 - cache miss must never break sign-in
        return ""
    return ""


def _cache_identity(user_id: str, email: str, display_name: str, user_name: str, dynamodb_client) -> None:
    """Record the email -> user id mapping and names on the UserNamesTable item.

    Uses ``SET`` with ``if_not_exists`` on the name fields so a cached value
    written by the ETL (which resolves names from IDC directly) is never
    overwritten by a weaker value from the sign-in path.
    """
    table_name = _user_names_table()
    if not table_name or not user_id:
        return
    try:
        dynamodb_client.update_item(
            TableName=table_name,
            Key={"userId": {"S": user_id}},
            UpdateExpression=(
                "SET email = :e, displayName = if_not_exists(displayName, :d), "
                "userName = if_not_exists(userName, :u)"
            ),
            ExpressionAttributeValues={
                ":e": {"S": email.lower()},
                ":d": {"S": display_name or ""},
                ":u": {"S": user_name or ""},
            },
        )
    except Exception:  # noqa: BLE001 - caching is best effort
        return


def _describe_user(user_id: str, identity_client) -> tuple[str, str] | None:
    """Confirm that *user_id* is a real Identity Center user.

    Args:
        user_id: Candidate identity store user UUID.
        identity_client: An ``identitystore`` client.

    Returns:
        ``(display_name, user_name)`` when the user exists, or ``None`` when
        the directory does not know it. ``None`` is also returned when the call
        fails for any other reason, which makes the caller fall through to the
        email path rather than trust an unconfirmed id.
    """
    store_id = _identity_store_id()
    if not store_id or not user_id:
        return None
    try:
        response = identity_client.describe_user(
            IdentityStoreId=store_id, UserId=user_id,
        )
    except Exception:  # noqa: BLE001 - ResourceNotFound and anything else alike
        return None
    return (response.get("DisplayName", "") or "", response.get("UserName", "") or "")


def _lookup_user_id_by_email(email: str, identity_client, logger: StructuredLogger) -> tuple[str, str, str]:
    """Resolve an IDC user id from an email address.

    Identity Center requires the email attribute to be unique within a
    directory, so at most one user matches.

    Returns:
        ``(user_id, display_name, user_name)``; empty strings when not found.
    """
    store_id = _identity_store_id()
    if not store_id or not email:
        return ("", "", "")

    # ListUsers supports an AttributeValue filter on UserName. Email and
    # UserName coincide in most IDC directories, so try that first -- it is a
    # single indexed call rather than a full enumeration.
    try:
        response = identity_client.list_users(
            IdentityStoreId=store_id,
            Filters=[{"AttributePath": "UserName", "AttributeValue": email}],
        )
        for user in response.get("Users", []):
            return (
                user.get("UserId", ""),
                user.get("DisplayName", ""),
                user.get("UserName", ""),
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "UserName filter lookup failed, falling back to email scan",
            errorType=type(exc).__name__,
        )

    # Fall back to paginating the directory and matching on the primary email.
    # Bounded by directory size and only reached on first sign-in of a user
    # whose UserName is not their email; the result is then cached.
    try:
        paginator = identity_client.get_paginator("list_users")
        target = email.lower()
        for page in paginator.paginate(IdentityStoreId=store_id):
            for user in page.get("Users", []):
                for entry in user.get("Emails", []) or []:
                    if (entry.get("Value") or "").lower() == target:
                        return (
                            user.get("UserId", ""),
                            user.get("DisplayName", ""),
                            user.get("UserName", ""),
                        )
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Identity store email lookup failed",
            errorType=type(exc).__name__,
            errorMessage=str(exc),
        )
    return ("", "", "")


def resolve_idc_user_id(
    subject: str,
    email: str,
    *,
    identity_client=None,
    dynamodb_client=None,
    correlation_id: str = "",
) -> tuple[str, str]:
    """Resolve the Identity Center user id for a federated sign-in.

    Args:
        subject: The SAML subject from the Cognito ID token's
            ``identities[0].userId``. Format is not documented by AWS.
        email: The user's email address from the ID token.
        identity_client: Optional ``identitystore`` client, injected in tests.
        dynamodb_client: Optional DynamoDB client, injected in tests.
        correlation_id: Request correlation id for structured logs.

    Returns:
        ``(user_id, display_name)``.

    Raises:
        IdentityResolutionError: when neither the subject nor the email
            resolves to an Identity Center user. Never returns the Cognito
            subject as a fallback.
    """
    logger = StructuredLogger("auth-identity", correlation_id)

    # 1. The subject *might* be an IDC user id -- but the shape test alone
    #    cannot establish that, because a Cognito `sub` is a UUID too, as is
    #    any other opaque NameID a directory might emit. Matching the shape and
    #    trusting it would key this user's data by the wrong id, silently. So
    #    the shape test only decides whether a confirmation call is worth
    #    making, and DescribeUser is what actually decides.
    if is_idc_user_id(subject):
        idc = identity_client or boto3.client("identitystore")
        confirmed = _describe_user(subject, idc)
        if confirmed is not None:
            logger.info("Resolved IDC user id from SAML subject", resolution="subject")
            display_name, user_name = confirmed
            if display_name or user_name:
                return (subject, display_name or user_name)
            ddb = dynamodb_client or boto3.client("dynamodb")
            return (subject, _display_name_from_cache(subject, ddb))
        logger.info(
            "SAML subject is UUID-shaped but is not an Identity Center user; "
            "falling back to email resolution",
            resolution="subject-rejected",
        )

    if not email:
        raise IdentityResolutionError(
            "Federated sign-in carried neither an Identity Center user id nor an email address",
            code="NoEmailInAssertion",
        )

    ddb = dynamodb_client or boto3.client("dynamodb")

    # 2. A previously resolved mapping.
    cached = _cached_user_id_for_email(email, ddb)
    if cached:
        logger.info("Resolved IDC user id from cache", resolution="cache")
        return (cached, _display_name_from_cache(cached, ddb))

    # 3. The directory.
    idc = identity_client or boto3.client("identitystore")
    user_id, display_name, user_name = _lookup_user_id_by_email(email, idc, logger)
    if not user_id:
        raise IdentityResolutionError(
            "No Identity Center user matches this email address",
            code="UserNotInIdentityStore",
        )

    _cache_identity(user_id, email, display_name, user_name, ddb)
    logger.info("Resolved IDC user id from identity store", resolution="directory")
    return (user_id, display_name or user_name)


def _display_name_from_cache(user_id: str, dynamodb_client) -> str:
    """Best-effort display name from UserNamesTable; empty string on any miss."""
    table_name = _user_names_table()
    if not table_name:
        return ""
    try:
        response = dynamodb_client.get_item(
            TableName=table_name,
            Key={"userId": {"S": user_id}},
        )
        item = response.get("Item", {})
        return item.get("displayName", {}).get("S", "") or item.get("userName", {}).get("S", "")
    except Exception:  # noqa: BLE001
        return ""


def resolve_group_ids(
    user_id: str,
    *,
    identity_client=None,
    correlation_id: str = "",
) -> tuple[str, ...]:
    """List the Identity Center group ids a user belongs to.

    The SAML assertion carries no group attribute -- Identity Center's
    documented assertion attributes are user-level only -- so membership is
    read from the directory.

    Args:
        user_id: The Identity Center user UUID.
        identity_client: Optional ``identitystore`` client, injected in tests.
        correlation_id: Request correlation id for structured logs.

    Returns:
        A tuple of group ids. Empty on any failure, which ``resolve_scope``
        turns into the ``self`` scope rather than failing the request.
    """
    logger = StructuredLogger("auth-identity", correlation_id)
    store_id = _identity_store_id()
    if not store_id or not user_id:
        return ()

    idc = identity_client or boto3.client("identitystore")
    group_ids: list[str] = []
    try:
        paginator = idc.get_paginator("list_group_memberships_for_member")
        for page in paginator.paginate(
            IdentityStoreId=store_id,
            MemberId={"UserId": user_id},
        ):
            for membership in page.get("GroupMemberships", []):
                gid = membership.get("GroupId")
                if gid:
                    group_ids.append(gid)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Group membership resolution failed; caller degrades to self scope",
            errorType=type(exc).__name__,
            errorMessage=str(exc),
            hint=(
                "Requires identitystore:ListGroupMembershipsForMember plus "
                "sso-directory:ListGroupsForMember and sso-directory:ListGroupsForUser"
            ),
        )
        return ()
    return tuple(group_ids)
