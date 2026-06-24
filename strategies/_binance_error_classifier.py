"""
Shared Binance rejection classifier used by live Nautilus strategies.

The helper is intentionally fail-closed for trading: classification or
notification errors must never raise back into an NT order-event handler.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClassifiedError:
    code: int
    tier: int
    event_type: str | None
    summary: str
    raw: str


_TIER_1: dict[int, tuple[str, str]] = {
    -2019: ("MARGIN_INSUFFICIENT", "Not enough margin to place this order."),
    -2018: ("MARGIN_INSUFFICIENT", "Not enough balance to place this order."),
    -4028: (
        "REDUCE_ONLY_REJECTED",
        "This order would increase your position, but reduce-only is required.",
    ),
    -2024: ("REDUCE_ONLY_REJECTED", "Position not sufficient for this order."),
    # P7-L (2026-06-06): -2022 fires when a reduce-only exit is submitted
    # against a position the venue has already closed. Typical race causes:
    # hard-floor stop already fired, operator manual close, liquidation, or
    # a prior close fill that the strategy's cache hasn't observed yet.
    # P7-M R1-M2: summary intentionally reports the venue-confirmed FACT
    # ("the position is gone at the venue") rather than the strategy-side
    # interpretation. The retry-vs-silent-success decision is the
    # strategy's, not the classifier's — the handler resolves it by
    # checking the cache after this classification.
    -2022: (
        "REDUCE_ONLY_REJECTED",
        "Reduce-only close was rejected by the venue — position is FLAT or short of qty at the venue.",
    ),
    -2025: ("MAX_OPEN_ORDERS", "Too many open orders on this symbol."),
    -1111: ("MAX_OPEN_ORDERS", "Maximum number of orders reached for this symbol."),
    -2027: (
        "RISK_LIMIT_EXCEEDED",
        "Your position exceeds the maximum allowed risk limit.",
    ),
}

_TIER_2: dict[int, tuple[str, str]] = {
    -1003: (
        "RATE_LIMIT_HIT",
        "Binance rate limit reached. Requests will slow down automatically.",
    ),
    -1015: (
        "RATE_LIMIT_HIT",
        "Too many new orders submitted. Order rate will slow down.",
    ),
    -1021: ("CLOCK_DRIFT", "System clock is out of sync with Binance servers."),
    -1013: (
        "INSTRUMENT_FILTER",
        "Order doesn't meet the exchange's size or price rules.",
    ),
    -4164: (
        "INSTRUMENT_FILTER",
        "Order value is below the minimum allowed amount.",
    ),
    -4003: ("INSTRUMENT_FILTER", "Order quantity is invalid for this symbol."),
    -1121: ("SYMBOL_DELISTED", "This symbol is not recognised by the exchange."),
    -4141: ("SYMBOL_DELISTED", "This symbol is currently closed for trading."),
    -2021: (
        "STOP_WOULD_TRIGGER",
        "Stop order would execute immediately at the current price.",
    ),
    -4024: (
        "UNABLE_TO_FILL",
        "Order couldn't be filled — not enough liquidity at this price.",
    ),
}

_CODE_RE = re.compile(r"""['"]?code['"]?\s*[:=]\s*(-?\d+)""")
_pg_conn: Any = None


def _extract_code(reason: str) -> int | None:
    match = _CODE_RE.search(reason)
    if match:
        return int(match.group(1))
    stripped = reason.strip()
    if stripped.lstrip("-").isdigit():
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def classify(reason: str) -> ClassifiedError:
    code = _extract_code(reason)
    if code is None:
        # P7-L R2-fix-B9: RiskEngine emits plain-text reduce-only deny reasons
        # without a Binance code (per nautilus_core/risk/engine.pyx:430-435
        # "Reduce only order would increase position {position_id!r}"). These
        # need to route through the REDUCE_ONLY_REJECTED branch so the P7-L
        # retry counter + close_position fallback applies, otherwise an
        # OrderDenied storm produces operator spam without ever closing the
        # position. Conservative substring match: only the explicit RiskEngine
        # phrase "reduce only order" (lowercased) to avoid false positives.
        reason_lower = reason.lower()
        # Phase I (I-1, 2026-06-23): the LOCAL RiskEngine order-submit throttle
        # drops over-rate submits with "Exceeded MAX_ORDER_SUBMIT_RATE" and NO
        # Binance numeric code. Classify it DISTINCTLY (never REDUCE_ONLY_REJECTED,
        # whose "already flat → silent success" semantics would abandon a real
        # naked position) so the I-1a backstop can retry a dropped SAFETY order.
        # The order never reached the venue — it is a local drop, not a venue
        # rate-limit (-1003/-1015).
        if "exceeded max_order_submit_rate" in reason_lower:
            return ClassifiedError(
                code=0,
                tier=1,
                event_type="ORDER_SUBMIT_RATE_DROPPED",
                summary=(
                    "Local RiskEngine dropped an order submit "
                    "(exceeded max_order_submit_rate) — it never reached the venue."
                ),
                raw=reason,
            )
        if "reduce only order" in reason_lower or "reduceonly order" in reason_lower:
            return ClassifiedError(
                code=0,
                tier=1,
                event_type="REDUCE_ONLY_REJECTED",
                summary=(
                    "RiskEngine denied a reduce-only order locally "
                    "(position likely already FLAT or short of qty)."
                ),
                raw=reason,
            )
        return ClassifiedError(
            code=0,
            tier=0,
            event_type=None,
            summary="Unrecognised rejection reason.",
            raw=reason,
        )
    if code in _TIER_1:
        event_type, summary = _TIER_1[code]
        return ClassifiedError(code, 1, event_type, summary, reason)
    if code in _TIER_2:
        event_type, summary = _TIER_2[code]
        return ClassifiedError(code, 2, event_type, summary, reason)
    return ClassifiedError(
        code=code,
        tier=0,
        event_type=None,
        summary=f"Unknown Binance error code {code}.",
        raw=reason,
    )


