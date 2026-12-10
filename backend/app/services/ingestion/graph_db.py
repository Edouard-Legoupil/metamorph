"""
Document-side graph writes for the ingestion pipeline.

Formerly a Neo4j module. The two ``_neo4j``-suffixed names are kept as aliases
because ``ingestion_pipeline`` and ``pipeline_triplet_writer`` import them; the
backend underneath is now PostgreSQL (``app/services/graph_store.py``). Renaming
the callers and the functions together would be tidier, but the aliases keep this
change to the storage layer and leave the pipeline untouched.
"""

from typing import Dict, List

from app.services.graph_store import graph_store


def upsert_document_txn(metadata: dict, file_path: str) -> str:
    """Create or update the Document node for an ingested file."""
    return graph_store.upsert_document(metadata, file_path)


def upsert_triplets_neo4j(doc_id: str, triplets: List[Dict]) -> None:
    """Persist extracted triplets as entities and edges.

    Entities are keyed on (type, name), so the same subject named in two documents
    resolves to one node; the edge carries ``source_document_id`` so the provenance
    survives the merge.
    """
    from app.services.knowledge_graph import (
        EntityType,
        KnowledgeGraph,
        RelationshipType,
        _as_enum,
    )

    kg = KnowledgeGraph()
    for triplet in triplets or []:
        try:
            subject = dict(triplet.get("subject") or {})
            obj = dict(triplet.get("object") or {})
            if not subject.get("name") or not obj.get("name"):
                continue

            subject_type = _as_enum(
                subject.pop("label", EntityType.GENERIC.value), EntityType
            )
            object_type = _as_enum(
                obj.pop("label", EntityType.GENERIC.value), EntityType
            )
            predicate = _as_enum(
                triplet.get("predicate", RelationshipType.GENERIC.value),
                RelationshipType,
            )

            s = kg.create_entity(
                entity_type=subject_type,
                name=subject["name"],
                properties=subject,
                provenance=triplet.get("provenance", {}),
            )
            o = kg.create_entity(
                entity_type=object_type,
                name=obj["name"],
                properties=obj,
                provenance=triplet.get("provenance", {}),
            )
            kg.create_relationship(
                subject_id=s["identifier"],
                predicate=predicate,
                object_id=o["identifier"],
                properties={
                    "confidence": triplet.get("confidence", {}),
                    "qualifiers": triplet.get("qualifiers", {}),
                    "temporal": triplet.get("temporal", {}),
                },
                source_document_id=doc_id,
                provenance=triplet.get("provenance", {}),
            )
        except (KeyError, TypeError, ValueError):
            # A malformed triplet is dropped, not fatal: the extractor is
            # heuristic and this runs over a whole document's worth of them.
            continue


def update_document_status_neo4j(doc_id: str, new_status: str) -> None:
    graph_store.update_document_status(doc_id, new_status)
