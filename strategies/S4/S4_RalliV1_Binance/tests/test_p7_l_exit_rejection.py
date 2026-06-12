"""P7-L (2026-06-06) — S4 RalliV1 exit-rejection handler tests.

Behavioural tests covering:

  - on_order_rejected + on_order_denied dispatch routing (B2): exit-side
    rejections → _handle_exit_rejection; hard-floor stop rejections →
    _handle_hard_floor_rejection; entry-side rejections → shared
    handle_rejection.

  - _handle_exit_rejection decision tree (B1+B4):
      * REDUCE_ONLY_REJECTED + cache FLAT → silent success, no notify,
        reset retry counter.
      * REDUCE_ONLY_REJECTED + cache open, retry==1 → notify, log WARN.
      * REDUCE_ONLY_REJECTED + cache open, retry==3 → notify, fall back
        to _close_position (NOT close_position — closes A1 orphan-coid bug)
        with `latest_mark` resolved from _latest_mark dict or st.entry_price
        or 0.0. State cleared by _close_position natively (closes A4).
      * _close_position fallback exception → log ERROR + defensive
        finally-block state cleanup (B7) preventing phantom-open.
      * Non-reduce-only exit rejection → notify, log WARN, clear coid.

  - _handle_hard_floor_rejection (B3):
      * REDUCE_ONLY_REJECTED + cache FLAT → silent cleanup, no notify.
      * REDUCE_ONLY_REJECTED + cache open → notify + WARN + preserve entry.
      * Non-reduce-only → notify + WARN + cleanup entry.

  - on_order_filled retry-counter clear (existing pre-R1 behavior).

  - Binance classifier reason envelope coverage (B5).

Tests use a strategy stub with the surface S4's P7-L methods touch.
The unbound RalliV1_NTStrategy methods are called via the class
descriptor pattern so tests exercise the real implementation without
booting a full strategy instance.

R1-fix bundle: B1 (_close_position fallback) + B2 (on_order_denied)
+ B3 (hard-floor coid dispatch) + B4 (notify_rejection) + B5 (envelope
shapes) + B7 (defensive cleanup).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional
from unittest.mock import MagicMock

import pytest

import strategies._binance_error_classifier as _classifier
from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy
from strategies.shared.tests._fixtures import (
    make_order_denied,
    make_order_rejected,
)


# ─── Stub fixtures ──────────────────────────────────────────────────────────


@dataclass
class _StubInstrumentId:
    symbol_value: str = "BTCUSDT-PERP"

    @property
    def symbol(self):
        return type("_Sym", (), {"value": self.symbol_value})()


@dataclass
class _StubSymState:
    entry_price: Optional[float] = 100.0
    entry_tag: str = "test"
    entry_bar_count: int = 0
    bar_count_5m: int = 0
    position_id: Optional[object] = "POS-1"
    instrument_id: Optional[_StubInstrumentId] = field(
        default_factory=lambda: _StubInstrumentId(symbol_value="BTCUSDT-PERP")
    )


@dataclass
class _StubPosition:
    is_closed: bool = False
    side: str = "LONG"
    quantity: float = 0.01


@dataclass
class _StubCfg:
    nui_strategy_id: str = "s4_ralli_v1_test"
    paper_mode: bool = False
    dry_run: bool = False


@dataclass
class _StubClientOrderId:
    value: str = "STOP-1"


class _StubCache:
    def __init__(self, position_by_id: Optional[dict] = None) -> None:
        self._by_id = position_by_id or {}

    def position(self, pid):
        return self._by_id.get(pid)


class _S4Stub:
    """Strategy stub matching the S4 attribute surface for P7-L."""

    def __init__(self, *, position: Optional[_StubPosition] = None) -> None:
        self._pending_entry_ctx: dict[str, str] = {}
        self._pending_exit_ctx: dict[str, str] = {}
        self._pending_exit_retries: dict[str, int] = {}
        self._states: dict[str, _StubSymState] = {}
        self._latest_mark: dict[str, float] = {}
        self._hard_floor_stops: dict[str, _StubClientOrderId] = {}
        self._cache = _StubCache(
            position_by_id={"POS-1": position} if position is not None else {}
        )
        self.cfg = _StubCfg()
        self.close_position_calls: list = []
        self._close_position_calls: list[tuple[str, str, float]] = []
        self._close_position_raises: Optional[Exception] = None
        self.log = logging.getLogger("p7l-test")

    @property
    def cache(self):
        return self._cache

    # PositionMetadataMixin surface ----------------------------------------

    def clear_pending_order(self, coid: str) -> None:
        self._pending_exit_ctx.pop(coid, None)
        self._pending_entry_ctx.pop(coid, None)

    # NT-core Strategy.close_position surface — should NOT be called by
    # the new B1 fallback. Recorded so we can ASSERT non-calls.

    def close_position(self, position) -> None:
        self.close_position_calls.append(position)

    # S4-native _close_position helper (the new B1 fallback target).
    # Mimics the real helper at RalliV1_NT.py:879 by clearing st state
    # the same way (lines 922-926).

    def _close_position(self, canon: str, st: _StubSymState, *,
                        reason: str, exit_price: float) -> None:
        self._close_position_calls.append((canon, reason, exit_price))
        if self._close_position_raises is not None:
            raise self._close_position_raises
        # Real _close_position clears state at lines 922-926
        st.entry_price = None
        st.entry_tag = ""
        st.entry_bar_count = 0
        st.position_id = None

    # Delegates so _dispatch_order_failure can call these by name on the stub.
    # The unbound class methods are invoked via the descriptor pattern; this
    # exercises the real implementation against the stub's attribute surface.

    def _handle_exit_rejection(self, event) -> None:
        return RalliV1_NTStrategy._handle_exit_rejection(self, event)

    def _handle_hard_floor_rejection(self, event, position_key: str) -> None:
        return RalliV1_NTStrategy._handle_hard_floor_rejection(
            self, event, position_key,
        )


# ─── Helpers ────────────────────────────────────────────────────────────────


def _binance_reason_dict_repr(code: int, msg: str = "test") -> str:
    """Python dict-repr format from `str(BinanceClientError(dict_msg))` —
    the format real S4 production logs show per audit memo.
    """
    return f"{{'code': {code}, 'msg': '{msg}'}}"


def _binance_reason_json(code: int, msg: str = "test") -> str:
    """JSON envelope format from `bytes.decode()` fallback path."""
    return f'{{"code":{code},"msg":"{msg}"}}'


def _binance_reason_wrapped(code: int, msg: str = "test") -> str:
    """Wrapped BinanceClientError format observed in nautilus logs."""
    return f"BinanceClientError({{'code': {code}, 'msg': '{msg}'}})"


def _setup_stub(*, position: Optional[_StubPosition], sym: str = "BTC",
                coid: str = "C-1") -> _S4Stub:
    stub = _S4Stub(position=position)
    stub._pending_exit_ctx[coid] = sym
    stub._states[sym] = _StubSymState(
        position_id="POS-1",
        instrument_id=_StubInstrumentId(symbol_value="BTCUSDT-PERP"),
    )
    stub._latest_mark[sym] = 95.0
    return stub


@pytest.fixture
def patch_notify(monkeypatch):
    """Patch the classifier's notify_rejection so tests can assert calls."""
    mock = MagicMock(name="notify_rejection")
    monkeypatch.setattr(_classifier, "notify_rejection", mock)
    return mock


