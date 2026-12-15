"""Blank knowledge bases, uploaded ontologies, and validating them.

A curator can now start a knowledge base three ways: the core starter preset,
the UNHCR preset, a completely blank instance, or their own Turtle ontology.
Choosing blank must produce a genuinely empty ontology (no types, no card
templates) rather than silently falling back to a preset; uploading a file must
be validated before anything is created, and a broken file must be refused with
the reasons rather than imported partially.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.sql.kb import KBInstance
from app.services.kb import ontology as onto

SMALL_TTL = """\
@prefix : <https://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

<https://example.org/onto> a owl:Ontology ;
  rdfs:label "Example Ontology" ;
  rdfs:comment "Small test ontology." .

:Agent a owl:Class ;
  rdfs:label "Agent" ;
  rdfs:comment "Something that acts." .

:Country a owl:Class ;
  rdfs:subClassOf :Agent ;
  rdfs:label "Country" ;
  rdfs:comment "A country." .

:population a owl:DatatypeProperty ;
  rdfs:domain :Country ;
  rdfs:range xsd:integer ;
  rdfs:label "Population" .

:locatedIn a owl:ObjectProperty ;
  rdfs:domain :Country ;
  rdfs:range :Country ;
  rdfs:label "located in" .
"""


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


def _instance(db, slug="kb"):
    instance = KBInstance(name="KB", slug=slug, database_name=f"db_{slug}")
    db.add(instance)
    db.commit()
    db.refresh(instance)
    return instance


# ----------------------------------------------------------------------
# Validating an uploaded Turtle ontology
# ----------------------------------------------------------------------
def test_the_shipped_core_ontology_passes_validation():
    report = onto.validate_ttl(onto.CORE_ONTOLOGY_PATH.read_text(encoding="utf-8"))

    assert report["valid"] is True
    assert report["errors"] == []
    assert report["stats"]["entity_types"] == 24
    assert report["summary"]["name"] == "Metamorph Core Knowledge Ontology"
    assert report["document"]["entity_types"]
    # What the creation dialog offers to generate templates for.
    assert "Country" in report["template_types"]
    assert "Agent" not in report["template_types"]  # abstract grouping class


def test_a_named_prefix_ontology_is_understood():
    """Protégé exports commonly use a named prefix instead of the default `:`."""
    ttl = """\
@prefix ex: <https://example.org/onto#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

ex:Thing a owl:Class ;
  rdfs:label "Thing" ;
  rdfs:comment "A thing." .

ex:Other rdf:type owl:Class ;
  rdfs:label "Other" ;
  rdfs:comment "Another thing." .
"""
    report = onto.validate_ttl(ttl)

    assert report["valid"] is True, report["errors"]
    names = {t["name"] for t in report["document"]["entity_types"]}
    assert names == {"Thing", "Other"}


def test_rdf_type_is_equivalent_to_a():
    """:X rdf:type owl:Class is the same statement as :X a owl:Class."""
    ttl = """\
@prefix : <https://example.org/#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

:OnlyClass rdf:type owl:Class ;
  rdfs:label "Only" ;
  rdfs:comment "Still a class." .
"""
    report = onto.validate_ttl(ttl)

    assert report["valid"] is True
    assert [t["name"] for t in report["document"]["entity_types"]] == ["OnlyClass"]


@pytest.mark.parametrize(
    "ttl,needle",
    [
        ("", "empty"),
        ("<rdf:RDF xmlns:rdf='http://www.w3.org/1999/02/22-rdf-syntax-ns#'></rdf:RDF>", "RDF/XML"),
        ('{"entity_types": []}', "JSON"),
        ("@prefix : <http://x#> .\n@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
         ":foo a owl:ObjectProperty .\n", "No owl:Class"),
        (':A a owl:Class .\n:A a owl:Class .\n', "Duplicate"),
        (':A a owl:Class .\n:rel a owl:ObjectProperty ; rdfs:range :Missing .\n', "Missing"),
        (':A a owl:Class ; rdfs:label "unclosed .\n', "string literal"),
    ],
)
def test_broken_files_are_refused_with_a_reason(ttl, needle):
    report = onto.validate_ttl(ttl)

    assert report["valid"] is False
    assert any(needle.lower() in error.lower() for error in report["errors"]), report["errors"]


def test_warnings_do_not_make_a_valid_file_invalid():
    ttl = """\
