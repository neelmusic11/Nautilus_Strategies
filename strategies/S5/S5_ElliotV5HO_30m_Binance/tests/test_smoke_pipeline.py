"""Smoke pipeline test for SL-11 ElliotV5HO_30m.

Exercises _process_30m_bar end-to-end with synthetic OHLCV bars and a
manually-assembled _SymState (bypassing NT engine init). Verifies the
strategy's orchestration glue dispatches entry/exit decisions correctly.

NOT a substitute for T12's full 30-day dry_run replay against SLBT W9
(±5% trade count) — that runs in the operator's docker-compose environment
with master_data.sqlite. See STRATEGY.md §8 Gate 3 checklist.
"""
import logging
from collections import deque

import pytest


def _build_smoke_strategy(**cfg_overrides):
    """Construct a runnable strategy instance WITHOUT going through
    NT Strategy.__init__ (which requires an NT engine context). Builds just
    enough state for _process_30m_bar to work. cfg_overrides allows tests to
    relax thresholds for pipeline-plumbing-only checks."""
    from strategies.shared.indicator_health import IndicatorRegistry

    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
        ElliotV5HO_30m_NTConfig,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.core.indicators import (
        build_btc_indicators,
        build_pair_indicators,
    )
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
        _SymState,
    )

    cfg = ElliotV5HO_30m_NTConfig(
        strategy_id="S5-smoke", universe=("BTC",),
        dry_run=True, paper_mode=True,
        **cfg_overrides,
    )
    s = ElliotV5HO_30m_NTStrategy.__new__(ElliotV5HO_30m_NTStrategy)
    s.cfg = cfg
    # NT Strategy's `self.config` is a read-only Cython property; in __new__
    # bypass it stays unset and get_strategy_equity falls back to 0.0. To
    # keep the daily-kill check from blocking every entry in tests, leave
    # baseline=None so the mixin's defensive default returns False (allow).
    # Daily-kill behaviour is tested directly in test_daily_pnl_kill_mixin.py.
    s._registry = IndicatorRegistry()
    s._states = {}
    s._btc_inds = build_btc_indicators(cfg)
    s._btc_bar_type_1h = None
    s._preloading = False
    s._realized_pnl_tally = 0.0
    s._latest_mark = {}
    s.daily_kill_threshold = cfg.daily_kill_threshold
    s._today_baseline_equity = None
    s._today_baseline_date = None
    s._roi_table = sorted(
        [(0, cfg.roi_0), (40, cfg.roi_40), (87, cfg.roi_87), (201, cfg.roi_201)],
        key=lambda x: x[0], reverse=True,
    )

    # Build a single-pair state with full indicator stack
    st = _SymState()
    st.indicators = build_pair_indicators(cfg)
    s._states["TEST"] = st
    return s, st, cfg


def _sl_entry_blocked_stub(self, canon):
    """Override SLGateMixin._sl_entry_blocked for the smoke (all gates off)."""
    return False, ""


