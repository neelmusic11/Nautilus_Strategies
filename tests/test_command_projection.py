"""Pure-logic + control-flow gates for CommandProjection (Phase 15 M-CL2).

These prove the "no false success" invariants WITHOUT any DB / NT-core / docker:
  * every NT order event maps to the correct lifecycle_state,
  * a rejection/denial NEVER yields 'completed',
  * a partial fill is 'partially_filled', a full fill (leaves==0) is 'completed',
  * the projection never downgrades and never overwrites a terminal state,
  * a tag-less / foreign order is a no-op (NULL-correlation tolerance),
  * an advancing event writes ONE audit row; a non-advancing one writes none.

The real UPDATE/append/COALESCE semantics against init-48 schema are covered by
the NT-V3 real-PG behavioral gate (tests/test_command_projection_pg.py there).
"""
from __future__ import annotations

import pytest

from strategies.shared.command_projection import (
    CommandProjection,
    _parse_error_code,
    extract_command_id,
    is_terminal,
    leaves_from_order_state,
    lifecycle_for_order_event,
    should_advance,
    status_for,
)


# ── lifecycle_for_order_event ────────────────────────────────────────────────
@pytest.mark.parametrize(
    "event_type,leaves,expected",
    [
        ("SUBMITTED", None, "submitted_to_exchange"),
        ("ACCEPTED", None, "exchange_accepted"),
        ("DENIED", None, "nt_denied"),
        ("REJECTED", None, "exchange_rejected"),
        ("CANCELED", None, "cancelled"),
        ("EXPIRED", None, "timed_out"),
        ("FILLED", 0, "completed"),
        ("FILLED", 0.0, "completed"),
        ("FILLED", 5, "partially_filled"),
        ("FILLED", None, "partially_filled"),   # unknown leaves → never false 'completed'
        ("filled", 0, "completed"),             # case-insensitive
        ("INITIALIZED", None, None),            # not lifecycle-advancing
        ("TRIGGERED", None, None),
        ("UPDATED", None, None),
        ("MODIFY_REJECTED", None, None),        # wired in M-CL4
        ("", None, None),
        (None, None, None),
    ],
)
def test_lifecycle_for_order_event(event_type, leaves, expected):
    assert lifecycle_for_order_event(event_type, leaves) == expected


def test_leaves_from_order_state():
    # F-R2-1: the bridge's completion derivation, unit-tested without nautilus_trader.
    assert leaves_from_order_state(True, None) == 0.0      # is_closed authoritative
    assert leaves_from_order_state(True, 5) == 0.0         # is_closed wins over leftover
    assert leaves_from_order_state(False, 0) == 0.0
    assert leaves_from_order_state(False, 5) == 5.0
    assert leaves_from_order_state(False, None) is None    # unknown → conservative partial
    assert leaves_from_order_state(False, "bad") is None


def test_leaves_then_lifecycle_full_close_completes():
    # the CANCELED→FILLED race: the trailing full fill lands with is_closed=True →
    # leaves 0 → 'completed' (so should_advance can supersede a prior 'cancelled').
    leaves = leaves_from_order_state(True, None)
    assert lifecycle_for_order_event("FILLED", leaves) == "completed"
    assert should_advance("cancelled", "completed") is True


def test_rejection_never_completes():
    """The core false-success invariant: a reject/deny can never read 'completed'."""
    for et in ("REJECTED", "DENIED"):
        st = lifecycle_for_order_event(et, None)
        assert st != "completed"
        assert is_terminal(st)
        assert status_for(st) == "failed"


# ── should_advance (monotonic, terminal-sticky) ──────────────────────────────
def test_should_advance_forward_only():
    assert should_advance(None, "submitted_to_exchange") is True
    assert should_advance("queued", "submitted_to_exchange") is True
    assert should_advance("submitted_to_exchange", "exchange_accepted") is True
    assert should_advance("partially_filled", "completed") is True


def test_should_advance_never_downgrades():
    assert should_advance("exchange_accepted", "submitted_to_exchange") is False
    assert should_advance("partially_filled", "submitted_to_exchange") is False


def test_should_advance_never_overwrites_hard_terminal():
    for term in ("completed", "exchange_rejected", "nt_denied", "failed"):
        # a late event (even another terminal) cannot overwrite a hard terminal
        assert should_advance(term, "completed") is False
        assert should_advance(term, "exchange_rejected") is False
        assert should_advance(term, "partially_filled") is False


