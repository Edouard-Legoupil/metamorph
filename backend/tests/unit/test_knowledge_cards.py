"""
Unit tests for knowledge-card creation.

The card service is where generated markdown becomes durable rows. The parsing
rules matter because the generator does not always emit the exact headings the
templates define, and a card whose headings differ must still persist rather than
be discarded.
"""

import pytest

from app.services import knowledge_cards as kc


class TestMarkdownSplitting:
    def test_h2_headings_become_sections(self):
        title, sections = kc.split_markdown_sections(
            "# Card\n\n## Overview\n\nA.\n\n## Detail\n\nB.\n"
        )
        assert title == "Card"
        assert [s[0] for s in sections] == ["Overview", "Detail"]
        assert sections[0][1] == "A."

    def test_preamble_before_first_heading_is_overview(self):
        title, sections = kc.split_markdown_sections(
            "# Card\n\nLead paragraph.\n\n## First\n\nBody.\n"
        )
        assert [s[0] for s in sections] == ["Overview", "First"]
        assert sections[0][1] == "Lead paragraph."

    def test_no_headings_yields_one_section(self):
        title, sections = kc.split_markdown_sections("Just a paragraph, no headings.")
        assert len(sections) == 1
        assert sections[0][0] == "Overview"
        assert "Just a paragraph" in sections[0][1]

    def test_title_prefix_is_stripped(self):
        title, _ = kc.split_markdown_sections("# KC-1: Donor Profile\n\n## A\n\nb\n")
        assert title == "Donor Profile"

    def test_empty_input_yields_nothing(self):
        assert kc.split_markdown_sections("") == ("", [])
        assert kc.split_markdown_sections("   ") == ("", [])

    def test_empty_sections_are_dropped(self):
        _, sections = kc.split_markdown_sections("# T\n\n## A\n\n## B\n\ncontent\n")
        assert [s[0] for s in sections] == ["B"]


class TestCardTypeNormalisation:
    @pytest.mark.parametrize(
        "given,expected",
        [
            ("KC-1", "KC-1"),
            ("kc-1", "KC-1"),
            ("KC1", "KC-1"),
            ("kc1", "KC-1"),
            ("KC-6", "KC-6"),
            ("nonsense", "KC-1"),
            ("", "KC-1"),
        ],
    )
    def test_accepts_both_spellings(self, given, expected):
        assert kc._normalise_card_type(given) == expected


class TestTemplateLimits:
    def test_known_section_inherits_word_limit(self):
        limits = kc._template_word_limits("KC-1")
        assert limits, "KC-1 should define sections"
        assert all(isinstance(v, int) for v in limits.values())

    def test_unknown_card_type_has_no_limits(self):
        assert kc._template_word_limits("KC-99") == {}

    def test_every_documented_template_resolves(self):
        for card_type in kc.TEMPLATES:
            assert kc._template_word_limits(card_type), f"{card_type} produced no sections"


class TestDomainDerivation:
    def test_every_card_type_has_a_domain(self):
        """domain is NOT NULL; a missing mapping would be a runtime failure."""
        for card_type in kc.TEMPLATES:
            assert card_type in kc.DOMAIN_BY_CARD_TYPE
            assert kc.DOMAIN_BY_CARD_TYPE[card_type]


class TestIdGeneration:
    def test_ids_fit_the_column(self):
        """id columns are String(50); a longer id truncates or errors."""
        for _ in range(50):
            assert len(kc._new_id("card")) <= 50
            assert len(kc._new_id("blk")) <= 50
