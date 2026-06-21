"""Regression coverage for G8 / F15.3 — SL-gate percentile cache.

The old ``_sl_regime_state`` did a linear scan of up to 8760 ATR-history
values per bar to compute the percentile rank of the current ATR.
F15.3 swaps that for a sorted mirror kept in lockstep with the deque
and a single ``bisect.bisect_left`` for O(log n) rank.

These tests pin two invariants:
  1. **Correctness**: the new `pct_rank` is bit-identical to the old
     linear-scan result across randomised fill sequences (including
     duplicates, monotone ramps, and oscillations).
  2. **Mirror consistency**: after every feed of a BTC bar, the sorted
     mirror is a sorted copy of the deque contents (no drift, no stale
     entries after eviction).
"""
from __future__ import annotations

import bisect
import importlib.util
import random
import sys
from collections import deque
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

MIXIN_PY = REPO_ROOT / "strategies" / "shared" / "sl_gate_mixin.py"
spec = importlib.util.spec_from_file_location("sl_gate_mixin_cache_test", MIXIN_PY)
assert spec is not None and spec.loader is not None
mixin_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mixin_mod)


class _FakeCfg:
    btc_sma_bars = 48  # keep tests fast
    g2_enabled = False
    g2_ho_enabled = False
    reg_v11_enabled = True


def _make_strategy():
    cls = type("FakeStrategy", (mixin_mod.SLGateMixin,), {})
    s = cls()
    s.cfg = _FakeCfg()
    # Shrink the atr_hist window for deterministic eviction coverage.
    s._btc_closes = deque([100.0] * 48, maxlen=200)
    s._sl_gates_init()
    # Override defaults to a small window so we can exercise eviction
    # without feeding 8760+ bars per test. Also shrink atr_period so
    # atr_hist starts growing after the first few bars.
    s._sl_reg_atr_period = 4
    s._sl_reg_atr_hist_len = 50
    s._sl_reg_tr_deque = deque(maxlen=s._sl_reg_atr_period)
    s._sl_reg_tr_sum = 0.0
    s._sl_reg_atr_hist = deque(maxlen=51)
    s._sl_reg_atr_sorted = []
    s._sl_reg_prev_close = None
    return s


def _linear_scan_pct_rank(atr_hist: deque) -> float:
    """The pre-F15.3 implementation, verbatim — used as the oracle."""
    current = atr_hist[-1]
    count_less = 0
    last_idx = len(atr_hist) - 1
    for i, v in enumerate(atr_hist):
        if i == last_idx:
            break
        if v < current:
            count_less += 1
    return count_less / max(last_idx, 1)


def _new_pct_rank(atr_hist: deque, sorted_mirror: list) -> float:
    """The F15.3 O(log n) implementation."""
    current = atr_hist[-1]
    count_less = bisect.bisect_left(sorted_mirror, current)
    last_idx = len(atr_hist) - 1
    return count_less / max(last_idx, 1)


# ── bit-identity across ramps and duplicates ────────────────────────────────

def test_monotone_increasing_ramp() -> None:
    s = _make_strategy()
    for i in range(100):
        # Feed via _sl_on_btc_bar — need a close and high/low that produce TR.
        s._btc_closes.append(100.0 + i)
        s._sl_on_btc_bar(high=101.0 + i, low=99.0 + i)

    assert len(s._sl_reg_atr_sorted) == len(s._sl_reg_atr_hist)
    assert sorted(s._sl_reg_atr_hist) == s._sl_reg_atr_sorted
    assert _new_pct_rank(s._sl_reg_atr_hist, s._sl_reg_atr_sorted) == \
           _linear_scan_pct_rank(s._sl_reg_atr_hist)


def test_monotone_decreasing_ramp() -> None:
    s = _make_strategy()
    for i in range(100):
        base = 200.0 - i
        s._btc_closes.append(base)
        s._sl_on_btc_bar(high=base + 1.0, low=base - 1.0)
    assert sorted(s._sl_reg_atr_hist) == s._sl_reg_atr_sorted
    assert _new_pct_rank(s._sl_reg_atr_hist, s._sl_reg_atr_sorted) == \
           _linear_scan_pct_rank(s._sl_reg_atr_hist)


def test_constant_values_with_duplicates() -> None:
    """All TR equal → current ATR equals every historical ATR → rank = 0."""
    s = _make_strategy()
    for _ in range(100):
        s._btc_closes.append(100.0)
        s._sl_on_btc_bar(high=102.0, low=98.0)
    # Every atr_hist entry is the same constant. bisect_left on current
    # gives 0; old code also gives 0 (nothing strictly less than itself).
    assert sorted(s._sl_reg_atr_hist) == s._sl_reg_atr_sorted
    assert _new_pct_rank(s._sl_reg_atr_hist, s._sl_reg_atr_sorted) == \
           _linear_scan_pct_rank(s._sl_reg_atr_hist) == 0.0


def test_random_oscillation() -> None:
    s = _make_strategy()
    rng = random.Random(42)
    for _ in range(500):
        c = rng.uniform(90.0, 110.0)
        h = c + rng.uniform(0.1, 5.0)
        lo = c - rng.uniform(0.1, 5.0)
        s._btc_closes.append(c)
        s._sl_on_btc_bar(high=h, low=lo)

    # Mirror must stay consistent with the deque at every step.
    assert len(s._sl_reg_atr_sorted) == len(s._sl_reg_atr_hist)
    assert sorted(s._sl_reg_atr_hist) == s._sl_reg_atr_sorted
    assert _new_pct_rank(s._sl_reg_atr_hist, s._sl_reg_atr_sorted) == \
           _linear_scan_pct_rank(s._sl_reg_atr_hist)


