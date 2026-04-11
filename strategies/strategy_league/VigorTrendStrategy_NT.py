"""
SL-01 VigorTrendStrategy — NautilusTrader BacktestEngine port
Timeframe: 1d | Long-only | RVGI + ATR + PSAR trend following

Source: /home/neelesh/Downloads/Strategy League/VigorTrendStrategy.py
Dev log: Development/research/strategy_league/logs/SL-01_VigorTrend.md

Port decisions:
  - Long-only (FT can_short=False)
  - No stop loss (FT use_custom_stoploss=False, stoploss=-0.999)
  - Exit: rvgi < rvgi_signal (FT use_rvgi_exit=True, use_psar_exit=False)
  - ATR: Wilder RMA (alpha=1/period), seeded with first-14-bar SMA
  - PSAR: stateful iterative per-bar (ports FT's custom implementation)
  - Warmup: 35 bars (ATR-seed 14 + atr_mean 20 + 1)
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
# Futures symbol normalisation (same as SL-03)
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
class _VTSymState:
    # RVGI
    vigor_vals: deque = field(default_factory=lambda: deque(maxlen=10))   # rvgi_length
    rvgi_vals:  deque = field(default_factory=lambda: deque(maxlen=4))    # signal_length

    # ATR (Wilder's RMA)
    prev_close:   float = 0.0
    atr_val:      float = 0.0
    atr_bar_cnt:  int   = 0
    atr_seed_trs: list  = field(default_factory=list)  # accumulate first 14 TRs
    atr_hist:     deque = field(default_factory=lambda: deque(maxlen=20))  # for 20-bar mean

    # PSAR state (iterative per-bar)
    psar_val:  float = 0.0
    psar_bull: bool  = True
    psar_af:   float = 0.02
    psar_ep:   float = 0.0
    psar_init: bool  = False
    # previous highs/lows for PSAR constraint (need 2 bars back)
    prev_high_1: float = 0.0
    prev_high_2: float = 0.0
    prev_low_1:  float = 0.0
    prev_low_2:  float = 0.0

    # Bar count
    bar_count: int = 0

    # Position tracking
    entry_price: Optional[float] = None

    # G9 volume notional for liquidity check
    vol_notional: deque = field(default_factory=lambda: deque(maxlen=5))


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
class VigorTrendStrategyConfig(StrategyConfig, frozen=True):
    universe:         tuple[str, ...] = ()
    venue:            str  = "BINANCE"
    db_path:          str  = ""
    preload_end_ts_ns: int = 0
    initial_equity:   float = 10_000.0
    dry_run:          bool  = True
    max_open_trades:  int   = 10
    fee:              float = 0.0005

    # RVGI
    rvgi_length:  int = 10
    signal_length: int = 4

    # ATR
    atr_period: int   = 14

    # PSAR
    psar_af_start: float = 0.02
    psar_af_max:   float = 0.20

    # Warmup
    startup_bars: int = 35

    # Gates
    g1_enabled:             bool  = False
    btc_sma_bars:           int   = 200
    g9_enabled:             bool  = True
    min_daily_notional_usdt: float = 1_000_000.0
    rc1_enabled:            bool  = True
    min_history_months:     int   = 12

    # Unused gates (present for runner compatibility)
    g2_enabled:        bool  = False
    g2_ho_enabled:     bool  = False
    g9_liq_enabled:    bool  = False
    reg_v11_enabled:   bool  = False
    s13_enabled:       bool  = False
    s14_enabled:       bool  = False
    vscore_enabled:    bool  = False
    g2_thresholds:     dict  = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------
class VigorTrendStrategy_NT(Strategy):
    """
    SL-01 VigorTrendStrategy NT port.
    Long-only, 1d bars. Entry: RVGI>0, RVGI>signal, ATR>ATR_mean, PSAR_up.
    Exit: RVGI < signal.
    """

    def __init__(self, config: VigorTrendStrategyConfig) -> None:
        super().__init__(config)
        self.cfg = config

        # Per-symbol state
        self._sym: dict[str, _VTSymState] = {}

        # BTC 1d closes for G1
        self._btc_closes: deque = deque(maxlen=config.btc_sma_bars + 5)

        # First-bar timestamps for RC1 gate
        self._first_bar_ts: dict[str, datetime] = {}

        # Current equity tracker (approximation)
        self._equity: float = config.initial_equity

        # Bar type helpers
        self._btc_bar_type: Optional[BarType] = None

        log.info(
            "[SL-01] VigorTrendStrategy_NT init | universe=%d symbols | "
            "startup_bars=%d | max_open=%d | g1=%s g9=%s rc1=%s",
            len(config.universe),
            config.startup_bars,
            config.max_open_trades,
            config.g1_enabled,
            config.g9_enabled,
            config.rc1_enabled,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def on_start(self) -> None:
        log.info("[SL-01] on_start — subscribing %d symbols", len(self.cfg.universe))
        for canon in self.cfg.universe:
            bar_type = BarType.from_str(
                f"{canon}USDT-PERP.{self.cfg.venue}-1-DAY-LAST-EXTERNAL",
            )
            self.subscribe_bars(bar_type)
            self._sym[canon] = _VTSymState()
            log.debug("[SL-01] subscribed %s", canon)

        # BTC for G1
        btc_bar_type = BarType.from_str(
            f"BTCUSDT-PERP.{self.cfg.venue}-1-DAY-LAST-EXTERNAL",
        )
        if "BTC" not in self._sym:
            self.subscribe_bars(btc_bar_type)
            log.debug("[SL-01] subscribed BTC (G1 only)")
        self._btc_bar_type = btc_bar_type

        self._load_first_bar_timestamps()
        self._preload_state()
        log.info("[SL-01] on_start complete — preload done")

    def on_stop(self) -> None:
        open_syms = [s for s, st in self._sym.items() if st.entry_price is not None]
        log.info("[SL-01] on_stop | open_positions=%s", open_syms)

    # ------------------------------------------------------------------
    # Bar handler
    # ------------------------------------------------------------------
    def on_bar(self, bar: Bar) -> None:
        symbol_str = bar.bar_type.instrument_id.symbol.value  # e.g. "BTCUSDT-PERP"
        # Strip -PERP suffix, then USDT
        sym = symbol_str.replace("-PERP", "")
        if not sym.endswith("USDT"):
            return
        canon = sym[:-4]  # strip "USDT"

        # Route BTC separately (G1 buffer only)
        if canon == "BTC":
            self._btc_closes.append(float(bar.close))
            log.debug("[SL-01] BTC bar close=%.2f btc_buf_len=%d", float(bar.close), len(self._btc_closes))
            if canon not in self._sym:
                return

        if canon not in self._sym:
            return

        st = self._sym[canon]
        o = float(bar.open)
        h = float(bar.high)
        l = float(bar.low)
        c = float(bar.close)
        v = float(bar.volume)

        # Update indicator state
        self._update_state(st, o, h, l, c, v)

        # --- Hard warmup guard ---
        if st.bar_count < self.cfg.startup_bars:
            log.debug("[SL-01] %s warmup %d/%d", canon, st.bar_count, self.cfg.startup_bars)
            return

        rvgi_cur = st.rvgi_vals[-1] if st.rvgi_vals else float("nan")
        rvgi_sig = (sum(st.rvgi_vals) / len(st.rvgi_vals)) if st.rvgi_vals else float("nan")
        atr_mean = (sum(st.atr_hist) / len(st.atr_hist)) if st.atr_hist else float("nan")
        log.debug(
            "[SL-01] %s bar#%d | rvgi=%.4f sig=%.4f atr=%.4f atr_mean=%.4f psar_bull=%s",
            canon, st.bar_count, rvgi_cur, rvgi_sig, st.atr_val, atr_mean, st.psar_bull,
        )

        # --- G1: BTC regime (force-exit + block entries) ---
        g1_block = False
        if self.cfg.g1_enabled:
            g1_ok = self._g1_ok()
            if not g1_ok:
                g1_block = True
                log.debug("[SL-01] %s G1 BLOCK (BTC below SMA)", canon)
                if st.entry_price is not None:
                    log.info("[SL-01] %s G1 force-exit", canon)
                    self._close_position(canon, "g1_force_exit")
                    st.entry_price = None

        if g1_block:
            return

        # --- Check open position exit ---
        if st.entry_price is not None:
            if self._should_exit(st):
                log.info(
                    "[SL-01] %s EXIT rvgi=%.4f sig=%.4f entry_px=%.4f",
                    canon, rvgi_cur, rvgi_sig, st.entry_price,
                )
                self._close_position(canon, "rvgi_exit")
                st.entry_price = None
            else:
                log.debug("[SL-01] %s hold | entry_px=%.4f rvgi=%.4f", canon, st.entry_price, rvgi_cur)
            return  # only one position per symbol at a time

        # --- G9: liquidity ---
        if self.cfg.g9_enabled:
            if not self._g9_ok(st):
                log.debug("[SL-01] %s G9 BLOCK (low notional)", canon)
                return

        # --- RC1: history age ---
        if self.cfg.rc1_enabled:
            bar_dt = datetime.fromtimestamp(
                bar.ts_event / 1e9, tz=timezone.utc
            )
            if not self._rc1_ok(canon, bar_dt):
                log.debug("[SL-01] %s RC1 BLOCK (listing too recent)", canon)
                return

        # --- Capacity ---
        open_count = sum(
            1 for s in self._sym.values() if s.entry_price is not None
        )
        if open_count >= self.cfg.max_open_trades:
            log.debug("[SL-01] %s capacity BLOCK (%d/%d)", canon, open_count, self.cfg.max_open_trades)
            return

        # --- Entry signal ---
        if self._should_enter(st):
            log.info(
                "[SL-01] %s ENTER | rvgi=%.4f>sig=%.4f atr=%.4f>mean=%.4f psar_bull=%s open=%d/%d",
                canon, rvgi_cur, rvgi_sig, st.atr_val, atr_mean, st.psar_bull,
                open_count + 1, self.cfg.max_open_trades,
            )
            self._open_position(canon, c)
            st.entry_price = c

    # ------------------------------------------------------------------
    # Indicator update
    # ------------------------------------------------------------------
    def _update_state(
        self, st: _VTSymState, o: float, h: float, l: float, c: float, v: float
    ) -> None:
        # 1. RVGI: vigor = (close - open) / (high - low)
        # FIX-SL01-B: FT uses 0.0001 zero-guard, not 1e-12. On doji bars
        # 1e-12 produces values 8 orders of magnitude larger, corrupting SMA.
        denom = (h - l) if (h - l) > 0.0001 else 0.0001
        vigor = (c - o) / denom
        st.vigor_vals.append(vigor)
        if len(st.vigor_vals) == self.cfg.rvgi_length:
            rvgi = sum(st.vigor_vals) / self.cfg.rvgi_length
            st.rvgi_vals.append(rvgi)

        # 2. ATR (Wilder's RMA, alpha = 1 / atr_period)
        self._update_atr(st, h, l, c)

        # 3. PSAR (iterative)
        self._update_psar(st, h, l, c)

        # 4. Volume notional (G9)
        st.vol_notional.append(c * v)

        # 5. Increment bar count
        st.bar_count += 1

        # 6. Update prev OHLCV after state update
        # (prev_close is updated inside _update_atr, highs/lows inside _update_psar)

    def _update_atr(self, st: _VTSymState, h: float, l: float, c: float) -> None:
        # True range
        if st.prev_close > 0.0:
            tr = max(h - l, abs(h - st.prev_close), abs(l - st.prev_close))
        else:
            tr = h - l

        if st.atr_bar_cnt < self.cfg.atr_period:
            # Accumulate for seed SMA
            st.atr_seed_trs.append(tr)
            st.atr_bar_cnt += 1
            if st.atr_bar_cnt == self.cfg.atr_period:
                # Seed Wilder ATR with SMA of first atr_period TRs
                st.atr_val = sum(st.atr_seed_trs) / self.cfg.atr_period
                st.atr_seed_trs = []
                st.atr_hist.append(st.atr_val)
                log.debug("[SL-01] ATR seeded: %.4f", st.atr_val)
        else:
            # Wilder smoothing: alpha = 1 / period
            alpha = 1.0 / self.cfg.atr_period
            st.atr_val = alpha * tr + (1.0 - alpha) * st.atr_val
            st.atr_hist.append(st.atr_val)

        st.prev_close = c

    def _update_psar(
        self, st: _VTSymState, h: float, l: float, c: float
    ) -> None:
        af_start = self.cfg.psar_af_start
        af_max   = self.cfg.psar_af_max

        if not st.psar_init:
            # Initialise on first bar
            st.psar_val  = c
            st.psar_bull = True
            st.psar_ep   = h
            st.psar_af   = af_start
            st.psar_init = True
            st.prev_high_1 = h
            st.prev_high_2 = h
            st.prev_low_1  = l
            st.prev_low_2  = l
            log.debug("[SL-01] PSAR init: psar_val=%.4f ep=%.4f", c, h)
            return

        # Compute new PSAR
        new_psar = st.psar_val + st.psar_af * (st.psar_ep - st.psar_val)

        # FIX-SL01-A: FT checks flip on RAW psar first, then clamps only
        # if no flip. Previous NT code clamped before flip check, changing
        # every flip timing. Now matches FT lines 280-320 exactly.
        if st.psar_bull:
            if new_psar > l:
                # Flip to bearish (checked on raw value BEFORE clamping)
                st.psar_bull = False
                st.psar_val  = max(st.psar_ep, h)
                st.psar_ep   = l
                st.psar_af   = af_start
            else:
                if h > st.psar_ep:
                    st.psar_ep = h
                    st.psar_af = min(st.psar_af + af_start, af_max)
                # Clamp AFTER confirming no flip (FT lines 295-297)
                new_psar = min(new_psar, st.prev_low_1, st.prev_low_2)
                st.psar_val = new_psar
        else:
            if new_psar < h:
                # Flip to bullish (checked on raw value BEFORE clamping)
                st.psar_bull = True
                st.psar_val  = min(st.psar_ep, l)
                st.psar_ep   = h
                st.psar_af   = af_start
            else:
                if l < st.psar_ep:
                    st.psar_ep = l
                    st.psar_af = min(st.psar_af + af_start, af_max)
                # Clamp AFTER confirming no flip (FT lines 318-320)
                new_psar = max(new_psar, st.prev_high_1, st.prev_high_2)
                st.psar_val = new_psar

        # Roll prev highs/lows
        st.prev_high_2 = st.prev_high_1
        st.prev_high_1 = h
        st.prev_low_2  = st.prev_low_1
        st.prev_low_1  = l

    # ------------------------------------------------------------------
    # Signal logic
    # ------------------------------------------------------------------
    def _should_enter(self, st: _VTSymState) -> bool:
        """Entry: rvgi > 0 AND rvgi > signal AND atr > atr_mean AND psar_up"""
        if len(st.rvgi_vals) < self.cfg.signal_length:
            log.debug("[SL-01] _should_enter: rvgi_vals not full (%d/%d)", len(st.rvgi_vals), self.cfg.signal_length)
            return False
        if len(st.atr_hist) < 20:
            log.debug("[SL-01] _should_enter: atr_hist not full (%d/20)", len(st.atr_hist))
            return False
        if not st.psar_init:
            return False

        rvgi     = st.rvgi_vals[-1]
        signal   = sum(st.rvgi_vals) / len(st.rvgi_vals)
        atr      = st.atr_val
        atr_mean = sum(st.atr_hist) / len(st.atr_hist)
        result   = rvgi > 0.0 and rvgi > signal and atr > atr_mean and st.psar_bull

        log.debug(
            "[SL-01] _should_enter: rvgi=%.4f>0=%s rvgi>sig=%s atr=%.4f>mean=%.4f=%s psar_bull=%s → %s",
            rvgi, rvgi > 0,
            rvgi > signal,
            atr, atr_mean, atr > atr_mean,
            st.psar_bull,
            result,
        )
        return result

    def _should_exit(self, st: _VTSymState) -> bool:
        """Exit: rvgi < rvgi_signal"""
        if len(st.rvgi_vals) < self.cfg.signal_length:
            return False

        rvgi   = st.rvgi_vals[-1]
        signal = sum(st.rvgi_vals) / len(st.rvgi_vals)
        result = rvgi < signal
        log.debug("[SL-01] _should_exit: rvgi=%.4f < sig=%.4f → %s", rvgi, signal, result)
        return result

    # ------------------------------------------------------------------
    # Gate helpers
    # ------------------------------------------------------------------
    def _g1_ok(self) -> bool:
        """BTC 1d SMA(200) — block all entries when BTC below SMA."""
        if len(self._btc_closes) < self.cfg.btc_sma_bars:
            log.debug("[SL-01] G1: insufficient BTC history (%d/%d)", len(self._btc_closes), self.cfg.btc_sma_bars)
            return False  # conservative
        sma       = sum(list(self._btc_closes)[-self.cfg.btc_sma_bars:]) / self.cfg.btc_sma_bars
        btc_close = list(self._btc_closes)[-1]
        ok        = btc_close >= sma
        log.debug("[SL-01] G1: btc_close=%.2f sma=%.2f ok=%s", btc_close, sma, ok)
        return ok

    def _g9_ok(self, st: _VTSymState) -> bool:
        """Daily notional >= threshold (average of recent bars)."""
        if not st.vol_notional:
            return False
        avg = sum(st.vol_notional) / len(st.vol_notional)
        ok  = avg >= self.cfg.min_daily_notional_usdt
        log.debug("[SL-01] G9: avg_notional=%.0f threshold=%.0f ok=%s", avg, self.cfg.min_daily_notional_usdt, ok)
        return ok

    def _rc1_ok(self, canon: str, reference_date: datetime) -> bool:
        """Symbol listed at least min_history_months before reference_date."""
        first_ts = self._first_bar_ts.get(canon)
        if first_ts is None:
            log.debug("[SL-01] RC1: no first_ts for %s", canon)
            return False
        cutoff = reference_date - timedelta(days=self.cfg.min_history_months * 30.44)
        ok     = first_ts <= cutoff
        log.debug(
            "[SL-01] RC1: %s first=%s cutoff=%s ok=%s",
            canon, first_ts.date(), cutoff.date(), ok,
        )
        return ok

    # ------------------------------------------------------------------
    # Order helpers
    # ------------------------------------------------------------------
    def _open_position(self, canon: str, price: float) -> None:
        inst_id_str = f"{canon}USDT-PERP.{self.cfg.venue}"
        try:
            inst_id    = InstrumentId.from_str(inst_id_str)
            instrument: Instrument = self.cache.instrument(inst_id)
            if instrument is None:
                log.warning("[SL-01] instrument not found: %s", inst_id_str)
                return

            slot_equity = self._equity / max(self.cfg.max_open_trades, 1)
            qty_raw     = slot_equity / price
            qty         = instrument.make_qty(qty_raw)

            log.info(
                "[SL-01] submitting BUY %s qty=%.4f price=%.4f slot_equity=%.2f",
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
            log.warning("[SL-01] _open_position %s failed: %s", canon, exc)

    def _close_position(self, canon: str, reason: str) -> None:
        inst_id_str = f"{canon}USDT-PERP.{self.cfg.venue}"
        try:
            inst_id   = InstrumentId.from_str(inst_id_str)
            positions = self.cache.positions_open(instrument_id=inst_id)
            for pos in positions:
                log.info(
                    "[SL-01] closing %s qty=%s reason=%s",
                    canon, pos.quantity, reason,
                )
                self.close_position(pos)
        except Exception as exc:
            log.warning("[SL-01] _close_position %s (%s) failed: %s", canon, reason, exc)

    # ------------------------------------------------------------------
    # Preload helpers
    # ------------------------------------------------------------------
    def _load_first_bar_timestamps(self) -> None:
        """Load first available bar timestamp per symbol for RC1."""
        if not self.cfg.db_path:
            log.warning("[SL-01] no db_path configured — RC1 will block all symbols")
            return
        try:
            con    = sqlite3.connect(self.cfg.db_path)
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
            log.info("[SL-01] RC1 first_bar timestamps loaded for %d/%d symbols", loaded, len(self._sym))
        except Exception as exc:
            log.warning("[SL-01] _load_first_bar_timestamps failed: %s", exc)

    def _preload_state(self) -> None:
        """
        Replay historical 1d bars from DB to warm up all indicator states
        before the backtest data arrives.
        Loads startup_bars + atr_period extra rows for safe seeding.
        """
        if not self.cfg.db_path:
            log.warning("[SL-01] no db_path — skipping preload")
            return

        lookback = self.cfg.startup_bars + self.cfg.atr_period + 5
        cutoff   = self.cfg.preload_end_ts_ns
        log.info("[SL-01] preloading %d bars per symbol (cutoff ns=%d)", lookback, cutoff)

        try:
            con = sqlite3.connect(self.cfg.db_path)

            # BTC for G1
            btc_rows = con.execute(
                "SELECT close FROM candles "
                "WHERE symbol='BTC' AND venue='BINANCE' AND timeframe='1d' "
                "AND ts_ns < ? ORDER BY ts_ns DESC LIMIT ?",
                (cutoff, self.cfg.btc_sma_bars + 10),
            ).fetchall()
            if btc_rows:
                for (cl,) in reversed(btc_rows):
                    self._btc_closes.append(float(cl))
            log.info("[SL-01] preloaded %d BTC bars", len(btc_rows))

            # Universe symbols
            total_preloaded = 0
            for canon in list(self._sym.keys()):
                db_sym = _FUTURES_MAP.get(canon, canon)
                rows = con.execute(
                    "SELECT open, high, low, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='1d' "
                    "AND ts_ns < ? ORDER BY ts_ns DESC LIMIT ?",
                    (db_sym, cutoff, lookback),
                ).fetchall()
                if not rows:
                    log.debug("[SL-01] no preload data for %s", canon)
                    continue
                rows = list(reversed(rows))
                st   = self._sym[canon]
                for o, h, l, c, v in rows:
                    self._update_state(
                        st, float(o), float(h), float(l), float(c), float(v)
                    )
                log.debug(
                    "[SL-01] preloaded %s: %d bars | bar_count=%d atr=%.4f psar_bull=%s",
                    canon, len(rows), st.bar_count, st.atr_val, st.psar_bull,
                )
                total_preloaded += 1

            con.close()
            log.info("[SL-01] preload complete: %d/%d symbols warmed up", total_preloaded, len(self._sym))
        except Exception as exc:
            log.warning("[SL-01] _preload_state failed: %s", exc)
