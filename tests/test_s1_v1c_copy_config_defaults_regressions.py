"""
Regression: S1 VisionDonchian V1C live Copy_ config defaults are safe.

The live deployment must run `Copy_*.py` strategy copies while original strategy
modules remain immutable backups.

NautilusTrader `StrategyConfig` classes are not `@dataclass` configs; using
`dataclasses.field(...)` as a default produces a `dataclasses.Field` object at
runtime (broken config values). This test ensures the S1 V1C Copy_ config uses
`None` defaults for mapping fields and the YAML points to the Copy_ module.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
S1_DIR = ROOT / "user_data" / "strategies" / "S1" / "S1_VisionDonchian_Binance"
S1_LIVE_PY = S1_DIR / "Copy_VisionDonchianV1C_NT.py"
S1_YAML = S1_DIR / "s1_vd_nt_config.yaml"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_s1_yaml_points_to_copy_module():
    raw = yaml.safe_load(S1_YAML.read_text()) or {}
    assert raw["strategy_path"].startswith("Copy_VisionDonchianV1C_NT:"), raw["strategy_path"]
    assert raw["config_path"].startswith("Copy_VisionDonchianV1C_NT:"), raw["config_path"]


def test_s1_copy_config_defaults_use_none_not_dataclasses_field():
    module = _load_module(S1_LIVE_PY, "s1_v1c_copy_config_defaults")
    cfg = module.VisionDonchianV1C_NTConfig()

    assert cfg.funding_gate_contract is None
    assert cfg.g9_monthly_universes is None

