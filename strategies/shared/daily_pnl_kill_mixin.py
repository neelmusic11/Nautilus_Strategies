"""Per-strategy daily PnL drawdown kill — Phase C0.5 / §13.5.

Tracks today's starting equity (snapshot at 00:00 UTC or strategy start). Each
on_bar invokes `_daily_pnl_kill_check_reset()` then
`_daily_pnl_kill_blocks_entry(current_equity)`. When the drawdown threshold is
breached, new entries are blocked; existing positions are NOT auto-flattened
(the strategy's exit logic decides).

Auto-resets at 00:00 UTC each day using the current equity as the new baseline.
"""
from datetime import datetime, timezone
from typing import Optional


class DailyPnLKillMixin:
    """Mixin for NT Strategy classes.

    Override `daily_kill_threshold` via StrategyConfig (default 0.08 = -8%).
    The strategy must call `_daily_pnl_kill_reset_baseline(initial_equity)` at
    on_start and `_daily_pnl_kill_check_reset(...)` + check
    `_daily_pnl_kill_blocks_entry(current_equity)` each bar.
    """

    daily_kill_threshold: float = 0.08

    _today_baseline_equity: Optional[float] = None
    _today_baseline_date: Optional[str] = None

    def _daily_pnl_kill_reset_baseline(
        self,
        starting_equity: float,
        now_utc: Optional[datetime] = None,
    ) -> None:
        now_utc = now_utc or datetime.now(timezone.utc)
        self._today_baseline_equity = float(starting_equity)
        self._today_baseline_date = now_utc.strftime("%Y-%m-%d")

    def _daily_pnl_kill_check_reset(
        self,
        now_utc: Optional[datetime] = None,
        current_equity: Optional[float] = None,
    ) -> bool:
        """Returns True iff the UTC date has rolled over and the baseline
        was reset (using current_equity if provided)."""
        now_utc = now_utc or datetime.now(timezone.utc)
        today = now_utc.strftime("%Y-%m-%d")
        if self._today_baseline_date != today:
            if current_equity is not None:
                self._daily_pnl_kill_reset_baseline(current_equity, now_utc)
            return True
        return False

    def _daily_pnl_kill_blocks_entry(self, current_equity: float) -> bool:
        """Returns True iff today's drawdown >= |daily_kill_threshold| —
        new entries should be blocked. Defaults to False (entry allowed)
        when no baseline has been set."""
        if self._today_baseline_equity is None or self._today_baseline_equity <= 0:
            return False
        drawdown = (current_equity - self._today_baseline_equity) / self._today_baseline_equity
        return drawdown <= -abs(self.daily_kill_threshold)
