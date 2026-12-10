import os
import time
import uuid
from typing import Dict, Any, Literal
from pathlib import Path
from datetime import datetime
from .graph_db import upsert_document_txn
from .storage import store_document

SUPPORTED_EXTS = {".pdf", ".docx", ".md", ".markdown", ".html", ".htm"}


def extract_metadata(file_path: str) -> Dict[str, Any]:
    name = Path(file_path).name
    ext = Path(file_path).suffix.lower()
    return {
        "title": name,
        "author": None,
        "publication_date": None,
        "source_url": None,
        "filetype": ext,
        "created_at": datetime.utcnow().isoformat(),
    }


def store_original_file(file_path: str, dest_dir: str = "originals") -> str:
    """Move an upload into the persistent originals directory.

    shutil.move, not os.rename: in the deployed stack ``/app/originals`` is a bind
    mount (see metamorph/docker-compose.yml) while uploads arrive in ``/tmp``, which
    is a different filesystem. os.rename across devices raises "Invalid cross-device
    link", so every ingestion through the HTTP endpoint failed before this. shutil.move
    falls back to copy+unlink when a rename is not possible.
    """
    import shutil

    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, f"{uuid.uuid4()}_{os.path.basename(file_path)}")
    shutil.move(file_path, dest_path)
    return dest_path


def create_document_record(metadata: Dict[str, Any], path: str) -> Dict[str, Any]:
    doc_id = upsert_document_txn(metadata, path)
    return {
        "doc_id": doc_id,
        **metadata,
        "file_path": path,
        "version": 1,
        "status": "IMPORTED",
    }


def analyze_layout(file_path: str) -> Dict[str, Any]:
    analysis = {
        "table_density": 0.1,
        "column_count": 1,
        "complex_layout_score": 0.2,
        "embedded_charts": 0,
        "pages_sampled": 10,
    }
    return analysis


def route_parser(
    analysis: Dict[str, Any], threshold: float = 0.7
) -> Literal["docling", "mineru"]:
    if (
        analysis["table_density"] > 0.3
        or analysis["column_count"] > 1
        or analysis["complex_layout_score"] > threshold
    ):
        return "mineru"
    return "docling"


def _html_to_text(raw: str) -> str:
    """Reduce HTML to readable text for extraction and embedding."""
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "nav", "footer"]):
            tag.decompose()
        return soup.get_text("\n", strip=True)
    except Exception:
        return raw


def markdown_output_path(stored_path: str) -> str:
    """Where the extracted markdown for a stored original should live.

    Appending ``.md`` unconditionally produced ``report.md.md`` for a markdown
    upload. Text formats that are already markdown need no derived file at all, so
    the original path is returned and extraction reads it in place.
    """
    suffix = Path(stored_path).suffix.lower()
    if suffix in {".md", ".markdown"}:
        return stored_path
    return stored_path + ".md"


def run_docling(file_path: str, out_md_path: str) -> Dict[str, Any]:
    """Extract markdown from ``file_path``.

    This used to write a placeholder line and claim credit, so every ingested
    document was embedded and graph-extracted from "Simulated markdown extraction
    by Docling for <path>" -- a vector that matches nothing and triplets that do
    not exist. Extraction now actually reads the document:

      * ``.md``/``.markdown`` are already markdown and are copied verbatim;
      * ``.html``/``.htm`` are reduced to text;
      * ``.pdf``/``.docx`` go through Docling when it can convert, otherwise the
        file is recorded as ``stub`` rather than silently pretending to succeed.

    ``parser_used`` reports what really happened, because the ingestion record is
    the only place an operator can tell a real extraction from a fallback.
    """
    suffix = Path(file_path).suffix.lower()

    if suffix in {".md", ".markdown"}:
        # In place: out_md_path is the stored original, so there is nothing to
        # derive and nothing to rewrite.
        if Path(out_md_path) != Path(file_path):
            Path(out_md_path).write_text(
                Path(file_path).read_text(encoding="utf-8", errors="replace"),
                encoding="utf-8",
            )
        return {"markdown_path": out_md_path, "parser_used": "markdown-passthrough"}

    if suffix in {".html", ".htm"}:
        raw = Path(file_path).read_text(encoding="utf-8", errors="replace")
        Path(out_md_path).write_text(_html_to_text(raw), encoding="utf-8")
        return {"markdown_path": out_md_path, "parser_used": "html-text"}

    try:
        from docling.document_converter import DocumentConverter

        result = DocumentConverter().convert(file_path)
        markdown = result.document.export_to_markdown()
        if markdown and markdown.strip():
            Path(out_md_path).write_text(markdown, encoding="utf-8")
            return {"markdown_path": out_md_path, "parser_used": "docling"}
    except Exception as exc:
        # Model downloads, unsupported layouts and corrupt files all land here.
        # Falling through to the stub keeps the pipeline running; the recorded
        # parser name and note are what stop that from being invisible.
        note = f"docling extraction failed: {type(exc).__name__}: {exc}"
    else:
        note = "docling produced no text"

    Path(out_md_path).write_text(
        f"# {Path(file_path).stem}\n\n{note}\n", encoding="utf-8"
    )
    return {"markdown_path": out_md_path, "parser_used": "stub", "note": note}


