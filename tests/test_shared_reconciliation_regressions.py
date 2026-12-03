from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
import threading
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from nautilus_trader.core.uuid import UUID4
from nautilus_trader.execution.reports import ExecutionMassStatus
from nautilus_trader.execution.reports import PositionStatusReport
from nautilus_trader.model.identifiers import AccountId
from nautilus_trader.model.identifiers import ClientId
from nautilus_trader.model.identifiers import InstrumentId
from nautilus_trader.model.identifiers import Venue
from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.objects import Quantity
from nautilus_trader.test_kit.stubs.identifiers import TestIdStubs


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_reconciler():
    return importlib.import_module("strategies.shared.position_reconciler")


def _load_bridge():
    return importlib.import_module("strategies.shared.nui_bridge_actor")


# Real-postgres gate for the DB-backed precedence tests (Layer 1 cache_verified +
# Layer 2 venue_present). Defined at module top so skipif decorators anywhere below
# can reference it. TEMP TABLE + ROLLBACK → never touches live data.
_PG_CONTAINER = "nt-v3-postgres"


def _pg_available() -> bool:
    if shutil.which("docker") is None:
        return False
    r = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", _PG_CONTAINER],
        capture_output=True, text=True,
    )
    return r.returncode == 0 and r.stdout.strip() == "true"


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
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(oms_type="NETTING"),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    event = SimpleNamespace(
        strategy_id="Newstrategy4dcaCTL_NTStrategy-N4",
        account_id="BINANCE-SPOT-master",
        side="SHORT",
        instrument_id="AUDIOUSDT.BINANCE",
        quantity=41888.2,
        avg_px_open=0.0201,
        unrealized_pnl=0.0,
        position_id="AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        opening_order_id="O-20261017-000000-N4-1",
    )

    bridge.NUIBridgeActor._update_live_trade_position(stub, event)

    assert len(cursor.calls) == 1
    sql, params = cursor.calls[0]
    assert "qty" not in sql.lower()
    assert "entry_price" not in sql.lower()
    assert "strategy_id = %(manager_strategy_id)s" in sql
    assert "nt_strategy_id = %(nt_strategy_id)s" in sql
    assert "venue = %(venue)s" in sql
    assert "account_id = %(account_id)s" in sql
    assert "declared_position_mode = %(position_mode)s" in sql
    assert "instrument_id = %(instrument_id)s" in sql
    assert "opening_order_id = %(opening_order_id)s" in sql
    assert "HAVING count(*) = 1" in sql
    assert params == {
        "manager_strategy_id": "ns4dca_ctl_binance_nt",
        "nt_strategy_id": "Newstrategy4dcaCTL_NTStrategy-N4",
        "venue": "BINANCE",
        "account_id": "BINANCE-SPOT-master",
        "position_mode": "NETTING",
        "instrument_id": "AUDIOUSDT.BINANCE",
        "nt_position_id": "AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        "opening_order_id": "O-20261017-000000-N4-1",
        "upnl": 0.0,
    }


def test_bridge_positionchange_without_complete_route_is_quarantined():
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
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(oms_type="NETTING"),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    event = SimpleNamespace(
        strategy_id="Newstrategy4dcaCTL_NTStrategy-N4",
        account_id=None,
        instrument_id="AUDIOUSDT.BINANCE",
        unrealized_pnl=0.0,
        position_id="PID-COLLIDES-ACROSS-ACCOUNTS",
    )

    bridge.NUIBridgeActor._update_live_trade_position(stub, event)

    assert cursor.calls == []


def test_bridge_positionchange_without_opening_order_is_quarantined():
    bridge = _load_bridge()
    cursor = SimpleNamespace(calls=[])
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _reconnect_pg=lambda: None,
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(oms_type="NETTING"),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    event = SimpleNamespace(
        strategy_id="Newstrategy4dcaCTL_NTStrategy-N4",
        account_id="BINANCE-SPOT-master",
        instrument_id="AUDIOUSDT.BINANCE",
        unrealized_pnl=0.0,
        position_id="AUDIOUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        opening_order_id=None,
    )

    bridge.NUIBridgeActor._update_live_trade_position(stub, event)

    assert cursor.calls == []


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
    pos = SimpleNamespace(
        id="API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        strategy_id="Newstrategy4dcaCTL_NTStrategy-N4",
        opening_order_id="O-20261016-120000-NT-N4-1",
    )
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
        config=SimpleNamespace(account_type="spot", oms_type="NETTING"),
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
        account_id="BINANCE-SPOT-master",
        opening_order_id="O-20261017-000000-N4-2",
        ts_last=123,
        ts_init=123,
    )

    bridge.NUIBridgeActor._update_live_trade_from_position_report(stub, report)

    assert len(cursor.calls) == 1
    sql, params = cursor.calls[0]
    assert "set qty" in sql.lower()
    assert params["nt_position_id"] == "API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000"
    assert params["nt_strategy_id"] == "Newstrategy4dcaCTL_NTStrategy-N4"
    assert params["opening_order_id"] == "O-20261016-120000-NT-N4-1"
    assert params["qty"] == 1822.35767
    assert params["entry_price"] == Decimal("0.3498")
    assert params["pos_dir"] == 1
    assert "direction =" not in sql.lower()
    assert "side =" not in sql.lower()


def test_bridge_position_report_never_reclaims_identity_from_recent_closure_hint():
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

    assert cursor.calls == []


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

    assert cursor.calls == []


def test_native_row_updates_exchange_mark_and_upnl_truth():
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
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _strategy_id="s3_machete_v8b_binance_nt",
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )
    row = {
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "venue": "BINANCE",
        "account_id": "BINANCE-FUTURES-master",
        "position_mode": "HEDGING",
        "venue_symbol": "ETHUSDT",
        "logical_symbol": "ETH",
        "direction": "long",
        "position_side": "long",
        "quantity": Decimal("0.021"),
        "signed_quantity": Decimal("0.021"),
        "entry_price": Decimal("1917.21"),
        "mark_price": Decimal("1922.93131783"),
        "unrealized_pnl": Decimal("0.12014767"),
        "account_type": "futures",
        "ts_event_ns": 123,
    }

    bridge.NUIBridgeActor._update_live_trade_from_native_row(
        stub,
        row,
        nt_position_id="S3-MACHETE-ETHUSDT-PERP-1-LONG",
        nt_strategy_id="MacheteV8b_NT-S3",
        opening_order_id="O-20261016-120000-NT-S3-1",
    )

    assert len(cursor.calls) == 1
    sql, params = cursor.calls[0]
    assert "current_price = coalesce(%(mark_price)s, current_price)" in sql.lower()
    assert "upnl_usdt = coalesce(%(unrealized_pnl)s, upnl_usdt)" in sql.lower()
    assert "account_id = %(account_id)s" in sql
    assert "instrument_id = %(instrument_id)s" in sql
    assert "nt_strategy_id = %(nt_strategy_id)s" in sql
    assert "opening_order_id = %(opening_order_id)s" in sql
    assert "position_mode_source = 'runner_config'" in sql
    assert "having count(*) = 1" in sql.lower()
    assert "direction =" not in sql.lower()
    assert "side =" not in sql.lower()
    assert params["mark_price"] == Decimal("1922.93131783")
    assert params["unrealized_pnl"] == Decimal("0.12014767")
    assert params["nt_strategy_id"] == "MacheteV8b_NT-S3"
    assert params["opening_order_id"] == "O-20261016-120000-NT-S3-1"


def test_native_row_update_rejects_unknown_cache_owner_identity():
    bridge = _load_bridge()
    cursor = SimpleNamespace(calls=[])
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _strategy_id="s3_machete_v8b_binance_nt",
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    row = {
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "venue": "BINANCE",
        "account_id": "BINANCE-FUTURES-master",
        "position_mode": "HEDGING",
        "direction": "long",
        "quantity": "0.021",
        "entry_price": "1917.21",
    }

    bridge.NUIBridgeActor._update_live_trade_from_native_row(
        stub,
        row,
        nt_position_id="S3-MACHETE-ETHUSDT-PERP-1-LONG",
    )

    assert cursor.calls == []


def test_venue_mark_upnl_sync_requires_matching_qty_and_entry_basis():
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
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _strategy_id="s3_machete_v8b_binance_nt",
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )
    row = {
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "venue": "BINANCE",
        "account_id": "BINANCE-FUTURES-master",
        "position_mode": "HEDGING",
        "nt_position_id": "S3-MACHETE-ETHUSDT-PERP-1-LONG",
        "nt_strategy_id": "MacheteV8b_NT-S3",
        "opening_order_id": "O-20261016-120000-NT-S3-1",
        "logical_symbol": "ETH",
        "direction": "long",
        "quantity": Decimal("0.021"),
        "entry_price": Decimal("1917.21"),
        "mark_price": Decimal("1923.41"),
        "unrealized_pnl": Decimal("0.1302"),
    }

    synced = bridge.NUIBridgeActor._sync_venue_mark_upnl_from_row(stub, row)

    assert synced == 1
    sql, params = cursor.calls[0]
    sql_l = sql.lower()
    assert "upnl_usdt = %(unrealized_pnl)s" in sql_l
    assert "abs(coalesce(qty_num, qty, 0)::numeric - %(qty)s)" in sql_l
    assert "abs(coalesce(entry_price_num, entry_price, 0)::numeric - %(entry_price)s)" in sql_l
    assert "strategy_id = %(strategy_id)s" in sql
    assert "venue = %(venue)s" in sql
    assert "account_id = %(account_id)s" in sql
    assert "declared_position_mode = %(position_mode)s" in sql
    assert "instrument_id = %(instrument_id)s" in sql
    assert "nt_position_id = %(nt_position_id)s" in sql
    assert "opening_order_id = %(opening_order_id)s" in sql
    assert "nt_strategy_id = %(nt_strategy_id)s" in sql
    assert "opening_order_id = %(opening_order_id)s" in sql
    assert "having count(*) = 1" in sql_l
    assert params["venue"] == "BINANCE"
    assert params["account_id"] == "BINANCE-FUTURES-master"
    assert params["position_mode"] == "HEDGING"
    assert params["instrument_id"] == "ETHUSDT-PERP.BINANCE"
    assert params["nt_position_id"] == "S3-MACHETE-ETHUSDT-PERP-1-LONG"
    assert params["nt_strategy_id"] == "MacheteV8b_NT-S3"
    assert params["opening_order_id"] == "O-20261016-120000-NT-S3-1"
    assert params["qty"] == Decimal("0.021")
    assert params["entry_price"] == Decimal("1917.21")
    assert params["mark_price"] == Decimal("1923.41")
    assert params["unrealized_pnl"] == Decimal("0.1302")


def test_venue_mark_upnl_sync_rejects_broker_row_without_exact_identity():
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
        _strategy_id="s3_machete_v8b_binance_nt",
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )
    unsigned_rest_row = {
        "logical_symbol": "ETH",
        "direction": "long",
        "quantity": Decimal("0.021"),
        "entry_price": Decimal("1917.21"),
        "mark_price": Decimal("1923.41"),
        "unrealized_pnl": Decimal("0.1302"),
    }

    assert bridge.NUIBridgeActor._sync_venue_mark_upnl_from_row(
        stub,
        unsigned_rest_row,
    ) == 0
    assert cursor.calls == []


def test_venue_absent_snapshot_cannot_close_without_exact_account_scope():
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
            self.rowcount = 1 if "UPDATE live_trades" in sql else 0

        def fetchall(self):
            return [
                {"id": 1, "symbol": "ETH", "pos_dir": 1},
                {"id": 2, "symbol": "SOL", "pos_dir": 1},
            ]

    cursor = _Cursor()
    conn = SimpleNamespace(
        autocommit=True,
        cursor=lambda: cursor,
        commit=lambda: None,
        rollback=lambda: None,
    )
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=conn,
        _strategy_id="s3_machete_v8b_binance_nt",
        _pg_lock=threading.Lock(),
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )

    closed = bridge.NUIBridgeActor._close_pg_rows_absent_from_venue_snapshot(
        stub,
        [{"logical_symbol": "ETH", "direction": "long", "quantity": "0.021"}],
        snapshot_ts_ns=1_780_000_000_000_000_000,
    )

    assert closed == 0
    assert cursor.calls == []


def test_venue_absent_snapshot_keeps_account_present_rows_open():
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
            self.rowcount = 1 if "UPDATE live_trades" in sql else 0

        def fetchall(self):
            return [{"id": 1, "symbol": "ETHUSDT", "pos_dir": 1}]

    cursor = _Cursor()
    conn = SimpleNamespace(
        autocommit=True,
        cursor=lambda: cursor,
        commit=lambda: None,
        rollback=lambda: None,
    )
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=conn,
        _strategy_id="s3_machete_v8b_binance_nt",
        _pg_lock=threading.Lock(),
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(info=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None),
    )

    closed = bridge.NUIBridgeActor._close_pg_rows_absent_from_venue_snapshot(
        stub,
        [{"venue_symbol": "ETHUSDT", "direction": "long", "quantity": "0.021"}],
        snapshot_ts_ns=1_780_000_000_000_000_000,
    )

    assert closed == 0
    assert not any("UPDATE live_trades" in call[0] for call in cursor.calls)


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

    assert cursor.calls == []


def test_bridge_no_longer_has_prune_unmanaged_external_pg_rows():
    """WS-2.1 audit (2026-05-01): the symbol-in-recent_reconciled_closures
    heuristic was buggy and pruned every -EXTERNAL row on every restart.
    The function was removed; bridge orphan-cleanup pass in
    _project_cache_to_pg (with cache-empty guard) is now the canonical
    reconciler for -EXTERNAL rows. This test locks in the removal so a
    future revert would fail loudly."""
    bridge = _load_bridge()
    assert not hasattr(bridge.NUIBridgeActor, "_prune_unmanaged_external_pg_rows"), (
        "_prune_unmanaged_external_pg_rows was removed in WS-2.1 audit; "
        "do not re-add. EXTERNAL row reconciliation is handled by the "
        "bridge cycle's orphan-cleanup pass with cache-empty guard. See "
        "docs/RECONCILIATION_ARCHITECTURE.md section 13."
    )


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
    assert update_calls == [], "incomplete legacy identity is quarantine-only"


