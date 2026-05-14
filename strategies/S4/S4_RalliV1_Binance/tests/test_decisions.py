"""Tests for SL-08 entry/exit decision pure functions (core/decisions.py)."""
import pytest


# ─── evaluate_entry ───────────────────────────────────────────────────────────


def _entry_args(**overrides):
    """Default scenario satisfies B1 (Group B because ema_buy >= ema_100):
      close < ema_buy * low_offset (band)
      ewo > ewo_high (positive momentum)
      rsi_14 < rsi_buy (oversold)
      rsi_fast (4 < x < 35)
      close < ema_sell * high_offset (sell-side gate)
    """
    base = dict(
        close=97.0,
        ema_buy=100.0,
        ema_sell=100.0,
        ema_100=99.0,         # ema_buy(100) > ema_100(99) -> Group B
        sma_9=99.5,
        ewo=5.0,              # > ewo_high
        rsi_14=50,
        rsi_4=15,             # passes 4 < x < 35
        low_offset=0.975,
        low_offset_2=0.955,
        high_offset=0.991,
        ewo_high=2.327,
        ewo_high_2=-2.327,
        ewo_low=-20.988,
        rsi_buy=60,
        rsi_buy_2=45,
    )
    base.update(overrides)
    return base


def test_evaluate_entry_returns_b1_when_classic_group_b_dip_fires():
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args()) == "B1"


def test_evaluate_entry_returns_b2_for_deeper_oversold_with_rsi_below_25():
    """B2 requires the deeper low_offset_2 band, ewo_high_2 floor,
    rsi_14 < rsi_buy AND rsi_14 < 25."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_entry

    a = _entry_args(close=94.0, ewo=0.0, rsi_14=20)
    # close=94 < ema_buy(100)*low_offset_2(0.955)=95.5 ✓
    # ewo=0 > ewo_high_2(-2.327) ✓; ewo=0 < ewo_high(2.327) so NOT B1.
    # rsi=20 < rsi_buy(60) AND rsi<25 ✓
    assert evaluate_entry(**a) == "B2"


def test_evaluate_entry_returns_b3_for_macro_capitulation():
    """B3: ewo < ewo_low; no RSI gate; close in primary band."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_entry

    a = _entry_args(ewo=-25.0, rsi_14=70)   # high RSI ok for B3
    assert evaluate_entry(**a) == "B3"


def test_evaluate_entry_returns_a1_in_group_a():
    """Group A: ema_buy < ema_100. A1 same as B1 + sma_9 < ema_buy +
    rsi_14 < rsi_buy_2 (45)."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_entry

    a = _entry_args(ema_100=110.0, rsi_14=40)
    # ema_buy(100) < ema_100(110) -> Group A
    # sma_9(99.5) < ema_buy(100) ✓
    # rsi(40) < rsi_buy_2(45) ✓
    assert evaluate_entry(**a) == "A1"


def test_evaluate_entry_returns_none_when_rsi_fast_outside_4_to_35():
    """RSI(4) filter is universal for all 6 entries."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args(rsi_4=2)) is None    # too cold
    assert evaluate_entry(**_entry_args(rsi_4=40)) is None   # too hot


def test_evaluate_entry_returns_none_when_close_above_sell_band():
    """All entries require close < ema_sell * high_offset."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_entry

    # close=100 ; ema_sell*0.991 = 99.1 -> close > 99.1 fails
    assert evaluate_entry(**_entry_args(close=100.0)) is None


def test_evaluate_entry_returns_none_in_group_a_when_sma9_above_ema_buy():
    """A1/A2/A3 all require sma_9 < ema_buy."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_entry

    a = _entry_args(ema_100=110.0, sma_9=101.0, rsi_14=40)
    # Group A but sma_9 > ema_buy -> no A* fires.
    assert evaluate_entry(**a) is None


