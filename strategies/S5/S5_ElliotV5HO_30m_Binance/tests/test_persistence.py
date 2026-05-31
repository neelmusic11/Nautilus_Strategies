"""Persistence round-trip for SL-11 ElliotV5HO_30m (HI-9).

Container restart mid-30m bar must not lose the 5-25 minutes of
accumulated 5m bars sitting inside ``Agg5to30``. Strategy implements
``on_save`` / ``on_load`` by piggybacking on
``PositionMetadataMixin._save_metadata_state`` and adding a per-symbol
Agg5to30 + bar_count snapshot under its own state key.

These tests exercise the pure (de)serialization helpers
``_save_aggregators_state`` / ``_load_aggregators_state`` so the
strategy's full lifecycle is not required.
"""
from __future__ import annotations


def _make_state(count: int, o: float, h: float, l: float, c: float, v: float,
                bar_count_30m: int = 0):
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.aggregation import Agg5to30
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import _SymState

    st = _SymState()
    st.agg = Agg5to30(count=count, open=o, high=h, low=l, close=c, volume=v)
    st.bar_count_30m = bar_count_30m
    return st


def test_save_aggregators_state_emits_payload_when_states_present():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        _save_aggregators_state,
    )

    states = {
        "BTC": _make_state(3, 100.0, 102.0, 99.5, 101.5, 5_000_000.0, bar_count_30m=7),
        "ETH": _make_state(0, 0.0, 0.0, 0.0, 0.0, 0.0),
    }
    out = _save_aggregators_state(states)
    # Single key under our namespace; bytes payload (JSON-encoded).
    assert "S5_AGG5TO30" in out
    assert isinstance(out["S5_AGG5TO30"], bytes)


def test_save_aggregators_state_empty_when_no_states():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        _save_aggregators_state,
    )

    assert _save_aggregators_state({}) == {}


def test_load_aggregators_state_restores_mid_window_aggregator():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        _save_aggregators_state,
        _load_aggregators_state,
    )

    src = {
        "BTC": _make_state(4, 100.0, 105.0, 98.0, 103.0, 2_000_000.0, bar_count_30m=12),
    }
    payload = _save_aggregators_state(src)

    dst = {"BTC": _make_state(0, 0.0, 0.0, 0.0, 0.0, 0.0)}
    restored = _load_aggregators_state(payload, dst)

    assert restored == 1
    assert dst["BTC"].agg.count == 4
    assert dst["BTC"].agg.open == 100.0
    assert dst["BTC"].agg.high == 105.0
    assert dst["BTC"].agg.low == 98.0
    assert dst["BTC"].agg.close == 103.0
    assert dst["BTC"].agg.volume == 2_000_000.0
    assert dst["BTC"].bar_count_30m == 12


def test_load_aggregators_state_no_payload_returns_zero():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        _load_aggregators_state,
    )

    dst = {"BTC": _make_state(0, 0.0, 0.0, 0.0, 0.0, 0.0)}
    assert _load_aggregators_state({}, dst) == 0
    assert dst["BTC"].agg.count == 0


def test_load_aggregators_state_skips_symbols_not_in_destination():
    """If the saved state contains a symbol the new container does NOT
    track (e.g. universe shrunk between restarts), drop it silently."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        _save_aggregators_state,
        _load_aggregators_state,
    )

    src = {
        "BTC": _make_state(3, 100.0, 101.0, 99.0, 100.5, 1.0),
        "DOGE": _make_state(2, 0.1, 0.11, 0.09, 0.105, 1_000.0),
    }
    payload = _save_aggregators_state(src)

    dst = {"BTC": _make_state(0, 0.0, 0.0, 0.0, 0.0, 0.0)}
    restored = _load_aggregators_state(payload, dst)

    assert restored == 1
    assert "DOGE" not in dst


def test_round_trip_preserves_completion_signal():
    """An aggregator at count==5 (one bar away from completion) must
    survive restart so the very next push still returns True."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        _save_aggregators_state,
        _load_aggregators_state,
    )

    src = {"BTC": _make_state(5, 100.0, 103.0, 99.0, 102.0, 10.0)}
    payload = _save_aggregators_state(src)

    dst = {"BTC": _make_state(0, 0.0, 0.0, 0.0, 0.0, 0.0)}
    _load_aggregators_state(payload, dst)

    completes = dst["BTC"].agg.push(102.0, 103.5, 101.5, 103.0, 2.0)
    assert completes is True
    assert dst["BTC"].agg.count == 6


def test_strategy_on_save_on_load_round_trip_restores_aggregators():
    """End-to-end: instantiate the strategy class, populate _states, call
    on_save, instantiate a fresh strategy, call on_load, verify the
    aggregator is back. Locks in the wiring of the helpers into the NT
    Strategy lifecycle hooks."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )

    src = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    src._states = {
        "BTC": _make_state(4, 50_000.0, 50_500.0, 49_800.0, 50_300.0, 1.2e7,
                           bar_count_30m=18),
    }
    src._position_metadata = {}
    payload = src.on_save()
    assert "S5_AGG5TO30" in payload

    dst = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    dst._states = {"BTC": _make_state(0, 0.0, 0.0, 0.0, 0.0, 0.0)}
    dst._position_metadata = {}
    dst._metadata_class = lambda: None  # PositionMetadataMixin compat
    dst.on_load(payload)

    assert dst._states["BTC"].agg.count == 4
    assert dst._states["BTC"].agg.open == 50_000.0
    assert dst._states["BTC"].agg.close == 50_300.0
    assert dst._states["BTC"].bar_count_30m == 18
