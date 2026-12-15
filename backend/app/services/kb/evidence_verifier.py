"""Verify that a model's cited evidence is actually in the source chunk.

The extraction prompt asks the model for a short verbatim quote supporting each
fact. A prompt instruction is not a guarantee: a model can paraphrase, cite a
sentence from another chunk, or invent a plausible quote. This module performs
the deterministic check the prompt cannot:

* **exact** — the quote appears verbatim in the chunk (whitespace collapsed);
* **fuzzy** — the quote appears after Unicode NFKC, case-folding and
  punctuation/whitespace normalisation;
* **relation ends** — a relation's evidence must name both its endpoints (or
  both endpoints must sit within a short window around the quote);
* **not found** — the quote is absent: the candidate is held as
  ``evidence_not_found`` rather than written to the graph;
* **missing** — the model supplied no quote: the fact is kept with
  ``evidence_status="missing"`` under the default ``verify`` policy, or held
  under the stricter ``require`` policy.

The module is pure (text in, dicts out) so it is cheap to test and has no
dependency on the model client.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple

# Status values stored on a fact and reported in extraction stats.
STATUS_VERIFIED = "verified"
STATUS_VERIFIED_FUZZY = "verified_fuzzy"
STATUS_MISSING = "missing"
STATUS_NOT_FOUND = "not_found"
STATUS_UNCHECKED = "unchecked"

METHOD_EXACT = "exact"
METHOD_FUZZY = "fuzzy"

# How far apart two relation endpoints may sit around the quote and still count
# as stated together (characters in normalised source text).
RELATION_WINDOW = 400

_WORD_RE = re.compile(r"[^\w]+", re.UNICODE)


def collapse(text: Any) -> str:
    """Whitespace collapsed to single spaces, outer whitespace trimmed."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def fold(text: Any) -> str:
    """Case-, punctuation- and Unicode-compatibility-insensitive form."""
    normalised = unicodedata.normalize("NFKC", str(text or "")).casefold()
    normalised = _WORD_RE.sub(" ", normalised)
    return re.sub(r"\s+", " ", normalised).strip()


def match_quote(quote: Any, source: Any) -> Optional[str]:
    """Return the match method if ``quote`` appears in ``source``, else None."""
    quote_text = collapse(quote)
    if not quote_text:
        return None
    source_text = collapse(source)
    if not source_text:
        return None
    if quote_text in source_text:
        return METHOD_EXACT
    folded_quote = fold(quote_text)
    if folded_quote and folded_quote in fold(source_text):
        return METHOD_FUZZY
    return None


def _names_in_text(names: Iterable[Any], text: Any) -> bool:
    haystack = fold(text)
    if not haystack:
        return False
    for name in names:
        needle = fold(name)
        if needle and needle in haystack:
            return True
    return False


def _both_names_around_quote(
    source_name: Any,
    target_name: Any,
    quote: str,
    source: str,
    *,
    window: int = RELATION_WINDOW,
) -> bool:
    """Both relation ends appear near the quote in the source chunk."""
    folded_source = fold(source)
    folded_quote = fold(quote)
    if not folded_source or not folded_quote:
        return False
    position = folded_source.find(folded_quote)
    if position < 0:
        position = 0
    start = max(0, position - window)
    end = min(len(folded_source), position + len(folded_quote) + window)
    window_text = folded_source[start:end]
    left = fold(source_name)
    right = fold(target_name)
    if not left or not right:
        return False
    return left in window_text and right in window_text


def verify_evidence(
    quote: Any,
    source: Any,
    *,
    kind: str = "fact",
    names: Sequence[Any] = (),
    source_name: Any = None,
    target_name: Any = None,
    policy: str = "verify",
) -> Dict[str, Any]:
    """Check one fact's cited quote against its source chunk.

    Returns ``{"status", "method", "code", "reason"}`` where ``status`` is one
    of the module constants. ``code`` is the structured rejection reason to use
    when the fact is held (``None`` when acceptable under the policy).
    """
    policy = (policy or "verify").strip().lower()
    if policy == "off":
        return {
            "status": STATUS_UNCHECKED,
            "method": None,
            "code": None,
            "reason": None,
        }
    quote_text = collapse(quote)
    if not quote_text:
        if policy == "require":
            return {
                "status": STATUS_MISSING,
                "method": None,
                "code": "evidence_missing",
                "reason": "no supporting quote was supplied and the evidence policy requires one",
            }
        return {
            "status": STATUS_MISSING,
            "method": None,
            "code": None,
            "reason": None,
        }
    method = match_quote(quote_text, source)
    if method is None:
        return {
            "status": STATUS_NOT_FOUND,
            "method": None,
            "code": "evidence_not_found",
            "reason": "the cited evidence was not found in the source text",
        }
    status = STATUS_VERIFIED if method == METHOD_EXACT else STATUS_VERIFIED_FUZZY
    if kind == "relation" and source_name and target_name:
        if not (
            _names_in_text((source_name,), quote_text)
            and _names_in_text((target_name,), quote_text)
        ) and not _both_names_around_quote(source_name, target_name, quote_text, source):
            return {
                "status": STATUS_NOT_FOUND,
                "method": method,
                "code": "evidence_relation_ends_missing",
                "reason": "the cited evidence does not name both ends of the relation",
            }
    return {
        "status": status,
        "method": method,
        "code": None,
        "reason": None,
    }


def fact_evidence_fields(
    verdict: Dict[str, Any],
    quote: Any,
    *,
    chunk_index: Optional[int] = None,
) -> Dict[str, Any]:
    """The keys stored on an accepted fact/triple/property for provenance."""
    fields: Dict[str, Any] = {
        "evidence": collapse(quote)[:1000] if collapse(quote) else None,
        "evidence_status": verdict.get("status"),
        "evidence_method": verdict.get("method"),
    }
    if chunk_index is not None:
        fields["chunk_index"] = int(chunk_index)
    return fields


def summarise_facts(
    items: Sequence[Dict[str, Any]],
) -> Dict[str, int]:
    """Counts of evidence statuses across facts (for extraction stats)."""
    counts: Dict[str, int] = {
        STATUS_VERIFIED: 0,
        STATUS_VERIFIED_FUZZY: 0,
        STATUS_MISSING: 0,
        STATUS_UNCHECKED: 0,
    }
    for item in items or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("evidence_status") or STATUS_UNCHECKED)
        if status == STATUS_NOT_FOUND:
            continue
        counts[status] = counts.get(status, 0) + 1
    return counts
