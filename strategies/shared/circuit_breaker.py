"""RR-W1-006: Portfolio-level circuit breaker delegating to NT RiskEngine.

Provides a process-wide binding to the NT RiskEngine so that strategies
can trigger HALTED/REDUCING/ACTIVE state changes without holding a direct
reference to the engine object.

The binding is set once from run.py after ``node.build()``::

    from strategies.shared.circuit_breaker import bind_risk_engine
    bind_risk_engine(node.kernel.risk_engine)

Strategies then call the public API::

    from strategies.shared.circuit_breaker import (
        check_drawdown_and_halt,
        is_halted,
    )

    # In exit processing (after PnL update):
    check_drawdown_and_halt(equity, peak_equity, threshold=-0.08)

    # In entry gate (fast-path -- RiskEngine also denies, but avoids log noise):
    if is_halted():
        return

NT RiskEngine behaviour when HALTED:
  - All SubmitOrder / SubmitOrderList commands are DENIED (OrderDenied event)
  - ModifyOrder commands are REJECTED
  - Cancel commands still pass through (positions can be closed)
  - TradingStateChanged event published on "events.risk" topic

NT core refs:
  - RiskEngine.set_trading_state:  risk/engine.pyx:229
  - TradingState enum:             core/rust/model (ACTIVE, REDUCING, HALTED)
  - TradingStateChanged event:     common/messages.pyx
  - Deny on HALTED:                risk/engine.pyx:546, 1119
"""
from __future__ import annotations

import logging
import os
import sqlite3
import time
from typing import Any

log = logging.getLogger(__name__)

# ── Process-wide RiskEngine binding ──────────────────────────────────────────

_risk_engine: Any = None


def bind_risk_engine(engine: Any) -> None:
    """Bind the NT RiskEngine instance. Call once from run.py after node.build().

    Parameters
    ----------
    engine : RiskEngine
        The kernel's risk engine (``node.kernel.risk_engine``).
    """
    global _risk_engine
    _risk_engine = engine
    log.info("[circuit_breaker] RiskEngine bound — portfolio circuit breaker active")


def _get_engine() -> Any:
    """Return the bound RiskEngine or None."""
    return _risk_engine


# ── Public API ───────────────────────────────────────────────────────────────

def is_halted() -> bool:
    """Check if the RiskEngine is in HALTED state.

    Returns False if no engine is bound (dry-run / test).
    """
    engine = _get_engine()
    if engine is None:
        return False
    try:
        from nautilus_trader.core.rust.model import TradingState
        return engine.trading_state == TradingState.HALTED
    except Exception:
        return False


def is_reducing() -> bool:
    """Check if the RiskEngine is in REDUCING state."""
    engine = _get_engine()
    if engine is None:
        return False
    try:
        from nautilus_trader.core.rust.model import TradingState
        return engine.trading_state == TradingState.REDUCING
    except Exception:
        return False


def halt_trading(reason: str = "") -> bool:
    """Set the RiskEngine to HALTED state.

    All new orders will be denied at the engine level. Only cancel
    commands pass through, allowing positions to be closed.

    Parameters
    ----------
    reason : str
        Human-readable reason for the halt (logged).

    Returns
    -------
    bool
        True if state was changed, False if already halted or no engine.
    """
    engine = _get_engine()
    if engine is None:
        log.warning("[circuit_breaker] halt_trading called but no RiskEngine bound")
        return False
    try:
        from nautilus_trader.core.rust.model import TradingState
        if engine.trading_state == TradingState.HALTED:
            return False  # already halted
        engine.set_trading_state(TradingState.HALTED)
        log.critical(
            "[circuit_breaker] TRADING HALTED — %s",
            reason or "no reason given",
        )
        publish_risk_state()
        return True
    except Exception as exc:
        log.error("[circuit_breaker] failed to halt: %s", exc)
        return False


def reduce_trading(reason: str = "") -> bool:
    """Set the RiskEngine to REDUCING state (close-only mode).

    Restored 2026-04-26 from V2 — V3 cutover collapsed the two-stage breaker
    (halted → reducing → resumed) into halted/resumed only, removing the
    graceful close-only middle gear. ``set_risk_state("REDUCING")`` from the
    NUI dashboard had no effect; risk de-escalation jumped straight to HALT.
    """
    engine = _get_engine()
    if engine is None:
        log.warning("[circuit_breaker] reduce_trading called but no RiskEngine bound")
        return False
    try:
        from nautilus_trader.core.rust.model import TradingState
        if engine.trading_state == TradingState.REDUCING:
            return False
        engine.set_trading_state(TradingState.REDUCING)
        log.warning("[circuit_breaker] TRADING REDUCING — %s", reason or "no reason given")
        publish_risk_state()
        return True
    except Exception as exc:
        log.error("[circuit_breaker] failed to set REDUCING: %s", exc)
        return False


