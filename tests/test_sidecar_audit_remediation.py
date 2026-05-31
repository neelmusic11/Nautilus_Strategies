"""A-6 sidecar subclass remediation gates — paired with NT-V3 90446d8.

Each test catches a specific bug found in the 2026-05-31 adversarial
audit (see NT-V3 memory/project_phase_a_audit_2026_05_31.md).

Where possible the gates are AST-based or runtime-behavioral — not
substring-grep — per feedback_test_gates_must_be_behavioral.md.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PROVIDER_PY = REPO_ROOT / "strategies" / "shared" / "sidecar_instrument_provider.py"


def _read() -> str:
    return PROVIDER_PY.read_text()


def _ast() -> ast.Module:
    return ast.parse(_read())


# ─────────────────────────────────────────────────────────────────────────────
# C1 — spot subclass queries trade fees, doesn't pass fee=None to _parse
# ─────────────────────────────────────────────────────────────────────────────

def _find_spot_class_node() -> ast.ClassDef:
    """Return the ClassDef AST node for SidecarBackedSpotInstrumentProvider."""
    tree = _ast()
    # The classes are nested inside _build_sidecar_provider_classes().
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ClassDef)
            and node.name == "SidecarBackedSpotInstrumentProvider"
        ):
            return node
    raise AssertionError("SidecarBackedSpotInstrumentProvider class not found")


def _find_futures_class_node() -> ast.ClassDef:
    tree = _ast()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ClassDef)
            and node.name == "SidecarBackedFuturesInstrumentProvider"
        ):
            return node
    raise AssertionError("SidecarBackedFuturesInstrumentProvider class not found")


def _find_method(cls: ast.ClassDef, name: str) -> ast.AsyncFunctionDef:
    for item in cls.body:
        if isinstance(item, ast.AsyncFunctionDef) and item.name == name:
            return item
    raise AssertionError(f"{cls.name}.{name} not found")


def test_c1_spot_subclass_does_not_pass_fee_none_to_parse_instrument():
    """C1 (2026-05-31 audit): the previous spot subclass passed
    `fee=None` to _parse_instrument, which made every spot strategy
    see zero trading fees. AST-walk to confirm fee=None is no longer
    the literal argument to _parse_instrument."""
    spot_cls = _find_spot_class_node()
    method = _find_method(spot_cls, "load_all_async")
    for call in ast.walk(method):
        if not isinstance(call, ast.Call):
            continue
        if not (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "_parse_instrument"
        ):
            continue
        for kw in call.keywords:
            if kw.arg == "fee":
                # Reject `fee=None` literal
                if isinstance(kw.value, ast.Constant) and kw.value.value is None:
                    raise AssertionError(
                        "_parse_instrument(fee=None) is the C1 bug. "
                        "Spot subclass must pass fees_dict.get(symbol) so "
                        "real per-symbol commission rates flow into the "
                        "NT-core Instrument; otherwise spot PnL is wrong."
                    )


def test_c1_spot_subclass_calls_query_spot_trade_fees():
    """C1: the fix involves calling self._http_wallet.query_spot_trade_fees()
    at the top of load_all_async (mirrors upstream)."""
    spot_cls = _find_spot_class_node()
    method = _find_method(spot_cls, "load_all_async")
    found = False
    for call in ast.walk(method):
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "query_spot_trade_fees"
        ):
            found = True
            break
    assert found, (
        "Spot subclass must call self._http_wallet.query_spot_trade_fees() "
        "to populate fees_dict — otherwise C1 regresses."
    )


# ─────────────────────────────────────────────────────────────────────────────
# C2 — futures subclass uses real fee tier, not hardcoded tier 0
# ─────────────────────────────────────────────────────────────────────────────

def test_c2_futures_subclass_does_not_hardcode_tier_zero_rates():
    """C2 (2026-05-31 audit): the previous futures subclass hardcoded
    makerCommissionRate='0.0002' and takerCommissionRate='0.0004'
    (Binance default tier 0). High-volume accounts qualify for lower
    tiers; this code ignored them. AST-walk to confirm no hardcoded
    literals are passed to BinanceFuturesCommissionRate."""
    fut_cls = _find_futures_class_node()
    method = _find_method(fut_cls, "load_all_async")
    bad_literals = {"0.0002", "0.0004"}
    for call in ast.walk(method):
        if not isinstance(call, ast.Call):
            continue
        if not (
            isinstance(call.func, ast.Name)
            and call.func.id == "BinanceFuturesCommissionRate"
        ):
            continue
        for kw in call.keywords:
            if (
                kw.arg in ("makerCommissionRate", "takerCommissionRate")
                and isinstance(kw.value, ast.Constant)
                and kw.value.value in bad_literals
            ):
                raise AssertionError(
                    f"C2 regression: BinanceFuturesCommissionRate({kw.arg}="
                    f"{kw.value.value!r}) hardcodes tier-0 fees. Look up the "
                    f"account fee tier via "
                    f"self._http_account.query_futures_account_info().feeTier."
                )


def test_c2_futures_subclass_queries_account_fee_tier():
    """C2: positive check — query_futures_account_info must be called
    somewhere in the futures subclass (the call may live in
    load_all_async directly or in a retry-helper method like
    _query_fee_tier_with_retry that load_all_async delegates to)."""
    fut_cls = _find_futures_class_node()
    found = False
    for call in ast.walk(fut_cls):
        if (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Attribute)
            and call.func.attr == "query_futures_account_info"
        ):
            found = True
            break
    assert found, (
        "Futures subclass must call query_futures_account_info() to look "
        "up the account fee tier — otherwise C2 regresses."
    )


# ─────────────────────────────────────────────────────────────────────────────
# C4 — patched factories are wrapped with functools.lru_cache(1)
# ─────────────────────────────────────────────────────────────────────────────

def test_c4_patched_factories_wrap_with_lru_cache():
    """C4 (2026-05-31 audit): upstream factories are @lru_cache(1)'d
    so all callers share the same provider instance. The patch must
    preserve this — otherwise data + exec clients get different
    instances and their instrument caches diverge silently."""
    text = _read()
    # Look for the two patch sites, both with lru_cache wrapping.
    pattern = re.compile(
        r"_f\.(get_cached_binance_(?:spot|futures)_instrument_provider)\s*=\s*"
        r"functools\.lru_cache\(1\)\(_patched_\w+\)"
    )
    matches = pattern.findall(text)
    assert len(matches) == 2, (
        f"Expected 2 lru_cache(1)-wrapped factory patches; found {len(matches)}. "
        f"Without the wrap, NT-core's data + exec clients receive different "
        f"provider instances (C4 bug)."
    )


def test_c4_module_imports_functools():
    """C4: `import functools` must be at module top so the lru_cache
    wrapper resolves."""
    text = _read()
    assert re.search(r"^import functools$", text, re.MULTILINE), (
        "Module must `import functools` for the C4 fix."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Logging-as-traceback (audit feedback): converts swallowed exceptions
# into proper tracebacks via log.exception()
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# C2-followup — retry-with-backoff for -1003 cold-start storm
# (2026-05-31 ~10:10 operator smoke gate caught the bug)
# ─────────────────────────────────────────────────────────────────────────────

def test_c2_followup_futures_subclass_has_retry_helper():
    """Operator smoke gate at 2026-05-31 ~10:10 surfaced a cold-start
    storm: 10 strategies + 6000/min IP limit → -1003 → silent fall-back
    to tier-0 fees. The fix is a retry-with-backoff helper. AST-walk
    the futures class for an `async def _query_fee_tier_with_retry`."""
    fut_cls = _find_futures_class_node()
    has_retry = any(
        isinstance(m, ast.AsyncFunctionDef) and m.name == "_query_fee_tier_with_retry"
        for m in fut_cls.body
    )
    assert has_retry, (
        "Futures subclass must define `_query_fee_tier_with_retry` so "
        "transient -1003 rate-limit errors do not silently degrade fees "
        "to tier-0. See operator smoke gate at 2026-05-31 ~10:10."
    )


def test_c2_followup_retry_helper_sleeps_and_bounds_attempts():
    """The retry helper must (a) call `asyncio.sleep(...)` to back off
    and (b) bound the attempt count via a parameter (otherwise an
    auth failure becomes an infinite retry loop)."""
    fut_cls = _find_futures_class_node()
    retry_helper = None
    for m in fut_cls.body:
        if isinstance(m, ast.AsyncFunctionDef) and m.name == "_query_fee_tier_with_retry":
            retry_helper = m
            break
    assert retry_helper is not None, "missing _query_fee_tier_with_retry"

    # (a) asyncio.sleep call
    sleeps = [
        c for c in ast.walk(retry_helper)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr == "sleep"
    ]
    assert sleeps, (
        "_query_fee_tier_with_retry must call asyncio.sleep(...) to back off "
        "between attempts — otherwise it just hammers Binance during -1003."
    )

    # (b) max_attempts is a parameter
    arg_names = {arg.arg for arg in retry_helper.args.args}
    assert "max_attempts" in arg_names, (
        "_query_fee_tier_with_retry must take a `max_attempts` parameter "
        "so the retry loop is bounded."
    )


def test_msgspec_convert_failures_use_log_exception_not_warning():
    """The fallback path when msgspec.convert fails must use
    log.exception() so operators get the traceback (was a warning
    that ate the root cause)."""
    text = _read()
    # Locate the try/except blocks around msgspec.convert and check
    # the except handler logs via .exception not .warning.
    # Capture each except: that mentions "exchangeInfo convert failed".
    blocks = re.findall(
        r"except [^\n]+:\s*\n([^\n]+?\n[^\n]+?exchangeInfo convert failed[^\n]*)",
        text,
    )
    assert len(blocks) >= 2, (
        f"Expected 2 convert-failure handling blocks (spot+futures); "
        f"found {len(blocks)} — regex may need updating"
    )
    for block in blocks:
        assert "_log.exception" in block, (
            f"msgspec.convert failure must use _log.exception() to surface "
            f"the traceback. log.warning() swallows the root cause. Got:\n{block}"
        )
