"""AWS Lambda Backend entry point — Amazon API Gateway request router.

Routes incoming API Gateway requests to the appropriate handler based on
HTTP method and path. Reads the caller's identity from the Lambda
authorizer's context and enforces the visibility scope on every request.

The caller's ``userId`` is the IAM Identity Center user UUID, which is the
same value used as the ``USER#{userId}`` partition key in AnalyticsTable --
there is no translation step, and no administrator-maintained link between an
account and a Kiro identity. See
``.kiro/specs/idc-federated-authentication/design.md``.
"""

import json
import logging
import os
import re
import secrets

import boto3
from botocore.exceptions import ClientError

from handlers import (
    account_usage_handler,
    agent_correlation_handler,
    config_handler,
    engagement_handler,
    etl_executions_handler,
    etl_trigger_handler,
    export_handler,
    git_mapping_handler,
    git_repo_handler,
    git_token_validation_handler,
    plan_utilization_handler,
    prompts_handler,
    recommendation_handler,
    usage_handler,
    user_details_handler,
)
from handlers import auth_handler

from auth import scope as scope_mod

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# The SPA is served from the same origin as the API (API Gateway sits behind a
# CloudFront /api/* behaviour), so there is no cross-origin surface and no CORS
# policy to configure.
BASE_HEADERS = {
    "Content-Type": "application/json",
}

_FORBIDDEN = {"error": "Forbidden", "message": "Access restricted to administrators"}

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_USER_DETAILS_PATTERN = re.compile(r"^/api/usage/(.+)/details$")
_PRODUCTIVITY_CORRELATION_PATTERN = re.compile(r"^/api/productivity/([^/]+)/correlation$")

# Prompts endpoint patterns
_PROMPT_DETAIL_PATTERN = re.compile(r"^/api/prompts/([^/]+)$")

# Git endpoint patterns
_GIT_REPO_SYNC_PATTERN = re.compile(r"^/api/git/repos/([^/]+)/sync$")
_GIT_REPO_VALIDATE_TOKEN_PATTERN = re.compile(r"^/api/git/repos/([^/]+)/validate-token$")
_GIT_REPO_VALIDATE_TOKEN_PATH = "/api/git/repos/validate-token"  # API route, not a secret  # nosec B105
_GIT_REPO_DETAIL_PATTERN = re.compile(r"^/api/git/repos/([^/]+)$")
_GIT_MAPPING_DELETE_PATTERN = re.compile(r"^/api/git/mappings/([^/]+)/([^/]+)$")
_GIT_MAPPING_USER_PATTERN = re.compile(r"^/api/git/mappings/([^/]+)$")

_THROTTLE_ERROR_CODES = frozenset({
    "ProvisionedThroughputExceededException",
    "ThrottlingException",
})


def _build_response(status_code: int, body: dict | str, content_type: str = "application/json") -> dict:
    """Build an API Gateway proxy response."""
    headers = {**BASE_HEADERS, "Content-Type": content_type}
    if isinstance(body, str):
        return {"statusCode": status_code, "headers": headers, "body": body}
    return {"statusCode": status_code, "headers": headers, "body": json.dumps(body)}


def _extract_identity(event: dict) -> scope_mod.CallerIdentity:
    """Build the caller identity from the Lambda authorizer's context.

    The authorizer has already verified the session; this only reads what it
    put there. API Gateway flattens the authorizer context to strings, so the
    group list arrives comma-separated and is split here.

    A request that somehow reaches the business router with no context yields
    an identity with an empty userId and ``self`` scope, which every route
    then refuses -- fail closed, not open.

    Args:
        event: The API Gateway proxy event.

    Returns:
        The authenticated caller.
    """
    ctx = (event.get("requestContext", {}) or {}).get("authorizer", {}) or {}
    raw_groups = ctx.get("groupIds", "") or ""
    group_ids = tuple(g.strip() for g in raw_groups.split(",") if g.strip())
    caller_scope = ctx.get("scope", scope_mod.SCOPE_SELF) or scope_mod.SCOPE_SELF
    if caller_scope not in scope_mod.ALL_SCOPES:
        caller_scope = scope_mod.SCOPE_SELF
    return scope_mod.CallerIdentity(
        user_id=ctx.get("userId", "") or "",
        display_name=ctx.get("displayName", "") or "",
        group_ids=group_ids,
        scope=caller_scope,
    )


def _cookie_header(event: dict) -> str:
    """Read the Cookie request header case-insensitively."""
    headers = event.get("headers") or {}
    for name, value in headers.items():
        if name and name.lower() == "cookie":
            return value or ""
    return ""


