"""
E0V1E_NT.py — NautilusTrader port of SL-10 E0V1E_20231004_085308.

Source:  Strategy League / E0V1E_20231004_085308.py
Alpha:   CTI+RSI dip-buy (Correlation Trend Indicator + multi-period RSI)
TF:      5m
Venue:   BINANCE USDT-M Futures

CTI (Correlation Trend Indicator, length=20):
  Pearson correlation between close prices and their sequential index over 20 bars.
  Measures whether price is moving in a consistent trend (rising or falling).
  Range: [-1, +1]. Negative = consistent downtrend (buy signal when very negative).

Signal logic (buy_1):
  rsi_slow(20) < prev_rsi_slow    (RSI_slow falling — momentum weakening)
  AND rsi_fast(4) < 46            (short-term not overbought)
  AND rsi(14) > 19                (not extremely oversold — filter)
  AND close < SMA(15) * 0.942     (price dip below SMA)
  AND CTI(20) < -0.86             (strong downtrend → mean-reversion opportunity)

Exit: ROI-based — no sell signal in original.
  NT port simplification:
  - profit >= 2%: exit immediately (FT minimal_roi "0": 0.02)
  - profit >= 1% AND held >= 24 bars: exit (FT minimal_roi "120": 0.01)
  - stoploss -13%

Note: FT source has DCA/position_adjustment_enable (add at -5%, partial exit at +2%).
  NT BacktestEngine does not support DCA easily. Port uses single-entry/single-exit.
  DCA logic omitted. Single entry per symbol, exit at ROI targets or stoploss.

Params:
  rsi_fast_32 = 46    (buy_rsi_fast_32.default)
  rsi_32      = 19    (buy_rsi_32.default)
  sma15_32    = 0.942 (buy_sma15_32.default)
  cti_32      = -0.86 (buy_cti_32.default)
  stoploss    = -0.13
  startup_candle_count = 120

Development log: Development/research/strategy_league/logs/SL-10_E0V1E.md
"""
from __future__ import annotations

import logging
import math
import sqlite3
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

log = logging.getLogger(__name__)

_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL = frozenset(["LUNA", "LUNC", "USTC", "BNB"])


def _cti(vals: list[float], n: int = 20) -> Optional[float]:
    """
    Pearson correlation between close prices and their sequential index [0..n-1].
    Returns None if fewer than n values.
    """
    data = vals[-n:]
    if len(data) < n:
        return None
    xs = list(range(n))
    xm = (n - 1) / 2
    ym = sum(data) / n
    cov = sum((xs[i] - xm) * (data[i] - ym) for i in range(n))
    sx  = math.sqrt(sum((xs[i] - xm) ** 2 for i in range(n)))
    sy  = math.sqrt(sum((v - ym) ** 2 for v in data))
    if sx < 1e-10 or sy < 1e-10:
        return 0.0
    return cov / (sx * sy)


