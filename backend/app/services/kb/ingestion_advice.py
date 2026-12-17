"""Tell a curator what the extraction achieved — and what to tune next.

A document that finishes ingestion and extraction has a record: facts kept,
coverage, rejections, unmapped signals, language, graph registration. That
record is dense, and a curator looking at it after a run should not have to
work out by themselves whether the result is healthy, what was lost, and which
per-document parameter would fix it.

This module turns that record into a small, deterministic report:

* **checks** — one line per meaningful signal (facts recorded, graph indexed,
  coverage, rejected candidates, unmapped signals, language, degraded runs) with
  an ``ok`` / ``warning`` / ``attention`` status and the number behind it;
* **recommendations** — concrete actions, ordered by priority. A parameter
  recommendation carries a ``params`` mapping ready to be applied as a
  per-document override, so "raise the chunk ceiling" is a button and not just
  prose;
* **what_to_look_at** — pointers to the exact tables/sections of the document
  record a person should inspect to confirm the extraction is good.

No model is involved: every statement is derived from the recorded counts and
the logged reasons. That keeps the advice honest when the model server is down,
which is exactly when a degraded extraction most needs explaining.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional


_PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}


def _pct(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 1.0:
        number *= 100.0
    return int(round(number))


def _top_reasons(items: List[Dict[str, Any]], key: str, limit: int = 3) -> List[tuple]:
    counts = Counter(
        str(item.get(key) or "").strip()
        for item in items or []
        if str(item.get(key) or "").strip()
    )
    return counts.most_common(limit)


def _format_reasons(pairs: List[tuple]) -> str:
    return "; ".join(f"{reason} ({count})" for reason, count in pairs) if pairs else ""


def _effective_value(extraction: Dict[str, Any], key: str, default: Any = None) -> Any:
    params = extraction.get("effective_params") or {}
    if key in params and params[key] is not None:
        return params[key]
    return default


def build_document_advice(
    document: Any,
    extraction: Optional[Dict[str, Any]],
    *,
    param_specs: Optional[List[Dict[str, Any]]] = None,
    ontology: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """A JSON-serialisable ingestion report for one document.

    ``extraction`` is the dict ``service.document_extraction_detail`` returns
    (or ``None`` when the document has never been extracted). ``document`` is
    the registry row; only its status/content type/params are read.
    """
    extraction = extraction or {}
    specs = {spec.get("key"): spec for spec in (param_specs or [])}
    defaults = {key: spec.get("default") for key, spec in specs.items()}

    state = extraction.get("state") or getattr(document, "extraction_state", None) or "not_extracted"
    stats = extraction.get("stats") or {}
    coverage = extraction.get("coverage") or {}
    rejected = extraction.get("rejected") or []
    unmapped = extraction.get("unmapped") or []
    registration = extraction.get("graph_registration") or {}
    error = extraction.get("error")
    degraded = extraction.get("degraded")
    language = extraction.get("language")
    language_supported = extraction.get("language_supported", True)
    method = extraction.get("method")
    indexed = bool(extraction.get("indexed"))

    triples = int(stats.get("triples") or 0)
    properties = int(stats.get("properties") or 0)
    entities = int(stats.get("entities") or 0)
    fact_total = triples + properties
    has_extraction = bool(extraction.get("version")) or state in {"extracted", "failed"}

    checks: List[Dict[str, Any]] = []
    recommendations: List[Dict[str, Any]] = []
    look_at: List[str] = []

    def add_check(
        key: str,
        label: str,
        status: str,
        value: str,
        detail: str = "",
        *,
        pointer: Optional[str] = None,
    ) -> None:
        entry: Dict[str, Any] = {
            "key": key,
            "label": label,
            "status": status,
            "value": value,
        }
        if detail:
            entry["detail"] = detail
        if pointer:
            entry["look_at"] = pointer
            if pointer not in look_at:
                look_at.append(pointer)
        checks.append(entry)

    def recommend(
        key: str,
        priority: str,
        title: str,
        reason: str,
        instruction: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        pointer: Optional[str] = None,
    ) -> None:
        entry: Dict[str, Any] = {
            "key": key,
            "priority": priority,
            "title": title,
            "reason": reason,
            "instruction": instruction,
        }
        if params:
            entry["params"] = params
        if pointer:
            entry["look_at"] = pointer
            if pointer not in look_at:
                look_at.append(pointer)
        recommendations.append(entry)

    # ------------------------------------------------------------------
    # Never extracted / failed
    # ------------------------------------------------------------------
    if not has_extraction:
        add_check(
            "extraction",
            "Extraction record",
            "attention",
            "not extracted",
            "This document has no extraction record yet; the graph holds nothing from it.",
            pointer="Extraction record",
        )
        recommend(
            "run_extraction",
            "high",
            "Run ingestion, extraction and indexing",
            "The document has not been extracted into graph facts.",
            "Click 'Re-ingest & re-index' and follow the progress window. When it finishes, "
            "review the triples recorded and the checks above.",
            pointer="Extraction record",
        )
        return _finalise(checks, recommendations, look_at, "attention", "Not extracted yet")

    # ------------------------------------------------------------------
    # Extraction error / degraded
    # ------------------------------------------------------------------
    if state == "failed" or error:
        add_check(
            "error",
            "Extraction error",
            "attention",
            str(error or state),
            "Extraction did not complete. The error is stored on the document.",
            pointer="Extraction record",
        )
        recommend(
            "inspect_error",
            "high",
            "Resolve the extraction error and re-run",
            str(error or "The extraction pass failed."),
            "Read the error shown in the extraction record; if it mentions the model or a "
            "timeout, retry with a smaller document scope (lower max_chars or llm_max_chunks) "
            "or re-run once the model service is available.",
            pointer="Extraction record",
        )

    if degraded:
        # A degraded run is partial coverage, not a failure: the facts it found
        # are recorded and the limitation explains the gap. Calling it "failed"
        # hid a good extraction behind an error headline.
        add_check(
            "degraded",
            "Extraction completeness",
            "warning",
            str(degraded),
            "The extraction ran but reported a limitation; the facts above are what it could read.",
            pointer="Extraction record",
        )

    # ------------------------------------------------------------------
    # Facts and graph registration
    # ------------------------------------------------------------------
    add_check(
        "facts",
        "Facts recorded",
        "ok" if fact_total > 0 else "attention",
        f"{triples} triple(s) · {properties} property fact(s) · {entities} entity declaration(s)",
        "" if fact_total > 0 else "The extraction produced no triple and no property fact.",
        pointer="Triples recorded" if fact_total > 0 else None,
    )
    if fact_total > 0 and "Triples recorded" not in look_at:
        look_at.append("Triples recorded")
    if properties > 0 and "Properties recorded" not in look_at:
        look_at.append("Properties recorded")

    registration_parts = []
    if registration:
        registration_parts.append(f"{registration.get('entities', 0)} entity declaration(s) linked")
        registration_parts.append(f"{registration.get('relationships', 0)} relationship(s) new")
        withheld = registration.get("withheld") or {}
        withheld_total = sum(int(withheld.get(k) or 0) for k in ("triples", "entities", "properties"))
        if withheld_total:
            registration_parts.append(f"{withheld_total} withheld by graph validation")
    add_check(
        "graph",
        "Graph registration",
        "ok" if indexed else "warning",
        "indexed" if indexed else "not indexed",
        " · ".join(registration_parts),
        pointer=None if indexed else "Graph registration",
    )
    if fact_total > 0 and not indexed:
        recommend(
            "index_document",
            "high",
            "Write the extracted facts to the graph",
            "Extraction produced facts but they are not recorded in the graph yet.",
            "Click 'Re-ingest & re-index' (or 'Re-extract with saved parameters'). Indexing "
            "re-runs without re-reading the document and the progress window shows each stage.",
            pointer="Graph registration",
        )
    withheld = registration.get("withheld") or {}
    if sum(int(withheld.get(k) or 0) for k in ("triples", "entities", "properties")) > 0:
        add_check(
            "withheld",
            "Withheld at indexing",
            "warning",
            f"{withheld.get('triples', 0)} triple(s), {withheld.get('entities', 0)} entity(s), "
            f"{withheld.get('properties', 0)} property fact(s)",
            "These were extracted but refused when writing to the graph (type/name validation).",
            pointer="Rejected candidates",
        )
        recommend(
            "review_withheld",
            "medium",
            "Review facts withheld by graph validation",
            "Some extracted facts were refused at the indexing boundary.",
            "Open 'Rejected candidates' below to see the exact names and reasons. If a real "
            "fact is refused, adjust the ontology type/property definition or the extraction mode.",
            pointer="Rejected candidates",
        )

    # ------------------------------------------------------------------
    # Mode / zero-fact guidance
    # ------------------------------------------------------------------
    mode = str(_effective_value(extraction, "mode", defaults.get("mode") or "auto")).lower()
    if fact_total == 0:
        if mode == "rules":
            recommend(
                "switch_mode_auto",
                "high",
                "Allow the model pass for this document",
                "The document was extracted in 'rules' mode, which only reads tables and typed "
                "headings; prose yields no triple or property fact.",
                "Set mode to 'auto' (or 'llm') and re-extract.",
                params={"mode": "auto"},
                pointer="Per-document extraction parameters",
            )
        elif mode == "auto" and method and "rules" in str(method) and "llm" not in str(method):
            recommend(
                "try_llm_mode",
                "high",
                "Try the model pass on this document",
                "Auto mode kept the deterministic result, which produced no fact. The document "
                "may be prose or a layout the rules reader does not parse.",
                "Set mode to 'llm' for this document and re-extract; compare the facts and "
                "coverage before keeping the override.",
                params={"mode": "llm"},
                pointer="Per-document extraction parameters",
            )
        elif not rejected and not unmapped and entities == 0:
            recommend(
                "check_ontology_fit",
                "medium",
                "Check the ontology covers the document's content",
                "Extraction found neither facts nor candidate signals, so the text may use types "
                "or structure the selected ontology does not describe.",
                "Open the Ontology panel: confirm a class/property matches this content (for XML, "
                "confirm the class name matches the record element). Then re-extract.",
                pointer="Rejected candidates",
            )
        if entities > 0 and fact_total == 0:
            recommend(
                "names_without_facts",
                "medium",
                "Entities were named but no fact was attached",
                f"{entities} entity declaration(s) came out of the document, but no triple or "
                "property fact links them.",
                "Check whether the document has tables/prose with measurable attributes. Set "
                "mode to 'auto' or 'llm' and re-extract; if it is a structured XML/text file, "
                "inspect the extracted Markdown to see whether the structure survived conversion.",
                pointer="Extracted content",
            )

    # ------------------------------------------------------------------
    # Coverage: truncation, time budget, failed chunks
    # ------------------------------------------------------------------
    chunks = coverage.get("chunks")
    chunks_read = coverage.get("chunks_read")
    if chunks is not None and chunks_read is not None and int(chunks or 0) > 0:
        chunks_int = int(chunks)
        read_int = int(chunks_read)
        # The line says "X of Y chunk(s) (N%)": N must be the chunk share, not
        # the character share. Previously it read coverage.coverage (characters)
        # beside a chunk count, so "40 of 120 chunk(s) (49%)" mixed units.
        ratio = coverage.get("chunks_coverage")
        if ratio is None:
            ratio = read_int / chunks_int if chunks_int else None
        pct_value = _pct(ratio) if ratio is not None else None
        truncated = bool(coverage.get("truncated"))
        stopped = bool(coverage.get("stopped_for_time"))
        status = "ok" if (pct_value is not None and pct_value >= 90 and not truncated) else "warning"
        add_check(
            "coverage",
            "Document read",
            status,
            f"{read_int} of {chunks_int} chunk(s) ({pct_value}%)",
            ("stopped on time budget" if stopped else "restricted by the chunk ceiling")
            if truncated or stopped
            else "",
            pointer="Coverage" if status != "ok" else None,
        )
        if status != "ok" and "Coverage" not in look_at:
            look_at.insert(0, "Coverage")

        if truncated or read_int < chunks_int:
            # Prefer what the run itself recorded: an auto run stores the
            # derived ceiling and budget in coverage, and older records predate
            # those fields. The previous fallback of 40 chunks / 1,200 s was
            # wrong for an auto run (0 means auto, not "unset").
            recorded_ceiling = coverage.get("chunk_ceiling")
            recorded_budget = coverage.get("budget_seconds")
            current_chunks = int(
                recorded_ceiling
                if recorded_ceiling is not None
                else _effective_value(extraction, "llm_max_chunks", defaults.get("llm_max_chunks") or chunks_int)
                or chunks_int
            )
            current_budget = float(
                recorded_budget
                if recorded_budget is not None
                else _effective_value(extraction, "llm_budget_seconds", defaults.get("llm_budget_seconds") or 0)
                or 0
            )
            needed_chunks = chunks_int
            try:
                seconds_per_chunk = float(coverage.get("seconds_per_chunk") or 0)
            except (TypeError, ValueError):
                seconds_per_chunk = 0.0
            if seconds_per_chunk <= 0:
                seconds_per_chunk = 45.0

            if stopped:
                # Derive from the measured per-chunk latency and the document's
                # own chunk count rather than a stale "15 s per chunk" guess.
                estimated = max(current_budget * 2.0, chunks_int * seconds_per_chunk * 1.25)
                suggested_budget = int((estimated + 59) // 60 * 60)
                params: Dict[str, Any] = {"llm_budget_seconds": suggested_budget}
                if current_chunks < chunks_int:
                    params["llm_max_chunks"] = needed_chunks
                capped = (
                    recorded_budget is not None
                    and current_budget > 0
                    and abs(current_budget - chunks_int * seconds_per_chunk * 1.25) > 60
                    and read_int < chunks_int
                )
                recommend(
                    "raise_time_budget",
                    "high",
                    "Raise the model time budget for this document",
                    f"The model pass stopped on its time budget ({int(current_budget)} s) after "
                    f"reading {read_int} of {chunks_int} chunk(s) ({pct_value}% of the document).",
                    f"Set llm_budget_seconds to about {suggested_budget} s (and llm_max_chunks to "
                    f"at least {needed_chunks}) for this document, then 'Save & re-extract'. "
                    + (
                        "The deployment cap KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS bounds the "
                        "auto-derived budget; raise it if auto budgets are being capped. "
                        if capped
                        else ""
                    )
                    + "On a limited deployment, lowering llm_chunk_tokens reduces the time per chunk "
                    "so more chunks fit the same budget.",
                    params=params,
                    pointer="Coverage",
                )
                recommend(
                    "tune_chunk_size",
                    "low",
                    "Or read smaller chunks within the same budget",
                    "Chunk size drives both request time and the number of chunks the model must read.",
                    "Try llm_chunk_tokens at 300 (or 250) for this document and re-extract; the "
                    "same budget then covers more of the document at the cost of finer context.",
                    params={"llm_chunk_tokens": 300},
                    pointer="Coverage",
                )
            elif current_chunks < chunks_int:
                recommend(
                    "raise_max_chunks",
                    "high",
                    "Raise the chunk ceiling for this document",
                    f"The model pass read {read_int} of {chunks_int} chunk(s) because "
                    f"llm_max_chunks is {current_chunks}.",
                    f"Set llm_max_chunks to {needed_chunks} for this document and 'Save & re-extract' "
                    "to cover the remaining chunks.",
                    params={"llm_max_chunks": needed_chunks},
                    pointer="Coverage",
                )
            else:
                recommend(
                    "recheck_coverage",
                    "medium",
                    "Some chunks were not read",
                    f"The extraction read {read_int} of {chunks_int} chunk(s).",
                    "Open 'Per-chunk model reads' to see which chunks were skipped or failed, "
                    "then check llm_max_chunks / llm_budget_seconds or the deployment cap.",
                    pointer="Per-chunk model reads",
                )

        failed_records = [
            record
            for record in (coverage.get("chunk_records") or [])
            if isinstance(record, dict) and record.get("status") == "failed"
        ]
        if failed_records:
            headings = [
                str(record.get("heading") or f"chunk {record.get('chunk_index')}")
                for record in failed_records
            ][:3]
            add_check(
                "failed_chunks",
                "Failed model reads",
                "warning",
                f"{len(failed_records)} chunk(s) returned no facts",
                "These chunks failed their model call; they are counted as unread, not as empty.",
                pointer="Per-chunk model reads",
            )
            recommend(
                "retry_failed_chunks",
                "medium",
                "Retry the chunks whose model call failed",
                f"{len(failed_records)} chunk(s) failed during the model pass"
                + (f" (e.g. {', '.join(headings)})" if headings else "")
                + ".",
                "Check the model service is reachable, then re-extract this document. If failures "
                "persist on long chunks, lower llm_chunk_tokens or raise the request timeout.",
                pointer="Per-chunk model reads",
            )

    # ------------------------------------------------------------------
    # Language
    # ------------------------------------------------------------------
    if language_supported is False:
        add_check(
            "language",
            "Language support",
            "warning",
            str(language or "undetected"),
            "This document's language is outside KB_EXTRACTION_LANGUAGES; extraction may yield less.",
        )
        recommend(
            "language_setting",
            "high",
            "Allow this document's language in extraction settings",
            f"The detected language ({language or 'unknown'}) is not in KB_EXTRACTION_LANGUAGES.",
            "Add it to KB_EXTRACTION_LANGUAGES in Admin → Settings (a deployment-wide setting), "
            "then re-extract this document.",
            pointer="Extraction record",
        )

    # ------------------------------------------------------------------
    # Required ontology properties (owl/editor `:required "true"`)
    # ------------------------------------------------------------------
    ontology_types = {
        t.get("name"): t
        for t in (ontology or {}).get("entity_types") or []
        if isinstance(t, dict) and t.get("name")
    }
    if ontology_types:
        required_by_type: Dict[str, List[str]] = {}
        for type_name, type_doc in ontology_types.items():
            required: List[str] = []
            current = type_doc
            seen_types: set = set()
            guard = 0
            while isinstance(current, dict) and current.get("name") not in seen_types and guard < 20:
                seen_types.add(current.get("name"))
                for prop in current.get("properties") or []:
                    if prop.get("required") and prop.get("name") and prop["name"] not in required:
                        required.append(str(prop["name"]))
                current = ontology_types.get(current.get("parent"))
                guard += 1
            if required:
                required_by_type[type_name] = required
        if required_by_type:
            entities_list = [
                item for item in (extraction.get("entities") or []) if isinstance(item, dict)
            ]
            property_pairs = {
                (
                    str(item.get("entity") or "").strip().lower(),
                    str(item.get("property") or ""),
                )
                for item in (extraction.get("properties") or [])
                if isinstance(item, dict)
            }
            missing_pairs: List[tuple] = []
            checked_entities = 0
            for item in entities_list:
                type_name = item.get("entity_type")
                required = required_by_type.get(type_name)
                if not required:
                    continue
                checked_entities += 1
                entity_name = str(item.get("name") or "").strip().lower()
                for prop_name in required:
                    if (entity_name, prop_name) not in property_pairs:
                        missing_pairs.append((item.get("name"), type_name, prop_name))
            if checked_entities:
                if missing_pairs:
                    samples = ", ".join(
                        f"{name}.{prop}"
                        for name, _type, prop in missing_pairs[:3]
                    )
                    add_check(
                        "required_properties",
                        "Required properties",
                        "warning",
                        f"{len(missing_pairs)} missing across {checked_entities} entity(ies)",
                        f"Declared required but not recorded: {samples}"
                        + (" …" if len(missing_pairs) > 3 else ""),
                        pointer="Properties recorded",
                    )
                    recommend(
                        "complete_required_properties",
                        "medium",
                        "Fill the required properties the ontology declares",
                        f"{len(missing_pairs)} required property value(s) are missing from this "
                        f"document's facts (e.g. {samples}).",
                        "Open 'Properties recorded' and compare with 'Extracted content'. If the "
                        "document states these values, re-extract with mode 'auto' or 'llm' and a "
                        "higher chunk ceiling; if the ontology marks a property required that this "
                        "document type cannot supply, clear :required on it in the Ontology panel.",
                        pointer="Properties recorded",
                    )
                else:
                    add_check(
                        "required_properties",
                        "Required properties",
                        "ok",
                        f"present on {checked_entities} entity(ies)",
                        "",
                    )

    # ------------------------------------------------------------------
    # Evidence verification (model pass quotes)
    # ------------------------------------------------------------------
    evidence_verified = int(stats.get("evidence_verified") or 0)
    evidence_missing = int(stats.get("evidence_missing") or 0)
    evidence_held = int(stats.get("evidence_held") or 0)
    if not evidence_held:
        evidence_held = sum(
            1
            for item in rejected
            if isinstance(item, dict) and str(item.get("code") or "").startswith("evidence_")
        )
    if evidence_verified or evidence_missing or evidence_held:
        evidence_ok = evidence_held == 0 and evidence_missing == 0
        add_check(
            "evidence",
            "Evidence verification",
            "ok" if evidence_ok else "warning",
            f"{evidence_verified} verified · {evidence_missing} without a quote · {evidence_held} held",
            "A model fact is verified only when its quoted evidence is found in the source chunk.",
            pointer=None if evidence_ok else "Rejected candidates",
        )
        if evidence_held:
            recommend(
                "review_held_evidence",
                "medium",
                "Review facts held by evidence verification",
                f"{evidence_held} model fact(s) cited a quote that was not found in the source "
                "chunk (or did not name both ends of a relation), so they were held instead of "
                "written to the graph.",
                "Open 'Rejected candidates' and filter by code evidence_not_found / "
                "evidence_relation_ends_missing. A held fact is usually a paraphrase or an "
                "invented quote: leave it held, or re-extract with smaller chunks if the quote "
                "was split across chunk boundaries. If the fact is genuinely stated, Restore it.",
                pointer="Rejected candidates",
            )
        if evidence_missing:
            recommend(
                "require_evidence",
                "low",
                "Require an evidence quote for this document",
                f"{evidence_missing} fact(s) were recorded without a supporting quote "
                "(evidence_policy is 'verify').",
                "Set evidence_policy to 'require' for this document and re-extract so facts "
                "without a verified quote are held and reviewable.",
                params={"evidence_policy": "require"},
                pointer="Extracted content",
            )

    # ------------------------------------------------------------------
    # Rejected candidates
    # ------------------------------------------------------------------
    if rejected:
        reason_pairs = _top_reasons(rejected, "reason")
        kind_pairs = _top_reasons(rejected, "kind")
        status = "warning" if len(rejected) >= max(5, fact_total // 4) else "warning"
        add_check(
            "rejected",
            "Validation rejections",
            status,
            f"{len(rejected)} candidate(s)",
            "Top reasons: " + (_format_reasons(reason_pairs) or "not stated")
            + (" · kinds: " + _format_reasons(kind_pairs) if kind_pairs else ""),
            pointer="Rejected candidates",
        )
        recommend(
            "review_rejected",
            "medium" if len(rejected) >= 5 else "low",
            "Review the rejected candidates",
            f"{len(rejected)} extracted candidate(s) were refused by validation"
            + (f" — most often: {_format_reasons(reason_pairs)}" if reason_pairs else "")
            + ".",
            "Open 'Rejected candidates' and read the reason for each. Rejections that are real "
            "facts usually mean the ontology type or property does not match the document's "
            "wording; adjust the relevant class/property in the Ontology panel or change the "
            "extraction mode, then re-extract.",
            pointer="Rejected candidates",
        )
    else:
        add_check("rejected", "Validation rejections", "ok", "0", "")

    # ------------------------------------------------------------------
    # Unmapped signals
    # ------------------------------------------------------------------
    if unmapped:
        label_pairs = _top_reasons(unmapped, "label")
        kind_pairs = _top_reasons(unmapped, "kind")
        add_check(
            "unmapped",
            "Unmapped signals",
            "warning",
            f"{len(unmapped)} signal(s)",
            "Top labels: " + (_format_reasons(label_pairs) or "not stated")
            + (" · kinds: " + _format_reasons(kind_pairs) if kind_pairs else ""),
            pointer="Unmapped signals",
        )
        recommend(
            "review_unmapped",
            "medium",
            "Review the unmapped signals",
            f"{len(unmapped)} extracted signal(s) fit no declared type, relationship or property"
            + (f" — first: {_format_reasons(label_pairs)}" if label_pairs else "")
            + ".",
            "Open the Ontology panel → Unmapped signals. If the document uses a recurring concept "
            "or attribute the ontology lacks, add it there (or accept the refinement suggestion) "
            "and re-extract so those facts reach the graph.",
            pointer="Unmapped signals",
        )
    else:
        add_check("unmapped", "Unmapped signals", "ok", "0", "")

    # ------------------------------------------------------------------
    # Healthy-run pointers
    # ------------------------------------------------------------------
    if not recommendations:
        recommend(
            "spot_check",
            "low",
            "Spot-check the recorded facts",
            "The extraction and graph registration passed every automated check.",
            "Open 'Triples recorded' and compare 3–5 rows with the source Markdown; confirm the "
            "coverage line reaches the end of the document. If the document's key facts are all "
            "there, no parameter override is needed.",
            pointer="Triples recorded",
        )
        if "Coverage" not in look_at and chunks is not None:
            look_at.append("Coverage")
        if "Rejected candidates" not in look_at:
            look_at.append("Rejected candidates")
        if "Unmapped signals" not in look_at:
            look_at.append("Unmapped signals")

    # Always end with the cross-check pointer: the report is honest only when
    # the recorded counts are confirmed against the actual extracted Markdown.
    if "Extracted content" not in look_at:
        look_at.append("Extracted content")
    if not look_at:
        look_at.append("Extraction record")

    # Determine verdict
    if state == "failed" or error:
        verdict = "degraded"
        headline = "Extraction failed — see the error and re-run."
    elif fact_total == 0 or not indexed:
        verdict = "attention"
        headline = "Extraction needs attention before this document is fully in the graph."
    elif any(check["status"] == "attention" for check in checks) or (
        degraded and not fact_total
    ):
        verdict = "attention"
        headline = "Extraction ran, but some checks need a curator's attention."
    elif any(check["status"] == "warning" for check in checks):
        verdict = "attention"
        headline = (
            "Extraction stopped short of the whole document; the facts read so far "
            "are recorded."
            if degraded
            else "Extraction is recorded in the graph; review the warnings and tune if needed."
        )
    else:
        verdict = "healthy"
        headline = "Extraction is complete and recorded in the graph."
    if degraded and verdict == "healthy":
        verdict = "attention"
        headline = "Extraction is recorded in the graph, with a reported limitation."

    return _finalise(checks, recommendations, look_at, verdict, headline)


def _finalise(
    checks: List[Dict[str, Any]],
    recommendations: List[Dict[str, Any]],
    look_at: List[str],
    verdict: str,
    headline: str,
) -> Dict[str, Any]:
    ordered = sorted(
        recommendations,
        key=lambda item: (_PRIORITY_ORDER.get(item.get("priority") or "low", 9), item.get("title") or ""),
    )
    # Merge parameter suggestions into one ready-to-apply map, highest priority
    # first; a later recommendation does not overwrite an explicit earlier value.
    recommended_params: Dict[str, Any] = {}
    for item in ordered:
        for key, value in (item.get("params") or {}).items():
            recommended_params.setdefault(key, value)
    return {
        "verdict": verdict,
        "headline": headline,
        "checks": checks,
        "recommendations": ordered,
        "recommended_params": recommended_params,
        "what_to_look_at": look_at,
    }
