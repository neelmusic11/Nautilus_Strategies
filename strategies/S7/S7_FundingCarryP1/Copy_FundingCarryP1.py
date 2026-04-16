# ruff: noqa: ERA001
# G10 — ERA001 waived: the Borrageiro-sizer formula comments and `Shape:
# {(sym, "entry"|"close"): ...}` data-shape comment are algorithm / type
# documentation, not commented-out code. Ruff false-positives on the
# colon/arithmetic-operator tokens.
"""
Copy_FundingCarryP1.py — S7 FundingCarryP1 strategy (LIVE copy).

This file is a `Copy_`-prefixed copy of `FundingCarryP1.py`.
Per repository audit rules, original strategy files are kept unchanged and all
production fixes are applied to the `Copy_` versions.
"""

from __future__ import annotations

import logging
import math
import os
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Optional

import pandas as pd

from nautilus_trader.common.events import TimeEvent
from nautilus_trader.config import StrategyConfig
from nautilus_trader.core.datetime import unix_nanos_to_dt
from nautilus_trader.model.data import Bar, BarSpecification, BarType
from nautilus_trader.model.enums import BarAggregation, OrderSide, PriceType, TimeInForce
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderCancelRejected,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderRejected,
)
from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
from nautilus_trader.trading.strategy import Strategy

# ═══════════════════════════════════════════════════════════════════════════
# SECTION A — Health
# ═══════════════════════════════════════════════════════════════════════════

HEALTH_FILE  = Path("/tmp/fra_cnc_p1_health")
MAX_AGE_SECS = 32400   # 9h — payment bars fire every 8h; 1h buffer for late bars


def heartbeat() -> None:
    """Write current unix timestamp. Call once per payment bar evaluation."""
    HEALTH_FILE.write_text(str(time.time()))


def is_alive() -> bool:
    try:
        return time.time() - float(HEALTH_FILE.read_text()) < MAX_AGE_SECS
    except Exception:
        return False

# ═══════════════════════════════════════════════════════════════════════════
# SECTION B — Config
# ═══════════════════════════════════════════════════════════════════════════


class FundingRateArb_Cnc_P1Config(StrategyConfig, frozen=True):
    """
    Configuration for S7 Cash-and-Carry Arbitrage.

    Parameters
    ----------
    asset_pairs : tuple[tuple[str, str], ...]
        Pairs of (spot_instrument_id, futures_instrument_id) in Nautilus format.
        e.g. (("BTCUSDT.BINANCE", "BTCUSDT-PERP.BINANCE"), ...)

    entry_threshold : float
        |ρ| required to enter, annualised. Default = RHO_U_HIGH ≈ 179.2%/yr.
        He et al. Table 3 High-fee no-arb bound: κ × log(1 + C).

    fee_rt : float
        Round-trip maker fee fraction. Default = 0.001638 (He et al. High tier).
        spot_maker=0.0675% + futures_maker=0.0144%, 2 × (0.000675 + 0.000144).

    notional_usdt : float
        USDT notional per asset per leg. Total exposure = 2 × notional × n_assets.
        Both legs use the same notional (fully hedged, no net price exposure).

    bar_hours : tuple[int, ...]
        UTC hours at which ρ is computed and signals checked.
        Must match Binance funding settlement hours: 0, 8, 16.

    both_directions : bool
        If True (default, faithful to paper): enter both ρ>thresh and ρ<-thresh.
        If False: only ρ>thresh (long-spot-only variant, He et al. Table 8).

    warmup_bars : int
        Minimum number of 1h bars required before strategy is active.
        Default = 24 (1 day). Prevents stale signal on startup.

    trade_start : str
        ISO date string (YYYY-MM-DD). No positions before this date.
        Use to skip warmup period in backtests.
    """

    # ── Asset universe ────────────────────────────────────────────────────
    # Provide EITHER assets (preferred — runner-friendly) or asset_pairs.
    # If assets is non-empty, asset_pairs are built automatically in on_start().
    # assets: list of base symbols e.g. ["BTC", "ETH", "XRP"]
    # asset_pairs: explicit (spot_iid, futures_iid) tuples (legacy, optional)
    assets: tuple[str, ...] = ()
    asset_pairs: tuple[tuple[str, str], ...] = ()

    # ── Signal parameters (He et al. Table 3 High fee) ─────────────────────
    # κ = 1095; RHO_U = 1095 × log(1 + 0.001638) ≈ 1.792 (179.2%/yr)
    # RHO_L = 1095 × log(1 - 0.001638) ≈ -1.795 (-179.5%/yr)
    entry_threshold: float  = 1.7921   # +179.2%/yr  (He et al. RHO_U_HIGH)
    fee_rt:          float  = 0.001638 # 0.1638% RT (maker: spot 0.0675% + fut 0.0144%)

    # ── Execution ──────────────────────────────────────────────────────────
    notional_usdt:   float  = 50.0

    # ── Signal timing (Binance funding settlement hours UTC) ───────────────
    bar_hours: tuple[int, ...] = (0, 8, 16)

    # ── Strategy logic ─────────────────────────────────────────────────────
    both_directions: bool = True   # Table 6/7 unrestricted (both C&C directions)

    # ── P04 bar-staleness gate ─────────────────────────────────────────────
    # Maximum allowed delta between now and bar.ts_event before a signal
    # evaluation is refused. The computed ρ = κ·log(F/S) is meaningless
    # if either leg's close is stale — correlated adverse moves happen
    # on the minute scale, not the hour scale. 300s = 5 min buffer on a
    # 1h bar is tight enough to catch a wedged venue feed.
    bar_staleness_seconds: float = 300.0

    # ── Warmup / trade gating ──────────────────────────────────────────────
    warmup_bars:  int = 24         # 1 day of 1h bars before going live
    trade_start:  str = ""         # YYYY-MM-DD gate (empty = no gate)
    # Per-asset trade start overrides (subset of asset_trade_starts).
    # Use to skip listing-period artifacts for specific assets.
    # e.g. {"FIL": "2021-01-01"} — excludes FIL 2020 extreme basis (BUG-S7-002).
    # Keys must match base symbol (e.g. "FIL", "BTC"). Overrides global trade_start.
    asset_trade_starts: dict[str, str] | None = None  # {symbol: "YYYY-MM-DD"}

    # ── Phase 2: Borrageiro-style carry quality sizer ───────────────────────
    # size = carry_score × vol_score × max_size
    #   carry_score = clip((excess_rho - is_q10) / (is_q90 - is_q10), 0, 1)
    #     excess_rho = ρ - entry_threshold  (ρ above minimum threshold)
    #   vol_score   = clip(1 - (rv - vol_floor) / vol_floor, 0, 1)
    #     rv = annualised realised vol from spot bar returns (90-bar window)
    # Set use_sizer=False to run Phase 1 binary logic (size=1× always).
    use_sizer:           bool  = False  # False = Phase 1 (default), True = Phase 2
    vol_floor:           float = 1.50   # 150%/yr — penalise only crash-level vol
    min_size:            float = 0.10   # skip entry if size < this
    max_size:            float = 1.00   # upper bound on position multiplier
    vol_lookback_bars:   int   = 90     # 30d × 3 payment-bars/day
    is_warmup_bars:      int   = 1095   # IS window for q90 estimation (1yr of payment bars)
    # Per-asset pre-computed IS q90 of funding_rate excess above BINANCE_FLOOR (0.01%/8h).
    # Units: %/8h as a fraction (e.g. 0.07 = 0.07%/8h). Matches VBT compute_is_params().
    # If empty dict: computed online from first is_warmup_bars payment bars.
    # Keys must match base symbol (e.g. "BTC", "ETH").
    is_rho_q90: dict[str, float] | None = None

    # ── NautilusUI dashboard integration ───────────────────────────────────
    # If nui_db_path is non-empty the strategy registers with the dashboard,
    # sends heartbeats every payment bar, and logs every open/close.
    # Set to "" to disable entirely (no import, no overhead).
    nui_db_path:      str = ""              # e.g. /app/nui_db/nautilus_ui.sqlite
    nui_strategy_id:  str = "fra_cnc_p1"
    nui_display_name: str = "FundingRateArb Cnc P1"
    nui_version:      str = "1.0.0"
    nui_mode:         str = "dry"           # dry | testnet | live

# ═══════════════════════════════════════════════════════════════════════════
# SECTION C — Strategy
# ═══════════════════════════════════════════════════════════════════════════
log = logging.getLogger(__name__)

# ── Optional imports (health + NautilusUI SDK) ─────────────────────────────────
# Resolved at runtime from /app (Docker) or user_data/S7/ (local).
# Failures are caught — strategy runs fine without dashboard or healthcheck.
def _try_import_health():
    for search in [Path(__file__).parent.parent, Path("/app")]:
        p = search / "health.py"
        if p.exists():
            import importlib.util
            spec = importlib.util.spec_from_file_location("health", p)
            mod  = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None

def _try_import_sdk():
    # Use standard import (same pattern as V11) — importlib.util breaks dataclass
    # field introspection in NautilusTrader's Cython environment.
    for search in [Path(__file__).parent.parent, Path("/app")]:
        sdk_dir = search / "sdk"
        if (sdk_dir / "client.py").exists():
            if str(search) not in sys.path:
                sys.path.insert(0, str(search))
            try:
                from sdk.client import NautilusUIClient  # noqa: F401
                import sdk.client as mod
                return mod
            except Exception:
                continue
    return None


def _try_import_liveness():
    for search in [Path(__file__).parent.parent, Path("/app")]:
        sdk_dir = search / "sdk"
        if (sdk_dir / "liveness.py").exists():
            if str(search) not in sys.path:
                sys.path.insert(0, str(search))
            try:
                import sdk.liveness as mod
                return mod
            except Exception:
                continue
    return None


