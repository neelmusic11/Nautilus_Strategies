"""
MyStrategy_NT.py — NautilusTrader strategy template.

This is a minimal working skeleton for a new NautilusTrader strategy.
Copy this file + config.yaml to your strategy folder, rename, and implement.

NAMING CONVENTION (revised 2026-04-16):
  Live strategy files use BARE names (no prefixes). Example layout:
    strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py
    strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py
    strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py
  - The S{N} number lives in the FOLDER name, not the Python module. One
    module per strategy slot — no siblings.
  - `Copy_`-prefixed files are FORBIDDEN. The S1 V1C sibling-divergence
    incident (Apr 2026) proved Copy_ causes silent file-vs-config drift.
    Pre-existing Copy_*.py files are archived under `<slot>/archived/`.
  - When renaming, update the `strategy_path` AND `config_path` in the
    matching config yaml in lockstep — otherwise tests fail (see
    tests/test_s{N}_..._regressions.py).

New strategy = 2 files:
  1. This file      — Strategy subclass + StrategyConfig (signal logic)
  2. config.yaml    — all parameters + 3 runner fields

Launch:
  python run.py --config path/to/config.yaml --dry-run

Architecture:
  - MyNTConfig: declares all strategy parameters (msgspec frozen Struct)
  - MyNTStrategy: NautilusTrader Strategy subclass
    - on_start()  — subscribe bars, load historical data, init state
    - on_bar()    — your signal logic (entry/exit decisions)
    - on_event()  — handle order fills, rejects, position events
    - on_stop()   — graceful shutdown, persist state

The universal runner (run.py) handles ALL boilerplate:
  - CLI parsing (--dry-run / --demo / --testnet / --live)
  - Binance API credentials (Docker secrets / env vars)
  - TradingNode construction (data + exec clients)
  - Account types (futures / spot / dual)
  - NautilusUI integration (nui_* fields injected automatically)

You only write signal logic. Nothing else.
"""
from __future__ import annotations

import logging
from pathlib import Path

from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import BarAggregation, PriceType
from nautilus_trader.model.data import BarSpecification
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.trading.strategy import Strategy

log = logging.getLogger(__name__)

# Health file — NautilusTrader HEALTHCHECK reads this timestamp.
# Write it periodically (every bar) to prove the strategy is alive.
HEALTH_FILE = Path("/tmp/my_strategy_health")


# ══════════════════════════════════════════════════════════════════════════════
# SECTION A — Configuration
# ══════════════════════════════════════════════════════════════════════════════

class MyNTConfig(StrategyConfig, frozen=True):
    """
    Strategy configuration — all fields defined here.

    Values come from config.yaml -> strategy: section.
    The runner also injects: dry_run, nui_db_path, nui_strategy_id,
    nui_display_name, nui_version, nui_mode.

    Add your strategy-specific parameters below.
    Use frozen=True (immutable after construction) for safety.
    """
    # ── Universe ──────────────────────────────────────────────────────────
    universe: tuple[str, ...] = ()

    # ── DB paths ──────────────────────────────────────────────────────────
    db_path: str = ""
    trades_db_path: str = ""

    # ── Execution ─────────────────────────────────────────────────────────
    initial_equity: float = 10_000.0
    dry_run: bool = True

    # ── Your strategy parameters ──────────────────────────────────────────
    timeframe: str = "6h"
    # my_param_1: int = 42
    # my_param_2: float = 0.05

    # ── CID sequence recovery (G1 / K-07) ─────────────────────────────────
    # Set True if this strategy mints structured ClientOrderIds of shape
    # `{PREFIX}-{sym}-{seq}` and keeps an in-memory `_order_seq` counter.
    # Strategies using NT-auto CIDs should leave this False — NT already
    # deduplicates its own CIDs on restore.
    seq_recovery_enabled: bool = False

    # ── Risk-state persistence (P02 / G4) ─────────────────────────────────
    # When True, drawdown HWM baselines (_peak_equity, optionally _halted)
    # are persisted to Redis so a container restart does not reset the
    # drawdown circuit breaker. Default False = bit-identical to no-Redis
    # behavior. See strategies/shared/risk_state.py for the helper.
    risk_state_persistence_enabled: bool = False

    # ── Margin-ratio liquidation gate (G8 / F16.4) ────────────────────────
    # When True, the strategy's entry builder calls
    # ``shared.futures_risk.margin_ratio_ok(...)`` before submitting a
    # futures order, blocking the entry if opening it would drop free
    # margin below ``margin_buffer * equity``. Default False = zero runtime
    # change — same call path as before the gate was added.
    margin_gate_enabled: bool = False
    margin_buffer: float = 0.30
    leverage: float = 10.0

    # ── NautilusUI (injected by runner — do not set in YAML strategy:) ────
    nui_db_path: str = ""
    nui_strategy_id: str = ""
    nui_display_name: str = ""
    nui_version: str = "1.0.0"
    nui_mode: str = "dry"
    nui_heartbeat_interval_m: int = 3

    # ── UPL-1 live uPnL / mark-price stream (runner-injected from nui:) ──
    # Drives the C9.9 UPNL_TICK Redis stream consumed by NUI + Telegram.
    # `nui_upnl_stream_interval_ms` is a DISPLAY throttle upper bound; the
    # underlying venue mark-price cadence is faster (Binance futures: 1 Hz).
    # See on_start() + on_mark_price() below for the NT-native adoption guide.
    nui_upnl_stream_enabled: bool = True
    nui_upnl_stream_interval_ms: int = 5000


