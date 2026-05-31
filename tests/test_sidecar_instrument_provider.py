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
