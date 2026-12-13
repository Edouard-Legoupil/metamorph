"""Names found by vocabulary scan, kept in their own tier.

Two measured facts drive this module and its tests:

* 1,424 documents in a real instance had no line breaks at all, and 2,749
  extracted documents declared no entity — because the deterministic passes need
  structure (a typed heading, a known table column, a relation-shaped sentence)
  and these documents have none, while naming a dozen countries and agencies in
  prose. A ReliefWeb country page is a heading and a list of links.
* The graph was polluted once by nodes nobody had asserted. A name seen in
  passing is therefore recorded as ``mentioned``, which is visible and
  searchable and cannot carry a card.

Precision is the risk: matching a vocabulary is easy to get wrong in the
direction that matters. "who" is a pronoun and "WHO" is an agency; "Care" is an
English word and "CARE" is an organisation; "Au" is a French article and "AU" is
the African Union.
"""

from __future__ import annotations

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import gazetteer_discovery as discovery


def names(text: str) -> list[tuple[str, str]]:
    return [(item["entity_type"], item["name"]) for item in discovery.discover(text)]


# ----------------------------------------------------------------------
# Recall: the documents that used to yield nothing
# ----------------------------------------------------------------------
def test_a_country_page_yields_its_country():
    """A ReliefWeb country page: a heading and links, no prose, no table."""
    text = (
        "# Kiribati\n\n## Latest Updates\n\n"
        "[Kiribati](/country/kir)\n\n"
        "### [Kiribati strengthens climate resilience](/report/kiribati/x)\n"
    )
    assert names(text) == [("Country", "Kiribati")]


def test_a_flattened_table_yields_the_agencies_it_names():
    """A security manual chapter whose cell boundaries were lost in conversion."""
    text = (
        "Role Responsible Party Areas of Responsibility Global-Level Functions "
        "United Nations Division for Healthcare Management (DHMOSH) WHO AIDS "
        "Department Global Procurement of Kits UNFPA Procurement Services Branch, "
        "Copenhagen"
    )
    found = names(text)
    assert ("Organisation", "United Nations") in found
    assert ("Organisation", "WHO") in found
    assert ("Organisation", "UNFPA") in found
    assert ("GeographicEntity", "Copenhagen") in found


def test_link_targets_are_not_read_as_mentions():
    """Every href on a country page contains the country; the text does not say it."""
    text = "See [the report](https://reliefweb.int/report/kenya/kenya-wash) for details."
    found = names(text)
    # "Kenya" appears only inside the URL path, so it is not a mention.
    assert found == []


# ----------------------------------------------------------------------
# Precision: a word is not a name
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "who is responsible remains unclear.",
        "The mission will care for people.",
        "Mission accomplished; trust the process.",
        "Au bureau, il a dit.",
    ],
)
def test_ordinary_prose_yields_nothing(text):
    assert names(text) == []


def test_an_acronym_in_capitals_is_an_agency():
    assert ("Organisation", "WHO") in names("WHO reported the outbreak.")
    assert ("Organisation", "AU") in names("AU convened the summit.")


def test_a_word_in_capitals_is_not_an_acronym():
    """"CARE" is an organisation; "Care" at the start of a sentence is not."""
    assert ("Organisation", "CARE") in names("CARE distributed kits.")
    assert names("Care distributed kits.") == []


# ----------------------------------------------------------------------
# Identity: one node per thing
# ----------------------------------------------------------------------
def test_the_same_name_written_differently_collapses_to_one():
    found = names("SiDA funded it. SIDA also funded it. Sida too.")
    assert found == [("Donor", "SIDA")]


def test_a_long_place_name_is_not_also_its_parts():
    """The longest match wins, so one phrase yields one node, not three."""
    found = names("Travel to United States Virgin Islands is restricted.")
    assert found == [("Country", "United States Virgin Islands")]


def test_a_short_acronym_keeps_its_capitals():
    assert ("Country", "CAR") in names("CAR and USA are countries.")
    assert ("Country", "USA") in names("CAR and USA are countries.")


