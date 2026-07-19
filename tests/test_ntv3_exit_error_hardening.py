from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_strategy_module(name: str, rel_path: str):
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _symbol_value(value: str):
    return SimpleNamespace(value=value)


class _OrderFactory:
    def __init__(self):
        self.calls = []

    def market(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(client_order_id=SimpleNamespace(value="O-EXIT-1"))


def _close_stub(module, *, strategy_id: str, positions_open):
    submitted = []
    factory = _OrderFactory()
    strategy = SimpleNamespace(
        id=strategy_id,
        cfg=SimpleNamespace(venue="BINANCE"),
        cache=SimpleNamespace(positions_open=positions_open),
        order_factory=factory,
        register_pending_exit=lambda coid, symbol: None,
        submit_order=lambda order, **kwargs: submitted.append((order, kwargs)),
        _positions={"BTC": 1.0},
        _peak={"BTC": 1.0},
        _entry_ts={"BTC": 1},
    )
    return strategy, factory, submitted


def test_s3_close_uses_only_strategy_owned_position_for_instrument():
    module = _load_strategy_module(
        "s3_exit_hardening",
        "strategies/S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py",
    )
    calls = []
    own_position = SimpleNamespace(
        id=SimpleNamespace(value="S3-MACHETE-BTCUSDT-PERP-1-LONG"),
        quantity=2,
    )
    foreign_position = SimpleNamespace(
        id=SimpleNamespace(value="S8-ELLIOT-BTCUSDT-PERP-1-LONG"),
        quantity=99,
    )

    def positions_open(**kwargs):
        calls.append(kwargs)
        if kwargs.get("strategy_id") == "S3-TEST":
            return [own_position]
        return [foreign_position]

    strategy, factory, submitted = _close_stub(
        module,
        strategy_id="S3-TEST",
        positions_open=positions_open,
    )

    module.MacheteV8b_NT._close_position(strategy, "BTC", SimpleNamespace(), reason="test")

    assert calls == [{
        "strategy_id": "S3-TEST",
        "instrument_id": module.InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
    }]
    assert factory.calls[0]["quantity"] == own_position.quantity
    assert submitted[0][1]["position_id"] is own_position.id


def test_s8_close_uses_only_strategy_owned_position_for_instrument():
    module = _load_strategy_module(
        "s8_exit_hardening",
        "strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py",
    )
    calls = []
    own_position = SimpleNamespace(
        id=SimpleNamespace(value="S8-ELLIOT-BTCUSDT-PERP-1-LONG"),
        quantity=3,
    )
    foreign_position = SimpleNamespace(
        id=SimpleNamespace(value="S3-MACHETE-BTCUSDT-PERP-1-LONG"),
        quantity=88,
    )

    def positions_open(**kwargs):
        calls.append(kwargs)
        if kwargs.get("strategy_id") == "S8-TEST":
            return [own_position]
        return [foreign_position]

    strategy, factory, submitted = _close_stub(
        module,
        strategy_id="S8-TEST",
        positions_open=positions_open,
    )

    module.ElliotV5HO_NT._close_position(
        strategy,
        "BTC",
        SimpleNamespace(),
        reason="test",
    )

    assert calls == [{
        "strategy_id": "S8-TEST",
        "instrument_id": module.InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
    }]
    assert factory.calls[0]["quantity"] == own_position.quantity
    assert submitted[0][1]["position_id"] is own_position.id


def test_bridge_keeps_mark_subscription_when_unsubscribe_is_unsupported():
    bridge = importlib.import_module("strategies.shared.nui_bridge_actor")
    iid = bridge.InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
    calls = []
    stub = SimpleNamespace(
        cache=SimpleNamespace(positions_open=lambda: []),
        _mark_subscribed={iid},
        _funding_subscribed=set(),
        _status_subscribed=set(),
        _quote_last_notify_ns={},
        _trade_last_notify_ns={},
        _index_last_notify_ns={},
        config=SimpleNamespace(enable_instrument_status_subscriptions=False),
        log=SimpleNamespace(debug=lambda *args, **kwargs: None),
        unsubscribe_mark_prices=lambda instrument_id: calls.append(("mark", instrument_id)),
        unsubscribe_funding_rates=lambda instrument_id: calls.append(("funding", instrument_id)),
        unsubscribe_quote_ticks=lambda instrument_id: calls.append(("quotes", instrument_id)),
        unsubscribe_trade_ticks=lambda instrument_id: calls.append(("trades", instrument_id)),
        unsubscribe_data=lambda *args, **kwargs: calls.append(("data", args, kwargs)),
        unsubscribe_instrument_status=lambda instrument_id: calls.append(("status", instrument_id)),
    )

    bridge.NUIBridgeActor._maybe_unsubscribe_instrument_data(stub, iid)

    assert ("mark", iid) not in calls
    assert iid in stub._mark_subscribed


def test_live_strategies_declare_cancel_rejected_handler_for_preflight():
    preflight = importlib.import_module("strategies.shared.lifecycle_preflight")
    strategy_files = [
        ROOT / "strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py",
        ROOT / "strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py",
        ROOT / "strategies/S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py",
        ROOT / "strategies/S4/S4_RalliV1_Binance/RalliV1_NT.py",
        ROOT / "strategies/S5/S5_ElliotV5HO_30m_Binance/ElliotV5HO_30m_NT.py",
        ROOT / "strategies/S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py",
    ]

    warnings = {
        path.name: preflight.assert_lifecycle_handlers(path)
        for path in strategy_files
    }

    assert all(
        "on_order_cancel_rejected" not in warning
        for path_warnings in warnings.values()
        for warning in path_warnings
    )
