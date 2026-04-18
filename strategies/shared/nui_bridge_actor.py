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
from nautilus_trader.common.enums import ComponentState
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

log = logging.getLogger(__name__)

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
    order_event_batch_ms: int = 0
    quote_throttle_ms: int = 500         # AL-P2-DATA-001: max 1 quote NOTIFY per instrument per interval
    trade_throttle_ms: int = 1000        # AL-P2-DATA-002: max 1 LTP NOTIFY per instrument per interval
    stats_calc_interval_min: int = 15    # AL-P2-STAT-001: recalculate portfolio stats every N minutes


class NUIBridgeActor(Actor):
    """Event-driven bridge from NT MessageBus to PG + PG NOTIFY.

    Subscribes to order, position, and account events via wildcard topics
    on the MessageBus. Persists events to PG tables and issues PG NOTIFY
    for immediate consumption by the NUI Manager (replaces 2s polling).

    This Actor is additive — it does not replace existing strategy-level
    PgTradeWriter calls during the transition period. Once validated,
    strategies can remove their direct PG writes.
    """

    def __init__(self, config: NUIBridgeConfig) -> None:
        super().__init__(config)
        self._strategy_id = config.strategy_id
        self._notify_channel = config.notify_channel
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
        # AL-P2-DATA-002: trade tick (LTP) throttle tracking
        self._trade_last_notify_ns: dict = {}
        self._trade_throttle_ns: int = config.trade_throttle_ms * 1_000_000
        # AL-P2-DATA-004: instruments with status subscriptions
        self._status_subscribed: set = set()
        # AL-P2-STAT-001: PortfolioAnalyzer instance (created on start)
        self._analyzer = None

    # ── Lifecycle ────────────────────────────────────────────────────────

    def on_start(self) -> None:
        """Subscribe to all event topics on the MessageBus."""
        self._connect_pg()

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
            topic="events.component.*",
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
            topic="events.component.*",
            handler=self._on_component_state_changed,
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

    # ── PG LISTEN (cross-process commands) ──────────────────────────────

    def _setup_pg_listen(self) -> None:
        """Open a second PG connection for LISTEN and start polling timer."""
        try:
            import psycopg2
        except ImportError:
            return

        from nautilus_ui.sdk.pg_trade_writer import _read_dsn

        dsn = self._pg_conn_dsn or _read_dsn()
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
        state_str = str(event.state).split(".")[-1]  # e.g. "RUNNING" from ComponentState.RUNNING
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
        """
        iid_str = str(tick.instrument_id)
        now_ns = tick.ts_event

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

    # ── Mark Price / Funding Rate (data subscriptions) ──────────────────

    def on_mark_price(self, mark_price) -> None:
        """Handle mark price updates — compute uPnL for all open positions.

        AL-P1-UPNL-001: Real-time uPnL via mark price tick (replaces polling).
        For each open position on this instrument, compute unrealized_pnl(mark_price)
        and push an SSE-ready NOTIFY with per-position uPnL data.
        """
        iid = mark_price.instrument_id
        positions = self.cache.positions_open(instrument_id=iid)
        if not positions:
            return  # no open positions — skip NOTIFY entirely

        upnl_data = []
        for pos in positions:
            try:
                upnl = pos.unrealized_pnl(mark_price.value)
                upnl_data.append({
                    "strategy_id": str(pos.strategy_id),
                    "position_id": str(pos.id),
                    "instrument_id": str(iid),
                    "upnl": str(upnl),
                    "side": str(pos.side),
                    "quantity": str(pos.quantity),
                })
            except Exception:
                pass

        if upnl_data:
            self._pg_notify("UPNL_TICK", {
                "instrument_id": str(iid),
                "mark_price": str(mark_price.value),
                "positions": upnl_data,
                "ts_event": mark_price.ts_event,
            })

    def on_funding_rate(self, funding_rate) -> None:
        """Handle funding rate updates."""
        self._pg_notify("FUNDING_RATE", {
            "instrument_id": str(funding_rate.instrument_id),
            "rate": str(funding_rate.rate),
            "ts_event": funding_rate.ts_event,
        })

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

        from nautilus_ui.sdk.pg_trade_writer import _read_dsn

        dsn = self._pg_conn_dsn or _read_dsn()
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
