"""OAuth 2.1 for MCP: metadata, registration, PKCE, and audience binding.

The protocol properties that matter, each with a test: S256 only, an unregistered
redirect refused, a code single-use, and a token for one knowledge base's MCP
endpoint refused by another's.
"""

from __future__ import annotations

import pytest

from app.services import mcp_oauth


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("MCP_OAUTH_ISSUER_URL", "https://kb.example.org")
    monkeypatch.setenv("SECRET_KEY", "test-signing-key-not-a-real-secret")
    mcp_oauth.reset()
    yield
    mcp_oauth.reset()


def _register():
    return mcp_oauth.register_client(
        {"client_name": "probe", "redirect_uris": ["http://127.0.0.1:9999/callback"]}
    )


# ----------------------------------------------------------------------
# JWT
# ----------------------------------------------------------------------
def test_a_signed_token_verifies():
    token = mcp_oauth.sign_jwt({"sub": "user:a@b.c", "exp": 9999999999})
    claims = mcp_oauth.verify_jwt(token)
    assert claims and claims["sub"] == "user:a@b.c"


def test_a_tampered_token_is_refused():
    token = mcp_oauth.sign_jwt({"sub": "user:a@b.c"})
    header, payload, signature = token.split(".")
    forged = f"{header}.{payload}x.{signature}"
    assert mcp_oauth.verify_jwt(forged) is None


def test_an_expired_token_is_refused():
    token = mcp_oauth.sign_jwt({"sub": "x", "exp": 1})
    assert mcp_oauth.verify_jwt(token) is None


def test_a_token_signed_with_another_key_is_refused(monkeypatch):
    token = mcp_oauth.sign_jwt({"sub": "x", "exp": 9999999999})
    monkeypatch.setenv("SECRET_KEY", "a-different-key")
    assert mcp_oauth.verify_jwt(token) is None


# ----------------------------------------------------------------------
# PKCE
# ----------------------------------------------------------------------
def test_s256_challenge_matches_its_verifier():
    verifier = "a" * 64
    challenge = mcp_oauth.pkce_challenge(verifier)
    assert mcp_oauth.verify_pkce(verifier, challenge) is True


def test_a_wrong_verifier_fails():
    challenge = mcp_oauth.pkce_challenge("correct-verifier-1234567890")
    assert mcp_oauth.verify_pkce("wrong-verifier-1234567890", challenge) is False


# ----------------------------------------------------------------------
# Registration
# ----------------------------------------------------------------------
def test_registration_returns_a_client_id():
    registered = _register()
    assert registered["client_id"].startswith("mcp_")
    assert registered["token_endpoint_auth_method"] == "none"


def test_registration_without_redirect_uris_is_refused():
    with pytest.raises(mcp_oauth.RegistrationError):
        mcp_oauth.register_client({})


def test_plain_http_redirect_is_allowed_only_for_loopback():
    with pytest.raises(mcp_oauth.RegistrationError):
        mcp_oauth.register_client({"redirect_uris": ["http://evil.example.com/cb"]})
    # Loopback is fine.
    mcp_oauth.register_client({"redirect_uris": ["http://localhost:1234/cb"]})


# ----------------------------------------------------------------------
# Authorization and exchange
# ----------------------------------------------------------------------
def _authorize(client, *, resource="https://kb.example.org/mcp/v1", verifier="v" * 64):
    return mcp_oauth.authorize(
        client_id=client["client_id"],
        redirect_uri=client["redirect_uris"][0],
        code_challenge=mcp_oauth.pkce_challenge(verifier),
        code_challenge_method="S256",
        resource=resource,
        subject="user:a@b.c",
    )


def test_authorize_redirects_with_a_code():
    client = _register()
    out = _authorize(client)
    assert out["redirect_to"].startswith(client["redirect_uris"][0])
    assert "code=" in out["redirect_to"]


def test_plain_pkce_is_refused():
    client = _register()
    with pytest.raises(mcp_oauth.OAuthError):
        mcp_oauth.authorize(
            client_id=client["client_id"],
            redirect_uri=client["redirect_uris"][0],
            code_challenge="abc",
            code_challenge_method="plain",
            resource="https://kb.example.org/mcp/v1",
            subject="u",
        )


