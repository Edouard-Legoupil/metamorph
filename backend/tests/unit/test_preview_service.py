"""
Unit tests for the preview service.

Replaces a set that called ``get_file_preview`` — a method that does not exist —
and depended on Windows COM bindings (``pythoncom``) for Office formats. These
cover what the service actually does: cache-key derivation, the cache round trip,
and truncation.
"""

from unittest.mock import patch

import pytest

from app.services.preview_service import PreviewService


@pytest.fixture
def service(tmp_path):
    from app.core.config import settings

    with patch.object(settings, "preview_cache_dir", str(tmp_path)):
        svc = PreviewService()
    svc.cache_dir = tmp_path
    return svc


class TestCacheKey:
    def test_a_supplied_hash_wins(self, service):
        assert service._get_cache_key("http://x", "abc123") == "abc123"

    def test_without_a_hash_the_url_is_hashed(self, service):
        key = service._get_cache_key("http://x")
        assert len(key) == 32

    def test_key_is_stable_for_the_same_url(self, service):
        assert service._get_cache_key("http://x") == service._get_cache_key("http://x")

    def test_different_urls_differ(self, service):
        assert service._get_cache_key("http://x") != service._get_cache_key("http://y")


class TestCacheRoundTrip:
    def test_missing_entry_returns_none(self, service):
        assert service._get_cached_preview("nope") is None

    def test_written_entry_is_read_back(self, service):
        service._cache_preview("k1", "preview text")
        assert service._get_cached_preview("k1") == "preview text"

    def test_overwrite_replaces_the_value(self, service):
        service._cache_preview("k1", "first")
        service._cache_preview("k1", "second")
        assert service._get_cached_preview("k1") == "second"


class TestTruncation:
    def test_short_text_is_unchanged(self, service):
        assert service._truncate_text("short", 100) == "short"

    def test_long_text_is_cut_to_the_limit(self, service):
        """The cap applies to the retained text; a marker is appended after it."""
        out = service._truncate_text("x" * 500, 100)
        assert out.startswith("x" * 100)
        assert out.endswith("(truncated)")
        assert len(out) < 500

    def test_truncation_marks_the_cut(self, service):
        out = service._truncate_text("word " * 200, 50)
        assert out != ("word " * 200)
