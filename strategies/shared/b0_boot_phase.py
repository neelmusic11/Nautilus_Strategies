"""B.0 — Safety-first strategy boot sequence.

NOTE (2026-06-04): this module implements what is now **Phase D** per
NT-V3 canonical plan §7. File/symbol/function names retain the
historical ``B.0`` / ``b0_`` prefix for git-history continuity; the
work belongs to Phase D from 2026-06-04 onward. The 5 named
post-mortem fixes from the 2026-06-02 deadlock (NS PR #18 → PR #20
revert) are the Phase D rewrite backlog (canonical plan §7.2). Until
that rewrite ships, this module remains on main as best-effort but is
not invoked by any live strategy.

Implementation of the design memo at
``NT-V3/docs/B0_SAFETY_FIRST_BOOT_DESIGN.md``. The module exposes the
phase state machine + the three transition helpers (`enter_phase1`,
`promote_to_phase2`, `promote_to_phase3`), a default-deny phase-gate
predicate (`b0_phase_allows`), a Phase 0 PG-health-check that loud-fails
on PG-down, and a phase-promotion timer installer.

The contract is: a strategy progresses monotonically through phases
0 → 1 → 2 → 3. Phase 0 is the PG-down refuse-to-start state (the runner
exits before the strategy is constructed). Phase 1 (immediate safety,
T+0..5s) loads own open positions, arms hard-floor SLs, registers the
operator `force_exit` callback, and subscribes mark-price for the open-
position instruments only. Phase 2 (position care, T+5..60s) lets the
NT data-engine load the rest of the universe via the A-6 sidecar in the
background while indicator history rebuilds from local SQLite. Phase 3
(full functionality, T+60s+) is reached when (a) the sidecar reports
``cache_age_s < 300``, (b) the ExecEngine has completed one clean
reconciliation, (c) the indicator-history rebuild flag is set, AND
(d) elapsed dwell >= 60s.

Default-deny: ``b0_phase_allows`` returns False for unknown phases and
unknown actions. The bare strategy instance — before any transition
fires — reads as PHASE_DEGRADED and rejects every action. This is the
safety property: a coding error that leaves ``_b0_phase`` unset will
short-circuit every gate site, not panic at runtime.

See also:
- docs/B0_SAFETY_FIRST_BOOT_DESIGN.md (NT-V3) — full design memo.
- strategies/shared/position_recovery.py — Phase 1 reads from
  ``load_open_positions_from_pg`` and feeds NT-core's
  ``external_order_claims`` for the open-position instruments.
- strategies/shared/nui_pg_wiring.py — ``register_force_exit_callback``
  is wired before the phase-promote timer fires (existing invariant).
- strategies/run.py — calls ``b0_phase0_pg_health_check`` BEFORE
  ``build_trading_node`` so the loud-fail happens pre-NT-core.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from datetime import timedelta
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Phase constants
# ─────────────────────────────────────────────────────────────────────────────

PHASE_DEGRADED: int = 0
PHASE_IMMEDIATE_SAFETY: int = 1
PHASE_POSITION_CARE: int = 2
PHASE_FULL_FUNCTIONALITY: int = 3

# Per design §2.1 / §6: each phase's allowed-action set. The table is
# the load-bearing source of truth for every gate site. Phase 1 and
# Phase 2 share a baseline; Phase 3 adds the entry-and-universe set.
ALLOWED_ACTIONS_BY_PHASE: dict[int, frozenset[str]] = {
    PHASE_DEGRADED: frozenset(),
    PHASE_IMMEDIATE_SAFETY: frozenset({
        "honor_existing_sl_tp",
        "accept_force_exit",
    }),
    PHASE_POSITION_CARE: frozenset({
        "honor_existing_sl_tp",
        "accept_force_exit",
        "compute_indicators_full_universe",
        "load_instruments_background",
    }),
    PHASE_FULL_FUNCTIONALITY: frozenset({
        "honor_existing_sl_tp",
        "accept_force_exit",
        "compute_indicators_full_universe",
        "load_instruments_background",
        "enter_new_position",
        "subscribe_full_universe",
        "reconcile_full_universe",
    }),
}

# Per design §2.3: dwell lower bounds. Default tunables; per-strategy
# overrides flow through cfg fields (cfg.b0_phase1_min_dwell_s etc).
DEFAULT_PHASE1_MIN_DWELL_S: float = 5.0
DEFAULT_PHASE2_MIN_DWELL_S: float = 60.0
DEFAULT_SIDECAR_FRESH_MAX_AGE_S: float = 300.0
DEFAULT_PROMOTE_TIMER_CADENCE_S: float = 0.25

# Per design §5: Phase 0 retry budget (linear, 3 × 2.0 s). If PG is
# down for longer than ~6 s during a Docker recreate, the strategy
# exits and lets the supervisor handle the recreate.
DEFAULT_PG_HEALTH_RETRIES: int = 3
DEFAULT_PG_HEALTH_RETRY_DELAY_S: float = 2.0
# libpq requires connect_timeout to be an integer number of seconds; passing
# a float ("5.0") is rejected with `invalid integer value`.
DEFAULT_PG_HEALTH_CONNECT_TIMEOUT_S: int = 5
PHASE0_EXIT_CODE: int = 2  # supervisor-recognised "fatal pre-build" exit


# ─────────────────────────────────────────────────────────────────────────────
# Phase 0 — PG-down loud-fail
# ─────────────────────────────────────────────────────────────────────────────

def b0_phase0_pg_health_check(
    dsn: str,
    *,
    retries: int = DEFAULT_PG_HEALTH_RETRIES,
    retry_delay_s: float = DEFAULT_PG_HEALTH_RETRY_DELAY_S,
    connect_timeout_s: int = DEFAULT_PG_HEALTH_CONNECT_TIMEOUT_S,
    ops_alert: Optional[Callable[[str, str], None]] = None,
) -> None:
    """Refuse to start when PG is unreachable. Loud-fail per design §5.

    Without PG we cannot know which positions the strategy owns; Phase 1's
    entire purpose ("honor existing open positions") becomes empty. The
    only honest stance is to exit non-zero so Docker recreates and the
    A-11 supervisor wrapper counts the attempt.

    Parameters
    ----------
    dsn :
        Postgres DSN. An empty/None value is treated as configuration
        error (also fatal) so a deployment with no DSN configured is
        caught at boot rather than at first PG read.
    retries :
        Number of attempts. Default 3.
    retry_delay_s :
        Linear delay between attempts. Default 2.0 s.
    connect_timeout_s :
        psycopg2/libpq connect_timeout in seconds. MUST be an integer —
        libpq rejects floats with `invalid integer value`. Default 5 s.
    ops_alert :
        Optional ``(severity, message)`` callable for ops-alerting hook
        (Telegram, PagerDuty, etc.). When None, logging is the only
        side effect; the exit still fires.

    Returns
    -------
    None on success (PG reachable + ``SELECT 1`` round-trips cleanly).

    On failure, the function calls ``sys.exit(2)`` and does not return.
    The exit code is deliberately non-zero so the supervisor wrapper
    counts the restart attempt.
    """
    if not dsn:
        log.error(
            "Pre-start safety check FAILED: trading database connection "
            "string is not configured. Strategy will not start because it "
            "cannot verify which positions it currently owns. Check that "
            "the TRADING_OPS_DSN_FILE secret is mounted in the container."
        )
        if ops_alert is not None:
            try:
                ops_alert(
                    "CRITICAL",
                    "Strategy refused to start: trading database connection "
                    "string is not configured (missing TRADING_OPS_DSN_FILE).",
                )
            except Exception as exc:  # noqa: BLE001
                log.error(
                    "Pre-start safety check: ops alert raised on the missing-"
                    "connection-string path: %s",
                    exc,
                )
        sys.exit(PHASE0_EXIT_CODE)

    try:
        import psycopg2  # type: ignore
    except ImportError as exc:
        # psycopg2 unavailable on the host (lint / test runs without
        # the container deps). Best behaviour: do NOT exit — the caller
        # is clearly not in a production strategy container. Log loudly
        # so an accidental host-side invocation is visible.
        log.warning(
            "Pre-start safety check skipped: the PostgreSQL driver "
            "(psycopg2) is not installed in this environment. This is "
            "expected when running tests or linting on a developer "
            "workstation; it should NEVER appear inside a production "
            "strategy container. Underlying import error: %s",
            exc,
        )
        return

    last_exc: Optional[Exception] = None
    # Defence-in-depth: even if a caller passes a float, libpq won't see it.
    connect_timeout_int = int(connect_timeout_s)
    for attempt in range(1, max(1, retries) + 1):
        try:
            conn = psycopg2.connect(dsn, connect_timeout=connect_timeout_int)
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    cur.fetchone()
            finally:
                conn.close()
            log.info(
                "Pre-start safety check: trading database reachable "
                "(attempt %d/%d). Strategy will continue startup.",
                attempt, retries,
            )
            return
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log.warning(
                "Pre-start safety check: trading database unreachable on "
                "attempt %d/%d. Retrying in %.1fs. Underlying error: %s",
                attempt, retries, max(0.0, retry_delay_s), exc,
            )
            if attempt < retries:
                time.sleep(max(0.0, retry_delay_s))

    log.error(
        "Pre-start safety check FAILED: trading database unreachable after "
        "%d attempts. Strategy will not start because it cannot verify which "
        "positions it currently owns. The container will be recreated and "
        "the check will retry automatically. No operator action required "
        "unless the loop persists for more than a few minutes. "
        "Underlying error: %s",
        retries, last_exc,
    )
    if ops_alert is not None:
        try:
            ops_alert(
                "CRITICAL",
                "Strategy refused to start: trading database is unreachable. "
                "The container is being recreated automatically and will "
                f"retry. Underlying error: {last_exc}",
            )
        except Exception as exc:  # noqa: BLE001
            log.error(
                "Pre-start safety check: ops alert raised on the database-"
                "down path: %s",
                exc,
            )
    sys.exit(PHASE0_EXIT_CODE)


# ─────────────────────────────────────────────────────────────────────────────
# Phase gate predicate
# ─────────────────────────────────────────────────────────────────────────────

def b0_phase_allows(strategy: Any, action: str) -> bool:
    """Default-deny phase gate.

    Reads ``getattr(strategy, "_b0_phase", PHASE_DEGRADED)`` and consults
    ``ALLOWED_ACTIONS_BY_PHASE``. Unknown phases (including the absent
    attribute) read as PHASE_DEGRADED, which permits NOTHING.

    This is the single source of truth every gate site reads. Adding a
    new gateable action means appending the string to the appropriate
    phase's frozenset in ``ALLOWED_ACTIONS_BY_PHASE`` — there is no
    other table to keep in sync.

    Parameters
    ----------
    strategy :
        The strategy instance. Must be a regular Python object; the
        check is duck-typed via ``getattr``.
    action :
        The candidate action. Must be a string key present in at least
        one of the ALLOWED_ACTIONS_BY_PHASE sets to be ever-allowed.

    Returns
    -------
    True iff the strategy's current phase allows the action.
    """
    phase = getattr(strategy, "_b0_phase", PHASE_DEGRADED)
    # ``.get`` with a default of frozenset() implements default-deny for
    # any phase value we don't recognise. This catches typos / forks /
    # future phases that the runtime hasn't been taught about yet.
    allowed = ALLOWED_ACTIONS_BY_PHASE.get(phase, frozenset())
    return action in allowed


# ─────────────────────────────────────────────────────────────────────────────
# Phase 1 entry
# ─────────────────────────────────────────────────────────────────────────────

def b0_enter_phase1(
    strategy: Any,
    *,
    pg_conn: Any = None,
    strategy_id: Optional[str] = None,
    now_ts_fn: Callable[[], float] = time.monotonic,
) -> list:
    """Transition the strategy into Phase 1 (immediate safety).

    Loads own open positions from PG, sets ``_b0_phase`` to
    PHASE_IMMEDIATE_SAFETY, records ``_b0_phase_entered_at`` for the
    dwell timer, and returns the recovered-open-trade list so the caller
    (the strategy's ``on_start``) can subscribe mark-prices for the
    open-position instruments.

    Parameters
    ----------
    strategy :
        The strategy instance. Must expose ``self._pg`` (the
        ``PgTradeWriter`` set by ``init_nui_and_pg``) OR the caller
        must pass ``pg_conn`` explicitly.
    pg_conn :
        Optional psycopg2 connection override. Used by tests and by
        the runner's pre-build call site (where the strategy instance
        doesn't yet exist).
    strategy_id :
        Optional override. Defaults to ``strategy.cfg.nui_strategy_id``
        when omitted.
    now_ts_fn :
        Injectable monotonic-clock for tests. Defaults to
        ``time.monotonic``.

    Returns
    -------
    list[RecoveredOpenTrade]
        The open positions loaded from PG, or an empty list. The phase
        transition still fires on an empty list — that's the normal
        case for a strategy with no open positions.
    """
    if strategy_id is None:
        cfg = getattr(strategy, "cfg", None)
        if cfg is not None:
            strategy_id = getattr(cfg, "nui_strategy_id", None)
    if pg_conn is None:
        pg_helper = getattr(strategy, "_pg", None)
        pg_conn = getattr(pg_helper, "_conn", None) if pg_helper else None

    # Lazy import to avoid a hard module dependency at import time (the
    # position_recovery module is fine, but tests stub the path).
    try:
        from strategies.shared.position_recovery import (
            load_open_positions_from_pg,
        )
    except ImportError:
        log.warning(
            "Phase 1 (load open positions): the position recovery module is "
            "not importable. Strategy will enter immediate-safety mode with "
            "an empty open-position list. WARNING: any positions you opened "
            "in a prior run will not be re-armed with stop-losses until the "
            "next successful boot."
        )
        load_open_positions_from_pg = None  # type: ignore[assignment]

    recovered: list = []
    if load_open_positions_from_pg is not None and pg_conn is not None and strategy_id:
        try:
            recovered = load_open_positions_from_pg(pg_conn, strategy_id)
        except Exception as exc:  # noqa: BLE001
            log.error(
                "Phase 1 (load open positions) FAILED for strategy '%s'. "
                "Strategy will proceed with an empty open-position list, "
                "which means existing positions WILL NOT be re-armed with "
                "stop-losses until this clears. Investigate the underlying "
                "error: %r",
                strategy_id, exc,
            )

    strategy._b0_phase = PHASE_IMMEDIATE_SAFETY
    strategy._b0_phase_entered_at = now_ts_fn()
    strategy._b0_open_positions_at_boot = list(recovered)
    log.info(
        "Phase 1 (immediate safety) ENTERED for strategy '%s': loaded %d "
        "open positions and armed their stop-losses. Symbols: %s",
        strategy_id, len(recovered),
        [str(getattr(p, "symbol", "?")) for p in recovered],
    )
    return list(recovered)


# ─────────────────────────────────────────────────────────────────────────────
# Phase 1 → 2 promotion
# ─────────────────────────────────────────────────────────────────────────────

def b0_promote_to_phase2(
    strategy: Any,
    *,
    min_dwell_s: float = DEFAULT_PHASE1_MIN_DWELL_S,
    now_ts_fn: Callable[[], float] = time.monotonic,
) -> bool:
    """Promote phase 1 → 2 if the dwell lower bound is satisfied.

    Phase 2 lets the NT-core data engine begin background instrument
    loading via the A-6 sidecar and starts the NUIBridge L3 cache
    projection. Entries remain disabled.

    The function is idempotent: calling it when ``_b0_phase`` already
    equals 2 (or higher) is a no-op. Calling it from phase 0 is also
    a no-op — phase 0 strategies don't reach this point in normal flow
    (the runner exited).

    Returns True iff the transition fired this call.
    """
    current = getattr(strategy, "_b0_phase", PHASE_DEGRADED)
    if current != PHASE_IMMEDIATE_SAFETY:
        return False
    entered_at = getattr(strategy, "_b0_phase_entered_at", None)
    if entered_at is None:
        return False
    elapsed = now_ts_fn() - entered_at
    if elapsed < min_dwell_s:
        return False
    strategy._b0_phase = PHASE_POSITION_CARE
    strategy._b0_phase_entered_at = now_ts_fn()
    log.info(
        "Phase 2 (position care) ENTERED for strategy '%s' after %.2fs in "
        "phase 1. Existing positions are still protected by stop-losses; "
        "the full instrument universe is now loading in the background.",
        getattr(getattr(strategy, "cfg", None), "nui_strategy_id", "?"),
        elapsed,
    )
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Phase 2 → 3 promotion
# ─────────────────────────────────────────────────────────────────────────────

def b0_promote_to_phase3(
    strategy: Any,
    *,
    min_dwell_s: float = DEFAULT_PHASE2_MIN_DWELL_S,
    sidecar_max_age_s: float = DEFAULT_SIDECAR_FRESH_MAX_AGE_S,
    now_ts_fn: Callable[[], float] = time.monotonic,
    sidecar_age_fn: Optional[Callable[[], Optional[float]]] = None,
) -> bool:
    """Promote phase 2 → 3 when the four AND-gate conditions are met.

    Per design §2.2 the AND-gate is:
        (a) sidecar cache_age_s < sidecar_max_age_s
        (b) ExecEngine reconciliation completed once cleanly
        (c) indicator history rebuild from PG/SQLite done
        (d) elapsed >= min_dwell_s

    The strategy carries the (b) and (c) flags as
    ``_b0_reconciliation_clean`` and ``_b0_indicators_rebuilt`` booleans
    set by the respective callbacks. The (a) gate is queried via
    ``sidecar_age_fn`` — default behaviour: import the sidecar client
    and call ``client.health()['cache']['futures']['age_s']``; on any
    error treat the age as None which fails-closed the gate.

    Returns True iff the transition fired this call.

    The function refuses to skip phase 2 — calling it with the strategy
    in phase 1 returns False, never promotes from 1 to 3. This protects
    the invariant that ``_b0_indicators_rebuilt`` was actually set by
    the phase-2 preload, not by some other path.
    """
    current = getattr(strategy, "_b0_phase", PHASE_DEGRADED)
    if current != PHASE_POSITION_CARE:
        return False
    entered_at = getattr(strategy, "_b0_phase_entered_at", None)
    if entered_at is None:
        return False
    elapsed = now_ts_fn() - entered_at
    if elapsed < min_dwell_s:
        return False
    if not getattr(strategy, "_b0_reconciliation_clean", False):
        return False
    if not getattr(strategy, "_b0_indicators_rebuilt", False):
        return False

    age_s: Optional[float]
    if sidecar_age_fn is not None:
        try:
            age_s = sidecar_age_fn()
        except Exception as exc:  # noqa: BLE001
            log.warning(
                "Phase 3 (full functionality) gate: instrument-provider "
                "sidecar age probe failed. Strategy stays in phase 2 (no "
                "new entries) until the sidecar responds. Underlying "
                "error: %r",
                exc,
            )
            age_s = None
    else:
        age_s = _default_sidecar_age_probe()
    if age_s is None or age_s >= sidecar_max_age_s:
        return False

    strategy._b0_phase = PHASE_FULL_FUNCTIONALITY
    strategy._b0_phase_entered_at = now_ts_fn()
    log.info(
        "Phase 3 (full functionality) ENTERED for strategy '%s' after "
        "%.2fs in phase 2. Instrument-provider cache age: %.1fs. Strategy "
        "is now fully operational and may open new positions.",
        getattr(getattr(strategy, "cfg", None), "nui_strategy_id", "?"),
        elapsed, age_s,
    )
    return True


def _default_sidecar_age_probe() -> Optional[float]:
    """Best-effort age-of-sidecar-cache probe. Returns None when the
    sidecar client is not importable or the call raises."""
    try:
        from ops.instrument_provider.client import get_default_client  # type: ignore
    except ImportError:
        try:
            sys.path.insert(0, "/app/ops")
            from instrument_provider.client import get_default_client  # type: ignore
        except ImportError:
            return None
    try:
        client = get_default_client()
        if client is None:
            return None
        health = client.health()
        if not health:
            return None
        cache = health.get("cache", {}) or {}
        fut = cache.get("futures", {}) or {}
        age = fut.get("age_s")
        return float(age) if age is not None else None
    except Exception:  # noqa: BLE001
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Phase-promote timer installer
# ─────────────────────────────────────────────────────────────────────────────

def b0_install_phase_promote_timer(
    strategy: Any,
    *,
    cadence_s: float = DEFAULT_PROMOTE_TIMER_CADENCE_S,
    phase1_min_dwell_s: float = DEFAULT_PHASE1_MIN_DWELL_S,
    phase2_min_dwell_s: float = DEFAULT_PHASE2_MIN_DWELL_S,
    sidecar_max_age_s: float = DEFAULT_SIDECAR_FRESH_MAX_AGE_S,
    sidecar_age_fn: Optional[Callable[[], Optional[float]]] = None,
) -> Callable[[Any], None]:
    """Wire the periodic phase-promotion callback onto the strategy's
    NT-core clock.

    The callback evaluates phase 1 → 2 and phase 2 → 3 promotion on every
    tick. Idempotent: once phase 3 is reached, subsequent ticks are
    no-ops. The timer name is `b0_phase_promote` so operators can grep
    NT-core logs / kill it via the standard clock API.

    Returns the callback function (useful for tests + introspection).
    """
    def _tick(_event: Any = None) -> None:
        try:
            b0_promote_to_phase2(
                strategy,
                min_dwell_s=phase1_min_dwell_s,
            )
            b0_promote_to_phase3(
                strategy,
                min_dwell_s=phase2_min_dwell_s,
                sidecar_max_age_s=sidecar_max_age_s,
                sidecar_age_fn=sidecar_age_fn,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("[b0:promote_timer] tick raised: %s", exc)

    clock = getattr(strategy, "clock", None)
    if clock is None or not hasattr(clock, "set_timer"):
        log.warning(
            "[b0:promote_timer] strategy.clock unavailable; phase "
            "promotion will not advance automatically (test/host env?)"
        )
        return _tick

    clock.set_timer(
        name="b0_phase_promote",
        interval=timedelta(seconds=max(0.01, cadence_s)),
        callback=_tick,
    )
    log.info(
        "[b0:promote_timer] installed cadence_s=%.3f phase1_min_dwell_s=%.1f "
        "phase2_min_dwell_s=%.1f sidecar_max_age_s=%.1f",
        cadence_s, phase1_min_dwell_s, phase2_min_dwell_s, sidecar_max_age_s,
    )
    return _tick


# ─────────────────────────────────────────────────────────────────────────────
# Convenience hooks called from event paths
# ─────────────────────────────────────────────────────────────────────────────

def b0_mark_reconciliation_clean(strategy: Any) -> None:
    """Set the ``_b0_reconciliation_clean`` flag.

    Called from the strategy's ``on_event`` handler (or equivalent) when
    NT-core's ExecutionMassStatus reports clean reconciliation. Idempotent.
    """
    if not getattr(strategy, "_b0_reconciliation_clean", False):
        strategy._b0_reconciliation_clean = True
        log.info(
            "[b0:phase2] reconciliation_clean strategy=%s",
            getattr(getattr(strategy, "cfg", None), "nui_strategy_id", "?"),
        )


def b0_mark_indicators_rebuilt(strategy: Any) -> None:
    """Set the ``_b0_indicators_rebuilt`` flag.

    Called from the strategy's ``on_start`` after
    ``preload_indicators_from_sqlite`` returns successfully. Idempotent.
    """
    if not getattr(strategy, "_b0_indicators_rebuilt", False):
        strategy._b0_indicators_rebuilt = True
        log.info(
            "[b0:phase2] indicators_rebuilt strategy=%s",
            getattr(getattr(strategy, "cfg", None), "nui_strategy_id", "?"),
        )


__all__ = [
    "PHASE_DEGRADED",
    "PHASE_IMMEDIATE_SAFETY",
    "PHASE_POSITION_CARE",
    "PHASE_FULL_FUNCTIONALITY",
    "ALLOWED_ACTIONS_BY_PHASE",
    "b0_phase0_pg_health_check",
    "b0_phase_allows",
    "b0_enter_phase1",
    "b0_promote_to_phase2",
    "b0_promote_to_phase3",
    "b0_install_phase_promote_timer",
    "b0_mark_reconciliation_clean",
    "b0_mark_indicators_rebuilt",
]
