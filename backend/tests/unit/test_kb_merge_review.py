"""Second-turn review for similarity-based merge candidates."""

from __future__ import annotations

import pytest

from app.services.kb import llm, merge_review


class _Completion:
    def __init__(self, text):
        self.text = text
        self.model = "stub-model"


def test_a_merge_verdict_is_parsed_with_its_rationale(monkeypatch):
    monkeypatch.setattr(
        llm,
        "chat",
        lambda *a, **k: _Completion('{"verdict":"merge","rationale":"same organisation"}'),
    )

    result = merge_review.review("UNHCR", "UN High Commissioner for Refugees", "Organisation")

    assert result["verdict"] == "merge"
    assert result["checked"] is True
    assert result["rationale"] == "same organisation"


def test_a_distinct_verdict_is_not_treated_as_merge(monkeypatch):
    monkeypatch.setattr(
        llm,
        "chat",
        lambda *a, **k: _Completion('{"verdict":"distinct","rationale":"different countries"}'),
    )

    result = merge_review.review(
        "Chad Annual Results Report 2025",
        "Colombia Annual Results Report 2025",
        "Document",
    )

    assert result["verdict"] == "distinct"
    assert result["checked"] is True


@pytest.mark.parametrize(
    "reply",
    [None, "not json", '{"verdict":"maybe","rationale":""}'],
)
def test_an_unusable_reply_is_unreviewed_not_merge(monkeypatch, reply):
    monkeypatch.setattr(
        llm,
        "chat",
        lambda *a, **k: None if reply is None else _Completion(reply),
    )

    result = merge_review.review("A", "B", "Country")

    assert result["verdict"] == merge_review.UNREVIEWED
    assert result["checked"] is False
