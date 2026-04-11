"""
SL-02 PowerMACD — NautilusTrader BacktestEngine port
Timeframe: 1d | Long-only | RSI(7) + Stoch(14,3,3) + MACD(12,26,9)

Source: .../PowerMACD/PowerMACD-spot-1d-2025-10-28_20-11-02_PowerMACD.py
Dev log: Development/research/strategy_league/logs/SL-02_PowerMACD.md

Active defaults from FT source:
  entry_2 = True  →  rsi > 50 AND slowd > 50 AND macdhist > 0
  exit_3  = True  →  macdhist < 0

Port decisions:
  - Long-only (FT can_short=False)
  - No stop loss (FT stoploss=-0.999, use_custom_stoploss=False)
  - RSI: Wilder's (alpha=1/period), seeded with SMA of first period changes
  - MACD: standard EMA (alpha=2/(period+1)), seeded per TA-Lib convention
  - Stochastic: fastk(14) + slowk_sma(3) + slowd_sma(3)
  - Warmup: 40 bars (MACD signal valid ~bar 35)
"""

from __future__ import annotations

import sqlite3
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.instruments import Instrument
from nautilus_trader.model.orders import MarketOrder
from nautilus_trader.trading.strategy import Strategy

import logging
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Futures symbol normalisation
# ---------------------------------------------------------------------------
_FUTURES_MAP: dict[str, str] = {
    "1000PEPE": "PEPE",
    "1000SHIB": "SHIB",
    "1000FLOKI": "FLOKI",
    "1000LUNC": "LUNC",
    "1000XEC": "XEC",
    "1000BONK": "BONK",
}


# ---------------------------------------------------------------------------
# Per-symbol state
# ---------------------------------------------------------------------------
@dataclass
class _PMSymState:
    # RSI (Wilder's EMA, alpha = 1/period)
    prev_close:      float = 0.0
    rsi_avg_gain:    float = 0.0
    rsi_avg_loss:    float = 0.0
    rsi_bar_cnt:     int   = 0
    rsi_seed_gains:  list  = field(default_factory=list)
    rsi_seed_losses: list  = field(default_factory=list)
    rsi_val:         float = 50.0   # neutral default until seeded

    # Stochastic (fastk_period=14, slowk_sma=3, slowd_sma=3)
    highs:      deque = field(default_factory=lambda: deque(maxlen=14))
    lows:       deque = field(default_factory=lambda: deque(maxlen=14))
    closes_stk: deque = field(default_factory=lambda: deque(maxlen=14))
    fastk_vals: deque = field(default_factory=lambda: deque(maxlen=3))   # for slowk SMA
    slowk_vals: deque = field(default_factory=lambda: deque(maxlen=3))   # for slowd SMA
    slowd_val:  float = 50.0  # neutral default

    # MACD (EMA12, EMA26, signal EMA9) — standard EMA, alpha=2/(period+1)
    ema12:      float = 0.0
    ema26:      float = 0.0
    ema12_cnt:  int   = 0
    ema26_cnt:  int   = 0
    ema12_seed: list  = field(default_factory=list)
    ema26_seed: list  = field(default_factory=list)
    macd_line:  float = 0.0
    sig_val:    float = 0.0
    sig_cnt:    int   = 0
    sig_seed:   list  = field(default_factory=list)
    macdhist:   float = 0.0
    macd_ready: bool  = False  # True once signal EMA is seeded

    # Bar count
    bar_count: int = 0

    # Position tracking
    entry_price: Optional[float] = None

    # G9 volume notional
    vol_notional: deque = field(default_factory=lambda: deque(maxlen=5))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