# ----------------------------------------------------------------------
# The tier, and its limits
# ----------------------------------------------------------------------
def test_discovery_is_capped():
    """A map document naming 200 countries must not produce 200 nodes."""
    text = " ".join(["Kenya France Japan Brazil Canada Mexico Australia"] * 40)
    assert len(discovery.discover(text)) <= discovery.MAX_ENTITIES


def test_only_types_the_ontology_declares_are_returned():
    found = discovery.discover("UNHCR reported.", available_types={"Entity"})
    assert found and found[0]["entity_type"] == "Entity"


def test_a_declaration_says_it_came_from_the_vocabulary():
    """The caller needs to know this was a scan, not an assertion."""
    found = discovery.discover("UNHCR reported.")
    assert found[0]["basis"] == "gazetteer"
    assert found[0]["confidence"] < 0.7


# ----------------------------------------------------------------------
# Into the graph: mentioned, not proposed
# ----------------------------------------------------------------------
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
                {"name": "Country", "label": "Country", "properties": []},
                {"name": "Organisation", "label": "Organisation", "properties": []},
                {"name": "Settlement", "label": "Settlement", "properties": []},
            ],
            "relationships": [],
            "concept_schemes": [],
        },
    )
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _document(db, instance, text: str, title: str = "doc"):
    from app.models.sql.kb import KBRegistryDocument
    from app.services.kb import extraction

    result = extraction.extract_document(text, {"entity_types": [
        {"name": "Country", "label": "Country", "properties": []},
        {"name": "Organisation", "label": "Organisation", "properties": []},
        {"name": "Settlement", "label": "Settlement", "properties": []},
    ], "relationships": []}, document_title=title)
    doc = KBRegistryDocument(
        instance_id=instance.id,
        canonical_url=f"upload:{title}",
        content_hash=f"hash-{title}",
        title=title,
        content_type="text/markdown",
        status="ingested",
        crawl_metadata={
            "entities": result.as_dict()["entities"],
            "triples": result.as_dict()["triples"],
            "properties": result.as_dict()["properties"],
            "extraction": result.as_dict(),
        },
        content_text=text,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def test_a_vocabulary_hit_is_stored_as_mentioned(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    doc = _document(db, instance, "UNHCR reported on Kenya.", title="brief")
    service.index_document(db, instance, doc, actor="test")

    entities = {row.name: row for row in db.query(KBEntity).all()}
    assert entities["UNHCR"].status == "mentioned"
    assert entities["Kenya"].status == "mentioned"


def test_a_mention_cannot_carry_a_card_even_with_documents(kb):
    from app.services.kb import eligibility, service

    db, instance = kb
    for index in range(3):
        doc = _document(db, instance, "UNHCR reported on Kenya.", title=f"brief-{index}")
        service.index_document(db, instance, doc, actor="test")

    entity = next(row for row in db.query(service.KBEntity).all() if row.name == "UNHCR")
    verdict = eligibility.evaluate(db, instance.id, entity)
    assert not verdict.ok
    assert "mentioned" in verdict.reasons[0]


def test_an_asserted_fact_upgrades_a_mention(kb):
    """A node first seen as a name becomes a real entity once something is said."""
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    first = _document(db, instance, "UNHCR reported.", title="mention-only")
    service.index_document(db, instance, first, actor="test")
    assert next(r for r in db.query(KBEntity).all() if r.name == "UNHCR").status == "mentioned"

    # A declaration with no gazetteer basis is an assertion from the extractor.
    second = _document(db, instance, "UNHCR reported.", title="asserted")
    second.crawl_metadata = {
        **(second.crawl_metadata or {}),
        "entities": [{"name": "UNHCR", "entity_type": "Organisation", "confidence": 0.8}],
    }
    db.commit()
    service.index_document(db, instance, second, actor="test")

    assert next(r for r in db.query(KBEntity).all() if r.name == "UNHCR").status == "proposed"


def test_mentions_are_absent_from_the_default_graph_view(kb):
    db, instance = kb
    doc = _document(db, instance, "UNHCR reported on Kenya.", title="brief")
    from app.services.kb import service

    service.index_document(db, instance, doc, actor="test")

    assert service.graph_view(db, instance.id)["entities"] == []
    mentioned = service.graph_view(db, instance.id, status="mentioned")["entities"]
    assert {row["name"] for row in mentioned} == {"UNHCR", "Kenya"}


def test_a_name_in_a_relation_sentence_is_still_a_mention(kb):
    """A placeholder must not outrank a declaration.

    A name can arrive twice: once as a relation operand and once from the
    vocabulary scan. Plain de-duplication kept the first, so the operand won and
    every gazetteer hit that also appeared in a relation sentence was stored as
    an assertion — a list of country names became claims about the corpus.
    """
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    text = (
        "## Organisation: UNHCR\n\n"
        "UNHCR coordinates with WHO in Kenya.\n"
    )
    doc = _document(db, instance, text, title="relation")
    service.index_document(db, instance, doc, actor="test")

    entities = {row.name: row for row in db.query(KBEntity).all()}
    # Declared by a typed heading — an assertion.
    assert entities["UNHCR"].status == "proposed"
    # Only ever named in prose — a mention, though it filled a relation slot.
    assert entities["WHO"].status == "mentioned"
    assert entities["Kenya"].status == "mentioned"


# ----------------------------------------------------------------------
# Promotion: a name many documents use is a fact about the corpus
# ----------------------------------------------------------------------
def test_a_name_seen_once_stays_a_mention(kb):
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    doc = _document(db, instance, "UNHCR reported on Kenya.", title="one")
    service.index_document(db, instance, doc, actor="test")

    result = service.promote_corroborated_mentions(db, instance, actor="test")
    assert result["promoted"] == 0
    assert all(row.status == "mentioned" for row in db.query(KBEntity).all())


def test_a_name_many_documents_use_is_promoted(kb):
    """Five documents naming Kenya is a claim the corpus makes about itself."""
    from app.models.sql.kb import KBEntity
    from app.services.kb import service

    db, instance = kb
    for index in range(5):
        doc = _document(db, instance, "UNHCR reported on Kenya.", title=f"doc-{index}")
        service.index_document(db, instance, doc, actor="test")

    result = service.promote_corroborated_mentions(db, instance, actor="test")
    assert result["promoted"] >= 1

    kenya = next(row for row in db.query(KBEntity).all() if row.name == "Kenya")
    assert kenya.status == "proposed"
    assert (kenya.provenance or {})["promotion"]["basis"] == "corroborated mentions"
    assert (kenya.provenance or {})["promotion"]["documents"] == 5


def test_a_widely_attested_mention_can_carry_a_card(kb):
    """Corroboration is evidence, at the bar a card requires.

    Recording a name needs five documents; writing a card about a name-only
    concept needs fifty, because the card is written from the passages and a
    thin evidence base produces a card of coverage gaps.
    """
    from app.services.kb import eligibility, service

    db, instance = kb
    for index in range(eligibility.CARD_MIN_MENTION_DOCUMENTS):
        doc = _document(db, instance, "UNHCR and Kenya work in Kakuma.", title=f"d{index}")
        service.index_document(db, instance, doc, actor="test")
    service.promote_corroborated_mentions(db, instance, actor="test")

    kenya = next(
        row
        for row in db.query(service.KBEntity).all()
        if row.name == "Kenya" and row.status == "proposed"
    )
    verdict = eligibility.evaluate(db, instance.id, kenya)
    assert verdict.ok, verdict.reasons


def test_promotion_never_resurrects_an_invalid_name(kb):
    """Only names that already passed the type check reach the mentioned tier."""
    from app.models.sql.kb import KBEntity, KBEntityMention
    from app.services.kb import service

    db, instance = kb
    # A rejected node is not mentioned; the tier and the gate are separate.
    invalid = KBEntity(
        instance_id=instance.id,
        entity_type="Settlement",
        name="Marco Rubio",
        properties={},
        provenance={"documents": [f"d{i}" for i in range(10)]},
        confidence=0.55,
        status="rejected",
    )
    db.add(invalid)
    db.commit()

    for index in range(10):
        db.add(
            KBEntityMention(
                instance_id=instance.id,
                entity_id=invalid.id,
                document_id=f"d{index}",
                occurrence=1,
            )
        )
    db.commit()

    service.promote_corroborated_mentions(db, instance, actor="test")
    db.refresh(invalid)
    assert invalid.status == "rejected"
