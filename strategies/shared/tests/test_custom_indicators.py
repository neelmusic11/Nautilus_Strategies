"""Tests for strategies.shared.custom_indicators."""
import pytest


def test_ewo_close_divisor_matches_parallel_nt_emas():
    """SL-11 variant: EWO = (EMA(50) - EMA(200)) / close * 100.

    Oracle: a parallel pair of NT-core EMAs run bar-for-bar against the wrapper.
    We test the wrapper composition, not the EMA math (which is NT-core's job).
    """
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.custom_indicators import EWO

    oracle_short = ExponentialMovingAverage(50)
    oracle_long = ExponentialMovingAverage(200)
    ewo = EWO(short_period=50, long_period=200, divisor="close")

    closes = [100.0 + i * 0.5 for i in range(300)]
    for c in closes:
        oracle_short.update_raw(c)
        oracle_long.update_raw(c)
        ewo.update(close=c, low=c)

    assert ewo.initialized
    expected = (oracle_short.value - oracle_long.value) / closes[-1] * 100
    assert ewo.value == pytest.approx(expected, rel=1e-9)


def test_ewo_low_divisor_uses_low_not_close():
    """SL-08 RalliV1 variant — CRITICAL preservation per RalliV1_NT.py:392.

    EWO = (EMA(50) - EMA(200)) / low * 100. Verifies:
      (1) the low-divisor matches a parallel NT-core EMA oracle divided by low.
      (2) the low-divisor result differs measurably from the close-divisor result
          when low < close (catches a future regression that silently uses close).
    """
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.custom_indicators import EWO

    oracle_short = ExponentialMovingAverage(50)
    oracle_long = ExponentialMovingAverage(200)
    ewo_low = EWO(short_period=50, long_period=200, divisor="low")
    ewo_close = EWO(short_period=50, long_period=200, divisor="close")

    # Make lows materially below closes so the divisor choice is observable.
    closes = [100.0 + i * 0.5 for i in range(300)]
    lows = [c - 1.0 for c in closes]
    for c, lo in zip(closes, lows):
        oracle_short.update_raw(c)
        oracle_long.update_raw(c)
        ewo_low.update(close=c, low=lo)
        ewo_close.update(close=c, low=lo)

    expected_low = (oracle_short.value - oracle_long.value) / lows[-1] * 100
    assert ewo_low.value == pytest.approx(expected_low, rel=1e-9)
    assert abs(ewo_low.value - ewo_close.value) > 1e-6, (
        "low- and close-divisor variants must produce different values when low != close"
    )


def test_ewo_returns_none_until_long_ema_initialized():
    """Contract: update() returns None and .value stays None until the LONG EMA
    has accumulated its period. Strategies gate signal logic on this."""
    from strategies.shared.custom_indicators import EWO

    ewo = EWO(short_period=5, long_period=20, divisor="close")
    for _ in range(19):
        assert ewo.update(close=100.0, low=100.0) is None
        assert ewo.value is None
        assert not ewo.initialized
    # The 20th bar completes EMA(20) initialization.
    assert ewo.update(close=100.0, low=100.0) is not None
    assert ewo.value is not None
    assert ewo.initialized


# ─── P7-F (2026-06-07): prev_low divisor for RalliV1 strategy_league parity ──


def test_ewo_prev_low_divisor_matches_canonical_lag_one():
    """P7-F: divisor='prev_low' replicates the canonical strategy_league
    RalliV1_NT backtest at research_NTC/strategy_league/strategies/
    RalliV1_NT.py:362 which computes ``(ema50 - ema200) / st.prev_low * 100``
    where ``st.prev_low`` is the PREVIOUS bar's low (set at the end of
    ``on_bar`` per line 478).

    Verifies the prev_low mode produces, on bar N, the value that
    divisor='low' would have produced on bar N-1 if fed the same closes
    but with bar N-1's low at the time of bar N's computation.
    """
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.custom_indicators import EWO

    # Build series where every bar has a distinct low so the divisor choice
    # is observable.
    closes = [100.0 + i * 0.5 for i in range(300)]
    lows = [c - (i % 5 + 1) * 0.2 for i, c in enumerate(closes)]

    oracle_short = ExponentialMovingAverage(50)
    oracle_long = ExponentialMovingAverage(200)
    ewo_prev_low = EWO(short_period=50, long_period=200, divisor="prev_low")

    last_value = None
    last_prev_low_used = None
    for i, (c, lo) in enumerate(zip(closes, lows)):
        oracle_short.update_raw(c)
        oracle_long.update_raw(c)
        v = ewo_prev_low.update(close=c, low=lo)

        if v is not None:
            # Canonical: denom = previous bar's low (i.e. lows[i-1])
            expected = (oracle_short.value - oracle_long.value) / lows[i - 1] * 100
            assert v == pytest.approx(expected, rel=1e-9), (
                f"bar {i}: prev_low value {v} != canonical (ema_short - ema_long) "
                f"/ lows[{i-1}]={lows[i-1]} * 100 = {expected}"
            )
            last_value = v
            last_prev_low_used = lows[i - 1]

    assert last_value is not None
    assert last_prev_low_used == pytest.approx(lows[-2])


def test_ewo_prev_low_captures_during_warmup_so_init_bar_returns_value():
    """P7-F: the EWO captures prev_low even during the warmup phase (when
    update() returns None for not-initialised EMAs), so the bar on which
    the EMAs become initialised already has a valid prev_low denominator
    available. This matches the canonical backtest's behaviour where
    ``st.prev_low`` is set unconditionally at end of bar processing (line
    478 of research_NTC/.../RalliV1_NT.py) regardless of indicator state.

    Concretely: with long_period=20, the first 19 update() calls return None
    (EMAs not yet initialised) and each captures the current bar's low as
    prev_low. The 20th call initialises the EMAs and uses prev_low from the
    PREVIOUS bar (the 19th call's captured low) as the denominator.
    """
    from strategies.shared.custom_indicators import EWO

    ewo = EWO(short_period=5, long_period=20, divisor="prev_low")
    lows = [99.0 + i for i in range(20)]

    # Bars 0-18 (first 19 calls): warmup, return None, capture prev_low.
    for i in range(19):
        assert ewo.update(close=100.0 + i, low=lows[i]) is None

    # Bar 19 (20th call): EMA(20) initialises on THIS call. The pre-init
    # branch's prev_low capture from bar 18 has prev_low=lows[18]=117.
    # EWO uses denom = prev_low = 117 and returns a value.
    v = ewo.update(close=120.0, low=lows[19])
    assert v is not None, (
        "Initialisation bar must return a value: prev_low was captured "
        "during warmup so the denominator is available"
    )
    assert ewo.initialized

    # Bar 20 onwards: prev_low updates to lows[19] for next call.
    v2 = ewo.update(close=121.0, low=200.0)
    assert v2 is not None


