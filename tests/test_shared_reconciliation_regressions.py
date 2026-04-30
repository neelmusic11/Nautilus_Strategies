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


def test_reconcile_flags_cache_missing_for_managed_spot_position():
    reconciler = _load_reconciler()

    actions = reconciler.reconcile(
        binance_positions=[{
            "logical_symbol": "API3",
            "venue_symbol": "API3USDT",
            "direction": "long",
            "quantity": "4225.3",
            "entry_price": "0",
            "account_type": "spot",
        }],
        pg_open_trades=[{
            "id": 402,
            "strategy_id": "ns4dca_ctl_binance_nt",
            "symbol": "API3",
            "pos_dir": 1,
            "qty": "4225.3",
            "entry_price": "0.3498",
            "nt_position_id": "API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
            "status": "open",
        }],
        nt_positions=[],
        strategy_id="ns4dca_ctl_binance_nt",
        managed_symbols={"API3"},
        managed_keys={("API3", "long")},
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


def test_reconcile_reclaims_recently_reconciled_closed_strategy_position():
    reconciler = _load_reconciler()

    hint_row = {
        "id": 403,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "AAVE",
        "pos_dir": 1,
        "entry_price": "95.47",
        "qty": "2.956983",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        "status": "reconciled_closed",
        "recon_status": "reconciled_closed",
    }
    actions = reconciler.reconcile(
        binance_positions=[{
            "logical_symbol": "AAVE",
            "venue_symbol": "AAVEUSDT",
            "direction": "long",
            "quantity": "2.956983",
            "entry_price": "0",
            "account_type": "spot",
        }],
        pg_open_trades=[],
        nt_positions=[],
        strategy_id="ns4dca_ctl_binance_nt",
        managed_keys={("AAVE", "long")},
        managed_hints={("AAVE", "long"): hint_row},
    )

    assert len(actions) == 1
    assert actions[0].action_type == "MISSED_INSERTED"
    assert actions[0].pg_state["nt_position_id"] == hint_row["nt_position_id"]
    assert "Recently strategy-owned" in actions[0].reason


def test_reconcile_flags_unowned_nt_external_position_as_external():
    reconciler = _load_reconciler()

    actions = reconciler.reconcile(
        binance_positions=[{
            "logical_symbol": "FIL",
            "venue_symbol": "FILUSDT",
            "direction": "long",
            "quantity": "58.35159",
            "entry_price": "0",
            "account_type": "spot",
        }],
        pg_open_trades=[],
        nt_positions=[{
            "instrument_id": "FILUSDT.BINANCE",
            "symbol": "FILUSDT.BINANCE",
            "direction": "long",
            "quantity": "58.35159",
            "entry_price": "0",
            "position_id": "FILUSDT.BINANCE-EXTERNAL",
            "strategy_id": "EXTERNAL",
        }],
        strategy_id="ns4dca_ctl_binance_nt",
    )

    assert len(actions) == 1
    assert actions[0].action_type == "EXTERNAL_FLAGGED"
    assert "no PG/NT owner" in actions[0].reason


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
        _reconciliation_adopt_payload=lambda action: bridge.NUIBridgeActor._reconciliation_adopt_payload(stub, action),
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


def test_fetch_recent_reconciled_closures_requires_proven_trade_history():
    bridge = _load_bridge()

    class _Cursor:
        description = [
            ("id",), ("strategy_id",), ("symbol",), ("side",), ("pos_dir",),
            ("entry_price",), ("qty",), ("status",), ("nt_position_id",),
            ("recon_status",), ("reason",), ("recon_ts",), ("exit_ts",),
        ]

        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))

        def fetchall(self):
            return []

    cursor = _Cursor()
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        config=SimpleNamespace(recon_recent_reclaim_lookback_minutes=1440),
        log=SimpleNamespace(exception=lambda *args, **kwargs: None),
        _reconnect_pg=lambda: None,
    )

    result = bridge.NUIBridgeActor._fetch_recent_reconciled_closures(
        stub,
        "ns4dca_ctl_binance_nt",
    )

    assert result == {}
    sql, params = cursor.calls[0]
    sql_l = sql.lower()
    assert "coalesce(proven.reason, '') = 'fill'" in sql_l
    assert "proven.entry_tag" in sql_l
    assert "proven.opening_order_id" in sql_l
    assert "not like '%%-external'" in sql_l
    assert params == ("ns4dca_ctl_binance_nt", 1440)


def test_fetch_proven_managed_keys_requires_trade_provenance():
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

        def fetchall(self):
            return [("AAVE", 1), ("BLUR", 1)]

    cursor = _Cursor()
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        log=SimpleNamespace(exception=lambda *args, **kwargs: None),
        _reconnect_pg=lambda: None,
    )

    keys = bridge.NUIBridgeActor._fetch_proven_managed_keys(stub, "ns4dca_ctl_binance_nt")

    assert keys == {("AAVE", "long"), ("BLUR", "long")}
    sql, params = cursor.calls[0]
    sql_l = sql.lower()
    assert "coalesce(reason, '') = 'fill'" in sql_l
    assert "coalesce(entry_tag, '') <> ''" in sql_l
    assert "coalesce(opening_order_id, '') <> ''" in sql_l
    assert "coalesce(venue_order_id, '') <> ''" in sql_l
    assert params == ("ns4dca_ctl_binance_nt",)


