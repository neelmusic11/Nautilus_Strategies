"""
SMAOffsetProtectOptV1_NT.py — NautilusTrader port of SL-07 SMAOffsetProtectOptV1.

Source:  Strategy League / 2024.52.SMAOffsetProtectOptV1/SMAOffsetProtectOptV1.py
Alpha:   EWO (Elliott Wave Oscillator) dip-buy with EMA offset filter
TF:      5m (informative_tf declared in FT source but NOT used in entry/exit logic — pure 5m)
Venue:   BINANCE USDT-M Futures

Signal logic:
  EWO = (EMA(50) - EMA(200)) / close * 100
  Entry 1: close < EMA(13) * 0.978  AND  EWO > 5.835   AND  RSI(14) < 55
  Entry 2: close < EMA(13) * 0.978  AND  EWO < -19.909
  Exit:    close > EMA(18) * 1.012
  Stop:    -15% hard

Params (default from buy_params / sell_params):
  base_nb_candles_buy  = 13   (EMA for entry)
  base_nb_candles_sell = 18   (EMA for exit)
  low_offset           = 0.978
  high_offset          = 1.012
  ewo_high             = 5.835
  ewo_low              = -19.909
  rsi_buy              = 55
  fast_ewo             = 50
  slow_ewo             = 200
  stoploss             = -0.15
  startup_candle_count = 30

Development log: Development/research/strategy_league/logs/SL-07_SMAOffsetProtectOptV1.md
"""
from __future__ import annotations

import logging
import sqlite3
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.core.datetime import unix_nanos_to_dt
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

log = logging.getLogger(__name__)

# ── Symbol mapping ─────────────────────────────────────────────────────────────
_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL = frozenset(["LUNA", "LUNC", "USTC", "BNB"])


