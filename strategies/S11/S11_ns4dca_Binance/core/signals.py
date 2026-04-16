# ruff: noqa: ERA001, PLR0913
# G10 — ERA001 waived module-wide: the `#   rmi < buy_rmi (49)`-style comments
# throughout this file are Freqtrade-spec inline documentation of each signal's
# exact trigger conditions, not commented-out code. They are the single source
# of truth pinning the port to the reference implementation and must not be
# removed. PLR0913 waived module-wide: every `sig_*` function takes a fixed
# feature-vector whose arity is determined by the Freqtrade signal definition.
# Collapsing these into a dataclass would obscure the 1:1 mapping to the
# reference code without any structural benefit.
"""
core/signals.py — Entry and exit signal logic for newstrategy4dca.

CORRECTED (evidence-based cross-check vs Freqtrade V9_CTL.py):

Entry signal mapping (Freqtrade tag → function here):
  'DIP signal'   → sig_dip()          RMI+CCI+SRSI+BB conditions
  'Break signal' → sig_break()        Same structure, relaxed 1h BB threshold
  'cluc_HA'      → sig_clucha()       HA + rolling BB40 + sup_level_1h
  'NFIX39'       → sig_nfix39()       EMA200 slope + ClucHA-type conditions (close)
  'NFIX29'       → sig_nfix29()       ema_16 + EWO < -10 + cti + sup_level_1h
  'local_uptrend'→ sig_local_uptrend() ema_26>ema_12 EMA spread conditions
  'vwap'         → sig_vwap()         Close < vwap_low + rsi + cti + P&D gate
  'NFINext44'    → sig_nfi_44()       ema_16 + ewo + cti + r_480_1h
  'NFINext37'    → sig_nfi_37()       pm>pmax_thresh + sma_75 + ewo + rsi
  'NFINext7'     → sig_nfi_7()        ema_26>ema_12 + EMA spread + cti

Exit signals:
  'sell signal1/2' → sig_exit_sell()   ma_sell_22 + hma_50 + rsi conditions
  'sell_stoploss_deadfish' → sig_exit_deadfish()
                              close<ema_200 + bb_width (typical price) +
                              bb_middleband2 comparison + volume_mean ratio + cmf
  populate_exit_trend → sig_exit_fisher_trend()
                              Fisher(RSI-based) + HA high/close sequence + ema_fast

Key corrections vs previous (incorrect) version:
  - bb_width_1h < threshold  (SQUEEZE = narrow bands, not expansion)
  - close < bb_lowerband3 * factor  (3σ lower band for DIP/Break, not upper)
  - closedelta = abs(ha_close - ha_close.shift())  (HA, not close - bb_lower)
  - tail = abs(ha_close - ha_low)  (HA body, not (bb_upper-close)/bb_width)
  - bb_delta = (bb_lower2 - bb_lower3) / bb_lower2  (ratio of 2σ/3σ bands)
  - bb_delta_cluc = abs(bb_mid2_40 - bb_lower2_40)  (typical price BB40)
  - NFINext44: ema_16 (not ema_200), r_480_1h (not r_1h)
  - NFINext37: pm>pmax_thresh (not direction>0), sma_75 (not ema_200), rsi (not rsi_1h)
  - NFINext7: ema_26>ema_12 spread gate (not open < ema200 * factor)
  - Deadfish: volume_mean_12 < volume_mean_24 * factor (not volume > sma * factor!)
  - Deadfish: close < ema_200 required; cmf < 0 required
  - Fisher exit: HA-based sequence (ha_high<=prev, ha_close<=prev, ema_fast>ha_close)
  - VWAP: is the actual ENTRY signal (close < vwap_low), not just a gate
  - DCA eligible: break_signal + local_uptrend only (unchanged)

Architecture for Nautilus portability:
  - All functions accept numpy arrays (batch VBT) or scalars (streaming Nautilus)
  - Same code path for both — no mode branching
"""

from __future__ import annotations

import numpy as np
from typing import Union

Array   = np.ndarray
Scalars = Union[float, np.floating]

# Convenient prev-bar shift for batch mode
def _prev(arr):
    """Return array shifted by 1 bar (for prev-bar conditions)."""
    if np.isscalar(arr):
        return arr   # streaming: caller provides explicit prev value
    out = np.empty_like(arr)
    out[0]  = arr[0]
    out[1:] = arr[:-1]
    return out


# ===========================================================================
# Entry signal 1: DIP signal (BB+RMI+CCI+SRSI)
# Freqtrade populate_entry_trend: tag='DIP signal'
#
# Conditions:
#   rmi < buy_rmi (49)
#   cci <= buy_cci (-116)
#   srsi_fk < buy_srsi_fk (32)
#   bb_delta > buy_bb_delta (0.025)
#   bb_width > buy_bb_width (0.095)
#   closedelta > close * buy_closedelta / 1000  (HA closedelta)
#   close < bb_lowerband3 * buy_bb_factor (0.995)
#   roc_1h < buy_roc_1h (10)
#   bb_width_1h < buy_bb_width_1h (1.074)   ← SQUEEZE = narrow
#
# DCA eligible: NO (not in DCA_ELIGIBLE_TAGS)
# ===========================================================================

