"""
Regression: S7 FundingCarryP1 live Copy_ config defaults are safe.

Why this exists:
- Original strategy files are treated as immutable backups.
- Live deployment is required to run `Copy_*.py` strategy copies.
- NautilusTrader `StrategyConfig` classes are not `@dataclass` configs; using
  `dataclasses.field(...)` as a default creates a `dataclasses.Field` object at runtime.
- Mutable default dicts in config classes can leak state across strategy instances.

This test ensures the live S7 module is the Copy_ version and that its config
fields use `None` defaults (and are handled via `or {}` in the strategy).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
S7_DIR = ROOT / "user_data" / "strategies" / "S7" / "S7_FundingCarryP1"
S7_LIVE_PY = S7_DIR / "Copy_FundingCarryP1.py"
S7_YAML = S7_DIR / "fra_cnc_p1_config.yaml"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_s7_yaml_points_to_copy_module():
    raw = yaml.safe_load(S7_YAML.read_text()) or {}
    assert raw["strategy_path"].startswith("Copy_FundingCarryP1:"), raw["strategy_path"]
    assert raw["config_path"].startswith("Copy_FundingCarryP1:"), raw["config_path"]


def test_s7_copy_config_defaults_use_none_not_mutable_containers():
    module = _load_module(S7_LIVE_PY, "s7_copy_config_defaults")
    cfg = module.FundingRateArb_Cnc_P1Config()

    assert cfg.asset_trade_starts is None
    assert cfg.is_rho_q90 is None
