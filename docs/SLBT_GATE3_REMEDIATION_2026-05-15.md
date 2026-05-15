# SLBT Gate-3 Remediation Plan — Adversarial Findings

_Authored: 2026-05-15. Scope: all 5 SLBT ports (SL-05, SL-06, SL-08, SL-11, SL-16). Lens: senior dev + quant-finance, treating "tests pass" as necessary-but-insufficient for live capital._

---

## 0. Executive Summary

Five strategies are in flight. Two are tagged `slbt-port-*-done` (SL-08, SL-11) and look "complete" by the unit-test bar. None are actually production-ready. The adversarial review surfaced:

- **14 cross-cutting issues** that affect every port (sizing, fills, restart state, funding, risk asymmetry, silent error suppression)
- **5-10 per-strategy specific issues** ranging from algorithmic correctness drift to operational hazards
- **The unit-test suites cover algebra and wiring; they do not cover the production envelope** — order lifecycle, slippage, partial fills, restart races, funding accounting, statistical robustness, concurrency

The G3 wire-ups (live equity, NT-cache pos count, startup gate, G1/G9/RC1, order routing skeleton, hard-floor stop) closed the worst of the C1-review findings on SL-11 and were preemptively baked into SL-08. They do **not** address the new findings below.

**Recommended path:** Phase G4 cross-cutting fixes BEFORE porting SL-05/SL-16/SL-06 so each new port inherits a remediated baseline. Phase G5 per-strategy specifics layer on top.

**Critical (money-losing) verdict:**
- SL-08 and SL-11 are NOT promotable to live capital today
- Paper-mode + dry_run are safe for observability while fixes land
- SL-16 paper-trade 21-day soak as per the brief is the right gating mechanism for any forward progress

---

## 1. Cross-Cutting Findings

These apply to ALL 5 ports (current + planned). Numbered CX-1 through CX-14 by the priority/severity of the loss they enable.

### CX-1 — Position sizing frozen to `cfg.initial_equity` placeholder

**Where:** `S5/.../ElliotV5HO_30m_NT.py:_open_position`, `S4/.../RalliV1_NT.py:_open_position`.
**Symptom:** `qty_usdt = (cfg.initial_equity / cfg.max_open_trades) * (1 - fee)`. The constant `initial_equity` is a YAML placeholder; it never reflects actual book equity.
**Failure mode:** strategy up 50% sizes at the same dollar amount; strategy down 50% still sizes at full dollar amount it can no longer fund. Kelly fraction implied by SLBT is silently violated. Daily-kill uses live equity (G3.T1) but sizing doesn't — asymmetric instrument.
**Fix:** `qty_usdt = (get_strategy_equity(self) / max_open_trades) * (1 - fee)`. Already imported.

### CX-2 — Hard-floor stop strictly dominates strategy stoploss

