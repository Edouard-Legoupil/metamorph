"""Unit tests for the KB extraction engine.

These are the regression net for the defect that motivated the module: the KB
pipeline had no extraction step, so a real document produced no graph facts.
Each test exercises one deterministic pass against a small ontology fixture.
"""

from __future__ import annotations

import pytest

from app.services.kb.extraction import OntologyIndex, extract_document


@pytest.fixture()
def ontology():
    return {
        "name": "test",
        "entity_types": [
            {
                "name": "Country",
                "label": "Country",
                "properties": [
                    {"name": "population", "label": "Population", "datatype": "integer"},
                    {"name": "iso3", "label": "ISO3", "datatype": "string"},
                ],
                "relationships": [],
            },
            {
                "name": "Donor",
                "label": "Donor",
                "properties": [
                    {"name": "donorType", "label": "Donor Type", "datatype": "string"}
                ],
                "relationships": [],
            },
            {
                "name": "Operation",
                "label": "Operation",
                "properties": [
                    {"name": "budgetUsd", "label": "Budget (USD)", "datatype": "decimal"}
                ],
                "relationships": [],
            },
            {
                "name": "Region",
                "label": "Region",
                "properties": [],
                "relationships": [],
            },
        ],
        "relationships": [
            {"name": "funds", "label": "funds", "from": "Donor", "to": "Operation"},
            {"name": "locatedIn", "label": "located in", "from": "Country", "to": "Region"},
        ],
        "global_properties": [],
    }


def test_table_becomes_property_facts(ontology):
    text = """
## Country: Kenya

| Name | Population | ISO3 |
|---|---|---|
| Kenya | 55,100,586 | KEN |
| Uganda | 48,582,334 | UGA |
"""
    result = extract_document(text, ontology, document_title="Kenya profile")

    assert result.method == "rules"
    assert result.degraded is None
    pairs = {(f["entity"], f["property"], f["value"]) for f in result.properties}
    assert ("Kenya", "population", "55,100,586") in pairs
    assert ("Uganda", "iso3", "UGA") in pairs
    # The declared datatype wins over inference.
    population = next(f for f in result.properties if f["property"] == "population")
    assert population["datatype"] == "integer"


def test_key_value_lines_under_typed_heading(ontology):
    text = """
## Donor: ECHO

Donor Type: Institutional
Population: 12
"""
    result = extract_document(text, ontology, document_title="ECHO")
    facts = {(f["entity"], f["property"], f["value"]) for f in result.properties}
    assert ("ECHO", "donorType", "Institutional") in facts
    # `Population` is not a Donor property, so it must be reported, not attached.
    assert any(u["label"] == "Population" for u in result.unmapped)


def test_definition_sentence_creates_typed_entity(ontology):
    result = extract_document(
        "Uganda is a country in East Africa.",
        ontology,
        document_title="note",
    )
    assert {"name": "Uganda", "entity_type": "Country"} in [
        {"name": e["name"], "entity_type": e["entity_type"]} for e in result.entities
    ]


def test_a_prose_relation_is_not_guessed_by_default(ontology):
    """Prose relations are off by default, and this pins the reason.

    A regex cannot tell a statement from a fragment. On a real corpus it
    produced 139 edges of which about four were true — "Due to the increase
    comparedTo Class I systems", "Faso targeting mainly nomad refugees partOf
    Mali". Two names in a sentence is not a relationship; it is two names in a
    sentence.
    """
    result = extract_document(
        "USAID funds the 2024 HIP.",
        ontology,
        document_title="funding note",
    )
    assert result.triples == []
    # The names are still found — the sentence is not without value.
    names = {entity["name"] for entity in result.entities}
    assert any("USAID" in name for name in names)


def test_a_prose_relation_can_be_enabled_and_then_needs_established_operands(
    ontology, monkeypatch
):
    """When an operator opts in, the operand rule still applies.

    Both operands must be things the document establishes, not substrings the
    pattern captured, or the edge is a fragment with a verb in the middle.
    """
    from app.services.kb import extraction as module

    monkeypatch.setattr(module, "PROSE_RELATIONS_ENABLED", True)

    fragment = extract_document(
        "Due to the increase comparedTo Class I systems.",
        ontology,
        document_title="fragment",
    )
    assert fragment.triples == [], "neither operand is an established entity"

    declared = extract_document(
        "## Donor: USAID\n\n## Operation: 2024 HIP\n\nUSAID funds the 2024 HIP.",
        ontology,
        document_title="declared",
    )
    assert declared.triples, "two established entities make the edge usable"
    assert declared.triples[0]["predicate"] == "funds"