def test_full_fill_supersedes_soft_terminal():
    # Fix 2 (audit C2): venue cancels the remainder before reporting the fill.
    # A proven full fill must win over a prior cancelled/timed_out.
    for soft in ("cancelled", "timed_out"):
        assert should_advance(soft, "completed") is True
        assert should_advance(soft, "filled") is True
        # but NOT a non-fill late event — soft terminals stay sticky otherwise
        assert should_advance(soft, "exchange_rejected") is False
        assert should_advance(soft, "partially_filled") is False


# ── status mirror ────────────────────────────────────────────────────────────
def test_status_mirror():
    assert status_for("submitted_to_exchange") == "processing"
    assert status_for("partially_filled") == "processing"
    assert status_for("completed") == "done"
    assert status_for("exchange_rejected") == "failed"
    assert status_for("cancelled") == "failed"   # operator action didn't complete → surfaced
    assert status_for("timed_out") == "failed"
    assert status_for("nope") is None


# ── extract_command_id ───────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "tags,expected",
    [
        (["cmd:42"], 42),
        (["foo", "cmd:7", "bar"], 7),
        (["cmd:007"], 7),
        (None, None),
        ([], None),
        (["foo", "bar"], None),
        (["cmd:abc"], None),
        (["cmd:"], None),
        (["CMD:5"], None),          # exact lowercase prefix only
        ("cmd:5", None),            # a bare string is not a tag list of cmd: entries
        (123, None),                # non-iterable
    ],
)
def test_extract_command_id(tags, expected):
    assert extract_command_id(tags) == expected


# ── error-code parse ─────────────────────────────────────────────────────────
def test_parse_error_code():
    assert _parse_error_code("Order would immediately trigger: -2021") == "-2021"
    assert _parse_error_code("APIError(code=-2019): Margin is insufficient") == "-2019"
    assert _parse_error_code("rejected") is None
    assert _parse_error_code(None) is None


def test_parse_error_code_prefers_code_token_over_leading_numbers():
    # Med (audit M4): a leading order-id/qty/price must not be mistaken for the code.
    assert _parse_error_code("Order 12345 rejected: insufficient margin code=-2019") == "-2019"
    assert _parse_error_code("qty 1500 rejected (code: -1100)") == "-1100"
    assert _parse_error_code("price 43210 rejected -2019") == "-2019"  # signed wins over bare


def test_parse_error_code_binance_json_keeps_sign():
    # F-R2-5 regression (round 3): real Binance reasons are raw JSON; the sign must
    # survive for -3xxx/-4xxx codes (-4164 MIN_NOTIONAL, -4061 side mismatch, -3xxx).
    assert _parse_error_code('{"code":-4164,"msg":"Order notional must be >= 5.0"}') == "-4164"
    assert _parse_error_code('{"code":-4061,"msg":"Order side does not match"}') == "-4061"
    assert _parse_error_code('{"code":-3045,"msg":"margin"}') == "-3045"
    assert _parse_error_code("rejected: -4164 min notional") == "-4164"  # bare signed tier-2


def test_safe_text_strips_nul():
    from strategies.shared.command_projection import _safe_text
    assert _safe_text("ok\x00bad") == "okbad"
    assert _safe_text(None) is None


# ── control flow against a recording fake connection ─────────────────────────
class _FakeCursor:
    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self._conn.calls.append((sql, params))
        self._conn._last_sql = sql

    def fetchone(self):
        r = self._conn.row
        if r is None:
            return None
        # _current now selects (strategy_id, lifecycle_state, status, command,
        # target_position_ids). Pad the legacy 3-tuple test rows with the command
        # + targets the fake was configured with (default: single-target force_exit,
        # so the A1 multi-target demotion does not trigger).
        return (r[0], r[1], r[2], self._conn.command, self._conn.targets)


class _FakeConn:
    def __init__(self, row, command="force_exit", targets=None):
        self.row = row            # (strategy_id, lifecycle_state, status) or None
        self.command = command
        self.targets = targets    # None / [] = single-or-no target (no A1 demotion)
        self.calls = []
        self._last_sql = ""

    def cursor(self):
        return _FakeCursor(self)


def _kinds(conn):
    """Classify the SQL statements issued (SELECT / UPDATE / AUDIT)."""
    out = []
    for sql, _ in conn.calls:
        s = sql.strip().upper()
        if s.startswith("SELECT"):
            out.append("SELECT")
        elif s.startswith("UPDATE"):
            out.append("UPDATE")
        elif "INSERT INTO NUI_AUDIT_LOG" in s:
            out.append("AUDIT")
    return out