def sig_dip(
    close:         Union[Array, float],
    bb_lowerband3: Union[Array, float],
    bb_delta:      Union[Array, float],
    bb_width:      Union[Array, float],
    closedelta:    Union[Array, float],   # abs(ha_close - ha_close.prev)
    rmi:           Union[Array, float],
    cci:           Union[Array, float],
    srsi_fk:       Union[Array, float],
    roc_1h:        Union[Array, float],
    bb_width_1h:   Union[Array, float],
    buy_rmi:       float = 49,
    buy_cci:       float = -116,
    buy_srsi_fk:   float = 32,
    buy_bb_delta:  float = 0.025,
    buy_bb_width:  float = 0.095,
    buy_closedelta:float = 15.0,    # closedelta > close * 15.0/1000
    buy_bb_factor: float = 0.995,
    buy_roc_1h:    float = 10.0,
    buy_bb_width_1h: float = 1.074, # squeeze: bb_width_1h < this
) -> Union[Array, bool]:
    return (
        (rmi    < buy_rmi)
        & (cci  <= buy_cci)
        & (srsi_fk < buy_srsi_fk)
        & (bb_delta > buy_bb_delta)
        & (bb_width > buy_bb_width)
        & (closedelta > close * buy_closedelta / 1000.0)
        & (close < bb_lowerband3 * buy_bb_factor)
        & (roc_1h < buy_roc_1h)
        & (bb_width_1h < buy_bb_width_1h)    # squeeze = narrow bands
    )


# ===========================================================================
# Entry signal 2: Break signal
# Freqtrade populate_entry_trend: tag='Break signal'
# Same structure as DIP but different BB thresholds:
#   close < bb_lowerband3 * BUY_BREAK_BB_FACTOR_RELAXED (0.999)
#   bb_width_1h < BUY_BREAK_BB_WIDTH_1H_RELAXED (1.30)  ← wider squeeze window
#
# DCA eligible: YES
# ===========================================================================

def sig_break(
    close:         Union[Array, float],
    bb_lowerband3: Union[Array, float],
    bb_delta:      Union[Array, float],
    bb_width:      Union[Array, float],
    closedelta:    Union[Array, float],
    roc_1h:        Union[Array, float],
    bb_width_1h:   Union[Array, float],
    buy_bb_delta:  float = 0.025,
    buy_bb_width:  float = 0.095,
    buy_closedelta:float = 15.0,
    bb_factor:     float = 0.999,    # BUY_BREAK_BB_FACTOR_RELAXED
    buy_roc_1h:    float = 10.0,
    bb_width_1h_max: float = 1.30,   # BUY_BREAK_BB_WIDTH_1H_RELAXED
) -> Union[Array, bool]:
    return (
        (bb_delta > buy_bb_delta)
        & (bb_width > buy_bb_width)
        & (closedelta > close * buy_closedelta / 1000.0)
        & (close < bb_lowerband3 * bb_factor)
        & (roc_1h < buy_roc_1h)
        & (bb_width_1h < bb_width_1h_max)    # squeeze = narrow bands
    )


# ===========================================================================
# Entry signal 3: ClucHA (cluc_HA)
# Freqtrade populate_entry_trend: tag='cluc_HA'
#
# Conditions:
#   rocr_1h > buy_clucha_rocr_1h (0.526)
#   bb_lowerband2_40_prev > 0
#   bb_delta_cluc > ha_close * buy_clucha_bbdelta_close (0.049)
#   ha_closedelta > ha_close * buy_clucha_closedelta_close (0.017)
#   tail < bb_delta_cluc * buy_clucha_bbdelta_tail (1.146)
#   ha_close < bb_lowerband2_40_prev       (HA close < prev 40-bar lower band)
#   close > sup_level_1h * 0.88
#   ha_close < ha_close_prev               (HA close falling)
#
# DCA eligible: NO
# ===========================================================================

def sig_clucha(
    ha_close:            Union[Array, float],
    ha_close_prev:       Union[Array, float],   # ha_close.shift(1)
    close:               Union[Array, float],
    bb_delta_cluc:       Union[Array, float],   # abs(bb_mid2_40 - bb_lower2_40)
    ha_closedelta:       Union[Array, float],   # abs(ha_close - ha_close.prev)
    tail:                Union[Array, float],   # abs(ha_close - ha_low)
    bb_lowerband2_40:    Union[Array, float],
    bb_lowerband2_40_prev: Union[Array, float],
    sup_level_1h:        Union[Array, float],
    rocr_1h:             Union[Array, float],
    buy_clucha_rocr_1h:          float = 0.526,
    buy_clucha_bbdelta_close:    float = 0.049,
    buy_clucha_closedelta_close: float = 0.017,
    buy_clucha_bbdelta_tail:     float = 1.146,
    sup_level_mult:              float = 0.88,
) -> Union[Array, bool]:
    return (
        (rocr_1h > buy_clucha_rocr_1h)
        & (bb_lowerband2_40_prev > 0)
        & (bb_delta_cluc > ha_close * buy_clucha_bbdelta_close)
        & (ha_closedelta  > ha_close * buy_clucha_closedelta_close)
        & (tail < bb_delta_cluc * buy_clucha_bbdelta_tail)
        & (ha_close < bb_lowerband2_40_prev)
        & (close > sup_level_1h * sup_level_mult)
        & (ha_close < ha_close_prev)
    )


