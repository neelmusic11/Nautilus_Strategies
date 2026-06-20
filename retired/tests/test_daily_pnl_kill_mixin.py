"""Tests for strategies.shared.daily_pnl_kill_mixin."""
from datetime import datetime, timedelta, timezone


def _make_strategy(threshold=0.08):
    """Build a minimal Strategy stand-in carrying the mixin."""
    from strategies.shared.daily_pnl_kill_mixin import DailyPnLKillMixin

    class _Strat(DailyPnLKillMixin):
        daily_kill_threshold = threshold

    return _Strat()


def test_baseline_reset_records_starting_equity_and_date():
    s = _make_strategy()
    now = datetime(2026, 5, 14, 12, 0, 0, tzinfo=timezone.utc)
    s._daily_pnl_kill_reset_baseline(starting_equity=1000.0, now_utc=now)
    assert s._today_baseline_equity == 1000.0
    assert s._today_baseline_date == "2026-05-14"


def test_blocks_entry_when_drawdown_exceeds_threshold():
    s = _make_strategy(threshold=0.08)
    s._daily_pnl_kill_reset_baseline(
        starting_equity=1000.0,
        now_utc=datetime(2026, 5, 14, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert s._daily_pnl_kill_blocks_entry(current_equity=950.0) is False  # -5%
    assert s._daily_pnl_kill_blocks_entry(current_equity=920.0) is True   # -8.0% exactly
    assert s._daily_pnl_kill_blocks_entry(current_equity=915.0) is True   # -8.5%
    assert s._daily_pnl_kill_blocks_entry(current_equity=1050.0) is False # +5%, never blocked


def test_check_reset_rolls_baseline_at_midnight_utc():
    """Crossing 00:00 UTC resets the baseline using the current equity."""
    s = _make_strategy()
    s._daily_pnl_kill_reset_baseline(
        starting_equity=1000.0,
        now_utc=datetime(2026, 5, 14, 23, 55, 0, tzinfo=timezone.utc),
    )
    # Before midnight: -10% blocks entry.
    assert s._daily_pnl_kill_blocks_entry(current_equity=900.0) is True

    # Cross midnight with current_equity=900: baseline becomes 900 on the next day.
    rolled = s._daily_pnl_kill_check_reset(
        now_utc=datetime(2026, 5, 15, 0, 0, 1, tzinfo=timezone.utc),
        current_equity=900.0,
    )
    assert rolled is True
    assert s._today_baseline_equity == 900.0
    assert s._today_baseline_date == "2026-05-15"

    # On day 2, 880 is only -2.2% from new baseline -> not blocked.
    assert s._daily_pnl_kill_blocks_entry(current_equity=880.0) is False


def test_check_reset_returns_false_within_same_day():
    s = _make_strategy()
    base_ts = datetime(2026, 5, 14, 8, 0, 0, tzinfo=timezone.utc)
    s._daily_pnl_kill_reset_baseline(starting_equity=1000.0, now_utc=base_ts)
    later = base_ts + timedelta(hours=4)
    assert s._daily_pnl_kill_check_reset(now_utc=later, current_equity=950.0) is False
    # Baseline untouched
    assert s._today_baseline_equity == 1000.0


def test_check_reset_without_baseline_yet_returns_false_until_init():
    """Defensive: blocking returns False (allows entry) when no baseline set.
    The strategy is responsible for calling reset_baseline at on_start."""
    s = _make_strategy()
    assert s._daily_pnl_kill_blocks_entry(current_equity=500.0) is False


def test_threshold_is_taken_as_absolute_magnitude():
    """Tolerate either signed (-0.08) or unsigned (0.08) threshold config."""
    s = _make_strategy(threshold=-0.08)   # negative form
    s._daily_pnl_kill_reset_baseline(
        starting_equity=1000.0,
        now_utc=datetime(2026, 5, 14, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert s._daily_pnl_kill_blocks_entry(current_equity=910.0) is True
    assert s._daily_pnl_kill_blocks_entry(current_equity=950.0) is False
