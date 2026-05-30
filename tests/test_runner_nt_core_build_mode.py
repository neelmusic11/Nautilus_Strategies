from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "strategies" / "run.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("nt_v3_runner_module", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _base_cfg():
    return {
        "account": "futures",
        "strategy_path": "S6.Strategy:Impl",
        "config_path": "S6.Strategy:Config",
        "strategy": {
            "venue": "BINANCE",
            "symbols": ["BNBUSDT"],
        },
        "nui": {
            "strategy_id": "at_v11_ho_binance_nt",
            "db_path": "",
        },
        "nt": {
            "oms_type": "HEDGING",
            "exec_engine": {},
            "risk_engine": {},
        },
    }


def test_vendor_core_build_disables_reconciliation_defaults(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "vendor")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is False
    assert "position_check_interval_secs" not in values
    assert "reconciliation_lookback_mins" not in values


def test_local_core_build_keeps_reconciliation_defaults(monkeypatch):
    """Local build with empty universe and no PG claims: reconciliation
    is on, lookback is set, but the continuous position-check is disabled
    by the universal fallback (no managed instruments to scope to)."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is True
    assert values["reconciliation_lookback_mins"] == 120
    # Universal fallback: empty include-list → continuous loop off.
    assert values["position_check_interval_secs"] is None


def test_release_wheel_build_keeps_reconciliation_defaults(monkeypatch):
    """Release-wheel build follows the same universal fallback as local."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "release-wheel")
    runner = _load_runner()

    values = runner.build_exec_engine_config_values(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert values["reconciliation"] is True
    assert values["reconciliation_lookback_mins"] == 120
    assert values["position_check_interval_secs"] is None


def test_runtime_metadata_surfaces_core_build_checkpoint(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "vendor")
    runner = _load_runner()

    metadata = runner.build_nui_runtime_metadata(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert metadata["nt_core_build_mode"] == "vendor"
    assert metadata["operator_reduce_enabled"] is False
    assert metadata["exec_reconciliation"] is False


def test_runtime_metadata_treats_release_wheel_as_trusted(monkeypatch):
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "release-wheel")
    runner = _load_runner()

    metadata = runner.build_nui_runtime_metadata(_base_cfg(), dry_run=False, demo=True, testnet=False)

    assert metadata["nt_core_build_mode"] == "release-wheel"
    assert metadata["operator_reduce_enabled"] is True
    assert metadata["exec_reconciliation"] is True


class _MockCursor:
    """Cursor that records execute() calls and returns a configured fetchall."""

    def __init__(self, rows=None):
        self.calls = []
        self._rows = list(rows or [])

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))

    def fetchall(self):
        return self._rows


class _MockConn:
    def __init__(self, cursor):
        self.cursor_obj = cursor
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


def _wire_pg(monkeypatch, runner, rows):
    cursor = _MockCursor(rows)
    conn = _MockConn(cursor)
    monkeypatch.setattr(runner, "_read_dsn_from_file_env", lambda *_args: ("postgresql://example", "env"))
    monkeypatch.setattr(runner, "_pg_connect", lambda _dsn: conn)
    return cursor, conn


def test_pg_claim_symbols_query_structure(monkeypatch):
    """SQL still pulls from live_trades, filters EXTERNAL suffixes, and
    keeps the 24h reconciled_closed lookback with audit-trail proof.
    """
    runner = _load_runner()
    cursor, conn = _wire_pg(monkeypatch, runner, [("AAVE",), ("AXL",)])

    symbols = runner._pg_claim_symbols_for_strategy("ns4dca_ctl_binance_nt")

    assert symbols == ["AAVE", "AXL"]
    sql, params = cursor.calls[0]
    sql_l = sql.lower()

    # Required filters: managed (non-EXTERNAL) + non-empty nt_position_id
    assert "from live_trades" in sql_l
    assert "strategy_id = %s" in sql_l
    assert "not like '%%-external'" in sql_l
    assert "coalesce(nt_position_id, '') <> ''" in sql_l

    # Open-row branch: format-only proof (no audit-trail EXISTS for status='open')
    assert "(status = 'open' and qty is not null and qty > 0)" in sql_l

    # Reconciled-closed branch: 24h lookback + EXISTS audit-trail proof
    assert "status = 'reconciled_closed'" in sql_l
    assert "interval '24 hours'" in sql
    assert "coalesce(proven.reason, '') = 'fill'" in sql_l
    assert "proven.entry_tag" in sql_l
    assert "proven.opening_order_id" in sql_l

    assert params == ("ns4dca_ctl_binance_nt",)
    assert conn.closed is True


