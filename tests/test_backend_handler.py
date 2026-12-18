"""Tests for backend.handler — API Gateway Lambda router."""

import json
import re
from unittest.mock import patch

from botocore.exceptions import ClientError
from hypothesis import given, settings
from hypothesis import strategies as st

from backend.auth import scope as scope_mod
from backend.handler import (
    _build_response,
    _extract_identity,
    lambda_handler,
)

ADMIN_GROUP_ID = "63dc9aca-80e1-7009-8612-5d824c1e48ab"
CSRF = "test-csrf-token"  # nosec B105 - test fixture, not a credential

#: The router's shared 403 body for admin-only routes.
_FORBIDDEN_MESSAGE = "Access restricted to administrators"


def _make_event(
    method: str = "GET",
    path: str = "/api/usage",
    query_params: dict | None = None,
    body: dict | None = None,
    scope: str = scope_mod.SCOPE_SELF,
    sub: str = "53ecfaaa-80a1-7073-9432-e0d2acdbd172",
    group_ids: str = "",
    display_name: str = "",
    csrf: str | None = CSRF,
) -> dict:
    """Build a minimal API Gateway proxy event.

    The authorizer context is what the router reads now -- the Lambda
    authorizer has already verified the session and resolved the caller's
    Identity Center identity and scope.
    """
    headers = {"Cookie": "kca_session=abc"}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    return {
        "httpMethod": method,
        "path": path,
        "queryStringParameters": query_params,
        "body": json.dumps(body) if body is not None else None,
        "headers": headers,
        "requestContext": {
            "requestId": "test-request",
            "authorizer": {
                "userId": sub,
                "displayName": display_name,
                "scope": scope,
                "groupIds": group_ids,
                "csrfToken": CSRF,
            },
        },
    }


def _admin_event(**kwargs) -> dict:
    """An event for a caller with the global scope."""
    kwargs.setdefault("scope", scope_mod.SCOPE_GLOBAL)
    kwargs.setdefault("group_ids", ADMIN_GROUP_ID)
    return _make_event(**kwargs)


# ---------------------------------------------------------------------------
# Helper unit tests
# ---------------------------------------------------------------------------

class TestExtractIdentity:
    """``_extract_identity`` reads the flat authorizer context."""

    def test_extracts_user_id_display_name_and_scope(self):
        event = _admin_event(sub="abc-123", display_name="Ada Lovelace")
        identity = _extract_identity(event)
        assert identity.user_id == "abc-123"
        assert identity.display_name == "Ada Lovelace"
        assert identity.scope == scope_mod.SCOPE_GLOBAL
        assert identity.is_global is True

    def test_comma_separated_group_ids_split_into_tuple(self):
        event = _make_event(group_ids=f"{ADMIN_GROUP_ID},other-group , third-group")
        identity = _extract_identity(event)
        assert identity.group_ids == (ADMIN_GROUP_ID, "other-group", "third-group")

    def test_empty_group_ids_yield_empty_tuple(self):
        event = _make_event(group_ids="", sub="u1")
        identity = _extract_identity(event)
        assert identity.group_ids == ()

    def test_blank_group_id_entries_are_dropped(self):
        event = _make_event(group_ids=" , ,g1, ")
        identity = _extract_identity(event)
        assert identity.group_ids == ("g1",)

    def test_missing_authorizer_yields_empty_user_and_self_scope(self):
        identity = _extract_identity({"requestContext": {}})
        assert identity.user_id == ""
        assert identity.display_name == ""
        assert identity.group_ids == ()
        assert identity.scope == scope_mod.SCOPE_SELF
        assert identity.is_global is False

    def test_missing_request_context_yields_empty_user_and_self_scope(self):
        identity = _extract_identity({})
        assert identity.user_id == ""
        assert identity.scope == scope_mod.SCOPE_SELF

    def test_unrecognised_scope_falls_back_to_self(self):
        """An unknown scope string fails closed -- never to ``global``."""
        for bogus in ("", "GLOBAL", "Global", "group", "admin", "root", "*"):
            identity = _extract_identity(_make_event(scope=bogus, sub="u1"))
            assert identity.scope == scope_mod.SCOPE_SELF, bogus
            assert identity.is_global is False, bogus

    def test_null_context_values_coerce_to_empty_strings(self):
        event = _make_event()
        event["requestContext"]["authorizer"] = {
            "userId": None,
            "displayName": None,
            "scope": None,
            "groupIds": None,
        }
        identity = _extract_identity(event)
        assert identity.user_id == ""
        assert identity.display_name == ""
        assert identity.group_ids == ()
        assert identity.scope == scope_mod.SCOPE_SELF


