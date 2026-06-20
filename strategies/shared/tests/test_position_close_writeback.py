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
    def __init__(self, sink):
        self._sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **k):
        self._sink.append(a)


class _Conn:
    def __init__(self):
        self.executed: list = []

    def cursor(self):
        return _Cursor(self.executed)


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

    def __init__(self):
        self._pg_conn = _Conn()
        self.log = _Log()
        self.cache = _Cache()
        self._reconnects = 0

    def _reconnect_pg(self):
        self._reconnects += 1


def _run(event=None):
    b = _Bridge()
    NUIBridgeActor._update_live_trade_close_fields(b, event or _Event())
    assert len(b._pg_conn.executed) == 1, "expected exactly one UPDATE"
    sql, params = b._pg_conn.executed[0]
    return b, " ".join(sql.split()), params


def test_writeback_sets_status_closed():
    _b, sql, _p = _run()
    assert "status = 'closed'" in sql


def test_writeback_sets_exit_price_exit_ts_idempotently():
    _b, sql, params = _run()
    assert "exit_price = COALESCE(exit_price, %(exit_price)s)" in sql
    assert "exit_ts = COALESCE(exit_ts, to_timestamp(%(exit_ts_epoch)s))" in sql
    assert "exit_ts_ns = COALESCE(exit_ts_ns, %(exit_ts_ns)s)" in sql
    assert params["exit_price"] == 0.0631
    assert params["exit_ts_ns"] == 1781970000000000000
    assert params["exit_ts_epoch"] == 1781970000000000000 / 1e9
    assert params["nt_position_id"] == "S8-ELLIOT-LAUSDT-PERP-1-LONG"


def test_writeback_guarded_by_status_open():
    """Idempotent / restart-safe: only an OPEN row is touched — a duplicate or
    replayed PositionClosed, or a recon that already closed it, is a no-op."""
    _b, sql, _p = _run()
    assert "WHERE nt_position_id = %(nt_position_id)s AND status = 'open'" in sql


def test_writeback_still_writes_pnl_and_close_detail():
    """The 3G-C additions must not drop the pre-existing close-detail columns."""
    _b, sql, params = _run()
    for col in ("peak_qty", "duration_ns", "avg_px_close", "realized_return",
                "closing_order_id", "pnl_usdt"):
        assert col in sql
    assert params["pnl_usdt"] == -0.22
    assert params["closing_order_id"] == "O-20260620-102919-NT-000-21"


def test_writeback_handles_missing_close_price():
    """A PositionClosed with no avg_px_close → exit_price None, no crash."""
    class _E(_Event):
        avg_px_close = None
    _b, _sql, params = _run(_E())
    assert params["exit_price"] is None


def test_writeback_noop_when_pg_unavailable():
    b = _Bridge()
    b._pg_available = False
    NUIBridgeActor._update_live_trade_close_fields(b, _Event())
    assert b._pg_conn.executed == []
