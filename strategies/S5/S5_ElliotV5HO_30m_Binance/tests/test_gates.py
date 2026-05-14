"""Tests for SL-11 G1 / G9 / RC1 port-level gates (G3.T4).

These mirror SLBT ElliotV5HO_30m_NT.py:696-710 line-for-line. Each gate
defaults to True (don't block) when its state hasn't warmed up yet.
"""
from collections import deque

import pytest


def _build_gate_strategy(**cfg_overrides):
    """Minimal strategy instance for gate testing (no NT engine)."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
        _SymState,
    )

    cfg = ElliotV5HO_30m_NTConfig(
        strategy_id="S5-gates", universe=("BTC",),
        **cfg_overrides,
    )
    s = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    s.cfg = cfg
    s._btc_sma_buf = deque(maxlen=cfg.btc_sma_bars)
    s._btc_sma = None
    s._first_bar_ts = {}
    return s, _SymState


# ─── G1 BTC regime ────────────────────────────────────────────────────────────


def test_g1_returns_true_when_btc_sma_not_yet_initialised():
    s, _ = _build_gate_strategy()
    assert s._g1_ok() is True


def test_g1_returns_true_when_last_btc_close_above_sma():
    s, _ = _build_gate_strategy()
    # Manually populate state: SMA = 100, last close = 105.
    s._btc_sma_buf.extend([100.0] * 4800)
    s._btc_sma_buf.append(105.0)   # latest entry; deque drops one from front
    s._btc_sma = 100.0
    assert s._g1_ok() is True


def test_g1_returns_false_when_last_btc_close_below_sma():
    s, _ = _build_gate_strategy()
    s._btc_sma_buf.extend([100.0] * 4800)
    s._btc_sma_buf.append(95.0)
    s._btc_sma = 100.0
    assert s._g1_ok() is False


# ─── G9 notional volume ───────────────────────────────────────────────────────


def test_g9_returns_true_when_buf_below_48_samples():
    s, _SymState = _build_gate_strategy()
    st = _SymState()
    # Only 30 samples — gate should pass (warmup leniency).
    st.quote_vol_buf.extend([1e9] * 30)
    assert s._g9_ok(st) is True


def test_g9_returns_true_when_projection_meets_threshold():
    s, _SymState = _build_gate_strategy(min_daily_notional_usdt=1_000_000.0)
    st = _SymState()
    # 48 samples of 100k notional -> sum=4.8M -> projection = 4.8M/(48/48) = 4.8M
    st.quote_vol_buf.extend([100_000.0] * 48)
    assert s._g9_ok(st) is True


def test_g9_returns_false_when_projection_below_threshold():
    s, _SymState = _build_gate_strategy(min_daily_notional_usdt=1_000_000.0)
    st = _SymState()
    # 48 samples of 10k notional -> sum=480k -> projection = 480k -> fail.
    st.quote_vol_buf.extend([10_000.0] * 48)
    assert s._g9_ok(st) is False


# ─── RC1 listing age ──────────────────────────────────────────────────────────


def test_rc1_returns_true_when_first_bar_ts_not_recorded():
    s, _ = _build_gate_strategy()
    # No first bar recorded yet -> default-allow.
    assert s._rc1_ok("UNSEEN", ts_event_ns=10**18) is True


def test_rc1_returns_true_when_history_exceeds_min_months():
    s, _ = _build_gate_strategy(min_history_months=6)
    first = 1_000_000_000_000_000_000   # arbitrary baseline
    s._first_bar_ts["BTC"] = first
    six_months_ns = 6 * 30 * 86400 * 1_000_000_000
    assert s._rc1_ok("BTC", ts_event_ns=first + six_months_ns) is True
    assert s._rc1_ok("BTC", ts_event_ns=first + six_months_ns + 1) is True


def test_rc1_returns_false_when_history_below_min_months():
    s, _ = _build_gate_strategy(min_history_months=6)
    first = 1_000_000_000_000_000_000
    s._first_bar_ts["NEWPAIR"] = first
    one_day_ns = 86400 * 1_000_000_000
    assert s._rc1_ok("NEWPAIR", ts_event_ns=first + one_day_ns) is False


def test_rc1_returns_true_when_ts_event_ns_is_zero():
    """Defensive: callers that don't have a real bar_ts_ns (preload, tests)
    pass 0 and the gate should default to True."""
    s, _ = _build_gate_strategy(min_history_months=6)
    s._first_bar_ts["BTC"] = 1_000_000_000_000_000_000
    assert s._rc1_ok("BTC", ts_event_ns=0) is True
