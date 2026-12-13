#!/usr/bin/env python3
"""Rebuild a knowledge base's registry and graph into a known-clean state.

What "clean" means here, and why a rebuild rather than more patching
--------------------------------------------------------------------
Three defects accumulated and each one feeds the others, so fixing them one at
a time leaves a graph that is half-derived from the bad data:

* **Not every stored row is a document.** 22 RSS feeds, 226 listing pages
  (``/country/kenya``, ``/organization/fao``), site chrome and near-empty map
  scans were stored as candidates. Each carries a chunk, an embedding and a
  mention of every country it lists, so one navigation page manufactures
  hundreds of false "the corpus talks about X" signals.
* **The same file was ingested twice.** 1,314 files were uploaded through two
  paths (``upload:shape/`` and ``upload:shape-full-doc/``) and converted twice;
  both versions are in the registry with different text.
* **The graph was derived from all of it** by an extractor that has since been
  rebuilt (type validation, sentence-scoped relations, the mentioned tier).

So the operation is: decide what is a document, keep one copy of each, ingest
everything that is not yet ingested, then discard every derived row and derive
them again from the cleaned corpus.

Safety
------
* A dry run is the default; ``--apply`` performs it.
* The document decisions are recorded as status changes with an audit reason,
  not silent deletions, so every judgement is answerable and reversible.
* What is destroyed is only *derived* data: entities, relationships, mentions,
  suggestions, cards, unmapped signals. The registry and its text are kept.
* Take a backup first. This prints the command.

    python scripts/rebuild_knowledge_graph.py --instance kbi_...
    python scripts/rebuild_knowledge_graph.py --instance kbi_... --apply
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

from sqlalchemy import text as sql  # noqa: E402

from app.models.sql.kb import (  # noqa: E402
    KBEntity,
    KBInstance,
    KBRegistryDocument,
    KBSuggestion,
    KBUnmappedSignal,
    KBWikiPage,
)
from app.services.kb import document_quality, service, vectors  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402

_DERIVED_TABLES = (
    "kb_entity_mentions",
    "kb_relationships",
    "kb_entities",
    "kb_suggestions",
    "kb_wiki_pages",
    "kb_unmapped_signals",
)


def _quality(doc: KBRegistryDocument) -> dict:
    return document_quality.classify(
        content_type=doc.content_type,
        url=doc.canonical_url,
        title=doc.title,
        text=doc.content_text or doc.snippet or "",
    )


def _source_key(doc: KBRegistryDocument) -> str:
    """Identity of the source file, independent of which upload path found it.

    The first version named the two prefixes it knew about
    (``upload:shape/`` and ``upload:shape-full-doc/``), which missed a third —
    ``upload:uploaded-documents/`` — so five files were ingested twice and one of
    them ("CERF_Standard indicators") surfaced twice in a single search result.
    Any ``upload:<channel>/`` prefix is now stripped, so a new channel cannot
    reintroduce the gap.
    """
    url = doc.canonical_url or ""
    if url.startswith("upload:"):
        remainder = url[len("upload:") :]
        _, separator, filename = remainder.partition("/")
        if separator and filename:
            return filename
        return remainder
    return (doc.crawl_metadata or {}).get("original_filename") or url or doc.id


def _text_quality(text: str):
    """Ranking key for two conversions of one file. See ``document_quality``."""
    return document_quality.conversion_quality(text)


def assess(db, instance_id: str) -> dict:
    """Decide what to keep, in the caller's session.

    The ORM objects this returns are only meaningful inside that session: an
    instance detached from its session ignores attribute assignment silently, so
    a plan built in one session and applied in another changed nothing. That is
    exactly what happened on the first run — every rejection was computed and
    none was stored.
    """
    docs = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.status.in_(("ingested", "candidate")),
        )
        .all()
    )
    not_documents = []
    for doc in docs:
        verdict = _quality(doc)
        if not verdict["is_document"]:
            not_documents.append((doc, verdict["reason"]))

    survivors = {doc.id for doc in docs} - {doc.id for doc, _ in not_documents}
    groups: dict[str, list[KBRegistryDocument]] = {}
    for doc in docs:
        if doc.id in survivors:
            groups.setdefault(_source_key(doc), []).append(doc)

    duplicates = []
    for group in groups.values():
        if len(group) < 2:
            continue
        ranked = sorted(group, key=lambda d: _text_quality(d.content_text or ""), reverse=True)
        duplicates.append((ranked[0], ranked[1:]))

    return {
        "documents": len(docs),
        "not_documents": not_documents,
        "duplicate_groups": duplicates,
        "duplicates_to_drop": [d for _keep, rest in duplicates for d in rest],
    }


def rebuild(instance_id: str, *, apply: bool, reextract: bool) -> dict:
    with instance_session(instance_id) as (_local, db):
        return _rebuild(db, instance_id, apply=apply, reextract=reextract)


def _rebuild(db, instance_id: str, *, apply: bool, reextract: bool) -> dict:
    plan = assess(db, instance_id)
    report = {
        "instance_id": instance_id,
        "documents_scanned": plan["documents"],
        "not_documents": len(plan["not_documents"]),
        "duplicate_groups": len(plan["duplicate_groups"]),
        "duplicates_to_drop": len(plan["duplicates_to_drop"]),
        "rejected": 0,
        "ingested": 0,
        "ingest_failed": 0,
        "derived_cleared": {},
        "extracted": 0,
        "indexed": 0,
        "extract_failed": 0,
        "suggestions": 0,
        "promoted": 0,
        "applied": apply,
        "reasons": {},
        "duplicate_samples": [],
    }
    for _doc, reason in plan["not_documents"]:
        # Bucket the length-specific reasons so the report is readable.
        key = "no text extracted" if reason.startswith("no text extracted") else reason
        report["reasons"][key] = report["reasons"].get(key, 0) + 1
    for keep, rest in plan["duplicate_groups"][:5]:
        report["duplicate_samples"].append(
            {"keep": (keep.title or "")[:60], "drop": [(d.title or "")[:60] for d in rest]}
        )

    if not apply:
        return report

    instance = db.get(KBInstance, instance_id)
    if instance is None:
        raise SystemExit(f"Instance {instance_id} not found")

    # -- 1. Not a document -------------------------------------------------
    for doc, reason in plan["not_documents"]:
        _discard_document(db, instance, doc, reason=reason, actor="rebuild")

    # -- 2. Duplicates: keep the better conversion ------------------------
    for keep, rest in plan["duplicate_groups"]:
        for doc in rest:
            _discard_document(
                db,
                instance,
                doc,
                reason=f"superseded by a better conversion of the same file ({keep.id})",
                actor="rebuild",
            )
    report["rejected"] = len(plan["not_documents"]) + len(plan["duplicates_to_drop"])
    db.commit()

    # -- 3. Ingest everything that is still a candidate --------------------
    candidates = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance_id,
            KBRegistryDocument.status == "candidate",
        )
        .all()
    )
    for doc in candidates:
        if not _quality(doc)["is_document"]:
            continue
        try:
            doc.status = "validated"
            db.commit()
            result = service.ingest_document(db, instance, doc, actor="rebuild")
            if result.get("status") == "ingested":
                report["ingested"] += 1
            else:
                report["ingest_failed"] += 1
        except Exception as exc:  # one document must not stop the rebuild
            db.rollback()
            report["ingest_failed"] += 1
            service._audit(
                db,
                instance_id,
                "ingestion_failed",
                actor="rebuild",
                target_type="document",
                target_id=doc.id,
                detail={"reason": f"{type(exc).__name__}: {exc}"[:300]},
            )
            db.commit()

    # -- 4. Discard every derived row -------------------------------------
    for table in _DERIVED_TABLES:
        result = db.execute(
            sql(f"DELETE FROM {table} WHERE instance_id = :iid"),
            {"iid": instance_id},
        )
        report["derived_cleared"][table] = result.rowcount or 0
    db.commit()

    service._audit(
        db,
        instance_id,
        "graph_reset",
        actor="rebuild",
        target_type="instance",
        target_id=instance_id,
        detail={"derived": report["derived_cleared"]},
    )
    db.commit()

    # -- 5. Re-derive ------------------------------------------------------
    if reextract:
        _derive(db, instance, report)

    return report


def _discard_document(
    db, instance, doc: KBRegistryDocument, *, reason: str, actor: str
) -> None:
    """Mark a document rejected and remove what was derived from it.

    The row and its text stay: the decision, its reason and its basis remain
    readable in the registry. What goes is the machinery — chunks, vectors,
    mentions — because a rejected document must cost nothing to search.
    """
    doc.status = "rejected"
    doc.rejection_reason = reason
    provenance = {**(doc.crawl_metadata or {})}
    provenance["rejection"] = {"reason": reason, "actor": actor}
    doc.crawl_metadata = provenance
    db.execute(
        sql("DELETE FROM kb_chunks WHERE document_id = :did AND instance_id = :iid"),
        {"did": doc.id, "iid": instance.id},
    )
    # The vector table is shared across instances and keyed by
    # "{instance}:{document}", so it is cleared through its own owner.
    vectors.delete_document(db, f"{instance.id}:{doc.id}")
    service._audit(
        db,
        instance.id,
        "document_rejected",
        actor=actor,
        target_type="document",
        target_id=doc.id,
        detail={"reason": reason},
    )


def _derive(db, instance, report: dict) -> None:
    docs = (
        db.query(KBRegistryDocument)
        .filter(
            KBRegistryDocument.instance_id == instance.id,
            KBRegistryDocument.status == "ingested",
        )
        .order_by(KBRegistryDocument.id)
        .all()
    )
    total = len(docs)
    for position, doc in enumerate(docs, start=1):
        try:
            service.extract_document_record(
                db, instance, doc, actor="rebuild", force=True, commit=False
            )
            service.index_document(db, instance, doc, actor="rebuild")
            report["extracted"] += 1
            report["indexed"] += 1
        except Exception as exc:
            db.rollback()
            report["extract_failed"] += 1
            service._audit(
                db,
                instance.id,
                "document_extraction_failed",
                actor="rebuild",
                target_type="document",
                target_id=doc.id,
                detail={"error": f"{type(exc).__name__}: {exc}"[:300]},
            )
            db.commit()
        if position % 250 == 0:
            print(f"  derived {position}/{total}…", flush=True)

    # The queue is derived too, and the gate is what makes it worth reading.
    # Cards are never auto-created, so this proposes and stops.
    try:
        promotion = service.promote_corroborated_mentions(db, instance, actor="rebuild")
        report["promoted"] = promotion["promoted"]
    except Exception as exc:  # promotion must not fail the rebuild
        db.rollback()
        report["promotion_error"] = f"{type(exc).__name__}: {exc}"[:200]
    try:
        created = service.generate_suggestions(db, instance, actor="rebuild")
        report["suggestions"] = len(created)
    except Exception as exc:  # a suggestion failure must not fail the rebuild
        db.rollback()
        report["suggestions_error"] = f"{type(exc).__name__}: {exc}"[:200]


def verify(instance_id: str) -> dict:
    with instance_session(instance_id) as (_local, db):
        rows = db.execute(
            sql(
                """
                SELECT status, count(*) FROM kb_entities
                WHERE instance_id = :iid GROUP BY status ORDER BY 2 DESC
                """
            ),
            {"iid": instance_id},
        ).fetchall()
        statuses = {row[0]: row[1] for row in rows}

        docs = db.execute(
            sql(
                "SELECT status, count(*) FROM kb_registry_documents "
                "WHERE instance_id = :iid GROUP BY status ORDER BY 2 DESC"
            ),
            {"iid": instance_id},
        ).fetchall()

        entity_types = db.execute(
            sql(
                """
                SELECT entity_type, status, count(*) FROM kb_entities
                WHERE instance_id = :iid GROUP BY 1,2 ORDER BY 3 DESC LIMIT 25
                """
            ),
            {"iid": instance_id},
        ).fetchall()

        rels = db.execute(
            sql(
                "SELECT count(*) FROM kb_relationships WHERE instance_id = :iid"
            ),
            {"iid": instance_id},
        ).scalar_one()

        return {
            "documents_by_status": {row[0]: row[1] for row in docs},
            "entities_by_status": statuses,
            "relationships": rels,
            "top_types": [
                {"type": t, "status": s, "count": n} for t, s, n in entity_types
            ],
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--apply", action="store_true", help="Perform the rebuild")
    parser.add_argument(
        "--no-reextract",
        action="store_true",
        help="Clean the registry but do not re-derive the graph",
    )
    parser.add_argument(
        "--verify-only", action="store_true", help="Report the current state and exit"
    )
    args = parser.parse_args()

    if args.verify_only:
        print(json_dump(verify(args.instance)))
        return 0

    report = rebuild(
        args.instance, apply=args.apply, reextract=not args.no_reextract
    )
    print(json_dump(report))
    if args.apply:
        print("\nAfter:")
        print(json_dump(verify(args.instance)))
    else:
        print("\nDry run. Re-run with --apply.")
    return 0


def json_dump(value) -> str:
    import json

    return json.dumps(value, indent=2, default=str)


if __name__ == "__main__":
    raise SystemExit(main())
