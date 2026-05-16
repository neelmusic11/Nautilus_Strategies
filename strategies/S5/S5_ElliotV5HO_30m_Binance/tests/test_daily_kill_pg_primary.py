"""Phase 3a PG-8 — verify SL-11 daily-kill switches from the strategy-
local ``_realized_pnl_tally`` accumulator to the PG-primary
``daily_kill.get_strategy_realized_pnl_today`` helper shipped in Phase
1.3 (commit ``e9625ae``).

Per SLBT plan §5.1 PG-8 (SL-11 inherits via §5.2). STRATEGY_DEVELOPMENT_
GUIDE.md §6 canonical pattern:

    today_pnl = get_strategy_realized_pnl_today(self)
    current_equity = self.cfg.initial_equity + today_pnl
    return self._daily_pnl_kill_blocks_entry(current_equity=current_equity)

Why this matters:
  * **Durable across restarts** — a container OOM at 11:00 UTC will not
    reset today's realized losses.
  * **Bridge-healed PnL included** — ``reconciled_closed`` rows captured
    by the canonical IN (...) filter at daily_kill.py:91 — would
    otherwise be silently undercounted.
  * **Graceful PG degradation** — auto-fall-back to cache during PG
    outages, with operator-visible warning.

Heartbeat reporting continues to use ``get_strategy_equity`` (futures_
risk.py:353) — that path degrades to ``initial + unrealized_open`` when
``_realized_pnl_tally`` is absent, which is acceptable telemetry for
the dashboard's running-equity column. The DURABILITY-critical path is
the daily-kill threshold, and that's what PG-8 makes PG-primary.

Test pattern matches test_on_start_pg6_boot.py: __new__ bypass for the
strategy stub + monkeypatch of the L2 helper to record calls.
"""
from __future__ import annotations

import pytest

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    ElliotV5HO_30m_NTConfig,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
    ElliotV5HO_30m_NTStrategy,
)


def _build_strategy_stub(**cfg_overrides):
    cfg_overrides.setdefault("initial_equity", 1_000.0)
    cfg = ElliotV5HO_30m_NTConfig(
        strategy_id="S5-pg8-test",
        universe=("BTC",),
        **cfg_overrides,
    )
    s = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    s.cfg = cfg
    return s


# ---------------------------------------------------------------------------
# _daily_kill_equity — SL-11 helper that wraps the §6 canonical pattern
# ---------------------------------------------------------------------------

def test_daily_kill_equity_returns_initial_plus_pg_realized_pnl(monkeypatch):
    """Per STRATEGY_DEVELOPMENT_GUIDE.md §6 canonical pattern:
    current_equity = cfg.initial_equity + get_strategy_realized_pnl_today(self).
    """
    from strategies.S5.S5_ElliotV5HO_30m_Binance import ElliotV5HO_30m_NT as mod

    captured: dict = {}

    def fake_today_pnl(strategy, pg=None, **kw):
        captured["strategy"] = strategy
        captured["pg"] = pg
        return -42.0   # arbitrary realized loss

    monkeypatch.setattr(mod, "get_strategy_realized_pnl_today", fake_today_pnl)

    s = _build_strategy_stub(initial_equity=1_000.0)
    s._pg = object()   # sentinel — PG helper should receive this

    equity = s._daily_kill_equity()

    assert equity == 1_000.0 + -42.0, (
        f"_daily_kill_equity must compute initial_equity + today_pnl; "
        f"got {equity} (initial=1000.0, today_pnl=-42.0, expected=958.0)"
    )
    assert captured["strategy"] is s, "Helper must be invoked on the strategy"


def test_daily_kill_equity_passes_strategy_pg_handle(monkeypatch):
    """The PG helper must receive ``self._pg`` (PgTradeWriter set by
    init_nui_and_pg) so the primary path queries the same DB the bridge
    writes to. Without this, the fallback would always run."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance import ElliotV5HO_30m_NT as mod

    received_pg = {}

    def fake_today_pnl(strategy, pg=None, **kw):
        received_pg["value"] = pg
        return 0.0

    monkeypatch.setattr(mod, "get_strategy_realized_pnl_today", fake_today_pnl)

    s = _build_strategy_stub()
    pg_sentinel = object()
    s._pg = pg_sentinel

    s._daily_kill_equity()

    assert received_pg["value"] is pg_sentinel, (
        "_daily_kill_equity must forward self._pg to the helper so the "
        "primary path queries the same PG instance the bridge writes to"
    )


def test_daily_kill_equity_works_when_pg_not_yet_set(monkeypatch):
    """If on_start hasn't run yet (or sdk.* unavailable in tests),
    self._pg may be unset. The helper accepts ``pg=None`` and falls back
    to cache (per Phase 1.3 design); ``_daily_kill_equity`` must NOT
    AttributeError in that path."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance import ElliotV5HO_30m_NT as mod

    monkeypatch.setattr(
        mod, "get_strategy_realized_pnl_today",
        lambda strategy, pg=None, **kw: 0.0,
    )

    s = _build_strategy_stub()
    # Deliberately don't set s._pg.

    # Must not raise.
    equity = s._daily_kill_equity()
    assert equity == 1_000.0   # initial + 0 realized


