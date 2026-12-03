from __future__ import annotations

from types import SimpleNamespace

from strategies.shared import nui_bridge_actor as nba


class _StrategyId:
    def __init__(self, value: str, *, external: bool = False):
        self.value = value
        self._external = external

    def is_external(self) -> bool:
        return self._external

    def __str__(self) -> str:
        return self.value


class _PositionOpened:
    strategy_id = _StrategyId("EXTERNAL", external=True)
    instrument_id = "NEARUSDT-PERP.BINANCE"
    position_id = "NEARUSDT-PERP.BINANCE-LONG"
    side = SimpleNamespace(name="LONG")
    entry = SimpleNamespace(name="BUY")
    quantity = "20"
    last_px = "2.0420"
    avg_px_open = "2.042"
    opening_order_id = "O-20260714-141500-NT-000-1"


class _PositionClosed:
    strategy_id = _StrategyId("EXTERNAL", external=True)
    instrument_id = "NEARUSDT-PERP.BINANCE"
    position_id = "NEARUSDT-PERP.BINANCE-LONG"
    entry = SimpleNamespace(name="BUY")
    avg_px_open = "2.042"
    avg_px_close = "2.041"
    realized_pnl = "-0.01 USDT"
    realized_return = -0.001
    duration_ns = 1000
    ts_event = 1
    opening_order_id = "O-20260714-141500-NT-S8-1"


class _PnlChange:
    def as_double(self) -> float:
        return 1.25


class _PositionAdjusted:
    strategy_id = _StrategyId("EXTERNAL", external=True)
    instrument_id = "NEARUSDT-PERP.BINANCE"
    position_id = "NEARUSDT-PERP.BINANCE-EXTERNAL"
    adjustment_type = 2
    pnl_change = _PnlChange()
    ts_event = 1
    ts_init = 1


class _Bridge:
    def __init__(self):
        self._strategy_id = "s8_elliotv5ho_5m_binance_nt"
        self._order_id_tag = "S8"
        self._pg_available = False
        self._pg_conn = None
        self.config = SimpleNamespace(oms_type="HEDGING")
        self.notifications = []
        self.funding_rows = []
        self.external_echoes = 0
        self.log = SimpleNamespace(debug=lambda *a, **k: None, info=lambda *a, **k: None)

    def _capture_nt_strategy_id(self, _event):
        return None

    def _pg_notify(self, event_type, payload):
        self.notifications.append((event_type, payload))

    def _insert_funding_adjustment(self, row):
        self.funding_rows.append(row)

    def _subscribe_instrument_data(self, _instrument_id):
        return None

    def _maybe_unsubscribe_instrument_data(self, _instrument_id):
        return None

    def _update_live_trade_close_fields(self, _event):
        return None

    def _update_live_trade_position(self, _event):
        return None

    def _request_native_execution_reconciliation(self, *, force, reason):
        return None

    def _note_external_position_echo(self, _event):
        self.external_echoes += 1

    def _core_closed_position_row(self, _event):
        return {}

    def _insert_core_closed_position_ledger(self, _row):
        return None


def test_external_position_opened_does_not_emit_trade_entry(monkeypatch):
    monkeypatch.setattr(nba, "PositionOpened", _PositionOpened)
    monkeypatch.setattr(nba, "PositionClosed", _PositionClosed)
    monkeypatch.setattr(nba, "PositionAdjusted", _PositionAdjusted)
    monkeypatch.setattr(nba, "_import_normalize_symbol", lambda: (lambda value: "NEAR"))
    bridge = _Bridge()

    nba.NUIBridgeActor._on_position_event(bridge, _PositionOpened())

    assert bridge.notifications == []
    assert bridge.external_echoes == 1


def test_external_position_closed_does_not_emit_trade_exit(monkeypatch):
    monkeypatch.setattr(nba, "PositionOpened", _PositionOpened)
    monkeypatch.setattr(nba, "PositionClosed", _PositionClosed)
    monkeypatch.setattr(nba, "PositionAdjusted", _PositionAdjusted)
    bridge = _Bridge()

    nba.NUIBridgeActor._on_position_event(bridge, _PositionClosed())

    assert bridge.notifications == []
    assert bridge.external_echoes == 1


def test_external_position_adjusted_does_not_write_or_notify(monkeypatch):
    monkeypatch.setattr(nba, "PositionOpened", _PositionOpened)
    monkeypatch.setattr(nba, "PositionClosed", _PositionClosed)
    monkeypatch.setattr(nba, "PositionAdjusted", _PositionAdjusted)
    bridge = _Bridge()

    nba.NUIBridgeActor._on_position_event(bridge, _PositionAdjusted())

    assert bridge.funding_rows == []
    assert bridge.notifications == []
    assert bridge.external_echoes == 1


def test_owned_position_opened_still_emits_trade_entry(monkeypatch):
    class OwnedOpened(_PositionOpened):
        strategy_id = _StrategyId("ElliotV5HO_NT-S8", external=False)

    monkeypatch.setattr(nba, "PositionOpened", OwnedOpened)
    monkeypatch.setattr(nba, "PositionClosed", _PositionClosed)
    monkeypatch.setattr(nba, "PositionAdjusted", _PositionAdjusted)
    monkeypatch.setattr(nba, "_import_normalize_symbol", lambda: (lambda value: "NEAR"))
    bridge = _Bridge()

    nba.NUIBridgeActor._on_position_event(bridge, OwnedOpened())

    assert [event_type for event_type, _payload in bridge.notifications] == ["TRADE_ENTRY"]
    assert bridge.external_echoes == 0


def test_owned_position_closed_projects_only_with_exact_runtime_route(monkeypatch):
    class OwnedClosed(_PositionClosed):
        strategy_id = _StrategyId("ElliotV5HO_NT-S8", external=False)
        account_id = "BINANCE-FUTURES-master"

    class _Projection:
        def __init__(self):
            self.calls = []

        def project_position_event(self, **kwargs):
            self.calls.append(kwargs)
            return []

    monkeypatch.setattr(nba, "PositionOpened", _PositionOpened)
    monkeypatch.setattr(nba, "PositionClosed", OwnedClosed)
    monkeypatch.setattr(nba, "PositionAdjusted", _PositionAdjusted)
    bridge = _Bridge()
    bridge._command_projection = _Projection()
    bridge._pg_conn = SimpleNamespace(commit=lambda: None)

    nba.NUIBridgeActor._on_position_event(bridge, OwnedClosed())

    assert bridge._command_projection.calls == [{
        "nt_position_id": "NEARUSDT-PERP.BINANCE-LONG",
        "event_type": "PositionClosed",
        "ts": 1e-9,
        "manager_strategy_id": "s8_elliotv5ho_5m_binance_nt",
        "nt_strategy_id": "ElliotV5HO_NT-S8",
        "venue": "BINANCE",
        "account_id": "BINANCE-FUTURES-master",
        "position_mode": "HEDGING",
        "instrument_id": "NEARUSDT-PERP.BINANCE",
        "opening_order_id": "O-20260714-141500-NT-S8-1",
    }]
