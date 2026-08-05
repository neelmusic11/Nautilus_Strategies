import logging
from types import SimpleNamespace

from strategies.shared.services.order_log_service import OrderLogService


def test_order_log_service_emits_structured_order_event(caplog):
    event = SimpleNamespace(
        client_order_id="CID-1",
        instrument_id="BTCUSDT-PERP.BINANCE",
        strategy_id="EVENT-SID",
    )
    service = OrderLogService(strategy_id="S11")

    with caplog.at_level(logging.DEBUG, logger="strategies.shared.order_lifecycle_mixin"):
        service.log_event(event, "FILLED")

    assert [record.getMessage() for record in caplog.records] == [
        (
            "event=order_lifecycle_event "
            "client_order_id=CID-1 "
            "component=OrderLifecycle "
            "event_type=FILLED "
            "instrument_id=BTCUSDT-PERP.BINANCE "
            "strategy_id=S11"
        )
    ]


def test_order_log_service_emits_structured_order_denial(caplog):
    event = SimpleNamespace(
        client_order_id="CID-2",
        instrument_id="ETHUSDT-PERP.BINANCE",
        strategy_id="EVENT-SID",
    )
    service = OrderLogService(strategy_id="S11")

    with caplog.at_level(logging.WARNING, logger="strategies.shared.order_lifecycle_mixin"):
        service.log_denial(event, "REJECTED", "bad reason")

    assert [record.getMessage() for record in caplog.records] == [
        (
            "event=order_lifecycle_denial "
            "client_order_id=CID-2 "
            "component=OrderLifecycle "
            "error_code=REJECTED "
            "event_type=REJECTED "
            "instrument_id=ETHUSDT-PERP.BINANCE "
            "reason=\"bad reason\" "
            "severity=WARNING "
            "strategy_id=S11"
        )
    ]
