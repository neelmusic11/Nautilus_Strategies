"""
ZvwapStrategy_NT.py — NautilusTrader port of SL-06 x_zvwap06.

Source:  Strategy League / x_zvwap06.py
Alpha:   ZVWAP z-score dip-buy with CTI + RSI filters, deadfish exit guard
TF:      5m
Venue:   BINANCE USDT-M Futures

ZVWAP (z-score of VWAP over 14 bars):
  vwap  = Σ(close_i × vol_i) / Σ(vol_i)   over last 14 bars
  std   = sqrt(Σ(close_i - vwap)² / 14)    (population std)
  zvwap = (mean_close_14 - vwap) / std      when std > 0, else 0

Entry signals (OR logic):
  zvwap: close < zvwap_line AND tcp_percent_4 > 0.04 AND CTI(20) < -0.087
         AND rsi < 35 AND rsi_84 < 60 AND rsi_112 < 60 AND deadfish==0 (all 4 lags)
  zvwap2: (zvwap <= -0.5 on prev bar) AND (zvwap just crossed above 0)
          AND (EMA13 > EMA55) AND close < vwap_line
  zvwap_pricedown: close < vwap_line AND tcp_percent_4 > 0.065 AND CTI < -0.8
                   AND rsi < 35 AND rsi_84 < 60 AND rsi_112 < 60
                   AND tcp_percent_72 < 0.45

  tcp_percent_4 = (rolling max open[4 bars] - close) / close
  tcp_percent_72 = (rolling max open[72 bars] - close) / close
  vwap_line = VWAP(20) computed as rolling VWAP (not ZVWAP)

  Deadfish = (close < EMA200) AND (bb_width < 0.031) AND
             (close > bb_mid * 1.002) AND (CMF < 0) AND (ha_open > ha_close)
  bb_mid   = rolling mean of typical_price (20), std×2
  CMF      = Chaikin Money Flow(20)
  ha        = Heikin-Ashi

Exit:
  ROI + custom stoploss logic in FT source.
  NT port: stoploss at -39%, deadfish guard (exit if deadfish active and loss > 10%),
  custom exit (exit if profit > 5% AND rsi < 42 AND CMF < -0.4 — simplified from FT custom_exit)

Stop:    -39% hard
Warmup:  168 bars

Params (from buy_params / sell_params):
  tcp_percent_4_value = 0.04
  cti                 = -0.087
  buy_rsi             = 35
  base_nb_candles_sell = 22   (EMA(22) for exit level)
  high_offset         = 1.014
  high_offset_2       = 1.01
  sell_deadfish_bb_width    = 0.031
  sell_deadfish_bb_factor   = 1.002
  sell_deadfish_profit      = -0.109
  sell_deadfish_volume_factor = 1.512

Development log: Development/research/strategy_league/logs/SL-06_ZvwapStrategy.md
"""
from __future__ import annotations

import logging
import math
import sqlite3
import time as _time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path as _Path
from typing import Optional

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType, MarkPriceUpdate
from nautilus_trader.model.enums import BarAggregation, OrderSide, TimeInForce
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy
from strategies.shared.boot_checks import assert_bnb_burn_disabled
from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin
from strategies.shared.futures_risk import get_strategy_equity
from strategies.shared.nui_pg_wiring import init_nui_and_pg, register_force_exit_callback
from strategies.shared.order_lifecycle_mixin import OrderLifecycleMixin
from strategies.shared.position_metadata_mixin import PositionMetadataMixin
from strategies.shared.sl_gate_mixin import SLGateMixin

log = logging.getLogger(__name__)

_HEALTH_FILE = _Path("/tmp/zvwap_5m_health")


@dataclass
class _EntryMeta:
    canon: str
    entry_price: float


_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
}
_FR: dict[str, str] = {v: k for k, v in _FM.items()}
_BL = frozenset(["LUNA", "LUNC", "USTC", "BNB"])


def _cti(vals: list[float], n: int = 20) -> Optional[float]:
    data = vals[-n:]
    if len(data) < n:
        return None
    xs = list(range(n)); xm = (n - 1) / 2; ym = sum(data) / n
    cov = sum((xs[i] - xm) * (data[i] - ym) for i in range(n))
    sx  = math.sqrt(sum((xs[i] - xm) ** 2 for i in range(n)))
    sy  = math.sqrt(sum((v - ym) ** 2 for v in data))
    if sx < 1e-10 or sy < 1e-10: return 0.0
    return cov / (sx * sy)


