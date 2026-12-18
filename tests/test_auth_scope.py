"""Tests for ``backend/auth/scope.py`` — the single authorization decision point.

The properties here are the security-critical ones. Scope resolution decides
whether a caller reads one user's data or the whole organization's, so the
tests assert not only that it works but that every failure mode narrows access
rather than widening it.
"""

from hypothesis import given, settings
from hypothesis import strategies as st

from backend.auth import scope as scope_mod

ADMIN_GROUP = "63dc9aca-80e1-7009-8612-5d824c1e48ab"
OTHER_GROUP = "f37c9a9a-80a1-7006-81dd-41e632794812"
USER_ID = "53ecfaaa-80a1-7073-9432-e0d2acdbd172"

# Group ids as they actually arrive: UUID-ish strings, plus the odd empty or
# whitespace entry a comma-split can produce.
_group_id = st.one_of(
    st.just(ADMIN_GROUP),
    st.just(OTHER_GROUP),
    st.text(max_size=40),
    st.just(""),
    st.just("   "),
)


class TestResolveScope:
    def test_admin_group_present_grants_global(self):
        assert scope_mod.resolve_scope(
            [OTHER_GROUP, ADMIN_GROUP], admin_group=ADMIN_GROUP,
        ) == scope_mod.SCOPE_GLOBAL

    def test_admin_group_absent_yields_self(self):
        assert scope_mod.resolve_scope(
            [OTHER_GROUP], admin_group=ADMIN_GROUP,
        ) == scope_mod.SCOPE_SELF

    def test_no_groups_yields_self(self):
        assert scope_mod.resolve_scope([], admin_group=ADMIN_GROUP) == scope_mod.SCOPE_SELF

    def test_none_groups_yields_self(self):
        assert scope_mod.resolve_scope(None, admin_group=ADMIN_GROUP) == scope_mod.SCOPE_SELF

    def test_unconfigured_admin_group_yields_self_even_for_group_members(self):
        """An unset admin group must not make everyone an administrator.

        The template parameter's pattern is meant to prevent this from ever
        reaching production, but the code must still fail closed.
        """
        assert scope_mod.resolve_scope([ADMIN_GROUP, OTHER_GROUP], admin_group="") == scope_mod.SCOPE_SELF

    def test_whitespace_admin_group_yields_self(self):
        assert scope_mod.resolve_scope([ADMIN_GROUP], admin_group="   ") == scope_mod.SCOPE_SELF

    def test_group_ids_are_trimmed_before_comparison(self):
        """A comma-split context value leaves whitespace; it must still match."""
        assert scope_mod.resolve_scope(
            [f"  {ADMIN_GROUP}  "], admin_group=ADMIN_GROUP,
        ) == scope_mod.SCOPE_GLOBAL

    def test_non_string_entries_are_ignored(self):
        assert scope_mod.resolve_scope(
            [None, 42, ADMIN_GROUP], admin_group=ADMIN_GROUP,
        ) == scope_mod.SCOPE_GLOBAL

    def test_admin_group_read_from_environment(self, monkeypatch):
        monkeypatch.setenv("ADMIN_GROUP_ID", ADMIN_GROUP)
        assert scope_mod.resolve_scope([ADMIN_GROUP]) == scope_mod.SCOPE_GLOBAL
        assert scope_mod.resolve_scope([OTHER_GROUP]) == scope_mod.SCOPE_SELF


class TestResolveScopeProperties:
    """Correctness properties 1 and 2 of the design document."""

    @settings(max_examples=200)
    @given(
        group_ids=st.lists(_group_id, max_size=8),
        admin_group=st.one_of(st.just(ADMIN_GROUP), st.just(""), st.text(max_size=40)),
    )
    def test_totality(self, group_ids, admin_group):
        """Property 1: every input returns a defined scope and never raises."""
        result = scope_mod.resolve_scope(group_ids, admin_group=admin_group)
        assert result in scope_mod.ALL_SCOPES

    @settings(max_examples=200)
    @given(
        group_ids=st.lists(_group_id, max_size=8),
        admin_group=st.one_of(st.just(ADMIN_GROUP), st.just(""), st.text(max_size=40)),
    )
    def test_no_escalation(self, group_ids, admin_group):
        """Property 2: global requires a non-empty admin group that is present."""
        result = scope_mod.resolve_scope(group_ids, admin_group=admin_group)
        if result == scope_mod.SCOPE_GLOBAL:
            assert admin_group.strip()
            assert any(
                isinstance(g, str) and g.strip() == admin_group.strip() for g in group_ids
            )


class TestVisibleUserIds:
    def test_global_sees_everything(self):
        assert scope_mod.visible_user_ids(scope_mod.SCOPE_GLOBAL, USER_ID) is None

    def test_self_sees_only_itself(self):
        assert scope_mod.visible_user_ids(scope_mod.SCOPE_SELF, USER_ID) == {USER_ID}

    def test_unknown_scope_is_treated_as_self(self):
        """An upstream bug must narrow access, not widen it."""
        assert scope_mod.visible_user_ids("administrator", USER_ID) == {USER_ID}
        assert scope_mod.visible_user_ids("", USER_ID) == {USER_ID}

    def test_empty_user_id_sees_nothing(self):
        assert scope_mod.visible_user_ids(scope_mod.SCOPE_SELF, "") == set()

    @settings(max_examples=100)
    @given(
        caller_scope=st.sampled_from(sorted(scope_mod.ALL_SCOPES) + ["bogus", ""]),
        user_id=st.text(min_size=1, max_size=40),
    )
    def test_subset_property(self, caller_scope, user_id):
        """Property 3: anything other than global is exactly the caller's own id."""
        visible = scope_mod.visible_user_ids(caller_scope, user_id)
        if caller_scope != scope_mod.SCOPE_GLOBAL:
            assert visible == {user_id}


class TestMayReadUser:
    def test_global_may_read_anyone(self):
        identity = scope_mod.CallerIdentity(user_id=USER_ID, scope=scope_mod.SCOPE_GLOBAL)
        assert scope_mod.may_read_user(identity, "someone-else") is True

    def test_self_may_read_itself(self):
        identity = scope_mod.CallerIdentity(user_id=USER_ID, scope=scope_mod.SCOPE_SELF)
        assert scope_mod.may_read_user(identity, USER_ID) is True

    def test_self_may_not_read_another(self):
        identity = scope_mod.CallerIdentity(user_id=USER_ID, scope=scope_mod.SCOPE_SELF)
        assert scope_mod.may_read_user(identity, "someone-else") is False


class TestCallerIdentity:
    def test_defaults_to_self_scope(self):
        assert scope_mod.CallerIdentity(user_id=USER_ID).scope == scope_mod.SCOPE_SELF

    def test_is_global_property(self):
        assert scope_mod.CallerIdentity(user_id=USER_ID, scope=scope_mod.SCOPE_GLOBAL).is_global
        assert not scope_mod.CallerIdentity(user_id=USER_ID).is_global
