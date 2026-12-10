"""Relevance bands: the boundary table is a contract, so pin every edge.

Two things must never happen: a score landing in two bands (an overlap a reviewer
would read as a bug), and the mapper, the API and the diff disagreeing about a
boundary. Both are prevented by there being one definition, and these tests hold
it to the table printed in the rubric.
"""

from app.services.kb import bands


def test_band_for_covers_every_boundary_value():
    assert bands.band_for(0.0) == bands.NOT_RELEVANT
    assert bands.band_for(0.33) == bands.NOT_RELEVANT
    assert bands.band_for(0.34) == bands.PERIPHERAL
    assert bands.band_for(0.65) == bands.PERIPHERAL
    assert bands.band_for(0.66) == bands.RELEVANT
    assert bands.band_for(0.83) == bands.RELEVANT
    assert bands.band_for(0.84) == bands.FUNDAMENTAL
    assert bands.band_for(1.0) == bands.FUNDAMENTAL


def test_scores_outside_the_range_still_get_a_band():
    """A model that returns 1.4 or -0.2 is a bug elsewhere, but the band lookup
    must not raise: it is called on every reply."""
    assert bands.band_for(-0.2) == bands.NOT_RELEVANT
    assert bands.band_for(1.4) == bands.FUNDAMENTAL


def test_describe_prints_the_two_decimal_table_from_the_rubric():
    rows = bands.describe()
    assert [(r["name"], r["lower"], r["upper"]) for r in rows] == [
        (bands.NOT_RELEVANT, 0.0, 0.33),
        (bands.PERIPHERAL, 0.34, 0.65),
        (bands.RELEVANT, 0.66, 0.83),
        (bands.FUNDAMENTAL, 0.84, 1.0),
    ]


def test_every_band_has_a_label_and_a_description():
    for row in bands.describe():
        assert row["label"]
        assert row["description"]


def test_rank_and_at_least_follow_the_ordering():
    assert bands.rank(bands.NOT_RELEVANT) == 0
    assert bands.rank(bands.FUNDAMENTAL) == 3
    assert bands.rank("NONSENSE") == -1

    assert bands.at_least(bands.RELEVANT, bands.PERIPHERAL)
    assert bands.at_least(bands.PERIPHERAL, bands.PERIPHERAL)
    assert not bands.at_least(bands.PERIPHERAL, bands.RELEVANT)
    assert bands.is_above(bands.FUNDAMENTAL, bands.RELEVANT)


def test_inflation_flags_more_than_four_relevant_components():
    """iomeval's calibration rule, expressed in code: a typical report has 2-4
    components at or above 0.66."""
    four = [0.9, 0.8, 0.7, 0.66, 0.2, 0.1]
    assert bands.inflation_suspected(four)["suspected"] is False

    five = [0.9, 0.8, 0.7, 0.66, 0.66]
    report = bands.inflation_suspected(five)
    assert report["suspected"] is True
    assert report["count_at_or_above"] == 5
    assert report["threshold"] == 0.66


def test_inflation_honours_an_overridden_threshold():
    report = bands.inflation_suspected([0.5, 0.5, 0.5], threshold=0.4, max_at_or_above=2)
    assert report["suspected"] is True
    assert report["threshold"] == 0.4


def test_distribution_counts_each_band_and_includes_empty_ones():
    counts = bands.distribution([0.1, 0.5, 0.7, 0.95])
    assert counts == {
        bands.NOT_RELEVANT: 1,
        bands.PERIPHERAL: 1,
        bands.RELEVANT: 1,
        bands.FUNDAMENTAL: 1,
    }
    assert bands.distribution([]) == {
        bands.NOT_RELEVANT: 0,
        bands.PERIPHERAL: 0,
        bands.RELEVANT: 0,
        bands.FUNDAMENTAL: 0,
    }