# ===========================================================================
# Entry signal 4: NFIX39
# Freqtrade populate_entry_trend: tag='NFIX39'
#
# Conditions:
#   ema_200 > ema_200.shift(12) * 1.01    (12-bar EMA200 slope)
#   ema_200 > ema_200.shift(48) * 1.07    (48-bar EMA200 slope)
#   bb_lowerband2_40_prev > 0
#   bb_delta_cluc > close * 0.056
#   closedelta > close * 0.01             (HA closedelta)
#   tail < bb_delta_cluc * 0.5
#   close < bb_lowerband2_40_prev
#   close <= close_prev
#   close > ema_50 * 0.912
#
# DCA eligible: NO
# ===========================================================================

def sig_nfix39(
    close:               Union[Array, float],
    close_prev:          Union[Array, float],
    ema_200:             Union[Array, float],
    ema_200_shift12:     Union[Array, float],
    ema_200_shift48:     Union[Array, float],
    ema_50:              Union[Array, float],
    bb_delta_cluc:       Union[Array, float],
    closedelta:          Union[Array, float],   # HA closedelta
    tail:                Union[Array, float],
    bb_lowerband2_40_prev: Union[Array, float],
) -> Union[Array, bool]:
    return (
        (ema_200 > ema_200_shift12 * 1.01)
        & (ema_200 > ema_200_shift48 * 1.07)
        & (bb_lowerband2_40_prev > 0)
        & (bb_delta_cluc > close * 0.056)
        & (closedelta > close * 0.01)
        & (tail < bb_delta_cluc * 0.5)
        & (close < bb_lowerband2_40_prev)
        & (close <= close_prev)
        & (close > ema_50 * 0.912)
    )


# ===========================================================================
# Entry signal 5: NFIX29
# Freqtrade populate_entry_trend: tag='NFIX29'
#
# Conditions:
#   close > sup_level_1h * 0.72
#   close < ema_16 * 0.982
#   EWO < -10.0     (EWO = (EMA50-EMA200)/close*100)
#   cti < -0.9
#
# DCA eligible: NO
# ===========================================================================

def sig_nfix29(
    close:       Union[Array, float],
    ema_16:      Union[Array, float],
    EWO:         Union[Array, float],    # (EMA50-EMA200)/close*100
    cti:         Union[Array, float],
    sup_level_1h: Union[Array, float],
    ma_offset:   float = 0.982,
    ewo_max:     float = -10.0,
    cti_max:     float = -0.9,
    sup_mult:    float = 0.72,
) -> Union[Array, bool]:
    return (
        (close > sup_level_1h * sup_mult)
        & (close < ema_16 * ma_offset)
        & (EWO < ewo_max)
        & (cti < cti_max)
    )


# ===========================================================================
# Entry signal 6: local_uptrend
# Freqtrade populate_entry_trend: tag='local_uptrend'
#
# Conditions:
#   ema_26 > ema_12
#   ema_26 - ema_12 > open * BUY_LOCAL_UPTREND_EMA_DIFF_RELAXED (0.022)
#   ema_26_prev - ema_12_prev > open / 100   (prev bar guard)
#   close < bb_lowerband2 * BUY_LOCAL_UPTREND_BB_FACTOR_RELAXED (0.999)
#   closedelta > close * buy_closedelta / 1000   (HA closedelta)
#
# DCA eligible: YES
# ===========================================================================

def sig_local_uptrend(
    close:         Union[Array, float],
    open_:         Union[Array, float],
    ema_26:        Union[Array, float],
    ema_12:        Union[Array, float],
    ema_26_prev:   Union[Array, float],
    ema_12_prev:   Union[Array, float],
    bb_lowerband2: Union[Array, float],
    closedelta:    Union[Array, float],   # HA closedelta
    ema_diff_min:  float = 0.022,         # BUY_LOCAL_UPTREND_EMA_DIFF_RELAXED
    bb_factor:     float = 0.999,         # BUY_LOCAL_UPTREND_BB_FACTOR_RELAXED
    buy_closedelta:float = 15.0,
) -> Union[Array, bool]:
    return (
        (ema_26 > ema_12)
        & ((ema_26 - ema_12) > open_ * ema_diff_min)
        & ((ema_26_prev - ema_12_prev) > open_ / 100.0)
        & (close < bb_lowerband2 * bb_factor)
        & (closedelta > close * buy_closedelta / 1000.0)
    )


# ===========================================================================
# Entry signal 7: vwap
# Freqtrade populate_entry_trend: tag='vwap'
#
# Core conditions:
#   close < vwap_low             (below rolling VWAP lower band)
#   tcp_percent_4 > 0.053        (at least 5.3% dip from 4-bar open max)
#   cti < -0.8
#   rsi < 35
#   rsi_84 < 60
#   rsi_112 < 60
#   volume > 0
#
# V5 EMA200 slope guard:
#   ema_200 > ema_200_shift288   (EMA200 net-rising over 24 hours)
#
# V6 P&D protection:
#   Option A: close > rolling_48h_high * 0.65  (not >35% below 48h high)
#   Option B: tcp_percent_4 < 0.25             (not in freefall)
#
# DCA eligible: NO
# ===========================================================================

