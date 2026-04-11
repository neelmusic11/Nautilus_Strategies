"""
ElliotV8Ichi_NT.py — NautilusTrader port of SL-09 ElliotV8_original_ichiv3.

Source:  Strategy League / 2024.24.ElliotV8_original_ichiv3-NoBias(1)/
         2024.24.ElliotV8_original_ichiv3-TestForBias/ElliotV8_original_ichiv3.py
Alpha:   EWO dip-buy with HMA50 exit, RSI_fast<35 entry guard
TF:      5m (pure signal, no informative TF used in logic)
Venue:   BINANCE USDT-M Futures

Signal logic:
  EWO = (EMA(50) - EMA(200)) / close * 100
  Entry 1: rsi_fast(4) < 35  AND  close < EMA(12) * 0.987  AND  EWO > 3.147
            AND  rsi(14) < 57  AND  close < EMA(22) * 1.008
  Entry 2: rsi_fast(4) < 35  AND  close < EMA(12) * 0.987  AND  EWO < -17.145
            AND  close < EMA(22) * 1.008
  Exit:    (close > HMA(50) AND close > EMA(22)*1.016 AND rsi > 50 AND rsi_fast > rsi_slow)
        OR (close < HMA(50) AND close > EMA(22)*1.008 AND rsi_fast > rsi_slow)
  Stop:    -20% hard

Params (default from buy_params / sell_params):
  base_nb_candles_buy  = 12   (EMA for entry check)
  base_nb_candles_sell = 22   (EMA for exit)
  low_offset           = 0.987
  high_offset          = 1.008
  high_offset_2        = 1.016
  ewo_high             = 3.147
  ewo_low              = -17.145
  rsi_buy              = 57
  fast_ewo             = 50
  slow_ewo             = 200
  stoploss             = -0.20
  startup_candle_count = 400

HMA(50) implementation:
  WMA(25) from last 25 closes in a 50-bar buffer
  WMA(50) from all 50 closes in same buffer
  raw_buf = 2*WMA(25) - WMA(50), accumulated in deque(7)
  HMA(50) = WMA(7, raw_buf)   [sqrt(50) ≈ 7.07 → floor=7]

Development log: Development/research/strategy_league/logs/SL-09_ElliotV8Ichi.md
"""
from __future__ import annotations

import logging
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


def _wilder_rsi(g: float, l_: float, gain: float, loss: float,
                k: int = 14) -> tuple[float, float, float]:
    alpha = 1.0 / k
    g2  = (1 - alpha) * g + alpha * gain
    l2  = (1 - alpha) * l_ + alpha * loss
    rs  = g2 / l2 if l2 > 1e-10 else 1e9
    return g2, l2, 100.0 - 100.0 / (1.0 + rs)


