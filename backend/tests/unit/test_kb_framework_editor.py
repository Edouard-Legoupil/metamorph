"""Editing, versioning, export and import of strategic frameworks.

The Frameworks panel can now edit a draft, clone a published version into a new
draft, export a framework definition as JSON/YAML and import one back. These
tests pin the service contract behind those actions: draft-only mutability,
parent/cycle validation, cascade deletion, and a code-keyed round-trip that
does not leak database identifiers.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import frameworks


@pytest.fixture()
def kb(tmp_path):
    from app.models.sql.kb import KBBase, KBInstance

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="Test KB", slug="test-kb", database_name="test_kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


SPECS = [
    frameworks.ComponentSpec("O1", "Protection", "Persons of concern access protection", level=1),
    frameworks.ComponentSpec("O1.1", "Asylum access", "Access to asylum procedures", level=2, parent_code="O1"),
    frameworks.ComponentSpec("O1.2", "Birth registration", "Legal identity", level=2, parent_code="O1"),
    frameworks.ComponentSpec("O2", "Solutions", "Durable solutions", level=1),
]

LINKS = [("O1.1", "O2", "contributes")]


def _draft(db, instance, name="GCM Objectives", slug=None):
    created = frameworks.create_framework(db, instance, name=name, slug=slug)
    frameworks.add_components(db, instance, created["id"], SPECS, links=LINKS)
    return frameworks.get_framework(db, instance.id, created["id"])


def _published(db, instance, name="GCM Objectives", slug=None):
    draft = _draft(db, instance, name=name, slug=slug)
    frameworks.publish(db, instance, draft["id"])
    return frameworks.get_framework(db, instance.id, draft["id"])


def _component(detail, code):
    return next(item for item in detail["components"] if item["code"] == code)


# ----------------------------------------------------------------------
# Editing metadata
# ----------------------------------------------------------------------
def test_update_framework_edits_a_draft(kb):
    db, instance = kb
    draft = _draft(db, instance)
    updated = frameworks.update_framework(
        db,
        instance,
        draft["id"],
        name="Updated GCM",
        description="New description",
        source_url="https://example.org/gcm",
        settings={"scale": "0-3"},
    )
    assert updated["name"] == "Updated GCM"
    assert updated["description"] == "New description"
    assert updated["source_url"] == "https://example.org/gcm"
    assert updated["settings"] == {"scale": "0-3"}
    assert updated["version"] == 1


def test_update_framework_refuses_a_published_version(kb):
    db, instance = kb
    published = _published(db, instance)
    with pytest.raises(ValueError, match="create a new version"):
        frameworks.update_framework(db, instance, published["id"], name="Cannot change")


def test_update_framework_rejects_an_empty_name(kb):
    db, instance = kb
    draft = _draft(db, instance)
    with pytest.raises(ValueError, match="cannot be empty"):
        frameworks.update_framework(db, instance, draft["id"], name="   ")


# ----------------------------------------------------------------------
# Versioning
# ----------------------------------------------------------------------
def test_clone_published_copies_components_parents_and_links(kb):
    db, instance = kb
    published = _published(db, instance)
    cloned = frameworks.clone_as_new_version(db, instance, published["id"])

    assert cloned["cloned"] is True
    assert cloned["version"] == 2
    assert cloned["status"] == "draft"
    assert cloned["id"] != published["id"]

    by_code = {item["code"]: item for item in cloned["components"]}
    assert set(by_code) == {"O1", "O1.1", "O1.2", "O2"}
    assert by_code["O1.1"]["parent_id"] == by_code["O1"]["id"]
    assert by_code["O1.2"]["parent_id"] == by_code["O1"]["id"]
    assert by_code["O2"]["parent_id"] is None
    # Parents are copied, not shared with the published version.
    assert by_code["O1"]["id"] != _component(published, "O1")["id"]

    exported = frameworks.export_framework(db, instance.id, cloned["id"])
    assert exported["links"] == [
        {"from_code": "O1.1", "to_code": "O2", "link_type": "contributes"}
    ]


def test_clone_returns_the_existing_draft_instead_of_piling_versions(kb):
    db, instance = kb
    published = _published(db, instance)
    first = frameworks.clone_as_new_version(db, instance, published["id"])
    second = frameworks.clone_as_new_version(db, instance, published["id"])
    assert second["id"] == first["id"]
    assert second["cloned"] is False


def test_clone_of_a_draft_is_a_no_op(kb):
    db, instance = kb
    draft = _draft(db, instance)
    result = frameworks.clone_as_new_version(db, instance, draft["id"])
    assert result["id"] == draft["id"]
    assert result["cloned"] is False


def test_the_cloned_draft_is_editable_and_publishable(kb):
    db, instance = kb
    published = _published(db, instance)
    cloned = frameworks.clone_as_new_version(db, instance, published["id"])
    target = _component(cloned, "O1.1")
    frameworks.update_component(db, instance, cloned["id"], target["id"], title="Access to asylum")
    frameworks.publish(db, instance, cloned["id"])

    old = frameworks.get_framework(db, instance.id, published["id"])
    new = frameworks.get_framework(db, instance.id, cloned["id"])
    assert _component(old, "O1.1")["title"] == "Asylum access"
    assert _component(new, "O1.1")["title"] == "Access to asylum"


# ----------------------------------------------------------------------
# Editing components
# ----------------------------------------------------------------------
def test_update_component_edits_fields_on_a_draft(kb):
    db, instance = kb
    draft = _draft(db, instance)
    target = _component(draft, "O1.2")
    updated = frameworks.update_component(
        db,
        instance,
        draft["id"],
        target["id"],
        code="O1.3",
        title="Identity documents",
        description="Civil registration",
        level=2,
        parent_code="O1",
    )
    assert updated["code"] == "O1.3"
    assert updated["title"] == "Identity documents"
    assert updated["description"] == "Civil registration"
    assert updated["parent_id"] == _component(draft, "O1")["id"]


def test_update_component_rejects_a_duplicate_code(kb):
    db, instance = kb
    draft = _draft(db, instance)
    target = _component(draft, "O1.2")
    with pytest.raises(ValueError, match="already exists"):
        frameworks.update_component(db, instance, draft["id"], target["id"], code="o1.1")


def test_update_component_rejects_an_unknown_parent_and_self_parent(kb):
    db, instance = kb
    draft = _draft(db, instance)
    target = _component(draft, "O1.2")
    with pytest.raises(ValueError, match="parent component"):
        frameworks.update_component(db, instance, draft["id"], target["id"], parent_code="NOPE")
    with pytest.raises(ValueError, match="own parent"):
        frameworks.update_component(db, instance, draft["id"], target["id"], parent_code="O1.2")


def test_update_component_rejects_a_parent_cycle(kb):
    db, instance = kb
    draft = _draft(db, instance)
    parent = _component(draft, "O1")
    # O1 -> O1.1 is an existing parent link; making O1 a child of O1.1 is a cycle.
    with pytest.raises(ValueError, match="cycle"):
        frameworks.update_component(db, instance, draft["id"], parent["id"], parent_code="O1.1")


def test_update_component_can_clear_a_parent(kb):
    db, instance = kb
    draft = _draft(db, instance)
    target = _component(draft, "O1.1")
    updated = frameworks.update_component(
        db, instance, draft["id"], target["id"], clear_parent=True, level=1
    )
    assert updated["parent_id"] is None
    assert updated["level"] == 1


def test_update_component_refuses_a_published_version(kb):
    db, instance = kb
    published = _published(db, instance)
    target = _component(published, "O1.1")
    with pytest.raises(ValueError, match="create a new version"):
        frameworks.update_component(db, instance, published["id"], target["id"], title="No")


# ----------------------------------------------------------------------
# Deleting components
# ----------------------------------------------------------------------
def test_delete_component_removes_descendants_and_links(kb):
    db, instance = kb
    draft = _draft(db, instance)
    parent = _component(draft, "O1")
    result = frameworks.delete_component(db, instance, draft["id"], parent["id"])
    assert result["deleted"] == 3  # O1, O1.1, O1.2

    detail = frameworks.get_framework(db, instance.id, draft["id"])
    assert [item["code"] for item in detail["components"]] == ["O2"]
    exported = frameworks.export_framework(db, instance.id, draft["id"])
    assert exported["links"] == []


def test_delete_component_refuses_a_published_version(kb):
    db, instance = kb
    published = _published(db, instance)
    target = _component(published, "O1.2")
    with pytest.raises(ValueError, match="create a new version"):
        frameworks.delete_component(db, instance, published["id"], target["id"])


# ----------------------------------------------------------------------
# Export / import round-trip
# ----------------------------------------------------------------------
def test_export_is_portable_and_keyed_by_code(kb):
    db, instance = kb
    published = _published(db, instance)
    exported = frameworks.export_framework(db, instance.id, published["id"])

    assert exported["format"] == "metamorph.framework/v1"
    assert exported["slug"] == "gcm-objectives"
    assert exported["version"] == 1
    assert exported["status"] == "published"
    assert [item["code"] for item in exported["components"]] == ["O1", "O2", "O1.1", "O1.2"]
    child = next(item for item in exported["components"] if item["code"] == "O1.1")
    assert child["parent_code"] == "O1"
    assert "id" not in child
    assert "framework_id" not in child
    assert exported["links"] == [
        {"from_code": "O1.1", "to_code": "O2", "link_type": "contributes"}
    ]


def test_import_definition_round_trips_into_a_new_draft_version(kb):
    db, instance = kb
    published = _published(db, instance)
    exported = frameworks.export_framework(db, instance.id, published["id"])

    imported = frameworks.import_framework_definition(db, instance, exported)
    assert imported["imported"] is True
    assert imported["draft"] is True
    assert imported["slug"] == "gcm-objectives"
    assert imported["version"] == 2
    assert imported["status"] == "draft"
    by_code = {item["code"]: item for item in imported["components"]}
    assert by_code["O1.1"]["parent_id"] == by_code["O1"]["id"]

    assert frameworks.export_framework(db, instance.id, imported["id"])["links"] == exported["links"]


def test_import_definition_can_publish_immediately(kb):
    db, instance = kb
    exported = frameworks.export_framework(db, instance.id, _published(db, instance)["id"])
    imported = frameworks.import_framework_definition(
        db, instance, exported, name="Imported GCM", slug="imported-gcm", publish_now=True
    )
    assert imported["status"] == "published"
    assert imported["name"] == "Imported GCM"
    assert imported["slug"] == "imported-gcm"


def test_import_definition_rejects_malformed_definitions(kb):
    db, instance = kb
    with pytest.raises(ValueError, match="no components"):
        frameworks.import_framework_definition(db, instance, {"name": "Empty", "components": []})
    with pytest.raises(ValueError, match="no name"):
        frameworks.import_framework_definition(db, instance, {"components": [{"code": "A"}]})
    with pytest.raises(ValueError, match="no codes"):
        frameworks.import_framework_definition(
            db, instance, {"name": "Bad", "components": [{"title": "no code"}]}
        )


def test_two_frameworks_coexist_independently(kb):
    db, instance = kb
    first = _published(db, instance, name="GCM Objectives")
    second = _published(db, instance, name="Results Framework")
    listed = frameworks.list_frameworks(db, instance.id)
    assert {item["id"] for item in listed} == {first["id"], second["id"]}
    exported = frameworks.export_framework(db, instance.id, second["id"])
    assert exported["slug"] == "results-framework"
    assert [item["code"] for item in exported["components"]] == ["O1", "O2", "O1.1", "O1.2"]
