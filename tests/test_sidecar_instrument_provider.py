"""A-6 follow-up — sidecar-backed Binance instrument provider gates.

Verifies the subclass module structure + the run.py monkeypatch
plumbing. Does NOT instantiate nautilus_trader provider objects (that
would require a live BinanceHttpClient + LiveClock + msgbus); the
behavioural contract is exercised by the broader strategy startup
smoke test once nautilus_trader is on PYTHONPATH.

This suite runs on a vanilla python install: no nautilus_trader, no
sidecar client. The module under test is built to no-op cleanly when
either is missing — these gates make that contract explicit.
"""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROVIDER_PY = REPO_ROOT / "strategies" / "shared" / "sidecar_instrument_provider.py"
RUN_PY = REPO_ROOT / "strategies" / "run.py"


def _read(p: Path) -> str:
    return p.read_text()


# ─────────────────────────────────────────────────────────────────────────────
# Module exists + exposes the contract
# ─────────────────────────────────────────────────────────────────────────────

def test_module_exists():
    assert PROVIDER_PY.is_file(), (
        f"Expected sidecar provider module at {PROVIDER_PY}"
    )


def test_module_exports_install_function():
    text = _read(PROVIDER_PY)
    assert "def install_sidecar_provider_classes" in text, (
        "sidecar_instrument_provider.py must expose install_sidecar_provider_classes() — "
        "this is the entry point monkeypatched into NT-core's factories from run.py."
    )


def test_module_exports_two_subclasses():
    text = _read(PROVIDER_PY)
    assert "class SidecarBackedSpotInstrumentProvider" in text, (
        "Missing SidecarBackedSpotInstrumentProvider subclass."
    )
    assert "class SidecarBackedFuturesInstrumentProvider" in text, (
        "Missing SidecarBackedFuturesInstrumentProvider subclass."
    )


def test_module_overrides_load_all_async_on_both():
    text = _read(PROVIDER_PY)
    # Both subclasses must override load_all_async, the canonical
    # entry point used by NT-core's BinanceDataClient._connect().
    overrides = re.findall(r"async def load_all_async\(", text)
    assert len(overrides) >= 2, (
        f"Expected ≥2 load_all_async overrides (spot + futures), got "
        f"{len(overrides)}. NT-core's _connect() calls load_all_async; "
        f"missing override = sidecar bypassed = ≤24/24h budget violated."
    )


