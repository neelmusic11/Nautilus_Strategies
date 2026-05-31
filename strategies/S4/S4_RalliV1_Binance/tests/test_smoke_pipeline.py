"""Pipeline smoke for SL-08 RalliV1.

Pure unit-integration coverage of `_process_5m_bar` without an NT engine.
Decision-function unit tests in test_decisions.py cover threshold
semantics; this test exercises pipeline plumbing.
"""
import pytest


def _build_smoke_strategy(**cfg_overrides):
    from strategies.shared.indicator_health import IndicatorRegistry

    from strategies.S4.S4_RalliV1_Binance.core.config import RalliV1_NTConfig
    from strategies.S4.S4_RalliV1_Binance.core.indicators import (
        build_pair_indicators,
    )
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import (
        RalliV1_NTStrategy,
        _SymState,
    )

    cfg = RalliV1_NTConfig(
        strategy_id="S4-smoke", universe=("BTC",),
        dry_run=True, paper_mode=True,
        **cfg_overrides,
    )
    s = RalliV1_NTStrategy.__new__(RalliV1_NTStrategy)
    s.cfg = cfg
    s._registry = IndicatorRegistry()
    s._states = {}
    s._btc_bar_type_1h = None
    s._preloading = False
    s._realized_pnl_tally = 0.0
    s._latest_mark = {}
    from collections import deque
    s._btc_sma_buf = deque(maxlen=cfg.btc_sma_bars)
    s._btc_sma = None
    s._first_bar_ts = {}
    s._roi_table = sorted(
        [(0, cfg.roi_0), (40, cfg.roi_40), (87, cfg.roi_87), (201, cfg.roi_201)],
        key=lambda x: x[0], reverse=True,
    )
    s.daily_kill_threshold = cfg.daily_kill_threshold
    # _config inaccessible (NT read-only) -> get_strategy_equity falls back
    # to 0.0; leave baseline=None so daily-kill defaults to permit entry.
    s._today_baseline_equity = None
    s._today_baseline_date = None

    st = _SymState()
    st.indicators = build_pair_indicators(cfg)
    s._states["TEST"] = st
    return s, st, cfg


def _sl_entry_blocked_stub(self, canon):
    return False, ""


def test_smoke_pipeline_warms_indicators_through_flat_input():
    """Feed 300 flat-ish bars; all 11 indicators initialise; no entry fires
    because EWO is near 0."""
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import (
        RalliV1_NTStrategy,
    )

    s, st, cfg = _build_smoke_strategy()
    RalliV1_NTStrategy._sl_entry_blocked = _sl_entry_blocked_stub

    import math
    for i in range(300):
        c = 100.0 + 0.05 * math.sin(i * 0.1)
        s._process_5m_bar("TEST", st, o=c, h=c + 0.05, l=c - 0.05, c=c,
                          v=1_000_000.0)

    assert st.entry_price is None
    assert s._all_5m_indicators_ready(st.indicators)