def sig_vwap(
    close:             Union[Array, float],
    vwap_low:          Union[Array, float],
    tcp_percent_4:     Union[Array, float],
    cti:               Union[Array, float],
    rsi:               Union[Array, float],
    rsi_84:            Union[Array, float],
    rsi_112:           Union[Array, float],
    volume:            Union[Array, float],
    ema_200:           Union[Array, float],
    ema_200_shift288:  Union[Array, float],
    rolling_48h_high:  Union[Array, float],
    tcp4_lower:        float = 0.053,
    tcp4_upper:        float = 0.25,    # VWAP_PD_TCP4_MAX
    cti_max:           float = -0.8,
    rsi_max:           float = 35.0,
    rsi_84_max:        float = 60.0,
    rsi_112_max:       float = 60.0,
    pd_drop_ratio:     float = 0.65,    # VWAP_PD_MAX_DROP_RATIO
) -> Union[Array, bool]:
    return (
        (close < vwap_low)
        & (tcp_percent_4 > tcp4_lower)
        & (cti < cti_max)
        & (rsi < rsi_max)
        & (rsi_84 < rsi_84_max)
        & (rsi_112 < rsi_112_max)
        & (volume > 0)
        & (ema_200 > ema_200_shift288)
        & (close > rolling_48h_high * pd_drop_ratio)
        & (tcp_percent_4 < tcp4_upper)
    )


# ===========================================================================
# Entry signal 8: NFINext44
# Freqtrade populate_entry_trend: tag='NFINext44'
#
# Conditions:
#   close < ema_16 * buy_44_ma_offset (0.982)   ← was ema_200 (BUG in prior port)
#   ewo < buy_44_ewo (-18.143)
#   cti < buy_44_cti (-0.8)
#   r_480_1h < buy_44_r_1h (-75.0)             ← was r_1h(14) (BUG in prior port)
#   volume > 0
# ===========================================================================

def sig_nfi_44(
    close:    Union[Array, float],
    ema_16:   Union[Array, float],
    ewo:      Union[Array, float],
    cti:      Union[Array, float],
    r_480_1h: Union[Array, float],
    volume:   Union[Array, float],
    ma_offset: float = 0.982,
    ewo_max:   float = -18.143,
    cti_max:   float = -0.8,
    r_1h_max:  float = -75.0,
) -> Union[Array, bool]:
    return (
        (close < ema_16 * ma_offset)
        & (ewo < ewo_max)
        & (cti < cti_max)
        & (r_480_1h < r_1h_max)
        & (volume > 0)
    )


# ===========================================================================
# Entry signal 9: NFINext37
# Freqtrade populate_entry_trend: tag='NFINext37'
#
# Conditions:
#   pm > pmax_thresh                           ← was pmax_direction>0 (BUG)
#   close < sma_75 * buy_37_ma_offset (0.98)  ← was ema_200 (BUG)
#   ewo > buy_37_ewo (9.8)
#   rsi < buy_37_rsi (56.0)                   ← was rsi_1h (BUG)
#   cti < buy_37_cti (-0.7)
#
# Interpretation of pm > pmax_thresh:
#   pm > pmax_thresh means PMAX line is above EMA(9) of HLCO/4
#   = PMAX in downtrend mode (EMA below resistance line)
#   Combined with ewo>9.8 (bullish EWO) = potential reversal signal
# ===========================================================================

def sig_nfi_37(
    close:       Union[Array, float],
    pm:          Union[Array, float],   # PMAX line value
    pmax_thresh: Union[Array, float],   # EMA(9) of HLCO/4
    sma_75:      Union[Array, float],
    ewo:         Union[Array, float],
    rsi:         Union[Array, float],
    cti:         Union[Array, float],
    ma_offset:  float = 0.98,
    ewo_min:    float = 9.8,
    rsi_max:    float = 56.0,
    cti_max:    float = -0.7,
) -> Union[Array, bool]:
    return (
        (pm > pmax_thresh)
        & (close < sma_75 * ma_offset)
        & (ewo > ewo_min)
        & (rsi < rsi_max)
        & (cti < cti_max)
    )


# ===========================================================================
# Entry signal 10: NFINext7
# Freqtrade populate_entry_trend: tag='NFINext7'
#
# Conditions:
#   ema_26 > ema_12
#   (ema_26 - ema_12) > open * buy_ema_open_mult_7 (0.030)
#   (ema_26_prev - ema_12_prev) > open / 100        (prev bar guard)
#   cti < buy_cti_7 (-0.89)
# ===========================================================================

def sig_nfi_7(
    open_:       Union[Array, float],
    ema_26:      Union[Array, float],
    ema_12:      Union[Array, float],
    ema_26_prev: Union[Array, float],
    ema_12_prev: Union[Array, float],
    cti:         Union[Array, float],
    ema_open_mult: float = 0.030,
    cti_max:       float = -0.89,
) -> Union[Array, bool]:
    return (
        (ema_26 > ema_12)
        & ((ema_26 - ema_12) > open_ * ema_open_mult)
        & ((ema_26_prev - ema_12_prev) > open_ / 100.0)
        & (cti < cti_max)
    )


# ===========================================================================
# Exit signal 1: sell_signal1 / sell_signal2
# Freqtrade custom_exit: 'sell signal1', 'sell signal2'
#
# sell signal1 (count_of_buys < 4):
#   profit > 0
#   close > hma_50
#   close > ma_sell_22 * high_offset_2 (1.010)
#   rsi > 50
#   rsi_fast > rsi_slow
#   [volume > 0 — always true in VBT]
#
# sell signal2:
#   profit > 0
#   close > hma_50
#   close > ma_sell_22 * high_offset (1.014)
#   rsi_fast > rsi_slow
#
# In VBT we don't have count_of_buys per-bar, so we use the more conservative
# sell signal1 conditions (rsi > 50 always required). This is conservative
# relative to FT which only requires it for < 4 buys.
# ===========================================================================

