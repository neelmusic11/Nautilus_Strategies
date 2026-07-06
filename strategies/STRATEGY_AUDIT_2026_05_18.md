# Nautilus Strategies — Adversarial Audit & Code Review
**Date:** 2026-05-18  
**Scope:** All 7 live-deployed strategies: S1, S2, S3, S6, S7, S8, S11  
**Total codebase:** 15,054 lines across strategy files + 35 shared modules  
**Audit types:** Adversarial (silent failures), Code review (correctness), Complexity (maintainability)

---

## Executive Summary

The fleet has **two incompatible architectural tiers** that create a bifurcated maintenance burden. S2/S3/S7/S8 ("new tier") use 4+ mixins and SLGateMixin for standardised gate infrastructure. S1/S6/S11 ("old tier") manually implement all gate logic. Across both tiers, G1 (BTC regime) and G9 (volume filter) are re-implemented 4 separate times with diverging logic. The template (`_template/`) does not reflect the current mixin stack. S8 is deployed from the wrong source with an active `⛔` warning in its own docstring. Total configuration surface is 47 fields in one config (S7), with no automated validation that required fields are present.

**Risk-ranked top issues:**

| # | Severity | Issue |
|---|----------|-------|
| A-01 | 🔴 CRITICAL | S8 deployed from wrong source — missing 30m TF, trend filter, dynamic offset |
| A-02 | 🔴 CRITICAL | G1 and G9 have 4 independent implementations — logic diverges silently |
| A-03 | 🔴 CRITICAL | S1/S6 missing SLGateMixin + DailyPnLKillMixin — no standardised gate stack |
| A-04 | 🟠 HIGH | Config gate fields missing from S1/S6/S11 — operators cannot flip gates via NUI |
| A-05 | 🟠 HIGH | RC1 calendar constant diverges: 30 days (S2/S8) vs 30.44 days (S3) |
| A-06 | 🟠 HIGH | Preload pattern duplicated across 5 strategies (~100 lines each) |
| A-07 | 🟠 HIGH | Health file paths hardcoded, not config-driven — breaks multi-instance |
| A-08 | 🟡 MEDIUM | gvwap gate fields present in S7 config, missing from S2/S3/S8 |
| A-09 | 🟡 MEDIUM | Template does not include SLGateMixin or DailyPnLKillMixin |
| A-10 | 🟡 MEDIUM | `_fetch_bnb_burn_status` duplicated in every strategy file |
| A-11 | 🟡 MEDIUM | NT config section diverges: S1 has 12 keys, others have 8 |
| A-12 | 🟡 MEDIUM | G7 signal queue duplicated per strategy, not in shared module |
| A-13 | 🟡 MEDIUM | symbol_map section only in S8 YAML, others have inline dict |
| A-14 | 🟢 LOW | S6 is on completely separate architectural track (carry gate only) |
| A-15 | 🟢 LOW | Config field count ranges from 11 to 47 — no standardised sections |

---

## A-01 — S8 Deployed from Wrong Source

**Severity:** 🔴 CRITICAL  
**File:** [S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L3)  
**Evidence:** Lines 3–15 contain an active `⛔` warning:

```
⛔ FIX-SL04-X: THIS FILE WAS PORTED FROM THE WRONG SOURCE.
   Ported from: Strategy League / 2025.43f.ElliotV5HO_DONE/ElliotV5HO.py (5m original)
   Should be:   /home/neelesh/freqtrade/user_data/strategies/ElliotV5HO-spot-30m_Neel.py (30m Neel variant)
   
   Missing from correct source:
   - 30m timeframe (not 5m)
   - Dynamic volatility-adjusted entry offset (low_offset_dyn)
   - 1H informative pair EMA50/200 trend filter
   - BTC 1H trend filter on Entry 2
   - Time-based exit (12h losers)
   - Full ROI table {0:0.215, 40:0.132, 87:0.086, 201:0.03}
   
   DO NOT USE for backtesting until rebuilt.
```

**Impact:** The live strategy in slot S8 is trading a 5m EWO dip-buy that was validated at 30m. Entry offset is static (`low_offset=0.978`) not volatility-adjusted. No 1H informative trend filter. No time-based exit for losers. The hard stop at -18.9% is the only risk management outside of the trailing stop.

