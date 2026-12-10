"""Authentication and membership endpoints.

Two ways in, kept side by side:

* **Service key** (``POST /auth/login`` with an ``api_key``, or the
  ``X-API-Key`` header) — the machine credential. Unchanged on purpose: an
  upgrade must not break the scripts and integrations that use it.
* **Session** (``POST /auth/session`` with email + password) — a signed-in
  person, carried in an HttpOnly cookie backed by a server-side row.

``/auth/me`` answers "who am I and what may I do", and the instance member
endpoints let an owner or admin grant access to one knowledge base.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.core import authz
from app.core.config import settings
from app.core.security import (
    Principal,
    effective_role,
    get_api_key,
    get_principal,
)
from app.services import auth_sessions

router = APIRouter()


class SessionLogin(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=500)


class UserCreate(BaseModel):
    email: str
    password: str
    role: str = "viewer"
    display_name: Optional[str] = None


class MemberGrant(BaseModel):
    user_id: str
    role: str = "viewer"


def _cookie_kwargs(request: Request) -> Dict[str, Any]:
    # SameSite=Lax blocks cross-site POSTs while keeping a plain link into the
    # app working; Secure is set whenever the request arrived over HTTPS (the
    # proxy terminates TLS and forwards X-Forwarded-Proto).
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    return {
        "key": settings.session_cookie_name,
        "httponly": True,
        "samesite": "lax",
        "secure": secure,
        "path": "/",
        "max_age": settings.session_ttl_hours * 3600,
    }


# ----------------------------------------------------------------------
# Service key (unchanged contract)
# ----------------------------------------------------------------------
@router.post("/login")
def login(payload: Any = Body(default=None), principal: Principal = Depends(get_api_key)):
    """Validate the service key. Kept for the existing SPA and scripts.

    Accepts the body shapes already in use: a raw JSON string (what the SPA
    sends) and ``{"api_key": "..."}``. The credential itself is validated by the
    dependency from the header, so the body is only a compatibility shim.
    """
    return {"status": "ok", "principal": {"kind": principal.kind, "label": str(principal)}}


@router.get("/verify")
def verify(principal: Principal = Depends(get_api_key)):
    """Cheap liveness check for the credential currently in use."""
    return {
        "status": "ok",
        "kind": principal.kind,
        "role": principal.role,
        "email": principal.email,
    }


# ----------------------------------------------------------------------
# Sessions
# ----------------------------------------------------------------------
@router.post("/session")
def start_session(payload: SessionLogin, request: Request, response: Response):
    user = auth_sessions.authenticate(
        payload.email, payload.password,
        client_ip=getattr(request.state, "client_ip", None),
    )
    if user is None:
        # One message for "no such user" and "wrong password": distinguishing
        # them turns the login form into a user-enumeration oracle.
        raise HTTPException(status_code=401, detail="Email or password is incorrect.")
    token = auth_sessions.create_session(
        user["id"],
        user_agent=request.headers.get("user-agent"),
        client_ip=getattr(request.state, "client_ip", None),
    )
    response.set_cookie(value=token, **_cookie_kwargs(request))
    # Issue the double-submit token in the same response, so a signed-in client
    # has everything it needs for its first state-changing call.
    from app.core import csrf

    csrf_token = csrf.issue_token(response)
    return {
        "user": user,
        "permissions": authz.permissions_sorted(user["role"]),
        "csrf_token": csrf_token,
    }


@router.delete("/session")
def end_session(request: Request, response: Response):
    token = request.cookies.get(settings.session_cookie_name)
    if token:
        auth_sessions.revoke(token, reason="logout")
    response.delete_cookie(settings.session_cookie_name, path="/")
    return {"status": "signed_out"}


@router.get("/me")
def me(principal: Principal = Depends(get_principal), instance_id: Optional[str] = None):
    role = effective_role(principal, instance_id)
    return {
        "principal": {
            "kind": principal.kind,
            "label": str(principal),
            "user_id": principal.user_id,
            "email": principal.email,
            "deployment_role": principal.role,
        },
        "role": role,
        "permissions": authz.permissions_sorted(role),
    }



# ----------------------------------------------------------------------
# MCP OAuth 2.1 authorization server
# ----------------------------------------------------------------------
def _oauth_enabled() -> bool:
    from app.services import mcp_oauth

    return mcp_oauth.configured()


@router.get("/.well-known/oauth-authorization-server")
def oauth_server_metadata():
    """RFC 8414 metadata. Mounted under /api/v1/auth for routing simplicity; the
    deployment rewrites the well-known path to this route at the edge."""
    from fastapi import HTTPException

    from app.services import mcp_oauth

    if not _oauth_enabled():
        raise HTTPException(404, "OAuth is not configured")
    return mcp_oauth.authorization_server_metadata()


@router.post("/oauth2/register")
def oauth_register(payload: Dict[str, Any]):
    from fastapi import HTTPException

    from app.services import mcp_oauth

    if not _oauth_enabled():
        raise HTTPException(404, "OAuth is not configured")
    try:
        return mcp_oauth.register_client(payload)
    except mcp_oauth.RegistrationError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/oauth2/authorize")
def oauth_authorize(
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    code_challenge_method: str = "S256",
    resource: str = "",
    state: Optional[str] = None,
    principal: Principal = Depends(get_principal),
):
    """Issue a code to a signed-in principal.

    Consent is the act of signing in: in this deployment the authorization
    endpoint is reached by a browser that already carries a session, and the only
    scope available is read-only. A separate consent screen would add a click
    without adding a decision, so it is not built — the client is shown the exact
    resource it is being granted in the returned redirect.
    """
    from fastapi import HTTPException

    from app.services import mcp_oauth

    if not _oauth_enabled():
        raise HTTPException(404, "OAuth is not configured")
    try:
        return mcp_oauth.authorize(
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            resource=resource,
            subject=str(principal),
            state=state,
        )
    except mcp_oauth.OAuthError as exc:
        raise HTTPException(exc.status, {"error": exc.error, "detail": exc.description}) from exc


@router.post("/oauth2/token")
def oauth_token(
    grant_type: str = Body(..., embed=True),
    code: str = Body(..., embed=True),
    client_id: str = Body(..., embed=True),
    redirect_uri: str = Body(..., embed=True),
    code_verifier: str = Body(..., embed=True),
):
    from fastapi import HTTPException

    from app.services import mcp_oauth

    if not _oauth_enabled():
        raise HTTPException(404, "OAuth is not configured")
    if grant_type != "authorization_code":
        raise HTTPException(400, {"error": "unsupported_grant_type"})
    try:
        return mcp_oauth.exchange(
            code=code, client_id=client_id, redirect_uri=redirect_uri,
            code_verifier=code_verifier,
        )
    except mcp_oauth.OAuthError as exc:
        raise HTTPException(exc.status, {"error": exc.error, "detail": exc.description}) from exc


# ----------------------------------------------------------------------
# Users (deployment administration)
# ----------------------------------------------------------------------
@router.post("/users", status_code=201)
def create_user(
    payload: UserCreate,
    principal: Principal = Depends(get_principal),
):
    """Create a user. Restricted to a deployment owner/admin or the service key."""
    if not principal.is_service and authz.rank(principal.role) < authz.rank("admin"):
        raise HTTPException(status_code=403, detail="Only an administrator may create users.")
    try:
        return auth_sessions.create_user(
            payload.email,
            payload.password,
            role=payload.role,
            display_name=payload.display_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/users")
def list_users(principal: Principal = Depends(get_principal)):
    if not principal.is_service and authz.rank(principal.role) < authz.rank("admin"):
        raise HTTPException(status_code=403, detail="Only an administrator may list users.")
    from app.database import SessionLocal
    from app.models.sql.auth import AppUser

    db = SessionLocal()
    try:
        return {"users": [row.as_dict() for row in db.query(AppUser).order_by(AppUser.email).all()]}
    finally:
        db.close()
