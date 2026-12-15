"""Hybrid retrieval over one knowledge base: lexical + semantic, fused.

Why fuse rather than pick
-------------------------
The two retrievers fail in different directions. Semantic search finds the
passage that means the same thing in different words but misses a rare proper
noun it has no vector for; lexical search finds ``Kakuma`` exactly but returns
nothing for "what happens when the rains fail". A curator asking a question needs
both, and needs to know which one answered.

Design
------
* **Reciprocal rank fusion** (RRF) combines the two ranked lists. RRF is used
  instead of score blending because the two scores are not comparable (cosine
  similarity in [0,1] vs a term-match count); RRF only uses rank, so no
  normalisation assumption is needed. ``k`` damps the tail.
* **Weights are per instance** (``kb_instance_settings.search``), so an instance
  whose documents are mostly scanned forms can lean lexical without a code
  change.
* **Degradation is reported.** If the embedding server is down, the semantic arm
  is empty and ``degraded`` says why; the lexical results are still returned and
  labelled, never silently relabelled as the whole answer.

The response keeps the keys the existing UI reads (``document_id``, ``title``,
``url``, ``snippet``, ``similarity``) and adds ``sources`` plus ``score``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from app.models.sql.kb import KBChunk, KBEntity, KBRegistryDocument, KBWikiPage

log = logging.getLogger(__name__)

MAX_TERMS = 8
RECENCY_SCALE_DAYS = 365


@dataclass
class Hit:
    key: str                      # stable identity for fusion
    kind: str                     # "card" | "document"
    payload: Dict[str, Any] = field(default_factory=dict)
    lexical_rank: Optional[int] = None
    semantic_rank: Optional[int] = None
    lexical_score: float = 0.0
    semantic_score: float = 0.0
    score: float = 0.0
    sources: List[str] = field(default_factory=list)


def _terms(query: str) -> List[str]:
    words = re.split(r"[^0-9A-Za-z\u00C0-\u024F]+", (query or "").lower())
    return [w for w in words if len(w) >= 3][:MAX_TERMS]


# ----------------------------------------------------------------------
# Lexical arm
# ----------------------------------------------------------------------
def _documents_with_sections(db: Session, instance_id: str, section_types: List[str]) -> set:
    """Document ids having at least one chunk of a requested section type.

    Filtering at the document level is the useful granularity for a caller: a
    curator asking for "findings" wants reports that contain findings, not a
    chunk list with the surrounding evidence stripped out.
    """
    if not section_types:
        return set()
    rows = (
        db.query(KBChunk.document_id)
        .filter(
            KBChunk.instance_id == instance_id,
            KBChunk.section_type.in_(section_types),
        )
        .distinct()
        .all()
    )
    return {row[0] for row in rows}


def _lexical(db: Session, instance_id: str, query: str, limit: int) -> List[Hit]:
    terms = _terms(query)
    if not terms:
        return []

    # Cards: title and section text live in JSON, so the match is a Python-side
    # check over a bounded candidate set rather than a JSON-path query (which
    # cannot use an index and varies between PostgreSQL versions).
    card_hits: List[Hit] = []
    cards = (
        db.query(KBWikiPage)
        .filter(KBWikiPage.instance_id == instance_id, KBWikiPage.status.in_(["approved", "draft", "stale"]))
        .order_by(KBWikiPage.updated_at.desc())
        .limit(500)
        .all()
    )
    for card in cards:
        haystack = " ".join(
            [card.title or ""] + [str(v) for v in (card.sections or {}).values()]
        ).lower()
        matched = sum(1 for term in terms if term in haystack)
        if not matched:
            continue
        card_hits.append(
            Hit(
                key=f"page:{card.id}",
                kind="card",
                payload={
                    "kind": "card",
                    "page_id": card.id,
                    "title": card.title,
                    "status": card.status,
                    "entity_type": card.entity_type,
                    "snippet": _excerpt(haystack, terms),
                    "locked_by": card.locked_by,
                },
                lexical_score=matched / len(terms),
            )
        )

    # Documents: full-text over kb_chunks (tsvector GIN, one row per matching
    # chunk) and a trigram-backed title match. The old query scanned all
    # 100 MB of content_text with ILIKE per term; a single term measured 586 ms
    # on the large KB. Chunks are the unit the embedding arm already ranks, so
    # the two arms now agree on granularity as well as by rank.
    doc_hits: Dict[str, Hit] = {}
    tsq = " | ".join(terms)
    try:
        chunk_rows = db.execute(
            text(
                """
                SELECT c.document_id, c.chunk_index, c.content,
                       ts_rank_cd(c.content_tsv, to_tsquery('simple', :tsq)) AS rank,
                       d.title, d.canonical_url, d.status, d.publication_date
                FROM kb_chunks c
                JOIN kb_registry_documents d ON d.id = c.document_id
                WHERE c.instance_id = :iid
                  AND d.instance_id = :iid
                  AND d.status IN ('validated', 'ingested', 'stale')
                  AND c.content_tsv @@ to_tsquery('simple', :tsq)
                ORDER BY rank DESC
                LIMIT :chunk_limit
                """
            ),
            {"iid": instance_id, "tsq": tsq, "chunk_limit": max(limit * 8, 80)},
        ).mappings().all()
    except Exception:
        # A database not yet migrated (no content_tsv) or a non-PostgreSQL test
        # session: fall back to the bounded ILIKE scan below.
        chunk_rows = []
    for row in chunk_rows:
        document_id = row["document_id"]
        if document_id in doc_hits:
            continue
        content = row["content"] or ""
        haystack = f"{row['title'] or ''} {content}".lower()
        matched = sum(1 for term in terms if term in haystack)
        if not matched:
            continue
        doc_hits[document_id] = Hit(
            key=f"document:{document_id}",
            kind="document",
            payload={
                "kind": "document",
                "document_id": document_id,
                "title": row["title"],
                "url": row["canonical_url"],
                "snippet": _excerpt(content, terms),
                "status": row["status"],
                "published_at": row["publication_date"].isoformat()
                if row["publication_date"]
                else None,
                "chunk_index": row["chunk_index"],
            },
            lexical_score=matched / len(terms) + min(float(row["rank"] or 0), 1.0) * 0.01,
        )
        if len(doc_hits) >= max(limit * 4, 40):
            break

    # Title matches (trigram GIN when pg_trgm is installed, ILIKE otherwise).
    try:
        title_conditions = [KBRegistryDocument.title.ilike(f"%{term}%") for term in terms]
        title_docs = (
            db.query(KBRegistryDocument)
            .filter(
                KBRegistryDocument.instance_id == instance_id,
                KBRegistryDocument.status.in_(["validated", "ingested", "stale"]),
                or_(*title_conditions),
            )
            .order_by(KBRegistryDocument.ingested_at.desc())
            .limit(max(limit * 4, 40))
            .all()
        )
    except Exception:
        title_docs = []
    for document in title_docs:
        if document.id in doc_hits:
            hit = doc_hits[document.id]
            hit.lexical_score = max(hit.lexical_score, sum(
                1 for term in terms if term in (document.title or "").lower()
            ) / len(terms))
            continue
        haystack = f"{document.title or ''} {document.snippet or ''}".lower()
        matched = sum(1 for term in terms if term in haystack)
        if not matched:
            continue
        doc_hits[document.id] = Hit(
            key=f"document:{document.id}",
            kind="document",
            payload={
                "kind": "document",
                "document_id": document.id,
                "title": document.title,
                "url": document.canonical_url,
                "snippet": _excerpt(haystack, terms),
                "status": document.status,
                "published_at": document.publication_date.isoformat()
                if document.publication_date
                else None,
            },
            lexical_score=matched / len(terms),
        )

    combined = sorted(
        card_hits + list(doc_hits.values()), key=lambda hit: hit.lexical_score, reverse=True
    )[:limit]
    for position, hit in enumerate(combined, start=1):
        hit.lexical_rank = position
    return combined


def _excerpt(haystack: str, terms: List[str], width: int = 260) -> str:
    """The window of text that best answers the query.

    Anchoring on the *earliest* occurrence across all terms is wrong for a large
    record file: "target Refugees and Asylum-seekers Moldova" matched "refugees"
    in the file's own header, so every hit on a 8,588-chunk activity file showed
    its first line and the matching passage was never visible. A window is chosen
    by how many distinct terms it contains, then by how early it starts, so the
    snippet shows the densest part of the answer rather than the nearest one.
    """
    if not haystack:
        return ""
    # Search case-insensitively but return the original text. Callers used to
    # lowercase the haystack themselves; quoting a chunk directly exposed the
    # assumption, and a sentence starting "Cholera" never matched the term
    # "cholera", so the window fell back to the chunk's opening line.
    lowered = haystack.lower()
    positions: Dict[str, List[int]] = {}
    for term in terms:
        found: List[int] = []
        start = lowered.find(term)
        # A handful per term is enough to find a dense window and keeps a long
        # document from turning the snippet into a scan of the whole file.
        while start >= 0 and len(found) < 200:
            found.append(start)
            start = lowered.find(term, start + 1)
        if found:
            positions[term] = found
    if not positions:
        return haystack[:width].strip()

    candidates = sorted({max(0, p - width // 3) for ps in positions.values() for p in ps})

    def score(start: int) -> Tuple[int, int]:
        window = lowered[start : start + width]
        distinct = sum(1 for term in terms if term in window)
        return distinct, -start

    best = max(candidates, key=score)
    return haystack[best : best + width].strip()


# ----------------------------------------------------------------------
# Semantic arm
# ----------------------------------------------------------------------
def _semantic(
    db: Session,
    instance_id: str,
    query: str,
    limit: int,
    embed: Optional[Callable[[str], List[float]]],
    terms: Optional[List[str]] = None,
) -> tuple[List[Hit], Optional[str]]:
    """Vector hits, one per document, quoted from the chunk that matched.

    The vector index is per chunk, so the row that scored best names the passage
    that answers the query. The snippet used to be the document's first 260
    characters instead, which on an 8,588-chunk activity file meant every hit
    showed its opening header and never the passage that matched. The best
    chunk is quoted; the whole-text window is only a fallback for a chunk that
    is momentarily missing.
    """
    embed = embed or _default_embed
    terms = terms if terms is not None else _terms(query)
    vector = embed(query)
    if not vector:
        return [], "embedding server unavailable"

    literal = "[" + ",".join(repr(float(v)) for v in vector) + "]"
    from app.services.kb import vectors

    vectors.configure_session(db)
    dims = vectors.dimensions()
    try:
        rows = db.execute(
            text(
                f"""
                SELECT document_id, metadata,
                       1 - (embedding::halfvec({dims}) <=> CAST(:q AS halfvec({dims}))) AS similarity
                FROM document_embeddings
                ORDER BY embedding::halfvec({dims}) <=> CAST(:q AS halfvec({dims}))
                LIMIT :limit
                """
            ),
            {"q": literal, "limit": max(limit * 3, 30)},
        ).fetchall()
    except Exception as exc:  # table missing on a partially provisioned database
        try:
            rows = db.execute(
                text(
                    """
                    SELECT document_id, metadata,
                           1 - (embedding <=> CAST(:q AS vector)) AS similarity
                    FROM document_embeddings
                    ORDER BY embedding <=> CAST(:q AS vector)
                    LIMIT :limit
                    """
                ),
                {"q": literal, "limit": max(limit * 3, 30)},
            ).fetchall()
        except Exception:
            return [], f"vector index unavailable: {str(exc)[:120]}"

    hits: List[Hit] = []
    seen = set()
    for row in rows:
        mapping = row._mapping
        metadata = mapping["metadata"] or {}
        document_id = metadata.get("document_id") or str(mapping["document_id"]).split(":")[-2]
        if document_id in seen:
            continue
        seen.add(document_id)

        # The chunk this vector belongs to, in the same instance. Mentioned
        # before the registry lookup below because the passage is the useful
        # part of the hit and the registry row only supplies the title.
        snippet = ""
        chunk_index = metadata.get("chunk_index")
        if chunk_index is not None:
            chunk = (
                db.query(KBChunk.content)
                .filter(
                    KBChunk.instance_id == instance_id,
                    KBChunk.document_id == document_id,
                    KBChunk.chunk_index == chunk_index,
                )
                .first()
            )
            if chunk and chunk[0]:
                snippet = _excerpt(chunk[0], terms)

        hit = Hit(
            key=f"document:{document_id}",
            kind="document",
            payload={
                "kind": "document",
                "document_id": document_id,
                "title": metadata.get("title"),
                "url": metadata.get("canonical_url"),
                "snippet": snippet,
                "chunk_index": chunk_index,
            },
            semantic_score=float(mapping["similarity"] or 0.0),
        )
        hits.append(hit)
        if len(hits) >= limit:
            break

    # Fill titles from the registry, and a snippet only where the chunk could not
    # supply one — so a semantic hit is as readable as a lexical one without
    # discarding the passage that matched.
    for hit in hits:
        document = db.get(KBRegistryDocument, hit.payload["document_id"])
        if document is not None:
            hit.payload["title"] = hit.payload["title"] or document.title
            hit.payload["url"] = hit.payload["url"] or document.canonical_url
            if not hit.payload["snippet"] and document.content_text:
                hit.payload["snippet"] = _excerpt(document.content_text, terms)

    for position, hit in enumerate(hits, start=1):
        hit.semantic_rank = position
    return hits, None


def _default_embed(query: str) -> List[float]:
    from app.services.embeddings import embed_text

    return embed_text(query)



# ----------------------------------------------------------------------
# Post-processing: recency, field boost, low-score cut
# ----------------------------------------------------------------------
def recency_factor(published, *, now=None, scale_days: int = RECENCY_SCALE_DAYS) -> float:
    """Gaussian recency in [0, 1]; 1.0 for this year or the last.

    Measured from the end of the publication year, so a 2025 report written in
    January is not penalised for being "11 months old". A document with no date
    gets 1.0 — absence of a date is not evidence of being out of date, and
    penalising it would systematically bury undated grey literature.
    """
    from datetime import datetime, timezone
    import math

    if published is None:
        return 1.0
    now = now or datetime.now(timezone.utc)
    try:
        if isinstance(published, str):
            published = datetime.fromisoformat(published.replace("Z", "+00:00"))
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        end_of_year = datetime(published.year, 12, 31, tzinfo=timezone.utc)
        age_days = max(0.0, (now - end_of_year).total_seconds() / 86400.0)
        return math.exp(-((age_days / max(1.0, scale_days)) ** 2))
    except Exception:
        return 1.0


def apply_recency(hits: List[Hit], weight: float, *, now=None) -> None:
    """Blend each hit's score with its recency factor, then re-sort in place."""
    if weight <= 0:
        return
    weight = min(1.0, max(0.0, weight))
    for hit in hits:
        factor = recency_factor(hit.payload.get("published_at"), now=now)
        hit.score = round((1.0 - weight) * hit.score + weight * factor, 6)
    hits.sort(key=lambda h: h.score, reverse=True)