def _csrf_ok(event: dict, http_method: str) -> bool:
    """Double-submit CSRF check for every state-changing method.

    ``SameSite=Lax`` already blocks cross-site POST/PUT/PATCH/DELETE. This is
    a second, independent check that does not depend on the browser honouring
    SameSite: the script-readable ``kca_csrf`` cookie must be echoed in the
    ``X-CSRF-Token`` header and must match the value bound to the session.

    Args:
        event: The API Gateway proxy event.
        http_method: The request method.

    Returns:
        True when the request may proceed.
    """
    if http_method in _SAFE_METHODS:
        return True
    ctx = (event.get("requestContext", {}) or {}).get("authorizer", {}) or {}
    expected = ctx.get("csrfToken", "") or ""
    if not expected:
        return False
    headers = event.get("headers") or {}
    presented = ""
    for name, value in headers.items():
        if name and name.lower() == "x-csrf-token":
            presented = value or ""
            break
    return bool(presented) and secrets.compare_digest(presented, expected)


def lambda_handler(event: dict, context) -> dict:
    """Main Lambda entry point for the Backend API.

    Parses the API Gateway proxy event, routes to the correct handler,
    and returns a well-formed proxy response.
    """
    http_method = event.get("httpMethod", "")
    path = event.get("path", "")
    query_params = event.get("queryStringParameters") or {}
    body_raw = event.get("body")

    body = {}
    if body_raw:
        try:
            body = json.loads(body_raw)
        except (json.JSONDecodeError, TypeError):
            return _build_response(400, {"error": "InvalidBody", "message": "Request body is not valid JSON"})

    # Unauthenticated routes: the sign-in flow itself. These are the only
    # routes in the API declared with Authorizer: NONE.
    if path.startswith("/api/auth/"):
        try:
            return _route_auth(http_method, path, query_params, event)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Auth route failed: %s", exc)
            return _build_response(500, {"error": "InternalError", "message": "Internal server error."})

    identity = _extract_identity(event)
    if not identity.user_id:
        return _build_response(401, {"error": "Unauthorized", "message": "No active session."})

    if not _csrf_ok(event, http_method):
        return _build_response(403, {"error": "CsrfFailed", "message": "Missing or invalid CSRF token."})

    try:
        return _route(http_method, path, query_params, body, identity)
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code", "")
        if error_code in _THROTTLE_ERROR_CODES:
            logger.error("DynamoDB throttling error: %s", exc)
            return _build_response(503, {
                "error": "ServiceUnavailable",
                "message": "Service temporarily unavailable. Please try again in a few moments.",
            })
        logger.exception("AWS ClientError: %s", exc)
        return _build_response(500, {
            "error": "InternalError",
            "message": "Internal server error.",
        })
    except Exception as exc:
        logger.exception("Unhandled error: %s", exc)
        return _build_response(500, {
            "error": "InternalError",
            "message": "Internal server error.",
        })


def _stamp(identity) -> dict:
    """The minimal claims-shaped dict the Git handlers use to stamp createdBy."""
    return {"userId": identity.user_id, "displayName": identity.display_name}


def _route_auth(http_method: str, path: str, query_params: dict, event: dict) -> dict:
    """Route the unauthenticated sign-in endpoints."""
    if http_method == "GET" and path == "/api/auth/login":
        return auth_handler.handle_login(query_params)

    if http_method == "GET" and path == "/api/auth/callback":
        correlation_id = (event.get("requestContext", {}) or {}).get("requestId", "")
        return auth_handler.handle_callback(query_params, correlation_id=correlation_id)

    if http_method == "POST" and path == "/api/auth/logout":
        return auth_handler.handle_logout(_cookie_header(event))

    return _build_response(404, {"error": "NotFound", "message": "Endpoint not found"})


