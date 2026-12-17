"""A name must be able to be a thing of the type the pipeline gave it.

Every case here is a real node from a real corpus. Extraction typed a relation's
operands from the relation's declared domain and range, so whatever followed the
verb became whatever the ontology said the object of that verb is: "the deal
enables Rosatom" made a nuclear company an intervention category, and "funded by
November 2022" made a date a donor. The graph can survive those as candidates;
the card factory could not, and proposed cards for them.

The tests are split deliberately:

* the failures must be rejected;
* real names must survive, because a guard that drops a real name loses
  knowledge silently — which is worse than keeping one fragment a curator can
  see and merge.
"""

from __future__ import annotations

import pytest

from app.services.kb.entity_validation import (
    concepts_by_type,
    validate_name,
)


# Every one of these was a graph node, and most became a card.
_REJECTED = [
    # (name, wrongly assigned type)
    ("Marco Rubio", "Settlement"),
    ("Hezbollah", "Settlement"),
    ("UNHCR", "Settlement"),
    ("Turkey", "Settlement"),  # a state, not a settlement
    ("November 2022", "Donor"),
    ("Rosatom", "InterventionType"),
    ("PrEP", "InterventionType"),
    ("CERF", "InterventionType"),
    ("UNDSS", "InterventionType"),
    ("To eliminate the", "InterventionType"),
    ("Trump", "Situation"),
    ("This development", "Situation"),
    ("IPL", "Situation"),
    ("government", "Operation"),
    ("Leave No One Behind", "Operation"),
    ("SDF", "Operation"),
    ("UNSMS organization", "Donor"),
    ("UN agency", "ImplementingPartner"),
    ("UNHCR together", "ImplementingPartner"),
    ("UNHCR or its funded partners", "ImplementingPartner"),
    ("Kakuma", "Person"),
    ("SPECIFIC GUIDELINES", "Sector"),
    ("Draft", "DocumentVersion"),
    ("23 January. This", "Entity"),
    ("sharp increase", "EffectivenessMetric"),
    ("374 incidents last month", "EffectivenessMetric"),
    ("What", "Role"),
    ("key", "Project"),
    ("Problem", "Project"),
    ("order", "Entity"),
    ("Borno state", "Programme"),
    ("M23 reportedly dispatched a lower-level delegation", "EffectivenessMetric"),
    ("Disaster Risk Reduction (DRR", "Policy"),
    ("Russia. The deal", "Entity"),
]


@pytest.mark.parametrize("name,entity_type", _REJECTED)
def test_a_name_that_cannot_be_of_its_type_is_rejected(name, entity_type):
    verdict = validate_name(name, entity_type)
    assert not verdict.ok, f"{name!r} was accepted as {entity_type}"
    assert verdict.reason, "a rejection must say why"


_ACCEPTED = [
    ("Kakuma", "Settlement"),
    ("Dadaab", "Settlement"),
    ("El Fasher", "Settlement"),
    ("Odesa City", "Settlement"),
    ("Kenya", "Country"),
    ("Democratique Republique du Congo", "Country"),
    ("UNHCR", "Organisation"),
    ("World Food Programme", "Organisation"),
    ("Kenya Red Cross", "Organisation"),
    ("Marco Rubio", "Person"),
    ("Volodymyr Zelensky", "Person"),
    ("DG ECHO", "Donor"),
    ("European Union", "Donor"),
    ("USAID", "Donor"),
    ("Protection", "InterventionType"),
    ("WASH", "InterventionType"),
    ("Cash-Based Intervention", "InterventionType"),
    ("Water, Sanitation and Hygiene", "InterventionType"),
    ("Sudan Situation", "Situation"),
    ("US-Israel - Iran Conflict", "Situation"),
    ("UNHCR Kenya Operation", "Operation"),
    ("Kenya WASH Programme", "Programme"),
    ("2024 HIP", "Operation"),
    ("Kenya WASH Programme Evaluation 2024", "DocumentaryArtifact"),
    ("SDG appraisal tool", "DocumentaryArtifact"),
]


