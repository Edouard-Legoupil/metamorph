"""Exporting a knowledge base's ontology as Turtle (.ttl).

The export is the interchange format: the document the builder edits is JSON,
but what a curator shares, diffs or opens in Protégé is a .ttl file. The
property that matters is round-tripping — an exported file re-imports to the
same classes, properties, relationships and controlled vocabularies — and that
the file is valid Turtle by the same validator the upload uses.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.sql.kb import KBInstance
from app.services.kb import ontology as onto


def _signature(document: dict) -> dict:
    """What must survive a round-trip, independent of ordering."""
    return {
        "name": document.get("name"),
        "version": document.get("version_label"),
        "namespace": document.get("namespace"),
        "classes": {
            t["name"]: {
                "parent": t.get("parent"),
                "label": t.get("label"),
                "properties": sorted(p["name"] for p in (t.get("properties") or [])),
            }
            for t in document.get("entity_types") or []
        },
        "relationships": {
            r["name"]: (r.get("from"), r.get("to"), r.get("label"))
            for r in document.get("relationships") or []
        },
        "global_properties": sorted(p["name"] for p in document.get("global_properties") or []),
        "concept_schemes": {
            s["name"]: sorted(c["name"] for c in (s.get("concepts") or []))
            for s in document.get("concept_schemes") or []
        },
    }


def _without_duplicates(signature: dict) -> dict:
    """Collapse duplicate property declarations on one class (UNHCR has them).

    The source TTL declares e.g. `:contactEmail` twice on ContactInfo; the
    export emits one declaration per (property, domain), which is the same
    vocabulary with the duplicate removed.
    """
    classes = {}
    for name, entry in signature["classes"].items():
        classes[name] = {**entry, "properties": sorted(set(entry["properties"]))}
    return {**signature, "classes": classes}


def test_the_core_ontology_round_trips_through_turtle():
    original = onto.load_core_ontology()
    ttl = onto.to_turtle(original, header_comment="Exported for test")

    report = onto.validate_ttl(ttl, filename="core-export.ttl")
    assert report["valid"] is True, report["errors"]
    assert report["errors"] == []
    assert report["warnings"] == []

    reparsed = onto.parse_turtle(ttl)
    assert _signature(reparsed) == _signature(original)


def test_the_unhcr_ontology_round_trips_through_turtle():
    original = onto.load_authored_ontology()
    ttl = onto.to_turtle(original)

    report = onto.validate_ttl(ttl, filename="unhcr-export.ttl")
    assert report["valid"] is True, report["errors"]

    reparsed = onto.parse_turtle(ttl)
    assert _without_duplicates(_signature(reparsed)) == _without_duplicates(
        _signature(original)
    )
    # The 83 classes are all present, not a subset.
    assert len(reparsed["entity_types"]) == len(original["entity_types"])
    assert len(reparsed["relationships"]) == len(original["relationships"])


def test_xml_bindings_round_trip_through_turtle():
    original = onto.load_authored_ontology()
    ttl = onto.to_turtle(original)
    assert ':xmlBinding' in ttl
    reparsed = onto.parse_turtle(ttl)
    indicator_observation = next(
        t for t in reparsed["entity_types"] if t["name"] == "IndicatorObservation"
    )
    assert "baseline" in indicator_observation.get("xml_binding", "")
    indicator_props = {
        p["name"]: p.get("xml_binding")
        for t in reparsed["entity_types"]
        if t["name"] == "Indicator"
        for p in t.get("properties") or []
    }
    assert indicator_props.get("indicatorReferenceCode") == "reference/@code"


def test_a_blank_ontology_exports_a_readable_turtle_header():
    ttl = onto.to_turtle(onto.blank_ontology_document())

    assert "owl:Ontology" in ttl
    assert "@prefix :" in ttl
    assert "a owl:Class" not in ttl
    assert onto.parse_turtle(ttl)["entity_types"] == []
    # A blank ontology is still not a valid upload; exporting it must not
    # pretend otherwise.
    report = onto.validate_ttl(ttl)
    assert report["valid"] is False
    assert any("No owl:Class" in error for error in report["errors"])


def test_quotes_and_newlines_in_descriptions_do_not_break_the_file():
    document = {
        "name": 'An "Odd" Ontology',
        "version_label": "2.1",
        "description": "Line one\nLine two with a \"quote\" and a backslash \\.",
        "source": "https://example.org/odd",
        "namespace": "https://example.org/odd#",
        "entity_types": [
            {
                "name": "Country",
                "label": 'Country "A"',
                "description": 'A place with "quotes"\nand a newline.',
                "parent": None,
                "properties": [
                    {
                        "name": "note",
                        "label": "Note",
                        "datatype": "string",
                        "description": 'Says "hello" and more.',
                    }
                ],
                "relationships": [],
            }
        ],
        "relationships": [],
        "global_properties": [],
        "concept_schemes": [],
    }
    ttl = onto.to_turtle(document)

    report = onto.validate_ttl(ttl)
    assert report["valid"] is True, report["errors"]
    back = onto.parse_turtle(ttl)
    country = next(t for t in back["entity_types"] if t["name"] == "Country")
    assert '"' not in country["label"]
    assert "\n" not in country["description"]
    assert country["properties"][0]["name"] == "note"


def test_a_property_shared_by_two_classes_round_trips_to_both():
    document = {
        "name": "Shared properties",
        "entity_types": [
            {
                "name": "Sector",
                "label": "Sector",
                "parent": None,
                "properties": [{"name": "sectorCode", "label": "Sector code", "datatype": "string"}],
                "relationships": [],
            },
            {
                "name": "Activity",
                "label": "Activity",
                "parent": None,
                "properties": [{"name": "sectorCode", "label": "Sector code", "datatype": "string"}],
                "relationships": [],
            },
        ],
        "relationships": [],
        "global_properties": [],
        "concept_schemes": [],
    }
    ttl = onto.to_turtle(document)
    back = onto.parse_turtle(ttl)

    classes = {t["name"]: t for t in back["entity_types"]}
    assert [p["name"] for p in classes["Sector"]["properties"]] == ["sectorCode"]
    assert [p["name"] for p in classes["Activity"]["properties"]] == ["sectorCode"]
    assert onto.validate_ttl(ttl)["valid"] is True


def test_relationship_attributes_survive_the_export():
    document = {
        "name": "Relationships",
        "entity_types": [
            {"name": "A", "label": "A", "parent": None, "properties": [], "relationships": []},
            {"name": "B", "label": "B", "parent": None, "properties": [], "relationships": []},
        ],
        "relationships": [
            {
                "name": "linksTo",
                "label": "links to",
                "description": "A directed edge.",
                "from": "A",
                "to": "B",
                "inverse_of": "linkedFrom",
                "cardinality": "1",
                "symmetric": False,
            },
            {
                "name": "relatesTo",
                "label": "relates to",
                "description": "Symmetric edge.",
                "from": "A",
                "to": "A",
                "inverse_of": None,
                "cardinality": "many-to-many",
                "symmetric": True,
            },
        ],
        "global_properties": [],
        "concept_schemes": [],
    }
    ttl = onto.to_turtle(document)
    assert onto.validate_ttl(ttl)["valid"] is True
    back = onto.parse_turtle(ttl)

    rels = {r["name"]: r for r in back["relationships"]}
    assert rels["linksTo"]["from"] == "A"
    assert rels["linksTo"]["to"] == "B"
    assert rels["linksTo"]["inverse_of"] == "linkedFrom"
    assert rels["linksTo"]["cardinality"] == "1"
    assert rels["relatesTo"]["symmetric"] is True


# ----------------------------------------------------------------------
# Service wrapper used by the download endpoint
# ----------------------------------------------------------------------
@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()

    from app.services.kb import service

    monkeypatch.setattr(service, "_mirror_version", lambda instance: None)
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def test_export_ontology_ttl_reads_the_published_version(kb):
    from app.services.kb import service

    instance = KBInstance(name="Export KB", slug="export-kb", database_name="db_export_kb")
    kb.add(instance)
    kb.commit()
    kb.refresh(instance)
    service.bootstrap_ontology(kb, instance, preset="core")

    payload = service.export_ontology_ttl(kb, instance)

    assert payload["filename"] == "export-kb-ontology-v1.ttl"
    assert payload["version"] == 1
    assert "Metamorph ontology export — Export KB" in payload["content"]
    report = onto.validate_ttl(payload["content"])
    assert report["valid"] is True, report["errors"]
    assert report["summary"]["name"] == "Metamorph Core Knowledge Ontology"
