"""
RalliV1_NT.py — NautilusTrader port of SL-08 RalliV1.

Source:  Strategy League / 2024.42.RalliV1/RalliV1/RalliV1.py
Alpha:   6-condition EWO dip-buy with HMA50-based exit
TF:      5m (pure signal, inf_1h declared but not used)
Venue:   BINANCE USDT-M Futures

IMPORTANT: EWO in RalliV1 divides by LOW, not close!
  EWO = (EMA(50) - EMA(200)) / low * 100

Signal logic:
  All entries require: rsi_fast(4) > 4 AND rsi_fast(4) < 35

  Group A (ema_buy < ema_100):
    A1: sma9 < ema_buy AND close < ema_buy*0.975 AND EWO > 2.327
        AND rsi(14) < 45 AND close < ema_sell*0.991
    A2: sma9 < ema_buy AND close < ema_buy*0.955 AND EWO > -2.327
        AND rsi(14) < 45 AND close < ema_sell*0.991 AND rsi < 25
    A3: sma9 < ema_buy AND close < ema_buy*0.975 AND EWO < -20.988
        AND close < ema_sell*0.991

  Group B (ema_buy >= ema_100):
    B1: close < ema_buy*0.975 AND EWO > 2.327 AND rsi < 60
        AND close < ema_sell*0.991
    B2: close < ema_buy*0.955 AND EWO > -2.327 AND rsi < 60
        AND close < ema_sell*0.991 AND rsi < 25
    B3: close < ema_buy*0.975 AND EWO < -20.988 AND close < ema_sell*0.991

  Exit:    (hma50 > ema_100 AND close > sma9 AND close > ema_sell*0.997
            AND rsi_fast > rsi_slow)
        OR (close < ema_100 AND close > ema_sell*0.991 AND rsi_fast > rsi_slow)
        WITH guard: if rsi(14) < 45 AND hma50 > ema_100 → suppress exit
           (from FT confirm_trade_exit: don't exit on sell signal if in that state)

  Stop:    -30% hard
  Warmup:  200 bars

Params (default from buy_params / sell_params):
  base_nb_candles_buy  = 14   (EMA(14) for entry)
  base_nb_candles_sell = 24   (EMA(24) for exit)
  low_offset           = 0.975
  low_offset_2         = 0.955
  high_offset          = 0.991
  high_offset_2        = 0.997
  ewo_high             = 2.327
  ewo_high_2           = -2.327
  ewo_low              = -20.988
  rsi_buy              = 60
  rsi_buy_2            = 45

Development log: Development/research/strategy_league/logs/SL-08_RalliV1.md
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
    a = 1.0 / k
    g2 = (1 - a) * g + a * gain
    l2 = (1 - a) * l_ + a * loss
    rs = g2 / l2 if l2 > 1e-10 else 1e9
    return g2, l2, 100.0 - 100.0 / (1.0 + rs)


def _wma(vals: list[float], n: int) -> Optional[float]:
    data = vals[-n:]
    if len(data) < n:
        return None
    w = n * (n + 1) / 2
    return sum((i + 1) * v for i, v in enumerate(data)) / w


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class RalliV1Config(StrategyConfig, frozen=True):
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    startup_bars: int = 200
    base_nb_candles_buy: int = 14
    base_nb_candles_sell: int = 24
    low_offset: float = 0.975
    low_offset_2: float = 0.955
    high_offset: float = 0.991
    high_offset_2: float = 0.997
    ewo_high: float = 2.327
    ewo_high_2: float = -2.327
    ewo_low: float = -20.988
    rsi_buy: int = 60        # Group B
    rsi_buy_2: int = 45      # Group A
    stoploss: float = 0.30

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
    nui_strategy_id: str = "sl08_ralliv1_bt"
    nui_mode: str = "backtest"


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol indicator state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S5m:
    ema_buy: Optional[float] = None    # EMA(14)
    ema_sell: Optional[float] = None   # EMA(24)
    ema100: Optional[float] = None
    ema50: Optional[float] = None      # for EWO
    ema200: Optional[float] = None     # for EWO

    sma9_buf: deque = field(default_factory=lambda: deque(maxlen=9))
    sma9_val: Optional[float] = None

    # RSI(14)
    rsi_g: Optional[float] = None
    rsi_l: Optional[float] = None
    rsi_prev: Optional[float] = None
    rsi_n: int = 0; rsi_g_sum: float = 0.0; rsi_l_sum: float = 0.0
    rsi_val: Optional[float] = None

    # RSI_fast(4)
    rsi4_g: Optional[float] = None
    rsi4_l: Optional[float] = None
    rsi4_prev: Optional[float] = None
    rsi4_n: int = 0; rsi4_g_sum: float = 0.0; rsi4_l_sum: float = 0.0
    rsi4_val: Optional[float] = None

    # RSI_slow(20)
    rsi20_g: Optional[float] = None
    rsi20_l: Optional[float] = None
    rsi20_prev: Optional[float] = None
    rsi20_n: int = 0; rsi20_g_sum: float = 0.0; rsi20_l_sum: float = 0.0
    rsi20_val: Optional[float] = None

    # HMA(50): WMA(25)/WMA(50) → raw → WMA(7)
    close_buf50: deque = field(default_factory=lambda: deque(maxlen=50))
    hma50_raw: deque = field(default_factory=lambda: deque(maxlen=7))
    hma50_val: Optional[float] = None

    prev_low: Optional[float] = None   # for EWO (divides by low)

    vol_not: deque = field(default_factory=lambda: deque(maxlen=8640))
    bar_count: int = 0
    first_bar_ts_ns: Optional[int] = None


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class RalliV1_NT(Strategy):
    """RalliV1 ported to NautilusTrader BacktestEngine."""

    def __init__(self, config: RalliV1Config) -> None:
        super().__init__(config)
        self.cfg = config
        self._st: dict[str, _S5m] = {}
        self._positions: dict[str, float] = {}
        # FIX-SL08-A/B: track entry bar count for ROI + time-based stop
        self._entry_bar: dict[str, int] = {}  # canon → st.bar_count at entry
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None
        self._preloading: bool = False
        self._first_bar_ts: dict[str, int] = {}

        self._a_buy  = 2.0 / (config.base_nb_candles_buy + 1)
        self._a_sell = 2.0 / (config.base_nb_candles_sell + 1)
        self._a50    = 2.0 / 51
        self._a100   = 2.0 / 101
        self._a200   = 2.0 / 201

        log.info(
            "[SL-08] init: %d symbols, startup=%d bars, stop=%.0f%%",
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
        log.info("[SL-08] on_start: %d symbols subscribed", len(syms))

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

        # ── Stop loss (with FIX-SL08-B: time-based tightening) ─────────────────
        if canon in self._positions:
            entry = self._positions[canon]
            profit_pct = (close - entry) / entry
            bars_held = st.bar_count - self._entry_bar.get(canon, st.bar_count)
            # FIX-SL08-B: FT custom_stoploss: after 140min (28 5m-bars) with
            # profit < 0.1%, tighten stop to -0.5%. Catches stagnant trades.
            effective_stop = self.cfg.stoploss  # default 30%
            if bars_held >= 28 and profit_pct < 0.001:
                effective_stop = 0.005  # -0.5%
            if close <= entry * (1.0 - effective_stop):
                reason = "time_stop" if effective_stop < self.cfg.stoploss else "stop"
                log.info("[SL-08] %s %s close=%.4f entry=%.4f bars=%d profit=%.2f%%",
                         canon, reason.upper(), close, entry, bars_held, profit_pct * 100)
                self._close_position(canon, bar, reason)
                return

        # ── NT cache sync (BUG-3) ─────────────────────────────────────────────
        if nt_has_pos and canon not in self._positions:
            self._positions[canon] = close
            self._entry_bar[canon] = st.bar_count  # approximate

        # ── FIX-SL08-A: ROI table exits ──────────────────────────────────────
        # FT: {"0": 0.04, "40": 0.032, "87": 0.018, "201": 0}
        # 5m bars: 40 bars=200min, 87=435min, 201=1005min
        if canon in self._positions:
            entry = self._positions[canon]
            profit_pct = (close - entry) / entry
            bars_held = st.bar_count - self._entry_bar.get(canon, st.bar_count)
            roi_target = None
            if bars_held >= 201:
                roi_target = 0.0     # breakeven exit
            elif bars_held >= 87:
                roi_target = 0.018   # 1.8%
            elif bars_held >= 40:
                roi_target = 0.032   # 3.2%
            else:
                roi_target = 0.04    # 4%
            if profit_pct >= roi_target:
                log.info("[SL-08] %s ROI EXIT profit=%.2f%% target=%.1f%% bars=%d",
                         canon, profit_pct * 100, roi_target * 100, bars_held)
                self._close_position(canon, bar, "roi")
                return

        # ── Exit signal ───────────────────────────────────────────────────────
        if (canon in self._positions
                and st.ema_sell is not None and st.ema100 is not None
                and st.hma50_val is not None and st.sma9_val is not None
                and st.rsi4_val is not None and st.rsi20_val is not None
                and st.rsi_val is not None):

            rsi_fast_gt_slow = st.rsi4_val > st.rsi20_val
            exit_a = (st.hma50_val > st.ema100
                      and close > st.sma9_val
                      and close > st.ema_sell * self.cfg.high_offset_2
                      and rsi_fast_gt_slow)
            exit_b = (close < st.ema100
                      and close > st.ema_sell * self.cfg.high_offset
                      and rsi_fast_gt_slow)
            # FT confirm_trade_exit guard: suppress if rsi<45 AND hma50>ema100
            suppress = st.rsi_val < 45 and st.hma50_val > st.ema100
            if (exit_a or exit_b) and not suppress:
                log.info("[SL-08] %s EXIT close=%.4f hma50=%.4f ema100=%.4f",
                         canon, close, st.hma50_val, st.ema100)
                self._close_position(canon, bar, "signal")
                return

        # ── Gates ─────────────────────────────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            return
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return

        # ── Entry ─────────────────────────────────────────────────────────────
        if (canon not in self._positions and not nt_has_pos
                and st.ema_buy is not None and st.ema_sell is not None
                and st.ema100 is not None and st.ema50 is not None
                and st.ema200 is not None and st.rsi_val is not None
                and st.rsi4_val is not None and st.sma9_val is not None
                and st.prev_low is not None):

            # EWO divides by low (FT source)
            ewo = (st.ema50 - st.ema200) / st.prev_low * 100.0
            rfi = st.rsi4_val
            # All entries require rsi_fast > 4 AND rsi_fast < 35
            rfi_ok = 4 < rfi < 35

            if not rfi_ok:
                return

            grp_a = st.ema_buy < st.ema100
            signal = False

            if grp_a:
                a1 = (st.sma9_val < st.ema_buy
                      and close < st.ema_buy * self.cfg.low_offset
                      and ewo > self.cfg.ewo_high
                      and st.rsi_val < self.cfg.rsi_buy_2
                      and close < st.ema_sell * self.cfg.high_offset)
                a2 = (st.sma9_val < st.ema_buy
                      and close < st.ema_buy * self.cfg.low_offset_2
                      and ewo > self.cfg.ewo_high_2
                      and st.rsi_val < self.cfg.rsi_buy_2
                      and close < st.ema_sell * self.cfg.high_offset
                      and st.rsi_val < 25)
                a3 = (st.sma9_val < st.ema_buy
                      and close < st.ema_buy * self.cfg.low_offset
                      and ewo < self.cfg.ewo_low
                      and close < st.ema_sell * self.cfg.high_offset)
                signal = a1 or a2 or a3
            else:
                b1 = (close < st.ema_buy * self.cfg.low_offset
                      and ewo > self.cfg.ewo_high
                      and st.rsi_val < self.cfg.rsi_buy
                      and close < st.ema_sell * self.cfg.high_offset)
                b2 = (close < st.ema_buy * self.cfg.low_offset_2
                      and ewo > self.cfg.ewo_high_2
                      and st.rsi_val < self.cfg.rsi_buy
                      and close < st.ema_sell * self.cfg.high_offset
                      and st.rsi_val < 25)
                b3 = (close < st.ema_buy * self.cfg.low_offset
                      and ewo < self.cfg.ewo_low
                      and close < st.ema_sell * self.cfg.high_offset)
                signal = b1 or b2 or b3

            if signal:
                if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar.ts_event):
                    return
                if len(self._positions) < self.cfg.max_open_trades:
                    log.info(
                        "[SL-08] %s ENTRY close=%.4f ewo=%.3f rsi=%.1f rfi=%.1f "
                        "grp=%s open=%d/%d",
                        canon, close, ewo, st.rsi_val, rfi,
                        "A" if grp_a else "B",
                        len(self._positions) + 1, self.cfg.max_open_trades,
                    )
                    self._open_position(canon, bar)

    def _update_indicators(self, st: _S5m, close: float, high: float,
                           low: float, volume: float) -> None:
        # EMAs
        if st.ema_buy is None:
            st.ema_buy = st.ema_sell = st.ema50 = st.ema100 = st.ema200 = close
        else:
            st.ema_buy  += self._a_buy  * (close - st.ema_buy)
            st.ema_sell += self._a_sell * (close - st.ema_sell)
            st.ema50    += self._a50    * (close - st.ema50)
            st.ema100   += self._a100   * (close - st.ema100)
            st.ema200   += self._a200   * (close - st.ema200)

        # SMA(9)
        st.sma9_buf.append(close)
        if len(st.sma9_buf) == 9:
            st.sma9_val = sum(st.sma9_buf) / 9

        # RSI helper
        def _update_rsi(prev, g, l_, gs, ls, n, k):
            if prev is None: return close, g, l_, gs, ls, n, None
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

        p, g, l_, gs, ls, n, v = _update_rsi(st.rsi_prev, st.rsi_g, st.rsi_l,
                                               st.rsi_g_sum, st.rsi_l_sum, st.rsi_n, 14)
        st.rsi_prev = p; st.rsi_g = g; st.rsi_l = l_
        st.rsi_g_sum = gs; st.rsi_l_sum = ls; st.rsi_n = n
        if v is not None: st.rsi_val = v

        p, g, l_, gs, ls, n, v = _update_rsi(st.rsi4_prev, st.rsi4_g, st.rsi4_l,
                                               st.rsi4_g_sum, st.rsi4_l_sum, st.rsi4_n, 4)
        st.rsi4_prev = p; st.rsi4_g = g; st.rsi4_l = l_
        st.rsi4_g_sum = gs; st.rsi4_l_sum = ls; st.rsi4_n = n
        if v is not None: st.rsi4_val = v

        p, g, l_, gs, ls, n, v = _update_rsi(st.rsi20_prev, st.rsi20_g, st.rsi20_l,
                                               st.rsi20_g_sum, st.rsi20_l_sum, st.rsi20_n, 20)
        st.rsi20_prev = p; st.rsi20_g = g; st.rsi20_l = l_
        st.rsi20_g_sum = gs; st.rsi20_l_sum = ls; st.rsi20_n = n
        if v is not None: st.rsi20_val = v

        # HMA(50)
        st.close_buf50.append(close)
        if len(st.close_buf50) >= 50:
            buf = list(st.close_buf50)
            w25 = _wma(buf, 25); w50 = _wma(buf, 50)
            if w25 is not None and w50 is not None:
                st.hma50_raw.append(2 * w25 - w50)
                if len(st.hma50_raw) >= 7:
                    st.hma50_val = _wma(list(st.hma50_raw), 7)

        st.prev_low = low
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
        # FIX-SL08-A/B: track entry bar for ROI + time-based stop
        self._entry_bar[canon] = self._st[canon].bar_count

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        positions = self.cache.positions_open(instrument_id=inst_id)
        if not positions:
            self._positions.pop(canon, None); return
        for pos in positions:
            self.close_position(pos)
        self._positions.pop(canon, None)
        self._entry_bar.pop(canon, None)
        log.info("[SL-08] %s CLOSE reason=%s", canon, reason)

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
            log.warning("[SL-08] _load_first_bar_ts: %s", exc)

    def _preload_from_db(self) -> None:
        self._preloading = True
        n_bars = self.cfg.startup_bars + 100
        cutoff = self.cfg.preload_end_ts_ns
        log.info("[SL-08] preloading %d 5m bars per symbol", n_bars)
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
                    self._update_indicators(self._st[canon], cl, hi, lo, vl)
                    self._st[canon].bar_count += 1
                total += len(rows)
            con.close()
            log.info("[SL-08] preload complete: %d rows", total)
        except Exception as exc:
            log.error("[SL-08] preload failed: %s", exc)
        finally:
            self._preloading = False
