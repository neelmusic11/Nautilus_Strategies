"""Custom indicators wrapping NT-core where possible.

SLBT production port — Phase C0.1.
"""
from nautilus_trader.indicators.averages import (
    ExponentialMovingAverage,
    SimpleMovingAverage,
)


class EWO:
    """Elder Wave Oscillator: (EMA(short) - EMA(long)) / divisor * 100."""

    def __init__(self, short_period: int = 50, long_period: int = 200, divisor: str = "close"):
        self._ema_short = ExponentialMovingAverage(short_period)
        self._ema_long = ExponentialMovingAverage(long_period)
        self._divisor = divisor
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return self._ema_short.initialized and self._ema_long.initialized

    def update(self, close: float, low: float) -> float | None:
        self._ema_short.update_raw(close)
        self._ema_long.update_raw(close)
        if not self.initialized:
            return None
        denom = low if self._divisor == "low" else close
        self.value = (self._ema_short.value - self._ema_long.value) / denom * 100.0
        return self.value


class TEMA:
    """Triple Exponential Moving Average: 3*EMA1 - 3*EMA2 + EMA3.

    EMA1 = EMA(close, period); EMA2 = EMA(EMA1, period); EMA3 = EMA(EMA2, period).
    SL-05 MacheteV8b uses TEMA(9); see MacheteV8b_NT.py:511-514.

    Note: SLBT source seeds each stage with the first close; NT-core EMA uses
    its own seeding. Values diverge from SLBT pre-warmup but converge after
    ~3*period bars. The cold-start preload window must cover this.
    """

    def __init__(self, period: int):
        self._ema1 = ExponentialMovingAverage(period)
        self._ema2 = ExponentialMovingAverage(period)
        self._ema3 = ExponentialMovingAverage(period)
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return self._ema1.initialized and self._ema2.initialized and self._ema3.initialized

    def update(self, close: float) -> float | None:
        self._ema1.update_raw(close)
        self._ema2.update_raw(self._ema1.value)
        self._ema3.update_raw(self._ema2.value)
        if not self.initialized:
            return None
        self.value = 3.0 * self._ema1.value - 3.0 * self._ema2.value + self._ema3.value
        return self.value


class AwesomeOscillator:
    """SMA(short, midpoint) - SMA(long, midpoint).

    The standard Bill Williams AO uses midpoint = (high + low) / 2 with
    (short=5, long=34). SL-05 MacheteV8b feeds (open + close) / 2 instead
    (MacheteV8b_NT.py:467). The wrapper is midpoint-agnostic so both
    conventions share the same code.
    """

    def __init__(self, short_period: int = 5, long_period: int = 34):
        self._sma_short = SimpleMovingAverage(short_period)
        self._sma_long = SimpleMovingAverage(long_period)
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return self._sma_short.initialized and self._sma_long.initialized

    def update(self, midpoint: float) -> float | None:
        self._sma_short.update_raw(midpoint)
        self._sma_long.update_raw(midpoint)
        if not self.initialized:
            return None
        self.value = self._sma_short.value - self._sma_long.value
        return self.value