def test_an_unregistered_redirect_is_refused():
    client = _register()
    with pytest.raises(mcp_oauth.OAuthError):
        mcp_oauth.authorize(
            client_id=client["client_id"],
            redirect_uri="https://attacker.example/cb",
            code_challenge=mcp_oauth.pkce_challenge("v" * 64),
            code_challenge_method="S256",
            resource="https://kb.example.org/mcp/v1",
            subject="u",
        )


def test_exchange_issues_a_token_bound_to_the_resource():
    client = _register()
    verifier = "v" * 64
    out = _authorize(client, resource="https://kb.example.org/mcp/v1", verifier=verifier)
    code = out["redirect_to"].split("code=")[1]
    tokens = mcp_oauth.exchange(
        code=code, client_id=client["client_id"],
        redirect_uri=client["redirect_uris"][0], code_verifier=verifier,
    )
    claims = mcp_oauth.verify_access_token(
        tokens["access_token"], expected_resource="https://kb.example.org/mcp/v1"
    )
    assert claims and claims["aud"] == "https://kb.example.org/mcp/v1"


def test_a_code_is_single_use():
    client = _register()
    verifier = "v" * 64
    out = _authorize(client, verifier=verifier)
    code = out["redirect_to"].split("code=")[1]
    mcp_oauth.exchange(code=code, client_id=client["client_id"],
                       redirect_uri=client["redirect_uris"][0], code_verifier=verifier)
    with pytest.raises(mcp_oauth.OAuthError):
        mcp_oauth.exchange(code=code, client_id=client["client_id"],
                           redirect_uri=client["redirect_uris"][0], code_verifier=verifier)


def test_a_wrong_verifier_cannot_exchange_a_code():
    client = _register()
    out = _authorize(client, verifier="v" * 64)
    code = out["redirect_to"].split("code=")[1]
    with pytest.raises(mcp_oauth.OAuthError):
        mcp_oauth.exchange(code=code, client_id=client["client_id"],
                           redirect_uri=client["redirect_uris"][0], code_verifier="w" * 64)


def test_a_token_for_one_resource_is_refused_by_another():
    """The isolation guarantee, at the token layer."""
    client = _register()
    verifier = "v" * 64
    out = _authorize(client, resource="https://kb.example.org/mcp/kb-a", verifier=verifier)
    code = out["redirect_to"].split("code=")[1]
    tokens = mcp_oauth.exchange(
        code=code, client_id=client["client_id"],
        redirect_uri=client["redirect_uris"][0], code_verifier=verifier,
    )
    assert mcp_oauth.verify_access_token(
        tokens["access_token"], expected_resource="https://kb.example.org/mcp/kb-a"
    )
    assert mcp_oauth.verify_access_token(
        tokens["access_token"], expected_resource="https://kb.example.org/mcp/kb-b"
    ) is None


# ----------------------------------------------------------------------
# Metadata
# ----------------------------------------------------------------------
def test_metadata_advertises_s256_only():
    meta = mcp_oauth.authorization_server_metadata()
    assert meta["code_challenge_methods_supported"] == ["S256"]
    assert meta["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert meta["issuer"] == "https://kb.example.org"


def test_protected_resource_metadata_points_at_the_issuer():
    meta = mcp_oauth.protected_resource_metadata("https://kb.example.org/mcp/v1")
    assert meta["authorization_servers"] == ["https://kb.example.org"]
    assert meta["scopes_supported"] == ["mcp:read"]


# ----------------------------------------------------------------------
# The MCP gate accepts a token only for its own resource
# ----------------------------------------------------------------------
def test_the_gate_rejects_a_token_for_another_instance():
    """Regression-shaped: the gate must compare the audience, not just verify
    the signature, or a token for KB-A opens KB-B."""
    client = _register()
    verifier = "v" * 64
    out = _authorize(client, resource="https://kb.example.org/mcp/kb-a", verifier=verifier)
    code = out["redirect_to"].split("code=")[1]
    tokens = mcp_oauth.exchange(
        code=code, client_id=client["client_id"],
        redirect_uri=client["redirect_uris"][0], code_verifier=verifier,
    )

    token = tokens["access_token"]
    assert mcp_oauth.verify_access_token(
        token, expected_resource="https://kb.example.org/mcp/kb-a"
    )
    assert mcp_oauth.verify_access_token(
        token, expected_resource="https://kb.example.org/mcp/kb-b"
    ) is None
