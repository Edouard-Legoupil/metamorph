"""Authentication: one service credential, plus signed-in people.

Two principals, one dependency
------------------------------
Every route already depended on ``get_api_key`` and passed the key string on as
``actor=...``. Rather than rewrite 230 call sites, the dependency now returns a
:class:`Principal`, which *is* a ``str`` (its value is a stable actor label). So
``actor=api_key`` keeps working and starts recording a person's email instead of
the raw key, with no change at the call site.

* A valid ``X-API-Key`` yields a **service** principal holding every permission
  (it is the machine credential the scheduler and operator scripts use).
* A valid session cookie yields a **session** principal whose role is resolved
  per instance from deployment role + membership.

The service key stays supported on purpose: this is an additive change, and a
deployment that upgrades must not lose the credential its integrations use.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from typing import Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security.api_key import APIKeyHeader

from app.core import authz
from app.core.config import settings

log = logging.getLogger(__name__)

API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)

SERVICE_ACTOR = "service"


class Principal(str):
    """An authenticated caller.

    Subclasses ``str`` so it can be used as the ``actor`` label anywhere a plain
    string was expected (audit rows, service calls). The extra attributes say
    *who* it is and *what* it may do.
    """

    kind: str
    user_id: Optional[str]
    email: Optional[str]
    role: Optional[str]

    def __new__(
        cls,
        label: str,
        *,
        kind: str,
        user_id: Optional[str] = None,
        email: Optional[str] = None,
        role: Optional[str] = None,
    ) -> "Principal":
        obj = super().__new__(cls, label)
        obj.kind = kind
        obj.user_id = user_id
        obj.email = email
        obj.role = role
        return obj

    @property
    def label(self) -> str:
        return str(self)

    @property
    def is_service(self) -> bool:
        return self.kind == "service"


SERVICE_PRINCIPAL = Principal(
    SERVICE_ACTOR, kind="service", role="owner"
)


def hash_password(password: str) -> str:
    """Hash a password for storage with bcrypt."""
    import bcrypt

    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, hashed: str) -> bool:
    """Check a password against a stored hash, never raising on bad input."""
    import bcrypt

    if not hashed:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def hash_session_token(token: str) -> str:
    """The stored form of a session token: keyed, so a DB leak is not a login."""
    return hmac.new(
        settings.secret_key.encode("utf-8"), token.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def _service_key_valid(candidate: Optional[str]) -> bool:
    if not candidate:
        return False
    # Constant-time comparison per key: a short-circuiting `in` on a list leaks
    # position information through timing.
    for key in settings.mcp_api_keys:
        if hmac.compare_digest(candidate, key):
            return True
    return False


def _scope_instances(principal: Principal) -> None:
    """Record which knowledge bases this person may reach.

    A deployment admin or owner sees every instance; anyone else sees only the
    instances they are an active member of. The scope is enforced by
    ``services.kb.session.instance_session``, so it holds even for a route that
    forgets its own permission check.
    """
    if not principal.user_id:
        authz.set_permitted_instances(frozenset())
        return
    if authz.rank(principal.role) >= authz.rank("admin"):
        authz.set_permitted_instances(None)
        return
    from app.services import auth_sessions

    authz.set_permitted_instances(auth_sessions.instance_ids_for(principal.user_id))


def _session_principal(request: Request) -> Optional[Principal]:
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        return None
    # Imported lazily: the session service imports models, and this module is
    # imported by nearly everything.
    from app.services import auth_sessions

    session = auth_sessions.resolve(token)
    if session is None:
        return None
    user = session["user"]
    request.state.principal = Principal(
        f"user:{user['email']}",
        kind="session",
        user_id=user["id"],
        email=user["email"],
        role=user["role"],
    )
    return request.state.principal


async def get_principal(
    request: Request,
    api_key_header: Optional[str] = Depends(API_KEY_HEADER),
) -> Principal:
    """Authenticate the caller: service key first, then session cookie."""
    if _service_key_valid(api_key_header):
        request.state.principal = SERVICE_PRINCIPAL
        # A service principal is unrestricted; make that explicit rather than
        # relying on a previous request's scope not leaking in.
        authz.set_permitted_instances(None)
        return SERVICE_PRINCIPAL

    session = _session_principal(request)
    if session is not None:
        _scope_instances(session)
        return session

    log.warning(
        "authentication failed: path=%s header_present=%s cookie_present=%s",
        request.url.path,
        api_key_header is not None,
        bool(request.cookies.get(settings.session_cookie_name)),
    )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Authentication required. Provide X-API-Key or sign in.",
        headers={"WWW-Authenticate": "Session, ApiKey"},
    )


# Backwards-compatible name. Every existing route depends on this; it now
# returns a Principal (a str) instead of the raw key.
get_api_key = get_principal


def effective_role(principal: Principal, instance_id: Optional[str] = None) -> str:
    """The role this principal holds on ``instance_id``.

    Service principals are owners everywhere. A person's role is the stronger of
    their deployment role and their membership role on that instance, so an
    instance owner need not be a deployment admin.
    """
    if principal.kind == "service":
        return "owner"
    if not principal.user_id:
        return "viewer"
    membership_role = None
    if instance_id:
        from app.services import auth_sessions

        membership_role = auth_sessions.membership_role(instance_id, principal.user_id)
    return authz.max_role(principal.role, membership_role)


def require_permission(permission: str, instance_id: Optional[str] = None):
    """FastAPI dependency factory: authenticate, then authorize.

    ``instance_id`` may be a literal or ``"{instance_id}"``, in which case the
    value is read from the path — that is what makes a route-level guard possible
    without the handler passing it.
    """

    async def dependency(
        request: Request, principal: Principal = Depends(get_principal)
    ) -> Principal:
        resolved = instance_id
        if resolved and resolved.startswith("{"):
            resolved = request.path_params.get(resolved.strip("{}"))
        role = effective_role(principal, resolved)
        try:
            authz.require(role, permission)
        except authz.PermissionDenied as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role {role!r} may not perform {permission}.",
            ) from exc
        return principal

    return dependency
