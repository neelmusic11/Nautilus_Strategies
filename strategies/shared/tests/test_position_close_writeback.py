"""Phase 15 3G-C: the PositionClosed handler's live_trades writeback
(`NUIBridgeActor._update_live_trade_close_fields`) must AUTHORITATIVELY set the
row's close lifecycle — status='closed' + exit_price + exit_ts/exit_ts_ns — in
the event path, not leave the row 'open' for a lagging reconciliation. Driven
against a fake cursor so the SQL shape + params are asserted with no real PG.
"""
from __future__ import annotations

import inspect

import pytest

from strategies.shared.nui_bridge_actor import NUIBridgeActor


class _Log:
    def info(self, *a, **k): pass
    def warning(self, *a, **k): pass
    def debug(self, *a, **k): pass
    def exception(self, *a, **k): pass


class _Cursor:
    def __init__(self, sink, fetch_result):
        self._sink = sink
        self._fetch_result = fetch_result

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **k):
        self._sink.append(a)

    def fetchone(self):
        # Models the projection CTE result:
        # (match_count, id, reason, recon_status).
        return self._fetch_result


class _Conn:
    def __init__(self, fetch_result=(1, 1, "stop", "event_closed")):
        self.executed: list = []
        self._fetch_result = fetch_result

    def cursor(self):
        return _Cursor(self.executed, self._fetch_result)


class _StrictProjectionCursor(_Cursor):
    """Small fake for the close projection's cardinality boundary.

    This is deliberately not a SQL emulator.  It recognizes only the required
    cardinality CTE shape, applies its already-provided candidate rows, and
    records whether a row would have been mutated.  That makes an arbitrary
    latest-row selector impossible to accidentally bless in the unit contract.
    """

    def __init__(self, sink, candidates):
        super().__init__(sink, fetch_result=None)
        self._candidates = candidates
        self.mutated_ids: list[int] = []

    def execute(self, sql, params):
        super().execute(sql, params)
        normalized = " ".join(sql.split())
        scoped = [
            row for row in self._candidates
            if row["strategy_id"] == params["strategy_id"]
            and row["nt_position_id"] == params["nt_position_id"]
            and row["status"] in {"open", "closed", "reconciled_closed"}
        ]
        strict_cardinality_query = all((
            "WITH candidate AS" in normalized,
            "COUNT(*) AS match_count" in normalized,
            "m.match_count = 1" in normalized,
            "LIMIT 1" not in normalized,
        ))
        if not strict_cardinality_query:
            raise AssertionError(
                "close writeback must use a candidate-cardinality CTE, not an "
                "arbitrary latest-row selector"
            )
        if len(scoped) == 1:
            self.mutated_ids.append(scoped[0]["id"])
            self._fetch_result = (1, scoped[0]["id"], "stop", "event_closed")
        else:
            self._fetch_result = (len(scoped), None, None, None)


class _StrictProjectionConn:
    def __init__(self, candidates):
        self.executed: list = []
        self.cursor_instance = _StrictProjectionCursor(self.executed, candidates)

    def cursor(self):
        return self.cursor_instance


class _Cache:
    def position(self, _pid):
        return None  # no Position object → commissions_json stays None


class _Pnl:
    def as_double(self):
        return -0.22


class _Event:
    position_id = "S8-ELLIOT-LAUSDT-PERP-1-LONG"
    peak_qty = 553.7
    duration_ns = 12345
    avg_px_close = 0.0631
    realized_return = -0.003
    currency = "USDT"
    closing_order_id = "O-20260620-102919-NT-000-21"
    ts_event = 1781970000000000000
    realized_pnl = _Pnl()


class _Bridge:
    _pg_available = True
    _strategy_id = "s8_elliotv5ho_5m_binance_nt"

    def __init__(self, fetch_result=("stop",)):
        self._pg_conn = _Conn(fetch_result)
        self.log = _Log()
        self.cache = _Cache()
        self._reconnects = 0

    def _reconnect_pg(self):
        self._reconnects += 1


