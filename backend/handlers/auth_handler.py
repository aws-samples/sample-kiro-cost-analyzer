"""Backend-for-frontend for the IDC-federated sign-in flow.

The browser never holds a Cognito token. It completes a hosted-UI
authorization code flow whose code is exchanged *here*, server-side, with the
app client secret -- which a single-page application cannot hold, so this is
not a stylistic choice. In exchange the browser gets an opaque session cookie
whose authority is a DynamoDB record.

Three routes, the only unauthenticated ones in the API:

    GET  /api/auth/login     -> {"authorizeUrl": ...}
    GET  /api/auth/callback  -> 302 + Set-Cookie
    POST /api/auth/logout    -> {"logoutUrl": ...} + expired cookies

The ID token returned by Cognito is decoded without signature verification,
which is safe for one specific reason: it arrives in the body of a TLS-
protected response to a request this function itself made to Cognito's token
endpoint, authenticated with the client secret. That response *is* the
authentication of the token. An ID token from anywhere else must never be
accepted here.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import urllib.parse
import urllib.request
from dataclasses import dataclass

import boto3

try:
    from auth import identity as identity_mod
    from auth import scope as scope_mod
    from auth import session as session_mod
except ImportError:  # pragma: no cover
    from backend.auth import identity as identity_mod
    from backend.auth import scope as scope_mod
    from backend.auth import session as session_mod

try:
    from shared.structured_logger import StructuredLogger
except ImportError:  # pragma: no cover
    from layers.shared.shared.structured_logger import StructuredLogger

_TOKEN_TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class AuthConfig:
    """Resolved configuration for the hosted-UI flow.

    Attributes:
        domain: Cognito hosted UI domain, no scheme.
        client_id: User pool app client id.
        client_secret: App client secret, read from Cognito at cold start.
        provider_name: The SAML identity provider registered in the pool.
        redirect_uri: The callback URI registered on the app client.
        app_url: Site root, used as the post-logout destination.
    """

    domain: str
    client_id: str
    client_secret: str
    provider_name: str
    redirect_uri: str
    app_url: str


_CONFIG_CACHE: AuthConfig | None = None


def _load_config(cognito_client=None) -> AuthConfig:
    """Resolve the hosted-UI configuration, caching across invocations.

    The client secret is read from Cognito rather than passed as an
    environment variable, so it is never visible in the function's
    configuration or in a CloudFormation event.
    """
    global _CONFIG_CACHE  # noqa: PLW0603
    if _CONFIG_CACHE is not None:
        return _CONFIG_CACHE

    user_pool_id = os.environ.get("USER_POOL_ID", "").strip()
    client_id = os.environ.get("USER_POOL_CLIENT_ID", "").strip()
    secret = ""
    if user_pool_id and client_id:
        client = cognito_client or boto3.client("cognito-idp")
        described = client.describe_user_pool_client(
            UserPoolId=user_pool_id, ClientId=client_id,
        )
        secret = described.get("UserPoolClient", {}).get("ClientSecret", "") or ""

    _CONFIG_CACHE = AuthConfig(
        domain=os.environ.get("COGNITO_DOMAIN", "").strip(),
        client_id=client_id,
        client_secret=secret,
        provider_name=os.environ.get("SAML_PROVIDER_NAME", "IdcSaml").strip(),
        redirect_uri=os.environ.get("AUTH_REDIRECT_URI", "").strip(),
        app_url=os.environ.get("APP_URL", "").strip(),
    )
    return _CONFIG_CACHE


def reset_config_cache() -> None:
    """Clear the cached configuration. For tests only."""
    global _CONFIG_CACHE  # noqa: PLW0603
    _CONFIG_CACHE = None


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _pkce_pair() -> tuple[str, str]:
    """Return a PKCE ``(code_verifier, code_challenge)`` pair using S256."""
    verifier = _b64url(secrets.token_bytes(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _safe_return_to(value: str | None) -> str:
    """Constrain ``returnTo`` to a same-site absolute path.

    An open redirect here would let a crafted sign-in link bounce an
    authenticated user to an attacker's page. Anything that is not a plain
    rooted path -- including protocol-relative ``//evil.test`` -- collapses to
    the site root.
    """
    if not value:
        return "/"
    if not value.startswith("/") or value.startswith("//"):
        return "/"
    return value


def _decode_jwt_payload(token: str) -> dict:
    """Decode a JWT payload without verifying its signature.

    Safe only because the caller obtained this token directly from Cognito's
    token endpoint over TLS, authenticated with the client secret. See the
    module docstring.
    """
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Malformed JWT")
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


def _cookie(name: str, value: str, *, max_age: int | None, http_only: bool) -> str:
    attrs = [f"{name}={value}", "Path=/", "Secure", "SameSite=Lax"]
    if http_only:
        attrs.append("HttpOnly")
    if max_age is not None:
        attrs.append(f"Max-Age={max_age}")
    return "; ".join(attrs)


def handle_login(query_params: dict | None, *, dynamodb_resource=None, cognito_client=None) -> dict:
    """Start the sign-in flow.

    Generates a single-use ``state`` and a PKCE pair, stores the verifier
    server-side, and returns the hosted-UI URL with ``identity_provider``
    preset so the user never sees a provider picker.

    Args:
        query_params: Request query string; an optional ``returnTo`` path.
        dynamodb_resource: Optional boto3 resource, injected in tests.
        cognito_client: Optional boto3 client, injected in tests.

    Returns:
        An API Gateway response dict carrying ``authorizeUrl``.
    """
    config = _load_config(cognito_client)
    state = secrets.token_urlsafe(32)
    verifier, challenge = _pkce_pair()
    return_to = _safe_return_to((query_params or {}).get("returnTo"))

    session_mod.put_state(state, verifier, return_to, dynamodb_resource=dynamodb_resource)

    params = {
        "response_type": "code",
        "client_id": config.client_id,
        "redirect_uri": config.redirect_uri,
        "state": state,
        "scope": "openid email profile",
        "identity_provider": config.provider_name,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = f"https://{config.domain}/oauth2/authorize?{urllib.parse.urlencode(params)}"
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps({"authorizeUrl": url}),
    }


def _exchange_code(code: str, verifier: str, config: AuthConfig, *, http_opener=None) -> dict:
    """Exchange an authorization code for Cognito tokens.

    Uses HTTP Basic with the client id and secret, which is what Cognito's
    token endpoint expects for a confidential client.

    Returns:
        The parsed token response.

    Raises:
        urllib.error.HTTPError: propagated so the caller can distinguish an
            ``invalid_grant`` from a transport failure.
    """
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "client_id": config.client_id,
        "code": code,
        "redirect_uri": config.redirect_uri,
        "code_verifier": verifier,
    }).encode("ascii")

    basic = base64.b64encode(
        f"{config.client_id}:{config.client_secret}".encode("utf-8"),
    ).decode("ascii")

    request = urllib.request.Request(  # noqa: S310 - fixed https Cognito endpoint
        f"https://{config.domain}/oauth2/token",
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic}",
        },
        method="POST",
    )
    opener = http_opener or urllib.request.urlopen
    with opener(request, timeout=_TOKEN_TIMEOUT_SECONDS) as response:  # noqa: S310
        return json.loads(response.read())


def _federated_subject(claims: dict) -> str:
    """Extract the SAML subject from a Cognito ID token's ``identities``.

    Cognito serialises ``identities`` either as a list of objects or, in some
    token versions, as a JSON string. Both are handled; neither is depended on
    for correctness, because the email path is the contract.
    """
    identities = claims.get("identities")
    if isinstance(identities, str):
        try:
            identities = json.loads(identities)
        except (json.JSONDecodeError, TypeError):
            return ""
    if isinstance(identities, list) and identities:
        first = identities[0]
        if isinstance(first, dict):
            return first.get("userId", "") or ""
    return ""


def handle_callback(
    query_params: dict | None,
    *,
    dynamodb_resource=None,
    cognito_client=None,
    identity_client=None,
    dynamodb_client=None,
    http_opener=None,
    correlation_id: str = "",
) -> dict:
    """Complete the sign-in flow and issue the session.

    Args:
        query_params: Must carry ``code`` and ``state``.
        dynamodb_resource: Optional boto3 resource for session records.
        cognito_client: Optional boto3 client for configuration.
        identity_client: Optional ``identitystore`` client.
        dynamodb_client: Optional DynamoDB client for the name cache.
        http_opener: Optional opener for the token endpoint, injected in tests.
        correlation_id: Request correlation id for structured logs.

    Returns:
        A 302 response with the session cookies on success; a redirect back to
        the sign-in screen with an ``error`` slug on failure.
    """
    logger = StructuredLogger("auth-callback", correlation_id)
    config = _load_config(cognito_client)
    params = query_params or {}
    code = params.get("code", "")
    state = params.get("state", "")

    if not code or not state:
        return _redirect_with_error(config, "missing_code")

    consumed = session_mod.consume_state(state, dynamodb_resource=dynamodb_resource)
    if consumed is None:
        # Unknown, replayed or expired. Deliberately indistinguishable to the
        # caller; the state value itself is never logged.
        logger.warning("Rejected callback: state not consumable")
        return _redirect_with_error(config, "invalid_state")

    try:
        tokens = _exchange_code(code, consumed["codeVerifier"], config, http_opener=http_opener)
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Token exchange failed",
            errorType=type(exc).__name__,
        )
        return _redirect_with_error(config, "exchange_failed")

    id_token = tokens.get("id_token", "")
    if not id_token:
        logger.error("Token exchange returned no id_token")
        return _redirect_with_error(config, "exchange_failed")

    try:
        claims = _decode_jwt_payload(id_token)
    except (ValueError, json.JSONDecodeError):
        logger.error("Could not decode id_token payload")
        return _redirect_with_error(config, "exchange_failed")

    subject = _federated_subject(claims)
    email = (claims.get("email") or "").strip()

    try:
        user_id, display_name = identity_mod.resolve_idc_user_id(
            subject,
            email,
            identity_client=identity_client,
            dynamodb_client=dynamodb_client,
            correlation_id=correlation_id,
        )
    except identity_mod.IdentityResolutionError as exc:
        logger.error(
            "Could not map federated sign-in to an Identity Center user",
            code=exc.code,
            emailDomain=email.split("@")[-1] if "@" in email else "",
        )
        return _redirect_with_error(config, "not_authorized")

    group_ids = identity_mod.resolve_group_ids(
        user_id, identity_client=identity_client, correlation_id=correlation_id,
    )
    caller_scope = scope_mod.resolve_scope(group_ids)

    record = session_mod.create_session(
        user_id=user_id,
        display_name=display_name,
        group_ids=group_ids,
        scope=caller_scope,
        dynamodb_resource=dynamodb_resource,
    )

    logger.info(
        "Session established",
        session=session_mod.session_fingerprint(record.session_id),
        scope=caller_scope,
        groupCount=len(group_ids),
    )

    return {
        "statusCode": 302,
        "headers": {
            "Location": f"{config.app_url.rstrip('/')}{consumed['returnTo']}",
            "Cache-Control": "no-store",
        },
        "multiValueHeaders": {
            "Set-Cookie": [
                _cookie(
                    session_mod.SESSION_COOKIE, record.session_id,
                    max_age=session_mod.SESSION_TTL_SECONDS, http_only=True,
                ),
                _cookie(
                    session_mod.CSRF_COOKIE, record.csrf_token,
                    max_age=session_mod.SESSION_TTL_SECONDS, http_only=False,
                ),
            ],
        },
        "body": "",
    }


def _redirect_with_error(config: AuthConfig, slug: str) -> dict:
    """Send the browser back to the sign-in screen with a stable error slug.

    The slug is machine-readable and English-stable; the frontend maps it to a
    translation key. Requirement 2.6: the user must be able to tell "you are
    not authorized" from "something went wrong, try again".
    """
    base = config.app_url.rstrip("/") or ""
    return {
        "statusCode": 302,
        "headers": {
            "Location": f"{base}/login?error={slug}",
            "Cache-Control": "no-store",
        },
        "body": "",
    }


def handle_logout(
    cookie_header: str,
    *,
    dynamodb_resource=None,
    cognito_client=None,
) -> dict:
    """Invalidate the session and return the hosted-UI logout URL.

    Idempotent: an absent or unknown session still succeeds, so a stale tab
    clicking sign-out does not produce an error.

    Args:
        cookie_header: Raw ``Cookie`` header from the request.
        dynamodb_resource: Optional boto3 resource, injected in tests.
        cognito_client: Optional boto3 client, injected in tests.

    Returns:
        A 200 response carrying ``logoutUrl``, with both cookies expired.
    """
    config = _load_config(cognito_client)
    cookies = session_mod.parse_cookies(cookie_header)
    session_id = cookies.get(session_mod.SESSION_COOKIE, "")
    if session_id:
        session_mod.delete_session(session_id, dynamodb_resource=dynamodb_resource)

    params = urllib.parse.urlencode({
        "client_id": config.client_id,
        "logout_uri": config.app_url,
    })
    logout_url = f"https://{config.domain}/logout?{params}"

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "multiValueHeaders": {
            "Set-Cookie": [
                _cookie(session_mod.SESSION_COOKIE, "", max_age=0, http_only=True),
                _cookie(session_mod.CSRF_COOKIE, "", max_age=0, http_only=False),
            ],
        },
        "body": json.dumps({"logoutUrl": logout_url}),
    }
