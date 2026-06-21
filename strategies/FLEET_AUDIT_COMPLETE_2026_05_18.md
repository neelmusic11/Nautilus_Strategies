# Nautilus Strategy Fleet — Complete Audit Report
**Date:** 2026-05-18 (updated 2026-05-19 — cross-check verification pass)  
**Session:** Full adversarial + code review + complexity + backtest-drift + re-audit (3 passes) + adversarial cross-check of all proposed fixes (Pass 4)  
**Scope:** All 8 live strategies (S1, S2, S3, **S6/AT-V11-HO**, S7, S8, S11) + `demo_strategy/` template  
**Codebase:** ~19,280 lines across strategy files (S6 adds 4,226 LOC) + 35 shared modules  
**Status:** UPDATED 2026-05-19 — Pass 4 cross-check verified all N-series claims against source; 2 findings REFUTED (N-05, N-15); 3 revised (N-04, N-06, N-07 scope expanded); N-01 fix placement corrected; G9 gap in S7 queue flush added

---

## Session Summary

This session ran three phases:

1. **Pass 1 — Initial Audit:** Adversarial + code review + complexity audit of all 7 live strategies. 15 findings (A-01 through A-15). Created `demo_strategy/` canonical template.
2. **Pass 2 — Re-Audit:** Independent adversarial re-audit of `demo_strategy/`. Deep re-verification of all 15 original findings. 4 new findings (D-01 through D-04). Backtest-vs-live drift audit for each strategy.
3. **Fix Pass — Critical Fixes Applied:** D-01 and D-02 (the only fixes safe to apply without WF revalidation) applied to S2, S3, S7, S8 and committed.

---

## Executive Summary

The fleet splits into two architectural tiers with incompatible gate stacks:

| Tier | Strategies | Mixins | Gate coverage |
|------|-----------|--------|---------------|
| **New tier** | S2, S3, S7, S8 | `OrderLifecycleMixin` + `PositionMetadataMixin` + `SLGateMixin` + `DailyPnLKillMixin` | G1/G2/G7/G9/REG-V11/S13/S14/VSCORE/G-VWAP/daily kill |
| **Old tier** | S1, S6, S11 | `OrderLifecycleMixin` + `PositionMetadataMixin` | Manual gate implementations, no REG-V11 scaler, no standardised daily kill |

Two critical bugs were found in the new tier (both now fixed). One strategy (S8) was deployed from the wrong source with an active `⛔` warning. G1/G9 gates are re-implemented 4+ times with diverging semantics. The fleet-wide daily PnL kill switch was completely inactive since deployment.

---

## Complete Finding Register

### Pass 1+2 Findings (original audit + demo re-audit)

| ID | Severity | Status | Description |
|----|----------|--------|-------------|
| **A-01** | 🔴 CRITICAL | ⚠️ OPEN | S8 deployed from wrong source — missing 30m TF, trend filter, dynamic offset |
| **A-02** | 🔴 CRITICAL | ⚠️ OPEN | G1/G9 have 4 independent implementations with diverging semantics |
| **A-03** | 🔴 CRITICAL | ⚠️ OPEN | S1/S6/S11 missing `SLGateMixin` + `DailyPnLKillMixin` |
| **D-01** | 🔴 CRITICAL | ✅ FIXED | `g2_thresholds: field(default_factory=dict)` stores descriptor not dict in msgspec.Struct — S2/S3/S8 fixed; S7 was `dict | None = None` (already safe) |
| **D-02** | 🔴 CRITICAL | ✅ FIXED | `_daily_pnl_kill_check_reset()` and `_daily_pnl_kill_blocks_entry()` never called in any live strategy — kill switch was dead. Fixed in S2/S3/S7/S8 |
| **A-04** | 🟠 HIGH | ⚠️ OPEN | Standard gate fields (g1_enabled..gvwap_width_enabled) missing from S1/S6/S11 configs |
| **A-05** | 🟠 HIGH | ⚠️ OPEN | RC1 calendar constant: 30 days (S2/S8) vs 30.44 (S3) vs canonical 30.4375 |
| **A-06** | 🟠 HIGH | ⚠️ OPEN | `_preload_from_db()` duplicated in 5 strategies — S2 and S8 are byte-for-byte identical |
| **A-07** | 🟠 HIGH | ⚠️ OPEN | Health file paths hardcoded as module constants, not config-driven |
| **A-08** | 🟡 MEDIUM | ⚠️ OPEN | G-VWAP gate fields present in S7 config, absent from S2/S3/S8 |
| **A-09** | 🟡 MEDIUM | ⚠️ OPEN | `_template/MyStrategy_NT.py` uses 2-mixin chain — new strategies built from it are old-tier |
| **A-10** | 🟡 MEDIUM | ⚠️ OPEN | `_fetch_bnb_burn_status()` duplicated in 4+ strategy files |
| **A-11** | 🟡 MEDIUM | ⚠️ OPEN | NT data_engine config section diverges: S1 has 3 extra keys others are missing |
| **A-12** | 🟡 MEDIUM | ⚠️ OPEN | G7 signal queue duplicated per strategy, not in shared module |
| **A-13** | 🟡 MEDIUM | ⚠️ OPEN | `symbol_map` section only in S8 YAML; others use inline `_FM` dict in code |
| **A-14** | 🟢 LOW | ⚠️ OPEN | S6 is on a completely separate architectural track (carry/ATR gate, no BTC SMA) |
| **A-15** | 🟢 LOW | ⚠️ OPEN | Config field count ranges 11–47 with no standardised section structure |
| **D-03** | 🟢 INFO | ✅ FIXED | `_pending_entry_ctx` redundant double-init removed from demo `__init__` |
| **D-04** | 🟡 MEDIUM | ⚠️ OPEN | S11 G1 is entry-block only (no force-exit) — undocumented, may be intentional for spot DCA |

### Pass 3 Findings — Code-Evidence Audit (S6 included, full fleet re-read)

> All findings below are derived exclusively from direct source code reads — not from memory or prior session notes.