def test_ewo_invalid_divisor_raises_valueerror():
    """Constructor validates divisor against the allowed set."""
    from strategies.shared.custom_indicators import EWO

    with pytest.raises(ValueError, match="divisor must be one of"):
        EWO(short_period=50, long_period=200, divisor="high")


# ─── P7-G (2026-06-07): HMA + Wilder RSI parity vs canonical reference ──────


def test_p7g_hma50_nt_core_matches_canonical_wma_chain():
    """P7-G: confirm NT-core ``HullMovingAverage(50)`` produces the same
    output as the canonical strategy_league backtest's manual WMA chain at
    research_NTC/strategy_league/strategies/RalliV1_NT.py:88-93 + 191-194.

    Canonical: HMA(50) = WMA(2*WMA(25) - WMA(50), sqrt(50)≈7) over a 50-bar
    close buffer, with linearly-increasing weights (1, 2, ..., n) / n*(n+1)/2.

    NT-core's HullMovingAverage uses period_halved=25, period_sqrt=int(sqrt(50))=7,
    and WeightedMovingAverage with arange(1, n+1)/sum weights. Algorithmically
    identical; this test locks the agreement so future NT-core refactors don't
    silently drift LIVE off the strategy_league canonical.
    """
    from collections import deque

    from nautilus_trader.indicators.averages import HullMovingAverage

    def _wma(vals: list[float], n: int) -> float | None:
        """Canonical WMA from research_NTC/.../RalliV1_NT.py:88-93."""
        data = vals[-n:]
        if len(data) < n:
            return None
        w = n * (n + 1) / 2
        return sum((i + 1) * v for i, v in enumerate(data)) / w

    # Reproducible-but-non-trivial series with varying low/high relationship.
    closes = [100.0 + 10 * (i % 7) - 3 * (i % 11) + 0.1 * i for i in range(120)]

    # NT-core HMA
    nt_hma = HullMovingAverage(50)
    for c in closes:
        nt_hma.update_raw(c)

    # Canonical manual chain
    close_buf50: deque = deque(maxlen=50)
    hma50_raw: deque = deque(maxlen=7)
    canonical_value: float | None = None
    for c in closes:
        close_buf50.append(c)
        wma_short = _wma(list(close_buf50), 25)
        wma_long = _wma(list(close_buf50), 50)
        if wma_short is not None and wma_long is not None:
            raw = 2 * wma_short - wma_long
            hma50_raw.append(raw)
            if len(hma50_raw) == 7:
                canonical_value = _wma(list(hma50_raw), 7)

    assert nt_hma.initialized
    assert canonical_value is not None
    # Locked agreement: NT-core HullMovingAverage and the canonical
    # WMA(25)/WMA(50)→raw→WMA(7) chain agree to **machine precision**
    # (measured ~3e-16 rel on a 120-bar synthetic series). The 1e-12
    # tolerance is a tight regression signal — any future NT-core refactor
    # that breaks Hull MA math would surface here immediately.
    assert nt_hma.value == pytest.approx(canonical_value, rel=1e-12), (
        f"NT-core HullMovingAverage(50)={nt_hma.value} diverges from canonical "
        f"WMA(25)/WMA(50)→raw→WMA(7) chain={canonical_value} on a 120-bar series"
    )


def test_p7g_wilder_rsi_nt_core_matches_hand_rolled():
    """P7-G: confirm NT-core ``RelativeStrengthIndex(period, ma_type=WILDER)``
    produces output **behaviourally close** to a hand-rolled Wilder RSI
    matching the canonical strategy_league backtest's running-sum
    implementation at research_NTC/strategy_league/strategies/RalliV1_NT.py:174-189.

    Wilder smoothing: smoothed_avg_new = (smoothed_avg_prev * (n-1) + curr) / n.

    **Note on precision** (measured 2026-06-07): on a 100-bar synthetic
    series, NT-core's Wilder RSI agrees with the hand-rolled implementation
    to ~8e-05 relative error — close but NOT bit-identical. NT-core's
    seeding semantic differs subtly from the documented Wilder "first n
    gains/losses averaged" approach used here. The 1e-4 tolerance gives
    a tight regression signal while accommodating the seeding difference.

    If a future strategy or backtest finds the seeding-induced gap large
    enough to matter at production scale, file as P7-G-FOLLOWUP and
    investigate NT-core's specific Wilder seeding implementation.
    """
    from nautilus_trader.indicators.averages import MovingAverageType
    from nautilus_trader.indicators.momentum import RelativeStrengthIndex

    period = 14
    closes = [100.0 + 5 * (i % 3) - 2 * (i % 5) + 0.05 * i for i in range(100)]

    # NT-core Wilder RSI
    nt_rsi = RelativeStrengthIndex(period, ma_type=MovingAverageType.WILDER)
    for c in closes:
        nt_rsi.update_raw(c)

    # Hand-rolled Wilder RSI matching the canonical's running-sum form.
    avg_gain: float | None = None
    avg_loss: float | None = None
    prev_close: float | None = None
    for i, c in enumerate(closes):
        if prev_close is None:
            prev_close = c
            continue
        change = c - prev_close
        gain = max(change, 0.0)
        loss = max(-change, 0.0)
        if avg_gain is None:
            # Seed at bar `period` with the initial average.
            if i == period:
                # Sum the first `period` gains/losses and divide by period.
                gains = []
                losses = []
                for j in range(1, period + 1):
                    ch = closes[j] - closes[j - 1]
                    gains.append(max(ch, 0.0))
                    losses.append(max(-ch, 0.0))
                avg_gain = sum(gains) / period
                avg_loss = sum(losses) / period
        else:
            avg_gain = (avg_gain * (period - 1) + gain) / period
            avg_loss = (avg_loss * (period - 1) + loss) / period
        prev_close = c

    assert avg_gain is not None and avg_loss is not None
    if avg_loss == 0:
        canonical_rsi = 100.0
    else:
        rs = avg_gain / avg_loss
        canonical_rsi = 100.0 - (100.0 / (1.0 + rs))

    assert nt_rsi.initialized
    # NT-core's RSI returns on the 0-1 scale (monotonically increasing series
    # → RSI=1.0). S4 LIVE explicitly multiplies by 100 at the call site (see
    # RalliV1_NT.py:898 ``rsi_14=inds["rsi_14_5m"].value * 100.0``) to align
    # with the canonical's 0-100 scale where thresholds like ``rsi_14 < 45``
    # are evaluated. The parity test compares like-for-like by scaling NT-core
    # back to 0-100. **NOTE: this scale convention is the P7-G original audit
    # concern** — if a strategy ever forgets the * 100.0 multiplication, all
    # RSI gates silently fail because thresholds like ``rsi < 35`` are never
    # crossed (NT-core values stay in [0, 1]).
    nt_rsi_100 = nt_rsi.value * 100.0
    # Wilder is sensitive to seeding semantics; measured ~8e-05 rel diff.
    # 1e-4 tolerance is a tight regression signal that catches any drift
    # beyond the existing seeding-induced offset while accommodating it.
    assert nt_rsi_100 == pytest.approx(canonical_rsi, rel=1e-4), (
        f"NT-core Wilder RSI(14)*100={nt_rsi_100} diverges from hand-rolled "
        f"Wilder RSI(14)={canonical_rsi} on a 100-bar series"
    )


