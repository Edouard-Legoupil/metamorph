"""Citation verification: does the cited passage support the sentence?

The pure functions are tested directly; the judge is stubbed. The property that
matters most is the last one: a judge that claims support using a quote that is
not in the passage must not produce a ``supported`` verdict.
"""

from __future__ import annotations

from app.services.kb import citation_check as cc


# ----------------------------------------------------------------------
# Parsing
# ----------------------------------------------------------------------
def test_single_and_multiple_markers():
    assert cc.parse_markers("Water coverage rose [1].") == [1]
    assert cc.parse_markers("Coverage rose [1, 3] and funding fell [2].") == [1, 2, 3]


def test_markers_are_deduplicated_and_sorted():
    assert cc.parse_markers("a [3] b [1] c [3]") == [1, 3]


def test_sentences_without_markers_are_not_passages():
    section = "Kenya hosts refugees. Water coverage rose to 80% [1]."
    passages = cc.split_passages(section)
    assert len(passages) == 1
    assert passages[0].markers == [1]


def test_reference_list_lines_are_flagged_not_dropped():
    section = "[1] UNHCR. 2024. Evaluation of the Kenya operation."
    passages = cc.split_passages(section)
    assert passages and passages[0].reference_line is True


def test_unresolved_marker_is_captured_as_dangling():
    passages = cc.split_passages("Coverage rose [?7].")
    assert passages and passages[0].dangling == [7]


def test_breadcrumb_lines_are_ignored():
    section = "-- h1 > findings --\nWater coverage rose [1]."
    assert len(cc.split_passages(section)) == 1


# ----------------------------------------------------------------------
# Quote verification
# ----------------------------------------------------------------------
def test_quote_present_in_excerpt_is_verified():
    excerpt = "Latrine coverage improved from 45% to 80% between 2022 and 2024."
    assert cc.quote_in_excerpt("coverage improved from 45% to 80%", excerpt) is True


def test_paraphrased_quote_fails():
    excerpt = "Latrine coverage improved from 45% to 80%."
    assert cc.quote_in_excerpt("coverage got much better", excerpt) is False


def test_trivially_short_quote_fails():
    assert cc.quote_in_excerpt("the", "the water point") is False


def test_quote_matching_is_whitespace_and_case_insensitive():
    excerpt = "Water  coverage   reached 80 percent."
    assert cc.quote_in_excerpt("water coverage reached 80 percent", excerpt) is True


# ----------------------------------------------------------------------
# Verdict parsing
# ----------------------------------------------------------------------
def test_unknown_verdict_becomes_cannot_assess():
    assert cc.parse_verdict({"verdict": "probably"})["verdict"] == "cannot_assess"


def test_known_verdicts_survive():
    for verdict in cc.VERDICTS:
        assert cc.parse_verdict({"verdict": verdict})["verdict"] == verdict


# ----------------------------------------------------------------------
# End-to-end with a stubbed judge
# ----------------------------------------------------------------------
def _citation_map(marker, excerpt):
    return {"pairs": [{"marker": marker, "document_id": "kbd_1",
                       "title": "Kenya evaluation", "url": "http://x", "excerpt": excerpt}]}


def test_supported_verdict_requires_a_verified_quote(monkeypatch):
    from app.services.kb import llm

    excerpt = "Latrine coverage improved from 45% to 80% between 2022 and 2024."

    def fake_chat(messages, **kwargs):
        class C:
            text = '{"verdict":"supported","quote":"coverage improved from 45% to 80%","rationale":"ok"}'
        return C()

    monkeypatch.setattr(llm, "chat", fake_chat)
    result = cc.verify_passages(
        "Latrine coverage improved substantially [1].",
        _citation_map(1, excerpt),
        instance_id="kbi_x",
    )
    assert result["status"] == "verified"
    assert result["supported"] == 1
    assert result["results"][0]["quote_verified"] is True


def test_a_hallucinated_quote_downgrades_supported_to_cannot_assess(monkeypatch):
    from app.services.kb import llm

    excerpt = "Latrine coverage improved from 45% to 80% between 2022 and 2024."

    def fake_chat(messages, **kwargs):
        class C:
            # Claims support, but the quote is nowhere in the passage.
            text = '{"verdict":"supported","quote":"coverage tripled to 200%","rationale":"x"}'
        return C()

    monkeypatch.setattr(llm, "chat", fake_chat)
    result = cc.verify_passages(
        "Coverage tripled to 200% [1].", _citation_map(1, excerpt), instance_id="kbi_x"
    )
    assert result["results"][0]["verdict"] == "cannot_assess"
    assert result["results"][0]["quote_verified"] is False
    assert result["status"] == "partial"


def test_unsupported_verdict_is_flagged(monkeypatch):
    from app.services.kb import llm

    def fake_chat(messages, **kwargs):
        class C:
            text = '{"verdict":"unsupported","quote":"","rationale":"different programme"}'
        return C()

    monkeypatch.setattr(llm, "chat", fake_chat)
    result = cc.verify_passages(
        "Shelter kits were distributed [1].",
        _citation_map(1, "Water points were rehabilitated in Kakuma."),
        instance_id="kbi_x",
    )
    assert result["status"] == "partial"
    assert result["flagged"] == 1


def test_a_missing_judge_is_unverified_not_supported(monkeypatch):
    from app.services.kb import llm

    monkeypatch.setattr(llm, "chat", lambda *a, **k: None)
    result = cc.verify_passages(
        "Coverage rose [1].", _citation_map(1, "Coverage rose 45% to 80%."), instance_id="kbi_x"
    )
    assert result["status"] == "unverified"
    assert result["results"][0]["verdict"] == "cannot_assess"


def test_a_marker_with_no_pair_is_cannot_assess(monkeypatch):
    from app.services.kb import llm

    monkeypatch.setattr(llm, "chat", lambda *a, **k: None)
    result = cc.verify_passages("Coverage rose [1].", {"pairs": []}, instance_id="kbi_x")
    assert result["results"][0]["reason"] == "marker does not resolve to an excerpt"


def test_a_section_without_markers_is_unverified():
    result = cc.verify_passages("No citations here.", {"pairs": []}, instance_id="kbi_x")
    assert result["status"] == "unverified"
    assert result["unverified_reason"] == "no cited passages"