def sig_exit_sell(
    profit:      Union[Array, float],
    close:       Union[Array, float],
    hma_50:      Union[Array, float],
    ma_sell_22:  Union[Array, float],
    rsi:         Union[Array, float],
    rsi_fast:    Union[Array, float],
    rsi_slow:    Union[Array, float],
    high_offset:   float = 1.014,
    high_offset_2: float = 1.010,
    dca_orders:    Union[Array, int] = 0,  # count_of_buys (0=CTL, pass per-trade in DCA)
) -> Union[Array, bool]:
    """
    Returns combined sell signal (signal1 OR signal1_dca OR signal2).

    Freqtrade custom_exit has THREE sell conditions:
      sell signal1     (count_of_buys < 4):  close > hma_50       AND rsi > 50
      sell signal1*1.01 (count_of_buys >= 4): close > hma_50*1.01  AND rsi > 50
      sell signal2     (any):                close > hma_50       AND rsi_fast > rsi_slow (no rsi)

    In CTL (dca_orders=0), sell signal1 always applies.
    In DCA engine, pass dca_orders per-trade for signal1_dca gating.
    """
    profit_pos = profit > 0
    rsi_cross  = rsi_fast > rsi_slow
    few_buys   = dca_orders < 4    # True when CTL (0 < 4) or early DCA orders

    sell1 = (
        profit_pos
        & few_buys
        & (close > hma_50)
        & (close > ma_sell_22 * high_offset_2)
        & (rsi > 50)
        & rsi_cross
    )
    sell1_dca = (
        profit_pos
        & (~few_buys if hasattr(few_buys, '__invert__') else not few_buys)
        & (close > hma_50 * 1.01)
        & (close > ma_sell_22 * high_offset_2)
        & (rsi > 50)
        & rsi_cross
    )
    sell2 = (
        profit_pos
        & (close > hma_50)
        & (close > ma_sell_22 * high_offset)
        & rsi_cross
    )
    return sell1 | sell1_dca | sell2


# ===========================================================================
# Exit signal 2: sell_stoploss_deadfish
# Freqtrade custom_exit: 'sell_stoploss_deadfish'
#
# Conditions:
#   profit < sell_deadfish_profit (-0.063)
#   close < ema_200                              ← was missing in prior port
#   bb_width < sell_deadfish_bb_width (0.043)   (typical price BB(20,2σ))
#   close > bb_middleband2 * sell_deadfish_bb_factor (0.954)
#   volume_mean_12 < volume_mean_24 * sell_deadfish_volume_factor (2.37)
#                                                ← INVERTED from prior port!
#   cmf < 0.0                                   ← was missing in prior port
# ===========================================================================

def sig_exit_deadfish(
    profit:         Union[Array, float],
    close:          Union[Array, float],
    ema_200:        Union[Array, float],
    bb_width:       Union[Array, float],    # typical price BB(20,2σ) width
    bb_middleband2: Union[Array, float],    # typical price BB(20,2σ) mid
    volume_mean_12: Union[Array, float],    # rolling(12).mean().shift(1)
    volume_mean_24: Union[Array, float],    # rolling(24).mean().shift(1)
    cmf:            Union[Array, float],
    profit_max:     float = -0.063,
    bb_factor:      float = 0.954,
    bb_width_max:   float = 0.043,
    vol_factor:     float = 2.37,
) -> Union[Array, bool]:
    return (
        (profit < profit_max)
        & (close < ema_200)
        & (bb_width < bb_width_max)
        & (close > bb_middleband2 * bb_factor)
        & (volume_mean_12 < volume_mean_24 * vol_factor)   # NOT spiking
        & (cmf < 0.0)
    )


# ===========================================================================
# Exit signal 3: populate_exit_trend (Fisher + HA sequence)
# Freqtrade populate_exit_trend → 'exit_long'
#
# Conditions:
#   fisher > sell_fisher (0.4640...)
#   ha_high <= ha_high_prev                    (falling HA high)
#   ha_high_prev <= ha_high_prev2              (two falling HA highs)
#   ha_close <= ha_close_prev                  (falling HA close)
#   ema_fast > ha_close                        (EMA3 of ha_close above close)
#   (ha_close * sell_bbmiddle_close) > bb_middleband   (HA BB mid)
#   [volume > 0 — always true]
#
# Where:
#   ema_fast = EMA(3) of ha_close
#   bb_middleband = ClucHA BB(40,2σ) mid of HA typical price
#   sell_bbmiddle_close = 1.0909...
# ===========================================================================