def _run(event=None, fetch_result=(1, 1, "stop", "event_closed")):
    b = _Bridge(fetch_result)
    reason = NUIBridgeActor._update_live_trade_close_fields(b, event or _Event())
    assert len(b._pg_conn.executed) == 1, "expected exactly one UPDATE"
    # The RETURNING+fetchone path must NOT fall into the exception handler
    # (which would spuriously bump _reconnects) on a normal write.
    assert b._reconnects == 0, "writeback took the exception path unexpectedly"
    sql, params = b._pg_conn.executed[0]
    return b, " ".join(sql.split()), params, reason


def _run_strict_projection(candidates):
    """Run the real bridge method against the narrow cardinality fake."""
    b = _Bridge()
    b._pg_conn = _StrictProjectionConn(candidates)
    reason = NUIBridgeActor._update_live_trade_close_fields(b, _Event())
    return b, b._pg_conn.cursor_instance, reason


def test_writeback_sets_status_closed():
    _b, sql, _p, _r = _run()
    assert "status = 'closed'" in sql


def test_writeback_sets_exit_price_exit_ts_idempotently():
    _b, sql, params, _r = _run()
    assert "exit_price = COALESCE(%(exit_price)s, lt.exit_price)" in sql
    assert "exit_ts = COALESCE(to_timestamp(%(exit_ts_epoch)s), lt.exit_ts)" in sql
    assert "exit_ts_ns = COALESCE(%(exit_ts_ns)s, lt.exit_ts_ns)" in sql
    assert params["exit_price"] == 0.0631
    assert params["exit_ts_ns"] == 1781970000000000000
    assert params["exit_ts_epoch"] == 1781970000000000000 / 1e9
    assert params["nt_position_id"] == "S8-ELLIOT-LAUSDT-PERP-1-LONG"


def test_writeback_targets_the_single_scoped_candidate():
    """A native close may repair one matching row, never choose among duplicates."""
    _b, sql, _p, _r = _run()
    assert "WITH candidate AS" in sql
    assert "strategy_id = %(strategy_id)s" in sql
    assert "nt_position_id = %(nt_position_id)s" in sql
    assert "status IN ('open', 'closed', 'reconciled_closed')" in sql
    assert "COUNT(*) AS match_count" in sql
    assert "m.match_count = 1" in sql
    assert "LIMIT 1" not in sql


def test_writeback_binds_strategy_id_for_scoped_repair():
    _b, _sql, params, _r = _run()
    assert params["strategy_id"] == "s8_elliotv5ho_5m_binance_nt"


def test_writeback_still_writes_pnl_and_close_detail():
    """The 3G-C additions must not drop the pre-existing close-detail columns."""
    _b, sql, params, _r = _run()
    for col in ("peak_qty", "duration_ns", "avg_px_close", "realized_return",
                "closing_order_id", "pnl_usdt"):
        assert col in sql
    assert params["pnl_usdt"] == -0.22
    assert params["closing_order_id"] == "O-20260620-102919-NT-000-21"


def test_writeback_handles_missing_close_price():
    """A PositionClosed with no avg_px_close → exit_price None, no crash."""
    class _E(_Event):
        avg_px_close = None
    _b, _sql, params, _r = _run(_E())
    assert params["exit_price"] is None


def test_writeback_noop_when_pg_unavailable():
    b = _Bridge()
    b._pg_available = False
    outcome = NUIBridgeActor._update_live_trade_close_fields(b, _Event())
    assert b._pg_conn.executed == []
    assert outcome["state"] == "unavailable"
    assert outcome["signal"] == "close_projection_unavailable"


# ── Projection outcome contract (2026-07-06 trade-notify dedup) ───────────
# The projection returns the effective close reason with its matched identity.


def test_writeback_sql_has_returning_reason():
    """The UPDATE must return reason with its exact matched row identity."""
    _b, sql, _p, _r = _run()
    assert "RETURNING lt.id, lt.reason, lt.recon_status" in sql


def test_writeback_returns_reason_on_matched_row():
    """One matched row returns its reason and matched projection outcome."""
    _b, _sql, _p, outcome = _run(fetch_result=(1, 1, "stop", "event_closed"))
    assert outcome == {
        "state": "matched", "row_id": 1, "reason": "stop",
        "recon_status": "event_closed", "match_count": 1,
    }


