"""Tests for strategies.shared.indicator_health."""
import pytest


def test_health_gate_raises_when_indicator_uninitialized():
    """Round 2 D-BLK-1: any indicator failing .initialized after on_start()
    triggers IndicatorHealthError -> fail-fast (no degraded trading)."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.indicator_health import (
        IndicatorHealthError,
        IndicatorRegistry,
        verify_all_initialized,
    )

    reg = IndicatorRegistry()
    ema = ExponentialMovingAverage(20)
    reg.add(symbol="BTCUSDT", name="ema_20", indicator=ema, min_bar_count=20)
    for _ in range(5):
        ema.update_raw(100.0)
    with pytest.raises(IndicatorHealthError) as ei:
        verify_all_initialized(reg)
    msg = str(ei.value)
    assert "ema_20" in msg and "BTCUSDT" in msg


def test_health_gate_passes_when_all_initialized_and_count_met():
    """Happy path: all registered indicators initialized and >= min_bar_count."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.indicator_health import (
        IndicatorRegistry,
        verify_all_initialized,
    )

    reg = IndicatorRegistry()
    ema1 = ExponentialMovingAverage(10)
    ema2 = ExponentialMovingAverage(5)
    reg.add("BTCUSDT", "ema_10", ema1, min_bar_count=10)
    reg.add("ETHUSDT", "ema_5", ema2, min_bar_count=5)
    for _ in range(15):
        ema1.update_raw(100.0)
        ema2.update_raw(200.0)
    # Should not raise.
    verify_all_initialized(reg)


def test_health_gate_enforces_min_bar_count():
    """Indicator can be .initialized=True yet have count < min_bar_count
    (Wilder smoothing not yet stable). Gate must fail."""
    from nautilus_trader.indicators.averages import WilderMovingAverage

    from strategies.shared.indicator_health import (
        IndicatorHealthError,
        IndicatorRegistry,
        verify_all_initialized,
    )

    reg = IndicatorRegistry()
    wma = WilderMovingAverage(14)
    reg.add("BTCUSDT", "wma_14", wma, min_bar_count=28)
    for _ in range(14):
        wma.update_raw(100.0)
    assert wma.initialized  # NT says yes after 14 bars
    with pytest.raises(IndicatorHealthError) as ei:
        verify_all_initialized(reg)
    assert "wma_14" in str(ei.value) and "count=14" in str(ei.value) and "min=28" in str(ei.value)


def test_health_gate_collects_all_failures_not_just_first():
    """The exception message should enumerate every failing indicator so
    operators can see the full picture rather than fix-one-and-rerun."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.indicator_health import (
        IndicatorHealthError,
        IndicatorRegistry,
        verify_all_initialized,
    )

    reg = IndicatorRegistry()
    e1 = ExponentialMovingAverage(20)
    e2 = ExponentialMovingAverage(20)
    e3 = ExponentialMovingAverage(20)
    reg.add("BTCUSDT", "ema_20_a", e1)
    reg.add("ETHUSDT", "ema_20_b", e2)
    reg.add("SOLUSDT", "ema_20_c", e3)
    # None of them have been fed -> all 3 fail.
    with pytest.raises(IndicatorHealthError) as ei:
        verify_all_initialized(reg)
    msg = str(ei.value)
    assert "ema_20_a" in msg
    assert "ema_20_b" in msg
    assert "ema_20_c" in msg
    assert "3" in msg  # failure count surfaced


def test_health_gate_passes_when_min_bar_count_is_none():
    """min_bar_count=None means initialization alone is sufficient."""
    from nautilus_trader.indicators.volatility import BollingerBands

    from strategies.shared.indicator_health import (
        IndicatorRegistry,
        verify_all_initialized,
    )

    reg = IndicatorRegistry()
    bb = BollingerBands(20, 2.0)
    reg.add("BTCUSDT", "bb_20", bb, min_bar_count=None)
    for i in range(20):
        bb.update_raw(101.0 + i * 0.1, 99.0 + i * 0.1, 100.0 + i * 0.1)
    verify_all_initialized(reg)


def test_health_gate_supports_custom_indicators():
    """Custom indicators (EWO, TEMA, etc.) are checked the same way -- as long
    as they expose .initialized, the gate works."""
    from strategies.shared.custom_indicators import EWO
    from strategies.shared.indicator_health import (
        IndicatorHealthError,
        IndicatorRegistry,
        verify_all_initialized,
    )

    reg = IndicatorRegistry()
    ewo = EWO(50, 200)
    reg.add("BTCUSDT", "ewo", ewo)
    # Not enough bars for EWO to initialize (needs >200 closes).
    with pytest.raises(IndicatorHealthError):
        verify_all_initialized(reg)


def test_health_gate_registry_supports_multiple_indicators_per_symbol():
    """One symbol typically registers many indicators (EMA50, EMA200, BB, ATR,
    etc.). The registry stores them under separate names per symbol."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.indicator_health import IndicatorRegistry

    reg = IndicatorRegistry()
    e50 = ExponentialMovingAverage(50)
    e200 = ExponentialMovingAverage(200)
    reg.add("BTCUSDT", "ema_50", e50)
    reg.add("BTCUSDT", "ema_200", e200)
    # Both entries should be enumerable
    names = sorted(name for _, name, _ in reg.items())
    assert names == ["ema_200", "ema_50"]