def test_smoke_pipeline_warms_indicators_and_blocks_entries_on_flat_input():
    """400 flat-ish bars: indicators warm, but EWO ~ 0 -> neither Entry 1
    (needs EWO > 3.34) nor Entry 2 (needs EWO < -17.457) fires."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )

    s, st, cfg = _build_smoke_strategy()
    # Patch _sl_entry_blocked so it doesn't depend on funding-rate setup
    ElliotV5HO_30m_NTStrategy._sl_entry_blocked = _sl_entry_blocked_stub

    # Warm BTC informative EMAs first so Entry-2 macro check has values
    for _ in range(250):
        s._btc_inds["ema_50_1h_btc"].update_raw(50000.0)
        s._btc_inds["ema_200_1h_btc"].update_raw(50000.0)
    # Warm pair informative EMAs
    for _ in range(250):
        st.indicators["ema_50_1h"].update_raw(100.0)
        st.indicators["ema_200_1h"].update_raw(100.0)

    # Feed 400 30m bars with mild noise around 100
    import math
    for i in range(400):
        c = 100.0 + 0.05 * math.sin(i * 0.1)
        s._process_30m_bar("TEST", st, o=c, h=c + 0.1, l=c - 0.1,
                           c=c, v=1_000_000.0)

    assert s._states["TEST"].entry_price is None
    # All required 30m indicators must be initialised
    assert s._all_30m_indicators_ready(st.indicators) is True


def test_smoke_pipeline_opens_position_when_entry_1_conditions_satisfied():
    """Pipeline-plumbing test: verify the strategy ROUTES correctly when
    Entry-1 conditions are satisfied. Uses lenient thresholds (rsi_buy=200,
    ewo_high=-1.0) so the synthetic scenario can satisfy them without
    needing the full SLBT signal profile. The decision-function unit tests
    cover the threshold semantics; this just proves on_bar plumbs correctly.
    """
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )

    s, st, cfg = _build_smoke_strategy(rsi_buy=200, ewo_high=-1.0)
    ElliotV5HO_30m_NTStrategy._sl_entry_blocked = _sl_entry_blocked_stub

    for i in range(250):
        st.indicators["ema_50_1h"].update_raw(100.0)
        st.indicators["ema_200_1h"].update_raw(100.0)
        s._btc_inds["ema_50_1h_btc"].update_raw(50000.0)
        s._btc_inds["ema_200_1h_btc"].update_raw(50000.0)

    # Warmup with mild uptrend; lenient thresholds mean Entry-1 will fire
    # as soon as close < ema_buy * dyn_offset_val with EWO > -1.
    for i in range(450):
        c = 100.0 + i * 0.05
        s._process_30m_bar("TEST", st, o=c, h=c + 0.1, l=c - 0.1,
                           c=c, v=1_000_000.0)

    # Dip to 96% of ema_buy
    ema_buy = st.indicators["ema_buy_30m"].value
    # Deep dip: bumps below the worst-case dyn_offset floor of 0.90 even
    # when the dip bar's ATR spike clamps vol_ratio to its 2.0 ceiling.
    dip = ema_buy * 0.85
    s._process_30m_bar("TEST", st, o=dip, h=dip + 0.1, l=dip - 0.1,
                       c=dip, v=2_000_000.0)

    assert st.entry_price is not None, "Pipeline should have opened a position"
    assert st.entry_bar_count > 0
    assert st.peak_price == st.entry_price


def test_smoke_pipeline_closes_position_via_exit_pipeline():
    """Open a position (lenient entry config) then push close above
    ema_sell * high_offset to exercise the exit dispatch path."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )

    s, st, cfg = _build_smoke_strategy(rsi_buy=200, ewo_high=-1.0)
    ElliotV5HO_30m_NTStrategy._sl_entry_blocked = _sl_entry_blocked_stub

    for i in range(250):
        st.indicators["ema_50_1h"].update_raw(100.0)
        st.indicators["ema_200_1h"].update_raw(100.0)
        s._btc_inds["ema_50_1h_btc"].update_raw(50000.0)
        s._btc_inds["ema_200_1h_btc"].update_raw(50000.0)
    for i in range(450):
        c = 100.0 + i * 0.05
        s._process_30m_bar("TEST", st, o=c, h=c + 0.1, l=c - 0.1,
                           c=c, v=1_000_000.0)

    ema_buy = st.indicators["ema_buy_30m"].value
    # Deep dip: bumps below the worst-case dyn_offset floor of 0.90 even
    # when the dip bar's ATR spike clamps vol_ratio to its 2.0 ceiling.
    dip = ema_buy * 0.85
    s._process_30m_bar("TEST", st, o=dip, h=dip + 0.1, l=dip - 0.1,
                       c=dip, v=2_000_000.0)
    assert st.entry_price is not None

    # Strong-up bars push close > ema_sell * 1.011 -> signal exit (or ROI
    # at the bar-0 tier if profit exceeds 21.5%).
    for _ in range(10):
        ema_sell = st.indicators["ema_sell_30m"].value
        c = ema_sell * 1.25     # well above the 1.011 band
        s._process_30m_bar("TEST", st, o=c - 0.1, h=c + 0.1, l=c - 0.2,
                           c=c, v=1_500_000.0)
        if st.entry_price is None:
            break

    assert st.entry_price is None, "Pipeline should have closed the position"


def test_smoke_pipeline_respects_preloading_flag():
    """During cold-start replay, _process_30m_bar must update indicator state
    but NOT enter/exit positions."""
    from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
        ElliotV5HO_30m_NTStrategy,
    )

    s, st, cfg = _build_smoke_strategy()
    ElliotV5HO_30m_NTStrategy._sl_entry_blocked = _sl_entry_blocked_stub
    s._preloading = True

    # Warm informative EMAs
    for _ in range(250):
        st.indicators["ema_50_1h"].update_raw(100.0)
        st.indicators["ema_200_1h"].update_raw(100.0)
        s._btc_inds["ema_50_1h_btc"].update_raw(50000.0)
        s._btc_inds["ema_200_1h_btc"].update_raw(50000.0)

    # Feed a strong uptrend then a dip — should NOT open a position in preload.
    for i in range(450):
        c = 100.0 + i * 0.05
        s._process_30m_bar("TEST", st, o=c, h=c + 0.1, l=c - 0.1,
                           c=c, v=1_000_000.0)
    ema_buy = st.indicators["ema_buy_30m"].value
    # Deep dip: bumps below the worst-case dyn_offset floor of 0.90 even
    # when the dip bar's ATR spike clamps vol_ratio to its 2.0 ceiling.
    dip = ema_buy * 0.85
    s._process_30m_bar("TEST", st, o=dip, h=dip + 0.1, l=dip - 0.1,
                       c=dip, v=2_000_000.0)

    assert st.entry_price is None, "Preload must not open positions"
    # Indicators still warmed up
    assert s._all_30m_indicators_ready(st.indicators) is True