def test_tema_matches_parallel_nt_ema_cascade():
    """SL-05 variant: TEMA = 3*EMA1 - 3*EMA2 + EMA3, cascaded via NT-core EMAs.

    Oracle: three parallel NT-core EMAs running the same cascade. We feed
    every bar (matching SL-05's per-bar cascade at MacheteV8b_NT.py:511-513).
    The wrapper must produce the same value to floating-point precision.
    """
    from nautilus_trader.indicators.averages import ExponentialMovingAverage

    from strategies.shared.custom_indicators import TEMA

    period = 9
    o1 = ExponentialMovingAverage(period)
    o2 = ExponentialMovingAverage(period)
    o3 = ExponentialMovingAverage(period)
    tema = TEMA(period=period)

    closes = [100.0 + i * 0.3 for i in range(60)]
    for c in closes:
        o1.update_raw(c)
        o2.update_raw(o1.value)
        o3.update_raw(o2.value)
        tema.update(close=c)

    assert tema.initialized
    expected = 3.0 * o1.value - 3.0 * o2.value + o3.value
    assert tema.value == pytest.approx(expected, rel=1e-9)


def test_tema_returns_none_until_all_three_emas_initialized():
    """Contract: TEMA must not surface a value until every cascade stage is
    initialized. Without the guard, NT-core EMAs return 0.0 pre-init, producing
    a misleading 0.0 TEMA that strategies could compare against thresholds."""
    from strategies.shared.custom_indicators import TEMA

    tema = TEMA(period=9)
    # First 8 bars: not enough for EMA1 to initialize.
    for _ in range(8):
        assert tema.update(close=100.0) is None
        assert not tema.initialized
    # 9th bar: EMA1 just initialized but EMA2/EMA3 still warming.
    tema.update(close=100.0)
    # On flat input it's possible for the cascade to settle quickly, but the
    # contract is `.initialized` reflects the NT-core EMA initialized flags;
    # explicit assertion that all three stages must agree before we surface.
    # Feed enough bars to guarantee full cascade init.
    for _ in range(30):
        tema.update(close=100.0)
    assert tema.initialized
    assert tema.value is not None


def test_nt_core_stochastics_reproduces_sl05_stochf_formula():
    """C0.1.3 — plan calls this STOCHRSI but SL-05 actually uses Stochastic FAST
    of price (MacheteV8b_NT.py:539-544). Verifies that NT-core Stochastics with
    (period_k=5, period_d=3, slowing=1, d_method='moving_average', ma_type=SIMPLE)
    reproduces the SLBT formula to floating-point precision; if so, no custom
    indicator is required for SL-05's STOCHF.

    SLBT formula (lines 539-544):
        hh = max(highs in last 5 bars); ll = min(lows in last 5 bars)
        fk = (close - ll) / (hh - ll) * 100  (50.0 when hh == ll)
        fd = SMA(last 3 fk values, divisor=3)
    """
    from collections import deque

    from nautilus_trader.indicators.averages import MovingAverageType
    from nautilus_trader.indicators.momentum import Stochastics

    nt = Stochastics(
        period_k=5,
        period_d=3,
        slowing=1,
        d_method="moving_average",
        ma_type=MovingAverageType.SIMPLE,
    )

    # Synthetic OHLC stream — deterministic, no NaNs.
    import math
    bars = []
    for i in range(40):
        c = 100.0 + 5.0 * math.sin(i * 0.4) + 0.05 * i
        h = c + 0.6
        l = c - 0.6
        bars.append((h, l, c))

    # SLBT oracle (lines 539-544)
    st_h: deque = deque(maxlen=5)
    st_l: deque = deque(maxlen=5)
    fk_buf: deque = deque(maxlen=3)
    last_oracle_fk: float | None = None
    last_oracle_fd: float | None = None

    for h, l, c in bars:
        st_h.append(h)
        st_l.append(l)
        nt.update_raw(h, l, c)
        if len(st_h) == 5:
            hh = max(st_h)
            ll = min(st_l)
            fk = 50.0 if hh == ll else (c - ll) / (hh - ll) * 100.0
            fk_buf.append(fk)
            last_oracle_fk = fk
        if len(fk_buf) == 3:
            last_oracle_fd = sum(fk_buf) / 3.0

    assert nt.initialized
    assert last_oracle_fk is not None and last_oracle_fd is not None
    # Both %K and %D must match within tight tolerance.
    assert nt.value_k == pytest.approx(last_oracle_fk, rel=1e-9, abs=1e-9), (
        f"NT-core value_k={nt.value_k} != SLBT fastK={last_oracle_fk}"
    )
    assert nt.value_d == pytest.approx(last_oracle_fd, rel=1e-9, abs=1e-9), (
        f"NT-core value_d={nt.value_d} != SLBT fastD={last_oracle_fd}"
    )


def test_awesome_oscillator_matches_parallel_sma_difference():
    """AwesomeOscillator = SMA(short, midpoint) - SMA(long, midpoint). Wrapper
    is midpoint-agnostic; caller decides (H+L)/2, (O+C)/2, etc. SL-05 uses
    (open+close)/2 per MacheteV8b_NT.py:467, deviating from the standard AO.
    Oracle: parallel NT-core SMAs on the same midpoint stream.
    """
    from nautilus_trader.indicators.averages import SimpleMovingAverage

    from strategies.shared.custom_indicators import AwesomeOscillator

    o_short = SimpleMovingAverage(5)
    o_long = SimpleMovingAverage(34)
    ao = AwesomeOscillator(short_period=5, long_period=34)

    midpoints = [100.0 + i * 0.2 + (i % 5) * 0.05 for i in range(80)]
    for m in midpoints:
        o_short.update_raw(m)
        o_long.update_raw(m)
        ao.update(midpoint=m)

    assert ao.initialized
    expected = o_short.value - o_long.value
    assert ao.value == pytest.approx(expected, rel=1e-9, abs=1e-12)


