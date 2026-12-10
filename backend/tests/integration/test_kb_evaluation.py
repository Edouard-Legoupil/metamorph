"""The evaluation harness against a real instance database.

Covers the two rules that make the harness trustworthy: it runs the real
services, and a judge that fails is a run error rather than a zero score.
"""

from __future__ import annotations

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
    os.environ.setdefault("KB_EXTRACTION_MODE", "rules")

    from app.database import init_db
    from app.services.kb import provisioning

    init_db()
    instance = provisioning.create_instance(f"Eval {uuid.uuid4().hex[:6]}", "eval harness")
    yield instance
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


@pytest.fixture(scope="module")
def seeded_docs(env):
    """Two ingested documents whose ids the retrieval cases can expect."""
    from app.services.kb import service
    from app.services.kb.session import instance_session

    ids = {}
    with instance_session(env.id) as (local, db):
        for key, text in {
            "wash": "# WASH Programme\n\nKakuma water supply and sanitation findings. "
                    "The 2024 evaluation found latrine coverage improved.\n",
            "shelter": "# Shelter\n\nDadaab shelter assessment. Emergency shelter kits "
                       "were distributed after flooding.\n",
        }.items():
            doc = service.upsert_candidate(
                db, local, None,
                {
                    "title": f"{key} report",
                    "canonical_url": f"https://example.org/{key}-{uuid.uuid4().hex[:6]}",
                    "content_text": text,
                    "status": "validated",
                },
                actor="test",
            )
            ids[key] = doc.id
        service.ingest_validated(db, local, actor="test")
        service.index_ingested(db, local, actor="test")
    return ids


def test_retrieval_experiment_runs_the_real_search(env, seeded_docs):
    from app.services.kb import evaluation
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        dataset = evaluation.create_dataset(
            db, local,
            name="WASH retrieval",
            capability="retrieval",
            cases=[
                evaluation.CaseIn(
                    query="latrine coverage in Kakuma",
                    expected={"doc_ids": [seeded_docs["wash"]]},
                )
            ],
        )
        experiment = evaluation.create_experiment(
            db, local, dataset_id=dataset["id"], name="baseline", config={"limit": 5}
        )
        run = evaluation.run_experiment(db, local, experiment["id"])

        assert run["status"] == "complete", run
        assert run["summary"]["cases"] == 1
        assert run["summary"]["scored"] == 1
        result = run["results"][0]
        assert result["score"] is not None
        # The correct document was returned by the real hybrid search.
        assert seeded_docs["wash"] in result["verdict"]["returned"]
        assert result["verdict"]["recall"] == 1.0


def test_experiment_refuses_a_dataset_from_another_instance(env):
    from app.services.kb import evaluation, provisioning
    from app.services.kb.session import instance_session

    other = provisioning.create_instance(f"Other {uuid.uuid4().hex[:6]}", "x")
    try:
        with instance_session(other.id) as (local, db):
            dataset = evaluation.create_dataset(
                db, local, name="foreign", capability="retrieval", cases=[]
            )
        with instance_session(env.id) as (local, db):
            with pytest.raises(KeyError):
                evaluation.create_experiment(db, local, dataset_id=dataset["id"], name="x")
    finally:
        provisioning.delete_instance(other.id, hard=True)


def test_empty_dataset_is_a_validation_error(env):
    from app.services.kb import evaluation
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        dataset = evaluation.create_dataset(db, local, name="empty", capability="retrieval")
        experiment = evaluation.create_experiment(
            db, local, dataset_id=dataset["id"], name="x"
        )
        with pytest.raises(ValueError):
            evaluation.run_experiment(db, local, experiment["id"])


def test_a_broken_judge_fails_the_run_and_writes_no_zero_rows(env, seeded_docs, monkeypatch):
    """A judge that cannot parse must not look like bad output."""
    from app.services.kb import evaluation, service
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        page_id = _ensure_card(db, local)
        dataset = evaluation.create_dataset(
            db, local, name="judge", capability="card_section",
            cases=[evaluation.CaseIn(
                query="overview",
                filters={"page_id": page_id, "section_key": "overview"},
                expected={"points": ["water"]},
            )],
        )
        experiment = evaluation.create_experiment(
            db, local, dataset_id=dataset["id"], name="judge-broken",
            config={"judge_model": "stub", "model": "stub"},
        )

        # Force a narrative rendering so the judge is actually asked, then make
        # the judge reply unparseable.
        def _fake_regenerate(db, instance, page_id, section_key, *, force=False, actor="x"):
            from app.models.sql.kb import KBWikiPage

            page = db.get(KBWikiPage, page_id)
            sections = dict(page.sections or {})
            sections[section_key] = {
                "name": "Overview",
                "mode": "narrative",
                "content": "Water coverage reached 80% [1].",
                "source_document_ids": [seeded_docs["wash"]],
            }
            page.sections = sections
            db.commit()

        monkeypatch.setattr(service, "regenerate_section", _fake_regenerate)

        def _bad_judge(prompt, *, config, instance_id):
            raise evaluation.JudgeError("judge reply was not JSON")

        monkeypatch.setattr(evaluation, "_judge", _bad_judge)
        run = evaluation.run_experiment(db, local, experiment["id"])
        assert run["status"] == "failed"
        assert "judge" in (run["error"] or "").lower()
        assert run["results"] == [], "no zero-scored rows may be written"