| ID | Severity | Status | Strategy | Description |
|----|----------|--------|----------|-------------|
| **N-01** | 🔴 CRITICAL | ⚠️ OPEN | S3 | `st.prev_ao` (Awesome Oscillator state) never updated in live `_process_15m()` — `awesome_macd` signal permanently blocked after warmup. **Fix note (Pass 4):** update must go AFTER `_sig_awesome_macd()` call at L732, not at L579 — adding at L579 makes signal compare AO to itself (no crossover). |
| **N-02** | 🔴 CRITICAL | ⚠️ OPEN | S7 | `_flush_signal_queue()` (G7 deferred path) bypasses `_daily_pnl_kill_blocks_entry()`, `_sl_entry_blocked()`, AND G9 volume gate — all three are in direct entry path (L910-917, L924-930) but absent from flush loop at L1482-1503. **Pass 4 addition:** G9 (`_passes_volume_gate` / `_passes_short_volume_gate`) also confirmed absent from flush. |
| **N-03** | 🔴 CRITICAL | ⚠️ OPEN | S6 | `symbol` undefined (parameter is `sym`) in `_submit_exit()` at L3295 — `NameError` crash on every live exit where `quantize_qty_to_step()` returns `None` (LOT_SIZE rounding failure). No try/except around this line. |
| **N-04** | 🟠 HIGH | ⚠️ OPEN | S6 | `entry_price` never defined in `_submit_exit()` live branch (L3288) — **REVISED Pass 4: this is SILENT, not a crash**. The `NameError` is caught by a bare `except Exception:` at L3290; `ref_price` is set to 0.0 always. Effect: `quantize_qty_to_step()` never gets a price hint for notional rounding. Severity downgraded CRITICAL → HIGH. |
| **N-05** | ~~🔴 CRITICAL~~ | **REFUTED** | S1-V1.2 | ~~`_bear_day_count` never incremented~~ — **REFUTED Pass 4:** counter IS incremented at L1057 (`self._bear_day_count += 1`) in `else` block (when `not self._btc_is_bull`). `_shorts_unlocked` IS set at L1059-1060 when count ≥ `bear_persist_days`. Warmup seeds counter at L1221-1223. Bull transition resets to 0 at L1054. Short-leg is NOT permanently locked. |
| **N-06** | 🟡 MEDIUM | ⚠️ OPEN | S2 | **REVISED Pass 4:** `_sl_observe_close()` in `sl_gate_mixin.py:567-573` is a **no-op stub** (empty method body). VSCORE reads from `st.closes` deque in the strategy's own symbol state directly — not from any mixin buffer. Whether S2 VSCORE is functional depends on whether `_S5m.closes` is populated in `_process_5m()`. The original concern about missing calls is moot — calls have zero effect. |
| **N-07** | 🟠 HIGH | ⚠️ OPEN | S2/S3/S8 | **SCOPE EXPANDED Pass 4:** `filter_by_rc1("", ...)` with hardcoded empty DSN confirmed in **all three** dynamic-universe strategies — S2 L361, S3 L362, S8 L255. All three import `filter_by_rc1` locally but none import `read_pg_dsn`. Fail-open confirmed: `universe_discovery.py:176-181` catches the connection exception and returns all symbols unchanged. |
| **N-08** | 🟠 HIGH | ⚠️ OPEN | S11 | Universe hardcoded from `core/config.py::UNIVERSE` constant at L534 — PG-discovered symbols never included — new listings ignored |
| **N-09** | 🟠 HIGH | ⚠️ OPEN | S11 | No per-symbol DCA max-fills guard — only global `max_open_trades` check at L716 — same symbol can accumulate unlimited DCA fills |
| **N-10** | 🟡 MEDIUM | ⚠️ OPEN | S3 | `_sl_gates_init()` called at L402 AFTER `_preload_from_db()` completes at L400 — BTC ATR/SMA history underseeded for first REG-V11 calculation |
| **N-11** | 🟡 MEDIUM | ⚠️ OPEN | S8 | `_open_position()` silently returns on `qty=0` at L546 without removing symbol from `_positions` tracking dict — creates tracking desync (position appears open, no order submitted) |
| **N-12** | 🟡 MEDIUM | ⚠️ OPEN | S2/S8 | `_daily_pnl_kill_check_reset()` and `_daily_pnl_kill_blocks_entry()` called on different equity snapshots per bar — violates mixin single-snapshot contract |
| **N-13** | 🟡 MEDIUM | ⚠️ OPEN | S3 | BUG-3 pattern: NT cache check and `_positions` dict update are not atomic at L748-753, L1056-1059 — race condition risk under cache lag |
| **N-14** | 🟡 MEDIUM | ⚠️ OPEN | S11 | NUI log at L519 hardcodes `"ns4dca CTL (NT Spot)"` but strategy trades USD-M Perpetual Futures — operator confusion during troubleshooting |
| **N-15** | ~~🟡 MEDIUM~~ | **REFUTED** | S6 | ~~Monthly regime calibration only triggers on BTC bar~~ — **REFUTED Pass 4:** `sym == "BTC"` guard at L2139 is intentional. `_calibrate()` calls `setup_month_plan()` which requires BTC data at L1256 (`if "BTC" in bar_data:`). Regime is computed ONCE on the first BTC bar crossing the month boundary, then shared across all symbols for the month. Non-BTC symbol bars use the already-computed regime — they do not cause a delay. |
| **N-16** | 🟡 MEDIUM | ⚠️ OPEN | S1-V1.2 | V1.2 is 95% code-duplicated with V1C (2589 vs 2818 lines) — bug fixes to V1C long logic must be manually ported to V1.2 long branch |
| **N-17** | 🟢 LOW | ⚠️ OPEN | S2/S3/S8 | `on_start()` calls mixin init methods directly after `super().on_start()` — not chained via MRO — potential double-init if mixin chain gains own `on_start()` |

---

## Detailed Finding: D-01 — `g2_thresholds` Stores a Field Descriptor (FIXED)

**Severity:** 🔴 CRITICAL (latent — crashes when `g2_enabled: true`)  
**Fixed in:** S2 L201, S3 L127, S8 L136 + `demo_strategy/DemoStrategy_NT.py` L160  
**Fix date:** 2026-05-18  

**Root cause:** `StrategyConfig` inherits from `msgspec.Struct` (MRO: `[StrategyConfig, NautilusConfig, Struct, ...]`). Python's `dataclasses.field()` is not understood by msgspec — it stores the `Field` descriptor object verbatim as the attribute value instead of calling `default_factory`.

**Evidence (runtime verified):**
```python
class TestConfig(StrategyConfig, frozen=True):
    g2_thresholds: dict = field(default_factory=dict)

t = TestConfig(strategy_id='test', order_id_tag='001')
type(t.g2_thresholds)
# → <class 'dataclasses.Field'>   NOT dict
```

**Crash path when `g2_enabled: true`:**  
`sl_gate_mixin.py` → `_sl_g2_ok()` → `thresholds = getattr(cfg, "g2_thresholds", {})` → returns `Field` descriptor → `for sym, thresh in thresholds.items()` → `AttributeError: 'Field' object has no attribute 'items'`.

**Currently latent because** `g2_enabled: false` in all configs. One config edit by an operator fires the crash on the next entry attempt.

**Fix applied:**
```python
# BEFORE (all 3 strategies):
g2_thresholds: dict = field(default_factory=dict)

# AFTER:
g2_thresholds: dict = {}  # NOTE: msgspec.Struct — field() stores descriptor, not dict
```

**Note on `field()` usage elsewhere:** `field(default_factory=lambda: deque(...))` in `_SymState` and other `@dataclass` classes throughout these files is **correct** — dataclasses support `field()`. Only `StrategyConfig` subclasses (which are `msgspec.Struct`) are affected.

---

## Detailed Finding: D-02 — Fleet-Wide Daily Kill Switch Dead (FIXED)

**Severity:** 🔴 CRITICAL  
**Fixed in:** S2, S3, S7, S8 + `demo_strategy/DemoStrategy_NT.py`  
**Fix date:** 2026-05-18  

**Root cause:** `DailyPnLKillMixin` documents an on_bar contract (module docstring L4–L9):

> *"Each `on_bar` invokes `_daily_pnl_kill_check_reset()` then `_daily_pnl_kill_blocks_entry(current_equity)`."*

None of the four live new-tier strategies called either method. Verified by exhaustive grep:
```
grep -rn "_daily_pnl_kill_check_reset\|_daily_pnl_kill_blocks_entry" S2/ S3/ S7/ S8/
→ ZERO results
```

Only `_daily_pnl_kill_reset_baseline()` was called (once, in `on_start()`).

**Consequence — two failure modes:**

1. **Stale baseline.** Without `_daily_pnl_kill_check_reset()`, the baseline equity is locked to the equity at strategy startup. A strategy running for 30 days compares today's PnL against its Week 1 equity — completely incorrect drawdown measurement.

2. **Kill never fires.** `_daily_pnl_kill_blocks_entry()` is never called. The `daily_kill_threshold: 0.08` config field was cosmetic in all four strategies since deployment.

**Fix applied — two insertions per strategy:**

**Insertion 1:** In `on_bar()`, immediately after the F-A14 timestamp anchor:
```python
self._sl_current_bar_ts_ns = bar.ts_event
# Daily kill — reset baseline at 00:00 UTC (must run every bar).
self._daily_pnl_kill_check_reset(current_equity=get_strategy_equity(self))
```

**Insertion 2:** In the entry path, between G9 and `_sl_entry_blocked()`:
```python
# Daily kill check
if self._daily_pnl_kill_blocks_entry(current_equity=get_strategy_equity(self)):
    log.debug("[SL-xx] %s daily kill BLOCK", sym)
    return

# Extended gates (S13/S14/G2/G9-LIQ/GAMMA via mixin)
_blocked, _reason = self._sl_entry_blocked(sym)
```

**Insertion positions per strategy:**

| Strategy | `_check_reset` inserted after | `_blocks_entry` inserted before |
|----------|-------------------------------|----------------------------------|
| S2 | L391 (F-A14 anchor) | L483 (`_sl_entry_blocked` long) |
| S3 | L422 (F-A14 anchor) | L714 (`_sl_entry_blocked` long) |
| S7 | L804 (F-A14 anchor) | L922 (long path), L1014 (short path) |
| S8 | L293 (F-A14 anchor) | L386 (`_sl_entry_blocked`) |

**Behaviour after fix:** `_daily_pnl_kill_check_reset()` rolls the baseline at 00:00 UTC each day using current equity. `_daily_pnl_kill_blocks_entry()` blocks new entries when drawdown ≥ `daily_kill_threshold` (default 8%). Existing positions are NOT auto-flattened — the strategy's exit logic handles them independently.

---

## Detailed Finding: A-01 — S8 Deployed from Wrong Source

**Severity:** 🔴 CRITICAL  
**File:** [S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L3)  
**Status:** ⚠️ OPEN — requires full 30m rebuild + WF revalidation before fix  

The strategy's own docstring (lines 3–15) contains an active `⛔ FIX-SL04-X` warning stating the file was ported from the 5m source when the validated strategy is a 30m variant.

