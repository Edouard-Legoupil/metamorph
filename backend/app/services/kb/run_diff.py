"""Compare two mapping runs: what changed, and is it a change that matters?

The evaluation harness answers "how good is this run?". It does not answer "what
changed between these two runs across the corpus, and is it significant?" — the
question that decides whether a rubric or model change should ship. This module
answers it.

The signal an expert actually reads is not the score delta but the **band
transition**: a component that moved from RELEVANT to FUNDAMENTAL will change
what gets reviewed, while a move from 0.41 to 0.45 changes nothing. So the diff
reports transitions first, deltas second, and a statistical test only where the
sample supports one — an underpowered p-value is worse than an honest "not
enough data".

Band boundaries come from `bands.py`, so a diff can never report a transition the
mapper would not have made.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.services.kb import bands as bands_module

log = logging.getLogger(__name__)

# Below this many paired observations, a significance test is not reported.
MIN_SIGNIFICANCE_SAMPLE = 8


@dataclass
class Change:
    document_id: str
    component_id: str
    component_code: Optional[str]
    score_from: float
    score_to: float
    band_from: str
    band_to: str
    delta: float

    @property
    def transition(self) -> bool:
        return self.band_from != self.band_to

    @property
    def direction(self) -> str:
        if self.band_to == self.band_from:
            return "flat"
        return "up" if bands_module.rank(self.band_to) > bands_module.rank(self.band_from) else "down"

    def as_dict(self) -> Dict[str, Any]:
        return {
            "document_id": self.document_id,
            "component_id": self.component_id,
            "component_code": self.component_code,
            "score_from": round(self.score_from, 4),
            "score_to": round(self.score_to, 4),
            "delta": round(self.delta, 4),
            "band_from": self.band_from,
            "band_to": self.band_to,
            "transition": self.transition,
            "direction": self.direction,
        }


def _index(rows: Sequence[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    return {(row["document_id"], row["component_id"]): row for row in rows}


def compare(
    before: Sequence[Dict[str, Any]],
    after: Sequence[Dict[str, Any]],
    *,
    component_codes: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Diff two sets of mapping rows, keyed on (document, component).

    A component scored in only one run is reported as appearing or disappearing,
    not silently dropped: a component that stopped being scored is itself a
    change worth seeing.
    """
    old, new = _index(before), _index(after)
    codes = component_codes or {}

    changes: List[Change] = []
    for key in sorted(set(old) & set(new)):
        was, now = old[key], new[key]
        changes.append(
            Change(
                document_id=was["document_id"],
                component_id=was["component_id"],
                component_code=codes.get(was["component_id"]),
                score_from=float(was["score"]),
                score_to=float(now["score"]),
                band_from=was.get("band") or bands_module.band_for(float(was["score"])),
                band_to=now.get("band") or bands_module.band_for(float(now["score"])),
                delta=float(now["score"]) - float(was["score"]),
            )
        )

    transitions = [c for c in changes if c.transition]
    upgraded = [c for c in transitions if c.direction == "up"]
    downgraded = [c for c in transitions if c.direction == "down"]

    appeared = [new[key] for key in set(new) - set(old)]
    disappeared = [old[key] for key in set(old) - set(new)]

    return {
        "compared": len(changes),
        "changed": sum(1 for c in changes if abs(c.delta) > 1e-9),
        "transitions": len(transitions),
        "upgraded": len(upgraded),
        "downgraded": len(downgraded),
        "appeared": len(appeared),
        "disappeared": len(disappeared),
        "band_from": bands_module.distribution([c.score_from for c in changes]),
        "band_to": bands_module.distribution([c.score_to for c in changes]),
        "significant": significance([c.delta for c in changes]),
        "changes": [c.as_dict() for c in transitions]
        + [c.as_dict() for c in changes if not c.transition][:200],
    }


def significance(deltas: Sequence[float]) -> Dict[str, Any]:
    """A paired test on the deltas, or an honest refusal.

    Uses a one-sample t-test against zero when scipy is available and the sample
    is large enough; otherwise reports that the sample is insufficient. A p-value
    from three observations would be a false comfort.
    """
    values = [float(d) for d in deltas if d is not None]
    if len(values) < MIN_SIGNIFICANCE_SAMPLE:
        return {
            "test": None,
            "reason": "insufficient_sample",
            "n": len(values),
            "needed": MIN_SIGNIFICANCE_SAMPLE,
        }
    mean = sum(values) / len(values)
    try:
        from scipy import stats  # type: ignore

        result = stats.ttest_1samp(values, 0.0)
        p_value = float(result.pvalue)
        return {
            "test": "one_sample_t",
            "n": len(values),
            "mean_delta": round(mean, 4),
            "p_value": round(p_value, 6),
            "significant_at_0_05": p_value < 0.05,
        }
    except Exception:
        # No scipy: a normal approximation of the one-sample t statistic is still
        # useful and is clearly labelled as an approximation.
        import math

        variance = sum((v - mean) ** 2 for v in values) / max(1, len(values) - 1)
        stderr = math.sqrt(variance / len(values)) if variance else 0.0
        if stderr == 0:
            return {"test": "approx_z", "n": len(values), "mean_delta": round(mean, 4),
                    "p_value": 0.0, "approximation": True}
        z = mean / stderr
        # Two-sided normal tail.
        p_value = 2 * (1 - 0.5 * (1 + math.erf(abs(z) / math.sqrt(2))))
        return {
            "test": "approx_z",
            "approximation": True,
            "n": len(values),
            "mean_delta": round(mean, 4),
            "p_value": round(p_value, 6),
            "significant_at_0_05": p_value < 0.05,
        }


def per_component(
    changes: Sequence[Dict[str, Any]], component_codes: Optional[Dict[str, str]] = None
) -> List[Dict[str, Any]]:
    """Aggregate deltas by component, largest absolute movement first."""
    codes = component_codes or {}
    grouped: Dict[str, List[float]] = {}
    for change in changes:
        grouped.setdefault(change["component_id"], []).append(change["delta"])
    out = []
    for component_id, deltas in grouped.items():
        out.append(
            {
                "component_id": component_id,
                "component_code": codes.get(component_id),
                "n": len(deltas),
                "mean_delta": round(sum(deltas) / len(deltas), 4),
                "max_delta": round(max(deltas), 4),
                "min_delta": round(min(deltas), 4),
            }
        )
    return sorted(out, key=lambda row: abs(row["mean_delta"]), reverse=True)
