"""The IATI outline reader: the export's structure becomes graph facts.

The failure this exists for: UNHCR's 2025 IATI export — 124 activities, 4,552
transactions, 2,509 sector shares, 2,094 document links — produced zero entities,
zero properties and zero relationships, because the deterministic extractor
reads Markdown tables and typed headings and the export is a nested bullet
outline. The ontology carried IATI types the whole time.
"""

from __future__ import annotations

import pytest

from app.services.kb import iati, ontology
from app.services.kb.extraction import OntologyIndex, extract_document


@pytest.fixture(scope="module")
def index():
    return OntologyIndex.build(ontology.load_authored_ontology())


# A slice of what ``xml_to_markdown`` emits for one IATI activity, verbatim.
OUTLINE = """# unhcr-activities.xml (version: 2.03)

## UNHCR Regional Bureau for the Americas (2025)

- **iati-activity** (default-currency: USD, hierarchy: 3, humanitarian: 1)
- **iati-identifier**: XM-DAC-41121-2025-AME-RB
- **reporting-org** (ref: XM-DAC-41121, type: 40)
  - **narrative**: United Nations High Commissioner for Refugees (UNHCR)
- **title**
  - **narrative** (lang: en): UNHCR Regional Bureau for the Americas (2025)
- **activity-status** (code: 4)
- **activity-scope** (code: 2)
- **activity-date** (iso-date: 2025-01-01, type: 1)
- **activity-date** (iso-date: 2025-12-31, type: 3)
- **recipient-country** (code: KE)
- **sector** (code: 72010, percentage: 73.26, vocabulary: 1)
  - **narrative**: Emergency shelter
- **capital-spend** (percentage: 0)

### transaction (2) — UNHCR Regional Bureau for the Americas (2025)

  - **transaction** (ref: 22-GOV-DK-001)
    - **transaction-type** (code: 11)
    - **transaction-date** (iso-date: 2021-12-14)
    - **value** (currency: DKK, value-date: 2021-12-14): 953980
    - **provider-org** (provider-activity-id: XM-DAC-3-1-1, ref: XM-DAC-3-1, type: 10)
      - **narrative**: Denmark - Ministry of Foreign Affairs, Danida
    - **aid-type** (code: B03, vocabulary: 1)
  - **transaction**
    - **transaction-type** (code: 3)
    - **value** (currency: USD, value-date: 2025-02-01): 1000

### indicator (1) — UNHCR Regional Bureau for the Americas (2025)

  - **indicator** (measure: 1, ascending: 1, aggregation-status: 0): 1.1 Proportion of people with access to asylum
  - **title**
    - **narrative**: 1.1 Proportion of people with access to asylum
  - **reference** (vocabulary: 99, code: Core Impact Indicator 1.1, indicator-uri: https://example.org)

### budget (1) — UNHCR Regional Bureau for the Americas (2025)

  - **budget** (status: 2, type: 1)
    - **period-start** (iso-date: 2025-01-01)
    - **period-end** (iso-date: 2025-12-31)
    - **value** (currency: USD, value-date: 2025-01-01): 1000000

### document-link (1) — UNHCR Regional Bureau for the Americas (2025)

  - **document-link** (format: text/html, url: https://example.org/report)
    - **title**
      - **narrative**: Annual Results Report 2025
    - **category** (code: A08)
    - **language** (code: en)
    - **document-date** (iso-date: 2026-05-08)
"""


def test_the_signature_is_an_identifier_inside_a_record_section():
    assert iati.looks_like_iati(OUTLINE)
    assert not iati.looks_like_iati("# A report\n\nIt mentions IATI activities.")
    assert not iati.looks_like_iati("prose with no identifier")


def test_an_activity_becomes_one_node_keyed_by_its_identifier(index):
    result = iati.extract_iati(OUTLINE, index)
    activities = [e for e in result.entities if e["entity_type"] == "IATIActivity"]
    assert len(activities) == 1
    assert activities[0]["name"] == "XM-DAC-41121-2025-AME-RB"


def test_activity_attributes_become_properties(index):
    result = iati.extract_iati(OUTLINE, index)
    activity = "XM-DAC-41121-2025-AME-RB"
    props = {
        p["property"]: p["value"]
        for p in result.properties
        if p["entity"] == activity
    }
    assert props["activityStatus"] == "4"
    assert props["activityScopeCode"] == "2"
    assert props["defaultCurrency"] == "USD"
    assert props["isHumanitarian"] == "1"
    assert props["reportingOrgRef"] == "XM-DAC-41121"
    # Start and end dates are separate properties, not one ambiguous fact.
    assert props["activityStartDate"] == "2025-01-01"
    assert props["activityEndDate"] == "2025-12-31"
    # A sector is a share of the activity; its code, vocabulary and percentage
    # stay together and stay facts.
    assert props["sectorCode"] == "72010"
    assert props["sectorVocabulary"] == "1"


def test_a_recipient_country_becomes_a_named_country_node(index):
    """IATI publishes "KE"; the graph speaks "Kenya". without the map the
    country claim is rejected as a name and silently lost."""
    result = iati.extract_iati(OUTLINE, index)
    countries = [e["name"] for e in result.entities if e["entity_type"] == "Country"]
    assert countries == ["Kenya"]
    assert any(
        t["predicate"] == "hasRecipientCountry" and t["object"] == "Kenya"
        for t in result.triples
    )


def test_transactions_are_distinct_nodes_with_their_amounts(index):
    result = iati.extract_iati(OUTLINE, index)
    transactions = [e["name"] for e in result.entities if e["entity_type"] == "IATITransaction"]
    assert len(transactions) == 2, transactions
    assert "Transaction 22-GOV-DK-001" in transactions
    referenced = {
        p["property"]: p["value"]
        for p in result.properties
        if p["entity"] == "Transaction 22-GOV-DK-001"
    }
    assert referenced["transactionValue"] == "953980"
    assert referenced["transactionCurrency"] == "DKK"
    assert referenced["providerOrgRef"] == "XM-DAC-3-1"
    # The unreferenced payment gets its own node rather than merging.
    assert any("unreferenced" in name for name in transactions)


def test_indicators_budgets_and_documents_are_linked_to_the_activity(index):
    result = iati.extract_iati(OUTLINE, index)
    predicates = {t["predicate"] for t in result.triples}
    assert {"hasIndicator", "hasBudget", "hasDocumentLink"} <= predicates
    indicator = [e["name"] for e in result.entities if e["entity_type"] == "Indicator"]
    assert indicator and indicator[0].startswith("Proportion of people")


def test_the_extraction_is_wired_into_the_document_pipeline(index):
    """The reader must run on a converted record file, not only when asked."""
    result = extract_document(OUTLINE, ontology.load_authored_ontology(), mode="rules")
    assert result.method == "rules+iati"
    assert any(e["entity_type"] == "IATIActivity" for e in result.entities)
    assert result.properties, "the outline must produce facts, not only nodes"