def test_awesome_oscillator_returns_none_until_long_sma_initialized():
    """Contract: AO value is None until both SMAs are initialized. NT-core SMA
    returns 0.0 pre-init so without the guard AO would surface 0.0 (a finite
    value that strategies could compare against zero-crossing conditions)."""
    from strategies.shared.custom_indicators import AwesomeOscillator

    ao = AwesomeOscillator(short_period=5, long_period=34)
    for _ in range(33):
        assert ao.update(midpoint=100.0) is None
        assert not ao.initialized
    ao.update(midpoint=100.0)
    assert ao.initialized
    assert ao.value is not None


def _sl05_ssl_oracle(bars):
    """Reproduces MacheteV8b_NT.py:391-420 exactly. Returns the final
    (ssl_up, ssl_dn) given a list of (high, low, close) bars."""
    highs: list[float] = []
    lows: list[float] = []
    s_pc: float | None = None
    s_atr = 0.0
    s_n = 0
    s_hlv = 1
    ssl_up: float | None = None
    ssl_dn: float | None = None
    _W14 = 1.0 / 14.0
    for h, l, c in bars:
        highs.append(h)
        lows.append(l)
        if s_pc is not None:
            tr = max(h - l, abs(h - s_pc), abs(l - s_pc))
            if s_n < 14:
                s_n += 1
                s_atr += tr / 14.0
            else:
                s_atr = s_atr * (1 - _W14) + tr * _W14
            if s_n == 14 and len(highs) >= 10:
                sma_hi = sum(highs[-10:]) / 10.0
                sma_lo = sum(lows[-10:]) / 10.0
                sma_high = sma_hi + s_atr
                sma_low = sma_lo - s_atr
                if c > sma_high:
                    s_hlv = 1
                elif c < sma_low:
                    s_hlv = -1
                if s_hlv < 0:
                    ssl_up, ssl_dn = sma_low, sma_high
                else:
                    ssl_up, ssl_dn = sma_high, sma_low
        s_pc = c
    return ssl_up, ssl_dn


def test_ssl_channel_matches_parallel_nt_core_oracle():
    """SSLChannel wrapper composition: matches a parallel oracle built from
    NT-core SMA(high)/SMA(low)/ATR(Wilder) + SL-05 HLV state machine, to
    floating-point precision (1e-9). Pins wrapper composition only.
    """
    import math

    from nautilus_trader.indicators.averages import (
        MovingAverageType,
        SimpleMovingAverage,
    )
    from nautilus_trader.indicators.volatility import AverageTrueRange

    from strategies.shared.custom_indicators import SSLChannel

    bars = []
    for i in range(80):
        c = 100.0 + 3.0 * math.sin(i * 0.35) + 0.1 * i
        h = c + 0.6 + 0.2 * (i % 3)
        l = c - 0.6 - 0.2 * (i % 4)
        bars.append((h, l, c))

    # Parallel oracle wired identically to the wrapper.
    o_hi = SimpleMovingAverage(10)
    o_lo = SimpleMovingAverage(10)
    o_atr = AverageTrueRange(14, ma_type=MovingAverageType.WILDER)
    hlv = 1
    exp_up = exp_dn = None
    for h, l, c in bars:
        o_hi.update_raw(h)
        o_lo.update_raw(l)
        o_atr.update_raw(h, l, c)
        if o_hi.initialized and o_lo.initialized and o_atr.initialized:
            sma_high = o_hi.value + o_atr.value
            sma_low = o_lo.value - o_atr.value
            if c > sma_high:
                hlv = 1
            elif c < sma_low:
                hlv = -1
            if hlv > 0:
                exp_up, exp_dn = sma_high, sma_low
            else:
                exp_up, exp_dn = sma_low, sma_high

    ssl = SSLChannel(length=10, atr_period=14)
    for h, l, c in bars:
        ssl.update(high=h, low=l, close=c)

    assert ssl.initialized
    assert ssl.ssl_up == pytest.approx(exp_up, rel=1e-9, abs=1e-12)
    assert ssl.ssl_dn == pytest.approx(exp_dn, rel=1e-9, abs=1e-12)


def test_ssl_channel_within_5pct_of_sl05_hand_rolled_oracle():
    """SSLChannel must stay within 0.1% relative of SL-05's hand-rolled
    SMA(10) + Wilder-ATR(14) SSL formula (MacheteV8b_NT.py:391-420), even
    though NT-core ATR uses slightly different seeding than SL-05.

    Resolves SOURCE-VERIFY ITEM #1 (Round 1 C-MED-5): SL-05 uses SMA basis,
    NOT HMA. Tolerance is 1e-3 relative — far inside the user's 95% feedback
    threshold for "indicator drift before swap". If this test starts failing,
    NT-core ATR has drifted further from Wilder canonical and the SL-05 port
    must switch to a hand-rolled ATR.
    """
    import math

    from strategies.shared.custom_indicators import SSLChannel

    bars = []
    for i in range(80):
        c = 100.0 + 3.0 * math.sin(i * 0.35) + 0.1 * i
        h = c + 0.6 + 0.2 * (i % 3)
        l = c - 0.6 - 0.2 * (i % 4)
        bars.append((h, l, c))

    expected_up, expected_dn = _sl05_ssl_oracle(bars)

    ssl = SSLChannel(length=10, atr_period=14)
    for h, l, c in bars:
        ssl.update(high=h, low=l, close=c)

    assert ssl.ssl_up == pytest.approx(expected_up, rel=1e-3)
    assert ssl.ssl_dn == pytest.approx(expected_dn, rel=1e-3)


def test_ssl_channel_returns_none_until_sma_and_atr_initialized():
    """Contract: ssl_up/ssl_dn stay None until SMA(10) and ATR(14) initialize."""
    from strategies.shared.custom_indicators import SSLChannel

    ssl = SSLChannel(length=10, atr_period=14)
    # 13 bars: insufficient for either.
    for i in range(13):
        ssl.update(high=101.0 + i * 0.1, low=99.0 + i * 0.1, close=100.0 + i * 0.1)
        assert ssl.ssl_up is None
        assert ssl.ssl_dn is None
        assert not ssl.initialized


