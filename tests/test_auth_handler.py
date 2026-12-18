"""Tests for ``backend/handlers/auth_handler.py`` — the sign-in BFF.

Covers the three flows and, more importantly, the ways they must refuse:
a replayed ``state``, an unknown ``state``, a failed token exchange, and an
``returnTo`` that tries to bounce the user off-site.
"""

import base64
import importlib
import json
from unittest.mock import MagicMock, patch

import boto3
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from moto import mock_aws

TABLE_NAME = "test-analytics"
IDC_UUID = "53ecfaaa-80a1-7073-9432-e0d2acdbd172"
ADMIN_GROUP = "63dc9aca-80e1-7009-8612-5d824c1e48ab"
DOMAIN = "kiro-cost-analyzer-433939225102.auth.sa-east-1.amazoncognito.com"
APP_URL = "https://d3gwciqnu3hdrh.cloudfront.net"


@pytest.fixture
def auth_mod(monkeypatch):
    monkeypatch.setenv("ANALYTICS_TABLE", TABLE_NAME)
    monkeypatch.setenv("USER_NAMES_TABLE", "test-user-names")
    monkeypatch.setenv("IDENTITY_STORE_ID", "d-94671e1709")
    monkeypatch.setenv("ADMIN_GROUP_ID", ADMIN_GROUP)
    monkeypatch.setenv("USER_POOL_ID", "sa-east-1_vdprGuoa7")
    monkeypatch.setenv("USER_POOL_CLIENT_ID", "6n8nueid9l36el8icsil4f4q79")
    monkeypatch.setenv("COGNITO_DOMAIN", DOMAIN)
    monkeypatch.setenv("SAML_PROVIDER_NAME", "IdcSaml")
    monkeypatch.setenv("AUTH_REDIRECT_URI", f"{APP_URL}/api/auth/callback")
    monkeypatch.setenv("APP_URL", APP_URL)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "sa-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")  # nosec B105 - moto fixture

    from backend.auth import session as session_mod
    from backend.handlers import auth_handler

    importlib.reload(session_mod)
    module = importlib.reload(auth_handler)
    module.reset_config_cache()
    return module


