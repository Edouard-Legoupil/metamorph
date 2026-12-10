"""Word export and result ratings, against a real instance database.

The export rules are the curation invariant moved into a document: an unapproved
card is excluded by default, and an unresolved citation is listed rather than
dropped.
"""

from __future__ import annotations

import io
import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def env():
    if not BASE_URL:
        pytest.skip("KB_TEST_DATABASE_URL not set")
    os.environ["DATABASE_URL"] = BASE_URL
    os.environ.setdefault("KB_INSTANCES_DIR", "/tmp/kb-test-instances")
    os.environ.setdefault("KB_DISCOVERY_SCHEDULER", "off")

    from app.database import init_db
    from app.services.kb import provisioning

    init_db()
    instance = provisioning.create_instance(f"Export {uuid.uuid4().hex[:6]}", "export")
    yield instance
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


def _card(db, instance, *, title, status, entity_type="Country"):
    from app.models.sql.kb import KBEntity, KBWikiPage

    entity = KBEntity(
        instance_id=instance.id, entity_type=entity_type, name=title,
        properties={}, provenance={}, status="proposed",
    )
    db.add(entity)
    db.flush()
    page = KBWikiPage(
        instance_id=instance.id, entity_id=entity.id, entity_type=entity_type,
        title=title, status=status,
        sections={
            "overview": {
                "name": "Overview", "mode": "narrative",
                "content": f"{title} coverage reached 80 percent [1].",
                "citation_map": {
                    "markers": [1], "resolved": [1], "dangling": [], "documents": ["kbd_x"],
                    "pairs": [{"marker": 1, "document_id": "kbd_x",
                               "title": "Kenya evaluation", "url": "https://example.org/kenya",
                               "excerpt": "coverage reached 80 percent"}],
                },
                "citation_check": {"status": "partial", "checked": 1, "flagged": 1},
            }
        },
    )
    db.add(page)
    db.commit()
    db.refresh(page)
    return page


def test_draft_cards_are_excluded_by_default(env):
    from app.services.kb import export
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        _card(db, local, title="Approved card", status="approved")
        _card(db, local, title="Draft card", status="draft")
        plan = export.build_plan(db, local)

    included = [item["title"] for item in plan["included"]]
    excluded = [item["title"] for item in plan["excluded"]]
    assert "Approved card" in included
    assert "Draft card" in excluded


def test_the_override_includes_drafts_and_says_so(env):
    from app.services.kb import export
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        plan = export.build_plan(db, local, include_unverified=True)
    assert plan["include_unverified"] is True
    assert any(item["title"] == "Draft card" for item in plan["included"])


def test_a_flagged_section_is_listed_in_the_plan(env):
    from app.services.kb import export
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        plan = export.build_plan(db, local)
    assert plan["flagged"], "a section with a partial citation check must be reported"
    assert plan["flagged"][0]["verification"] == "partial"


def test_the_document_opens_and_has_the_expected_parts(env):
    from docx import Document

    from app.services.kb import export
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        payload = export.write_document(db, local, title="Test brief")

    assert payload[:2] == b"PK"  # a zip container: a real .docx
    document = Document(io.BytesIO(payload))
    text = "\n".join(p.text for p in document.paragraphs)
    assert "Test brief" in text
    assert "Contents" in text
    assert "References" in text
    assert "Kenya evaluation" in text
    assert "excluded as not approved" in text.lower()


def test_export_is_stable_across_two_runs(env):
    from app.services.kb import export
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        first = export.write_document(db, local)
        second = export.write_document(db, local)
    from docx import Document

    a = Document(io.BytesIO(first))
    b = Document(io.BytesIO(second))
    assert len(a.paragraphs) == len(b.paragraphs)


# ----------------------------------------------------------------------
# Ratings
# ----------------------------------------------------------------------
def test_rating_is_idempotent_per_rater(env):
    from app.services.kb import service
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        service.rate_result(
            db, local, query="water", result_kind="document", result_id="kbd_a",
            rating=3, comment=None, rater="user:a@b.c",
        )
        updated = service.rate_result(
            db, local, query="water", result_kind="document", result_id="kbd_a",
            rating=5, comment="better on re-read", rater="user:a@b.c",
        )
        summary = service.rating_summary(db, local.id)

    assert updated["rating"] == 5
    assert summary["by_kind"]["document"]["count"] == 1


def test_an_out_of_range_rating_is_refused(env):
    from app.services.kb import service
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        with pytest.raises(ValueError):
            service.rate_result(
                db, local, query="q", result_kind="document", result_id="x",
                rating=9, comment=None, rater="user:a@b.c",
            )


def test_two_raters_each_count(env):
    from app.services.kb import service
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        service.rate_result(db, local, query="q2", result_kind="document",
                            result_id="kbd_b", rating=4, comment=None, rater="user:a@b.c")
        service.rate_result(db, local, query="q2", result_kind="document",
                            result_id="kbd_b", rating=2, comment=None, rater="user:c@d.e")
        summary = service.rating_summary(db, local.id)
    assert summary["by_kind"]["document"]["count"] >= 2