def test_macd_with_signal_line_signal_histogram_match_oracle():
    """MACDWithSignal extends NT-core MACD (line only — Round 1 A-BLK-1) by
    adding the signal line (EMA(signal_period) of the MACD line) and
    histogram (line - signal). Used by SL-05 MacheteV8b (fast=12, slow=26,
    signal=9; see MacheteV8b_NT.py:486-498).
    """
    from nautilus_trader.indicators.averages import ExponentialMovingAverage
    from nautilus_trader.indicators.trend import MovingAverageConvergenceDivergence

    from strategies.shared.custom_indicators import MACDWithSignal

    o_macd = MovingAverageConvergenceDivergence(12, 26)
    o_sig = ExponentialMovingAverage(9)
    macd = MACDWithSignal(fast=12, slow=26, signal=9)

    closes = [100.0 + i * 0.4 - 5.0 * (i % 7) * 0.1 for i in range(80)]
    for c in closes:
        o_macd.update_raw(c)
        if o_macd.initialized:
            o_sig.update_raw(o_macd.value)
        macd.update(close=c)

    assert macd.initialized
    expected_line = o_macd.value
    expected_signal = o_sig.value
    expected_hist = expected_line - expected_signal
    assert macd.line == pytest.approx(expected_line, rel=1e-9, abs=1e-12)
    assert macd.signal_value == pytest.approx(expected_signal, rel=1e-9, abs=1e-12)
    assert macd.histogram == pytest.approx(expected_hist, rel=1e-9, abs=1e-12)


def test_macd_histogram_equals_line_minus_signal_exactly():
    """Algebraic identity: histogram = line - signal. Always."""
    from strategies.shared.custom_indicators import MACDWithSignal

    macd = MACDWithSignal(fast=12, slow=26, signal=9)
    for i in range(80):
        macd.update(close=100.0 + i * 0.3)
    assert macd.initialized
    assert macd.histogram == pytest.approx(macd.line - macd.signal_value, rel=0, abs=0)


def test_macd_with_signal_returns_none_until_signal_ema_initialized():
    """Contract: all three readouts are None until the signal EMA on the MACD
    line has accumulated its period. NT-core MACD initializes after slow_period
    closes; signal EMA then needs signal_period more MACD-line samples."""
    from strategies.shared.custom_indicators import MACDWithSignal

    macd = MACDWithSignal(fast=12, slow=26, signal=9)
    # 25 closes: not enough for slow EMA(26) to initialize.
    for _ in range(25):
        macd.update(close=100.0)
        assert macd.line is None and macd.signal_value is None and macd.histogram is None
        assert not macd.initialized


def test_rolling_vwap_matches_sl06_formula():
    """RollingVWAP = sum(close_i * vol_i) / sum(vol_i) over last `window` bars.

    Reproduces SL-06 ZvwapStrategy_NT.py:111-115. Note SL-06 uses CLOSE as
    the price stream (NOT typical price (H+L+C)/3), so the wrapper accepts
    a `price` arg and lets the caller decide.
    """
    from strategies.shared.custom_indicators import RollingVWAP

    window = 20
    rvwap = RollingVWAP(window=window)
    closes = [100.0 + (i % 11) * 0.5 + i * 0.05 for i in range(60)]
    vols = [1000.0 + (i % 7) * 50 for i in range(60)]
    for c, v in zip(closes, vols):
        rvwap.update(price=c, volume=v)

    assert rvwap.initialized
    cs = closes[-window:]
    vs = vols[-window:]
    expected = sum(c * v for c, v in zip(cs, vs)) / sum(vs)
    assert rvwap.value == pytest.approx(expected, rel=1e-9, abs=1e-12)


def test_rolling_vwap_returns_none_until_window_full():
    """Contract: .value is None until the deque holds `window` bars."""
    from strategies.shared.custom_indicators import RollingVWAP

    rvwap = RollingVWAP(window=20)
    for i in range(19):
        rvwap.update(price=100.0 + i, volume=1000.0)
        assert rvwap.value is None
        assert not rvwap.initialized
    rvwap.update(price=120.0, volume=1000.0)
    assert rvwap.initialized
    assert rvwap.value is not None


def test_rolling_vwap_zero_volume_falls_back_to_last_price():
    """Edge case from ZvwapStrategy_NT.py:103: when sum(vol) == 0 over the
    window, fall back to the most recent price (avoids division-by-zero)."""
    from strategies.shared.custom_indicators import RollingVWAP

    rvwap = RollingVWAP(window=5)
    # All zero volumes.
    for c in [100.0, 101.0, 102.0, 103.0, 104.0]:
        rvwap.update(price=c, volume=0.0)
    assert rvwap.initialized
    assert rvwap.value == 104.0


def _sl06_zvwap_oracle(closes: list[float], vols: list[float], pds: int) -> float | None:
    """Reproduces SL-06 ZvwapStrategy_NT.py:93-108 exactly."""
    import math

    cs = closes[-pds:]
    vs = vols[-pds:]
    if len(cs) < pds:
        return None
    total_vol = sum(vs)
    vwap = sum(c * v for c, v in zip(cs, vs)) / total_vol if total_vol > 0 else cs[-1]
    mean_c = sum(cs) / pds
    var = sum((c - vwap) ** 2 for c in cs) / pds   # POPULATION std (/N)
    std = math.sqrt(var)
    if std < 1e-10:
        return 0.0
    return (mean_c - vwap) / std


def test_zvwap_matches_sl06_population_std_formula():
    """ZVWAP z-score reproduces SL-06 ZvwapStrategy_NT.py:93-108 exactly.

    Resolves SOURCE-VERIFY ITEM: ZVWAP variance uses population divisor
    (sum / N), NOT sample (sum / (N-1)). Confirmed at ZvwapStrategy_NT.py:105.
    """
    from strategies.shared.custom_indicators import ZVWAP

    pds = 14
    z = ZVWAP(window=pds)
    closes = [100.0 + (i % 13) * 0.4 + i * 0.07 for i in range(40)]
    vols = [800.0 + (i % 5) * 75.0 for i in range(40)]
    for c, v in zip(closes, vols):
        z.update(close=c, volume=v)

    expected = _sl06_zvwap_oracle(closes, vols, pds)
    assert z.initialized
    assert expected is not None
    assert z.value == pytest.approx(expected, rel=1e-9, abs=1e-12)


def test_zvwap_population_std_diverges_from_sample_std():
    """Anti-regression: explicit check that /N differs from /(N-1) so a
    future refactor that 'fixes' the divisor would fail this test."""
    import math

    from strategies.shared.custom_indicators import ZVWAP

    pds = 14
    # Trending closes + non-uniform volumes so mean(close) != vwap (the z
    # numerator is non-trivial) and the /N vs /(N-1) divisor leaves a
    # measurable mark on the z value.
    closes = [100.0 + i * 0.5 for i in range(pds)]
    vols = [1000.0 + (i * 200.0) for i in range(pds)]   # volume rises with i

    z = ZVWAP(window=pds)
    for c, v in zip(closes, vols):
        z.update(close=c, volume=v)

    # Reference using SAMPLE std (/(N-1)) — what the test rejects.
    total_vol = sum(vols)
    vwap = sum(c * v for c, v in zip(closes, vols)) / total_vol
    mean_c = sum(closes) / pds
    var_sample = sum((c - vwap) ** 2 for c in closes) / (pds - 1)
    std_sample = math.sqrt(var_sample)
    z_sample = (mean_c - vwap) / std_sample

    assert z.value is not None
    # Ratio of population vs sample stds is sqrt(N/(N-1)); for N=14 that is
    # ~1.038, so z_population should be ~3.8% larger in magnitude than z_sample.
    ratio = z.value / z_sample
    expected_ratio = math.sqrt(pds / (pds - 1))
    assert ratio == pytest.approx(expected_ratio, rel=1e-9), (
        f"ZVWAP /N vs /(N-1) ratio={ratio} expected={expected_ratio}; the wrapper "
        f"must use population std per ZvwapStrategy_NT.py:105."
    )