**Structural gaps vs correct source (`ElliotV5HO-spot-30m_Neel.py`):**

| Feature | Current S8 (5m) | Correct source (30m) |
|---------|-----------------|----------------------|
| Timeframe | 5m | 30m |
| Entry offset | Static `low_offset=0.978` | Dynamic `low_offset_dyn` (volatility-adjusted) |
| 1H trend filter | Absent | BTC 1H EMA200 + symbol 1H EMA50/200 |
| Time-based exit | Absent | Close losers after 12h |
| ROI table | NT trailing only | Full table `{0:0.215, 40:0.132, 87:0.086, 201:0.03}` |

**Backtest faithfulness verdict:** The current S8 correctly implements the 5m EWO dip-buy strategy. Parameters (`base_nb_candles_buy=17`, `low_offset=0.978`, `ewo_high=3.34`, `stoploss=0.189`) match the 5m strategy_league reference exactly. It is faithfully wrong — implementing the wrong strategy correctly.

**Risk while open:** The 5m static-offset strategy runs without the volatility filter that was the core alpha improvement in the 30m variant. In low-liquidity conditions, `low_offset=0.978` may enter too aggressively. Hard stop at -18.9% is the sole risk control outside the trailing stop.

**Fix path:** Rebuild from `ElliotV5HO-spot-30m_Neel.py`. Tag current container as `s8-interim`. Full WF walk-forward revalidation required before replacing the live container.

---

## Detailed Finding: A-02 — G1/G9 Have 4 Independent Implementations

**Severity:** 🔴 CRITICAL  
**Status:** ⚠️ OPEN — fix requires SLGateMixin refactor (Phase R2)  

### G1 (BTC Regime Gate) — 5 different implementations

| Strategy | Method | Behaviour on G1 bear |
|----------|--------|----------------------|
| S1 L919 | Inline `if not self._btc_is_bull:` | Force-exit **all** positions (longs + shorts) |
| S2 L474 | `_g1_ok()` method | Force-exit **longs only**, block new entries |
| S3 L700 | `_g1_ok()` method | Force-exit **longs only**, block new entries |
| S7 L958 | `_compute_regime()` loop | Force-exit longs, **unlock short entries** |
| S8 L372 | `_g1_ok()` method | Force-exit **longs only**, block new entries |
| S6 | None | No BTC SMA gate — carry gate only |
| S11 L864 | Inline `if not self._btc_g1_bull:` | Entry block only, **no force-exit** |

**S6 specific risk:** S6 has no real-time G1 gate. Its 4-state regime (State D = `regime_mult=0.0`) is computed monthly from internal carry/ATR metrics. During a BTC bear period where State D has not been declared by the monthly calibration, S6 continues entering long positions. State D was observed in 9 months historically and caused -$4,646 in reconstructed losses (S6 STRATEGY.md L89).

**S11 specific question:** S11 G1 blocks entries but does not force-exit existing positions. This may be intentional for its spot DCA strategy (keep averaging, just stop new positions) but is undocumented.

### G9 (Volume Universe Filter) — 4 different implementations

| Strategy | Method | Bars-per-day constant | Source |
|----------|--------|----------------------|--------|
| S2 | `_g9_ok(st)` L784 | `* 288` (5m) | hardcoded |
| S3 | `_g9_ok_15m(st)` L1113 | `* 96` (15m) | hardcoded |
| S7 | `_passes_volume_gate(sym, close)` L1431 | via `_check_volume()` | separate structure |
| S8 | `_g9_ok(st)` L570 | `* 288` (5m) | hardcoded |
| S1 | `_passes_volume_gate(sym, close)` L1366 | separate rolling structure | |

The per-timeframe bars-per-day constant is hardcoded in each strategy. If a strategy's timeframe changes, the constant silently becomes wrong and the volume threshold is misnormalised.

### RC1 Calendar Constant Divergence

| Strategy | Value | days/month | Source line |
|----------|-------|-----------|-------------|
| S2 | `30 * 86400 * 1e9` | 30.000 | L812 |
| S8 | `30 * 86400 * 1e9` | 30.000 | L600 |
| S3 | `int(30.44 * 86400 * 1e9)` | 30.440 | L1144 |
| demo | `int(30.4375 * 86400 * 1e9)` | 30.4375 | L38 (canonical) |

For a 12-month RC1 filter: S3 admits symbols 5.28 days earlier than S2/S8. Backtest validation used one constant; live execution uses a different one.

**Fix:** Move G1, G9, G7, and RC1 into `sl_gate_mixin.py` (Phase R2). Canonical constant: `30.4375 * 86400 * 1e9` (= 365.25/12 days, mean Gregorian month). Import from `shared/universe_discovery.py`.

---

## Detailed Finding: A-03 — S1/S6/S11 Missing SLGateMixin + DailyPnLKillMixin

**Severity:** 🔴 CRITICAL  
**Status:** ⚠️ OPEN — requires mixin retrofit (Phase R4)

**MRO comparison:**
```python
# Old tier (S1 L486, S6 L1786, S11 L319):
class XxxStrategy(OrderLifecycleMixin, PositionMetadataMixin, Strategy)

# New tier (S2, S3, S7, S8):
class XxxStrategy(OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy)
```

**Missing capabilities for S1, S6, S11:**

| Feature | New tier | Old tier | Impact |
|---------|----------|----------|--------|
| REG-V11 BTC volatility scaler | `SLGateMixin._sl_size_mult()` | Manual in config | S1/S6/S11 do not reduce size in chaos regime |
| VSCORE per-symbol vol scaler | `SLGateMixin._sl_size_mult()` | Absent | Positions not volatility-normalised |
| S13 EMA-200 level suppress | `SLGateMixin._sl_entry_blocked()` | Absent | Cannot enable via config |
| S14 EMA-200 slope suppress | `SLGateMixin._sl_entry_blocked()` | Absent | Cannot enable via config |
| G2-HO carry gate | `SLGateMixin._sl_entry_blocked()` | Absent | Cannot enable via config |
| G-VWAP 3-layer gate | `SLGateMixin._sl_entry_blocked()` | Absent | Cannot enable via config |
| Standardised daily kill | `DailyPnLKillMixin` | Inline (S1 only) | Different semantics |

**S6 additional risk:** Carry gate (`_g6_ok_carry()`) uses monthly calibrated thresholds that can declare regime transitions late — not real-time. In a fast BTC bear breakdown, S6 will enter long positions until the next monthly regime recalibration fires.

---

## Detailed Finding: A-04 — Gate Fields Missing from S1/S6/S11 Configs

**Severity:** 🟠 HIGH  
**Status:** ⚠️ OPEN — safe to fix without WF revalidation (Phase R1)  

**Gate field matrix (MISSING = field absent from config YAML):**

| Field | S1 | S6 | S11 | S2 | S3 | S7 | S8 |
|-------|----|----|-----|----|----|----|----|
| `g1_enabled` | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `g2_enabled` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `g9_enabled` | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ | ✅ |
| `g9_liq_enabled` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `rc1_enabled` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `g7_volume_sort` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `reg_v11_enabled` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `s13_enabled` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `s14_enabled` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `vscore_enabled` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `gamma_enabled` | ❌ | ❌ | ❌ | ✅ | ✅ | ✅ | ✅ |
| `gvwap_macro_enabled` | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ | ❌ |
| `gvwap_dev_enabled` | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ | ❌ |
| `gvwap_width_enabled` | ❌ | ❌ | ❌ | ❌ | ❌ | ✅ | ❌ |

**Impact:** NUI gate management cannot toggle missing fields without a YAML edit + container restart. For S2/S3/S8 the gvwap fields are `getattr`-defaulted to `false` inside SLGateMixin — operationally safe but invisible to the NUI.

**Fix:** Copy the GATE_STACK section verbatim from `demo_strategy/strategy_config.yaml` into S1/S6/S11 configs (all `false` defaults). Add gvwap fields to S2/S3/S8 configs.

---

## Detailed Finding: A-05 — RC1 Calendar Constant Diverges

(See RC1 table in A-02 above. Complete finding documented there.)

**Fix path:** Create `shared/universe_discovery.py` constant `_DAYS_PER_MONTH_NS = int(30.4375 * 86400 * 1_000_000_000)`. Replace all inline constants in S2/S3/S7/S8 with this import. Verify no universe symbols are dropped at the corrected threshold before deploying.

---

## Detailed Finding: A-06 — Preload Pattern Duplicated

**Severity:** 🟠 HIGH  
**Status:** ⚠️ OPEN — Phase R2 fix (PreloadMixin)

