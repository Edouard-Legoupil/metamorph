"""
Unit tests for ingestion: extraction routing, output paths and storage.

Covers three defects found while wiring the pipeline:
  * ``out_md_path = stored_path + ".md"`` produced ``report.md.md`` for a markdown
    upload;
  * ``store_original_file`` used ``os.rename`` from /tmp into a bind-mounted
    ``originals/``, which is a different filesystem, so every HTTP upload failed
    with "Invalid cross-device link";
  * ``run_docling`` wrote a placeholder line and reported the parser as
    "docling", so documents were embedded from simulated text.
"""

from pathlib import Path


from app.services.ingestion import ingestion_pipeline as pipeline


class TestMarkdownOutputPath:
    def test_markdown_is_not_doubled(self):
        assert pipeline.markdown_output_path("/o/report.md") == "/o/report.md"

    def test_markdown_extension_alias_is_not_doubled(self):
        assert pipeline.markdown_output_path("/o/report.markdown") == "/o/report.markdown"

    def test_pdf_gets_a_derived_markdown_path(self):
        assert pipeline.markdown_output_path("/o/report.pdf") == "/o/report.pdf.md"

    def test_docx_gets_a_derived_markdown_path(self):
        assert pipeline.markdown_output_path("/o/report.docx") == "/o/report.docx.md"


class TestExtraction:
    def test_markdown_passes_through_unchanged(self, tmp_path):
        src = tmp_path / "note.md"
        body = "# Title\n\nSome **text**.\n"
        src.write_text(body, encoding="utf-8")
        out = pipeline.markdown_output_path(str(src))
        result = pipeline.run_docling(str(src), out)
        assert result["parser_used"] == "markdown-passthrough"
        assert Path(out).read_text(encoding="utf-8") == body

    def test_html_is_reduced_to_text(self, tmp_path):
        src = tmp_path / "page.html"
        src.write_text(
            "<html><body><script>var x=1;</script><h1>Hello</h1><p>World</p></body></html>",
            encoding="utf-8",
        )
        out = str(tmp_path / "page.html.md")
        result = pipeline.run_docling(str(src), out)
        assert result["parser_used"] == "html-text"
        written = Path(out).read_text(encoding="utf-8")
        assert "Hello" in written and "World" in written
        assert "var x" not in written, "script content must not survive extraction"

    def test_failed_extraction_is_labelled_stub_not_success(self, tmp_path, monkeypatch):
        """A fallback must be visible in the record, not disguised as docling."""

        class Boom(Exception):
            pass

        def explode(_path):
            raise Boom("no converter")

        # Force the docling import to fail for a non-text format.
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name.startswith("docling"):
                raise ImportError("docling unavailable in this test")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)

        src = tmp_path / "scan.pdf"
        src.write_bytes(b"%PDF-1.4 fake")
        out = str(tmp_path / "scan.pdf.md")
        result = pipeline.run_docling(str(src), out)
        assert result["parser_used"] == "stub"
        assert "note" in result

    def test_mineru_route_delegates_to_a_real_parser(self, tmp_path):
        """MinerU is absent; the complex-layout route must not fake it."""
        src = tmp_path / "complex.md"
        src.write_text("# T\n\nbody\n", encoding="utf-8")
        out = str(src)
        result = pipeline.run_mineru(str(src), out)
        assert result["parser_used"].startswith("markdown-passthrough")


class TestStoreOriginalFile:
    def test_moves_a_file_in(self, tmp_path):
        src = tmp_path / "upload.md"
        src.write_text("hello", encoding="utf-8")
        dest_dir = tmp_path / "originals"
        dest = pipeline.store_original_file(str(src), str(dest_dir))
        assert Path(dest).read_text(encoding="utf-8") == "hello"
        assert not src.exists(), "the upload should have been moved, not copied"

    def test_survives_a_cross_device_source(self, tmp_path, monkeypatch):
        """os.rename raises EXDEV across filesystems; shutil.move falls back."""
        import os
        import shutil

        real_move = shutil.move
        calls = {"n": 0}

        def flaky_rename(a, b):
            calls["n"] += 1
            raise OSError(18, "Invalid cross-device link")

        src = tmp_path / "upload.md"
        src.write_text("data", encoding="utf-8")

        monkeypatch.setattr(os, "rename", flaky_rename)
        dest = pipeline.store_original_file(str(src), str(tmp_path / "originals"))
        assert Path(dest).read_text(encoding="utf-8") == "data"
        assert real_move is shutil.move  # shutil.move is what we rely on

    def test_unique_name_per_upload(self, tmp_path):
        a = tmp_path / "a.md"
        b = tmp_path / "a.md"
        a.write_text("1", encoding="utf-8")
        d1 = pipeline.store_original_file(str(a), str(tmp_path / "o"))
        b.write_text("2", encoding="utf-8")
        d2 = pipeline.store_original_file(str(b), str(tmp_path / "o"))
        assert d1 != d2


class TestEmbeddingStatus:
    def test_status_is_recorded_on_the_record(self, tmp_path, monkeypatch):
        """An ingestion must always say whether it embedded, and why not."""
        monkeypatch.setattr(
            "app.services.embeddings.embed_text", lambda *_a, **_k: []
        )
        status = pipeline._embed_ingested_document(
            record={"doc_id": "d1", "file_path": "f", "markdown_path": "m", "parser_used": "markdown-passthrough"},
            metadata={"title": "t", "filetype": ".md"},
            stored_path=str(tmp_path / "x.md"),
            markdown_content="# body",
        )
        assert status.startswith("skipped:")

    def test_empty_text_is_skipped_not_failed(self, tmp_path):
        status = pipeline._embed_ingested_document(
            record={"doc_id": "d1"},
            metadata={"title": "t"},
            stored_path=str(tmp_path / "x.md"),
            markdown_content="   ",
        )
        assert status.startswith("skipped:")

    def test_dimension_mismatch_names_both_numbers(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "app.services.embeddings.embed_text", lambda *_a, **_k: [0.1] * 3
        )
        from app.services.vector_store import vector_store_service

        status = pipeline._embed_ingested_document(
            record={"doc_id": "d1"},
            metadata={"title": "t", "filetype": ".md"},
            stored_path=str(tmp_path / "x.md"),
            markdown_content="# body",
        )
        assert "3" in status and str(vector_store_service.dimensions) in status
