"""
Unit tests for the MCP server's registry reader.

It reads the same file the application validates. These tests pin that it reports
the file faithfully — including reporting a broken file as broken rather than as
an empty registry, which are different answers.
"""

import textwrap

from wiki import registry


def write(tmp_path, body):
    p = tmp_path / "sources.yaml"
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return p


def test_repository_registry_loads(monkeypatch):
    monkeypatch.delenv("METAMORPH_SOURCE_REGISTRY", raising=False)
    data = registry.load()
    assert data["sources"], "the shipped registry should not be empty"
    assert "_error" not in data


def test_summary_counts(tmp_path, monkeypatch):
    p = write(
        tmp_path,
        """
        version: "9.9.9"
        owner: someone
        sources:
          - {id: a-one, kind: website, enabled: true, url: https://a.test}
          - {id: b-two, kind: document, enabled: false, locator: x}
        """,
    )
    monkeypatch.setenv("METAMORPH_SOURCE_REGISTRY", str(p))
    s = registry.summary(registry.load())
    assert s["version"] == "9.9.9"
    assert s["owner"] == "someone"
    assert s["total"] == 2
    assert s["enabled"] == 1
    assert s["by_kind"] == {"website": 1, "document": 1}


def test_missing_file_is_reported_not_silently_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("METAMORPH_SOURCE_REGISTRY", str(tmp_path / "absent.yaml"))
    data = registry.load()
    assert data["sources"] == []
    assert "not found" in data["_error"]
    assert "not found" in registry.summary(data)["_error"]


def test_invalid_yaml_is_reported(tmp_path, monkeypatch):
    p = tmp_path / "bad.yaml"
    p.write_text("sources: [unclosed", encoding="utf-8")
    monkeypatch.setenv("METAMORPH_SOURCE_REGISTRY", str(p))
    assert "invalid YAML" in registry.load()["_error"]


def test_the_image_layout_does_not_crash_on_a_shallow_module_path():
    """``/app/wiki/registry.py`` has only two parents.

    Indexing ``parents[3]`` unconditionally raised ``IndexError`` at import, so
    the container failed to start — a crash, not a missing registry. This pins
    the guard without needing to build an image.
    """
    candidates = registry._candidates_for("/app/wiki/registry.py")
    assert candidates, "a shallow path must still yield candidates"
    assert any(str(c).endswith("registry/sources.yaml") for c in candidates)


def test_the_checkout_layout_finds_the_repository_registry():
    """``<repo>/mcp/wiki/registry.py`` — the layout CI runs."""
    candidates = registry._candidates_for(
        "/home/runner/work/metamorph/metamorph/mcp/wiki/registry.py"
    )
    assert "/home/runner/work/metamorph/metamorph/registry/sources.yaml" in [
        str(c) for c in candidates
    ]
