from __future__ import annotations

import importlib.util
import json
import re
import sys
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest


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
        self.calls: list[dict] = []

    def poll(self, **kwargs) -> None:
        self.calls.append(kwargs)


def _instrument_id(symbol: str = "BTCUSDT-PERP"):
    return SimpleNamespace(symbol=SimpleNamespace(value=symbol))


def _strategy(module):
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(dry_run=False, initial_equity=4000.0, universe=("BTC", "ETH"))
    strategy.is_running = True
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._pending_entry_context = {}
    strategy._pending_exit_reasons = {}
    strategy._open_positions = {}
    strategy._bar_types = {"BTC": object()}
    strategy._close_buffers = {"BTC": deque([105.0])}
    strategy._peak_equity = 4000.0
    strategy._equity = 4000.0
    strategy._last_live_equity_snapshot = 4000.0
    strategy._submit_stop_order = lambda sym, stop: None
    strategy._regime_state = "B"
    strategy._btc_is_bull = True
    strategy._nui_client = _NUIClient()
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [],
        positions_open=lambda **kwargs: [],
        positions_open_count=lambda **kwargs: 0,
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


def test_s1_source_creates_live_position_state_on_position_opened_not_submit():
    src = S1_PY.read_text()
    match = re.search(r"def _enter_position\(.*?def _exit_position", src, re.S)
    assert match is not None
    enter_body = match.group(0)
    assert "self._open_positions[sym] = pos" not in enter_body
    assert "def on_position_opened" in src
    assert "def on_position_closed" in src


def test_s1_source_uses_nt_open_symbols_in_on_bar_not_local_position_dict():
    src = S1_PY.read_text()
    match = re.search(r"def on_bar\(.*?def _compute_donchian", src, re.S)
    assert match is not None
    on_bar_body = match.group(0)
    assert "if sym in self._open_positions:" not in on_bar_body
    assert "_current_open_position_symbols()" in on_bar_body


def test_s1_on_position_opened_promotes_pending_entry_context():
    module = _load_module("s1_nt_position_opened")
    strategy = _strategy(module)
    strategy._pending_entry_context["BTC"] = module.PendingEntryContext(
        entry_ts=pd.Timestamp("2026-01-01T00:00:00Z"),
        stop_fraction=0.2,
        leverage=2.0,
        size_usdt=500.0,
    )

    event = SimpleNamespace(
        instrument_id=_instrument_id(),
        avg_px_open=100.0,
        ts_opened=0,
    )

    module.VisionDonchianV1_NTStrategy.on_position_opened(strategy, event)

    position = strategy._open_positions["BTC"]
    assert position.entry_price == 100.0
    assert position.peak_price == 100.0
    assert position.stop_fraction == 0.2
    assert position.leverage == 2.0
    assert position.size_usdt == 500.0
    assert position.exit_pending is False
    assert "BTC" not in strategy._pending_entry_context


def test_s1_on_position_closed_clears_state_and_reports_close():
    module = _load_module("s1_nt_position_closed")
    strategy = _strategy(module)
    strategy._open_positions["BTC"] = module.OpenPosition(
        symbol="BTC",
        entry_price=100.0,
        entry_ts=pd.Timestamp("2026-01-01T00:00:00Z"),
        peak_price=110.0,
        stop_fraction=0.2,
        leverage=2.0,
        size_usdt=500.0,
        exit_pending=True,
    )
    strategy._pending_exit_reasons["BTC"] = "donchian_mid"
    close_calls = []
    strategy._nui_report_close = lambda sym, pos, pnl_pct, reason: close_calls.append(
        (sym, pos.entry_price, pnl_pct, reason),
    )

    event = SimpleNamespace(
        instrument_id=_instrument_id(),
        realized_return=0.12,
        realized_pnl=_Money(60.0),
    )

    module.VisionDonchianV1_NTStrategy.on_position_closed(strategy, event)

    assert "BTC" not in strategy._open_positions
    assert "BTC" not in strategy._pending_exit_reasons
    assert close_calls == [("BTC", 100.0, 12.0, "donchian_mid")]


