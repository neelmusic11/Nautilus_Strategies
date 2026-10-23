from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
import json
import threading
import time
from typing import Callable, Iterable

import pytest

from strategies.S8.S8_ElliotV5HO_5m_Binance.core.regime_leverage import (
    LeverageWorkItem,
    S8LeverageController,
)
from strategies.S8.S8_ElliotV5HO_5m_Binance.core.regime_tracker import RegimeSnapshot
from strategies.shared.futures_risk import LeverageApplyResult, SymbolRiskConfig


UTC = timezone.utc
NOW = datetime(2026, 10, 23, 12, 0, tzinfo=UTC)


def _result(
    symbol: str,
    leverage: int,
    *,
    confirmed: bool = True,
    margin_type: str = "ISOLATED",
    observed_leverage: int | None = None,
    error: str | None = None,
) -> LeverageApplyResult:
    observed = SymbolRiskConfig(
        symbol,
        leverage if observed_leverage is None else observed_leverage,
        margin_type,
    )
    return LeverageApplyResult(
        symbol=symbol,
        requested_leverage=leverage,
        requested_margin_type=margin_type,
        observed=observed,
        confirmed=confirmed,
        changed=True,
        error=error,
    )


class FakeClient:
    def __init__(self) -> None:
        self.configs: dict[str, SymbolRiskConfig] = {}
        self.batch_calls: list[tuple[tuple[str, ...], float | None]] = []
        self.ensure_calls: list[
            tuple[str, int, str, float | None, Callable[[], bool]]
        ] = []
        self.outcomes: list[LeverageApplyResult] = []

    def get_symbol_configs(
        self,
        symbols: Iterable[str],
        *,
        deadline_monotonic: float | None = None,
    ) -> list[SymbolRiskConfig]:
        requested = tuple(symbols)
        self.batch_calls.append((requested, deadline_monotonic))
        return [
            self.configs.get(symbol, SymbolRiskConfig(symbol, 1, "CROSSED"))
            for symbol in requested
        ]

    def ensure_symbol_config(
        self,
        symbol: str,
        leverage: int,
        margin_type: str,
        *,
        deadline_monotonic: float | None = None,
        should_continue: Callable[[], bool] = lambda: True,
    ) -> LeverageApplyResult:
        self.ensure_calls.append(
            (symbol, leverage, margin_type, deadline_monotonic, should_continue)
        )
        if self.outcomes:
            result = self.outcomes.pop(0)
        elif not should_continue():
            result = _result(
                symbol,
                leverage,
                confirmed=False,
                error="cancelled/stale",
            )
        else:
            result = _result(symbol, leverage)
        if result.confirmed and result.observed is not None:
            self.configs[symbol] = result.observed
        return result


def _controller(client: object, **kwargs: object) -> S8LeverageController:
    return S8LeverageController(
        client,
        clock=lambda: NOW,
        **kwargs,
    )


def test_records_are_frozen_and_target_generation_changes_only_with_target() -> None:
    client = FakeClient()
    controller = _controller(client)
    try:
        assert controller.set_target(3) == 1
        first = controller.confirm_before_entry("ethusdt")

        assert first.confirmed is True
        assert controller.desired["ETHUSDT"] == LeverageWorkItem(
            "ETHUSDT", 3, "ISOLATED", 1
        )
        assert controller.last_attempted["ETHUSDT"] == first
        assert controller.last_confirmed["ETHUSDT"] == first
        assert controller.set_target(3) == 1
        assert controller.set_target(1) == 2
        assert controller.desired["ETHUSDT"] == LeverageWorkItem(
            "ETHUSDT", 1, "ISOLATED", 2
        )
        assert controller.last_confirmed["ETHUSDT"] == first

        with pytest.raises(FrozenInstanceError):
            first.confirmed = False  # type: ignore[misc]
        with pytest.raises(FrozenInstanceError):
            first.item.leverage = 9  # type: ignore[misc]
    finally:
        controller.close()


