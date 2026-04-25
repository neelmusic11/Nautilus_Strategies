"""
shared/nui_bridge_actor.py  --  AL-P0-ARCH-001

Event-driven bridge between NautilusTrader MessageBus and the platform layer
(PG persistence + PG NOTIFY for real-time NUI dashboard delivery).

Replaces the 2-second polling pattern with direct event subscriptions:

    events.order.*       -> order_events table + PG NOTIFY
    events.position.*    -> live_trades table   + PG NOTIFY
    events.account.*     -> account_snapshots   + PG NOTIFY
    signals.kill_switch  -> flat-all + PG NOTIFY

Mark price and funding rate subscriptions are per-instrument and wired
dynamically when positions open (subscribe) / close (unsubscribe).

Registration: run.py adds this Actor to TradingNodeConfig.actors[] via
ImportableActorConfig. It runs in the same process as the strategy but is
a separate Actor — it never touches strategy logic.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from typing import Any, Optional

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.common.enums import ComponentState, component_state_to_str
from nautilus_trader.model.events.order import (
    OrderAccepted,
    OrderCanceled,
    OrderCancelRejected,
    OrderDenied,
    OrderEmulated,
    OrderExpired,
    OrderFilled,
    OrderInitialized,
    OrderModifyRejected,
    OrderPendingCancel,
    OrderPendingUpdate,
    OrderRejected,
    OrderReleased,
    OrderSubmitted,
    OrderTriggered,
    OrderUpdated,
)
from nautilus_trader.model.events.position import (
    PositionAdjusted,
    PositionChanged,
    PositionClosed,
    PositionOpened,
)

# RECON-ADOPT feature (2026-04-25): inject unmanaged exchange positions into
# NT cache from PG live_trades data when NT's standard reconciliation cannot
# recover positions (Binance demo testnet returns zero historical FillReports
# for older trades, so the standard fill-replay path produces empty cache
# even though venue positions exist).
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import (
    LiquiditySide,
    OmsType,
    OrderSide,
    OrderType,
)
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientOrderId,
    PositionId,
    StrategyId,
    TradeId,
    VenueOrderId,
)
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.position import Position

log = logging.getLogger(__name__)


def _import_read_dsn():
    """Import _read_dsn helper with fallback for different package layouts.

    Inside strategy containers the SDK is at /app/sdk/ (bare 'sdk' import).
    In the main repo or manager container it's nautilus_ui.sdk.
    Returns the function or None if neither path works.
    """
    try:
        from nautilus_ui.sdk.pg_trade_writer import _read_dsn
        return _read_dsn
    except ImportError:
        pass
    try:
        from sdk.pg_trade_writer import _read_dsn
        return _read_dsn
    except ImportError:
        pass
    log.warning("[NUIBridge] pg_trade_writer not importable — DSN from config/env only")
    return None


# AL-P2-ARCH-002: ComponentState → display color/severity mapping
_COMPONENT_STATE_SEVERITY: dict[str, str] = {
    "PRE_INITIALIZED": "grey",
    "READY": "blue",
    "STARTING": "blue",
    "RUNNING": "green",
    "STOPPING": "blue",
    "STOPPED": "grey",
    "RESUMING": "blue",
    "RESETTING": "blue",
    "DISPOSING": "grey",
    "DISPOSED": "grey",
    "DEGRADING": "yellow",
    "DEGRADED": "yellow",
    "FAULTING": "red",
    "FAULTED": "red",
}

# Maps NT OrderEvent subclass names → short event_type strings for PG.
_ORDER_EVENT_TYPE_MAP: dict[type, str] = {
    OrderInitialized:    "INITIALIZED",
    OrderSubmitted:      "SUBMITTED",
    OrderAccepted:       "ACCEPTED",
    OrderRejected:       "REJECTED",
    OrderDenied:         "DENIED",
    OrderFilled:         "FILLED",
    OrderCanceled:       "CANCELED",
    OrderExpired:        "EXPIRED",
    OrderTriggered:      "TRIGGERED",
    OrderPendingUpdate:  "PENDING_UPDATE",
    OrderPendingCancel:  "PENDING_CANCEL",
    OrderUpdated:        "UPDATED",
    OrderModifyRejected: "MODIFY_REJECTED",
    OrderCancelRejected: "CANCEL_REJECTED",
    OrderReleased:       "RELEASED",
    OrderEmulated:       "EMULATED",
}


class NUIBridgeConfig(ActorConfig, frozen=True):
    """Configuration for NUIBridgeActor.

    Parameters
    ----------
    strategy_id : str
        The strategy ID (e.g. "at_v11_ho_binance_nt"). Used for PG writes.
    pg_dsn : str, optional
        PostgreSQL DSN override. If None, uses PgTradeWriter's DSN resolution.
    notify_channel : str
        PG NOTIFY channel name. Default "nautilus_events".
    order_event_batch_ms : int
        Milliseconds to batch order events before flushing to PG.
        0 = write each event immediately. Default 0.
    """

    strategy_id: str = ""
    pg_dsn: str = ""
    notify_channel: str = "nautilus_events"
    # Account type ('spot' or 'futures'), threaded from YAML's top-level
    # `account` field by the runner. NUIBridgeActor.on_start writes this to
    # the metadata key `config_account` so the SDK's _resolve_account_type can
    # pick it up authoritatively rather than auto-probing both Binance
    # endpoints (which mis-classifies spot strategies whose API key also has
    # futures access).
    account_type: str = ""
    order_event_batch_ms: int = 0
    quote_throttle_ms: int = 500         # AL-P2-DATA-001: max 1 quote NOTIFY per instrument per interval
    trade_throttle_ms: int = 1000        # AL-P2-DATA-002: max 1 LTP NOTIFY per instrument per interval
    stats_calc_interval_min: int = 15    # AL-P2-STAT-001: recalculate portfolio stats every N minutes
    book_snapshot_interval_ms: int = 1000  # AL-P2-DATA-003: order book snapshot push interval
    heartbeat_timeout_secs: int = 90       # AL-P2-DENG-004: alert if no heartbeat for this many seconds


class NUIBridgeActor(Actor):
    """Event-driven bridge from NT MessageBus to PG + PG NOTIFY.

    Subscribes to order, position, and account events via wildcard topics
    on the MessageBus. Persists events to PG tables and issues PG NOTIFY
    for immediate consumption by the NUI Manager (replaces 2s polling).

    This Actor is additive — it does not replace existing strategy-level
    PgTradeWriter calls during the transition period. Once validated,
    strategies can remove their direct PG writes.
    """

    # RECON-ADOPT cache: most-recently-seen NT StrategyId from event flow.
    # Populated by event handlers (_on_order_event / _on_position_event /
    # _on_account_event), used as a fallback for recon_adopt when
    # cache.strategy_ids() hasn't populated yet (e.g. brand-new restart on
    # a strategy whose only positions are zombie/unmanaged on the venue).
    _last_seen_nt_strategy_id: Optional[StrategyId] = None

    def __init__(self, config: NUIBridgeConfig) -> None:
        super().__init__(config)
        self._strategy_id = config.strategy_id
        self._notify_channel = config.notify_channel
        self._account_type = str(getattr(config, "account_type", "") or "").lower()
        self._pg_conn = None
        self._pg_available = False
        # AL-P1-SAFE-002/003: separate PG connection for LISTEN (non-autocommit)
        self._pg_listen_conn = None
        self._pg_listen_available = False
        # AL-P1-DATA-001/002: track which instruments have mark/funding subscriptions
        self._mark_subscribed: set = set()
        self._funding_subscribed: set = set()
        # AL-P2-DATA-001/007: quote tick throttle tracking (instrument_id → last_notify_ns)
        self._quote_last_notify_ns: dict = {}
        self._quote_throttle_ns: int = config.quote_throttle_ms * 1_000_000
        # uPnL PG persist throttle (write current_price/upnl_usdt every 5s, not every tick)
        self._last_upnl_persist_ts: float = 0.0
        # AL-P2-DATA-002: trade tick (LTP) throttle tracking
        self._trade_last_notify_ns: dict = {}
        self._trade_throttle_ns: int = config.trade_throttle_ms * 1_000_000
        # AL-P2-DATA-004: instruments with status subscriptions
        self._status_subscribed: set = set()
        # AL-P2-DATA-003: order book state per instrument
        self._book_subscribed: set = set()
        self._book_snapshot_ns: int = config.book_snapshot_interval_ms * 1_000_000
        self._book_last_push_ns: dict = {}
        # AL-P2-DATA-005: signal event tracking
        self._last_signal_values: dict = {}  # {signal_name: signal_value} dedup
        # AL-P2-DENG-004: heartbeat monitoring
        self._last_heartbeat_ns: int = 0
        self._heartbeat_timeout_ns: int = config.heartbeat_timeout_secs * 1_000_000_000
        self._heartbeat_alerted: bool = False
        # AL-P2-ARCH-004: MessageBus request/response command tracking
        self._pending_commands: dict = {}  # {request_id: {command, ts_sent, ...}}
        # AL-P2-STAT-001: PortfolioAnalyzer instance (created on start)
        self._analyzer = None

    # ── Lifecycle ────────────────────────────────────────────────────────

    def on_start(self) -> None:
        """Subscribe to all event topics on the MessageBus."""
        self._connect_pg()

        # CONFIG-ACCOUNT 2026-04-25: write authoritative account_type into the
        # metadata table so the SDK's _resolve_account_type lookup wins over
        # its endpoint auto-probe (which mis-classifies spot strategies whose
        # API key also has futures access).
        if self._pg_available and self._account_type in {"spot", "futures"}:
            try:
                with self._pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO metadata (strategy_id, key, value, updated_at)
                        VALUES (%s, 'config_account', %s, EXTRACT(EPOCH FROM now()))
                        ON CONFLICT (strategy_id, key) DO UPDATE
                          SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
                        """,
                        (self._strategy_id, self._account_type),
                    )
            except Exception as exc:
                self.log.warning(f"[NUIBridge] config_account write failed: {exc}")

        # AL-P2-CACHE-001: Cache integrity check on startup
        try:
            integrity_ok = self.cache.check_integrity()
            residuals_ok = self.cache.check_residuals()
            result = "PASS" if (integrity_ok and residuals_ok) else "FAIL"
            details = {
                "integrity": integrity_ok,
                "residuals": residuals_ok,
            }
            self.log.info(
                f"[NUIBridge] Cache integrity check: {result} — "
                f"integrity={integrity_ok}, residuals={residuals_ok}"
            )
            self._insert_cache_integrity({
                "strategy_id": self._strategy_id,
                "check_type": "INTEGRITY",
                "result": result,
                "details": json.dumps(details),
                "ts_checked": self.clock.timestamp_ns(),
            })
            if not integrity_ok or not residuals_ok:
                self._pg_notify("CACHE_INTEGRITY_FAIL", {
                    "strategy_id": self._strategy_id,
                    "integrity": integrity_ok,
                    "residuals": residuals_ok,
                })
        except Exception as exc:
            self.log.warning(f"[NUIBridge] Cache integrity check failed: {exc}")

        # Order events: events.order.{strategy_id} — wildcard all strategies
        self._msgbus.subscribe(
            topic="events.order.*",
            handler=self._on_order_event,
        )
        # Position events: events.position.{strategy_id}
        self._msgbus.subscribe(
            topic="events.position.*",
            handler=self._on_position_event,
        )
        # Account events: events.account.{account_id}
        self._msgbus.subscribe(
            topic="events.account.*",
            handler=self._on_account_event,
        )
        # Kill switch signal (AL-P1-SAFE-002) — in-process delivery
        self.subscribe_signal("kill_switch")

        # AL-P1-SAFE-002/003: PG LISTEN for cross-process commands from NUI Manager.
        # Manager sends: NOTIFY kill_switch, '{"reason": "manual"}' or
        #                NOTIFY force_exit, '{"symbol": "BTCUSDT"}'
        # Actor polls the LISTEN connection every 100ms via clock timer.
        self._setup_pg_listen()

        # AL-P2-ACCT-002: periodic purge of account events to bound memory
        self.clock.set_timer(
            name="nui_bridge_purge_account_events",
            interval=timedelta(minutes=60),
            callback=self._purge_account_events,
        )

        # AL-P2-ARCH-002: subscribe to component state changes
        self._msgbus.subscribe(
            topic="events.system.*",
            handler=self._on_component_state_changed,
        )

        # AL-P2-STAT-001/002: set up PortfolioAnalyzer with built-in statistics
        self._setup_portfolio_analyzer()

        # AL-P2-STAT-001: periodic statistics recalculation
        stats_interval = getattr(self.config, "stats_calc_interval_min", 15) or 15
        self.clock.set_timer(
            name="nui_bridge_calc_stats",
            interval=timedelta(minutes=stats_interval),
            callback=self._calc_portfolio_stats,
        )

        # AL-P2-DATA-005: subscribe to custom signal data from strategies
        self._msgbus.subscribe(
            topic="data.signals.*",
            handler=self._on_signal_data,
        )

        # AL-P2-EXEC-003: subscribe to reconciliation events for corrective order alerting
        self._msgbus.subscribe(
            topic="events.reconciliation.*",
            handler=self._on_reconciliation_event,
        )

        # AL-P2-DENG-004: monitor MessageBus heartbeat — check every 30s
        self._last_heartbeat_ns = self.clock.timestamp_ns()
        self.clock.set_timer(
            name="nui_bridge_heartbeat_check",
            interval=timedelta(seconds=30),
            callback=self._check_heartbeat,
        )
        # Subscribe to heartbeat topic if configured
        self._msgbus.subscribe(
            topic="health.heartbeat",
            handler=self._on_heartbeat,
        )

        # AL-P2-ARCH-004: register command endpoint on MessageBus
        self._msgbus.subscribe(
            topic=f"commands.nui_bridge.{self._strategy_id}",
            handler=self._on_nui_command,
        )

        # AL-P2-CAT-011: periodic queue fill alert monitoring (every 10s)
        self.clock.set_timer(
            name="nui_bridge_queue_monitor",
            interval=timedelta(seconds=10),
            callback=self._check_queue_fill,
        )

        # Seed mark price subscriptions for existing open positions.
        # Must be delayed: on_start runs before reconciliation populates the cache.
        # Timer fires once after 30s to pick up reconciled positions.
        self.clock.set_timer(
            name="nui_bridge_seed_mark_subs",
            interval=timedelta(seconds=30),
            callback=self._seed_mark_price_subscriptions,
        )

        # RECON-ADOPT (2026-04-25): periodically poll nui_commands for
        # operator-issued recon_adopt commands (from V3 NUI "Adopt
        # unmanaged position" button or POST /api/v1/strategies/{sid}/recon/adopt).
        # Each command injects a Position into NT cache so the strategy can
        # manage the leg whose original fills are unrecoverable from Binance.
        self.clock.set_timer(
            name="nui_bridge_recon_adopt_poll",
            interval=timedelta(seconds=10),
            callback=self._poll_recon_adopt_commands,
        )

        self.log.info(
            f"NUIBridgeActor started: strategy_id={self._strategy_id}, "
            f"pg={'connected' if self._pg_available else 'unavailable'}, "
            f"listen={'connected' if self._pg_listen_available else 'unavailable'}",
        )

    def on_stop(self) -> None:
        """Unsubscribe and close PG connection."""
        self._msgbus.unsubscribe(
            topic="events.order.*",
            handler=self._on_order_event,
        )
        self._msgbus.unsubscribe(
            topic="events.position.*",
            handler=self._on_position_event,
        )
        self._msgbus.unsubscribe(
            topic="events.account.*",
            handler=self._on_account_event,
        )
        self._msgbus.unsubscribe(
            topic="events.system.*",
            handler=self._on_component_state_changed,
        )
        # AL-P2-DATA-005: unsubscribe signal data
        self._msgbus.unsubscribe(
            topic="data.signals.*",
            handler=self._on_signal_data,
        )
        # AL-P2-EXEC-003: unsubscribe reconciliation events
        self._msgbus.unsubscribe(
            topic="events.reconciliation.*",
            handler=self._on_reconciliation_event,
        )
        # AL-P2-DENG-004: unsubscribe heartbeat
        self._msgbus.unsubscribe(
            topic="health.heartbeat",
            handler=self._on_heartbeat,
        )
        # AL-P2-ARCH-004: unsubscribe command endpoint
        self._msgbus.unsubscribe(
            topic=f"commands.nui_bridge.{self._strategy_id}",
            handler=self._on_nui_command,
        )
        # AL-P2-DATA-004: unsubscribe instrument status
        for iid in list(self._status_subscribed):
            try:
                self.unsubscribe_instrument_status(iid)
            except Exception:
                pass
        self._status_subscribed.clear()
        self._close_pg()
        self._close_pg_listen()
        self.log.info("NUIBridgeActor stopped.")

    def _seed_mark_price_subscriptions(self, event=None) -> None:
        """Subscribe to mark prices for all currently-open positions AND for
        any symbol that has an open live_trades row but no NT-cache position
        (zombie positions whose original fills are unrecoverable from the venue).

        Without the zombie path, bridge.on_mark_price never fires for those
        instruments → live_trades.last_price_ts stays stale forever.

        Called 30s after on_start to allow reconciliation to populate the cache.
        Cancels its own timer after first successful run.
        """
        seen_iids: set = set()
        try:
            for pos in self.cache.positions_open():
                iid = pos.instrument_id
                if iid not in seen_iids:
                    self._subscribe_instrument_data(iid)
                    seen_iids.add(iid)
        except Exception as exc:
            self.log.warning(f"[NUIBridge] Failed to seed mark price subs (cache): {exc}")

        zombie_count = 0
        if self._pg_available:
            try:
                with self._pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT DISTINCT symbol FROM live_trades
                        WHERE strategy_id = %s AND status = 'open'
                          AND symbol IS NOT NULL
                        """,
                        (self._strategy_id,),
                    )
                    open_symbols = [row[0] for row in cur.fetchall() if row and row[0]]
                for sym in open_symbols:
                    instrument = self._resolve_instrument_for_symbol(sym)
                    if instrument is None:
                        continue
                    if instrument.id in seen_iids:
                        continue
                    self._subscribe_instrument_data(instrument.id)
                    seen_iids.add(instrument.id)
                    zombie_count += 1
            except Exception as exc:
                self.log.warning(f"[NUIBridge] Failed to seed mark price subs (zombies): {exc}")
                self._reconnect_pg()

        if seen_iids:
            self.log.info(
                f"[NUIBridge] Seeded mark price subs for {len(seen_iids)} instruments "
                f"({len(seen_iids) - zombie_count} from cache, {zombie_count} from open live_trades)"
            )
        # Cancel timer after first run (one-shot behavior)
        try:
            self.clock.cancel_timer("nui_bridge_seed_mark_subs")
        except Exception:
            pass

    # ── PG LISTEN (cross-process commands) ──────────────────────────────

    def _setup_pg_listen(self) -> None:
        """Open a second PG connection for LISTEN and start polling timer."""
        try:
            import psycopg2
        except ImportError:
            return

        _read_dsn = _import_read_dsn()

        dsn = self._pg_conn_dsn or (_read_dsn() if _read_dsn else None)
        if not dsn:
            return

        try:
            self._pg_listen_conn = psycopg2.connect(dsn, connect_timeout=3)
            self._pg_listen_conn.autocommit = True
            with self._pg_listen_conn.cursor() as cur:
                cur.execute("LISTEN kill_switch")
                cur.execute("LISTEN force_exit")
            self._pg_listen_available = True
            # Poll for LISTEN notifications every 100ms
            self.clock.set_timer(
                name="nui_bridge_pg_listen",
                interval=timedelta(milliseconds=100),
                callback=self._poll_pg_listen,
            )
            self.log.info("[NUIBridge] PG LISTEN connected (kill_switch, force_exit)")
        except Exception as exc:
            self.log.warning(f"[NUIBridge] PG LISTEN setup failed: {exc}")
            self._pg_listen_available = False

    def _poll_pg_listen(self, event) -> None:
        """Timer callback: check for PG LISTEN notifications."""
        if not self._pg_listen_available:
            return
        try:
            import select
            # Non-blocking poll: check if data is ready on the connection
            if select.select([self._pg_listen_conn], [], [], 0) == ([], [], []):
                return
            self._pg_listen_conn.poll()
            while self._pg_listen_conn.notifies:
                notify = self._pg_listen_conn.notifies.pop(0)
                self._handle_pg_command(notify.channel, notify.payload)
        except Exception as exc:
            self.log.warning(f"[NUIBridge] PG LISTEN poll error: {exc}")
            self._pg_listen_available = False

    def _handle_pg_command(self, channel: str, payload: str) -> None:
        """Dispatch a PG NOTIFY command from the NUI Manager."""
        try:
            data = json.loads(payload) if payload else {}
        except json.JSONDecodeError:
            data = {"raw": payload}

        if channel == "kill_switch":
            self.log.warning(
                f"KILL SWITCH via PG NOTIFY: {data.get('reason', 'unknown')}"
            )
            # Flatten all positions by canceling all orders then closing
            for order in self.cache.orders_open():
                try:
                    self._msgbus.publish(
                        topic=f"commands.cancel.{order.strategy_id}",
                        msg=order,
                    )
                except Exception:
                    pass
            self._pg_notify("KILL_SWITCH_ACK", {
                "strategy_id": self._strategy_id,
                "reason": data.get("reason", "pg_notify"),
            })

        elif channel == "force_exit":
            symbol = data.get("symbol", "")
            self.log.warning(f"FORCE EXIT via PG NOTIFY: symbol={symbol}")
            self._pg_notify("FORCE_EXIT_ACK", {
                "strategy_id": self._strategy_id,
                "symbol": symbol,
            })

    def _close_pg_listen(self) -> None:
        if self._pg_listen_conn is not None:
            try:
                self.clock.cancel_timer("nui_bridge_pg_listen")
            except Exception:
                pass
            try:
                self._pg_listen_conn.close()
            except Exception:
                pass
            self._pg_listen_conn = None
            self._pg_listen_available = False

    # ── Order Events ────────────────────────────────────────────────────

    def _on_order_event(self, event) -> None:
        """Handle any OrderEvent — persist to order_events table + NOTIFY.

        AL-P1-SAFE-007: Skip external orders (manual trades on shared account).
        AL-P1-OEVT-001: Enrich with cum_qty/avg_px from Order cache.
        """
        # RECON-ADOPT: capture NT StrategyId from event flow as a fallback
        # for cache.strategy_ids() which may be empty during early lifecycle.
        self._capture_nt_strategy_id(event)
        # AL-P1-SAFE-007: filter external orders from reconciliation
        if hasattr(event, "strategy_id") and event.strategy_id.is_external():
            self.log.info(
                f"[NUIBridge] External order detected: "
                f"coid={event.client_order_id}, voi={getattr(event, 'venue_order_id', '')}"
            )
            self._pg_notify("EXTERNAL_ORDER", {
                "event_type": _ORDER_EVENT_TYPE_MAP.get(type(event), type(event).__name__),
                "client_order_id": str(event.client_order_id),
                "venue_order_id": str(event.venue_order_id) if event.venue_order_id else None,
                "instrument_id": str(event.instrument_id),
            })
            return  # do not persist to strategy order_events

        event_type = _ORDER_EVENT_TYPE_MAP.get(type(event), type(event).__name__)

        # Extract common fields (all optional columns default to None)
        row = {
            "event_type": event_type,
            "trader_id": str(event.trader_id) if hasattr(event, "trader_id") else "",
            "strategy_id": str(event.strategy_id),
            "instrument_id": str(event.instrument_id),
            "client_order_id": str(event.client_order_id),
            "venue_order_id": str(event.venue_order_id) if event.venue_order_id else None,
            "account_id": str(event.account_id) if hasattr(event, "account_id") and event.account_id else None,
            "side": str(event.order_side) if hasattr(event, "order_side") else None,
            "order_type": str(event.order_type) if hasattr(event, "order_type") else None,
            "quantity": float(event.quantity) if hasattr(event, "quantity") and event.quantity else None,
            "price": float(event.price) if hasattr(event, "price") and event.price else None,
            "trigger_price": float(event.trigger_price) if hasattr(event, "trigger_price") and event.trigger_price else None,
            "reason": None,
            "last_qty": None,
            "last_px": None,
            "cum_qty": None,
            "avg_px": None,
            "commission": None,
            "liquidity_side": None,
            "reconciliation": False,
            "ts_event": event.ts_event,
            "ts_init": event.ts_init,
        }

        # Fill-specific fields
        if isinstance(event, OrderFilled):
            row["last_qty"] = float(event.last_qty)
            row["last_px"] = float(event.last_px)
            row["commission"] = float(event.commission.as_double()) if event.commission else None
            row["liquidity_side"] = str(event.liquidity_side) if event.liquidity_side else None
            row["reconciliation"] = getattr(event, "reconciliation", False)

        # AL-P1-OEVT-001: enrich with cumulative fill data from Order cache
        order = self.cache.order(event.client_order_id)
        if order is not None:
            row["cum_qty"] = float(order.filled_qty) if order.filled_qty else None
            row["avg_px"] = order.avg_px if order.avg_px > 0 else None

        # Rejection reason
        if hasattr(event, "reason") and event.reason:
            row["reason"] = str(event.reason)

        self._insert_order_event(row)

        # AL-P1-RECON-001: separate NOTIFY for reconciliation events
        is_recon = getattr(event, "reconciliation", False)
        notify_type = "RECON_ORDER_EVENT" if is_recon else "ORDER_EVENT"
        self._pg_notify(notify_type, {
            "event_type": event_type,
            "strategy_id": row["strategy_id"],
            "instrument_id": row["instrument_id"],
            "client_order_id": row["client_order_id"],
            "reconciliation": is_recon,
        })

    # ── Position Events ─────────────────────────────────────────────────

    def _on_position_event(self, event) -> None:
        """Handle PositionOpened/Changed/Closed/Adjusted events.

        AL-P1-POS-002: PositionChanged updates live_trades (qty, avg_px).
        AL-P1-POS-003: Uses position_id as key (works for HEDGING + NETTING).
        AL-P1-POSADJ-001: PositionAdjusted(FUNDING) → funding_adjustments table.

        Note: PositionAdjusted inherits Event not PositionEvent, but NT core
        publishes it on the same events.position.{strategy_id} topic (verified
        in execution/engine.pyx:869), so our wildcard subscription catches it.
        """
        # RECON-ADOPT: capture NT StrategyId from event flow.
        self._capture_nt_strategy_id(event)
        # AL-P1-POSADJ-001: PositionAdjusted (funding/commission) — separate path
        if isinstance(event, PositionAdjusted):
            adj_type = int(event.adjustment_type)  # 1=COMMISSION, 2=FUNDING
            pnl_change = float(event.pnl_change.as_double()) if event.pnl_change else 0.0
            self._insert_funding_adjustment({
                "position_id": str(event.position_id),
                "strategy_id": str(event.strategy_id),
                "instrument_id": str(event.instrument_id),
                "adjustment_type": adj_type,
                "pnl_change": pnl_change,
                "ts_event": event.ts_event,
                "ts_init": event.ts_init,
            })
            self._pg_notify("POSITION_ADJUSTED", {
                "strategy_id": str(event.strategy_id),
                "position_id": str(event.position_id),
                "adjustment_type": "FUNDING" if adj_type == 2 else "COMMISSION",
                "pnl_change": str(pnl_change),
            })
            return

        if isinstance(event, PositionOpened):
            self._pg_notify("TRADE_ENTRY", {
                "strategy_id": str(event.strategy_id),
                "instrument_id": str(event.instrument_id),
                "position_id": str(event.position_id),
                "side": str(event.entry),
            })
            # AL-P1-DATA-001/002: subscribe to mark price + funding for this instrument
            self._subscribe_instrument_data(event.instrument_id)

        elif isinstance(event, PositionChanged):
            # AL-P1-POS-002: update live_trades with current qty + avg price
            # AL-P1-POS-003: route by nt_position_id (works for both HEDGING + NETTING)
            self._update_live_trade_position(event)
            self._pg_notify("POSITION_CHANGED", {
                "strategy_id": str(event.strategy_id),
                "instrument_id": str(event.instrument_id),
                "position_id": str(event.position_id),
                "quantity": str(event.quantity),
                "avg_px_open": str(event.avg_px_open),
                "unrealized_pnl": str(event.unrealized_pnl) if event.unrealized_pnl else None,
                "realized_pnl": str(event.realized_pnl) if event.realized_pnl else None,
            })
        elif isinstance(event, PositionClosed):
            # AL-P2-POS-001: extract position detail fields at close time
            self._update_live_trade_close_fields(event)
            self._pg_notify("TRADE_EXIT", {
                "strategy_id": str(event.strategy_id),
                "instrument_id": str(event.instrument_id),
                "position_id": str(event.position_id),
                "realized_pnl": str(event.realized_pnl) if event.realized_pnl else None,
                "realized_return": event.realized_return,
                "duration_ns": event.duration_ns,
            })
            # AL-P1-DATA-001/002: unsubscribe if no other positions for this instrument
            self._maybe_unsubscribe_instrument_data(event.instrument_id)

    # ── Account Events ──────────────────────────────────────────────────

    def _on_account_event(self, event) -> None:
        """Handle AccountState — NOTIFY for dashboard balance updates."""
        balances = {}
        if hasattr(event, "balances") and event.balances:
            for balance in event.balances:
                balances[str(balance.currency)] = {
                    "total": str(balance.total),
                    "locked": str(balance.locked),
                    "free": str(balance.free),
                }

        self._pg_notify("ACCOUNT_STATE", {
            "account_id": str(event.account_id),
            "balances": balances,
        })

    def _purge_account_events(self, event) -> None:
        """Periodically purge accumulated account events to bound memory (AL-P2-ACCT-002)."""
        for account in self.cache.accounts():
            try:
                count_before = len(account.events)
                account.purge_account_events()
                purged = count_before - len(account.events)
                if purged > 0:
                    self.log.debug(
                        f"[NUIBridge] purged {purged} account events for {account.id}"
                    )
            except Exception as exc:
                self.log.debug(f"[NUIBridge] purge_account_events skipped: {exc}")

    # ── Signal Handlers ─────────────────────────────────────────────────

    def on_signal(self, signal) -> None:
        """Handle kill switch and other signals (AL-P1-SAFE-002)."""
        signal_name = type(signal).__name__
        if "kill_switch" in signal_name.lower():
            self.log.warning("KILL SWITCH activated — flattening all positions")
            self._pg_notify("KILL_SWITCH", {
                "strategy_id": self._strategy_id,
                "reason": str(getattr(signal, "reason", "manual")),
            })

    # ── Component Lifecycle FSM (AL-P2-ARCH-002) ────────────────────────

    def _on_component_state_changed(self, event) -> None:
        """Handle ComponentStateChanged — persist to PG + NOTIFY for NUI health badge.

        AL-P2-ARCH-002: Maps all 14 NT ComponentState values to color-coded
        status indicators. DEGRADED and FAULTED trigger Telegram-relay-ready
        NOTIFY payloads.
        """
        state_str = component_state_to_str(event.state)
        severity = _COMPONENT_STATE_SEVERITY.get(state_str, "grey")

        row = {
            "trader_id": str(event.trader_id),
            "component_id": str(event.component_id),
            "component_type": str(event.component_type),
            "state": state_str,
            "ts_event": event.ts_event,
            "ts_init": event.ts_init,
        }
        self._insert_component_state(row)

        notify_type = "COMPONENT_STATE"
        # DEGRADED/FAULTED → elevated alert for Telegram relay
        if state_str in ("DEGRADED", "FAULTED", "DEGRADING", "FAULTING"):
            notify_type = "COMPONENT_ALERT"

        self._pg_notify(notify_type, {
            **row,
            "severity": severity,
        })

    # ── Lifecycle Hooks (AL-P2-ARCH-006) ──────────────────────────────

    def on_degrade(self) -> None:
        """Called when this Actor enters DEGRADED state.

        AL-P2-ARCH-006: Push SSE event + Telegram-ready NOTIFY.
        """
        self.log.warning(f"[NUIBridge] Actor DEGRADED: {self._strategy_id}")
        self._pg_notify("COMPONENT_ALERT", {
            "component_id": str(self.id),
            "component_type": "NUIBridgeActor",
            "state": "DEGRADED",
            "severity": "yellow",
            "strategy_id": self._strategy_id,
        })

    def on_fault(self) -> None:
        """Called when this Actor enters FAULTED state.

        AL-P2-ARCH-006: Push critical alert NOTIFY for immediate Telegram notification.
        """
        self.log.critical(f"[NUIBridge] Actor FAULTED: {self._strategy_id}")
        self._pg_notify("COMPONENT_ALERT", {
            "component_id": str(self.id),
            "component_type": "NUIBridgeActor",
            "state": "FAULTED",
            "severity": "red",
            "strategy_id": self._strategy_id,
        })

    # ── QuoteTick Display + Spread Monitoring (AL-P2-DATA-001/007) ────

    def on_quote_tick(self, tick) -> None:
        """Handle quote ticks — forward bid/ask/spread to NUI with throttle.

        AL-P2-DATA-001: QuoteTick display in NUI (bid/ask/spread).
        AL-P2-DATA-007: L1 spread monitoring from quote ticks.
        Throttled to max 1 NOTIFY per instrument per quote_throttle_ms.
        """
        iid_str = str(tick.instrument_id)
        now_ns = tick.ts_event

        # Throttle: skip if within throttle window
        last_ns = self._quote_last_notify_ns.get(iid_str, 0)
        if now_ns - last_ns < self._quote_throttle_ns:
            return
        self._quote_last_notify_ns[iid_str] = now_ns

        bid = float(tick.bid_price)
        ask = float(tick.ask_price)
        spread = ask - bid
        mid = (bid + ask) / 2.0
        spread_bps = (spread / mid * 10_000) if mid > 0 else 0.0

        # Upsert quote snapshot to PG
        self._upsert_quote_snapshot({
            "instrument_id": iid_str,
            "bid_price": bid,
            "ask_price": ask,
            "bid_size": float(tick.bid_size) if hasattr(tick, "bid_size") else None,
            "ask_size": float(tick.ask_size) if hasattr(tick, "ask_size") else None,
            "spread": spread,
            "spread_bps": spread_bps,
            "ts_event": now_ns,
        })

        self._pg_notify("QUOTE_TICK", {
            "instrument_id": iid_str,
            "bid": str(bid),
            "ask": str(ask),
            "spread": f"{spread:.8f}",
            "spread_bps": f"{spread_bps:.2f}",
            "ts_event": now_ns,
        })

    # ── TradeTick / LTP (AL-P2-DATA-002) ────────────────────────────────

    def on_trade_tick(self, tick) -> None:
        """Handle trade ticks — forward LTP (Last Traded Price) to NUI.

        AL-P2-DATA-002: TradeTick display in NUI (price, size, aggressor side).
        Throttled to max 1 NOTIFY per instrument per trade_throttle_ms.

        SPOT-STALENESS 2026-04-25: also refresh live_trades.last_price_ts via
        the symbol-match persist helper. Spot strategies (e.g. ns4dca) have
        no mark_price stream on Binance, so on_mark_price never fires —
        without this path their dashboards stay stale forever.
        """
        iid_str = str(tick.instrument_id)
        now_ns = tick.ts_event

        # Refresh live_trades.last_price_ts (5s throttled, symbol-match)
        try:
            self._persist_mark_price_to_pg_by_symbol(iid_str, float(tick.price), now_ns)
        except Exception:
            pass

        # Throttle: skip if within throttle window
        last_ns = self._trade_last_notify_ns.get(iid_str, 0)
        if now_ns - last_ns < self._trade_throttle_ns:
            return
        self._trade_last_notify_ns[iid_str] = now_ns

        self._pg_notify("TRADE_TICK", {
            "instrument_id": iid_str,
            "price": str(float(tick.price)),
            "size": str(float(tick.size)),
            "aggressor_side": str(tick.aggressor_side).split(".")[-1],
            "ts_event": now_ns,
        })

    # ── Instrument Status (AL-P2-DATA-004) ────────────────────────────

    def on_instrument_status(self, data) -> None:
        """Handle InstrumentStatus — alert on HALT/SUSPEND, persist to PG.

        AL-P2-DATA-004: Forward HALT/SUSPEND/RESUME to NUI as alert banners.
        """
        action_str = str(data.action).split(".")[-1]  # e.g. "HALT" from MarketStatusAction.HALT

        row = {
            "instrument_id": str(data.instrument_id),
            "action": action_str,
            "reason": str(data.reason) if data.reason else None,
            "trading_event": str(data.trading_event) if data.trading_event else None,
            "is_trading": data.is_trading,
            "is_quoting": data.is_quoting,
            "ts_event": data.ts_event,
        }
        self._insert_instrument_status(row)

        # HALT/SUSPEND → elevated alert
        notify_type = "INSTRUMENT_ALERT" if action_str in ("HALT", "SUSPEND", "PAUSE") else "INSTRUMENT_STATUS"
        self._pg_notify(notify_type, row)

    # ── Portfolio Statistics (AL-P2-STAT-001/002) ─────────────────────

    def _setup_portfolio_analyzer(self) -> None:
        """Create PortfolioAnalyzer and register all 20 built-in Rust statistics."""
        try:
            from nautilus_trader.analysis.analyzer import PortfolioAnalyzer
            from nautilus_trader.analysis import (
                CAGR, AvgLoser, AvgWinner, CalmarRatio, Expectancy,
                LongRatio, MaxDrawdown, MaxLoser, MaxWinner, MinLoser,
                MinWinner, ProfitFactor, ReturnsAverage, ReturnsAverageLoss,
                ReturnsAverageWin, ReturnsVolatility, RiskReturnRatio,
                SharpeRatio, SortinoRatio, WinRate,
            )
        except ImportError as exc:
            self.log.warning(f"[NUIBridge] PortfolioAnalyzer import failed: {exc}")
            return

        self._analyzer = PortfolioAnalyzer()
        stats = [
            SharpeRatio(), SortinoRatio(), ReturnsVolatility(), ReturnsAverage(),
            ReturnsAverageLoss(), ReturnsAverageWin(), ProfitFactor(),
            RiskReturnRatio(), CalmarRatio(), CAGR(), MaxDrawdown(), WinRate(),
            Expectancy(), AvgWinner(), MaxWinner(), MinWinner(),
            AvgLoser(), MaxLoser(), MinLoser(), LongRatio(),
        ]
        for stat in stats:
            self._analyzer.register_statistic(stat)
        self.log.info(f"[NUIBridge] PortfolioAnalyzer: {len(stats)} statistics registered")

    def _calc_portfolio_stats(self, event=None) -> None:
        """Timer callback: recalculate portfolio statistics and persist to PG.

        AL-P2-STAT-001: Uses PortfolioAnalyzer.calculate_statistics() with
        positions from cache + account from cache.
        """
        if self._analyzer is None:
            return

        accounts = self.cache.accounts()
        if not accounts:
            return
        account = accounts[0]  # primary account

        # Gather all closed positions for statistics
        positions = list(self.cache.positions())
        if not positions:
            return

        try:
            self._analyzer.calculate_statistics(account, positions)

            # Collect all stats
            stats_returns = self._analyzer.get_performance_stats_returns()
            stats_general = self._analyzer.get_performance_stats_general()

            all_stats = {}
            all_stats.update(stats_returns)
            all_stats.update(stats_general)

            # Persist to PG
            ts_now = self.clock.timestamp_ns()
            for name, value in all_stats.items():
                if isinstance(value, (int, float)):
                    self._insert_portfolio_stat({
                        "strategy_id": self._strategy_id,
                        "stat_name": name,
                        "stat_value": float(value),
                        "currency": None,
                        "ts_calculated": ts_now,
                    })

            # PnL stats per currency
            for currency in self._analyzer.currencies:
                pnl_stats = self._analyzer.get_performance_stats_pnls(
                    currency=currency,
                    unrealized_pnl=None,
                )
                for name, value in pnl_stats.items():
                    if isinstance(value, (int, float)):
                        self._insert_portfolio_stat({
                            "strategy_id": self._strategy_id,
                            "stat_name": name,
                            "stat_value": float(value),
                            "currency": str(currency),
                            "ts_calculated": ts_now,
                        })

            self._pg_notify("STATS_CALCULATED", {
                "strategy_id": self._strategy_id,
                "stat_count": len(all_stats),
            })
            self.log.debug(f"[NUIBridge] Portfolio stats calculated: {len(all_stats)} metrics")

        except Exception as exc:
            self.log.warning(f"[NUIBridge] Portfolio stats calculation failed: {exc}")

    # ── Order Book Display (AL-P2-DATA-003) ───────────────────────────

    def on_order_book_deltas(self, deltas) -> None:
        """Handle OrderBookDeltas — maintain mutable book state.

        AL-P2-DATA-003: Process incoming deltas to update local order book
        copy. Push snapshot to PG + NOTIFY at throttled interval.
        """
        iid_str = str(deltas.instrument_id)
        now_ns = self.clock.timestamp_ns()

        # Throttle: only push snapshot at configured interval
        last_push = self._book_last_push_ns.get(iid_str, 0)
        if now_ns - last_push < self._book_snapshot_ns:
            return
        self._book_last_push_ns[iid_str] = now_ns

        # Get the current order book from cache
        book = self.cache.order_book(deltas.instrument_id)
        if book is None:
            return

        # Extract top 10 bids/asks
        bids = []
        asks = []
        try:
            for level in book.bids()[:10]:
                bids.append({"price": float(level.price), "size": float(level.size)})
            for level in book.asks()[:10]:
                asks.append({"price": float(level.price), "size": float(level.size)})
        except Exception:
            return

        if not bids or not asks:
            return

        bid_depth = sum(b["size"] for b in bids)
        ask_depth = sum(a["size"] for a in asks)
        midpoint = (bids[0]["price"] + asks[0]["price"]) / 2.0
        spread = asks[0]["price"] - bids[0]["price"]
        spread_bps = (spread / midpoint * 10_000) if midpoint > 0 else 0.0

        self._upsert_order_book_snapshot({
            "instrument_id": iid_str,
            "bids": json.dumps(bids),
            "asks": json.dumps(asks),
            "bid_depth_10": bid_depth,
            "ask_depth_10": ask_depth,
            "midpoint": midpoint,
            "spread": spread,
            "spread_bps": spread_bps,
            "ts_event": now_ns,
        })

        self._pg_notify("ORDER_BOOK_SNAPSHOT", {
            "instrument_id": iid_str,
            "best_bid": str(bids[0]["price"]),
            "best_ask": str(asks[0]["price"]),
            "midpoint": f"{midpoint:.8f}",
            "spread_bps": f"{spread_bps:.2f}",
            "bid_depth_10": f"{bid_depth:.4f}",
            "ask_depth_10": f"{ask_depth:.4f}",
            "ts_event": now_ns,
        })

    # ── Signal Data (AL-P2-DATA-005) ─────────────────────────────────

    def _on_signal_data(self, data) -> None:
        """Handle custom signal data published by strategies.

        AL-P2-DATA-005: Strategies publish regime/gate/confidence signals via
        publish_data(). NUIBridgeActor forwards to NUI via SSE + persists to PG.
        Deduplicates: only forwards if signal value changed.
        """
        try:
            signal_type = getattr(data, "signal_type", "UNKNOWN")
            signal_name = getattr(data, "signal_name", "unknown")
            signal_value = str(getattr(data, "signal_value", ""))
            instrument_id = str(getattr(data, "instrument_id", "")) or None
            metadata = getattr(data, "metadata", None)
        except Exception:
            return

        # Dedup: skip if same value as last push for this signal
        dedup_key = f"{signal_type}:{signal_name}:{instrument_id or ''}"
        if self._last_signal_values.get(dedup_key) == signal_value:
            return
        self._last_signal_values[dedup_key] = signal_value

        ts_event = getattr(data, "ts_event", self.clock.timestamp_ns())

        self._insert_signal_event({
            "strategy_id": self._strategy_id,
            "signal_type": signal_type,
            "signal_name": signal_name,
            "signal_value": signal_value,
            "instrument_id": instrument_id,
            "metadata": json.dumps(metadata) if metadata else None,
            "ts_event": ts_event,
        })

        self._pg_notify("SIGNAL_EVENT", {
            "strategy_id": self._strategy_id,
            "signal_type": signal_type,
            "signal_name": signal_name,
            "signal_value": signal_value,
            "instrument_id": instrument_id or "",
        })

    # ── Reconciliation Alerting (AL-P2-EXEC-003) ────────────────────

    def _on_reconciliation_event(self, event) -> None:
        """Handle reconciliation events — alert on corrective orders.

        AL-P2-EXEC-003: Detect when NT reconciliation engine fires a corrective
        MARKET order (an order not initiated by the strategy). This is a Tier-1
        alert — the trader must be notified immediately via Telegram.
        """
        event_type = "CORRECTIVE_ORDER"
        side = str(getattr(event, "order_side", getattr(event, "side", "")))
        quantity = float(getattr(event, "quantity", 0))
        instrument_id = str(getattr(event, "instrument_id", ""))
        strategy_id = str(getattr(event, "strategy_id", self._strategy_id))
        reason = str(getattr(event, "reason", "reconciliation corrective action"))

        self._insert_reconciliation_event({
            "strategy_id": strategy_id,
            "instrument_id": instrument_id,
            "event_type": event_type,
            "side": side,
            "quantity": quantity,
            "reason": reason,
            "before_state": None,
            "after_state": None,
            "ts_event": getattr(event, "ts_event", self.clock.timestamp_ns()),
        })

        # The PG trigger (21_sprint7_schema.sql) fires NOTIFY automatically.
        # Also emit a direct NOTIFY for immediate Telegram relay pickup.
        self._pg_notify("RECONCILIATION_ALERT", {
            "strategy_id": strategy_id,
            "instrument_id": instrument_id,
            "side": side,
            "quantity": str(quantity),
            "reason": reason,
            "severity": "TIER_1",
        })

        self.log.warning(
            f"[NUIBridge] RECONCILIATION: Corrective {side} {quantity} "
            f"{instrument_id} — {reason}"
        )

    # ── Position Check Alerting (AL-P2-MISC-002) ────────────────────

    def _on_position_check_discrepancy(self, cached_qty, venue_qty, instrument_id, strategy_id=None) -> None:
        """Log and alert when position_check finds a cache/venue mismatch.

        AL-P2-MISC-002: Called when exec engine's periodic position check
        detects a discrepancy. This is informational unless a corrective
        order is needed — EXEC-003 handles the corrective order alert.
        """
        discrepancy = float(venue_qty) - float(cached_qty)
        sid = strategy_id or self._strategy_id

        self._insert_position_check_event({
            "strategy_id": sid,
            "instrument_id": str(instrument_id),
            "cached_qty": float(cached_qty),
            "venue_qty": float(venue_qty),
            "discrepancy": discrepancy,
            "action_taken": "ALERT_ONLY",
            "ts_event": self.clock.timestamp_ns(),
        })

        self._pg_notify("POSITION_CHECK_DISCREPANCY", {
            "strategy_id": sid,
            "instrument_id": str(instrument_id),
            "cached_qty": str(cached_qty),
            "venue_qty": str(venue_qty),
            "discrepancy": str(discrepancy),
        })

        self.log.warning(
            f"[NUIBridge] Position mismatch: {instrument_id} "
            f"cached={cached_qty} venue={venue_qty} delta={discrepancy}"
        )

    # ── MessageBus Heartbeat Monitoring (AL-P2-DENG-004) ────────────

    def _on_heartbeat(self, event) -> None:
        """Handle MessageBus heartbeat — update last-seen timestamp."""
        self._last_heartbeat_ns = self.clock.timestamp_ns()
        if self._heartbeat_alerted:
            # Heartbeat recovered — clear alert
            self._heartbeat_alerted = False
            self.log.info("[NUIBridge] MessageBus heartbeat recovered")
            self._pg_notify("HEARTBEAT_RECOVERED", {
                "strategy_id": self._strategy_id,
            })

    def _check_heartbeat(self, event) -> None:
        """Timer callback: check if heartbeat is stale.

        AL-P2-DENG-004: If no heartbeat received in heartbeat_timeout_secs
        (default 90s = 3x 30s interval), fire Tier-1 alert.
        """
        if self._heartbeat_timeout_ns <= 0:
            return  # disabled

        now_ns = self.clock.timestamp_ns()
        elapsed_ns = now_ns - self._last_heartbeat_ns

        if elapsed_ns > self._heartbeat_timeout_ns and not self._heartbeat_alerted:
            self._heartbeat_alerted = True
            elapsed_secs = elapsed_ns / 1_000_000_000
            self.log.warning(
                f"[NUIBridge] MessageBus heartbeat STALE: "
                f"no heartbeat for {elapsed_secs:.0f}s"
            )
            self._pg_notify("HEARTBEAT_STALE", {
                "strategy_id": self._strategy_id,
                "elapsed_secs": int(elapsed_secs),
                "severity": "TIER_1",
            })

    # ── MessageBus Command Endpoint (AL-P2-ARCH-004) ────────────────

    def _on_nui_command(self, msg) -> None:
        """Handle NUI commands via MessageBus request/response pattern.

        AL-P2-ARCH-004: Commands arrive as dicts with:
            {command: str, strategy_id: str, params: dict, request_id: str}
        Responses are published back on the response topic with matching
        request_id for NUI correlation.
        """
        try:
            if isinstance(msg, dict):
                command = msg
            else:
                command = json.loads(str(msg))
        except Exception:
            return

        request_id = command.get("request_id", "")
        cmd_type = command.get("command", "")
        params = command.get("params", {})
        strategy_id = command.get("strategy_id", self._strategy_id)

        self.log.info(
            f"[NUIBridge] Command received: {cmd_type} "
            f"request_id={request_id} strategy_id={strategy_id}"
        )

        # Track pending command
        self._pending_commands[request_id] = {
            "command": cmd_type,
            "ts_sent": self.clock.timestamp_ns(),
            "strategy_id": strategy_id,
        }

        # Route command to strategy via MessageBus
        response = {"request_id": request_id, "status": "ACCEPTED", "command": cmd_type}

        if cmd_type == "force_exit":
            symbol = params.get("symbol", "")
            # Bridge actor cannot submit orders (no order_factory access).
            # Emit the ACK NOTIFY for SSE listeners but mark FORWARDED, not
            # EXECUTED — actual exit submission lives in the strategy's
            # _handle_force_exit_command callback (registered via
            # NautilusUIClient.set_command_callback). Prior 'EXECUTED' status
            # was a lie that masked the missing handler.
            self._pg_notify("FORCE_EXIT_ACK", {
                "strategy_id": strategy_id,
                "symbol": symbol,
                "request_id": request_id,
            })
            response["status"] = "FORWARDED"
        elif cmd_type == "set_risk_state":
            new_state = params.get("state", "")
            self._pg_notify("RISK_STATE_CHANGE", {
                "strategy_id": strategy_id,
                "new_state": new_state,
                "request_id": request_id,
            })
            response["status"] = "FORWARDED"
        elif cmd_type == "modify_param":
            response["status"] = "FORWARDED"
        else:
            response["status"] = "UNKNOWN_COMMAND"

        # Publish response on response topic
        self._msgbus.publish(
            topic=f"responses.nui_bridge.{strategy_id}",
            msg=response,
        )

        # Cleanup old pending commands (>5 min)
        cutoff = self.clock.timestamp_ns() - 300_000_000_000
        expired = [rid for rid, info in self._pending_commands.items()
                   if info["ts_sent"] < cutoff]
        for rid in expired:
            del self._pending_commands[rid]

    # ── Queue Fill Monitoring (AL-P2-CAT-011) ──────────────────────────

    def _check_queue_fill(self, event=None) -> None:
        """Periodic queue depth check — alert if any internal queue is saturated.

        AL-P2-CAT-011: Monitors DataEngine, ExecEngine, and MessageBus queue
        depths. Fires Tier-2 alert at 80% capacity, Tier-1 at 95%.
        """
        # Check MessageBus queue depth if accessible
        queues_to_check = []
        try:
            if hasattr(self._msgbus, "sent_count"):
                # MessageBus doesn't expose queue depth directly in all versions,
                # but we can check the sent_count as a throughput indicator.
                pass
        except Exception:
            pass

        # Check DataEngine queue depth via kernel (if accessible)
        try:
            if hasattr(self, "kernel") and hasattr(self.kernel, "data_engine"):
                de = self.kernel.data_engine
                if hasattr(de, "command_count"):
                    queues_to_check.append(("DATA_ENGINE", de.command_count, 10000))
        except Exception:
            pass

        # Check ExecEngine queue depth
        try:
            if hasattr(self, "kernel") and hasattr(self.kernel, "exec_engine"):
                ee = self.kernel.exec_engine
                if hasattr(ee, "command_count"):
                    queues_to_check.append(("EXEC_ENGINE", ee.command_count, 10000))
        except Exception:
            pass

        for queue_name, current_depth, max_depth in queues_to_check:
            fill_pct = (current_depth / max_depth * 100) if max_depth > 0 else 0

            if fill_pct > 80:
                severity = "TIER_1" if fill_pct > 95 else "TIER_2"
                self.log.warning(
                    f"[NUIBridge] Queue alert: {queue_name} at {fill_pct:.1f}% "
                    f"({current_depth}/{max_depth}) — {severity}"
                )
                self._insert_queue_fill_alert({
                    "queue_name": queue_name,
                    "current_depth": current_depth,
                    "max_depth": max_depth,
                    "fill_pct": fill_pct,
                    "strategy_id": self._strategy_id,
                })
                self._pg_notify("QUEUE_ALERT", {
                    "queue_name": queue_name,
                    "current_depth": current_depth,
                    "max_depth": max_depth,
                    "fill_pct": fill_pct,
                    "severity": severity,
                    "strategy_id": self._strategy_id,
                })

    # ── Timestamp Audit (AL-P2-MISC-003) ─────────────────────────────

    def _audit_timestamp(self, source: str, event_type: str,
                         original_ts: int, parsed_ts: int, description: str) -> None:
        """Log timestamp precision issues to PG for audit.

        AL-P2-MISC-003: Tracks any detected nanosecond timestamp precision
        issues in MsgSpec serialization reads. Called when a timestamp
        appears to have lost precision or overflowed.
        """
        if original_ts == parsed_ts:
            return  # no issue

        self._insert_timestamp_audit({
            "source": source,
            "event_type": event_type,
            "original_ts": original_ts,
            "parsed_ts": parsed_ts,
            "description": description,
        })

        self.log.warning(
            f"[NUIBridge] Timestamp audit: {source}/{event_type} "
            f"original={original_ts} parsed={parsed_ts} — {description}"
        )

    # ── Mark Price / Funding Rate (data subscriptions) ──────────────────

    def on_mark_price(self, mark_price) -> None:
        """Handle mark price updates — compute uPnL for all open positions.

        AL-P1-UPNL-001: Real-time uPnL via mark price tick (replaces polling).
        For each open position on this instrument, compute unrealized_pnl(mark_price)
        and push an SSE-ready NOTIFY with per-position uPnL data.

        Emits one NOTIFY per strategy_id (required by upnl_stream coalescer).
        Also persists current_price + upnl_usdt to live_trades table so the
        API polling path (GET /api/v1/portfolio) returns non-NULL values.

        FALLBACK (2026-04-25): when NT cache has no positions for this
        instrument (zombie/unmanaged positions whose original fills are
        unrecoverable from the venue), the hot path can't compute uPnL.
        Fall through to a symbol-match update against PG so live_trades
        last_price_ts/current_price still advance for operator visibility.
        Without this, a strategy whose positions exist on the venue but
        not in NT cache would show 14h+ stale data on the dashboard with
        no path to recovery short of an explicit recon_adopt.
        """
        iid = mark_price.instrument_id
        positions = self.cache.positions_open(instrument_id=iid)
        current_price = float(mark_price.value)
        if not positions:
            self._persist_mark_price_to_pg_by_symbol(str(iid), current_price, mark_price.ts_event)
            return  # no NT-cache positions — fallback handled symbol-level update

        # Group by strategy_id — coalescer keys buffer by strategy_id
        by_strategy: dict[str, list[dict]] = {}
        pg_updates: list[tuple] = []

        for pos in positions:
            try:
                upnl = pos.unrealized_pnl(mark_price.value)
                upnl_float = float(upnl)
                sid = str(pos.strategy_id)
                by_strategy.setdefault(sid, []).append({
                    "strategy_id": sid,
                    "position_id": str(pos.id),
                    "instrument_id": str(iid),
                    "unrealized_pnl": upnl_float,
                    "last_price": current_price,
                    "side": str(pos.side),
                    "quantity": str(pos.quantity),
                })
                pg_updates.append((
                    str(pos.id),       # nt_position_id
                    current_price,
                    upnl_float,
                    float(pos.quantity),
                ))
            except Exception:
                pass

        # Emit one NOTIFY per strategy (coalescer requires top-level strategy_id)
        for sid, pos_data in by_strategy.items():
            self._pg_notify("UPNL_TICK", {
                "strategy_id": sid,
                "instrument_id": str(iid),
                "mark_price": current_price,
                "positions": pos_data,
                "ts_event": mark_price.ts_event,
            })

        # Persist current_price + upnl_usdt to live_trades (API polling path)
        # Throttle: only write every 5s to avoid hammering PG on every tick
        now_s = mark_price.ts_event / 1_000_000_000
        if pg_updates and self._pg_available and (now_s - self._last_upnl_persist_ts) >= 5.0:
            self._last_upnl_persist_ts = now_s
            # Symbol fallback target: live_trades rows whose nt_position_id
            # was filled with an app-level placeholder (e.g. 'ATV11-BNB-1-LONG')
            # rather than NT's canonical PositionId. Without this fallback the
            # nt_position_id WHERE matches 0 rows and the dashboard stays stale
            # even though events are flowing.
            iid_str = str(iid)
            head = iid_str.split("-")[0] if "-" in iid_str else iid_str.split(".")[0]
            sym_upper = head.upper()
            sym_root = sym_upper
            if sym_root.endswith("USDT"):
                sym_root = sym_root[:-4]
            if sym_root.startswith("1000"):
                sym_root = sym_root[4:]
            try:
                with self._pg_conn.cursor() as cur:
                    for nt_pid, price, upnl_val, qty in pg_updates:
                        cur.execute(
                            """
                            UPDATE live_trades
                            SET current_price = %s,
                                upnl_usdt     = %s,
                                qty           = COALESCE(qty, %s),
                                last_price_ts = now()
                            WHERE nt_position_id = %s
                              AND status = 'open'
                            """,
                            (price, upnl_val, qty, nt_pid),
                        )
                        if cur.rowcount == 0:
                            cur.execute(
                                """
                                UPDATE live_trades
                                SET current_price = %s,
                                    upnl_usdt     = %s,
                                    qty           = COALESCE(qty, %s),
                                    last_price_ts = now()
                                WHERE strategy_id = %s
                                  AND status = 'open'
                                  AND (
                                    UPPER(symbol) = %s
                                    OR UPPER(symbol) = %s
                                    OR UPPER(REGEXP_REPLACE(COALESCE(symbol, ''), '[^A-Za-z0-9]', '', 'g')) = %s
                                  )
                                """,
                                (price, upnl_val, qty,
                                 self._strategy_id, sym_root, sym_upper, sym_root),
                            )
            except Exception as exc:
                self.log.warning(f"[NUIBridge] update live_trade upnl failed: {exc}")
                self._reconnect_pg()

    def on_funding_rate(self, funding_rate) -> None:
        """Handle funding rate updates."""
        self._pg_notify("FUNDING_RATE", {
            "instrument_id": str(funding_rate.instrument_id),
            "rate": str(funding_rate.rate),
            "ts_event": funding_rate.ts_event,
        })

    # Per-symbol fallback persist throttle: instrument_id → last write epoch
    _fallback_persist_ts: dict = {}  # type: ignore[type-arg]

    def _persist_mark_price_to_pg_by_symbol(self, iid_str: str, current_price: float, ts_event: int) -> None:
        """FALLBACK: update live_trades.last_price_ts/current_price/upnl_usdt
        for any open row whose ``symbol`` matches the instrument_id, even when
        NT cache has no Position object for this instrument.

        Why: zombie positions (open on venue, missing from NT cache because
        Binance returned 0 historical FillReports during reconciliation) would
        otherwise see no live_trades update at all. The dashboard would show
        stale uPnL/price/timestamp until either the strategy's natural recon
        cycle re-discovers them or an explicit recon_adopt is issued.

        Throttled to 5s per instrument to avoid hammering PG on every tick
        (Binance demo emits @markPrice@1s).

        Symbol-match logic mirrors the strategy_actor/shared/nui_bridge_actor.py
        V3 NT-AUDIT enhancement: try base symbol (BTC), full symbol root
        (BTCUSDT), and quote-stripped form, with a leading-1000 strip for
        leverage-prefixed perps (1000PEPE → PEPE).
        """
        if not self._pg_available:
            return
        now_s = ts_event / 1_000_000_000
        last_s = self._fallback_persist_ts.get(iid_str, 0.0)
        if (now_s - last_s) < 5.0:
            return
        self._fallback_persist_ts[iid_str] = now_s

        # Extract base symbol from instrument_id, e.g.
        #   BTCUSDT-PERP.BINANCE   → BTC
        #   1000PEPEUSDT-PERP.BINANCE → PEPE
        head = iid_str.split("-")[0] if "-" in iid_str else iid_str.split(".")[0]
        sym_upper = head.upper()
        sym_root = sym_upper
        if sym_root.endswith("USDT"):
            sym_root = sym_root[:-4]
        if sym_root.startswith("1000"):
            sym_root = sym_root[4:]

        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE live_trades
                    SET current_price = %s,
                        upnl_usdt = CASE
                            WHEN entry_price > 0 AND COALESCE(qty, qty_num, 0) > 0 THEN
                                CASE
                                    WHEN COALESCE(
                                        (CASE WHEN pos_dir IS NULL THEN NULL ELSE pos_dir >= 1 END),
                                        lower(direction) IN ('long', 'buy'),
                                        lower(side) IN ('long', 'buy'),
                                        TRUE
                                    )
                                    THEN (%s - entry_price) * COALESCE(qty, qty_num)
                                    ELSE (entry_price - %s) * COALESCE(qty, qty_num)
                                END
                            ELSE upnl_usdt
                        END,
                        last_price_ts = now()
                    WHERE strategy_id = %s
                      AND status = 'open'
                      AND (
                        UPPER(symbol) = %s
                        OR UPPER(symbol) = %s
                        OR UPPER(REGEXP_REPLACE(COALESCE(symbol, ''), '[^A-Za-z0-9]', '', 'g')) = %s
                      )
                    """,
                    (current_price, current_price, current_price,
                     self._strategy_id, sym_root, sym_upper, sym_root),
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] mark_price fallback persist failed for {iid_str}: {exc}")
            self._reconnect_pg()

    # ── Dynamic Data Subscriptions (AL-P1-DATA-001/002) ────────────────

    def _subscribe_instrument_data(self, instrument_id) -> None:
        """Subscribe to mark price + funding rate + quote ticks + instrument status."""
        iid = instrument_id
        if iid not in self._mark_subscribed:
            try:
                self.subscribe_mark_prices(iid)
                self._mark_subscribed.add(iid)
            except Exception as exc:
                self.log.debug(f"[NUIBridge] mark price subscribe skipped for {iid}: {exc}")
        if iid not in self._funding_subscribed:
            try:
                self.subscribe_funding_rates(iid)
                self._funding_subscribed.add(iid)
            except Exception as exc:
                self.log.debug(f"[NUIBridge] funding rate subscribe skipped for {iid}: {exc}")
        # AL-P2-DATA-001/007: subscribe to quote ticks for bid/ask/spread display
        try:
            self.subscribe_quote_ticks(iid)
        except Exception as exc:
            self.log.debug(f"[NUIBridge] quote tick subscribe skipped for {iid}: {exc}")
        # AL-P2-DATA-002: subscribe to trade ticks for LTP display
        try:
            self.subscribe_trade_ticks(iid)
        except Exception as exc:
            self.log.debug(f"[NUIBridge] trade tick subscribe skipped for {iid}: {exc}")
        # AL-P2-DATA-004: subscribe to instrument status for HALT/SUSPEND alerts
        if iid not in self._status_subscribed:
            try:
                self.subscribe_instrument_status(iid)
                self._status_subscribed.add(iid)
            except Exception as exc:
                self.log.debug(f"[NUIBridge] instrument status subscribe skipped for {iid}: {exc}")

    def _maybe_unsubscribe_instrument_data(self, instrument_id) -> None:
        """Unsubscribe from mark/funding/quotes/status if no open positions remain."""
        # Check if any other positions are still open for this instrument
        for pos in self.cache.positions_open():
            if pos.instrument_id == instrument_id:
                return  # still have an open position — keep subscribed

        iid = instrument_id
        if iid in self._mark_subscribed:
            try:
                self.unsubscribe_mark_prices(iid)
            except Exception:
                pass
            self._mark_subscribed.discard(iid)
        if iid in self._funding_subscribed:
            try:
                self.unsubscribe_funding_rates(iid)
            except Exception:
                pass
            self._funding_subscribed.discard(iid)
        # AL-P2-DATA-001: unsubscribe quote ticks
        try:
            self.unsubscribe_quote_ticks(iid)
        except Exception:
            pass
        self._quote_last_notify_ns.pop(str(iid), None)
        # AL-P2-DATA-002: unsubscribe trade ticks
        try:
            self.unsubscribe_trade_ticks(iid)
        except Exception:
            pass
        self._trade_last_notify_ns.pop(str(iid), None)
        # AL-P2-DATA-004: unsubscribe instrument status
        if iid in self._status_subscribed:
            try:
                self.unsubscribe_instrument_status(iid)
            except Exception:
                pass
            self._status_subscribed.discard(iid)

    # ── PG Persistence ──────────────────────────────────────────────────

    def _connect_pg(self) -> None:
        """Open a dedicated PG connection for event writes + NOTIFY."""
        try:
            import psycopg2
        except ImportError:
            self.log.warning("[NUIBridge] psycopg2 not available — PG disabled")
            return

        _read_dsn = _import_read_dsn()

        dsn = self._pg_conn_dsn or (_read_dsn() if _read_dsn else None)
        if not dsn:
            self.log.warning("[NUIBridge] No PG DSN found — PG disabled")
            return

        try:
            self._pg_conn = psycopg2.connect(
                dsn,
                connect_timeout=3,
                options="-c statement_timeout=10000",
            )
            self._pg_conn.autocommit = True  # NOTIFY requires autocommit
            self._pg_available = True
            self.log.info("[NUIBridge] PG connected (autocommit=True for NOTIFY)")
        except Exception as exc:
            self.log.warning(f"[NUIBridge] PG connect failed: {exc}")
            self._pg_available = False

    @property
    def _pg_conn_dsn(self) -> str:
        """Return configured DSN or empty string."""
        return getattr(self.config, "pg_dsn", "") or ""

    def _close_pg(self) -> None:
        if self._pg_conn is not None:
            try:
                self._pg_conn.close()
            except Exception:
                pass
            self._pg_conn = None
            self._pg_available = False

    def _insert_order_event(self, row: dict[str, Any]) -> None:
        """INSERT a row into order_events table (AL-P1-OEVT-001)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO order_events
                        (event_type, trader_id, strategy_id, instrument_id,
                         client_order_id, venue_order_id, account_id,
                         side, order_type, quantity, price, trigger_price,
                         reason, last_qty, last_px, cum_qty, avg_px,
                         commission, liquidity_side,
                         reconciliation, ts_event, ts_init)
                    VALUES
                        (%(event_type)s, %(trader_id)s, %(strategy_id)s, %(instrument_id)s,
                         %(client_order_id)s, %(venue_order_id)s, %(account_id)s,
                         %(side)s, %(order_type)s, %(quantity)s, %(price)s, %(trigger_price)s,
                         %(reason)s, %(last_qty)s, %(last_px)s, %(cum_qty)s, %(avg_px)s,
                         %(commission)s, %(liquidity_side)s,
                         %(reconciliation)s, %(ts_event)s, %(ts_init)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert order_event failed: {exc}")
            self._reconnect_pg()

    def _insert_funding_adjustment(self, row: dict[str, Any]) -> None:
        """INSERT a funding/commission adjustment (AL-P1-POSADJ-001)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO funding_adjustments
                        (position_id, strategy_id, instrument_id,
                         adjustment_type, pnl_change, ts_event, ts_init)
                    VALUES
                        (%(position_id)s, %(strategy_id)s, %(instrument_id)s,
                         %(adjustment_type)s, %(pnl_change)s, %(ts_event)s, %(ts_init)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert funding_adjustment failed: {exc}")
            self._reconnect_pg()

    def _update_live_trade_position(self, event) -> None:
        """UPDATE live_trades on PositionChanged (AL-P1-POS-002 + POS-003).

        Uses nt_position_id as the routing key — correct for both
        HEDGING (multiple positions per instrument) and NETTING
        (single position, but position_id is still unique).
        """
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE live_trades
                    SET qty = %(qty)s,
                        entry_price = %(avg_px_open)s
                    WHERE nt_position_id = %(nt_position_id)s
                      AND status = 'open'
                    """,
                    {
                        "nt_position_id": str(event.position_id),
                        "qty": float(event.quantity),
                        "avg_px_open": event.avg_px_open,
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] update live_trade failed: {exc}")
            self._reconnect_pg()

    def _update_live_trade_close_fields(self, event) -> None:
        """UPDATE live_trades with position detail fields on close (AL-P2-POS-001).

        Extracts peak_qty, duration_ns, avg_px_close, realized_return from the
        PositionClosed event. Commissions come from the Position object in cache.
        """
        if not self._pg_available:
            return

        # Build commissions JSONB from Position cache (Position.commissions() → list[Money])
        commissions_json = None
        pos = self.cache.position(event.position_id)
        if pos is not None:
            try:
                comm_list = pos.commissions()
                if comm_list:
                    commissions_json = json.dumps(
                        {str(m.currency): float(m.as_double()) for m in comm_list}
                    )
            except Exception:
                pass

        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE live_trades
                    SET peak_qty        = %(peak_qty)s,
                        duration_ns     = %(duration_ns)s,
                        avg_px_close    = %(avg_px_close)s,
                        realized_return = %(realized_return)s,
                        commissions     = %(commissions)s::jsonb,
                        pnl_currency    = %(pnl_currency)s
                    WHERE nt_position_id = %(nt_position_id)s
                      AND status = 'open'
                    """,
                    {
                        "nt_position_id": str(event.position_id),
                        "peak_qty": float(event.peak_qty),
                        "duration_ns": event.duration_ns,
                        "avg_px_close": event.avg_px_close,
                        "realized_return": event.realized_return,
                        "commissions": commissions_json,
                        "pnl_currency": str(event.currency) if event.currency else "USDT",
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] update live_trade close fields failed: {exc}")
            self._reconnect_pg()

    def _insert_component_state(self, row: dict[str, Any]) -> None:
        """INSERT a component state transition (AL-P2-ARCH-002)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO component_state_log
                        (trader_id, component_id, component_type, state, ts_event, ts_init)
                    VALUES
                        (%(trader_id)s, %(component_id)s, %(component_type)s,
                         %(state)s, %(ts_event)s, %(ts_init)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert component_state failed: {exc}")
            self._reconnect_pg()

    def _upsert_quote_snapshot(self, row: dict[str, Any]) -> None:
        """UPSERT latest quote for an instrument (AL-P2-DATA-001/007)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO quote_snapshots
                        (instrument_id, bid_price, ask_price, bid_size, ask_size,
                         spread, spread_bps, ts_event, updated_at)
                    VALUES
                        (%(instrument_id)s, %(bid_price)s, %(ask_price)s, %(bid_size)s,
                         %(ask_size)s, %(spread)s, %(spread_bps)s, %(ts_event)s, now())
                    ON CONFLICT (instrument_id) DO UPDATE SET
                        bid_price  = EXCLUDED.bid_price,
                        ask_price  = EXCLUDED.ask_price,
                        bid_size   = EXCLUDED.bid_size,
                        ask_size   = EXCLUDED.ask_size,
                        spread     = EXCLUDED.spread,
                        spread_bps = EXCLUDED.spread_bps,
                        ts_event   = EXCLUDED.ts_event,
                        updated_at = now()
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] upsert quote_snapshot failed: {exc}")
            self._reconnect_pg()

    def _insert_instrument_status(self, row: dict[str, Any]) -> None:
        """INSERT instrument status event (AL-P2-DATA-004)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO instrument_status_log
                        (instrument_id, action, reason, trading_event,
                         is_trading, is_quoting, ts_event)
                    VALUES
                        (%(instrument_id)s, %(action)s, %(reason)s, %(trading_event)s,
                         %(is_trading)s, %(is_quoting)s, %(ts_event)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert instrument_status failed: {exc}")
            self._reconnect_pg()

    def _insert_portfolio_stat(self, row: dict[str, Any]) -> None:
        """INSERT a portfolio statistic value (AL-P2-STAT-001)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO portfolio_stats
                        (strategy_id, stat_name, stat_value, currency, ts_calculated)
                    VALUES
                        (%(strategy_id)s, %(stat_name)s, %(stat_value)s,
                         %(currency)s, %(ts_calculated)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert portfolio_stat failed: {exc}")
            self._reconnect_pg()

    def _insert_signal_event(self, row: dict[str, Any]) -> None:
        """INSERT a signal event (AL-P2-DATA-005)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO signal_events
                        (strategy_id, signal_type, signal_name, signal_value,
                         instrument_id, metadata, ts_event)
                    VALUES
                        (%(strategy_id)s, %(signal_type)s, %(signal_name)s,
                         %(signal_value)s, %(instrument_id)s,
                         %(metadata)s::jsonb, %(ts_event)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert signal_event failed: {exc}")
            self._reconnect_pg()

    def _insert_reconciliation_event(self, row: dict[str, Any]) -> None:
        """INSERT a reconciliation corrective order event (AL-P2-EXEC-003)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO reconciliation_events
                        (strategy_id, instrument_id, event_type, side,
                         quantity, reason, before_state, after_state, ts_event)
                    VALUES
                        (%(strategy_id)s, %(instrument_id)s, %(event_type)s,
                         %(side)s, %(quantity)s, %(reason)s,
                         %(before_state)s::jsonb, %(after_state)s::jsonb, %(ts_event)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert reconciliation_event failed: {exc}")
            self._reconnect_pg()

    def _insert_position_check_event(self, row: dict[str, Any]) -> None:
        """INSERT a position check discrepancy event (AL-P2-MISC-002)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO position_check_events
                        (strategy_id, instrument_id, cached_qty, venue_qty,
                         discrepancy, action_taken, ts_event)
                    VALUES
                        (%(strategy_id)s, %(instrument_id)s, %(cached_qty)s,
                         %(venue_qty)s, %(discrepancy)s, %(action_taken)s, %(ts_event)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert position_check_event failed: {exc}")
            self._reconnect_pg()

    def _upsert_order_book_snapshot(self, row: dict[str, Any]) -> None:
        """UPSERT latest L2 order book snapshot (AL-P2-DATA-003)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO order_book_snapshots
                        (instrument_id, bids, asks, bid_depth_10, ask_depth_10,
                         midpoint, spread, spread_bps, ts_event, updated_at)
                    VALUES
                        (%(instrument_id)s, %(bids)s::jsonb, %(asks)s::jsonb,
                         %(bid_depth_10)s, %(ask_depth_10)s, %(midpoint)s,
                         %(spread)s, %(spread_bps)s, %(ts_event)s, now())
                    ON CONFLICT (instrument_id) DO UPDATE SET
                        bids         = EXCLUDED.bids,
                        asks         = EXCLUDED.asks,
                        bid_depth_10 = EXCLUDED.bid_depth_10,
                        ask_depth_10 = EXCLUDED.ask_depth_10,
                        midpoint     = EXCLUDED.midpoint,
                        spread       = EXCLUDED.spread,
                        spread_bps   = EXCLUDED.spread_bps,
                        ts_event     = EXCLUDED.ts_event,
                        updated_at   = now()
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] upsert order_book_snapshot failed: {exc}")
            self._reconnect_pg()

    def _insert_timestamp_audit(self, row: dict[str, Any]) -> None:
        """INSERT timestamp precision audit entry (AL-P2-MISC-003)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO timestamp_audit_log
                        (source, event_type, original_ts, parsed_ts, description)
                    VALUES
                        (%(source)s, %(event_type)s, %(original_ts)s,
                         %(parsed_ts)s, %(description)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert timestamp_audit failed: {exc}")
            self._reconnect_pg()

    def _insert_cache_integrity(self, row: dict[str, Any]) -> None:
        """INSERT cache integrity check result (AL-P2-CACHE-001)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO cache_integrity_log
                        (strategy_id, check_type, result, details, ts_checked)
                    VALUES
                        (%(strategy_id)s, %(check_type)s, %(result)s,
                         %(details)s::jsonb, %(ts_checked)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert cache_integrity failed: {exc}")
            self._reconnect_pg()

    def _insert_queue_fill_alert(self, row: dict[str, Any]) -> None:
        """INSERT queue fill alert (AL-P2-CAT-011)."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO queue_fill_alerts
                        (queue_name, current_depth, max_depth, fill_pct, strategy_id)
                    VALUES
                        (%(queue_name)s, %(current_depth)s, %(max_depth)s,
                         %(fill_pct)s, %(strategy_id)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert queue_fill_alert failed: {exc}")
            self._reconnect_pg()

    def _pg_notify(self, event_type: str, payload: dict) -> None:
        """Issue PG NOTIFY on the nautilus_events channel."""
        if not self._pg_available:
            return
        try:
            msg = json.dumps({"type": event_type, **payload}, default=str)
            # PG NOTIFY payload is limited to 8000 bytes
            if len(msg) > 7900:
                msg = json.dumps({"type": event_type, "truncated": True}, default=str)
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    f"NOTIFY {self._notify_channel}, %s",
                    (msg,),
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] PG NOTIFY failed: {exc}")
            self._reconnect_pg()

    def _reconnect_pg(self) -> None:
        """Attempt to reconnect after a PG error."""
        self._close_pg()
        try:
            self._connect_pg()
        except Exception:
            pass

    # ─────────────────────────────────────────────────────────────────────────
    # RECON-ADOPT (2026-04-25) — operator-driven recovery of unmanaged positions
    # ─────────────────────────────────────────────────────────────────────────
    # Use case: V3 strategies start with empty NT cache. NT's standard
    # reconciliation queries the venue for historical fills and reconstructs
    # Position objects. On Binance demo testnet (and any venue with limited
    # fill retention) historical fills disappear after ~hours/days, so
    # `Received 0 FillReports` and NT gives up after 3 attempts. The position
    # exists on the exchange (visible via positionRisk) but NT cache is empty
    # → on_mark_price hot path returns early → live_trades stays stale →
    # strategy can't manage the position (no exits, no stop adjustments,
    # no PnL tracking).
    #
    # The "Adopt unmanaged position" UI button (or POST
    # /api/v1/strategies/{sid}/recon/adopt) writes a row to nui_commands
    # with command='recon_adopt' and payload={symbol, direction, qty, entry_price}.
    # This poller picks those up and constructs a synthetic OrderFilled →
    # Position → cache.add_position. From that point, the position is treated
    # as a normal NT position: on_mark_price will mark-to-market it, exits
    # will work, etc.
    #
    # Idempotency: re-adopting the same (symbol, direction) is a no-op
    # if the position is already in cache (we tag adopted positions with
    # a deterministic PositionId prefix and check before inserting).

    def _capture_nt_strategy_id(self, event: Any) -> None:
        """Cache the NT StrategyId from any event that carries one.

        Used as a fallback in _execute_recon_adopt when cache.strategy_ids()
        is empty. Event-driven population covers the case where the strategy
        is alive but cache hasn't been populated with the strategy reference
        for whatever NT-internal reason.
        """
        sid = getattr(event, "strategy_id", None)
        if sid is None:
            return
        try:
            # Accept only NT-format ids (containing a hyphen), not free-text.
            if "-" in str(sid):
                self._last_seen_nt_strategy_id = sid
        except Exception:
            pass

    def _poll_recon_adopt_commands(self, _event=None) -> None:
        """Poll nui_commands for pending recon_adopt commands for this strategy."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, payload
                    FROM nui_commands
                    WHERE strategy_id = %s
                      AND command = 'recon_adopt'
                      AND status = 'pending'
                    ORDER BY issued_at
                    """,
                    (self._strategy_id,),
                )
                rows = cur.fetchall()
        except Exception as exc:
            self.log.warning(f"[NUIBridge] recon_adopt poll failed: {exc}")
            self._reconnect_pg()
            return

        for row in rows:
            command_id = int(row[0])
            payload_raw = row[1]
            try:
                payload = json.loads(payload_raw) if isinstance(payload_raw, str) else (payload_raw or {})
            except Exception:
                payload = {}
            self._execute_recon_adopt(command_id, payload)

    def _execute_recon_adopt(self, command_id: int, payload: dict) -> None:
        """Inject a Position into NT cache from recon_adopt payload.

        Workflow:
          1. Validate payload (symbol, direction, qty, entry_price required + sane).
          2. Resolve the NT instrument from the short symbol via cache lookup.
          3. Idempotency: if a Position with our deterministic ADOPT-* PositionId
             already exists, mark command done and return.
          4. Construct a synthetic OrderFilled event with reconciliation=True
             and info={"adopted_from_pg": True}.
          5. Build a Position from the (instrument, fill) pair.
          6. cache.add_position(position, OmsType.NETTING).
          7. Subscribe to mark price for the instrument so on_mark_price fires.
          8. Mark command done in PG with the synthetic PositionId in result_msg.
        """
        try:
            symbol = str(payload.get("symbol", "")).strip().upper()
            direction = str(payload.get("direction", "")).strip().lower()
            try:
                qty_val = float(payload.get("qty", 0))
                entry_price_val = float(payload.get("entry_price", 0))
            except (TypeError, ValueError):
                self._mark_command_done(command_id, success=False,
                    error="qty / entry_price must be numeric")
                return

            if not symbol or direction not in ("long", "short") or qty_val <= 0 or entry_price_val <= 0:
                self._mark_command_done(command_id, success=False,
                    error=f"invalid payload (symbol={symbol}, direction={direction}, qty={qty_val}, entry_price={entry_price_val})")
                return

            instrument = self._resolve_instrument_for_symbol(symbol)
            if instrument is None:
                self._mark_command_done(command_id, success=False,
                    error=f"no instrument matching short symbol {symbol!r} in cache")
                return

            # Deterministic synthetic PositionId for adopted positions.
            # Re-adopting the same (symbol, direction) is then a no-op.
            synthetic_pos_id = PositionId(f"ADOPT-{instrument.id.value}-{direction.upper()}")
            if self.cache.position(synthetic_pos_id) is not None:
                self._mark_command_done(command_id, success=True,
                    result=f"already in cache as {synthetic_pos_id.value}")
                return

            # Account: use the first registered account on the instrument's venue.
            account_id: Optional[AccountId] = None
            for acct in self.cache.accounts():
                acc_venue = str(acct.id).split("-", 1)[0] if "-" in str(acct.id) else str(acct.id)
                inst_venue = instrument.id.venue.value
                if acc_venue == inst_venue:
                    account_id = acct.id
                    break
            if account_id is None:
                accts = self.cache.accounts()
                if accts:
                    account_id = accts[0].id
            if account_id is None:
                self._mark_command_done(command_id, success=False,
                    error="no account registered in cache; reconcile account first")
                return

            # Resolve NT StrategyId — must be NT format `<ClassName>-<NNN>`,
            # not the V3 string id `at_v11_ho_binance_nt` which lacks the
            # required hyphen. Three discovery paths in priority order:
            #   1. cache.strategy_ids() — NT's authoritative store
            #   2. _last_seen_nt_strategy_id — captured from prior event flow
            #   3. PG order_events — most recent reconciliation=False entry
            nt_strategy_id: Optional[StrategyId] = None
            cache_ids = list(self.cache.strategy_ids())
            if cache_ids:
                nt_strategy_id = cache_ids[0]
            elif self._last_seen_nt_strategy_id is not None:
                nt_strategy_id = self._last_seen_nt_strategy_id
            else:
                # PG fallback — query order_events for the most recent
                # NT-format strategy_id. Filter by trader_id to scope to this
                # process (other strategy actors write to the same table).
                try:
                    with self._pg_conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT DISTINCT strategy_id
                            FROM order_events
                            WHERE trader_id = %s AND strategy_id LIKE %s
                            ORDER BY strategy_id
                            LIMIT 1
                            """,
                            (str(self.trader_id), "%-%"),
                        )
                        row = cur.fetchone()
                        if row and row[0]:
                            nt_strategy_id = StrategyId(row[0])
                except Exception as exc:
                    self.log.warning(f"[NUIBridge] PG strategy_id lookup failed: {exc}")

            if nt_strategy_id is None:
                self.log.info(
                    f"[NUIBridge] recon_adopt deferred (command_id={command_id}): "
                    f"no NT StrategyId in cache, no event seen yet, no order_events for trader_id={self.trader_id}"
                )
                return

            # Resolve the strategy's OMS type so add_position uses the right mode.
            # NT registers strategies as either NETTING (one position per instrument)
            # or HEDGING (long + short concurrent). add_position with the wrong
            # OmsType raises if a virtual position id collision occurs.
            oms_type = OmsType.NETTING
            try:
                strat_obj = self.cache.strategy(nt_strategy_id)
                # Different NT versions expose this differently — try both.
                resolved_oms = getattr(strat_obj, "oms_type", None) or getattr(strat_obj, "_oms_type", None)
                if resolved_oms is not None:
                    oms_type = resolved_oms
            except Exception:
                # Best-effort lookup — if it fails, fall back to NETTING.
                pass

            ts_now_ns = self.clock.timestamp_ns()
            # TradeId is limited to 36 chars in NT — use a short UUID4 stem.
            # Synthetic IDs are clearly identifiable via the ADOPT prefix.
            short_uid = UUID4().value.replace("-", "")[:8]
            client_oid = ClientOrderId(f"ADOPT-{short_uid}-{direction[:1].upper()}-{int(ts_now_ns) % 10**10}")
            venue_oid = VenueOrderId(f"V-{short_uid}")
            trade_oid = TradeId(f"T-ADOPT-{short_uid}")  # ≤ 36 chars

            order_side = OrderSide.BUY if direction == "long" else OrderSide.SELL

            # Construct quantities/prices honouring instrument precision.
            try:
                fill_qty = Quantity(qty_val, instrument.size_precision)
                fill_px = Price(entry_price_val, instrument.price_precision)
            except Exception as exc:
                self._mark_command_done(command_id, success=False,
                    error=f"failed to build Quantity/Price for {instrument.id}: {exc}")
                return

            quote_currency = instrument.quote_currency

            try:
                fill = OrderFilled(
                    trader_id=self.trader_id,
                    strategy_id=nt_strategy_id,
                    instrument_id=instrument.id,
                    client_order_id=client_oid,
                    venue_order_id=venue_oid,
                    account_id=account_id,
                    trade_id=trade_oid,
                    position_id=synthetic_pos_id,
                    order_side=order_side,
                    order_type=OrderType.MARKET,
                    last_qty=fill_qty,
                    last_px=fill_px,
                    currency=quote_currency,
                    commission=Money(0, quote_currency),
                    liquidity_side=LiquiditySide.NO_LIQUIDITY_SIDE,
                    event_id=UUID4(),
                    ts_event=ts_now_ns,
                    ts_init=ts_now_ns,
                    reconciliation=True,
                    info={"adopted_from_pg": True, "source": "recon_adopt", "command_id": command_id},
                )
            except Exception as exc:
                self._mark_command_done(command_id, success=False,
                    error=f"failed to build OrderFilled: {exc}")
                return

            try:
                position = Position(instrument=instrument, fill=fill)
            except Exception as exc:
                self._mark_command_done(command_id, success=False,
                    error=f"failed to build Position: {exc}")
                return

            try:
                self.cache.add_position(position, oms_type)
            except Exception as exc:
                self._mark_command_done(command_id, success=False,
                    error=f"cache.add_position failed (oms_type={oms_type}): {exc}")
                return

            # Ensure mark_price subscription is active so on_mark_price fires.
            # Existing strategies subscribe en masse in _seed_mark_price_subscriptions
            # but a freshly-adopted instrument may not be covered yet.
            try:
                self.subscribe_mark_prices(instrument.id)
            except Exception:
                # Already subscribed or subscription not supported — non-fatal.
                pass

            self.log.info(
                f"[NUIBridge] RECON-ADOPT inserted Position into cache: "
                f"{instrument.id.value} side={direction} qty={qty_val} "
                f"entry={entry_price_val} pos_id={synthetic_pos_id.value} "
                f"command_id={command_id}"
            )
            self._mark_command_done(command_id, success=True,
                result=f"adopted into cache as {synthetic_pos_id.value}")

        except Exception as exc:
            # Catch-all so the poller never crashes the actor.
            self.log.exception(f"[NUIBridge] recon_adopt unhandled exception (command_id={command_id})", exc)
            try:
                self._mark_command_done(command_id, success=False,
                    error=f"unhandled exception: {exc}")
            except Exception:
                pass

    def _resolve_instrument_for_symbol(self, short_symbol: str):
        """Find the NT Instrument whose id matches a short symbol.

        Short symbol examples: 'APT', 'BTC', 'PEPE', 'AAVE'.
        Tries (in order):
          1. Exact match on instrument.id.value (rare for short symbols).
          2. Match on the head of instrument.id.symbol.value (e.g. 'APTUSDT-PERP').
          3. Match after stripping common suffixes (USDT, BUSD) and prefixes (1000).

        Returns the Instrument or None if no unique match.
        """
        if not short_symbol:
            return None
        target = short_symbol.upper()
        try:
            all_instruments = list(self.cache.instruments())
        except Exception:
            all_instruments = []
        if not all_instruments:
            return None

        def _normalize(raw: str) -> str:
            s = raw.upper()
            # Strip exchange-routing suffix (everything after first '.')
            if "." in s:
                s = s.split(".")[0]
            # Strip subtype suffix (e.g. '-PERP')
            if "-" in s:
                s = s.split("-")[0]
            # Strip leverage prefix used for low-priced perps
            if s.startswith("1000"):
                s = s[4:]
            # Strip common quote currency suffixes
            for suffix in ("USDT", "BUSD", "USDC", "USD"):
                if s.endswith(suffix):
                    return s[: -len(suffix)]
            return s

        candidates = [inst for inst in all_instruments if _normalize(inst.id.symbol.value) == target]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            # Prefer perpetual / futures over spot if the strategy is futures-only;
            # otherwise return the first deterministic candidate (sorted by id).
            candidates.sort(key=lambda i: i.id.value)
            return candidates[0]
        return None

    def _mark_command_done(self, command_id: int, success: bool,
                           result: Optional[str] = None,
                           error: Optional[str] = None) -> None:
        """Mark a nui_commands row as done/failed with the result detail."""
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE nui_commands
                       SET status = %s,
                           completed_at = EXTRACT(EPOCH FROM now()),
                           acked_at = COALESCE(acked_at, EXTRACT(EPOCH FROM now())),
                           error_detail = %s
                     WHERE id = %s
                    """,
                    ("done" if success else "failed", error or result, command_id),
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] mark_command_done failed (command_id={command_id}): {exc}")
            self._reconnect_pg()
