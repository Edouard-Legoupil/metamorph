"""Run diff: report the transition, which is what decides anything.

A score moving from 0.65 to 0.66 is one hundredth of a point and also a
PERIPHERAL → RELEVANT transition that changes what a curator reviews. The diff
must report the second, not the first, and must not spend a p-value on three
observations.
"""

from app.services.kb import run_diff


def row(document_id, component_id, score, band=None):
    out = {"document_id": document_id, "component_id": component_id, "score": score}
    if band:
        out["band"] = band
    return out


def test_a_change_across_a_band_is_a_transition():
    before = [row("d1", "c1", 0.65)]
    after = [row("d1", "c1", 0.66)]
    report = run_diff.compare(before, after)
    assert report["transitions"] == 1
    assert report["upgraded"] == 1
    change = report["changes"][0]
    assert change["band_from"] == "PERIPHERAL"
    assert change["band_to"] == "RELEVANT"
    assert change["transition"] is True


def test_a_change_within_a_band_is_reported_but_not_as_a_transition():
    report = run_diff.compare([row("d1", "c1", 0.70)], [row("d1", "c1", 0.74)])
    assert report["changed"] == 1
    assert report["transitions"] == 0
    assert report["changes"][0]["transition"] is False


def test_a_downgrade_is_directed_down():
    report = run_diff.compare([row("d1", "c1", 0.90)], [row("d1", "c1", 0.70)])
    assert report["downgraded"] == 1
    assert report["changes"][0]["direction"] == "down"


def test_a_component_scored_in_only_one_run_is_not_silently_dropped():
    before = [row("d1", "c1", 0.5)]
    after = [row("d1", "c1", 0.5), row("d1", "c2", 0.7)]
    report = run_diff.compare(before, after)
    assert report["appeared"] == 1
    assert report["disappeared"] == 0
    assert report["compared"] == 1


def test_transitions_are_listed_before_flat_changes():
    before = [row("d1", "c1", 0.70), row("d1", "c2", 0.60)]
    after = [row("d1", "c1", 0.71), row("d1", "c2", 0.90)]
    report = run_diff.compare(before, after)
    assert report["changes"][0]["component_id"] == "c2"
    assert report["changes"][0]["transition"] is True


def test_a_tiny_sample_refuses_a_p_value():
    """Honesty over false comfort: three observations cannot support a test."""
    result = run_diff.significance([0.1, 0.1, 0.1])
    assert result["test"] is None
    assert result["reason"] == "insufficient_sample"
    assert result["needed"] == run_diff.MIN_SIGNIFICANCE_SAMPLE


def test_a_large_consistent_delta_is_significant():
    result = run_diff.significance([0.05] * 12)
    assert result["test"] in {"one_sample_t", "approx_z"}
    assert result["significant_at_0_05"] is True
    assert result["mean_delta"] == 0.05


def test_a_noisy_mixed_delta_is_not_significant():
    result = run_diff.significance([0.2, -0.2] * 6)
    assert result["significant_at_0_05"] is False


def test_per_component_ranks_by_size_of_movement():
    changes = run_diff.compare(
        [row("d1", "c1", 0.2), row("d2", "c1", 0.2), row("d1", "c2", 0.2)],
        [row("d1", "c1", 0.9), row("d2", "c1", 0.9), row("d1", "c2", 0.3)],
    )["changes"]
    ranked = run_diff.per_component(changes)
    assert ranked[0]["component_id"] == "c1"
    assert ranked[0]["n"] == 2
    assert ranked[0]["mean_delta"] == 0.7


def test_band_boundaries_come_from_bands_module():
    """A diff may never invent a boundary the mapper would not have used."""
    report = run_diff.compare([row("d1", "c1", 0.83)], [row("d1", "c1", 0.84)])
    assert report["transitions"] == 1
    assert report["changes"][0]["band_to"] == "FUNDAMENTAL"
