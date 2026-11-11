"""Phase 3 bridge evidence stays exact, immutable, and fail-open."""
from __future__ import annotations

import json
from decimal import Decimal
from types import MethodType, SimpleNamespace

import pytest

from nautilus_trader.adapters.binance.futures.types import (
    BinanceFuturesMarkPriceUpdate,
)
from nautilus_trader.model.enums import (
    AccountType,
    LiquiditySide,
    OrderSide,
    OrderType,
    PositionAdjustmentType,
)
from nautilus_trader.model.events.account import AccountState
from nautilus_trader.model.events.position import PositionAdjusted
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientOrderId,
    InstrumentId,
    PositionId,
    StrategyId,
    TraderId,
)
from nautilus_trader.model.objects import AccountBalance, Currency, Money, Price
from nautilus_trader.core.uuid import UUID4

from strategies.shared import nui_bridge_actor as bridge_module
from strategies.shared.tests._fixtures import make_order_denied, make_order_filled


class _LossyMoney:
    currency = Currency.from_str("USDT")

    def as_double(self):
        return 0.1

    def as_decimal(self):
        return Decimal("0.100000000000000001")


def test_legacy_money_value_keeps_as_double_compatibility_order():
    assert bridge_module._money_value(_LossyMoney()) == "0.1"


@pytest.mark.parametrize(
    "value",
    [
        0.1,
        SimpleNamespace(as_decimal=lambda: 0.1),
        True,
    ],
)
def test_authoritative_exact_decimal_rejects_float_and_boolean_paths(value):
    with pytest.raises((TypeError, ValueError)):
        bridge_module._exact_decimal(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("0.100000000000000001"), Decimal("0.100000000000000001")),
        ("0.100000000000000001", Decimal("0.100000000000000001")),
        (7, Decimal("7")),
    ],
)
def test_authoritative_exact_decimal_accepts_only_exact_types(value, expected):
    assert bridge_module._exact_decimal(value) == expected


def test_fill_evidence_uses_exact_ids_native_side_and_proven_base_fee_price():
    event = SimpleNamespace(
        trade_id="trade-77",
        position_id="BTCUSDT-PERP.BINANCE-LONG",
        venue_order_id="venue-42",
        commission=SimpleNamespace(
            currency=Currency.from_str("BTC"),
            as_decimal=lambda: Decimal("0.000000019876543210"),
            as_double=lambda: 0.000000019876543210,
        ),
        currency=Currency.from_str("USDT"),
        last_px=SimpleNamespace(as_decimal=lambda: Decimal("61234.123456789")),
        ts_event=1_799_999_999_123_456_789,
    )
    instrument = SimpleNamespace(
        base_currency=Currency.from_str("BTC"),
        quote_currency=Currency.from_str("USDT"),
    )

    evidence = bridge_module._order_fill_evidence(event, instrument)

    assert evidence["venue_trade_id"] == "trade-77"
    assert evidence["venue_fill_id"] is None
    assert evidence["venue_event_id"] is None
    assert evidence["position_id"] == "BTCUSDT-PERP.BINANCE-LONG"
    assert evidence["venue_position_id"] == "BTCUSDT-PERP.BINANCE-LONG"
    assert evidence["position_side"] == "LONG"
    assert evidence["commission_amount"] == Decimal("0.000000019876543210")
    assert evidence["commission_asset"] == "BTC"
    assert evidence["commission_currency"] == "USDT"
    assert evidence["fee_price"] == Decimal("61234.123456789")
    assert evidence["fee_price_source"] == "ORDER_FILL_LAST_PRICE"
    assert evidence["fee_price_at"].isoformat() == "2027-01-15T07:59:59.123456+00:00"

    enforce_evidence = bridge_module._order_fill_evidence(
        event,
        instrument,
        reservation_enforce=True,
    )
    assert enforce_evidence["venue_trade_id"] == "trade-77"
    assert enforce_evidence["venue_fill_id"] == "trade-77"


def test_fill_evidence_never_fabricates_unrelated_fee_asset_conversion():
    event = SimpleNamespace(
        trade_id="trade-78",
        position_id="BTCUSDT-PERP.BINANCE-SHORT",
        venue_order_id="venue-43",
        commission=SimpleNamespace(
            currency=Currency.from_str("BNB"),
            as_decimal=lambda: Decimal("0.00001"),
        ),
        currency=Currency.from_str("USDT"),
        last_px=SimpleNamespace(as_decimal=lambda: Decimal("61234")),
        ts_event=1_799_999_999_000_000_000,
    )
    instrument = SimpleNamespace(
        base_currency=Currency.from_str("BTC"),
        quote_currency=Currency.from_str("USDT"),
    )

    evidence = bridge_module._order_fill_evidence(event, instrument)

    assert evidence["position_side"] == "SHORT"
    assert evidence["fee_price"] is None
    assert evidence["fee_price_source"] is None
    assert evidence["fee_price_at"] is None


def test_exit_fill_preserves_native_position_identity_with_distinct_client_order_id(
    monkeypatch,
):
    calls = []
    monkeypatch.setattr(
        bridge_module,
        "_import_record_order_fill_evidence",
        lambda: lambda connection, **kwargs: calls.append((connection, kwargs)) or True,
    )
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(autocommit=True),
        _strategy_id="S3",
        _last_seen_nt_strategy_id=None,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        config=SimpleNamespace(account_type="futures", oms_type="HEDGING"),
        cache=SimpleNamespace(
            order=lambda client_order_id: None,
            instrument=lambda instrument_id: None,
        ),
        _insert_order_event=lambda row: 992,
        _record_order_fill_evidence=None,
        _command_projection=None,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    actor._record_order_fill_evidence = MethodType(
        bridge_module.NUIBridgeActor._record_order_fill_evidence,
        actor,
    )
    opening_client_order_id = "ENTRY-S3-001"
    exit_client_order_id = "EXIT-S3-991"
    event = make_order_filled(
        order_side=OrderSide.SELL,
        client_order_id=ClientOrderId(exit_client_order_id),
        position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"),
        ts_event=1_799_999_999_000_000_000,
    )

    assert opening_client_order_id != str(event.client_order_id)
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    bridge_module.NUIBridgeActor._on_order_event(actor, event)
    assert len(calls) == 1
    evidence = calls[0][1]
    assert evidence["order_event_id"] == 992
    assert evidence["client_order_id"] == exit_client_order_id
    assert evidence["position_id"] == "BTCUSDT-PERP.BINANCE-LONG"
    assert evidence["venue_position_id"] == "BTCUSDT-PERP.BINANCE-LONG"
    assert evidence["position_side"] == "LONG"


