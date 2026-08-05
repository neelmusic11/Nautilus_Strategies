from __future__ import annotations

from strategies.shared.structured_logging import format_log_event, log_event


class _Logger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def warning(self, message: str) -> None:
        self.calls.append(("warning", message))


def test_format_log_event_renders_stable_key_value_message() -> None:
    message = format_log_event(
        "order_denied",
        strategy_id="s8_elliotv5ho_5m_binance_nt",
        component="NUIBridgeActor",
        client_order_id="NT-S8-123",
        reason="risk cap",
        none_value=None,
    )

    assert message == (
        "event=order_denied "
        "client_order_id=NT-S8-123 "
        "component=NUIBridgeActor "
        "reason=\"risk cap\" "
        "strategy_id=s8_elliotv5ho_5m_binance_nt"
    )


def test_format_log_event_json_encodes_structured_values() -> None:
    message = format_log_event(
        "command_claimed",
        command_id=42,
        tags=["cmd:42", "safety"],
        payload={"symbol": "BTCUSDT", "side": "SELL"},
    )

    assert message == (
        "event=command_claimed "
        "command_id=42 "
        "payload={\"side\":\"SELL\",\"symbol\":\"BTCUSDT\"} "
        "tags=[\"cmd:42\",\"safety\"]"
    )


def test_format_log_event_redacts_secret_like_fields() -> None:
    message = format_log_event(
        "pg_error",
        postgres_dsn="postgres://user:pass@db/app",
        api_secret="abc123",
        strategy_id="s11",
    )

    assert "postgres://user:pass" not in message
    assert "abc123" not in message
    assert message == (
        "event=pg_error "
        "api_secret=[redacted] "
        "postgres_dsn=[redacted] "
        "strategy_id=s11"
    )


def test_log_event_dispatches_to_logger_method() -> None:
    logger = _Logger()

    log_event(
        logger,
        "warning",
        "kill_switch_activated",
        strategy_id="s11",
        component="NUIBridgeActor",
    )

    assert logger.calls == [
        (
            "warning",
            "event=kill_switch_activated component=NUIBridgeActor strategy_id=s11",
        )
    ]
