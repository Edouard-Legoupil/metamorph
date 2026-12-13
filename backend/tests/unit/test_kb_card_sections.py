"""Card sections as first-class resources.

A card is a set of named sections, and that is the granularity people actually work
at: one section is what gets regenerated, edited, verified and cited. The tests
here pin the listing (template order, not dictionary order), the honesty flag
(`mode` distinguishes "no prose because the model was down" from "nothing to say"),
and that a section edit is recorded as a human edit with the section replaced
rather than merged.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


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
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _page(db, instance, *, sections, template_sections=None):
    from app.models.sql.kb import KBCardTemplate, KBWikiPage

    template = KBCardTemplate(
        instance_id=instance.id,
        entity_type="Country",
        card_code="AUTO-COUNTRY",
        name="Country card",
        description="",
        sections=template_sections or [],
        ontology_version=1,
        is_default=True,
    )
    db.add(template)
    db.commit()
    db.refresh(template)

    page = KBWikiPage(
        instance_id=instance.id,
        entity_type="Country",
        title="Kenya",
        status="draft",
        template_id=template.id,
        card_code="AUTO-COUNTRY",
        sections=sections,
        user_edited_sections=[],
        source_document_ids=[],
        ontology_version=1,
        version=1,
    )
    db.add(page)
    db.commit()
    db.refresh(page)
    return page


def test_sections_are_listed_in_template_order(kb):
    db, instance = kb
    page = _page(
        db,
        instance,
        sections={
            "recommendations": {"content": "Do more.", "mode": "narrative"},
            "overview": {"content": "Kenya hosts refugees.", "mode": "narrative"},
        },
        template_sections=[
            {"key": "overview", "name": "Overview", "instructions": "Say what is known."},
            {"key": "recommendations", "name": "Recommendations", "instructions": "Be specific."},
        ],
    )

    from app.services.kb import service

    listing = service.list_page_sections(db, instance.id, page.id)
    assert [s["key"] for s in listing["sections"]] == ["overview", "recommendations"]
    assert listing["page"]["title"] == "Kenya"


def test_a_section_without_content_reports_its_mode_not_an_empty_string(kb):
    """An empty string reads as "nothing to say"; `mode` says why it is empty."""
    db, instance = kb
    page = _page(
        db,
        instance,
        sections={"overview": {"content": "", "mode": "facts"}},
        template_sections=[{"key": "overview", "name": "Overview"}],
    )

    from app.services.kb import service

    section = service.get_page_section(db, instance.id, page.id, "overview")["section"]
    assert section["content"] == ""
    assert section["mode"] == "facts"


def test_citation_count_is_reported_per_section(kb):
    db, instance = kb
    page = _page(
        db,
        instance,
        sections={
            "findings": {
                "content": "Coverage rose [1][2].",
                "mode": "narrative",
                "citations": [{"index": 1}, {"index": 2}],
            }
        },
        template_sections=[{"key": "findings", "name": "Findings"}],
    )

    from app.services.kb import service

    section = service.get_page_section(db, instance.id, page.id, "findings")["section"]
    assert section["citation_count"] == 2
    assert section["edited"] is False


def test_an_unknown_section_key_is_a_key_error(kb):
    db, instance = kb
    page = _page(db, instance, sections={"a": {"content": "x"}}, template_sections=[{"key": "a"}])

    from app.services.kb import service

    with pytest.raises(KeyError):
        service.get_page_section(db, instance.id, page.id, "nope")


def test_replacing_a_section_marks_it_human_edited(kb):
    db, instance = kb
    page = _page(
        db,
        instance,
        sections={"overview": {"content": "Original.", "mode": "narrative"}},
        template_sections=[{"key": "overview", "name": "Overview"}],
    )

    from app.services.kb import service

    service.edit_page_section(db, instance, page.id, "overview", "Rewritten by a curator.", actor="me")
    section = service.get_page_section(db, instance.id, page.id, "overview")["section"]

    assert section["content"] == "Rewritten by a curator."
    assert section["edited"] is True
    assert section["edited_by"] == "me"
    assert section["generated"] is False


def test_replacing_one_section_leaves_the_others_alone(kb):
    db, instance = kb
    page = _page(
        db,
        instance,
        sections={
            "overview": {"content": "Original.", "mode": "narrative"},
            "findings": {"content": "Kept.", "mode": "narrative"},
        },
        template_sections=[{"key": "overview"}, {"key": "findings"}],
    )

    from app.services.kb import service

    service.edit_page_section(db, instance, page.id, "overview", "Changed.", actor="me")
    findings = service.get_page_section(db, instance.id, page.id, "findings")["section"]
    assert findings["content"] == "Kept."
    assert findings["edited"] is False


def test_sections_present_in_the_page_but_not_the_template_are_still_listed(kb):
    """A template edited after the card was generated must not hide a section."""
    db, instance = kb
    page = _page(
        db,
        instance,
        sections={"overview": {"content": "a"}, "legacy": {"content": "b"}},
        template_sections=[{"key": "overview", "name": "Overview"}],
    )

    from app.services.kb import service

    keys = [s["key"] for s in service.list_page_sections(db, instance.id, page.id)["sections"]]
    assert keys == ["overview", "legacy"]


def test_guidance_comes_from_the_template_when_available(kb):
    db, instance = kb
    page = _page(
        db,
        instance,
        sections={"overview": {"content": "x"}},
        template_sections=[
            {"key": "overview", "name": "Overview", "instructions": "Say what is known.", "word_limit": 300}
        ],
    )

    from app.services.kb import service

    section = service.get_page_section(db, instance.id, page.id, "overview")["section"]
    assert section["instructions"] == "Say what is known."
    assert section["word_limit"] == 300


def test_a_pool_is_not_truncated_to_nothing(kb):
    """`limit=0` means "no limit" in a pool build, not "at most zero".

    Reading it the other way broke the loop after the first passage, so a
    country mentioned in 212 documents produced a card of ten coverage gaps —
    the card looked like an absence of evidence when the evidence was right
    there.
    """
    from app.models.sql.kb import KBChunk, KBEntity, KBRegistryDocument
    from app.services.kb import narrative

    db, instance = kb
    entity = KBEntity(
        instance_id=instance.id,
        entity_type="Country",
        name="Kenya",
        properties={},
        provenance={"documents": []},
        confidence=0.8,
        status="proposed",
    )
    db.add(entity)
    db.commit()
    db.refresh(entity)

    for index in range(6):
        doc = KBRegistryDocument(
            instance_id=instance.id,
            canonical_url=f"upload:doc-{index}",
            content_hash=f"hash-{index}",
            title=f"Kenya report {index}",
            content_type="text/markdown",
            status="ingested",
            crawl_metadata={},
            content_text=f"Kenya hosts refugees in camp {index}. Sanitation coverage rose.",
        )
        db.add(doc)
        db.commit()
        db.add(
            KBChunk(
                instance_id=instance.id,
                document_id=doc.id,
                chunk_index=0,
                content=f"Kenya hosts refugees in camp {index}. Sanitation coverage rose.",
            )
        )
    db.commit()

    pool = narrative.build_pool(db, instance, entity)
    assert len(pool) > 1, f"pool collapsed to {len(pool)} item(s)"
