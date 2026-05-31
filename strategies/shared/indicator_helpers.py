"""Typed value accessor + readiness checks for NT-core + custom indicators.

Phase C0.2 — plugs Round 1 A-HIGH-2 (NT-core indicator output attribute names
are not uniform: `.value` for scalar averages/momentum, `.upper/.middle/.lower`
for Bollinger/Donchian, `.value_k/.value_d` for Stochastics, etc.).
"""
from nautilus_trader.indicators.averages import (
    ExponentialMovingAverage,
    HullMovingAverage,
    SimpleMovingAverage,
    WeightedMovingAverage,
    WilderMovingAverage,
)
from nautilus_trader.indicators.momentum import (
    CommodityChannelIndex,
    RateOfChange,
    RelativeStrengthIndex,
    Stochastics,
)
from nautilus_trader.indicators.trend import (
    DirectionalMovement,
    IchimokuCloud,
    MovingAverageConvergenceDivergence,
)
from nautilus_trader.indicators.volatility import (
    AverageTrueRange,
    BollingerBands,
    DonchianChannel,
)

_SCALAR = ("value",)
_BANDS = ("upper", "middle", "lower")
_STOCH = ("value_k", "value_d")
_DM = ("pos", "neg")
_ICHIMOKU = (
    "tenkan_sen",
    "kijun_sen",
    "senkou_span_a",
    "senkou_span_b",
    "chikou_span",
)

_ATTRS: dict[type, tuple[str, ...]] = {
    ExponentialMovingAverage: _SCALAR,
    SimpleMovingAverage: _SCALAR,
    HullMovingAverage: _SCALAR,
    WeightedMovingAverage: _SCALAR,
    WilderMovingAverage: _SCALAR,
    RelativeStrengthIndex: _SCALAR,
    RateOfChange: _SCALAR,
    CommodityChannelIndex: _SCALAR,
    AverageTrueRange: _SCALAR,
    MovingAverageConvergenceDivergence: _SCALAR,
    BollingerBands: _BANDS,
    DonchianChannel: _BANDS,
    Stochastics: _STOCH,
    DirectionalMovement: _DM,
    IchimokuCloud: _ICHIMOKU,
}


def get_indicator_value(ind):
    """Return the indicator's output: scalar for single-value indicators,
    tuple for multi-attribute ones (BB, DC, Stoch, DM, Ichimoku).

    Falls back to `.value` for unregistered classes (covers our custom
    indicators like EWO/TEMA/AO/CTI/CMF/TCP/ChandelierStop).

    Returns None when the indicator is not yet initialized.
    """
    if not getattr(ind, "initialized", False):
        return None
    attrs = _ATTRS.get(type(ind))
    if attrs is None:
        return getattr(ind, "value", None)
    if len(attrs) == 1:
        return getattr(ind, attrs[0])
    return tuple(getattr(ind, a) for a in attrs)


def is_indicator_ready(ind, min_bar_count: int | None = None) -> bool:
    """Return True iff `ind.initialized` AND (when supplied) the indicator's
    `count` is at least `min_bar_count`.

    Use min_bar_count = 2*period for Wilder-smoothed indicators (RSI, ATR)
    where `.initialized` flips after N bars but the smoothing is still
    transient — backtests have shown ~2*period bars are needed for stable
    output.

    Indicators without a `count` attribute (BB, DC, ATR) ignore the
    min_bar_count argument; the caller is trusted on initialization length.
    """
    if not getattr(ind, "initialized", False):
        return False
    if min_bar_count is None:
        return True
    count = getattr(ind, "count", None)
    if count is None:
        return True
    return count >= min_bar_count
