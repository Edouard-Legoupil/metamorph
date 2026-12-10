"""
Knowledge Graph Core Service

Foundation for knowledge extraction, storage, and curation. Implements entity
management, relationship tracking, provenance, and validation.

Storage is PostgreSQL (``app/services/graph_store.py``); there is no Neo4j in this
deployment. The public surface below is unchanged on purpose — the API in
``app/api/v1/endpoints/knowledge_graph.py`` and the ingestion pipeline both call
it by these names, so swapping the backend must not ripple outwards.
"""

import hashlib
import logging
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from app.services.extraction.triplet_extractor import extract_triplets_from_markdown
from app.services.graph_store import graph_store

log = logging.getLogger(__name__)


class EntityType(str, Enum):
    """Supported entity types in the knowledge graph"""

    PERSON = "Person"
    ORGANIZATION = "Organization"
    LOCATION = "Location"
    EVENT = "Event"
    DOCUMENT = "Document"
    CONCEPT = "Concept"
    DATE = "Date"
    VALUE = "Value"
    STATEMENT = "Statement"
    GENERIC = "Entity"


class RelationshipType(str, Enum):
    """Supported relationship types"""

    MENTIONS = "MENTIONS"
    RELATED_TO = "RELATED_TO"
    HAS_VALUE = "HAS_VALUE"
    ATTRIBUTED_STATEMENT = "ATTRIBUTED_STATEMENT"
    DATED = "DATED"
    LOCATED_AT = "LOCATED_AT"
    PART_OF = "PART_OF"
    CAUSED_BY = "CAUSED_BY"
    RESULTS_IN = "RESULTS_IN"
    GENERIC = "RELATED"


class KnowledgeStatus(str, Enum):
    """Status of knowledge entities"""

    PROPOSED = "proposed"
    VALIDATED = "validated"
    REJECTED = "rejected"
    PENDING_REVIEW = "pending_review"
    DEPRECATED = "deprecated"


class ProvenanceLevel(str, Enum):
    """Levels of provenance confidence"""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    UNKNOWN = "unknown"


def _as_enum(value: Any, enum_cls) -> Any:
    """Coerce a string or member to an enum member, defaulting to GENERIC."""
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(value)
    except (ValueError, KeyError):
        return enum_cls.GENERIC if hasattr(enum_cls, "GENERIC") else value


