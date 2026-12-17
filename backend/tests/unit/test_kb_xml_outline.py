"""The generic XML outline reader: element structure → ontology facts.

The failure this exists for: XML record files (UNHCR's IATI activity export,
a library export, any schema) are converted to a nested Markdown outline, and
the prose extractors find nothing in it. The reader takes the selected
ontology, matches elements and attributes to its classes, relationships and
properties (explicit ``:xmlBinding`` paths where present, normalized names
otherwise), and emits typed facts — no schema-specific Python.

The regression this protects: before the ontology-driven reader, 2,668 of
2,873 IATI indicator records were dropped (or never parsed), and the surviving
titles failed the generic name validation because a measurement definition is
not a short entity name. Each indicator record now yields its indicator node,
its observations (baseline / target / actual with period and disaggregation)
and the activity's links to them.
"""

from __future__ import annotations

import pytest

from app.services.kb import ontology, xml_outline
from app.services.kb.entity_validation import validate_name
from app.services.kb.extraction import OntologyIndex, extract_document
from app.services.kb.markdown import xml_to_markdown


IATI_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<iati-activities version="2.03">
  <iati-activity default-currency="USD" hierarchy="3" humanitarian="1"
                 last-updated-datetime="2026-12-11T12:46:25">
    <iati-identifier>XM-DAC-41121-2025-AME-RB</iati-identifier>
    <title><narrative xml:lang="en">UNHCR Regional Bureau for the Americas (2025)</narrative></title>
    <activity-status code="4"/>
    <activity-date iso-date="2025-01-01" type="1"/>
    <activity-date iso-date="2025-12-31" type="3"/>
    <sector code="72010" percentage="73.26" vocabulary="1">
      <narrative>Emergency shelter</narrative>
    </sector>
    <recipient-country code="KE"/>
    <participating-org ref="XM-DAC-41121" type="40" role="4">
      <narrative>UNHCR</narrative>
    </participating-org>
    <result type="1">
      <title><narrative>Result 1</narrative></title>
      <indicator measure="2" ascending="1" aggregation-status="0">
        <title><narrative xml:lang="en">1.1 Proportion of people seeking international protection who are able to access asylum procedures</narrative></title>
        <description><narrative>Targets are not applicable for this core impact indicator.</narrative></description>
        <reference vocabulary="99" code="Core Impact Indicator 1.1" indicator-uri="https://example.org/1.1"/>
        <baseline year="2024" iso-date="2024-01-01" value="27">
          <dimension name="Population Type" value="Refugees and Asylum-seekers"/>
        </baseline>
        <period>
          <period-start iso-date="2025-01-01"/>
          <period-end iso-date="2025-12-31"/>
          <target value="100"/>
          <actual value="10">
            <dimension name="Population Type" value="Refugees and Asylum-seekers"/>
          </actual>
        </period>
      </indicator>
      <indicator measure="2" ascending="0" aggregation-status="0">
        <title><narrative xml:lang="en">1.2 Proportion of people who are able to move freely within the country of habitual residence</narrative></title>
      </indicator>
    </result>
    <budget status="2" type="1">
      <period-start iso-date="2025-01-01"/>
      <period-end iso-date="2025-12-31"/>
      <value currency="USD" value-date="2025-01-01">1000000</value>
    </budget>
    <transaction ref="22-GOV-DK-001">
      <transaction-type code="11"/>
      <transaction-date iso-date="2021-12-14"/>
      <value currency="DKK" value-date="2021-12-14">953980</value>
      <provider-org ref="XM-DAC-3-1" type="10">
        <narrative>Denmark - Ministry of Foreign Affairs, Danida</narrative>
      </provider-org>
    </transaction>
    <document-link url="https://example.org/report" format="text/html">
      <title><narrative>Annual Results Report 2025</narrative></title>
      <category code="A08"/>
      <language code="en"/>
      <document-date iso-date="2026-05-08"/>
    </document-link>
  </iati-activity>
  <iati-activity default-currency="USD" hierarchy="3" humanitarian="1">
    <iati-identifier>XM-DAC-41121-2025-AME-COL</iati-identifier>
    <title><narrative xml:lang="en">UNHCR Colombia (2025)</narrative></title>
    <result type="1">
      <indicator measure="2" ascending="1" aggregation-status="0">
        <title><narrative xml:lang="en">1.1 Proportion of people seeking international protection who are able to access asylum procedures</narrative></title>
        <baseline year="2024" iso-date="2024-01-01" value="50"/>
        <period>
          <period-start iso-date="2025-01-01"/>
          <period-end iso-date="2025-12-31"/>
          <actual value="62"/>
        </period>
      </indicator>
    </result>
  </iati-activity>
