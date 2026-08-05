# ruff: noqa: ERA001, PLR0913
# G10 — ERA001 waived module-wide: the Freqtrade formula lines (e.g.
# `#   rsi = ta.RSI(dataframe)`, `#   fisher = (exp(2x) - 1) / (exp(2x) + 1)`)
# throughout this file are the reference-implementation specification the port
# must match bit-identically; removing them would delete the paper trail from
# TA-Lib / Freqtrade to this implementation. PLR0913 waived module-wide: the
# indicator helpers take the hyperopt-fixed parameter vectors from Freqtrade
# V9 — flattening these into a dataclass would add an indirection layer for
# zero structural benefit and break the 1:1 mapping to the reference code.
"""
core/indicators.py — All technical indicators for newstrategy4dca.

CORRECTED (evidence-based cross-check vs Freqtrade V9_CTL.py):
  - All BB bands computed on typical_price (H+L+C)/3, NOT close.
  - bb_delta = (bb_lowerband2 - bb_lowerband3) / bb_lowerband2  (NOT raw width)
  - bb_delta_cluc = abs(bb_middleband2_40 - bb_lowerband2_40)   (typical price BB40)
  - ha_closedelta = closedelta = abs(ha_close - ha_close.shift())
  - tail = abs(ha_close - ha_low)
  - ewo / EWO = (EMA50 - EMA200) / close * 100
  - PMAX: multiplier=27 (effective 2.7), src=HLCO/4, EMA(9), ATR(10)
  - pmax_thresh = EMA(9) of HLCO/4 (condition: pm > pmax_thresh)
  - Fisher = RSI-based: rsi_norm = 0.1*(rsi-50); (exp(2r)-1)/(exp(2r)+1)
  - volume_mean_12/24: rolling mean, shifted by 1 bar
  - VWAP: rolling 20-bar (not daily-resetting); vwap_low = vwap - std*1
  - tcp_percent_4 uses OPEN prices (rolling_4_bar_open_max - close) / close
  - StochRSI params: (15, 20, 2, 2) matching talib.STOCHRSI(df,15,20,2,2)
  - RMI: mom=4 (not 3)
  - rocr_1h: period=168 on 1h HA close (7 days)
  - r_480_1h: Williams %R period=480 on 1h
  - ema_fast = EMA(3) of ha_close (for Fisher exit)
  - ema_16: 16-period EMA of close (for NFIX29, NFINext44)

Architecture for Nautilus portability:
  - Every function accepts numpy arrays (no pandas in hot path)
  - Batch mode:   pass full arrays → returns full arrays (VBT)
  - Streaming mode: pass rolling window → returns scalar (Nautilus)
"""

from __future__ import annotations

import math
import numpy as np
from typing import Union

Array  = np.ndarray
Scalar = Union[float, np.floating]


# ===========================================================================
# Utility: Simple Moving Average
# ===========================================================================

def sma(arr: Array, period: int) -> Array:
    """Simple Moving Average."""
    n = len(arr)
    out = np.empty(n, dtype=np.float64)
    for i in range(n):
        start = max(0, i - period + 1)
        out[i] = arr[start: i + 1].mean()
    return out


# ===========================================================================
# Utility: Exponential Moving Average
# ===========================================================================

def ema(arr: Array, period: int) -> Array:
    """Standard EMA (alpha = 2/(period+1)).  Output length = len(arr)."""
    alpha = 2.0 / (period + 1)
    out = np.empty(len(arr), dtype=np.float64)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def wilder_ema(arr: Array, period: int) -> Array:
    """Wilder smoothing: alpha = 1/period.  Used for ATR, RSI smoothing."""
    alpha = 1.0 / period
    out = np.empty(len(arr), dtype=np.float64)
    out[0] = arr[0]
    for i in range(1, len(arr)):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def talib_ema(arr: Array, period: int) -> Array:
    """
    EMA with TA-Lib-style initialization.
    - Bars 0..period-2: NaN  (TA-Lib lookback = period-1)
    - Bar period-1:     SMA(arr[0:period])  — seed
    - Bar i >= period:  alpha * arr[i] + (1-alpha) * out[i-1]
    alpha = 2/(period+1), matching ta.EMA.
    """
    alpha = 2.0 / (period + 1)
    n = len(arr)
    out = np.full(n, np.nan)
    if n < period:
        return out
    out[period - 1] = arr[:period].mean()
    for i in range(period, n):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


def talib_wilder_ema(arr: Array, period: int) -> Array:
    """
    Wilder EMA with TA-Lib-style initialization (SMA seed).
    alpha = 1/period.  Same lookback as talib_ema.
    """
    alpha = 1.0 / period
    n = len(arr)
    out = np.full(n, np.nan)
    if n < period:
        return out
    out[period - 1] = arr[:period].mean()
    for i in range(period, n):
        out[i] = alpha * arr[i] + (1.0 - alpha) * out[i - 1]
    return out


# ===========================================================================
# Hull Moving Average
# ===========================================================================

