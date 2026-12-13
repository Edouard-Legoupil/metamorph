#!/usr/bin/env python3
"""Mark graph nodes that cannot be a thing of their assigned type as rejected.

Why this is a status change and not a delete
--------------------------------------------
The graph deliberately over-generates: a candidate that is wrong is visible,
mergeable and cheap, while a real name dropped by a heuristic is gone silently.
That trade is right for extraction and wrong for anything that reads the graph as
fact — which is why the card factory now has a gate.

The nodes already created by the old slot-typing are still there, though, and
they are what fills the merge queue with pairs like "UN's work" → "EU's work".
This script applies the same type check the pipeline now applies
(``services/kb/entity_validation.py``) to the *existing* graph and marks the
failures ``rejected``. A rejected node stays in the table with its provenance, so
the decision is auditable and reversible, and it is excluded from the graph view
and from card suggestions.

Nothing is deleted. Relationships, facts and document triples are untouched: a
rejected node's edges simply stop being reachable, which is what "not a thing"
means.

Entities a card is built on, and entities a person has already accepted
(status other than ``proposed``), are reported and left alone — a heuristic does
not overturn a curation decision.

    python scripts/reject_invalid_entities.py --instance kbi_... --apply
    python scripts/reject_invalid_entities.py --instance kbi_... --apply --close-merges
"""

from __future__ import annotations

import argparse
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (os.path.join(_HERE, "..", "backend"), os.path.join(_HERE, "..")):
    if os.path.isdir(os.path.join(_candidate, "app")):
        sys.path.insert(0, _candidate)
        break

from app.models.sql.kb import (  # noqa: E402
    KBEntity,
    KBInstance,
    KBSuggestion,
    KBUnmappedSignal,
    KBWikiPage,
)
from app.services.kb import entity_validation, service  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402


def prune_unmapped(instance_id: str, *, apply: bool) -> dict:
    """Retire unmapped labels that are prose, not field names.

    The refinement loop reports an unresolved table column or key as a signal.
    A sentence that merely preceded a colon was recorded as one, and the queue
    then asked a curator to add "This indicator is primarily associated with
    Outcome Area 11" to the ontology. The emission rule is fixed; this retires
    the signals it already created, using the same predicate.
    """
    from app.services.kb.extraction import _plausible_label

    report = {"unmapped_signals": 0, "signals_retired": 0, "suggestions_withdrawn": 0}
    with instance_session(instance_id) as (local, db):
        signals = (
            db.query(KBUnmappedSignal)
            .filter(
                KBUnmappedSignal.instance_id == instance_id,
                KBUnmappedSignal.resolved.is_(False),
            )
            .all()
        )
        report["unmapped_signals"] = len(signals)
        junk = [row for row in signals if not _plausible_label(row.label)]
        report["signals_retired"] = len(junk)
        if not apply:
            return report

        labels = {row.label for row in junk}
        for row in junk:
            row.resolved = True
            row.examples = list(row.examples or [])[:3]

        open_suggestions = (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == instance_id,
                KBSuggestion.suggestion_type == "ontology_refinement",
                KBSuggestion.status == "pending",
            )
            .all()
        )
        for suggestion in open_suggestions:
            payload = suggestion.payload or {}
            proposed = (payload.get("patch") or {}).get("label") or payload.get("label")
            # Checked directly, not against the signal rows just retired: a
            # suggestion may outlive its signal, and the label is the evidence.
            if proposed and (proposed in labels or not _plausible_label(proposed)):
                suggestion.status = "dismissed"
                suggestion.resolved_at = service.now()
                suggestion.resolved_by = "maintenance"
                suggestion.resolution_reason = (
                    "the label is prose, not a field name"
                )
                report["suggestions_withdrawn"] += 1

        db.commit()
    return report