def test_bridge_advances_reservation_only_after_protected_fill_evidence(monkeypatch):
    calls = []
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(("lifecycle", kwargs)) or True,
    )
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(autocommit=True),
        _strategy_id="s3_machete_v8b_binance_nt",
        _last_seen_nt_strategy_id=None,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        config=SimpleNamespace(account_type="futures", oms_type="HEDGING"),
        cache=SimpleNamespace(
            order=lambda client_order_id: None,
            instrument=lambda instrument_id: None,
        ),
        _insert_order_event=lambda row: calls.append(("legacy_insert", row)) or 778,
        _insert_reservation_lifecycle_event=lambda reservation_id, row: calls.append(
            ("protected_insert", (reservation_id, row))
        )
        or 888,
        _record_order_fill_evidence=lambda **kwargs: calls.append(("evidence", kwargs)) or True,
        _command_projection=None,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    event = make_order_filled(
        ts_event=1_799_999_999_000_000_000,
        reconciliation=False,
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert [kind for kind, _ in calls] == [
        "protected_insert",
        "evidence",
        "lifecycle",
    ]
    lifecycle = calls[2][1]
    assert lifecycle["strategy_id"] == "s3_machete_v8b_binance_nt"
    assert lifecycle["event"] is event
    assert lifecycle["event_type"] == "FILLED"
    assert lifecycle["durable_event_id"] == 888
    assert lifecycle["event"].reconciliation is False
    assert calls[1][1]["reservation_enforce"] is True


def test_enforce_fill_protected_writers_keep_native_decimal_precision(monkeypatch):
    class _ExactNumber:
        def __init__(self, value):
            self.value = Decimal(value)

        def as_decimal(self):
            return self.value

        def __float__(self):
            raise AssertionError("enforce fill must not call float")

    class _ExactCommission(_ExactNumber):
        currency = Currency.from_str("USDT")

        def as_double(self):
            raise AssertionError("enforce fill must not call as_double")

    class _ExactFill:
        pass

    exact_qty = Decimal("0.123456789012345678")
    exact_px = Decimal("61234.123456789012345678")
    exact_commission = Decimal("0.000000000000000123")
    event = _ExactFill()
    event.trader_id = TraderId("TESTER-000")
    event.strategy_id = StrategyId("S3-NT-001")
    event.instrument_id = InstrumentId.from_str("BTCUSDT-PERP.BINANCE")
    event.client_order_id = ClientOrderId("ENTRY-S3-001")
    event.venue_order_id = "9001"
    event.account_id = AccountId("BINANCE-FUTURES-master")
    event.trade_id = "fill-exact-1"
    event.position_id = PositionId("BTCUSDT-PERP.BINANCE-LONG")
    event.order_side = OrderSide.BUY
    event.order_type = OrderType.MARKET
    event.last_qty = _ExactNumber(exact_qty)
    event.last_px = _ExactNumber(exact_px)
    event.currency = Currency.from_str("USDT")
    event.commission = _ExactCommission(exact_commission)
    event.liquidity_side = LiquiditySide.TAKER
    event.reconciliation = False
    event.ts_event = 1_799_999_999_000_000_000
    event.ts_init = 1_799_999_999_000_000_001

    calls = []
    evidence_calls = []
    instrument = SimpleNamespace(
        base_currency=Currency.from_str("BTC"),
        quote_currency=Currency.from_str("USDT"),
    )
    monkeypatch.setattr(bridge_module, "OrderFilled", _ExactFill)
    monkeypatch.setitem(bridge_module._ORDER_EVENT_TYPE_MAP, _ExactFill, "FILLED")
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
    )
    monkeypatch.setattr(
        bridge_module,
        "_import_record_order_fill_evidence",
        lambda: lambda connection, **kwargs: evidence_calls.append(kwargs) or True,
    )
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(("lifecycle", kwargs)) or True,
    )
    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=True,
        _pg_conn=object(),
        _strategy_id="s3_machete_v8b_binance_nt",
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        config=SimpleNamespace(account_type="futures", oms_type="HEDGING"),
        cache=SimpleNamespace(
            order=lambda client_order_id: None,
            instrument=lambda instrument_id: instrument,
        ),
        _insert_reservation_lifecycle_event=lambda reservation_id, row: calls.append(
            ("protected_insert", (reservation_id, row.copy())),
        )
        or 888,
        _record_order_fill_evidence=None,
        _command_projection=None,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
        ),
    )
    actor._record_order_fill_evidence = MethodType(
        bridge_module.NUIBridgeActor._record_order_fill_evidence,
        actor,
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert [kind for kind, _ in calls] == ["protected_insert", "lifecycle"]
    protected_row = calls[0][1][1]
    assert not isinstance(protected_row["last_qty"], float)
    assert not isinstance(protected_row["last_px"], float)
    assert not isinstance(protected_row["commission"], float)
    assert Decimal(str(protected_row["last_qty"])) == exact_qty
    assert Decimal(str(protected_row["last_px"])) == exact_px
    assert Decimal(str(protected_row["commission"])) == exact_commission
    assert evidence_calls[0]["commission_amount"] == exact_commission
    assert bridge_module._exact_decimal(calls[1][1]["event"].last_qty) == exact_qty


_DURABLE_RECONCILIATION_FILL_FIELDS = (
    "id",
    "pool_key",
    "epoch_id",
    "event_type",
    "trader_id",
    "strategy_id",
    "client_order_id",
    "instrument_id",
    "venue_order_id",
    "account_id",
    "side",
    "order_type",
    "quantity",
    "price",
    "trigger_price",
    "reason",
    "last_qty",
    "last_px",
    "commission",
    "liquidity_side",
    "reconciliation",
    "ts_event",
    "ts_init",
    "venue_trade_id",
    "venue_fill_id",
    "venue_event_id",
    "position_id",
    "venue_position_id",
    "position_side",
    "commission_amount",
    "commission_asset",
    "commission_currency",
    "fee_price",
    "fee_price_source",
    "fee_price_at",
)

def _durable_reconciliation_fill_row(event, **overrides):
    values = {
        "id": 887,
        "pool_key": "binance_usdtm_futures",
        "epoch_id": "00000000-0000-0000-0000-000000000301",
        "event_type": "FILLED",
        "trader_id": str(event.trader_id),
        "strategy_id": str(event.strategy_id),
        "client_order_id": str(event.client_order_id),
        "instrument_id": str(event.instrument_id),
        "venue_order_id": str(event.venue_order_id),
        "account_id": str(event.account_id),
        "side": str(event.order_side),
        "order_type": str(event.order_type),
        "quantity": None,
        "price": None,
        "trigger_price": None,
        "reason": None,
        "last_qty": event.last_qty.as_decimal(),
        "last_px": event.last_px.as_decimal(),
        "commission": event.commission.as_decimal(),
        "liquidity_side": str(event.liquidity_side),
        "reconciliation": True,
        "ts_event": event.ts_event,
        "ts_init": event.ts_init,
        "venue_trade_id": str(event.trade_id),
        "venue_fill_id": str(event.trade_id),
        "venue_event_id": None,
        "position_id": str(event.position_id),
        "venue_position_id": str(event.position_id),
        "position_side": "LONG",
        "commission_amount": event.commission.as_decimal(),
        "commission_asset": str(event.commission.currency),
        "commission_currency": str(event.currency),
        "fee_price": None,
        "fee_price_source": None,
        "fee_price_at": None,
    }
    values.update(overrides)
    return values


class _DurableFillCursor:
    def __init__(self, rows, sql_calls):
        self._rows = rows
        self._sql_calls = sql_calls

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        normalized_sql = " ".join(sql.split()).lower()
        self._sql_calls.append((normalized_sql, params))

    def fetchall(self):
        return [
            tuple(row[field] for field in _DURABLE_RECONCILIATION_FILL_FIELDS)
            for row in self._rows
        ]


class _DurableFillConnection:
    def __init__(self, rows, sql_calls, *, autocommit=True):
        self.autocommit = autocommit
        self._rows = rows
        self._sql_calls = sql_calls
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return _DurableFillCursor(self._rows, self._sql_calls)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _reconciliation_replay_actor(event, durable_rows, calls, sql_calls):
    connection = _DurableFillConnection(durable_rows, sql_calls)
    order = SimpleNamespace(
        filled_qty=event.last_qty,
        avg_px=float(event.last_px),
        tags=None,
    )
    return SimpleNamespace(
        _pg_available=True,
        _pg_conn=connection,
        _strategy_id="s3_machete_v8b_binance_nt",
        _last_seen_nt_strategy_id=None,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        config=SimpleNamespace(account_type="futures", oms_type="HEDGING"),
        cache=SimpleNamespace(
            order=lambda client_order_id: order,
            instrument=lambda instrument_id: None,
        ),
        _insert_order_event=lambda row: calls.append(("legacy_insert", row)) or 778,
        _insert_reservation_lifecycle_event=lambda reservation_id, row: calls.append(
            ("protected_insert", (reservation_id, row)),
        )
        or 888,
        _record_order_fill_evidence=lambda **kwargs: calls.append(
            ("evidence", kwargs),
        )
        or False,
        _command_projection=None,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )


def test_bridge_replays_exact_durable_reconciliation_fill_without_duplicate_write(
    monkeypatch,
):
    calls = []
    sql_calls = []
    event = make_order_filled(
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
        reconciliation=True,
    )
    actor = _reconciliation_replay_actor(
        event,
        [_durable_reconciliation_fill_row(event)],
        calls,
        sql_calls,
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
    )
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(("lifecycle", kwargs)) or True,
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert len(sql_calls) == 1
    assert "from public.read_strategy_reservation_bootstrap" in sql_calls[0][0]
    assert "join public.order_events" in sql_calls[0][0]
    assert "fill.pool_id=bootstrap.pool_id" in sql_calls[0][0]
    assert "limit 3" in sql_calls[0][0]
    assert sql_calls[0][1] == (
        "binance_usdtm_futures",
        "s3_machete_v8b_binance_nt",
        "00000000-0000-0000-0000-000000000123",
        "binance_usdtm_futures",
        str(event.instrument_id),
        str(event.trade_id),
        str(event.trade_id),
    )
    assert [kind for kind, _ in calls] == ["lifecycle"]
    assert calls[0][1]["durable_event_id"] == 887
    assert calls[0][1]["event"] is event


def test_bridge_successful_reconciliation_lookup_rolls_back_read_only_transaction(
    monkeypatch,
):
    calls = []
    sql_calls = []
    event = make_order_filled(
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
        reconciliation=True,
    )
    actor = _reconciliation_replay_actor(
        event,
        [_durable_reconciliation_fill_row(event)],
        calls,
        sql_calls,
    )
    actor._pg_conn.autocommit = False
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
    )
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(("lifecycle", kwargs)) or True,
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert actor._pg_conn.rollbacks == 1
    assert actor._pg_conn.commits == 0
    assert [kind for kind, _ in calls] == ["lifecycle"]


