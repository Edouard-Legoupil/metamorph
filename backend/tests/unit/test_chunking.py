"""Chunking: tokens, footnotes, and a substance floor.

The footnote behaviour is the point: a UN evaluation puts the evidence in the
footnote and "see 12" in the body, so the footnote text must travel with the
sentence that cites it — and must not be indexed twice.
"""

from __future__ import annotations

from app.services.kb import chunking


def _long(paragraphs: int = 6, words: int = 120) -> str:
    sentence = " ".join(["water"] * words)
    return "\n\n".join(f"{sentence}." for _ in range(paragraphs))


def test_empty_text_yields_no_chunks():
    assert chunking.chunk_text("") == []
    assert chunking.chunk_text("   \n  ") == []


def test_every_chunk_is_within_the_token_budget():
    specs = chunking.chunk_text(_long(), max_tokens=120, min_tokens=10)
    assert specs
    assert all(spec.token_count <= 200 for spec in specs)


def test_a_document_splits_into_several_chunks():
    specs = chunking.chunk_text(_long(paragraphs=10), max_tokens=100, min_tokens=10)
    assert len(specs) > 1


def test_a_tiny_block_merges_into_a_neighbour():
    text = "A substantial paragraph about water coverage in Kakuma camp. " * 6 + "\n\nTiny."
    specs = chunking.chunk_text(text, max_tokens=400, min_tokens=40)
    assert len(specs) == 1
    assert specs[0].merged is True


def test_footnote_text_is_inlined_into_the_citing_chunk():
    text = (
        "Water coverage reached 80 percent of households [12].\n\n"
        "12. UNHCR Kenya. 2024 evaluation of the WASH programme, annex 3, "
        "reporting latrine coverage and water point rehabilitation.\n"
    )
    specs = chunking.chunk_text(text, max_tokens=400, min_tokens=10)
    assert len(specs) >= 1
    body = "\n".join(spec.text for spec in specs)
    assert "annex 3" in body, "the footnote text must be searchable"
    assert any("12" in spec.footnotes_inlined for spec in specs)


def test_footnote_definition_is_not_indexed_twice():
    text = (
        "Coverage reached 80 percent [3].\n\n"
        "3. Evaluation report annex, reporting the exact coverage figure for 2024.\n"
    )
    specs = chunking.chunk_text(text, max_tokens=400, min_tokens=10)
    occurrences = sum(spec.text.count("reporting the exact coverage") for spec in specs)
    assert occurrences == 1


def test_a_caret_marker_is_recognised():
    text = (
        "Shelter kits were distributed ^7.\n\n"
        "7. Distribution records, Dadaab, February 2024, covering 4,200 households.\n"
    )
    specs = chunking.chunk_text(text, max_tokens=400, min_tokens=10)
    assert any(spec.footnotes_inlined for spec in specs)


def test_a_short_numbered_heading_stays_in_the_body():
    text = "1. Introduction\n\nThis section introduces the Kenya operation and its scope.\n"
    definitions, body = chunking.extract_footnotes(text)
    assert definitions == {}
    assert "Introduction" in body


def test_uncited_footnote_is_counted_not_lost():
    text = (
        "Body text with no citation at all, discussing the programme.\n\n"
        "5. A footnote nobody cites, with plenty of detail about the programme.\n"
    )
    stats = chunking.footnote_stats(text)
    assert stats["definitions"] == 1
    assert stats["uncited"] == 1


def test_footnote_stats_counts_cited_ones():
    text = (
        "Coverage [1].\n\n1. Definition one with enough words to count as prose here.\n"
    )
    stats = chunking.footnote_stats(text)
    assert stats["cited"] == 1
    assert stats["uncited"] == 0


def test_plain_adapter_returns_strings():
    out = chunking.chunk_text_plain("One paragraph.\n\nTwo paragraph.")
    assert all(isinstance(item, str) for item in out)


def test_token_count_is_stable_for_repeated_text():
    a = chunking.count_tokens("water sanitation funding")
    b = chunking.count_tokens("water sanitation funding")
    assert a == b and a > 0