@pytest.mark.parametrize("name,entity_type", _ACCEPTED)
def test_a_real_name_of_its_type_is_kept(name, entity_type):
    verdict = validate_name(name, entity_type)
    assert verdict.ok, f"{name!r} was rejected as {entity_type}: {verdict.reason}"


def test_an_intervention_must_be_one_of_the_declared_categories():
    """A typology of interventions is a closed vocabulary, so membership decides.

    Without this, every node the extractor typed InterventionType received an
    "Outcome Evidence Card", including companies and armed groups.
    """
    concepts = {"InterventionType": {"health and nutrition", "education"}}
    assert validate_name(
        "Health and Nutrition", "InterventionType", concepts_by_type=concepts
    ).ok
    assert validate_name("Education", "InterventionType", concepts_by_type=concepts).ok
    assert not validate_name(
        "Rosatom", "InterventionType", concepts_by_type=concepts
    ).ok
    # The shipped alias table is part of the vocabulary, so a recognised
    # category survives even when the instance's own scheme is narrower.
    assert validate_name(
        "Shelter and Settlement", "InterventionType", concepts_by_type=concepts
    ).ok
    assert not validate_name(
        "Nutritional Surveillance", "InterventionType", concepts_by_type=concepts
    ).ok


def test_the_ontology_concept_scheme_becomes_the_allowed_vocabulary():
    document = {
        "entity_types": [{"name": "InterventionType", "label": "Intervention Type"}],
        "concept_schemes": [
            {
                "name": "InterventionCategoryScheme",
                "label": "Intervention Categories",
                "concepts": [
                    {"name": "icWASH", "label": "Water, Sanitation and Hygiene"},
                    {"name": "icShelter", "label": "Shelter and Settlement"},
                ],
            }
        ],
    }
    concepts = concepts_by_type(document)
    assert concepts["InterventionType"] == {
        "water sanitation and hygiene",
        "shelter and settlement",
    }


def test_a_document_scheme_is_not_applied_to_document_titles():
    """Only a scheme that is a typology of the type may constrain a name.

    Binding ``DocumentTypeScheme`` to ``DocumentaryArtifact`` looks reasonable
    and rejects every real document title in a corpus.
    """
    document = {
        "entity_types": [{"name": "DocumentaryArtifact", "label": "Document"}],
        "concept_schemes": [
            {
                "name": "DocumentTypeScheme",
                "label": "Document Types",
                "concepts": [{"name": "dtReport", "label": "Report"}],
            }
        ],
    }
    assert concepts_by_type(document) == {}
    assert validate_name("Kenya WASH Programme Evaluation 2024", "DocumentaryArtifact").ok


def test_an_acronym_that_is_also_an_english_word_is_an_actor():
    """Case is the entire difference for UN, EU, US, UK and WHO.

    All five are ordinary words in lower case and agencies in upper case. The
    stopword guard rejected the upper-case form, which silently removed the
    corpus's most-mentioned health agency from the graph.
    """
    for name in ("UN", "EU", "US", "UK", "WHO", "AU", "CAR"):
        assert validate_name(name, "Organisation").ok, name

    for word in ("un", "eu", "us", "who", "the", "this"):
        assert not validate_name(word, "Organisation").ok, word


def test_a_generic_phrase_stays_generic():
    """"US activities" is not an entity, whatever the acronym in front of it."""
    assert not validate_name("US activities", "Programme").ok
    assert not validate_name("Cluster team", "Organisation").ok


def test_an_activity_scoped_transaction_name_survives_validation():
    """A transaction node is a generated record: "Transaction <activity> <ref>"
    has more than six words (activity code + ref), which the prose name ceiling
    rejected — 3,310 of 4,552 transactions in one IATI export."""
    assert validate_name("Transaction AME-RB 22-GOV-DK-001", "IATITransaction").ok
    assert validate_name("Transaction AME-CAN 1", "IATITransaction").ok
    assert validate_name("Transaction 2025-EHGL 25-NAP-AU-002 (6)", "IATITransaction").ok
    assert not validate_name("", "IATITransaction").ok
