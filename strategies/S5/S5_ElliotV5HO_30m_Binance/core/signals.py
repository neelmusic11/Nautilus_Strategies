"""Pure signal helpers for SL-11 ElliotV5HO_30m.

Each function reproduces a specific SLBT semantic from ElliotV5HO_30m_NT.py
(line refs in the docstrings). No NT or strategy state; testable in isolation.
"""
from collections import deque


def dynamic_offset(
    atr_val: float,
    atr_prev_close: float | None,
    atr_pct_buf: deque,
    low_offset: float,
    vol_k: float,
) -> float:
    """SLBT lines 564-581:
        vol_ratio = clip(ATR% / ATR%_SMA, 0.5, 2.0)
        low_offset_dyn = clip(low_offset - vol_k * (vol_ratio - 1), 0.90, 0.99)
    Fallbacks to `low_offset` when ATR isn't ready or the SMA buffer is below
    the 10-sample warmup.
    """
    if atr_val <= 0 or atr_prev_close is None or atr_prev_close <= 0:
        return low_offset
    if len(atr_pct_buf) < 10:
        return low_offset
    atr_pct_sma = sum(atr_pct_buf) / len(atr_pct_buf)
    if atr_pct_sma < 1e-10:
        return low_offset
    atr_pct = atr_val / atr_prev_close
    vol_ratio = max(0.5, min(2.0, atr_pct / atr_pct_sma))
    dyn = low_offset - vol_k * (vol_ratio - 1.0)
    return max(0.90, min(0.99, dyn))


def health_ok(
    qv_mean_24h: float | None,
    atr_pct: float | None,
    candle_range: float | None,
    min_quote_vol_24h: float,
    max_atr_pct: float,
    max_candle_range_pct: float,
) -> bool:
    """SLBT lines 585-604: every filter must pass; filters whose source value
    is None are skipped (matches SLBT's gated checks)."""
    if qv_mean_24h is not None and qv_mean_24h < min_quote_vol_24h:
        return False
    if atr_pct is not None and atr_pct > max_atr_pct:
        return False
    if candle_range is not None and candle_range > max_candle_range_pct:
        return False
    return True


def roi_should_exit(
    bars_held: int,
    profit: float,
    roi_table: list[tuple[int, float]],
) -> bool:
    """SLBT lines 475-481: walk roi_table sorted descending by bar threshold;
    return True at the first (bar_thresh, min_profit) where bars_held >=
    bar_thresh AND profit >= min_profit."""
    for bar_thresh, min_profit in roi_table:
        if bars_held >= bar_thresh and profit >= min_profit:
            return True
    return False


def effective_stop(
    bars_held: int,
    profit_pct: float,
    stoploss: float,
    custom_sl_bars: int,
    custom_sl_profit: float,
    custom_sl_value: float,
) -> float:
    """SLBT lines 456-464: tighten the hard stop to `custom_sl_value` once
    `bars_held >= custom_sl_bars` AND `profit_pct < custom_sl_profit`."""
    if bars_held >= custom_sl_bars and profit_pct < custom_sl_profit:
        return custom_sl_value
    return stoploss


def trailing_stop_triggered(
    profit_pct: float,
    peak: float,
    close: float,
    trail_offset: float,
    trail_positive: float,
) -> bool:
    """SLBT lines 466-473: trail arms when profit_pct >= trail_offset; fires
    when close < peak * (1 - trail_positive)."""
    if profit_pct < trail_offset:
        return False
    trail_level = peak * (1.0 - trail_positive)
    return close < trail_level


def time_exit_triggered(
    bars_held: int,
    profit_pct: float,
    time_exit_bars: int,
    time_exit_profit: float,
) -> bool:
    """SLBT lines 483-487: exit when held >= time_exit_bars AND
    profit_pct <= time_exit_profit."""
    return bars_held >= time_exit_bars and profit_pct <= time_exit_profit