def test_projection_advancing_writes_update_and_audit():
    conn = _FakeConn(row=("S11_ns4dca", "claimed", "processing"))
    proj = CommandProjection(conn_getter=lambda: conn)
    new = proj.project_order_event(
        command_id=99, client_order_id="O-1", event_type="SUBMITTED", leaves_qty=None,
    )
    assert new == "submitted_to_exchange"
    assert _kinds(conn) == ["SELECT", "UPDATE", "AUDIT"]
    # the UPDATE carries the advancing lifecycle param
    update_params = conn.calls[1][1]
    assert update_params["lifecycle"] == "submitted_to_exchange"
    assert update_params["status"] == "processing"


def test_projection_rejected_writes_failure_evidence():
    conn = _FakeConn(row=("S11_ns4dca", "exchange_accepted", "processing"))
    proj = CommandProjection(conn_getter=lambda: conn)
    new = proj.project_order_event(
        command_id=99, client_order_id="O-1", event_type="REJECTED", leaves_qty=None,
        reason="APIError(code=-2019): Margin is insufficient", venue_order_id="V-9",
    )
    assert new == "exchange_rejected"
    up = conn.calls[1][1]
    assert up["lifecycle"] == "exchange_rejected"
    assert up["status"] == "failed"
    assert up["failure_stage"] == "venue"
    assert up["error_code"] == "-2019"
    assert up["next_action"]            # operator guidance present
    assert "Margin is insufficient" in up["venue_raw"]
    assert "AUDIT" in _kinds(conn)
    # Med (audit M1): the immutable audit payload carries the failure evidence too
    import json as _json
    audit_params = conn.calls[2][1]     # SELECT, UPDATE, AUDIT
    audit_payload = _json.loads(audit_params[3])   # payload is the 4th positional arg
    assert audit_payload["failure_stage"] == "venue"
    assert audit_payload["error_code"] == "-2019"
    assert audit_payload["next_action"]


def test_projection_terminal_lifecycle_non_advancing_no_write():
    # Fix 8 + F-R2-2: already terminal (lifecycle) → a late event must NOT overwrite,
    # NO audit, NO coid append, AND (F-R2-2) NO no-op UPDATE — only the lookup runs.
    # status is left non-terminal so Fix 1's guard doesn't short-circuit at status.
    conn = _FakeConn(row=("S11_ns4dca", "completed", "processing"))
    proj = CommandProjection(conn_getter=lambda: conn)
    new = proj.project_order_event(
        command_id=99, client_order_id="O-2", event_type="REJECTED", leaves_qty=None,
    )
    assert new is None
    assert _kinds(conn) == ["SELECT"]         # no UPDATE, no AUDIT


def test_projection_nonterminal_non_advancing_still_appends_coid():
    # non-advancing but command still ACTIVE (stale downgrade) → record the order
    # (coid appended) but no state change, no audit.
    conn = _FakeConn(row=("S11_ns4dca", "exchange_accepted", "processing"))
    proj = CommandProjection(conn_getter=lambda: conn)
    new = proj.project_order_event(
        command_id=99, client_order_id="O-3", event_type="SUBMITTED", leaves_qty=None,
    )
    assert new is None
    assert _kinds(conn) == ["SELECT", "UPDATE"]
    assert conn.calls[1][1]["lifecycle"] is None
    assert conn.calls[1][1]["coid"] == "O-3"       # active → recorded


@pytest.mark.parametrize("term_status", ["done", "failed"])
def test_projection_never_resurrects_terminal_status(term_status):
    # M-CL2 audit C1/H4: a legacy completer (mark_command_done / reaper) already
    # set status terminal; a late order event must NOT revive the command (no
    # UPDATE, no audit) — only the lookup SELECT runs.
    conn = _FakeConn(row=("S11_ns4dca", "claimed", term_status))
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_order_event(
        command_id=99, client_order_id="O-1", event_type="FILLED", leaves_qty=0,
    ) is None
    assert _kinds(conn) == ["SELECT"]


def test_projection_no_row_is_noop():
    conn = _FakeConn(row=None)   # foreign/purged command_id
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_order_event(
        command_id=12345, client_order_id="O-1", event_type="FILLED", leaves_qty=0,
    ) is None
    assert _kinds(conn) == ["SELECT"]   # only the lookup, nothing written