@pytest.mark.parametrize(
    ("field", "mismatch"),
    [
        ("pool_key", "other_pool"),
        ("epoch_id", None),
        ("event_type", "ACCEPTED"),
        ("trader_id", "OTHER-TRADER"),
        ("strategy_id", "OTHER-STRATEGY"),
        ("client_order_id", "ENTRY-OTHER"),
        ("instrument_id", "ETHUSDT-PERP.BINANCE"),
        ("venue_order_id", "venue-other"),
        ("account_id", "BINANCE-OTHER"),
        ("side", "SELL"),
        ("order_type", "LIMIT"),
        ("quantity", Decimal("1")),
        ("price", Decimal("60000")),
        ("trigger_price", Decimal("59900")),
        ("reason", "unexpected"),
        ("last_qty", Decimal("0.002")),
        ("commission", Decimal("0.026")),
        ("liquidity_side", "MAKER"),
        ("reconciliation", False),
        ("ts_event", 1_799_999_999_000_000_002),
        ("venue_trade_id", "trade-other"),
        ("venue_fill_id", None),
        ("venue_event_id", "event-other"),
        ("position_id", "BTCUSDT-PERP.BINANCE-SHORT"),
        ("venue_position_id", "BTCUSDT-PERP.BINANCE-SHORT"),
        ("position_side", "SHORT"),
        ("commission_amount", Decimal("0.026")),
        ("commission_asset", "BTC"),
        ("commission_currency", "EUR"),
        ("fee_price", Decimal("60000")),
        ("fee_price_source", "OTHER_SOURCE"),
        ("fee_price_at", "2026-01-01T00:00:00+00:00"),
    ],
)
def test_bridge_reconciliation_fill_rejects_each_mismatched_immutable_field(
    monkeypatch,
    field,
    mismatch,
):
    calls = []
    sql_calls = []
    event = make_order_filled(
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
        reconciliation=True,
    )
    actor = _reconciliation_replay_actor(
        event,
        [_durable_reconciliation_fill_row(event, **{field: mismatch})],
        calls,
        sql_calls,
    )
    actor._pg_conn.autocommit = False
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
    )
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(("lifecycle", kwargs)) or True,
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert actor._pg_conn.rollbacks == 1
    assert actor._pg_conn.commits == 0
    assert calls == []


@pytest.mark.parametrize(
    ("field", "mismatch"),
    [
        ("last_px", Decimal("60000")),
        ("ts_init", 1_799_999_999_000_000_002),
    ],
)
def test_bridge_reconciliation_fill_rejects_price_or_init_timestamp_mismatch(
    monkeypatch,
    field,
    mismatch,
):
    calls = []
    sql_calls = []
    event = make_order_filled(
        last_px=50_000,
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
        reconciliation=True,
    )
    actor = _reconciliation_replay_actor(
        event,
        [_durable_reconciliation_fill_row(event, **{field: mismatch})],
        calls,
        sql_calls,
    )
    actor._pg_conn.autocommit = False
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
    )
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(("lifecycle", kwargs)) or True,
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert actor._pg_conn.rollbacks == 1
    assert actor._pg_conn.commits == 0
    assert calls == []


