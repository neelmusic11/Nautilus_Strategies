"""
Regression: S6 AdaptiveTrend V11 HO live config points to the Copy_ module.

Original strategy files are treated as immutable backups; live deployment must
run `Copy_*.py` strategy copies.
"""

from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
S6_YAML = (
    ROOT
    / "user_data"
    / "strategies"
    / "S6"
    / "S6_AdaptiveTrend_V11_HO_Binance"
    / "at_v11_ho_nt_config.yaml"
)


def test_s6_yaml_points_to_copy_module():
    raw = yaml.safe_load(S6_YAML.read_text()) or {}
    assert raw["strategy_path"].startswith("Copy_AdaptiveTrendV11_NT:"), raw["strategy_path"]
    assert raw["config_path"].startswith("Copy_AdaptiveTrendV11_NT:"), raw["config_path"]

