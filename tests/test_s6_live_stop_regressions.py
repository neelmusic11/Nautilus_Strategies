"""
Regression coverage for S6-002: live fills must preserve the planned initial
stop in the position metadata instead of replacing it with ``0.0``.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import LiquiditySide, OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientOrderId,
    InstrumentId,
    PositionId,
    StrategyId,
    TradeId,
    TraderId,
    VenueOrderId,
)
from nautilus_trader.model.objects import Currency, Money, Price, Quantity


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

S6_MODULE = "strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT"


def _load_module():
    return importlib.import_module(S6_MODULE)


def _filled_event() -> OrderFilled:
    currency = Currency.from_str("USDT")
    timestamp = pd.Timestamp("2026-03-28T00:00:00Z").value
    return OrderFilled(
        trader_id=TraderId("TRADER-001"),
        strategy_id=StrategyId("S6-001"),
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        client_order_id=ClientOrderId("entry-coid"),
        venue_order_id=VenueOrderId("123"),
        account_id=AccountId("BINANCE-001"),
        trade_id=TradeId("trade-1"),
        position_id=PositionId("ATV11-BTC-1-LONG"),
        order_side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        last_qty=Quantity.from_str("2.5"),
        last_px=Price.from_str("100.0"),
        currency=currency,
        commission=Money(0, currency),
        liquidity_side=LiquiditySide.TAKER,
        event_id=UUID4(),
        ts_event=timestamp,
        ts_init=timestamp,
    )


def _exercise_live_entry_fill(monkeypatch, module, pending_entry, metadata):
    event = _filled_event()
    order = SimpleNamespace(
        status=OrderStatus.FILLED,
        avg_px=event.last_px,
        filled_qty=event.last_qty,
    )
    strategy = module.AdaptiveTrendV11_NTStrategy.__new__(
        module.AdaptiveTrendV11_NTStrategy,
    )
    strategy._pending_entries = {"entry-coid": pending_entry}
    strategy._pending_exits = {}
    strategy._entered_this_month = set()
    strategy._order_log = SimpleNamespace(log_event=lambda *_args, **_kwargs: None)
    strategy._nui_client = None
    strategy._test_cache = SimpleNamespace(order=lambda _client_order_id: order)
    strategy.get_metadata = lambda _position_id: metadata
    reports = []
    strategy._nui_report_open = lambda *args, **kwargs: reports.append((args, kwargs))

    monkeypatch.setattr(
        module.AdaptiveTrendV11_NTStrategy,
        "cache",
        property(lambda self: self._test_cache),
    )
    monkeypatch.setattr(
        module._fill_handlers,
        "handle_entry_fill",
        lambda *_args, **_kwargs: None,
    )

    module.AdaptiveTrendV11_NTStrategy.on_order_filled(strategy, event)
    return strategy, reports


def test_s6_live_fill_preserves_initial_stop_in_metadata(monkeypatch):
    module = _load_module()
    metadata = module._S6EntryMetadata(
        symbol="BTC",
        direction="long",
        stop_level=95.0,
    )

    strategy, reports = _exercise_live_entry_fill(
        monkeypatch,
        module,
        {"sym": "BTC", "initial_stop": 95.0},
        metadata,
    )

    assert metadata.stop_level == 95.0
    assert metadata.entry_qty == 2.5
    assert strategy._pending_entries == {}
    assert strategy._entered_this_month == {"BTC"}
    assert reports[0][0][1] is metadata


def test_s6_live_fill_handles_legacy_pending_entry_without_fabricating_metadata(monkeypatch):
    module = _load_module()

    strategy, reports = _exercise_live_entry_fill(
        monkeypatch,
        module,
        "BTC",
        None,
    )

    assert strategy._pending_entries == {}
    assert strategy._entered_this_month == {"BTC"}
    assert reports[0][0][:2] == ("BTC", None)