@pytest.mark.parametrize(
    "durable_rows",
    [
        [],
        None,
        "client-mismatch",
        "null-fill-id",
        "not-reconciliation",
    ],
    ids=["missing", "ambiguous", "mismatched", "null", "invalid-provenance"],
)
def test_bridge_reconciliation_fill_fails_closed_without_one_exact_durable_row(
    monkeypatch,
    durable_rows,
):
    calls = []
    sql_calls = []
    event = make_order_filled(
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
        reconciliation=True,
    )
    exact = _durable_reconciliation_fill_row(event)
    if durable_rows is None:
        durable_rows = [exact, exact]
    elif durable_rows == "client-mismatch":
        durable_rows = [
            _durable_reconciliation_fill_row(event, client_order_id="ENTRY-OTHER"),
        ]
    elif durable_rows == "null-fill-id":
        durable_rows = [_durable_reconciliation_fill_row(event, venue_fill_id=None)]
    elif durable_rows == "not-reconciliation":
        durable_rows = [_durable_reconciliation_fill_row(event, reconciliation=False)]
    actor = _reconciliation_replay_actor(event, durable_rows, calls, sql_calls)
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
    )
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(("lifecycle", kwargs)) or True,
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert len(sql_calls) == 1
    assert calls == []


def test_bridge_failed_reconciliation_lookup_clears_inherited_transaction(
    monkeypatch,
):
    calls = []
    sql_calls = []
    event = make_order_filled(
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
        reconciliation=True,
    )
    actor = _reconciliation_replay_actor(event, [], calls, sql_calls)
    actor._pg_conn.autocommit = False
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert len(sql_calls) == 1
    assert actor._pg_conn.rollbacks == 1
    assert actor._pg_conn.commits == 0
    assert calls == []


def test_bridge_never_consumes_reservation_when_fill_evidence_is_not_durable(
    monkeypatch,
):
    lifecycle_calls = []
    evidence_calls = []
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: lifecycle_calls.append(kwargs) or True,
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    monkeypatch.setattr(bridge_module, "_resolve_capital_reservation_mode", lambda: "enforce")
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(autocommit=True),
        _strategy_id="s3_machete_v8b_binance_nt",
        _last_seen_nt_strategy_id=None,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        config=SimpleNamespace(account_type="futures", oms_type="HEDGING"),
        cache=SimpleNamespace(
            order=lambda client_order_id: None,
            instrument=lambda instrument_id: None,
        ),
        _insert_order_event=lambda row: 781,
        _record_order_fill_evidence=lambda **kwargs: evidence_calls.append(kwargs) or False,
        _command_projection=None,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    bridge_module.NUIBridgeActor._on_order_event(
        actor,
        make_order_filled(ts_event=1_799_999_999_000_000_000),
    )

    assert lifecycle_calls == []
    assert len(evidence_calls) == 1
    assert evidence_calls[0]["reservation_enforce"] is False


def test_bridge_writes_bound_local_denial_through_pool_locked_capability_before_release(
    monkeypatch,
):
    calls = []

    class _Connection:
        autocommit = False

        def commit(self):
            calls.append(("commit", None))

    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(("lifecycle", kwargs)) or True,
    )
    monkeypatch.setattr(
        bridge_module,
        "_resolve_capital_reservation_mode",
        lambda: "enforce",
    )
    monkeypatch.setattr(
        bridge_module,
        "fixed_capital_lifecycle_reservation_id",
        lambda **kwargs: "00000000-0000-0000-0000-000000000123",
        raising=False,
    )
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=_Connection(),
        _strategy_id="s3_machete_v8b_binance_nt",
        _last_seen_nt_strategy_id=None,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        config=SimpleNamespace(account_type="futures", oms_type="HEDGING"),
        cache=SimpleNamespace(order=lambda client_order_id: None),
        _insert_order_event=lambda row: calls.append(("legacy_insert", row)) or 779,
        _insert_reservation_lifecycle_event=lambda reservation_id, row: calls.append(
            ("protected_insert", (reservation_id, row))
        )
        or 889,
        _command_projection=None,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, make_order_denied())

    assert [kind for kind, _ in calls] == [
        "protected_insert",
        "commit",
        "lifecycle",
    ]
    assert calls[0][1][0] == "00000000-0000-0000-0000-000000000123"
    assert calls[2][1]["durable_event_id"] == 889


def test_bridge_protected_lifecycle_writer_calls_only_the_named_capability():
    calls = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            calls.append(("execute", sql, params))

        def fetchone(self):
            return (991,)

    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: _Cursor()),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    payload = {
        "event_type": "SUBMITTED",
        "strategy_id": "MacheteV8b_NT-S3",
        "instrument_id": "BTCUSDT-PERP.BINANCE",
        "client_order_id": "ENTRY-S3-001",
        "reconciliation": False,
    }

    assert bridge_module.NUIBridgeActor._insert_reservation_lifecycle_event(
        actor,
        "00000000-0000-0000-0000-000000000123",
        payload,
    ) == 991
    assert len(calls) == 1
    _, sql, params = calls[0]
    assert "record_strategy_reservation_lifecycle_event" in sql
    assert params[0] == "00000000-0000-0000-0000-000000000123"
    assert json.loads(params[1]) == payload


def test_bridge_off_mode_never_enters_fixed_capital_lifecycle(monkeypatch):
    calls = []
    monkeypatch.setattr(
        bridge_module,
        "process_fixed_capital_order_event",
        lambda **kwargs: calls.append(kwargs) or True,
    )
    monkeypatch.setattr(
        bridge_module,
        "_resolve_capital_reservation_mode",
        lambda: "off",
    )
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(autocommit=True),
        _strategy_id="s3_machete_v8b_binance_nt",
        _last_seen_nt_strategy_id=None,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        config=SimpleNamespace(account_type="futures", oms_type="HEDGING"),
        cache=SimpleNamespace(order=lambda client_order_id: None),
        _insert_order_event=lambda row: 780,
        _command_projection=None,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    bridge_module.NUIBridgeActor._on_order_event(actor, make_order_denied())

    assert calls == []


def test_bridge_restart_denial_prefilter_requires_explicit_non_reconciliation():
    calls = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql, params):
            calls.append((" ".join(sql.split()).lower(), params))

        def fetchone(self):
            return (True,)

    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(cursor=lambda: _Cursor()),
        _configured_nt_strategy_id="MacheteV8b_NT-S3",
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    binding = SimpleNamespace(
        instrument_id="BTCUSDT-PERP.BINANCE",
        client_order_id="ENTRY-S3-001",
    )

    assert bridge_module.NUIBridgeActor._has_durable_local_denial(actor, binding) is True
    assert len(calls) == 1
    sql, params = calls[0]
    assert "denied.reconciliation is false" in sql
    assert "coalesce(denied.reconciliation" not in sql
    assert params == (
        "MacheteV8b_NT-S3",
        "BTCUSDT-PERP.BINANCE",
        "ENTRY-S3-001",
    )