def test_module_handles_sidecar_unreachable():
    """Both subclasses must delegate to super().load_all_async() when
    the sidecar is unreachable — strategies must still start during a
    sidecar outage."""
    text = _read(PROVIDER_PY)
    # The fallback path must call the upstream method, not raise.
    assert "super().load_all_async" in text, (
        "When sidecar is unreachable the subclass must delegate to "
        "super().load_all_async() so the strategy still starts."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Module imports cleanly without nautilus_trader installed
# ─────────────────────────────────────────────────────────────────────────────

def test_module_imports_without_nautilus_trader():
    """The module is meant to be safe to import even when
    nautilus_trader is not on PYTHONPATH (e.g. lint runs / CI tests
    that don't pull the wheel). _build_sidecar_provider_classes()
    returns None instead of raising."""
    # Force-reimport in this test process to exercise the fail path.
    sys.path.insert(0, str(REPO_ROOT))
    mod_name = "strategies.shared.sidecar_instrument_provider"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    mod = importlib.import_module(mod_name)
    assert hasattr(mod, "install_sidecar_provider_classes")
    # Calling install() with no nautilus_trader should return False or
    # at least not raise. (It returns True only when both the sidecar
    # client AND nautilus_trader are importable AND the patch succeeds.)
    try:
        result = mod.install_sidecar_provider_classes()
    except Exception as exc:
        raise AssertionError(
            f"install_sidecar_provider_classes() raised: {exc}. "
            "Must be a safe no-op when deps are missing."
        )
    assert isinstance(result, bool), (
        f"install() must return bool; got {type(result).__name__}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# run.py wires the install at startup
# ─────────────────────────────────────────────────────────────────────────────

def test_run_py_calls_install_at_startup():
    text = _read(RUN_PY)
    assert "install_sidecar_provider_classes" in text, (
        "strategies/run.py must call install_sidecar_provider_classes() "
        "at module-import time so NT-core's factories pick up the "
        "subclass before TradingNode.build() runs."
    )


def test_run_py_install_before_trading_node_build():
    """The install must fire before TradingNode is constructed,
    otherwise NT-core's @lru_cache binds to the upstream class first
    and the patch is a no-op.

    The check uses the actual import statement
    ``from nautilus_trader.live.node import TradingNode`` to ignore
    docstring mentions of "TradingNode".
    """
    text = _read(RUN_PY)
    install_idx = text.find("install_sidecar_provider_classes(")
    # Look for the actual import (inside build_trading_node())
    m = re.search(r"from\s+nautilus_trader\.live\.node\s+import\s+TradingNode", text)
    assert install_idx > 0, "install_sidecar_provider_classes() not found in run.py"
    assert m is not None, "TradingNode import not found in run.py"
    import_idx = m.start()
    assert install_idx < import_idx, (
        f"install_sidecar_provider_classes() must run BEFORE the "
        f"`from nautilus_trader.live.node import TradingNode` statement "
        f"(install at byte {install_idx}, import at byte {import_idx}). "
        f"Otherwise NT-core's @lru_cache binds to upstream factories first."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Health-probe and install paths coexist
# ─────────────────────────────────────────────────────────────────────────────

def test_run_py_has_both_probe_and_install():
    """The health probe (logs sidecar reachability) and the subclass
    install (rewires NT-core providers) are independent pieces of
    A-6 — both must be present."""
    text = _read(RUN_PY)
    assert "_probe_instrument_provider_sidecar" in text, "Missing A-6 health probe"
    assert "install_sidecar_provider_classes" in text, "Missing A-6 subclass install"


# ─────────────────────────────────────────────────────────────────────────────
# HIGH follow-up (2026-07-02 audit): the sidecar fast-path is now wrapped so ANY
# raise falls back to the vendored path instead of propagating out of _connect
# and freezing the node. Structural gates + behavioural proof of the guard.
# ─────────────────────────────────────────────────────────────────────────────

def test_load_all_async_is_guarded_wrapper_on_both():
    """Both providers must have load_all_async delegate to
    _load_all_via_sidecar inside a try/except that falls back to
    super().load_all_async on ANY Exception (the 2026-07-02 freeze class)."""
    text = _read(PROVIDER_PY)
    assert text.count("async def _load_all_via_sidecar(") >= 2, (
        "Both providers must move the fast-path body into "
        "_load_all_via_sidecar so the wrapper can guard it."
    )
    assert text.count("await self._load_all_via_sidecar(") >= 2, (
        "Each load_all_async wrapper must call self._load_all_via_sidecar."
    )
    # The wrapper's except-branch must fall back, not swallow.
    assert re.search(
        r"except Exception as e:\s*\n\s*self\._log\.exception\(",
        text,
    ), "The guard must log via the 2-arg _log.exception(msg, e) form."


def test_spot_fee_fail_falls_back_not_bare_return():
    """The spot fee-query BinanceClientError handler must fall back to
    super().load_all_async(), NOT bare-return (which leaves the engine
    with ZERO instruments)."""
    text = _read(PROVIDER_PY)
    # There must be no bare `return` immediately after the spot fee-fail
    # error log. Assert the fallback form is present in that block.
    assert re.search(
        r"spot trade-fee query failed.*?falling back to direct\s*\n?\s*"
        r'.*?/exchangeInfo\."\s*\n\s*\)\s*\n\s*return await super\(\)\.load_all_async',
        text,
        re.DOTALL,
    ), "Spot fee-query failure must fall back, not bare-return."


# --- Behavioural (requires nautilus_trader; runs in the runner image / any NT env) ---

def _build_provider_instance(venue: str):
    import pytest
    pytest.importorskip("nautilus_trader")
    sys.path.insert(0, str(REPO_ROOT))
    mod_name = "strategies.shared.sidecar_instrument_provider"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    mod = importlib.import_module(mod_name)
    classes = mod._build_sidecar_provider_classes()
    if classes is None:
        pytest.skip("nautilus_trader provider classes not buildable")
    SpotCls, FutCls = classes
    cls = SpotCls if venue == "spot" else FutCls
    inst = object.__new__(cls)  # bypass the heavy live-client __init__

    class _FakeLog:
        def exception(self, *a, **k): pass
        def warning(self, *a, **k): pass
        def error(self, *a, **k): pass
        def info(self, *a, **k): pass
        def debug(self, *a, **k): pass
    inst._log = _FakeLog()
    base = cls.__mro__[1]  # BinanceSpot/FuturesInstrumentProvider
    return mod, inst, cls, base


def _run(coro):
    import asyncio
    return asyncio.new_event_loop().run_until_complete(coro)


def test_wrapper_falls_back_when_inner_raises():
    """The exact 2026-07-02 freeze class: if the sidecar fast-path RAISES,
    the wrapper must fall back to the vendored base load_all_async EXACTLY
    ONCE (not propagate, not double-call)."""
    for venue in ("spot", "futures"):
        mod, inst, cls, base = _build_provider_instance(venue)
        calls = {"base": 0}

        async def _boom(filters=None):
            raise RuntimeError("sidecar exploded")

        async def _spy(self, filters=None):
            calls["base"] += 1

        inst._load_all_via_sidecar = _boom
        orig = base.load_all_async
        base.load_all_async = _spy
        try:
            _run(cls.load_all_async(inst, filters=None))
        finally:
            base.load_all_async = orig
        assert calls["base"] == 1, (
            f"{venue}: inner raised → wrapper must fall back to base exactly "
            f"once (got {calls['base']}). This is the anti-freeze guarantee."
        )


def test_wrapper_does_not_swallow_cancellederror():
    """CancelledError (BaseException) must propagate — a cancelled connect
    must NOT be turned into a spurious /exchangeInfo fallback."""
    import asyncio
    import pytest
    for venue in ("spot", "futures"):
        mod, inst, cls, base = _build_provider_instance(venue)
        calls = {"base": 0}

        async def _cancel(filters=None):
            raise asyncio.CancelledError()

        async def _spy(self, filters=None):
            calls["base"] += 1

        inst._load_all_via_sidecar = _cancel
        orig = base.load_all_async
        base.load_all_async = _spy
        try:
            with pytest.raises(asyncio.CancelledError):
                _run(cls.load_all_async(inst, filters=None))
        finally:
            base.load_all_async = orig
        assert calls["base"] == 0, (
            f"{venue}: CancelledError must NOT trigger the base fallback."
        )


def test_wrapper_happy_path_no_double_load():
    """On success the wrapper must NOT call the base (no double-load /
    double /exchangeInfo fetch)."""
    for venue in ("spot", "futures"):
        mod, inst, cls, base = _build_provider_instance(venue)
        calls = {"base": 0}

        async def _ok(filters=None):
            return None  # sidecar path succeeded

        async def _spy(self, filters=None):
            calls["base"] += 1

        inst._load_all_via_sidecar = _ok
        orig = base.load_all_async
        base.load_all_async = _spy
        try:
            _run(cls.load_all_async(inst, filters=None))
        finally:
            base.load_all_async = orig
        assert calls["base"] == 0, (
            f"{venue}: happy path must not invoke the base fallback."
        )