def test_projection_non_advancing_event_type_is_noop():
    conn = _FakeConn(row=("S11_ns4dca", "claimed", "processing"))
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_order_event(
        command_id=99, client_order_id="O-1", event_type="INITIALIZED", leaves_qty=None,
    ) is None
    assert conn.calls == []   # returns before touching the DB


def test_projection_swallows_db_errors():
    class _Boom:
        def cursor(self):
            raise RuntimeError("pg down")

    proj = CommandProjection(conn_getter=lambda: _Boom())
    # must not raise — projection is best-effort, never breaks the bridge
    assert proj.project_order_event(
        command_id=99, client_order_id="O-1", event_type="FILLED", leaves_qty=0,
    ) is None


def test_projection_logs_structured_order_projection_failure():
    class _Boom:
        def cursor(self):
            raise RuntimeError("pg down")

    class _Logger:
        def __init__(self):
            self.messages = []

        def warning(self, message):
            self.messages.append(message)

    logger = _Logger()
    proj = CommandProjection(conn_getter=lambda: _Boom(), logger=logger)

    assert proj.project_order_event(
        command_id=99,
        client_order_id="O-1",
        event_type="FILLED",
        leaves_qty=0,
        venue_order_id="V-1",
    ) is None

    assert logger.messages == [
        (
            "event=command_projection_failed "
            "client_order_id=O-1 "
            "command_id=99 "
            "component=CommandProjection "
            "error_code=PROJECTION_FAIL "
            "error_description=\"pg down\" "
            "event_type=FILLED "
            "severity=WARNING "
            "venue_order_id=V-1"
        )
    ]


def test_projection_null_conn_is_noop():
    proj = CommandProjection(conn_getter=lambda: None)
    assert proj.project_order_event(
        command_id=99, client_order_id="O-1", event_type="FILLED", leaves_qty=0,
    ) is None