class TestScopeResolution:
    """``scope_mod.resolve_scope`` and ``CallerIdentity.is_global``."""

    def test_admin_group_present_resolves_to_global(self):
        scope = scope_mod.resolve_scope(
            (ADMIN_GROUP_ID, "other"), admin_group=ADMIN_GROUP_ID,
        )
        assert scope == scope_mod.SCOPE_GLOBAL

    def test_non_admin_group_resolves_to_self(self):
        scope = scope_mod.resolve_scope(("other",), admin_group=ADMIN_GROUP_ID)
        assert scope == scope_mod.SCOPE_SELF

    def test_empty_group_ids_resolve_to_self(self):
        assert scope_mod.resolve_scope((), admin_group=ADMIN_GROUP_ID) == scope_mod.SCOPE_SELF

    def test_none_group_ids_resolve_to_self(self):
        assert scope_mod.resolve_scope(None, admin_group=ADMIN_GROUP_ID) == scope_mod.SCOPE_SELF

    def test_empty_admin_group_never_grants_global(self):
        """An unconfigured admin group means nobody is an administrator."""
        assert scope_mod.resolve_scope((ADMIN_GROUP_ID,), admin_group="") == scope_mod.SCOPE_SELF
        assert scope_mod.resolve_scope((ADMIN_GROUP_ID,), admin_group="   ") == scope_mod.SCOPE_SELF

    def test_resolve_scope_always_returns_a_known_scope(self):
        for group_ids in (None, (), ("a",), (ADMIN_GROUP_ID,), (None, 7, ADMIN_GROUP_ID)):
            assert scope_mod.resolve_scope(group_ids, admin_group=ADMIN_GROUP_ID) in scope_mod.ALL_SCOPES

    def test_is_global_true_only_for_global_scope(self):
        assert scope_mod.CallerIdentity(user_id="u", scope=scope_mod.SCOPE_GLOBAL).is_global is True
        assert scope_mod.CallerIdentity(user_id="u", scope=scope_mod.SCOPE_SELF).is_global is False
        # Default scope is the narrow one.
        assert scope_mod.CallerIdentity(user_id="u").is_global is False


class TestBuildResponse:
    def test_dict_body(self):
        resp = _build_response(200, {"ok": True})
        assert resp["statusCode"] == 200
        assert json.loads(resp["body"]) == {"ok": True}
        assert resp["headers"]["Content-Type"] == "application/json"

    def test_string_body(self):
        resp = _build_response(200, "raw-csv", "text/csv")
        assert resp["body"] == "raw-csv"
        assert resp["headers"]["Content-Type"] == "text/csv"


# ---------------------------------------------------------------------------
# Session and CSRF gates
# ---------------------------------------------------------------------------

class TestSessionGate:
    """A request with no ``userId`` in the authorizer context is a 401."""

    @patch("backend.handler.usage_handler")
    def test_missing_user_id_returns_401(self, mock_mod):
        event = _make_event("GET", "/api/usage", sub="")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 401
        body = json.loads(resp["body"])
        assert body["error"] == "Unauthorized"
        mock_mod.handle_usage.assert_not_called()

    @patch("backend.handler.config_handler")
    def test_missing_authorizer_context_returns_401(self, mock_mod):
        event = _make_event("GET", "/api/config")
        event["requestContext"] = {"requestId": "test-request"}
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 401
        mock_mod.handle_get_config.assert_not_called()

    def test_401_is_returned_before_the_admin_gate(self):
        """No session beats "not an admin": the caller is not identified yet."""
        event = _make_event("GET", "/api/usage/account", sub="")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 401


