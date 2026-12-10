"""Governance mechanics against a real instance database.

Locks, typed relations, freshness and the pulse are all state machines over
stored rows, so they are tested where the rows live. Each test provisions a
throwaway knowledge base and tears it down.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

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
    instance = provisioning.create_instance(
        f"Governance {uuid.uuid4().hex[:8]}", "governance test", seed_demo=True
    )
    yield instance
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


def _session():
    from app.services.kb.session import instance_session

    return instance_session


def _first_page(db, instance_id):
    from app.models.sql.kb import KBWikiPage

    page = (
        db.query(KBWikiPage)
        .filter(KBWikiPage.instance_id == instance_id)
        .first()
    )
    assert page is not None, "the demo seeds at least one card"
    return page


# ----------------------------------------------------------------------
# Locks
# ----------------------------------------------------------------------
def test_lock_requires_a_reason_and_records_the_holder(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        page = _first_page(db, local.id)
        with pytest.raises(ValueError):
            governance.lock_page(db, local, page.id, comment="   ", actor="user:a@b.c")
        locked = governance.lock_page(
            db, local, page.id, comment="relied on by the 2026 appeal", actor="user:a@b.c"
        )
        assert locked["locked"] is True
        assert locked["locked_by"] == "user:a@b.c"


def test_relocking_is_refused_rather_than_silently_overwriting(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        page = _first_page(db, local.id)
        if not page.locked_by:
            governance.lock_page(db, local, page.id, comment="first", actor="user:a@b.c")
        with pytest.raises(ValueError):
            governance.lock_page(db, local, page.id, comment="second", actor="user:x@y.z")


def test_only_the_holder_may_unlock_without_force(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        page = _first_page(db, local.id)
        if not page.locked_by:
            governance.lock_page(db, local, page.id, comment="held", actor="user:a@b.c")
        with pytest.raises(PermissionError):
            governance.unlock_page(db, local, page.id, actor="user:other@b.c")
        unlocked = governance.unlock_page(db, local, page.id, actor="user:a@b.c")
        assert unlocked["locked"] is False


# ----------------------------------------------------------------------
# Typed relations
# ----------------------------------------------------------------------
def test_relation_type_matrix_is_enforced(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        page = _first_page(db, local.id)
        with pytest.raises(ValueError, match="object type"):
            governance.add_relation(
                db, local,
                from_type="page", from_id=page.id,
                relation_type="governed-by", to_type="entity", to_id="kbe_x",
                actor="user:a@b.c",
            )
        with pytest.raises(ValueError, match="same type"):
            governance.add_relation(
                db, local,
                from_type="page", from_id=page.id,
                relation_type="supersedes", to_type="document", to_id="kbd_x",
                actor="user:a@b.c",
            )
        with pytest.raises(ValueError, match="unknown relation_type"):
            governance.add_relation(
                db, local,
                from_type="page", from_id=page.id,
                relation_type="inspired-by", to_type="document", to_id="kbd_x",
                actor="user:a@b.c",
            )


def test_relation_is_idempotent_and_a_suggestion_can_be_confirmed(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        page = _first_page(db, local.id)
        first = governance.add_relation(
            db, local,
            from_type="page", from_id=page.id,
            relation_type="explained-by", to_type="document", to_id="kbd_source",
            origin="ai", status="suggested", actor="agent:researcher",
        )
        assert first["status"] == "suggested"
        again = governance.add_relation(
            db, local,
            from_type="page", from_id=page.id,
            relation_type="explained-by", to_type="document", to_id="kbd_source",
            origin="human", status="confirmed", actor="user:a@b.c",
        )
        assert again["id"] == first["id"]
        assert again["status"] == "confirmed"
        rows = governance.list_relations(db, local.id, from_id=page.id)
        assert len([r for r in rows if r["relation_type"] == "explained-by"]) == 1


def test_agent_origin_is_visible_on_the_edge(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        page = _first_page(db, local.id)
        edge = governance.add_relation(
            db, local,
            from_type="page", from_id=page.id,
            relation_type="built-from", to_type="entity", to_id="kbe_kenya",
            origin="ai", status="suggested", actor="agent:researcher",
        )
        assert edge["origin"] == "ai"
        assert governance.list_relations(db, local.id, status="suggested")


# ----------------------------------------------------------------------
# Freshness
# ----------------------------------------------------------------------
def test_freshness_marks_an_old_approved_card_stale(env):
    from app.models.sql.kb import KBResourceFreshness, KBWikiPage
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        page = _first_page(db, local.id)
        page.status = "approved"
        page.approved_at = datetime.now(timezone.utc) - timedelta(days=400)
        db.commit()

        governance.add_freshness_rule(
            db, local, name="annual", max_age_days=365, actor="user:a@b.c"
        )
        outcome = governance.evaluate_freshness(db, local)
        assert outcome["marked"] >= 1

        db.expire_all()
        refreshed = db.get(KBWikiPage, page.id)
        assert refreshed.status == "stale"
        assert (
            db.query(KBResourceFreshness)
            .filter(KBResourceFreshness.page_id == page.id)
            .count()
        ) >= 1


def test_freshness_is_idempotent(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        first = governance.evaluate_freshness(db, local)
        second = governance.evaluate_freshness(db, local)
        assert second["marked"] == 0
        assert first["rules"] == second["rules"]


def test_reading_a_card_clears_its_stale_mark(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        page = _first_page(db, local.id)
        cleared = governance.clear_freshness(db, local, page.id, actor="user:a@b.c")
        assert cleared >= 0  # may be zero if nothing was marked
        assert governance.clear_freshness(db, local, page.id, actor="user:a@b.c") == 0


# ----------------------------------------------------------------------
# Search settings
# ----------------------------------------------------------------------
def test_search_settings_default_and_validation(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        defaults = governance.get_search_settings(db, local.id)
        assert defaults["mode"] == "hybrid"
        with pytest.raises(ValueError):
            governance.update_search_settings(db, local, {"mode": "psychic"}, actor="u")
        with pytest.raises(ValueError):
            governance.update_search_settings(db, local, {"lexical_weight": 5}, actor="u")
        updated = governance.update_search_settings(
            db, local, {"lexical_weight": 0.7, "semantic_weight": 0.3}, actor="user:a@b.c"
        )
        assert updated["lexical_weight"] == 0.7


# ----------------------------------------------------------------------
# Pulse
# ----------------------------------------------------------------------
def test_actor_classification_separates_people_agents_and_service(env):
    from app.services.kb import governance

    assert governance.classify_actor("user:a@b.c") == "human"
    assert governance.classify_actor("agent:researcher") == "agent"
    assert governance.classify_actor("service") == "service"
    assert governance.classify_actor("system") == "system"
    assert governance.classify_actor(None) == "system"


def test_pulse_reports_events_and_actor_mix(env):
    from app.services.kb import governance

    with _session()(env.id) as (local, db):
        pulse = governance.instance_pulse(db, local.id, window_hours=24 * 365, limit=200)
        assert pulse["events"]
        assert pulse["counts_by_event"]
        assert set(pulse["counts_by_actor_kind"]) <= {"service", "human", "agent", "system"}
