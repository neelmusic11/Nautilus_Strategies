"""Regression coverage for S1 V1.2 cancel/expire cleanup (G2 / K-08, NT-core integration).

V1.2 ships both LONG and SHORT legs. Entries mint structured cids
``V12-LENTRY-<sym>-<seq>`` (long) / ``V12-SENTRY-<sym>-<seq>`` (short) that
live in ``_pending_entries``. Live exits call ``self.close_position(...)``
which NT auto-mints the cid (``O-YYYYMMDD-XXXXX`` shape) — those cids are
**never** pre-registered in ``_pending_exits``, so the pre-refactor
``"ENTRY"/"EXIT" in oid`` prefix check silently left ``pos.exit_pending``
stuck True forever whenever a close_position order was canceled, rejected,
or denied.

This module verifies the stuck-state regression is fixed for both legs, and
that the entry / exit cleanup semantics are direction-agnostic (reset works
whether ``pos.direction == "long"`` or ``"short"``).
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
S1_V12 = ROOT / "strategies" / "S1" / "S1_VisionDonchian_Binance" / "VisionDonchianV1_2_NT.py"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _stub_error_classifier() -> None:
    """Stub the system-repo-only ``_binance_error_classifier``. See
    test_s1_v1c_order_cancel_coverage for rationale."""
    stub = types.ModuleType("strategies._binance_error_classifier")

    def _notify_rejection(*_args, **_kwargs) -> None:
        return None

    stub.notify_rejection = _notify_rejection
    sys.modules["strategies._binance_error_classifier"] = stub


def _load_module(name: str):
    _stub_error_classifier()
    spec = importlib.util.spec_from_file_location(name, S1_V12)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ── test doubles ─────────────────────────────────────────────────────────────

class _InstrumentId:
    def __init__(self, symbol_str: str) -> None:
        self.symbol = SimpleNamespace(value=symbol_str)


class _FakeOrder:
    def __init__(self, instrument_id: _InstrumentId, is_reduce_only: bool) -> None:
        self.instrument_id = instrument_id
        self.is_reduce_only = is_reduce_only


class _FakeCache:
    def __init__(self) -> None:
        self._orders_by_cid: dict[str, _FakeOrder] = {}

    def register(self, cid: str, order: _FakeOrder) -> None:
        self._orders_by_cid[cid] = order

    def order(self, client_order_id):
        cid = client_order_id.value if hasattr(client_order_id, "value") else str(client_order_id)
        return self._orders_by_cid.get(cid)


class _FakeEvent:
    def __init__(self, oid: str, reason: str = "canceled") -> None:
        self.client_order_id = SimpleNamespace(value=oid)
        self.reason = reason


class _FakeRedisPub:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def publish(self, *args, **kwargs) -> None:
        self.events.append((args, kwargs))


def _strategy(module, *, cache: _FakeCache) -> SimpleNamespace:
    strategy = SimpleNamespace()
    strategy._cfg = SimpleNamespace(universe=("BTC", "ETH"))
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._pending_entry_context = {}
    strategy._pending_exit_reasons = {}
    strategy._open_positions = {}
    strategy._bar_types = {"BTC": object(), "ETH": object()}
    strategy.cache = cache
    strategy._redis_pub = _FakeRedisPub()

    cls = module.VisionDonchianV1_2_NTStrategy
    strategy._sym_from_instrument_id = lambda iid: cls._sym_from_instrument_id(strategy, iid)
    strategy._resolve_order_sym_and_kind = lambda ev: cls._resolve_order_sym_and_kind(strategy, ev)
    strategy._cleanup_pending_for_kind = lambda sym, kind: cls._cleanup_pending_for_kind(strategy, sym, kind)
    strategy._pop_pending_order_symbol = lambda oid: cls._pop_pending_order_symbol(strategy, oid)
    return strategy


def _pos(direction: str, *, symbol: str = "BTC", exit_pending: bool = False) -> SimpleNamespace:
    return SimpleNamespace(symbol=symbol, direction=direction, exit_pending=exit_pending)


# ── 1. structured entry cancels — LONG and SHORT symmetry ────────────────────

def test_canceled_long_entry_cid_clears_entry_context_only():
    module = _load_module("s1v12_cancel_long_entry")
    strategy = _strategy(module, cache=_FakeCache())

    cid = "V12-LENTRY-BTC-4"
    strategy._pending_entries[cid] = "BTC"
    strategy._pending_entry_context["BTC"] = SimpleNamespace(signal_ts=10)
    sentinel_pos = _pos("long")
    strategy._open_positions["BTC"] = sentinel_pos

    module.VisionDonchianV1_2_NTStrategy.on_order_canceled(strategy, _FakeEvent(cid))

    assert strategy._pending_entries == {}
    assert "BTC" not in strategy._pending_entry_context
    # Long pos must not be touched on an entry cancel
    assert strategy._open_positions["BTC"] is sentinel_pos
    assert strategy._open_positions["BTC"].exit_pending is False


def test_canceled_short_entry_cid_clears_entry_context_only():
    module = _load_module("s1v12_cancel_short_entry")
    strategy = _strategy(module, cache=_FakeCache())

    cid = "V12-SENTRY-ETH-2"
    strategy._pending_entries[cid] = "ETH"
    strategy._pending_entry_context["ETH"] = SimpleNamespace(signal_ts=20)
    sentinel_pos = _pos("short", symbol="ETH")
    strategy._open_positions["ETH"] = sentinel_pos

    module.VisionDonchianV1_2_NTStrategy.on_order_canceled(strategy, _FakeEvent(cid))

    assert strategy._pending_entries == {}
    assert "ETH" not in strategy._pending_entry_context
    assert strategy._open_positions["ETH"] is sentinel_pos
    assert strategy._open_positions["ETH"].exit_pending is False


# ── 2. NT-auto cid live-exit cancels — LONG and SHORT (STUCK-STATE REGRESSION)

def test_canceled_nt_auto_long_exit_cid_resets_exit_pending_via_cache():
    """The V1.2 stuck-state regression for LONG legs: `close_position()`
    on a long position mints an NT-auto cid that was ignored by the
    pre-refactor `"EXIT" in oid` check. exit_pending stayed True forever."""
    module = _load_module("s1v12_cancel_long_exit_nt_auto")
    cache = _FakeCache()
    cid = "O-20260416-000111"
    cache.register(cid, _FakeOrder(_InstrumentId("BTCUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = _pos("long", exit_pending=True)
    strategy._open_positions["BTC"] = pos
    strategy._pending_exit_reasons["BTC"] = "long_donchian_mid_exit"

    module.VisionDonchianV1_2_NTStrategy.on_order_canceled(strategy, _FakeEvent(cid))

    assert pos.exit_pending is False, (
        "STUCK STATE REGRESSION (LONG): close_position() cancels for long legs "
        "must reset exit_pending via the cache-fallback resolver."
    )
    assert "BTC" not in strategy._pending_exit_reasons


def test_canceled_nt_auto_short_exit_cid_resets_exit_pending_via_cache():
    """The V1.2 stuck-state regression for SHORT legs."""
    module = _load_module("s1v12_cancel_short_exit_nt_auto")
    cache = _FakeCache()
    cid = "O-20260416-000222"
    cache.register(cid, _FakeOrder(_InstrumentId("ETHUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = _pos("short", symbol="ETH", exit_pending=True)
    strategy._open_positions["ETH"] = pos
    strategy._pending_exit_reasons["ETH"] = "short_atr_trailing_stop"

    module.VisionDonchianV1_2_NTStrategy.on_order_canceled(strategy, _FakeEvent(cid))

    assert pos.exit_pending is False, (
        "STUCK STATE REGRESSION (SHORT): close_position() cancels for short legs "
        "must reset exit_pending via the cache-fallback resolver."
    )
    assert "ETH" not in strategy._pending_exit_reasons


# ── 3. expire delegates to same cleanup path ─────────────────────────────────

def test_expired_long_exit_resets_exit_pending():
    module = _load_module("s1v12_expire_long_exit")
    cache = _FakeCache()
    cid = "O-20260416-000333"
    cache.register(cid, _FakeOrder(_InstrumentId("BTCUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = _pos("long", exit_pending=True)
    strategy._open_positions["BTC"] = pos

    module.VisionDonchianV1_2_NTStrategy.on_order_expired(strategy, _FakeEvent(cid, reason="expired"))

    assert pos.exit_pending is False


def test_expired_short_exit_resets_exit_pending():
    module = _load_module("s1v12_expire_short_exit")
    cache = _FakeCache()
    cid = "O-20260416-000444"
    cache.register(cid, _FakeOrder(_InstrumentId("ETHUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = _pos("short", symbol="ETH", exit_pending=True)
    strategy._open_positions["ETH"] = pos

    module.VisionDonchianV1_2_NTStrategy.on_order_expired(strategy, _FakeEvent(cid, reason="expired"))

    assert pos.exit_pending is False


# ── 4. rejected/denied use the new resolver path ─────────────────────────────

def test_rejected_nt_auto_long_exit_cid_resets_exit_pending():
    """Pre-refactor on_order_rejected used ``"EXIT" in oid`` — NT-auto cids
    never contain "EXIT" so the exit_pending reset branch was dead code for
    live exits. The new resolver path fixes this."""
    module = _load_module("s1v12_reject_nt_auto_long")
    cache = _FakeCache()
    cid = "O-20260416-000555"
    cache.register(cid, _FakeOrder(_InstrumentId("BTCUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = _pos("long", exit_pending=True)
    strategy._open_positions["BTC"] = pos
    strategy._pending_exit_reasons["BTC"] = "long_donchian_mid_exit"

    module.VisionDonchianV1_2_NTStrategy.on_order_rejected(strategy, _FakeEvent(cid, reason="rejected"))

    assert pos.exit_pending is False
    assert strategy._pending_exit_reasons == {}


def test_denied_nt_auto_short_exit_cid_resets_exit_pending():
    module = _load_module("s1v12_deny_nt_auto_short")
    cache = _FakeCache()
    cid = "O-20260416-000666"
    cache.register(cid, _FakeOrder(_InstrumentId("ETHUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = _pos("short", symbol="ETH", exit_pending=True)
    strategy._open_positions["ETH"] = pos
    strategy._pending_exit_reasons["ETH"] = "g1_bear_force_exit_long"

    module.VisionDonchianV1_2_NTStrategy.on_order_denied(strategy, _FakeEvent(cid, reason="risk_check_failed"))

    assert pos.exit_pending is False
    assert strategy._pending_exit_reasons == {}


def test_rejected_structured_long_entry_still_clears_entry_context():
    module = _load_module("s1v12_reject_structured_long_entry")
    strategy = _strategy(module, cache=_FakeCache())

    cid = "V12-LENTRY-BTC-9"
    strategy._pending_entries[cid] = "BTC"
    strategy._pending_entry_context["BTC"] = SimpleNamespace(signal_ts=1)
    pos = _pos("long")
    strategy._open_positions["BTC"] = pos

    module.VisionDonchianV1_2_NTStrategy.on_order_rejected(strategy, _FakeEvent(cid, reason="insufficient_margin"))

    assert strategy._pending_entries == {}
    assert "BTC" not in strategy._pending_entry_context
    # entry rejection must not touch exit_pending
    assert pos.exit_pending is False


# ── 5. cache miss = no-op (stale replay safety) ──────────────────────────────

def test_canceled_unknown_cid_with_cache_miss_is_noop():
    module = _load_module("s1v12_cancel_cache_miss")
    strategy = _strategy(module, cache=_FakeCache())
    pos = _pos("long", exit_pending=True)
    strategy._open_positions["BTC"] = pos
    strategy._pending_entry_context["BTC"] = SimpleNamespace()
    strategy._pending_exit_reasons["BTC"] = "reason"

    module.VisionDonchianV1_2_NTStrategy.on_order_canceled(strategy, _FakeEvent("O-stale-replay"))

    assert pos.exit_pending is True
    assert "BTC" in strategy._pending_entry_context
    assert strategy._pending_exit_reasons == {"BTC": "reason"}


# ── 6. source-level invariants ───────────────────────────────────────────────

def test_s1_v12_source_defines_cancel_expire_and_resolver():
    src = S1_V12.read_text()
    assert "def on_order_canceled" in src
    assert "def on_order_expired" in src
    assert "def _resolve_order_sym_and_kind" in src
    assert "def _cleanup_pending_for_kind" in src


def test_s1_v12_source_drops_substring_in_check_in_rejected_handler():
    """Pre-refactor the handler branched on ``"ENTRY" in oid`` / ``"EXIT" in oid``
    — NT-auto cids contain neither substring, which broke exit_pending cleanup
    for close_position() orders. The new resolver path removes the substring
    heuristic entirely."""
    src = S1_V12.read_text()
    assert "\"ENTRY\" in oid" not in src
    assert "\"EXIT\" in oid" not in src


def test_s1_v12_imports_ordercanceled_and_orderexpired():
    src = S1_V12.read_text()
    assert "OrderCanceled" in src
    assert "OrderExpired" in src