@pytest.mark.parametrize(
    ("order_side", "client_order_id"),
    [
        (OrderSide.BUY, "ENTRY-S11-SPOT-001"),
        (OrderSide.SELL, "EXIT-S11-SPOT-001"),
    ],
)
def test_s11_spot_netting_fill_evidence_uses_canonical_both_for_entry_and_exit(
    monkeypatch,
    order_side,
    client_order_id,
):
    calls = []
    monkeypatch.setattr(
        bridge_module,
        "_import_record_order_fill_evidence",
        lambda: lambda connection, **kwargs: calls.append((connection, kwargs)) or True,
    )
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=SimpleNamespace(autocommit=True),
        _strategy_id="S11",
        _last_seen_nt_strategy_id=None,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        config=SimpleNamespace(account_type="spot", oms_type="NETTING"),
        cache=SimpleNamespace(
            order=lambda observed_client_order_id: None,
            instrument=lambda observed_instrument_id: None,
        ),
        _insert_order_event=lambda row: 993,
        _record_order_fill_evidence=None,
        _command_projection=None,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    actor._record_order_fill_evidence = MethodType(
        bridge_module.NUIBridgeActor._record_order_fill_evidence,
        actor,
    )
    event = make_order_filled(
        order_side=order_side,
        strategy_id=StrategyId("S11-NT-001"),
        instrument_id=InstrumentId.from_str("AUDIOUSDT.BINANCE"),
        client_order_id=ClientOrderId(client_order_id),
        position_id=PositionId("AUDIOUSDT.BINANCE-S11-NT-001-LONG"),
        ts_event=1_799_999_999_000_000_000,
    )

    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert len(calls) == 1
    evidence = calls[0][1]
    assert evidence["pool_key"] == "binance_spot"
    assert evidence["strategy_id"] == "S11-NT-001"
    assert evidence["client_order_id"] == client_order_id
    assert evidence["position_id"] == "AUDIOUSDT.BINANCE-S11-NT-001-LONG"
    assert evidence["position_side"] == "BOTH"


def test_protected_fill_evidence_uses_existing_connection_and_is_fail_open(monkeypatch):
    calls = []

    def recorder(connection, **kwargs):
        calls.append((connection, kwargs))
        return True

    monkeypatch.setattr(
        bridge_module,
        "_import_record_order_fill_evidence",
        lambda: recorder,
    )
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=object(),
        _strategy_id="S3",
        config=SimpleNamespace(account_type="futures"),
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )
    event = SimpleNamespace(
        strategy_id="S3-NT-001",
        client_order_id="client-1",
        instrument_id="BTCUSDT-PERP.BINANCE",
        venue_order_id="venue-1",
        trade_id="trade-1",
        position_id="BTCUSDT-PERP.BINANCE-LONG",
        commission=SimpleNamespace(
            currency=Currency.from_str("USDT"),
            as_decimal=lambda: Decimal("0.000000000000000123"),
        ),
        currency=Currency.from_str("USDT"),
        last_px=SimpleNamespace(as_decimal=lambda: Decimal("60000")),
        ts_event=1_799_999_999_000_000_000,
    )
    instrument = SimpleNamespace(
        base_currency=Currency.from_str("BTC"),
        quote_currency=Currency.from_str("USDT"),
    )

    assert bridge_module.NUIBridgeActor._record_order_fill_evidence(
        actor,
        event=event,
        order_event_id=91,
        instrument=instrument,
    ) is True
    assert calls[0][0] is actor._pg_conn
    assert calls[0][1]["order_event_id"] == 91
    assert calls[0][1]["pool_key"] == "binance_usdtm_futures"
    assert calls[0][1]["strategy_id"] == "S3-NT-001"
    assert calls[0][1]["commission_amount"] == Decimal("0.000000000000000123")

    monkeypatch.setattr(
        bridge_module,
        "_import_record_order_fill_evidence",
        lambda: (lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("db"))),
    )
    assert bridge_module.NUIBridgeActor._record_order_fill_evidence(
        actor,
        event=event,
        order_event_id=91,
        instrument=instrument,
    ) is False


def test_protected_fill_evidence_catches_extraction_failure_and_logs(monkeypatch):
    warnings = []
    monkeypatch.setattr(
        bridge_module,
        "_import_record_order_fill_evidence",
        lambda: pytest.fail("SDK must not run after extraction failure"),
    )
    bad_event = SimpleNamespace(
        commission=SimpleNamespace(
            currency=Currency.from_str("USDT"),
            as_decimal=lambda: (_ for _ in ()).throw(RuntimeError("as_decimal exploded")),
        ),
    )
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=object(),
        _strategy_id="S3",
        config=SimpleNamespace(account_type="futures"),
        log=SimpleNamespace(warning=lambda *args, **kwargs: warnings.append(args)),
    )

    assert bridge_module.NUIBridgeActor._record_order_fill_evidence(
        actor,
        event=bad_event,
        order_event_id=91,
    ) is False
    assert warnings
    assert "exact Decimal extraction failed" in str(warnings[0])


def test_order_fill_records_evidence_only_after_legacy_row_and_only_non_off(monkeypatch):
    event = make_order_filled(
        trade_id=None,
        position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"),
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
    )
    calls = []
    instrument = SimpleNamespace(
        base_currency=Currency.from_str("BTC"),
        quote_currency=Currency.from_str("USDT"),
    )
    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=False,
        _pg_conn=SimpleNamespace(autocommit=True),
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        cache=SimpleNamespace(
            order=lambda client_order_id: None,
            instrument=lambda instrument_id: instrument,
        ),
        _insert_order_event=lambda row: calls.append(("insert", row)) or 314,
        _record_order_fill_evidence=lambda **kwargs: calls.append(("evidence", kwargs)),
        _command_projection=None,
        _pg_notify=lambda kind, payload: calls.append(("notify", kind)),
        log=SimpleNamespace(info=lambda *args, **kwargs: None),
    )

    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    bridge_module.NUIBridgeActor._on_order_event(actor, event)
    assert [call[0] for call in calls] == ["insert", "evidence", "notify"]
    assert calls[0][1]["last_qty"] == float(event.last_qty)
    assert calls[0][1]["last_px"] == float(event.last_px)
    assert calls[0][1]["commission"] == float(event.commission.as_double())
    assert calls[1][1]["order_event_id"] == 314
    assert calls[1][1]["instrument"] is instrument

    calls.clear()
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    bridge_module.NUIBridgeActor._on_order_event(actor, event)
    assert [call[0] for call in calls] == ["insert", "notify"]