def resume_trading(reason: str = "") -> bool:
    """Set the RiskEngine back to ACTIVE state.

    Parameters
    ----------
    reason : str
        Human-readable reason for resuming (logged).

    Returns
    -------
    bool
        True if state was changed, False if already active or no engine.
    """
    engine = _get_engine()
    if engine is None:
        return False
    try:
        from nautilus_trader.core.rust.model import TradingState
        if engine.trading_state == TradingState.ACTIVE:
            return False
        engine.set_trading_state(TradingState.ACTIVE)
        log.info("[circuit_breaker] TRADING RESUMED — %s", reason or "manual")
        publish_risk_state()
        return True
    except Exception as exc:
        log.error("[circuit_breaker] failed to resume: %s", exc)
        return False


def check_drawdown_and_halt(
    equity: float,
    peak_equity: float,
    threshold: float = -0.08,
) -> bool:
    """Check portfolio drawdown and trigger HALTED if threshold breached.

    Parameters
    ----------
    equity : float
        Current portfolio equity.
    peak_equity : float
        High-water mark equity.
    threshold : float
        Drawdown fraction to trigger halt (default -0.08 = -8%).

    Returns
    -------
    bool
        True if halt was triggered this call, False otherwise.
    """
    if peak_equity <= 0:
        return False
    dd = (equity - peak_equity) / peak_equity
    if dd <= threshold:
        return halt_trading(
            reason=f"Portfolio drawdown {dd:.1%} breached {threshold:.0%} "
            f"(equity={equity:.2f}, peak={peak_equity:.2f})"
        )
    return False


# ── NUI metadata publishing (RR-W2-003) ─────────────────────────────────────

_nui_db_path: str = ""
_nui_strategy_id: str = ""


def bind_nui_metadata(db_path: str, strategy_id: str) -> None:
    """Bind NUI DB coordinates for risk state publishing. Call from run.py."""
    global _nui_db_path, _nui_strategy_id
    _nui_db_path = db_path
    _nui_strategy_id = strategy_id
    log.info("[circuit_breaker] NUI metadata bound — risk state will publish to dashboard")


_NT_TRADING_STATE_NAMES = {1: "ACTIVE", 2: "HALTED", 3: "REDUCING"}


def get_trading_state_str() -> str:
    """Return the current RiskEngine trading state as a string.

    NT's TradingState enum may stringify as the int value when accessed
    from a Cython-compiled engine (str(engine.trading_state) -> '1') OR
    as 'TradingState.ACTIVE' on the pure-Python shim. Handle both.
    """
    engine = _get_engine()
    if engine is None:
        return "UNBOUND"
    try:
        ts = engine.trading_state
        # Direct .name attribute is the cleanest path when available.
        name = getattr(ts, "name", None)
        if isinstance(name, str) and name:
            return name
        # int → friendly name
        as_int = int(ts) if not isinstance(ts, str) else None
        if as_int is not None and as_int in _NT_TRADING_STATE_NAMES:
            return _NT_TRADING_STATE_NAMES[as_int]
        # Fallback: split off "TradingState." prefix
        s = str(ts)
        return s.split(".")[-1] if "." in s else s
    except Exception:
        return "UNKNOWN"


def _resolve_pg_dsn() -> str:
    """Delegates to canonical sdk.dsn.resolve_dsn_or_none("strategy") (AUD-025).

    Item 51-A: V3 cutover migrated metadata storage SQLite → PostgreSQL.
    Pre-AUD-025 this read POSTGRES_DSN / POSTGRES_DSN_FILE directly; now
    the resolution chain lives in sdk.dsn (bind-mounted at /app/sdk per
    strategies.d/*.yml). Returns "" on import failure or miss — callers
    skip silently.
    """
    try:
        from sdk.dsn import resolve_dsn_or_none  # type: ignore[import-not-found]
    except ImportError:
        return ""
    return resolve_dsn_or_none("strategy") or ""


