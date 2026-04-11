from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
S1_BACKTEST_PY = ROOT / "user_data" / "strategies" / "S1" / "S1_VisionDonchian_Binance" / "s1_backtest_run.py"


def _load_module(module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, S1_BACKTEST_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def test_s1_backtest_run_config_builder_stays_within_unit_budget(tmp_path: Path):
    """build_backtest_strategy_config must complete 100× in < 1.0 s (pure dict construction, no I/O)."""
    module = _load_module("s1_backtest_runner_perf")
    raw_cfg = {
        "strategy": {
            "initial_equity": 4000.0,
            "max_leverage": 3.0,
            "fee": 0.0005,
            "timeframe": "1h",
            "venue": "binance",
        },
        "nt": {"oms_type": "HEDGING"},
        "nui": {
            "display_name": "VisionDonchian V1 (NT)",
            "version": "1.0.0",
            "heartbeat_interval_m": 3,
        },
    }
    universe = ["BTC", "ETH", "SOL", "DOGE"]

    started = time.perf_counter()
    for _ in range(100):
        cfg = module.build_backtest_strategy_config(
            raw_cfg=raw_cfg,
            universe=universe,
            preload_end_ts_ns=123456789,
            g9_mode="rolling",
        )
        assert cfg["universe"] == universe
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0, f"Expected 100 strategy-config builds <1.0s, got {elapsed:.3f}s"
