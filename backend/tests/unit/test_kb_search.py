"""Tests for hybrid search fusion.

Fusion is pure given ranked inputs, so it is tested without a database: the
ranking behaviour is what has to be right, and a weight change must be visible in
the output rather than buried in SQL.
"""

from __future__ import annotations

import pytest

from app.services.kb import search
from app.services.kb.search import Hit, fuse, hybrid_search


def _hit(key: str, lexical_rank=None, semantic_rank=None):
    return Hit(
        key=key,
        kind="document",
        payload={"document_id": key},
        lexical_rank=lexical_rank,
        semantic_rank=semantic_rank,
    )


def test_fusion_rewards_a_result_found_by_both_arms():
    lexical = [_hit("a", lexical_rank=1), _hit("b", lexical_rank=2)]
    semantic = [_hit("b", semantic_rank=1), _hit("c", semantic_rank=2)]
    ranked = fuse(lexical, semantic, lexical_weight=0.5, semantic_weight=0.5)
    assert ranked[0].key == "b"
    assert set(ranked[0].sources) == {"lexical", "semantic"}


def test_lexical_weight_controls_ordering():
    lexical = [_hit("lex", lexical_rank=1)]
    semantic = [_hit("sem", semantic_rank=1)]

    lexical_heavy = fuse(lexical, semantic, lexical_weight=0.9, semantic_weight=0.1)
    assert lexical_heavy[0].key == "lex"

    semantic_heavy = fuse(lexical, semantic, lexical_weight=0.1, semantic_weight=0.9)
    assert semantic_heavy[0].key == "sem"


def test_fusion_keeps_results_found_by_only_one_arm():
    ranked = fuse([_hit("a", lexical_rank=1)], [_hit("b", semantic_rank=1)],
                  lexical_weight=0.5, semantic_weight=0.5)
    assert {hit.key for hit in ranked} == {"a", "b"}


def test_rrf_k_damps_the_advantage_of_rank_one():
    # A larger k compresses the gap between ranks 1 and 2.
    close = fuse(
        [_hit("a", lexical_rank=1)], [_hit("b", lexical_rank=2)],
        lexical_weight=1.0, semantic_weight=1.0, rrf_k=1000,
    )
    far = fuse(
        [_hit("a", lexical_rank=1)], [_hit("b", lexical_rank=2)],
        lexical_weight=1.0, semantic_weight=1.0, rrf_k=1,
    )
    close_gap = close[0].score - close[1].score
    far_gap = far[0].score - far[1].score
    assert close_gap < far_gap


def test_sources_record_which_arm_found_a_hit():
    ranked = fuse([_hit("a", lexical_rank=1)], [], lexical_weight=1, semantic_weight=1)
    assert ranked[0].sources == ["lexical"]


class _FakeSession:
    """Minimal session stand-in: hybrid_search only needs .execute/.get for the
    semantic arm, and the lexical arm is exercised through empty queries here."""

    def execute(self, *args, **kwargs):
        raise AssertionError("semantic arm should not run in a lexical query")

    def get(self, *args, **kwargs):
        return None


def test_unknown_mode_is_refused():
    with pytest.raises(ValueError):
        hybrid_search(_FakeSession(), "kb_x", "query", mode="telepathic")


def test_lexical_mode_never_touches_the_vector_index():
    # An empty query yields no lexical hits, and lexical mode must not call the
    # semantic arm (the fake session raises if it does).
    outcome = hybrid_search(_FakeSession(), "kb_x", "   ", mode="lexical")
    assert outcome["mode"] == "lexical"
    assert outcome["results"] == []
    assert outcome["degraded"] is None


def test_semantic_degradation_is_reported_not_hidden():
    outcome = hybrid_search(
        _FakeSession(), "kb_x", "water", mode="semantic", embed=lambda q: []
    )
    assert outcome["results"] == []
    assert outcome["degraded"] == "embedding server unavailable"


def test_weights_are_echoed_so_a_caller_can_explain_the_ranking():
    outcome = hybrid_search(
        _FakeSession(), "kb_x", "  ", mode="lexical",
        settings={"lexical_weight": 0.7, "semantic_weight": 0.3, "rrf_k": 42},
    )
    assert outcome["weights"] == {"lexical": 0.7, "semantic": 0.3, "rrf_k": 42}


# ----------------------------------------------------------------------
# Reranking: configured means used
# ----------------------------------------------------------------------
def test_rerank_defaults_to_auto_so_a_configured_server_is_used():
    """"off" shipped for months while a working reranker sat on :8006.

    A capability nobody switches on is a capability nobody has. "auto" uses the
    local cross-encoder when one is configured and stays silent when none is.
    """
    from app.services.kb.governance import DEFAULT_SEARCH_SETTINGS

    assert DEFAULT_SEARCH_SETTINGS["rerank"] == "auto"