**Where:** Every port's `_open_position` + `cfg.stoploss` vs `cfg.hard_floor_pct`.
**Symptom:** SL-08 has `stoploss=0.30` + `hard_floor_pct=0.12`. SL-11 has `stoploss=0.189` + `hard_floor_pct=0.12`. The exchange-side hard floor at 12% fires BEFORE the strategy-side stop check (which trips at 30% / 18.9%). Strategy stop is dead code.
**Failure mode:** Backtested Sharpe / drawdown stats are not the live numbers — you've stealth-tightened risk. SLBT W9 evaluated at -30% stops; live runs at -12% effective.
**Fix:** Pick ONE level. Either raise `hard_floor_pct` above the strategy stoploss (so it's truly catastrophic-only), or drop the strategy-side stop. Re-document the actual effective stop in STRATEGY.md §5.

### CX-3 — `_realized_pnl_tally` updates pre-fill (decision-time, not fill-time)

**Where:** Every port's `_close_position`: `self._realized_pnl_tally += notional * pnl_pct`.
**Symptom:** Tally updates synchronously at exit-decision time, before the close order is even submitted (let alone filled).
**Failure modes:**
- Close order REJECTED → tally rises but position still open → `get_strategy_equity` over-reports equity → daily-kill check uses wrong number
- Slippage on close → tally based on bar close, actual fill differs → tally diverges from realized
- Hard-floor fires async (off-cycle, gap, overnight) → strategy never calls `_close_position` → tally never updates → realized PnL is invisible
**Fix:** Wire `on_order_filled` (or `on_position_changed`); update tally from `position.realized_pnl` post-fill.

### CX-4 — No order-lifecycle event handlers

**Where:** Every port. `submit_order` is fire-and-forget. No `on_order_filled`, `on_order_rejected`, `on_order_denied`, `on_order_expired`, `on_position_changed`, `on_mark_price`.
**Failure modes:**
- Order rejected (margin / leverage / filter) → strategy state mutated, exchange has nothing → next bar tries to close phantom position
- Partial fill → strategy tracks full qty, actual position is fraction → close fails or doubles
- Mark-price feed not consumed → `_latest_mark` dict empty → `get_strategy_equity` degrades to floor (initial + realized) → no unrealized PnL component → equity miscomputed for daily-kill
**Fix:** Implement the four critical handlers. `on_order_filled` is the highest-leverage addition (drives CX-3 fix). `on_mark_price` is required for live-equity precision.

### CX-5 — `entry_sequence` resets to 0 on container restart → PositionId collision risk

**Where:** Every port's `_SymState.entry_sequence: int = 0`.
**Symptom:** After restart, `_states[canon] = _SymState()` → `entry_sequence` is 0. First post-restart entry mints `<PREFIX>-<symbol>-1-LONG`. If Binance still has that exact PositionId active (e.g., a position survived restart), the new order collides.
**Failure mode:** Either order rejected (good — caught) or — depending on the adapter — silently routed to the wrong hedge slot.
**Fix:** Persist `entry_sequence` per-canon to PG. Restore at on_start. Or query NT cache for max-suffix and seed `entry_sequence = max + 1`.

### CX-6 — Hard-floor stop tracking dict lost on restart

**Where:** `strategies/shared/hard_floor_stop.py` stores `strategy._hard_floor_stops` in-memory dict.
**Symptom:** On restart, dict is empty. The exchange-side StopMarket order persists (GTC). Strategy's `cancel_hard_floor_stop(position_key=canon)` becomes a no-op (key miss). Normal exit flow then:
1. `cancel_hard_floor_stop` returns silently (no log warning)
2. `close_position(position)` submits a reduce SELL
3. Hard-floor stop is STILL on the exchange
4. If close fill races with the hard-floor trigger → double-exit attempt or worse, flip-short
**Failure modes:** Either order rejection (good — caught) or position flipped to short (catastrophic).
**Fix:** On `on_start`, query `self.cache.orders_open(strategy_id=self.id)` for hard-floor-tagged orders and reconstruct the `_hard_floor_stops` dict. Add a log.warning when cancel misses on a tracked-position-key.

### CX-7 — No funding-rate cost accounting in PnL or exits

**Where:** Every port (universal — no port models funding).
**Symptom:** Binance USDT-M futures settle funding every 8 hours. A position held N hours with funding rate F pays N/8 × F as a cost. Worst-case funding regimes have hit +/-0.5%/8h. SL-08 holds up to 1005 minutes (2 funding settlements); SL-11 holds up to ~12 hours (1-2 settlements).
**Failure modes:**
- SLBT backtest evaluated alpha without funding cost → live PnL diverges by 0.5-2% per round trip in adverse regimes
- Exit logic doesn't consider "we've been here long enough that funding ate the alpha" → positions held through expensive funding windows
- The production plan explicitly calls QF-7 as a Gate-3 blocker; not addressed in any STRATEGY.md
**Fix:** 
1. In `_close_position`, fetch funding settlements since entry from PG `funding_rates`, sum to cost, subtract from `_realized_pnl_tally`
2. Add `funding_cost_so_far` to the exit-decision snapshot; if cost > some threshold of expected alpha, force-exit
3. SL-16 already uses `FundingPercentile` (C0.1.14) for entry gating — extend the same data source for cost accounting

### CX-8 — No intra-strategy correlation / concentration limit

**Where:** Every port. `max_open_trades=10` caps count but not directional exposure.
**Symptom:** EWO-dip strategies (SL-08, SL-11) enter on synchronized regime events (market dump). All 10 positions correlate to BTC at >0.8. Effective directional bet = 10× notional, not 10 diversified bets.
**Failure modes:**
- Per-trade risk math (Sharpe per position from SLBT) totally breaks at portfolio level when correlation → 1
- Daily-kill threshold (-8% intraday) easily hit on a correlated dump because 10 highly-correlated -1.5% positions = -15% net
**Fix:** Add a `max_open_per_beta_bucket` or `max_open_per_sector` cap (3 layers: high-beta alts, mid-cap, large-cap). Or simpler: refuse new entry if `count_open(corr_to_btc > 0.7) >= 3`.

### CX-9 — NT-core RSI [0,1] compensation pattern (incomplete coverage)

**Where:** SL-08 + SL-11 strategies have the `* 100.0` rescale at read site. SL-05 and SL-06 ports — NOT YET DONE — will need it.
**Symptom:** NT-core `RelativeStrengthIndex` returns `[0, 1]`, not canonical `[0, 100]`. SLBT thresholds are canonical-scale. Without compensation, entry gates that use `rsi < 60` evaluate to `value < 60` where value is always < 1 → gate trivially passes → entry signal effectively unfiltered.
**Fix at port time:** Apply `inds["rsi_*"].value * 100.0` at every read site for SL-05 and SL-06. Add a `test_rsi_canonical_scale` regression for each.
**Better fix:** Centralize in `strategies/shared/indicator_helpers.py` as `rsi_canonical(ind: RelativeStrengthIndex) -> float | None`. Then no port can forget.

### CX-10 — `except Exception:` silent suppression in cache paths

**Where:** Every port's `_count_open_positions` and `_close_position`:
```python
try:
    return len(self.cache.positions_open(strategy_id=self.id))
except Exception:
    return sum(...)
```
**Symptom:** Bare `Exception` catches `KeyError`, `RuntimeError`, `AttributeError` indistinguishably. Falls back to shadow state silently.
**Failure mode:** Cache health degraded → silent shadow-state divergence → max_open_trades cap silently bypassed → positions multiply.
**Fix:** Catch only the specific exception NT raises when engine isn't attached (likely `AttributeError` on `self.cache`). Re-raise everything else. Log a warning on the fallback path.

### CX-11 — Daily-kill is asymmetric (halts new entries, ignores existing exposure)

**Where:** `DailyPnLKillMixin._daily_pnl_kill_blocks_entry`. Used in every port.
**Symptom:** When today's drawdown > threshold (8%), `_daily_pnl_kill_blocks_entry` returns True. Strategy refuses new entries. **Existing 10 positions continue running.**
**Failure mode:** If the book is fully sized at the moment daily-kill trips, the exposure that just kicked off the kill is the exposure you still have. SL-08's -30% per-position stop means a daily-kill at -8% can still suffer another -22% per existing position. Combined book exposure unchanged.
**Fix:** Add `daily_kill_action: Literal["halt_entries", "tighten_stops", "flatten"]` config. Default `halt_entries` is the current behavior. `flatten` closes all open positions on trigger.

### CX-12 — `_today_baseline_equity` and `_realized_pnl_tally` lost on restart → daily-kill corruption

**Where:** Every port. `on_start` calls `self._daily_pnl_kill_reset_baseline(self.cfg.initial_equity)`. `_realized_pnl_tally` resets to 0.0.
**Symptom:** Container restart mid-day → strategy thinks today is fresh → baseline = `cfg.initial_equity` = placeholder.
**Failure mode:** If pre-restart had -5% intraday loss, post-restart the strategy will eat another -8% before daily-kill kicks in. Net stated risk limit violated by 13% in one day.
**Fix:** Persist `_today_baseline_equity` AND `_realized_pnl_tally` AND `_today_baseline_date` in PG. Reload at on_start. If `_today_baseline_date == today` use it; else reset.

### CX-13 — Universe empty → silent no-op boot

**Where:** Every port's `on_start`:
```python
syms = [s for s in self.cfg.universe if s not in _BL]
for canon in syms: ...
```
**Symptom:** With `cfg.universe = []` (the default), `syms` is empty. The strategy subscribes only to BTC 1h, never enters any position, looks healthy via heartbeat.
**Failure mode:** Deploy with config typo → strategy looks fine but does nothing. NUI dashboard shows running, no trades, no alerts.
**Fix:** `assert len(syms) > 0, "Universe is empty — set cfg.universe before deploy"` at on_start. Or emit a NUI alert.

### CX-14 — No bar staleness / NaN / negative-price guards

**Where:** Every port. Indicators receive whatever the bar feed gives.
**Failure modes:**
- Feed drops a bar (network blip) → `update_raw` never called → indicators continue with stale `.value` → decisions use stale state
- Feed sends a junk bar (`low=NaN`, `high=0`, `close < 0`) → indicators propagate NaN/Inf silently → strategy enters or exits on poison data
- Time-rewind (clock skew, replay): bar.ts_event < prev bar.ts_event → no detection
**Fix:** Defensive check at top of `_update_pair_5m` / `_process_30m_bar`:
```python
if not all(math.isfinite(x) and x > 0 for x in (o, h, l, c, v)):
    log.warning(...); return
if h < l or h < c or l > c:
    log.warning("invalid OHLC"); return
if bar_ts_ns and bar_ts_ns < st.last_bar_ts_ns:
    log.warning("time rewind"); return
```

---

## 2. Per-Strategy Adversarial Analysis

### 2.1 SL-08 RalliV1 (slot S4 — shipped tag `slbt-port-sl08-done`)

**All CX-* apply.** Additionally:

| ID | Severity | Finding |
|---|---|---|
| S8-1 | High | EWO low-divisor variant is non-canonical. Thresholds (`ewo_high=2.327`, `ewo_low=-20.988`) are calibrated to low-divisor scale. No mathematical justification in code; "/low" is FT-source convention. If a future engineer "fixes" the divisor to canonical close, thresholds become meaningless but tests still pass. Anti-regression test only covers the divisor attribute, not threshold semantics. |
| S8-2 | High | 6-sub-signal entry stack has **8 free parameters** (low_offset, low_offset_2, high_offset, ewo_high, ewo_high_2, ewo_low, rsi_buy, rsi_buy_2) — high overfitting risk. No multiple-comparison correction, no purged-CV evidence in STRATEGY.md. |
| S8-3 | High | W3=1 trade — single observation. Citadel Rule 5 says 30-trade significance floor. STRATEGY.md §7 mentions this; the operational implication (the strategy may have **no out-of-distribution edge**) is not acted on. |
| S8-4 | Med | ROI tier @ 201 bars (breakeven) — exit at any non-negative price after 16.75h is a coin-flip on cumulative slippage + funding. Not a decision, an absence. |
| S8-5 | Med | Exit B `rsi_fast > rsi_slow` whips on every micro-rally in choppy markets. Confirm-trade-exit suppress guard (rsi_14<45 AND hma_50>ema_100) is a band-aid. Real fix: N-bar persistence requirement. |
| S8-6 | Med | `_g9_ok` uses 8640-bar maxlen (30 days of 5m). After symbol delisting / suspension events that produce no bars for hours, the buffer ages and projection arithmetic becomes meaningless. No staleness detection on the buffer itself. |
| S8-7 | Low | `_metadata_class` returns `S4EntryMetadata` but `_open_position` never instantiates one and never calls `register_pending_entry`. Decorative — wire up or delete. |
| S8-8 | Low | `core/signals.py` is 0 bytes (committed empty file). Decisions module imports from `S5/core/signals.py`. Either delete the SL-08 stub or document the cross-import. |
| S8-9 | Low | 515 LoC in one strategy file; `_process_5m_bar` is ~117 lines. Decompose. |
| S8-10 | Low | `confirm_trade_exit` suppress guard only suppresses signal exits, not stop / custom_sl. Incoherent: if the strategy "believes the position is good," why does -28% custom_sl tighten still trigger? SLBT-faithful, but the semantic is broken. |

### 2.2 SL-11 ElliotV5HO_30m (slot S5 — shipped tag `slbt-port-sl11-done`, `c1-gate3-ready`)

**All CX-* apply.** Additionally:

| ID | Severity | Finding |
|---|---|---|
| S11-1 | High | 5m→30m aggregator state (`Agg5to30`) is NOT PERSISTED to Redis. The brief explicitly required this. `to_dict`/`from_dict` exist on the class but `on_save`/`on_load` aren't wired into the strategy. **Container restart mid-30m window discards 5-25 minutes of accumulated 5m bars.** |
| S11-2 | High | EWO close-divisor variant — opposite of SL-08's low-divisor. **If shared infrastructure ever switches the default**, both ports' thresholds become wrong silently. Add a unit test that asserts SL-11 uses close-divisor (anti-regression-mirror). |
| S11-3 | High | Trailing stop arms at +3% profit, trails at 0.5%. On 30m bars in a wick-prone alt, a single-bar -0.5% wick after a +3.1% high triggers exit at near-breakeven. Single-bar whipsaw risk. Backtest probably didn't model wicks separately from bar OHLCV. |
| S11-4 | Med | Dynamic offset `low_offset_dyn = clip(0.978 - 0.02*(vol_ratio - 1), 0.90, 0.99)` — vol_ratio caps at 2.0, so worst-case `dyn = 0.958`. The 0.90 floor is effectively unreachable under normal vol. Floor is dead code unless `vol_k > 0.04`. Documented? No. |
| S11-5 | Med | ROI tier @ 201 bars at 3% (not 0% like SL-08) — better than SL-08's tier but still arbitrary. Why 3%, not 2% or 4%? No justification. |
| S11-6 | Med | `_metadata_class` returns `S5EntryMetadata` — same decorative issue as S8-7. |
| S11-7 | Med | Hard-coded ATR%-vs-SMA fallback at 10 samples (`if len(atr_pct_buf) < 10`). Why 10? Why not full 50? Arbitrary warmup constant. |
| S11-8 | Low | `_S30m` state attributes (atr_prev_close, atr_pct_buf, quote_vol_buf, bar_count_30m, entry_*, peak_price, position_id, entry_sequence) — 11+ fields per symbol × N symbols × `__dict__` overhead. `@dataclass(slots=True)` cuts ~50% of per-instance memory. |
| S11-9 | Low | `_realized_pnl_tally` notional estimation uses `cfg.initial_equity` constant — see CX-1; double-counted issue here because BOTH sizing AND realized-tally are anchored to the constant. |
| S11-10 | Low | NUI `display_name` is "SL-11 ElliotV5HO 30m" but `nui_strategy_id` is `s5_elliotv5ho_30m_binance_nt`. Inconsistent casing across ports for the same field family. |

### 2.3 SL-05 MacheteV8b (slot S2 — NOT YET PORTED, anticipated port hazards)

SLBT source: `research_NTC/strategy_league/strategies/MacheteV8b_NT.py`. **14 NT-core indicators + 4 custom**. **6 entry sub-signals** (quickie, scalp, adx_smas, awesome_macd, gettin_moist, hlhb). **15m signal + 1h informative**. The heaviest port by far.

| ID | Severity | Finding |
|---|---|---|
| S5-1 | Critical | **6 sub-signals × 14+ indicators × multiple thresholds = highest overfitting surface of any port.** SLBT W-stats need scrutiny: how many trades per W? If <30 each, every sub-signal could be variance noise. Pre-port: cite W1-W9 trade counts per sub-signal in STRATEGY.md and require a Bonferroni-corrected significance check before live. |
| S5-2 | Critical | SSL Channel uses SMA basis with ATR(14) Wilder. NT-core ATR seeding diverges from SL-05 hand-rolled by ~1.5e-5 (C0.1.5 finding). On a 15m signal cadence with sustained sub-position-stop volatility, accumulated drift could shift entries by tens of trades per OOS window. Source-verified test loose tolerance (1e-3 rel) is necessary but not sufficient. **Add a 30-day backtest-replay smoke** that compares NT-core-ATR vs hand-rolled-ATR trade counts; require <5% drift. If drift exceeds, switch to hand-rolled ATR (already prepared as fallback). |
| S5-3 | Critical | AwesomeOscillator uses `(open + close) / 2` midpoint (not standard `(high + low) / 2`). SL-05-specific FT convention. Same hazard as EWO low-divisor (S8-1): a future engineer "fixes" to standard form, thresholds become wrong. Anti-regression test must check the call-site, not just the wrapper. |
| S5-4 | High | Ichimoku params (20, 60, 120, 30) — `senkou_span_b=120` with `displacement=30` means each bar requires 90+ bars of history just to compute span_b. Preload window must be >> 120+30 = 150 bars. SL-05's `startup_bars` config TBD; current execution plan §3.1 says 96 bars (Ichimoku 120 - 30 = 90 + buffer). **96 is INSUFFICIENT.** Need 200+ bars for span_b stability. |
| S5-5 | High | STOCHF (not STOCHRSI per plan label) wraps NT-core `Stochastics(5, 3, slowing=1, d_method="moving_average", ma_type=SIMPLE)`. The pinning test exists (C0.1.3) but: NT-core's `d_method` parameter is non-default and Cython-only. If a future NT-core release silently changes the SIMPLE-MA default to EXPONENTIAL, the pin test catches it, but EXISTING live containers won't pick up the change until rebuild. **Plan a rebuild-and-retest cycle if NT-core version bumps.** |
| S5-6 | High | TEMA(9) — NT-core EMA cascade. EMA seeding divergence from SLBT (SMA-of-first-N vs first-close) is documented for single-EMA cases. For TEMA which cascades 3 EMAs, the seeding drift compounds. Plan §3.1 preload `15m=96` may not converge TEMA(9) — needs ~3×period = 27 bars + cascade settling = ~50 bars minimum. 96 should be ok but verify. |
| S5-7 | High | Per-position Ichimoku state — `tenkan_h`, `kijun_h` deques used for senkou_a displacement (current senkou_a = (tenkan_30_bars_ago + kijun_30_bars_ago) / 2). **Container restart loses these deques → 30 bars of inaccurate senkou_a = ~7.5 hours on 15m signal where entry filter is wrong.** Persistence needed. |
| S5-8 | High | RSI(10) on hl2 (not close) — non-standard. The hl2 is `(close + open)/2` (SL-05 convention again). Apply CX-9 RSI x100 compensation; also need a "rsi-on-hl2" wrapper to compute the input. |
| S5-9 | Med | `quickie` signal: `ADX>30 AND TEMA(9)<BB_mid(20) AND TEMA rising AND SMA200>close` — "TEMA rising" requires previous TEMA. Per-symbol `prev_tema` state. Restart-loss = first post-restart bar fires "rising" trivially. |
| S5-10 | Med | `awesome_macd` signal: `MACD(12,26,9)>0 AND AO just crossed above 0`. The "just crossed" is a 1-bar transition detection — requires `prev_ao`. Same restart-state-loss issue. |
| S5-11 | Med | `hlhb` sub-signal uses `RSI10(hl2) crossedAbove 50` — another "just crossed" detection. Three such crossover-based signals (`scalp`, `awesome_macd`, `hlhb`) all need 1-bar lag state persistence. |
| S5-12 | Med | 1h informative subscription needed (SSL Channel + Ichimoku on 1h). Per-pair 1h bar subscription multiplies bar-rate by 1 per pair. With 150 pairs, that's 150 extra 1h subs. Test cold-start latency carefully. |
| S5-13 | Med | Stop @ -10% hard (much tighter than SL-08's -30%). Combined with CX-2 hard-floor dominance: if hard_floor=12% (default), hard-floor is ABOVE strategy stop. **STRATEGY-side stop fires FIRST.** Inverse of the SL-08/SL-11 problem. Either way it's inconsistent; rationalize per port. |

### 2.4 SL-16 V1.2 Chandelier (slot S1 cohabit — NOT YET PORTED)

SLBT source: `research_NTC/strategy_league/strategies/VisionDonchianV12BidirChand_SLBT.py`. **HEDGING dual-leg** (long + short positions can be open simultaneously on the same instrument). **Chandelier short stop**. Uses `FundingPercentile` for short-side G2 gating. Paper-first 21-day soak per brief.

| ID | Severity | Finding |
|---|---|---|
| S16-1 | Critical | **HEDGING dual-leg = the single highest port-time risk.** PositionId minting must produce two distinct IDs per symbol: `S1V12C-<sym>-<seq>-LONG` AND `S1V12C-<sym>-<seq>-SHORT`. `_count_open_positions` must distinguish. `_close_position` must close the correct leg. Restart-recovery must reattach BOTH legs. **The synthetic kill-mid-trade test must verify both legs reattach cleanly with correct entry/peak/trough prices.** Without this test, any production fault triggers undefined state. |
| S16-2 | Critical | Chandelier short stop: `stop = rolling_low(22) + ATR(72) × 3.0` (C0.1.13 source-verified). NT-core ATR Wilder seeding divergence (S5-2 mirror) propagates here too. Worse: this is the actual STOP, not just a signal. Stop drift = wrong exit price. Backtest replay must verify <5% trade-count drift; if fails, hand-roll ATR for SL-16. |
| S16-3 | High | `FundingPercentile` is the ONE strategy that uses funding data — but only for entry gating (G2 short-block). **It doesn't account for funding COST during the position's lifetime.** SL-16 short positions in negative-funding regimes EARN funding; in positive-funding regimes PAY. Backtest probably didn't credit/debit this. Worst case: a short held through 3 days of +0.1%/8h funding pays 0.9% — meaningful drag on a 3%-target-Sharpe strategy. |
| S16-4 | High | Paper-first 21-day soak is the explicit gate. **But what's the success criterion?** Brief says "mean PnL > 0 + MDD < hard floor." No statistical test (e.g., t-test against random walk null, MC bootstrap on the 21-day P&L stream). 21 days is roughly 600 5m bars per pair × N pairs = thousands of trade opportunities; the mean PnL signal could easily be variance. **Specify the gate as: 95% Sharpe CI > 0.5 from MC bootstrap of the 21-day trade list, NOT mean PnL > 0.** |
| S16-5 | High | Cohabit with S1V12 Bidir means the SAME instruments may be traded by TWO strategies under the SAME account. PositionId prefix `S1V12C-` vs `S1V12-` distinguishes ownership, but if a trader manually closes a position on Binance UI not knowing which strategy owns it, **the OTHER strategy gets a phantom-fill event with no PositionId match**. NT cache may attribute the close incorrectly. Test: simulate manual UI close and assert correct attribution. |
| S16-6 | Med | `ChandelierStop` direction parameter (long variant kept per the prior audit user choice). Adds maintenance surface; long variant is dead code in SL-16. If ever activated by config, NO TEST covers the full pipeline behavior with long direction. |
| S16-7 | Med | Reverse Donchian short signal: `close < min(close[t-N..t-1])`. Standard Donchian min EXCLUDES current bar. NT-core DC `.lower` INCLUDES current bar (C0.1.13 finding — for the rolling-low semantic only). **Verify the entry signal also uses the include-or-exclude convention SLBT uses.** Cite line numbers in port-time review. |
| S16-8 | Med | `vwap_macro_declining_sessions: int = 3` for G-VWAP macro gate. Defines "sessions" by what — UTC days? Bars? Trading hours? Source ambiguity. Resolve at port time. |
| S16-9 | Low | Short PositionId suffix "SHORT" — Binance's HEDGING adapter parses this at `nautilus_trader/adapters/binance/common/enums.py:666-671` (per `shared/position_id.py` docstring). A typo (`"Short"`, `"SHORT "`, `"-SHORTX"`) silently mis-routes. The shared helper handles this, but any future inline pid construction in SL-16 must use the shared helper. |
| S16-10 | Low | Daily diff vs `s1-vd-v12-bidir` mentioned in the brief — no infrastructure for "daily diff trade journal." Implement a comparison report (count, PnL delta, action-by-action audit) before paper-soak starts. |

### 2.5 SL-06 ZvwapStrategy (slot S3 — NOT YET PORTED)

SLBT source: `research_NTC/strategy_league/strategies/ZvwapStrategy_NT.py`. **7 custom indicators** (RollingVWAP, ZVWAP, CTI, CMF, TargetClosePercent, DeadfishState, plus NT-core BB). Deadfish exit guard. **5m signal**. Tier 2 paper-first ≥14 days.

| ID | Severity | Finding |
|---|---|---|
| S6-1 | Critical | **DeadfishState per-position serialization** — the C0.1.12 helper has `to_dict`/`from_dict` but the strategy must wire these into `on_save`/`on_load`. SL-11's aggregator persistence is already broken (S11-1); SL-06's DeadfishState is MORE critical because it holds a 4-bar boolean lag deque used in the entry-gate (`deadfish==0 AND ALL 4 lags`). Restart loses 4 lags → entry can fire on a freshly-restarted symbol where pre-restart it would have been blocked. **High-value preservation; high implementation risk.** |
| S6-2 | Critical | **ZVWAP std uses /N (population), not /(N-1) (sample)** — C0.1.8 source-verified. The anti-regression test exists. But: SL-06 will read the ZVWAP value and compare against thresholds (e.g., `zvwap < -0.5`). If a future refactor switches to /(N-1), zvwap values shrink by factor `sqrt(N/(N-1)) = 1.0377` for N=14 — thresholds become tighter, fewer entries fire. The anti-regression test on the math is necessary; a port-time test on the threshold semantics is also needed. |
| S6-3 | High | DeadfishState is HYBRID OWNERSHIP — owns BB+CMF internally, accepts EMA200+HA externally (M7 from C0 audit, accepted). **SL-06 must reliably provide HA candle values** (ha_open, ha_close). Heikin-Ashi is a derived chart type; per-pair state required (prev_ha_open, prev_ha_close). Restart loses HA state → first post-restart HA candle is wrong (it's the bar's regular OHLC, not the smoothed Heikin-Ashi). DeadfishState fed wrong HA for ~1-3 bars post-restart → wrong deadfish decision. |
| S6-4 | High | `tcp_percent_4` = `(max(open[t-4..t]) - close) / close`. Uses OPEN values (not high). **TargetClosePercent class accepts `open_` and `close` separately (C0.1.11).** Verify the SL-06 strategy passes them correctly at port time — easy to wire wrong. |
| S6-5 | High | `tcp_percent_72` uses 72-bar rolling max — 6 hours of 5m bars. Buffer maxlen=72 in the indicator. Restart loses 6 hours of bar memory. First 72 bars post-restart have an inflated `tcp_percent_72` because the max-of-fewer-bars is smaller. Entry gate `tcp_percent_72 < 0.45` is more permissive post-restart for 6 hours. |
| S6-6 | High | `zvwap2` entry signal: `(zvwap <= -0.5 on prev bar) AND (zvwap just crossed above 0)`. Prev-bar comparison = 1-bar lag state. Restart-state-loss again. |
| S6-7 | Med | Profit-exit signal: `profit > 5% AND rsi < 42 AND CMF < -0.4`. CMF on 5m is very noisy. The condition fires on micro-down-moves in profitable positions → premature exits. SLBT presumably has this; document as expected high turnover. |
| S6-8 | Med | Tier 2 paper-first ≥14 days. Same gate-criterion gap as S16-4 — specify statistical success criterion (MC bootstrap) not just "mean PnL > 0." |
| S6-9 | Med | CTI(20) uses Pearson correlation of close vs linear sequence — extremely sensitive to outliers. A single bar 3σ above trend pushes CTI down meaningfully. Entry gate `CTI < -0.087` could be triggered by a single noise spike. SLBT may have masking; verify at port time. |
| S6-10 | Med | Stop @ -39% (loosest of any port). With CX-2 hard-floor dominance: hard_floor=12% strictly dominates 39%. Strategy-side stop completely dead. Stop@39% is calibrated against SL-06's typical drawdown distribution; cutting it to 12% changes the strategy character entirely. |
| S6-11 | Low | RollingVWAP `price` parameter — SL-06 will feed close. M2 from C0 audit accepted "agnostic" API. Verify SL-06 wiring uses close, not typical price. |

---

## 3. Remediation Plan

### Phase G4 — Cross-Cutting Fixes (apply BEFORE C3/C4/C5)

Sequenced for max leverage: foundational helpers first, then per-port retrofits to SL-08 + SL-11.

| Task | Files | Effort | Description |
|---|---|---|---|
| **G4.T1** | `shared/equity.py` (new) or extend `futures_risk.py` | S | Add `current_equity_for_sizing(strategy) -> float`. Wraps `get_strategy_equity` with conservative degraded-floor behavior for sizing path. Document why sizing uses this rather than the daily-kill path. |
| **G4.T2** | `shared/order_lifecycle.py` (new) | M | Centralize `on_order_filled`, `on_order_rejected`, `on_order_denied`, `on_position_changed`, `on_mark_price` patterns. Mixin that every port can inherit. Updates `_realized_pnl_tally` from fills; populates `_latest_mark`; logs rejections; clears `_pending_entries`. |
| **G4.T3** | `shared/restart_state.py` (new) + PG migration | M-L | Persist per-strategy: `_today_baseline_equity`, `_today_baseline_date`, `_realized_pnl_tally`, `_first_bar_ts` (per canon), `entry_sequence` (per canon). Load at on_start, save on every bar (or periodic). Survives container restart. |
| **G4.T4** | `shared/hard_floor_stop.py` | S | Add `reload_tracking_from_cache(strategy)` that queries open orders tagged "hard_floor" and rebuilds `_hard_floor_stops`. Called from on_start in every port. |
| **G4.T5** | `shared/funding_cost.py` (new) | M | Funding cost accounting. Reads PG `funding_rates`. Computes cumulative funding cost for an open position (per-pair, per-time-window). Returned to strategy at exit-decision time or close-fill time. Subtract from `_realized_pnl_tally`. |
| **G4.T6** | `shared/indicator_helpers.py` | XS | Add `rsi_canonical(ind) -> float | None` that returns `ind.value * 100.0` post-init. Replaces every port's inline `* 100.0` rescale. Centralizes the [0,1]→[0,100] compensation. |
| **G4.T7** | `shared/bar_guards.py` (new) | S | Pure-function bar validation: `is_valid_ohlcv(o,h,l,c,v) -> bool`. Catches NaN, Inf, negative, h<l, time-rewind. Every port calls at top of `_update_pair_*`. |
| **G4.T8** | `shared/strategy_assertions.py` (new) | XS | `assert_universe_non_empty(strategy)` raises `StrategyConfigError` at on_start if `cfg.universe == []`. NUI alert if assertion fails. |
| **G4.T9** | Each port's `_open_position` | S | Switch sizing from `cfg.initial_equity` → `current_equity_for_sizing(self)`. SL-08 + SL-11 retrofit. |
| **G4.T10** | Each port's `cfg.stoploss` vs `cfg.hard_floor_pct` | XS | Rationalize: pick one. Either raise hard_floor_pct > stoploss (so it's truly catastrophic), or drop the strategy-side stoploss check. STRATEGY.md §5 updated to reflect actual effective stop. |
| **G4.T11** | `DailyPnLKillMixin` | M | Add `daily_kill_action: Literal[…]` config. Default `halt_entries` (current). Add `flatten` action that closes all open positions on trigger. SL-08 + SL-11 opt in via config. |
| **G4.T12** | `shared/concentration.py` (new) | M | Symbol-to-beta-bucket mapping (large-cap = BTC/ETH/SOL; mid-cap; high-beta alts). `max_open_per_bucket: dict` config. Refuses new entry if bucket cap reached. SL-08 + SL-11 retrofit. |
| **G4.T13** | Every port's `_count_open_positions` and cache calls | XS | Replace `except Exception:` with `except (AttributeError, RuntimeError):` specific catches. Re-raise everything else. Log on fallback. |
| **G4.T14** | Each port's `__init__` for `_SymState` | XS | Add `@dataclass(slots=True)` to `_SymState`. Memory reduction; no behavior change. |
| **G4.T15** | `shared/volatility_sizing.py` (new) | M | Optional vol-scaled position sizing. `qty_usdt_vol_adjusted(strategy, atr_pct, target_R) -> float`. Inverse-vol weighting. Each port opts in via config flag. |

### Phase G5 — Per-Strategy Specifics (after G4 lands)

| Task | Strategy | Description |
|---|---|---|
| **G5.S8-1** | SL-08 | Wire `_metadata_class` properly. Or delete `S4EntryMetadata` if not used. |
| **G5.S8-2** | SL-08 | Delete empty `core/signals.py`. Document the cross-import from S5's signals.py. |
| **G5.S8-3** | SL-08 | Add an N-bar persistence requirement to `rsi_fast > rsi_slow` exit signal (configurable, default 1 = current behavior; ≥2 = suppress whipsaw). |
| **G5.S8-4** | SL-08 | Anti-regression test: assert EWO low-divisor produces measurably different value from close-divisor at known input. |
| **G5.S11-1** | SL-11 | Wire `Agg5to30.to_dict/from_dict` into NT `on_save`/`on_load`. Persist to Redis. **Highest priority for SL-11.** |
| **G5.S11-2** | SL-11 | Anti-regression mirror: assert EWO uses close-divisor in SL-11 (the inverse of SL-08's test). |
| **G5.S11-3** | SL-11 | Add configurable N-bar persistence to trailing stop (suppress single-wick exits). |
| **G5.S11-4** | SL-11 | Update STRATEGY.md §5 to reflect actual effective stop after G4.T10. |
| **G5.S5-1** | SL-05 | Pre-port: cite W1-W9 trade counts per sub-signal. Bonferroni-corrected significance check. Add to STRATEGY.md §1. |
| **G5.S5-2** | SL-05 | Backtest-replay smoke comparing NT-core ATR vs hand-rolled in SSL Channel context. <5% drift required. Otherwise switch to hand-rolled. |
| **G5.S5-3** | SL-05 | Anti-regression test for AwesomeOscillator (O+C)/2 midpoint call-site (not just the class wrapper). |
| **G5.S5-4** | SL-05 | Increase `startup_bars` for 15m signal to 200+ (covers Ichimoku span_b 120 + displacement 30 + buffer). |
| **G5.S5-5** | SL-05 | Persist Ichimoku tenkan_h/kijun_h deques + sub-signal crossover state (prev_tema, prev_macd, prev_ao, prev_fk, prev_fd, prev_rsi10_hl2). |
| **G5.S16-1** | SL-16 | Pre-port: design HEDGING dual-leg restart-recovery test (synthetic kill mid-trade, verify both legs reattach). **Gate to merge.** |
| **G5.S16-2** | SL-16 | Funding-cost accounting during position lifetime (not just G2 entry gating). |
| **G5.S16-3** | SL-16 | Replace paper-first success criterion "mean PnL > 0" with "95% Sharpe CI > 0.5 from MC bootstrap." |
| **G5.S16-4** | SL-16 | Daily diff vs `s1-vd-v12-bidir` trade journal — implement comparison report infrastructure. |
| **G5.S16-5** | SL-16 | Verify Reverse Donchian short signal uses correct include/exclude-current-bar convention. |
| **G5.S6-1** | SL-06 | DeadfishState `on_save`/`on_load` wiring. Per-position serialization. Restart-recovery test. |
| **G5.S6-2** | SL-06 | Heikin-Ashi state persistence (prev_ha_open, prev_ha_close per canon). |
| **G5.S6-3** | SL-06 | Tier 2 paper-first ≥14 days success criterion: MC bootstrap Sharpe CI > 0.5. |
| **G5.S6-4** | SL-06 | Anti-regression test for TCP4/TCP72 using `open` parameter (not `close`). |

### Phase G6 — Process / Methodology Fixes (cross-cutting)

| Task | Description |
|---|---|
| **G6.T1** | Add `verification-before-completion` evidence requirement to every Cn tag: link to docker-compose dry_run replay log + ±5% W9 trade-count diff. |
| **G6.T2** | Standardize STRATEGY.md §5 format: separate "effective stop" from "configured stop" so the hard-floor dominance problem (CX-2) is impossible to hide. |
| **G6.T3** | Multi-strategy concurrent-fill test harness. Two strategies open the same instrument simultaneously; assert PositionId attribution + cache state consistency. |
| **G6.T4** | Funding-rate regression backtest infrastructure. Replay SLBT W1-W9 with funding cost subtracted; report Sharpe shift. Required for QF-7. |
| **G6.T5** | Define the explicit Gate-3 statistical criteria document. Replace handwavy "mean PnL > 0" with MC bootstrap CI / Bonferroni / purged-CV requirements. Per Citadel Rule 5: 30-trade significance floor per OOS window. |

---

## 4. Triage Matrix

| Severity | Cross-cutting | SL-08 | SL-11 | SL-05 | SL-16 | SL-06 |
|---|---:|---:|---:|---:|---:|---:|
| Critical | CX-1, CX-2, CX-3, CX-4 (4) | S8-1, S8-2, S8-3 | S11-1, S11-2, S11-3 | S5-1, S5-2, S5-3 | S16-1, S16-2 | S6-1, S6-2 |
| High | CX-5–CX-9 (5) | S8-4, S8-5, S8-6 | S11-4, S11-5, S11-6, S11-7 | S5-4, S5-5, S5-6, S5-7, S5-8, S5-13 | S16-3, S16-4, S16-5 | S6-3, S6-4, S6-5, S6-6 |
| Medium | CX-10–CX-14 (5) | S8-7, S8-8, S8-9, S8-10 | S11-8, S11-9, S11-10 | S5-9, S5-10, S5-11, S5-12 | S16-6, S16-7, S16-8 | S6-7, S6-8, S6-9, S6-10 |
| Low | — | (rolled into Med) | (rolled into Med) | — | S16-9, S16-10 | S6-11 |

**Total findings:** 14 cross-cutting + 56 per-strategy = **70 issues**.

**Counts by gate priority:**
- Must-fix-pre-merge: 4 cross-cutting + 14 per-strategy = **18**
- Must-fix-pre-Gate-3: 5 cross-cutting + 20 per-strategy = **25**
- Document-or-fix-later: 5 cross-cutting + 22 per-strategy = **27**

---

## 5. Sequencing Recommendation

```
NOW: Phase G4 (cross-cutting fixes)
  ├─ G4.T1, T2, T3, T4, T6, T7, T8, T13 (foundations + helpers)
  ├─ G4.T9, T10, T11, T14 (retrofits to SL-08 + SL-11)
  └─ G4.T5, T12, T15 (more involved; can be deferred but tag SL-08/SL-11 as `slbt-port-*-gate3-pending`)

Re-tag SL-08 + SL-11: `slbt-port-{sl08,sl11}-gate3-ready` only after G4 closes critical+high CX-* items.

NEXT: Phase C3 (SL-05) port
  ├─ Inherit all G4 patterns
  ├─ Apply G5.S5-1..5 at port time
  └─ Apply CX-9 (RSI canonical) via G4.T6 from the start

THEN: Phase C5 (SL-06) port (paper-first; deferred over SL-16)
  ├─ Inherit G4 + G5.S6-* 
  └─ Run 14-day paper before promotion

THEN: Phase C4 (SL-16) port (riskiest; HEDGING dual-leg)
  ├─ Inherit G4 + G5.S16-*
  ├─ S16-1 dual-leg restart test is the merge gate
  └─ Run 21-day paper before promotion
```

Reorder rationale: SL-16 last because HEDGING dual-leg is the highest implementation risk; getting G4 + 2 more ports under our belt first means we have a much stronger foundation. SL-06 before SL-16 because DeadfishState persistence (S6-1) is a useful trial run for the more complex SL-16 dual-leg persistence (S16-1).

---

## 6. What Would Make A Senior PM Sign Off On Live Capital

Five questions a quant PM asks before allocating dollars. Today's answers in **bold**.

1. **What is your evidence of statistical significance vs random?** → "Backtest Sharpe on W9 OOS." **Insufficient.** Need MC bootstrap CI, purged-CV, Bonferroni for 6-sub-signal stacks (SL-08, SL-05).
2. **What happens to PnL when funding is adverse?** → "TBD." **Crime of omission.** QF-7 explicit in the plan; not done.
3. **What happens when the container restarts mid-trade?** → "PositionMetadataMixin reloads." **Incomplete.** `_realized_pnl_tally`, `_today_baseline_equity`, `entry_sequence`, `_hard_floor_stops`, aggregator state — all reset.
4. **What's the maximum drawdown the strategy can take before it stops trading?** → "8% daily kill." **Misleading.** Daily kill halts entries, not exposure. No multi-day cumulative breaker. No flatten action.
5. **What evidence do you have the live edge will match backtest?** → "Smoke test ±5% W9 trade count." **Necessary but not sufficient.** No slippage modeling, no fill-quality measurement, no live-vs-backtest reconciliation harness.

Until 4 of 5 of these have green answers, **the strategies belong in paper mode, not live capital**.

---

_— End of original §1–§6. The extension below was added 2026-05-15 after the user pushed back on the audit covering only 5 of 9 fleet strategies. —_

---

## 7. Audit Extension — Existing 4 Live Strategies

The plan §0 declared the existing 4 live strategies out of scope for migration in this workstream. But cross-cutting findings (CX-*) may still apply. **Critical finding from extension research**: the existing strategies are NOT uniformly mature. S6 AT-V11 HO is the gold standard; S11 NS4DCA CTL is missing core fill-event handlers despite running live capital.

### 7.0 Cross-cutting findings — coverage matrix across all 9 strategies

Cell legend: ✓ = pattern present and complete · ⚠ = present but partial · ❌ = missing · n/a = doesn't apply

| Cross-cut | S1 V1C | S1 V1.2 | S6 AT-V11 | S11 NS4DCA | SL-08 | SL-11 | SL-05 | SL-06 | SL-16 |
|---|---|---|---|---|---|---|---|---|---|
| **CX-1** Live-equity sizing | ⚠ | ⚠ | ⚠ | ⚠ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-2** Stop / hard-floor rationalized | ⚠ | ⚠ | ⚠ | ⚠ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-3** Realized PnL from fills | ✓ | ✓ | ✓ | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-4a** `on_order_filled` | ✓ (1895) | ✓ (1842) | ✓ (2198) | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-4b** `on_order_rejected` | ✓ (1904) | ✓ (1851) | ✓ (2352) | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-4c** `on_position_opened/closed` | ✓ | ✓ (2450,2504) | ✓ | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-4d** `on_mark_price` / `on_quote_tick` | ✓ | ✓ (1898) | ✓ (2415) | ✓ (1552 via QT) | ❌ | ❌ | n/a | n/a | n/a |
| **CX-5** entry_sequence persisted | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-6** Hard-floor tracking on restart | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-7** Funding-cost accounting | ❌ | ❌ | ❌ | n/a (spot) | ❌ | ❌ | n/a | n/a | partial (gate only) |
| **CX-8** Concentration/correlation cap | ❌ | ❌ | ⚠ (regime-based) | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-9** RSI [0,1]→[0,100] | n/a | n/a | n/a | ⚠ | ✓ | ✓ | n/a | n/a | n/a |
| **CX-10** Specific exception catches | partial | partial | partial | partial | ❌ | ❌ | n/a | n/a | n/a |
| **CX-11** Daily-kill flatten action | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-12** Baseline/tally persisted on restart | partial (peak via Redis) | partial | partial | partial | ❌ | ❌ | n/a | n/a | n/a |
| **CX-13** Universe-empty boot assert | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| **CX-14** Bar staleness / NaN guards | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | n/a | n/a | n/a |
| `on_save` / `on_load` | ✓ (2024) | ✓ (1965,2015) | ✓ | ✓ (1475) | ⚠ (mixin init only) | ⚠ (mixin init only) | n/a | n/a | n/a |
| `submit_hard_floor_stop` at fill | ⚠ | ⚠ | ✓ (2290) | ⚠ | ❌ (at bar close) | ❌ (at bar close) | n/a | n/a | n/a |

**Headline reuse insight from the matrix**: the G4 helpers don't need to be designed from scratch. **S6 AT-V11 HO (lines 2198-2327) is the reference implementation** for the `on_order_filled` → `_realized_pnl_tally` → `_peak_equity` → hard-floor-at-fill chain. The right G4 work is "extract S6's pattern into a `strategies/shared/order_lifecycle_mixin.py` and have SL-08 / SL-11 / SL-05 / SL-06 / SL-16 inherit it."

### 7.1 S1 V1C — `VisionDonchianV1C_NT.py` (long-only futures)

| ID | Severity | Finding |
|---|---|---|
| V1C-1 | High | CX-1 confirmed — sizing reads `cfg.initial_equity` directly in qty calc (line 2501). `get_strategy_equity` IS imported (line 286) and would degrade gracefully. Easy retrofit. |
| V1C-2 | High | CX-2 confirmed — `hard_floor_pct=0.20` (line 226) vs strategy stoploss in `_open_position`. Need to verify strategy-side stop value. |
| V1C-3 | Med | CX-5: `entry_sequence` not persisted. Restart-collision risk per the same logic as SL-08/SL-11. |
| V1C-4 | Med | CX-6: `_hard_floor_stops` dict in-memory only; restart loses tracking. |
| V1C-5 | Med | CX-7: no funding cost accounting (long-only but still pays/earns funding on futures). |
| V1C-6 | Med | CX-8: no intra-strategy concentration cap; max_open_trades + universe is the only limit. |
| V1C-7 | Med | CX-13: no universe-empty assert. |
| V1C-8 | Low | CX-14: no bar staleness guards. |

### 7.2 S1 V1.2 Bidir — `VisionDonchianV1_2_NT.py` (long+short HEDGING)

| ID | Severity | Finding |
|---|---|---|
| V12-1 | High | CX-1 — `_equity = config.initial_equity` at init (line 491). `_realized_pnl_tally` is fill-driven (line 2521-2525) so live `_equity` updates. **BUT** sizing path still reads cfg.initial_equity at line 2304 ("equity = self._cfg.initial_equity"). Need to verify which equity flows into qty calc. |
| V12-2 | High | CX-2 same as V1C: hard_floor_pct vs strategy stop need rationalization. |
| V12-3 | High | **Bidir = HEDGING dual-leg** — same architecture risk class as SL-16. PositionId minting must distinguish LONG/SHORT. Restart-recovery for both legs must work. The fact that this is live + working is a partial assurance, but the brittleness flagged for SL-16 (S16-1) likely applies here too — just under-exposed. |
| V12-4 | Med | CX-5/CX-6: same restart-state gaps as the rest. |
| V12-5 | Med | CX-7: no funding cost — particularly painful for short-side positions in positive-funding regimes. |
| V12-6 | Med | `_realized_pnl_tally` has a 3-way fallback (line 2521-2525): money.as_double, size_usdt * pnl_pct, plain size_usdt * pnl_pct. The fallbacks are not equivalent — `realized_money` from NT is the exchange-truth; the others are estimates. Document which path actually executes in prod. |

### 7.3 S6 AT-V11 HO — `AdaptiveTrendV11_NT.py` (long+short monthly rebalance)

**Reference implementation. Highest maturity of all 9 strategies.**

| ID | Severity | Finding |
|---|---|---|
| S6-1 | Med | CX-1 — `use_dynamic_capital_for_sizing` flag at line 109 suggests sizing TOGGLES between static and dynamic equity. Confirm the live setting; if `False`, same CX-1 issue as the new ports. |
| S6-2 | Med | CX-2 — `hard_floor_pct=0.20` (line 141) + V11 has `ATR trailing stop is the ONLY exit mechanism` per its docstring. The hard-floor at 20% is broader than the ATR-trail in many cases, so they're not dominance-equivalent here. Still worth documenting. |
| S6-3 | Low | CX-5: entry_sequence not persisted (same as others). |
| S6-4 | Low | CX-6: hard-floor tracking dict in-memory; restart-loss applies. |
| S6-5 | Med | CX-7: no funding cost. AT-V11 holds 6h bars over weeks → funding accumulates significantly. |
| S6-6 | Low | CX-13: no universe-empty assert (universe is dynamic per-month, but a calibration with zero candidates should fail loudly, not silently). |
| S6-7 | n/a | **Strength**: `on_order_filled` (line 2198) is the textbook pattern. Submits hard-floor AT FILL PRICE (line 2290) using `event.last_px` — NOT bar close. SL-08 and SL-11 should mirror this exactly. |

### 7.4 S11 NS4DCA CTL — `Newstrategy4dcaCTL_NT.py` (long-only spot DCA)

**Significant gaps in fill handling for a strategy running real capital.**

| ID | Severity | Finding |
|---|---|---|
| S11-1 | **Critical** | **CX-4a missing — no `on_order_filled` handler at all.** Grep returns 0 hits for `def on_order_filled` in this file. S11 has been live-trading without a fill-event handler. Position entries / exits are tracked via shadow state at submission time (NOT fill time). All the CX-3 PnL-fiction issues apply at maximum severity here. |
| S11-2 | **Critical** | **CX-3 — `_realized_pnl_tally` does NOT exist in this file.** No fill-driven equity tracking. The `_latest_mark` dict (line 496) is populated by `on_quote_tick` (line 1552) but no realized-PnL counterpart. |
| S11-3 | High | CX-1 — `cfg.initial_equity=4097.0` (line 212) hardcoded; `get_strategy_equity` is NOT imported. Sizing reads `equity = self._cfg.initial_equity` at line 1440. Same CX-1 issue. |
| S11-4 | High | `on_order_rejected` / `on_order_denied` also missing. Order rejections are silent in S11. |
| S11-5 | High | CX-2 — `hard_floor_pct=0.12` (line 226) + `STOPLOSS_FLOOR = -0.12` per docstring. **The 0.12 hard-floor is EQUAL to the strategy stoploss.** Race: whichever fires first wins. Same effective behavior either way (both at -12%), but the redundancy is unintentional. |
| S11-6 | Med | CX-5/CX-6: same restart-state gaps. |
| S11-7 | Med | CX-7: **spot account — no funding** (this is the one strategy where CX-7 doesn't apply). |
| S11-8 | Med | CX-8: 152-pair universe + max 15 open. Concentration risk is real (a market dump trips 15 simultaneous DCA entries on correlated alt-coins). |
| S11-9 | Low | `on_save` (line 1475) / `on_load` (line 1489) exist via PositionMetadataMixin — but the persistence is for metadata, not for `_realized_pnl_tally` (which doesn't exist) or `_peak_equity` separately. |

**Note**: S11's gaps may have been intentional (spot account, smaller risk profile, original design predates the fill-handler pattern that S6 / S1 V1.2 later adopted). But they're real gaps in a live system handling real $. **Recommend a separate Phase G7 to retrofit S11 to S6's fill-handler pattern.** Not part of the SLBT workstream per plan §0, but listed here so it's not invisible.

---

## 8. Per-Strategy Detailed Correction Scope

This section converts the cross-cutting + per-strategy findings into concrete actionable tasks with **file:line references for the reuse-source** (where the fix pattern already exists in the codebase).

Each task has the form: `<Strategy>.<Phase>.<Sub> — <task> [<reuse-source>]`

### 8.1 SL-11 ElliotV5HO_30m (slot S5) — Code-complete, NOT Gate-3-ready

Inherits all G4 (cross-cutting) tasks. Plus SL-11-specific:

- **SL-11.G4a** — Replace `cfg.initial_equity` constant in `_open_position` sizing with `get_strategy_equity(self)`. Reuse-source: pattern is `cfg.initial_equity` → `_equity` field updated via `on_order_filled` per S6 line 2313, ported via shared mixin (G4.T2).
- **SL-11.G4b** — Inherit shared `OrderLifecycleMixin` (G4.T2). Implements `on_order_filled` mirroring S6 AT-V11 lines 2198-2327. Maps `coid` → `_pending_entries[coid]`, updates `_realized_pnl_tally` from `event.last_px`, submits hard-floor AT FILL PRICE (not bar close).
- **SL-11.G4c** — Rationalize stoploss vs hard_floor: per the audit, hard_floor=0.12 strictly dominates stoploss=0.189. **Recommend**: raise `hard_floor_pct` to 0.25 (well above the 18.9% strategy stop) so the strategy-side stop fires first. Document the effective stop in STRATEGY.md.
- **SL-11.G4d** — Inherit shared restart-state persistence (G4.T3). `_today_baseline_equity`, `_today_baseline_date`, `_realized_pnl_tally`, `_first_bar_ts[canon]`, `entry_sequence[canon]` to PG. Reuse-source: S1 V1.2 `on_save`/`on_load` at lines 1965/2015 + S6's `_peak_equity` Redis persistence (S6 line 2316-2318).
- **SL-11.S11-1** (port-time finding, deferred from C1): **Wire `Agg5to30.to_dict/from_dict` into NT `on_save`/`on_load`**. The aggregator class has the methods; the strategy doesn't call them. Reuse-source: S1 V1.2 `on_save`/`on_load` pattern.
- **SL-11.S11-3** — Trailing-stop N-bar persistence (suppress single-wick exits). Config-flag, default 1 (current).
- **SL-11.S11-4** — Update STRATEGY.md §5 with actual effective stop after G4c.

### 8.2 SL-08 RalliV1 (slot S4) — Code-complete, NOT Gate-3-ready

Identical G4 inheritance to SL-11. Plus SL-08-specific:

- **SL-08.G4a-d** — Same as SL-11.G4a-d (sizing, lifecycle mixin, stop rationalization, restart state).
- **SL-08.S8-1** (audit): Wire `_metadata_class` properly OR delete `S4EntryMetadata`. Reuse-source: S6 line 2235-2250 (attaches metadata on fill).
- **SL-08.S8-2** (audit): Delete empty `core/signals.py` stub; document the cross-import from `S5/core/signals.py` in a module docstring.
- **SL-08.S8-3** (audit): N-bar persistence for `rsi_fast > rsi_slow` exit signal. Config-flag.
- **SL-08.S8-4** (audit): Anti-regression test asserting EWO low-divisor yields measurably different value from close-divisor at known input.

### 8.3 SL-05 MacheteV8b (slot S2) — Phase C3, NOT STARTED

Inherits all G4 from the START. Plus port-time:

- **SL-05.C3.T1-T14** — full per-port template per execution plan §T1-T14.
- **SL-05.G4-all** — G4 patterns baked in at port start (NOT retrofitted).
- **SL-05.S5-1** — Pre-port statistical robustness check: Bonferroni-corrected significance for 6-sub-signal stack across W1-W9. Add to STRATEGY.md §1.
- **SL-05.S5-2** — Backtest-replay smoke comparing NT-core ATR vs hand-rolled in SSL Channel context. <5% drift required. Reuse-source: hand-rolled `_W14` Wilder ATR pattern in SLBT MacheteV8b lines 397-399.
- **SL-05.S5-3** — Anti-regression test for AwesomeOscillator (O+C)/2 midpoint at the strategy call-site (not just the class).
- **SL-05.S5-4** — `startup_bars` minimum 200+ for Ichimoku span_b stability.
- **SL-05.S5-5** — Persist Ichimoku tenkan_h/kijun_h deques + sub-signal crossover state (prev_tema, prev_macd, prev_ao, prev_fk, prev_fd, prev_rsi10_hl2). Reuse-source: S1 V1.2 deque persistence pattern in `on_save`/`on_load`.
- **SL-05.S5-13** — Hard-floor vs strategy stoploss rationalization: SL-05 strategy stop is -10%, hard_floor default 12% → **strategy stop FIRES FIRST**. Inverse of SL-08/SL-11. Document the effective stop explicitly.

### 8.4 SL-06 ZvwapStrategy (slot S3) — Phase C5, NOT STARTED (paper-first 14d)

- **SL-06.C5.T1-T14** — full per-port template.
- **SL-06.G4-all** — G4 patterns baked in.
- **SL-06.S6-1** **(Critical)** — DeadfishState `to_dict`/`from_dict` wiring into NT `on_save`/`on_load`. Reuse-source: `DeadfishState` class in `strategies/shared/custom_indicators.py` (C0.1.12) already has the methods. Strategy must call them.
- **SL-06.S6-2** — Anti-regression test on ZVWAP `/N` (population std) at threshold-comparison sites, not just the formula.
- **SL-06.S6-3** — Heikin-Ashi state persistence (prev_ha_open, prev_ha_close per canon).
- **SL-06.S6-4** — Tier 2 paper-first 14-day success criterion: 95% Sharpe CI > 0.5 from MC bootstrap, NOT mean PnL > 0.
- **SL-06.S6-5** — TCP4/TCP72 call-site test (open parameter, not close).

### 8.5 SL-16 V1.2 Chandelier (slot S1 cohabit) — Phase C4, NOT STARTED (paper-first 21d)

- **SL-16.C4.T1-T14** — full per-port template.
- **SL-16.G4-all** — G4 patterns baked in.
- **SL-16.S16-1** **(Critical, merge-gate)** — HEDGING dual-leg restart-recovery synthetic test. Reuse-source: S1 V1.2 Bidir is the LIVE dual-leg precedent (`VisionDonchianV1_2_NT.py`). Copy its on_save/on_load shape for the dual-leg case; verify both legs reattach in a kill-mid-trade scenario.
- **SL-16.S16-2** — Funding-cost accounting during position lifetime (not just G2 entry gating). Reuse-source: `FundingPercentile` class (C0.1.14) already exists; extend with a "cumulative funding cost since position open" method.
- **SL-16.S16-3** — Paper-first success criterion: MC bootstrap Sharpe CI > 0.5.
- **SL-16.S16-4** — Daily trade-journal diff vs `s1-vd-v12-bidir`. Implement comparison report.
- **SL-16.S16-5** — Reverse Donchian short signal: verify include/exclude-current-bar convention matches SLBT.

### 8.6 S1 V1C — Live (V1C-1..V1C-8)

**Out of scope per plan §0 — but the audit found gaps. Listing as Phase G7 (separate workstream).**

- **G7.V1C-1** — Sizing wire-up to `get_strategy_equity` (CX-1).
- **G7.V1C-2** — Hard-floor vs stop rationalization (CX-2).
- **G7.V1C-3-8** — restart-state, funding, concentration, bar-guards (per the matrix).

### 8.7 S1 V1.2 Bidir — Live (V12-1..V12-6)

- **G7.V12-1** — Confirm sizing path uses live equity, not cfg.initial_equity at line 2304.
- **G7.V12-2** — Stop / hard-floor rationalization.
- **G7.V12-3** — Dual-leg restart-recovery test (same as SL-16.S16-1; this is the live precedent — verify it actually works).
- **G7.V12-6** — Document which `_realized_pnl_tally` fallback path actually fires in prod (line 2521-2525).

### 8.8 S6 AT-V11 HO — Live (S6-1..S6-6)

**Highest maturity. Use as reference implementation for G4.T2.**

- **G7.S6-1** — Confirm `use_dynamic_capital_for_sizing` flag setting in live config (line 109).
- **G7.S6-5** — Funding-cost accounting. AT-V11 holds 6h bars over weeks; funding accumulates significantly.

### 8.9 S11 NS4DCA CTL — Live (S11-1..S11-9)

**Highest-risk gaps among existing live strategies. Recommended for an urgent Phase G7 retrofit.**

- **G7.S11-1** **(Critical)** — Add `on_order_filled` handler. Reuse-source: S6 AT-V11 lines 2198-2327. Without this, S11 has been running with fill-blind state.
- **G7.S11-2** **(Critical)** — Add `_realized_pnl_tally` driven by fills. Same source as G7.S11-1.
- **G7.S11-3** — Wire `get_strategy_equity` into sizing path.
- **G7.S11-4** — Add `on_order_rejected` / `on_order_denied`.
- **G7.S11-5** — Document the redundant hard_floor=stoploss=0.12 OR raise one.
- **G7.S11-8** — Concentration cap for 152-pair universe.

---

## 9. Sequencing Recommendation (Updated)

The G7 work on existing live strategies is technically outside the SLBT workstream per plan §0, but the audit findings are real. Two paths:

**Path A — Plan-faithful**: Honor §0 boundary. Do G4 (cross-cutting helpers + retrofits to SL-08/SL-11) → C3 → C5 → C4. G7 is a separate workstream tracked but not executed here.

**Path B — Quality-priority**: G7.S11-1, G7.S11-2 (S11 fill handlers) are flagged Critical for a LIVE strategy handling real capital. Detour into G7 first for these urgent items, then resume G4. Risk: deviates from the agreed workstream scope; needs explicit sign-off.

**Recommended: Path A with G7.S11-1/2 escalated to a separate alert.** The audit doc is the deliverable; the user / PM decides whether to fund the G7 workstream.

---

_— End of audit extension. —_

---

## 10. Full Production Wiring Audit (NT-core ↔ NUIBridgeActor ↔ PG ↔ NUI Manager)

_Added 2026-05-15 after the user asked: "check the NUI integration and how the PG DB is maintained in this pass so that the whole idea is formed." The prior cross-cutting findings (CX-1..CX-14) covered algorithm correctness + risk-control gaps. This section covers the **production integration gaps** that prevent SL-08 / SL-11 / future ports from being visible on the NUI dashboard or persisted to PG._

### 10.1 The 3-layer architecture (text diagram)

```
┌──────────────────────────────────────────────────────────────────────┐
│  STRATEGY PROCESS (one Docker container per strategy)                │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  Strategy class (e.g. AdaptiveTrendV11_NTStrategy)              │  │
│  │   • inherits PositionMetadataMixin + SLGateMixin                │  │
│  │   • overrides NT-core hooks: on_order_filled, on_mark_price,    │  │
│  │     on_order_rejected, on_order_canceled, etc.                  │  │
│  │   • on entry fill (S6 line 2263):                               │  │
│  │       record_open(self._pg, symbol=..., qty=event.last_qty, ...)│  │
│  │       self._nui_report_open(sym, meta)                          │  │
│  │       self._nui_client.log("INFO", "[OPEN] ...")                │  │
│  │       submit_hard_floor_stop(strategy=self, ...)                │  │
│  │   • on exit fill (S6 line 2333):                                │  │
│  │       self._pg.log_trade_close(symbol=..., exit_price=..., ...) │  │
│  │       self._nui_report_close(sym, meta, fill_price, pnl)        │  │
│  │       cancel_hard_floor_stop(strategy=self, position_key=sym)   │  │
│  │   • on rejection (S6 line 2358):                                │  │
│  │       notify_rejection(event, strategy_id=cfg.nui_strategy_id)  │  │
│  │   • periodic: self._nui_heartbeat() emits to NUI Manager        │  │
│  │   • publishes ALL events via NT MessageBus (automatic)          │  │
│  └────────────────────────────┬───────────────────────────────────┘  │
│                               │ MessageBus pub/sub                    │
│                               ↓                                       │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  NUIBridgeActor (in-process Actor, separate from Strategy)      │  │
│  │   • registered in run.py via TradingNodeConfig.actors[]         │  │
│  │   • subscribes: events.order.*, events.position.*,              │  │
│  │     events.account.*, signals.kill_switch                       │  │
│  │   • writes to PG: live_trades, order_events, account_snapshots  │  │
│  │   • issues PG NOTIFY for real-time NUI Manager delivery         │  │
│  │   • reconciles NT cache ↔ PG live_trades on startup +           │  │
│  │     periodically (3000+ LoC at strategies/shared/                │  │
│  │     nui_bridge_actor.py)                                         │  │
│  │   • "ADDITIVE — does not replace existing strategy-level         │  │
│  │     PgTradeWriter calls during the transition period"           │  │
│  │     (per docstring lines 463-465)                               │  │
│  └────────────────────────────┬───────────────────────────────────┘  │
└──────────────────────────────│───────────────────────────────────────┘
                               │ INSERT + LISTEN/NOTIFY
                               ↓
┌──────────────────────────────────────────────────────────────────────┐
│  PostgreSQL (nt-v3-postgres container, db: trading_ops)              │
│  Schema in /home/neelesh/NT-V3/postgres/init/ (35 SQL files):       │
│    01_schema.sql           — base                                    │
│    11_trading_ops_schema   — live_trades, capital_pool, etc.         │
│    13_nui_consolidation    — NUI-only columns on live_trades         │
│    14_event_system         — order_events, position_events           │
│    17_order_events         — fill/rejected/canceled persistence      │
│    18_funding_adjustments  — funding_rates by (sym, ts)              │
│    22_reconciliation_log   — recon audit trail                       │
│    25_opening_closing_order_ids — link orders ↔ live_trades rows     │
│    + 26 more (event triggers, retention, idempotency, archive)       │
└──────────────────────────────┬───────────────────────────────────────┘
                               │ LISTEN
                               ↓
┌──────────────────────────────────────────────────────────────────────┐
│  NUI Manager (nt-v3-nui container — separate process)                │
│   • reads PG live_trades to render dashboard                         │
│   • 11 modules in /home/neelesh/NT-V3/nui/manager/:                  │
│       manager.py, db.py, auth.py, pg_endpoints.py, pg_trades.py,     │
│       notifications.py, regime_timeline.py, ui_assets.py,            │
│       upnl_stream.py, commands.py                                    │
└──────────────────────────────────────────────────────────────────────┘
```

### 10.2 What each existing live strategy ACTUALLY does

Cross-referenced grep over the 4 existing + 2 shipped ports. Cells: ✓ = wired and operational · ⚠ = partial · ❌ = missing.

| Integration point | S1 V1C | S1 V1.2 | S6 AT-V11 | S11 NS4DCA | SL-08 | SL-11 |
|---|---|---|---|---|---|---|
| **PG layer** |  |  |  |  |  |  |
| `self._pg = PgTradeWriter(...)` init | ✓ | ✓ | ✓ | ✓ | ❌ | ❌ |
| `record_open(self._pg, ...)` on entry | ✓ | ✓ | ✓ (line 2263) | ✓ | ❌ | ❌ |
| `self._pg.log_trade_close(...)` on exit | ✓ | ✓ | ✓ (line 2333) | ✓ | ❌ | ❌ |
| Fills `live_trades.entry_tag` column | ✓ | ✓ | ✓ | ⚠ | ❌ | ❌ |
| Fills `live_trades.pnl_usdt` column | ✓ | ✓ | ✓ | ❌ (no fill handler) | ❌ | ❌ |
| **NUI layer** |  |  |  |  |  |  |
| `self._nui_client = ...` init | ✓ | ✓ | ✓ (line 1955) | ✓ | ❌ | ❌ |
| `self._nui_heartbeat()` periodic | ✓ | ✓ | ✓ (line 2120) | ✓ | ❌ | ❌ |
| `self._nui_report_open(...)` on entry | ✓ | ✓ | ✓ (line 2257) | ✓ | ❌ | ❌ |
| `self._nui_report_close(...)` on exit | ✓ | ✓ | ✓ (line 2328) | ✓ | ❌ | ❌ |
| `self._nui_client.log(...)` info logs | ✓ | ✓ | ✓ (line 2279) | ⚠ | ❌ | ❌ |
| `notify_rejection(event, ...)` on reject | ✓ | ✓ | ✓ (line 2358) | ❌ | ❌ | ❌ |
| `self._nui_client.set_metadata(...)` | ⚠ | ⚠ | ✓ (line 2471) | ⚠ | ❌ | ❌ |
| **NUIBridgeActor** |  |  |  |  |  |  |
| `NUIBridgeActor` in TradingNodeConfig.actors[] | ✓ | ✓ | ✓ | ✓ | ❌ | ❌ |
| MessageBus → PG bridge active | ✓ | ✓ | ✓ | ✓ | ❌ | ❌ |
| PG live_trades reconciliation on start | ✓ | ✓ | ✓ | ✓ | ❌ | ❌ |
| **Combined effect** |  |  |  |  |  |  |
| Trades visible on NUI dashboard | ✓ | ✓ | ✓ | ⚠ (no fill PnL) | ❌ | ❌ |
| Trades persisted to PG live_trades | ✓ | ✓ | ✓ | ⚠ (open-only, no close PnL) | ❌ | ❌ |
| Operator alerts on rejection (Telegram) | ✓ | ✓ | ✓ | ❌ | ❌ | ❌ |

**Existential implication for SL-08 + SL-11:** they are currently **invisible to operators**. Open positions wouldn't appear on the NUI dashboard; trade history wouldn't be in PG; no Telegram alerts on rejections. The G3 wire-ups from Phase G3 closed the C1-review algorithmic findings but did NOT touch the operational visibility layer.

### 10.3 New cross-cutting findings (production wiring gaps)

| ID | Severity | Finding | Reuse-source |
|---|---|---|---|
| **CX-15** | **Critical** | SL-08 + SL-11 do not instantiate `self._pg = PgTradeWriter(...)`. Trades will never persist to `live_trades`. NUI Manager renders dashboard from `live_trades`; SL-08 + SL-11 will look like "not trading" to operators even when they are. | S6 AT-V11 `_pg` init (search line ~1955 region) + `record_open` import line 207 |
| **CX-16** | **Critical** | SL-08 + SL-11 do not instantiate `self._nui_client`. No heartbeats, no report_open/close, no info logs reach the dashboard. Operators have no view. | S6 AT-V11 line 1955-1956 (`_nui_client`, `_nui_sdk`) + lines 2103-2185 (heartbeat scaffolding) |
| **CX-17** | **Critical** | SL-08 + SL-11 do not register `NUIBridgeActor` in their `TradingNodeConfig.actors[]`. Without the bridge, MessageBus events are not projected to PG. Even if the strategy did emit events, the bridge wouldn't be listening. | S6's `s5-elliot-v5ho-30m.yml` overlay vs `at-v11-ho.yml` overlay — the actor is registered via `ImportableActorConfig` in `nt:` section of strategy_config.yaml. Need to check exactly which file does this — see commit history of S6 + S1 V1.2 overlays. |
| **CX-18** | **High** | SL-08 + SL-11 do not emit `_nui_heartbeat()` on a timer. Docker healthcheck for sibling strategies (s1-vd, at-v11-ho, ns4dca-ctl) reads /tmp/<name>_health from heartbeat. SL-08 and SL-11 do touch `_HEALTH_FILE` from `_heartbeat()` (RalliV1_NT.py:73; ElliotV5HO_30m_NT.py:73), but they don't notify the NUI Manager separately. Healthcheck works; dashboard liveness indicator may not. | S6 line 2185, 2580 `self._nui_heartbeat()` |
| **CX-19** | **High** | SL-08 + SL-11 do not call `notify_rejection(event, strategy_id=cfg.nui_strategy_id)` on order rejection. Critical operational signal — Telegram alerts on rejections is how operators learn the strategy is broken in real time. | `strategies._binance_error_classifier.notify_rejection` (import + invocation per S6 line 2358) |
| **CX-20** | High | Strategies that DO have direct PG writes (existing 4 live) ALSO have the NUIBridgeActor running. The two paths write to the **same** `live_trades` rows. Bridge actor's docstring explicitly calls this "additive — does not replace existing strategy-level PgTradeWriter calls." So there is a **double-write** path active in production. Idempotency is enforced by 33_canonical_trade_idempotency.sql; if that index ever fails or schema drifts, we'd get duplicates. No test covers double-write idempotency under race. | None — system-level design choice |
| **CX-21** | Med | The NUI Manager reads PG `live_trades.pnl_usdt` column. S11 NS4DCA CTL's missing `on_order_filled` means `pnl_usdt` is never populated on close — every S11 trade shows as PnL=NULL on the dashboard. This has been the live state. | S6 line 2333 `log_trade_close(symbol=..., exit_price=...)` populates the column |
| **CX-22** | Med | `record_open` raises `ValueError` on missing/zero qty (per `trade_logging.py` line 7-9 docstring: "boundary contract introduced after BUG-CONFIG-VIS-001"). SL-08 + SL-11 don't have a fill handler, so they'd be tempted to call `record_open` from `_open_position` at submission time with `size_usdt=`. But the docstring says: "Live fill — qty = float(event.last_qty)". The dry-run shortcut path (size_usdt → derived qty) is for backtest only. Live should use the fill event. This forces SL-08/SL-11 to wire fill handlers before any PG persistence works correctly. | trade_logging.py:7-22 docstring spec |

### 10.4 Revised design — full production wiring path

After auditing NT-core natives + NUI integration + PG persistence, the right design is **NOT** a single OrderLifecycleMixin. It's a **three-layer wiring contract** each port must implement, with shared helpers minimizing copy-paste in each layer.

#### Layer 1 — NT-core event overrides (per-port, ~30 LoC)

Each port directly overrides the native NT-core hooks. No mixin wrapping. Uses NT-core data sources directly:

```python
class StrategyName_NTStrategy(PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy):
    def on_order_filled(self, event: OrderFilled) -> None:
        coid = str(event.client_order_id)
        if coid in self._pending_entries:
            self._handle_entry_fill(event)
        elif coid in self._pending_exits:
            self._handle_exit_fill(event)

    def on_order_rejected(self, event: OrderRejected) -> None:
        notify_rejection(event, strategy_id=self.cfg.nui_strategy_id)
        self._pending_entries.pop(str(event.client_order_id), None)
        self._pending_exits.pop(str(event.client_order_id), None)

    def on_order_denied(self, event: OrderDenied) -> None:
        # identical to rejected
        ...

    def on_order_canceled(self, event: OrderCanceled) -> None:
        # cleanup pending shadow dicts
        ...

    def on_order_expired(self, event: OrderExpired) -> None:
        self.on_order_canceled(event)

    def on_mark_price(self, mark: MarkPriceUpdate) -> None:
        # NT-core cache.mark_price(iid) reads this automatically — but we
        # also keep a strategy-local copy for the futures_risk helper that
        # currently reads strategy._latest_mark. See §10.5 for the path.
        self._latest_mark[mark.instrument_id] = mark.value
```

`_pending_entries` and `_pending_exits` are strategy-local shadow dicts. **Justification for keeping them** (vs. relying on `cache.order(coid)`): they carry per-strategy context not in the Order object — e.g., `initial_stop`, `entry_tag` reason. Could use NT-core `cache.order(coid)` for symbol + qty + side + position_id but the per-strategy *intent* metadata still needs a place to live. Shadow dicts are the place.

#### Layer 2 — Fill-event helpers (one shared file, ~80 LoC total)

A new `strategies/shared/fill_handlers.py` provides 4 functions that each port's `_handle_entry_fill` / `_handle_exit_fill` calls:

```python
def handle_entry_fill(strategy, event, pending_entry):
    """Standard entry-fill processing. Called from strategy.on_order_filled
    when coid matches a registered pending entry.

    Steps:
    1. Build per-strategy EntryMetadata (callback: pending_entry["build_metadata"])
    2. PositionMetadataMixin.attach_metadata(pid_str, meta)
    3. record_open(self._pg, ..., qty=event.last_qty, ...)
    4. self._nui_report_open(sym, meta)
    5. self._nui_client.log("INFO", "[OPEN] ...")
    6. submit_hard_floor_stop(strategy=self, ..., entry_price=event.last_px,
       quantity=event.last_qty, position_id=event.position_id)
    """

def handle_exit_fill(strategy, event):
    """Standard exit-fill processing. Reads metadata via mixin; computes PnL
    from event.last_px - position.avg_px_open (NT-core truth); writes:
    1. cancel_hard_floor_stop(strategy=self, position_key=sym)
    2. self._realized_pnl_tally += pnl
    3. self._pg.log_trade_close(symbol=sym, exit_price=event.last_px, ...)
    4. self._nui_report_close(sym, meta, fill_price, pnl)
    """

def handle_rejection(strategy, event):
    """Universal rejection handling: notify_rejection + cleanup pending dicts.
    Called from strategy.on_order_rejected AND on_order_denied."""

def handle_cancel_or_expire(strategy, event):
    """Cancel cleanup with NT-auto cid fallback."""
```

The helpers take `strategy` as their first arg (similar to `submit_hard_floor_stop` pattern). Per-strategy variation lives in:
- The `pending_entry["build_metadata"]` callback the strategy registers
- `_nui_report_open` / `_nui_report_close` per-strategy methods
- Strategy-specific PG schema fields passed as kwargs

#### Layer 3 — NUI client + PG writer wiring (shared init in __init__)

A new `strategies/shared/nui_pg_wiring.py` exposes an `init_nui_and_pg(strategy)` helper:

```python
def init_nui_and_pg(strategy):
    """Standard wiring for self._pg + self._nui_client + self._nui_sdk.
    Reads strategy.cfg.nui_db_path / nui_strategy_id / nui_mode.
    Call from strategy.__init__ AFTER super().__init__(config).
    """
```

The compose overlay still registers `NUIBridgeActor` via `TradingNodeConfig.actors[]` — that's a yaml change, not a code change. Update SL-08 + SL-11's `strategy_config.yaml` to include the bridge actor registration matching the at-v11-ho.yml pattern.

#### What this design does NOT add

- No new abstraction over NT-core hooks (each port overrides them directly).
- No new helper for `_realized_pnl_tally` aggregation — it's just a `+=` in `handle_exit_fill`.
- No replacement for `record_open` / `log_trade_close` — they ARE the PG primitives; we just call them.
- No wrapper around `notify_rejection` — direct call from the rejection handler.

#### What's reused from existing code (no new wheels)

| New code (shared) | Reuse-source |
|---|---|
| `fill_handlers.handle_entry_fill` | S6 AT-V11 lines 2202-2275 — verbatim shape |
| `fill_handlers.handle_exit_fill` | S6 lines 2302-2341 — verbatim shape |
| `fill_handlers.handle_rejection` | S6 lines 2352-2368 |
| `fill_handlers.handle_cancel_or_expire` | S6 lines 2370-2401 |
| `nui_pg_wiring.init_nui_and_pg` | S6 lines ~1955-1990 (NUI client + PG init pattern) |
| `notify_rejection` | already exists in `strategies/_binance_error_classifier` (S6 imports line 2358) |
| `record_open` | already in `strategies/shared/trade_logging.py` |
| `submit_hard_floor_stop` / `cancel_hard_floor_stop` | already in `strategies/shared/hard_floor_stop.py` |
| `PgTradeWriter` (PG client) | from NUI SDK at `nt-v3/nui/sdk/` (S6 imports via from-line not yet fully traced) |

### 10.5 Updated correction scope per strategy (rev 2)

Each NEW port now has 3-layer wiring tasks PLUS the algorithmic G4 work:

**SL-11 + SL-08** (both shipped, both invisible to NUI/PG):
- **CX-15.SL-11**: instantiate `self._pg` + call `record_open` in entry fill handler. Reuse-source S6:2263.
- **CX-15.SL-08**: same shape.
- **CX-16.SL-11**: instantiate `self._nui_client` + emit heartbeats + report_open/close. Reuse-source S6:1955-2185.
- **CX-16.SL-08**: same.
- **CX-17.SL-11**: register `NUIBridgeActor` in strategy_config.yaml's `nt:` section. Reuse-source at-v11-ho.yml or s1-vd.yml.
- **CX-17.SL-08**: same.
- **CX-19.SL-11/SL-08**: wire `notify_rejection` in `on_order_rejected` / `on_order_denied`.

**SL-05 / SL-06 / SL-16** (not yet ported): inherit all CX-15..CX-22 wiring patterns from the start via the new shared helpers. Per-port template T3 must include the 3-layer wiring in the strategy class shell, not bolt it on later.

**Existing 4 live strategies**: per CX-21 (S11 missing pnl_usdt) — flagged for G7 escalation. S6, S1 V1C, S1 V1.2 are fully wired (the reuse-sources for this G4 work).

### 10.6 Revised G4 task list

The original G4.T1-T15 list assumed building from scratch. Revised:

| Task | Source | Effort |
|---|---|---|
| **G4.T1** | `shared/fill_handlers.py` extracting S6 AT-V11 patterns at lines 2202-2401 | M (~80 LoC + tests) |
| **G4.T2** | `shared/nui_pg_wiring.py` extracting S6 init pattern at lines ~1955-1990 | S (~50 LoC + tests) |
| **G4.T3** | restart-state persistence (baseline/tally/first_bar/sequence) — unchanged from rev 1 | M-L |
| **G4.T4** | hard_floor_stop.reload_tracking_from_cache — unchanged | S |
| **G4.T5** | funding_cost.py — unchanged | M |
| **G4.T6** | rsi_canonical helper — unchanged | XS |
| **G4.T7** | bar_guards.py — unchanged | S |
| **G4.T8** | strategy_assertions.py — unchanged | XS |
| **G4.T11** | daily_kill_action flatten — unchanged | M |
| **G4.T12** | concentration.py — unchanged | M |
| **G4.T13** | specific exception catches — unchanged | XS |
| **G4.T14** | @dataclass(slots=True) — unchanged | XS |

Then retrofit SL-08 + SL-11:
- **SL-08.G4 retrofit**: ~6 changes (override on_order_*, override on_mark_price, init _nui_client + _pg, register NUIBridgeActor in yaml, call new fill_handlers.handle_*, remove the hardcoded `_realized_pnl_tally += notional * pnl_pct` from `_close_position`). ~100 LoC net change.
- **SL-11.G4 retrofit**: identical shape + the aggregator persistence wire-up (S11-1 deferred from C1).

### 10.7 Open design question

Still need to confirm before any code: **does NT-core's `Position.avg_px_open` give us the right entry price for PnL computation, or do we need to track our own?**

S6 line 2312 uses `self._calc_pnl(meta, fill_price)` — a strategy-side computation taking the stored `meta.entry_price`. S1 V1.2 line 2521 uses `realized_money.as_double()` — NT-core's number from the Position object directly.

Both work; the V1.2 path is more aligned with NT-core. Recommend: in the new shared helpers, prefer `position.realized_pnl.as_double()` (NT-core) and fall back to `(event.last_px - position.avg_px_open) * event.last_qty` if Position is None.

Need to verify in NT-core source that `position.realized_pnl` is reliably populated for closed legs in HEDGING mode before committing.

---

_— End of §10. —_

---

## 11. NT-core Deep Audit Findings + §10.7 Resolution

_Added 2026-05-15. Read-only Explore-agent audit of `/home/neelesh/NT-V3/nautilus_core/` (the authoritative vendored source built into `nt-v3-nautilus-runner:latest` per `runner/Dockerfile`). Goal: ground L1+L2+L3 design in NT-core primitives, resolve the §10.7 PnL-source question, and dismiss any unfounded concerns from §10._

### 11.1 Verified NT-core primitives (file:line)

| # | Primitive | Verdict | Citation |
|---|---|---|---|
| 1 | `Position.realized_pnl` (HEDGING close) | Reliable; computed in `_handle_buy/sell_order_fill` when position flips to FLAT | `nautilus_core/nautilus_trader/model/position.pyx:889-957` |
| 2 | `Position.avg_px_open` / `avg_px_close` | Reliable; `avg_px_open` set on first fill, `avg_px_close` weighted-avg on closing fills | `position.pyx:95-96, 568-569, 907-913, 942-948, 962-966` |
| 3 | `OrderFilled` event shape (`last_qty`, `last_px`, `position_id`, `commission`, `trade_id`, `client_order_id`) | All non-None at `on_order_filled` time (engine assigns `position_id` before strategy sees it) | `model/events/order.pyx:4570-4619`; engine assigns at `execution/engine.pyx:1427-1463` |
| 4 | `self.cache.position(event.position_id)` lookup | Canonical; reliable post-first-fill | `execution/engine.pyx:1650-1664` (cache add); `model/position.pyx:532-590` (apply) |
| 5 | `Cache.positions_open(strategy_id=...)` filter | **Works** — filter is honored via `position_open_ids(strategy_id=...)` | `cache/cache.pyx:5362-5395` |
| 6 | `Portfolio.realized_pnl(...)` / `realized_pnls(...)` strategy filter | **MISSING** — neither accepts `strategy_id`; both aggregate across all strategies on the account | `portfolio/portfolio.pyx:866-895, 1110-1139` |
| 7 | `on_order_filled/rejected/canceled/expired/denied` Strategy hooks | All `cpdef void` no-op defaults; safe to override | `trading/strategy.pyx:723, 563, 595, 611, 499` |
| 8 | `on_position_opened/changed/closed` Strategy hooks | Same — no-op defaults | `trading/strategy.pyx:755, 771, 787` |
| 9 | `on_mark_price` hook | Lives on **Actor base** (not Strategy); Strategy inherits it. S6 uses correctly via `subscribe_mark_prices()` + override | `common/actor.pyx:490, 1730, 4359-4379` |
| 10 | MessageBus topics | **Already strategy-scoped**: `events.order.{strategy_id}`, `events.position.{strategy_id}`, `events.fills.{instrument_id}`, `events.cancels.{instrument_id}` | `execution/engine.pyx:859-886` |
| 11 | HEDGING PositionId scheme | NT-core's native generator emits `P-YYYYMMDD-TRADER-STRAT-N{F}` which is **one-way only**. The `-LONG`/`-SHORT` suffix is a **mandatory Binance adapter contract** parsed at `nautilus_trader/adapters/binance/common/enums.py:666-671` and `binance/execution.py:734`. `strategies/shared/position_id.py:35` is the canonical builder | confirmed |
| 12 | `Position.opening_order_id` / `closing_order_id` | Populated and reliable for first-open / last-close (`client_order_id`) | `position.pyx:81-82, 561-562, 623` |

### 11.2 Dismissed §10 concerns (false alarms)

| §10 concern | Status | Reason |
|---|---|---|
| "Strategy base has no `on_mark_price`" | **Dismissed** | Lives on Actor base (`actor.pyx:490`); Strategy inherits. S6 implementation at line 2405 is correct. |
| "Our `S4-RALLI-<sym>-<seq>-<LONG\|SHORT>` PositionId may conflict with NT-core's internal scheme" | **Dismissed** | The `-LONG`/`-SHORT` suffix is a **hard Binance adapter contract**, not a convention. NT-core's native `PositionIdGenerator` only works in one-way mode. Our `strategies/shared/position_id.py:35` helper is the correct path. |

### 11.3 Confirmed §10 concerns (new caveats added)

| Concern | New caveat | Mitigation |
|---|---|---|
| `Portfolio.realized_pnl*()` aggregates across all strategies on shared account | Confirmed unsafe for per-strategy daily-kill arithmetic | **Use `sum(p.realized_pnl.as_double() for p in self.cache.positions(strategy_id=self.id))`** — NT-core source of truth + correct scoping. Eliminates the need for strategy-local `_realized_pnl_tally`. |
| `realized_pnl` only deducts commission when `commission.currency == settlement_currency` (`position.pyx:897-900, 932-935`) | Binance USDT-M perp with USDT fills: settlement = USDT, commission = USDT — **OK by default**. If account ever enrolls BNB fee discount, commission would silently NOT deduct | **Boot-time check + runtime divergence shadow** (see §11.4). |
| `position_id` can be None on the wire for HEDGING fills | Engine assigns before strategy receives the event | Use `event.position_id` directly in `on_order_filled` — safe. |

### 11.4 §10.7 RESOLVED — PnL source for L2 fill_handlers.py

**Decision: HYBRID — NT-core primary, strategy-stored shadow as defensive cross-check.**

```python
# strategies/shared/fill_handlers.py — _resolve_close_pnl (~15 LoC)
position = strategy.cache.position(event.position_id)  # finding #4
nt_pnl = float(position.realized_pnl.as_double()) if position and position.realized_pnl else None

shadow_pnl = None
if meta and meta.entry_price is not None:
    direction_sign = 1.0 if meta.direction == "long" else -1.0
    shadow_pnl = (float(event.last_px) - float(meta.entry_price)) * float(event.last_qty) * direction_sign

if nt_pnl is not None and shadow_pnl is not None:
    if abs(nt_pnl - shadow_pnl) / max(abs(nt_pnl), abs(shadow_pnl), 1e-9) > 0.005:
        strategy.log.warning(
            f"PnL divergence > 0.5% on {symbol} close: nt={nt_pnl:.4f} shadow={shadow_pnl:.4f}. "
            "Check commission currency (BNB fee discount enrolled?)."
        )

final_pnl = nt_pnl if nt_pnl is not None else shadow_pnl
```

**Rationale:**
- **Primary** is `position.realized_pnl` (NT-core source of truth, audit finding #1) — eliminates strategy-side PnL math duplication.
- **Shadow** is strategy-stored entry_price * qty arithmetic (S6 verbatim shape) — catches the BNB-commission-currency edge case + any future NT-core regression.
- **0.5% divergence threshold** is wider than rounding noise (NT-core uses Decimal/Quantity types; strategy uses float) but tight enough to catch real commission misses.

### 11.5 New design notes for L2 + L3

Folding the audit into the §10.4 design:

**L2 `fill_handlers.py`** — extra primitives now confirmed safe:
- `handle_entry_fill(strategy, event, meta)` reads `position.avg_px_open` (finding #2) to **double-check** the stored `meta.entry_price` matches NT-core's average — log warning on divergence (partial fills, slippage).
- `handle_exit_fill(strategy, event, meta)` uses the §11.4 hybrid PnL.
- `handle_rejection(strategy, event)` reuses S6 line 2358's `notify_rejection(event, strategy_id=cfg.nui_strategy_id)` shape verbatim.

**L3 `nui_pg_wiring.py`** — NUIBridgeActor topic subscription:
- Per finding #10, the actor already subscribes to `events.order.{strategy_id}` (and the equivalent position topics). **No payload-level strategy_id stamping required** — topic filter does it.
- `init_nui_and_pg(strategy)` wires: `strategy._pg = PgTradeWriter(...)`, `strategy._nui_client = NuiClient(...)`, `strategy._nui_sdk = ...`, and ensures NUIBridgeActor is registered in the run.py `TradingNodeConfig.actors[]` list.

**Per-strategy daily-kill** (new G4 helper):
```python
# strategies/shared/daily_kill.py — replaces strategy-local _realized_pnl_tally
def get_strategy_realized_pnl_today(strategy) -> float:
    """NT-core source of truth, scoped by strategy_id (audit findings #5+#6)."""
    return sum(
        p.realized_pnl.as_double()
        for p in strategy.cache.positions(strategy_id=strategy.id)
        if p.realized_pnl is not None and p.ts_closed is not None
        and _is_today(p.ts_closed, strategy.clock)
    )
```
- Replaces the `_realized_pnl_tally` field in SL-08/SL-11.
- For existing live strategies (S1/S6/S11): the existing `_realized_pnl_tally` becomes the **shadow**, with a divergence-warning hook (same pattern as §11.4).

### 11.6 Final 3-layer design (post-audit)

| Layer | Files | LoC | Notes |
|---|---|---|---|
| **L1** per-port | inline `on_order_filled` / `on_order_rejected` / `on_order_canceled` / `on_order_expired` / `on_mark_price` in each strategy class | ~30 LoC each | Delegates to L2 helpers |
| **L2 shared** | `strategies/shared/fill_handlers.py` (entry/exit/reject/cancel) | ~120 LoC | §11.4 hybrid PnL; §11.5 avg_px_open cross-check; reuses `record_open` + `log_trade_close` + `notify_rejection` + `submit_hard_floor_stop` + `cancel_hard_floor_stop` |
| **L2 shared** | `strategies/shared/daily_kill.py` (`get_strategy_realized_pnl_today`) | ~30 LoC | NT-core source of truth per audit #5+#6 |
| **L3 shared** | `strategies/shared/nui_pg_wiring.py` (`init_nui_and_pg`) | ~50 LoC | Idempotent; safe in on_start |
| **L3 shared** | compose YAML actors[] registration for NUIBridgeActor (per strategy) | ~10 LoC each | Already done for 4 live strategies; missing on SL-08/SL-11 (CX-15..CX-19) |

### 11.7 Open boot-time check

Add to `on_start()` (or a startup helper): if commission-currency on first order is not USDT, log ERROR and require operator ack. This catches the BNB-fee-discount silent-miss case before it has a chance to corrupt PnL accounting.

```python
# strategies/shared/boot_checks.py
def assert_commission_currency_safe(account, settlement_ccy="USDT"):
    # Read most-recent fill commission currency from cache
    # If != settlement_ccy: log.error + raise (configurable: warn-only)
```

---

_— End of §11. —_

---

## 12. Adversarial Audit of the L1+L2+L3 Plan (PRE-CODE)

_Added 2026-05-15 at user request: "do adversarial audit of the plan before development starts." Senior-dev pass + parallel Explore-agent audit. 15 findings, 4 CRITICAL — design is NOT code-ready until items 1-14 are addressed._

### 12.1 Findings (severity-ordered)

**CR-1 [CRITICAL] `OrderLifecycleMixin` already exists, plan ignored it**
- **Evidence**: `strategies/shared/order_lifecycle_mixin.py:60-161` — 161 LoC super()-chain mixin covering all 16 NT order event types with DEBUG (success) + WARNING (denial-class) logging. **Zero strategy consumers** (grep returns only the module's own self-reference + docstrings).
- **Impact**: L1 design proposes new per-port `on_order_*` overrides without acknowledging the mixin. Two competing patterns ship → MRO ambiguity + duplicate logging.
- **Decision needed**: (a) delete the mixin (folds logging into L2 fill_handlers + a tiny per-port wrapper), or (b) wire it into the canonical MRO (`OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy`) and have L1 overrides call `super().on_order_*` after the L2 helper returns.

**CR-2 [CRITICAL] S1 V1C / V1.2 already have `on_order_filled` — different write semantics**
- **Evidence**: `S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py:1895` (`def on_order_filled`); also `on_position_opened` at 2663 and `on_position_closed` at 2726. These strategies write to `live_trades` at **entry-decision time** via `record_open` before the order even fills.
- **Impact**: SL-08/SL-11 plan writes at **fill time**. If we adopt the fill-time pattern only on the new ports, we have a fleet split: half write at decision, half at fill. PG `live_trades` integrity model becomes inconsistent. NUIBridgeActor double-write risk worse on one half than the other.
- **Decision needed**: pick ONE canonical write moment for the whole fleet, document it in the mixin composition guide, and gate per-port deviation behind written justification.

**CR-3 [CRITICAL] S11 NS4DCA is LIVE without `on_order_filled` — production hazard**
- **Evidence**: `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py` — grep `def on_order_filled|def on_position_opened|def on_position_closed` returns ZERO matches. Confirmed by the §10.2 audit.
- **Impact**: On exit fills, **`cancel_hard_floor_stop` never fires**. If a hard-floor stop order exists on the exchange and the manual close SELL arrives at nearly the same moment, both can fill — position flips short. On a live shared account this is a real-money catastrophic failure mode.
- **Decision needed**: **escalate S11 fill-handler retrofit OUT of G7 into IMMEDIATE.** Build a minimal `on_order_filled` for S11 first (just `cancel_hard_floor_stop` on exit), retroactively gain PG visibility, then continue with SLBT work.

**CR-4 [CRITICAL] `daily_kill.py` design assumes cache retains closed positions across restart**
- **Evidence**: `cache.pyx:5327` `cache.positions(strategy_id=)` includes both open+closed (uses `position_ids()`, not `position_open_ids()`). Closed positions stay in `self._positions` dict (line 139) until `purge_closed_positions(ts_now, ...)` is called explicitly (line 893) — purge is opt-in. BUT on container restart, cache is rebuilt via `load_positions()` (line 455) from the cache database; whether closed positions reload depends on the cache DB config. Currently the fleet uses NT cache + PG projection (WS-2 reconciliation), so the cache database may or may not be the in-process Cache — needs verification.
- **Impact**: If a strategy closes a -3% trade in the morning, restarts at noon (deploy), reopens to +2% by end-of-day — `daily_kill.py` may see only +2% and miss the daily-kill trigger. The fleet's daily-kill mechanism becomes restart-dependent.
- **Decision needed**: do NOT replace `_realized_pnl_tally` field directly. Either (a) persist the tally to PG `strategy_state` and reload on `on_start()`, or (b) query PG `live_trades` for today's closed-row PnL sum at startup. The cache is not the source of truth for cross-restart daily PnL.

**HI-5 [HIGH] Commission-currency boot check has no defined trigger**
- **Evidence**: §11.7 proposes `assert_commission_currency_safe(...)` but doesn't specify when. `on_start()` is too early (no fills yet). `on_order_filled` first-time needs explicit `self._first_fill_seen` state tracking.
- **Decision needed**: specify the hook explicitly — either (a) preflight via `cache.account()` config check at startup if BNB-discount enrollment is queryable, or (b) one-shot fill-time check with `self._commission_ccy_checked: bool` flag.

**HI-6 [HIGH] NUIBridgeActor INSERT deduplication unverified**
- **Evidence**: `nui_bridge_actor.py:463-465` docstring says "additive — does not replace existing strategy-level PgTradeWriter calls during the transition period." Actor subscribes wildcard `events.position.*` (line 661 region). Strategy-side `record_open` also writes to `live_trades`. No code citation in the docstring on how the actor dedupes against strategy-side rows.
- **Impact**: SL-08/SL-11 retrofit + bridge registration = double-write potential. Each open trade may produce one strategy-side row (status='open') + one bridge-side row (also status='open').
- **Decision needed**: read NUIBridgeActor's `live_trades` INSERT branch end-to-end before adding bridge registration to SL-08/SL-11. If duplicate, design either (a) bridge skips when strategy-side row exists (lookup by nt_position_id + open status), or (b) strategy-side write goes away in favor of bridge-only.

**HI-7 [HIGH] HEDGING dual-leg same-bar fill ordering**
- **Evidence**: `position.pyx:889-957` computes `realized_pnl` inside the `apply()` call on each OrderFilled. Two simultaneous fills on LONG and SHORT legs of the same instrument produce two `on_order_filled` events. The order they arrive is not guaranteed. If `handle_exit_fill` for LONG reads `position.realized_pnl` while SHORT's apply is mid-flight, no ordering guarantee.
- **Decision needed**: NT-core is single-threaded per TradingNode; the events fire sequentially on the event loop. But verify via `data_engine.pyx` / `execution/engine.pyx` whether OrderFilled apply-then-publish is atomic per event. Otherwise add an explicit `position.is_closed` guard in handle_exit_fill before reading `realized_pnl`.

**HI-8 [HIGH] Backtest-before-swap rule violated — hard-floor stop timing change**
- **Evidence**: SL-08 + SL-11 currently submit hard-floor at bar-close. §10/§11 design changes to fill-price (matches S6). Backtest-before-swap is a global rule from CLAUDE.md feedback memories. SL-08 W3 (2022H2) already has 31-trade significance issues per §2.1 S8-3.
- **Decision needed**: gate the hard-floor timing change behind a 30-day backtest replay comparison. If trade-count drift >5% or Sharpe drift >0.2, the change becomes config-flagged.

**HI-9 [HIGH] Agg5to30 persistence — already flagged as S11-1, defer is wrong**
- **Evidence**: `strategies/shared/aggregation.py:50-60` has `to_dict`/`from_dict` BUT no strategy class calls `on_save`/`on_load` to invoke them. SL-11 deferred this to G5.
- **Impact**: Container restart mid-30m bar loses 5-25 min of accumulated 5m bars → wrong indicators for ~1 hour post-restart. This is a hard correctness bug, not a polish item.
- **Decision needed**: lift S11-1 from G5 deferral → G4 immediate. Wire `on_save`/`on_load` before SL-11 gate-3.

**HI-10 [HIGH] MRO fragility — no canonical mixin order published**
- **Evidence**: `RalliV1_NT.py:100-105` (and analogues across the fleet) declare `[PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]`. If OrderLifecycleMixin is later added per CR-1(b), each strategy must update its inheritance ORDER (C3 linearization depends on MRO). No canonical order documented.
- **Decision needed**: write `strategies/shared/MIXIN_ORDER.md` defining the canonical order, plus a unit test (`test_mixin_mro.py`) that asserts each port strategy's MRO matches.

**HI-11 [HIGH] L2 `handle_entry_fill` assumes PositionMetadataMixin without declaring dependency**
- **Evidence**: §10.4 step 1 calls `PositionMetadataMixin.attach_metadata(...)`. If a port (SL-05 / SL-06 / SL-16) doesn't inherit the mixin, runtime AttributeError on first entry fill.
- **Decision needed**: `fill_handlers.handle_entry_fill` asserts `hasattr(strategy, "attach_metadata")` at the top with a clear error message. Document the dependency in `MIXIN_ORDER.md`.

**ME-12 [MEDIUM] Partial-exit `position.realized_pnl` returns ZERO until FLAT**
- **Evidence**: §11.1 confirms `realized_pnl` computes only when position flips to FLAT (`position.pyx:889-957`). Partial exits do not satisfy this — `realized_pnl` stays unchanged. §11.4 hybrid-PnL falls through to NT-core in this case → ZERO recorded.
- **Decision needed**: in `_resolve_close_pnl`, detect partial exit via `cache.position(event.position_id).quantity > 0` post-fill and switch to the shadow arithmetic formula. Only use `position.realized_pnl` when the leg is flat.

**ME-13 [MEDIUM] Cache retention across restart undocumented**
- **Evidence**: `cache.pyx:447` `cache_positions()` loads from `self._database.load_positions()`. The retention behavior across container restart depends on the cache database backend (currently NT cache + PG projection per WS-2).
- **Decision needed**: read `cache_postgres_database.pyx` (or wherever the cache database backend is) to verify whether closed Position objects survive restart. If not, CR-4's PG-backed approach is mandatory.

**ME-14 [MEDIUM] NUIBridgeActor per-container concurrency**
- **Evidence**: §10.4 L3 design proposes registering NUIBridgeActor in `TradingNodeConfig.actors[]` per strategy container — meaning each of 9 containers runs its own actor instance, all writing to the same PG `live_trades`. Actor topic is wildcard (`events.position.*`).
- **Impact**: 9 actors observing 9 strategies → cross-talk? Each actor subscribes wildcard but should only see its own container's strategy events (per finding #10 of §11.1, topics are strategy-scoped). Need to verify whether wildcard subscription crosses TradingNode boundaries or stays within the local MessageBus.
- **Decision needed**: confirm via `nui_bridge_actor.py` constructor / subscription code that each actor only sees its own strategy's events (single-strategy-per-container architecture). If yes, finding dissolves. If no, design needs a central bridge container.

**ME-15 [MEDIUM] L2 test fixtures missing**
- **Evidence**: `OrderFilled` has 19+ cdef readonly fields, all non-None at construction (`model/events/order.pyx:4570-4619`). Tests for L2 helpers need a realistic event constructor.
- **Decision needed**: build `strategies/shared/test_fixtures.py` with `make_test_order_filled(symbol, qty, px, position_id, side, ...)` factory using NT-core's actual `OrderFilled.__init__`. Avoid Mock objects.

### 12.2 Findings the audit was wrong about

| Audit claim | Reality |
|---|---|
| "cache.positions returns OPEN only" | False — `cache.pyx:5327` `positions()` uses `position_ids()` (all). `positions_open()` is separate. CR-4 reframed to the cross-restart retention concern. |
| "S1 V1C VisionDonchianV1C_NT.py:710 has on_order_filled" | Line number wrong; actual line is 1895. Existence confirmed; CR-2 stands. |

### 12.3 Severity summary

| Severity | Count | Blockers |
|---|---|---|
| CRITICAL | 4 | CR-1, CR-2, CR-3, CR-4 |
| HIGH | 7 | HI-5..HI-11 |
| MEDIUM | 4 | ME-12..ME-15 |
| **Total** | **15** | **11 blocking** |

### 12.4 Plan corrections required before code lands

1. **Decide OrderLifecycleMixin fate** — delete or wire into MRO (CR-1).
2. **Pick canonical write moment** — at-decision (S1 pattern) vs at-fill (S6 pattern) — for the whole fleet (CR-2).
3. **Escalate S11 fill-handler retrofit to IMMEDIATE** — minimal `on_order_filled` for `cancel_hard_floor_stop` only, before any SLBT work (CR-3).
4. **Replace `daily_kill.py` design** — persist tally to PG `strategy_state` OR query PG `live_trades` at startup; do not rely on cache for cross-restart correctness (CR-4).
5. **Verify NUIBridgeActor dedup** — read its `live_trades` INSERT branch end-to-end before any retrofit (HI-6).
6. **Verify NUIBridgeActor topic scoping** — wildcard `events.position.*` per-container should be local; confirm (ME-14).
7. **Gate hard-floor timing change behind a backtest** — 30-day replay, ≤5% trade-count drift gate (HI-8).
8. **Lift S11-1 (Agg5to30 persistence) to G4** — wire `on_save`/`on_load` (HI-9).
9. **Document MIXIN_ORDER.md + add MRO unit test** (HI-10, HI-11).
10. **Partial-exit handling in `_resolve_close_pnl`** — switch to arithmetic when leg not yet flat (ME-12).
11. **Boot-check trigger** — explicit one-shot first-fill flag or startup preflight (HI-5).

### 12.5 Sequencing impact

The audit shifts the next step from "build L2 fill_handlers.py" to **"resolve the 4 CRITICAL plan corrections + verify the 3 NUIBridgeActor/cache assumptions first."** Concretely:

1. Hotfix S11 on_order_filled (1 hour) → ship to live ASAP (CR-3).
2. Read NUIBridgeActor INSERT path + cache_database backend (2 hours of investigation, no code).
3. Decide write-moment + OrderLifecycleMixin fate (1 hour design decision).
4. Update §10.4 design + write `MIXIN_ORDER.md`.
5. THEN start TDD on L2.

---

_— End of §12. —_

---

## 13. Audit Corrections — Two of Four CRITICALs Are False Positives

_Added 2026-05-15 after deeper read of S11 NS4DCA + S1 V1C exit flows. Per the operating rule "always verify before destroying" — audits are themselves subject to verification. The user's pre-hotfix request "inspect S11's current exit flow first" was the right call; it surfaced that two findings rest on grep misses, not real defects._

### 13.1 CR-3 [DISMISSED] — S11 NS4DCA is correctly wired

**False alarm.** S11 NS4DCA uses the legacy `on_event(self, event)` dispatch pattern (NT-core hook at `common/actor.pyx:638`, invoked via `handle_event` at `actor.pyx:4628-4648`). The audit's grep for `def on_order_filled` returned zero because the method doesn't exist by that name — but **the fill-handling logic IS there**, with full coverage:

| Event | Handler in `on_event` | Action |
|---|---|---|
| `OrderFilled` (entry) | `Newstrategy4dcaCTL_NT.py:1268` | `attach_metadata`, `record_open`, `submit_hard_floor_stop` |
| `OrderFilled` (exit) | `Newstrategy4dcaCTL_NT.py:1327` | `cancel_hard_floor_stop`, `detach_metadata`, `log_trade_close` |
| `OrderDenied` / `OrderRejected` | `Newstrategy4dcaCTL_NT.py:1379` | `notify_rejection(event, strategy_id=...)` |
| `OrderCanceled` / `OrderExpired` | `Newstrategy4dcaCTL_NT.py:1388` | cleanup |

**Verdict**: no production hazard. No double-exit risk. No hotfix needed. The strategy's PG persistence and NUI visibility work today.

**Lesson**: the audit agent generalized from `on_order_filled` to mean "per-event hook" only. NT-core supports BOTH the legacy `on_event` dispatch (one method, isinstance-checked) AND the modern per-event hooks (`on_order_filled`, etc.) — they're equivalent. The plan should document both patterns as valid.

### 13.2 CR-2 [DISMISSED] — Fleet writes at fill time uniformly

**False alarm.** Audit claimed S1 V1C writes to `live_trades` at "decision time" via `record_open` at line 1588. Actual flow:

| Path | File:line | When |
|---|---|---|
| Live `record_open` | `VisionDonchianV1C_NT.py:2698` (inside `on_position_opened`) | **At fill time** — NT engine fires `on_position_opened` AFTER the order fills |
| Dry-run `record_open` | `VisionDonchianV1C_NT.py:1588` (inside the entry branch when `self._cfg.dry_run is True`) | Decision time — but **dry-run only**, no real fill exists |

So all three live patterns (S6 `on_order_filled`, S1 `on_position_opened`, S11 `on_event` → isinstance OrderFilled) write at fill time. The fleet is consistent. The audit's "decision-vs-fill split" doesn't exist.

**Verdict**: no fleet-wide retrofit needed for write-moment alignment.

**Updated CR-2 design implication**: the L2 `fill_handlers.py` can adopt any of the three method shapes; the **moment** is what matters, and that's already canonical. Recommend the per-event hook shape (S6/S1) because it's more discoverable than the on_event isinstance ladder (S11), but S11 doesn't need migration.

### 13.3 CR-1 [CONFIRMED, user approved wire-in]

`OrderLifecycleMixin` exists, has zero consumers. User decision (2026-05-15): wire into canonical MRO `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]`. L1 per-port body runs L2 helpers then calls `super().on_order_*` to fall into the mixin's structured-logging chain.

### 13.4 CR-4 [CONFIRMED, user approved hybrid]

Daily-kill durability: **PG `live_trades` PRIMARY + NT-core cache FALLBACK**.

- `daily_kill.get_strategy_realized_pnl_today(strategy, pg)`:
  1. First read: `SELECT COALESCE(SUM(pnl_usdt), 0) FROM live_trades WHERE strategy_id = ? AND status = 'closed' AND exit_ts >= today_start_utc`. PG is the durable ledger; survives container restart.
  2. Fallback (PG unavailable or zero rows): `sum(p.realized_pnl.as_double() for p in cache.positions_closed(strategy_id=self.id) if today)`. Cache reflects current process's recent closes.
  3. Log warning when fallback path is taken (alerts on PG outage).
- Eliminates strategy-local `_realized_pnl_tally` field. Replaces with this single function call at the daily-kill check site.

### 13.5 Revised severity table (post-corrections)

| Severity | Original | Revised | Notes |
|---|---|---|---|
| CRITICAL | 4 (CR-1..CR-4) | **2** (CR-1, CR-4) | CR-2, CR-3 dismissed |
| HIGH | 7 | 7 | Unchanged (HI-5..HI-11) |
| MEDIUM | 4 | 4 | Unchanged (ME-12..ME-15) |
| **Total** | **15** | **13** | 11 blocking → 9 blocking |

### 13.6 Updated sequencing (replaces §12.5)

1. ~~Hotfix S11 on_order_filled~~ — DISMISSED, no hotfix needed.
2. **Verify NUIBridgeActor INSERT dedup + per-container topic scoping** (HI-6, ME-14) — 2h investigation, no code. Required before any retrofit adds bridge registration.
3. **Decide partial-exit handling in `_resolve_close_pnl`** (ME-12) — 30 min design.
4. **Decide commission-currency boot-check trigger** (HI-5) — 30 min design.
5. **Verify cache rebuild behavior across container restart** (ME-13) — 1h investigation, no code.
6. **Write `strategies/shared/MIXIN_ORDER.md` + MRO unit test** (HI-10, HI-11) — 1h.
7. **Backtest hard-floor timing change for SL-08 + SL-11** (HI-8) — half-day backtest replay, no production code.
8. **Lift Agg5to30 persistence (S11-1) to G4** (HI-9) — track in todos.
9. **THEN start TDD on L2** `fill_handlers.py`.

The retrofit chain (SL-11 → SL-08 → SL-05/06/16) follows step 9.

---

_— End of §13. —_

---

## 14. NUIBridgeActor + Cache Verification (Steps 2 + 5 of §13.6)

_Added 2026-05-15. Resolves HI-6, ME-13, ME-14 with file:line evidence._

### 14.1 HI-6 — NUIBridgeActor INSERT dedup [VERIFIED MITIGATED]

The bridge has two `INSERT INTO live_trades` paths, both guarded against duplicates:

| INSERT path | File:line | Dedup guard |
|---|---|---|
| Cache-projection (WS-2 Stage 3b) | `nui_bridge_actor.py:3080` | Conditional on `key not in pg_index` (checks PG before insert; in-memory pre-flight). |
| Reconciliation `MISSED_INSERTED` | `nui_bridge_actor.py:3624` | `WHERE NOT EXISTS (SELECT 1 FROM live_trades WHERE strategy_id=? AND symbol=? AND pos_dir=? AND status='open')` (SQL-level guard). |
| Reconciliation reclaim | `nui_bridge_actor.py:2757` | Same `WHERE NOT EXISTS` clause. |

**Verdict**: bridge will NOT double-insert on top of a strategy-side `record_open` row. The strategy is the primary writer; bridge is a reconciliation safety net that fills gaps (e.g., bridge sees Binance position the strategy never wrote).

**Design implication**: SL-08 / SL-11 retrofit can add `record_open` in `fill_handlers.handle_entry_fill` AND register NUIBridgeActor without duplicate-row risk.

### 14.2 ME-14 — Per-container topic scoping [VERIFIED SAFE]

NUIBridgeActor subscriptions (lines 657-669, 688-722, 745-754):
- `events.order.*` — wildcard "all strategies" (per comment line 656).
- `events.position.*`, `events.account.*`, `events.system.*`, `events.reconciliation.*`, `reports.execution.*`, `data.signals.*` — all wildcard.
- `commands.nui_bridge.{self._strategy_id}` — strategy-scoped (only command channel).

**Cross-container concern**: each strategy runs in its own container, each container has its own NT TradingNode, each TradingNode has its own MessageBus (NOT shared across containers; the Redis MsgBus rollout in `[3.1.14]` is for cache/bus persistence within a single TradingNode, not cross-process pubsub).

So the wildcard subscription only receives events PUBLISHED by the same TradingNode's components. With one-strategy-per-container, the bridge only sees its own strategy's events. The wildcard is forward-compatibility, not cross-talk.

**Shared resource is PG**. All bridges write to the same `trading_ops.live_trades`. Bridge SQL is correctly scoped by `self._strategy_id` (assigned at `__init__` line 470 from `config.strategy_id`). Every UPDATE/INSERT WHERE clause filters by `strategy_id`.

**Verdict**: no concurrency hazard on `live_trades`. Each container's bridge writes only rows tagged with its own strategy_id; cross-strategy collisions impossible by SQL scoping.

### 14.3 ME-13 — Cache rebuild across restart [VERIFIED — dissolved by CR-4 design]

`cache.cache_positions()` at `cache.pyx:447-463`:
```cython
self._positions = self._database.load_positions()  # no filter; whatever backend stores
```

Cache database backend determines whether closed positions persist. NT-V3 currently uses NT-core's default cache database; the WS-2 reconciliation path projects to PG separately. Whether closed Position objects survive restart depends on the cache backend's retention.

**Why this dissolves**: CR-4 chose **PG `live_trades` PRIMARY + NT-core cache FALLBACK** for daily-kill. The PG path is durable regardless of cache rebuild. The cache path is a fallback that fires only when PG is unreachable. Worst-case fallback during a PG outage may undercount post-restart — log warning + alert on the fallback path is sufficient.

**Verdict**: acceptable. No code change needed beyond the fallback-path warning already in CR-4 design.

### 14.4 Remaining decisions before code

After 14.1-14.3, the blocking-findings list shrinks:

| Finding | Status |
|---|---|
| CR-1 OrderLifecycleMixin | RESOLVED — wire into canonical MRO |
| CR-2 write-moment | DISMISSED — false positive |
| CR-3 S11 hazard | DISMISSED — false positive |
| CR-4 daily-kill durability | RESOLVED — PG primary + cache fallback |
| HI-5 commission-currency boot trigger | OPEN — needs design decision |
| HI-6 NUIBridge dedup | RESOLVED — both INSERTs guarded |
| HI-7 HEDGING dual-leg ordering | OPEN — needs verification in execution/engine.pyx OR add explicit guard |
| HI-8 backtest-before-swap (hard-floor) | OPEN — half-day backtest replay required |
| HI-9 Agg5to30 persistence | OPEN — lift to G4 |
| HI-10 MRO order doc | OPEN — write `MIXIN_ORDER.md` |
| HI-11 PositionMetadataMixin dependency assert | OPEN — fold into L2 fill_handlers |
| ME-12 partial-exit PnL | OPEN — design decision |
| ME-13 cache rebuild | RESOLVED — fallback-only, warning logged |
| ME-14 topic scoping | RESOLVED — per-process, scoped by strategy_id |
| ME-15 test fixtures | OPEN — write `test_fixtures.make_order_filled(...)` helper |

**8 open items, 6 of them simple design decisions, 2 require external action (backtest replay + Agg5to30 wiring).**

---

_— End of §14. —_

---

## 15. Design Decisions Locked (HI-5, HI-7, ME-12, ME-15)

_Added 2026-05-15 after user sign-off on the four remaining design questions._

### 15.1 HI-7 [VERIFIED SAFE — no guard needed]

`execution/engine.pyx:1310-1340` shows the per-OrderFilled pipeline ordering:

```
1310  if not self._apply_event_to_order(order, event):    # OrderFilled → order.apply()
1313  self._handle_order_fill(order, event, oms_type)     # → position.apply() → updates realized_pnl
1318  to_publish = self._pending_position_events           # queue PositionEvents
1321  self._msgbus.publish_c(topic=order_topic, msg=event) # fires on_order_filled in strategy
1337  for pos_event in to_publish: publish_c(...)          # fires on_position_*
```

By the time `on_order_filled` is dispatched (line 1321), `position.realized_pnl` is fully populated by `_handle_order_fill` (line 1313).

**For dual-leg HEDGING same-bar fills**: NT TradingNode runs a single-threaded event loop. Each OrderFilled is dequeued and run through the entire 1310-1340 pipeline ATOMICALLY before the next event starts. The two legs have different `position_id` values; the two fills update two different Position objects. No interleaving, no race.

**Verdict**: HI-7 dissolves. `_resolve_close_pnl` can read `position.realized_pnl` directly in `on_order_filled` without an explicit `is_closed` guard. (The ME-12 partial-exit guard handles the open-leg case separately.)

### 15.2 ME-12 [LOCKED — partial via quantity check]

`fill_handlers._resolve_close_pnl(strategy, event, meta)`:

```python
position = strategy.cache.position(event.position_id)
post_fill_qty = float(position.quantity.as_double()) if position else 0.0

if post_fill_qty > 0:
    # Partial exit: NT-core's realized_pnl is still 0 until leg FLAT.
    # Use arithmetic shadow formula.
    direction_sign = 1.0 if meta and meta.direction == "long" else -1.0
    pnl_usdt = (float(event.last_px) - float(meta.entry_price)) * float(event.last_qty) * direction_sign
    source = "arithmetic_partial"
else:
    # Full exit: leg is FLAT, NT-core realized_pnl is correct.
    # Hybrid: primary = NT-core, shadow = arithmetic, warn on divergence.
    nt_pnl = float(position.realized_pnl.as_double()) if position and position.realized_pnl else None
    shadow_pnl = None
    if meta and meta.entry_price is not None:
        direction_sign = 1.0 if meta.direction == "long" else -1.0
        shadow_pnl = (float(event.last_px) - float(meta.entry_price)) * float(event.last_qty) * direction_sign
    if nt_pnl is not None and shadow_pnl is not None:
        rel_div = abs(nt_pnl - shadow_pnl) / max(abs(nt_pnl), abs(shadow_pnl), 1e-9)
        if rel_div > 0.005:
            strategy.log.warning(
                f"PnL divergence > 0.5% on {meta.symbol} close: "
                f"nt={nt_pnl:.4f} shadow={shadow_pnl:.4f}. "
                "Check BNB fee discount enrollment."
            )
    pnl_usdt = nt_pnl if nt_pnl is not None else shadow_pnl or 0.0
    source = "nt_core" if nt_pnl is not None else "arithmetic_fallback"
return pnl_usdt, source
```

The `source` tag flows into `log_trade_close(..., reason=...)` for auditability.

### 15.3 HI-5 [LOCKED — preflight + one-shot fallback]

Two complementary checks in `strategies/shared/boot_checks.py`:

**Preflight at on_start()** — `assert_bnb_burn_disabled(api_client) -> None`:
- Calls Binance `GET /sapi/v1/bnbBurn/status` via shared signing module.
- If `spotBNBBurn == true` or `interestBNBBurn == true`: `raise BootCheckError("BNB fee discount enrolled — settlement currency mismatch risk")`.
- Strategy operator can override with `cfg.allow_bnb_discount: bool = False` for explicit acknowledgment.

**One-shot fallback at first fill** — in `fill_handlers.handle_entry_fill`:
```python
if not getattr(strategy, "_commission_ccy_checked", False):
    if event.commission.currency != strategy.cfg.settlement_currency:
        strategy.log.error(
            f"COMMISSION CURRENCY MISMATCH: commission={event.commission.currency} "
            f"settlement={strategy.cfg.settlement_currency} — realized_pnl will silently exclude commission. "
            f"Check BNB fee discount enrollment."
        )
    strategy.cfg = strategy.cfg  # no-op; flag stored on strategy
    strategy._commission_ccy_checked = True
```

Defense in depth: preflight catches enrolled accounts at startup; one-shot catches mid-session enrollment via a fill.

### 15.4 ME-15 [LOCKED — strategies/shared/tests/_fixtures.py]

Single shared factory `strategies/shared/tests/_fixtures.py`:

```python
def make_order_filled(
    *,
    symbol: str,
    qty: float,
    px: float,
    position_id: str,
    side: OrderSide = OrderSide.SELL,  # exit
    strategy_id: str = "TEST",
    commission_ccy: str = "USDT",
    ...
) -> OrderFilled:
    """Real NT-core OrderFilled constructor — all 19+ readonly fields populated."""
```

Lives in `strategies/shared/tests/` alongside existing `test_cold_start_preload.py`, `test_custom_indicators.py`, etc. Reusable by all 9 strategies' tests. No Mock objects; tests against real NT-core types catch shape changes during NT-core upgrades.

### 15.5 Remaining open items (4)

| Finding | Status | Action |
|---|---|---|
| HI-8 backtest replay (hard-floor swap) | OPEN — external | Half-day backtest run on SL-08 W3 + SL-11 windows; report drift |
| HI-9 Agg5to30 persistence | OPEN — code | Lift S11-1 to G4; wire `on_save`/`on_load` |
| HI-10 + HI-11 MIXIN_ORDER.md + MRO test | OPEN — design+code | Write the order doc; add `tests/test_mixin_mro.py` |
| (none) | All others resolved | — |

**All design decisions LOCKED. Code can start after HI-9 + HI-10/11 land (parallel to HI-8 backtest).**

---

_— End of §15. —_

---

## 16. PG Migration + NT-V3 Tracking/Monitoring Integration

_Added 2026-05-15 at user request: "the warmup and DB etc has to be shifted from sqlite to the nt-v3 PG db. all the tracking functions and monitoring built in into the nt-v3 systems should be coded into these strategies." This section maps the migration surface, updates the per-strategy todo list, and surfaces compatibility risks._

### 16.1 NT-V3 PG infrastructure inventory (read-only — what exists today)

35 init scripts at `/home/neelesh/NT-V3/postgres/init/`. Key tables for strategy integration:

| Table | File | Strategy usage | Writer |
|---|---|---|---|
| `candles` (1h/6h) | `10_marketdata_schema.sql:13-46` | Cold-start indicator warmup | `binance-data-updater` (4×/day) |
| `candles_5m` | `10_marketdata_schema.sql` | 5m bar warmup (SL-08 / SL-11 / live S11) | `binance-data-updater` |
| `funding_rates` | `18_funding_adjustments.sql:7-58` + `24_funding_rates_sym_ts_index.sql` | Funding cost in PnL accounting | `binance-data-updater` |
| `funding_adjustments` | `18_funding_adjustments.sql` | Per-position funding events | NUIBridgeActor / strategy |
| `live_trades` | `11_trading_ops_schema.sql:10-44` + ext via `13` / `19` / `26` | Trade ledger (entry, exit, pnl) | Strategy via `PgTradeWriter` + NUIBridgeActor (reconciliation only) |
| `order_events` | `17_order_events.sql:8-33` | Full order lifecycle (16 event types) | NUIBridgeActor |
| `reconciliation_log` | `22_reconciliation_log.sql:10-25` | Position/order drift detection | NUIBridgeActor |
| `strategies` | `27_manager_tables.sql:19-153` | NUI Manager registry (status, heartbeat, last_data_ts) | NautilusUIClient.poll() |
| `equity_snapshots` | `27_manager_tables.sql` | Equity time-series for NUI | NautilusUIClient.poll() |
| `metadata` (k/v) | `27_manager_tables.sql` | Strategy-private state (entry tags, regime) | Strategy (rare) |
| `nui_commands` | `27_manager_tables.sql` | Operator commands (kill switch, force exit) | NUI Manager — strategies LISTEN |
| `nui_audit_log` | `27_manager_tables.sql` + `29_nui_audit_log_notify.sql` | Operator command audit trail | NUI Manager + relay |

### 16.2 PG NOTIFY channels (real-time signals)

All triggers publish to a single channel `nautilus_events`. Strategies and the relay both subscribe via PG LISTEN:

| Source | Trigger | Event type emitted |
|---|---|---|
| `live_trades` INSERT | `15_event_triggers.sql:69-72` | `TRADE_ENTRY` |
| `live_trades` UPDATE open→closed | `15_event_triggers.sql:124-127` | `TRADE_EXIT` |
| `risk_state` set halted=TRUE | `15_event_triggers.sql:173-176` | `CIRCUIT_BREAKER` |
| `risk_state` set halted=FALSE | `15_event_triggers.sql:219-222` | `CIRCUIT_BREAKER_RECOVERED` |
| `strategy_events` INSERT | `14_event_system.sql:71-73` | full envelope |
| `nui_audit_log` `cmd_executed:%` | `29_nui_audit_log_notify.sql:47-50` | `OPERATOR_COMMAND` |
| `reconciliation_log` INSERT | `22_reconciliation_log.sql:52-55` | `RECONCILIATION_LOG` |

### 16.3 NT-V3 operational services (the monitoring stack)

| Service | Path | Contract for strategies |
|---|---|---|
| `binance-data-updater` | `ops/binance-data-updater/` | Writes `candles`, `candles_5m`, `funding_rates`. Cadence: 4×/day (01:30, 06:30, 12:30, 18:30 UTC). Strategy depends on freshness; staleness alerts to health-monitor. |
| `health-monitor` | `ops/health-monitor/` | Polls Docker API + auto-discovers strategy containers by `nautilus.monitor=true` label. Reads optional `/tmp/{strategy}_health` heartbeat file. Pages on container down + PG marketdata staleness. |
| `telegram-relay` | `ops/telegram-relay/` | LISTENS on `nautilus_events`, decodes JSON envelope, sends Telegram message. Strategies do NOT dispatch directly — they INSERT into event tables, triggers fire NOTIFY. |
| `cdc-translator` | `services/cdc-translator/` | Reads Redis MessageBus streams from NT TradingNode, writes canonical NT-core PG schema (`trade`, `order`, `position`). Auto-wired via container; strategies do nothing. |
| `NUIBridgeActor` | `strategies/shared/nui_bridge_actor.py` | In-process Actor. Auto-registered in `run.py` via `TradingNodeConfig.actors[]`. Subscribes wildcard `events.order.*`, `events.position.*`, etc.; writes `live_trades` (reconciliation only — strategy is primary writer per §14.1), `order_events`, fires NOTIFYs. |

### 16.4 SDK reuse surface — `from sdk.*`

`/home/neelesh/NT-V3/nui/sdk/` is bind-mounted into every strategy container (per `runner/Dockerfile` + `s4-ralli-v1.yml.example:21`). Available modules:

| Module | Use |
|---|---|
| `sdk.pg_trade_writer.PgTradeWriter` | Sync trade-log writes — `log_trade_open` / `log_trade_close` / `update_open_upnl` / `ensure_open_row_completeness` / `log_order_event` / `log_regime` (6 public methods at lines 133/251/334/422/567/639). Live S6 ATV11 uses it at line 4023. |
| `sdk.pg_marketdata` | **Already exists, purpose-built — module docstring: "Replaces SQLite reads in S6, S1, and S11 strategies."** Functions: `load_candles_warmup`, `load_candles_for_calibration`, `load_funding_rates`, `load_market_caps`, `load_candles_s1*`, `load_candles_s11_btc_1h`, `load_candles_s11_1h_pair`, `load_candles_s11_5m_pair`, `has_5m_candles` (13 functions). |
| `sdk.client.NautilusUIClient` | NUI heartbeat + equity polling. Live S6 ATV11 uses at line 4041-4068 (`_nui_heartbeat`). |
| `sdk.pg_healer` | Self-healing reconciliation; helps with cache↔PG drift. |
| `sdk.pg_dual_write` | Transition-period dual-write helper. |
| `sdk.venue_binance.fetch_position_details` | Direct Binance HTTP fallback for venue truth. |
| `sdk.liveness` | Heartbeat file primitives. |
| `sdk.order_sizing` | Position-sizing helper (replaces strategy-local). |

**Implication:** the SQLite→PG migration is mostly a **wiring exercise**, not a build-from-scratch. The SDK already has the readers; strategies just need to call them.

### 16.5 Current state per strategy (status matrix)

| # | Strategy | Mode | SQLite warmup | PG warmup | `PgTradeWriter` | NUI heartbeat | Health file | NUIBridgeActor reg | Risk-state persist | OLM | Hard-floor |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | S1 V1C | live | ✅ multi-SQLite | ⚠ partial (`_pg_s1` custom) | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ G7 | ✅ |
| 2 | S1 V1.2 | live | ✅ | ⚠ partial | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ G7 | ✅ |
| 3 | S6 ATV11 | live | ✅ `binance_master_data` | ⚠ partial | ✅ line 4023 | ✅ line 4041 | ✅ | ✅ | ✅ line 97 | ❌ G7 | ✅ line 141 |
| 4 | S11 NS4DCA | live | ✅ | ⚠ partial | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ G7 | ✅ |
| 5 | SL-08 (S4 port) | port | ✅ `db_path` | ❌ | ❌ | ❌ | ✅ line 64 | ❌ | ❌ | ✅ §16-fix | ✅ |
| 6 | SL-11 (S5 port) | port | ✅ `db_path` | ❌ | ❌ | ❌ | ✅ | ❌ | ❌ | ✅ §16-fix | ✅ |
| 7 | SL-05 (S3 port) | TBD | — | — | — | — | — | — | — | — | — |
| 8 | SL-06 (S2 port) | TBD | — | — | — | — | — | — | — | — | — |
| 9 | SL-16 (S7 port) | TBD | — | — | — | — | — | — | — | — | — |

Legend: ✅ done · ❌ missing · ⚠ partial · — not yet started · `G7` deferred to existing-strategies workstream.

**Observation**: live strategies are ALSO mostly SQLite-bound for warmup (only S1 V1C has a partial `_pg_s1` call). The PG-warmup work is **a fleet-wide upgrade**, not just SL-08/SL-11. But it's gate-3 blocking only for the new ports.

### 16.6 Migration tasks per strategy

Each strategy gets its own task block tagged with priority (P0 = gate-3 blocker; P1 = pre-live; P2 = post-go-live polish).

#### SL-08 (`strategies/S4/S4_RalliV1_Binance/`)

- **[P0] PG-1**: Replace `db_path: str = ""` (`core/config.py:18`) → add `pg_dsn: str` (read from `POSTGRES_DSN_FILE` secret or env). Keep `db_path` field as deprecated for one release cycle.
- **[P0] PG-2**: Swap `cold_start_preload.preload_indicators_from_sqlite()` in `RalliV1_NT.py` for `sdk.pg_marketdata.load_candles_warmup(dsn, bar_specs, ...)`. Reuse existing `bar_callback` pattern — only the source changes. Add an SL-08-specific wrapper in `core/preload.py` if SL-08 needs (BTC 1h + per-pair 5m) bar-spec composition.
- **[P0] PG-3**: Add `_init_pg(self)` mirroring S6 ATV11 lines 4020-4039 — instantiates `PgTradeWriter` via `from sdk.pg_trade_writer import PgTradeWriter`. Wire into `on_start()` after `_init_order_lifecycle()`.
- **[P0] PG-4**: Wire `PgTradeWriter` into L2 `fill_handlers.handle_entry_fill` / `handle_exit_fill` (per §10.4 design). `_pg.log_trade_open()` + `_pg.log_trade_close()` calls replace ad-hoc `record_open` (already in trade_logging.py — keep wrapper for compatibility).
- **[P0] PG-5**: Add `NautilusUIClient` for heartbeat — mirror S6 ATV11 line 4041. Periodic timer fires `self._nui_client.poll(equity=..., open_pnl=..., open_positions=..., drawdown_pct=...)` every N bars or every minute.
- **[P0] PG-6**: Register `NUIBridgeActor` in compose YAML `s4-ralli-v1.yml.example` via `TradingNodeConfig.actors[]` (per §10.4 L3). Cross-repo edit: `NT-V3/strategies.d/s4-ralli-v1.yml.example`.
- **[P1] PG-7**: Add `risk_state_persistence_enabled: bool = False` config + wire to `strategies/shared/risk_state.py` (already exists in shared/).
- **[P1] PG-8**: Funding cost — replace any SQLite funding read with `sdk.pg_marketdata.load_funding_rates(dsn, symbols, lookback_days)`. If SL-08 doesn't use funding today (verify), this becomes a future-proofing item.
- **[P1] PG-9**: Health-file heartbeat (`/tmp/ralliv1_5m_health`) already wired at `RalliV1_NT.py:64`; verify it's touched on every `on_bar`.
- **[P2] PG-10**: PG position reconciliation fallback (`_fetch_pg_open_trade_rows` from S6 ATV11 4079-4130) — pure read-side; uses `sdk.pg_marketdata` or direct `live_trades` query.

#### SL-11 (`strategies/S5/S5_ElliotV5HO_30m_Binance/`)

Same task list as SL-08, with two adjustments:
- **[P0] PG-2**: Specifically use `sdk.pg_marketdata.load_candles_s11_btc_1h` + `load_candles_s11_1h_pair` + `load_candles_s11_5m_pair`. **NOTE**: these `_s11_*` functions in `pg_marketdata.py` were named for LIVE S11 NS4DCA — verify their shapes match SL-11's needs (5m + 1h pair + BTC 1h). If signatures don't match, either add `load_candles_sl11_*` variants or generalize via `load_candles_warmup`.
- **[P0] PG-9**: Health file path differs — use `/tmp/elliotv5ho_30m_health` per `s5-elliot-v5ho-30m.yml`.

#### SL-05 / SL-06 / SL-16 (S3 / S2 / S7 — not yet started)

When porting, **bake the PG-1..PG-6 stack in from day one**. Do not introduce SQLite warmup. Use `sdk.pg_marketdata` directly. Mirror SL-08's structure since the port-template is identical.

#### Live strategies (G7 workstream — separate, gated by paper-mode verification)

- **[G7-LIVE-1]** S1 V1C / V1.2: replace `db_path` (`VisionDonchianV1C_NT.py:111`), `funding_db_path` (line 112), `trades_db_path` (line 113) with PG equivalents via SDK. The `_pg_s1` custom function (line 1754) is a partial PG read — consolidate into `sdk.pg_marketdata.load_candles_s1*` (already exists).
- **[G7-LIVE-2]** S6 ATV11: SQLite `binance_master_data.sqlite` warmup currently at `AdaptiveTrendV11_NT.py:310`. Replace with `sdk.pg_marketdata.load_candles_warmup`. `PgTradeWriter` + `NautilusUIClient` already wired (lines 4023 / 4041).
- **[G7-LIVE-3]** S11 NS4DCA: SQLite warmup; replace with `sdk.pg_marketdata.load_candles_s11_*`. Other PG integrations already in place.
- **[G7-LIVE-4]** Wire `OrderLifecycleMixin` into live strategies' MRO (per §13.3). Paper-mode verify, then ship.

### 16.7 Compatibility risks

| # | Risk | Mitigation |
|---|---|---|
| C-1 | `sdk.pg_marketdata.load_candles_s11_*` were named for live S11 NS4DCA, not SL-11 ElliotV5HO_30m. Function signatures may not align. | Read each `_s11_*` function and check the (symbols, bar_count, return_shape) contract. If mismatch, add `_sl11_*` variants or generalize. |
| C-2 | `binance-data-updater` writes `candles` and `candles_5m` only — but SL-08 + SL-11 also need 1h bars per pair. Verify `candles_1h` or similar exists, OR the updater handles 1h. | Read `binance-data-updater/Dockerfile` + main entrypoint to confirm. If 1h is missing, schedule needs extension first. |
| C-3 | PG `funding_rates` retention is 180 days. SL-08 / SL-11 cold-start `btc_sma_bars=4800` (1h × 200 days). Bar warmup may exceed funding retention but not candle retention. | Verify candle retention is 365d+ for hot tier. If shorter, cold-tier query path needed. |
| C-4 | `PgTradeWriter.log_trade_close` interface may have changed since S6 wired it. The "boundary contract introduced after BUG-CONFIG-VIS-001 / 2026-04-16 qty-required refactor" mentioned in trade_logging.py applies. | Snapshot current PgTradeWriter signatures + write a thin adapter if S6's call shape no longer matches. |
| C-5 | `NUIBridgeActor` is auto-registered via `run.py`. If SL-08 / SL-11 use a different `run.py` shape than S6, the actor wiring is per-strategy. | Audit `strategies/run.py` (or per-strategy run wrappers) to confirm the registration mechanism is uniform. |
| C-6 | DSN resolution: live strategies read DSN from `/run/secrets/pg_strategy_dsn`. SL-08 / SL-11 YAML mounts the same path. But code must read it via `sdk.pg_trade_writer._read_dsn()` or equivalent — not hardcoded. | Use `_read_dsn()` helper at PG-3 wire-up; falls back to env var `POSTGRES_DSN_FILE`. |
| C-7 | `binance-data-updater` cadence (4×/day) means warmup data is fresh to within 6h. For 5m strategies replaying 200 bars (~16h of data), this is fine; for 30m strategies replaying 2400 bars (~50 days), also fine. But the on_start preload must tolerate the last bar being up to 6h stale. | Document the staleness expectation; preload should use `< now()` not `<= now()` cutoff. |
| C-8 | NUI Manager `strategies` table requires `last_heartbeat` updates. Strategy crash without graceful shutdown → row stays stale → health-monitor pages. | `NautilusUIClient.poll()` writes heartbeat; if poll loop dies, monitor pages within 5 min. This is the intended behavior; no fix needed but document. |

### 16.8 Sequencing impact on the SLBT plan

This work is **substantial** and changes the gate-3 blocker count. Re-ordered todo list:

1. **L2 fill_handlers.py + daily_kill.py + boot_checks.py** (HI-5, ME-12, CR-4) — pending; TDD.
2. **L3 nui_pg_wiring.py** (§10.4) — pending; needs SDK reuse audit (does `nui_pg_wiring.py` duplicate `sdk.pg_trade_writer._read_dsn`?).
3. **NEW: shared PG warmup adapter** (`strategies/shared/pg_cold_start_preload.py` thin wrapper around `sdk.pg_marketdata`) — replaces SQLite-bound `cold_start_preload.py` for new ports.
4. **SL-11 retrofit**: L1+L2+L3 + PG-1..PG-6 + S11-1 (Agg5to30 persistence done in §16-pre).
5. **SL-08 retrofit**: same as SL-11.
6. **PG warmup adapter regression tests** — at minimum a smoke test against a real PG fixture or stubbed psycopg2.
7. **Cross-repo coordination**: NT-V3 compose YAML edits for `actors[]` registration land in a paired commit.
8. **G7 live-strategy retrofit** (separate workstream): OLM + SQLite→PG warmup for S1 V1C / V1.2 / S6 / S11 NS4DCA. Paper-mode verify each.

### 16.9 Open questions for the user

| # | Question | Why it matters |
|---|---|---|
| Q1 | Should SLBT ports retain `cold_start_preload.py` (SQLite) as a fallback during the PG migration, or rip-and-replace? | Affects rollback story if PG marketdata is stale or psycopg2 is unavailable during smoke. |
| Q2 | Do you want a parallel agent to audit whether `binance-data-updater` writes `candles_1h` or some other table for hourly bars? | Required to know whether 1h preload is unblocked. |
| Q3 | Is the G7 live-strategy migration scoped under the same SLBT PR series, or as a separate workstream with its own paper-mode gate? | Affects PR ordering + reviewer load. |
| Q4 | Should we build a single shared `pg_cold_start_preload.py` wrapper, or have each strategy call `sdk.pg_marketdata.*` directly? | Wrapper adds abstraction overhead; direct calls couple strategies to SDK signatures. |

---

_— End of §16. —_

---

## 17. §16 Architecture Verification (independent second pass)

_Added 2026-05-15 at user request: "check the architecture." Independent Explore-agent audit of the 10 load-bearing claims in §16, then ground-truth re-verification of the agent's own claims (audits-on-audits). One agent finding (Claim 7) was itself a misread; the §16 architecture stands with one cadence correction and two minor caveats._

### 17.1 Claim-by-claim verdict

| # | Claim | Audit verdict | Ground truth | Action |
|---|---|---|---|---|
| 1 | SDK bind-mounted at `/app/sdk` via `s4-ralli-v1.yml.example:22` (`./nui/sdk:/app/sdk:ro`) | VERIFIED | confirmed by direct read | none |
| 2 | NUIBridgeActor auto-registered via `strategies/run.py:1389-1398` `ImportableActorConfig`, gated on `nui_bridge_strategy_id` in YAML | VERIFIED | confirmed | none |
| 3 | `binance-data-updater` writes `candles` (1h/6h/1d), `candles_5m`, `funding_rates` | **PARTIALLY** — cadence wrong in §16 | actual: **1h candles run HOURLY at HH:10** (per `ops/binance-data-updater/scripts/binance_data_refresh_loop.sh:159`); 6h candles 4×/day; funding 1×/day at 01:00 UTC. **Better than originally claimed.** | §16 C-2 risk DISSOLVED |
| 4 | `cdc-translator` writes canonical NT-core PG schema (`order`, `position`, `trade`), NOT `live_trades` | VERIFIED | `services/cdc-translator/handlers/order_events.py` writes `order_event`, `order`, `trade`; `position_events.py` writes `position`. No `live_trades` write. | §16 H-6 / triple-write concern DISSOLVED |
| 5 | `sdk.pg_marketdata` has 13 functions including `load_candles_warmup`, `load_funding_rates`, `load_candles_s11_*` | VERIFIED | function inventory confirmed at `pg_marketdata.py:58, 112, 158, 192, 230, 275, 335, 375, 416, 451, 497, 542` | none |
| 6 | NUIBridgeActor INSERTs are idempotent against PgTradeWriter rows | PARTIALLY — line 3080 (cache-projection INSERT) lacks SQL-level `WHERE NOT EXISTS` | true: line 3080 uses in-memory `if key not in pg_index` guard. Sufficient when cache-projection runs inside the bridge's own reconciliation cycle (single-threaded). **Race possible** if PgTradeWriter writes between the bridge's pg_index snapshot and its INSERT. | Add caveat to §16 §14.1; add a unit test post-retrofit; consider PG-level unique constraint on `(strategy_id, symbol, pos_dir, status='open')` |
| 7 | NUIBridgeActor wildcard topics are per-process; no cross-container talk | **REFUTED by agent (incorrect refutation)** | **Re-verified VERIFIED.** `component.pyx:2759-2791` `MessageBus.publish_c`: local subscribers invoked from in-memory `self._patterns` dict synchronously (lines 2772-2777), then SEPARATELY publishes to Redis for external CDC fanout (lines 2780-2791). Redis backend is downstream; in-process subscribers don't traverse it. Per-container isolation intact. | §16 ME-14 claim STANDS; audit miscall recorded |
| 8 | `NautilusUIClient.poll()` writes `last_heartbeat` + equity data | VERIFIED | `client.py:600-640` poll() signature matches; internally calls `heartbeat()`, `report_data_seen()`, `report_equity()` | none |
| 9 | `/tmp/{strategy}_health` heartbeat contract; SL-08 uses `/tmp/ralliv1_5m_health` | VERIFIED | `RalliV1_NT.py:64` defines `_HEALTH_FILE`; line 69 writes timestamp; `s4-ralli-v1.yml.example:66` HEALTHCHECK reads it | none |
| 10 | All triggers publish to single channel `nautilus_events` | VERIFIED | confirmed across `14_event_system.sql`, `21_sprint7_schema.sql`, `22_reconciliation_log.sql`, `29_nui_audit_log_notify.sql` | none |

### 17.2 Updated §16 corrections

**Cadence correction (§16.3)**: `binance-data-updater` writes 1h candles **hourly at HH:10**, not 4×/day. 6h candles run 4×/day; funding rates 1×/day at 01:00 UTC. This is **favorable** for SL-08/SL-11 — 1h BTC bars for SL-gate logic are fresh within 1h, not 6h.

**§14.1 / HI-6 idempotency footnote**: line 3080 of `nui_bridge_actor.py` cache-projection INSERT uses an in-memory `if key not in pg_index` guard rather than a SQL-level `WHERE NOT EXISTS`. Race window exists if PgTradeWriter writes between the bridge's pg_index snapshot and the bridge's INSERT. Mitigation: add a PG unique partial index on `(strategy_id, symbol, pos_dir) WHERE status = 'open'` so a duplicate INSERT errors out and the bridge can retry-as-UPDATE. **NEW item NEW-1.**

**§14.2 / ME-14 confirmation**: the wildcard topic subscription concern was correctly dismissed in §14.2; the Redis-backed MessageBus does NOT compromise per-container subscriber isolation. The Explore agent's REFUTED verdict on this claim was itself wrong because it conflated downstream Redis fanout (which IS shared) with intra-container subscription dispatch (which is NOT shared).

### 17.3 New items surfaced by the verification

| # | Item | Severity | Origin |
|---|---|---|---|
| NEW-1 | Add PG unique partial index on `live_trades(strategy_id, symbol, pos_dir) WHERE status = 'open'`; convert NUIBridgeActor line 3080 to an `ON CONFLICT` UPDATE | MEDIUM | Claim 6 partial verdict |
| NEW-2 | Document the binance-data-updater cadence variance (1h hourly, 6h 4×/day, funding 1×/day) in the strategy ops runbook | LOW | Claim 3 correction |
| NEW-3 | Add a runtime smoke test that asserts NUIBridgeActor's MessageBus subscriptions only see local-container events (e.g., by publishing a synthetic event from a different trader_id and asserting the bridge's handler does NOT fire) | LOW | Claim 7 re-verification belt-and-braces |

### 17.4 Sequencing — no change

The verification didn't surface any new gate-3 blockers. §16's task lists (PG-1..PG-6, PG-7..PG-10 per strategy) are valid as written. NEW-1 / NEW-2 / NEW-3 fold into the existing G6 process / G7 hardening workstreams.

The next concrete code step remains:
1. **L2** `fill_handlers.py` + `daily_kill.py` + `boot_checks.py` (TDD)
2. **NEW: thin PG-warmup adapter** in `strategies/shared/pg_cold_start_preload.py` (wraps `sdk.pg_marketdata.load_candles_warmup`)
3. **L3** `nui_pg_wiring.py` (TDD)
4. **SL-11 retrofit** with L1+L2+L3 + PG-1..PG-6
5. **SL-08 retrofit** same shape

HI-8 (hard-floor backtest replay) remains the external action gating the live-data hard-floor timing change.

### 17.5 Lessons (for future verification rounds)

- Audit findings can be wrong. The two false-positive corrections in §13 + the one false REFUTE here mean **≥3 audit miscalls** in this workstream. Always re-verify load-bearing claims at the source.
- The Explore agent in this round had the right files but the wrong mental model on Redis MsgBus semantics. The fix was a 30-LoC re-read of `component.pyx:2759-2791`.
- Pattern: when an audit refutes a previously verified claim, **read the actual code** at the citation before propagating.

---

_— End of §17. —_

---

## 18. Canonical NT-V3 Architecture Audit — Plan Corrections

_Added 2026-05-15 at user request: "read the architecture document and then cross-verify all the claims and the development process." Read in full: `/home/neelesh/NT-V3/docs/sys_docs/ARCHITECTURE.md` (1220 LoC, current as of `[3.1.16]` shipped 2026-05-08), plus `SDK_INTEGRATION.md` (838 LoC), `STRATEGY_DEPLOYMENT.md` (581 LoC), `NUI_INTEGRATION_MAP.md` (247 LoC). The plan stands but **eleven items were missed or misstated** and need to fold into the active workstream._

### 18.1 What the canonical architecture confirms

- **§4.1.A bridge actor owns WS-2 schema** (`live_trades`, `order_events`, `reconciliation_log`, `equity_snapshots`, `portfolio_stats`). Bridge writes via NT-core in-memory MessageBus subscriptions per strategy.
- **§4.1.B CDC translator owns WS-3 canonical schema** (`"order"`, `"position"`, `"trade"`, `"order_event"`, `"account"`, etc.). Translator runs out-of-process, consumes per-trader Redis streams. No production consumer reads WS-3 — it's analytics + forensic copy.
- **§10 reconciler architecture**: NT Cache is TRUTH; PG is downstream projection only.
- **Phase 7 bridge retirement formally CANCELLED 2026-05-03**. Two writers permanent.
- **§4.3 Redis MsgBus**: confirmed stream naming `trader-<TRADER_ID>:nautilus_msgbus`, one stream per running strategy. CDC translator consumer group `cdc-translator`. AOF persistence, autotrim_mins=60.
- **§17 verification stands**: NUIBridgeActor per-container isolation correct; Redis is downstream fanout for CDC, not in-process delivery.

### 18.2 What was MISSED in §10-§17 (corrections needed)

#### MISS-1 [CRITICAL]: `client.register(actor=self)` is mandatory at `on_start()`

Per `SDK_INTEGRATION.md:356-357, 481-495`, every strategy MUST call:

```python
self._nui_client.register(actor=self)  # single call at on_start()
```

This call:

1. Queries pre-session realized PnL: `SELECT COALESCE(SUM(pnl_usdt), 0) FROM live_trades WHERE strategy_id=? AND status IN ('closed','reconciled_closed')` — caches for equity compounding (formula at `SDK_INTEGRATION.md:174`: `reported_equity = float(equity) + _pre_session_realized_pnl`).
2. Sets actor reference so SDK `close_position` / `reduce_position` can call `actor.order_factory.market(...)` and `actor.submit_order(...)`.
3. Advertises capability flags via `set_metadata("cap_force_exit_all", "true")` etc.

§16 PG-5 mentioned "NautilusUIClient for heartbeat" but didn't surface `register()`. **Add as PG-3.5** in the per-strategy task list.

#### MISS-2 [CRITICAL]: `_handle_force_exit_command` callback contract

Per `SDK_INTEGRATION.md:484-486, 505-517`, strategies that need pre-/post-logic on operator force-exit must register a custom callback that **delegates** to `client.close_position(...)`:

```python
self._nui_client.set_command_callback("force_exit", self._handle_force_exit_command)

def _handle_force_exit_command(self, payload: dict) -> None:
    # Pre-logic (e.g., detach metadata, cancel hard-floor)
    # Then delegate:
    self._nui_client.close_position(trade_id=payload["tradeid"])
```

The 4 deployed strategies' `_handle_force_exit_command` were migrated to this pattern in commit `e4f0feb` (Apr 27 2026). SLBT ports without it will use the SDK default (no pre-logic) which is unsafe if `cancel_hard_floor_stop` isn't called before the close fires.

**Add as PG-3.7** in per-strategy task list: implement `_handle_force_exit_command` that calls `cancel_hard_floor_stop` then delegates to `close_position`.

#### MISS-3 [HIGH]: Capability flags via `set_metadata`

Per `NUI_INTEGRATION_MAP.md:194-202`, the dashboard reads strategy-level capability flags from the `metadata` table to enable/disable UI buttons:

- `cap_force_exit_all` — enables "Force Exit All" dashboard button
- `cap_reduce_position` — enables partial-reduce slider
- `cap_resubmit_order` — enables resubmit/retry button

`client.register()` (MISS-1) writes these via `set_metadata` if the strategy has the corresponding callbacks. SLBT ports must register the callbacks AND let `register()` advertise them.

**Add as PG-3.8** to per-strategy task list.

#### MISS-4 [HIGH]: `live_trades.id` vs `nt_position_id` dual-key contract

Per `ARCHITECTURE.md:307-316`, there are **two stable identifiers** in `live_trades`:

| Key | Type | Use | Owner |
|---|---|---|---|
| `live_trades.id` | `BIGSERIAL` int | UI command routing key (operator clicks → manager resolves to this) | PG-assigned |
| `nt_position_id` | text e.g. `S4-RALLI-BTC-1-LONG` | NT execution ownership key (`position_id=` on submit_order) | strategy-minted via `build_hedging_position_id` |

Contract: `SDK resolves PG rows by trade_row_id first, falls back to nt_position_id only for backward compatibility.` Operator close commands use `live_trades.id`; execution submit uses `nt_position_id`.

L2 `fill_handlers.handle_entry_fill` must ensure both are populated. `record_open` already writes `nt_position_id`; `live_trades.id` is auto-assigned by PG. **No new code, but document the boundary in §10.4 L2 design**.

#### MISS-5 [HIGH]: `live_trades.qty` is venue/reconciliation owned

Per `ARCHITECTURE.md:379-388` + `SDK_INTEGRATION.md:579-587`:

> "PG mark/uPnL refresh is not allowed to mutate `live_trades.qty`. Quantity is venue/reconciliation owned."

Heartbeat / mark-to-market updates may write `current_price`, `upnl_usdt`, `last_price_ts` — but MUST NOT rewrite `qty`. L2 `handle_entry_fill` writes qty once from `event.last_qty`; thereafter only the bridge's reconciliation path (`PositionStatusReport` → `reports.execution.*`) can update it.

**Add as test assertion in L2 TDD** (ME-15 fixtures): a test that calls `update_open_upnl` and verifies `live_trades.qty` is unchanged. Currently mentioned only implicitly in §15 hybrid PnL design.

#### MISS-6 [MEDIUM]: `PositionChanged` is NOT venue truth

Per `ARCHITECTURE.md:393-411`:

> "The bridge therefore no longer projects open-position size from `PositionChanged.quantity`. The authoritative path is: NT execution clients emit `PositionStatusReport`s. The live execution engine reconciles those reports and publishes native `reports.execution.*` / `reports.execution.*.*` messages. `NUIBridgeActor` projects `live_trades.qty`, `direction`, `side`, `pos_dir`, and `entry_price` from those native execution reports."

For L2 `fill_handlers`, this means **never read `position.quantity` after a `PositionChanged` event to determine ownership**. The §15.2 ME-12 partial-exit branch uses `cache.position(event.position_id).quantity` which IS authoritative for the LOCAL leg's qty (it's been updated by `Position.apply()` per §11.1 finding #2). But for the GLOBAL venue truth, only `PositionStatusReport`-driven `reports.execution.*` events count.

For SLBT ports (HEDGING dual-leg), the per-leg Position state IS the right source. So the L2 design holds. **No code change; document in §15.2.**

#### MISS-7 [MEDIUM]: Bridge `_reconcile_open_pg_against_canonical` (3.1.15+)

Per `ARCHITECTURE.md:654-690`, the bridge runs cross-writer reconciliation between WS-2 (`live_trades`) and WS-3 (canonical `"position"`) at the start of every projection cycle. For any `live_trades` row stuck at `status='open'` whose canonical row says `signed_qty=0` with populated `ts_closed`, the bridge projects the canonical close into WS-2: `status='reconciled_closed'`.

**Implication for CR-4 daily-kill**: the PG `live_trades` source can be self-healing even if the strategy crashes mid-trade. The hybrid design (PG primary + cache fallback) is **strengthened** — daily-kill PG queries can trust closed-status rows because the bridge converges them via canonical truth. **No code change; document as resilience reinforcement in §15.3.**

#### MISS-8 [MEDIUM]: `pg_marketdata_dsn` secret

Per `STRATEGY_DEPLOYMENT.md:176-249`, the canonical overlay declares THREE PG secrets:

```yaml
secrets:
  - pg_dsn                    # strategy-side bridge + general PG
  - trading_ops_dsn           # live_trades + order_events
  - pg_marketdata_dsn         # NEW: candles + funding_rates reads
```

SL-08 `.yml.example:36-46` has `pg_dsn` + `trading_ops_dsn` but NOT `pg_marketdata_dsn`. **§16 PG-2 must add this secret** to the compose overlay edit. Otherwise `sdk.pg_marketdata.load_candles_warmup(dsn=...)` won't have a DSN to connect with.

#### MISS-9 [MEDIUM]: 10-item production hardening checklist

Per `STRATEGY_DEPLOYMENT.md:461-482`, the canonical pre-live checklist requires:

1. Testnet week with zero `CrashLoopBackoff`
2. Heartbeat freshness < 90s sustained over 24h
3. Force-exit round-trip from dashboard
4. Telegram `/status` returns expected open positions
5. Resource limits (`cpus`, `memory`) profiled
6. Healthcheck TTL matches bar period × 2 (SL-08 5m → TTL 600s; SL-11 30m → TTL 3600s)
7. `read_only: true` + `cap_drop: [ALL]` enabled
8. Risk-state command tested (halt → resume cycle)
9. Position-recovery tested (kill mid-trade, restart, reconcile)
10. Off-host backup of `${STRATEGIES_DIR}` current

SL-08's `STRATEGY.md` has its own Gate-3 checklist (see Gate-3 section). **Merge the two**: the canonical checklist is the operations gate; the SLBT gate-3 is the code-correctness gate. Both must pass.

#### MISS-10 [LOW]: `initial_historical_backfill.py` (3.1.18+)

Per `ARCHITECTURE.md:608-627`, marketdata bootstrap is solved by a one-shot script that runs at first data-updater container startup. New SLBT ports **inherit this** — no per-strategy bootstrap needed. The 30-day backtest replay for HI-8 hard-floor swap requires the data to be present; verify the data-updater container is running before kicking off backtest replay.

**Document as a prerequisite, not a code task.**

#### MISS-11 [LOW]: Compose YAML label `nautilus.monitor: "true"`

Per `STRATEGY_DEPLOYMENT.md:230`, the compose overlay must include:

```yaml
labels:
  nautilus.monitor: "true"
  nautilus.strategy_id: "<id matches NAUTILUS_UI_STRATEGY_ID env>"
  nautilus.venue: "BINANCE"
  nautilus.engine: "nautilus_trader"
```

SL-08 `.yml.example:48-52` already has these. **Spot-check SL-11 + future ports**.

### 18.3 What was correct (no change needed)

- **§10/§11/§14/§15 design**: matches `ARCHITECTURE.md` two-writer model and `SDK_INTEGRATION.md` SDK contracts.
- **§17 per-container isolation**: re-confirmed by `ARCHITECTURE.md:1003-1015` "bridge actor is in-process per strategy"; Redis is downstream broker.
- **§16 SDK reuse identification** (`sdk.pg_marketdata`, `sdk.pg_trade_writer`, `sdk.client.NautilusUIClient`): correct — these are documented as canonical integration points.
- **§13 CR-3 dismissal**: confirmed — S11's `on_event(self, event)` dispatch matches the documented NT-core event handler pattern (not in any canonical doc but verified at source).
- **§14.1 NUIBridgeActor INSERT dedup**: confirmed correct for the two `WHERE NOT EXISTS` paths; line 3080 in-memory guard remains a residual race (NEW-1 still applies).

### 18.4 Updated per-strategy task lists

#### SL-08 (`strategies/S4/S4_RalliV1_Binance/`) — REVISED

| ID | Priority | Task | Origin |
|---|---|---|---|
| PG-1 | P0 | Add `pg_dsn: str` + `pg_marketdata_dsn: str` config fields; deprecate `db_path` | §16 + MISS-8 |
| PG-2 | P0 | Swap `cold_start_preload.preload_indicators_from_sqlite()` → `sdk.pg_marketdata.load_candles_warmup` via new `pg_cold_start_preload.py` wrapper | §16 |
| PG-3 | P0 | `_init_pg()` instantiates `PgTradeWriter` mirroring S6 line 4023-4039 | §16 |
| **PG-3.5** | **P0** | **`self._nui_client = NautilusUIClient(...)` + `self._nui_client.register(actor=self)` at `on_start()` (mandatory bootstrap)** | **MISS-1** |
| **PG-3.7** | **P0** | **Implement `_handle_force_exit_command` that cancels hard-floor then delegates to `client.close_position(trade_id=...)`; register via `set_command_callback`** | **MISS-2** |
| **PG-3.8** | **P0** | **Capability flags via `set_metadata("cap_force_exit_all","true")` etc. — `register()` advertises automatically if callbacks present** | **MISS-3** |
| PG-4 | P0 | Wire `PgTradeWriter.log_trade_open/log_trade_close` into L2 `fill_handlers` | §16 |
| PG-5 | P0 | Periodic heartbeat: `self._nui_client.poll(...)` via clock timer (already covered by `register()` + heartbeat config) | §16 (clarified) |
| PG-6 | P0 | Register `NUIBridgeActor` in compose YAML `actors[]`; add `pg_marketdata_dsn` secret | §16 + MISS-8 |
| PG-7 | P1 | `risk_state_persistence_enabled: bool` config + wire to `shared/risk_state.py` | §16 |
| PG-8 | P1 | Funding cost via `sdk.pg_marketdata.load_funding_rates` (if SL-08 uses funding — verify) | §16 |
| PG-9 | P1 | Verify `/tmp/ralliv1_5m_health` heartbeat written every `on_bar` | §16 |
| PG-10 | P2 | PG position reconciliation fallback (`_fetch_pg_open_trade_rows`) | §16 |
| **OPS-1..10** | **gate** | **10-item production-hardening checklist (testnet week, heartbeat 90s, force-exit round-trip, Telegram /status, resource limits, healthcheck TTL, read_only, risk-state, recovery, backup)** | **MISS-9** |

#### SL-11 (`strategies/S5/S5_ElliotV5HO_30m_Binance/`)

Same revised list as SL-08, plus the SL-11-specific PG-2 variant using `load_candles_s11_btc_1h` / `_1h_pair` / `_5m_pair` (signature verification needed) and healthcheck TTL adjusted to 3600s for 30m bars.

#### SL-05 / SL-06 / SL-16 (not yet started)

Bake all PG-1..PG-10 + PG-3.5/3.7/3.8 + OPS-1..10 in from day one.

#### Live strategies (G7)

Per ARCHITECTURE.md §3.2.1: live strategies were migrated to the SDK central-API close-position pattern in commit `e4f0feb` on 2026-04-27. So `_handle_force_exit_command` and `register()` are **already wired** in S1 V1C / V1.2 / S6 ATV11 / S11 NS4DCA. Only G7-LIVE-1..3 (SQLite→PG warmup) + G7-LIVE-4 (OLM wire-up) remain.

### 18.5 Track-record this workstream

Audit miscalls so far:

| # | Audit verdict | Reality | Loc |
|---|---|---|---|
| 1 | CR-2 "decision-vs-fill split" | False positive — S1 writes at fill via `on_position_opened` | §13 |
| 2 | CR-3 "S11 production hazard" | False positive — `on_event` dispatch correct | §13 |
| 3 | Claim 7 "Redis MsgBus breaks isolation" | False refute — in-process subscribers don't traverse Redis | §17 |
| 4 | §16 "PG migration is mostly a wiring exercise" | Mostly correct — but missed `register()`, `_handle_force_exit_command`, capability flags | §18 |

Four audit miscalls + a half-correct synthesis. Pattern: audits get the **what** right but sometimes miss the **how**. Mitigation: always cross-check against the canonical architecture doc when an audit's recommendation crosses an integration contract.

### 18.6 Sequencing — adjusted

The 11 misses don't add new gate-3 blockers but DO expand the per-strategy task count from ~10 → ~15. Build sequence updated:

1. **L2** `fill_handlers.py` + `daily_kill.py` + `boot_checks.py` (TDD) — UNCHANGED
2. **L3** `nui_pg_wiring.py` — UPDATED: must include `register()` + force-exit-callback registration helpers
3. **`pg_cold_start_preload.py`** thin SDK wrapper — UNCHANGED
4. **`_fixtures.py` for L2 TDD** — UNCHANGED
5. **SL-11 retrofit** — UPDATED task list (PG-3.5, PG-3.7, PG-3.8 added; OPS-1..10 gate)
6. **SL-08 retrofit** — same shape as SL-11
7. **SL-05 / SL-06 / SL-16 ports** — bake all in
8. **HI-8** hard-floor backtest replay (depends on MISS-10 marketdata being live)
9. **NEW-1 / NEW-2 / NEW-3** + **G6 / G7** — stretch

### 18.7 Open questions for user (revised from §16.9)

| # | Question | Why it matters |
|---|---|---|
| Q1 | Should L3 `nui_pg_wiring.py` include a `register_force_exit_callback(strategy, cancel_floor_fn, ...)` helper, or leave per-strategy implementation? | Helper reduces SL-08 / SL-11 boilerplate but couples L3 to the hard-floor cleanup pattern. |
| Q2 | OPS-1..OPS-10 checklist — fold into the existing `STRATEGY.md` Gate-3 checklist per strategy, OR create a single `OPS_GATE_CHECKLIST.md` referenced by all ports? | Single source vs strategy-local. |
| Q3 | The 4 audit miscalls (§18.5) — should I add a "verify-before-implementing-from-audit" step explicitly to my operating rules? | Patterns of audit miscalls suggest this would prevent rework. |

---

_— End of §18. Plan stands with 11 corrections; per-strategy task counts expanded; sequencing unchanged. —_