def _zvwap(close_buf: list[float], vol_buf: list[float], pds: int = 14) -> Optional[float]:
    """
    ZVWAP z-score: (mean_close - vwap) / std_close.
    vwap = sum(close×vol) / sum(vol) over pds bars.
    std  = sqrt(sum((close - vwap)²) / pds).
    Returns z-score (positive = close above vwap, negative = below).
    """
    cs = close_buf[-pds:]; vs = vol_buf[-pds:]
    if len(cs) < pds: return None
    total_vol = sum(vs)
    vwap = sum(c * v for c, v in zip(cs, vs)) / total_vol if total_vol > 0 else cs[-1]
    mean_c = sum(cs) / pds
    var    = sum((c - vwap) ** 2 for c in cs) / pds
    std    = math.sqrt(var)
    if std < 1e-10: return 0.0
    return (mean_c - vwap) / std


def _rolling_vwap(close_buf: list[float], vol_buf: list[float], n: int) -> Optional[float]:
    """Simple VWAP over last n bars."""
    cs = close_buf[-n:]; vs = vol_buf[-n:]
    if len(cs) < n: return None
    tv = sum(vs)
    return sum(c * v for c, v in zip(cs, vs)) / tv if tv > 0 else None


def _cmf(closes: list[float], highs: list[float], lows: list[float],
         vols: list[float], n: int = 20) -> Optional[float]:
    """Chaikin Money Flow(n)."""
    if len(closes) < n: return None
    cs = closes[-n:]; hs = highs[-n:]; ls = lows[-n:]; vs = vols[-n:]
    mfv = []
    for c, h, l, v in zip(cs, hs, ls, vs):
        rng = h - l
        if rng > 0:
            mfv.append(((c - l) - (h - c)) / rng * v)
        else:
            mfv.append(0.0)
    sv = sum(vs)
    return sum(mfv) / sv if sv > 0 else 0.0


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

class ZvwapStrategyConfig(StrategyConfig, frozen=True, forbid_unknown_fields=True):
    universe: tuple[str, ...] = ()
    venue: str = "BINANCE"
    db_path: str = ""
    preload_end_ts_ns: int = 0
    initial_equity: float = 10_000.0
    dry_run: bool = True
    max_open_trades: int = 10
    fee: float = 0.0005

    startup_bars: int = 168
    tcp_percent_4_value: float = 0.04
    cti_thresh: float = -0.087
    buy_rsi: int = 35
    stoploss: float = 0.39

    # Deadfish params
    deadfish_bb_width: float = 0.031
    deadfish_bb_factor: float = 1.002
    deadfish_profit: float = -0.109    # exit if in deadfish AND profit < this

    # Custom exit params (simplified from FT custom_exit)
    profit_exit_rsi: float = 42.0
    profit_exit_cmf: float = -0.4
    profit_exit_min: float = 0.05

    g1_enabled: bool = False
    btc_sma_bars: int = 4800
    g9_enabled: bool = False
    min_daily_notional_usdt: float = 5_000_000.0  # $5M/day → ~185 symbols (calibrated 2026-05-18)
    volume_lookback_days: int = 30
    g7_volume_sort: bool = False
    rc1_enabled: bool = False
    min_history_months: int = 0

    g2_enabled: bool = False
    g2_thresholds: dict = {}  # NOTE: msgspec.Struct — field() stores descriptor, not dict
    g9_liq_enabled: bool = False
    reg_v11_enabled: bool = False
    g2_ho_enabled: bool = False
    s13_enabled: bool = False
    s14_enabled: bool = False
    vscore_enabled: bool = False
    gamma_enabled: bool = False
    # G-VWAP gates (3 layers — see strategies/GATE_REGISTRY.md). Unwired in S2 today.
    gvwap_macro_enabled: bool = False
    gvwap_dev_enabled:   bool = False
    gvwap_width_enabled: bool = False
    nui_db_path: str = ""
    nui_strategy_id: str = "s2_zvwap_binance_nt"
    nui_mode: str = "live"

    # ── Production runtime ────────────────────────────────────────────────
    daily_kill_threshold: float = 0.08
    hard_floor_pct: float = 0.12
    position_id_prefix: str = "S2-ZVWAP-"
    pg_dsn: str = ""
    pg_marketdata_dsn: str = ""
    nui_display_name: str = "S2 ZvwapStrategy"
    nui_version: str = "1.0.0"
    # AUD-035 fleet remediation 2026-05-22: run.py:666-672 unconditionally
    # injects these from the YAML's `nui:` block; declare them so
    # forbid_unknown_fields=True doesn't crash boot.
    nui_heartbeat_interval_m: int = 3
    nui_upnl_stream_interval_ms: int = 5000
    nui_upnl_stream_enabled: bool = True
    heartbeat_interval_secs: int = 180
    allow_bnb_discount: bool = False
    settlement_currency: str = "USDT"
    risk_state_persistence_enabled: bool = False


