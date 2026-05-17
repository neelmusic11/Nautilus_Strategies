"""Phase 3c — SL-08 PG-8: PG-primary daily-kill equity.

Mirrors strategies/S5/.../tests/test_daily_kill_pg_primary.py with
SL-08 class names. Uses monkeypatch.setattr on the strategy module (not
the source module) so the local binding is patched correctly.

Per SLBT plan §5.1 PG-8 + STRATEGY_DEVELOPMENT_GUIDE.md §6.
"""
from __future__ import annotations

import inspect

import pytest

from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy


def _build_stub(**kw):
    kw.setdefault("initial_equity", 10_000.0)
    cfg = RalliV1_NTConfig(strategy_id="S4-pg8-test", **kw)
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = cfg
    return s


# ---------------------------------------------------------------------------
# _daily_kill_equity — functional
# ---------------------------------------------------------------------------

def test_daily_kill_equity_adds_realized_pnl_to_initial_equity(monkeypatch):
    """_daily_kill_equity() = initial_equity + today_realized_pnl."""
    import strategies.S4.S4_RalliV1_Binance.RalliV1_NT as mod

    def fake_pnl(strategy, pg=None, **kw):
        return 500.0

    monkeypatch.setattr(mod, "get_strategy_realized_pnl_today", fake_pnl)
    s = _build_stub(initial_equity=10_000.0)
    s._pg = object()
    result = s._daily_kill_equity()
    assert result == pytest.approx(10_500.0)


def test_daily_kill_equity_falls_back_to_initial_on_error(monkeypatch):
    """On exception from get_strategy_realized_pnl_today, return initial_equity."""
    import strategies.S4.S4_RalliV1_Binance.RalliV1_NT as mod

    def fake_pnl_raises(strategy, pg=None, **kw):
        raise RuntimeError("PG unavailable")

    monkeypatch.setattr(mod, "get_strategy_realized_pnl_today", fake_pnl_raises)
    s = _build_stub(initial_equity=10_000.0)
    s._pg = None
    result = s._daily_kill_equity()
    assert result == pytest.approx(10_000.0)


# ---------------------------------------------------------------------------
# __init__ must NOT create _realized_pnl_tally
# ---------------------------------------------------------------------------

def test_init_source_does_not_set_realized_pnl_tally():
    """_realized_pnl_tally was the volatile shadow accumulator replaced by
    PG-primary get_strategy_realized_pnl_today. It must not exist in
    __init__ after PG-8 lands."""
    src = inspect.getsource(RalliV1_NTStrategy.__init__)
    assert "_realized_pnl_tally" not in src, (
        "PG-8: _realized_pnl_tally removed from __init__. "
        "Use _daily_kill_equity() for PG-primary realized PnL."
    )


# ---------------------------------------------------------------------------
# _close_position must NOT update _realized_pnl_tally
# ---------------------------------------------------------------------------

def test_close_position_source_does_not_update_realized_pnl_tally():
    """_close_position must not accumulate _realized_pnl_tally — that
    accumulator was volatile and lost on container restart. PG-primary
    query is the durable source."""
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    assert "_realized_pnl_tally" not in src, (
        "PG-8: _close_position must not update _realized_pnl_tally."
    )


# ---------------------------------------------------------------------------
# on_bar and _process_5m_bar must use _daily_kill_equity()
# ---------------------------------------------------------------------------

def test_on_bar_source_uses_daily_kill_equity_for_kill_check():
    """on_bar must pass self._daily_kill_equity() to _daily_pnl_kill_check_reset
    so the daily-kill baseline uses PG-primary realized PnL."""
    src = inspect.getsource(RalliV1_NTStrategy.on_bar)
    assert "_daily_kill_equity" in src, (
        "PG-8: on_bar must call self._daily_kill_equity() when passing "
        "current_equity to _daily_pnl_kill_check_reset."
    )


def test_process_5m_bar_source_uses_daily_kill_equity_for_entry_block():
    """_process_5m_bar entry-block check must use self._daily_kill_equity()
    so it reads PG-primary realized PnL rather than get_strategy_equity."""
    src = inspect.getsource(RalliV1_NTStrategy._process_5m_bar)
    assert "_daily_kill_equity" in src, (
        "PG-8: _process_5m_bar must call self._daily_kill_equity() when "
        "checking _daily_pnl_kill_blocks_entry."
    )
