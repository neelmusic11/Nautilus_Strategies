"""Behavioural tests for the V1.2 F1 short-trend EMA warmup (no-trades fix).

Root cause being fixed: `_pair_ema` is updated live-only in `on_bar`; the alt
close-buffer deque (maxlen = max(donchian_n, short_donchian_n)+100 = 1300) is
shallower than the F1 gate requirement (short_pair_sma_bars//2 = 2400), so the
EMA cannot be reconstructed from the buffer after a restart and the short leg is
blacked out for ~100 days of live uptime. `_seed_pair_ema` counts every
preloaded bar (the deque-independent `_pair_ema_count`) and warms the EMA at
startup.

These tests exercise the REAL strategy method via `object.__new__` (no NT
TradingNode required) and pin its output to NT-core's own EMA, matching the
house oracle pattern in strategies/shared/tests/test_custom_indicators.py.
"""
from types import SimpleNamespace

import pytest

pytest.importorskip("nautilus_trader")

from VisionDonchianV1_2_NT import VisionDonchianV1_2_NTStrategy  # noqa: E402


# The real method, unbound. The NT base is an extension type that can't be
# `object.__new__`-ed, so we invoke the real function bytecode against a
# duck-typed stub holding only the state `_seed_pair_ema` touches.
_seed_pair_ema = VisionDonchianV1_2_NTStrategy._seed_pair_ema


def _bare(short_pair_sma_bars=4800, gate=True):
    s = SimpleNamespace(
        _cfg=SimpleNamespace(
            short_pair_sma_bars=short_pair_sma_bars,
            short_pair_sma_gate=gate,
        ),
        _pair_ema={},
        _pair_ema_count={},
    )
    return s


def test_seed_matches_nt_core_ema_oracle():
    """The seeded EMA equals NT-core's ExponentialMovingAverage bar-for-bar."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    n = 200
    closes = [100.0 + (i % 17) * 0.3 - (i % 5) * 0.2 for i in range(1000)]

    oracle = ExponentialMovingAverage(n)
    for c in closes:
        oracle.update_raw(c)

    s = _bare(short_pair_sma_bars=n)
    _seed_pair_ema(s, "ADA", closes)

    assert s._pair_ema_count["ADA"] == len(closes)
    assert s._pair_ema["ADA"] == pytest.approx(oracle.value, rel=1e-9)


def test_seed_unblocks_f1_gate_warmup_threshold():
    """After seeding a full preload, count >= short_pair_sma_bars//2, so the F1
    gate (`ema_cnt >= min_warmup`) passes immediately — no ~100d short blackout."""
    n = 4800
    s = _bare(short_pair_sma_bars=n)
    # ~ preload depth = regime_atr_hist_bars + regime_atr_bars + 200
    closes = [50.0 + i * 0.01 for i in range(8760 + 168 + 200)]
    _seed_pair_ema(s, "XRP", closes)
    assert s._pair_ema_count["XRP"] >= n // 2


def test_seed_equals_incremental_on_bar_recurrence():
    """Seeding is byte-identical to feeding the same closes one-by-one through
    the on_bar recurrence (cnt==0 -> ema=c; else alpha*c + (1-alpha)*ema)."""
    n = 4800
    closes = [3.0 + (i % 11) * 0.05 for i in range(2600)]

    alpha = 2.0 / (n + 1)
    ema = None
    cnt = 0
    for c in closes:
        ema = c if cnt == 0 else alpha * c + (1 - alpha) * ema
        cnt += 1

    s = _bare(short_pair_sma_bars=n)
    _seed_pair_ema(s, "LTC", closes)

    assert s._pair_ema_count["LTC"] == cnt
    # identical float ops in identical order -> exact equality
    assert s._pair_ema["LTC"] == ema


def test_seed_empty_is_noop():
    s = _bare()
    _seed_pair_ema(s, "DOGE", [])
    assert "DOGE" not in s._pair_ema
    assert "DOGE" not in s._pair_ema_count
