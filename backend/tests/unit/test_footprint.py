"""Footprint and cost estimation: the rule is "no invented numbers".

An estimate is derived from a source the operator supplied (ecologits, or a
coefficients file) or it is absent. Zero is never used for unknown, because a zero
total reads as "this was free".
"""

from __future__ import annotations

import json

import pytest

from app.services.kb import footprint


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    for var in ("KB_FOOTPRINT_COEFFICIENTS", "KB_LLM_PRICES"):
        monkeypatch.delenv(var, raising=False)
    footprint.reset_cache()
    yield
    footprint.reset_cache()


def test_unknown_model_has_no_footprint_and_says_why():
    result = footprint.estimate("some-unreleased-model", 1000, 500)
    assert result["energy_kwh_min"] is None
    assert result["energy_kwh_max"] is None
    assert result["gwp_kgco2e_min"] is None
    assert result["basis"]["reason"] == "no_coefficients"
    # Absent is not zero.
    assert result["energy_kwh_min"] != 0


def test_unknown_model_is_unpriced_not_free():
    result = footprint.estimate("some-unreleased-model", 1000, 500)
    assert result["cost_usd"] is None
    assert result["basis"]["cost"] == "unpriced"


def test_operator_coefficients_produce_ranges(tmp_path, monkeypatch):
    coeff = {
        "qwen3-30b": {
            "wh_per_1k_tokens": 2.0,
            "wh_per_1k_tokens_max": 4.0,
            "gco2e_per_kwh": 300,
            "water_l_per_kwh": 1.8,
        }
    }
    path = tmp_path / "coeff.json"
    path.write_text(json.dumps(coeff))
    monkeypatch.setenv("KB_FOOTPRINT_COEFFICIENTS", str(path))
    footprint.reset_cache()

    result = footprint.estimate("qwen3-30b-instruct", 1000, 1000)
    # 2 Wh per 1k * 2k tokens = 4 Wh = 0.004 kWh
    assert result["energy_kwh_min"] == pytest.approx(0.004, rel=1e-6)
    assert result["energy_kwh_max"] == pytest.approx(0.008, rel=1e-6)
    assert result["gwp_kgco2e_min"] == pytest.approx(0.004 * 300 / 1000, rel=1e-6)
    assert result["water_l_min"] == pytest.approx(0.004 * 1.8, rel=1e-6)
    assert result["basis"]["source"] == "operator_coefficients"


def test_prices_use_longest_prefix(tmp_path, monkeypatch):
    prices = {
        "qwen3": {"input_per_1k": 0.001, "output_per_1k": 0.002},
        "qwen3-30b": {"input_per_1k": 0.01, "output_per_1k": 0.02},
    }
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(prices))
    monkeypatch.setenv("KB_LLM_PRICES", str(path))
    footprint.reset_cache()

    # The more specific entry wins.
    assert footprint.cost_usd("qwen3-30b-instruct", 1000, 1000) == pytest.approx(0.03)
    # A less specific match still applies.
    assert footprint.cost_usd("qwen3-8b", 1000, 0) == pytest.approx(0.001)


def test_malformed_coefficients_file_is_ignored_not_fatal(tmp_path, monkeypatch):
    path = tmp_path / "bad.json"
    path.write_text("{not json")
    monkeypatch.setenv("KB_FOOTPRINT_COEFFICIENTS", str(path))
    footprint.reset_cache()
    result = footprint.estimate("qwen3-30b", 100, 100)
    assert result["energy_kwh_min"] is None
    assert result["basis"]["reason"] == "no_coefficients"


def test_describe_explains_the_basis(tmp_path, monkeypatch):
    path = tmp_path / "coeff.json"
    path.write_text(json.dumps({"qwen3-30b": {"wh_per_1k_tokens": 2.0}}))
    monkeypatch.setenv("KB_FOOTPRINT_COEFFICIENTS", str(path))
    footprint.reset_cache()
    described = footprint.describe("qwen3-30b")
    assert described["coefficients"]["wh_per_1k_tokens"] == 2.0
    assert described["priced"] is False
