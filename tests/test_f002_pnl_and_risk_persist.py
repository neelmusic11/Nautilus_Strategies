"""F-002 — realized PnL persistence + daily-kill baseline survival across restart.

Two offline-provable parts (runtime flag-flip + restart-persist soak → Re-Arm):

1. **`pnl_abs` close-site completeness** — every `log_trade_close()` call in the
   NS4DCA strategies must pass `pnl_abs=` so closed `live_trades` rows carry a
   non-NULL realized `pnl_usdt`. A NULL there silently blinds the consec-loss
   kill-switch and undercounts the daily-kill (both NULL-safe, no crash — which
   is exactly why it went unnoticed). This guards the fix + catches regression.

2. **Daily-kill baseline semantics** — S4's daily-kill anchor (the
   DailyPnLKillMixin baseline) must re-anchor only on a UTC day rollover, not on
   every check. F-002 persists that baseline (save_peak, flag-gated) so an
   intraday restart reloads the real day-start anchor instead of re-anchoring to
   current equity — which would erase the day's drawdown memory and defeat the
   kill. These tests prove the rollover hook the persistence depends on, and why
   the anchor matters (the entry-block reads it).
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_NS4DCA = ROOT / "strategies" / "S11" / "S11_ns4dca_Binance"


# --- 1. pnl_abs close-site completeness guard ------------------------------

def _call_args(src: str, open_paren: int) -> str:
    """Return the exact argument text of a call, from the given '(' to its
    matching ')', so the assertion is scoped to a SINGLE call (no fixed-window
    overlap false-positives — R1 audit F002-4)."""
    depth = 1
    i = open_paren + 1
    while i < len(src) and depth > 0:
        c = src[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        i += 1
    return src[open_paren + 1:i - 1]


def _assert_every_close_passes_pnl_abs(fname: str) -> int:
    src = (_NS4DCA / fname).read_text(encoding="utf-8")
    n = 0
    idx = 0
    needle = "log_trade_close("
    while True:
        i = src.find(needle, idx)
        if i == -1:
            break
        open_paren = i + len(needle) - 1
        idx = open_paren + 1
        args = _call_args(src, open_paren)
        # Skip bare mentions in comments/docstrings ("log_trade_close() when
        # PG is connected") — a real call has symbol= in its args.
        if "symbol=" not in args:
            continue
        n += 1
        assert "pnl_abs=" in args, (
            f"{fname}: a log_trade_close call omits pnl_abs= → closed "
            f"live_trades.pnl_usdt would be NULL (blinds kill-switch / "
            f"undercounts daily-kill). Args: {args[:120]!r}"
        )
    return n


# (BP-004) The futures-variant close-site check was dropped: the dead
# Newstrategy4dcaCTL_NT_Futures.py duplicate was retired to /retired. The live
# S11 is the spot Newstrategy4dcaCTL_NT.py, checked below.
def test_ns4dca_spot_close_sites_pass_pnl_abs():
    assert _assert_every_close_passes_pnl_abs("Newstrategy4dcaCTL_NT.py") >= 2


# --- 2. daily-kill baseline rollover / persistence semantics ---------------

def _kill_service():
    # BP-004: the v1 DailyPnLKillMixin was retired to /retired; the live fleet
    # uses DailyPnLKillService (a method-for-method mirror of the mixin) via the
    # RiskGateForwarder. The baseline / rollover / entry-block semantics under
    # test here are identical.
    from strategies.shared.services.daily_pnl_kill_service import DailyPnLKillService

    return DailyPnLKillService(threshold=0.10)  # -10% blocks entries


def test_baseline_holds_within_day_and_reanchors_only_on_rollover():
    m = _kill_service()
    d1 = datetime(2026, 6, 11, 12, 0, tzinfo=timezone.utc)
    m.reset_baseline(1000.0, d1)
    assert m._today_baseline_equity == 1000.0

    # Same UTC day → NO rollover; baseline unchanged even as equity drops.
    assert m.check_reset(d1, current_equity=900.0) is False
    assert m._today_baseline_equity == 1000.0

    # Next UTC day → rollover True, baseline re-anchors to current equity.
    d2 = datetime(2026, 6, 12, 0, 5, tzinfo=timezone.utc)
    assert m.check_reset(d2, current_equity=900.0) is True
    assert m._today_baseline_equity == 900.0


def test_entry_block_reads_the_baseline_so_persistence_matters():
    # This is WHY F-002 persists the baseline: the block is measured from the
    # day anchor. If a mid-day restart re-anchored to current (post-loss)
    # equity, the same drawdown would no longer block — the kill is defeated.
    m = _kill_service()
    d1 = datetime(2026, 6, 11, 9, 0, tzinfo=timezone.utc)
    m.reset_baseline(1000.0, d1)
    assert m.blocks_entry(800.0) is True    # -20% ≤ -10% → blocked
    assert m.blocks_entry(950.0) is False   # -5% → allowed

    # Simulate the BUG (re-anchor to current equity on restart) → block lost.
    m.reset_baseline(800.0, d1)
    assert m.blocks_entry(800.0) is False   # the defeat F-002 prevents