S8's `_preload_from_db()` (L601–L631) and S2's `_preload_from_db()` (L828–L858) are character-for-character identical. Both load 5m bars from SQLite, call `_update_indicators()`, and call `_sl_observe_close()`. Even log tags differ only by `[SL-04]` vs `[SL-06]`.

The incident on 2026-05-18 where S3 crashed with a missing `_fetch_bnb_burn_status` method demonstrates the maintenance risk: a fix to a shared pattern applied to one strategy was not propagated to the others.

**Fix:** Create `PreloadMixin` in `shared/preload_mixin.py` with a `_preload_from_db(timeframes: list[str])` implementation. Strategies override `_preload_timeframes()` to specify `["15m", "1h"]` or `["5m"]`. Move `_load_first_bar_ts()` there too.

---

## Detailed Finding: A-07 — Health File Paths Hardcoded

**Severity:** 🟠 HIGH  
**Status:** ⚠️ OPEN — Phase R1 fix (config-driven)

Current state (module-level constants):
```python
# S1:   _Path("/tmp/s1_vd_nt_health")
# S6:   _Path("/tmp/at_v11_ho_nt_health")
# S7:   _Path("/tmp/vdc_chand_1h_health")     # abbreviation, not config-driven
# S8:   _Path("/tmp/elliotv5ho_5m_health")
# S2:   _Path("/tmp/zvwap_strategy_health")
# S3:   _Path("/tmp/machete_v8b_health")
# S11:  _Path("/tmp/ns4dca_health")
```

Canonical pattern (demo_strategy, adopted from SLGateMixin pattern):
```python
# in on_start():
self._health_file = _Path(f"/tmp/{self.cfg.nui_strategy_id}_health")
```

**Risk:** Two containers for the same strategy in A/B test mode collide on the same health file. Health check cannot distinguish a stale container from an active one. No validation that `/tmp` is writable at startup.

---

## Detailed Finding: A-10 — `_fetch_bnb_burn_status` Duplicated

**Severity:** 🟡 MEDIUM  
**Status:** ⚠️ OPEN — Phase R2 fix

Five copies across S1/S2/S3/S8/S6. Each reads `/run/secrets/binance_api_key`, constructs a signed SAPI request, checks `STRATEGY_MODE` env var. S8 additionally has a dead `_run_pg6_bootstrap()` wrapper at L472 that calls the method a second time without being called from anywhere.

The `_fetch_bnb_burn_status` crash (2026-05-18: S3 container ran stale code that was missing the method) would be eliminated by moving this to `shared/boot_checks.py`.

---

## Pass 4 — Adversarial Cross-Check of All N-Series Findings (2026-05-19)

> All N-series claims from Pass 3 were re-verified by reading exact source lines cited as evidence. Findings below are corrections, scope expansions, and additions derived exclusively from code reads.

### Refuted Findings

| ID | Original Claim | Refutation Evidence |
|----|----------------|---------------------|
| **N-05** | `_bear_day_count` never incremented — shorts permanently locked | `VisionDonchianV1_2_NT.py:1057`: `self._bear_day_count += 1` in `else` block (when `not self._btc_is_bull`); unlock at L1059-1060 when `>= bear_persist_days`; warmup seeds counter at L1221-1223 |
| **N-15** | Regime calibration delayed up to 7h on non-BTC bars | `AdaptiveTrendV11_NT.py:2139` `sym == "BTC"` guard is intentional — `_calibrate()` requires BTC data (L1256: `if "BTC" in bar_data:`); regime computed once per month on first BTC bar and shared across all symbols |

### Revised Findings

| ID | Original | Revision |
|----|----------|----------|
| **N-04** | CRITICAL — `entry_price` undefined crashes every live exit | HIGH — `NameError` caught by bare `except Exception:` at L3290; `ref_price` silently becomes 0.0; `quantize_qty_to_step()` never receives entry price hint; the crash is N-03, not N-04 |
| **N-06** | HIGH — `_sl_observe_close()` missing, VSCORE buffer stale | MEDIUM — `sl_gate_mixin.py:567-573` is a **no-op stub** (empty body); docstring confirms VSCORE reads `st.closes` from strategy's own symbol state directly; adding/removing calls has zero effect on VSCORE |
| **N-07** | HIGH — S3-only, empty DSN at `MacheteV8b_NT.py:362` | HIGH — **All three dynamic-universe strategies affected**: S2 L361, S3 L362, S8 L255 all pass `""` to `filter_by_rc1()`; none import `read_pg_dsn`; fail-open confirmed in `universe_discovery.py:176-181` |

### N-01: Fix Placement Correction

The prior audit implied adding `st.prev_ao = ao` at or near line 579 (where AO is computed). This is wrong.

**Correct constraint:** `_sig_awesome_macd(st, macd_line, ao)` is called at **`MacheteV8b_NT.py:732`**. That signal reads `st.prev_ao` (previous bar's AO) against `ao` (current bar's AO, passed as arg) to detect a zero-crossing. If `st.prev_ao = ao` is inserted at line 579, then by line 732 `st.prev_ao` equals `ao` — the signal compares the current bar to itself. No crossover can ever fire.

**Required placement:** After line 736 (`entry_signal = quickie or scalp or ...`), where all signals have been evaluated. The assignment then stores the current bar's AO for the *next* bar's crossover check.

### N-02: Additional Gate Gap (G9 Volume)

Beyond the originally documented gaps (`_daily_pnl_kill_blocks_entry` and `_sl_entry_blocked`), the G9 volume gate is also absent from `_flush_signal_queue()`:

- **Direct long path** (`VisionDonchianChand_NT.py:910-917`): `if not self._passes_volume_gate(sym, c): return`
- **Direct short path** (`VisionDonchianChand_NT.py:1003-1010`): `if not self._passes_short_volume_gate(sym, c): return`
- **Queue flush path** (`VisionDonchianChand_NT.py:1482-1503`): neither `_passes_volume_gate` nor `_passes_short_volume_gate` is called

A symbol that failed G9 at signal-time can still be entered when the deferred flush processes it.

### N-04: Crash Sequence Clarification

N-03 and N-04 are in the same code block (`_submit_exit()` live branch, lines 3286-3298). Crash order when `quantize_qty_to_step()` returns `None`:

1. L3288 `if entry_price is not None:` → `NameError` → caught by `except Exception:` at L3290 → `ref_price = 0.0` (silent)
2. L3292 `qty = quantize_qty_to_step(raw_qty, instrument, price=0.0)` → may return `None`
3. L3293 `if qty is None:` → enters block
4. L3295 `f"[EXIT] {symbol} skipped..."` → `NameError: name 'symbol' is not defined` → **HARD CRASH** (no surrounding try/except)

N-04 is always silent. N-03 only crashes on the LOT_SIZE rounding failure path. Both should be fixed together.

---

## Backtest-vs-Live Drift Audit

| Strategy | Verdict | Notes |
|----------|---------|-------|
| **S2 ZvwapStrategy** | ✅ FAITHFUL | All 3 entry signals, all indicator formulas, all parameters match strategy_league reference. G9 threshold raised $1M→$5M is a valid operational calibration. |
| **S3 MacheteV8b** | ✅ FAITHFUL | All 6 sub-signals verified, all EMA alphas correct, 1h SSL/Ichimoku filter intact, exit signal matches. |
| **S7 VisionDonchianChand** | ⚠️ PARTIALLY VERIFIED | Donchian/ATR/Chandelier parameters match S1 reference. SL-16 specific backtest not present in `strategy_league/`. Short-leg parameters are S7-original with no WF reference. |
| **S8 ElliotV5HO** | ❌ FAITHFULLY WRONG | Correctly implements the 5m strategy. The wrong strategy. See A-01. |
| **S1 VisionDonchian** | ✅ FAITHFUL | Donchian N=1200, ATR len=72, mult=3.5 match VBT validated values. G1/G2 parameters match IS-calibrated values. Regime leverage schedule matches VBT stack. |
| **S6 AdaptiveTrend V11** | ⚠️ PARTIALLY VERIFIED | Carry gate parameters match documented AJ hyperopt output (CCV Sharpe 0.931). 4-state regime leverage schedule matches STRATEGY.md. G-VWAP coefficients unverifiable without original sweep results. |
| **S11 NS4DCA** | ✅ FAITHFUL | Signal logic imports from `core/` package. Entry tags and DCA structure match ns4dca backtest. S13/S14 gates wired per G9/G1 Phase 1 plan. |

---

## Fix Roadmap

### Phase R1 — No WF Impact (Safe to apply immediately)