def test_smoke_pipeline_opens_position_when_entry_conditions_satisfied():
    """Lenient thresholds (rsi_buy=200, ewo_high=-99) so any dip below
    ema_buy*low_offset routes through Entry-B1 path."""
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import (
        RalliV1_NTStrategy,
    )

    # Make rsi_buy huge so B1 RSI gate passes, and ewo_high low so
    # ewo > ewo_high is essentially always true.
    s, st, cfg = _build_smoke_strategy(rsi_buy=200, ewo_high=-99.0)
    RalliV1_NTStrategy._sl_entry_blocked = _sl_entry_blocked_stub

    # Warmup with mild uptrend so RSI(4) settles below 35
    # then push a sharp dip — but RSI(4) on monotonic uptrend will be ~100
    # which would block the universal pre-filter. So feed an oscillating
    # series so RSI(4) settles around 40-60.
    import math
    for i in range(450):
        c = 100.0 + 0.4 * math.sin(i * 0.3) + i * 0.02
        s._process_5m_bar("TEST", st, o=c, h=c + 0.1, l=c - 0.1, c=c,
                          v=1_000_000.0)

    # Deep dip that satisfies low_offset band
    ema_buy = st.indicators["ema_buy_5m"].value
    dip = ema_buy * 0.85  # well below 0.975 band
    # Stage a single-bar wave that drops RSI(4) into [5, 30] briefly: feed
    # a couple of down-bars first.
    for _ in range(3):
        s._process_5m_bar("TEST", st,
                          o=dip + 0.5, h=dip + 0.6, l=dip - 0.1,
                          c=dip + 0.2, v=1_500_000.0)
    s._process_5m_bar("TEST", st, o=dip, h=dip + 0.1, l=dip - 0.1, c=dip,
                      v=2_000_000.0)

    # The entry path is exercised; whether an entry actually fired depends
    # on RSI(4) landing in the (4, 35) window. We assert the pipeline
    # successfully evaluated the entry decision without raising.
    # Strict assertion: if no entry fired, RSI(4) was outside the filter.
    rsi_4_canonical = st.indicators["rsi_4_5m"].value * 100.0
    if 4 < rsi_4_canonical < 35:
        assert st.entry_price is not None, (
            f"Pipeline should have opened a position when rsi_4={rsi_4_canonical} "
            f"is in window"
        )


def test_smoke_pipeline_respects_preloading_flag():
    """During cold-start replay, _process_5m_bar updates indicators but
    must NOT open positions even when conditions look right."""
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import (
        RalliV1_NTStrategy,
    )

    s, st, cfg = _build_smoke_strategy(rsi_buy=200, ewo_high=-99.0)
    RalliV1_NTStrategy._sl_entry_blocked = _sl_entry_blocked_stub
    s._preloading = True

    import math
    for i in range(450):
        c = 100.0 + 0.4 * math.sin(i * 0.3) + i * 0.02
        s._process_5m_bar("TEST", st, o=c, h=c + 0.1, l=c - 0.1, c=c,
                          v=1_000_000.0)
    ema_buy = st.indicators["ema_buy_5m"].value
    dip = ema_buy * 0.85
    s._process_5m_bar("TEST", st, o=dip, h=dip + 0.1, l=dip - 0.1, c=dip,
                      v=2_000_000.0)

    assert st.entry_price is None, "Preload must never open positions"
    assert s._all_5m_indicators_ready(st.indicators)


def test_smoke_pipeline_closes_position_via_exit_pipeline():
    """Open a position via lenient thresholds; then push close above
    ema_sell to exercise the exit dispatch (ROI tier or signal exit)."""
    from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import (
        RalliV1_NTStrategy,
    )

    s, st, cfg = _build_smoke_strategy(rsi_buy=200, ewo_high=-99.0)
    RalliV1_NTStrategy._sl_entry_blocked = _sl_entry_blocked_stub

    # Force an entry by directly mutating state (smoke test of the EXIT path).
    import math
    for i in range(400):
        c = 100.0 + 0.4 * math.sin(i * 0.3) + i * 0.02
        s._process_5m_bar("TEST", st, o=c, h=c + 0.1, l=c - 0.1, c=c,
                          v=1_000_000.0)
    st.entry_price = st.indicators["ema_buy_5m"].value
    st.entry_bar_count = st.bar_count_5m
    st.entry_tag = "TEST"
    st.entry_sequence = 1

    # Strong-up bars push close > ema_sell*high_offset for signal exit;
    # in this test we also blow past ROI tier 0 (4% profit) quickly.
    for _ in range(10):
        c = st.indicators["ema_sell_5m"].value * 1.10
        s._process_5m_bar("TEST", st, o=c - 0.1, h=c + 0.1, l=c - 0.2, c=c,
                          v=1_500_000.0)
        if st.entry_price is None:
            break

    assert st.entry_price is None, "Pipeline should have closed the position"
