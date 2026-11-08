from pathlib import Path

from strategies.shared.nui_bridge_actor import NUIBridgeActor


ROOT = Path(__file__).resolve().parents[1]
BRIDGE = ROOT / "strategies/shared/nui_bridge_actor.py"
RUNNER = ROOT / "strategies/run.py"


def test_bridge_publishes_core_position_and_closed_ledger_rows():
    src = BRIDGE.read_text()

    assert "def _snapshot_core_position_rows" in src
    assert "def _insert_core_position_snapshot" in src
    assert "def _insert_core_closed_position_ledger" in src
    assert "nt_core_position_snapshots" in src
    assert "nt_core_closed_position_ledger" in src
    assert "PositionClosed" in src
    assert "_insert_core_closed_position_ledger" in src[src.index("elif isinstance(event, PositionClosed)") :]
    assert "StrategyId(\"EXTERNAL\")" in src or "is_external" in src


def test_bridge_publishes_core_portfolio_and_account_snapshots():
    src = BRIDGE.read_text()

    assert "def _publish_core_portfolio_snapshot" in src
    assert "def _insert_core_portfolio_snapshot" in src
    assert "nt_core_portfolio_snapshots" in src
    assert '_portfolio_map("realized_pnls")' in src
    assert '_portfolio_map("unrealized_pnls")' in src
    assert '_portfolio_map("total_pnls")' in src
    assert '_portfolio_map("net_exposures")' in src
    assert "nt_core_account_snapshots" in src
    assert "_insert_core_account_snapshot" in src


def test_runner_reconciliation_lookback_is_explicitly_audited():
    src = RUNNER.read_text()

    assert "reconciliation_lookback_mins" in src
    assert "NTV3_RECONCILIATION_LOOKBACK_MINS" in src
    assert "maximum venue history" in src


def test_core_portfolio_snapshot_degrades_missing_price_aggregates():
    class Clock:
        def timestamp_ns(self):
            return 123

    class Config:
        venue = "binance"

    class Log:
        def __init__(self):
            self.messages = []

        def warning(self, msg):
            self.messages.append(msg)

    class MoneyLike:
        currency = "USDT"

        def __init__(self, value):
            self.value = value

    class Portfolio:
        def realized_pnls(self):
            return {"USDT": MoneyLike("1.25")}

        def unrealized_pnls(self):
            raise TypeError("must be real number, not NoneType")

        def total_pnls(self):
            raise TypeError("must be real number, not NoneType")

        def net_exposures(self):
            return {}

    class ActorLike:
        _pg_available = True
        _strategy_id = "ns4dca_ctl_binance_nt"
        clock = Clock()
        config = Config()
        portfolio = Portfolio()

        def __init__(self):
            self.rows = []
            self.log = Log()

        def _insert_core_portfolio_snapshot(self, row):
            self.rows.append(row)

    actor = ActorLike()

    NUIBridgeActor._publish_core_portfolio_snapshot(actor)

    assert len(actor.rows) == 1
    assert actor.rows[0]["currency"] == "USDT"
    assert actor.rows[0]["realized_pnl"] == "1.25"
    assert actor.rows[0]["unrealized_pnl"] == "0"
    assert actor.rows[0]["total_pnl"] == "0"
    assert actor.rows[0]["stale"] is True
    assert any("unrealized_pnls" in msg for msg in actor.log.messages)


def test_core_portfolio_snapshot_marks_shared_aggregate_unscoped_for_each_observer():
    class Clock:
        def timestamp_ns(self):
            return 123

    class Config:
        venue = "binance"

    class MoneyLike:
        currency = "USDT"

        def __init__(self, value):
            self.value = value

    class Portfolio:
        def realized_pnls(self):
            return {"USDT": MoneyLike("1.25")}

        def unrealized_pnls(self):
            return {}

        def total_pnls(self):
            return {}

        def net_exposures(self):
            return {}

    class Cursor:
        def __init__(self, executions):
            self.executions = executions

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def execute(self, sql, payload):
            self.executions.append((sql, dict(payload)))

    class Connection:
        def __init__(self):
            self.executions = []

        def cursor(self):
            return Cursor(self.executions)

    class ActorLike:
        _pg_available = True
        clock = Clock()
        config = Config()
        _insert_core_portfolio_snapshot = NUIBridgeActor._insert_core_portfolio_snapshot

        def __init__(self, strategy_id, portfolio):
            # strategy_id identifies this observer/publisher, not economic ownership.
            self._strategy_id = strategy_id
            self.portfolio = portfolio
            self._pg_conn = Connection()

    shared_portfolio = Portfolio()
    first = ActorLike("strategy-observer-a", shared_portfolio)
    second = ActorLike("strategy-observer-b", shared_portfolio)

    NUIBridgeActor._publish_core_portfolio_snapshot(first)
    NUIBridgeActor._publish_core_portfolio_snapshot(second)

    first_sql, first_payload = first._pg_conn.executions[0]
    second_sql, second_payload = second._pg_conn.executions[0]
    for sql, payload in ((first_sql, first_payload), (second_sql, second_payload)):
        assert "missing_price_count, stale, ts_calculated, source" in sql
        assert "%(source)s" in sql
        assert payload["source"] == "nt_core_reconciled_portfolio_unscoped"
    assert first_payload["realized_pnl"] == second_payload["realized_pnl"]
    assert first_payload["strategy_id"] != second_payload["strategy_id"]
