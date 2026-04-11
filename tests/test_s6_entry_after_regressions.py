"""
Regression coverage for S6-006: exit cooldown must store a future entry-after
timestamp and Gate 3 must block the first bar at that cutoff.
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


def _bars(count: int) -> list[dict]:
    ts = pd.Timestamp("2026-03-01T00:00:00Z")
    return [
        {
            "ts": ts + pd.Timedelta(hours=6 * i),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 1_000.0,
        }
        for i in range(count)
    ]


def test_s6_dry_run_exit_stores_entry_after_cutoff():
    module = _load_module()
    strategy = SimpleNamespace(
        _cfg=SimpleNamespace(dry_run=True, timeframe="6h"),
        _open_positions={
            "BTC": module.OpenPosition(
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
                entry_qty=1.0,
            )
        },
        _instrument_ids={"BTC": "btc-iid"},
        _calc_pnl=lambda pos, exit_price: 0.0,
        _equity=2_500.0,
        _peak_equity=2_500.0,
        _last_exit={},
        _halted=False,
        _nui_report_close=lambda *args, **kwargs: None,
        _pg=None,
    )

    module.AdaptiveTrendV11_NTStrategy._submit_exit(
        strategy,
        "BTC",
        105.0,
        pd.Timestamp("2026-03-01T06:00:00Z"),
        "atr_stop",
    )

    assert strategy._last_exit["BTC"] == pd.Timestamp("2026-03-01T12:00:00Z")


def test_s6_entry_after_gate_blocks_first_bar_after_exit():
    module = _load_module()
    submitted: list[tuple] = []
    strategy = SimpleNamespace(
        _current_plan=SimpleNamespace(
            long_plan=[("BTC", 0.02, 2.0, 20, 1.1)],
            short_plan=[],
            long_mult=1.0,
            short_mult=1.0,
            w_long=0.10,
            w_short=0.10,
            regime_state="A",
        ),
        _halted=False,
        _entered_this_month=set(),
        _last_exit={"BTC": pd.Timestamp("2026-03-01T12:00:00Z")},
        _open_positions={},
        _cfg=SimpleNamespace(max_long_trades=10, max_short_trades=5),
        _signal=SimpleNamespace(
            get_carry_mult=lambda sym: 1.0,
            check_entry_signal=lambda sym, bars, plan_entry: SimpleNamespace(entry_price=100.0, stop_price=95.0),
        ),
        _bar_buffers={"BTC": _bars(10)},
        _submit_entry=lambda *args: submitted.append(args),
    )

    module.AdaptiveTrendV11_NTStrategy._process_entry(
        strategy,
        "BTC",
        _bars(10)[-1],
        pd.Timestamp("2026-03-01T12:00:00Z"),
        pd.Timestamp("2026-03-01T00:00:00Z"),
        pd.Timestamp("2026-03-31T23:59:59Z"),
    )

    assert submitted == []