def test_s1_current_equity_uses_strategy_scoped_cache_positions():
    module = _load_module("s1_nt_live_equity")
    strategy = _strategy(module)
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [
            SimpleNamespace(realized_pnl=_Money(100.0)),
            SimpleNamespace(realized_pnl=_Money(-25.0)),
        ],
        positions_open=lambda **kwargs: [
            SimpleNamespace(
                instrument_id=_instrument_id(),
                avg_px_open=100.0,
                unrealized_pnl=lambda price: _Money(40.0),
            ),
        ],
        positions_open_count=lambda **kwargs: 1,
        instrument=lambda instrument_id: SimpleNamespace(make_price=lambda value: value),
    )

    assert module.VisionDonchianV1_NTStrategy._current_equity(strategy) == 4115.0


def test_s1_current_equity_falls_back_to_last_nt_snapshot_not_mutable_equity():
    module = _load_module("s1_nt_live_equity_fallback")
    strategy = _strategy(module)
    strategy._equity = 9999.0
    strategy._last_live_equity_snapshot = 4321.0
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: (_ for _ in ()).throw(RuntimeError("cache down")),
        positions_open=lambda **kwargs: [],
        positions_open_count=lambda **kwargs: 0,
    )

    assert module.VisionDonchianV1_NTStrategy._current_equity(strategy) == 4321.0


def test_s1_current_open_position_symbols_uses_strategy_scoped_cache_positions():
    module = _load_module("s1_nt_open_symbols")
    strategy = _strategy(module)
    strategy._bar_types = {"BTC": object(), "ETH": object()}
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [],
        positions_open=lambda **kwargs: [
            SimpleNamespace(instrument_id=_instrument_id("BTCUSDT-PERP")),
            SimpleNamespace(instrument_id=_instrument_id("ETHUSDT-PERP")),
        ],
        positions_open_count=lambda **kwargs: 2,
    )

    assert module.VisionDonchianV1_NTStrategy._current_open_position_symbols(strategy) == {"BTC", "ETH"}


def test_s1_nui_heartbeat_uses_cache_position_count():
    module = _load_module("s1_nt_heartbeat_count")
    strategy = _strategy(module)
    strategy._open_positions["BTC"] = object()
    strategy._equity = 4010.0
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [],
        positions_open=lambda **kwargs: [],
        positions_open_count=lambda **kwargs: 3,
    )

    module.VisionDonchianV1_NTStrategy._nui_heartbeat(strategy)

    assert strategy._nui_client.calls[-1]["equity"] == 4000.0
    assert strategy._nui_client.calls[-1]["open_positions"] == 3


def test_s1_on_save_and_on_load_round_trip_auxiliary_live_state():
    module = _load_module("s1_nt_persistence_round_trip")
    strategy = _strategy(module)
    strategy._open_positions["BTC"] = module.OpenPosition(
        symbol="BTC",
        entry_price=100.0,
        entry_ts=pd.Timestamp("2026-01-01T00:00:00Z"),
        peak_price=110.0,
        stop_fraction=0.2,
        leverage=2.0,
        size_usdt=500.0,
        exit_pending=True,
    )
    strategy._pending_entry_context["ETH"] = module.PendingEntryContext(
        entry_ts=pd.Timestamp("2026-01-02T00:00:00Z"),
        stop_fraction=0.15,
        leverage=1.5,
        size_usdt=250.0,
    )
    strategy._pending_exit_reasons["BTC"] = "atr_trailing_stop"
    strategy._last_live_equity_snapshot = 4123.5

    state = module.VisionDonchianV1_NTStrategy.on_save(strategy)
    assert state["state_schema_version"] == b"2"

    restored = _strategy(module)
    module.VisionDonchianV1_NTStrategy.on_load(restored, state)

    restored_pos = restored._open_positions["BTC"]
    assert restored_pos.entry_price == 100.0
    assert restored_pos.peak_price == 110.0
    assert restored_pos.exit_pending is True
    assert restored._pending_entry_context["ETH"].size_usdt == 250.0
    assert restored._pending_exit_reasons == {"BTC": "atr_trailing_stop"}
    assert restored._last_live_equity_snapshot == 4123.5