def run_mineru(file_path: str, out_md_path: str) -> Dict[str, Any]:
    """Extraction for complex layouts.

    MinerU is not available in this image, so a complex-layout document would
    otherwise get the old placeholder text. It is routed through Docling instead --
    the parser that *is* installed -- and the recorded name says so, so the choice
    is visible in the ingestion record rather than guessed at.
    """
    result = run_docling(file_path, out_md_path)
    if result["parser_used"] == "stub":
        return result
    result["parser_used"] = f"{result['parser_used']}-for-complex"
    return result


def _embed_ingested_document(
    record: Dict[str, Any],
    metadata: Dict[str, Any],
    stored_path: str,
    markdown_content: str,
) -> str:
    """Store this document's vector. Returns a short status string.

    The embedded text is the extracted markdown, not the filename: a vector built
    from a title only matches other titles. The first ~1200 characters are also
    kept as ``metadata.abstract`` because the content pipeline's analyst node
    prefers prose from that key over a bare title.

    Returns a status for the ingestion record -- "stored", "skipped: ..." or
    "failed: ..." -- so an operator can tell an un-embedded document from an
    embedded one without reading logs.
    """
    try:
        from app.services.embeddings import MAX_EMBED_CHARS, embed_text
        from app.services.vector_store import vector_store_service

        text = (markdown_content or "").strip()
        if not text:
            return "skipped: no extracted text"

        vector = embed_text(text[:MAX_EMBED_CHARS])
        if not vector:
            return "skipped: embedding server unavailable"

        expected = vector_store_service.dimensions
        if len(vector) != expected:
            # Almost always a model/table mismatch (e.g. bge-m3 1024 vectors into
            # a table built at 384). Reported precisely: the generic store error
            # would say "dimension mismatch" without naming both numbers.
            return (
                f"failed: embedding is {len(vector)}-dimensional but the store "
                f"expects {expected} (check VECTOR_DIMENSIONS against EMBEDDING_MODEL)"
            )

        vector_store_service.store_document_embedding(
            document_id=str(record["doc_id"]),
            embedding=vector,
            document_type=str(metadata.get("filetype") or "Document").lstrip(".") or "Document",
            document_source=Path(stored_path).name,
            metadata={
                "title": metadata.get("title"),
                "abstract": text[:1200],
                "doc_id": record["doc_id"],
                "file_path": record.get("file_path"),
                "markdown_path": record.get("markdown_path"),
                "parser": record.get("parser_used"),
            },
        )
        return "stored"
    except Exception as exc:  # a vector failure must not fail the ingestion
        return f"failed: {exc}"


def process_document(file_path: str) -> Dict[str, Any]:
    assert Path(file_path).suffix.lower() in SUPPORTED_EXTS
    metadata = extract_metadata(file_path)
    stored_path = store_original_file(file_path)
    s3_url = store_document(stored_path)
    record = create_document_record(metadata, s3_url)
    start = time.time()
    analysis = analyze_layout(stored_path)
    parser = route_parser(analysis)
    out_md_path = markdown_output_path(stored_path)
    if parser == "docling":
        extraction = run_docling(stored_path, out_md_path)
    else:
        extraction = run_mineru(stored_path, out_md_path)
    elapsed = time.time() - start
    record.update(
        {
            "markdown_path": extraction["markdown_path"],
            "status": "EXTRACTED",
            "parser_used": extraction["parser_used"],
            "processing_time": elapsed,
        }
    )
    print(f"Queued {record['doc_id']} for triplet extraction.")

    # --- Claim extraction pipeline integration ---
    from app.services.extraction.triplet_extractor import extract_triplets_from_markdown

    with open(extraction["markdown_path"], "r") as mdfile:
        markdown_content = mdfile.read()

    # --- Vector embedding ---
    # Without this step the document exists on disk and in the graph but not in
    # the vector store, so semantic search (and therefore the content pipeline's
    # RAG context) never sees ingested material. Embedding is best-effort: the
    # document is already persisted and losing it over an unreachable embedding
    # server would be the worse failure, so the outcome is recorded on the record
    # rather than raised.
    record["embedding_status"] = _embed_ingested_document(
        record=record,
        metadata=metadata,
        stored_path=stored_path,
        markdown_content=markdown_content,
    )

    extraction_results = extract_triplets_from_markdown(
        markdown_content, doc_type=metadata["filetype"], doc_id=record["doc_id"]
    )
    triplets = extraction_results["triplets"]
    print(f"Extracted {len(triplets)} claims/triplets.")

    # --- Delta engine conflict/reconciliation routing ---
    from app.services.reconciliation.delta_engine import delta_engine

    accepted_claims = []
    for triplet in triplets:
        # TODO: Existing triplets should come from graph/DB, stub as empty for now
        delta_result = delta_engine(triplet, existing_triplets=[])
        print(
            f"Delta engine outcome: {delta_result['outcome']} -> {delta_result['action']}"
        )
        if (
            delta_result["outcome"] == "EXPANSION"
            or delta_result["outcome"] == "CONFIRMATION"
        ):
            accepted_claims.append(triplet)
        # Contradiction logic: could queue for curator review, shadow update, etc
        # Placeholder: skip for now

    record["accepted_claims"] = accepted_claims
    record["all_triplets"] = triplets
    return record
