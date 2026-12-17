"""Per-instance knowledge base MCP server.

One process, one database, one knowledge base. The instance is fixed at start
time by ``KB_DATABASE_NAME``/``KB_INSTANCE_ID``; there is no parameter that
selects another instance, so an agent connected here can only read this KB.

Transport is streamable HTTP at ``/mcp`` on the port in ``KB_MCP_PORT``.

Contract notes that matter to a caller
--------------------------------------
* **Read-only.** ``queries.py`` issues only SELECTs and opens its connections
  ``readonly=True``. There is no tool that writes; a curator's decisions go
  through the HTTP suggestion queue, where they are attributed to a person.
* **Honest degradation.** When the embedding server is unavailable, search still
  answers from the lexical index and says ``degraded`` rather than returning
  nothing. A card section labelled a coverage gap means the knowledge is
  missing, not that the card is wrong.
* **Bounded arguments.** An out-of-range ``limit`` is refused with the allowed
  range named, rather than silently clamped: a clamp hides a client bug and
  makes a truncated answer look complete.
* **Optional bearer token.** When ``KB_MCP_AUTH_TOKEN`` is set, every request
  must present it. Unset, the server keeps its historical loopback-only trust
  model, which is why the deployment binds it to 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import secrets
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP

from . import queries

MCP_HOST = os.getenv("MCP_KB_HOST", "127.0.0.1")
MCP_PORT = int(os.getenv("KB_MCP_PORT") or os.getenv("MCP_KB_PORT", "8501"))
INSTANCE_NAME = os.getenv("KB_INSTANCE_NAME", "knowledge base")
INSTANCE_ID = os.getenv("KB_INSTANCE_ID", "")
# Optional bearer gate (see BearerGate). Empty means the historical trust model:
# loopback-only, enforced by the bind address.
AUTH_TOKEN = os.getenv("KB_MCP_AUTH_TOKEN") or ""

MIN_LIMIT = 1
MAX_LIMIT = 50

INSTRUCTIONS = (
    "This server exposes ONE curated humanitarian knowledge base, read-only. "
    "Cards (kb_list_cards, kb_get_card) are HUMAN-CURATED: each card section is "
    "prose with per-claim citations, and its status says how far it can be "
    "trusted (approved > draft > stale). A draft is a proposal, not knowledge; "
    "cite it as such. A section labelled a coverage gap means the underlying "
    "evidence is missing - say so rather than inferring. Search (kb_search) is "
    "hybrid: results carry sources (lexical/semantic) and a degraded reason when "
    "the semantic arm could not run; kb_coverage tells you whether an empty "
    "result means 'nothing on this' or 'nothing ingested yet'. Facts come from "
    "the graph (kb_find_entity, kb_related_entities, kb_get_entity) and carry "
    "provenance to the source document. Prefer quoting a card's citation over "
    "paraphrasing it. This server cannot write: proposals go to a human through "
    "the review queue."
)


def _json(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False, indent=2)


def _fail(message: str) -> str:
    """A structured tool error.

    A tool that raises breaks the agent's turn; a tool that returns
    ``{"error": ...}`` lets it recover and explain. MCP clients rely on this.
    """
    return _json({"error": message})


def _limit(value: int, *, name: str = "limit") -> int:
    """Validate a pagination bound, naming the allowed range on failure."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer between {MIN_LIMIT} and {MAX_LIMIT}")
    if number < MIN_LIMIT or number > MAX_LIMIT:
        raise ValueError(f"{name} must be between {MIN_LIMIT} and {MAX_LIMIT}")
    return number


def _instance() -> dict:
    info = queries.instance_info()
    info.setdefault("id", INSTANCE_ID)
    info.setdefault("name", INSTANCE_NAME)
    return info


mcp = FastMCP("metamorph-kb", host=MCP_HOST, port=MCP_PORT, instructions=INSTRUCTIONS)


# ----------------------------------------------------------------------
# Orientation
# ----------------------------------------------------------------------
@mcp.tool()
def kb_info() -> str:
    """Describe this knowledge base: identity, ontology version, live counts."""
    return _json(
        {
            "instance": _instance(),
            "coverage": queries.coverage(),
            "pending_suggestions": len(queries.pending_suggestions()),
        }
    )