def test_unknown_table_column_is_reported_as_unmapped(ontology):
    text = """
## Country: Kenya

| Name | Population | Mystery Column |
|---|---|---|
| Kenya | 55,100,586 | x |
"""
    result = extract_document(text, ontology, document_title="t")
    assert any(
        u["kind"] == "property" and u["label"] == "Mystery Column" for u in result.unmapped
    )


def test_llm_mode_degrades_to_rules_without_a_server(ontology, monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    result = extract_document(
        "## Country: Kenya\n\nPopulation: 1,000\n",
        ontology,
        document_title="t",
        mode="llm",
    )
    assert result.method == "rules"
    assert result.degraded and "llm" in result.degraded.lower()
    assert any(f["property"] == "population" for f in result.properties)


def test_empty_ontology_is_reported_not_crashed():
    result = extract_document("Kenya is a country.", {"entity_types": []})
    assert result.is_empty()
    assert result.degraded


def test_key_value_without_section_terminates(ontology):
    """Regression: the line loop must advance on every branch."""
    result = extract_document(
        "Population: 10\nPopulation: 20\n", ontology, document_title="t"
    )
    # No typed section, so nothing can be attached; the call must simply return.
    assert result.properties == []


def test_ontology_index_maps_labels_and_identifiers(ontology):
    index = OntologyIndex.build(ontology)
    assert index.type_name("country") == "Country"
    assert index.property_for("Budget (USD)", "Operation")[0] == "budgetUsd"
    # A Country-only property must not attach to a Donor.
    assert index.property_for("Population", "Donor") is None
    # Untyped and unique: it resolves.
    assert index.property_for("Population", None)[0] == "population"


def test_relation_operands_are_short_noun_phrases(ontology, monkeypatch):
    """A clause is not a node name.

    Regression: an unbounded capture turned "the EU funds the Kakuma WASH
    project, implemented by a Kenyan NGO partner" into two entities whose names
    were whole clauses.
    """
    from app.services.kb import extraction as module

    monkeypatch.setattr(module, "PROSE_RELATIONS_ENABLED", True)
    a, b = "European Union", "Kakuma WASH Project"
    text = (
        f"## Donor: {a}\n\n## Operation: {b}\n\n"
        f"{a} funds the {b}, implemented by a Kenyan NGO partner."
    )
    result = extract_document(text, ontology, document_title="t")
    assert result.triples, "the relationship must still be found"
    triple = result.triples[0]
    assert triple["subject"] == a
    assert len(triple["object"].split()) <= 6
    assert "implemented" not in triple["object"]


def test_trailing_prepositional_phrase_is_trimmed(ontology):
    from app.services.kb.extraction import _trim_name

    assert _trim_name("Kakuma in 2024") == "Kakuma"
    assert _trim_name("the European Union") == "European Union"
    assert _trim_name("Kenya, which hosts refugees") == "Kenya"


# ----------------------------------------------------------------------
# A clause is not a node name
# ----------------------------------------------------------------------
_FRAGMENTS = [
    # Each of these was a real node in a production corpus, extracted from prose
    # by a relation regex whose operands are bounded to 60 characters — which a
    # clause fits inside. They were all typed as the ontology root, so nothing
    # downstream could tell them from a real entity, and the merge queue paired
    # them with each other.
    "Each such special operation directly",
    "In Asia",
    "Pre-eclampsia is a hypertensive disorder that",
    "Russians' ability",
    "UNHCR workforce management and how it",
    # A finite verb mid-phrase: the operands are a noun phrase plus a clause.
    "Addis Ababa is only 2 percent",
    "World Bank funding will help cover",
    "Contingency planning is an integral",
]

_REAL_NAMES = [
    # Names that must survive: they contain the words the guards look for
    # (for, of, and, a leading capitalised word) but are noun phrases.
    "Cash",
    "Country Offices",
    "General Protection",
    "Title Vision 2030",
    "Cash for Work",
    "Ministry of Health",
    "Doctors Without Borders",
    "Water and Sanitation",
    "Kakuma",
    "Italy",
    "United Nations High Commissioner for Refugees",
    "Kenya WASH Programme Evaluation 2024",
]


def test_a_sentence_fragment_is_not_a_plausible_name():
    from app.services.kb.extraction import _plausible_name

    for fragment in _FRAGMENTS:
        assert not _plausible_name(fragment), fragment


def test_real_names_are_not_rejected_as_fragments():
    """Precision matters more than recall here.

    A guard that rejects real names loses knowledge silently, which is worse than
    keeping one fragment: the fragment is visible and can be merged or deleted,
    where a missing entity is simply absent.
    """
    from app.services.kb.extraction import _plausible_name

    for name in _REAL_NAMES:
        assert _plausible_name(name), name


def test_prose_with_a_relation_verb_yields_no_clause_operand(monkeypatch):
    """The sentence that produced two fragments in production.

    Reproduces the exact shape: a relation declared on the ontology **root**
    (``affects``, domain and range ``Entity``) matched across a clause boundary,
    so the operands were "Pre-eclampsia is a hypertensive disorder that" and
    "In Asia". Neither is a name, and both became nodes in the graph.

    Run with prose relations enabled, because that is the configuration in which
    the failure appeared. The point is that the guard holds there — and with the
    feature off, as it ships, nothing is produced at all.
    """
    from app.services.kb import extraction as module

    monkeypatch.setattr(module, "PROSE_RELATIONS_ENABLED", True)
    root_typed = {
        "name": "root-typed",
        "entity_types": [
            {"name": "Entity", "label": "Entity", "properties": [], "relationships": []}
        ],
        "relationships": [
            {"name": "affects", "label": "affects", "from": "Entity", "to": "Entity"}
        ],
        "global_properties": [],
    }
    text = (
        "Pre-eclampsia is a hypertensive disorder that affects In Asia and Africa, "
        "it accounts for a large share of maternal deaths."
    )
    result = extract_document(text, root_typed, document_title="pre-eclampsia")

    # The correct outcome is *no* fact: both operands are fragments, so the
    # match is discarded rather than recorded with a clause as a node name.
    names = [entity["name"] for entity in result.entities]
    names += [side for triple in result.triples for side in (triple["subject"], triple["object"])]
    for name in names:
        assert not name.lower().endswith(" that"), name
        assert not name.lower().startswith("in "), name
    assert not any(
        triple["subject"].lower().endswith(" that") for triple in result.triples
    ), result.triples

    # And the emptiness above is the guard at work, not a fixture that cannot
    # extract at all: the same ontology over a sentence whose operands are
    # established entities yields the triple.
    clean = extract_document(
        "## Entity: Flooding\n\nFlooding affects Kakuma.", root_typed, document_title="clean"
    )
    assert clean.triples, "the fixture must be able to produce a fact"
    assert clean.triples[0]["subject"] == "Flooding"
    assert clean.triples[0]["object"] == "Kakuma"


def test_a_bare_quantity_is_not_a_plausible_name():
    """A measurement is a value, not a node.

    "99 million" and "84 million" were both entities in a real corpus — two
    numbers in a funding table — and the merge queue then proposed merging one
    into the other, because they are, as strings, very similar.
    """
    from app.services.kb.extraction import _plausible_name

    for quantity in ["99 million", "84 million", "100.ODA", "12 percent"]:
        assert not _plausible_name(quantity), quantity


def test_a_dated_name_survives_the_quantity_guard():
    """The guard is narrow on purpose: it must not reject a real name.

    A quantity phrase that names something ("109 States") and a dated title
    ("2024 Global Report") are wrong in other ways, and a heuristic that guesses
    at them starts rejecting real names.
    """
    from app.services.kb.extraction import _plausible_name

    for name in ["109 States", "2024 Global Report", "12 million people reached by 2024"]:
        assert _plausible_name(name), name


# ----------------------------------------------------------------------
# An unmapped signal is a field, not a sentence
# ----------------------------------------------------------------------
def test_prose_before_a_colon_is_not_reported_as_a_field(ontology):
    """The refinement loop asked a curator to add a sentence to the ontology.

    "This indicator is primarily associated with Outcome Area 11" was recorded
    as an unmapped property, then queued as an ontology change — a vocabulary
    edit nobody could act on. A real column ("Age", "Custodians") still is.
    """
    text = """
## Country: Kenya

This indicator is primarily associated with Outcome Area 11: 4.2 million.
Age: 18-59
"""
    result = extract_document(text, ontology, document_title="indicator sheet")
    labels = {signal["label"] for signal in result.unmapped}
    assert "Age" in labels, "a real field name must still be reported"
    assert not any("primarily associated" in label for label in labels), labels


def test_an_unmapped_column_records_the_type_it_was_read_under(ontology):
    """A column in a Country table is evidence about Country, not about Entity.

    Without the type, the refinement loop proposed attaching every unresolved
    column to the abstract root — "add 'Reviewer Comments' to every Entity" —
    which is a schema change nobody can judge.
    """
    text = """
## Country: Kenya

| Name | Voter Turnout |
|---|---|
| Kenya | 71% |
"""
    result = extract_document(text, ontology, document_title="kenya")
    signal = next(u for u in result.unmapped if u["label"] == "Voter Turnout")
    assert signal.get("entity_type") == "Country"


# ----------------------------------------------------------------------
# The model reply must fit
# ----------------------------------------------------------------------
def test_a_truncated_reply_is_retried_with_a_smaller_budget(ontology, monkeypatch):
    """7 of 12 documents came back truncated and were silently thrown away.

    With no stated budget the model wrote until the token cap, the JSON ended
    mid-string, the parse failed, and the document degraded to rules — the cost
    paid and nothing learned. A reply that reports ``finish_reason: length`` is
    now detected, and one retry asks for less.
    """
    import httpx

    from app.services.kb import extraction

    attempts = []

    class Response:
        def __init__(self, payload, finish_reason):
            self.status_code = 200
            self._payload = payload
            self._finish = finish_reason

        def json(self):
            return {
                "choices": [
                    {
                        "message": {"content": self._payload},
                        "finish_reason": self._finish,
                    }
                ]
            }

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, headers=None, json=None):
            attempts.append(json["messages"][1]["content"])
            if len(attempts) == 1:
                return Response('{"entities":[{"name":"Kakuma"', "length")
            return Response(
                '{"entities":[{"name":"Kenya","entity_type":"Country"}],'
                '"triples":[],"properties":[]}',
                "stop",
            )

    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(httpx, "Client", Client)

    result = extraction.extract_document(
        "Kakuma", ontology, document_title="d", mode="llm"
    )
    assert len(attempts) == 2, "a truncated reply must be retried once"
    # The retry asks for less.
    first = attempts[0]
    second = attempts[1]
    assert "at most 20 entities" in first
    assert "at most 10 entities" in second
    assert any(e["name"] == "Kenya" for e in result.entities)