def _try_import_events():
    """Return RedisEventPublisher class if strategies.redis_events is importable, else None."""
    try:
        from strategies.redis_events import RedisEventPublisher
        return RedisEventPublisher
    except Exception:
        return None

# ── Constants ──────────────────────────────────────────────────────────────────
KAPPA = 1095   # He et al. p.11: 8h period = 1/1095 year


# ── Internal state ─────────────────────────────────────────────────────────────

@dataclass
class AssetState:
    """Tracks current C&C position state for one asset."""
    symbol:      str
    spot_iid:    InstrumentId
    fut_iid:     InstrumentId

    # Position direction: +1 = short futures + long spot
    #                     -1 = long futures + short spot
    #                      0 = flat
    pos_dir: int = 0

    # Phase 2 sizer — size locked at entry, released on exit
    entry_size: float = 0.0   # position multiplier ∈ [min_size, 1.0]
    hold_bars:  int   = 0     # payment-bars held in current position
    entry_fut_qty: float = 0.0
    entry_spot_qty: float = 0.0

    # Latest bar closes for ρ computation
    spot_close: float = float('nan')
    fut_close:  float = float('nan')

    # Bar history (deque of close prices for warmup + vol computation)
    spot_history: deque = field(default_factory=lambda: deque(maxlen=200))
    fut_history:  deque = field(default_factory=lambda: deque(maxlen=200))

    # Payment-bar ρ history for IS q90 estimation (Phase 2)
    rho_history: deque = field(default_factory=lambda: deque(maxlen=2000))
    payment_spot_history: deque = field(default_factory=lambda: deque(maxlen=200))

    # Synchronisation — track last-seen payment-bar timestamp per leg.
    # _evaluate_signal is called only when BOTH legs show the same payment timestamp,
    # ensuring ρ is computed from a matched (spot_close, fut_close) pair and
    # preventing double-evaluation with stale data from whichever leg arrives first.
    last_spot_payment_ts: object = None  # pd.Timestamp or None
    last_fut_payment_ts:  object = None

    @property
    def rho(self) -> float:
        """ρ = 1095 × log(F/S) — He et al. Eq. 8 with r=0."""
        if math.isnan(self.spot_close) or math.isnan(self.fut_close):
            return float('nan')
        if self.spot_close <= 0 or self.fut_close <= 0:
            return float('nan')
        return KAPPA * math.log(self.fut_close / self.spot_close)

    @property
    def is_ready(self) -> bool:
        """True once both legs have at least one bar."""
        return (not math.isnan(self.spot_close) and
                not math.isnan(self.fut_close) and
                len(self.spot_history) >= 1 and
                len(self.fut_history)  >= 1)

    def realized_vol(self, n_bars: int) -> float:
        """Annualised realised vol from last n_bars PAYMENT-BAR spot log returns.

        Uses payment_spot_history (closes at 0/8/16 UTC only) so the annualisation
        factor KAPPA=1095 is correct (3 payment bars/day × 365 days).
        Falls back to spot_history only if payment_spot_history is insufficient.
        """
        hist = list(self.payment_spot_history)
        if len(hist) < n_bars + 1:
            return float('nan')
        prices = hist[-(n_bars + 1):]
        log_rets = [math.log(prices[i] / prices[i - 1]) for i in range(1, len(prices))]
        if len(log_rets) < 2:
            return float('nan')
        mean = sum(log_rets) / len(log_rets)
        var  = sum((r - mean) ** 2 for r in log_rets) / (len(log_rets) - 1)
        return math.sqrt(var * KAPPA)   # annualise: × sqrt(1095 payment bars/yr)


# ── Pending entry tracker (BUG-S7-001 fix) ─────────────────────────────────────

@dataclass
class _PendingEntry:
    """
    Tracks an in-flight dual-leg carry entry until BOTH legs are confirmed filled.

    BUG-S7-001: pos_dir must NOT be committed to AssetState until the exchange
    confirms fills on both the futures leg AND the spot leg.  A single leg fill
    (or one-leg rejection) leaves the strategy with an unhedged, uncollateralised
    position — the carry spread is undefined and risk is unbounded.

    Lifecycle
    ---------
    Created in  : _open_carry()   — after both submit_order() calls
    Committed in: on_order_filled() — when both fut_filled and spot_filled are True
    Cleared in  : on_order_filled() (on commit)
                  on_order_rejected() / on_order_denied() (on abort)

    Fields
    ------
    intended_pos_dir  : +1 (short fut + long spot) or -1 (long fut + short spot)
    intended_size     : entry_size multiplier from the Phase-2 sizer (1.0 for Phase 1)
    fut_client_id     : ClientOrderId of the futures-leg order
    spot_client_id    : ClientOrderId of the spot-leg order
    entry_ts          : ISO-8601 bar timestamp — stored at submit time for NUI
    spot_entry_px     : spot close at entry — stored for NUI open-trade record
    fut_entry_px      : futures close at entry — stored for NUI open-trade record
    notional          : USDT notional per leg — stored for NUI open-trade record
    direction         : "short" | "long" — human-readable for NUI
    fut_filled        : True once the futures fill event arrives
    spot_filled       : True once the spot fill event arrives
    """
    intended_pos_dir : int           # +1 or -1
    intended_size    : float         # entry_size multiplier ∈ [min_size, 1.0]
    fut_client_id    : ClientOrderId # futures-leg order identifier
    spot_client_id   : ClientOrderId # spot-leg order identifier
    entry_ts         : str   = ""    # ISO timestamp (stored for NUI)
    spot_entry_px    : float = 0.0   # spot close at entry (stored for NUI)
    fut_entry_px     : float = 0.0   # futures close at entry (stored for NUI)
    notional         : float = 0.0   # USDT notional per leg (stored for NUI)
    direction        : str   = ""    # "short" | "long" (stored for NUI)
    fut_filled       : bool  = False # True once futures fill event received
    spot_filled      : bool  = False # True once spot fill event received
    fut_fill_qty     : float = 0.0
    spot_fill_qty    : float = 0.0


@dataclass
class _PendingClose:
    """Tracks an in-flight carry close until both legs confirm filled."""
    prev_pos_dir: int
    prev_entry_size: float
    prev_hold_bars: int
    fut_client_id: str
    spot_client_id: str
    requested_exit_ts: str = ""
    requested_fut_px: float = 0.0
    requested_spot_px: float = 0.0
    exit_reason: str = "rho_zero"
    fut_filled: bool = False
    spot_filled: bool = False
    fut_fill_qty: float = 0.0
    spot_fill_qty: float = 0.0
    fut_fill_px: float = 0.0
    spot_fill_px: float = 0.0
    created_ts: float = field(default_factory=time.monotonic)

    @property
    def both_filled(self) -> bool:
        return self.fut_filled and self.spot_filled


# ── Strategy ───────────────────────────────────────────────────────────────────

