"""Section typing: rules first, LLM only for the ambiguous, labels inherited.

A deterministic rule pass must label the obvious headings; the model is a
fallback, not the primary classifier. These tests pin that, plus the inheritance
rule that makes a heading-less chunk take the label of the section it sits in.
"""

from __future__ import annotations

import pytest

from app.services.kb import section_typing as st


@pytest.mark.parametrize(
    "heading,expected",
    [
        ("Executive Summary", "executive_summary"),
        ("2. Methodology", "methodology"),
        ("Key Findings", "findings"),
        ("Conclusions and Recommendations", "conclusions"),
        ("Recommendations", "recommendations"),
        ("Lessons Learned", "lessons"),
        ("Annex A: Data", "annex"),
        ("Glossary of Terms", "glossary"),
        ("References", "references"),
        ("1. Introduction", "context"),
        ("Budget and Expenditure", "budget"),
        ("Cover Page", "cover"),
    ],
)
def test_rules_classify_common_headings(heading, expected):
    assert st.classify_by_rules(heading) == expected


def test_an_unrecognised_heading_has_no_rule_match():
    assert st.classify_by_rules("Preamble and acknowledgements of partners") is None


def test_find_heading_takes_the_heading_a_chunk_opens_with():
    """Regression: taking the LAST heading labelled an executive summary as
    'Findings' whenever a chunk spanned more than one section."""
    text = "# Executive Summary\n\nSome text.\n\n## Key Findings\n\nMore text."
    assert st.find_heading(text) == "Executive Summary"


def test_numbered_heading_without_hashes_is_recognised():
    text = "3.2 Recommendations\n\nThe evaluation recommends three actions."
    assert st.find_heading(text) == "Recommendations"


def test_a_chunk_without_a_heading_inherits_the_previous_label():
    chunks = [
        "# Key Findings\n\nCoverage rose.",
        "More detail with no heading of its own.",
    ]
    result = st.assign_section_types(chunks)
    assert result[0] == ("findings", "rules")
    assert result[1] == ("findings", "rules")


def test_an_unmatched_heading_does_not_inherit_the_previous_section():
    chunks = [
        "# Key Findings\n\nCoverage rose.",
        "# Acknowledgements\n\nThanks to partners.",
    ]
    result = st.assign_section_types(chunks)
    assert result[1][0] == "other"


def test_first_chunk_with_no_heading_is_other():
    result = st.assign_section_types(["Just a paragraph with no heading."])
    assert result == [("other", "default")]


def test_llm_is_not_consulted_when_rules_match(monkeypatch):
    called = []
    monkeypatch.setattr(st, "classify_by_llm", lambda *a, **k: called.append(1) or "findings")
    st.assign_section_types(["# Key Findings\n\nx"], allow_llm=True)
    assert called == []


def test_llm_is_consulted_for_an_unmatched_heading_when_allowed(monkeypatch):
    monkeypatch.setattr(st, "classify_by_llm", lambda heading, **k: "context")
    result = st.assign_section_types(
        ["# Preamble and acknowledgements\n\nx"], allow_llm=True
    )
    assert result[0] == ("context", "llm")


def test_llm_budget_bounds_the_number_of_lookups(monkeypatch):
    calls = []

    def fake(heading, **k):
        calls.append(heading)
        return "context"

    monkeypatch.setattr(st, "classify_by_llm", fake)
    chunks = [f"# Odd heading number {i}\n\ntext" for i in range(5)]
    st.assign_section_types(chunks, allow_llm=True, max_llm_lookups=2)
    assert len(calls) == 2


def test_llm_that_returns_a_label_outside_the_vocabulary_is_ignored(monkeypatch):
    from app.services.kb import llm

    class C:
        text = '{"label":"financial_annex","reason":"x"}'

    monkeypatch.setattr(llm, "chat", lambda *a, **k: C())
    assert st.classify_by_llm("Odd heading", instance_id="kbi_x") is None


def test_a_bold_paragraph_is_recognised_as_a_heading():
    """The converter's bold pseudo-headings classify like ATX headings."""
    import app.services.kb.section_typing as st

    assert st.find_heading("**Executive Summary**\n\nThe programme reached 1,200 families.") == "Executive Summary"
    result = st.assign_section_types(
        [
            "## Attachments\n\nSee the annex.",
            "**Executive Summary**\n\nThe programme reached 1,200 families.",
        ]
    )
    assert result[0][0] == "annex"
    assert result[1][0] == "executive_summary"
