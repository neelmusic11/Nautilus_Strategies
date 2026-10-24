"""Generation-safe leverage confirmation and reconciliation for S8.

The strategy thread owns desired state and harvesting.  The single background
worker receives only immutable venue work and never calls Nautilus APIs.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import re
import threading
import time
from types import MappingProxyType
from typing import Any

from strategies.shared.futures_risk import LeverageApplyResult, SymbolRiskConfig


UTC = timezone.utc
MARGIN_TYPE = "ISOLATED"
PRE_ENTRY_TIMEOUT_S = 3.0
WORKER_BUDGET_S = 10.0
MAX_SYMBOLS_PER_JOB = 10
MAX_METADATA_ERROR_LENGTH = 512
MAX_METADATA_ERROR_SCAN_LENGTH = 4096

_CREDENTIAL_URI = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s]+",
)
_SENSITIVE_RENDERED_VALUE = (
    r'(?:"(?:\\.|[^"\\\r\n])*"|'
    r"'(?:\\.|[^'\\\r\n])*'|"
    r"%22(?:%(?!22)|[^%\r\n])*%22|"
    r"%27(?:%(?!27)|[^%\r\n])*%27|"
    r"[^,\s;&}\]]+)"
)
_SENSITIVE_VALUE = re.compile(
    r"(?ix)"
    r"(?P<label>"
    r"(?<![A-Za-z0-9_])(?:[\"']|%22|%27)?"
    r"(?:api[_ -]?key|apikey|x-mbx-apikey|signature|secret|token|password|passwd|dsn)"
    r"(?:[\"']|%22|%27)?(?:\s|%20)*(?:=|:|%3d|%3a)(?:\s|%20)*"
    r")" + _SENSITIVE_RENDERED_VALUE,
)
_AUTHORIZATION_VALUE = re.compile(
    r"(?ix)"
    r"(?P<label>"
    r"(?<![A-Za-z0-9_])(?:[\"']|%22|%27)?(?:proxy-)?authorization"
    r"(?:[\"']|%22|%27)?(?:\s|%20)*(?:=|:|%3d|%3a)(?:\s|%20)*"
    r"(?:(?:bearer|basic)(?:\s|%20)+)?"
    r")" + _SENSITIVE_RENDERED_VALUE,
)
_COOKIE_VALUE = re.compile(
    r"(?ix)"
    r"(?P<label>"
    r"(?<![A-Za-z0-9_])(?:[\"']|%22|%27)?(?:set-)?cookie"
    r"(?:[\"']|%22|%27)?(?:\s|%20)*(?:=|:|%3d|%3a)(?:\s|%20)*"
    r")"
    r'(?:"(?:\\.|[^"\\\r\n])*"|'
    r"'(?:\\.|[^'\\\r\n])*'|"
    r"%22(?:%(?!22)|[^%\r\n])*%22|"
    r"%27(?:%(?!27)|[^%\r\n])*%27|"
    r"[^,\r\n}\]]+)",
)


@dataclass(frozen=True)
class LeverageWorkItem:
    symbol: str
    leverage: int
    margin_type: str
    generation: int


@dataclass(frozen=True)
class ConfirmationRecord:
    item: LeverageWorkItem
    attempted_at: datetime
    confirmed_at: datetime | None
    confirmed: bool
    error: str | None


@dataclass(frozen=True)
class _BackgroundInput:
    item: LeverageWorkItem
    priority: int
    attempted_at: datetime
    scope_revision: int
    attempt_token: int


@dataclass(frozen=True)
class _WorkerOutcome:
    work: _BackgroundInput
    confirmed: bool
    error: str | None


@dataclass(frozen=True)
class _WorkerBatchResult:
    outcomes: tuple[_WorkerOutcome, ...]
    unfinished: tuple[_BackgroundInput, ...]


def _normalize_symbol(symbol: object) -> str:
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol is required")
    return symbol.strip().upper()


def _normalize_leverage(leverage: object) -> int:
    if isinstance(leverage, bool) or not isinstance(leverage, int):
        raise ValueError("target leverage must be an integer in [1, 125]")
    if not 1 <= leverage <= 125:
        raise ValueError("target leverage must be in [1, 125]")
    return leverage


def _utc(value: datetime, *, name: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _utc(value, name="metadata timestamp").isoformat().replace("+00:00", "Z")


def _result_matches(result: object, item: LeverageWorkItem) -> bool:
    observed = getattr(result, "observed", None)
    return bool(
        getattr(result, "confirmed", False)
        and getattr(result, "symbol", None) == item.symbol
        and getattr(result, "requested_leverage", None) == item.leverage
        and getattr(result, "requested_margin_type", None) == item.margin_type
        and observed == SymbolRiskConfig(item.symbol, item.leverage, item.margin_type)
    )


def _safe_raised_error(exc: BaseException, context: str) -> str:
    """Do not project arbitrary exception text, which may contain signed data."""

    return f"{context} ({type(exc).__name__})"


def _safe_metadata_error(error: object | None) -> str | None:
    """Return a bounded metadata-safe rendering of an untrusted error."""

    if error is None:
        return None
    try:
        text = str(error)
    except Exception as exc:
        text = _safe_raised_error(exc, "error rendering failed")
    text = text[:MAX_METADATA_ERROR_SCAN_LENGTH]
    text = _CREDENTIAL_URI.sub(r"\1[redacted]", text)
    text = _AUTHORIZATION_VALUE.sub(r"\g<label>[redacted]", text)
    text = _COOKIE_VALUE.sub(r"\g<label>[redacted]", text)
    text = _SENSITIVE_VALUE.sub(r"\g<label>[redacted]", text)
    return text[:MAX_METADATA_ERROR_LENGTH]


def _acquire_until(
    lock: threading.Lock,
    deadline: float,
    monotonic: Callable[[], float],
) -> bool:
    remaining = max(0.0, deadline - monotonic())
    return bool(remaining > 0.0 and lock.acquire(timeout=remaining))


def _run_background_batch(
    client: Any,
    batch: tuple[_BackgroundInput, ...],
    symbol_locks: Mapping[str, threading.Lock],
    is_current: Callable[[_BackgroundInput], bool],
    monotonic: Callable[[], float],
    budget_s: float,
) -> _WorkerBatchResult:
    """Run one bounded venue batch without touching strategy-owned objects."""

    deadline = monotonic() + budget_s
    symbols = tuple(work.item.symbol for work in batch)
    try:
        configs = client.get_symbol_configs(
            symbols,
            deadline_monotonic=deadline,
        )
        observed_by_symbol = {config.symbol: config for config in configs}
    except Exception as exc:
        error = _safe_raised_error(exc, "batch venue read failed")
        return _WorkerBatchResult(
            tuple(_WorkerOutcome(work, False, error) for work in batch),
            (),
        )

    outcomes: list[_WorkerOutcome] = []
    unfinished: list[_BackgroundInput] = []
    for index, work in enumerate(batch):
        if monotonic() >= deadline:
            unfinished.extend(batch[index:])
            break
        if not is_current(work):
            outcomes.append(_WorkerOutcome(work, False, "cancelled/stale"))
            continue

        item = work.item
        desired = SymbolRiskConfig(item.symbol, item.leverage, item.margin_type)
        if observed_by_symbol.get(item.symbol) == desired:
            if is_current(work) and monotonic() < deadline:
                outcomes.append(_WorkerOutcome(work, True, None))
            else:
                outcomes.append(_WorkerOutcome(work, False, "cancelled/stale"))
            continue

        symbol_lock = symbol_locks[item.symbol]
        if not _acquire_until(symbol_lock, deadline, monotonic):
            unfinished.extend(batch[index:])
            break
        try:
            if not is_current(work):
                outcomes.append(_WorkerOutcome(work, False, "cancelled/stale"))
                continue
            try:
                result = client.ensure_symbol_config(
                    item.symbol,
                    item.leverage,
                    item.margin_type,
                    deadline_monotonic=deadline,
                    should_continue=lambda work=work: is_current(work),
                )
            except Exception as exc:
                outcomes.append(
                    _WorkerOutcome(
                        work,
                        False,
                        _safe_raised_error(exc, "venue confirmation failed"),
                    )
                )
                continue

            if monotonic() >= deadline:
                outcomes.append(
                    _WorkerOutcome(work, False, "background deadline expired")
                )
                unfinished.extend(batch[index + 1 :])
                break
            if not is_current(work):
                outcomes.append(_WorkerOutcome(work, False, "cancelled/stale"))
                continue
            if _result_matches(result, item):
                outcomes.append(_WorkerOutcome(work, True, None))
            else:
                outcomes.append(
                    _WorkerOutcome(
                        work,
                        False,
                        getattr(result, "error", None)
                        or "authoritative confirmation did not match target",
                    )
                )
        finally:
            symbol_lock.release()

    return _WorkerBatchResult(tuple(outcomes), tuple(unfinished))


class S8LeverageController:
    """Coordinate desired generations and confirmed venue leverage for S8."""

    def __init__(
        self,
        client: Any,
        *,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        executor: Executor | None = None,
        pre_entry_timeout_s: float = PRE_ENTRY_TIMEOUT_S,
        worker_budget_s: float = WORKER_BUDGET_S,
    ) -> None:
        pre_entry_timeout = float(pre_entry_timeout_s)
        worker_budget = float(worker_budget_s)
        if not math.isfinite(pre_entry_timeout):
            raise ValueError("pre_entry_timeout_s must be finite")
        if pre_entry_timeout <= 0.0:
            raise ValueError("pre_entry_timeout_s must be positive")
        if not math.isfinite(worker_budget):
            raise ValueError("worker_budget_s must be finite")
        if not 0.0 < worker_budget <= WORKER_BUDGET_S:
            raise ValueError("worker_budget_s must be in (0, 10]")

        self._client = client
        self._clock = clock or (lambda: datetime.now(UTC))
        self._monotonic = monotonic
        self._pre_entry_timeout_s = min(pre_entry_timeout, PRE_ENTRY_TIMEOUT_S)
        self._worker_budget_s = worker_budget
        self._owns_executor = executor is None
        self._executor = executor or ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="s8-leverage",
        )

        self._state_lock = threading.RLock()
        self._foreground_condition = threading.Condition(self._state_lock)
        self._harvest_lock = threading.Lock()
        self._symbol_locks: dict[str, threading.Lock] = {}
        self._priorities: dict[str, int] = {}
        self._priority_counter = 0
        self._attempt_counter = 0
        self._latest_attempt_tokens: dict[str, int] = {}
        self._target_leverage: int | None = None
        self._generation = 0
        self._desired: dict[str, LeverageWorkItem] = {}
        self._last_attempted: dict[str, ConfirmationRecord] = {}
        self._last_confirmed: dict[str, ConfirmationRecord] = {}
        self._owned_symbols: set[str] = set()
        self._scope_revision = 0
        self._pending: OrderedDict[str, _BackgroundInput] = OrderedDict()
        self._future: Future[_WorkerBatchResult] | None = None
        self._last_error: str | None = None
        self._active_foreground = 0
        self._closed = False
        self._close_complete = False

    @property
    def generation(self) -> int:
        with self._state_lock:
            return self._generation

    @property
    def target_leverage(self) -> int | None:
        with self._state_lock:
            return self._target_leverage

    @property
    def desired(self) -> Mapping[str, LeverageWorkItem]:
        with self._state_lock:
            return MappingProxyType(dict(self._desired))

    @property
    def last_attempted(self) -> Mapping[str, ConfirmationRecord]:
        with self._state_lock:
            return MappingProxyType(dict(self._last_attempted))

    @property
    def last_confirmed(self) -> Mapping[str, ConfirmationRecord]:
        with self._state_lock:
            return MappingProxyType(dict(self._last_confirmed))

    @property
    def pending_symbols(self) -> tuple[str, ...]:
        with self._state_lock:
            return tuple(sorted(self._pending))

    def set_target(self, leverage: int) -> int:
        """Set the desired target and return its monotonic generation."""

        target = _normalize_leverage(leverage)
        with self._state_lock:
            if self._closed:
                raise RuntimeError("leverage controller is closed")
            if target == self._target_leverage:
                return self._generation
            self._target_leverage = target
            self._generation += 1
            for symbol in tuple(self._desired):
                self._desired[symbol] = LeverageWorkItem(
                    symbol,
                    target,
                    MARGIN_TYPE,
                    self._generation,
                )
            for symbol, pending in tuple(self._pending.items()):
                item = self._desired.get(symbol)
                if item is not None:
                    self._pending[symbol] = _BackgroundInput(
                        item,
                        self._priorities.get(symbol, pending.priority),
                        pending.attempted_at,
                        pending.scope_revision,
                        0,
                    )
            return self._generation

    def _desired_item_locked(self, symbol: str) -> LeverageWorkItem:
        if self._target_leverage is None:
            raise RuntimeError("set_target() must be called before venue work")
        item = LeverageWorkItem(
            symbol,
            self._target_leverage,
            MARGIN_TYPE,
            self._generation,
        )
        self._desired[symbol] = item
        self._symbol_locks.setdefault(symbol, threading.Lock())
        self._priorities.setdefault(symbol, 0)
        return item

    def _now(self) -> datetime:
        return _utc(self._clock(), name="clock result")

    def _record_locked(
        self,
        item: LeverageWorkItem,
        attempt_token: int,
        attempted_at: datetime,
        *,
        confirmed: bool,
        error: str | None,
        confirmed_at: datetime | None,
    ) -> ConfirmationRecord:
        record = ConfirmationRecord(
            item=item,
            attempted_at=attempted_at,
            confirmed_at=confirmed_at,
            confirmed=confirmed,
            error=error,
        )
        if (
            self._closed
            or self._latest_attempt_tokens.get(item.symbol) != attempt_token
        ):
            return record
        self._last_attempted[item.symbol] = record
        if confirmed:
            self._last_confirmed[item.symbol] = record
        elif error:
            self._last_error = error
        return record

    def _next_attempt_token_locked(self, symbol: str) -> int:
        self._attempt_counter += 1
        self._latest_attempt_tokens[symbol] = self._attempt_counter
        return self._attempt_counter

    def confirm_before_entry(
        self,
        symbol: str,
        timeout_s: float | None = None,
    ) -> ConfirmationRecord:
        """Synchronously confirm the latest target before an entry is allowed."""

        symbol_norm = _normalize_symbol(symbol)
        requested_timeout = (
            self._pre_entry_timeout_s if timeout_s is None else float(timeout_s)
        )
        if not math.isfinite(requested_timeout):
            raise ValueError("timeout_s must be finite")
        timeout = min(requested_timeout, PRE_ENTRY_TIMEOUT_S)
        if timeout <= 0.0:
            raise ValueError("timeout_s must be positive")
        deadline = self._monotonic() + timeout
        attempted_at = self._now()

        with self._foreground_condition:
            if self._closed:
                item = self._desired.get(symbol_norm) or LeverageWorkItem(
                    symbol_norm,
                    self._target_leverage or 1,
                    MARGIN_TYPE,
                    self._generation,
                )
                return ConfirmationRecord(
                    item,
                    attempted_at,
                    None,
                    False,
                    "controller closed",
                )
            item = self._desired_item_locked(symbol_norm)
            self._priority_counter += 1
            priority = self._priority_counter
            self._priorities[symbol_norm] = priority
            attempt_token = self._next_attempt_token_locked(symbol_norm)
            symbol_lock = self._symbol_locks[symbol_norm]
            self._active_foreground += 1

        try:
            return self._confirm_before_entry_active(
                item,
                priority,
                attempt_token,
                symbol_lock,
                deadline,
                attempted_at,
            )
        finally:
            with self._foreground_condition:
                self._active_foreground -= 1
                self._foreground_condition.notify_all()

    def _confirm_before_entry_active(
        self,
        item: LeverageWorkItem,
        priority: int,
        attempt_token: int,
        symbol_lock: threading.Lock,
        deadline: float,
        attempted_at: datetime,
    ) -> ConfirmationRecord:
        symbol_norm = item.symbol

        def current() -> bool:
            with self._state_lock:
                return (
                    not self._closed
                    and self._desired.get(symbol_norm) == item
                    and self._priorities.get(symbol_norm) == priority
                    and self._latest_attempt_tokens.get(symbol_norm) == attempt_token
                )

        if not _acquire_until(symbol_lock, deadline, self._monotonic):
            error = "timeout waiting for controller symbol lock"
            with self._state_lock:
                if current():
                    return self._record_locked(
                        item,
                        attempt_token,
                        attempted_at,
                        confirmed=False,
                        error=error,
                        confirmed_at=None,
                    )
            return ConfirmationRecord(item, attempted_at, None, False, error)

        try:
            if not current():
                return ConfirmationRecord(
                    item, attempted_at, None, False, "cancelled/stale before request"
                )
            try:
                result = self._client.ensure_symbol_config(
                    item.symbol,
                    item.leverage,
                    item.margin_type,
                    deadline_monotonic=deadline,
                    should_continue=current,
                )
            except Exception as exc:
                result = LeverageApplyResult(
                    symbol=item.symbol,
                    requested_leverage=item.leverage,
                    requested_margin_type=item.margin_type,
                    observed=None,
                    confirmed=False,
                    changed=False,
                    error=_safe_raised_error(exc, "venue confirmation failed"),
                )
        finally:
            symbol_lock.release()

        result_matches = _result_matches(result, item)
        result_error = getattr(result, "error", None)
        confirmed_at_candidate = self._now() if result_matches else None
        with self._state_lock:
            latest = (
                not self._closed
                and self._desired.get(symbol_norm) == item
                and self._priorities.get(symbol_norm) == priority
                and self._latest_attempt_tokens.get(symbol_norm) == attempt_token
            )
            within_deadline = self._monotonic() < deadline
            if not latest:
                return ConfirmationRecord(
                    item,
                    attempted_at,
                    None,
                    False,
                    "cancelled/stale before publication",
                )
            if not within_deadline:
                confirmed = False
                error = "pre-entry confirmation deadline expired"
            elif result_matches:
                confirmed = True
                error = None
            else:
                confirmed = False
                error = result_error or (
                    "authoritative confirmation did not match latest target"
                )
            return self._record_locked(
                item,
                attempt_token,
                attempted_at,
                confirmed=confirmed,
                error=error,
                confirmed_at=confirmed_at_candidate if confirmed else None,
            )

    def _background_current(self, work: _BackgroundInput) -> bool:
        with self._state_lock:
            return (
                not self._closed
                and self._desired.get(work.item.symbol) == work.item
                and self._priorities.get(work.item.symbol, 0) == work.priority
                and self._latest_attempt_tokens.get(work.item.symbol)
                == work.attempt_token
                and work.scope_revision == self._scope_revision
                and work.item.symbol in self._owned_symbols
            )

    def enqueue_open_symbols(self, symbols: Iterable[str]) -> bool:
        """Replace owned-symbol scope and submit at most one background job."""

        with self._state_lock:
            if self._closed:
                return False
        self.harvest_background()
        normalized = tuple(sorted({_normalize_symbol(symbol) for symbol in symbols}))
        attempted_at = self._now()
        with self._state_lock:
            if self._closed:
                return False
            if self._target_leverage is None:
                raise RuntimeError("set_target() must be called before venue work")
            owned = set(normalized)
            if owned != self._owned_symbols:
                self._scope_revision += 1
            self._owned_symbols = owned
            for symbol in tuple(self._pending):
                if symbol not in self._owned_symbols:
                    del self._pending[symbol]
            for symbol in normalized:
                item = self._desired_item_locked(symbol)
                self._pending[symbol] = _BackgroundInput(
                    item,
                    self._priorities[symbol],
                    attempted_at,
                    self._scope_revision,
                    0,
                )
            if self._future is not None or not self._pending:
                return False
            return self._submit_locked()

    def _submit_locked(self) -> bool:
        selected_symbols = tuple(self._pending)[:MAX_SYMBOLS_PER_JOB]
        pending_batch = tuple(self._pending.pop(symbol) for symbol in selected_symbols)
        batch = tuple(
            _BackgroundInput(
                work.item,
                work.priority,
                self._now(),
                work.scope_revision,
                self._next_attempt_token_locked(work.item.symbol),
            )
            for work in pending_batch
        )
        symbol_locks = MappingProxyType(
            {work.item.symbol: self._symbol_locks[work.item.symbol] for work in batch}
        )
        try:
            self._future = self._executor.submit(
                _run_background_batch,
                self._client,
                batch,
                symbol_locks,
                self._background_current,
                self._monotonic,
                self._worker_budget_s,
            )
        except Exception as exc:
            error = _safe_raised_error(exc, "background submission failed")
            self._last_error = error
            self._prepend_pending_locked(batch)
            for work in batch:
                self._record_locked(
                    work.item,
                    work.attempt_token,
                    work.attempted_at,
                    confirmed=False,
                    error=error,
                    confirmed_at=None,
                )
            self._future = None
            return False
        return True

    def harvest_background(
        self, *, wait: bool = False
    ) -> tuple[ConfirmationRecord, ...]:
        """Harvest a finished worker under controller state protection."""

        with self._harvest_lock:
            with self._state_lock:
                future = self._future
            if future is None or (not wait and not future.done()):
                return ()
            try:
                batch_result = future.result()
            except Exception as exc:
                with self._state_lock:
                    if self._future is future:
                        self._future = None
                        if not self._closed:
                            self._last_error = _safe_raised_error(
                                exc, "background worker failed"
                            )
                return ()

            harvested: list[ConfirmationRecord] = []
            completed_at: datetime | None = None
            with self._state_lock:
                if self._future is not future:
                    return ()
                self._future = None
                unfinished = tuple(
                    work
                    for work in batch_result.unfinished
                    if not self._closed and self._background_current(work)
                )
                self._prepend_pending_locked(unfinished)
                for outcome in batch_result.outcomes:
                    work = outcome.work
                    if not self._background_current(work):
                        continue
                    if outcome.confirmed and completed_at is None:
                        completed_at = self._now()
                    record = self._record_locked(
                        work.item,
                        work.attempt_token,
                        work.attempted_at,
                        confirmed=outcome.confirmed,
                        error=outcome.error,
                        confirmed_at=completed_at if outcome.confirmed else None,
                    )
                    harvested.append(record)
            return tuple(harvested)

    def _prepend_pending_locked(self, work_items: Iterable[_BackgroundInput]) -> None:
        pending = OrderedDict((work.item.symbol, work) for work in work_items)
        for symbol, work in self._pending.items():
            pending.setdefault(symbol, work)
        self._pending = pending

    def unconfirmed_symbols(
        self,
        owned_symbols: Iterable[str] | None = None,
    ) -> tuple[str, ...]:
        with self._state_lock:
            owned = (
                self._owned_symbols
                if owned_symbols is None
                else {_normalize_symbol(symbol) for symbol in owned_symbols}
            )
            unconfirmed: list[str] = []
            for symbol in sorted(owned):
                if not self._is_confirmed_locked(symbol):
                    unconfirmed.append(symbol)
            return tuple(unconfirmed)

    def _is_confirmed_locked(self, symbol: str) -> bool:
        if self._closed:
            return False
        desired = self._desired.get(symbol)
        confirmed = self._last_confirmed.get(symbol)
        attempted = self._last_attempted.get(symbol)
        if desired is None or confirmed is None or confirmed.item != desired:
            return False
        return not (
            attempted is not None
            and attempted.item == desired
            and not attempted.confirmed
        )

    def metadata(
        self,
        snapshot: Any,
        owned_symbols: Iterable[str],
    ) -> dict[str, object]:
        """Project the exact eight strategy metadata fields."""

        owned = tuple(sorted({_normalize_symbol(symbol) for symbol in owned_symbols}))
        with self._state_lock:
            unconfirmed = self.unconfirmed_symbols(owned)
            tracker_healthy = getattr(snapshot, "data_status") == "healthy"
            if not tracker_healthy:
                detail = getattr(snapshot, "detail", None)
                if detail:
                    self._last_error = _safe_metadata_error(detail)
            elif not unconfirmed:
                self._last_error = None

            safe_last_error = _safe_metadata_error(self._last_error)
            self._last_error = safe_last_error

            successful_times = [
                record.confirmed_at
                for record in self._last_confirmed.values()
                if record.confirmed_at is not None
            ]
            latest = max(successful_times) if successful_times else None
            return {
                "regime_state": getattr(snapshot, "state"),
                "regime_source_open_ts": _iso_utc(getattr(snapshot, "source_open_ts")),
                "regime_calculated_at": _iso_utc(getattr(snapshot, "calculated_at")),
                "regime_target_leverage": getattr(snapshot, "target_leverage"),
                "regime_data_status": getattr(snapshot, "data_status"),
                "regime_last_confirmed_at": _iso_utc(latest),
                "regime_unconfirmed_symbols": json.dumps(
                    unconfirmed,
                    separators=(",", ":"),
                ),
                "regime_last_error": safe_last_error,
            }

    def close(self) -> None:
        """Stop submissions and join the worker without cancelling requests."""

        with self._foreground_condition:
            if self._closed:
                while not self._close_complete:
                    self._foreground_condition.wait()
                return
            self._closed = True
            self._pending.clear()
            future = self._future

        try:
            if self._owns_executor:
                self._executor.shutdown(wait=True, cancel_futures=False)
            elif future is not None:
                try:
                    future.result()
                except Exception:
                    pass
        finally:
            with self._foreground_condition:
                while self._active_foreground:
                    self._foreground_condition.wait()
                self._future = None
                self._close_complete = True
                self._foreground_condition.notify_all()


__all__ = [
    "ConfirmationRecord",
    "LeverageWorkItem",
    "S8LeverageController",
]
