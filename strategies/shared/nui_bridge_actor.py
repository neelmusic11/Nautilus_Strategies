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
import math
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Optional

from nautilus_trader.common.actor import Actor
from nautilus_trader.common.config import ActorConfig
from nautilus_trader.common.enums import component_state_to_str
from nautilus_trader.execution.messages import GenerateExecutionMassStatus
from nautilus_trader.execution.messages import GeneratePositionStatusReports
from nautilus_trader.execution.reports import ExecutionMassStatus, PositionStatusReport

# Task 0 identity-readiness is supplied by the branch-local NT runtime and is
# intentionally absent from the currently deployed 1.224.0 wheel.  Keep this a
# real capability check: compatibility mode must fail closed, never fabricate
# lookalike contracts that could be mistaken for core-owned identity evidence.
try:
    from nautilus_trader.execution.messages import GeneratePositionReadiness
    from nautilus_trader.execution.reports import PositionReadinessEnvelope
    from nautilus_trader.execution.reports import PositionReadinessHealth
    from nautilus_trader.execution.reports import PositionReadinessOutcome
    from nautilus_trader.execution.reports import PositionReadinessRequest
    from nautilus_trader.execution.reports import PositionReportProvenance

    _POSITION_READINESS_AVAILABLE = True
except ImportError:
    GeneratePositionReadiness = None
    PositionReadinessEnvelope = None
    PositionReadinessHealth = None
    PositionReadinessOutcome = None
    PositionReadinessRequest = None
    PositionReportProvenance = None
    _POSITION_READINESS_AVAILABLE = False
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
from strategies.shared.structured_logging import log_event
from strategies.shared.strategy_capital import (
    fixed_capital_lifecycle_client,
    fixed_capital_lifecycle_reservation_id,
    process_fixed_capital_order_event,
    replay_fixed_capital_local_denials,
)

_NT_CLIENT_ORDER_TAG_RE = re.compile(
    r"O-[0-9]{8}-[0-9]{6}-[A-Z0-9]+-([A-Z0-9]{2,8})-[0-9]+",
)


@dataclass(frozen=True)
class _PositionIdentityMismatch:
    client_id: ClientId
    account_id: AccountId
    instrument_id: InstrumentId
    manager_strategy_id: str
    nt_strategy_id: str
    order_id_tag: str
    opening_client_order_id: str
    cache_position_id: str
    venue: str

    @property
    def pending_key(self) -> tuple[str, str, str, str, str, str, str]:
        return (
            str(self.client_id),
            str(self.account_id),
            str(self.instrument_id),
            self.manager_strategy_id,
            self.nt_strategy_id,
            self.opening_client_order_id,
            self.cache_position_id,
        )

    def evidence_key(
        self,
        position_mode: str,
    ) -> tuple[str, str, str, str, str, str, str, str, str]:
        return (
            str(self.client_id),
            self.manager_strategy_id,
            self.nt_strategy_id,
            self.venue,
            str(self.account_id),
            position_mode,
            str(self.instrument_id),
            self.opening_client_order_id,
            self.cache_position_id,
        )


@dataclass(frozen=True)
class _PositionReadinessPending:
    request_id: str
    client_id: ClientId
    account_id: AccountId
    instrument_id: InstrumentId
    manager_strategy_id: str
    nt_strategy_id: str
    order_id_tag: str
    opening_client_order_id: str
    cache_position_id: str
    venue: str
    requested_at_ns: int
    deadline_ns: int

    @property
    def route_scope(self) -> tuple[str, str, str]:
        return (str(self.client_id), str(self.account_id), str(self.instrument_id))

    @property
    def pending_key(self) -> tuple[str, str, str, str, str, str, str]:
        return (
            str(self.client_id),
            str(self.account_id),
            str(self.instrument_id),
            self.manager_strategy_id,
            self.nt_strategy_id,
            self.opening_client_order_id,
            self.cache_position_id,
        )

    def evidence_key(
        self,
        position_mode: str,
    ) -> tuple[str, str, str, str, str, str, str, str, str]:
        return (
            str(self.client_id),
            self.manager_strategy_id,
            self.nt_strategy_id,
            self.venue,
            str(self.account_id),
            position_mode,
            str(self.instrument_id),
            self.opening_client_order_id,
            self.cache_position_id,
        )


@dataclass(frozen=True)
class _PositionReadinessEvidence:
    pending: _PositionReadinessPending
    request_generation: int
    mode_source_generation: int
    mode_source_timestamp_ns: int
    completed_at_ns: int
    received_at_ns: int
    position_mode: str
    report_observed_at_ns: int
    reported_position_id: str
    position_side: str
    quantity: str
    reported_entry_price: str | None
    outcome: str
    health: str
    provenance: tuple[str, ...]
    freshness_ns: int


@dataclass(frozen=True)
class _IdentityRepairCommandPending:
    """Command-scoped readiness reservation; never shares passive state."""
    command_id: int
    lease_id: str
    lease_expires_ts: float
    repair_id: int
    candidate_version: int
    actor: str
    actor_principal: str
    candidate_mode: str
    readiness_pending: _PositionReadinessPending


@dataclass(frozen=True)
class _IdentityRepairCommandProof:
    pending: _IdentityRepairCommandPending
    evidence: _PositionReadinessEvidence


@dataclass(frozen=True)
class _IdentityRepairVerificationPending:
    """One separately leased post-commit readiness verification."""

    command_id: int
    lease_id: str
    lease_expires_ts: float
    verification_attempt: int
    repair_id: int
    candidate_version: int
    actor: str
    position_mode: str
    position_side: str
    identity_revision: int
    readiness_pending: _PositionReadinessPending


@dataclass(frozen=True)
class _PositionReadinessObservationSeed:
    evidence: _PositionReadinessEvidence
    cache_direction: str
    cache_quantity: str
    cache_entry_price: str


def _extract_nt_client_order_tag(client_order_id: object) -> str | None:
    value = str(client_order_id or "").strip().upper()
    match = _NT_CLIENT_ORDER_TAG_RE.fullmatch(value)
    if not match:
        return None
    tag = match.group(1)
    # NT's old per-process fallback was numeric (typically 000). It is not an
    # account-unique owner signal, so the bridge treats it as legacy/untagged.
    return None if tag.isdigit() else tag
# RECON-ADOPT 2026-04-25: identifiers/types used to inject Position into NT
# cache from PG live_trades when standard fill-replay fails (Binance demo
# returns zero historical FillReports for older trades).
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import (
    LiquiditySide,
    OmsType,
    OrderSide,
    OrderType,
    PositionSide,
)
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientId,
    ClientOrderId,
    InstrumentId,
    PositionId,
    StrategyId,
    TradeId,
    TraderId,
    Venue,
    VenueOrderId,
)
from nautilus_trader.model.objects import Money, Price, Quantity
from nautilus_trader.model.position import Position

# circuit_breaker is a process-wide singleton bound by run.py after node.build().
# Imported here so the set_risk_state command handler can call reduce/halt/resume directly.
try:
    from strategies.shared import circuit_breaker as _circuit_breaker
except ImportError:
    _circuit_breaker = None

# Phase 15 M-CL2: event-sourced command-lifecycle projection. Drives
# nui_commands.lifecycle_state from REAL NT order events (correlated via the
# order's cmd:<command_id> tag) so a command's success/failure is never inferred
# from an optimistic submit-return. Soft import — projection is best-effort and
# must never break the bridge's order_events persistence.
try:
    from strategies.shared.command_projection import (
        CommandProjection as _CommandProjection,
        extract_command_id as _extract_command_id,
        leaves_from_order_state as _leaves_from_order_state,
    )
except ImportError:  # pragma: no cover - package-layout fallback
    try:
        from .command_projection import (
            CommandProjection as _CommandProjection,
            extract_command_id as _extract_command_id,
            leaves_from_order_state as _leaves_from_order_state,
        )
    except ImportError:
        _CommandProjection = None
        _extract_command_id = None
        _leaves_from_order_state = None

# WS-2.1 audit (2026-05-01): STRATEGY_PREFIX_TOKENS is the canonical
# ownership-marker set used by both the bridge L3 filter (this module)
# and the strategy log-truth helpers (strategies/shared/log_truth.py).
# Importing from log_truth here makes log_truth.py the single source of
# truth and eliminates the manual sync-test (which only caught drift
# after the fact via text-grep). Adding a new strategy now means
# editing exactly one file: strategies/shared/log_truth.py.
try:
    from strategies.shared.log_truth import STRATEGY_PREFIX_TOKENS as _STRATEGY_PREFIX_TOKENS_CANONICAL
except ImportError:
    from .log_truth import STRATEGY_PREFIX_TOKENS as _STRATEGY_PREFIX_TOKENS_CANONICAL

# AL-P3-DATA-006: index price from Binance futures mark-price stream.
# BinanceFuturesMarkPriceUpdate carries both .mark and .index on the same WS tick.
# Soft import — only available when the Binance adapter is installed (live / testnet);
# gracefully absent in dry-run or on machines without nautilus_trader[binance].
try:
    from nautilus_trader.adapters.binance.futures.types import BinanceFuturesMarkPriceUpdate as _BinanceFuturesMarkPriceUpdate
    from nautilus_trader.model.data import DataType as _DataType
    _BINANCE_INDEX_PRICE_AVAILABLE = True
except ImportError:
    _BinanceFuturesMarkPriceUpdate = None
    _DataType = None
    _BINANCE_INDEX_PRICE_AVAILABLE = False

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


def _import_record_order_fill_evidence():
    """Import the one protected Phase 3 fill-evidence SDK seam.

    The bridge supplies its existing connection; this must never construct a
    second writer or write the immutable strategy-accounting columns directly.
    """
    try:
        from nautilus_ui.sdk.pg_trade_writer import record_order_fill_evidence
        return record_order_fill_evidence
    except ImportError:
        pass
    try:
        from sdk.pg_trade_writer import record_order_fill_evidence
        return record_order_fill_evidence
    except ImportError:
        return None


def _import_record_strategy_funding_evidence():
    """Import the one protected Phase 3 funding-evidence SDK seam."""
    try:
        from nautilus_ui.sdk.pg_trade_writer import record_strategy_funding_evidence
        return record_strategy_funding_evidence
    except ImportError:
        pass
    try:
        from sdk.pg_trade_writer import record_strategy_funding_evidence
        return record_strategy_funding_evidence
    except ImportError:
        return None


def _import_record_strategy_funding_adjustment():
    """Import the protected Phase 3 funding-PnL corroboration seam."""
    try:
        from nautilus_ui.sdk.pg_trade_writer import record_strategy_funding_adjustment
        return record_strategy_funding_adjustment
    except ImportError:
        pass
    try:
        from sdk.pg_trade_writer import record_strategy_funding_adjustment
        return record_strategy_funding_adjustment
    except ImportError:
        return None


def _resolve_strategy_accounting_mode() -> str:
    """Return the immutable runner mode, defaulting safely to legacy/off."""
    try:
        from strategies.shared.capital_policy import resolve_strategy_accounting_mode
    except ImportError:
        try:
            from .capital_policy import resolve_strategy_accounting_mode
        except ImportError:
            return "off"
    try:
        return resolve_strategy_accounting_mode()
    except Exception:
        return "off"


def _resolve_capital_reservation_mode() -> str:
    """Return the immutable reservation mode, defaulting safely to off."""
    try:
        from strategies.shared.capital_policy import resolve_capital_reservation_mode
    except ImportError:
        try:
            from .capital_policy import resolve_capital_reservation_mode
        except ImportError:
            return "off"
    try:
        return resolve_capital_reservation_mode()
    except Exception:
        return "off"


def _import_identity_repair_observation_sdk():
    """Import the Task-14 passive observation SDK across package layouts."""
    try:
        from nautilus_ui.sdk.identity_repair_observation import (
            IdentityRepairObservationRequest,
            record_identity_repair_observation,
        )

        return IdentityRepairObservationRequest, record_identity_repair_observation
    except ImportError:
        pass
    try:
        from sdk.identity_repair_observation import (
            IdentityRepairObservationRequest,
            record_identity_repair_observation,
        )

        return IdentityRepairObservationRequest, record_identity_repair_observation
    except ImportError:
        return None


def _persist_identity_repair_observation_transaction(dsn, request, record_fn):
    """Run one passive observation on a fresh non-autocommit connection."""
    import psycopg2

    connection = psycopg2.connect(
        dsn,
        connect_timeout=1,
        options="-c statement_timeout=2000",
    )
    try:
        connection.autocommit = False
        return record_fn(connection, request)
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        raise
    finally:
        connection.close()


def _read_identity_repair_journal_rows(dsn, params):
    """Read at most two exact journal rows on a fresh read-only connection."""
    import psycopg2

    connection = psycopg2.connect(
        dsn,
        connect_timeout=1,
        options="-c statement_timeout=2000 -c default_transaction_read_only=on",
    )
    try:
        connection.autocommit = False
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id,
                       nt_position_id,
                       declared_position_mode,
                       position_mode_source,
                       opening_order_id,
                       venue_order_id,
                       UPPER(direction),
                       qty,
                       entry_price,
                       identity_revision
                FROM live_trades
                WHERE strategy_id = %s
                  AND nt_strategy_id = %s
                  AND venue = %s
                  AND account_id = %s
                  AND declared_position_mode = %s
                  AND position_mode_source = 'runner_config'
                  AND instrument_id = %s
                  AND opening_order_id = %s
                  AND status = 'open'
                ORDER BY id
                LIMIT 2
                """,
                params,
            )
            rows = cursor.fetchall()
        connection.rollback()
        return rows
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        raise
    finally:
        connection.close()


def _read_identity_repair_command_ids(dsn: str, strategy_id: str) -> list[int]:
    """Discover at most one exact command ID on a fresh read-only connection."""
    import psycopg2

    connection = psycopg2.connect(
        dsn, connect_timeout=1,
        options="-c statement_timeout=2000 -c default_transaction_read_only=on",
    )
    try:
        connection.autocommit = False
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.id
                  FROM nui_commands c
                 WHERE c.strategy_id = %s
                   AND c.command = 'rebind_position_identity'
                   AND (
                        (
                            c.status = 'pending'
                            AND c.lifecycle_state = 'queued'
                            AND c.retry_count < 5
                        )
                        OR (
                            c.status = 'processing'
                            AND c.lifecycle_state = 'claimed'
                            AND c.retry_count < 5
                            AND c.lease_expires_ts <= extract(epoch FROM clock_timestamp())
                        )
                   )
                 ORDER BY c.id
                 LIMIT 1
                """, (strategy_id,),
            )
            rows = cursor.fetchall()
        connection.rollback()
        if (
            len(rows) != 1 or type(rows[0]) not in (tuple, list) or len(rows[0]) != 1
            or type(rows[0][0]) is not int or rows[0][0] <= 0
        ):
            return []
        return [rows[0][0]]
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        raise
    finally:
        connection.close()


def _read_identity_repair_verification_command_ids(
    dsn: str,
    strategy_id: str,
) -> list[int]:
    """Discover one eligible durable verification command ID only."""
    import psycopg2

    connection = psycopg2.connect(
        dsn, connect_timeout=1,
        options="-c statement_timeout=2000 -c default_transaction_read_only=on",
    )
    try:
        connection.autocommit = False
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.id
                  FROM nui_commands c
                 WHERE c.strategy_id = %s
                   AND c.command = 'rebind_position_identity'
                   AND c.status = 'done'
                   AND c.lifecycle_state = 'completed'
                   AND c.identity_repair_verification_attempts < 5
                   AND c.identity_repair_verification_next_attempt_ts
                        <= extract(epoch FROM clock_timestamp())
                   AND (
                        c.identity_repair_verification_state = 'pending'
                        OR (
                            c.identity_repair_verification_state = 'claimed'
                            AND c.identity_repair_verification_lease_expires_ts
                                <= extract(epoch FROM clock_timestamp())
                        )
                   )
                 ORDER BY c.id
                 LIMIT 1
                """,
                (strategy_id,),
            )
            rows = cursor.fetchall()
        connection.rollback()
        if (
            len(rows) != 1
            or type(rows[0]) not in (tuple, list)
            or len(rows[0]) != 1
            or type(rows[0][0]) is not int
            or rows[0][0] <= 0
        ):
            return []
        return [rows[0][0]]
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        raise
    finally:
        connection.close()


def _read_identity_repair_recovery_command_ids(
    dsn: str,
    strategy_id: str,
) -> list[int]:
    """Discover one executor-owned exhausted lease for durable recovery."""
    import psycopg2

    connection = psycopg2.connect(
        dsn, connect_timeout=1,
        options="-c statement_timeout=2000 -c default_transaction_read_only=on",
    )
    try:
        connection.autocommit = False
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.id
                  FROM nui_commands c
                 WHERE c.strategy_id = %s
                   AND c.command = 'rebind_position_identity'
                   AND (
                        (
                            c.status = 'processing'
                            AND c.lifecycle_state = 'claimed'
                            AND c.identity_repair_verification_state IS NULL
                            AND c.retry_count >= 5
                            AND c.lease_expires_ts
                                <= extract(epoch FROM clock_timestamp())
                        )
                        OR (
                            c.status = 'done'
                            AND c.lifecycle_state = 'completed'
                            AND c.identity_repair_verification_state = 'claimed'
                            AND c.identity_repair_verification_attempts >= 5
                            AND c.identity_repair_verification_lease_expires_ts
                                <= extract(epoch FROM clock_timestamp())
                            AND c.identity_repair_verification_next_attempt_ts
                                <= extract(epoch FROM clock_timestamp())
                        )
                   )
                 ORDER BY c.id
                 LIMIT 1
                """,
                (strategy_id,),
            )
            rows = cursor.fetchall()
        connection.rollback()
        if (
            len(rows) != 1
            or type(rows[0]) not in (tuple, list)
            or len(rows[0]) != 1
            or type(rows[0][0]) is not int
            or rows[0][0] <= 0
        ):
            return []
        return [rows[0][0]]
    except Exception:
        try:
            connection.rollback()
        except Exception:
            pass
        raise
    finally:
        connection.close()


def _import_fetch_position_details():
    """Import Binance positionRisk fetcher across manager/strategy layouts."""
    try:
        from nautilus_ui.sdk.venue_binance import fetch_position_details
        return fetch_position_details
    except ImportError:
        pass
    try:
        from sdk.venue_binance import fetch_position_details
        return fetch_position_details
    except ImportError:
        pass
    log.warning("[NUIBridge] venue_binance.fetch_position_details not importable")
    return None


def _import_fetch_recent_order_activity():
    """Import Binance recent trade/order replay fetcher across layouts."""
    try:
        from nautilus_ui.sdk.venue_binance import fetch_recent_order_activity
        return fetch_recent_order_activity
    except ImportError:
        pass
    try:
        from sdk.venue_binance import fetch_recent_order_activity
        return fetch_recent_order_activity
    except ImportError:
        pass
    log.warning("[NUIBridge] venue_binance.fetch_recent_order_activity not importable")
    return None


def _import_position_reconciler():
    """Import pure reconciliation engine across package layouts."""
    try:
        from strategies.shared.position_reconciler import reconcile
        return reconcile
    except ImportError:
        pass
    try:
        from .position_reconciler import reconcile
        return reconcile
    except ImportError:
        pass
    log.warning("[NUIBridge] position_reconciler.reconcile not importable")
    return None


def _import_normalize_symbol():
    """Import canonical symbol normalizer across package layouts."""
    try:
        from strategies.shared.symbol_normalization import normalize_logical_symbol
        return normalize_logical_symbol
    except ImportError:
        pass
    try:
        from .symbol_normalization import normalize_logical_symbol
        return normalize_logical_symbol
    except ImportError:
        pass
    log.warning("[NUIBridge] symbol_normalization.normalize_logical_symbol not importable")
    return None


def _import_custom_statistics():
    """Import custom portfolio statistics classes across package layouts."""
    try:
        from strategies.shared.custom_statistics import (
            FundingAdjustedSharpe,
            RegimeConditionalSharpe,
        )
        return FundingAdjustedSharpe, RegimeConditionalSharpe
    except ImportError:
        pass
    try:
        from .custom_statistics import (
            FundingAdjustedSharpe,
            RegimeConditionalSharpe,
        )
        return FundingAdjustedSharpe, RegimeConditionalSharpe
    except ImportError:
        pass
    log.warning("[NUIBridge] custom_statistics module not importable")
    return None


def _decimal_str(value: Any, default: str = "0") -> str:
    try:
        return str(Decimal(str(value if value is not None else default)))
    except (InvalidOperation, ValueError):
        return default


def _money_value(value: Any, default: str | None = None) -> str | None:
    if value is None:
        return default
    for attr in ("as_double", "as_decimal"):
        method = getattr(value, attr, None)
        if callable(method):
            try:
                return _decimal_str(method(), default or "0")
            except Exception:
                pass
    raw = getattr(value, "value", value)
    try:
        return str(Decimal(str(raw)))
    except (InvalidOperation, ValueError, TypeError):
        text = str(value).split(" ", 1)[0]
        try:
            return str(Decimal(text))
        except (InvalidOperation, ValueError, TypeError):
            return default


def _exact_decimal(value: Any) -> Decimal | None:
    """Extract an exact finite Decimal without passing through float."""
    if value is None:
        return None
    method = getattr(value, "as_decimal", None)
    try:
        raw = method() if callable(method) else value
    except Exception as exc:
        raise ValueError("exact Decimal extraction failed") from exc
    if isinstance(raw, (bool, float)):
        raise TypeError("authoritative accounting values cannot use float or bool")
    if not isinstance(raw, (Decimal, str, int)):
        raise TypeError("authoritative accounting values require Decimal, text, or integer")
    try:
        parsed = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("invalid exact Decimal value") from exc
    if not parsed.is_finite():
        raise ValueError("authoritative accounting values must be finite")
    return parsed


def _native_position_side(position_id: Any) -> str | None:
    """Read only an explicit native suffix; never infer a leg from BUY/SELL."""
    text = str(position_id or "").strip().upper()
    for side in ("LONG", "SHORT", "BOTH"):
        if text.endswith(f"-{side}"):
            return side
    return None


def _order_fill_evidence(
    event: Any,
    instrument: Any = None,
    *,
    reservation_enforce: bool = False,
) -> dict[str, Any]:
    """Build exact immutable fill evidence from one native OrderFilled event."""
    commission = getattr(event, "commission", None)
    commission_amount = _exact_decimal(commission)
    commission_asset_obj = getattr(commission, "currency", None)
    commission_asset = str(commission_asset_obj) if commission_asset_obj else None
    commission_currency_obj = getattr(event, "currency", None)
    commission_currency = str(commission_currency_obj) if commission_currency_obj else None

    fee_price = None
    fee_price_source = None
    fee_price_at = None
    base_currency = getattr(instrument, "base_currency", None)
    quote_currency = getattr(instrument, "quote_currency", None)
    # A fill price converts the instrument base into its quote currency only.
    # It is not valid evidence for an unrelated fee token such as BNB.
    if (
        commission_asset
        and commission_currency
        and base_currency is not None
        and quote_currency is not None
        and commission_asset == str(base_currency)
        and commission_currency == str(quote_currency)
    ):
        fee_price = _exact_decimal(getattr(event, "last_px", None))
        if fee_price is not None:
            fee_price_source = "ORDER_FILL_LAST_PRICE"
            ts_ns = int(getattr(event, "ts_event", 0) or 0)
            if ts_ns > 0:
                fee_price_at = datetime.fromtimestamp(
                    ts_ns // 1_000_000_000,
                    tz=timezone.utc,
                ) + timedelta(microseconds=(ts_ns % 1_000_000_000) // 1_000)

    position_id_obj = getattr(event, "position_id", None)
    position_id = str(position_id_obj).strip() if position_id_obj is not None else None
    position_id = position_id or None
    venue_trade_id = str(getattr(event, "trade_id", "") or "").strip() or None
    return {
        "venue_trade_id": venue_trade_id,
        # Preserve historical Phase-3 evidence in reservation off/observe.  In
        # enforce, Binance's trade ID is also the exact venue fill identity the
        # reviewed reservation consumer binds to this durable row.
        "venue_fill_id": venue_trade_id if reservation_enforce else None,
        "venue_event_id": None,
        "position_id": position_id,
        "venue_position_id": position_id,
        "position_side": _native_position_side(position_id),
        "commission_amount": commission_amount,
        "commission_asset": commission_asset,
        "commission_currency": commission_currency,
        "fee_price": fee_price,
        "fee_price_source": fee_price_source,
        "fee_price_at": fee_price_at,
    }


def _money_currency(value: Any, default: str = "USDT") -> str:
    currency = getattr(value, "currency", None)
    if currency:
        return str(currency)
    text = str(value or "")
    parts = text.split()
    if len(parts) >= 2 and parts[-1].isalpha():
        return parts[-1].upper()
    return default


def _positive_decimal_str(*values: Any, default: str = "0") -> str:
    for value in values:
        try:
            decimal_value = Decimal(str(value if value is not None else default))
        except (InvalidOperation, ValueError):
            continue
        if decimal_value > 0:
            return str(decimal_value)
    return default


# WS-2 Stage 3a (2026-04-30): stablecoin guard.
# The Binance spot adapter emits one PositionStatusReport per non-zero asset
# balance, including stablecoin / quote-currency cash (USDC, USDT, USDTUSD,
# etc.). Those are NOT positions and must never reach `_native_position_reports`
# or downstream reconciliation flows — that's where the 2026-04-30 bug seeded
# fake live_trades rows for USDC=5000 and USDTUSD=3338. See
# docs/RECONCILIATION_ARCHITECTURE.md §3 for the full first-principles model.
_STABLECOIN_LOGICAL_SYMBOLS: frozenset[str] = frozenset({
    "USDC", "USDT", "BUSD", "FDUSD", "DAI", "TUSD", "USDTUSD",
})

# WS-2.1 hardening (2026-05-01): when multiple cached instruments resolve to
# the same logical symbol, pick the operationally preferred quote currency
# rather than relying on lexical sort (BTCUSDC < BTCUSDT lexically, but USDT
# is the canonical perp/spot quote on Binance).
_QUOTE_PRIORITY: tuple[str, ...] = (
    "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "USDP", "USD", "BTC", "ETH", "BNB",
)

# recon-cache-verified-stamp: the recon_status values a steady-state
# 'cache_verified' stamp is permitted to OVERWRITE — transient cache-projection
# states only (plus NULL). Higher-authority venue stamps ('confirmed',
# 'incomplete_basis', 'reconciliation_inserted') are deliberately absent so the
# stamp can never DOWNGRADE venue truth (precedence); 'cache_verified' itself is
# absent so an already-verified row is not re-written every cycle (transition-
# only → recon_ts moves once per transition, not on churn). Trusted SQL literal
# (no user input) interpolated into the stamp UPDATE, and imported verbatim by
# the tests so the guard and its proof cannot drift — mirrors the
# _EXCLUDE_NON_PNL_RECON_SQL discipline in ops/telegram-relay/pg_live_trades.py.
_CACHE_VERIFIED_STAMPABLE_PREDICATE: str = (
    "(recon_status IS NULL OR recon_status IN "
    "('cache_projected', 'cache_projected_recovered', 'cache_qty_synced'))"
)

# Option A (Layer 2 venue-truth): the recon_status values a 'venue_present' stamp may
# OVERWRITE. Superset of the cache-verified set PLUS 'cache_verified' itself — because
# venue-presence is STRONGER than cache truth (the venue was observed holding it), so it
# upgrades a cache-level stamp to a venue-level one. Still excludes the exact-match
# venue stamps ('confirmed', 'incomplete_basis', 'reconciliation_inserted') so it never
# downgrades those, and excludes 'venue_present' itself (transition-only → no churn).
# Same trusted-literal / imported-by-tests discipline as the predicate above.
_VENUE_PRESENT_STAMPABLE_PREDICATE: str = (
    "(recon_status IS NULL OR recon_status IN "
    "('cache_projected', 'cache_projected_recovered', 'cache_qty_synced', 'cache_verified'))"
)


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


def _is_rust_statistic(statistic: Any) -> bool:
    return type(statistic).__module__.startswith("nautilus_trader.core.nautilus_pyo3")


def _coerce_stat_value(value: Any) -> int | float | str | bool | None:
    if value is None:
        return None
    if isinstance(value, (int, float, str, bool)):
        return value
    return str(value)


def _returns_for_statistic(analyzer: Any, statistic: Any) -> Any:
    returns = getattr(analyzer, "_returns", None)
    if not _is_rust_statistic(statistic):
        return returns
    returns_dict = {}
    if returns is not None and not returns.empty:
        for timestamp, value in returns.items():
            returns_dict[timestamp.value] = float(value)
    return returns_dict


def _realized_pnls_for_statistic(analyzer: Any, statistic: Any, currency: Any) -> Any:
    realized_pnls = analyzer.realized_pnls(currency)
    if _is_rust_statistic(statistic):
        return realized_pnls.tolist() if realized_pnls is not None else []
    return realized_pnls


def _collect_portfolio_analyzer_stats(
    analyzer: Any,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], dict[str, list[str]]]:
    """Collect PortfolioAnalyzer stats without assuming every statistic supports every input."""
    statistics = getattr(analyzer, "_statistics", {})
    positions = getattr(analyzer, "_positions", [])
    stats: dict[str, Any] = {}
    pnl_stats_by_currency: dict[str, dict[str, Any]] = {}
    skipped: dict[str, list[str]] = {
        "returns": [],
        "positions": [],
        "realized_pnls": [],
    }

    for name, statistic in statistics.items():
        calculate = getattr(statistic, "calculate_from_returns", None)
        if not callable(calculate):
            skipped["returns"].append(name)
            continue
        try:
            value = _coerce_stat_value(calculate(_returns_for_statistic(analyzer, statistic)))
        except AttributeError:
            skipped["returns"].append(name)
            continue
        if value is not None:
            stats[name] = value

    for name, statistic in statistics.items():
        calculate = getattr(statistic, "calculate_from_positions", None)
        if not callable(calculate):
            skipped["positions"].append(name)
            continue
        try:
            value = _coerce_stat_value(calculate(positions))
        except AttributeError:
            skipped["positions"].append(name)
            continue
        if value is not None:
            stats[name] = value

    for currency in analyzer.currencies:
        currency_key = str(currency)
        currency_stats: dict[str, Any] = {
            "PnL (total)": analyzer.total_pnl(currency, None),
            "PnL% (total)": analyzer.total_pnl_percentage(currency, None),
        }
        for name, statistic in statistics.items():
            calculate = getattr(statistic, "calculate_from_realized_pnls", None)
            if not callable(calculate):
                skipped["realized_pnls"].append(name)
                continue
            try:
                value = _coerce_stat_value(
                    calculate(_realized_pnls_for_statistic(analyzer, statistic, currency)),
                )
            except AttributeError:
                skipped["realized_pnls"].append(name)
                continue
            if value is not None:
                currency_stats[name] = value
        pnl_stats_by_currency[currency_key] = currency_stats

    return stats, pnl_stats_by_currency, skipped


class NUIBridgeConfig(ActorConfig, frozen=True, forbid_unknown_fields=True):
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
    nt_strategy_id: str = ""
    order_id_tag: str = ""
    pg_dsn: str = ""
    notify_channel: str = "nautilus_events"
    order_event_batch_ms: int = 0
    quote_throttle_ms: int = 500         # AL-P2-DATA-001: max 1 quote NOTIFY per instrument per interval
    trade_throttle_ms: int = 1000        # AL-P2-DATA-002: max 1 LTP NOTIFY per instrument per interval
    stats_calc_interval_min: int = 15    # AL-P2-STAT-001: recalculate portfolio stats every N minutes
    # Disabled by default: current live command readiness is proven by the
    # commands.exec.{strategy_id} subscriber. No strategy publishes the legacy
    # health.heartbeat topic, so enabling this without a publisher creates a
    # false Tier-1 warning.
    heartbeat_timeout_secs: int = 0
    heartbeat_startup_grace_secs: int = 300  # P3-7: suppress stale alert for first N secs after actor start so publisher can boot
    recon_enabled: bool = True             # AL-P1-RECON-002: Binance/NT/PG reconciliation
    recon_interval_secs: int = 300         # was 60 — fleet hit Binance 6000/min IP limit (-1003) with 8 futures strategies all firing every 60s. 300s reduces base rate 5x; staggered per-strategy via hash(strategy_id) offset below.
    recon_qty_tolerance: str = "0.00000001"
    recon_price_tolerance: str = "0.00000001"
    binance_base_url: str = ""             # optional override; fetcher infers demo/live when empty
    account_type: str = "futures"          # futures | spot | dual; prevents spot/futures drift
    oms_type: str = "HEDGING"              # HEDGING | NETTING; published to adapter config stats
    futures_margin_types: dict[str, Any] | None = None
    futures_leverages: dict[str, Any] | None = None
    recon_reconnect_cooldown_secs: int = 30
    recon_history_lookback_minutes: int = 10
    recon_replay_on_start: bool = True
    recon_native_snapshot_max_age_secs: int = 120
    recon_native_trigger_cooldown_ms: int = 3000
    recon_empty_snapshot_confirmations: int = 2
    recon_recent_reclaim_lookback_minutes: int = 1440
    # Task 0 identity-readiness is an event-driven, one-shot evidence path.
    # These bounds apply at consumption time; no retry or expiry timer exists.
    position_readiness_deadline_secs: int = 5
    position_readiness_freshness_secs: int = 5
    position_readiness_state_limit: int = 128
    # Exact public execution ClientId, derived by the runner only when its
    # execution-client composition is unambiguous. Empty means fail closed.
    position_readiness_client_id: str = ""
    # Optional path to the dedicated executor-role DSN. The value is never a DSN.
    identity_repair_executor_dsn_file: str = ""
    enable_funding_subscriptions: bool = False
    enable_instrument_status_subscriptions: bool = False
    ws_reconnect_sustained_secs: int = 60
    ws_reconnect_burst_count: int = 3
    ws_reconnect_burst_window_secs: int = 300
    recon_log_dedupe_window_secs: int = 180
    recon_external_dedupe_window_secs: int = 3600
    recon_other_owner_dedupe_window_secs: int = 900
    # Shared-account/venue-claimed ownership flags (passed from runner nt.capabilities)
    external_order_claims: bool = False
    # Optional cache integrity overrides
    skip_cache_integrity_check: bool = False
    force_cache_integrity_check: bool = False


class _LockedPgConn:
    """Thread-safe wrapper over a raw psycopg2 connection + an RLock.

    Installed as ``self._pg_conn`` by ``_connect_pg`` so that EVERY existing
    ``self._pg_conn.cursor()`` / ``.commit()`` / ``.autocommit = …`` call is
    transparently serialised on the bridge's ``_pg_lock`` — no call-site changes.

    Why this is needed: NautilusTrader runs the bridge's data/event handlers on the
    asyncio event-loop thread and its ``clock.set_timer`` callbacks (recon,
    command-poll) on the multi-threaded Tokio runtime (NT-core
    crates/common/src/live/timer.rs:192,220-293). These are serialised only by the
    GIL, which psycopg2 releases during blocking socket I/O — so two callbacks could
    use the raw, non-thread-safe connection concurrently. The recon path toggles
    ``autocommit``; a concurrent tick write would then land inside recon's open
    transaction → stuck ``idle in transaction`` holding ``quote_snapshots`` locks →
    fleet-wide lock-timeout cascade (2026-06-21 incident).

    ``.cursor()`` holds the lock for the whole cursor block. ``commit``/``rollback``/
    ``close`` and the ``autocommit`` get/set are lock-guarded. Everything else
    delegates to the raw connection. The lock is the bridge's RE-ENTRANT ``_pg_lock``,
    so the recon path (which acquires the lock across its entire multi-statement
    transaction) can still nest cursor/commit calls on the same thread."""

    __slots__ = ("_lock", "_raw")

    def __init__(self, lock: "threading.RLock", raw) -> None:
        object.__setattr__(self, "_lock", lock)
        object.__setattr__(self, "_raw", raw)

    @contextmanager
    def cursor(self, *args, **kwargs):
        with self._lock:
            cur = self._raw.cursor(*args, **kwargs)
            try:
                yield cur
            finally:
                try:
                    cur.close()
                except Exception:
                    pass

    def commit(self) -> None:
        with self._lock:
            self._raw.commit()

    def rollback(self) -> None:
        with self._lock:
            self._raw.rollback()

    def close(self) -> None:
        with self._lock:
            self._raw.close()

    @property
    def autocommit(self):
        return self._raw.autocommit

    @autocommit.setter
    def autocommit(self, value) -> None:
        with self._lock:
            self._raw.autocommit = value

    def __getattr__(self, name):
        # Delegate read-only attrs (e.g. ``closed``, ``notices``) to the raw conn.
        return getattr(object.__getattribute__(self, "_raw"), name)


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
        self._configured_nt_strategy_id = str(config.nt_strategy_id or "").strip()
        self._order_id_tag = str(config.order_id_tag or "").strip().upper()
        self._notify_channel = config.notify_channel
        self._pg_conn = None
        self._pg_available = False
        # I-4 H1: latched once when order_events.tags is proven absent (SQLSTATE
        # 42703 on a tagged insert) so the degraded-mode "persisting without tags"
        # notice is logged a single time per process, not per order event.
        self._order_events_tags_absent_logged = False
        # CONCURRENCY (2026-06-21): the bridge's PG work runs on TWO OS threads —
        # data/event handlers (on_quote_tick / order+position events) execute inline
        # on the asyncio event-loop thread, while clock.set_timer callbacks (recon,
        # command-poll) fire on NT-core's multi-threaded Tokio runtime. They are
        # serialised only by the GIL, which psycopg2 RELEASES during blocking socket
        # I/O — so two of these methods could use ``self._pg_conn`` (a non-thread-safe
        # psycopg2 connection) at the same wall-clock moment. The recon path also
        # toggles the connection's ``autocommit`` flag, so a concurrent tick write
        # could land inside recon's open transaction → stuck ``idle in transaction``
        # holding ``quote_snapshots`` locks → fleet-wide lock-timeout cascade →
        # ``cursor already closed`` → reconciliation failure. This RLock serialises
        # ALL access to ``self._pg_conn``: every cursor goes through ``_pg_cursor``,
        # and each recon transaction + the reconnect lifecycle holds the lock for its
        # whole duration, so no other thread can touch the connection mid-transaction.
        # Re-entrant so the recon path (which holds the lock) can nest ``_pg_cursor``.
        self._pg_lock = threading.RLock()
        # Phase 15 M-CL2: command-lifecycle projection. conn_getter returns the live
        # _pg_conn, which is the thread-safe _LockedPgConn proxy in production — so
        # the projection's cursors (run on the event-loop thread via
        # _on_order_event / _on_position_event) serialise against timer-thread recon
        # on the same RLock with no special handling.
        self._command_projection = (
            _CommandProjection(conn_getter=lambda: self._pg_conn, logger=self.log)
            if _CommandProjection is not None
            else None
        )
        # AL-P1-SAFE-008: count suppressed shared-account EXTERNAL position echoes.
        # A counter plus debug log makes suppression auditable without turning a
        # foreign fill into a strategy-scoped Telegram/journal event.
        self._external_position_echo_count: int = 0
        # AL-P1-SAFE-002/003: separate PG connection for LISTEN (non-autocommit)
        self._pg_listen_conn = None
        self._pg_listen_available = False
        # N-22: monotonic time (seconds) after which the next reconnect attempt is allowed
        self._pg_listen_reconnect_at: float = 0.0
        # Write-side PG reconnect cooldown. The LISTEN connection has its own
        # lifecycle; quote/uPnL persistence must also self-heal after PG restarts.
        self._pg_reconnect_at: float = 0.0
        # AL-P1-DATA-001/002: track mark subscriptions and legacy funding cleanup.
        # Binance funding evidence arrives on the custom mark stream, not through
        # Actor.subscribe_funding_rates (unsupported by the adapter).
        self._mark_subscribed: set = set()
        self._funding_subscribed: set = set()
        # AL-P2-DATA-001/007: quote tick throttle tracking (instrument_id → last_notify_ns)
        self._quote_last_notify_ns: dict = {}
        self._quote_throttle_ns: int = config.quote_throttle_ms * 1_000_000
        # uPnL PG persist throttle (write current_price/upnl_usdt every 5s, not every tick)
        self._last_upnl_persist_ts: float = 0.0
        # Exact cache-position telemetry throttle. The full immutable journal
        # identity is part of the key; cache-missing rows are never updated.
        self._fallback_price_persist_ts: dict[
            tuple[str, str, str, str, str, str, str, str],
            float,
        ] = {}
        # AL-P2-DATA-002: trade tick (LTP) throttle tracking
        self._trade_last_notify_ns: dict = {}
        self._trade_throttle_ns: int = config.trade_throttle_ms * 1_000_000
        # AL-P2-DATA-004: instruments with status subscriptions
        self._status_subscribed: set = set()
        # AL-P2-DATA-005: signal event tracking
        self._last_signal_values: dict = {}  # {signal_name: signal_value} dedup
        # AL-P2-DENG-004: heartbeat monitoring
        self._last_heartbeat_ns: int = 0
        self._heartbeat_timeout_ns: int = config.heartbeat_timeout_secs * 1_000_000_000
        self._heartbeat_alerted: bool = False
        # P3-7: startup grace window so the publisher has time to boot before we
        # false-alert. Set to actor start ts in _on_start; stale checks skipped
        # until either (a) a real heartbeat has arrived, or (b) grace elapsed.
        self._heartbeat_grace_ns: int = config.heartbeat_startup_grace_secs * 1_000_000_000
        self._actor_start_ns: int = 0
        self._received_any_heartbeat: bool = False
        # AL-P2-ARCH-004: MessageBus request/response command tracking
        self._pending_commands: dict = {}  # {request_id: {command, ts_sent, ...}}
        # AL-P2-STAT-001: PortfolioAnalyzer instance (created on start)
        self._analyzer = None
        self._funding_adjusted_sharpe_stat = None
        self._regime_conditional_sharpe_stat = None
        # AL-P1-RECON-002: reconciliation cycle state
        self._recon_running: bool = False
        self._recon_initial_done: bool = False
        self._last_recon_trigger_ns: int = 0
        self._last_recon_trigger_monotonic_ns: int = 0
        self._last_native_recon_request_ns: int = 0
        self._native_recon_waiting: bool = False
        # Exact broker route + side. Hedge mode allows simultaneous LONG and
        # SHORT legs, while multi-account/multi-broker runtimes can reuse the
        # same canonical instrument and adapter position-id convention.
        self._native_position_reports: dict[
            tuple[str, str, str, str, str],
            dict[str, Any],
        ] = {}
        self._native_position_reports_ts_ns: int = 0
        self._native_mass_status_ts_ns: int = 0
        self._native_mass_status_ts_by_scope: dict[
            tuple[str, str, str, str],
            int,
        ] = {}
        self._recon_empty_snapshot_count: int = 0
        # Durable orphan-close (2026-07-02): exact-route venue-truth confirmation.
        # Keys are (venue, account_id, position_mode, instrument_id), so a FLAT
        # from one broker account cannot erase or authorize anything in another.
        # An orphan PG row is closed only when its exact route has a RECENT explicit
        # FLAT here — never on cache-
        # absence alone (a swallowed -1003 makes an account-with-positions look empty;
        # see feedback-nt-core-recon-swallows-venue-errors). Requests are driven via the
        # `ExecEngine.generate_position_report` endpoint (one instrument = one REST call).
        self._venue_flat_confirmed_ns: dict[tuple[str, str, str, str], int] = {}
        self._last_flat_report_request_ns: dict[tuple[str, str, str, str], int] = {}
        # Task 0 suspected-identity evidence. Pending requests are deadline-bounded;
        # accepted immutable evidence is never evicted because it also carries the
        # per-identity generation watermark. Neither registry is projected into
        # PG/cache/reconciliation state.
        self._position_readiness_pending: dict[str, _PositionReadinessPending] = {}
        self._position_readiness_evidence: dict[
            tuple[str, str, str, str, str],
            _PositionReadinessEvidence,
        ] = {}
        self._identity_repair_executor_transport = None
        self._identity_repair_command_pending: dict[str, _IdentityRepairCommandPending] = {}
        self._identity_repair_command_proofs: dict[int, _IdentityRepairCommandProof] = {}
        self._identity_repair_command_lock = threading.Lock()
        self._identity_repair_command_stopping = False
        self._identity_repair_verification_pending: dict[
            str,
            _IdentityRepairVerificationPending,
        ] = {}
        self._identity_repair_verification_lock = threading.Lock()
        self._identity_repair_verification_stopping = False
        self._identity_repair_observation_warnings: set[str] = set()
        self._identity_repair_observation_lock = threading.RLock()
        self._identity_repair_observation_lifecycle_lock = threading.Lock()
        self._identity_repair_observation_inflight = False
        self._identity_repair_observation_stopping = False
        # Option A (Layer 2 venue-truth): exact route plus direction records the
        # last EXPLICIT per-instrument PRESENT report
        # (qty>0). Mirrors the FLAT map above with the SAME freshness discipline. A
        # PG-open row invisible to the strategy-filtered cache (EXTERNAL-tagged on a
        # shared account) is stamped 'venue_present' — instead of being treated as an
        # orphan — ONLY when the venue was observed holding that instrument+direction
        # recently. A stale present report is NOT trusted (same swallowed-error hazard
        # as the FLAT gate). Positive-only: this never closes a row.
        self._venue_present_confirmed_ns: dict[
            tuple[str, str, str, str, str],
            int,
        ] = {}
        # WS-2.1 audit (2026-05-01): one-shot flag set the first time
        # _project_cache_to_pg observes a populated cache. Used by the
        # orphan-cleanup pass cache-empty guard to distinguish a cold-start
        # race (cache never populated yet) from a genuine flat state
        # (cache observed populated previously, now empty). Cold-start
        # skips orphan close; genuine flat proceeds normally.
        self._has_observed_populated_cache: bool = False
        self._component_states: dict[str, str] = {}
        self._ws_reconnect_started_ns: dict[str, int] = {}
        self._ws_reconnect_events_ns: dict[str, list[int]] = {}
        self._recon_runtime_disabled_logged: bool = False
        # AL-P2-RISK-003: dedup cache — max notional limits are static config
        self._last_max_notionals: dict = {}
        self._last_emulator_count: int = -1   # -1 = never written; skip write when unchanged
        # AL-P3-DATA-006: throttle — emit INDEX_PRICE NOTIFY at most once per 5s per instrument
        self._index_last_notify_ns: dict[str, int] = {}
        # RECON-ADOPT 2026-04-25: cache the most recent NT-format StrategyId
        # captured from any event, used as a fallback when cache.strategy_ids()
        # is empty during early lifecycle.
        self._last_seen_nt_strategy_id: Optional[StrategyId] = None
        # SPOT-STALENESS 2026-04-25: per-symbol-root throttle for the
        # _persist_mark_price_to_pg_by_symbol fallback (5s per instrument).
        self._fallback_persist_ts: dict[str, float] = {}

    # ── Lifecycle ────────────────────────────────────────────────────────

    def _reconciliation_runtime_enabled(self) -> bool:
        if not getattr(self.config, "recon_enabled", True):
            return False
        build_mode = str(os.environ.get("NTV3_NT_CORE_BUILD_MODE", "vendor") or "vendor").strip().lower()
        if build_mode not in {"local", "release-wheel"}:
            if not getattr(self, "_recon_runtime_disabled_logged", False):
                self.log.warning(
                    "[NUIBridge] reconciliation disabled: NTV3_NT_CORE_BUILD_MODE=%s. "
                    "Only local/release-wheel NT runtimes are supported for managed reduce/reconciliation.",
                    build_mode or "vendor",
                )
                self._recon_runtime_disabled_logged = True
            return False
        return True

    def _event_topics(self, prefix: str) -> list[str]:
        if self._configured_nt_strategy_id:
            topics = [f"{prefix}.{self._configured_nt_strategy_id}"]
            if prefix == "events.position" and self._configured_nt_strategy_id != "EXTERNAL":
                topics.append("events.position.EXTERNAL")
            return topics
        return [f"{prefix}.*"]

    def on_start(self) -> None:
        """Subscribe to all event topics on the MessageBus."""
        with self._identity_repair_observation_lock:
            self._identity_repair_observation_stopping = False
        self._connect_pg()
        lifecycle_client = fixed_capital_lifecycle_client(self._strategy_id)
        if lifecycle_client is not None:
            try:
                replayed = replay_fixed_capital_local_denials(
                    strategy_id=self._strategy_id,
                    client=lifecycle_client,
                    has_durable_local_denial=self._has_durable_local_denial,
                )
                if replayed:
                    self.log.info(
                        "[NUIBridge] replayed %s proven local reservation denials",
                        replayed,
                    )
            except Exception as exc:
                # Enforce bootstrap already blocked malformed ownership.  A
                # protected cleanup replay failure retains the durable hold and
                # is visible; it must never be converted into a guessed release.
                self.log.warning(
                    "[NUIBridge] local denial replay remains blocked: %s",
                    exc,
                )

        # CONFIG-ACCOUNT 2026-04-25: write authoritative account_type into the
        # PG metadata table so the SDK's _resolve_account_type lookup wins
        # over its endpoint auto-probe (which mis-classifies spot strategies
        # whose Binance API key also has futures access — the futures probe
        # runs first and wrongly wins). The runner threads YAML's top-level
        # `account` field into NUIBridgeConfig.account_type.
        _cfg_account_type = str(getattr(self.config, "account_type", "") or "").lower()
        if self._pg_available and _cfg_account_type in {"spot", "futures"}:
            try:
                with self._pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO metadata (strategy_id, key, value, updated_at)
                        VALUES (%s, 'config_account', %s, now())
                        ON CONFLICT (strategy_id, key) DO UPDATE
                          SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
                        """,
                        (self._strategy_id, _cfg_account_type),
                    )
            except Exception as exc:
                self.log.warning(f"[NUIBridge] config_account write failed: {exc}")

        # AL-P2-CACHE-001: Cache integrity check on startup.
        # Shared-account futures boot can transiently carry external order IDs
        # that are not represented in this strategy's local cache. Treat this
        # as a soft-start condition and skip strict integrity checks.
        account_type = str(getattr(self.config, "account_type", "") or "").lower()
        external_claims = bool(getattr(self.config, "external_order_claims", False))
        skip_integrity = bool(getattr(self.config, "skip_cache_integrity_check", False))
        force_integrity = bool(getattr(self.config, "force_cache_integrity_check", False))
        if not force_integrity and account_type == "futures":
            skip_integrity = True
        elif not skip_integrity and external_claims:
            skip_integrity = True

        if skip_integrity:
            skip_reason = "shared_account_bootstrap_skip"
            if account_type == "futures" and not force_integrity:
                skip_reason = "futures_bootstrap_skip"
            elif external_claims:
                skip_reason = "external_order_claims_skip"
            details = {
                "integrity": None,
                "residuals": None,
                "reason": skip_reason,
            }
            self.log.info("[NUIBridge] Cache integrity check: SKIP — shared-account bootstrap")
            self._insert_cache_integrity({
                "strategy_id": self._strategy_id,
                "check_type": "INTEGRITY",
                "result": "SKIP",
                "details": json.dumps(details),
                "ts_checked": self.clock.timestamp_ns(),
            })
        else:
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

        # Subscribe to the terminal response before any position trigger can
        # dispatch a readiness request. MessageBus does not buffer publications.
        self._subscribe_position_readiness()
        self._start_identity_repair_command_poller()

        # Order/position events are published on exact NT StrategyId topics,
        # e.g. events.order.MacheteV8b_NT-S3. Prefer exact local subscriptions
        # when the runner provides the id; wildcard is only a backward-compatible
        # fallback for older configs where the id is unavailable.
        for topic in self._event_topics("events.order"):
            self._msgbus.subscribe(topic=topic, handler=self._on_order_event)
        for topic in self._event_topics("events.position"):
            self._msgbus.subscribe(topic=topic, handler=self._on_position_event)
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

        # N-22 defense-in-depth: 30s polling fallback for kill_switch/force_exit
        # commands in PG nui_commands. Executes commands even when PG LISTEN is
        # unavailable (e.g., after a PG crash before the LISTEN reconnects).
        self.clock.set_timer(
            name="nui_bridge_cmd_fallback_poll",
            interval=timedelta(seconds=30),
            callback=self._poll_pending_nui_commands,
        )
        self.clock.set_timer(
            name="nui_bridge_pg_write_watchdog",
            interval=timedelta(seconds=30),
            callback=self._pg_write_connection_watchdog,
        )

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
        self._msgbus.subscribe(
            topic="reports.execution.*",
            handler=self._on_execution_report,
        )
        # AL-P1-RECON-002: venue-truth reconciliation runs outside hot paths.
        if self._reconciliation_runtime_enabled():
            recon_interval = max(30, int(getattr(self.config, "recon_interval_secs", 300) or 300))
            # 2026-05-21: stagger the first timer fire across strategies. When
            # every futures container in a single-IP fleet booted at the same
            # moment, all `nui_bridge_reconciliation` timers fired in lockstep
            # every `recon_interval` seconds. Each fire dispatches a
            # GenerateExecutionMassStatus that NT-core's Binance adapter
            # expands into per-instrument `query_futures_position_risk(symbol)`
            # REST calls (5 weight each). 8 strategies × ~50-150 claims fired
            # in the same second blew through Binance's 6000 weight/min IP cap
            # → fleet-wide -1003 storm on `92.96.40.138`. We deterministically
            # offset the first fire by `hash(strategy_id) % recon_interval`
            # seconds so the bursts spread across the interval instead of
            # clustering. Deterministic so a restart lands the same strategy
            # in the same slot — easier to reason about / debug.
            offset_secs = abs(hash(self._strategy_id)) % max(1, recon_interval)
            start_dt = datetime.fromtimestamp(
                self.clock.timestamp_ns() / 1e9 + offset_secs,
                tz=timezone.utc,
            )
            self.clock.set_timer(
                name="nui_bridge_reconciliation",
                interval=timedelta(seconds=recon_interval),
                start_time=start_dt,
                callback=self._run_reconciliation_cycle,
            )
            self.clock.set_timer(
                name="nui_bridge_reconciliation_watchdog",
                interval=timedelta(seconds=60),
                callback=self._run_reconciliation_watchdog,
            )
            self.log.info(
                f"[NUIBridge] recon timer scheduled: interval={recon_interval}s, "
                f"first-fire-offset={offset_secs}s (stagger by hash({self._strategy_id}))",
            )
            if bool(getattr(self.config, "recon_replay_on_start", True)):
                self._run_reconciliation_history_replay(reason="startup")
            self._run_reconciliation_cycle()

        # AL-P2-DENG-004: optional legacy MessageBus heartbeat monitor.
        # Disabled by default because the live fleet has no health.heartbeat
        # publisher; command readiness is checked through commands.exec.{sid}.
        self._last_heartbeat_ns = self.clock.timestamp_ns()
        self._actor_start_ns = self._last_heartbeat_ns  # P3-7: anchor grace window
        if self._heartbeat_timeout_ns > 0:
            self.clock.set_timer(
                name="nui_bridge_heartbeat_check",
                interval=timedelta(seconds=30),
                callback=self._check_heartbeat,
            )
            self._msgbus.subscribe(
                topic="health.heartbeat",
                handler=self._on_heartbeat,
            )
        else:
            self.log.info(
                "[NUIBridge] MessageBus heartbeat monitor disabled; "
                "command readiness uses commands.exec subscriber"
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

        # RECON-ADOPT 2026-04-25: poll nui_commands for operator-issued
        # recon_adopt commands (V3 NUI "Adopt unmanaged position" button).
        # Each command injects a Position into NT cache so the strategy can
        # manage the leg whose original fills are unrecoverable.
        self.clock.set_timer(
            name="nui_bridge_recon_adopt_poll",
            interval=timedelta(seconds=10),
            callback=self._poll_recon_adopt_commands,
        )

        # AL-P3-ADPT-001: publish static adapter config once at startup
        if self._pg_available:
            self._publish_adapter_config()
            if self._native_position_reports:
                self._replay_cached_native_positions_to_pg()
        if self._reconciliation_runtime_enabled() and not self._native_position_reports:
            self._native_recon_waiting = self._request_native_execution_reconciliation(
                force=True,
                reason="startup-post-init",
            )

        self.log.info(
            f"NUIBridgeActor started: strategy_id={self._strategy_id}, "
            f"nt_strategy_id={self._configured_nt_strategy_id or 'wildcard'}, "
            f"pg={'connected' if self._pg_available else 'unavailable'}, "
            f"listen={'connected' if self._pg_listen_available else 'unavailable'}",
        )

    def on_stop(self) -> None:
        """Unsubscribe and close PG connection."""
        self._identity_repair_command_stopping = True
        self._identity_repair_verification_stopping = True
        try:
            self.clock.cancel_timer("nui_bridge_identity_repair_command_poll")
        except Exception:
            pass
        try:
            self.clock.cancel_timer("nui_bridge_identity_repair_verification_poll")
        except Exception:
            pass
        command_lock = getattr(self, "_identity_repair_command_lock", None)
        if command_lock is not None:
            try:
                command_lock.acquire()
                command_lock.release()
            except Exception:
                pass
        getattr(self, "_identity_repair_command_pending", {}).clear()
        getattr(self, "_identity_repair_command_proofs", {}).clear()
        verification_lock = getattr(self, "_identity_repair_verification_lock", None)
        if verification_lock is not None:
            try:
                verification_lock.acquire()
                verification_lock.release()
            except Exception:
                pass
        getattr(self, "_identity_repair_verification_pending", {}).clear()
        with self._identity_repair_observation_lock:
            self._identity_repair_observation_stopping = True
        # A passive observation uses only fresh short-timeout connections, but
        # stop still waits for the bounded worker so no observation can commit
        # after component shutdown has begun.
        with self._identity_repair_observation_lifecycle_lock:
            pass
        for topic in self._event_topics("events.order"):
            self._msgbus.unsubscribe(topic=topic, handler=self._on_order_event)
        for topic in self._event_topics("events.position"):
            self._msgbus.unsubscribe(topic=topic, handler=self._on_position_event)
        self._unsubscribe_position_readiness()
        self._position_readiness_pending.clear()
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
        # AL-P2-EXEC-003: unsubscribe execution reports (mirror on_start)
        self._msgbus.unsubscribe(
            topic="reports.execution.*",
            handler=self._on_execution_report,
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
        # Cancel all timers started in on_start (mirror set_timer calls).
        # Each cancel is wrapped because the timer may not exist if on_start
        # short-circuited or the timer self-cancelled (e.g. seed_mark_subs).
        for _timer_name in (
            "nui_bridge_reconciliation",
            "nui_bridge_purge_account_events",
            "nui_bridge_calc_stats",
            "nui_bridge_heartbeat_check",
            "nui_bridge_queue_monitor",
            "nui_bridge_seed_mark_subs",
            "nui_bridge_recon_adopt_poll",
            "nui_bridge_cmd_fallback_poll",
        ):
            try:
                self.clock.cancel_timer(_timer_name)
            except Exception:
                pass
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
        """Subscribe to mark prices for all currently-open positions.

        Called 30s after on_start to allow reconciliation to populate the cache.
        Falls back to querying live_trades PG table if NT cache is empty
        (covers positions that couldn't be reconciled from venue fills).
        Cancels its own timer after first successful run.
        """
        seen_iids: set = set()
        try:
            # Primary: use NT cache positions
            for pos in self.cache.positions_open():
                iid = pos.instrument_id
                if iid not in seen_iids:
                    self._subscribe_instrument_data(iid)
                    seen_iids.add(iid)
        except Exception as exc:
            self.log.warning(f"[NUIBridge] Cache positions_open() failed: {exc}")

        # Supplemental PG scan: query live_trades for instruments that still have
        # open rows, even when NT cache already returned some positions. A mixed
        # cache+PG state can otherwise leave PG-open rows with no bridge mark
        # subscriptions, which makes NUI/Telegram render unknown uPnL as zero.
        supplemental_pg_subs = 0
        if self._pg_available:
            try:
                normalizer = _import_normalize_symbol()

                def _norm_symbol(value: str) -> str:
                    if normalizer is not None:
                        try:
                            return normalizer(value)
                        except Exception:
                            pass
                    raw = str(value or "").upper().strip()
                    if "." in raw:
                        raw = raw.split(".", 1)[0]
                    if "-" in raw:
                        raw = raw.split("-", 1)[0]
                    if raw.endswith("USDT"):
                        raw = raw[:-4]
                    return raw

                def _iid_score(iid_text: str) -> int:
                    text = iid_text.upper()
                    if "USDT-PERP" in text:
                        return 400
                    if text.endswith("USDT.BINANCE"):
                        return 300
                    if "USDT" in text:
                        return 200
                    if text.endswith("BTC.BINANCE"):
                        return 100
                    if text.endswith("BNB.BINANCE"):
                        return 90
                    return 10

                with self._pg_conn.cursor() as cur:
                    cur.execute(
                        "SELECT DISTINCT symbol FROM live_trades "
                        "WHERE status = 'open' AND strategy_id = %s",
                        (self._strategy_id,),
                    )
                    pg_symbols = [row[0] for row in cur.fetchall()]
                # Try to find best matching instruments in the cache.
                # Prefer USDT/USDT-PERP over cross-quote spot pairs.
                instruments = list(self.cache.instruments())
                unmatched_pg_symbols = 0
                for sym in pg_symbols:
                    sym_norm = _norm_symbol(str(sym))
                    candidates: list[tuple] = []
                    for instrument in instruments:
                        iid_str = str(instrument.id)
                        if _norm_symbol(iid_str) == sym_norm:
                            candidates.append((instrument.id, iid_str))
                    if not candidates:
                        unmatched_pg_symbols += 1
                        continue
                    candidates.sort(key=lambda item: _iid_score(item[1]), reverse=True)
                    iid = candidates[0][0]
                    if iid not in seen_iids:
                        self._subscribe_instrument_data(iid)
                        seen_iids.add(iid)
                        supplemental_pg_subs += 1
                if unmatched_pg_symbols:
                    self.log.warning(
                        f"[NUIBridge] live_trades has {unmatched_pg_symbols}/{len(pg_symbols)} open symbols "
                        f"but no matching instruments in cache"
                    )
                if supplemental_pg_subs:
                    self.log.info(
                        f"[NUIBridge] Added {supplemental_pg_subs} supplemental "
                        f"PG-open mark price subscriptions"
                    )
            except Exception as exc:
                self.log.warning(f"[NUIBridge] PG supplemental seed subs failed: {exc}")

        # Startup repair (WS-2 Stage 3d): one-shot Cache→PG projection so the
        # dashboard sees the correct positions immediately, without waiting for
        # the 60s reconciliation timer. Replaces the old hint-gated
        # `_project_recovered_managed_positions_to_pg` (the 2026-04-30 re-latch
        # source) with the unconditional `_project_cache_to_pg` from §3b.
        #
        # WS-2.1 audit (2026-05-01): `_prune_unmanaged_external_pg_rows` was
        # removed here. Its check (recent_reconciled_closures hint) had no
        # relationship to actual venue/cache state, so it pruned every
        # `-EXTERNAL` PG row on every restart, then the next bridge cycle
        # re-INSERTed them with new ids -- broke stable-id contract and
        # violated the WS-2.1 single-writer rule. The bridge cycle's own
        # orphan-cleanup pass (with the new cache-empty guard) handles
        # genuinely-stale EXTERNAL rows correctly. See
        # docs/RECONCILIATION_ARCHITECTURE.md section 13 audit findings.
        self._run_startup_cache_projection()
        self._prune_unproven_managed_pg_rows()

        if seen_iids:
            self.log.info(
                f"[NUIBridge] Seeded mark price subs for {len(seen_iids)} "
                f"instruments with open positions"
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
                # Fast-path wake for force_exit (and kill_switch rows): the
                # manager NOTIFYs 'nui_cmd_pending' (payload=sid) on every
                # enqueue. Without this the bridge would only see force_exit on
                # its 30s safety poll. (LISTEN 'force_exit' is intentionally NOT
                # subscribed — no producer ever NOTIFYs that channel; the row +
                # nui_cmd_pending wake is the real path.)
                cur.execute("LISTEN nui_cmd_pending")
            self._pg_listen_available = True
            # Poll for LISTEN notifications every 100ms
            self.clock.set_timer(
                name="nui_bridge_pg_listen",
                interval=timedelta(milliseconds=100),
                callback=self._poll_pg_listen,
            )
            self.log.info("[NUIBridge] PG LISTEN connected (kill_switch, nui_cmd_pending)")
        except Exception as exc:
            self.log.warning(f"[NUIBridge] PG LISTEN setup failed: {exc}")
            self._pg_listen_available = False

    def _reconnect_pg_listen(self) -> None:
        """Re-open the PG LISTEN connection without touching the polling timer.

        Called by _poll_pg_listen when _pg_listen_available is False and the
        30s reconnect cooldown has elapsed (N-22 fix).
        """
        if self._pg_listen_conn is not None:
            try:
                self._pg_listen_conn.close()
            except Exception:
                pass
            self._pg_listen_conn = None
        self._pg_listen_available = False
        try:
            import psycopg2
            _read_dsn = _import_read_dsn()
            dsn = self._pg_conn_dsn or (_read_dsn() if _read_dsn else None)
            if not dsn:
                return
            self._pg_listen_conn = psycopg2.connect(dsn, connect_timeout=3)
            self._pg_listen_conn.autocommit = True
            with self._pg_listen_conn.cursor() as cur:
                cur.execute("LISTEN kill_switch")
                cur.execute("LISTEN nui_cmd_pending")
            self._pg_listen_available = True
            self.log.info("[NUIBridge] PG LISTEN reconnected (kill_switch, nui_cmd_pending)")
        except Exception as exc:
            self.log.warning(f"[NUIBridge] PG LISTEN reconnect failed — will retry in 30s: {exc}")
            self._pg_listen_available = False

    def _poll_pg_listen(self, event) -> None:
        """Timer callback: check for PG LISTEN notifications."""
        if not self._pg_listen_available:
            # N-22 fix: attempt reconnect after 30s cooldown
            import time as _time
            now = _time.monotonic()
            if now >= self._pg_listen_reconnect_at:
                self._pg_listen_reconnect_at = now + 30.0
                self._reconnect_pg_listen()
            return
        try:
            import select
            # Non-blocking poll: check if data is ready on the connection
            if select.select([self._pg_listen_conn], [], [], 0) == ([], [], []):
                return
            self._pg_listen_conn.poll()
            while self._pg_listen_conn.notifies:
                notify = self._pg_listen_conn.notifies.pop(0)
                if notify.channel == "nui_cmd_pending":
                    # Fast wake: a new command row was enqueued (payload=sid).
                    # Drain via the atomic-claim poll — which executes force_exit
                    # and marks each row done/failed. Routed here (not through
                    # _handle_pg_command) so a per-row dispatch error is caught
                    # by the poll's own try/except and the row is marked FAILED,
                    # without tearing down this LISTEN connection.
                    if not notify.payload or notify.payload == self._strategy_id:
                        self._poll_pending_nui_commands()
                else:
                    self._handle_pg_command(notify.channel, notify.payload)
        except Exception as exc:
            self.log.warning(f"[NUIBridge] PG LISTEN poll error: {exc}")
            self._pg_listen_available = False
            import time as _time
            self._pg_listen_reconnect_at = _time.monotonic() + 30.0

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

        # NOTE (Phase 15 M-CL3): force_exit is NO LONGER executed in
        # `_handle_pg_command`. The prior interim path resolved the Strategy via
        # `self.cache.strategy(nt_id)` — a method that DOES NOT EXIST on NT `Cache`
        # (Cache exposes no Strategy-object getter at all), so every force_exit
        # raised AttributeError and was marked FAILED. REVERTED. force_exit is now
        # claimed in `_poll_pending_nui_commands` and PUBLISHED to the strategy over
        # the in-process msgbus (`commands.exec.{sid}`); the strategy submits the
        # cmd-tagged close orders and the CommandProjection completes the command
        # from REAL order/position events. `_handle_pg_command` now only services
        # kill_switch (its direct-NOTIFY path); lifecycle for kill_switch lands in
        # M-CL5.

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

    def _has_durable_local_denial(self, binding: Any) -> bool:
        """Prefilter restart replay; the protected function rechecks all proof."""
        if not self._pg_available or self._pg_conn is None:
            return False
        nt_strategy_id = str(self._configured_nt_strategy_id or "").strip()
        if not nt_strategy_id:
            return False
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT EXISTS(
                      SELECT 1 FROM order_events denied
                      WHERE denied.event_type='DENIED'
                        AND denied.strategy_id=%s
                        AND denied.instrument_id=%s
                        AND denied.client_order_id=%s
                        AND denied.venue_order_id IS NULL
                        AND denied.reconciliation IS FALSE
                    )
                    """,
                    (
                        nt_strategy_id,
                        binding.instrument_id,
                        binding.client_order_id,
                    ),
                )
                row = cur.fetchone()
                return bool(row and row[0] is True)
        except Exception as exc:
            self.log.warning(
                "[NUIBridge] local denial restart proof lookup failed: %s",
                exc,
            )
            return False

    def _resolve_durable_reconciliation_fill_event(
        self,
        *,
        event: OrderFilled,
        reservation_id: str,
        strategy_id: str,
        instrument: Any = None,
    ) -> int | None:
        """Resolve one exact pre-crash fill row without writing a duplicate."""
        if not self._pg_available or self._pg_conn is None:
            return None
        lookup_started = False
        lookup_close_attempted = False
        try:
            if getattr(event, "reconciliation", None) is not True:
                return None
            account_type = str(getattr(self.config, "account_type", "") or "").lower()
            pool_key = {
                "futures": "binance_usdtm_futures",
                "spot": "binance_spot",
            }.get(account_type)
            evidence = _order_fill_evidence(
                event,
                instrument,
                reservation_enforce=True,
            )
            position_side = evidence["position_side"]
            if (
                account_type == "spot"
                or str(getattr(self.config, "oms_type", "") or "").upper() == "NETTING"
            ):
                position_side = "BOTH"

            native_strategy_id = str(getattr(event, "strategy_id", "") or "")
            trader_id = str(getattr(event, "trader_id", "") or "")
            reservation_owner = str(strategy_id or "")
            expected_reservation_id = str(reservation_id or "")
            client_order_id = str(getattr(event, "client_order_id", "") or "")
            instrument_id = str(getattr(event, "instrument_id", "") or "")
            venue_order_id = str(getattr(event, "venue_order_id", "") or "")
            venue_trade_id = str(getattr(event, "trade_id", "") or "")
            account_id = str(getattr(event, "account_id", "") or "")
            identities = (
                trader_id,
                native_strategy_id,
                client_order_id,
                instrument_id,
                venue_order_id,
                venue_trade_id,
                account_id,
                reservation_owner,
                expected_reservation_id,
            )
            if (
                not pool_key
                or not position_side
                or any(not value or value != value.strip() for value in identities)
                or evidence["venue_trade_id"] != venue_trade_id
                or evidence["venue_fill_id"] != venue_trade_id
            ):
                return None

            lookup_started = True
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT fill.id,bootstrap.pool_key,fill.epoch_id,fill.event_type,
                           fill.trader_id,fill.strategy_id,fill.client_order_id,
                           fill.instrument_id,fill.venue_order_id,fill.account_id,
                           fill.side,fill.order_type,fill.quantity,fill.price,
                           fill.trigger_price,fill.reason,fill.last_qty,fill.last_px,
                           fill.commission,fill.liquidity_side,fill.reconciliation,
                           fill.ts_event,fill.ts_init,fill.venue_trade_id,
                           fill.venue_fill_id,fill.venue_event_id,fill.position_id,
                           fill.venue_position_id,fill.position_side,
                           fill.commission_amount,fill.commission_asset,
                           fill.commission_currency,fill.fee_price,
                           fill.fee_price_source,fill.fee_price_at
                    FROM public.read_strategy_reservation_bootstrap(%s,%s) AS bootstrap
                    JOIN public.order_events AS fill
                      ON fill.epoch_id=bootstrap.epoch_id
                     AND fill.pool_id=bootstrap.pool_id
                    WHERE bootstrap.reservation_id=%s::uuid
                      AND lower(bootstrap.pool_key)=lower(%s)
                      AND fill.instrument_id=%s
                      AND (fill.venue_trade_id=%s OR fill.venue_fill_id=%s)
                    ORDER BY fill.id
                    LIMIT 3
                    """,
                    (
                        pool_key,
                        reservation_owner,
                        expected_reservation_id,
                        pool_key,
                        instrument_id,
                        venue_trade_id,
                        venue_trade_id,
                    ),
                )
                rows = cur.fetchall()
            if getattr(self._pg_conn, "autocommit", True) is False:
                lookup_close_attempted = True
                self._pg_conn.rollback()
            if len(rows) != 1:
                return None
            (
                order_event_id,
                row_pool_key,
                epoch_id,
                event_type,
                row_trader_id,
                row_strategy_id,
                row_client_order_id,
                row_instrument_id,
                row_venue_order_id,
                row_account_id,
                row_side,
                row_order_type,
                row_quantity,
                row_price,
                row_trigger_price,
                row_reason,
                row_last_qty,
                row_last_px,
                row_commission,
                row_liquidity_side,
                reconciliation,
                row_ts_event,
                row_ts_init,
                row_venue_trade_id,
                row_venue_fill_id,
                row_venue_event_id,
                row_position_id,
                row_venue_position_id,
                row_position_side,
                row_commission_amount,
                row_commission_asset,
                row_commission_currency,
                row_fee_price,
                row_fee_price_source,
                row_fee_price_at,
            ) = rows[0]
            expected_commission_asset = evidence["commission_asset"]
            expected_commission_currency = evidence["commission_currency"]
            expected_last_qty = _exact_decimal(getattr(event, "last_qty", None))
            expected_last_px = _exact_decimal(getattr(event, "last_px", None))
            expected_commission = _exact_decimal(getattr(event, "commission", None))
            expected_side = str(getattr(event, "order_side", "") or "") or None
            expected_order_type = str(getattr(event, "order_type", "") or "") or None
            expected_liquidity_side = (
                str(getattr(event, "liquidity_side", "") or "") or None
            )
            immutable_evidence = (
                row_pool_key == pool_key
                and epoch_id is not None
                and event_type == "FILLED"
                and row_trader_id == trader_id
                and row_strategy_id == native_strategy_id
                and row_client_order_id == client_order_id
                and row_instrument_id == instrument_id
                and row_venue_order_id == venue_order_id
                and row_account_id == account_id
                and row_side == expected_side
                and row_order_type == expected_order_type
                and row_quantity is None
                and row_price is None
                and row_trigger_price is None
                and row_reason is None
                and row_last_qty == expected_last_qty
                and row_last_px == expected_last_px
                and row_commission == expected_commission
                and row_liquidity_side == expected_liquidity_side
                and reconciliation is True
                and row_ts_event == getattr(event, "ts_event", None)
                and row_ts_init == getattr(event, "ts_init", None)
                and row_venue_trade_id == venue_trade_id
                and row_venue_fill_id == venue_trade_id
                and row_venue_event_id is None
                and row_position_id == evidence["position_id"]
                and row_venue_position_id == evidence["venue_position_id"]
                and row_position_side == position_side
                and row_commission_amount == evidence["commission_amount"]
                and row_commission_asset == expected_commission_asset
                and row_commission_currency == expected_commission_currency
                and row_fee_price == evidence["fee_price"]
                and row_fee_price_source == evidence["fee_price_source"]
                and row_fee_price_at == evidence["fee_price_at"]
            )
            if (
                not immutable_evidence
                or isinstance(order_event_id, bool)
                or not isinstance(order_event_id, int)
                or order_event_id <= 0
            ):
                return None
            return order_event_id
        except Exception as exc:
            if (
                lookup_started
                and not lookup_close_attempted
                and getattr(self._pg_conn, "autocommit", True) is False
            ):
                try:
                    lookup_close_attempted = True
                    self._pg_conn.rollback()
                except Exception:
                    pass
            self.log.warning(
                "[NUIBridge] durable reconciliation fill lookup failed: %s",
                exc,
            )
            return None

    def _record_order_fill_evidence(
        self,
        *,
        event: OrderFilled,
        order_event_id: int,
        instrument: Any = None,
        reservation_enforce: bool = False,
    ) -> bool:
        """Append exact fill evidence through the protected NT SDK contract."""
        if not self._pg_available or self._pg_conn is None:
            return False
        try:
            # Extract and validate every authoritative value before importing or
            # invoking the database seam.  Any coercion defect is evidence-only.
            account_type = str(getattr(self.config, "account_type", "") or "").lower()
            pool_key = {
                "futures": "binance_usdtm_futures",
                "spot": "binance_spot",
            }.get(account_type)
            evidence = _order_fill_evidence(
                event,
                instrument,
                reservation_enforce=reservation_enforce,
            )
            position_side = evidence["position_side"]
            if (
                account_type == "spot"
                or str(getattr(self.config, "oms_type", "") or "").upper() == "NETTING"
            ):
                position_side = "BOTH"

            venue_order_id = str(getattr(event, "venue_order_id", "") or "").strip()
            venue_trade_id = evidence["venue_trade_id"]
            if not pool_key or not venue_order_id or not venue_trade_id or not position_side:
                self.log.warning(
                    "[NUIBridge] Phase 3 fill evidence incomplete; attribution remains "
                    "HOUSE/UNATTRIBUTED | strategy=%s client_order_id=%s "
                    "venue_order_id=%s venue_trade_id=%s position_side=%s",
                    self._strategy_id,
                    getattr(event, "client_order_id", None),
                    venue_order_id or None,
                    venue_trade_id,
                    position_side,
                )
                return False

            recorder = _import_record_order_fill_evidence()
            if recorder is None:
                return False

            return bool(recorder(
                self._pg_conn,
                order_event_id=order_event_id,
                pool_key=pool_key,
                # Match the existing native FILLED row exactly. Manager-facing
                # ownership is recovered through immutable opening evidence.
                strategy_id=str(event.strategy_id),
                client_order_id=str(event.client_order_id),
                instrument_id=str(event.instrument_id),
                venue_order_id=venue_order_id,
                venue_trade_id=venue_trade_id,
                venue_fill_id=evidence["venue_fill_id"],
                venue_event_id=evidence["venue_event_id"],
                position_id=evidence["position_id"],
                venue_position_id=evidence["venue_position_id"],
                position_side=position_side,
                commission_amount=evidence["commission_amount"],
                commission_asset=evidence["commission_asset"],
                commission_currency=evidence["commission_currency"],
                fee_price=evidence["fee_price"],
                fee_price_source=evidence["fee_price_source"],
                fee_price_at=evidence["fee_price_at"],
            ))
        except Exception as exc:
            try:
                self.log.warning(
                    "[NUIBridge] Phase 3 fill evidence failed open: %s",
                    exc,
                )
            except Exception:
                pass
            return False

    def _record_strategy_funding_evidence(
        self,
        *,
        evidence: dict[str, Any],
    ) -> bool:
        """Append exact funding-leg evidence through the protected SDK."""
        if not self._pg_available or self._pg_conn is None:
            return False
        try:
            recorder = _import_record_strategy_funding_evidence()
            if recorder is None:
                return False
            return bool(recorder(self._pg_conn, **evidence))
        except Exception as exc:
            try:
                self.log.warning(
                    "[NUIBridge] Phase 3 funding evidence failed open: %s",
                    exc,
                )
            except Exception:
                pass
            return False

    def _record_strategy_funding_adjustment(
        self,
        *,
        event: PositionAdjusted,
    ) -> bool:
        """Merge exact funding PnL through the protected, race-safe SDK seam."""
        if not self._pg_available or self._pg_conn is None:
            return False
        try:
            pnl_change = _exact_decimal(event.pnl_change)
            if pnl_change is None:
                raise ValueError("funding adjustment requires exact pnl_change")
            cumulative_value = getattr(event, "cumulative_pnl", None)
            cumulative_pnl = (
                _exact_decimal(cumulative_value)
                if cumulative_value is not None
                else None
            )
            recorder = _import_record_strategy_funding_adjustment()
            if recorder is None:
                return False
            return bool(recorder(
                self._pg_conn,
                position_id=str(event.position_id),
                strategy_id=str(event.strategy_id),
                instrument_id=str(event.instrument_id),
                pnl_change=pnl_change,
                cumulative_pnl=cumulative_pnl,
                funding_timestamp_ns=event.ts_event,
                observed_at_ns=event.ts_init,
            ))
        except Exception as exc:
            try:
                self.log.warning(
                    "[NUIBridge] Phase 3 funding adjustment failed open: %s",
                    exc,
                )
            except Exception:
                pass
            return False

    def _on_order_event(self, event) -> None:
        """Handle any OrderEvent — persist to order_events table + NOTIFY.

        AL-P1-SAFE-007: Skip external orders (manual trades on shared account).
        AL-P1-OEVT-001: Enrich with cum_qty/avg_px from Order cache.
        """
        # RECON-ADOPT 2026-04-25: capture NT StrategyId from event flow as a
        # fallback for cache.strategy_ids() during early lifecycle.
        self._capture_nt_strategy_id(event)
        if NUIBridgeActor._skip_foreign_tagged_event(
            self,
            client_order_id=getattr(event, "client_order_id", None),
            source=type(event).__name__,
        ):
            return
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

        lifecycle_owner = str(getattr(self, "_strategy_id", "") or "").strip()
        reservation_mode = _resolve_capital_reservation_mode()
        reservation_id = None
        if lifecycle_owner and reservation_mode == "enforce":
            try:
                reservation_id = fixed_capital_lifecycle_reservation_id(
                    strategy_id=lifecycle_owner,
                    client_order_id=str(event.client_order_id),
                    instrument_id=str(event.instrument_id),
                )
            except Exception as exc:
                self.log.warning(
                    "[NUIBridge] fixed-capital lifecycle identity is blocked: %s",
                    exc,
                )
                return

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
            # I-4 H1: NT order tags (e.g. ["safety", "hard_floor"]) — enriched
            # from the cached Order below. Lets the Failed Entries panel badge a
            # denied protective/exit order (incl. the MARKET reduce-only close
            # the order_type='STOP*' proxy missed) as SAFETY, not a failed entry.
            "tags": None,
            "ts_event": event.ts_event,
            "ts_init": event.ts_init,
        }

        # Fill-specific fields
        if isinstance(event, OrderFilled):
            if reservation_id is not None:
                try:
                    exact_last_qty = _exact_decimal(event.last_qty)
                    exact_last_px = _exact_decimal(event.last_px)
                    exact_commission = _exact_decimal(event.commission)
                    if exact_last_qty is None or exact_last_px is None:
                        raise ValueError(
                            "protected fill requires exact quantity and price"
                        )
                    row["last_qty"] = str(exact_last_qty)
                    row["last_px"] = str(exact_last_px)
                    row["commission"] = (
                        str(exact_commission) if exact_commission is not None else None
                    )
                except Exception as exc:
                    self.log.warning(
                        "[NUIBridge] fixed-capital fill precision is blocked: %s",
                        exc,
                    )
                    return
            else:
                row["last_qty"] = float(event.last_qty)
                row["last_px"] = float(event.last_px)
                row["commission"] = (
                    float(event.commission.as_double()) if event.commission else None
                )
            row["liquidity_side"] = str(event.liquidity_side) if event.liquidity_side else None
            row["reconciliation"] = getattr(event, "reconciliation", False)

        # AL-P1-OEVT-001: enrich with cumulative fill data from Order cache
        order = self.cache.order(event.client_order_id)
        if order is not None:
            row["cum_qty"] = float(order.filled_qty) if order.filled_qty else None
            row["avg_px"] = order.avg_px if order.avg_px > 0 else None
            # I-4 H1: carry the order's tags so the panel can classify safety
            # orders by the canonical "safety" tag. The denied order IS in the
            # cache here even for OrderDenied — NT RiskEngine._deny_order adds it
            # before emitting the event (risk/engine.pyx:1121-1122), including the
            # MAX_ORDER_SUBMIT_RATE throttle-denial path (the SAHARA case).
            # order.tags is list[str] | None; store a plain list (psycopg2 adapts
            # it to a PG text[]) or None.
            row["tags"] = list(order.tags) if order.tags else None

        # Rejection reason
        if hasattr(event, "reason") and event.reason:
            row["reason"] = str(event.reason)

        durable_reconciliation_fill = False
        if (
            reservation_id is not None
            and isinstance(event, OrderFilled)
            and getattr(event, "reconciliation", False)
        ):
            instrument = None
            try:
                instrument = self.cache.instrument(event.instrument_id)
            except Exception:
                pass
            order_event_id = NUIBridgeActor._resolve_durable_reconciliation_fill_event(
                self,
                event=event,
                reservation_id=reservation_id,
                strategy_id=lifecycle_owner,
                instrument=instrument,
            )
            if order_event_id is None:
                self.log.warning(
                    "[NUIBridge] fixed-capital reconciliation fill lacks one "
                    "exact durable evidence row",
                )
                return
            durable_reconciliation_fill = True
        else:
            order_event_id = (
                self._insert_reservation_lifecycle_event(reservation_id, row)
                if reservation_id is not None
                else self._insert_order_event(row)
            )

        if (
            order_event_id is not None
            and lifecycle_owner
            and reservation_mode == "enforce"
            and not isinstance(event, OrderFilled)
        ):
            lifecycle_durable = True
            connection = getattr(self, "_pg_conn", None)
            if connection is not None and getattr(connection, "autocommit", True) is False:
                try:
                    connection.commit()
                except Exception as exc:
                    lifecycle_durable = False
                    self.log.warning(
                        "[NUIBridge] fixed-capital lifecycle blocked because "
                        "the legacy event commit failed: %s",
                        exc,
                    )
            lifecycle_ok = lifecycle_durable and process_fixed_capital_order_event(
                strategy_id=lifecycle_owner,
                event=event,
                event_type=event_type,
                durable_event_id=order_event_id,
                order=order,
            )
            if not lifecycle_ok and event_type in {
                "DENIED",
                "ACCEPTED",
                "CANCELED",
                "EXPIRED",
                "REJECTED",
            }:
                self.log.warning(
                    "[NUIBridge] fixed-capital lifecycle remains blocked "
                    "event=%s client_order_id=%s",
                    event_type,
                    event.client_order_id,
                )

        # Default-off preserves the historical path exactly. Reservation enforce
        # also needs the immutable fill evidence even when strategy accounting is
        # off: consume_strategy_reservation proves the fill from that protected
        # row. The reservation transition therefore runs only after this block.
        if isinstance(event, OrderFilled) and order_event_id is not None:
            accounting_mode = _resolve_strategy_accounting_mode()
            evidence_ready = reservation_mode != "enforce"
            if accounting_mode != "off" or reservation_mode == "enforce":
                evidence_ready = True
                connection = getattr(self, "_pg_conn", None)
                # Reconciliation can temporarily leave the shared connection in
                # non-autocommit mode.  Make the already-inserted legacy fill
                # durable before the protected helper can roll back its own
                # failed enrichment.  Legacy/off never takes this branch.
                if (
                    not durable_reconciliation_fill
                    and connection is not None
                    and getattr(connection, "autocommit", True) is False
                ):
                    try:
                        connection.commit()
                    except Exception as exc:
                        evidence_ready = False
                        try:
                            self.log.warning(
                                "[NUIBridge] Phase 3 fill evidence skipped because "
                                "the legacy fill commit failed: %s",
                                exc,
                            )
                        except Exception:
                            pass
                if evidence_ready and not durable_reconciliation_fill:
                    instrument = None
                    try:
                        instrument = self.cache.instrument(event.instrument_id)
                    except Exception:
                        pass
                    try:
                        evidence_ready = bool(self._record_order_fill_evidence(
                            event=event,
                            order_event_id=order_event_id,
                            instrument=instrument,
                            reservation_enforce=reservation_id is not None,
                        ))
                    except Exception as exc:
                        evidence_ready = False
                        try:
                            self.log.warning(
                                "[NUIBridge] Phase 3 fill evidence failed open: %s",
                                exc,
                            )
                        except Exception:
                            pass

            if lifecycle_owner and reservation_mode == "enforce":
                lifecycle_ok = evidence_ready and process_fixed_capital_order_event(
                    strategy_id=lifecycle_owner,
                    event=event,
                    event_type=event_type,
                    durable_event_id=order_event_id,
                    order=order,
                )
                if not lifecycle_ok:
                    self.log.warning(
                        "[NUIBridge] fixed-capital lifecycle remains blocked "
                        "event=%s client_order_id=%s",
                        event_type,
                        event.client_order_id,
                    )

        # Phase 15 M-CL2: project this event onto the command lifecycle IFF the
        # order carries a cmd:<command_id> tag (set by the M-CL3+ executor). Orders
        # with no cmd tag (autonomous entries/exits, external trades) are not
        # commands → not projected. Best-effort: never let it break persistence.
        if (
            self._command_projection is not None
            and _extract_command_id is not None
            and order is not None
        ):
            cmd_id = _extract_command_id(getattr(order, "tags", None))
            if cmd_id is not None:
                # Reliable completion (M-CL2 audit H1/F-R2-1): NT applies the fill to
                # the cached Order and updates the cache BEFORE publishing the event
                # (the cum_qty enrichment above relies on the same ordering), so
                # order.is_closed / order.leaves_qty here reflect THIS event. The
                # derivation is the pure, unit-tested leaves_from_order_state() so the
                # bridge's completion logic is covered without nautilus_trader.
                leaves = None
                try:
                    leaves = _leaves_from_order_state(
                        getattr(order, "is_closed", False),
                        getattr(order, "leaves_qty", None),
                    )
                except Exception:
                    leaves = None
                self._command_projection.project_order_event(
                    command_id=cmd_id,
                    client_order_id=row["client_order_id"],
                    event_type=event_type,
                    leaves_qty=leaves,
                    reason=row["reason"],
                    venue_order_id=row["venue_order_id"],
                    ts=(event.ts_event / 1e9 if getattr(event, "ts_event", None) is not None else None),
                )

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

    def _note_external_position_echo(self, event) -> None:
        """Count/log shared-account EXTERNAL position echoes suppressed by the bridge."""
        self._external_position_echo_count = getattr(self, "_external_position_echo_count", 0) + 1
        try:
            self.log.debug(
                "[NUIBridge] suppressed EXTERNAL position echo "
                f"type={type(event).__name__} "
                f"pid={getattr(event, 'position_id', '?')} "
                f"iid={getattr(event, 'instrument_id', '?')} "
                f"(total={self._external_position_echo_count})"
            )
        except Exception:
            pass

    def _is_foreign_tagged_client_order(self, client_order_id: object) -> bool:
        """Return True when an NT client_order_id explicitly belongs elsewhere."""
        owner_tag = _extract_nt_client_order_tag(client_order_id)
        if owner_tag is None:
            return False
        local_tag = str(getattr(self, "_order_id_tag", "") or "").strip().upper() or None
        if local_tag is None:
            return False
        return owner_tag != local_tag

    def _skip_foreign_tagged_event(self, *, client_order_id: object, source: str) -> bool:
        if not NUIBridgeActor._is_foreign_tagged_client_order(self, client_order_id):
            return False
        try:
            self.log.info(
                "[NUIBridge] skip foreign tagged order: "
                f"coid={client_order_id} local_strategy={self._strategy_id} "
                f"owner_tag={_extract_nt_client_order_tag(client_order_id)} "
                f"local_tag={getattr(self, '_order_id_tag', None)} source={source}"
            )
        except Exception:
            pass
        return True

    def _position_readiness_state_limit(self) -> int:
        configured = int(getattr(self.config, "position_readiness_state_limit", 128) or 128)
        return max(1, min(configured, 1024))

    def _identity_repair_read_dsn(self) -> str:
        """Resolve only the existing strategy-role DSN for read-only lookups."""
        configured = str(getattr(self.config, "pg_dsn", "") or "").strip()
        if configured:
            return configured
        reader = _import_read_dsn()
        return str(reader() if reader else "").strip()

    def _start_identity_repair_command_poller(self) -> None:
        """Enable this opt-in poller only with both Core readiness and executor capability."""
        self._identity_repair_command_stopping = False
        path = getattr(self.config, "identity_repair_executor_dsn_file", "")
        if not _POSITION_READINESS_AVAILABLE or not str(
            getattr(self.config, "position_readiness_client_id", "") or "",
        ).strip() or type(path) is not str or not path.strip():
            return
        try:
            with open(path, encoding="utf-8") as handle:
                executor_dsn = handle.read().strip()
            from strategies.shared.identity_repair_executor_transport import IdentityRepairExecutorTransport
            transport = IdentityRepairExecutorTransport(executor_dsn)
        except Exception:
            return
        if not transport.enabled:
            return
        self._identity_repair_executor_transport = transport
        self.clock.set_timer(
            name="nui_bridge_identity_repair_command_poll",
            interval=timedelta(seconds=10),
            callback=self._poll_identity_repair_commands,
        )
        self._identity_repair_verification_stopping = False
        self.clock.set_timer(
            name="nui_bridge_identity_repair_verification_poll",
            interval=timedelta(seconds=10),
            callback=NUIBridgeActor._poll_identity_repair_verifications.__get__(
                self,
                NUIBridgeActor,
            ),
        )

    def _poll_identity_repair_commands(self, _event=None) -> bool:
        """Claim one dedicated repair command, then request one readiness envelope.

        This actor never performs generic command mutation, repair execution, or
        completion. A lost terminal is recovered solely by the durable lease expiry.
        """
        lock = getattr(self, "_identity_repair_command_lock", None)
        if lock is None or not lock.acquire(blocking=False):
            return False
        try:
            now_ns = self.clock.timestamp_ns()
            if not NUIBridgeActor._is_nonnegative_readiness_int(now_ns):
                return False
            pending_registry = getattr(self, "_identity_repair_command_pending", None)
            if type(pending_registry) is dict:
                for request_id, pending in tuple(pending_registry.items()):
                    if (
                        type(pending) is _IdentityRepairCommandPending
                        and now_ns > pending.readiness_pending.deadline_ns
                        and pending_registry.get(request_id) is pending
                    ):
                        pending_registry.pop(request_id, None)
            transport = getattr(self, "_identity_repair_executor_transport", None)
            if (
                getattr(self, "_identity_repair_command_stopping", False)
                or transport is None or not getattr(transport, "enabled", False)
                or not _POSITION_READINESS_AVAILABLE
                or not str(getattr(self.config, "position_readiness_client_id", "") or "").strip()
                or getattr(self, "_identity_repair_command_pending", None)
            ):
                return False
            proof_registry = getattr(self, "_identity_repair_command_proofs", None)
            if type(proof_registry) is not dict:
                return False
            if proof_registry:
                if len(proof_registry) != 1:
                    return False
                command_id, proof = next(iter(proof_registry.items()))
                if (
                    type(command_id) is not int
                    or command_id <= 0
                    or type(proof) is not _IdentityRepairCommandProof
                    or proof.pending.command_id != command_id
                ):
                    return False
                if proof.pending.lease_expires_ts > time.time():
                    applied = NUIBridgeActor._apply_identity_repair_command_proof(
                        self,
                        proof,
                    )
                    if applied and proof_registry.get(command_id) is proof:
                        proof_registry.pop(command_id, None)
                    return applied
                proof_registry.pop(command_id, None)
            if len(proof_registry) >= NUIBridgeActor._position_readiness_state_limit(self):
                return False
            dsn = NUIBridgeActor._identity_repair_read_dsn(self)
            if not dsn:
                return False
            command_ids = _read_identity_repair_command_ids(dsn, self._strategy_id)
            if len(command_ids) != 1:
                return False
            command_id = command_ids[0]
            lease_id = str(uuid.uuid4())
            result = transport.claim_command(
                command_id=command_id, lease_id=lease_id, lease_seconds=120,
            )
            if not NUIBridgeActor._valid_identity_repair_command_result(
                self, result, command_id, lease_id,
            ):
                return False
            expiry = result.lease_expires_ts
            deadline_secs = max(1, min(int(getattr(self.config, "position_readiness_deadline_secs", 5) or 5), 60))
            deadline_ns = min(now_ns + deadline_secs * 1_000_000_000, int(expiry * 1_000_000_000))
            if deadline_ns <= now_ns:
                return False
            request_id = str(uuid.uuid4())
            if request_id in self._identity_repair_command_pending or request_id in getattr(self, "_position_readiness_pending", {}):
                return False
            opening_order_id = ClientOrderId(result.opening_order_id)
            order_id_tag = _extract_nt_client_order_tag(opening_order_id)
            if order_id_tag != self._order_id_tag:
                return False
            pending = _PositionReadinessPending(
                request_id=request_id, client_id=ClientId(result.client_id),
                account_id=AccountId(result.account_id), instrument_id=InstrumentId.from_str(result.instrument_id),
                manager_strategy_id=self._strategy_id, nt_strategy_id=result.nt_strategy_id,
                order_id_tag=order_id_tag, opening_client_order_id=result.opening_order_id,
                cache_position_id=result.cache_position_id, venue=result.venue,
                requested_at_ns=now_ns, deadline_ns=deadline_ns,
            )
            command_pending = _IdentityRepairCommandPending(
                command_id=result.command_id, lease_id=lease_id,
                lease_expires_ts=float(expiry), repair_id=result.repair_id,
                candidate_version=result.candidate_version, actor=result.actor,
                actor_principal=result.actor_principal, candidate_mode=result.position_mode,
                readiness_pending=pending,
            )
            self._identity_repair_command_pending[request_id] = command_pending
            try:
                self._msgbus.send(endpoint="ExecEngine.generate_position_readiness", msg=GeneratePositionReadiness(
                    client_id=pending.client_id, account_id=pending.account_id,
                    instrument_id=pending.instrument_id, request_id=request_id,
                    command_id=UUID4(), ts_init=now_ns,
                ))
            except Exception:
                if self._identity_repair_command_pending.get(request_id) is command_pending:
                    self._identity_repair_command_pending.pop(request_id, None)
                return False
            return True
        except Exception:
            return False
        finally:
            lock.release()

    def _poll_identity_repair_verifications(self, _event=None) -> bool:
        """Claim one durable post-commit check and request fresh Core evidence."""
        lock = getattr(self, "_identity_repair_verification_lock", None)
        if lock is None or not lock.acquire(blocking=False):
            return False
        try:
            now_ns = self.clock.timestamp_ns()
            if not NUIBridgeActor._is_nonnegative_readiness_int(now_ns):
                return False
            pending_registry = getattr(
                self,
                "_identity_repair_verification_pending",
                None,
            )
            if type(pending_registry) is dict:
                for request_id, pending in tuple(pending_registry.items()):
                    if (
                        type(pending) is _IdentityRepairVerificationPending
                        and now_ns > pending.readiness_pending.deadline_ns
                        and pending_registry.get(request_id) is pending
                    ):
                        pending_registry.pop(request_id, None)
            transport = getattr(self, "_identity_repair_executor_transport", None)
            if (
                getattr(self, "_identity_repair_verification_stopping", False)
                or transport is None
                or not getattr(transport, "enabled", False)
                or not _POSITION_READINESS_AVAILABLE
                or not str(
                    getattr(self.config, "position_readiness_client_id", "") or "",
                ).strip()
                or getattr(self, "_identity_repair_verification_pending", None)
            ):
                return False
            dsn = NUIBridgeActor._identity_repair_read_dsn(self)
            if not dsn:
                return False

            recovery_ids = _read_identity_repair_recovery_command_ids(
                dsn,
                self._strategy_id,
            )
            if len(recovery_ids) == 1:
                result = transport.recover_command(command_id=recovery_ids[0])
                return type(result) is dict and result.get("command_id") == recovery_ids[0]

            command_ids = _read_identity_repair_verification_command_ids(
                dsn,
                self._strategy_id,
            )
            if len(command_ids) != 1:
                return False
            command_id = command_ids[0]
            lease_id = str(uuid.uuid4())
            result = transport.claim_verification(
                command_id=command_id,
                lease_id=lease_id,
                lease_seconds=120,
            )
            if not NUIBridgeActor._valid_identity_repair_verification_result(
                self,
                result,
                command_id,
                lease_id,
            ):
                return False

            deadline_secs = max(
                1,
                min(
                    int(
                        getattr(
                            self.config,
                            "position_readiness_deadline_secs",
                            5,
                        )
                        or 5,
                    ),
                    60,
                ),
            )
            deadline_ns = min(
                now_ns + deadline_secs * 1_000_000_000,
                int(result.lease_expires_ts * 1_000_000_000),
            )
            if deadline_ns <= now_ns:
                return False
            request_id = str(uuid.uuid4())
            if (
                request_id in self._identity_repair_verification_pending
                or request_id in getattr(self, "_identity_repair_command_pending", {})
                or request_id in getattr(self, "_position_readiness_pending", {})
            ):
                return False
            opening_order_id = ClientOrderId(result.opening_order_id)
            order_id_tag = _extract_nt_client_order_tag(opening_order_id)
            if order_id_tag != self._order_id_tag:
                return False
            readiness = _PositionReadinessPending(
                request_id=request_id,
                client_id=ClientId(result.client_id),
                account_id=AccountId(result.account_id),
                instrument_id=InstrumentId.from_str(result.instrument_id),
                manager_strategy_id=self._strategy_id,
                nt_strategy_id=result.nt_strategy_id,
                order_id_tag=order_id_tag,
                opening_client_order_id=result.opening_order_id,
                cache_position_id=result.cache_position_id,
                venue=result.venue,
                requested_at_ns=now_ns,
                deadline_ns=deadline_ns,
            )
            pending = _IdentityRepairVerificationPending(
                command_id=result.command_id,
                lease_id=result.lease_id,
                lease_expires_ts=float(result.lease_expires_ts),
                verification_attempt=result.verification_attempt,
                repair_id=result.repair_id,
                candidate_version=result.candidate_version,
                actor=result.actor,
                position_mode=result.position_mode,
                position_side=result.position_side,
                identity_revision=result.identity_revision,
                readiness_pending=readiness,
            )
            self._identity_repair_verification_pending[request_id] = pending
            try:
                self._msgbus.send(
                    endpoint="ExecEngine.generate_position_readiness",
                    msg=GeneratePositionReadiness(
                        client_id=readiness.client_id,
                        account_id=readiness.account_id,
                        instrument_id=readiness.instrument_id,
                        request_id=request_id,
                        command_id=UUID4(),
                        ts_init=now_ns,
                    ),
                )
            except Exception:
                if self._identity_repair_verification_pending.get(request_id) is pending:
                    self._identity_repair_verification_pending.pop(request_id, None)
                return False
            return True
        except Exception:
            return False
        finally:
            lock.release()

    def _valid_identity_repair_verification_result(
        self,
        result: object,
        command_id: int,
        lease_id: str,
    ) -> bool:
        """Validate the executor-owned verification claim's complete route."""
        try:
            if (
                type(command_id) is not int
                or command_id <= 0
                or type(lease_id) is not str
                or not lease_id
            ):
                return False
            for name in (
                "command_id",
                "verification_attempt",
                "repair_id",
                "candidate_version",
                "identity_revision",
            ):
                value = getattr(result, name, None)
                if type(value) is not int or value <= 0:
                    return False
            if result.verification_attempt > 5:
                return False
            for name in (
                "lease_id",
                "actor",
                "manager_strategy_id",
                "nt_strategy_id",
                "venue",
                "client_id",
                "account_id",
                "position_mode",
                "position_side",
                "instrument_id",
                "cache_position_id",
                "opening_order_id",
            ):
                value = getattr(result, name, None)
                if type(value) is not str or not value.strip():
                    return False
            expiry = getattr(result, "lease_expires_ts", None)
            if (
                type(expiry) not in (int, float)
                or isinstance(expiry, bool)
                or not math.isfinite(expiry)
                or expiry <= time.time()
                or result.command_id != command_id
                or result.lease_id != lease_id
                or result.manager_strategy_id != self._strategy_id
                or result.nt_strategy_id != self._configured_nt_strategy_id
                or result.client_id
                != str(
                    getattr(self.config, "position_readiness_client_id", "") or "",
                ).strip()
                or result.position_mode not in {"HEDGING", "NETTING"}
                or result.position_side not in {"LONG", "SHORT"}
            ):
                return False
            client_id = ClientId(result.client_id)
            account_id = AccountId(result.account_id)
            instrument_id = InstrumentId.from_str(result.instrument_id)
            PositionId(result.cache_position_id)
            opening_order_id = ClientOrderId(result.opening_order_id)
            return (
                str(client_id) == result.client_id
                and str(account_id) == result.account_id
                and str(instrument_id) == result.instrument_id
                and str(instrument_id.venue) == result.venue
                and _extract_nt_client_order_tag(opening_order_id) == self._order_id_tag
            )
        except Exception:
            return False

    def _build_identity_repair_apply_fields(
        self,
        proof: _IdentityRepairCommandProof,
    ) -> dict[str, object] | None:
        """Rebuild the canonical Task-14 proof without persisting it."""
        try:
            if type(proof) is not _IdentityRepairCommandProof:
                return None
            command = proof.pending
            evidence = proof.evidence
            if (
                type(command) is not _IdentityRepairCommandPending
                or type(evidence) is not _PositionReadinessEvidence
                or command.lease_expires_ts <= time.time()
            ):
                return None
            seed = NUIBridgeActor._prepare_position_readiness_observation(self, evidence)
            if type(seed) is not _PositionReadinessObservationSeed:
                return None
            dsn = NUIBridgeActor._identity_repair_read_dsn(self)
            if not dsn:
                return None
            rows = _read_identity_repair_journal_rows(
                dsn,
                (
                    evidence.pending.manager_strategy_id,
                    evidence.pending.nt_strategy_id,
                    evidence.pending.venue,
                    str(evidence.pending.account_id),
                    evidence.position_mode,
                    str(evidence.pending.instrument_id),
                    evidence.pending.opening_client_order_id,
                ),
            )
            if type(rows) is not list or len(rows) != 1:
                return None
            (
                journal_trade_id,
                journal_position_id,
                journal_mode,
                journal_mode_source,
                journal_opening_order_id,
                journal_venue_order_id,
                journal_direction,
                journal_quantity,
                journal_entry_price,
                journal_identity_revision,
            ) = rows[0]
            if (
                type(journal_trade_id) is not int
                or journal_trade_id <= 0
                or type(journal_identity_revision) is not int
                or journal_identity_revision <= 0
                or type(journal_position_id) is not str
                or not journal_position_id.strip()
                or journal_position_id == evidence.pending.cache_position_id
                or str(journal_mode or "").strip().upper() != evidence.position_mode
                or journal_mode_source != "runner_config"
                or journal_opening_order_id != evidence.pending.opening_client_order_id
                or str(journal_direction or "").strip().upper() != seed.cache_direction
            ):
                return None
            observation_sdk = _import_identity_repair_observation_sdk()
            if observation_sdk is None:
                return None
            request_type, _record = observation_sdk
            observation = request_type(
                manager_strategy_id=evidence.pending.manager_strategy_id,
                nt_strategy_id=evidence.pending.nt_strategy_id,
                venue=evidence.pending.venue,
                account_id=str(evidence.pending.account_id),
                position_mode=evidence.position_mode,
                readiness_client_id=str(evidence.pending.client_id),
                cache_position_id=evidence.pending.cache_position_id,
                cache_opening_client_order_id=evidence.pending.opening_client_order_id,
                reported_position_id=evidence.reported_position_id,
                cache_instrument_id=str(evidence.pending.instrument_id),
                cache_direction=seed.cache_direction,
                cache_quantity=seed.cache_quantity,
                reported_quantity=evidence.quantity,
                reported_position_side=evidence.position_side,
                cache_entry_price=seed.cache_entry_price,
                reported_entry_price=str(Decimal(str(evidence.reported_entry_price))),
                outcome=evidence.outcome,
                health=evidence.health,
                provenance=evidence.provenance,
                request_id=evidence.pending.request_id,
                request_generation=evidence.request_generation,
                mode_source_generation=evidence.mode_source_generation,
                mode_source_timestamp_ns=evidence.mode_source_timestamp_ns,
                requested_at_ns=evidence.pending.requested_at_ns,
                reported_observed_at_ns=evidence.report_observed_at_ns,
                completed_at_ns=evidence.completed_at_ns,
                readiness_evidence_received_at_ns=evidence.received_at_ns,
                deadline_ns=evidence.pending.deadline_ns,
                freshness_ns=evidence.freshness_ns,
                journal_trade_id=journal_trade_id,
                journal_cache_position_id=journal_position_id,
                journal_declared_position_mode=str(journal_mode),
                journal_position_mode_source=journal_mode_source,
                journal_opening_client_order_id=journal_opening_order_id,
                journal_opening_venue_order_id=(
                    None if journal_venue_order_id is None else str(journal_venue_order_id)
                ),
                journal_direction=str(journal_direction).upper(),
                journal_quantity=str(Decimal(str(journal_quantity))),
                journal_entry_price=str(Decimal(str(journal_entry_price))),
                journal_identity_revision=journal_identity_revision,
            )
            payload = observation.to_database_payload()
            return {
                "repair_id": command.repair_id,
                "expected_candidate_version": command.candidate_version,
                "expected_evidence_snapshot_hash": observation.evidence_snapshot_hash,
                "expected_candidate_fingerprint": observation.candidate_fingerprint,
                "expected_journal_identity_revision": journal_identity_revision,
                "expected_current_cache_position_id": journal_position_id,
                "proposed_cache_position_id": evidence.pending.cache_position_id,
                "actor": command.actor,
                "command_id": command.command_id,
                "command_lease_id": command.lease_id,
                "readiness_receipt": payload["readiness_receipt"],
            }
        except Exception:
            return None

    def _apply_identity_repair_command_proof(
        self,
        proof: _IdentityRepairCommandProof,
    ) -> bool:
        """Invoke only the Core SDK/database-owned compare-and-swap."""
        try:
            fields = NUIBridgeActor._build_identity_repair_apply_fields(self, proof)
            if type(fields) is not dict:
                return False
            transport = getattr(self, "_identity_repair_executor_transport", None)
            if transport is None or not getattr(transport, "enabled", False):
                return False
            result = transport.execute_apply(**fields)
            return (
                type(result) is dict
                and result.get("repair_id") == fields["repair_id"]
                and result.get("candidate_version") == fields["expected_candidate_version"]
                and result.get("evidence_snapshot_hash")
                    == fields["expected_evidence_snapshot_hash"]
                and result.get("previous_cache_position_id")
                    == fields["expected_current_cache_position_id"]
                and result.get("cache_position_id") == fields["proposed_cache_position_id"]
                and result.get("identity_revision")
                    == fields["expected_journal_identity_revision"] + 1
                and result.get("lifecycle_state") == "pending_verification"
            )
        except Exception:
            return False

    def _valid_identity_repair_command_result(self, result: object, command_id: int, lease_id: str) -> bool:
        """Fail closed unless the privileged claim pins the full local readiness scope."""
        if type(command_id) is not int or command_id <= 0 or type(lease_id) is not str or not lease_id:
            return False
        required_ints = ("command_id", "repair_id", "candidate_version")
        required_strings = (
            "lease_id", "actor", "actor_principal", "manager_strategy_id", "nt_strategy_id",
            "venue", "client_id", "account_id", "position_mode", "instrument_id",
            "cache_position_id", "opening_order_id",
        )
        if any(type(getattr(result, key, None)) is not int or getattr(result, key) <= 0 for key in required_ints):
            return False
        if any(type(getattr(result, key, None)) is not str or not getattr(result, key).strip() for key in required_strings):
            return False
        expiry = getattr(result, "lease_expires_ts", None)
        if type(expiry) not in (int, float) or isinstance(expiry, bool) or not math.isfinite(expiry) or expiry <= time.time():
            return False
        if result.command_id != command_id or result.lease_id != lease_id:
            return False
        if result.manager_strategy_id != self._strategy_id or result.nt_strategy_id != self._configured_nt_strategy_id:
            return False
        if result.client_id != str(getattr(self.config, "position_readiness_client_id", "")).strip():
            return False
        if result.position_mode not in {"HEDGING", "NETTING"}:
            return False
        try:
            ClientId(result.client_id)
            AccountId(result.account_id)
            instrument_id = InstrumentId.from_str(result.instrument_id)
            PositionId(result.cache_position_id)
            opening_order_id = ClientOrderId(result.opening_order_id)
        except Exception:
            return False
        return (
            result.venue == str(instrument_id.venue)
            and _extract_nt_client_order_tag(opening_order_id) == self._order_id_tag
        )

    def _subscribe_position_readiness(self) -> None:
        if not _POSITION_READINESS_AVAILABLE:
            return
        client_id = str(getattr(self.config, "position_readiness_client_id", "") or "").strip()
        if client_id:
            self._msgbus.subscribe(
                topic=f"reports.position_readiness.{client_id}",
                handler=self._on_position_readiness_envelope,
            )

    def _unsubscribe_position_readiness(self) -> None:
        if not _POSITION_READINESS_AVAILABLE:
            return
        client_id = str(getattr(self.config, "position_readiness_client_id", "") or "").strip()
        if client_id:
            self._msgbus.unsubscribe(
                topic=f"reports.position_readiness.{client_id}",
                handler=self._on_position_readiness_envelope,
            )

    @staticmethod
    def _is_nonnegative_readiness_int(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0

    @staticmethod
    def _is_positive_readiness_int(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool) and value > 0

    def _resolve_position_readiness_client(self, opening_order_id: object) -> ClientId | None:
        """Resolve the runner-pinned client and reject conflicting cache evidence."""
        configured_raw = getattr(self.config, "position_readiness_client_id", "")
        if type(configured_raw) is not str or not configured_raw.strip():
            return None
        if type(opening_order_id) is not ClientOrderId:
            return None
        try:
            configured_client_id = ClientId(configured_raw.strip())
            cached_client_id = self.cache.client_id(opening_order_id)
        except Exception:
            return None
        if cached_client_id is not None:
            if type(cached_client_id) is not ClientId:
                return None
            if cached_client_id != configured_client_id:
                return None
        return configured_client_id

    def _classify_position_identity_mismatch(self, event) -> _PositionIdentityMismatch | None:
        """Return an exact, typed Task 0 candidate without dispatching or mutating state."""
        if not _POSITION_READINESS_AVAILABLE:
            return None
        if type(event) is not PositionOpened:
            return None
        strategy_id = getattr(event, "strategy_id", None)
        if type(strategy_id) is not StrategyId or not strategy_id.is_external():
            return None

        opening_order_id = getattr(event, "opening_order_id", None)
        account_id = getattr(event, "account_id", None)
        instrument_id = getattr(event, "instrument_id", None)
        position_id = getattr(event, "position_id", None)
        if (
            type(opening_order_id) is not ClientOrderId
            or type(account_id) is not AccountId
            or type(instrument_id) is not InstrumentId
            or type(position_id) is not PositionId
        ):
            return None
        try:
            owner_tag = _extract_nt_client_order_tag(opening_order_id)
        except Exception:
            return None
        local_tag = str(getattr(self, "_order_id_tag", "") or "").strip().upper() or None
        if owner_tag is None or local_tag is None or owner_tag != local_tag:
            return None

        cache_position_id = str(position_id).strip()

        client_id = NUIBridgeActor._resolve_position_readiness_client(self, opening_order_id)
        if client_id is None:
            return None
        manager_strategy_id = str(getattr(self, "_strategy_id", "") or "").strip()
        nt_strategy_id = str(getattr(self, "_configured_nt_strategy_id", "") or "").strip()
        opening_client_order_id = str(opening_order_id or "").strip()
        venue = str(instrument_id.venue)
        if not all(
            (
                manager_strategy_id,
                nt_strategy_id,
                local_tag,
                opening_client_order_id,
                venue,
            ),
        ):
            return None
        return _PositionIdentityMismatch(
            client_id=client_id,
            account_id=account_id,
            instrument_id=instrument_id,
            manager_strategy_id=manager_strategy_id,
            nt_strategy_id=nt_strategy_id,
            order_id_tag=local_tag,
            opening_client_order_id=opening_client_order_id,
            cache_position_id=cache_position_id,
            venue=venue,
        )

    def _request_position_readiness_for_external_event(self, event) -> bool:
        """Request one Task 0 envelope for a locally tagged EXTERNAL position."""
        mismatch = NUIBridgeActor._classify_position_identity_mismatch(self, event)
        if mismatch is None:
            return False
        try:
            now_ns = self.clock.timestamp_ns()
            if not NUIBridgeActor._is_nonnegative_readiness_int(now_ns):
                return False
            for existing_request_id, existing_pending in tuple(
                self._position_readiness_pending.items(),
            ):
                if (
                    type(existing_pending) is _PositionReadinessPending
                    and now_ns > existing_pending.deadline_ns
                    and self._position_readiness_pending.get(existing_request_id)
                    is existing_pending
                ):
                    self._position_readiness_pending.pop(existing_request_id, None)

            if any(
                type(existing) is _PositionReadinessPending
                and existing.pending_key == mismatch.pending_key
                for existing in self._position_readiness_pending.values()
            ):
                return False

            limit = NUIBridgeActor._position_readiness_state_limit(self)
            evidence_key = mismatch.evidence_key("HEDGING")
            if evidence_key not in self._position_readiness_evidence and len(
                self._position_readiness_evidence,
            ) >= limit:
                try:
                    self.log.warning(
                        "[NUIBridge] position-readiness accepted-state capacity reached; "
                        "new identity denied",
                    )
                except Exception:
                    pass
                return False
            if len(self._position_readiness_pending) >= limit:
                return False

            deadline_secs = max(
                1,
                min(
                    int(getattr(self.config, "position_readiness_deadline_secs", 5) or 5),
                    60,
                ),
            )
            request_id = str(uuid.uuid4())
            if request_id in self._position_readiness_pending:
                return False
            pending = _PositionReadinessPending(
                request_id=request_id,
                client_id=mismatch.client_id,
                account_id=mismatch.account_id,
                instrument_id=mismatch.instrument_id,
                manager_strategy_id=mismatch.manager_strategy_id,
                nt_strategy_id=mismatch.nt_strategy_id,
                order_id_tag=mismatch.order_id_tag,
                opening_client_order_id=mismatch.opening_client_order_id,
                cache_position_id=mismatch.cache_position_id,
                venue=mismatch.venue,
                requested_at_ns=now_ns,
                deadline_ns=now_ns + deadline_secs * 1_000_000_000,
            )
            self._position_readiness_pending[request_id] = pending
            command = GeneratePositionReadiness(
                client_id=mismatch.client_id,
                account_id=mismatch.account_id,
                instrument_id=mismatch.instrument_id,
                request_id=request_id,
                command_id=UUID4(),
                ts_init=now_ns,
            )
            self._msgbus.send(
                endpoint="ExecEngine.generate_position_readiness",
                msg=command,
            )
            return True
        except Exception as exc:
            if (
                "request_id" in locals()
                and "pending" in locals()
                and self._position_readiness_pending.get(request_id) is pending
            ):
                self._position_readiness_pending.pop(request_id, None)
            try:
                self.log.warning(f"[NUIBridge] position-readiness request rejected locally: {exc}")
            except Exception:
                pass
            return False

    def _on_position_readiness_envelope(self, envelope) -> bool:
        """Consume one exact terminal without ever raising into MessageBus.publish."""
        try:
            received_at_ns = self.clock.timestamp_ns()
        except Exception:
            received_at_ns = None

        # Durable post-commit verification is correlated before every other
        # readiness lane and can only call the database-owned finalizer.
        try:
            verification_pending = (
                NUIBridgeActor._correlate_identity_repair_verification_envelope(
                    self,
                    envelope,
                )
            )
            if verification_pending is not None:
                request = envelope.request
                consumed = self._identity_repair_verification_pending.pop(
                    request.request_id,
                    None,
                )
                if consumed is not verification_pending:
                    return False
                return NUIBridgeActor._finalize_identity_repair_verification_envelope(
                    self,
                    envelope,
                    verification_pending,
                    received_at_ns,
                )
        except Exception:
            return False

        # Command proof correlation is deliberately first and isolated from the
        # passive Task-15 registry: a command terminal can never create a passive
        # observation or a passive evidence watermark.
        try:
            command_pending = NUIBridgeActor._correlate_identity_repair_command_envelope(self, envelope)
            if command_pending is not None:
                request = envelope.request
                consumed = self._identity_repair_command_pending.pop(request.request_id, None)
                if consumed is not command_pending:
                    return False
                evidence = NUIBridgeActor._build_position_readiness_evidence(
                    self, envelope=envelope, request=request,
                    pending=command_pending.readiness_pending, received_at_ns=received_at_ns,
                    expected_position_mode=command_pending.candidate_mode,
                )
                if evidence is None or evidence.position_mode != command_pending.candidate_mode:
                    return False
                if command_pending.command_id in self._identity_repair_command_proofs:
                    return False
                if len(self._identity_repair_command_proofs) >= NUIBridgeActor._position_readiness_state_limit(self):
                    return False
                self._identity_repair_command_proofs[command_pending.command_id] = _IdentityRepairCommandProof(
                    pending=command_pending, evidence=evidence,
                )
                return True
        except Exception:
            return False

        try:
            correlated = NUIBridgeActor._correlate_position_readiness_envelope(self, envelope)
        except Exception:
            return False
        if correlated is None:
            return False
        request, pending = correlated

        consumed = self._position_readiness_pending.pop(request.request_id, None)
        if consumed is not pending:
            return False

        try:
            evidence = NUIBridgeActor._build_position_readiness_evidence(
                self,
                envelope=envelope,
                request=request,
                pending=pending,
                received_at_ns=received_at_ns,
            )
            if evidence is None:
                return False

            evidence_key = pending.evidence_key(evidence.position_mode)
            previous = self._position_readiness_evidence.get(evidence_key)
            if previous is not None:
                if type(previous) is not _PositionReadinessEvidence:
                    return False
                if (
                    evidence.request_generation < previous.request_generation
                    or evidence.mode_source_generation < previous.mode_source_generation
                    or (
                        evidence.request_generation == previous.request_generation
                        and evidence.mode_source_generation == previous.mode_source_generation
                    )
                ):
                    return False
            elif len(self._position_readiness_evidence) >= NUIBridgeActor._position_readiness_state_limit(
                self,
            ):
                try:
                    self.log.warning(
                        "[NUIBridge] position-readiness accepted-state capacity reached; "
                        "terminal consumed without evidence",
                    )
                except Exception:
                    pass
                return False

            self._position_readiness_evidence[evidence_key] = evidence
            try:
                NUIBridgeActor._schedule_position_readiness_observation(self, evidence)
            except Exception:
                NUIBridgeActor._note_identity_repair_observation_skip(
                    self,
                    "observation_failed",
                )
            return True
        except Exception as exc:
            try:
                self.log.warning(f"[NUIBridge] position-readiness terminal rejected: {exc}")
            except Exception:
                pass
            return False

    def _correlate_position_readiness_envelope(
        self,
        envelope,
    ) -> tuple[PositionReadinessRequest, _PositionReadinessPending] | None:
        """Return exact correlation without consuming pending state."""
        if not _POSITION_READINESS_AVAILABLE or type(envelope) is not PositionReadinessEnvelope:
            return None
        request = envelope.request
        if type(request) is not PositionReadinessRequest:
            return None
        if (
            type(envelope.contract_version) is not int
            or envelope.contract_version != 1
            or type(request.contract_version) is not int
            or request.contract_version != 1
            or type(request.request_id) is not str
            or not request.request_id
            or type(request.client_id) is not ClientId
            or type(request.account_id) is not AccountId
            or type(request.instrument_id) is not InstrumentId
        ):
            return None

        pending = self._position_readiness_pending.get(request.request_id)
        if type(pending) is not _PositionReadinessPending:
            return None
        if (
            request.request_id != pending.request_id
            or request.client_id != pending.client_id
            or request.account_id != pending.account_id
            or request.instrument_id != pending.instrument_id
        ):
            return None
        return request, pending

    def _correlate_identity_repair_command_envelope(self, envelope):
        """Return exact command correlation without consuming its reservation."""
        if not _POSITION_READINESS_AVAILABLE or type(envelope) is not PositionReadinessEnvelope:
            return None
        request = getattr(envelope, "request", None)
        if (
            type(request) is not PositionReadinessRequest
            or type(envelope.contract_version) is not int or envelope.contract_version != 1
            or type(request.contract_version) is not int or request.contract_version != 1
            or type(request.request_id) is not str or not request.request_id
            or type(request.client_id) is not ClientId
            or type(request.account_id) is not AccountId
            or type(request.instrument_id) is not InstrumentId
        ):
            return None
        registry = getattr(self, "_identity_repair_command_pending", None)
        if type(registry) is not dict:
            return None
        pending = registry.get(request.request_id)
        if type(pending) is not _IdentityRepairCommandPending:
            return None
        readiness = pending.readiness_pending
        if (
            request.request_id != readiness.request_id or request.client_id != readiness.client_id
            or request.account_id != readiness.account_id or request.instrument_id != readiness.instrument_id
        ):
            return None
        return pending

    def _correlate_identity_repair_verification_envelope(self, envelope):
        """Return exact verification correlation without consuming its lease."""
        if not _POSITION_READINESS_AVAILABLE or type(envelope) is not PositionReadinessEnvelope:
            return None
        request = getattr(envelope, "request", None)
        if (
            type(request) is not PositionReadinessRequest
            or type(envelope.contract_version) is not int
            or envelope.contract_version != 1
            or type(request.contract_version) is not int
            or request.contract_version != 1
            or type(request.request_id) is not str
            or not request.request_id
            or type(request.client_id) is not ClientId
            or type(request.account_id) is not AccountId
            or type(request.instrument_id) is not InstrumentId
        ):
            return None
        registry = getattr(self, "_identity_repair_verification_pending", None)
        if type(registry) is not dict:
            return None
        pending = registry.get(request.request_id)
        if type(pending) is not _IdentityRepairVerificationPending:
            return None
        readiness = pending.readiness_pending
        if (
            request.request_id != readiness.request_id
            or request.client_id != readiness.client_id
            or request.account_id != readiness.account_id
            or request.instrument_id != readiness.instrument_id
        ):
            return None
        return pending

    def _finalize_identity_repair_verification_envelope(
        self,
        envelope,
        pending: _IdentityRepairVerificationPending,
        received_at_ns: object,
    ) -> bool:
        """Classify one exact Core terminal and call only its durable finalizer."""
        try:
            if (
                type(pending) is not _IdentityRepairVerificationPending
                or type(envelope) is not PositionReadinessEnvelope
                or not NUIBridgeActor._is_nonnegative_readiness_int(received_at_ns)
                or received_at_ns > pending.readiness_pending.deadline_ns
                or pending.lease_expires_ts <= time.time()
            ):
                return False
            request = envelope.request
            freshness_ns = max(
                1,
                min(
                    int(
                        getattr(
                            self.config,
                            "position_readiness_freshness_secs",
                            5,
                        )
                        or 5,
                    ),
                    60,
                ),
            ) * 1_000_000_000
            outcome_value = (
                envelope.outcome.value
                if type(envelope.outcome) is PositionReadinessOutcome
                else "MALFORMED"
            )
            health_value = (
                envelope.health.value
                if type(envelope.health) is PositionReadinessHealth
                else "MALFORMED"
            )
            reported_position_mode = (
                envelope.position_mode.strip().upper()
                if type(envelope.position_mode) is str
                and envelope.position_mode.strip()
                else "MALFORMED"
            )
            provenance = []
            if type(envelope.report_provenance) is tuple:
                provenance = [
                    value.value
                    if type(value) is PositionReportProvenance
                    else "MALFORMED"
                    for value in envelope.report_provenance
                ]

            same_side_ids: list[str] = []
            raw_reports: list[dict[str, object]] = []
            structurally_valid = (
                NUIBridgeActor._is_positive_readiness_int(request.generation)
                and NUIBridgeActor._is_positive_readiness_int(
                    envelope.mode_source_generation,
                )
                and NUIBridgeActor._is_nonnegative_readiness_int(
                    envelope.mode_source_timestamp_ns,
                )
                and NUIBridgeActor._is_nonnegative_readiness_int(
                    envelope.completed_at_ns,
                )
                and envelope.mode_source_timestamp_ns <= envelope.completed_at_ns
                and pending.readiness_pending.requested_at_ns <= envelope.completed_at_ns
                and envelope.completed_at_ns <= received_at_ns
                and received_at_ns - envelope.completed_at_ns <= freshness_ns
                and received_at_ns - envelope.mode_source_timestamp_ns
                <= freshness_ns
                and type(envelope.position_mode) is str
                and envelope.position_mode.strip().upper() == pending.position_mode
                and envelope.outcome is PositionReadinessOutcome.COMPLETE
                and envelope.health is PositionReadinessHealth.HEALTHY
                and type(envelope.raw_reports) is tuple
                and type(envelope.report_provenance) is tuple
                and bool(envelope.raw_reports)
                and len(envelope.raw_reports) == len(envelope.report_provenance)
                and all(
                    item is PositionReportProvenance.NATIVE
                    for item in envelope.report_provenance
                )
                and envelope.is_native_identity_proof
            )
            if structurally_valid:
                seen_ids: set[PositionId] = set()
                for report in envelope.raw_reports:
                    if (
                        type(report) is not PositionStatusReport
                        or type(report.account_id) is not AccountId
                        or report.account_id != pending.readiness_pending.account_id
                        or type(report.instrument_id) is not InstrumentId
                        or report.instrument_id != pending.readiness_pending.instrument_id
                        or type(report.venue_position_id) is not PositionId
                        or report.venue_position_id in seen_ids
                        or type(report.position_side) is not PositionSide
                        or report.position_side
                        not in (PositionSide.LONG, PositionSide.SHORT)
                        or type(report.quantity) is not Quantity
                        or report.quantity.as_decimal() <= Decimal(0)
                        or not NUIBridgeActor._is_nonnegative_readiness_int(report.ts_last)
                        or not NUIBridgeActor._is_nonnegative_readiness_int(report.ts_init)
                        or envelope.mode_source_timestamp_ns > report.ts_last
                        or report.ts_last > report.ts_init
                        or report.ts_init > envelope.completed_at_ns
                        or received_at_ns - report.ts_last > freshness_ns
                    ):
                        structurally_valid = False
                        same_side_ids = []
                        raw_reports = []
                        break
                    seen_ids.add(report.venue_position_id)
                    raw_reports.append(
                        {
                            "account_id": str(report.account_id),
                            "instrument_id": str(report.instrument_id),
                            "position_side": report.position_side.name,
                            "quantity": str(report.quantity),
                            "venue_position_id": str(report.venue_position_id),
                            "ts_last": report.ts_last,
                            "ts_init": report.ts_init,
                        },
                    )
                    if report.position_side.name == pending.position_side:
                        same_side_ids.append(str(report.venue_position_id))

            committed_position_id = pending.readiness_pending.cache_position_id
            if structurally_valid and len(same_side_ids) == 1:
                if same_side_ids[0] == committed_position_id:
                    verification_outcome = "verified"
                elif any(
                    report["venue_position_id"] == committed_position_id
                    for report in raw_reports
                ):
                    verification_outcome = "unproven"
                else:
                    verification_outcome = "failed"
                error_detail = (
                    "committed_identity_present_on_opposite_side"
                    if verification_outcome == "unproven"
                    else ""
                )
            else:
                verification_outcome = "unproven"
                error_detail = "identity_repair_verification_unproven"

            sole_same_side = next(
                (
                    report
                    for report in raw_reports
                    if report["position_side"] == pending.position_side
                ),
                None,
            ) if len(same_side_ids) == 1 else None

            receipt = {
                "request_id": request.request_id,
                "client_id": str(request.client_id),
                "account_id": str(request.account_id),
                "instrument_id": str(request.instrument_id),
                "manager_strategy_id": pending.readiness_pending.manager_strategy_id,
                "nt_strategy_id": pending.readiness_pending.nt_strategy_id,
                "venue": pending.readiness_pending.venue,
                "opening_order_id": pending.readiness_pending.opening_client_order_id,
                "position_mode": pending.position_mode,
                "reported_position_mode": reported_position_mode,
                "outcome": outcome_value,
                "health": health_value,
                "provenance": provenance,
                "raw_reports": raw_reports,
                "same_side_report_ids": same_side_ids,
                "committed_position_id": committed_position_id,
                "reported_position_id": (
                    sole_same_side["venue_position_id"]
                    if sole_same_side is not None
                    else ""
                ),
                "position_side": pending.position_side,
                "quantity": (
                    sole_same_side["quantity"]
                    if sole_same_side is not None
                    else ""
                ),
                "request_generation": request.generation,
                "mode_source_generation": envelope.mode_source_generation,
                "mode_source_timestamp_ns": envelope.mode_source_timestamp_ns,
                "report_observed_at_ns": (
                    sole_same_side["ts_last"]
                    if sole_same_side is not None
                    else None
                ),
                "completed_at_ns": envelope.completed_at_ns,
                "received_at_ns": received_at_ns,
                "requested_at_ns": pending.readiness_pending.requested_at_ns,
                "deadline_ns": pending.readiness_pending.deadline_ns,
                "freshness_ns": freshness_ns,
            }
            transport = getattr(self, "_identity_repair_executor_transport", None)
            if transport is None or not getattr(transport, "enabled", False):
                return False
            result = transport.finalize_verification(
                command_id=pending.command_id,
                lease_id=pending.lease_id,
                verification_attempt=pending.verification_attempt,
                outcome=verification_outcome,
                readiness_receipt=receipt,
                error_detail=error_detail,
            )
            if type(result) is not dict:
                return False
            expected_state = {
                "verified": {"verified"},
                "failed": {"failed"},
                "unproven": {"pending", "manual_review_required"},
            }[verification_outcome]
            expected_lifecycle = {
                "verified": {"operator_repaired", "auto_repaired"},
                "failed": {"verification_failed"},
                "unproven": {"pending_verification"},
            }[verification_outcome]
            return (
                set(result)
                == {
                    "command_id",
                    "repair_id",
                    "candidate_version",
                    "verification_state",
                    "verification_attempts",
                    "lifecycle_state",
                }
                and result["command_id"] == pending.command_id
                and result["repair_id"] == pending.repair_id
                and result["candidate_version"] == pending.candidate_version
                and result["verification_attempts"] == pending.verification_attempt
                and result["verification_state"] in expected_state
                and result["lifecycle_state"] in expected_lifecycle
            )
        except Exception:
            return False

    def _build_position_readiness_evidence(
        self,
        *,
        envelope: PositionReadinessEnvelope,
        request: PositionReadinessRequest,
        pending: _PositionReadinessPending,
        received_at_ns: object,
        expected_position_mode: str = "HEDGING",
    ) -> _PositionReadinessEvidence | None:
        """Validate all semantic evidence after exact terminal correlation."""
        request_generation = request.generation
        mode_generation = envelope.mode_source_generation
        completed_at_ns = envelope.completed_at_ns
        mode_timestamp_ns = envelope.mode_source_timestamp_ns
        if (
            not NUIBridgeActor._is_positive_readiness_int(request_generation)
            or not NUIBridgeActor._is_positive_readiness_int(mode_generation)
            or not NUIBridgeActor._is_nonnegative_readiness_int(received_at_ns)
            or not NUIBridgeActor._is_nonnegative_readiness_int(completed_at_ns)
            or not NUIBridgeActor._is_nonnegative_readiness_int(mode_timestamp_ns)
        ):
            return None

        freshness_secs = max(
            1,
            min(
                int(getattr(self.config, "position_readiness_freshness_secs", 5) or 5),
                60,
            ),
        )
        freshness_ns = freshness_secs * 1_000_000_000
        if (
            completed_at_ns < pending.requested_at_ns
            or mode_timestamp_ns > completed_at_ns
            or completed_at_ns > received_at_ns
            or received_at_ns > pending.deadline_ns
            or received_at_ns - completed_at_ns > freshness_ns
            or received_at_ns - mode_timestamp_ns > freshness_ns
        ):
            return None
        if (
            envelope.outcome is not PositionReadinessOutcome.COMPLETE
            or envelope.health is not PositionReadinessHealth.HEALTHY
            or type(envelope.position_mode) is not str
            or envelope.position_mode.strip().upper() != expected_position_mode
            or type(envelope.raw_reports) is not tuple
            or type(envelope.report_provenance) is not tuple
            or not envelope.raw_reports
            or len(envelope.raw_reports) != len(envelope.report_provenance)
            or any(
                provenance is not PositionReportProvenance.NATIVE
                for provenance in envelope.report_provenance
            )
        ):
            return None

        report = NUIBridgeActor._validate_position_readiness_reports(
            self,
            envelope.raw_reports,
            pending=pending,
            mode_timestamp_ns=mode_timestamp_ns,
            completed_at_ns=completed_at_ns,
            received_at_ns=received_at_ns,
            freshness_ns=freshness_ns,
        )
        if report is None or not envelope.is_native_identity_proof:
            return None

        position_mode = envelope.position_mode.strip().upper()
        reported_entry_price = None
        try:
            parsed_entry = Decimal(str(report.avg_px_open))
            if parsed_entry.is_finite() and parsed_entry > 0:
                reported_entry_price = str(parsed_entry)
        except (InvalidOperation, TypeError, ValueError):
            pass
        return _PositionReadinessEvidence(
            pending=pending,
            request_generation=request_generation,
            mode_source_generation=mode_generation,
            mode_source_timestamp_ns=mode_timestamp_ns,
            completed_at_ns=completed_at_ns,
            received_at_ns=received_at_ns,
            position_mode=position_mode,
            report_observed_at_ns=report.ts_last,
            reported_position_id=str(report.venue_position_id),
            position_side=report.position_side.name,
            quantity=str(report.quantity),
            reported_entry_price=reported_entry_price,
            outcome=envelope.outcome.value,
            health=envelope.health.value,
            provenance=tuple(value.value for value in envelope.report_provenance),
            freshness_ns=freshness_ns,
        )

    def _validate_position_readiness_reports(
        self,
        reports: tuple[PositionStatusReport, ...],
        *,
        pending: _PositionReadinessPending,
        mode_timestamp_ns: int,
        completed_at_ns: int,
        received_at_ns: int,
        freshness_ns: int,
    ) -> PositionStatusReport | None:
        """Validate every native sibling and return the sole target report."""
        reported_position_ids: set[PositionId] = set()
        reported_sides: set[PositionSide] = set()
        matching_reports: list[PositionStatusReport] = []
        for report in reports:
            if (
                type(report) is not PositionStatusReport
                or type(report.account_id) is not AccountId
                or report.account_id != pending.account_id
                or type(report.instrument_id) is not InstrumentId
                or report.instrument_id != pending.instrument_id
                or type(report.venue_position_id) is not PositionId
                or type(report.position_side) is not PositionSide
                or report.position_side not in (PositionSide.LONG, PositionSide.SHORT)
                or type(report.quantity) is not Quantity
                or report.quantity.as_decimal() <= Decimal(0)
                or not NUIBridgeActor._is_nonnegative_readiness_int(report.ts_last)
                or not NUIBridgeActor._is_nonnegative_readiness_int(report.ts_init)
                or mode_timestamp_ns > report.ts_last
                or report.ts_last > report.ts_init
                or report.ts_init > completed_at_ns
                or received_at_ns - report.ts_last > freshness_ns
                or received_at_ns - report.ts_init > freshness_ns
                or report.venue_position_id in reported_position_ids
                or report.position_side in reported_sides
            ):
                return None
            reported_position_ids.add(report.venue_position_id)
            reported_sides.add(report.position_side)
            if str(report.venue_position_id) == pending.cache_position_id:
                matching_reports.append(report)
        return matching_reports[0] if len(matching_reports) == 1 else None

    def _note_identity_repair_observation_skip(self, reason: str) -> None:
        """Emit at most one passive-observation diagnostic per fixed reason."""
        lock = getattr(self, "_identity_repair_observation_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._identity_repair_observation_lock = lock
        with lock:
            warnings = getattr(self, "_identity_repair_observation_warnings", None)
            if type(warnings) is not set:
                warnings = set()
                self._identity_repair_observation_warnings = warnings
            if reason in warnings or len(warnings) >= 16:
                return
            warnings.add(reason)
        try:
            self.log.warning(
                "[NUIBridge] passive identity-repair observation skipped: " + reason,
            )
        except Exception:
            pass

    def _schedule_position_readiness_observation(
        self,
        evidence: _PositionReadinessEvidence,
    ) -> bool:
        """Capture cache ownership now, then defer bounded database work."""
        seed = NUIBridgeActor._prepare_position_readiness_observation(self, evidence)
        if seed is None:
            return False
        lock = getattr(self, "_identity_repair_observation_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._identity_repair_observation_lock = lock
        lifecycle_lock = getattr(self, "_identity_repair_observation_lifecycle_lock", None)
        if lifecycle_lock is None:
            lifecycle_lock = threading.Lock()
            self._identity_repair_observation_lifecycle_lock = lifecycle_lock
        with lock:
            if getattr(self, "_identity_repair_observation_stopping", False):
                return False
            if getattr(self, "_identity_repair_observation_inflight", False):
                NUIBridgeActor._note_identity_repair_observation_skip(
                    self,
                    "observation_inflight",
                )
                return False
            self._identity_repair_observation_inflight = True

        def run() -> None:
            try:
                with lifecycle_lock:
                    with lock:
                        stopping = getattr(
                            self,
                            "_identity_repair_observation_stopping",
                            False,
                        )
                    if not stopping:
                        NUIBridgeActor._persist_position_readiness_observation(self, seed)
            finally:
                with lock:
                    self._identity_repair_observation_inflight = False

        try:
            threading.Thread(
                target=run,
                name="nui-identity-observation",
                daemon=True,
            ).start()
            return True
        except Exception:
            with lock:
                self._identity_repair_observation_inflight = False
            return False

    def _prepare_position_readiness_observation(
        self,
        evidence: _PositionReadinessEvidence,
    ) -> _PositionReadinessObservationSeed | None:
        """Capture and validate the exact cache owner on the actor thread."""

        def skip(reason: str) -> None:
            NUIBridgeActor._note_identity_repair_observation_skip(self, reason)
            return None

        try:
            if type(evidence) is not _PositionReadinessEvidence:
                return skip("invalid_evidence")
            pending = evidence.pending
            if type(pending) is not _PositionReadinessPending:
                return skip("invalid_evidence")
            position_id = PositionId(pending.cache_position_id)
            opening_order_id = ClientOrderId(pending.opening_client_order_id)
            position = self.cache.position(position_id)
            opening_order = self.cache.order(opening_order_id)
            cached_client_id = self.cache.client_id(opening_order_id)
            if position is None or opening_order is None:
                return skip("cache_owner_missing")
            if (
                type(position.id) is not PositionId
                or position.id != position_id
                or type(position.account_id) is not AccountId
                or position.account_id != pending.account_id
                or type(position.instrument_id) is not InstrumentId
                or position.instrument_id != pending.instrument_id
                or type(position.opening_order_id) is not ClientOrderId
                or position.opening_order_id != opening_order_id
                or type(opening_order.client_order_id) is not ClientOrderId
                or opening_order.client_order_id != opening_order_id
                or type(opening_order.instrument_id) is not InstrumentId
                or opening_order.instrument_id != pending.instrument_id
                or type(opening_order.strategy_id) is not StrategyId
                or str(opening_order.strategy_id) != pending.nt_strategy_id
                or type(cached_client_id) is not ClientId
                or cached_client_id != pending.client_id
                or _extract_nt_client_order_tag(opening_order_id) != pending.order_id_tag
                or str(pending.instrument_id.venue) != pending.venue
            ):
                return skip("cache_owner_changed")
            if (
                type(position.side) is not PositionSide
                or position.side not in (PositionSide.LONG, PositionSide.SHORT)
                or type(position.quantity) is not Quantity
                or position.side.name != evidence.position_side
            ):
                return skip("cache_position_invalid")

            cache_quantity = Decimal(str(position.quantity))
            cache_entry_price = Decimal(str(position.avg_px_open))
            reported_entry_price = Decimal(str(evidence.reported_entry_price))
            reported_quantity = Decimal(evidence.quantity)
            if any(
                not value.is_finite() or value <= 0
                for value in (
                    cache_quantity,
                    cache_entry_price,
                    reported_entry_price,
                    reported_quantity,
                )
            ):
                return skip("position_economics_invalid")
            return _PositionReadinessObservationSeed(
                evidence=evidence,
                cache_direction=position.side.name,
                cache_quantity=str(cache_quantity),
                cache_entry_price=str(cache_entry_price),
            )
        except Exception:
            return skip("cache_snapshot_failed")

    def _persist_position_readiness_observation(
        self,
        seed: _PositionReadinessObservationSeed,
    ) -> bool:
        """Best-effort Task-14 persistence after exact Task-0 acceptance.

        This path only re-reads cache/journal ownership and records passive
        evidence through the database-owned observation function.  It never
        mutates the journal identity, cache, reconciliation, or command state.
        """

        def skip(reason: str) -> bool:
            NUIBridgeActor._note_identity_repair_observation_skip(self, reason)
            return False

        try:
            if type(seed) is not _PositionReadinessObservationSeed:
                return skip("invalid_evidence")
            evidence = seed.evidence
            if type(evidence) is not _PositionReadinessEvidence:
                return skip("invalid_evidence")
            pending = evidence.pending
            if type(pending) is not _PositionReadinessPending:
                return skip("invalid_evidence")
            dsn = str(getattr(self.config, "pg_dsn", "") or "").strip()
            if not dsn:
                read_dsn = _import_read_dsn()
                dsn = str(read_dsn() if read_dsn else "").strip()
            if not dsn:
                return skip("dsn_unavailable")

            observation_sdk = _import_identity_repair_observation_sdk()
            if observation_sdk is None:
                return skip("sdk_unavailable")
            request_type, record_observation = observation_sdk
            reported_entry_price = Decimal(str(evidence.reported_entry_price))

            rows = _read_identity_repair_journal_rows(
                dsn,
                (
                    pending.manager_strategy_id,
                    pending.nt_strategy_id,
                    pending.venue,
                    str(pending.account_id),
                    evidence.position_mode,
                    str(pending.instrument_id),
                    pending.opening_client_order_id,
                ),
            )
            if type(rows) is not list or len(rows) != 1:
                return skip("journal_scope_ambiguous")

            (
                journal_trade_id,
                journal_position_id,
                journal_mode,
                journal_mode_source,
                journal_opening_order_id,
                journal_venue_order_id,
                journal_direction,
                journal_quantity,
                journal_entry_price,
                journal_identity_revision,
            ) = rows[0]
            if (
                type(journal_trade_id) is not int
                or journal_trade_id <= 0
                or type(journal_identity_revision) is not int
                or journal_identity_revision <= 0
                or type(journal_position_id) is not str
                or not journal_position_id.strip()
                or journal_position_id == pending.cache_position_id
                or str(journal_mode or "").strip().upper() != evidence.position_mode
                or journal_mode_source != "runner_config"
                or journal_opening_order_id != pending.opening_client_order_id
                or str(journal_direction or "").strip().upper() not in {"LONG", "SHORT"}
                or str(journal_direction).strip().upper() != seed.cache_direction
            ):
                return skip("journal_identity_invalid")
            journal_quantity_decimal = Decimal(str(journal_quantity))
            journal_entry_decimal = Decimal(str(journal_entry_price))
            if any(
                not value.is_finite() or value <= 0
                for value in (journal_quantity_decimal, journal_entry_decimal)
            ):
                return skip("journal_economics_invalid")

            request = request_type(
                manager_strategy_id=pending.manager_strategy_id,
                nt_strategy_id=pending.nt_strategy_id,
                venue=pending.venue,
                account_id=str(pending.account_id),
                position_mode=evidence.position_mode,
                readiness_client_id=str(pending.client_id),
                cache_position_id=pending.cache_position_id,
                cache_opening_client_order_id=pending.opening_client_order_id,
                reported_position_id=evidence.reported_position_id,
                cache_instrument_id=str(pending.instrument_id),
                cache_direction=seed.cache_direction,
                cache_quantity=seed.cache_quantity,
                reported_quantity=evidence.quantity,
                reported_position_side=evidence.position_side,
                cache_entry_price=seed.cache_entry_price,
                reported_entry_price=str(reported_entry_price),
                outcome=evidence.outcome,
                health=evidence.health,
                provenance=evidence.provenance,
                request_id=pending.request_id,
                request_generation=evidence.request_generation,
                mode_source_generation=evidence.mode_source_generation,
                mode_source_timestamp_ns=evidence.mode_source_timestamp_ns,
                requested_at_ns=pending.requested_at_ns,
                reported_observed_at_ns=evidence.report_observed_at_ns,
                completed_at_ns=evidence.completed_at_ns,
                readiness_evidence_received_at_ns=evidence.received_at_ns,
                deadline_ns=pending.deadline_ns,
                freshness_ns=evidence.freshness_ns,
                journal_trade_id=journal_trade_id,
                journal_cache_position_id=journal_position_id,
                journal_declared_position_mode=str(journal_mode),
                journal_position_mode_source=journal_mode_source,
                journal_opening_client_order_id=journal_opening_order_id,
                journal_opening_venue_order_id=(
                    None if journal_venue_order_id is None else str(journal_venue_order_id)
                ),
                journal_direction=str(journal_direction).upper(),
                journal_quantity=str(journal_quantity_decimal),
                journal_entry_price=str(journal_entry_decimal),
                journal_identity_revision=journal_identity_revision,
            )
            result = _persist_identity_repair_observation_transaction(
                dsn,
                request,
                record_observation,
            )
            if (
                type(result) is not dict
                or type(result.get("repair_id")) is not int
                or result["repair_id"] <= 0
            ):
                return skip("database_result_invalid")
            return True
        except Exception:
            return skip("observation_failed")

    def _on_position_event(self, event) -> None:
        """Handle PositionOpened/Changed/Closed/Adjusted events.

        AL-P1-POS-002: PositionChanged refreshes non-authoritative live fields.
        AL-P1-POS-003: Uses position_id as key (works for HEDGING + NETTING).
        AL-P1-POSADJ-001: PositionAdjusted(FUNDING) → funding_adjustments table.

        Note: PositionAdjusted inherits Event not PositionEvent, but NT core
        publishes it on the same events.position.{strategy_id} topic (verified
        in execution/engine.pyx:869), so our wildcard subscription catches it.
        """
        # AL-P1-SAFE-008: shared-account echo guard. Every strategy process sees
        # account-wide userDataStream position events; foreign fills arrive here
        # as EXTERNAL position events. Suppress all side effects for those echoes
        # (Telegram trade notifications, funding writes, command projection), while
        # still allowing owned/claimed positions to fall through.
        _sid = getattr(event, "strategy_id", None)
        try:
            _is_external = _sid is not None and _sid.is_external()
        except Exception:
            return
        if _is_external:
            NUIBridgeActor._request_position_readiness_for_external_event(self, event)
            self._note_external_position_echo(event)
            return
        # RECON-ADOPT 2026-04-25: capture only owned NT StrategyIds. External
        # mismatch evidence must not update the bridge's ownership fallback.
        self._capture_nt_strategy_id(event)
        opening_order_id = getattr(event, "opening_order_id", None)
        if opening_order_id is not None and NUIBridgeActor._skip_foreign_tagged_event(
            self,
            client_order_id=opening_order_id,
            source=type(event).__name__,
        ):
            self._note_external_position_echo(event)
            return

        # AL-P1-POSADJ-001: PositionAdjusted (funding/commission) — separate path
        if isinstance(event, PositionAdjusted):
            adj_type = int(event.adjustment_type)  # 1=COMMISSION, 2=FUNDING
            pnl_change = float(event.pnl_change.as_double()) if event.pnl_change else 0.0
            accounting_mode = _resolve_strategy_accounting_mode()
            position_side = (
                _native_position_side(event.position_id)
                if accounting_mode != "off"
                else None
            )
            if accounting_mode != "off" and position_side is None:
                try:
                    self.log.warning(
                        "[NUIBridge] PositionAdjusted lacks exact native side; "
                        "funding attribution remains diagnostic | position_id=%s",
                        event.position_id,
                    )
                except Exception:
                    pass
            adjustment_row = {
                "position_id": str(event.position_id),
                "strategy_id": str(event.strategy_id),
                "instrument_id": str(event.instrument_id),
                "adjustment_type": adj_type,
                "pnl_change": pnl_change,
                "ts_event": event.ts_event,
                "ts_init": event.ts_init,
            }
            notification = {
                "strategy_id": str(event.strategy_id),
                "position_id": str(event.position_id),
                "adjustment_type": "FUNDING" if adj_type == 2 else "COMMISSION",
                "pnl_change": str(pnl_change),
            }
            if accounting_mode != "off":
                adjustment_row["position_side"] = position_side
                notification["position_side"] = position_side
            # In non-off modes, protected merge makes ACCOUNT_UPDATE exact-leg
            # evidence and PositionAdjusted PnL corroboration converge on one
            # natural-key row regardless of arrival order. Off mode preserves
            # the legacy direct insert; commissions remain unchanged.
            if accounting_mode == "off" or adj_type != 2:
                self._insert_funding_adjustment(adjustment_row)
            else:
                try:
                    self._record_strategy_funding_adjustment(event=event)
                except Exception as exc:
                    try:
                        self.log.warning(
                            "[NUIBridge] Phase 3 funding adjustment failed open: %s",
                            exc,
                        )
                    except Exception:
                        pass
            self._pg_notify("POSITION_ADJUSTED", notification)
            return

        if isinstance(event, PositionOpened):
            # NOTE: str() on an NT-core enum yields its integer value
            # (PositionSide.SHORT -> '3', OrderSide.SELL -> '2'), NEVER the word.
            # Use .name. (recon_health.direction_of documents this exact trap.)
            _norm = _import_normalize_symbol()
            _iid = str(event.instrument_id)
            try:
                _sym = _norm(_iid) if _norm is not None else _iid
            except Exception:
                _sym = _iid  # never let symbol normalization crash the position handler
            _avg_px = event.avg_px_open
            self._pg_notify("TRADE_ENTRY", {
                # Canonical, display-resolvable id (matches strategies.id →
                # resolve_name). event.strategy_id is the NT-core StrategyId
                # form (e.g. "ElliotV5HO_NT-000") which does NOT match the
                # strategies registry and renders as a raw id on Telegram.
                "strategy_id": self._strategy_id,
                "sym": _sym,                       # normalized symbol (consumer contract)
                "instrument_id": _iid,             # kept for back-compat
                "position_id": str(event.position_id),
                "direction": "short" if getattr(event.side, "name", "") == "SHORT" else "long",
                "side": getattr(event.entry, "name", str(event.entry)),  # BUY/SELL, not '1'/'2'
                "quantity": str(event.quantity),
                "price": str(_avg_px if _avg_px else event.last_px),  # avg_px_open is a double; fall back on 0.0 too
                "last_px": str(event.last_px),
                "avg_px_open": str(_avg_px),
            })
            # AL-P1-DATA-001/002: subscribe to supported live data for this instrument
            self._subscribe_instrument_data(event.instrument_id)

        elif isinstance(event, PositionChanged):
            # PositionChanged is NT cache state, not venue truth. Keep it to
            # non-authoritative fields and request native reconciliation.
            self._update_live_trade_position(event)
            self._request_native_execution_reconciliation(force=False, reason="position_changed")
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
            # AL-P2-POS-001: extract position detail fields at close time.
            # Returns the row's effective close `reason` (or None on a no-op
            # update) so the single TRADE_EXIT message can carry it — the
            # detail the retired PG-trigger path used to supply.
            _close_reason = self._update_live_trade_close_fields(event)
            try:
                self._insert_core_closed_position_ledger(self._core_closed_position_row(event))
                self._pg_conn.commit() if hasattr(self._pg_conn, "commit") else None
            except Exception as exc:
                self.log.warning(f"[NUIBridge] core closed-position ledger write failed: {exc}")
            # Phase 15 M-CL3 3e: the POSITION path is the completion authority for
            # force_exit. A closed target position completes any force_exit command
            # all of whose target_position_ids are now flat (the just-closed pid is
            # treated as flat by virtue of THIS event). Projection-owned, restart-
            # safe, never raises. A command whose targets never all flatten is swept
            # by the 3f processing-age reaper backstop, not here.
            if self._command_projection is not None:
                instrument_obj = getattr(event, "instrument_id", None)
                instrument_id = str(instrument_obj or "").strip()
                venue_obj = getattr(instrument_obj, "venue", None)
                venue = str(
                    getattr(venue_obj, "value", None) or venue_obj or "",
                ).strip().upper()
                if not venue and "." in instrument_id:
                    venue = instrument_id.rsplit(".", 1)[-1].strip().upper()
                self._command_projection.project_position_event(
                    nt_position_id=str(event.position_id),
                    event_type="PositionClosed",
                    ts=(event.ts_event / 1e9 if getattr(event, "ts_event", None) is not None else None),
                    manager_strategy_id=str(getattr(self, "_strategy_id", "") or ""),
                    nt_strategy_id=str(getattr(event, "strategy_id", "") or ""),
                    venue=venue,
                    account_id=str(getattr(event, "account_id", "") or ""),
                    position_mode=str(getattr(self.config, "oms_type", "") or ""),
                    instrument_id=instrument_id,
                    opening_order_id=str(getattr(event, "opening_order_id", "") or ""),
                )
            # Enrich the single TRADE_EXIT message with the display fields the
            # retired PG trigger used to supply, derived deterministically from
            # the event (no extra query, no cross-producer race):
            #   direction ← entry order side (BUY→long, SELL→short); event.side
            #     is FLAT post-close, so `entry` is the authoritative direction.
            #   entry/exit price ← avg_px_open / avg_px_close; non-positive →
            #     None so the formatter omits the line (never "Exit: 0").
            _entry_side = getattr(event.entry, "name", str(event.entry))
            _direction = "short" if _entry_side == "SELL" else "long"

            def _pos_px(v: object) -> float | None:
                # bool is an int subclass: float(True)==1.0 would render a
                # bogus price. Reject it (defence-in-depth; the NT-core double
                # fields are never bool, but this matches the formatter's
                # bool-is-int discipline).
                if isinstance(v, bool):
                    return None
                try:
                    f = float(v)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    return None
                return f if (f > 0 and math.isfinite(f)) else None

            self._pg_notify("TRADE_EXIT", {
                # Canonical, display-resolvable id (see TRADE_ENTRY note above).
                "strategy_id": self._strategy_id,
                "instrument_id": str(event.instrument_id),
                "position_id": str(event.position_id),
                "direction": _direction,
                "entry_price": _pos_px(event.avg_px_open),
                "exit_price": _pos_px(event.avg_px_close),
                # Only surface a *meaningful* reason (force_exit / stop / target);
                # the generic "Position closed" fallback is omitted so it doesn't
                # add a noise line to every exit (mirrors the old trigger, which
                # omitted empty reasons).
                "reason": _close_reason if _close_reason and _close_reason != "Position closed" else None,
                "realized_pnl": str(event.realized_pnl) if event.realized_pnl else None,
                "realized_return": event.realized_return,
                "duration_ns": event.duration_ns,
            })
            # AL-P1-DATA-001/002: unsubscribe if no other positions for this instrument
            self._maybe_unsubscribe_instrument_data(event.instrument_id)

    # ── Account Events ──────────────────────────────────────────────────

    def _record_account_funding_evidence(self, event) -> None:
        """Persist exact owned legs from a complete Binance FUNDING_FEE event."""
        if _resolve_strategy_accounting_mode() == "off":
            return
        if str(getattr(self.config, "account_type", "") or "").lower() != "futures":
            return
        info = getattr(event, "info", None)
        if not isinstance(info, dict):
            return
        update = info.get("binance_account_update")
        if not isinstance(update, dict):
            return
        if (
            update.get("event_type") != "ACCOUNT_UPDATE"
            or update.get("reason") != "FUNDING_FEE"
            or update.get("position_evidence_complete") is not True
        ):
            return
        transaction_time_ms = update.get("transaction_time_ms")
        funding_symbol = update.get("funding_symbol")
        positions = update.get("positions")
        if (
            type(transaction_time_ms) is not int
            or transaction_time_ms <= 0
            or not isinstance(funding_symbol, str)
            or not funding_symbol
            or not isinstance(positions, list)
            or not positions
        ):
            return
        funding_timestamp_ns = getattr(event, "ts_event", None)
        observed_at_ns = getattr(event, "ts_init", None)
        if (
            type(funding_timestamp_ns) is not int
            or type(observed_at_ns) is not int
            or funding_timestamp_ns != transaction_time_ms * 1_000_000
            or observed_at_ns <= 0
        ):
            return

        expected_leg_count = len(positions)
        matched_evidence: list[dict[str, Any]] = []
        for leg in positions:
            if not isinstance(leg, dict):
                continue
            instrument_id = str(leg.get("instrument_id") or "").strip()
            raw_symbol = str(leg.get("symbol") or "").strip()
            position_side = str(leg.get("position_side") or "").strip().upper()
            margin_type = str(leg.get("margin_type") or "").strip().upper()
            if (
                not instrument_id
                or raw_symbol != funding_symbol
                or position_side not in {"LONG", "SHORT"}
                or margin_type != "ISOLATED"
            ):
                continue
            signed_quantity = _exact_decimal(leg.get("position_amount"))
            if (
                signed_quantity is None
                or (position_side == "LONG" and signed_quantity <= 0)
                or (position_side == "SHORT" and signed_quantity >= 0)
            ):
                continue
            try:
                native_instrument_id = InstrumentId.from_str(instrument_id)
            except Exception:
                continue
            candidates = list(
                self.cache.positions_open(instrument_id=native_instrument_id),
            )
            matches: list[tuple[str, str]] = []
            for position in candidates:
                position_id = str(getattr(position, "id", "") or "").strip()
                strategy_id_obj = getattr(position, "strategy_id", None)
                strategy_id = str(strategy_id_obj or "").strip()
                is_external = getattr(strategy_id_obj, "is_external", None)
                quantity_method = getattr(position, "signed_decimal_qty", None)
                if (
                    not position_id
                    or not strategy_id
                    or not callable(is_external)
                    or is_external()
                    or str(getattr(position, "instrument_id", "") or "") != instrument_id
                    or _native_position_side(position_id) != position_side
                    or not callable(quantity_method)
                ):
                    continue
                if _exact_decimal(quantity_method()) != signed_quantity:
                    continue
                matches.append((position_id, strategy_id))
            if len(matches) != 1:
                continue
            position_id, strategy_id = matches[0]
            matched_evidence.append({
                "position_id": position_id,
                "strategy_id": strategy_id,
                "instrument_id": instrument_id,
                "position_side": position_side,
                "signed_quantity": signed_quantity,
                "funding_timestamp_ns": funding_timestamp_ns,
                "observed_at_ns": observed_at_ns,
                "expected_leg_count": expected_leg_count,
                "margin_type": "ISOLATED",
                "evidence_source": "BINANCE_ACCOUNT_UPDATE_FUNDING_FEE",
            })

        for evidence in matched_evidence:
            self._record_strategy_funding_evidence(evidence=evidence)

    def _on_account_event(self, event) -> None:
        """Handle AccountState — NOTIFY for dashboard balance updates."""
        try:
            NUIBridgeActor._record_account_funding_evidence(self, event)
        except Exception as exc:
            try:
                self.log.warning(
                    "[NUIBridge] Binance FUNDING_FEE evidence failed open: %s",
                    exc,
                )
            except Exception:
                pass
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
        try:
            for currency, balance in balances.items():
                self._insert_core_account_snapshot({
                    "strategy_id": self._strategy_id,
                    "account_id": str(event.account_id),
                    "venue": str(getattr(self.config, "venue", "binance")).upper(),
                    "account_type": str(getattr(self.config, "account_type", "") or ""),
                    "currency": currency,
                    "balance_total": _decimal_str(balance.get("total")),
                    "balance_free": _decimal_str(balance.get("free")),
                    "balance_locked": _decimal_str(balance.get("locked")),
                    "margin_init": None,
                    "margin_maint": None,
                    "equity": _decimal_str(balance.get("total")),
                    "ts_event": int(getattr(event, "ts_event", 0) or 0),
                })
            if balances:
                self._pg_conn.commit() if hasattr(self._pg_conn, "commit") else None
        except Exception as exc:
            self.log.warning(f"[NUIBridge] core account snapshot write failed: {exc}")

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
            log_event(
                self.log,
                "warning",
                "kill_switch_activated",
                strategy_id=self._strategy_id,
                component="NUIBridgeActor",
                error_code="KILL_SWITCH",
                severity="WARNING",
                reason=str(getattr(signal, "reason", "manual")),
            )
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
        component_id = str(event.component_id)
        previous_state = self._component_states.get(component_id)
        self._component_states[component_id] = state_str
        severity = _COMPONENT_STATE_SEVERITY.get(state_str, "grey")

        row = {
            "trader_id": str(event.trader_id),
            "component_id": component_id,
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

        # AL-P1-ADPT-005: WebSocket/component reconnect monitoring.
        self._handle_ws_component_health(
            component_id=component_id,
            component_type=str(event.component_type),
            previous_state=previous_state,
            state_str=state_str,
        )

        # AL-P1-RECON-002: force an out-of-band reconciliation cycle when a
        # venue/data/execution component recovers to RUNNING after degraded/faulted.
        if (
            self._reconciliation_runtime_enabled()
            and state_str == "RUNNING"
            and previous_state in {"DEGRADED", "FAULTED", "DEGRADING", "FAULTING", "STOPPED"}
        ):
            component_fingerprint = f"{row['component_type']}::{component_id}".lower()
            reconnect_like = any(
                token in component_fingerprint
                for token in ("binance", "venue", "exec", "data", "client")
            )
            if reconnect_like:
                self._trigger_reconciliation(reason=f"component_recovered:{component_id}")

    def _handle_ws_component_health(
        self,
        *,
        component_id: str,
        component_type: str,
        previous_state: str | None,
        state_str: str,
    ) -> None:
        """Emit WS_HEALTH diagnostics from component state transitions."""
        fingerprint = f"{component_type}::{component_id}".lower()
        reconnect_like = any(
            token in fingerprint for token in ("binance", "ws", "websocket", "venue", "data", "exec", "client")
        )
        if not reconnect_like:
            return

        now_ns = self.clock.timestamp_ns()
        degraded_states = {"DEGRADED", "FAULTED", "DEGRADING", "FAULTING", "STOPPED"}
        recovered_from_degrade = state_str == "RUNNING" and previous_state in degraded_states

        if state_str in degraded_states:
            started_ns = self._ws_reconnect_started_ns.get(component_id)
            if started_ns is None:
                started_ns = now_ns
                self._ws_reconnect_started_ns[component_id] = started_ns
            self._pg_notify("WS_HEALTH", {
                "strategy_id": self._strategy_id,
                "component_id": component_id,
                "component_type": component_type,
                "status": "reconnecting",
                "severity": "WARN",
                "reconnecting_for_secs": max(0, int((now_ns - started_ns) / 1_000_000_000)),
            })
            return

        if not recovered_from_degrade:
            return

        started_ns = self._ws_reconnect_started_ns.pop(component_id, now_ns)
        reconnect_for_secs = max(0, int((now_ns - started_ns) / 1_000_000_000))

        events = self._ws_reconnect_events_ns.setdefault(component_id, [])
        events.append(now_ns)
        window_ns = max(
            1,
            int(getattr(self.config, "ws_reconnect_burst_window_secs", 300) or 300),
        ) * 1_000_000_000
        cutoff_ns = now_ns - window_ns
        events[:] = [event_ns for event_ns in events if event_ns >= cutoff_ns]

        sustained_limit = max(
            1,
            int(getattr(self.config, "ws_reconnect_sustained_secs", 60) or 60),
        )
        burst_count = max(1, int(getattr(self.config, "ws_reconnect_burst_count", 3) or 3))
        reconnect_count = len(events)

        severity = "INFO"
        status = "connected"
        if reconnect_for_secs >= sustained_limit:
            severity = "TIER_1"
            status = "sustained_reconnect"
        elif reconnect_count > burst_count:
            severity = "TIER_2"
            status = "reconnect_loop"

        self._pg_notify("WS_HEALTH", {
            "strategy_id": self._strategy_id,
            "component_id": component_id,
            "component_type": component_type,
            "status": status,
            "severity": severity,
            "reconnecting_for_secs": reconnect_for_secs,
            "reconnect_count_window": reconnect_count,
            "window_secs": int(getattr(self.config, "ws_reconnect_burst_window_secs", 300) or 300),
        })

    # ── Lifecycle Hooks (AL-P2-ARCH-006) ──────────────────────────────

    def on_degrade(self) -> None:
        """Called when this Actor enters DEGRADED state.

        AL-P2-ARCH-006: Push SSE event + Telegram-ready NOTIFY.
        """
        self.log.warning(f"[NUIBridge] Actor DEGRADED: {self._strategy_id} | strategy_id={self._strategy_id} error_code=ACTOR_DEGRADED component=NUIBridgeActor severity=WARNING")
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
        # Keep live_trades price timestamps fresh even when no NT position is in cache.
        self._persist_mark_price_to_pg(iid_str, mid, now_ns)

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
        # Keep live-trades current_price/last_price_ts fresh even when mark
        # streams are unavailable or no NT cache position exists.
        self._persist_mark_price_to_pg(iid_str, float(tick.price), now_ns)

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
        """Create PortfolioAnalyzer and register built-in + custom statistics."""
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
        registered = len(stats)

        imported = _import_custom_statistics()
        if imported is not None:
            FundingAdjustedSharpe, RegimeConditionalSharpe = imported
            self._funding_adjusted_sharpe_stat = FundingAdjustedSharpe()
            self._regime_conditional_sharpe_stat = RegimeConditionalSharpe()
            self._analyzer.register_statistic(self._funding_adjusted_sharpe_stat)
            self._analyzer.register_statistic(self._regime_conditional_sharpe_stat)
            registered += 2

        self.log.info(f"[NUIBridge] PortfolioAnalyzer: {registered} statistics registered")

    def _calc_portfolio_stats(self, event=None) -> None:
        """Timer callback: recalculate portfolio statistics and persist to PG.

        AL-P2-STAT-001: Uses PortfolioAnalyzer.calculate_statistics() with
        positions from cache + account from cache.
        """
        # Rate stats and notional limits are independent of positions/accounts — must
        # fire before any early return so a new strategy with no positions still reports
        # throttler config and notional limits (AL-P2-ACCT-003, AL-P2-RISK-003).
        self._publish_rate_stats()
        self._publish_max_notionals()
        self._publish_emulator_stats()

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
            if self._funding_adjusted_sharpe_stat is not None:
                total_funding = self._load_total_funding_pnl(days=90)
                self._funding_adjusted_sharpe_stat.set_total_funding_pnl(total_funding)
            if self._regime_conditional_sharpe_stat is not None:
                regime_pnls = self._load_regime_pnl_buckets(days=90)
                self._regime_conditional_sharpe_stat.set_regime_pnls(regime_pnls)

            # NT-VERSION-DRIFT 2026-04-26: PortfolioAnalyzer.calculate_statistics
            # internally calls calculate_from_positions on EVERY registered
            # statistic. In current NT versions some Rust-backed stats (e.g.
            # CalmarRatio) only expose calculate_from_returns, so this raises
            # AttributeError. _collect_portfolio_analyzer_stats below already
            # iterates with proper attribute checks, so we can swallow the
            # error here — the per-statistic collection runs regardless.
            try:
                self._analyzer.calculate_statistics(account, positions)
            except AttributeError as exc:
                self.log.debug(
                    f"[NUIBridge] PortfolioAnalyzer.calculate_statistics partial: {exc} — "
                    "per-statistic collection will fill the gap"
                )

            all_stats, pnl_stats_by_currency, skipped = _collect_portfolio_analyzer_stats(
                self._analyzer,
            )
            skipped_count = sum(len(names) for names in skipped.values())
            if skipped_count:
                self.log.debug(
                    f"[NUIBridge] Portfolio stats skipped unsupported methods: {skipped}"
                )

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
            for currency, pnl_stats in pnl_stats_by_currency.items():
                for name, value in pnl_stats.items():
                    if isinstance(value, (int, float)):
                        self._insert_portfolio_stat({
                            "strategy_id": self._strategy_id,
                            "stat_name": name,
                            "stat_value": float(value),
                            "currency": currency,
                            "ts_calculated": ts_now,
                        })

            # AL-P2-STAT-003: persist canonical custom statistic aliases.
            for name, value in all_stats.items():
                if not isinstance(value, (int, float)):
                    continue
                slug = str(name).strip().lower().replace(" ", "_")
                if slug in {"funding_adjusted_sharpe", "regime_conditional_sharpe"}:
                    self._insert_portfolio_stat({
                        "strategy_id": self._strategy_id,
                        "stat_name": slug,
                        "stat_value": float(value),
                        "currency": None,
                        "ts_calculated": ts_now,
                    })

            if self._regime_conditional_sharpe_stat is not None:
                for regime, value in self._regime_conditional_sharpe_stat.regime_sharpes().items():
                    self._insert_portfolio_stat({
                        "strategy_id": self._strategy_id,
                        "stat_name": f"regime_conditional_sharpe_{regime}",
                        "stat_value": float(value),
                        "currency": None,
                        "ts_calculated": ts_now,
                    })

            self._pg_notify("STATS_CALCULATED", {
                "strategy_id": self._strategy_id,
                "stat_count": len(all_stats),
            })
            self.log.debug(f"[NUIBridge] Portfolio stats calculated: {len(all_stats)} metrics")

        except Exception as exc:
            self.log.warning(f"[NUIBridge] Portfolio stats calculation failed: {exc}")

    def _persist_stat_rows(self, stat_dict: dict) -> None:
        """Batch-write {stat_name: value} pairs to portfolio_stats in one round-trip."""
        ts_now = self.clock.timestamp_ns()
        rows = [
            {
                "strategy_id": self._strategy_id,
                "stat_name": name,
                "stat_value": float(value),
                "currency": None,
                "ts_calculated": ts_now,
            }
            for name, value in stat_dict.items()
        ]
        self._insert_portfolio_stats_batch(rows)

    def _publish_rate_stats(self) -> None:
        if _circuit_breaker is None:
            return
        try:
            stats = _circuit_breaker.get_rate_stats()
            if not stats:
                return
            self._persist_stat_rows({
                "submit_rate_limit":         stats["submit"]["limit"],
                "submit_rate_interval_secs": stats["submit"]["interval_secs"],
                "submit_rate_recv_count":    stats["submit"]["recv_count"],
                "submit_rate_sent_count":    stats["submit"]["sent_count"],
                "submit_rate_qsize":         stats["submit"]["qsize"],
                "submit_rate_is_limiting":   1.0 if stats["submit"]["is_limiting"] else 0.0,
                "modify_rate_limit":         stats["modify"]["limit"],
                "modify_rate_interval_secs": stats["modify"]["interval_secs"],
                "modify_rate_recv_count":    stats["modify"]["recv_count"],
                "modify_rate_sent_count":    stats["modify"]["sent_count"],
                "modify_rate_qsize":         stats["modify"]["qsize"],
                "modify_rate_is_limiting":   1.0 if stats["modify"]["is_limiting"] else 0.0,
            })
        except Exception as exc:
            self.log.debug(f"[NUIBridge] rate stats publish failed: {exc}")

    def _publish_max_notionals(self) -> None:
        if _circuit_breaker is None:
            return
        try:
            notionals = _circuit_breaker.get_max_notionals()
            # max notional limits are static config — skip write when unchanged
            if not notionals or notionals == self._last_max_notionals:
                return
            self._last_max_notionals = notionals
            self._persist_stat_rows({f"max_notional_{iid}": float(v) for iid, v in notionals.items()})
        except Exception as exc:
            self.log.debug(f"[NUIBridge] max_notionals publish failed: {exc}")

    def _publish_emulator_stats(self) -> None:
        """AL-P3-EMUL-001: Publish active emulated order count to portfolio_stats."""
        try:
            emulated = self.cache.orders_emulated()
            count = len(emulated) if emulated else 0
            if count == self._last_emulator_count:
                return
            self._last_emulator_count = count
            self._persist_stat_rows({"emulator_active_count": float(count)})
        except Exception as exc:
            self.log.debug(f"[NUIBridge] emulator stats publish failed: {exc}")

    def get_msgbus_snapshot(self) -> dict:
        """AL-P3-MSGBUS-001: Collect MessageBus subscription state for diagnostics.

        Uses the actual NT MessageBus API (subscriptions/topics/counters).
        Called on demand; result published via pg_notify for debug endpoints.
        """
        try:
            topics = list(self._msgbus.topics()) if hasattr(self._msgbus, "topics") else []
            subs = self._msgbus.subscriptions() if hasattr(self._msgbus, "subscriptions") else []
            pub_count = int(self._msgbus.pub_count) if hasattr(self._msgbus, "pub_count") else 0
            sent_count = int(self._msgbus.sent_count) if hasattr(self._msgbus, "sent_count") else 0
            req_count = int(self._msgbus.req_count) if hasattr(self._msgbus, "req_count") else 0
            res_count = int(self._msgbus.res_count) if hasattr(self._msgbus, "res_count") else 0
            sub_details = []
            for sub in subs:
                try:
                    sub_details.append({
                        "topic": str(getattr(sub, "topic", sub)),
                        "handler": str(getattr(sub, "handler", "?")),
                    })
                except Exception:
                    sub_details.append({"topic": str(sub), "handler": "?"})
            snapshot = {
                "strategy_id": self._strategy_id,
                "topic_count": len(topics),
                "topics": topics[:100],
                "subscription_count": len(sub_details),
                "subscriptions": sub_details[:100],
                "pub_count": pub_count,
                "sent_count": sent_count,
                "req_count": req_count,
                "res_count": res_count,
                "ts_ms": self.clock.timestamp_ms(),
            }
            self._pg_notify("MSGBUS_DIAGNOSTIC", snapshot)
            return snapshot
        except Exception as exc:
            self.log.debug(f"[NUIBridge] msgbus snapshot failed: {exc}")
            return {}

    def _publish_adapter_config(self) -> None:
        """AL-P3-ADPT-001: Publish static adapter configuration to portfolio_stats.

        Writes on startup only. Encoded as floats: account_type → code (1=futures,
        2=spot, 3=dual), oms_type → code (1=HEDGING, 0=NETTING), rate_per_sec.
        Manager decodes to human-readable strings for the Settings tab.
        """
        try:
            account_type = str(self.config.account_type or "futures").lower()
            acct_code = {"futures": 1.0, "spot": 2.0, "dual": 3.0}.get(account_type, 1.0)
            oms_type = str(self.config.oms_type or "HEDGING").upper()
            oms_code = 1.0 if oms_type == "HEDGING" else 0.0
            rate_str = str(getattr(self.config, "max_order_submit_rate", "") or "")
            try:
                rate_per_sec = float(rate_str.split("/")[0]) if "/" in rate_str else 5.0
            except (ValueError, IndexError):
                rate_per_sec = 5.0
            self._persist_stat_rows({
                "adapter_account_type_code": acct_code,
                "adapter_oms_type_code": oms_code,
                "adapter_rate_per_sec": rate_per_sec,
            })
            self.log.info(
                f"[NUIBridge] adapter config published: account_type={account_type}, "
                f"oms={oms_type}, rate={rate_per_sec}/s"
            )
        except Exception as exc:
            self.log.debug(f"[NUIBridge] adapter config publish failed: {exc}")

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

    def _snapshot_nt_positions(self) -> list[dict[str, Any]]:
        """Return open NT cache positions in the pure reconciler input shape."""
        out: list[dict[str, Any]] = []
        try:
            positions = self.cache.positions_open()
        except Exception as exc:
            self.log.exception("[NUIBridge] cache.positions_open failed during reconciliation: %s", exc)
            return out
        for pos in positions:
            try:
                side = str(getattr(pos, "side", "")).lower()
                direction = "short" if "short" in side or "sell" in side else "long"
                out.append({
                    "instrument_id": str(pos.instrument_id),
                    "symbol": str(pos.instrument_id),
                    "direction": direction,
                    "quantity": _decimal_str(getattr(pos, "quantity", "0")),
                    "entry_price": _decimal_str(getattr(pos, "avg_px_open", "0")),
                    "position_id": str(getattr(pos, "id", "")),
                    "strategy_id": str(getattr(pos, "strategy_id", self._strategy_id)),
                })
            except (AttributeError, TypeError, ValueError):
                continue
        return out

    def _position_reference_price(self, pos: Any) -> Any | None:
        for attr in ("last_px", "avg_px_open"):
            try:
                candidate = getattr(pos, attr, None)
            except Exception:
                continue
            if candidate is None:
                continue
            if _money_value(candidate) is not None:
                return candidate
        return None

    def _snapshot_core_position_rows(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        try:
            positions = self.cache.positions_open()
        except Exception as exc:
            self.log.warning(f"[NUIBridge] core position snapshot failed: {exc}")
            return rows

        for pos in positions:
            if getattr(getattr(pos, "strategy_id", None), "is_external", lambda: False)():
                continue
            try:
                price = self._position_reference_price(pos)
                unrealized = pos.unrealized_pnl(price) if price is not None and hasattr(pos, "unrealized_pnl") else None
                total = pos.total_pnl(price) if price is not None and hasattr(pos, "total_pnl") else None
                notional = pos.notional_value(price) if price is not None and hasattr(pos, "notional_value") else None
                rows.append({
                    "strategy_id": str(getattr(pos, "strategy_id", self._strategy_id)),
                    "account_id": str(getattr(pos, "account_id", "") or ""),
                    "venue": str(getattr(getattr(pos, "instrument_id", None), "venue", "") or "BINANCE"),
                    "instrument_id": str(pos.instrument_id),
                    "nt_position_id": str(pos.id),
                    "side": str(getattr(pos, "side", "")),
                    "signed_qty": _decimal_str(pos.signed_decimal_qty()) if hasattr(pos, "signed_decimal_qty") else None,
                    "quantity": _decimal_str(getattr(pos, "quantity", None)),
                    "avg_px_open": _decimal_str(getattr(pos, "avg_px_open", None)),
                    "avg_px_close": _money_value(getattr(pos, "avg_px_close", None)),
                    "realized_pnl": _money_value(getattr(pos, "realized_pnl", None)),
                    "unrealized_pnl": _money_value(unrealized),
                    "total_pnl": _money_value(total),
                    "notional_value": _money_value(notional),
                    "pnl_currency": _money_currency(total or unrealized or getattr(pos, "realized_pnl", None), "USDT"),
                    "price_source": "position_reference",
                    "is_open": bool(pos.is_open()) if hasattr(pos, "is_open") else True,
                    "ts_event": int(getattr(pos, "ts_last", 0) or 0),
                    "ts_init": int(getattr(pos, "ts_init", 0) or 0),
                })
            except Exception as exc:
                self.log.debug(f"[NUIBridge] core position row skipped for {pos}: {exc}")
        return rows

    def _insert_core_position_snapshot(self, row: dict[str, Any]) -> None:
        if not self._pg_available:
            return
        with self._pg_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO nt_core_position_snapshots (
                    strategy_id, account_id, venue, instrument_id, nt_position_id,
                    side, signed_qty, quantity, avg_px_open, avg_px_close,
                    realized_pnl, unrealized_pnl, total_pnl, notional_value,
                    pnl_currency, price_source, is_open, ts_event, ts_init
                ) VALUES (
                    %(strategy_id)s, %(account_id)s, %(venue)s, %(instrument_id)s,
                    %(nt_position_id)s, %(side)s, %(signed_qty)s, %(quantity)s,
                    %(avg_px_open)s, %(avg_px_close)s, %(realized_pnl)s,
                    %(unrealized_pnl)s, %(total_pnl)s, %(notional_value)s,
                    %(pnl_currency)s, %(price_source)s, %(is_open)s, %(ts_event)s,
                    %(ts_init)s
                )
                """,
                row,
            )

    def _insert_core_closed_position_ledger(self, row: dict[str, Any]) -> None:
        if not self._pg_available:
            return
        with self._pg_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO nt_core_closed_position_ledger (
                    strategy_id, account_id, venue, instrument_id, nt_position_id,
                    opening_order_id, closing_order_id, side, peak_qty, quantity,
                    avg_px_open, avg_px_close, realized_pnl, realized_return,
                    pnl_currency, commission_json, adjustments_json, ts_opened,
                    ts_closed, ts_event, event_id, source
                ) VALUES (
                    %(strategy_id)s, %(account_id)s, %(venue)s, %(instrument_id)s,
                    %(nt_position_id)s, %(opening_order_id)s, %(closing_order_id)s,
                    %(side)s, %(peak_qty)s, %(quantity)s, %(avg_px_open)s,
                    %(avg_px_close)s, %(realized_pnl)s, %(realized_return)s,
                    %(pnl_currency)s, %(commission_json)s::jsonb,
                    %(adjustments_json)s::jsonb, %(ts_opened)s, %(ts_closed)s,
                    %(ts_event)s, %(event_id)s, 'nt_core_position_closed'
                )
                ON CONFLICT (strategy_id, nt_position_id, ts_event, source) DO NOTHING
                """,
                row,
            )

    def _core_closed_position_row(self, event: Any) -> dict[str, Any]:
        return {
            "strategy_id": self._strategy_id,
            "account_id": str(getattr(event, "account_id", "") or ""),
            "venue": str(getattr(getattr(event, "instrument_id", None), "venue", "") or "BINANCE"),
            "instrument_id": str(getattr(event, "instrument_id", "")),
            "nt_position_id": str(getattr(event, "position_id", "")),
            "opening_order_id": str(getattr(event, "opening_order_id", "") or ""),
            "closing_order_id": str(getattr(event, "closing_order_id", "") or ""),
            "side": str(getattr(event, "entry", "") or ""),
            "peak_qty": _decimal_str(getattr(event, "peak_qty", getattr(event, "quantity", None))),
            "quantity": _decimal_str(getattr(event, "quantity", None)),
            "avg_px_open": _decimal_str(getattr(event, "avg_px_open", None)),
            "avg_px_close": _decimal_str(getattr(event, "avg_px_close", None)),
            "realized_pnl": _money_value(getattr(event, "realized_pnl", None), "0"),
            "realized_return": _decimal_str(getattr(event, "realized_return", None), "0"),
            "pnl_currency": _money_currency(getattr(event, "realized_pnl", None), "USDT"),
            "commission_json": json.dumps({}),
            "adjustments_json": json.dumps({}),
            "ts_opened": int(getattr(event, "ts_opened", 0) or 0),
            "ts_closed": int(getattr(event, "ts_closed", getattr(event, "ts_event", 0)) or 0),
            "ts_event": int(getattr(event, "ts_event", 0) or 0),
            "event_id": str(getattr(event, "event_id", "") or ""),
        }

    def _insert_core_portfolio_snapshot(self, row: dict[str, Any]) -> None:
        if not self._pg_available:
            return
        with self._pg_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO nt_core_portfolio_snapshots (
                    strategy_id, account_id, venue, currency, realized_pnl,
                    unrealized_pnl, total_pnl, net_exposure, mark_value, equity,
                    missing_price_count, stale, ts_calculated, source
                ) VALUES (
                    %(strategy_id)s, %(account_id)s, %(venue)s, %(currency)s,
                    %(realized_pnl)s, %(unrealized_pnl)s, %(total_pnl)s,
                    %(net_exposure)s, %(mark_value)s, %(equity)s,
                    %(missing_price_count)s, %(stale)s, %(ts_calculated)s,
                    %(source)s
                )
                """,
                row,
            )

    def _publish_core_portfolio_snapshot(self) -> None:
        portfolio = getattr(self, "portfolio", None)
        if portfolio is None or not self._pg_available:
            return
        ts_now = self.clock.timestamp_ns()
        stale = False

        def _portfolio_map(method_name: str) -> dict:
            nonlocal stale
            method = getattr(portfolio, method_name, None)
            if not callable(method):
                return {}
            try:
                return method() or {}
            except Exception as exc:
                stale = True
                self.log.warning(f"[NUIBridge] core portfolio {method_name} unavailable: {exc}")
                return {}

        realized = _portfolio_map("realized_pnls")
        unrealized = _portfolio_map("unrealized_pnls")
        total = _portfolio_map("total_pnls")
        exposures = _portfolio_map("net_exposures")
        currencies = set(realized or {}) | set(unrealized or {}) | set(total or {}) | set(exposures or {})
        missing_count = 0
        missing = getattr(portfolio, "missing_price_instruments", None)
        try:
            missing_count = len(missing() if callable(missing) else (missing or []))
        except Exception:
            stale = True
        for currency in currencies or {"USDT"}:
            row = {
                "strategy_id": self._strategy_id,
                "account_id": "",
                "venue": str(getattr(self.config, "venue", "binance")).upper(),
                "currency": str(currency),
                "realized_pnl": _money_value((realized or {}).get(currency), "0"),
                "unrealized_pnl": _money_value((unrealized or {}).get(currency), "0"),
                "total_pnl": _money_value((total or {}).get(currency), "0"),
                "net_exposure": _money_value((exposures or {}).get(currency), "0"),
                "mark_value": None,
                "equity": None,
                "missing_price_count": missing_count,
                "stale": stale,
                "ts_calculated": ts_now,
                "source": "nt_core_reconciled_portfolio_unscoped",
            }
            self._insert_core_portfolio_snapshot(row)

    def _insert_core_account_snapshot(self, row: dict[str, Any]) -> None:
        if not self._pg_available:
            return
        with self._pg_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO nt_core_account_snapshots (
                    strategy_id, account_id, venue, account_type, currency,
                    balance_total, balance_free, balance_locked, margin_init,
                    margin_maint, equity, ts_event
                ) VALUES (
                    %(strategy_id)s, %(account_id)s, %(venue)s, %(account_type)s,
                    %(currency)s, %(balance_total)s, %(balance_free)s,
                    %(balance_locked)s, %(margin_init)s, %(margin_maint)s,
                    %(equity)s, %(ts_event)s
                )
                """,
                row,
            )

    def _fetch_pg_open_trades(self, strategy_id: str) -> list[dict[str, Any]]:
        if not self._pg_available:
            return []
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, strategy_id, symbol, side, pos_dir, entry_price,
                           qty, status, nt_position_id, recon_status,
                           opening_order_id, trade_id, venue_order_id,
                           entry_ts, created_ts, venue, account_id,
                           declared_position_mode, position_mode_source,
                           instrument_id, nt_strategy_id
                    FROM live_trades
                    WHERE strategy_id = %s AND status = 'open'
                    """,
                    (strategy_id,),
                )
                cols = [desc[0] for desc in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]
        except Exception as exc:
            self.log.exception("[NUIBridge] fetch PG open trades failed: %s", exc)
            self._reconnect_pg()
            return []

    def _fetch_other_strategy_open_trade_ranks(
        self,
        strategy_id: str,
    ) -> dict[tuple[str, str, str, str, str, str], dict[str, Any]]:
        """Return the newest peer owner for each complete broker identity scope.

        Symbol/direction is not an identity boundary: it collapses venues,
        accounts, position modes and adapter position identifiers.  A peer row
        can supersede this strategy's row only when all six immutable scope
        fields match exactly.
        """
        if not self._pg_available:
            return {}
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT ON (
                               venue, account_id, declared_position_mode,
                               instrument_id, nt_position_id, opening_order_id
                           )
                           venue, account_id, declared_position_mode,
                           position_mode_source, instrument_id, nt_position_id,
                           opening_order_id, nt_strategy_id, id, strategy_id,
                           COALESCE(entry_ts, created_ts, 'epoch'::timestamptz) AS rank_ts
                    FROM live_trades
                    WHERE strategy_id <> %s
                      AND status = 'open'
                      AND NULLIF(BTRIM(venue), '') IS NOT NULL
                      AND NULLIF(BTRIM(account_id), '') IS NOT NULL
                      AND declared_position_mode IN ('HEDGING', 'NETTING')
                      AND position_mode_source = 'runner_config'
                      AND NULLIF(BTRIM(instrument_id), '') IS NOT NULL
                      AND NULLIF(BTRIM(nt_position_id), '') IS NOT NULL
                      AND NULLIF(BTRIM(opening_order_id), '') IS NOT NULL
                      AND NULLIF(BTRIM(nt_strategy_id), '') IS NOT NULL
                    ORDER BY venue, account_id, declared_position_mode,
                             instrument_id, nt_position_id, opening_order_id,
                             COALESCE(entry_ts, created_ts, 'epoch'::timestamptz) DESC,
                             id DESC
                    """,
                    (strategy_id,),
                )
                cols = [desc[0] for desc in cur.description]
                out: dict[tuple[str, str, str, str, str, str], dict[str, Any]] = {}
                for row in cur.fetchall():
                    payload = dict(zip(cols, row))
                    key = (
                        str(payload.get("venue") or "").strip().upper(),
                        str(payload.get("account_id") or "").strip(),
                        str(payload.get("declared_position_mode") or "").strip().upper(),
                        str(payload.get("instrument_id") or "").strip(),
                        str(payload.get("nt_position_id") or "").strip(),
                        str(payload.get("opening_order_id") or "").strip(),
                    )
                    if all(key) and key[2] in {"HEDGING", "NETTING"}:
                        out[key] = payload
                return out
        except Exception as exc:
            self.log.exception("[NUIBridge] fetch other strategy open ranks failed: %s", exc)
            self._reconnect_pg()
            return {}

    def _prepare_reconciliation_open_rows(self, strategy_id: str) -> None:
        """Deduplicate only fully-scoped open rows before reconciliation.

        Incomplete legacy rows are quarantine evidence, not members of one
        NULL-collapsed identity partition.  They are intentionally untouched.
        """
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    WITH ranked AS (
                        SELECT id,
                               ROW_NUMBER() OVER (
                               PARTITION BY venue, account_id,
                                            declared_position_mode,
                                            position_mode_source,
                                            nt_strategy_id, instrument_id,
                                            nt_position_id, opening_order_id
                                   ORDER BY
                                     CASE WHEN COALESCE(entry_price, 0) > 0 THEN 1 ELSE 0 END DESC,
                                     CASE WHEN upnl_usdt IS NOT NULL THEN 1 ELSE 0 END DESC,
                                     COALESCE(last_price_ts, recon_ts, entry_ts, created_ts) DESC,
                                     id DESC
                               ) AS rn
                        FROM live_trades
                        WHERE strategy_id = %s
                          AND status = 'open'
                          AND NULLIF(BTRIM(venue), '') IS NOT NULL
                          AND NULLIF(BTRIM(account_id), '') IS NOT NULL
                          AND declared_position_mode IN ('HEDGING', 'NETTING')
                          AND position_mode_source = 'runner_config'
                          AND NULLIF(BTRIM(nt_strategy_id), '') IS NOT NULL
                          AND NULLIF(BTRIM(instrument_id), '') IS NOT NULL
                          AND NULLIF(BTRIM(nt_position_id), '') IS NOT NULL
                          AND NULLIF(BTRIM(opening_order_id), '') IS NOT NULL
                    )
                    UPDATE live_trades lt
                       SET status = 'reconciled_closed',
                           recon_status = 'reconciled_duplicate',
                           recon_ts = now(),
                           exit_ts = COALESCE(exit_ts, now()),
                           reason = COALESCE(reason, 'reconciled_duplicate')
                      FROM ranked r
                     WHERE lt.id = r.id
                       AND r.rn > 1
                       AND lt.status = 'open'
                    """,
                    (strategy_id,),
                )
        except Exception as exc:
            # CodeRabbit (cb2e1ee → round 5): callers in
            # `_project_cache_to_pg` invoke this INSIDE a manual
            # autocommit=False transaction and rely on the exception
            # propagating to the outer try/except so the projection's
            # INSERT/UPDATE/CLOSE loop never runs on top of a half-de-
            # duped table. Log with traceback then re-raise — do NOT
            # swallow.
            self.log.exception("[NUIBridge] prepare reconciliation rows failed: %s", exc)
            raise

    def _fetch_other_strategy_symbols(self, strategy_id: str) -> set[tuple[str, str]]:
        if not self._pg_available:
            return set()
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT symbol, pos_dir
                    FROM live_trades
                    WHERE strategy_id <> %s AND status = 'open'
                    """,
                    (strategy_id,),
                )
                out: set[tuple[str, str]] = set()
                for symbol, pos_dir in cur.fetchall():
                    out.add((str(symbol).upper(), "long" if int(pos_dir or 1) >= 1 else "short"))
                return out
        except Exception as exc:
            self.log.exception("[NUIBridge] fetch other strategy symbols failed: %s", exc)
            self._reconnect_pg()
            return set()

    def _fetch_recent_reconciled_closures(self, strategy_id: str) -> dict[tuple[str, str], dict[str, Any]]:
        if not self._pg_available:
            return {}
        lookback = max(1, int(getattr(self.config, "recon_recent_reclaim_lookback_minutes", 1440) or 1440))
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT ON (symbol, COALESCE(pos_dir, 1))
                           id, strategy_id, symbol, side, pos_dir, entry_price,
                           qty, status, nt_position_id, recon_status, reason,
                           recon_ts, exit_ts
                    FROM live_trades
                    WHERE strategy_id = %s
                      AND status = 'reconciled_closed'
                      AND recon_status = 'reconciled_closed'
                      AND EXISTS (
                        SELECT 1
                        FROM live_trades AS proven
                        WHERE proven.strategy_id = live_trades.strategy_id
                          AND proven.symbol = live_trades.symbol
                          AND COALESCE(proven.pos_dir, 1) = COALESCE(live_trades.pos_dir, 1)
                          AND COALESCE(proven.nt_position_id, '') NOT LIKE '%%-EXTERNAL'
                          AND (
                            COALESCE(proven.reason, '') = 'fill'
                            OR COALESCE(proven.entry_tag, '') <> ''
                            OR COALESCE(proven.opening_order_id, '') <> ''
                            OR COALESCE(proven.trade_id, '') <> ''
                            OR COALESCE(proven.venue_order_id, '') <> ''
                          )
                      )
                      AND COALESCE(exit_ts, recon_ts, created_ts)
                          >= now() - make_interval(mins => %s)
                    ORDER BY symbol, COALESCE(pos_dir, 1),
                             COALESCE(exit_ts, recon_ts, created_ts) DESC, id DESC
                    """,
                    (strategy_id, lookback),
                )
                cols = [desc[0] for desc in cur.description]
                out: dict[tuple[str, str], dict[str, Any]] = {}
                for row in cur.fetchall():
                    payload = dict(zip(cols, row))
                    symbol = str(payload.get("symbol") or "").upper()
                    direction = "long" if int(payload.get("pos_dir") or 1) >= 1 else "short"
                    if symbol:
                        out[(symbol, direction)] = payload
                return out
        except Exception as exc:
            self.log.exception("[NUIBridge] fetch recent reconciled closures failed: %s", exc)
            self._reconnect_pg()
            return {}

    def _fetch_proven_managed_keys(self, strategy_id: str) -> set[tuple[str, str]]:
        if not self._pg_available:
            return set()
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT symbol, COALESCE(pos_dir, 1)
                    FROM live_trades
                    WHERE strategy_id = %s
                      AND COALESCE(nt_position_id, '') NOT LIKE '%%-EXTERNAL'
                      AND (
                        COALESCE(reason, '') = 'fill'
                        OR COALESCE(entry_tag, '') <> ''
                        OR COALESCE(opening_order_id, '') <> ''
                        OR COALESCE(trade_id, '') <> ''
                        OR COALESCE(venue_order_id, '') <> ''
                      )
                    """,
                    (strategy_id,),
                )
                out: set[tuple[str, str]] = set()
                for symbol, pos_dir in cur.fetchall():
                    if not symbol:
                        continue
                    out.add((str(symbol).upper(), "long" if int(pos_dir or 1) >= 1 else "short"))
                return out
        except Exception as exc:
            self.log.exception("[NUIBridge] fetch proven managed keys failed: %s", exc)
            self._reconnect_pg()
            return set()

    def _should_defer_empty_native_snapshot(
        self,
        venue_positions: list[dict[str, Any]] | None,
        pg_open_trades: list[dict[str, Any]],
        nt_positions: list[dict[str, Any]],
    ) -> bool:
        if venue_positions:
            self._recon_empty_snapshot_count = 0
            return False
        if not pg_open_trades and not nt_positions:
            self._recon_empty_snapshot_count = 0
            return False
        self._recon_empty_snapshot_count += 1
        needed = max(1, int(getattr(self.config, "recon_empty_snapshot_confirmations", 2) or 2))
        return self._recon_empty_snapshot_count < needed

    def _trigger_reconciliation(self, reason: str) -> None:
        """Run reconciliation on demand with cooldown to avoid thrash."""
        now_ns = self.clock.timestamp_ns()
        cooldown_secs = max(0, int(getattr(self.config, "recon_reconnect_cooldown_secs", 30) or 0))
        cooldown_ns = cooldown_secs * 1_000_000_000
        if self._last_recon_trigger_ns and (now_ns - self._last_recon_trigger_ns) < cooldown_ns:
            return
        self._last_recon_trigger_ns = now_ns
        self.log.info(f"[NUIBridge] trigger reconciliation: {reason}")
        self._run_reconciliation_history_replay(reason=reason)
        self._run_reconciliation_cycle()

    def _run_reconciliation_history_replay(self, reason: str = "startup") -> None:
        """Replay recent venue trades/orders and log recovery findings."""
        if not self._pg_available:
            return
        fetch_recent_order_activity = _import_fetch_recent_order_activity()
        if fetch_recent_order_activity is None:
            return
        cycle_id = str(uuid.uuid4())
        lookback = max(1, int(getattr(self.config, "recon_history_lookback_minutes", 10) or 10))
        activity = fetch_recent_order_activity(
            base_url=getattr(self.config, "binance_base_url", "") or None,
            account_type=getattr(self.config, "account_type", "futures"),
            lookback_minutes=lookback,
        )
        if activity is None:
            self._pg_notify("RECONCILIATION_STATUS", {
                "strategy_id": self._strategy_id,
                "cycle_id": cycle_id,
                "status": "history_unavailable",
                "resolved": False,
            })
            return
        try:
            replayed = self._replay_recent_fills(activity.get("trades", []))
            duplicate_alerts = self._detect_duplicate_order_ids(activity.get("open_orders", []))
            self._pg_notify("RECONCILIATION_STATUS", {
                "strategy_id": self._strategy_id,
                "cycle_id": cycle_id,
                "status": "history_replayed",
                "resolved": True,
                "reason": reason,
                "replayed_fills": replayed,
                "duplicate_order_alerts": duplicate_alerts,
            })
        except Exception as exc:
            self.log.exception("[NUIBridge] reconciliation history replay failed: %s", exc)

    def _run_reconciliation_cycle(self, event=None) -> None:
        """Run the 60s reconciliation cycle (WS-2 Stage 3, NT-core-native).

        New cycle (replaces the old AL-P1-RECON-002 OR-chain):

          1. Trigger NT-native ExecutionEngine reconciliation. NT-core does
             cache↔venue work itself; we just signal it to refresh.
          2. Publish current venue snapshot for UI feed (best-effort; UI's
             VENUE_POSITIONS_SNAPSHOT consumer expects an envelope each tick).
          3. Project NT Cache → PG `live_trades` via `_project_cache_to_pg`.
             NT Cache is the source of truth; this is the ONLY write path
             from the timer. No freshness gate (per operator direction
             2026-04-30: "project on every timer tick"); no hint-based
             re-adoption (the 2026-04-30 re-latch source is gone).

        Removed (vs. the old OR-chain): `_apply_reconciliation_actions`,
        `_fetch_recent_reconciled_closures`, `_heal_nt_cache_from_reconciliation`,
        `_should_defer_empty_native_snapshot`, `_native_snapshot_is_fresh`
        gating, `managed_symbols`/`managed_keys`/`managed_hints` plumbing,
        the `position_reconciler.reconcile()` call site.
        """
        if self._recon_running or not self._reconciliation_runtime_enabled():
            return
        if not self._pg_available:
            return

        self._recon_running = True
        self._last_recon_trigger_monotonic_ns = time.monotonic_ns()
        try:
            self._last_recon_trigger_ns = self.clock.timestamp_ns()
        except Exception:
            self._last_recon_trigger_ns = 0
        cycle_id = str(uuid.uuid4())
        try:
            # 1. Trigger NT-core's own cache↔venue reconciliation.
            self._request_native_execution_reconciliation(force=True, reason="timer")

            # 2. Publish snapshot for UI (may be empty/stale; UI handles it).
            # Distinguish a fresh confirmed-flat snapshot ([]) from an
            # unavailable one (None). Empty list collapsed to None would
            # mark the venue as unavailable in the UI even when we just
            # confirmed it is flat. Consult `_native_snapshot_is_fresh`
            # to decide which side of the fence empty results fall on.
            binance_positions = self._snapshot_native_venue_positions()
            if binance_positions or self._native_snapshot_is_fresh(binance_positions):
                self._publish_venue_positions_snapshot(binance_positions or [])
            else:
                self._publish_venue_positions_snapshot(None)

            # 3. Project NT Cache → PG (THE PRIMARY ACTION).
            summary = self._project_cache_to_pg()
            core_position_snapshots = 0
            try:
                for row in self._snapshot_core_position_rows():
                    self._insert_core_position_snapshot(row)
                    core_position_snapshots += 1
                self._publish_core_portfolio_snapshot()
                self._pg_conn.commit() if hasattr(self._pg_conn, "commit") else None
            except Exception as exc:
                self.log.warning(f"[NUIBridge] core portfolio projection write failed: {exc}")
            summary["core_position_snapshots"] = core_position_snapshots
            summary["venue_pnl_synced"] = self._sync_venue_position_details_to_pg()
            self._recon_initial_done = True
            self._pg_notify("RECONCILIATION_STATUS", {
                "strategy_id": self._strategy_id,
                "cycle_id": cycle_id,
                "status": "ok",
                "resolved": True,
                **summary,
            })
        except Exception as exc:
            self.log.exception("[NUIBridge] reconciliation cycle failed: %s", exc)
            self._pg_notify("RECONCILIATION_STATUS", {
                "strategy_id": self._strategy_id,
                "cycle_id": cycle_id,
                "status": "failed",
                "resolved": False,
            })
        finally:
            self._recon_running = False

    def _run_reconciliation_watchdog(self, event=None) -> None:
        """Run reconciliation if the scheduled timer stops firing.

        This is deliberately monotonic-wall-clock based, independent of the NT
        clock. It catches runtime timer scheduling gaps while preserving the
        staggered primary timer as the normal path.
        """
        if self._recon_running or not self._reconciliation_runtime_enabled():
            return
        if not self._pg_available:
            return

        now_ns = time.monotonic_ns()
        interval_secs = max(30, int(getattr(self.config, "recon_interval_secs", 300) or 300))
        overdue_ns = interval_secs * 1_000_000_000
        last_ns = int(getattr(self, "_last_recon_trigger_monotonic_ns", 0) or 0)
        if last_ns > 0 and (now_ns - last_ns) < overdue_ns:
            return

        self.log.warning(
            "[NUIBridge] reconciliation watchdog firing: "
            f"last_cycle_age_s={(now_ns - last_ns) / 1e9:.0f} "
            f"threshold_s={interval_secs}"
        )
        self._run_reconciliation_cycle(event)

    def _request_native_execution_reconciliation(self, *, force: bool, reason: str) -> bool:
        now_ns = self.clock.timestamp_ns()
        cooldown_ns = int(
            max(0, int(getattr(self.config, "recon_native_trigger_cooldown_ms", 3000) or 0))
            * 1_000_000,
        )
        if not force and cooldown_ns and (now_ns - self._last_native_recon_request_ns) < cooldown_ns:
            return True

        try:
            trader_id_raw = getattr(self, "trader_id", None)
            if trader_id_raw is None:
                self.log.warning("[NUIBridge] native execution reconciliation unavailable: trader_id missing")
                return False
            trader_id = trader_id_raw if isinstance(trader_id_raw, TraderId) else TraderId(str(trader_id_raw))
            topics = list(self._msgbus.topics()) if hasattr(self._msgbus, "topics") else []
            # WS-2.1 hardening (2026-05-01): split with no maxsplit so a
            # client_id containing dots cannot smuggle extra segments past
            # the prefix check (split(".", 2) on "commands.trading.a.b"
            # leaves "a.b" as parts[2]). Require exactly 3 parts.
            collected: set[str] = set()
            for topic in topics:
                topic_str = str(topic)
                parts = topic_str.split(".")
                if len(parts) != 3 or parts[0] != "commands" or parts[1] != "trading":
                    continue
                if not parts[2]:
                    continue
                collected.add(parts[2])
            client_ids = sorted(collected)
            if not client_ids:
                self.log.warning(
                    "[NUIBridge] native execution reconciliation disabled: "
                    "no explicit commands.trading.<client_id> route",
                )
                return False
            for client_id_raw in client_ids:
                client_id = ClientId(client_id_raw)
                command = GenerateExecutionMassStatus(
                    trader_id=trader_id,
                    client_id=client_id,
                    command_id=UUID4(),
                    ts_init=now_ns,
                )
                self._msgbus.publish(
                    topic=f"commands.trading.{client_id_raw}",
                    msg=command,
                )
            self._last_native_recon_request_ns = now_ns
            self.log.info(f"[NUIBridge] requested native execution reconciliation reason={reason}")
            return True
        except Exception as exc:
            self.log.warning(f"[NUIBridge] native execution reconciliation request failed: {exc}")
            return False

    # -- Durable orphan-close: per-instrument venue-flat verification ------------------

    def _orphan_flat_max_age_ns(self) -> int:
        # Tight window (R1 F1): the close consumes a FLAT confirmation at most this old.
        # A short age minimises the OPEN→close race (a position re-opening after the
        # confirmation). Liveness is preserved by the event-driven trigger
        # (_maybe_trigger_orphan_close_on_flat): the close runs within ~1s of a fresh
        # FLAT, not a full recon interval later.
        secs = max(1, int(getattr(self.config, "orphan_close_flat_max_age_secs", 30) or 30))
        return secs * 1_000_000_000

    def _venue_confirmed_flat_recent(
        self,
        *,
        venue: str,
        account_id: str,
        position_mode: str,
        instrument_id: str,
    ) -> bool:
        """
        Return True iff the venue was observed EXPLICITLY flat for this instrument within
        the max-age window. This is the ONLY condition under which an orphan PG row may be
        closed — a swallowed venue error yields no report, so absence is treated as UNKNOWN.
        """
        route = (
            str(venue or "").strip().upper(),
            str(account_id or "").strip(),
            str(position_mode or "").strip().upper(),
            str(instrument_id or "").strip(),
        )
        if not all(route) or route[2] not in {"HEDGING", "NETTING"}:
            return False
        ts_ns = int(self._venue_flat_confirmed_ns.get(route, 0) or 0)
        if ts_ns <= 0:
            return False
        return (self.clock.timestamp_ns() - ts_ns) <= self._orphan_flat_max_age_ns()

    def _venue_present_confirmed_recent(
        self,
        *,
        venue: str,
        account_id: str,
        position_mode: str,
        instrument_id: str,
        direction: str,
    ) -> bool:
        """
        Return True iff the venue was observed EXPLICITLY holding a position for this
        (instrument, direction) within the max-age window. Option A (Layer 2): the ONLY
        condition under which a cache-invisible PG-open row is stamped 'venue_present'
        (positive verification) rather than left in orphan-close limbo. Uses the SAME
        tight freshness window as the FLAT gate — a stale present report is not trusted,
        because a position may have closed since (the OPEN→close race, inverted).
        """
        route = (
            str(venue or "").strip().upper(),
            str(account_id or "").strip(),
            str(position_mode or "").strip().upper(),
            str(instrument_id or "").strip(),
            str(direction or "").strip().lower(),
        )
        if (
            not all(route)
            or route[2] not in {"HEDGING", "NETTING"}
            or route[4] not in {"long", "short"}
        ):
            return False
        ts_ns = int(self._venue_present_confirmed_ns.get(route, 0) or 0)
        if ts_ns <= 0:
            return False
        return (self.clock.timestamp_ns() - ts_ns) <= self._orphan_flat_max_age_ns()

    def _resolve_instrument_id_for_symbol(self, symbol: str) -> "InstrumentId | None":
        """
        Best-effort resolution of a PG logical symbol (e.g. ``ETHUSDT``/``ETH``) to a
        cached ``InstrumentId`` (e.g. ``ETHUSDT-PERP.BINANCE``), preferring USDT-margined
        perps. Returns None when no cached instrument matches (caller then skips — never
        closes without a resolvable, confirmed instrument).
        """
        normalizer = _import_normalize_symbol()

        def _norm(value: str) -> str:
            if normalizer is not None:
                try:
                    return normalizer(value)
                except Exception:
                    pass
            raw = str(value or "").upper().strip()
            if "." in raw:
                raw = raw.split(".", 1)[0]
            if "-" in raw:
                raw = raw.split("-", 1)[0]
            if raw.endswith("USDT"):
                raw = raw[:-4]
            return raw

        # R1 F2: score by the container's account type so a SPOT orphan never resolves
        # to the futures (-PERP) leg (and vice versa) on a dual/commingled cache — a
        # wrong-leg FLAT could otherwise release a still-open position's row. Each live
        # container runs a single account type (self.config.account_type).
        account_type = str(getattr(self.config, "account_type", "") or "").lower()
        is_spot = "spot" in account_type

        def _score(iid_text: str) -> int:
            text = iid_text.upper()
            is_perp = "USDT-PERP" in text
            is_spot_usdt = text.endswith("USDT.BINANCE")
            if is_spot:
                # Spot container: prefer spot USDT pairs; strongly DISfavor a perp leg.
                if is_spot_usdt:
                    return 400
                if is_perp:
                    return 50
                if "USDT" in text:
                    return 200
                return 10
            # Futures (or unspecified → preserve prior futures-fleet behaviour): prefer -PERP.
            if is_perp:
                return 400
            if is_spot_usdt:
                return 300
            if "USDT" in text:
                return 200
            return 10

        try:
            target = _norm(str(symbol))
            candidates: list[tuple[Any, str]] = []
            for instrument in self.cache.instruments():
                iid_str = str(instrument.id)
                if _norm(iid_str) == target:
                    candidates.append((instrument.id, iid_str))
            if not candidates:
                return None
            candidates.sort(key=lambda item: _score(item[1]), reverse=True)
            return candidates[0][0]
        except Exception as exc:
            self.log.warning(f"[NUIBridge] instrument resolution failed for {symbol!r}: {exc}")
            return None

    def _resolve_instrument_id_exact(self, instrument_id: str) -> "InstrumentId | None":
        """Resolve only an exact canonical InstrumentId already in the cache."""
        expected = str(instrument_id or "").strip()
        if not expected:
            return None
        try:
            matches = [
                instrument.id
                for instrument in self.cache.instruments()
                if str(getattr(instrument, "id", "") or "") == expected
            ]
        except Exception as exc:
            self.log.warning(
                f"[NUIBridge] exact instrument resolution failed for {expected!r}: {exc}",
            )
            return None
        return matches[0] if len(matches) == 1 else None

    def _maybe_trigger_orphan_close_on_flat(self, report) -> None:
        """
        Event-driven close (R1 F1): when a per-instrument FLAT we SOLICITED for
        orphan-close lands, run a reconciliation cycle NOW so the close consumes a
        FRESH confirmation (within the tight max-age) instead of waiting a full recon
        interval — by which point the confirmation would be stale and the row would
        never close. Re-entrancy is bounded: `_run_reconciliation_cycle` is a no-op
        while a cycle is already running, and the solicitation marker is cleared so a
        duplicate FLAT report cannot re-trigger.
        """
        try:
            row = self._position_status_report_to_row(report)
            route = (
                str(row.get("venue") or "").strip().upper(),
                str(row.get("account_id") or "").strip(),
                str(row.get("position_mode") or "").strip().upper(),
                str(row.get("instrument_id") or "").strip(),
            )
            if not all(route) or route[2] not in {"HEDGING", "NETTING"}:
                return
            # Only a freshly-confirmed FLAT that we requested via the orphan path.
            if route not in self._venue_flat_confirmed_ns:
                return
            requested_ns = int(self._last_flat_report_request_ns.get(route, 0) or 0)
            if requested_ns <= 0:
                return
            if (self.clock.timestamp_ns() - requested_ns) > self._orphan_flat_max_age_ns():
                return  # solicitation too old — a routine flat, not an active orphan wait
            # Consume the solicitation so repeated FLAT reports don't re-trigger.
            self._last_flat_report_request_ns.pop(route, None)
            self._run_reconciliation_cycle()
        except Exception as exc:
            self.log.warning(f"[NUIBridge] orphan-close FLAT trigger failed: {exc}")

    def _request_venue_position_report(
        self,
        instrument_id: "InstrumentId",
        *,
        expected_route: tuple[str, str, str, str],
    ) -> None:
        """
        Request a fresh per-instrument venue position report via the NT-core
        ``ExecEngine.generate_position_report`` endpoint. The report is published to
        ``reports.execution.{venue}.{symbol}`` and captured by ``_on_execution_report``.
        Throttled by exact expected venue/account/mode/instrument route. The
        legacy command itself cannot target an account, so only a response with
        the same exact route can consume the solicitation marker.
        """
        try:
            now_ns = self.clock.timestamp_ns()
            iid_key = str(instrument_id)
            route_key = tuple(str(value or "").strip() for value in expected_route)
            if (
                len(route_key) != 4
                or not all(route_key)
                or route_key[2].upper() not in {"HEDGING", "NETTING"}
                or route_key[3] != iid_key
            ):
                return
            route_key = (
                route_key[0].upper(),
                route_key[1],
                route_key[2].upper(),
                route_key[3],
            )
            cooldown_ns = int(
                max(0, int(getattr(self.config, "recon_native_trigger_cooldown_ms", 3000) or 0))
                * 1_000_000,
            )
            last_ns = int(self._last_flat_report_request_ns.get(route_key, 0) or 0)
            if cooldown_ns and (now_ns - last_ns) < cooldown_ns:
                return
            trader_id_raw = getattr(self, "trader_id", None)
            if trader_id_raw is None:
                return
            command = GeneratePositionStatusReports(
                instrument_id=instrument_id,
                start=None,
                end=None,
                command_id=UUID4(),
                ts_init=now_ns,
            )
            self._msgbus.send(endpoint="ExecEngine.generate_position_report", msg=command)
            self._last_flat_report_request_ns[route_key] = now_ns
        except Exception as exc:
            self.log.warning(
                f"[NUIBridge] venue position-report request failed for {instrument_id}: {exc}",
            )

    def _native_snapshot_is_fresh(self, venue_positions: list[dict[str, Any]] | None) -> bool:
        now_ns = self.clock.timestamp_ns()
        scoped_timestamps = getattr(self, "_native_mass_status_ts_by_scope", {})
        scopes = {
            tuple(row.get("_native_mass_scope") or ())
            for row in (venue_positions or [])
            if isinstance(row, Mapping) and row.get("_native_mass_scope")
        }
        if scopes:
            timestamps = [int(scoped_timestamps.get(scope, 0) or 0) for scope in scopes]
            ts_ns = min(timestamps) if timestamps and all(timestamps) else 0
        else:
            ts_ns = int(self._native_mass_status_ts_ns or self._native_position_reports_ts_ns or 0)
        if ts_ns <= 0:
            return False
        max_age_ns = int(
            max(1, int(getattr(self.config, "recon_native_snapshot_max_age_secs", 120) or 120))
            * 1_000_000_000,
        )
        return (now_ns - ts_ns) <= max_age_ns

    def _publish_venue_positions_snapshot(self, venue_positions: list[dict[str, Any]] | None) -> None:
        ts_ms = int(self.clock.timestamp_ns() // 1_000_000)
        if venue_positions is None:
            self._pg_notify("VENUE_POSITIONS_SNAPSHOT", {
                "strategy_id": self._strategy_id,
                "venue": getattr(self.config, "venue", "binance"),
                "account_type": getattr(self.config, "account_type", "futures"),
                "ts_ms": ts_ms,
                "available": False,
            })
            return

        max_positions = 50
        pos_rows = []
        for row in venue_positions[:max_positions]:
            if not isinstance(row, dict):
                continue
            pos_rows.append({
                "client_id": row.get("client_id"),
                "venue": row.get("venue"),
                "account_id": row.get("account_id"),
                "position_mode": row.get("position_mode"),
                "instrument_id": row.get("instrument_id"),
                "nt_position_id": row.get("nt_position_id"),
                "venue_symbol": row.get("venue_symbol"),
                "logical_symbol": row.get("logical_symbol"),
                "direction": row.get("direction"),
                "position_side": row.get("position_side"),
                "quantity": str(row.get("quantity", "")),
                "entry_price": str(row.get("entry_price", "")),
                "mark_price": str(row.get("mark_price", "")),
                "unrealized_pnl": str(row.get("unrealized_pnl", "")),
                "account_type": row.get("account_type"),
            })
        self._pg_notify("VENUE_POSITIONS_SNAPSHOT", {
            "strategy_id": self._strategy_id,
            "venue": getattr(self.config, "venue", "binance"),
            "account_type": getattr(self.config, "account_type", "futures"),
            "ts_ms": ts_ms,
            "available": True,
            "positions_total": len(venue_positions),
            "positions_truncated": len(venue_positions) > max_positions,
            "positions": pos_rows,
        })

    def _snapshot_native_venue_positions(self) -> list[dict[str, Any]]:
        rows = list(self._native_position_reports.values())
        rows.sort(key=lambda row: (str(row.get("logical_symbol", "")), str(row.get("direction", ""))))
        return rows

    def _position_status_report_to_row(self, report: PositionStatusReport) -> dict[str, Any]:
        normalizer = _import_normalize_symbol()
        iid_str = str(getattr(report, "instrument_id", "") or "")
        venue_symbol = str(getattr(getattr(report, "instrument_id", None), "symbol", "") or "")
        venue_obj = getattr(getattr(report, "instrument_id", None), "venue", None)
        venue = str(getattr(venue_obj, "value", None) or venue_obj or "").strip().upper()
        if not venue and "." in iid_str:
            venue = iid_str.rsplit(".", 1)[-1].strip().upper()
        logical_symbol = normalizer(venue_symbol or iid_str) if normalizer else iid_str
        side_raw = str(getattr(report, "position_side", "") or "").lower()
        if "short" in side_raw:
            direction = "short"
        elif "flat" in side_raw:
            direction = "flat"
        else:
            direction = "long"
        signed_qty = Decimal(str(getattr(report, "signed_decimal_qty", "0") or "0"))
        quantity = abs(signed_qty)
        avg_px_open = getattr(report, "avg_px_open", None)
        entry_price = str(avg_px_open) if avg_px_open is not None else "0"
        return {
            "instrument_id": iid_str,
            "venue": venue,
            "account_id": str(getattr(report, "account_id", "") or "").strip(),
            "position_mode": str(getattr(self.config, "oms_type", "") or "").strip().upper(),
            "venue_symbol": venue_symbol or iid_str.split(".", 1)[0],
            "logical_symbol": logical_symbol,
            "direction": direction,
            "position_side": side_raw,
            "quantity": str(quantity),
            "signed_quantity": str(signed_qty),
            "entry_price": entry_price,
            "mark_price": None,
            "unrealized_pnl": None,
            "account_type": getattr(self.config, "account_type", "futures"),
            "ts_event_ns": int(getattr(report, "ts_last", 0) or getattr(report, "ts_init", 0) or 0),
        }

    def _capture_native_position_report(
        self,
        report: PositionStatusReport,
        *,
        mass_scope: tuple[str, str, str, str] | None = None,
    ) -> None:
        row = dict(self._position_status_report_to_row(report))
        if mass_scope is not None:
            row["client_id"] = mass_scope[0]
            row["_native_mass_scope"] = mass_scope
        if str(row.get("logical_symbol", "")).upper() in _STABLECOIN_LOGICAL_SYMBOLS:
            return  # quote-currency cash, not a position; see _STABLECOIN_LOGICAL_SYMBOLS
        venue = str(row.get("venue") or "").strip().upper()
        account_id = str(row.get("account_id") or "").strip()
        position_mode = str(row.get("position_mode") or "").strip().upper()
        instrument_id = str(row.get("instrument_id") or "").strip()
        direction = str(row.get("direction") or "").lower() or "long"
        if (
            not venue
            or not account_id
            or position_mode not in {"HEDGING", "NETTING"}
            or not instrument_id
            or direction not in {"long", "short", "flat"}
        ):
            return
        scope = (venue, account_id, position_mode, instrument_id)
        now_ns = self.clock.timestamp_ns()
        if Decimal(str(row["quantity"])) == 0:
            # A flat report applies only to this exact broker/account/mode/
            # instrument route. Pop both hedge sides inside that scope without
            # touching the same instrument on another route.
            keys_to_remove = [
                k for k in self._native_position_reports if k[:4] == scope
            ]
            for k in keys_to_remove:
                self._native_position_reports.pop(k, None)
            for k in [k for k in self._venue_present_confirmed_ns if k[:4] == scope]:
                self._venue_present_confirmed_ns.pop(k, None)
            self._venue_flat_confirmed_ns[scope] = now_ns
        else:
            try:
                resolver = getattr(self, "_resolve_nt_position_for_report", None)
                nt_position = resolver(report) if callable(resolver) else None
            except Exception:
                nt_position = None
            row["nt_position_id"] = str(
                getattr(nt_position, "id", "") or row.get("nt_position_id") or "",
            ).strip()
            row["nt_strategy_id"] = str(
                getattr(nt_position, "strategy_id", "") or "",
            ).strip()
            row["opening_order_id"] = str(
                getattr(nt_position, "opening_order_id", "") or "",
            ).strip()
            native_key = (*scope, direction)
            self._native_position_reports[native_key] = row
            self._venue_present_confirmed_ns[native_key] = now_ns
            self._venue_flat_confirmed_ns.pop(scope, None)
        self._native_position_reports_ts_ns = now_ns

    def _capture_native_mass_status(self, report: ExecutionMassStatus) -> bool:
        try:
            if type(report) is not ExecutionMassStatus:
                return False
            if type(report.client_id) is not ClientId:
                return False
            if type(report.venue) is not Venue:
                return False
            if type(report.account_id) is not AccountId:
                return False
            position_reports = report.position_reports
            if type(position_reports) is not dict:
                return False
            staged_children: list[PositionStatusReport] = []
            for instrument_id, reports in position_reports.items():
                if type(instrument_id) is not InstrumentId or type(reports) is not list:
                    return False
                for position_report in reports:
                    if type(position_report) is not PositionStatusReport:
                        return False
                    if type(position_report.account_id) is not AccountId:
                        return False
                    if type(position_report.instrument_id) is not InstrumentId:
                        return False
                    if position_report.account_id != report.account_id:
                        return False
                    if position_report.instrument_id != instrument_id:
                        return False
                    if position_report.instrument_id.venue != report.venue:
                        return False
                    staged_children.append(position_report)
        except Exception:
            return False

        client_id = str(report.client_id).strip()
        venue = str(report.venue).strip().upper()
        account_id = str(report.account_id).strip()
        position_mode = str(getattr(self.config, "oms_type", "") or "").strip().upper()
        if (
            not client_id
            or not venue
            or not account_id
            or position_mode not in {"HEDGING", "NETTING"}
        ):
            self.log.warning(
                "[NUIBridge] native mass-status route is incomplete/ambiguous; "
                "snapshot ignored without clearing prior account state",
            )
            return False
        mass_scope = (client_id, venue, account_id, position_mode)

        original_reports = self._native_position_reports
        original_present = self._venue_present_confirmed_ns
        original_flat = getattr(self, "_venue_flat_confirmed_ns", {})
        original_scoped_ts = self._native_mass_status_ts_by_scope
        original_reports_ts = self._native_position_reports_ts_ns
        original_mass_ts = self._native_mass_status_ts_ns
        self._native_position_reports = dict(original_reports)
        self._venue_present_confirmed_ns = dict(original_present)
        self._venue_flat_confirmed_ns = dict(original_flat)
        self._native_mass_status_ts_by_scope = dict(original_scoped_ts)

        try:
            # A mass-status is complete only for its explicit client/account route.
            # Replace that scope without erasing another account/client snapshot.
            keys_to_remove = []
            for key, existing in self._native_position_reports.items():
                existing_scope = tuple(existing.get("_native_mass_scope") or ())
                same_unscoped_route = (
                    not existing_scope
                    and str(existing.get("venue") or "").strip().upper() == venue
                    and str(existing.get("account_id") or "").strip() == account_id
                    and str(existing.get("position_mode") or "").strip().upper() == position_mode
                )
                if existing_scope == mass_scope or same_unscoped_route:
                    keys_to_remove.append(key)
            for key in keys_to_remove:
                self._native_position_reports.pop(key, None)
                self._venue_present_confirmed_ns.pop(key, None)

            for position_report in staged_children:
                NUIBridgeActor._capture_native_position_report(
                    self,
                    position_report,
                    mass_scope=mass_scope,
                )
            ts_ns = self.clock.timestamp_ns()
            self._native_mass_status_ts_ns = ts_ns
            self._native_position_reports_ts_ns = ts_ns
            self._native_mass_status_ts_by_scope[mass_scope] = ts_ns
        except Exception:
            self._native_position_reports = original_reports
            self._venue_present_confirmed_ns = original_present
            self._venue_flat_confirmed_ns = original_flat
            self._native_mass_status_ts_by_scope = original_scoped_ts
            self._native_position_reports_ts_ns = original_reports_ts
            self._native_mass_status_ts_ns = original_mass_ts
            return False
        return True

    def _resolve_nt_position_for_report(self, report: PositionStatusReport):
        venue_position_id = getattr(report, "venue_position_id", None)
        if venue_position_id is not None:
            try:
                pos = self.cache.position(venue_position_id)
            except Exception:
                pos = None
            if pos is not None:
                return pos

        try:
            candidates = list(self.cache.positions_open(instrument_id=report.instrument_id))
        except Exception:
            candidates = []
        if not candidates:
            return None

        nt_strategy_id = str(getattr(self, "_last_seen_nt_strategy_id", "") or "")
        same_strategy = [
            pos for pos in candidates
            if str(getattr(pos, "strategy_id", "") or "") in {self._strategy_id, nt_strategy_id}
        ]
        if len(same_strategy) == 1:
            return same_strategy[0]
        if len(same_strategy) > 1:
            candidates = same_strategy

        target_qty = Decimal(str(getattr(report, "signed_decimal_qty", "0") or "0"))
        for pos in candidates:
            try:
                if pos.signed_decimal_qty() == target_qty:
                    return pos
            except Exception:
                continue
        return candidates[0] if len(candidates) == 1 else None

    def _update_live_trade_from_position_report(self, report: PositionStatusReport) -> None:
        row = self._position_status_report_to_row(report)
        nt_position = self._resolve_nt_position_for_report(report)
        nt_position_id = str(getattr(nt_position, "id", "") or "")
        nt_strategy_id = str(getattr(nt_position, "strategy_id", "") or "")
        opening_order_id = str(getattr(nt_position, "opening_order_id", "") or "")
        NUIBridgeActor._update_live_trade_from_native_row(
            self,
            row,
            nt_position_id=nt_position_id,
            nt_strategy_id=nt_strategy_id,
            opening_order_id=opening_order_id,
        )

    def _update_live_trade_from_native_row(
        self,
        row: Mapping[str, Any],
        *,
        nt_position_id: str = "",
        nt_strategy_id: str = "",
        opening_order_id: str = "",
    ) -> None:
        if not self._pg_available:
            return

        direction = str(row.get("direction") or "").lower()
        venue = str(row.get("venue") or "").strip().upper()
        account_id = str(row.get("account_id") or "").strip()
        position_mode = str(row.get("position_mode") or "").strip().upper()
        instrument_id = str(row.get("instrument_id") or "").strip()
        if (
            direction not in {"long", "short"}
            or not nt_position_id
            or not nt_strategy_id
            or not opening_order_id
            or not venue
            or not account_id
            or position_mode not in {"HEDGING", "NETTING"}
            or not instrument_id
        ):
            return
        pos_dir = -1 if direction == "short" else 1

        def _optional_decimal(value: Any) -> Decimal | None:
            if value is None or value == "":
                return None
            return Decimal(str(value))

        mark_price = _optional_decimal(row.get("mark_price"))
        unrealized_pnl = _optional_decimal(row.get("unrealized_pnl"))
        params = {
            "qty": float(Decimal(str(row["quantity"]))),
            "entry_price": Decimal(str(row["entry_price"])),
            "mark_price": mark_price,
            "unrealized_pnl": unrealized_pnl,
            "pos_dir": pos_dir,
            "strategy_id": self._strategy_id,
            "venue": venue,
            "account_id": account_id,
            "position_mode": position_mode,
            "instrument_id": instrument_id,
            "nt_position_id": nt_position_id,
            "nt_strategy_id": nt_strategy_id,
            "opening_order_id": opening_order_id,
        }

        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    WITH exact_target AS (
                        SELECT min(id) AS id
                        FROM live_trades
                        WHERE strategy_id = %(strategy_id)s
                          AND venue = %(venue)s
                          AND account_id = %(account_id)s
                          AND declared_position_mode = %(position_mode)s
                          AND position_mode_source = 'runner_config'
                          AND instrument_id = %(instrument_id)s
                          AND nt_position_id = %(nt_position_id)s
                          AND pos_dir = %(pos_dir)s
                          AND nt_strategy_id = %(nt_strategy_id)s
                          AND opening_order_id = %(opening_order_id)s
                          AND status = 'open'
                        HAVING count(*) = 1
                    )
                    UPDATE live_trades
                    SET qty = %(qty)s,
                        qty_num = %(qty)s,
                        entry_price = %(entry_price)s,
                        entry_price_num = %(entry_price)s,
                        current_price = COALESCE(%(mark_price)s, current_price),
                        current_price_num = COALESCE(%(mark_price)s, current_price_num),
                        upnl_usdt = COALESCE(%(unrealized_pnl)s, upnl_usdt),
                        upnl_usdt_num = COALESCE(%(unrealized_pnl)s, upnl_usdt_num),
                        last_price_ts = CASE
                            WHEN %(mark_price)s IS NOT NULL OR %(unrealized_pnl)s IS NOT NULL
                            THEN now()
                            ELSE last_price_ts
                        END,
                        recon_status = 'confirmed',
                        recon_ts = now()
                    WHERE id IN (SELECT id FROM exact_target)
                    """,
                    params,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] native position report PG update failed: {exc}")
            self._reconnect_pg()

    def _replay_cached_native_positions_to_pg(self) -> None:
        if not self._pg_available:
            return
        for row in list(self._native_position_reports.values()):
            try:
                NUIBridgeActor._update_live_trade_from_native_row(
                    self,
                    row,
                    nt_position_id=str(row.get("nt_position_id") or "").strip(),
                    nt_strategy_id=str(row.get("nt_strategy_id") or "").strip(),
                    opening_order_id=str(row.get("opening_order_id") or "").strip(),
                )
            except Exception as exc:
                self.log.warning(f"[NUIBridge] cached native position replay failed: {exc}")

    def _sync_venue_mark_upnl_from_row(self, row: Mapping[str, Any]) -> int:
        """Persist Binance mark/uPnL only when DB basis already matches venue.

        Binance futures `positionRisk` exposes aggregate account uPnL. That is
        safe for a strategy row only after reconciliation has already converged
        the row's aggregate qty and weighted entry to the same venue aggregate.
        If a future shared-symbol case has only a partial strategy position, the
        qty/entry guard below skips the update instead of assigning full account
        uPnL to that strategy.
        """
        if not self._pg_available:
            return 0

        mark_price_raw = row.get("mark_price")
        upnl_raw = row.get("unrealized_pnl")
        if mark_price_raw is None or upnl_raw is None:
            return 0

        direction = str(row.get("direction") or "").lower()
        if direction == "flat":
            return 0
        pos_dir = -1 if direction == "short" else 1
        strategy_id = str(getattr(self, "_strategy_id", "") or "").strip()
        venue = str(row.get("venue") or "").strip().upper()
        account_id = str(row.get("account_id") or "").strip()
        position_mode = str(row.get("position_mode") or "").strip().upper()
        instrument_id = str(row.get("instrument_id") or "").strip()
        nt_position_id = str(row.get("nt_position_id") or "").strip()
        nt_strategy_id = str(row.get("nt_strategy_id") or "").strip()
        opening_order_id = str(row.get("opening_order_id") or "").strip()
        if (
            not strategy_id
            or not venue
            or not account_id
            or position_mode not in {"HEDGING", "NETTING"}
            or not instrument_id
            or not nt_position_id
            or not nt_strategy_id
            or not opening_order_id
        ):
            return 0

        try:
            qty = Decimal(str(row.get("quantity") or "0"))
            entry_price = Decimal(str(row.get("entry_price") or "0"))
            mark_price = Decimal(str(mark_price_raw))
            unrealized_pnl = Decimal(str(upnl_raw))
        except Exception:
            return 0
        if qty <= 0:
            return 0

        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    WITH exact_target AS (
                        SELECT min(id) AS id
                        FROM live_trades
                        WHERE strategy_id = %(strategy_id)s
                          AND venue = %(venue)s
                          AND account_id = %(account_id)s
                          AND declared_position_mode = %(position_mode)s
                          AND position_mode_source = 'runner_config'
                          AND instrument_id = %(instrument_id)s
                          AND nt_position_id = %(nt_position_id)s
                          AND pos_dir = %(pos_dir)s
                          AND nt_strategy_id = %(nt_strategy_id)s
                          AND opening_order_id = %(opening_order_id)s
                          AND status = 'open'
                        HAVING count(*) = 1
                    )
                    UPDATE live_trades
                    SET current_price = %(mark_price)s,
                        current_price_num = %(mark_price)s,
                        upnl_usdt = %(unrealized_pnl)s,
                        upnl_usdt_num = %(unrealized_pnl)s,
                        last_price_ts = now()
                    WHERE id IN (SELECT id FROM exact_target)
                      AND ABS(COALESCE(qty_num, qty, 0)::numeric - %(qty)s) <= 0.00000001
                      AND (
                          %(entry_price)s <= 0
                          OR ABS(COALESCE(entry_price_num, entry_price, 0)::numeric - %(entry_price)s) <= 0.00000001
                      )
                    """,
                    {
                        "strategy_id": strategy_id,
                        "venue": venue,
                        "account_id": account_id,
                        "position_mode": position_mode,
                        "instrument_id": instrument_id,
                        "nt_position_id": nt_position_id,
                        "nt_strategy_id": nt_strategy_id,
                        "opening_order_id": opening_order_id,
                        "pos_dir": pos_dir,
                        "qty": qty,
                        "entry_price": entry_price,
                        "mark_price": mark_price,
                        "unrealized_pnl": unrealized_pnl,
                    },
                )
                return int(cur.rowcount or 0)
        except Exception as exc:
            self.log.warning(f"[NUIBridge] venue mark/uPnL sync failed: {exc}")
            self._reconnect_pg()
            return 0

    def _venue_position_open_keys(
        self,
        venue_positions: list[dict[str, Any]],
    ) -> set[tuple[str, str]]:
        """Return account-wide nonzero venue position keys from a signed snapshot."""
        normalizer = _import_normalize_symbol()

        def _norm(value: Any) -> str:
            raw = str(value or "").upper().strip()
            if normalizer is not None:
                try:
                    raw = str(normalizer(raw) or raw).upper().strip()
                except Exception:
                    pass
            if "." in raw:
                raw = raw.split(".", 1)[0]
            if "-" in raw:
                raw = raw.split("-", 1)[0]
            if raw.endswith("USDT"):
                raw = raw[:-4]
            return raw

        keys: set[tuple[str, str]] = set()
        for row in venue_positions:
            if not isinstance(row, Mapping):
                continue
            try:
                qty = Decimal(str(row.get("quantity") or "0"))
            except Exception:
                continue
            if qty <= 0:
                continue
            direction = str(row.get("direction") or "").lower()
            if direction not in {"long", "short"}:
                side = str(row.get("position_side") or "").lower()
                direction = "short" if "short" in side or "sell" in side else "long"
            logical_symbol = _norm(
                row.get("logical_symbol")
                or row.get("venue_symbol")
                or row.get("symbol")
            )
            if logical_symbol:
                keys.add((logical_symbol, direction))
        return keys

    def _close_pg_rows_absent_from_venue_snapshot(
        self,
        venue_positions: list[dict[str, Any]],
        *,
        snapshot_ts_ns: int,
    ) -> int:
        """Fail closed: an account-wide snapshot cannot close journal rows.

        The legacy REST shape lacks the immutable venue/account/mode/instrument
        tuple required to prove which journal identity is absent.  It remains
        available for non-destructive telemetry only.
        """
        del venue_positions, snapshot_ts_ns
        return 0

    def _sync_venue_position_details_to_pg(self) -> int:
        if not self._pg_available:
            return 0

        fetch_position_details = _import_fetch_position_details()
        if fetch_position_details is None:
            return 0

        snapshot_ts_ns = self.clock.timestamp_ns()
        venue_positions = fetch_position_details(
            base_url=getattr(self.config, "binance_base_url", "") or None,
            account_type=getattr(self.config, "account_type", "futures"),
        )
        if venue_positions is None:
            return 0

        synced = 0
        for row in venue_positions:
            if isinstance(row, Mapping):
                synced += self._sync_venue_mark_upnl_from_row(row)
        closed = self._close_pg_rows_absent_from_venue_snapshot(
            venue_positions,
            snapshot_ts_ns=snapshot_ts_ns,
        )
        if closed:
            self.log.info(
                f"[NUIBridge] closed {closed} broker-absent PG open row(s) "
                f"from signed venue snapshot for {self._strategy_id}"
            )
        return synced

    def _project_cache_to_pg(self) -> dict[str, int]:
        """Project NT Cache positions to PG `live_trades` (write-through).

        WS-2 Stage 3b (2026-04-30). NT Cache is the source of truth for
        strategy-side state; PG is a downstream projection. This method is
        the *only* path that writes live_trades open/close transitions
        from a reconciliation cycle. It replaces the old OR-chain auto-adopt
        in `_apply_reconciliation_actions` and the hint-gated startup
        recovery in `_project_recovered_managed_positions_to_pg`.

        Behavior:
          • cache.positions_open(strategy_id=NT-internal) → list[Position]
          • PG live_trades open rows for self._strategy_id → list[dict]
          • For each cache position absent from PG:   INSERT (recon_status='cache_projected')
          • For each cache position with aggregate
            qty/entry drift:                          UPDATE qty/entry (recon_status='cache_qty_synced')
          • For each PG-open row absent from cache:    UPDATE status='closed'
                                                       (recon_status='cache_says_closed')

        Critically: this method NEVER consults `_fetch_recent_reconciled_closures`,
        venue snapshots, or `managed_keys`/`managed_symbols` heuristics. Cache
        is authoritative; PG follows. This is what eliminates the 2026-04-30
        re-latch loop where ZRO cycled adopt → close → re-adopt 7 times.

        Returns: summary dict with counts of `inserted`, `qty_synced`,
            `closed`, `race_recovered` (SLBT §6.1 NEW-1 race-guard
            recovered by an exact full-identity re-read after an INSERT race),
            and `verified` (open rows stamped 'cache_verified' this
            cycle — the steady-state clean-match transition stamp).
            If rolling back postgres/init/36_live_trades_unique_open.sql,
            revert this commit FIRST per postgres/rollback/
            36_live_trades_unique_open.rollback.sql operational note.
        """
        summary = {"inserted": 0, "qty_synced": 0, "closed": 0, "race_recovered": 0, "verified": 0, "venue_present": 0}
        _project_t0 = time.perf_counter()
        if not self._pg_available:
            return summary

        # 1. Cache-side truth — filter to this strategy via NT-internal id.
        # cache.positions_open(strategy_id=...) requires a StrategyId object,
        # not a str — passing a str raises TypeError on every call when
        # _last_seen_nt_strategy_id is populated, silently masking the
        # filtered branch and causing the bridge to misclassify positions.
        nt_strategy_id_obj: Optional[StrategyId] = getattr(
            self, "_last_seen_nt_strategy_id", None
        )
        try:
            if nt_strategy_id_obj is not None:
                cache_positions = list(
                    self.cache.positions_open(strategy_id=nt_strategy_id_obj)
                )
            else:
                cache_positions = list(self.cache.positions_open())
        except Exception as exc:
            self.log.warning(f"[NUIBridge] cache.positions_open() failed: {exc}")
            return summary

        # 2. PG-side current state for this strategy.
        #
        # NOTE: the dedupe sweep that used to live here as a separate
        # `_prepare_reconciliation_open_rows()` call has been moved INTO
        # the projection transaction below (CodeRabbit P1, c0fd5a1
        # review). The fetch reads pre-dedupe rows; the projection's
        # transaction body runs the dedupe UPDATEs as its first
        # cursor.execute() pair, so dedupe + project commit/rollback
        # together. Pre-fix the dedupe ran in autocommit=True and
        # committed independently — if the projection later blew up,
        # a partial dedupe stayed.
        #
        # Plan 14 S6: the canonical-projection shutdown-race reconcile was
        # removed (the CDC translator + the "position" table are deleted). The
        # shutdown-race case — a PositionClosed firing after the bridge stopped
        # on graceful shutdown — is now handled by the venue-truth orphan-close
        # pass below, which is strictly more authoritative (NT-core
        # ExecutionMassStatus against the exchange, gated on
        # `_native_mass_status_ts_ns > 0`) than the former event-stream mirror.
        try:
            pg_open = list(self._fetch_pg_open_trades(self._strategy_id))
        except Exception as exc:
            self.log.warning(f"[NUIBridge] fetch PG open trades failed: {exc}")
            return summary
        try:
            other_open_ranks = dict(self._fetch_other_strategy_open_trade_ranks(self._strategy_id))
        except Exception as exc:
            self.log.warning(f"[NUIBridge] fetch other strategy open ranks failed: {exc}")
            other_open_ranks = {}

        # 3. Build (logical_symbol, direction) keys for both sides.
        normalizer = _import_normalize_symbol()

        def _norm(value: Any) -> str:
            raw = str(value or "").upper().strip()
            if normalizer is not None:
                try:
                    raw = str(normalizer(raw) or raw).upper().strip()
                except Exception:
                    pass
            if raw.endswith("USDT"):
                raw = raw[:-4]
            return raw

        def _pos_key(pos: Any) -> tuple[str, str, dict[str, Any]]:
            iid = getattr(pos, "instrument_id", None)
            sym_obj = getattr(iid, "symbol", None)
            sym_value = getattr(sym_obj, "value", None) or sym_obj or str(iid or "")
            # Prefer iid.value when available (NT-core's InstrumentId carries
            # the canonical string in `.value`). Falls back to str(iid) for
            # custom types. Both production InstrumentId and test stubs work.
            iid_value = getattr(iid, "value", None) or str(iid or "")
            venue_obj = getattr(iid, "venue", None)
            venue = str(
                getattr(venue_obj, "value", None) or venue_obj or ""
            ).strip().upper()
            if not venue and "." in str(iid_value):
                venue = str(iid_value).rsplit(".", 1)[-1].strip().upper()
            logical = _norm(sym_value)
            side_raw = str(getattr(pos, "side", "") or "").lower()
            direction = "short" if "short" in side_raw or "sell" in side_raw else "long"
            try:
                qty = abs(Decimal(str(pos.signed_decimal_qty())))
            except Exception:
                try:
                    qty = abs(Decimal(str(getattr(pos, "quantity", "0") or "0")))
                except Exception:
                    qty = Decimal("0")
            entry_price = Decimal(str(getattr(pos, "avg_px_open", "0") or "0"))
            return logical, direction, {
                "qty": qty,
                "entry_price": entry_price,
                "nt_position_id": str(getattr(pos, "id", "") or ""),
                "instrument_id": str(iid_value or ""),
                "venue": venue,
                "account_id": str(getattr(pos, "account_id", "") or ""),
                "nt_strategy_id": str(getattr(pos, "strategy_id", "") or ""),
                "venue_symbol": str(sym_value or ""),
                "opening_order_id": str(getattr(pos, "opening_order_id", "") or ""),
            }

        # WS-2.1 audit (2026-05-01): the canonical ownership-marker set
        # is defined in strategies/shared/log_truth.py and imported above
        # as `_STRATEGY_PREFIX_TOKENS_CANONICAL`. log_truth is the single
        # source of truth so the L3 bridge filter and L4 strategy filters
        # cannot drift apart. Local alias preserved for symmetry with the
        # rest of this function and to flag intent at the call sites.
        # See docs/RECONCILIATION_ARCHITECTURE.md §13.
        _STRATEGY_PREFIX_TOKENS = _STRATEGY_PREFIX_TOKENS_CANONICAL

        def _has_strategy_prefix(pos_id: str) -> bool:
            """Fleet-wide ownership-marker check.

            TODO (CodeRabbit 2026-05-01, multi-strategy phantom risk):
            Two call sites use this with conflicting semantic needs:
              • Cache-projection rule (a) at the cache-iteration loop —
                wants PER-STRATEGY: an "ATV11-" id seen in S1-VD's cache
                (e.g. via NT-core native-report adoption) should be
                rejected by S1-VD's projector, not admitted as own.
              • Cross-strategy orphan detection in the PG-orphan-close
                loop — wants FLEET-WIDE: any strategy-prefix id is owned
                by SOME strategy, so not a NETTING-default phantom.
            Resolving requires a strategy_id-keyed token map (see
            ``_STRATEGY_PREFIX_TOKENS_CANONICAL`` notes in log_truth.py)
            and splitting this helper into rule-(a) vs orphan-detection
            variants. Deferred — log_truth rule (b) (PG live_trades
            membership) already provides per-strategy gating in practice
            and the bridge process is per-strategy-container, so the
            cross-strategy false-positive admit window is narrow.
            """
            if not pos_id:
                return False
            upper = pos_id.upper()
            return any(token in upper for token in _STRATEGY_PREFIX_TOKENS)

        def _pg_open_rank_key(row: Mapping[str, Any]) -> tuple[str, int]:
            rank_ts = row.get("rank_ts") or row.get("entry_ts") or row.get("created_ts") or ""
            return (str(rank_ts), int(row.get("id") or 0))

        declared_mode = str(getattr(self.config, "oms_type", "") or "").strip().upper()
        expected_nt_strategy_id = str(
            getattr(self, "_configured_nt_strategy_id", "")
            or nt_strategy_id_obj
            or ""
        )
        expected_order_tag = str(getattr(self, "_order_id_tag", "") or "").upper()

        def _projection_key(
            *,
            manager_strategy_id: object,
            nt_strategy_id: object,
            venue: object,
            account_id: object,
            position_mode: object,
            position_mode_source: object,
            instrument_id: object,
            cache_position_id: object,
            opening_client_order_id: object,
        ) -> tuple[str, str, str, str, str, str, str, str, str] | None:
            values = (
                str(manager_strategy_id or "").strip(),
                str(nt_strategy_id or "").strip(),
                str(venue or "").strip().upper(),
                str(account_id or "").strip(),
                str(position_mode or "").strip().upper(),
                str(position_mode_source or "").strip(),
                str(instrument_id or "").strip(),
                str(cache_position_id or "").strip(),
                str(opening_client_order_id or "").strip(),
            )
            if (
                any(not value for value in values)
                or values[4] not in {"HEDGING", "NETTING"}
                or values[5] != "runner_config"
            ):
                return None
            return values

        def _broker_identity_key(
            *,
            venue: object,
            account_id: object,
            position_mode: object,
            instrument_id: object,
            cache_position_id: object,
        ) -> tuple[str, str, str, str, str] | None:
            values = (
                str(venue or "").strip().upper(),
                str(account_id or "").strip(),
                str(position_mode or "").strip().upper(),
                str(instrument_id or "").strip(),
                str(cache_position_id or "").strip(),
            )
            if any(not value for value in values) or values[2] not in {"HEDGING", "NETTING"}:
                return None
            return values

        def _duplicate_owner_key(row: Mapping[str, Any]) -> tuple[str, str, str, str, str, str] | None:
            if _projection_key(
                manager_strategy_id=row.get("strategy_id"),
                nt_strategy_id=row.get("nt_strategy_id"),
                venue=row.get("venue"),
                account_id=row.get("account_id"),
                position_mode=row.get("declared_position_mode"),
                position_mode_source=row.get("position_mode_source"),
                instrument_id=row.get("instrument_id"),
                cache_position_id=row.get("nt_position_id"),
                opening_client_order_id=row.get("opening_order_id"),
            ) is None:
                return None
            if str(row.get("position_mode_source") or "").strip() != "runner_config":
                return None
            return (
                str(row.get("venue") or "").strip().upper(),
                str(row.get("account_id") or "").strip(),
                str(row.get("declared_position_mode") or "").strip().upper(),
                str(row.get("instrument_id") or "").strip(),
                str(row.get("nt_position_id") or "").strip(),
                str(row.get("opening_order_id") or "").strip(),
            )

        # Identity-bearing cache projection uses only the complete immutable
        # scope.  The coarse symbol/direction index is retained exclusively for
        # the legacy non-identity orphan-close lane below.
        pg_index: dict[
            tuple[str, str, str, str, str, str, str, str, str],
            list[dict[str, Any]],
        ] = {}
        pg_orphan_index: dict[tuple[str, str], list[dict[str, Any]]] = {}
        pg_incomplete_coarse_keys: set[tuple[str, str]] = set()
        pg_broker_identity_keys: set[tuple[str, str, str, str, str]] = set()
        for row in pg_open:
            try:
                symbol = str(row.get("symbol") or "").upper().strip()
                pos_dir = int(row.get("pos_dir") or 1)
                direction = "long" if pos_dir >= 1 else "short"
                if not symbol:
                    continue
                coarse_key = (symbol, direction)
                pg_orphan_index.setdefault(coarse_key, []).append(row)
                exact_key = _projection_key(
                    manager_strategy_id=row.get("strategy_id"),
                    nt_strategy_id=row.get("nt_strategy_id"),
                    venue=row.get("venue"),
                    account_id=row.get("account_id"),
                    position_mode=row.get("declared_position_mode"),
                    position_mode_source=row.get("position_mode_source"),
                    instrument_id=row.get("instrument_id"),
                    cache_position_id=row.get("nt_position_id"),
                    opening_client_order_id=row.get("opening_order_id"),
                )
                if (
                    exact_key is not None
                ):
                    pg_index.setdefault(exact_key, []).append(row)
                    broker_key = _broker_identity_key(
                        venue=row.get("venue"),
                        account_id=row.get("account_id"),
                        position_mode=row.get("declared_position_mode"),
                        instrument_id=row.get("instrument_id"),
                        cache_position_id=row.get("nt_position_id"),
                    )
                    if broker_key is not None:
                        pg_broker_identity_keys.add(broker_key)
                else:
                    pg_incomplete_coarse_keys.add(coarse_key)
            except Exception as exc:
                self.log.warning(f"[NUIBridge] pg row key build failed: {exc}")

        cache_index: dict[
            tuple[str, str, str, str, str, str, str, str, str],
            dict[str, Any],
        ] = {}
        cache_orphan_keys: set[tuple[str, str]] = set()
        for pos in cache_positions:
            try:
                logical, direction, payload = _pos_key(pos)
                if not logical:
                    continue
                # WS-2 Stage 3 (2026-05-01 fix): NT Cache contains one Position
                # per non-zero spot asset balance, including stablecoin cash
                # (USDC, USDT, USDTUSD, etc.). The Stage 3a guard at
                # `_capture_native_position_report` only filters the bridge's
                # local `_native_position_reports` dict — NT Cache populates
                # independently. Filter again here so stablecoins never
                # become live_trades rows. See _STABLECOIN_LOGICAL_SYMBOLS.
                if logical.upper() in _STABLECOIN_LOGICAL_SYMBOLS:
                    continue
                # WS-2.1 (2026-05-01) — log-truth filter. Replaces the
                # NETTING-default-only skip from commit 9b03c6d. See
                # docs/RECONCILIATION_ARCHITECTURE.md §13 and the migration
                # plan in docs/LOG_TRUTH_MIGRATION_PLAN.md (Stage 2).
                #
                # Project this cache position to PG IFF:
                #   (a) nt_position_id carries a known strategy prefix —
                #       i.e. THIS strategy opened the position, so the cache
                #       entry is authoritative even if the log hasn't caught
                #       up yet (just-opened race window).
                #     OR
                #   (b) (logical, direction) is already in PG live_trades for
                #       this strategy — i.e. the log says this is ours, so a
                #       NETTING-default cache id is a legitimate post-restart
                #       venue rediscovery (AT-V11 fresh-boot scenario).
                #
                # Otherwise SKIP: NETTING-default id with no log entry is the
                # signature of cross-strategy phantom adoption (the 2026-05-01
                # AT_V11→S1_VD DOGE-PERP leak). This is the bridge-layer
                # enforcement of the log-truth principle.
                nt_pos_id = str(payload.get("nt_position_id") or "")
                opening_order_id = str(payload.get("opening_order_id") or "")
                if opening_order_id and NUIBridgeActor._is_foreign_tagged_client_order(
                    self,
                    opening_order_id,
                ):
                    self.log.warning(
                        f"[NUIBridge] log-truth skip foreign cache position: "
                        f"nt_position_id={nt_pos_id!r} logical={logical} "
                        f"dir={direction}; opening_order_id={opening_order_id!r} "
                        f"belongs to a sibling strategy"
                    )
                    continue
                coarse_key = (logical.upper(), direction)
                exact_key = _projection_key(
                    manager_strategy_id=self._strategy_id,
                    nt_strategy_id=payload.get("nt_strategy_id"),
                    venue=payload.get("venue"),
                    account_id=payload.get("account_id"),
                    position_mode=declared_mode,
                    position_mode_source="runner_config",
                    instrument_id=payload.get("instrument_id"),
                    cache_position_id=nt_pos_id,
                    opening_client_order_id=opening_order_id,
                )
                broker_key = _broker_identity_key(
                    venue=payload.get("venue"),
                    account_id=payload.get("account_id"),
                    position_mode=declared_mode,
                    instrument_id=payload.get("instrument_id"),
                    cache_position_id=nt_pos_id,
                )
                if (
                    exact_key not in pg_index
                    and (
                        coarse_key in pg_incomplete_coarse_keys
                        or broker_key in pg_broker_identity_keys
                    )
                ):
                    # Never create a second open record over an existing
                    # symbol/direction row whose immutable scope is incomplete
                    # or different.  Coarse membership suppresses destructive
                    # close only; it cannot authorize identity mutation.
                    cache_orphan_keys.add(coarse_key)
                    self.log.warning(
                        f"[NUIBridge] cache projection quarantined for {logical} "
                        f"{direction}: an open journal row exists but its exact "
                        f"identity scope does not match",
                    )
                    continue
                identity_complete = (
                    exact_key is not None
                    and expected_nt_strategy_id
                    and payload.get("nt_strategy_id") == expected_nt_strategy_id
                    and expected_order_tag
                    and _extract_nt_client_order_tag(opening_order_id)
                    == expected_order_tag
                )
                # A locally tagged order is routing evidence, not position
                # ownership proof.  Rule (a) still requires a canonical
                # strategy/recovery PositionId marker; a NETTING-default id
                # can be admitted only through an existing journal row.
                rule_a_pass = bool(identity_complete and _has_strategy_prefix(nt_pos_id))
                rule_b_pass = exact_key in pg_index if exact_key is not None else False
                if not (rule_a_pass or rule_b_pass):
                    self.log.warning(
                        f"[NUIBridge] log-truth skip foreign cache position: "
                        f"nt_position_id={nt_pos_id!r} logical={logical} "
                        f"dir={direction}; incomplete/non-local identity (rule a) "
                        f"and no exact open journal scope (rule b)",
                    )
                    continue
                if exact_key is None:
                    continue
                payload["logical_symbol"] = logical
                payload["direction"] = direction
                cache_index[exact_key] = payload
                cache_orphan_keys.add(coarse_key)
            except Exception as exc:
                self.log.warning(f"[NUIBridge] cache position key build failed: {exc}")

        # 4. Issue SQL: dedupe → INSERT new → UPDATE drift → CLOSE orphans.
        # Wrap the whole multi-statement DML in an explicit transaction so
        # a failure mid-loop does not leave PG with a partial projection,
        # AND so the dedupe sweep (4-pre, see below) commits/rolls-back
        # alongside the projection rather than independently. CodeRabbit
        # P1 (c0fd5a1 review): pre-fix the dedupe ran in autocommit=True
        # via _prepare_reconciliation_open_rows() at the top of this
        # method and committed on its own — leaving partial rewrites if
        # the projection later blew up.
        #
        # CONCURRENCY (2026-06-21): hold _pg_lock for the WHOLE autocommit=False
        # transaction so a tick write on the event-loop thread cannot land inside it
        # (the stuck idle-in-transaction / fleet quote_snapshots lock-contention root
        # cause). getattr() below cannot raise, so there is no lock-leak window before
        # the try/finally that releases it.
        self._pg_lock.acquire()
        old_autocommit = getattr(self._pg_conn, "autocommit", True)
        try:
            if old_autocommit:
                try:
                    self._pg_conn.rollback()
                except Exception:
                    pass
                self._pg_conn.autocommit = False
            # 4-pre. Dedupe sweep — runs INSIDE the projection
            # transaction (autocommit=False already set above) so its
            # writes commit/rollback with the rest. _prepare_reconciliation
            # _open_rows opens its own cursor on the same connection, so
            # SQL it emits joins this transaction.
            #
            # If the dedupe fails we MUST NOT proceed to the projection
            # writes: a half-de-duped table is exactly the state the
            # dedupe is meant to clean up, and committing projection
            # rows on top of it would compound the inconsistency. The
            # outer except below rolls the transaction back, calls
            # _reconnect_pg, and returns summary unchanged.
            self._prepare_reconciliation_open_rows(self._strategy_id)

            with self._pg_conn.cursor() as cur:
                # 4a. Cache → PG: INSERT new, UPDATE aggregate position drift
                for key, payload in cache_index.items():
                    logical = str(payload["logical_symbol"])
                    direction = str(payload["direction"])
                    if key not in pg_index:
                        # INSERT new managed position from Cache truth
                        side = "buy" if direction == "long" else "sell"
                        pos_dir = 1 if direction == "long" else -1
                        qty = float(payload["qty"])
                        entry_price = payload["entry_price"]
                        mode_source = "runner_config"
                        # SLBT §6.1 NEW-1: ON CONFLICT path closes the
                        # TOCTOU race between this INSERT (cache snapshot)
                        # and pg_trade_writer.py:218 (strategy-fill INSERT
                        # advisory-locked only on nt_position_id). The unique
                        # partial index uniq_live_trades_open
                        # (postgres/init/36_live_trades_unique_open.sql)
                        # makes the second INSERT atomically do nothing. A
                        # conflict is adopted only after an exact nine-field
                        # identity re-read proves one winner; that winner may
                        # then receive non-identity cache quantity telemetry.
                        cur.execute(
                            """
                            INSERT INTO live_trades
                                (strategy_id, symbol, venue, side, pos_dir,
                                 entry_price, entry_price_num, qty, qty_num,
                                 status, recon_status, recon_ts,
                                 entry_ts, reason, nt_position_id, direction,
                                 opening_order_id, account_id,
                                 declared_position_mode, position_mode_source,
                                 instrument_id, nt_strategy_id)
                            VALUES (%s, %s, %s, %s, %s,
                                    %s, %s, %s, %s,
                                    'open', 'cache_projected', now(),
                                    now(), 'Position recorded from live engine state',
                                    %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT DO NOTHING
                            RETURNING (xmax = 0) AS was_insert
                            """,
                            (
                                self._strategy_id, logical, payload["venue"], side, pos_dir,
                                entry_price, entry_price, qty, qty,
                                payload["nt_position_id"], direction,
                                payload["opening_order_id"] or None,
                                payload["account_id"] or None,
                                declared_mode,
                                mode_source,
                                payload["instrument_id"] or None,
                                payload["nt_strategy_id"] or None,
                            ),
                        )
                        row = cur.fetchone()
                        if row is not None:
                            if row[0]:
                                summary["inserted"] += 1
                        else:
                            cur.execute(
                                """
                                SELECT min(id) AS id
                                FROM live_trades
                                WHERE strategy_id = %s
                                  AND nt_strategy_id = %s
                                  AND venue = %s
                                  AND account_id = %s
                                  AND declared_position_mode = %s
                                  AND position_mode_source = %s
                                  AND instrument_id = %s
                                  AND nt_position_id = %s
                                  AND opening_order_id = %s
                                  AND status = 'open'
                                HAVING count(*) = 1
                                """,
                                (
                                    self._strategy_id,
                                    payload["nt_strategy_id"],
                                    payload["venue"],
                                    payload["account_id"],
                                    declared_mode,
                                    mode_source,
                                    payload["instrument_id"],
                                    payload["nt_position_id"],
                                    payload["opening_order_id"],
                                ),
                            )
                            winner = cur.fetchone()
                            if winner is not None:
                                cur.execute(
                                    """
                                    UPDATE live_trades
                                    SET qty = %s,
                                        qty_num = %s,
                                        recon_status = 'cache_race_recovered',
                                        recon_ts = now()
                                    WHERE id = %s AND status = 'open'
                                    """,
                                    (qty, qty, winner[0]),
                                )
                                if cur.rowcount > 0:
                                    summary["race_recovered"] += 1
                    else:
                        # UPDATE aggregate qty/entry if drift > tolerance.
                        # The exact-scope index is a list defensively; a valid
                        # complete-scope uniqueness constraint should make this
                        # one row.
                        pg_row = pg_index[key][0]
                        broker_key = _duplicate_owner_key(pg_row)
                        other_rank = other_open_ranks.get(broker_key)
                        if other_rank and _pg_open_rank_key(other_rank) > _pg_open_rank_key(pg_row):
                            self.log.warning(
                                f"[NUIBridge] skip cache sync for stale duplicate owner: "
                                f"{self._strategy_id} {logical} {direction} row_id={pg_row.get('id')} "
                                f"newer_owner={other_rank.get('strategy_id')} "
                                f"newer_row_id={other_rank.get('id')}"
                            )
                            continue
                        try:
                            pg_qty = abs(Decimal(str(pg_row.get("qty") or "0")))
                            cache_qty = payload["qty"]
                            pg_entry_raw = (
                                pg_row.get("entry_price")
                                if "entry_price" in pg_row
                                else payload.get("entry_price")
                            )
                            pg_entry = Decimal(str(pg_entry_raw or "0"))
                            cache_entry = Decimal(str(payload.get("entry_price") or "0"))
                            qty_drift = (pg_qty - cache_qty).copy_abs() > Decimal("0.00000001")
                            entry_drift = (
                                cache_entry > 0
                                and (pg_entry - cache_entry).copy_abs() > Decimal("0.00000001")
                            )
                            if qty_drift or entry_drift:
                                # NULLIF('') prevents an empty-string cache
                                # payload from clobbering an existing
                                # nt_position_id (and from inserting '' as a
                                # sentinel value into rows that legitimately
                                # had NULL).
                                cur.execute(
                                    """
                                    UPDATE live_trades
                                    SET qty = %s,
                                        qty_num = %s,
                                        entry_price = CASE
                                            WHEN %s > 0 THEN %s
                                            ELSE entry_price
                                        END,
                                        entry_price_num = CASE
                                            WHEN %s > 0 THEN %s
                                            ELSE entry_price_num
                                        END,
                                        recon_status = 'cache_qty_synced',
                                        recon_ts = now()
                                    WHERE id = %s AND status = 'open'
                                    """,
                                    (
                                        float(cache_qty), float(cache_qty),
                                        float(cache_entry), float(cache_entry),
                                        float(cache_entry), float(cache_entry),
                                        pg_row.get("id"),
                                    ),
                                )
                                if cur.rowcount > 0:
                                    summary["qty_synced"] += 1
                            else:
                                # Clean match: cache qty == PG qty (within
                                # tolerance) → this open row is verified against
                                # NT-cache truth THIS cycle. Stamp cache_verified
                                # + recon_ts so the row stops rendering as the
                                # NULL→"pending" UI default and carries a
                                # last-verified timestamp.
                                #
                                # TRANSITION-ONLY + PRECEDENCE-GUARDED via
                                # _CACHE_VERIFIED_STAMPABLE_PREDICATE (see its
                                # definition): the allowlist admits only NULL +
                                # transient cache-projection states, so a
                                # higher-authority venue stamp ('confirmed' etc.)
                                # is naturally excluded and never downgraded, and
                                # an already-'cache_verified' row is not re-
                                # written — recon_ts moves once per transition,
                                # not on every 60s cycle. 'cache_verified' asserts
                                # cache truth only; venue truth is the separate
                                # 'confirmed' state (a row holds one status).
                                cur.execute(
                                    f"""
                                    UPDATE live_trades
                                    SET recon_status = 'cache_verified',
                                        recon_ts = now()
                                    WHERE id = %s AND status = 'open'
                                      AND {_CACHE_VERIFIED_STAMPABLE_PREDICATE}
                                    """,
                                    (pg_row.get("id"),),
                                )
                                if cur.rowcount > 0:
                                    summary["verified"] += 1
                        except (InvalidOperation, ValueError, TypeError):
                            pass

                # 4b. PG → Cache: CLOSE orphans (PG open but cache flat).
                # Distinguish two orphan kinds for accurate audit trail:
                #   - cross_strategy_orphan: nt_position_id is the NETTING
                #     default `<INSTRUMENT>-<SIDE>` (cross-strategy pollution).
                #   - cache_says_closed: legitimate strategy-owned PG row
                #     whose cache counterpart has gone flat.
                #
                # WS-2.1 audit (2026-05-01): admitted-cache cold-start guard.
                # If the cache has zero ADMITTED rows (post stablecoin
                # filter and log-truth rule (a)/(b) check) but PG has open
                # rows AND we have never observed an admitted cache row
                # before, the most likely explanation is a cold-start race
                # -- NT-core's _check_positions_consistency hasn't fired
                # yet to populate the cache from venue truth, OR the only
                # cache entries are stablecoin chaff and cross-strategy
                # phantoms. Closing PG rows here would discard live
                # positions that NT-core is about to re-admit on its next
                # 10s tick. Skip the orphan-close pass entirely; the next
                # bridge cycle will reconcile correctly once a real
                # admitted position appears.
                #
                # Critically the gate uses `cache_index` (the post-filter
                # admitted set) not `cache_positions` (the raw unfiltered
                # NT cache). NT cache populates stablecoin Position
                # objects independently and may also contain cross-
                # strategy phantoms; using the raw list would flip the
                # flag prematurely and let the orphan-close pass run
                # against an empty admitted set on the very next cycle.
                # See nautilus_core PATCHES.md notes + RECONCILIATION_
                # ARCHITECTURE.md section 13 EXTERNAL-row subsection.
                #
                # Once we have observed an admitted cache row, subsequent
                # empty-admitted observations are treated as genuine flat
                # state and the orphan-close proceeds normally (e.g.,
                # user manually closed all positions on the venue while
                # strategy was running).
                if cache_index:
                    self._has_observed_populated_cache = True

                duplicate_closed_ids: set[int] = set()
                for key, pg_rows in pg_orphan_index.items():
                    if key in cache_orphan_keys:
                        continue
                    for pg_row in pg_rows:
                        duplicate_key = _duplicate_owner_key(pg_row)
                        if duplicate_key is None:
                            continue
                        other_rank = other_open_ranks.get(duplicate_key)
                        if not other_rank:
                            continue
                        if _duplicate_owner_key(other_rank) != duplicate_key:
                            continue
                        if _pg_open_rank_key(other_rank) <= _pg_open_rank_key(pg_row):
                            continue
                        cur.execute(
                            """
                            UPDATE live_trades
                            SET status = 'closed',
                                recon_status = 'cross_strategy_duplicate_owner',
                                recon_ts = now(),
                                exit_ts = now(),
                                exit_ts_ns = (extract(epoch from now())*1000000000)::bigint,
                                reason = 'Position closed in PG: newer sibling strategy owns the shared-account broker position'
                            WHERE id = %s AND status = 'open'
                            """,
                            (pg_row.get("id"),),
                        )
                        if cur.rowcount > 0:
                            summary["closed"] += 1
                            duplicate_closed_ids.add(int(pg_row.get("id") or 0))
                            self.log.warning(
                                f"[NUIBridge] closed stale duplicate owner row: "
                                f"{self._strategy_id} {key[0]} {key[1]} "
                                f"row_id={pg_row.get('id')} newer_owner={other_rank.get('strategy_id')} "
                                f"newer_row_id={other_rank.get('id')}"
                            )
                if (
                    not cache_index
                    and pg_open
                    and not self._has_observed_populated_cache
                ):
                    # Time-based escape from the cold-start guard.
                    #
                    # Background: the original WS-2.1 guard refuses to flip
                    # `_has_observed_populated_cache` until `cache_index` (the
                    # *admitted* set, post stablecoin/log-truth filter) is
                    # non-empty. That's correct for the early-lifecycle race
                    # against NT-core's `_check_positions_consistency` (~10s
                    # window), but it self-locks forever for any strategy
                    # whose admit filter rejects every entry — e.g. ns4dca-ctl
                    # on SPOT, where the stablecoin filter drops everything
                    # AND the demo account may genuinely hold zero positions
                    # so even raw `cache_positions` is empty. Incident
                    # 2026-05-26: 5 stale orphan-open rows from
                    # 2026-05-17/18/20 had to be cleaned by the
                    # TROUBLESHOOTING §18 manual UPDATE runbook.
                    #
                    # Escape condition: BOTH of the following are true.
                    #   (a) actor has been running for ≥ heartbeat_startup_grace_secs
                    #       (default 300s = 5 min). Well past NT-core's
                    #       10s `_check_positions_consistency` window — any
                    #       cold-start race would have resolved itself by
                    #       now.
                    #   (b) NT-core has executed at least one
                    #       `ExecutionMassStatus` reconciliation against the
                    #       venue (signal: `_native_mass_status_ts_ns > 0`,
                    #       set in `_capture_native_mass_status` at the
                    #       moment NT receives a venue mass-status report).
                    #       This is venue-truth confirmation — strictly
                    #       stronger than "we've seen an event" because it
                    #       proves NT actually queried the exchange and
                    #       got an authoritative answer about what
                    #       positions exist. Importantly this fires even
                    #       when the venue is flat (the response is
                    #       "no positions") and even when our strategy has
                    #       never traded, so it cleanly handles the
                    #       ns4dca-flat case.
                    #
                    # An earlier draft tried Path (2) — `if cache_index
                    # or cache_positions` — and was rejected in audit
                    # because `cache_positions` can legitimately contain
                    # peer-strategy phantoms on a shared NT runtime,
                    # which would falsely flip the flag and let the
                    # downstream orphan-close loop nuke all our PG-open
                    # rows. A second draft tried `_last_seen_nt_strategy_id`
                    # as the precondition and was rejected because (i)
                    # `_capture_nt_strategy_id` accepts any hyphenated
                    # peer StrategyId without verifying it matches ours,
                    # and (ii) a genuinely-flat strategy with zero
                    # lifetime trades would never emit an OrderEvent or
                    # PositionEvent so the gate would self-lock forever
                    # — exactly the failure mode the time-escape is
                    # meant to fix. The mass-status signal closes both
                    # gaps.
                    now_ns = self.clock.timestamp_ns()
                    since_start_ns = (
                        now_ns - self._actor_start_ns
                        if self._actor_start_ns > 0
                        else 0
                    )
                    grace_elapsed = (
                        self._actor_start_ns > 0
                        and since_start_ns >= self._heartbeat_grace_ns
                    )
                    # Durable orphan-close (2026-07-02): the cold-start guard now
                    # only enforces the heartbeat grace (protection against the
                    # early-boot race vs NT-core `_check_positions_consistency`).
                    # The former global `venue_synced = _native_mass_status_ts_ns > 0`
                    # latch is REMOVED: it never flipped (the bridge subscribes to
                    # `reports.execution.*` only AFTER the kernel has already run and
                    # consumed startup reconciliation, and the bridge's on-demand
                    # `GenerateExecutionMassStatus` reached no subscriber for an
                    # internal client — see the root-cause memo). It is replaced by
                    # an AUTHORITATIVE per-instrument gate at the close site below:
                    # a row is closed ONLY when its instrument has a RECENT explicit
                    # venue FLAT(qty=0). So entering the loop here is safe — the loop
                    # closes nothing without fresh venue truth, and drives the
                    # per-instrument report requests that produce it.
                    if grace_elapsed:
                        self.log.info(
                            f"[NUIBridge] cold-start guard released after grace "
                            f"(elapsed={since_start_ns / 1e9:.0f}s "
                            f">= {self._heartbeat_grace_ns / 1e9:.0f}s); admit-set empty "
                            f"— proceeding to per-instrument venue-flat verification for "
                            f"{len(pg_open)} PG row(s) on {self._strategy_id}"
                        )
                        self._has_observed_populated_cache = True
                        # Fall through to orphan-close pass below (per-instrument gated).
                    else:
                        self.log.warning(
                            f"[NUIBridge] orphan-close skipped (cold-start guard): "
                            f"no admitted cache rows but {len(pg_open)} PG rows "
                            f"open for {self._strategy_id} (raw cache had "
                            f"{len(cache_positions)} entries, all filtered out by "
                            f"stablecoin/log-truth gates) -- elapsed="
                            f"{since_start_ns / 1e9:.0f}s vs grace="
                            f"{self._heartbeat_grace_ns / 1e9:.0f}s; will retry next cycle"
                        )
                        self._pg_conn.commit() if hasattr(self._pg_conn, "commit") else None
                        return summary
                for key, pg_rows in pg_orphan_index.items():
                    if key in cache_orphan_keys:
                        continue
                    remaining_pg_rows = [
                        row
                        for row in pg_rows
                        if int(row.get("id") or 0) not in duplicate_closed_ids
                    ]
                    if not remaining_pg_rows:
                        continue
                    # Legacy orphan solicitation remains event-driven and uses only the
                    # public bare position-status request.  Its response does not carry
                    # a caller-selected client/account route, so it cannot authorize a
                    # destructive journal close in a multi-account/broker fleet.  Keep
                    # every row open and request exact-instrument evidence for operator
                    # visibility; identity repair consumes only Task-0 envelopes.
                    for pg_row in remaining_pg_rows:
                        orphan_iid = self._resolve_instrument_id_exact(
                            str(pg_row.get("instrument_id") or ""),
                        )
                        if orphan_iid is not None:
                            expected_route = (
                                str(pg_row.get("venue") or "").strip().upper(),
                                str(pg_row.get("account_id") or "").strip(),
                                str(
                                    pg_row.get("declared_position_mode") or "",
                                ).strip().upper(),
                                str(pg_row.get("instrument_id") or "").strip(),
                            )
                            if (
                                all(expected_route)
                                and expected_route[2] in {"HEDGING", "NETTING"}
                                and str(
                                    pg_row.get("position_mode_source") or "",
                                ).strip() == "runner_config"
                            ):
                                self._request_venue_position_report(
                                    orphan_iid,
                                    expected_route=expected_route,
                                )
                        self.log.warning(
                            f"[NUIBridge] orphan close quarantined for row_id="
                            f"{pg_row.get('id')}: exact account-routed terminal proof "
                            f"is unavailable; journal row left open",
                        )

            self._pg_conn.commit() if hasattr(self._pg_conn, "commit") else None
        except Exception as exc:
            self.log.exception("[NUIBridge] _project_cache_to_pg failed: %s", exc)
            try:
                self._pg_conn.rollback() if hasattr(self._pg_conn, "rollback") else None
            except Exception:
                pass
            self._reconnect_pg()
            return summary
        finally:
            try:
                self._pg_conn.autocommit = old_autocommit
            except Exception as autocommit_exc:
                self.log.exception(
                    "[NUIBridge] restoring PG autocommit failed (project): %s",
                    autocommit_exc,
                )
            self._pg_lock.release()

        _project_elapsed_ms = (time.perf_counter() - _project_t0) * 1000.0
        if (
            summary["inserted"]
            or summary["qty_synced"]
            or summary["closed"]
            or summary["race_recovered"]
            or summary["verified"]
            or summary["venue_present"]
        ):
            self.log.info(
                f"[NUIBridge] cache→PG projection: "
                f"inserted={summary['inserted']} qty_synced={summary['qty_synced']} "
                f"closed={summary['closed']} "
                f"race_recovered={summary['race_recovered']} "
                f"verified={summary['verified']} "
                f"venue_present={summary['venue_present']} "
                f"elapsed_ms={_project_elapsed_ms:.1f}"
            )
        # F5 instrumentation: the cache_verified stamp is transition-only, so
        # steady-state cycles add ~zero writes — but log a WARN if the whole
        # projection (held under _pg_lock) ever runs slow, so lock-widening
        # regressions surface before they cause tick-write contention.
        if _project_elapsed_ms > 150.0:
            self.log.warning(
                "[NUIBridge] cache→PG projection slow: "
                f"elapsed_ms={_project_elapsed_ms:.1f} (>150ms) "
                f"inserted={summary['inserted']} qty_synced={summary['qty_synced']} "
                f"closed={summary['closed']} race_recovered={summary['race_recovered']} "
                f"verified={summary['verified']}"
            )
        return summary

    def _run_startup_cache_projection(self) -> None:
        """One-shot Cache→PG sweep at bridge startup (WS-2 Stage 3d).

        After NT TradingNode boot completes, NT's `ExecutionEngine` has
        already done its native venue↔Cache reconciliation (startup
        mass-status). Cache state is therefore canonical. This sweep
        projects that state into PG `live_trades` so the dashboard sees
        the correct positions immediately, without waiting for the 60s
        reconciliation timer.

        Replaces the old hint-gated `_project_recovered_managed_positions_to_pg`
        which only adopted positions with a `recent_reconciled_closures`
        hint — that gate was the 2026-04-30 re-latch source.

        Safe no-op if PG isn't connected.
        """
        if not self._pg_available:
            return
        try:
            self._project_cache_to_pg()
            self._sync_venue_position_details_to_pg()
        except Exception as exc:
            self.log.warning(f"[NUIBridge] startup cache projection failed: {exc}")

    def _project_recovered_managed_positions_to_pg(self) -> None:
        if not self._pg_available:
            return

        hint_rows = self._fetch_recent_reconciled_closures(self._strategy_id)
        if not hint_rows:
            return

        normalizer = _import_normalize_symbol()

        def _norm_symbol(value: Any) -> str:
            raw = str(value or "").upper().strip()
            if normalizer is not None:
                try:
                    raw = str(normalizer(raw) or raw).upper().strip()
                except Exception:
                    pass
            if raw.endswith("USDT"):
                raw = raw[:-4]
            return raw

        try:
            positions = list(self.cache.positions_open())
        except Exception as exc:
            self.log.warning(f"[NUIBridge] cache positions_open() failed during PG recovery: {exc}")
            return

        recovered = 0
        for pos in positions:
            try:
                iid = getattr(pos, "instrument_id", None)
                iid_str = str(iid or "")
                logical_symbol = _norm_symbol(
                    getattr(getattr(iid, "symbol", None), "value", None) or getattr(iid, "symbol", None) or iid_str,
                )
                side_raw = str(getattr(pos, "side", "") or "").lower()
                direction = "short" if "short" in side_raw or "sell" in side_raw else "long"
                hint_row = hint_rows.get((logical_symbol, direction))
                if not hint_row:
                    continue

                venue_obj = getattr(iid, "venue", None)
                venue = str(
                    getattr(venue_obj, "value", None) or venue_obj or "",
                ).strip().upper()
                if not venue and "." in iid_str:
                    venue = iid_str.rsplit(".", 1)[-1].strip().upper()
                account_id = str(getattr(pos, "account_id", "") or "").strip()
                position_mode = str(
                    getattr(self.config, "oms_type", "") or "",
                ).strip().upper()
                native_key = (venue, account_id, position_mode, iid_str, direction)
                native_row = self._native_position_reports.get(native_key)
                if native_row is None:
                    qty = abs(Decimal(str(getattr(pos, "quantity", "0") or "0")))
                    entry_price = Decimal(str(getattr(pos, "avg_px_open", "0") or "0"))
                    native_row = {
                        "instrument_id": iid_str,
                        "venue": venue,
                        "account_id": account_id,
                        "position_mode": position_mode,
                        "nt_position_id": str(getattr(pos, "id", "") or ""),
                        "venue_symbol": str(getattr(iid, "symbol", "") or iid_str.split(".", 1)[0]),
                        "logical_symbol": logical_symbol,
                        "direction": direction,
                        "position_side": side_raw,
                        "quantity": str(qty),
                        "signed_quantity": str(qty if direction == "long" else -qty),
                        "entry_price": str(entry_price),
                        "mark_price": None,
                        "unrealized_pnl": None,
                        "account_type": getattr(self.config, "account_type", "futures"),
                        "ts_event_ns": self.clock.timestamp_ns(),
                    }

                before_count = recovered
                NUIBridgeActor._update_live_trade_from_native_row(
                    self,
                    native_row,
                    nt_position_id=str(getattr(pos, "id", "") or ""),
                )
                recovered = before_count + 1
            except Exception as exc:
                self.log.warning(f"[NUIBridge] recovered position PG projection failed: {exc}")

        if recovered:
            self.log.info(f"[NUIBridge] projected {recovered} recovered managed positions into PG")

    # WS-2.1 audit (2026-05-01): _prune_unmanaged_external_pg_rows REMOVED.
    # Its symbol-in-recent_reconciled_closures heuristic had no relationship
    # to actual venue/cache state. Result: every -EXTERNAL row was pruned
    # on every restart and then re-INSERTed by the bridge cycle, breaking
    # the stable-id contract and violating the WS-2.1 single-writer rule.
    # The bridge cycle's orphan-cleanup pass in `_project_cache_to_pg`
    # (with the new cache-empty guard) is the canonical reconciler for
    # `-EXTERNAL` rows. See docs/RECONCILIATION_ARCHITECTURE.md section 13.

    def _prune_unproven_managed_pg_rows(self) -> None:
        """Leave identity-incomplete legacy rows open and quarantined.

        Coarse symbol/direction ownership and absence from current cache proof
        cannot establish that a broker position is closed.  Migration 58 makes
        these rows explicitly repair-ineligible; startup therefore reports the
        quarantine but never changes lifecycle state.
        """
        if not self._pg_available:
            return
        self.log.warning(
            "[NUIBridge] incomplete managed PG rows remain quarantine-only; "
            "startup ownership pruning is disabled",
        )

    def _on_execution_report(self, report) -> None:
        if isinstance(report, PositionStatusReport):
            self._capture_native_position_report(report)
            self._update_live_trade_from_position_report(report)
            self._maybe_trigger_orphan_close_on_flat(report)
            return

        if isinstance(report, ExecutionMassStatus):
            try:
                if not self._capture_native_mass_status(report):
                    return
                for position_reports in report.position_reports.values():
                    for position_report in position_reports:
                        self._update_live_trade_from_position_report(position_report)
            except Exception as exc:
                self.log.warning(f"[NUIBridge] native mass-status capture failed: {exc}")
                return

            mass_status_snapshot = self._snapshot_native_venue_positions()
            if mass_status_snapshot or self._native_snapshot_is_fresh(mass_status_snapshot):
                self._publish_venue_positions_snapshot(mass_status_snapshot or [])
            else:
                self._publish_venue_positions_snapshot(None)
            if self._native_recon_waiting:
                self._native_recon_waiting = False
                self._run_reconciliation_cycle()

    def _apply_reconciliation_actions(self, cycle_id: str, actions: list[Any]) -> dict[str, Any]:
        """Apply state-changing reconciliation actions to PG inside one transaction."""
        if not self._pg_available:
            return {"status": "pg_unavailable", "resolved": False, "actions": 0}

        state_changes = 0
        alerts: list[Any] = []

        # CONCURRENCY (2026-06-21): hold _pg_lock for the whole autocommit=False
        # transaction (see _project_cache_to_pg). Released in the finally below.
        self._pg_lock.acquire()
        old_autocommit = getattr(self._pg_conn, "autocommit", True)
        try:
            if old_autocommit:
                try:
                    self._pg_conn.rollback()
                except Exception:
                    pass
                self._pg_conn.autocommit = False
            with self._pg_conn.cursor() as cur:
                for action in actions:
                    if action.action_type == "VERIFIED":
                        continue

                    if self._should_suppress_reconciliation_log(cur, action):
                        continue

                    self._insert_reconciliation_log(cur, cycle_id, action)
                    # Legacy reconciler actions are keyed by symbol/direction and
                    # therefore cannot mutate, create, or close exact-scope journal
                    # identities.  Preserve the audit/alert lane only.
                    if action.action_type in {
                        "GHOST_CLOSED",
                        "QTY_CORRECTED",
                        "PRICE_CORRECTED",
                        "MISSED_INSERTED",
                    }:
                        alerts.append(action)
                    elif action.severity == "P0":
                        alerts.append(action)
            self._pg_conn.commit()
        except Exception as exc:
            try:
                self._pg_conn.rollback()
            except Exception as rollback_exc:
                self.log.exception("[NUIBridge] reconciliation rollback failed: %s", rollback_exc)
            self.log.exception("[NUIBridge] apply reconciliation actions failed: %s", exc)
            self._reconnect_pg()
            return {"status": "failed", "resolved": False, "actions": len(actions)}
        finally:
            try:
                if old_autocommit:
                    try:
                        self._pg_conn.rollback()
                    except Exception:
                        pass
                self._pg_conn.autocommit = old_autocommit
            except Exception as autocommit_exc:
                self.log.exception("[NUIBridge] restoring PG autocommit failed: %s", autocommit_exc)
            self._pg_lock.release()

        # Content-based dedupe: only emit a Telegram RECONCILIATION_ALERT
        # when the alert payload has changed vs. the last alert for the
        # same (strategy, symbol, action_type). If the underlying drift
        # is unchanged from the previous cycle, don't re-spam — the
        # reconciliation_log row still gets written (full audit trail)
        # and the live_trades correction still runs. Operator gets ONE
        # alert per state transition, not one per cycle.
        # Confirmed Apr 27 2026: ns4dca QTY_CORRECTED for AUDIO + API3
        # firing 2 alerts every 3 min for hours despite same drift values.
        # ``reason`` carries the quantitative diff (e.g. "PG quantity
        # differs from Binance by 33636.66") so it's the right signal —
        # if the diff size doesn't move, the situation hasn't changed.
        # A safety-net cap forces re-alert after several hours even if
        # data is identical, so a persistent unresolved drift can't go
        # silent forever.
        max_silence_secs = int(
            getattr(self.config, "recon_alert_max_silence_secs", 21600),  # 6h
        )
        emitted = 0
        for action in alerts:
            cur_payload_key = (str(action.action_type), str(action.reason or ""))
            try:
                with self._pg_conn.cursor() as cur:
                    # payload is a TEXT column holding a JSON-encoded dict;
                    # cast to jsonb in-query to use the ->> operator.
                    cur.execute(
                        """
                        SELECT payload, created_at FROM notification_events
                        WHERE strategy_id = %s
                          AND event_type = 'RECONCILIATION_ALERT'
                          AND (payload::jsonb)->>'symbol' = %s
                          AND (payload::jsonb)->>'action_type' = %s
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        (
                            self._strategy_id,
                            str(action.symbol),
                            str(action.action_type),
                        ),
                    )
                    last = cur.fetchone()
                    if last is not None:
                        last_payload = last[0] or {}
                        if isinstance(last_payload, str):
                            try:
                                last_payload = json.loads(last_payload)
                            except Exception:
                                last_payload = {}
                        last_key = (
                            str(last_payload.get("action_type", "")),
                            str(last_payload.get("reason", "") or ""),
                        )
                        last_ts = float(last[1] or 0.0)
                        age_secs = max(0.0, time.time() - last_ts)
                        if last_key == cur_payload_key and age_secs < max_silence_secs:
                            continue  # same drift, not stale — suppress
            except Exception as exc:
                self.log.debug(f"[NUIBridge] alert dedupe check failed: {exc}")
                # On dedupe-check failure, fall through and emit — better
                # to over-alert than silently drop a real signal.

            self._pg_notify("RECONCILIATION_ALERT", {
                "strategy_id": self._strategy_id,
                "cycle_id": cycle_id,
                "symbol": action.symbol,
                "direction": action.direction,
                "action_type": action.action_type,
                "severity": "TIER_1" if action.severity == "P0" else action.severity,
                "reason": action.reason,
            })
            emitted += 1
        if alerts and emitted < len(alerts):
            self.log.info(
                f"[NUIBridge] Suppressed {len(alerts) - emitted}/{len(alerts)} "
                f"RECONCILIATION_ALERT emit(s) — content unchanged vs prior alert"
            )
        return {
            "status": "ok",
            "resolved": True,
            "actions": len(actions),
            "state_changes": state_changes,
            "alerts": len(alerts),
        }

    def _replay_recent_fills(self, trades: list[dict[str, Any]]) -> int:
        """Insert missing recent venue fills into order_events as reconciliation rows."""
        if not self._pg_available or not trades:
            return 0
        inserted = 0
        trader_id = str(getattr(self, "trader_id", "TRADER-UNKNOWN"))
        # CONCURRENCY (2026-06-21): hold _pg_lock for the whole autocommit=False
        # transaction (see _project_cache_to_pg). Released in the finally below.
        self._pg_lock.acquire()
        old_autocommit = getattr(self._pg_conn, "autocommit", True)
        try:
            if old_autocommit:
                try:
                    self._pg_conn.rollback()
                except Exception:
                    pass
                self._pg_conn.autocommit = False
            with self._pg_conn.cursor() as cur:
                for trade in trades:
                    symbol = str(trade.get("symbol") or "").upper()
                    if not symbol:
                        continue
                    client_order_id = str(
                        trade.get("clientOrderId")
                        or trade.get("client_oid")
                        or trade.get("orderId")
                        or "",
                    )
                    if not client_order_id:
                        continue
                    venue_order_id = str(trade.get("orderId") or "")
                    trade_id = str(trade.get("id") or "")
                    qty = _decimal_str(trade.get("qty") or trade.get("executedQty") or "0")
                    px = _decimal_str(trade.get("price") or "0")
                    ts_ms = int(trade.get("time") or trade.get("timestamp") or 0)
                    ts_ns = ts_ms * 1_000_000 if ts_ms > 0 else self.clock.timestamp_ns()
                    side = str(trade.get("side") or "BUY").upper()

                    cur.execute(
                        """
                        SELECT 1
                        FROM order_events
                        WHERE strategy_id = %s
                          AND event_type = 'FILLED'
                          AND client_order_id = %s
                          AND COALESCE(venue_order_id, '') = COALESCE(%s, '')
                          AND COALESCE(last_qty::text, '') = COALESCE(%s, '')
                          AND COALESCE(last_px::text, '') = COALESCE(%s, '')
                          AND ts_event = %s
                        LIMIT 1
                        """,
                        (self._strategy_id, client_order_id, venue_order_id, qty, px, ts_ns),
                    )
                    if cur.fetchone():
                        continue

                    cur.execute(
                        """
                        INSERT INTO order_events
                            (event_type, trader_id, strategy_id, instrument_id,
                             client_order_id, venue_order_id, side, order_type,
                             quantity, price, last_qty, last_px, reconciliation,
                             ts_event, ts_init, reason)
                        VALUES
                            ('FILLED', %s, %s, %s, %s, %s, %s, 'MARKET',
                             %s, %s, %s, %s, TRUE, %s, %s, %s)
                        """,
                        (
                            trader_id,
                            self._strategy_id,
                            symbol,
                            client_order_id,
                            venue_order_id or None,
                            side,
                            qty,
                            px,
                            qty,
                            px,
                            ts_ns,
                            self.clock.timestamp_ns(),
                            f"reconciliation_replay:{trade_id or 'unknown_trade'}",
                        ),
                    )
                    inserted += 1
            self._pg_conn.commit()
        except Exception as exc:
            try:
                self._pg_conn.rollback()
            except Exception:
                pass
            self.log.exception("[NUIBridge] replay recent fills failed: %s", exc)
            self._reconnect_pg()
            return inserted
        finally:
            try:
                if old_autocommit:
                    try:
                        self._pg_conn.rollback()
                    except Exception:
                        pass
                self._pg_conn.autocommit = old_autocommit
            except Exception:
                pass
            self._pg_lock.release()
        return inserted

    def _detect_duplicate_order_ids(self, open_orders: list[dict[str, Any]]) -> int:
        """Detect duplicate client/order IDs and emit P0 halt alerts."""
        if not open_orders:
            return 0
        by_client: dict[str, list[dict[str, Any]]] = {}
        for order in open_orders:
            client_order_id = str(order.get("clientOrderId") or "").strip()
            if not client_order_id:
                continue
            by_client.setdefault(client_order_id, []).append(order)

        alerts = 0
        for client_order_id, rows in by_client.items():
            if len(rows) < 2:
                continue
            symbols = sorted({str(row.get("symbol") or "").upper() for row in rows if row.get("symbol")})
            payload = {
                "strategy_id": self._strategy_id,
                "symbol": symbols[0] if symbols else "UNKNOWN",
                "direction": "long",
                "action_type": "DUPLICATE_ORDER_ID",
                "severity": "TIER_1",
                "reason": f"Duplicate clientOrderId detected during reconciliation: {client_order_id}",
                "client_order_id": client_order_id,
                "symbols": symbols,
            }
            self._pg_notify("RECONCILIATION_ALERT", payload)
            self._pg_notify("RISK_STATE_CHANGE", {
                "strategy_id": self._strategy_id,
                "new_state": "HALTED",
                "reason": payload["reason"],
            })
            alerts += 1
        return alerts

    def _should_suppress_reconciliation_log(self, cur, action: Any) -> bool:
        """Suppress high-frequency informational churn in reconciliation_log."""
        if action.action_type not in {"OTHER_STRATEGY_OWNED", "EXTERNAL_FLAGGED"}:
            return False

        dedupe_window_secs = int(getattr(self.config, "recon_log_dedupe_window_secs", 180))
        if action.action_type == "EXTERNAL_FLAGGED":
            dedupe_window_secs = int(
                getattr(
                    self.config,
                    "recon_external_dedupe_window_secs",
                    max(dedupe_window_secs, 3600),
                ),
            )
        elif action.action_type == "OTHER_STRATEGY_OWNED":
            dedupe_window_secs = int(
                getattr(
                    self.config,
                    "recon_other_owner_dedupe_window_secs",
                    max(dedupe_window_secs, 900),
                ),
            )
        if dedupe_window_secs <= 0:
            return False

        cur.execute(
            """
            SELECT 1
            FROM reconciliation_log
            WHERE strategy_id = %s
              AND symbol = %s
              AND direction = %s
              AND action_type = %s
              AND COALESCE(reason, '') = %s
              AND created_at > now() - (%s * interval '1 second')
            LIMIT 1
            """,
            (
                self._strategy_id,
                action.symbol,
                action.direction,
                action.action_type,
                action.reason or "",
                dedupe_window_secs,
            ),
        )
        return cur.fetchone() is not None

    def _insert_reconciliation_log(self, cur, cycle_id: str, action: Any) -> None:
        row = action.to_log_row(cycle_id)
        cur.execute(
            """
            INSERT INTO reconciliation_log
                (strategy_id, cycle_id, symbol, direction, action_type, severity,
                 binance_state, pg_state, nt_state, expected_update, resolved, reason)
            VALUES
                (%(strategy_id)s, %(cycle_id)s, %(symbol)s, %(direction)s,
                 %(action_type)s, %(severity)s, %(binance_state)s::jsonb,
                 %(pg_state)s::jsonb, %(nt_state)s::jsonb,
                 %(expected_update)s::jsonb, %(resolved)s, %(reason)s)
            """,
            {
                **row,
                "binance_state": json.dumps(row["binance_state"], default=str),
                "pg_state": json.dumps(row["pg_state"], default=str),
                "nt_state": json.dumps(row["nt_state"], default=str),
                "expected_update": json.dumps(row["expected_update"], default=str),
            },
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
        self._received_any_heartbeat = True  # P3-7: grace no longer applies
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

        # P3-7: during the startup grace window, suppress stale alerts UNLESS
        # grace has fully elapsed without a single heartbeat ever arriving —
        # that indicates a real config / publisher problem that should page.
        if not self._received_any_heartbeat:
            since_start_ns = now_ns - self._actor_start_ns
            if since_start_ns < self._heartbeat_grace_ns:
                return

        if elapsed_ns > self._heartbeat_timeout_ns and not self._heartbeat_alerted:
            self._heartbeat_alerted = True
            elapsed_secs = elapsed_ns / 1_000_000_000
            never = not self._received_any_heartbeat
            msg = ("no heartbeat ever received since actor start" if never
                   else f"no heartbeat for {elapsed_secs:.0f}s")
            self.log.warning(f"[NUIBridge] MessageBus heartbeat STALE: {msg}")
            self._pg_notify("HEARTBEAT_STALE", {
                "strategy_id": self._strategy_id,
                "elapsed_secs": int(elapsed_secs),
                "severity": "TIER_1",
                "never_received": never,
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
            # H1 fix 2026-06-16 (forensics
            # `_forensics/2026-06-16/FINDING_force_exit_bridge_silent_noop_drift.md`).
            # This MessageBus path (topic commands.nui_bridge.{sid}) has no
            # producer in either repo — it is dead. It previously emitted a
            # FORCE_EXIT_ACK + FORWARDED, the same silent-no-op shape the
            # canonical fix eliminates. The live, capable force_exit path is
            # the PG nui_commands claim → _handle_pg_command → strategy handler
            # (see _poll_pending_nui_commands). Reject loudly here so that if
            # this topic is ever revived it does NOT masquerade as handled.
            response["status"] = "REJECTED"
            response["error"] = (
                "force_exit not handled on the msgbus path; use the PG "
                "nui_commands queue (bridge-executed)"
            )
            self.log.warning(
                f"[NUIBridge] force_exit on dead msgbus path rejected "
                f"(use nui_commands queue) request_id={request_id} "
                f"strategy_id={strategy_id}"
            )
        elif cmd_type == "set_risk_state":
            new_state = params.get("state", "")
            if _circuit_breaker is not None:
                if new_state == "REDUCING":
                    _circuit_breaker.reduce_trading(f"set_risk_state from UI request_id={request_id}")
                elif new_state == "HALTED":
                    _circuit_breaker.halt_trading(f"set_risk_state from UI request_id={request_id}")
                elif new_state == "ACTIVE":
                    _circuit_breaker.resume_trading(f"set_risk_state from UI request_id={request_id}")
                response["status"] = "EXECUTED"
            else:
                self.log.warning(
                    f"[NUIBridge] set_risk_state: circuit_breaker unavailable | "
                    f"strategy_id={self._strategy_id} error_code=CIRCUIT_BREAKER_UNAVAILABLE "
                    f"component=NUIBridgeActor severity=WARNING"
                )
                response["status"] = "FORWARDED"
            self._pg_notify("RISK_STATE_CHANGE", {
                "strategy_id": strategy_id,
                "new_state": new_state,
                "request_id": request_id,
            })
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
        """
        iid = mark_price.instrument_id
        positions = self.cache.positions_open(instrument_id=iid)
        current_price = float(mark_price.value)
        ensure_pg = getattr(self, "_ensure_pg_available", None)
        if callable(ensure_pg):
            ensure_pg()

        if not positions:
            # Journal telemetry is identity-bearing. Without an NT cache
            # Position there is no exact PositionId/opening-order tuple, so an
            # instrument-only write would be unsafe across accounts/owners.
            return

        # Group by strategy_id — coalescer keys buffer by strategy_id
        by_strategy: dict[str, list[dict]] = {}
        pg_updates: list[dict[str, Any]] = []
        manager_strategy_id = str(getattr(self, "_strategy_id", "") or "").strip()
        instrument_id = str(iid or "").strip()
        venue_obj = getattr(iid, "venue", None)
        venue = str(getattr(venue_obj, "value", None) or venue_obj or "").strip().upper()
        if not venue and "." in instrument_id:
            venue = instrument_id.rsplit(".", 1)[-1].strip().upper()
        position_mode = str(getattr(self.config, "oms_type", "") or "").strip().upper()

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
                nt_strategy_id = str(getattr(pos, "strategy_id", "") or "").strip()
                account_id = str(getattr(pos, "account_id", "") or "").strip()
                nt_position_id = str(getattr(pos, "id", "") or "").strip()
                opening_order_id = str(
                    getattr(pos, "opening_order_id", "") or "",
                ).strip()
                if (
                    manager_strategy_id
                    and nt_strategy_id
                    and venue
                    and account_id
                    and position_mode in {"HEDGING", "NETTING"}
                    and instrument_id
                    and nt_position_id
                    and opening_order_id
                ):
                    pg_updates.append({
                        "price": current_price,
                        "upnl": upnl_float,
                        "manager_strategy_id": manager_strategy_id,
                        "nt_strategy_id": nt_strategy_id,
                        "venue": venue,
                        "account_id": account_id,
                        "position_mode": position_mode,
                        "instrument_id": instrument_id,
                        "nt_position_id": nt_position_id,
                        "opening_order_id": opening_order_id,
                    })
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
            try:
                with self._pg_conn.cursor() as cur:
                    for params in pg_updates:
                        cur.execute(
                            """
                            WITH exact_target AS (
                                SELECT min(id) AS id
                                FROM live_trades
                                WHERE strategy_id = %(manager_strategy_id)s
                                  AND nt_strategy_id = %(nt_strategy_id)s
                                  AND venue = %(venue)s
                                  AND account_id = %(account_id)s
                                  AND declared_position_mode = %(position_mode)s
                                  AND position_mode_source = 'runner_config'
                                  AND instrument_id = %(instrument_id)s
                                  AND nt_position_id = %(nt_position_id)s
                                  AND NULLIF(BTRIM(opening_order_id), '') IS NOT NULL
                                  AND opening_order_id = %(opening_order_id)s
                                  AND status = 'open'
                                HAVING count(*) = 1
                            )
                            UPDATE live_trades
                            SET current_price     = %(price)s,
                                upnl_usdt         = %(upnl)s,
                                current_price_num = %(price)s,
                                upnl_usdt_num     = %(upnl)s,
                                last_price_ts     = now()
                            WHERE id IN (SELECT id FROM exact_target)
                            """,
                            params,
                        )
            except Exception as exc:
                self.log.warning(f"[NUIBridge] update live_trade upnl failed: {exc}")
                self._reconnect_pg()

    def _persist_mark_price_to_pg(self, iid_str: str, current_price: float, ts_event: int) -> None:
        """Persist ticks only for complete cache-owned position identities.

        Quote/trade ticks carry an instrument, not a position identity.  They
        may update the journal only when the cache supplies the complete
        immutable owner tuple including PositionId and opening ClientOrderId.
        """
        now_s = ts_event / 1_000_000_000
        if not self._ensure_pg_available():
            return
        manager_strategy_id = str(getattr(self, "_strategy_id", "") or "").strip()
        instrument_id = str(iid_str or "").strip()
        venue = (
            instrument_id.rsplit(".", 1)[-1].strip().upper()
            if "." in instrument_id
            else ""
        )
        position_mode = str(
            getattr(self.config, "oms_type", "") or "",
        ).strip().upper()
        if (
            not manager_strategy_id
            or not venue
            or position_mode not in {"HEDGING", "NETTING"}
            or not instrument_id
        ):
            return

        try:
            positions = [
                pos
                for pos in self.cache.positions_open()
                if str(getattr(pos, "instrument_id", "") or "").strip() == instrument_id
            ]
        except Exception:
            positions = []
        exact_updates: list[dict[str, Any]] = []
        for pos in positions:
            nt_strategy_id = str(getattr(pos, "strategy_id", "") or "").strip()
            account_id = str(getattr(pos, "account_id", "") or "").strip()
            nt_position_id = str(getattr(pos, "id", "") or "").strip()
            opening_order_id = str(
                getattr(pos, "opening_order_id", "") or "",
            ).strip()
            if not all((nt_strategy_id, account_id, nt_position_id, opening_order_id)):
                continue
            route = (
                manager_strategy_id,
                nt_strategy_id,
                venue,
                account_id,
                position_mode,
                instrument_id,
                nt_position_id,
                opening_order_id,
            )
            last_s = float(self._fallback_price_persist_ts.get(route, 0.0) or 0.0)
            if (now_s - last_s) < 5.0:
                continue
            try:
                upnl = float(pos.unrealized_pnl(current_price))
            except Exception:
                upnl = None
            exact_updates.append({
                "current_price": current_price,
                "upnl": upnl,
                "manager_strategy_id": manager_strategy_id,
                "nt_strategy_id": nt_strategy_id,
                "venue": venue,
                "account_id": account_id,
                "position_mode": position_mode,
                "instrument_id": instrument_id,
                "nt_position_id": nt_position_id,
                "opening_order_id": opening_order_id,
                "route": route,
            })
        if not exact_updates:
            return

        try:
            with self._pg_conn.cursor() as cur:
                for params in exact_updates:
                    route = params["route"]
                    sql_params = {
                        key: value
                        for key, value in params.items()
                        if key != "route"
                    }
                    cur.execute(
                        """
                        WITH exact_target AS (
                            SELECT min(id) AS id
                            FROM live_trades
                            WHERE strategy_id = %(manager_strategy_id)s
                              AND nt_strategy_id = %(nt_strategy_id)s
                              AND venue = %(venue)s
                              AND account_id = %(account_id)s
                              AND declared_position_mode = %(position_mode)s
                              AND position_mode_source = 'runner_config'
                              AND instrument_id = %(instrument_id)s
                              AND nt_position_id = %(nt_position_id)s
                              AND NULLIF(BTRIM(opening_order_id), '') IS NOT NULL
                              AND opening_order_id = %(opening_order_id)s
                              AND status = 'open'
                            HAVING count(*) = 1
                        )
                        UPDATE live_trades
                        SET current_price = %(current_price)s,
                            current_price_num = %(current_price)s,
                            upnl_usdt = COALESCE(%(upnl)s, upnl_usdt),
                            upnl_usdt_num = COALESCE(%(upnl)s, upnl_usdt_num),
                            last_price_ts = now()
                        WHERE id IN (SELECT id FROM exact_target)
                        """,
                        sql_params,
                    )
                    if cur.rowcount > 0:
                        self._fallback_price_persist_ts[route] = now_s
        except Exception as exc:
            self.log.warning(f"[NUIBridge] PG mark_price fallback failed: {exc}")
            self._reconnect_pg()

    # ── RECON-ADOPT (2026-04-25): inject unmanaged exchange positions ───
    # Operator-issued recon_adopt commands trigger this block when standard
    # NT reconciliation cannot recover positions (e.g. Binance demo testnet
    # returns zero historical FillReports for trades older than its retention
    # window, so the standard fill-replay path produces an empty cache even
    # though venue positions exist). We construct a synthetic OrderFilled
    # event from PG live_trades data and add the resulting Position to NT
    # cache so the strategy can manage it as if NT had recovered it natively.

    def _capture_nt_strategy_id(self, event: Any) -> None:
        """Cache the NT StrategyId from any event that carries one.

        Used as a fallback in _execute_recon_adopt when cache.strategy_ids()
        is empty during early lifecycle.

        Also persists the manager_sid <-> NT actor mapping into the metadata
        table so the manager can translate NT actor names (which appear in
        order_events.strategy_id and propagate to the Failed Entries report)
        back to the manager sid that the operator command endpoints expect.
        Item 29 in CUTOVER_PORT_LOG.md.
        """
        sid = getattr(event, "strategy_id", None)
        if sid is None:
            return
        try:
            if "-" not in str(sid):
                return
            new_sid = sid
            already_seen = (
                self._last_seen_nt_strategy_id is not None
                and str(self._last_seen_nt_strategy_id) == str(new_sid)
            )
            self._last_seen_nt_strategy_id = new_sid
            if already_seen or not self._pg_available:
                return
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO metadata (strategy_id, key, value, updated_at)
                    VALUES (%s, 'nt_strategy_id', %s, now())
                    ON CONFLICT (strategy_id, key) DO UPDATE
                      SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
                    """,
                    (self._strategy_id, str(new_sid)),
                )
        except Exception as exc:
            try:
                self.log.debug(f"[NUIBridge] nt_strategy_id metadata write skipped: {exc}")
            except Exception:
                pass

    def _poll_recon_adopt_commands(self, _event=None) -> None:
        """Poll nui_commands for pending recon_adopt commands for this strategy.

        F-003: CLAIMS each row atomically (UPDATE ... WHERE status='pending' ...
        RETURNING) BEFORE dispatching ``_execute_recon_adopt``. The prior code
        did SELECT ... WHERE status='pending' then executed with NO claim, so a
        concurrent poll / restart-overlap could adopt the same unmanaged
        position twice. Mirrors the _poll_pending_nui_commands claim shape
        (per-row lease_id + 120s lease_expires_ts for reaper recovery); a racing
        poller's WHERE no longer matches, so exactly one consumer wins the
        SIMULTANEOUS race.

        Residual (F-003 R1 audit F003-1): this closes the simultaneous race but
        NOT reaper-churn re-execution — if _execute_recon_adopt runs >120s or
        the bridge crashes mid-adopt, the manager reaper resets the row to
        'pending' and a later poll re-claims + re-runs it. That is tolerated
        because _adopt_reconciled_position is idempotent (it early-returns when
        self.cache.position(position_id) already exists — that guard is
        load-bearing here). Full exactly-once across reaper churn is the op_id
        idempotency follow-up gated to BP-002.
        """
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE nui_commands
                       SET status = 'processing',
                           lifecycle_state = 'claimed',
                           lease_id = substring(replace(gen_random_uuid()::text, '-', '') FROM 1 FOR 16),
                           lease_expires_ts = now() + interval '120 seconds',
                           acked_at = now()
                     WHERE strategy_id = %s
                       -- I-2: case-insensitive (symmetry with the SDK daemon's
                       -- lower(command) NOT IN exclusion — else an un-normalized
                       -- RECON_ADOPT is claimed by neither consumer → orphaned).
                       AND lower(command) = 'recon_adopt'
                       AND status = 'pending'
                    RETURNING id, payload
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

    def _poll_pending_nui_commands(self, event=None) -> None:
        """Claim + dispatch kill_switch / force_exit from PG nui_commands.

        The bridge is the in-process, NT-event-loop, lifecycle-coupled consumer
        of these two operator commands. It is triggered both by the fast
        `nui_cmd_pending` LISTEN wake (typically <100ms) and by a 30s safety
        timer (backstop when LISTEN drops, N-22). Atomically claims rows with
        UPDATE...RETURNING so a concurrent consumer (LISTEN-drain vs poll,
        reaper re-queue, restart overlap) cannot double-dispatch.

        DISPATCH (Phase 15 M-CL3):
        - **force_exit** → `_publish_command_exec`: the bridge is the SOLE claimer
          but does NOT execute or complete it. It clears the lease (so no
          double-execute via reaper re-queue), publishes `commands.exec.{sid}` to
          the in-process strategy, and lets the CommandProjection complete the
          command from REAL order/position events. (Replaced the broken interim
          `cache.strategy()` in-process execute — that Cache method does not exist;
          forensics `_forensics/2026-06-16/FINDING_force_exit_bridge_silent_noop_drift.md`.)
        - **kill_switch** → `_handle_pg_command` + `_mark_command_done` (legacy
          in-process path; unified lifecycle in M-CL5). force_exit remains
          BRIDGE-EXCLUSIVE (the SDK excludes it from its own claim — no SDK race).

        A3.T5-β: claim mints a per-row lease_id + 120s lease_expires_ts so the
        manager's command reaper can recover stuck PROCESSING rows after a bridge
        crash, and so _mark_command_done can guard against clobbering a row the
        reaper re-claimed. For force_exit the lease is cleared on publish (the
        projection + M-CL3 reaper backstop own completion, not the lease-reaper).
        """
        if not self._pg_available:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE nui_commands
                       SET status = 'processing',
                           lifecycle_state = 'claimed',
                           lease_id = substring(replace(gen_random_uuid()::text, '-', '') FROM 1 FOR 16),
                           -- M-CL3 (audit M1/M2): force_exit is projection-completed,
                           -- NOT bridge-completed, so it must NOT carry a live lease
                           -- (a lease-reaper re-queue would cause a DOUBLE force_exit).
                           -- Claim it lease-free ATOMICALLY here — no two-commit window
                           -- between claim and a separate lease-clear. kill_switch keeps
                           -- the 120s crash-recovery lease (bridge completes it in-process).
                           -- I-2 (2026-06-24): lower(command) so an un-normalized
                           -- 'FORCE_EXIT' row is leased-free (NOT 120s). A wrong
                           -- lease here = lease-reaper re-queue = DOUBLE force_exit.
                           lease_expires_ts = CASE WHEN lower(command) = 'force_exit'
                                                   THEN NULL
                                                   ELSE now() + interval '120 seconds' END,
                           acked_at = now()
                     WHERE strategy_id = %s
                       -- I-2: case-insensitive claim so a future un-normalized
                       -- producer can't silently misroute force_exit to the SDK
                       -- legacy lane ("no handler registered" = flatten fails).
                       AND lower(command) IN ('kill_switch', 'force_exit')
                       AND status = 'pending'
                    RETURNING id, command, payload, lease_id
                    """,
                    (self._strategy_id,),
                )
                rows = cur.fetchall()
        except Exception as exc:
            self.log.warning(f"[NUIBridge] nui_commands fallback poll failed: {exc}")
            self._reconnect_pg()
            return

        for row in rows:
            command_id, command, payload_raw, lease_id = (
                # I-2: normalize the verb to lowercase so the case-insensitive
                # claim above dispatches correctly (the `command == "force_exit"`
                # branch below) for any un-normalized producer.
                int(row[0]), str(row[1]).lower(), row[2], str(row[3]) if row[3] is not None else None,
            )
            try:
                payload_str = (
                    payload_raw if isinstance(payload_raw, str)
                    else json.dumps(payload_raw or {})
                )
                if command == "force_exit":
                    # M-CL3: the bridge is the SOLE claimer of force_exit, but it does
                    # NOT execute or complete it. It PUBLISHES the command to the
                    # in-process strategy (commands.exec.{sid}); the strategy submits
                    # cmd-tagged close orders and the CommandProjection completes the
                    # command from REAL order/position events (no optimistic success).
                    self.log.info(
                        f"[NUIBridge] force_exit claimed id={command_id} → publishing "
                        f"commands.exec.{self._strategy_id}"
                    )
                    self._publish_command_exec(command_id, command, payload_str)
                else:
                    # kill_switch (legacy in-process execute + mark-done; unified
                    # lifecycle in M-CL5).
                    self.log.info(
                        f"[NUIBridge] Fallback poll dispatching: command={command} id={command_id}"
                    )
                    self._handle_pg_command(command, payload_str)
                    self._mark_command_done(
                        command_id, success=True, result="executed_via_fallback_poll",
                        lease_id=lease_id,
                    )
            except Exception as exc:
                self.log.warning(
                    f"[NUIBridge] Fallback poll dispatch failed command_id={command_id}: {exc}"
                )
                try:
                    self._mark_command_done(
                        command_id, success=False, error=str(exc), lease_id=lease_id,
                    )
                except Exception:
                    pass

    def _publish_command_exec(self, command_id: int, command: str, payload_str: str) -> None:
        """M-CL3: claim→publish a projection-completed order command to the strategy.

        The bridge claims force_exit (status='processing', lease already NULL from
        the atomic claim — see _poll_pending_nui_commands) but completion is owned
        by the CommandProjection (driven by real order/position events), NOT by the
        bridge. So we:
          1. Best-effort set lifecycle_state='claimed' (tolerates a pre-Re-Arm DB
             without init 48 — the projection sets the fine-grained states from order
             events regardless).
          2. Publish commands.exec.{sid} on the in-process msgbus. The strategy
             subscribes in on_start (M-CL3 3d) and submits cmd-tagged closes.
        Never marks the row done — that is the projection's job. A never-completing
        row is swept by the M-CL3 processing-age reaper backstop (3f), NOT by the
        lease-reaper (the lease is intentionally NULL → no double-execute).

        ⚠ 3c is NOT independently deployable: until 3d (strategy subscriber) and 3f
        (processing-age backstop) land, this publish has no consumer and the row
        would sit 'processing'. Do not Re-Arm/deploy M-CL3 before 3d+3f.
        """
        # (1) best-effort fine-grained 'claimed' (init 48 column; tolerate absence)
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    "UPDATE nui_commands SET lifecycle_state = 'claimed' "
                    "WHERE id = %s AND lifecycle_state IS DISTINCT FROM 'claimed'",
                    (command_id,),
                )
        except Exception as exc:
            self.log.debug(
                f"[NUIBridge] lifecycle_state 'claimed' write skipped for "
                f"command_id={command_id}: {exc} (init 48 applied?)"
            )
        # (2) publish to the strategy (in-process, on the NT loop)
        try:
            payload = json.loads(payload_str) if payload_str else {}
        except json.JSONDecodeError:
            payload = {"raw": payload_str}
        self._msgbus.publish(
            topic=f"commands.exec.{self._strategy_id}",
            msg={"command_id": command_id, "command": command, "payload": payload},
        )
        self.log.info(
            f"[NUIBridge] published commands.exec.{self._strategy_id} "
            f"command_id={command_id} command={command}"
        )

    def _execute_recon_adopt(self, command_id: int, payload: dict) -> None:
        """Inject a Position into NT cache from recon_adopt payload."""
        try:
            if self._adopt_reconciled_position(
                {**payload, "command_id": command_id},
                source="recon_adopt",
            ):
                position_id = str(payload.get("position_id") or "").strip()
                self._mark_command_done(
                    command_id,
                    success=True,
                    result=f"adopted into cache as {position_id or 'managed position'}",
                )
                return
            self._mark_command_done(command_id, success=False, error="recon_adopt failed")

        except Exception as exc:
            self.log.exception(f"[NUIBridge] recon_adopt unhandled exception (command_id={command_id}): %s", exc)
            try:
                self._mark_command_done(command_id, success=False,
                    error=f"unhandled exception: {exc}")
            except Exception:
                pass

    def _adopt_reconciled_position(self, payload: dict, source: str = "reconciliation") -> bool:
        """Inject a managed Position into NT cache from reconciliation truth."""
        symbol = str(payload.get("symbol", "")).strip().upper()
        direction = str(payload.get("direction", "")).strip().lower()
        try:
            qty_val = float(payload.get("qty", 0))
            entry_price_val = float(payload.get("entry_price", 0))
        except (TypeError, ValueError):
            self.log.warning(
                f"[NUIBridge] cache adopt skipped: non-numeric qty/entry_price payload={payload}",
            )
            return False
        if not symbol or direction not in ("long", "short") or qty_val <= 0 or entry_price_val <= 0:
            self.log.warning(
                f"[NUIBridge] cache adopt skipped: invalid payload symbol={symbol} "
                f"direction={direction} qty={qty_val} entry_price={entry_price_val}",
            )
            return False

        instrument = self._resolve_instrument_for_symbol(symbol)
        if instrument is None:
            self.log.warning(
                f"[NUIBridge] cache adopt skipped: no cached instrument for symbol={symbol}",
            )
            return False

        position_id_raw = str(payload.get("position_id") or "").strip()
        position_id = (
            PositionId(position_id_raw)
            if position_id_raw
            else PositionId(f"ADOPT-{instrument.id.value}-{direction.upper()}")
        )
        if self.cache.position(position_id) is not None:
            return True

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
            self.log.warning("[NUIBridge] cache adopt skipped: no account registered in cache")
            return False

        nt_strategy_id: Optional[StrategyId] = None
        cache_ids = list(self.cache.strategy_ids())
        if cache_ids:
            nt_strategy_id = cache_ids[0]
        elif self._last_seen_nt_strategy_id is not None:
            nt_strategy_id = self._last_seen_nt_strategy_id
        else:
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
                "[NUIBridge] cache adopt deferred: no NT StrategyId in cache or order history yet",
            )
            return False

        # OMS type for the adopted position. NT `Cache` exposes no Strategy-object
        # getter (`cache.strategy()` does not exist), so the prior resolve-from-
        # strategy attempt ALWAYS fell through its except to this NETTING default —
        # i.e. NETTING is the established effective behavior. Keep that explicitly
        # rather than leave a dead broken call. (Phase 15 M-CL3 cleanup.)
        oms_type = OmsType.NETTING

        ts_now_ns = self.clock.timestamp_ns()
        short_uid = UUID4().value.replace("-", "")[:8]
        client_oid = ClientOrderId(
            f"ADOPT-{short_uid}-{direction[:1].upper()}-{int(ts_now_ns) % 10**10}",
        )
        venue_oid = VenueOrderId(f"V-{short_uid}")
        trade_oid = TradeId(f"T-ADOPT-{short_uid}")
        order_side = OrderSide.BUY if direction == "long" else OrderSide.SELL

        try:
            fill_qty = Quantity(qty_val, instrument.size_precision)
            fill_px = Price(entry_price_val, instrument.price_precision)
        except Exception as exc:
            self.log.warning(f"[NUIBridge] cache adopt qty/price build failed: {exc}")
            return False

        quote_currency = instrument.quote_currency
        info = {"adopted_from_pg": True, "source": source}
        if payload.get("command_id") is not None:
            info["command_id"] = payload.get("command_id")
        try:
            fill = OrderFilled(
                trader_id=self.trader_id,
                strategy_id=nt_strategy_id,
                instrument_id=instrument.id,
                client_order_id=client_oid,
                venue_order_id=venue_oid,
                account_id=account_id,
                trade_id=trade_oid,
                position_id=position_id,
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
                info=info,
            )
            position = Position(instrument=instrument, fill=fill)
            self.cache.add_position(position, oms_type)
        except Exception as exc:
            self.log.warning(f"[NUIBridge] cache adopt failed: {exc}")
            return False

        try:
            self.subscribe_mark_prices(instrument.id)
        except Exception:
            pass
        self.log.info(
            f"[NUIBridge] cache adopt inserted {instrument.id.value} side={direction} "
            f"qty={qty_val} entry={entry_price_val} pos_id={position_id.value} source={source}",
        )
        return True

    def _purge_nt_phantom_position(self, action: Any) -> bool:
        """Remove an NT-only phantom position from cache without touching venue/PG."""
        position_id_raw = str((action.nt_state or {}).get("position_id") or "").strip()
        if not position_id_raw:
            self.log.warning(
                f"[NUIBridge] cache purge skipped: missing position_id for {action.symbol}/{action.direction}",
            )
            return False
        try:
            self.cache.purge_position(PositionId(position_id_raw), purge_from_database=False)
            self.log.info(f"[NUIBridge] purged NT-only phantom position {position_id_raw}")
            return True
        except Exception as exc:
            self.log.warning(f"[NUIBridge] cache purge failed for {position_id_raw}: {exc}")
            return False

    def _reconciliation_adopt_payload(self, action: Any) -> dict[str, Any] | None:
        pg_state = getattr(action, "pg_state", {}) or {}
        binance_state = getattr(action, "binance_state", {}) or {}
        qty = _positive_decimal_str(
            binance_state.get("quantity"),
            pg_state.get("qty"),
        )
        entry_price = _positive_decimal_str(
            binance_state.get("entry_price"),
            pg_state.get("entry_price"),
        )
        position_id = str(pg_state.get("nt_position_id") or "").strip()
        if Decimal(qty) <= 0 or Decimal(entry_price) <= 0:
            return None
        return {
            "symbol": getattr(action, "symbol", ""),
            "direction": getattr(action, "direction", "long"),
            "qty": qty,
            "entry_price": entry_price,
            "position_id": position_id or None,
        }

    def _heal_nt_cache_from_reconciliation(self, actions: list[Any]) -> dict[str, int]:
        """Repair NT cache after reconciliation detects stale or phantom state."""
        adopted = 0
        purged = 0
        failed = 0
        for action in actions:
            action_type = str(getattr(action, "action_type", "") or "")
            if action_type in {"CACHE_MISSING", "MISSED_INSERTED"}:
                payload = self._reconciliation_adopt_payload(action)
                if payload is None:
                    continue
                if self._adopt_reconciled_position(payload, source="reconciliation"):
                    adopted += 1
                else:
                    failed += 1
            elif action_type == "NT_ONLY_PHANTOM":
                if self._purge_nt_phantom_position(action):
                    purged += 1
                else:
                    failed += 1
        return {
            "cache_adopted": adopted,
            "cache_purged": purged,
            "cache_failed": failed,
        }

    def _resolve_instrument_for_symbol(self, short_symbol: str):
        """Find the NT Instrument whose id matches a short symbol."""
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
            if "." in s:
                s = s.split(".")[0]
            if "-" in s:
                s = s.split("-")[0]
            if s.startswith("1000"):
                s = s[4:]
            for suffix in ("USDT", "BUSD", "USDC", "USD"):
                if s.endswith(suffix):
                    return s[: -len(suffix)]
            return s

        candidates = [inst for inst in all_instruments if _normalize(inst.id.symbol.value) == target]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            # WS-2.1 hardening (2026-05-01): prefer canonical quote currency
            # (USDT > USDC > ...) before falling back to lexical tie-break.
            for quote in _QUOTE_PRIORITY:
                for cand in candidates:
                    cand_id = str(getattr(cand, "id", cand))
                    if (
                        cand_id.endswith(quote)
                        or f"{quote}-PERP" in cand_id
                        or f"{quote}.BINANCE" in cand_id
                    ):
                        return cand
            candidates.sort(key=lambda i: i.id.value)
            return candidates[0]
        return None

    def _mark_command_done(self, command_id: int, success: bool,
                           result: Optional[str] = None,
                           error: Optional[str] = None,
                           lease_id: Optional[str] = None) -> None:
        """Mark a nui_commands row as done/failed.

        A3.T5-β: when ``lease_id`` is provided the WHERE clause guards on it
        so a delayed completion write cannot clobber a row the manager reaper
        has already bumped back to PENDING (and possibly re-claimed by a fresh
        poll). 0 rows affected in that case is logged but non-fatal — the new
        claim now owns the row (mirrors sdk/client.py::complete_command).
        """
        if not self._pg_available:
            return
        status_value = "done" if success else "failed"
        lifecycle_state = "completed" if success else "failed"
        detail = error or result
        try:
            with self._pg_conn.cursor() as cur:
                if lease_id is not None:
                    cur.execute(
                        """
                        UPDATE nui_commands
                           SET status = %s,
                               lifecycle_state = %s,
                               completed_at = now(),
                               acked_at = COALESCE(acked_at, now()),
                               error_detail = %s
                         WHERE id = %s AND lease_id = %s
                        """,
                        (status_value, lifecycle_state, detail, command_id, lease_id),
                    )
                    if cur.rowcount == 0:
                        self.log.warning(
                            f"[NUIBridge] lease lost for cmd_id={command_id} "
                            f"(reaper re-claimed); completion not written"
                        )
                else:
                    cur.execute(
                        """
                        UPDATE nui_commands
                           SET status = %s,
                               lifecycle_state = %s,
                               completed_at = now(),
                               acked_at = COALESCE(acked_at, now()),
                               error_detail = %s
                         WHERE id = %s
                        """,
                        (status_value, lifecycle_state, detail, command_id),
                    )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] mark_command_done failed (command_id={command_id}): {exc}")
            self._reconnect_pg()

    def on_funding_rate(self, funding_rate) -> None:
        """Handle funding rate updates."""
        self._pg_notify("FUNDING_RATE", {
            "instrument_id": str(funding_rate.instrument_id),
            "rate": str(funding_rate.rate),
            "ts_event": funding_rate.ts_event,
        })

    def on_data(self, data) -> None:
        """Publish Binance index/basis visibility."""
        if not _BINANCE_INDEX_PRICE_AVAILABLE or not isinstance(data, _BinanceFuturesMarkPriceUpdate):
            return
        try:
            iid_str = str(data.instrument_id)
            now_ns = data.ts_event
            if now_ns - self._index_last_notify_ns.get(iid_str, 0) < 5_000_000_000:
                return
            self._index_last_notify_ns[iid_str] = now_ns
            index = float(data.index)
            if index == 0:
                return
            mark = float(data.mark)
            self._pg_notify("INDEX_PRICE", {
                "instrument_id": iid_str,
                "mark_price": mark,
                "index_price": index,
                "basis_pct": round((mark - index) / index * 100.0, 4),
                "ts_event": now_ns,
            })
        except Exception as exc:
            self.log.debug(f"[NUIBridge] index price extract failed: {exc}")

    # ── Dynamic Data Subscriptions (AL-P1-DATA-001/002) ────────────────

    def _subscribe_instrument_data(self, instrument_id) -> None:
        """Subscribe to supported mark, quote/trade, and status streams."""
        iid = instrument_id
        account_type = str(getattr(self.config, "account_type", "futures") or "futures").lower()
        supports_futures_index_data = _BINANCE_INDEX_PRICE_AVAILABLE and account_type != "spot"
        if iid not in self._mark_subscribed:
            try:
                self.subscribe_mark_prices(iid)
                self._mark_subscribed.add(iid)
            except Exception as exc:
                self.log.debug(f"[NUIBridge] mark price subscribe skipped for {iid}: {exc}")
            # AL-P3-DATA-006: also subscribe to raw BinanceFuturesMarkPriceUpdate which
            # carries .index alongside .mark — on_data() extracts it for basis display.
            if supports_futures_index_data:
                try:
                    self.subscribe_data(
                        _DataType(_BinanceFuturesMarkPriceUpdate, metadata={"instrument_id": iid}),
                        instrument_id=iid,
                    )
                except Exception as exc:
                    self.log.debug(f"[NUIBridge] index price subscribe skipped for {iid}: {exc}")
        if self.config.enable_funding_subscriptions and iid not in self._funding_subscribed:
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
        if self.config.enable_instrument_status_subscriptions and iid not in self._status_subscribed:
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
        account_type = str(getattr(self.config, "account_type", "futures") or "futures").lower()
        supports_futures_index_data = _BINANCE_INDEX_PRICE_AVAILABLE and account_type != "spot"
        if iid in self._mark_subscribed:
            # Binance futures mark-price unsubscribe is not implemented in the
            # current NT adapter. Keep the subscription tracked so later opens
            # do not submit duplicate subscribe requests, and let container
            # restart be the teardown boundary for this stream type.
            self.log.debug(
                f"[NUIBridge] mark price unsubscribe suppressed for {iid}: "
                "Binance adapter does not implement it"
            )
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
        # AL-P3-DATA-006: unsubscribe index price custom data
        if supports_futures_index_data:
            try:
                self.unsubscribe_data(
                    _DataType(_BinanceFuturesMarkPriceUpdate, metadata={"instrument_id": iid}),
                    instrument_id=iid,
                )
            except Exception:
                pass
        self._index_last_notify_ns.pop(str(iid), None)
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
            self.log.warning(
                "[NUIBridge] psycopg2 not available — PG disabled | "
                "error_code=PSYCOPG2_UNAVAILABLE component=NUIBridgeActor severity=WARNING",
            )
            return

        _read_dsn = _import_read_dsn()

        dsn = self._pg_conn_dsn or (_read_dsn() if _read_dsn else None)
        if not dsn:
            self.log.warning("[NUIBridge] No PG DSN found — PG disabled")
            return

        try:
            raw_conn = psycopg2.connect(
                dsn,
                connect_timeout=3,
                options="-c statement_timeout=10000",
            )
            raw_conn.autocommit = True  # NOTIFY requires autocommit
            # Wrap in the thread-safe proxy so every _pg_conn cursor/commit/autocommit
            # access serialises on _pg_lock (event-loop tick writes vs Tokio-thread
            # recon — see _LockedPgConn). No call-site changes needed.
            self._pg_conn = _LockedPgConn(self._pg_lock, raw_conn)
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

    def _ensure_pg_available(self) -> bool:
        """Reconnect the bridge write connection when hot data paths notice PG is down."""
        if self._pg_available and self._pg_conn is not None:
            return True

        now = time.monotonic()
        reconnect_at = float(getattr(self, "_pg_reconnect_at", 0.0) or 0.0)
        if now < reconnect_at:
            return False

        self._pg_reconnect_at = now + 5.0
        self._log_pg_write_reconnect("warning", "[NUIBridge] PG write connection unavailable; attempting reconnect")
        self._reconnect_pg()
        ok = bool(self._pg_available and self._pg_conn is not None)
        if ok:
            self._log_pg_write_reconnect("info", "[NUIBridge] PG write connection reconnected")
        return ok

    def _log_pg_write_reconnect(self, level: str, message: str) -> None:
        try:
            logger = self.log
        except Exception:
            logger = logging.getLogger(__name__)
        if logger is None:
            logger = logging.getLogger(__name__)
        getattr(logger, level)(message)

    def _pg_write_connection_watchdog(self, event=None) -> None:
        """Probe and self-heal the bridge write connection independent of LISTEN."""
        if not self._ensure_pg_available():
            return

        try:
            with self._pg_conn.cursor() as cur:
                cur.execute("SELECT 1")
        except Exception as exc:
            self._log_pg_write_reconnect(
                "warning",
                f"[NUIBridge] PG write watchdog probe failed: {exc}",
            )
            self._reconnect_pg()

    def _insert_order_event(self, row: dict[str, Any]) -> int | None:
        """INSERT a row into order_events table (AL-P1-OEVT-001).

        I-4 H1: ``row["tags"]`` (the cached Order's tags, e.g.
        ``["safety", "cmd:53"]``) is written to the ``order_events.tags`` column
        (NT-V3 migration 51) so the Failed Entries panel can badge protective /
        exit orders. That column is apply-gated, so the write SELF-HEALS across
        the migration boundary instead of relying on a connect-time probe:

          * ``tags`` present   → attempt the tags-carrying INSERT; if the column
            is not yet applied the statement raises, so retry once WITHOUT tags
            — the order-event row is never dropped for a missing column.
          * ``tags`` empty/None → the historical no-tags INSERT directly. This is
            the common path (most orders are untagged), so it never makes a
            doomed first attempt.

        This mirrors ``pg_trade_writer.write_order_event`` (both writers store
        identical values for the same input) and REPLACES the prior
        ``_order_events_has_tags`` connect-probe, whose result latched stale
        (``current_schema()`` returned 0 rows once at connect) and then, because
        the probe only re-ran on reconnect, silently dropped EVERY tag for the
        life of a healthy long-lived connection — fleet-wide (forensics
        ``_forensics/2026-07-03/i4-tags-proof/RESULT.md``).

        The no-tags downgrade fires ONLY on SQLSTATE 42703 (``UndefinedColumn``)
        — the genuine pre-migration case. A transient failure (statement_timeout,
        deadlock, socket blip) is NOT downgraded: downgrading it would either
        strip tags off a protective order that mattered, or — because a statement
        can commit server-side yet still raise on the client and order_events has
        no natural-key unique constraint — duplicate the row. Such errors fall
        through to log + reconnect so the row is retried intact. A guarded
        rollback precedes the retry: the bridge conn is autocommit (NOTIFY), but
        recon toggles it to autocommit=False for its transactions and only LOGS
        if the restore fails — so the retry must clear any inherited aborted
        transaction first (as ``pg_trade_writer`` does).
        """
        if not self._pg_available:
            return
        # empty list / None → historical no-tags INSERT (never a doomed attempt)
        want_tags = bool(row.get("tags"))

        def _do_insert(with_tags: bool) -> int | None:
            cols_tail = ", tags" if with_tags else ""
            vals_tail = ", %(tags)s" if with_tags else ""
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO order_events
                        (event_type, trader_id, strategy_id, instrument_id,
                         client_order_id, venue_order_id, account_id,
                         side, order_type, quantity, price, trigger_price,
                         reason, last_qty, last_px, cum_qty, avg_px,
                         commission, liquidity_side,
                         reconciliation, ts_event, ts_init{cols_tail})
                    VALUES
                        (%(event_type)s, %(trader_id)s, %(strategy_id)s, %(instrument_id)s,
                         %(client_order_id)s, %(venue_order_id)s, %(account_id)s,
                         %(side)s, %(order_type)s, %(quantity)s, %(price)s, %(trigger_price)s,
                         %(reason)s, %(last_qty)s, %(last_px)s, %(cum_qty)s, %(avg_px)s,
                         %(commission)s, %(liquidity_side)s,
                         %(reconciliation)s, %(ts_event)s, %(ts_init)s{vals_tail})
                    RETURNING id
                    """,
                    row,
                )
                # Lightweight legacy unit-test cursors predate RETURNING support.
                # Production psycopg2 cursors always provide fetchone().
                fetchone = getattr(cur, "fetchone", None)
                result = fetchone() if callable(fetchone) else None
                return int(result[0]) if result and result[0] is not None else None

        try:
            return _do_insert(want_tags)
        except Exception as exc:
            # I-4 H1: downgrade to the no-tags INSERT ONLY when the tags column is
            # genuinely absent (SQLSTATE 42703 UndefinedColumn) — never on a
            # transient error, which would strip tags or duplicate the row.
            if want_tags and getattr(exc, "pgcode", None) == "42703":
                try:
                    # recon can leave this shared conn in an aborted txn if its
                    # autocommit restore failed — clear it before the retry.
                    try:
                        self._pg_conn.rollback()
                    except Exception:
                        pass
                    order_event_id = _do_insert(False)
                    # getattr-guarded so a hot module reimport onto an actor
                    # constructed before this attr existed can't AttributeError.
                    if not getattr(self, "_order_events_tags_absent_logged", False):
                        self._order_events_tags_absent_logged = True
                        self.log.info(
                            "[NUIBridge] order_events.tags column absent — persisting "
                            "order events WITHOUT tags until migration 51 applies"
                        )
                    return order_event_id
                except Exception as exc2:
                    self.log.warning(f"[NUIBridge] insert order_event no-tags retry failed: {exc2} (with-tags cause: {exc}) | error_code=PG_INSERT_FAIL table=order_events component=NUIBridgeActor severity=WARNING")
                    self._reconnect_pg()
                    return
            self.log.warning(f"[NUIBridge] insert order_event failed: {exc} | error_code=PG_INSERT_FAIL table=order_events error_description={str(exc)} component=NUIBridgeActor severity=WARNING")
            self._reconnect_pg()

    def _insert_funding_adjustment(self, row: dict[str, Any]) -> bool:
        """INSERT a funding/commission adjustment (AL-P1-POSADJ-001).

        Idempotent on the natural event identity
        (position_id, ts_event, adjustment_type): a bridge reconnect/replay
        re-emitting the same PositionAdjusted event is silently skipped via
        ON CONFLICT DO NOTHING instead of double-counting funding PnL. This is
        the coupled writer half of migration 44_funding_adjustments_unique.sql,
        whose UNIQUE index (uniq_funding_adj_position_ts_type) is the arbiter.

        The bare (untargeted) ON CONFLICT is deliberate: with no matching
        unique/exclusion constraint it is a plain INSERT (never raises 42P10),
        so this writer is safe to deploy before OR after the index is applied —
        it simply becomes deduplicating once the index exists. `id` is
        BIGSERIAL and never supplied here, so the natural-key index is the only
        arbiter that can ever fire. DO NOTHING (not DO UPDATE) keeps the first
        value; funding/commission amounts are immutable once settled, so a
        corrected re-emit at the same key is not expected (migration 44 header).
        """
        if not self._pg_available:
            return False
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
                    ON CONFLICT DO NOTHING
                    """,
                    row,
                )
            return True
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert funding_adjustment failed: {exc}")
            self._reconnect_pg()
            return False

    def _update_live_trade_position(self, event) -> None:
        """Refresh non-authoritative live fields from PositionChanged.

        PositionChanged reflects NT's local cache position, not venue truth.
        Quantity / direction / entry_price are updated from native
        PositionStatusReport handling instead.
        """
        if not self._pg_available:
            return
        manager_strategy_id = str(getattr(self, "_strategy_id", "") or "").strip()
        nt_strategy_id = str(getattr(event, "strategy_id", "") or "").strip()
        instrument_obj = getattr(event, "instrument_id", None)
        instrument_id = str(instrument_obj or "").strip()
        venue_obj = getattr(instrument_obj, "venue", None)
        venue = str(getattr(venue_obj, "value", None) or venue_obj or "").strip().upper()
        if not venue and "." in instrument_id:
            venue = instrument_id.rsplit(".", 1)[-1].strip().upper()
        account_id = str(getattr(event, "account_id", "") or "").strip()
        position_mode = str(getattr(self.config, "oms_type", "") or "").strip().upper()
        nt_position_id = str(getattr(event, "position_id", "") or "").strip()
        opening_order_id = str(
            getattr(event, "opening_order_id", "") or "",
        ).strip()
        if (
            not manager_strategy_id
            or not nt_strategy_id
            or not venue
            or not account_id
            or position_mode not in {"HEDGING", "NETTING"}
            or not instrument_id
            or not nt_position_id
            or not opening_order_id
        ):
            self.log.warning(
                "[NUIBridge] PositionChanged lacks complete immutable route; "
                "live_trades telemetry update quarantined",
            )
            return
        upnl = None
        try:
            upnl_obj = getattr(event, "unrealized_pnl", None)
            if upnl_obj is not None:
                upnl = float(upnl_obj.as_double()) if hasattr(upnl_obj, "as_double") else float(upnl_obj)
        except Exception:
            upnl = None
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    WITH exact_target AS (
                        SELECT min(id) AS id
                        FROM live_trades
                        WHERE strategy_id = %(manager_strategy_id)s
                          AND nt_strategy_id = %(nt_strategy_id)s
                          AND venue = %(venue)s
                          AND account_id = %(account_id)s
                          AND declared_position_mode = %(position_mode)s
                          AND position_mode_source = 'runner_config'
                          AND instrument_id = %(instrument_id)s
                          AND nt_position_id = %(nt_position_id)s
                          AND NULLIF(BTRIM(opening_order_id), '') IS NOT NULL
                          AND opening_order_id = %(opening_order_id)s
                          AND status = 'open'
                        HAVING count(*) = 1
                    )
                    UPDATE live_trades
                    SET upnl_usdt     = COALESCE(%(upnl)s, upnl_usdt),
                        upnl_usdt_num = COALESCE(%(upnl)s, upnl_usdt_num)  -- T-P2-03: upnl_usdt_num companion (post-003 column)
                    WHERE id IN (SELECT id FROM exact_target)
                    """,
                    {
                        "manager_strategy_id": manager_strategy_id,
                        "nt_strategy_id": nt_strategy_id,
                        "venue": venue,
                        "account_id": account_id,
                        "position_mode": position_mode,
                        "instrument_id": instrument_id,
                        "nt_position_id": nt_position_id,
                        "opening_order_id": opening_order_id,
                        "upnl": upnl,
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] update live_trade failed: {exc}")
            self._reconnect_pg()

    def _update_live_trade_close_fields(self, event) -> str | None:
        """UPDATE live_trades with position detail fields on close (AL-P2-POS-001).

        Returns the row's effective close ``reason`` (``RETURNING reason``) so
        the TRADE_EXIT notification can carry it, or ``None`` when PG is
        unavailable or the UPDATE was a no-op (row already closed by recon).

        Extracts peak_qty, duration_ns, avg_px_close, realized_return from the
        PositionClosed event. Commissions come from the Position object in cache.
        pnl_usdt is written from event.realized_pnl (NT core fee-netted value).
        fee_usdt is extracted from the commissions JSONB (USDT sum).

        Phase 15 3G-C: this is also the AUTHORITATIVE, event-driven close
        writeback for the row's lifecycle status. It deterministically sets
        ``status='closed'`` + ``exit_price`` + ``exit_ts``/``exit_ts_ns`` here, in
        the same path that fires on PositionClosed — NOT via the lagging
        reconciliation loop. Without this the row stayed ``status='open'`` after a
        successful close (a force_exit could complete + the venue go flat while
        the dashboard still showed the position open, until recon eventually
        caught up).

        The write requires the complete event/runtime route and targets only
        open rows in that exact manager/NT-strategy/venue/account/mode/
        instrument/PositionId scope. A replay is therefore a no-op, while a
        PositionId reused in another account or broker can never be selected.
        ``qty`` is left as the entry size (mirrors the recon close
        representation — preserves the historical trade size; closed rows are
        excluded from open queries by ``status``, not ``qty``).
        """
        if not self._pg_available:
            return None

        manager_strategy_id = str(getattr(self, "_strategy_id", "") or "").strip()
        nt_strategy_id = str(getattr(event, "strategy_id", "") or "").strip()
        instrument_obj = getattr(event, "instrument_id", None)
        instrument_id = str(instrument_obj or "").strip()
        venue_obj = getattr(instrument_obj, "venue", None)
        venue = str(getattr(venue_obj, "value", None) or venue_obj or "").strip().upper()
        if not venue and "." in instrument_id:
            venue = instrument_id.rsplit(".", 1)[-1].strip().upper()
        account_id = str(getattr(event, "account_id", "") or "").strip()
        position_mode = str(getattr(self.config, "oms_type", "") or "").strip().upper()
        nt_position_id = str(getattr(event, "position_id", "") or "").strip()
        pos = self.cache.position(event.position_id)
        opening_order_id = str(
            getattr(event, "opening_order_id", "")
            or getattr(pos, "opening_order_id", "")
            or "",
        ).strip()
        if (
            not manager_strategy_id
            or not nt_strategy_id
            or not venue
            or not account_id
            or position_mode not in {"HEDGING", "NETTING"}
            or not instrument_id
            or not nt_position_id
            or not opening_order_id
        ):
            self.log.warning(
                "[NUIBridge] PositionClosed lacks complete immutable route; "
                "live_trades close writeback quarantined",
            )
            return None

        # Build commissions JSONB from Position cache (Position.commissions() → list[Money])
        commissions_json = None
        if pos is not None:
            try:
                comm_list = pos.commissions()
                if comm_list:
                    commissions_json = json.dumps(
                        {str(m.currency): float(m.as_double()) for m in comm_list}
                    )
            except Exception:
                pass

        # fee_usdt: USDT commission sum from commissions JSONB (covers USDT and USDT.P)
        fee_usdt_val = None
        if commissions_json:
            comm_dict = json.loads(commissions_json)
            fee_usdt_val = (
                comm_dict.get("USDT")
                or comm_dict.get("USDT.P")
                or next(iter(comm_dict.values()), None)
            )

        # pnl_usdt: NT core Position.realized_pnl — fee-netted (commission deducted per fill)
        pnl_usdt_val = (
            float(event.realized_pnl.as_double())
            if event.realized_pnl is not None
            else None
        )

        # 3G-C: derive the authoritative close price + timestamp from the event.
        try:
            exit_price_val = (
                float(event.avg_px_close) if event.avg_px_close is not None else None
            )
        except (TypeError, ValueError):
            exit_price_val = None
        exit_ts_ns_val = (
            int(event.ts_event) if getattr(event, "ts_event", None) is not None else None
        )
        exit_ts_epoch_val = exit_ts_ns_val / 1e9 if exit_ts_ns_val is not None else None

        try:
            with self._pg_conn.cursor() as cur:
                closing_oid = str(event.closing_order_id) if event.closing_order_id else None
                cur.execute(
                    """
                    WITH exact_target AS (
                        SELECT min(id) AS id
                        FROM live_trades
                        WHERE strategy_id = %(manager_strategy_id)s
                          AND nt_strategy_id = %(nt_strategy_id)s
                          AND venue = %(venue)s
                          AND account_id = %(account_id)s
                          AND declared_position_mode = %(position_mode)s
                          AND position_mode_source = 'runner_config'
                          AND instrument_id = %(instrument_id)s
                          AND nt_position_id = %(nt_position_id)s
                          AND NULLIF(BTRIM(opening_order_id), '') IS NOT NULL
                          AND opening_order_id = %(opening_order_id)s
                          AND status = 'open'
                        HAVING count(*) = 1
                    )
                    UPDATE live_trades
                    SET peak_qty         = %(peak_qty)s,
                        duration_ns      = %(duration_ns)s,
                        avg_px_close     = %(avg_px_close)s,
                        realized_return  = %(realized_return)s,
                        commissions      = %(commissions)s::jsonb,
                        pnl_currency     = %(pnl_currency)s,
                        closing_order_id = %(closing_order_id)s,
                        pnl_usdt         = %(pnl_usdt)s,
                        pnl_usdt_num     = %(pnl_usdt)s,  -- T-P2-03: pnl_usdt_num companion
                        fee_usdt         = %(fee_usdt)s,
                        fee_usdt_num     = %(fee_usdt)s,  -- T-P2-03: fee_usdt_num companion
                        -- 3G-C: authoritative event-driven close writeback.
                        -- PositionClosed can arrive after a strategy-side writer
                        -- has already marked the row closed with preliminary PnL,
                        -- so event values repair existing close fields when present.
                        status           = 'closed',
                        exit_price       = COALESCE(%(exit_price)s, exit_price),
                        exit_price_num   = COALESCE(%(exit_price)s, exit_price_num),  -- T-P2-03: exit_price_num companion
                        exit_ts          = COALESCE(to_timestamp(%(exit_ts_epoch)s), exit_ts),
                        exit_ts_ns       = COALESCE(%(exit_ts_ns)s, exit_ts_ns),
                        recon_status     = COALESCE(recon_status, 'event_closed'),
                        recon_ts         = COALESCE(recon_ts, now()),
                        reason           = COALESCE(reason, 'Position closed')
                    WHERE id IN (SELECT id FROM exact_target)
                    RETURNING reason
                    """,
                    {
                        "manager_strategy_id": manager_strategy_id,
                        "nt_strategy_id": nt_strategy_id,
                        "venue": venue,
                        "account_id": account_id,
                        "position_mode": position_mode,
                        "instrument_id": instrument_id,
                        "nt_position_id": nt_position_id,
                        "opening_order_id": opening_order_id,
                        "peak_qty": float(event.peak_qty),
                        "duration_ns": event.duration_ns,
                        "avg_px_close": event.avg_px_close,
                        "realized_return": event.realized_return,
                        "commissions": commissions_json,
                        "pnl_currency": str(event.currency) if event.currency else "USDT",
                        "closing_order_id": closing_oid,
                        "pnl_usdt": pnl_usdt_val,
                        "fee_usdt": fee_usdt_val,
                        "exit_price": exit_price_val,
                        "exit_ts_epoch": exit_ts_epoch_val,
                        "exit_ts_ns": exit_ts_ns_val,
                    },
                )
                # RETURNING is empty when the WHERE (status='open') matched no
                # row — i.e. recon already closed it. In that no-op case there
                # is no reason to surface; the caller omits the reason line.
                _row = cur.fetchone()
                return _row[0] if _row else None
        except Exception as exc:
            self.log.warning(f"[NUIBridge] update live_trade close fields failed: {exc}")
            self._reconnect_pg()
            return None

    def _insert_reservation_lifecycle_event(
        self,
        reservation_id: str,
        row: dict[str, Any],
    ) -> int | None:
        """Persist bound lifecycle evidence under the revision-016 pool lock."""
        if not self._pg_available or self._pg_conn is None:
            return None
        try:
            payload = json.dumps(
                row,
                allow_nan=False,
                separators=(",", ":"),
                sort_keys=True,
            )
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    "SELECT public.record_strategy_reservation_lifecycle_event(%s,%s::jsonb)",
                    (reservation_id, payload),
                )
                result = cur.fetchone()
                return int(result[0]) if result and result[0] is not None else None
        except Exception as exc:
            self.log.warning(
                "[NUIBridge] protected reservation lifecycle write failed: %s",
                exc,
            )
            return None

    def _insert_component_state(self, row: dict[str, Any]) -> None:
        """INSERT a component state transition (AL-P2-ARCH-002).

        Plan 14 S3: component_state_log → events(category='component_state').
        type=state; the non-discriminator columns live in payload. Readers
        (/component-states, /component-health) order by created_at (DEFAULT now())
        and read ts_event/ts_init from payload as bigint ns (14b §8). events.ts is
        omitted → DEFAULT now().
        """
        if not self._pg_available:
            return
        try:
            payload = json.dumps({
                "trader_id": row.get("trader_id"),
                "component_id": row.get("component_id"),
                "component_type": row.get("component_type"),
                "ts_event": row.get("ts_event"),
                "ts_init": row.get("ts_init"),
            })
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO events (category, type, payload)
                    VALUES ('component_state', %(state)s, %(payload)s::jsonb)
                    """,
                    {"state": row.get("state"), "payload": payload},
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert component_state failed: {exc}")
            self._reconnect_pg()

    def _upsert_quote_snapshot(self, row: dict[str, Any]) -> None:
        """UPSERT latest quote for an instrument (AL-P2-DATA-001/007)."""
        if not self._ensure_pg_available():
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
        """INSERT instrument status event (AL-P2-DATA-004).

        Plan 14 S3: instrument_status_log → events(category='instrument_status').
        type=action; instrument_id kept as a top-level column; the rest in payload
        (14b §8). Reader /instrument-status reads is_trading/is_quoting as ::boolean
        and ts_event as ::bigint from payload, ordered by created_at.
        """
        if not self._pg_available:
            return
        try:
            payload = json.dumps({
                "reason": row.get("reason"),
                "trading_event": row.get("trading_event"),
                "is_trading": row.get("is_trading"),
                "is_quoting": row.get("is_quoting"),
                "ts_event": row.get("ts_event"),
            })
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO events (category, type, instrument_id, payload)
                    VALUES ('instrument_status', %(action)s, %(instrument_id)s,
                            %(payload)s::jsonb)
                    """,
                    {
                        "action": row.get("action"),
                        "instrument_id": row.get("instrument_id"),
                        "payload": payload,
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert instrument_status failed: {exc}")
            self._reconnect_pg()

    def _insert_portfolio_stat(self, row: dict[str, Any]) -> None:
        """UPSERT a portfolio statistic value (AL-P2-STAT-001; F-001).

        ON CONFLICT keeps exactly one current row per (strategy_id, stat_name,
        currency) — the readers only want the latest — instead of appending
        forever (the portfolio_stats disk-bomb). The unique key is the
        expression index uidx_portfolio_stats_key (COALESCE(currency,'')) from
        init/40_portfolio_stats_covering_indexes.sql; created_at is refreshed so
        the diagnostics latest-value query still orders correctly.
        """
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
                    ON CONFLICT (strategy_id, stat_name, COALESCE(currency, ''))
                    DO UPDATE SET
                        stat_value    = EXCLUDED.stat_value,
                        ts_calculated = EXCLUDED.ts_calculated,
                        created_at    = now()
                    """,
                    row,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert portfolio_stat failed: {exc}")
            self._reconnect_pg()

    def _insert_portfolio_stats_batch(self, rows: list[dict[str, Any]]) -> None:
        """UPSERT multiple portfolio stat rows in a single round-trip (F-001).

        Same ON CONFLICT upsert-to-latest as _insert_portfolio_stat — one
        current row per (strategy_id, stat_name, currency), not unbounded
        history.
        """
        if not self._pg_available or not rows:
            return
        try:
            with self._pg_conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO portfolio_stats
                        (strategy_id, stat_name, stat_value, currency, ts_calculated)
                    VALUES
                        (%(strategy_id)s, %(stat_name)s, %(stat_value)s,
                         %(currency)s, %(ts_calculated)s)
                    ON CONFLICT (strategy_id, stat_name, COALESCE(currency, ''))
                    DO UPDATE SET
                        stat_value    = EXCLUDED.stat_value,
                        ts_calculated = EXCLUDED.ts_calculated,
                        created_at    = now()
                    """,
                    rows,
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] batch insert portfolio_stats failed: {exc}")
            self._reconnect_pg()

    @staticmethod
    def _normalize_regime_bucket(raw_state: str | None) -> str:
        state = str(raw_state or "").strip().upper()
        if not state:
            return "unknown"
        if state.startswith(("A", "B")) or "BULL" in state:
            return "bull"
        if state.startswith(("C", "D")) or "BEAR" in state:
            return "bear"
        if "RANGE" in state or "SIDEWAYS" in state:
            return "range"
        return "unknown"

    def _load_total_funding_pnl(self, days: int = 90) -> float:
        """Load aggregated funding adjustments for this strategy."""
        if not self._pg_available:
            return 0.0
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(SUM(pnl_change), 0)
                    FROM funding_adjustments
                    WHERE strategy_id = %s
                      AND ts_event >= %s
                    """,
                    (
                        self._strategy_id,
                        self.clock.timestamp_ns() - int(days * 86_400 * 1_000_000_000),
                    ),
                )
                row = cur.fetchone()
            return float(row[0] or 0.0) if row else 0.0
        except Exception as exc:
            self.log.debug(f"[NUIBridge] funding aggregate query failed: {exc}")
            return 0.0

    def _load_regime_pnl_buckets(self, days: int = 90) -> dict[str, list[float]]:
        """Load closed-trade PnL bucketed by regime."""
        buckets: dict[str, list[float]] = {}
        if not self._pg_available:
            return buckets
        try:
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT regime_state, pnl_usdt
                    FROM live_trades
                    WHERE strategy_id = %s
                      AND status = 'closed'
                      AND pnl_usdt IS NOT NULL
                      AND COALESCE(exit_ts, created_ts) >= (NOW() - (%s || ' days')::interval)
                    """,
                    (self._strategy_id, int(days)),
                )
                rows = cur.fetchall() or []
            for regime_state, pnl_usdt in rows:
                try:
                    pnl = float(pnl_usdt)
                except (TypeError, ValueError):
                    continue
                bucket = self._normalize_regime_bucket(regime_state)
                buckets.setdefault(bucket, []).append(pnl)
        except Exception as exc:
            self.log.debug(f"[NUIBridge] regime pnl query failed: {exc}")
        return buckets

    def _insert_signal_event(self, row: dict[str, Any]) -> None:
        """INSERT a signal event (AL-P2-DATA-005).

        Plan 14 S3: signal_events → events(category='signal', NOTIFY via
        notify_event()). type=signal_type; payload is the FULL relay envelope
        (14b §8, gate A2) — {type:'SIGNAL_EVENT', …} so the relay's
        envelope.get("event")/get("type") read resolves. metadata (a JSON string
        from the caller) is preserved parsed so it is not double-encoded.
        """
        if not self._pg_available:
            return
        try:
            ts_event = row.get("ts_event")
            metadata = row.get("metadata")
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except Exception:
                    pass
            envelope = json.dumps({
                "type": "SIGNAL_EVENT",
                "strategy_id": row.get("strategy_id"),
                "signal_type": row.get("signal_type"),
                "signal_name": row.get("signal_name"),
                "signal_value": row.get("signal_value"),
                # preserve the pre-cutover COALESCE(instrument_id,'') envelope
                # contract — relay-side formatters read data["instrument_id"].
                "instrument_id": row.get("instrument_id") or "",
                "metadata": metadata,
                "ts": (ts_event / 1e9) if isinstance(ts_event, (int, float)) else ts_event,
            })
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO events
                        (category, type, strategy_id, instrument_id, payload)
                    VALUES ('signal', %(signal_type)s, %(strategy_id)s,
                            %(instrument_id)s, %(payload)s::jsonb)
                    """,
                    {
                        "signal_type": row.get("signal_type"),
                        "strategy_id": row.get("strategy_id"),
                        "instrument_id": row.get("instrument_id"),
                        "payload": envelope,
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert signal_event failed: {exc}")
            self._reconnect_pg()

    def _insert_reconciliation_event(self, row: dict[str, Any]) -> None:
        """INSERT a reconciliation corrective order event (AL-P2-EXEC-003).

        Plan 14 S3: reconciliation_events → events(category='reconciliation',
        NOTIFY via notify_event()). type=event_type; payload is the FULL relay
        envelope (14b §8, gate A2) — {type:'RECONCILIATION_EVENT', …} +
        before_state/after_state. before/after_state (JSON strings or None) are
        preserved parsed so they are not double-encoded.
        """
        if not self._pg_available:
            return
        try:
            ts_event = row.get("ts_event")

            def _maybe_json(v):
                if isinstance(v, str):
                    try:
                        return json.loads(v)
                    except Exception:
                        return v
                return v

            envelope = json.dumps({
                "type": "RECONCILIATION_EVENT",
                "strategy_id": row.get("strategy_id"),
                "instrument_id": row.get("instrument_id"),
                "event_type": row.get("event_type"),
                "side": row.get("side"),
                "quantity": row.get("quantity"),
                "reason": row.get("reason"),
                "before_state": _maybe_json(row.get("before_state")),
                "after_state": _maybe_json(row.get("after_state")),
                "ts": (ts_event / 1e9) if isinstance(ts_event, (int, float)) else ts_event,
            })
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO events
                        (category, type, strategy_id, instrument_id, payload)
                    VALUES ('reconciliation', %(event_type)s, %(strategy_id)s,
                            %(instrument_id)s, %(payload)s::jsonb)
                    """,
                    {
                        "event_type": row.get("event_type"),
                        "strategy_id": row.get("strategy_id"),
                        "instrument_id": row.get("instrument_id"),
                        "payload": envelope,
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert reconciliation_event failed: {exc}")
            self._reconnect_pg()

    def _insert_position_check_event(self, row: dict[str, Any]) -> None:
        """INSERT a position check discrepancy event (AL-P2-MISC-002).

        Plan 14 S3: position_check_events → events(category='position_check').
        type=action_taken; strategy_id/instrument_id kept as top-level columns;
        the quantities go to payload (14b §8). No NOTIFY — the caller emits a
        direct POSITION_CHECK_DISCREPANCY alert separately.
        """
        if not self._pg_available:
            return
        try:
            payload = json.dumps({
                "cached_qty": row.get("cached_qty"),
                "venue_qty": row.get("venue_qty"),
                "discrepancy": row.get("discrepancy"),
                "ts_event": row.get("ts_event"),
            })
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO events
                        (category, type, strategy_id, instrument_id, payload)
                    VALUES ('position_check', %(action_taken)s, %(strategy_id)s,
                            %(instrument_id)s, %(payload)s::jsonb)
                    """,
                    {
                        "action_taken": row.get("action_taken"),
                        "strategy_id": row.get("strategy_id"),
                        "instrument_id": row.get("instrument_id"),
                        "payload": payload,
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert position_check_event failed: {exc}")
            self._reconnect_pg()

    def _insert_timestamp_audit(self, row: dict[str, Any]) -> None:
        """INSERT timestamp precision audit entry (AL-P2-MISC-003).

        Plan 14 S3: timestamp_audit_log → events(category='timestamp_audit').
        type=event_type; source/original_ts/parsed_ts/description go to payload
        (14b §8). No strategy_id/instrument_id, no NOTIFY.
        """
        if not self._pg_available:
            return
        try:
            payload = json.dumps({
                "source": row.get("source"),
                "original_ts": row.get("original_ts"),
                "parsed_ts": row.get("parsed_ts"),
                "description": row.get("description"),
            })
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO events (category, type, payload)
                    VALUES ('timestamp_audit', %(event_type)s, %(payload)s::jsonb)
                    """,
                    {"event_type": row.get("event_type"), "payload": payload},
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert timestamp_audit failed: {exc}")
            self._reconnect_pg()

    def _insert_cache_integrity(self, row: dict[str, Any]) -> None:
        """INSERT cache integrity check result (AL-P2-CACHE-001).

        Plan 14 S3: cache_integrity_log → events(category='cache_integrity').
        type=check_type; strategy_id kept as a top-level column; result/details/
        ts_checked go to payload (14b §8). details (a JSON string from the caller)
        is preserved parsed so it is not double-encoded. No NOTIFY.
        """
        if not self._pg_available:
            return
        try:
            details = row.get("details")
            if isinstance(details, str):
                try:
                    details = json.loads(details)
                except Exception:
                    pass
            payload = json.dumps({
                "result": row.get("result"),
                "details": details,
                "ts_checked": row.get("ts_checked"),
            })
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO events (category, type, strategy_id, payload)
                    VALUES ('cache_integrity', %(check_type)s, %(strategy_id)s,
                            %(payload)s::jsonb)
                    """,
                    {
                        "check_type": row.get("check_type"),
                        "strategy_id": row.get("strategy_id"),
                        "payload": payload,
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert cache_integrity failed: {exc}")
            self._reconnect_pg()

    def _insert_queue_fill_alert(self, row: dict[str, Any]) -> None:
        """INSERT queue fill alert (AL-P2-CAT-011).

        T-P2-11: queue_fill_alerts → events(category='queue_fill_alert').
        type=queue_name; strategy_id kept as a top-level column; the depth/pct
        metrics go to payload. Mirrors the Plan-14 S3 cutover pattern. No NOTIFY
        here — the parallel _pg_notify('QUEUE_ALERT', …) in _check_queue_fill is
        unchanged and remains the live-alert path.
        """
        if not self._pg_available:
            return
        try:
            payload = json.dumps({
                "current_depth": row.get("current_depth"),
                "max_depth": row.get("max_depth"),
                "fill_pct": row.get("fill_pct"),
            })
            with self._pg_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO events (category, type, strategy_id, payload)
                    VALUES ('queue_fill_alert', %(queue_name)s, %(strategy_id)s,
                            %(payload)s::jsonb)
                    """,
                    {
                        "queue_name": row.get("queue_name"),
                        "strategy_id": row.get("strategy_id"),
                        "payload": payload,
                    },
                )
        except Exception as exc:
            self.log.warning(f"[NUIBridge] insert queue_fill_alert failed: {exc}")
            self._reconnect_pg()

    def _pg_notify(self, event_type: str, payload: dict) -> None:
        """Issue PG NOTIFY on the nautilus_events channel."""
        if not self._ensure_pg_available():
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
        """Attempt to reconnect after a PG error.

        Holds ``_pg_lock`` so the connection swap (close → reopen) cannot race a
        cursor on another thread, and so a reconnect triggered inside a recon
        transaction's error path serialises against concurrent tick writes."""
        with self._pg_lock:
            self._close_pg()
            try:
                self._connect_pg()
            except Exception:
                pass
