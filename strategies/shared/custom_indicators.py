"""Custom indicators wrapping NT-core where possible.

SLBT production port — Phase C0.1.
"""
import math
from collections import deque

import numpy as np

from nautilus_trader.indicators.averages import (
    ExponentialMovingAverage,
    MovingAverageType,
    SimpleMovingAverage,
)
from nautilus_trader.indicators.trend import MovingAverageConvergenceDivergence
from nautilus_trader.indicators.volatility import (
    AverageTrueRange,
    BollingerBands,
    DonchianChannel,
)


class EWO:
    """Elder Wave Oscillator: (EMA(short) - EMA(long)) / divisor * 100.

    Divisor modes:
      - ``"close"`` (default): divide by the current bar's close.
      - ``"low"``: divide by the current bar's low.
      - ``"prev_low"``: divide by the PREVIOUS bar's low. This is the
        canonical RalliV1 convention per the strategy_league NT-V3
        backtest at ``research_NTC/strategy_league/strategies/RalliV1_NT.py:362``
        (``ewo = (ema50 - ema200) / st.prev_low * 100``). Required for
        P7-F LIVE/BACKTEST parity on S4 RalliV1. Returns ``None`` on the
        first bar after the EMAs are initialised (no prev_low yet); the
        previous-bar low is captured at the end of each update.
    """

    _VALID_DIVISORS = ("close", "low", "prev_low")

    def __init__(self, short_period: int = 50, long_period: int = 200, divisor: str = "close"):
        if divisor not in self._VALID_DIVISORS:
            raise ValueError(
                f"divisor must be one of {self._VALID_DIVISORS}, got {divisor!r}"
            )
        self._ema_short = ExponentialMovingAverage(short_period)
        self._ema_long = ExponentialMovingAverage(long_period)
        self._divisor = divisor
        # P7-F prev_low state: prior bar's low captured at end of update().
        # None until at least one update() has run with the EMAs initialised.
        self._prev_low: float | None = None
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return self._ema_short.initialized and self._ema_long.initialized

    def update(self, close: float, low: float) -> float | None:
        self._ema_short.update_raw(close)
        self._ema_long.update_raw(close)
        if not self.initialized:
            # Track prev_low even pre-warmup so the first post-warmup bar
            # has a valid prev_low denominator immediately.
            self._prev_low = low
            return None

        if self._divisor == "prev_low":
            # Canonical RalliV1 convention. First call after warmup has
            # no prev_low yet (the warmup-final bar's low was captured at
            # the end of the PREVIOUS update); subsequent calls divide by
            # _prev_low set at the end of the prior update.
            if self._prev_low is None:
                self._prev_low = low
                return None
            denom = self._prev_low
        elif self._divisor == "low":
            denom = low
        else:
            denom = close

        self.value = (self._ema_short.value - self._ema_long.value) / denom * 100.0
        # Update prev_low at END of update so next call sees this bar's low.
        self._prev_low = low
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


class SSLChannel:
    """SSL ATR Channel with HLV state machine — SMA basis variant.

    Reproduces SL-05 MacheteV8b_NT.py:391-420:
        sma_hi = SMA(high, length); sma_lo = SMA(low, length)
        sma_high = sma_hi + ATR(atr_period, Wilder)
        sma_low  = sma_lo - ATR
        hlv = +1 if close > sma_high, -1 if close < sma_low, else carry forward
        ssl_up = sma_high if hlv > 0 else sma_low
        ssl_dn = sma_low  if hlv > 0 else sma_high

    Source-verified: SMA basis, NOT HMA. Initial hlv = +1 per
    MacheteV8b_NT.py:228.
    """

    def __init__(self, length: int = 10, atr_period: int = 14):
        self._sma_high = SimpleMovingAverage(length)
        self._sma_low = SimpleMovingAverage(length)
        self._atr = AverageTrueRange(atr_period, ma_type=MovingAverageType.WILDER)
        self._hlv = 1
        self.ssl_up: float | None = None
        self.ssl_dn: float | None = None

    @property
    def initialized(self) -> bool:
        return (
            self._sma_high.initialized
            and self._sma_low.initialized
            and self._atr.initialized
        )

    def update(self, high: float, low: float, close: float) -> tuple[float | None, float | None]:
        self._sma_high.update_raw(high)
        self._sma_low.update_raw(low)
        self._atr.update_raw(high, low, close)
        if not self.initialized:
            return None, None
        sma_high = self._sma_high.value + self._atr.value
        sma_low = self._sma_low.value - self._atr.value
        if close > sma_high:
            self._hlv = 1
        elif close < sma_low:
            self._hlv = -1
        if self._hlv > 0:
            self.ssl_up = sma_high
            self.ssl_dn = sma_low
        else:
            self.ssl_up = sma_low
            self.ssl_dn = sma_high
        return self.ssl_up, self.ssl_dn


