"""
PostgreSQL-backed knowledge graph.

This is the storage layer that replaced Neo4j. It keeps the same external
contract ``app/services/knowledge_graph.py`` exposed — create/get/update for
entities and relationships, search, statistics, traversal and export — so the
API in ``app/api/v1/endpoints/knowledge_graph.py`` did not have to change.

Two deliberate choices:

* **Flat dicts out.** Neo4j returned a node whose properties were all top-level
  keys (``dict(node)``). The endpoints read ``entity["name"]``, ``entity["status"]``
  and arbitrary extractor fields the same way. So every read here flattens the
  JSONB properties back to the top level and keeps the typed columns authoritative
  when a property collides with one of them.

* **Recursive CTE for traversal.** ``find_related_entities`` was a variable-length
  Cypher pattern. Postgres expresses the same reachability as a ``WITH RECURSIVE``
  walk over ``kg_relationships``, tracking visited node ids to terminate on cycles.
  The depth bound is enforced in the recursive term, not afterwards, so a dense
  graph cannot expand past ``max_depth`` before the limit applies.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import func, or_, text

from app.database import SessionLocal
from app.models.sql.knowledge_graph import KGEntity, KGRelationship

log = logging.getLogger(__name__)

# Columns that are carried by typed columns and must not be overwritten by a
# property of the same name coming from the extractor.
_RESERVED = {
    "identifier",
    "name",
    "type",
    "entity_type",
    "status",
    "version",
    "created_at",
    "updated_at",
    "provenance",
}


def _confidence(value: Any, default: float = 0.9) -> float:
    """Coerce a stored confidence to a float.

    The extractor stores ``confidence`` as a dict in some triplets
    (``{"score": .., "method": ..}``) and as a bare number in others, so
    ``float(properties["confidence"])`` raised TypeError on real data. A badge in
    the monitor is not worth a crash, so an unparseable value falls back to the
    default.
    """
    if isinstance(value, dict):
        for key in ("score", "value", "confidence"):
            if key in value:
                return _confidence(value[key], default)
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _iso(value: Any) -> Optional[str]:
    """Render a timestamp as ISO-8601, tolerating NULL.

    The Neo4j implementation stored ISO strings in the node itself, so callers
    and response models expect strings, not datetimes.
    """
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _entity_dict(row: KGEntity) -> Dict[str, Any]:
    props = dict(row.properties or {})
    for key in _RESERVED:
        props.pop(key, None)
    return {
        **props,
        "identifier": row.identifier,
        "name": row.name,
        "type": row.entity_type,
        # Both spellings: the Neo4j node had "type", and some callers filter on
        # "entity_type". Returning one and not the other is how a field silently
        # disappears from a response.
        "entity_type": row.entity_type,
        "status": row.status,
        "version": row.version,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "provenance": row.provenance or {},
    }


def _relationship_dict(row: KGRelationship) -> Dict[str, Any]:
    props = dict(row.properties or {})
    for key in _RESERVED | {"subject_id", "object_id", "predicate"}:
        props.pop(key, None)
    return {
        **props,
        "identifier": row.identifier,
        "type": row.predicate,
        "predicate": row.predicate,
        "subject_id": row.subject_id,
        "object_id": row.object_id,
        "status": row.status,
        "version": row.version,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "provenance": row.provenance or {},
    }


class PostgresGraphStore:
    """Entity and relationship storage on the shared PostgreSQL instance."""

    # ------------------------------------------------------------------
    # Entities
    # ------------------------------------------------------------------
    def upsert_entity(
        self,
        identifier: str,
        name: str,
        entity_type: str,
        properties: Optional[Dict[str, Any]] = None,
        provenance: Optional[Dict[str, Any]] = None,
        status: str = "proposed",
    ) -> Dict[str, Any]:
        """Insert or update one entity.

        Upsert, not insert: the same entity is re-created for every document that
        mentions it, and the identifier is derived from (type, name), so a second
        mention must merge rather than violate the primary key. Existing
        properties are preserved and the incoming ones layered on top — a later
        sparse mention must not erase what an earlier document contributed.
        """
        props = dict(properties or {})
        prov = dict(provenance or {})

        with SessionLocal() as db:
            row = db.get(KGEntity, identifier)
            if row is None:
                row = KGEntity(
                    identifier=identifier,
                    name=name,
                    entity_type=entity_type,
                    status=status,
                    properties=props,
                    provenance=prov,
                    version=1,
                )
                db.add(row)
            else:
                merged = dict(row.properties or {})
                merged.update(props)
                row.properties = merged
                if prov:
                    merged_prov = dict(row.provenance or {})
                    merged_prov.update(prov)
                    row.provenance = merged_prov
                row.name = name or row.name
                row.entity_type = entity_type or row.entity_type
                row.version = (row.version or 1) + 1
            db.commit()
            db.refresh(row)
            return _entity_dict(row)

    def get_entity(self, identifier: str) -> Optional[Dict[str, Any]]:
        with SessionLocal() as db:
            row = db.get(KGEntity, identifier)
            return _entity_dict(row) if row else None

    def update_entity(
        self,
        identifier: str,
        updates: Dict[str, Any],
        new_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        with SessionLocal() as db:
            row = db.get(KGEntity, identifier)
            if row is None:
                raise ValueError(f"Entity {identifier} not found")

            updates = dict(updates or {})
            props = dict(row.properties or {})
            for key, value in updates.items():
                if key == "name":
                    row.name = value
                elif key in ("type", "entity_type"):
                    row.entity_type = value
                elif key == "status":
                    row.status = value
                elif key == "provenance":
                    row.provenance = value
                elif key not in _RESERVED:
                    props[key] = value
            row.properties = props
            if new_status is not None:
                row.status = new_status
            row.version = (row.version or 1) + 1
            db.commit()
            db.refresh(row)
            return _entity_dict(row)

    def search_entities(
        self,
        query: str = "",
        entity_type: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        with SessionLocal() as db:
            q = db.query(KGEntity)
            if query:
                # Match in both directions: an entity whose name contains the
                # query (a short search term), OR an entity whose name occurs
                # inside the query. The second direction is what makes a
                # natural-language prompt useful -- "Who designed the Analytical
                # Engine?" contains "Analytical Engine", but no entity name
                # contains that whole sentence, so a one-directional CONTAINS
                # returned nothing and the content pipeline ran on empty context.
                like = f"%{query}%"
                q = q.filter(
                    or_(
                        KGEntity.name.ilike(like),
                        text("CAST(:qtext AS text) ILIKE '%' || kg_entities.name || '%'").bindparams(
                            qtext=query
                        ),
                    )
                )
            if entity_type:
                q = q.filter(KGEntity.entity_type == entity_type)
            q = q.order_by(KGEntity.name).limit(max(1, min(int(limit), 1000)))
            return [_entity_dict(r) for r in q.all()]

    def list_entity_types(self) -> List[str]:
        with SessionLocal() as db:
            rows = db.query(KGEntity.entity_type).distinct().all()
            return sorted(r[0] for r in rows if r[0])

    # ------------------------------------------------------------------
    # Relationships
    # ------------------------------------------------------------------
    def upsert_relationship(
        self,
        identifier: str,
        subject_id: str,
        predicate: str,
        object_id: str,
        properties: Optional[Dict[str, Any]] = None,
        provenance: Optional[Dict[str, Any]] = None,
        status: str = "proposed",
    ) -> Dict[str, Any]:
        props = dict(properties or {})
        prov = dict(provenance or {})

        with SessionLocal() as db:
            # Both ends must exist: the Neo4j MATCH simply produced no row when a
            # node was missing, and callers rely on that being a refusal rather
            # than a dangling edge.
            if db.get(KGEntity, subject_id) is None:
                raise ValueError(f"Subject entity {subject_id} not found")
            if db.get(KGEntity, object_id) is None:
                raise ValueError(f"Object entity {object_id} not found")

            row = db.get(KGRelationship, identifier)
            if row is None:
                row = KGRelationship(
                    identifier=identifier,
                    subject_id=subject_id,
                    predicate=predicate,
                    object_id=object_id,
                    status=status,
                    properties=props,
                    provenance=prov,
                    version=1,
                )
                db.add(row)
            else:
                merged = dict(row.properties or {})
                merged.update(props)
                row.properties = merged
                if prov:
                    merged_prov = dict(row.provenance or {})
                    merged_prov.update(prov)
                    row.provenance = merged_prov
                row.version = (row.version or 1) + 1
            db.commit()
            db.refresh(row)
            return _relationship_dict(row)

    def get_relationship(self, identifier: str) -> Optional[Dict[str, Any]]:
        with SessionLocal() as db:
            row = db.get(KGRelationship, identifier)
            return _relationship_dict(row) if row else None

    def update_relationship(
        self,
        identifier: str,
        updates: Dict[str, Any],
        new_status: Optional[str] = None,
    ) -> Dict[str, Any]:
        with SessionLocal() as db:
            row = db.get(KGRelationship, identifier)
            if row is None:
                raise ValueError(f"Relationship {identifier} not found")

            updates = dict(updates or {})
            props = dict(row.properties or {})
            for key, value in updates.items():
                if key in ("type", "predicate"):
                    row.predicate = value
                elif key == "status":
                    row.status = value
                elif key == "provenance":
                    row.provenance = value
                elif key not in _RESERVED:
                    props[key] = value
            row.properties = props
            if new_status is not None:
                row.status = new_status
            row.version = (row.version or 1) + 1
            db.commit()
            db.refresh(row)
            return _relationship_dict(row)

    def get_entity_relationships(
        self, entity_id: str, predicate: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Outgoing relationships, each paired with its target entity.

        Outgoing only, which is what the Cypher ``(e)-[r]->(o)`` did.
        """
        with SessionLocal() as db:
            q = (
                db.query(KGRelationship, KGEntity)
                .join(KGEntity, KGRelationship.object_id == KGEntity.identifier)
                .filter(KGRelationship.subject_id == entity_id)
            )
            if predicate:
                q = q.filter(KGRelationship.predicate == predicate)
            return [
                {"relationship": _relationship_dict(rel), "target_entity": _entity_dict(ent)}
                for rel, ent in q.all()
            ]

    # ------------------------------------------------------------------
    # Traversal and export
    # ------------------------------------------------------------------
    def find_related(
        self,
        entity_id: str,
        max_depth: int = 2,
        predicates: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        """Undirected reachability up to ``max_depth``.

        Written as a recursive CTE. The walk is undirected on purpose: the old
        Cypher used ``-[*..n]-``, which follows an edge in either direction, so
        a relationship pointing *at* the entity counted. Changing that here would
        silently narrow what the graph endpoint returns.

        ``visited`` is carried through the recursion so a cycle terminates. The
        depth check is in the recursive WHERE, so the walk never expands a level
        it is not allowed to return.
        """
        max_depth = max(0, min(int(max_depth), 8))
        pred_list = list(predicates or [])

        with SessionLocal() as db:
            if db.get(KGEntity, entity_id) is None:
                return {
                    "entity_id": entity_id,
                    "max_depth": max_depth,
                    "paths_found": 0,
                    "paths": [],
                }

            # CAST(...) rather than the Postgres :: operator: SQLAlchemy's text()
            # parses ":name" as a bind parameter and ":root::text" reads as a
            # malformed one ("syntax error at or near :" measured at runtime).
            sql = text(
                """
                WITH RECURSIVE walk AS (
                    SELECT CAST(:root AS text) AS node_id,
                           0                 AS depth,
                           ARRAY[CAST(:root AS text)] AS visited,
                           CAST(ARRAY[] AS text[])    AS rel_path
                    UNION ALL
                    SELECT
                        CASE WHEN r.subject_id = w.node_id
                             THEN r.object_id ELSE r.subject_id END,
                        w.depth + 1,
                        w.visited || CASE WHEN r.subject_id = w.node_id
                                          THEN r.object_id ELSE r.subject_id END,
                        w.rel_path || r.identifier
                    FROM walk w
                    JOIN kg_relationships r
                      ON (r.subject_id = w.node_id OR r.object_id = w.node_id)
                    WHERE w.depth < :max_depth
                      AND NOT (
                          CASE WHEN r.subject_id = w.node_id
                               THEN r.object_id ELSE r.subject_id END
                      ) = ANY(w.visited)
                      AND (cardinality(CAST(:predicates AS text[])) = 0
                           OR r.predicate = ANY(CAST(:predicates AS text[])))
                )
                SELECT depth, visited, rel_path FROM walk WHERE depth > 0
                """
            )
            rows = db.execute(
                sql, {"root": entity_id, "max_depth": max_depth, "predicates": pred_list}
            ).fetchall()

            node_ids = {entity_id}
            rel_ids = set()
            for _, visited, rel_path in rows:
                node_ids.update(visited)
                rel_ids.update(rel_path or [])

            nodes = {
                r.identifier: _entity_dict(r)
                for r in db.query(KGEntity)
                .filter(KGEntity.identifier.in_(node_ids))
                .all()
            } if node_ids else {}
            relationships = {
                r.identifier: _relationship_dict(r)
                for r in db.query(KGRelationship)
                .filter(KGRelationship.identifier.in_(rel_ids))
                .all()
            } if rel_ids else {}

            paths = []
            for depth, visited, rel_path in rows:
                paths.append(
                    {
                        "depth": depth,
                        "nodes": [nodes[i] for i in visited if i in nodes],
                        "relationships": [
                            relationships[i] for i in (rel_path or []) if i in relationships
                        ],
                    }
                )

            return {
                "entity_id": entity_id,
                "max_depth": max_depth,
                "paths_found": len(paths),
                "paths": paths,
            }

    def export_subgraph(self, entity_ids: List[str]) -> str:
        ids = [i for i in (entity_ids or []) if i]
        with SessionLocal() as db:
            ent_q = db.query(KGEntity)
            rel_q = db.query(KGRelationship)
            if ids:
                ent_q = ent_q.filter(KGEntity.identifier.in_(ids))
                rel_q = rel_q.filter(
                    or_(
                        KGRelationship.subject_id.in_(ids),
                        KGRelationship.object_id.in_(ids),
                    )
                )
            else:
                # No ids named means "the whole graph", which is what an empty
                # IN list would otherwise have collapsed to.
                pass

            entities = [_entity_dict(r) for r in ent_q.all()]
            relationships = [_relationship_dict(r) for r in rel_q.all()]

        return json.dumps(
            {
                "nodes": entities,
                "relationships": relationships,
                "entity_count": len(entities),
                "relationship_count": len(relationships),
                "export_timestamp": datetime.now(timezone.utc).isoformat(),
                "format": "knowledge_graph_json",
                "version": "1.0",
            },
            indent=2,
            default=str,
        )

    # ------------------------------------------------------------------
    # Statistics and change feed
    # ------------------------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        with SessionLocal() as db:
            by_type = {
                t: c
                for t, c in db.query(
                    KGEntity.entity_type, func.count(KGEntity.identifier)
                ).group_by(KGEntity.entity_type).all()
            }
            by_status = {
                s: c
                for s, c in db.query(KGEntity.status, func.count(KGEntity.identifier))
                .group_by(KGEntity.status)
                .all()
            }
            rel_by_type = {
                t: c
                for t, c in db.query(
                    KGRelationship.predicate, func.count(KGRelationship.identifier)
                ).group_by(KGRelationship.predicate).all()
            }
            total_entities = db.query(func.count(KGEntity.identifier)).scalar() or 0
            total_relationships = (
                db.query(func.count(KGRelationship.identifier)).scalar() or 0
            )

        return {
            "entities_by_type": by_type,
            "relationships_by_type": rel_by_type,
            "entities_by_status": by_status,
            "total_entities": total_entities,
            "total_relationships": total_relationships,
        }

    def recent_changes(self, hours: int = 24) -> List[Dict[str, Any]]:
        """Entities and relationships touched in the last ``hours``.

        This is what the content-generation monitor polls. It did not exist on the
        Neo4j-backed service at all — ``agentic_content`` called
        ``get_recent_changes`` on an object that never defined it, so the monitor
        raised AttributeError into a bare ``except`` and silently found nothing.
        """
        since = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))
        changes: List[Dict[str, Any]] = []

        with SessionLocal() as db:
            for row in (
                db.query(KGEntity)
                .filter(KGEntity.updated_at >= since)
                .order_by(KGEntity.updated_at.desc())
                .limit(500)
                .all()
            ):
                changes.append(
                    {
                        "change_type": "ENTITY_CREATED"
                        if (row.version or 1) <= 1
                        else "PROPERTY_CHANGED",
                        "entity_id": row.identifier,
                        "entity_type": row.entity_type,
                        "name": row.name,
                        "confidence": _confidence((row.properties or {}).get("confidence")),
                        "updated_at": _iso(row.updated_at),
                    }
                )

            for row in (
                db.query(KGRelationship)
                .filter(KGRelationship.updated_at >= since)
                .order_by(KGRelationship.updated_at.desc())
                .limit(500)
                .all()
            ):
                changes.append(
                    {
                        "change_type": "RELATIONSHIP_UPDATED",
                        "entity_id": row.subject_id,
                        "entity_type": None,
                        "relationship_id": row.identifier,
                        "predicate": row.predicate,
                        "confidence": _confidence((row.properties or {}).get("confidence")),
                        "updated_at": _iso(row.updated_at),
                    }
                )

        return changes

    # ------------------------------------------------------------------
    # Document ingestion helpers (replaces ingestion/graph_db.py)
    # ------------------------------------------------------------------
    def upsert_document(self, metadata: Dict[str, Any], file_path: str) -> str:
        doc_id = metadata.get("doc_id") or metadata.get("document_id")
        if not doc_id:
            # Generate one, as the Neo4j version did. ingestion_pipeline calls this
            # before an id exists and uses the return value as the document's
            # identity, so requiring a caller-supplied id broke every ingestion.
            import uuid as _uuid

            doc_id = str(_uuid.uuid4())
            metadata["doc_id"] = doc_id
        identifier = self.document_identifier(doc_id)
        props = {
            "doc_id": doc_id,
            "title": metadata.get("title"),
            "author": metadata.get("author"),
            "publication_date": metadata.get("publication_date"),
            "source_url": metadata.get("source_url"),
            "file_path": file_path,
            "import_status": "IMPORTED",
        }
        self.upsert_entity(
            identifier=identifier,
            name=metadata.get("title") or f"Document {doc_id}",
            entity_type="Document",
            properties=props,
            provenance={"source": "ingestion_pipeline"},
        )
        return doc_id

    @staticmethod
    def document_identifier(doc_id: str) -> str:
        """Document nodes keyed by their database id, not by (type, title).

        Two documents can share a title; they cannot share an id. Deriving the
        node key from the id keeps them distinct, which the Neo4j version got by
        MERGEing on ``identifier`` set to the id directly.
        """
        import hashlib

        return hashlib.md5(f"Document_{doc_id}".encode("utf-8")).hexdigest()

    def update_document_status(self, doc_id: str, new_status: str) -> None:
        identifier = self.document_identifier(doc_id)
        if self.get_entity(identifier) is None:
            return
        self.update_entity(identifier, {"import_status": new_status})


graph_store = PostgresGraphStore()
