"""
Regression coverage for S6-004: startup must recover already-open live
positions so restart does not lose in-memory state and re-enter blindly.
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


def _make_startup_stub(module, *, universe: tuple[str, ...], cache_positions: list[object], plan) -> SimpleNamespace:
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(
        universe=universe,
        venue="binance",
        timeframe="6h",
        initial_equity=2_500.0,
        dry_run=False,
        nui_heartbeat_interval_m=3,
    )
    strategy.id = "S6-TEST"
    strategy.cache = SimpleNamespace(
        positions_open=lambda **kwargs: list(cache_positions),
    )
    strategy._bar_buffers = {}
    strategy._open_positions = {}
    strategy._current_month = ""
    strategy._current_plan = None
    strategy._entered_this_month = set()
    strategy._last_exit = {}
    strategy._equity = 2_500.0
    strategy._peak_equity = 2_500.0
    strategy._halted = False
    strategy._bar_types = {}
    strategy._instrument_ids = {}
    strategy._signal = SimpleNamespace(_funding_data={})
    strategy._nui_client = None
    strategy._nui_sdk = None
    strategy._redis_pub = None
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._pg = None
    strategy.subscribe_bars = lambda bar_type: None
    strategy.clock = SimpleNamespace(set_timer=lambda **kwargs: None)
    strategy._init_nui = lambda: None
    strategy._init_pg = lambda: None
    strategy._nui_heartbeat = lambda: None

    def _load_historical_data() -> None:
        for sym in universe:
            buf = strategy._bar_buffers[sym]
            buf.append(
                {
                    "ts": pd.Timestamp("2026-03-28T00:00:00Z"),
                    "open": 100.0,
                    "high": 101.0,
                    "low": 99.0,
                    "close": 100.0,
                    "volume": 1_000.0,
                }
            )

    def _calibrate(now: pd.Timestamp) -> None:
        strategy._current_plan = plan
        strategy._current_month = now.strftime("%Y-%m")
        strategy._entered_this_month = set()

    strategy._load_historical_data = _load_historical_data
    strategy._calibrate = _calibrate
    return strategy


def test_s6_on_start_recovers_long_position_from_cache():
    module = _load_module()
    btc_position = SimpleNamespace(
        instrument_id=module.InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        signed_qty=2.5,
        avg_px_open=100.0,
        ts_opened=pd.Timestamp("2026-03-20T00:00:00Z").value,
    )
    strategy = _make_startup_stub(
        module,
        universe=("BTC",),
        cache_positions=[btc_position],
        plan=SimpleNamespace(
            long_plan=[("BTC", 0.02, 2.0, 20, 1.1)],
            short_plan=[],
            regime_state="A",
        ),
    )

    module.AdaptiveTrendV11_NTStrategy.on_start(strategy)

    pos = strategy._open_positions["BTC"]
    assert pos.direction == "long"
    assert pos.entry_qty == 2.5
    assert pos.entry_price == 100.0
    assert pos.alpha == 2.0
    assert pos.stop_level == 100.0
    assert pos.bar_buffer == list(strategy._bar_buffers["BTC"])
    assert "BTC" in strategy._entered_this_month


def test_s6_on_start_recovery_uses_safe_fallbacks_when_plan_entry_missing():
    module = _load_module()
    eth_position = SimpleNamespace(
        instrument_id=module.InstrumentId.from_str("ETHUSDT-PERP.BINANCE"),
        signed_qty=-3.0,
        avg_px_open=50.0,
        ts_opened=pd.Timestamp("2026-03-20T00:00:00Z").value,
    )
    strategy = _make_startup_stub(
        module,
        universe=("ETH",),
        cache_positions=[eth_position],
        plan=SimpleNamespace(long_plan=[], short_plan=[], regime_state="A"),
    )

    module.AdaptiveTrendV11_NTStrategy.on_start(strategy)

    pos = strategy._open_positions["ETH"]
    assert pos.direction == "short"
    assert pos.entry_qty == 3.0
    assert pos.entry_price == 50.0
    assert pos.alpha == module.ALPHA_FLOOR
    assert pos.stop_level == 50.0
    assert pos.bar_buffer == list(strategy._bar_buffers["ETH"])
    assert "ETH" in strategy._entered_this_month
