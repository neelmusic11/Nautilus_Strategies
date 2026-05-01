"""
Regression: S6 AdaptiveTrend V11 HO YAML points to the canonical bare-name
`AdaptiveTrendV11_NT` module.

Copy_ convention retired 2026-04-16 — keeping a Copy_-prefixed duplicate risked
silent divergence between the tested file and the deployed file.
"""

from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
S6_YAML = (
    ROOT
    / "strategies"
    / "S6"
    / "S6_AdaptiveTrend_V11_HO_Binance"
    / "at_v11_ho_nt_config.yaml"
)


def test_s6_yaml_points_to_canonical_module():
    raw = yaml.safe_load(S6_YAML.read_text()) or {}
    assert raw["strategy_path"].startswith("AdaptiveTrendV11_NT:"), raw["strategy_path"]
    assert raw["config_path"].startswith("AdaptiveTrendV11_NT:"), raw["config_path"]

