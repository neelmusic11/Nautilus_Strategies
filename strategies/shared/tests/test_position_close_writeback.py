"""Phase 15 3G-C: the PositionClosed handler's live_trades writeback
(`NUIBridgeActor._update_live_trade_close_fields`) must AUTHORITATIVELY set the
row's close lifecycle — status='closed' + exit_price + exit_ts/exit_ts_ns — in
the event path, not leave the row 'open' for a lagging reconciliation. Driven
against a fake cursor so the SQL shape + params are asserted with no real PG.
"""
from __future__ import annotations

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
        # Models `UPDATE ... RETURNING reason`: a matched row yields a
        # 1-tuple; a 0-row (already-closed) update yields None.
        return self._fetch_result


class _Conn:
    def __init__(self, fetch_result=("stop",)):
        self.executed: list = []
        self._fetch_result = fetch_result

    def cursor(self):
        return _Cursor(self.executed, self._fetch_result)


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

    def __init__(self, fetch_result=("stop",)):
        self._pg_conn = _Conn(fetch_result)
        self.log = _Log()
        self.cache = _Cache()
        self._reconnects = 0

    def _reconnect_pg(self):
        self._reconnects += 1


def _run(event=None, fetch_result=("stop",)):
    b = _Bridge(fetch_result)
    reason = NUIBridgeActor._update_live_trade_close_fields(b, event or _Event())
    assert len(b._pg_conn.executed) == 1, "expected exactly one UPDATE"
    # The RETURNING+fetchone path must NOT fall into the exception handler
    # (which would spuriously bump _reconnects) on a normal write.
    assert b._reconnects == 0, "writeback took the exception path unexpectedly"
    sql, params = b._pg_conn.executed[0]
    return b, " ".join(sql.split()), params, reason


def test_writeback_sets_status_closed():
    _b, sql, _p, _r = _run()
    assert "status = 'closed'" in sql


def test_writeback_sets_exit_price_exit_ts_idempotently():
    _b, sql, params, _r = _run()
    assert "exit_price = COALESCE(%(exit_price)s, exit_price)" in sql
    assert "exit_ts = COALESCE(to_timestamp(%(exit_ts_epoch)s), exit_ts)" in sql
    assert "exit_ts_ns = COALESCE(%(exit_ts_ns)s, exit_ts_ns)" in sql
    assert params["exit_price"] == 0.0631
    assert params["exit_ts_ns"] == 1781970000000000000
    assert params["exit_ts_epoch"] == 1781970000000000000 / 1e9
    assert params["nt_position_id"] == "S8-ELLIOT-LAUSDT-PERP-1-LONG"


def test_writeback_targets_latest_open_or_closed_row():
    """Final PositionClosed can repair a row already closed by an earlier
    writer, but must not update historical duplicates with the same position id."""
    _b, sql, _p, _r = _run()
    assert "WHERE id = ( SELECT id FROM live_trades" in sql
    assert "WHERE nt_position_id = %(nt_position_id)s AND status IN ('open', 'closed')" in sql
    assert "ORDER BY (status = 'open') DESC, id DESC LIMIT 1" in sql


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
    reason = NUIBridgeActor._update_live_trade_close_fields(b, _Event())
    assert b._pg_conn.executed == []
    assert reason is None


# ── RETURNING reason contract (2026-07-06 trade-notify dedup) ─────────────
# The writeback ends with `RETURNING reason` and returns it so the single
# TRADE_EXIT notification can carry the row's effective close reason.


def test_writeback_sql_has_returning_reason():
    """The UPDATE must carry `RETURNING reason` so the caller can surface it."""
    _b, sql, _p, _r = _run()
    assert "RETURNING reason" in sql


def test_writeback_returns_reason_on_matched_row():
    """A matched (status='open') row → fetchone() 1-tuple → reason returned."""
    _b, _sql, _p, reason = _run(fetch_result=("stop",))
    assert reason == "stop"


def test_writeback_returns_none_on_noop_update():
    """A 0-row update (row already closed by recon) → fetchone() None → the
    method returns None so the caller omits the reason line."""
    _b, _sql, _p, reason = _run(fetch_result=None)
    assert reason is None