def hma(arr: Array, period: int) -> Array:
    """HMA(n) = WMA(2×WMA(n/2) − WMA(n), sqrt(n)).
    Matches qtpylib.hull_moving_average (uses WMA, not EMA).
    """
    half   = max(1, period // 2)
    sqrt_n = max(1, int(math.sqrt(period)))
    w1  = wma(arr, half)
    w2  = wma(arr, period)
    raw = 2.0 * w1 - w2
    return wma(raw, sqrt_n)


# ===========================================================================
# Bollinger Bands — accepts any source array (use typical_price externally)
# ===========================================================================

def bollinger_bands(
    src: Array, period: int, std_dev: float = 2.0,
    ddof: int = 1, min_periods: int = None,
) -> tuple[Array, Array, Array]:
    """
    Returns (upper, mid, lower).

    ddof=1, min_periods=None (→ period):
        Matches qtpylib.bollinger_bands — numpy_rolling_std uses ddof=1,
        min_periods=window. NaN for bars 0..period-2. Used for all qtpylib BBs
        (bb_lowerband2, bb_lowerband3, bb_lowerband2_40, etc.).

    ddof=1, min_periods=1:
        Matches the local bollinger_bands() in the Freqtrade strategy file
        (pandas rolling with min_periods=1, ddof=1). Used for ClucHA HA TP bands
        (bb_middleband, bb_lowerband).
    """
    if min_periods is None:
        min_periods = period
    n = len(src)
    mid         = np.empty(n, dtype=np.float64)
    rolling_std = np.empty(n, dtype=np.float64)

    for i in range(n):
        start  = max(0, i - period + 1)
        window = src[start: i + 1]
        w_len  = len(window)
        if w_len < min_periods:
            mid[i]         = np.nan
            rolling_std[i] = np.nan
        else:
            mid[i] = window.mean()
            rolling_std[i] = window.std(ddof=ddof) if w_len >= 2 else 0.0

    upper = mid + std_dev * rolling_std
    lower = mid - std_dev * rolling_std
    return upper, mid, lower


def bb_width_ratio(upper: Array, lower: Array, mid: Array) -> Array:
    """bb_width = (upper - lower) / mid  (Freqtrade formula)."""
    return (upper - lower) / np.where(mid != 0, mid, 1e-10)


# ===========================================================================
# Heikin Ashi
# ===========================================================================

def heikin_ashi(
    open_: Array, high: Array, low: Array, close: Array,
    prev_ha_open: float = None, prev_ha_close: float = None,
) -> tuple[Array, Array, Array, Array]:
    """
    Compute Heikin Ashi OHLC.
    Returns (ha_open, ha_high, ha_low, ha_close).
    """
    n = len(close)
    ha_o = np.empty(n)
    ha_h = np.empty(n)
    ha_l = np.empty(n)
    ha_c = (open_ + high + low + close) / 4.0   # ha_close formula

    if prev_ha_open is None or prev_ha_close is None:
        ha_o[0] = (open_[0] + close[0]) / 2.0
    else:
        ha_o[0] = (prev_ha_open + prev_ha_close) / 2.0

    ha_h[0] = max(high[0], ha_o[0], ha_c[0])
    ha_l[0] = min(low[0],  ha_o[0], ha_c[0])

    for i in range(1, n):
        ha_o[i] = (ha_o[i - 1] + ha_c[i - 1]) / 2.0
        ha_h[i] = max(high[i], ha_o[i], ha_c[i])
        ha_l[i] = min(low[i],  ha_o[i], ha_c[i])

    return ha_o, ha_h, ha_l, ha_c


def ha_next(
    open_: float, high: float, low: float, close: float,
    prev_ha_open: float, prev_ha_close: float,
) -> tuple[float, float, float, float]:
    """Compute single HA bar — O(1) for Nautilus streaming mode."""
    ha_c = (open_ + high + low + close) / 4.0
    ha_o = (prev_ha_open + prev_ha_close) / 2.0
    ha_h = max(high, ha_o, ha_c)
    ha_l = min(low,  ha_o, ha_c)
    return ha_o, ha_h, ha_l, ha_c


def ha_typical_price(ha_high: Array, ha_low: Array, ha_close: Array) -> Array:
    """HA typical price = (ha_high + ha_low + ha_close) / 3."""
    return (ha_high + ha_low + ha_close) / 3.0


# ===========================================================================
# RSI (Wilder)
# ===========================================================================

def rsi(close: Array, period: int) -> Array:
    """RSI matching ta.RSI() (TA-Lib) exactly.
    Uses SMA-seeded Wilder EMA on n-1 diffs (no prepend), result shifted by 1.
    """
    n      = len(close)
    delta  = np.diff(close)                          # n-1 diffs, no prepend
    gains  = np.where(delta > 0,  delta, 0.0)
    losses = np.where(delta < 0, -delta, 0.0)
    ag_diff = talib_wilder_ema(gains,  period)        # SMA seed at diff index period-1
    al_diff = talib_wilder_ema(losses, period)
    avg_gain = np.full(n, np.nan); avg_gain[1:] = ag_diff   # shift: diff k → close k+1
    avg_loss = np.full(n, np.nan); avg_loss[1:] = al_diff
    safe_loss = np.where(avg_loss == 0, 1.0, avg_loss)
    return np.where(avg_loss == 0, 100.0, 100.0 - 100.0 / (1.0 + avg_gain / safe_loss))


# ===========================================================================
# Fisher Transform — RSI-derived (exact Freqtrade V9 formula)
# Freqtrade code:
#   rsi = ta.RSI(dataframe)
#   rsi_norm = 0.1 * (rsi - 50)
#   fisher = (exp(2*rsi_norm) - 1) / (exp(2*rsi_norm) + 1)
# ===========================================================================

def fisher_from_rsi(rsi_arr: Array) -> Array:
    """Fisher transform computed from RSI (not HL stochastic)."""
    rsi_norm = 0.1 * (rsi_arr - 50.0)
    exp2 = np.exp(2.0 * rsi_norm)
    return (exp2 - 1.0) / (exp2 + 1.0)


# ===========================================================================
# MFI (Money Flow Index)
# ===========================================================================

def mfi(high: Array, low: Array, close: Array, volume: Array, period: int) -> Array:
    tp  = (high + low + close) / 3.0
    rmf = tp * volume
    delta = np.diff(tp, prepend=tp[0])
    pos = np.where(delta > 0, rmf, 0.0)
    neg = np.where(delta < 0, rmf, 0.0)
    n   = len(close)
    out = np.full(n, 50.0)
    for i in range(period, n):
        p_sum = pos[i - period + 1: i + 1].sum()
        n_sum = neg[i - period + 1: i + 1].sum()
        if n_sum == 0:
            out[i] = 100.0
        elif p_sum == 0:
            out[i] = 0.0
        else:
            out[i] = 100.0 - 100.0 / (1.0 + p_sum / n_sum)
    return out


# ===========================================================================
# CCI (Commodity Channel Index)
# ===========================================================================

def cci(high: Array, low: Array, close: Array, period: int) -> Array:
    tp  = (high + low + close) / 3.0
    n   = len(tp)
    out = np.zeros(n)
    for i in range(period - 1, n):
        window = tp[i - period + 1: i + 1]
        mean   = window.mean()
        mad    = np.abs(window - mean).mean()
        out[i] = (tp[i] - mean) / (0.015 * mad) if mad != 0 else 0.0
    return out


# ===========================================================================
# RMI (Relative Momentum Index)
# Freqtrade: technical.RMI(dataframe, length=17, mom=4)
#
# technical.RMI exact behavior (from source at technical/indicators.py):
#   maxup   = (close - close.shift(mom)).clip(lower=0).fillna(0)
#   maxdown = (close.shift(mom) - close).clip(lower=0).fillna(0)
#   emaInc  = ta.EMA(maxup,   timeperiod=length)  ← SMA-seeded, alpha=2/(n+1)
#   emaDec  = ta.EMA(maxdown, timeperiod=length)  ← SMA-seeded, alpha=2/(n+1)
#   RMI     = 0 if emaDec==0 else 100 - 100/(1 + emaInc/emaDec)
#
# Key differences from prior VBT implementation:
#   1. First mom bars of maxup/maxdown are 0 (FT uses .fillna(0) on .shift(mom))
#      Prior VBT used np.diff(..., prepend=close[0]) → non-zero for i < mom
#   2. ta.EMA uses SMA seed at bar length-1 (TA-Lib lookback = length-1)
#      Prior VBT ema() initialised from bar 0, diverging during warmup
#   3. Zero-guard: emaDec==0 → 0 (not ~100 as rs=inf would give)
#
# ema_type='standard' → matches technical.RMI / ta.EMA  (FT-faithful, default)
# ema_type='wilder'   → Wilder alpha=1/n, SMA-seeded (intentionally non-FT)
# ===========================================================================

def rmi(close: Array, length: int, mom: int = 4, ema_type: str = "standard") -> Array:
    """
    RMI matching technical.RMI exactly when ema_type='standard'.

    Parameters
    ----------
    close     : price array
    length    : EMA smoothing length (Freqtrade default: 17)
    mom       : momentum lag (Freqtrade default: 4)
    ema_type  : 'standard' — ta.EMA-faithful (SMA-seeded, alpha=2/(n+1))
                'wilder'   — Wilder EMA (SMA-seeded, alpha=1/n)
    """
    n = len(close)
    maxup   = np.zeros(n)
    maxdown = np.zeros(n)
    # Bars 0..mom-1: 0  (matches FT: close.shift(mom).fillna(0))
    for i in range(mom, n):
        diff = close[i] - close[i - mom]
        if diff > 0:
            maxup[i] = diff
        else:
            maxdown[i] = -diff

    if ema_type == "wilder":
        ema_inc = talib_wilder_ema(maxup,   length)
        ema_dec = talib_wilder_ema(maxdown, length)
    else:
        ema_inc = talib_ema(maxup,   length)
        ema_dec = talib_ema(maxdown, length)

    # Zero-guard: emaDec==0 → 0  (matching technical.RMI)
    # Use safe_dec to avoid RuntimeWarning on division; np.where selects correctly.
    safe_dec = np.where(ema_dec == 0, 1.0, ema_dec)
    rs       = ema_inc / safe_dec
    return np.where(ema_dec == 0, 0.0, 100.0 - 100.0 / (1.0 + rs))


# ===========================================================================
# Stochastic RSI
# Freqtrade: ta.STOCHRSI(dataframe, 15, 20, 2, 2)
#   timeperiod=15   — RSI period
#   fastk_period=20 — Stochastic window applied to RSI values (lookback)
#   fastd_period=2  — MA smoothing period: fastD = WMA(fastK, 2)
#   fastd_matype=2  — WMA (Weighted Moving Average, TA-Lib enum WMA=2)
#
# TA-Lib MA_Type enum: SMA=0, EMA=1, WMA=2, DEMA=3, TEMA=4 ...
# TA-Lib STOCHRSI output:
#   fastK = raw stochastic of RSI (NO additional smoothing of fastK output)
#   fastD = WMA(fastK, fastd_period)   ← one WMA step only
#
# Prior implementations incorrectly applied WMA(WMA(stoch)) — two smoothing
# steps.  TA-Lib applies exactly one: fastK is raw, fastD is WMA(fastK).
# Also: the internal RSI uses TA-Lib's Wilder EMA (SMA-seeded) via talib_wilder_ema.
# ===========================================================================

def wma(arr: Array, period: int) -> Array:
    """
    Linearly-weighted moving average (TA-Lib MA_Type=2 = WMA).
    WMA[i] = (period*x[i] + (period-1)*x[i-1] + ... + 1*x[i-period+1]) / denom
    denom  = period*(period+1)/2
    NaN for bars 0..period-2 and where the window contains NaN.
    """
    n = len(arr)
    weights = np.arange(1, period + 1, dtype=np.float64)  # [1, 2, ..., period]
    norm    = weights.sum()                                 # period*(period+1)/2
    out     = np.full(n, np.nan)
    for i in range(period - 1, n):
        window = arr[i - period + 1: i + 1]
        if not np.any(np.isnan(window)):
            out[i] = np.dot(window, weights) / norm
    return out


def stochrsi(
    close: Array,
    rsi_period: int    = 15,
    stoch_period: int  = 20,
    smooth_k: int      = 2,
    smooth_d: int      = 2,
) -> tuple[Array, Array]:
    """
    Returns (fastk, fastd) matching talib STOCHRSI(df, 15, 20, 2, 2).

    fastK = raw stochastic of RSI (no smoothing of the fastK output).
    fastD = WMA(fastK, smooth_d).   ← single WMA step only.

    TA-Lib STOCHRSI uses an RSI with SMA-seeded Wilder EMA (same as talib.RSI).
    The global rsi() uses a different initialization; talib_wilder_ema is used
    here for an internally consistent, TA-Lib-faithful RSI.

    Warmup bars produce NaN and propagate correctly through the chain.
    Note: smooth_k is accepted for API compatibility but is not applied to fastK
    (matching TA-Lib behaviour where fastk_period is the stoch window, not a MA).
    """
    # TA-Lib-faithful RSI: SMA-seeded Wilder EMA matching talib.RSI exactly.
    # TA-Lib RSI computes diffs as close[i] - close[i-1] (n-1 diffs from n prices).
    # The SMA seed at diff index period-1 maps to close index period.
    # We compute diffs without prepend, apply talib_wilder_ema, then shift by 1.
    n     = len(close)
    delta  = np.diff(close)                           # length n-1
    gains  = np.where(delta > 0,  delta, 0.0)
    losses = np.where(delta < 0, -delta, 0.0)
    ag_diff = talib_wilder_ema(gains,  rsi_period)    # SMA seed at diff index period-1
    al_diff = talib_wilder_ema(losses, rsi_period)
    avg_gain = np.full(n, np.nan); avg_gain[1:] = ag_diff   # shift: diff k → close k+1
    avg_loss = np.full(n, np.nan); avg_loss[1:] = al_diff
    safe_loss = np.where(avg_loss == 0, 1.0, avg_loss)
    rsi_val = np.where(avg_loss == 0, 100.0, 100.0 - 100.0 / (1.0 + avg_gain / safe_loss))
    # avg_gain/avg_loss are NaN for first rsi_period bars (from the SMA seed shift),
    # so rsi_val is naturally NaN there — no explicit assignment needed.

    # Raw stochastic of RSI → fastK
    stoch = np.full(n, np.nan)
    for i in range(stoch_period - 1, n):
        win = rsi_val[i - stoch_period + 1: i + 1]
        if np.any(np.isnan(win)):
            continue
        lo, hi   = win.min(), win.max()
        stoch[i] = (rsi_val[i] - lo) / (hi - lo) * 100.0 if hi != lo else 50.0

    fastk = stoch                   # fastK = raw stoch (no smoothing)
    fastd = wma(fastk, smooth_d)    # fastD = WMA(fastK, smooth_d)
    return fastk, fastd


# ===========================================================================
# CTI (Correlation Trend Indicator) — Pearson r(close, linreg)
# ===========================================================================

def cti(close: Array, period: int = 20) -> Array:
    n   = len(close)
    out = np.zeros(n)
    x   = np.arange(period, dtype=np.float64)
    xm  = x - x.mean()
    ss_x = (xm ** 2).sum()
    for i in range(period - 1, n):
        y  = close[i - period + 1: i + 1].astype(np.float64)
        ym = y - y.mean()
        denom = np.sqrt(ss_x * (ym ** 2).sum())
        out[i] = (xm * ym).sum() / denom if denom > 0 else 0.0
    return out


# ===========================================================================
# EWO / ewo — Elliott Wave Oscillator
# Freqtrade (both variants use same formula with periods 50, 200):
#   def ewo(df, sma1_length=5, sma2_length=35):
#       (EMA(sma1_length) - EMA(sma2_length)) / close * 100
#   called as: ewo(dataframe, 50, 200) → (EMA50-EMA200)/close*100
#   EWO(dataframe, 50, 200) → same
# ===========================================================================

def ewo_indicator(close: Array, fast: int = 50, slow: int = 200) -> Array:
    """EWO = (EMA(fast) - EMA(slow)) / close * 100."""
    fast_ema = ema(close, fast)
    slow_ema = ema(close, slow)
    return (fast_ema - slow_ema) / np.where(close != 0, close, 1e-10) * 100.0


# ===========================================================================
# Williams %R
# ===========================================================================

def williams_r(high: Array, low: Array, close: Array, period: int = 14) -> Array:
    n   = len(close)
    out = np.zeros(n)
    for i in range(period - 1, n):
        hh = high[i - period + 1: i + 1].max()
        ll = low[i  - period + 1: i + 1].min()
        out[i] = -100.0 * (hh - close[i]) / (hh - ll) if hh != ll else -50.0
    return out


# ===========================================================================
# ROCR (Rate of Change Ratio)
# ===========================================================================

def rocr(close: Array, period: int) -> Array:
    """ROCR = close[i] / close[i - period]  (ratio form)."""
    out = np.ones(len(close))
    out[period:] = close[period:] / np.where(close[:-period] != 0, close[:-period], 1e-10)
    return out


def roc(close: Array, period: int) -> Array:
    """ROC = (close[i] / close[i-period] - 1) × 100  (percent form)."""
    out = np.zeros(len(close))
    denom = np.where(close[:-period] != 0, close[:-period], 1e-10)
    out[period:] = (close[period:] / denom - 1.0) * 100.0
    return out


# ===========================================================================
# ATR (Wilder)
# ===========================================================================

def atr(high: Array, low: Array, close: Array, period: int) -> Array:
    prev_close = np.empty_like(close)
    prev_close[0]  = close[0]
    prev_close[1:] = close[:-1]
    tr = np.maximum(
        high - low,
        np.maximum(np.abs(high - prev_close), np.abs(low - prev_close))
    )
    return wilder_ema(tr, period)


# ===========================================================================
# PMAX (Profit Maximizer) — exact port of Freqtrade pmax() function
#
# Called as: pmax(heikinashi, MAtype=1, length=9, multiplier=27, period=10, src=3)
#   src=3 → masrc = (high + low + close + open) / 4  [HLCO/4]
#   MAtype=1 → EMA
#   length=9 → EMA(9) of masrc
#   period=10 → ATR(10)
#   multiplier=27 → bands = mavalue ± (27/10) * ATR = mavalue ± 2.7 * ATR
#
# In Freqtrade: df['basic_ub'] = mavalue + ((multiplier/10) * atr)
#               df['basic_lb'] = mavalue - ((multiplier/10) * atr)
#
# Direction convention (from FT code):
#   pmx = 'down' when pm > mavalue  (pm is above EMA = resistance = downtrend)
#   pmx = 'up'   when pm <= mavalue (pm is below EMA = support = uptrend)
#
# NFINext37 condition: pm > pmax_thresh
#   where pmax_thresh = EMA(9) of HLCO/4  [same source as mavalue]
# ===========================================================================

def pmax_indicator(
    open_:    Array,
    high:     Array,
    low:      Array,
    close:    Array,
    ha_high:  Array,
    ha_low:   Array,
    ha_close: Array,
    ha_open:  Array,
    ma_period:    int   = 9,
    atr_period:   int   = 10,
    multiplier:   float = 27.0,  # divided by 10 inside, effective = 2.7
) -> tuple[Array, Array]:
    """
    Returns (pm, pmax_thresh).
    pm : PMAX line value (follows price as trailing stop)
    pmax_thresh : EMA(ma_period) of HLCO/4 — NFINext37 condition: pm > pmax_thresh
    """
    n = len(close)

    # src=3 uses heikinashi df for source
    masrc = (ha_high + ha_low + ha_close + ha_open) / 4.0
    # source (5m candle HLCO/4) for pmax_thresh
    source = (high + low + close + open_) / 4.0

    mavalue     = ema(masrc, ma_period)
    pmax_thresh = ema(source, ma_period)

    # ATR on the original HA data
    atr_arr  = atr(ha_high, ha_low, ha_close, atr_period)
    mult     = multiplier / 10.0   # 27/10 = 2.7

    basic_ub = mavalue + mult * atr_arr
    basic_lb = mavalue - mult * atr_arr

    final_ub = np.zeros(n)
    final_lb = np.zeros(n)

    for i in range(1, n):
        final_ub[i] = basic_ub[i] if (basic_ub[i] < final_ub[i-1] or mavalue[i-1] > final_ub[i-1]) else final_ub[i-1]
        final_lb[i] = basic_lb[i] if (basic_lb[i] > final_lb[i-1] or mavalue[i-1] < final_lb[i-1]) else final_lb[i-1]

    pm_arr = np.zeros(n)
    for i in range(atr_period, n):
        prev_pm = pm_arr[i - 1]
        if prev_pm == final_ub[i - 1]:
            if mavalue[i] <= final_ub[i]:
                pm_arr[i] = final_ub[i]
            else:
                pm_arr[i] = final_lb[i]
        elif prev_pm == final_lb[i - 1]:
            if mavalue[i] >= final_lb[i]:
                pm_arr[i] = final_lb[i]
            else:
                pm_arr[i] = final_ub[i]
        else:
            pm_arr[i] = final_lb[i]   # default start

    return pm_arr, pmax_thresh


# ===========================================================================
# VWAP — rolling 20-bar (matches Freqtrade VWAPB(df, window_size=20, num_of_std=1))
# qtpylib.rolling_vwap = sum(tp*vol, 20) / sum(vol, 20)
# vwap_low  = vwap - std(vwap, 20) * 1
# vwap_high = vwap + std(vwap, 20) * 1
# ===========================================================================

def vwap_rolling_bands(
    high:   Array, low: Array, close: Array, volume: Array,
    window: int = 20, num_std: float = 1.0,
) -> tuple[Array, Array, Array]:
    """
    Returns (vwap_low, vwap_mid, vwap_high).

    Exact replication of VWAPB(dataframe, window_size=20, num_of_std=1):
      vwap     = qtpylib.rolling_vwap(df, window)
                 = sum(tp*vol, w) / sum(vol, w),  min_periods=w
                 → NaN for bars 0..window-2
      std      = df['vwap'].rolling(window).std()
                 pandas rolling std of vwap values, min_periods=1, ddof=1
                 (NaN rows in vwap are excluded from the window)
      vwap_low = vwap - std * num_of_std

    Key fixes vs prior version:
      - vwap_mid: full windows (NaN for first window-1 bars), matching min_periods=window
      - vwap_std: ddof=1 (was ddof=0), NaN vwap entries excluded from std window
    """
    n  = len(close)
    tp = (high + low + close) / 3.0

    # Rolling VWAP: min_periods = window (NaN until full window accumulated)
    vwap_mid = np.full(n, np.nan)
    for i in range(n):
        start = max(0, i - window + 1)
        if (i - start + 1) < window:
            continue   # not enough bars yet
        tp_w  = tp[start: i + 1]
        vol_w = volume[start: i + 1]
        total_vol = vol_w.sum()
        vwap_mid[i] = (tp_w * vol_w).sum() / total_vol if total_vol > 0 else tp[i]

    # Rolling std of vwap: ddof=1, min_periods=1, NaN rows excluded from window
    # Matches: df['vwap'].rolling(window).std()  (pandas default min_periods=1, ddof=1)
    vwap_std = np.zeros(n)
    for i in range(n):
        start  = max(0, i - window + 1)
        w      = vwap_mid[start: i + 1]
        valid  = w[~np.isnan(w)]
        if len(valid) >= 2:
            vwap_std[i] = valid.std(ddof=1)
        # else: 0 or 1 valid values → std = 0 (vwap_low ≈ vwap_mid for early bars)

    vwap_low  = vwap_mid - num_std * vwap_std
    vwap_high = vwap_mid + num_std * vwap_std
    return vwap_low, vwap_mid, vwap_high


# ===========================================================================
# Chaikin Money Flow (CMF)
# Freqtrade formula (chaikin_money_flow):
#   mfv = ((close-low) - (high-close)) / (high-low) * volume
#   mfv = 0 where high==low
#   cmf = sum(mfv, 20) / sum(volume, 20)
# ===========================================================================

def cmf(high: Array, low: Array, close: Array, volume: Array, period: int = 20) -> Array:
    """Chaikin Money Flow."""
    hl = high - low
    numerator = (close - low) - (high - close)
    valid = np.isfinite(numerator) & np.isfinite(hl) & (hl != 0)
    ratio = np.divide(
        numerator,
        hl,
        out=np.zeros_like(close, dtype=np.float64),
        where=valid,
    )
    mfv = ratio * volume
    mfv = np.where(np.isfinite(mfv), mfv, 0.0)
    n   = len(close)
    out = np.zeros(n)
    for i in range(n):
        start   = max(0, i - period + 1)
        vol_sum = volume[start: i + 1].sum()
        out[i]  = mfv[start: i + 1].sum() / vol_sum if vol_sum != 0 else 0.0
    return out


# ===========================================================================
# Support Level (1h) — rolling 5-bar swing low, forward-filled
# Freqtrade:
#   def is_support(row_data):
#       for row in range(len(row_data)-1):
#           if row < len(row_data)/2:
#               cond = row_data[row] > row_data[row+1]
#           else:
#               cond = row_data[row] < row_data[row+1]
#   sup_series = low.rolling(5, center=True).apply(is_support).shift(2)
#   sup_level = where(sup_series, where(close<open, close, open), NaN).ffill()
# ===========================================================================

def sup_level_1h(low: Array, close: Array, open_: Array) -> Array:
    """
    Rolling 5-bar support level, forward-filled.
    Approximation of Freqtrade is_support() using center=True rolling window.
    """
    n   = len(low)
    out = np.full(n, np.nan)

    for i in range(2, n - 2):
        window = low[i - 2: i + 3]   # center=True, window=5
        k = len(window)
        is_sup = True
        for j in range(k - 1):
            if j < k / 2:
                if not (window[j] > window[j + 1]):
                    is_sup = False
                    break
            else:
                if not (window[j] < window[j + 1]):
                    is_sup = False
                    break
        if is_sup:
            # shift(2): the bar 2 positions after i is where sup_series fires
            target = i + 2
            if target < n:
                price = close[target] if close[target] < open_[target] else open_[target]
                out[target] = price

    # Forward-fill
    last = np.nan
    for i in range(n):
        if not np.isnan(out[i]):
            last = out[i]
        elif not np.isnan(last):
            out[i] = last

    return out


# ===========================================================================
# Rolling max of close (for VWAP P&D gate)
# ===========================================================================

def rolling_max(arr: Array, window: int) -> Array:
    n   = len(arr)
    out = np.empty(n)
    for i in range(n):
        start  = max(0, i - window + 1)
        out[i] = arr[start: i + 1].max()
    return out


# ===========================================================================
# top_percent_change_dca — Freqtrade formula
#   tcp_percent_4 = (open.rolling(4).max() - close) / close
# ===========================================================================

def top_percent_change(open_: Array, close: Array, length: int = 4) -> Array:
    """
    (rolling_max_open(length) - close) / close.
    Uses OPEN prices as in Freqtrade top_percent_change_dca(df, 4).
    """
    n   = len(close)
    out = np.zeros(n)
    for i in range(n):
        start = max(0, i - length + 1)
        open_max = open_[start: i + 1].max()
        out[i] = (open_max - close[i]) / close[i] if close[i] != 0 else 0.0
    return out


# ===========================================================================
# compute_all_5m — batch indicator computation for VBT
# ===========================================================================

def compute_all_5m(
    open_:         Array,
    high:          Array,
    low:           Array,
    close:         Array,
    volume:        Array,
    timestamps_ns: Array,   # kept for API compatibility; not used (rolling VWAP)
) -> dict[str, Array]:
    """
    Compute all 5m indicators for one pair.

    Returns dict of str → Array (all same length as input).
    Key names match Freqtrade column names for 1-to-1 signal mapping.
    """
    n   = len(close)
    ind: dict[str, Array] = {}

    # Raw OHLCV refs (needed by signals for prev-bar shifts)
    ind["open"]   = open_
    ind["high"]   = high
    ind["low"]    = low
    ind["close"]  = close
    ind["volume"] = volume

    # ── Typical price (for BB computation) ──────────────────────────────────
    tp = (high + low + close) / 3.0

    # ── EMAs ────────────────────────────────────────────────────────────────
    # ind["ema_5"]   = ema(close, 5)                 # [UNUSED — commented out 2026-03-29]
    ind["ema_12"]  = ema(close, 12)
    ind["ema_16"]  = ema(close, 16)    # NFIX29, NFINext44
    ind["ema_26"]  = ema(close, 26)
    ind["ema_50"]  = ema(close, 50)
    ind["ema_200"] = ema(close, 200)
    ind["hma_50"]  = hma(close, 50)
    ind["sma_75"]  = sma(close, 75)    # NFINext37

    # ma_sell_22 = EMA(22) of close (Freqtrade: f'ma_sell_{base_nb_candles_sell}')
    ind["ma_sell_22"] = ema(close, 22)

    # ── Heikin Ashi ─────────────────────────────────────────────────────────
    ha_o, ha_h, ha_l, ha_c = heikin_ashi(open_, high, low, close)
    ind["ha_open"]  = ha_o
    ind["ha_high"]  = ha_h
    ind["ha_low"]   = ha_l
    ind["ha_close"] = ha_c

    # ha_closedelta = (ha_close - ha_close.shift()).abs()
    ha_c_prev = np.empty(n)
    ha_c_prev[0]  = ha_c[0]
    ha_c_prev[1:] = ha_c[:-1]
    ind["ha_closedelta"] = np.abs(ha_c - ha_c_prev)
    ind["closedelta"]    = ind["ha_closedelta"]   # alias — same thing

    # tail = (ha_close - ha_low).abs()
    ind["tail"] = np.abs(ha_c - ha_l)

    # ema_fast = EMA(3) of ha_close — used in Fisher exit (populate_exit_trend)
    ind["ema_fast"] = ema(ha_c, 3)

    # ── Bollinger Bands — typical price BB(20, 2σ) ──────────────────────────
    bb2_u, bb2_m, bb2_l = bollinger_bands(tp, 20, 2.0)
    ind["bb_upperband2"]  = bb2_u
    ind["bb_middleband2"] = bb2_m
    ind["bb_lowerband2"]  = bb2_l
    ind["bb_width"]       = bb_width_ratio(bb2_u, bb2_l, bb2_m)

    # ── Bollinger Bands — typical price BB(20, 3σ) ──────────────────────────
    bb3_u, bb3_m, bb3_l = bollinger_bands(tp, 20, 3.0)
    ind["bb_upperband3"]  = bb3_u
    ind["bb_middleband3"] = bb3_m
    ind["bb_lowerband3"]  = bb3_l

    # ── Bollinger Bands — typical price BB(40, 2σ) ──────────────────────────
    bb40_u, bb40_m, bb40_l = bollinger_bands(tp, 40, 2.0)
    ind["bb_upperband2_40"]  = bb40_u
    ind["bb_middleband2_40"] = bb40_m
    ind["bb_lowerband2_40"]  = bb40_l

    # ── bb_delta = (bb_lowerband2 - bb_lowerband3) / bb_lowerband2 ──────────
    denom = np.where(bb2_l != 0, bb2_l, 1e-10)
    ind["bb_delta"] = (bb2_l - bb3_l) / denom

    # ── bb_delta_cluc = abs(bb_middleband2_40 - bb_lowerband2_40) ───────────
    ind["bb_delta_cluc"] = np.abs(bb40_m - bb40_l)

    # ── ClucHA BB — HA typical price BB(40, 2σ) ─────────────────────────────
    # Freqtrade local bollinger_bands (line 162 in strategy):
    #   rolling_mean = stock_price.rolling(window=40).mean()   # min_periods=40 (pandas default)
    #   rolling_std  = stock_price.rolling(window=40).std()    # ddof=1, min_periods=40
    #   lower_band   = rolling_mean - rolling_std * 2
    #   return np.nan_to_num(rolling_mean), np.nan_to_num(lower_band)
    # → bars 0..38: NaN → 0.0 (not partial-window values)
    # Use min_periods=period (full window) then replace NaN with 0.
    ha_tp = ha_typical_price(ha_h, ha_l, ha_c)
    _, cluc_mid, cluc_low = bollinger_bands(ha_tp, 40, 2.0, ddof=1, min_periods=40)
    cluc_mid = np.nan_to_num(cluc_mid, nan=0.0)   # 0.0 for warmup bars — matches FT
    cluc_low = np.nan_to_num(cluc_low, nan=0.0)
    ind["bb_middleband"] = cluc_mid   # used in Fisher exit condition
    ind["bb_lowerband"]  = cluc_low

    # ── RSI family ──────────────────────────────────────────────────────────
    rsi_14  = rsi(close, 14)
    ind["rsi"]      = rsi_14
    ind["rsi_14"]   = rsi_14
    ind["rsi_fast"] = rsi(close, 4)
    ind["rsi_slow"] = rsi(close, 20)
    ind["rsi_84"]   = rsi(close, 84)    # VWAP signal guard
    ind["rsi_112"]  = rsi(close, 112)   # VWAP signal guard

    # ── Fisher transform (RSI-based) ─────────────────────────────────────────
    ind["fisher"] = fisher_from_rsi(rsi_14)

    # ── MFI ─────────────────────────────────────────────────────────────────
    # ind["mfi_14"] = mfi(high, low, close, volume, 14)   # [UNUSED — commented out 2026-03-29]

    # ── CCI ─────────────────────────────────────────────────────────────────
    ind["cci"] = cci(high, low, close, 25)

    # ── RMI (length=17, mom=4) ───────────────────────────────────────────────
    ind["rmi"] = rmi(close, length=17, mom=4)

    # ── Stochastic RSI (15, 20, 2, 2) ───────────────────────────────────────
    srsi_k, srsi_d = stochrsi(close, rsi_period=15, stoch_period=20, smooth_k=2, smooth_d=2)
    ind["srsi_fk"] = srsi_k
    # ind["srsi_fd"] = srsi_d                          # [UNUSED — commented out 2026-03-29]

    # ── CTI (20 bars) ────────────────────────────────────────────────────────
    ind["cti"] = cti(close, period=20)

    # ── EWO — both variants (same formula, called with 50,200) ──────────────
    ewo_arr = ewo_indicator(close, fast=50, slow=200)
    ind["ewo"] = ewo_arr    # NFINext44 uses 'ewo'  (ewo(df,50,200))
    ind["EWO"] = ewo_arr    # NFIX29 uses 'EWO'  (EWO(df,50,200))

    # ── PMAX ────────────────────────────────────────────────────────────────
    pm_arr, pmax_thresh_arr = pmax_indicator(
        open_, high, low, close,
        ha_h, ha_l, ha_c, ha_o,
        ma_period=9, atr_period=10, multiplier=27.0,
    )
    ind["pm"]          = pm_arr
    ind["pmax_thresh"] = pmax_thresh_arr

    # ── Rolling VWAP bands (20-bar, 1σ) ─────────────────────────────────────
    vwap_low, vwap_mid, vwap_high = vwap_rolling_bands(high, low, close, volume, window=20, num_std=1.0)
    ind["vwap_low"]        = vwap_low
    ind["vwap_middleband"] = vwap_mid
    ind["vwap_upperband"]  = vwap_high
    ind["vwap_lowerband"]  = vwap_low   # alias

    # ema_vwap_diff_50 — not used in active signals but kept for reference
    # ind["ema_vwap_diff_50"] = (ind["ema_50"] - vwap_low) / np.where(ind["ema_50"] != 0, ind["ema_50"], 1e-10)  # [UNUSED — commented out 2026-03-29]

    # ── tcp_percent_4 = (rolling_4_open_max - close) / close ────────────────
    ind["tcp_percent_4"] = top_percent_change(open_, close, length=4)

    # ── Rolling 48h max of close (576 bars × 5m = 48h) for VWAP P&D gate ───
    ind["rolling_48h_high"] = rolling_max(close, window=576)

    # ── Volume rolling means (shifted by 1 as in FT: .rolling().mean().shift(1))
    vm12 = np.empty(n)
    vm24 = np.empty(n)
    for i in range(n):
        start12 = max(0, i - 12 + 1)
        start24 = max(0, i - 24 + 1)
        vm12[i] = volume[start12: i + 1].mean()
        vm24[i] = volume[start24: i + 1].mean()
    # shift(1): value at bar i reflects up to bar i-1
    ind["volume_mean_12"] = np.roll(vm12, 1)
    ind["volume_mean_24"] = np.roll(vm24, 1)
    ind["volume_mean_12"][0] = vm12[0]
    ind["volume_mean_24"][0] = vm24[0]

    # ── CMF (5m, 20-period) ──────────────────────────────────────────────────
    ind["cmf"] = cmf(high, low, close, volume, period=20)

    return ind


# ===========================================================================
# compute_all_1h — batch indicator computation for 1h timeframe
# After merging with merge_informative_pair, FT renames these to *_1h.
# We store them with the _1h suffix so data_loader.py can merge directly.
# ===========================================================================

def compute_all_1h(
    open_:  Array,
    high:   Array,
    low:    Array,
    close:  Array,
    volume: Array,
) -> dict[str, Array]:
    """
    Compute all 1h indicators for one pair.
    Returns dict with _1h suffix keys so data_loader merges correctly.
    """
    ind: dict[str, Array] = {}

    # ── 1h Heikin Ashi ──────────────────────────────────────────────────────
    ha_o_1h, ha_h_1h, ha_l_1h, ha_c_1h = heikin_ashi(open_, high, low, close)

    # ── rocr_1h = ROCR(168) of 1h HA close ──────────────────────────────────
    # Freqtrade: ta.ROCR(informative['ha_close'], timeperiod=168)
    ind["rocr_1h"] = rocr(ha_c_1h, period=168)

    # ── roc_1h = ROC(9) of 1h close ─────────────────────────────────────────
    # Freqtrade: ta.ROC(informative, timeperiod=9)  [uses close]
    ind["roc_1h"]  = roc(close, period=9)

    # ── rsi_14_1h = RSI(14) of 1h close ─────────────────────────────────────
    # ind["rsi_14_1h"] = rsi(close, 14)               # [UNUSED — commented out 2026-03-29]

    # ── CMF 1h (20-period) — computed but not actively used in V9 signals ───
    # ind["cmf_1h"] = cmf(high, low, close, volume, period=20)  # [UNUSED — commented out 2026-03-29]

    # ── 1h support level ─────────────────────────────────────────────────────
    ind["sup_level_1h"] = sup_level_1h(low, close, open_)

    # ── 1h Williams %R ───────────────────────────────────────────────────────
    ind["r_480_1h"] = williams_r(high, low, close, period=480)   # NFINext44
    # ind["r_84_1h"]  = williams_r(high, low, close, period=84)  # [UNUSED — commented out 2026-03-29]

    # ── 1h BB — typical price BB(20, 2σ) ────────────────────────────────────
    tp_1h = (high + low + close) / 3.0
    bb_u, bb_m, bb_l = bollinger_bands(tp_1h, 20, 2.0)
    # ind["bb_upperband2_1h"]  = bb_u                  # [UNUSED — commented out 2026-03-29]
    # ind["bb_middleband2_1h"] = bb_m                  # [UNUSED — commented out 2026-03-29]
    # ind["bb_lowerband2_1h"]  = bb_l                  # [UNUSED — commented out 2026-03-29]
    ind["bb_width_1h"]       = bb_width_ratio(bb_u, bb_l, bb_m)

    # ── CTI 1h (40 bars) ─────────────────────────────────────────────────────
    ind["cti_40_1h"] = cti(close, period=40)

    return ind


# ===========================================================================
# Streaming scalar helpers (for Nautilus bar-by-bar mode)
# ===========================================================================

def ema_scalar(arr: Array, period: int) -> float:
    """Return last EMA value from a rolling buffer."""
    return float(ema(arr, period)[-1])


def pmax_scalar(
    open_buf: Array, high_buf: Array, low_buf: Array, close_buf: Array,
    ha_high_buf: Array, ha_low_buf: Array, ha_close_buf: Array, ha_open_buf: Array,
    ma_period: int = 9, atr_period: int = 10, multiplier: float = 27.0,
) -> tuple[float, float]:
    """Return (pm, pmax_thresh) scalars from rolling buffers."""
    pm_arr, thresh_arr = pmax_indicator(
        open_buf, high_buf, low_buf, close_buf,
        ha_high_buf, ha_low_buf, ha_close_buf, ha_open_buf,
        ma_period, atr_period, multiplier,
    )
    return float(pm_arr[-1]), float(thresh_arr[-1])
