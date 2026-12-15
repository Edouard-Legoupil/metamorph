"""Narrative summarisation for knowledge-card sections.

The generator that preceded this module produced an edge list: one line per graph
relationship and property, rendered as ``via **Kakuma** ← **hostedBy**
PopulationGroup``. That is a faithful dump of the graph and a useless card: a
reader wants to know what is going on in Kenya, not which edges exist.

This module turns the same evidence into prose. Three constraints shape it:

* **Grounded only.** The model sees a numbered evidence list — graph facts and
  source passages — and nothing else. The prompt forbids outside knowledge and
  requires a citation marker per claim. A summary that invents a figure is worse
  than no summary, because a card is read as fact.
* **Degradable.** If the reasoning server is unreachable, the caller falls back to
  the deterministic evidence rendering. A card is then visibly labelled as
  evidence rather than narrative, instead of silently pretending to be prose.
* **Bounded.** One section at a time, a capped evidence budget, and a target
  length derived from the template's word limit. Generation is per-request so a
  slow model degrades one section, not the whole card.

Model access is a plain OpenAI-compatible ``/chat/completions`` call, matching
``agentic_content.py``: same endpoint, same env vars, thinking disabled (a
reasoning model that spends its whole budget thinking returns no content).
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.core import runtime_settings
from app.models.sql.kb import (
    KBChunk,
    KBEntity,
    KBInstance,
    KBRegistryDocument,
    KBRelationship,
)
from app.services.kb.prompts import MULTILINGUAL_RULE

# 6 passages of ~900 chars is roughly 1.4k tokens, which this model handles in a
# few seconds. More evidence made sections slower without making them better.
MAX_PASSAGES = 6
MAX_FACTS = 14
MIN_SECTION_FACTS = 3
# A section bound to explicit graph links gets its facts from those links; the
# cap keeps a huge node from filling the prompt.
MAX_LINKED_EVIDENCE = 40
# The pool build's ceiling. A card has at most a dozen sections; more passages
# than this cannot be used, and loading them was minutes per card.
POOL_MAX_PASSAGES = 60
# How many distinct documents a card draws passages from. Ten sections need
# breadth; sixty passages from three documents give the model one report
# repeated ten times.
POOL_MAX_DOCUMENTS = 40
POOL_PASSAGES_PER_DOCUMENT = 2
# Chunks read per document before choosing its passages.
CHUNKS_PER_DOCUMENT_SCAN = 8
MAX_PASSAGE_CHARS = 1200
DEFAULT_TIMEOUT = float(os.getenv("KB_NARRATIVE_TIMEOUT", "120"))
TARGET_WORDS = 220
MIN_WORDS = 110
MAX_WORDS = 320
HARD_LIMIT_FACTOR = 1.15
# A section must retain at least this much grounded prose. Below it, the model
# has produced little beyond citations and the facts rendering is more honest.
MIN_GROUNDED_WORDS = int(os.getenv("KB_NARRATIVE_MIN_WORDS", "30"))
ATTEMPTS = int(os.getenv("KB_NARRATIVE_ATTEMPTS", "2"))


def _refresh_settings() -> None:
    global DEFAULT_TIMEOUT, MIN_GROUNDED_WORDS, ATTEMPTS
    DEFAULT_TIMEOUT = runtime_settings.get_float("KB_NARRATIVE_TIMEOUT", 120.0)
    MIN_GROUNDED_WORDS = runtime_settings.get_int("KB_NARRATIVE_MIN_WORDS", 30)
    ATTEMPTS = runtime_settings.get_int("KB_NARRATIVE_ATTEMPTS", 2)


runtime_settings.register(_refresh_settings)


def _base_url() -> str:
    return (
        os.getenv("LLM_BASE_URL")
        or os.getenv("OPENAI_API_BASE")
        or "http://127.0.0.1:8001/v1"
    )


def _model() -> str:
    return os.getenv("LLM_MODEL") or os.getenv("OPENAI_MODEL_NAME") or "qwen3-30b"


def available() -> bool:
    """Whether narrative generation is configured at all."""
    return bool(_base_url())


def _strip_think(text: str) -> str:
    """Drop a leading reasoning block if the server ignored the think switch."""
    if not text:
        return ""
    for marker in ("<｜end▁of▁thinking｜>", "<｜end▁of▁thinking｜>"):
        if marker in text:
            return text.split(marker, 1)[1].strip()
    return text.strip()


def _tokens(value: str) -> set:
    return {word for word in re.findall(r"[a-z]{3,}", (value or "").lower())}


# ----------------------------------------------------------------------
# Evidence
# ----------------------------------------------------------------------
@dataclass
class Evidence:
    """One numbered item the model may rely on."""

    kind: str  # fact | passage
    text: str
    document_id: Optional[str] = None
    title: Optional[str] = None
    url: Optional[str] = None

    def as_dict(self, index: int) -> Dict[str, Any]:
        return {
            "n": index,
            "kind": self.kind,
            "text": self.text,
            "document_id": self.document_id,
            "title": self.title,
            "url": self.url,
        }


@dataclass
class EvidenceSet:
    items: List[Evidence] = field(default_factory=list)

    def add(self, item: Evidence) -> None:
        if not item.text or not item.text.strip():
            return
        # The same sentence can arrive from several documents; keep the first.
        normalised = re.sub(r"\s+", " ", item.text.lower()).strip()
        if any(re.sub(r"\s+", " ", existing.text.lower()).strip() == normalised for existing in self.items):
            return
        self.items.append(item)

    def document_ids(self) -> List[str]:
        seen: List[str] = []
        for item in self.items:
            if item.document_id and item.document_id not in seen:
                seen.append(item.document_id)
        return seen

    def numbered(self) -> str:
        return "\n".join(
            f"[{index}] {item.text.strip()}" for index, item in enumerate(self.items, start=1)
        )


def _entity_documents(db: Session, instance_id: str, entity: KBEntity) -> List[str]:
    ids = list((entity.provenance or {}).get("documents") or [])
    return [doc_id for doc_id in ids if doc_id]


def _mentions(db: Session, instance_id: str, entity: KBEntity) -> List[str]:
    rows = (
        db.query(KBRegistryDocument.id)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.status.in_(["validated", "ingested"]),
            KBRegistryDocument.content_text.ilike(f"%{entity.name}%"),
        )
        .all()
    )
    return [row[0] for row in rows]


def _graph_facts(
    db: Session,
    instance_id: str,
    entity: KBEntity,
    section_tokens: set,
    limit: int,
    *,
    complete: bool = False,
    properties: Optional[set] = None,
    include_relationships: bool = True,
) -> List[Evidence]:
    """Facts the graph holds about this entity, phrased as sentences.

    Rendered as short statements rather than edge notation: the model reads
    ``Kenya is the location of Kakuma (Settlement), according to <doc>`` and can
    write a sentence from it, where ``← locatedIn`` tells it nothing.

    ``properties`` restricts the property facts to those names (used when a
    section links to one specific property); ``include_relationships=False``
    omits the node's edges (same case — a property link reads that property
    only).
    """
    out: List[Evidence] = []

    for prop_name, history in (entity.properties or {}).items():
        if properties is not None and prop_name not in properties:
            continue
        for fact in history if isinstance(history, list) else []:
            if not isinstance(fact, dict):
                continue
            if fact.get("arbitration") == "rejected" or fact.get("arbitrated") is False:
                # A contradiction the curator arbitrated against this value:
                # keep it in the history, never present it as current evidence.
                continue
            date = fact.get("date")
            title = fact.get("source_title")
            sentence = f"{entity.name} — {prop_name}: {fact.get('value')}"
            if date:
                sentence += f" (as of {date})"
            if title:
                sentence += f", from “{title}”"
            if fact.get("stale"):
                sentence += ". This figure has been superseded by a newer dated source."
            out.append(
                Evidence(
                    kind="fact",
                    text=sentence,
                    document_id=fact.get("source_document_id"),
                    title=title,
                    url=fact.get("source_url"),
                )
            )

    relationships = (
        db.query(KBRelationship)
        .filter(
            KBRelationship.instance_id == instance_id,
            or_(
                KBRelationship.subject_id == entity.id,
                KBRelationship.object_id == entity.id,
            ),
            KBRelationship.status != "rejected",
        )
        .limit(80)
        .all()
        if include_relationships
        else []
    )
    for rel in relationships:
        outgoing = rel.subject_id == entity.id
        other_id = rel.object_id if outgoing else rel.subject_id
        other = db.get(KBEntity, other_id)
        if other is None:
            continue
        if outgoing:
            sentence = f"{entity.name} {rel.predicate.replace('_', ' ')} {other.name} ({other.entity_type})"
        else:
            sentence = f"{other.name} ({other.entity_type}) {rel.predicate.replace('_', ' ')} {entity.name}"
        docs = (rel.provenance or {}).get("documents") or []
        doc_id = docs[0] if docs else None
        title = None
        if doc_id:
            doc = db.get(KBRegistryDocument, doc_id)
            if doc:
                title = doc.title
        if title:
            sentence += f", according to “{title}”"
        out.append(
            Evidence(
                kind="fact",
                text=sentence,
                document_id=doc_id,
                title=title,
                url=None,
            )
        )

    # Discriminate by section. Sending every fact about the entity to every
    # section made all ten sections open with the same sentence about Kakuma and
    # Dadaab: the model was given one corpus and asked ten questions. Facts that
    # touch the section's vocabulary come first, and unmatched facts fill in only
    # when the section has almost nothing of its own — a thin section is better
    # served by a related fact than by nothing.
    # ``complete`` is the pool build: every fact, untruncated, because assignment
    # needs the whole set to partition it. Truncating here silently shrank the
    # pool to three items and starved most sections.
    if complete:
        return out

    def score(item: Evidence) -> int:
        return len(section_tokens & _tokens(item.text))

    ranked = sorted(out, key=score, reverse=True)
    matched = [item for item in ranked if score(item) > 0]
    unmatched = [item for item in ranked if score(item) == 0]
    kept = matched[:limit]
    if len(kept) < MIN_SECTION_FACTS:
        kept += unmatched[: MIN_SECTION_FACTS - len(kept)]
    return kept


def _passages(
    db: Session,
    instance_id: str,
    entity: KBEntity,
    section: Dict[str, Any],
    section_tokens: set,
    document_ids: Iterable[str],
    limit: int,
    *,
    complete: bool = False,
) -> List[Evidence]:
    """Source passages, ranked by how much they speak to this section."""
    doc_ids = list(dict.fromkeys(list(document_ids)))
    if not doc_ids:
        return []

    quoted_terms = set()
    for source in section.get("graph_sources") or []:
        quoted_terms |= _tokens(str(source))
    quoted_terms |= section_tokens

    # Choose per document, not by one global scan. A short name ("US") matches
    # almost every chunk, so a single scan with a row limit returns whatever
    # happens to be first in the table — ten chunks from two documents, and the
    # card came out as ten coverage gaps. Taking a couple of chunks from each of
    # the entity's top documents gives every section breadth instead.
    entity_name = (entity.name or "").lower()
    out: List[Evidence] = []
    seen: set = set()
    for doc_id in doc_ids:
        if limit and len(out) >= limit:
            break
        query = db.query(KBChunk, KBRegistryDocument.title, KBRegistryDocument.canonical_url).join(
            KBRegistryDocument, KBRegistryDocument.id == KBChunk.document_id
        ).filter(KBChunk.instance_id == instance_id, KBChunk.document_id == doc_id)
        if entity_name:
            query = query.filter(KBChunk.content.ilike(f"%{entity_name}%"))
        rows = query.limit(CHUNKS_PER_DOCUMENT_SCAN).all()
        if not rows:
            continue
        for chunk, title, url in sorted(
            rows, key=lambda row: _tokens(row[0].content or "") & quoted_terms, reverse=True
        )[:POOL_PASSAGES_PER_DOCUMENT]:
            key = (chunk.document_id, chunk.chunk_index)
            if key in seen:
                continue
            seen.add(key)
            text = re.sub(r"\s+", " ", chunk.content or "").strip()
            if len(text) > MAX_PASSAGE_CHARS:
                text = text[:MAX_PASSAGE_CHARS].rsplit(" ", 1)[0] + "…"
            out.append(
                Evidence(
                    kind="passage",
                    text=f"Excerpt from “{title}”: {text}" if title else text,
                    document_id=chunk.document_id,
                    title=title,
                    url=url,
                )
            )
            if limit and len(out) >= limit:
                break
    return out


def build_pool(
    db: Session,
    instance: KBInstance,
    entity: KBEntity,
    *,
    depth: int = 2,
    max_nodes: int = 25,
) -> List[Evidence]:
    """Every fact and passage a card may draw on, unassigned.

    The pool covers the entity **and its neighbourhood**. A country card is not
    only about the country: its settlements, operation, activities and legal
    frameworks are where most of the answers live. Restricting the pool to the
    entity's own properties and edges produced seven items for ten sections, so
    either every section repeated them or half the card was empty. Expanding one
    or two hops is what makes a partition possible at all.

    Built once per card rather than once per section: assignment needs the whole
    pool to decide which section owns each item.
    """
    from collections import deque

    pool = EvidenceSet()
    visited = {entity.id}
    queue = deque([(entity, 0)])

    while queue and len(visited) <= max_nodes:
        node, node_depth = queue.popleft()
        for fact in _graph_facts(db, instance.id, node, set(), 0, complete=True):
            pool.add(fact)
        if node_depth >= depth:
            continue
        neighbours = (
            db.query(KBRelationship)
            .filter(
                KBRelationship.instance_id == instance.id,
                or_(
                    KBRelationship.subject_id == node.id,
                    KBRelationship.object_id == node.id,
                ),
                KBRelationship.status != "rejected",
            )
            .limit(40)
            .all()
        )
        for rel in neighbours:
            other_id = rel.object_id if rel.subject_id == node.id else rel.subject_id
            other = db.get(KBEntity, other_id)
            if other is None or other.id in visited:
                continue
            visited.add(other.id)
            queue.append((other, node_depth + 1))

    # Rank the entity's documents by how often they name it. A country is
    # mentioned in 200 documents; reading the first 400 chunks of an arbitrary
    # one of them gave every section the same report. The mention count is a
    # real relevance signal and it is already recorded (kb_entity_mentions).
    docs = _ranked_documents(db, instance.id, entity)
    for passage in _passages(
        db, instance.id, entity, {}, set(), docs, POOL_MAX_PASSAGES, complete=True
    ):
        pool.add(passage)
    return pool.items


def _ranked_documents(
    db: Session, instance_id: str, entity: KBEntity, *, limit: int = POOL_MAX_DOCUMENTS
) -> List[str]:
    """The entity's documents, most-mentioning first.

    Prefers verified mentions, then falls back to provenance, then to a textual
    match — the same order of trust used everywhere else.
    """
    from app.models.sql.kb import KBEntityMention

    rows = (
        db.query(KBEntityMention.document_id, func.sum(KBEntityMention.occurrence))
        .filter(
            KBEntityMention.instance_id == instance_id,
            KBEntityMention.entity_id == entity.id,
        )
        .group_by(KBEntityMention.document_id)
        .order_by(func.sum(KBEntityMention.occurrence).desc())
        .limit(limit)
        .all()
    )
    ordered = [row[0] for row in rows]
    for doc_id in _entity_documents(db, instance_id, entity) + _mentions(
        db, instance_id, entity
    ):
        if doc_id not in ordered:
            ordered.append(doc_id)
        if len(ordered) >= limit:
            break
    return ordered[:limit]


def _section_tokens(section: Dict[str, Any]) -> set:
    return _tokens(
        f"{section.get('name') or ''} {' '.join(str(s) for s in section.get('graph_sources') or [])}"
    )


def assign(
    pool: List[Evidence], sections: List[Dict[str, Any]]
) -> Dict[str, EvidenceSet]:
    """Partition the pool across sections, keeping the shares balanced.

    Three steps, each fixing a failure seen in practice:

    1. **Assign** each item to the section with the highest token overlap. Plain
       ranking could not stop repetition: the population figure is the strongest
       match for every section, so every section quoted it.
    2. **Cap and release.** With many items matching generic vocabulary
       ("operation", "programme"), one section collected 20 of 33 and six got
       nothing. Items above a per-section ceiling are released back.
    3. **Distribute** the released and unmatched remainder to the sections that
       still have too little, round-robin, consuming each item once.

    The result is a partition: no item is given to two sections, which is what
    stops three sections opening with the same sentence.
    """
    buckets: Dict[str, EvidenceSet] = {}
    scores: Dict[str, Dict[str, int]] = {}
    order: List[str] = []
    tokens_by_section: Dict[str, set] = {}

    for section in sections:
        key = section.get("key") or section.get("name") or "section"
        buckets[key] = EvidenceSet()
        scores[key] = {}
        order.append(key)
        tokens_by_section[key] = _section_tokens(section)

    if not order:
        return buckets

    unassigned: List[Evidence] = []
    ownership: Dict[int, str] = {}

    for position, item in enumerate(pool):
        item_tokens = _tokens(item.text)
        best_key: Optional[str] = None
        best_score = 0
        for key in order:
            score = len(tokens_by_section[key] & item_tokens)
            if score > best_score:
                best_score = score
                best_key = key
        if best_key is None:
            unassigned.append(item)
            continue
        buckets[best_key].add(item)
        scores[best_key][item.text] = best_score
        ownership[position] = best_key

    # Step 2: a ceiling proportional to the pool keeps one broad section from
    # absorbing the card's whole evidence base.
    ceiling = max(MIN_SECTION_FACTS + 1, (len(pool) // max(len(order), 1)) + 2)
    for key in order:
        bucket = buckets[key]
        if len(bucket.items) <= ceiling:
            continue
        # Release the weakest matches first.
        ranked = sorted(bucket.items, key=lambda item: scores[key].get(item.text, 0))
        keep = set(id(item) for item in ranked[-ceiling:])
        released = [item for item in ranked if id(item) not in keep]
        buckets[key] = EvidenceSet()
        for item in ranked:
            if id(item) in keep:
                buckets[key].add(item)
        unassigned.extend(released)

    # Step 3: fill the starved sections from what is left, each item once.
    remaining = list(unassigned)
    for _ in range(MIN_SECTION_FACTS):
        for key in order:
            bucket = buckets[key]
            if len(bucket.items) >= MIN_SECTION_FACTS or not remaining:
                continue
            bucket.add(remaining.pop(0))
        if not remaining:
            break

    # Step 4: a section still below the floor may borrow from the whole pool,
    # including items another section owns. Partitioning alone starved three
    # sections on the demo card into the facts-only fallback: their share of a
    # 33-item pool was two sentences, which cannot carry a paragraph and fails
    # the grounding check. Bounded borrowing — only up to the floor, only for
    # sections that are short — restores a writable base while leaving the
    # ownership that keeps sections distinct intact.
    for key in order:
        bucket = buckets[key]
        if len(bucket.items) >= MIN_SECTION_FACTS:
            continue
        have = {item.text for item in bucket.items}
        candidates = [
            item for item in pool if item.text not in have
        ]
        candidates.sort(key=lambda item: len(tokens_by_section[key] & _tokens(item.text)), reverse=True)
        for item in candidates:
            if len(bucket.items) >= MIN_SECTION_FACTS:
                break
            bucket.add(item)

    return buckets


def gather_from_links(
    db: Session, instance: KBInstance, links: Iterable[Dict[str, Any]]
) -> EvidenceSet:
    """Evidence for a section whose links are explicitly set by a curator.

    A property link reads that property on that node; a node link reads the
    node's properties and its direct graph edges. Nothing is added from outside
    the links: the bindings are the selection, so the section's prose is
    answerable to what the curator pointed at.
    """
    evidence = EvidenceSet()
    for link in links or []:
        if not isinstance(link, dict):
            continue
        entity = db.get(KBEntity, link.get("entity_id"))
        if entity is None or entity.instance_id != instance.id:
            continue
        prop = link.get("property") or None
        props = {prop} if prop else None
        for fact in _graph_facts(
            db,
            instance.id,
            entity,
            set(),
            0,
            complete=True,
            properties=props,
            include_relationships=not prop,
        ):
            evidence.add(fact)
            if len(evidence.items) >= MAX_LINKED_EVIDENCE:
                return evidence
    return evidence


def gather(
    db: Session,
    instance: KBInstance,
    entity: KBEntity,
    section: Dict[str, Any],
) -> EvidenceSet:
    """Build the numbered evidence list for one section."""
    links = [
        link
        for link in (section.get("links") or [])
        if isinstance(link, dict) and link.get("entity_id")
    ]
    if links:
        return gather_from_links(db, instance, links)

    name = section.get("name") or "Section"
    section_tokens = _tokens(f"{name} {' '.join(str(s) for s in section.get('graph_sources') or [])}")

    evidence = EvidenceSet()
    for fact in _graph_facts(db, instance.id, entity, section_tokens, MAX_FACTS):
        evidence.add(fact)

    docs = _entity_documents(db, instance.id, entity) + _mentions(db, instance.id, entity)
    for passage in _passages(db, instance.id, entity, section, section_tokens, docs, MAX_PASSAGES):
        evidence.add(passage)

    return evidence


# ----------------------------------------------------------------------
# Generation
# ----------------------------------------------------------------------
SYSTEM_PROMPT = """You are a senior knowledge curator writing one section of a knowledge card.

