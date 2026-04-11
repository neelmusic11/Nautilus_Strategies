"""
test_s6_capital_visibility.py

Regression guards for S6 capital/config visibility in NautilusUI.

BUG-S6-CAP-001
---------------
S6 was configured with `initial_equity: 2500.0`, but two source-of-truth paths
drifted from that:
  1. The strategy config class still defaulted to 10000.0.
  2. S6 did not publish its running config to NautilusUI metadata via
     `set_config()`, so config consumers could not display the configured
     initial capital.

These tests are pure source scans. No Nautilus runtime, DB, or network needed.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest


ROOT = Path(__file__).parent.parent.parent
S6_PY = (
    ROOT
    / "user_data"
    / "strategies"
    / "S6"
    / "S6_AdaptiveTrend_V11_HO_Binance"
    / "AdaptiveTrendV11_NT.py"
)
S6_YAML = (
    ROOT
    / "user_data"
    / "strategies"
    / "S6"
    / "S6_AdaptiveTrend_V11_HO_Binance"
    / "at_v11_ho_nt_config.yaml"
)


@pytest.fixture(scope="module")
def s6_src() -> str:
    return S6_PY.read_text()


@pytest.fixture(scope="module")
def s6_cfg_src() -> str:
    return S6_YAML.read_text()


def _extract_initial_equity(src: str) -> float:
    m = re.search(r"^\s*initial_equity:\s*(?:float\s*=\s*)?([0-9_]+(?:\.[0-9_]+)?)\s*$", src, re.M)
    assert m, "initial_equity not found"
    return float(m.group(1).replace("_", ""))


class TestS6CapitalVisibility:
    def test_deployed_yaml_sets_initial_equity_2500(self, s6_cfg_src):
        assert _extract_initial_equity(s6_cfg_src) == 2500.0

    def test_strategy_default_initial_equity_matches_deployed_yaml(self, s6_src, s6_cfg_src):
        deployed = _extract_initial_equity(s6_cfg_src)
        default = _extract_initial_equity(s6_src)
        assert default == deployed, (
            f"S6 config default drifted from deployed YAML: default={default}, deployed={deployed}"
        )

    def test_s6_publishes_initial_equity_to_nui_config_metadata(self, s6_src):
        assert re.search(r"\.set_config\(\s*\{", s6_src), (
            "S6 does not call set_config() — NautilusUI cannot show running config"
        )
        assert re.search(r"[\"']initial_equity[\"']\s*:\s*self\._cfg\.initial_equity", s6_src), (
            "S6 set_config() must publish initial_equity so UI capital/config consumers can display it"
        )