</iati-activities>"""


@pytest.fixture(scope="module")
def markdown() -> str:
    text, note = xml_to_markdown(IATI_XML, "unhcr-activities-2025.xml")
    assert note is None
    return text


@pytest.fixture(scope="module")
def index() -> OntologyIndex:
    return OntologyIndex.build(ontology.load_authored_ontology())


@pytest.fixture(scope="module")
def result(index, markdown):
    return xml_outline.extract_outline(markdown, index)


def _entity(result, entity_type, prefix=""):
    names = [
        e["name"]
        for e in result.entities
        if e["entity_type"] == entity_type and e["name"].startswith(prefix)
    ]
    assert names, f"no {entity_type} starting with {prefix!r}"
    return names


def test_the_converted_outline_is_detected_by_the_ontology_not_by_a_schema_name(index, markdown):
    assert xml_outline.looks_like_outline(markdown, index)
    assert not xml_outline.looks_like_outline("# A report\n\nIt mentions IATI activities.", index)


def test_an_activity_becomes_one_node_keyed_by_its_identifier(result):
    activities = _entity(result, "IATIActivity")
    assert "XM-DAC-41121-2025-AME-RB" in activities
    assert "XM-DAC-41121-2025-AME-COL" in activities


def test_activity_attributes_become_properties_through_ontology_bindings(result):
    activity = "XM-DAC-41121-2025-AME-RB"
    props = {
        p["property"]: p["value"]
        for p in result.properties
        if p["entity"] == activity and p["entity_type"] == "IATIActivity"
    }
    assert props["activityStatus"] == "4"
    assert props["defaultCurrency"] == "USD"
    assert props["hierarchyLevel"] == "3"
    assert props["isHumanitarian"] == "1"
    assert props["activityStartDate"] == "2025-01-01"
    assert props["activityEndDate"] == "2025-12-31"
    assert props["activityTitle"] == "UNHCR Regional Bureau for the Americas (2025)"
    assert props["sectorCode"] == "72010"
    assert props["sectorVocabulary"] == "1"
    assert props["sectorPercentage"] == "73.26"
    assert props["sectorLabel"] == "Emergency shelter"
    assert props["participatingOrgRef"] == "XM-DAC-41121"
    assert props["participatingOrgName"] == "UNHCR"


def test_a_recipient_country_becomes_a_named_country_node(result):
    countries = _entity(result, "Country")
    assert countries == ["Kenya"]
    assert any(
        t["predicate"] == "hasRecipientCountry" and t["object"] == "Kenya"
        for t in result.triples
    )


def test_every_indicator_record_becomes_an_indicator_node_with_its_full_title(result):
    indicators = _entity(result, "Indicator")
    assert any(name.startswith("1.1 Proportion of people seeking international protection") for name in indicators)
    assert any(name.startswith("1.2 Proportion of people who are able") for name in indicators)
    # Two activities cite 1.1 and one cites 1.2: shared definitions, three edges.
    assert sum(1 for t in result.triples if t["predicate"] == "hasIndicator") == 3


def test_indicator_attributes_and_references_are_facts(result):
    indicator = next(
        n for n in _entity(result, "Indicator") if n.startswith("1.1 Proportion")
    )
    props = {
        p["property"]: p["value"]
        for p in result.properties
        if p["entity"] == indicator
    }
    assert props["indicatorMeasure"] == "2"
    assert props["indicatorAscending"] == "1"
    assert props["indicatorAggregationStatus"] == "0"
    assert props["indicatorReferenceCode"] == "Core Impact Indicator 1.1"
    assert props["indicatorReferenceVocabulary"] == "99"
    assert props["indicatorURI"] == "https://example.org/1.1"


def test_indicator_observations_record_baseline_target_and_actual_with_period(result):
    observation = _entity(result, "IndicatorObservation")
    by_type: dict[str, list[dict]] = {}
    for name in observation:
        props = {
            p["property"]: p["value"]
            for p in result.properties
            if p["entity"] == name
        }
        by_type.setdefault(props.get("observationType", ""), []).append(props)
    assert [p["observationValue"] for p in by_type["baseline"]] == ["27", "50"]
    assert all(p["observationPeriodStart"] == "2024-01-01" for p in by_type["baseline"])

    actuals = {p["observationValue"]: p for p in by_type["actual"]}
    assert set(actuals) == {"10", "62"}
    assert actuals["10"]["observationPeriodStart"] == "2025-01-01"
    assert actuals["10"]["observationPeriodEnd"] == "2025-12-31"

    assert any(p["observationValue"] == "100" for p in by_type.get("target", []))
    # Every observation is linked to its indicator and its activity.
    assert sum(1 for t in result.triples if t["predicate"] == "hasObservation") == len(observation)
    assert sum(1 for t in result.triples if t["predicate"] == "hasIndicatorObservation") == len(observation)


def test_disaggregation_dimensions_are_nodes_linked_to_their_observation(result):
    dimensions = _entity(result, "DisaggregationDimension")
    assert dimensions == ["Population Type Refugees and Asylum-seekers"]
    assert any(t["predicate"] == "hasDisaggregation" for t in result.triples)
    props = {
        p["property"]: p["value"]
        for p in result.properties
        if p["entity_type"] == "DisaggregationDimension"
    }
    assert props["dimensionAxis"] == "Population Type"
    assert props["dimensionCategory"] == "Refugees and Asylum-seekers"


def test_budget_transaction_and_document_records_become_facts(result):
    predicates = {t["predicate"] for t in result.triples}
    assert {"hasIndicator", "hasBudget", "hasDocumentLink", "hasTransaction"} <= predicates

    budget = _entity(result, "Budget")[0]
    budget_props = {p["property"]: p["value"] for p in result.properties if p["entity"] == budget}
    assert budget_props["budgetValue"] == "1000000"
    assert budget_props["budgetCurrency"] == "USD"
    assert budget_props["budgetPeriodStart"] == "2025-01-01"
    assert budget_props["budgetStatus"] == "2"

    transaction = "Transaction XM-DAC-41121-2025-AME-RB 22-GOV-DK-001"
    _entity(result, "IATITransaction")
    tx_props = {p["property"]: p["value"] for p in result.properties if p["entity"] == transaction}
    assert tx_props["transactionTypeCode"] == "11"
    assert tx_props["transactionValue"] == "953980"
    assert tx_props["transactionCurrency"] == "DKK"
    assert tx_props["providerOrgRef"] == "XM-DAC-3-1"

    document = _entity(result, "Document", "Annual Results Report")[0]
    doc_props = {p["property"]: p["value"] for p in result.properties if p["entity"] == document}
    assert doc_props["documentUrl"] == "https://example.org/report"
    assert doc_props["documentFormat"] == "text/html"
    assert doc_props["documentCategoryCode"] == "A08"
    assert doc_props["documentDate"] == "2026-05-08"


def test_the_extraction_is_wired_into_the_document_pipeline():
    document = ontology.load_authored_ontology()
    markdown, _note = xml_to_markdown(IATI_XML, "activities.xml")
    result = extract_document(markdown, document, mode="rules")
    assert result.method == "rules+xml"
    assert any(e["entity_type"] == "IATIActivity" for e in result.entities)
    assert any(e["entity_type"] == "Indicator" for e in result.entities)
    assert any(e["entity_type"] == "IndicatorObservation" for e in result.entities)
    # The long, clause-like indicator titles survive validation.
    assert any(e["entity_type"] == "Indicator" and len(e["name"]) > 80 for e in result.entities)
    assert [x for x in result.rejected if x.get("entity_type") == "Indicator"] == []


def test_indicator_validation_rule_accepts_measurement_definitions():
    title = (
        "04.1.2 Number of people who received counselling and/or information "
        "on voluntary repatriation"
    )
    assert validate_name(title, "Indicator").ok
    assert validate_name("1.1 Proportion of people with access to asylum", "Indicator").ok
    assert not validate_name("", "Indicator").ok
    assert not validate_name("x" * 400, "Indicator").ok
    assert not validate_name("42", "Indicator").ok


def test_a_different_ontology_is_matched_without_iati_specific_code():
    """The reader is schema-agnostic: classes and relationships come from the ontology."""
    custom_document = {
        "name": "Library Test",
        "entity_types": [
            {
                "name": "Book",
                "label": "Book",
                "parent": None,
                "properties": [
                    {"name": "pages", "label": "Pages", "datatype": "integer"},
                ],
                "relationships": [],
            },
            {
                "name": "Author",
                "label": "Author",
                "parent": None,
                "properties": [],
                "relationships": [],
            },
        ],
        "relationships": [
            {
                "name": "hasAuthor",
                "label": "has author",
                "from": "Book",
                "to": "Author",
                "cardinality": "many-to-many",
            }
        ],
        "global_properties": [],
        "concept_schemes": [],
    }
    xml = b"""<library>
      <book id="B1">
        <title><narrative>Dune</narrative></title>
        <author><narrative>Frank Herbert</narrative></author>
        <pages>412</pages>
      </book>
    </library>"""
    markdown, _note = xml_to_markdown(xml, "library.xml")
    custom_index = OntologyIndex.build(custom_document)
    assert xml_outline.looks_like_outline(markdown, custom_index)
    extracted = xml_outline.extract_outline(markdown, custom_index)
    assert {e["entity_type"] for e in extracted.entities} == {"Book", "Author"}
    assert any(e["name"] == "Dune" for e in extracted.entities)
    assert any(e["name"] == "Frank Herbert" for e in extracted.entities)
    assert any(
        t["predicate"] == "hasAuthor" and t["subject"] == "Dune" and t["object"] == "Frank Herbert"
        for t in extracted.triples
    )
    assert any(
        p["property"] == "pages" and p["value"] == "412" and p["entity"] == "Dune"
        for p in extracted.properties
    )


def test_every_fact_carries_its_source_element_as_evidence(result):
    """Structured facts have no prose quote, but they must name the element
    they were read from: 98k facts previously had no evidence at all."""
    assert result.properties
    assert all(p.get("evidence") for p in result.properties)
    assert all(p.get("evidence_status") == "unchecked" for p in result.properties)
    assert all(p.get("evidence_method") == "xml" for p in result.properties)


def test_a_fact_carries_the_date_of_the_element_it_came_from(result):
    actual = next(
        p for p in result.properties
        if p["property"] == "observationValue" and p["value"] == "10"
    )
    assert actual["fact_date"] == "2025-01-01"
    assert actual["valid_from"] == "2025-01-01"
    assert actual["valid_until"] == "2025-12-31"


def test_a_transaction_node_is_scoped_to_its_activity():
    """IATI transaction refs are local to an activity. Two activities using the
    same ref must produce two nodes, not one node with stacked values."""
    xml = b"""<?xml version="1.0" encoding="utf-8"?>