def sweep(instance_id: str, *, apply: bool, close_merges: bool) -> dict:
    report = {
        "instance_id": instance_id,
        "entities": 0,
        "invalid": 0,
        "rejected": 0,
        "protected_by_card": 0,
        "protected_by_status": 0,
        "merge_suggestions_closed": 0,
        "by_type": {},
        "examples": [],
        "applied": apply,
    }

    with instance_session(instance_id) as (local, db):
        instance = db.get(KBInstance, instance_id)
        if instance is None:
            raise SystemExit(f"Instance {instance_id} not found")

        document = service.ontology_document(db, instance_id)
        concepts = entity_validation.concepts_by_type(document)

        carded = {
            row[0]
            for row in db.query(KBWikiPage.entity_id)
            .filter(KBWikiPage.instance_id == instance_id, KBWikiPage.entity_id.isnot(None))
            .all()
        }

        entities = db.query(KBEntity).filter(KBEntity.instance_id == instance_id).all()
        report["entities"] = len(entities)

        doomed = []
        for entity in entities:
            if entity.status != "proposed":
                report["protected_by_status"] += 1
                continue
            verdict = entity_validation.validate_name(
                entity.name, entity.entity_type, concepts_by_type=concepts
            )
            if verdict.ok:
                continue
            if entity.id in carded:
                report["protected_by_card"] += 1
                continue
            doomed.append((entity, verdict.reason))

        report["invalid"] = len(doomed)
        for entity, reason in doomed:
            report["by_type"][entity.entity_type] = report["by_type"].get(entity.entity_type, 0) + 1
            if len(report["examples"]) < 40:
                report["examples"].append(
                    {"name": entity.name, "type": entity.entity_type, "reason": reason}
                )

        if not apply:
            return report

        doomed_ids = {entity.id for entity, _ in doomed}
        for entity, reason in doomed:
            entity.status = "rejected"
            provenance = dict(entity.provenance or {})
            provenance["rejection"] = {
                "basis": "name does not fit the assigned type",
                "reason": reason,
                "actor": "maintenance",
            }
            entity.provenance = provenance
        report["rejected"] = len(doomed)
        db.flush()

        if close_merges and doomed_ids:
            open_merges = (
                db.query(KBSuggestion)
                .filter(
                    KBSuggestion.instance_id == instance_id,
                    KBSuggestion.suggestion_type == "entity_merge",
                    KBSuggestion.status == "pending",
                )
                .all()
            )
            for suggestion in open_merges:
                payload = suggestion.payload or {}
                touches = {payload.get("source_id"), payload.get("target_id")} & doomed_ids
                if not touches:
                    continue
                suggestion.status = "dismissed"
                suggestion.resolved_at = service.now()
                suggestion.resolved_by = "maintenance"
                suggestion.resolution_reason = (
                    "one of the nodes is not a thing of its assigned type"
                )
                report["merge_suggestions_closed"] += 1

        service._audit(
            db,
            instance_id,
            "invalid_entities_rejected",
            actor="maintenance",
            target_type="instance",
            target_id=instance_id,
            detail={
                "rejected": report["rejected"],
                "protected_by_card": report["protected_by_card"],
                "protected_by_status": report["protected_by_status"],
                "merge_suggestions_closed": report["merge_suggestions_closed"],
            },
        )
        db.commit()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True, help="KB instance id (kbi_...)")
    parser.add_argument("--apply", action="store_true", help="Mark them rejected")
    parser.add_argument(
        "--close-merges",
        action="store_true",
        help="Dismiss pending merge proposals that reference a rejected node",
    )
    parser.add_argument(
        "--prune-unmapped",
        action="store_true",
        help="Retire unmapped labels that are prose rather than field names",
    )
    args = parser.parse_args()

    report = sweep(args.instance, apply=args.apply, close_merges=args.close_merges)
    if args.prune_unmapped:
        report.update(prune_unmapped(args.instance, apply=args.apply))
    for key in (
        "instance_id",
        "entities",
        "invalid",
        "rejected",
        "protected_by_card",
        "protected_by_status",
        "merge_suggestions_closed",
        "unmapped_signals",
        "signals_retired",
        "suggestions_withdrawn",
    ):
        if key not in report:
            continue
        print(f"{key}: {report[key]}")
    print("by_type:", dict(sorted(report["by_type"].items(), key=lambda kv: -kv[1])[:12]))
    print("\nExamples:")
    for item in report["examples"][:20]:
        print(f"  {item['name']!r} as {item['type']} — {item['reason']}")
    if not args.apply:
        print("\nDry run. Re-run with --apply to reject them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