def test_failed_unchanged_target_remains_retryable() -> None:
    client = FakeClient()
    client.outcomes = [
        _result("ETHUSDT", 3, confirmed=False, error="venue rejected"),
        _result("ETHUSDT", 3),
    ]
    controller = _controller(client)
    try:
        generation = controller.set_target(3)
        failed = controller.confirm_before_entry("ETHUSDT")
        assert failed.confirmed is False
        assert "ETHUSDT" not in controller.last_confirmed

        assert controller.set_target(3) == generation
        retried = controller.confirm_before_entry("ETHUSDT")
        assert retried.confirmed is True
        assert len(client.ensure_calls) == 2
    finally:
        controller.close()


def test_newer_failed_attempt_invalidates_same_generation_confirmation() -> None:
    client = FakeClient()
    controller = _controller(client)
    snapshot = RegimeSnapshot(
        state="A",
        target_leverage=3,
        source_open_ts=datetime(2026, 10, 23, 6, 0, tzinfo=UTC),
        calculated_at=NOW,
        data_status="healthy",
        detail="healthy",
    )
    try:
        controller.set_target(3)
        confirmed = controller.confirm_before_entry("ETHUSDT")
        client.outcomes.append(
            _result("ETHUSDT", 3, confirmed=False, error="drift correction failed")
        )

        failed = controller.confirm_before_entry("ETHUSDT")
        metadata = controller.metadata(snapshot, ["ETHUSDT"])

        assert failed.item.generation == confirmed.item.generation
        assert controller.last_confirmed["ETHUSDT"] == confirmed
        assert controller.last_attempted["ETHUSDT"] == failed
        assert controller.unconfirmed_symbols(["ETHUSDT"]) == ("ETHUSDT",)
        assert metadata["regime_unconfirmed_symbols"] == '["ETHUSDT"]'
        assert metadata["regime_last_error"] == "drift correction failed"
    finally:
        controller.close()


def test_background_batch_delegates_authoritative_drift_to_ensure() -> None:
    client = FakeClient()
    client.configs["ETHUSDT"] = SymbolRiskConfig("ETHUSDT", 2, "ISOLATED")
    controller = _controller(client)
    try:
        controller.set_target(3)
        assert controller.enqueue_open_symbols(["ETHUSDT"]) is True
        records = controller.harvest_background(wait=True)

        assert len(client.batch_calls) == 1
        assert [call[:3] for call in client.ensure_calls] == [
            ("ETHUSDT", 3, "ISOLATED")
        ]
        assert records[0].confirmed is True
    finally:
        controller.close()