class PowerMACDConfig(StrategyConfig, frozen=True):
    universe:           tuple[str, ...] = ()
    venue:              str   = "BINANCE"
    db_path:            str   = ""
    preload_end_ts_ns:  int   = 0
    initial_equity:     float = 10_000.0
    dry_run:            bool  = True
    max_open_trades:    int   = 10
    fee:                float = 0.0005

    # Indicator params (match FT defaults)
    rsi_period:          int = 7
    stoch_fastk_period:  int = 14
    stoch_slowk_period:  int = 3
    stoch_slowd_period:  int = 3
    macd_fast_period:    int = 12
    macd_slow_period:    int = 26
    macd_signal_period:  int = 9

    # Warmup
    startup_bars: int = 40

    # Gates
    g1_enabled:              bool  = False
    btc_sma_bars:            int   = 200
    g9_enabled:              bool  = True
    min_daily_notional_usdt: float = 1_000_000.0
    rc1_enabled:             bool  = True
    min_history_months:      int   = 12

    # Unused gates (runner compatibility)
    g2_enabled:       bool = False
    g2_ho_enabled:    bool = False
    g9_liq_enabled:   bool = False
    reg_v11_enabled:  bool = False
    s13_enabled:      bool = False
    s14_enabled:      bool = False
    vscore_enabled:   bool = False
    g2_thresholds:    dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------
