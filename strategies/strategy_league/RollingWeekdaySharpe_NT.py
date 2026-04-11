"""
RollingWeekdaySharpe_NT.py — NautilusTrader port of SL-03 RollingWeekdaySharpe.

Alpha type:  Calendar anomaly (weekday Sharpe rotation)
Timeframe:   1d (daily bars)
Venue:       BINANCE USDT-M Futures

Signal logic (from Freqtrade source):
  - Every rebalance_period bars (after warmup of startup_bars), look back
    lookback_days bars and compute per-weekday Sharpe:
      sharpe(day) = sqrt(252) * mean(returns_on_day) / std(returns_on_day)
  - Enter long when today's weekday == argmax(sharpe)
  - Exit long when today's weekday != best weekday (typically 1-day hold)

Stop: hard -25% from entry price, checked each bar.

Gates (applied in on_bar):
  G9  — rolling 30-day avg daily notional ≥ $1M
  RC1 — symbol must have ≥ 12 months history before trade_start
  G1  — BTC 1d close > SMA(200) [optional, enabled via g1_enabled]
  G2  — DISABLED for this strategy (no momentum/funding rationale)
  capacity — max_open_trades hard cap

Development log: Development/research/strategy_league/logs/SL-03_RollingWeekdaySharpe.md
"""
from __future__ import annotations

import logging
import math
import sqlite3
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.core.datetime import unix_nanos_to_dt
from nautilus_trader.model.data import Bar, BarSpecification, BarType
from nautilus_trader.model.enums import (
    BarAggregation,
    OrderSide,
    PriceType,
    TimeInForce,
)
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

log = logging.getLogger(__name__)

# ── Futures symbol mapping (1000-prefix Binance names) ────────────────────────
_FUTURES_MAP: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
    "RATS": "1000RATS", "CAT": "1000CAT",
}
_FUTURES_REVERSE: dict[str, str] = {v: k for k, v in _FUTURES_MAP.items()}
_BLACKLIST = frozenset(["LUNA", "LUNC", "USTC", "BNB"])


# ═══════════════════════════════════════════════════════════════════════════════
# Config
# ═══════════════════════════════════════════════════════════════════════════════

