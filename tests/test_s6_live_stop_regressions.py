"""
Regression coverage for S6-002: live fills must carry the planned initial stop
into the opened position instead of reopening with stop_level=0.0.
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


def test_s6_live_fill_uses_initial_stop_from_pending_entry():
    module = _load_module()
    strategy = SimpleNamespace(
        _pending_entries={"entry-coid": {"sym": "BTC", "initial_stop": 95.0}},
        _pending_exits={},
        _current_plan=SimpleNamespace(
            long_plan=[("BTC", 0.02, 2.0, 20, 1.1)],
            short_plan=[],
            regime_state="A",
        ),
        _current_month="2026-03",
        _bar_buffers={"BTC": [{"close": 100.0}]},
        _open_positions={},
        _entered_this_month=set(),
        _equity=1_000.0,
        _compute_entry_weight=lambda sym, direction: 0.25,
        _nui_report_open=lambda *args, **kwargs: None,
        _pg=None,
        _nui_client=None,
    )
    event = SimpleNamespace(
        client_order_id="entry-coid",
        last_px=100.0,
        last_qty=2.5,
        order_side=module.OrderSide.BUY,
        ts_event=pd.Timestamp("2026-03-28T00:00:00Z").value,
    )

    module.AdaptiveTrendV11_NTStrategy.on_order_filled(strategy, event)

    pos = strategy._open_positions["BTC"]
    assert pos.stop_level == 95.0
    assert pos.entry_qty == 2.5


def test_s6_live_fill_handles_legacy_pending_entry_payload():
    module = _load_module()
    strategy = SimpleNamespace(
        _pending_entries={"entry-coid": "BTC"},
        _pending_exits={},
        _current_plan=SimpleNamespace(
            long_plan=[("BTC", 0.02, 2.0, 20, 1.1)],
            short_plan=[],
            regime_state="A",
        ),
        _current_month="2026-03",
        _bar_buffers={"BTC": [{"close": 100.0}]},
        _open_positions={},
        _entered_this_month=set(),
        _equity=1_000.0,
        _compute_entry_weight=lambda sym, direction: 0.25,
        _nui_report_open=lambda *args, **kwargs: None,
        _pg=None,
        _nui_client=None,
    )
    event = SimpleNamespace(
        client_order_id="entry-coid",
        last_px=100.0,
        last_qty=2.5,
        order_side=module.OrderSide.BUY,
        ts_event=pd.Timestamp("2026-03-28T00:00:00Z").value,
    )

    module.AdaptiveTrendV11_NTStrategy.on_order_filled(strategy, event)

    pos = strategy._open_positions["BTC"]
    assert pos.stop_level == 0.0
    assert pos.entry_qty == 2.5