**Fix:** Rebuild S8 from the correct source (`ElliotV5HO-spot-30m_Neel.py`). All walk-forward parameters must be re-validated before deploying the rebuilt version. The current version can remain live but must be tagged as "interim / pending rebuild."

---

## A-02 — G1 and G9 Have 4 Independent Implementations

**Severity:** 🔴 CRITICAL  
**Evidence:** `grep -rn "def _g1_ok\|def _g9_ok\|def _passes_volume_gate"` across all strategies shows:

| Strategy | G1 method | G9 method | G9 threshold check |
|----------|-----------|-----------|-------------------|
| S2 | `_g1_ok()` L780 | `_g9_ok(st)` L784 | `sum(st.vol_not[-n:]) / n * 288` |
| S3 | `_g1_ok()` L1105 | `_g9_ok_15m(st)` L1113 | `sum(st.vol_not_15m[-n:]) / n * 96` |
| S7 | `_compute_regime()` L1087 | `_passes_volume_gate(sym, close)` L1431 | separate `_check_volume()` L1439 |
| S8 | `_g1_ok()` L565 | `_g9_ok(st)` L570 | `sum(st.vol_not[-n:]) / n * 288` |
| S1 | manual inline at L919 | `_passes_volume_gate(sym, close)` L1366 | different rolling structure |
| S6 | **none — carry gate only** | **none** | n/a |
| S11 | feature-flagged, no `_g1_ok` method | feature-flagged | via SLGateMixin G9-LIQ only |

**Specific divergences:**

