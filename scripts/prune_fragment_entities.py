#!/usr/bin/env python3
"""Remove graph nodes whose name is a sentence fragment.

Extraction bounded a relation operand to 60 characters and then accepted it if it
contained a letter. A clause fits inside 60 characters, so prose like

    "Pre-eclampsia is a hypertensive disorder that affects In Asia"

became two entities named *"Pre-eclampsia is a hypertensive disorder that"* and
*"In Asia"*, both typed as the ontology root. The guard is now in
`extraction._plausible_name`, so no new fragment is created — but the nodes it
already created stay in the graph until something removes them, and every one of
them is a false entity a curator has to look at and a candidate for a merge.

This removes them, and only them:

* the name fails the same `_plausible_name` test extraction now applies;
* the entity is still `proposed` — never `approved` or `rejected`. A person who
  curated a node has made a judgement, and a heuristic does not get to overturn
  it. That is also why `approved` nodes are reported rather than deleted even
  when they look like fragments.

Relationships are removed with the entity, and the triples that produced the
entity are pruned from each affected document's `crawl_metadata`, so a later
re-extraction agrees with the graph instead of re-creating what was deleted.

Dry run by default. `--apply` performs the deletions. Per-instance, because the
graph lives in the instance database.

    python scripts/prune_fragment_entities.py --instance kbi_... --apply
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

# Run from the repository root or from /app in the image; adding both means
# the script works in either, rather than failing on a path that only
# exists in one of them.
_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (os.path.join(_HERE, "..", "backend"), os.path.join(_HERE, "..")):
    if os.path.isdir(os.path.join(_candidate, "app")):
        sys.path.insert(0, _candidate)
        break

from app.database import init_db  # noqa: E402
from app.models.sql.kb import (  # noqa: E402
    KBAuditEvent,
    KBEntity,
    KBInstance,
    KBRegistryDocument,
    KBRelationship,
    KBSuggestion,
    KBWikiPage,
)
from app.services.kb.extraction import _plausible_name  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402


def _fragment(entry: KBEntity) -> bool:
    return not _plausible_name(entry.name)


def _triple_operands(triple: object) -> tuple[str, str] | None:
    """The subject and object of a stored triple, whatever its shape.

    Two shapes exist in `crawl_metadata["triples"]`: the documented object form
    (`{subject, object, …}`) and a legacy positional list
    (`[subject, subject_type, predicate, object, object_type, confidence]`).
    Assuming the dict form aborted a prune run on the first legacy document,
    after the deletions were staged — a rolled-back transaction, but only because
    the failure happened before the commit.
    """
    if isinstance(triple, dict):
        subject = triple.get("subject")
        obj = triple.get("object")
        return (str(subject), str(obj)) if subject is not None and obj is not None else None
    if isinstance(triple, list) and len(triple) >= 4:
        return str(triple[0]), str(triple[3])
    return None


def prune(instance_id: str, *, apply: bool) -> dict:
    report = {
        "instance_id": instance_id,
        "scanned": 0,
        "fragments": [],
        "protected": [],
        "entities_deleted": 0,
        "relationships_deleted": 0,
        "documents_pruned": 0,
        "triples_pruned": 0,
        "suggestions_closed": 0,
        "applied": apply,
    }

    with instance_session(instance_id) as (_local, db):
        entities = (
            db.query(KBEntity).filter(KBEntity.instance_id == instance_id).all()
        )
        report["scanned"] = len(entities)

        doomed = []
        # An entity a card is built on is a curated artifact even when the name
        # looks wrong: removing it would orphan the page. Reported, never
        # deleted, whatever its status.
        carded = {
            row[0]
            for row in db.query(KBWikiPage.entity_id)
            .filter(
                KBWikiPage.instance_id == instance_id,
                KBWikiPage.entity_id.isnot(None),
            )
            .all()
        }
        for entity in entities:
            if not _fragment(entity):
                continue
            if entity.id in carded:
                report["protected"].append(
                    {
                        "id": entity.id,
                        "name": entity.name,
                        "status": entity.status,
                        "because": "a card is built on it",
                    }
                )
                continue
            if (entity.status or "").lower() != "proposed":
                # A curator touched it. Report, do not remove.
                report["protected"].append(
                    {
                        "id": entity.id,
                        "name": entity.name,
                        "status": entity.status,
                        "because": "not proposed",
                    }
                )
                continue
            doomed.append(entity)

        report["fragments"] = [
            {"id": entity.id, "name": entity.name, "entity_type": entity.entity_type}
            for entity in doomed
        ]

        if not apply:
            return report

        ids = [entity.id for entity in doomed]
        names = {entity.name for entity in doomed}

        relationships = (
            db.query(KBRelationship)
            .filter(
                KBRelationship.instance_id == instance_id,
                (KBRelationship.subject_id.in_(ids))
                | (KBRelationship.object_id.in_(ids)),
            )
            .all()
        )
        for relationship in relationships:
            db.delete(relationship)
        # Flush before deleting entities. The foreign key cascades, so deleting an
        # entity removes its edges anyway — and if the entities flush first, the
        # explicit relationship DELETE matches nothing and SQLAlchemy reports it
        # as a mismatch. The rows are gone either way; the count is only true
        # when the deletes happen in the order they are reported.
        db.flush()
        report["relationships_deleted"] = len(relationships)

        for entity in doomed:
            db.delete(entity)
        report["entities_deleted"] = len(doomed)

        # Prune the derived facts so re-extraction does not recreate them. The
        # triples are stored per document in crawl_metadata; a triple is stale if
        # either operand is one of the removed names.
        documents = (
            db.query(KBRegistryDocument)
            .filter(KBRegistryDocument.instance_id == instance_id)
            .all()
        )
        for document in documents:
            metadata = document.crawl_metadata or {}
            triples = metadata.get("triples") or []
            if not triples:
                continue
            kept = []
            for triple in triples:
                operands = _triple_operands(triple)
                if operands and (operands[0] in names or operands[1] in names):
                    continue
                kept.append(triple)
            if len(kept) == len(triples):
                continue
            removed = len(triples) - len(kept)
            document.crawl_metadata = {**metadata, "triples": kept}
            report["documents_pruned"] += 1
            report["triples_pruned"] += removed

        # Close suggestions about entities that no longer exist. They are
        # dismissed, not deleted: the queue is a record of what the system
        # proposed, and "this was proposed and then withdrawn because the entity
        # was a misparse" is a fact worth keeping. A dismissed suggestion also
        # stops blocking re-proposal, where a deleted row would leave nothing to
        # explain the gap.
        #
        # Membership is "the entity is gone", not "the entity was just deleted":
        # a second run with nothing left to prune must still close suggestions
        # left dangling by the first, or the queue keeps proposing merges into
        # nodes that are not there.
        surviving = {
            row[0]
            for row in db.query(KBEntity.id)
            .filter(KBEntity.instance_id == instance_id)
            .all()
        }
        open_suggestions = (
            db.query(KBSuggestion)
            .filter(
                KBSuggestion.instance_id == instance_id,
                KBSuggestion.status.in_(["pending", "approved"]),
            )
            .all()
        )
        for suggestion in open_suggestions:
            payload = suggestion.payload or {}
            # A suggestion can reference an entity through `entity_id` or through
            # its payload: a merge names its target in `target_id` and may leave
            # `entity_id` unset. Checking only the column left merges standing
            # that pointed at nodes this run had just deleted.
            referenced = {
                suggestion.entity_id,
                payload.get("entity_id"),
                payload.get("target_id"),
            }
            referenced.discard(None)
            if not referenced:
                continue
            if not referenced.issubset(surviving):
                suggestion.status = "dismissed"
                suggestion.resolved_at = datetime.now(timezone.utc)
                suggestion.resolved_by = "maintenance"
                suggestion.resolution_reason = (
                    "Withdrawn: the entity this concerned was a sentence "
                    "fragment, not a real node."
                )
                report["suggestions_closed"] += 1

        db.add(
            KBAuditEvent(
                instance_id=instance_id,
                event_type="fragment_entities_pruned",
                actor="maintenance",
                target_type="entity",
                target_id=None,
                detail={
                    "entities": report["entities_deleted"],
                    "relationships": report["relationships_deleted"],
                    "documents": report["documents_pruned"],
                    "triples": report["triples_pruned"],
                    "suggestions_closed": report["suggestions_closed"],
                    "reason": "name is a sentence fragment, not a noun phrase",
                },
            )
        )
        db.commit()
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True, help="KB instance id (kbi_…)")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Delete the fragments. Without this the run only reports them.",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Every active instance, rather than the one named.",
    )
    args = parser.parse_args()

    init_db()
    targets = [args.instance]
    if args.all:
        from app.database import SessionLocal

        with SessionLocal() as control:
            targets = [
                row.id
                for row in control.query(KBInstance)
                .filter(KBInstance.status == "active")
                .all()
            ]

    exit_code = 0
    for instance_id in targets:
        report = prune(instance_id, apply=args.apply)
        mode = "APPLIED" if report["applied"] else "DRY RUN"
        print(f"\n=== {instance_id} ({mode}) ===")
        print(f"entities scanned      : {report['scanned']}")
        print(f"fragments found       : {len(report['fragments'])}")
        print(f"protected (curated)   : {len(report['protected'])}")
        for entry in report["fragments"][:40]:
            print(f"  - [{entry['entity_type']}] {entry['name']}")
        if len(report["fragments"]) > 40:
            print(f"  … and {len(report['fragments']) - 40} more")
        for entry in report["protected"][:10]:
            print(f"  ! kept [{entry['status']}] {entry['name']} — {entry.get('because', '')}")
        if report["applied"]:
            print(f"entities deleted      : {report['entities_deleted']}")
            print(f"relationships deleted : {report['relationships_deleted']}")
            print(f"documents pruned      : {report['documents_pruned']}")
            print(f"triples pruned        : {report['triples_pruned']}")
            print(f"suggestions closed    : {report['suggestions_closed']}")
        elif report["fragments"]:
            print("Nothing was changed. Re-run with --apply to delete these.")
            exit_code = 2
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