<iati-activities version="2.03">
  <iati-activity default-currency="USD" hierarchy="3">
    <iati-identifier>AAA</iati-identifier>
    <transaction ref="T1"><value currency="USD">10</value></transaction>
  </iati-activity>
  <iati-activity default-currency="USD" hierarchy="3">
    <iati-identifier>BBB</iati-identifier>
    <transaction ref="T1"><value currency="USD">20</value></transaction>
  </iati-activity>
</iati-activities>"""
    md, note = xml_to_markdown(xml, "two.xml")
    assert note is None
    idx = OntologyIndex.build(ontology.load_authored_ontology())
    res = xml_outline.extract_outline(md, idx)
    names = [e["name"] for e in res.entities if e["entity_type"] == "IATITransaction"]
    assert len(names) == 2, names
    assert len(set(names)) == 2
    for name in names:
        values = [p["value"] for p in res.properties if p["entity"] == name and p["property"] == "transactionValue"]
        assert len(values) == 1, (name, values)


def test_transaction_nodes_keep_the_full_activity_reference():
    """Cross-year re-reports differ only in the leading segments of the
    activity identifier. A shortened reference collapsed 2024 and 2025 payments
    into one node with stacked single-valued facts."""
    xml = b"""<?xml version="1.0" encoding="utf-8"?>