def _route(http_method: str, path: str, query_params: dict, body: dict, identity) -> dict:
    """Route the request to the appropriate handler.

    Args:
        http_method: The HTTP method.
        path: The request path.
        query_params: Parsed query string parameters.
        body: Parsed JSON body.
        identity: The authenticated caller, from the Lambda authorizer.

    Returns:
        An API Gateway proxy response.
    """
    caller_user_id = identity.user_id

    # GET /api/me — the caller's own identity and scope
    if http_method == "GET" and path == "/api/me":
        return _build_response(200, {
            "userId": caller_user_id,
            "displayName": identity.display_name,
            "scope": identity.scope,
            "groups": list(identity.group_ids),
        })

    # --- Endpoints open to any authenticated caller, scoped by visibility ---

    if http_method == "GET" and path == "/api/usage":
        # A self-scope caller sees only their own row. The caller's userId is
        # the data partition key, so this is a direct substitution with no
        # translation step.
        if not identity.is_global:
            query_params = {**query_params, "userId": caller_user_id}
        result = usage_handler.handle_usage(query_params)
        return _build_response(200, result)

    if http_method == "GET" and path == "/api/usage/engagement":
        # Engagement is aggregate data — restrict to admins
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = engagement_handler.handle_engagement(query_params)
        return _build_response(200, result)

    if http_method == "GET" and path == "/api/usage/account":
        # Account-level usage is aggregate — restrict to admins
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = account_usage_handler.handle_account_usage(query_params)
        return _build_response(200, result)

    if http_method == "GET" and path == "/api/usage/export":
        # Export is aggregate — restrict to admins
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = export_handler.handle_export(query_params)
        content_type = result.get("contentType", "application/json")
        return _build_response(result.get("statusCode", 200), result["body"], content_type)

    if http_method == "GET":
        match = _USER_DETAILS_PATTERN.match(path)
        if match:
            user_id = match.group(1)
            if not scope_mod.may_read_user(identity, user_id):
                return _build_response(403, {
                    "error": "Forbidden",
                    "message": "You can only view your own usage details",
                })
            result = user_details_handler.handle_user_details(user_id, query_params)
            status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
            return _build_response(status_code, result)

    if http_method == "GET" and path == "/api/config":
        result = config_handler.handle_get_config()
        return _build_response(200, result)

    if http_method == "GET" and path == "/api/config/schedule":
        result = config_handler.handle_get_schedule()
        return _build_response(200, result)

    if http_method == "GET" and path == "/api/config/engagement-thresholds":
        result = engagement_handler.handle_get_thresholds()
        return _build_response(200, result)

    # GET /api/productivity/{userId}/correlation — agent-based analysis
    if http_method == "GET":
        match = _PRODUCTIVITY_CORRELATION_PATTERN.match(path)
        if match:
            user_id = match.group(1)
            if not scope_mod.may_read_user(identity, user_id):
                return _build_response(403, {
                    "error": "Forbidden",
                    "message": "You can only view your own productivity data",
                })
            result = agent_correlation_handler.handle_agent_correlation(
                user_id, query_params, {"userId": caller_user_id, "scope": identity.scope},
            )
            status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
            return _build_response(status_code, result)

    # --- Admin-only endpoints ---

    if http_method == "PUT" and path == "/api/config/identity-store-id":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = config_handler.handle_put_config_identity_store_id(body)
        return _build_response(200, result)

    if http_method == "PUT" and path == "/api/config/source-bucket-role-arn":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = config_handler.handle_put_config_source_bucket_role_arn(body)
        return _build_response(200, result)

    if http_method == "PUT" and path == "/api/config/identity-store-role-arn":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = config_handler.handle_put_config_identity_store_role_arn(body)
        return _build_response(200, result)

    if http_method == "PUT" and path == "/api/config/engagement-thresholds":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = engagement_handler.handle_put_thresholds(body)
        return _build_response(200, result)

    # GET /api/usage/plan-utilization, /api/usage/pool-simulation — admin only
    if http_method == "GET" and path in ("/api/usage/plan-utilization", "/api/usage/pool-simulation"):
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        fn = (
            plan_utilization_handler.handle_get_plan_utilization
            if path.endswith("plan-utilization")
            else plan_utilization_handler.handle_get_pool_simulation
        )
        result = fn(query_params)
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # GET/PUT /api/config/pool-pricing — admin only
    if path == "/api/config/pool-pricing" and http_method in ("GET", "PUT"):
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        if http_method == "GET":
            result = plan_utilization_handler.handle_get_pool_pricing()
        else:
            result = plan_utilization_handler.handle_put_pool_pricing(body)
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # GET /api/recommendations/tier-optimization — admin only
    if http_method == "GET" and path == "/api/recommendations/tier-optimization":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = recommendation_handler.handle_get_recommendations(query_params)
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # GET /api/config/tier-pricing — admin only
    if http_method == "GET" and path == "/api/config/tier-pricing":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = recommendation_handler.handle_get_tier_pricing()
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # PUT /api/config/tier-pricing — admin only
    if http_method == "PUT" and path == "/api/config/tier-pricing":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = recommendation_handler.handle_put_tier_pricing(body)
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # PUT /api/config/prompt-history-enabled — admin only
    if http_method == "PUT" and path == "/api/config/prompt-history-enabled":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = config_handler.handle_put_config_prompt_history_enabled(body)
        return _build_response(200, result)

    # GET /api/prompts — admin only, paginated prompt metadata list.
    # PROMPT# items are keyed by the Identity Center userId, which is now the
    # caller's own userId, so the self-lookup translation this route used to
    # perform is gone along with the Cognito-sub-to-Kiro-userId bridge.
    if http_method == "GET" and path == "/api/prompts":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = prompts_handler.handle_list_prompts(query_params)
        return _build_response(200, result)

    # GET /api/prompts/{requestId} — admin only, full prompt detail.
    if http_method == "GET":
        match = _PROMPT_DETAIL_PATTERN.match(path)
        if match:
            if not identity.is_global:
                return _build_response(403, _FORBIDDEN)
            request_id = match.group(1)
            result = prompts_handler.handle_get_prompt_detail(request_id, query_params)
            return _build_response(200, result)

    if http_method == "POST" and path == "/api/etl/trigger":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = etl_trigger_handler.handle_etl_trigger()
        return _build_response(200, result)

    if http_method == "GET" and path == "/api/etl/executions":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = etl_executions_handler.handle_etl_executions(query_params)
        return _build_response(200, result)

    # --- Git endpoints: repos and mappings (Admin-only) ---

    # POST /api/git/repos — create repository
    if http_method == "POST" and path == "/api/git/repos":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = git_repo_handler.handle_create_repo(body, _stamp(identity))
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # GET /api/git/repos — list repositories
    if http_method == "GET" and path == "/api/git/repos":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = git_repo_handler.handle_list_repos()
        return _build_response(200, result)

    # POST /api/git/repos/validate-token — validate a token before it is saved.
    # Must be matched before the {repoId} patterns below so "validate-token" is
    # never parsed as a repository id.
    if http_method == "POST" and path == _GIT_REPO_VALIDATE_TOKEN_PATH:
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = git_token_validation_handler.handle_validate_token(body)
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # POST /api/git/repos/{repoId}/validate-token — validate the stored token
    if http_method == "POST":
        match = _GIT_REPO_VALIDATE_TOKEN_PATTERN.match(path)
        if match:
            if not identity.is_global:
                return _build_response(403, _FORBIDDEN)
            repo_id = match.group(1)
            result = git_token_validation_handler.handle_validate_stored_token(repo_id)
            status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
            return _build_response(status_code, result)

    # POST /api/git/repos/{repoId}/sync — manual sync (must match before DELETE)
    if http_method == "POST":
        match = _GIT_REPO_SYNC_PATTERN.match(path)
        if match:
            if not identity.is_global:
                return _build_response(403, _FORBIDDEN)
            repo_id = match.group(1)
            result = git_repo_handler.handle_manual_sync(repo_id)
            status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
            return _build_response(status_code, result)

    # DELETE /api/git/repos/{repoId} — delete repository
    if http_method == "DELETE":
        match = _GIT_REPO_DETAIL_PATTERN.match(path)
        if match:
            if not identity.is_global:
                return _build_response(403, _FORBIDDEN)
            repo_id = match.group(1)
            result = git_repo_handler.handle_delete_repo(repo_id)
            status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
            return _build_response(status_code, result)

    # PATCH /api/git/repos/{repoId} — partial update / token rotation
    if http_method == "PATCH":
        match = _GIT_REPO_DETAIL_PATTERN.match(path)
        if match:
            if not identity.is_global:
                return _build_response(403, _FORBIDDEN)
            repo_id = match.group(1)
            result = git_repo_handler.handle_update_repo(repo_id, body, _stamp(identity))
            status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
            return _build_response(status_code, result)

    # POST /api/git/mappings — create mapping
    if http_method == "POST" and path == "/api/git/mappings":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = git_mapping_handler.handle_create_mapping(body, _stamp(identity))
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # GET /api/git/mappings — list all mappings (paginated)
    if http_method == "GET" and path == "/api/git/mappings":
        if not identity.is_global:
            return _build_response(403, _FORBIDDEN)
        result = git_mapping_handler.handle_list_all_mappings(query_params)
        status_code = result.pop("_status_code", 200) if isinstance(result, dict) else 200
        return _build_response(status_code, result)

    # GET /api/git/mappings/{userId} — list mappings for user
    if http_method == "GET":
        match = _GIT_MAPPING_USER_PATTERN.match(path)
        if match:
            if not identity.is_global:
                return _build_response(403, _FORBIDDEN)
            user_id = match.group(1)
            result = git_mapping_handler.handle_list_mappings(user_id)
            return _build_response(200, result)

    # DELETE /api/git/mappings/{userId}/{provider}
    if http_method == "DELETE":
        match = _GIT_MAPPING_DELETE_PATTERN.match(path)
        if match:
            if not identity.is_global:
                return _build_response(403, _FORBIDDEN)
            user_id = match.group(1)
            provider = match.group(2)
            result = git_mapping_handler.handle_delete_mapping(user_id, provider)
            return _build_response(200, result)

    # --- Unknown route ---
    return _build_response(404, {
        "error": "NotFound",
        "message": f"Route not found: {http_method} {path}",
    })
