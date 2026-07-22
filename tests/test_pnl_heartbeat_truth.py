import ast
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest


ACTIVE_HEARTBEAT_SOURCES = [
    Path("strategies/S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py"),
    Path("strategies/S4/S4_RalliV1_Binance/RalliV1_NT.py"),
    Path("strategies/S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py"),
    Path("strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py"),
]


class _Cursor:
    def __init__(self, row=(Decimal("3.75"),), *, fail=False):
        self.row = row
        self.fail = fail
        self.sql = ""
        self.params = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params):
        self.sql = sql
        self.params = params
        if self.fail:
            raise RuntimeError("pg down")

    def fetchone(self):
        return self.row


class _Conn:
    def __init__(self, cursor):
        self.cursor_obj = cursor
        self.rollbacks = 0

    def cursor(self):
        return self.cursor_obj

    def rollback(self):
        self.rollbacks += 1


def _strategy(conn=None, *, connected=True, strategy_id="s3_machete_v8b_binance_nt"):
    return SimpleNamespace(
        cfg=SimpleNamespace(nui_strategy_id=strategy_id),
        _pg=SimpleNamespace(connected=connected, _conn=conn),
    )


def test_open_upnl_helper_sums_pg_open_rows_and_releases_transaction():
    from strategies.shared.pnl_heartbeat import get_strategy_open_upnl_from_pg

    cur = _Cursor(row=(Decimal("1.25"),))
    conn = _Conn(cur)

    value = get_strategy_open_upnl_from_pg(_strategy(conn))

    assert value == 1.25
    assert "FROM live_trades" in cur.sql
    assert "status='open'" in cur.sql.replace(" ", "")
    assert "COALESCE(upnl_usdt_num, upnl_usdt::numeric)" in cur.sql
    assert cur.params == ("s3_machete_v8b_binance_nt",)
    assert conn.rollbacks == 1


def test_open_upnl_helper_fails_closed_and_still_releases_transaction():
    from strategies.shared.pnl_heartbeat import get_strategy_open_upnl_from_pg

    cur = _Cursor(fail=True)
    conn = _Conn(cur)

    assert get_strategy_open_upnl_from_pg(_strategy(conn)) == 0.0
    assert conn.rollbacks == 1


@pytest.mark.parametrize("source_path", ACTIVE_HEARTBEAT_SOURCES)
def test_active_strategy_heartbeats_report_pg_open_upnl_not_literal_zero(source_path):
    src = source_path.read_text()
    tree = ast.parse(src)

    heartbeat = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_nui_heartbeat"
    )
    heartbeat_src = ast.get_source_segment(src, heartbeat)
    assert heartbeat_src is not None
    assert "open_pnl=0.0" not in heartbeat_src

    calls = {
        child.func.id
        for child in ast.walk(heartbeat)
        if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
    }
    assert "get_strategy_open_upnl_from_pg" in calls