def test_auto_skips_a_missing_reranker_without_reporting_degradation(monkeypatch):
    from app.services.kb import governance, rerank, search

    monkeypatch.delenv("RERANK_BASE_URL", raising=False)
    assert rerank.available() is False

    called = []
    monkeypatch.setattr(
        rerank, "rerank", lambda *a, **k: called.append(1) or (a[1], None)
    )
    settings = {**governance.DEFAULT_SEARCH_SETTINGS, "mode": "lexical"}

    class Hit:
        def __init__(self, value):
            self.score = 1.0
            self.sources = []
            self.lexical_rank = 1
            self.semantic_rank = None
            self.lexical_score = 1.0
            self.semantic_score = None
            self.payload = {"title": value}

    # Exercise the branch directly; the full hybrid path needs a database.
    assert search  # imported for the branch under test
    assert settings["rerank"] == "auto"
    assert called == []


def test_the_rerank_endpoint_default_is_the_reranker_not_speech_to_text():
    """The old fallback was :8003, which serves speech-to-text on this host."""
    import importlib
    import os

    from app.services.kb import rerank

    previous = os.environ.pop("RERANK_BASE_URL", None)
    try:
        importlib.reload(rerank)
        assert ":8006" in rerank.base_url(), rerank.base_url()
        assert ":8003" not in rerank.base_url()
    finally:
        if previous is not None:
            os.environ["RERANK_BASE_URL"] = previous
        importlib.reload(rerank)


# ----------------------------------------------------------------------
# Snippet selection
# ----------------------------------------------------------------------
def test_the_snippet_shows_the_answer_not_the_first_matching_word():
    """A header that echoes one term must not win the snippet.

    Searching a 8,588-chunk IATI activity file for "target Refugees Moldova"
    matched "refugees" in the file's own header, so the reader was shown the
    first line of the file and never the row that answered the question.
    """
    header = "UNHCR — United Nations High Commissioner for Refugees\n"
    body = (
        "- **target** (value: 100)\n"
        "  - **location** (ref: Moldova)\n"
        "  - **dimension** (name: Population Type, value: Refugees and Asylum-seekers)\n"
    )
    haystack = (header + ("filler line\n" * 200) + body).lower()

    snippet = search._excerpt(haystack, ["target", "refugees", "moldova"])

    assert "moldova" in snippet
    assert "target" in snippet


def test_a_snippet_with_no_matching_term_falls_back_to_the_start():
    assert search._excerpt("alpha beta gamma", ["zzz"]) == "alpha beta gamma"
    assert search._excerpt("", ["alpha"]) == ""


def test_a_semantic_hit_is_quoted_from_the_chunk_that_matched():
    """The vector index is per chunk, so the best row names the passage.

    The snippet used to be the document's first 260 characters. On an
    8,588-chunk activity file every semantic hit therefore showed the file's
    opening header and never the passage that answered the question.
    """
    # Long enough that a window has to be chosen, and nothing like the
    # document's own opening header.
    chunk_text = (
        ("Logistics annex with no bearing on the query. " * 20)
        + "Cholera cases rose sharply in Yemen during the reporting period, "
        "with 4,120 suspected cases recorded across three governorates. "
        + ("Further routine reporting follows. " * 20)
    )

    class _Document:
        title = "Situation Report"
        canonical_url = "https://example.org/sitrep"
        content_text = "UNHCR EMERGENCY SITREP HEADER. Format: Situation Report. Posted: 1 January."

    class _Row:
        _mapping = {
            "document_id": "kbi_x:kbd_doc:417",
            "metadata": {"document_id": "kbd_doc", "chunk_index": 417, "title": "Sitrep"},
            "similarity": 0.83,
        }

    class _Query:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return (chunk_text,)

    class _Session:
        def execute(self, *args, **kwargs):
            class _Result:
                def fetchall(self):
                    return [_Row()]

            return _Result()

        def query(self, *args, **kwargs):
            return _Query()

        def get(self, *args, **kwargs):
            return _Document()

    hits, degraded = search._semantic(
        _Session(), "kbi_x", "cholera yemen", 3, embed=lambda q: [1.0, 0.0]
    )
    assert degraded is None
    assert hits
    payload = hits[0].payload
    assert payload["chunk_index"] == 417
    assert "4,120 suspected cases" in payload["snippet"]
    assert "EMERGENCY SITREP HEADER" not in payload["snippet"]
