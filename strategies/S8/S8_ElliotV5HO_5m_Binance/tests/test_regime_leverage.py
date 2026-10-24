from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
import inspect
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


def _contains_marker(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


class InlineExecutor:
    def submit(self, fn, /, *args, **kwargs):
        future = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:
            future.set_exception(exc)
        return future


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


def test_same_generation_reenqueue_preserves_confirmation_until_failure_harvest() -> (
    None
):
    client = FakeClient()
    client.outcomes = [
        _result("ETHUSDT", 3),
        _result("ETHUSDT", 3, confirmed=False, error="drift correction failed"),
    ]
    controller = _controller(client, executor=InlineExecutor())
    healthy = RegimeSnapshot(
        state="A",
        target_leverage=3,
        source_open_ts=datetime(2026, 10, 23, 6, 0, tzinfo=UTC),
        calculated_at=NOW,
        data_status="healthy",
        detail="healthy",
    )
    unavailable = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail="prior tracker outage",
    )
    try:
        controller.set_target(3)
        assert controller.enqueue_open_symbols(["ETHUSDT"])
        first = controller.harvest_background(wait=True)
        assert first[0].confirmed is True
        assert (
            controller.metadata(unavailable, ["ETHUSDT"])["regime_last_error"]
            == "prior tracker outage"
        )

        client.configs["ETHUSDT"] = SymbolRiskConfig("ETHUSDT", 2, "ISOLATED")
        assert controller.enqueue_open_symbols(["ETHUSDT"])
        while_in_flight = controller.metadata(healthy, ["ETHUSDT"])

        assert while_in_flight["regime_unconfirmed_symbols"] == "[]"
        assert while_in_flight["regime_last_error"] is None

        failed = controller.harvest_background(wait=True)
        after_failure = controller.metadata(healthy, ["ETHUSDT"])
        assert failed[0].confirmed is False
        assert after_failure["regime_unconfirmed_symbols"] == '["ETHUSDT"]'
        assert after_failure["regime_last_error"] == "drift correction failed"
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


def test_oldest_pending_symbols_fill_batch_before_fresh_heartbeat_work() -> None:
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

        assert client.batch_calls[1][0] == (
            "S10USDT",
            "S11USDT",
            "S00USDT",
            "S01USDT",
            "S02USDT",
            "S03USDT",
            "S04USDT",
            "S05USDT",
            "S06USDT",
            "S07USDT",
        )
    finally:
        controller.close()


def test_fifo_full_heartbeats_process_all_twenty_five_symbols() -> None:
    client = FakeClient()
    controller = _controller(client)
    symbols = [f"S{i:02d}USDT" for i in range(25)]
    try:
        controller.set_target(3)
        for _ in range(3):
            controller.enqueue_open_symbols(reversed(symbols))
            controller.harvest_background(wait=True)

        first_three_batches = {
            symbol for batch, _ in client.batch_calls[:3] for symbol in batch
        }
        assert first_three_batches == set(symbols)
        assert [call[0] for call in client.ensure_calls[:25]] == symbols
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