@mcp.tool()
def kb_coverage() -> str:
    """What this knowledge base holds, and what it has not absorbed yet.

    Call this before concluding "there is nothing here": it separates an empty
    corpus from a corpus that is validated but not yet indexed, and reports how
    much of it is embedded.
    """
    return _json(queries.coverage())


@mcp.tool()
def kb_citation_health() -> str:
    """How well-sourced this knowledge base is: dangling and unverified citations.

    Call this before relying on a card's citations. A dangling marker points at
    evidence that does not exist; an unverified section was never checked.
    """
    return _json(queries.citation_health())


@mcp.tool()
def kb_statuses() -> str:
    """The status and entity-type vocabulary present in this knowledge base."""
    return _json(queries.list_statuses())


# ----------------------------------------------------------------------
# Search
# ----------------------------------------------------------------------
@mcp.tool()
def kb_search(query: str, limit: int = 10, mode: str = "hybrid") -> str:
    """Search this knowledge base.

    Args:
        query: natural-language question or keywords.
        limit: maximum hits per retriever (1-50).
        mode: "hybrid" (default), "lexical" or "semantic".

    Returns lexical and semantic hits with their scores kept separate (a fused
    score would hide which retriever found what), plus ``degraded`` when the
    semantic arm could not run.
    """
    mode = (mode or "hybrid").lower()
    if mode not in {"hybrid", "lexical", "semantic"}:
        return _fail(f"unknown mode {mode!r}; use hybrid, lexical or semantic")
    try:
        limit = _limit(limit)
    except ValueError as exc:
        return _fail(str(exc))
    if not (query or "").strip():
        return _fail("query must not be empty")

    lexical: Dict[str, List[Dict[str, Any]]] = {}
    semantic: List[dict] = []
    degraded: Optional[str] = None

    if mode in {"hybrid", "lexical"}:
        try:
            lexical = queries.lexical_search(query, limit=limit)
        except Exception as exc:  # noqa: BLE001 - report, never raise
            return _fail(f"lexical search failed: {exc}")

    if mode in {"hybrid", "semantic"}:
        vector = queries.embedding(query)
        if not vector:
            degraded = "embedding server unavailable; semantic arm skipped"
        else:
            try:
                for hit in queries.semantic_search(vector, limit=limit):
                    metadata = hit.get("metadata") or {}
                    semantic.append(
                        {
                            "document_id": metadata.get("document_id"),
                            "title": metadata.get("title"),
                            "url": metadata.get("canonical_url"),
                            "similarity": hit.get("similarity"),
                            "chunk_index": metadata.get("chunk_index"),
                            "source": "semantic",
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                degraded = f"semantic arm failed: {str(exc)[:200]}"

    payload = {
        "mode": mode,
        "lexical": lexical,
        "semantic": semantic,
        "degraded": degraded,
    }
    if not (lexical or semantic):
        payload["coverage"] = queries.coverage()
    return _json(payload)


# ----------------------------------------------------------------------
# Cards
# ----------------------------------------------------------------------
@mcp.tool()
def kb_list_cards(status: Optional[str] = None, limit: int = 50) -> str:
    """List wiki cards with status and version.

    Args:
        status: optional filter (approved, draft, stale).
        limit: maximum cards (1-50); narrow with a status filter instead.
    """
    try:
        limit = _limit(limit)
    except ValueError as exc:
        return _fail(str(exc))
    cards = queries.list_cards(limit=limit)
    if status:
        cards = [card for card in cards if card.get("status") == status]
    return _json(cards)


@mcp.tool()
def kb_get_card(page_id: Optional[str] = None, title: Optional[str] = None) -> str:
    """Read one card, section by section, with provenance and edit markers."""
    if not (page_id or title):
        return _fail("provide either page_id or title")
    card = queries.get_card(page_id=page_id, title=title)
    if card is None:
        return _fail("card not found")
    return _json(card)


# ----------------------------------------------------------------------
# Graph
# ----------------------------------------------------------------------
@mcp.tool()
def kb_find_entity(
    name: str,
    entity_type: Optional[str] = None,
    limit: int = 20,
    include_mentioned: bool = False,
) -> str:
    """Find graph entities whose name matches.

    Returns asserted nodes (status not rejected/mentioned) by default. Set
    ``include_mentioned=True`` to also see ``mentioned`` nodes — names a
    document only mentioned, which are searchable but not assertions.
    """
    if not (name or "").strip():
        return _fail("name must not be empty")
    try:
        limit = _limit(limit)
    except ValueError as exc:
        return _fail(str(exc))
    if entity_type:
        return _json(
            queries.list_entities(
                term=name, entity_type=entity_type, limit=limit,
                include_mentioned=include_mentioned,
            )
        )
    return _json(
        queries.find_entities(name, limit=limit, include_mentioned=include_mentioned)
    )


@mcp.tool()
def kb_find_facts(
    query: str,
    entity_type: Optional[str] = None,
    limit: int = 20,
) -> str:
    """Search the knowledge graph's facts, not just entity names.

    Matches entity name, property or value and returns each fact with its
    ``fact_date``, validity window (``valid_from``/``valid_until``), evidence
    snippet and status, source document and confidence. Stale, orphaned,
    rejected and mention-only facts are excluded.
    """
    if not (query or "").strip():
        return _fail("query must not be empty")
    try:
        limit = _limit(limit)
    except ValueError as exc:
        return _fail(str(exc))
    return _json(queries.find_facts(query, entity_type=entity_type, limit=limit))


@mcp.tool()
def kb_get_entity(entity_id: str) -> str:
    """One entity with its property facts and its immediate edges."""
    if not (entity_id or "").strip():
        return _fail("entity_id is required")
    entity = queries.get_entity(entity_id)
    if entity is None:
        return _fail("entity not found")
    return _json(entity)


@mcp.tool()
def kb_list_entities(
    term: Optional[str] = None,
    entity_type: Optional[str] = None,
    limit: int = 50,
    include_mentioned: bool = False,
) -> str:
    """Browse asserted graph entities, optionally by name term or entity type.

    Each row carries status, confidence and provenance. ``include_mentioned``
    adds mention-only nodes.
    """
    try:
        limit = _limit(limit)
    except ValueError as exc:
        return _fail(str(exc))
    return _json(
        queries.list_entities(
            term=term, entity_type=entity_type, limit=limit,
            include_mentioned=include_mentioned,
        )
    )


@mcp.tool()
def kb_related_entities(entity_id: str, depth: int = 2) -> str:
    """Traverse the knowledge graph from an entity, up to three hops."""
    if not (entity_id or "").strip():
        return _fail("entity_id is required")
    try:
        depth = int(depth)
    except (TypeError, ValueError):
        return _fail("depth must be an integer between 1 and 3")
    if not 1 <= depth <= 3:
        return _fail("depth must be between 1 and 3")
    return _json(queries.related_entities(entity_id, depth=depth))


# ----------------------------------------------------------------------
# Registry, queue, ontology, governance
# ----------------------------------------------------------------------
@mcp.tool()
def kb_registry(status: Optional[str] = None, term: Optional[str] = None, limit: int = 50) -> str:
    """Document registry: status counts plus the most recent documents.

    Args:
        status: optional filter (candidate, validated, ingested, stale, rejected, failed).
        term: optional title/text search term.
        limit: maximum documents (1-50).
    """
    try:
        limit = _limit(limit)
    except ValueError as exc:
        return _fail(str(exc))
    return _json(
        {
            "summary": queries.registry_status(),
            "documents": queries.list_documents(status=status, term=term, limit=limit),
        }
    )


@mcp.tool()
def kb_pending_suggestions(limit: int = 50) -> str:
    """Suggestions awaiting a curator decision (read-only here)."""
    try:
        limit = _limit(limit)
    except ValueError as exc:
        return _fail(str(exc))
    return _json(queries.pending_suggestions(limit=limit))


@mcp.tool()
def kb_ontology() -> str:
    """Current ontology version, type population, and unmapped signals."""
    return _json(queries.ontology_summary())


@mcp.tool()
def kb_relations(page_id: Optional[str] = None, relation_type: Optional[str] = None) -> str:
    """Governance edges (governed-by, supersedes, built-from, explained-by)."""
    return _json(queries.relations(page_id=page_id, relation_type=relation_type))


# ----------------------------------------------------------------------
# Strategic frameworks and mapping
# ----------------------------------------------------------------------
@mcp.tool()
def kb_list_frameworks() -> str:
    """The strategic frameworks this knowledge base scores documents against.

    A framework is a versioned vocabulary (for example the GCM objectives). A
    newer version is a separate entry because its wording changed.
    """
    return _json(queries.list_frameworks())


@mcp.tool()
def kb_framework_components(framework: str) -> str:
    """The components of one framework, by id or slug. Use the codes with the
    other mapping tools; nested components carry a parent and a level."""
    if not (framework or "").strip():
        return _fail("framework id or slug is required")
    return _json(queries.framework_components(framework.strip()))


@mcp.tool()
def kb_document_mappings(document_id: str) -> str:
    """How strongly a document addresses each framework component.

    Scores are banded: FUNDAMENTAL and RELEVANT are the ones worth an expert's
    attention; PERIPHERAL is thin; NOT_RELEVANT is absent. ``evidence.verified``
    says whether the quoted passage was found in the text the model read - prefer
    verified scores and treat an unverified one as a lead, not a fact.
    """
    if not (document_id or "").strip():
        return _fail("document_id is required")
    return _json(queries.document_mappings(document_id.strip()))


@mcp.tool()
def kb_component_documents(
    component_code: str, min_band: str = "RELEVANT", limit: int = 20
) -> str:
    """Documents that are evidence for one framework component, strongest first.

    ``min_band`` is one of NOT_RELEVANT, PERIPHERAL, RELEVANT, FUNDAMENTAL; it
    defaults to RELEVANT so the answer is the shortlist an analyst wants. An
    empty list means nothing scored at or above the band - widen it or ingest
    more, rather than reading the empty answer as certainty.
    """
    if not (component_code or "").strip():
        return _fail("component_code is required")
    try:
        limit = _limit(limit)
        rows = queries.component_documents(
            component_code.strip(), min_band=min_band, limit=limit
        )
    except ValueError as exc:
        return _fail(str(exc))
    return _json(rows)


class BearerGate:
    """Optional bearer-token gate in front of the MCP app.

    The deployment's default trust model is "loopback only": the server binds
    127.0.0.1 and only a process on the same host can reach it. When an operator
    needs to expose it beyond that, two credentials are accepted:

    * the static ``KB_MCP_AUTH_TOKEN`` (one shared secret per instance), or
    * an OAuth access token minted by the API's authorization server whose
      ``aud`` names THIS instance's resource.

    The audience check is what keeps the isolation guarantee at the token layer:
    a token for knowledge base A is refused by knowledge base B.

    It wraps the ASGI app rather than each tool, so a future tool cannot forget
    to check.
    """

    def __init__(self, app, token: str, *, resource: Optional[str] = None):
        self.app = app
        self.token = token
        self.resource = (resource or os.getenv("KB_MCP_RESOURCE_URI") or "").rstrip("/")

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        presented = headers.get(b"authorization", b"").decode("latin-1")
        expected = f"Bearer {self.token}"
        if self._static_ok(presented, expected) or self._oauth_ok(presented):
            return await self.app(scope, receive, send)
        body = b'{"error":"unauthorized","detail":"a valid bearer token is required"}'
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b'Bearer realm="metamorph-kb"'),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
        return

    def _static_ok(self, presented: str, expected: str) -> bool:
        return bool(self.token) and secrets.compare_digest(presented, expected)

    def _oauth_ok(self, presented: str) -> bool:
        """Accept an OAuth token whose audience names this instance."""
        if not presented.lower().startswith("bearer ") or not self.resource:
            return False
        token = presented[7:].strip()
        try:
            import sys

            from app.services import mcp_oauth  # only present in the API image
        except Exception:
            sys.path.insert(0, "/app")
            try:
                from app.services import mcp_oauth  # type: ignore
            except Exception:
                return False
        return mcp_oauth.verify_access_token(token, expected_resource=self.resource) is not None


def main() -> None:
    """Run the server with the transport the deployment asked for."""
    transport = os.getenv("MCP_KB_TRANSPORT", "streamable-http")
    if transport != "streamable-http":
        mcp.run(transport=transport)
        return

    import uvicorn

    app = mcp.streamable_http_app()
    # Always mount the gate. With no token and no resource URI it refuses every
    # request, which is correct: a server that was told to require auth and has
    # none must fail closed, not fall open.
    if AUTH_TOKEN or os.getenv("KB_MCP_RESOURCE_URI"):
        app = BearerGate(app, AUTH_TOKEN)
    uvicorn.run(app, host=MCP_HOST, port=MCP_PORT, log_level=os.getenv("LOG_LEVEL", "info").lower())


if __name__ == "__main__":
    main()
