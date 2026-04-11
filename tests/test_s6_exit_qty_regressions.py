"""
Regression coverage for S6-001: live exits must use the actual filled entry
quantity instead of recomputing size from weight and current equity.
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


class FakeInstrument:
    def make_qty(self, value: float) -> float:
        return float(value)


def _load_module():
    return importlib.import_module(S6_MODULE)


def _make_logger():
    return SimpleNamespace(
        info=lambda *args, **kwargs: None,
        warning=lambda *args, **kwargs: None,
        error=lambda *args, **kwargs: None,
    )


def _make_entry_stub(dry_run: bool):
    return SimpleNamespace(
        _instrument_ids={"BTC": "btc-iid"},
        cache=SimpleNamespace(instrument=lambda iid: FakeInstrument()),
        _cfg=SimpleNamespace(dry_run=dry_run, nui_version="test"),
        _equity=1_000.0,
        _current_month="2026-03",
        _bar_buffers={"BTC": [{"close": 100.0}]},
        _open_positions={},
        _entered_this_month=set(),
        _pending_entries={},
        _pending_exits={},
        _nui_report_open=lambda *args, **kwargs: None,
        _pg=None,
        log=_make_logger(),
    )


def test_s6_dry_run_entry_persists_entry_qty():
    module = _load_module()
    strategy = _make_entry_stub(dry_run=True)

    module.AdaptiveTrendV11_NTStrategy._submit_entry(
        strategy,
        "BTC",
        "long",
        100.0,
        95.0,
        0.25,
        ("BTC", 0.02, 2.0, 20, 1.1),
        pd.Timestamp("2026-03-28T00:00:00Z"),
    )

    pos = strategy._open_positions["BTC"]
    assert isinstance(pos, module.OpenPosition)
    assert pos.entry_qty == 2.5


def test_s6_live_exit_uses_stored_entry_qty():
    module = _load_module()
    submitted_orders: list[object] = []
    strategy = _make_entry_stub(dry_run=False)
    strategy.order_factory = SimpleNamespace(
        market=lambda **kwargs: SimpleNamespace(client_order_id="coid-1", **kwargs)
    )
    strategy.submit_order = lambda order: submitted_orders.append(order)

    strategy._open_positions["BTC"] = module.OpenPosition(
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
        entry_qty=12.5,
    )

    module.AdaptiveTrendV11_NTStrategy._submit_exit(
        strategy,
        "BTC",
        105.0,
        pd.Timestamp("2026-03-28T06:00:00Z"),
        "atr_stop",
    )

    assert len(submitted_orders) == 1
    order = submitted_orders[0]
    assert order.order_side == module.OrderSide.SELL
    assert order.quantity == 12.5
    assert strategy._pending_exits["coid-1"] == "BTC"


def test_s6_live_exit_falls_back_to_weight_formula_when_entry_qty_missing():
    module = _load_module()
    submitted_orders: list[object] = []
    strategy = _make_entry_stub(dry_run=False)
    strategy.order_factory = SimpleNamespace(
        market=lambda **kwargs: SimpleNamespace(client_order_id="coid-2", **kwargs)
    )
    strategy.submit_order = lambda order: submitted_orders.append(order)

    strategy._open_positions["BTC"] = module.OpenPosition(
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
    )

    strategy._equity = 1_000.0
    module.AdaptiveTrendV11_NTStrategy._submit_exit(
        strategy,
        "BTC",
        100.0,
        pd.Timestamp("2026-03-28T06:00:00Z"),
        "atr_stop",
    )

    assert len(submitted_orders) == 1
    assert submitted_orders[0].quantity == 2.5
