"""The settings catalogue must document every setting the backend reads.

This is a mechanism, not a reminder: if a new environment variable is added to
the backend without an entry in ``app.core.settings_catalog``, this test fails
and names the key. The catalogue is seeded into the control database's
``app_settings`` table, so a passing suite means the DB documentation covers the
code.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from app.core.settings_catalog import BY_KEY, CATALOG, document


def _backend_env_keys() -> set[str]:
    """Every literal environment key read by backend code."""
    root = Path(__file__).resolve().parents[2] / "app"
    patterns = (
        re.compile(r"os\.getenv\(\s*[\"']([A-Z][A-Z0-9_]*)[\"']"),
        re.compile(r"os\.environ(?:\.get)?[\(\[]\s*[\"']([A-Z][A-Z0-9_]*)[\"']"),
        re.compile(r"Field\([^\)]*env=[\"']([A-Z][A-Z0-9_]*)[\"']"),
    )
    found: set[str] = set()
    for path in root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            found.update(pattern.findall(text))
    return found


def test_every_backend_environment_variable_is_documented():
    found = _backend_env_keys()
    assert found, "the scan found no env keys; the pattern is wrong"
    missing = sorted(found - set(BY_KEY))
    assert missing == [], (
        "these environment variables are read by the backend but missing from "
        f"app.core.settings_catalog: {', '.join(missing)}"
    )


def test_catalogue_entries_are_well_formed_and_unique():
    assert len(CATALOG) == len(BY_KEY), "duplicate setting key in catalog"
    for spec in CATALOG:
        assert spec.key.strip() == spec.key
        assert spec.category.strip()
        assert len(spec.description.strip()) >= 20, f"{spec.key} needs a real description"
        assert spec.type in {
            "string", "int", "float", "bool", "list", "path", "json", "bytes", "secret",
        }, f"{spec.key} has unknown type {spec.type!r}"
        assert spec.scope in {"deployment", "instance"}
        if spec.secret:
            assert spec.scope == "deployment", "only deployment settings hold secrets here"


def test_secrets_are_documented_without_a_stored_value():
    row = document(BY_KEY["SECRET_KEY"])
    assert row["value"] is None
    assert row["json_value"]["secret"] is True
    assert row["json_value"]["default"] is None


def test_documented_extraction_defaults_match_the_raised_values():
    assert BY_KEY["KB_EXTRACTION_LLM_MAX_CHUNKS"].default == "0"
    assert BY_KEY["KB_EXTRACTION_LLM_BUDGET_SECONDS"].default == "0"
    assert BY_KEY["KB_EXTRACTION_LLM_AUTO_BUDGET_CAP_SECONDS"].default == "7200"
    assert BY_KEY["KB_EXTRACTION_MODE"].default == "auto"
    # The row stored in app_settings carries the description next to the value.
    row = document(BY_KEY["KB_EXTRACTION_LLM_MAX_CHUNKS"])
    assert row["value"] == "0"
    assert row["category"] == "extraction"
    assert "auto" in row["description"].lower()
    assert row["json_value"]["type"] == "int"
    assert json.loads(json.dumps(row["json_value"]))["scope"] == "deployment"


def test_instance_settings_are_documented_as_editable_instance_scope():
    keys = {
        "instance.search.mode", "instance.search.lexical_weight",
        "instance.search.semantic_weight", "instance.search.rrf_k",
        "instance.search.recency_weight", "instance.search.field_boost",
        "instance.search.min_score_percentile", "instance.search.rerank",
        "instance.governance.verify_citations",
    }
    assert keys <= set(BY_KEY)
    for key in keys:
        spec = BY_KEY[key]
        assert spec.scope == "instance"
        assert spec.editable is True


def test_every_setting_is_editable_from_the_admin_screen():
    """The admin UI can set every documented setting — including secrets.

    Deployment settings are edited through app_settings.override_value; secrets
    are write-only. Instance-scoped settings are edited per knowledge base.
    """
    for spec in CATALOG:
        assert spec.editable is True, f"{spec.key} must be editable"
        meta = spec.metadata()
        assert meta["editable"] is True


def test_metadata_exposes_choices_and_restart_applicability():
    assert BY_KEY["KB_EXTRACTION_MODE"].metadata()["choices"] == ["auto", "rules", "llm"]
    assert BY_KEY["instance.search.mode"].metadata()["choices"] == ["hybrid", "lexical", "semantic"]
    assert BY_KEY["KB_EXTRACTION_LLM_MAX_CHUNKS"].metadata()["restart_required"] is False
    assert BY_KEY["DATABASE_URL"].metadata()["restart_required"] is True
    assert BY_KEY["KB_EXTRACTION_LLM_MAX_CHUNKS"].metadata()["min"] == 0
    assert BY_KEY["instance.search.lexical_weight"].metadata()["max"] == 1


def test_normalise_value_validates_and_canonicalises():
    import pytest

    from app.core.settings_catalog import SettingValueError, normalise_value

    assert normalise_value("KB_EXTRACTION_LLM_MAX_CHUNKS", " 12 ") == "12"
    assert normalise_value("KB_EXTRACTION_LLM_MAX_CHUNKS", "0") == "0"
    assert normalise_value("KB_EXTRACTION_LLM_BUDGET_SECONDS", "0") == "0"
    assert normalise_value("KB_EXTRACTION_LLM_MAX_CHUNKS", 12) == "12"
    assert normalise_value("KB_EXTRACTION_PROSE_RELATIONS", True) == "true"
    assert normalise_value("KB_EXTRACTION_PROSE_RELATIONS", "off") == "false"
    assert normalise_value("KB_EXTRACTION_MODE", "AUTO") == "auto"
    assert normalise_value("KB_EXTRACTION_LANGUAGES", ["en", "fr"]) == "en,fr"
    assert normalise_value("KB_UPLOAD_MAX_FILE_BYTES", "2GB") == str(2 * 1024 ** 3)
    assert normalise_value("instance.search.lexical_weight", "0.4") == "0.4"
    assert normalise_value("KB_EXTRACTION_LLM_MAX_CHUNKS", None) is None

    with pytest.raises(SettingValueError):
        normalise_value("KB_EXTRACTION_LLM_MAX_CHUNKS", "abc")
    with pytest.raises(SettingValueError):
        normalise_value("KB_EXTRACTION_LLM_MAX_CHUNKS", "-1")
    with pytest.raises(SettingValueError):
        normalise_value("KB_EXTRACTION_MODE", "bogus")
    with pytest.raises(SettingValueError):
        normalise_value("instance.search.lexical_weight", "1.5")
    with pytest.raises(SettingValueError):
        normalise_value("SECRET_KEY", "")
    with pytest.raises(SettingValueError):
        normalise_value("KB_EXTRACTION_MODE", "auto\nINJECTED=1")
    with pytest.raises(SettingValueError):
        normalise_value("NOT_A_SETTING", "x")
    assert normalise_value("SECRET_KEY", "a-new-secret") == "a-new-secret"


def test_legacy_settings_are_not_documented_any_more():
    """The retired single-tenant pipeline's settings must not come back."""
    retired = {
        "STORAGE_PROVIDER", "S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY",
        "MINIO_ENDPOINT", "MINIO_BUCKET", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY",
        "PREVIEW_CACHE_DIR", "MAX_PREVIEW_LENGTH", "MAX_PREVIEW_FILE_SIZE",
        "CRAWLER_USER_AGENT", "CRAWL_DELAY", "CRAWL_MAX_DEPTH", "CRAWL_MAX_PAGES",
        "AGENTIC_MONITOR_INTERVAL", "TRIPLET_DELTA_JOURNAL",
        "WIKIJS_URL", "WIKIJS_API_KEY", "METAMORPH_SOURCE_REGISTRY",
        "METAMORPH_NEO4J_URI", "METAMORPH_NEO4J_USER", "METAMORPH_NEO4J_PASSWORD",
        "VECTOR_INDEX_TYPE", "VECTOR_M", "VECTOR_EF_CONSTRUCTION", "VECTOR_EF_SEARCH",
        "MCP_API_KEYS", "ALLOWED_ORIGINS", "RATE_LIMIT_PER_MINUTE",
    }
    assert retired.isdisjoint(BY_KEY)
    assert all(spec.category != "legacy" for spec in CATALOG)