def test_non_autocommit_fill_is_durable_before_failed_evidence_rollback(monkeypatch):
    event = make_order_filled(
        position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"),
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
    )
    calls = []

    class _Connection:
        autocommit = False
        pending = False
        durable = False

        def commit(self):
            calls.append("commit")
            self.durable = self.pending
            self.pending = False

        def rollback(self):
            calls.append("rollback")
            self.pending = False

    connection = _Connection()

    def insert(row):
        calls.append("insert")
        connection.pending = True
        return 314

    def failed_evidence(**kwargs):
        calls.append("evidence")
        connection.rollback()
        return False

    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=True,
        _pg_conn=connection,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        cache=SimpleNamespace(
            order=lambda client_order_id: None,
            instrument=lambda instrument_id: None,
        ),
        _insert_order_event=insert,
        _record_order_fill_evidence=failed_evidence,
        _command_projection=None,
        _pg_notify=lambda kind, payload: calls.append("notify"),
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: None,
        ),
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert calls == ["insert", "commit", "evidence", "rollback", "notify"]
    assert connection.durable is True


def test_off_mode_does_not_commit_or_attempt_evidence_on_non_autocommit_connection(
    monkeypatch,
):
    event = make_order_filled(position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"))
    calls = []
    connection = SimpleNamespace(
        autocommit=False,
        commit=lambda: calls.append("commit"),
    )
    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=True,
        _pg_conn=connection,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        cache=SimpleNamespace(order=lambda client_order_id: None),
        _insert_order_event=lambda row: calls.append("insert") or 314,
        _record_order_fill_evidence=lambda **kwargs: calls.append("evidence"),
        _command_projection=None,
        _pg_notify=lambda kind, payload: calls.append("notify"),
        log=SimpleNamespace(info=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert calls == ["insert", "notify"]


def test_order_handler_continues_notify_when_evidence_raises(monkeypatch):
    event = make_order_filled(position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"))
    calls = []
    order = SimpleNamespace(
        filled_qty=None,
        avg_px=0,
        tags=["cmd:7"],
        is_closed=True,
        leaves_qty=None,
    )
    projection = SimpleNamespace(
        project_order_event=lambda **kwargs: calls.append("projection"),
    )
    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=True,
        _pg_conn=SimpleNamespace(autocommit=True),
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        cache=SimpleNamespace(
            order=lambda client_order_id: order,
            instrument=lambda instrument_id: None,
        ),
        _insert_order_event=lambda row: calls.append("insert") or 314,
        _record_order_fill_evidence=lambda **kwargs: (_ for _ in ()).throw(
            RuntimeError("as_decimal exploded")
        ),
        _command_projection=projection,
        _pg_notify=lambda kind, payload: calls.append("notify"),
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: calls.append("warning"),
        ),
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    monkeypatch.setattr(bridge_module, "_extract_command_id", lambda tags: 7)

    bridge_module.NUIBridgeActor._on_order_event(actor, event)

    assert calls == ["insert", "warning", "projection", "notify"]


@pytest.mark.parametrize("accounting_mode", ["shadow", "display"])
def test_position_adjusted_funding_non_off_skips_legacy_row_but_keeps_diagnostic(
    monkeypatch,
    accounting_mode,
):
    event = PositionAdjusted(
        trader_id=TraderId("TRADER-001"),
        strategy_id=StrategyId("S3-001"),
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"),
        account_id=AccountId("BINANCE-FUTURES-master"),
        adjustment_type=PositionAdjustmentType.FUNDING,
        quantity_change=None,
        pnl_change=Money.from_str("-0.12345678 USDT"),
        reason="funding",
        event_id=UUID4(),
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
    )
    rows = []
    notices = []
    corroborations = []
    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=False,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda event: None,
        _insert_funding_adjustment=rows.append,
        _record_strategy_funding_adjustment=(
            lambda **kwargs: corroborations.append(kwargs) or True
        ),
        _pg_notify=lambda kind, payload: notices.append((kind, payload)),
        log=SimpleNamespace(info=lambda *args, **kwargs: None),
    )

    monkeypatch.setattr(
        bridge_module,
        "_resolve_strategy_accounting_mode",
        lambda: accounting_mode,
    )
    bridge_module.NUIBridgeActor._on_position_event(actor, event)

    assert rows == []
    assert corroborations == [{"event": event}]
    assert notices[0][1]["position_side"] == "LONG"
    assert notices[0][1]["pnl_change"] == "-0.12345678"


def test_position_adjusted_funding_off_keeps_legacy_float_row(monkeypatch):
    event = PositionAdjusted(
        trader_id=TraderId("TRADER-001"),
        strategy_id=StrategyId("S3-001"),
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"),
        account_id=AccountId("BINANCE-FUTURES-master"),
        adjustment_type=PositionAdjustmentType.FUNDING,
        quantity_change=None,
        pnl_change=Money.from_str("-0.12345678 USDT"),
        reason="funding",
        event_id=UUID4(),
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
    )
    rows = []
    notices = []
    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=False,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        _insert_funding_adjustment=rows.append,
        _pg_notify=lambda kind, payload: notices.append((kind, payload)),
        log=SimpleNamespace(info=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    bridge_module.NUIBridgeActor._on_position_event(actor, event)

    assert len(rows) == 1
    assert "position_side" not in rows[0]
    assert "position_side" not in notices[0][1]
    assert rows[0]["pnl_change"] == float(event.pnl_change.as_double())


def test_position_adjusted_non_funding_still_inserts_in_shadow(monkeypatch):
    event = PositionAdjusted(
        trader_id=TraderId("TRADER-001"),
        strategy_id=StrategyId("S3-001"),
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"),
        account_id=AccountId("BINANCE-FUTURES-master"),
        adjustment_type=PositionAdjustmentType.COMMISSION,
        quantity_change=None,
        pnl_change=Money.from_str("-0.001 USDT"),
        reason="commission",
        event_id=UUID4(),
        ts_event=1_799_999_999_000_000_000,
        ts_init=1_799_999_999_000_000_001,
    )
    rows = []
    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=False,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        _insert_funding_adjustment=rows.append,
        _pg_notify=lambda kind, payload: None,
        log=SimpleNamespace(info=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")

    bridge_module.NUIBridgeActor._on_position_event(actor, event)

    assert len(rows) == 1
    assert rows[0]["adjustment_type"] == int(PositionAdjustmentType.COMMISSION)
    assert rows[0]["position_side"] == "LONG"
    assert rows[0]["pnl_change"] == float(event.pnl_change.as_double())


def test_protected_funding_adjustment_uses_exact_native_values(monkeypatch):
    event = _funding_event()
    connection = object()
    calls = []
    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_adjustment",
        lambda: lambda existing_connection, **kwargs: (
            calls.append((existing_connection, kwargs)) or True
        ),
        raising=False,
    )
    actor = SimpleNamespace(
        _pg_available=True,
        _pg_conn=connection,
        log=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )

    assert bridge_module.NUIBridgeActor._record_strategy_funding_adjustment(
        actor,
        event=event,
    ) is True
    assert calls == [(connection, {
        "position_id": str(event.position_id),
        "strategy_id": str(event.strategy_id),
        "instrument_id": str(event.instrument_id),
        "pnl_change": Decimal("-0.01"),
        "cumulative_pnl": None,
        "funding_timestamp_ns": event.ts_event,
        "observed_at_ns": event.ts_init,
    })]


def _funding_event(*, ts_event=1_799_999_999_000_000_000):
    return PositionAdjusted(
        trader_id=TraderId("TRADER-001"),
        strategy_id=StrategyId("S3-001"),
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        position_id=PositionId("BTCUSDT-PERP.BINANCE-LONG"),
        account_id=AccountId("BINANCE-FUTURES-master"),
        adjustment_type=PositionAdjustmentType.FUNDING,
        quantity_change=None,
        pnl_change=Money.from_str("-0.01 USDT"),
        reason="funding",
        event_id=UUID4(),
        ts_event=ts_event,
        ts_init=ts_event + 1,
    )


class _RecordingFundingCursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params):
        self.connection.executions.append((sql, dict(params)))
        self.connection.pending.append(dict(params))


class _RecordingFundingConnection:
    def __init__(self, *, autocommit=False):
        self.autocommit = autocommit
        self.executions = []
        self.pending = []
        self.durable = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return _RecordingFundingCursor(self)

    def commit(self):
        self.commits += 1
        self.durable.extend(self.pending)
        self.pending.clear()

    def rollback(self):
        self.rollbacks += 1
        self.pending.clear()


class _MutablePosition:
    def __init__(self, event, quantity: str = "0.1"):
        self.id = event.position_id
        self.strategy_id = event.strategy_id
        self.instrument_id = event.instrument_id
        self.quantity = Decimal(quantity)

    def signed_decimal_qty(self):
        return self.quantity


def _binance_funding_update(event, *, next_funding_ns=None):
    return BinanceFuturesMarkPriceUpdate(
        instrument_id=event.instrument_id,
        mark=Price.from_str("100"),
        index=Price.from_str("99.5"),
        estimated_settle=Price.from_str("99.75"),
        funding_rate=Decimal("0.001"),
        next_funding_ns=(
            event.ts_event if next_funding_ns is None else next_funding_ns
        ),
        ts_event=event.ts_event,
        ts_init=event.ts_event - 1,
    )


def _funding_account_state(event, *, complete=True, reason="FUNDING_FEE", positions=None):
    transaction_time_ms = event.ts_event // 1_000_000
    if positions is None:
        positions = [{
            "instrument_id": str(event.instrument_id),
            "symbol": "BTCUSDT",
            "position_amount": "0.1",
            "position_side": "LONG",
            "margin_type": "isolated",
        }]
    balance = AccountBalance(
        Money.from_str("100 USDT"),
        Money.from_str("0 USDT"),
        Money.from_str("100 USDT"),
    )
    return AccountState(
        account_id=event.account_id,
        account_type=AccountType.MARGIN,
        base_currency=None,
        reported=True,
        balances=[balance],
        margins=[],
        info={
            "binance_account_update": {
                "event_type": "ACCOUNT_UPDATE",
                "reason": reason,
                "transaction_time_ms": transaction_time_ms,
                "funding_symbol": "BTCUSDT",
                "position_evidence_complete": complete,
                "positions": positions,
            },
        },
        event_id=UUID4(),
        ts_event=transaction_time_ms * 1_000_000,
        ts_init=transaction_time_ms * 1_000_000 + 123,
    )


def _funding_actor(connection, event):
    warnings = []
    position = _MutablePosition(event)
    actor = SimpleNamespace(
        _last_seen_nt_strategy_id=None,
        _pg_available=True,
        _pg_conn=connection,
        _order_id_tag="",
        _capture_nt_strategy_id=lambda observed: None,
        _index_last_notify_ns={},
        _strategy_id="S3",
        config=SimpleNamespace(venue="binance", account_type="futures"),
        cache=SimpleNamespace(
            positions_open=lambda instrument_id=None: [position],
        ),
        _insert_funding_adjustment=None,
        _record_strategy_funding_evidence=None,
        _record_strategy_funding_adjustment=None,
        _pg_notify=lambda kind, payload: None,
        _insert_core_account_snapshot=lambda row: None,
        _reconnect_pg=lambda: None,
        log=SimpleNamespace(
            info=lambda *args, **kwargs: None,
            warning=lambda *args, **kwargs: warnings.append(args),
        ),
        _warnings=warnings,
        _position=position,
    )
    actor._insert_funding_adjustment = MethodType(
        bridge_module.NUIBridgeActor._insert_funding_adjustment,
        actor,
    )
    actor._record_strategy_funding_evidence = MethodType(
        bridge_module.NUIBridgeActor._record_strategy_funding_evidence,
        actor,
    )
    actor._record_strategy_funding_adjustment = MethodType(
        bridge_module.NUIBridgeActor._record_strategy_funding_adjustment,
        actor,
    )
    return actor


@pytest.mark.parametrize("ordering", ["exact_first", "pnl_first"])
def test_funding_exact_and_pnl_corroboration_share_one_natural_key(
    monkeypatch,
    ordering,
):
    event = _funding_event()
    state = {}

    def exact_recorder(existing_connection, **kwargs):
        key = (kwargs["position_id"], kwargs["funding_timestamp_ns"])
        state.setdefault(key, {}).update(exact=kwargs)
        return True

    def pnl_recorder(existing_connection, **kwargs):
        key = (kwargs["position_id"], kwargs["funding_timestamp_ns"])
        state.setdefault(key, {}).update(pnl=kwargs)
        return True

    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_evidence",
        lambda: exact_recorder,
    )
    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_adjustment",
        lambda: pnl_recorder,
        raising=False,
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    actor = _funding_actor(_RecordingFundingConnection(), event)
    account_state = _funding_account_state(event)

    actions = {
        "exact": lambda: bridge_module.NUIBridgeActor._on_account_event(
            actor,
            account_state,
        ),
        "pnl": lambda: bridge_module.NUIBridgeActor._on_position_event(actor, event),
    }
    sequence = ("exact", "pnl") if ordering == "exact_first" else ("pnl", "exact")
    for action in sequence:
        actions[action]()

    assert list(state) == [(str(event.position_id), event.ts_event)]
    merged = state[(str(event.position_id), event.ts_event)]
    assert set(merged) == {"exact", "pnl"}
    assert merged["pnl"]["pnl_change"] == Decimal("-0.01")
    assert merged["pnl"]["cumulative_pnl"] is None