def _event_reason(event: Any) -> str:
    return str(event.reason) if hasattr(event, "reason") else str(event)


def _event_symbol(event: Any) -> str:
    instrument_id = getattr(event, "instrument_id", None)
    symbol = getattr(instrument_id, "symbol", None)
    return str(symbol or instrument_id or "")


def _event_client_order_id(event: Any) -> str:
    return str(getattr(event, "client_order_id", "") or "")


def _resolve_dsn() -> str:
    """Delegates to canonical sdk.dsn.resolve_dsn_or_none("trading_ops") (AUD-025).

    Returns "" on import failure or miss — caller (_get_pg_conn) treats
    empty as PG-unavailable and skips the error-classifier insert.
    """
    try:
        from sdk.dsn import resolve_dsn_or_none  # type: ignore[import-not-found]
    except ImportError:
        return ""
    return resolve_dsn_or_none("trading_ops") or ""


def _get_pg_conn() -> Any:
    global _pg_conn
    if _pg_conn is not None:
        try:
            with _pg_conn.cursor() as cursor:
                cursor.execute("SELECT 1")
            return _pg_conn
        except Exception:
            try:
                _pg_conn.close()
            except Exception:
                pass
            _pg_conn = None

    dsn = _resolve_dsn()
    if not dsn:
        return None
    try:
        import psycopg2

        _pg_conn = psycopg2.connect(dsn, connect_timeout=5)
        _pg_conn.autocommit = True
        return _pg_conn
    except Exception as exc:
        log.debug("[error_classifier] PG connection unavailable: %s", exc)
        return None


def _publish_pg(strategy_id: str, event_type: str, payload: dict[str, Any]) -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        envelope = {
            "strategy_id": strategy_id,
            "event": event_type,
            "ts": time.time(),
            "data": payload,
        }
        # Plan 14 S3: strategy_events → events(category='strategy', NOTIFY via
        # notify_event() forwarding payload::text). type=event_type; payload is
        # the existing relay envelope (14b §8). events.ts is omitted → DEFAULT
        # now(); the envelope keeps its own epoch "ts".
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO events (category, type, strategy_id, payload)
                VALUES ('strategy', %s, %s, %s::jsonb)
                """,
                (event_type, strategy_id, json.dumps(envelope)),
            )
    except Exception as exc:
        log.debug("[error_classifier] PG publish failed: %s", exc)


def _publish_legacy(publisher: Any, payload: dict[str, Any]) -> None:
    if publisher is None:
        return
    try:
        publisher.order_rejected(**payload)
    except Exception as exc:
        log.debug("[error_classifier] legacy publish failed: %s", exc)


def notify_rejection(
    event: Any,
    publisher: Any = None,
    *,
    strategy_id: str = "",
    **_: Any,
) -> None:
    """
    Classify an NT OrderRejected/OrderDenied event and publish notification data.

    Supports both current ``notify_rejection(event, strategy_id="...")`` callers
    and the legacy ``notify_rejection(event, redis_pub)`` callers. This function
    never raises into strategy event processing.
    """
    try:
        classified = classify(_event_reason(event))
        if not classified.event_type:
            return

        payload = {
            "event_type": classified.event_type,
            "sym": _event_symbol(event),
            "code": classified.code,
            "summary": classified.summary,
            "coid": _event_client_order_id(event),
            "raw": classified.raw,
        }

        if publisher is not None and not isinstance(publisher, str):
            _publish_legacy(publisher, payload)

        resolved_strategy_id = strategy_id
        if not resolved_strategy_id and isinstance(publisher, str):
            resolved_strategy_id = publisher
        if not resolved_strategy_id and publisher is not None:
            candidate = getattr(publisher, "_strategy_id", "")
            if isinstance(candidate, str):
                resolved_strategy_id = candidate

        if resolved_strategy_id:
            pg_payload = dict(payload)
            pg_payload.pop("event_type", None)
            pg_payload["summary"] = pg_payload["summary"][:400]
            pg_payload["raw"] = pg_payload["raw"][:400]
            _publish_pg(resolved_strategy_id, classified.event_type, pg_payload)
    except Exception as exc:
        log.debug("[error_classifier] notify_rejection swallowed error: %s", exc)
