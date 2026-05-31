# ruff: noqa: PLR0913
# G10 — PLR0913 waived: the `SharedGates.__init__` carries the full gate
# configuration (G1/G2/G9, regime, BTC EMA200, liquidity, RC1, S13/S14).
# Each parameter is a first-class tunable driving a distinct gate, and
# keyword-only usage on the call-sites avoids positional-argument errors.
"""
shared/gates.py — Canonical gate stack for Strategy League NT ports.

Gate order (matches S1 VisionDonchian):
    G1 (BTC Trend) → G9 (Volume) → G2 (Funding Crowding) → capacity → SUBMIT

Rules:
  G1 failure: block ALL new entries AND fire force-exit for all open positions
  G2 failure: block new entry only (do NOT force-exit)
  G9 failure: symbol excluded at universe-selection time (not per-bar)
  capacity:   max_open_trades hard cap (last gate before order)

G7 (volume burst filter) is intentionally OMITTED — not implementable in
event-driven NT (requires simultaneous cross-symbol visibility). max_open_trades
is the sole capacity gate and must NOT be conflated with G7.

Timeframe note:
  1d strategies  : G1 uses btc_sma_bars=200 on 1d BTC bars
  5m/15m/1h strats: G1 uses btc_sma_bars=4800 on 1h BTC bars (= 200 days)

Additional gates (Strategy League extensions):
  G1-REG  : 4-state regime leverager (BTC SMA + ATR percentile)
  S13     : BTC EMA200 level gate — soft suppress, no force-exit (alt to G1)
  S14     : BTC EMA200 slope gate — soft suppress, no force-exit (alt to G1)
  G9-LIQ  : Per-entry 5-bar intraday liquidity check
  RC1     : Minimum listing age filter (12 months default)
  G2-HO   : HO carry size scaler (1.30×/0.70×/1.00×)
  VSCORE  : Per-symbol realised-volatility size scaler (0–1.0×)
"""
from __future__ import annotations

import math
import sqlite3
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional


