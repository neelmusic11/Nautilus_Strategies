"""Regression coverage for S1 V1C cancel/expire cleanup (G2 / K-08, NT-core integration).

NT core publishes order lifecycle events to the strategy *after* updating the
cache, so `self.cache.order(event.client_order_id)` is guaranteed live inside
on_order_canceled / on_order_expired / on_order_rejected / on_order_denied.

This module verifies:

1. Structured-cid entry cancel -> `_pending_entries` popped,
   `_pending_entry_context[sym]` cleared, `_open_positions` untouched.

2. Structured-cid exit cancel -> `_pending_exits` popped,
   `_pending_exit_reasons[sym]` cleared, `pos.exit_pending` reset to False.

3. **NT-auto cid live-exit cancel (stuck-state regression).** A cid of shape
   ``O-YYYYMMDD-XXXXX`` (the shape `close_position()` mints for live exits)
   is not present in either shadow map. The resolver falls back to
   `cache.order(cid)`, sees `is_reduce_only=True`, classifies as exit, maps
   `instrument_id` to the logical symbol, and resets `pos.exit_pending=False`.
   Without the cache fallback this would leak a stuck `exit_pending=True`
   and the position would never exit again.

4. on_order_expired is identical to on_order_canceled (terminal-but-not-filled
   share cleanup semantics).

5. on_order_rejected / on_order_denied now route through the new resolver and
   clean up correctly for both structured and NT-auto cids.
"""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
S1_V1C = ROOT / "strategies" / "S1" / "S1_VisionDonchian_Binance" / "VisionDonchianV1C_NT.py"

# Make the ``strategies`` namespace package importable so
# ``from strategies.shared.risk_state import ...`` resolves against the
# canonical Nautilus_Strategies tree (what this repo ships).
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _stub_error_classifier() -> None:
    """Stub the runtime-only ``strategies._binance_error_classifier`` module.

    The real implementation lives in the *system* repo and is mounted into
    the strategy container at ``/app/strategies/_binance_error_classifier.py``.
    It is not part of ``Nautilus_Strategies`` (different package ownership),
    so pytest cannot import it. We register a no-op stub — the rejected /
    denied handlers call ``notify_rejection(...)`` purely for Telegram side
    effects, which the cancel-cleanup regression does not exercise.
    """
    stub = types.ModuleType("strategies._binance_error_classifier")

    def _notify_rejection(*_args, **_kwargs) -> None:
        return None

    stub.notify_rejection = _notify_rejection
    sys.modules["strategies._binance_error_classifier"] = stub


def _load_module(name: str):
    _stub_error_classifier()
    spec = importlib.util.spec_from_file_location(name, S1_V1C)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ── test doubles ─────────────────────────────────────────────────────────────

class _InstrumentId:
    """Minimal instrument-id stub — exposes .symbol.value like NT's object."""

    def __init__(self, symbol_str: str) -> None:
        self.symbol = SimpleNamespace(value=symbol_str)


class _FakeOrder:
    """Minimal NT Order stub for cache.order() lookup."""

    def __init__(self, instrument_id: _InstrumentId, is_reduce_only: bool) -> None:
        self.instrument_id = instrument_id
        self.is_reduce_only = is_reduce_only


class _FakeCache:
    """Stand-in for NT Strategy.cache — only the methods the resolver uses."""

    def __init__(self) -> None:
        self._orders_by_cid: dict[str, _FakeOrder] = {}

    def register(self, cid: str, order: _FakeOrder) -> None:
        self._orders_by_cid[cid] = order

    def order(self, client_order_id):
        cid = client_order_id.value if hasattr(client_order_id, "value") else str(client_order_id)
        return self._orders_by_cid.get(cid)


class _FakeEvent:
    """Stand-in for OrderCanceled / OrderExpired / OrderRejected / OrderDenied."""

    def __init__(self, oid: str, reason: str = "canceled") -> None:
        self.client_order_id = SimpleNamespace(value=oid)
        self.reason = reason


class _FakeRedisPub:
    """Minimal redis publisher stub — captures publish calls without contacting Redis."""

    def __init__(self) -> None:
        self.events: list[tuple] = []

    def publish(self, *args, **kwargs) -> None:
        self.events.append((args, kwargs))


def _strategy(module, *, cache: _FakeCache) -> SimpleNamespace:
    """Build a SimpleNamespace with just the attrs the handlers read/write."""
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

    # Bind unbound methods to our SimpleNamespace.
    cls = module.VisionDonchianV1C_NTStrategy
    strategy._sym_from_instrument_id = lambda iid: cls._sym_from_instrument_id(strategy, iid)
    strategy._resolve_order_sym_and_kind = lambda ev: cls._resolve_order_sym_and_kind(strategy, ev)
    strategy._cleanup_pending_for_kind = lambda sym, kind: cls._cleanup_pending_for_kind(strategy, sym, kind)
    strategy._pop_pending_order_symbol = lambda oid: cls._pop_pending_order_symbol(strategy, oid)
    return strategy


