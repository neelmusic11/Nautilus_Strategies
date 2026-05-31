"""Tests for strategies.shared.indicator_helpers."""
import math

import pytest


def test_get_indicator_value_returns_scalar_for_ema():
    """Single-attribute indicator -> scalar."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.indicator_helpers import get_indicator_value

    ema = ExponentialMovingAverage(5)
    for i in range(20):
        ema.update_raw(100.0 + i * 0.5)
    assert get_indicator_value(ema) == pytest.approx(ema.value, rel=0, abs=0)


def test_get_indicator_value_returns_tuple_for_bollinger_bands():
    """Multi-attribute indicator -> (upper, middle, lower) tuple."""
    from nautilus_trader.indicators.volatility import BollingerBands

    from strategies.shared.indicator_helpers import get_indicator_value

    bb = BollingerBands(20, 2.0)
    for i in range(30):
        c = 100.0 + math.sin(i * 0.3) * 2.0
        bb.update_raw(c + 0.5, c - 0.5, c)
    upper, middle, lower = get_indicator_value(bb)
    assert lower < middle < upper


def test_get_indicator_value_returns_tuple_for_donchian_channel():
    """DC -> (upper, middle, lower)."""
    from nautilus_trader.indicators.volatility import DonchianChannel

    from strategies.shared.indicator_helpers import get_indicator_value

    dc = DonchianChannel(20)
    for i in range(30):
        dc.update_raw(100.0 + i, 99.0 + i)
    upper, middle, lower = get_indicator_value(dc)
    assert lower < middle < upper


def test_get_indicator_value_returns_tuple_for_stochastics():
    """Stochastics -> (value_k, value_d)."""
    from nautilus_trader.indicators.momentum import Stochastics

    from strategies.shared.indicator_helpers import get_indicator_value

    stoch = Stochastics(period_k=5, period_d=3, slowing=1)
    for i in range(20):
        c = 100.0 + 2.0 * math.sin(i * 0.3)
        stoch.update_raw(c + 0.5, c - 0.5, c)
    k, d = get_indicator_value(stoch)
    assert 0.0 <= k <= 100.0
    assert 0.0 <= d <= 100.0


def test_get_indicator_value_returns_none_when_not_initialized():
    """Pre-init -> None regardless of indicator class."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage
    from nautilus_trader.indicators.volatility import BollingerBands

    from strategies.shared.indicator_helpers import get_indicator_value

    ema = ExponentialMovingAverage(20)
    assert get_indicator_value(ema) is None
    bb = BollingerBands(20, 2.0)
    assert get_indicator_value(bb) is None


def test_get_indicator_value_returns_tuple_for_directional_movement():
    """DirectionalMovement -> (pos, neg) per plan §2.7.1."""
    from nautilus_trader.indicators.trend import DirectionalMovement

    from strategies.shared.indicator_helpers import get_indicator_value

    dm = DirectionalMovement(14)
    for i in range(40):
        c = 100.0 + math.sin(i * 0.25) * 3.0
        dm.update_raw(c + 0.7, c - 0.7)
    pos, neg = get_indicator_value(dm)
    assert pos >= 0 and neg >= 0


def test_get_indicator_value_returns_tuple_for_ichimoku():
    """IchimokuCloud -> (tenkan, kijun, senkou_a, senkou_b, chikou)."""
    from nautilus_trader.indicators.trend import IchimokuCloud

    from strategies.shared.indicator_helpers import get_indicator_value

    ic = IchimokuCloud(20, 60, 120, 30)
    for i in range(180):
        h = 100.0 + i * 0.05 + 0.3
        l = 100.0 + i * 0.05 - 0.3
        c = 100.0 + i * 0.05
        ic.update_raw(h, l, c)
    result = get_indicator_value(ic)
    assert isinstance(result, tuple) and len(result) == 5


def test_get_indicator_value_falls_back_to_value_for_custom_classes():
    """Unregistered classes fall back to `.value` (covers our custom indicators
    like EWO, TEMA, AO, CTI, CMF, TCP, ChandelierStop)."""
    from strategies.shared.custom_indicators import EWO
    from strategies.shared.indicator_helpers import get_indicator_value

    ewo = EWO(50, 200, divisor="close")
    for i in range(300):
        ewo.update(close=100.0 + i * 0.4, low=99.5 + i * 0.4)
    assert get_indicator_value(ewo) == pytest.approx(ewo.value, rel=0, abs=0)


def test_is_indicator_ready_true_after_initialization():
    """No min_bar_count: True iff .initialized=True."""
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.indicator_helpers import is_indicator_ready

    ema = ExponentialMovingAverage(10)
    assert is_indicator_ready(ema) is False
    for _ in range(10):
        ema.update_raw(100.0)
    assert is_indicator_ready(ema) is True


def test_is_indicator_ready_enforces_min_bar_count_for_wilder():
    """For Wilder-smoothed indicators (RSI, ATR), .initialized flips after
    `period` bars but smoothing is still transient. min_bar_count=2*period
    enforces a more conservative readiness."""
    from nautilus_trader.indicators.averages import WilderMovingAverage

    from strategies.shared.indicator_helpers import is_indicator_ready

    # WilderMovingAverage exposes both `.initialized` and `.count`.
    wma = WilderMovingAverage(14)
    for _ in range(14):
        wma.update_raw(100.0)
    assert is_indicator_ready(wma) is True  # default readiness
    assert is_indicator_ready(wma, min_bar_count=28) is False  # stricter

    for _ in range(20):
        wma.update_raw(100.5)
    assert is_indicator_ready(wma, min_bar_count=28) is True


def test_is_indicator_ready_without_count_attr_just_checks_initialized():
    """Some indicators (BB, DC, ATR) lack a `count` attribute. When the caller
    passes min_bar_count but `count` is missing, the check falls back to
    `.initialized` only (safe — assumes caller knows what they want)."""
    from nautilus_trader.indicators.volatility import BollingerBands

    from strategies.shared.indicator_helpers import is_indicator_ready

    bb = BollingerBands(20, 2.0)
    assert is_indicator_ready(bb) is False
    for i in range(20):
        bb.update_raw(100.0 + i * 0.1, 99.0 + i * 0.1, 100.0 + i * 0.1)
    assert is_indicator_ready(bb) is True
    # min_bar_count requested but BB has no `count` — should still pass.
    assert is_indicator_ready(bb, min_bar_count=40) is True