def test_bridge_heals_spot_cache_missing_using_pg_entry_price():
    bridge = _load_bridge()
    action_missing = SimpleNamespace(
        action_type="CACHE_MISSING",
        symbol="API3",
        direction="long",
        binance_state={
            "logical_symbol": "API3",
            "quantity": "4225.3",
            "entry_price": "0",
            "account_type": "spot",
        },
        pg_state={
            "id": 402,
            "symbol": "API3",
            "qty": "4225.3",
            "entry_price": "0.3498",
            "nt_position_id": "API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        },
        nt_state={},
    )

    adopted = []
    stub = SimpleNamespace(
        _reconciliation_adopt_payload=lambda action: bridge.NUIBridgeActor._reconciliation_adopt_payload(stub, action),
        _adopt_reconciled_position=lambda payload, source="reconciliation": adopted.append((payload, source)) or True,
        _purge_nt_phantom_position=lambda action: False,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    summary = bridge.NUIBridgeActor._heal_nt_cache_from_reconciliation(stub, [action_missing])

    assert summary == {"cache_adopted": 1, "cache_purged": 0, "cache_failed": 0}
    assert adopted == [({
        "symbol": "API3",
        "direction": "long",
        "qty": "4225.3",
        "entry_price": "0.3498",
        "position_id": "API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }, "reconciliation")]


def test_bridge_defers_single_empty_snapshot_when_managed_positions_exist():
    bridge = _load_bridge()
    stub = SimpleNamespace(
        _recon_empty_snapshot_count=0,
        config=SimpleNamespace(recon_empty_snapshot_confirmations=2),
    )

    first = bridge.NUIBridgeActor._should_defer_empty_native_snapshot(
        stub,
        [],
        [{"id": 402, "symbol": "API3"}],
        [],
    )
    second = bridge.NUIBridgeActor._should_defer_empty_native_snapshot(
        stub,
        [],
        [{"id": 402, "symbol": "API3"}],
        [],
    )

    assert first is True
    assert second is False
    assert stub._recon_empty_snapshot_count == 2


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


def test_bridge_position_report_reclaims_recently_reconciled_closed_strategy_position():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))
            if "insert into live_trades" in sql.lower():
                self.rowcount = 1
            else:
                self.rowcount = 0

    cursor = _Cursor()
    pos = SimpleNamespace(id="AAVEUSDT.BINANCE-EXTERNAL")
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
        _fetch_recent_reconciled_closures=lambda strategy_id: {
            ("AAVE", "long"): {
                "id": 403,
                "strategy_id": strategy_id,
                "symbol": "AAVE",
                "pos_dir": 1,
                "entry_price": "95.47",
                "qty": "2.956983",
                "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
                "status": "reconciled_closed",
                "recon_status": "reconciled_closed",
            },
        },
        config=SimpleNamespace(account_type="spot"),
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )
    stub._position_status_report_to_row = lambda current_report: {
        "instrument_id": "AAVEUSDT.BINANCE",
        "venue_symbol": "AAVEUSDT",
        "logical_symbol": "AAVE",
        "direction": "long",
        "position_side": "long",
        "quantity": "2.95708",
        "signed_quantity": "2.95708",
        "entry_price": "0",
        "mark_price": None,
        "unrealized_pnl": None,
        "account_type": "spot",
        "ts_event_ns": 123,
    }
    stub._resolve_nt_position_for_report = lambda current_report: bridge.NUIBridgeActor._resolve_nt_position_for_report(stub, current_report)
    report = SimpleNamespace(
        instrument_id="AAVEUSDT.BINANCE",
        position_side="LONG",
        signed_decimal_qty=Decimal("2.95708"),
        avg_px_open=Decimal("0"),
        venue_position_id=None,
        ts_last=123,
        ts_init=123,
    )

    bridge.NUIBridgeActor._update_live_trade_from_position_report(stub, report)

    assert len(cursor.calls) == 3
    insert_sql, insert_params = cursor.calls[-1]
    assert "insert into live_trades" in insert_sql.lower()
    assert insert_params[1] == "AAVE"
    assert insert_params[4] == Decimal("95.47")
    assert insert_params[5] == Decimal("95.47")
    assert insert_params[6] == 2.95708
    assert insert_params[7] == 2.95708
    assert insert_params[9] == "AAVEUSDT.BINANCE-EXTERNAL"


def test_bridge_position_report_does_not_claim_unhinted_external_position():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))
            self.rowcount = 0

    cursor = _Cursor()
    pos = SimpleNamespace(id="FILUSDT.BINANCE-EXTERNAL")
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
        _fetch_recent_reconciled_closures=lambda strategy_id: {},
        config=SimpleNamespace(account_type="spot"),
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )
    stub._position_status_report_to_row = lambda current_report: {
        "instrument_id": "FILUSDT.BINANCE",
        "venue_symbol": "FILUSDT",
        "logical_symbol": "FIL",
        "direction": "long",
        "position_side": "long",
        "quantity": "58.35159",
        "signed_quantity": "58.35159",
        "entry_price": "0",
        "mark_price": None,
        "unrealized_pnl": None,
        "account_type": "spot",
        "ts_event_ns": 123,
    }
    stub._resolve_nt_position_for_report = lambda current_report: bridge.NUIBridgeActor._resolve_nt_position_for_report(stub, current_report)
    report = SimpleNamespace(
        instrument_id="FILUSDT.BINANCE",
        position_side="LONG",
        signed_decimal_qty=Decimal("58.35159"),
        avg_px_open=Decimal("0"),
        venue_position_id=None,
        ts_last=123,
        ts_init=123,
    )

    bridge.NUIBridgeActor._update_live_trade_from_position_report(stub, report)

    assert len(cursor.calls) == 2
    assert all("insert into live_trades" not in sql.lower() for sql, _ in cursor.calls)


