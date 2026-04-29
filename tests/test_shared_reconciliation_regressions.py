from __future__ import annotations

import importlib
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import ExecutionMassStatus
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.test_kit.stubs.identifiers import TestIdStubs


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_reconciler():
    return importlib.import_module("strategies.shared.position_reconciler")


def _load_bridge():
    return importlib.import_module("strategies.shared.nui_bridge_actor")


def test_reconcile_flags_cache_missing_for_managed_futures_position():
    reconciler = _load_reconciler()

    actions = reconciler.reconcile(
        binance_positions=[{
            "logical_symbol": "BNB",
            "venue_symbol": "BNBUSDT-PERP",
            "direction": "long",
            "quantity": "0.71",
            "entry_price": "601.25",
            "account_type": "futures",
        }],
        pg_open_trades=[{
            "id": 400,
            "strategy_id": "at_v11_ho_binance_nt",
            "symbol": "BNB",
            "pos_dir": 1,
            "qty": "0.71",
            "entry_price": "601.25",
            "nt_position_id": "ATV11-BNB-1-LONG",
            "status": "open",
        }],
        nt_positions=[],
        strategy_id="at_v11_ho_binance_nt",
        managed_symbols={"BNB"},
    )

    action_types = [action.action_type for action in actions]
    assert "CACHE_MISSING" in action_types
    assert "VERIFIED" not in action_types


def test_reconcile_flags_nt_only_phantom_for_spot_short_cache_position():
    reconciler = _load_reconciler()

    actions = reconciler.reconcile(
        binance_positions=[{
            "logical_symbol": "AUDIO",
            "venue_symbol": "AUDIOUSDT",
            "direction": "long",
            "quantity": "25133.0424",
            "entry_price": "0",
            "account_type": "spot",
        }],
        pg_open_trades=[{
            "id": 406,
            "strategy_id": "ns4dca_ctl_binance_nt",
            "symbol": "AUDIO",
            "pos_dir": 1,
            "qty": "25133.0424",
            "entry_price": "0",
            "nt_position_id": "AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
            "status": "open",
        }],
        nt_positions=[{
            "instrument_id": "AUDIOUSDT.BINANCE",
            "symbol": "AUDIOUSDT.BINANCE",
            "direction": "short",
            "quantity": "41888.2",
            "entry_price": "0.0201",
            "position_id": "AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
            "strategy_id": "ns4dca_ctl_binance_nt",
        }],
        strategy_id="ns4dca_ctl_binance_nt",
        managed_symbols={"AUDIO"},
    )

    phantom_actions = [action for action in actions if action.action_type == "NT_ONLY_PHANTOM"]
    assert len(phantom_actions) == 1
    assert phantom_actions[0].symbol == "AUDIO"
    assert phantom_actions[0].direction == "short"
    assert phantom_actions[0].nt_state["position_id"] == "AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000"


def test_bridge_heals_cache_missing_and_purges_nt_only_phantom():
    bridge = _load_bridge()
    action_missing = SimpleNamespace(
        action_type="CACHE_MISSING",
        symbol="BNB",
        direction="long",
        binance_state={
            "logical_symbol": "BNB",
            "quantity": "0.71",
            "entry_price": "601.25",
            "account_type": "futures",
        },
        pg_state={
            "id": 400,
            "symbol": "BNB",
            "qty": "0.71",
            "entry_price": "601.25",
            "nt_position_id": "ATV11-BNB-1-LONG",
        },
        nt_state={},
    )
    action_phantom = SimpleNamespace(
        action_type="NT_ONLY_PHANTOM",
        symbol="AUDIO",
        direction="short",
        binance_state={},
        pg_state={},
        nt_state={"position_id": "AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000"},
    )

    adopted = []
    purged = []
    stub = SimpleNamespace(
        _adopt_reconciled_position=lambda payload, source="reconciliation": adopted.append((payload, source)) or True,
        _purge_nt_phantom_position=lambda action: purged.append(action.nt_state["position_id"]) or True,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    summary = bridge.NUIBridgeActor._heal_nt_cache_from_reconciliation(
        stub,
        [action_missing, action_phantom],
    )

    assert summary == {"cache_adopted": 1, "cache_purged": 1, "cache_failed": 0}
    assert adopted == [({
        "symbol": "BNB",
        "direction": "long",
        "qty": "0.71",
        "entry_price": "601.25",
        "position_id": "ATV11-BNB-1-LONG",
    }, "reconciliation")]
    assert purged == ["AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000"]


def test_bridge_positionchange_does_not_mutate_qty():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))

    cursor = _Cursor()
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    event = SimpleNamespace(
        side="SHORT",
        instrument_id="AUDIOUSDT.BINANCE",
        quantity=41888.2,
        avg_px_open=0.0201,
        unrealized_pnl=0.0,
        position_id="AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    )

    bridge.NUIBridgeActor._update_live_trade_position(stub, event)

    assert len(cursor.calls) == 1
    sql, params = cursor.calls[0]
    assert "qty" not in sql.lower()
    assert "entry_price" not in sql.lower()
    assert params == {
        "nt_position_id": "AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        "upnl": 0.0,
    }


def test_bridge_position_report_mutates_qty_from_native_truth():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []
            self.rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))
            self.rowcount = 1

    cursor = _Cursor()
    pos = SimpleNamespace(id="API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000")
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _reconnect_pg=lambda: None,
        cache=SimpleNamespace(
            position=lambda venue_position_id: None,
            positions_open=lambda instrument_id=None: [pos],
        ),
        _strategy_id="ns4dca_ctl_binance_nt",
        _last_seen_nt_strategy_id=None,
        config=SimpleNamespace(account_type="spot"),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    stub._position_status_report_to_row = lambda current_report: bridge.NUIBridgeActor._position_status_report_to_row(stub, current_report)
    stub._resolve_nt_position_for_report = lambda current_report: bridge.NUIBridgeActor._resolve_nt_position_for_report(stub, current_report)
    report = SimpleNamespace(
        instrument_id="API3USDT.BINANCE",
        position_side="LONG",
        signed_decimal_qty=Decimal("1822.35767"),
        avg_px_open=Decimal("0.3498"),
        venue_position_id=None,
        ts_last=123,
        ts_init=123,
    )

    bridge.NUIBridgeActor._update_live_trade_from_position_report(stub, report)

    assert len(cursor.calls) == 1
    sql, params = cursor.calls[0]
    assert "set qty" in sql.lower()
    assert params["nt_position_id"] == "API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000"
    assert params["qty"] == 1822.35767
    assert params["entry_price"] == Decimal("0.3498")
    assert params["direction"] == "long"
    assert params["side"] == "buy"
    assert params["pos_dir"] == 1