def test_evaluate_entry_returns_none_when_rsi_above_rsi_buy_for_b1():
    """B1 requires rsi_14 < rsi_buy. With rsi_14 above the threshold and
    not below 25, B2 is also blocked; B3 needs ewo<ewo_low."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_entry

    assert evaluate_entry(**_entry_args(rsi_14=70)) is None


# ─── evaluate_exit ────────────────────────────────────────────────────────────


def _exit_args(**overrides):
    """Neutral open position: no exit fires by default."""
    base = dict(
        close=100.0,
        entry_price=100.0,
        bars_held=10,
        ema_sell=100.0,
        ema_100=99.0,
        hma_50=98.0,
        sma_9=99.5,
        rsi_14=50,
        rsi_4=50,
        rsi_20=50,
        high_offset=0.991,
        high_offset_2=0.997,
        stoploss=0.30,
        custom_sl_bars=28,
        custom_sl_profit=0.001,
        custom_sl_value=0.005,
        roi_table=[(201, 0.0), (87, 0.018), (40, 0.032), (0, 0.04)],
    )
    base.update(overrides)
    return base


def test_evaluate_exit_fires_stop_on_deep_drawdown():
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=65.0, entry_price=100.0, bars_held=3)
    # -35% > 30% stoploss -> 'stop'
    assert evaluate_exit(**a) == "stop"


def test_evaluate_exit_fires_custom_sl_after_28_bars_low_profit():
    """FIX-SL08-B: after 28 bars with profit < 0.1%, stop tightens to 0.5%.
    close=99.4 -> profit=-0.6% -> below tightened stop."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=99.4, entry_price=100.0, bars_held=30)
    assert evaluate_exit(**a) == "custom_sl"


def test_evaluate_exit_fires_roi_at_initial_4pct_tier_in_first_40_bars():
    """FIX-SL08-A: ROI tier 0 = 4% min profit. close=104.5 -> profit=4.5%."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=104.5, entry_price=100.0, bars_held=10)
    assert evaluate_exit(**a) == "roi"


def test_evaluate_exit_fires_roi_at_201_breakeven_tier():
    """ROI tier 201 = 0.0% (breakeven). After 201+ bars, any profit triggers."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=100.5, entry_price=100.0, bars_held=210)
    assert evaluate_exit(**a) == "roi"


def test_evaluate_exit_fires_signal_a_when_hma_above_ema_100_and_rsi_fast_above_slow():
    """Exit A: hma_50 > ema_100 AND close > sma_9 AND close > ema_sell*0.997
    AND rsi_fast > rsi_slow."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_exit

    a = _exit_args(
        close=100.5, hma_50=101.0, ema_100=99.0, sma_9=99.0,
        ema_sell=100.0, rsi_4=60, rsi_20=50, rsi_14=55,
        bars_held=2,
        roi_table=[(201, 999.0), (87, 999.0), (40, 999.0), (0, 999.0)],  # disable roi
    )
    # close(100.5) > ema_sell(100)*0.997=99.7 ✓
    # rsi_14=55 NOT < 45 -> no suppress
    assert evaluate_exit(**a) == "signal"


def test_evaluate_exit_suppresses_signal_when_rsi_below_45_and_hma_above_ema_100():
    """FT confirm_trade_exit guard: rsi_14 < 45 AND hma_50 > ema_100 -> hold."""
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_exit

    a = _exit_args(
        close=100.5, hma_50=101.0, ema_100=99.0, sma_9=99.0,
        ema_sell=100.0, rsi_4=60, rsi_20=50, rsi_14=40,    # rsi_14 < 45
        bars_held=2,
        roi_table=[(201, 999.0), (87, 999.0), (40, 999.0), (0, 999.0)],
    )
    assert evaluate_exit(**a) is None   # suppressed


def test_evaluate_exit_returns_none_on_neutral_position():
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_exit

    a = _exit_args(close=100.2, bars_held=5,
                   roi_table=[(201, 999.0), (87, 999.0), (40, 999.0), (0, 999.0)])
    assert evaluate_exit(**a) is None


def test_evaluate_exit_stop_takes_precedence_over_signal():
    from strategies.S4.S4_RalliV1_Binance.core.decisions import evaluate_exit

    a = _exit_args(
        close=65.0,        # well below stop trigger AND above ema_sell*0.997 conceivably
        entry_price=100.0, bars_held=3,
        ema_sell=60.0, hma_50=70.0, ema_100=68.0, sma_9=64.0,
        rsi_4=60, rsi_20=50,
    )
    assert evaluate_exit(**a) == "stop"