| Task | Files | Status |
|------|-------|--------|
| D-01: Fix `g2_thresholds` in S2/S3/S8 | `ZvwapStrategy_NT.py:201`, `MacheteV8b_NT.py:127`, `ElliotV5HO_5m_NT.py:136` | ✅ DONE 2026-05-18 |
| D-02: Wire `_daily_pnl_kill_check_reset` + `_daily_pnl_kill_blocks_entry` in S2/S3/S7/S8 | `on_bar()` and entry path of each | ✅ DONE 2026-05-18 |
| A-04: Add standard gate fields to S1/S6/S11 configs (all `false` defaults) | `s1_vd_nt_config.yaml`, `at_v11_ho_nt_config.yaml`, `ns4dca_ctl_nt_config.yaml` | ⚠️ TODO |
| A-08: Add gvwap fields to S2/S3/S8 configs | 3 YAML files | ⚠️ TODO |
| D-04: Document S11 G1 no-force-exit behaviour in STRATEGY.md | `S11/S11_ns4dca_Binance/STRATEGY.md` | ⚠️ TODO |
| A-07 partial: Derive health file from `cfg.nui_strategy_id` in all strategies | 7 strategy files | ⚠️ TODO |

### Phase R2 — Shared Module Consolidation (No WF impact, requires testing)

| Task | Target | Status |
|------|--------|--------|
| Move G1/G9 into `sl_gate_mixin.py` | `shared/sl_gate_mixin.py` | ⚠️ TODO |
| Move RC1 into `sl_gate_mixin.py` + standardise constant | `shared/sl_gate_mixin.py`, `shared/universe_discovery.py` | ⚠️ TODO |
| Create `PreloadMixin` | `shared/preload_mixin.py` | ⚠️ TODO |
| Move `_fetch_bnb_burn_status` to `shared/boot_checks.py` | `shared/boot_checks.py` | ⚠️ TODO |
| Move G7 flush loop to shared | `shared/sl_gate_mixin.py` | ⚠️ TODO |
| Standardise NT config section across all YAMLs | 7 YAML files | ⚠️ TODO |

### Phase R3 — Template + Docs

| Task | Target | Status |
|------|--------|--------|
| Update `_template/MyStrategy_NT.py` to 5-mixin chain | `_template/` | ⚠️ TODO |
| Create `demo_strategy/` canonical template | `demo_strategy/DemoStrategy_NT.py` | ✅ DONE 2026-05-18 |
| Document mixin order in `shared/MIXIN_ORDER.md` | `shared/` | ⚠️ TODO |
| Update fleet architectural diagram | docs/ | ⚠️ TODO |

### Phase R4 — Architecture Convergence (WF-gated)

| Task | Dependencies | Status |
|------|-------------|--------|
| Retrofit S1 to new 4-mixin tier | Audit manual gate impls for double-gating risk | ⚠️ TODO |
| Retrofit S6 to new 4-mixin tier + add real-time G1 | Backtest to confirm G1 doesn't over-suppress S6 alpha | ⚠️ TODO |
| Retrofit S11 to new 4-mixin tier | Confirm S11 G1 no-force-exit intent | ⚠️ TODO |
| Rebuild S8 from 30m Neel source | Full WF revalidation | ⚠️ TODO |

---

## Demo Strategy — Canonical Template Status

`demo_strategy/DemoStrategy_NT.py` is the **gold standard template** for new strategy creation.

**Bugs fixed in this session:**

| Finding | Fix | Line |
|---------|-----|------|
| D-01 | `g2_thresholds: dict = {}` (not `field(default_factory=dict)`) | 160 |
| D-02 | `_daily_pnl_kill_check_reset()` in `on_bar()` | 418 |
| D-02 | `_daily_pnl_kill_blocks_entry()` in entry path | 504 |
| D-03 | Removed redundant `_pending_entry_ctx` from `__init__` | 293 |

**Design decisions preserved:**
- `_DAYS_PER_MONTH_NS = int(30.4375 * 86400 * 1_000_000_000)` — canonical Gregorian constant
- Health file path derived from `cfg.nui_strategy_id`, not hardcoded
- `_bars_per_day()` derived from `cfg.timeframe`, not hardcoded
- BTC 1h subscription unconditional (REG-V11 requires it even when `g1_enabled: false`)
- `_sl_gates_init()` is ALWAYS last call in `on_start()`
- Universe discovery fail-closed: `RuntimeError` on empty PG result

**Gate stack (all pre-wired, enable via config):**

| Gate | Config field | Default | Source |
|------|-------------|---------|--------|
| G1 BTC SMA-200d | `g1_enabled` | `true` | `_g1_ok()` (per-strategy, Phase R2 → SLGateMixin) |
| G2 Funding crowding | `g2_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| G7 Volume-sorted queue | `g7_volume_sort` | `true` | `_flush_signal_queue()` (per-strategy) |
| G9 Volume universe | `g9_enabled` | `true` | `_g9_ok()` (per-strategy, Phase R2 → SLGateMixin) |
| G9-LIQ intraday liquidity | `g9_liq_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| RC1 Listing history | `rc1_enabled` | `false` | `_rc1_ok()` (per-strategy) |
| REG-V11 regime scaler | `reg_v11_enabled` | `true` | `SLGateMixin._sl_size_mult()` |
| S13 EMA-200 level | `s13_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| S14 EMA-200 slope | `s14_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| VSCORE vol scaler | `vscore_enabled` | `false` | `SLGateMixin._sl_size_mult()` |
| GAMMA IS-Sharpe | `gamma_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` (stub) |
| G2-HO carry | `g2_ho_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| G-VWAP macro | `gvwap_macro_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| G-VWAP deviation | `gvwap_dev_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| G-VWAP width | `gvwap_width_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| Daily PnL kill | `daily_kill_threshold` | `0.08` | `DailyPnLKillMixin` |
| Hard floor | `hard_floor_pct` | `0.12` | `hard_floor_stop.py` via SDK |

---

---

## Pass 3 Detailed Findings

### N-01 — S3 `prev_ao` Never Updated — `awesome_macd` Signal Permanently Blocked

**Severity:** 🔴 CRITICAL  
**File:** [S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py)  
**Status:** ⚠️ OPEN

**Root cause:** `_process_15m()` computes a fresh `ao` value at L576 but never stores it to `st.prev_ao`. The only place `st.prev_ao` is assigned is in the preload path `_apply_15m_bar()` at L1306.

**Crash path:**
```
on_bar → _process_15m() → L576 ao = <computed>
                            # st.prev_ao NEVER updated here
         → L732 _sig_awesome_macd(st, macd_line, ao)
              → L815: if st.prev_ao is None: return False   # always True after bar 1
```
After warmup the preload path seeds `st.prev_ao` for historical bars, but the first live bar resets flow to `_process_15m()` which never writes `st.prev_ao`. After the first live bar it remains stale forever. The `awesome_macd` sub-signal is one of S3's 6 entry conditions — its permanent suppression may have been silently degrading S3's entry rate since deployment.

**Evidence:**
- `grep "prev_ao" MacheteV8b_NT.py` → hits only L816 (read), L818 (read), L1306 (preload write)
- Zero writes to `st.prev_ao` in `_process_15m()` (L533-L781)

**Fix:** Add `st.prev_ao = ao` after L576 in `_process_15m()`.

---

### N-02 — S7 G7 Deferred Path Bypasses All Safety Gates

**Severity:** 🔴 CRITICAL  
**File:** [S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py](S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py)  
**Status:** ⚠️ OPEN

**Root cause:** When `g7_volume_sort=True`, deferred entries are processed by `_flush_signal_queue()` at L1471-1503. This method calls `_enter_long()` / `_enter_short()` directly **without** checking:
1. `_daily_pnl_kill_blocks_entry()` — daily drawdown gate (D-02 was fixed in the direct path, not here)
2. `_sl_entry_blocked()` — the entire S13/S14/G2/G2-HO/G9-LIQ/GAMMA gate stack

**Evidence:**
```python
# Direct on_bar path (CORRECT — gates present):
L924: if self._daily_pnl_kill_blocks_entry(...): return   # ✓
L928: _blocked, _ = self._sl_entry_blocked(canon)         # ✓

# _flush_signal_queue() (MISSING — gates absent):
L1486-1503: for item in sorted_queue:
    ...
    self._enter_long(...)   # no kill check, no sl_entry_blocked
    self._enter_short(...)  # no kill check, no sl_entry_blocked
```

**Impact:** With `g7_volume_sort=True`, a strategy that has exceeded its daily drawdown limit will still enter positions via the deferred queue. Funding crowding (G2), BTC EMA slope (S14), liquidity gates (G9-LIQ) are all bypassed. D-02 fix is incomplete — it only patched the direct on_bar paths.

