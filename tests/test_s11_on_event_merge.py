"""
Regression tests for P5: S11 on_event merge.

The live bug is a duplicated `on_event` definition where the heartbeat handler
shadows the order-event handler. These tests pin both behaviors.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace


REPO_ROOT = Path(__file__).resolve().parents[2]

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

S11_MODULE = "user_data.strategies.S11.S11_ns4dca_Binance.Newstrategy4dcaCTL_NT"


def _load_module():
    return importlib.import_module(S11_MODULE)


def _make_strategy(module, nui_calls: list[str] | None = None):
    strategy = module.Newstrategy4dcaCTL_NTStrategy.__new__(module.Newstrategy4dcaCTL_NTStrategy)
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._open_positions = {}
    strategy._equity = 1000.0
    strategy._peak_equity = 1000.0
    strategy._bars_processed = 42
    strategy._btc_ema200_bull = True
    strategy._gc_counter = 0
    strategy._cfg = SimpleNamespace(max_open_trades=15)
    strategy._nui_heartbeat = lambda: (nui_calls.append("nui") if nui_calls is not None else None)
    return strategy


def test_s11_source_has_single_on_event_definition():
    source = (
        REPO_ROOT
        / "user_data"
        / "strategies"
        / "S11"
        / "S11_ns4dca_Binance"
        / "Newstrategy4dcaCTL_NT.py"
    ).read_text()

    assert source.count("def on_event(self, event) -> None:") == 1


def test_s11_on_event_preserves_order_fill_path(monkeypatch):
    module = _load_module()

    class FakeOrderFilled:
        def __init__(self, client_order_id: str, last_px: float, last_qty: float) -> None:
            self.client_order_id = SimpleNamespace(value=client_order_id)
            self.last_px = last_px
            self.last_qty = last_qty

    monkeypatch.setattr(module, "OrderFilled", FakeOrderFilled)
    monkeypatch.setattr(module, "OrderRejected", type("FakeOrderRejected", (), {}))
    monkeypatch.setattr(module, "OrderDenied", type("FakeOrderDenied", (), {}))
    monkeypatch.setattr(module.log, "info", lambda *args, **kwargs: None)
    monkeypatch.setattr(module.log, "warning", lambda *args, **kwargs: None)

    strategy = _make_strategy(module)
    strategy._pending_entries["entry-1"] = "BTC"

    strategy.on_event(FakeOrderFilled("entry-1", 101.5, 2.0))

    assert "entry-1" not in strategy._pending_entries
    assert "BTC" in strategy._open_positions
    position = strategy._open_positions["BTC"]
    assert position.entry_price == 101.5
    assert position.size_usdt == 203.0


def test_s11_on_event_preserves_heartbeat_path(monkeypatch):
    module = _load_module()

    class FakeTimeEvent:
        def __init__(self, name: str) -> None:
            self.name = name

    nui_calls: list[str] = []
    heartbeat_calls: list[str] = []

    monkeypatch.setattr(module, "TimeEvent", FakeTimeEvent)
    monkeypatch.setattr(module, "heartbeat", lambda: heartbeat_calls.append("heartbeat"))
    monkeypatch.setattr(module.log, "info", lambda *args, **kwargs: None)

    strategy = _make_strategy(module, nui_calls=nui_calls)
    strategy.on_event(FakeTimeEvent("ns4dca_heartbeat"))

    assert heartbeat_calls == ["heartbeat"]
    assert nui_calls == ["nui"]
