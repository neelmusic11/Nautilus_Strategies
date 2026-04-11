"""
Regression coverage for S6-003: PnL must deduct round-trip fees and use the
actual equity context from entry time rather than the static initial equity.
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


def test_s6_calc_pnl_deducts_round_trip_fees_for_long_position():
    module = _load_module()
    strategy = SimpleNamespace(_cfg=SimpleNamespace(initial_equity=2_500.0))
    pos = module.OpenPosition(
        symbol="BTC",
        direction="long",
        theta=0.02,
        alpha=2.0,
        L=20,
        is_sharpe=1.1,
        weight=0.10,
        month_key="2026-03",
        entry_time=pd.Timestamp("2026-03-01T00:00:00Z"),
        entry_price=100.0,
        stop_level=95.0,
        entry_qty=10.0,
        equity_at_entry=1_000.0,
    )

    pnl = module.AdaptiveTrendV11_NTStrategy._calc_pnl(strategy, pos, 110.0)

    gross = (110.0 - 100.0) * 10.0
    fees = 2 * module.FEE_RATE * (10.0 * 100.0)
    assert pnl == gross - fees


def test_s6_calc_pnl_deducts_round_trip_fees_for_short_position():
    module = _load_module()
    strategy = SimpleNamespace(_cfg=SimpleNamespace(initial_equity=2_500.0))
    pos = module.OpenPosition(
        symbol="BTC",
        direction="short",
        theta=0.02,
        alpha=2.0,
        L=20,
        is_sharpe=1.1,
        weight=0.10,
        month_key="2026-03",
        entry_time=pd.Timestamp("2026-03-01T00:00:00Z"),
        entry_price=100.0,
        stop_level=105.0,
        entry_qty=8.0,
        equity_at_entry=1_000.0,
    )

    pnl = module.AdaptiveTrendV11_NTStrategy._calc_pnl(strategy, pos, 90.0)

    gross = (100.0 - 90.0) * 8.0
    fees = 2 * module.FEE_RATE * (8.0 * 100.0)
    assert pnl == gross - fees


def test_s6_calc_pnl_uses_equity_at_entry_for_legacy_positions_without_entry_qty():
    module = _load_module()
    strategy = SimpleNamespace(_cfg=SimpleNamespace(initial_equity=2_500.0))
    pos = module.OpenPosition(
        symbol="BTC",
        direction="long",
        theta=0.02,
        alpha=2.0,
        L=20,
        is_sharpe=1.1,
        weight=0.25,
        month_key="2026-03",
        entry_time=pd.Timestamp("2026-03-01T00:00:00Z"),
        entry_price=100.0,
        stop_level=95.0,
        entry_qty=0.0,
        equity_at_entry=1_000.0,
    )

    pnl = module.AdaptiveTrendV11_NTStrategy._calc_pnl(strategy, pos, 110.0)

    legacy_notional = 0.25 * 1_000.0
    qty = legacy_notional / 100.0
    gross = (110.0 - 100.0) * qty
    fees = 2 * module.FEE_RATE * legacy_notional
    assert pnl == gross - fees
