"""Tests for SL-11 entry/exit decision pure functions.

These compose the lower-level helpers (signals.py) into top-level decisions
so the strategy's on_bar method becomes thin orchestration.
"""
import pytest


# ─── evaluate_entry ───────────────────────────────────────────────────────────


def _entry_args(**overrides):
    """Minimal valid Entry 1 scenario; overrides flip individual conditions."""
    base = dict(
        close=98.0,         # below ema_buy * dyn_offset
        ema_buy=100.0,
        dyn_offset_val=0.978,        # close=98.0 < 100.0*0.978=97.8?  -> close > 97.8 fails
        ewo=5.0,            # > ewo_high
        rsi=50,             # < rsi_buy
        health_ok_flag=True,
        ema50_1h=100.0,
        ema200_1h=99.0,     # 50 > 200 (uptrend pair)
        btc_ema50_1h=100.0,
        btc_ema200_1h=99.0, # 50 > 200 (uptrend BTC)
        ewo_high=3.34,
        ewo_low=-17.457,
        rsi_buy=60,
    )
    # Recompute close so it's strictly below ema_buy*dyn_offset for default
    base["close"] = base["ema_buy"] * base["dyn_offset_val"] - 0.01
    base.update(overrides)
    return base


def test_evaluate_entry_returns_entry_1_when_classic_dip_signal_fires():
    """Entry 1: close < ema_buy*dyn_offset AND ewo > ewo_high AND rsi < rsi_buy AND health_ok."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args(ewo=5.0)) == "entry_1"


def test_evaluate_entry_returns_entry_2_when_macro_capitulation_fires():
    """Entry 2: close < ema_buy*dyn_offset AND ewo < ewo_low AND pair-trend up
    AND BTC-trend up AND health_ok."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args(ewo=-20.0)) == "entry_2"


def test_evaluate_entry_returns_none_when_close_above_dyn_offset_band():
    """Both entries gate on close < ema_buy * dyn_offset_val."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    # Push close above the band so both entries fail.
    a = _entry_args()
    a["close"] = a["ema_buy"] * a["dyn_offset_val"] + 0.5
    assert evaluate_entry(**a) is None


def test_evaluate_entry_returns_none_when_ewo_in_dead_zone():
    """ewo between ewo_low and ewo_high: neither entry triggers."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args(ewo=0.0)) is None


def test_evaluate_entry_blocks_entry_1_on_high_rsi():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    # ewo > ewo_high so Entry 2 isn't a candidate; RSI fails Entry 1.
    assert evaluate_entry(**_entry_args(ewo=5.0, rsi=65)) is None


def test_evaluate_entry_blocks_entry_2_on_pair_trend_down():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    # ewo < ewo_low so Entry 1 isn't a candidate; pair ema50_1h <= ema200_1h.
    assert evaluate_entry(**_entry_args(ewo=-20.0, ema50_1h=99.0, ema200_1h=100.0)) is None


def test_evaluate_entry_blocks_entry_2_on_btc_trend_down():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args(ewo=-20.0,
                                        btc_ema50_1h=99.0, btc_ema200_1h=100.0)) is None


def test_evaluate_entry_blocks_entry_2_when_macro_1h_not_ready():
    """Pre-Gate-3: while the 1h/BTC-1h EMAs are still warming, Entry 2 must NOT
    fire even though the (0.0-defaulted) trend values look bullish. Without the
    gate, an uninitialised 200-EMA reads 0.0 → `ema50_1h > 0.0` spuriously True."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    # ewo < ewo_low so only Entry 2 is a candidate; trend values are bullish but
    # macro_1h_ready=False must veto it.
    assert evaluate_entry(**_entry_args(ewo=-20.0, macro_1h_ready=False)) is None
    # Sanity: the SAME args with readiness True DO fire Entry 2.
    assert evaluate_entry(**_entry_args(ewo=-20.0, macro_1h_ready=True)) == "entry_2"


def test_evaluate_entry_1_unaffected_by_macro_1h_not_ready():
    """Entry 1 does not consult the 1h trend, so an unwarmed 1h state must not
    block it — the warmup veto is scoped to Entry 2 only."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args(ewo=5.0, macro_1h_ready=False)) == "entry_1"


def test_evaluate_entry_blocks_both_when_health_fails():
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args(ewo=5.0, health_ok_flag=False)) is None
    assert evaluate_entry(**_entry_args(ewo=-20.0, health_ok_flag=False)) is None