# ---------------------------------------------------------------------------
# _realized_pnl_tally removal: verify SL-11 no longer maintains a
# strategy-local realized accumulator. get_strategy_equity will degrade
# to ``initial + unrealized_open`` via the existing 0.0 fallback at
# futures_risk.py:394 — acceptable for heartbeat telemetry per PG-8 design.
# ---------------------------------------------------------------------------

def test_realized_pnl_tally_not_set_in_init():
    """SL-11's __init__ must no longer initialize _realized_pnl_tally.
    futures_risk.get_strategy_equity falls back to 0.0 via getattr at
    futures_risk.py:394, so heartbeat equity degrades gracefully —
    durability of the daily-kill threshold is handled by the PG helper."""
    import inspect

    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )
    init_src = inspect.getsource(ElliotV5HO_30m_NTStrategy.__init__)
    assert "_realized_pnl_tally" not in init_src, (
        "PG-8: SL-11.__init__ must NOT initialize _realized_pnl_tally — "
        "the durability-critical realized-PnL value comes from the PG "
        "primary helper. Found leftover reference in __init__ source."
    )


def test_realized_pnl_tally_not_incremented_in_close_position():
    """_close_position must no longer maintain the local accumulator.
    The PG primary path is the single source of truth for today's
    realized PnL after PG-8."""
    import inspect

    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )
    close_src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
    assert "_realized_pnl_tally" not in close_src, (
        "PG-8: SL-11._close_position must NOT increment _realized_pnl_tally — "
        "the realized-PnL accumulator was removed (PG primary is the "
        "single source of truth). Found leftover reference."
    )


# ---------------------------------------------------------------------------
# Daily-kill check sites use _daily_kill_equity (NOT get_strategy_equity)
# ---------------------------------------------------------------------------

def test_process_30m_bar_uses_daily_kill_equity_for_pg_primary_check():
    """The daily-kill threshold check at the entry path must invoke
    ``_daily_kill_equity()`` (PG-primary) rather than ``get_strategy_equity``
    (mark-to-market including unrealized). PG-primary is durable across
    container restarts; the heartbeat retains get_strategy_equity for
    telemetry but the threshold gate must NOT depend on volatile state."""
    import inspect

    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )
    proc_src = inspect.getsource(ElliotV5HO_30m_NTStrategy._process_30m_bar)
    # The daily-kill block must use _daily_kill_equity, not get_strategy_equity.
    assert "_daily_pnl_kill_blocks_entry(self._daily_kill_equity()" in proc_src, (
        "PG-8: _process_30m_bar's daily-kill block must invoke "
        "_daily_pnl_kill_blocks_entry(self._daily_kill_equity()) per "
        "STRATEGY_DEVELOPMENT_GUIDE.md §6 canonical pattern. The pre-PG-8 "
        "code used get_strategy_equity(self) which includes unrealized "
        "PnL and is volatile."
    )


def test_on_bar_uses_daily_kill_equity_for_daily_reset():
    """The 00:00 UTC daily-baseline reset (on_bar -> _daily_pnl_kill_check_reset)
    must also use _daily_kill_equity so the baseline + the check use the
    same equity definition. Mixing get_strategy_equity (baseline) and
    _daily_kill_equity (check) would skew the computed drawdown by the
    unrealized PnL delta across midnight."""
    import inspect

    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )
    on_bar_src = inspect.getsource(ElliotV5HO_30m_NTStrategy.on_bar)
    assert "self._daily_kill_equity()" in on_bar_src, (
        "PG-8: on_bar must pass self._daily_kill_equity() to "
        "_daily_pnl_kill_check_reset so the daily-baseline reset uses "
        "the SAME equity definition as the threshold check. The pre-PG-8 "
        "code used get_strategy_equity(self)."
    )
