"""Creating a knowledge base with a preset, and switching it afterwards.

The behaviour that matters is that the *default* is a working vocabulary, and
that the templates which come with a preset belong to the ontology they were
written for. Attaching the UNHCR six cards to a core ontology would produce cards
the compliance checker rejects on first edit — a template naming an entity type
the instance does not have.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.sql.kb import KBInstance


@pytest.fixture()
def kb(tmp_path, monkeypatch):
    from app.models.sql.kb import KBBase

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()

    # `_mirror_version` writes the ontology version to the *control* database.
    # That is right in production, where the control database is the same server,
    # but it would make this a test that silently needs PostgreSQL — the same
    # hidden dependency that once made the suite fail on a fresh database. The
    # mirror is a convenience copy; these tests are about the instance side.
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


def test_a_new_instance_defaults_to_the_core_preset(kb):
    from app.services.kb import ontology, service

    instance = _instance(kb)
    service.bootstrap_ontology(kb, instance)

    latest = service.latest_ontology(kb, instance.id)
    assert latest is not None
    assert latest.document["name"] == "Metamorph Core Knowledge Ontology"
    assert "core" in latest.change_summary.lower()
    assert instance.ontology_version == 1
    assert ontology.PRESET_CORE in (latest.change_summary or "")


def test_the_default_preset_produces_card_templates(kb):
    """A type with no template is a card the suggestion engine can never
    propose, so a preset that seeds no templates is a preset that produces an
    empty wiki."""
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import ontology, service

    instance = _instance(kb)
    service.bootstrap_ontology(kb, instance)

    templates = kb.query(KBCardTemplate).filter_by(instance_id=instance.id).all()
    assert len(templates) == len(ontology.CORE_CARD_TYPES)
    types = {t.entity_type for t in templates}
    assert types == set(ontology.CORE_CARD_TYPES)


def test_every_generated_template_names_a_real_entity_type(kb):
    from app.services.kb import service

    instance = _instance(kb)
    service.bootstrap_ontology(kb, instance)
    document = service.latest_ontology(kb, instance.id).document
    names = {t["name"] for t in document["entity_types"]}

    for template in kb.query(__import__("app.models.sql.kb", fromlist=["KBCardTemplate"]).KBCardTemplate).all():
        assert template.entity_type in names


def test_the_unhcr_preset_installs_its_own_six_templates(kb):
    from app.models.sql.kb import KBCardTemplate
    from app.services.kb import service

    instance = _instance(kb, "unhcr")
    service.bootstrap_ontology(kb, instance, preset="unhcr")

    latest = service.latest_ontology(kb, instance.id)
    assert "UNHCR Knowledge Ontology" in latest.document["name"]
    codes = {t.card_code for t in kb.query(KBCardTemplate).filter_by(instance_id=instance.id)}
    assert codes == {"KC-1", "KC-2", "KC-3", "KC-4", "KC-5", "KC-6"}


def test_an_unknown_preset_creates_core_rather_than_failing(kb):
    from app.services.kb import service

    instance = _instance(kb, "typo")
    service.bootstrap_ontology(kb, instance, preset="agressive")  # not a preset

    assert "Core" in service.latest_ontology(kb, instance.id).document["name"]


def test_switching_preset_publishes_a_new_version(kb):
    from app.services.kb import service

    instance = _instance(kb)
    service.bootstrap_ontology(kb, instance)
    result = service.apply_preset(kb, instance, preset="unhcr")

    assert result["preset"] == "unhcr"
    assert result["ontology_version"] == 2
    assert "UNHCR" in service.latest_ontology(kb, instance.id).document["name"]
    assert instance.ontology_version == 2


def test_the_preset_is_recorded_in_the_document_not_inferred_from_a_name(kb):
    """Regression: a duplicate whose summary said "Copied from UNHCR …" reported
    the UNHCR preset while holding a core ontology, because the check matched the
    word UNHCR in a name rather than a preset label."""
    from app.services.kb import service

    instance = _instance(kb, "named")
    service.bootstrap_ontology(kb, instance, preset="core")
    latest = service.latest_ontology(kb, instance.id)
    assert latest.document.get("preset") == "core"

    # Even if the summary mentions UNHCR, the document decides.
    latest.change_summary = "Copied from UNHCR Humanitarian Knowledge Base."
    kb.commit()
    assert service.instance_preset(kb, instance) == "core"


def test_a_version_written_before_presets_were_labelled_is_recognised(kb):
    """Older instances have no preset key; their vocabulary still decides."""
    from app.models.sql.kb import KBOntologyVersion
    from app.services.kb import service

    instance = _instance(kb, "legacy")
    kb.add(
        KBOntologyVersion(
            instance_id=instance.id,
            version=1,
            status="published",
            document={
                "entity_types": [{"name": "InterventionType"}, {"name": "Country"}],
                "relationships": [],
            },
            change_summary="UNHCR Knowledge Ontology preset seeded with the instance.",
        )
    )
    instance.ontology_version = 1
    kb.commit()
    assert service.instance_preset(kb, instance) == "unhcr"


def test_reapplying_without_a_name_keeps_the_instance_own_preset(kb):
    """`re-apply preset` on a core instance must not quietly install the UNHCR
    taxonomy just because that is what the code used to default to."""
    from app.services.kb import service

    instance = _instance(kb)
    service.bootstrap_ontology(kb, instance)  # core
    first = service.apply_preset(kb, instance)

    assert first["preset"] == "core"
    assert "Core" in service.latest_ontology(kb, instance.id).document["name"]


def test_applying_a_preset_twice_keeps_advancing_the_version(kb):
    from app.services.kb import service

    instance = _instance(kb)
    service.bootstrap_ontology(kb, instance)
    service.apply_preset(kb, instance, preset="core")
    second = service.apply_preset(kb, instance, preset="core")
    assert second["ontology_version"] == 3


def test_bootstrap_is_idempotent(kb):
    from app.models.sql.kb import KBOntologyVersion
    from app.services.kb import service

    instance = _instance(kb)
    service.bootstrap_ontology(kb, instance)
    service.bootstrap_ontology(kb, instance)
    assert kb.query(KBOntologyVersion).filter_by(instance_id=instance.id).count() == 1


def test_the_core_document_can_be_saved_back_through_the_editor(kb):
    """A preset the editor would refuse is a preset a curator cannot maintain."""
    from app.services.kb import service

    instance = _instance(kb)
    service.bootstrap_ontology(kb, instance)
    document = service.latest_ontology(kb, instance.id).document

    saved = service.save_ontology(
        kb, instance, document, change_summary="Round-trip check", actor="test"
    )
    assert saved["version"] == 2
