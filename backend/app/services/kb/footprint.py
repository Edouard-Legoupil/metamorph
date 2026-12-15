"""Cost and environmental estimates for an LLM call — with no invented numbers.

The rule this module enforces: an estimate is either **derived from a source the
operator supplied** or it is **absent**. A made-up coefficient is worse than no
number, because it gets reported to a donor.

Three sources, in priority order:

1. ``ecologits`` when the library is installed (the same one Evidence Lab uses;
   MPL-2.0). It knows published model parameters and grid intensity.
2. A coefficients file the operator supplies, pointed at by
   ``KB_FOOTPRINT_COEFFICIENTS`` (JSON). This is how a deployment adds a model
   the library does not know, or its own electricity-mix figures.
3. Nothing. The fields come back ``None`` and ``basis.reason`` says why. Zero is
   never used as a stand-in for "unknown", because a zero total reads as "this
   was free", which is a different and false claim.

Price is separate from footprint: a local model has no per-token price, and a
hosted one's price changes. ``KB_LLM_PRICES`` (JSON) maps a model prefix to
``{"input_per_1k": x, "output_per_1k": y}``. Unpriced calls are counted as
unpriced, not as costing zero.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, Optional

from app.core import runtime_settings

log = logging.getLogger(__name__)

# Populated once from the environment; a malformed file is a warning, not a crash.
_COEFFICIENTS: Optional[Dict[str, Any]] = None
_PRICES: Optional[Dict[str, Any]] = None


def _load_json_env(var: str) -> Dict[str, Any]:
    raw_path = (os.getenv(var) or "").strip()
    if not raw_path:
        return {}
    try:
        with open(raw_path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        log.warning("%s -> %s unreadable (%s); treating as empty", var, raw_path, exc)
        return {}


def coefficients() -> Dict[str, Any]:
    global _COEFFICIENTS
    if _COEFFICIENTS is None:
        _COEFFICIENTS = _load_json_env("KB_FOOTPRINT_COEFFICIENTS")
    return _COEFFICIENTS


def prices() -> Dict[str, Any]:
    global _PRICES
    if _PRICES is None:
        _PRICES = _load_json_env("KB_LLM_PRICES")
    return _PRICES


def reset_cache() -> None:
    """Drop the loaded tables so a test can point at a different file."""
    global _COEFFICIENTS, _PRICES
    _COEFFICIENTS = None
    _PRICES = None


def _match(table: Dict[str, Any], model: str) -> Optional[Any]:
    """Longest-prefix match, so ``qwen3-30b-instruct`` matches ``qwen3-30b``."""
    if not model:
        return None
    best_key = None
    for key in table:
        if model == key or model.startswith(key):
            if best_key is None or len(key) > len(best_key):
                best_key = key
    return table.get(best_key) if best_key else None


def cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> Optional[float]:
    entry = _match(prices(), model)
    if not entry:
        return None
    try:
        return round(
            (prompt_tokens / 1000.0) * float(entry.get("input_per_1k", 0.0))
            + (completion_tokens / 1000.0) * float(entry.get("output_per_1k", 0.0)),
            8,
        )
    except (TypeError, ValueError):
        return None


def _from_ecologits(
    model: str, prompt_tokens: int, completion_tokens: int
) -> Optional[Dict[str, Any]]:
    try:
        from ecologits import EcoLogits  # type: ignore
        from ecologits.tracers.utils import llm_impacts  # type: ignore
    except Exception:
        return None
    try:
        EcoLogits.init( electricity_mix_zone=os.getenv("KB_ELECTRICITY_MIX_ZONE", "") or None )
    except Exception:
        pass
    try:
        impacts = llm_impacts(
            model_name=model,
            output_token_count=completion_tokens,
            request_latency=1.0,
        )
    except Exception as exc:
        log.debug("ecologits could not estimate %s: %s", model, exc)
        return None

    def _span(value: Any) -> tuple[Optional[float], Optional[float]]:
        low = getattr(value, "min", None)
        high = getattr(value, "max", None)
        return (low, high)

    energy = _span(getattr(impacts, "energy", None))
    gwp = _span(getattr(impacts, "gwp", None))
    water = _span(getattr(getattr(impacts, "usage", None), "water", None))
    return {
        "energy_kwh_min": energy[0],
        "energy_kwh_max": energy[1],
        "gwp_kgco2e_min": gwp[0],
        "gwp_kgco2e_max": gwp[1],
        "water_l_min": water[0],
        "water_l_max": water[1],
        "basis": {"source": "ecologits", "model": model},
    }


def _from_coefficients(
    model: str, prompt_tokens: int, completion_tokens: int
) -> Optional[Dict[str, Any]]:
    """Compute from operator coefficients.

    Expected entry shape (all optional)::

        {
          "wh_per_1k_tokens": 2.0,        # energy per 1k tokens, watt-hours
          "wh_per_1k_tokens_max": 4.0,
          "gco2e_per_kwh": 300,           # grid intensity
          "water_l_per_kwh": 1.8
        }
    """
    entry = _match(coefficients(), model)
    if not entry:
        return None
    try:
        tokens_k = (prompt_tokens + completion_tokens) / 1000.0
        wh = float(entry["wh_per_1k_tokens"]) * tokens_k
        wh_max = float(entry.get("wh_per_1k_tokens_max", entry["wh_per_1k_tokens"])) * tokens_k
        kwh_min, kwh_max = wh / 1000.0, wh_max / 1000.0
        gco2e = float(entry.get("gco2e_per_kwh", 0.0))
        water_per_kwh = float(entry.get("water_l_per_kwh", 0.0))
        return {
            "energy_kwh_min": round(kwh_min, 9),
            "energy_kwh_max": round(kwh_max, 9),
            "gwp_kgco2e_min": round(kwh_min * gco2e / 1000.0, 9),
            "gwp_kgco2e_max": round(kwh_max * gco2e / 1000.0, 9),
            "water_l_min": round(kwh_min * water_per_kwh, 9) if water_per_kwh else None,
            "water_l_max": round(kwh_max * water_per_kwh, 9) if water_per_kwh else None,
            "basis": {
                "source": "operator_coefficients",
                "model": model,
                "wh_per_1k_tokens": entry["wh_per_1k_tokens"],
                "gco2e_per_kwh": gco2e,
            },
        }
    except (KeyError, TypeError, ValueError):
        return None


def estimate(model: str, prompt_tokens: int, completion_tokens: int) -> Dict[str, Any]:
    """Return ``{cost_usd, energy_*, gwp_*, water_*, basis}``.

    Environmental fields are ``None`` when no source knows the model; ``basis``
    always explains which path produced the numbers, or why there are none.
    """
    result: Dict[str, Any] = {
        "cost_usd": cost_usd(model, prompt_tokens, completion_tokens),
        "energy_kwh_min": None,
        "energy_kwh_max": None,
        "gwp_kgco2e_min": None,
        "gwp_kgco2e_max": None,
        "water_l_min": None,
        "water_l_max": None,
        "basis": {},
    }
    footprint = _from_ecologits(model, prompt_tokens, completion_tokens) or _from_coefficients(
        model, prompt_tokens, completion_tokens
    )
    if footprint:
        result.update(footprint)
    else:
        result["basis"] = {
            "reason": "no_coefficients",
            "model": model,
            "hint": "install ecologits or set KB_FOOTPRINT_COEFFICIENTS",
        }
    if result["cost_usd"] is None:
        result["basis"]["cost"] = "unpriced"
    return result


def describe(model: str) -> Dict[str, Any]:
    """Explain how a model's figures would be computed, for the UI's 'basis' popover."""
    price = _match(prices(), model)
    coeff = _match(coefficients(), model)
    return {
        "model": model,
        "priced": price is not None,
        "price": price,
        "coefficients": coeff,
        "ecologits_available": _ecologits_available(),
    }


def _ecologits_available() -> bool:
    try:
        import ecologits  # type: ignore  # noqa: F401

        return True
    except Exception:
        return False

# The coefficient/price tables are read from files named by environment
# variables; a change in the administration screen should be picked up without
# a restart, so drop the memoised tables on a settings refresh.
runtime_settings.register(reset_cache)
