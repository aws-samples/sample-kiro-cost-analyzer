"""Tests for ``backend/session_authorizer.py`` — the API gate.

Property 6 is the one to protect: anything that is not a well-formed cookie
naming a live session must Deny. An allow carrying no identity would reach the
router as a caller with an empty userId, and the self-scope path would serve it.
"""

import importlib
import time
from unittest.mock import MagicMock, patch

import boto3
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from moto import mock_aws

TABLE_NAME = "test-analytics"
USER_ID = "53ecfaaa-80a1-7073-9432-e0d2acdbd172"
ADMIN_GROUP = "63dc9aca-80e1-7009-8612-5d824c1e48ab"
METHOD_ARN = "arn:aws:execute-api:sa-east-1:433939225102:abc123/prod/GET/api/usage"


@pytest.fixture
def modules(monkeypatch):
    monkeypatch.setenv("ANALYTICS_TABLE", TABLE_NAME)
    monkeypatch.setenv("ADMIN_GROUP_ID", ADMIN_GROUP)
    monkeypatch.setenv("IDENTITY_STORE_ID", "d-94671e1709")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "sa-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")  # nosec B105 - moto fixture
    from backend import session_authorizer
    from backend.auth import session as session_mod

    return (importlib.reload(session_mod), importlib.reload(session_authorizer))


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


def _event(cookie: str | None = None, header_name: str = "Cookie") -> dict:
    headers = {} if cookie is None else {header_name: cookie}
    return {
        "methodArn": METHOD_ARN,
        "headers": headers,
        "requestContext": {"requestId": "req-1"},
    }


def _effect(result: dict) -> str:
    return result["policyDocument"]["Statement"][0]["Effect"]


class TestResourceWidening:
    def test_method_arn_is_widened_to_the_whole_stage(self, modules):
        """The result is cached across routes, so a per-method ARN would be wrong."""
        _, authorizer = modules
        assert authorizer.api_wide_resource(METHOD_ARN) == (
            "arn:aws:execute-api:sa-east-1:433939225102:abc123/prod/*/*"
        )

    def test_malformed_arn_is_returned_unchanged(self, modules):
        _, authorizer = modules
        assert authorizer.api_wide_resource("garbage") == "garbage"


class TestDeny:
    def test_no_cookie_header(self, modules, table):
        _, authorizer = modules
        assert _effect(authorizer.lambda_handler(_event(), None)) == "Deny"

    def test_cookie_without_the_session(self, modules, table):
        _, authorizer = modules
        assert _effect(authorizer.lambda_handler(_event("other=1"), None)) == "Deny"

    def test_malformed_cookie_header(self, modules, table):
        _, authorizer = modules
        assert _effect(authorizer.lambda_handler(_event("garbage"), None)) == "Deny"

    def test_unknown_session_id(self, modules, table):
        session_mod, authorizer = modules
        with patch.object(authorizer.session_mod, "read_session", return_value=None):
            result = authorizer.lambda_handler(_event("kca_session=nope"), None)
        assert _effect(result) == "Deny"

    def test_expired_session(self, modules, table):
        session_mod, authorizer = modules
        record = session_mod.create_session(
            user_id=USER_ID, display_name="", group_ids=[], scope="self",
            dynamodb_resource=table,
        )
        table.Table(TABLE_NAME).update_item(
            Key={"PK": f"SESSION#{record.session_id}", "SK": "SESSION"},
            UpdateExpression="SET #t = :past",
            ExpressionAttributeNames={"#t": "TTL"},
            ExpressionAttributeValues={":past": int(time.time()) - 10},
        )
        with patch.object(authorizer.session_mod, "_resource", return_value=table):
            result = authorizer.lambda_handler(
                _event(f"kca_session={record.session_id}"), None,
            )
        assert _effect(result) == "Deny"

    def test_session_without_a_user_id(self, modules, table):
        """A record with no identity must not produce an allow."""
        session_mod, authorizer = modules
        broken = authorizer.session_mod.SessionRecord(session_id="s", user_id="")
        with patch.object(authorizer.session_mod, "read_session", return_value=broken):
            result = authorizer.lambda_handler(_event("kca_session=s"), None)
        assert _effect(result) == "Deny"

    def test_deny_carries_no_identity_context(self, modules, table):
        _, authorizer = modules
        result = authorizer.lambda_handler(_event(), None)
        assert "context" not in result
        assert result["principalId"] == "anonymous"