# ═══════════════════════════════════════════════════════════════════════════════
# Per-symbol indicator state
# ═══════════════════════════════════════════════════════════════════════════════

@dataclass
class _S5m:
    # OHLCV buffers for rolling indicators
    close_buf: deque = field(default_factory=lambda: deque(maxlen=200))
    high_buf:  deque = field(default_factory=lambda: deque(maxlen=200))
    low_buf:   deque = field(default_factory=lambda: deque(maxlen=200))
    vol_buf:   deque = field(default_factory=lambda: deque(maxlen=200))
    open_buf:  deque = field(default_factory=lambda: deque(maxlen=200))

    # ZVWAP (14 bars)
    zvwap_val: Optional[float] = None
    prev_zvwap: Optional[float] = None   # t-1 zvwap for cross detection

    # Rolling VWAP(20) line
    vwap_line: Optional[float] = None

    # EMA(13) and EMA(55) for zvwap2 ema_condition
    ema13: Optional[float] = None
    ema55: Optional[float] = None

    # EMA(200) for deadfish
    ema200: Optional[float] = None

    # RSI(14) Wilder
    rsi_g: Optional[float] = None; rsi_l: Optional[float] = None
    rsi_prev: Optional[float] = None
    rsi_n: int = 0; rsi_g_sum: float = 0.0; rsi_l_sum: float = 0.0
    rsi_val: Optional[float] = None

    # RSI(84)
    rsi84_g: Optional[float] = None; rsi84_l: Optional[float] = None
    rsi84_prev: Optional[float] = None
    rsi84_n: int = 0; rsi84_g_sum: float = 0.0; rsi84_l_sum: float = 0.0
    rsi84_val: Optional[float] = None

    # RSI(112)
    rsi112_g: Optional[float] = None; rsi112_l: Optional[float] = None
    rsi112_prev: Optional[float] = None
    rsi112_n: int = 0; rsi112_g_sum: float = 0.0; rsi112_l_sum: float = 0.0
    rsi112_val: Optional[float] = None

    # CTI(20)
    cti_val: Optional[float] = None

    # Bollinger Bands(20,2) on typical_price
    typ_buf: deque = field(default_factory=lambda: deque(maxlen=20))
    bb_mid: Optional[float] = None
    bb_width: Optional[float] = None

    # CMF(20)
    cmf_val: Optional[float] = None

    # Heikin-Ashi state
    ha_open: Optional[float] = None
    ha_close: Optional[float] = None
    ha_prev_open: Optional[float] = None
    ha_prev_close: Optional[float] = None

    # tcp_percent buffers (rolling max open over N bars)
    open_buf4:  deque = field(default_factory=lambda: deque(maxlen=4))
    open_buf72: deque = field(default_factory=lambda: deque(maxlen=72))

    # Deadfish lags (last 4 bars)
    deadfish_buf: deque = field(default_factory=lambda: deque(maxlen=4))  # [t-3..t]
    deadfish_val: bool = False

    vol_not: deque = field(default_factory=lambda: deque(maxlen=8640))
    bar_count: int = 0
    first_bar_ts_ns: Optional[int] = None


# ═══════════════════════════════════════════════════════════════════════════════
# Strategy
# ═══════════════════════════════════════════════════════════════════════════════

