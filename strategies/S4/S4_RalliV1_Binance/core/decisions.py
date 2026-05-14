"""Top-level entry/exit decision functions for SL-08 RalliV1.

Reproduces SLBT RalliV1_NT.py:348-447 line-for-line. All entries require
rsi_fast(4) in (4, 35) — universal filter. Group A vs Group B branches on
ema_buy < ema_100 vs ema_buy >= ema_100. Each group has 3 sub-signals
(A1/A2/A3 vs B1/B2/B3). Exit fires via stop, custom-SL tighten, ROI tier,
or signal (with FT confirm_trade_exit guard).
"""
from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
    effective_stop,
    roi_should_exit,
)


def evaluate_entry(
    *,
    close: float,
    ema_buy: float,
    ema_sell: float,
    ema_100: float,
    sma_9: float,
    ewo: float,
    rsi_14: float,
    rsi_4: float,
    low_offset: float,
    low_offset_2: float,
    high_offset: float,
    ewo_high: float,
    ewo_high_2: float,
    ewo_low: float,
    rsi_buy: int,
    rsi_buy_2: int,
) -> str | None:
    """Returns 'A1', 'A2', 'A3', 'B1', 'B2', 'B3', or None.

    SLBT RalliV1_NT.py:393-433. Priority order is A1>A2>A3 within Group A
    and B1>B2>B3 within Group B (first match wins; SLBT uses logical OR so
    short-circuit at first hit is faithful).
    """
    if not (4 < rsi_4 < 35):
        return None
    if not (close < ema_sell * high_offset):
        return None

    if ema_buy < ema_100:
        # Group A
        if sma_9 < ema_buy:
            if close < ema_buy * low_offset and ewo > ewo_high and rsi_14 < rsi_buy_2:
                return "A1"
            if (close < ema_buy * low_offset_2 and ewo > ewo_high_2
                    and rsi_14 < rsi_buy_2 and rsi_14 < 25):
                return "A2"
            if close < ema_buy * low_offset and ewo < ewo_low:
                return "A3"
        return None

    # Group B (ema_buy >= ema_100)
    if close < ema_buy * low_offset and ewo > ewo_high and rsi_14 < rsi_buy:
        return "B1"
    if (close < ema_buy * low_offset_2 and ewo > ewo_high_2
            and rsi_14 < rsi_buy and rsi_14 < 25):
        return "B2"
    if close < ema_buy * low_offset and ewo < ewo_low:
        return "B3"
    return None


def evaluate_exit(
    *,
    close: float,
    entry_price: float,
    bars_held: int,
    ema_sell: float,
    ema_100: float,
    hma_50: float,
    sma_9: float,
    rsi_14: float,
    rsi_4: float,
    rsi_20: float,
    high_offset: float,
    high_offset_2: float,
    stoploss: float,
    custom_sl_bars: int,
    custom_sl_profit: float,
    custom_sl_value: float,
    roi_table: list[tuple[int, float]],
) -> str | None:
    """Returns exit reason or None. Priority: stop / custom_sl -> roi -> signal.

    SLBT lines 305-369:
      - Stop (line 314)
      - Custom-SL tighten (FIX-SL08-B, line 309)
      - ROI tier exit (FIX-SL08-A, lines 326-346)
      - Signal exit A or B (lines 348-369) with rsi_14<45 + hma>ema_100
        suppress guard.
    """
    profit_pct = (close - entry_price) / entry_price

    eff_stop = effective_stop(
        bars_held=bars_held,
        profit_pct=profit_pct,
        stoploss=stoploss,
        custom_sl_bars=custom_sl_bars,
        custom_sl_profit=custom_sl_profit,
        custom_sl_value=custom_sl_value,
    )
    if close <= entry_price * (1.0 - eff_stop):
        return "custom_sl" if eff_stop != stoploss else "stop"

    if roi_should_exit(bars_held=bars_held, profit=profit_pct, roi_table=roi_table):
        return "roi"

    rsi_fast_gt_slow = rsi_4 > rsi_20
    exit_a = (
        hma_50 > ema_100
        and close > sma_9
        and close > ema_sell * high_offset_2
        and rsi_fast_gt_slow
    )
    exit_b = (
        close < ema_100
        and close > ema_sell * high_offset
        and rsi_fast_gt_slow
    )
    suppress = rsi_14 < 45 and hma_50 > ema_100
    if (exit_a or exit_b) and not suppress:
        return "signal"

    return None