def detect_field_values(db: Session, instance_id: str, query: str, *, limit: int = 200) -> List[str]:
    """Entity names mentioned in the query, longest first.

    Longest-first is what makes "South Sudan" win over "Sudan": both match, but
    boosting for the more specific place is what the user meant.
    """
    text = (query or "").lower()
    if not text:
        return []
    names = [
        row[0]
        for row in db.query(KBEntity.name)
        .filter(KBEntity.instance_id == instance_id)
        .limit(limit)
        .all()
        if row[0]
    ]
    found = [name for name in names if name.lower() in text]
    return sorted(set(found), key=len, reverse=True)


def apply_field_boost(hits: List[Hit], values: List[str], weight: float) -> List[Hit]:
    """Boost hits naming a detected value; weight >= 1.0 becomes a hard filter."""
    if not values or weight <= 0:
        return hits
    lowered = [value.lower() for value in values]

    def matches(hit: Hit) -> bool:
        haystack = " ".join(
            str(hit.payload.get(key) or "")
            for key in ("title", "snippet", "url")
        ).lower()
        return any(value in haystack for value in lowered)

    if weight >= 1.0:
        filtered = [hit for hit in hits if hit.payload.get("kind") == "card" or matches(hit)]
        # Never return nothing because of a filter: an entity filter that
        # empties the result set is worse than a ranked one.
        return filtered or hits

    for hit in hits:
        if matches(hit):
            hit.score = round(hit.score * (1.0 + weight), 6)
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits


def apply_min_score_cut(hits: List[Hit], percentile: float) -> List[Hit]:
    """Drop the lowest ``percentile`` fraction of hits (0 disables)."""
    if percentile <= 0 or len(hits) < 4:
        return hits
    percentile = min(0.9, percentile)
    scores = sorted(hit.score for hit in hits)
    index = int(len(scores) * percentile)
    threshold = scores[min(index, len(scores) - 1)]
    kept = [hit for hit in hits if hit.score >= threshold]
    return kept or hits


# ----------------------------------------------------------------------
# Fusion
# ----------------------------------------------------------------------
def fuse(
    lexical: List[Hit],
    semantic: List[Hit],
    *,
    lexical_weight: float,
    semantic_weight: float,
    rrf_k: int = 60,
) -> List[Hit]:
    """Weighted reciprocal rank fusion over two ranked lists."""
    merged: Dict[str, Hit] = {}
    for hit in lexical + semantic:
        existing = merged.get(hit.key)
        if existing is None:
            merged[hit.key] = hit
            continue
        # A result found by both arms must carry BOTH ranks; keeping only the
        # first object seen would silently make the second arm's evidence
        # disappear, which is exactly the case fusion exists to reward.
        if hit.lexical_rank is not None:
            existing.lexical_rank = hit.lexical_rank
            existing.lexical_score = max(existing.lexical_score, hit.lexical_score)
        if hit.semantic_rank is not None:
            existing.semantic_rank = hit.semantic_rank
            existing.semantic_score = max(existing.semantic_score, hit.semantic_score)
        for key, value in hit.payload.items():
            existing.payload.setdefault(key, value)

    for hit in merged.values():
        score = 0.0
        if hit.lexical_rank is not None:
            score += lexical_weight * (1.0 / (rrf_k + hit.lexical_rank))
            hit.sources.append("lexical")
        if hit.semantic_rank is not None:
            score += semantic_weight * (1.0 / (rrf_k + hit.semantic_rank))
            hit.sources.append("semantic")
        hit.score = round(score, 6)

    return sorted(merged.values(), key=lambda h: h.score, reverse=True)


