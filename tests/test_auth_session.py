"""Tests for ``backend/auth/session.py`` — session and OAuth state records.

The single-use ``state`` property is the one that matters for security: it is
what stops a replayed callback from minting a second session off one
authorization code.
"""

import importlib
import time

import boto3
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from moto import mock_aws

TABLE_NAME = "test-analytics"
USER_ID = "53ecfaaa-80a1-7073-9432-e0d2acdbd172"
ADMIN_GROUP = "63dc9aca-80e1-7009-8612-5d824c1e48ab"


@pytest.fixture
def session_mod(monkeypatch):
    """Import the module with the table name set, and a mocked DynamoDB."""
    monkeypatch.setenv("ANALYTICS_TABLE", TABLE_NAME)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "sa-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")  # nosec B105 - moto fixture
    from backend.auth import session as module

    return importlib.reload(module)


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


class TestIdentifiers:
    def test_session_ids_are_unique_and_long(self, session_mod):
        ids = {session_mod.new_session_id() for _ in range(50)}
        assert len(ids) == 50
        assert all(len(i) >= 40 for i in ids)

    def test_fingerprint_is_stable_and_not_the_value(self, session_mod):
        sid = session_mod.new_session_id()
        fp = session_mod.session_fingerprint(sid)
        assert fp == session_mod.session_fingerprint(sid)
        assert fp not in sid
        assert len(fp) == 12

    def test_fingerprint_of_empty_is_empty(self, session_mod):
        assert session_mod.session_fingerprint("") == ""


class TestSessionLifecycle:
    def test_create_then_read_roundtrip(self, session_mod, table):
        record = session_mod.create_session(
            user_id=USER_ID,
            display_name="Vinicius",
            group_ids=[ADMIN_GROUP],
            scope="global",
            dynamodb_resource=table,
        )
        loaded = session_mod.read_session(record.session_id, dynamodb_resource=table)
        assert loaded is not None
        assert loaded.user_id == USER_ID
        assert loaded.display_name == "Vinicius"
        assert loaded.group_ids == (ADMIN_GROUP,)
        assert loaded.scope == "global"
        assert loaded.csrf_token == record.csrf_token

    def test_user_in_no_groups_roundtrips_as_empty(self, session_mod, table):
        """DynamoDB rejects an empty string set, so the attribute is absent."""
        record = session_mod.create_session(
            user_id=USER_ID, display_name="", group_ids=[], scope="self",
            dynamodb_resource=table,
        )
        loaded = session_mod.read_session(record.session_id, dynamodb_resource=table)
        assert loaded is not None
        assert loaded.group_ids == ()
        assert loaded.groups_resolved_at > 0  # "resolved, empty" not "never resolved"

    def test_read_unknown_session_is_none(self, session_mod, table):
        assert session_mod.read_session("nope", dynamodb_resource=table) is None

    def test_read_empty_session_id_is_none(self, session_mod, table):
        assert session_mod.read_session("", dynamodb_resource=table) is None

    def test_expired_session_is_none_even_before_ttl_sweep(self, session_mod, table):
        """DynamoDB TTL deletion is eventual, so expiry is enforced on read."""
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
        assert session_mod.read_session(record.session_id, dynamodb_resource=table) is None

    def test_delete_invalidates(self, session_mod, table):
        record = session_mod.create_session(
            user_id=USER_ID, display_name="", group_ids=[], scope="self",
            dynamodb_resource=table,
        )
        session_mod.delete_session(record.session_id, dynamodb_resource=table)
        assert session_mod.read_session(record.session_id, dynamodb_resource=table) is None

    def test_delete_is_idempotent(self, session_mod, table):
        session_mod.delete_session("never-existed", dynamodb_resource=table)

    def test_touch_groups_updates_membership_and_scope(self, session_mod, table):
        record = session_mod.create_session(
            user_id=USER_ID, display_name="", group_ids=[ADMIN_GROUP], scope="global",
            dynamodb_resource=table,
        )
        session_mod.touch_groups(record.session_id, [], "self", dynamodb_resource=table)
        loaded = session_mod.read_session(record.session_id, dynamodb_resource=table)
        assert loaded.group_ids == ()
        assert loaded.scope == "self"

    def test_groups_are_stale_after_the_refresh_window(self, session_mod):
        fresh = session_mod.SessionRecord(
            session_id="s", user_id=USER_ID, groups_resolved_at=int(time.time()),
        )
        stale = session_mod.SessionRecord(
            session_id="s", user_id=USER_ID,
            groups_resolved_at=int(time.time()) - session_mod.GROUP_REFRESH_SECONDS - 1,
        )
        assert fresh.groups_are_stale is False
        assert stale.groups_are_stale is True


class TestStateSingleUse:
    def test_put_then_consume_returns_the_verifier(self, session_mod, table):
        session_mod.put_state("st-1", "verifier-1", "/dashboard", dynamodb_resource=table)
        consumed = session_mod.consume_state("st-1", dynamodb_resource=table)
        assert consumed == {"codeVerifier": "verifier-1", "returnTo": "/dashboard"}

    def test_second_consume_fails(self, session_mod, table):
        """Property 4: a replayed callback never reaches the token exchange."""
        session_mod.put_state("st-2", "verifier-2", "/", dynamodb_resource=table)
        assert session_mod.consume_state("st-2", dynamodb_resource=table) is not None
        assert session_mod.consume_state("st-2", dynamodb_resource=table) is None

    def test_unknown_state_is_none(self, session_mod, table):
        assert session_mod.consume_state("never-issued", dynamodb_resource=table) is None

    def test_empty_state_is_none(self, session_mod, table):
        assert session_mod.consume_state("", dynamodb_resource=table) is None

    def test_expired_state_is_none(self, session_mod, table):
        session_mod.put_state("st-3", "v", "/", dynamodb_resource=table)
        table.Table(TABLE_NAME).update_item(
            Key={"PK": "OAUTHSTATE#st-3", "SK": "STATE"},
            UpdateExpression="SET #t = :past",
            ExpressionAttributeNames={"#t": "TTL"},
            ExpressionAttributeValues={":past": int(time.time()) - 10},
        )
        assert session_mod.consume_state("st-3", dynamodb_resource=table) is None

    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(attempts=st.integers(min_value=1, max_value=8))
    def test_at_most_one_consumption_succeeds(self, session_mod, table, attempts):
        """Property 4, generalised over any number of replays."""
        state = f"st-prop-{attempts}"
        session_mod.put_state(state, "v", "/", dynamodb_resource=table)
        successes = sum(
            1 for _ in range(attempts)
            if session_mod.consume_state(state, dynamodb_resource=table) is not None
        )
        assert successes == 1


class TestParseCookies:
    def test_parses_multiple(self, session_mod):
        parsed = session_mod.parse_cookies("kca_session=abc; kca_csrf=def")
        assert parsed == {"kca_session": "abc", "kca_csrf": "def"}

    def test_tolerates_malformed_without_raising(self, session_mod):
        """A malformed header must deny, not crash the authorizer."""
        assert session_mod.parse_cookies("garbage") == {}
        assert session_mod.parse_cookies("=novalue; k=v") == {"k": "v"}
        assert session_mod.parse_cookies("") == {}
        assert session_mod.parse_cookies(None) == {}

    def test_handles_values_containing_equals(self, session_mod):
        assert session_mod.parse_cookies("k=a=b")["k"] == "a=b"

    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(header=st.text(max_size=200))
    def test_never_raises(self, session_mod, header):
        assert isinstance(session_mod.parse_cookies(header), dict)
