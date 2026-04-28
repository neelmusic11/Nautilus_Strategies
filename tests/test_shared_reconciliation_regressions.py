from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace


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


def test_bridge_skips_spot_short_positionchange_pg_mutation():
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

    assert cursor.calls == []
