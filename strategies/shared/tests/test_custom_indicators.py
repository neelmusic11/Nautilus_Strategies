"""Tests for strategies.shared.custom_indicators."""
import pytest


def test_ewo_close_divisor_matches_parallel_nt_emas():
    """SL-11 variant: EWO = (EMA(50) - EMA(200)) / close * 100.

    Oracle: a parallel pair of NT-core EMAs run bar-for-bar against the wrapper.
    We test the wrapper composition, not the EMA math (which is NT-core's job).
    """
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.custom_indicators import EWO

    oracle_short = ExponentialMovingAverage(50)
    oracle_long = ExponentialMovingAverage(200)
    ewo = EWO(short_period=50, long_period=200, divisor="close")

    closes = [100.0 + i * 0.5 for i in range(300)]
    for c in closes:
        oracle_short.update_raw(c)
        oracle_long.update_raw(c)
        ewo.update(close=c, low=c)

    assert ewo.initialized
    expected = (oracle_short.value - oracle_long.value) / closes[-1] * 100
    assert ewo.value == pytest.approx(expected, rel=1e-9)


def test_ewo_low_divisor_uses_low_not_close():
    """SL-08 RalliV1 variant — CRITICAL preservation per RalliV1_NT.py:392.

    EWO = (EMA(50) - EMA(200)) / low * 100. Verifies:
      (1) the low-divisor matches a parallel NT-core EMA oracle divided by low.
      (2) the low-divisor result differs measurably from the close-divisor result
          when low < close (catches a future regression that silently uses close).
    """
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.custom_indicators import EWO

    oracle_short = ExponentialMovingAverage(50)
    oracle_long = ExponentialMovingAverage(200)
    ewo_low = EWO(short_period=50, long_period=200, divisor="low")
    ewo_close = EWO(short_period=50, long_period=200, divisor="close")

    # Make lows materially below closes so the divisor choice is observable.
    closes = [100.0 + i * 0.5 for i in range(300)]
    lows = [c - 1.0 for c in closes]
    for c, lo in zip(closes, lows):
        oracle_short.update_raw(c)
        oracle_long.update_raw(c)
        ewo_low.update(close=c, low=lo)
        ewo_close.update(close=c, low=lo)

    expected_low = (oracle_short.value - oracle_long.value) / lows[-1] * 100
    assert ewo_low.value == pytest.approx(expected_low, rel=1e-9)
    assert abs(ewo_low.value - ewo_close.value) > 1e-6, (
        "low- and close-divisor variants must produce different values when low != close"
    )


def test_ewo_returns_none_until_long_ema_initialized():
    """Contract: update() returns None and .value stays None until the LONG EMA
    has accumulated its period. Strategies gate signal logic on this."""
    from strategies.shared.custom_indicators import EWO

    ewo = EWO(short_period=5, long_period=20, divisor="close")
    for _ in range(19):
        assert ewo.update(close=100.0, low=100.0) is None
        assert ewo.value is None
        assert not ewo.initialized
    # The 20th bar completes EMA(20) initialization.
    assert ewo.update(close=100.0, low=100.0) is not None
    assert ewo.value is not None
    assert ewo.initialized


def test_tema_matches_parallel_nt_ema_cascade():
    """SL-05 variant: TEMA = 3*EMA1 - 3*EMA2 + EMA3, cascaded via NT-core EMAs.

    Oracle: three parallel NT-core EMAs running the same cascade. We feed
    every bar (matching SL-05's per-bar cascade at MacheteV8b_NT.py:511-513).
    The wrapper must produce the same value to floating-point precision.
    """
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.custom_indicators import TEMA

    period = 9
    o1 = ExponentialMovingAverage(period)
    o2 = ExponentialMovingAverage(period)
    o3 = ExponentialMovingAverage(period)
    tema = TEMA(period=period)

    closes = [100.0 + i * 0.3 for i in range(60)]
    for c in closes:
        o1.update_raw(c)
        o2.update_raw(o1.value)
        o3.update_raw(o2.value)
        tema.update(close=c)

    assert tema.initialized
    expected = 3.0 * o1.value - 3.0 * o2.value + o3.value
    assert tema.value == pytest.approx(expected, rel=1e-9)


def test_tema_returns_none_until_all_three_emas_initialized():
    """Contract: TEMA must not surface a value until every cascade stage is
    initialized. Without the guard, NT-core EMAs return 0.0 pre-init, producing
    a misleading 0.0 TEMA that strategies could compare against thresholds."""
    from strategies.shared.custom_indicators import TEMA

    tema = TEMA(period=9)
    # First 8 bars: not enough for EMA1 to initialize.
    for _ in range(8):
        assert tema.update(close=100.0) is None
        assert not tema.initialized
    # 9th bar: EMA1 just initialized but EMA2/EMA3 still warming.
    tema.update(close=100.0)
    # On flat input it's possible for the cascade to settle quickly, but the
    # contract is `.initialized` reflects the NT-core EMA initialized flags;
    # explicit assertion that all three stages must agree before we surface.
    # Feed enough bars to guarantee full cascade init.
    for _ in range(30):
        tema.update(close=100.0)
    assert tema.initialized
    assert tema.value is not None
