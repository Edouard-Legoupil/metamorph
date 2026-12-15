"""A minimal OAuth 2.1 authorization server for the MCP surface.

Why a home-grown one: the deployment has no JWT library, and the protocol surface
this needs is small and well-specified. Rather than add a dependency that brings
its own opinions about storage and sessions, this module implements exactly the
parts the protocol requires and refuses everything else:

* **RFC 8414** authorization-server metadata, and the RFC 9728 protected-resource
  metadata the MCP client probes.
* **RFC 7591** dynamic client registration, bounded in number and validated.
* **RFC 7636** PKCE — **S256 only**; `plain` is refused, because a public client
  with `plain` PKCE has no meaningful protection.
* Authorization-code grant with a short-lived code, a bound redirect URI, and a
  resource audience (RFC 8707) so a token minted for one knowledge base's MCP
  endpoint is refused by another's.

What it deliberately does not do: client credentials, implicit, password grants,
or scopes beyond `mcp:read` (the MCP server is read-only). Each of those is a
surface without a use here.

Storage is in-process. That is the honest limitation: two API workers do not
share registrations or codes, so an operator running multiple workers must either
pin one worker for the OAuth endpoints or front them with a single instance. The
module says so in :func:`limitations` rather than pretending otherwise.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.core import runtime_settings

log = logging.getLogger(__name__)

TOKEN_TTL_SECONDS = int(os.getenv("MCP_OAUTH_TOKEN_TTL", "3600"))
CODE_TTL_SECONDS = int(os.getenv("MCP_OAUTH_CODE_TTL", "300"))
MAX_CLIENTS = int(os.getenv("MCP_OAUTH_MAX_CLIENTS", "200"))


def _refresh_settings() -> None:
    global TOKEN_TTL_SECONDS, CODE_TTL_SECONDS, MAX_CLIENTS
    TOKEN_TTL_SECONDS = runtime_settings.get_int("MCP_OAUTH_TOKEN_TTL", 3600)
    CODE_TTL_SECONDS = runtime_settings.get_int("MCP_OAUTH_CODE_TTL", 300)
    MAX_CLIENTS = runtime_settings.get_int("MCP_OAUTH_MAX_CLIENTS", 200)


runtime_settings.register(_refresh_settings)
SCOPE = "mcp:read"


def _signing_key() -> bytes:
    key = os.getenv("MCP_OAUTH_SIGNING_KEY") or os.getenv("SECRET_KEY") or "devsecret"
    return key.encode("utf-8")


def configured() -> bool:
    """OAuth is offered only when an operator has pointed at a public URL."""
    return bool(os.getenv("MCP_OAUTH_ISSUER_URL"))


def issuer() -> str:
    return (os.getenv("MCP_OAUTH_ISSUER_URL") or "").rstrip("/")


# ----------------------------------------------------------------------
# JWT (HS256), standard library only
# ----------------------------------------------------------------------
def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def sign_jwt(claims: Dict[str, Any]) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    segments = [
        _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8")),
        _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8")),
    ]
    signing_input = ".".join(segments).encode("ascii")
    signature = hmac.new(_signing_key(), signing_input, hashlib.sha256).digest()
    return ".".join(segments + [_b64url(signature)])


def verify_jwt(token: str) -> Optional[Dict[str, Any]]:
    """Verify signature and expiry. Returns the claims, or None."""
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
    except ValueError:
        return None
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected = hmac.new(_signing_key(), signing_input, hashlib.sha256).digest()
    try:
        presented = _b64url_decode(signature_b64)
    except Exception:
        return None
    if not hmac.compare_digest(expected, presented):
        return None
    try:
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(payload_b64))
    except Exception:
        return None
    if header.get("alg") != "HS256":
        return None
    if not isinstance(claims, dict):
        return None
    if claims.get("exp") is not None and float(claims["exp"]) < time.time():
        return None
    return claims


# ----------------------------------------------------------------------
# PKCE
# ----------------------------------------------------------------------
def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return _b64url(digest)


def verify_pkce(verifier: str, challenge: str) -> bool:
    if not verifier or not challenge:
        return False
    return hmac.compare_digest(pkce_challenge(verifier), challenge)


# ----------------------------------------------------------------------
# State
# ----------------------------------------------------------------------
@dataclass
class Client:
    client_id: str
    redirect_uris: List[str]
    client_name: str = ""
    created_at: float = field(default_factory=time.time)


@dataclass
class Code:
    code: str
    client_id: str
    redirect_uri: str
    challenge: str
    resource: str
    subject: str
    scope: str
    expires_at: float


_CLIENTS: Dict[str, Client] = {}
_CODES: Dict[str, Code] = {}


def reset() -> None:
    """Drop all in-process state. For tests and for a deliberate re-arm."""
    _CLIENTS.clear()
    _CODES.clear()


def _cleanup() -> None:
    now = time.time()
    for code in [k for k, v in _CODES.items() if v.expires_at < now]:
        _CODES.pop(code, None)


# ----------------------------------------------------------------------
# Metadata
# ----------------------------------------------------------------------
def authorization_server_metadata() -> Dict[str, Any]:
    base = issuer()
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth2/authorize",
        "token_endpoint": f"{base}/oauth2/token",
        "registration_endpoint": f"{base}/oauth2/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [SCOPE],
    }


def protected_resource_metadata(resource_url: str) -> Dict[str, Any]:
    return {
        "resource": resource_url,
        "authorization_servers": [issuer()],
        "bearer_methods_supported": ["header"],
        "scopes_supported": [SCOPE],
    }


# ----------------------------------------------------------------------
# Dynamic client registration (RFC 7591)
# ----------------------------------------------------------------------
class RegistrationError(ValueError):
    pass


def register_client(body: Dict[str, Any]) -> Dict[str, Any]:
    _cleanup()
    if len(_CLIENTS) >= MAX_CLIENTS:
        raise RegistrationError("too many registered clients")
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        raise RegistrationError("redirect_uris is required")
    for uri in uris:
        if not isinstance(uri, str) or not uri.startswith(("http://", "https://")):
            raise RegistrationError(f"redirect_uri must be an absolute http(s) URL: {uri!r}")
        if uri.startswith("http://") and not uri.startswith(("http://127.0.0.1", "http://localhost")):
            # Plain HTTP is acceptable only for a loopback client; anywhere else
            # the code would travel in clear text.
            raise RegistrationError("http redirect_uris are allowed only for loopback clients")

    client_id = f"mcp_{secrets.token_urlsafe(16)}"
    _CLIENTS[client_id] = Client(
        client_id=client_id,
        redirect_uris=[str(uri) for uri in uris],
        client_name=str(body.get("client_name") or "")[:120],
    )
    return {
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "redirect_uris": _CLIENTS[client_id].redirect_uris,
        "client_name": _CLIENTS[client_id].client_name,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


def get_client(client_id: str) -> Optional[Client]:
    return _CLIENTS.get(client_id)


# ----------------------------------------------------------------------
# Authorization and token
# ----------------------------------------------------------------------
class OAuthError(ValueError):
    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


def authorize(
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    code_challenge_method: str,
    resource: str,
    subject: str,
    state: Optional[str] = None,
) -> Dict[str, Any]:
    """Issue an authorization code. The caller renders consent first."""
    _cleanup()
    client = get_client(client_id)
    if client is None:
        raise OAuthError("invalid_client", "unknown client_id")
    if redirect_uri not in client.redirect_uris:
        # RFC 6749 §10.6: an unregistered redirect must never be honoured, or the
        # code can be delivered to an attacker's URL.
        raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
    if (code_challenge_method or "").upper() != "S256":
        raise OAuthError("invalid_request", "PKCE code_challenge_method must be S256")
    if not code_challenge or len(code_challenge) < 32:
        raise OAuthError("invalid_request", "a PKCE code_challenge is required")
    if not resource:
        raise OAuthError("invalid_target", "resource is required (RFC 8707)")

    code = secrets.token_urlsafe(32)
    _CODES[code] = Code(
        code=code,
        client_id=client_id,
        redirect_uri=redirect_uri,
        challenge=code_challenge,
        resource=resource,
        subject=subject,
        scope=SCOPE,
        expires_at=time.time() + CODE_TTL_SECONDS,
    )
    params = {"code": code}
    if state:
        params["state"] = state
    query = "&".join(f"{k}={v}" for k, v in params.items())
    return {"redirect_to": f"{redirect_uri}{'&' if '?' in redirect_uri else '?'}{query}"}


def exchange(
    *, code: str, client_id: str, redirect_uri: str, code_verifier: str
) -> Dict[str, Any]:
    _cleanup()
    entry = _CODES.get(code)
    if entry is None:
        raise OAuthError("invalid_grant", "unknown or expired authorization code")
    if entry.client_id != client_id:
        raise OAuthError("invalid_grant", "code was issued to a different client")
    if entry.redirect_uri != redirect_uri:
        raise OAuthError("invalid_grant", "redirect_uri does not match the authorization request")
    if not verify_pkce(code_verifier, entry.challenge):
        raise OAuthError("invalid_grant", "PKCE verification failed")

    # Single use: a replayed code must fail even if the TTL has not elapsed.
    _CODES.pop(code, None)

    now = int(time.time())
    claims = {
        "iss": issuer(),
        "sub": entry.subject,
        "aud": entry.resource,
        "scope": entry.scope,
        "iat": now,
        "exp": now + TOKEN_TTL_SECONDS,
    }
    return {
        "access_token": sign_jwt(claims),
        "token_type": "Bearer",
        "expires_in": TOKEN_TTL_SECONDS,
        "scope": entry.scope,
    }


def verify_access_token(token: str, *, expected_resource: str) -> Optional[Dict[str, Any]]:
    """Verify a bearer token and its audience. Returns claims, or None.

    The audience check is what makes instance isolation hold at the MCP layer: a
    token minted for instance A's resource URI is refused by instance B.
    """
    claims = verify_jwt(token)
    if claims is None:
        return None
    if claims.get("iss") != issuer():
        return None
    if claims.get("aud") != expected_resource:
        return None
    if SCOPE not in str(claims.get("scope") or "").split():
        return None
    return claims


def limitations() -> Dict[str, Any]:
    return {
        "configured": configured(),
        "storage": "in-process",
        "note": (
            "Registrations and codes live in this process. With more than one API "
            "worker, pin the OAuth endpoints to a single worker or front them with "
            "one instance. Tokens themselves are stateless and verify anywhere the "
            "same signing key is set."
        ),
        "grants": ["authorization_code"],
        "pkce": ["S256"],
        "scopes": [SCOPE],
    }