def test_evaluate_entry_prefers_entry_1_when_both_could_fire():
    """If both Entry 1 and Entry 2 are satisfied (ewo > ewo_high doesn't fire
    Entry 2 because Entry 2 needs ewo < ewo_low; these are disjoint), Entry 1
    wins. This test guards the disjointness assumption."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_entry

    # ewo_high == 5, ewo_low == 5 (degenerate config) -> ewo=5.0 fires neither
    # since both predicates are strict.
    a = _entry_args(ewo=5.0, ewo_high=5.0, ewo_low=5.0)
    assert evaluate_entry(**a) is None


# ─── evaluate_exit ────────────────────────────────────────────────────────────


def _exit_args(**overrides):
    """Long-open position with neutral context; overrides drive each tier."""
    base = dict(
        close=100.0,
        ema_sell=100.0, high_offset=1.011,
        entry_price=100.0, peak_price=100.0, bars_held=10,
        stoploss=0.189,
        custom_sl_bars=5, custom_sl_profit=0.001, custom_sl_value=0.005,
        trailing_offset=0.03, trailing_positive=0.005,
        roi_table=[(201, 0.03), (87, 0.086), (40, 0.132), (0, 0.215)],
        time_exit_bars=24, time_exit_profit=-0.01,
    )
    base.update(overrides)
    return base


def test_evaluate_exit_fires_stop_on_deep_drawdown():
    """close <= entry * (1 - stoploss) -> 'stop' (when no tighten triggered)."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=80.0, bars_held=3, entry_price=100.0)
    assert evaluate_exit(**a) == "stop"


def test_evaluate_exit_fires_custom_sl_after_tighten_window():
    """After custom_sl_bars and profit < custom_sl_profit, the tighten kicks in.
    close=99.0 -> profit_pct=-0.01 -> within tightened stop of 0.005."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=99.0, bars_held=10, entry_price=100.0)
    # entry * (1 - 0.005) = 99.5, close=99.0 <= 99.5 -> tighten fires.
    assert evaluate_exit(**a) == "custom_sl"


def test_evaluate_exit_fires_trail_stop_when_arms_and_pulls_back():
    """profit>=trailing_offset arms trail; close < peak*(1-trailing_positive) fires."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=104.0, entry_price=100.0, peak_price=105.0, bars_held=10)
    assert evaluate_exit(**a) == "trail_stop"


def test_evaluate_exit_fires_roi_when_long_held_at_modest_profit():
    """200 bars held + 10% profit -> hits the (87, 0.086) tier -> roi."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=110.0, entry_price=100.0, peak_price=110.0, bars_held=200)
    # trail not armed (profit=10%, trail_offset=3% -> armed; peak=110 so close=peak -> no pullback)
    # trail_level = 110*(1-0.005) = 109.45; close=110 > 109.45 -> trail doesn't fire.
    # ROI tier (87, 0.086) -> bars=200>=87, profit=0.10>=0.086 -> roi.
    assert evaluate_exit(**a) == "roi"


def test_evaluate_exit_fires_time_exit_after_window_in_drawdown():
    """bars_held >= time_exit_bars AND profit <= time_exit_profit -> time_exit."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=98.5, entry_price=100.0, peak_price=100.0,
                   bars_held=25, custom_sl_bars=999)   # disable custom_sl path
    # profit_pct = -0.015, time_exit_profit = -0.01, bars >= 24 -> time_exit.
    # stop: close=98.5 > entry*(1-stoploss)=81.1 -> no stop.
    assert evaluate_exit(**a) == "time_exit"


def test_evaluate_exit_fires_signal_when_close_above_ema_sell_band():
    """close > ema_sell * high_offset -> 'signal' exit."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=110.0, ema_sell=100.0, high_offset=1.011,
                   entry_price=100.0, peak_price=110.0, bars_held=2,
                   roi_table=[(0, 999.0)])     # huge ROI -> can't fire
    # close=110 > 100*1.011=101.1 -> signal exit.
    # trail: profit=0.10, trail_offset=0.03 -> armed; peak=110, trail_level=109.45; close=110>109.45 -> no fire.
    # roi: thresh (0, 999.0) -> profit 0.10 < 999.0 -> no fire.
    assert evaluate_exit(**a) == "signal"


def test_evaluate_exit_returns_none_when_no_exit_condition_met():
    """Modest profit, recent entry, close in band -> hold."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=100.5, entry_price=100.0, peak_price=100.5, bars_held=2)
    assert evaluate_exit(**a) is None


def test_evaluate_exit_stop_takes_precedence_over_signal():
    """Both 'stop' and 'signal' could fire simultaneously; the order is
    stop -> custom_sl -> trail -> roi -> time -> signal. Stop wins."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.decisions import evaluate_exit

    a = _exit_args(
        close=80.0,         # would also satisfy "close > ema_sell*high_offset" if ema_sell was tiny
        ema_sell=70.0, high_offset=1.011,    # 70*1.011 = 70.77; close=80 > 70.77 -> would-be signal exit
        entry_price=100.0, peak_price=100.0, bars_held=3,
    )
    assert evaluate_exit(**a) == "stop"
