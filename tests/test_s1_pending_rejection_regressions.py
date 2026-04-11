"""
Regression coverage for S1-002: the rejection handler should not rely on
`dict.pop(key, None)` for `dict[str, str]` pending-order maps, but it must keep
the same pending entry/exit cleanup behavior.
"""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[2]
S1_PY = ROOT / "user_data" / "strategies" / "S1" / "S1_VisionDonchian_Binance" / "VisionDonchianV1_NT.py"


def _load_module(name: str):
    spec = importlib.util.spec_from_file_location(name, S1_PY)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _strategy(module):
    strategy = SimpleNamespace()
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._pending_entry_context = {}
    strategy._pending_exit_reasons = {}
    strategy._open_positions = {}
    strategy._pop_pending_order_symbol = lambda oid: module.VisionDonchianV1_NTStrategy._pop_pending_order_symbol(
        strategy, oid,
    )
    return strategy


class _FakeRejected:
    def __init__(self, oid: str, reason: str = "rejected") -> None:
        self.client_order_id = SimpleNamespace(value=oid)
        self.reason = reason


class _FakeDenied:
    def __init__(self, oid: str, reason: str = "denied") -> None:
        self.client_order_id = SimpleNamespace(value=oid)
        self.reason = reason


class _FakeFilled:
    def __init__(self, oid: str, last_px: float = 101.0) -> None:
        self.client_order_id = SimpleNamespace(value=oid)
        self.last_px = last_px


class _FakeTimeEvent:
    def __init__(self, name: str) -> None:
        self.name = name


def test_s1_source_no_longer_uses_none_default_pop_chain():
    src = S1_PY.read_text()
    assert "self._pending_entries.pop(oid, None) or self._pending_exits.pop(oid, None)" not in src


def test_s1_source_uses_native_order_hooks_and_keeps_on_event_for_timer_only():
    src = S1_PY.read_text()
    assert "def on_order_filled" in src
    assert "def on_order_rejected" in src
    assert "def on_order_denied" in src
    match = re.search(r"def on_event\(.*?def on_stop", src, re.S)
    assert match is not None
    on_event_src = match.group(0)
    assert "OrderFilled" not in on_event_src
    assert "OrderRejected" not in on_event_src
    assert "OrderDenied" not in on_event_src


def test_s1_filled_entry_clears_pending_entry_via_native_hook():
    module = _load_module("s1_native_order_fill")

    strategy = _strategy(module)
    strategy._pending_entries["S1-ENTRY-BTC-1"] = "BTC"

    module.VisionDonchianV1_NTStrategy.on_order_filled(strategy, _FakeFilled("S1-ENTRY-BTC-1"))

    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}


def test_s1_rejected_entry_clears_pending_entry_context_without_touching_live_position(monkeypatch):
    module = _load_module("s1_pending_rejection_entry")

    strategy = _strategy(module)
    strategy._pending_entries["S1-ENTRY-BTC-1"] = "BTC"
    strategy._pending_entry_context["BTC"] = object()
    marker = object()
    strategy._open_positions["BTC"] = marker

    module.VisionDonchianV1_NTStrategy.on_order_rejected(strategy, _FakeRejected("S1-ENTRY-BTC-1"))

    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}
    assert "BTC" not in strategy._pending_entry_context
    assert strategy._open_positions["BTC"] is marker


def test_s1_rejected_exit_clears_pending_exit_reason_and_resets_exit_pending(monkeypatch):
    module = _load_module("s1_pending_rejection_exit")

    strategy = _strategy(module)
    strategy._pending_exits["S1-EXIT-BTC-1"] = "BTC"
    strategy._pending_exit_reasons["BTC"] = "donchian_mid_exit"
    marker = SimpleNamespace(exit_pending=True)
    strategy._open_positions["BTC"] = marker

    module.VisionDonchianV1_NTStrategy.on_order_denied(strategy, _FakeDenied("S1-EXIT-BTC-1"))

    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}
    assert strategy._pending_exit_reasons == {}
    assert strategy._open_positions["BTC"] is marker
    assert strategy._open_positions["BTC"].exit_pending is False


def test_s1_on_event_keeps_time_heartbeat_path(monkeypatch):
    module = _load_module("s1_native_time_event")
    monkeypatch.setattr(module, "TimeEvent", _FakeTimeEvent)

    calls = []
    strategy = _strategy(module)
    strategy._nui_heartbeat = lambda: calls.append("nui")
    monkeypatch.setattr(module, "heartbeat", lambda: calls.append("file"))

    module.VisionDonchianV1_NTStrategy.on_event(strategy, _FakeTimeEvent("s1_heartbeat"))

    assert calls == ["file", "nui"]