class TestCsrfGate:
    """Double-submit CSRF check on every state-changing method."""

    @patch("backend.handler.etl_trigger_handler")
    def test_post_without_csrf_header_returns_403(self, mock_mod):
        event = _admin_event(method="POST", path="/api/etl/trigger", csrf=None)
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403
        body = json.loads(resp["body"])
        assert body["error"] == "CsrfFailed"
        mock_mod.handle_etl_trigger.assert_not_called()

    @patch("backend.handler.etl_trigger_handler")
    def test_post_with_wrong_csrf_header_returns_403(self, mock_mod):
        event = _admin_event(method="POST", path="/api/etl/trigger", csrf="not-the-token")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403
        assert json.loads(resp["body"])["error"] == "CsrfFailed"
        mock_mod.handle_etl_trigger.assert_not_called()

    @patch("backend.handler.config_handler")
    def test_put_with_wrong_csrf_header_returns_403(self, mock_mod):
        event = _admin_event(
            method="PUT",
            path="/api/config/identity-store-role-arn",
            body={"identityStoreRoleArn": ""},
            csrf="wrong",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403
        assert json.loads(resp["body"])["error"] == "CsrfFailed"
        mock_mod.handle_put_config_identity_store_role_arn.assert_not_called()

    @patch("backend.handler.etl_trigger_handler")
    def test_post_with_matching_csrf_header_proceeds(self, mock_mod):
        mock_mod.handle_etl_trigger.return_value = {"status": "triggered"}
        resp = lambda_handler(_admin_event(method="POST", path="/api/etl/trigger"), None)
        assert resp["statusCode"] == 200
        mock_mod.handle_etl_trigger.assert_called_once()

    @patch("backend.handler.config_handler")
    def test_get_without_csrf_header_still_succeeds(self, mock_mod):
        """GET is a safe method -- no CSRF header required."""
        mock_mod.handle_get_config.return_value = {
            "bucketName": "b", "sourcePrefix": "p", "etlStatus": {},
        }
        resp = lambda_handler(_make_event("GET", "/api/config", csrf=None), None)
        assert resp["statusCode"] == 200
        mock_mod.handle_get_config.assert_called_once()

    @patch("backend.handler.usage_handler")
    def test_get_with_wrong_csrf_header_still_succeeds(self, mock_mod):
        mock_mod.handle_usage.return_value = {"summary": {}, "users": []}
        resp = lambda_handler(
            _admin_event(method="GET", path="/api/usage", csrf="nonsense"), None,
        )
        assert resp["statusCode"] == 200

    @patch("backend.handler.etl_trigger_handler")
    def test_post_with_no_csrf_token_in_context_returns_403(self, mock_mod):
        """An authorizer context with no ``csrfToken`` can never be satisfied."""
        event = _admin_event(method="POST", path="/api/etl/trigger")
        event["requestContext"]["authorizer"]["csrfToken"] = ""
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403
        assert json.loads(resp["body"])["error"] == "CsrfFailed"
        mock_mod.handle_etl_trigger.assert_not_called()


class TestAuthRoutesBypassIdentity:
    """``/api/auth/*`` is declared with ``Authorizer: NONE``."""

    @patch("backend.handler.auth_handler")
    def test_login_routes_without_authorizer_context(self, mock_mod):
        mock_mod.handle_login.return_value = {"statusCode": 302, "headers": {}, "body": ""}
        event = _make_event("GET", "/api/auth/login", query_params={"returnTo": "/usage"})
        event["requestContext"] = {"requestId": "test-request"}
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 302
        mock_mod.handle_login.assert_called_once_with({"returnTo": "/usage"})

    @patch("backend.handler.auth_handler")
    def test_callback_routes_without_authorizer_context(self, mock_mod):
        mock_mod.handle_callback.return_value = {"statusCode": 302, "headers": {}, "body": ""}
        event = _make_event("GET", "/api/auth/callback", query_params={"code": "c", "state": "s"})
        event["requestContext"] = {"requestId": "corr-1"}
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 302
        mock_mod.handle_callback.assert_called_once_with(
            {"code": "c", "state": "s"}, correlation_id="corr-1",
        )

    @patch("backend.handler.auth_handler")
    def test_logout_bypasses_the_csrf_gate(self, mock_mod):
        mock_mod.handle_logout.return_value = {"statusCode": 302, "headers": {}, "body": ""}
        event = _make_event("POST", "/api/auth/logout", csrf=None)
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 302
        mock_mod.handle_logout.assert_called_once_with("kca_session=abc")

    @patch("backend.handler.auth_handler")
    def test_unknown_auth_route_returns_404(self, mock_mod):
        event = _make_event("GET", "/api/auth/whatever")
        event["requestContext"] = {"requestId": "test-request"}
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 404
        assert json.loads(resp["body"])["error"] == "NotFound"

    @patch("backend.handler.auth_handler")
    def test_auth_handler_exception_returns_500(self, mock_mod):
        mock_mod.handle_login.side_effect = RuntimeError("boom")
        event = _make_event("GET", "/api/auth/login")
        event["requestContext"] = {"requestId": "test-request"}
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 500
        assert json.loads(resp["body"])["error"] == "InternalError"


# ---------------------------------------------------------------------------
# Route tests
# ---------------------------------------------------------------------------

class TestGetMe:
    def test_returns_identity_and_scope(self):
        event = _admin_event(
            method="GET",
            path="/api/me",
            sub="idc-user-1",
            display_name="Ada Lovelace",
            group_ids=f"{ADMIN_GROUP_ID},team-a",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        assert json.loads(resp["body"]) == {
            "userId": "idc-user-1",
            "displayName": "Ada Lovelace",
            "scope": scope_mod.SCOPE_GLOBAL,
            "groups": [ADMIN_GROUP_ID, "team-a"],
        }

    def test_self_scope_caller_sees_self_scope(self):
        event = _make_event("GET", "/api/me", sub="idc-user-2", display_name="Grace")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert body["userId"] == "idc-user-2"
        assert body["scope"] == scope_mod.SCOPE_SELF
        assert body["groups"] == []


class TestGetUsage:
    @patch("backend.handler.usage_handler")
    def test_routes_to_usage_handler_admin(self, mock_mod):
        """Global-scope callers see all usage data without a userId filter."""
        mock_mod.handle_usage.return_value = {"summary": {}, "users": []}
        event = _admin_event(method="GET", path="/api/usage", query_params={"startDate": "2026-01-01"})
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_usage.assert_called_once_with({"startDate": "2026-01-01"})

    @patch("backend.handler.usage_handler")
    def test_self_scope_caller_is_scoped_to_own_user_id(self, mock_mod):
        """The caller's own userId is the partition key -- no translation."""
        mock_mod.handle_usage.return_value = {"summary": {}, "users": []}
        event = _make_event(
            "GET", "/api/usage", query_params={"startDate": "2026-01-01"}, sub="idc-user-1",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_usage.assert_called_once_with(
            {"startDate": "2026-01-01", "userId": "idc-user-1"},
        )

    @patch("backend.handler.usage_handler")
    def test_self_scope_caller_cannot_request_another_user(self, mock_mod):
        """A userId in the query string is overwritten with the caller's own."""
        mock_mod.handle_usage.return_value = {"summary": {}, "users": []}
        event = _make_event(
            "GET", "/api/usage", query_params={"userId": "someone-else"}, sub="idc-user-1",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_usage.assert_called_once_with({"userId": "idc-user-1"})


class TestGetUsageAccount:
    @patch("backend.handler.account_usage_handler")
    def test_routes_to_account_usage_handler(self, mock_mod):
        mock_mod.handle_account_usage.return_value = {"totals": {}}
        event = _admin_event(method="GET", path="/api/usage/account")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_account_usage.assert_called_once_with({})

    def test_non_admin_forbidden(self):
        event = _make_event("GET", "/api/usage/account")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403


class TestGetUsageExport:
    @patch("backend.handler.export_handler")
    def test_csv_export_sets_content_type(self, mock_mod):
        mock_mod.handle_export.return_value = {
            "statusCode": 200,
            "body": "col1,col2\nval1,val2",
            "contentType": "text/csv",
        }
        event = _admin_event(method="GET", path="/api/usage/export", query_params={"format": "csv"})
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        assert resp["headers"]["Content-Type"] == "text/csv"
        assert resp["body"] == "col1,col2\nval1,val2"

    @patch("backend.handler.export_handler")
    def test_json_export(self, mock_mod):
        mock_mod.handle_export.return_value = {
            "statusCode": 200,
            "body": "[{}]",
            "contentType": "application/json",
        }
        event = _admin_event(method="GET", path="/api/usage/export", query_params={"format": "json"})
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        assert resp["headers"]["Content-Type"] == "application/json"

    def test_non_admin_forbidden(self):
        event = _make_event("GET", "/api/usage/export")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403


class TestGetConfig:
    @patch("backend.handler.config_handler")
    def test_routes_to_config_handler(self, mock_mod):
        mock_mod.handle_get_config.return_value = {"bucketName": "b", "sourcePrefix": "p", "etlStatus": {}}
        event = _make_event("GET", "/api/config")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_get_config.assert_called_once()


class TestPutConfigIdentityStoreRoleArn:
    """Routing tests for PUT /api/config/identity-store-role-arn.

    Validates Requirements 11.2, 11.3 — admin-gated route and the English
    forbidden message.
    """

    # Pattern catching any pt-BR diacritic in response messages for the new route.
    _PT_BR_CHARS = re.compile(r"[ãâáàçõôóòêéíúüÃÂÁÀÇÕÔÓÒÊÉÍÚÜ]")

    @patch("backend.handler.config_handler")
    def test_admin_gets_200_via_handler(self, mock_mod):
        """Admin caller → 200 and the handler is invoked with the raw body."""
        arn = "arn:aws:iam::222222222222:role/idc-role"
        mock_mod.handle_put_config_identity_store_role_arn.return_value = {
            "identityStoreRoleArn": arn,
            "status": "valid",
            "message": "Identity Store role ARN saved successfully",
        }
        event = _admin_event(
            method="PUT",
            path="/api/config/identity-store-role-arn",
            body={"identityStoreRoleArn": arn},
        )

        resp = lambda_handler(event, None)

        assert resp["statusCode"] == 200
        mock_mod.handle_put_config_identity_store_role_arn.assert_called_once_with(
            {"identityStoreRoleArn": arn},
        )
        body = json.loads(resp["body"])
        assert body["identityStoreRoleArn"] == arn
        assert body["status"] == "valid"
        assert not self._PT_BR_CHARS.search(body["message"])

    @patch("backend.handler.config_handler")
    def test_non_admin_gets_403_with_english_message_and_handler_not_called(self, mock_mod):
        """Non-admin caller → 403 with English message; handler never runs."""
        event = _make_event(
            "PUT",
            "/api/config/identity-store-role-arn",
            body={"identityStoreRoleArn": "arn:aws:iam::222222222222:role/idc-role"},
            group_ids="some-non-admin-group",
        )

        resp = lambda_handler(event, None)

        assert resp["statusCode"] == 403
        body = json.loads(resp["body"])
        assert body["error"] == "Forbidden"
        assert body["message"] == _FORBIDDEN_MESSAGE
        assert not self._PT_BR_CHARS.search(body["message"])
        mock_mod.handle_put_config_identity_store_role_arn.assert_not_called()

    @patch("backend.handler.config_handler")
    def test_empty_groups_gets_403(self, mock_mod):
        """Caller with no groups → 403, handler is not invoked."""
        event = _make_event(
            "PUT",
            "/api/config/identity-store-role-arn",
            body={"identityStoreRoleArn": ""},
            group_ids="",
        )

        resp = lambda_handler(event, None)

        assert resp["statusCode"] == 403
        mock_mod.handle_put_config_identity_store_role_arn.assert_not_called()

    @patch("backend.handler.config_handler")
    def test_admin_group_without_global_scope_gets_403(self, mock_mod):
        """Gating reads the authorizer's scope, not the group list."""
        event = _make_event(
            "PUT",
            "/api/config/identity-store-role-arn",
            body={"identityStoreRoleArn": ""},
            group_ids=ADMIN_GROUP_ID,
            scope=scope_mod.SCOPE_SELF,
        )

        resp = lambda_handler(event, None)

        assert resp["statusCode"] == 403
        mock_mod.handle_put_config_identity_store_role_arn.assert_not_called()

    @patch("backend.handler.config_handler")
    def test_admin_empty_body_forwarded_to_handler(self, mock_mod):
        """Empty body from an admin is forwarded to the handler (disables cross-account)."""
        mock_mod.handle_put_config_identity_store_role_arn.return_value = {
            "identityStoreRoleArn": "",
            "status": "valid",
            "message": "Cross-account Identity Store mode disabled",
        }
        event = _admin_event(
            method="PUT",
            path="/api/config/identity-store-role-arn",
            body={"identityStoreRoleArn": ""},
        )

        resp = lambda_handler(event, None)

        assert resp["statusCode"] == 200
        mock_mod.handle_put_config_identity_store_role_arn.assert_called_once_with(
            {"identityStoreRoleArn": ""},
        )
        body = json.loads(resp["body"])
        assert body["message"] == "Cross-account Identity Store mode disabled"
        assert not self._PT_BR_CHARS.search(body["message"])


class TestIdentityStoreRoleArnRouteBannedStringsRegression:
    """Consolidated banned-strings regression for PUT /api/config/identity-store-role-arn.

    Iterates over every response the router can return for the new route —
    the 200 success path (handler result forwarded through ``_build_response``)
    and the 403 non-admin path — and asserts that no ``message`` /
    ``humanReadable`` / ``description`` string contains pt-BR diacritics or
    the exact pt-BR phrase ``"Acesso restrito a administradores"``.

    Requirements: 11.5, 11.6, 12.1, 12.2.
    """

    # Pattern catching any pt-BR diacritic.
    _PT_BR_CHARS = re.compile(r"[ãâáàçõôóòêéíúüÃÂÁÀÇÕÔÓÒÊÉÍÚÜ]")
    # Specific forbidden phrase (Requirement 11.3).
    _FORBIDDEN_PT_BR_PHRASE = "Acesso restrito a administradores"
    _HUMAN_READABLE_KEYS = ("message", "humanReadable", "description")

    @patch("backend.handler.config_handler")
    def test_no_pt_br_in_any_router_response_for_new_route(self, mock_mod):
        """Enumerate every router branch for the new route and check prose."""
        arn = "arn:aws:iam::222222222222:role/kiro-cost-analyzer-identity-store-read"

        # Handler-level responses that the router forwards verbatim on 200.
        handler_outputs = [
            # Valid ARN accepted
            {
                "identityStoreRoleArn": arn,
                "status": "valid",
                "message": "Identity Store role ARN saved successfully",
            },
            # Empty input → cross-account disabled
            {
                "identityStoreRoleArn": "",
                "status": "valid",
                "message": "Cross-account Identity Store mode disabled",
            },
            # Invalid ARN → error, but still forwarded with 200 by the router
            {
                "identityStoreRoleArn": "not-an-arn",
                "status": "error",
                "message": (
                    "Invalid ARN format. Expected: "
                    "arn:aws:iam::<account-id>:role/<role-name>"
                ),
            },
        ]

        collected_responses: list[dict] = []

        for handler_output in handler_outputs:
            mock_mod.handle_put_config_identity_store_role_arn.return_value = handler_output
            event = _admin_event(
                method="PUT",
                path="/api/config/identity-store-role-arn",
                body={"identityStoreRoleArn": handler_output["identityStoreRoleArn"]},
            )
            resp = lambda_handler(event, None)
            assert resp["statusCode"] == 200
            collected_responses.append(json.loads(resp["body"]))

        # 403 branches — self-scope callers, with and without group membership.
        for group_ids in ("some-non-admin-group", "", ADMIN_GROUP_ID):
            event = _make_event(
                "PUT",
                "/api/config/identity-store-role-arn",
                body={"identityStoreRoleArn": arn},
                group_ids=group_ids,
                scope=scope_mod.SCOPE_SELF,
            )
            resp = lambda_handler(event, None)
            assert resp["statusCode"] == 403
            collected_responses.append(json.loads(resp["body"]))

        # Scan every response surface.
        failures: list[str] = []
        for response in collected_responses:
            for key in self._HUMAN_READABLE_KEYS:
                value = response.get(key)
                if not isinstance(value, str):
                    continue
                if self._PT_BR_CHARS.search(value):
                    failures.append(
                        f"pt-BR diacritic in {key!r}: {value!r}"
                    )
                if self._FORBIDDEN_PT_BR_PHRASE in value:
                    failures.append(
                        f"forbidden phrase {self._FORBIDDEN_PT_BR_PHRASE!r} "
                        f"in {key!r}: {value!r}"
                    )

        assert not failures, (
            "Banned-strings regression failed on PUT /api/config/identity-store-role-arn:\n"
            "  - " + "\n  - ".join(failures)
        )


class TestPostEtlTrigger:
    @patch("backend.handler.etl_trigger_handler")
    def test_admin_can_trigger_etl(self, mock_mod):
        mock_mod.handle_etl_trigger.return_value = {"status": "triggered"}
        event = _admin_event(method="POST", path="/api/etl/trigger")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200

    def test_non_admin_gets_403(self):
        event = _make_event("POST", "/api/etl/trigger")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403


class TestRemovedUserManagementRoutesNotFound:
    """The Cognito-era user-management routes no longer exist.

    Their handler module is gone: account lifecycle lives in IAM Identity
    Center now, so the router has no branch left for these paths and
    every method on them falls through to the generic 404 — including for a
    global-scope caller, which is what used to be allowed through.
    """

    _REMOVED = [
        ("GET", "/api/users"),
        ("POST", "/api/users"),
        ("PUT", "/api/users/target-user"),
        ("DELETE", "/api/users/target-user"),
        ("GET", "/api/kiro-users"),
    ]

    def test_removed_routes_404_for_admin(self):
        for method, path in self._REMOVED:
            body = {"email": "user@example.com"} if method in ("POST", "PUT") else None
            resp = lambda_handler(
                _admin_event(method=method, path=path, body=body), None,
            )
            assert resp["statusCode"] == 404, f"{method} {path}"
            assert json.loads(resp["body"])["error"] == "NotFound", f"{method} {path}"

    def test_removed_routes_404_for_self_scope_caller(self):
        for method, path in self._REMOVED:
            body = {"email": "user@example.com"} if method in ("POST", "PUT") else None
            resp = lambda_handler(_make_event(method, path, body=body), None)
            assert resp["statusCode"] == 404, f"{method} {path}"
            assert json.loads(resp["body"])["error"] == "NotFound", f"{method} {path}"


class TestUnknownRoute:
    def test_returns_404(self):
        event = _make_event("GET", "/api/nonexistent")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 404
        body = json.loads(resp["body"])
        assert body["error"] == "NotFound"

    def test_post_unknown_returns_404(self):
        event = _make_event("POST", "/api/unknown")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 404


class TestErrorHandling:
    @patch("backend.handler.usage_handler")
    def test_dynamodb_throttling_returns_503(self, mock_mod):
        error_response = {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "Rate exceeded"}}
        mock_mod.handle_usage.side_effect = ClientError(error_response, "Query")
        event = _admin_event(method="GET", path="/api/usage")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 503
        body = json.loads(resp["body"])
        assert body["error"] == "ServiceUnavailable"

    @patch("backend.handler.usage_handler")
    def test_dynamodb_throttling_exception_returns_503(self, mock_mod):
        error_response = {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}
        mock_mod.handle_usage.side_effect = ClientError(error_response, "Query")
        event = _admin_event(method="GET", path="/api/usage")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 503
        body = json.loads(resp["body"])
        assert body["error"] == "ServiceUnavailable"

    @patch("backend.handler.usage_handler")
    def test_other_client_error_returns_500(self, mock_mod):
        error_response = {"Error": {"Code": "ValidationException", "Message": "Bad request"}}
        mock_mod.handle_usage.side_effect = ClientError(error_response, "Query")
        event = _admin_event(method="GET", path="/api/usage")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 500
        body = json.loads(resp["body"])
        assert body["error"] == "InternalError"

    @patch("backend.handler.usage_handler")
    def test_generic_exception_returns_500(self, mock_mod):
        mock_mod.handle_usage.side_effect = RuntimeError("unexpected")
        event = _admin_event(method="GET", path="/api/usage")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 500
        body = json.loads(resp["body"])
        assert body["error"] == "InternalError"

    def test_invalid_json_body_returns_400(self):
        event = _admin_event(method="POST", path="/api/etl/trigger")
        event["body"] = "not-json{{"
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 400
        body = json.loads(resp["body"])
        assert body["error"] == "InvalidBody"


class TestPromptsRoute:
    """Tests for ``GET /api/prompts`` and ``GET /api/prompts/{requestId}``.

    Admin-gated. PROMPT# items are keyed by the Identity Center userId, which
    is now the caller's own userId, so the query string is forwarded to the
    prompts handler verbatim — the Cognito-sub-to-Kiro-userId translation is
    gone along with the bridge it depended on.
    """

    @patch("backend.handler.prompts_handler")
    def test_non_admin_forbidden_on_list(self, mock_mod):
        event = _make_event(
            "GET",
            "/api/prompts",
            query_params={"userId": "anyone"},
            group_ids="some-non-admin-group",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403
        mock_mod.handle_list_prompts.assert_not_called()

    @patch("backend.handler.prompts_handler")
    def test_non_admin_forbidden_on_detail(self, mock_mod):
        event = _make_event(
            "GET",
            "/api/prompts/req-1",
            query_params={"userId": "anyone"},
            group_ids="some-non-admin-group",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403
        mock_mod.handle_get_prompt_detail.assert_not_called()

    @patch("backend.handler.prompts_handler")
    def test_admin_self_lookup_passes_user_id_through_unchanged(self, mock_mod):
        """The caller's own userId is already the PROMPT# key — no translation."""
        mock_mod.handle_list_prompts.return_value = {"items": [], "nextToken": None}
        event = _admin_event(
            method="GET",
            path="/api/prompts",
            query_params={"userId": "idc-user-1", "limit": "20"},
            sub="idc-user-1",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_list_prompts.assert_called_once_with(
            {"userId": "idc-user-1", "limit": "20"}
        )

    @patch("backend.handler.prompts_handler")
    def test_admin_detail_passes_query_params_through(self, mock_mod):
        mock_mod.handle_get_prompt_detail.return_value = {"requestId": "req-1"}
        event = _admin_event(
            method="GET",
            path="/api/prompts/req-1",
            query_params={"userId": "idc-user-1"},
            sub="idc-user-1",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_get_prompt_detail.assert_called_once_with(
            "req-1", {"userId": "idc-user-1"}
        )

    @patch("backend.handler.prompts_handler")
    def test_admin_query_for_other_user_passes_through(self, mock_mod):
        """Admin querying a different userId is unchanged (admins can see anyone)."""
        mock_mod.handle_list_prompts.return_value = {"items": [], "nextToken": None}
        event = _admin_event(
            method="GET",
            path="/api/prompts",
            query_params={"userId": "idc-user-other", "limit": "20"},
            sub="idc-user-1",
        )
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_list_prompts.assert_called_once_with(
            {"userId": "idc-user-other", "limit": "20"}
        )


class TestUserDetailsRoute:
    """``GET /api/usage/{userId}/details`` is gated by the caller's scope."""

    @patch("backend.handler.user_details_handler")
    def test_self_scope_caller_may_read_own_details(self, mock_mod):
        mock_mod.handle_user_details.return_value = {"userId": "idc-user-1"}
        event = _make_event("GET", "/api/usage/idc-user-1/details", sub="idc-user-1")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_user_details.assert_called_once_with("idc-user-1", {})

    @patch("backend.handler.user_details_handler")
    def test_self_scope_caller_may_not_read_another_user(self, mock_mod):
        event = _make_event("GET", "/api/usage/someone-else/details", sub="idc-user-1")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403
        mock_mod.handle_user_details.assert_not_called()

    @patch("backend.handler.user_details_handler")
    def test_global_scope_caller_may_read_any_user(self, mock_mod):
        mock_mod.handle_user_details.return_value = {"userId": "someone-else"}
        event = _admin_event(method="GET", path="/api/usage/someone-else/details", sub="idc-user-1")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_user_details.assert_called_once_with("someone-else", {})


# ---------------------------------------------------------------------------
# Property-based tests
# ---------------------------------------------------------------------------

# Strategy: arbitrary JSON-serializable values (bounded depth to keep
# generation fast), used to build request bodies for the removed routes.
_json_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-1_000_000, max_value=1_000_000),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=50),
)

_json_values = st.recursive(
    _json_scalars,
    lambda children: st.one_of(
        st.lists(children, max_size=5),
        st.dictionaries(st.text(max_size=20), children, max_size=5),
    ),
    max_leaves=10,
)

_json_bodies = st.one_of(
    st.none(),
    st.dictionaries(st.text(max_size=20), _json_values, max_size=5),
)

#: Every scope value the authorizer could plausibly put in the context,
#: including values ``_extract_identity`` must fail closed on.
_scopes = st.sampled_from([
    scope_mod.SCOPE_GLOBAL,
    scope_mod.SCOPE_SELF,
    "",
    "GLOBAL",
    "group",
    "bogus-scope",
])


# Feature: s3-source-config-readonly, Property 1: Removed write routes always 404 regardless of request content
class TestRemovedWriteRoutesAlwaysNotFound:
    """Property 1: Removed write routes always 404 regardless of request content.

    For any HTTP request body sent as ``PUT /api/config/bucket`` or
    ``PUT /api/config/prompts-prefix``, the response is the generic 404
    ``NotFound`` fallback, regardless of the caller's scope. This proves there
    is no reachable conditional branch left in the dispatch chain for either
    removed route.

    **Validates: Requirements 3.1, 3.4, 4.1, 4.4**
    """

    @settings(max_examples=100)
    @given(
        path=st.sampled_from(["/api/config/bucket", "/api/config/prompts-prefix"]),
        body=_json_bodies,
        scope=_scopes,
    )
    def test_removed_routes_always_404(self, path, body, scope):
        event = _make_event("PUT", path, body=body, scope=scope)
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 404
        response_body = json.loads(resp["body"])
        assert response_body["error"] == "NotFound"


class TestRemovedUserRoutesAlwaysNotFound:
    """The deleted user-management routes 404 for every scope and method.

    The Cognito-era account lifecycle endpoints are gone; no scope value in
    the authorizer context can reach a handler for them.
    """

    @settings(max_examples=100)
    @given(
        method=st.sampled_from(["GET", "POST", "PUT", "DELETE", "PATCH"]),
        path=st.sampled_from([
            "/api/users",
            "/api/users/target-user",
            "/api/kiro-users",
        ]),
        body=_json_bodies,
        scope=_scopes,
    )
    def test_removed_user_routes_always_404(self, method, path, body, scope):
        event = _make_event(method, path, body=body, scope=scope)
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 404
        assert json.loads(resp["body"])["error"] == "NotFound"


class TestGetEtlExecutions:
    """Routing tests for GET /api/etl/executions — admin-gated."""

    @patch("backend.handler.etl_executions_handler")
    def test_admin_routes_to_handler(self, mock_mod):
        mock_mod.handle_etl_executions.return_value = {"days": 5, "executions": []}
        event = _admin_event(method="GET", path="/api/etl/executions", query_params={"days": "5"})
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 200
        mock_mod.handle_etl_executions.assert_called_once_with({"days": "5"})

    def test_non_admin_gets_403(self):
        event = _make_event("GET", "/api/etl/executions")
        resp = lambda_handler(event, None)
        assert resp["statusCode"] == 403
        body = json.loads(resp["body"])
        assert body["error"] == "Forbidden"
