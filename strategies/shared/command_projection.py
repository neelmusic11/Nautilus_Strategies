"""CommandProjection — Phase 15 M-CL2 (Universal Command Lifecycle).

Event-sourced projection of NT order events onto the `nui_commands` lifecycle.

This is the component that makes **false-success structurally impossible**: a
command's `lifecycle_state` (and the back-compat `status` mirror) is driven ONLY
by REAL NautilusTrader order events — `OrderSubmitted`/`OrderAccepted`/
`OrderRejected`/`OrderDenied`/`OrderFilled`/`OrderCanceled`/`OrderExpired` — never
by an optimistic submit-return. `completed` is written only on a full
`OrderFilled` (leaves_qty == 0); a venue/risk rejection writes
`exchange_rejected`/`nt_denied` with the failure evidence.

Correlation: the executor (M-CL3+) submits NT orders with
`tags=[f"cmd:{command_id}"]`. Each downstream order event carries the order's
`client_order_id`; the bridge resolves the order from the cache, reads the
`cmd:` tag, and calls `project_order_event(command_id=…, …)` here. Orders with no
`cmd:` tag (autonomous strategy entries/exits, external/manual trades) carry no
command_id → they are simply not projected (NULL-correlation tolerance).

Design constraints (deliberate):
  * **No `nautilus_trader` import.** The bridge extracts plain values from the NT
    event and passes them in. This module is therefore unit-testable with no
    NT-core, no event loop, and no docker — the false-success invariants are
    covered by fast pure-logic tests.
  * **Never downgrades / never overwrites a terminal state.** NT's own FSM models
    venue races (e.g. CANCELED↔FILLED); we keep the first terminal we project and
    only ever advance forward by rank. Every raw event is still persisted to
    `order_events` by the bridge regardless, so nothing is lost.
  * **Runs on the NT event loop** (called from the bridge's `_on_order_event`),
    single-threaded for a given command row; `self._pg_conn` is autocommit.

Canonical vocabulary mirrors `nui/manager/commands.py` (NT-V3) — kept in sync by
the M-CL2 design doc; the lifecycle CHECK lives in `postgres/init/48`.
"""
from __future__ import annotations

import json
from typing import Callable, Optional

from strategies.shared.structured_logging import log_event

# ── Canonical lifecycle vocabulary (mirror of init 48 CHECK + commands.py) ──────
# rank = how far the command has advanced. Higher wins; terminals share the top
# rank so the FIRST terminal projected sticks (no terminal→terminal overwrite).
_RANK = {
    "requested": 0,
    "validated": 1,
    "queued": 2,
    "claimed": 3,
    "submitted_to_nt": 4,
    "submitted_to_exchange": 5,
    "exchange_accepted": 6,
    "partially_filled": 7,
    # terminal states (mutually exclusive command end-states)
    "completed": 10,
    "filled": 10,
    "nt_denied": 10,
    "exchange_rejected": 10,
    "rejected": 10,
    "cancelled": 10,
    "timed_out": 10,
    "failed": 10,
    "manual_action_required": 10,
}
_TERMINAL = frozenset(s for s, r in _RANK.items() if r >= 10)

# lifecycle_state → legacy 4-state `status` mirror (back-compat during rollout).
# Only 4 statuses exist (pending/processing/done/failed); a cancelled/timed_out
# close is surfaced as 'failed' (red in the UI) because the operator's action did
# NOT complete — the position may still be open. Documented in the M-CL2 doc.
_STATUS_MIRROR = {
    "submitted_to_nt": "processing",
    "submitted_to_exchange": "processing",
    "exchange_accepted": "processing",
    "partially_filled": "processing",
    "completed": "done",
    "filled": "done",
    "nt_denied": "failed",
    "exchange_rejected": "failed",
    "rejected": "failed",
    "cancelled": "failed",
    "timed_out": "failed",
    "failed": "failed",
    "manual_action_required": "failed",
}

