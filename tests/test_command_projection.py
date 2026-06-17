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
        return self._conn.row


class _FakeConn:
    def __init__(self, row):
        self.row = row            # (strategy_id, lifecycle_state, status) or None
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


def test_projection_null_conn_is_noop():
    proj = CommandProjection(conn_getter=lambda: None)
    assert proj.project_order_event(
        command_id=99, client_order_id="O-1", event_type="FILLED", leaves_qty=0,
    ) is None