def test_a_hyphenated_heading_is_not_a_type_declaration(ontology):
    """`## budget-line (5) — X` is a heading about budget-lines, not a `Budget`.

    The generic "Type — Name" rule split on the hyphen, read "budget" as the
    type — which is a real ontology type, so the declaration was accepted — and
    took "line (5) — The UN Refugee Agency" as the name. Downstream the name
    check rejected it for starting in lower case, so every structured XML record
    file produced a handful of rejected entities per document.
    """
    text = """
## budget-line (5) — The UN Refugee Agency

- **budget-line** (ref: 1): Refugee programme
"""
    result = extract_document(text, ontology, document_title="organisation")

    names = {(entity["name"], entity["entity_type"]) for entity in result.entities}
    assert not any(name.lower().startswith("line ") for name, _ in names)
    assert ("line (5) — The UN Refugee Agency", "Budget") not in names


def test_a_spaced_dash_still_declares_a_type(ontology):
    """The rule tightened to "a free-standing dash separates"; this must survive."""
    text = """
## Country — Kenya

Population: 55100586
"""
    result = extract_document(text, ontology, document_title="Kenya")

    assert any(
        entity["name"] == "Kenya" and entity["entity_type"] == "Country"
        for entity in result.entities
    )


# ----------------------------------------------------------------------
# The model pass: coverage, dates, and when it is consulted at all
# ----------------------------------------------------------------------
class _StubClient:
    """An OpenAI-compatible endpoint that answers, and records what it was asked.

    The registry is a class attribute so a test can inspect every request after
    the call returns, and per-request replies can be queued when the shape of the
    answer matters.
    """

    requests: list = []
    replies: list = []

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, headers=None, json=None):
        type(self).requests.append(json)

        class Response:
            status_code = 200

            def json(self):
                content = _StubClient.replies.pop(0) if _StubClient.replies else (
                    '{"entities":[],"triples":[],"properties":[]}'
                )
                return {
                    "choices": [
                        {"message": {"content": content}, "finish_reason": "stop"}
                    ]
                }

        return Response()


