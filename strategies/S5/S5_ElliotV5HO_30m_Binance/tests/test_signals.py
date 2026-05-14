"""Tests for SL-11 pure signal helpers (core/signals.py)."""
from collections import deque

import pytest


# ─── dynamic_offset ───────────────────────────────────────────────────────────


def test_dynamic_offset_returns_base_when_atr_unset():
    """If ATR isn't ready (atr_val <= 0 or atr_prev_close is None), fall back
    to the base low_offset. Matches SLBT ElliotV5HO_30m_NT.py:569-570."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import dynamic_offset

    out = dynamic_offset(
        atr_val=0.0,
        atr_prev_close=100.0,
        atr_pct_buf=deque(),
        low_offset=0.978,
        vol_k=0.02,
    )
    assert out == 0.978


def test_dynamic_offset_returns_base_when_buf_below_warmup():
    """Need at least 10 atr_pct samples for the SMA to be meaningful
    (SLBT:573)."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import dynamic_offset

    out = dynamic_offset(
        atr_val=1.5,
        atr_prev_close=100.0,
        atr_pct_buf=deque([0.01, 0.012, 0.011]),
        low_offset=0.978,
        vol_k=0.02,
    )
    assert out == 0.978


def test_dynamic_offset_clips_vol_ratio_to_2_when_volatility_spikes():
    """When current ATR% is >> recent average, vol_ratio caps at 2.0.
    low_offset_dyn = clip(0.978 - 0.02 * (2.0 - 1.0), 0.90, 0.99) = 0.958."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import dynamic_offset

    buf = deque([0.005] * 10)
    out = dynamic_offset(
        atr_val=5.0,
        atr_prev_close=100.0,
        atr_pct_buf=buf,
        low_offset=0.978,
        vol_k=0.02,
    )
    assert out == pytest.approx(0.958, rel=1e-9)


def test_dynamic_offset_clips_vol_ratio_to_half_when_volatility_collapses():
    """vol_ratio floor at 0.5 -> low_offset_dyn = 0.978 - 0.02*(0.5-1) = 0.988."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import dynamic_offset

    buf = deque([0.05] * 10)
    out = dynamic_offset(
        atr_val=0.5, atr_prev_close=100.0, atr_pct_buf=buf,
        low_offset=0.978, vol_k=0.02,
    )
    assert out == pytest.approx(0.988, rel=1e-9)


def test_dynamic_offset_clips_final_result_to_band_0_90_to_0_99():
    """Pathological vol_k=0.5 pushes raw output below 0.90 -> clip floor."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import dynamic_offset

    buf = deque([0.005] * 10)
    out = dynamic_offset(
        atr_val=5.0, atr_prev_close=100.0, atr_pct_buf=buf,
        low_offset=0.978, vol_k=0.5,
    )
    assert out == 0.90


# ─── health_ok ────────────────────────────────────────────────────────────────


def test_health_ok_passes_when_all_filters_satisfied():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import health_ok

    assert health_ok(
        qv_mean_24h=500_000.0, atr_pct=0.05, candle_range=0.04,
        min_quote_vol_24h=200_000.0, max_atr_pct=0.10, max_candle_range_pct=0.12,
    ) is True


def test_health_ok_fails_when_quote_volume_below_threshold():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import health_ok

    assert health_ok(
        qv_mean_24h=100_000.0, atr_pct=0.05, candle_range=0.04,
        min_quote_vol_24h=200_000.0, max_atr_pct=0.10, max_candle_range_pct=0.12,
    ) is False


def test_health_ok_fails_when_atr_pct_above_max():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import health_ok

    assert health_ok(
        qv_mean_24h=500_000.0, atr_pct=0.15, candle_range=0.04,
        min_quote_vol_24h=200_000.0, max_atr_pct=0.10, max_candle_range_pct=0.12,
    ) is False


def test_health_ok_fails_when_candle_range_above_max():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import health_ok

    assert health_ok(
        qv_mean_24h=500_000.0, atr_pct=0.05, candle_range=0.15,
        min_quote_vol_24h=200_000.0, max_atr_pct=0.10, max_candle_range_pct=0.12,
    ) is False


def test_health_ok_passes_when_optional_inputs_are_none():
    """Skip a filter when its source measurement is None (e.g., ATR pre-warmup).
    Matches SLBT's gated checks (lines 587-602)."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import health_ok

    assert health_ok(
        qv_mean_24h=None, atr_pct=None, candle_range=None,
        min_quote_vol_24h=200_000.0, max_atr_pct=0.10, max_candle_range_pct=0.12,
    ) is True