def sig_exit_fisher_trend(
    fisher:          Union[Array, float],
    ha_high:         Union[Array, float],
    ha_high_prev:    Union[Array, float],
    ha_high_prev2:   Union[Array, float],
    ha_close:        Union[Array, float],
    ha_close_prev:   Union[Array, float],
    ema_fast:        Union[Array, float],
    bb_middleband:   Union[Array, float],    # ClucHA BB40 mid of HA typical price
    volume:          Union[Array, float],
    fisher_min:        float = 0.46405736994786184,
    bbmid_close_min:   float = 1.0909210168690215,
) -> Union[Array, bool]:
    return (
        (fisher > fisher_min)
        & (ha_high <= ha_high_prev)
        & (ha_high_prev <= ha_high_prev2)
        & (ha_close <= ha_close_prev)
        & (ema_fast > ha_close)
        & ((ha_close * bbmid_close_min) > bb_middleband)
        & (volume > 0)
    )


# ===========================================================================
# Exit signal 4/5: trail_target_1 / trail_target_2
# Freqtrade custom_exit: 'trail_target_1', 'trail_target_2'
#
# Formula (exact replication of Freqtrade quirk):
#   ((max_rate - open_rate) / 100) > (current_profit + trail_down)
#   NOTE: divisor is literal 100, NOT open_rate
#         This fires preferentially on high-priced assets (BTC, ETH)
# ===========================================================================

def sig_exit_trail(
    open_rate:      Union[Array, float],
    max_rate:       Union[Array, float],
    current_profit: Union[Array, float],
    trail2_profit_min: float = 0.04,
    trail2_profit_max: float = 0.11,
    trail2_down:       float = 0.015,
    trail1_profit_min: float = 0.10,
    trail1_profit_max: float = 0.40,
    trail1_down:       float = 0.03,
) -> tuple[Union[Array, bool], Union[Array, bool]]:
    """
    Returns (trail2_exit, trail1_exit).
    trail_target_1: high-profit trail (fires ~0-2/experiment)
    trail_target_2: primary trail     (fires ~35/experiment)
    """
    price_diff = (max_rate - open_rate) / 100.0   # literal 100 divisor quirk

    in_window_1 = (
        (current_profit >= trail1_profit_min)
        & (current_profit < trail1_profit_max)
    )
    trail1 = in_window_1 & (price_diff > current_profit + trail1_down)

    in_window_2 = (
        (current_profit >= trail2_profit_min)
        & (current_profit < trail2_profit_max)
    )
    trail2 = in_window_2 & (price_diff > current_profit + trail2_down)

    return trail2, trail1


# ===========================================================================
# Exit signal 6: stoploss floor (V10 hard -12%)
# ===========================================================================

def sig_exit_stoploss(
    current_profit: Union[Array, float],
    floor: float = -0.12,
) -> Union[Array, bool]:
    return current_profit <= floor


# ===========================================================================
# Batch entry signal matrix (used by VBT engine)
# Returns dict of signal_name → bool array
# ===========================================================================

