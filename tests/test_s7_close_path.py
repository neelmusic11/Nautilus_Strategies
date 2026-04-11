"""
Regression tests for P1: S7 FundingCarryP1 close-path fixes.

These tests exercise the live strategy methods with a bare Strategy instance
and local stubs so the close path can be validated without a running exchange.
"""
from __future__ import annotations

import importlib
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pandas as pd


REPO_ROOT = Path(__file__).resolve().parents[2]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Live strategy module (Copy_ file) — originals are kept as backups.
S7_MODULE = "user_data.strategies.S7.S7_FundingCarryP1.Copy_FundingCarryP1"


@dataclass
class FakeOrder:
    client_order_id: str
    instrument_id: str
    order_side: object
    quantity: float
    price: float | None = None
    time_in_force: object | None = None
    post_only: bool | None = None
    is_open: bool = True


class FakeInstrument:
    def make_qty(self, value: float) -> float:
        return float(value)

    def make_price(self, value: float) -> float:
        return float(value)


class FakeOrderFactory:
    def __init__(self) -> None:
        self._counter = 0

    def _next_cid(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    def limit(self, **kwargs) -> FakeOrder:
        return FakeOrder(client_order_id=self._next_cid("limit"), **kwargs)

    def market(self, **kwargs) -> FakeOrder:
        return FakeOrder(client_order_id=self._next_cid("market"), **kwargs)


class FakeCache:
    def __init__(self, instruments: dict[str, FakeInstrument]) -> None:
        self._instruments = instruments

    def instrument(self, instrument_id: str):
        return self._instruments.get(str(instrument_id))

    def order(self, client_order_id: str):
        return None


def _load_module():
    return importlib.import_module(S7_MODULE)


def _make_logger():
    return SimpleNamespace(
        info=lambda *args, **kwargs: None,
        debug=lambda *args, **kwargs: None,
        warning=lambda *args, **kwargs: None,
        error=lambda *args, **kwargs: None,
    )


def _wire_strategy_properties(monkeypatch, module) -> None:
    monkeypatch.setattr(
        module.FundingRateArb_Cnc_P1,
        "log",
        property(lambda self: self._test_log),
    )
    monkeypatch.setattr(
        module.FundingRateArb_Cnc_P1,
        "cache",
        property(lambda self: self._test_cache),
    )
    monkeypatch.setattr(
        module.FundingRateArb_Cnc_P1,
        "order_factory",
        property(lambda self: self._test_order_factory),
    )
    monkeypatch.setattr(
        module.FundingRateArb_Cnc_P1,
        "config",
        property(lambda self: self._test_config),
    )


def _make_strategy(monkeypatch):
    module = _load_module()
    _wire_strategy_properties(monkeypatch, module)

    strategy = module.FundingRateArb_Cnc_P1.__new__(module.FundingRateArb_Cnc_P1)
    strategy._test_log = _make_logger()
    strategy._test_cache = FakeCache(
        {"spot-iid": FakeInstrument(), "fut-iid": FakeInstrument()}
    )
    strategy._test_order_factory = FakeOrderFactory()
    strategy._test_config = SimpleNamespace(
        notional_usdt=100.0,
        min_size=0.10,
        use_sizer=False,
        entry_threshold=1.0,
        both_directions=True,
        bar_hours=(0, 8, 16),
    )

    strategy._assets = {}
    strategy._iid_to_asset = {"fut-iid": ("BTC", "fut"), "spot-iid": ("BTC", "spot")}
    strategy._pending_entries = {}
    strategy._order_to_pending = {}
    strategy._pending_closes = {}
    strategy._close_order_to_sym = {}
    strategy._entry_times = {"BTC": "2026-01-01T00:00:00"}
    strategy._entry_prices = {"BTC": (50000.0, 50000.0)}
    strategy._nui_reports: list[dict] = []
    strategy._event_reports: list[dict] = []
    strategy._pg_reports: list[dict] = []
    strategy._nui = SimpleNamespace(
        report_closed_trade=lambda **kwargs: strategy._nui_reports.append(kwargs)
    )
    strategy._events = SimpleNamespace(
        trade_exit=lambda **kwargs: strategy._event_reports.append(kwargs)
    )
    strategy._pg = SimpleNamespace(
        log_trade_close=lambda **kwargs: strategy._pg_reports.append(kwargs)
    )
    strategy._submitted_orders: list[FakeOrder] = []
    strategy.submit_order = lambda order: strategy._submitted_orders.append(order)
    strategy.cancel_order = lambda order: None

    state = module.AssetState(symbol="BTC", spot_iid="spot-iid", fut_iid="fut-iid")
    state.pos_dir = 1
    state.entry_size = 1.0
    state.hold_bars = 5
    state.spot_close = 40000.0
    state.fut_close = 60000.0
    state.entry_fut_qty = 0.002
    state.entry_spot_qty = 0.003
    strategy._assets["BTC"] = state

    return module, strategy, state


def _make_fill_event(client_order_id: str, instrument_id: str, side_name: str, last_px: float, last_qty: float):
    return SimpleNamespace(
        client_order_id=client_order_id,
        instrument_id=instrument_id,
        order_side=SimpleNamespace(name=side_name),
        last_px=last_px,
        last_qty=last_qty,
    )


def _make_reject_event(client_order_id: str, reason: str = "rejected"):
    return SimpleNamespace(client_order_id=client_order_id, reason=reason)


def _make_pending_close():
    return SimpleNamespace(
        prev_pos_dir=1,
        prev_entry_size=1.0,
        prev_hold_bars=5,
        fut_client_id="fut-close-1",
        spot_client_id="spot-close-1",
        fut_filled=False,
        spot_filled=False,
        fut_fill_px=0.0,
        spot_fill_px=0.0,
        created_ts=time.monotonic(),
    )


def test_close_carry_preserves_state_and_tracks_pending_close(monkeypatch):
    module, strategy, state = _make_strategy(monkeypatch)

    strategy._close_carry("BTC", state, pd.Timestamp("2026-01-01T08:00:00", tz="UTC"))

    assert len(strategy._submitted_orders) == 2
    fut_order = next(order for order in strategy._submitted_orders if order.instrument_id == "fut-iid")
    spot_order = next(order for order in strategy._submitted_orders if order.instrument_id == "spot-iid")

    assert fut_order.quantity == 0.002
    assert spot_order.quantity == 0.003
    assert state.pos_dir == 1
    assert state.entry_size == 1.0
    assert state.hold_bars == 5
    assert "BTC" in strategy._pending_closes
    assert strategy._nui_reports == []
    assert strategy._event_reports == []
    assert strategy._pg_reports == []


def test_close_fill_waits_for_both_legs_before_finalizing(monkeypatch):
    module, strategy, state = _make_strategy(monkeypatch)

    pending = _make_pending_close()
    strategy._pending_closes["BTC"] = pending
    strategy._close_order_to_sym = {
        pending.fut_client_id: "BTC",
        pending.spot_client_id: "BTC",
    }

    strategy.on_order_filled(
        _make_fill_event(
            client_order_id=pending.fut_client_id,
            instrument_id="fut-iid",
            side_name="BUY",
            last_px=59950.0,
            last_qty=0.002,
        )
    )

    assert state.pos_dir == 1
    assert pending.fut_filled is True
    assert "BTC" in strategy._pending_closes
    assert strategy._nui_reports == []

    strategy.on_order_filled(
        _make_fill_event(
            client_order_id=pending.spot_client_id,
            instrument_id="spot-iid",
            side_name="SELL",
            last_px=39950.0,
            last_qty=0.003,
        )
    )

    assert state.pos_dir == 0
    assert state.entry_size == 0.0
    assert state.hold_bars == 0
    assert state.entry_fut_qty == 0.0
    assert state.entry_spot_qty == 0.0
    assert "BTC" not in strategy._pending_closes
    assert "BTC" not in strategy._entry_times
    assert "BTC" not in strategy._entry_prices
    assert len(strategy._nui_reports) == 1
    assert len(strategy._event_reports) == 1
    assert len(strategy._pg_reports) == 1


def test_close_rejection_submits_market_fallback_for_close_leg(monkeypatch):
    module, strategy, state = _make_strategy(monkeypatch)

    pending = _make_pending_close()
    strategy._pending_closes["BTC"] = pending
    strategy._close_order_to_sym = {pending.fut_client_id: "BTC"}

    strategy.on_order_rejected(_make_reject_event(client_order_id=pending.fut_client_id))

    assert len(strategy._submitted_orders) == 1
    fallback = strategy._submitted_orders[0]
    assert fallback.instrument_id == "fut-iid"
    assert fallback.quantity == 0.002
    assert fallback.order_side == module.OrderSide.BUY
    assert pending.fut_client_id == fallback.client_order_id
    assert fallback.client_order_id in strategy._close_order_to_sym
    assert pending.fut_client_id != "fut-close-1"


def test_stale_pending_close_timeout_submits_fallback_once(monkeypatch):
    _, strategy, state = _make_strategy(monkeypatch)

    pending = _make_pending_close()
    pending.fut_filled = True
    pending.created_ts = time.monotonic() - 601
    strategy._pending_closes["BTC"] = pending
    strategy._close_order_to_sym = {pending.spot_client_id: "BTC"}

    strategy._check_pending_close_timeouts()
    strategy._check_pending_close_timeouts()

    assert len(strategy._submitted_orders) == 1
    fallback = strategy._submitted_orders[0]
    assert fallback.instrument_id == "spot-iid"
    assert fallback.quantity == 0.003
    assert fallback.client_order_id == pending.spot_client_id