def test_writeback_returns_none_on_noop_update():
    """No matching row produces an explicit no-mutation health outcome."""
    _b, _sql, _p, outcome = _run(fetch_result=(0, None, None, None))
    assert outcome["state"] == "unmatched"
    assert outcome["signal"] == "close_projection_unmatched"


# ── Live P&L integrity contract (2026-10-06) ──────────────────────────────
#
# A PositionClosed event is the only authoritative source for a final exit
# price/P&L.  A venue snapshot can prove a position is flat, but it cannot
# invent those final values.  The PG projection is intentionally strict: a
# close event may update exactly one row for its (strategy_id, nt_position_id)
# pair, or it must leave live_trades untouched and make the projection failure
# visible to operators.


def _method_source(method) -> str:
    return " ".join(inspect.getsource(method).split())


def test_close_writeback_requires_exactly_one_scoped_projection_row():
    """0 or >1 matching rows must be an observable projection failure.

    Selecting ``LIMIT 1`` silently mutates whichever duplicate happens to sort
    first.  The eventual implementation may use a cardinality CTE, a guarded
    UPDATE, or equivalent, but it must not retain an arbitrary-row selector.
    """
    source = _method_source(NUIBridgeActor._update_live_trade_close_fields)

    assert "strategy_id = %(strategy_id)s" in source
    assert "nt_position_id = %(nt_position_id)s" in source
    assert "WITH candidate AS" in source
    assert "COUNT(*) AS match_count" in source
    assert "m.match_count = 1" in source
    assert "LIMIT 1" not in source, (
        "close writeback must not select an arbitrary live_trades duplicate; "
        "zero/multiple (strategy_id, nt_position_id) matches are invariant "
        "failures with no live_trades mutation"
    )
    assert "close_projection_unmatched" in source, (
        "zero/multiple close projection must publish an explicit "
        "close_projection_unmatched health signal"
    )


def test_venue_absence_marks_pending_pnl_without_inventing_exit_values():
    """Venue absence proves flatness, not final price or realized P&L."""
    source = _method_source(NUIBridgeActor._close_pg_rows_absent_from_venue_snapshot)

    assert "status = 'reconciled_closed'" in source
    assert "recon_status = 'venue_absent_pending_pnl'" in source
    assert "exit_price" not in source
    assert "pnl_usdt =" not in source
    assert "upnl_usdt = 0" not in source, (
        "a venue-absence close must preserve unknown P&L rather than write a "
        "fabricated zero"
    )


def test_native_position_closed_repairs_venue_absence_on_same_row():
    """The later native event supplies the missing authoritative close data."""
    source = _method_source(NUIBridgeActor._update_live_trade_close_fields)

    assert "recon_status = CASE" in source
    assert "WHEN lt.recon_status = 'venue_absent_pending_pnl'" in source
    assert "THEN 'event_closed_after_venue_absence'" in source
    assert "status = 'closed'" in source
    assert "exit_price = COALESCE(%(exit_price)s, lt.exit_price)" in source
    assert "pnl_usdt = COALESCE(%(pnl_usdt)s, lt.pnl_usdt)" in source


def test_unmatched_close_keeps_core_ledger_evidence_and_signals_health():
    """An unmatched projection must not discard the native close evidence."""
    source = _method_source(NUIBridgeActor._on_position_event)
    close_handler = source[source.index("elif isinstance(event, PositionClosed):"):]

    assert "_insert_core_closed_position_ledger" in close_handler
    assert "close_projection_unmatched" in close_handler
    assert close_handler.index("_insert_core_closed_position_ledger") < close_handler.index(
        "close_projection_unmatched"
    ), "persist the NT-core ledger evidence before signalling an unmatched projection"


def test_close_writeback_excludes_foreign_same_pid_and_updates_one_local_row():
    """A foreign row sharing the PID is not a candidate for this strategy."""
    pid = _Event.position_id
    bridge, cursor, reason = _run_strict_projection([
        {"id": 10, "strategy_id": "foreign_strategy", "nt_position_id": pid, "status": "open"},
        {"id": 11, "strategy_id": _Bridge._strategy_id, "nt_position_id": pid, "status": "open"},
    ])

    assert bridge._reconnects == 0
    assert cursor.mutated_ids == [11]
    assert reason["state"] == "matched"
    assert reason["reason"] == "stop"


