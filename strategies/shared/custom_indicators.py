"""Custom indicators wrapping NT-core where possible.

SLBT production port — Phase C0.1.
"""
from nautilus_trader.indicators.averages import ExponentialMovingAverage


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