- **RC1 calendar constant:** S2/S8 use `30 * 86400 * 1e9` (30 days/month). S3 uses `30.44 * 86400 * 1e9` ([S3 L1138](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L1138) vs [S2 L809](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py#L809)). 0.44-day drift per month across fleet means RC1 opens ~13 days earlier in S3 than S2/S8 for a 12-month history filter.

- **G9 bars-per-day constant:** S2/S8 use `* 288` (5m bars), S3 uses `* 96` (15m bars). This is correct for the timeframe but is hardcoded, not derived from config. If a timeframe changes, the constant silently becomes wrong.

- **G1 force-exit semantics:** S2/S3/S8 only force-exit LONG positions on G1 bear ([S2 L474](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py#L474)). S7 force-exits longs AND unlocks short entries on bear ([S7 L960](S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py#L960)). S1 force-exits ALL positions ([S1 L923](S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py#L923)). Three different G1 behaviors across the fleet.

**Fix:** Move G1 and G9 into `sl_gate_mixin.py`. The mixin already owns G2/S13/S14/REG-V11 — G1 and G9 belong there. Add `_sl_g1_ok()` and `_sl_g9_ok(notional_deque, tf_bars_per_day)` as standardised methods. The G7 flush loop should also move to the mixin.

---

## A-03 — S1/S6 Missing SLGateMixin and DailyPnLKillMixin

**Severity:** 🔴 CRITICAL  
**Evidence:**
```python
# S1 class (L486):
class VisionDonchianV1C_NTStrategy(OrderLifecycleMixin, PositionMetadataMixin, Strategy)

# S6 class (L1786):
class AdaptiveTrendV11_NTStrategy(OrderLifecycleMixin, PositionMetadataMixin, Strategy)

# S11 class (L319):
class Newstrategy4dcaCTL_NTStrategy(OrderLifecycleMixin, PositionMetadataMixin, Strategy)

# S2/S3/S7/S8 class (correct):
class ZvwapStrategy_NT(OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy)
```

**Consequences for S1:**
- REG-V11 (BTC regime volatility scaler) is absent — leverage not adjusted for chaos regime
- VSCORE (per-symbol realised-vol size scaler) is absent — position sizes not volatility-normalised
- S13/S14 (BTC EMA slope suppress gates) are absent
- `DailyPnLKillMixin._daily_pnl_kill_blocks_entry()` is absent — S1 implements its own daily kill via inline `hard_floor_stop.py` calls, creating a divergent code path

**Consequences for S6:**
- Same as S1 above
- Additionally, S6 has NO G1 gate at all — it uses a carry gate instead. During a BTC bear regime, S6 continues to enter long positions unless the carry gate happens to block them.

**Consequences for S11:**
- G1/G9 are feature-flagged but wired to a stub without SLGateMixin's full infrastructure

**Fix:** Retrofit S1, S6, S11 to include `SLGateMixin` and `DailyPnLKillMixin` in the inheritance chain, following the standard MRO documented in [shared/MIXIN_ORDER.md](shared/MIXIN_ORDER.md).

---

## A-04 — Gate Fields Missing from S1/S6/S11 Configs

**Severity:** 🟠 HIGH  
**Evidence:** Gate field matrix across all configs:

```
Field                  S1      S6      S11     S2      S3      S7      S8
g1_enabled             MISSING MISSING Present Present Present Present Present
g2_enabled             MISSING MISSING MISSING Present Present Present Present
g9_enabled             MISSING MISSING Present Present Present Present Present
g9_liq_enabled         MISSING MISSING MISSING Present Present Present Present
rc1_enabled            MISSING MISSING MISSING Present Present Present Present
g7_volume_sort         MISSING MISSING MISSING Present Present Present Present
reg_v11_enabled        MISSING MISSING MISSING Present Present Present Present
vscore_enabled         MISSING MISSING MISSING Present Present Present Present
gamma_enabled          MISSING MISSING MISSING Present Present Present Present
gvwap_macro_enabled    MISSING MISSING MISSING MISSING MISSING Present MISSING
s13_enabled            MISSING MISSING MISSING Present Present Present Present
s14_enabled            MISSING MISSING MISSING Present Present Present Present
```

**Impact:** NUI gate management panel cannot toggle G1/G9 for S1/S6/S11 because the fields don't exist in their configs. Operators must edit YAML files directly — a live-system risk.

**Fix:** Add all standard gate fields to S1/S6/S11 configs with safe defaults. S6 can default G1/G9 to `false` given it uses carry gates, but the fields must be present for operational consistency.

---

## A-05 — RC1 Calendar Constant Diverges Across Fleet

**Severity:** 🟠 HIGH  
**Evidence:**
- [S2 L809](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py#L809): `30 * 86400 * 1_000_000_000` (30 days/month)
- [S8 L596](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L596): `30 * 86400 * 1_000_000_000` (same)
- [S3 L1138](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L1138): `int(30.44 * 86400 * 1e9)` (30.44 days/month)

**Impact:** For a 6-month RC1 filter, S3 allows symbols 2.64 days earlier than S2/S8. For 12-month filter, the drift is 5.28 days. Backtest validation was performed with one value; live execution uses a different value.

**Fix:** Standardise to `30.4375` (365.25 / 12, the mean Gregorian month). Put this constant in `shared/universe_discovery.py` and have all strategies import it.

---

## A-06 — Preload Pattern Duplicated Across 5 Strategies

**Severity:** 🟠 HIGH  
**Evidence:** Each of S1, S2, S3, S7, S8 implements its own `_preload_from_db()` and `_load_first_bar_ts()`:

| Strategy | Method | Lines | Notes |
|----------|--------|-------|-------|
| S1 | `_preload_1h_bars_from_db()` | ~80 lines | Separate RC1 load |
| S2 | `_preload_from_db()` L828 | 30 lines | 5m bars only |
| S3 | `_preload_from_db()` L1164 | 64 lines | 15m + 1h separate passes |
| S7 | `_preload_db_1h()` (in `_compute_regime_loop`) | ~90 lines | Regime-specific |
| S8 | `_preload_from_db()` L601 | 30 lines | Identical to S2 |

S8's `_preload_from_db()` is character-for-character identical to S2's. Both load 5m bars, call `_update_indicators()`, call `_sl_observe_close()`. There is zero differentiation.

**Impact:** Bug fixes to the preload pattern must be applied manually to 5 files. A fix applied to S2 was not automatically applied to S8. This has already caused at least one incident (the `_fetch_bnb_burn_status` missing method crash on 2026-05-18).

**Fix:** Move `_preload_from_db()` and `_load_first_bar_ts()` into a `PreloadMixin` in `shared/`. The base implementation handles 5m bars; strategies override `_preload_bar_timeframes()` to specify `["15m", "1h"]` etc.

---

## A-07 — Health File Paths Hardcoded

**Severity:** 🟠 HIGH  
**Evidence:**
```python
# S1: VisionDonchianV1C_NT.py (no line shown - derived from health file pattern)
HEALTH_FILE = _Path("/tmp/s1_vd_nt_health")

# S6: AdaptiveTrendV11_NT.py
HEALTH_FILE = _Path("/tmp/at_v11_ho_nt_health")

# S7: VisionDonchianChand_NT.py
_HEALTH_FILE = _Path("/tmp/visiondonchand_health")

# S8: ElliotV5HO_5m_NT.py L71
_HEALTH_FILE = _Path("/tmp/elliotv5ho_5m_health")
```

**Problems:**
1. Path is a module-level constant, not from config. Cannot be changed without editing source.
2. Two strategies running in demo mode for the same slot (e.g. A/B test) would collide on the same health file path.
3. `/tmp/` is world-readable. Health file timestamp leaks information about strategy liveness.
4. No validation that `/tmp` is writable at startup — silently produces stale health checks.

**Fix:** Add `health_file: str = ""` to all strategy configs. Fall back to `/tmp/{strategy_id}_health` when empty, deriving from `cfg.nui_strategy_id` (which is already config-driven and unique per slot).

---

## A-08 — G-VWAP Gate Fields Present in S7 Config, Missing Elsewhere

**Severity:** 🟡 MEDIUM  
**Evidence:**
```yaml
# S7 strategy_config.yaml (lines 104-107):
gvwap_macro_enabled: false
gvwap_dev_enabled: false
gvwap_width_enabled: false
```
```yaml
# S2, S3, S8 strategy_config.yaml:
# gvwap_* fields: ABSENT
```

`SLGateMixin._sl_entry_blocked()` reads `getattr(cfg, "gvwap_macro_enabled", False)` — so S2/S3/S8 silently default these gates to `false`. This works correctly but means operators cannot see or toggle these gates from the NUI for those strategies. When G-VWAP gates are ready to be enabled, S2/S3/S8 configs will need manual edits.

**Fix:** Add gvwap fields to S2/S3/S8 configs with `false` defaults.

---

## A-09 — Template Missing Modern Mixin Stack

**Severity:** 🟡 MEDIUM  
**Evidence:** [_template/MyStrategy_NT.py L140](._template/MyStrategy_NT.py#L140):
```python
class MyNTStrategy(OrderLifecycleMixin, PositionMetadataMixin, Strategy):
```

The current template is missing `SLGateMixin` and `DailyPnLKillMixin`. Any new strategy built from this template will be on the "old tier" by default without the developer realising the difference. The template also does not show:
- `_sl_gates_init()` call in `on_start()`
- `_sl_on_btc_bar(high, low)` routing in `on_bar()`
- G1/G9 check pattern before entry
- `_sl_entry_blocked(canon)` call
- `_sl_size_mult(canon)` in position sizing

**Fix:** Update `_template/MyStrategy_NT.py` to use the full 5-component inheritance chain and show all gate wiring patterns.

---

## A-10 — `_fetch_bnb_burn_status` Duplicated in Every Strategy

**Severity:** 🟡 MEDIUM  
**Evidence:**
- [S1 VisionDonchianV1C_NT.py ~L750](S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py) — full implementation
- [S2 ZvwapStrategy_NT.py ~L820](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py) — full implementation
- [S3 MacheteV8b_NT.py ~L1230](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py) — full implementation
- [S8 ElliotV5HO_5m_NT.py L477](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L477) — full implementation (plus redundant `_run_pg6_bootstrap` wrapper at L472)

Each copy reads `/run/secrets/binance_api_key`, constructs a signed SAPI request, checks `STRATEGY_MODE` env var. If the signing logic or endpoint changes, all copies must be updated. S8 calls it twice — once directly in `on_start()` (L235) and once in the dead `_run_pg6_bootstrap()` wrapper (L473).

**Fix:** Move `_fetch_bnb_burn_status` into `shared/boot_checks.py` as a standalone function. The `assert_bnb_burn_disabled` helper in `boot_checks.py` already calls it as a callback — it can provide a default implementation that strategies can override.

---

## A-11 — NT Config Section Diverges: S1 Has 12 Keys, Others Have 8

**Severity:** 🟡 MEDIUM  
**Evidence:**
```yaml
# S1 s1_vd_nt_config.yaml nt section: 12 keys including:
time_bars_interval_type: left-open
time_bars_build_with_no_updates: true
validate_data_sequence: true
```
```yaml
# S2/S3/S7/S8 strategy_config.yaml nt section: 8 keys
# Missing: time_bars_interval_type, time_bars_build_with_no_updates, validate_data_sequence
```

`time_bars_interval_type: left-open` affects bar timestamp semantics. `validate_data_sequence: true` adds runtime sequence validation. These are missing from the newer strategies — they may be running with different default values without knowing it.

**Fix:** Audit which NT engine config defaults differ from S1's explicit settings. Either adopt the S1 settings fleet-wide (if intentional), or document why each strategy uses different values.

---

## A-12 — G7 Signal Queue Duplicated Per Strategy

**Severity:** 🟡 MEDIUM  
**Evidence:** G7 volume-sort deferred entry queue implemented separately in:
- [S2 L365](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py#L365): `self._signal_queue: dict[int, list[dict]] = {}`
- [S3 L366](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L366): same pattern
- [S7](S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py): similar pattern with direction-aware sort
- [S8 L255](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L255): same as S2

The `_flush_signal_queue()` method is also duplicated:
- [S2 L792](S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py#L792)
- [S3 L1149](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L1149)
- [S8 L563](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L563)

**Fix:** Move G7 queue management into `SLGateMixin` as `_sl_g7_queue_push(canon, bar, notional)` and `_sl_g7_queue_flush(ts_ns) -> list[dict]`. Strategies call the flush, receive sorted signals, and decide to enter or not.

---

## A-13 — symbol_map Only in S8 YAML; Others Use Inline Dict

**Severity:** 🟡 MEDIUM  
**Evidence:**
```yaml
# S8 strategy_config.yaml lines 50-52:
symbol_map:
  PEPE: 1000PEPE
```
```python
# S2/S3/S7/S8 all have inline:
_FM: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "XEC": "1000XEC",
}
```

The `symbol_map` YAML section in S8 may be read by the runner for logging but the actual runtime normalisation uses the hardcoded `_FM` dict. When Binance adds a new 1000x token (e.g. `1000CAT`), all 4 strategy files need editing.

**Fix:** Move `_FM`/`_FR` into `shared/symbol_normalization.py` as `FUTURES_SYMBOL_MAP` and `FUTURES_SYMBOL_REVERSE`. Strategies import it. The YAML `symbol_map` field can drive the runner's display layer.

---

## A-14 — S6 on Completely Separate Architectural Track

**Severity:** 🟢 LOW  
**Evidence:** S6 AdaptiveTrend V11:
- 4,226 lines — largest strategy in fleet (28% of total LOC)
- Gate architecture: carry gate only (`carry_lo/hi/up/dn`)
- No G1 (BTC regime), no G9 (volume filter), no G7, no RC1
- S6 config: only 11 `strategy` section fields vs 47 for S7
- During a BTC bear regime, S6 continues entering long positions

This is not a bug per se — S6 uses a different carry-rate based regime filter that was validated independently. However:
- S6 has its own 4-state regime classifier with different leverage schedule
- It doesn't benefit from BTC regime protection during severe bear markets
- It cannot be operated from a unified gate dashboard

**Fix (long-term):** Add optional G1 as a safety net even in S6. Make G1 configurable with `g1_enabled: false` default so the carry-validated behavior is unchanged until explicitly enabled.

---

## A-15 — Config Field Count 11–47 With No Standard Sections

**Severity:** 🟢 LOW  
**Evidence:**

| Strategy | `strategy` section fields | Gate fields | Signal fields | Runtime fields |
|----------|--------------------------|-------------|---------------|----------------|
| S6 | 11 | 0 | 5 | 6 |
| S11 | 13 | 3 | 3 | 7 |
| S1 | 30 | 8 | 8 | 14 |
| S3 | 30 | 12 | 6 | 12 |
| S2 | 39 | 13 | 8 | 18 |
| S8 | 39 | 13 | 8 | 18 |
| S7 | 47 | 15 | 12 | 20 |

A new developer copying S7's config to create a new strategy must understand 47 fields, many of which are gate infrastructure (not strategy-specific). Comments in config files help but the absence of mandatory field sections (e.g. `# ── REQUIRED: Signal params ──`) makes it hard to identify what truly needs changing.

**Fix:** Add explicit section headers as YAML comments in all configs. Divide into: REQUIRED (must change per strategy), GATE_STACK (standard, copy verbatim), RUNTIME (env-specific), NUI (display only).

---

## Wiring Bugs Found

### W-01 — S8 `_run_pg6_bootstrap()` Double-Calls Bootstrap

**File:** [S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py L472](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L472)

`on_start()` (L234-240) already calls:
```python
assert_bnb_burn_disabled(self._fetch_bnb_burn_status, ...)
init_nui_and_pg(self)
register_force_exit_callback(self)
```
Then `_run_pg6_bootstrap()` (L472-476) does the same three calls again. This method is never called from `on_start()` — it is dead code from a copy-paste artifact. If it were ever wired in, the NUI client would be re-registered and the force-exit callback would be overwritten.

**Fix:** Delete `_run_pg6_bootstrap()` from S8.

### W-02 — BTC Subscription Timing Inconsistency

S3 subscribes BTC before the symbol loop ([S3 L347](S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py#L347)). S2/S7/S8 subscribe BTC after the symbol loop. This is not a bug but means S3 may receive the first BTC bar marginally earlier during startup warmup. The inconsistency adds cognitive load when reviewing `on_start()` across strategies.

### W-03 — S2/S3 Warm-Path `_sl_on_btc_bar` Previously Used Wrong Signature

This was fixed on 2026-05-18 but worth recording: the correct signature is `_sl_on_btc_bar(high, low)` — exactly 2 positional args after `self`. The mixin docstring at [shared/sl_gate_mixin.py](shared/sl_gate_mixin.py) and the canonical call site [S8 L303](S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py#L303) confirm this. Any future strategy must not pass `volume` or `ts_event`.

---

## Complexity Metrics

### Lines per Strategy

| Strategy | Total Lines | Signal LOC | Gate LOC | Boilerplate LOC |
|----------|------------|-----------|---------|----------------|
| S6 AdaptiveTrend V11 | 4,226 | ~1,400 | ~300 | ~2,526 |
| S7 VisionDonchianChand | 2,842 | ~600 | ~400 | ~1,842 |
| S1 VisionDonchian V1C | 2,818 | ~500 | ~500 | ~1,818 |
| S11 NS4DCA | 2,307 | ~400 | ~200 | ~1,707 |
| S3 MacheteV8b | 1,355 | ~400 | ~300 | ~655 |
| S2 ZvwapStrategy | 857 | ~250 | ~200 | ~407 |
| S8 ElliotV5HO-5m | 649 | ~200 | ~150 | ~299 |
| **TOTAL** | **15,054** | **~3,750** | **~2,050** | **~9,254** |

~9,254 lines are boilerplate (preload, health, bootstrap, mixin init, event hooks). This is **61% of the total codebase** that could be in shared modules.

### Shared Module Coverage Gap

The following patterns appear in 3+ strategy files but have no shared implementation:

| Pattern | Occurrences | Shared? | Fix |
|---------|------------|---------|-----|
| `_preload_from_db()` | 5 | ❌ | `PreloadMixin` |
| `_load_first_bar_ts()` | 5 | ❌ | `PreloadMixin` |
| `_fetch_bnb_burn_status()` | 5 | ❌ | `boot_checks.py` |
| `_g1_ok()` / G1 check | 4 | ❌ | `SLGateMixin` |
| `_g9_ok()` / volume check | 4 | ❌ | `SLGateMixin` |
| `_signal_queue` G7 flush | 4 | ❌ | `SLGateMixin` |
| `_FM`/`_FR` symbol maps | 4 | ❌ | `symbol_normalization.py` |
| `_BL` blacklist | 4 | Partial | `symbol_normalization.py` |
| `_HEALTH_FILE` + `_write_health()` | 7 | ❌ | Config-driven + shared util |
| `_rc1_ok()` | 3 | ❌ | `SLGateMixin` or `PreloadMixin` |
| `_nui_heartbeat()` | 5 | ❌ | `nui_pg_wiring.py` |
| `_count_open_positions()` | 5 | ❌ | Shared util or mixin |

---

## Evidence-Based Solution Roadmap

### Phase R1 — Critical Fixes (do first, no WF impact)

1. **R1.1:** Delete `_run_pg6_bootstrap()` dead code from S8. 1 line deleted.
2. **R1.2:** Add gvwap gate fields to S2/S3/S8 configs (`gvwap_macro_enabled: false`, etc.).
3. **R1.3:** Add all standard gate fields to S1/S6/S11 configs with safe `false` defaults.
4. **R1.4:** Standardise RC1 constant to `30.4375` in `shared/universe_discovery.py`. Update S2/S3/S8.
5. **R1.5:** Tag S8 as "interim / pending rebuild" in STRATEGY.md. Track rebuild as P0 backlog item.

### Phase R2 — Shared Module Consolidation

6. **R2.1:** Move `_fetch_bnb_burn_status` into `shared/boot_checks.py` as `fetch_bnb_burn_status_default()`. Strategies pass it as `boot_checks.assert_bnb_burn_disabled(self, fn=boot_checks.fetch_bnb_burn_status_default)`.
7. **R2.2:** Move `_FM`/`_FR`/`_BL` into `shared/symbol_normalization.py` as `FUTURES_SYMBOL_MAP`, `FUTURES_SYMBOL_REVERSE`, `FUTURES_BLACKLIST`.
8. **R2.3:** Add `_sl_g1_ok()`, `_sl_g9_ok(notional_deque, tf_bars_per_day)`, `_sl_rc1_ok()` to `sl_gate_mixin.py`. Deprecate per-strategy implementations.
9. **R2.4:** Add `_sl_g7_queue_push()` and `_sl_g7_queue_flush()` to `sl_gate_mixin.py`. Remove per-strategy duplicates.
10. **R2.5:** Create `shared/preload_mixin.py` with `PreloadMixin` providing `_preload_from_db()` and `_load_first_bar_ts()`. Strategies override `_preload_bar_timeframes() -> list[str]`.

### Phase R3 — Template & Documentation

11. **R3.1:** Rewrite `_template/MyStrategy_NT.py` to use full 5-component chain + all gate wiring (see `demo_strategy/` for reference implementation).
12. **R3.2:** Standardise `nt:` config sections fleet-wide using S1's extended settings as the reference.
13. **R3.3:** Add config `health_file: str = ""` to all strategies. Fall back to `f"/tmp/{cfg.nui_strategy_id}_health"`.

### Phase R4 — Architecture Convergence

14. **R4.1:** Retrofit S1/S6/S11 to inherit `SLGateMixin` + `DailyPnLKillMixin`. Requires careful audit of their manual gate implementations to avoid double-gating.
15. **R4.2:** Add optional `g1_enabled: false` to S6 as a safety-net BTC regime gate. Does not change validated carry-gate behavior when disabled.
16. **R4.3:** Rebuild S8 from correct 30m Neel source (`ElliotV5HO-spot-30m_Neel.py`).

---

## Appendix: MRO Canonical Order

Per [shared/MIXIN_ORDER.md](shared/MIXIN_ORDER.md), the enforced MRO for all NT strategies is:

```python
class MyStrategy(
    OrderLifecycleMixin,      # 1st: 16-event super()-chain logger
    PositionMetadataMixin,    # 2nd: NT-native metadata keyed by PositionId
    SLGateMixin,              # 3rd: extended gate stack (G2/S13/S14/REG-V11/VSCORE/...)
    DailyPnLKillMixin,        # 4th: daily drawdown kill arithmetic
    Strategy,                 # 5th: NT base class
):
```

Test enforcement: [shared/tests/test_mixin_mro.py](shared/tests/test_mixin_mro.py) validates this order at runtime but only when tests are executed. No runtime assertion at strategy load time.
