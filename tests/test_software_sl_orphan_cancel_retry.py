"""P01 / F1.1 regression — orphan exchange-SL cancellation retry queue.

Week 1 audit P01 (Development/audits/week1_critical_path/phase3_solutions/
refactorings/P01_F1_1_sl_retry_cancel.md): previously ``_clear_software_sl``
ran ``exchange.cancel_order`` inside a broad try/except, logged a warning on
failure, and then unconditionally popped the order_id from
``_exchange_sl_orders``. Net effect: a transient exchange failure at
position-close time left a live stop order on the exchange with no way for
the bot to clean it up — a textbook fail-open at the risk boundary.

The fix introduces ``_exchange_sl_cancel_attempts`` tracking and a
``_retry_orphan_sl_cancels`` bar-tick hook. On cancel failure the order_id
is retained, the failure is recorded, and the cancel is retried until it
succeeds or max_attempts is exhausted. First failure elevates to log.error
and fires a telegram alert.

Strategy_runtime.py uses relative imports and cannot be imported in isolation,
so this test follows the same AST-extraction pattern as the P06 regression
suite: parse the source, pluck the three target methods, and bind them to
a minimal Fake host class for focused unit exercises.
"""

from __future__ import annotations

import ast
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


RUNTIME_PY = Path(
    "/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration"
    "/Deployment_Engine/run/strategy_runtime.py"
)

TARGET_METHODS = (
    "_clear_software_sl",
    "_record_orphan_sl_cancel",
    "_retry_orphan_sl_cancels",
)


def _extract_methods() -> dict[str, str]:
    """Parse strategy_runtime.py and return {name: source} for target methods."""
    tree = ast.parse(RUNTIME_PY.read_text())
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.FunctionDef)
            and node.name in TARGET_METHODS
            and node.name not in found
        ):
            found[node.name] = textwrap.dedent(ast.unparse(node))
    missing = set(TARGET_METHODS) - set(found)
    assert not missing, f"P01 methods not found in strategy_runtime.py: {missing}"
    return found


class _StubLog:
    """Drop-in for the module-level `log` logger. Records levels for assertions."""

    def __init__(self):
        self.records: list[tuple[str, str]] = []

    def _emit(self, level, msg, *args):
        self.records.append((level, str(msg) % args if args else str(msg)))

    def debug(self, msg, *a, **kw):    self._emit("DEBUG", msg, *a)
    def info(self, msg, *a, **kw):     self._emit("INFO", msg, *a)
    def warning(self, msg, *a, **kw):  self._emit("WARNING", msg, *a)
    def error(self, msg, *a, **kw):    self._emit("ERROR", msg, *a)


@pytest.fixture(scope="module")
def bound_methods():
    """Compile the three P01 methods into a namespace we can bind to fakes."""
    sources = _extract_methods()
    ns: dict[str, Any] = {"time": time, "log": _StubLog()}
    for src in sources.values():
        exec(src, ns)
    return {name: ns[name] for name in TARGET_METHODS}


class _FakeExchange:
    """CCXT-shaped exchange stub — cancel_order raises or succeeds on cue."""

    def __init__(self):
        self.cancel_calls: list[tuple[str, str]] = []
        self.raise_on_cancel: Exception | None = None

    def cancel_order(self, order_id: str, symbol: str):
        self.cancel_calls.append((order_id, symbol))
        if self.raise_on_cancel is not None:
            raise self.raise_on_cancel
        return {"id": order_id, "status": "canceled"}


class _FakeRuntime:
    """Minimal host that satisfies the duck-typing surface of the three methods."""

    def __init__(self, *, software_sl_cfg: dict | None = None):
        self._software_sl_monitors: dict[str, dict] = {}
        self._exchange_sl_orders: dict[str, str] = {}
        self._exchange_sl_cancel_attempts: dict[str, dict] = {}
        self.config = SimpleNamespace(software_sl=software_sl_cfg or {})
        self._exchange = _FakeExchange()
        self.telegram_messages: list[str] = []
        self.db_updates: list[tuple[str, str]] = []

    # Duck-typed helpers the P01 methods call into.
    def _require_exchange(self, reason: str, sym: str):
        if self._exchange is None:
            return None, "exchange_unavailable"
        return self._exchange, None

    def _send_telegram(self, msg: str) -> None:
        self.telegram_messages.append(msg)

    def _update_sl_db(self, sym: str, new_state: str, **kwargs) -> None:
        self.db_updates.append((sym, new_state))


