"""
ElliotV5HO_30m_NT.py — NautilusTrader port of SL-11 ElliotV5HO 30m Neel variant.

Source:  /home/neelesh/freqtrade/user_data/strategies/ElliotV5HO-spot-30m_Neel.py
Alpha:   EWO dip-buy with dynamic volatility-adjusted offset + multi-TF trend filters
TF:      30m (synthesised from 5m bars, 6:1 aggregation)
Informative: 1h EMA50/EMA200 trend filter (per-pair) + BTC 1h trend filter (Entry 2)
Venue:   BINANCE USDT-M Futures

Signal logic (30m bars):
  EWO = (EMA(50) - EMA(200)) / close * 100
  ATR(14), ATR%(14) = ATR/close, ATR%_SMA(50)
  vol_ratio = clip(ATR% / ATR%_SMA, 0.5, 2.0)
  low_offset_dyn = clip(low_offset - vol_k * (vol_ratio - 1), 0.90, 0.99)

  Health filter:
    quote_vol_mean_24h >= 200,000  (48-bar rolling mean of close*vol)
    ATR% <= 10%
    candle_range_pct <= 12%

  Entry 1: close < EMA(17) * low_offset_dyn  AND  EWO > 3.34  AND  RSI(14) < 60
           AND health_ok
  Entry 2: close < EMA(17) * low_offset_dyn  AND  EWO < -17.457
           AND ema50_1h > ema200_1h  AND  btc_ema50_1h > btc_ema200_1h
           AND health_ok

  Exit:    close > EMA(39) * 1.011
  ROI:     {0: 21.5%, 40bars: 13.2%, 87bars: 8.6%, 201bars: 3.0%}
  Stop:    -18.9% hard
  Trailing: activate at +3% profit, trail at 0.5% below peak
  Custom stoploss: tighten to -0.5% after 140min if profit < 0.1%
  Time exit: close after 720min (24 × 30m bars) if profit <= -1%

Params (from buy_params / sell_params):
  base_nb_candles_buy  = 17
  base_nb_candles_sell = 39
  low_offset           = 0.978
  vol_k                = 0.02
  high_offset          = 1.011
  ewo_high             = 3.34
  ewo_low              = -17.457
  rsi_buy              = 60
  fast_ewo             = 50
  slow_ewo             = 200
  stoploss             = 0.189
  time_exit_minutes    = 720
  time_exit_profit     = -0.01
  min_quote_vol_24h    = 200000
  max_atr_pct          = 0.10
  max_candle_range_pct = 0.12
  startup_candle_count = 400 (in 30m bars; = 2400 × 5m bars)

Development log: Development/research/strategy_league/logs/SL-11_ElliotV5HO_30m.md
"""
from __future__ import annotations

import logging
import sqlite3
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarSpecification, BarType
from nautilus_trader.model.enums import BarAggregation, OrderSide, PriceType, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

log = logging.getLogger(__name__)

# ── Symbol mapping ────────────────────────────────────────────────────────────
_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
    "RATS": "1000RATS", "CAT": "1000CAT",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL = frozenset(["LUNA", "LUNC", "USTC", "BNB"])