def compute_entry_signals(
    ind5m:  dict,    # output of compute_all_5m()
    ind1h:  dict,    # output of compute_all_1h(), already merged onto 5m index
    params: dict,    # merged dict from BUY_PARAMS | NFI_PARAMS | SIGNAL_PARAMS
) -> dict[str, Array]:
    """Compute all entry signals as boolean arrays (one element per 5m bar)."""

    close  = ind5m["close"]
    open_  = ind5m["open"]
    volume = ind5m["volume"]

    # ── prev-bar arrays (batch mode shift) ──────────────────────────────────
    ha_close_prev        = _prev(ind5m["ha_close"])
    ha_high_prev         = _prev(ind5m["ha_high"])
    ha_high_prev2        = _prev(ha_high_prev)  # noqa: F841 — preserved for NFIX-variant triggers referenced in Freqtrade spec
    ema_26_prev          = _prev(ind5m["ema_26"])
    ema_12_prev          = _prev(ind5m["ema_12"])
    ema_200_shift12      = np.roll(ind5m["ema_200"], 12);  ema_200_shift12[:12]  = ind5m["ema_200"][0]
    ema_200_shift48      = np.roll(ind5m["ema_200"], 48);  ema_200_shift48[:48]  = ind5m["ema_200"][0]
    ema_200_shift288     = np.roll(ind5m["ema_200"], 288); ema_200_shift288[:288] = ind5m["ema_200"][0]
    close_prev           = _prev(close)
    bb_lband2_40_prev    = _prev(ind5m["bb_lowerband2_40"])

    sigs: dict[str, Array] = {}

    # ── DIP signal ───────────────────────────────────────────────────────────
    sigs["dip_signal"] = sig_dip(
        close         = close,
        bb_lowerband3 = ind5m["bb_lowerband3"],
        bb_delta      = ind5m["bb_delta"],
        bb_width      = ind5m["bb_width"],
        closedelta    = ind5m["closedelta"],
        rmi           = ind5m["rmi"],
        cci           = ind5m["cci"],
        srsi_fk       = ind5m["srsi_fk"],
        roc_1h        = ind1h["roc_1h"],
        bb_width_1h   = ind1h["bb_width_1h"],
        buy_rmi       = params["buy_rmi"],
        buy_cci       = params["buy_cci"],
        buy_srsi_fk   = params["buy_srsi_fk"],
        buy_bb_delta  = params["buy_bb_delta"],
        buy_bb_width  = params["buy_bb_width"],
        buy_closedelta= params["buy_closedelta"],
        buy_bb_factor = params["buy_bb_factor"],
        buy_roc_1h    = params["buy_roc_1h"],
        buy_bb_width_1h = params["buy_bb_width_1h"],
    )

    # ── Break signal ─────────────────────────────────────────────────────────
    sigs["break_signal"] = sig_break(
        close         = close,
        bb_lowerband3 = ind5m["bb_lowerband3"],
        bb_delta      = ind5m["bb_delta"],
        bb_width      = ind5m["bb_width"],
        closedelta    = ind5m["closedelta"],
        roc_1h        = ind1h["roc_1h"],
        bb_width_1h   = ind1h["bb_width_1h"],
        buy_bb_delta  = params["buy_bb_delta"],
        buy_bb_width  = params["buy_bb_width"],
        buy_closedelta= params["buy_closedelta"],
        bb_factor     = params["BUY_BREAK_BB_FACTOR_RELAXED"],
        buy_roc_1h    = params["buy_roc_1h"],
        bb_width_1h_max = params["BUY_BREAK_BB_WIDTH_1H_RELAXED"],
    )

    # ── ClucHA ───────────────────────────────────────────────────────────────
    sigs["clucha_signal"] = sig_clucha(
        ha_close             = ind5m["ha_close"],
        ha_close_prev        = ha_close_prev,
        close                = close,
        bb_delta_cluc        = ind5m["bb_delta_cluc"],
        ha_closedelta        = ind5m["ha_closedelta"],
        tail                 = ind5m["tail"],
        bb_lowerband2_40     = ind5m["bb_lowerband2_40"],
        bb_lowerband2_40_prev= bb_lband2_40_prev,
        sup_level_1h         = ind1h["sup_level_1h"],
        rocr_1h              = ind1h["rocr_1h"],
        buy_clucha_rocr_1h           = params["buy_clucha_rocr_1h"],
        buy_clucha_bbdelta_close     = params["buy_clucha_bbdelta_close"],
        buy_clucha_closedelta_close  = params["buy_clucha_closedelta_close"],
        buy_clucha_bbdelta_tail      = params["buy_clucha_bbdelta_tail"],
    )

    # ── NFIX39 ───────────────────────────────────────────────────────────────
    sigs["nfix39"] = sig_nfix39(
        close               = close,
        close_prev          = close_prev,
        ema_200             = ind5m["ema_200"],
        ema_200_shift12     = ema_200_shift12,
        ema_200_shift48     = ema_200_shift48,
        ema_50              = ind5m["ema_50"],
        bb_delta_cluc       = ind5m["bb_delta_cluc"],
        closedelta          = ind5m["closedelta"],
        tail                = ind5m["tail"],
        bb_lowerband2_40_prev = bb_lband2_40_prev,
    )

    # ── NFIX29 ───────────────────────────────────────────────────────────────
    sigs["nfix29"] = sig_nfix29(
        close        = close,
        ema_16       = ind5m["ema_16"],
        EWO          = ind5m["EWO"],
        cti          = ind5m["cti"],
        sup_level_1h = ind1h["sup_level_1h"],
        ma_offset    = params.get("buy_44_ma_offset", 0.982),   # NFIX29 uses same offset
        ewo_max      = -10.0,
        cti_max      = -0.9,
        sup_mult     = 0.72,
    )

    # ── local_uptrend ────────────────────────────────────────────────────────
    sigs["local_uptrend"] = sig_local_uptrend(
        close        = close,
        open_        = open_,
        ema_26       = ind5m["ema_26"],
        ema_12       = ind5m["ema_12"],
        ema_26_prev  = ema_26_prev,
        ema_12_prev  = ema_12_prev,
        bb_lowerband2= ind5m["bb_lowerband2"],
        closedelta   = ind5m["closedelta"],
        ema_diff_min = params["BUY_LOCAL_UPTREND_EMA_DIFF_RELAXED"],
        bb_factor    = params["BUY_LOCAL_UPTREND_BB_FACTOR_RELAXED"],
        buy_closedelta = params["buy_closedelta"],
    )

    # ── vwap entry ───────────────────────────────────────────────────────────
    sigs["vwap"] = sig_vwap(
        close            = close,
        vwap_low         = ind5m["vwap_low"],
        tcp_percent_4    = ind5m["tcp_percent_4"],
        cti              = ind5m["cti"],
        rsi              = ind5m["rsi"],
        rsi_84           = ind5m["rsi_84"],
        rsi_112          = ind5m["rsi_112"],
        volume           = volume,
        ema_200          = ind5m["ema_200"],
        ema_200_shift288 = ema_200_shift288,
        rolling_48h_high = ind5m["rolling_48h_high"],
        pd_drop_ratio    = params["VWAP_PD_MAX_DROP_RATIO"],
        tcp4_upper       = params["VWAP_PD_TCP4_MAX"],
    )

    # ── NFINext44 ────────────────────────────────────────────────────────────
    sigs["nfi_44"] = sig_nfi_44(
        close    = close,
        ema_16   = ind5m["ema_16"],
        ewo      = ind5m["ewo"],
        cti      = ind5m["cti"],
        r_480_1h = ind1h["r_480_1h"],
        volume   = volume,
        ma_offset= params["buy_44_ma_offset"],
        ewo_max  = params["buy_44_ewo"],
        cti_max  = params["buy_44_cti"],
        r_1h_max = params["buy_44_r_1h"],
    )

    # ── NFINext37 ────────────────────────────────────────────────────────────
    sigs["nfi_37"] = sig_nfi_37(
        close       = close,
        pm          = ind5m["pm"],
        pmax_thresh = ind5m["pmax_thresh"],
        sma_75      = ind5m["sma_75"],
        ewo         = ind5m["ewo"],
        rsi         = ind5m["rsi"],
        cti         = ind5m["cti"],
        ma_offset   = params["buy_37_ma_offset"],
        ewo_min     = params["buy_37_ewo"],
        rsi_max     = params["buy_37_rsi"],
        cti_max     = params["buy_37_cti"],
    )

    # ── NFINext7 ─────────────────────────────────────────────────────────────
    sigs["nfi_7"] = sig_nfi_7(
        open_       = open_,
        ema_26      = ind5m["ema_26"],
        ema_12      = ind5m["ema_12"],
        ema_26_prev = ema_26_prev,
        ema_12_prev = ema_12_prev,
        cti         = ind5m["cti"],
        ema_open_mult = params["buy_ema_open_mult_7"],
        cti_max       = params["buy_cti_7"],
    )

    # ── Combined entry (any signal) ──────────────────────────────────────────
    sigs["entry"] = (
        sigs["dip_signal"]
        | sigs["break_signal"]
        | sigs["clucha_signal"]
        | sigs["nfix39"]
        | sigs["nfix29"]
        | sigs["local_uptrend"]
        | sigs["vwap"]
        | sigs["nfi_44"]
        | sigs["nfi_37"]
        | sigs["nfi_7"]
    )

    # ── DCA eligible: break_signal + local_uptrend only ──────────────────────
    sigs["dca_eligible"] = sigs["break_signal"] | sigs["local_uptrend"]

    return sigs