# ─── B1: _close_position fallback (closes A1 + A4) ──────────────────────────


def test_p7l_b1_three_retries_fall_back_to_close_position_helper(patch_notify):
    """3rd consecutive REDUCE_ONLY_REJECTED triggers self._close_position()
    (NOT self.close_position) — closes A1 orphan-coid bug."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    coid = event.client_order_id.value
    stub._pending_exit_ctx[coid] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    # B1 assertion: _close_position was called, NOT close_position
    assert stub._close_position_calls == [
        ("BTC", "p7l_fallback_retry_exhausted", 95.0),
    ]
    assert stub.close_position_calls == []
    # Counter reset, coid cleared
    assert "BTC" not in stub._pending_exit_retries
    assert coid not in stub._pending_exit_ctx


def test_p7l_b1_fallback_uses_latest_mark_when_available(patch_notify):
    """exit_price resolution prefers _latest_mark over st.entry_price."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2
    stub._latest_mark["BTC"] = 123.45
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub._close_position_calls[0][2] == 123.45


def test_p7l_b1_fallback_falls_back_to_entry_price_when_mark_missing(patch_notify):
    """exit_price falls back to st.entry_price when _latest_mark absent."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2
    stub._latest_mark.pop("BTC", None)  # no mark
    stub._states["BTC"].entry_price = 88.8
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub._close_position_calls[0][2] == 88.8


# ─── B7: defensive cleanup if fallback raises (closes A4 on exception path) ─


def test_p7l_b7_fallback_exception_clears_state_defensively(patch_notify):
    """If _close_position raises, st.entry_price/position_id are force-
    cleared by the defensive finally-block (B7), preventing phantom-open."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2
    stub._close_position_raises = RuntimeError("simulated venue failure")

    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    # No raise; handler swallows + defensively cleans up
    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    st = stub._states["BTC"]
    assert st.entry_price is None
    assert st.entry_tag == ""
    assert st.entry_bar_count == 0
    assert st.position_id is None
    assert "BTC" not in stub._pending_exit_retries