# Per-failure evidence: failure_stage + next_action (operator-facing, plain English).
_FAILURE_EVIDENCE = {
    "nt_denied": (
        "nt_risk",
        "The order was blocked by your configured risk limits before it reached "
        "the exchange. Check risk limits / available margin, then re-issue.",
    ),
    "exchange_rejected": (
        "venue",
        "The exchange rejected the order (see the venue reason field). The "
        "position is unchanged — re-issue once the cause is cleared.",
    ),
    "cancelled": (
        "cancelled",
        "The order was cancelled before completing. The position may still be "
        "open — re-issue the command if the action is still required.",
    ),
    "timed_out": (
        "expired",
        "The order expired before filling. The position is unchanged — re-issue "
        "if the action is still required.",
    ),
}


def extract_command_id(tags) -> Optional[int]:
    """Return the command_id encoded in an order's `cmd:<id>` tag, else None.

    Tolerates None / non-list / malformed tags. Only a tag of the exact form
    ``cmd:<digits>`` correlates; everything else is treated as un-tagged
    (autonomous / external) → no projection.
    """
    if not tags:
        return None
    try:
        iterable = list(tags)
    except TypeError:
        return None
    for t in iterable:
        if isinstance(t, str) and t.startswith("cmd:"):
            rest = t[4:].strip()
            if rest.isdigit():
                return int(rest)
    return None


def leaves_from_order_state(is_closed, leaves_qty) -> Optional[float]:
    """Derive an order's remaining quantity from its cached post-event state, for
    lifecycle_for_order_event. NT applies a fill to the Order and marks it closed
    (is_closed=True, leaves_qty→0) BEFORE publishing the event to the bus — this
    holds for the trailing full FILLED of a CANCELED→FILLED venue race too (the
    OrderStatus FSM explicitly models the (CANCELED, FILLED) transition). So
    `is_closed` is the authority for "fully done"; otherwise use the leftover qty.

    Pure + dependency-light so the bridge's completion derivation is unit-tested
    without nautilus_trader (full live CANCELED→FILLED e2e is an M-CL3 DoD).
    """
    if is_closed:
        return 0.0
    if leaves_qty is None:
        return None
    try:
        return float(leaves_qty)
    except (TypeError, ValueError):
        return None


def lifecycle_for_order_event(event_type: str, leaves_qty: Optional[float]) -> Optional[str]:
    """Map an NT order event type → canonical lifecycle_state, or None if the
    event does not advance the command lifecycle.

    `event_type` is the short string the bridge already computes via
    `_ORDER_EVENT_TYPE_MAP` (e.g. "SUBMITTED", "REJECTED", "FILLED").

    This is the heart of "no false success": FILLED only yields `completed` when
    the order is fully done (leaves_qty == 0); a partial fill is
    `partially_filled`; REJECTED/DENIED never yield `completed`.
    """
    et = (event_type or "").upper()
    if et == "SUBMITTED":
        return "submitted_to_exchange"
    if et == "ACCEPTED":
        return "exchange_accepted"
    if et == "DENIED":
        return "nt_denied"
    if et == "REJECTED":
        return "exchange_rejected"
    if et == "CANCELED":
        return "cancelled"
    if et == "EXPIRED":
        return "timed_out"
    if et == "FILLED":
        # leaves_qty unknown → be conservative and treat as partial (never
        # false-claim 'completed' without proof the order is fully done).
        if leaves_qty is None:
            return "partially_filled"
        return "completed" if float(leaves_qty) <= 0 else "partially_filled"
    # INITIALIZED / TRIGGERED / PENDING_* / UPDATED / RELEASED / *_REJECTED:
    # not lifecycle-advancing for the order-submission commands handled in M-CL2.
    # (cancel/modify command outcomes are wired in M-CL4.)
    return None


# Soft terminals a proven full fill is allowed to supersede (M-CL2 audit C2): on
# an IOC/market close the venue can emit "cancel the remainder" BEFORE the fill
# that proves the position is flat. A genuine completed/filled is ground truth and
# must win over a prior cancelled/timed_out. Hard terminals (exchange_rejected,
# nt_denied, failed) stay final — you cannot fill a rejected order.
_SOFT_TERMINAL = frozenset({"cancelled", "timed_out"})

