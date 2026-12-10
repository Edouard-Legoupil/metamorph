"""Choose which sections of a document to score, under a token budget.

Mapping a whole report is expensive and dilutes the signal: the executive summary
and the recommendations are where a report states what matters, while methodology
and annexes rarely change relevance. iomeval makes a person choose the sections;
this does it from the `section_type` labels Metamorph already assigns, with the
same 15,000-token budget as a ceiling.

The selection is reproducible from the chunk ids it records, so a mapping run can
say exactly what it read. A curator can still override it — F4.4's correction
path applies here too, because a corrected `section_type` changes what is
selected.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.sql.kb import KBChunk, KBRegistryDocument

log = logging.getLogger(__name__)

DEFAULT_BUDGET_TOKENS = 15_000

# Preference order. A summary states the findings; conclusions and
# recommendations state what the report wants done; context frames it. Methodology
# and annexes are last because they rarely change relevance.
PREFERENCE = (
    "executive_summary",
    "conclusions",
    "recommendations",
    "findings",
    "context",
    "lessons",
    "budget",
    "glossary",
    "references",
    "methodology",
    "annex",
    "cover",
    "other",
)
_RANK = {name: index for index, name in enumerate(PREFERENCE)}


@dataclass
class Selection:
    text: str
    chunk_ids: List[str] = field(default_factory=list)
    token_estimate: int = 0
    truncated: bool = False
    by_section: Dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "chunk_ids": self.chunk_ids,
            "token_estimate": self.token_estimate,
            "truncated": self.truncated,
            "by_section": self.by_section,
            "chars": len(self.text),
        }


def _tokens(text: str) -> int:
    from app.services.kb.chunking import count_tokens

    return count_tokens(text)


def select_sections(
    db: Session,
    instance_id: str,
    document_id: str,
    *,
    budget_tokens: int = DEFAULT_BUDGET_TOKENS,
    section_types: Optional[List[str]] = None,
) -> Selection:
    """Select chunks in preference order until the budget is reached.

    A document smaller than the budget selects everything, whatever its labels —
    truncating a short report would lose evidence for no saving. A document with
    no labelled sections falls back to document order rather than selecting
    nothing.
    """
    budget = max(200, int(budget_tokens))
    document = db.get(KBRegistryDocument, document_id)
    if document is None or document.instance_id != instance_id:
        raise KeyError("document not found")

    chunks = (
        db.query(KBChunk)
        .filter(KBChunk.instance_id == instance_id, KBChunk.document_id == document_id)
        .order_by(KBChunk.chunk_index)
        .all()
    )
    if not chunks:
        # No chunks: fall back to the document's own text so a mapping run can
        # still proceed on an un-indexed registry entry.
        text = (document.content_text or document.snippet or "").strip()
        return Selection(text=text, token_estimate=_tokens(text), truncated=False)

    allowed = set(section_types) if section_types else None

    def ordered(items: List[KBChunk]) -> List[KBChunk]:
        if allowed:
            items = [c for c in items if c.section_type in allowed]
        return sorted(
            items,
            key=lambda c: (_RANK.get(c.section_type, len(PREFERENCE)), c.chunk_index),
        )

    ranked = ordered(chunks)
    if not ranked:
        ranked = sorted(chunks, key=lambda c: c.chunk_index)

    total = sum(_tokens(c.content or "") for c in ranked)
    if total <= budget:
        chosen = ranked
        truncated = False
    else:
        chosen = []
        used = 0
        for chunk in ranked:
            cost = _tokens(chunk.content or "")
            if used + cost > budget and chosen:
                truncated = True
                continue
            chosen.append(chunk)
            used += cost
            if used >= budget:
                truncated = True
                break

    # Present the selection in document order, not preference order: the model
    # should read the report as it is written.
    chosen = sorted(chosen, key=lambda c: c.chunk_index)
    by_section: Dict[str, int] = {}
    for chunk in chosen:
        by_section[chunk.section_type] = by_section.get(chunk.section_type, 0) + 1

    text = "\n\n".join((c.content or "").strip() for c in chosen if (c.content or "").strip())
    return Selection(
        text=text,
        chunk_ids=[c.id for c in chosen],
        token_estimate=_tokens(text),
        truncated=truncated,
        by_section=by_section,
    )
