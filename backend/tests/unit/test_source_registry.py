"""
Unit tests for the master input-source registry.

The registry is a reviewed file that says what this deployment is sanctioned to
read. These tests pin the validation rules, because a rule that is not tested is
a rule that quietly stops being enforced — and an invalid registry that loads
without complaint is worse than no registry at all.
"""

import textwrap

import pytest

from app.services import source_registry


def write(tmp_path, body: str):
    p = tmp_path / "sources.yaml"
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return p


MINIMAL = """
    version: "1.0.0"
    owner: team
    defaults:
      scrape_frequency: weekly
    sources:
      - id: example-org
        kind: website
        enabled: true
        url: https://example.org
        trust: secondary
"""


class TestLoading:
    def test_repository_registry_is_valid(self):
        """The registry shipped in the repo must pass its own validation."""
        data = source_registry.load_validated()
        assert data["sources"], "the repository registry should list sources"
        assert not source_registry.validate(data)

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(source_registry.RegistryError, match="not found"):
            source_registry.load(tmp_path / "nope.yaml")

    def test_invalid_yaml_raises(self, tmp_path):
        p = tmp_path / "bad.yaml"
        p.write_text("sources: [unclosed", encoding="utf-8")
        with pytest.raises(source_registry.RegistryError, match="not valid YAML"):
            source_registry.load(p)

    def test_non_mapping_top_level_raises(self, tmp_path):
        p = tmp_path / "list.yaml"
        p.write_text("- just\n- a list\n", encoding="utf-8")
        with pytest.raises(source_registry.RegistryError, match="mapping"):
            source_registry.load(p)


class TestValidation:
    def test_minimal_registry_is_valid(self, tmp_path):
        data = source_registry.load(write(tmp_path, MINIMAL))
        assert source_registry.validate(data) == []

    def test_duplicate_id_is_rejected(self, tmp_path):
        data = source_registry.load(
            write(
                tmp_path,
                """
                sources:
                  - {id: dup, kind: document, locator: originals}
                  - {id: dup, kind: document, locator: originals2}
                """,
            )
        )
        problems = source_registry.validate(data)
        assert any("duplicate id" in p for p in problems)

    def test_bad_id_format_is_rejected(self, tmp_path):
        data = source_registry.load(
            write(tmp_path, "sources:\n  - {id: 'Bad ID!', kind: document, locator: x}\n")
        )
        assert any("must match" in p for p in source_registry.validate(data))

    def test_unknown_kind_is_rejected(self, tmp_path):
        data = source_registry.load(
            write(tmp_path, "sources:\n  - {id: thing, kind: carrier-pigeon, locator: x}\n")
        )
        assert any("kind" in p for p in source_registry.validate(data))

    def test_website_without_url_is_rejected(self, tmp_path):
        data = source_registry.load(
            write(tmp_path, "sources:\n  - {id: siteless, kind: website}\n")
        )
        assert any("require 'url'" in p for p in source_registry.validate(data))

    def test_document_without_locator_is_rejected(self, tmp_path):
        data = source_registry.load(
            write(tmp_path, "sources:\n  - {id: docless, kind: document}\n")
        )
        assert any("require 'locator'" in p for p in source_registry.validate(data))

    def test_enabled_website_needs_a_frequency(self, tmp_path):
        """An enabled site that cannot be scheduled would silently never run."""
        data = source_registry.load(
            write(
                tmp_path,
                """
                sources:
                  - {id: nofreq, kind: website, enabled: true, url: https://x.test}
                """,
            )
        )
        problems = source_registry.validate(data)
        assert any("scrape_frequency" in p for p in problems)

    def test_frequency_from_defaults_satisfies_the_rule(self, tmp_path):
        data = source_registry.load(
            write(
                tmp_path,
                """
                defaults: {scrape_frequency: daily}
                sources:
                  - {id: withdefault, kind: website, enabled: true, url: https://x.test}
                """,
            )
        )
        assert source_registry.validate(data) == []

    def test_bad_trust_level_is_rejected(self, tmp_path):
        data = source_registry.load(
            write(
                tmp_path,
                "sources:\n  - {id: shady, kind: document, locator: x, trust: vibes}\n",
            )
        )
        assert any("trust" in p for p in source_registry.validate(data))

    def test_empty_sources_is_reported(self, tmp_path):
        data = source_registry.load(write(tmp_path, "sources: []\n"))
        assert any("empty" in p for p in source_registry.validate(data))

    def test_every_problem_is_reported_not_just_the_first(self, tmp_path):
        data = source_registry.load(
            write(
                tmp_path,
                """
                sources:
                  - {id: 'BAD', kind: nope}
                  - {id: 'ALSO BAD', kind: nope}
                """,
            )
        )
        assert len(source_registry.validate(data)) >= 4


class TestHelpers:
    def test_defaults_are_applied_under_entry_values(self, tmp_path):
        data = source_registry.load(write(tmp_path, MINIMAL))
        entry = next(source_registry.entries(data, kind="website"))
        merged = source_registry.with_defaults(data, entry)
        assert merged["scrape_frequency"] == "weekly"
        assert merged["url"] == "https://example.org"

    def test_entry_overrides_defaults(self, tmp_path):
        data = source_registry.load(
            write(
                tmp_path,
                """
                defaults: {max_pages: 10}
                sources:
                  - {id: override, kind: document, locator: x, max_pages: 99}
                """,
            )
        )
        entry = next(source_registry.entries(data))
        assert source_registry.with_defaults(data, entry)["max_pages"] == 99

    def test_enabled_only_filter(self, tmp_path):
        data = source_registry.load(
            write(
                tmp_path,
                """
                sources:
                  - {id: on-one, kind: document, locator: a, enabled: true}
                  - {id: off-one, kind: document, locator: b, enabled: false}
                """,
            )
        )
        ids = [e["id"] for e in source_registry.entries(data, enabled_only=True)]
        assert ids == ["on-one"]

    def test_summary_counts_by_kind_and_enabled(self, tmp_path):
        data = source_registry.load(write(tmp_path, MINIMAL))
        s = source_registry.summary(data)
        assert s["total"] == 1
        assert s["enabled"] == 1
        assert s["by_kind"] == {"website": 1}
