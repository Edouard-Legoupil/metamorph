"""The authorization matrix: who may do what.

This module IS the permission specification. Roles and permissions are declared
once, the role→permission table is data, and ``tests/unit/test_authz.py`` asserts
every cell of it. A change to who may do what is therefore a one-line diff here
plus the matching test change, not a hunt through endpoints for ad-hoc role
checks.

Two principals exist:

* **service** — the deployment's ``X-API-Key``. It is the machine credential the
  crawler, the scheduler and an operator's script use, so it holds every
  permission on every instance. Treating it as anything less would break every
  existing integration on upgrade.
* **session** — a signed-in person. Their effective role on an instance is the
  highest of their deployment role and their membership role, so an instance
  owner can administer their own knowledge base without being a deployment admin.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Dict, FrozenSet, Iterable, Optional, Set

# Roles, weakest to strongest. Order matters for "max".
ROLES = ("viewer", "editor", "admin", "owner")
_RANK = {role: index for index, role in enumerate(ROLES)}

# Permissions. Dot-namespaced and stable: they are returned to clients in the
# team/instance payloads, so renaming one is a breaking API change.
INSTANCE_READ = "instance.read"
INSTANCE_UPDATE = "instance.update"
INSTANCE_DELETE = "instance.delete"
INSTANCE_ADMIN = "instance.admin"
MEMBER_READ = "member.read"
MEMBER_MANAGE = "member.manage"
SOURCE_MANAGE = "source.manage"
ONTOLOGY_UPDATE = "ontology.update"
DOCUMENT_REVIEW = "document.review"
DOCUMENT_INGEST = "document.ingest"
DOCUMENT_EXTRACT = "document.extract"
CARD_EDIT = "card.edit"
CARD_APPROVE = "card.approve"
CARD_LOCK = "card.lock"
SUGGESTION_RESOLVE = "suggestion.resolve"
RELATION_MANAGE = "relation.manage"
SEARCH_READ = "search.read"
PULSE_READ = "pulse.read"
JOB_CANCEL = "job.cancel"

ALL_PERMISSIONS: tuple = (
    INSTANCE_READ,
    INSTANCE_UPDATE,
    INSTANCE_DELETE,
    INSTANCE_ADMIN,
    MEMBER_READ,
    MEMBER_MANAGE,
    SOURCE_MANAGE,
    ONTOLOGY_UPDATE,
    DOCUMENT_REVIEW,
    DOCUMENT_INGEST,
    DOCUMENT_EXTRACT,
    CARD_EDIT,
    CARD_APPROVE,
    CARD_LOCK,
    SUGGESTION_RESOLVE,
    RELATION_MANAGE,
    SEARCH_READ,
    PULSE_READ,
    JOB_CANCEL,
)

_VIEWER: Set[str] = {
    INSTANCE_READ,
    MEMBER_READ,
    SEARCH_READ,
    PULSE_READ,
}

_EDITOR: Set[str] = _VIEWER | {
    DOCUMENT_REVIEW,
    DOCUMENT_INGEST,
    DOCUMENT_EXTRACT,
    CARD_EDIT,
    CARD_LOCK,
    RELATION_MANAGE,
    JOB_CANCEL,
}

_ADMIN: Set[str] = _EDITOR | {
    INSTANCE_UPDATE,
    MEMBER_MANAGE,
    SOURCE_MANAGE,
    ONTOLOGY_UPDATE,
    CARD_APPROVE,
    SUGGESTION_RESOLVE,
}

_OWNER: Set[str] = _ADMIN | {INSTANCE_DELETE, INSTANCE_ADMIN}

ROLE_PERMISSIONS: Dict[str, Set[str]] = {
    "viewer": _VIEWER,
    "editor": _EDITOR,
    "admin": _ADMIN,
    "owner": _OWNER,
}


class PermissionDenied(Exception):
    """Raised when a principal lacks a permission."""

    def __init__(self, permission: str, role: Optional[str]):
        self.permission = permission
        self.role = role
        super().__init__(f"role {role!r} may not {permission}")


def rank(role: Optional[str]) -> int:
    return _RANK.get((role or "").lower(), -1)


def max_role(*roles: Optional[str]) -> str:
    """The strongest valid role among the arguments (``viewer`` if none)."""
    best = "viewer"
    for role in roles:
        if role and rank(role) > rank(best):
            best = role.lower()
    return best


def permissions_for(role: Optional[str]) -> Set[str]:
    return set(ROLE_PERMISSIONS.get((role or "").lower(), set()))


def can(role: Optional[str], permission: str) -> bool:
    if permission not in ALL_PERMISSIONS:
        # An unknown permission is a programming error; failing closed is the
        # only safe answer, and the assertion makes it visible in tests.
        raise KeyError(f"unknown permission {permission!r}")
    return permission in permissions_for(role)


def require(role: Optional[str], permission: str) -> None:
    if not can(role, permission):
        raise PermissionDenied(permission, role)


def permissions_sorted(role: Optional[str]) -> Iterable[str]:
    """Stable order for the API: declaration order, not set order."""
    granted = permissions_for(role)
    return [p for p in ALL_PERMISSIONS if p in granted]


# ----------------------------------------------------------------------
# Request-scoped instance scope (the choke-point guarantee)
# ----------------------------------------------------------------------
# Set by the principal dependency for a signed-in person; None means "not
# limited" (a service principal, or code running outside a request such as the
# pipeline or a script). The session helper checks it before opening a database,
# so a route that forgets its permission decorator still cannot cross a boundary.
_PERMITTED_INSTANCES: ContextVar[Optional[FrozenSet[str]]] = ContextVar(
    "permitted_instances", default=None
)


def set_permitted_instances(instance_ids: Optional[Iterable[str]]):
    """Scope this request to a set of instances (None = unrestricted)."""
    value = None if instance_ids is None else frozenset(instance_ids)
    return _PERMITTED_INSTANCES.set(value)


def reset_permitted_instances(token) -> None:
    try:
        _PERMITTED_INSTANCES.reset(token)
    except Exception:
        # A token from a different context cannot be reset; ignore rather than
        # fail a request during teardown.
        pass


def permitted_instances() -> Optional[FrozenSet[str]]:
    return _PERMITTED_INSTANCES.get()


def is_instance_permitted(instance_id: str) -> bool:
    permitted = _PERMITTED_INSTANCES.get()
    return permitted is None or instance_id in permitted