class KnowledgeGraph:
    """Core knowledge graph service, backed by PostgreSQL."""

    def __init__(self):
        self.entity_cache: Dict[str, Dict[str, Any]] = {}
        self.relationship_cache: Dict[str, Dict[str, Any]] = {}

    def _generate_entity_id(self, entity_type: EntityType, name: str) -> str:
        """Deterministic id from (type, name).

        Kept identical to the previous implementation so entity ids already
        referenced elsewhere do not change meaning.
        """
        base = f"{entity_type.value}_{name.lower()}"
        return hashlib.md5(base.encode("utf-8")).hexdigest()

    # ------------------------------------------------------------------
    # Entities
    # ------------------------------------------------------------------
    def create_entity(
        self,
        name: str,
        entity_type: EntityType,
        properties: Dict[str, Any] = None,
        source_document_id: str = None,
        provenance: Dict[str, Any] = None,
    ) -> Dict[str, Any]:
        """Create (or merge into) an entity in the knowledge graph."""
        entity_type = _as_enum(entity_type, EntityType)
        entity_id = self._generate_entity_id(entity_type, name)

        props = dict(properties or {})
        # Older callers passed the source document as a positional-ish argument
        # rather than in the property bag.
        if source_document_id and "source_document_id" not in props:
            props["source_document_id"] = source_document_id

        prov = dict(provenance or {})
        prov.setdefault("provenance_level", ProvenanceLevel.MEDIUM.value)

        result = graph_store.upsert_entity(
            identifier=entity_id,
            name=name,
            entity_type=entity_type.value,
            properties=props,
            provenance=prov,
            status=KnowledgeStatus.PROPOSED.value,
        )
        self.entity_cache[entity_id] = result
        return result

    def get_entity(self, entity_id: str) -> Optional[Dict[str, Any]]:
        if entity_id in self.entity_cache:
            return self.entity_cache[entity_id]
        entity = graph_store.get_entity(entity_id)
        if entity:
            self.entity_cache[entity_id] = entity
        return entity

    def update_entity(
        self,
        entity_id: str,
        updates: Dict[str, Any],
        new_status: KnowledgeStatus = None,
    ) -> Dict[str, Any]:
        status = (
            new_status.value
            if isinstance(new_status, KnowledgeStatus)
            else new_status
        )
        updated = graph_store.update_entity(entity_id, updates or {}, status)
        self.entity_cache[entity_id] = updated
        return updated

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    def create_relationship(
        self,
        subject_id: str,
        predicate: RelationshipType,
        object_id: str,
        properties: Dict[str, Any] = None,
        source_document_id: str = None,
        provenance: Dict[str, Any] = None,
    ) -> Dict[str, Any]:
        predicate = _as_enum(predicate, RelationshipType)
        relationship_id = f"{subject_id}_{predicate.value}_{object_id}"

        props = dict(properties or {})
        if source_document_id is not None:
            props["source_document_id"] = source_document_id

        result = graph_store.upsert_relationship(
            identifier=relationship_id,
            subject_id=subject_id,
            predicate=predicate.value,
            object_id=object_id,
            properties=props,
            provenance=dict(provenance or {}),
            status=KnowledgeStatus.PROPOSED.value,
        )
        self.relationship_cache[relationship_id] = result
        return result

    def get_relationship(self, relationship_id: str) -> Optional[Dict[str, Any]]:
        if relationship_id in self.relationship_cache:
            return self.relationship_cache[relationship_id]
        rel = graph_store.get_relationship(relationship_id)
        if rel:
            self.relationship_cache[relationship_id] = rel
        return rel

    def update_relationship(
        self,
        relationship_id: str,
        updates: Dict[str, Any],
        new_status: KnowledgeStatus = None,
    ) -> Dict[str, Any]:
        status = (
            new_status.value
            if isinstance(new_status, KnowledgeStatus)
            else new_status
        )
        updated = graph_store.update_relationship(relationship_id, updates or {}, status)
        self.relationship_cache[relationship_id] = updated
        return updated

    # ------------------------------------------------------------------
    # Extraction pipeline
    # ------------------------------------------------------------------
    def extract_and_store_knowledge(
        self,
        document_id: str,
        markdown_content: str,
        document_metadata: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Extract triplets from markdown and persist the resulting subgraph."""
        extraction_result = extract_triplets_from_markdown(
            markdown_content,
            doc_type=document_metadata.get("file_type", "Document"),
            doc_id=document_id,
        )
        triplets = extraction_result.get("triplets", [])

        document_entity = self.create_entity(
            name=document_metadata.get("title", f"Document {document_id}"),
            entity_type=EntityType.DOCUMENT,
            properties={
                "source_url": document_metadata.get("source_url"),
                "file_path": document_metadata.get("file_path"),
                "document_id": document_id,
                "content_hash": document_metadata.get("content_hash"),
            },
            provenance={
                "source": "ingestion_pipeline",
                "extracted_at": datetime.now(timezone.utc).isoformat(),
                "provenance_level": ProvenanceLevel.MEDIUM.value,
            },
        )

        created_entities: List[Dict[str, Any]] = []
        created_relationships: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []

        for triplet in triplets:
            try:
                subject_props = dict(triplet["subject"])
                subject_type = _as_enum(
                    subject_props.pop("label", EntityType.GENERIC.value), EntityType
                )
                subject_entity = self.create_entity(
                    name=subject_props["name"],
                    entity_type=subject_type,
                    properties=subject_props,
                    provenance=triplet.get("provenance", {}),
                )

                object_props = dict(triplet["object"])
                object_type = _as_enum(
                    object_props.pop("label", EntityType.GENERIC.value), EntityType
                )
                object_entity = self.create_entity(
                    name=object_props["name"],
                    entity_type=object_type,
                    properties=object_props,
                    provenance=triplet.get("provenance", {}),
                )

                predicate = _as_enum(
                    triplet.get("predicate", RelationshipType.GENERIC.value),
                    RelationshipType,
                )
                relationship = self.create_relationship(
                    subject_id=subject_entity["identifier"],
                    predicate=predicate,
                    object_id=object_entity["identifier"],
                    properties={
                        "confidence": triplet.get("confidence", {}),
                        "qualifiers": triplet.get("qualifiers", {}),
                        "temporal": triplet.get("temporal", {}),
                    },
                    provenance=triplet.get("provenance", {}),
                )
            except (KeyError, TypeError, ValueError) as exc:
                # One malformed triplet from the parser must not abort a whole
                # document: the extractor is heuristic, and a partial graph is
                # worth more than none. The failure is reported, not swallowed.
                skipped.append({"triplet": triplet, "error": str(exc)})
                continue

            created_entities.extend([subject_entity, object_entity])
            created_relationships.append(relationship)

        # Persist the document node and the triplets as edges. These were two
        # separate Neo4j helpers before; both are now Postgres upserts.
        graph_store.upsert_document(
            {**document_metadata, "doc_id": document_id, "title": document_metadata.get("title")},
            document_metadata.get("file_path", ""),
        )

        return {
            "success": True,
            "document_id": document_id,
            "triplets_extracted": len(triplets),
            "entities_created": len(created_entities),
            "relationships_created": len(created_relationships),
            "document_entity": document_entity,
            "entities": created_entities,
            "relationships": created_relationships,
            "skipped": skipped,
        }

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    def search_entities(
        self, query: str, entity_type: EntityType = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        etype = (
            entity_type.value
            if isinstance(entity_type, EntityType)
            else entity_type
        )
        return graph_store.search_entities(query or "", etype, limit)

    def get_entity_relationships(
        self, entity_id: str, relationship_type: RelationshipType = None
    ) -> List[Dict[str, Any]]:
        predicate = (
            relationship_type.value
            if isinstance(relationship_type, RelationshipType)
            else relationship_type
        )
        return graph_store.get_entity_relationships(entity_id, predicate)

    def validate_knowledge(
        self,
        entity_id: str,
        validator_id: str,
        validation_result: bool,
        notes: str = None,
    ) -> Dict[str, Any]:
        new_status = (
            KnowledgeStatus.VALIDATED if validation_result else KnowledgeStatus.REJECTED
        )
        validated_at = datetime.now(timezone.utc).isoformat()
        updated_entity = self.update_entity(
            entity_id,
            {
                "validated_by": validator_id,
                "validated_at": validated_at,
                "validation_notes": notes or "",
            },
            new_status,
        )
        return {
            "success": True,
            "entity_id": entity_id,
            "new_status": new_status.value,
            "validated_by": validator_id,
            "validated_at": validated_at,
            "entity": updated_entity,
        }

    def get_knowledge_graph_stats(self) -> Dict[str, Any]:
        return graph_store.stats()

    def get_recent_changes(self, hours: int = 24) -> List[Dict[str, Any]]:
        """Recent entity/relationship activity, for the content monitor.

        Defined here because ``agentic_content`` has always called it and the
        service never had it — the monitor was silently dead.
        """
        return graph_store.recent_changes(hours)

    # ------------------------------------------------------------------
    # Knowledge cards
    # ------------------------------------------------------------------
    def create_knowledge_card(
        self,
        card_type: str,
        content: str,
        source_entity: str = None,
        status: str = "DRAFT",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Persist generated markdown as a knowledge card.

        This method existed only as a call site: ``agentic_content`` invoked it and
        the class never defined it, so every generation ended in AttributeError
        (swallowed by a bare except) and nothing was ever written back. The work
        lives in ``app/services/knowledge_cards.py``; this delegates so the original
        call signature keeps working.

        Imported lazily: the card service pulls the vector store and the card
        templates, and the graph module should not require them to be importable
        just to answer a traversal.
        """
        from app.services.knowledge_cards import create_knowledge_card

        return create_knowledge_card(
            card_type=card_type,
            content=content,
            source_entity=source_entity,
            status=status,
            **kwargs,
        )

    def find_related_entities(
        self,
        entity_id: str,
        max_depth: int = 2,
        relationship_types: List[RelationshipType] = None,
    ) -> Dict[str, Any]:
        predicates = [
            rt.value if isinstance(rt, RelationshipType) else rt
            for rt in (relationship_types or [])
        ]
        return graph_store.find_related(entity_id, max_depth, predicates)

    def export_knowledge_subgraph(
        self, entity_ids: List[str], format: str = "json"
    ) -> str:
        if (format or "").lower() != "json":
            raise ValueError("Only JSON format supported for now")
        return graph_store.export_subgraph(entity_ids)

    def shutdown(self) -> None:
        """Nothing to close: sessions are per-call and engine pooling is global."""
        self.entity_cache.clear()
        self.relationship_cache.clear()


# Singleton instance
knowledge_graph = KnowledgeGraph()