class MACDWithSignal:
    """MACD with signal line + histogram.

    NT-core MACD exposes only the MACD line (Round 1 A-BLK-1). This wrapper
    adds the signal EMA(signal_period) on the MACD-line stream and computes
    histogram = line - signal.

    SL-05 MacheteV8b uses fast=12, slow=26, signal=9; see
    MacheteV8b_NT.py:486-498.
    """

    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9):
        self._macd = MovingAverageConvergenceDivergence(fast, slow)
        self._signal = ExponentialMovingAverage(signal)
        self.line: float | None = None
        self.signal_value: float | None = None
        self.histogram: float | None = None

    @property
    def initialized(self) -> bool:
        return self._macd.initialized and self._signal.initialized

    def update(self, close: float) -> tuple[float | None, float | None, float | None]:
        self._macd.update_raw(close)
        if self._macd.initialized:
            self._signal.update_raw(self._macd.value)
        if not self.initialized:
            return None, None, None
        self.line = self._macd.value
        self.signal_value = self._signal.value
        self.histogram = self.line - self.signal_value
        return self.line, self.signal_value, self.histogram


class RollingVWAP:
    """Rolling VWAP over `window` bars.

    `value = sum(price_i * volume_i) / sum(volume_i)` over the last `window`
    bars. Falls back to the most recent price when sum of volumes is 0 (per
    SL-06 ZvwapStrategy_NT.py:103). The caller provides `price`; SL-06 uses
    close, not typical price.
    """

    def __init__(self, window: int):
        self._window = window
        self._prices: deque[float] = deque(maxlen=window)
        self._vols: deque[float] = deque(maxlen=window)
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return len(self._prices) == self._window

    def update(self, price: float, volume: float) -> float | None:
        self._prices.append(price)
        self._vols.append(volume)
        if not self.initialized:
            return None
        total_vol = sum(self._vols)
        if total_vol > 0:
            self.value = sum(p * v for p, v in zip(self._prices, self._vols)) / total_vol
        else:
            self.value = self._prices[-1]
        return self.value


class ZVWAP:
    """ZVWAP z-score over `window` bars (default 14).

    Reproduces SL-06 ZvwapStrategy_NT.py:93-108:
        vwap   = sum(close_i * vol_i) / sum(vol_i)       (close fallback when sum=0)
        mean_c = sum(close_i) / N
        var    = sum((close_i - vwap)^2) / N              POPULATION std (/N)
        std    = sqrt(var)
        z      = (mean_c - vwap) / std                    (0.0 when std < 1e-10)

    The /N (not /(N-1)) divisor is source-verified.
    """

    def __init__(self, window: int = 14):
        self._window = window
        self._closes: deque[float] = deque(maxlen=window)
        self._vols: deque[float] = deque(maxlen=window)
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return len(self._closes) == self._window

    def update(self, close: float, volume: float) -> float | None:
        self._closes.append(close)
        self._vols.append(volume)
        if not self.initialized:
            return None
        n = self._window
        total_vol = sum(self._vols)
        vwap = (
            sum(c * v for c, v in zip(self._closes, self._vols)) / total_vol
            if total_vol > 0
            else self._closes[-1]
        )
        mean_c = sum(self._closes) / n
        var = sum((c - vwap) ** 2 for c in self._closes) / n
        std = math.sqrt(var)
        self.value = 0.0 if std < 1e-10 else (mean_c - vwap) / std
        return self.value


