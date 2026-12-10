"""
Knowledge card creation.

Turns generated markdown into the objects the rest of the application already
models: a ``KnowledgeCard`` row, one ``WikiBlock`` per section, and one vector
row per section in ``knowledge_card_embeddings`` so a card is retrievable by the
same semantic search that serves documents.

Two decisions worth stating:

* **Sections come from the markdown, not the template.** ``card_templates``
  defines the canonical sections for each card type, and its ``word_limit`` is
  reused when a heading matches. But the generator does not always emit exactly
  those headings, and refusing to persist a card whose headings differ would
  discard the content. So every ``##`` heading becomes a block, and a heading that
  matches a template section inherits that section's word limit.

* **Embedding failure is not card failure.** The card and its blocks are written
  first; embeddings are added afterwards. If the embedding server is down, the
  card still exists and is visible/editable, and the response says which sections
  could not be embedded. Losing the card because a vector call failed would be
  the worse trade.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from app.database import SessionLocal
from app.models.sql.knowledge_card import (
    BlockType,
    CardStatus,
    CardType,
    KnowledgeCard,
    VerificationState,
    WikiBlock,
)
from app.services.embeddings import embed_text
from app.services.vector_store import vector_store_service
from app.services.wiki.card_templates import (
    KC1DonorCard,
    KC2FieldContextCard,
    KC3OutcomeEvidenceCard,
    KC4PartnerCapacityCard,
    KC5TrackRecordCard,
    KC6CrisisCard,
)

log = logging.getLogger(__name__)

TEMPLATES = {
    "KC-1": KC1DonorCard,
    "KC-2": KC2FieldContextCard,
    "KC-3": KC3OutcomeEvidenceCard,
    "KC-4": KC4PartnerCapacityCard,
    "KC-5": KC5TrackRecordCard,
    "KC-6": KC6CrisisCard,
}

# ``domain`` is NOT NULL and is meant to say which knowledge area the card covers.
# The card type already determines that, so it is derived rather than asked for.
DOMAIN_BY_CARD_TYPE = {
    "KC-1": "institutional",
    "KC-2": "geographic",
    "KC-3": "outcomes",
    "KC-4": "institutional",
    "KC-5": "operations",
    "KC-6": "crisis",
}

DEFAULT_CREATED_BY = "agentic"

_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$", re.M)
_TITLE_PREFIX = re.compile(r"^\s*(KC-\d)\s*[:\-—]\s*", re.I)


# ----------------------------------------------------------------------
# Markdown parsing
# ----------------------------------------------------------------------
def split_markdown_sections(markdown: str) -> Tuple[str, List[Tuple[str, str]]]:
    """Return ``(title, [(section_name, content), ...])`` for generated markdown.

    Splits on level-2 and deeper headings. Text before the first subdivision is a
    section named "Overview" when it carries prose. A document with no headings is
    a single "Overview" section rather than an error — some models return a
    paragraph, and that paragraph is still the card body.
    """
    text = (markdown or "").strip()
    if not text:
        return "", []

    headings = list(_HEADING.finditer(text))

    title = ""
    body_start = 0
    for match in headings:
        if len(match.group(1)) == 1:
            title = _TITLE_PREFIX.sub("", match.group(2)).strip()
            body_start = match.end()
            break

    if not title and headings:
        title = _TITLE_PREFIX.sub("", headings[0].group(2)).strip()

    body = text[body_start:].strip()
    subdivisions = [
        m for m in _HEADING.finditer(body) if len(m.group(1)) >= 2
    ]

    if not subdivisions:
        return (title or "Generated content"), [("Overview", body or text)]

    sections: List[Tuple[str, str]] = []

    preamble = body[: subdivisions[0].start()].strip()
    if preamble:
        sections.append(("Overview", preamble))

    for index, match in enumerate(subdivisions):
        start = match.end()
        end = subdivisions[index + 1].start() if index + 1 < len(subdivisions) else len(body)
        content = body[start:end].strip()
        name = _TITLE_PREFIX.sub("", match.group(2)).strip()[:100] or f"Section {index + 1}"
        if content:
            sections.append((name, content))

    if not sections:
        sections = [("Overview", body)]
    return (title or "Generated content"), sections


def _template_word_limits(card_type: str) -> Dict[str, int]:
    template_cls = TEMPLATES.get(card_type)
    if not template_cls:
        return {}
    try:
        template = template_cls()
    except Exception:  # a template that cannot be instantiated must not block
        return {}
    return {
        str(section.get("name", "")).strip().lower(): int(section.get("word_limit") or 0)
        for section in getattr(template, "sections", []) or []
        if section.get("name")
    }


def _normalise_card_type(card_type: str) -> str:
    value = str(card_type or "").strip().upper().replace("_", "-")
    if value in TEMPLATES:
        return value
    # Accept "KC1" as well as "KC-1"; both spellings exist across the codebase.
    compact = value.replace("-", "")
    for known in TEMPLATES:
        if known.replace("-", "") == compact:
            return known
    return "KC-1"


def _new_id(prefix: str, length: int = 20) -> str:
    # Column is String(50); prefix + 20 hex chars stays well inside it.
    return f"{prefix}-{uuid.uuid4().hex[:length]}"


# ----------------------------------------------------------------------
# Card creation
# ----------------------------------------------------------------------
def create_card(
    card_type: str,
    content: str,
    *,
    title: Optional[str] = None,
    source_entity: Optional[str] = None,
    source_entities: Optional[List[str]] = None,
    source_documents: Optional[List[str]] = None,
    status: str = "DRAFT",
    confidence: Optional[float] = None,
    created_by: str = DEFAULT_CREATED_BY,
    card_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist a card and its section blocks. Does not create embeddings.

    Split from embedding so the card survives a vector-store outage and so the
    async caller can hand the embedding work to a thread.
    """
    card_type = _normalise_card_type(card_type)
    parsed_title, sections = split_markdown_sections(content)

    if not sections:
        raise ValueError("Cannot create a knowledge card from empty content")

    card_status = status if isinstance(status, CardStatus) else None
    if card_status is None:
        try:
            card_status = CardStatus(str(status or "DRAFT").strip().lower())
        except ValueError:
            card_status = CardStatus.DRAFT

    entity_ids = list(source_entities or [])
    if source_entity and source_entity not in entity_ids:
        entity_ids.append(source_entity)

    limits = _template_word_limits(card_type)
    new_card_id = card_id or _new_id("card")

    with SessionLocal() as db:
        card = KnowledgeCard(
            id=new_card_id,
            card_type=CardType(card_type),
            title=(title or parsed_title or "Generated content")[:255],
            description=(content or "").strip()[:2000] or None,
            domain=DOMAIN_BY_CARD_TYPE.get(card_type, "general"),
            status=card_status,
            created_by=created_by,
            source_websites=[],
            source_documents=list(source_documents or []),
            source_entities=entity_ids,
            tags=[card_type.lower(), "generated"],
            confidence_score=confidence,
        )
        db.add(card)

        blocks: List[Dict[str, Any]] = []
        for section_name, section_content in sections:
            word_count = len(section_content.split())
            block = WikiBlock(
                id=_new_id("blk"),
                card_id=new_card_id,
                section_name=section_name[:100],
                content=section_content,
                # Inherit the template's ceiling when the heading matches it, but
                # never advertise a limit below what was actually written.
                word_limit=max(limits.get(section_name.lower(), 0), word_count, 1),
                block_type=BlockType.TEXT,
                generated_from=f"agentic:{card_type}",
                verification_state=VerificationState.PENDING,
                extraction_tool="langgraph",
                extraction_date=datetime.now(timezone.utc).replace(tzinfo=None),
                maintenance_tags=[],
                is_live=False,
                created_by=created_by,
            )
            db.add(block)
            blocks.append(
                {
                    "id": block.id,
                    "section_name": block.section_name,
                    "content": section_content,
                    "word_count": word_count,
                }
            )

        db.commit()

    return {
        "id": new_card_id,
        "card_id": new_card_id,
        "card_type": card_type,
        "title": (title or parsed_title or "Generated content")[:255],
        "status": card_status.value,
        "domain": DOMAIN_BY_CARD_TYPE.get(card_type, "general"),
        "blocks": blocks,
        "source_entities": entity_ids,
        "created_by": created_by,
    }