@pytest.mark.parametrize("exact_case", ["write_failure", "incomplete"])
def test_funding_pnl_corroboration_survives_missing_exact_leg(
    monkeypatch,
    exact_case,
):
    event = _funding_event()
    exact_calls = []
    pnl_calls = []
    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_evidence",
        lambda: lambda *args, **kwargs: exact_calls.append((args, kwargs)) or False,
    )
    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_adjustment",
        lambda: lambda *args, **kwargs: pnl_calls.append((args, kwargs)) or True,
        raising=False,
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    actor = _funding_actor(_RecordingFundingConnection(), event)

    bridge_module.NUIBridgeActor._on_account_event(
        actor,
        _funding_account_state(event, complete=exact_case != "incomplete"),
    )
    bridge_module.NUIBridgeActor._on_position_event(actor, event)

    assert len(exact_calls) == (1 if exact_case == "write_failure" else 0)
    assert len(pnl_calls) == 1
    assert pnl_calls[0][1]["pnl_change"] == Decimal("-0.01")


def test_funding_adjustment_helper_failure_does_not_block_notification(monkeypatch):
    event = _funding_event()
    notices = []
    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_adjustment",
        lambda: lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("db down")),
        raising=False,
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    actor = _funding_actor(_RecordingFundingConnection(), event)
    actor._pg_notify = lambda kind, payload: notices.append((kind, payload))

    bridge_module.NUIBridgeActor._on_position_event(actor, event)

    assert [kind for kind, payload in notices] == ["POSITION_ADJUSTED"]
    assert actor._warnings