# ─── roi_should_exit ──────────────────────────────────────────────────────────


def test_roi_should_exit_returns_true_at_first_matching_tier():
    """Walks roi_table sorted descending; returns True at the first
    (bar_thresh, min_profit) where bars_held >= bar_thresh AND profit >= min_profit."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import roi_should_exit

    roi = [(201, 0.03), (87, 0.086), (40, 0.132), (0, 0.215)]
    assert roi_should_exit(bars_held=250, profit=0.05, roi_table=roi) is True


def test_roi_should_exit_returns_false_when_no_tier_matches():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import roi_should_exit

    roi = [(201, 0.03), (87, 0.086), (40, 0.132), (0, 0.215)]
    assert roi_should_exit(bars_held=0, profit=0.05, roi_table=roi) is False


def test_roi_should_exit_picks_correct_tier_under_bars_threshold():
    """bars=200, profit=0.05: (201, 0.03) tier unreachable (200<201);
    (87, 0.086) tier: 0.05 < 0.086 fails too. -> False.
    Same bars, profit=0.10: passes (87, 0.086) tier -> True."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import roi_should_exit

    roi = [(201, 0.03), (87, 0.086), (40, 0.132), (0, 0.215)]
    assert roi_should_exit(bars_held=200, profit=0.05, roi_table=roi) is False
    assert roi_should_exit(bars_held=200, profit=0.10, roi_table=roi) is True


# ─── effective_stop ───────────────────────────────────────────────────────────


def test_effective_stop_returns_base_when_under_tighten_window():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import effective_stop

    assert effective_stop(
        bars_held=3, profit_pct=0.0, stoploss=0.189,
        custom_sl_bars=5, custom_sl_profit=0.001, custom_sl_value=0.005,
    ) == 0.189


def test_effective_stop_tightens_after_window_with_low_profit():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import effective_stop

    assert effective_stop(
        bars_held=10, profit_pct=0.0005, stoploss=0.189,
        custom_sl_bars=5, custom_sl_profit=0.001, custom_sl_value=0.005,
    ) == 0.005


def test_effective_stop_stays_at_base_if_profit_above_threshold():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import effective_stop

    assert effective_stop(
        bars_held=10, profit_pct=0.02, stoploss=0.189,
        custom_sl_bars=5, custom_sl_profit=0.001, custom_sl_value=0.005,
    ) == 0.189


# ─── trailing_stop_triggered ──────────────────────────────────────────────────


def test_trailing_stop_inactive_until_profit_reaches_offset():
    """Arms only once profit >= trail_offset (3% default)."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
        trailing_stop_triggered,
    )

    assert trailing_stop_triggered(
        profit_pct=0.01, peak=101.0, close=99.0,
        trail_offset=0.03, trail_positive=0.005,
    ) is False


def test_trailing_stop_fires_when_close_below_trail_level():
    """peak=105, trail_positive=0.005 -> trail_level=104.475.
    close=104.0 < trail_level -> fire."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
        trailing_stop_triggered,
    )

    assert trailing_stop_triggered(
        profit_pct=0.05, peak=105.0, close=104.0,
        trail_offset=0.03, trail_positive=0.005,
    ) is True


def test_trailing_stop_inactive_when_close_above_trail_level():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
        trailing_stop_triggered,
    )

    assert trailing_stop_triggered(
        profit_pct=0.05, peak=105.0, close=104.6,
        trail_offset=0.03, trail_positive=0.005,
    ) is False


# ─── time_exit_triggered ──────────────────────────────────────────────────────


def test_time_exit_fires_after_threshold_bars_in_drawdown():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
        time_exit_triggered,
    )

    assert time_exit_triggered(
        bars_held=25, profit_pct=-0.02,
        time_exit_bars=24, time_exit_profit=-0.01,
    ) is True


def test_time_exit_inactive_before_threshold_bars():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
        time_exit_triggered,
    )

    assert time_exit_triggered(
        bars_held=20, profit_pct=-0.05,
        time_exit_bars=24, time_exit_profit=-0.01,
    ) is False


def test_time_exit_inactive_after_threshold_when_recovered():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
        time_exit_triggered,
    )

    assert time_exit_triggered(
        bars_held=30, profit_pct=0.005,
        time_exit_bars=24, time_exit_profit=-0.01,
    ) is False
