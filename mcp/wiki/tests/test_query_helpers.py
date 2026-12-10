"""
Unit tests for the pure helpers in the MCP query layer.

Two of these exist because of observed bugs:
  * the status filter never matched, because SQLAlchemy stores the enum *name*
    ("DRAFT") while callers pass the value ("draft");
  * a multi-word query found nothing, because a single ILIKE only matches
    contiguous text.
"""

from wiki.queries import _norm_card_type, _norm_enum, _patterns, _shape_card, _terms


class TestCardTypeNormalisation:
    def test_enum_name_is_rendered_as_the_public_form(self):
        """The column holds KC1; the API and the UI say KC-1."""
        assert _norm_card_type("KC1") == "KC-1"

    def test_already_dashed_is_unchanged(self):
        assert _norm_card_type("KC-1") == "KC-1"

    def test_all_six_types_map(self):
        for n in range(1, 7):
            assert _norm_card_type(f"KC{n}") == f"KC-{n}"

    def test_non_strings_pass_through(self):
        assert _norm_card_type(None) is None

    def test_unknown_prefix_is_untouched(self):
        assert _norm_card_type("XYZ") == "XYZ"


class TestEnumLowercasing:
    def test_enum_name_is_lowercased(self):
        assert _norm_enum("DRAFT") == "draft"

    def test_already_lowercase_is_unchanged(self):
        assert _norm_enum("draft") == "draft"

    def test_non_strings_pass_through(self):
        assert _norm_enum(None) is None


class TestShapeCard:
    def test_normalises_type_status_and_verification(self):
        row = _shape_card(
            {"card_type": "KC2", "status": "UNDER_REVIEW", "verification_state": "PENDING"}
        )
        assert row["card_type"] == "KC-2"
        assert row["status"] == "under_review"
        assert row["verification_state"] == "pending"

    def test_absent_keys_are_not_invented(self):
        assert _shape_card({"title": "x"}) == {"title": "x"}


class TestTermSplitting:
    def test_splits_on_punctuation_and_case(self):
        assert _terms("Water, Sanitation; FUNDING") == ["water", "sanitation", "funding"]

    def test_short_words_are_dropped(self):
        assert "a" not in _terms("a water test")
        assert "of" not in _terms("state of the art")

    def test_accented_words_survive(self):
        assert "évaluation" in _terms("une évaluation rapide")

    def test_empty_query_yields_nothing(self):
        assert _terms("") == []
        assert _terms("   ") == []

    def test_term_count_is_bounded(self):
        assert len(_terms(" ".join(f"word{i}" for i in range(50)))) <= 12


class TestPatternBuilding:
    def test_each_term_becomes_a_pattern(self):
        patterns = _patterns("water sanitation")
        assert "%water%" in patterns and "%sanitation%" in patterns

    def test_the_whole_phrase_is_also_kept(self):
        """Term matching widens recall; the phrase still ranks an exact hit."""
        assert "%water sanitation%" in _patterns("water sanitation")

    def test_empty_query_still_produces_a_pattern(self):
        assert _patterns("") == ["%%"]

    def test_single_short_word_falls_back_to_the_raw_pattern(self):
        assert "%ab%" in _patterns("ab")