def _wma(vals: list[float], n: int) -> Optional[float]:
    """Weighted moving average using last n values (oldest→newest, newest has highest weight)."""
    data = vals[-n:]
    if len(data) < n:
        return None
    w = n * (n + 1) / 2
    return sum((i + 1) * v for i, v in enumerate(data)) / w


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class ElliotV8IchiConfig(StrategyConfig, frozen=True):
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    startup_bars: int = 400
    base_nb_candles_buy: int = 12
    base_nb_candles_sell: int = 22
    low_offset: float = 0.987
    high_offset: float = 1.008
    high_offset_2: float = 1.016
    ewo_high: float = 3.147
    ewo_low: float = -17.145
    rsi_buy: int = 57
    stoploss: float = 0.20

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
    nui_strategy_id: str = "sl09_elliotv8ichi_bt"
    nui_mode: str = "backtest"


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol indicator state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S5m:
    # EMAs
    ema_buy: Optional[float] = None    # EMA(12)
    ema_sell: Optional[float] = None   # EMA(22)
    ema50: Optional[float] = None
    ema200: Optional[float] = None

    # RSI(14) Wilder
    rsi_g: Optional[float] = None
    rsi_l: Optional[float] = None
    rsi_prev: Optional[float] = None
    rsi_n: int = 0
    rsi_g_sum: float = 0.0
    rsi_l_sum: float = 0.0
    rsi_val: Optional[float] = None

    # RSI_fast(4) Wilder
    rsi4_g: Optional[float] = None
    rsi4_l: Optional[float] = None
    rsi4_prev: Optional[float] = None
    rsi4_n: int = 0
    rsi4_g_sum: float = 0.0
    rsi4_l_sum: float = 0.0
    rsi4_val: Optional[float] = None

    # RSI_slow(20) Wilder
    rsi20_g: Optional[float] = None
    rsi20_l: Optional[float] = None
    rsi20_prev: Optional[float] = None
    rsi20_n: int = 0
    rsi20_g_sum: float = 0.0
    rsi20_l_sum: float = 0.0
    rsi20_val: Optional[float] = None

    # HMA(50): WMA(25/50) → intermediate → WMA(7)
    close_buf50: deque = field(default_factory=lambda: deque(maxlen=50))
    hma50_raw: deque = field(default_factory=lambda: deque(maxlen=7))
    hma50_val: Optional[float] = None

    vol_not: deque = field(default_factory=lambda: deque(maxlen=8640))
    bar_count: int = 0
    first_bar_ts_ns: Optional[int] = None


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class ElliotV8Ichi_NT(Strategy):
    """ElliotV8Ichi ported to NautilusTrader BacktestEngine."""

    def __init__(self, config: ElliotV8IchiConfig) -> None:
        super().__init__(config)
        self.cfg = config
        self._st: dict[str, _S5m] = {}
        self._positions: dict[str, float] = {}
        # FIX-SL09-A/B: track entry bar for sell_profit_only + ROI force-close
        self._entry_bar: dict[str, int] = {}
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None
        self._preloading: bool = False
        self._first_bar_ts: dict[str, int] = {}

        self._a_buy  = 2.0 / (config.base_nb_candles_buy + 1)
        self._a_sell = 2.0 / (config.base_nb_candles_sell + 1)
        self._a50    = 2.0 / 51
        self._a200   = 2.0 / 201
        self._a4     = 2.0 / 5    # RSI_fast(4)
        self._a20    = 2.0 / 21   # RSI_slow(20)

        log.info(
            "[SL-09] init: %d symbols, startup=%d bars, stop=%.0f%%",
            len(config.universe), config.startup_bars, config.stoploss * 100,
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
        log.info("[SL-09] on_start: %d symbols subscribed", len(syms))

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
        high   = float(bar.high)
        low    = float(bar.low)
        volume = float(bar.volume)

        if st.first_bar_ts_ns is None:
            st.first_bar_ts_ns = bar.ts_event

        self._update_indicators(st, close, high, low, volume)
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
            if close <= entry * (1.0 - self.cfg.stoploss):
                log.info("[SL-09] %s STOP close=%.4f entry=%.4f", canon, close, entry)
                self._close_position(canon, bar, "stop")
                return

        # ── NT cache sync (BUG-3) ─────────────────────────────────────────────
        if nt_has_pos and canon not in self._positions:
            self._positions[canon] = close
            self._entry_bar[canon] = st.bar_count  # approximate

        # ── FIX-SL09-B: ROI 200-bar force-close ──────────────────────────────
        # FT: minimal_roi = {"0": 0.99, "200": -1}
        # 200 5m-bars = 16.7h. After 200 bars, force-close regardless of P&L.
        if canon in self._positions:
            bars_held = st.bar_count - self._entry_bar.get(canon, st.bar_count)
            if bars_held >= 200:
                log.info("[SL-09] %s ROI FORCE-CLOSE bars=%d", canon, bars_held)
                self._close_position(canon, bar, "roi_force_close")
                return

        # ── Exit signal ───────────────────────────────────────────────────────
        # FIX-SL09-A: sell_profit_only=True, sell_profit_offset=0.01
        # FT only fires sell signal when profit > 1%. Without this guard,
        # NT exits at any P&L, cutting winning trades short.
        if (canon in self._positions and st.ema_sell is not None
                and st.hma50_val is not None and st.rsi_val is not None
                and st.rsi4_val is not None and st.rsi20_val is not None):

            rsi_fast_gt_slow = st.rsi4_val > st.rsi20_val
            exit_cond = (
                (close > st.hma50_val
                 and close > st.ema_sell * self.cfg.high_offset_2
                 and st.rsi_val > 50
                 and rsi_fast_gt_slow)
                or
                (close < st.hma50_val
                 and close > st.ema_sell * self.cfg.high_offset
                 and rsi_fast_gt_slow)
            )
            if exit_cond:
                # FIX-SL09-A: only exit on signal if profit > 1%
                entry = self._positions[canon]
                profit_pct = (close - entry) / entry
                if profit_pct > 0.01:
                    log.info("[SL-09] %s EXIT signal profit=%.2f%% close=%.4f hma50=%.4f",
                             canon, profit_pct * 100, close, st.hma50_val)
                    self._close_position(canon, bar, "signal")
                    return
                else:
                    log.debug("[SL-09] %s sell_profit_only SUPPRESS profit=%.2f%% < 1%%",
                              canon, profit_pct * 100)

        # ── Gates ─────────────────────────────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            return
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return

        # ── Entry ─────────────────────────────────────────────────────────────
        if (canon not in self._positions and not nt_has_pos
                and st.ema_buy is not None and st.ema_sell is not None
                and st.ema50 is not None and st.ema200 is not None
                and st.rsi_val is not None and st.rsi4_val is not None):

            ewo  = (st.ema50 - st.ema200) / close * 100.0
            sig1 = (st.rsi4_val < 35
                    and close < st.ema_buy * self.cfg.low_offset
                    and ewo > self.cfg.ewo_high
                    and st.rsi_val < self.cfg.rsi_buy
                    and close < st.ema_sell * self.cfg.high_offset)
            sig2 = (st.rsi4_val < 35
                    and close < st.ema_buy * self.cfg.low_offset
                    and ewo < self.cfg.ewo_low
                    and close < st.ema_sell * self.cfg.high_offset)

            if (sig1 or sig2):
                if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar.ts_event):
                    return
                if len(self._positions) < self.cfg.max_open_trades:
                    log.info(
                        "[SL-09] %s ENTRY close=%.4f ewo=%.3f rsi=%.1f rsi4=%.1f "
                        "sig1=%s sig2=%s open=%d/%d",
                        canon, close, ewo, st.rsi_val, st.rsi4_val,
                        sig1, sig2, len(self._positions) + 1, self.cfg.max_open_trades,
                    )
                    self._open_position(canon, bar)

    def _update_indicators(self, st: _S5m, close: float, high: float,
                           low: float, volume: float) -> None:
        # EMAs
        if st.ema_buy is None:
            st.ema_buy = st.ema_sell = st.ema50 = st.ema200 = close
        else:
            st.ema_buy  += self._a_buy  * (close - st.ema_buy)
            st.ema_sell += self._a_sell * (close - st.ema_sell)
            st.ema50    += self._a50    * (close - st.ema50)
            st.ema200   += self._a200   * (close - st.ema200)

        # RSI(14) Wilder
        def _update_rsi(prev, g, l_, g_sum, l_sum, n, k):
            val = None
            if prev is not None:
                chg = close - prev
                gn = max(chg, 0.0); ln = max(-chg, 0.0)
                if n < k:
                    g_sum += gn; l_sum += ln; n += 1
                    if n == k:
                        g = g_sum / k; l_ = l_sum / k
                        rs = g / l_ if l_ > 1e-10 else 1e9
                        val = 100.0 - 100.0 / (1.0 + rs)
                else:
                    g, l_, val = _wilder_rsi(g, l_, gn, ln, k)
            return close, g, l_, g_sum, l_sum, n, val

        st.rsi_prev, st.rsi_g, st.rsi_l, st.rsi_g_sum, st.rsi_l_sum, st.rsi_n, v = \
            _update_rsi(st.rsi_prev, st.rsi_g, st.rsi_l, st.rsi_g_sum, st.rsi_l_sum, st.rsi_n, 14)
        if v is not None: st.rsi_val = v

        st.rsi4_prev, st.rsi4_g, st.rsi4_l, st.rsi4_g_sum, st.rsi4_l_sum, st.rsi4_n, v = \
            _update_rsi(st.rsi4_prev, st.rsi4_g, st.rsi4_l, st.rsi4_g_sum, st.rsi4_l_sum, st.rsi4_n, 4)
        if v is not None: st.rsi4_val = v

        st.rsi20_prev, st.rsi20_g, st.rsi20_l, st.rsi20_g_sum, st.rsi20_l_sum, st.rsi20_n, v = \
            _update_rsi(st.rsi20_prev, st.rsi20_g, st.rsi20_l, st.rsi20_g_sum, st.rsi20_l_sum, st.rsi20_n, 20)
        if v is not None: st.rsi20_val = v

        # HMA(50): WMA(n/2=25)/WMA(n=50) → raw → WMA(sqrt(n)=7)
        st.close_buf50.append(close)
        if len(st.close_buf50) >= 50:
            buf_list = list(st.close_buf50)
            w25 = _wma(buf_list, 25)
            w50 = _wma(buf_list, 50)
            if w25 is not None and w50 is not None:
                raw_val = 2 * w25 - w50
                st.hma50_raw.append(raw_val)
                if len(st.hma50_raw) >= 7:
                    st.hma50_val = _wma(list(st.hma50_raw), 7)

        st.vol_not.append(close * volume)

    def _open_position(self, canon: str, bar: Bar) -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        if self.cache.positions_open(instrument_id=inst_id):
            self._positions[canon] = float(bar.close); return
        instrument = self.cache.instrument(inst_id)
        if instrument is None: return
        qty = instrument.make_qty(
            (self.cfg.initial_equity / max(self.cfg.max_open_trades, 1))
            * (1 - self.cfg.fee) / float(bar.close)
        )
        self.submit_order(self.order_factory.market(
            instrument_id=inst_id, order_side=OrderSide.BUY,
            quantity=qty, time_in_force=TimeInForce.IOC,
        ))
        self._positions[canon] = float(bar.close)
        # FIX-SL09-A/B: track entry bar for sell_profit_only + ROI force-close
        self._entry_bar[canon] = self._st[canon].bar_count

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        positions = self.cache.positions_open(instrument_id=inst_id)
        if not positions:
            self._positions.pop(canon, None)
            self._entry_bar.pop(canon, None)
            return
        for pos in positions:
            self.close_position(pos)
        self._positions.pop(canon, None)
        self._entry_bar.pop(canon, None)
        log.info("[SL-09] %s CLOSE reason=%s", canon, reason)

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
            log.warning("[SL-09] _load_first_bar_ts failed: %s", exc)

    def _preload_from_db(self) -> None:
        self._preloading = True
        n_bars = self.cfg.startup_bars + 100
        cutoff = self.cfg.preload_end_ts_ns
        log.info("[SL-09] preloading %d 5m bars per symbol", n_bars)
        try:
            con = sqlite3.connect(self.cfg.db_path)
            total = 0
            for canon in list(self._st.keys()):
                raw = _FM.get(canon, canon)
                db_sym = raw  # DB stores bare symbol (ETH, not ETHUSDT)
                q = (
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='5m' "
                    + ("AND ts_ns <= ? " if cutoff else "")
                    + "ORDER BY ts_ns DESC LIMIT ?"
                )
                params = (db_sym, cutoff, n_bars) if cutoff else (db_sym, n_bars)
                rows = con.execute(q, params).fetchall()
                for _, op, hi, lo, cl, vl in reversed(rows):
                    self._update_indicators(self._st[canon], cl, hi, lo, vl)
                    self._st[canon].bar_count += 1
                total += len(rows)
            con.close()
            log.info("[SL-09] preload complete: %d rows", total)
        except Exception as exc:
            log.error("[SL-09] preload failed: %s", exc)
        finally:
            self._preloading = False