# ─── B2: on_order_denied dispatches identically to on_order_rejected ────────


def test_p7l_b2_dispatch_order_failure_routes_exit_ctx_to_handler(patch_notify):
    """_dispatch_order_failure routes coid-in-_pending_exit_ctx to
    _handle_exit_rejection."""
    closed_position = _StubPosition(is_closed=True)
    stub = _setup_stub(position=closed_position)
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._dispatch_order_failure(stub, event)

    # Reached the FLAT silent-success branch of _handle_exit_rejection
    assert event.client_order_id.value not in stub._pending_exit_ctx
    assert "BTC" not in stub._pending_exit_retries
    patch_notify.assert_not_called()  # FLAT silent success → no notify


def test_p7l_b2_dispatch_routes_unknown_coid_to_shared(monkeypatch, patch_notify):
    """_dispatch_order_failure routes unknown coids to shared handle_rejection."""
    stub = _S4Stub(position=None)
    event = make_order_rejected(reason=_binance_reason_wrapped(-2019))

    shared_mock = MagicMock(name="handle_rejection")
    monkeypatch.setattr(
        "strategies.shared.fill_handlers.handle_rejection",
        shared_mock,
    )

    RalliV1_NTStrategy._dispatch_order_failure(stub, event)

    shared_mock.assert_called_once_with(stub, event)


def test_p7l_b2_dispatch_handles_missing_hard_floor_state(monkeypatch, patch_notify):
    """Unknown coids delegate even before hard-floor state is initialized."""
    stub = _S4Stub(position=None)
    delattr(stub, "_hard_floor_stops")
    event = make_order_rejected(reason=_binance_reason_wrapped(-4131))

    shared_mock = MagicMock(name="handle_rejection")
    monkeypatch.setattr(
        "strategies.shared.fill_handlers.handle_rejection",
        shared_mock,
    )

    RalliV1_NTStrategy._dispatch_order_failure(stub, event)

    shared_mock.assert_called_once_with(stub, event)