class BlockingBatchClient(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()

    def get_symbol_configs(
        self,
        symbols: Iterable[str],
        *,
        deadline_monotonic: float | None = None,
    ) -> list[SymbolRiskConfig]:
        self.entered.set()
        assert self.release.wait(2.0)
        return super().get_symbol_configs(
            symbols, deadline_monotonic=deadline_monotonic
        )


def test_background_is_sorted_deduplicated_capped_and_single_flight() -> None:
    client = BlockingBatchClient()
    controller = _controller(client)
    symbols = [f"S{i:02d}USDT" for i in range(11, -1, -1)]
    try:
        controller.set_target(3)
        assert controller.enqueue_open_symbols(symbols + ["S03USDT"]) is True
        assert client.entered.wait(1.0)

        assert controller.enqueue_open_symbols(["S11USDT", "S10USDT"]) is False
        assert len(client.batch_calls) == 0
        client.release.set()
        controller.harvest_background(wait=True)

        requested = client.batch_calls[0][0]
        assert requested == tuple(sorted(set(symbols))[:10])
        assert len(requested) == 10
        assert controller.pending_symbols == ("S10USDT", "S11USDT")
    finally:
        client.release.set()
        controller.close()


def test_carry_forward_symbols_are_processed_before_fresh_heartbeat_work() -> None:
    client = FakeClient()
    controller = _controller(client)
    symbols = [f"S{i:02d}USDT" for i in range(12)]
    try:
        controller.set_target(3)
        controller.enqueue_open_symbols(symbols)
        controller.harvest_background(wait=True)
        assert controller.pending_symbols == ("S10USDT", "S11USDT")

        controller.enqueue_open_symbols(reversed(symbols))
        controller.harvest_background(wait=True)

        assert client.batch_calls[1][0] == ("S10USDT", "S11USDT")
    finally:
        controller.close()


class MutableMonotonic:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value


class BudgetClient(FakeClient):
    def __init__(self, monotonic: MutableMonotonic) -> None:
        super().__init__()
        self._monotonic = monotonic

    def ensure_symbol_config(
        self, *args: object, **kwargs: object
    ) -> LeverageApplyResult:
        result = super().ensure_symbol_config(*args, **kwargs)  # type: ignore[arg-type]
        self._monotonic.value += 11.0
        return result


def test_background_budget_returns_unfinished_symbols_for_next_enqueue() -> None:
    monotonic = MutableMonotonic()
    client = BudgetClient(monotonic)
    controller = _controller(client, monotonic=monotonic)
    try:
        controller.set_target(3)
        controller.enqueue_open_symbols(["AUSDT", "BUSDT", "CUSDT"])
        controller.harvest_background(wait=True)

        assert [call[0] for call in client.ensure_calls] == ["AUSDT"]
        assert controller.pending_symbols == ("BUSDT", "CUSDT")
    finally:
        controller.close()


class ThreadCheckingClient(FakeClient):
    def __init__(self, main_thread: int) -> None:
        super().__init__()
        self.main_thread = main_thread
        self.worker_threads: list[int] = []

    def get_symbol_configs(
        self, *args: object, **kwargs: object
    ) -> list[SymbolRiskConfig]:
        thread_id = threading.get_ident()
        assert thread_id != self.main_thread
        self.worker_threads.append(thread_id)
        return super().get_symbol_configs(*args, **kwargs)  # type: ignore[arg-type]


def test_worker_receives_immutable_items_and_does_not_touch_strategy_clock() -> None:
    main_thread = threading.get_ident()
    client = ThreadCheckingClient(main_thread)

    def main_thread_clock() -> datetime:
        assert threading.get_ident() == main_thread
        return NOW

    controller = S8LeverageController(client, clock=main_thread_clock)
    try:
        controller.set_target(3)
        controller.enqueue_open_symbols(["ETHUSDT"])
        controller.harvest_background(wait=True)
        assert client.worker_threads
    finally:
        controller.close()


class BlockingEnsureClient(FakeClient):
    def __init__(self, *, ignore_predicate: bool = False) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.ignore_predicate = ignore_predicate

    def ensure_symbol_config(
        self,
        symbol: str,
        leverage: int,
        margin_type: str,
        *,
        deadline_monotonic: float | None = None,
        should_continue: Callable[[], bool] = lambda: True,
    ) -> LeverageApplyResult:
        self.ensure_calls.append(
            (symbol, leverage, margin_type, deadline_monotonic, should_continue)
        )
        self.entered.set()
        assert self.release.wait(2.0)
        if not self.ignore_predicate and not should_continue():
            return _result(
                symbol,
                leverage,
                confirmed=False,
                error="cancelled/stale",
            )
        result = _result(symbol, leverage)
        self.configs[symbol] = result.observed  # type: ignore[assignment]
        return result


def test_pre_entry_deadline_includes_wait_for_controller_symbol_lock() -> None:
    client = BlockingEnsureClient(ignore_predicate=True)
    controller = _controller(client)
    try:
        controller.set_target(3)
        controller.enqueue_open_symbols(["ETHUSDT"])
        assert client.entered.wait(1.0)

        started = time.monotonic()
        record = controller.confirm_before_entry("ETHUSDT", timeout_s=0.05)
        elapsed = time.monotonic() - started

        assert record.confirmed is False
        assert "lock" in (record.error or "")
        assert elapsed < 0.5
    finally:
        client.release.set()
        controller.close()


def test_pre_entry_deadline_caps_constructor_and_call_requests_at_three_seconds() -> (
    None
):
    monotonic = MutableMonotonic()
    monotonic.value = 100.0
    client = FakeClient()
    controller = _controller(
        client,
        monotonic=monotonic,
        pre_entry_timeout_s=30.0,
    )
    try:
        controller.set_target(3)

        controller.confirm_before_entry("ETHUSDT")
        controller.confirm_before_entry("BTCUSDT", timeout_s=60.0)

        assert [call[3] for call in client.ensure_calls] == [103.0, 103.0]
    finally:
        controller.close()


def test_background_predicate_is_cancelled_by_newer_pre_entry_priority() -> None:
    client = BlockingEnsureClient()
    controller = _controller(client)
    try:
        controller.set_target(3)
        controller.enqueue_open_symbols(["ETHUSDT"])
        assert client.entered.wait(1.0)
        old_predicate = client.ensure_calls[0][4]

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(controller.confirm_before_entry, "ETHUSDT", 1.0)
            deadline = time.monotonic() + 1.0
            while old_predicate() and time.monotonic() < deadline:
                time.sleep(0.001)
            assert old_predicate() is False
            client.release.set()
            assert future.result(timeout=2.0).confirmed is True
    finally:
        client.release.set()
        controller.close()


def test_old_three_background_race_can_only_confirm_latest_one() -> None:
    client = BlockingEnsureClient()
    controller = _controller(client)
    try:
        assert controller.set_target(3) == 1
        controller.enqueue_open_symbols(["ETHUSDT"])
        assert client.entered.wait(1.0)

        assert controller.set_target(1) == 2
        with ThreadPoolExecutor(max_workers=1) as pool:
            entry = pool.submit(controller.confirm_before_entry, "ETHUSDT", 1.0)
            client.release.set()
            result = entry.result(timeout=2.0)

        controller.harvest_background(wait=True)
        assert result.confirmed is True
        assert result.item == LeverageWorkItem("ETHUSDT", 1, "ISOLATED", 2)
        assert client.configs["ETHUSDT"].leverage == 1
        assert controller.last_confirmed["ETHUSDT"] == result
    finally:
        client.release.set()
        controller.close()


def test_stale_confirmed_worker_result_cannot_overwrite_latest_confirmation() -> None:
    client = BlockingEnsureClient(ignore_predicate=True)
    controller = _controller(client)
    try:
        controller.set_target(3)
        controller.enqueue_open_symbols(["ETHUSDT"])
        assert client.entered.wait(1.0)
        controller.set_target(1)

        with ThreadPoolExecutor(max_workers=1) as pool:
            entry = pool.submit(controller.confirm_before_entry, "ETHUSDT", 1.0)
            client.release.set()
            latest = entry.result(timeout=2.0)

        assert latest.confirmed
        controller.harvest_background(wait=True)
        assert controller.last_confirmed["ETHUSDT"] == latest
        assert controller.last_confirmed["ETHUSDT"].item.leverage == 1
    finally:
        client.release.set()
        controller.close()


def test_partial_failure_does_not_replace_prior_confirmation() -> None:
    client = FakeClient()
    controller = _controller(client)
    try:
        controller.set_target(3)
        prior = controller.confirm_before_entry("ETHUSDT")
        controller.set_target(1)
        client.outcomes.append(
            _result(
                "ETHUSDT",
                1,
                confirmed=False,
                observed_leverage=3,
                error="leverage POST failed after margin changed",
            )
        )

        partial = controller.confirm_before_entry("ETHUSDT")
        assert partial.confirmed is False
        assert controller.last_attempted["ETHUSDT"] == partial
        assert controller.last_confirmed["ETHUSDT"] == prior
        assert controller.unconfirmed_symbols(["ETHUSDT"]) == ("ETHUSDT",)
    finally:
        controller.close()


def test_metadata_has_exact_keys_utc_json_and_conservative_error_clearing() -> None:
    client = FakeClient()
    controller = _controller(client)
    snapshot = RegimeSnapshot(
        state="C",
        target_leverage=2,
        source_open_ts=datetime(2026, 10, 23, 6, 0, tzinfo=UTC),
        calculated_at=NOW,
        data_status="healthy",
        detail="healthy",
    )
    try:
        controller.set_target(2)
        client.outcomes.append(
            _result("ETHUSDT", 2, confirmed=False, error="venue rejected")
        )
        controller.confirm_before_entry("ETHUSDT")

        metadata = controller.metadata(snapshot, ["BTCUSDT", "ETHUSDT"])
        assert set(metadata) == {
            "regime_state",
            "regime_source_open_ts",
            "regime_calculated_at",
            "regime_target_leverage",
            "regime_data_status",
            "regime_last_confirmed_at",
            "regime_unconfirmed_symbols",
            "regime_last_error",
        }
        assert metadata == {
            "regime_state": "C",
            "regime_source_open_ts": "2026-10-23T06:00:00Z",
            "regime_calculated_at": "2026-10-23T12:00:00Z",
            "regime_target_leverage": 2,
            "regime_data_status": "healthy",
            "regime_last_confirmed_at": None,
            "regime_unconfirmed_symbols": '["BTCUSDT","ETHUSDT"]',
            "regime_last_error": "venue rejected",
        }
        assert json.loads(metadata["regime_unconfirmed_symbols"]) == [
            "BTCUSDT",
            "ETHUSDT",
        ]

        controller.confirm_before_entry("BTCUSDT")
        controller.confirm_before_entry("ETHUSDT")
        cleared = controller.metadata(snapshot, ["ETHUSDT", "BTCUSDT"])
        assert cleared["regime_last_confirmed_at"] == "2026-10-23T12:00:00Z"
        assert cleared["regime_unconfirmed_symbols"] == "[]"
        assert cleared["regime_last_error"] is None
    finally:
        controller.close()


def test_metadata_uses_null_source_and_tracker_error_until_tracker_healthy() -> None:
    controller = _controller(FakeClient())
    snapshot = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail="BTC candles unavailable",
    )
    try:
        controller.set_target(1)
        metadata = controller.metadata(snapshot, [])
        assert metadata["regime_source_open_ts"] is None
        assert metadata["regime_last_error"] == "BTC candles unavailable"
    finally:
        controller.close()