def test_s1_on_load_ignores_symbols_outside_configured_universe():
    module = _load_module("s1_nt_persistence_allowlist")
    strategy = _strategy(module)
    state = {
        "open_positions": json.dumps(
            {
                "SOL": {
                    "symbol": "SOL",
                    "entry_price": 20.0,
                    "entry_ts": "2026-01-01T00:00:00Z",
                    "peak_price": 22.0,
                    "stop_fraction": 0.1,
                    "leverage": 1.0,
                    "size_usdt": 100.0,
                    "exit_pending": False,
                },
            },
        ).encode(),
        "pending_entry_context": json.dumps(
            {
                "SOL": {
                    "entry_ts": "2026-01-01T00:00:00Z",
                    "stop_fraction": 0.1,
                    "leverage": 1.0,
                    "size_usdt": 100.0,
                },
            },
        ).encode(),
        "pending_exit_reasons": json.dumps({"SOL": "atr_trailing_stop"}).encode(),
        "state_schema_version": b"2",
    }

    module.VisionDonchianV1_NTStrategy.on_load(strategy, state)

    assert strategy._open_positions == {}
    assert strategy._pending_entry_context == {}
    assert strategy._pending_exit_reasons == {}


def test_s1_on_load_rejects_unknown_persisted_keys():
    module = _load_module("s1_nt_persistence_unknown_keys")
    strategy = _strategy(module)
    state = {
        "state_schema_version": b"1",
        "unexpected_key": b"{}",
    }

    with pytest.raises(RuntimeError, match="unknown persisted keys"):
        module.VisionDonchianV1_NTStrategy.on_load(strategy, state)


def test_s1_on_load_rejects_missing_schema_version_for_non_empty_state():
    module = _load_module("s1_nt_persistence_missing_version")
    strategy = _strategy(module)
    state = {
        "open_positions": b"{}",
    }

    with pytest.raises(RuntimeError, match="missing state schema version"):
        module.VisionDonchianV1_NTStrategy.on_load(strategy, state)


def test_s1_on_load_rejects_unsupported_schema_version():
    module = _load_module("s1_nt_persistence_bad_version")
    strategy = _strategy(module)
    state = {
        "state_schema_version": b"999",
    }

    with pytest.raises(RuntimeError, match="unsupported state schema version"):
        module.VisionDonchianV1_NTStrategy.on_load(strategy, state)


def test_s1_reconcile_loaded_auxiliary_state_drops_symbols_not_open_in_nt():
    module = _load_module("s1_nt_reconcile_drop")
    strategy = _strategy(module)
    strategy._open_positions["BTC"] = module.OpenPosition(
        symbol="BTC",
        entry_price=100.0,
        entry_ts=pd.Timestamp("2026-01-01T00:00:00Z"),
        peak_price=110.0,
        stop_fraction=0.2,
        leverage=2.0,
        size_usdt=500.0,
        exit_pending=False,
    )
    strategy._open_positions["ETH"] = module.OpenPosition(
        symbol="ETH",
        entry_price=50.0,
        entry_ts=pd.Timestamp("2026-01-01T00:00:00Z"),
        peak_price=55.0,
        stop_fraction=0.1,
        leverage=1.5,
        size_usdt=250.0,
        exit_pending=True,
    )
    strategy._pending_exit_reasons = {"BTC": "atr_trailing_stop", "ETH": "donchian_mid"}
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [],
        positions_open=lambda **kwargs: [
            SimpleNamespace(instrument_id=_instrument_id("BTCUSDT-PERP")),
        ],
        positions_open_count=lambda **kwargs: 1,
    )

    module.VisionDonchianV1_NTStrategy._reconcile_loaded_auxiliary_state(strategy)

    assert set(strategy._open_positions) == {"BTC"}
    assert strategy._pending_exit_reasons == {"BTC": "atr_trailing_stop"}