class FundingRateArb_Cnc_P1(Strategy):
    """
    He et al. cash-and-carry arbitrage for crypto perpetuals.

    Dual-leg: LIMIT orders on spot + futures simultaneously at each signal.
    Multi-asset: runs independently per asset, equal notional per leg.
    """

    def __init__(self, config: FundingRateArb_Cnc_P1Config) -> None:
        super().__init__(config)

        # Per-asset state — keyed by base symbol (e.g. "BTC")
        self._assets: dict[str, AssetState] = {}

        # Map instrument_id → (symbol, leg)  for routing on_bar()
        self._iid_to_asset: dict[str, tuple[str, str]] = {}   # iid_str → (sym, "spot"|"fut")

        # Trade gate — global + per-asset overrides
        self._trade_start: Optional[pd.Timestamp] = None
        if config.trade_start:
            self._trade_start = pd.Timestamp(config.trade_start, tz='UTC')
        # Per-asset start overrides (e.g. FIL → 2021-01-01 to skip BUG-S7-002)
        self._asset_trade_starts: dict[str, pd.Timestamp] = {
            sym: pd.Timestamp(dt_str, tz='UTC')
            for sym, dt_str in (config.asset_trade_starts or {}).items()
        }

        # Warmup tracking
        self._warmup_done: bool = False
        self._warmup_bars:  int = config.warmup_bars

        # ── Health heartbeat (Docker liveness) ─────────────────────────────
        self._health = _try_import_health()
        self._liveness = None
        self._bind_periodic_timer = None

        # ── NautilusUI SDK (dashboard reporting + trade DB) ─────────────────
        self._nui = None
        sdk_mod = _try_import_sdk()
        liveness_mod = _try_import_liveness()
        if config.nui_db_path and sdk_mod:
            try:
                self._nui = sdk_mod.NautilusUIClient(
                    strategy_id     = config.nui_strategy_id,
                    display_name    = config.nui_display_name,
                    version         = config.nui_version,
                    mode            = config.nui_mode,
                    db_path         = config.nui_db_path,
                    trades_db_path  = getattr(config, "trades_db_path", ""),
                    venue           = "BINANCE",
                    poll_interval_s = getattr(config, 'nui_heartbeat_interval_m', 3) * 60,
                    data_interval_s = 3600,  # 1H bars for both spot and futures legs
                )
            except Exception as e:
                log.warning(f"NautilusUI SDK init failed (non-fatal): {e}")

        if liveness_mod:
            try:
                self._liveness = liveness_mod.StrategyLivenessReporter(
                    client=self._nui,
                    health_file=HEALTH_FILE,
                    logger=self.log,
                    label=config.nui_strategy_id,
                )
                self._bind_periodic_timer = liveness_mod.bind_periodic_timer
            except Exception as e:
                log.warning(f"Shared liveness init failed (non-fatal): {e}")

        # ── Redis event publisher ────────────────────────────────────────────
        # ONLINE/OFFLINE alerts are sent by the telegram-relay container from
        # Docker daemon events — no strategy-side init/teardown calls needed.
        self._redis_pub = None
        _RedisEventPublisher = _try_import_events()
        if _RedisEventPublisher is not None:
            dry = os.environ.get("STRATEGY_DRY_RUN", "true").lower() == "true"
            try:
                self._redis_pub = _RedisEventPublisher(
                    strategy_id = config.nui_strategy_id,
                    venue       = "BINANCE",
                    dry_run     = dry,
                )
            except Exception as e:
                log.warning(f"RedisEventPublisher init failed (non-fatal): {e}")

        # Per-asset entry timestamps for trade DB (open → close pairing)
        self._entry_times: dict[str, str] = {}    # sym → ISO entry timestamp
        self._entry_prices: dict[str, tuple] = {} # sym → (spot_px, fut_px)

        # ── PostgreSQL dual-write (DBA C4 — fire-and-forget) ──────────
        self._pg = None

        # ── BUG-S7-001 fix: two-leg atomicity ─────────────────────────────────
        # _pending_entries  : sym → _PendingEntry
        #   Populated in _open_carry() after both submit_order() calls.
        #   Cleared in on_order_filled() when both legs fill (state committed),
        #   or in on_order_rejected()/on_order_denied() when a leg is rejected (abort).
        # _order_to_pending : ClientOrderId.__str__() → sym
        #   Fast reverse-lookup so on_order_filled / on_order_rejected can find
        #   the correct _PendingEntry by client order ID without scanning all assets.
        self._pending_entries:  dict[str, _PendingEntry] = {}
        self._order_to_pending: dict[str, str] = {}  # client_order_id_str → sym
        self._pending_closes: dict[str, _PendingClose] = {}
        self._close_order_to_sym: dict[str, str] = {}

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    def on_start(self) -> None:
        bar_spec = BarSpecification(1, BarAggregation.HOUR, PriceType.LAST)

        # Build asset_pairs from assets list if asset_pairs was not provided
        # (universal runner passes assets: [BTC, ETH, ...] from YAML)
        asset_pairs = self.config.asset_pairs
        if not asset_pairs and self.config.assets:
            asset_pairs = tuple(
                (f"{sym}USDT.BINANCE_SPOT", f"{sym}USDT-PERP.BINANCE_FUTURES")
                for sym in self.config.assets
            )

        if not asset_pairs:
            self.log.error("No assets or asset_pairs configured — cannot start")
            return

        for spot_str, fut_str in asset_pairs:
            spot_iid = InstrumentId.from_str(spot_str)
            fut_iid  = InstrumentId.from_str(fut_str)

            # Derive base symbol: "BTCUSDT.BINANCE" → "BTC"
            sym = spot_iid.symbol.value.replace("USDT", "").replace("-PERP", "")

            state = AssetState(symbol=sym, spot_iid=spot_iid, fut_iid=fut_iid)
            self._assets[sym] = state
            self._iid_to_asset[spot_str] = (sym, "spot")
            self._iid_to_asset[fut_str]  = (sym, "fut")

            # Subscribe to 1H bars for both legs
            self.subscribe_bars(BarType(spot_iid, bar_spec))
            self.subscribe_bars(BarType(fut_iid,  bar_spec))

            self.log.info(f"[{sym}] Subscribed: spot={spot_str}  fut={fut_str}")

        # G9 — rehydrate pending-order shadow state from the NT cache so
        # orders that were still open at shutdown don't get their
        # fill/cancel/reject events silently dropped after restart. NT
        # persists open orders across restarts via its ExecutionEngine,
        # and the cache is authoritative for `is_open` / `is_reduce_only`
        # on handler entry. We rebuild the best-effort pairing here:
        #
        #   _order_to_pending[cid] = sym     (entry-leg reverse lookup)
        #   _close_order_to_sym[cid] = sym   (close-leg reverse lookup)
        #   _pending_entries[sym]            (half-populated _PendingEntry)
        #   _pending_closes[sym]             (half-populated _PendingClose)
        #
        # Half-populated: we cannot reconstruct the original intended_size,
        # notional, prev_pos_dir, or fill quantities. We set defaults and
        # log loudly — an operator receiving a restart with live pending
        # orders should sanity-check the positions before trading resumes.
        try:
            self._rehydrate_pending_from_cache()
        except Exception as exc:  # noqa: BLE001 — rehydration must not block startup
            self.log.error(f"[G9] Pending-order rehydration failed: {exc}")

        sizer_info = (
            f"use_sizer=True  vol_floor={self.config.vol_floor:.0%}  "
            f"min_size={self.config.min_size:.2f}  "
            f"is_q90={'preloaded' if self.config.is_rho_q90 else 'online'}"
            if self.config.use_sizer else "use_sizer=False (Phase 1 binary)"
        )
        self.log.info(
            f"FundingRateArb_Cnc_P1 started — {len(self._assets)} assets, "
            f"threshold=±{self.config.entry_threshold*100:.1f}%/yr, "
            f"notional=${self.config.notional_usdt:,.0f}/leg  {sizer_info}"
        )

        # NautilusUI registration
        if self._nui:
            try:
                self._nui.register()
                self._nui.set_config({
                    "notional_usdt":    self.config.notional_usdt,
                    "entry_threshold":  f"±{self.config.entry_threshold*100:.1f}%/yr",
                    "assets":           len(self._assets),
                    "both_directions":  self.config.both_directions,
                    "phase":            "P1 (binary size=1×)",
                })
            except Exception as e:
                log.warning(f"NautilusUI register failed (non-fatal): {e}")

        # PostgreSQL dual-write (DBA C4)
        try:
            from sdk.pg_dual_write import PgDualWriter
            self._pg = PgDualWriter(
                strategy_id=self.config.nui_strategy_id,
                venue="BINANCE",
            )
            self._pg.connect()
            if self._pg.connected:
                self.log.info(f"[PG] Dual-write enabled for {self.config.nui_strategy_id}")
            else:
                self.log.info("[PG] No PG DSN configured — dual-write disabled")
                self._pg = None
        except ImportError:
            self.log.info("[PG] pg_dual_write module not available — dual-write disabled")
        except Exception as exc:
            self.log.warning(f"[PG] Init failed: {exc} — dual-write disabled")
            self._pg = None

        # Periodic runtime heartbeat (configurable, default 3 min)
        _hb_m = getattr(self.config, 'nui_heartbeat_interval_m', 3)
        if self._bind_periodic_timer:
            self._bind_periodic_timer(
                self.clock,
                name="nui_heartbeat",
                interval=timedelta(minutes=_hb_m),
                callback=self._on_nui_heartbeat,
            )
        else:
            self.clock.set_timer(
                name="nui_heartbeat",
                interval=timedelta(minutes=_hb_m),
                callback=self._on_nui_heartbeat,
            )

        # Force initial heartbeat so NUI shows green immediately
        self._on_nui_heartbeat(None)

        # System-level startup-complete event (Redis → telegram-relay)
        if self._redis_pub:
            try:
                self._redis_pub.online(
                    equity=self.config.notional_usdt * len(self._assets),
                    open_positions=sum(1 for s in self._assets.values() if s.pos_dir != 0),
                )
            except Exception:
                pass

    def _on_nui_heartbeat(self, event: TimeEvent) -> None:
        """Periodic runtime heartbeat shared by Docker health and NautilusUI."""
        active = sum(1 for s in self._assets.values() if s.pos_dir != 0)
        eq = self.config.notional_usdt * len(self._assets) * 2

        # Docker health file
        try:
            HEALTH_FILE.write_text(str(time.time()))
        except Exception as e:
            self.log.warning(f"[health] stamp write failed: {type(e).__name__}: {e}")

        # NUI SDK poll() — heartbeat + equity + poll log in one call
        if self._nui:
            try:
                self._nui.poll(
                    equity=eq,
                    open_positions=active,
                    extra=f"active={active}/{len(self._assets)}",
                )
            except Exception as e:
                self.log.warning(f"[nui] poll failed: {type(e).__name__}: {e}")

        _evt_label = event.name if event else "initial"
        self.log.info(f"[nui] heartbeat ok ({_evt_label})")

    def on_stop(self) -> None:
        self.log.info("FundingRateArb_Cnc_P1 stopped.")
        for sym, state in self._assets.items():
            if state.pos_dir != 0:
                self.log.warning(f"[{sym}] Position still open at stop: pos_dir={state.pos_dir}")
        # OFFLINE alert sent by telegram-relay via Docker "die" event.
        if self._nui:
            try:
                self._nui.unregister()
            except Exception:
                pass
        if self._pg:
            self._pg.close()

    # ── Bar handler ────────────────────────────────────────────────────────────

    def on_bar(self, bar: Bar) -> None:
        iid_str = str(bar.bar_type.instrument_id)
        if iid_str not in self._iid_to_asset:
            return

        sym, leg = self._iid_to_asset[iid_str]
        state    = self._assets[sym]
        close    = float(bar.close)
        bar_ts   = pd.Timestamp(unix_nanos_to_dt(bar.ts_event))

        if self._liveness:
            self._liveness.data_tick(bar_ts)
        elif self._nui:
            try:
                self._nui.report_data_seen(bar_ts)
            except Exception as e:
                self.log.warning(f"[nui] data tick failed: {type(e).__name__}: {e}")

        # Update bar history and latest close
        if leg == "spot":
            state.spot_close = close
            state.spot_history.append(close)
            # Payment-bar-only history for vol computation (correct annualisation)
            if bar_ts.hour in self.config.bar_hours:
                state.payment_spot_history.append(close)
                state.last_spot_payment_ts = bar_ts
        else:
            state.fut_close = close
            state.fut_history.append(close)
            if bar_ts.hour in self.config.bar_hours:
                state.last_fut_payment_ts = bar_ts

        # ── DEBUG: log all payment-hour arrivals for the first 5 unique payment bars ──
        if bar_ts.hour in self.config.bar_hours:
            self.log.debug(
                f"[{sym}][SYNC-DBG] leg={leg}  bar_ts={bar_ts}  tz={bar_ts.tzinfo}  "
                f"last_spot_ts={state.last_spot_payment_ts}  "
                f"last_fut_ts={state.last_fut_payment_ts}  "
                f"pos={state.pos_dir}  hold={state.hold_bars}"
            )

        # Only act on funding-hour bars
        if bar_ts.hour not in self.config.bar_hours:
            return

        # Synchronisation gate: wait until BOTH legs have a bar at this payment timestamp.
        # This prevents double-evaluation (once per leg) and avoids ρ computed from
        # mismatched spot/futures closes when leg arrival order is non-deterministic.
        sync_ok = (state.last_spot_payment_ts == bar_ts and
                   state.last_fut_payment_ts  == bar_ts)
        self.log.debug(
            f"[{sym}][SYNC-GATE] leg={leg}  bar_ts={bar_ts}  sync_ok={sync_ok}  "
            f"last_spot={state.last_spot_payment_ts}  last_fut={state.last_fut_payment_ts}"
        )
        if not sync_ok:
            return

        if not state.is_ready:
            return

        # Warmup gate
        min_bars = self._warmup_bars
        if len(state.spot_history) < min_bars or len(state.fut_history) < min_bars:
            return

        # Trade start gate — per-asset override takes precedence over global gate
        asset_start = self._asset_trade_starts.get(sym, self._trade_start)
        if asset_start and bar_ts < asset_start:
            return

        self._check_pending_close_timeouts()

        # P04 bar-staleness gate — refuse signal/sizing decisions when the
        # current bar is older than `bar_staleness_seconds`. History is
        # still updated above (warmup must complete on backfill replay),
        # but we will not enter or exit a carry on stale data because ρ
        # = κ·log(F/S) becomes meaningless when either leg's close is
        # minutes out of date.
        max_age = getattr(self.config, "bar_staleness_seconds", 300.0)
        age_seconds = time.time() - float(bar_ts.timestamp())
        if age_seconds > max_age:
            self.log.warning(
                f"[{sym}][P04] bar stale age={age_seconds:.1f}s > {max_age:.0f}s "
                f"— signal evaluation skipped  bar_ts={bar_ts}"
            )
            return

        self.log.debug(
            f"[{sym}][EVAL-CALL] bar_ts={bar_ts}  pos_dir={state.pos_dir}  "
            f"hold_bars_before={state.hold_bars}  spot_hist={len(state.spot_history)}  "
            f"fut_hist={len(state.fut_history)}"
        )
        self._evaluate_signal(sym, state, bar_ts)

    # ── Signal evaluation ──────────────────────────────────────────────────────

    # ── Phase 2 sizer helpers ───────────────────────────────────────────────────

    # Binance minimum funding rate floor (0.01%/8h) — matches VBT BINANCE_FLOOR
    _BINANCE_FLOOR = 0.0001

    def _carry_score(self, sym: str, state: AssetState, rho: float) -> float:
        """
        Borrageiro-style carry quality score ∈ [0, 1].

        Uses funding_rate approximation (|ρ|/KAPPA - BINANCE_FLOOR) as carry signal,
        matching VBT Phase 2 which uses (funding_rate - BINANCE_FLOOR) directly.

        IS q10/q90 are computed from ALL payment-bar history (not conditional on
        |ρ| > entry_threshold), so the distribution includes near-zero funding periods.
        This ensures carry_score ≈ 1.0 for moderate-to-high carries, and EXIT_SIZE_ZERO
        fires only when ρ collapses to near-zero (ρ ≈ 15-20%/yr) — matching VBT behaviour.

        carry_score = clip((excess - q10) / (q90 - q10), 0, 1)
          where excess = |ρ|/KAPPA - BINANCE_FLOOR  (funding approximation above floor)
          and   q10/q90 from IS history (ALL payment bars)
        """
        excess = abs(rho) / KAPPA - self._BINANCE_FLOOR   # funding-rate-space carry signal

        # Get IS q10/q90 (pre-supplied takes priority)
        preloaded_is_rho_q90 = self.config.is_rho_q90 or {}
        if sym in preloaded_is_rho_q90:
            # Pre-supplied values must be in funding_rate excess units (%/8h)
            q90 = preloaded_is_rho_q90[sym]
            q10 = 0.0
        elif len(state.rho_history) >= self.config.is_warmup_bars:
            # Online IS: use ALL payment bars (including below-threshold) for realistic distribution
            all_excess = sorted(abs(r) / KAPPA - self._BINANCE_FLOOR for r in state.rho_history)
            if len(all_excess) < 5:
                return 1.0   # too few IS samples — default full size
            idx10 = max(0, int(len(all_excess) * 0.10))
            idx90 = min(len(all_excess) - 1, int(len(all_excess) * 0.90))
            q10, q90 = all_excess[idx10], all_excess[idx90]
        else:
            return 1.0   # IS not warmed up yet — default full size

        denom = q90 - q10
        if denom <= 0:
            return 1.0   # degenerate IS params — default full size
        return max(0.0, min(1.0, (excess - q10) / denom))

    def _vol_score(self, state: AssetState) -> float:
        """
        Volatility quality score ∈ [0, 1].

        vol_score = clip(1 - (rv - vol_floor) / vol_floor, 0, 1)
          rv        = annualised realised vol (vol_lookback_bars payment bars)
          vol_floor = 1.50 (150%/yr — only penalise crash-level vol)

        At rv ≤ vol_floor:    score = 1.0 (normal crypto conditions, no penalty)
        At rv = 2×vol_floor:  score = 0.0 (crash conditions, skip entirely)
        """
        rv = state.realized_vol(self.config.vol_lookback_bars)
        if math.isnan(rv):
            return 1.0   # insufficient history — default full size
        vf = self.config.vol_floor
        return max(0.0, min(1.0, 1.0 - (rv - vf) / vf))

    def _compute_entry_size(self, sym: str, state: AssetState, rho: float) -> float:
        """
        Phase 2 entry size = carry_score × vol_score × max_size.
        Returns 0.0 if size < min_size (entry should be skipped).
        """
        cs = self._carry_score(sym, state, rho)
        vs = self._vol_score(state)
        size = cs * vs * self.config.max_size
        if size < self.config.min_size:
            return 0.0
        return size

    # ── Signal evaluation ──────────────────────────────────────────────────────

    def _evaluate_signal(self, sym: str, state: AssetState,
                         bar_ts: pd.Timestamp) -> None:
        """
        Compute ρ and apply He et al. entry/exit rules.

        Entry:
          ρ > +threshold  → pos_dir = +1  (short futures + long spot)
          ρ < -threshold  → pos_dir = -1  (long futures + short spot)
          Phase 2: additionally gated by carry_score × vol_score ≥ min_size
        Exit:
          pos_dir × ρ ≤ 0  (ρ crosses through 0, He et al. Figure 4)
          Phase 2: also exit if sizer quality drops to 0 after ≥3 payment bars
        """
        if sym in self._pending_closes:
            self.log.debug(f"[{sym}] Skipping signal evaluation while close is pending")
            return

        rho = state.rho
        if math.isnan(rho):
            return

        thresh = self.config.entry_threshold

        # Always record ρ history for IS param estimation (Phase 2)
        if self.config.use_sizer:
            state.rho_history.append(rho)

        # Increment hold counter if in position
        if state.pos_dir != 0:
            old_hold = state.hold_bars
            state.hold_bars += 1
            self.log.debug(
                f"[{sym}][HOLD-INC] bar_ts={bar_ts}  hold_bars: {old_hold} → {state.hold_bars}"
            )

        self.log.debug(
            f"[{sym}] {bar_ts}  ρ={rho*100:.1f}%/yr  "
            f"S={state.spot_close:.4f}  F={state.fut_close:.4f}  "
            f"pos_dir={state.pos_dir}  hold_bars={state.hold_bars}"
        )

        # ── NautilusUI: per-asset ρ + position state ───────────────────────
        if self._nui:
            try:
                self._nui.set_metadata(f"rho_{sym}", f"{rho*100:.1f}%/yr")
                self._nui.set_metadata(f"pos_{sym}", str(state.pos_dir))
                active = sum(1 for s in self._assets.values() if s.pos_dir != 0)
                self._nui.set_metadata("active_positions", active)
                self._nui.set_metadata("last_bar_ts", str(bar_ts))
            except Exception as e:
                self.log.warning(f"[nui] per-bar write failed: {type(e).__name__}: {e}")

        if state.pos_dir == 0:
            # ── Entry ──────────────────────────────────────────────────────
            if rho > thresh or (self.config.both_directions and rho < -thresh):
                pos_dir = +1 if rho > thresh else -1

                # Phase 2 sizer: compute size, skip if below min_size
                if self.config.use_sizer:
                    entry_size = self._compute_entry_size(sym, state, rho)
                    if entry_size == 0.0:
                        cs = self._carry_score(sym, state, rho)
                        vs = self._vol_score(state)
                        self.log.info(
                            f"[{sym}] SKIP (sizer)  ρ={rho*100:.1f}%/yr  "
                            f"carry_score={cs:.3f}  vol_score={vs:.3f}  "
                            f"size={cs*vs*self.config.max_size:.3f} < min={self.config.min_size}"
                        )
                        return
                else:
                    entry_size = self.config.max_size

                direction_str = "short_fut+long_spot" if pos_dir == +1 else "long_fut+short_spot"
                self.log.info(
                    f"[{sym}] ENTRY {pos_dir:+d}  ρ={rho*100:.1f}%/yr  "
                    f"size={entry_size:.3f}×  {direction_str}"
                )
                self._open_carry(sym, state, pos_dir=pos_dir,
                                 entry_size=entry_size, bar_ts=bar_ts)

        else:
            # ── Exit: ρ → 0 (He et al. Figure 4 red line) ─────────────────
            rho_exit = (state.pos_dir == +1 and rho <= 0.0) or \
                       (state.pos_dir == -1 and rho >= 0.0)

            # Phase 2 additional exit: sizer quality dropped to 0 (≥3 bars held)
            size_exit = False
            if self.config.use_sizer and state.hold_bars >= 3:
                current_size = self._compute_entry_size(sym, state, rho)
                if current_size == 0.0:
                    size_exit = True

            if rho_exit or size_exit:
                exit_type = "EXIT_RHO_ZERO" if rho_exit else "EXIT_SIZE_ZERO"
                self.log.info(
                    f"[{sym}] {exit_type}  ρ={rho*100:.1f}%/yr  "
                    f"entry_size={state.entry_size:.3f}  hold={state.hold_bars}bars  "
                    f"(was pos_dir={state.pos_dir})"
                )
                self._close_carry(sym, state, bar_ts=bar_ts)

    # ── Order submission ───────────────────────────────────────────────────────

    def _open_carry(self, sym: str, state: AssetState,
                    pos_dir: int, entry_size: float,
                    bar_ts: pd.Timestamp) -> None:
        """
        Submit dual-leg entry orders (LIMIT maker on both legs).

        pos_dir = +1: SELL futures (short) + BUY spot (long)
        pos_dir = -1: BUY futures (long)  + SELL spot (short)

        entry_size: position multiplier from sizer ∈ [min_size, max_size].
          Phase 1: always 1.0. Phase 2: carry_score × vol_score.
        Both legs scaled by entry_size — delta hedge maintained at all sizes.
        """
        notional = self.config.notional_usdt * entry_size

        # Futures leg
        fut_instrument = self.cache.instrument(state.fut_iid)
        if fut_instrument is None:
            self.log.warning(f"[{sym}] Futures instrument not in cache — skipping entry")
            return

        fut_qty_raw = notional / state.fut_close
        fut_qty     = fut_instrument.make_qty(fut_qty_raw)
        fut_side    = OrderSide.SELL if pos_dir == +1 else OrderSide.BUY
        fut_price   = fut_instrument.make_price(state.fut_close)

        fut_order = self.order_factory.limit(
            instrument_id = state.fut_iid,
            order_side    = fut_side,
            quantity      = fut_qty,
            price         = fut_price,
            time_in_force = TimeInForce.GTC,
            post_only     = False,  # post_only=True always rejected in backtest (bid=ask=close)
        )

        # Spot leg
        spot_instrument = self.cache.instrument(state.spot_iid)
        if spot_instrument is None:
            self.log.warning(f"[{sym}] Spot instrument not in cache — skipping entry")
            return

        spot_qty_raw = notional / state.spot_close
        spot_qty     = spot_instrument.make_qty(spot_qty_raw)
        spot_side    = OrderSide.BUY if pos_dir == +1 else OrderSide.SELL
        spot_price   = spot_instrument.make_price(state.spot_close)

        spot_order = self.order_factory.limit(
            instrument_id = state.spot_iid,
            order_side    = spot_side,
            quantity      = spot_qty,
            price         = spot_price,
            time_in_force = TimeInForce.GTC,
            post_only     = False,
        )

        self.submit_order(fut_order)
        self.submit_order(spot_order)

        # ── BUG-S7-001 fix: do NOT mutate AssetState here ─────────────────────
        # pos_dir / entry_size / hold_bars must only be committed once BOTH legs
        # are confirmed filled by the exchange.  Register a _PendingEntry so that
        # on_order_filled() can track each leg independently and commit atomically.
        #
        # State mutation (previously at this point):
        #   state.pos_dir    = pos_dir      ← moved to on_order_filled()
        #   state.entry_size = entry_size   ← moved to on_order_filled()
        #   state.hold_bars  = 0            ← moved to on_order_filled()
        #
        # NautilusUI report_open_trade call:
        #   Moved to on_order_filled() — report only when the position is real.
        entry_ts  = bar_ts.strftime("%Y-%m-%dT%H:%M:%S")
        direction = "short" if pos_dir == +1 else "long"   # short carry = short fut + long spot

        pending = _PendingEntry(
            intended_pos_dir = pos_dir,
            intended_size    = entry_size,
            fut_client_id    = fut_order.client_order_id,
            spot_client_id   = spot_order.client_order_id,
            entry_ts         = entry_ts,
            spot_entry_px    = state.spot_close,
            fut_entry_px     = state.fut_close,
            notional         = notional,
            direction        = direction,
        )
        self._pending_entries[sym] = pending
        # Reverse-lookup: client_order_id → sym (used in on_order_filled, on_order_rejected)
        self._order_to_pending[str(fut_order.client_order_id)]  = sym
        self._order_to_pending[str(spot_order.client_order_id)] = sym

        self.log.info(
            f"[{sym}] SUBMITTED: fut {fut_side.name} {float(fut_qty):.4f} @ {float(fut_price):.4f}  "
            f"spot {spot_side.name} {float(spot_qty):.4f} @ {float(spot_price):.4f}  "
            f"notional=${notional:.0f}/leg  size={entry_size:.3f}×  "
            f"[awaiting both fills before committing pos_dir]"
        )

    def _close_carry(self, sym: str, state: AssetState,
                     bar_ts: pd.Timestamp) -> None:
        """
        Submit dual-leg exit orders (LIMIT maker on both legs).

        Closes both legs simultaneously when ρ → 0 or sizer quality drops to 0.
        Uses entry_size to compute close quantity (must match opened notional).
        """
        if state.pos_dir == 0:
            return
        if sym in self._pending_closes:
            self.log.debug(f"[{sym}] Close already pending — ignoring duplicate close request")
            return

        # Use the locked entry_size so close qty matches open qty exactly
        notional = self.config.notional_usdt * max(state.entry_size, self.config.min_size)

        # Futures leg (reverse the entry direction)
        fut_instrument = self.cache.instrument(state.fut_iid)
        if fut_instrument is None:
            self.log.warning(f"[{sym}] Futures instrument not in cache — cannot close")
            return

        fut_qty_raw = state.entry_fut_qty if state.entry_fut_qty > 0 else notional / state.fut_close
        fut_qty     = fut_instrument.make_qty(fut_qty_raw)
        fut_side    = OrderSide.BUY if state.pos_dir == +1 else OrderSide.SELL
        fut_price   = fut_instrument.make_price(state.fut_close)

        fut_close_order = self.order_factory.limit(
            instrument_id = state.fut_iid,
            order_side    = fut_side,
            quantity      = fut_qty,
            price         = fut_price,
            time_in_force = TimeInForce.GTC,
            post_only     = False,
        )

        # Spot leg (reverse the entry direction)
        spot_instrument = self.cache.instrument(state.spot_iid)
        if spot_instrument is None:
            self.log.warning(f"[{sym}] Spot instrument not in cache — cannot close")
            return

        spot_qty_raw = state.entry_spot_qty if state.entry_spot_qty > 0 else notional / state.spot_close
        spot_qty     = spot_instrument.make_qty(spot_qty_raw)
        spot_side    = OrderSide.SELL if state.pos_dir == +1 else OrderSide.BUY
        spot_price   = spot_instrument.make_price(state.spot_close)

        spot_close_order = self.order_factory.limit(
            instrument_id = state.spot_iid,
            order_side    = spot_side,
            quantity      = spot_qty,
            price         = spot_price,
            time_in_force = TimeInForce.GTC,
            post_only     = False,
        )

        self.submit_order(fut_close_order)
        self.submit_order(spot_close_order)

        pending = _PendingClose(
            prev_pos_dir=state.pos_dir,
            prev_entry_size=state.entry_size,
            prev_hold_bars=state.hold_bars,
            fut_client_id=str(fut_close_order.client_order_id),
            spot_client_id=str(spot_close_order.client_order_id),
            requested_exit_ts=bar_ts.strftime("%Y-%m-%dT%H:%M:%S"),
            requested_fut_px=state.fut_close,
            requested_spot_px=state.spot_close,
        )
        self._pending_closes[sym] = pending
        self._close_order_to_sym[pending.fut_client_id] = sym
        self._close_order_to_sym[pending.spot_client_id] = sym

        self.log.info(
            f"[{sym}] CLOSE SUBMITTED: fut {fut_side.name} {float(fut_qty):.4f} @ {float(fut_price):.4f}  "
            f"spot {spot_side.name} {float(spot_qty):.4f} @ {float(spot_price):.4f}  "
            f"(pending close for pos_dir={state.pos_dir}  size={state.entry_size:.3f}×)"
        )

    # ── Order events (BUG-S7-001 fix) ──────────────────────────────────────────
    #
    # Three handlers manage two-leg atomicity:
    #   on_order_filled  — marks one leg as filled; commits state when BOTH fill
    #   on_order_rejected — aborts the pending entry; cancels the surviving leg
    #   on_order_denied   — same abort path as rejected (risk-engine denial)
    #
    # Design invariant: AssetState.pos_dir is NEVER set to a non-zero value except
    # inside _commit_pending_entry(), which is only called when both legs are filled.

    def on_order_filled(self, event: OrderFilled) -> None:
        """
        Handle an order fill event.

        For orders that belong to a _PendingEntry (i.e., an in-flight carry open):
          1. Mark the filled leg.
          2. If both legs are now filled → commit the position state atomically.
          3. If only one leg filled → log progress and wait.

        For orders that belong to a _PendingClose (i.e., an in-flight carry exit):
          1. Mark the filled leg.
          2. If both legs are now filled → finalize the close atomically.
          3. If only one leg filled → log progress and wait.
        """
        cid_str = str(event.client_order_id)
        fill_px = float(event.last_px)
        fill_qty = float(event.last_qty)
        side = event.order_side.name

        # Identify asset + leg from instrument_id (always available)
        iid_str = str(event.instrument_id)
        if iid_str not in self._iid_to_asset:
            return
        sym, leg = self._iid_to_asset[iid_str]

        self.log.info(
            f"[{sym}] FILL {leg.upper()} {side} qty={fill_qty:.4f} px={fill_px:.4f}"
        )

        if cid_str in self._close_order_to_sym:
            pending_sym = self._close_order_to_sym[cid_str]
            pending_close = self._pending_closes.get(pending_sym)
            if pending_close is None:
                self._close_order_to_sym.pop(cid_str, None)
                return

            if leg == "fut":
                pending_close.fut_filled = True
                pending_close.fut_fill_qty = fill_qty
                pending_close.fut_fill_px = fill_px
                self.log.debug(f"[{pending_sym}] Close futures leg filled — awaiting spot fill")
            elif leg == "spot":
                pending_close.spot_filled = True
                pending_close.spot_fill_qty = fill_qty
                pending_close.spot_fill_px = fill_px
                self.log.debug(f"[{pending_sym}] Close spot leg filled — awaiting futures fill")

            if pending_close.fut_filled and pending_close.spot_filled:
                self._finalize_pending_close(pending_sym, pending_close)
            return

        # Check if this fill belongs to a pending carry entry
        if cid_str not in self._order_to_pending:
            # Non-pending fill — no state action needed
            return

        pending_sym = self._order_to_pending[cid_str]
        if pending_sym not in self._pending_entries:
            # Stale reverse-lookup entry (already committed or aborted) — ignore
            return

        pending = self._pending_entries[pending_sym]

        # Mark the filled leg
        if cid_str == str(pending.fut_client_id):
            pending.fut_filled = True
            pending.fut_fill_qty = fill_qty
            self.log.debug(f"[{sym}] Futures leg filled — awaiting spot fill")
        elif cid_str == str(pending.spot_client_id):
            pending.spot_filled = True
            pending.spot_fill_qty = fill_qty
            self.log.debug(f"[{sym}] Spot leg filled — awaiting futures fill")

        # Both legs filled → commit state atomically
        if pending.fut_filled and pending.spot_filled:
            self._commit_pending_entry(pending_sym)

    def _commit_pending_entry(self, sym: str) -> None:
        """
        Commit a fully-filled pending carry entry to AssetState.

        Called by on_order_filled() only when both the futures leg AND the spot
        leg of the carry trade have been confirmed filled.

        This is the ONLY place where AssetState.pos_dir is set to a non-zero value.
        """
        pending = self._pending_entries.pop(sym)

        # Remove reverse-lookup entries
        self._order_to_pending.pop(str(pending.fut_client_id),  None)
        self._order_to_pending.pop(str(pending.spot_client_id), None)

        # Commit position state to AssetState
        state = self._assets[sym]
        state.pos_dir    = pending.intended_pos_dir
        state.entry_size = pending.intended_size
        state.hold_bars  = 0
        state.entry_fut_qty = pending.fut_fill_qty
        state.entry_spot_qty = pending.spot_fill_qty

        # Record entry context for close-trade pairing (NUI + diagnostics)
        self._entry_times[sym]  = pending.entry_ts
        self._entry_prices[sym] = (pending.spot_entry_px, pending.fut_entry_px)

        self.log.info(
            f"[{sym}] OPEN CONFIRMED: both legs filled — pos_dir={state.pos_dir}  "
            f"size={state.entry_size:.3f}×  entry_ts={pending.entry_ts}"
        )

        # NautilusUI trade DB — report open trade now that position is real
        if self._nui:
            try:
                self._nui.report_open_trade(
                    symbol       = sym,
                    direction    = pending.direction,
                    entry_price  = pending.fut_entry_px,
                    entry_time   = pending.entry_ts,
                    entry_tag    = f"rho_{pending.intended_pos_dir:+d}",
                    stake_amount = pending.notional,
                )
            except Exception:
                pass

        if self._redis_pub:
            try:
                self._redis_pub.trade_entry(
                    sym       = sym,
                    direction = pending.direction,
                    price     = pending.fut_entry_px,
                )
            except Exception:
                pass

        # PG dual-write (DBA C4): record trade open
        if self._pg:
            entry_ts_pd = pd.Timestamp(pending.entry_ts, tz='UTC')
            self._pg.log_trade_open(
                symbol=sym,
                direction=pending.direction,
                entry_price=pending.fut_entry_px,
                entry_time_ns=int(entry_ts_pd.value),
                strategy_version=self.config.nui_version,
                weight=pending.intended_size,
                dry_run=os.environ.get("STRATEGY_DRY_RUN", "true").lower() == "true",
            )

    def _finalize_pending_close(self, sym: str, pending: _PendingClose) -> None:
        state = self._assets[sym]
        entry_time = self._entry_times.get(sym)
        entry_fut_px = self._entry_prices.get(sym, (0.0, 0.0))[1]
        requested_fut_px = getattr(pending, "requested_fut_px", 0.0)
        requested_exit_ts = getattr(pending, "requested_exit_ts", "")
        exit_reason = getattr(pending, "exit_reason", "rho_zero")
        exit_price = pending.fut_fill_px or requested_fut_px or state.fut_close
        exit_ts = requested_exit_ts or pd.Timestamp.utcnow().strftime("%Y-%m-%dT%H:%M:%S")
        direction = "short" if pending.prev_pos_dir == +1 else "long"
        pnl_pct = (
            (exit_price - entry_fut_px) / entry_fut_px * pending.prev_pos_dir * -1
            if entry_fut_px else 0.0
        )

        state.pos_dir = 0
        state.entry_size = 0.0
        state.hold_bars = 0
        state.entry_fut_qty = 0.0
        state.entry_spot_qty = 0.0

        self._pending_closes.pop(sym, None)
        for cid, owner in list(self._close_order_to_sym.items()):
            if owner == sym:
                self._close_order_to_sym.pop(cid, None)

        self.log.info(f"[{sym}] CLOSE CONFIRMED: both legs filled — pos_dir reset to 0")

        if self._nui and entry_time:
            try:
                self._nui.report_closed_trade(
                    symbol=sym,
                    direction=direction,
                    entry_price=entry_fut_px,
                    exit_price=exit_price,
                    entry_time=entry_time,
                    exit_time=exit_ts,
                    pnl_pct=pnl_pct,
                    hold_bars=pending.prev_hold_bars,
                    reason=exit_reason,
                )
            except Exception:
                pass

        if self._redis_pub:
            try:
                self._redis_pub.trade_exit(
                    sym=sym,
                    direction=direction,
                    entry_price=entry_fut_px,
                    exit_price=exit_price,
                    pnl_pct=pnl_pct,
                    reason=exit_reason,
                    hold_bars=pending.prev_hold_bars,
                )
            except Exception:
                pass

        if self._pg and entry_time:
            try:
                entry_ts_pd = pd.Timestamp(entry_time, tz='UTC')
                exit_ts_pd = pd.Timestamp(exit_ts, tz='UTC')
                self._pg.log_trade_close(
                    symbol=sym,
                    entry_time_ns=int(entry_ts_pd.value),
                    exit_price=exit_price,
                    exit_time_ns=int(exit_ts_pd.value),
                    exit_reason=exit_reason,
                    pnl_pct=pnl_pct,
                )
            except Exception:
                pass

        self._entry_times.pop(sym, None)
        self._entry_prices.pop(sym, None)

    def _submit_close_fallback(self, sym: str, pending: _PendingClose,
                               leg: str, reason: str) -> None:
        state = self._assets.get(sym)
        if state is None:
            return

        if leg == "fut":
            instrument = self.cache.instrument(state.fut_iid)
            if instrument is None:
                self.log.error(f"[{sym}] CRITICAL: futures instrument unavailable during {reason} fallback")
                return
            old_cid = pending.fut_client_id
            current_px = state.fut_close
            stored_qty = state.entry_fut_qty
            close_side = OrderSide.BUY if pending.prev_pos_dir == +1 else OrderSide.SELL
            instrument_id = state.fut_iid
        else:
            instrument = self.cache.instrument(state.spot_iid)
            if instrument is None:
                self.log.error(f"[{sym}] CRITICAL: spot instrument unavailable during {reason} fallback")
                return
            old_cid = pending.spot_client_id
            current_px = state.spot_close
            stored_qty = state.entry_spot_qty
            close_side = OrderSide.SELL if pending.prev_pos_dir == +1 else OrderSide.BUY
            instrument_id = state.spot_iid

        fallback_qty_raw = stored_qty
        if fallback_qty_raw <= 0.0:
            notional = self.config.notional_usdt * max(pending.prev_entry_size, self.config.min_size)
            fallback_qty_raw = notional / current_px if current_px > 0 else 0.0
        if fallback_qty_raw <= 0.0:
            self.log.error(f"[{sym}] CRITICAL: unable to compute {leg} close fallback quantity")
            return

        open_order = self.cache.order(old_cid)
        if open_order is not None and open_order.is_open:
            try:
                self.cancel_order(open_order)
            except Exception as exc:
                self.log.warning(f"[{sym}] Failed to cancel stale {leg} close order {old_cid}: {exc}")

        fallback_order = self.order_factory.market(
            instrument_id=instrument_id,
            order_side=close_side,
            quantity=instrument.make_qty(fallback_qty_raw),
            time_in_force=TimeInForce.GTC,
        )
        self.submit_order(fallback_order)

        self._close_order_to_sym.pop(old_cid, None)
        new_cid = str(fallback_order.client_order_id)
        self._close_order_to_sym[new_cid] = sym
        pending.created_ts = time.monotonic()
        if leg == "fut":
            pending.fut_client_id = new_cid
        else:
            pending.spot_client_id = new_cid

        self.log.warning(
            f"[{sym}] Close {leg} fallback submitted as market order ({reason}): {new_cid}"
        )

    def _check_pending_close_timeouts(self) -> None:
        now = time.monotonic()
        for sym, pending in list(self._pending_closes.items()):
            if (pending.fut_filled and pending.spot_filled) or (now - pending.created_ts) <= 600:
                continue

            self.log.error(
                f"[{sym}] Pending close timeout after {now - pending.created_ts:.0f}s — escalating to market fallback"
            )
            if not pending.fut_filled:
                self._submit_close_fallback(sym, pending, "fut", "TIMEOUT")
            if not pending.spot_filled:
                self._submit_close_fallback(sym, pending, "spot", "TIMEOUT")

    def _abort_pending_entry(self, sym: str, reason: str) -> None:
        """
        Abort a pending carry entry because one leg was rejected or denied.

        Cancels the surviving (non-rejected) leg if still open to prevent a
        half-filled, unhedged position.  Clears all pending tracking state.

        Called by on_order_rejected() and on_order_denied().
        """
        if sym not in self._pending_entries:
            return
        pending = self._pending_entries.pop(sym)

        # Remove reverse-lookup entries
        self._order_to_pending.pop(str(pending.fut_client_id),  None)
        self._order_to_pending.pop(str(pending.spot_client_id), None)

        self.log.warning(
            f"[{sym}] ENTRY ABORTED ({reason}): "
            f"fut_filled={pending.fut_filled}  spot_filled={pending.spot_filled}  "
            f"— cancelling surviving open leg to prevent unhedged exposure"
        )

        # Cancel the leg that has NOT yet filled (the surviving open order)
        # cache.order() returns None if the order is no longer in the cache
        for cid in (pending.fut_client_id, pending.spot_client_id):
            order = self.cache.order(cid)
            if order is not None and order.is_open:
                try:
                    self.cancel_order(order)
                    self.log.info(f"[{sym}] Cancel submitted for surviving leg {cid}")
                except Exception as exc:
                    self.log.error(
                        f"[{sym}] Failed to cancel surviving leg {cid}: {exc}  "
                        f"— manual intervention required to close unhedged leg"
                    )

        # P0-3 (2026-03-23): Close any leg that was already FILLED when the abort fires.
        # If fut_filled=True but spot was rejected/denied, the futures position is naked.
        # Submit a market close order immediately to flatten the unhedged exposure.
        state = self._assets.get(sym)
        if state is None:
            return

        if pending.fut_filled and not pending.spot_filled:
            # Futures leg filled, spot leg did NOT fill — close the futures leg.
            self.log.error(
                f"[{sym}] UNHEDGED LEG DETECTED (futures filled, spot not) — "
                f"submitting market close for futures leg. Manual review required."
            )
            fut_instrument = self.cache.instrument(state.fut_iid)
            if fut_instrument is not None:
                try:
                    close_side = OrderSide.SELL if pending.intended_pos_dir == +1 else OrderSide.BUY
                    notional   = self.config.notional_usdt * max(pending.intended_size, self.config.min_size)
                    qty_raw    = pending.fut_fill_qty or (notional / state.fut_close if state.fut_close > 0 else 0.0)
                    close_qty  = fut_instrument.make_qty(qty_raw)
                    close_order = self.order_factory.market(
                        instrument_id = state.fut_iid,
                        order_side    = close_side,
                        quantity      = close_qty,
                        time_in_force = TimeInForce.GTC,
                    )
                    self.submit_order(close_order)
                    self.log.warning(
                        f"[{sym}] Futures close market order submitted: "
                        f"{close_side.name} {float(close_qty):.4f}"
                    )
                except Exception as exc:
                    self.log.error(
                        f"[{sym}] CRITICAL: Failed to submit futures close: {exc}  "
                        f"— MANUAL INTERVENTION REQUIRED: unhedged futures position remains open"
                    )
            else:
                self.log.error(
                    f"[{sym}] CRITICAL: Futures instrument not in cache — "
                    f"MANUAL INTERVENTION REQUIRED: unhedged futures position remains open"
                )

        elif pending.spot_filled and not pending.fut_filled:
            # Spot leg filled, futures leg did NOT fill — close the spot leg.
            self.log.error(
                f"[{sym}] UNHEDGED LEG DETECTED (spot filled, futures not) — "
                f"submitting market close for spot leg. Manual review required."
            )
            spot_instrument = self.cache.instrument(state.spot_iid)
            if spot_instrument is not None:
                try:
                    close_side = OrderSide.SELL if pending.intended_pos_dir == +1 else OrderSide.BUY
                    notional   = self.config.notional_usdt * max(pending.intended_size, self.config.min_size)
                    qty_raw    = pending.spot_fill_qty or (notional / state.spot_close if state.spot_close > 0 else 0.0)
                    close_qty  = spot_instrument.make_qty(qty_raw)
                    close_order = self.order_factory.market(
                        instrument_id = state.spot_iid,
                        order_side    = close_side,
                        quantity      = close_qty,
                        time_in_force = TimeInForce.GTC,
                    )
                    self.submit_order(close_order)
                    self.log.warning(
                        f"[{sym}] Spot close market order submitted: "
                        f"{close_side.name} {float(close_qty):.4f}"
                    )
                except Exception as exc:
                    self.log.error(
                        f"[{sym}] CRITICAL: Failed to submit spot close: {exc}  "
                        f"— MANUAL INTERVENTION REQUIRED: unhedged spot position remains open"
                    )
            else:
                self.log.error(
                    f"[{sym}] CRITICAL: Spot instrument not in cache — "
                    f"MANUAL INTERVENTION REQUIRED: unhedged spot position remains open"
                )

    def on_order_rejected(self, event: OrderRejected) -> None:
        """
        Handle exchange rejection of a submitted order.

        If the rejected order belongs to a pending carry entry, abort the entry:
        cancel the surviving leg and clear all pending state.  AssetState.pos_dir
        remains 0 (the position was never committed).
        """
        cid_str = str(event.client_order_id)
        if cid_str in self._close_order_to_sym:
            sym = self._close_order_to_sym[cid_str]
            pending = self._pending_closes.get(sym)
            reason_str = str(event.reason) if hasattr(event, "reason") else "REJECTED"
            self.log.error(
                f"[{sym}] Close order REJECTED: client_order_id={cid_str}  reason={reason_str}"
            )
            if pending is not None:
                if cid_str == pending.fut_client_id:
                    self._submit_close_fallback(sym, pending, "fut", f"REJECTED({reason_str})")
                elif cid_str == pending.spot_client_id:
                    self._submit_close_fallback(sym, pending, "spot", f"REJECTED({reason_str})")
            return
        if cid_str not in self._order_to_pending:
            return  # Not a pending entry order — nothing to do

        sym = self._order_to_pending[cid_str]
        reason_str = str(event.reason) if hasattr(event, "reason") else "REJECTED"
        self.log.error(
            f"[{sym}] Order REJECTED: client_order_id={cid_str}  reason={reason_str}"
        )
        self._abort_pending_entry(sym, reason=f"REJECTED({reason_str})")
        from strategies._binance_error_classifier import notify_rejection
        notify_rejection(event, self._redis_pub)

    def on_order_denied(self, event: OrderDenied) -> None:
        """
        Handle risk-engine denial of an order before submission.

        If the denied order belongs to a pending carry entry, abort the entry:
        cancel any surviving submitted leg and clear all pending state.
        """
        cid_str = str(event.client_order_id)
        if cid_str in self._close_order_to_sym:
            sym = self._close_order_to_sym[cid_str]
            pending = self._pending_closes.get(sym)
            reason_str = str(event.reason) if hasattr(event, "reason") else "DENIED"
            self.log.error(
                f"[{sym}] Close order DENIED: client_order_id={cid_str}  reason={reason_str}"
            )
            if pending is not None:
                if cid_str == pending.fut_client_id:
                    self._submit_close_fallback(sym, pending, "fut", f"DENIED({reason_str})")
                elif cid_str == pending.spot_client_id:
                    self._submit_close_fallback(sym, pending, "spot", f"DENIED({reason_str})")
            return
        if cid_str not in self._order_to_pending:
            return  # Not a pending entry order — nothing to do

        sym = self._order_to_pending[cid_str]
        reason_str = str(event.reason) if hasattr(event, "reason") else "DENIED"
        self.log.error(
            f"[{sym}] Order DENIED: client_order_id={cid_str}  reason={reason_str}"
        )
        self._abort_pending_entry(sym, reason=f"DENIED({reason_str})")
        from strategies._binance_error_classifier import notify_rejection
        notify_rejection(event, self._redis_pub)

    def on_order_canceled(self, event: OrderCanceled) -> None:
        """
        P05 — handle venue-side order cancellations.

        Cancels arrive for several reasons: post-only maker rejected on
        crossed book, TIF expiry, partial-IOC tail cancels, operator-
        initiated cancels, or cancels our own `_abort_pending_entry`
        cascaded via `self.cancel_order(...)`. We route cancels through
        the same cleanup paths as rejected/denied:

        - Entry-leg cancel → `_abort_pending_entry` to flatten any
          already-filled counter-leg and clear shadow state.
        - Close-leg cancel → `_submit_close_fallback` so the carry does
          not get stranded with a missed reduce-only exit. If the
          already-cancelled order was the one our own fallback path
          cancelled, the fallback is a no-op because pending's new
          client_id has already replaced the old one.
        """
        cid_str = str(event.client_order_id)
        if cid_str in self._close_order_to_sym:
            sym = self._close_order_to_sym[cid_str]
            pending = self._pending_closes.get(sym)
            self.log.warning(
                f"[{sym}] Close order CANCELED: client_order_id={cid_str}"
            )
            if pending is not None:
                if cid_str == pending.fut_client_id:
                    self._submit_close_fallback(sym, pending, "fut", "CANCELED")
                elif cid_str == pending.spot_client_id:
                    self._submit_close_fallback(sym, pending, "spot", "CANCELED")
            return
        if cid_str not in self._order_to_pending:
            # Unknown cid — could be from a pre-restart order whose
            # shadow state never rehydrated. Fall back to the NT cache
            # so at least the sym is logged.
            order = self.cache.order(event.client_order_id)
            if order is not None:
                iid_str = str(order.instrument_id)
                sym_leg = self._iid_to_asset.get(iid_str)
                if sym_leg is not None:
                    self.log.warning(
                        f"[{sym_leg[0]}] Unknown-cid cancel via cache: "
                        f"client_order_id={cid_str} leg={sym_leg[1]}"
                    )
            return

        sym = self._order_to_pending[cid_str]
        self.log.warning(
            f"[{sym}] Entry order CANCELED: client_order_id={cid_str}"
        )
        self._abort_pending_entry(sym, reason="CANCELED")

    def on_order_expired(self, event: OrderExpired) -> None:
        """P05 — TIF-expired orders share the cancel cleanup path."""
        cid_str = str(event.client_order_id)
        if cid_str in self._close_order_to_sym:
            sym = self._close_order_to_sym[cid_str]
            pending = self._pending_closes.get(sym)
            self.log.warning(
                f"[{sym}] Close order EXPIRED: client_order_id={cid_str}"
            )
            if pending is not None:
                if cid_str == pending.fut_client_id:
                    self._submit_close_fallback(sym, pending, "fut", "EXPIRED")
                elif cid_str == pending.spot_client_id:
                    self._submit_close_fallback(sym, pending, "spot", "EXPIRED")
            return
        if cid_str not in self._order_to_pending:
            return
        sym = self._order_to_pending[cid_str]
        self.log.warning(
            f"[{sym}] Entry order EXPIRED: client_order_id={cid_str}"
        )
        self._abort_pending_entry(sym, reason="EXPIRED")

    def on_order_cancel_rejected(self, event: OrderCancelRejected) -> None:
        """
        P05 — the venue refused our cancel request.

        Semantic: the original order is still in whatever state it was
        (typically FILLED-between-cancel-submit-and-arrival, or already
        terminal). We do NOT clean up shadow state — doing so would
        make the caller believe the order is gone when it might have
        just filled. Log loudly so ops can reconcile if a manual
        position flip is needed.
        """
        cid_str = str(event.client_order_id)
        sym = (self._close_order_to_sym.get(cid_str)
               or self._order_to_pending.get(cid_str))
        reason_str = str(getattr(event, "reason", "UNKNOWN"))
        self.log.error(
            f"[{sym or '?'}] Cancel REJECTED by venue: client_order_id={cid_str} "
            f"reason={reason_str} — shadow state preserved; manual reconcile if "
            f"the order subsequently filled or terminally failed"
        )

    # ── Diagnostics ────────────────────────────────────────────────────────────

    def _rehydrate_pending_from_cache(self) -> None:
        """
        G9 — seed _pending_entries / _pending_closes from NT cache.

        Called once at the end of ``on_start`` after the asset map is
        built. Iterates `self.cache.orders(strategy_id=self.id)` and
        filters to still-open orders (`order.is_open`). For each live
        order:

        - `is_reduce_only=True`  → close leg
        - `is_reduce_only=False` → entry leg

        Pairs legs by base symbol and per-leg side (fut_iid / spot_iid)
        to best-effort rebuild the pending dataclasses. Any ambiguity
        is resolved by taking the most-recent order per (sym, leg) and
        logging a WARNING that manual reconcile may be required.
        """
        # orders(strategy_id=…) may not be available on older NT; fall
        # back to orders_open() filtered by instrument. Both are
        # guaranteed non-None on handler entry by NT's event pipeline.
        try:
            orders = list(self.cache.orders(strategy_id=self.id))
        except TypeError:
            # Some NT versions don't accept strategy_id kwarg here.
            orders = [o for o in self.cache.orders()
                      if getattr(o, "strategy_id", None) == self.id]

        live = [o for o in orders if getattr(o, "is_open", False)]
        if not live:
            self.log.info("[G9] No open orders in cache — fresh start")
            return

        # Group orders by (sym, leg, is_reduce_only) so we can pair
        # the two entry legs or the two close legs per symbol.
        # Shape: {(sym, "entry"|"close"): {"fut": cid, "spot": cid}}
        paired: dict[tuple[str, str], dict[str, str]] = {}

        for order in live:
            iid_str = str(order.instrument_id)
            sym_leg = self._iid_to_asset.get(iid_str)
            if sym_leg is None:
                self.log.warning(
                    f"[G9] Open order for unmapped instrument {iid_str} — skipping"
                )
                continue
            sym, leg = sym_leg
            kind = "close" if getattr(order, "is_reduce_only", False) else "entry"
            cid = str(order.client_order_id)
            paired.setdefault((sym, kind), {})[leg] = cid

        rehydrated_entries = 0
        rehydrated_closes = 0

        for (sym, kind), legs in paired.items():
            if kind == "entry":
                fut_cid = legs.get("fut", "")
                spot_cid = legs.get("spot", "")
                pending = _PendingEntry(
                    intended_pos_dir=0,
                    intended_size=0.0,
                    fut_client_id=ClientOrderId(fut_cid) if fut_cid else ClientOrderId("rehydrate-missing-fut"),
                    spot_client_id=ClientOrderId(spot_cid) if spot_cid else ClientOrderId("rehydrate-missing-spot"),
                    entry_ts="rehydrated",
                )
                self._pending_entries[sym] = pending
                if fut_cid:
                    self._order_to_pending[fut_cid] = sym
                if spot_cid:
                    self._order_to_pending[spot_cid] = sym
                rehydrated_entries += 1
                self.log.warning(
                    f"[{sym}][G9] Rehydrated PENDING ENTRY from cache — "
                    f"fut={fut_cid or 'MISSING'} spot={spot_cid or 'MISSING'} — "
                    f"intended_pos_dir/size unknown; MANUAL VERIFICATION REQUIRED"
                )
            else:  # close
                fut_cid = legs.get("fut", "")
                spot_cid = legs.get("spot", "")
                pending = _PendingClose(
                    prev_pos_dir=0,
                    prev_entry_size=0.0,
                    prev_hold_bars=0,
                    fut_client_id=fut_cid,
                    spot_client_id=spot_cid,
                    requested_exit_ts="rehydrated",
                    exit_reason="rehydrated_on_start",
                )
                self._pending_closes[sym] = pending
                if fut_cid:
                    self._close_order_to_sym[fut_cid] = sym
                if spot_cid:
                    self._close_order_to_sym[spot_cid] = sym
                rehydrated_closes += 1
                self.log.warning(
                    f"[{sym}][G9] Rehydrated PENDING CLOSE from cache — "
                    f"fut={fut_cid or 'MISSING'} spot={spot_cid or 'MISSING'} — "
                    f"prev_pos_dir/size unknown; MANUAL VERIFICATION REQUIRED"
                )

        self.log.info(
            f"[G9] Rehydrated {rehydrated_entries} pending entry/entries + "
            f"{rehydrated_closes} pending close(s) from NT cache"
        )

    def on_dispose(self) -> None:
        """Log final position summary."""
        self.log.info("── FundingRateArb_Cnc_P1 Final Position Summary ──")
        for sym, state in self._assets.items():
            rho = state.rho
            rho_str = f"{rho*100:.1f}%/yr" if not math.isnan(rho) else "N/A"
            self.log.info(
                f"  [{sym}] pos_dir={state.pos_dir}  ρ={rho_str}  "
                f"S={state.spot_close:.4f}  F={state.fut_close:.4f}"
            )

    def status(self) -> str:
        """Return a one-line status string for monitoring."""
        parts = []
        for sym, state in self._assets.items():
            rho = state.rho
            rho_str = f"{rho*100:.0f}%" if not math.isnan(rho) else "?"
            sz_str  = f",sz={state.entry_size:.2f}" if state.pos_dir != 0 else ""
            parts.append(f"{sym}:dir={state.pos_dir}{sz_str},ρ={rho_str}")
        return "  ".join(parts)