def test_order_path_multi_target_force_exit_fill_does_not_complete():
    """A1 (3h CRITICAL): a close-ALL force_exit (>1 target) must NOT complete on the
    order path when one of its N tagged closes fills — completion is the position
    path's job (all targets flat). The fill is demoted to partially_filled."""
    conn = _FakeConn(
        row=("S11_ns4dca", "exchange_accepted", "processing"),
        command="force_exit", targets=["PID-A", "PID-B", "PID-C"],
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    new = proj.project_order_event(
        command_id=99, client_order_id="O-A", event_type="FILLED", leaves_qty=0,
    )
    assert new == "partially_filled", (
        "a multi-target force_exit close fill must NOT order-complete the command"
    )


def test_order_path_single_target_force_exit_fill_still_completes():
    """A single-target force_exit keeps order-path completion (reliable + spot-safe
    where a Position close may not emit PositionClosed)."""
    conn = _FakeConn(
        row=("S11_ns4dca", "exchange_accepted", "processing"),
        command="force_exit", targets=["PID-ONLY"],
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    new = proj.project_order_event(
        command_id=99, client_order_id="O-1", event_type="FILLED", leaves_qty=0,
    )
    assert new == "completed"


def test_order_path_multi_target_force_exit_reject_still_fails():
    """A rejected close on a multi-target force_exit still surfaces FAST as a
    failure terminal (the demotion only suppresses SUCCESS, not failure)."""
    conn = _FakeConn(
        row=("S11_ns4dca", "exchange_accepted", "processing"),
        command="force_exit", targets=["PID-A", "PID-B"],
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    new = proj.project_order_event(
        command_id=99, client_order_id="O-A", event_type="REJECTED", leaves_qty=None,
        reason="-2019 margin",
    )
    assert new == "exchange_rejected"


# ── M-CL3 3e: position-flat completion path ─────────────────────────────────
#
# The position path is the COMPLETION AUTHORITY for force_exit: a PositionClosed
# completes a force_exit command only when every one of its target_position_ids
# is flat. A SQL-routing fake routes the two distinct SELECTs (commands-targeting
# a position; any-other-target-still-open) and records UPDATE/AUDIT writes.

class _PosFakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self._mode = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self._conn.calls.append((sql, params))
        s = " ".join(sql.strip().upper().split())
        if "FROM NUI_COMMANDS" in s and "TARGET_POSITION_IDS" in s:
            self._mode = "commands_targeting"
        elif "FROM LIVE_TRADES" in s and "STATUS IN ('CLOSED', 'RECONCILED_CLOSED')" in s:
            # proven-flat probe: returns the OTHER target pids with a
            # venue-confirmed close status (open / closed_orphan / missing → absent).
            self._mode = "proven_flat"
            self._params = params
        else:
            self._mode = None  # UPDATE nui_commands / INSERT audit

    def fetchall(self):
        if self._mode == "proven_flat":
            asked = list(self._params["other_position_ids"]) if self._params else []
            return [
                (pid, *self._conn.proof_counts.get(pid, (1, 1)))
                for pid in asked
                if pid in self._conn.flat_pids or pid in self._conn.proof_counts
            ]
        return list(self._conn.commands)

    def fetchone(self):
        return None


class _PosFakeConn:
    def __init__(self, commands, flat_pids=(), proof_counts=None):
        # commands: list of (id, strategy_id, lifecycle_state, status, targets)
        # flat_pids: pids PROVEN flat (live_trades status closed/reconciled_closed).
        # A pid that is open / closed_orphan / has-no-row is simply ABSENT here.
        # proof_counts: pid -> (all rows sharing the manager/PID, rows satisfying
        # the complete exact-scope terminal predicate). This models collisions
        # across accounts/instruments without relying on a database fixture.
        self.commands = commands
        self.flat_pids = set(flat_pids)
        self.proof_counts = dict(proof_counts or {})
        self.calls = []

    def cursor(self):
        return _PosFakeCursor(self)


_POSITION_ROUTE = {
    "manager_strategy_id": "S11_ns4dca",
    "nt_strategy_id": "Newstrategy4dcaCTL_NTStrategy-N4",
    "venue": "BINANCE",
    "account_id": "BINANCE-SPOT-master",
    "position_mode": "NETTING",
    "instrument_id": "ETHUSDT.BINANCE",
    "opening_order_id": "O-20261016-120000-NT-N4-1",
}


def test_position_single_target_completes():
    """One force_exit targeting the just-closed position, no other target open →
    completed (UPDATE completed + AUDIT)."""
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "submitted_to_exchange", "processing", ["PID-A"])],
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    done = proj.project_position_event(
        nt_position_id="PID-A",
        event_type="PositionClosed",
        ts=123.0,
        **_POSITION_ROUTE,
    )
    assert done == [99]
    kinds = _kinds(conn)
    assert kinds.count("UPDATE") == 1 and kinds.count("AUDIT") == 1
    update_params = next(p for sql, p in conn.calls if sql.strip().upper().startswith("UPDATE"))
    assert update_params["lifecycle"] == "completed"
    assert update_params["status"] == "done"
    assert update_params["completed_at"] == 123.0  # event ts threads into completed_at
    targeting_sql, targeting_params = next(
        (sql, params)
        for sql, params in conn.calls
        if "FROM nui_commands" in sql
    )
    assert "c.strategy_id = %(manager_strategy_id)s" in targeting_sql
    assert "lt.nt_strategy_id = %(nt_strategy_id)s" in targeting_sql
    assert "lt.venue = %(venue)s" in targeting_sql
    assert "lt.account_id = %(account_id)s" in targeting_sql
    assert "lt.declared_position_mode = %(position_mode)s" in targeting_sql
    assert "lt.instrument_id = %(instrument_id)s" in targeting_sql
    assert "NULLIF(BTRIM(lt.opening_order_id), '') IS NOT NULL" in targeting_sql
    assert "lt.opening_order_id = %(opening_order_id)s" in targeting_sql
    assert targeting_params["account_id"] == "BINANCE-SPOT-master"


def test_position_complete_event_without_exact_route_is_noop():
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "submitted_to_exchange", "processing", ["PID-A"])],
    )
    proj = CommandProjection(conn_getter=lambda: conn)

    assert proj.project_position_event(
        nt_position_id="PID-A",
        event_type="PositionClosed",
    ) == []
    assert conn.calls == []


def test_position_other_target_still_open_no_complete():
    """close_all with 2 targets; closing one while the other is still open must
    NOT complete (completed only when ALL target_position_ids are flat)."""
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "submitted_to_exchange", "processing", ["PID-A", "PID-B"])],
        flat_pids=(),  # PID-B NOT proven flat (open/orphan/missing are indistinguishable here)
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    done = proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    )
    assert done == []
    assert "UPDATE" not in _kinds(conn) and "AUDIT" not in _kinds(conn)