def test_p7l_b2_order_denied_routes_through_dispatch_to_flat_branch(patch_notify):
    """on_order_denied calls _dispatch_order_failure with the OrderDenied
    event. With B9 in place, "ReduceOnly Order is rejected" now classifies
    as REDUCE_ONLY_REJECTED → reaches the FLAT-cache branch (test pre-
    populates is_closed=True) → silent success, no notify.

    (Pre-B9 this reason was misclassified as non-reduce-only and the test
    expected notify. R2-H2 + TM-3 in the R2 audit identified this as test
    masking. With B9 the behaviour is now correct.)
    """
    closed_position = _StubPosition(is_closed=True)
    stub = _setup_stub(position=closed_position)
    event = make_order_denied(reason="ReduceOnly Order is rejected")
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._dispatch_order_failure(stub, event)

    # B9 classifies as REDUCE_ONLY_REJECTED → FLAT branch → silent success
    patch_notify.assert_not_called()
    assert event.client_order_id.value not in stub._pending_exit_ctx
    assert "BTC" not in stub._pending_exit_retries


def test_p7l_b2_order_denied_unknown_reason_falls_to_shared(monkeypatch, patch_notify):
    """OrderDenied with a reason that classifier can't categorise (no
    Binance code + no 'reduce only' phrase) falls through to shared
    handle_rejection."""
    stub = _S4Stub(position=None)
    event = make_order_denied(reason="Some unrelated risk-engine reason")

    shared_mock = MagicMock(name="handle_rejection")
    monkeypatch.setattr(
        "strategies.shared.fill_handlers.handle_rejection",
        shared_mock,
    )

    RalliV1_NTStrategy._dispatch_order_failure(stub, event)

    shared_mock.assert_called_once_with(stub, event)


# ─── B3: hard-floor stop coid dispatch + handler ────────────────────────────


def test_p7l_b3_hard_floor_stop_flat_cache_silent_cleanup(patch_notify):
    """Hard-floor stop reject with cache FLAT → silent INFO + pop entry.
    No operator notify."""
    closed_position = _StubPosition(is_closed=True)
    stub = _S4Stub(position=closed_position)
    stub._states["BTC"] = _StubSymState(
        position_id="POS-1",
        instrument_id=_StubInstrumentId(symbol_value="BTCUSDT-PERP"),
    )
    stub._hard_floor_stops["BTCUSDT-PERP"] = _StubClientOrderId(value="STOP-1")

    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    # Coid matches the hard-floor stop
    stub._hard_floor_stops["BTCUSDT-PERP"] = _StubClientOrderId(
        value=event.client_order_id.value
    )

    RalliV1_NTStrategy._dispatch_order_failure(stub, event)

    assert "BTCUSDT-PERP" not in stub._hard_floor_stops
    patch_notify.assert_not_called()


def test_p7l_b3_hard_floor_stop_open_cache_alerts_operator(patch_notify):
    """Hard-floor stop reject with cache open → WARN + notify + PRESERVE entry."""
    open_position = _StubPosition(is_closed=False)
    stub = _S4Stub(position=open_position)
    stub._states["BTC"] = _StubSymState(
        position_id="POS-1",
        instrument_id=_StubInstrumentId(symbol_value="BTCUSDT-PERP"),
    )
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._hard_floor_stops["BTCUSDT-PERP"] = _StubClientOrderId(
        value=event.client_order_id.value
    )

    RalliV1_NTStrategy._dispatch_order_failure(stub, event)

    # Entry preserved so cancel_hard_floor_stop can clean up later
    assert "BTCUSDT-PERP" in stub._hard_floor_stops
    patch_notify.assert_called_once()


def test_p7l_b3_hard_floor_stop_non_reduce_only_pop_and_alert(patch_notify):
    """Non-reduce-only hard-floor stop reject (e.g. instrument filter) →
    WARN + notify + pop entry (structurally broken stop)."""
    open_position = _StubPosition(is_closed=False)
    stub = _S4Stub(position=open_position)
    stub._states["BTC"] = _StubSymState(
        position_id="POS-1",
        instrument_id=_StubInstrumentId(symbol_value="BTCUSDT-PERP"),
    )
    event = make_order_rejected(reason=_binance_reason_wrapped(-1013))
    stub._hard_floor_stops["BTCUSDT-PERP"] = _StubClientOrderId(
        value=event.client_order_id.value
    )

    RalliV1_NTStrategy._dispatch_order_failure(stub, event)

    assert "BTCUSDT-PERP" not in stub._hard_floor_stops
    patch_notify.assert_called_once()


