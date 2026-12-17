"""Contract tests for the per-instance KB MCP server.

Nothing here needs a database. What an MCP client depends on is the *shape* of
the surface: the tools exist, their descriptions say when to use them, bad
arguments come back as a structured error rather than an exception, and the
server can only read.
"""

from __future__ import annotations

import json
import pathlib

import pytest

from kb import queries, server

EXPECTED_TOOLS = {
    "kb_info",
    "kb_coverage",
    "kb_statuses",
    "kb_citation_health",
    "kb_search",
    "kb_list_cards",
    "kb_get_card",
    "kb_find_entity",
    "kb_get_entity",
    "kb_list_entities",
    "kb_find_facts",
    "kb_related_entities",
    "kb_registry",
    "kb_pending_suggestions",
    "kb_ontology",
    "kb_relations",
    "kb_list_frameworks",
    "kb_framework_components",
    "kb_document_mappings",
    "kb_component_documents",
}


def _tools():
    return server.mcp._tool_manager.list_tools()


def test_every_expected_tool_is_registered():
    names = {tool.name for tool in _tools()}
    assert EXPECTED_TOOLS <= names, f"missing: {EXPECTED_TOOLS - names}"


def test_every_tool_has_a_description():
    for tool in _tools():
        assert (tool.description or "").strip(), f"{tool.name} has no description"


def test_server_publishes_calling_instructions():
    """An agent picks a tool from guidance; the server must give some."""
    assert "read-only" in server.INSTRUCTIONS.lower()
    assert "draft" in server.INSTRUCTIONS.lower()


def test_unknown_search_mode_is_a_structured_error():
    payload = json.loads(server.kb_search("term", mode="telepathic"))
    assert "error" in payload and "unknown mode" in payload["error"]


def test_out_of_range_limit_is_refused_and_names_the_range():
    payload = json.loads(server.kb_search("term", limit=999))
    assert "error" in payload
    assert str(server.MAX_LIMIT) in payload["error"]


def test_empty_query_is_refused():
    assert "error" in json.loads(server.kb_search("   "))


def test_get_card_requires_an_identifier():
    assert "error" in json.loads(server.kb_get_card())


def test_related_entities_bounds_the_depth():
    payload = json.loads(server.kb_related_entities("e1", depth=9))
    assert "error" in payload and "depth" in payload["error"]


def test_registry_rejects_a_non_integer_limit():
    payload = json.loads(server.kb_registry(limit="lots"))
    assert "error" in payload


def test_framework_tools_refuse_a_missing_identifier():
    assert "error" in json.loads(server.kb_framework_components(""))
    assert "error" in json.loads(server.kb_document_mappings(""))
    assert "error" in json.loads(server.kb_component_documents(""))


def test_component_documents_names_the_valid_bands():
    payload = json.loads(server.kb_component_documents("GCM7", min_band="NONSENSE"))
    assert "error" in payload
    assert "FUNDAMENTAL" in payload["error"]


def test_queries_module_is_select_only():
    """The read-only guarantee is structural; this test keeps it that way."""
    source = pathlib.Path(queries.__file__).read_text(encoding="utf-8").upper()
    for verb in ("INSERT INTO", "UPDATE ", "DELETE FROM", "DROP TABLE", "ALTER TABLE"):
        assert verb not in source, f"queries.py must not contain {verb!r}"


def test_pagination_validator_accepts_bounds():
    assert server._limit(1) == 1
    assert server._limit(50) == 50
    with pytest.raises(ValueError):
        server._limit(0)
    with pytest.raises(ValueError):
        server._limit(51)


# ----------------------------------------------------------------------
# Optional bearer gate
# ----------------------------------------------------------------------
def test_bearer_gate_refuses_a_missing_token():
    import asyncio

    from kb.server import BearerGate

    async def inner(scope, receive, send):  # pragma: no cover - must not run
        raise AssertionError("the gate must not forward an unauthenticated request")

    sent = []

    async def send(message):
        sent.append(message)

    gate = BearerGate(inner, "s3cret")
    scope = {"type": "http", "headers": []}
    asyncio.run(gate(scope, None, send))
    assert sent[0]["status"] == 401
    assert b"Bearer" in dict(sent[0]["headers"])[b"www-authenticate"]


def test_bearer_gate_forwards_a_valid_token():
    import asyncio

    from kb.server import BearerGate

    forwarded = {}

    async def inner(scope, receive, send):
        forwarded["ok"] = True

    async def send(message):  # pragma: no cover
        pass

    gate = BearerGate(inner, "s3cret")
    scope = {"type": "http", "headers": [(b"authorization", b"Bearer s3cret")]}
    asyncio.run(gate(scope, None, send))
    assert forwarded.get("ok") is True


def test_auth_token_binding_exists_and_defaults_to_open(monkeypatch):
    """Regression: the name was dropped while the gate still read it, so the
    server raised NameError on startup. Import-time presence is the contract."""
    import importlib

    import kb.server as server_module

    assert hasattr(server_module, "AUTH_TOKEN")
    assert server_module.AUTH_TOKEN == ""  # no token configured in the test env
    importlib.reload(server_module)
    assert hasattr(server_module, "AUTH_TOKEN")


def test_entity_tier_clause_hides_mentioned_and_rejected_by_default():
    clause = queries._tier_clause(False)
    assert "mentioned" in clause and "rejected" in clause
    clause = queries._tier_clause(True)
    assert "mentioned" not in clause and "rejected" in clause


def test_find_facts_refuses_an_empty_query():
    payload = json.loads(server.kb_find_facts("   "))
    assert "error" in payload


def test_find_facts_is_registered_and_documented():
    tool = server.mcp._tool_manager.get_tool("kb_find_facts")
    assert tool is not None
    assert "fact" in (tool.description or "").lower()
