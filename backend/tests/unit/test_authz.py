"""Tests for the authorization matrix.

The matrix is the permission specification, so the test that matters most is the
one that walks every cell: a role either has a permission or it does not, and
that answer must be exactly what the code says. These assertions are meant to
fail when someone changes a grant without deciding to.
"""

from __future__ import annotations

import pytest

from app.core import authz


def test_every_role_has_a_full_permission_set():
    for role in authz.ROLES:
        granted = authz.permissions_for(role)
        assert granted, f"{role} has no permissions"
        assert granted <= set(authz.ALL_PERMISSIONS)


def test_roles_are_nested_viewer_editor_admin_owner():
    ordered = [authz.permissions_for(r) for r in authz.ROLES]
    for weaker, stronger in zip(ordered, ordered[1:]):
        assert weaker < stronger, "each role must strictly extend the one below it"


def test_viewer_can_read_and_nothing_else():
    assert authz.can("viewer", authz.SEARCH_READ)
    assert authz.can("viewer", authz.INSTANCE_READ)
    for forbidden in (
        authz.DOCUMENT_REVIEW,
        authz.CARD_EDIT,
        authz.CARD_APPROVE,
        authz.INSTANCE_DELETE,
        authz.MEMBER_MANAGE,
        authz.JOB_CANCEL,
    ):
        assert not authz.can("viewer", forbidden)


def test_editor_curates_but_cannot_administer():
    assert authz.can("editor", authz.DOCUMENT_INGEST)
    assert authz.can("editor", authz.CARD_EDIT)
    assert not authz.can("editor", authz.CARD_APPROVE)
    assert not authz.can("editor", authz.MEMBER_MANAGE)
    assert not authz.can("editor", authz.INSTANCE_DELETE)
    # An author/editor may kill a job they started (the endpoint narrows to
    # their own jobs unless they are an administrator).
    assert authz.can("editor", authz.JOB_CANCEL)


def test_admin_approves_but_cannot_delete_the_instance():
    assert authz.can("admin", authz.CARD_APPROVE)
    assert authz.can("admin", authz.SUGGESTION_RESOLVE)
    assert not authz.can("admin", authz.INSTANCE_DELETE)


def test_only_owner_may_delete_or_own_an_instance():
    assert authz.can("owner", authz.INSTANCE_DELETE)
    assert authz.can("owner", authz.INSTANCE_ADMIN)
    for role in ("viewer", "editor", "admin"):
        assert not authz.can(role, authz.INSTANCE_DELETE)


def test_unknown_role_has_no_permissions():
    assert authz.permissions_for("emperor") == set()
    assert not authz.can("emperor", authz.SEARCH_READ)


def test_unknown_permission_is_a_programming_error():
    with pytest.raises(KeyError):
        authz.can("owner", "card.teleport")


def test_require_raises_permission_denied_with_context():
    with pytest.raises(authz.PermissionDenied) as excinfo:
        authz.require("viewer", authz.CARD_APPROVE)
    assert excinfo.value.permission == authz.CARD_APPROVE
    assert excinfo.value.role == "viewer"


def test_max_role_picks_the_strongest_valid_role():
    assert authz.max_role("viewer", "admin") == "admin"
    assert authz.max_role(None, "editor") == "editor"
    assert authz.max_role("garbage", None) == "viewer"
    assert authz.max_role("owner", "viewer") == "owner"


def test_permissions_are_reported_in_declaration_order():
    ordered = authz.permissions_sorted("owner")
    assert ordered == [p for p in authz.ALL_PERMISSIONS if p in set(ordered)]


# ----------------------------------------------------------------------
# Request-scoped instance limit
# ----------------------------------------------------------------------
def test_unscoped_requests_are_unrestricted():
    authz.set_permitted_instances(None)
    assert authz.is_instance_permitted("kbi_anything")


def test_a_scoped_request_is_limited_to_its_instances():
    token = authz.set_permitted_instances(["kbi_a", "kbi_b"])
    try:
        assert authz.is_instance_permitted("kbi_a")
        assert not authz.is_instance_permitted("kbi_c")
    finally:
        authz.reset_permitted_instances(token)


def test_an_empty_scope_permits_nothing():
    token = authz.set_permitted_instances([])
    try:
        assert not authz.is_instance_permitted("kbi_a")
    finally:
        authz.reset_permitted_instances(token)