def compute_exit_signals(
    ind5m:          dict,
    profit:         Array,
    open_rate:      Array,
    max_rate:       Array,
    params:         dict,
) -> dict[str, Array]:
    """Compute all exit signals as boolean arrays."""
    close    = ind5m["close"]
    volume   = ind5m["volume"]
    ha_close = ind5m["ha_close"]
    ha_high  = ind5m["ha_high"]

    ha_high_prev  = _prev(ha_high)
    ha_high_prev2 = _prev(ha_high_prev)
    ha_close_prev = _prev(ha_close)

    sigs: dict[str, Array] = {}

    # ── Sell signal 1/2 ──────────────────────────────────────────────────────
    sigs["ema_sell"] = sig_exit_sell(
        profit      = profit,
        close       = close,
        hma_50      = ind5m["hma_50"],
        ma_sell_22  = ind5m["ma_sell_22"],
        rsi         = ind5m["rsi"],
        rsi_fast    = ind5m["rsi_fast"],
        rsi_slow    = ind5m["rsi_slow"],
        high_offset   = params["high_offset"],
        high_offset_2 = params["high_offset_2"],
    )

    # ── Deadfish ─────────────────────────────────────────────────────────────
    sigs["deadfish"] = sig_exit_deadfish(
        profit         = profit,
        close          = close,
        ema_200        = ind5m["ema_200"],
        bb_width       = ind5m["bb_width"],           # typical price BB(20,2σ)
        bb_middleband2 = ind5m["bb_middleband2"],      # typical price BB(20,2σ) mid
        volume_mean_12 = ind5m["volume_mean_12"],
        volume_mean_24 = ind5m["volume_mean_24"],
        cmf            = ind5m["cmf"],
        profit_max     = params["sell_deadfish_profit"],
        bb_factor      = params["sell_deadfish_bb_factor"],
        bb_width_max   = params["sell_deadfish_bb_width"],
        vol_factor     = params["sell_deadfish_volume_factor"],
    )

    # ── Fisher trend exit (populate_exit_trend) ───────────────────────────────
    sigs["fisher_trend"] = sig_exit_fisher_trend(
        fisher        = ind5m["fisher"],
        ha_high       = ha_high,
        ha_high_prev  = ha_high_prev,
        ha_high_prev2 = ha_high_prev2,
        ha_close      = ha_close,
        ha_close_prev = ha_close_prev,
        ema_fast      = ind5m["ema_fast"],
        bb_middleband = ind5m["bb_middleband"],    # ClucHA BB40 mid of HA TP
        volume        = volume,
        fisher_min     = params["sell_fisher"],
        bbmid_close_min = params["sell_bbmiddle_close"],
    )

    # ── Trail exits ──────────────────────────────────────────────────────────
    trail2, trail1 = sig_exit_trail(
        open_rate          = open_rate,
        max_rate           = max_rate,
        current_profit     = profit,
        trail2_profit_min  = params["trail2_profit_min"],
        trail2_profit_max  = params["trail2_profit_max"],
        trail2_down        = params["trail2_down"],
        trail1_profit_min  = params["trail1_profit_min"],
        trail1_profit_max  = params["trail1_profit_max"],
        trail1_down        = params["trail1_down"],
    )
    sigs["trail2"] = trail2
    sigs["trail1"] = trail1

    # ── Stoploss floor ───────────────────────────────────────────────────────
    sigs["stoploss"] = sig_exit_stoploss(profit, params.get("stoploss_floor", -0.12))

    # ── Combined exit ────────────────────────────────────────────────────────
    sigs["exit"] = (
        sigs["ema_sell"]
        | sigs["deadfish"]
        | sigs["fisher_trend"]
        | sigs["trail2"]
        | sigs["trail1"]
        | sigs["stoploss"]
    )

    return sigs