@pytest.mark.parametrize(
    ("candidates", "expected_state", "expected_signal"),
    [
        ([], "unmatched", "close_projection_unmatched"),
        (
            [
                {"id": 21, "strategy_id": _Bridge._strategy_id, "nt_position_id": _Event.position_id, "status": "open"},
                {"id": 22, "strategy_id": _Bridge._strategy_id, "nt_position_id": _Event.position_id, "status": "closed"},
            ],
            "ambiguous",
            "close_projection_ambiguous",
        ),
    ],
    ids=("no-local-candidate", "multiple-local-candidates"),
)
def test_close_writeback_does_not_mutate_when_scoped_candidate_count_is_not_one(
    candidates, expected_state, expected_signal,
):
    """0 and >1 local candidates are projection failures, never latest-row updates."""
    bridge, cursor, reason = _run_strict_projection(candidates)

    assert bridge._reconnects == 0
    assert cursor.mutated_ids == []
    assert reason["state"] == expected_state
    assert reason["signal"] == expected_signal
    assert reason["match_count"] == len(candidates)


def test_native_report_projection_requires_exact_position_identity():
    """A native status report may refresh only one already-owned exact row.

    Symbol/side/timestamp are venue attributes, not strategy ownership proof;
    neither a fallback selector nor a reconciliation insert may turn them into
    one.  Missing/ambiguous identity must surface as a health signal instead.
    """
    source = _method_source(NUIBridgeActor._update_live_trade_from_native_row)

    assert "NATIVE_POSITION_REPORT_MISSING_ID" in source
    assert "NATIVE_POSITION_PROJECTION_UNMATCHED" in source
    assert "strategy_id = %(strategy_id)s" in source
    assert "nt_position_id = %(nt_position_id)s" in source
    assert "COUNT(*) AS match_count" in source
    assert "ORDER BY" not in source
    assert "INSERT INTO live_trades" not in source


def test_cache_projection_never_claims_or_closes_by_symbol_side_only():
    """Cache/venue status can confirm an owned row, never create or close one."""
    source = _method_source(NUIBridgeActor._project_cache_to_pg)

    assert "pg_open_ids" in source
    assert "nt_pos_id not in pg_open_ids" in source
    assert "CACHE_POSITION_UNOWNED" in source
    assert "CACHE_POSITION_PROJECTION_UNMATCHED" in source
    assert "INSERT INTO live_trades" not in source
    assert "status = 'closed'" not in source


def test_venue_absence_skips_duplicate_exact_identity_as_ambiguous():
    """A duplicate local identity remains visible; absence must not update both."""
    source = _method_source(NUIBridgeActor._close_pg_rows_absent_from_venue_snapshot)

    assert "VENUE_ABSENCE_IDENTITY_AMBIGUOUS" in source
    assert "identity_counts" in source


def test_legacy_reconciliation_actions_cannot_insert_or_finally_close_a_trade():
    """Every active reconciliation route follows the pending-P&L contract."""
    source = _method_source(NUIBridgeActor._apply_reconciliation_actions)

    assert "MISSED_INSERTED" in source
    assert "RECONCILIATION_INSERT_BLOCKED" in source
    assert "INSERT INTO live_trades" not in source
    assert "venue_absent_pending_pnl" in source
    assert "strategy_id = %(strategy_id)s" in source
    assert "nt_position_id = %(nt_position_id)s" in source


def test_reconciliation_preflight_only_checks_identity_invariants():
    """Duplicate/missing ids stop a cycle; the preflight never bulk-rewrites rows."""
    source = _method_source(NUIBridgeActor._prepare_reconciliation_open_rows)

    assert "GROUP BY nt_position_id" in source
    assert "HAVING COUNT(*) <> 1" in source
    assert "UPDATE live_trades" not in source
    assert "raise ValueError" in source


def test_unproven_ownership_prune_only_alerts_without_closing_rows():
    """Missing ownership stays visible as unknown instead of a synthetic close."""
    source = _method_source(NUIBridgeActor._prune_unproven_managed_pg_rows)

    assert "OWNERSHIP_UNPROVEN" in source
    assert "UPDATE live_trades" not in source
