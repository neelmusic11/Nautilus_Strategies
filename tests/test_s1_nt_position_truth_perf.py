from __future__ import annotations

import importlib.util
import sys
import time
from collections import deque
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


class _Money:
    def __init__(self, value: float) -> None:
        self._value = value

    def as_double(self) -> float:
        return self._value


class _NUIClient:
    def __init__(self) -> None:
        self.calls = 0

    def poll(self, **kwargs) -> None:
        self.calls += 1


class _Filled:
    def __init__(self, oid: str, last_px: float = 101.0) -> None:
        self.client_order_id = SimpleNamespace(value=oid)
        self.last_px = last_px


class _Denied:
    def __init__(self, oid: str, reason: str = "denied") -> None:
        self.client_order_id = SimpleNamespace(value=oid)
        self.reason = reason


def _instrument_id(symbol: str = "BTCUSDT-PERP"):
    return SimpleNamespace(symbol=SimpleNamespace(value=symbol))


def _strategy(module):
    open_positions = [
        SimpleNamespace(
            instrument_id=_instrument_id(),
            avg_px_open=100.0,
            unrealized_pnl=lambda price, idx=idx: _Money(5.0 + idx),
        )
        for idx in range(25)
    ]

    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(dry_run=False, initial_equity=4000.0)
    strategy._bar_types = {"BTC": object()}
    strategy._close_buffers = {"BTC": deque([105.0])}
    strategy._open_positions = {}
    strategy._equity = 4000.0
    strategy._last_live_equity_snapshot = 4000.0
    strategy._regime_state = "B"
    strategy._btc_is_bull = True
    strategy._nui_client = _NUIClient()
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [
            SimpleNamespace(realized_pnl=_Money(float(idx)))
            for idx in range(50)
        ],
        positions_open=lambda **kwargs: open_positions,
        positions_open_count=lambda **kwargs: len(open_positions),
    )
    strategy.instrument = lambda instrument_id: SimpleNamespace(make_price=lambda value: value)
    strategy._sym_from_instrument_id = lambda instrument_id: module.VisionDonchianV1_NTStrategy._sym_from_instrument_id(
        strategy, instrument_id,
    )
    strategy._current_equity = lambda: module.VisionDonchianV1_NTStrategy._current_equity(strategy)
    strategy._current_open_position_symbols = (
        lambda: module.VisionDonchianV1_NTStrategy._current_open_position_symbols(strategy)
    )
    strategy._current_open_position_count = (
        lambda: module.VisionDonchianV1_NTStrategy._current_open_position_count(strategy)
    )
    return strategy


def _order_strategy(module):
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


def test_s1_live_equity_and_heartbeat_path_is_fast_enough():
    module = _load_module("s1_nt_position_truth_perf")
    strategy = _strategy(module)

    started = time.perf_counter()
    for _ in range(250):
        module.VisionDonchianV1_NTStrategy._current_equity(strategy)
        module.VisionDonchianV1_NTStrategy._nui_heartbeat(strategy)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.25
    assert strategy._nui_client.calls == 250


def test_s1_native_order_hooks_are_fast_enough():
    module = _load_module("s1_nt_order_hook_perf")
    strategy = _order_strategy(module)

    started = time.perf_counter()
    for idx in range(250):
        entry_oid = f"S1-ENTRY-BTC-{idx}"
        exit_oid = f"S1-EXIT-BTC-{idx}"
        strategy._pending_entries[entry_oid] = "BTC"
        strategy._pending_exits[exit_oid] = "BTC"
        strategy._pending_exit_reasons["BTC"] = "donchian_mid_exit"
        strategy._open_positions["BTC"] = SimpleNamespace(exit_pending=True)
        module.VisionDonchianV1_NTStrategy.on_order_filled(strategy, _Filled(entry_oid))
        module.VisionDonchianV1_NTStrategy.on_order_denied(strategy, _Denied(exit_oid))
    elapsed = time.perf_counter() - started

    assert elapsed < 0.1