@pytest.fixture()
def stub_llm(monkeypatch):
    """Point the model pass at the stub and reset what it remembers."""
    import httpx

    from app.services.kb import extraction

    _StubClient.requests = []
    _StubClient.replies = []
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(httpx, "Client", _StubClient)
    # Deterministic budgets so an operator's environment cannot change the tests.
    monkeypatch.setattr(extraction, "LLM_CHUNK_TOKENS", 120)
    monkeypatch.setattr(extraction, "LLM_MAX_CHUNKS", 50)
    monkeypatch.setattr(extraction, "LLM_DOC_BUDGET_SECONDS", 600.0)
    monkeypatch.setattr(extraction, "RULES_MIN_TRIPLES", 5)
    return _StubClient


_COUNTRIES = ["Kenya", "Uganda", "Tanzania", "Rwanda", "Burundi", "Somalia"]


def _numbered_document(sections: int = 4) -> str:
    """Markdown the rules pass cannot turn into a fact.

    A typed heading plus a paragraph of prose: the rules pass declares the entity
    and finds no property, which is the exact shape of the real corpus.
    """
    parts = []
    for index in range(sections):
        country = _COUNTRIES[index % len(_COUNTRIES)]
        parts.append(
            f"## Country: {country}\n\n"
            f"{country} reported a caseload of {1000 * (index + 1)} people "
            f"in the year 202{index + 1}, according to the country office.\n\n"
            + ("Background narrative without figures. " * 20)
            + "\n"
        )
    return "\n".join(parts)


