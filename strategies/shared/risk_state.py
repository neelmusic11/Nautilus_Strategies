"""Persistent risk state for NautilusTrader strategies (Week 1 audit P02 / G4).

Problem
-------
NautilusTrader's in-memory cache is NOT persistent in our ``run.py``
(``TradingNodeConfig`` has no ``cache=CacheConfig(database=...)``). Strategies
that track ``_peak_equity`` (high-water mark used by the drawdown circuit
breaker) and ``_halted`` (kill-switch flag) hard-reset these values in
``__init__``, so a container restart loses the state and the next drawdown
check measures from the wrong baseline.

Concrete failure mode (S6 V11):
  - Session high ``_peak_equity = $12,500`` after a +$2,500 run.
  - Container restarts (deploy, OOM, manual).
  - ``__init__`` resets ``_peak_equity = initial_equity = $10,000``.
  - Equity dips to $9,500 — a real 24% drawdown from the HWM — but the
    circuit breaker computes ``(9,500 - 10,000) / 10,000 = -5%`` and does not
    halt. The kill-switch is deaf.

Fix
---
Persist ``_peak_equity`` and ``_halted`` to the PG ``risk_state`` table.
On ``on_start()`` load the last-known values; on every in-memory update,
write through via UPSERT.

Schema (in trading_ops database, created by 14_event_system.sql)
------
::

    CREATE TABLE IF NOT EXISTS risk_state (
        strategy_id     TEXT            PRIMARY KEY,
        peak_equity     DOUBLE PRECISION,
        halted          BOOLEAN         NOT NULL DEFAULT FALSE,
        updated_at      TIMESTAMPTZ     NOT NULL DEFAULT NOW()
    );

Fail-safe policy
----------------
Every function returns the caller's ``fallback`` on ANY PG error
(connection timeout, parse error, row missing). The helper never raises.
Worst-case behaviour is today's behaviour (fresh ``__init__`` values) — this
is strictly additive.

Adoption
--------
Gated at the call site with ``risk_state_persistence_enabled: bool = False``
in each strategy's config. While the flag is off the helper is never called
and there is zero behavioural change.

Example (S6)::

    from strategies.shared.risk_state import load_peak, load_halted, save_peak, save_halted

    # on_start — after super().on_start():
    if self.config.risk_state_persistence_enabled:
        self._peak_equity = load_peak(self._cfg.nui_strategy_id,
                                      fallback=self._cfg.initial_equity)
        self._halted      = load_halted(self._cfg.nui_strategy_id,
                                        fallback=False)

    # every place _peak_equity changes:
    new_peak = max(self._peak_equity, self._equity)
    if new_peak != self._peak_equity:
        self._peak_equity = new_peak
        if self.config.risk_state_persistence_enabled:
            save_peak(self._cfg.nui_strategy_id, new_peak)

    # every place _halted transitions:
    if not self._halted and drawdown_triggered:
        self._halted = True
        if self.config.risk_state_persistence_enabled:
            save_halted(self._cfg.nui_strategy_id, True)

Container reachability
----------------------
All live strategy containers mount ``user_data/strategies/`` at
``/app/strategies`` and set ``TRADING_OPS_DSN`` (or mount
``/run/secrets/trading_ops_dsn``). The helper reuses the same DSN resolution
used by ``pg_events.py`` so no new infra wiring is required.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)


_WARN_INTERVAL_S = 60.0

_SELECT_PEAK_SQL = "SELECT peak_equity FROM risk_state WHERE strategy_id = %s"
_SELECT_HALTED_SQL = "SELECT halted FROM risk_state WHERE strategy_id = %s"
_UPSERT_PEAK_SQL = (
    "INSERT INTO risk_state (strategy_id, peak_equity, updated_at) "
    "VALUES (%s, %s, NOW()) "
    "ON CONFLICT (strategy_id) DO UPDATE SET peak_equity = EXCLUDED.peak_equity, updated_at = NOW()"
)
_UPSERT_HALTED_SQL = (
    "INSERT INTO risk_state (strategy_id, halted, updated_at) "
    "VALUES (%s, %s, NOW()) "
    "ON CONFLICT (strategy_id) DO UPDATE SET halted = EXCLUDED.halted, updated_at = NOW()"
)


# ── PG DSN resolution (delegates to canonical sdk.dsn — AUD-025) ────────────

def _resolve_pg_dsn() -> str:
    """Delegates to canonical sdk.dsn.resolve_dsn_or_none("trading_ops").

    Risk state writes are part of the platform write path, so this uses the
    "trading_ops" kind. Returns "" on import failure or miss — caller
    (_get_conn) treats empty DSN as PG-unavailable and skips silently.
    """
    try:
        from sdk.dsn import resolve_dsn_or_none  # type: ignore[import-not-found]
    except ImportError:
        return ""
    return resolve_dsn_or_none("trading_ops") or ""


# ── Process-wide lazy connection ─────────────────────────────────────────────

_lock = threading.Lock()
_conn: Any = None
_last_warn_ts: float = 0.0


def _get_conn() -> Any:
    """Return a cached psycopg2 connection, or None if PG is unavailable.

    Never raises. On failure, logs at most once per ``_WARN_INTERVAL_S``.
    """
    global _conn, _last_warn_ts
    with _lock:
        if _conn is not None:
            try:
                _conn.cursor().execute("SELECT 1")
                return _conn
            except Exception:
                _close_conn()
        dsn = _resolve_pg_dsn()
        if not dsn:
            return None
        try:
            import psycopg2
            c = psycopg2.connect(dsn, connect_timeout=5)
            c.autocommit = True
            _conn = c
            return _conn
        except Exception as exc:
            now = time.time()
            if now - _last_warn_ts >= _WARN_INTERVAL_S:
                _last_warn_ts = now
                log.warning(
                    "[risk_state] PG connect failed (%s: %s) — using fallbacks",
                    type(exc).__name__, exc,
                )
            return None


def _close_conn() -> None:
    global _conn
    if _conn is not None:
        try:
            _conn.close()
        except Exception:
            pass
        _conn = None


def _invalidate_conn() -> None:
    with _lock:
        _close_conn()


# Test/diagnostic hook — replace the cached connection with a fake during tests.
def _set_conn_for_test(fake: Any) -> None:
    global _conn
    with _lock:
        _conn = fake


# ── Public API ────────────────────────────────────────────────────────────────

def load_peak(strategy_id: str, *, fallback: float) -> float:
    """Return the persisted equity HWM for ``strategy_id``.

    Falls back to ``fallback`` when PG is unavailable, the row is missing,
    or the stored value cannot be parsed. Never raises.
    """
    if not strategy_id:
        return float(fallback)
    c = _get_conn()
    if c is None:
        return float(fallback)
    try:
        with c.cursor() as cur:
            cur.execute(_SELECT_PEAK_SQL, (strategy_id,))
            row = cur.fetchone()
    except Exception as exc:
        log.debug("[risk_state] SELECT peak failed: %s", type(exc).__name__)
        _invalidate_conn()
        return float(fallback)
    if row is None or row[0] is None:
        return float(fallback)
    try:
        return float(row[0])
    except (TypeError, ValueError) as exc:
        log.warning(
            "[risk_state] peak value unparseable for %s: %r (%s) — using fallback",
            strategy_id, row[0], exc,
        )
        return float(fallback)


def save_peak(strategy_id: str, peak: float) -> bool:
    """Persist ``peak`` as the equity HWM for ``strategy_id``.

    Returns True on success, False on any failure. Never raises.
    """
    if not strategy_id:
        return False
    # T-P2-04: peak_equity is NUMERIC(20,8) — which rejects Infinity, and for which NaN is
    # a meaningless equity HWM. Coerce + validate BEFORE touching the DB so a None / non-
    # numeric / non-finite input fails closed (returns False) rather than raising — this
    # helper's contract is "never raises". (The old `float(peak)` at the bind laundered
    # precision; a Decimal(str(...)) bind is the money-boundary-correct form.)
    try:
        peak_f = float(peak)
    except (TypeError, ValueError):
        log.warning("[risk_state] non-numeric peak %r for %s — not persisting", peak, strategy_id)
        return False
    if not math.isfinite(peak_f):
        log.warning("[risk_state] refusing to persist non-finite peak %r for %s", peak, strategy_id)
        return False
    c = _get_conn()
    if c is None:
        return False
    try:
        with c.cursor() as cur:
            # Decimal-at-boundary: bind a Decimal from the value's exact string repr rather
            # than a raw float, so no float-representation drift enters the money column.
            cur.execute(_UPSERT_PEAK_SQL, (strategy_id, Decimal(str(peak_f))))
        return True
    except Exception as exc:
        log.debug("[risk_state] UPSERT peak failed: %s", type(exc).__name__)
        _invalidate_conn()
        return False


def load_halted(strategy_id: str, *, fallback: bool) -> bool:
    """Return the persisted halted flag for ``strategy_id``.

    Falls back to ``fallback`` on any failure. Never raises.
    """
    if not strategy_id:
        return bool(fallback)
    c = _get_conn()
    if c is None:
        return bool(fallback)
    try:
        with c.cursor() as cur:
            cur.execute(_SELECT_HALTED_SQL, (strategy_id,))
            row = cur.fetchone()
    except Exception as exc:
        log.debug("[risk_state] SELECT halted failed: %s", type(exc).__name__)
        _invalidate_conn()
        return bool(fallback)
    if row is None or row[0] is None:
        return bool(fallback)
    return bool(row[0])


def save_halted(strategy_id: str, halted: bool) -> bool:
    """Persist the halted flag for ``strategy_id``.

    Returns True on success, False on any failure. Never raises.
    """
    if not strategy_id:
        return False
    c = _get_conn()
    if c is None:
        return False
    try:
        with c.cursor() as cur:
            cur.execute(_UPSERT_HALTED_SQL, (strategy_id, bool(halted)))
        return True
    except Exception as exc:
        log.debug("[risk_state] UPSERT halted failed: %s", type(exc).__name__)
        _invalidate_conn()
        return False