class RollingWeekdaySharpeConfig(StrategyConfig, frozen=True):
    # ── Universe ──────────────────────────────────────────────────────────────
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"

    # ── DB ────────────────────────────────────────────────────────────────────
    db_path: str = ""
    preload_end_ts_ns: int = 0       # backtest: bar cutoff for DB preload

    # ── Execution ─────────────────────────────────────────────────────────────
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005              # 0.05% per side (Binance taker)

    # ── Signal params ─────────────────────────────────────────────────────────
    lookback_days: int = 60
    rebalance_period: int = 14
    startup_bars: int = 61           # bars required before any entry

    # ── Stop ──────────────────────────────────────────────────────────────────
    stoploss: float = 0.25           # 25% hard stop (stored as positive fraction)

    # ── G1: BTC SMA ───────────────────────────────────────────────────────────
    g1_enabled: bool = False         # Default OFF for calendar strategy
    btc_sma_bars: int = 200          # 200 × 1d bars

    # ── G9: Volume ────────────────────────────────────────────────────────────
    g9_enabled: bool = True
    min_daily_notional_usdt: float = 1_000_000.0
    volume_lookback_days: int = 30

    # ── RC1: History age ──────────────────────────────────────────────────────
    rc1_enabled: bool = True
    min_history_months: int = 12

    # ── G2: Funding — always OFF for this strategy ────────────────────────────
    # g2 deliberately absent: calendar anomaly has no funding crowding rationale.

    # ── NUI (no-op in backtest) ───────────────────────────────────────────────
    nui_db_path: str = ""
    nui_strategy_id: str = "sl03_rwds_bt"
    nui_mode: str = "backtest"

    # ── Gate toggles forwarded from sl_backtest_run.py ────────────────────────
    g2_enabled: bool = False
    g9_liq_enabled: bool = False
    rc1_enabled: bool = True         # duplicate kept for runner compat
    reg_v11_enabled: bool = False
    g2_ho_enabled: bool = False
    s13_enabled: bool = False
    s14_enabled: bool = False
    vscore_enabled: bool = False
    gamma_enabled: bool = False
    g2_thresholds: dict = field(default_factory=dict)


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _SymState:
    # FIX-SL03-A: store (close, ts_ns) tuples so _compute_best_day can
    # extract real calendar weekdays instead of using i%5 cyclic modulo.
    close_ts: deque = field(default_factory=lambda: deque(maxlen=181))  # (close, ts_ns)
    vol_notional: deque = field(default_factory=lambda: deque(maxlen=720))  # G9 (30d×24h equiv)
    bar_count: int = 0
    best_day: Optional[int] = None   # 0=Monday … 6=Sunday (None = not yet calibrated)
    entry_price: Optional[float] = None   # None = no open position
    position_id: Optional[str] = None


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class RollingWeekdaySharpe_NT(Strategy):
    """
    NT port of SL-03 RollingWeekdaySharpe.

    Calendar anomaly: holds a long position only on the weekday that has
    historically had the highest risk-adjusted return (Sharpe ratio) over
    the last lookback_days trading days.
    """

    def __init__(self, config: RollingWeekdaySharpeConfig):
        super().__init__(config)
        self.cfg = config

        # BTC state (for G1)
        self._btc_closes: deque = deque(maxlen=config.btc_sma_bars + 1)
        self._btc_bar_type: Optional[BarType] = None

        # Per-symbol state
        self._sym: dict[str, _SymState] = {}

        # RC1: first bar timestamp per symbol (loaded from DB on_start)
        self._first_bar_ns: dict[str, int] = {}

        # Bar type suffix for 1d futures
        self._bar_suffix = "-1-DAY-LAST-EXTERNAL"

        # Open position tracking: symbol → entry_price
        self._positions: dict[str, float] = {}

        log.info(
            "[SL-03] RollingWeekdaySharpe_NT init | universe=%d symbols | "
            "lookback=%d rebalance=%d startup=%d | g1=%s g9=%s rc1=%s",
            len(config.universe),
            config.lookback_days,
            config.rebalance_period,
            config.startup_bars,
            config.g1_enabled,
            config.g9_enabled,
            config.rc1_enabled,
        )

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def on_start(self) -> None:
        venue = self.cfg.venue

        # Subscribe to BTC 1d bars (for G1)
        btc_raw = _FUTURES_MAP.get("BTC", "BTC")
        btc_inst_id = InstrumentId.from_str(f"{btc_raw}USDT-PERP.{venue}")
        self._btc_bar_type = BarType(
            instrument_id=btc_inst_id,
            bar_spec=BarSpecification(1, BarAggregation.DAY, PriceType.LAST),
        )
        self.subscribe_bars(self._btc_bar_type)

        # Subscribe to all universe symbols
        for sym in self.cfg.universe:
            if sym in _BLACKLIST or sym == "BTC":
                continue
            raw = _FUTURES_MAP.get(sym, sym)
            inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{venue}")
            bt = BarType(
                instrument_id=inst_id,
                bar_spec=BarSpecification(1, BarAggregation.DAY, PriceType.LAST),
            )
            self.subscribe_bars(bt)
            self._sym[sym] = _SymState()

        # RC1: load first bar timestamps from DB
        if self.cfg.rc1_enabled and self.cfg.db_path:
            self._load_first_bar_times()

        # Preload historical closes from DB for warmup
        if self.cfg.db_path and self.cfg.preload_end_ts_ns:
            self._preload_closes()

        log.info(
            f"[SL-03] on_start: {len(self._sym)} symbols subscribed, "
            f"g1={'ON' if self.cfg.g1_enabled else 'off'}, "
            f"g9={'ON' if self.cfg.g9_enabled else 'off'}, "
            f"rc1={'ON' if self.cfg.rc1_enabled else 'off'}"
        )

    def on_stop(self) -> None:
        log.info("[SL-03] on_stop")

    # ── Bar handler ───────────────────────────────────────────────────────────

    def on_bar(self, bar: Bar) -> None:
        raw_sym = bar.bar_type.instrument_id.symbol.value  # e.g. "BTCUSDT-PERP"
        # Strip venue suffix that may be appended
        if "." in raw_sym:
            raw_sym = raw_sym.split(".")[0]
        # Remove USDT-PERP suffix
        base = raw_sym.replace("USDT-PERP", "")
        canon = _FUTURES_REVERSE.get(base, base)  # 1000PEPE → PEPE

        # Route BTC bar to G1 buffer
        if canon == "BTC":
            self._btc_closes.append(float(bar.close))
            log.debug("[SL-03] BTC bar close=%.2f btc_buf_len=%d", float(bar.close), len(self._btc_closes))
            return

        if canon not in self._sym:
            return

        st = self._sym[canon]
        close = float(bar.close)
        volume = float(bar.volume)
        ts_ns = bar.ts_event
        bar_dt = unix_nanos_to_dt(ts_ns)  # UTC datetime
        weekday = bar_dt.weekday()         # 0=Monday … 4=Friday
        _WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

        # ── Update rolling state ──────────────────────────────────────────────
        # FIX-SL03-A: store (close, ts_ns) for real calendar weekday extraction
        st.close_ts.append((close, ts_ns))
        st.vol_notional.append(close * volume)
        st.bar_count += 1

        log.debug(
            "[SL-03] %s bar#%d date=%s wd=%s close=%.4f open_pos=%s",
            canon, st.bar_count, bar_dt.date(), _WEEKDAY_NAMES[weekday],
            close, (canon in self._positions),
        )

        # ── Check stop on open position ───────────────────────────────────────
        if canon in self._positions:
            entry_px = self._positions[canon]
            drawdown = (close - entry_px) / entry_px
            if close <= entry_px * (1.0 - self.cfg.stoploss):
                log.info(
                    "[SL-03] %s STOP close=%.4f entry=%.4f drawdown=%.2f%%",
                    canon, close, entry_px, drawdown * 100,
                )
                self._close_position(canon, bar, reason="STOP")
                return
            else:
                log.debug("[SL-03] %s hold | entry=%.4f close=%.4f dd=%.2f%%", canon, entry_px, close, drawdown * 100)

        # ── Warmup guard ─────────────────────────────────────────────────────
        if st.bar_count < self.cfg.startup_bars:
            log.debug("[SL-03] %s warmup %d/%d", canon, st.bar_count, self.cfg.startup_bars)
            return

        # ── Rebalance (every rebalance_period bars after warmup) ──────────────
        bars_past_warmup = st.bar_count - self.cfg.startup_bars
        if bars_past_warmup % self.cfg.rebalance_period == 0:
            old_best = st.best_day
            st.best_day = self._compute_best_day(st)
            log.info(
                "[SL-03] %s rebalance @ bar#%d | best_day=%s (was %s)",
                canon, st.bar_count,
                _WEEKDAY_NAMES[st.best_day] if st.best_day is not None else "None",
                _WEEKDAY_NAMES[old_best] if old_best is not None else "None",
            )

        if st.best_day is None:
            log.debug("[SL-03] %s best_day=None (insufficient data)", canon)
            return

        # ── Gate stack ────────────────────────────────────────────────────────

        # G1: BTC SMA (hard block + would force-exit open positions if enabled)
        if self.cfg.g1_enabled:
            if not self._g1_ok():
                log.debug("[SL-03] %s G1 BLOCK (BTC below SMA)", canon)
                if canon in self._positions:
                    log.info("[SL-03] %s G1 force-exit", canon)
                    self._close_position(canon, bar, reason="G1_FORCE_EXIT")
                return

        # S13 / S14 (ALT-G1 soft suppress)
        if self.cfg.s13_enabled and not self._s13_ok():
            log.debug("[SL-03] %s S13 BLOCK (BTC below EMA200)", canon)
            return
        if self.cfg.s14_enabled and not self._s14_ok():
            log.debug("[SL-03] %s S14 BLOCK (BTC EMA200 slope negative)", canon)
            return

        # G9: volume universe filter
        if self.cfg.g9_enabled:
            if not self._g9_ok(st):
                log.debug("[SL-03] %s G9 BLOCK (low notional)", canon)
                return

        # ── Signal logic ──────────────────────────────────────────────────────

        is_best_day = (weekday == st.best_day)
        log.debug(
            "[SL-03] %s signal | weekday=%s best_day=%s is_best=%s in_pos=%s",
            canon,
            _WEEKDAY_NAMES[weekday],
            _WEEKDAY_NAMES[st.best_day],
            is_best_day,
            (canon in self._positions),
        )

        # Sync dict with NT cache (handles case where prior SELL was denied)
        raw_sym   = _FUTURES_MAP.get(canon, canon)
        inst_id_c = InstrumentId.from_str(f"{raw_sym}USDT-PERP.{self.cfg.venue}")
        nt_has_pos = bool(self.cache.positions_open(instrument_id=inst_id_c))
        if nt_has_pos and canon not in self._positions:
            self._positions[canon] = close  # re-sync: NT has a position the dict lost track of

        # Exit: no longer on best weekday
        if canon in self._positions and not is_best_day:
            log.info(
                "[SL-03] %s SIGNAL_EXIT weekday=%s best=%s entry=%.4f close=%.4f",
                canon,
                _WEEKDAY_NAMES[weekday],
                _WEEKDAY_NAMES[st.best_day],
                self._positions[canon],
                close,
            )
            self._close_position(canon, bar, reason="SIGNAL_EXIT")
            return

        # Entry: on best weekday, no open position (check both dict and NT cache)
        if is_best_day and canon not in self._positions and not nt_has_pos:
            # RC1: history age filter
            if self.cfg.rc1_enabled and not self._rc1_ok(canon, ts_ns):
                log.debug("[SL-03] %s RC1 BLOCK (listing too recent)", canon)
                return
            # Capacity gate
            if len(self._positions) >= self.cfg.max_open_trades:
                log.debug(
                    "[SL-03] %s capacity BLOCK (%d/%d)",
                    canon, len(self._positions), self.cfg.max_open_trades,
                )
                return
            log.info(
                "[SL-03] %s ENTRY weekday=%s best_day=%s close=%.4f open=%d/%d",
                canon,
                _WEEKDAY_NAMES[weekday],
                _WEEKDAY_NAMES[st.best_day],
                close,
                len(self._positions) + 1,
                self.cfg.max_open_trades,
            )
            self._open_position(canon, bar)

    # ── Signal helpers ────────────────────────────────────────────────────────

    def _compute_best_day(self, st: _SymState) -> Optional[int]:
        """
        Compute best weekday Sharpe over the last lookback_days closes.
        Returns weekday int (0=Mon…6=Sun) or None if insufficient data.

        FIX-SL03-A: Uses real calendar weekdays from bar timestamps instead
        of cyclic i%5 modulo. Crypto trades 7 days/week — i%5 assigned
        Monday returns to Wednesday etc., completely corrupting calibration.

        FIX-SL03-B: Uses ddof=1 (sample std) instead of ddof=0 (population
        std). With ~12 samples per weekday, this is an ~8% difference in sigma.
        The FT notebook-faithful source uses ddof=1.
        """
        lb = self.cfg.lookback_days
        data = list(st.close_ts)  # list of (close, ts_ns)
        if len(data) < lb + 1:
            log.debug("[SL-03] _compute_best_day: insufficient data (%d < %d)", len(data), lb + 1)
            return None

        window = data[-(lb + 1):]
        # Compute returns with real calendar weekdays
        _WEEKDAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        by_day: dict[int, list[float]] = {d: [] for d in range(7)}
        for i in range(1, len(window)):
            prev_close = window[i - 1][0]
            cur_close, cur_ts_ns = window[i]
            if prev_close <= 0:
                continue
            ret = (cur_close - prev_close) / prev_close
            # Real calendar weekday from timestamp
            weekday = datetime.fromtimestamp(cur_ts_ns / 1e9, tz=timezone.utc).weekday()
            by_day[weekday].append(ret)

        best: Optional[int] = None
        best_sharpe = float("-inf")
        for day, day_rets in by_day.items():
            if len(day_rets) < 3:
                log.debug("[SL-03] _compute_best_day: day=%s has only %d samples (min 3)", _WEEKDAY_NAMES[day], len(day_rets))
                continue
            n = len(day_rets)
            mu = sum(day_rets) / n
            # FIX-SL03-B: ddof=1 (sample variance), matching FT notebook-faithful
            var = sum((r - mu) ** 2 for r in day_rets) / (n - 1)
            sigma = math.sqrt(var) if var > 0 else 0.0
            if sigma == 0:
                log.debug("[SL-03] _compute_best_day: day=%s has zero sigma", _WEEKDAY_NAMES[day])
                continue
            sharpe = math.sqrt(252) * mu / sigma
            log.debug("[SL-03] _compute_best_day: day=%s n=%d mu=%.6f sigma=%.6f sharpe=%.4f", _WEEKDAY_NAMES[day], n, mu, sigma, sharpe)
            if sharpe > best_sharpe:
                best_sharpe = sharpe
                best = day

        log.debug("[SL-03] _compute_best_day → %s (sharpe=%.4f)", _WEEKDAY_NAMES[best] if best is not None else "None", best_sharpe)
        return best

    # ── Gate helpers ──────────────────────────────────────────────────────────

    def _g1_ok(self) -> bool:
        n = self.cfg.btc_sma_bars
        if len(self._btc_closes) < n:
            log.debug("[SL-03] G1: insufficient BTC history (%d/%d)", len(self._btc_closes), n)
            return False
        closes    = list(self._btc_closes)
        sma       = sum(closes[-n:]) / n
        btc_close = closes[-1]
        ok        = btc_close > sma
        log.debug("[SL-03] G1: btc_close=%.2f sma=%.2f ok=%s", btc_close, sma, ok)
        return ok

    def _s13_ok(self) -> bool:
        """BTC EMA200 level (soft, no force-exit)."""
        n = 200
        if len(self._btc_closes) < n:
            return False
        closes = list(self._btc_closes)
        alpha = 2.0 / (n + 1)
        ema = closes[-n]
        for v in closes[-n + 1:]:
            ema = alpha * v + (1 - alpha) * ema
        return closes[-1] > ema

    def _s14_ok(self) -> bool:
        """BTC EMA200 slope over 24 bars (soft, no force-exit)."""
        n, slope_bars = 200, 24
        needed = n + slope_bars
        if len(self._btc_closes) < needed:
            return False
        closes = list(self._btc_closes)
        alpha = 2.0 / (n + 1)

        def _ema(seq: list) -> float:
            e = seq[0]
            for v in seq[1:]:
                e = alpha * v + (1 - alpha) * e
            return e

        ema_now = _ema(closes[-n:])
        ema_prev = _ema(closes[-n - slope_bars: -slope_bars])
        return ema_now > ema_prev

    def _g9_ok(self, st: _SymState) -> bool:
        n = self.cfg.volume_lookback_days  # 30 1d bars
        if len(st.vol_notional) < n:
            log.debug("[SL-03] G9: insufficient volume history (%d/%d)", len(st.vol_notional), n)
            return False
        avg = sum(list(st.vol_notional)[-n:]) / n
        ok  = avg >= self.cfg.min_daily_notional_usdt
        log.debug("[SL-03] G9: avg_notional=%.0f threshold=%.0f ok=%s", avg, self.cfg.min_daily_notional_usdt, ok)
        return ok

    def _rc1_ok(self, canon: str, ts_ns: int) -> bool:
        if not self.cfg.rc1_enabled or self.cfg.min_history_months <= 0:
            return True
        first = self._first_bar_ns.get(canon)
        if first is None:
            log.debug("[SL-03] RC1: no first_ts for %s", canon)
            return False  # no data → conservative: block
        cutoff_ns = ts_ns - int(self.cfg.min_history_months * 30.44 * 86400 * 1e9)
        ok = first <= cutoff_ns
        log.debug(
            "[SL-03] RC1: %s first_ns=%d cutoff_ns=%d ok=%s",
            canon, first, cutoff_ns, ok,
        )
        return ok

    # ── Order helpers ─────────────────────────────────────────────────────────

    def _open_position(self, canon: str, bar: Bar) -> None:
        raw     = _FUTURES_MAP.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        instrument = self.cache.instrument(inst_id)
        if instrument is None:
            log.warning("[SL-03] instrument not found: %sUSDT-PERP.%s", raw, self.cfg.venue)
            return

        # Guard: skip if NT cache already has an open position (prevents HEDGING accumulation)
        if self.cache.positions_open(instrument_id=inst_id):
            log.debug("[SL-03] %s _open_position: NT cache already has open position, skipping", canon)
            self._positions[canon] = float(bar.close)  # re-sync dict
            return

        # Size: equal-weight across max_open_trades slots
        try:
            equity = float(self.portfolio.net_liquidation_value(inst_id.venue))
        except Exception:
            equity = 0.0
        if equity <= 0:
            equity = self.cfg.initial_equity
        slot_usdt = equity / self.cfg.max_open_trades
        price     = float(bar.close)
        qty_raw   = slot_usdt / price
        qty       = instrument.make_qty(qty_raw)

        if float(qty) <= 0:
            log.warning("[SL-03] %s qty=0 after make_qty (slot=%.2f price=%.4f)", canon, slot_usdt, price)
            return

        log.info(
            "[SL-03] submitting BUY %s qty=%s price=%.4f slot_usdt=%.2f equity=%.2f",
            canon, qty, price, slot_usdt, equity,
        )
        order = self.order_factory.market(
            instrument_id=inst_id,
            order_side=OrderSide.BUY,
            quantity=qty,
            time_in_force=TimeInForce.IOC,
        )
        self.submit_order(order)
        self._positions[canon] = price

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw     = _FUTURES_MAP.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")

        open_positions = self.cache.positions_open(instrument_id=inst_id)
        if not open_positions:
            log.debug("[SL-03] _close_position %s: no open positions in NT cache (reason=%s)", canon, reason)
            self._positions.pop(canon, None)
            return

        for pos in open_positions:
            log.info(
                "[SL-03] closing %s qty=%s reason=%s",
                canon, pos.quantity, reason,
            )
            self.close_position(pos)
        self._positions.pop(canon, None)

    # ── DB preload helpers ────────────────────────────────────────────────────

    def _load_first_bar_times(self) -> None:
        """Load first bar timestamp per symbol for RC1 filtering."""
        try:
            con = sqlite3.connect(self.cfg.db_path)
            rows = con.execute(
                "SELECT symbol, MIN(ts_ns) FROM candles "
                "WHERE venue='BINANCE' AND timeframe='1d' GROUP BY symbol"
            ).fetchall()
            con.close()
            loaded = 0
            for db_sym, first_ns in rows:
                canon = _FUTURES_REVERSE.get(db_sym, db_sym)
                self._first_bar_ns[canon] = first_ns
                loaded += 1
            log.info("[SL-03] RC1 first_bar timestamps loaded for %d symbols", loaded)
        except Exception as e:
            log.warning("[SL-03] _load_first_bar_times failed: %s", e)

    def _preload_closes(self) -> None:
        """
        Pre-populate per-symbol close deques from DB so the strategy
        has sufficient history from bar 1 of the OOS window.
        """
        lb     = self.cfg.lookback_days + 5  # small buffer
        cutoff = self.cfg.preload_end_ts_ns
        log.info("[SL-03] preloading %d bars per symbol (cutoff ns=%d)", lb, cutoff)
        try:
            con   = sqlite3.connect(self.cfg.db_path)
            total = 0
            for canon in list(self._sym.keys()):
                db_sym = _FUTURES_MAP.get(canon, canon)
                rows = con.execute(
                    "SELECT ts_ns, close, volume FROM candles "
                    "WHERE symbol=? AND venue='BINANCE' AND timeframe='1d' "
                    "AND ts_ns < ? ORDER BY ts_ns DESC LIMIT ?",
                    (db_sym, cutoff, lb),
                ).fetchall()
                if not rows:
                    log.debug("[SL-03] no preload data for %s", canon)
                    continue
                rows = list(reversed(rows))
                st   = self._sym[canon]
                for ts_ns, cl, vol in rows:
                    # FIX-SL03-A: store (close, ts_ns) tuples for real weekday extraction
                    st.close_ts.append((float(cl), ts_ns))
                    st.vol_notional.append(float(cl) * float(vol))
                    st.bar_count += 1
                log.debug(
                    "[SL-03] preloaded %s: %d bars | bar_count=%d closes_len=%d",
                    canon, len(rows), st.bar_count, len(st.close_ts),
                )
                total += 1
            con.close()
            log.info("[SL-03] preload complete: %d/%d symbols warmed up", total, len(self._sym))
        except Exception as e:
            log.warning("[SL-03] _preload_closes failed: %s", e)
