from pathlib import Path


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
    assert "self.portfolio.realized_pnls(" in src
    assert "self.portfolio.unrealized_pnls(" in src
    assert "self.portfolio.total_pnls(" in src
    assert "self.portfolio.net_exposures(" in src
    assert "nt_core_account_snapshots" in src
    assert "_insert_core_account_snapshot" in src


def test_runner_reconciliation_lookback_is_explicitly_audited():
    src = RUNNER.read_text()

    assert "reconciliation_lookback_mins" in src
    assert "NTV3_RECONCILIATION_LOOKBACK_MINS" in src
    assert "maximum venue history" in src
