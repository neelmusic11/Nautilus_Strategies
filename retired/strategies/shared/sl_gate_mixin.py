"""
shared/sl_gate_mixin.py — Gate mixin for Strategy League strategies.

Provides the 8 gates that were declared but not wired in the original SL ports:
  G2       — Funding crowding hard block (IS-calibrated threshold)
  S13      — BTC EMA200 level soft suppress
  S14      — BTC EMA200 slope soft suppress
  REG-V11  — 4-state BTC regime size scaler
  G9-LIQ   — Per-entry intraday liquidity check
  G2-HO    — Carry-based size scaler
  VSCORE   — Per-symbol realised-vol size scaler
  GAMMA    — IS-Sharpe per-symbol gate (stub — not yet implemented)

Usage:
  1. Strategy class inherits from SLGateMixin:
       class MyStrategy(SLGateMixin, Strategy): ...

  2. In on_start(), after BTC buffer init:
       self._sl_gates_init()

  3. In on_bar(), after G1/G9/RC1 but before entry:
       blocked, reason = self._sl_entry_blocked(canon)
       if blocked:
           return

  4. When computing position size:
       size_mult = self._sl_size_mult(canon)
       qty = base_qty * size_mult

Conventions:
  - Reads self.cfg.{gate}_enabled flags (already declared in every SL config)
  - Reads self._btc_closes deque (already maintained by every SL strategy)
  - Reads self._btc_highs / self._btc_lows deques (created by init if not present)
  - Reads self.cfg.g2_thresholds dict (passed by sl_backtest_run.py)
  - Reads self.cfg.db_path for funding rate loading
  - Per-symbol close/volume data accessed via the strategy's symbol state
"""
from __future__ import annotations

import bisect
import logging
import math
import sqlite3
import time
from collections import defaultdict, deque
from typing import Optional

log = logging.getLogger(__name__)

# How many funding bars to preload per symbol for G2-HO (carry_roll + carry_lag + margin)
_FUNDING_PRELOAD_BARS = 200

# P06 / F15.1: G2 funding-curve TTL — if the last successful load is older than
# this, the gate flips to fail-closed on the next check. 24h matches the worst
# tolerable staleness for 8h funding windows (three funding updates missed).
_SL_FUNDING_TTL_SECONDS = 24 * 3600