def test_auto_mode_consults_the_model_when_rules_found_only_names(ontology, stub_llm):
    """Names are not facts, and the model must be asked when they are all we have.

    Measured on a real corpus: the rules pass declared 56,723 entities and 149
    relationships across 3,168 documents while producing no property value at
    all. Because a declared name made the result non-empty, ``auto`` treated the
    pass as a success and the model was never consulted on the prose — which is
    why nothing was ever available to compare.
    """
    result = extract_document(
        _numbered_document(2), ontology, document_title="regions", mode="auto"
    )

    assert stub_llm.requests, "auto mode must ask the model when rules found no facts"
    assert result.entities or result.rejected, "the rules pass still reads the headings"
    assert "llm" in result.method


def test_auto_mode_keeps_rules_when_they_produced_facts(ontology, stub_llm):
    """The cheap pass is accepted when it actually produced facts."""
    text = "## Country: Kenya\n\n| Name | ISO3 |\n|---|---|\n| Kenya | KEN |\n"
    result = extract_document(text, ontology, document_title="kenya", mode="auto")

    assert result.properties, "the table pass states a fact"
    assert stub_llm.requests == [], "no model call is needed when rules succeeded"


def test_a_long_document_is_read_chunk_by_chunk(ontology, stub_llm):
    """The 8,000-character excerpt capped recall at the opening pages.

    A 794,000-character evaluation was read for 1% of itself. The pass now walks
    the chunker's output, so a document whose facts sit deeper is at least
    reachable, and the share actually read is reported.
    """
    stub_llm.replies = [
        '{"entities":[],"triples":[],"properties":[{"entity":"Kenya",'
        '"entity_type":"Country","property":"population","value":"1000",'
        '"fact_date":"2021-12-31"}]}'
    ]
    text = _numbered_document(6)
    result = extract_document(text, ontology, document_title="regions", mode="llm")

    assert len(stub_llm.requests) > 1, "one request per chunk, not one per document"
    assert result.coverage["chunks_read"] > 1
    assert result.coverage["coverage"] >= 0.5
    assert result.coverage["chars_read"] <= result.coverage["chars_total"]
    # Every request is bounded, which is what keeps a request-timeout from
    # silently turning the whole document into the rules result.
    for request in stub_llm.requests:
        prompt = request["messages"][1]["content"]
        assert len(prompt) < 20_000
    assert result.properties


