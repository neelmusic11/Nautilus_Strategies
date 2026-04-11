"""
Regression coverage for S6-008: calibration plans must normalize Binance
1000-prefix futures symbols back to their logical symbols.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

S6_MODULE = "user_data.strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT"


def _load_module():
    return importlib.import_module(S6_MODULE)


def _btc_df() -> pd.DataFrame:
    ts = pd.date_range("2026-02-20T00:00:00Z", periods=32, freq="6h")
    prices = [100.0 + i for i in range(len(ts))]
    return pd.DataFrame(
        {
            "open": prices,
            "high": [p + 1.0 for p in prices],
            "low": [p - 1.0 for p in prices],
            "close": prices,
            "volume": [1_000.0] * len(ts),
        },
        index=ts,
    )


def test_s6_setup_month_plan_normalizes_prefixed_futures_symbols():
    module = _load_module()
    signal = module.AdaptiveTrendV11HO(SimpleNamespace(db_path=""))
    month_start = pd.Timestamp("2026-03-01T00:00:00Z")

    original_calibrate_month = module.calibrate_month
    original_compute_regime_state = module.compute_regime_state
    try:
        module.calibrate_month = lambda bar_data, month_start, mcap_df: (
            [("BTC", 0.02, 2.0, 20, 1.1)],
            [("1000PEPE", 0.03, 2.5, 40, 1.4)],
            0.10,
            0.10,
        )
        module.compute_regime_state = lambda btc_df: ("A", 1.0, 1.0)

        plan = signal.setup_month_plan({"BTC": _btc_df()}, None, month_start)
    finally:
        module.calibrate_month = original_calibrate_month
        module.compute_regime_state = original_compute_regime_state

    assert plan.long_plan[0][0] == "BTC"
    assert plan.short_plan[0][0] == "PEPE"
    assert "PEPE" in signal._carry_mults


def test_s6_carry_lookup_accepts_logical_symbol_for_prefixed_contracts():
    module = _load_module()
    month_start = pd.Timestamp("2026-03-03T00:00:00Z")
    ts_ns = pd.date_range("2026-03-01T00:00:00Z", periods=6, freq="8h").asi8
    funding_data = {
        "1000PEPE": pd.DataFrame(
            {"rate": [0.0, 10.0, 0.0, 10.0, 4.0, 5.0]},
            index=ts_ns,
        )
    }

    original_roll = module.CARRY_ROLL
    original_lag = module.CARRY_LAG
    try:
        module.CARRY_ROLL = 4
        module.CARRY_LAG = 1
        raw_mult = module._compute_carry_mult("1000PEPE", month_start, funding_data)
        logical_mult = module._compute_carry_mult("PEPE", month_start, funding_data)
    finally:
        module.CARRY_ROLL = original_roll
        module.CARRY_LAG = original_lag

    assert raw_mult == module.CARRY_UP
    assert logical_mult == module.CARRY_UP