# ══════════════════════════════════════════════════════════════════════════════
# SECTION B — Strategy
# ══════════════════════════════════════════════════════════════════════════════

class MyNTStrategy(Strategy):
    """
    NautilusTrader Strategy subclass — your signal logic goes here.

    Lifecycle:
      1. __init__()   — called once, store config, init instance variables
      2. on_start()   — subscribe to bars, load historical data
      3. on_bar()     — called every new bar — YOUR SIGNAL LOGIC
      4. on_event()   — order fills, rejects, position updates
      5. on_stop()    — graceful shutdown
    """

    def __init__(self, config: MyNTConfig) -> None:
        super().__init__(config)
        self.config = config

        # NTI-036: track all subscribed BarTypes so on_stop() can unsubscribe them.
        # Always use _subscribe_bars() below instead of self.subscribe_bars() directly.
        self._subscribed_bar_types: list = []

        # ── NautilusUI dashboard client ───────────────────────────────────
        # IMPORTANT: always pass initial_equity so the SDK can detect config
        # edits and reset equity_peak atomically (capital-truth-source fix).
        # data_interval_s: set to your bar interval in seconds (e.g. 21600 for 6h,
        # 300 for 5m). Used by NUI to detect stale data.
        self._nui_client = None
        if config.nui_db_path:
            try:
                from sdk.client import NautilusUIClient
                self._nui_client = NautilusUIClient(
                    strategy_id=config.nui_strategy_id,
                    display_name=config.nui_display_name,
                    version=config.nui_version,
                    mode=config.nui_mode,
                    db_path=config.nui_db_path,
                    trades_db_path=getattr(config, 'trades_db_path', ''),
                    venue="BINANCE",
                    poll_interval_s=config.nui_heartbeat_interval_m * 60,
                    data_interval_s=21600,  # TODO: set to your bar interval in seconds
                    initial_equity=float(config.initial_equity),
                )
            except Exception as exc:
                log.warning("NUI client init failed: %s", exc)

    # ── Lifecycle ─────────────────────────────────────────────────────────

    def _subscribe_bars(self, bar_type) -> None:
        """
        Subscribe to bars and record the BarType for teardown (NTI-036).
        Use this instead of self.subscribe_bars() directly so on_stop() can
        unsubscribe cleanly without needing to reconstruct every BarType.
        """
        self.subscribe_bars(bar_type)
        self._subscribed_bar_types.append(bar_type)

    def on_start(self) -> None:
        """Subscribe to bars and load initial state."""
        self.log.info(f"Starting {self.config.nui_display_name}")
        self.log.info(f"Universe: {len(self.config.universe)} symbols")
        self.log.info(f"Mode: {self.config.nui_mode}")

        # ── CID sequence recovery (G1 / K-07) ──────────────────────────────
        # Reseed `_order_seq` from the NT cache so structured CIDs don't
        # collide with pre-restart submits that the cache replayed. Only
        # activate in strategies that mint structured CIDs of shape
        # `{PREFIX}-{sym}-{seq}`.
        #
        # from strategies.shared.seq_recovery import (
        #     recover_max_order_seq,
        #     prefix_sym_seq_parser,
        # )
        # self._order_seq: dict[str, int] = {sym: 0 for sym in self.config.universe}
        # if self.config.seq_recovery_enabled:
        #     parse = prefix_sym_seq_parser("MYSTRAT-LENTRY", "MYSTRAT-SENTRY")
        #     seeds = recover_max_order_seq(self, parse_cid=parse)
        #     for sym, max_seq in seeds.items():
        #         self._order_seq[sym] = max_seq + 1
        #     self.log.info(f"seq_recovery seeded {len(seeds)} symbols: {seeds}")

        # ── Risk-state persistence (P02 / G4) ──────────────────────────────
        # Rehydrate the drawdown HWM (_peak_equity) from Redis so a restart
        # does not reset the drawdown circuit-breaker baseline. Pair with
        # `save_peak(nui_strategy_id, _new_peak)` at every HWM advance site.
        # `load_peak` is fail-safe: Redis down or key missing → fallback.
        # Strategies with a halted-state circuit breaker (e.g. S6) should
        # also import / call load_halted / save_halted; long-only DCA-style
        # strategies (e.g. S11) persist peak only.
        #
        # from strategies.shared.risk_state import load_peak, save_peak
        # self._peak_equity: float = self.config.initial_equity
        # if self.config.risk_state_persistence_enabled:
        #     sid = self.config.nui_strategy_id
        #     old_peak = self._peak_equity
        #     self._peak_equity = load_peak(sid, fallback=self.config.initial_equity)
        #     self.log.info(
        #         f"[risk_state] peak rehydrated: {old_peak:,.2f} -> {self._peak_equity:,.2f}"
        #     )
        #
        # Then at every HWM-advance site (dry-run exit, live-fill exit):
        # _new_peak = max(self._peak_equity, self._equity)
        # if self.config.risk_state_persistence_enabled and _new_peak > self._peak_equity:
        #     save_peak(self.config.nui_strategy_id, _new_peak)
        # self._peak_equity = _new_peak

        # ── UPL-1 live uPnL / LTP — native mark-price subscription ─────────
        # Drives the UPNL_TICK Redis stream consumed by NUI + Telegram. Uses
        # NT-native `subscribe_mark_prices` (Binance futures WS
        # `@markPrice@1s`, see adapters/binance/data.py:443) + `on_mark_price`
        # handler — NO custom timer, NO REST polling, NO ccxt client.
        #
        # Hard rules (enforced by _preflight.py on startup):
        #   1. Subscribe for EVERY instrument you subscribe bars for.
        #      Asymmetry fails startup — you cannot stream uPnL for an
        #      instrument whose mark price you never asked for.
        #   2. Freshness contract: positions with missing or stale marks
        #      MUST be omitted from UPNL_TICK, NEVER backfilled to
        #      `avg_px_open` or a 6-hour bar close. No number is strictly
        #      better than a wrong number on the live-trading dashboard.
        #   3. `nui_upnl_stream_interval_ms` is a DISPLAY throttle. Mark
        #      events arrive at 1 Hz; the streamer coalesces to this cap.
        #
        # from strategies.shared.upnl_stream import UpnlStreamer
        # self._upnl_streamer = UpnlStreamer(
        #     strategy_id=config.nui_strategy_id,
        #     venue="BINANCE",
        #     redis_pub=None,  # deprecated: notifications are trigger-driven
        #     enabled=config.nui_upnl_stream_enabled,
        #     min_interval_ms=config.nui_upnl_stream_interval_ms,
        # )
        # self._latest_mark: dict = {}  # InstrumentId -> float
        # for sym in self.config.universe:
        #     iid = InstrumentId.from_str(f"{sym}USDT-PERP.BINANCE")
        #     self.subscribe_mark_prices(iid)
        #     self._instrument_ids[sym] = iid  # for on_stop unsubscribe

        # TODO: Subscribe to bars for your universe via _subscribe_bars() (NTI-036)
        # Example for 6h futures bars:
        #
        # bar_spec = BarSpecification(6, BarAggregation.HOUR, PriceType.LAST)
        # for sym in self.config.universe:
        #     iid = InstrumentId.from_str(f"{sym}USDT-PERP.BINANCE")
        #     self._subscribe_bars(BarType(iid, bar_spec))  # <-- use _subscribe_bars, not subscribe_bars
        #     self.log.info(f"Subscribed: {iid}")

        # ── Dynamic futures risk (futures strategies only) ────────────────
        # Set per-symbol leverage + margin type the moment a coin enters the
        # active universe. Without this, Binance applies its account-side
        # default (testnet: 20x CROSS), which breaks 1x position sizing.
        # Safe to call on every bar — idempotent, cached per (symbol, lev, mt).
        #
        # from strategies.shared.futures_risk import set_symbol_leverage
        # for sym in self.config.universe:
        #     exch_sym = {"PEPE": "1000PEPE"}.get(sym, sym) + "USDT"
        #     set_symbol_leverage(exch_sym, leverage=1, margin_type="ISOLATED")

        # ── NUI register + command lifecycle (Phase 15 M-CL3 — REQUIRED) ────
        # Every runnable strategy MUST install the shared command-lifecycle
        # subscriber so operator commands (force_exit today; reduce/cancel/
        # modify_stop in M-CL4) reach this strategy over the in-process msgbus
        # topic `commands.exec.{sid}` the bridge publishes onto. force_exit is
        # NOT delivered on the SDK-daemon callback path (the daemon excludes it
        # from its claim query) — a strategy that skips this install will never
        # receive a Force-Exit click and the fleet admission gate
        # (tests/test_command_lifecycle_fleet_gate.py) will fail CI.
        #
        # `register(actor=self)` must run first (it sets the actor ref the SDK
        # close API needs). The default handler delegates to the SDK
        # `submit_force_exit` (tagged `cmd:<id>` close, projection-completed).
        # Strategies that track a catastrophic hard-floor stop should instead
        # use `strategies.shared.nui_pg_wiring.register_force_exit_callback`,
        # whose handler submits the tagged close then cancels the target
        # position's protective orders (3G-D).
        if self._nui_client is not None:
            from strategies.shared.command_lifecycle import install_command_lifecycle
            self._nui_client.register(actor=self)
            install_command_lifecycle(self, nui_client=self._nui_client)

        # Write initial health stamp
        _write_health()

        self.log.info("Startup complete.")

    def on_bar(self, bar: Bar) -> None:
        """Called on every new bar — implement your signal logic here."""
        # TODO: Your entry/exit signal logic
        #
        # Example structure:
        # 1. Update internal state (buffers, indicators)
        # 2. Check entry conditions
        # 3. Check exit conditions for open positions
        # 4. Submit orders if conditions met

        # ── HEDGING-mode PositionId (P03 / F9.1) ──────────────────────────
        # Binance futures hedge mode requires PositionId.value to END with
        # `LONG` or `SHORT`; the adapter parses the suffix at
        # `nautilus_trader/adapters/binance/common/enums.py:666`. Use the
        # shared helper instead of inline f-strings so a typo can't silently
        # mis-route a reduce. Skip this for NETTING (one-way) strategies.
        #
        # from nautilus_trader.model.enums import PositionSide
        # from strategies.shared.position_id import build_hedging_position_id
        #
        # self._order_seq += 1
        # pos_side = PositionSide.LONG if direction == "long" else PositionSide.SHORT
        # position_id = build_hedging_position_id(
        #     "MYSTRAT", sym, self._order_seq, pos_side,
        # )
        # self.submit_order(order, position_id=position_id)

        # Refresh health stamp every bar
        _write_health()

    # ── Order rejection notifications (all tiers) ─────────────────────────
    # One-line integration: classify the Binance error code and publish to
    # Telegram via PG trigger. Unknown or NT-handled codes are silently ignored.

    def on_order_rejected(self, event) -> None:
        self.log.warning(f"Order rejected: {event.client_order_id} — {getattr(event, 'reason', '?')}")
        from strategies._binance_error_classifier import notify_rejection
        notify_rejection(event, strategy_id=self.config.nui_strategy_id)

    def on_order_denied(self, event) -> None:
        self.log.warning(f"Order denied: {event.client_order_id} — {getattr(event, 'reason', '?')}")
        from strategies._binance_error_classifier import notify_rejection
        notify_rejection(event, strategy_id=self.config.nui_strategy_id)

    # ── UPL-1 live uPnL / LTP — mark-price handler ───────────────────────────
    # Called at venue push cadence (Binance futures: ~1 Hz). Cache the latest
    # mark per instrument, then let UpnlStreamer's throttle decide whether to
    # emit a UPNL_TICK envelope. NO state beyond the per-instrument cache.
    #
    # Pair with `subscribe_mark_prices(iid)` in on_start (see adoption guide
    # above). Event dispatch chain:
    #   Binance WS @markPrice@1s
    #     -> adapters/binance/futures/data.py:_handle_mark_price
    #     -> data/engine.pyx:_handle_mark_price
    #     -> common/actor.pyx:on_mark_price  (this hook)
    #
    # from nautilus_trader.model.data import MarkPriceUpdate
    #
    # def on_mark_price(self, mark_price: MarkPriceUpdate) -> None:
    #     self._latest_mark[mark_price.instrument_id] = float(mark_price.value)
    #     self._maybe_emit_upnl_tick()
    #
    # def _maybe_emit_upnl_tick(self) -> None:
    #     """Build a UPNL_TICK payload from open positions, omitting any
    #     instrument without a fresh mark (freshness rule 2 above). The
    #     UpnlStreamer's internal min-interval throttle drops sub-interval
    #     calls so we can call this on every mark tick safely."""
    #     if self._upnl_streamer is None or not self._upnl_streamer.enabled:
    #         return
    #     payload = []
    #     for position in self.cache.positions_open(strategy_id=self.id):
    #         last = self._latest_mark.get(position.instrument_id)
    #         if last is None:
    #             continue  # no fresh mark → omit, NEVER backfill to avg_px_open
    #         instrument = self.cache.instrument(position.instrument_id)
    #         upnl = float(
    #             position.unrealized_pnl(instrument.make_price(last)).as_double()
    #         )
    #         payload.append({
    #             "pid":  str(position.id),
    #             "sym":  position.instrument_id.symbol.value.split("USDT")[0],
    #             "side": "long" if position.is_long else "short",
    #             "px":   last,
    #             "upnl": upnl,
    #             "qty":  float(position.quantity.as_double()),
    #         })
    #     self._upnl_streamer.emit(payload)

    # ── Order-lifecycle cache-first integration (G2 / K-08) ──────────────────
    # NT core publishes order lifecycle events AFTER updating the cache, so
    # `self.cache.order(event.client_order_id)` is guaranteed live inside
    # these handlers. The cache is authoritative for cid → instrument_id
    # resolution, `is_reduce_only` classification, and orders_open state.
    #
    # Three rules:
    #   1. For cids your strategy mints (structured CIDs), resolve from shadow
    #      maps first. For NT-auto-minted cids (`self.close_position(...)`,
    #      partial-IOC tail cancels), fall back to `self.cache.order(cid)`.
    #   2. Cancel and expire share cleanup — both are terminal-but-not-filled.
    #      One handler + one one-line delegate keeps the two in lockstep.
    #   3. Before submitting any exit in live mode, query
    #      `self.cache.orders_open(strategy_id=self.id, instrument_id=iid)`
    #      and short-circuit if a same-side exit is already open. Without
    #      the gate, HEDGING-mode strategies risk a double-close on rapid
    #      signal-bar re-fires.
    #
    # def on_order_canceled(self, event) -> None:
    #     coid = event.client_order_id.value
    #     # 1) structured cids (yours) first
    #     sym = self._pending_entries.pop(coid, None) \
    #         or self._pending_exits.pop(coid, None)
    #     # 2) NT-auto cids → cache
    #     if sym is None:
    #         order = self.cache.order(event.client_order_id)
    #         if order is not None:
    #             sym = self._sym_from_instrument_id(order.instrument_id)
    #     self.log.info(f"[ORDER CANCELED] {coid}: sym={sym}")
    #
    # def on_order_expired(self, event) -> None:
    #     self.on_order_canceled(event)
    #
    # Exit-gate pattern (inside your `_submit_exit` or `_close_position`,
    # LIVE branch, BEFORE the order factory call):
    #
    # exit_side = OrderSide.SELL if pos.direction == "long" else OrderSide.BUY
    # open_exits = [
    #     o for o in self.cache.orders_open(
    #         strategy_id=self.id, instrument_id=iid,
    #     )
    #     if o.side == exit_side
    # ]
    # if open_exits:
    #     self.log.info(
    #         f"[EXIT SKIPPED] {sym} reason={reason} — "
    #         f"exit already open ({len(open_exits)} order(s))"
    #     )
    #     return

    # ── Margin-ratio liquidation gate (G8 / F16.4) ───────────────────────────
    # Opt-in futures-only pre-submit gate: block an entry when opening it
    # would drop free margin below `margin_buffer * equity`. Wrap the
    # existing submit call so the gate path is a single early-return.
    #
    # Wire-in pattern (inside your entry builder, LIVE branch, AFTER qty
    # sizing and BEFORE `self.submit_order(...)`):
    #
    # from strategies.shared.futures_risk import margin_ratio_ok
    #
    # if self.config.margin_gate_enabled:
    #     account = self.portfolio.account(self.venue)  # type: ignore[attr-defined]
    #     equity = float(account.balance_total(self.instrument.quote_currency).as_double())
    #     free_margin = float(account.balance_free(self.instrument.quote_currency).as_double())
    #     if not margin_ratio_ok(
    #         new_notional=float(qty) * float(mark_px),
    #         equity=equity,
    #         free_margin=free_margin,
    #         leverage=self.config.leverage,
    #         buffer=self.config.margin_buffer,
    #     ):
    #         self.log.error(
    #             f"[MARGIN] entry blocked: {sym} "
    #             f"notional={float(qty) * float(mark_px):.2f} "
    #             f"free={free_margin:.2f} buffer={self.config.margin_buffer}"
    #         )
    #         return
    #
    # See `strategies/shared/futures_risk.py` for the full contract and
    # ops/docs/system/STRATEGY_INTEGRATION.md §"Liquidation-distance
    # enforcement (G8 / F16.4)" for the rollout sequence.

    def on_stop(self) -> None:
        """Graceful shutdown — unsubscribe bars, persist state, close connections."""
        # NTI-036: explicit teardown — unsubscribe all tracked bar types
        for bar_type in self._subscribed_bar_types:
            try:
                self.unsubscribe_bars(bar_type)
            except Exception:
                pass
        self._subscribed_bar_types.clear()

        # ── UPL-1 teardown — symmetric mark-price unsubscribe ───────────────
        # Mirrors the `subscribe_mark_prices` loop in on_start. Wrap in
        # try/except because the data client may already be torn down during
        # a crash-initiated stop; we don't want shutdown to raise here.
        #
        # for iid in self._instrument_ids.values():
        #     try:
        #         self.unsubscribe_mark_prices(iid)
        #     except Exception:
        #         pass

        self.log.info("Strategy stopping — subscriptions cleared.")


# ══════════════════════════════════════════════════════════════════════════════
# SECTION C — Utilities
# ══════════════════════════════════════════════════════════════════════════════

def _write_health() -> None:
    """Write current timestamp to health file for Docker HEALTHCHECK."""
    import time
    try:
        HEALTH_FILE.write_text(str(time.time()))
    except OSError:
        pass