def embed_card_blocks(card: Dict[str, Any]) -> Dict[str, Any]:
    """Create one embedding per block. Mutates and returns ``card``.

    The vector row is keyed by (card_id, section_name) in the table's own shape, so
    a later re-embed of one section does not need to touch the others.
    """
    embedded: List[str] = []
    failed: List[Dict[str, str]] = []

    for block in card.get("blocks", []):
        # The section name is part of the embedded text: two sections of the same
        # card can be near-identical prose ("no data available"), and without the
        # heading they collapse to the same vector.
        text = f"{block['section_name']}: {block['content']}"
        vector = embed_text(text)
        if not vector:
            failed.append({"section": block["section_name"], "reason": "embedding unavailable"})
            continue
        if len(vector) != vector_store_service.dimensions:
            failed.append(
                {
                    "section": block["section_name"],
                    "reason": f"dimension {len(vector)} != {vector_store_service.dimensions}",
                }
            )
            continue
        try:
            vector_store_service.store_knowledge_card_embedding(
                card_id=card["id"],
                section_name=block["section_name"],
                embedding=vector,
                card_type=card["card_type"],
                content_text=block["content"],
                metadata={"title": card["title"], "block_id": block["id"]},
            )
            embedded.append(block["section_name"])
        except Exception as exc:
            failed.append({"section": block["section_name"], "reason": str(exc)[:200]})

    card["embedded_sections"] = embedded
    card["embedding_failures"] = failed
    return card


async def aembed_card_blocks(card: Dict[str, Any]) -> Dict[str, Any]:
    """Async wrapper: blocking HTTP + SQL run off the event loop."""
    import asyncio

    return await asyncio.to_thread(embed_card_blocks, card)


def create_knowledge_card(
    card_type: str,
    content: str,
    *,
    embed: bool = True,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Create a card and, unless disabled, embed its sections (synchronous)."""
    card = create_card(card_type, content, **kwargs)
    if embed:
        embed_card_blocks(card)
    return card


async def acreate_knowledge_card(
    card_type: str,
    content: str,
    *,
    embed: bool = True,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Create a card and embed its sections without blocking the event loop."""
    card = create_card(card_type, content, **kwargs)
    if embed:
        await aembed_card_blocks(card)
    return card
