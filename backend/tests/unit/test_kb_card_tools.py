"""Card history and discussion, exercised against a real instance database.

These need PostgreSQL, so they skip when it is unreachable rather than failing a
checkout without one. They cover the behaviours that make the history trustworthy:
every mutation is recorded, a revert does not rewrite the past, and a comment
cannot be anchored to a section that does not exist.
"""

import uuid

import pytest

from app.services.kb import provisioning, service
from app.services.kb.session import instance_session


def _database_available() -> bool:
    try:
        from sqlalchemy import text

        from app.database import engine

        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _database_available(), reason="PostgreSQL not reachable")


@pytest.fixture()
def seeded():
    """A throwaway instance with one seeded card, deleted afterwards."""
    name = f"History Test {uuid.uuid4().hex[:6]}"
    instance = provisioning.create_instance(name, seed_demo=True, actor="test")
    try:
        yield instance.id
    finally:
        try:
            provisioning.delete_instance(instance.id, hard=True)
        except Exception:
            pass


def test_creation_records_a_revision(seeded):
    with instance_session(seeded) as (instance, db):
        page = next(p for p in service.list_pages(db, instance.id) if p["entity_type"] == "Country")
        revisions = service.list_revisions(db, instance, page["id"])
        assert revisions, "a new card must have a starting revision"
        assert revisions[0]["change_type"] == "created"


def test_manual_edit_appends_a_version(seeded):
    with instance_session(seeded) as (instance, db):
        page = next(p for p in service.list_pages(db, instance.id) if p["entity_type"] == "Country")
        key = list(page["sections"].keys())[0]
        before = service.list_revisions(db, instance, page["id"])[0]["version"]

        service.edit_page_section(db, instance, page["id"], key, "Edited by a curator.", actor="alice")

        revisions = service.list_revisions(db, instance, page["id"])
        assert revisions[0]["version"] == before + 1
        assert revisions[0]["change_type"] == "section_edited"
        assert key in revisions[0]["changed_sections"]


def test_restore_appends_rather_than_rewinding(seeded):
    with instance_session(seeded) as (instance, db):
        page = next(p for p in service.list_pages(db, instance.id) if p["entity_type"] == "Country")
        key = list(page["sections"].keys())[0]
        service.edit_page_section(db, instance, page["id"], key, "Version two text.", actor="alice")
        edited_version = service.list_revisions(db, instance, page["id"])[0]["version"]
        service.edit_page_section(db, instance, page["id"], key, "Version three text.", actor="bob")

        restored = service.restore_revision(db, instance, page["id"], edited_version, actor="carol")

        assert restored["version"] == edited_version + 2, "restore must not reuse a version number"
        assert restored["sections"][key]["content"] == "Version two text."
        # The replaced state is still in the history.
        versions = {row["version"] for row in service.list_revisions(db, instance, page["id"])}
        assert edited_version + 1 in versions


def test_comment_is_anchored_and_resolvable(seeded):
    with instance_session(seeded) as (instance, db):
        page = next(p for p in service.list_pages(db, instance.id) if p["entity_type"] == "Country")
        key = list(page["sections"].keys())[0]

        issue = service.add_comment(
            db, instance, page["id"], "Two sources disagree here.", section_key=key, kind="issue", actor="alice"
        )
        assert issue["section_key"] == key
        assert issue["resolved"] is False

        service.set_comment_resolved(db, instance, page["id"], issue["id"], True, actor="bob")
        assert service.list_comments(db, instance, page["id"], include_resolved=False) == []
        assert len(service.list_comments(db, instance, page["id"], include_resolved=True)) == 1


def test_comment_rejects_unknown_section(seeded):
    with instance_session(seeded) as (instance, db):
        page = next(p for p in service.list_pages(db, instance.id) if p["entity_type"] == "Country")
        with pytest.raises(ValueError):
            service.add_comment(db, instance, page["id"], "orphan", section_key="does-not-exist")


def test_backfill_is_idempotent(seeded):
    with instance_session(seeded) as (instance, db):
        # Every seeded card already has a revision from creation.
        assert service.backfill_baseline_revisions(db, instance.id) == 0
