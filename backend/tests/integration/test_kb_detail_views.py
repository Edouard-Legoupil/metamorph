"""The three detail views a curator decides from.

Each one answers a question the UI could not answer before:

* **Ontology** — "what did we actually record under this type, from which
  document, and how sure are we?" Population was a number; a number is not
  evidence.
* **References** — "how many documents does this source cover, and how many of
  them are in the knowledge base?" The list showed a mode and a last-run date,
  which says nothing about yield. It also could not tell a crawled website from
  an uploaded file set, though they carry different settings and no common
  metadata.
* **Suggestions** — "why should I accept this?" The queue offered a one-line
  justification, which is not enough to authorise a change to the knowledge base.

``tests/integration`` because all three read real rows through real queries.
Skipped when ``KB_TEST_DATABASE_URL`` is unset.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.integration

BASE_URL = os.getenv("KB_TEST_DATABASE_URL")


@pytest.fixture()
def instance_env():
    """A fresh instance per test: these tests assert exact counts."""
    if not BASE_URL:
        pytest.skip("KB_TEST_DATABASE_URL not set")

    os.environ["DATABASE_URL"] = BASE_URL
    os.environ.setdefault("KB_INSTANCES_DIR", "/tmp/kb-test-instances")
    os.environ.setdefault("KB_DISCOVERY_SCHEDULER", "off")
    os.environ.setdefault("KB_EXTRACTION_MODE", "rules")

    from app.database import init_db
    from app.services.kb import provisioning
    from app.services.kb.session import instance_session

    init_db()
    name = f"Detail views test {uuid.uuid4().hex[:8]}"
    instance = provisioning.create_instance(name, "integration test instance")
    yield instance, instance_session
    try:
        provisioning.delete_instance(instance.id, hard=True)
    except Exception:
        pass


def _seed_evidence(db, instance):
    """One website, one upload, one document under each, one shared entity."""
    from app.models.sql.kb import KBReferenceSite
    from app.services.kb import service, uploads

    site = service.add_site(
        db,
        instance,
        {"name": "Example reports", "url": "https://example.org/reports"},
        actor="test",
    )
    site_row = db.get(KBReferenceSite, site["id"])
    upload = uploads.upload_site(db, instance, "Field dumps", actor="test")

    shared_text = (
        "## Country: Kenya\n\nKenya is a country in East Africa.\n\n"
        "| Name | ISO3 |\n|---|---|\n| Kenya | KEN |\n"
    )
    web_doc = service.upsert_candidate(
        db,
        instance,
        site_row,
        {
            "title": "Kenya overview",
            "canonical_url": "https://example.org/reports/kenya",
            "content_type": "text/html",
            "content_text": shared_text,
            "status": "ingested",
        },
        actor="test",
    )
    upload_doc = service.upsert_candidate(
        db,
        instance,
        upload,
        {
            "title": "Uganda field note",
            "canonical_url": "upload:field-dumps/uganda.docx",
            "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            # Deliberately different bytes. An identical text would hash the same
            # and be deduplicated into the website's document -- which is correct
            # behaviour, but would leave the upload with no document of its own to
            # count.
            "content_text": "## Country: Uganda\n\nUganda is a country in East Africa.\n",
            "status": "candidate",
        },
        actor="test",
    )
    # Only the ingested document is extracted: extraction refuses a candidate,
    # and the point of the seed is that the upload holds a *candidate* while the
    # website holds something already in the knowledge base.
    # Extraction reads the text and proposes facts; indexing is what writes them
    # into the graph. The ontology panel's entity browser reads the graph, so the
    # seed must run both or the assertion would pass on an empty graph.
    service.extract_document_record(db, instance, web_doc, actor="test")
    service.index_document(db, instance, web_doc, actor="test")
    db.commit()
    return site, upload, web_doc, upload_doc


def test_entity_records_carry_values_sources_and_links(instance_env):
    instance, instance_session = instance_env
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        _seed_evidence(db, local)
        outcome = service.list_entity_records(db, local.id, entity_type="Country")

        assert outcome["total"] >= 1
        kenya = next(e for e in outcome["entities"] if e["name"] == "Kenya")
        assert kenya["entity_type"] == "Country"

        # Property values are normalised to rows, with the source attached: a
        # value without its document cannot be checked.
        iso3 = next(p for p in kenya["properties"] if p["name"] == "iso3")
        assert iso3["values"], kenya["properties"]
        assert iso3["values"][0]["value"] == "KEN"
        assert iso3["values"][0]["source_title"]

        # Documents are resolved to titles, not left as ids.
        assert kenya["documents"], kenya
        assert all(doc["title"] for doc in kenya["documents"])
        assert any(doc["status"] == "ingested" for doc in kenya["documents"])


def test_entity_records_filter_by_name_and_type(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        _seed_evidence(db, local)
        assert service.list_entity_records(db, local.id, entity_type="Country", search="ZZZ")["total"] == 0
        assert service.list_entity_records(db, local.id, entity_type="Nope")["total"] == 0
        found = service.list_entity_records(db, local.id, entity_type="Country", search="Ken")
        assert found["total"] >= 1


def test_references_report_kind_and_yield(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        _seed_evidence(db, local)
        sites = service.list_sites(db, local.id)
        by_url = {site["url"]: site for site in sites}

        website = by_url["https://example.org/reports"]
        assert website["kind"] == "site"
        assert website["counts"]["documents"] == 1
        assert website["counts"]["ingested"] == 1

        upload = next(site for site in sites if site["url"].startswith("upload:"))
        assert upload["kind"] == "upload"
        assert upload["counts"]["documents"] == 1
        # A candidate is not ingested, and the two numbers must not be conflated:
        # "covered" and "in the knowledge base" are different questions.
        assert upload["counts"]["ingested"] == 0
        assert upload["counts"]["candidate"] == 1


def test_a_document_found_by_two_references_is_counted_under_each(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        first = service.add_site(
            db, local, {"name": "Site A", "url": "https://a.example.org"}, actor="test"
        )
        second = service.add_site(
            db, local, {"name": "Site B", "url": "https://b.example.org"}, actor="test"
        )
        from app.models.sql.kb import KBReferenceSite

        first_site = db.get(KBReferenceSite, first["id"])
        second_site = db.get(KBReferenceSite, second["id"])
        payload = {
            "title": "Shared report",
            "canonical_url": "https://a.example.org/shared",
            "content_type": "application/pdf",
            "content_text": "A report that both sources carry. " * 20,
            "status": "validated",
        }
        service.upsert_candidate(db, local, first_site, payload, actor="test")
        # Same bytes from the other source: one document, two memberships.
        service.upsert_candidate(
            db, local, second_site, {**payload, "canonical_url": "https://b.example.org/shared"},
            actor="test",
        )
        db.commit()

        sites = {site["name"]: site for site in service.list_sites(db, local.id)}
        assert sites["Site A"]["counts"]["documents"] == 1
        assert sites["Site B"]["counts"]["documents"] == 1
        # And the corpus still holds one document, not two.
        from app.models.sql.kb import KBRegistryDocument, KBReferenceSite

        assert (
            db.query(KBRegistryDocument)
            .filter(KBRegistryDocument.instance_id == local.id)
            .count()
            == 1
        )


def test_suggestion_reasoning_explains_evidence_and_consequence(instance_env):
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        _site, upload, _web_doc, _upload_doc = _seed_evidence(db, local)

        # A second, independent document about Kenya. The eligibility gate
        # requires facts from two distinct sources, and rightly: one document
        # establishes that a document mentioned something, not that the corpus
        # has anything to say about it. Seeding one source and expecting a
        # suggestion would be testing the gate as if it did not exist.
        second = service.upsert_candidate(
            db,
            local,
            upload,
            {
                "title": "Kenya operations note",
                "canonical_url": "upload:field-dumps/kenya-note.docx",
                "content_type": "text/plain",
                "content_text": (
                    "## Country: Kenya\n\n"
                    "Kenya hosts refugee settlements in Turkana County.\n\n"
                    "| Name | ISO3 |\n|---|---|\n| Kenya | KEN |\n"
                ),
                "status": "ingested",
            },
            actor="test",
        )
        service.extract_document_record(db, local, second, actor="test")
        service.index_document(db, local, second, actor="test")
        db.commit()

        service.generate_suggestions(db, local, actor="test")
        suggestions = service.list_suggestions(db, local.id)

        assert suggestions, "the seeded evidence should produce a suggestion"
        for suggestion in suggestions:
            reasoning = suggestion.get("reasoning")
            assert reasoning, suggestion["title"]
            assert reasoning["trigger"], suggestion["title"]
            assert reasoning["impact"], suggestion["title"]
            assert reasoning["confidence_basis"], suggestion["title"]
            assert isinstance(reasoning["checks"], list) and reasoning["checks"]

        new_card = next(
            (s for s in suggestions if s["suggestion_type"] == "new_card"), None
        )
        assert new_card is not None, [s["suggestion_type"] for s in suggestions]
        # Evidence is resolved to documents a reader can open and judge.
        assert new_card["reasoning"]["evidence"], new_card["title"]
        assert new_card["reasoning"]["evidence"][0]["title"]
        labels = [check["label"] for check in new_card["reasoning"]["checks"]]
        assert "Supporting documents" in labels


def test_suggestion_reasoning_handles_a_contradiction(instance_env):
    """A contradiction must show both values and both sources, not a summary."""
    instance, instance_session = instance_env
    from app.models.sql.kb import KBEntity, KBSuggestion
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        _seed_evidence(db, local)
        entity = (
            db.query(KBEntity)
            .filter(KBEntity.instance_id == local.id, KBEntity.name == "Kenya")
            .first()
        )
        assert entity is not None, "seed must create the Kenya entity"
        db.add(
            KBSuggestion(
                instance_id=local.id,
                suggestion_type="contradiction",
                entity_type=entity.entity_type,
                title="Contradiction on Kenya · population",
                summary="Two sources disagree.",
                justification="Same entity, same property, same fact date.",
                confidence=0.95,
                payload={
                    "entity_id": entity.id,
                    "property": "population",
                    "facts": [
                        {"value": 55_100_586, "source_title": "Census A", "date": "2024-01-01"},
                        {"value": 60_000_000, "source_title": "Census B", "date": "2024-01-01"},
                    ],
                    "options": [55_100_586, 60_000_000],
                },
                evidence=[],
            )
        )
        db.commit()

        suggestion = next(
            s
            for s in service.list_suggestions(db, local.id)
            if s["suggestion_type"] == "contradiction"
        )
        reasoning = suggestion["reasoning"]
        assert len(reasoning["evidence"]) == 2
        assert {item["title"] for item in reasoning["evidence"]} == {"Census A", "Census B"}
        assert "arbitrat" in reasoning["impact"].lower()
        assert reasoning["reversible"] is True


def test_a_page_reports_the_total_it_was_taken_from(instance_env):
    """A capped list must say how much it is not showing.

    The Candidates tab rendered 200 rows of a 1494-document queue and looked
    complete, because the response carried no total. Silent truncation of a
    review queue is worse than an error: it hides most of the work while looking
    finished.
    """
    instance, instance_session = instance_env
    from app.models.sql.kb import KBRegistryDocument
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        for index in range(7):
            db.add(
                KBRegistryDocument(
                    instance_id=local.id,
                    canonical_url=f"upload:bulk/{index}.pdf",
                    content_hash=f"hash{index:056d}",
                    title=f"Candidate {index}",
                    content_type="application/pdf",
                    content_text=f"Body of candidate {index}. " * 10,
                    status="candidate",
                )
            )
        db.commit()

        total = (
            db.query(KBRegistryDocument)
            .filter(
                KBRegistryDocument.instance_id == local.id,
                KBRegistryDocument.status == "candidate",
            )
            .count()
        )
        assert total >= 7

        first = service.list_documents_page(db, local.id, status="candidate", limit=3)
        assert first["total"] == total
        assert len(first["documents"]) == 3
        assert first["truncated"] is True

        # The last page is not truncated, and the pages do not overlap.
        last_offset = (total // 3) * 3
        last = service.list_documents_page(
            db, local.id, status="candidate", limit=3, offset=last_offset
        )
        assert last["truncated"] is False
        assert last["offset"] + last["returned"] == total

        seen = set()
        offset = 0
        while offset < total:
            page = service.list_documents_page(
                db, local.id, status="candidate", limit=3, offset=offset
            )
            ids = {doc["id"] for doc in page["documents"]}
            assert not (ids & seen), "pages must not repeat rows"
            seen |= ids
            offset += 3
        assert len(seen) == total


def test_sorting_applies_to_the_whole_set_not_the_page(instance_env):
    """Ordering is a server concern once the list is paged.

    Sorting in the browser orders the visible page and leaves the rest, so the
    heading \"oldest first\" would describe an arbitrary slice.
    """
    instance, instance_session = instance_env
    from app.models.sql.kb import KBRegistryDocument
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        for title in ["Zulu", "Alpha", "Mike"]:
            db.add(
                KBRegistryDocument(
                    instance_id=local.id,
                    canonical_url=f"upload:titles/{title}.pdf",
                    content_hash=f"{title:0<60}"[:60],
                    title=f"{title} report",
                    content_type="application/pdf",
                    content_text="x " * 50,
                    status="candidate",
                )
            )
        db.commit()

        ascending = service.list_documents_page(
            db, local.id, status="candidate", limit=2, sort="title", direction="asc"
        )
        titles = [doc["title"] for doc in ascending["documents"]]
        assert titles == sorted(titles), titles

        # The first page of an ascending sort is the alphabetically first page of
        # the whole set, not of a page that was already arbitrarily ordered.
        all_ascending = service.list_documents_page(
            db, local.id, status="candidate", limit=1000, sort="title", direction="asc"
        )
        assert [doc["title"] for doc in all_ascending["documents"]][:2] == titles

        descending = service.list_documents_page(
            db, local.id, status="candidate", limit=2, sort="title", direction="desc"
        )
        assert [doc["title"] for doc in descending["documents"]] == list(
            reversed([doc["title"] for doc in all_ascending["documents"]])
        )[:2]


def test_reference_totals_do_not_pretend_to_be_the_corpus(instance_env):
    """Per-reference counts overlap; the corpus is counted separately.

    The header said \"2191 documents across 6 references\" while the Candidates tab
    returned 200 of 1494. Both numbers were right and the pair was incoherent,
    because summing per-reference counts is not a corpus size.
    """
    instance, instance_session = instance_env
    from app.models.sql.kb import KBReferenceSite
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        first = service.add_site(
            db, local, {"name": "Site A", "url": "https://a.example.org"}, actor="test"
        )
        second = service.add_site(
            db, local, {"name": "Site B", "url": "https://b.example.org"}, actor="test"
        )
        first_site = db.get(KBReferenceSite, first["id"])
        second_site = db.get(KBReferenceSite, second["id"])
        payload = {
            "title": "Shared once",
            "canonical_url": "https://a.example.org/one",
            "content_type": "application/pdf",
            "content_text": "The same bytes, seen by two references. " * 20,
            "status": "candidate",
        }
        service.upsert_candidate(db, local, first_site, payload, actor="test")
        service.upsert_candidate(
            db, local, second_site, {**payload, "canonical_url": "https://b.example.org/one"},
            actor="test",
        )
        db.commit()

        totals = service.reference_totals(db, local.id)
        sites = service.list_sites(db, local.id)
        summed = sum(site["counts"]["documents"] for site in sites)

        assert totals["documents"] == 1, totals
        assert summed == 2, "one document is counted under both references"
        assert summed > totals["documents"], "the discrepancy must be visible"
        assert totals["documents_in_multiple_references"] == 1, totals
        assert totals["candidate"] == 1


def test_select_all_ids_cover_every_page(instance_env):
    """"Reject all" after filtering to N candidates must mean N, not one page."""
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        for index in range(5):
            service.upsert_candidate(
                db,
                local,
                None,
                {
                    "title": f"Bulk {index}",
                    "canonical_url": f"upload:ids/{index}.pdf",
                    "content_type": "application/pdf",
                    "content_text": f"Distinct body number {index}. " * 20,
                    "status": "candidate",
                },
                actor="test",
            )
        db.commit()

        page = service.list_documents_page(db, local.id, status="candidate", limit=2)
        everything = service.list_document_ids(db, local.id, status="candidate")

        assert page["total"] == everything["total"] == 5
        assert len(page["documents"]) == 2
        assert len(everything["ids"]) == 5
        assert set(doc["id"] for doc in page["documents"]).issubset(everything["ids"])


def test_a_reference_url_cannot_be_declared_twice(instance_env):
    """A second reference to the same URL is refused with a reason, not a 500."""
    instance, instance_session = instance_env
    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        service.add_site(
            db, local, {"name": "Reports", "url": "https://dup.example.org"}, actor="test"
        )
        with pytest.raises(ValueError) as refused:
            service.add_site(
                db,
                local,
                {"name": "Reports again", "url": "https://dup.example.org"},
                actor="test",
            )
        assert "already declared" in str(refused.value).lower()
        assert "Reports" in str(refused.value)


def test_upload_source_is_reused_by_name(instance_env):
    """Uploading twice to the same source name yields one reference, not two."""
    instance, instance_session = instance_env
    from app.models.sql.kb import KBReferenceSite
    from app.services.kb import uploads

    with instance_session(instance.id) as (local, db):
        first = uploads.upload_site(db, local, "Field dumps", actor="test")
        db.commit()
        second = uploads.upload_site(db, local, "Field dumps", actor="test")
        db.commit()
        assert first.id == second.id
        rows = (
            db.query(KBReferenceSite)
            .filter(
                KBReferenceSite.instance_id == local.id,
                KBReferenceSite.url == "upload:field-dumps",
            )
            .all()
        )
        assert len(rows) == 1, [r.id for r in rows]


def test_the_database_refuses_a_second_reference_at_the_same_url(instance_env):
    """The reuse check cannot survive a race, so the constraint must exist.

    This is the invariant the two "Shape" references violated: two uploads both
    ran SELECT-then-INSERT, both missed, and both inserted. A test that only
    exercises the sequential path would not notice the constraint was missing,
    so this one asserts the constraint bites.
    """
    instance, instance_session = instance_env
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from app.services.kb import service

    with instance_session(instance.id) as (local, db):
        constraint = db.execute(
            text(
                "SELECT 1 FROM pg_constraint "
                "WHERE conname = 'uq_kb_reference_site_url' "
                "AND conrelid = 'kb_reference_sites'::regclass"
            )
        ).scalar()
        assert constraint == 1, "the unique constraint on (instance_id, url) is missing"

        service.add_site(
            db, local, {"name": "First", "url": "https://race.example.org"}, actor="test"
        )
        with pytest.raises(IntegrityError):
            db.execute(
                text(
                    "INSERT INTO kb_reference_sites "
                    "(id, instance_id, name, url, scope, discovery_mode, status, crawl_profile) "
                    "VALUES ('kbs_dupe', :i, 'Second', 'https://race.example.org', "
                    "'{}'::json, 'one_shot', 'active', 'polite')"
                ),
                {"i": local.id},
            )
            db.flush()
        db.rollback()