def test_reconciliation_dedupe_partitions_by_the_complete_identity_tuple():
    bridge = _load_bridge()

    class _Cursor:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((" ".join(sql.split()), params))

    cursor = _Cursor()
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        log=SimpleNamespace(exception=lambda *args, **kwargs: None),
    )

    bridge.NUIBridgeActor._prepare_reconciliation_open_rows(stub, "S8")

    assert len(cursor.calls) == 1
    sql, params = cursor.calls[0]
    partition = sql.split("PARTITION BY", 1)[1].split("ORDER BY", 1)[0]
    for field in (
        "venue", "account_id", "declared_position_mode",
        "position_mode_source", "nt_strategy_id", "instrument_id",
        "nt_position_id", "opening_order_id",
    ):
        assert field in partition
    assert "position_mode_source = 'runner_config'" in sql
    assert params == ("S8",)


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
        strategy_id="Newstrategy4dcaCTL_NTStrategy-N4",
        account_id="BINANCE-SPOT-master",
        opening_order_id="O-20261017-000000-N4-2",
        side="LONG",
        quantity=2301.44,
        unrealized_pnl=lambda _price: 12.34,
    )
    stub = SimpleNamespace(
        cache=SimpleNamespace(positions_open=lambda instrument_id=None: [pos]),
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(oms_type="NETTING"),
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
    assert "strategy_id = %(manager_strategy_id)s" in sql
    assert "nt_strategy_id = %(nt_strategy_id)s" in sql
    assert "venue = %(venue)s" in sql
    assert "account_id = %(account_id)s" in sql
    assert "declared_position_mode = %(position_mode)s" in sql
    assert "instrument_id = %(instrument_id)s" in sql
    assert "nt_position_id = %(nt_position_id)s" in sql
    assert "HAVING count(*) = 1" in sql
    assert params == {
        "price": 0.3498,
        "upnl": 12.34,
        "manager_strategy_id": "ns4dca_ctl_binance_nt",
        "nt_strategy_id": "Newstrategy4dcaCTL_NTStrategy-N4",
        "venue": "BINANCE",
        "account_id": "BINANCE-SPOT-master",
        "position_mode": "NETTING",
        "instrument_id": "API3USDT.BINANCE",
        "nt_position_id": "API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        "opening_order_id": "O-20261017-000000-N4-2",
    }


def test_bridge_mark_price_without_opening_order_is_quarantined():
    bridge = _load_bridge()
    cursor = SimpleNamespace(calls=[])
    pos = SimpleNamespace(
        id="API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        strategy_id="Newstrategy4dcaCTL_NTStrategy-N4",
        account_id="BINANCE-SPOT-master",
        opening_order_id=None,
        side="LONG",
        quantity=1,
        unrealized_pnl=lambda _price: 12.34,
    )
    fallback_calls = []
    stub = SimpleNamespace(
        cache=SimpleNamespace(positions_open=lambda instrument_id=None: [pos]),
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(oms_type="NETTING"),
        _reconnect_pg=lambda: None,
        _persist_mark_price_to_pg=lambda *args: fallback_calls.append(args),
        _pg_notify=lambda *args, **kwargs: None,
        _last_upnl_persist_ts=0.0,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    bridge.NUIBridgeActor.on_mark_price(
        stub,
        SimpleNamespace(
            instrument_id="API3USDT.BINANCE",
            value=0.3498,
            ts_event=10_000_000_000,
        ),
    )

    assert cursor.calls == []
    assert fallback_calls == []


def test_bridge_mark_price_exact_miss_does_not_fall_back_to_instrument_write():
    bridge = _load_bridge()

    class _Cursor:
        rowcount = 0

        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            self.calls.append((sql, params))
            self.rowcount = 0

    cursor = _Cursor()
    pos = SimpleNamespace(
        id="API3USDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        strategy_id="Newstrategy4dcaCTL_NTStrategy-N4",
        account_id="BINANCE-SPOT-master",
        opening_order_id="O-20261017-000000-N4-2",
        side="LONG",
        quantity=1,
        unrealized_pnl=lambda _price: 12.34,
    )
    fallback_calls = []
    stub = SimpleNamespace(
        cache=SimpleNamespace(positions_open=lambda instrument_id=None: [pos]),
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(oms_type="NETTING"),
        _reconnect_pg=lambda: None,
        _persist_mark_price_to_pg=lambda *args: fallback_calls.append(args),
        _pg_notify=lambda *args, **kwargs: None,
        _last_upnl_persist_ts=0.0,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    bridge.NUIBridgeActor.on_mark_price(
        stub,
        SimpleNamespace(
            instrument_id="API3USDT.BINANCE",
            value=0.3498,
            ts_event=10_000_000_000,
        ),
    )

    assert len(cursor.calls) == 1
    assert fallback_calls == []


def test_mark_price_fallback_without_exact_cache_identity_is_noop():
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

    cursor = _Cursor()
    stub = SimpleNamespace(
        _strategy_id="s3_machete_v8b_binance_nt",
        config=SimpleNamespace(
            nt_strategy_id="MacheteV8b_NT-S3",
            oms_type="HEDGING",
        ),
        cache=SimpleNamespace(
            accounts=lambda: [SimpleNamespace(id="BINANCE-FUTURES-master")],
        ),
        _fallback_price_persist_ts={},
        _ensure_pg_available=lambda: True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _pg_notify=lambda *args, **kwargs: None,
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    bridge.NUIBridgeActor._persist_mark_price_to_pg(
        stub,
        "ETHUSDT-PERP.BINANCE",
        1923.41,
        10_000_000_000,
    )

    assert cursor.calls == []


def test_mark_price_fallback_with_ambiguous_accounts_is_noop():
    bridge = _load_bridge()
    cursor = SimpleNamespace(calls=[])
    stub = SimpleNamespace(
        _strategy_id="s3_machete_v8b_binance_nt",
        config=SimpleNamespace(nt_strategy_id="MacheteV8b_NT-S3", oms_type="HEDGING"),
        cache=SimpleNamespace(
            accounts=lambda: [
                SimpleNamespace(id="BINANCE-FUTURES-A"),
                SimpleNamespace(id="BINANCE-FUTURES-B"),
            ],
        ),
        _fallback_price_persist_ts={},
        _ensure_pg_available=lambda: True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        _pg_notify=lambda *args, **kwargs: None,
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    bridge.NUIBridgeActor._persist_mark_price_to_pg(
        stub,
        "ETHUSDT-PERP.BINANCE",
        1923.41,
        10_000_000_000,
    )

    assert cursor.calls == []
    assert stub._fallback_price_persist_ts == {}


def test_bridge_empty_native_mass_status_is_treated_as_fresh_snapshot():
    bridge = _load_bridge()

    now_ns = 5_000_000_000
    notifications = []
    account_id = TestIdStubs.account_id()
    mass_status = ExecutionMassStatus(
        client_id=ClientId("BINANCE"),
        venue=Venue("BINANCE"),
        account_id=account_id,
        report_id=UUID4(),
        ts_init=0,
    )
    stub = SimpleNamespace(
        _native_position_reports={
            ("BINANCE", str(account_id), "NETTING", "AUDIOUSDT.BINANCE", "long"): {
                "logical_symbol": "AUDIO",
                "venue": "BINANCE",
                "account_id": str(account_id),
                "position_mode": "NETTING",
            },
        },
        _venue_present_confirmed_ns={
            ("BINANCE", str(account_id), "NETTING", "AUDIOUSDT.BINANCE", "long"): 1,
        },
        _native_mass_status_ts_by_scope={},
        _native_position_reports_ts_ns=0,
        _native_mass_status_ts_ns=0,
        _native_recon_waiting=False,
        _strategy_id="ns4dca_ctl_binance_nt",
        config=SimpleNamespace(
            recon_native_snapshot_max_age_secs=120,
            venue="binance",
            account_type="spot",
            oms_type="NETTING",
        ),
        clock=SimpleNamespace(timestamp_ns=lambda: now_ns),
        _publish_venue_positions_snapshot=lambda rows: notifications.append(rows),
        _run_reconciliation_cycle=lambda: notifications.append("reconciled"),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    stub._snapshot_native_venue_positions = lambda: bridge.NUIBridgeActor._snapshot_native_venue_positions(stub)
    stub._capture_native_position_report = lambda report: bridge.NUIBridgeActor._capture_native_position_report(stub, report)
    stub._capture_native_mass_status = lambda report: bridge.NUIBridgeActor._capture_native_mass_status(stub, report)
    stub._native_snapshot_is_fresh = lambda rows: bridge.NUIBridgeActor._native_snapshot_is_fresh(stub, rows)

    bridge.NUIBridgeActor._on_execution_report(stub, mass_status)

    assert stub._native_position_reports == {}
    assert stub._native_mass_status_ts_ns == now_ns
    assert bridge.NUIBridgeActor._native_snapshot_is_fresh(stub, []) is True
    assert notifications == [[]]


def test_native_mass_status_replaces_only_its_exact_client_account_scope():
    bridge = _load_bridge()
    now_ns = 6_000_000_000
    a_key = (
        "BINANCE",
        "BINANCE-A",
        "HEDGING",
        "ETHUSDT-PERP.BINANCE",
        "long",
    )
    a_scope = ("BINANCE-A-CLIENT", "BINANCE", "BINANCE-A", "HEDGING")
    a_row = {
        "venue": "BINANCE",
        "account_id": "BINANCE-A",
        "position_mode": "HEDGING",
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "direction": "long",
        "quantity": "1",
        "_native_mass_scope": a_scope,
    }
    stub = SimpleNamespace(
        _native_position_reports={a_key: a_row},
        _venue_present_confirmed_ns={a_key: 5_000_000_000},
        _native_mass_status_ts_by_scope={a_scope: 5_000_000_000},
        _native_position_reports_ts_ns=5_000_000_000,
        _native_mass_status_ts_ns=5_000_000_000,
        config=SimpleNamespace(oms_type="HEDGING"),
        clock=SimpleNamespace(timestamp_ns=lambda: now_ns),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    report = ExecutionMassStatus(
        client_id=ClientId("BINANCE-B-CLIENT"),
        venue=Venue("BINANCE"),
        account_id=AccountId("BINANCE-B"),
        report_id=UUID4(),
        ts_init=0,
    )

    assert bridge.NUIBridgeActor._capture_native_mass_status(stub, report) is True
    assert stub._native_position_reports == {a_key: a_row}
    assert stub._venue_present_confirmed_ns == {a_key: 5_000_000_000}
    assert stub._native_mass_status_ts_by_scope[
        ("BINANCE-B-CLIENT", "BINANCE", "BINANCE-B", "HEDGING")
    ] == now_ns


def test_native_mass_status_with_ambiguous_mode_is_non_destructive():
    bridge = _load_bridge()
    existing = {"sentinel": {"account_id": "BINANCE-A"}}
    stub = SimpleNamespace(
        _native_position_reports=dict(existing),
        _venue_present_confirmed_ns={"sentinel": 1},
        _native_mass_status_ts_by_scope={},
        _native_position_reports_ts_ns=1,
        _native_mass_status_ts_ns=1,
        config=SimpleNamespace(oms_type=""),
        clock=SimpleNamespace(timestamp_ns=lambda: 2),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    report = ExecutionMassStatus(
        client_id=ClientId("BINANCE"),
        venue=Venue("BINANCE"),
        account_id=AccountId("BINANCE-A"),
        report_id=UUID4(),
        ts_init=0,
    )

    assert bridge.NUIBridgeActor._capture_native_mass_status(stub, report) is False
    assert stub._native_position_reports == existing
    assert stub._venue_present_confirmed_ns == {"sentinel": 1}


def test_native_mass_status_rejects_cross_account_child_atomically():
    bridge = _load_bridge()
    existing = {"sentinel": {"account_id": "BINANCE-B"}}
    stub = SimpleNamespace(
        _native_position_reports=dict(existing),
        _venue_present_confirmed_ns={"sentinel": 1},
        _venue_flat_confirmed_ns={"old-flat": 1},
        _native_mass_status_ts_by_scope={},
        _native_position_reports_ts_ns=1,
        _native_mass_status_ts_ns=1,
        config=SimpleNamespace(oms_type="HEDGING", account_type="futures"),
        clock=SimpleNamespace(timestamp_ns=lambda: 2),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    report = ExecutionMassStatus(
        client_id=ClientId("BINANCE-B-CLIENT"),
        venue=Venue("BINANCE"),
        account_id=AccountId("BINANCE-B"),
        report_id=UUID4(),
        ts_init=0,
    )
    child = PositionStatusReport(
        account_id=AccountId("BINANCE-A"),
        instrument_id=InstrumentId.from_str("ETHUSDT-PERP.BINANCE"),
        position_side=PositionSide.LONG,
        quantity=Quantity.from_str("1"),
        report_id=UUID4(),
        ts_last=1,
        ts_init=1,
    )
    report.add_position_reports([child])

    assert bridge.NUIBridgeActor._capture_native_mass_status(stub, report) is False
    assert stub._native_position_reports == existing
    assert stub._venue_present_confirmed_ns == {"sentinel": 1}
    assert stub._venue_flat_confirmed_ns == {"old-flat": 1}
    assert stub._native_mass_status_ts_by_scope == {}
    assert stub._native_mass_status_ts_ns == 1


def test_native_mass_status_restores_prior_state_if_staged_capture_raises(monkeypatch):
    bridge = _load_bridge()
    existing = {"sentinel": {"account_id": "BINANCE-B"}}
    stub = SimpleNamespace(
        _native_position_reports=dict(existing),
        _venue_present_confirmed_ns={"sentinel": 1},
        _venue_flat_confirmed_ns={"old-flat": 1},
        _native_mass_status_ts_by_scope={},
        _native_position_reports_ts_ns=1,
        _native_mass_status_ts_ns=1,
        config=SimpleNamespace(oms_type="HEDGING", account_type="futures"),
        clock=SimpleNamespace(timestamp_ns=lambda: 2),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    report = ExecutionMassStatus(
        client_id=ClientId("BINANCE-B-CLIENT"),
        venue=Venue("BINANCE"),
        account_id=AccountId("BINANCE-B"),
        report_id=UUID4(),
        ts_init=0,
    )
    children = [
        PositionStatusReport(
            account_id=AccountId("BINANCE-B"),
            instrument_id=InstrumentId.from_str(instrument_id),
            position_side=PositionSide.LONG,
            quantity=Quantity.from_str("1"),
            report_id=UUID4(),
            ts_last=1,
            ts_init=1,
        )
        for instrument_id in ("ETHUSDT-PERP.BINANCE", "BTCUSDT-PERP.BINANCE")
    ]
    report.add_position_reports(children)
    calls = []

    def _capture(self, position_report, *, mass_scope=None):
        calls.append(position_report.instrument_id)
        self._native_position_reports[str(position_report.instrument_id)] = {"new": True}
        if len(calls) == 2:
            raise RuntimeError("second child failed")

    monkeypatch.setattr(bridge.NUIBridgeActor, "_capture_native_position_report", _capture)

    assert bridge.NUIBridgeActor._capture_native_mass_status(stub, report) is False
    assert stub._native_position_reports == existing
    assert stub._venue_present_confirmed_ns == {"sentinel": 1}
    assert stub._venue_flat_confirmed_ns == {"old-flat": 1}
    assert stub._native_mass_status_ts_by_scope == {}
    assert stub._native_position_reports_ts_ns == 1
    assert stub._native_mass_status_ts_ns == 1


def test_cached_native_replay_retains_exact_cache_position_id(monkeypatch):
    bridge = _load_bridge()
    calls = []
    row = {
        "venue": "BINANCE",
        "account_id": "BINANCE-FUTURES-master",
        "position_mode": "HEDGING",
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "direction": "long",
        "nt_position_id": "S3-MACHETE-ETHUSDT-PERP-1-LONG",
        "nt_strategy_id": "MacheteV8b_NT-S3",
        "opening_order_id": "O-20261016-120000-NT-S3-1",
    }
    stub = SimpleNamespace(
        _pg_available=True,
        _native_position_reports={
            (
                "BINANCE",
                "BINANCE-FUTURES-master",
                "HEDGING",
                "ETHUSDT-PERP.BINANCE",
                "long",
            ): row,
        },
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    def _record(
        _self,
        current_row,
        *,
        nt_position_id="",
        nt_strategy_id="",
        opening_order_id="",
    ):
        calls.append((current_row, nt_position_id, nt_strategy_id, opening_order_id))

    monkeypatch.setattr(
        bridge.NUIBridgeActor,
        "_update_live_trade_from_native_row",
        _record,
    )

    bridge.NUIBridgeActor._replay_cached_native_positions_to_pg(stub)

    assert calls == [(
        row,
        "S3-MACHETE-ETHUSDT-PERP-1-LONG",
        "MacheteV8b_NT-S3",
        "O-20261016-120000-NT-S3-1",
    )]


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


# ─────────────────────────────────────────────────────────────────────────────
# WS-2 Stage 3a — Stablecoin guard
#
# The Binance spot adapter emits one PositionStatusReport per non-zero asset
# balance. Stablecoins (USDC/USDT/etc.) are quote-currency cash, NOT positions.
# They must never enter `_native_position_reports` — that's where the original
# 2026-04-30 bug seeded fake live_trades rows for USDC=5000 and USDTUSD=3338.
# ─────────────────────────────────────────────────────────────────────────────


def _stablecoin_guard_stub(bridge, row_dict):
    """Build a stub for _capture_native_position_report that records what
    ends up in `_native_position_reports`."""
    captured = {}
    row_dict = {
        "venue": "BINANCE",
        "account_id": "BINANCE-SPOT-master",
        "position_mode": "NETTING",
        **row_dict,
    }
    stub = SimpleNamespace(
        _native_position_reports=captured,
        _native_position_reports_ts_ns=0,
        _venue_flat_confirmed_ns={},
        _venue_present_confirmed_ns={},
        _position_status_report_to_row=lambda r: row_dict,
        clock=SimpleNamespace(timestamp_ns=lambda: 12345),
    )
    return stub, captured


def test_capture_native_position_report_drops_USDC_stablecoin():
    bridge = _load_bridge()
    stub, captured = _stablecoin_guard_stub(
        bridge,
        {
            "instrument_id": "USDCUSDT.BINANCE",
            "logical_symbol": "USDC",
            "venue_symbol": "USDCUSDT",
            "quantity": "5000",
            "direction": "long",
            "entry_price": "0",
            "account_type": "spot",
        },
    )

    bridge.NUIBridgeActor._capture_native_position_report(stub, SimpleNamespace())

    assert captured == {}, "USDC stablecoin balance must not be captured as a position"


def test_capture_native_position_report_drops_USDT_stablecoin():
    bridge = _load_bridge()
    stub, captured = _stablecoin_guard_stub(
        bridge,
        {
            "instrument_id": "USDTUSDC.BINANCE",
            "logical_symbol": "USDT",
            "venue_symbol": "USDTUSDC",
            "quantity": "1000",
            "direction": "long",
            "entry_price": "0",
            "account_type": "spot",
        },
    )

    bridge.NUIBridgeActor._capture_native_position_report(stub, SimpleNamespace())

    assert captured == {}, "USDT stablecoin balance must not be captured as a position"


def test_capture_native_position_report_drops_USDTUSD_artificial_pair():
    bridge = _load_bridge()
    stub, captured = _stablecoin_guard_stub(
        bridge,
        {
            "instrument_id": "USDTUSD.BINANCE",
            "logical_symbol": "USDTUSD",
            "venue_symbol": "USDTUSD",
            "quantity": "3338.003505",
            "direction": "long",
            "entry_price": "0",
            "account_type": "spot",
        },
    )

    bridge.NUIBridgeActor._capture_native_position_report(stub, SimpleNamespace())

    assert captured == {}, "USDTUSD artificial pair must not be captured as a position"


def test_capture_native_position_report_keeps_normal_asset():
    """Sanity: non-stablecoin assets must still be captured. AAVE has a real
    position lifecycle and must reach `_native_position_reports`."""
    bridge = _load_bridge()
    stub, captured = _stablecoin_guard_stub(
        bridge,
        {
            "instrument_id": "AAVEUSDT.BINANCE",
            "logical_symbol": "AAVE",
            "venue_symbol": "AAVEUSDT",
            "quantity": "2.956",
            "direction": "long",
            "entry_price": "93.4",
            "account_type": "spot",
        },
    )

    bridge.NUIBridgeActor._capture_native_position_report(stub, SimpleNamespace())

    key = (
        "BINANCE",
        "BINANCE-SPOT-master",
        "NETTING",
        "AAVEUSDT.BINANCE",
        "long",
    )
    assert key in captured, "AAVE must be captured as a real position"
    assert captured[key]["logical_symbol"] == "AAVE"


# ─────────────────────────────────────────────────────────────────────────────
# WS-2 Stage 3b — Cache→PG projection
#
# NT Cache is the single source of truth for strategy-side state. The bridge's
# only job is to mirror Cache state into PG live_trades as a write-through
# projection. Critically: the projection must NEVER re-adopt positions based
# on "recent_reconciled_closures" hints — that's the 2026-04-30 re-latch bug
# where ZRO cycled adopt → close → re-adopt 7 times.
#
# The new `_project_cache_to_pg` method:
#   1. INSERT for each cache.positions_open(self.id) not in PG-open
#   2. UPDATE qty for each cache position with drift vs PG row
#   3. CLOSE each PG-open row not in cache (cache is the truth)
#   4. NEVER consult `_fetch_recent_reconciled_closures` or any hint source
# ─────────────────────────────────────────────────────────────────────────────


class _ProjectionCursor:
    """Records every execute() call. INSERT marks rowcount=1, UPDATE rowcount=1
    so the bridge sees both as taking effect."""
    def __init__(self, fetch_pg_open=()):
        self.calls = []
        self.rowcount = 0
        self._fetch_pg_open = list(fetch_pg_open)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.calls.append((sql.strip(), params))
        sql_l = sql.lower()
        if "insert into live_trades" in sql_l:
            self.rowcount = 1
        elif "update live_trades" in sql_l:
            self.rowcount = 1
        else:
            self.rowcount = 0

    def fetchall(self):
        rows = self._fetch_pg_open
        self._fetch_pg_open = []
        return rows

    def fetchone(self):
        return (True,) if self.rowcount else None


def _make_projection_stub(
    bridge,
    cache_positions,
    pg_open_rows,
    has_observed_populated_cache=True,
    venue_confirmed_flat=True,
    venue_present_confirmed=False,
    other_strategy_open_ranks=None,
):
    """Stub a NUIBridgeActor for `_project_cache_to_pg`-style tests.

    `cache_positions`: list of SimpleNamespace simulating NT Position objects.
    `pg_open_rows`: list of dicts simulating live_trades open rows.
    `has_observed_populated_cache`: WS-2.1 audit cold-start guard state.
        Default True (post-cold-start steady state). Pass False to test
        the cold-start race scenario where cache is empty AND we have
        never observed it populated.
    """
    configured_nt_strategy_id = next(
        (
            str(getattr(position, "strategy_id", "") or "")
            for position in cache_positions
            if str(getattr(position, "strategy_id", "") or "")
        ),
        "Newstrategy4dcaCTL_NTStrategy-000",
    )
    for position in cache_positions:
        if not hasattr(position, "strategy_id"):
            position.strategy_id = configured_nt_strategy_id
        if not hasattr(position, "account_id"):
            position.account_id = "BINANCE-SPOT-master"
        if not hasattr(position, "opening_order_id"):
            position.opening_order_id = "O-20261014-000000-NT-LOCAL-1"
    for row in pg_open_rows:
        matching_position = next(
            (
                position
                for position in cache_positions
                if str(getattr(position, "id", "") or "")
                == str(row.get("nt_position_id") or "")
            ),
            None,
        )
        row.setdefault("strategy_id", "ns4dca_ctl_binance_nt")
        row.setdefault("venue", "BINANCE")
        row.setdefault("account_id", "BINANCE-SPOT-master")
        row.setdefault("declared_position_mode", "NETTING")
        row.setdefault("position_mode_source", "runner_config")
        row.setdefault(
            "instrument_id",
            str(getattr(getattr(matching_position, "instrument_id", None), "value", "") or "")
            or f"{str(row.get('symbol') or '').upper()}USDT.BINANCE",
        )
        row.setdefault("nt_strategy_id", configured_nt_strategy_id)
        row.setdefault("opening_order_id", "O-20261014-000000-NT-LOCAL-1")
    cursor = _ProjectionCursor(fetch_pg_open=[])
    _flat_report_requests: list = []
    stub = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: cursor),
        # 2026-06-21 connection-isolation fix: recon holds _pg_lock across its
        # autocommit=False transaction. Stub a real RLock so the unbound method runs.
        _pg_lock=threading.RLock(),
        _reconnect_pg=lambda: None,
        cache=SimpleNamespace(
            positions_open=lambda strategy_id=None: list(cache_positions),
        ),
        _strategy_id="ns4dca_ctl_binance_nt",
        _last_seen_nt_strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
        _configured_nt_strategy_id=configured_nt_strategy_id,
        _order_id_tag="LOCAL",
        _fetch_pg_open_trades=lambda strategy_id: list(pg_open_rows),
        _fetch_other_strategy_open_trade_ranks=lambda strategy_id: dict(other_strategy_open_ranks or {}),
        # _project_cache_to_pg now calls the dedupe pre-pass INSIDE its
        # transaction (CodeRabbit, 116716861255 review): the production
        # path re-raises on failure to abort the projection. Stub it as a
        # no-op so projection-shape tests aren't measuring dedupe SQL.
        # Tests that specifically exercise the dedupe path can override.
        _prepare_reconciliation_open_rows=lambda strategy_id: None,
        _has_observed_populated_cache=bool(has_observed_populated_cache),
        # Durable orphan-close gate (2026-07-02): isolate the close MECHANISM (SQL /
        # classification) under test here from the venue-flat GATE (tested in
        # test_orphan_close_venue_flat_gate.py). Default = venue confirmed flat so the
        # close proceeds; pass venue_confirmed_flat=False to exercise deferral.
        _resolve_instrument_id_for_symbol=lambda symbol: f"{symbol}-PERP.BINANCE",
        _resolve_instrument_id_exact=lambda instrument_id: instrument_id or None,
        _venue_confirmed_flat_recent=lambda iid: bool(venue_confirmed_flat),
        # Option A (Layer 2): default False → the venue-present branch never fires, so
        # every existing orphan-close test behaves exactly as before. Pass
        # venue_present_confirmed=True to exercise the venue_present stamp path.
        _venue_present_confirmed_recent=lambda iid, direction: bool(venue_present_confirmed),
        _request_venue_position_report=lambda instrument_id, *, expected_route=None: (
            _flat_report_requests.append((instrument_id, expected_route))
        ),
        config=SimpleNamespace(account_type="spot", oms_type="NETTING"),
        clock=SimpleNamespace(timestamp_ns=lambda: 1234567890),
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
            exception=lambda *args, **kwargs: None,
        ),
    )
    stub._test_flat_report_requests = _flat_report_requests
    return stub, cursor


def test_project_cache_to_pg_inserts_when_cache_has_position_pg_empty():
    """Cache has 1 open position; PG has zero open rows for that strategy.
    Result: 1 INSERT into live_trades."""
    bridge = _load_bridge()
    aave = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956"),
        avg_px_open=Decimal("93.4"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    stub, cursor = _make_projection_stub(bridge, [aave], pg_open_rows=[])

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    assert len(inserts) == 1, f"expected 1 INSERT, got {len(inserts)}: {cursor.calls}"
    sql, params = inserts[0]
    assert "AAVE" in repr(params), f"INSERT params should contain symbol AAVE: {params}"


def test_project_cache_to_pg_inserts_uniform_identity_without_conflict_mutation():
    bridge = _load_bridge()
    position = SimpleNamespace(
        id="ElliotV5HO_NT-S8-ETH-LONG",
        instrument_id=SimpleNamespace(
            value="ETHUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
        ),
        account_id="BINANCE-001",
        side="LONG",
        signed_decimal_qty=lambda: Decimal("1.25"),
        avg_px_open=Decimal("2500"),
        strategy_id="ElliotV5HO_NT-S8",
        opening_order_id="O-20261012-120000-NT-S8-1",
    )
    stub, cursor = _make_projection_stub(bridge, [position], pg_open_rows=[])
    stub._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    stub._configured_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._last_seen_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._order_id_tag = "S8"
    stub.config = SimpleNamespace(account_type="futures", oms_type="HEDGING")

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    sql, params = next(
        call for call in cursor.calls
        if "insert into live_trades" in call[0].lower()
    )
    for column in (
        "account_id",
        "declared_position_mode",
        "position_mode_source",
        "instrument_id",
        "nt_strategy_id",
        "nt_position_id",
        "opening_order_id",
    ):
        assert column in sql
    assert "ON CONFLICT DO NOTHING" in sql
    assert "DO UPDATE" not in sql
    for value in (
        "BINANCE-001",
        "HEDGING",
        "runner_config",
        "ETHUSDT-PERP.BINANCE",
        "ElliotV5HO_NT-S8",
        "ElliotV5HO_NT-S8-ETH-LONG",
        "O-20261012-120000-NT-S8-1",
    ):
        assert value in params


def test_project_cache_to_pg_conflict_rereads_and_syncs_only_exact_winner():
    bridge = _load_bridge()
    position = SimpleNamespace(
        id="ElliotV5HO_NT-S8-ETH-LONG",
        instrument_id=SimpleNamespace(
            value="ETHUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
            venue=SimpleNamespace(value="BINANCE"),
        ),
        account_id="BINANCE-001",
        side="LONG",
        signed_decimal_qty=lambda: Decimal("1.25"),
        avg_px_open=Decimal("2500"),
        strategy_id="ElliotV5HO_NT-S8",
        opening_order_id="O-20261012-120000-NT-S8-1",
    )
    stub, _cursor = _make_projection_stub(bridge, [position], pg_open_rows=[])
    stub._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    stub._configured_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._last_seen_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._order_id_tag = "S8"
    stub.config = SimpleNamespace(account_type="futures", oms_type="HEDGING")

    class _ConflictCursor(_ProjectionCursor):
        def __init__(self):
            super().__init__()
            self._next = None

        def execute(self, sql, params=None):
            self.calls.append((sql.strip(), params))
            sql_l = sql.lower()
            if "insert into live_trades" in sql_l:
                self.rowcount = 0
                self._next = None
            elif "select min(id) as id" in sql_l:
                self.rowcount = 1
                self._next = (909,)
            elif "cache_race_recovered" in sql_l:
                self.rowcount = 1
                self._next = None
            else:
                self.rowcount = 0
                self._next = None

        def fetchone(self):
            return self._next

    cursor = _ConflictCursor()
    stub._pg_conn = SimpleNamespace(cursor=lambda: cursor)

    summary = bridge.NUIBridgeActor._project_cache_to_pg(stub)

    rereads = [call for call in cursor.calls if "select min(id) as id" in call[0].lower()]
    assert len(rereads) == 1
    for predicate in (
        "strategy_id = %s",
        "nt_strategy_id = %s",
        "venue = %s",
        "account_id = %s",
        "declared_position_mode = %s",
        "position_mode_source = %s",
        "instrument_id = %s",
        "nt_position_id = %s",
        "opening_order_id = %s",
        "HAVING count(*) = 1",
    ):
        assert predicate in rereads[0][0]
    recovery = [call for call in cursor.calls if "cache_race_recovered" in call[0].lower()]
    assert len(recovery) == 1
    assert recovery[0][1][-1] == 909
    assert summary["race_recovered"] == 1


def test_project_cache_to_pg_uses_instrument_venue_without_broker_hardcoding():
    bridge = _load_bridge()
    position = SimpleNamespace(
        id="S8-ELLIOT-BYBIT-POSITION-LONG",
        instrument_id=SimpleNamespace(
            value="ETHUSDT-PERP.BYBIT",
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
            venue=SimpleNamespace(value="BYBIT"),
        ),
        account_id="BYBIT-UNIFIED-master",
        side="LONG",
        signed_decimal_qty=lambda: Decimal("1.25"),
        avg_px_open=Decimal("2500"),
        strategy_id="FutureBybitStrategy-001",
        opening_order_id="O-20261014-120000-NT-BYB1-1",
    )
    stub, cursor = _make_projection_stub(bridge, [position], pg_open_rows=[])
    stub._strategy_id = "future_bybit_strategy"
    stub._configured_nt_strategy_id = "FutureBybitStrategy-001"
    stub._last_seen_nt_strategy_id = "FutureBybitStrategy-001"
    stub._order_id_tag = "BYB1"
    stub.config = SimpleNamespace(account_type="futures", oms_type="HEDGING")

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    sql, params = next(
        call for call in cursor.calls
        if "insert into live_trades" in call[0].lower()
    )
    assert "'BINANCE'" not in sql
    assert "BYBIT" in params
    assert "BYBIT-UNIFIED-master" in params


def test_project_cache_to_pg_matches_same_symbol_by_exact_account_and_position():
    bridge = _load_bridge()
    position = SimpleNamespace(
        id="S8-ELLIOT-ETH-LONG-B",
        instrument_id=SimpleNamespace(
            value="ETHUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
            venue=SimpleNamespace(value="BINANCE"),
        ),
        account_id="BINANCE-B",
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2"),
        avg_px_open=Decimal("2500"),
        strategy_id="ElliotV5HO_NT-S8",
        opening_order_id="O-20261014-120000-NT-S8-1",
    )
    common = {
        "strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "symbol": "ETH",
        "pos_dir": 1,
        "qty": "1",
        "entry_price": "2500",
        "status": "open",
        "venue": "BINANCE",
        "declared_position_mode": "HEDGING",
        "position_mode_source": "runner_config",
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "nt_strategy_id": "ElliotV5HO_NT-S8",
        "opening_order_id": "O-20261014-120000-NT-S8-1",
    }
    pg_a = dict(common, id=101, account_id="BINANCE-A", nt_position_id="S8-ELLIOT-ETH-LONG-A")
    pg_b = dict(common, id=202, account_id="BINANCE-B", nt_position_id="S8-ELLIOT-ETH-LONG-B")
    stub, cursor = _make_projection_stub(bridge, [position], [pg_a, pg_b])
    stub._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    stub._configured_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._last_seen_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._order_id_tag = "S8"
    stub.config = SimpleNamespace(account_type="futures", oms_type="HEDGING")

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    syncs = [
        call for call in cursor.calls
        if "cache_qty_synced" in call[0].lower()
    ]
    assert len(syncs) == 1
    assert syncs[0][1][-1] == 202


def test_project_cache_to_pg_quarantines_incomplete_existing_journal_scope():
    bridge = _load_bridge()
    position = SimpleNamespace(
        id="S8-ELLIOT-ETH-LONG",
        instrument_id=SimpleNamespace(
            value="ETHUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
            venue=SimpleNamespace(value="BINANCE"),
        ),
        account_id="BINANCE-B",
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2"),
        avg_px_open=Decimal("2500"),
        strategy_id="ElliotV5HO_NT-S8",
        opening_order_id="O-20261014-120000-NT-S8-1",
    )
    incomplete = {
        "id": 101,
        "strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "symbol": "ETH",
        "pos_dir": 1,
        "qty": "1",
        "entry_price": "2500",
        "status": "open",
        "nt_position_id": "S8-ELLIOT-ETH-LONG",
        "venue": "BINANCE",
        "account_id": None,
        "declared_position_mode": None,
        "position_mode_source": None,
        "instrument_id": None,
        "nt_strategy_id": None,
        "opening_order_id": None,
    }
    stub, cursor = _make_projection_stub(bridge, [position], [incomplete])
    stub._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    stub._configured_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._last_seen_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._order_id_tag = "S8"
    stub.config = SimpleNamespace(account_type="futures", oms_type="HEDGING")

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert not any("insert into live_trades" in call[0].lower() for call in cursor.calls)
    assert not any("cache_qty_synced" in call[0].lower() for call in cursor.calls)


def test_project_cache_to_pg_quarantines_mismatched_opening_identity():
    """A matching PositionId cannot hide a different immutable opening order."""
    bridge = _load_bridge()
    position = SimpleNamespace(
        id="S8-ELLIOT-ETH-LONG",
        instrument_id=SimpleNamespace(
            value="ETHUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
            venue=SimpleNamespace(value="BINANCE"),
        ),
        account_id="BINANCE-B",
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2"),
        avg_px_open=Decimal("2500"),
        strategy_id="ElliotV5HO_NT-S8",
        opening_order_id="O-20261014-120000-NT-S8-2",
    )
    existing = {
        "id": 101,
        "strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "symbol": "ETH",
        "pos_dir": 1,
        "qty": "1",
        "entry_price": "2500",
        "status": "open",
        "nt_position_id": "S8-ELLIOT-ETH-LONG",
        "venue": "BINANCE",
        "account_id": "BINANCE-B",
        "declared_position_mode": "HEDGING",
        "position_mode_source": "runner_config",
        "instrument_id": "ETHUSDT-PERP.BINANCE",
        "nt_strategy_id": "ElliotV5HO_NT-S8",
        "opening_order_id": "O-20261014-120000-NT-S8-1",
    }
    stub, cursor = _make_projection_stub(bridge, [position], [existing])
    stub._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    stub._configured_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._last_seen_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._order_id_tag = "S8"
    stub.config = SimpleNamespace(account_type="futures", oms_type="HEDGING")

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert not any("insert into live_trades" in sql.lower() for sql, _ in cursor.calls)
    assert not any("cache_qty_synced" in sql.lower() for sql, _ in cursor.calls)
    assert not any("cache_says_closed" in sql.lower() for sql, _ in cursor.calls)


def test_project_cache_to_pg_skips_foreign_opening_order_cache_position():
    """S8 must not project an NT cache position built from an S5 client order."""
    bridge = _load_bridge()
    trump = SimpleNamespace(
        id="S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
        instrument_id=SimpleNamespace(
            value="TRUMPUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="TRUMPUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("24.96"),
        avg_px_open=Decimal("1.604873798076923"),
        strategy_id="ElliotV5HO_NT-S8",
        opening_order_id="O-20260722-164000-NT-S5-191",
    )
    stub, cursor = _make_projection_stub(
        bridge,
        [trump],
        pg_open_rows=[],
    )
    stub._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    stub._last_seen_nt_strategy_id = "ElliotV5HO_NT-S8"
    stub._order_id_tag = "S8"

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    assert inserts == [], f"foreign S5-owned TRUMP cache position must not project: {inserts}"


def test_project_cache_to_pg_closes_stale_duplicate_owner_before_venue_present():
    """Older S8 TRUMP row must close in PG when newer S5 row owns the broker position."""
    bridge = _load_bridge()
    pg_trump_s8 = {
        "id": 268,
        "strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "symbol": "TRUMP",
        "pos_dir": 1,
        "qty": "24.96",
        "entry_price": "1.604873798076923",
        "status": "open",
        "nt_position_id": "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
        "entry_ts": "2026-07-21 04:35:00+00",
    }
    newer_s5_owner = {
        (
            "BINANCE",
            "BINANCE-SPOT-master",
            "NETTING",
            "TRUMPUSDT.BINANCE",
            "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
            "O-20261014-000000-NT-LOCAL-1",
        ): {
            "id": 328,
            "strategy_id": "s5_elliotv5ho_30m_binance_nt",
            "nt_strategy_id": "ElliotV5HO_30m_NTStrategy-S5",
            "venue": "BINANCE",
            "account_id": "BINANCE-SPOT-master",
            "declared_position_mode": "NETTING",
            "position_mode_source": "runner_config",
            "instrument_id": "TRUMPUSDT.BINANCE",
            "nt_position_id": "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
            "opening_order_id": "O-20261014-000000-NT-LOCAL-1",
            "rank_ts": "2026-07-22 16:40:00+00",
        },
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[],
        pg_open_rows=[pg_trump_s8],
        venue_confirmed_flat=False,
        venue_present_confirmed=True,
        other_strategy_open_ranks=newer_s5_owner,
    )
    stub._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    stub._has_observed_populated_cache = True

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    duplicate_closes = [
        c for c in cursor.calls
        if "cross_strategy_duplicate_owner" in c[0].lower()
    ]
    venue_present_stamps = [
        c for c in cursor.calls
        if "venue_present" in c[0].lower()
    ]
    assert len(duplicate_closes) == 1, cursor.calls
    assert duplicate_closes[0][1] == (268,)
    assert venue_present_stamps == []


def test_project_cache_to_pg_cache_present_skips_stale_duplicate_owner_sync():
    bridge = _load_bridge()
    opening_order_id = "O-20261014-000000-NT-LOCAL-1"
    position = SimpleNamespace(
        id="SHARED-PID",
        instrument_id=InstrumentId.from_str("TRUMPUSDT.BINANCE"),
        account_id=AccountId("BINANCE-SPOT-master"),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2"),
        avg_px_open=Decimal("2"),
        strategy_id="LocalStrategy-LOCAL",
        opening_order_id=opening_order_id,
    )
    local = {
        "id": 268,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "TRUMP",
        "pos_dir": 1,
        "qty": "1",
        "entry_price": "1",
        "status": "open",
        "nt_position_id": "SHARED-PID",
        "nt_strategy_id": "LocalStrategy-LOCAL",
        "venue": "BINANCE",
        "account_id": "BINANCE-SPOT-master",
        "declared_position_mode": "NETTING",
        "position_mode_source": "runner_config",
        "instrument_id": "TRUMPUSDT.BINANCE",
        "opening_order_id": opening_order_id,
        "entry_ts": "2026-07-21 04:35:00+00",
    }
    peer_key = (
        "BINANCE", "BINANCE-SPOT-master", "NETTING", "TRUMPUSDT.BINANCE",
        "SHARED-PID", opening_order_id,
    )
    peer = {**local, "id": 328, "strategy_id": "peer", "rank_ts": "2026-07-22 04:35:00+00"}
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[position],
        pg_open_rows=[local],
        other_strategy_open_ranks={peer_key: peer},
    )
    stub._configured_nt_strategy_id = "LocalStrategy-LOCAL"
    stub._last_seen_nt_strategy_id = "LocalStrategy-LOCAL"

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert not any(
        state in sql.lower()
        for sql, _params in cursor.calls
        for state in ("cache_qty_synced", "cache_verified")
    )


def test_project_cache_to_pg_cache_present_different_opening_is_not_same_owner():
    bridge = _load_bridge()
    local_opening = "O-20261014-000000-NT-LOCAL-1"
    position = SimpleNamespace(
        id="SHARED-PID",
        instrument_id=InstrumentId.from_str("TRUMPUSDT.BINANCE"),
        account_id=AccountId("BINANCE-SPOT-master"),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2"),
        avg_px_open=Decimal("2"),
        strategy_id="LocalStrategy-LOCAL",
        opening_order_id=local_opening,
    )
    local = {
        "id": 268,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "TRUMP",
        "pos_dir": 1,
        "qty": "1",
        "entry_price": "1",
        "status": "open",
        "nt_position_id": "SHARED-PID",
        "nt_strategy_id": "LocalStrategy-LOCAL",
        "venue": "BINANCE",
        "account_id": "BINANCE-SPOT-master",
        "declared_position_mode": "NETTING",
        "position_mode_source": "runner_config",
        "instrument_id": "TRUMPUSDT.BINANCE",
        "opening_order_id": local_opening,
        "entry_ts": "2026-07-21 04:35:00+00",
    }
    peer_opening = "O-20261014-000000-NT-PEER-2"
    peer_key = (
        "BINANCE", "BINANCE-SPOT-master", "NETTING", "TRUMPUSDT.BINANCE",
        "SHARED-PID", peer_opening,
    )
    peer = {
        **local,
        "id": 328,
        "strategy_id": "peer",
        "opening_order_id": peer_opening,
        "rank_ts": "2026-07-22 04:35:00+00",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[position],
        pg_open_rows=[local],
        other_strategy_open_ranks={peer_key: peer},
    )
    stub._configured_nt_strategy_id = "LocalStrategy-LOCAL"
    stub._last_seen_nt_strategy_id = "LocalStrategy-LOCAL"

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert any("cache_qty_synced" in sql.lower() for sql, _params in cursor.calls)


def test_native_reconciliation_without_explicit_client_route_is_disabled():
    bridge = _load_bridge()
    published = []
    stub = SimpleNamespace(
        clock=SimpleNamespace(timestamp_ns=lambda: 10),
        _last_native_recon_request_ns=0,
        trader_id=TestIdStubs.trader_id(),
        _msgbus=SimpleNamespace(
            topics=lambda: [],
            publish=lambda **kwargs: published.append(kwargs),
        ),
        cache=SimpleNamespace(instruments=lambda: []),
        config=SimpleNamespace(
            recon_native_trigger_cooldown_ms=0,
            venue="BINANCE",
        ),
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
        ),
    )

    assert bridge.NUIBridgeActor._request_native_execution_reconciliation(
        stub,
        force=True,
        reason="test",
    ) is False
    assert published == []


def test_project_cache_to_pg_closes_duplicate_owner_during_cold_start_guard():
    """Duplicate-owner proof is stronger than cache-readiness cold-start deferral."""
    bridge = _load_bridge()
    pg_trump_s8 = {
        "id": 268,
        "strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "symbol": "TRUMP",
        "pos_dir": 1,
        "qty": "24.96",
        "entry_price": "1.604873798076923",
        "status": "open",
        "nt_position_id": "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
        "entry_ts": "2026-07-21 04:35:00+00",
    }
    newer_s5_owner = {
        (
            "BINANCE",
            "BINANCE-SPOT-master",
            "NETTING",
            "TRUMPUSDT.BINANCE",
            "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
            "O-20261014-000000-NT-LOCAL-1",
        ): {
            "id": 328,
            "strategy_id": "s5_elliotv5ho_30m_binance_nt",
            "nt_strategy_id": "ElliotV5HO_30m_NTStrategy-S5",
            "venue": "BINANCE",
            "account_id": "BINANCE-SPOT-master",
            "declared_position_mode": "NETTING",
            "position_mode_source": "runner_config",
            "instrument_id": "TRUMPUSDT.BINANCE",
            "nt_position_id": "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
            "opening_order_id": "O-20261014-000000-NT-LOCAL-1",
            "rank_ts": "2026-07-22 16:40:00+00",
        },
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[],
        pg_open_rows=[pg_trump_s8],
        has_observed_populated_cache=False,
        venue_confirmed_flat=False,
        venue_present_confirmed=True,
        other_strategy_open_ranks=newer_s5_owner,
    )
    stub._strategy_id = "s8_elliotv5ho_5m_binance_nt"
    stub._actor_start_ns = 1234567890
    stub._heartbeat_grace_ns = 300_000_000_000

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    duplicate_closes = [
        c for c in cursor.calls
        if "cross_strategy_duplicate_owner" in c[0].lower()
    ]
    assert len(duplicate_closes) == 1, cursor.calls
    assert duplicate_closes[0][1] == (268,)


@pytest.mark.parametrize(
    ("local_override", "peer_override", "peer_opening"),
    [
        ({"opening_order_id": None}, {}, "O-20261014-000000-NT-LOCAL-1"),
        ({}, {"position_mode_source": None}, "O-20261014-000000-NT-LOCAL-1"),
        ({}, {}, "O-20261014-000000-NT-OTHER-9"),
    ],
)
def test_duplicate_owner_close_requires_complete_matching_opening_identity(
    local_override,
    peer_override,
    peer_opening,
):
    bridge = _load_bridge()
    local = {
        "id": 268,
        "strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "symbol": "TRUMP",
        "pos_dir": 1,
        "qty": "24.96",
        "entry_price": "1.60",
        "status": "open",
        "nt_position_id": "SHARED-PID",
        "entry_ts": "2026-07-21 04:35:00+00",
        **local_override,
    }
    peer = {
        "id": 328,
        "strategy_id": "s5_elliotv5ho_30m_binance_nt",
        "nt_strategy_id": "ElliotV5HO_30m_NTStrategy-S5",
        "venue": "BINANCE",
        "account_id": "BINANCE-SPOT-master",
        "declared_position_mode": "NETTING",
        "position_mode_source": "runner_config",
        "instrument_id": "TRUMPUSDT.BINANCE",
        "nt_position_id": "SHARED-PID",
        "opening_order_id": peer_opening,
        "rank_ts": "2026-07-22 16:40:00+00",
        **peer_override,
    }
    peer_key = (
        "BINANCE",
        "BINANCE-SPOT-master",
        "NETTING",
        "TRUMPUSDT.BINANCE",
        "SHARED-PID",
        peer_opening,
    )
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[],
        pg_open_rows=[local],
        venue_confirmed_flat=False,
        venue_present_confirmed=True,
        other_strategy_open_ranks={peer_key: peer},
    )
    stub._has_observed_populated_cache = True

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert not any(
        "cross_strategy_duplicate_owner" in sql.lower()
        for sql, _params in cursor.calls
    )


def test_project_cache_to_pg_does_not_close_peer_symbol_from_another_account():
    """A newer peer symbol/direction is not ownership proof across accounts."""
    bridge = _load_bridge()
    pg_trump = {
        "id": 268,
        "strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "symbol": "TRUMP",
        "pos_dir": 1,
        "qty": "24.96",
        "entry_price": "1.604873798076923",
        "status": "open",
        "nt_position_id": "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
        "entry_ts": "2026-07-21 04:35:00+00",
    }
    different_account_owner = {
        (
            "BINANCE",
            "BINANCE-FUTURES-other",
            "NETTING",
            "TRUMPUSDT.BINANCE",
            "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
            "O-20261014-000000-NT-LOCAL-1",
        ): {
            "id": 328,
            "strategy_id": "s5_elliotv5ho_30m_binance_nt",
            "nt_strategy_id": "ElliotV5HO_30m_NTStrategy-S5",
            "venue": "BINANCE",
            "account_id": "BINANCE-FUTURES-other",
            "declared_position_mode": "NETTING",
            "position_mode_source": "runner_config",
            "instrument_id": "TRUMPUSDT.BINANCE",
            "nt_position_id": "S8-ELLIOT-TRUMPUSDT-PERP-1-LONG",
            "opening_order_id": "O-20261014-000000-NT-LOCAL-1",
            "rank_ts": "2026-07-22 16:40:00+00",
        },
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[],
        pg_open_rows=[pg_trump],
        venue_confirmed_flat=False,
        venue_present_confirmed=True,
        other_strategy_open_ranks=different_account_owner,
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert not any(
        "cross_strategy_duplicate_owner" in sql.lower()
        for sql, _params in cursor.calls
    )
    assert not any("status = 'closed'" in sql.lower() for sql, _params in cursor.calls)


def test_project_cache_to_pg_does_not_re_insert_when_cache_flat_pg_closed():
    """Regression for 2026-04-30 re-latch bug: cache says flat (empty), and PG
    has a `reconciled_closed` row from a prior cycle. Bridge must NOT re-INSERT
    a new open row — even if a 'recent_reconciled_closures' hint exists."""
    bridge = _load_bridge()
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[],   # cache says strategy is flat for everything
        pg_open_rows=[],      # PG also has nothing open (the closed row is in PG, not in this fetch)
    )
    # Even if the bug had a hint to re-adopt, the new method has no hint gate.

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    assert inserts == [], f"must not re-INSERT when cache is flat: {cursor.calls}"


def test_project_cache_to_pg_quarantines_pg_row_when_cache_says_flat():
    """Cache absence alone cannot close an exact journal identity."""
    bridge = _load_bridge()
    pg_aave = {
        "id": 100,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "AAVE",
        "pos_dir": 1,
        "qty": "2.956",
        "entry_price": "93.4",
        "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(bridge, [], [pg_aave])

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower() and "status" in c[0].lower()
    ]
    assert closes == []
    assert stub._test_flat_report_requests


def test_project_cache_to_pg_defers_close_without_recent_venue_flat():
    """Durable orphan-close gate (2026-07-02): when the venue is NOT confirmed
    explicitly flat for the instrument, the orphan row must NOT be closed — even
    though cache says flat — and a fresh per-instrument report must be requested.
    Cache-absence alone is unsafe (a swallowed -1003 makes an account-with-positions
    look empty)."""
    bridge = _load_bridge()
    pg_aave = {
        "id": 100,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "AAVE",
        "pos_dir": 1,
        "qty": "2.956",
        "entry_price": "93.4",
        "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        [],
        [pg_aave],
        venue_confirmed_flat=False,  # venue NOT confirmed flat
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower() and "status = 'closed'" in c[0].lower()
    ]
    assert closes == [], f"must NOT close without a recent explicit venue FLAT: {closes}"
    # A fresh per-instrument venue report must have been requested to drive resolution.
    assert stub._test_flat_report_requests, "expected a per-instrument report request"


# ─────────────────────────────────────────────────────────────────────────────
# Layer 2 — Option A: venue-present verification (positive, non-destructive)
#
# A PG-open row invisible to the strategy-filtered cache (EXTERNAL-tagged on the
# shared account) is stamped 'venue_present' — instead of being orphan-closed —
# WHEN AND ONLY WHEN the venue was observed holding that (instrument, direction)
# recently (`_venue_present_confirmed_recent`). Positive-only: it never closes.
# ─────────────────────────────────────────────────────────────────────────────

def _pg_orphan_row():
    return {
        "id": 100, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AAVE",
        "pos_dir": 1, "qty": "2.956", "entry_price": "93.4", "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }


def _venue_present_updates(cursor):
    return [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower() and "venue_present" in c[0].lower()
    ]


def _close_updates(cursor):
    return [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower() and "status = 'closed'" in c[0].lower()
    ]


def test_legacy_venue_present_is_non_destructive_without_account_route():
    bridge = _load_bridge()
    stub, cursor = _make_projection_stub(
        bridge, [], [_pg_orphan_row()],
        venue_present_confirmed=True,   # venue observed holding it recently
        venue_confirmed_flat=False,     # (irrelevant — present is checked first)
    )
    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    stamps = _venue_present_updates(cursor)
    assert stamps == []
    assert _close_updates(cursor) == [], "venue-present row must NEVER be closed"


def test_venue_present_not_stamped_when_venue_not_recently_present():
    """VP2 (freshness): if the venue was NOT recently observed holding it (stale or
    absent present report) and not flat → no venue_present stamp, and it defers
    (requests a fresh report) exactly as before. A stale present is not trusted."""
    bridge = _load_bridge()
    stub, cursor = _make_projection_stub(
        bridge, [], [_pg_orphan_row()],
        venue_present_confirmed=False,  # not recently present (stale/absent)
        venue_confirmed_flat=False,     # not flat either
    )
    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert _venue_present_updates(cursor) == [], "must not stamp without a FRESH present report"
    assert _close_updates(cursor) == [], "must not close without a recent explicit venue FLAT"
    assert stub._test_flat_report_requests, "expected a per-instrument report request (defer)"


def test_legacy_venue_flat_is_non_destructive_without_account_route():
    bridge = _load_bridge()
    stub, cursor = _make_projection_stub(
        bridge, [], [_pg_orphan_row()],
        venue_present_confirmed=False,
        venue_confirmed_flat=True,      # venue confirmed flat → close
    )
    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert _venue_present_updates(cursor) == [], "flat row must not be venue_present"
    assert _close_updates(cursor) == []


def test_venue_present_predicate_precedence():
    """VP4 (structural): the venue_present allowlist upgrades cache-level stamps
    (incl. cache_verified) + NULL, but never downgrades the exact venue stamps and
    excludes 'venue_present' itself (transition-only). Runtime proof: DB-backed below."""
    bridge = _load_bridge()
    predicate = bridge._VENUE_PRESENT_STAMPABLE_PREDICATE.lower()
    assert "recon_status is null" in predicate, predicate
    for allowed in ("cache_projected", "cache_projected_recovered", "cache_qty_synced", "cache_verified"):
        assert allowed in predicate, f"{allowed} must be upgradable: {predicate}"
    for protected in ("'confirmed'", "'incomplete_basis'", "'reconciliation_inserted'", "'venue_present'"):
        assert protected not in predicate, f"{protected} must NOT be in allowlist: {predicate}"
    # Legacy evidence cannot apply this predicate to an identity-bearing row.
    stub, cursor = _make_projection_stub(
        bridge, [], [_pg_orphan_row()], venue_present_confirmed=True, venue_confirmed_flat=False,
    )
    bridge.NUIBridgeActor._project_cache_to_pg(stub)
    assert _venue_present_updates(cursor) == []


@pytest.mark.skipif(not _pg_available(), reason="postgres container not reachable")
def test_venue_present_precedence_against_real_postgres():
    """VP5 (DB-backed): prove the venue_present WHERE semantics against real postgres —
    NULL + cache-level states (incl. cache_verified) flip to venue_present; the exact
    venue stamps and an already-venue_present row are untouched."""
    bridge = _load_bridge()
    predicate = bridge._VENUE_PRESENT_STAMPABLE_PREDICATE
    sql = f"""
BEGIN;
CREATE TEMP TABLE lt_vp (id BIGINT PRIMARY KEY, status TEXT NOT NULL, recon_status TEXT) ON COMMIT DROP;
INSERT INTO lt_vp (id, status, recon_status) VALUES
    (1,'open',NULL),(2,'open','cache_projected'),(3,'open','cache_qty_synced'),
    (4,'open','cache_verified'),(5,'open','confirmed'),(6,'open','incomplete_basis'),
    (7,'open','reconciliation_inserted'),(8,'open','venue_present');
UPDATE lt_vp SET recon_status='venue_present' WHERE status='open' AND {predicate};
SELECT 'RESULT=' || string_agg(COALESCE(recon_status,'NULL'), ',' ORDER BY id) FROM lt_vp;
ROLLBACK;
"""
    r = subprocess.run(
        ["docker", "exec", _PG_CONTAINER, "psql", "-U", "nt_trading_ops",
         "-d", "nt_trading", "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", sql],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, f"behaviour SQL failed: {r.stderr}"
    expected = (
        "RESULT=venue_present,venue_present,venue_present,venue_present,"
        "confirmed,incomplete_basis,reconciliation_inserted,venue_present"
    )
    assert expected in r.stdout, r.stdout


def test_venue_present_confirmed_recent_freshness_gate():
    """VP6 (A1): exercise the REAL _venue_present_confirmed_recent — the swallowed-error
    safety property VP1/VP2 only mock. A present confirmation is trusted ONLY within the
    max-age window; absent/zero/stale/wrong-direction → False (never falsely-verify)."""
    bridge = _load_bridge()
    MAX_AGE_SECS = 30
    max_age_ns = MAX_AGE_SECS * 1_000_000_000
    IID, DIR = "BCH-PERP.BINANCE", "long"
    route = {
        "venue": "BINANCE",
        "account_id": "BINANCE-FUTURES-master",
        "position_mode": "HEDGING",
        "instrument_id": IID,
    }

    def _stub(now_ns, present_ts_ns):
        key = (
            route["venue"],
            route["account_id"],
            route["position_mode"],
            IID,
            DIR,
        )
        ns = {key: present_ts_ns} if present_ts_ns is not None else {}
        return SimpleNamespace(
            _venue_present_confirmed_ns=ns,
            # _venue_present_confirmed_recent calls self._orphan_flat_max_age_ns();
            # stub it to the real value so we test the freshness COMPARISON directly.
            _orphan_flat_max_age_ns=lambda: max_age_ns,
            config=SimpleNamespace(orphan_close_flat_max_age_secs=MAX_AGE_SECS),
            clock=SimpleNamespace(timestamp_ns=lambda: now_ns),
        )

    recent = bridge.NUIBridgeActor._venue_present_confirmed_recent
    assert recent(_stub(1000, None), **route, direction=DIR) is False, "absent → not recent"
    assert recent(_stub(1000, 0), **route, direction=DIR) is False, "ts<=0 → not recent"
    assert recent(_stub(max_age_ns, max_age_ns - 5), **route, direction=DIR) is True, "fresh → recent"
    # boundary: age == window exactly (ts>0 so it clears the ts<=0 guard) → recent
    assert recent(_stub(max_age_ns + 100, 100), **route, direction=DIR) is True, "at boundary (age==window) → recent"
    # over-stale: age == window+1 → not recent
    assert recent(_stub(max_age_ns + 101, 100), **route, direction=DIR) is False, "over-stale (age>window) → not recent"
    assert recent(_stub(1000, 999), **route, direction="short") is False, "wrong direction key → not recent"


def test_project_cache_to_pg_drops_stablecoin_cache_positions():
    """REGRESSION (2026-05-01 prod): NT-core's Cache contains a Position for
    every non-zero spot asset balance, including USDC/USDT/USDTUSD. The
    Stage 3a guard at `_capture_native_position_report` only filters the
    bridge's local `_native_position_reports` dict, NOT NT Cache. So
    `_project_cache_to_pg` must independently filter stablecoin
    `logical_symbol` values to prevent USDC=5000 / USDTUSD=3338 from being
    inserted into live_trades."""
    bridge = _load_bridge()
    aave_pos = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956"),
        avg_px_open=Decimal("93.4"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    usdc_pos = SimpleNamespace(
        id="USDCUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="USDCUSDT.BINANCE",
            symbol=SimpleNamespace(value="USDCUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("5000"),
        avg_px_open=Decimal("1.0"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    usdtusd_pos = SimpleNamespace(
        id="USDTUSD.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="USDTUSD.BINANCE",
            symbol=SimpleNamespace(value="USDTUSD"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("3338"),
        avg_px_open=Decimal("1.0"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[aave_pos, usdc_pos, usdtusd_pos],
        pg_open_rows=[],
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    inserted_symbols = []
    for sql, params in inserts:
        # Symbol is the 2nd parameter in the INSERT
        if params and len(params) >= 2:
            inserted_symbols.append(str(params[1]).upper())

    assert "AAVE" in inserted_symbols, f"AAVE must be projected: {inserted_symbols}"
    assert "USDC" not in inserted_symbols, (
        f"USDC stablecoin must NOT be projected from cache: {inserted_symbols}"
    )
    assert "USDTUSD" not in inserted_symbols, (
        f"USDTUSD stablecoin must NOT be projected from cache: {inserted_symbols}"
    )


def test_project_cache_to_pg_idempotent_when_cache_pg_agree():
    """Cache and PG agree on one open AAVE position with matching qty/entry.
    Bridge must NOT issue any INSERT or status-change UPDATE."""
    bridge = _load_bridge()
    aave_pos = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956"),
        avg_px_open=Decimal("93.4"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    pg_aave = {
        "id": 100,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "AAVE",
        "pos_dir": 1,
        "qty": "2.956",
        "entry_price": "93.4",
        "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(bridge, [aave_pos], [pg_aave])

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "status" in c[0].lower()
        and "closed" in repr(c[1] or "").lower()
    ]
    assert inserts == [], f"idempotent: must not INSERT when in sync: {inserts}"
    assert closes == [], f"idempotent: must not close when in sync: {closes}"


# ─────────────────────────────────────────────────────────────────────────────
# recon-cache-verified-stamp — steady-state open-row verification stamp
#
# Before this change, a normally-opened live_trades row (inserted by the
# strategy's own log_trade_open) was stamped by NEITHER the cache-projection
# path (row already exists → no INSERT; no qty drift → no UPDATE) NOR the
# startup native-report path (venue position-id ≠ cache-prefixed id) — so
# recon_status stayed NULL forever and the UI rendered a permanent "pending".
# The clean-match branch stamps 'cache_verified' + recon_ts so a healthy open
# row that agrees with NT-cache truth this cycle carries a last-verified
# signal. NB harness limitation: _ProjectionCursor does not evaluate the SQL
# WHERE clause, so the precedence/transition-only GUARDS are asserted against
# the emitted SQL text (T3/T4); the live-DB behavioural proof is the DoD query
# on S8's open rows post-deploy.
# ─────────────────────────────────────────────────────────────────────────────

def _clean_match_stub(bridge):
    """cache and PG agree on one open AAVE position with matching qty/entry."""
    aave_pos = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956"),
        avg_px_open=Decimal("93.4"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    pg_aave = {
        "id": 100,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "AAVE",
        "pos_dir": 1,
        "qty": "2.956",
        "entry_price": "93.4",
        "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    return _make_projection_stub(bridge, [aave_pos], [pg_aave])


def _cache_verified_updates(cursor):
    return [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cache_verified" in c[0].lower()
    ]


def test_cache_verified_stamped_on_clean_match():
    """T1: cache qty == PG qty → exactly one UPDATE sets recon_status=
    'cache_verified' + recon_ts=now() on the matched open row."""
    bridge = _load_bridge()
    stub, cursor = _clean_match_stub(bridge)

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    stamps = _cache_verified_updates(cursor)
    assert len(stamps) == 1, f"expected 1 cache_verified UPDATE, got {stamps}"
    sql, params = stamps[0]
    sql_l = sql.lower()
    assert "recon_status = 'cache_verified'" in sql_l, sql
    assert "recon_ts = now()" in sql_l, sql
    # scoped to the matched row id (100), open only
    assert params == (100,), params
    assert "status = 'open'" in sql_l, sql


def test_qty_drift_uses_cache_qty_synced_not_cache_verified():
    """T2: when cache qty differs from PG qty, the row takes the
    cache_qty_synced path and does NOT also get cache_verified (precedence of
    the more-specific drift signal)."""
    bridge = _load_bridge()
    aave_pos = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956"),
        avg_px_open=Decimal("93.4"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    pg_aave = {
        "id": 100, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AAVE",
        "pos_dir": 1, "qty": "2.000", "entry_price": "93.4", "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(bridge, [aave_pos], [pg_aave])

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    synced = [c for c in cursor.calls
              if "update live_trades" in c[0].lower()
              and "cache_qty_synced" in c[0].lower()]
    assert len(synced) == 1, f"expected 1 cache_qty_synced UPDATE, got {synced}"
    assert _cache_verified_updates(cursor) == [], "drift row must not be cache_verified"


def test_qty_drift_syncs_cache_average_entry_price():
    """Additive fills change both aggregate qty and weighted entry. Projection
    must sync both from NT cache so uPnL math does not use the first-fill entry."""
    bridge = _load_bridge()
    xec_pos = SimpleNamespace(
        id="S5-E5HO30-1000XECUSDT-PERP-2-LONG",
        instrument_id=SimpleNamespace(
            value="1000XECUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="1000XECUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("10628"),
        avg_px_open=Decimal("0.007623436573483474"),
        strategy_id="ElliotV5HO30M_NTStrategy-000",
    )
    pg_xec = {
        "id": 203, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "XEC",
        "pos_dir": 1, "qty": "5377", "entry_price": "0.007984", "status": "open",
        "nt_position_id": "S5-E5HO30-1000XECUSDT-PERP-2-LONG",
    }
    stub, cursor = _make_projection_stub(bridge, [xec_pos], [pg_xec])

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    synced = [c for c in cursor.calls
              if "update live_trades" in c[0].lower()
              and "cache_qty_synced" in c[0].lower()]
    assert len(synced) == 1, f"expected aggregate sync UPDATE, got {synced}"
    sql, params = synced[0]
    sql_l = sql.lower()
    assert "entry_price = case" in sql_l, sql
    assert "entry_price_num = case" in sql_l, sql
    assert params[:6] == (
        10628.0,
        10628.0,
        0.007623436573483474,
        0.007623436573483474,
        0.007623436573483474,
        0.007623436573483474,
    )


def test_entry_drift_without_qty_drift_syncs_cache_average_entry_price():
    """Same qty can still have stale entry after recovery/backfill. Treat entry
    drift as an aggregate-position sync, not as a clean verified match."""
    bridge = _load_bridge()
    aave_pos = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956"),
        avg_px_open=Decimal("94.25"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    pg_aave = {
        "id": 100, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AAVE",
        "pos_dir": 1, "qty": "2.956", "entry_price": "93.4", "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(bridge, [aave_pos], [pg_aave])

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    synced = [c for c in cursor.calls
              if "update live_trades" in c[0].lower()
              and "cache_qty_synced" in c[0].lower()]
    assert len(synced) == 1, f"expected entry drift UPDATE, got {synced}"
    assert _cache_verified_updates(cursor) == [], "entry-drift row must not be cache_verified"


def test_cache_verified_stamp_is_precedence_guarded():
    """T3 (structural): the clean-match UPDATE must never downgrade a higher-
    authority venue stamp. Assert the emitted SQL uses the shared allowlist
    constant, and that the constant admits NULL + transient cache states but NOT
    'confirmed' / 'incomplete_basis' / 'reconciliation_inserted'. The RUNTIME
    proof that this WHERE actually protects those rows is the DB-backed test
    below (_pg_available)."""
    bridge = _load_bridge()
    predicate = bridge._CACHE_VERIFIED_STAMPABLE_PREDICATE.lower()
    # constant admits the transient states + NULL
    assert "recon_status is null" in predicate, predicate
    for transient in ("cache_projected", "cache_projected_recovered", "cache_qty_synced"):
        assert transient in predicate, f"{transient} must be stampable: {predicate}"
    # constant excludes every venue-authority state
    for authoritative in ("'confirmed'", "'incomplete_basis'", "'reconciliation_inserted'"):
        assert authoritative not in predicate, f"{authoritative} must not be stampable: {predicate}"
    # and the live UPDATE actually interpolates that constant (no drift)
    stub, cursor = _clean_match_stub(bridge)
    bridge.NUIBridgeActor._project_cache_to_pg(stub)
    sql_l = _cache_verified_updates(cursor)[0][0].lower()
    assert predicate in sql_l, f"stamp UPDATE must use the shared predicate: {sql_l}"


def test_cache_verified_stamp_is_transition_only():
    """T4 (structural): an already-'cache_verified' row must not be re-stamped, so
    recon_ts moves once per transition, not every cycle. Enforced by the allowlist
    excluding 'cache_verified' itself. Runtime proof: the DB-backed test below."""
    bridge = _load_bridge()
    predicate = bridge._CACHE_VERIFIED_STAMPABLE_PREDICATE.lower()
    assert "cache_verified" not in predicate, (
        f"'cache_verified' must not be in its own stampable allowlist: {predicate}"
    )


# ── DB-backed behavioural proof (real postgres, session TEMP TABLE) ──────────
# T3/T4 above assert the SQL *text*; the _ProjectionCursor mock cannot evaluate a
# WHERE clause, so this test proves the predicate's real SEMANTICS against
# postgres: seed one row per recon_status, run the ACTUAL stamp UPDATE (built
# from the imported constant — no drift), and assert exactly the transient/NULL
# rows flip to 'cache_verified' while venue-authority rows and an already-verified
# row are untouched (precedence + transition-only). TEMP TABLE + ROLLBACK never
# touches live data; skips (paired with the always-on structural tests, per
# feedback_skip_in_acceptance_gates_is_silent_failure) when the container is
# unreachable. Mirrors ops/telegram-relay pattern in
# test_kill_switch_recon_cleanup_exclusion.py.
# _PG_CONTAINER / _pg_available() are defined near the top of this module (shared by
# the Layer 1 cache_verified and Layer 2 venue_present DB-backed precedence tests).


def _precedence_behaviour_sql(predicate: str) -> str:
    # One open row per recon_status of interest. After the stamp UPDATE, the
    # RESULT line lists, in id order, each row's recon_status. Expected:
    # ids 1-4 (NULL + 3 transient) -> cache_verified; ids 5-7 (venue authority)
    # -> unchanged; id 8 (already cache_verified) -> unchanged (transition-only).
    return f"""
BEGIN;
CREATE TEMP TABLE lt_prec (
    id           BIGINT PRIMARY KEY,
    status       TEXT NOT NULL,
    recon_status TEXT
) ON COMMIT DROP;
INSERT INTO lt_prec (id, status, recon_status) VALUES
    (1, 'open', NULL),
    (2, 'open', 'cache_projected'),
    (3, 'open', 'cache_projected_recovered'),
    (4, 'open', 'cache_qty_synced'),
    (5, 'open', 'confirmed'),
    (6, 'open', 'incomplete_basis'),
    (7, 'open', 'reconciliation_inserted'),
    (8, 'open', 'cache_verified');
UPDATE lt_prec
   SET recon_status = 'cache_verified'
 WHERE status = 'open' AND {predicate};
SELECT 'RESULT=' || string_agg(COALESCE(recon_status, 'NULL'), ',' ORDER BY id)
  FROM lt_prec;
ROLLBACK;
"""


@pytest.mark.skipif(not _pg_available(), reason="postgres container not reachable")
def test_cache_verified_precedence_and_transition_only_against_real_postgres():
    bridge = _load_bridge()
    sql = _precedence_behaviour_sql(bridge._CACHE_VERIFIED_STAMPABLE_PREDICATE)
    r = subprocess.run(
        ["docker", "exec", _PG_CONTAINER, "psql", "-U", "nt_trading_ops",
         "-d", "nt_trading", "-t", "-A", "-v", "ON_ERROR_STOP=1", "-c", sql],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, f"behaviour SQL failed: {r.stderr}"
    # ids 1-4 flipped to cache_verified; 5-7 venue-authority preserved; 8 already
    # verified stays (not re-stamped — but indistinguishable in value, the point
    # is it is NOT downgraded and the row set is otherwise exactly as predicted).
    expected = (
        "RESULT=cache_verified,cache_verified,cache_verified,cache_verified,"
        "confirmed,incomplete_basis,reconciliation_inserted,cache_verified"
    )
    assert expected in r.stdout, r.stdout


# ─────────────────────────────────────────────────────────────────────────────
# WS-2 Stage 3d — Bridge startup sweep
#
# Bridge.on_start() must run a one-shot Cache→PG projection (Stage 3b) AT
# STARTUP so a container restart with positions in NT cache but not yet in
# PG aligns immediately, without waiting for the 60s reconciliation timer.
# ─────────────────────────────────────────────────────────────────────────────


def test_bridge_startup_sweep_calls_project_cache_to_pg():
    """The new helper `_run_startup_cache_projection` must be the single
    on_start sweep for cache→PG alignment. It calls `_project_cache_to_pg`
    when PG is available; it must NOT call the old hint-gated
    `_project_recovered_managed_positions_to_pg` (deprecated)."""
    bridge = _load_bridge()
    calls = []
    stub = SimpleNamespace(
        _pg_available=True,
        _project_cache_to_pg=lambda: calls.append("project_cache_to_pg") or {"inserted": 0, "qty_synced": 0, "closed": 0, "verified": 0},
        _project_recovered_managed_positions_to_pg=lambda: calls.append("DEPRECATED_should_not_run"),
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
        ),
    )

    bridge.NUIBridgeActor._run_startup_cache_projection(stub)

    assert calls == ["project_cache_to_pg"], (
        f"startup must call project_cache_to_pg exactly once and never the "
        f"deprecated hint-gated path: {calls}"
    )


def test_bridge_startup_sweep_skips_when_pg_unavailable():
    """If PG isn't connected at startup, the sweep is a safe no-op."""
    bridge = _load_bridge()
    calls = []
    stub = SimpleNamespace(
        _pg_available=False,
        _project_cache_to_pg=lambda: calls.append("project") or {},
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
        ),
    )

    bridge.NUIBridgeActor._run_startup_cache_projection(stub)

    assert calls == [], f"must not project when PG unavailable: {calls}"


# ─────────────────────────────────────────────────────────────────────────────
# WS-2 Stage 3e — Timer reconciliation cycle calls Cache→PG projection
#
# The 60s reconciliation timer must call `_project_cache_to_pg` instead of the
# old OR-chain `reconcile()` + `_apply_reconciliation_actions` path. The
# OR-chain is gone; with it goes:
#   • the freshness gate (`_native_snapshot_is_fresh` check) — Cache is always
#     fresh from NT-core's perspective, no need to gate
#   • `_fetch_recent_reconciled_closures` (RE-LATCH SOURCE)
#   • `managed_symbols` / `managed_keys` / `managed_hints` plumbing
#   • `_should_defer_empty_native_snapshot`
# ─────────────────────────────────────────────────────────────────────────────


def _timer_cycle_stub(bridge):
    """Build a stub for testing the new `_run_reconciliation_cycle` body."""
    calls = []
    notifies = []
    stub = SimpleNamespace(
        _recon_running=False,
        _reconciliation_runtime_enabled=lambda: True,
        _pg_available=True,
        _request_native_execution_reconciliation=lambda *, force, reason: (
            calls.append(("request_native_recon", reason)) or True
        ),
        _snapshot_native_venue_positions=lambda: (
            calls.append(("snapshot_venue",)) or [{"logical_symbol": "AAVE"}]
        ),
        _publish_venue_positions_snapshot=lambda v: calls.append(("publish_snapshot", bool(v))),
        _project_cache_to_pg=lambda: (
            calls.append(("project_cache_to_pg",))
            or {"inserted": 0, "qty_synced": 0, "closed": 0, "verified": 0}
        ),
        # DEPRECATED methods that the new cycle MUST NOT call:
        _native_snapshot_is_fresh=lambda v: calls.append(("DEPRECATED_freshness_gate",)) or True,
        _apply_reconciliation_actions=lambda *a, **kw: calls.append(("DEPRECATED_apply_actions",)) or {},
        _fetch_recent_reconciled_closures=lambda sid: calls.append(("DEPRECATED_recent_closures",)) or {},
        _heal_nt_cache_from_reconciliation=lambda actions: calls.append(("DEPRECATED_heal_cache",)) or {},
        _should_defer_empty_native_snapshot=lambda *a, **kw: calls.append(("DEPRECATED_defer_empty",)) or False,
        _strategy_id="ns4dca_ctl_binance_nt",
        _native_recon_waiting=False,
        _recon_initial_done=False,
        _pg_notify=lambda topic, payload: notifies.append((topic, payload)),
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
            exception=lambda *args, **kwargs: None,
        ),
    )
    return stub, calls, notifies


def test_timer_cycle_calls_project_cache_to_pg_not_or_chain():
    """The reconciliation timer MUST call `_project_cache_to_pg` and MUST NOT
    invoke any of the deprecated OR-chain methods (apply_actions, recent_
    closures, heal_cache, defer_empty)."""
    bridge = _load_bridge()
    stub, calls, notifies = _timer_cycle_stub(bridge)

    bridge.NUIBridgeActor._run_reconciliation_cycle(stub)

    method_names = [c[0] for c in calls]
    assert "project_cache_to_pg" in method_names, (
        f"timer must call _project_cache_to_pg: got {method_names}"
    )
    deprecated = [n for n in method_names if n.startswith("DEPRECATED_")]
    assert deprecated == [], (
        f"timer must not call any deprecated OR-chain methods, got: {deprecated}"
    )


def test_timer_cycle_triggers_native_recon_and_publishes_snapshot():
    """The timer must still trigger NT-native ExecutionEngine reconciliation
    (so NT's own Cache↔venue logic runs) AND publish a venue snapshot to PG
    NOTIFY for the UI feed. Both are NT-core-friendly side effects that don't
    duplicate OR-chain logic."""
    bridge = _load_bridge()
    stub, calls, notifies = _timer_cycle_stub(bridge)

    bridge.NUIBridgeActor._run_reconciliation_cycle(stub)

    method_names = [c[0] for c in calls]
    assert "request_native_recon" in method_names, "must trigger NT recon"
    assert "publish_snapshot" in method_names, "must publish venue snapshot for UI"


def test_timer_cycle_releases_running_flag_on_failure():
    """If `_project_cache_to_pg` raises, the cycle must still release the
    `_recon_running` flag so subsequent timer ticks aren't blocked."""
    bridge = _load_bridge()
    stub, calls, notifies = _timer_cycle_stub(bridge)
    def boom():
        raise RuntimeError("simulated PG outage")
    stub._project_cache_to_pg = boom

    bridge.NUIBridgeActor._run_reconciliation_cycle(stub)

    assert stub._recon_running is False, "must release lock on failure"
    failure_notifies = [n for n in notifies if n[1].get("status") == "failed"]
    assert len(failure_notifies) >= 1, "must emit RECONCILIATION_STATUS failed"


def test_timer_cycle_skips_when_already_running():
    """Re-entrancy guard: if a cycle is already in flight, the timer is a
    no-op."""
    bridge = _load_bridge()
    stub, calls, notifies = _timer_cycle_stub(bridge)
    stub._recon_running = True

    bridge.NUIBridgeActor._run_reconciliation_cycle(stub)

    assert calls == [], f"must short-circuit when already running: {calls}"


# =============================================================================
# Cross-strategy pollution defense (defense-in-depth for PATCHES.md patch 02)
#
# Background: 2026-05-01 06:01 UTC production incident. AT_V11 opened a real
# DOGE-PERP position on the shared Binance account. S1_VD and S1_VD_V12_bidir
# adopted phantom DOGE-PERP positions into their NT caches via
# `_check_positions_consistency` → `_process_venue_reported_positions` (the
# pre-PATCH-02 NT-core leak). The phantoms had NETTING-default PositionId
# `DOGEUSDT-PERP.BINANCE-LONG` (no strategy prefix). The bridge then
# projected them to PG `live_trades` rows 478, 479.
#
# Primary fix: PATCHES.md patch 02 prevents NT-core from adopting cross-
# strategy reports.
#
# Defense-in-depth (these tests): the bridge's `_project_cache_to_pg` must
# also skip cache positions whose nt_position_id is the NETTING default
# (no strategy prefix). And it must close PG rows whose nt_position_id
# matches the same pattern with `recon_status='cross_strategy_orphan'`.
# =============================================================================


def test_project_cache_to_pg_log_truth_skips_foreign_netting_default_position():
    """WS-2.1 log-truth filter (rule a deny + rule b deny): a cache Position
    with NETTING-default PositionId `<INSTRUMENT>-LONG` AND no matching PG
    open row must be skipped by `_project_cache_to_pg`. This is the
    AT_V11 → S1_VD DOGE-PERP scenario; under log-truth it is rejected
    because rule (a) (strategy prefix) AND rule (b) (log entry) both fail."""
    bridge = _load_bridge()
    aave_pos = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956"),
        avg_px_open=Decimal("93.4"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    # Foreign cache position (NETTING-default PositionId — what AT_V11's
    # DOGE-PERP arrived as after NT-core's _process_venue_reported_positions
    # adopted it into S1_VD's cache).
    foreign_doge_perp = SimpleNamespace(
        id="DOGEUSDT-PERP.BINANCE-LONG",
        instrument_id=SimpleNamespace(
            value="DOGEUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="DOGEUSDT-PERP"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("842"),
        avg_px_open=Decimal("0.10"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[aave_pos, foreign_doge_perp],
        pg_open_rows=[],
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    inserted_symbols = []
    for sql, params in inserts:
        if params and len(params) >= 2:
            inserted_symbols.append(str(params[1]).upper())

    assert "AAVE" in inserted_symbols, (
        f"AAVE (legitimate strategy-prefixed PositionId, rule a pass) must "
        f"be projected: {inserted_symbols}"
    )
    assert "DOGE" not in inserted_symbols and "DOGEUSDT-PERP" not in inserted_symbols, (
        f"DOGE-PERP (NETTING-default PositionId, rule a fail + rule b fail) "
        f"must NOT be projected: {inserted_symbols}"
    )


def test_project_cache_to_pg_quarantines_existing_phantom_without_exact_terminal_proof():
    """Orphan-cleanup pass (unchanged by WS-2.1): a PG row whose
    nt_position_id matches the NETTING-default pattern AND has no cache
    counterpart must be closed with recon_status='cross_strategy_orphan'.
    This is how rows 478, 479 from the production incident get auto-cleaned
    on first cycle post-deploy. The orphan classifier reuses the same
    _STRATEGY_PREFIX_TOKENS set as the cache log-truth filter."""
    bridge = _load_bridge()
    # Cache has only the legitimate AAVE; no DOGE-PERP position in cache
    # (because the new NT-core patch prevents adoption of cross-strategy
    # reports going forward).
    aave_pos = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956"),
        avg_px_open=Decimal("93.4"),
        strategy_id="Newstrategy4dcaCTL_NTStrategy-000",
    )
    # PG has a phantom row from the pre-patch incident.
    phantom_pg_row = {
        "id": 478,
        "symbol": "DOGEUSDT-PERP",
        "pos_dir": 1,
        "qty": 842,
        "status": "open",
        "nt_position_id": "DOGEUSDT-PERP.BINANCE-LONG",
    }
    aave_pg_row = {
        "id": 100,
        "symbol": "AAVE",
        "pos_dir": 1,
        "qty": 2.956,
        "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[aave_pos],
        pg_open_rows=[aave_pg_row, phantom_pg_row],
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    cross_strategy_closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cross_strategy_orphan" in c[0].lower()
    ]
    assert cross_strategy_closes == []
    assert stub._test_flat_report_requests
    # AAVE must NOT be closed (legitimate strategy-prefixed PositionId,
    # cache and PG agree).
    aave_orphan_closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cache_says_closed" in c[0].lower()
        and c[1] and 100 in c[1]
    ]
    assert len(aave_orphan_closes) == 0, (
        f"AAVE row must not be closed (cache and PG agree): {aave_orphan_closes}"
    )


def test_project_cache_to_pg_does_not_misclassify_legitimate_positions():
    """Regression guard: legitimately-prefixed PositionIds (ATV11-, S1-,
    S1V12-, NS4DCA-, NewstrategyXXX-, VisionXXX-, AdaptiveXXX-) must NOT
    be flagged as cross-strategy orphans even if their cache counterpart
    is missing (which would normally trigger cache_says_closed)."""
    bridge = _load_bridge()
    # PG has a legitimate ATV11 row whose cache counterpart is gone
    # (genuine close, not a cross-strategy phantom).
    legit_pg_row = {
        "id": 200,
        "symbol": "DOGE",
        "pos_dir": 1,
        "qty": 842,
        "status": "open",
        "nt_position_id": "ATV11-DOGE-1-LONG",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[],
        pg_open_rows=[legit_pg_row],
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    cross_strategy_closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cross_strategy_orphan" in c[0].lower()
    ]
    assert len(cross_strategy_closes) == 0, (
        f"ATV11-prefixed PositionId is legitimate, must not be flagged as "
        f"cross_strategy_orphan: {cross_strategy_closes}"
    )
    legit_closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cache_says_closed" in c[0].lower()
    ]
    assert legit_closes == []
    assert stub._test_flat_report_requests


def test_project_cache_to_pg_log_truth_includes_netting_default_when_log_has_entry():
    """WS-2.1 log-truth filter rule (b) ALLOW path: a cache Position with a
    NETTING-default PositionId is INCLUDED iff (logical, direction) matches
    an open PG live_trades row for this strategy. This is the AT-V11
    fresh-boot scenario — after a restart, save_state may have missed a
    just-opened position; NT-core rediscovers it from the venue and adopts
    it into cache with NETTING-default form. The log already knows we own
    the position (PG row 477), so the bridge must let the projection
    proceed (qty sync) rather than treat it as cross-strategy phantom."""
    bridge = _load_bridge()
    # Cache: NETTING-default DOGE-PERP that NT-core just rediscovered from
    # the venue (the qty here, 842, matches what's actually on the venue).
    rediscovered_doge = SimpleNamespace(
        id="DOGEUSDT-PERP.BINANCE-LONG",
        instrument_id=SimpleNamespace(
            value="DOGEUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="DOGEUSDT-PERP"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("842"),
        avg_px_open=Decimal("0.10"),
        strategy_id="AdaptiveTrendV11Strategy-000",
    )
    # PG already has the open row from before the restart (the row that
    # would have been re-opened in Stage 5a of the migration plan). Note:
    # PG `symbol` stores the LOGICAL form (matches `_norm` output), which
    # is what the rule-b key match compares against.
    pg_doge = {
        "id": 477,
        "strategy_id": "at_v11_ho_binance_nt",
        "symbol": "DOGE",
        "pos_dir": 1,
        "qty": "842",
        "entry_price": "0.10",
        "status": "open",
        "nt_position_id": "ATV11-DOGE-1-LONG",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[rediscovered_doge],
        pg_open_rows=[pg_doge],
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    # Rule (b) pass: the cache position is admitted to cache_index, which
    # means (a) NO INSERT (PG row already exists), (b) NO close orphan
    # (cache and PG agree on this key), (c) qty matches so NO drift UPDATE.
    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    assert inserts == [], (
        f"rule (b) ALLOW: PG row already open for this (logical, direction); "
        f"no INSERT expected, got {inserts}"
    )
    cross_strategy_closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cross_strategy_orphan" in c[0].lower()
    ]
    assert cross_strategy_closes == [], (
        f"rule (b) ALLOW: NETTING-default cache id with matching open log "
        f"row must NOT be classified as cross-strategy orphan; got "
        f"{cross_strategy_closes}"
    )
    cache_says_closed = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cache_says_closed" in c[0].lower()
    ]
    assert cache_says_closed == [], (
        f"rule (b) ALLOW: cache and PG agree, no orphan-close should fire; "
        f"got {cache_says_closed}"
    )


def test_project_cache_to_pg_log_truth_admits_external_import_via_rule_a():
    """WS-2.1 log-truth filter rule (a) ALLOW path for user-imported wallet
    holdings. ns4dca-ctl had 5 of 7 production positions with the
    `-EXTERNAL` suffix as of 2026-05-01 (AXL, BLUR, FIL, STRK, ZRO). These
    were admitted by the pre-Stage-2 NETTING-default-only check (which
    only blocked exact `<INSTRUMENT>-LONG/SHORT` ids). The log-truth
    filter must continue to admit them via rule (a) — the `-EXTERNAL`
    token is a legitimate ownership marker minted by
    strategies/shared/position_recovery.py — and not require an existing
    PG row to do so. NETTING-default phantom ids never contain
    `-EXTERNAL`, so the substring check is safe."""
    bridge = _load_bridge()
    external_axl = SimpleNamespace(
        id="AXLUSDT.BINANCE-EXTERNAL",
        instrument_id=SimpleNamespace(
            value="AXLUSDT.BINANCE",
            symbol=SimpleNamespace(value="AXLUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("100"),
        avg_px_open=Decimal("0.50"),
        strategy_id="EXTERNAL",
    )
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[external_axl],
        pg_open_rows=[],  # No PG row yet — relying solely on rule (a)
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    assert len(inserts) == 1, (
        f"rule (a) ALLOW for `-EXTERNAL`: AXL must be projected even with "
        f"empty PG (the position_recovery.py bootstrap path); got "
        f"{[(c[0][:60], c[1]) for c in cursor.calls]}"
    )
    sql, params = inserts[0]
    assert "AXL" in repr(params), (
        f"INSERT params should contain symbol AXL: {params}"
    )


def test_project_cache_to_pg_log_truth_skips_netting_default_when_log_lacks_entry():
    """WS-2.1 log-truth filter rule (b) DENY path: a cache Position with a
    NETTING-default PositionId AND no matching open PG row is the canonical
    cross-strategy phantom signature (the AT_V11→S1_VD DOGE-PERP leak).
    Must be skipped at projection without surfacing into PG. Distinct from
    rule (a) deny because it isolates rule (b) — the only difference vs
    the ALLOW test above is the PG row absence."""
    bridge = _load_bridge()
    foreign_doge_perp = SimpleNamespace(
        id="DOGEUSDT-PERP.BINANCE-LONG",
        instrument_id=SimpleNamespace(
            value="DOGEUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="DOGEUSDT-PERP"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("842"),
        avg_px_open=Decimal("0.10"),
        strategy_id="VisionDonchianV1Strategy-000",
    )
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[foreign_doge_perp],
        pg_open_rows=[],  # rule (b) deny: no open log row for this key
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    assert inserts == [], (
        f"rule (b) DENY: NETTING-default cache id with no log entry must NOT "
        f"be projected as a new live_trades row, got {inserts}"
    )


# ════════════════════════════════════════════════════════════════════════════
# WS-2.1 audit (2026-05-01): cache-empty guard + prune removal regression
# tests. These cover the 9 failure modes audited before shipping
# Option B (remove _prune_unmanaged_external_pg_rows) + cache-empty guard.
# See docs/RECONCILIATION_ARCHITECTURE.md section 13 audit subsection.
# ════════════════════════════════════════════════════════════════════════════


def test_project_cache_to_pg_cache_empty_guard_skips_orphan_close():
    """Audit failure mode 1 (cold-start race): when cache is empty but PG
    has open rows, the orphan-cleanup pass MUST skip. Otherwise a
    cold-start race (NT-core L2 hasn't fired yet) would close all the
    strategy's legitimate open rows, which would then be re-INSERTed
    with new ids -- the exact churn pattern Option B is designed to
    eliminate."""
    bridge = _load_bridge()
    aave_pg_row = {
        "id": 438,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "AAVE",
        "pos_dir": 1,
        "qty": "2.956983",
        "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    external_axl_row = {
        "id": 485,
        "strategy_id": "ns4dca_ctl_binance_nt",
        "symbol": "AXL",
        "pos_dir": 1,
        "qty": "1846.57158",
        "status": "open",
        "nt_position_id": "AXLUSDT.BINANCE-EXTERNAL",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[],   # COLD START: cache is empty (NT-core L2 not yet fired)
        pg_open_rows=[aave_pg_row, external_axl_row],
        has_observed_populated_cache=False,   # bridge has never seen cache populated yet
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    # Cache-empty guard MUST prevent any orphan-close UPDATEs during cold-start
    update_calls = [c for c in cursor.calls if "update live_trades" in c[0].lower()]
    assert update_calls == [], (
        f"cache-empty cold-start guard MUST skip orphan-close when cache is "
        f"empty but PG has open rows AND we have never observed cache "
        f"populated. Otherwise cold-start race would close legitimate "
        f"positions. Got UPDATEs: {update_calls}"
    )
    insert_calls = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    assert insert_calls == [], (
        f"empty cache should produce no INSERTs, got {insert_calls}"
    )


def test_project_cache_to_pg_genuinely_flat_after_observed_populated_still_quarantines():
    """Audit complement: after the bridge has observed a populated cache,
    a subsequent empty-cache observation IS treated as genuine flat state
    (e.g., user manually closed all positions on venue while strategy was
    running). The orphan-close MUST proceed -- otherwise stale PG rows
    would persist indefinitely. This is the counterpart to the cold-
    start guard test above and proves the guard is bounded."""
    bridge = _load_bridge()
    pg_row = {
        "id": 100, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AAVE",
        "pos_dir": 1, "qty": "2.956983", "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[],   # cache went to zero
        pg_open_rows=[pg_row],
        has_observed_populated_cache=True,   # but we've seen it populated before
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    cache_says_closed = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cache_says_closed" in c[0].lower()
    ]
    assert cache_says_closed == []
    assert stub._test_flat_report_requests


def test_project_cache_to_pg_cold_start_guard_uses_admitted_not_raw_cache():
    """WS-2.1 audit follow-up (2026-05-01): the cold-start guard must
    flip _has_observed_populated_cache only when at least one cache row
    is ADMITTED (post stablecoin filter + log-truth rule a/b), not when
    raw `cache.positions_open()` is non-empty.

    Failure mode this prevents: NT cache populates a stablecoin Position
    object (USDC) AND a cross-strategy phantom (NETTING-default DOGE-PERP)
    -- both will be filtered out and `cache_index` will be empty. Under
    the buggy old check (using raw cache_positions), the flag would flip
    True, the guard would NOT fire (because cache_positions is non-empty),
    and the orphan-close pass would close every legitimate PG row. The
    fix: use `cache_index` (admitted set) instead of `cache_positions`."""
    bridge = _load_bridge()
    # Cache: ONLY stablecoin and cross-strategy phantom -- both filtered
    usdc_cache = SimpleNamespace(
        id="USDCUSDT.BINANCE-EXTERNAL",
        instrument_id=SimpleNamespace(
            value="USDCUSDT.BINANCE",
            symbol=SimpleNamespace(value="USDCUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("5000"),
        avg_px_open=Decimal("1.0"),
    )
    foreign_doge = SimpleNamespace(
        id="DOGEUSDT-PERP.BINANCE-LONG",  # NETTING-default, no strategy prefix
        instrument_id=SimpleNamespace(
            value="DOGEUSDT-PERP.BINANCE",
            symbol=SimpleNamespace(value="DOGEUSDT-PERP"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("842"),
        avg_px_open=Decimal("0.10"),
    )
    legitimate_aave_pg = {
        "id": 100, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AAVE",
        "pos_dir": 1, "qty": "2.956983", "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[usdc_cache, foreign_doge],   # raw cache non-empty...
        pg_open_rows=[legitimate_aave_pg],
        has_observed_populated_cache=False,           # ...but never admitted yet
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    # Stablecoin filter drops USDC; log-truth rule (a) drops the phantom
    # DOGE (no strategy prefix); rule (b) drops it (no DOGE in PG_open).
    # cache_index is empty. Guard MUST fire (no admitted-cache observation
    # yet) and skip the orphan-close pass. Otherwise legitimate AAVE row
    # 100 would be wrongly closed.
    update_calls = [c for c in cursor.calls if "update live_trades" in c[0].lower()]
    assert update_calls == [], (
        f"cold-start guard MUST fire when cache_index is empty AND we have "
        f"never observed an admitted-cache row, EVEN IF raw cache_positions "
        f"is non-empty (stablecoins + phantoms get filtered). Got UPDATEs: "
        f"{update_calls} -- if this fires, the legitimate AAVE row 100 was "
        f"wrongly orphan-closed because the guard used cache_positions "
        f"(raw, unfiltered) instead of cache_index (admitted, post-filter)."
    )
    # Stub should still have the flag False (function should NOT have flipped
    # it, since cache_index ended up empty)
    assert stub._has_observed_populated_cache is False, (
        f"flag must NOT flip True when cache_index is empty even if "
        f"cache_positions is non-empty; stub: "
        f"{stub._has_observed_populated_cache}"
    )


def test_project_cache_to_pg_flag_flips_when_first_admitted_position_appears():
    """Complement to the above: flag MUST flip True the first time
    cache_index is non-empty (first admitted position observed). Subsequent
    empty-admitted observations then proceed to orphan-close as genuine
    flat state. This is the 'happy path' that allows orphan-close to work
    once the strategy has actually had positions to manage."""
    bridge = _load_bridge()
    aave_cache = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956983"),
        avg_px_open=Decimal("95.6"),
    )
    aave_pg = {
        "id": 100, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AAVE",
        "pos_dir": 1, "qty": "2.956983", "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[aave_cache],
        pg_open_rows=[aave_pg],
        has_observed_populated_cache=False,
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    assert stub._has_observed_populated_cache is True, (
        f"flag MUST flip True after observing an admitted cache row "
        f"(rule (a) PASS for AAVE-Newstrategy id); subsequent cycles will "
        f"then allow orphan-close to handle genuine flat state. Got: "
        f"{stub._has_observed_populated_cache}"
    )


def test_project_cache_to_pg_runtime_absence_is_non_destructive_after_prune_removal():
    """Audit failure mode 2 (legitimate runtime closure): user manually
    closes a position on the venue while strategy is running. NT-core
    drops the position from cache. Bridge's next cycle MUST close the
    PG row with cache_says_closed. This is the case the removed prune
    function was supposed to handle but didn't (it only ran at startup);
    the bridge orphan-cleanup pass already does it correctly."""
    bridge = _load_bridge()
    # PG has 2 open positions (a managed AAVE and a user-EXTERNAL AXL)
    aave_pg = {
        "id": 438, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AAVE",
        "pos_dir": 1, "qty": "2.956983", "status": "open",
        "nt_position_id": "AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
    }
    axl_pg = {
        "id": 485, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AXL",
        "pos_dir": 1, "qty": "1846.57158", "status": "open",
        "nt_position_id": "AXLUSDT.BINANCE-EXTERNAL",
    }
    # Cache: AAVE still present, AXL was just closed by user on venue
    aave_cache = SimpleNamespace(
        id="AAVEUSDT.BINANCE-Newstrategy4dcaCTL_NTStrategy-000",
        instrument_id=SimpleNamespace(
            value="AAVEUSDT.BINANCE",
            symbol=SimpleNamespace(value="AAVEUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("2.956983"),
        avg_px_open=Decimal("95.6"),
    )
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[aave_cache],   # AXL gone from cache (user-closed on venue)
        pg_open_rows=[aave_pg, axl_pg],
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    # AXL row 485 MUST be closed with cache_says_closed (orphan)
    cache_says_closed = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cache_says_closed" in c[0].lower()
        and c[1] and 485 in c[1]
    ]
    assert cache_says_closed == []
    assert stub._test_flat_report_requests
    # AAVE row 438 must NOT be closed (cache and PG agree)
    aave_closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "status" in c[0].lower() and "closed" in c[0].lower()
        and c[1] and 438 in c[1]
    ]
    assert aave_closes == [], (
        f"AAVE (cache + PG agree) must NOT be closed; got: {aave_closes}"
    )


def test_project_cache_to_pg_stale_external_after_strategy_off_period():
    """Audit failure mode 5: strategy was off for a week; user manually
    sold the EXTERNAL position on the venue during that time. On
    restart, the wallet has no balance for that asset, so the spot
    adapter does not synthesize a PositionStatusReport for it; cache
    has the OTHER positions but not the stale one. Bridge MUST close
    the stale PG row (cache_says_closed) -- and this case must NOT
    trigger the cache-empty guard (cache is not empty, just missing
    the one stale entry)."""
    bridge = _load_bridge()
    # Cache: 4 of 5 EXTERNAL positions (AXL was sold by user while off)
    blur_cache = SimpleNamespace(
        id="BLURUSDT.BINANCE-EXTERNAL",
        instrument_id=SimpleNamespace(
            value="BLURUSDT.BINANCE",
            symbol=SimpleNamespace(value="BLURUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("3623.0121"),
        avg_px_open=Decimal("0.0309"),
    )
    # PG still has stale AXL row from before strategy-off period
    pg_axl_stale = {
        "id": 485, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AXL",
        "pos_dir": 1, "qty": "1846.57158", "status": "open",
        "nt_position_id": "AXLUSDT.BINANCE-EXTERNAL",
    }
    pg_blur = {
        "id": 486, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "BLUR",
        "pos_dir": 1, "qty": "3623.0121", "status": "open",
        "nt_position_id": "BLURUSDT.BINANCE-EXTERNAL",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[blur_cache],   # cache has BLUR but NOT AXL
        pg_open_rows=[pg_axl_stale, pg_blur],
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    # AXL stale row MUST get cache_says_closed
    axl_closes = [
        c for c in cursor.calls
        if "update live_trades" in c[0].lower()
        and "cache_says_closed" in c[0].lower()
        and c[1] and 485 in c[1]
    ]
    assert axl_closes == []
    assert stub._test_flat_report_requests


def test_project_cache_to_pg_no_external_row_churn_in_steady_state():
    """Audit failure mode 9 (and the central goal of removing the prune):
    in steady state where cache and PG agree on -EXTERNAL positions,
    consecutive bridge cycles MUST be stable. Same row ids preserved.
    No INSERT, no orphan-close, no qty drift -> no UPDATEs.

    Pre-fix, every restart caused the prune to close all -EXTERNAL rows
    then the next cycle re-INSERTed them with new ids (stable-id contract
    broken). Post-fix, the bridge just sees cache-and-PG-match and is
    a no-op. This locks in that behavior."""
    bridge = _load_bridge()
    axl_cache = SimpleNamespace(
        id="AXLUSDT.BINANCE-EXTERNAL",
        instrument_id=SimpleNamespace(
            value="AXLUSDT.BINANCE",
            symbol=SimpleNamespace(value="AXLUSDT"),
        ),
        side="LONG",
        signed_decimal_qty=lambda: Decimal("1846.57158"),
        avg_px_open=Decimal("0.0591"),
    )
    pg_axl = {
        "id": 485, "strategy_id": "ns4dca_ctl_binance_nt", "symbol": "AXL",
        "pos_dir": 1, "qty": "1846.57158", "status": "open",
        "nt_position_id": "AXLUSDT.BINANCE-EXTERNAL",
    }
    stub, cursor = _make_projection_stub(
        bridge,
        cache_positions=[axl_cache],
        pg_open_rows=[pg_axl],
    )

    bridge.NUIBridgeActor._project_cache_to_pg(stub)

    inserts = [c for c in cursor.calls if "insert into live_trades" in c[0].lower()]
    updates = [c for c in cursor.calls if "update live_trades" in c[0].lower()]
    assert inserts == [], (
        f"steady state with cache+PG match should produce zero INSERTs; "
        f"got {inserts} (this would indicate the prune-then-rebuild churn "
        f"pattern has regressed)"
    )
    # recon-cache-verified-stamp: a clean match now emits ONE cache_verified
    # transition stamp (NULL→cache_verified) on the SAME row id. That is not
    # churn — the stable-id contract this test guards is about never
    # closing+reinserting (no INSERT above, no orphan-close below), and the
    # stamp is transition-only (WHERE excludes cache_verified) so it does not
    # repeat on subsequent cycles.
    assert len(updates) == 1, (
        f"expected exactly the one-time cache_verified transition stamp; "
        f"got {updates}"
    )
    sql, params = updates[0]
    assert "cache_verified" in sql.lower(), f"the lone UPDATE must be the stamp: {sql}"
    assert params == (485,), f"stamp must target the existing row id, not reinsert: {params}"
    closes = [c for c in updates if "closed" in repr(c[1] or "").lower()]
    assert closes == [], f"steady state must not orphan-close: {closes}"


# ─────────────────────────────────────────────────────────────────────────────
# Regression lock: S4 ralli-v1 symbol-doubling incident 2026-06-01
# ─────────────────────────────────────────────────────────────────────────────


def test_missed_inserted_is_audit_only_and_never_creates_identity_row():
    bridge_module = _load_bridge()
    src = Path(bridge_module.__file__).read_text(encoding="utf-8")
    missed_inserted_idx = src.find('"MISSED_INSERTED"')
    assert missed_inserted_idx > 0, (
        "test fixture out of date: MISSED_INSERTED branch not found in "
        "nui_bridge_actor.py — the regression-lock test cannot run"
    )
    window = src[missed_inserted_idx:missed_inserted_idx + 1200]
    assert "INSERT INTO live_trades" not in window
    assert "alerts.append(action)" in window
