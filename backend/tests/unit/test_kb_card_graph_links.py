"""Cards built on graph nodes, and sections bound to nodes and properties.

The card model used to be one card = one graph node, with each section deciding
its evidence by keyword-matching its name. Now a card can be built on several
nodes, and a curator can bind a section to explicit nodes and properties. These
tests pin:

* the card's graph nodes (primary + additional) are stored, validated and
  returned with the page;
* section links validate node and property names, auto-register the node on the
  card, and survive regeneration;
* rendering — deterministic fallback and narrative evidence — uses exactly the
  linked nodes/properties when links are set, and keeps the old heuristics for
  unlinked sections.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase, KBInstance

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)

    from app.services.kb import service

    monkeypatch.setattr(service, "_mirror_version", lambda inst: None)
    monkeypatch.setattr(
        service,
        "ontology_document",
        lambda db, instance_id: {
            "entity_types": [
                {
                    "name": "Country",
                    "label": "Country",
                    "properties": [
                        {"name": "population", "label": "Population", "datatype": "integer"},
                        {"name": "iso3", "label": "ISO3", "datatype": "string"},
                    ],
                    "relationships": [{"name": "hosts", "target": "Settlement"}],
                },
                {
                    "name": "Settlement",
                    "label": "Settlement",
                    "properties": [
                        {"name": "populationFigure", "label": "Population Figure"},
                        {"name": "settlementType", "label": "Settlement Type"},
                    ],
                    "relationships": [],
                },
            ],
            "relationships": [
                {"name": "hosts", "from": "Country", "to": "Settlement"},
            ],
            "global_properties": [],
            "concept_schemes": [],
        },
    )
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _fact(value, *, document_id="kbd_a", date=None, title="Doc A"):
    return {
        "value": value,
        "datatype": "string",
        "date": date,
        "source_document_id": document_id,
        "source_title": title,
        "source_url": f"https://example.org/{document_id}",
        "confidence": 0.8,
        "stale": False,
        "orphaned": False,
    }


def _entity(db, instance, name, entity_type, properties):
    from app.models.sql.kb import KBEntity

    row = KBEntity(
        instance_id=instance.id,
        entity_type=entity_type,
        name=name,
        properties=properties,
        provenance={"documents": ["kbd_a"]},
        status="proposed",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _page(db, instance, *, entity=None, sections=None, template_links=None):
    from app.models.sql.kb import KBCardTemplate, KBWikiPage

    template = KBCardTemplate(
        instance_id=instance.id,
        entity_type="Country",
        card_code="AUTO-COUNTRY",
        name="Country card",
        description="",
        sections=template_links
        or [
            {"key": "overview", "name": "Overview", "word_limit": 300, "instructions": "x"},
            {"key": "population", "name": "Population", "word_limit": 300, "instructions": "y"},
        ],
        ontology_version=1,
        is_default=True,
    )
    db.add(template)
    db.commit()
    db.refresh(template)

    page = KBWikiPage(
        instance_id=instance.id,
        entity_id=entity.id if entity else None,
        linked_entity_ids=[],
        entity_type="Country",
        title="Kenya",
        status="draft",
        template_id=template.id,
        card_code="AUTO-COUNTRY",
        sections=sections
        or {
            "overview": {"name": "Overview", "content": "Old overview", "links": []},
            "population": {"name": "Population", "content": "Old population", "links": []},
        },
        user_edited_sections=[],
        source_document_ids=[],
        ontology_version=1,
        version=1,
    )
    db.add(page)
    db.commit()
    db.refresh(page)
    return page


def _world(db, instance):
    """Kenya (primary) with a settlement and another country (unrelated)."""
    kenya = _entity(
        db,
        instance,
        "Kenya",
        "Country",
        {
            "population": [_fact("55100586", date="2024-11-30")],
            "iso3": [_fact("KEN")],
        },
    )
    kakuma = _entity(
        db,
        instance,
        "Kakuma",
        "Settlement",
        {
            "populationFigure": [_fact("285000", document_id="kbd_k", title="Kakuma profile")],
            "settlementType": [_fact("refugee camp", document_id="kbd_k", title="Kakuma profile")],
        },
    )
    uganda = _entity(
        db,
        instance,
        "Uganda",
        "Country",
        {"population": [_fact("45900000", document_id="kbd_u", title="Uganda census")]},
    )
    from app.models.sql.kb import KBRelationship

    db.add(
        KBRelationship(
            instance_id=instance.id,
            subject_id=kenya.id,
            object_id=kakuma.id,
            predicate="hosts",
            properties={},
            provenance={"documents": ["kbd_a"]},
            confidence=0.9,
        )
    )
    db.commit()
    return kenya, kakuma, uganda


# ----------------------------------------------------------------------
# Card graph nodes
# ----------------------------------------------------------------------
def test_get_page_returns_the_primary_graph_node(kb):
    db, instance = kb
    kenya, _kakuma, _uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    data = service.get_page(db, instance.id, page.id)
    assert data["primary_node"] == {
        "id": kenya.id,
        "name": "Kenya",
        "entity_type": "Country",
    }
    assert [node["id"] for node in data["graph_nodes"]] == [kenya.id]
    assert data["graph_nodes"][0]["role"] == "primary"
    assert set(data["graph_nodes"][0]["properties"]) >= {"population", "iso3"}


def test_a_card_can_be_built_on_additional_graph_nodes(kb):
    db, instance = kb
    kenya, kakuma, uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    data = service.set_page_graph_nodes(
        db, instance, page.id, [kakuma.id, uganda.id, kakuma.id, kenya.id], actor="test"
    )

    nodes = data["graph_nodes"]
    assert [(n["name"], n["role"]) for n in nodes] == [
        ("Kenya", "primary"),
        ("Kakuma", "linked"),
        ("Uganda", "linked"),
    ]
    # Duplicates and the primary repeated in the input are dropped.
    assert data["linked_entity_ids"] == [kakuma.id, uganda.id]


def test_an_unknown_graph_node_is_refused(kb):
    db, instance = kb
    kenya, _kakuma, _uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    with pytest.raises(ValueError, match="not found"):
        service.set_page_graph_nodes(db, instance, page.id, ["kbe_does_not_exist"], actor="test")
    assert service.get_page(db, instance.id, page.id)["linked_entity_ids"] == []


def test_a_node_from_another_instance_is_refused(kb):
    db, instance = kb
    from app.models.sql.kb import KBInstance

    kenya, _kakuma, _uganda = _world(db, instance)
    other = KBInstance(name="Other", slug="other", database_name="other_db")
    db.add(other)
    db.commit()
    db.refresh(other)
    foreign = _entity(db, other, "Foreign", "Country", {"population": [_fact("1")]})
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    with pytest.raises(ValueError, match="not found"):
        service.set_page_graph_nodes(db, instance, page.id, [foreign.id], actor="test")


# ----------------------------------------------------------------------
# Section links
# ----------------------------------------------------------------------
def test_a_section_can_be_linked_to_a_node_and_a_property(kb):
    db, instance = kb
    kenya, kakuma, _uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    data = service.set_section_links(
        db,
        instance,
        page.id,
        "population",
        [
            {"entity_id": kenya.id, "property": "population"},
            {"entity_id": kakuma.id, "property": "populationFigure"},
            {"entity_id": kakuma.id, "property": "populationFigure"},  # duplicate
            {"entity_id": kakuma.id, "property": None},  # whole node
        ],
        actor="test",
    )

    links = data["sections"]["population"]["links"]
    assert [(l["entity_name"], l["property"]) for l in links] == [
        ("Kenya", "population"),
        ("Kakuma", "populationFigure"),
        ("Kakuma", None),
    ]
    assert all(l["exists"] for l in links)
    # Linking Kakuma to a section registers it as a node of the card.
    assert data["linked_entity_ids"] == [kakuma.id]
    assert [n["name"] for n in data["graph_nodes"]] == ["Kenya", "Kakuma"]
    # The other section is untouched.
    assert data["sections"]["overview"]["links"] == []


def test_a_link_to_an_unknown_property_is_refused(kb):
    db, instance = kb
    kenya, kakuma, _uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    with pytest.raises(ValueError, match="not declared"):
        service.set_section_links(
            db,
            instance,
            page.id,
            "population",
            [{"entity_id": kakuma.id, "property": "inventedField"}],
            actor="test",
        )
    # Nothing stored on failure.
    links = service.get_page(db, instance.id, page.id)["sections"]["population"]["links"]
    assert links == []


def test_a_link_to_an_undeclared_property_recorded_on_the_node_is_allowed(kb):
    """A recorded fact key is linkable even if the ontology did not declare it."""
    db, instance = kb
    kenya, _kakuma, _uganda = _world(db, instance)
    db_entity = _entity(
        db, instance, "Recorded Only", "Country", {"empiricalNote": [_fact("observed")]}
    )
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    data = service.set_section_links(
        db,
        instance,
        page.id,
        "overview",
        [{"entity_id": db_entity.id, "property": "empiricalNote"}],
        actor="test",
    )
    assert data["sections"]["overview"]["links"][0]["property"] == "empiricalNote"


def test_a_section_link_to_an_unknown_node_is_refused(kb):
    db, instance = kb
    kenya, _kakuma, _uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    with pytest.raises(ValueError, match="not found"):
        service.set_section_links(
            db,
            instance,
            page.id,
            "overview",
            [{"entity_id": "kbe_missing", "property": None}],
            actor="test",
        )


def test_list_page_sections_carries_resolved_links(kb):
    db, instance = kb
    kenya, kakuma, _uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    service.set_section_links(
        db,
        instance,
        page.id,
        "population",
        [{"entity_id": kakuma.id, "property": "populationFigure"}],
        actor="test",
    )
    listing = service.list_page_sections(db, instance.id, page.id)
    section = next(s for s in listing["sections"] if s["key"] == "population")
    assert section["links"] == [
        {
            "entity_id": kakuma.id,
            "property": "populationFigure",
            "entity_name": "Kakuma",
            "entity_type": "Settlement",
            "exists": True,
        }
    ]


def test_a_link_to_a_deleted_node_stays_visible_as_missing(kb):
    db, instance = kb
    kenya, kakuma, _uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    service.set_section_links(
        db, instance, page.id, "population", [{"entity_id": kakuma.id, "property": None}], actor="test"
    )
    db.delete(kakuma)
    db.commit()

    data = service.get_page(db, instance.id, page.id)
    link = data["sections"]["population"]["links"][0]
    assert link["exists"] is False
    assert link["entity_id"] == kakuma.id
    # The missing node is simply omitted from graph_nodes rather than crashing.
    assert [n["name"] for n in data["graph_nodes"]] == ["Kenya"]


# ----------------------------------------------------------------------
# Rendering uses the links, not the keyword heuristic
# ----------------------------------------------------------------------
def test_evidence_render_uses_only_the_linked_property(kb):
    db, instance = kb
    kenya, kakuma, _uganda = _world(db, instance)
    _page(db, instance, entity=kenya, sections={
        "population": {
            "name": "Population",
            "content": "",
            "links": [{"entity_id": kakuma.id, "property": "populationFigure"}],
        }
    })

    from app.services.kb import service

    rendered = service._render_section_facts(
        db, instance, kenya, {"name": "Population", "links": [{"entity_id": kakuma.id, "property": "populationFigure"}]}
    )

    assert rendered["mode"] == "evidence"
    assert "285000" in rendered["content"]
    # The linked property only: not the settlement's other property, not its
    # edges, and not the primary entity's own facts.
    assert "refugee camp" not in rendered["content"]
    assert "55100586" not in rendered["content"]
    assert "hosts" not in rendered["content"]
    assert "Kakuma · populationFigure" in rendered["content"]


def test_evidence_render_of_a_node_link_includes_properties_and_edges(kb):
    db, instance = kb
    kenya, kakuma, _uganda = _world(db, instance)

    from app.services.kb import service

    rendered = service._render_section_facts(
        db,
        instance,
        kenya,
        {
            "name": "Settlement profile",
            "links": [
                {"entity_id": kakuma.id, "property": None},
                {"entity_id": kenya.id, "property": None},
            ],
        },
    )
    content = rendered["content"]
    assert "285000" in content  # Kakuma property
    assert "refugee camp" in content  # another Kakuma property
    assert "55100586" in content  # Kenya property
    assert "hosts" in content and "Kakuma" in content  # edge
    assert "45900000" not in content  # unrelated Uganda is never included


def test_regenerating_a_section_keeps_its_links_and_uses_them(kb, monkeypatch):
    db, instance = kb
    kenya, kakuma, _uganda = _world(db, instance)
    page = _page(db, instance, entity=kenya)

    from app.services.kb import service

    # Deterministic fallback on purpose: this test is about the links, not the
    # model, and the model server may or may not be reachable in CI.
    monkeypatch.setattr(service.narrative_service, "available", lambda: False)

    service.set_section_links(
        db,
        instance,
        page.id,
        "population",
        [{"entity_id": kakuma.id, "property": "populationFigure"}],
        actor="test",
    )

    result = service.regenerate_section(db, instance, page.id, "population", actor="test")
    section = result["section"]
    assert section["links"] == [{"entity_id": kakuma.id, "property": "populationFigure"}]
    # The fallback evidence render was produced from the linked property.
    assert "285000" in section["content"]
    assert "55100586" not in section["content"]
    assert "refugee camp" not in section["content"]


def test_an_unlinked_section_keeps_the_keyword_behaviour(kb):
    """No links → the previous heuristic still applies (overview gets all facts)."""
    db, instance = kb
    kenya, _kakuma, _uganda = _world(db, instance)
    _page(db, instance, entity=kenya)

    from app.services.kb import service

    rendered = service._render_section_facts(
        db, instance, kenya, {"name": "Overview", "links": []}
    )
    assert "55100586" in rendered["content"]
    assert "KEN" in rendered["content"]


# ----------------------------------------------------------------------
# Narrative evidence
# ----------------------------------------------------------------------
def test_narrative_evidence_from_links_is_exactly_the_links(kb):
    db, instance = kb
    kenya, kakuma, uganda = _world(db, instance)

    from app.services.kb import narrative

    evidence = narrative.gather_from_links(
        db,
        instance,
        [{"entity_id": kakuma.id, "property": "populationFigure"}],
    )
    texts = " ".join(item.text for item in evidence.items)
    assert "285000" in texts
    assert "refugee camp" not in texts
    assert "55100586" not in texts
    assert "45900000" not in texts


def test_gather_uses_links_when_present_and_heuristics_otherwise(kb):
    db, instance = kb
    kenya, kakuma, _uganda = _world(db, instance)

    from app.services.kb import narrative

    linked = narrative.gather(
        db,
        instance,
        kenya,
        {
            "name": "Population",
            "links": [{"entity_id": kakuma.id, "property": None}],
        },
    )
    linked_text = " ".join(item.text for item in linked.items)
    assert "285000" in linked_text
    assert "55100586" not in linked_text  # primary entity excluded because not linked

    unlinked = narrative.gather(db, instance, kenya, {"name": "Overview", "links": []})
    unlinked_text = " ".join(item.text for item in unlinked.items)
    assert "55100586" in unlinked_text