def _wilder_rsi(prev_g: Optional[float], prev_l: Optional[float],
                gain: float, loss: float, k: int = 14) -> tuple[float, float, Optional[float]]:
    """Update Wilder RSI. Returns (new_avg_gain, new_avg_loss, rsi_value)."""
    alpha = 1.0 / k
    g = (1 - alpha) * prev_g + alpha * gain
    l_ = (1 - alpha) * prev_l + alpha * loss
    rs = g / l_ if l_ > 1e-10 else 1e9
    return g, l_, 100.0 - 100.0 / (1.0 + rs)


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class SMAOffsetProtectOptV1Config(StrategyConfig, frozen=True):
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    # Signal params — FIX-SL07-A: realigned to FT Neel buy_params/sell_params
    startup_bars: int = 200  # FIX-SL07-D: was 30, needs 200 for EMA(200) convergence
    base_nb_candles_buy: int = 16    # FT Neel: 16 (was 13)
    base_nb_candles_sell: int = 49   # FT Neel: 49 (was 18 — massive drift)
    low_offset: float = 0.978        # matches FT
    high_offset: float = 1.006       # FT Neel: 1.006 (was 1.012)
    ewo_high: float = 5.638          # FT Neel: 5.638 (was 5.835)
    ewo_low: float = -19.993         # FT Neel: -19.993 (was -19.909)
    rsi_buy: int = 61                # FT Neel: 61 (was 55)
    stoploss: float = 0.50           # FIX-SL07-C: FT Neel: -0.50 (was 0.15)
    roi_pct: float = 0.013           # FIX-SL07-B: FT minimal_roi {"0": 0.013}

    # Gates
    g1_enabled: bool = False
    btc_sma_bars: int = 4800
    g9_enabled: bool = False
    min_daily_notional_usdt: float = 1_000_000.0
    rc1_enabled: bool = False
    min_history_months: int = 6

    # Runner-compat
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
    nui_strategy_id: str = "sl07_smaoffset_bt"
    nui_mode: str = "backtest"


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol indicator state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S5m:
    # EMA(buy_n), EMA(sell_n), EMA(50), EMA(200)
    ema_buy: Optional[float] = None
    ema_sell: Optional[float] = None
    ema50: Optional[float] = None
    ema200: Optional[float] = None

    # RSI(14) Wilder
    rsi_g: Optional[float] = None
    rsi_l: Optional[float] = None
    rsi_prev: Optional[float] = None
    rsi_n: int = 0          # seed phase counter (0..13)
    rsi_g_sum: float = 0.0
    rsi_l_sum: float = 0.0
    rsi_val: Optional[float] = None

    # G9: rolling 30d notional (30d × 288 5m-bars/day = 8640)
    vol_not: deque = field(default_factory=lambda: deque(maxlen=8640))

    bar_count: int = 0
    entry_price: Optional[float] = None
    first_bar_ts_ns: Optional[int] = None


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class SMAOffsetProtectOptV1_NT(Strategy):
    """
    SMAOffsetProtectOptV1 ported to NautilusTrader BacktestEngine.
    Subscribes to 5m USDT-PERP bars for each symbol in universe.
    """

    def __init__(self, config: SMAOffsetProtectOptV1Config) -> None:
        super().__init__(config)
        self.cfg = config

        # Per-symbol state
        self._st: dict[str, _S5m] = {}

        # Positions: canon → entry_price
        self._positions: dict[str, float] = {}

        # G1: BTC 1h SMA
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None

        # Preload flag
        self._preloading: bool = False

        # RC1: first_bar_ts from catalog
        self._first_bar_ts: dict[str, int] = {}

        # EMA alphas derived from config (FIX-SL07-A: recomputed from new params)
        self._a_buy  = 2.0 / (config.base_nb_candles_buy + 1)   # EMA(16)
        self._a_sell = 2.0 / (config.base_nb_candles_sell + 1)   # EMA(49)
        self._a50    = 2.0 / 51
        self._a200   = 2.0 / 201

        log.info(
            "[SL-07] init: %d symbols, startup=%d bars, stop=%.0f%%, roi=%.1f%%, "
            "buy_n=%d sell_n=%d hi_off=%.3f ewo_hi=%.3f ewo_lo=%.3f rsi_buy=%d",
            len(config.universe), config.startup_bars, config.stoploss * 100,
            config.roi_pct * 100,
            config.base_nb_candles_buy, config.base_nb_candles_sell,
            config.high_offset, config.ewo_high, config.ewo_low, config.rsi_buy,
        )

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def on_start(self) -> None:
        syms = [s for s in self.cfg.universe if s not in _BL]
        for canon in syms:
            raw = _FM.get(canon, canon)
            self._st[canon] = _S5m()
            # 5m bars
            bt = BarType.from_str(
                f"{raw}USDT-PERP.{self.cfg.venue}-5-MINUTE-LAST-EXTERNAL"
            )
            self.subscribe_bars(bt)

        # BTC 1h for G1
        if self.cfg.g1_enabled:
            btc_bt = BarType.from_str(
                f"BTCUSDT-PERP.{self.cfg.venue}-1-HOUR-LAST-EXTERNAL"
            )
            self.subscribe_bars(btc_bt)

        # Load RC1 first-bar timestamps from DB
        self._load_first_bar_ts()

        # Preload indicators from DB
        if self.cfg.db_path:
            self._preload_from_db()

        log.info("[SL-07] on_start: %d symbols subscribed", len(syms))

    def on_bar(self, bar: Bar) -> None:
        # ── BUG-2: strip -PERP from symbol ──────────────────────────────────
        symbol_str = bar.bar_type.instrument_id.symbol.value   # e.g. "ETHUSDT-PERP"
        sym = symbol_str.replace("-PERP", "")                  # "ETHUSDT"
        if not sym.endswith("USDT"):
            return
        base = sym[:-4]   # "ETH"
        canon = _FR.get(base, base)

        spec = bar.bar_type.spec
        # G1: capture BTC 1h
        if canon == "BTC" and spec.step == 1 and str(spec.aggregation) in ("HOUR", "4"):
            self._btc_sma_buf.append(float(bar.close))
            if len(self._btc_sma_buf) >= self.cfg.btc_sma_bars:
                self._btc_sma = sum(self._btc_sma_buf) / self.cfg.btc_sma_bars
            return

        if canon not in self._st:
            return

        # 5-minute bars only
        self._process_5m(canon, bar)

    # ── 5m bar processor ──────────────────────────────────────────────────────

    def _process_5m(self, canon: str, bar: Bar) -> None:
        st = self._st[canon]
        close  = float(bar.close)
        high   = float(bar.high)
        low    = float(bar.low)
        volume = float(bar.volume)

        if st.first_bar_ts_ns is None:
            st.first_bar_ts_ns = bar.ts_event

        # Update indicators
        self._update_indicators(st, close, high, low, volume)
        st.bar_count += 1

        if self._preloading:
            return

        # ── Warmup guard ─────────────────────────────────────────────────────
        if st.bar_count < self.cfg.startup_bars:
            return

        # ── Stop loss check ───────────────────────────────────────────────────
        if canon in self._positions:
            entry = self._positions[canon]
            if close <= entry * (1.0 - self.cfg.stoploss):
                log.info("[SL-07] %s STOP-LOSS close=%.4f entry=%.4f", canon, close, entry)
                self._close_position(canon, bar, reason="stop")
                return

        # ── NT cache sync (BUG-3) ─────────────────────────────────────────────
        raw = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        nt_has_pos = bool(self.cache.positions_open(instrument_id=inst_id))
        if nt_has_pos and canon not in self._positions:
            self._positions[canon] = close

        # ── FIX-SL07-B: ROI exit — FT minimal_roi {"0": 0.013} ───────────────
        # This is the DOMINANT exit in FT: clip winners at +1.3% immediately.
        # Without it, NT holds to signal exit (EMA49), changing the strategy
        # from a scalp to a trend-follow.
        if canon in self._positions:
            entry = self._positions[canon]
            profit_pct = (close - entry) / entry
            if profit_pct >= self.cfg.roi_pct:
                log.info("[SL-07] %s ROI EXIT profit=%.2f%% close=%.4f entry=%.4f",
                         canon, profit_pct * 100, close, entry)
                self._close_position(canon, bar, reason="roi")
                return

        # ── Exit signal ───────────────────────────────────────────────────────
        if canon in self._positions and st.ema_sell is not None:
            if close > st.ema_sell * self.cfg.high_offset:
                log.info("[SL-07] %s EXIT signal close=%.4f ema_sell=%.4f", canon, close, st.ema_sell)
                self._close_position(canon, bar, reason="signal")
                return

        # ── G1 gate ───────────────────────────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            return

        # ── G9 gate ───────────────────────────────────────────────────────────
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return

        # ── Entry signals ─────────────────────────────────────────────────────
        if (canon not in self._positions and not nt_has_pos
                and st.ema_buy is not None and st.ema50 is not None
                and st.ema200 is not None and st.rsi_val is not None):

            ewo = (st.ema50 - st.ema200) / close * 100.0
            sig1 = (close < st.ema_buy * self.cfg.low_offset
                    and ewo > self.cfg.ewo_high
                    and st.rsi_val < self.cfg.rsi_buy)
            sig2 = (close < st.ema_buy * self.cfg.low_offset
                    and ewo < self.cfg.ewo_low)
            entry = sig1 or sig2

            if entry:
                if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar.ts_event):
                    log.debug("[SL-07] %s RC1 BLOCK", canon)
                    return
                if len(self._positions) < self.cfg.max_open_trades:
                    log.info(
                        "[SL-07] %s ENTRY close=%.4f ema_buy=%.4f ewo=%.3f rsi=%.1f "
                        "sig1=%s sig2=%s open=%d/%d",
                        canon, close, st.ema_buy, ewo, st.rsi_val,
                        sig1, sig2, len(self._positions) + 1, self.cfg.max_open_trades,
                    )
                    self._open_position(canon, bar)

    def _update_indicators(self, st: _S5m, close: float, high: float,
                           low: float, volume: float) -> None:
        # EMAs
        if st.ema_buy is None:
            st.ema_buy  = close
            st.ema_sell = close
            st.ema50    = close
            st.ema200   = close
        else:
            st.ema_buy  += self._a_buy  * (close - st.ema_buy)
            st.ema_sell += self._a_sell * (close - st.ema_sell)
            st.ema50    += self._a50    * (close - st.ema50)
            st.ema200   += self._a200   * (close - st.ema200)

        # RSI(14) Wilder seeding + smoothing
        if st.rsi_prev is not None:
            chg  = close - st.rsi_prev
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
                st.rsi_g, st.rsi_l, st.rsi_val = _wilder_rsi(st.rsi_g, st.rsi_l, gain, loss)
        st.rsi_prev = close

        # G9 notional
        st.vol_not.append(close * volume)

    # ── Position management ────────────────────────────────────────────────────

    def _open_position(self, canon: str, bar: Bar) -> None:
        raw    = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")

        # BUG-3 guard: never re-enter if NT cache already has open position
        if self.cache.positions_open(instrument_id=inst_id):
            self._positions[canon] = float(bar.close)
            return

        instrument = self.cache.instrument(inst_id)
        if instrument is None:
            log.warning("[SL-07] %s instrument not found in cache", canon)
            return

        equity = self.cfg.initial_equity
        n_slots = max(self.cfg.max_open_trades, 1)
        qty_raw = (equity / n_slots) * (1.0 - self.cfg.fee) / float(bar.close)
        qty = instrument.make_qty(qty_raw)

        order = self.order_factory.market(
            instrument_id=inst_id,
            order_side=OrderSide.BUY,
            quantity=qty,
            time_in_force=TimeInForce.IOC,
        )
        self.submit_order(order)
        self._positions[canon] = float(bar.close)

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")

        open_positions = self.cache.positions_open(instrument_id=inst_id)
        if not open_positions:
            self._positions.pop(canon, None)
            return

        for pos in open_positions:
            self.close_position(pos)
        self._positions.pop(canon, None)
        log.info("[SL-07] %s CLOSE reason=%s", canon, reason)

    # ── Gate helpers ──────────────────────────────────────────────────────────

    def _g1_ok(self) -> bool:
        if self._btc_sma is None or not self._btc_sma_buf:
            return True
        return self._btc_sma_buf[-1] > self._btc_sma

    def _g9_ok(self, st: _S5m) -> bool:
        if len(st.vol_not) < 288:
            return True
        daily_avg = sum(st.vol_not) / (len(st.vol_not) / 288.0)
        return daily_avg >= self.cfg.min_daily_notional_usdt

    def _rc1_ok(self, canon: str, ts_event_ns: int) -> bool:
        if canon not in self._first_bar_ts:
            return True
        first_ns = self._first_bar_ts[canon]
        months_ns = self.cfg.min_history_months * 30 * 24 * 3600 * 1_000_000_000
        return ts_event_ns >= first_ns + months_ns

    # ── DB helpers ────────────────────────────────────────────────────────────

    def _load_first_bar_ts(self) -> None:
        if not self.cfg.db_path:
            return
        try:
            con = sqlite3.connect(self.cfg.db_path)
            rows = con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles "
                "WHERE venue='BINANCE' AND timeframe='5m' GROUP BY symbol"
            ).fetchall()
            con.close()
            for sym, ts in rows:
                canon = _FR.get(sym.replace("USDT", ""), sym.replace("USDT", ""))
                self._first_bar_ts[sym.replace("USDT", "")] = ts
                self._first_bar_ts[canon] = ts
        except Exception as exc:
            log.warning("[SL-07] _load_first_bar_ts failed: %s", exc)

    def _preload_from_db(self) -> None:
        """Pre-populate indicator state from DB candles (before live bars arrive)."""
        if not self.cfg.db_path:
            return
        self._preloading = True
        n_bars = self.cfg.startup_bars + 100
        cutoff = self.cfg.preload_end_ts_ns

        log.info("[SL-07] preloading: %d 5m bars per symbol (cutoff ns=%d)", n_bars, cutoff)
        try:
            con = sqlite3.connect(self.cfg.db_path)
            total = 0
            for canon in list(self._st.keys()):
                raw    = _FM.get(canon, canon)
                db_sym = raw  # DB stores bare symbol (ETH, not ETHUSDT)
                query  = (
                    "SELECT ts_ns, open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='5m' "
                    + ("AND ts_ns <= ?" if cutoff else "")
                    + " ORDER BY ts_ns DESC LIMIT ?"
                )
                params = (db_sym, cutoff, n_bars) if cutoff else (db_sym, n_bars)
                rows   = con.execute(query, params).fetchall()
                for ts_ns, op, hi, lo, cl, vl in reversed(rows):
                    self._update_indicators(self._st[canon], cl, hi, lo, vl)
                    self._st[canon].bar_count += 1
                total += len(rows)
                log.debug("[SL-07] preloaded %d 5m bars for %s", len(rows), canon)
            con.close()
            log.info("[SL-07] preload complete: %d total 5m rows", total)
        except Exception as exc:
            log.error("[SL-07] preload failed: %s", exc)
        finally:
            self._preloading = False