def test_the_date_a_value_holds_is_carried_onto_the_fact(ontology, stub_llm):
    """Without a validity date two sources can never be compared.

    Every one of the 37,193 facts in a real instance had no date, so the
    contradiction rule — same entity, same property, same date, different values
    — could never fire. The model is asked for the date the value holds, and that
    date reaches the stored fact.
    """
    stub_llm.replies = [
        '{"entities":[],"triples":[],"properties":['
        '{"entity":"Kenya","entity_type":"Country","property":"population",'
        '"value":"55100586","fact_date":"2024-11-30","confidence":0.9}]}'
    ]
    text = "## Country: Kenya\n\nProse that states nothing the rules pass can use.\n"
    result = extract_document(text, ontology, document_title="kenya", mode="llm")

    facts = [fact for fact in result.properties if fact["property"] == "population"]
    assert facts, f"expected the property fact, got {result.properties}"
    assert facts[0]["fact_date"] == "2024-11-30"


def test_a_period_is_not_a_date(ontology, stub_llm):
    """"August-October 2026" cannot be compared with another period.

    Coercing it to a boundary date would invent the very fact the comparison
    rests on, so it is dropped and the fact stays undated.
    """
    stub_llm.replies = [
        '{"entities":[],"triples":[],"properties":['
        '{"entity":"Kenya","entity_type":"Country","property":"population",'
        '"value":"55100586","fact_date":"August-October 2026"}]}'
    ]
    text = "## Country: Kenya\n\nProse with no rule-usable fact at all.\n"
    result = extract_document(text, ontology, document_title="kenya", mode="llm")

    facts = [fact for fact in result.properties if fact["property"] == "population"]
    assert facts and facts[0]["fact_date"] is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2024-11-30", "2024-11-30"),
        ("2024-11", "2024-11"),
        ("2024", "2024"),
        ("30 November 2024", "2024-11"),
        ("November 2024", "2024-11"),
        ("Nov 2024", "2024-11"),
        ("August-October 2026", None),
        ("Q3 2026", None),
        ("as of mid-2025", None),
        ("", None),
        (None, None),
        ("2024-13-01", None),
    ],
)
def test_fact_date_normalisation(raw, expected):
    from app.services.kb.extraction import _normalise_fact_date

    assert _normalise_fact_date(raw) == expected


def test_a_continuation_chunk_is_sent_with_its_section_heading(ontology, stub_llm):
    """The model must know which section an orphan chunk belongs to.

    A section that overflows the chunk budget carried its heading only in the
    first chunk; later chunks arrived as bare paragraphs. The heading travels
    with the chunk label rather than being stamped into the indexed text.
    """
    narrative = (
        "The situation remained fluid throughout the reporting period and "
        "partners reported access constraints. " * 30
    )
    text = f"## Country: Kenya\n\nPopulation: 55100586\n\n{narrative}\n"
    result = extract_document(text, ontology, document_title="kenya", mode="llm")

    assert result
    prompts = [request["messages"][1]["content"] for request in stub_llm.requests]
    assert len(prompts) > 1, "the narrative must overflow one chunk"
    titled = [p for p in prompts if "TITLE=" in p]
    assert any("## Country: Kenya" in p for p in titled[1:]), (
        "a continuation chunk must be labelled with its section heading"
    )


