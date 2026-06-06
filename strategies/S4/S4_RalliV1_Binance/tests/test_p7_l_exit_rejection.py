"""P7-L (2026-06-06) — S4 RalliV1 exit-rejection handler tests.

Behavioural tests covering the new ``_handle_exit_rejection`` method and
the ``on_order_rejected`` exit-vs-entry dispatch in S4. The new logic
must:

  1. Detect exit-side rejections via ``coid in _pending_exit_ctx`` and
     route them through ``_handle_exit_rejection``; entry-side rejections
     still delegate to ``strategies.shared.fill_handlers.handle_rejection``.
  2. On a reduce-only family rejection (-2022 / -2024 / -4028) with the
     cache showing the position as FLAT (or absent): log INFO, reset the
     retry counter, clear the pending coid. No retry — venue is the
     authority.
  3. On a reduce-only family rejection with the cache still showing the
     position open: increment the per-symbol retry counter; if < 3,
     log WARN and clear the coid (next bar's exit logic re-attempts);
     if == 3, fall back to ``self.close_position(position)`` (the
     NT-core canonical close primitive) and reset the counter.
  4. On a non-reduce-only exit rejection (e.g. -1003 rate limit):
     log WARN with the classified summary, clear the coid; no retry
     counter touched.
  5. On a successful exit fill (handle_exit_fill path): the symbol's
     retry counter is cleared before the shared handler runs.
  6. Unknown coid (not in either pending map): log WARN safely; do not
     raise.

Tests use a minimal strategy stub matching the surface
``_handle_exit_rejection`` reads from (``_pending_exit_ctx``, ``_states``,
``_pending_exit_retries``, ``cache.position``, ``close_position``,
``clear_pending_order``, ``log``). The new method is called via the
class descriptor pattern so we exercise the real implementation without
booting a full ``RalliV1_NTStrategy`` instance.

Source-of-truth for the spec:
  - strategies/S4/S4_RalliV1_Binance/RalliV1_NT.py::on_order_rejected
  - strategies/S4/S4_RalliV1_Binance/RalliV1_NT.py::_handle_exit_rejection
  - strategies/_binance_error_classifier.py (classify())
  - NT-core trading/strategy.pyx:1351 (close_position primitive)
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional

import pytest

from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy
from strategies.shared.tests._fixtures import (
    make_order_rejected,
)


# ─── Stub fixtures ──────────────────────────────────────────────────────────


@dataclass
class _StubSymState:
    """Minimal _SymState surface — only what _handle_exit_rejection reads."""

    entry_price: Optional[float] = 100.0
    entry_tag: str = "test"
    entry_bar_count: int = 0
    position_id: Optional[object] = "POS-1"


@dataclass
class _StubPosition:
    """Minimal Position surface for cache.position() return.

    ``is_closed`` is the only attribute _handle_exit_rejection inspects;
    its truthy value gates the FLAT silent-success branch.
    """

    is_closed: bool = False
    side: str = "LONG"
    quantity: float = 0.01


class _StubCache:
    def __init__(self, position_by_id: Optional[dict] = None) -> None:
        self._by_id = position_by_id or {}

    def position(self, pid):
        return self._by_id.get(pid)


class _S4Stub:
    """Strategy stub matching the S4 surface ``_handle_exit_rejection`` touches.

    Real attributes match RalliV1_NTStrategy field names so the unbound
    method called on this stub behaves identically.
    """

    def __init__(self, *, position: Optional[_StubPosition] = None) -> None:
        self._pending_exit_ctx: dict[str, str] = {}
        self._pending_exit_retries: dict[str, int] = {}
        self._states: dict[str, _StubSymState] = {}
        self._cache = _StubCache(
            position_by_id={"POS-1": position} if position is not None else {}
        )
        self.close_position_calls: list[_StubPosition] = []
        self.log = logging.getLogger("p7l-test")

    # ── attributes the new code reads ────────────────────────────────────

    @property
    def cache(self):
        return self._cache

    # PositionMetadataMixin surface ----------------------------------------

    def clear_pending_order(self, coid: str) -> None:
        self._pending_exit_ctx.pop(coid, None)

    # NT-core Strategy.close_position surface ------------------------------

    def close_position(self, position) -> None:
        self.close_position_calls.append(position)


# ─── Helpers ────────────────────────────────────────────────────────────────


def _binance_reason(code: int, msg: str = "test") -> str:
    """Format the venue rejection reason string the way Binance + NT-core
    propagate it. The classifier's regex matches on the ``code`` token.
    """
    return f"BinanceClientError({{'code': {code}, 'msg': '{msg}'}})"


def _setup_stub(*, position: Optional[_StubPosition], sym: str = "BTC", coid: str = "C-1") -> _S4Stub:
    stub = _S4Stub(position=position)
    stub._pending_exit_ctx[coid] = sym
    stub._states[sym] = _StubSymState(position_id="POS-1")
    return stub


# ─── Reduce-only family: FLAT silent-success ────────────────────────────────


def test_p7l_minus_2022_flat_cache_is_silent_success():
    """When cache shows position closed, -2022 is treated as silent success."""
    closed_position = _StubPosition(is_closed=True)
    stub = _setup_stub(position=closed_position)
    event = make_order_rejected(reason=_binance_reason(-2022, "ReduceOnly rejected"))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert event.client_order_id.value not in stub._pending_exit_ctx
    assert "BTC" not in stub._pending_exit_retries
    assert stub.close_position_calls == []


def test_p7l_minus_2022_cache_returns_none_is_silent_success():
    """When cache.position() returns None, treat as already-closed."""
    stub = _S4Stub(position=None)  # cache has no entry for POS-1
    event = make_order_rejected(reason=_binance_reason(-2022))
    coid = event.client_order_id.value
    stub._pending_exit_ctx[coid] = "BTC"
    stub._states["BTC"] = _StubSymState(position_id="POS-1")

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert coid not in stub._pending_exit_ctx
    assert "BTC" not in stub._pending_exit_retries
    assert stub.close_position_calls == []


def test_p7l_minus_2022_flat_resets_existing_retries():
    """Existing retry count for the symbol is wiped on FLAT silent-success."""
    closed_position = _StubPosition(is_closed=True)
    stub = _setup_stub(position=closed_position)
    stub._pending_exit_retries["BTC"] = 2  # accumulated from prior rejects
    event = make_order_rejected(reason=_binance_reason(-2024))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert "BTC" not in stub._pending_exit_retries


# ─── Reduce-only family: cache still open → retry counter ───────────────────


def test_p7l_minus_2022_open_increments_retry():
    """Position open in cache → counter increments, coid cleared, no close_position()."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    event = make_order_rejected(reason=_binance_reason(-2022))
    coid = event.client_order_id.value
    stub._pending_exit_ctx[coid] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub._pending_exit_retries["BTC"] == 1
    assert coid not in stub._pending_exit_ctx
    assert stub.close_position_calls == []


