"""
Regression: S1 VisionDonchian V1C config defaults are safe and the YAML points
to the canonical (bare-name) module.

Copy_ convention retired 2026-04-16. Live deployment loads the bare-name
`VisionDonchianV1C_NT` module; no duplicated file may shadow it.

NautilusTrader `StrategyConfig` classes are not `@dataclass` configs; using
`dataclasses.field(...)` as a default produces a `dataclasses.Field` object at
runtime (broken config values). This test ensures the config uses `None`
defaults for mapping fields.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
S1_DIR = ROOT / "strategies" / "S1" / "S1_VisionDonchian_Binance"
S1_LIVE_PY = S1_DIR / "VisionDonchianV1C_NT.py"
S1_YAML = S1_DIR / "s1_vd_nt_config.yaml"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_s1_yaml_points_to_canonical_module():
    raw = yaml.safe_load(S1_YAML.read_text()) or {}
    assert raw["strategy_path"].startswith("VisionDonchianV1C_NT:"), raw["strategy_path"]
    assert raw["config_path"].startswith("VisionDonchianV1C_NT:"), raw["config_path"]


def test_s1_config_defaults_use_none_not_dataclasses_field():
    module = _load_module(S1_LIVE_PY, "s1_v1c_config_defaults")
    cfg = module.VisionDonchianV1C_NTConfig()

    assert cfg.funding_gate_contract is None
    assert cfg.g9_monthly_universes is None

