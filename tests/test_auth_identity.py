"""Tests for ``backend/auth/identity.py`` — federated sign-in to IDC identity.

The property that carries the most weight is the last one: resolution must
never hand back the Cognito subject. Doing so would mint a session whose
identity matches no data partition, which the user experiences as a silently
empty dashboard -- precisely the bug this feature exists to delete.
"""

import importlib
from unittest.mock import MagicMock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

IDC_UUID = "53ecfaaa-80a1-7073-9432-e0d2acdbd172"
OTHER_UUID = "e33cda6a-2041-707e-ecc4-c9a31556fd66"
COGNITO_SUB = "a1b2c3d4-5678-90ab-cdef-111122223333"
STORE_ID = "d-94671e1709"


@pytest.fixture
def identity_mod(monkeypatch):
    monkeypatch.setenv("IDENTITY_STORE_ID", STORE_ID)
    monkeypatch.setenv("USER_NAMES_TABLE", "test-user-names")
    from backend.auth import identity as module

    return importlib.reload(module)


def _ddb_no_cache() -> MagicMock:
    client = MagicMock()
    client.query.return_value = {"Items": []}
    client.get_item.return_value = {}
    return client


class TestSubjectBranch:
    def test_subject_confirmed_by_the_directory_is_used_directly(self, identity_mod):
        idc = MagicMock()
        idc.describe_user.return_value = {"DisplayName": "Vinicius", "UserName": "vb"}
        ddb = _ddb_no_cache()
        user_id, display_name = identity_mod.resolve_idc_user_id(
            IDC_UUID, "someone@example.com", identity_client=idc, dynamodb_client=ddb,
        )
        assert user_id == IDC_UUID
        assert display_name == "Vinicius"
        idc.list_users.assert_not_called()

    def test_uuid_shaped_subject_is_never_trusted_without_confirmation(self, identity_mod):
        """A Cognito ``sub`` is a UUID too, so the shape alone proves nothing.

        Trusting it would key this user's data by an id no data partition uses,
        which the user would experience as a silently empty dashboard.
        """
        idc = MagicMock()
        idc.describe_user.side_effect = RuntimeError("ResourceNotFoundException")
        idc.list_users.return_value = {
            "Users": [{"UserId": IDC_UUID, "DisplayName": "V", "UserName": "v@e.com"}],
        }
        user_id, _ = identity_mod.resolve_idc_user_id(
            COGNITO_SUB, "v@e.com", identity_client=idc, dynamodb_client=_ddb_no_cache(),
        )
        assert user_id == IDC_UUID
        assert user_id != COGNITO_SUB
        idc.describe_user.assert_called_once()

    def test_confirmed_subject_with_no_names_falls_back_to_the_cache(self, identity_mod):
        idc = MagicMock()
        idc.describe_user.return_value = {"DisplayName": "", "UserName": ""}
        ddb = _ddb_no_cache()
        ddb.get_item.return_value = {"Item": {"displayName": {"S": "Cached"}}}
        _, display_name = identity_mod.resolve_idc_user_id(
            IDC_UUID, "a@b.com", identity_client=idc, dynamodb_client=ddb,
        )
        assert display_name == "Cached"


class TestEmailBranch:
    def test_non_uuid_subject_resolves_by_username_filter(self, identity_mod):
        idc = MagicMock()
        idc.list_users.return_value = {
            "Users": [{
                "UserId": IDC_UUID,
                "DisplayName": "Vinicius Batista",
                "UserName": "vinibat@example.com",
            }],
        }
        ddb = _ddb_no_cache()
        user_id, display_name = identity_mod.resolve_idc_user_id(
            "vinibat@example.com", "vinibat@example.com",
            identity_client=idc, dynamodb_client=ddb,
        )
        assert user_id == IDC_UUID
        assert display_name == "Vinicius Batista"
        idc.describe_user.assert_not_called()
        assert idc.list_users.call_args.kwargs["Filters"] == [
            {"AttributePath": "UserName", "AttributeValue": "vinibat@example.com"},
        ]

    def test_falls_back_to_paginated_email_match(self, identity_mod):
        """UserName and email do not always coincide in a directory."""
        idc = MagicMock()
        idc.list_users.return_value = {"Users": []}
        paginator = MagicMock()
        paginator.paginate.return_value = [{
            "Users": [
                {"UserId": OTHER_UUID, "Emails": [{"Value": "nope@example.com"}]},
                {
                    "UserId": IDC_UUID,
                    "DisplayName": "Vinicius",
                    "UserName": "vb",
                    "Emails": [{"Value": "Vinibat@Example.com"}],
                },
            ],
        }]
        idc.get_paginator.return_value = paginator
        ddb = _ddb_no_cache()

        user_id, _ = identity_mod.resolve_idc_user_id(
            "not-a-uuid", "vinibat@example.com", identity_client=idc, dynamodb_client=ddb,
        )
        assert user_id == IDC_UUID

    def test_resolved_mapping_is_cached(self, identity_mod):
        idc = MagicMock()
        idc.list_users.return_value = {
            "Users": [{"UserId": IDC_UUID, "DisplayName": "V", "UserName": "v@e.com"}],
        }
        ddb = _ddb_no_cache()
        identity_mod.resolve_idc_user_id(
            "sub", "v@e.com", identity_client=idc, dynamodb_client=ddb,
        )
        assert ddb.update_item.called
        key = ddb.update_item.call_args.kwargs["Key"]
        assert key == {"userId": {"S": IDC_UUID}}

    def test_cache_hit_skips_the_directory(self, identity_mod):
        idc = MagicMock()
        ddb = MagicMock()
        ddb.query.return_value = {"Items": [{"userId": {"S": IDC_UUID}}]}
        ddb.get_item.return_value = {"Item": {"displayName": {"S": "Cached"}}}

        user_id, display_name = identity_mod.resolve_idc_user_id(
            "sub", "v@e.com", identity_client=idc, dynamodb_client=ddb,
        )
        assert user_id == IDC_UUID
        assert display_name == "Cached"
        idc.list_users.assert_not_called()


