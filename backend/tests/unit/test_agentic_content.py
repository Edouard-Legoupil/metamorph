"""
Unit tests for the content-generation pipeline.

Replaces a CrewAI-era test file that patched the *class* while the module-level
singleton had already been constructed, so it exercised the real object -- and
called ``start_monitoring()``, an infinite loop, which hung the whole suite. A
test suite that never finishes is worse than one that fails.

These tests target the LangGraph implementation and never open a socket: the HTTP
calls are patched at the module boundary.
"""

from unittest.mock import patch

import pytest

from app.services import agentic_content as ac


class TestPipelineShape:
    def test_five_named_nodes(self):
        assert set(ac.NODE_NAMES) == {
            "researcher",
            "analyst",
            "writer",
            "editor",
            "coordinator",
        }

    def test_all_nodes_are_registered_in_the_compiled_graph(self):
        gen = ac.AgenticContentGenerator()
        assert set(ac.NODE_NAMES) <= set(gen.graph.nodes)

    def test_status_reports_langgraph(self):
        status = ac.AgenticContentGenerator().get_agent_status()
        assert status["framework"] == "langgraph"

    def test_status_marks_every_node_ready(self):
        status = ac.AgenticContentGenerator().get_agent_status()
        assert all(v["status"] == "ready" for v in status["agents"].values())

    def test_status_exposes_the_llm_route(self):
        """The route must be visible without reading the image."""
        status = ac.AgenticContentGenerator().get_agent_status()
        assert status["llm_base_url"].startswith("http")
        assert status["model"]


class TestTemplateSelection:
    @pytest.mark.parametrize(
        "entity_type,expected",
        [
            ("Donor", "KC-1"),
            ("Organization", "KC-1"),
            ("Region", "KC-2"),
            ("Evaluation", "KC-3"),
            ("ImplementingPartner", "KC-4"),
            ("Operation", "KC-5"),
            ("Crisis", "KC-6"),
            (None, "KC-1"),
            ("Unknown", "KC-1"),
        ],
    )
    def test_mapping(self, entity_type, expected):
        assert ac.AgenticContentGenerator._select_card_template(entity_type) == expected


class TestThinkingIsDisabled:
    def test_request_asks_the_server_to_skip_reasoning(self):
        """Measured: a 500-token reasoning request returned content=null.

        Every node in this pipeline is a bounded text transformation, so the
        thinking phase consumes the whole budget and produces no answer.
        """
        captured = {}

        class FakeResp:
            status_code = 200

            def json(self):
                return {"choices": [{"message": {"content": "ok"}}]}

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, json=None, headers=None):
                captured.update(json or {})
                return FakeResp()

        gen = ac.AgenticContentGenerator()
        with patch.object(ac.httpx, "AsyncClient", FakeClient):
            import asyncio

            text, errors = asyncio.run(gen._complete("sys", "user"))

        assert text == "ok"
        assert captured["chat_template_kwargs"] == {"enable_thinking": False}
        assert errors == []

    def test_http_failure_is_reported_not_raised(self):
        class FakeResp:
            status_code = 503
            text = "unavailable"

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, *a, **k):
                return FakeResp()

        gen = ac.AgenticContentGenerator()
        with patch.object(ac.httpx, "AsyncClient", FakeClient):
            import asyncio

            text, errors = asyncio.run(gen._complete("sys", "user"))
        assert text == ""
        assert errors and "503" in errors[0]


class TestStripThink:
    def test_plain_text_passes_through(self):
        assert ac._strip_think("hello") == "hello"

    def test_none_becomes_empty(self):
        assert ac._strip_think(None) == ""

    def test_trailing_whitespace_is_trimmed(self):
        assert ac._strip_think("  hi  ") == "hi"


class TestResultShape:
    def test_query_result_always_has_the_documented_keys(self):
        """Callers index these; a missing key is an exception in the endpoint."""
        gen = ac.AgenticContentGenerator()

        async def fake_invoke(_state):
            return {"content": "body", "sources": {}, "errors": []}

        import asyncio

        with patch.object(gen.graph, "ainvoke", fake_invoke):
            result = asyncio.run(gen.generate_content_from_query("q"))
        for key in ("success", "content", "sources", "model_used", "warnings"):
            assert key in result

    def test_failure_returns_an_error_instead_of_raising(self):
        gen = ac.AgenticContentGenerator()

        async def boom(_state):
            raise RuntimeError("graph exploded")

        import asyncio

        with patch.object(gen.graph, "ainvoke", boom):
            result = asyncio.run(gen.generate_content_from_query("q"))
        assert result["success"] is False
        assert "graph exploded" in result["error"]


class TestChangeGeneration:
    def test_empty_generation_does_not_write_a_card(self):
        gen = ac.AgenticContentGenerator()

        async def empty(_state):
            return {"content": "", "errors": ["no source material found"]}

        import asyncio

        with patch.object(gen.graph, "ainvoke", empty):
            result = asyncio.run(gen.generate_new_content_from_change({"entity_id": "e1"}))
        assert result["success"] is False
        assert "no content" in result["error"]

    def test_successful_generation_persists_a_card(self):
        """The regression: generation produced text that was never stored."""
        gen = ac.AgenticContentGenerator()

        async def body(_state):
            return {"content": "# T\n\n## A\n\nb", "card_template_id": "KC-1", "errors": []}

        import asyncio

        with patch.object(gen.graph, "ainvoke", body), patch(
            "app.services.knowledge_cards.acreate_knowledge_card",
            return_value={"id": "card-1", "blocks": [{}], "embedded_sections": ["A"]},
        ) as create:
            result = asyncio.run(
                gen.generate_new_content_from_change({"entity_id": "e1", "confidence": 0.9})
            )
        assert result["success"] is True
        assert result["card_id"] == "card-1"
        assert create.call_args.kwargs["source_entity"] == "e1"
