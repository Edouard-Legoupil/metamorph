"""Document-section typing: what kind of section is this passage from?

A card section asking "what is the protection situation" should be able to favour
*findings* and *conclusions* over *methodology*. Metamorph had no document-section
axis at all — card sections map to ontology entity types, which is a different
question.

Classification is hybrid, for the reason Evidence Lab gives: pure rules miss
phrasing, pure LLM is slow and non-deterministic on unambiguous headings. So a
rule pass locks what it is sure of; an LLM is consulted only for headings the
rules did not match, and only when it is available. Every assignment records
which path produced it, so a curator can see why a chunk was labelled.

Labels propagate by position: a chunk with no heading of its own inherits the
last heading before it, which is how a document actually reads.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

log = logging.getLogger(__name__)

VOCABULARY = (
    "cover",
    "executive_summary",
    "context",
    "methodology",
    "findings",
    "conclusions",
    "recommendations",
    "lessons",
    "budget",
    "annex",
    "glossary",
    "references",
    "other",
)

# Keyword rules. Ordered from most specific to least; the first match wins.
_RULES: List[Tuple[str, Tuple[str, ...]]] = [
    ("cover", ("cover page", "title page", "front cover")),
    ("executive_summary", ("executive summary", "summary", "abstract", "synopsis")),
    ("methodology", ("methodology", "methods", "approach", "data collection",
                     "sampling", "evaluation design", "scope and method")),
    ("findings", ("findings", "results", "key findings", "evidence", "observations")),
    ("conclusions", ("conclusion", "conclusions", "overall assessment")),
    ("recommendations", ("recommendation", "recommendations", "next steps",
                         "way forward", "action points")),
    ("lessons", ("lessons learned", "lessons", "good practice", "best practice")),
    ("budget", ("budget", "financial", "expenditure", "resources", "cost")),
    ("annex", ("annex", "appendix", "appendices", "attachments")),
    ("glossary", ("glossary", "acronyms", "abbreviations", "definitions")),
    ("references", ("references", "bibliography", "works cited", "endnotes")),
    ("context", ("context", "background", "introduction", "situation",
                 "country profile", "overview", "humanitarian context")),
]

_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.*\S)\s*$")
_NUMBERED_HEADING_RE = re.compile(
    r"^\s{0,3}(?:\d+(?:\.\d+)*)[.)]?\s+([A-Z][^.\n]{2,80})$"
)
# A paragraph that is entirely bold is a heading the converter could not turn
# into an ATX heading ("**Executive Summary**"). Same guards as the chunker:
# short, one bold run, not a sentence.
_BOLD_HEADING_RE = re.compile(r"^\s{0,3}(?P<mark>\*\*|__)(?P<text>[^\n]{1,80}?)(?P=mark)\s*$")

LLM_SYSTEM = (
    "Classify a document section heading into exactly one label from this list: "
    + ", ".join(VOCABULARY)
    + '. Reply with JSON only: {"label": str, "reason": str}.'
)


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def classify_by_rules(heading: str) -> Optional[str]:
    text = _normalise(heading)
    if not text:
        return None
    for label, keywords in _RULES:
        for keyword in keywords:
            if keyword in text:
                return label
    return None


def classify_by_llm(heading: str, *, instance_id: Optional[str]) -> Optional[str]:
    """Ask the model, but only for a label in the vocabulary."""
    from app.services.kb import llm

    completion = llm.chat(
        [
            {"role": "system", "content": LLM_SYSTEM},
            {"role": "user", "content": heading},
        ],
        json_mode=True,
        operation="typing",
        instance_id=instance_id,
    )
    if completion is None:
        return None
    parsed = llm.parse_json(completion.text) or {}
    label = str(parsed.get("label") or "").strip().lower()
    return label if label in VOCABULARY else None


def find_heading(text: str) -> Optional[str]:
    """The heading a chunk *begins* with.

    The first heading, not the last: a chunk is labelled by the section it opens.
    Taking the last one labelled a document's opening section with its closing
    heading, which is how a "Recommendations" label ended up on an executive
    summary.
    """
    for line in (text or "").splitlines():
        match = _HEADING_RE.match(line)
        if match:
            return match.group(2).strip()
        bold = _BOLD_HEADING_RE.match(line)
        if bold:
            inner = bold.group("text").strip()
            if (
                inner
                and bold.group("mark") not in inner
                and not inner.endswith((".", "!", "?"))
            ):
                return inner
        numbered = _NUMBERED_HEADING_RE.match(line)
        if numbered and len(line.strip()) < 90:
            return numbered.group(1).strip()
    return None


def assign_section_types(
    chunk_texts: List[str],
    *,
    instance_id: Optional[str] = None,
    allow_llm: bool = False,
    max_llm_lookups: int = 12,
) -> List[Tuple[str, str]]:
    """Return ``(section_type, source)`` per chunk, in order.

    A chunk without its own heading inherits the previous chunk's label; the
    source then records ``inherited`` so the two cases stay distinguishable.
    """
    results: List[Tuple[str, str]] = []
    current: Optional[str] = None
    current_source = "default"
    llm_budget = max_llm_lookups

    for text in chunk_texts:
        heading = find_heading(text)
        if heading:
            label = classify_by_rules(heading)
            source = "rules" if label else None
            if label is None and allow_llm and llm_budget > 0:
                label = classify_by_llm(heading, instance_id=instance_id)
                source = "llm" if label else None
                llm_budget -= 1
            if label:
                current, current_source = label, source or "llm"
            else:
                # An unmatched heading starts a new unnamed section; inherit it
                # as "other" rather than keeping the previous section's label,
                # which would be actively wrong.
                current, current_source = "other", "default"
        if current:
            results.append((current, current_source if not heading else current_source))
        else:
            results.append(("other", "default"))
    return results


def apply_to_chunks(
    db,
    chunks: List[Any],
    *,
    instance_id: Optional[str] = None,
    allow_llm: Optional[bool] = None,
) -> Dict[str, int]:
    """Assign ``section_type`` on already-persisted chunk rows.

    ``allow_llm`` defaults from ``KB_SECTION_TYPING_LLM`` so a deployment can
    keep ingestion deterministic while a curator turns it on to improve a corpus.
    """
    import os

    if allow_llm is None:
        allow_llm = (os.getenv("KB_SECTION_TYPING_LLM") or "").strip().lower() in {
            "1", "true", "yes", "on"
        }
    assignments = assign_section_types(
        [c.content for c in chunks], instance_id=instance_id, allow_llm=allow_llm
    )
    counts: Dict[str, int] = {}
    for chunk, (label, source) in zip(chunks, assignments):
        chunk.section_type = label
        chunk.section_type_source = source
        counts[label] = counts.get(label, 0) + 1
    return counts


def section_typing_enabled() -> bool:
    import os

    return (os.getenv("KB_SECTION_TYPING") or "on").strip().lower() not in {
        "off", "0", "false", "no"
    }
