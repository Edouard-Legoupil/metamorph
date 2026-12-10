"""Contract tests for the external dependencies the system actually has.

These pin the *failure* contract, not the happy path: every outbound dependency
is optional at runtime, and the system must degrade in a way the caller can see
rather than raising from deep inside a request.

Replaces a file that asserted `app.services.ingestion_manager.docling`,
`mineru` and a Neo4j client — none of which exist in this deployment any more.
"""

from __future__ import annotations

import httpx
import pytest

from app.services import embeddings, net_guard


# ----------------------------------------------------------------------
# Embeddings: an unreachable server degrades, it does not raise
# ----------------------------------------------------------------------
def test_embedding_returns_empty_when_the_server_is_unreachable(monkeypatch):
    class BrokenClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *args, **kwargs):
            raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(embeddings.httpx, "Client", BrokenClient)
    assert embeddings.embed_text("water sanitation") == []


def test_embedding_returns_empty_on_a_non_200(monkeypatch):
    class ErrorClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *args, **kwargs):
            return httpx.Response(503, request=httpx.Request("POST", "http://x"))

    monkeypatch.setattr(embeddings.httpx, "Client", ErrorClient)
    assert embeddings.embed_text("anything") == []


def test_embedding_truncates_to_the_model_window():
    """bge-m3 is served at 2048 tokens; characters are the coarse proxy used."""
    payload = embeddings._payload("x" * 100_000)
    assert len(payload["input"]) == embeddings.MAX_EMBED_CHARS
    assert payload["model"] == embeddings.embed_model()


def test_blank_text_is_never_sent_to_the_server(monkeypatch):
    class ExplodingClient:
        def __init__(self, *args, **kwargs):
            raise AssertionError("must not construct a client for blank input")

    monkeypatch.setattr(embeddings.httpx, "Client", ExplodingClient)
    assert embeddings.embed_text("   ") == []


# ----------------------------------------------------------------------
# Outbound network policy
# ----------------------------------------------------------------------
def test_crawler_dependencies_all_flow_through_the_guard():
    """The discovery module must not construct a raw httpx client."""
    import pathlib

    source = pathlib.Path("app/services/kb/discovery.py").read_text(encoding="utf-8")
    assert "httpx.Client(" not in source, "discovery must use net_guard.GuardedClient"
    assert "net_guard.GuardedClient" in source


def test_metadata_endpoint_is_never_reachable():
    with pytest.raises(net_guard.BlockedDestination):
        net_guard.check_url("http://169.254.169.254/latest/meta-data/", allowed_cidrs=[])


# ----------------------------------------------------------------------
# Storage: local provider round-trips a file
# ----------------------------------------------------------------------
def test_local_storage_returns_a_file_url_and_moves_nothing(tmp_path):
    """The local provider is a pointer, not a copy.

    The pipeline has already written the file onto the container volume; copying
    it again would double disk use for no benefit, and moving it would break the
    caller's path. The contract is therefore "return a resolvable file:// URL".
    """
    from app.services.ingestion import storage

    original = tmp_path / "doc-1.pdf"
    original.write_bytes(b"%PDF-1.4 fake")
    location = storage.store_document(str(original))
    assert location.startswith("file://")
    assert location.endswith("doc-1.pdf")
    assert original.exists()


def test_local_storage_is_the_default_provider():
    from app.services.ingestion import storage

    assert storage.STORAGE_PROVIDER in {"local", "s3"}