def test_s1_reconcile_loaded_auxiliary_state_raises_if_nt_open_position_has_no_aux_state():
    module = _load_module("s1_nt_reconcile_missing_aux")
    strategy = _strategy(module)
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [],
        positions_open=lambda **kwargs: [
            SimpleNamespace(instrument_id=_instrument_id("BTCUSDT-PERP")),
        ],
        positions_open_count=lambda **kwargs: 1,
    )

    with pytest.raises(RuntimeError, match="missing auxiliary state"):
        module.VisionDonchianV1_NTStrategy._reconcile_loaded_auxiliary_state(strategy)


def test_s1_reconcile_loaded_auxiliary_state_promotes_pending_entry_when_nt_position_is_open():
    module = _load_module("s1_nt_reconcile_promote_pending_entry")
    strategy = _strategy(module)
    strategy._pending_entry_context["BTC"] = module.PendingEntryContext(
        entry_ts=pd.Timestamp("2026-01-01T00:00:00Z"),
        stop_fraction=0.2,
        leverage=2.0,
        size_usdt=500.0,
    )
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [],
        positions_open=lambda **kwargs: [
            SimpleNamespace(
                instrument_id=_instrument_id("BTCUSDT-PERP"),
                avg_px_open=101.0,
            ),
        ],
        positions_open_count=lambda **kwargs: 1,
    )

    module.VisionDonchianV1_NTStrategy._reconcile_loaded_auxiliary_state(strategy)

    restored_pos = strategy._open_positions["BTC"]
    assert restored_pos.entry_price == 101.0
    assert restored_pos.peak_price == 101.0
    assert restored_pos.stop_fraction == 0.2
    assert restored_pos.leverage == 2.0
    assert restored_pos.size_usdt == 500.0
    assert restored_pos.exit_pending is False
    assert strategy._pending_entry_context == {}


def test_s1_reconcile_loaded_auxiliary_state_raises_on_unresolved_pending_entry():
    module = _load_module("s1_nt_reconcile_unresolved_pending_entry")
    strategy = _strategy(module)
    strategy._pending_entry_context["BTC"] = module.PendingEntryContext(
        entry_ts=pd.Timestamp("2026-01-01T00:00:00Z"),
        stop_fraction=0.2,
        leverage=2.0,
        size_usdt=500.0,
    )

    with pytest.raises(RuntimeError, match="unresolved pending entry state"):
        module.VisionDonchianV1_NTStrategy._reconcile_loaded_auxiliary_state(strategy)


def test_s1_reconcile_loaded_auxiliary_state_raises_on_exit_pending_position():
    module = _load_module("s1_nt_reconcile_exit_pending")
    strategy = _strategy(module)
    strategy._open_positions["BTC"] = module.OpenPosition(
        symbol="BTC",
        entry_price=100.0,
        entry_ts=pd.Timestamp("2026-01-01T00:00:00Z"),
        peak_price=110.0,
        stop_fraction=0.2,
        leverage=2.0,
        size_usdt=500.0,
        exit_pending=True,
    )
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [],
        positions_open=lambda **kwargs: [
            SimpleNamespace(
                instrument_id=_instrument_id("BTCUSDT-PERP"),
                avg_px_open=100.0,
            ),
        ],
        positions_open_count=lambda **kwargs: 1,
    )

    with pytest.raises(RuntimeError, match="unresolved exit_pending state"):
        module.VisionDonchianV1_NTStrategy._reconcile_loaded_auxiliary_state(strategy)


# ── G7 portfolio cap + Phase 2 cache helper regressions ──────────────────────