class GateStack:
    """
    Reusable gate stack for all Strategy League NT strategies.

    Usage in strategy on_start():
        self.gates = GateStack(
            btc_sma_bars=4800,          # 4800 for sub-daily; 200 for 1d strategies
            vol_min_usdt_1d=1_000_000,
            max_open_trades=10,
        )
        self.gates.calibrate_g2(db_path, is_start, is_end, timeframe)

    Usage in on_bar() per-symbol:
        if not self.gates.g1_ok(self._btc_closes):
            self._force_exit_all()
            return
        if not self.gates.g9_ok(symbol, volume_30d_usdt):
            return
        if not self.gates.g2_ok(symbol, current_funding_rate):
            return
        if not self.gates.capacity_ok(len(self.open_positions)):
            return
        # Submit order
    """

    def __init__(
        self,
        btc_sma_bars: int = 4800,
        vol_min_usdt_1d: float = 1_000_000.0,
        max_open_trades: int = 10,
        # G2 params
        g2_pct: float = 99.0,          # IS-calibrated percentile for G2
        g2_enabled: bool = True,
        # G1 params
        g1_enabled: bool = True,
        # G9 params
        g9_enabled: bool = True,
        # G1-REG params
        regime_atr_bars: int = 168,         # Wilder ATR window
        regime_vol_threshold: float = 0.40, # ATR pctile below = "stable"
        regime_atr_hist_bars: int = 8760,   # 1yr of 1h bars for percentile
        # S13/S14 params
        btc_ema200_bars: int = 200,
        btc_ema200_slope_bars: int = 24,    # look-back for slope (24h at 1h)
        # G9-LIQ params
        liquidity_lookback_bars: int = 5,
        liquidity_multiple: float = 10.0,
        stake_amount: float = 100.0,
        # RC1 params
        min_history_months: int = 12,
        # G2-HO carry scaler params
        carry_roll: int = 168,
        carry_lag: int = 8,
        carry_lo: float = 0.40,
        carry_hi: float = 0.80,
        carry_up: float = 1.30,
        carry_dn: float = 0.70,
        # VSCORE params
        vol_floor: float = 1.50,            # 150%/yr — no penalty below this
        vol_lookback_bars: int = 90,
    ):
        self.btc_sma_bars = btc_sma_bars
        self.vol_min_usdt_1d = vol_min_usdt_1d
        self.max_open_trades = max_open_trades
        self.g2_pct = g2_pct
        self.g2_enabled = g2_enabled
        self.g1_enabled = g1_enabled
        self.g9_enabled = g9_enabled
        self.regime_atr_bars = regime_atr_bars
        self.regime_vol_threshold = regime_vol_threshold
        self.regime_atr_hist_bars = regime_atr_hist_bars
        self.btc_ema200_bars = btc_ema200_bars
        self.btc_ema200_slope_bars = btc_ema200_slope_bars
        self.liquidity_lookback_bars = liquidity_lookback_bars
        self.liquidity_multiple = liquidity_multiple
        self.stake_amount = stake_amount
        self.min_history_months = min_history_months
        self.carry_roll = carry_roll
        self.carry_lag = carry_lag
        self.carry_lo = carry_lo
        self.carry_hi = carry_hi
        self.carry_up = carry_up
        self.carry_dn = carry_dn
        self.vol_floor = vol_floor
        self.vol_lookback_bars = vol_lookback_bars

        # G2: per-symbol IS-calibrated funding thresholds
        self._g2_thresholds: dict[str, float] = {}

        # G9: per-symbol 30d avg daily volume cache (updated each bar)
        self._vol_cache: dict[str, float] = {}

    # ── G1: BTC Trend Gate ────────────────────────────────────────────────────

    def g1_ok(self, btc_closes: deque) -> bool:
        """
        Returns True (entry allowed) if BTC close > SMA(btc_sma_bars).
        Returns False (block + force-exit) if BTC below SMA or insufficient history.

        btc_closes: deque of recent BTC close prices, most recent last.
        """
        if not self.g1_enabled:
            return True
        if len(btc_closes) < self.btc_sma_bars:
            return False  # Insufficient warmup — conservative: block entries
        sma = sum(list(btc_closes)[-self.btc_sma_bars :]) / self.btc_sma_bars
        return btc_closes[-1] > sma

    # ── G2: Funding Crowding Gate ─────────────────────────────────────────────

    def calibrate_g2(
        self,
        db_path: str | Path,
        is_start: datetime,
        is_end: datetime,
        symbols: Optional[list[str]] = None,
    ) -> None:
        """
        Compute per-symbol G2 threshold = g2_pct-th percentile of funding rates
        observed during the IS period [is_start, is_end].

        Call once in on_start() before any bar processing.
        """
        if not self.g2_enabled:
            return

        is_start_ns = int(is_start.timestamp() * 1e9)
        is_end_ns = int(is_end.timestamp() * 1e9)

        con = sqlite3.connect(str(db_path))
        try:
            if symbols:
                placeholders = ",".join("?" * len(symbols))
                rows = con.execute(
                    f"""SELECT symbol, rate FROM funding_rates
                        WHERE symbol IN ({placeholders})
                        AND ts_ns >= ? AND ts_ns <= ?
                        ORDER BY symbol, ts_ns""",
                    (*symbols, is_start_ns, is_end_ns),
                ).fetchall()
            else:
                rows = con.execute(
                    """SELECT symbol, rate FROM funding_rates
                       WHERE ts_ns >= ? AND ts_ns <= ?
                       ORDER BY symbol, ts_ns""",
                    (is_start_ns, is_end_ns),
                ).fetchall()
        finally:
            con.close()

        # Group by symbol and compute percentile
        from collections import defaultdict
        rates_by_sym: dict[str, list[float]] = defaultdict(list)
        for sym, rate in rows:
            rates_by_sym[sym].append(float(rate))

        for sym, rates in rates_by_sym.items():
            rates.sort()
            idx = int(len(rates) * self.g2_pct / 100)
            idx = min(idx, len(rates) - 1)
            self._g2_thresholds[sym] = rates[idx]

    def g2_ok(self, symbol: str, current_funding_rate: float) -> bool:
        """
        Returns True (entry allowed) if funding rate is below IS-calibrated threshold.
        If symbol not in calibration data, defaults to allow (True).
        """
        if not self.g2_enabled:
            return True
        threshold = self._g2_thresholds.get(symbol)
        if threshold is None:
            return True  # No data — allow entry
        return current_funding_rate <= threshold

    # ── G9: Volume Universe Filter ────────────────────────────────────────────

    def g9_ok(self, symbol: str, avg_daily_vol_usdt: float) -> bool:
        """
        Returns True if symbol passes the minimum daily volume threshold.
        avg_daily_vol_usdt: 30d rolling average daily USDT volume for the symbol.
        Also blocks LUNA, LUNC, USTC unconditionally.
        """
        if not self.g9_enabled:
            return True
        _BLACKLIST = {"LUNA", "LUNC", "USTC"}  # dead code — not imported by any live strategy
        if symbol.upper() in _BLACKLIST:
            return False
        return avg_daily_vol_usdt >= self.vol_min_usdt_1d

    # ── Capacity Gate ─────────────────────────────────────────────────────────

    def capacity_ok(self, current_open_count: int) -> bool:
        """Returns True if under max_open_trades cap."""
        return current_open_count < self.max_open_trades

    # ── G1-REG: 4-State Regime Leverager ─────────────────────────────────────

    @staticmethod
    def _wilder_atr(highs: list, lows: list, closes: list, period: int) -> float:
        """Compute current Wilder ATR (alpha = 1/period). Returns NaN if insufficient data."""
        n = len(closes)
        if n < period + 1:
            return float("nan")
        # Seed on the first `period` TRs
        tr_seed = [
            max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
            for i in range(1, period + 1)
        ]
        atr = sum(tr_seed) / period
        alpha = 1.0 / period
        for i in range(period + 1, n):
            tr = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
            atr = (1 - alpha) * atr + alpha * tr
        return atr

    def g1_regime_state(
        self,
        btc_closes: deque,
        btc_highs: deque,
        btc_lows: deque,
    ) -> tuple[str, float, float]:
        """
        G1-REG: 4-state BTC regime classifier.

        Returns (state, long_mult, short_mult):
          'A' = Bull+Stable    → (1.00, 1.00)
          'B' = Bull+Chaotic   → (0.70, 0.70)
          'C' = Bear+Stable    → (0.50, 1.00)
          'D' = Bear+Chaotic   → (0.00, 0.50)

        Returns ('D', 0.0, 0.5) on insufficient history (conservative default).

        Requires at least btc_sma_bars + regime_atr_hist_bars bars.
        btc_closes/highs/lows: deques of BTC OHLC, most recent last.
        """
        n = len(btc_closes)
        min_bars = max(self.btc_sma_bars, self.regime_atr_bars + self.regime_atr_hist_bars)
        if n < min_bars:
            return "D", 0.0, 0.5

        closes_list = list(btc_closes)
        highs_list = list(btc_highs)
        lows_list = list(btc_lows)

        # BTC trend direction (same as G1)
        sma = sum(closes_list[-self.btc_sma_bars:]) / self.btc_sma_bars
        is_bull = closes_list[-1] > sma

        # ATR percentile rank over regime_atr_hist_bars history
        # Compute a rolling series of ATR values and rank the current one
        hist = self.regime_atr_hist_bars
        # We need hist + regime_atr_bars of data to get hist ATR observations
        needed = hist + self.regime_atr_bars
        if n < needed:
            return "D", 0.0, 0.5

        atr_series: list[float] = []
        for end in range(self.regime_atr_bars, self.regime_atr_bars + hist + 1):
            c = closes_list[-needed + end - 1 : -needed + end - 1 + self.regime_atr_bars + 1]
            h = highs_list[-needed + end - 1 : -needed + end - 1 + self.regime_atr_bars + 1]
            lo = lows_list[-needed + end - 1 : -needed + end - 1 + self.regime_atr_bars + 1]
            if len(c) < self.regime_atr_bars + 1:
                continue
            a = self._wilder_atr(h, lo, c, self.regime_atr_bars)
            if not math.isnan(a):
                atr_series.append(a)

        if not atr_series:
            return "D", 0.0, 0.5

        current_atr = atr_series[-1]
        pct_rank = sum(1 for v in atr_series[:-1] if v < current_atr) / max(len(atr_series) - 1, 1)
        is_stable = pct_rank < self.regime_vol_threshold

        if is_bull and is_stable:
            return "A", 1.00, 1.00
        elif is_bull and not is_stable:
            return "B", 0.70, 0.70
        elif not is_bull and is_stable:
            return "C", 0.50, 1.00
        else:
            return "D", 0.00, 0.50

    # ── S13: BTC EMA200 Level Gate (soft suppress, no force-exit) ─────────────

    @staticmethod
    def _ema(values: list, period: int) -> float:
        """Compute EMA of the last `period` values. Returns NaN if insufficient data."""
        if len(values) < period:
            return float("nan")
        alpha = 2.0 / (period + 1)
        ema = values[-period]
        for v in values[-period + 1:]:
            ema = alpha * v + (1 - alpha) * ema
        return ema

    def s13_ok(self, btc_closes: deque) -> bool:
        """
        S13 — Clucha Bear Gate (BTC EMA200 level check).

        Returns True  (allow entry) if btc_close > EMA(200).
        Returns False (suppress)    if btc_close ≤ EMA(200) or insufficient history.

        SOFT suppress — does NOT force-exit open positions.
        Use as an ALTERNATIVE to G1, not in addition (both check EMA200 direction).
        """
        closes = list(btc_closes)
        if len(closes) < self.btc_ema200_bars:
            return False
        ema = self._ema(closes, self.btc_ema200_bars)
        if math.isnan(ema):
            return False
        return closes[-1] > ema

    # ── S14: BTC EMA200 Slope Gate (soft suppress, no force-exit) ─────────────

    def s14_ok(self, btc_closes: deque) -> bool:
        """
        S14 — EMA200 Slope Gate (BTC EMA200 momentum check).

        Returns True  if ema200[t] > ema200[t - slope_bars] (EMA rising).
        Returns False if EMA flat or declining, or insufficient history.

        SOFT suppress — does NOT force-exit open positions.
        Use as an ALTERNATIVE to G1 (tests trend momentum rather than level).
        """
        closes = list(btc_closes)
        needed = self.btc_ema200_bars + self.btc_ema200_slope_bars
        if len(closes) < needed:
            return False
        ema_now = self._ema(closes, self.btc_ema200_bars)
        ema_prev = self._ema(closes[: -self.btc_ema200_slope_bars], self.btc_ema200_bars)
        if math.isnan(ema_now) or math.isnan(ema_prev):
            return False
        return ema_now > ema_prev

    # ── G9-LIQ: Per-Entry Intraday Liquidity Gate ─────────────────────────────

    def g9_liq_ok(self, recent_closes: list, recent_volumes: list) -> bool:
        """
        G9-LIQ — Per-entry intraday liquidity check.

        Returns True if avg notional over last `liquidity_lookback_bars` bars
        is at least `stake_amount × liquidity_multiple`.

        recent_closes / recent_volumes: most recent last, at the signal timeframe.
        At least `liquidity_lookback_bars` bars must be provided.
        """
        k = self.liquidity_lookback_bars
        if len(recent_closes) < k or len(recent_volumes) < k:
            return False
        notionals = [recent_closes[-k + i] * recent_volumes[-k + i] for i in range(k)]
        avg_notional = sum(notionals) / k
        return avg_notional >= self.stake_amount * self.liquidity_multiple

    # ── RC1: Minimum Listing Age Filter ──────────────────────────────────────

    def rc1_ok(self, first_bar_ts: datetime, reference_date: datetime) -> bool:
        """
        RC1 — Minimum listing age filter.

        Returns True if the symbol has at least `min_history_months` months of
        history before `reference_date`.

        first_bar_ts:   datetime of the symbol's earliest bar (tz-aware UTC).
        reference_date: start of OOS window / live trade start (tz-aware UTC).
        """
        if self.min_history_months <= 0:
            return True
        # Approximate: 30.44 days per month
        cutoff = reference_date - timedelta(days=self.min_history_months * 30.44)
        return first_bar_ts <= cutoff

    # ── G2-HO: Carry Size Scaler ──────────────────────────────────────────────

    def g2_ho_mult(self, symbol: str, funding_history: list) -> float:
        """
        G2-HO — HO carry gate size multiplier.

        Returns a float multiplier to apply to position size:
          1.30× if carry is building in a moderate zone (favourable)
          0.70× if carry is crowded (≥ 80th percentile)
          1.00× otherwise (neutral)

        funding_history: list of recent funding rates, most recent last.
        Must have at least (carry_roll + carry_lag) values to compute.
        Stale data (fewer than carry_roll + carry_lag bars) → returns 1.0 (neutral).
        """
        needed = self.carry_roll + self.carry_lag
        if len(funding_history) < needed:
            return 1.0
        window = funding_history[-self.carry_roll :]
        current_rate = window[-1]
        lagged_rate = funding_history[-(self.carry_lag + 1)]

        sorted_window = sorted(window)
        n = len(sorted_window)
        pct_rank = sum(1 for v in sorted_window if v < current_rate) / n
        building = current_rate > lagged_rate

        if pct_rank >= self.carry_hi:
            return self.carry_dn          # crowded: reduce
        elif self.carry_lo <= pct_rank < self.carry_hi and building:
            return self.carry_up          # favourable carry building: increase
        else:
            return 1.0                    # neutral

    # ── VSCORE: Realised Volatility Size Scaler ───────────────────────────────

    def vscore(self, recent_closes: list) -> float:
        """
        VSCORE — Per-symbol realised-volatility size scaler.

        Returns a float in [0, 1.0]:
          rv ≤ vol_floor       → 1.0  (normal crypto vol, no penalty)
          rv = 2 × vol_floor   → 0.0  (crash regime → zero size)
          Linear interpolation between.

        recent_closes: list of close prices, most recent last.
        At least (vol_lookback_bars + 1) closes required; returns 1.0 otherwise.

        vol_floor = 1.50 (150%/yr annualised). Only penalises crash conditions.
        """
        n = self.vol_lookback_bars
        if len(recent_closes) < n + 1:
            return 1.0
        closes = recent_closes[-(n + 1):]
        # Log returns, annualised
        log_rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        if not log_rets:
            return 1.0
        mean_r = sum(log_rets) / len(log_rets)
        variance = sum((r - mean_r) ** 2 for r in log_rets) / len(log_rets)
        rv_annualised = math.sqrt(variance * 365 * 24)  # assumes 1h bars; caller scales for other TFs

        score = 1.0 - max(rv_annualised - self.vol_floor, 0.0) / self.vol_floor
        return max(min(score, 1.0), 0.0)

    # ── Convenience ───────────────────────────────────────────────────────────

    def all_entry_gates_ok(
        self,
        btc_closes: deque,
        symbol: str,
        avg_daily_vol_usdt: float,
        current_funding_rate: float,
        current_open_count: int,
    ) -> tuple[bool, str]:
        """
        Run all entry gates in canonical order.
        Returns (allowed: bool, blocked_by: str).
        blocked_by is empty string if allowed.
        """
        if not self.g1_ok(btc_closes):
            return False, "G1"
        if not self.g9_ok(symbol, avg_daily_vol_usdt):
            return False, "G9"
        if not self.g2_ok(symbol, current_funding_rate):
            return False, "G2"
        if not self.capacity_ok(current_open_count):
            return False, "MAX_OPEN"
        return True, ""
