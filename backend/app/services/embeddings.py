"""
Embedding client for the vLLM embedding server.

One implementation, two callers: the content pipeline embeds queries, and
document/card ingestion embeds the material it stores. Both must agree on the
route, the model and the truncation limit, or a query vector and a document
vector end up in different spaces and similarity silently means nothing.

The server is OpenAI-compatible (``/v1/embeddings``) and is the existing
``llm-embed`` container (bge-m3, 1024 dimensions). No model is loaded in-process.

Failure is reported, not raised: callers degrade (skip vector search, store the
document without an embedding) and record the reason. A missing embedding should
not abort an ingestion that has already extracted and stored the document.
"""

from __future__ import annotations

import logging
import os
from typing import List, Optional

import httpx

log = logging.getLogger(__name__)

# bge-m3 is served with --max-model-len 2048. Characters are a coarse proxy for
# tokens (roughly 3-4 per token for prose), so 4000 characters stays inside the
# window for the text this pipeline sees without tokenising first.
MAX_EMBED_CHARS = 4000

DEFAULT_TIMEOUT = 30.0


def embed_base_url() -> str:
    return (
        os.getenv("EMBED_BASE_URL")
        or os.getenv("EMBEDDING_VLLM_URL")
        or "http://127.0.0.1:8002/v1"
    )


def embed_model() -> str:
    return os.getenv("EMBEDDING_MODEL") or "bge-m3"


def _headers() -> dict:
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _payload(text: str) -> dict:
    return {"model": embed_model(), "input": (text or "")[:MAX_EMBED_CHARS]}


def _extract_vector(body: dict) -> List[float]:
    data = body.get("data") or []
    if not data:
        return []
    return list(data[0].get("embedding") or [])


def embed_text(
    text: str, timeout: float = DEFAULT_TIMEOUT, *,
    base_url: Optional[str] = None, model: Optional[str] = None,
) -> List[float]:
    """Embed ``text`` synchronously. Returns [] when the server is unavailable.

    Synchronous because its callers — the ingestion pipeline and card creation
    from a worker — are ordinary functions; the async variant below wraps the same
    URL for the request path.
    """
    if not (text or "").strip():
        return []
    url = f"{(base_url or embed_base_url()).rstrip('/')}/embeddings"
    payload_model = model or embed_model()
    # A character cap is a proxy for a token cap, and it is a bad one for dense
    # text: 4,000 characters of codes and tables exceeded bge-m3's 2,048-token
    # window, so the server answered 400 and the chunk was stored unembedded.
    # Retrying with a smaller slice guarantees the vector exists; the alternative
    # is a hole in the index that looks like a server outage.
    limit = MAX_EMBED_CHARS
    try:
        with httpx.Client(timeout=timeout) as client:
            while limit >= 200:
                resp = client.post(
                    url,
                    json={"model": payload_model, "input": (text or "")[:limit]},
                    headers=_headers(),
                )
                if resp.status_code == 200:
                    return _extract_vector(resp.json())
                body = (resp.text or "").lower()
                if resp.status_code == 400 and (
                    "context length" in body or "maximum context" in body or "too long" in body
                ):
                    log.info("embedding input over the model window; retrying at %s chars", limit // 2)
                    limit //= 2
                    continue
                log.warning(
                    "embedding server returned HTTP %s: %s",
                    resp.status_code,
                    resp.text[:200],
                )
                return []
    except Exception as exc:  # network error, timeout, malformed body
        log.warning("embedding request failed: %s: %s", type(exc).__name__, exc)
        return []
    log.warning("embedding input still too long at %s characters", limit)
    return []


async def aembed_text(text: str, timeout: float = DEFAULT_TIMEOUT) -> List[float]:
    """Async variant of :func:`embed_text`, for request handlers."""
    if not (text or "").strip():
        return []
    url = f"{embed_base_url().rstrip('/')}/embeddings"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, json=_payload(text), headers=_headers())
            if resp.status_code != 200:
                log.warning(
                    "embedding server returned HTTP %s: %s",
                    resp.status_code,
                    resp.text[:200],
                )
                return []
            return _extract_vector(resp.json())
    except Exception as exc:
        log.warning("embedding request failed: %s: %s", type(exc).__name__, exc)
        return []
