"""
Regression coverage for S6-007: open-position bar buffers must stay bounded
instead of growing for the full position lifetime.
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


def _bar(idx: int) -> dict:
    ts = pd.Timestamp("2026-03-01T00:00:00Z") + pd.Timedelta(hours=6 * idx)
    price = 100.0 + idx
    return {
        "ts": ts,
        "open": price - 0.5,
        "high": price + 1.0,
        "low": price - 1.0,
        "close": price,
        "volume": 1_000.0,
    }


def test_s6_process_exit_caps_position_bar_buffer_to_atr_window_padding():
    module = _load_module()
    buffer_cap = module.ATR_WINDOW + 5
    initial_buffer = [_bar(i) for i in range(buffer_cap)]
    strategy = SimpleNamespace(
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
                bar_buffer=list(initial_buffer),
            )
        },
        _signal=SimpleNamespace(
            compute_new_stop=lambda sym, pos, bar: pos.stop_level,
            should_exit=lambda sym, pos, bar: (False, ""),
        ),
        _submit_exit=lambda *args, **kwargs: None,
    )

    new_bar = _bar(buffer_cap)
    module.AdaptiveTrendV11_NTStrategy._process_exit(
        strategy,
        "BTC",
        new_bar,
        new_bar["ts"],
    )

    pos = strategy._open_positions["BTC"]
    assert len(pos.bar_buffer) == buffer_cap
    assert pos.bar_buffer[-1] == new_bar
    assert pos.bar_buffer[0] == initial_buffer[1]