# ─── B4: notify_rejection at correct boundaries ─────────────────────────────


def test_p7l_b4_notify_on_first_retry(patch_notify):
    """notify_rejection fires on retry==1 (first rejection in cycle)."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub._pending_exit_retries["BTC"] == 1
    patch_notify.assert_called_once()


def test_p7l_b4_no_notify_on_retry_2(patch_notify):
    """notify_rejection does NOT fire on retry==2 (avoid spam)."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 1  # already had retry 1
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub._pending_exit_retries["BTC"] == 2
    patch_notify.assert_not_called()


def test_p7l_b4_notify_on_fallback_boundary(patch_notify):
    """notify_rejection fires on retry==3 (fallback boundary)."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2  # next is retry 3 → fallback
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    patch_notify.assert_called_once()
    assert stub._close_position_calls != []


def test_p7l_b4_no_notify_on_flat_silent_success(patch_notify):
    """notify_rejection does NOT fire on FLAT silent-success."""
    closed_position = _StubPosition(is_closed=True)
    stub = _setup_stub(position=closed_position)
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    patch_notify.assert_not_called()


def test_p7l_b4_notify_on_non_reduce_only_exit_rejection(patch_notify):
    """notify_rejection fires on non-reduce-only exit rejection (-1003)."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    event = make_order_rejected(reason=_binance_reason_wrapped(-1003))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    patch_notify.assert_called_once()


# ─── Existing P7-L semantics preserved (FLAT, retry counter, etc.) ──────────


def test_p7l_flat_silent_success_still_works(patch_notify):
    """FLAT silent-success unchanged from original P7-L design."""
    closed_position = _StubPosition(is_closed=True)
    stub = _setup_stub(position=closed_position)
    stub._pending_exit_retries["BTC"] = 2
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert "BTC" not in stub._pending_exit_retries
    assert stub._close_position_calls == []
    assert stub.close_position_calls == []


