"""
Unit tests for the embedding client.

One client serves both the RAG path and ingestion, so the guarantees tested here
are load-bearing for search quality: the same route, the same model, the same
truncation. If these drift, query vectors and document vectors end up in
different spaces and similarity stops meaning anything.
"""

import httpx
import pytest

from app.services import embeddings


class TestConfiguration:
    def test_base_url_defaults_to_the_embedding_server(self, monkeypatch):
        monkeypatch.delenv("EMBED_BASE_URL", raising=False)
        monkeypatch.delenv("EMBEDDING_VLLM_URL", raising=False)
        assert embeddings.embed_base_url().endswith(":8002/v1")

    def test_base_url_prefers_explicit_setting(self, monkeypatch):
        monkeypatch.setenv("EMBED_BASE_URL", "http://example.test/v1")
        assert embeddings.embed_base_url() == "http://example.test/v1"

    def test_model_defaults_to_bge_m3(self, monkeypatch):
        monkeypatch.delenv("EMBEDDING_MODEL", raising=False)
        assert embeddings.embed_model() == "bge-m3"


class TestRequestShape:
    def test_input_is_truncated_to_the_model_window(self):
        payload = embeddings._payload("x" * 10000)
        assert len(payload["input"]) == embeddings.MAX_EMBED_CHARS

    def test_payload_carries_the_configured_model(self, monkeypatch):
        monkeypatch.setenv("EMBEDDING_MODEL", "custom-model")
        assert embeddings._payload("hi")["model"] == "custom-model"

    def test_auth_header_is_omitted_without_a_key(self, monkeypatch):
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        assert "Authorization" not in embeddings._headers()

    def test_auth_header_is_sent_when_a_key_exists(self, monkeypatch):
        monkeypatch.setenv("LLM_API_KEY", "sekrit")
        assert embeddings._headers()["Authorization"] == "Bearer sekrit"


class TestVectorExtraction:
    def test_reads_the_first_embedding(self):
        body = {"data": [{"embedding": [0.1, 0.2]}]}
        assert embeddings._extract_vector(body) == [0.1, 0.2]

    def test_empty_data_yields_empty_vector(self):
        assert embeddings._extract_vector({}) == []
        assert embeddings._extract_vector({"data": []}) == []


class TestFailureHandling:
    """A missing embedding must degrade the caller, not raise into it."""

    def test_empty_text_returns_empty_without_a_request(self, monkeypatch):
        def boom(*_a, **_k):
            raise AssertionError("must not call the server for empty text")

        monkeypatch.setattr(httpx, "Client", boom)
        assert embeddings.embed_text("   ") == []

    def test_transport_error_returns_empty(self, monkeypatch):
        def raise_connect(*_a, **_k):
            raise httpx.ConnectError("refused")

        monkeypatch.setattr(httpx, "Client", raise_connect)
        assert embeddings.embed_text("hello") == []

    def test_non_200_returns_empty(self, monkeypatch):
        class Resp:
            status_code = 503
            text = "unavailable"

        class Client:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def post(self, *a, **k):
                return Resp()

        monkeypatch.setattr(httpx, "Client", Client)
        assert embeddings.embed_text("hello") == []


class TestAsyncVariantParity:
    @pytest.mark.asyncio
    async def test_async_empty_text_returns_empty(self):
        assert await embeddings.aembed_text("  ") == []

    @pytest.mark.asyncio
    async def test_async_transport_error_returns_empty(self, monkeypatch):
        class Boom(httpx.AsyncClient):
            async def post(self, *a, **k):
                raise httpx.ConnectError("refused")

        monkeypatch.setattr(httpx, "AsyncClient", Boom)
        assert await embeddings.aembed_text("hello") == []