<iati-activities version="2.03">
  <iati-activity default-currency="USD" hierarchy="3">
    <iati-identifier>XM-DAC-41121-2024-ASO-PHL</iati-identifier>
    <transaction ref="5"><value currency="USD">71243</value></transaction>
  </iati-activity>
  <iati-activity default-currency="USD" hierarchy="3">
    <iati-identifier>XM-DAC-41121-2025-ASO-PHL</iati-identifier>
    <transaction ref="5"><value currency="USD">80230</value></transaction>
  </iati-activity>
</iati-activities>"""
    md, note = xml_to_markdown(xml, "years.xml")
    assert note is None
    idx = OntologyIndex.build(ontology.load_authored_ontology())
    res = xml_outline.extract_outline(md, idx)
    names = sorted(e["name"] for e in res.entities if e["entity_type"] == "IATITransaction")
    assert names == [
        "Transaction XM-DAC-41121-2024-ASO-PHL 5",
        "Transaction XM-DAC-41121-2025-ASO-PHL 5",
    ], names
    for name, value in zip(
        ["Transaction XM-DAC-41121-2024-ASO-PHL 5", "Transaction XM-DAC-41121-2025-ASO-PHL 5"],
        ["71243", "80230"],
    ):
        values = [p["value"] for p in res.properties if p["entity"] == name and p["property"] == "transactionValue"]
        assert values == [value], (name, values)


def test_a_ref_repeated_within_one_activity_is_still_two_nodes():
    xml = b"""<?xml version="1.0" encoding="utf-8"?>