@prefix : <https://example.org/#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

:Orphan a owl:Class ;
  rdfs:subClassOf :MissingParent ;
  rdfs:label "Orphan" .

:rel a owl:ObjectProperty ;
  rdfs:domain :Orphan ;
  rdfs:label "rel" .
"""
    report = onto.validate_ttl(ttl)

    assert report["valid"] is True, report["errors"]
    warnings = " ".join(report["warnings"]).lower()
    assert "missingparent" in warnings
    assert "no rdfs:comment" in warnings
    assert "no rdfs:range" in warnings


def test_card_types_skip_abstract_grouping_classes():
    document = onto.parse_turtle(SMALL_TTL)
    types = onto.card_types_for_document(document)

    assert "Country" in types
    assert "Agent" not in types  # a parent of Country, so a grouping class


# ----------------------------------------------------------------------
# Presets, blank, and uploaded ontologies on a fresh instance
# ----------------------------------------------------------------------
def test_empty_is_a_known_preset():
    assert onto.PRESET_EMPTY in onto.PRESETS
    assert onto.normalise_preset("empty") == "empty"

    loaded = onto.load_preset("empty")
    assert loaded["ontology"]["entity_types"] == []
    assert loaded["ontology"]["relationships"] == []
    assert loaded["card_types"] == []


def test_bootstrapping_empty_creates_a_genuinely_blank_instance(kb):
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    instance = _instance(kb, "blank")
    service.bootstrap_ontology(kb, instance, preset="empty")

    latest = service.latest_ontology(kb, instance.id)
    assert latest is not None
    assert latest.document["entity_types"] == []
    assert latest.document["preset"] == "empty"
    assert "blank" in (latest.change_summary or "").lower()
    assert kb.query(KBCardTemplate).filter_by(instance_id=instance.id).count() == 0
    assert service.instance_preset(kb, instance) == "empty"


def test_bootstrapping_from_an_uploaded_ontology(kb):
    """An uploaded ontology creates no card templates by default.

    A template is what makes a type card-able, but generating up to two dozen
    generic templates from someone's own ontology is an explicit choice — the
    creation dialog asks, off by default, and Card templates can generate them
    later.
    """
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    instance = _instance(kb, "custom")
    service.bootstrap_ontology(kb, instance, ontology_ttl=SMALL_TTL)

    latest = service.latest_ontology(kb, instance.id)
    assert latest.document["name"] == "Example Ontology"
    assert latest.document["preset"] == "custom"
    assert {t["name"] for t in latest.document["entity_types"]} == {"Agent", "Country"}
    assert service.instance_preset(kb, instance) == "custom"
    assert "no card templates" in (latest.change_summary or "").lower()

    assert kb.query(KBCardTemplate).filter_by(instance_id=instance.id).count() == 0


def test_bootstrapping_from_an_uploaded_ontology_can_generate_templates(kb):
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    instance = _instance(kb, "custom-templates")
    service.bootstrap_ontology(kb, instance, ontology_ttl=SMALL_TTL, generate_templates=True)

    templates = kb.query(KBCardTemplate).filter_by(instance_id=instance.id).all()
    assert {t.entity_type for t in templates} == {"Country"}


def test_bootstrapping_refuses_an_invalid_upload(kb):
    from app.models.sql.kb import KBOntologyVersion
    from app.services.kb import service

    instance = _instance(kb, "bad-upload")
    with pytest.raises(ValueError):
        service.bootstrap_ontology(kb, instance, ontology_ttl="not an ontology")
    assert (
        kb.query(KBOntologyVersion).filter_by(instance_id=instance.id).count() == 0
    )


def test_importing_a_ttl_into_a_blank_instance(kb):
    from app.models.sql.kb import KBCardTemplate, KBOntologyVersion
    from app.services.kb import service

    instance = _instance(kb, "blank-import")
    service.bootstrap_ontology(kb, instance, preset="empty")

    result = service.import_ontology_ttl(kb, instance, SMALL_TTL, filename="own.ttl")

    assert result["ontology_version"] == 2
    assert result["preset"] == "custom"
    assert result["templates"] == 0
    assert result["template_types"] == ["Country"]
    latest = service.latest_ontology(kb, instance.id)
    assert latest.document["name"] == "Example Ontology"
    assert latest.document["preset"] == "custom"
    assert kb.query(KBOntologyVersion).filter_by(instance_id=instance.id).count() == 2
    assert kb.query(KBCardTemplate).filter_by(instance_id=instance.id).count() == 0


def test_importing_a_ttl_can_generate_templates_when_asked(kb):
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    instance = _instance(kb, "blank-import-templates")
    service.bootstrap_ontology(kb, instance, preset="empty")

    result = service.import_ontology_ttl(
        kb, instance, SMALL_TTL, filename="own.ttl", generate_templates=True
    )

    assert result["templates"] == 1
    templates = kb.query(KBCardTemplate).filter_by(instance_id=instance.id).all()
    assert {t.entity_type for t in templates} == {"Country"}


def test_importing_an_invalid_ttl_is_refused_without_a_new_version(kb):
    from app.models.sql.kb import KBOntologyVersion
    from app.services.kb import service

    instance = _instance(kb, "refuse-import")
    service.bootstrap_ontology(kb, instance, preset="empty")
    with pytest.raises(ValueError):
        service.import_ontology_ttl(kb, instance, ":A a owl:ObjectProperty .")
    assert kb.query(KBOntologyVersion).filter_by(instance_id=instance.id).count() == 1


def test_reapplying_without_a_name_does_not_silently_replace_a_custom_ontology(kb):
    from app.services.kb import service

    instance = _instance(kb, "custom-reapply")
    service.bootstrap_ontology(kb, instance, ontology_ttl=SMALL_TTL)
    with pytest.raises(ValueError):
        service.apply_preset(kb, instance)
    # An explicit preset still works.
    result = service.apply_preset(kb, instance, preset="core")
    assert result["preset"] == "core"


# ----------------------------------------------------------------------
# HTTP surface
# ----------------------------------------------------------------------
def test_the_validate_endpoint_reports_errors_and_summary():
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app

    key = (settings.mcp_api_keys or ["changeme"])[0]
    client = TestClient(app)
    headers = {"X-API-Key": key}

    good = client.post(
        "/api/v1/kb/ontology/validate",
        json={"ttl": SMALL_TTL, "filename": "own.ttl"},
        headers=headers,
    )
    assert good.status_code == 200, good.text
    body = good.json()
    assert body["valid"] is True
    assert body["summary"]["name"] == "Example Ontology"
    assert "document" not in body

    bad = client.post(
        "/api/v1/kb/ontology/validate",
        json={"ttl": "@prefix : <http://x#> .\n", "filename": "broken.ttl"},
        headers=headers,
    )
    assert bad.status_code == 200
    assert bad.json()["valid"] is False
    assert bad.json()["errors"]


def test_creating_an_instance_with_an_invalid_ttl_is_a_400():
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app

    key = (settings.mcp_api_keys or ["changeme"])[0]
    client = TestClient(app)
    response = client.post(
        "/api/v1/kb/instances",
        json={"name": "Bad ontology KB", "ontology_ttl": "not turtle at all"},
        headers={"X-API-Key": key},
    )
    # Validation happens before anything is provisioned, so no database is
    # needed for this path to fail cleanly.
    assert response.status_code == 400
    assert "not valid" in response.json()["detail"].lower()