def test_bridge_mark_price_persistence_does_not_backfill_qty():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []
            self.rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))
            self.rowcount = 1

    cursor = _Cursor()
    pos = SimpleNamespace(
        id="API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        strategy_id="ns4dca_ctl_binance_nt",
        side="LONG",
        quantity=2301.44,
        unrealized_pnl=lambda _price: 12.34,
    )
    stub = SimpleNamespace(
        cache=SimpleNamespace(positions_open=lambda instrument_id=None: [pos]),
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _reconnect_pg=lambda: None,
        _persist_mark_price_to_pg=lambda *args, **kwargs: None,
        _pg_notify=lambda *args, **kwargs: None,
        _last_upnl_persist_ts=0.0,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    mark_price = SimpleNamespace(
        instrument_id="API3USDT.BINANCE",
        value=0.3498,
        ts_event=10_000_000_000,
    )

    bridge.NUIBridgeActor.on_mark_price(stub, mark_price)

    assert len(cursor.calls) == 1
    sql, params = cursor.calls[0]
    assert "qty" not in sql.lower()
    assert params == (0.3498, 12.34, "API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000")


def test_bridge_empty_native_mass_status_is_treated_as_fresh_snapshot():
    bridge = _load_bridge()

    now_ns = 5_000_000_000
    notifications = []
    mass_status = ExecutionMassStatus(
        client_id=ClientId("BINANCE"),
        venue=Venue("BINANCE"),
        account_id=TestIdStubs.account_id(),
        report_id=UUID4(),
        ts_init=0,
    )
    stub = SimpleNamespace(
        _native_position_reports={"STALE": {"logical_symbol": "AUDIO"}},
        _native_position_reports_ts_ns=0,
        _native_mass_status_ts_ns=0,
        _native_recon_waiting=False,
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(
            recon_native_snapshot_max_age_secs=120,
            venue="binance",
            account_type="spot",
        ),
        clock=SimpleNamespace(timestamp_ns=lambda: now_ns),
        _publish_venue_positions_snapshot=lambda rows: notifications.append(rows),
        _run_reconciliation_cycle=lambda: notifications.append("reconciled"),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    stub._snapshot_native_venue_positions = lambda: bridge.NUIBridgeActor._snapshot_native_venue_positions(stub)
    stub._capture_native_position_report = lambda report: bridge.NUIBridgeActor._capture_native_position_report(stub, report)
    stub._capture_native_mass_status = lambda report: bridge.NUIBridgeActor._capture_native_mass_status(stub, report)

    bridge.NUIBridgeActor._on_execution_report(stub, mass_status)

    assert stub._native_position_reports == {}
    assert stub._native_mass_status_ts_ns == now_ns
    assert bridge.NUIBridgeActor._native_snapshot_is_fresh(stub, []) is True
    assert notifications == [[]]


def test_bridge_flat_snapshot_is_published_as_available():
    bridge = _load_bridge()

    payloads = []
    stub = SimpleNamespace(
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(venue="binance", account_type="spot"),
        clock=SimpleNamespace(timestamp_ns=lambda: 5_000_000_000),
        _pg_notify=lambda topic, payload: payloads.append((topic, payload)),
    )

    bridge.NUIBridgeActor._publish_venue_positions_snapshot(stub, [])

    assert payloads == [(
        "VENUE_POSITIONS_SNAPSHOT",
        {
            "strategy_id": "ns4dca_ctl_binance_nt",
            "venue": "binance",
            "account_type": "spot",
            "ts_ms": 5000,
            "available": True,
            "positions_total": 0,
            "positions_truncated": False,
            "positions": [],
        },
    )]


def test_bridge_runtime_disables_reconciliation_without_local_core(monkeypatch):
    bridge = _load_bridge()
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "vendor")

    stub = SimpleNamespace(
        config=SimpleNamespace(recon_enabled=True),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    assert bridge.NUIBridgeActor._reconciliation_runtime_enabled(stub) is False


def test_bridge_runtime_allows_reconciliation_for_release_wheel(monkeypatch):
    bridge = _load_bridge()
    monkeypatch.setenv("NTV3_NT_CORE_BUILD_MODE", "release-wheel")

    stub = SimpleNamespace(
        config=SimpleNamespace(recon_enabled=True),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    assert bridge.NUIBridgeActor._reconciliation_runtime_enabled(stub) is True