def _bind(runtime: _FakeRuntime, bound_methods: dict) -> None:
    """Attach the three extracted methods to a fake runtime instance."""
    from types import MethodType

    for name, fn in bound_methods.items():
        setattr(runtime, name, MethodType(fn, runtime))


def test_successful_cancel_pops_order_and_no_queue_entry(bound_methods):
    rt = _FakeRuntime()
    _bind(rt, bound_methods)
    rt._exchange_sl_orders["BTCUSDT"] = "ORDER-123"

    rt._clear_software_sl("BTCUSDT")

    assert "BTCUSDT" not in rt._exchange_sl_orders
    assert "BTCUSDT" not in rt._exchange_sl_cancel_attempts
    assert rt._exchange.cancel_calls == [("ORDER-123", "BTCUSDT/USDT:USDT")]
    assert rt.telegram_messages == []


def test_failed_cancel_retains_order_and_queues_retry(bound_methods):
    rt = _FakeRuntime()
    _bind(rt, bound_methods)
    rt._exchange_sl_orders["BTCUSDT"] = "ORDER-123"
    rt._exchange.raise_on_cancel = RuntimeError("network timeout")

    rt._clear_software_sl("BTCUSDT")

    # Pre-P01 bug would have popped this — now it MUST persist.
    assert rt._exchange_sl_orders["BTCUSDT"] == "ORDER-123"
    entry = rt._exchange_sl_cancel_attempts["BTCUSDT"]
    assert entry["order_id"] == "ORDER-123"
    assert entry["attempts"] == 1
    assert "network timeout" in entry["last_error"]
    # First-failure alert must fire.
    assert any("ORPHAN SL CANCEL" in msg for msg in rt.telegram_messages)


def test_retry_succeeds_clears_queue_and_order(bound_methods, monkeypatch):
    rt = _FakeRuntime()
    _bind(rt, bound_methods)
    rt._exchange_sl_orders["BTCUSDT"] = "ORDER-123"
    rt._exchange.raise_on_cancel = RuntimeError("boom")
    rt._clear_software_sl("BTCUSDT")

    # Fast-forward past the retry interval and let the cancel succeed.
    future = time.time() + 10_000
    monkeypatch.setattr(time, "time", lambda: future)
    rt._exchange.raise_on_cancel = None

    rt._retry_orphan_sl_cancels()

    assert "BTCUSDT" not in rt._exchange_sl_orders
    assert "BTCUSDT" not in rt._exchange_sl_cancel_attempts
    assert any("ORPHAN SL CLEARED" in msg for msg in rt.telegram_messages)


def test_retry_before_next_retry_ts_is_noop(bound_methods):
    rt = _FakeRuntime()
    _bind(rt, bound_methods)
    rt._exchange_sl_orders["BTCUSDT"] = "ORDER-123"
    rt._exchange.raise_on_cancel = RuntimeError("boom")
    rt._clear_software_sl("BTCUSDT")

    # No time advance → entry is not yet due. Retry must not touch exchange.
    cancel_calls_before = len(rt._exchange.cancel_calls)
    rt._retry_orphan_sl_cancels()
    assert len(rt._exchange.cancel_calls) == cancel_calls_before
    assert rt._exchange_sl_cancel_attempts["BTCUSDT"]["attempts"] == 1