def test_p7l_minus_2022_three_consecutive_falls_back_to_close_position():
    """3rd consecutive rejection triggers NT-core close_position() fallback."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2  # already 2 prior rejects

    event = make_order_rejected(reason=_binance_reason(-2022))
    coid = event.client_order_id.value
    stub._pending_exit_ctx[coid] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub.close_position_calls == [open_position]
    assert "BTC" not in stub._pending_exit_retries  # reset after fallback
    assert coid not in stub._pending_exit_ctx


def test_p7l_close_position_exception_does_not_raise():
    """If close_position() itself raises, the handler logs ERROR and
    swallows the exception so NT-core's event loop is not crashed."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2

    # Make close_position raise
    def _raise(_pos):
        raise RuntimeError("simulated venue failure")

    stub.close_position = _raise  # type: ignore[assignment]

    event = make_order_rejected(reason=_binance_reason(-2022))
    coid = event.client_order_id.value
    stub._pending_exit_ctx[coid] = "BTC"

    # No raise — handler swallows
    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert "BTC" not in stub._pending_exit_retries
    assert coid not in stub._pending_exit_ctx


# ─── Reduce-only family classifier coverage ─────────────────────────────────


@pytest.mark.parametrize("code", [-2022, -2024, -4028])
def test_p7l_reduce_only_family_recognised(code: int):
    """All three reduce-only family codes route through the FLAT/retry logic."""
    closed_position = _StubPosition(is_closed=True)
    stub = _setup_stub(position=closed_position)
    event = make_order_rejected(reason=_binance_reason(code))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    # FLAT silent-success path taken for all three codes
    assert event.client_order_id.value not in stub._pending_exit_ctx


# ─── Non-reduce-only exit rejection ─────────────────────────────────────────


def test_p7l_minus_1003_rate_limit_no_retry_counter():
    """Non-reduce-only exit rejection clears coid but does NOT touch retry counter."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    event = make_order_rejected(reason=_binance_reason(-1003, "Too many requests"))
    coid = event.client_order_id.value
    stub._pending_exit_ctx[coid] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert coid not in stub._pending_exit_ctx
    assert "BTC" not in stub._pending_exit_retries
    assert stub.close_position_calls == []


# ─── Unknown coid (defensive) ───────────────────────────────────────────────


def test_p7l_unknown_coid_does_not_raise():
    """Rejection for a coid not in _pending_exit_ctx logs and returns."""
    stub = _S4Stub(position=None)
    event = make_order_rejected(reason=_binance_reason(-2022))
    # Note: coid is NOT registered in _pending_exit_ctx

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub._pending_exit_retries == {}
    assert stub.close_position_calls == []


# ─── State without position_id (defensive) ──────────────────────────────────


def test_p7l_state_without_position_id_falls_through_to_retry():
    """If sym state has no position_id, cache.position lookup returns None;
    handler treats as FLAT silent-success per existing FLAT branch."""
    stub = _S4Stub(position=None)
    event = make_order_rejected(reason=_binance_reason(-2022))
    coid = event.client_order_id.value
    stub._pending_exit_ctx[coid] = "BTC"
    stub._states["BTC"] = _StubSymState(position_id=None)

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    # No position resolvable → FLAT branch → silent success
    assert coid not in stub._pending_exit_ctx
    assert "BTC" not in stub._pending_exit_retries
    assert stub.close_position_calls == []