class CTI:
    """Ehlers Correlation Trend Indicator.

    Pearson correlation between the last `period` close values and a linear
    sequence [0, 1, ..., period-1]. Range [-1, +1]: +1 = perfect uptrend,
    -1 = perfect downtrend, 0 = no correlation.

    Reproduces SL-06 ZvwapStrategy_NT.py:81-90.
    """

    def __init__(self, period: int = 20):
        self._period = period
        self._closes: deque[float] = deque(maxlen=period)
        # Pre-compute the x-axis terms (constant across all updates).
        self._xm = (period - 1) / 2.0
        self._x_centered = [i - self._xm for i in range(period)]
        self._sx = math.sqrt(sum(xc * xc for xc in self._x_centered))
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return len(self._closes) == self._period

    def update(self, close: float) -> float | None:
        self._closes.append(close)
        if not self.initialized:
            return None
        n = self._period
        ym = sum(self._closes) / n
        cov = sum(self._x_centered[i] * (self._closes[i] - ym) for i in range(n))
        sy = math.sqrt(sum((v - ym) ** 2 for v in self._closes))
        if self._sx < 1e-10 or sy < 1e-10:
            self.value = 0.0
        else:
            self.value = cov / (self._sx * sy)
        return self.value


class CMF:
    """Chaikin Money Flow over `period` bars.

      MFM_i = ((close - low) - (high - close)) / (high - low)   when range > 0
            = 0                                                  when range == 0
      MFV_i = MFM_i * volume_i
      CMF   = sum(MFV) / sum(volume)                            (0.0 when sum(vol)==0)

    Reproduces SL-06 ZvwapStrategy_NT.py:119-132. SL-06 uses CMF(20).
    """

    def __init__(self, period: int = 20):
        self._period = period
        self._mfv: deque[float] = deque(maxlen=period)
        self._vols: deque[float] = deque(maxlen=period)
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return len(self._mfv) == self._period

    def update(self, high: float, low: float, close: float, volume: float) -> float | None:
        rng = high - low
        if rng > 0:
            mfm = ((close - low) - (high - close)) / rng
            self._mfv.append(mfm * volume)
        else:
            self._mfv.append(0.0)
        self._vols.append(volume)
        if not self.initialized:
            return None
        sv = sum(self._vols)
        self.value = sum(self._mfv) / sv if sv > 0 else 0.0
        return self.value


class TargetClosePercent:
    """`(max(open) over last `period` bars - close) / close`.

    Reproduces SL-06 ZvwapStrategy_NT.py:414-417: a "dip from recent peak"
    measure used by the ZVWAP entry signals. SL-06 uses period=4 and
    period=72. Returns 0.0 when `close <= 0` (matches source guard).
    """

    def __init__(self, period: int):
        self._period = period
        self._opens: deque[float] = deque(maxlen=period)
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return len(self._opens) == self._period

    def update(self, open_: float, close: float) -> float | None:
        self._opens.append(open_)
        if not self.initialized:
            return None
        self.value = (max(self._opens) - close) / close if close > 0 else 0.0
        return self.value


class DeadfishState:
    """Per-position deadfish state machine for SL-06 ZvwapStrategy.

    Reproduces ZvwapStrategy_NT.py:27-31 + the 4-bar lag deque (line 262):

        deadfish_t = (close < EMA200)
                     AND ((upper - lower)/middle < bb_width_thresh)
                     AND (close > middle * bb_factor_thresh)
                     AND (CMF < 0)
                     AND (ha_open > ha_close)

        all_lags_clean = all(not deadfish for t in last `lag_window` bars)

    Wraps NT-core BollingerBands(typical_price, period, std) and our CMF; the
    caller supplies the externally maintained EMA200 + Heikin-Ashi candle
    values (the strategy uses these elsewhere too).

    Serialisation via `to_dict` / `from_dict` is supported so the per-position
    lag deque survives container restarts (NT `on_save` / `on_load`).
    """

    def __init__(
        self,
        bb_period: int = 20,
        bb_std: float = 2.0,
        cmf_period: int = 20,
        bb_width_thresh: float = 0.031,
        bb_factor_thresh: float = 1.002,
        lag_window: int = 4,
    ):
        self._bb = BollingerBands(bb_period, bb_std)
        self._cmf = CMF(period=cmf_period)
        self._bb_width_thresh = bb_width_thresh
        self._bb_factor_thresh = bb_factor_thresh
        self._lags: deque[bool] = deque(maxlen=lag_window)
        self._lag_window = lag_window
        self.current_deadfish: bool | None = None

    @property
    def initialized(self) -> bool:
        return self._bb.initialized and self._cmf.initialized

    @property
    def all_lags_clean(self) -> bool:
        """True iff every observed lag is non-deadfish AND deque is full."""
        return len(self._lags) == self._lag_window and not any(self._lags)

    def update(
        self,
        high: float,
        low: float,
        close: float,
        volume: float,
        ema200: float,
        ha_open: float,
        ha_close: float,
    ) -> bool | None:
        self._bb.update_raw(high, low, close)
        self._cmf.update(high=high, low=low, close=close, volume=volume)
        if not self.initialized:
            self.current_deadfish = None
            return None
        bb_mid = self._bb.middle
        bb_width = (self._bb.upper - self._bb.lower) / bb_mid if bb_mid else 0.0
        deadfish = bool(
            close < ema200
            and bb_width < self._bb_width_thresh
            and close > bb_mid * self._bb_factor_thresh
            and self._cmf.value < 0
            and ha_open > ha_close
        )
        self.current_deadfish = deadfish
        self._lags.append(deadfish)
        return deadfish

    def to_dict(self) -> dict:
        return {
            "lags": list(self._lags),
            "current_deadfish": self.current_deadfish,
        }

    def from_dict(self, d: dict) -> None:
        self._lags = deque(d.get("lags", []), maxlen=self._lag_window)
        self.current_deadfish = d.get("current_deadfish")


