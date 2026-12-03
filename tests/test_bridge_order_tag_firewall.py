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


class _Cid:
    def __init__(self, value: str):
        self.value = value

    def __str__(self) -> str:
        return self.value


class _Cache:
    def order(self, _client_order_id):
        return None


class _Logger:
    def __init__(self):
        self.infos: list[str] = []
        self.debugs: list[str] = []

    def info(self, message, *args, **kwargs):
        self.infos.append(str(message))

    def debug(self, message, *args, **kwargs):
        self.debugs.append(str(message))

    def warning(self, message, *args, **kwargs):
        self.infos.append(str(message))


class _Bridge:
    def __init__(self, strategy_id: str):
        self._strategy_id = strategy_id
        self._order_id_tag = "AT"
        self._pg_available = False
        self._pg_conn = None
        self._command_projection = None
        self.cache = _Cache()
        self.log = _Logger()
        self.rows: list[dict] = []
        self.notifications: list[tuple[str, dict]] = []
        self.external_echoes = 0

    def _capture_nt_strategy_id(self, _event):
        return None

    def _insert_order_event(self, row):
        self.rows.append(row)

    def _pg_notify(self, event_type, payload):
        self.notifications.append((event_type, payload))

    def _note_external_position_echo(self, _event):
        self.external_echoes += 1

    def _is_foreign_tagged_client_order(self, client_order_id):
        return nba.NUIBridgeActor._is_foreign_tagged_client_order(self, client_order_id)

    def _skip_foreign_tagged_event(self, *, client_order_id, source):
        return nba.NUIBridgeActor._skip_foreign_tagged_event(
            self,
            client_order_id=client_order_id,
            source=source,
        )

    def _subscribe_instrument_data(self, _instrument_id):
        return None


class _TaggedOrderEvent:
    trader_id = "T"
    strategy_id = _StrategyId("AdaptiveTrendV11_NTStrategy-AT")
    instrument_id = "AAVEUSDT-PERP.BINANCE"
    client_order_id = _Cid("O-20260715-084500-NT-S3-1")
    venue_order_id = "314143018"
    account_id = "BINANCE-USDT_FUTURES-master"
    order_side = SimpleNamespace(name="BUY")
    order_type = SimpleNamespace(name="MARKET")
    quantity = "0.4"
    price = None
    trigger_price = None
    ts_event = 1
    ts_init = 1


class _PositionOpened:
    strategy_id = _StrategyId("AdaptiveTrendV11_NTStrategy-AT")
    instrument_id = "AAVEUSDT-PERP.BINANCE"
    position_id = "AAVEUSDT-PERP.BINANCE-LONG"
    side = SimpleNamespace(name="LONG")
    entry = SimpleNamespace(name="BUY")
    quantity = "0.4"
    last_px = "97.570"
    avg_px_open = "97.57"
    opening_order_id = _Cid("O-20260715-084500-NT-S3-1")


def test_bridge_drops_foreign_tagged_order_event_before_journal(monkeypatch):
    """2x2 audit: claimed instrument + foreign NT tag must not journal."""
    monkeypatch.setattr(nba, "OrderFilled", type("UnusedOrderFilled", (), {}))
    bridge = _Bridge("at_v11_ho_binance_nt")

    nba.NUIBridgeActor._on_order_event(bridge, _TaggedOrderEvent())

    assert bridge.rows == []
    assert bridge.notifications == []
    assert any("skip foreign tagged order" in m for m in bridge.log.infos)


def test_bridge_allows_own_tagged_order_event(monkeypatch):
    """2x2 audit: claimed instrument + matching NT tag still journals."""
    monkeypatch.setattr(nba, "OrderFilled", type("UnusedOrderFilled", (), {}))

    class OwnEvent(_TaggedOrderEvent):
        client_order_id = _Cid("O-20260715-084500-NT-AT-1")

    bridge = _Bridge("at_v11_ho_binance_nt")

    nba.NUIBridgeActor._on_order_event(bridge, OwnEvent())

    assert [row["client_order_id"] for row in bridge.rows] == ["O-20260715-084500-NT-AT-1"]
    assert [event_type for event_type, _payload in bridge.notifications] == ["ORDER_EVENT"]


def test_bridge_allows_legacy_untagged_order_event(monkeypatch):
    """Adversarial audit: legacy/manual IDs are not dropped by the tag firewall."""
    monkeypatch.setattr(nba, "OrderFilled", type("UnusedOrderFilled", (), {}))

    class LegacyEvent(_TaggedOrderEvent):
        client_order_id = _Cid("manual-order-123")

    bridge = _Bridge("at_v11_ho_binance_nt")

    nba.NUIBridgeActor._on_order_event(bridge, LegacyEvent())

    assert [row["client_order_id"] for row in bridge.rows] == ["manual-order-123"]


def test_bridge_drops_foreign_tagged_position_entry_before_telegram(monkeypatch):
    """2x2 audit: claimed position with foreign opening order must not notify."""
    monkeypatch.setattr(nba, "PositionOpened", _PositionOpened)
    monkeypatch.setattr(nba, "PositionChanged", type("PositionChanged", (), {}))
    monkeypatch.setattr(nba, "PositionClosed", type("PositionClosed", (), {}))
    monkeypatch.setattr(nba, "PositionAdjusted", type("PositionAdjusted", (), {}))
    bridge = _Bridge("at_v11_ho_binance_nt")

    nba.NUIBridgeActor._on_position_event(bridge, _PositionOpened())

    assert bridge.notifications == []
    assert bridge.external_echoes == 1


def test_bridge_allows_own_tagged_position_entry(monkeypatch):
    monkeypatch.setattr(nba, "PositionOpened", _PositionOpened)
    monkeypatch.setattr(nba, "PositionChanged", type("PositionChanged", (), {}))
    monkeypatch.setattr(nba, "PositionClosed", type("PositionClosed", (), {}))
    monkeypatch.setattr(nba, "PositionAdjusted", type("PositionAdjusted", (), {}))
    monkeypatch.setattr(nba, "_import_normalize_symbol", lambda: (lambda value: "AAVE"))

    class OwnOpened(_PositionOpened):
        opening_order_id = _Cid("O-20260715-084500-NT-AT-1")

    bridge = _Bridge("at_v11_ho_binance_nt")

    nba.NUIBridgeActor._on_position_event(bridge, OwnOpened())

    assert [event_type for event_type, _payload in bridge.notifications] == ["TRADE_ENTRY"]