# ── 1. structured-cid entry cancel ───────────────────────────────────────────

def test_canceled_structured_entry_cid_clears_entry_context():
    module = _load_module("s1v1c_cancel_entry")
    strategy = _strategy(module, cache=_FakeCache())

    cid = "S1-ENTRY-BTC-7"
    strategy._pending_entries[cid] = "BTC"
    strategy._pending_entry_context["BTC"] = {"signal_ts": 12345}
    # live-position marker that must stay untouched
    sentinel_pos = SimpleNamespace(exit_pending=False, symbol="BTC")
    strategy._open_positions["BTC"] = sentinel_pos

    module.VisionDonchianV1C_NTStrategy.on_order_canceled(strategy, _FakeEvent(cid))

    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}
    assert "BTC" not in strategy._pending_entry_context
    assert strategy._open_positions["BTC"] is sentinel_pos
    # an entry cancel must never touch exit_pending
    assert strategy._open_positions["BTC"].exit_pending is False


# ── 2. structured-cid exit cancel ────────────────────────────────────────────

def test_canceled_structured_exit_cid_resets_exit_pending():
    module = _load_module("s1v1c_cancel_exit")
    strategy = _strategy(module, cache=_FakeCache())

    cid = "S1-EXIT-BTC-3"
    strategy._pending_exits[cid] = "BTC"
    strategy._pending_exit_reasons["BTC"] = "donchian_mid_exit"
    pos = SimpleNamespace(exit_pending=True, symbol="BTC")
    strategy._open_positions["BTC"] = pos

    module.VisionDonchianV1C_NTStrategy.on_order_canceled(strategy, _FakeEvent(cid))

    assert strategy._pending_exits == {}
    assert strategy._pending_exit_reasons == {}
    assert pos.exit_pending is False
    # position marker itself must not be removed — fill handler owns that.
    assert strategy._open_positions["BTC"] is pos


# ── 3. NT-auto cid live-exit cancel (STUCK-STATE REGRESSION) ─────────────────

