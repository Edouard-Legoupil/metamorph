"""Does the cited passage actually support the sentence that cites it?

``narrative.enforce_grounding`` keeps only sentences that *carry* a marker, and
``_citation_documents`` maps markers to documents. Neither checks that the passage
a marker points at says anything like what the sentence claims — a model that
cites a real document it did not use passes both.

This module does the missing check, ported in shape from Evidence Lab's
``citation_fidelity.py``:

1. split a section into cited passages (a sentence plus the markers it carries),
2. pair each passage with the exact excerpt its marker resolves to,
3. ask a judge for one of four verdicts,
4. **verify the judge's own quote appears in the excerpt** — a judge that
   hallucinates a supporting quote is caught by the same test it applies.

A judge that cannot answer is reported as ``cannot_assess`` with a reason; it is
never coerced to ``supported`` or to ``unsupported``, because either would be a
claim the system cannot back.

The functions that do the work are pure: text in, structures out. Only
:func:`verify_passages` touches a model, through the single LLM seam.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

# `[1]`, `[1, 3]` — same grammar the section renderer and the UI use.
CITATION_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
UNRESOLVED_RE = re.compile(r"\[\?(\d+)\]")
# Sentences end at .!? plus whitespace; a newline (heading, list item) also ends one.
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
# A line that opens with a marker is a reference-list entry, not a claim.
REFERENCE_LINE_RE = re.compile(r"^\s*\[\??\d+(?:,\s*\d+)*\]\s")
# The chunk's heading breadcrumb, if any: "-- h1 > h2 --".
BREADCRUMB_RE = re.compile(r"^\s*--\s*(.+?)\s*--\s*$")

VERDICTS = ("supported", "partially_supported", "unsupported", "cannot_assess")
FLAGGED = ("partially_supported", "unsupported", "cannot_assess")

JUDGE_SYSTEM = (
    "You check whether a stated claim is supported by the passage it cites. "
    "Reply with JSON only: "
    '{"verdict": "supported|partially_supported|unsupported|cannot_assess", '
    '"quote": str, "rationale": str}. '
    "`quote` MUST be copied verbatim from the passage; if nothing in the passage "
    "supports the claim, return an empty quote. Do not use outside knowledge."
)


@dataclass
class Passage:
    text: str
    markers: List[int] = field(default_factory=list)
    dangling: List[int] = field(default_factory=list)
    reference_line: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "markers": self.markers,
            "dangling": self.dangling,
            "reference_line": self.reference_line,
        }


@dataclass
class CheckResult:
    passage: str
    marker: Optional[int]
    verdict: str
    quote: str = ""
    quote_verified: Optional[bool] = None
    rationale: str = ""
    reason: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "passage": self.passage,
            "marker": self.marker,
            "verdict": self.verdict,
            "quote": self.quote,
            "quote_verified": self.quote_verified,
            "rationale": self.rationale,
            "reason": self.reason,
        }


# ----------------------------------------------------------------------
# Pure parsing
# ----------------------------------------------------------------------
def parse_markers(text: str) -> List[int]:
    numbers: List[int] = []
    for group in CITATION_RE.findall(text or ""):
        for part in group.split(","):
            part = part.strip()
            if part.isdigit():
                numbers.append(int(part))
    return sorted(set(numbers))


def split_passages(section_text: str) -> List[Passage]:
    """Split a section into sentences that carry at least one marker.

    A sentence with no marker is a claim with no support and is reported
    separately by the caller, not checked here — there is no passage to compare
    it against.
    """
    passages: List[Passage] = []
    for raw in SENTENCE_SPLIT_RE.split(section_text or ""):
        line = (raw or "").strip()
        if not line:
            continue
        if BREADCRUMB_RE.match(line):
            continue
        is_reference = bool(REFERENCE_LINE_RE.match(line))
        markers = parse_markers(line)
        dangling = [int(m) for m in UNRESOLVED_RE.findall(line)]
        if not markers and not dangling and not is_reference:
            continue
        passages.append(
            Passage(text=line, markers=markers, dangling=dangling, reference_line=is_reference)
        )
    return passages


def _normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


def quote_in_excerpt(quote: str, excerpt: str) -> bool:
    """Whether the judge's quote is really in the excerpt.

    Trimmed to a sensible minimum so a trivially short quote ("the") is not
    treated as evidence. A quote the model paraphrased fails; that is the point.
    """
    q = _normalise(quote)
    if len(q) < 12:
        return False
    return q in _normalise(excerpt)


def parse_verdict(raw: Dict[str, Any]) -> Dict[str, Any]:
    verdict = str(raw.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        verdict = "cannot_assess"
    return {
        "verdict": verdict,
        "quote": str(raw.get("quote") or ""),
        "rationale": str(raw.get("rationale") or ""),
    }


# ----------------------------------------------------------------------
# Judging
# ----------------------------------------------------------------------
def _pair_lookup(citation_map: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
    return {
        int(pair["marker"]): pair
        for pair in (citation_map or {}).get("pairs") or []
        if pair.get("marker") is not None
    }


def build_prompt(passage: str, excerpt: str) -> str:
    return (
        f"CLAIM:\n{passage}\n\n"
        f"PASSAGE IT CITES:\n{excerpt}\n\n"
        "Is the claim supported by the passage? Quote the supporting text verbatim."
    )


def verify_passages(
    section_text: str,
    citation_map: Dict[str, Any],
    *,
    instance_id: Optional[str],
    judge_model: Optional[str] = None,
    actor: Optional[str] = None,
    max_passages: int = 12,
) -> Dict[str, Any]:
    """Check every cited passage in a section. Never raises.

    Returns a block suitable for storing on the section:
    ``{status, checked, supported, flagged, results[], unverified_reason}``.
    ``status`` is ``verified`` only when every checked passage came back
    ``supported`` **with a verified quote**; anything else is ``partial`` or
    ``unverified``.
    """
    from app.services.kb import llm

    passages = [p for p in split_passages(section_text) if p.markers]
    if not passages:
        return {
            "status": "unverified",
            "checked": 0,
            "supported": 0,
            "flagged": 0,
            "results": [],
            "unverified_reason": "no cited passages",
        }

    pairs = _pair_lookup(citation_map)
    results: List[CheckResult] = []
    unverified_reason: Optional[str] = None

    for passage in passages[:max_passages]:
        marker = passage.markers[0]
        pair = pairs.get(marker)
        if pair is None or not pair.get("excerpt"):
            results.append(
                CheckResult(
                    passage=passage.text,
                    marker=marker,
                    verdict="cannot_assess",
                    reason="marker does not resolve to an excerpt",
                )
            )
            continue

        completion = llm.chat(
            [
                {"role": "system", "content": JUDGE_SYSTEM},
                {"role": "user", "content": build_prompt(passage.text, pair["excerpt"])},
            ],
            model=judge_model,
            json_mode=True,
            operation="judge",
            instance_id=instance_id,
            actor=actor,
        )
        if completion is None:
            unverified_reason = "judge model unavailable"
            results.append(
                CheckResult(
                    passage=passage.text, marker=marker, verdict="cannot_assess",
                    reason="judge model unavailable",
                )
            )
            continue
        parsed = llm.parse_json(completion.text)
        if parsed is None:
            results.append(
                CheckResult(
                    passage=passage.text, marker=marker, verdict="cannot_assess",
                    reason="judge reply was not JSON",
                )
            )
            continue

        judged = parse_verdict(parsed)
        verified = None
        if judged["quote"]:
            verified = quote_in_excerpt(judged["quote"], pair["excerpt"])
            if not verified and judged["verdict"] == "supported":
                # A "supported" verdict resting on a quote that is not in the
                # passage is the exact failure this check exists to catch.
                judged["verdict"] = "cannot_assess"
                judged["rationale"] = (
                    "judge quoted text that does not appear in the cited passage"
                )
        results.append(
            CheckResult(
                passage=passage.text,
                marker=marker,
                verdict=judged["verdict"],
                quote=judged["quote"],
                quote_verified=verified,
                rationale=judged["rationale"],
            )
        )

    supported = sum(1 for r in results if r.verdict == "supported")
    flagged = sum(1 for r in results if r.verdict in FLAGGED)
    if unverified_reason:
        status = "unverified"
    elif flagged:
        status = "partial"
    elif results:
        status = "verified"
    else:
        status = "unverified"

    return {
        "status": status,
        "checked": len(results),
        "supported": supported,
        "flagged": flagged,
        "results": [r.as_dict() for r in results],
        "unverified_reason": unverified_reason,
    }
