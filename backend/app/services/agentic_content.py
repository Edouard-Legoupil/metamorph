"""
Agentic Content Generation Service

A LangGraph pipeline that drafts a knowledge-card document from the vector store
and the knowledge graph, then revises it.

Why LangGraph and not CrewAI: the Parcimonie team app (``team/app/graphs/
virtual_team.py``) is orchestrated with ``langgraph.graph.StateGraph``, and two
agent frameworks in one estate means two ways to express state, two failure
modes, and two sets of version constraints. The conventions below are copied from
that module deliberately:

  * state is a ``TypedDict`` and a node returns **only the keys it changes**;
  * the LLM is called over plain HTTP against an OpenAI-compatible
    ``/chat/completions`` endpoint (``LLM_BASE_URL``), rather than through a
    framework-specific client;
  * the model name and route come from the environment, so this follows the same
    vLLM/LiteLLM wiring the rest of the host uses.

CrewAI also brought a hard dependency on crewai/langchain plus, through
``HuggingFaceEmbeddings``, on sentence-transformers and torch — several gigabytes
for a single ``embed_query`` call. Embeddings now go to the embedding server over
HTTP (``EMBED_BASE_URL``), which is what the team app does.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, TypedDict

import httpx
from langgraph.graph import END, StateGraph

from app.services.knowledge_graph import knowledge_graph
from app.services.vector_store import vector_store_service

log = logging.getLogger(__name__)

# Personas, kept as five nodes so /api/v1/agentic/health keeps reporting five
# agents and the console's status panel does not lose a row.
NODE_NAMES = ("researcher", "analyst", "writer", "editor", "coordinator")

LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "180"))


def _llm_base_url() -> str:
    return (
        os.getenv("LLM_BASE_URL")
        or os.getenv("OPENAI_API_BASE")
        or "http://127.0.0.1:8001/v1"
    )


def _llm_model() -> str:
    return (
        os.getenv("LLM_MODEL")
        or os.getenv("OPENAI_MODEL_NAME")
        or "qwen3-30b"
    )


def _embed_base_url() -> str:
    from app.services.embeddings import embed_base_url as _url

    return _url()


def _embed_model() -> str:
    # Delegated so the pipeline and the ingestion path cannot drift on which
    # model produced the vectors stored in the same table.
    from app.services.embeddings import embed_model as _model

    return _model()


def _strip_think(text: str) -> str:
    """Drop a leading reasoning block if the model emitted one.

    qwen3 servers can return ``<think>...</think>`` before the answer. It is not
    part of the document.
    """
    if not text:
        return ""
    lowered = text.lower()
    if "<think" in lowered and "<｜end▁of▁thinking｜>" in lowered:
        return text.split("<｜end▁of▁thinking｜>", 1)[1].strip()
    return text.strip()


class ContentState(TypedDict, total=False):
    """Pipeline state.

    No field accumulates, so none carries a reducer: each node returns the keys
    it replaces and LangGraph merges them. If a transcript is added later, that
    one field gets ``Annotated[list, add_messages]`` rather than every field
    getting one pre-emptively.
    """

    query: str
    card_template_id: str
    entity_id: str
    change: Dict[str, Any]
    research: str
    outline: str
    draft: str
    content: str
    sources: Dict[str, Any]
    model_used: str
    errors: List[str]


class AgenticContentGenerator:
    """LangGraph-backed content generation over the vector store and graph."""

    def __init__(self):
        self.kg_service = knowledge_graph
        self.vector_service = vector_store_service

        self.last_checked = datetime.now(timezone.utc)
        self.monitoring_interval = int(os.getenv("AGENTIC_MONITOR_INTERVAL", "60"))
        self.monitoring_task: Optional[asyncio.Task] = None

        self.graph = self._build_graph()

    # ------------------------------------------------------------------
    # Graph construction
    # ------------------------------------------------------------------
    def _build_graph(self):
        graph = StateGraph(ContentState)

        graph.add_node("researcher", self._node_researcher)
        graph.add_node("analyst", self._node_analyst)
        graph.add_node("writer", self._node_writer)
        graph.add_node("editor", self._node_editor)
        graph.add_node("coordinator", self._node_coordinator)

        graph.set_entry_point("researcher")
        graph.add_edge("researcher", "analyst")
        graph.add_edge("analyst", "writer")
        graph.add_edge("writer", "editor")
        graph.add_edge("editor", "coordinator")
        graph.add_edge("coordinator", END)

        return graph.compile()

    # ------------------------------------------------------------------
    # LLM + embeddings over HTTP
    # ------------------------------------------------------------------
    async def _complete(
        self, system: str, user: str, max_tokens: int = 1200, temperature: float = 0.2
    ) -> tuple[str, List[str]]:
        """Call the OpenAI-compatible chat endpoint. Returns (text, errors)."""
        payload = {
            "model": _llm_model(),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
            # Skip the reasoning phase. Measured on this host 2026-12-08 against
            # llm-reasoning (qwen3-30b): a 500-token request returned
            # completion_tokens_details.reasoning_tokens = 500, content = null and
            # finish_reason = "length" -- the whole budget was spent thinking and no
            # answer was ever produced. Every node here is a bounded text
            # transformation, which is exactly the case the team app disables
            # thinking for (team/app/graphs/virtual_team.py, quiet=True). A server
            # whose chat template lacks the switch ignores the field.
            "chat_template_kwargs": {"enable_thinking": False},
        }
        headers = {"Content-Type": "application/json"}
        api_key = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        url = f"{_llm_base_url().rstrip('/')}/chat/completions"
        try:
            async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code != 200:
                    return "", [f"LLM HTTP {resp.status_code}: {resp.text[:300]}"]
                body = resp.json()
                choice = (body.get("choices") or [{}])[0] or {}
                message = choice.get("message") or {}
                text = message.get("content") or ""
                return _strip_think(text), []
        except Exception as exc:  # network error, timeout, bad JSON
            return "", [f"{type(exc).__name__}: {exc}"]

    async def _embed(self, text: str) -> List[float]:
        """Embed a query string. Returns [] when the server is unreachable."""
        from app.services.embeddings import aembed_text

        return await aembed_text(text)

    # ------------------------------------------------------------------
    # Nodes
    # ------------------------------------------------------------------
    async def _node_researcher(self, state: ContentState) -> Dict[str, Any]:
        """Gather context from the vector store and knowledge graph."""
        query = state.get("query") or state.get("change", {}).get("name") or ""
        errors = list(state.get("errors") or [])
        sources: Dict[str, Any] = {"vector": [], "knowledge_graph": []}

        if query:
            embedding = await self._embed(query)
            if embedding:
                try:
                    # Runs in a thread: the vector store is synchronous SQL, and
                    # blocking the event loop here would stall every other node
                    # sharing this loop.
                    sources["vector"] = await asyncio.to_thread(
                        self.vector_service.semantic_search_documents, embedding, 5
                    )
                except Exception as exc:
                    errors.append(f"vector search: {exc}")
            else:
                errors.append("vector search skipped: no embedding")

            try:
                sources["knowledge_graph"] = await asyncio.to_thread(
                    self.kg_service.search_entities, query, None, 20
                )
            except Exception as exc:
                errors.append(f"graph search: {exc}")

        return {"sources": sources, "errors": errors}

    async def _node_analyst(self, state: ContentState) -> Dict[str, Any]:
        """Condense the gathered material into a brief."""
        sources = state.get("sources") or {}
        vector_hits = sources.get("vector") or []
        graph_hits = sources.get("knowledge_graph") or []

        material = []
        for hit in vector_hits[:8]:
            meta = hit.get("metadata") or {}
            # Prefer real prose over a label. The vector table stores whatever the
            # ingester put in metadata, so the text-bearing keys are tried in order
            # and the title is only a fallback -- passing titles alone left the model
            # with nothing to summarise, and it said so in the output.
            text = (
                hit.get("content_text")
                or meta.get("abstract")
                or meta.get("content")
                or meta.get("summary")
                or meta.get("description")
                or meta.get("text")
                or meta.get("title")
                or hit.get("document_source")
                or ""
            )
            if text:
                material.append(f"- {str(text)[:1200]}")
        for ent in graph_hits[:20]:
            label = ent.get("entity_type") or ent.get("type") or "Entity"
            material.append(f"- {label}: {ent.get('name')} ({ent.get('status')})")

        if not material:
            return {
                "research": "No indexed material matched the request.",
                "errors": list(state.get("errors") or []) + ["no source material found"],
            }

        system = (
            "You are an analyst. Condense the supplied material into a structured "
            "brief of at most 200 words. Never invent facts that are not in the "
            "material. Output the brief only."
        )
        user = f"Request: {state.get('query', '')}\n\nMaterial:\n" + "\n".join(material)
        brief, errors = await self._complete(system, user, max_tokens=500)
        return {
            "research": brief or "\n".join(material)[:2000],
            "errors": list(state.get("errors") or []) + errors,
        }

    async def _node_writer(self, state: ContentState) -> Dict[str, Any]:
        """Draft the document body from the brief."""
        template = state.get("card_template_id") or "KC-1"
        system = (
            "You are a technical writer. Write a well-organised markdown document "
            f"following knowledge-card template {template}. Use headings, keep "
            "claims tied to the supplied brief, and never invent facts. Output "
            "markdown only."
        )
        user = (
            f"Request: {state.get('query', '')}\n\n"
            f"Template: {template}\n\nBrief:\n{state.get('research', '')}"
        )
        draft, errors = await self._complete(system, user, max_tokens=1500)
        if not draft:
            # Degraded output beats a failed request: the brief is real material
            # even when the model route is down, and the caller gets the errors.
            draft = state.get("research", "")
        return {
            "draft": draft,
            "errors": list(state.get("errors") or []) + errors,
        }

    async def _node_editor(self, state: ContentState) -> Dict[str, Any]:
        """Revise the draft for accuracy and structure."""
        draft = state.get("draft") or ""
        if not draft:
            return {"content": "", "errors": list(state.get("errors") or []) + ["empty draft"]}

        system = (
            "You are an editor. Improve clarity and structure without adding facts "
            "that are absent from the draft. Return the revised markdown only."
        )
        revised, errors = await self._complete(
            system, f"Brief:\n{state.get('research','')}\n\nDraft:\n{draft}", max_tokens=1500
        )
        return {
            "content": revised or draft,
            "errors": list(state.get("errors") or []) + errors,
        }

    async def _node_coordinator(self, state: ContentState) -> Dict[str, Any]:
        """Final gate: record which route produced the text."""
        return {"model_used": _llm_model()}

    # ------------------------------------------------------------------
    # Public API (unchanged shape for the endpoints)
    # ------------------------------------------------------------------
    async def generate_content_from_query(
        self, query: str, card_template_id: str = "KC-1"
    ) -> Dict[str, Any]:
        try:
            result = await self.graph.ainvoke(
                {"query": query, "card_template_id": card_template_id, "errors": []}
            )
            content = result.get("content") or result.get("draft") or ""
            errors = result.get("errors") or []
            return {
                "success": bool(content),
                "content": content,
                "sources": result.get("sources") or {"vector": [], "knowledge_graph": []},
                "model_used": result.get("model_used"),
                # Surfaced rather than hidden: a generation that fell back to the
                # brief because the model route failed is still "successful", and
                # the caller needs to know which it got.
                "warnings": errors,
                **({"error": "; ".join(errors)} if not content else {}),
            }
        except Exception as exc:  # graph construction or unexpected node failure
            log.exception("content generation failed")
            return {"success": False, "error": str(exc)}

    async def generate_new_content_from_change(self, change: Dict[str, Any]) -> Dict[str, Any]:
        """Generate content for one graph change and persist it as a card.

        Returns the creation result, or ``{"success": False, "error": ...}``. The
        previous version returned a bare bool and never wrote anything: the card
        creation call site was missing (``create_knowledge_card`` did not exist on
        the graph service), so a successful generation produced text that was
        discarded. The monitor now ends with a real, retrievable card.
        """
        from app.services.knowledge_cards import acreate_knowledge_card

        try:
            result = await self.graph.ainvoke(
                {
                    "query": change.get("name") or change.get("entity_id") or "",
                    "card_template_id": self._select_card_template(
                        change.get("entity_type")
                    ),
                    "entity_id": change.get("entity_id"),
                    "change": change,
                    "errors": [],
                }
            )
            content = result.get("content") or result.get("draft") or ""
            if not content.strip():
                return {
                    "success": False,
                    "error": "generation produced no content",
                    "warnings": result.get("errors") or [],
                }

            card = await acreate_knowledge_card(
                card_type=result.get("card_template_id")
                or self._select_card_template(change.get("entity_type")),
                content=content,
                source_entity=change.get("entity_id"),
                status="DRAFT",
                # The monitor drafts from a single graph change; the entity is the
                # evidence, so its confidence travels onto the card where a curator
                # sees it in the review queue.
                confidence=change.get("confidence"),
                created_by="agentic-monitor",
            )
            return {
                "success": True,
                "card_id": card["id"],
                "blocks": len(card.get("blocks") or []),
                "embedded_sections": card.get("embedded_sections") or [],
                "embedding_failures": card.get("embedding_failures") or [],
                "warnings": result.get("errors") or [],
            }
        except Exception as exc:
            log.exception("content generation from change failed")
            return {"success": False, "error": str(exc)}

    @staticmethod
    def _select_card_template(entity_type: Optional[str]) -> str:
        mapping = {
            "Donor": "KC-1",
            "Organization": "KC-1",
            "Region": "KC-2",
            "PopulationGroup": "KC-2",
            "Evaluation": "KC-3",
            "InterventionType": "KC-3",
            "ImplementingPartner": "KC-4",
            "Operation": "KC-5",
            "Crisis": "KC-6",
            "ConflictEvent": "KC-6",
        }
        return mapping.get(entity_type or "", "KC-1")

    async def start_monitoring(self) -> None:
        """Poll the graph for changes and draft content for each."""
        while True:
            try:
                changes = await asyncio.to_thread(self.kg_service.get_recent_changes, 24)
                if changes:
                    log.info("detected %d knowledge-graph changes", len(changes))
                    for change in changes:
                        outcome = await self.generate_new_content_from_change(change)
                        # Logged, not raised: one bad change must not stop the sweep.
                        if outcome.get("success"):
                            log.info(
                                "drafted card %s from change %s (%d block(s), %d embedded)",
                                outcome.get("card_id"),
                                change.get("entity_id"),
                                outcome.get("blocks", 0),
                                len(outcome.get("embedded_sections") or []),
                            )
                        else:
                            log.warning(
                                "no card for change %s: %s",
                                change.get("entity_id"),
                                outcome.get("error"),
                            )
                self.last_checked = datetime.now(timezone.utc)
                await asyncio.sleep(self.monitoring_interval)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("monitor cycle failed: %s", exc)
                await asyncio.sleep(10)

    def get_agent_status(self) -> Dict[str, Any]:
        """Status of the pipeline nodes.

        Answers from the compiled graph, so it cannot claim a node is ready when
        the graph failed to build.
        """
        nodes = set(getattr(self.graph, "nodes", {}) or {})
        roles = {
            "researcher": "Gathers material from the vector store and knowledge graph",
            "analyst": "Condenses material into a brief",
            "writer": "Drafts the document from the brief",
            "editor": "Revises the draft",
            "coordinator": "Records the final route",
        }
        return {
            "agents": {
                name: {
                    "status": "ready" if name in nodes else "unavailable",
                    "role": roles[name],
                }
                for name in NODE_NAMES
            },
            "framework": "langgraph",
            "model": _llm_model(),
            "llm_base_url": _llm_base_url(),
            "embedding_model": _embed_model(),
            "monitoring": "active"
            if (self.monitoring_task and not self.monitoring_task.done())
            else "inactive",
            "last_checked": self.last_checked.isoformat() if self.last_checked else None,
        }


# Singleton instance
agentic_content_generator = AgenticContentGenerator()