class TestUnresolvable:
    def test_no_email_and_unconfirmable_subject_raises(self, identity_mod):
        idc = MagicMock()
        idc.describe_user.side_effect = RuntimeError("ResourceNotFoundException")
        with pytest.raises(identity_mod.IdentityResolutionError) as exc:
            identity_mod.resolve_idc_user_id(
                COGNITO_SUB, "", identity_client=idc, dynamodb_client=_ddb_no_cache(),
            )
        assert exc.value.code == "NoEmailInAssertion"

    def test_email_not_in_directory_raises(self, identity_mod):
        idc = MagicMock()
        idc.describe_user.side_effect = RuntimeError("ResourceNotFoundException")
        idc.list_users.return_value = {"Users": []}
        paginator = MagicMock()
        paginator.paginate.return_value = [{"Users": []}]
        idc.get_paginator.return_value = paginator

        with pytest.raises(identity_mod.IdentityResolutionError) as exc:
            identity_mod.resolve_idc_user_id(
                COGNITO_SUB, "ghost@example.com",
                identity_client=idc, dynamodb_client=_ddb_no_cache(),
            )
        assert exc.value.code == "UserNotInIdentityStore"

    @settings(max_examples=100, suppress_health_check=[HealthCheck.function_scoped_fixture])
    @given(
        subject=st.text(max_size=40),
        email=st.one_of(st.just(""), st.just("ghost@example.com")),
    )
    def test_never_returns_the_cognito_subject(self, identity_mod, subject, email):
        """Property 7: the result is an identity-store UUID or an exception."""
        idc = MagicMock()
        idc.describe_user.side_effect = RuntimeError("ResourceNotFoundException")
        idc.list_users.return_value = {"Users": []}
        paginator = MagicMock()
        paginator.paginate.return_value = [{"Users": []}]
        idc.get_paginator.return_value = paginator

        try:
            user_id, _ = identity_mod.resolve_idc_user_id(
                subject, email, identity_client=idc, dynamodb_client=_ddb_no_cache(),
            )
        except identity_mod.IdentityResolutionError:
            return
        # Nothing can resolve when the directory confirms nothing, so reaching
        # here at all would mean an id was invented.
        raise AssertionError(f"resolved {user_id!r} with an empty directory")


class TestResolveGroupIds:
    def test_paginates_memberships(self, identity_mod):
        idc = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [
            {"GroupMemberships": [{"GroupId": "g1"}, {"GroupId": "g2"}]},
            {"GroupMemberships": [{"GroupId": "g3"}]},
        ]
        idc.get_paginator.return_value = paginator
        assert identity_mod.resolve_group_ids(IDC_UUID, identity_client=idc) == ("g1", "g2", "g3")

    def test_access_denied_degrades_to_empty(self, identity_mod):
        """An empty tuple is what resolve_scope turns into the self scope."""
        idc = MagicMock()
        idc.get_paginator.side_effect = RuntimeError("AccessDeniedException")
        assert identity_mod.resolve_group_ids(IDC_UUID, identity_client=idc) == ()

    def test_no_store_configured_returns_empty(self, identity_mod, monkeypatch):
        monkeypatch.setenv("IDENTITY_STORE_ID", "")
        reloaded = importlib.reload(identity_mod)
        assert reloaded.resolve_group_ids(IDC_UUID, identity_client=MagicMock()) == ()