def test_account_update_funding_fee_persists_exact_owned_leg_and_replay(
    monkeypatch,
):
    event = _funding_event()
    connection = _RecordingFundingConnection(autocommit=False)
    protected_calls = []
    durable_keys = set()

    def recorder(existing_connection, **kwargs):
        protected_calls.append((existing_connection, kwargs))
        key = (
            kwargs["position_id"],
            kwargs["funding_timestamp_ns"],
            kwargs["evidence_source"],
        )
        durable_keys.add(key)
        return True

    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_evidence",
        lambda: recorder,
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    actor = _funding_actor(connection, event)
    account_state = _funding_account_state(event)

    assert type(account_state) is AccountState
    bridge_module.NUIBridgeActor._on_account_event(actor, account_state)
    assert len(protected_calls) == 1
    assert protected_calls[0][0] is connection
    evidence = protected_calls[0][1]
    assert evidence == {
        "position_id": str(event.position_id),
        "strategy_id": str(event.strategy_id),
        "instrument_id": str(event.instrument_id),
        "position_side": "LONG",
        "signed_quantity": Decimal("0.1"),
        "funding_timestamp_ns": account_state.ts_event,
        "observed_at_ns": account_state.ts_init,
        "expected_leg_count": 1,
        "margin_type": "ISOLATED",
        "evidence_source": "BINANCE_ACCOUNT_UPDATE_FUNDING_FEE",
    }
    assert connection.executions == []

    # Replaying the exact native account event calls the idempotent protected seam
    # with identical evidence and leaves one durable natural identity.
    bridge_module.NUIBridgeActor._on_account_event(actor, account_state)
    assert len(protected_calls) == 2
    assert protected_calls[0][1] == protected_calls[1][1]
    assert len(durable_keys) == 1


@pytest.mark.parametrize(
    "case",
    ["off", "incomplete", "wrong_reason", "missing_owner", "quantity_mismatch", "ambiguous"],
)
def test_account_update_funding_evidence_skips_unproven_or_ambiguous_leg(monkeypatch, case):
    event = _funding_event()
    protected_calls = []
    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_evidence",
        lambda: lambda *args, **kwargs: protected_calls.append((args, kwargs)),
    )
    mode = "off" if case == "off" else "shadow"
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: mode)
    actor = _funding_actor(_RecordingFundingConnection(), event)
    if case == "missing_owner":
        actor._position.strategy_id = StrategyId("EXTERNAL")
    elif case == "quantity_mismatch":
        actor._position.quantity = Decimal("0.2")
    elif case == "ambiguous":
        duplicate = _MutablePosition(event)
        duplicate.id = PositionId("BTCUSDT-PERP.BINANCE-ALT-LONG")
        actor.cache = SimpleNamespace(
            positions_open=lambda instrument_id=None: [actor._position, duplicate],
        )
    account_state = _funding_account_state(
        event,
        complete=case != "incomplete",
        reason="ORDER" if case == "wrong_reason" else "FUNDING_FEE",
    )

    bridge_module.NUIBridgeActor._on_account_event(actor, account_state)

    assert protected_calls == []


def test_mark_stream_never_persists_funding_evidence(monkeypatch):
    event = _funding_event()
    protected_calls = []
    monkeypatch.setattr(
        bridge_module,
        "_import_record_strategy_funding_evidence",
        lambda: lambda *args, **kwargs: protected_calls.append((args, kwargs)),
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    actor = _funding_actor(_RecordingFundingConnection(), event)

    bridge_module.NUIBridgeActor.on_data(actor, _binance_funding_update(event))

    assert protected_calls == []


def test_shadow_mode_uses_binance_mark_stream_without_funding_subscription(monkeypatch):
    calls = []
    actor = SimpleNamespace(
        config=SimpleNamespace(
            account_type="futures",
            enable_funding_subscriptions=False,
            enable_instrument_status_subscriptions=False,
        ),
        _mark_subscribed=set(),
        _funding_subscribed=set(),
        _status_subscribed=set(),
        subscribe_mark_prices=lambda iid: calls.append(("mark", iid)),
        subscribe_data=lambda data_type, instrument_id=None: calls.append(
            ("data", data_type, instrument_id),
        ),
        subscribe_funding_rates=lambda iid: calls.append(("funding", iid)),
        subscribe_quote_ticks=lambda iid: None,
        subscribe_trade_ticks=lambda iid: None,
        log=SimpleNamespace(debug=lambda *args, **kwargs: None),
    )
    monkeypatch.setattr(bridge_module, "_BINANCE_INDEX_PRICE_AVAILABLE", True)
    monkeypatch.setattr(bridge_module, "_BinanceFuturesMarkPriceUpdate", BinanceFuturesMarkPriceUpdate)
    monkeypatch.setattr(
        bridge_module,
        "_DataType",
        lambda cls, metadata=None: (cls, metadata),
    )
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "shadow")
    bridge_module.NUIBridgeActor._subscribe_instrument_data(actor, "BTCUSDT-PERP.BINANCE")
    assert any(kind == "data" for kind, *_ in calls)
    assert not any(kind == "funding" for kind, *_ in calls)

    calls.clear()
    actor.config.enable_funding_subscriptions = True
    monkeypatch.setattr(bridge_module, "_resolve_strategy_accounting_mode", lambda: "off")
    bridge_module.NUIBridgeActor._subscribe_instrument_data(actor, "ETHUSDT-PERP.BINANCE")
    assert ("funding", "ETHUSDT-PERP.BINANCE") in calls