def test_each_heading_starts_its_own_chunk():
    """A short document must not collapse its sections into one chunk, or
    section typing can only label it with one of them."""
    text = (
        "# Executive Summary\n\nCoverage reached 80 percent.\n\n"
        "## Key Findings\n\nLatrine coverage improved.\n\n"
        "## Recommendations\n\nExtend the contract.\n"
    )
    specs = chunking.chunk_text(text, max_tokens=450, min_tokens=50)
    assert len(specs) >= 3
    joined = [s.text for s in specs]
    assert any(t.startswith("# Executive Summary") for t in joined)
    assert any(t.startswith("## Key Findings") for t in joined)
    assert any(t.startswith("## Recommendations") for t in joined)


def test_a_numbered_table_row_is_not_a_footnote_definition():
    """`1 Contingency Plan …` is prose, not footnote 1.

    The plain-number form used to accept a number followed only by whitespace, so
    a table row, a budget line or a year-prefixed title became a "footnote
    definition" and was cut from the body. In one corpus this emptied 53 PDFs
    outright -- each was then marked ingested with zero chunks, invisible to
    search and to the graph.
    """
    text = (
        "1 Contingency Plan (C P) [COUNTRY Operation] Risk Covered: floods. "
        "Situation: displaced households receiving assistance within 72 hours.\n"
    )
    definitions, body = chunking.extract_footnotes(text)
    assert definitions == {}
    assert "Contingency Plan" in body


def test_a_misparsed_footnote_does_not_delete_the_document():
    """Whatever the heuristic decides, a document must still yield chunks.

    A PDF whose text extracted to one long line beginning "1 " matched as a
    footnote definition, so the body became empty and the document was recorded
    as ingested with zero chunks. Nothing is searchable in that state, and no
    error is reported.
    """
    text = "1 " + ("A contingency plan covering floods, shelter and water. " * 40)
    specs = chunking.chunk_text(text)
    assert specs, "the document must not disappear"
    assert sum(len(spec.text) for spec in specs) > 0


def test_a_heading_is_never_its_own_chunk():
    """A chunk that says only "### document-link (18)" is noise.

    Structured XML made this visible: every repeated group opens with a heading,
    so one 7.7 MB IATI file produced 1,183 chunks under 50 tokens, most of them a
    bare heading. The heading now rides with the block it introduces.
    """
    body = "\n".join(f"- item {n}" for n in range(400))
    text = f"### budget-line (400)\n\n{body}"
    specs = chunking.chunk_text(text, max_tokens=120, min_tokens=10)
    assert specs
    assert all(spec.text.strip() != "### budget-line (400)" for spec in specs)
    assert specs[0].text.startswith("### budget-line (400)")


def test_a_heading_with_no_body_is_still_kept():
    """A document whose last section is only a heading loses nothing."""
    specs = chunking.chunk_text("## Results\n", max_tokens=120)
    assert [spec.text for spec in specs] == ["## Results"]


def test_consecutive_headings_ride_with_the_content_they_announce():
    """A title and its subtitle must not become two chunks with no body.

    Every heading used to open its own section, so `# Title` followed by
    `## Section` produced a section that was one heading line — and a chunk that
    said only `## Section`. On one 95 KB security update that was 168 of 288
    chunks, each embedded as a document with nothing in it.
    """
    text = (
        "# Strictly Confidential\n\n"
        "## Monthly Operational Update\n\n"
        "### Global\n\n"
        "Cross-border tensions rose in the reporting period.\n"
    )
    specs = chunking.chunk_text(text, max_tokens=450)
    assert len(specs) == 1
    assert "Cross-border tensions" in specs[0].text
    assert specs[0].text.startswith("# Strictly Confidential")


def test_a_heading_only_tail_joins_the_section_above_it():
    text = "## Findings\n\nCoverage reached 80 percent.\n\n## Annexes\n"
    specs = chunking.chunk_text(text, max_tokens=450)
    assert len(specs) == 1
    assert "Annexes" in specs[0].text


def test_typographic_debris_never_becomes_its_own_chunk():
    """OCR of a stamped or tabular page yields "📌", "1", "# ±".

    They contain no word, a vector for one matches nothing real, and they made
    4,282 chunks under 40 characters in one corpus.
    """
    text = (
        "## Table of Contents\n\n"
        "📌\n\n"
        "1\n\n"
        "# ±\n\n"
        "The report covers three countries and their funding gaps.\n"
    )
    specs = chunking.chunk_text(text, max_tokens=450, min_tokens=10)
    assert all(len(spec.text.strip()) > 0 for spec in specs)
    assert not any(spec.text.strip() in {"📌", "1", "# ±"} for spec in specs)
    assert any("three countries" in spec.text for spec in specs)