def test_p7l_retry_counter_increments_on_open_cache(patch_notify):
    """First rejection with cache open increments counter to 1."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub._pending_exit_retries["BTC"] == 1
    assert stub._close_position_calls == []


def test_p7l_unknown_coid_does_not_raise(patch_notify):
    """Rejection for an unknown coid logs WARN safely."""
    stub = _S4Stub(position=None)
    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert stub._pending_exit_retries == {}
    assert stub._close_position_calls == []
    patch_notify.assert_not_called()


@pytest.mark.parametrize("code", [-2022, -2024, -4028])
def test_p7l_reduce_only_family_codes_recognised(patch_notify, code):
    """All three reduce-only family codes route through the FLAT/retry logic."""
    closed_position = _StubPosition(is_closed=True)
    stub = _setup_stub(position=closed_position)
    event = make_order_rejected(reason=_binance_reason_wrapped(code))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    # FLAT silent-success for all three
    assert event.client_order_id.value not in stub._pending_exit_ctx
    patch_notify.assert_not_called()


# ─── B5: Binance classifier envelope-shape coverage ─────────────────────────


@pytest.mark.parametrize("envelope_fn", [
    _binance_reason_dict_repr,   # str(BinanceClientError(dict_msg))
    _binance_reason_json,        # bytes.decode() JSON fallback
    _binance_reason_wrapped,     # nautilus log format
])
def test_p7l_b5_classifier_handles_all_envelope_shapes(envelope_fn):
    """Classifier extracts code -2022 from all 3 production envelope shapes."""
    from strategies._binance_error_classifier import classify
    reason = envelope_fn(-2022)
    classified = classify(reason)
    assert classified.code == -2022
    assert classified.event_type == "REDUCE_ONLY_REJECTED"


def test_p7l_b5_classifier_plain_text_reason_no_code():
    """OrderDenied-style plain text reason WITHOUT the 'reduce only order'
    phrase returns code=0 event_type=None (catch-all fallback)."""
    from strategies._binance_error_classifier import classify
    classified = classify("Some unrelated rejection reason")
    assert classified.code == 0
    assert classified.event_type is None


# ─── B9 (R2-H2): RiskEngine plain-text reduce-only → REDUCE_ONLY_REJECTED ───


def test_p7l_b9_classifier_riskengine_reduce_only_text_recognised():
    """RiskEngine's 'Reduce only order would increase position' deny reason
    classifies as REDUCE_ONLY_REJECTED so the P7-L retry+fallback applies."""
    from strategies._binance_error_classifier import classify
    classified = classify("Reduce only order would increase position PositionId('P-1')")
    assert classified.event_type == "REDUCE_ONLY_REJECTED"
    assert classified.tier == 1


def test_p7l_b9_classifier_case_insensitive():
    """The substring match is case-insensitive (handles 'REDUCE ONLY ORDER')."""
    from strategies._binance_error_classifier import classify
    classified = classify("REDUCE ONLY ORDER would increase position")
    assert classified.event_type == "REDUCE_ONLY_REJECTED"


def test_p7l_b9_riskengine_deny_triggers_retry_and_fallback(patch_notify):
    """End-to-end: RiskEngine plain-text reduce-only deny flows through the
    REDUCE_ONLY_REJECTED branch (retry counter + B1 fallback path)."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2  # next is retry==3 → fallback

    # Real RiskEngine OrderDenied reason text (no Binance code)
    event = make_order_denied(reason="Reduce only order would increase position PositionId('P-1')")
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    # B9: classifier routed this to REDUCE_ONLY_REJECTED → fallback fires
    assert stub._close_position_calls != []
    patch_notify.assert_called()


# ─── B8 (R2-H1): st.entry_price=None at retry==3 → NT-core fallback ─────────


def test_p7l_b8_force_close_when_state_cleared_at_retry_3(patch_notify):
    """R2-H1: if st.entry_price is None at retry==3 (state cleared by a
    parallel path) but cache shows position open, fall through to NT-core
    self.close_position(position) to avoid orphan-open at venue."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2  # next is retry==3

    # Simulate parallel path having cleared st.entry_price
    stub._states["BTC"].entry_price = None

    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    # B8: NT-core close_position called (orphan live_trades acceptable
    # vs stuck-open at venue). _close_position helper NOT called (would
    # have early-returned silently).
    assert stub.close_position_calls == [open_position]
    assert stub._close_position_calls == []
    assert "BTC" not in stub._pending_exit_retries
    patch_notify.assert_called()


def test_p7l_b8_force_close_exception_does_not_raise(patch_notify):
    """NT-core close_position fallback exception is swallowed + logged."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2
    stub._states["BTC"].entry_price = None

    def _raise(_pos):
        raise RuntimeError("simulated NT-core close failure")

    stub.close_position = _raise  # type: ignore[assignment]

    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    # No raise — handler swallows
    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    assert "BTC" not in stub._pending_exit_retries


# ─── B10 (R2-H3): orphan close_coid cleanup on _close_position raise ────────


