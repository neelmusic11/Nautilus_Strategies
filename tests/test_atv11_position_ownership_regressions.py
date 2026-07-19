"""
Regression coverage for AT-V11 live position ownership.

The live strategy must scope NT cache lookups to its own StrategyId, mint
restart-safe HEDGING PositionIds, and preserve live metadata symbols across
state restores.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
STRATEGY_PATH = (
    ROOT
    / "strategies"
    / "S6"
    / "S6_AdaptiveTrend_V11_HO_Binance"
    / "AdaptiveTrendV11_NT.py"
)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_module():
    spec = importlib.util.spec_from_file_location("atv11_position_ownership", STRATEGY_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_atv11_position_id_cache_resolution_is_strategy_scoped():
    module = _load_module()
    calls: list[dict] = []

    iid = module.InstrumentId.from_str("BTCUSDT-PERP.BINANCE")

    def positions_open(**kwargs):
        calls.append(kwargs)
        if kwargs.get("strategy_id") != "AT-V11-TEST":
            return [SimpleNamespace(id=SimpleNamespace(value="OTHER-BTC-1-LONG"))]
        return [
            SimpleNamespace(id=SimpleNamespace(value="ATV11-BTC-1700000000123-LONG")),
        ]

    strategy = SimpleNamespace(
        id="AT-V11-TEST",
        cache=SimpleNamespace(positions_open=positions_open),
        _pg=None,
        _cfg=SimpleNamespace(nui_strategy_id="at_v11_ho_binance_nt"),
    )

    pid = module.AdaptiveTrendV11_NTStrategy._resolve_position_id_from_cache(
        strategy,
        iid,
        "long",
    )

    assert calls == [{
        "strategy_id": "AT-V11-TEST",
        "instrument_id": iid,
    }]
    assert pid == "ATV11-BTC-1700000000123-LONG"


def test_atv11_next_position_id_uses_time_backed_restart_safe_sequence(monkeypatch):
    module = _load_module()
    monkeypatch.setattr(module._time, "time_ns", lambda: 1_700_000_000_123_456_789)
    strategy = SimpleNamespace(_pid_sequence=0)

    first = module.AdaptiveTrendV11_NTStrategy._next_hedging_position_id(
        strategy,
        "BTC",
        "long",
    )
    second = module.AdaptiveTrendV11_NTStrategy._next_hedging_position_id(
        strategy,
        "BTC",
        "long",
    )

    assert str(first) == "ATV11-BTC-1700000000123-LONG"
    assert str(second) == "ATV11-BTC-1700000000124-LONG"
    assert strategy._pid_sequence == 1_700_000_000_124


def test_atv11_on_load_restores_symbol_metadata_without_legacy_open_positions():
    module = _load_module()
    strategy = SimpleNamespace(
        _pid_sequence=0,
        _entered_this_month=set(),
        _open_positions={},
        _position_metadata={},
        _cfg=SimpleNamespace(universe=("BTC",)),
        _PERSISTED_KEYS=module.AdaptiveTrendV11_NTStrategy._PERSISTED_KEYS,
    )
    strategy._metadata_class = lambda: module._S6EntryMetadata
    strategy._pos_meta = module.PositionMetadataService(strategy, module._S6EntryMetadata)
    strategy._position_metadata = strategy._pos_meta._position_metadata
    strategy._load_metadata_state = module.PositionMetadataForwarder._load_metadata_state.__get__(
        strategy,
        type(strategy),
    )
    payload = {
        "ATV11-BTC-1700000000123-LONG": {
            "symbol": "BTC",
            "direction": "long",
            "entry_price": 100.0,
            "entry_time": "2026-05-06T00:00:00+00:00",
        }
    }
    state = {
        "state_schema_version": b"2",
        "pid_sequence": b"1700000000123",
        "position_metadata": json.dumps(payload).encode("utf-8"),
    }

    module.AdaptiveTrendV11_NTStrategy.on_load(strategy, state)

    meta = strategy._position_metadata["ATV11-BTC-1700000000123-LONG"]
    assert meta.symbol == "BTC"
    assert meta.direction == "long"
    assert strategy._pid_sequence == 1_700_000_000_123