class SLGateMixin:
    """Mixin providing extended gate stack for all 11 Strategy League strategies."""

    # ── Initialisation (call from on_start) ──────────────────────────────────

    def _sl_gates_init(self) -> None:
        """
        Initialise data structures for extended gates.
        Call once at the end of on_start(), AFTER the BTC close buffer is created.
        Strategies may use _btc_closes, _btc_sma_buf, or _btc_1h — we auto-detect.

        G8 / F15.2 — idempotency guard: calling this after the first bar has
        been processed is almost always a bug (config hot-reload path, or
        accidental double-invocation). We warn loudly instead of silently
        re-seeding rolling state that would then be off-by-n-bars.
        """
        cfg = self.cfg  # type: ignore[attr-defined]

        # F15.2 late-call guard: _sl_reg_prev_close is the earliest flag that
        # flips non-None (on the first BTC bar), so it's a reliable sentinel.
        if getattr(self, "_sl_reg_prev_close", None) is not None:
            log.warning(
                "[SL-GATES] G8/F15.2: _sl_gates_init() called after bars have "
                "been processed — rolling state will be reset. This is almost "
                "always a bug; expect percentile-rank history to drift for "
                "~atr_hist bars while the deques refill."
            )

        # Auto-detect BTC close buffer name and create unified alias
        for attr in ("_btc_closes", "_btc_sma_buf", "_btc_1h"):
            buf = getattr(self, attr, None)
            if buf is not None:
                self._sl_btc_closes_ref = attr  # remember which attr to read
                break
        else:
            self._sl_btc_closes_ref = "_btc_closes"  # fallback

        # BTC OHLC buffers for REG-V11 (need highs/lows in addition to closes)
        # Most strategies only track closes; we add _btc_highs/_btc_lows
        if not hasattr(self, "_btc_highs"):
            maxlen = getattr(cfg, "btc_sma_bars", 4800) + 9000  # need ~8760 for ATR hist
            self._btc_highs: deque = deque(maxlen=maxlen)
            self._btc_lows: deque = deque(maxlen=maxlen)

        # Expand BTC closes buffer maxlen if needed for REG-V11. G8/F15.2:
        # build a NEW deque — never mutate `.maxlen` in place (CPython does
        # not support that anyway, but future readers shouldn't try).
        btc_closes = getattr(self, self._sl_btc_closes_ref, None)
        if btc_closes is not None:
            needed = getattr(cfg, "btc_sma_bars", 4800) + 9000
            if btc_closes.maxlen is not None and btc_closes.maxlen < needed:
                old = list(btc_closes)
                setattr(self, self._sl_btc_closes_ref, deque(old, maxlen=needed))

        # REG-V11 rolling state. G8 / F15.3: per-bar cost drops from
        # O(atr_hist=8760) to O(log n) by mirroring the ATR history in a
        # sorted list; percentile rank is then a single ``bisect_left``.
        self._sl_reg_sma_bars = getattr(cfg, "btc_sma_bars", 4800)
        self._sl_reg_atr_period = 168
        self._sl_reg_atr_hist_len = 8760
        self._sl_reg_sma_sum = 0.0
        self._sl_reg_prev_close: Optional[float] = None
        self._sl_reg_tr_deque: deque = deque(maxlen=self._sl_reg_atr_period)
        self._sl_reg_tr_sum = 0.0
        self._sl_reg_atr_hist: deque = deque(maxlen=self._sl_reg_atr_hist_len + 1)
        # F15.3 sorted mirror of _sl_reg_atr_hist — kept in sync by
        # ``_sl_on_btc_bar`` via bisect.insort and a remove() on the element
        # that falls out when the deque is at capacity.
        self._sl_reg_atr_sorted: list[float] = []

        # REG-V11 warmup visibility (2026-06-08). The regime classifier needs
        # ~365 days of BTC 1h history (atr_hist_len=8760) before it can leave the
        # most-defensive warmup state, and that history is fed only by live BTC
        # bars (preload does NOT seed it — see the seeding gap that silently
        # blocked all entries for ~a year). Until the regime is warm,
        # _sl_regime_state returns long_mult=0.0 → SIZE=0 → every entry blocked.
        # These fields turn that previously-SILENT no-trade into an operator-
        # visible warning + counter so it can never recur unnoticed.
        self._sl_reg_warmup_warned: bool = False
        self._sl_reg_warmup_block_count: int = 0

        # If closes deque already has pre-loaded bars, seed SMA sum
        if btc_closes is not None and len(btc_closes) > 0:
            existing = list(btc_closes)
            take = existing[-self._sl_reg_sma_bars:]
            self._sl_reg_sma_sum = sum(take)

        # Per-symbol funding history for G2/G2-HO (loaded from SQLite)
        self._sl_funding: dict[str, list[float]] = {}
        self._sl_funding_loaded = False
        # P06 / F15.1 — fail-closed state for G2 funding gate.
        self._sl_funding_loaded_at: float = 0.0          # monotonic seconds
        self._sl_funding_load_error: Optional[str] = None
        self._sl_g2_fail_closed_count: int = 0           # NUI / ops visibility
        self._sl_g2_load_failures: int = 0

        # Load funding rates if G2 or G2-HO enabled
        if getattr(cfg, "g2_enabled", False) or getattr(cfg, "g2_ho_enabled", False):
            self._sl_load_funding()

        log.info(
            "[SL-GATES] init: g2=%s s13=%s s14=%s reg=%s liq=%s ho=%s vs=%s gamma=%s  funding_syms=%d",
            getattr(cfg, "g2_enabled", False),
            getattr(cfg, "s13_enabled", False),
            getattr(cfg, "s14_enabled", False),
            getattr(cfg, "reg_v11_enabled", False),
            getattr(cfg, "g9_liq_enabled", False),
            getattr(cfg, "g2_ho_enabled", False),
            getattr(cfg, "vscore_enabled", False),
            getattr(cfg, "gamma_enabled", False),
            len(self._sl_funding),
        )

    def _sl_load_funding(self) -> None:
        """
        Load per-symbol funding rate history from SQLite for G2/G2-HO.

        P06 / F15.1 fail-closed contract:
          - Any failure records ``self._sl_funding_load_error`` (repr of the
            exception) and leaves ``self._sl_funding_loaded = False``.
          - On success, ``self._sl_funding_loaded_at`` is stamped with
            ``time.monotonic()`` and the error field is cleared.
          - ``_sl_g2_ok`` consults these fields and blocks entries when the
            gate is enabled but the curve is missing / stale. See
            ``audits/week1_critical_path/phase3_solutions/refactorings/
            P06_F15_1_g2_db_error.md``.
        """
        cfg = self.cfg  # type: ignore[attr-defined]
        db_path = getattr(cfg, "db_path", "")
        if not db_path:
            log.error(
                "[SL-GATES] P06/F15.1: No db_path configured — G2 will "
                "fail-closed for any symbol with a calibrated threshold. "
                "Set cfg.db_path to the funding-rate SQLite file to re-enable."
            )
            self._sl_funding_load_error = "no db_path configured"
            self._sl_g2_load_failures += 1
            return

        universe = getattr(cfg, "universe", ())
        if not universe:
            # No symbols to load — treat as a neutral no-op rather than a
            # failure; _sl_g2_ok will still fall through to "no calibration
            # → allow" for any symbol the strategy queries.
            self._sl_funding_loaded = True
            self._sl_funding_loaded_at = time.monotonic()
            self._sl_funding_load_error = None
            return

        try:
            con = sqlite3.connect(db_path)
            placeholders = ",".join("?" * len(universe))
            rows = con.execute(
                f"SELECT symbol, ts_ns, rate FROM funding_rates "
                f"WHERE symbol IN ({placeholders}) ORDER BY symbol, ts_ns",
                list(universe),
            ).fetchall()
            con.close()
        except Exception as exc:
            # P06: elevate to error level and record the failure for the gate
            # check. Do NOT reset self._sl_funding — a periodic reload may
            # recover, and keeping the last good curve bridges transient I/O.
            self._sl_funding_load_error = repr(exc)
            self._sl_g2_load_failures += 1
            log.error(
                "[SL-GATES] P06/F15.1: G2 funding-gate load FAILED: %s. "
                "Gate fails closed until next successful reload.",
                exc,
            )
            return

        by_sym: dict[str, list[tuple[int, float]]] = defaultdict(list)
        for sym, ts_ns, rate in rows:
            by_sym[sym].append((ts_ns, float(rate)))

        # Store as {symbol: [rate, rate, ...]} sorted by time
        for sym, entries in by_sym.items():
            entries.sort(key=lambda x: x[0])
            self._sl_funding[sym] = [r for _, r in entries]

        self._sl_funding_loaded = True
        self._sl_funding_loaded_at = time.monotonic()
        self._sl_funding_load_error = None
        log.info("[SL-GATES] Loaded funding for %d symbols (%d total rates)",
                 len(self._sl_funding), sum(len(v) for v in self._sl_funding.values()))

    def _sl_reload_funding(self) -> bool:
        """
        Strategy-callable reload hook (opt-in). Strategies that want periodic
        recovery from transient PG/SQLite failures can schedule this from a
        timer — e.g. ``self.clock.set_timer("g2_reload", interval=4h, ...)``.
        Returns True iff funding is loaded and fresh after the call.
        """
        self._sl_load_funding()
        return self._sl_funding_loaded and not self._sl_funding_stale()

    def _sl_funding_stale(self) -> bool:
        """True iff last successful load is older than the TTL."""
        if not self._sl_funding_loaded or self._sl_funding_loaded_at <= 0.0:
            return True
        return (time.monotonic() - self._sl_funding_loaded_at) > _SL_FUNDING_TTL_SECONDS

    @property
    def _sl_btc_closes(self) -> Optional[deque]:
        """Return the BTC closes buffer, regardless of which attr name the strategy uses."""
        return getattr(self, getattr(self, "_sl_btc_closes_ref", "_btc_closes"), None)

    # ── BTC bar hook (call from on_bar when processing BTC bars) ─────────────

    def _sl_on_btc_bar(self, high: float, low: float) -> None:
        """
        Call this when processing a BTC bar, to feed highs/lows for REG-V11
        and advance the rolling regime state (SMA sum, TR deque, ATR history).
        BTC close is already appended to self._btc_closes by the strategy.
        """
        if hasattr(self, "_btc_highs"):
            self._btc_highs.append(high)
            self._btc_lows.append(low)

        closes = self._sl_btc_closes
        if closes is None or len(closes) == 0:
            return
        close = closes[-1]

        # ── Rolling SMA of the last sma_bars closes ──
        sma_bars = self._sl_reg_sma_bars
        if len(closes) > sma_bars:
            # closes[-sma_bars-1] is the value that just fell out of the window
            self._sl_reg_sma_sum += close - closes[-sma_bars - 1]
        else:
            self._sl_reg_sma_sum += close

        # ── Rolling TR (168-bar running sum) and ATR history deque ──
        prev_close = self._sl_reg_prev_close
        if prev_close is not None:
            tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
            tr_deque = self._sl_reg_tr_deque
            atr_period = self._sl_reg_atr_period
            if len(tr_deque) == atr_period:
                # oldest TR about to be popped on append — subtract before append
                self._sl_reg_tr_sum -= tr_deque[0]
            tr_deque.append(tr)
            self._sl_reg_tr_sum += tr
            if len(tr_deque) == atr_period:
                # G8 / F15.3: maintain sorted mirror for O(log n) percentile.
                # If the deque is at capacity, append() will evict the oldest
                # element — remove that value from the sorted list BEFORE the
                # append so the mirror stays in lockstep.
                atr_hist = self._sl_reg_atr_hist
                sorted_mirror = self._sl_reg_atr_sorted
                if len(atr_hist) == atr_hist.maxlen:
                    evicted = atr_hist[0]
                    idx = bisect.bisect_left(sorted_mirror, evicted)
                    del sorted_mirror[idx]
                new_atr = self._sl_reg_tr_sum / atr_period
                atr_hist.append(new_atr)
                bisect.insort(sorted_mirror, new_atr)
        self._sl_reg_prev_close = close

    # ── Entry block gates (return True if blocked) ───────────────────────────

    def _sl_entry_blocked(self, canon: str) -> tuple[bool, str]:
        """
        Check extended entry gates. Returns (blocked: bool, reason: str).
        Call AFTER the existing G1/G9/RC1 checks in the strategy's on_bar().
        """
        cfg = self.cfg  # type: ignore[attr-defined]

        # S13: BTC EMA200 level (soft suppress, no force-exit)
        if getattr(cfg, "s13_enabled", False):
            if not self._sl_s13_ok():
                return True, "S13"

        # S14: BTC EMA200 slope (soft suppress, no force-exit)
        if getattr(cfg, "s14_enabled", False):
            if not self._sl_s14_ok():
                return True, "S14"

        # G2: Funding crowding hard block
        if getattr(cfg, "g2_enabled", False):
            if not self._sl_g2_ok(canon):
                return True, "G2"

        # G9-LIQ: Per-entry intraday liquidity
        if getattr(cfg, "g9_liq_enabled", False):
            if not self._sl_g9_liq_ok(canon):
                return True, "G9-LIQ"

        # GAMMA: IS-Sharpe per-symbol gate (stub)
        if getattr(cfg, "gamma_enabled", False):
            pass  # Not yet implemented — requires IS simulation per symbol

        # Guard: if any scaler gate would zero the size, block entry.
        # REG-V11 state D returns long_mult=0 (flat in bear+chaotic);
        # VSCORE can clamp to 0 for very high realised vol.
        if self._sl_size_mult(canon) <= 0.0:
            return True, "SIZE=0"

        return False, ""

    def _sl_size_mult(self, canon: str) -> float:
        """
        Compute combined size multiplier from scaler gates.
        Returns a float in (0, 1.3]. Multiply base position size by this.
        """
        cfg = self.cfg  # type: ignore[attr-defined]
        mult = 1.0

        # REG-V11: 4-state regime scaler
        if getattr(cfg, "reg_v11_enabled", False):
            _, long_mult, _ = self._sl_regime_state()
            mult *= long_mult

        # G2-HO: Carry size scaler
        if getattr(cfg, "g2_ho_enabled", False):
            mult *= self._sl_g2_ho_mult(canon)

        # VSCORE: Per-symbol vol scaler
        if getattr(cfg, "vscore_enabled", False):
            mult *= self._sl_vscore(canon)

        return mult

    # ── Individual gate implementations ──────────────────────────────────────

    def _sl_s13_ok(self) -> bool:
        """BTC EMA200 level check. True = entry allowed."""
        btc_closes = self._sl_btc_closes
        if btc_closes is None or len(btc_closes) < 200:
            return False
        closes = list(btc_closes)
        alpha = 2.0 / 201.0
        ema = closes[-200]
        for v in closes[-199:]:
            ema = alpha * v + (1 - alpha) * ema
        return closes[-1] > ema

    def _sl_s14_ok(self) -> bool:
        """BTC EMA200 slope check (24-bar lookback). True = slope positive."""
        btc_closes = self._sl_btc_closes
        if btc_closes is None or len(btc_closes) < 224:
            return False
        closes = list(btc_closes)
        alpha = 2.0 / 201.0

        def _ema(seq: list) -> float:
            e = seq[0]
            for v in seq[1:]:
                e = alpha * v + (1 - alpha) * e
            return e

        ema_now = _ema(closes[-200:])
        ema_prev = _ema(closes[-224:-24])
        return ema_now > ema_prev

    def _sl_g2_ok(self, canon: str) -> bool:
        """
        Funding crowding check. True = entry allowed.

        P06 / F15.1 fail-closed semantics:
          - If the symbol has no calibrated threshold, the gate is N/A and we
            allow (unchanged — "gate not calibrated for this symbol").
          - If a threshold IS calibrated but the funding curve is missing,
            stale, or the last load raised, the gate **blocks the entry**
            and records a counter. Previous behaviour silently allowed
            entries, which was fail-open at the risk boundary.
          - Rollback: set ``cfg.g2_fail_mode = "open"`` to restore the old
            behaviour (default is ``"closed"``). See proposal §5.
        """
        cfg = self.cfg  # type: ignore[attr-defined]
        thresholds = getattr(cfg, "g2_thresholds", {})
        threshold = thresholds.get(canon)
        if threshold is None:
            return True  # No calibration data → gate N/A, allow

        fail_mode = str(getattr(cfg, "g2_fail_mode", "closed")).lower()
        funding = self._sl_funding.get(canon, [])

        # Fail-closed guard: fire only when a threshold exists for this symbol
        # AND the funding data is missing, errored, or stale. We keep the
        # "threshold is None → allow" branch above untouched so strategies
        # with partial calibration aren't needlessly blocked.
        data_missing = not funding
        data_stale = self._sl_funding_stale()
        load_failed = self._sl_funding_load_error is not None

        if data_missing or data_stale or load_failed:
            if fail_mode == "open":
                # Explicit rollback mode — restore pre-P06 behaviour.
                return True
            self._sl_g2_fail_closed_count += 1
            log.warning(
                "[SL-GATES] P06/F15.1: G2 fail-closed for %s "
                "(missing=%s stale=%s last_error=%s)",
                canon, data_missing, data_stale,
                self._sl_funding_load_error or "None",
            )
            return False

        # Healthy path — use the most recent funding rate. (The runner
        # calibrates thresholds on IS only; using funding[-1] preserves the
        # original backtest semantics.)
        current_rate = funding[-1]
        return current_rate <= threshold

    def _sl_g9_liq_ok(self, canon: str) -> bool:
        """Per-entry 5-bar intraday liquidity check. True = sufficient."""
        # Access per-symbol state to get recent close*volume
        sym_states = getattr(self, "_sym", None) or getattr(self, "_s", None)
        if sym_states is None:
            return True
        st = sym_states.get(canon)
        if st is None:
            return True

        # Try to find the vol_not / vol_notional deque
        vol_not = getattr(st, "vol_not", None) or getattr(st, "vol_notional", None)
        if vol_not is None or len(vol_not) < 5:
            return True  # Insufficient data → allow (conservative for new symbols)

        cfg = self.cfg  # type: ignore[attr-defined]
        stake = getattr(cfg, "initial_equity", 10_000.0) / getattr(cfg, "max_open_trades", 10)
        liq_mult = getattr(self.cfg, "g9_liq_mult", 10.0)
        avg_notional = sum(list(vol_not)[-5:]) / 5.0
        return avg_notional >= stake * liq_mult

    def _sl_regime_state(self) -> tuple[str, float, float]:
        """
        REG-V11: 4-state BTC regime classifier.
        Returns (state, long_mult, short_mult).

        Semantics preserved from the original: trend = close > SMA(sma_bars);
        vol = percentile rank of the current 168-bar mean-of-TR among the last
        atr_hist+1 values. Implementation uses rolling state maintained in
        _sl_on_btc_bar — O(atr_hist) per call vs. original O(atr_bars * atr_hist).
        """
        closes = self._sl_btc_closes
        if closes is None:
            self._sl_reg_warn_warmup(0, 0)
            return "D", 0.0, 0.5

        sma_bars = self._sl_reg_sma_bars
        if len(closes) < sma_bars:
            self._sl_reg_warn_warmup(len(closes), 0)
            return "D", 0.0, 0.5

        atr_hist = self._sl_reg_atr_hist
        if len(atr_hist) < self._sl_reg_atr_hist_len + 1:
            self._sl_reg_warn_warmup(len(closes), len(atr_hist))
            return "D", 0.0, 0.5

        # Trend
        sma = self._sl_reg_sma_sum / sma_bars
        is_bull = closes[-1] > sma

        # Vol: percentile rank of current ATR in prior history.
        # G8 / F15.3: use the sorted mirror for O(log n) rank instead of a
        # linear scan of up to 8760 elements per bar. ``bisect_left`` counts
        # strictly-less values, which is bit-identical to the old loop
        # (duplicates of ``current_atr`` shouldn't count, and they don't here
        # because bisect_left returns the leftmost insertion point).
        current_atr = atr_hist[-1]
        sorted_mirror = self._sl_reg_atr_sorted
        count_less = bisect.bisect_left(sorted_mirror, current_atr)
        last_idx = len(atr_hist) - 1
        pct_rank = count_less / max(last_idx, 1)
        is_stable = pct_rank < getattr(self.cfg, "regime_vol_threshold", 0.40)

        if is_bull and is_stable:
            return "A", 1.00, 1.00
        elif is_bull:
            return "B", 0.70, 0.70
        elif is_stable:
            return "C", 0.50, 1.00
        else:
            return "D", 0.00, 0.50

    def _sl_reg_warn_warmup(self, n_closes: int, n_atr_hist: int) -> None:
        """Make the REG-V11 warmup no-trade VISIBLE (2026-06-08).

        REG-V11 returns the most-defensive regime (long size ×0 → every entry
        blocked with SIZE=0) until its volatility history is warm. That history
        is fed only by live BTC bars and needs ~365 days (atr_hist_len) to fill,
        so a freshly-started strategy with this gate ON silently stops trading
        for up to a year. This logs that condition loudly the first time it
        blocks, and counts every block for NUI/ops visibility, so the silent
        no-trade can never recur unnoticed.
        """
        self._sl_reg_warmup_block_count += 1
        if self._sl_reg_warmup_warned:
            return
        self._sl_reg_warmup_warned = True
        need_sma = self._sl_reg_sma_bars
        need_atr = self._sl_reg_atr_hist_len + 1
        log.warning(
            "REG-V11 regime size-scaler is enabled but its history is not warm "
            "(have %d of %d BTC trend bars and %d of %d volatility bars). Until "
            "it warms it reports the most-defensive regime and BLOCKS ALL ENTRIES "
            "(size x0). The volatility history needs about 365 days of BTC 1h bars "
            "and is built only from live bars (it is not seeded from preloaded "
            "history), so this strategy will not trade until that much uptime "
            "accrues. To trade now, set reg_v11_enabled: false; to use REG-V11, "
            "backfill 365 days of BTC 1h candles and seed the regime history at "
            "boot.",
            n_closes, need_sma, n_atr_hist, need_atr,
        )

    @staticmethod
    def _sl_wilder_atr(highs: list, lows: list, closes: list, period: int) -> float:
        n = len(closes)
        if n < period + 1:
            return float("nan")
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

    def _sl_g2_ho_mult(self, canon: str) -> float:
        """G2-HO carry size scaler. Returns 0.7/1.0/1.3."""
        funding = self._sl_funding.get(canon, [])
        carry_roll = getattr(self.cfg, "carry_roll", 168)
        carry_lag = 8  # Binance funding API constant, not user-tunable
        needed = carry_roll + carry_lag
        if len(funding) < needed:
            return 1.0

        window = funding[-carry_roll:]
        current_rate = window[-1]
        lagged_rate = funding[-(carry_lag + 1)]
        sorted_window = sorted(window)
        n = len(sorted_window)
        pct_rank = sum(1 for v in sorted_window if v < current_rate) / n
        building = current_rate > lagged_rate

        carry_lo = getattr(self.cfg, "carry_lo", 0.40)
        carry_hi = getattr(self.cfg, "carry_hi", 0.80)
        carry_up = getattr(self.cfg, "carry_up", 1.30)
        carry_dn = getattr(self.cfg, "carry_dn", 0.70)

        if pct_rank >= carry_hi:
            return carry_dn
        elif carry_lo <= pct_rank < carry_hi and building:
            return carry_up
        else:
            return 1.0

    def _sl_observe_close(self, canon: str, close: float) -> None:
        """Called every bar to feed close into mixin state.

        No-op when vscore_enabled=False (the default). When vscore is enabled,
        _sl_vscore() reads closes via the strategy's own _sym/_s state directly,
        so no separate mixin buffer is needed here.
        """

    def _sl_vscore(self, canon: str) -> float:
        """VSCORE: Per-symbol realised-vol size scaler. Returns 0.0-1.0."""
        # Access per-symbol closes from the symbol state
        sym_states = getattr(self, "_sym", None) or getattr(self, "_s", None)
        if sym_states is None:
            return 1.0
        st = sym_states.get(canon)
        if st is None:
            return 1.0

        # VSCORE needs close history; see fallback below.
        closes_buf = getattr(st, "closes", None)

        # For VSCORE we need close prices, not notionals.
        # Most strategies don't keep a separate closes deque.
        # We can approximate from the last 91 notional values if we have volume too.
        # But a cleaner approach: check if strategy tracks closes directly.
        if closes_buf is not None and len(closes_buf) >= 91:
            closes = list(closes_buf)[-91:]
        else:
            # Fallback: VSCORE not computable without close history → neutral
            return 1.0

        vol_floor = 1.50
        log_rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
                    if closes[i - 1] > 0 and closes[i] > 0]
        if not log_rets:
            return 1.0
        mean_r = sum(log_rets) / len(log_rets)
        variance = sum((r - mean_r) ** 2 for r in log_rets) / len(log_rets)
        # Annualise based on bar frequency (approximate)
        bars_per_year = 365 * 24 * 12  # 5m only — update if enabling vscore on non-5m strategy
        rv = math.sqrt(variance * bars_per_year)

        score = 1.0 - max(rv - vol_floor, 0.0) / vol_floor
        return max(min(score, 1.0), 0.0)
