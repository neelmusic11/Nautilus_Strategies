from types import SimpleNamespace


class _FakeCursor:
    def __init__(self, rows=None, raises=None):
        self._rows = rows or []
        self._raises = raises
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        self.executed.append((sql, params))
        if self._raises is not None:
            raise self._raises

    def fetchall(self):
        return self._rows


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.rollback_calls = 0
        self.commit_calls = 0

    def cursor(self):
        return self._cursor

    def rollback(self):
        self.rollback_calls += 1

    def commit(self):
        self.commit_calls += 1


def _strategy_with_pg(conn):
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy

    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = SimpleNamespace(nui_strategy_id="s4_ralli_v1_binance_nt")
    s._pg = SimpleNamespace(connected=True, _conn=conn)
    return s


def test_fetch_pg_open_trade_rows_ends_read_only_transaction():
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy

    cur = _FakeCursor(rows=[("BTCUSDT", "long", 100.0, 0.5)])
    conn = _FakeConnection(cur)
    s = _strategy_with_pg(conn)

    rows = RalliV1_NTStrategy._fetch_pg_open_trade_rows(s)

    assert rows == [("BTCUSDT", "long", 100.0, 0.5)]
    assert conn.rollback_calls == 1
    assert conn.commit_calls == 0


def test_fetch_pg_open_trade_rows_rolls_back_on_query_error():
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy

    cur = _FakeCursor(raises=RuntimeError("pg read failed"))
    conn = _FakeConnection(cur)
    s = _strategy_with_pg(conn)

    assert RalliV1_NTStrategy._fetch_pg_open_trade_rows(s) == []
    assert conn.rollback_calls == 1
    assert conn.commit_calls == 0