def _wilder_rsi(prev_g: float, prev_l: float,
                gain: float, loss: float, k: int = 14) -> tuple[float, float, float]:
    alpha = 1.0 / k
    g  = (1 - alpha) * prev_g + alpha * gain
    l_ = (1 - alpha) * prev_l + alpha * loss
    rs = g / l_ if l_ > 1e-10 else 1e9
    return g, l_, 100.0 - 100.0 / (1.0 + rs)


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class ElliotV5HO30mConfig(StrategyConfig, frozen=True):
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    # --- 30m signal params ---
    startup_bars: int = 400          # 30m bars warmup (EMA200 needs ~400)
    base_nb_candles_buy: int = 17
    base_nb_candles_sell: int = 39
    low_offset: float = 0.978
    vol_k: float = 0.02             # dynamic offset volatility scaling
    high_offset: float = 1.011
    ewo_high: float = 3.34
    ewo_low: float = -17.457
    rsi_buy: int = 60
    stoploss: float = 0.189         # 18.9% hard stop

    # Trailing: activate once profit >= trail_offset, trail at trail_positive
    trailing_positive: float = 0.005
    trailing_offset: float = 0.03

    # ROI table: {bars_held: min_profit_to_exit}
    roi_0: float = 0.215
    roi_40: float = 0.132
    roi_87: float = 0.086
    roi_201: float = 0.03

    # Time-based exit
    time_exit_bars: int = 24          # 720min / 30min = 24 bars
    time_exit_profit: float = -0.01   # exit if profit <= this after time_exit_bars

    # Custom stoploss tightening (140min ≈ 5 × 30m bars)
    custom_sl_bars: int = 5           # tighten after 5 bars
    custom_sl_profit: float = 0.001   # if profit < this
    custom_sl_value: float = 0.005    # tighten to -0.5%

    # Health filters
    min_quote_vol_24h: float = 200_000.0
    max_atr_pct: float = 0.10
    max_candle_range_pct: float = 0.12

    # Gate configs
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
    nui_strategy_id: str = "sl11_elliotv5ho_30m_bt"
    nui_mode: str = "backtest"


# ═══════════════════════════════════════════════════════════════════════════════
# 5m → 30m aggregation buffer
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _Agg5to30:
    """Aggregates 6 × 5m bars into 1 synthetic 30m bar."""
    count: int = 0
    open: float = 0.0
    high: float = 0.0
    low: float = 0.0
    close: float = 0.0
    volume: float = 0.0

    def push(self, o: float, h: float, l: float, c: float, v: float) -> bool:
        """Add a 5m bar. Returns True when 30m bar is complete (6th bar)."""
        if self.count == 0:
            self.open = o
            self.high = h
            self.low = l
        else:
            self.high = max(self.high, h)
            self.low = min(self.low, l)
        self.close = c
        self.volume += v
        self.count += 1
        if self.count >= 6:
            return True
        return False

    def reset(self) -> None:
        self.count = 0
        self.volume = 0.0


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol 30m indicator state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S30m:
    ema_buy: Optional[float] = None     # EMA(17)
    ema_sell: Optional[float] = None    # EMA(39)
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

    # ATR(14) for dynamic offset
    atr_prev_close: Optional[float] = None
    atr_n: int = 0
    atr_val: float = 0.0
    atr_pct_buf: deque = field(default_factory=lambda: deque(maxlen=50))

    # Health: quote volume rolling 48-bar (= 24h at 30m)
    quote_vol_buf: deque = field(default_factory=lambda: deque(maxlen=48))

    # G9 notional volume (288 × 5m = 24h, but we track on 30m: 48 bars)
    vol_not: deque = field(default_factory=lambda: deque(maxlen=48))

    bar_count: int = 0
    entry_price: Optional[float] = None
    peak_price: Optional[float] = None
    bars_held: int = 0
    entry_bar_count: int = 0    # bar_count at entry


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol 1h informative state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S1h:
    ema50: Optional[float] = None
    ema200: Optional[float] = None
    bar_count: int = 0