def test_pg_claim_symbols_open_managed_row_does_not_require_audit_trail(monkeypatch):
    """Regression: a currently-open row with managed-format nt_position_id
    must be claimed even when no audit-trail proof exists in history.

    Bug surfaced 2026-05-04 — BABY/LA positions had managed-format
    nt_position_id (`…-Newstrategy4dcaCTL_NTStrategy-000`) but the
    bridge actor's _project_cache_to_pg had overwritten the original
    entry-fill row's reason/entry_tag/opening_order_id to empty via
    repeated `WS-2 Stage 3b cache projection` UPSERTs. The pre-fix
    EXISTS subquery rejected them, NT-core re-tagged the venue
    PositionStatusReports as EXTERNAL, and the strategy went orphaned.
    """
    runner = _load_runner()

    # Two open rows simulating BABY (managed format, no audit history)
    # AAVE in this fixture has the same lack of audit fields too.
    cursor, _conn = _wire_pg(
        monkeypatch, runner, [("AAVE",), ("BABY",), ("LA",)]
    )

    symbols = runner._pg_claim_symbols_for_strategy("ns4dca_ctl_binance_nt")

    # All three are returned — the SQL no longer requires audit-trail
    # proof for currently-open managed positions.
    assert set(symbols) == {"AAVE", "BABY", "LA"}

    sql_l = cursor.calls[0][0].lower()

    # Critical: the open-row branch does NOT have an EXISTS proof
    # subquery wrapped around it. Find the open clause and assert no
    # EXISTS appears before the OR for the closed branch.
    open_clause_start = sql_l.find("(status = 'open'")
    closed_clause_start = sql_l.find("status = 'reconciled_closed'")
    assert open_clause_start != -1
    assert closed_clause_start != -1
    assert open_clause_start < closed_clause_start
    open_window = sql_l[open_clause_start:closed_clause_start]
    assert "exists" not in open_window, (
        "open-row branch should not require an EXISTS audit-trail check; "
        "found EXISTS inside the open clause: " + open_window
    )


def test_build_external_order_claims_merges_pg_reclaim_symbols(monkeypatch):
    runner = _load_runner()
    cfg = {
        "account": "spot",
        "symbol_map": {},
        "strategy": {
            "venue": "BINANCE",
            "universe": [],
        },
        "nui": {
            "strategy_id": "ns4dca_ctl_binance_nt",
        },
    }
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["AAVE", "STRK"])

    claims = runner._build_external_order_claims(cfg)

    assert claims == [
        "AAVEUSDT.BINANCE",
        "STRKUSDT.BINANCE",
    ]


def _spot_cfg(universe=None, claims=None):
    """Helper for the reconciliation_instrument_ids tests."""
    return {
        "account": "spot",
        "symbol_map": {},
        "strategy_path": "S11.Strategy:Impl",
        "config_path": "S11.Strategy:Config",
        "strategy": {
            "venue": "BINANCE",
            "universe": list(universe or []),
        },
        "nui": {
            "strategy_id": "ns4dca_ctl_binance_nt",
            "db_path": "",
        },
        "nt": {
            "oms_type": "NETTING",
            "exec_engine": {},
            "risk_engine": {},
        },
    }


def test_reconciliation_instrument_ids_combines_universe_and_claims(monkeypatch):
    """Universe symbols and PG-claim symbols both feed the include-list."""
    pytest.importorskip("nautilus_trader.model.identifiers")
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["AAVE", "STRK"])

    values = runner.build_exec_engine_config_values(
        _spot_cfg(universe=["BNB"]), dry_run=False, demo=True, testnet=False,
    )

    assert "reconciliation_instrument_ids" in values
    ids = [str(iid) for iid in values["reconciliation_instrument_ids"]]
    assert ids == ["AAVEUSDT.BINANCE", "BNBUSDT.BINANCE", "STRKUSDT.BINANCE"]


def test_reconciliation_instrument_ids_dedupes_overlap(monkeypatch):
    """A symbol present in both universe and claims appears once."""
    pytest.importorskip("nautilus_trader.model.identifiers")
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["AAVE", "STRK"])

    values = runner.build_exec_engine_config_values(
        _spot_cfg(universe=["AAVE"]), dry_run=False, demo=True, testnet=False,
    )

    ids = [str(iid) for iid in values["reconciliation_instrument_ids"]]
    assert ids == ["AAVEUSDT.BINANCE", "STRKUSDT.BINANCE"]


def test_reconciliation_instrument_ids_omitted_when_empty(monkeypatch):
    """Empty universe + no claims: the include-list is omitted AND the
    continuous position-check loop is disabled (universal fallback so
    dynamic-universe strategies with no current positions don't expose
    cross-strategy holdings to NT-core's Path B)."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "local")
    runner = _load_runner()
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: [])

    values = runner.build_exec_engine_config_values(
        _spot_cfg(universe=[]), dry_run=False, demo=True, testnet=False,
    )

    assert "reconciliation_instrument_ids" not in values
    assert values["position_check_interval_secs"] is None


def test_reconciliation_instrument_ids_skipped_in_vendor_build(monkeypatch):
    """Vendor build path returns early before the include-list is set —
    reconciliation is disabled entirely so the field is moot."""
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "vendor")
    runner = _load_runner()
    monkeypatch.setattr(runner, "_pg_claim_symbols_for_strategy", lambda _sid: ["AAVE"])

    values = runner.build_exec_engine_config_values(
        _spot_cfg(universe=["BNB"]), dry_run=False, demo=True, testnet=False,
    )

    assert values["reconciliation"] is False
    assert "reconciliation_instrument_ids" not in values