def test_bridge_projects_recovered_managed_positions_into_pg_from_cache():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))
            sql_l = sql.lower()
            if "insert into live_trades" in sql_l:
                self.rowcount = 1
            else:
                self.rowcount = 0

    cursor = _Cursor()
    aave_pos = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(symbol="AAVEUSDT"),
        side="LONG",
        quantity=Decimal("2.956983"),
        avg_px_open=Decimal("95.47"),
    )
    fil_pos = SimpleNamespace(
        id="FILUSDT.BINANCE-EXTERNAL",
        instrument_id=SimpleNamespace(symbol="FILUSDT"),
        side="LONG",
        quantity=Decimal("58.35159"),
        avg_px_open=Decimal("0"),
    )
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _reconnect_pg=lambda: None,
        cache=SimpleNamespace(positions_open=lambda: [aave_pos, fil_pos]),
        _strategy_id="ns4dca_ctl_binance_nt",
        _native_position_reports={},
        _fetch_recent_reconciled_closures=lambda strategy_id: {
            ("AAVE", "long"): {
                "id": 403,
                "strategy_id": strategy_id,
                "symbol": "AAVE",
                "pos_dir": 1,
                "entry_price": "95.47",
                "qty": "2.956983",
                "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
                "status": "reconciled_closed",
                "recon_status": "reconciled_closed",
            },
        },
        config=SimpleNamespace(account_type="spot"),
        clock=SimpleNamespace(timestamp_ns=lambda: 123),
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )

    bridge.NUIBridgeActor._project_recovered_managed_positions_to_pg(stub)

    assert len(cursor.calls) == 3
    insert_sql, insert_params = cursor.calls[-1]
    assert "insert into live_trades" in insert_sql.lower()
    assert insert_params[1] == "AAVE"
    assert insert_params[4] == Decimal("95.47")
    assert insert_params[5] == Decimal("95.47")
    assert insert_params[6] == 2.956983
    assert insert_params[7] == 2.956983
    assert insert_params[9] == "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000"


def test_bridge_prunes_unmanaged_external_pg_rows():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []
            self.rows = [(1, "FIL"), (2, "AAVE")]
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))
            sql_l = sql.lower()
            if "select id, symbol" in sql_l:
                self.rowcount = len(self.rows)
            elif "update live_trades" in sql_l:
                self.rowcount = 1
            else:
                self.rowcount = 0

        def fetchall(self):
            return self.rows

    cursor = _Cursor()
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _reconnect_pg=lambda: None,
        _strategy_id="ns4dca_ctl_binance_nt",
        _fetch_recent_reconciled_closures=lambda strategy_id: {
            ("AAVE", "long"): {"symbol": "AAVE"},
        },
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )

    bridge.NUIBridgeActor._prune_unmanaged_external_pg_rows(stub)

    update_calls = [call for call in cursor.calls if "update live_trades" in call[0].lower()]
    assert len(update_calls) == 1
    assert update_calls[0][1] == (1,)


def test_bridge_prunes_unproven_managed_rows():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []
            self.rows = [
                (438, "AAVE", 1, "reconciliation_inserted"),
                (439, "AXL", 1, "reconciliation_inserted"),
            ]
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))
            if "update live_trades" in sql.lower():
                self.rowcount = 1
            else:
                self.rowcount = 0

        def fetchall(self):
            return self.rows

    cursor = _Cursor()
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _strategy_id="ns4dca_ctl_binance_nt",
        _fetch_proven_managed_keys=lambda strategy_id: {("AAVE", "long")},
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )

    bridge.NUIBridgeActor._prune_unproven_managed_pg_rows(stub)

    update_calls = [call for call in cursor.calls if "update live_trades" in call[0].lower()]
    assert len(update_calls) == 1
    assert update_calls[0][1] == (439,)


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