<iati-activities version="2.03">
  <iati-activity default-currency="USD" hierarchy="3">
    <iati-identifier>AAA</iati-identifier>
    <transaction ref="T1"><value currency="USD">10</value></transaction>
    <transaction ref="T1"><value currency="USD">20</value></transaction>
  </iati-activity>
</iati-activities>"""
    md, note = xml_to_markdown(xml, "one.xml")
    assert note is None
    idx = OntologyIndex.build(ontology.load_authored_ontology())
    res = xml_outline.extract_outline(md, idx)
    names = [e["name"] for e in res.entities if e["entity_type"] == "IATITransaction"]
    assert len(names) == 2 and len(set(names)) == 2, names
    for name in names:
        values = [p["value"] for p in res.properties if p["entity"] == name and p["property"] == "transactionValue"]
        assert len(values) == 1, (name, values)


def test_an_unreferenced_transaction_keeps_the_full_activity_reference():
    """A transaction without a ref falls through the generic child-naming
    branch. Its parent reference must be kept whole too, or the same cross-year
    collapse happens for unreferenced payments."""
    xml = b"""<?xml version="1.0" encoding="utf-8"?>
<iati-activities version="2.03">
  <iati-activity default-currency="USD" hierarchy="3">
    <iati-identifier>XM-DAC-41121-2024-ASO-PHL</iati-identifier>
    <title><narrative>UNHCR Philippines 2024</narrative></title>
    <transaction><transaction-type code="11"/><value currency="USD">10</value></transaction>
  </iati-activity>
  <iati-activity default-currency="USD" hierarchy="3">
    <iati-identifier>XM-DAC-41121-2025-ASO-PHL</iati-identifier>
    <title><narrative>UNHCR Philippines 2025</narrative></title>
    <transaction><transaction-type code="11"/><value currency="USD">20</value></transaction>
  </iati-activity>
</iati-activities>"""
    md, note = xml_to_markdown(xml, "unreferenced.xml")
    assert note is None
    idx = OntologyIndex.build(ontology.load_authored_ontology())
    res = xml_outline.extract_outline(md, idx)
    names = sorted(e["name"] for e in res.entities if e["entity_type"] == "IATITransaction")
    assert names == [
        "Transaction XM-DAC-41121-2024-ASO-PHL 1",
        "Transaction XM-DAC-41121-2025-ASO-PHL 1",
    ], names
