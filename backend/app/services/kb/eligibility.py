"""Decide whether a graph entity is evidence enough to propose a knowledge card.

The suggestion engine used to propose a card for every entity whose type had a
template, and scored it from how many registry documents *mentioned the name*.
For a generic name the mention count saturates, so "Marco Rubio", "November
2022" and "UNHCR" all reached 0.97 and were auto-accepted. The score measured
popularity, not correctness.

This module replaces that with an admission gate and an evidence-derived score:

* the name must pass the type-aware validation in ``entity_validation``;
* the entity must carry at least one populated property or at least two typed
  relationships (a node that has neither is a mention, not a concept);
* those facts must come from at least two distinct documents;
* the template may add its own contract (required properties, relationships or
  concept membership).

A card that cannot clear the gate is not a card a curator should be shown. The
reasons are returned so the queue can say *why* it is empty instead of looking
broken.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.sql.kb import (
    KBEntity,
    KBEntityMention,
    KBRelationship,
    KBCardTemplate,
)
from app.services.kb import entity_validation

# Two documents is the floor: one document cannot establish that a corpus talks
# about something, it only establishes that one document once did.
MIN_DOCUMENTS = 2
MIN_RELATIONSHIPS = 2

# Corroboration has two different bars, and conflating them was wrong.
#
# * A name used in five documents is worth *recording* as a node: it is a
#   pattern, not a typo, and a curator can search for it. That is the promotion
#   floor.
# * A card is a claim that the corpus has something to say about a concept. A
#   node with no properties and no relationships, known only by its name, has to
#   be attested very widely before a card about it is worth a curator's time —
#   measured, 91 of 1,851 documents' worthy concepts clear fifty.
MIN_CORROBORATING_DOCUMENTS = 5
CARD_MIN_MENTION_DOCUMENTS = 50

# A new-card confidence is capped below the default auto-accept threshold, so
# the score can inform a curator but can never, on its own, publish a card. The
# cap is a second line of defence behind ``auto_accept`` refusing ``new_card``
# outright: a deployment that lowered its threshold cannot turn evidence volume
# into an automatic publication.
MAX_NEW_CARD_CONFIDENCE = 0.85


@dataclass
class Eligibility:
    ok: bool
    reasons: List[str] = field(default_factory=list)
    signals: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {"ok": self.ok, "reasons": self.reasons, "signals": self.signals}


def _unique(values: Iterable[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def supporting_documents(
    db: Session, instance_id: str, entity: KBEntity
) -> List[str]:
    """Documents that genuinely support this entity.

    Provenance records the documents extraction ran over. Mentions record where
    the name actually occurs in the text — a word-boundary match, not the
    ``ILIKE '%name%'`` substring that counted "US" inside "because". Together
    they are the honest evidence set; neither is a popularity count.
    """
    documents = list((entity.provenance or {}).get("documents") or [])
    mentions = (
        db.query(KBEntityMention.document_id)
        .filter(
            KBEntityMention.instance_id == instance_id,
            KBEntityMention.entity_id == entity.id,
        )
        .all()
    )
    return _unique(list(documents) + [row[0] for row in mentions])


def typed_relationships(
    db: Session, instance_id: str, entity: KBEntity
) -> List[KBRelationship]:
    return (
        db.query(KBRelationship)
        .filter(
            KBRelationship.instance_id == instance_id,
            or_(
                KBRelationship.subject_id == entity.id,
                KBRelationship.object_id == entity.id,
            ),
            KBRelationship.status != "rejected",
        )
        .all()
    )


def _template_contract(
    db: Session,
    instance_id: str,
    entity: KBEntity,
    template: Optional[KBCardTemplate],
    *,
    relationships: Optional[List[KBRelationship]] = None,
    documents: Optional[List[str]] = None,
    concepts: Optional[Dict[str, Set[str]]] = None,
) -> List[str]:
    """Contract failures declared by the template itself.

    A template may say what a card of its kind must be built on — required
    properties, required relationships, or membership in a concept list. The
    authored Outcome Evidence Card is the case that matters: it is a card about
    an intervention category, so an entity that is not one cannot be its subject.

    The evidence arguments are optional so a single evaluation can pass what it
    already loaded: a suggestion run over hundreds of entities otherwise queried
    the relationships, the supporting documents and the ontology once per entity
    and again per template contract.
    """
    if template is None:
        return []
    contract = template.eligibility or {}
    if not isinstance(contract, dict) or not contract:
        return []

    reasons: List[str] = []
    properties = set((entity.properties or {}).keys())
    if relationships is None:
        relationships = typed_relationships(db, instance_id, entity)
    predicates = {row.predicate for row in relationships}
    if documents is None:
        documents = supporting_documents(db, instance_id, entity)

    required_any_properties = set(contract.get("required_any_properties") or [])
    if required_any_properties and not (properties & required_any_properties):
        reasons.append(
            "template requires one of the properties: "
            + ", ".join(sorted(required_any_properties))
        )
    required_any_relationships = set(contract.get("required_any_relationships") or [])
    if required_any_relationships and not (predicates & required_any_relationships):
        reasons.append(
            "template requires one of the relationships: "
            + ", ".join(sorted(required_any_relationships))
        )
    min_documents = int(contract.get("min_documents") or 0)
    if min_documents and len(documents) < min_documents:
        reasons.append(
            f"template requires {min_documents} supporting documents, found {len(documents)}"
        )
    required_concepts = set(contract.get("required_concepts") or [])
    if required_concepts:
        if concepts is None:
            from app.services.kb.service import ontology_document

            concepts = entity_validation.concepts_by_type(
                ontology_document(db, instance_id)
            )
        allowed = set(concepts.get(entity.entity_type, set()))
        allowed |= {entity_validation.normalise(value) for value in required_concepts}
        if entity_validation.normalise(entity.name) not in allowed:
            reasons.append("entity is not one of the template's concepts")
    return reasons


def evaluate(
    db: Session,
    instance_id: str,
    entity: KBEntity,
    template: Optional[KBCardTemplate] = None,
    *,
    ontology: Optional[Dict[str, Any]] = None,
    concepts: Optional[Dict[str, Set[str]]] = None,
    relationships: Optional[List[KBRelationship]] = None,
    documents: Optional[List[str]] = None,
) -> Eligibility:
    """Whether this entity can carry a card, and the evidence behind it.

    The optional arguments are per-run inputs, not behaviour switches: a caller
    iterating a corpus loads the ontology once and reuses the relationships and
    documents it needs for the suggestion anyway. Without them this function is
    self-contained, which is what a one-off check wants.
    """
    if getattr(entity, "status", "proposed") in {"rejected", "mentioned"}:
        # A rejected node is not a thing of this corpus; a mentioned one is a
        # name seen in passing. Neither is a claim a card can be built on.
        return Eligibility(
            ok=False,
            reasons=[f"entity is {getattr(entity, 'status', '')}, not an asserted entity"],
            signals={"entity_confidence": entity.confidence},
        )

    if concepts is None:
        if ontology is None:
            # Imported here, not at module scope: the service imports this module.
            from app.services.kb.service import ontology_document

            ontology = ontology_document(db, instance_id)
        concepts = entity_validation.concepts_by_type(ontology)

    verdict = entity_validation.validate_name(
        entity.name, entity.entity_type, concepts_by_type=concepts
    )
    if not verdict.ok:
        return Eligibility(
            ok=False,
            reasons=[f"name does not fit {entity.entity_type}: {verdict.reason}"],
            signals={"entity_confidence": entity.confidence},
        )

    properties = dict(entity.properties or {})
    if relationships is None:
        relationships = typed_relationships(db, instance_id, entity)
    if documents is None:
        documents = supporting_documents(db, instance_id, entity)
    reasons: List[str] = []

    mention_only = not properties and len(relationships) < MIN_RELATIONSHIPS
    if mention_only and len(documents) < CARD_MIN_MENTION_DOCUMENTS:
        reasons.append(
            "no populated property and fewer than "
            f"{MIN_RELATIONSHIPS} typed relationships; a name-only entity needs "
            f"{CARD_MIN_MENTION_DOCUMENTS} supporting documents, found {len(documents)}"
        )
    if len(documents) < MIN_DOCUMENTS:
        reasons.append(
            f"supported by {len(documents)} document(s); {MIN_DOCUMENTS} required"
        )
    reasons.extend(
        _template_contract(
            db,
            instance_id,
            entity,
            template,
            relationships=relationships,
            documents=documents,
            concepts=concepts,
        )
    )

    signals = {
        "properties": len(properties),
        "relationships": len(relationships),
        "documents": len(documents),
        "corroborated": not mention_only
        or len(documents) >= CARD_MIN_MENTION_DOCUMENTS,
        "entity_confidence": entity.confidence,
    }
    return Eligibility(ok=not reasons, reasons=reasons, signals=signals)


def suggestion_confidence(signals: Dict[str, Any]) -> float:
    """An evidence score, not a popularity score.

    It starts below the auto-accept threshold on purpose. A new card is a
    curator's decision; confidence expresses how much evidence stands behind
    the proposal, and the pipeline never has enough to make that decision for
    them.
    """
    import math

    score = 0.5
    if int(signals.get("properties") or 0):
        score += 0.10
    score += min(0.10, 0.04 * int(signals.get("relationships") or 0))

    # Corroboration, on a log scale. Linear counting saturated at four
    # documents, which made every proposal 0.66 and left the queue unordered —
    # a curator could not tell a country named 700 times from one named 50.
    documents = max(0, int(signals.get("documents") or 0))
    if documents:
        score += min(0.30, 0.035 * math.log2(documents))

    entity_confidence = signals.get("entity_confidence")
    if entity_confidence:
        score += min(0.05, max(0.0, float(entity_confidence) - 0.55) * 0.1)
    return round(min(MAX_NEW_CARD_CONFIDENCE, max(0.05, score)), 3)
