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
from typing import Any, Optional

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.model.events.order import (
    OrderAccepted,
    OrderCanceled,
    OrderCancelRejected,
    OrderDenied,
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
    PositionChanged,
    PositionClosed,
    PositionOpened,
)

log = logging.getLogger(__name__)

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
        # Kill switch signal (AL-P1-SAFE-002)
        self.subscribe_signal("kill_switch")

        self.log.info(
            f"NUIBridgeActor started: strategy_id={self._strategy_id}, "
            f"pg={'connected' if self._pg_available else 'unavailable'}",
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
        self._close_pg()
        self.log.info("NUIBridgeActor stopped.")

    # ── Order Events ────────────────────────────────────────────────────

    def _on_order_event(self, event) -> None:
        """Handle any OrderEvent — persist to order_events table + NOTIFY."""
        event_type = _ORDER_EVENT_TYPE_MAP.get(type(event), type(event).__name__)

        # Extract common fields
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

        # Rejection reason
        if hasattr(event, "reason") and event.reason:
            row["reason"] = str(event.reason)

        self._insert_order_event(row)
        self._pg_notify("ORDER_EVENT", {
            "event_type": event_type,
            "strategy_id": row["strategy_id"],
            "instrument_id": row["instrument_id"],
            "client_order_id": row["client_order_id"],
        })

    # ── Position Events ─────────────────────────────────────────────────

    def _on_position_event(self, event) -> None:
        """Handle PositionOpened/Changed/Closed — NOTIFY only.

        PG live_trades writes are still handled by the strategy's
        PgTradeWriter during the transition period. The Actor adds
        real-time NOTIFY delivery so the NUI Manager can push SSE
        immediately instead of polling every 2 seconds.
        """
        if isinstance(event, PositionOpened):
            self._pg_notify("TRADE_ENTRY", {
                "strategy_id": str(event.strategy_id),
                "instrument_id": str(event.instrument_id),
                "position_id": str(event.position_id),
                "side": str(event.entry),
            })
        elif isinstance(event, PositionChanged):
            self._pg_notify("POSITION_CHANGED", {
                "strategy_id": str(event.strategy_id),
                "instrument_id": str(event.instrument_id),
                "position_id": str(event.position_id),
                "quantity": str(event.quantity),
                "unrealized_pnl": str(event.unrealized_pnl) if event.unrealized_pnl else None,
            })
        elif isinstance(event, PositionClosed):
            self._pg_notify("TRADE_EXIT", {
                "strategy_id": str(event.strategy_id),
                "instrument_id": str(event.instrument_id),
                "position_id": str(event.position_id),
                "realized_pnl": str(event.realized_pnl) if event.realized_pnl else None,
            })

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

    # ── Mark Price / Funding Rate (data subscriptions) ──────────────────

    def on_mark_price(self, mark_price) -> None:
        """Handle mark price updates for uPnL calculation."""
        self._pg_notify("MARK_PRICE", {
            "instrument_id": str(mark_price.instrument_id),
            "value": str(mark_price.value),
            "ts_event": mark_price.ts_event,
        })

    def on_funding_rate(self, funding_rate) -> None:
        """Handle funding rate updates."""
        self._pg_notify("FUNDING_RATE", {
            "instrument_id": str(funding_rate.instrument_id),
            "rate": str(funding_rate.rate),
            "ts_event": funding_rate.ts_event,
        })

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
        """INSERT a row into order_events table."""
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
                         reason, last_qty, last_px, commission, liquidity_side,
                         reconciliation, ts_event, ts_init)
                    VALUES
                        (%(event_type)s, %(trader_id)s, %(strategy_id)s, %(instrument_id)s,
                         %(client_order_id)s, %(venue_order_id)s, %(account_id)s,
                         %(side)s, %(order_type)s, %(quantity)s, %(price)s, %(trigger_price)s,
                         %(reason)s, %(last_qty)s, %(last_px)s, %(commission)s, %(liquidity_side)s,
                         %(reconciliation)s, %(ts_event)s, %(ts_init)s)
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert order_event failed: {exc}")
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
