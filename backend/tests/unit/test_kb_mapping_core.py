"""Frameworks, document scoring and section selection, against a real schema.

These run on SQLite rather than the per-instance PostgreSQL: the logic under test
is repository and validation behaviour, not pgvector. Using the model metadata
means the tables are the ones the migration creates, so a column the mapper
writes but the model lacks fails here rather than in production.

The model itself is stubbed at ``mapper._call_model`` — the seam that talks to
``llm.chat`` — so no test depends on an endpoint. What is *not* stubbed is
validation: a reply that omits a component, names an unknown one, or carries a
quote that is not in the text is exercised exactly as it would be live.
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.kb import frameworks, mapper, section_select


@pytest.fixture()
def kb(tmp_path):
    from app.models.sql.kb import KBBase, KBInstance

    engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'kb.db'}")
    KBBase.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    instance = KBInstance(name="Test KB", slug="test-kb", database_name="test_kb")
    db.add(instance)
    db.commit()
    db.refresh(instance)
    try:
        yield db, instance
    finally:
        db.close()
        engine.dispose()


def _document(db, instance, text=None, title="Report"):
    from app.models.sql.kb import KBRegistryDocument

    text = text or (
        "# Findings\n\nCoverage rose in 2024 by twelve percent across the region. "
        "Households reported better access to services than in the previous year."
    )
    doc = KBRegistryDocument(
        instance_id=instance.id,
        canonical_url=f"https://example.org/{title.lower().replace(' ', '-')}",
        content_hash=f"hash-{title}",
        title=title,
        content_text=text,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def _chunks(db, instance, document, rows):
    from app.models.sql.kb import KBChunk

    out = []
    for index, (section_type, content) in enumerate(rows):
        chunk = KBChunk(
            instance_id=instance.id,
            document_id=document.id,
            chunk_index=index,
            content=content,
            section_type=section_type,
        )
        db.add(chunk)
        out.append(chunk)
    db.commit()
    return out


def _published_framework(db, instance, specs, links=None, name="Test framework"):
    created = frameworks.create_framework(db, instance, name=name)
    frameworks.add_components(db, instance, created["id"], specs, links=links)
    return frameworks.publish(db, instance, created["id"])


def _fake_model(score_by_code, quote="Coverage rose in 2024 by twelve percent"):
    """A stand-in for ``mapper._call_model`` that answers for every component."""

    def call(*, rubric, components_md, text, instance_id, model, actor):
        codes = [
            line.split(":", 1)[0].lstrip("# ").strip()
            for line in components_md.splitlines()
            if line.startswith("## ")
        ]
        return (
            {
                "scores": [
                    {
                        "component_code": code,
                        "score": score_by_code.get(code, 0.5),
                        "reasoning": "because the report says so",
                        "quote": quote,
                    }
                    for code in codes
                ]
            },
            "stub-model",
        )

    return call


# ----------------------------------------------------------------------
# Frameworks
# ----------------------------------------------------------------------
def test_a_framework_is_created_as_a_draft_at_version_one(kb):
    db, instance = kb
    created = frameworks.create_framework(db, instance, name="GCM")
    assert created["version"] == 1
    assert created["status"] == "draft"
    assert created["slug"] == "gcm"


def test_the_same_slug_creates_a_new_version_not_an_edit(kb):
    db, instance = kb
    frameworks.create_framework(db, instance, name="GCM")
    second = frameworks.create_framework(db, instance, name="GCM")
    assert second["version"] == 2
    assert second["status"] == "draft"


def test_a_child_declared_before_its_parent_is_still_parented(kb):
    db, instance = kb
    created = frameworks.create_framework(db, instance, name="SRF")
    frameworks.add_components(
        db,
        instance,
        created["id"],
        [
            frameworks.ComponentSpec("OUT1", "Output one", level=2, parent_code="OBJ1"),
            frameworks.ComponentSpec("OBJ1", "Objective one", level=1),
        ],
    )
    rows = frameworks.components(db, instance.id, created["id"])
    by_code = {row["code"]: row for row in rows}
    assert set(by_code) == {"OBJ1", "OUT1"}
    assert by_code["OUT1"]["parent_id"] == by_code["OBJ1"]["id"]


def test_publishing_an_empty_framework_is_refused(kb):
    db, instance = kb
    created = frameworks.create_framework(db, instance, name="Empty")
    with pytest.raises(ValueError, match="no components"):
        frameworks.publish(db, instance, created["id"])


def test_an_orphaned_component_is_refused_rather_than_dropped(kb):
    db, instance = kb
    created = frameworks.create_framework(db, instance, name="Broken")
    with pytest.raises(ValueError, match="parents that are not in this framework"):
        frameworks.add_components(
            db,
            instance,
            created["id"],
            [frameworks.ComponentSpec("OUT1", "Output", level=2, parent_code="OBJ9")],
        )


def test_none_parent_means_top_level_not_a_component_called_none(kb):
    """A pasted vocabulary writes ``None`` for a top-level parent.

    Regression: the literal string was treated as a parent code, so every
    top-level row failed with "parents that are not in this framework: None".
    """
    db, instance = kb
    created = frameworks.create_framework(db, instance, name="SRF")
    counts = frameworks.add_components(
        db,
        instance,
        created["id"],
        [
            frameworks.ComponentSpec("IMPACT1", "Protection", level=1, parent_code="None"),
            frameworks.ComponentSpec("OA1", "Access to territory", level=2, parent_code="impact1"),
        ],
    )
    assert counts["components_added"] == 2
    rows = {row["code"]: row for row in frameworks.components(db, instance.id, created["id"])}
    assert rows["IMPACT1"]["parent_id"] is None
    assert rows["OA1"]["parent_id"] == rows["IMPACT1"]["id"]


def test_a_published_framework_cannot_be_edited(kb):
    db, instance = kb
    published = _published_framework(
        db, instance, [frameworks.ComponentSpec("C1", "Component one")]
    )
    with pytest.raises(ValueError, match="create a new version"):
        frameworks.add_components(
            db, instance, published["id"], [frameworks.ComponentSpec("C2", "Two")]
        )


def test_publishing_twice_is_refused(kb):
    db, instance = kb
    published = _published_framework(
        db, instance, [frameworks.ComponentSpec("C1", "Component one")]
    )
    with pytest.raises(ValueError, match="only a draft"):
        frameworks.publish(db, instance, published["id"])


def test_successors_follow_the_crosswalk_in_one_direction(kb):
    db, instance = kb
    published = _published_framework(
        db,
        instance,
        [
            frameworks.ComponentSpec("OBJ1", "Objective one", level=1),
            frameworks.ComponentSpec("OUT1", "Output one", level=2),
            frameworks.ComponentSpec("OUT2", "Output two", level=2),
        ],
        links=[("OBJ1", "OUT1", "addresses")],
    )
    components = {c["code"]: c["id"] for c in frameworks.components(db, instance.id, published["id"])}
    assert frameworks.successors(db, instance.id, [components["OBJ1"]]) == [components["OUT1"]]
    assert frameworks.successors(db, instance.id, [components["OUT1"]]) == []


def test_an_iomeval_vocabulary_directory_imports_and_publishes(kb, tmp_path):
    db, instance = kb
    (tmp_path / "srf_enablers.json").write_text(
        json.dumps([{"id": "E1", "title": "Enabler one"}, {"id": "E2", "title": "Enabler two"}])
    )
    (tmp_path / "crosscutting_priorities.json").write_text(
        json.dumps([{"id": "CCP1", "title": "Priority one"}])
    )
    (tmp_path / "srf_objectives.json").write_text(
        json.dumps(
            [
                {
                    "id": "OBJ1",
                    "title": "Objective one",
                    "long_term_outcomes": [
                        {
                            "id": "LT1",
                            "title": "Long-term outcome",
                            "short_term_outcomes": [
                                {
                                    "id": "ST1",
                                    "title": "Short-term outcome",
                                    "outputs": [{"id": "OUT1", "title": "Output one"}],
                                }
                            ],
                        }
                    ],
                }
            ]
        )
    )
    (tmp_path / "gcms_long.md").write_text(
        "# Global Compact\n\n## 7. Address drivers of displacement\n\nText.\n"
    )
    (tmp_path / "gcm_to_srf_outputs.json").write_text(json.dumps({"GCM7": ["OUT1"]}))

    result = frameworks.import_iomeval_framework(
        db, instance, tmp_path, name="IOM SRF test"
    )
    assert result["status"] == "published"
    assert result["components_added"] == 2 + 1 + 4 + 1  # enablers, ccp, srf tree, gcm
    assert result["links_added"] == 1

    rows = {c["code"]: c for c in frameworks.components(db, instance.id, result["id"])}
    assert rows["OUT1"]["level"] == 4
    assert rows["GCM7"]["title"] == "Address drivers of displacement"


def test_importing_a_directory_with_no_vocabulary_fails_loudly(kb, tmp_path):
    db, instance = kb
    with pytest.raises(ValueError, match="no components found"):
        frameworks.import_iomeval_framework(db, instance, tmp_path, name="Empty")


# ----------------------------------------------------------------------
# Prompt and reply validation
# ----------------------------------------------------------------------
def test_the_rubric_carries_the_bands_and_the_calibration_guard():
    rubric = mapper.render_rubric()
    for name in ("NOT_RELEVANT", "PERIPHERAL", "RELEVANT", "FUNDAMENTAL"):
        assert name in rubric
    assert "more than\n4" in rubric or "more than 4" in rubric.replace("\n", " ")
    assert "0.66" in rubric


def test_components_render_with_their_parent():
    md = mapper.render_components(
        [
            {"id": "1", "code": "OBJ1", "title": "Objective", "parent_id": None},
            {"id": "2", "code": "OUT1", "title": "Output", "parent_id": "1"},
        ]
    )
    assert "## OBJ1: Objective" in md
    assert "**Parent:** OBJ1 — Objective" in md


def test_parse_scores_derives_the_band_from_the_score():
    components = [{"code": "C1", "title": "One"}]
    scored = mapper.parse_scores(
        {"scores": [{"component_code": "c1", "score": 0.9, "band": "NOT_RELEVANT"}]},
        components,
    )
    assert scored[0].band == "FUNDAMENTAL", "the score is the measurement; the band is derived"


def test_parse_scores_clamps_out_of_range_values():
    scored = mapper.parse_scores(
        {"scores": [{"component_code": "C1", "score": 1.7}]}, [{"code": "C1"}]
    )
    assert scored[0].score == 1.0


def test_an_unknown_component_code_fails_the_reply():
    with pytest.raises(mapper.MappingError, match="unknown component"):
        mapper.parse_scores(
            {"scores": [{"component_code": "ZZZ", "score": 0.5}]}, [{"code": "C1"}]
        )


def test_a_missing_component_fails_rather_than_reading_as_zero():
    with pytest.raises(mapper.MappingError, match="omitted"):
        mapper.parse_scores({"scores": [{"component_code": "C1", "score": 0.5}]},
                            [{"code": "C1"}, {"code": "C2"}])


def test_a_non_json_reply_fails():
    with pytest.raises(mapper.MappingError):
        mapper.parse_scores(["not", "a", "dict"], [{"code": "C1"}])


# ----------------------------------------------------------------------
# Running a mapping
# ----------------------------------------------------------------------
def test_a_run_writes_one_mapping_per_component_with_verified_evidence(kb, monkeypatch):
    db, instance = kb
    document = _document(db, instance)
    _chunks(db, instance, document, [("findings", document.content_text)])
    published = _published_framework(
        db,
        instance,
        [frameworks.ComponentSpec("C1", "One"), frameworks.ComponentSpec("C2", "Two")],
    )
    monkeypatch.setattr(mapper, "_call_model", _fake_model({"C1": 0.9, "C2": 0.7}))

    run = mapper.create_run(db, instance, framework_id=published["id"],
                            document_ids=[document.id])
    result = mapper.run_mapping(db, instance, run["id"])

    assert result["status"] == "complete"
    assert result["summary"]["scores"] == 2
    assert result["summary"]["bands"]["FUNDAMENTAL"] == 1
    assert result["summary"]["bands"]["RELEVANT"] == 1

    rows = mapper.document_mappings(db, instance.id, document.id)
    assert len(rows) == 2
    assert all(row["evidence"]["verified"] is True for row in rows)
    assert all(row["run_id"] == run["id"] for row in rows)
    # Provenance: the model that actually answered is recorded, not the caller's
    # None. Without it a re-run comparison cannot say what changed.
    assert all(row["model"] == "stub-model" for row in rows)


def test_the_run_summary_ranks_its_top_components_by_score(kb, monkeypatch):
    """Regression: "top" was the first three components in vocabulary order, so
    the strongest component could be missing from its own summary."""
    db, instance = kb
    document = _document(db, instance)
    published = _published_framework(
        db,
        instance,
        [
            frameworks.ComponentSpec("A_LOW", "Low", sort_order=0),
            frameworks.ComponentSpec("B_HIGH", "High", sort_order=1),
            frameworks.ComponentSpec("C_MID", "Mid", sort_order=2),
            frameworks.ComponentSpec("D_OFF", "Off", sort_order=3),
        ],
    )
    monkeypatch.setattr(
        mapper,
        "_call_model",
        _fake_model({"A_LOW": 0.2, "B_HIGH": 0.95, "C_MID": 0.7, "D_OFF": 0.1}),
    )
    run = mapper.create_run(db, instance, framework_id=published["id"],
                            document_ids=[document.id])
    result = mapper.run_mapping(db, instance, run["id"])

    assert result["summary"]["per_document"][0]["top"] == ["B_HIGH", "C_MID"]


def test_an_unverifiable_quote_keeps_the_score_but_marks_it_unverified(kb, monkeypatch):
    db, instance = kb
    document = _document(db, instance)
    published = _published_framework(db, instance, [frameworks.ComponentSpec("C1", "One")])
    monkeypatch.setattr(
        mapper, "_call_model", _fake_model({"C1": 0.9}, quote="a passage that is not there")
    )
    run = mapper.create_run(db, instance, framework_id=published["id"],
                            document_ids=[document.id])
    result = mapper.run_mapping(db, instance, run["id"])

    assert result["status"] == "complete"
    assert result["summary"]["unverified_evidence"] == 1
    row = mapper.document_mappings(db, instance.id, document.id)[0]
    assert row["score"] == 0.9
    assert row["evidence"]["verified"] is False
    assert row["evidence"]["reason"]


def test_a_run_against_an_unpublished_framework_is_refused(kb):
    db, instance = kb
    created = frameworks.create_framework(db, instance, name="Draft")
    frameworks.add_components(db, instance, created["id"],
                              [frameworks.ComponentSpec("C1", "One")])
    with pytest.raises(ValueError, match="publish"):
        mapper.create_run(db, instance, framework_id=created["id"], document_ids=["d"])


def test_an_unavailable_model_marks_the_run_failed_not_zero(kb, monkeypatch):
    db, instance = kb
    document = _document(db, instance)
    published = _published_framework(db, instance, [frameworks.ComponentSpec("C1", "One")])
    monkeypatch.setattr(mapper, "_call_model", lambda **kwargs: None)
    run = mapper.create_run(db, instance, framework_id=published["id"],
                            document_ids=[document.id])
    result = mapper.run_mapping(db, instance, run["id"])

    assert result["status"] == "failed"
    assert "unavailable" in result["error"]
    assert mapper.document_mappings(db, instance.id, document.id) == []


def test_an_unknown_component_code_marks_the_run_failed_and_writes_nothing(kb, monkeypatch):
    db, instance = kb
    document = _document(db, instance)
    published = _published_framework(db, instance, [frameworks.ComponentSpec("C1", "One")])
    monkeypatch.setattr(
        mapper,
        "_call_model",
        lambda **kwargs: ({"scores": [{"component_code": "ZZZ", "score": 0.5}]}, "stub-model"),
    )
    run = mapper.create_run(db, instance, framework_id=published["id"],
                            document_ids=[document.id])
    result = mapper.run_mapping(db, instance, run["id"])

    assert result["status"] == "failed"
    assert "unknown component" in result["error"]
    assert mapper.document_mappings(db, instance.id, document.id) == []


def test_narrowing_scores_only_the_linked_fine_components(kb, monkeypatch):
    db, instance = kb
    document = _document(db, instance)
    published = _published_framework(
        db,
        instance,
        [
            frameworks.ComponentSpec("OBJ1", "Objective one", level=1),
            frameworks.ComponentSpec("OUT1", "Output one", level=2),
            frameworks.ComponentSpec("OUT2", "Output two", level=2),
        ],
        links=[("OBJ1", "OUT1", "addresses")],
    )
    monkeypatch.setattr(
        mapper, "_call_model", _fake_model({"OBJ1": 0.8, "OUT1": 0.5, "OUT2": 0.5})
    )
    run = mapper.create_run(db, instance, framework_id=published["id"],
                            document_ids=[document.id])
    result = mapper.run_mapping(
        db, instance, run["id"], narrow={"coarse_level": 1, "from_top": 1}
    )

    assert result["status"] == "complete"
    rows = mapper.document_mappings(db, instance.id, document.id)
    codes = {
        c["id"]: c["code"]
        for c in frameworks.components(db, instance.id, published["id"])
    }
    scored = {codes[row["component_id"]] for row in rows}
    assert scored == {"OBJ1", "OUT1"}
    assert result["summary"]["per_document"][0]["narrowed"] is True


def test_narrowing_stops_at_the_coarse_layer_when_nothing_is_relevant(kb, monkeypatch):
    db, instance = kb
    document = _document(db, instance)
    published = _published_framework(
        db,
        instance,
        [
            frameworks.ComponentSpec("OBJ1", "Objective one", level=1),
            frameworks.ComponentSpec("OUT1", "Output one", level=2),
        ],
        links=[("OBJ1", "OUT1", "addresses")],
    )
    monkeypatch.setattr(mapper, "_call_model", _fake_model({"OBJ1": 0.1, "OUT1": 0.1}))
    run = mapper.create_run(db, instance, framework_id=published["id"],
                            document_ids=[document.id])
    result = mapper.run_mapping(
        db, instance, run["id"], narrow={"coarse_level": 1, "from_top": 1}
    )

    assert result["status"] == "complete"
    per_document = result["summary"]["per_document"][0]
    assert per_document["narrowed"] is False
    assert "threshold" in per_document["reason"]


def test_component_documents_answers_the_question_the_capability_exists_for(kb, monkeypatch):
    db, instance = kb
    document = _document(db, instance)
    published = _published_framework(db, instance, [frameworks.ComponentSpec("C1", "One")])
    monkeypatch.setattr(mapper, "_call_model", _fake_model({"C1": 0.9}))
    run = mapper.create_run(db, instance, framework_id=published["id"],
                            document_ids=[document.id])
    mapper.run_mapping(db, instance, run["id"])

    component_id = frameworks.components(db, instance.id, published["id"])[0]["id"]
    rows = mapper.component_documents(db, instance.id, component_id, min_band="RELEVANT")
    assert [row["document_id"] for row in rows] == [document.id]

    none = mapper.component_documents(db, instance.id, component_id, min_band="FUNDAMENTAL")
    assert len(none) == 1
    assert mapper.component_documents(
        db, instance.id, "missing-component"
    ) == []


# ----------------------------------------------------------------------
# Budgeted section selection
# ----------------------------------------------------------------------
WORDS = " ".join(["evidence"] * 60)  # ~80 tokens under either counter


def test_a_document_smaller_than_the_budget_selects_everything(kb):
    db, instance = kb
    document = _document(db, instance)
    _chunks(
        db,
        instance,
        document,
        [("other", WORDS), ("findings", WORDS), ("methodology", WORDS)],
    )
    selection = section_select.select_sections(db, instance.id, document.id)
    assert len(selection.chunk_ids) == 3
    assert selection.truncated is False


def test_the_budget_is_respected_and_preferred_sections_come_first(kb):
    db, instance = kb
    document = _document(db, instance)
    big = " ".join(["evidence"] * 140)
    _chunks(
        db,
        instance,
        document,
        [
            ("methodology", big + " method"),
            ("other", big + " other"),
            ("executive_summary", big + " summary"),
            ("findings", big + " finding"),
        ],
    )
    # Sized from the real counter so the assertion is about preference order, not
    # about which tokenizer happens to be installed. Each chunk is large enough
    # that a two-chunk budget is above the 200-token floor.
    from app.services.kb.chunking import count_tokens

    per_chunk = max(
        count_tokens(big + " summary"), count_tokens(big + " finding")
    )
    budget = per_chunk * 2 + 1
    selection = section_select.select_sections(
        db, instance.id, document.id, budget_tokens=budget
    )
    assert selection.token_estimate <= budget
    assert selection.truncated is True
    assert set(selection.by_section) == {"executive_summary", "findings"}


def test_the_selection_is_returned_in_document_order(kb):
    db, instance = kb
    document = _document(db, instance)
    long_other = " ".join(["filler"] * 300)
    chunks = _chunks(
        db,
        instance,
        document,
        [("other", long_other), ("recommendations", WORDS + " one")],
    )
    # The one small, preferred chunk fits; the 300-word chunk does not.
    selection = section_select.select_sections(
        db, instance.id, document.id, budget_tokens=200
    )
    assert selection.chunk_ids == [chunks[1].id]
    assert selection.text.startswith("evidence")


def test_a_document_with_no_chunks_falls_back_to_its_own_text(kb):
    db, instance = kb
    document = _document(db, instance, text="A short report body.")
    selection = section_select.select_sections(db, instance.id, document.id)
    assert selection.text == "A short report body."
    assert selection.chunk_ids == []


def test_selecting_for_a_document_of_another_instance_is_refused(kb):
    db, instance = kb
    document = _document(db, instance)
    with pytest.raises(KeyError):
        section_select.select_sections(db, "another-instance", document.id)


def test_a_section_filter_restricts_the_selection(kb):
    db, instance = kb
    document = _document(db, instance)
    _chunks(db, instance, document, [("methodology", WORDS), ("findings", WORDS)])
    selection = section_select.select_sections(
        db, instance.id, document.id, section_types=["findings"]
    )
    assert selection.by_section == {"findings": 1}
