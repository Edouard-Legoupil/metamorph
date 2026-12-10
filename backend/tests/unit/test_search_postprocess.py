"""Search post-processing and reranking.

Recency, entity boost and the low-score cut are pure given hits; the reranker is
exercised through a stubbed HTTP client. The two properties that matter: a
dateless document is not penalised, and a failing reranker degrades rather than
raising.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services.kb import rerank
from app.services.kb.search import (
    Hit,
    apply_field_boost,
    apply_min_score_cut,
    apply_recency,
    recency_factor,
)


def _hit(score, **payload):
    return Hit(key=payload.get("key", "k"), kind="document", payload=payload, score=score)


# ----------------------------------------------------------------------
# Recency
# ----------------------------------------------------------------------
def test_this_year_scores_full_recency():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    assert recency_factor(datetime(2026, 1, 1, tzinfo=timezone.utc), now=now) == pytest.approx(1.0)


def test_older_documents_decay():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    recent = recency_factor(datetime(2025, 6, 1, tzinfo=timezone.utc), now=now)
    old = recency_factor(datetime(2015, 6, 1, tzinfo=timezone.utc), now=now)
    assert recent > old
    assert 0.0 <= old < 0.5


def test_a_dateless_document_is_not_penalised():
    assert recency_factor(None) == 1.0


def test_recency_weight_zero_leaves_scores_untouched():
    hits = [_hit(0.5, published_at="2010-01-01"), _hit(0.4, published_at="2026-01-01")]
    before = [h.score for h in hits]
    apply_recency(hits, 0.0)
    assert [h.score for h in hits] == before


def test_recency_reorders_toward_newer_when_weighted():
    now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    older_better = _hit(0.60, published_at="2014-01-01", title="old")
    newer_worse = _hit(0.55, published_at="2026-01-01", title="new")
    hits = [older_better, newer_worse]
    apply_recency(hits, 1.0, now=now)
    assert hits[0].payload["title"] == "new"


# ----------------------------------------------------------------------
# Field boost
# ----------------------------------------------------------------------
def test_boost_promotes_matching_hits():
    hits = [_hit(0.5, title="Kenya operation"), _hit(0.55, title="Uganda operation")]
    boosted = apply_field_boost(hits, ["Kenya"], 0.5)
    assert boosted[0].payload["title"] == "Kenya operation"


def test_weight_one_is_a_hard_filter():
    hits = [_hit(0.5, title="Kenya operation"), _hit(0.9, title="Uganda operation")]
    filtered = apply_field_boost(hits, ["Kenya"], 1.0)
    assert [h.payload["title"] for h in filtered] == ["Kenya operation"]


def test_a_filter_that_would_empty_the_results_falls_back_to_the_list():
    hits = [_hit(0.5, title="Uganda operation")]
    filtered = apply_field_boost(hits, ["Kenya"], 1.0)
    assert filtered == hits, "a hard filter must not return nothing"


def test_no_values_is_a_no_op():
    hits = [_hit(0.5, title="x"), _hit(0.4, title="y")]
    assert apply_field_boost(hits, [], 0.5) == hits


# ----------------------------------------------------------------------
# Low-score cut
# ----------------------------------------------------------------------
def test_cut_is_disabled_at_zero():
    hits = [_hit(0.9), _hit(0.5), _hit(0.1), _hit(0.05)]
    assert len(apply_min_score_cut(hits, 0.0)) == 4


def test_cut_drops_the_low_tail():
    hits = [_hit(0.9), _hit(0.8), _hit(0.2), _hit(0.1)]
    kept = apply_min_score_cut(hits, 0.3)
    assert len(kept) < 4
    assert all(h.score >= 0.2 for h in kept)


def test_cut_never_empties_a_small_list():
    hits = [_hit(0.9), _hit(0.1)]
    assert apply_min_score_cut(hits, 0.3) == hits


# ----------------------------------------------------------------------
# Reranker
# ----------------------------------------------------------------------
class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def test_unconfigured_reranker_degrades(monkeypatch):
    monkeypatch.delenv("RERANK_BASE_URL", raising=False)
    hits = [_hit(0.5, title="a", snippet="x"), _hit(0.4, title="b", snippet="y")]
    out, reason = rerank.rerank("q", hits)
    assert out is hits
    assert reason == "reranker not configured"


def test_reranker_error_degrades(monkeypatch):
    monkeypatch.setenv("RERANK_BASE_URL", "http://127.0.0.1:9/v1")

    class Broken:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

        def post(self, *a, **k):
            raise RuntimeError("down")

    monkeypatch.setattr(rerank.httpx, "Client", Broken)
    hits = [_hit(0.5, title="a", snippet="x")]
    out, reason = rerank.rerank("q", hits)
    assert out is hits
    assert "unavailable" in (reason or "")


def test_reranker_reorders_by_its_scores(monkeypatch):
    monkeypatch.setenv("RERANK_BASE_URL", "http://rerank.test/v1")

    class Ok:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

        def post(self, url, json=None, headers=None):
            # The second candidate is the relevant one.
            return _Resp({"results": [
                {"index": 0, "relevance_score": 0.1},
                {"index": 1, "relevance_score": 0.9},
            ]})

    monkeypatch.setattr(rerank.httpx, "Client", Ok)
    hits = [_hit(0.6, title="first", snippet="x"), _hit(0.5, title="second", snippet="y")]
    out, reason = rerank.rerank("q", hits)
    assert reason is None
    assert out[0].payload["title"] == "second"
    assert "rerank" in out[0].sources
