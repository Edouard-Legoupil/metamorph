"""Reranking hook.

The largest single precision gain in a retrieval stack is usually a cross-encoder
that re-scores the top of a candidate list. Metamorph had no reranking stage.

This module adds the *hook* and one local implementation. It deliberately does not
bundle a hosted provider: the deployment runs its own models, and the interface is
the seam a hosted provider would later plug into.

The contract that matters as much as the ranking: **a reranker that fails does not
fail the search.** It returns the un-reranked order with a reason, because a
degraded ranking is useful and a 500 is not.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.core import runtime_settings

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = float(os.getenv("RERANK_TIMEOUT", "20"))
MAX_CANDIDATES = int(os.getenv("RERANK_MAX_CANDIDATES", "30"))


def _refresh_settings() -> None:
    global DEFAULT_TIMEOUT, MAX_CANDIDATES
    DEFAULT_TIMEOUT = runtime_settings.get_float("RERANK_TIMEOUT", 20.0)
    MAX_CANDIDATES = runtime_settings.get_int("RERANK_MAX_CANDIDATES", 30)


runtime_settings.register(_refresh_settings)


def base_url() -> str:
    # The fallback used to be :8003, which on this host serves speech-to-text.
    # The default is only a fallback — ``available()`` still requires the
    # variable — but a wrong default is a trap for whoever sets it next, so it
    # now names the reranker port and says why.
    return (os.getenv("RERANK_BASE_URL") or "http://127.0.0.1:8006/v1").rstrip("/")


def model_name() -> str:
    return os.getenv("RERANK_MODEL") or "bge-reranker-v2-m3"


def available() -> bool:
    """Whether a reranker is configured at all.

    Deliberately not a reachability probe: a search must not pay a network
    round-trip on every call to find out, and ``rerank()`` already degrades
    gracefully when the server is down.
    """
    return bool(os.getenv("RERANK_BASE_URL"))


def _document_text(hit) -> str:
    payload = getattr(hit, "payload", {}) or {}
    return " ".join(
        str(payload.get(key) or "") for key in ("title", "snippet")
    ).strip()


def rerank(query: str, hits: List[Any], *, limit: Optional[int] = None) -> Tuple[List[Any], Optional[str]]:
    """Re-score the top candidates. Returns (hits, degraded_reason).

    ``degraded_reason`` is None on success and a short string on failure; the
    caller merges it into the search response's ``degraded`` field.
    """
    if not hits:
        return hits, None
    if not available():
        return hits, "reranker not configured"

    candidates = hits[: min(len(hits), MAX_CANDIDATES)]
    rest = hits[len(candidates):]
    documents = [_document_text(hit) for hit in candidates]
    if not any(documents):
        return hits, None

    try:
        with httpx.Client(timeout=DEFAULT_TIMEOUT) as client:
            response = client.post(
                f"{base_url()}/rerank",
                json={"model": model_name(), "query": query, "documents": documents},
                headers={"Content-Type": "application/json"},
            )
        if response.status_code != 200:
            return hits, f"reranker HTTP {response.status_code}"
        body = response.json()
    except Exception as exc:  # network, timeout, malformed body
        return hits, f"reranker unavailable: {type(exc).__name__}"

    results = body.get("results") or body.get("data") or []
    if not results:
        return hits, "reranker returned no scores"

    scored: List[Tuple[float, Any]] = []
    for item in results:
        try:
            index = int(item.get("index"))
            score = float(item.get("relevance_score", item.get("score", 0.0)))
        except (TypeError, ValueError):
            continue
        if 0 <= index < len(candidates):
            hit = candidates[index]
            hit.score = round(score, 6)
            hit.sources = list(getattr(hit, "sources", []) or []) + ["rerank"]
            scored.append((score, hit))

    if not scored:
        return hits, "reranker returned no usable scores"

    # Min-max normalise so the reranked scores sit on a comparable scale to the
    # fused ones; without this a cross-encoder's raw logit would dominate.
    low = min(score for score, _ in scored)
    high = max(score for score, _ in scored)
    span = (high - low) or 1.0
    for score, hit in scored:
        hit.score = round((score - low) / span, 6)

    ranked = [hit for _, hit in sorted(scored, key=lambda pair: pair[0], reverse=True)]
    combined = ranked + rest
    if limit is not None:
        combined = combined[:limit]
    return combined, None


def describe() -> Dict[str, Any]:
    return {
        "configured": available(),
        "base_url": base_url(),
        "model": model_name(),
        "max_candidates": MAX_CANDIDATES,
    }