def _ensure_card(db, instance) -> str:
    """Create (or reuse) one card so a card_section case has something to read."""
    from app.models.sql.kb import KBEntity, KBWikiPage

    page = db.query(KBWikiPage).filter(KBWikiPage.instance_id == instance.id).first()
    if page is not None:
        return page.id
    entity = KBEntity(
        instance_id=instance.id, entity_type="Country", name="Kenya",
        properties={}, provenance={}, status="proposed",
    )
    db.add(entity)
    db.flush()
    page = KBWikiPage(
        instance_id=instance.id, entity_id=entity.id, entity_type="Country",
        title="Field Context Card: Kenya", status="draft",
        sections={"overview": {"name": "Overview", "content": "Kenya hosts refugees."}},
    )
    db.add(page)
    db.commit()
    db.refresh(page)
    return page.id


def test_seed_proposes_draft_cases_from_the_instance(env, seeded_docs):
    from app.services.kb import eval_seed
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        _ensure_card(db, local)
        dataset = eval_seed.seed_dataset(db, local, capability="card_section")
        assert dataset["case_count"] >= 1
        from app.services.kb import evaluation as evaluation_module

        cases = evaluation_module.list_cases(db, local.id, dataset["id"])
        assert cases and all(c["origin"] == "seeded" for c in cases)
        assert all(c["filters"].get("page_id") for c in cases)


def test_usage_accounting_records_and_summarises(env):
    from app.services.kb import usage
    from app.services.kb.session import instance_session

    usage.record(
        instance_id=env.id, operation="narrative", model="qwen3-30b",
        prompt_tokens=1000, completion_tokens=500, status="ok", actor="user:a@b.c",
    )
    usage.record(
        instance_id=env.id, operation="narrative", model="qwen3-30b",
        prompt_tokens=0, completion_tokens=0, status="failed", estimated=False,
    )
    with instance_session(env.id) as (local, db):
        summary = usage.usage_summary(db, local.id, window_hours=24)
    assert summary["calls"] >= 2
    assert summary["failed_calls"] >= 1
    assert summary["prompt_tokens"] >= 1000
    assert any(row["operation"] == "narrative" for row in summary["by_operation"])
    # No prices configured in the test env, so the calls are counted as unpriced
    # rather than silently costing zero.
    assert summary["unpriced_calls"] >= 1


def test_provider_registry_defaults_to_the_environment(env):
    from app.services.kb import providers
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        resolved = providers.resolve(db, local.id, "llm")
    assert resolved["source"] == "environment"
    assert resolved["model"]


def test_a_provider_row_overrides_the_environment(env):
    from app.services.kb import providers
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        providers.add_provider(
            db, local, kind="llm", name="alt", base_url="http://127.0.0.1:9999/v1",
            model="alt-model", api_key_ref="env:LLM_API_KEY",
        )
        resolved = providers.resolve(db, local.id, "llm")
        assert resolved["source"] == "instance"
        assert resolved["model"] == "alt-model"
        assert providers.model_for(env.id, "llm") == "alt-model"


def test_a_provider_key_reference_must_be_an_env_reference(env):
    from app.services.kb import providers
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        with pytest.raises(ValueError, match="env:"):
            providers.add_provider(
                db, local, kind="llm", name="leaky",
                base_url="http://x/v1", model="m", api_key_ref="sk-live-abc123",
            )


def test_an_embedding_dimension_change_is_refused(env):
    from app.services.kb import providers
    from app.services.kb.session import instance_session

    with instance_session(env.id) as (local, db):
        with pytest.raises(ValueError, match="dimensions"):
            providers.add_provider(
                db, local, kind="embedding", name="wide",
                base_url="http://x/v1", model="m", dimensions=1536,
            )
