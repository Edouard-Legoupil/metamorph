"""Relevance bands: turning a score into something a person can act on.

A raw float invites false precision and cannot be compared between documents. A
band is the interpretation of a score, and it is defined here once so the mapper,
the API, the diff and any screen cannot disagree about a boundary.

The four bands and their thresholds are iomeval's (0.84 / 0.66 / 0.34), adopted
because they encode a real judgement: a report can be *essential* evidence for one
objective, *relevant* to a few, *peripheral* to many, and *irrelevant* to most. The
boundaries being borrowed is not the point; the point is that they are:

* **derived by code, not accepted from a model** — a model that returns a band
  inconsistent with its score has the score's band stored, because the score is
  the measurement;
* **one definition**, imported everywhere, so a diff can never report a transition
  the mapper would not have made.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

NOT_RELEVANT = "NOT_RELEVANT"
PERIPHERAL = "PERIPHERAL"
RELEVANT = "RELEVANT"
FUNDAMENTAL = "FUNDAMENTAL"

# Order weakest to strongest; ``index`` and comparisons rely on it.
BANDS: tuple = (NOT_RELEVANT, PERIPHERAL, RELEVANT, FUNDAMENTAL)

# Lower bound of each band, inclusive. The top band is closed.
LOWER_BOUND = {
    NOT_RELEVANT: 0.00,
    PERIPHERAL: 0.34,
    RELEVANT: 0.66,
    FUNDAMENTAL: 0.84,
}

# The threshold above which a component is worth an expert's attention. Stored per
# framework version so a calibrated value can replace it without a code change.
DEFAULT_RELEVANT_THRESHOLD = LOWER_BOUND[RELEVANT]

LABELS = {
    NOT_RELEVANT: "Not relevant",
    PERIPHERAL: "Peripheral",
    RELEVANT: "Relevant",
    FUNDAMENTAL: "Fundamental",
}

# What each band means, in the prompt and in a review artefact.
DESCRIPTIONS = {
    NOT_RELEVANT: (
        "The component's theme does not appear, or appears only as passing context. "
        "No findings or conclusions advance understanding of it."
    ),
    PERIPHERAL: (
        "Some content relates to the component, but there is no dedicated analysis. "
        "Worth considering only where evidence on the theme is scarce."
    ),
    RELEVANT: (
        "The component's theme is covered with at least one substantive section, and "
        "some findings or conclusions address it, but it is not the report's focus."
    ),
    FUNDAMENTAL: (
        "The component's theme is a primary subject: it appears in the report's title, "
        "objectives or evaluation questions, and multiple findings address it. Essential "
        "evidence for a synthesis on this component."
    ),
}


@dataclass(frozen=True)
class Band:
    name: str
    label: str
    lower: float
    upper: float

    def as_dict(self) -> Dict[str, object]:
        return {
            "name": self.name,
            "label": self.label,
            "lower": self.lower,
            "upper": self.upper,
            "description": DESCRIPTIONS[self.name],
        }


def _upper(name: str) -> float:
    """The highest score, at two decimals, that still falls in this band.

    Scores are reported to two decimals, so a band starting at 0.34 ends at 0.33:
    printing ``0.34`` as an upper bound while 0.34 belongs to the next band reads
    as an overlap. Subtracting a hundredth keeps the printed table and the
    comparison in ``band_for`` in agreement.
    """
    index = BANDS.index(name)
    if index == len(BANDS) - 1:
        return 1.0
    return round(LOWER_BOUND[BANDS[index + 1]] - 0.01, 2)


def band_for(score: float) -> str:
    """The band a score falls in.

    Inclusive at each lower bound, so 0.66 is RELEVANT and 0.34 is PERIPHERAL —
    the boundaries named in the rubric mean what a reader expects.
    """
    value = float(score)
    if value >= LOWER_BOUND[FUNDAMENTAL]:
        return FUNDAMENTAL
    if value >= LOWER_BOUND[RELEVANT]:
        return RELEVANT
    if value >= LOWER_BOUND[PERIPHERAL]:
        return PERIPHERAL
    return NOT_RELEVANT


def rank(band_name: str) -> int:
    """Position of a band in the ordering; -1 for an unknown name."""
    try:
        return BANDS.index(band_name)
    except ValueError:
        return -1


def is_above(band_name: str, other: str) -> bool:
    return rank(band_name) > rank(other)


def at_least(band_name: str, floor: str) -> bool:
    return rank(band_name) >= rank(floor)


def describe() -> List[Dict[str, object]]:
    """Every band, for the API and the prompt."""
    return [
        Band(name=name, label=LABELS[name], lower=LOWER_BOUND[name], upper=_upper(name)).as_dict()
        for name in BANDS
    ]


def inflation_suspected(
    scores: List[float], *, threshold: Optional[float] = None, max_at_or_above: int = 4
) -> Dict[str, object]:
    """Whether too many components scored at or above the relevance threshold.

    iomeval states this as a prompt instruction ("count them; if more than 4
    revisit"). This is the code-side check: it does not alter scores, it tells an
    operator that the condition the rubric warns about has fired, so a run that
    spread relevance too thinly is visible rather than trusted.
    """
    cut = DEFAULT_RELEVANT_THRESHOLD if threshold is None else float(threshold)
    above = [s for s in scores if float(s) >= cut]
    return {
        "threshold": cut,
        "count_at_or_above": len(above),
        "max_expected": max_at_or_above,
        "suspected": len(above) > max_at_or_above,
    }


def distribution(scores: List[float]) -> Dict[str, int]:
    """How many scores fell in each band."""
    counts = {name: 0 for name in BANDS}
    for score in scores:
        counts[band_for(score)] += 1
    return counts