def test_p7l_b10_orphan_coid_popped_when_close_position_raises_post_register(patch_notify):
    """R2-H3: if _close_position registers a close_coid via register_pending_exit
    then raises in submit_order, the orphan coid is popped from _pending_exit_ctx
    by the B10 snapshot-diff cleanup."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2

    # Custom _close_position that DOES register a pending exit (simulating
    # the real helper's behavior) then raises (simulating mid-submit error).
    def _close_position_partial_then_raise(canon, st, *, reason, exit_price):
        # Mimic register_pending_exit happening BEFORE the raise
        stub._pending_exit_ctx["ORPHAN-COID-1"] = canon
        raise RuntimeError("simulated submit_order failure mid-fallback")

    stub._close_position = _close_position_partial_then_raise  # type: ignore[assignment]

    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    # B10: ORPHAN-COID-1 was registered by the partial _close_position,
    # then raise → B10 popped it from _pending_exit_ctx
    assert "ORPHAN-COID-1" not in stub._pending_exit_ctx
    # Original event coid was also cleared by handler
    assert event.client_order_id.value not in stub._pending_exit_ctx
    # State cleanup from B7 still ran
    assert stub._states["BTC"].entry_price is None


# ─── P7-M R3 B-3: B10 multi-orphan diff coverage ────────────────────────────


def test_p7m_b10_multi_orphan_coids_all_popped(patch_notify):
    """P7-M R3 B-3 polish: if _close_position registers MULTIPLE coids
    via register_pending_exit then raises, B10's snapshot-diff pops ALL
    of them (set difference catches every new key)."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)
    stub._pending_exit_retries["BTC"] = 2

    def _close_position_multi_register_then_raise(canon, st, *, reason, exit_price):
        # Pre-existing entry from another symbol — B10 must NOT touch it
        stub._pending_exit_ctx["UNRELATED-COID-FROM-ETH"] = "ETH"
        # NOTE: the test setup puts UNRELATED-COID-FROM-ETH AFTER the
        # snapshot, simulating it as "newly registered during the call".
        # Real-world: this would be an unusual partial-success pattern,
        # but tests B10's set-difference semantics directly.
        stub._pending_exit_ctx["ORPHAN-1"] = canon
        stub._pending_exit_ctx["ORPHAN-2"] = canon
        raise RuntimeError("simulated multi-register failure")

    # Setup: pre-populate the snapshot with an existing coid that B10 must
    # NOT pop (it was there BEFORE the try-block snapshot).
    stub._pending_exit_ctx["PRE-EXISTING-COID"] = "ETH"

    stub._close_position = _close_position_multi_register_then_raise  # type: ignore[assignment]

    event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, event)

    # All orphan coids registered during the failing call are popped
    assert "ORPHAN-1" not in stub._pending_exit_ctx
    assert "ORPHAN-2" not in stub._pending_exit_ctx
    assert "UNRELATED-COID-FROM-ETH" not in stub._pending_exit_ctx
    # PRE-EXISTING-COID was in the snapshot before the try → NOT popped
    assert "PRE-EXISTING-COID" in stub._pending_exit_ctx


# ─── P7-M R3 B-2: cascading rejection on a follow-on coid ───────────────────


def test_p7m_cascading_rejection_starts_fresh_counter(patch_notify):
    """P7-M R3 B-2 polish: after a successful exit fill clears the retry
    counter (on_order_filled clears _pending_exit_retries[sym]), a new
    rejection on a DIFFERENT coid for the same symbol starts at retry==1,
    not where the prior cycle left off. Notify fires (it's a fresh
    retry==1)."""
    open_position = _StubPosition(is_closed=False)
    stub = _setup_stub(position=open_position)

    # Simulate prior cycle: counter was at 2 then cleared by an exit fill.
    # We don't drive on_order_filled here (separate path); we just clear
    # the counter to mirror the post-fill state.
    stub._pending_exit_retries.pop("BTC", None)

    # NEW rejection arrives for a DIFFERENT coid (the same symbol's next
    # exit attempt).
    new_event = make_order_rejected(reason=_binance_reason_wrapped(-2022))
    stub._pending_exit_ctx[new_event.client_order_id.value] = "BTC"

    RalliV1_NTStrategy._handle_exit_rejection(stub, new_event)

    # Counter starts at 1 (fresh cycle)
    assert stub._pending_exit_retries["BTC"] == 1
    # Notify fires because retry==1
    patch_notify.assert_called_once()
    # Fallback NOT triggered (counter < 3)
    assert stub._close_position_calls == []
