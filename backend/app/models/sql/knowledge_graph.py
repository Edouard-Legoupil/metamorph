"""
Knowledge-graph tables, stored in PostgreSQL.

This replaces the Neo4j graph. The shape is the property-graph model expressed as
two relational tables:

  kg_entities       one row per node, with the node's arbitrary properties in a
                    JSONB column (the equivalent of a Neo4j property map);
  kg_relationships  one row per edge, with subject_id / predicate / object_id
                    as real columns so the joins and the recursive traversal in
                    app/services/graph_store.py stay indexable.

Why JSONB for properties rather than a column per field: the graph is open —
``create_entity(properties=...)`` accepts whatever the extractor produced, and a
fixed schema would silently drop keys it did not anticipate. Typed columns carry
the things that are queried (name, type, status); JSONB carries the rest.

The edges are directed (subject -> object). ``find_related_entities`` traverses
them in both directions, matching the undirected pattern the Cypher version used,
so callers see the same reachability they did before.
"""

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)

from .base import Base


class KGEntity(Base):
    """A node in the knowledge graph."""

    __tablename__ = "kg_entities"

    # The deterministic md5 identifier the service generates. Text, not a serial:
    # the same entity mentioned in two documents must resolve to one node, and
    # that identity is derived from (type, name), not from insertion order.
    identifier = Column(String(64), primary_key=True)
    name = Column(String(500), nullable=False)
    entity_type = Column(String(50), nullable=False)
    status = Column(String(32), nullable=False, default="proposed")

    # Arbitrary extractor output. Not nullable=False: an entity with no properties
    # beyond its typed columns is legitimate, and NULL is cheaper than '{}' here.
    properties = Column(JSON, nullable=True)
    provenance = Column(JSON, nullable=True)

    version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_kg_entities_type", "entity_type"),
        Index("ix_kg_entities_status", "status"),
        # search_entities filters on a case-insensitive substring of the name.
        Index("ix_kg_entities_name_lower", func.lower(name)),
    )


class KGRelationship(Base):
    """A directed edge between two KGEntity rows."""

    __tablename__ = "kg_relationships"

    # subject_id + predicate + object_id, as the service already builds it.
    identifier = Column(String(200), primary_key=True)
    subject_id = Column(
        String(64),
        ForeignKey("kg_entities.identifier", ondelete="CASCADE"),
        nullable=False,
    )
    predicate = Column(String(64), nullable=False)
    object_id = Column(
        String(64),
        ForeignKey("kg_entities.identifier", ondelete="CASCADE"),
        nullable=False,
    )
    status = Column(String(32), nullable=False, default="proposed")

    properties = Column(JSON, nullable=True)
    provenance = Column(JSON, nullable=True)

    version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        Index("ix_kg_rel_subject", "subject_id"),
        Index("ix_kg_rel_object", "object_id"),
        Index("ix_kg_rel_predicate", "predicate"),
    )
