"""5m -> 30m bar aggregator for SL-11 ElliotV5HO_30m.

Six 5m bars combine into one synthetic 30m bar:
    open  = first bar's open
    high  = max of all 6 highs
    low   = min of all 6 lows
    close = last bar's close
    volume = sum of all 6 volumes

`reset()` clears count + volume so the next `push` can start a new window;
OHLC fields are not cleared because the `count == 0` branch on the next push
overwrites them with the new first bar. Matches SLBT
ElliotV5HO_30m_NT.py:172-200.

`to_dict` / `from_dict` are provided for Redis persistence across container
restart so a mid-window aggregator survives the kill.
"""
from dataclasses import dataclass


@dataclass
class Agg5to30:
    count: int = 0
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    close: float = 0.0
    volume: float = 0.0

    def push(self, o: float, h: float, l: float, c: float, v: float) -> bool:
        """Add a 5m bar. Returns True iff the 6th bar completes the 30m window."""
        if self.count == 0:
            self.open = o
            self.high = h
            self.low = l
        else:
            if h > self.high:
                self.high = h
            if l < self.low:
                self.low = l
        self.close = c
        self.volume += v
        self.count += 1
        return self.count >= 6

    def reset(self) -> None:
        self.count = 0
        self.volume = 0.0

    def to_dict(self) -> dict:
        return {
            "count": self.count,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "close": self.close,
            "volume": self.volume,
        }

    def from_dict(self, d: dict) -> None:
        self.count = int(d.get("count", 0))
        self.open = float(d.get("open", 0.0))
        self.high = float(d.get("high", 0.0))
        self.low = float(d.get("low", 0.0))
        self.close = float(d.get("close", 0.0))
        self.volume = float(d.get("volume", 0.0))
