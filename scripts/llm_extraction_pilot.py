#!/usr/bin/env python3
"""Run the model-assisted extractor over a bounded sample, and measure it.

Why a pilot rather than a run
-----------------------------
The deterministic extractor reads structure; prose it cannot parse yields names
and nothing else, so a card is written from passages rather than facts. The model
pass is the only thing that produces facts and relationships from that prose, and
it is expensive: measured on this deployment, roughly 70–110 seconds per document.
Re-deriving the whole corpus is about two days, so the decision to do it should
rest on evidence from a sample rather than on hope.

This reports what the pass actually produces — entities, properties, triples, and
the rejected candidates — per document and in total, so the trade can be judged.
It can also write the result into the graph (``--apply``); without it, nothing is
changed.

One document at a time, deliberately. Six concurrent requests OOM-killed the
model server on 2026-12-12 (18.7 GB peak), and a killed server is not a slow
answer: it is every card in flight falling back to a facts dump.

    python scripts/llm_extraction_pilot.py --instance kbi_... --limit 15
    python scripts/llm_extraction_pilot.py --instance kbi_... --limit 15 --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
for _candidate in (os.path.join(_HERE, "..", "backend"), os.path.join(_HERE, "..")):
    if os.path.isdir(os.path.join(_candidate, "app")):
        sys.path.insert(0, _candidate)
        break

from sqlalchemy import func  # noqa: E402

from app.models.sql.kb import KBInstance, KBRegistryDocument  # noqa: E402
from app.services.kb import extraction, service  # noqa: E402
from app.services.kb.session import instance_session  # noqa: E402


def run(instance_id: str, *, limit: int, apply: bool, min_chars: int) -> dict:
    report: dict = {
        "instance_id": instance_id,
        "mode": extraction.extraction_mode(),
        "documents": [],
        "totals": {
            "documents": 0,
            "failed": 0,
            "entities": 0,
            "properties": 0,
            "triples": 0,
            "rejected": 0,
            "seconds": 0.0,
        },
        "applied": apply,
    }

    with instance_session(instance_id) as (_local, db):
        instance = db.get(KBInstance, instance_id)
        if instance is None:
            raise SystemExit(f"Instance {instance_id} not found")

        ontology = service.ontology_document(db, instance_id)
        docs = (
            db.query(KBRegistryDocument)
            .filter(
                KBRegistryDocument.instance_id == instance_id,
                KBRegistryDocument.status == "ingested",
                KBRegistryDocument.content_text.isnot(None),
            )
            # Longest first: the pass costs the same per call but a larger
            # document has more to give, so a sample should not be dominated by
            # one-paragraph pages.
            .order_by(func.length(KBRegistryDocument.content_text).desc())
            .limit(limit)
            .all()
        )

        for position, doc in enumerate(docs, start=1):
            text = doc.content_text or ""
            if len(text) < min_chars:
                continue
            started = time.time()
            result = extraction.extract_document(
                text,
                ontology,
                document_title=doc.title or doc.id,
                ontology_version=instance.ontology_version,
                mode="llm",
            )
            elapsed = time.time() - started
            payload = result.as_dict()
            stats = payload["stats"]

            entry = {
                "id": doc.id,
                "title": (doc.title or "")[:70],
                "chars": len(text),
                "method": payload["method"],
                "degraded": payload.get("degraded"),
                "entities": stats["entities"],
                "properties": stats["properties"],
                "triples": stats["triples"],
                "rejected": stats["rejected"],
                "seconds": round(elapsed, 1),
                "samples": {
                    "entities": payload["entities"][:6],
                    "triples": payload["triples"][:4],
                    "properties": payload["properties"][:3],
                },
            }
            report["documents"].append(entry)
            report["totals"]["documents"] += 1
            report["totals"]["seconds"] += elapsed
            for key in ("entities", "properties", "triples", "rejected"):
                report["totals"][key] += stats[key]
            if payload.get("degraded"):
                report["totals"]["failed"] += 1

            print(
                f"  {position}/{len(docs)} {entry['method']:12} "
                f"ents={stats['entities']:3} props={stats['properties']:3} "
                f"trip={stats['triples']:3} {elapsed:5.0f}s  {entry['title'][:44]}",
                flush=True,
            )

            if apply and not payload.get("degraded"):
                # Store the model's facts exactly as a normal extraction would.
                doc.crawl_metadata = {
                    **(doc.crawl_metadata or {}),
                    "triples": payload["triples"],
                    "properties": payload["properties"],
                    "entities": payload["entities"],
                    "extraction": payload,
                    "indexed": False,
                }
                doc.extraction_state = "extracted"
                doc.extraction_version = (doc.extraction_version or 0) + 1
                db.commit()
                try:
                    service.index_document(db, instance, doc, actor="llm-pilot")
                except Exception as exc:  # one document must not stop the pilot
                    db.rollback()
                    entry["index_error"] = f"{type(exc).__name__}: {exc}"[:200]

    totals = report["totals"]
    if totals["documents"]:
        totals["seconds_per_document"] = round(totals["seconds"] / totals["documents"], 1)
        # Extrapolation for the whole corpus, so the cost of the real run is a
        # number rather than an adjective.
        with instance_session(instance_id) as (_local, db):
            corpus = (
                db.query(KBRegistryDocument)
                .filter(
                    KBRegistryDocument.instance_id == instance_id,
                    KBRegistryDocument.status == "ingested",
                )
                .count()
            )
        totals["corpus_documents"] = corpus
        totals["projected_hours"] = round(
            corpus * totals["seconds_per_document"] / 3600, 1
        )
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance", required=True)
    parser.add_argument("--limit", type=int, default=15, help="Documents to sample")
    parser.add_argument("--min-chars", type=int, default=2000)
    parser.add_argument(
        "--apply", action="store_true", help="Write the results into the graph"
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Where to write the full report. Default /tmp, which is lost with an "
        "ephemeral container — pass a mounted path to keep it.",
    )
    args = parser.parse_args()

    # The pilot decides the mode, not the environment: that is the whole point of
    # running it.
    os.environ["KB_EXTRACTION_MODE"] = "llm"
    report = run(
        args.instance,
        limit=args.limit,
        apply=args.apply,
        min_chars=args.min_chars,
    )
    print(json.dumps(report["totals"], indent=2))
    out = args.out or f"/tmp/llm-pilot-{int(time.time())}.json"
    with open(out, "w") as handle:
        json.dump(report, handle, indent=2, default=str)
    print(f"full report: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