class ChandelierStop:
    """Chandelier exit stop for SL-16 V1.2.

    Short variant (default):
        stop = rolling_low(low_period) + ATR(atr_period, Wilder) * atr_mult
        Short position exits when close >= stop.

    Long variant:
        stop = rolling_high(low_period) - ATR(atr_period, Wilder) * atr_mult
        Long position exits when close <= stop.

    SOURCE-VERIFIED: rolling-low window INCLUDES the current bar
    (VisionDonchianV12BidirChand_SLBT.py:807-809 appends current bar BEFORE
    line 1786 reads min). NT-core DonchianChannel matches this convention
    (.lower is min of last `period` bars including the just-updated one).

    Defaults match SL-16: low_period=22 (Tushar Chande original lookback),
    atr_period=72, atr_mult=3.0.
    """

    def __init__(
        self,
        low_period: int = 22,
        atr_period: int = 72,
        atr_mult: float = 3.0,
        direction: str = "short",
    ):
        if direction not in ("short", "long"):
            raise ValueError(f"direction must be 'short' or 'long', got {direction!r}")
        self._dc = DonchianChannel(low_period)
        self._atr = AverageTrueRange(atr_period, ma_type=MovingAverageType.WILDER)
        self._atr_mult = atr_mult
        self._direction = direction
        self.value: float | None = None

    @property
    def initialized(self) -> bool:
        return self._dc.initialized and self._atr.initialized

    def update(self, high: float, low: float, close: float) -> float | None:
        self._dc.update_raw(high, low)
        self._atr.update_raw(high, low, close)
        if not self.initialized:
            return None
        cushion = self._atr.value * self._atr_mult
        if self._direction == "short":
            self.value = self._dc.lower + cushion
        else:
            self.value = self._dc.upper - cushion
        return self.value


class FundingPercentile:
    """Rolling-window funding-rate percentile helper for SL-16 G2 gating.

    Holds the last `window_bars` funding rates in a deque and exposes:
      - update(rate)            push a new rate
      - percentile(q)           np.percentile-equivalent on the window
      - median()                shortcut for percentile(50)
      - current                 most recent rate
      - initialized             True once `min_samples` rates observed

    The strategy is responsible for populating this from PG `funding_rates`
    on startup and pushing each newly published rate at runtime. Mirrors
    SL-16 VisionDonchianV12BidirChand_SLBT.py:1340-1370 and 1372-1400 — they
    invoke `np.percentile` and `np.median` directly on a rolling rates list.
    """

    def __init__(self, window_bars: int, min_samples: int = 10):
        self._rates: deque[float] = deque(maxlen=window_bars)
        self._min_samples = min_samples

    @property
    def initialized(self) -> bool:
        return len(self._rates) >= self._min_samples

    @property
    def current(self) -> float | None:
        return self._rates[-1] if self._rates else None

    @property
    def count(self) -> int:
        return len(self._rates)

    def update(self, rate: float) -> None:
        self._rates.append(rate)

    def percentile(self, q: float) -> float | None:
        if not self.initialized:
            return None
        return float(np.percentile(list(self._rates), q))

    def median(self) -> float | None:
        if not self.initialized:
            return None
        return float(np.median(list(self._rates)))