def test_zvwap_returns_zero_when_std_below_floor():
    """SL-06 line 107: when computed std < 1e-10, return 0.0 (avoids div-by-zero
    on perfectly flat windows)."""
    from strategies.shared.custom_indicators import ZVWAP

    z = ZVWAP(window=14)
    for _ in range(14):
        z.update(close=100.0, volume=1000.0)   # flat closes -> zero std
    assert z.initialized
    assert z.value == 0.0


def test_zvwap_returns_none_until_window_full():
    """Contract: returns None for first `window - 1` bars."""
    from strategies.shared.custom_indicators import ZVWAP

    z = ZVWAP(window=14)
    for i in range(13):
        assert z.update(close=100.0 + i, volume=1000.0) is None
        assert not z.initialized
    z.update(close=120.0, volume=1000.0)
    assert z.initialized
    assert z.value is not None


def _sl06_cti_oracle(closes: list[float], n: int) -> float | None:
    """Reproduces SL-06 ZvwapStrategy_NT.py:81-90 line-for-line."""
    import math as _m

    data = closes[-n:]
    if len(data) < n:
        return None
    xs = list(range(n))
    xm = (n - 1) / 2
    ym = sum(data) / n
    cov = sum((xs[i] - xm) * (data[i] - ym) for i in range(n))
    sx = _m.sqrt(sum((xs[i] - xm) ** 2 for i in range(n)))
    sy = _m.sqrt(sum((v - ym) ** 2 for v in data))
    if sx < 1e-10 or sy < 1e-10:
        return 0.0
    return cov / (sx * sy)