# ----------------------------------------------------------------------
# Per-document extraction parameters
# ----------------------------------------------------------------------
def test_document_params_validation_and_specs():
    from app.services.kb import extraction

    assert extraction.normalise_document_params(
        {"llm_max_chunks": "12", "gazetteer": "off", "mode": "LLM", "llm_budget_seconds": "30"}
    ) == {
        "llm_max_chunks": 12,
        "gazetteer": False,
        "mode": "llm",
        "llm_budget_seconds": 30.0,
    }
    assert extraction.normalise_document_params({"llm_max_chunks": ""}) == {}
    # 0 / "auto" mean auto for the two derived budgets; a negative is still invalid.
    assert extraction.normalise_document_params(
        {"llm_max_chunks": 0, "llm_budget_seconds": "auto"}
    ) == {"llm_max_chunks": 0, "llm_budget_seconds": 0.0}
    for bad in (
        {"llm_max_chunks": -1},
        {"llm_max_chunks": "abc"},
        {"mode": "nonsense"},
        {"gazetteer": "maybe"},
        {"not_a_parameter": 1},
    ):
        with pytest.raises(ValueError):
            extraction.normalise_document_params(bad)

    specs = {spec["key"]: spec for spec in extraction.param_specs()}
    assert specs["llm_max_chunks"]["default"] == extraction.LLM_MAX_CHUNKS
    assert specs["llm_max_chunks"].get("auto") is True
    assert specs["llm_budget_seconds"].get("auto") is True
    assert specs["mode"]["choices"] == ["auto", "rules", "llm"]
    assert specs["gazetteer"]["type"] == "bool"


def test_document_params_override_chunk_budget_and_are_recorded(ontology, stub_llm):
    from app.services.kb import extraction

    stub_llm.replies = [
        '{"entities":[],"triples":[],"properties":[{"entity":"Kenya",'
        '"entity_type":"Country","property":"population","value":"1000"}]}'
    ]
    text = _numbered_document(6)
    result = extract_document(
        text,
        ontology,
        document_title="regions",
        mode="llm",
        params={"llm_max_chunks": 1, "gazetteer": False},
    )
    assert len(stub_llm.requests) == 1, "the per-document chunk cap must bind"
    assert result.coverage["chunks_read"] == 1
    assert result.params["llm_max_chunks"] == 1
    assert result.params["gazetteer"] is False
    assert not any(entity.get("basis") == "gazetteer" for entity in result.entities)
    records = result.coverage["chunk_records"]
    assert len(records) == 1
    assert records[0]["status"] == "ok"
    assert records[0]["properties"] == 1
    assert result.as_dict()["params"]["llm_max_chunks"] == 1


def test_chunk_records_cover_every_attempted_chunk(ontology, stub_llm):
    stub_llm.replies = ['{"entities":[],"triples":[],"properties":[]}']
    result = extract_document(
        _numbered_document(6), ontology, document_title="regions", mode="llm", params={"llm_max_chunks": 2}
    )
    records = result.coverage["chunk_records"]
    assert len(records) == 2
    assert {record["status"] for record in records} <= {"ok", "failed"}
    assert all("chunk_index" in record and "chars" in record for record in records)


def test_auto_chunk_ceiling_reads_every_chunk_and_records_the_derived_values(ontology, stub_llm):
    """0 (the default) means auto: a 60-chunk document is no longer cut at 40.

    The old 40-chunk default was a deployment-wide guess; the derived ceiling is
    the document's own chunk count, and the time budget is derived from the
    measured per-chunk latency so the ceiling cannot be raised without the
    budget that covers it.
    """
    from app.services.kb import extraction

    stub_llm.replies = ['{"entities":[],"triples":[],"properties":[]}']
    result = extract_document(
        _numbered_document(60),
        ontology,
        document_title="long",
        mode="llm",
        params={"llm_max_chunks": 0, "llm_budget_seconds": 0},
        seconds_per_chunk=2.0,
    )
    coverage = result.coverage
    assert coverage["chunks"] > 40, "fixture must exceed the old fixed ceiling"
    assert coverage["chunks_read"] == coverage["chunks"]
    assert result.degraded is None
    assert result.params["llm_max_chunks"] == coverage["chunks"]
    assert coverage["auto_resolved"] == {"llm_max_chunks": True, "llm_budget_seconds": True}
    assert coverage["seconds_per_chunk"] == 2.0
    expected_budget = max(60.0, round(coverage["chunks"] * 2.0 * 1.25))
    assert abs(coverage["budget_seconds"] - expected_budget) <= 1.0
    assert abs(result.params["llm_budget_seconds"] - coverage["budget_seconds"]) <= 1.0


