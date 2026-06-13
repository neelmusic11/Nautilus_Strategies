"""SLGateService — composed-service extraction of SLGateMixin.

Faithful 1:1 extraction of ``strategies/shared/sl_gate_mixin.py`` (the SL gate
stack: G2 funding crowding, S13/S14 BTC-EMA200, REG-V11 4-state regime scaler,
G9-LIQ, G2-HO carry scaler, VSCORE, GAMMA stub). Held by composition instead of
inherited via the 4-mixin MRO.

Composed form: the strategy holds ``self._sl_gate = SLGateService(strategy=self,
cfg=config)``. The service needs the strategy reference because every gate that
the mixin implemented reads strategy-side state through ``self`` — the BTC close
buffer (``_btc_closes`` / ``_btc_sma_buf`` / ``_btc_1h``, auto-detected), the
per-symbol state (``_sym`` / ``_s``) for G9-LIQ and VSCORE, and ``self.cfg`` for
the gate-enabled flags + thresholds. The mixin's own rolling REG-V11 state
(SMA sum, TR deque, ATR history + its sorted mirror, funding tables, warmup
counters) lives on the SERVICE instance now, NOT on the strategy.

Parity-critical invariants preserved EXACTLY from the mixin:
  * REG-V11 regime logic (trend = close > SMA(sma_bars); vol = bisect percentile
    rank of the 168-bar mean-TR among the last atr_hist+1 values).
  * the 8761-bar ATR-history warmup -> returns the most-defensive regime
    ("D", long_mult=0.0, short_mult=0.5) until warm, with the operator-visible
    warning + block counter (the 2026-06-08 silent-no-trade fix).
  * size-mult composition (REG-V11 * G2-HO * VSCORE), entry-block gates, the
    BTC-bar observe path (highs/lows append + SMA/TR/ATR roll), and the
    fail-closed G2 funding contract (P06/F15.1).
  * the auto-detect of the strategy's BTC close-buffer attr name (G8/F15.2).

S5 (the first consumer) calls a small subset: ``init_gates`` (= mixin
``_sl_gates_init``), ``on_btc_bar(high, low)`` (= ``_sl_on_btc_bar``),
``entry_blocked(canon)`` (= ``_sl_entry_blocked``), and ``size_mult(canon)``
(= ``_sl_size_mult``). The strategy keeps thin shims under the exact mixin
method names (``_sl_gates_init`` / ``_sl_on_btc_bar`` / ``_sl_entry_blocked`` /
``_sl_size_mult``) plus the ``_sl_current_bar_ts_ns`` attribute it sets on
itself, so the migration stays strategy-local and byte-identical.

Logger name kept (``strategies.shared.sl_gate_mixin``) so emitted lines are
byte-identical to v1.
"""
from __future__ import annotations

import bisect
import logging
import math
import sqlite3
import time
from collections import defaultdict, deque
from typing import Any, Optional

log = logging.getLogger("strategies.shared.sl_gate_mixin")
# NB: keep the mixin's logger name so emitted lines are byte-identical to v1.

# How many funding bars to preload per symbol for G2-HO (carry_roll + carry_lag + margin)
_FUNDING_PRELOAD_BARS = 200

# P06 / F15.1: G2 funding-curve TTL — if the last successful load is older than
# this, the gate flips to fail-closed on the next check. 24h matches the worst
# tolerable staleness for 8h funding windows (three funding updates missed).
_SL_FUNDING_TTL_SECONDS = 24 * 3600