# EMA alphas
_A1H_50  = 2.0 / 51
_A1H_200 = 2.0 / 201


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class ElliotV5HO_30m_NT(Strategy):
    """ElliotV5HO 30m Neel variant ported to NautilusTrader BacktestEngine."""

    def __init__(self, config: ElliotV5HO30mConfig) -> None:
        super().__init__(config)
        self.cfg = config

        self._st: dict[str, _S30m] = {}
        self._agg: dict[str, _Agg5to30] = {}
        self._s1h: dict[str, _S1h] = {}
        self._positions: dict[str, float] = {}
        self._peak: dict[str, float] = {}
        self._bars_held: dict[str, int] = {}

        # BTC 1h trend
        self._btc_1h_ema50: Optional[float] = None
        self._btc_1h_ema200: Optional[float] = None
        self._btc_1h_count: int = 0

        # BTC SMA for G1
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None

        self._preloading: bool = False
        self._first_bar_ts: dict[str, int] = {}

        # EMA alphas for 30m indicators
        self._a_buy  = 2.0 / (config.base_nb_candles_buy + 1)
        self._a_sell = 2.0 / (config.base_nb_candles_sell + 1)
        self._a50    = 2.0 / 51
        self._a200   = 2.0 / 201

        # ROI table: list of (bar_threshold, min_profit) sorted descending
        self._roi = sorted([
            (0, config.roi_0),
            (40, config.roi_40),
            (87, config.roi_87),
            (201, config.roi_201),
        ], key=lambda x: x[0], reverse=True)

        log.info(
            "[SL-11] init: %d symbols, startup=%d bars(30m), stop=%.1f%%, "
            "buy_n=%d sell_n=%d ewo_hi=%.3f ewo_lo=%.3f rsi_buy=%d vol_k=%.3f",
            len(config.universe), config.startup_bars, config.stoploss * 100,
            config.base_nb_candles_buy, config.base_nb_candles_sell,
            config.ewo_high, config.ewo_low, config.rsi_buy, config.vol_k,
        )

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def on_start(self) -> None:
        venue = self.cfg.venue
        syms = [s for s in self.cfg.universe if s not in _BL]

        # Subscribe BTC 1h (for Entry 2 trend filter + G1)
        btc_1h_bt = BarType(
            instrument_id=InstrumentId.from_str(f"BTCUSDT-PERP.{venue}"),
            bar_spec=BarSpecification(1, BarAggregation.HOUR, PriceType.LAST),
        )
        self.subscribe_bars(btc_1h_bt)

        for canon in syms:
            raw = _FM.get(canon, canon)
            inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{venue}")

            # Subscribe 5m bars (we aggregate 6 → 1 synthetic 30m)
            bt_5m = BarType(
                instrument_id=inst_id,
                bar_spec=BarSpecification(5, BarAggregation.MINUTE, PriceType.LAST),
            )
            self.subscribe_bars(bt_5m)

            # Subscribe 1h bars (informative: EMA50/200 trend filter)
            bt_1h = BarType(
                instrument_id=inst_id,
                bar_spec=BarSpecification(1, BarAggregation.HOUR, PriceType.LAST),
            )
            self.subscribe_bars(bt_1h)

            self._st[canon] = _S30m()
            self._agg[canon] = _Agg5to30()
            self._s1h[canon] = _S1h()

        self._load_first_bar_ts()
        if self.cfg.db_path:
            self._preload_from_db()
        log.info("[SL-11] on_start: %d symbols subscribed (5m+1h)", len(syms))

    def on_stop(self) -> None:
        log.info("[SL-11] on_stop")

    # ── Bar handler ───────────────────────────────────────────────────────────

    def on_bar(self, bar: Bar) -> None:
        spec = bar.bar_type.spec
        sym_str = bar.bar_type.instrument_id.symbol.value
        sym = sym_str.replace("-PERP", "")
        if not sym.endswith("USDT"):
            return
        base = sym[:-4]
        canon = _FR.get(base, base)
        agg = spec.aggregation

        # BTC 1h → trend filter EMAs + G1 buffer
        if canon == "BTC" and agg == BarAggregation.HOUR:
            close = float(bar.close)
            self._btc_sma_buf.append(close)
            if len(self._btc_sma_buf) >= self.cfg.btc_sma_bars:
                self._btc_sma = sum(self._btc_sma_buf) / self.cfg.btc_sma_bars
            # BTC 1h EMA50/200 for Entry 2 filter
            if self._btc_1h_ema50 is None:
                self._btc_1h_ema50 = close
                self._btc_1h_ema200 = close
            else:
                self._btc_1h_ema50  += _A1H_50  * (close - self._btc_1h_ema50)
                self._btc_1h_ema200 += _A1H_200 * (close - self._btc_1h_ema200)
            self._btc_1h_count += 1
            return

        if canon not in self._st:
            return

        # 1h informative bars → per-pair EMA50/200
        if agg == BarAggregation.HOUR:
            self._process_1h(canon, bar)
            return

        # 5m bars → aggregate into 30m
        if agg == BarAggregation.MINUTE:
            ag = self._agg[canon]
            complete = ag.push(
                float(bar.open), float(bar.high),
                float(bar.low), float(bar.close), float(bar.volume),
            )
            if complete:
                self._process_30m(canon, ag.open, ag.high, ag.low,
                                  ag.close, ag.volume, bar.ts_event)
                ag.reset()

    # ── 1h informative processor ──────────────────────────────────────────────

    def _process_1h(self, canon: str, bar: Bar) -> None:
        st = self._s1h[canon]
        close = float(bar.close)
        if st.ema50 is None:
            st.ema50 = close
            st.ema200 = close
        else:
            st.ema50  += _A1H_50  * (close - st.ema50)
            st.ema200 += _A1H_200 * (close - st.ema200)
        st.bar_count += 1

    # ── 30m bar processor ─────────────────────────────────────────────────────

    def _process_30m(self, canon: str, op: float, hi: float,
                     lo: float, cl: float, vol: float,
                     ts_event: int) -> None:
        st = self._st[canon]
        self._update_indicators(st, op, hi, lo, cl, vol)
        st.bar_count += 1

        if self._preloading:
            return
        if st.bar_count < self.cfg.startup_bars:
            return

        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        nt_has_pos = bool(self.cache.positions_open(instrument_id=inst_id))

        # ── Position management ───────────────────────────────────────────────
        if canon in self._positions:
            entry = self._positions[canon]
            peak  = self._peak.get(canon, cl)
            if cl > peak:
                self._peak[canon] = cl
                peak = cl
            profit = (cl - entry) / entry
            bars_h = self._bars_held.get(canon, 0) + 1
            self._bars_held[canon] = bars_h

            # Hard stop
            if cl <= entry * (1.0 - self.cfg.stoploss):
                log.info("[SL-11] %s HARD-STOP close=%.4f entry=%.4f", canon, cl, entry)
                self._close_position(canon, inst_id, reason="hard_stop")
                return

            # Custom stoploss: tighten after N bars if barely profitable
            if bars_h >= self.cfg.custom_sl_bars and profit < self.cfg.custom_sl_profit:
                if cl <= entry * (1.0 - self.cfg.custom_sl_value):
                    log.info("[SL-11] %s CUSTOM-SL close=%.4f entry=%.4f bars=%d",
                             canon, cl, entry, bars_h)
                    self._close_position(canon, inst_id, reason="custom_sl")
                    return

            # Trailing stop: once peak profit >= trail_offset, trail at trail_positive
            if profit >= self.cfg.trailing_offset:
                trail_level = peak * (1.0 - self.cfg.trailing_positive)
                if cl < trail_level:
                    log.info("[SL-11] %s TRAIL-STOP close=%.4f trail=%.4f peak=%.4f",
                             canon, cl, trail_level, peak)
                    self._close_position(canon, inst_id, reason="trail_stop")
                    return

            # ROI exit: check from longest holding period down
            for bar_thresh, min_profit in self._roi:
                if bars_h >= bar_thresh and profit >= min_profit:
                    log.info("[SL-11] %s ROI-EXIT bars=%d profit=%.3f%% thresh=%.3f%%",
                             canon, bars_h, profit * 100, min_profit * 100)
                    self._close_position(canon, inst_id, reason="roi")
                    return

            # Time-based exit
            if bars_h >= self.cfg.time_exit_bars and profit <= self.cfg.time_exit_profit:
                log.info("[SL-11] %s TIME-EXIT bars=%d profit=%.3f%%",
                         canon, bars_h, profit * 100)
                self._close_position(canon, inst_id, reason="time_exit")
                return

        # ── NT cache sync (BUG-3) ────────────────────────────────────────────
        if nt_has_pos and canon not in self._positions:
            self._positions[canon] = cl
            self._peak[canon] = cl
            self._bars_held[canon] = 0

        # ── Exit signal ──────────────────────────────────────────────────────
        if canon in self._positions and st.ema_sell is not None:
            if cl > st.ema_sell * self.cfg.high_offset:
                log.info("[SL-11] %s EXIT signal close=%.4f ema_sell=%.4f",
                         canon, cl, st.ema_sell)
                self._close_position(canon, inst_id, reason="signal")
                return

        # ── Gate checks ──────────────────────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            return
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return

        # ── Entry ────────────────────────────────────────────────────────────
        if (canon not in self._positions and not nt_has_pos
                and st.ema_buy is not None and st.ema50 is not None
                and st.ema200 is not None and st.rsi_val is not None):

            ewo = (st.ema50 - st.ema200) / cl * 100.0
            dyn_offset = self._dynamic_offset(st)

            # Health filter
            health_ok = self._health_ok(st, cl, hi, lo)

            sig1 = (cl < st.ema_buy * dyn_offset
                    and ewo > self.cfg.ewo_high
                    and st.rsi_val < self.cfg.rsi_buy
                    and health_ok)

            # Entry 2: knife-catch with 1h trend filters
            pair_1h = self._s1h.get(canon)
            pair_trend_ok = (pair_1h is not None
                             and pair_1h.ema50 is not None
                             and pair_1h.ema200 is not None
                             and pair_1h.ema50 > pair_1h.ema200)
            btc_trend_ok = (self._btc_1h_ema50 is not None
                            and self._btc_1h_ema200 is not None
                            and self._btc_1h_ema50 > self._btc_1h_ema200)

            sig2 = (cl < st.ema_buy * dyn_offset
                    and ewo < self.cfg.ewo_low
                    and pair_trend_ok
                    and btc_trend_ok
                    and health_ok)

            if sig1 or sig2:
                if self.cfg.rc1_enabled and not self._rc1_ok(canon, ts_event):
                    return
                if len(self._positions) < self.cfg.max_open_trades:
                    log.info(
                        "[SL-11] %s ENTRY close=%.4f ewo=%.3f rsi=%.1f "
                        "dyn_off=%.4f sig1=%s sig2=%s open=%d/%d",
                        canon, cl, ewo, st.rsi_val, dyn_offset,
                        sig1, sig2, len(self._positions) + 1, self.cfg.max_open_trades,
                    )
                    self._open_position(canon, inst_id, cl)
                    self._peak[canon] = cl
                    self._bars_held[canon] = 0

    # ── Dynamic volatility-adjusted offset ────────────────────────────────────

    def _dynamic_offset(self, st: _S30m) -> float:
        """
        low_offset_dyn = clip(low_offset - vol_k * (vol_ratio - 1), 0.90, 0.99)
        where vol_ratio = clip(ATR% / ATR%_SMA50, 0.5, 2.0)
        """
        if not st.atr_pct_buf or st.atr_val <= 0 or st.atr_prev_close is None:
            return self.cfg.low_offset

        atr_pct = st.atr_val / st.atr_prev_close if st.atr_prev_close > 0 else 0
        if len(st.atr_pct_buf) < 10:
            return self.cfg.low_offset
        atr_pct_sma = sum(st.atr_pct_buf) / len(st.atr_pct_buf)
        if atr_pct_sma < 1e-10:
            return self.cfg.low_offset

        vol_ratio = max(0.5, min(2.0, atr_pct / atr_pct_sma))
        dyn = self.cfg.low_offset - self.cfg.vol_k * (vol_ratio - 1.0)
        return max(0.90, min(0.99, dyn))

    # ── Health filter ─────────────────────────────────────────────────────────

    def _health_ok(self, st: _S30m, cl: float, hi: float, lo: float) -> bool:
        # Quote volume 24h mean
        if st.quote_vol_buf:
            qv_mean = sum(st.quote_vol_buf) / len(st.quote_vol_buf)
            if qv_mean < self.cfg.min_quote_vol_24h:
                return False

        # ATR% check
        if st.atr_prev_close and st.atr_prev_close > 0:
            atr_pct = st.atr_val / st.atr_prev_close
            if atr_pct > self.cfg.max_atr_pct:
                return False

        # Candle range
        if cl > 0:
            candle_range = (hi - lo) / cl
            if candle_range > self.cfg.max_candle_range_pct:
                return False

        return True

    # ── Indicator updates ─────────────────────────────────────────────────────

    def _update_indicators(self, st: _S30m, op: float, hi: float,
                           lo: float, cl: float, vol: float) -> None:
        # EMAs
        if st.ema_buy is None:
            st.ema_buy = st.ema_sell = st.ema50 = st.ema200 = cl
        else:
            st.ema_buy  += self._a_buy  * (cl - st.ema_buy)
            st.ema_sell += self._a_sell * (cl - st.ema_sell)
            st.ema50    += self._a50    * (cl - st.ema50)
            st.ema200   += self._a200   * (cl - st.ema200)

        # RSI(14) Wilder
        if st.rsi_prev is not None:
            chg  = cl - st.rsi_prev
            gain = max(chg, 0.0)
            loss = max(-chg, 0.0)
            if st.rsi_n < 14:
                st.rsi_g_sum += gain
                st.rsi_l_sum += loss
                st.rsi_n += 1
                if st.rsi_n == 14:
                    st.rsi_g = st.rsi_g_sum / 14
                    st.rsi_l = st.rsi_l_sum / 14
                    rs = st.rsi_g / st.rsi_l if st.rsi_l > 1e-10 else 1e9
                    st.rsi_val = 100.0 - 100.0 / (1.0 + rs)
            else:
                st.rsi_g, st.rsi_l, st.rsi_val = _wilder_rsi(
                    st.rsi_g, st.rsi_l, gain, loss)
        st.rsi_prev = cl

        # ATR(14) Wilder for dynamic offset
        if st.atr_prev_close is not None:
            tr = max(hi - lo, abs(hi - st.atr_prev_close), abs(lo - st.atr_prev_close))
            if st.atr_n < 14:
                st.atr_val += tr / 14.0
                st.atr_n += 1
            else:
                alpha_w = 1.0 / 14
                st.atr_val = st.atr_val * (1 - alpha_w) + tr * alpha_w
            # ATR% for SMA buffer
            if cl > 0:
                st.atr_pct_buf.append(st.atr_val / cl)
        st.atr_prev_close = cl

        # Quote volume for health filter
        st.quote_vol_buf.append(cl * vol)
        st.vol_not.append(cl * vol)

    # ── Order management ──────────────────────────────────────────────────────

    def _open_position(self, canon: str, inst_id: InstrumentId,
                       close: float) -> None:
        if self.cache.positions_open(instrument_id=inst_id):
            self._positions[canon] = close
            return
        instrument = self.cache.instrument(inst_id)
        if instrument is None:
            return
        qty = instrument.make_qty(
            (self.cfg.initial_equity / max(self.cfg.max_open_trades, 1))
            * (1 - self.cfg.fee) / close
        )
        self.submit_order(self.order_factory.market(
            instrument_id=inst_id, order_side=OrderSide.BUY,
            quantity=qty, time_in_force=TimeInForce.IOC,
        ))
        self._positions[canon] = close

    def _close_position(self, canon: str, inst_id: InstrumentId,
                        reason: str = "") -> None:
        positions = self.cache.positions_open(instrument_id=inst_id)
        if not positions:
            self._positions.pop(canon, None)
            self._peak.pop(canon, None)
            self._bars_held.pop(canon, None)
            return
        for pos in positions:
            self.close_position(pos)
        self._positions.pop(canon, None)
        self._peak.pop(canon, None)
        self._bars_held.pop(canon, None)
        log.info("[SL-11] %s CLOSE reason=%s", canon, reason)

    # ── Gates ─────────────────────────────────────────────────────────────────

    def _g1_ok(self) -> bool:
        if self._btc_sma is None or not self._btc_sma_buf:
            return True
        return self._btc_sma_buf[-1] > self._btc_sma

    def _g9_ok(self, st: _S30m) -> bool:
        if len(st.vol_not) < 48:
            return True
        return sum(st.vol_not) / (len(st.vol_not) / 48.0) >= self.cfg.min_daily_notional_usdt

    def _rc1_ok(self, canon: str, ts_event_ns: int) -> bool:
        first = self._first_bar_ts.get(canon)
        if first is None:
            return True
        return ts_event_ns >= first + self.cfg.min_history_months * 30 * 86400 * 1_000_000_000

    # ── DB preload ────────────────────────────────────────────────────────────

    def _load_first_bar_ts(self) -> None:
        if not self.cfg.db_path:
            return
        try:
            con = sqlite3.connect(self.cfg.db_path)
            for sym, ts in con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles "
                "WHERE venue='BINANCE' AND timeframe='5m' GROUP BY symbol"
            ).fetchall():
                base = sym.replace("USDT", "")
                canon = _FR.get(base, base)
                self._first_bar_ts[base] = ts
                self._first_bar_ts[canon] = ts
            con.close()
        except Exception as exc:
            log.warning("[SL-11] _load_first_bar_ts failed: %s", exc)

    def _preload_from_db(self) -> None:
        """
        Pre-populate 30m (via 5m aggregation) and 1h indicator state from DB.
        """
        self._preloading = True
        # 400 × 30m bars = 2400 × 5m bars + buffer
        n_5m = (self.cfg.startup_bars + 50) * 6
        n_1h = 250   # 200 + buffer for EMA200
        cutoff = self.cfg.preload_end_ts_ns

        log.info("[SL-11] preloading: %d 5m bars (→%d synthetic 30m) + %d 1h bars per symbol",
                 n_5m, n_5m // 6, n_1h)

        try:
            con = sqlite3.connect(self.cfg.db_path)

            # BTC 1h preload (for trend filter + G1)
            btc_rows = con.execute(
                "SELECT ts_ns, close FROM candles "
                "WHERE symbol='BTC' AND venue='BINANCE' AND timeframe='1h' "
                + ("AND ts_ns <= ? " if cutoff else "")
                + "ORDER BY ts_ns DESC LIMIT ?",
                ((cutoff, self.cfg.btc_sma_bars + 100) if cutoff
                 else (self.cfg.btc_sma_bars + 100,)),
            ).fetchall()
            for _, cl in reversed(btc_rows):
                self._btc_sma_buf.append(cl)
                if self._btc_1h_ema50 is None:
                    self._btc_1h_ema50 = cl
                    self._btc_1h_ema200 = cl
                else:
                    self._btc_1h_ema50  += _A1H_50  * (cl - self._btc_1h_ema50)
                    self._btc_1h_ema200 += _A1H_200 * (cl - self._btc_1h_ema200)
                self._btc_1h_count += 1
            if len(self._btc_sma_buf) >= self.cfg.btc_sma_bars:
                self._btc_sma = sum(self._btc_sma_buf) / self.cfg.btc_sma_bars

            total_30m = 0
            total_1h = 0

            for canon in list(self._st.keys()):
                db_sym = _FM.get(canon, canon)

                # 1h informative preload
                rows_1h = con.execute(
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='1h' "
                    + ("AND ts_ns <= ? " if cutoff else "")
                    + "ORDER BY ts_ns DESC LIMIT ?",
                    ((db_sym, cutoff, n_1h) if cutoff else (db_sym, n_1h)),
                ).fetchall()
                for _, _, _, _, cl, _ in reversed(rows_1h):
                    self._process_1h_preload(canon, cl)
                if rows_1h:
                    total_1h += 1

                # 5m → aggregate into 30m
                rows_5m = con.execute(
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='5m' "
                    + ("AND ts_ns <= ? " if cutoff else "")
                    + "ORDER BY ts_ns DESC LIMIT ?",
                    ((db_sym, cutoff, n_5m) if cutoff else (db_sym, n_5m)),
                ).fetchall()

                ag = _Agg5to30()
                bars_fed = 0
                for _, op, hi, lo, cl, vl in reversed(rows_5m):
                    complete = ag.push(op, hi, lo, cl, vl)
                    if complete:
                        self._update_indicators(self._st[canon],
                                                ag.open, ag.high, ag.low,
                                                ag.close, ag.volume)
                        self._st[canon].bar_count += 1
                        bars_fed += 1
                        ag.reset()
                if bars_fed > 0:
                    total_30m += 1

            con.close()
            log.info("[SL-11] preload done: %d/%d 30m, %d/%d 1h symbols warmed",
                     total_30m, len(self._st), total_1h, len(self._s1h))
        except Exception as exc:
            log.error("[SL-11] preload failed: %s", exc)
        finally:
            self._preloading = False

    def _process_1h_preload(self, canon: str, close: float) -> None:
        st = self._s1h[canon]
        if st.ema50 is None:
            st.ema50 = close
            st.ema200 = close
        else:
            st.ema50  += _A1H_50  * (close - st.ema50)
            st.ema200 += _A1H_200 * (close - st.ema200)
        st.bar_count += 1
