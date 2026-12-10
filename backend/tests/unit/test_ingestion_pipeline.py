from app.services.ingestion.ingestion_pipeline import (
    route_parser,
    process_document,
)
from tempfile import NamedTemporaryFile


def test_layout_routing():
    layout = {"table_density": 0.1, "column_count": 1, "complex_layout_score": 0.2}
    assert route_parser(layout) == "docling"
    layout = {"table_density": 0.4, "column_count": 2, "complex_layout_score": 0.9}
    assert route_parser(layout) == "mineru"


def test_document_ingest_markdown_output():
    """parser_used reports what actually ran.

    It used to be asserted as one of ("docling", "mineru") because those were the
    only two names the code would emit -- while both wrote a placeholder line.
    Extraction now reports the real path, and a fallback is labelled "stub" rather
    than claiming a parser that did not run.
    """
    with NamedTemporaryFile(suffix=".md", delete=False) as tf:
        tf.write(b"# Title\n\nSome body text.\n")
        path = tf.name
    out = process_document(path)
    assert "markdown_path" in out
    assert out["status"] == "EXTRACTED"
    assert out["parser_used"] in (
        "docling",
        "mineru",
        "markdown-passthrough",
        "html-text",
        "stub",
    )
    assert "embedding_status" in out, "ingestion must report whether it embedded"