class PauseBeforePublicationLock:
    """Pause the foreground at its direct pre-publication state-lock acquire."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._main_thread = threading.get_ident()
        self._armed = threading.Event()
        self.entered = threading.Event()
        self.resume = threading.Event()

    def acquire(self, *args: object, **kwargs: object) -> bool:
        caller = inspect.currentframe()
        caller = caller.f_back.f_back if caller and caller.f_back else None
        if (
            self._armed.is_set()
            and threading.get_ident() != self._main_thread
            and caller is not None
            and caller.f_code.co_name == "_confirm_before_entry_active"
        ):
            self._armed.clear()
            self.entered.set()
            assert self.resume.wait(2.0)
        return self._lock.acquire(*args, **kwargs)  # type: ignore[arg-type]

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> PauseBeforePublicationLock:
        self.acquire()
        return self

    def __exit__(self, *args: object) -> None:
        self.release()

    def _release_save(self) -> object:
        return self._lock._release_save()  # type: ignore[attr-defined]

    def _acquire_restore(self, state: object) -> None:
        self._lock._acquire_restore(state)  # type: ignore[attr-defined]

    def _is_owned(self) -> bool:
        return self._lock._is_owned()  # type: ignore[attr-defined]

    def arm(self) -> None:
        self._armed.set()


class ArmPublicationBarrierClient(FakeClient):
    def __init__(self, barrier: PauseBeforePublicationLock) -> None:
        super().__init__()
        self._barrier = barrier

    def ensure_symbol_config(
        self, *args: object, **kwargs: object
    ) -> LeverageApplyResult:
        result = super().ensure_symbol_config(*args, **kwargs)  # type: ignore[arg-type]
        self._barrier.arm()
        return result


def test_older_foreground_cannot_overwrite_newer_harvested_background() -> None:
    barrier_lock = PauseBeforePublicationLock()
    client = ArmPublicationBarrierClient(barrier_lock)
    controller = _controller(client)
    controller.set_target(3)
    controller._state_lock = barrier_lock  # type: ignore[assignment]
    controller._foreground_condition = threading.Condition(barrier_lock)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            older = pool.submit(controller.confirm_before_entry, "ETHUSDT", 1.0)
            assert barrier_lock.entered.wait(1.0)

            controller.enqueue_open_symbols(["ETHUSDT"])
            harvested = controller.harvest_background(wait=True)
            latest = controller.last_confirmed["ETHUSDT"]
            assert harvested == (latest,)

            barrier_lock.resume.set()
            stale = older.result(timeout=2.0)

        assert stale.confirmed is False
        assert controller.last_attempted["ETHUSDT"] == latest
        assert controller.last_confirmed["ETHUSDT"] == latest
    finally:
        barrier_lock.resume.set()
        controller.close()


def test_target_change_after_optimistic_check_cannot_return_stale_success() -> None:
    barrier_lock = PauseBeforePublicationLock()
    client = ArmPublicationBarrierClient(barrier_lock)
    controller = _controller(client)
    controller.set_target(3)
    controller._state_lock = barrier_lock  # type: ignore[assignment]
    controller._foreground_condition = threading.Condition(barrier_lock)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            foreground = pool.submit(controller.confirm_before_entry, "ETHUSDT", 1.0)
            assert barrier_lock.entered.wait(1.0)

            controller.set_target(1)
            barrier_lock.resume.set()
            result = foreground.result(timeout=2.0)

        assert result.confirmed is False
        assert result.confirmed_at is None
        assert result.error == "cancelled/stale before publication"
        assert "ETHUSDT" not in controller.last_confirmed
    finally:
        barrier_lock.resume.set()
        controller.close()


def test_deadline_expiry_after_optimistic_check_cannot_return_success() -> None:
    monotonic = MutableMonotonic()
    barrier_lock = PauseBeforePublicationLock()
    client = ArmPublicationBarrierClient(barrier_lock)
    controller = _controller(client, monotonic=monotonic)
    controller.set_target(3)
    controller._state_lock = barrier_lock  # type: ignore[assignment]
    controller._foreground_condition = threading.Condition(barrier_lock)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            foreground = pool.submit(controller.confirm_before_entry, "ETHUSDT", 3.0)
            assert barrier_lock.entered.wait(1.0)

            monotonic.value = 4.0
            barrier_lock.resume.set()
            result = foreground.result(timeout=2.0)

        assert result.confirmed is False
        assert result.confirmed_at is None
        assert result.error == "pre-entry confirmation deadline expired"
        assert "ETHUSDT" not in controller.last_confirmed
    finally:
        barrier_lock.resume.set()
        controller.close()


def test_confirmation_timestamp_cannot_push_success_past_deadline() -> None:
    monotonic = MutableMonotonic()
    clock_calls = 0

    def deadline_advancing_clock() -> datetime:
        nonlocal clock_calls
        clock_calls += 1
        if clock_calls == 2:
            monotonic.value = 0.051
        return NOW

    controller = S8LeverageController(
        FakeClient(),
        clock=deadline_advancing_clock,
        monotonic=monotonic,
    )
    try:
        controller.set_target(3)

        result = controller.confirm_before_entry("ETHUSDT", timeout_s=0.05)

        assert result.confirmed is False
        assert result.confirmed_at is None
        assert result.error == "pre-entry confirmation deadline expired"
        assert controller.last_attempted["ETHUSDT"] == result
        assert "ETHUSDT" not in controller.last_confirmed
    finally:
        controller.close()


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


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf")])
def test_constructor_rejects_non_finite_timeouts(invalid: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        _controller(FakeClient(), pre_entry_timeout_s=invalid)
    with pytest.raises(ValueError, match="finite"):
        _controller(FakeClient(), worker_budget_s=invalid)


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), float("-inf")])
def test_confirm_before_entry_rejects_non_finite_timeout(invalid: float) -> None:
    controller = _controller(FakeClient())
    try:
        controller.set_target(3)

        with pytest.raises(ValueError, match="finite"):
            controller.confirm_before_entry("ETHUSDT", timeout_s=invalid)

        assert controller.desired == {}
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


def test_removed_owned_symbols_are_not_mutated_after_batched_read() -> None:
    client = BlockingBatchClient()
    controller = _controller(client)
    all_symbols = [f"S{i:02d}USDT" for i in range(12)]
    try:
        controller.set_target(3)
        controller.enqueue_open_symbols(all_symbols)
        assert client.entered.wait(1.0)

        controller.enqueue_open_symbols(["S10USDT", "S11USDT"])
        client.release.set()
        controller.harvest_background(wait=True)

        assert client.ensure_calls == []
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


def test_metadata_redacts_and_bounds_untrusted_error_detail() -> None:
    markers = (
        "metadata-password-sentinel",
        "explicit-password-sentinel",
        "signature-sentinel",
        "api-key-sentinel",
    )
    detail = (
        "postgresql://regime:metadata-password-sentinel@db.internal/regime "
        "password=explicit-password-sentinel "
        "signature=signature-sentinel api_key=api-key-sentinel " + "context " * 200
    )
    controller = _controller(FakeClient())
    snapshot = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail=detail,
    )
    try:
        metadata = controller.metadata(snapshot, [])
        error = metadata["regime_last_error"]

        assert isinstance(error, str)
        error_is_safe = not _contains_marker(error, markers)
        assert error_is_safe
        assert len(error) <= 512
        assert "[redacted]" in error
    finally:
        controller.close()


@pytest.mark.parametrize(
    ("detail", "marker"),
    (
        (
            'venue rejected {"api_key":"json-secret-sentinel"}; retryable',
            "json-secret-sentinel",
        ),
        (
            "venue rejected {'password': 'dict-secret-sentinel'}; retryable",
            "dict-secret-sentinel",
        ),
        (
            'venue rejected {"X-MBX-APIKEY" : "header-secret-sentinel"}; retryable',
            "header-secret-sentinel",
        ),
        (
            'venue rejected {"ApI_KeY"  :  "case-spacing-secret-sentinel"}; retryable',
            "case-spacing-secret-sentinel",
        ),
        (
            "venue rejected %22api_key%22%3A%20%22encoded-json-secret-sentinel%22; retryable",
            "encoded-json-secret-sentinel",
        ),
        (
            "venue rejected %27PASSWORD%27%3D%27encoded-dict-secret-sentinel%27; retryable",
            "encoded-dict-secret-sentinel",
        ),
    ),
    ids=(
        "json",
        "python-dict",
        "quoted-binance-header",
        "case-and-spacing",
        "url-encoded-json-separators",
        "url-encoded-dict-separators",
    ),
)
def test_metadata_redacts_quoted_and_encoded_sensitive_values(
    detail: str,
    marker: str,
) -> None:
    controller = _controller(FakeClient())
    snapshot = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail=detail,
    )
    try:
        error = controller.metadata(snapshot, [])["regime_last_error"]

        assert isinstance(error, str)
        safety_checks = (
            not _contains_marker(error, (marker,)),
            "venue rejected" in error,
            "retryable" in error,
            "[redacted]" in error,
        )
        assert all(safety_checks)
    finally:
        controller.close()


@pytest.mark.parametrize(
    ("detail", "markers"),
    (
        (
            "venue rejected Authorization: Bearer bearer-secret-sentinel\nretryable",
            ("bearer-secret-sentinel",),
        ),
        (
            "venue rejected Cookie: session_id=cookie-secret-sentinel; csrf=csrf-secret-sentinel, retryable",
            ("cookie-secret-sentinel", "csrf-secret-sentinel"),
        ),
    ),
    ids=("authorization-bearer", "cookie"),
)
def test_metadata_redacts_credential_headers(
    detail: str,
    markers: tuple[str, ...],
) -> None:
    controller = _controller(FakeClient())
    snapshot = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail=detail,
    )
    try:
        error = controller.metadata(snapshot, [])["regime_last_error"]

        assert isinstance(error, str)
        safety_checks = (
            not _contains_marker(error, markers),
            "venue rejected" in error,
            "retryable" in error,
            "[redacted]" in error,
        )
        assert all(safety_checks)
    finally:
        controller.close()


@pytest.mark.parametrize(
    ("detail", "expected", "markers"),
    (
        (
            "venue rejected Authorization: Custom custom-secret-sentinel",
            "venue rejected Authorization: [redacted]",
            ("custom-secret-sentinel",),
        ),
        (
            "venue rejected\n"
            'Authorization: Digest username="digest-user-sentinel", '
            'realm="venue", response="digest-response-sentinel"\n'
            "retryable on next line",
            "venue rejected\nAuthorization: [redacted]\nretryable on next line",
            ("digest-user-sentinel", "digest-response-sentinel"),
        ),
        (
            "venue rejected Proxy-Authorization: NTLM ntlm-secret-sentinel",
            "venue rejected Proxy-Authorization: [redacted]",
            ("ntlm-secret-sentinel",),
        ),
        (
            "venue rejected aUtHoRiZaTiOn   =   Custom case-secret-sentinel",
            "venue rejected aUtHoRiZaTiOn   =   [redacted]",
            ("case-secret-sentinel",),
        ),
        (
            'venue rejected {"Authorization":"Custom quoted-secret-sentinel"}\n'
            "safe context",
            'venue rejected {"Authorization":[redacted]\nsafe context',
            ("quoted-secret-sentinel",),
        ),
        (
            "venue rejected %22Proxy-Authorization%22%3A%20NTLM "
            "encoded-secret-sentinel",
            "venue rejected %22Proxy-Authorization%22%3A%20[redacted]",
            ("encoded-secret-sentinel",),
        ),
    ),
    ids=(
        "custom-scheme",
        "digest-comma-parameters-and-multiline-context",
        "proxy-ntlm",
        "case-and-spacing",
        "quoted-json-ish",
        "url-encoded-separator",
    ),
)
def test_metadata_redacts_entire_authorization_header_line(
    detail: str,
    expected: str,
    markers: tuple[str, ...],
) -> None:
    controller = _controller(FakeClient())
    snapshot = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail=detail,
    )
    try:
        error = controller.metadata(snapshot, [])["regime_last_error"]

        assert isinstance(error, str)
        safety_checks = (
            error == expected,
            not _contains_marker(error, markers),
        )
        assert all(safety_checks)
    finally:
        controller.close()


def test_metadata_bounds_long_authorization_header_redaction_time() -> None:
    detail = "Authorization: Digest " + ("a=" + "x" * 100 + ",") * 20_000
    controller = _controller(FakeClient())
    snapshot = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail=detail,
    )
    try:
        started_at = time.perf_counter()
        error = controller.metadata(snapshot, [])["regime_last_error"]
        elapsed_s = time.perf_counter() - started_at

        assert error == "Authorization: [redacted]"
        assert elapsed_s < 2.0
    finally:
        controller.close()


def test_metadata_preserves_harmless_error_context() -> None:
    detail = (
        "authorization failed because venue clock skewed; "
        "cookie parser disabled; token bucket exhausted; API key permissions missing"
    )
    controller = _controller(FakeClient())
    snapshot = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail=detail,
    )
    try:
        assert controller.metadata(snapshot, [])["regime_last_error"] == detail
    finally:
        controller.close()


def test_metadata_bounds_long_adversarial_error_before_redaction() -> None:
    detail = '"api_key"' + ("%2\\\"'" * 250_000)
    controller = _controller(FakeClient())
    snapshot = RegimeSnapshot(
        state="D",
        target_leverage=1,
        source_open_ts=None,
        calculated_at=NOW,
        data_status="missing",
        detail=detail,
    )
    try:
        error = controller.metadata(snapshot, [])["regime_last_error"]

        assert isinstance(error, str)
        assert len(error) <= 512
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


def test_close_waits_for_foreground_and_rejects_its_late_result() -> None:
    client = BlockingEnsureClient(ignore_predicate=True)
    controller = _controller(client)
    controller.set_target(3)
    closed = threading.Event()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            foreground = pool.submit(controller.confirm_before_entry, "ETHUSDT", 1.0)
            assert client.entered.wait(1.0)
            closer = threading.Thread(target=lambda: (controller.close(), closed.set()))
            closer.start()
            assert closed.wait(0.05) is False

            client.release.set()
            result = foreground.result(timeout=2.0)
            assert closed.wait(2.0)
            closer.join(1.0)

        assert result.confirmed is False
        assert "ETHUSDT" not in controller.last_confirmed
        assert "ETHUSDT" not in controller.last_attempted
    finally:
        client.release.set()
        controller.close()


def test_confirm_before_entry_after_close_fails_without_client_call() -> None:
    client = FakeClient()
    controller = _controller(client)
    controller.set_target(3)
    prior = controller.confirm_before_entry("ETHUSDT")
    client.ensure_calls.clear()
    generation = controller.generation
    desired = controller.desired
    controller.close()

    record = controller.confirm_before_entry("ETHUSDT")

    assert record.confirmed is False
    assert record.error == "controller closed"
    assert client.ensure_calls == []
    assert controller.last_attempted["ETHUSDT"] == prior
    assert controller.unconfirmed_symbols(["ETHUSDT"]) == ("ETHUSDT",)
    with pytest.raises(RuntimeError, match="closed"):
        controller.set_target(1)
    assert controller.generation == generation
    assert controller.desired == desired
    assert controller.enqueue_open_symbols(["BTCUSDT"]) is False


def test_close_does_not_shut_down_injected_executor() -> None:
    client = FakeClient()
    shared = ThreadPoolExecutor(max_workers=1)
    controller = _controller(client, executor=shared)
    try:
        controller.set_target(3)
        controller.enqueue_open_symbols(["ETHUSDT"])
        controller.harvest_background(wait=True)

        controller.close()

        assert shared.submit(lambda: 42).result(timeout=1.0) == 42
    finally:
        controller.close()
        shared.shutdown(wait=True)