def _wilder_rsi(g: float, l_: float, gain: float, loss: float,
                k: int = 14) -> tuple[float, float, float]:
    a = 1.0 / k
    g2 = (1 - a) * g + a * gain
    l2 = (1 - a) * l_ + a * loss
    rs = g2 / l2 if l2 > 1e-10 else 1e9
    return g2, l2, 100.0 - 100.0 / (1.0 + rs)


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class E0V1EConfig(StrategyConfig, frozen=True):
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    startup_bars: int = 120
    rsi_fast_thresh: int = 46    # rsi_fast < 46
    rsi_low_thresh: int = 19     # rsi > 19
    sma15_offset: float = 0.942  # close < SMA15 * 0.942
    cti_thresh: float = -0.86    # CTI < -0.86
    stoploss: float = 0.13       # 13% hard stop

    # ROI targets (from FT minimal_roi)
    roi_immediate: float = 0.02  # 2% → exit immediately
    roi_delayed: float = 0.01    # 1% → exit after roi_delay_bars
    roi_delay_bars: int = 24     # 120 minutes / 5m = 24 bars

    g1_enabled: bool = False
    btc_sma_bars: int = 4800
    g9_enabled: bool = False
    min_daily_notional_usdt: float = 1_000_000.0
    rc1_enabled: bool = False
    min_history_months: int = 6

    g2_enabled: bool = False
    g2_thresholds: dict = field(default_factory=dict)
    g9_liq_enabled: bool = False
    reg_v11_enabled: bool = False
    g2_ho_enabled: bool = False
    s13_enabled: bool = False
    s14_enabled: bool = False
    vscore_enabled: bool = False
    gamma_enabled: bool = False
    nui_db_path: str = ""
    nui_strategy_id: str = "sl10_e0v1e_bt"
    nui_mode: str = "backtest"


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol indicator state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S5m:
    # SMA(15)
    sma15_buf: deque = field(default_factory=lambda: deque(maxlen=15))
    sma15_val: Optional[float] = None

    # CTI(20): needs 20 closes
    cti_buf: deque = field(default_factory=lambda: deque(maxlen=20))
    cti_val: Optional[float] = None

    # RSI(14) Wilder
    rsi_g: Optional[float] = None; rsi_l: Optional[float] = None
    rsi_prev: Optional[float] = None
    rsi_n: int = 0; rsi_g_sum: float = 0.0; rsi_l_sum: float = 0.0
    rsi_val: Optional[float] = None

    # RSI_fast(4) Wilder
    rsi4_g: Optional[float] = None; rsi4_l: Optional[float] = None
    rsi4_prev: Optional[float] = None
    rsi4_n: int = 0; rsi4_g_sum: float = 0.0; rsi4_l_sum: float = 0.0
    rsi4_val: Optional[float] = None

    # RSI_slow(20) Wilder
    rsi20_g: Optional[float] = None; rsi20_l: Optional[float] = None
    rsi20_prev: Optional[float] = None
    rsi20_n: int = 0; rsi20_g_sum: float = 0.0; rsi20_l_sum: float = 0.0
    rsi20_val: Optional[float] = None
    prev_rsi20: Optional[float] = None   # RSI_slow at t-1 (for "falling" check)

    vol_not: deque = field(default_factory=lambda: deque(maxlen=8640))
    bar_count: int = 0
    first_bar_ts_ns: Optional[int] = None

    # Position tracking
    entry_bar: int = 0   # bar_count when entered (for ROI delay)


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class E0V1E_NT(Strategy):
    """E0V1E ported to NautilusTrader BacktestEngine."""

    def __init__(self, config: E0V1EConfig) -> None:
        super().__init__(config)
        self.cfg = config
        self._st: dict[str, _S5m] = {}
        self._positions: dict[str, float] = {}
        self._entry_bar: dict[str, int] = {}   # bar_count at entry (for ROI delay)
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None
        self._preloading: bool = False
        self._first_bar_ts: dict[str, int] = {}

        log.info(
            "[SL-10] init: %d symbols, startup=%d bars, stop=%.0f%%, "
            "cti<%.2f sma_off=%.3f rsi_fast<%d rsi>%d",
            len(config.universe), config.startup_bars, config.stoploss * 100,
            config.cti_thresh, config.sma15_offset,
            config.rsi_fast_thresh, config.rsi_low_thresh,
        )

    def on_start(self) -> None:
        syms = [s for s in self.cfg.universe if s not in _BL]
        for canon in syms:
            raw = _FM.get(canon, canon)
            self._st[canon] = _S5m()
            self.subscribe_bars(BarType.from_str(
                f"{raw}USDT-PERP.{self.cfg.venue}-5-MINUTE-LAST-EXTERNAL"
            ))
        if self.cfg.g1_enabled:
            self.subscribe_bars(BarType.from_str(
                f"BTCUSDT-PERP.{self.cfg.venue}-1-HOUR-LAST-EXTERNAL"
            ))
        self._load_first_bar_ts()
        if self.cfg.db_path:
            self._preload_from_db()
        log.info("[SL-10] on_start: %d symbols subscribed", len(syms))

    def on_bar(self, bar: Bar) -> None:
        symbol_str = bar.bar_type.instrument_id.symbol.value
        sym = symbol_str.replace("-PERP", "")
        if not sym.endswith("USDT"):
            return
        base  = sym[:-4]
        canon = _FR.get(base, base)

        spec = bar.bar_type.spec
        if canon == "BTC" and str(spec.aggregation) in ("HOUR", "4"):
            self._btc_sma_buf.append(float(bar.close))
            if len(self._btc_sma_buf) >= self.cfg.btc_sma_bars:
                self._btc_sma = sum(self._btc_sma_buf) / self.cfg.btc_sma_bars
            return

        if canon not in self._st:
            return
        self._process_5m(canon, bar)

    def _process_5m(self, canon: str, bar: Bar) -> None:
        st     = self._st[canon]
        close  = float(bar.close)
        volume = float(bar.volume)
        high   = float(bar.high)
        low    = float(bar.low)

        if st.first_bar_ts_ns is None:
            st.first_bar_ts_ns = bar.ts_event

        self._update_indicators(st, close, volume)
        st.bar_count += 1

        if self._preloading:
            return
        if st.bar_count < self.cfg.startup_bars:
            return

        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        nt_has_pos = bool(self.cache.positions_open(instrument_id=inst_id))

        # ── Stop loss ─────────────────────────────────────────────────────────
        if canon in self._positions:
            entry = self._positions[canon]
            profit = (close - entry) / entry

            if close <= entry * (1.0 - self.cfg.stoploss):
                log.info("[SL-10] %s STOP close=%.4f entry=%.4f", canon, close, entry)
                self._close_position(canon, bar, "stop")
                return

            # ROI exit: immediate at 2%
            if profit >= self.cfg.roi_immediate:
                log.info("[SL-10] %s ROI-2pct close=%.4f profit=%.2f%%",
                         canon, close, profit * 100)
                self._close_position(canon, bar, "roi_2pct")
                return

            # ROI exit: 1% after 24 bars
            bars_held = st.bar_count - self._entry_bar.get(canon, st.bar_count)
            if profit >= self.cfg.roi_delayed and bars_held >= self.cfg.roi_delay_bars:
                log.info("[SL-10] %s ROI-1pct close=%.4f profit=%.2f%% bars=%d",
                         canon, close, profit * 100, bars_held)
                self._close_position(canon, bar, "roi_1pct")
                return

        # ── NT cache sync (BUG-3) ─────────────────────────────────────────────
        if nt_has_pos and canon not in self._positions:
            self._positions[canon] = close
            self._entry_bar[canon] = st.bar_count

        # ── Gates ─────────────────────────────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            return
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return

        # ── Entry signal ──────────────────────────────────────────────────────
        if (canon not in self._positions and not nt_has_pos
                and st.sma15_val is not None and st.cti_val is not None
                and st.rsi_val is not None and st.rsi4_val is not None
                and st.rsi20_val is not None and st.prev_rsi20 is not None):

            buy_1 = (
                st.rsi20_val < st.prev_rsi20               # rsi_slow falling
                and st.rsi4_val < self.cfg.rsi_fast_thresh  # rsi_fast < 46
                and st.rsi_val > self.cfg.rsi_low_thresh    # rsi > 19
                and close < st.sma15_val * self.cfg.sma15_offset  # dip
                and st.cti_val < self.cfg.cti_thresh        # strong downtrend
            )

            if buy_1:
                if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar.ts_event):
                    return
                if len(self._positions) < self.cfg.max_open_trades:
                    log.info(
                        "[SL-10] %s ENTRY close=%.4f sma15=%.4f cti=%.3f "
                        "rsi=%.1f rsi4=%.1f rsi20=%.1f→%.1f open=%d/%d",
                        canon, close, st.sma15_val, st.cti_val,
                        st.rsi_val, st.rsi4_val, st.prev_rsi20, st.rsi20_val,
                        len(self._positions) + 1, self.cfg.max_open_trades,
                    )
                    self._open_position(canon, bar)
                    self._entry_bar[canon] = st.bar_count

    def _update_indicators(self, st: _S5m, close: float, volume: float) -> None:
        # SMA(15)
        st.sma15_buf.append(close)
        if len(st.sma15_buf) == 15:
            st.sma15_val = sum(st.sma15_buf) / 15

        # CTI(20): accumulate closes, compute Pearson correlation
        st.cti_buf.append(close)
        if len(st.cti_buf) == 20:
            st.cti_val = _cti(list(st.cti_buf), 20)

        # RSI helpers
        def _upd(prev, g, l_, gs, ls, n, k):
            if prev is None:
                return close, g, l_, gs, ls, n, None
            chg = close - prev; gn = max(chg, 0.0); ln = max(-chg, 0.0)
            if n < k:
                gs += gn; ls += ln; n += 1
                if n == k:
                    g = gs / k; l_ = ls / k
                    rs = g / l_ if l_ > 1e-10 else 1e9
                    return close, g, l_, gs, ls, n, 100.0 - 100.0 / (1.0 + rs)
            else:
                g, l_, v = _wilder_rsi(g, l_, gn, ln, k)
                return close, g, l_, gs, ls, n, v
            return close, g, l_, gs, ls, n, None

        p, g, l_, gs, ls, n, v = _upd(st.rsi_prev, st.rsi_g, st.rsi_l,
                                        st.rsi_g_sum, st.rsi_l_sum, st.rsi_n, 14)
        st.rsi_prev = p; st.rsi_g = g; st.rsi_l = l_
        st.rsi_g_sum = gs; st.rsi_l_sum = ls; st.rsi_n = n
        if v is not None: st.rsi_val = v

        p, g, l_, gs, ls, n, v = _upd(st.rsi4_prev, st.rsi4_g, st.rsi4_l,
                                        st.rsi4_g_sum, st.rsi4_l_sum, st.rsi4_n, 4)
        st.rsi4_prev = p; st.rsi4_g = g; st.rsi4_l = l_
        st.rsi4_g_sum = gs; st.rsi4_l_sum = ls; st.rsi4_n = n
        if v is not None: st.rsi4_val = v

        # RSI_slow(20): also store prev for "falling" check
        prev_r20 = st.rsi20_val
        p, g, l_, gs, ls, n, v = _upd(st.rsi20_prev, st.rsi20_g, st.rsi20_l,
                                        st.rsi20_g_sum, st.rsi20_l_sum, st.rsi20_n, 20)
        st.rsi20_prev = p; st.rsi20_g = g; st.rsi20_l = l_
        st.rsi20_g_sum = gs; st.rsi20_l_sum = ls; st.rsi20_n = n
        if v is not None:
            st.prev_rsi20 = st.rsi20_val
            st.rsi20_val  = v

        st.vol_not.append(close * volume)

    def _open_position(self, canon: str, bar: Bar) -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        if self.cache.positions_open(instrument_id=inst_id):
            self._positions[canon] = float(bar.close); return
        instrument = self.cache.instrument(inst_id)
        if instrument is None: return
        # FIX-SL10-A: FT custom_stake_amount returns proposed_stake * 0.7
        # This reserves 30% for DCA safety orders. Without DCA, the 0.7×
        # still matters: NT positions are 1.43× oversized without it.
        qty = instrument.make_qty(
            (self.cfg.initial_equity / max(self.cfg.max_open_trades, 1))
            * 0.7  # FT: proposed_stake * 0.7
            * (1 - self.cfg.fee) / float(bar.close)
        )
        self.submit_order(self.order_factory.market(
            instrument_id=inst_id, order_side=OrderSide.BUY,
            quantity=qty, time_in_force=TimeInForce.IOC,
        ))
        self._positions[canon] = float(bar.close)

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        positions = self.cache.positions_open(instrument_id=inst_id)
        if not positions:
            self._positions.pop(canon, None); self._entry_bar.pop(canon, None)
            return
        for pos in positions:
            self.close_position(pos)
        self._positions.pop(canon, None)
        self._entry_bar.pop(canon, None)
        log.info("[SL-10] %s CLOSE reason=%s", canon, reason)

    def _g1_ok(self) -> bool:
        if self._btc_sma is None or not self._btc_sma_buf: return True
        return self._btc_sma_buf[-1] > self._btc_sma

    def _g9_ok(self, st: _S5m) -> bool:
        if len(st.vol_not) < 288: return True
        return (sum(st.vol_not) / (len(st.vol_not) / 288.0)) >= self.cfg.min_daily_notional_usdt

    def _rc1_ok(self, canon: str, ts_ns: int) -> bool:
        first = self._first_bar_ts.get(canon)
        if first is None: return True
        return ts_ns >= first + self.cfg.min_history_months * 30 * 86400 * 1_000_000_000

    def _load_first_bar_ts(self) -> None:
        if not self.cfg.db_path: return
        try:
            con = sqlite3.connect(self.cfg.db_path)
            for sym, ts in con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles "
                "WHERE venue='BINANCE' AND timeframe='5m' GROUP BY symbol"
            ).fetchall():
                base = sym.replace("USDT", ""); canon = _FR.get(base, base)
                self._first_bar_ts[base] = ts; self._first_bar_ts[canon] = ts
            con.close()
        except Exception as exc:
            log.warning("[SL-10] _load_first_bar_ts: %s", exc)

    def _preload_from_db(self) -> None:
        self._preloading = True
        n_bars = self.cfg.startup_bars + 100
        cutoff = self.cfg.preload_end_ts_ns
        log.info("[SL-10] preloading %d 5m bars per symbol", n_bars)
        try:
            con = sqlite3.connect(self.cfg.db_path)
            total = 0
            for canon in list(self._st.keys()):
                raw = _FM.get(canon, canon)
                q = (
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='5m' "
                    + ("AND ts_ns <= ? " if cutoff else "")
                    + "ORDER BY ts_ns DESC LIMIT ?"
                )
                params = (raw, cutoff, n_bars) if cutoff else (raw, n_bars)  # DB stores bare symbol
                rows = con.execute(q, params).fetchall()
                for _, op, hi, lo, cl, vl in reversed(rows):
                    self._update_indicators(self._st[canon], cl, vl)
                    self._st[canon].bar_count += 1
                total += len(rows)
            con.close()
            log.info("[SL-10] preload complete: %d rows", total)
        except Exception as exc:
            log.error("[SL-10] preload failed: %s", exc)
        finally:
            self._preloading = False