class TestAllow:
    def test_live_session_allows_with_context(self, modules, table):
        session_mod, authorizer = modules
        record = session_mod.create_session(
            user_id=USER_ID, display_name="Vinicius", group_ids=[ADMIN_GROUP],
            scope="global", dynamodb_resource=table,
        )
        with patch.object(authorizer.session_mod, "_resource", return_value=table):
            result = authorizer.lambda_handler(
                _event(f"kca_session={record.session_id}"), None,
            )
        assert _effect(result) == "Allow"
        ctx = result["context"]
        assert ctx["userId"] == USER_ID
        assert ctx["displayName"] == "Vinicius"
        assert ctx["scope"] == "global"
        assert ctx["groupIds"] == ADMIN_GROUP
        assert ctx["csrfToken"] == record.csrf_token
        assert result["principalId"] == USER_ID

    def test_group_ids_travel_comma_separated(self, modules, table):
        session_mod, authorizer = modules
        record = session_mod.create_session(
            user_id=USER_ID, display_name="", group_ids=["g-a", "g-b"],
            scope="self", dynamodb_resource=table,
        )
        with patch.object(authorizer.session_mod, "_resource", return_value=table):
            result = authorizer.lambda_handler(
                _event(f"kca_session={record.session_id}"), None,
            )
        assert sorted(result["context"]["groupIds"].split(",")) == ["g-a", "g-b"]

    def test_lowercase_cookie_header_is_accepted(self, modules, table):
        """Some proxies normalise header names."""
        session_mod, authorizer = modules
        record = session_mod.create_session(
            user_id=USER_ID, display_name="", group_ids=[], scope="self",
            dynamodb_resource=table,
        )
        with patch.object(authorizer.session_mod, "_resource", return_value=table):
            result = authorizer.lambda_handler(
                _event(f"kca_session={record.session_id}", header_name="cookie"), None,
            )
        assert _effect(result) == "Allow"


class TestStaleGroupRefresh:
    def _stale_record(self, session_mod):
        return session_mod.SessionRecord(
            session_id="s", user_id=USER_ID, display_name="V",
            group_ids=(ADMIN_GROUP,), scope="global", csrf_token="c",
            groups_resolved_at=int(time.time()) - session_mod.GROUP_REFRESH_SECONDS - 1,
            expires_at=int(time.time()) + 3600,
        )

    def test_revoked_membership_narrows_the_scope(self, modules, table):
        """Requirement 6.3: losing the admin group loses the global scope."""
        session_mod, authorizer = modules
        stale = self._stale_record(authorizer.session_mod)
        with patch.object(authorizer.session_mod, "read_session", return_value=stale), \
             patch.object(authorizer.session_mod, "touch_groups") as touched, \
             patch("backend.session_authorizer.identity_mod.resolve_group_ids",
                   return_value=("some-other-group",)):
            result = authorizer.lambda_handler(_event("kca_session=s"), None)
        assert result["context"]["scope"] == "self"
        assert touched.called

    def test_failed_refresh_serves_the_stale_copy(self, modules, table):
        """Availability over freshness: a bad minute must not sign everyone out."""
        session_mod, authorizer = modules
        stale = self._stale_record(authorizer.session_mod)
        with patch.object(authorizer.session_mod, "read_session", return_value=stale), \
             patch.object(authorizer.session_mod, "touch_groups") as touched, \
             patch("backend.session_authorizer.identity_mod.resolve_group_ids",
                   return_value=()):
            result = authorizer.lambda_handler(_event("kca_session=s"), None)
        assert _effect(result) == "Allow"
        assert result["context"]["scope"] == "global"
        assert not touched.called

    def test_fresh_session_is_not_refreshed(self, modules, table):
        session_mod, authorizer = modules
        fresh = authorizer.session_mod.SessionRecord(
            session_id="s", user_id=USER_ID, group_ids=(ADMIN_GROUP,), scope="global",
            groups_resolved_at=int(time.time()), expires_at=int(time.time()) + 3600,
        )
        with patch.object(authorizer.session_mod, "read_session", return_value=fresh), \
             patch("backend.session_authorizer.identity_mod.resolve_group_ids") as resolve:
            authorizer.lambda_handler(_event("kca_session=s"), None)
        assert not resolve.called


class TestDenyIsTheDefault:
    @settings(max_examples=150, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(cookie=st.one_of(st.none(), st.text(max_size=120)))
    def test_property_6(self, modules, table, cookie):
        """No input short of a cookie naming a live session may Allow."""
        session_mod, authorizer = modules
        with patch.object(authorizer.session_mod, "read_session", return_value=None):
            result = authorizer.lambda_handler(_event(cookie), None)
        assert _effect(result) == "Deny"
