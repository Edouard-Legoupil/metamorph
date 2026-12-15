"""Exporting and importing a knowledge-card definition as YAML.

The format is YAML because a definition is mostly prose and the authored card
definition in the repository is already YAML. These tests pin the transfer
contract: an exported definition re-imports to the same template, validation is
the same compliance rule a saved template passes, and an invalid import creates
nothing.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import ontology as onto
from app.services.kb import template_io


SAMPLE_TEMPLATE = {
    "entity_type": "Country",
    "card_code": "T-COUNTRY",
    "name": "Country Profile Card",
    "description": "A concise profile of a country.",
    "sections": [
        {
            "key": "overview",
            "name": "Overview",
            "word_limit": 300,
            "instructions": "Summarise the country's identity in two paragraphs and cite evidence.",
            "graph_sources": ["entity properties"],
            "fields": ["iso3", "population"],
            "curation_note": "Check the figures against the latest source.",
            "live": False,
        }
    ],
    "eligibility": {"min_documents": 1, "required_any_properties": ["iso3"]},
}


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
                    "relationships": [],
                },
                {"name": "Region", "label": "Region", "properties": [], "relationships": []},
            ],
            "relationships": [],
            "global_properties": [{"name": "description", "label": "Description"}],
            "concept_schemes": [],
        },
    )
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


# ----------------------------------------------------------------------
# Format and serialisation
# ----------------------------------------------------------------------
def test_a_single_export_is_self_describing_yaml():
    text = template_io.export_template(SAMPLE_TEMPLATE, header="test export")
    assert text.startswith("# test export")
    assert "kind: metamorph.card-template" in text
    assert "apiVersion: metamorph/v1" in text
    # Readable prose, not escaped JSON.
    assert "\\n" not in text
    data = __import__("yaml").safe_load(text)
    assert data["kind"] == "metamorph.card-template"
    assert data["template"]["entity_type"] == "Country"
    assert data["template"]["sections"][0]["key"] == "overview"
    assert data["template"]["eligibility"] == {
        "min_documents": 1,
        "required_any_properties": ["iso3"],
    }


def test_multi_line_instructions_use_a_readable_block_scalar():
    template = {
        **SAMPLE_TEMPLATE,
        "sections": [
            {
                **SAMPLE_TEMPLATE["sections"][0],
                "instructions": "First paragraph of guidance.\n\nSecond paragraph of guidance.",
            }
        ],
    }
    text = template_io.export_template(template)
    assert "instructions: |" in text
    parsed = template_io.parse_template_definition(text)
    assert parsed[0]["sections"][0]["instructions"] == (
        "First paragraph of guidance.\n\nSecond paragraph of guidance."
    )


def test_export_drops_internal_fields():
    text = template_io.export_template(
        {
            **SAMPLE_TEMPLATE,
            "id": "kbt_ignored",
            "instance_id": "kbi_ignored",
            "version": 7,
            "is_default": True,
            "updated_by": "someone",
            "created_at": "2026-01-01",
        }
    )
    data = __import__("yaml").safe_load(text)
    for internal in ("id", "instance_id", "version", "is_default", "updated_by", "created_at"):
        assert internal not in data["template"]


def test_single_and_bundle_roundtrip_exactly():
    yaml_single = template_io.export_template(SAMPLE_TEMPLATE)
    assert template_io.parse_template_definition(yaml_single) == [
        template_io.template_to_definition(SAMPLE_TEMPLATE)
    ]

    templates = [
        SAMPLE_TEMPLATE,
        {
            **SAMPLE_TEMPLATE,
            "card_code": "T-REGION",
            "name": "Region Card",
            "entity_type": "Region",
            "eligibility": {},
            "sections": [
                {
                    "key": "facts",
                    "name": "Facts",
                    "word_limit": 200,
                    "instructions": "List the recorded facts.",
                    "graph_sources": ["entity properties"],
                    "fields": [],
                    "curation_note": "",
                    "live": True,
                }
            ],
        },
    ]
    bundle = template_io.export_templates_bundle(templates)
    assert "kind: metamorph.card-template-list" in bundle
    parsed = template_io.parse_template_definition(bundle)
    assert parsed == [template_io.template_to_definition(t) for t in templates]


def test_a_bare_template_mapping_and_a_yaml_stream_are_accepted():
    bare = (
        "entity_type: Country\n"
        "name: Bare Country Card\n"
        "sections:\n"
        "  - key: overview\n"
        "    name: Overview\n"
        "    word_limit: 250\n"
        "    instructions: Say what is known.\n"
    )
    parsed = template_io.parse_template_definition(bare)
    assert parsed[0]["entity_type"] == "Country"
    assert parsed[0]["sections"][0]["key"] == "overview"
    assert parsed[0]["card_code"] is None

    stream = template_io.export_template(SAMPLE_TEMPLATE) + "\n---\n" + template_io.export_template(
        {**SAMPLE_TEMPLATE, "card_code": "T-2", "name": "Second Card"}
    )
    assert [t["card_code"] for t in template_io.parse_template_definition(stream)] == [
        "T-COUNTRY",
        "T-2",
    ]


@pytest.mark.parametrize(
    "text,needle",
    [
        ("", "empty"),
        ("key: [unclosed", "Not valid YAML"),
        ("kind: something-else\ntemplate: {}", "unknown kind"),
        ("kind: metamorph.card-template\n", "needs a 'template'"),
        ("kind: metamorph.card-template\ntemplate: 'not a mapping'", "must be a mapping"),
        ("kind: metamorph.card-template\ntemplate:\n  entity_type: Country\n  sections: not-a-list", "sections"),
        ("just a string", "top level"),
    ],
)
def test_malformed_files_are_refused_with_a_reason(text, needle):
    with pytest.raises(template_io.TemplateDefinitionError) as excinfo:
        template_io.parse_template_definition(text)
    assert any(needle.lower() in error.lower() for error in excinfo.value.errors), excinfo.value.errors


def test_authored_templates_roundtrip_through_the_format():
    templates = onto.load_authored_templates()
    bundle = template_io.export_templates_bundle(templates)
    parsed = template_io.parse_template_definition(bundle)
    assert [t["card_code"] for t in parsed] == [t["card_code"] for t in templates]
    assert parsed == [template_io.template_to_definition(t) for t in templates]


def test_eligibility_is_checked_against_the_target_ontology():
    document = {
        "entity_types": [
            {
                "name": "Country",
                "properties": [{"name": "iso3"}],
                "relationships": [],
            }
        ],
        "relationships": [],
        "global_properties": [],
    }
    errors, _warnings = template_io.validate_eligibility(
        {
            "entity_type": "Country",
            "eligibility": {
                "min_documents": 1,
                "required_any_properties": ["iso3", "invented"],
                "required_any_relationships": ["linksTo"],
                "required_property": ["iso3"],
            },
        },
        document,
    )
    codes = [issue["code"] for issue in errors]
    assert "unknown-eligibility-name" in codes
    assert "unknown-eligibility-key" in codes


# ----------------------------------------------------------------------
# Service: export and import
# ----------------------------------------------------------------------
def test_import_dry_run_validates_without_writing(kb):
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    db, instance = kb
    yaml_text = template_io.export_template(SAMPLE_TEMPLATE)

    report = service.import_template_definition(
        db, instance, yaml_text, filename="country.yaml", dry_run=True, actor="test"
    )

    assert report["valid"] is True
    assert report["created_count"] == 0
    assert len(report["templates"]) == 1
    preview = report["templates"][0]
    assert preview["name"] == "Country Profile Card"
    assert preview["compliance"]["valid"] is True
    assert db.query(KBCardTemplate).filter_by(instance_id=instance.id).count() == 0


def test_import_creates_the_template_with_sections_and_eligibility(kb):
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    db, instance = kb
    yaml_text = template_io.export_template(SAMPLE_TEMPLATE)

    report = service.import_template_definition(
        db, instance, yaml_text, filename="country.yaml", actor="test"
    )

    assert report["valid"] is True
    assert report["created_count"] == 1
    row = db.query(KBCardTemplate).filter_by(instance_id=instance.id).one()
    assert row.card_code == "T-COUNTRY"
    assert row.name == "Country Profile Card"
    assert row.entity_type == "Country"
    assert row.sections[0]["key"] == "overview"
    assert row.eligibility == {"min_documents": 1, "required_any_properties": ["iso3"]}
    assert row.is_default is False
    assert row.updated_by == "test"
    assert report["created"][0]["id"] == row.id


def test_import_is_all_or_nothing_when_one_template_is_invalid(kb):
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    db, instance = kb
    good = template_io.export_template(SAMPLE_TEMPLATE)
    bad_definition = {
        **SAMPLE_TEMPLATE,
        "card_code": "T-BAD",
        "name": "Bad Card",
        "sections": [
            {
                "key": "overview",
                "name": "Overview",
                "word_limit": 300,
                "instructions": "x",
                "graph_sources": [],
                "fields": ["nonexistentProperty"],
            }
        ],
    }
    bad = template_io.export_template(bad_definition)
    yaml_text = good + "\n---\n" + bad

    report = service.import_template_definition(
        db, instance, yaml_text, dry_run=True, actor="test"
    )
    assert report["valid"] is False
    assert any("nonexistentProperty" in error for error in report["errors"])
    assert db.query(KBCardTemplate).filter_by(instance_id=instance.id).count() == 0

    with pytest.raises(ValueError, match="nonexistentProperty"):
        service.import_template_definition(db, instance, yaml_text, actor="test")
    assert db.query(KBCardTemplate).filter_by(instance_id=instance.id).count() == 0


def test_import_reports_parse_errors_in_dry_run_and_refuses_on_create(kb):
    from app.services.kb import service

    db, instance = kb
    report = service.import_template_definition(
        db, instance, "not: a card definition", dry_run=True
    )
    assert report["valid"] is False
    assert report["errors"]

    with pytest.raises(ValueError):
        service.import_template_definition(db, instance, "not: a card definition")


def test_export_service_single_and_bundle(kb):
    from app.services.kb import service

    db, instance = kb
    service.import_template_definition(
        db, instance, template_io.export_template(SAMPLE_TEMPLATE), actor="test"
    )
    row = service.list_templates(db, instance.id)[0]

    single = service.export_template_definition(db, instance, template_id=row["id"])
    assert single["filename"] == "kb-t-country-template.yaml"
    assert "kind: metamorph.card-template" in single["content"]
    assert "Country Profile Card" in single["content"]

    bundle = service.export_template_definition(db, instance)
    assert bundle["filename"] == "kb-card-templates.yaml"
    assert bundle["count"] == 1
    assert "kind: metamorph.card-template-list" in bundle["content"]

    with pytest.raises(KeyError):
        service.export_template_definition(db, instance, template_id="kbt_missing")
