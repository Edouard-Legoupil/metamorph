"""
Contract tests for the wiki MCP server's tool surface.

These do not need a database: they assert the tools exist, are documented, and
reject bad arguments with a structured error instead of raising. That is what an
MCP client relies on — a tool that throws breaks the agent's turn; a tool that
returns {"error": ...} lets it recover.
"""

import json

import pytest

from wiki import server


EXPECTED_TOOLS = {
    "wiki_search",
    "wiki_get_card",
    "wiki_get_block",
    "wiki_list_cards",
    "wiki_graph",
    "wiki_sources",
    "wiki_stats",
}


def test_every_expected_tool_is_registered():
    names = {t.name for t in server.mcp._tool_manager.list_tools()}
    assert EXPECTED_TOOLS <= names, f"missing: {EXPECTED_TOOLS - names}"


def test_tools_have_descriptions():
    """An agent picks a tool from its description; an empty one is unusable."""
    for tool in server.mcp._tool_manager.list_tools():
        assert (tool.description or "").strip(), f"{tool.name} has no description"


def test_search_rejects_an_unknown_mode():
    payload = json.loads(server.wiki_search("term", mode="telepathic"))
    assert "error" in payload
    assert "unknown mode" in payload["error"]


def test_get_card_requires_an_id():
    assert "error" in json.loads(server.wiki_get_card(""))


def test_search_returns_the_documented_keys():
    """Structure contract: callers index these keys, so they must always exist."""
    payload = json.loads(server.wiki_search("anything", mode="lexical"))
    for key in ("query", "mode", "cards", "blocks", "documents", "degraded"):
        assert key in payload, f"wiki_search must always return {key!r}"


def test_sources_tool_reports_summary_and_listing():
    payload = json.loads(server.wiki_sources())
    assert "summary" in payload
    assert "sources" in payload
    assert payload["summary"]["total"] >= 1


def test_sources_enabled_filter_is_respected():
    payload = json.loads(server.wiki_sources(enabled_only=True))
    assert all(s.get("enabled") for s in payload["sources"])