def test_canceled_nt_auto_close_position_cid_resolves_via_cache_and_resets_exit_pending():
    """close_position() live exits mint NT-scheme cids (``O-YYYYMMDD-XXXXX``)
    that are **not** in ``_pending_exits``. Before this fix, the prefix-string
    check never matched, ``pos.exit_pending`` stayed True forever, and the
    position could never be exited again.

    The resolver must fall back to ``cache.order(cid)``, read
    ``is_reduce_only=True`` (close_position sets it internally), map
    ``instrument_id`` to the logical symbol, and reset the flag.
    """
    module = _load_module("s1v1c_cancel_nt_auto_exit")
    cache = _FakeCache()
    cid = "O-20260416-000042"
    cache.register(cid, _FakeOrder(_InstrumentId("BTCUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = SimpleNamespace(exit_pending=True, symbol="BTC")
    strategy._open_positions["BTC"] = pos
    strategy._pending_exit_reasons["BTC"] = "circuit_breaker"

    module.VisionDonchianV1C_NTStrategy.on_order_canceled(strategy, _FakeEvent(cid))

    assert pos.exit_pending is False, (
        "STUCK STATE REGRESSION: exit_pending must reset on NT-auto cid cancels; "
        "otherwise close_position() rejections permanently lock the position."
    )
    assert "BTC" not in strategy._pending_exit_reasons
    # shadow maps were never populated, must stay empty
    assert strategy._pending_entries == {}
    assert strategy._pending_exits == {}


def test_canceled_nt_auto_entry_cid_clears_entry_context():
    """NT-auto cids for non-reduce orders (is_reduce_only=False) classify
    as entries and clear _pending_entry_context — not _pending_exit_reasons."""
    module = _load_module("s1v1c_cancel_nt_auto_entry")
    cache = _FakeCache()
    cid = "O-20260416-000099"
    cache.register(cid, _FakeOrder(_InstrumentId("BTCUSDT-PERP"), is_reduce_only=False))

    strategy = _strategy(module, cache=cache)
    strategy._pending_entry_context["BTC"] = {"signal_ts": 9999}
    pos = SimpleNamespace(exit_pending=True, symbol="BTC")
    strategy._open_positions["BTC"] = pos
    strategy._pending_exit_reasons["BTC"] = "donchian_mid_exit"

    module.VisionDonchianV1C_NTStrategy.on_order_canceled(strategy, _FakeEvent(cid))

    assert "BTC" not in strategy._pending_entry_context
    # must NOT touch exit-side state
    assert pos.exit_pending is True
    assert strategy._pending_exit_reasons == {"BTC": "donchian_mid_exit"}


def test_canceled_unknown_cid_with_cache_miss_is_noop():
    """If a cid is neither in shadow maps nor in the cache, cleanup is a no-op.
    This is the post-reconciliation path (stale venue cancel replay) and must
    not crash or touch any state."""
    module = _load_module("s1v1c_cancel_cache_miss")
    strategy = _strategy(module, cache=_FakeCache())
    pos = SimpleNamespace(exit_pending=True, symbol="BTC")
    strategy._open_positions["BTC"] = pos
    strategy._pending_entry_context["BTC"] = object()
    strategy._pending_exit_reasons["BTC"] = "reason"

    module.VisionDonchianV1C_NTStrategy.on_order_canceled(strategy, _FakeEvent("O-unknown-xxx"))

    # All pre-state intact
    assert pos.exit_pending is True
    assert "BTC" in strategy._pending_entry_context
    assert strategy._pending_exit_reasons == {"BTC": "reason"}


# ── 4. expire handler delegates to same cleanup path ─────────────────────────

def test_expired_exit_resets_exit_pending_like_canceled():
    module = _load_module("s1v1c_expire_exit")
    strategy = _strategy(module, cache=_FakeCache())

    cid = "S1-EXIT-ETH-2"
    strategy._pending_exits[cid] = "ETH"
    strategy._pending_exit_reasons["ETH"] = "trailing_stop"
    pos = SimpleNamespace(exit_pending=True, symbol="ETH")
    strategy._open_positions["ETH"] = pos

    module.VisionDonchianV1C_NTStrategy.on_order_expired(strategy, _FakeEvent(cid, reason="expired"))

    assert pos.exit_pending is False
    assert strategy._pending_exits == {}
    assert strategy._pending_exit_reasons == {}


def test_expired_nt_auto_exit_cid_resets_exit_pending_via_cache():
    module = _load_module("s1v1c_expire_nt_auto")
    cache = _FakeCache()
    cid = "O-20260416-000100"
    cache.register(cid, _FakeOrder(_InstrumentId("ETHUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = SimpleNamespace(exit_pending=True, symbol="ETH")
    strategy._open_positions["ETH"] = pos

    module.VisionDonchianV1C_NTStrategy.on_order_expired(strategy, _FakeEvent(cid, reason="expired"))

    assert pos.exit_pending is False


# ── 5. rejected/denied now resolve NT-auto cids correctly ────────────────────

def test_rejected_nt_auto_exit_cid_resets_exit_pending_via_cache():
    """Pre-refactor ``on_order_rejected`` used ``startswith("S1-EXIT")`` —
    NT-auto cids (``O-...``) fell through both branches and left
    ``exit_pending=True`` stuck. The new resolver path fixes this."""
    module = _load_module("s1v1c_reject_nt_auto")
    cache = _FakeCache()
    cid = "O-20260416-000200"
    cache.register(cid, _FakeOrder(_InstrumentId("BTCUSDT-PERP"), is_reduce_only=True))

    strategy = _strategy(module, cache=cache)
    pos = SimpleNamespace(exit_pending=True, symbol="BTC")
    strategy._open_positions["BTC"] = pos
    strategy._pending_exit_reasons["BTC"] = "donchian_mid_exit"

    module.VisionDonchianV1C_NTStrategy.on_order_rejected(strategy, _FakeEvent(cid, reason="rejected"))

    assert pos.exit_pending is False
    assert strategy._pending_exit_reasons == {}


def test_denied_structured_exit_cid_still_resets_exit_pending():
    module = _load_module("s1v1c_deny_structured")
    strategy = _strategy(module, cache=_FakeCache())

    cid = "S1-EXIT-BTC-5"
    strategy._pending_exits[cid] = "BTC"
    strategy._pending_exit_reasons["BTC"] = "circuit_breaker"
    pos = SimpleNamespace(exit_pending=True, symbol="BTC")
    strategy._open_positions["BTC"] = pos

    module.VisionDonchianV1C_NTStrategy.on_order_denied(strategy, _FakeEvent(cid, reason="risk_check_failed"))

    assert pos.exit_pending is False
    assert strategy._pending_exits == {}
    assert strategy._pending_exit_reasons == {}


# ── 6. source-level invariants ───────────────────────────────────────────────

def test_s1_v1c_source_defines_cancel_and_expire_handlers():
    src = S1_V1C.read_text()
    assert "def on_order_canceled" in src
    assert "def on_order_expired" in src
    assert "def _resolve_order_sym_and_kind" in src
    assert "def _cleanup_pending_for_kind" in src


def test_s1_v1c_source_drops_prefix_string_check_in_rejected_handler():
    """Post-refactor, on_order_rejected must NOT rely on a literal
    `startswith("S1-EXIT")` check — that broke NT-auto cid live-exit cleanup.
    The new implementation routes through `_resolve_order_sym_and_kind`."""
    src = S1_V1C.read_text()
    # guard against accidental revival of the prefix-string heuristic
    assert "oid.startswith(\"S1-EXIT\")" not in src
    assert "oid.startswith(\"S1-ENTRY\")" not in src


def test_s1_v1c_imports_ordercanceled_and_orderexpired():
    src = S1_V1C.read_text()
    assert "OrderCanceled" in src
    assert "OrderExpired" in src