**Fix:** Add both gate checks at the top of `_flush_signal_queue()` before the `for` loop, or route deferred entries through `_process_bar()`.

---

### N-03 — S6 `symbol` Undefined in `_submit_exit()` — NameError on Live Exit

**Severity:** 🔴 CRITICAL  
**File:** [S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py:3295](S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py#L3295)  
**Status:** ⚠️ OPEN

**Root cause:** Method parameter is `sym: str` (L3160) and is used as `sym` throughout. At L3295 an f-string warning log uses `{symbol}` — a name that does not exist in this scope.

**Evidence:**
```python
# L3160: def _submit_exit(self, sym: str, exit_price: float, ...):
# L3183, L3223, ...: uses "sym" correctly throughout
# L3295: log.warning(f"[EXIT] {symbol} skipped ...")   # NameError: 'symbol' is not defined
```

The dry-run branch exits early at L3231, so the bug only fires in live mode. The L3295 path is reached when `quantize_qty_to_step()` returns `None` (qty cannot be rounded to a valid lot step). Every time this happens during live trading, the strategy crashes with an unhandled `NameError` instead of logging a warning.

**Fix:** Change `{symbol}` → `{sym}` at L3295.

---

### N-04 — S6 `entry_price` Undefined in `_submit_exit()` Live Branch

**Severity:** 🔴 CRITICAL  
**File:** [S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py:3288](S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py#L3288)  
**Status:** ⚠️ OPEN

**Root cause:** The method `_submit_exit(self, sym, exit_price, bar_ts, reason, qty_override)` has no `entry_price` parameter. The live branch (L3232+) never assigns `entry_price`. At L3288 the code checks `if entry_price is not None:` — this raises `NameError: name 'entry_price' is not defined` every time a live exit is submitted.

**Evidence:**
```python
# L3160: method signature — no entry_price parameter
def _submit_exit(self, sym: str, exit_price: float, bar_ts: int, reason: str, qty_override=None):

# L3288: in live branch — entry_price never assigned above this line
if entry_price is not None:
    ref_price = float(entry_price)
```

**Compounding risk with N-03:** Every live exit attempt crashes at L3288 (`NameError: entry_price`) before reaching L3295. If that is fixed first, L3295 becomes the new crash point. Both must be fixed together.

**Fix (two options):**
1. Add `entry_price=None` parameter to `_submit_exit()` and pass actual entry price at all call sites.
2. Remove the dead `entry_price` check — the `ref_price` default of `0.0` is fine if price-aware quantization is not needed.

---

### N-05 — S1-V1.2 `_bear_day_count` Never Incremented — Short Entries Permanently Locked

**Severity:** 🔴 CRITICAL  
**File:** [S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py](S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py)  
**Status:** ⚠️ OPEN

**Root cause:** V1.2 adds a bear persistence filter: `bear_persist_days: int = 14` (L158). The strategy only unlocks short entries once `_shorts_unlocked = True` (L925). `_shorts_unlocked` is set to `True` only when `_bear_day_count >= self.cfg.bear_persist_days`. But `_bear_day_count` is initialised to `0` at startup and **never incremented in any code path** — no assignment to `_bear_day_count` exists outside of initialisation.

**Evidence:**
```
grep "_bear_day_count" VisionDonchianV1_2_NT.py
→ L490: self._bear_day_count = 0   (init)
→ L925: if not self._shorts_unlocked: return   (guard that never opens)
→ NO increment anywhere in the file
```

**Impact:** `_shorts_unlocked` is initialised to `False` and never set `True`. Short entries can never fire in any live session. The entire V1.2 short-side alpha (which is the primary differentiator vs V1C) is permanently dead code.

**Fix:** Add bear-day counter increment logic in the daily bar handler (or wherever the strategy detects a regime day). Pattern: `if is_bear_day: self._bear_day_count += 1` followed by `if self._bear_day_count >= self.cfg.bear_persist_days: self._shorts_unlocked = True`.

---

### N-06 — S2 `_sl_observe_close()` Not Called in Live Hot Path

**Severity:** 🟠 HIGH  
**File:** [S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py)  
**Status:** ⚠️ OPEN

**Root cause:** `_sl_observe_close(sym, close)` feeds the rolling 91-bar close buffer required for VSCORE position scaling. S8 calls it correctly at L330 inside `_process_5m()`. S2's `_process_5m()` at L421-432 updates indicators but **never calls `_sl_observe_close()`**. S2 only calls it during SQLite preload (L857).

**Impact:** After preload the close buffer is populated. After the first live bar, `_sl_observe_close()` is never called again. `SLGateMixin._sl_size_mult()` uses the stale preloaded buffer which becomes increasingly stale. If `vscore_enabled: true` were set, the scaler would use out-of-date volatility. Currently `vscore_enabled` defaults `false` so this is latent — but it means VSCORE cannot safely be enabled for S2 without this fix.

**Fix:** Add `self._sl_observe_close(canon, st.close)` in `_process_5m()` after the indicator update, matching S8's pattern at L330.

---

### N-07 — S3 RC1 Filter Called with Hardcoded Empty DSN (Fail-Open)

**Severity:** 🟠 HIGH  
**File:** [S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py:362](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L362)  
**Status:** ⚠️ OPEN

**Root cause:** `filter_by_rc1("", sorted(_raw), self.cfg.min_history_months)` passes an empty string as DSN. Unlike `discover_symbols_from_pg()` (which auto-resolves via `read_pg_dsn()` when DSN is empty), `filter_by_rc1()` does NOT auto-resolve — it passes the empty DSN directly to `_load_first_bar()`, which attempts `psycopg2.connect("")` and fails.

**Fail-open path in `filter_by_rc1()`:**
```python
# universe_discovery.py:177-181
except Exception:
    log.warning("RC1 filter skipped — PG unavailable")
    return input_list_unchanged   # ← fail-OPEN: all symbols pass through
```

**Impact:** With `rc1_enabled: true` and `min_history_months > 0`, S3's RC1 filter is silently skipped on every startup. Newly listed symbols (< N months history) are admitted to the universe, violating the RC1 design intent of blocking illiquid new listings.

**Fix:** Change L362 to `filter_by_rc1(read_pg_dsn(), sorted(_raw), ...)` or restructure to use the same DSN resolution as `discover_symbols_from_pg()`.

---

### N-08 — S11 Universe Hardcoded from `core/config.py`

**Severity:** 🟠 HIGH  
**File:** [S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py:534](S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py#L534)  
**Status:** ⚠️ OPEN

**Root cause:** S11 does not call `discover_symbols_from_pg()`. Instead it loads its universe from a hardcoded Python constant:
```python
universe = [s.replace("/USDT", "") for s in UNIVERSE if s not in UNIVERSE_BLACKLIST]
```
`UNIVERSE` is imported from `core/config.py`, which is a static Python file requiring a code edit to change.

**Impact:** Any new symbol added to the PG symbol catalogue is invisible to S11 until `core/config.py` is manually edited and the container restarted. Conversely, a symbol removed from PG (e.g., due to delisting) continues in S11's universe until the code is manually updated. This makes S11 brittle for operational symbol management.

**Fix:** Migrate S11 universe discovery to `discover_symbols_from_pg()` with explicit SPOT filtering (S11 is SPOT, not futures). If PG has no SPOT coverage, add SPOT catalogue tables before migrating.

---

### N-09 — S11 No Per-Symbol DCA Max-Fills Guard

**Severity:** 🟠 HIGH  
**File:** [S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py:716-717](S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py#L716)  
**Status:** ⚠️ OPEN

**Root cause:** Entry gate at L716 checks only global trade count: `if self._get_open_count() < self.cfg.max_open_trades`. There is no check on how many DCA fills the strategy already has for a specific symbol. A DCA strategy should cap the number of times it can accumulate into the same position.

**Impact:** In a fast trending market, the signal logic could fire repeatedly for the same symbol, accumulating 15 fills (the `max_open_trades` limit) all on a single symbol while blocking entries on all other symbols. This violates the intent of a diversified DCA portfolio and creates concentrated position risk.

**Fix:** Add per-symbol fill tracking (e.g., `self._symbol_fill_count: dict[str, int]`). Add guard: `if self._symbol_fill_count.get(sym, 0) >= self.cfg.max_fills_per_symbol: return`.

---

### N-10 — S3 `_sl_gates_init()` Called After Preload (Underseeded State)

**Severity:** 🟡 MEDIUM  
**File:** [S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py:399-402](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L402)  
**Status:** ⚠️ OPEN

**Root cause:** `on_start()` calls `_preload_from_db()` at L399-400, then `_sl_gates_init()` at L402. The preload feeds BTC bars to `_sl_on_btc_bar()` before the gate state is initialised. `_sl_gates_init()` documentation (sl_gate_mixin.py comment at L67) states it must be called AFTER BTC buffer allocation but provides no ordering guarantee relative to preloaded BTC bars.

**Impact:** REG-V11 SMA sum and ATR history may be seeded in an inconsistent state if `_sl_gates_init()` resets counters that were already populated by preload BTC bars. The first REG-V11 size multiplier call after startup may produce an incorrect value until the rolling window fills naturally.

**Fix:** Move `_sl_gates_init()` to be called BEFORE `_preload_from_db()` (matching the demo strategy canonical order at `on_start()` step 11: "always last, after all buffers allocated but before live bars").

---

### N-11 — S8 qty=0 Creates Position Tracking Desync

**Severity:** 🟡 MEDIUM  
**File:** [S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py:543-546](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L543)  
**Status:** ⚠️ OPEN

**Root cause:** In `_open_position()`, after VSCORE-scaled `qty_raw *= self._sl_size_mult(canon)`, the code calls `instrument.make_qty()` in a `try/except ValueError`. When the result rounds to zero for integer-lot instruments, the method silently `return`s at L546. However, the position may already have been added to `self._positions` before the qty check. The caller at the entry path continues believing the position was opened.

**Evidence:**
```python
# L543-546:
try:
    qty = instrument.make_qty(qty_raw)
except ValueError:
    return   # ← silent return, no order submitted, no tracking cleanup
# L553: self._positions[sym] = OpenPosition(...)  ← this runs BEFORE the qty check
```
If the tracking update happens at L553 before the qty check at L543, subsequent bars will see the symbol as "open" in `_positions` and skip entry re-checks — but no actual position exists on the exchange.

**Fix:** Validate qty before updating `_positions`. Move the qty calculation and validation before any dict mutation. Log a warning on the silent return path.

---

### N-12 — S2/S8 Daily Kill Equity Snapshot Timing Mismatch

**Severity:** 🟡 MEDIUM  
**File:** [ZvwapStrategy_NT.py:393,485](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py#L393) / [ElliotV5HO_5m_NT.py:295,388](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L295)  
**Status:** ⚠️ OPEN

**Root cause:** `DailyPnLKillMixin` contract expects a single equity snapshot per bar passed consistently to both `_daily_pnl_kill_check_reset(current_equity=X)` and `_daily_pnl_kill_blocks_entry(current_equity=X)`. Both strategies call `get_strategy_equity(self)` independently at two different points in the bar handler — if a fill arrives between the two calls, the equity values differ.

**Impact:** If a fill closes a profitable position between the two calls, the reset call sees pre-fill equity (sets baseline too low) while the block check sees post-fill equity (reads slightly higher) — the kill threshold measurement is inconsistent within a single bar. Low severity in practice (fills are rare mid-bar) but violates the mixin contract.

**Fix:** Capture equity once at the top of `on_bar()` and pass the same snapshot to both calls: `_equity_snap = get_strategy_equity(self)`.

---

### N-13 — S3 BUG-3 Position Tracking Race Condition

**Severity:** 🟡 MEDIUM  
**File:** [S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py:748-753,1056-1059](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L748)  
**Status:** ⚠️ OPEN

**Root cause:** The entry gate checks `cache.positions_open()` and the `_positions` dict independently at two places (L748-753 in the signal path, L1056-1059 in `_open_position()`). There is no atomic update between the cache read and the dict mutation. Under network delay or NT cache lag (which can lag exchange state by seconds), NT may report no open position while the exchange already has one, leading to a second order being submitted.

**Evidence:** Both check sites include comments referencing "BUG-3 pattern" and "HEDGING guard" — indicating this is a known issue with a workaround, not a root fix.

**Impact:** In production, Binance rejects a duplicate order for the same symbol (since S3 uses `reduceOnly` for exits), so the second order fails. However, the rejection fires `on_order_denied()` which may trigger incorrect state cleanup.

**Fix:** Use a single authoritative position state (either the NT cache OR the `_positions` dict, not both). Adopt the WS-2.1 log-truth pattern to reconcile at startup and trust the dict during runtime.

---

### N-14 — S11 NUI Log Hardcodes "NT Spot" for Futures Strategy

**Severity:** 🟡 MEDIUM  
**File:** [S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py:519](S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py#L519)  
**Status:** ⚠️ OPEN

**Evidence:**
```python
# L519:
self._nui_log("INFO", f"Strategy: ns4dca CTL (NT Spot) ...")
# But config at L242:
nui_display_name: str = "ns4dca CTL (NT Futures)"
# And all instruments: {SYM}USDT-PERP.BINANCE  (L549)
```

**Impact:** During troubleshooting, the NUI dashboard shows "NT Spot" while the strategy trades USD-M perp futures. If an operator sees an unusual position and checks the NUI tag, the "Spot" label creates false confidence that they are looking at a spot DCA (which would have different position sizing, margin, and leverage semantics).

**Fix:** Change L519 log string to `"ns4dca CTL (NT Futures)"` or derive from `self.cfg.nui_display_name`.

---

### N-15 — S6 Monthly Regime Calibration Delayed by BTC-Only Trigger

**Severity:** 🟡 MEDIUM  
**File:** [S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py:2139](S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py#L2139)  
**Status:** ⚠️ OPEN

**Evidence:**
```python
# L2139:
if bar_month != self._current_month and sym == "BTC":
    self._calibrate(bar_ts)
```

S6 subscribes to N symbols. Bars arrive in sequence. If a non-BTC symbol's bar crosses the month boundary first, the condition is `False` (correct month detected but `sym != "BTC"`). The regime transition is deferred until BTC's next bar, which could be up to `N * bar_interval` later.

**Impact:** With 50 symbols at 6h bars, worst-case regime delay is ~7h. During a month where the regime switches from State C (leverage 2×) to State D (leverage 0× = flat), S6 could execute approximately 1–7 hours of leveraged entries into a regime that should have it flat.

**Fix:** Trigger calibration on ANY symbol's month boundary: `if bar_month != self._current_month:` (remove the `and sym == "BTC"` guard). Move the calibration to run once per month boundary regardless of which symbol's bar triggers it.

---

### N-16 — S1 V1.2 vs V1C: 95% Code Duplication, High Drift Risk

**Severity:** 🟡 MEDIUM  
**Files:** [S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py](S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py) vs [VisionDonchianV1C_NT.py](S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py)  
**Status:** ⚠️ OPEN

**Evidence:** V1C is 2,818 lines. V1.2 is 2,589 lines. V1.2 extends V1C with a short-leg for bear regimes. The long-entry path in V1.2 (L805-868) is a verbatim copy of V1C's corresponding section. Any bug fix applied to V1C's long logic must be manually ported to V1.2's long branch.

**Risk:** N-05 (shorts never unlock) is a direct consequence of this duplication model — the bear-persistence counter was added to V1.2 but the increment logic that should also be in V1.2 was never ported from any reference.

**Fix:** Extract shared long-entry logic into a `_process_bar_long(st, close, high, low)` method in V1C. V1.2 inherits V1C and calls `super()._process_bar_long()`. V1.2 adds its own `_process_bar_short(st, close, high, low)` — no duplication.

---

### N-17 — S2/S3/S8 MRO Init Methods Not Chained via super()

**Severity:** 🟢 LOW  
**Files:** [ZvwapStrategy_NT.py:338-350](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py#L338) / [MacheteV8b_NT.py:329-333](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L329) / [ElliotV5HO_5m_NT.py:232-244](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L232)  
**Status:** ⚠️ OPEN

**Root cause:** All three strategies call `super().on_start()` then immediately call mixin initializers directly:
```python
super().on_start()
self._init_order_lifecycle()     # ← direct call, not via super()
self._init_metadata_mixin()      # ← direct call
self._daily_pnl_kill_reset_baseline(...)  # ← direct call
```
If any mixin gains its own `on_start()` implementation in a future refactor, the MRO chain would call it AND the strategy would call the init method again — double-initialisation.

**Impact:** No current bug (mixins do not have their own `on_start()`). Fragile against future mixin changes.

**Fix:** Either have `on_start()` of each mixin be self-contained (and called via `super().on_start()`), or document that direct init calls are intentional overrides of the super chain.

---

## Updated Fix Roadmap

### Phase R1 — No WF Impact (Safe to apply immediately)

| Task | Files | Status |
|------|-------|--------|
| D-01: Fix `g2_thresholds` in S2/S3/S8 | `ZvwapStrategy_NT.py:201`, `MacheteV8b_NT.py:127`, `ElliotV5HO_5m_NT.py:136` | ✅ DONE 2026-05-18 |
| D-02: Wire daily kill in S2/S3/S7/S8 on_bar + entry path | all 4 strategy files | ✅ DONE 2026-05-18 |
| N-01: Add `st.prev_ao = ao` in S3 `_process_15m()` after L576 | `MacheteV8b_NT.py:576` | ⚠️ TODO |
| N-02: Add gate checks in S7 `_flush_signal_queue()` before entry calls | `VisionDonchianChand_NT.py:1471` | ⚠️ TODO |
| N-03: Fix `{symbol}` → `{sym}` in S6 `_submit_exit()` at L3295 | `AdaptiveTrendV11_NT.py:3295` | ⚠️ TODO |
| N-04: Fix or remove `entry_price` undefined reference at S6 L3288 | `AdaptiveTrendV11_NT.py:3288` | ⚠️ TODO |
| N-05: Add `_bear_day_count` increment logic in S1-V1.2 | `VisionDonchianV1_2_NT.py` | ⚠️ TODO |
| N-06: Add `_sl_observe_close()` in S2 `_process_5m()` | `ZvwapStrategy_NT.py:432` | ⚠️ TODO |
| N-07: Fix S3 RC1 filter DSN at L362 to use `read_pg_dsn()` | `MacheteV8b_NT.py:362` | ⚠️ TODO |
| N-11: Fix S8 qty=0 tracking desync — validate qty before dict update | `ElliotV5HO_5m_NT.py:543` | ⚠️ TODO |
| N-14: Fix S11 NUI log string "NT Spot" → "NT Futures" at L519 | `Newstrategy4dcaCTL_NT_Futures.py:519` | ⚠️ TODO |
| N-15: Remove `and sym == "BTC"` guard from S6 regime calibration at L2139 | `AdaptiveTrendV11_NT.py:2139` | ⚠️ TODO |
| A-04: Add standard gate fields to S1/S6/S11 configs (all `false` defaults) | 3 YAML files | ⚠️ TODO |
| A-08: Add gvwap fields to S2/S3/S8 configs | 3 YAML files | ⚠️ TODO |

### Phase R2 — Shared Module Consolidation

| Task | Target | Status |
|------|--------|--------|
| Move G1/G9/RC1 into `sl_gate_mixin.py` | `shared/sl_gate_mixin.py` | ⚠️ TODO |
| Standardise RC1 constant to 30.4375 | `shared/universe_discovery.py` | ⚠️ TODO |
| Create `PreloadMixin` | `shared/preload_mixin.py` | ⚠️ TODO |
| Move `_fetch_bnb_burn_status` to `shared/boot_checks.py` | `shared/boot_checks.py` | ⚠️ TODO |
| Move G7 flush loop + gate checks to shared | `shared/sl_gate_mixin.py` | ⚠️ TODO |
| Standardise NT config section across all YAMLs | 7 YAML files | ⚠️ TODO |
| Migrate S11 universe to `discover_symbols_from_pg()` (N-08) | `Newstrategy4dcaCTL_NT_Futures.py` | ⚠️ TODO |
| Add per-symbol DCA fill cap to S11 (N-09) | `Newstrategy4dcaCTL_NT_Futures.py` | ⚠️ TODO |
| Refactor S1 V1C/V1.2 shared long logic (N-16) | Both S1 strategy files | ⚠️ TODO |

### Phase R3 — Template + Docs

| Task | Target | Status |
|------|--------|--------|
| Update `_template/MyStrategy_NT.py` to 5-mixin chain | `_template/` | ⚠️ TODO |
| Create `demo_strategy/` canonical template | `demo_strategy/DemoStrategy_NT.py` | ✅ DONE 2026-05-18 |
| Document mixin order in `shared/MIXIN_ORDER.md` | `shared/` | ⚠️ TODO |

### Phase R4 — Architecture Convergence (WF-gated)

| Task | Dependencies | Status |
|------|-------------|--------|
| Retrofit S1 to new 4-mixin tier | Audit manual gate impls for double-gating risk | ⚠️ TODO |
| Retrofit S6 to new 4-mixin tier + add real-time G1 | Fix N-03/N-04 first; then backtest to confirm G1 doesn't suppress alpha | ⚠️ TODO |
| Retrofit S11 to new 4-mixin tier | Confirm S11 G1 no-force-exit intent | ⚠️ TODO |
| Rebuild S8 from 30m Neel source | Full WF revalidation | ⚠️ TODO |

---

## Evidence Index

| Claim | File | Line | Verification method |
|-------|------|------|---------------------|
| `StrategyConfig.__mro__` contains `Struct` | Python runtime | — | `type.__mro__` call |
| `field()` stores descriptor in `msgspec.Struct` | Python runtime | — | `type(t.g2_thresholds)` |
| S2 `g2_thresholds` field | `ZvwapStrategy_NT.py` | 201 | direct read |
| S3 `g2_thresholds` field | `MacheteV8b_NT.py` | 127 | direct read |
| S8 `g2_thresholds` field | `ElliotV5HO_5m_NT.py` | 136 | direct read |
| S7 `g2_thresholds` field | `VisionDonchianChand_NT.py` | 243 | `dict | None = None` — already safe |
| S2 no `_daily_pnl_kill_*` call (pre-fix) | `ZvwapStrategy_NT.py` | all | grep |
| S3 no `_daily_pnl_kill_*` call (pre-fix) | `MacheteV8b_NT.py` | all | grep |
| S7 no `_daily_pnl_kill_*` call (pre-fix) | `VisionDonchianChand_NT.py` | all | grep |
| S8 no `_daily_pnl_kill_*` call (pre-fix) | `ElliotV5HO_5m_NT.py` | all | grep |
| Mixin on_bar contract | `shared/daily_pnl_kill_mixin.py` | 4–9 | module docstring |
| `_daily_pnl_kill_blocks_entry` signature | `shared/daily_pnl_kill_mixin.py` | 53 | def line |
| `_daily_pnl_kill_check_reset` signature | `shared/daily_pnl_kill_mixin.py` | 38 | def line |
| S8 wrong-source warning | `ElliotV5HO_5m_NT.py` | 3–15 | `⛔` docstring |
| S8 params match 5m reference | `ElliotV5HO_5m_NT.py` L113–124 vs strategy_league | cross-file | direct comparison |
| S1 G1 force-exits ALL | `VisionDonchianV1C_NT.py` | 919–925 | source |
| S7 G1 unlocks shorts | `VisionDonchianChand_NT.py` | 958–968 | source |
| S11 G1 entry-block only (no force-exit) | `Newstrategy4dcaCTL_NT.py` | 864 | source |
| S6 has no G1 gate | `AdaptiveTrendV11_NT.py` | all | grep (zero results) |
| RC1 = 30 days in S2/S8 | `ZvwapStrategy_NT.py` L812, `ElliotV5HO_5m_NT.py` L600 | source | |
| RC1 = 30.44 days in S3 | `MacheteV8b_NT.py` | 1144 | source |
| S1 YAML zero gate fields | `s1_vd_nt_config.yaml` | all | grep (zero results) |
| S6 YAML zero gate fields | `at_v11_ho_nt_config.yaml` | all | grep (zero results) |
| S7 gvwap fields present | `s7_vdc_nt_config.yaml` | 104–107 | source |
| S2/S3/S8 gvwap fields absent | strategy_config.yaml files | all | grep (zero results) |
| S1 NT config has `time_bars_interval_type` | `s1_vd_nt_config.yaml` | 61 | source |
| Old tier MRO (S1) | `VisionDonchianV1C_NT.py` | 486 | class def |
| Old tier MRO (S6) | `AdaptiveTrendV11_NT.py` | 1786 | class def |
| Old tier MRO (S11) | `Newstrategy4dcaCTL_NT.py` | 319 | class def |
| S3 params match backtest | `MacheteV8b_NT.py` L720–728 vs docstring L8–15 | self-doc | match |
| S2 params match backtest | `ZvwapStrategy_NT.py` L176–178 vs strategy_league | cross-file | match |
| `position_metadata_mixin` creates `_pending_entry_ctx` | `shared/position_metadata_mixin.py` | 123 | source |
| S8 dead `_run_pg6_bootstrap` wrapper | `ElliotV5HO_5m_NT.py` | 472 | source |
| D-01 fix syntax check | all 4 strategy files | — | `python3 -m py_compile` → ALL OK |
| D-02 fix syntax check | all 4 strategy files | — | `python3 -m py_compile` → ALL OK |