def publish_risk_state() -> None:
    """Publish current risk state to NUI metadata (called after state changes).

    Item 51-A: V2 wrote to SQLite (metadata table); V3 cutover moved that
    table to PostgreSQL but this function was restored verbatim from V2,
    so every state transition silently failed (sqlite3.connect on a path
    that no longer exists). The risk envelopes table on the Health page
    stayed empty as a result.
    """
    if not _nui_strategy_id:
        return
    state = get_trading_state_str()
    dsn = _resolve_pg_dsn()
    if dsn:
        try:
            import psycopg2  # local import keeps the SQLite fallback path light
            with psycopg2.connect(dsn, connect_timeout=5) as pg_conn:
                with pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO metadata (strategy_id, key, value, updated_at)
                        VALUES (%s, 'risk_trading_state', %s, now())
                        ON CONFLICT (strategy_id, key) DO UPDATE
                          SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at
                        """,
                        (_nui_strategy_id, state),
                    )
                pg_conn.commit()
            return
        except Exception as exc:
            log.warning("[circuit_breaker] PG risk state publish failed: %s", exc)
    # SQLite fallback: only relevant in pre-cutover deploys (kept for safety).
    if not _nui_db_path:
        return
    try:
        conn = sqlite3.connect(_nui_db_path, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            now = time.time()
            conn.execute("""
                INSERT INTO metadata (strategy_id, key, value, updated_at)
                VALUES (?,?,?,?)
                ON CONFLICT(strategy_id, key) DO UPDATE SET
                    value=excluded.value, updated_at=excluded.updated_at
            """, (_nui_strategy_id, "risk_trading_state", state, now))
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:
        log.warning("[circuit_breaker] NUI risk state publish failed: %s", exc)


# ── Telemetry getters (restored from V2 2026-04-26) ─────────────────────────
# These were dropped during the V3 cutover, leaving the rate-limit and
# margin-headroom NUI panels with no data source. NUIBridgeActor's
# _publish_rate_stats and _publish_max_notionals call into these.

def get_max_notionals() -> dict:
    """Return current max_notional_per_order limits from the RiskEngine.

    Returns dict mapping instrument_id strings to limit strings (Decimal repr),
    or empty dict if engine is unbound or no limits configured.
    """
    engine = _get_engine()
    if engine is None:
        return {}
    try:
        notionals = engine.max_notionals_per_order()
        return {str(iid): str(dec) for iid, dec in notionals.items()}
    except Exception as exc:
        log.debug("[circuit_breaker] get_max_notionals unavailable: %s", exc)
        return {}


def _interval_seconds(interval: Any) -> float:
    """Return seconds for NT rate intervals, including datetime.timedelta."""
    total_seconds = getattr(interval, "total_seconds", None)
    if callable(total_seconds):
        return float(total_seconds())
    return float(interval)


def get_rate_stats() -> dict:
    """Return RiskEngine order-rate throttler stats.

    Returns dict with submit/modify rate config and current utilization,
    or empty dict if engine is unbound or stats unavailable.
    """
    engine = _get_engine()
    if engine is None:
        return {}
    try:
        submit_limit, submit_interval = engine.max_order_submit_rate()
        modify_limit, modify_interval = engine.max_order_modify_rate()
        throttler_s = engine._order_submit_throttler
        throttler_m = engine._order_modify_throttler
        return {
            "submit": {
                "limit": int(submit_limit),
                "interval_secs": _interval_seconds(submit_interval),
                "recv_count": int(throttler_s.recv_count),
                "sent_count": int(throttler_s.sent_count),
                "qsize": int(throttler_s.qsize),
                "is_limiting": bool(throttler_s.is_limiting),
            },
            "modify": {
                "limit": int(modify_limit),
                "interval_secs": _interval_seconds(modify_interval),
                "recv_count": int(throttler_m.recv_count),
                "sent_count": int(throttler_m.sent_count),
                "qsize": int(throttler_m.qsize),
                "is_limiting": bool(throttler_m.is_limiting),
            },
        }
    except Exception as exc:
        log.debug("[circuit_breaker] get_rate_stats unavailable: %s", exc)
        return {}


# ── Test support ─────────────────────────────────────────────────────────────

def _assert_test_context() -> None:
    """Refuse to override the engine binding outside an explicit test context.

    Production callers should use bind_risk_engine() with a real engine. The
    test helpers below would otherwise let any code swap in a fake engine
    silently. We gate on PYTEST_CURRENT_TEST (set by pytest for every test)
    and CIRCUIT_BREAKER_ALLOW_TEST_BIND (manual escape hatch for non-pytest
    harnesses). Propagated 2026-05-24 from NT-V3 orphan tree during the
    A2.T1.3 verify-before-destroy review (see
    `feedback_audit_pure_duplicate_framing.md`).
    """
    import os
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get(
        "CIRCUIT_BREAKER_ALLOW_TEST_BIND"
    ):
        return
    raise RuntimeError(
        "circuit_breaker._bind_for_test / _unbind are test-only. "
        "Set CIRCUIT_BREAKER_ALLOW_TEST_BIND=1 if you really need to call "
        "from a non-pytest harness."
    )


def _bind_for_test(fake_engine: Any) -> None:
    """Replace the bound engine with a fake for testing. Not for production."""
    _assert_test_context()
    global _risk_engine
    _risk_engine = fake_engine


def _unbind() -> None:
    """Remove the engine binding. Used in test teardown."""
    _assert_test_context()
    global _risk_engine
    _risk_engine = None
