"""
Regression coverage for S6-005: a monthly calibration failure must fail closed
instead of continuing to trade on the previous month's stale plan.
"""

from __future__ import annotations

import importlib
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pandas as pd


ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

S6_MODULE = "user_data.strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT"


def _load_module():
    return importlib.import_module(S6_MODULE)


def _sample_history() -> dict[str, pd.DataFrame]:
    idx = pd.DatetimeIndex([pd.Timestamp("2026-02-28T18:00:00Z")])
    return {
        "BTC": pd.DataFrame(
            {
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.0],
                "volume": [1_000.0],
            },
            index=idx,
        ),
    }


def test_s6_calibration_failure_clears_stale_plan_and_entry_gate():
    module = _load_module()
    nui_logs: list[tuple[str, str]] = []
    old_plan = SimpleNamespace(regime_state="B")
    strategy = SimpleNamespace(
        _load_all_history_for_calibration=lambda ts: _sample_history(),
        _load_mcap=lambda ts: pd.DataFrame(),
        _signal=SimpleNamespace(
            setup_month_plan=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("db down"))
        ),
        _current_plan=old_plan,
        _current_month="2026-02",
        _entered_this_month={"BTC", "ETH"},
        _nui_client=SimpleNamespace(log=lambda level, msg: nui_logs.append((level, msg))),
        _pg=None,
        _open_positions={},
        _bar_buffers={"BTC": deque(maxlen=480)},
        _update_subscriptions_for_plan=lambda plan: None,
    )

    module.AdaptiveTrendV11_NTStrategy._calibrate(
        strategy,
        pd.Timestamp("2026-03-01T00:00:00Z"),
    )

    assert strategy._current_plan is None
    assert strategy._entered_this_month == set()
    assert strategy._current_month == "2026-02"
    assert any("Calibration failed" in message for _, message in nui_logs)


def test_s6_failed_calibration_blocks_new_entry_processing():
    module = _load_module()
    entry_calls: list[tuple] = []
    strategy = SimpleNamespace(
        _sym_from_bar=lambda bar: "BTC",
        _bar_buffers={"BTC": deque(maxlen=480)},
        _current_month="2026-02",
        _current_plan=SimpleNamespace(regime_state="B"),
        _open_positions={},
        _nui_heartbeat=lambda: None,
        _process_entry=lambda *args: entry_calls.append(args),
        _process_exit=lambda *args: None,
        _load_all_history_for_calibration=lambda ts: _sample_history(),
        _load_mcap=lambda ts: pd.DataFrame(),
        _signal=SimpleNamespace(
            setup_month_plan=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("db down"))
        ),
        _entered_this_month={"BTC"},
        _nui_client=None,
        _pg=None,
        _update_subscriptions_for_plan=lambda plan: None,
    )
    strategy._calibrate = lambda ts: module.AdaptiveTrendV11_NTStrategy._calibrate(strategy, ts)
    bar = SimpleNamespace(
        ts_event=pd.Timestamp("2026-03-01T06:00:00Z").value,
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.0,
        volume=1_000.0,
    )

    module.AdaptiveTrendV11_NTStrategy.on_bar(strategy, bar)

    assert entry_calls == []
    assert strategy._current_plan is None
    assert strategy._entered_this_month == set()