@pytest.fixture
def table():
    with mock_aws():
        ddb = boto3.resource("dynamodb", region_name="sa-east-1")
        ddb.create_table(
            TableName=TABLE_NAME,
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield ddb


def _cognito() -> MagicMock:
    client = MagicMock()
    client.describe_user_pool_client.return_value = {
        "UserPoolClient": {"ClientSecret": "s3cret"},
    }
    return client


def _id_token(claims: dict) -> str:
    def seg(payload: dict) -> str:
        raw = json.dumps(payload).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return f"{seg({'alg': 'RS256'})}.{seg(claims)}.signature"


def _opener(response_body: dict):
    """A urlopen stand-in returning *response_body* as the token response."""
    class _Response:
        def read(self):
            return json.dumps(response_body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    return lambda request, timeout=None: _Response()


class TestLogin:
    def test_returns_a_hosted_ui_url_with_pkce_and_provider(self, auth_mod, table):
        result = auth_mod.handle_login(
            {}, dynamodb_resource=table, cognito_client=_cognito(),
        )
        assert result["statusCode"] == 200
        url = json.loads(result["body"])["authorizeUrl"]
        assert url.startswith(f"https://{DOMAIN}/oauth2/authorize?")
        assert "response_type=code" in url
        assert "code_challenge_method=S256" in url
        assert "code_challenge=" in url
        assert "identity_provider=IdcSaml" in url
        assert "code_verifier" not in url  # the verifier never leaves the server

    def test_persists_the_state_record(self, auth_mod, table):
        auth_mod.handle_login({}, dynamodb_resource=table, cognito_client=_cognito())
        items = table.Table(TABLE_NAME).scan()["Items"]
        states = [i for i in items if i["PK"].startswith("OAUTHSTATE#")]
        assert len(states) == 1
        assert states[0]["codeVerifier"]

    def test_response_is_not_cacheable(self, auth_mod, table):
        result = auth_mod.handle_login({}, dynamodb_resource=table, cognito_client=_cognito())
        assert result["headers"]["Cache-Control"] == "no-store"

    @pytest.mark.parametrize(
        ("supplied", "expected"),
        [
            ("/productivity", "/productivity"),
            ("//evil.test/", "/"),
            ("https://evil.test", "/"),
            ("evil", "/"),
            ("", "/"),
            (None, "/"),
        ],
    )
    def test_return_to_is_constrained_to_a_same_site_path(
        self, auth_mod, table, supplied, expected,
    ):
        """An open redirect here would bounce an authenticated user off-site."""
        auth_mod.handle_login(
            {"returnTo": supplied}, dynamodb_resource=table, cognito_client=_cognito(),
        )
        items = table.Table(TABLE_NAME).scan()["Items"]
        state = next(i for i in items if i["PK"].startswith("OAUTHSTATE#"))
        assert state["returnTo"] == expected

    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(candidate=st.text(max_size=80))
    def test_return_to_is_always_a_rooted_path(self, auth_mod, candidate):
        safe = auth_mod._safe_return_to(candidate)
        assert safe.startswith("/")
        assert not safe.startswith("//")


class TestCallback:
    def _run(self, auth_mod, table, *, claims=None, identity=None, tokens=None):
        claims = claims or {
            "email": "vinibat@example.com",
            "identities": [{"userId": IDC_UUID}],
        }
        tokens = tokens or {"id_token": _id_token(claims)}
        login = auth_mod.handle_login({}, dynamodb_resource=table, cognito_client=_cognito())
        url = json.loads(login["body"])["authorizeUrl"]
        state = url.split("state=")[1].split("&")[0]

        idc = identity or MagicMock()
        if identity is None:
            idc.describe_user.return_value = {"DisplayName": "Vinicius", "UserName": "vb"}
            paginator = MagicMock()
            paginator.paginate.return_value = [
                {"GroupMemberships": [{"GroupId": ADMIN_GROUP}]},
            ]
            idc.get_paginator.return_value = paginator

        ddb_client = MagicMock()
        ddb_client.query.return_value = {"Items": []}
        ddb_client.get_item.return_value = {}

        return auth_mod.handle_callback(
            {"code": "abc", "state": state},
            dynamodb_resource=table,
            cognito_client=_cognito(),
            identity_client=idc,
            dynamodb_client=ddb_client,
            http_opener=_opener(tokens),
        )

    def test_happy_path_sets_both_cookies_and_redirects(self, auth_mod, table):
        result = self._run(auth_mod, table)
        assert result["statusCode"] == 302
        assert result["headers"]["Location"] == f"{APP_URL}/"
        cookies = result["multiValueHeaders"]["Set-Cookie"]
        session_cookie = next(c for c in cookies if c.startswith("kca_session="))
        csrf_cookie = next(c for c in cookies if c.startswith("kca_csrf="))
        assert "HttpOnly" in session_cookie
        assert "Secure" in session_cookie
        assert "SameSite=Lax" in session_cookie
        assert "HttpOnly" not in csrf_cookie  # the SPA has to read this one

    def test_session_is_keyed_by_the_identity_centre_user_id(self, auth_mod, table):
        self._run(auth_mod, table)
        items = table.Table(TABLE_NAME).scan()["Items"]
        session = next(i for i in items if i["PK"].startswith("SESSION#"))
        assert session["userId"] == IDC_UUID
        assert session["scope"] == "global"

    def test_admin_group_membership_yields_the_global_scope(self, auth_mod, table):
        self._run(auth_mod, table)
        items = table.Table(TABLE_NAME).scan()["Items"]
        session = next(i for i in items if i["PK"].startswith("SESSION#"))
        assert session["scope"] == "global"

    def test_without_the_admin_group_the_scope_is_self(self, auth_mod, table):
        idc = MagicMock()
        idc.describe_user.return_value = {"DisplayName": "R", "UserName": "r"}
        paginator = MagicMock()
        paginator.paginate.return_value = [{"GroupMemberships": [{"GroupId": "other"}]}]
        idc.get_paginator.return_value = paginator

        self._run(auth_mod, table, identity=idc)
        items = table.Table(TABLE_NAME).scan()["Items"]
        session = next(i for i in items if i["PK"].startswith("SESSION#"))
        assert session["scope"] == "self"

    def test_state_is_consumed_so_a_replay_is_refused(self, auth_mod, table):
        login = auth_mod.handle_login({}, dynamodb_resource=table, cognito_client=_cognito())
        state = json.loads(login["body"])["authorizeUrl"].split("state=")[1].split("&")[0]

        idc = MagicMock()
        idc.describe_user.return_value = {"DisplayName": "V", "UserName": "v"}
        paginator = MagicMock()
        paginator.paginate.return_value = [{"GroupMemberships": []}]
        idc.get_paginator.return_value = paginator
        ddb_client = MagicMock()
        ddb_client.query.return_value = {"Items": []}
        ddb_client.get_item.return_value = {}
        claims = {"email": "v@e.com", "identities": [{"userId": IDC_UUID}]}

        def call():
            return auth_mod.handle_callback(
                {"code": "abc", "state": state},
                dynamodb_resource=table, cognito_client=_cognito(),
                identity_client=idc, dynamodb_client=ddb_client,
                http_opener=_opener({"id_token": _id_token(claims)}),
            )

        first, second = call(), call()
        assert "Set-Cookie" in first.get("multiValueHeaders", {})
        assert second["headers"]["Location"] == f"{APP_URL}/login?error=invalid_state"

    def test_unknown_state_is_refused(self, auth_mod, table):
        result = auth_mod.handle_callback(
            {"code": "abc", "state": "never-issued"},
            dynamodb_resource=table, cognito_client=_cognito(),
        )
        assert result["headers"]["Location"] == f"{APP_URL}/login?error=invalid_state"

    def test_missing_code_is_refused(self, auth_mod, table):
        result = auth_mod.handle_callback(
            {"state": "x"}, dynamodb_resource=table, cognito_client=_cognito(),
        )
        assert result["headers"]["Location"] == f"{APP_URL}/login?error=missing_code"

    def test_failed_token_exchange_reports_a_transient_error(self, auth_mod, table):
        login = auth_mod.handle_login({}, dynamodb_resource=table, cognito_client=_cognito())
        state = json.loads(login["body"])["authorizeUrl"].split("state=")[1].split("&")[0]

        def boom(request, timeout=None):
            raise RuntimeError("invalid_grant")

        result = auth_mod.handle_callback(
            {"code": "abc", "state": state},
            dynamodb_resource=table, cognito_client=_cognito(), http_opener=boom,
        )
        assert result["headers"]["Location"] == f"{APP_URL}/login?error=exchange_failed"

    def test_unresolvable_identity_reports_not_authorized(self, auth_mod, table):
        """Requirement 2.6: distinguishable from a transient failure."""
        idc = MagicMock()
        idc.describe_user.side_effect = RuntimeError("ResourceNotFoundException")
        idc.list_users.return_value = {"Users": []}
        paginator = MagicMock()
        paginator.paginate.return_value = [{"Users": []}]
        idc.get_paginator.return_value = paginator

        result = self._run(
            auth_mod, table, identity=idc,
            claims={"email": "ghost@example.com", "identities": [{"userId": "ghost"}]},
        )
        assert result["headers"]["Location"] == f"{APP_URL}/login?error=not_authorized"

    def test_identities_serialised_as_a_json_string_is_handled(self, auth_mod, table):
        claims = {
            "email": "vinibat@example.com",
            "identities": json.dumps([{"userId": IDC_UUID}]),
        }
        result = self._run(auth_mod, table, claims=claims)
        assert result["statusCode"] == 302
        assert "Set-Cookie" in result["multiValueHeaders"]

    def test_token_response_without_an_id_token_is_refused(self, auth_mod, table):
        result = self._run(auth_mod, table, tokens={"access_token": "only"})
        assert result["headers"]["Location"] == f"{APP_URL}/login?error=exchange_failed"


class TestLogout:
    def test_deletes_the_session_and_expires_both_cookies(self, auth_mod, table):
        from backend.auth import session as session_mod

        record = session_mod.create_session(
            user_id=IDC_UUID, display_name="", group_ids=[], scope="self",
            dynamodb_resource=table,
        )
        result = auth_mod.handle_logout(
            f"kca_session={record.session_id}",
            dynamodb_resource=table, cognito_client=_cognito(),
        )
        assert result["statusCode"] == 200
        assert session_mod.read_session(record.session_id, dynamodb_resource=table) is None
        for cookie in result["multiValueHeaders"]["Set-Cookie"]:
            assert "Max-Age=0" in cookie

    def test_returns_the_hosted_ui_logout_url(self, auth_mod, table):
        result = auth_mod.handle_logout(
            "", dynamodb_resource=table, cognito_client=_cognito(),
        )
        logout_url = json.loads(result["body"])["logoutUrl"]
        assert logout_url.startswith(f"https://{DOMAIN}/logout?")

    def test_is_idempotent_without_a_session(self, auth_mod, table):
        result = auth_mod.handle_logout(
            "", dynamodb_resource=table, cognito_client=_cognito(),
        )
        assert result["statusCode"] == 200
