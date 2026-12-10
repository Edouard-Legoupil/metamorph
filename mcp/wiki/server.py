"""
Metamorph wiki MCP server.

Gives any MCP-speaking agent a read-only, queryable view of the knowledge base:
cards, their section blocks, the knowledge graph, the ingested documents, and the
master source registry.

Design notes that matter for a caller:

* **Search is layered, not a single opaque "search".** ``wiki_search`` takes a
  ``mode``: ``hybrid`` (default) unions lexical and semantic hits with their
  scores kept separate, ``lexical`` and ``semantic`` restrict to one. A single
  fused score hides which retriever found what, and an agent deciding whether to
  trust a hit needs that.

* **Semantic search degrades to lexical.** If the embedding server is down,
  ``wiki_search`` still answers from the text index and says so in
  ``degraded`` rather than returning nothing.

* **Read-only.** ``queries.py`` issues only SELECTs and its connections are
  opened ``readonly=True``. There is no tool that writes.

Transport is streamable HTTP at ``/mcp``, which is what mcp-hub registers, on
port 8480 by default.
"""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP

from . import queries, registry

MCP_HOST = os.getenv("MCP_WIKI_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("MCP_WIKI_PORT", "8480"))

mcp = FastMCP("metamorph-wiki", host=MCP_HOST, port=MCP_PORT)


def _json(value: Any) -> str:
    """Serialise a result. MCP text content must be a string."""
    return json.dumps(value, default=str, ensure_ascii=False, indent=2)


@mcp.tool()
def wiki_search(query: str, limit: int = 10, mode: str = "hybrid") -> str:
    """Search the knowledge base and ingested documents.

    Args:
        query: natural-language question or keywords.
        limit: maximum hits per retriever (1-50).
        mode: "hybrid" (default), "lexical" or "semantic".

    Returns an object with `cards`, `blocks`, `documents` and a `degraded` flag.
    Lexical hits come from card titles/descriptions and block content; semantic
    hits come from the pgvector indexes. Scores are kept per retriever, not fused.
    """
    mode = (mode or "hybrid").lower()
    if mode not in {"hybrid", "lexical", "semantic"}:
        return _json({"error": f"unknown mode {mode!r}; use hybrid, lexical or semantic"})

    result: Dict[str, Any] = {
        "query": query,
        "mode": mode,
        "cards": [],
        "blocks": [],
        "documents": [],
        "degraded": False,
    }

    if mode in {"hybrid", "lexical"}:
        try:
            result["cards"] = queries.search_cards(query, limit)
            result["blocks"] = queries.search_blocks(query, limit)
        except Exception as exc:
            result.setdefault("errors", []).append(f"lexical: {exc}")

    if mode in {"hybrid", "semantic"}:
        vector = queries.embedding(query)
        if not vector:
            result["degraded"] = True
            result.setdefault("errors", []).append(
                "semantic: embedding server unavailable, lexical results only"
            )
        else:
            try:
                result["blocks_semantic"] = queries.semantic_blocks(vector, limit)
                result["documents"] = queries.semantic_documents(vector, limit)
            except Exception as exc:
                result["degraded"] = True
                result.setdefault("errors", []).append(f"semantic: {exc}")

    return _json(result)


@mcp.tool()
def wiki_get_card(card_id: str) -> str:
    """Fetch one knowledge card with every section block.

    Args:
        card_id: the card identifier (as returned by wiki_search or wiki_list_cards).
    """
    if not card_id or not card_id.strip():
        return _json({"error": "card_id is required"})
    try:
        card = queries.get_card(card_id.strip())
    except Exception as exc:
        return _json({"error": str(exc)})
    if not card:
        return _json({"error": f"no card with id {card_id!r}"})
    return _json(card)


@mcp.tool()
def wiki_get_block(card_id: str, section_name: str) -> str:
    """Fetch one section of a card by (partial) section name.

    Args:
        card_id: the card identifier.
        section_name: section heading, matched case-insensitively as a substring.
    """
    try:
        block = queries.get_block(card_id, section_name)
    except Exception as exc:
        return _json({"error": str(exc)})
    if not block:
        return _json({"error": f"no section {section_name!r} in card {card_id!r}"})
    return _json(block)


@mcp.tool()
def wiki_list_cards(status: Optional[str] = None, card_type: Optional[str] = None, limit: int = 20) -> str:
    """List knowledge cards, newest first.

    Args:
        status: filter, e.g. "draft", "approved", "under_review".
        card_type: filter, e.g. "KC-1".
        limit: maximum cards to return (1-100).
    """
    try:
        return _json(queries.list_cards(status, card_type, limit))
    except Exception as exc:
        return _json({"error": str(exc)})


@mcp.tool()
def wiki_graph(query: str, depth: int = 2, limit: int = 10) -> str:
    """Look up entities in the knowledge graph and their neighbourhood.

    Args:
        query: an entity name (or part of one), or an entity identifier.
        depth: traversal depth, 0-6; 2 is a useful default.
        limit: maximum entities matched by the name search.

    Returns the matched entities plus, for the first match, everything reachable
    within `depth` edges. Traversal is undirected, matching the backend.
    """
    try:
        matches = queries.find_entities(query, limit)
    except Exception as exc:
        return _json({"error": str(exc)})
    if not matches:
        return _json({"query": query, "matches": [], "note": "no entity matched"})

    payload: Dict[str, Any] = {"query": query, "matches": matches}
    try:
        payload["neighbourhood"] = queries.related_entities(matches[0]["identifier"], depth)
    except Exception as exc:
        payload["neighbourhood_error"] = str(exc)
    return _json(payload)


@mcp.tool()
def wiki_sources(enabled_only: bool = False) -> str:
    """Report the master input-source registry.

    Args:
        enabled_only: when true, list only sources currently enabled.

    The registry file (`registry/sources.yaml`) records what this deployment is
    sanctioned to read; the `websites` table records what has actually been
    discovered. Validation rules are enforced by the application, not here.
    """
    data = registry.load()
    sources: List[Dict[str, Any]] = data.get("sources") or []
    if enabled_only:
        sources = [s for s in sources if s.get("enabled")]
    return _json({"summary": registry.summary(data), "sources": sources})


@mcp.tool()
def wiki_stats() -> str:
    """Counts across the knowledge base: cards, blocks, embeddings, graph, websites."""
    try:
        stats = queries.stats()
    except Exception as exc:
        return _json({"error": str(exc)})
    return _json({"stats": stats, "registry": registry.summary(registry.load())})


def main() -> None:
    transport = os.getenv("MCP_WIKI_TRANSPORT", "streamable-http")
    mcp.run(transport=transport)  # type: ignore[arg-type]


if __name__ == "__main__":
    main()