def test_s1_g7_max_positions_config_field_exists_and_defaults_to_10():
    """max_open_trades config field present with correct default."""
    module = _load_module("s1_g7_config_field")
    cfg = module.VisionDonchianV1_NTConfig()
    assert hasattr(cfg, "max_open_trades")
    assert cfg.max_open_trades == 10


def test_s1_g7_max_positions_config_field_accepts_override():
    """max_open_trades can be overridden at construction."""
    module = _load_module("s1_g7_config_override")
    cfg = module.VisionDonchianV1_NTConfig(max_open_trades=5)
    assert cfg.max_open_trades == 5


def test_s1_current_open_position_count_method_exists():
    """Phase 2: _current_open_position_count helper must exist on the strategy class."""
    module = _load_module("s1_phase2_count_method")
    assert hasattr(module.VisionDonchianV1_NTStrategy, "_current_open_position_count")


def test_s1_current_open_position_count_returns_local_dict_size_in_backtest():
    """Phase 2: dry_run or is_running=False → returns len(_open_positions)."""
    module = _load_module("s1_phase2_count_backtest")
    strategy = _strategy(module)
    strategy.is_running = False   # backtest mode
    strategy._open_positions = {"BTC": object(), "ETH": object()}

    count = module.VisionDonchianV1_NTStrategy._current_open_position_count(strategy)
    assert count == 2


def test_s1_current_open_position_count_uses_nt_cache_in_live_mode():
    """Phase 2: is_running=True + not dry_run → queries cache.positions_open_count."""
    module = _load_module("s1_phase2_count_live")
    strategy = _strategy(module)
    strategy.is_running = True
    strategy._cfg = SimpleNamespace(dry_run=False, initial_equity=4000.0, universe=("BTC", "ETH"))
    strategy._open_positions = {"BTC": object()}   # 1 in local dict
    strategy.cache = SimpleNamespace(
        positions=lambda **kwargs: [],
        positions_open=lambda **kwargs: [],
        positions_open_count=lambda **kwargs: 7,   # NT reports 7
    )

    count = module.VisionDonchianV1_NTStrategy._current_open_position_count(strategy)
    assert count == 7   # NT cache wins over local dict


def test_s1_current_open_position_symbols_method_exists():
    """Phase 2: _current_open_position_symbols helper must exist on the strategy class."""
    module = _load_module("s1_phase2_symbols_method")
    assert hasattr(module.VisionDonchianV1_NTStrategy, "_current_open_position_symbols")


def test_s1_current_open_position_symbols_returns_local_dict_keys_in_backtest():
    """Phase 2: backtest mode → returns set(_open_positions.keys())."""
    module = _load_module("s1_phase2_symbols_backtest")
    strategy = _strategy(module)
    strategy.is_running = False
    strategy._open_positions = {"BTC": object(), "SOL": object()}

    syms = module.VisionDonchianV1_NTStrategy._current_open_position_symbols(strategy)
    assert syms == {"BTC", "SOL"}


def test_s1_g7_check_appears_before_g9_in_on_bar_source():
    """NT gate order: G9 volume gate must appear before max_open_trades capacity check in on_bar().

    NT gate stack: G1 → G9 → G2 → max_open_trades → entry.
    max_open_trades is the last check before order submission (not a signal filter).
    """
    src = S1_PY.read_text()
    match = re.search(r"def on_bar\(.*?def _compute_donchian", src, re.S)
    assert match is not None, "on_bar method not found"
    on_bar_body = match.group(0)
    g9_pos = on_bar_body.find("_passes_volume_gate")
    cap_pos = on_bar_body.find("_current_open_position_count()")
    assert g9_pos != -1, "G9 _passes_volume_gate check not found in on_bar"
    assert cap_pos != -1, "max_open_trades _current_open_position_count() check not found in on_bar"
    assert g9_pos < cap_pos, "G9 check must appear before max_open_trades capacity check in on_bar"