class SLGateService:
    """SL extended gate stack, held by composition.

    Mirrors ``SLGateMixin`` method-for-method. ``strategy`` is the owning
    Strategy instance (for the BTC close buffer / per-symbol ``_sym`` state);
    ``cfg`` is the strategy's StrategyConfig (gate-enabled flags + thresholds).

    All of the mixin's ``self.foo`` reads route through ``self._s`` (the
    strategy) for the strategy-owned buffers, and ``self._cfg`` for config —
    every other ``self.*`` was rolling state owned by the gate logic and now
    lives on this service instance.
    """

    def __init__(self, strategy: Any, cfg: Any) -> None:
        self._s = strategy
        self._cfg = cfg

    # ── Initialisation (call from on_start) ──────────────────────────────────

    def init_gates(self) -> None:
        """Initialise data structures for extended gates. Mirrors
        ``SLGateMixin._sl_gates_init`` exactly.

        Call once at the end of on_start(), AFTER the BTC close buffer is
        created on the strategy. Strategies may use ``_btc_closes``,
        ``_btc_sma_buf``, or ``_btc_1h`` — we auto-detect on the strategy ref.

        G8 / F15.2 — idempotency guard: calling this after the first bar has
        been processed is almost always a bug; we warn loudly instead of
        silently re-seeding rolling state that would then be off-by-n-bars.
        """
        cfg = self._cfg

        # F15.2 late-call guard: _sl_reg_prev_close is the earliest flag that
        # flips non-None (on the first BTC bar), so it's a reliable sentinel.
        if getattr(self, "_sl_reg_prev_close", None) is not None:
            log.warning(
                "[SL-GATES] G8/F15.2: _sl_gates_init() called after bars have "
                "been processed — rolling state will be reset. This is almost "
                "always a bug; expect percentile-rank history to drift for "
                "~atr_hist bars while the deques refill."
            )

        # Auto-detect BTC close buffer name (on the STRATEGY) and remember it.
        for attr in ("_btc_closes", "_btc_sma_buf", "_btc_1h"):
            buf = getattr(self._s, attr, None)
            if buf is not None:
                self._sl_btc_closes_ref = attr  # remember which attr to read
                break
        else:
            self._sl_btc_closes_ref = "_btc_closes"  # fallback

        # BTC OHLC buffers for REG-V11 (need highs/lows in addition to closes).
        # Most strategies only track closes; we add _btc_highs/_btc_lows ON THE
        # STRATEGY (the mixin put them on self == the strategy).
        if not hasattr(self._s, "_btc_highs"):
            maxlen = getattr(cfg, "btc_sma_bars", 4800) + 9000  # need ~8760 for ATR hist
            self._s._btc_highs = deque(maxlen=maxlen)
            self._s._btc_lows = deque(maxlen=maxlen)

        # Expand BTC closes buffer maxlen if needed for REG-V11. G8/F15.2:
        # build a NEW deque — never mutate `.maxlen` in place.
        btc_closes = getattr(self._s, self._sl_btc_closes_ref, None)
        if btc_closes is not None:
            needed = getattr(cfg, "btc_sma_bars", 4800) + 9000
            if btc_closes.maxlen is not None and btc_closes.maxlen < needed:
                old = list(btc_closes)
                setattr(self._s, self._sl_btc_closes_ref, deque(old, maxlen=needed))

        # REG-V11 rolling state (now on the SERVICE).
        self._sl_reg_sma_bars = getattr(cfg, "btc_sma_bars", 4800)
        self._sl_reg_atr_period = 168
        self._sl_reg_atr_hist_len = 8760
        self._sl_reg_sma_sum = 0.0
        self._sl_reg_prev_close: Optional[float] = None
        self._sl_reg_tr_deque: deque = deque(maxlen=self._sl_reg_atr_period)
        self._sl_reg_tr_sum = 0.0
        self._sl_reg_atr_hist: deque = deque(maxlen=self._sl_reg_atr_hist_len + 1)
        self._sl_reg_atr_sorted: list[float] = []

        # REG-V11 warmup visibility (2026-06-08).
        self._sl_reg_warmup_warned: bool = False
        self._sl_reg_warmup_block_count: int = 0

        # If closes deque already has pre-loaded bars, seed SMA sum.
        if btc_closes is not None and len(btc_closes) > 0:
            existing = list(btc_closes)
            take = existing[-self._sl_reg_sma_bars:]
            self._sl_reg_sma_sum = sum(take)

        # Per-symbol funding history for G2/G2-HO (loaded from SQLite).
        self._sl_funding: dict[str, list[float]] = {}
        self._sl_funding_loaded = False
        self._sl_funding_loaded_at: float = 0.0          # monotonic seconds
        self._sl_funding_load_error: Optional[str] = None
        self._sl_g2_fail_closed_count: int = 0           # NUI / ops visibility
        self._sl_g2_load_failures: int = 0

        # Load funding rates if G2 or G2-HO enabled.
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
        """Load per-symbol funding rate history from SQLite for G2/G2-HO.
        Mirrors ``SLGateMixin._sl_load_funding`` (P06/F15.1 fail-closed)."""
        cfg = self._cfg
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

        for sym, entries in by_sym.items():
            entries.sort(key=lambda x: x[0])
            self._sl_funding[sym] = [r for _, r in entries]

        self._sl_funding_loaded = True
        self._sl_funding_loaded_at = time.monotonic()
        self._sl_funding_load_error = None
        log.info("[SL-GATES] Loaded funding for %d symbols (%d total rates)",
                 len(self._sl_funding), sum(len(v) for v in self._sl_funding.values()))

    def _sl_reload_funding(self) -> bool:
        """Strategy-callable reload hook (opt-in)."""
        self._sl_load_funding()
        return self._sl_funding_loaded and not self._sl_funding_stale()

    def _sl_funding_stale(self) -> bool:
        """True iff last successful load is older than the TTL."""
        if not self._sl_funding_loaded or self._sl_funding_loaded_at <= 0.0:
            return True
        return (time.monotonic() - self._sl_funding_loaded_at) > _SL_FUNDING_TTL_SECONDS

    @property
    def _sl_btc_closes(self) -> Optional[deque]:
        """Return the BTC closes buffer from the strategy, regardless of which
        attr name the strategy uses."""
        return getattr(self._s, getattr(self, "_sl_btc_closes_ref", "_btc_closes"), None)

    # ── BTC bar hook (call from on_bar when processing BTC bars) ─────────────

    def on_btc_bar(self, high: float, low: float) -> None:
        """Feed a BTC bar's highs/lows for REG-V11 and advance the rolling
        regime state. Mirrors ``SLGateMixin._sl_on_btc_bar`` exactly.

        BTC close is already appended to the strategy's BTC buffer by the
        strategy before this is called.
        """
        if hasattr(self._s, "_btc_highs"):
            self._s._btc_highs.append(high)
            self._s._btc_lows.append(low)

        closes = self._sl_btc_closes
        if closes is None or len(closes) == 0:
            return
        close = closes[-1]

        # ── Rolling SMA of the last sma_bars closes ──
        sma_bars = self._sl_reg_sma_bars
        if len(closes) > sma_bars:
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
                self._sl_reg_tr_sum -= tr_deque[0]
            tr_deque.append(tr)
            self._sl_reg_tr_sum += tr
            if len(tr_deque) == atr_period:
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

    def entry_blocked(self, canon: str) -> tuple[bool, str]:
        """Check extended entry gates. Returns (blocked, reason).
        Mirrors ``SLGateMixin._sl_entry_blocked``."""
        cfg = self._cfg

        if getattr(cfg, "s13_enabled", False):
            if not self._sl_s13_ok():
                return True, "S13"

        if getattr(cfg, "s14_enabled", False):
            if not self._sl_s14_ok():
                return True, "S14"

        if getattr(cfg, "g2_enabled", False):
            if not self._sl_g2_ok(canon):
                return True, "G2"

        if getattr(cfg, "g9_liq_enabled", False):
            if not self._sl_g9_liq_ok(canon):
                return True, "G9-LIQ"

        if getattr(cfg, "gamma_enabled", False):
            pass  # Not yet implemented — requires IS simulation per symbol

        if self.size_mult(canon) <= 0.0:
            return True, "SIZE=0"

        return False, ""

    def size_mult(self, canon: str) -> float:
        """Combined size multiplier from scaler gates. Mirrors
        ``SLGateMixin._sl_size_mult``. Returns a float in (0, 1.3]."""
        cfg = self._cfg
        mult = 1.0

        if getattr(cfg, "reg_v11_enabled", False):
            _, long_mult, _ = self._sl_regime_state()
            mult *= long_mult

        if getattr(cfg, "g2_ho_enabled", False):
            mult *= self._sl_g2_ho_mult(canon)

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
        """Funding crowding check. True = entry allowed.
        Mirrors ``SLGateMixin._sl_g2_ok`` (P06/F15.1 fail-closed)."""
        cfg = self._cfg
        thresholds = getattr(cfg, "g2_thresholds", {})
        threshold = thresholds.get(canon)
        if threshold is None:
            return True  # No calibration data → gate N/A, allow

        fail_mode = str(getattr(cfg, "g2_fail_mode", "closed")).lower()
        funding = self._sl_funding.get(canon, [])

        data_missing = not funding
        data_stale = self._sl_funding_stale()
        load_failed = self._sl_funding_load_error is not None

        if data_missing or data_stale or load_failed:
            if fail_mode == "open":
                return True
            self._sl_g2_fail_closed_count += 1
            log.warning(
                "[SL-GATES] P06/F15.1: G2 fail-closed for %s "
                "(missing=%s stale=%s last_error=%s)",
                canon, data_missing, data_stale,
                self._sl_funding_load_error or "None",
            )
            return False

        current_rate = funding[-1]
        return current_rate <= threshold

    def _sl_g9_liq_ok(self, canon: str) -> bool:
        """Per-entry 5-bar intraday liquidity check. True = sufficient."""
        sym_states = getattr(self._s, "_sym", None) or getattr(self._s, "_s", None)
        if sym_states is None:
            return True
        st = sym_states.get(canon)
        if st is None:
            return True

        vol_not = getattr(st, "vol_not", None) or getattr(st, "vol_notional", None)
        if vol_not is None or len(vol_not) < 5:
            return True  # Insufficient data → allow (conservative for new symbols)

        cfg = self._cfg
        stake = getattr(cfg, "initial_equity", 10_000.0) / getattr(cfg, "max_open_trades", 10)
        liq_mult = getattr(cfg, "g9_liq_mult", 10.0)
        avg_notional = sum(list(vol_not)[-5:]) / 5.0
        return avg_notional >= stake * liq_mult

    def _sl_regime_state(self) -> tuple[str, float, float]:
        """REG-V11: 4-state BTC regime classifier. Returns (state, long_mult,
        short_mult). Mirrors ``SLGateMixin._sl_regime_state``."""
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

        sma = self._sl_reg_sma_sum / sma_bars
        is_bull = closes[-1] > sma

        current_atr = atr_hist[-1]
        sorted_mirror = self._sl_reg_atr_sorted
        count_less = bisect.bisect_left(sorted_mirror, current_atr)
        last_idx = len(atr_hist) - 1
        pct_rank = count_less / max(last_idx, 1)
        is_stable = pct_rank < getattr(self._cfg, "regime_vol_threshold", 0.40)

        if is_bull and is_stable:
            return "A", 1.00, 1.00
        elif is_bull:
            return "B", 0.70, 0.70
        elif is_stable:
            return "C", 0.50, 1.00
        else:
            return "D", 0.00, 0.50

    def _sl_reg_warn_warmup(self, n_closes: int, n_atr_hist: int) -> None:
        """Make the REG-V11 warmup no-trade VISIBLE (2026-06-08). Mirrors
        ``SLGateMixin._sl_reg_warn_warmup``."""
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
        carry_roll = getattr(self._cfg, "carry_roll", 168)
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

        carry_lo = getattr(self._cfg, "carry_lo", 0.40)
        carry_hi = getattr(self._cfg, "carry_hi", 0.80)
        carry_up = getattr(self._cfg, "carry_up", 1.30)
        carry_dn = getattr(self._cfg, "carry_dn", 0.70)

        if pct_rank >= carry_hi:
            return carry_dn
        elif carry_lo <= pct_rank < carry_hi and building:
            return carry_up
        else:
            return 1.0

    def _sl_observe_close(self, canon: str, close: float) -> None:
        """Called every bar to feed close into gate state. No-op when
        vscore_enabled=False (the default) — mirrors the mixin."""

    def _sl_vscore(self, canon: str) -> float:
        """VSCORE: Per-symbol realised-vol size scaler. Returns 0.0-1.0."""
        sym_states = getattr(self._s, "_sym", None) or getattr(self._s, "_s", None)
        if sym_states is None:
            return 1.0
        st = sym_states.get(canon)
        if st is None:
            return 1.0

        closes_buf = getattr(st, "closes", None)

        if closes_buf is not None and len(closes_buf) >= 91:
            closes = list(closes_buf)[-91:]
        else:
            return 1.0

        vol_floor = 1.50
        log_rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
                    if closes[i - 1] > 0 and closes[i] > 0]
        if not log_rets:
            return 1.0
        mean_r = sum(log_rets) / len(log_rets)
        variance = sum((r - mean_r) ** 2 for r in log_rets) / len(log_rets)
        bars_per_year = 365 * 24 * 12  # 5m only — update if enabling vscore on non-5m strategy
        rv = math.sqrt(variance * bars_per_year)

        score = 1.0 - max(rv - vol_floor, 0.0) / vol_floor
        return max(min(score, 1.0), 0.0)