def test_auto_budget_is_bounded_by_the_cap(ontology, stub_llm, monkeypatch):
    from app.services.kb import extraction

    stub_llm.replies = ['{"entities":[],"triples":[],"properties":[]}']
    monkeypatch.setattr(extraction, "LLM_AUTO_BUDGET_CAP_SECONDS", 100.0)
    result = extract_document(
        _numbered_document(30),
        ontology,
        document_title="long",
        mode="llm",
        params={"llm_max_chunks": 0, "llm_budget_seconds": 0},
        seconds_per_chunk=10.0,
    )
    assert result.coverage["budget_seconds"] == 100.0
    assert result.params["llm_budget_seconds"] == 100.0


def test_an_explicit_chunk_ceiling_still_binds(ontology, stub_llm):
    stub_llm.replies = ['{"entities":[],"triples":[],"properties":[]}']
    result = extract_document(
        _numbered_document(6),
        ontology,
        document_title="regions",
        mode="llm",
        params={"llm_max_chunks": 2},
    )
    assert result.coverage["chunks_read"] == 2
    assert result.coverage["truncated"] is True
    assert "chunk ceiling is set to 2" in (result.degraded or "")
    assert result.coverage["auto_resolved"]["llm_max_chunks"] is False


def test_coverage_reports_chunk_share_separately_from_character_share(ontology, stub_llm):
    stub_llm.replies = ['{"entities":[],"triples":[],"properties":[]}']
    result = extract_document(
        _numbered_document(6),
        ontology,
        document_title="regions",
        mode="llm",
        params={"llm_max_chunks": 2},
    )
    coverage = result.coverage
    assert coverage["chunks_coverage"] == round(2 / coverage["chunks"], 3)
    assert 0.0 < coverage["coverage"] <= 1.0


def test_extraction_seconds_per_chunk_uses_the_median_of_recent_calls(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.models.sql.kb import KBBase, KBInstance, KBLlmUsage
    from app.services.kb import usage

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    db.add(instance)
    db.commit()
    for latency in (10_000, 30_000, 50_000, 90_000):
        db.add(
            KBLlmUsage(
                instance_id=instance.id,
                operation="extraction",
                model="m",
                prompt_tokens=1,
                completion_tokens=1,
                latency_ms=latency,
                status="ok",
            )
        )
    # A failed call and a non-extraction call must not skew the estimate.
    db.add(
        KBLlmUsage(
            instance_id=instance.id,
            operation="extraction",
            model="m",
            prompt_tokens=1,
            completion_tokens=1,
            latency_ms=600_000,
            status="failed",
        )
    )
    db.add(
        KBLlmUsage(
            instance_id=instance.id,
            operation="judge",
            model="m",
            prompt_tokens=1,
            completion_tokens=1,
            latency_ms=500_000,
            status="ok",
        )
    )
    db.commit()
    assert usage.extraction_seconds_per_chunk(db, instance.id) == 40.0
    db.close()
    engine.dispose()


def test_extraction_seconds_per_chunk_is_none_without_samples(tmp_path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.models.sql.kb import KBBase, KBInstance
    from app.services.kb import usage

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="KB", slug="kb", database_name="kb")
    db.add(instance)
    db.commit()
    assert usage.extraction_seconds_per_chunk(db, instance.id) is None
    db.close()
    engine.dispose()


def test_extraction_goes_through_the_llm_seam_so_usage_is_recorded(ontology, monkeypatch):
    """Regression: the model pass posted to /chat/completions with httpx directly,
    bypassing llm.chat — the one place kb_llm_usage is written. Thousands of
    extraction tokens were spent and the usage panel reported 0 calls."""
    from app.services.kb import extraction, llm

    calls = []

    class FakeCompletion:
        text = '{"entities":[],"triples":[],"properties":[]}'
        model = "stub"
        prompt_tokens = 10
        completion_tokens = 5
        estimated = False
        latency_ms = 1
        raw = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}

    def fake_chat(messages, **kwargs):
        calls.append(kwargs)
        return FakeCompletion()

    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setattr(extraction, "_llm_available", lambda: True)
    monkeypatch.setattr(llm, "chat", fake_chat)

    extraction.extract_document(
        "Kakuma hosts refugees from Somalia.",
        ontology,
        document_title="d",
        mode="llm",
        instance_id="kbi_test",
        actor="tester",
    )
    assert calls, "the model pass must call llm.chat"
    assert calls[0]["operation"] == "extraction"
    assert calls[0]["instance_id"] == "kbi_test"
    assert calls[0]["actor"] == "tester"
