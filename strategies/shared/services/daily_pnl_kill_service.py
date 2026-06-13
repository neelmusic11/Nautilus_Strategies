"""DailyPnLKillService — composed-service extraction of DailyPnLKillMixin.

Faithful 1:1 extraction of ``strategies/shared/daily_pnl_kill_mixin.py``
(Phase C0.5 / §13.5). Tracks today's starting equity (snapshot at 00:00 UTC or
strategy start); blocks new entries when the configured drawdown threshold is
breached. Existing positions are NOT auto-flattened (the strategy's exit logic
decides). Auto-resets at 00:00 UTC each day using the current equity as the new
baseline.

Composed form: the strategy holds ``self._daily_kill = DailyPnLKillService(
threshold=config.daily_kill_threshold)``. The threshold and the baseline
equity/date are held INTERNALLY on the service (the mixin held them as the
class/instance attributes ``daily_kill_threshold`` / ``_today_baseline_equity``
/ ``_today_baseline_date`` on the strategy ``self``).

The three method names map 1:1 to the mixin methods the strategy called:
  reset_baseline(eq)              ← ``_daily_pnl_kill_reset_baseline``
  check_reset(current_equity=...) ← ``_daily_pnl_kill_check_reset``
  blocks_entry(eq)                ← ``_daily_pnl_kill_blocks_entry``

The strategy keeps thin shims under the exact mixin method names so the
migration stays strategy-local and byte-identical.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional


class DailyPnLKillService:
    """Per-strategy daily PnL drawdown kill, held by composition.

    Mirrors ``DailyPnLKillMixin`` method-for-method. ``threshold`` defaults to
    0.08 (= -8%), matching the mixin's class attribute default.
    """

    def __init__(self, threshold: float = 0.08) -> None:
        self.daily_kill_threshold: float = float(threshold)
        self._today_baseline_equity: Optional[float] = None
        self._today_baseline_date: Optional[str] = None

    def reset_baseline(
        self,
        starting_equity: float,
        now_utc: Optional[datetime] = None,
    ) -> None:
        """Mirror of ``_daily_pnl_kill_reset_baseline``."""
        now_utc = now_utc or datetime.now(timezone.utc)
        self._today_baseline_equity = float(starting_equity)
        self._today_baseline_date = now_utc.strftime("%Y-%m-%d")

    def check_reset(
        self,
        now_utc: Optional[datetime] = None,
        current_equity: Optional[float] = None,
    ) -> bool:
        """Mirror of ``_daily_pnl_kill_check_reset``. Returns True iff the UTC
        date has rolled over and the baseline was reset (using current_equity
        if provided)."""
        now_utc = now_utc or datetime.now(timezone.utc)
        today = now_utc.strftime("%Y-%m-%d")
        if self._today_baseline_date != today:
            if current_equity is not None:
                self.reset_baseline(current_equity, now_utc)
            return True
        return False

    def blocks_entry(self, current_equity: float) -> bool:
        """Mirror of ``_daily_pnl_kill_blocks_entry``. Returns True iff today's
        drawdown >= |daily_kill_threshold| — new entries should be blocked.
        Defaults to False (entry allowed) when no baseline has been set."""
        if self._today_baseline_equity is None or self._today_baseline_equity <= 0:
            return False
        drawdown = (current_equity - self._today_baseline_equity) / self._today_baseline_equity
        return drawdown <= -abs(self.daily_kill_threshold)