class ZvwapStrategy_NT(
    OrderLifecycleMixin,
    PositionMetadataMixin,
    SLGateMixin,
    DailyPnLKillMixin,
    Strategy,
):
    """SL-06 ZvwapStrategy — 5m ZVWAP dip-buy (slot S2)."""

    def __init__(self, config: ZvwapStrategyConfig) -> None:
        super().__init__(config)
        self.cfg = config
        self._st: dict[str, _S5m] = {}
        self._positions: dict[str, float] = {}
        self._btc_sma_buf: deque = deque(maxlen=config.btc_sma_bars)
        self._btc_sma: Optional[float] = None
        # Required by fill_handlers (populated on order submit in production).
        self._pending_entry_ctx: dict = {}
        self._pending_exit_ctx: dict = {}
        self._preloading: bool = False
        self._first_bar_ts: dict[str, int] = {}
        self._latest_mark: dict = {}

        self._a13  = 2.0 / 14
        self._a55  = 2.0 / 56
        self._a200 = 2.0 / 201

        log.info(
            "[SL-06] init: %d symbols, startup=%d bars, stop=%.0f%%",
            len(config.universe), config.startup_bars, config.stoploss * 100,
        )

    def on_start(self) -> None:
        super().on_start()
        self._init_order_lifecycle()
        self._init_metadata_mixin()
        self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)

        # Production L3 bootstrap: PgTradeWriter + NautilusUIClient + heartbeat.
        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self.cfg.allow_bnb_discount,
        )
        init_nui_and_pg(self)
        register_force_exit_callback(self)

        # ── Resolve dynamic universe ──────────────────────────────────────────
        if self.cfg.universe:
            syms = [s for s in self.cfg.universe if s not in _BL]
        else:
            from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1, read_pg_dsn
            _raw = discover_symbols_from_pg()
            if not _raw:
                raise RuntimeError("[S2] Universe discovery returned 0 symbols — aborting on_start")
            if self.cfg.rc1_enabled and self.cfg.min_history_months > 0:
                _raw = set(filter_by_rc1(read_pg_dsn(), sorted(_raw), self.cfg.min_history_months))
            syms = sorted(s for s in _raw if s not in _BL)
            log.info("[S2] Dynamic universe: %d symbols after blacklist", len(syms))

        self._signal_queue: dict[int, list[dict]] = {}

        for canon in syms:
            raw = _FM.get(canon, canon)
            self._st[canon] = _S5m()
            self.subscribe_bars(BarType.from_str(
                f"{raw}USDT-PERP.{self.cfg.venue}-5-MINUTE-LAST-EXTERNAL"
            ))
            iid = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
            try:
                self.subscribe_mark_prices(iid)
            except Exception as exc:
                log.warning("[SL-06] mark_price subscribe failed for %s: %s", canon, exc)
        if self.cfg.g1_enabled or self.cfg.reg_v11_enabled:
            self.subscribe_bars(BarType.from_str(
                f"BTCUSDT-PERP.{self.cfg.venue}-1-HOUR-LAST-EXTERNAL"
            ))
        self._load_first_bar_ts()
        if self.cfg.db_path:
            self._preload_from_db()
        self._sl_gates_init()
        log.info("[SL-06] on_start: %d symbols subscribed", len(syms))

    def on_bar(self, bar: Bar) -> None:
        _HEALTH_FILE.write_text(str(_time.time()))
        # F-A14 (Item 1): anchor funding-rate lookups to this bar's timestamp.
        self._sl_current_bar_ts_ns = bar.ts_event
        # N-12: capture equity once per bar so reset + blocks_entry see the
        # same snapshot even if a fill arrives between the two mixin calls.
        self._equity_snap = get_strategy_equity(self)
        # Daily kill — reset baseline at 00:00 UTC (must run every bar).
        self._daily_pnl_kill_check_reset(current_equity=self._equity_snap)
        if self.cfg.g7_volume_sort:
            self._flush_signal_queue(bar.ts_event)
        symbol_str = bar.bar_type.instrument_id.symbol.value
        sym = symbol_str.replace("-PERP", "")
        if not sym.endswith("USDT"):
            return
        base  = sym[:-4]
        canon = _FR.get(base, base)

        spec = bar.bar_type.spec
        # NT BarAggregation.HOUR has int value 13 — string check was broken
        if canon == "BTC" and spec.aggregation == BarAggregation.HOUR:
            self._btc_sma_buf.append(float(bar.close))
            self._sl_on_btc_bar(float(bar.high), float(bar.low))
            if len(self._btc_sma_buf) >= self.cfg.btc_sma_bars:
                self._btc_sma = sum(self._btc_sma_buf) / self.cfg.btc_sma_bars
            return

        if canon not in self._st:
            return
        self._process_5m(canon, bar)

    def on_stop(self) -> None:
        log.info("[SL-06] on_stop")
        if hasattr(self, "_signal_queue"):
            self._signal_queue.clear()

    def _process_5m(self, canon: str, bar: Bar) -> None:
        st     = self._st[canon]
        close  = float(bar.close)
        high   = float(bar.high)
        low    = float(bar.low)
        open_  = float(bar.open)
        volume = float(bar.volume)

        if st.first_bar_ts_ns is None:
            st.first_bar_ts_ns = bar.ts_event

        self._update_indicators(st, close, high, low, open_, volume)
        st.bar_count += 1

        if self._preloading:
            return
        if st.bar_count < self.cfg.startup_bars:
            return

        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        nt_has_pos = bool(self.cache.positions_open(instrument_id=inst_id))

        # ── Hard stop ─────────────────────────────────────────────────────────
        if canon in self._positions:
            entry  = self._positions[canon]
            profit = (close - entry) / entry

            if close <= entry * (1.0 - self.cfg.stoploss):
                log.info("[SL-06] %s HARD-STOP close=%.4f entry=%.4f", canon, close, entry)
                self._close_position(canon, bar, "stop")
                return

            # Deadfish exit: if in deadfish AND profit < threshold
            if (st.deadfish_val and st.bb_mid is not None
                    and profit < self.cfg.deadfish_profit
                    and st.ema200 is not None and close < st.ema200):
                log.info("[SL-06] %s DEADFISH-EXIT profit=%.2f%%", canon, profit * 100)
                self._close_position(canon, bar, "deadfish")
                return

            # Custom exit: profit > 5% AND rsi < 42 AND CMF < -0.4
            if (profit >= self.cfg.profit_exit_min
                    and st.rsi_val is not None and st.rsi_val < self.cfg.profit_exit_rsi
                    and st.cmf_val is not None and st.cmf_val < self.cfg.profit_exit_cmf):
                log.info("[SL-06] %s PROFIT-EXIT profit=%.2f%% rsi=%.1f cmf=%.3f",
                         canon, profit * 100, st.rsi_val, st.cmf_val)
                self._close_position(canon, bar, "profit_exit")
                return

        # ── NT cache sync (BUG-3) ─────────────────────────────────────────────
        if nt_has_pos and canon not in self._positions:
            self._positions[canon] = close

        # ── Gates ─────────────────────────────────────────────────────────────
        if self.cfg.g1_enabled and not self._g1_ok():
            if canon in self._positions:
                log.info("[SL-06] G1 force-exit %s — BTC bear regime", canon)
                self._close_position(canon, bar, "g1_bear_force_exit")
            return
        if self.cfg.g9_enabled and not self._g9_ok(st):
            return

        # ── Daily kill check ──────────────────────────────────────────────────
        # N-12: reuse the snapshot captured at on_bar top.
        if self._daily_pnl_kill_blocks_entry(current_equity=self._equity_snap):
            log.debug("[SL-06] %s daily kill BLOCK", canon)
            return

        # ── Extended gates (S13/S14/G2/G9-LIQ/GAMMA via mixin) ──────────────
        _blocked, _reason = self._sl_entry_blocked(canon)
        if _blocked:
            log.debug("[SL-06] %s %s BLOCK", canon, _reason)
            return

        # ── Entry signals ─────────────────────────────────────────────────────
        if (canon not in self._positions and not nt_has_pos
                and st.zvwap_val is not None and st.vwap_line is not None
                and st.rsi_val is not None):

            entry_signal = False
            sig_tag = ""

            # tcp_percent_4: (rolling_max_open_4 - close) / close
            tcp4 = None
            if len(st.open_buf4) >= 4:
                tcp4 = (max(st.open_buf4) - close) / close if close > 0 else 0.0

            # tcp_percent_72: (rolling_max_open_72 - close) / close
            tcp72 = None
            if len(st.open_buf72) >= 72:
                tcp72 = (max(st.open_buf72) - close) / close if close > 0 else 0.0

            # Deadfish check: all 4 lags must be 0 (no deadfish in last 4 bars)
            no_deadfish = not any(list(st.deadfish_buf)[-4:]) if len(st.deadfish_buf) >= 4 else True

            rsi_ok = (st.rsi_val < self.cfg.buy_rsi
                      and (st.rsi84_val is None or st.rsi84_val < 60)
                      and (st.rsi112_val is None or st.rsi112_val < 60))

            cti_val = st.cti_val

            # Signal 1: zvwap
            if (tcp4 is not None
                    and close < st.vwap_line
                    and tcp4 > self.cfg.tcp_percent_4_value
                    and cti_val is not None and cti_val < self.cfg.cti_thresh
                    and rsi_ok and no_deadfish):
                entry_signal = True; sig_tag = "zvwap"

            # Signal 2: zvwap2 — dip then cross above zero
            if (not entry_signal and st.prev_zvwap is not None
                    and st.prev_zvwap <= -0.5         # was dip
                    and st.zvwap_val > 0              # crossed above 0
                    and st.prev_zvwap < 0             # was below 0
                    and st.ema13 is not None and st.ema55 is not None
                    and st.ema13 > st.ema55
                    and close < st.vwap_line):
                entry_signal = True; sig_tag = "zvwap2"

            # Signal 3: zvwap_pricedown
            if (not entry_signal and tcp4 is not None and tcp72 is not None
                    and close < st.vwap_line
                    and tcp4 > 0.065
                    and cti_val is not None and cti_val < -0.8
                    and rsi_ok
                    and tcp72 < 0.45):
                entry_signal = True; sig_tag = "zvwap_pricedown"

            if entry_signal:
                if self.cfg.rc1_enabled and not self._rc1_ok(canon, bar.ts_event):
                    return
                if len(self._positions) < self.cfg.max_open_trades:
                    log.info(
                        "[SL-06] %s ENTRY sig=%s close=%.4f zvwap=%.3f cti=%s "
                        "tcp4=%s rsi=%.1f open=%d/%d",
                        canon, sig_tag, close, st.zvwap_val, cti_val,
                        tcp4, st.rsi_val,
                        len(self._positions) + 1, self.cfg.max_open_trades,
                    )
                    if self.cfg.g7_volume_sort:
                        ts_key = int(bar.ts_event)
                        if ts_key not in self._signal_queue:
                            self._signal_queue[ts_key] = []
                        self._signal_queue[ts_key].append({
                            "sym": canon, "bar": bar,
                            "volume": close * float(bar.volume),
                        })
                    else:
                        self._open_position(canon, bar)

    def _update_indicators(self, st: _S5m, close: float, high: float,
                           low: float, open_: float, volume: float) -> None:
        # OHLCV buffers
        st.close_buf.append(close); st.high_buf.append(high)
        st.low_buf.append(low);     st.vol_buf.append(volume)
        st.open_buf.append(open_)
        st.open_buf4.append(open_); st.open_buf72.append(open_)

        # EMAs
        if st.ema13 is None:
            st.ema13 = st.ema55 = st.ema200 = close
        else:
            st.ema13  += self._a13  * (close - st.ema13)
            st.ema55  += self._a55  * (close - st.ema55)
            st.ema200 += self._a200 * (close - st.ema200)

        # ZVWAP(14)
        cl = list(st.close_buf); vl = list(st.vol_buf)
        st.prev_zvwap = st.zvwap_val
        zv = _zvwap(cl, vl, 14)
        if zv is not None: st.zvwap_val = zv

        # Rolling VWAP(20) line
        rv = _rolling_vwap(cl, vl, 20)
        if rv is not None: st.vwap_line = rv

        # CTI(20)
        if len(st.close_buf) >= 20:
            c20 = _cti(cl, 20)
            if c20 is not None: st.cti_val = c20

        # RSI(14)
        def _upd_rsi(prev, g, l_, gs, ls, n, k):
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

        p, g, l_, gs, ls, n, v = _upd_rsi(st.rsi_prev, st.rsi_g, st.rsi_l,
                                            st.rsi_g_sum, st.rsi_l_sum, st.rsi_n, 14)
        st.rsi_prev = p; st.rsi_g = g; st.rsi_l = l_
        st.rsi_g_sum = gs; st.rsi_l_sum = ls; st.rsi_n = n
        if v is not None: st.rsi_val = v

        p, g, l_, gs, ls, n, v = _upd_rsi(st.rsi84_prev, st.rsi84_g, st.rsi84_l,
                                            st.rsi84_g_sum, st.rsi84_l_sum, st.rsi84_n, 84)
        st.rsi84_prev = p; st.rsi84_g = g; st.rsi84_l = l_
        st.rsi84_g_sum = gs; st.rsi84_l_sum = ls; st.rsi84_n = n
        if v is not None: st.rsi84_val = v

        p, g, l_, gs, ls, n, v = _upd_rsi(st.rsi112_prev, st.rsi112_g, st.rsi112_l,
                                            st.rsi112_g_sum, st.rsi112_l_sum, st.rsi112_n, 112)
        st.rsi112_prev = p; st.rsi112_g = g; st.rsi112_l = l_
        st.rsi112_g_sum = gs; st.rsi112_l_sum = ls; st.rsi112_n = n
        if v is not None: st.rsi112_val = v

        # Bollinger Bands(20,2) on typical price
        typ = (high + low + close) / 3.0
        st.typ_buf.append(typ)
        if len(st.typ_buf) == 20:
            mean = sum(st.typ_buf) / 20
            std  = math.sqrt(sum((x - mean) ** 2 for x in st.typ_buf) / 20)
            st.bb_mid   = mean
            st.bb_width = (2 * std * 2) / mean if mean > 0 else 0.0  # 4×std / mid

        # CMF(20)
        cl_ = list(st.close_buf); hl = list(st.high_buf)
        ll = list(st.low_buf); vl = list(st.vol_buf)
        if len(cl_) >= 20:
            st.cmf_val = _cmf(cl_, hl, ll, vl, 20)

        # Heikin-Ashi
        ha_close = (open_ + high + low + close) / 4.0
        if st.ha_prev_open is None or st.ha_prev_close is None:
            ha_open = (open_ + close) / 2.0
        else:
            ha_open = (st.ha_prev_open + st.ha_prev_close) / 2.0
        st.ha_prev_open = ha_open; st.ha_prev_close = ha_close
        st.ha_open  = ha_open
        st.ha_close = ha_close

        # Deadfish: (close < EMA200) AND (bb_width < 0.031) AND
        #           (close > bb_mid * 1.002) AND (CMF < 0) AND (ha_open > ha_close)
        deadfish = False
        if (st.ema200 is not None and st.bb_mid is not None
                and st.bb_width is not None and st.cmf_val is not None):
            deadfish = (
                close < st.ema200
                and st.bb_width < self.cfg.deadfish_bb_width
                and close > st.bb_mid * self.cfg.deadfish_bb_factor
                and st.cmf_val < 0.0
                and ha_open > ha_close
            )
        st.deadfish_val = deadfish
        st.deadfish_buf.append(deadfish)

        st.vol_not.append(close * volume)

    # ── L1 event hooks — OLM super()-chain + L2 dispatch ─────────────────

    def on_order_filled(self, event) -> None:
        super().on_order_filled(event)
        from strategies.shared import fill_handlers
        coid = event.client_order_id.value
        if coid in self._pending_entry_ctx:
            fill_handlers.handle_entry_fill(self, event)
        elif coid in self._pending_exit_ctx:
            fill_handlers.handle_exit_fill(self, event)

    def on_order_rejected(self, event) -> None:
        super().on_order_rejected(event)
        from strategies.shared import fill_handlers
        fill_handlers.handle_rejection(self, event)

    def on_order_canceled(self, event) -> None:
        super().on_order_canceled(event)
        from strategies.shared import fill_handlers
        fill_handlers.handle_cancel_or_expire(self, event)

    def on_order_expired(self, event) -> None:
        super().on_order_expired(event)
        from strategies.shared import fill_handlers
        fill_handlers.handle_cancel_or_expire(self, event)

    def _run_pg6_bootstrap(self) -> None:
        assert_bnb_burn_disabled(
            self._fetch_bnb_burn_status,
            allow_override=self.cfg.allow_bnb_discount,
        )
        init_nui_and_pg(self)
        register_force_exit_callback(self)

    def _fetch_bnb_burn_status(self) -> dict:
        """Signed GET /sapi/v1/bnbBurn/status — HI-5 BNB-burn preflight.
        Returns a safe stub (burn disabled) for demo/testnet mode — Binance
        SAPI endpoints are not accessible with demo credentials. In live mode
        makes a real signed request via strategies/shared/signing.py.
        """
        import os
        if os.environ.get("STRATEGY_MODE", "demo") != "live":
            return {"spotBNBBurn": False, "interestBNBBurn": False}
        import requests
        from strategies.shared.signing import binance_headers, sign_query
        api_key = _Path("/run/secrets/binance_api_key").read_text().strip()
        api_secret = _Path("/run/secrets/binance_api_secret").read_text().strip()
        qs = sign_query({}, api_secret)
        url = f"https://api.binance.com/sapi/v1/bnbBurn/status?{qs}"
        resp = requests.get(url, headers=binance_headers(api_key), timeout=10)
        resp.raise_for_status()
        return resp.json()

    def _count_open_positions(self) -> int:
        try:
            return len(self.cache.positions_open(strategy_id=self.id))
        except Exception:
            return len(self._positions)

    def _nui_heartbeat(self, _) -> None:
        try:
            self._nui_client.poll(
                equity=get_strategy_equity(self),
                open_pnl=0.0,
                open_positions=self._count_open_positions(),
                drawdown_pct=0.0,
            )
        except Exception:
            pass

    def on_mark_price(self, mark: MarkPriceUpdate) -> None:
        self._latest_mark[mark.instrument_id] = mark.value

    # ── Position tracking helpers ─────────────────────────────────────────

    def _open_position(self, canon: str, bar: Bar) -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        if self.cache.positions_open(instrument_id=inst_id):
            self._positions[canon] = float(bar.close); return
        instrument = self.cache.instrument(inst_id)
        if instrument is None: return
        qty_raw = (self.cfg.initial_equity / max(self.cfg.max_open_trades, 1)) \
            * (1 - self.cfg.fee) / float(bar.close)
        qty_raw *= self._sl_size_mult(canon)
        qty = instrument.make_qty(qty_raw)
        order = self.order_factory.market(
            instrument_id=inst_id, order_side=OrderSide.BUY,
            quantity=qty, time_in_force=TimeInForce.IOC,
        )
        self.register_pending_entry(order.client_order_id.value, _EntryMeta(canon=canon, entry_price=float(bar.close)))
        self.submit_order(order)
        self._positions[canon] = float(bar.close)

    def _close_position(self, canon: str, bar: Bar, reason: str = "") -> None:
        raw     = _FM.get(canon, canon)
        inst_id = InstrumentId.from_str(f"{raw}USDT-PERP.{self.cfg.venue}")
        positions = self.cache.positions_open(instrument_id=inst_id)
        if not positions:
            self._positions.pop(canon, None); return
        for pos in positions:
            close_order = self.order_factory.market(
                instrument_id=inst_id, order_side=OrderSide.SELL,
                quantity=pos.quantity, time_in_force=TimeInForce.IOC, reduce_only=True,
            )
            self.register_pending_exit(close_order.client_order_id.value, inst_id.symbol.value)
            self.submit_order(close_order, position_id=pos.id)
        self._positions.pop(canon, None)
        log.info("[SL-06] %s CLOSE reason=%s", canon, reason)

    def _g1_ok(self) -> bool:
        if self._btc_sma is None or not self._btc_sma_buf: return True
        return self._btc_sma_buf[-1] > self._btc_sma

    def _g9_ok(self, st: _S5m) -> bool:
        lookback = self.cfg.volume_lookback_days * 288  # 5m bars/day
        n = min(len(st.vol_not), lookback)
        if n < 288:
            return True  # less than 1 full day → fail-open during warmup
        avg_daily = (sum(list(st.vol_not)[-n:]) / n) * 288
        return avg_daily >= self.cfg.min_daily_notional_usdt

    def _flush_signal_queue(self, current_ts_nanos: int) -> None:
        stale_keys = [ts for ts in self._signal_queue if ts < current_ts_nanos]
        if not stale_keys:
            return
        pending: list[dict] = []
        for ts in stale_keys:
            pending.extend(self._signal_queue.pop(ts))
        pending.sort(key=lambda x: x["volume"], reverse=True)
        log.info("[SL-06] G7 flush: %d signals pending (sorted by USDT notional)", len(pending))
        for sig in pending:
            sym = sig["sym"]
            if sym in self._positions:
                continue
            if len(self._positions) >= self.cfg.max_open_trades:
                break
            self._open_position(sym, sig["bar"])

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
            log.warning("[SL-06] _load_first_bar_ts: %s", exc)

    def _preload_from_db(self) -> None:
        self._preloading = True
        n_bars = self.cfg.startup_bars + 100
        cutoff = self.cfg.preload_end_ts_ns
        log.info("[SL-06] preloading %d 5m bars per symbol", n_bars)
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
                    self._update_indicators(self._st[canon], cl, hi, lo, op, vl)
                    self._st[canon].bar_count += 1
                    # Item 13 (F-A17): seed G-VWAP + VSCORE buffers from preload
                    self._sl_observe_close(canon, float(cl))
                total += len(rows)
            con.close()
            log.info("[SL-06] preload complete: %d rows", total)
        except Exception as exc:
            log.error("[SL-06] preload failed: %s", exc)
        finally:
            self._preloading = False
