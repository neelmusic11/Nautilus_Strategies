"""Top-level entry/exit decision functions for SL-11.

Both are pure: they take a snapshot of state + config thresholds and return
a string tag (entry tag or exit reason) or None. The strategy's on_bar
constructs the snapshot from its per-symbol state and routes orders based
on the returned tag.

Composes the lower-level helpers from `signals.py`.
"""
from strategies.S5.S5_ElliotV5HO_30m_Binance.core.signals import (
    effective_stop,
    roi_should_exit,
    time_exit_triggered,
    trailing_stop_triggered,
)


def evaluate_entry(
    *,
    close: float,
    ema_buy: float,
    dyn_offset_val: float,
    ewo: float,
    rsi: float,
    health_ok_flag: bool,
    ema50_1h: float,
    ema200_1h: float,
    btc_ema50_1h: float,
    btc_ema200_1h: float,
    ewo_high: float,
    ewo_low: float,
    rsi_buy: int,
    macro_1h_ready: bool = True,
) -> str | None:
    """SLBT lines 510-555. Returns 'entry_1', 'entry_2', or None.

    Entry 1 (classic dip):
        close < ema_buy * dyn_offset_val
        AND ewo > ewo_high
        AND rsi < rsi_buy
        AND health_ok_flag
    Entry 2 (macro capitulation; requires uptrend confirmation):
        close < ema_buy * dyn_offset_val
        AND ewo < ewo_low
        AND macro_1h_ready                (1h + BTC-1h EMAs all initialised)
        AND ema50_1h > ema200_1h          (pair-trend uptick)
        AND btc_ema50_1h > btc_ema200_1h  (BTC-trend uptick)
        AND health_ok_flag

    ``macro_1h_ready`` fails Entry 2 CLOSED while the 1h/BTC-1h EMAs are still
    warming. Without it, an uninitialised slower EMA reads as 0.0 at the call
    site, so ``ema50_1h > ema200_1h`` (or the BTC pair) is spuriously True
    (``positive > 0.0``) and Entry 2's trend confirmation evaporates during
    warmup. Entry 1 does not consult the 1h trend, so it is unaffected.
    """
    price_in_band = close < ema_buy * dyn_offset_val

    if (
        price_in_band
        and ewo > ewo_high
        and rsi < rsi_buy
        and health_ok_flag
    ):
        return "entry_1"

    if (
        price_in_band
        and ewo < ewo_low
        and macro_1h_ready
        and ema50_1h > ema200_1h
        and btc_ema50_1h > btc_ema200_1h
        and health_ok_flag
    ):
        return "entry_2"

    return None


def evaluate_exit(
    *,
    close: float,
    ema_sell: float,
    high_offset: float,
    entry_price: float,
    peak_price: float,
    bars_held: int,
    stoploss: float,
    custom_sl_bars: int,
    custom_sl_profit: float,
    custom_sl_value: float,
    trailing_offset: float,
    trailing_positive: float,
    roi_table: list[tuple[int, float]],
    time_exit_bars: int,
    time_exit_profit: float,
) -> str | None:
    """SLBT lines 450-503. Returns exit reason or None.

    Priority (first match wins):
        'stop' / 'custom_sl' -> deep drawdown beyond effective stop
        'trail_stop'         -> trail armed and close pulled back
        'roi'                -> bar-tier ROI tier satisfied
        'time_exit'          -> held past window with drawdown
        'signal'             -> close > ema_sell * high_offset (mean-reversion)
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

    if trailing_stop_triggered(
        profit_pct=profit_pct,
        peak=peak_price,
        close=close,
        trail_offset=trailing_offset,
        trail_positive=trailing_positive,
    ):
        return "trail_stop"

    if roi_should_exit(
        bars_held=bars_held, profit=profit_pct, roi_table=roi_table
    ):
        return "roi"

    if time_exit_triggered(
        bars_held=bars_held,
        profit_pct=profit_pct,
        time_exit_bars=time_exit_bars,
        time_exit_profit=time_exit_profit,
    ):
        return "time_exit"

    if close > ema_sell * high_offset:
        return "signal"

    return None