def test_close_rejects_new_jobs_and_waits_for_in_flight_request() -> None:
    client = BlockingBatchClient()
    controller = _controller(client)
    controller.set_target(3)
    controller.enqueue_open_symbols(["ETHUSDT"])
    assert client.entered.wait(1.0)

    closed = threading.Event()
    closer = threading.Thread(target=lambda: (controller.close(), closed.set()))
    closer.start()
    try:
        assert closed.wait(0.05) is False
        assert controller.enqueue_open_symbols(["BTCUSDT"]) is False
        client.release.set()
        assert closed.wait(2.0)
        closer.join(1.0)
        assert not closer.is_alive()
    finally:
        client.release.set()
        closer.join(2.0)


def test_close_does_not_restore_unfinished_carry_after_join() -> None:
    monotonic = MutableMonotonic()
    controller = _controller(BudgetClient(monotonic), monotonic=monotonic)
    controller.set_target(3)
    controller.enqueue_open_symbols(["AUSDT", "BUSDT", "CUSDT"])

    controller.close()

    assert controller.pending_symbols == ()


def test_confirm_before_entry_after_close_fails_without_client_call() -> None:
    client = FakeClient()
    controller = _controller(client)
    controller.set_target(3)
    controller.confirm_before_entry("ETHUSDT")
    client.ensure_calls.clear()
    controller.close()

    record = controller.confirm_before_entry("ETHUSDT")

    assert record.confirmed is False
    assert record.error == "controller closed"
    assert client.ensure_calls == []
    assert controller.last_attempted["ETHUSDT"] == record
    assert controller.unconfirmed_symbols(["ETHUSDT"]) == ("ETHUSDT",)