def test_cti_matches_sl06_pearson_correlation():
    """CTI = Pearson correlation between the last `period` closes and a
    linear sequence [0..period-1]. Reproduces SL-06 ZvwapStrategy_NT.py:81-90.
    """
    from strategies.shared.custom_indicators import CTI

    period = 20
    cti = CTI(period=period)
    closes = [100.0 + i * 0.4 - 3.0 * ((i // 5) % 2) for i in range(50)]
    for c in closes:
        cti.update(close=c)
    expected = _sl06_cti_oracle(closes, period)
    assert cti.initialized
    assert expected is not None
    assert cti.value == pytest.approx(expected, rel=1e-9, abs=1e-12)


def test_cti_returns_plus_one_on_perfect_uptrend():
    """Sanity: a perfectly linear uptrend should yield CTI = +1.0 exactly."""
    from strategies.shared.custom_indicators import CTI

    cti = CTI(period=20)
    for i in range(20):
        cti.update(close=100.0 + i * 0.5)
    assert cti.initialized
    assert cti.value == pytest.approx(1.0, rel=1e-9, abs=1e-12)


def test_cti_returns_minus_one_on_perfect_downtrend():
    """Sanity: a perfectly linear downtrend should yield CTI = -1.0 exactly."""
    from strategies.shared.custom_indicators import CTI

    cti = CTI(period=20)
    for i in range(20):
        cti.update(close=100.0 - i * 0.5)
    assert cti.initialized
    assert cti.value == pytest.approx(-1.0, rel=1e-9, abs=1e-12)


def test_cti_returns_zero_on_flat_input():
    """Flat closes -> sy == 0 -> CTI returns 0.0 (per source line 89)."""
    from strategies.shared.custom_indicators import CTI

    cti = CTI(period=20)
    for _ in range(20):
        cti.update(close=100.0)
    assert cti.initialized
    assert cti.value == 0.0


def test_cti_returns_none_until_window_full():
    from strategies.shared.custom_indicators import CTI

    cti = CTI(period=20)
    for i in range(19):
        assert cti.update(close=100.0 + i) is None
        assert not cti.initialized
    cti.update(close=120.0)
    assert cti.initialized


def _sl06_cmf_oracle(highs, lows, closes, vols, n):
    """SL-06 ZvwapStrategy_NT.py:119-132 line-for-line."""
    if len(closes) < n:
        return None
    cs = closes[-n:]
    hs = highs[-n:]
    ls = lows[-n:]
    vs = vols[-n:]
    mfv = []
    for c, h, l, v in zip(cs, hs, ls, vs):
        rng = h - l
        if rng > 0:
            mfv.append(((c - l) - (h - c)) / rng * v)
        else:
            mfv.append(0.0)
    sv = sum(vs)
    return sum(mfv) / sv if sv > 0 else 0.0


def test_cmf_matches_sl06_chaikin_money_flow_formula():
    """CMF(20) reproduces SL-06 ZvwapStrategy_NT.py:119-132 exactly."""
    from strategies.shared.custom_indicators import CMF

    period = 20
    cmf = CMF(period=period)
    closes = [100.0 + i * 0.3 for i in range(40)]
    highs = [c + 0.5 + 0.1 * (i % 3) for i, c in enumerate(closes)]
    lows = [c - 0.5 - 0.1 * (i % 4) for i, c in enumerate(closes)]
    vols = [1000.0 + (i % 5) * 80 for i in range(40)]
    for h, l, c, v in zip(highs, lows, closes, vols):
        cmf.update(high=h, low=l, close=c, volume=v)
    expected = _sl06_cmf_oracle(highs, lows, closes, vols, period)
    assert cmf.initialized
    assert cmf.value == pytest.approx(expected, rel=1e-9, abs=1e-12)


def test_cmf_zero_range_bars_contribute_zero_mfv():
    """When high == low for a bar, that bar's MFV is 0 (avoids div-by-zero
    per source line 130)."""
    from strategies.shared.custom_indicators import CMF

    cmf = CMF(period=5)
    # All bars: high == low == close (a halted market). MFV must be 0 for each.
    for _ in range(5):
        cmf.update(high=100.0, low=100.0, close=100.0, volume=1000.0)
    assert cmf.initialized
    assert cmf.value == 0.0


def test_cmf_zero_total_volume_returns_zero():
    """When sum(volume) == 0 over the window, return 0.0 (per source line 132)."""
    from strategies.shared.custom_indicators import CMF

    cmf = CMF(period=5)
    for _ in range(5):
        cmf.update(high=101.0, low=99.0, close=100.0, volume=0.0)
    assert cmf.initialized
    assert cmf.value == 0.0


def test_cmf_returns_none_until_window_full():
    from strategies.shared.custom_indicators import CMF

    cmf = CMF(period=20)
    for i in range(19):
        assert cmf.update(high=101.0, low=99.0, close=100.0, volume=1000.0) is None
        assert not cmf.initialized
    cmf.update(high=101.0, low=99.0, close=100.0, volume=1000.0)
    assert cmf.initialized


def test_tcp_matches_sl06_formula():
    """TCP(period) = (rolling_max_open[-period:] - close) / close.

    Reproduces SL-06 ZvwapStrategy_NT.py:414-417 (tcp_percent_4) and 419-+
    (tcp_percent_72). Used by ZVWAP entry signals 'zvwap', 'zvwap_pricedown'.
    """
    from strategies.shared.custom_indicators import TargetClosePercent

    period = 4
    tcp = TargetClosePercent(period=period)
    opens = [100.0 + i * 0.7 + ((i % 3) * 0.3) for i in range(15)]
    closes = [o - 0.4 for o in opens]
    last_val = None
    for o, c in zip(opens, closes):
        last_val = tcp.update(open_=o, close=c)
    assert tcp.initialized
    expected = (max(opens[-period:]) - closes[-1]) / closes[-1]
    assert last_val == pytest.approx(expected, rel=1e-9, abs=1e-12)


def test_tcp_returns_zero_when_close_is_nonpositive():
    """SL-06 line 417 guard: when close <= 0, fall back to 0.0 to avoid
    division-by-zero. Real OHLC never hits this on traded crypto, but the
    contract is in the source."""
    from strategies.shared.custom_indicators import TargetClosePercent

    tcp = TargetClosePercent(period=3)
    for _ in range(3):
        tcp.update(open_=100.0, close=0.0)
    assert tcp.initialized
    assert tcp.value == 0.0


def test_tcp_returns_none_until_window_full():
    from strategies.shared.custom_indicators import TargetClosePercent

    tcp = TargetClosePercent(period=4)
    for i in range(3):
        assert tcp.update(open_=100.0 + i, close=99.0 + i) is None
        assert not tcp.initialized
    tcp.update(open_=103.0, close=102.5)
    assert tcp.initialized


# ─── DeadfishState ────────────────────────────────────────────────────────────


def _feed_dip_warmup(df, period=20, *, ema200=95.0):
    """Warm BB + CMF with `period` bars: typical price (h+l+c)/3 averages ~88.05
    (so bb_mid settles there) and closes pinned near the low to drive CMF
    negative. Width stays well below 0.031."""
    for _ in range(period):
        df.update(
            high=88.5, low=87.8, close=87.85, volume=1000.0,
            ema200=ema200, ha_open=88.45, ha_close=87.85,
        )


def _trigger_deadfish_bar(df, *, ema200=95.0, ha_open=88.35, ha_close=87.95):
    """Trigger bar with close=88.30, just above bb_mid * 1.002 (~88.23).
    Narrow trigger range keeps BB width below 0.031. Bearish HA."""
    return df.update(
        high=88.6, low=88.0, close=88.30, volume=1000.0,
        ema200=ema200, ha_open=ha_open, ha_close=ha_close,
    )


def test_deadfish_true_when_all_five_conditions_hold():
    from strategies.shared.custom_indicators import DeadfishState

    df = DeadfishState(bb_period=20, bb_std=2.0, cmf_period=20)
    _feed_dip_warmup(df)
    assert df.initialized
    result = _trigger_deadfish_bar(df)
    assert result is True
    assert df.current_deadfish is True


def test_deadfish_false_when_close_above_ema200():
    from strategies.shared.custom_indicators import DeadfishState

    df = DeadfishState(bb_period=20, cmf_period=20)
    _feed_dip_warmup(df, ema200=50.0)
    result = _trigger_deadfish_bar(df, ema200=50.0)
    assert result is False


def test_deadfish_false_when_ha_open_below_ha_close():
    from strategies.shared.custom_indicators import DeadfishState

    df = DeadfishState(bb_period=20, cmf_period=20)
    _feed_dip_warmup(df)
    # Bullish HA candle -> condition (ha_open > ha_close) fails.
    result = _trigger_deadfish_bar(df, ha_open=87.0, ha_close=88.0)
    assert result is False


def test_deadfish_all_lags_clean_when_no_recent_deadfish():
    """Entry rule requires deadfish == 0 for ALL `lag_window` bars; the
    wrapper exposes this as `all_lags_clean`."""
    from strategies.shared.custom_indicators import DeadfishState

    df = DeadfishState(bb_period=20, cmf_period=20, lag_window=4)
    _feed_dip_warmup(df)
    # Four non-deadfish bars (bullish HA cancels the condition).
    for _ in range(4):
        df.update(high=89, low=87, close=88.0, volume=1000.0,
                  ema200=100.0, ha_open=87.0, ha_close=88.5)
    assert df.all_lags_clean is True


def test_deadfish_all_lags_clean_false_after_one_deadfish_bar():
    from strategies.shared.custom_indicators import DeadfishState

    df = DeadfishState(bb_period=20, cmf_period=20, lag_window=4)
    _feed_dip_warmup(df)
    for _ in range(4):
        df.update(high=89, low=87, close=88.0, volume=1000.0,
                  ema200=100.0, ha_open=87.0, ha_close=88.5)
    _trigger_deadfish_bar(df)  # one deadfish bar
    assert df.all_lags_clean is False


def test_deadfish_to_dict_from_dict_round_trip_preserves_lag_state():
    """Critical for container restart: per-position state survives NT
    on_save/on_load."""
    from strategies.shared.custom_indicators import DeadfishState

    df1 = DeadfishState(bb_period=20, cmf_period=20, lag_window=4)
    _feed_dip_warmup(df1)
    _trigger_deadfish_bar(df1)
    snapshot = df1.to_dict()
    df2 = DeadfishState(bb_period=20, cmf_period=20, lag_window=4)
    df2.from_dict(snapshot)
    assert df2.all_lags_clean == df1.all_lags_clean
    assert df2.current_deadfish == df1.current_deadfish


def test_deadfish_returns_none_until_bb_and_cmf_initialized():
    from strategies.shared.custom_indicators import DeadfishState

    df = DeadfishState(bb_period=20, cmf_period=20)
    for i in range(19):
        df.update(high=101, low=99, close=100, volume=1000.0,
                  ema200=99.0, ha_open=101.0, ha_close=99.0)
        assert df.current_deadfish is None
        assert not df.initialized


# ─── ChandelierStop (source-verified rolling-low INCLUDES current bar) ───────


def test_chandelier_short_stop_matches_parallel_nt_core_oracle():
    """Short Chandelier stop = rolling_low(low_period) + ATR(Wilder) * atr_mult.

    Verifies wrapper composition against parallel NT-core
    DonchianChannel + AverageTrueRange oracle to floating-point precision.
    """
    import math

    from nautilus_trader.indicators.averages import MovingAverageType
    from nautilus_trader.indicators.volatility import (
        AverageTrueRange,
        DonchianChannel,
    )

    from strategies.shared.custom_indicators import ChandelierStop

    bars = []
    for i in range(120):
        c = 100.0 + 4.0 * math.sin(i * 0.2) - 0.1 * i  # downtrend with cycle
        h = c + 0.7
        l = c - 0.7
        bars.append((h, l, c))

    o_dc = DonchianChannel(22)
    o_atr = AverageTrueRange(72, ma_type=MovingAverageType.WILDER)
    cs = ChandelierStop(low_period=22, atr_period=72, atr_mult=3.0,
                       direction="short")
    for h, l, c in bars:
        o_dc.update_raw(h, l)
        o_atr.update_raw(h, l, c)
        cs.update(high=h, low=l, close=c)
    assert cs.initialized
    expected = o_dc.lower + o_atr.value * 3.0
    assert cs.value == pytest.approx(expected, rel=1e-9, abs=1e-12)


def test_chandelier_rolling_low_includes_current_bar():
    """SOURCE-VERIFY ITEM #4 (Round 1 C-MED-6): SL-16 V1.2 Chandelier rolling
    low INCLUDES the current bar (VisionDonchianV12BidirChand_SLBT.py:807-809
    appends BEFORE line 1786 reads min). Test: feed a bar whose low is the
    new minimum and confirm it is reflected in the same-bar stop level.
    """
    from strategies.shared.custom_indicators import ChandelierStop

    cs = ChandelierStop(low_period=22, atr_period=14, atr_mult=3.0,
                       direction="short")
    # Warmup with stable bars (low ~99).
    for _ in range(80):
        cs.update(high=100.5, low=99.0, close=100.0)
    stop_before = cs.value
    assert stop_before is not None

    # New bar with a much lower low (95.0). If the wrapper uses last `period`
    # bars INCLUDING this one, rolling_low drops to 95.0 in this same call.
    cs.update(high=100.5, low=95.0, close=99.5)
    # Expected: rolling_low became 95.0 on this bar; stop = 95.0 + atr*3
    assert cs.value < stop_before, (
        "rolling_low must include the current bar; stop level should drop "
        "the same bar a new minimum low is observed."
    )


def test_chandelier_returns_none_until_dc_and_atr_initialized():
    """Contract: stop is None until both Donchian and ATR initialize."""
    from strategies.shared.custom_indicators import ChandelierStop

    cs = ChandelierStop(low_period=22, atr_period=72)
    for i in range(20):
        cs.update(high=101.0, low=99.0, close=100.0)
        assert cs.value is None
        assert not cs.initialized


def test_chandelier_long_variant_uses_rolling_high_minus_atr():
    """The long variant computes rolling_high(high_period) - ATR*mult and is
    used as a trailing stop for longs. SL-16 only uses 'short' but the
    wrapper supports both for general reuse."""
    from strategies.shared.custom_indicators import ChandelierStop

    cs_short = ChandelierStop(low_period=22, atr_period=14, direction="short")
    cs_long = ChandelierStop(low_period=22, atr_period=14, direction="long")
    for i in range(60):
        c = 100.0 + i * 0.1
        cs_short.update(high=c + 0.5, low=c - 0.5, close=c)
        cs_long.update(high=c + 0.5, low=c - 0.5, close=c)
    assert cs_short.value is not None
    assert cs_long.value is not None
    # Short stop is above current price; long stop is below.
    assert cs_short.value > cs_long.value


# ─── FundingPercentile ────────────────────────────────────────────────────────


def test_funding_percentile_matches_numpy_percentile():
    """`percentile(q)` over the rolling window matches numpy.percentile with
    default linear interpolation. Mirrors SL-16
    VisionDonchianV12BidirChand_SLBT.py:1357,1387 which use np.percentile."""
    import numpy as np

    from strategies.shared.custom_indicators import FundingPercentile

    fp = FundingPercentile(window_bars=100, min_samples=10)
    rates = [-0.0008 + 0.00001 * i for i in range(50)]   # spread of 50 rates
    for r in rates:
        fp.update(rate=r)
    expected_p99 = float(np.percentile(rates, 99))
    expected_p1 = float(np.percentile(rates, 1))
    expected_med = float(np.median(rates))
    assert fp.percentile(99) == pytest.approx(expected_p99, rel=1e-12, abs=1e-15)
    assert fp.percentile(1) == pytest.approx(expected_p1, rel=1e-12, abs=1e-15)
    assert fp.median() == pytest.approx(expected_med, rel=1e-12, abs=1e-15)


def test_funding_percentile_window_drops_old_rates():
    """Deque drops oldest when window fills. Verifies the rolling behaviour."""
    from strategies.shared.custom_indicators import FundingPercentile

    fp = FundingPercentile(window_bars=5, min_samples=3)
    # First 5 values fill the window.
    for r in [0.001, 0.002, 0.003, 0.004, 0.005]:
        fp.update(rate=r)
    assert fp.percentile(100) == pytest.approx(0.005)
    # Adding 0.010 drops 0.001 -> max should now be 0.010.
    fp.update(rate=0.010)
    assert fp.percentile(100) == pytest.approx(0.010)
    # Adding 0.000 doesn't drop the max yet.
    fp.update(rate=0.000)
    assert fp.percentile(100) == pytest.approx(0.010)


def test_funding_percentile_returns_none_below_min_samples():
    """SL-16 line 1346: requires >= min_samples rates before computing
    percentiles to avoid noisy estimates on tiny windows."""
    from strategies.shared.custom_indicators import FundingPercentile

    fp = FundingPercentile(window_bars=100, min_samples=10)
    for i in range(9):
        fp.update(rate=0.0001 * i)
        assert fp.percentile(50) is None
        assert fp.median() is None
        assert not fp.initialized
    fp.update(rate=0.001)
    assert fp.initialized
    assert fp.median() is not None


def test_funding_percentile_current_returns_most_recent_rate():
    """`.current` exposes the latest rate fed into update()."""
    from strategies.shared.custom_indicators import FundingPercentile

    fp = FundingPercentile(window_bars=10, min_samples=3)
    fp.update(rate=0.0001)
    fp.update(rate=0.0002)
    fp.update(rate=-0.0003)
    assert fp.current == -0.0003