# NT position event types that prove a position reached flat. M-CL3 3e: a
# force_exit completes ONLY when every one of its target_position_ids is flat,
# and a position is flat when its NT Position emits PositionClosed.
_POSITION_CLOSED_EVENTS = frozenset({"PositionClosed"})


def should_advance(current: Optional[str], new_state: str) -> bool:
    """True iff `new_state` is strictly more advanced than `current`.

    Never downgrades; terminal states are sticky (first terminal wins) — EXCEPT a
    proven full fill (completed/filled) supersedes a prior soft terminal
    (cancelled/timed_out), because the position really did reach flat.
    """
    if current is None:
        return True
    if current in _TERMINAL:
        return new_state in ("completed", "filled") and current in _SOFT_TERMINAL
    return _RANK.get(new_state, -1) > _RANK.get(current, -1)


def status_for(lifecycle_state: str) -> Optional[str]:
    """The legacy 4-state `status` mirror for a lifecycle_state (None if no map)."""
    return _STATUS_MIRROR.get(lifecycle_state)


def is_terminal(lifecycle_state: str) -> bool:
    return lifecycle_state in _TERMINAL


class CommandProjection:
    """Projects NT order events onto nui_commands lifecycle + writes audit rows.

    Constructed with a `conn_getter` (returns the CURRENT autocommit psycopg2
    connection — the bridge may reconnect, so we fetch lazily each call) and a
    `logger`. Pure-value API → testable against a fake or a real PG.
    """

    def __init__(self, conn_getter: Callable[[], object], logger=None) -> None:
        self._conn_getter = conn_getter
        self._log = logger

    # ── public API ─────────────────────────────────────────────────────────
    def project_order_event(
        self,
        *,
        command_id: int,
        client_order_id: Optional[str],
        event_type: str,
        leaves_qty: Optional[float],
        reason: Optional[str] = None,
        venue_order_id: Optional[str] = None,
        ts: Optional[float] = None,
    ) -> Optional[str]:
        """Drive the lifecycle of nui_commands[command_id] from one order event.

        Returns the new lifecycle_state if it advanced, else None (stale/duplicate
        event, terminal already reached, no such command row, or non-advancing
        event type). Never raises — projection must not break order_events
        persistence; failures are logged and swallowed.
        """
        try:
            new_state = lifecycle_for_order_event(event_type, leaves_qty)
            if new_state is None:
                return None

            conn = self._conn_getter()
            if conn is None:
                return None

            row = self._current(conn, command_id)
            if row is None:
                # cmd:<id> tag present but no matching command row — a foreign or
                # already-purged command. NULL-correlation tolerance: skip.
                return None
            strategy_id, current_state, current_status, command, target_pids = row

            # A1 (audit 3h, CRITICAL): a close-ALL force_exit spawns N close orders
            # sharing ONE cmd:<id>. The ORDER path must NOT complete the command on
            # the FIRST order that fully fills, or it reports `completed` while the
            # other N-1 positions are still open. When the command targets >1
            # position, demote a SUCCESS terminal (completed/filled) to the
            # intermediate `partially_filled` so the fill is recorded and state
            # advances, but completion is deferred to project_position_event (which
            # completes only when EVERY target_position_id is proven flat). A
            # single-target force_exit keeps order-path completion (reliable + works
            # for spot, where a Position close may not emit PositionClosed). FAILURE
            # terminals (rejected/denied) always apply — a rejected close must
            # surface fast with its still-open evidence (§6c "one of N rejected").
            _n_targets = len(target_pids) if target_pids else 0
            if (str(command).lower() == "force_exit" and _n_targets > 1  # I-2: case-insensitive
                    and new_state in ("completed", "filled")):
                new_state = "partially_filled"

            # No-resurrection guard (M-CL2 audit C1/H4): during the rollout window
            # the LEGACY completers (bridge mark_command_done, manager reaper) still
            # advance the coarse `status` column without touching lifecycle_state. If
            # one of them already marked this command terminal ('done'/'failed'), a
            # late/stray order event must NOT revive it (which would flip status back
            # to 'done' via the mirror and re-introduce a false success). Finished is
            # finished. M-CL3 makes this projection the SOLE completer for cmd-tagged
            # commands, at which point this guard becomes belt-and-suspenders.
            #
            # EXCEPTION (reconciles with Fix 2): when the PROJECTION itself wrote a
            # SOFT terminal (cancelled/timed_out), it also mirrored status='failed' —
            # but a later proven full fill must still be allowed to supersede that
            # (the position really reached flat). We detect the projection's own soft
            # terminal by lifecycle_state ∈ _SOFT_TERMINAL and let should_advance
            # decide (it only permits completed/filled to win). A legacy terminal is
            # status-terminal with lifecycle NOT a soft terminal → always bail.
            if current_status in ("done", "failed") and current_state not in _SOFT_TERMINAL:
                return None

            # still append the spawned client_order_id even when we don't advance
            # (audit of every order this command produced), but only TRANSITION +
            # write an audit row when the state actually moves forward.
            advancing = should_advance(current_state, new_state)
            # Fix 8 (audit H3): only record a spawned order on a command that is
            # still active. A terminal command must not keep growing its
            # client_order_ids from reconciliation re-emits after a restart.
            append_coid = advancing or (current_state not in _TERMINAL)
            # F-R2-2: nothing to do for a stray/duplicate event against a terminal
            # command (no state change, no coid to record) — skip the no-op UPDATE.
            if not advancing and not append_coid:
                return None
            self._apply(
                conn,
                command_id=command_id,
                client_order_id=client_order_id if append_coid else None,
                advancing=advancing,
                new_state=new_state if advancing else None,
                reason=reason,
                venue_order_id=venue_order_id,
                ts=ts,
            )
            if not advancing:
                return None

            self._audit(
                conn,
                command_id=command_id,
                strategy_id=strategy_id,
                new_state=new_state,
                client_order_id=client_order_id,
                venue_order_id=venue_order_id,
                reason=reason,
                ts=ts,
            )
            return new_state
        except Exception as exc:  # never break the bridge's order_events path
            # Med (audit L1/L2): a swallowed exception is the silent-no-op class
            # Phase 15 exists to kill. Distinguish a SCHEMA/programming fault (init 48
            # not applied → missing column/relation, bad SQL) — which means the WHOLE
            # feature is silently doing nothing and MUST be loud — from a transient
            # connection blip (WARNING).
            if self._log is not None:
                # F-R2-3: classify by SQLSTATE class 42 (undefined column/table/
                # function — e.g. 42703/42P01) via pgcode, NOT a substring on the
                # message (a venue reason can legitimately contain "does not exist").
                # Fall back to the exception class name only when pgcode is absent.
                pgcode = str(getattr(exc, "pgcode", "") or "")
                schema_fault = (
                    pgcode.startswith("42")
                    or (not pgcode and "undefined" in exc.__class__.__name__.lower())
                )
                if schema_fault:
                    self._log.error(
                        f"[CommandProjection] SCHEMA FAULT — lifecycle projection is a "
                        f"NO-OP for cmd={command_id} event={event_type}: {exc}. The "
                        f"command lifecycle schema (init 48) is likely NOT applied to "
                        f"this DB — apply postgres/init/48_nui_commands_lifecycle.sql. "
                        f"| error_code=PROJECTION_SCHEMA_FAULT "
                        f"component=CommandProjection severity=ERROR"
                    )
                else:
                    log_event(
                        self._log,
                        "warning",
                        "command_projection_failed",
                        command_id=command_id,
                        client_order_id=client_order_id,
                        venue_order_id=venue_order_id,
                        event_type=event_type,
                        component="CommandProjection",
                        error_code="PROJECTION_FAIL",
                        error_description=str(exc),
                        severity="WARNING",
                    )
            return None

    def project_position_event(
        self,
        *,
        nt_position_id: Optional[str],
        event_type: str,
        ts: Optional[float] = None,
        manager_strategy_id: Optional[str] = None,
        nt_strategy_id: Optional[str] = None,
        venue: Optional[str] = None,
        account_id: Optional[str] = None,
        position_mode: Optional[str] = None,
        instrument_id: Optional[str] = None,
        opening_order_id: Optional[str] = None,
    ) -> list:
        """Complete force_exit command(s) whose target positions are now all flat.

        M-CL3 3e — the POSITION path is the *completion authority* for force_exit
        (the order path drives intermediate states + failures). On a PositionClosed
        for ``nt_position_id``, find every non-terminal force_exit command that
        targets it and, when every OTHER target is PROVEN flat (a live_trades row
        with a venue-confirmed close status — see ``_all_other_targets_proven_flat``),
        advance it to ``completed``. The just-closed position is treated as flat
        regardless of whether its ``live_trades`` row has been updated yet (the
        event is ground truth), so we only re-check the OTHER targets — this avoids
        the position-event-vs-live_trades-writer ordering race. A command whose
        targets are never all proven flat is swept by the 3f processing-age reaper
        (→ manual_action_required), NOT here.

        Returns the list of command_ids advanced to ``completed`` (possibly empty).
        Never raises — projection must not break the bridge's position_events path.
        """
        try:
            if event_type not in _POSITION_CLOSED_EVENTS:
                return []
            pid = str(nt_position_id or "").strip()
            route = {
                "manager_strategy_id": (
                    manager_strategy_id.strip()
                    if type(manager_strategy_id) is str
                    else ""
                ),
                "nt_strategy_id": (
                    nt_strategy_id.strip()
                    if type(nt_strategy_id) is str
                    else ""
                ),
                "venue": venue.strip().upper() if type(venue) is str else "",
                "account_id": account_id.strip() if type(account_id) is str else "",
                "position_mode": (
                    position_mode.strip().upper()
                    if type(position_mode) is str
                    else ""
                ),
                "instrument_id": instrument_id.strip() if type(instrument_id) is str else "",
                "opening_order_id": (
                    opening_order_id.strip()
                    if type(opening_order_id) is str
                    else ""
                ),
            }
            if (
                not pid
                or not route["manager_strategy_id"]
                or not route["nt_strategy_id"]
                or not route["venue"]
                or not route["account_id"]
                or route["position_mode"] not in {"HEDGING", "NETTING"}
                or not route["instrument_id"]
                or not route["opening_order_id"]
            ):
                return []
            conn = self._conn_getter()
            if conn is None:
                return []

            completed: list = []
            for command_id, strategy_id, current_state, current_status, targets in (
                self._commands_targeting(conn, pid, route=route)
            ):
                # No-resurrection guard (mirror of project_order_event): a LEGACY
                # completer (bridge mark_done / manager reaper) may have written a
                # status terminal; do not revive it unless the projection's own soft
                # terminal is being superseded by this proven flat.
                if current_status in ("done", "failed") and current_state not in _SOFT_TERMINAL:
                    continue
                # Only complete what can legitimately advance to 'completed' (encodes:
                # non-terminal, or a soft terminal a proven flat may supersede; a hard
                # terminal like failed/exchange_rejected/manual_action stays final).
                if not should_advance(current_state, "completed"):
                    continue
                # Complete ONLY when every OTHER target is PROVEN flat (the
                # just-closed pid is flat by virtue of THIS event). Money-safety
                # polarity: proof-of-flat, not absence-of-open — a 'closed_orphan'
                # target (NT lost track; the venue position may still be live) or a
                # target with no live_trades row (writer-gap) is NOT proven flat and
                # must NOT complete (defer to the 3f reaper → manual_action_required).
                if not self._all_other_targets_proven_flat(
                    conn,
                    targets,
                    exclude_pid=pid,
                    route=route,
                ):
                    continue
                # All targets flat → completed (terminal; projection is the sole
                # completer for cmd-tagged force_exit).
                self._apply(
                    conn,
                    command_id=command_id,
                    client_order_id=None,
                    advancing=True,
                    new_state="completed",
                    reason=None,
                    venue_order_id=None,
                    ts=ts,
                )
                self._audit(
                    conn,
                    command_id=command_id,
                    strategy_id=strategy_id,
                    new_state="completed",
                    client_order_id=None,
                    venue_order_id=None,
                    reason=None,
                    ts=ts,
                )
                completed.append(command_id)
            return completed
        except Exception as exc:  # never break the bridge's position_events path
            if self._log is not None:
                pgcode = str(getattr(exc, "pgcode", "") or "")
                schema_fault = (
                    pgcode.startswith("42")
                    or (not pgcode and "undefined" in exc.__class__.__name__.lower())
                )
                if schema_fault:
                    self._log.error(
                        f"[CommandProjection] SCHEMA FAULT — position-flat completion is a "
                        f"NO-OP for position={nt_position_id}: {exc}. The command lifecycle "
                        f"schema (init 48 + init 49 target_position_ids) is likely NOT applied "
                        f"to this DB — apply postgres/init/48 + 49. "
                        f"| error_code=PROJECTION_SCHEMA_FAULT component=CommandProjection severity=ERROR"
                    )
                else:
                    log_event(
                        self._log,
                        "warning",
                        "command_position_projection_failed",
                        position_id=nt_position_id,
                        event_type=event_type,
                        component="CommandProjection",
                        error_code="PROJECTION_FAIL",
                        error_description=str(exc),
                        severity="WARNING",
                    )
            return []

    # ── internals ───────────────────────────────────────────────────────────
    def _commands_targeting(self, conn, nt_position_id: str, *, route: dict[str, str]):
        """Rows of non-purged force_exit commands that target ``nt_position_id``.

        Returns (id, strategy_id, lifecycle_state, status, target_position_ids).
        Filtered to ``command='force_exit'`` because force_exit is the only command
        whose semantic completion IS position-flat (a reduce_position, wired in
        M-CL4, must NOT be completed by a close)."""
        with conn.cursor() as cur:
            params = {**route, "nt_position_id": nt_position_id}
            cur.execute(
                """
                WITH exact_target AS (
                    SELECT min(lt.id) AS id
                    FROM live_trades lt
                    WHERE lt.strategy_id = %(manager_strategy_id)s
                      AND lt.nt_strategy_id = %(nt_strategy_id)s
                      AND lt.venue = %(venue)s
                      AND lt.account_id = %(account_id)s
                      AND lt.declared_position_mode = %(position_mode)s
                      AND lt.position_mode_source = 'runner_config'
                      AND lt.instrument_id = %(instrument_id)s
                      AND lt.nt_position_id = %(nt_position_id)s
                      AND NULLIF(BTRIM(lt.opening_order_id), '') IS NOT NULL
                      AND lt.opening_order_id = %(opening_order_id)s
                      AND lt.status IN ('closed', 'reconciled_closed')
                    HAVING count(*) = 1
                ), unambiguous_target AS (
                    SELECT min(lt.id) AS id
                    FROM live_trades lt
                    WHERE lt.strategy_id = %(manager_strategy_id)s
                      AND lt.nt_position_id = %(nt_position_id)s
                    HAVING count(*) = 1
                )
                SELECT c.id, c.strategy_id, c.lifecycle_state, c.status,
                       c.target_position_ids
                FROM nui_commands c
                WHERE lower(c.command) = 'force_exit'
                  AND c.strategy_id = %(manager_strategy_id)s
                  AND c.target_position_ids IS NOT NULL
                  AND %(nt_position_id)s = ANY(c.target_position_ids)
                  AND EXISTS (SELECT 1 FROM exact_target)
                  AND EXISTS (SELECT 1 FROM unambiguous_target)
                """,
                params,
            )
            return cur.fetchall()

    def _all_other_targets_proven_flat(
        self,
        conn,
        targets,
        *,
        exclude_pid: str,
        route: dict[str, str],
    ) -> bool:
        """True iff every target OTHER than ``exclude_pid`` is PROVEN flat.

        Money-safety polarity (audit 3e F1/F2): a target counts as flat ONLY with
        positive proof — a live_trades row whose status is a venue-confirmed close
        (``'closed'`` or ``'reconciled_closed'``). A target still ``'open'``, a
        ``'closed_orphan'`` (NT lost track / operator orphan-close — the venue
        position MAY still be live), or one with NO live_trades row (writer-gap) is
        NOT proven flat → we do not complete and let the 3f processing-age reaper
        escalate to manual_action_required. The just-closed ``exclude_pid`` is flat
        by virtue of its PositionClosed event regardless of live_trades lag."""
        others = [t for t in dict.fromkeys(targets or ()) if t and t != exclude_pid]
        if not others:
            return True
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT nt_position_id,
                       count(*) AS total_rows,
                       count(*) FILTER (
                           WHERE nt_strategy_id = %(nt_strategy_id)s
                             AND venue = %(venue)s
                             AND account_id = %(account_id)s
                             AND declared_position_mode = %(position_mode)s
                             AND position_mode_source = 'runner_config'
                             AND NULLIF(BTRIM(instrument_id), '') IS NOT NULL
                             AND NULLIF(BTRIM(opening_order_id), '') IS NOT NULL
                             AND status IN ('closed', 'reconciled_closed')
                       ) AS proven_terminal_rows
                FROM live_trades
                WHERE strategy_id = %(manager_strategy_id)s
                  AND nt_position_id = ANY(%(other_position_ids)s)
                GROUP BY nt_position_id
                """,
                {**route, "other_position_ids": others},
            )
            proven = {
                position_id
                for position_id, total_rows, proven_terminal_rows in cur.fetchall()
                if total_rows == 1 and proven_terminal_rows == 1
            }
        return all(o in proven for o in others)

    def _current(self, conn, command_id: int):
        with conn.cursor() as cur:
            cur.execute(
                "SELECT strategy_id, lifecycle_state, status, command, target_position_ids "
                "FROM nui_commands WHERE id = %s",
                (command_id,),
            )
            return cur.fetchone()

    def _apply(
        self,
        conn,
        *,
        command_id: int,
        client_order_id: Optional[str],
        advancing: bool,
        new_state: Optional[str],
        reason: Optional[str],
        venue_order_id: Optional[str],
        ts: Optional[float],
    ) -> None:
        new_status = status_for(new_state) if (advancing and new_state) else None
        terminal = bool(advancing and new_state and is_terminal(new_state))

        failure_stage = error_code = next_action = venue_raw = None
        if advancing and new_state in _FAILURE_EVIDENCE:
            failure_stage, error_code, next_action = _failure_fields(new_state, reason)
            venue_raw = json.dumps(
                {"reason": _safe_text(reason), "venue_order_id": venue_order_id},
                default=str,
            )

        params = {
            "command_id": command_id,
            "coid": client_order_id,
            "lifecycle": new_state,            # None → unchanged (COALESCE)
            "status": new_status,              # None → unchanged
            "failure_stage": failure_stage,
            "error_code": error_code,
            "error_detail": _safe_text(reason) if (advancing and failure_stage) else None,
            "next_action": next_action,
            "venue_raw": venue_raw,
            "acked_at": ts,                    # first ack timestamp (COALESCE keeps earliest)
            "completed_at": ts if terminal else None,
        }
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE nui_commands SET
                    lifecycle_state  = COALESCE(%(lifecycle)s, lifecycle_state),
                    status           = COALESCE(%(status)s, status),
                    failure_stage    = COALESCE(%(failure_stage)s, failure_stage),
                    error_code       = COALESCE(%(error_code)s, error_code),
                    error_detail     = COALESCE(%(error_detail)s, error_detail),
                    next_action      = COALESCE(%(next_action)s, next_action),
                    venue_raw        = COALESCE(%(venue_raw)s::jsonb, venue_raw),
                    -- T-P2-05: acked_at/completed_at are timestamptz; `ts` is a
                    -- float epoch-seconds param (kept float for the nui_audit_log.ts
                    -- carve-out below) → cast to tz here. to_timestamp(NULL)=NULL,
                    -- so the COALESCE keep-earliest / keep-existing semantics hold.
                    acked_at         = COALESCE(acked_at, to_timestamp(%(acked_at)s)),
                    completed_at     = COALESCE(to_timestamp(%(completed_at)s), completed_at),
                    client_order_ids = CASE
                        WHEN %(coid)s IS NULL THEN client_order_ids
                        WHEN %(coid)s = ANY(COALESCE(client_order_ids, ARRAY[]::text[]))
                            THEN client_order_ids
                        ELSE array_append(COALESCE(client_order_ids, ARRAY[]::text[]), %(coid)s)
                    END
                WHERE id = %(command_id)s
                """,
                params,
            )

    def _audit(
        self,
        conn,
        *,
        command_id: int,
        strategy_id: str,
        new_state: str,
        client_order_id: Optional[str],
        venue_order_id: Optional[str],
        reason: Optional[str],
        ts: Optional[float],
    ) -> None:
        # Fix 7 (audit H2): a partial fill is NOT a success. Honest three-way:
        # 'success' only on a terminal completion, 'failure' on a failed terminal,
        # 'partial' for any in-progress transition (e.g. partially_filled).
        _st = status_for(new_state)
        result = "failure" if _st == "failed" else ("success" if _st == "done" else "partial")
        payload_obj = {
            "lifecycle_state": new_state,
            "client_order_id": client_order_id,
            "venue_order_id": venue_order_id,
        }
        # Med (audit M1): the audit log is the IMMUTABLE record (the nui_commands row
        # is mutable + COALESCE-overwritten by later transitions). Carry the failure
        # evidence INTO the audit payload so the permanent record is self-contained.
        f_stage, f_code, f_next = _failure_fields(new_state, reason)
        if f_stage:
            payload_obj.update({
                "failure_stage": f_stage,
                "error_code": f_code,
                "next_action": f_next,
            })
        payload = json.dumps(payload_obj, default=str)
        detail = _safe_text(reason) if reason else None
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO nui_audit_log "
                "(ts, source, actor, strategy_id, action, payload, result, detail, command_id) "
                "VALUES (COALESCE(%s, EXTRACT(EPOCH FROM now())), 'projection', 'system', "
                "%s, %s, %s, %s, %s, %s)",
                (
                    ts,
                    strategy_id,
                    f"lifecycle:{new_state}",
                    payload,
                    result,
                    detail,
                    command_id,
                ),
            )