def test_position_multi_target_completes_when_all_proven_flat():
    """close_all with 2 targets: closing the LAST while the other is PROVEN flat
    (live_trades closed/reconciled_closed) → completed."""
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "submitted_to_exchange", "processing", ["PID-A", "PID-B"])],
        flat_pids={"PID-A"},  # the earlier-closed target is venue-confirmed flat
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    done = proj.project_position_event(
        nt_position_id="PID-B", event_type="PositionClosed", **_POSITION_ROUTE,
    )
    assert done == [99]


def test_position_other_target_closed_plus_open_duplicate_does_not_complete():
    """A terminal sibling is not proof when the adapter-scoped PID is also open
    in another exact scope. Count all rows before applying the terminal predicate.
    """
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "submitted_to_exchange", "processing", ["PID-A", "PID-B"])],
        proof_counts={"PID-B": (2, 1)},
    )
    proj = CommandProjection(conn_getter=lambda: conn)

    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == []
    assert "UPDATE" not in _kinds(conn) and "AUDIT" not in _kinds(conn)


def test_position_orphan_or_missing_other_target_does_not_complete():
    """Audit 3e F1/F2: an OTHER target that is closed_orphan (venue may still be
    live) or has no live_trades row is NOT proven flat → must NOT complete. Both
    are modelled by the pid simply being ABSENT from flat_pids (only closed /
    reconciled_closed populate it)."""
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "submitted_to_exchange", "processing", ["PID-A", "PID-ORPHAN"])],
        flat_pids=set(),  # PID-ORPHAN is closed_orphan/missing → not proven flat
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == []


def test_position_non_closed_event_is_noop():
    conn = _PosFakeConn(commands=[(99, "S11_ns4dca", "claimed", "processing", ["PID-A"])])
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionChanged", **_POSITION_ROUTE,
    ) == []
    assert conn.calls == []  # returns before any query


def test_position_empty_pid_is_noop():
    conn = _PosFakeConn(commands=[])
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_position_event(nt_position_id="", event_type="PositionClosed") == []
    assert conn.calls == []


def test_position_already_completed_not_readvanced():
    """A force_exit already 'completed' must not be re-completed (no double AUDIT)."""
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "completed", "done", ["PID-A"])],
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == []
    assert "AUDIT" not in _kinds(conn)


def test_position_soft_terminal_superseded_by_flat():
    """A cancelled close (soft terminal, status mirrored 'failed') whose position
    then actually reaches flat is superseded → completed (matches the order-path
    should_advance rule that a proven flat beats a soft terminal)."""
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "cancelled", "failed", ["PID-A"])],
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == [99]


def test_position_legacy_terminal_not_resurrected():
    """A row a LEGACY completer marked status-terminal ('done') with a non-soft
    lifecycle must NOT be revived by a late PositionClosed (no-resurrection)."""
    conn = _PosFakeConn(
        commands=[(99, "S11_ns4dca", "claimed", "done", ["PID-A"])],
    )
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == []
    assert "UPDATE" not in _kinds(conn)


def test_position_no_targeting_command_is_noop():
    conn = _PosFakeConn(commands=[])  # no force_exit targets this position
    proj = CommandProjection(conn_getter=lambda: conn)
    assert proj.project_position_event(
        nt_position_id="PID-X", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == []
    # one scoped commands-targeting query, then nothing
    assert len(conn.calls) == 1
    assert "FROM nui_commands" in conn.calls[0][0]


def test_position_swallows_db_errors():
    class _Boom:
        def cursor(self):
            raise RuntimeError("pg down")
    proj = CommandProjection(conn_getter=lambda: _Boom())
    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == []


def test_projection_logs_structured_position_projection_failure():
    class _Boom:
        def cursor(self):
            raise RuntimeError("pg down")

    class _Logger:
        def __init__(self):
            self.messages = []

        def warning(self, message):
            self.messages.append(message)

    logger = _Logger()
    proj = CommandProjection(conn_getter=lambda: _Boom(), logger=logger)

    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == []

    assert logger.messages == [
        (
            "event=command_position_projection_failed "
            "component=CommandProjection "
            "error_code=PROJECTION_FAIL "
            "error_description=\"pg down\" "
            "event_type=PositionClosed "
            "position_id=PID-A "
            "severity=WARNING"
        )
    ]


def test_position_null_conn_is_noop():
    proj = CommandProjection(conn_getter=lambda: None)
    assert proj.project_position_event(
        nt_position_id="PID-A", event_type="PositionClosed", **_POSITION_ROUTE,
    ) == []