def test_bitidentity_at_every_step() -> None:
    """After every single bar, the two implementations must agree —
    not just at the end. This catches drift introduced by off-by-one
    in the eviction path."""
    s = _make_strategy()
    rng = random.Random(7)
    for _ in range(300):
        c = rng.uniform(50.0, 200.0)
        s._btc_closes.append(c)
        s._sl_on_btc_bar(high=c + rng.uniform(0.5, 10), low=c - rng.uniform(0.5, 10))
        if len(s._sl_reg_atr_hist) >= 2:
            assert sorted(s._sl_reg_atr_hist) == s._sl_reg_atr_sorted, (
                f"drift after {len(s._sl_reg_atr_hist)} bars"
            )
            assert _new_pct_rank(s._sl_reg_atr_hist, s._sl_reg_atr_sorted) == \
                   _linear_scan_pct_rank(s._sl_reg_atr_hist)


def test_eviction_preserves_mirror_length() -> None:
    """Once the deque saturates its maxlen, every append evicts one value;
    the mirror must lose exactly one element and gain exactly one."""
    s = _make_strategy()
    rng = random.Random(123)
    # Fill past maxlen so eviction happens repeatedly.
    for _ in range(200):
        c = rng.uniform(95.0, 105.0)
        s._btc_closes.append(c)
        s._sl_on_btc_bar(high=c + 0.5, low=c - 0.5)

    assert len(s._sl_reg_atr_hist) == s._sl_reg_atr_hist.maxlen
    assert len(s._sl_reg_atr_sorted) == len(s._sl_reg_atr_hist)
    # Mirror is strictly sorted
    assert s._sl_reg_atr_sorted == sorted(s._sl_reg_atr_sorted)
    # And contains the same multiset as the deque
    assert sorted(s._sl_reg_atr_hist) == s._sl_reg_atr_sorted


# ── late-init warning (F15.2) ───────────────────────────────────────────────

def test_late_init_warns(caplog) -> None:
    import logging

    s = _make_strategy()
    # Feed one bar so _sl_reg_prev_close is set.
    s._btc_closes.append(100.0)
    s._sl_on_btc_bar(high=101.0, low=99.0)
    assert s._sl_reg_prev_close is not None

    caplog.set_level(logging.WARNING, logger="sl_gate_mixin_cache_test")
    s._sl_gates_init()
    messages = [r.getMessage() for r in caplog.records]
    assert any("G8/F15.2" in m for m in messages), (
        f"expected late-init warning; got messages={messages}"
    )


# ── REG-V11 warmup no-trade visibility (2026-06-08) ─────────────────────────
# Before this fix, an enabled-but-unwarmed REG-V11 returned the most-defensive
# regime (long size x0 → every entry blocked) SILENTLY for ~365 days. These
# tests pin that the no-trade is now (a) still correct (blocks), and (b) loud
# + counted, so it can never recur unnoticed.

def test_reg_v11_warmup_blocks_and_warns_once_then_counts(caplog) -> None:
    import logging

    s = _make_strategy()
    # No BTC bars fed → the ATR history is empty → regime is in warmup.
    caplog.set_level(logging.WARNING, logger="sl_gate_mixin_cache_test")

    state, long_mult, _short = s._sl_regime_state()
    # Still the most-defensive regime → long size x0 → entries blocked.
    assert state == "D" and long_mult == 0.0
    assert s._sl_reg_warmup_block_count == 1

    msgs = [r.getMessage() for r in caplog.records]
    assert any("REG-V11" in m and "BLOCKS ALL ENTRIES" in m for m in msgs), msgs

    # Subsequent warmup blocks keep counting but do NOT spam the log.
    for _ in range(4):
        s._sl_regime_state()
    assert s._sl_reg_warmup_block_count == 5
    reg_warns = [m for m in (r.getMessage() for r in caplog.records) if "REG-V11" in m]
    assert len(reg_warns) == 1, reg_warns


def test_reg_v11_warm_returns_real_state_without_warning(caplog) -> None:
    import logging

    s = _make_strategy()  # small windows: atr_period=4, atr_hist_len=50
    # Feed enough BTC bars (with TR variation) to fill the ATR history past
    # atr_hist_len+1 so the classifier leaves warmup.
    rng = random.Random(99)
    for _ in range(150):
        c = rng.uniform(90.0, 110.0)
        s._btc_closes.append(c)
        s._sl_on_btc_bar(high=c + rng.uniform(0.5, 5.0), low=c - rng.uniform(0.5, 5.0))
    assert len(s._sl_reg_atr_hist) >= s._sl_reg_atr_hist_len + 1  # warm

    caplog.set_level(logging.WARNING, logger="sl_gate_mixin_cache_test")
    state, _long, _short = s._sl_regime_state()
    assert state in ("A", "B", "C", "D")
    # Warm → no warmup block, no warmup warning.
    assert s._sl_reg_warmup_block_count == 0
    assert not any("REG-V11" in r.getMessage() for r in caplog.records)