def _safe_text(s):
    """Strip NUL bytes (and surrogate junk) from venue free-text before it is
    written to a PG TEXT/JSONB column — PG rejects \\u0000, which would otherwise
    raise inside the projection UPDATE and (because we swallow) silently stall the
    command. Returns None unchanged."""
    if s is None:
        return None
    return str(s).replace("\x00", "")


def _failure_fields(new_state: Optional[str], reason: Optional[str]):
    """(failure_stage, error_code, next_action) for a failure state, else (None,)*3.
    Single source so the nui_commands row and the immutable audit payload agree."""
    if new_state in _FAILURE_EVIDENCE:
        stage, next_action = _FAILURE_EVIDENCE[new_state]
        return stage, _parse_error_code(reason), next_action
    return None, None, None


def _parse_error_code(reason: Optional[str]) -> Optional[str]:
    """Best-effort extract a venue error code (e.g. Binance ``-2019``) from a
    free-text rejection reason. Returns None when nothing code-like is found.

    Med (audit M4): prefer an explicit ``code=-2019`` / ``code: -2019`` token, then
    a signed code (``-2019``), and only fall back to a bare 3-5 digit run last — so
    a leading order-id / quantity / price in the reason is not mistaken for the code.
    """
    if not reason:
        return None
    import re

    s = str(reason)
    # Tier 1 (F-R2-5 root-cause fix): real Binance rejections arrive as the raw JSON
    # message {"code":-4164,"msg":"…"} — the optional quotes around `code` are why a
    # plain `code[=:]` misses it. Match `code=`, `code:`, AND `"code":` and KEEP the
    # sign. This is the common path for venue rejects, so it wins first.
    m = re.search(r'"?code"?\s*[=:]\s*(-?\d{3,6})', s, re.IGNORECASE)
    if m:
        return m.group(1)
    # Tier 2: a signed venue code (Binance span -1xxx … -4xxx, 4 digits) — broad
    # enough to keep the sign on -3xxx/-4xxx (the R2-5 narrowing wrongly dropped
    # these), still shaped so a stray negative is unlikely. Only reached when no
    # `code` token exists (uncommon for real venue reasons).
    m = re.search(r"-[1-9]\d{3}", s)
    if m:
        return m.group(0)
    m = re.search(r"\d{3,5}", s)         # last-resort bare number
    return m.group(0) if m else None