Absolute rules:
- Use ONLY the numbered evidence provided. Do not add facts, figures, dates, names or context from your own knowledge.
- Every sentence that states a fact must end with the evidence marker(s) it came from, like [1] or [2][3].
- Never invent a number. If evidence gives a range or a rounded figure, reproduce it exactly.
- If the evidence cannot support part of the section's brief, say so in AT MOST ONE sentence at the end ("The evidence does not cover X, Y or Z"). Never write a series of "no evidence" sentences, and never list the brief back to the reader.
- Do not restate what another section would cover. Write only what belongs to this section's subject.
- Open with this section's own subject, not with the entity's population figures. If a figure is not about this section's topic, leave it to the section that owns it.
- Write flowing prose paragraphs. No bullet points, no headings, no markdown tables, no "Evidence:" preamble.
- Do not describe the knowledge base, the graph, the ontology, or the extraction process. Write about the subject.
- Never address a proposal, a donor, or the reader. This is a reference card, not a pitch: no "this proposal", no recommendations, no calls to action.
- Neutral, precise, non-promotional register. British spelling.
- Length is a hard ceiling. A shorter section that says what the evidence shows is correct; padding to reach the target is not.""" + "\n\n" + MULTILINGUAL_RULE


def _user_prompt(
    entity: KBEntity,
    section: Dict[str, Any],
    evidence: EvidenceSet,
    target_words: int,
) -> str:
    name = section.get("name") or "Section"
    instructions = (section.get("instructions") or "").strip()
    curation = (section.get("curation_note") or "").strip()

    parts = [
        f"SUBJECT: {entity.name} ({entity.entity_type})",
        f"SECTION: {name}",
        f"LENGTH: about {target_words} words. Do not exceed {MAX_WORDS}.",
        "",
    ]
    if instructions:
        parts += ["WHAT THIS SECTION MUST COVER:", instructions, ""]
    if curation:
        parts += ["CURATOR'S NOTE:", curation, ""]
    parts += ["EVIDENCE (the only permitted source of facts):", evidence.numbered(), ""]
    parts += [
        "Write the section now. Prose only, citations as [n] after each factual sentence.",
    ]
    return "\n".join(parts)


def _trim_to_limit(text: str, target_words: int) -> str:
    """Cut at a sentence boundary rather than mid-sentence.

    The model overshoots the ceiling regularly (measured: 280–350 words against a
    220-word target). Truncating mid-sentence would leave a card that reads as
    broken, so the last complete sentence under the hard cap wins.
    """
    words = text.split()
    hard_cap = int(target_words * HARD_LIMIT_FACTOR)
    if len(words) <= hard_cap:
        return text
    sentences = re.split(r"(?<=[.!?])\s+", text)
    kept: List[str] = []
    total = 0
    for sentence in sentences:
        count = len(sentence.split())
        if total + count > hard_cap:
            break
        kept.append(sentence)
        total += count
    return " ".join(kept).strip() or " ".join(words[:hard_cap])


def _clean_prose(text: str) -> str:
    """Strip structure the model adds despite the instructions."""
    body = _strip_think(text or "").strip()
    if not body:
        return ""
    # Drop a leading "Section 2:" style heading and any markdown headings.
    body = re.sub(r"^\s*#{1,6}\s*.*\n+", "", body)
    body = re.sub(r"^\s*(Section\s*\d+[.:)]?\s*[^\n]*)\n+", "", body, flags=re.I)
    # Remove bullet markers so the section stays prose.
    body = re.sub(r"^\s*[-*•]\s+", "", body, flags=re.M)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return body


def _citation_documents(body: str, evidence: EvidenceSet) -> List[str]:
    cited: List[int] = []
    for match in re.finditer(r"\[(\d+)\]", body):
        index = int(match.group(1))
        if 1 <= index <= len(evidence.items) and index not in cited:
            cited.append(index)
    documents: List[str] = []
    for index in cited:
        document_id = evidence.items[index - 1].document_id
        if document_id and document_id not in documents:
            documents.append(document_id)
    return documents


CITATION = re.compile(r"\[(\d+)\]")
GAP_SENTENCE = re.compile(
    r"\b(no evidence|not (?:covered|available|detailed|documented|provided|reported)|"
    r"(?:evidence|data|sources?)\s+(?:does not|do not|lacks?|provides? no)|"
    r"there is no mention|remains? unknown|not explicitly (?:detailed|stated))\b",
    re.I,
)
# A card is a knowledge artefact, not a proposal draft. These phrasings mean the
# model has slipped into addressing the reader rather than the subject.
META_PHRASE = re.compile(
    r"\b(this (?:proposal|card|section|analysis|document)|the (?:provided |available )?evidence (?:base|provided)|"
    r"as an ai|in conclusion,? the evidence)\b",
    re.I,
)
NUMERIC = re.compile(r"\d[\d,]*(?:\.\d+)?%?")


def _numbers(text: str) -> set:
    """Numeric tokens, ignoring citation markers like [4]."""
    return {token.replace(",", "") for token in NUMERIC.findall(CITATION.sub(" ", text or ""))}


def enforce_grounding(prose: str, evidence: EvidenceSet) -> Tuple[str, List[Dict[str, str]]]:
    """Keep only sentences that cite evidence; report what was removed.

    Measured on generated sections: every number reproduced from the evidence was
    correct, but roughly one sentence in five carried an interpretive claim with
    no citation ("the national government retains significant leverage"), and a
    few addressed the reader ("this proposal aligns with…"). In a card those read
    as fact, so they are removed rather than softened.

    The rule is mechanical and deliberately strict: a surviving sentence must cite
    at least one evidence item, must not introduce a number that its cited items
    do not contain, and must not speak about the card or proposal. At most one
    gap sentence is kept, because the model otherwise lists the brief back.
    """
    dropped: List[Dict[str, str]] = []
    kept: List[str] = []
    gap_kept = False

    for raw in re.split(r"(?<=[.!?])\s+", prose or ""):
        sentence = raw.strip()
        if not sentence:
            continue
        if META_PHRASE.search(sentence):
            dropped.append({"reason": "meta", "text": sentence[:200]})
            continue
        if GAP_SENTENCE.search(sentence) and not CITATION.search(sentence):
            if gap_kept:
                dropped.append({"reason": "repeated_gap", "text": sentence[:200]})
                continue
            gap_kept = True
            kept.append(sentence)
            continue

        cited = [int(m) for m in CITATION.findall(sentence)]
        if not cited:
            dropped.append({"reason": "uncited", "text": sentence[:200]})
            continue

        supported = set()
        for index in cited:
            if 1 <= index <= len(evidence.items):
                supported |= _numbers(evidence.items[index - 1].text)
        # A citation that points outside the list is as bad as no citation.
        if any(index < 1 or index > len(evidence.items) for index in cited):
            dropped.append({"reason": "bad_citation", "text": sentence[:200]})
            continue
        if _numbers(sentence) - supported:
            dropped.append(
                {
                    "reason": "unsupported_number",
                    "text": sentence[:200],
                    "numbers": ", ".join(sorted(_numbers(sentence) - supported)),
                }
            )
            continue
        kept.append(sentence)

    return " ".join(kept).strip(), dropped


def citation_map(body: str, evidence: "EvidenceSet") -> Dict[str, Any]:
    """Classify every citation marker in a section.

    ``resolved`` markers point at an evidence item; ``dangling`` markers point
    past the end of it (or at 0), which means the model invented a reference. The
    distinction is surfaced rather than dropped: a reader must be able to see
    that a claim cites nothing, and an agent must be able to say so.
    """
    total = len(evidence.items)
    markers = sorted({int(m) for m in re.findall(r"\[(\d+)\]", body or "")})
    resolved = [m for m in markers if 1 <= m <= total]
    dangling = [m for m in markers if m < 1 or m > total]
    documents: List[str] = []
    for marker in resolved:
        document_id = evidence.items[marker - 1].document_id
        if document_id and document_id not in documents:
            documents.append(document_id)
    # Exact marker -> excerpt pairs, so a later citation check can compare a
    # sentence against the passage it actually cites, not against the whole
    # document set. Text is capped; the check reads a passage, not a chapter.
    pairs = []
    for marker in resolved:
        item = evidence.items[marker - 1]
        pairs.append(
            {
                "marker": marker,
                "document_id": item.document_id,
                "title": item.title,
                "url": item.url,
                "excerpt": (item.text or "")[:1200],
            }
        )
    return {
        "markers": markers,
        "resolved": resolved,
        "dangling": dangling,
        "documents": documents,
        "evidence_items": total,
        "pairs": pairs,
    }


def summarise_section(
    db: Session,
    instance: KBInstance,
    entity: KBEntity,
    section: Dict[str, Any],
    *,
    target_words: Optional[int] = None,
    siblings: Optional[List[Dict[str, Any]]] = None,
    evidence: Optional[EvidenceSet] = None,
    actor: str = "system",
) -> Dict[str, Any]:
    """Write one section. Returns a section payload; never raises on LLM failure.

    ``mode`` is the contract with the UI: ``narrative`` means the content is
    generated prose with citations, ``evidence`` means generation was
    unavailable and the caller's deterministic rendering is on screen. Reporting
    which one it is prevents a fallback being mistaken for a summary.
    """
    if evidence is None:
        links = [
            link
            for link in (section.get("links") or [])
            if isinstance(link, dict) and link.get("entity_id")
        ]
        if links:
            # Explicit section links replace the card-wide partition: the
            # curator named the nodes and properties, so the evidence is theirs.
            evidence = gather_from_links(db, instance, links)
        elif siblings:
            # Assignment needs the whole pool, so a single-section regeneration
            # computes the card's partition and takes this section's share.
            key = section.get("key") or section.get("name")
            assigned = assign(build_pool(db, instance, entity), siblings)
            evidence = assigned.get(key or "", EvidenceSet())
        else:
            evidence = gather(db, instance, entity, section)
    word_limit = int(section.get("word_limit") or 0) or TARGET_WORDS
    target = target_words or max(MIN_WORDS, min(word_limit, TARGET_WORDS))

    base = {
        "name": section.get("name") or "Section",
        "word_limit": word_limit,
        "evidence": [item.as_dict(index) for index, item in enumerate(evidence.items, start=1)],
        "source_document_ids": evidence.document_ids(),
        "stale_facts": sorted(
            {
                f"{entity.name}.{prop}"
                for prop, history in (entity.properties or {}).items()
                if isinstance(history, list) and any(f.get("stale") for f in history)
            }
        ),
        "generated": True,
    }

    if not evidence.items:
        return {
            **base,
            "content": (
                f"No indexed evidence covers “{base['name']}” for {entity.name}. "
                "This is a coverage gap: add a reference document that addresses this section, "
                "or refine the ontology so the extractor can map the relevant facts."
            ),
            "mode": "gap",
            "citations": [],
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    prompt = _user_prompt(entity, section, evidence, target)
    from app.services.kb import llm as llm_seam

    # Two attempts: measured on this model, a thin section intermittently comes
    # back mostly uncited, and an immediate retry usually succeeds. Retrying is
    # cheaper than falling back to a facts list for a section a curator asked for.
    prose = ""
    dropped: List[Dict[str, str]] = []
    last_error = ""
    for attempt in range(max(1, ATTEMPTS)):
        completion = llm_seam.chat(
            [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            model=_model(),
            temperature=0.15 if attempt == 0 else 0.35,
            max_tokens=900,
            timeout=DEFAULT_TIMEOUT,
            operation="narrative",
            instance_id=getattr(instance, "id", None),
            actor=actor,
        )
        if completion is None:
            last_error = "LLM unavailable"
            continue

        candidate = _trim_to_limit(_clean_prose(completion.text), target)
        candidate, dropped = enforce_grounding(candidate, evidence)
        prose = candidate
        if len(prose.split()) >= MIN_GROUNDED_WORDS:
            break
        last_error = f"only {len(prose.split())} grounded words remained after verification"

    if len(prose.split()) < MIN_GROUNDED_WORDS:
        # Almost everything was ungrounded. Rather than show a near-empty section
        # or keep the unsupported sentences, fall back to the evidence rendering.
        return {
            **base,
            "content": None,
            "mode": "unavailable",
            "error": last_error[:200],
            "grounding": {"dropped": dropped[:10]},
            "generated_at": None,
        }

    return {
        **base,
        "content": prose,
        "mode": "narrative",
        "citations": _citation_documents(prose, evidence),
        "citation_map": citation_map(prose, evidence),
        "grounding": {"dropped": dropped[:10], "dropped_count": len(dropped)},
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