class PowerMACD_NT(Strategy):
    """
    SL-02 PowerMACD NT port.
    Long-only, 1d bars.
    Entry (entry_2): RSI>50 AND slowd>50 AND macdhist>0.
    Exit  (exit_3):  macdhist<0.
    """

    def __init__(self, config: PowerMACDConfig) -> None:
        super().__init__(config)
        self.cfg = config

        self._sym: dict[str, _PMSymState] = {}
        self._btc_closes: deque = deque(maxlen=config.btc_sma_bars + 5)
        self._first_bar_ts: dict[str, datetime] = {}
        self._equity: float = config.initial_equity

        log.info(
            "[SL-02] PowerMACD_NT init | universe=%d symbols | "
            "startup_bars=%d | max_open=%d",
            len(config.universe),
            config.startup_bars,
            config.max_open_trades,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def on_start(self) -> None:
        log.info("[SL-02] on_start — subscribing %d symbols", len(self.cfg.universe))
        for canon in self.cfg.universe:
            bar_type = BarType.from_str(
                f"{canon}USDT-PERP.{self.cfg.venue}-1-DAY-LAST-EXTERNAL",
            )
            self.subscribe_bars(bar_type)
            self._sym[canon] = _PMSymState()
            log.debug("[SL-02] subscribed %s", canon)

        btc_bar_type = BarType.from_str(
            f"BTCUSDT-PERP.{self.cfg.venue}-1-DAY-LAST-EXTERNAL",
        )
        if "BTC" not in self._sym:
            self.subscribe_bars(btc_bar_type)
            log.debug("[SL-02] subscribed BTC (G1 only)")

        self._load_first_bar_timestamps()
        self._preload_state()
        log.info("[SL-02] on_start complete — preload done")

    def on_stop(self) -> None:
        open_syms = [s for s, st in self._sym.items() if st.entry_price is not None]
        log.info("[SL-02] on_stop | open_positions=%s", open_syms)

    # ------------------------------------------------------------------
    # Bar handler
    # ------------------------------------------------------------------
    def on_bar(self, bar: Bar) -> None:
        symbol_str = bar.bar_type.instrument_id.symbol.value  # e.g. "ETHUSDT-PERP"
        sym = symbol_str.replace("-PERP", "")
        if not sym.endswith("USDT"):
            return
        canon = sym[:-4]  # strip "USDT"

        if canon == "BTC":
            self._btc_closes.append(float(bar.close))
            log.debug("[SL-02] BTC bar close=%.2f btc_buf_len=%d", float(bar.close), len(self._btc_closes))
            if canon not in self._sym:
                return

        if canon not in self._sym:
            return

        st = self._sym[canon]
        h = float(bar.high)
        l = float(bar.low)
        c = float(bar.close)
        v = float(bar.volume)
        bar_dt = datetime.fromtimestamp(bar.ts_event / 1e9, tz=timezone.utc)

        # Update all indicators
        self._update_state(st, h, l, c, v)

        log.debug(
            "[SL-02] %s bar#%d | rsi=%.2f slowd=%.2f macdhist=%.6f macd_ready=%s",
            canon, st.bar_count, st.rsi_val, st.slowd_val, st.macdhist, st.macd_ready,
        )

        # --- Warmup guard ---
        if st.bar_count < self.cfg.startup_bars:
            log.debug("[SL-02] %s warmup %d/%d", canon, st.bar_count, self.cfg.startup_bars)
            return

        # --- G1: BTC regime (force-exit + block entries) ---
        g1_block = False
        if self.cfg.g1_enabled:
            g1_ok = self._g1_ok()
            if not g1_ok:
                g1_block = True
                log.debug("[SL-02] %s G1 BLOCK (BTC below SMA)", canon)
                if st.entry_price is not None:
                    log.info("[SL-02] %s G1 force-exit", canon)
                    self._close_position(canon, "g1_force_exit")
                    st.entry_price = None

        if g1_block:
            return

        # --- Exit open position if conditions met ---
        if st.entry_price is not None:
            if self._should_exit(st):
                log.info(
                    "[SL-02] %s EXIT macdhist=%.6f entry_px=%.4f",
                    canon, st.macdhist, st.entry_price,
                )
                self._close_position(canon, "macd_exit")
                st.entry_price = None
            else:
                log.debug("[SL-02] %s hold | entry_px=%.4f macdhist=%.6f", canon, st.entry_price, st.macdhist)
            return

        # --- G9: liquidity gate ---
        if self.cfg.g9_enabled:
            if not self._g9_ok(st):
                log.debug("[SL-02] %s G9 BLOCK (low notional)", canon)
                return

        # --- RC1: history age gate ---
        if self.cfg.rc1_enabled:
            if not self._rc1_ok(canon, bar_dt):
                log.debug("[SL-02] %s RC1 BLOCK (listing too recent)", canon)
                return

        # --- Capacity gate ---
        open_count = sum(1 for s in self._sym.values() if s.entry_price is not None)
        if open_count >= self.cfg.max_open_trades:
            log.debug("[SL-02] %s capacity BLOCK (%d/%d)", canon, open_count, self.cfg.max_open_trades)
            return

        # --- Entry signal ---
        if not st.macd_ready:
            log.debug("[SL-02] %s MACD not ready yet", canon)
            return

        if self._should_enter(st):
            log.info(
                "[SL-02] %s ENTER | rsi=%.2f slowd=%.2f macdhist=%.6f open=%d/%d",
                canon, st.rsi_val, st.slowd_val, st.macdhist, open_count + 1, self.cfg.max_open_trades,
            )
            self._open_position(canon, c)
            st.entry_price = c

    # ------------------------------------------------------------------
    # Indicator update methods
    # ------------------------------------------------------------------
    def _update_state(
        self, st: _PMSymState, h: float, l: float, c: float, v: float
    ) -> None:
        self._update_rsi(st, c)
        self._update_stoch(st, h, l, c)
        self._update_macd(st, c)
        st.vol_notional.append(c * v)
        st.bar_count += 1

    def _update_rsi(self, st: _PMSymState, c: float) -> None:
        """Wilder's RSI: alpha = 1/period."""
        if st.prev_close == 0.0:
            st.prev_close = c
            return

        change = c - st.prev_close
        gain   = change if change > 0.0 else 0.0
        loss   = -change if change < 0.0 else 0.0

        if st.rsi_bar_cnt < self.cfg.rsi_period:
            # Accumulate for seed SMA
            st.rsi_seed_gains.append(gain)
            st.rsi_seed_losses.append(loss)
            st.rsi_bar_cnt += 1
            if st.rsi_bar_cnt == self.cfg.rsi_period:
                st.rsi_avg_gain = sum(st.rsi_seed_gains) / self.cfg.rsi_period
                st.rsi_avg_loss = sum(st.rsi_seed_losses) / self.cfg.rsi_period
                st.rsi_seed_gains = []
                st.rsi_seed_losses = []
                log.debug("[SL-02] RSI seeded: avg_gain=%.6f avg_loss=%.6f", st.rsi_avg_gain, st.rsi_avg_loss)
        else:
            # Wilder smoothing: alpha = 1/period
            alpha = 1.0 / self.cfg.rsi_period
            st.rsi_avg_gain = alpha * gain + (1.0 - alpha) * st.rsi_avg_gain
            st.rsi_avg_loss = alpha * loss + (1.0 - alpha) * st.rsi_avg_loss

        if st.rsi_avg_loss < 1e-10:
            st.rsi_val = 100.0
        else:
            rs = st.rsi_avg_gain / st.rsi_avg_loss
            st.rsi_val = 100.0 - 100.0 / (1.0 + rs)

        st.prev_close = c

    def _update_stoch(
        self, st: _PMSymState, h: float, l: float, c: float
    ) -> None:
        """Stochastic(14, 3, 3): fastk from 14-bar H/L, slowk/slowd as SMA(3)."""
        st.highs.append(h)
        st.lows.append(l)
        st.closes_stk.append(c)

        if len(st.highs) < self.cfg.stoch_fastk_period:
            return

        hh = max(st.highs)
        ll = min(st.lows)
        denom = hh - ll
        fastk = 50.0 if denom < 1e-12 else (c - ll) / denom * 100.0

        st.fastk_vals.append(fastk)
        if len(st.fastk_vals) < self.cfg.stoch_slowk_period:
            return

        slowk = sum(st.fastk_vals) / len(st.fastk_vals)
        st.slowk_vals.append(slowk)
        if len(st.slowk_vals) < self.cfg.stoch_slowd_period:
            return

        st.slowd_val = sum(st.slowk_vals) / len(st.slowk_vals)

    def _update_macd(self, st: _PMSymState, c: float) -> None:
        """Standard EMA MACD(12,26,9), alpha = 2/(period+1), seeded with SMA."""
        alpha12 = 2.0 / (self.cfg.macd_fast_period + 1)
        alpha26 = 2.0 / (self.cfg.macd_slow_period + 1)
        alpha9  = 2.0 / (self.cfg.macd_signal_period + 1)

        # EMA12 seed
        if st.ema12_cnt < self.cfg.macd_fast_period:
            st.ema12_seed.append(c)
            st.ema12_cnt += 1
            if st.ema12_cnt == self.cfg.macd_fast_period:
                st.ema12 = sum(st.ema12_seed) / self.cfg.macd_fast_period
                st.ema12_seed = []
                log.debug("[SL-02] EMA12 seeded: %.4f", st.ema12)
        else:
            st.ema12 = alpha12 * c + (1.0 - alpha12) * st.ema12

        # EMA26 seed
        if st.ema26_cnt < self.cfg.macd_slow_period:
            st.ema26_seed.append(c)
            st.ema26_cnt += 1
            if st.ema26_cnt == self.cfg.macd_slow_period:
                st.ema26 = sum(st.ema26_seed) / self.cfg.macd_slow_period
                st.ema26_seed = []
                log.debug("[SL-02] EMA26 seeded: %.4f", st.ema26)
            return  # can't compute MACD line until both EMAs seeded
        else:
            st.ema26 = alpha26 * c + (1.0 - alpha26) * st.ema26

        # MACD line (only valid once both EMAs seeded)
        if st.ema12_cnt < self.cfg.macd_fast_period:
            return

        st.macd_line = st.ema12 - st.ema26

        # Signal EMA9 seed
        if st.sig_cnt < self.cfg.macd_signal_period:
            st.sig_seed.append(st.macd_line)
            st.sig_cnt += 1
            if st.sig_cnt == self.cfg.macd_signal_period:
                st.sig_val = sum(st.sig_seed) / self.cfg.macd_signal_period
                st.sig_seed = []
                st.macd_ready = True
                # FIX-SL02-A: compute macdhist on seed bar too (was returning
                # before computing, leaving macdhist=0 for one bar)
                st.macdhist = st.macd_line - st.sig_val
                log.debug("[SL-02] MACD signal seeded: %.6f macdhist=%.6f", st.sig_val, st.macdhist)
            return
        else:
            st.sig_val = alpha9 * st.macd_line + (1.0 - alpha9) * st.sig_val

        st.macdhist = st.macd_line - st.sig_val

    # ------------------------------------------------------------------
    # Signal logic
    # ------------------------------------------------------------------
    def _should_enter(self, st: _PMSymState) -> bool:
        """entry_2: rsi > 50 AND slowd > 50 AND macdhist > 0"""
        result = (
            st.rsi_val > 50.0
            and st.slowd_val > 50.0
            and st.macdhist > 0.0
        )
        log.debug(
            "[SL-02] _should_enter: rsi=%.2f>50=%s slowd=%.2f>50=%s macdhist=%.6f>0=%s → %s",
            st.rsi_val, st.rsi_val > 50,
            st.slowd_val, st.slowd_val > 50,
            st.macdhist, st.macdhist > 0,
            result,
        )
        return result

    def _should_exit(self, st: _PMSymState) -> bool:
        """exit_3: macdhist < 0"""
        result = st.macdhist < 0.0
        log.debug("[SL-02] _should_exit: macdhist=%.6f → %s", st.macdhist, result)
        return result

    # ------------------------------------------------------------------
    # Gate helpers
    # ------------------------------------------------------------------
    def _g1_ok(self) -> bool:
        if len(self._btc_closes) < self.cfg.btc_sma_bars:
            log.debug("[SL-02] G1: insufficient BTC history (%d/%d)", len(self._btc_closes), self.cfg.btc_sma_bars)
            return False
        sma = sum(list(self._btc_closes)[-self.cfg.btc_sma_bars:]) / self.cfg.btc_sma_bars
        btc_close = list(self._btc_closes)[-1]
        ok = btc_close >= sma
        log.debug("[SL-02] G1: btc_close=%.2f sma=%.2f ok=%s", btc_close, sma, ok)
        return ok

    def _g9_ok(self, st: _PMSymState) -> bool:
        if not st.vol_notional:
            return False
        avg = sum(st.vol_notional) / len(st.vol_notional)
        ok = avg >= self.cfg.min_daily_notional_usdt
        log.debug("[SL-02] G9: avg_notional=%.0f threshold=%.0f ok=%s", avg, self.cfg.min_daily_notional_usdt, ok)
        return ok

    def _rc1_ok(self, canon: str, reference_date: datetime) -> bool:
        first_ts = self._first_bar_ts.get(canon)
        if first_ts is None:
            log.debug("[SL-02] RC1: no first_ts for %s", canon)
            return False
        cutoff = reference_date - timedelta(days=self.cfg.min_history_months * 30.44)
        ok = first_ts <= cutoff
        log.debug(
            "[SL-02] RC1: %s first=%s cutoff=%s ok=%s",
            canon, first_ts.date(), cutoff.date(), ok,
        )
        return ok

    # ------------------------------------------------------------------
    # Order helpers
    # ------------------------------------------------------------------
    def _open_position(self, canon: str, price: float) -> None:
        inst_id_str = f"{canon}USDT-PERP.{self.cfg.venue}"
        try:
            inst_id   = InstrumentId.from_str(inst_id_str)
            instrument: Instrument = self.cache.instrument(inst_id)
            if instrument is None:
                log.warning("[SL-02] instrument not found: %s", inst_id_str)
                return

            slot_equity = self._equity / max(self.cfg.max_open_trades, 1)
            qty_raw     = slot_equity / price
            qty         = instrument.make_qty(qty_raw)

            log.info(
                "[SL-02] submitting BUY %s qty=%.4f price=%.4f slot_equity=%.2f",
                canon, float(qty), price, slot_equity,
            )
            order: MarketOrder = self.order_factory.market(
                instrument_id=inst_id,
                order_side=OrderSide.BUY,
                quantity=qty,
                time_in_force=TimeInForce.GTC,
            )
            self.submit_order(order)
        except Exception as exc:
            log.warning("[SL-02] _open_position %s failed: %s", canon, exc)

    def _close_position(self, canon: str, reason: str) -> None:
        inst_id_str = f"{canon}USDT-PERP.{self.cfg.venue}"
        try:
            inst_id   = InstrumentId.from_str(inst_id_str)
            positions = self.cache.positions_open(instrument_id=inst_id)
            for pos in positions:
                log.info(
                    "[SL-02] closing %s qty=%s reason=%s",
                    canon, pos.quantity, reason,
                )
                self.close_position(pos)
        except Exception as exc:
            log.warning("[SL-02] _close_position %s (%s) failed: %s", canon, reason, exc)

    # ------------------------------------------------------------------
    # Preload helpers
    # ------------------------------------------------------------------
    def _load_first_bar_timestamps(self) -> None:
        if not self.cfg.db_path:
            log.warning("[SL-02] no db_path configured — RC1 will block all symbols")
            return
        try:
            con = sqlite3.connect(self.cfg.db_path)
            loaded = 0
            for canon in list(self._sym.keys()):
                db_sym = _FUTURES_MAP.get(canon, canon)
                row = con.execute(
                    "SELECT MIN(ts_ns) FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='1d'",
                    (db_sym,),
                ).fetchone()
                if row and row[0]:
                    self._first_bar_ts[canon] = datetime.fromtimestamp(
                        row[0] / 1e9, tz=timezone.utc
                    )
                    loaded += 1
            con.close()
            log.info("[SL-02] RC1 first_bar timestamps loaded for %d/%d symbols", loaded, len(self._sym))
        except Exception as exc:
            log.warning("[SL-02] _load_first_bar_timestamps failed: %s", exc)

    def _preload_state(self) -> None:
        """
        Replay historical 1d bars from DB to warm up indicator states
        before the backtest data stream begins.
        """
        if not self.cfg.db_path:
            log.warning("[SL-02] no db_path — skipping preload")
            return

        # Extra bars beyond startup_bars to ensure MACD signal is seeded
        lookback = self.cfg.startup_bars + self.cfg.macd_slow_period + self.cfg.macd_signal_period + 10
        cutoff   = self.cfg.preload_end_ts_ns

        log.info("[SL-02] preloading %d bars per symbol (cutoff ns=%d)", lookback, cutoff)

        try:
            con = sqlite3.connect(self.cfg.db_path)

            # BTC for G1
            btc_rows = con.execute(
                "SELECT close FROM candles "
                "WHERE symbol='BTC' AND venue='BINANCE' AND timeframe='1d' "
                "AND ts_ns < ? ORDER BY ts_ns DESC LIMIT ?",
                (cutoff, self.cfg.btc_sma_bars + 10),
            ).fetchall()
            for (cl,) in reversed(btc_rows):
                self._btc_closes.append(float(cl))
            log.info("[SL-02] preloaded %d BTC bars", len(btc_rows))

            # Universe symbols
            total_preloaded = 0
            for canon in list(self._sym.keys()):
                db_sym = _FUTURES_MAP.get(canon, canon)
                rows = con.execute(
                    "SELECT high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='1d' "
                    "AND ts_ns < ? ORDER BY ts_ns DESC LIMIT ?",
                    (db_sym, cutoff, lookback),
                ).fetchall()
                if not rows:
                    log.debug("[SL-02] no preload data for %s", canon)
                    continue
                rows = list(reversed(rows))
                st   = self._sym[canon]
                for h, l, c, v in rows:
                    self._update_state(st, float(h), float(l), float(c), float(v))
                log.debug(
                    "[SL-02] preloaded %s: %d bars | bar_count=%d macd_ready=%s rsi=%.1f slowd=%.1f",
                    canon, len(rows), st.bar_count, st.macd_ready, st.rsi_val, st.slowd_val,
                )
                total_preloaded += 1

            con.close()
            log.info("[SL-02] preload complete: %d/%d symbols warmed up", total_preloaded, len(self._sym))
        except Exception as exc:
            log.warning("[SL-02] _preload_state failed: %s", exc)