def hybrid_search(
    db: Session,
    instance_id: str,
    query: str,
    *,
    limit: int = 10,
    mode: Optional[str] = None,
    settings: Optional[Dict[str, Any]] = None,
    embed: Optional[Callable[[str], List[float]]] = None,
    section_types: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run the configured search mode and return fused, attributed results."""
    config = dict(settings or {})
    mode = (mode or config.get("mode") or "hybrid").lower()
    if mode not in {"hybrid", "lexical", "semantic"}:
        raise ValueError(f"unknown search mode {mode!r}")

    lexical_weight = float(config.get("lexical_weight", 0.4))
    semantic_weight = float(config.get("semantic_weight", 0.6))
    rrf_k = int(config.get("rrf_k", 60))

    lexical: List[Hit] = []
    semantic: List[Hit] = []
    degraded: Optional[str] = None

    if mode in {"hybrid", "lexical"}:
        lexical = _lexical(db, instance_id, query, limit)
    if mode in {"hybrid", "semantic"}:
        semantic, degraded = _semantic(
            db, instance_id, query, limit, embed, terms=_terms(query)
        )

    if mode == "lexical":
        ranked = sorted(lexical, key=lambda h: h.lexical_rank or 10**6)
        for hit in ranked:
            hit.score = round(hit.lexical_score, 6)
            hit.sources.append("lexical")
    elif mode == "semantic":
        ranked = semantic
        for hit in ranked:
            hit.score = round(hit.semantic_score, 6)
            hit.sources.append("semantic")
    else:
        ranked = fuse(
            lexical, semantic,
            lexical_weight=lexical_weight, semantic_weight=semantic_weight, rrf_k=rrf_k,
        )

    # Reranking runs on the fused list, before recency and field boost — a
    # cross-encoder should judge relevance, and the deterministic adjustments
    # then apply on top of a relevance order rather than fighting it.
    rerank_reason: Optional[str] = None
    rerank_mode = str(config.get("rerank") or "auto").lower()
    if ranked and rerank_mode != "off":
        from app.services.kb import rerank as rerank_lib

        # "auto" means "use it if there is one". Not calling it when nothing is
        # configured keeps a deployment without a reranker silent rather than
        # reporting a degradation on every search.
        if rerank_mode == "local" or rerank_lib.available():
            ranked, rerank_reason = rerank_lib.rerank(
                query, ranked, limit=max(limit * 4, 30)
            )

    # Post-processing, in the order that makes each step meaningful: recency and
    # field boost change the ranking, the cut then trims the tail.
    recency_weight = float(config.get("recency_weight", 0) or 0)
    field_weight = float(config.get("field_boost", 0) or 0)
    cut = float(config.get("min_score_percentile", 0) or 0)
    applied = {"recency_weight": recency_weight, "field_boost": field_weight,
               "min_score_percentile": cut, "field_values": []}
    if ranked:
        apply_recency(ranked, recency_weight)
        values = detect_field_values(db, instance_id, query)
        if values and field_weight:
            ranked = apply_field_boost(ranked, values, field_weight)
            applied["field_values"] = values[:5]
        ranked = apply_min_score_cut(ranked, cut)

    allowed_docs = _documents_with_sections(db, instance_id, section_types or [])
    if allowed_docs:
        ranked = [
            hit for hit in ranked
            if hit.payload.get("kind") == "card"
            or hit.payload.get("document_id") in allowed_docs
        ]

    results = []
    for hit in ranked[:limit]:
        payload = dict(hit.payload)
        payload.update(
            {
                "score": hit.score,
                "sources": hit.sources,
                "similarity": hit.semantic_score or hit.lexical_score,
            }
        )
        results.append(payload)

    return {
        "query": query,
        "mode": mode,
        "degraded": degraded or rerank_reason,
        "weights": {
            "lexical": lexical_weight,
            "semantic": semantic_weight,
            "rrf_k": rrf_k,
        },
        "counts": {"lexical": len(lexical), "semantic": len(semantic)},
        "postprocess": applied,
        "section_filter": {
            "requested": section_types or [],
            "documents_matched": len(allowed_docs),
        },
        "results": results,
    }
