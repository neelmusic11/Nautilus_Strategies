"""
Regression: S11 ns4dca CTL live YAML points to Copy_ module.

Why this exists:
- Original strategy files are treated as immutable backups.
- Live deployments must reference `Copy_*.py` strategy copies for any changes.
- S11 depends on a sibling `core/` package; the module must ensure imports work
  without requiring external PYTHONPATH hacks.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[3]
S11_DIR = ROOT / "user_data" / "strategies" / "S11" / "S11_ns4dca_Binance"
S11_LIVE_PY = S11_DIR / "Copy_Newstrategy4dcaCTL_NT.py"
S11_YAML = S11_DIR / "ns4dca_ctl_nt_config.yaml"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_s11_yaml_points_to_copy_module():
    raw = yaml.safe_load(S11_YAML.read_text()) or {}
    assert raw["strategy_path"].startswith("Copy_Newstrategy4dcaCTL_NT:"), raw["strategy_path"]
    assert raw["config_path"].startswith("Copy_Newstrategy4dcaCTL_NT:"), raw["config_path"]


def test_s11_copy_module_is_importable_and_core_resolves():
    sys_path_before = list(sys.path)
    try:
        module = _load_module(S11_LIVE_PY, "s11_copy_module_pointer")
        cfg = module.Newstrategy4dcaCTL_NTConfig()
        assert cfg.venue == "binance"
        assert cfg.timeframe == "5m"
    finally:
        sys.path[:] = sys_path_before