def test_retry_escalates_after_max_attempts(bound_methods, monkeypatch):
    rt = _FakeRuntime(software_sl_cfg={"cancel_retry_max_attempts": 3})
    _bind(rt, bound_methods)
    rt._exchange_sl_orders["BTCUSDT"] = "ORDER-123"
    rt._exchange.raise_on_cancel = RuntimeError("persistent error")
    rt._clear_software_sl("BTCUSDT")  # attempt #1 (via the initial try)

    for bump in range(1, 5):
        future = time.time() + bump * 10_000
        monkeypatch.setattr(time, "time", lambda f=future: f)
        rt._retry_orphan_sl_cancels()

    # After max_attempts=3 the entry is force-dropped so the queue can't grow
    # unbounded, but the order_id is RETAINED in _exchange_sl_orders so the
    # orphan is visible to ops.
    assert "BTCUSDT" not in rt._exchange_sl_cancel_attempts
    assert rt._exchange_sl_orders["BTCUSDT"] == "ORDER-123"
    assert any("ORPHAN SL STUCK" in msg for msg in rt.telegram_messages)


def test_disabled_retry_flag_stops_retries(bound_methods, monkeypatch):
    rt = _FakeRuntime(software_sl_cfg={"cancel_retry_enabled": False})
    _bind(rt, bound_methods)
    rt._exchange_sl_orders["BTCUSDT"] = "ORDER-123"
    rt._exchange.raise_on_cancel = RuntimeError("boom")
    rt._clear_software_sl("BTCUSDT")

    future = time.time() + 10_000
    monkeypatch.setattr(time, "time", lambda: future)
    rt._exchange.raise_on_cancel = None
    cancel_calls_before = len(rt._exchange.cancel_calls)
    rt._retry_orphan_sl_cancels()

    # Retries disabled → no further cancel attempt, queue stays as-is.
    assert len(rt._exchange.cancel_calls) == cancel_calls_before
    assert "BTCUSDT" in rt._exchange_sl_cancel_attempts


def test_no_exchange_available_records_failure_not_crash(bound_methods):
    rt = _FakeRuntime()
    _bind(rt, bound_methods)
    rt._exchange_sl_orders["BTCUSDT"] = "ORDER-123"
    rt._exchange = None  # _require_exchange returns (None, "exchange_unavailable")

    rt._clear_software_sl("BTCUSDT")

    assert rt._exchange_sl_orders["BTCUSDT"] == "ORDER-123"
    entry = rt._exchange_sl_cancel_attempts["BTCUSDT"]
    assert entry["attempts"] == 1
    assert "exchange_unavailable" in entry["last_error"]


def test_clear_with_no_exchange_order_is_noop(bound_methods):
    rt = _FakeRuntime()
    _bind(rt, bound_methods)
    # Only the monitor is present — no exchange order to cancel.
    rt._software_sl_monitors["BTCUSDT"] = {"state": "SL_SOFTWARE_FINAL"}

    rt._clear_software_sl("BTCUSDT")

    assert "BTCUSDT" not in rt._software_sl_monitors
    assert rt._exchange.cancel_calls == []
    assert rt.db_updates == [("BTCUSDT", "SL_CLOSED")]


def test_repeated_failure_reuses_same_queue_entry(bound_methods, monkeypatch):
    rt = _FakeRuntime()
    _bind(rt, bound_methods)
    rt._exchange_sl_orders["BTCUSDT"] = "ORDER-123"
    rt._exchange.raise_on_cancel = RuntimeError("still failing")
    rt._clear_software_sl("BTCUSDT")
    assert rt._exchange_sl_cancel_attempts["BTCUSDT"]["attempts"] == 1
    first_seen = rt._exchange_sl_cancel_attempts["BTCUSDT"]["first_seen"]

    for bump in (1, 2):
        future = time.time() + bump * 10_000
        monkeypatch.setattr(time, "time", lambda f=future: f)
        rt._retry_orphan_sl_cancels()

    entry = rt._exchange_sl_cancel_attempts["BTCUSDT"]
    assert entry["attempts"] == 3
    # first_seen MUST be preserved across retries — it is the ops timer.
    assert entry["first_seen"] == first_seen
    # Only one telegram alert (the first-failure one) — retries stay quiet.
    assert sum("ORPHAN SL CANCEL" in m for m in rt.telegram_messages) == 1
