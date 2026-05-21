# Nautilus Strategy Fleet — Master Audit & Fix Plan
**Consolidated:** 2026-05-19 (supersedes FLEET_AUDIT_COMPLETE_2026_05_18.md + REAUDIT_2026_05_18.md for operational use)  
**Audit passes completed:** Pass 1 (initial), Pass 2 (re-audit), Pass 3 (code-evidence, S6 added), Pass 4 (adversarial cross-check, 2026-05-19)  
**Scope:** 8 live strategies (S1-V1C, S1-V1.2, S2, S3, S6, S7, S8, S11) + `demo_strategy/` template  
**Fixes applied:** D-01, D-02, D-03 (2026-05-18) — all other findings are OPEN  
**Rule:** No code changes without explicit user approval per fix. Design first, implement second.

---

## PART 1 — STATUS DASHBOARD

### Already Fixed ✅
| ID | Fix | Applied to |
|----|-----|------------|
| D-01 | `g2_thresholds: dict = {}` (was `field(default_factory=dict)` — msgspec descriptor bug) | S2:201, S3:127, S8:136 |
| D-02 | Wired `_daily_pnl_kill_check_reset()` + `_daily_pnl_kill_blocks_entry()` into `on_bar()` and entry path | S2, S3, S7, S8 |
| D-03 | Removed redundant `_pending_entry_ctx` from demo `__init__` | demo_strategy |

### Refuted — Do Not Fix 🚫
| ID | Finding | Refutation |
|----|---------|------------|
| ~~N-05~~ | S1-V1.2 `_bear_day_count` never incremented — shorts permanently locked | Counter IS incremented at L1057 (`else` block on `not self._btc_is_bull`); unlock at L1059-1060; warmup seeds at L1221-1223 |
| ~~N-15~~ | S6 monthly regime delayed up to 7h on non-BTC bars | `sym == "BTC"` guard at L2139 is intentional — `_calibrate()` reads `bar_data["BTC"]` at L1256; guard is load-bearing |

---

## PART 2 — FIX BATCHES (ordered by priority)

> **Before touching any file:** run `git status` in Nautilus_Strategies to confirm clean working tree. One commit per fix batch item. Syntax-check each file after every edit: `python3 -m py_compile <file>`.

---

### BATCH 1 — CRITICAL: Apply Before Next Live Session

These affect live P&L or create live crashes. Fix order within the batch matters where noted.

---

#### [ ] B1-01 — N-03 + N-04 (S6): `_submit_exit()` live path crashes on exit

**File:** `S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py`  
**Fix N-03 first, then N-04.** Both are in the same code block. N-04 fires silently first (swallowed), N-03 is the hard crash.

**N-04 root cause (silent, HIGH):** `entry_price` is referenced at L3288 but never defined in the live branch. The `NameError` is caught by `except Exception:` at L3290 → `ref_price` set to `0.0` silently on every live exit.

**N-03 root cause (CRITICAL hard crash):** f-string `{symbol}` at L3295 — parameter name is `sym`. Crashes with unhandled `NameError` whenever `quantize_qty_to_step()` returns `None` (LOT_SIZE rounding failure). No try/except around L3295.

**Context (read these lines before editing):**
- L3160: `def _submit_exit(self, sym: str, exit_price: float, bar_ts: int, reason: str, qty_override=None):`
- L3231: dry-run early return (bug unreachable in dry-run)
- L3234: `nt_pos, meta = self._get_sym_position_and_metadata(sym)` ← `meta` is available here
- L3287-3298: the broken block:

```python
# CURRENT (broken):
try:
    if entry_price is not None:             # L3288 — NameError, silently swallowed
        ref_price = float(entry_price)
except Exception:
    ref_price = 0.0                         # L3290 — always reached

raw_qty = abs(nt_pos.signed_qty)
qty = quantize_qty_to_step(raw_qty, instrument, price=ref_price)
if qty is None:
    log.warning(f"[EXIT] {symbol} skipped ...")   # L3295 — NameError CRASH
    return
```

**Fix (both N-03 and N-04 together):**
```python
# AFTER FIX:
ref_price = (
    float(meta.entry_price)
    if meta is not None and meta.entry_price is not None
    else float(exit_price)
)

raw_qty = abs(nt_pos.signed_qty)
qty = quantize_qty_to_step(raw_qty, instrument, price=ref_price)
if qty is None:
    log.warning(f"[EXIT] {sym} skipped — LOT_SIZE rounding returned None (ref_price={ref_price})")
    return
```

**Changes:** Remove the try/except block (L3287-3291). Replace with the ref_price derivation above. Change `{symbol}` → `{sym}` at L3295. Confirm `meta` is always in scope at the fix site (it is — set at L3234).

**Test:** `python3 -m py_compile AdaptiveTrendV11_NT.py` → clean. Confirm no other `{symbol}` references in this file (`grep -n "{symbol}" AdaptiveTrendV11_NT.py`).

---

#### [ ] B1-02 — N-01 (S3): `st.prev_ao` never updated — `awesome_macd` signal permanently dead

**File:** `S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py`

**Root cause:** `_process_15m()` computes `ao` at L576 but never writes it to `st.prev_ao`. The preload path `_apply_15m_bar()` at L1306 does write it, so history is correct. But from the first live bar onward, `st.prev_ao` is the stale preload value and never updates. `_sig_awesome_macd(st, macd_line, ao)` reads `st.prev_ao` at L815-818 to detect the zero-crossing — if `prev_ao is None` it returns False immediately.

**CRITICAL placement constraint:** `_sig_awesome_macd()` is called at **L732**. It reads `st.prev_ao` (prev bar) against `ao` (current bar, passed as arg). If the update is placed at or before L732 (e.g., at L579 where `ao` is computed), `st.prev_ao` would equal `ao` — the signal compares the current bar to itself, crossover can never fire. The update MUST come AFTER L736 (`entry_signal = ...`).

**Context:**
- L576: `ao = calc_ao(...)` — AO computed here
- L732: `awesome_macd_ = _sig_awesome_macd(st, macd_line, ao)` — signal reads `st.prev_ao` here
- L736: `entry_signal = quickie or scalp or adx_smas or awesome_macd_ or gettin_moist or hlhb`
- L1306: `st.prev_ao = ao` — only in preload `_apply_15m_bar()`

**Fix:** Add after L736:
```python
entry_signal = quickie or scalp or adx_smas or awesome_macd_ or gettin_moist or hlhb
if ao is not None:              # guard against None from calc_ao on insufficient history
    st.prev_ao = ao             # ← INSERT HERE (after L736)
```

**Test:** `python3 -m py_compile MacheteV8b_NT.py` → clean. Confirm `grep -n "prev_ao" MacheteV8b_NT.py` now shows a write in `_process_15m()` (not just preload).

---

#### [ ] B1-03 — N-02 (S7): `_flush_signal_queue()` bypasses 3 safety gates

**File:** `S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py`

**Root cause:** G7 deferred signal queue (`_flush_signal_queue()` at L1471-1503) enters positions directly without checking:
1. `_daily_pnl_kill_blocks_entry()` — present in direct long path L924, direct short path L1017
2. `_sl_entry_blocked(canon)` — present in direct long path L928-930, direct short path L1024-1026
3. G9 volume gate (`_passes_volume_gate` / `_passes_short_volume_gate`) — present in direct long path L910-917, direct short path L1003-1010

D-02 only patched the direct on_bar entry paths. The flush path was missed.

**Context of the flush loop (L1482-1503):**
```python
for sig in sorted_queue:
    sym = sig["sym"]
    direction = sig["direction"]
    canon = sig["canon"]
    close = sig["close"]
    ...
    if direction == "long":
        self._enter_long(sym, canon, close, ...)   # ← no gates
    else:
        self._enter_short(sym, canon, close, ...)  # ← no gates
```

**Fix:** Insert gate checks inside the loop, before the `_enter_long`/`_enter_short` calls. The loop already has `sym`, `canon`, `close`, `direction`.

```python
for sig in sorted_queue:
    sym = sig["sym"]
    direction = sig["direction"]
    canon = sig["canon"]
    close = sig["close"]

    # Gate 1: Daily PnL kill (must re-check — time may have passed since signal queued)
    _equity = get_strategy_equity(self)
    if self._daily_pnl_kill_blocks_entry(current_equity=_equity):
        log.debug("[SL-G7] %s daily kill BLOCK (flush)", sym)
        continue

    # Gate 2: G9 volume filter (direction-aware)
    if direction == "long":
        if not self._passes_volume_gate(sym, close):
            log.debug("[SL-G7] %s G9 volume BLOCK long (flush)", sym)
            continue
    else:
        if not self._passes_short_volume_gate(sym, close):
            log.debug("[SL-G7] %s G9 volume BLOCK short (flush)", sym)
            continue

    # Gate 3: SL extended gate stack (S13/S14/G2/G9-LIQ/GAMMA)
    _blocked, _reason = self._sl_entry_blocked(canon)
    if _blocked:
        log.debug("[SL-G7] %s _sl_entry_blocked BLOCK (flush): %s", sym, _reason)
        continue

    if direction == "long":
        self._enter_long(sym, canon, close, ...)
    else:
        self._enter_short(sym, canon, close, ...)
```

**Note:** Verify the exact parameter signatures of `_passes_volume_gate`, `_passes_short_volume_gate`, and `_enter_long`/`_enter_short` by reading the method definitions before writing the fix. Also confirm `get_strategy_equity` is already imported in S7 (it is — it's used in the direct path).

**Test:** `python3 -m py_compile VisionDonchianChand_NT.py` → clean. Manual trace: confirm all three gate methods are accessible from the flush context (same class, no extra imports needed).

---

### BATCH 2 — HIGH: Apply This Week (No WF Impact)

---

#### [ ] B2-01 — N-07 (S2/S3/S8): RC1 filter silent fail-open due to empty DSN

**Root cause:** All three strategies call `filter_by_rc1("", ...)` with a hardcoded empty DSN. Unlike `discover_symbols_from_pg()` which auto-resolves DSN internally, `filter_by_rc1()` passes the DSN directly to `psycopg2.connect("")` → connection fails → `except Exception:` at `universe_discovery.py:176-181` returns all symbols unchanged (fail-open). RC1 gate silently does nothing when `rc1_enabled: true`.

**Current state (all three strategies have `rc1_enabled: false` / `min_history_months: 0`):** gate inactive, bug latent. Activating RC1 via config will silently fail.

**Files and exact lines:**

**S2 — `S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py`**
- Import line: `from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1`
- Bug line L361: `_raw = filter_by_rc1("", sorted(_raw), self.cfg.min_history_months)`

**S3 — `S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py`**
- Import line: `from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1`
- Bug line L362: `_raw = filter_by_rc1("", sorted(_raw), self.cfg.min_history_months)`

**S8 — `S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py`**
- Import line: `from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1`
- Bug line L255: `_raw = filter_by_rc1("", sorted(_raw), self.cfg.min_history_months)`

**Fix (same pattern for all three):**

Step 1 — Update import to add `read_pg_dsn`:
```python
from strategies.shared.universe_discovery import discover_symbols_from_pg, filter_by_rc1, read_pg_dsn
```

Step 2 — Change the call:
```python
# BEFORE:
_raw = filter_by_rc1("", sorted(_raw), self.cfg.min_history_months)

# AFTER:
_raw = filter_by_rc1(read_pg_dsn(), sorted(_raw), self.cfg.min_history_months)
```

**Test:** `python3 -m py_compile` each file. Also confirm `read_pg_dsn` is exported from `shared/universe_discovery.py` (`grep "def read_pg_dsn" shared/universe_discovery.py` → should show L31).

---

#### [ ] B2-02 — N-08 (S11): Universe hardcoded from `core/config.py`

**File:** `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py`

**Root cause:** L534 builds universe from `UNIVERSE` constant imported from `core/config.py` — a static Python file. New PG catalogue additions are invisible. Delistings remain until code edit.

**Current call at L534:**
```python
universe = [s.replace("/USDT", "") for s in UNIVERSE if s not in UNIVERSE_BLACKLIST]
```

**Design considerations before implementing:**
- S11 is a SPOT DCA strategy, not Futures (despite the filename). Confirm whether PG catalogue has SPOT coverage (`SELECT * FROM symbol_catalogue WHERE market_type = 'SPOT' LIMIT 5`).
- If SPOT symbols not yet in PG: this is blocked until PG coverage is extended. Document the dependency.
- If SPOT symbols ARE in PG: use `discover_symbols_from_pg()` with `market_type="SPOT"` filter or equivalent.
- The `UNIVERSE_BLACKLIST` filter should be preserved — map it to a post-discovery exclusion list.

**Fix design (implement only after confirming PG SPOT coverage):**
```python
# AFTER:
_pg_raw = discover_symbols_from_pg()  # or with SPOT filter
universe = [s for s in _pg_raw if s not in UNIVERSE_BLACKLIST]
```

**Pre-implementation check:** Run `discover_symbols_from_pg()` in a REPL against the live PG and confirm SPOT symbols are returned. If only Futures symbols are returned, this fix is blocked.

---

#### [ ] B2-03 — N-09 (S11): No per-symbol DCA fill cap

**File:** `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py`

**Root cause:** Entry gate at L716 only checks global `_get_open_count() < self.cfg.max_open_trades`. No per-symbol cap. In a fast trending market, same symbol can fill 15 times (the global max) while blocking all others.

**Fix design:**
```python
# Add to __init__ or on_start:
self._symbol_fill_count: dict[str, int] = {}

# Add config field (or use existing):
# max_fills_per_symbol: int = 3  (add to config class)

# At entry gate (after L716 global check):
if self._symbol_fill_count.get(sym, 0) >= self.cfg.max_fills_per_symbol:
    return

# Increment on successful order submission:
self._symbol_fill_count[sym] = self._symbol_fill_count.get(sym, 0) + 1

# Reset on position close (in exit handler):
self._symbol_fill_count.pop(sym, None)
```

**Pre-implementation:** Read the existing position-tracking and order-submission code paths to identify correct insertion points for increment and reset. Confirm config field naming convention matches S11's config class.

---

#### [ ] B2-04 — A-04 (S1/S6/S11): Standard gate fields missing from YAML configs

**Root cause:** Old-tier strategies (S1, S6, S11) have zero standard gate fields in their YAML configs. NUI cannot toggle gate behaviour without a YAML edit + container restart.

**Files:**
- `S1/S1_VisionDonchian_Binance/s1_vd_nt_config.yaml`
- `S6/S6_AdaptiveTrend_V11_HO_Binance/at_v11_ho_nt_config.yaml`
- `S11/S11_ns4dca_Binance/ns4dca_ctl_nt_config.yaml`

**Safe fix:** Add the standard gate section with all-`false` defaults. These strategies do not use SLGateMixin, so the fields are informational/preparatory (for Phase R4 retrofit). No behavioural change.

```yaml
# Add to each config under a new "# GATE STACK (all false until SLGateMixin retrofit)" comment:
g1_enabled: false
g2_enabled: false
g9_enabled: false
g9_liq_enabled: false
rc1_enabled: false
g7_volume_sort: false
reg_v11_enabled: false
s13_enabled: false
s14_enabled: false
vscore_enabled: false
gamma_enabled: false
g2_ho_enabled: false
gvwap_macro_enabled: false
gvwap_dev_enabled: false
gvwap_width_enabled: false
daily_kill_threshold: 0.08
```

Also add gvwap fields to S2/S3/S8 configs (`s2_zvwap_nt_config.yaml`, `s3_machete_v8b_nt_config.yaml`, `s8_elliotv5ho_5m_nt_config.yaml`):
```yaml
gvwap_macro_enabled: false
gvwap_dev_enabled: false
gvwap_width_enabled: false
```

---

### BATCH 3 — MEDIUM: Apply When Convenient

---

#### [ ] B3-01 — N-11 (S8): qty=0 creates `_positions` tracking desync

**File:** `S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py`

**Root cause:** In `_open_position()`, `_positions[canon]` may be updated BEFORE `make_qty()` is called. If `make_qty()` raises ValueError (qty rounds to zero for integer-lot instruments) the function returns silently at L546 without cleaning up the dict. Subsequent bars see the symbol as "open" but no order was ever submitted.

**Exact sequence (read L531-553 before editing):**
- Locate where `self._positions[canon] = ...` is set vs where `instrument.make_qty(qty_raw)` is called
- Ensure `make_qty()` succeeds BEFORE writing to `_positions`

**Fix pattern:**
```python
try:
    qty = instrument.make_qty(qty_raw)
except ValueError:
    log.warning("[SL-04] %s qty rounds to zero — skipping entry (qty_raw=%.6f)", sym, qty_raw)
    return

# Only update tracking dict AFTER confirmed valid qty:
self._positions[canon] = OpenPosition(...)
self.submit_order(order)
```

---

#### [ ] B3-02 — N-12 (S2/S8): Daily kill equity snapshot split across bar

**Files:**
- `S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py` — L393 (reset), L485 (block check)
- `S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py` — L295 (reset), L388 (block check)

**Root cause:** `get_strategy_equity(self)` called twice per bar — once for `_daily_pnl_kill_check_reset()` and once for `_daily_pnl_kill_blocks_entry()`. If a fill arrives between the two calls, measurements are inconsistent.

**Fix:** Capture equity once at the top of `on_bar()`:
```python
def on_bar(self, bar: Bar) -> None:
    _equity_snap = get_strategy_equity(self)
    ...
    self._daily_pnl_kill_check_reset(current_equity=_equity_snap)
    ...
    if self._daily_pnl_kill_blocks_entry(current_equity=_equity_snap):
        return
```

---

#### [X] B3-03 — N-10 (S3): `_sl_gates_init()` called after preload — **AUDIT-INCORRECT (2026-05-20)**

**File:** `S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py`

**Audit's claim (REFUTED):** "BTC bars fed during preload via `_sl_on_btc_bar()` populate gate state before the gate is initialised."

**Source verification (`MacheteV8b_NT.py:1184-1247` + `sl_gate_mixin.py:64-160`):**

- `_preload_from_db()` at L1200-1207 reads `BTC` 1h `close` only and does `self._btc_1h.append(float(cl))`. It does **NOT** call `_sl_on_btc_bar()`.
- `_sl_on_btc_bar()` is invoked only on the live path (`MacheteV8b_NT.py:447`) once `on_start()` has returned and the data engine starts delivering bars.
- Therefore `_sl_reg_prev_close` is still `None` when `_sl_gates_init()` runs, and the F15.2 late-call guard at `sl_gate_mixin.py:79-85` does not fire.

**Why the proposed fix would break things:** `_sl_gates_init()` at `sl_gate_mixin.py:129-133` seeds `_sl_reg_sma_sum` from existing `_btc_1h` closes. Moving init BEFORE preload would run that seed against an empty deque, leaving `_sl_reg_sma_sum = 0` until enough live bars accumulate.

**Current order is correct** and matches demo canonical (`DemoStrategy_NT.py:390/394` and the on_start contract at L37-38: "step 11 — `_sl_gates_init()` always last").

**Real gap (separate task, see PART 10):** REG-V11 ATR/TR rolling state IS cold at startup because preload only fetches BTC `close`, never `high`/`low`. Fixing that is unrelated to init order — see N-10b filed in PART 11.

---

#### [X] B3-04 — N-13 — **AUDIT-INCORRECT framing; real bug found + fixed (2026-05-20)**

**Audit's claim (REFUTED):** "NT cache lag → duplicate submit on same symbol; drop NT cache check, trust `_positions` only."

**Source verification (independent Explore-agent pass):**

- Audit-cited lines L748 and L1056 in S3 don't host BUG-3 code — they're `st.prev_ao = ao` and `on_mark_price`. Real BUG-3 sites are L760+L1068.
- Audit-cited file `shared/order_lifecycle_mixin.py` is 160 lines of pure event logging plumbing — no state tracking. Wrong file.
- Race scenario doesn't manifest because `self._positions[canon] = price` at `MacheteV8b_NT.py:1099` is set IMMEDIATELY after `submit_order` and serves as an in-process lock. L763 `cache.positions_open` is a legitimate HEDGE-mode safety, not a race-fix. Dropping it would WORSEN the safety profile.

**Real bug (different from audit's claim):**

- Entry submitted → L1099 sets `_positions[canon] = price` (optimistic in-process lock).
- Order rejected by exchange (MIN_NOTIONAL, MARGIN_INSUFFICIENT, etc.).
- `on_order_rejected` → `fill_handlers.handle_rejection` → `clear_pending_order` clears `_pending_entry_ctx` ONLY. `_positions[canon]` stuck.
- Subsequent bars hit `if canon not in self._positions:` at L759 → False → entry blocked. Recovery only via operator force-exit, phantom hard-stop at -stoploss% drift, or process restart.

**Scope (verified):** S2 (L777), S3 (L1099), S8 (L561), demo template (L278). S7 uses a similar `_open_positions` dict pattern (verify separately). S11 already solves this via separate `_pending_entries` (coid → sym, cleared on rejection) + `_open_positions` (written only at fill) — RR-W1-001-style.

**Fix shipped:** new `_cleanup_rejected_entry_position` helper in `shared/fill_handlers.py` peeks at `_pending_entry_ctx[coid]`, extracts `canon` from metadata, pops `_positions[canon]`. Called from both `handle_rejection` and `handle_cancel_or_expire`. Fully defensive (no-op on strategies without `_positions`, no-op on exit rejections, no-op on metadata without `canon`).

**NT-V3 reconcile interaction (verified orthogonal):** NT-V3 reconciliation operates on NT cache (Position objects) and PG. `_positions` is strategy-process-local and never touched by reconciliation layers. `PositionMetadataMixin.reconcile_metadata_with_cache` (`position_metadata_mixin.py:343`) reads NT cache and writes metadata overlay — does not touch `_positions`.

**Long-term direction (filed as N-13b in PART 11):** `position_metadata_mixin.py:1-16` (RR-W1-001) documents the architectural plan to eliminate strategy shadow dicts in favour of NT-cache reads (`self.portfolio.is_flat()` / `self.cache.positions_open()`). Once SL strategies migrate, this helper becomes a permanent no-op.

**Tests:** 5 new cases in `shared/tests/test_fill_handlers.py` — entry-rejection clear, exit-rejection preserve, cancel/expire clear, no-`_positions` defensive, no-`canon` defensive. All 29 tests pass.

**Commit:** Nautilus_Strategies `60aac0d`.

---

#### [X] B3-05 — N-14 (S11): NUI log says "NT Spot" — **AUDIT-INCORRECT framing, real cleanup applied (2026-05-20)**

**File:** `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py:557` (audit said `:519` — wrong line)

**Audit's claim (REFUTED):** "S11 is a Futures strategy, the 'NT Spot' label is wrong."

**Source verification:**

- `ns4dca_ctl_nt_config.yaml:5` docstring: "Long-only spot DCA, 5m bars"
- `ns4dca_ctl_nt_config.yaml:12`: `account: spot`
- `ns4dca_ctl_nt_config.yaml:103`: "Binance spot" fee config
- `ns4dca_ctl_nt_config.yaml:280-281`: comment explicitly contrasts S11 vs Futures
- `ns4dca_ctl_nt_config.yaml:335`: `display_name: "ns4dca CTL (NT Spot)"`

S11 IS spot. The live NUI label "(NT Spot)" is correct.

**Real defect (fixed):** `_nui_log` at L557 was hardcoding the label string instead of reading `self._cfg.nui_display_name`. Live behavior was correct by coincidence (hardcoded string happened to match YAML override). Fixed to derive from cfg:

```python
# BEFORE
self._nui_log("INFO", f"Strategy: ns4dca CTL (NT Spot) v{self._cfg.nui_version}")
# AFTER
self._nui_log("INFO", f"Strategy: {self._cfg.nui_display_name} v{self._cfg.nui_version}")
```

**Out of scope (left alone):** Python config default at L243 still says "(NT Futures)" — wrong default for the current deployment but harmless because YAML overrides it. Filename `Newstrategy4dcaCTL_NT_Futures.py` is legacy; renaming would risk fleet bind-mount breakage. Both deferred to a future cleanup pass.

---

#### [X] B3-06 — N-06 — **AUDIT-INCORRECT framing; VSCORE non-functional fleet-wide (2026-05-20)**

**Independent Explore agent verification this session (read-only):** VSCORE is **broken across the entire fleet**, not just S2. The audit's framing ("S2 doesn't populate `st.closes`") missed the real defect — the mixin's symbol-state-dict lookup is incompatible with every strategy's actual data layout.

**Source verification:**

- `sl_gate_mixin.py:578` — `sym_states = getattr(self, "_sym", None) or getattr(self, "_s", None)` — only two names accepted.
- `sl_gate_mixin.py:579-580` — if both miss → `return 1.0` (neutral, no scaling).
- `sl_gate_mixin.py:567-573` — `_sl_observe_close` is an empty stub.
- `sl_gate_mixin.py:586` — only after dict-lookup succeeds does it do `getattr(st, "closes", None)`.

**Strategy-state map (verified by agent):**

| Strategy | Dict name | `.closes` exposed? | Passes contract? |
| --- | --- | --- | --- |
| S2 | `self._st` | No (uses `close_buf`) | No (dict-name miss) |
| S3 | `self._s15`, `self._s1h` | Yes on `_S1h` (`MacheteV8b_NT.py:258`) | No (dict-name miss — `_s1h` ≠ `_sym`/`_s`) |
| S7 | `self._close_buffers[sym]` (parallel dicts) | No per-symbol state object | No |
| S8 | `self._st` | No closes buffer at all | No |
| demo | `self._st` | No closes buffer | No |

**Other strategy_league strategies (also checked by agent):** `VigorTrendStrategy_NT`, `PowerMACD_NT`, `RollingWeekdaySharpe_NT` do use `self._sym` (the contract name) but their state classes lack `.closes` (PowerMACD uses `closes_stk`). Still fail the contract.

**Live impact: zero.** `vscore_enabled: false` in every live config (S2/S3/S7/S8 all confirmed). VSCORE returns `1.0` regardless — both for non-compliant strategies AND for compliant ones if they existed.

**Historical artifact:** the agent found 9 call sites for `_sl_observe_close` across the fleet (every strategy calls it in both `on_bar` and `_preload_from_db`). Someone scaffolded the wiring, but the mixin function was stubbed out and never re-implemented. This is the cleanest fix path — see N-06b in PART 11.

---

#### [X] B3-07 — N-16 — **AUDIT-INCORRECT framing; defer indefinitely (2026-05-20)**

**Files:**

- `S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py` (actual 2844 lines)
- `S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py` (actual 2615 lines)

**Audit's claim (REFUTED):** "95% code duplication; verbatim long-entry copy + bear leg added. Easy refactor: V1.2 inherits V1C, add `_process_bar_short`."

**Source verification (independent Explore-agent line-level map):**

- **Duplication is ~40-50% shared, NOT 95%.** Only 3 methods are byte-identical (`_read_first`, `_pop_pending_order_symbol`, `_resolve_operator_exit_price` — all utility helpers). Core signal logic has drifted substantially.
- **V1C and V1.2 are not parent-child code; they have diverged in signature, structure, and semantics.** Examples:
    - V1C `_enter_position` → V1.2 `_enter_long` + `_enter_short` (split, with direction-explicit `PendingEntryContext`)
    - V1C `_compute_donchian` returns `(high, mid)` → V1.2 `_compute_donchian_full` returns `(high, mid, low)`
    - V1C `_is_funding_crowded` blocks on HIGH funding → V1.2 adds `_is_funding_crowded_short` blocking on LOW funding (OPPOSITE logic, not a parameter sweep)
    - V1C regime branch: `if not bull: force_exit ALL` → V1.2 regime branch: `if bull: ...else: ...` (semantic bifurcation, cannot be expressed as a config flag)
- **Dataclass drift:** `OpenPosition` gained `direction` + `trough_price`; `PendingEntryContext` gained `direction`; `_S1EntryMetadata` → `_V12EntryMetadata` with serialization.
- **Config drift:** V1.2 added ~15 short-specific fields (`short_donchian_n`, `short_stoploss`, `short_atr_mult`, `short_pair_sma_*`, `btc_momentum_*`, `short_max_hold_*`, etc.) that have no V1C equivalent.

**Refactor feasibility (agent verdict):** **HARD**, not MODERATE. Would require:

- Strategy-factory pattern (single class with `direction_mode` config), NOT base-class inheritance
- ~2-3 weeks for safe rollout (parallel containers, gradual traffic split, backtest parity for both directions)
- High coordination cost; clear ownership-per-container is the cheaper maintenance path

**Operational note:** V1C runs as live container `s1-vd`; V1.2 runs as live container `s1-vd-v12-bidir`. They are intentionally parallel with distinct live universes and capital allocations. A tight-coupling refactor would alter the independence the deployment model relies on.

**Disposition:** Keep parallel. Refactor effort is not justified by the actual drift cost. Document divergence via the existing line-level map (above). Revisit only if one file drops below 30% maintenance burden (i.e., becomes a stale/buggy fork). No code change today; no Phase 2 task filed — refactor is parked unless triggered by an explicit divergence incident.

---

### BATCH 4 — STRUCTURAL / WF-GATED (Phase R2/R3/R4)

These require walk-forward revalidation or major architectural work. Do not apply to live containers without full WF sign-off.

---

#### [ ] B4-01 — A-01 (S8): Rebuild from correct 30m source

**Current state:** S8 correctly implements the 5m EWO dip-buy strategy. The validated alpha is the 30m variant with dynamic `low_offset_dyn`, 1H trend filter, 12h time-based exit, and full ROI table — all absent from S8.

**Required source:** `ElliotV5HO-spot-30m_Neel.py` (locate in strategy_league or Neel's dev repo)

**Fix path:**
1. Tag current container as `s8-interim-5m`
2. Port `ElliotV5HO-spot-30m_Neel.py` to NT (full port, not a patch)
3. Run full walk-forward revalidation on the 30m variant
4. Only swap live container after WF sign-off

---

#### [ ] B4-02 — A-02: Consolidate G1/G9/RC1 into `sl_gate_mixin.py`

**Current state:** G1 has 5 different implementations; G9 has 4; RC1 calendar constant differs between S2/S8 (30d) and S3 (30.44d). Canonical constant is `30.4375 * 86400 * 1e9` (Gregorian mean month).

**Fix path (Phase R2):**
1. Add `_sl_g1_ok(sym)`, `_sl_g9_ok(sym, close, timeframe)`, `_sl_rc1_ok(sym, dsn)` to `sl_gate_mixin.py`
2. Per-strategy G1/G9/RC1 methods become thin wrappers calling the mixin methods
3. Add `_DAYS_PER_MONTH_NS = int(30.4375 * 86400 * 1_000_000_000)` constant to `shared/universe_discovery.py`
4. Replace all inline constants with the import

---

#### [ ] B4-03 — A-03: Retrofit S1/S6/S11 to 5-mixin tier

**Current MRO:**
```python
class XxxStrategy(OrderLifecycleMixin, PositionMetadataMixin, Strategy)
```

**Target MRO:**
```python
class XxxStrategy(OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy)
```

**Risks:**
- S1 has inline G1 that force-exits ALL positions — SLGateMixin G1 only exits longs. Audit carefully to avoid double-gating or behaviour change.
- S6 has monthly carry regime gate — incompatible with SLGateMixin's BTC SMA-based G1. Must remain as a separate gate on top of mixin stack.
- S11 G1 is entry-block only (no force-exit) — this intent must be preserved.

**Requires WF revalidation for each strategy after retrofit.**

---

#### [ ] B4-04 — A-06: Create `PreloadMixin` in `shared/preload_mixin.py`

S2 and S8 `_preload_from_db()` methods are byte-for-byte identical (only log tag differs). S3/S7 have close variants.

**Fix path (Phase R2):** Move shared preload logic to `PreloadMixin`. Strategy overrides `_preload_timeframes()` returning `["5m"]` or `["15m", "1h"]`. `_load_first_bar_ts()` moves to the mixin too.

---

#### [ ] B4-05 — A-06b: Move `_fetch_bnb_burn_status` to `shared/boot_checks.py`

5 copies in S1/S2/S3/S8/S6. S8 has a dead `_run_pg6_bootstrap()` wrapper calling it from nowhere.

---

## PART 3 — COMPLETE FINDING REGISTRY

All 36 findings from 4 passes, with final verified status.

| ID | Severity | Status | Strategy | File:Line | Summary |
|----|----------|--------|----------|-----------|---------|
| D-01 | 🔴 CRITICAL | ✅ FIXED | S2/S3/S8 | `*_NT.py`:201/127/136 | `g2_thresholds: field(default_factory=dict)` stores msgspec descriptor — fixed to `{}` |
| D-02 | 🔴 CRITICAL | ✅ FIXED | S2/S3/S7/S8 | `on_bar()` + entry path | `_daily_pnl_kill_check_reset()` + `_daily_pnl_kill_blocks_entry()` never called — fleet-wide kill switch was dead |
| A-01 | 🔴 CRITICAL | ⚠️ B4-01 | S8 | `ElliotV5HO_5m_NT.py:3` | Deployed from 5m source; validated alpha is 30m variant with dynamic offset, 1H trend filter, time-based exit |
| A-02 | 🔴 CRITICAL | ⚠️ B4-02 | Fleet | multiple | G1 has 5 implementations; G9 has 4; RC1 calendar constant diverges |
| A-03 | 🔴 CRITICAL | ⚠️ B4-03 | S1/S6/S11 | class def | Missing SLGateMixin + DailyPnLKillMixin — no REG-V11, VSCORE, S13/S14, daily kill |
| N-01 | 🔴 CRITICAL | ⚠️ B1-02 | S3 | `MacheteV8b_NT.py:732` | `st.prev_ao` never updated in live `_process_15m()` — `awesome_macd` signal permanently blocked. Fix after L736, not L579 |
| N-02 | 🔴 CRITICAL | ⚠️ B1-03 | S7 | `VisionDonchianChand_NT.py:1482` | `_flush_signal_queue()` bypasses daily kill + `_sl_entry_blocked()` + G9 volume — 3 gates absent |
| N-03 | 🔴 CRITICAL | ⚠️ B1-01 | S6 | `AdaptiveTrendV11_NT.py:3295` | `{symbol}` NameError crashes live exit when qty-rounding fails; no try/except. Fix: `{sym}` |
| N-04 | 🟠 HIGH | ⚠️ B1-01 | S6 | `AdaptiveTrendV11_NT.py:3288` | `entry_price` undefined — silently caught by bare except, `ref_price` always 0.0. Fix together with N-03 |
| ~~N-05~~ | ~~🔴 CRITICAL~~ | ✅ REFUTED | S1-V1.2 | `VisionDonchianV1_2_NT.py:1057` | `_bear_day_count` IS incremented; shorts unlock correctly after `bear_persist_days` consecutive bear days |
| A-04 | 🟠 HIGH | ⚠️ B2-04 | S1/S6/S11 | YAML configs | Standard gate fields absent — NUI cannot toggle without YAML edit + restart |
| A-05 | 🟠 HIGH | ⚠️ B4-02 | S2/S3/S8 | multiple | RC1 constant diverges: 30d (S2/S8) vs 30.44d (S3); canonical is 30.4375d |
| A-06 | 🟠 HIGH | ⚠️ B4-04 | Fleet | multiple | `_preload_from_db()` byte-for-byte duplicated in S2/S8; S3/S7 variants also duplicated |
| A-07 | 🟠 HIGH | ⚠️ B2-04 | Fleet | multiple | Health file paths hardcoded as module constants; not config-driven |
| N-07 | 🟠 HIGH | ⚠️ B2-01 | S2/S3/S8 | `*_NT.py`:361/362/255 | `filter_by_rc1("", ...)` empty DSN fail-open — RC1 silently skipped when `rc1_enabled: true` |
| N-08 | 🟠 HIGH | ⚠️ B2-02 | S11 | `Newstrategy4dcaCTL_NT_Futures.py:534` | Universe hardcoded from `core/config.py` — PG catalogue updates ignored |
| N-09 | 🟠 HIGH | ⚠️ B2-03 | S11 | `Newstrategy4dcaCTL_NT_Futures.py:716` | No per-symbol DCA fill cap — single symbol can exhaust `max_open_trades` |
| A-08 | 🟡 MEDIUM | ⚠️ B2-04 | S2/S3/S8 | YAML configs | G-VWAP gate fields missing — NUI cannot toggle gvwap gates |
| A-09 | 🟡 MEDIUM | ⚠️ B4-05 | Fleet | `_template/` | `MyStrategy_NT.py` template uses 2-mixin chain — new strategies built from it are old-tier |
| A-10 | 🟡 MEDIUM | ⚠️ B4-05 | Fleet | multiple | `_fetch_bnb_burn_status()` duplicated in 5 strategies |
| A-11 | 🟡 MEDIUM | ⚠️ B4-02 | Fleet | YAML configs | NT config section diverges: S1 has `save_state`, `load_state`, `time_bars_interval_type` absent from others |
| A-12 | 🟡 MEDIUM | ⚠️ B4-02 | Fleet | multiple | G7 signal queue duplicated per strategy — should be in shared module |
| A-13 | 🟡 MEDIUM | structural | S8 | `s8_elliotv5ho_5m_nt_config.yaml` | `symbol_map` only in S8 YAML; others use inline `_FM` dict |
| D-04 | 🟡 MEDIUM | ⚠️ document | S11 | `Newstrategy4dcaCTL_NT_Futures.py:864` | S11 G1 is entry-block only (no force-exit) — undocumented; may be intentional for spot DCA |
| N-06 | 🟡 MEDIUM | ⚠️ B3-06 | S2 | `sl_gate_mixin.py:567` | `_sl_observe_close()` is a no-op stub — VSCORE reads `st.closes` from strategy directly; verify `st.closes` populated in `_process_5m()` |
| N-10 | 🟡 MEDIUM | ⚠️ B3-03 | S3 | `MacheteV8b_NT.py:402` | `_sl_gates_init()` called after preload — BTC state underseeded for first REG-V11 calc |
| N-11 | 🟡 MEDIUM | ⚠️ B3-01 | S8 | `ElliotV5HO_5m_NT.py:543` | qty=0 silent return before `_positions[canon]` update — tracking desync |
| N-12 | 🟡 MEDIUM | ⚠️ B3-02 | S2/S8 | L393+L485 / L295+L388 | `get_strategy_equity()` called twice per bar — violates single-snapshot mixin contract |
| N-13 | 🟡 MEDIUM | ⚠️ B3-04 | S3 | `MacheteV8b_NT.py:748,1056` | BUG-3 pattern: NT cache and `_positions` dict not atomically consistent — race under cache lag |
| N-14 | 🟡 MEDIUM | ⚠️ B3-05 | S11 | `Newstrategy4dcaCTL_NT_Futures.py:519` | NUI log hardcodes "NT Spot" for Futures strategy |
| ~~N-15~~ | ~~🟡 MEDIUM~~ | ✅ REFUTED | S6 | `AdaptiveTrendV11_NT.py:2139` | `sym == "BTC"` guard is intentional — `_calibrate()` requires BTC bar data at L1256 |
| N-16 | 🟡 MEDIUM | ⚠️ B3-07 | S1-V1.2 | `VisionDonchianV1_2_NT.py` | 95% code duplication with V1C — bug fixes to V1C must be manually ported |
| A-14 | 🟢 LOW | structural | S6 | class def | S6 on separate architectural track (carry/ATR gate, no BTC SMA) — no fix required |
| A-15 | 🟢 LOW | structural | Fleet | configs | Config field count 11–47, no standard section structure |
| D-03 | 🟢 INFO | ✅ FIXED | demo | `DemoStrategy_NT.py:293` | Redundant `_pending_entry_ctx` double-init removed |
| N-17 | 🟢 LOW | structural | S2/S3/S8 | `on_start()` | MRO init methods called directly, not via `super()` — fragile if mixins gain `on_start()` |

---

## PART 4 — ARCHITECTURAL REFERENCE

### Fleet Tier Map

| Tier | Strategies | MRO | Gate coverage |
|------|-----------|-----|---------------|
| **New tier** | S2, S3, S7, S8 | `OrderLifecycleMixin → PositionMetadataMixin → SLGateMixin → DailyPnLKillMixin → Strategy` | G1/G2/G7/G9/RC1/REG-V11/S13/S14/VSCORE/G-VWAP/daily kill |
| **Old tier** | S1, S6, S11 | `OrderLifecycleMixin → PositionMetadataMixin → Strategy` | Manual gate implementations only |

### `on_start()` Canonical Sequence (11 steps)

```
1.  super().on_start()
2.  _init_order_lifecycle()
3.  _init_metadata_mixin()
4.  _daily_pnl_kill_reset_baseline()
5.  assert_bnb_burn() + init_nui_and_pg() + register_force_exit()
6.  BTC buffers allocated in __init__
7.  Universe discovery (PG dynamic or explicit list)
8.  Per-symbol subscriptions
9.  BTC 1h subscription (REQUIRED even if G1 disabled)
10. Preload
11. _sl_gates_init()  ← ALWAYS LAST
```

### `on_bar()` Canonical Sequence

```
write_health → F-A14 anchor → equity snapshot → daily kill reset →
G7 flush → route BTC/symbol bars →
_process_bar: update_indicators → sl_observe_close → warmup guard →
stop check → exit signal → G1 → G9 → daily_kill block →
SLGateMixin extended → RC1 → capacity → entry signal →
size with _sl_size_mult → submit
```

### Key Shared Module Contracts

| Method | File:Line | Signature | Notes |
|--------|-----------|-----------|-------|
| `_sl_on_btc_bar` | `sl_gate_mixin.py:257` | `(self, high: float, low: float)` | Exactly 2 positional args — do NOT pass volume or ts_event |
| `_sl_observe_close` | `sl_gate_mixin.py:567` | `(self, canon: str, close: float)` | **NO-OP STUB** — empty body; VSCORE reads `st.closes` from strategy state directly |
| `_sl_entry_blocked` | `sl_gate_mixin.py:309` | `(self, canon: str) -> tuple[bool, str]` | Returns (blocked, reason) |
| `_sl_size_mult` | `sl_gate_mixin.py` | `(self, canon: str) -> float` | REG-V11 + VSCORE size scaler |
| `_sl_gates_init` | `sl_gate_mixin.py:67` | `(self)` | Must be last call in `on_start()` |
| `filter_by_rc1` | `universe_discovery.py:112` | `(dsn, symbols, min_history_months)` | Does NOT auto-resolve DSN; fail-open on empty DSN |
| `discover_symbols_from_pg` | `universe_discovery.py:68` | `(dsn="", ...)` | DOES auto-resolve DSN via `read_pg_dsn()` |
| `read_pg_dsn` | `universe_discovery.py:31` | `() -> str` | Docker secret → env file → env var → `""` |

---

## PART 5 — HANDOVER PROMPT

```
=== NAUTILUS STRATEGY FLEET — FIX IMPLEMENTATION HANDOVER ===
Date: 2026-05-19
State: Audit complete (4 passes). Fixes DESIGNED but NOT YET APPLIED to any code.
Document: strategies/FLEET_FIX_PLAN_2026_05_19.md (this file — read it first)
Source of truth: /home/neelesh/Nautilus_Strategies/strategies/

PRE-CONDITIONS (verify before starting):
  - Run: git -C /home/neelesh/Nautilus_Strategies status → confirm clean working tree
  - Run: docker ps | grep -E "s3-machete|s6-at|s7-vision" → note which containers are live
  - All strategy files were reverted to their original un-fixed state at end of audit session.
    Do NOT assume any fix has been applied — verify each before editing.

REPO RULES:
  1. Edit in /home/neelesh/Nautilus_Strategies/strategies/ (source of truth)
  2. One git commit per fix batch item (e.g., "fix(s6): N-03 N-04 _submit_exit crash+silent corruption")
  3. python3 -m py_compile <file> before every commit
  4. No code edits without explicit user approval per fix item
  5. Read the file at the relevant lines BEFORE writing any edit

APPROVED BATCH SEQUENCE (in order — do not skip):

BATCH 1 — CRITICAL (approved to design, not yet to implement):
  B1-01: N-03 + N-04 — S6 AdaptiveTrendV11_NT.py — _submit_exit crash + silent ref_price=0
         File: S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py
         Lines: L3234 (meta retrieval), L3287-3298 (the broken block)
         Fix: Remove try/except L3287-3291, derive ref_price from meta.entry_price, {symbol} → {sym} at L3295
         MUST: get user approval before editing

  B1-02: N-01 — S3 MacheteV8b_NT.py — st.prev_ao never updated in _process_15m()
         File: S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py
         Lines: L732 (_sig_awesome_macd call), L736 (entry_signal =)
         Fix: Add `if ao is not None: st.prev_ao = ao` AFTER L736 (NOT at L579 — wrong placement kills signal)
         MUST: get user approval before editing

  B1-03: N-02 — S7 VisionDonchianChand_NT.py — _flush_signal_queue missing 3 gate checks
         File: S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py
         Lines: L1471-1503 (_flush_signal_queue), L1482 (loop start)
         Fix: Insert daily kill check, direction-aware G9 check, _sl_entry_blocked check inside loop before _enter_long/_enter_short
         MUST: get user approval before editing

BATCH 2 — HIGH (approved to design, not yet to implement):
  B2-01: N-07 — S2/S3/S8 — filter_by_rc1 empty DSN
         Files: ZvwapStrategy_NT.py:361, MacheteV8b_NT.py:362, ElliotV5HO_5m_NT.py:255
         Fix: add read_pg_dsn to import, change filter_by_rc1("", ...) → filter_by_rc1(read_pg_dsn(), ...)

  B2-02: N-08 — S11 — hardcoded universe (BLOCKED pending PG SPOT coverage check)
  B2-03: N-09 — S11 — no per-symbol DCA fill cap (design review needed)
  B2-04: A-04 — S1/S6/S11 YAML gate fields (safe config-only change)

BATCH 3 — MEDIUM:
  B3-01: N-11 S8 qty tracking desync
  B3-02: N-12 S2/S8 equity snapshot timing
  B3-03: N-10 S3 _sl_gates_init order
  B3-04: N-13 S3 BUG-3 race (complex — review S3/STRATEGY.md first)
  B3-05: N-14 S11 NUI label (1-line, trivial)
  B3-06: N-06 S2 st.closes verification (investigate before fixing)
  B3-07: N-16 S1 V1.2/V1C duplication (phase R2)

BATCH 4 — WF-GATED (do not apply to live without WF sign-off):
  B4-01: A-01 S8 rebuild from 30m source
  B4-02: A-02 G1/G9/RC1 consolidation into SLGateMixin
  B4-03: A-03 S1/S6/S11 mixin retrofit
  B4-04: A-06 PreloadMixin
  B4-05: A-10 boot_checks.py

REFUTED (confirmed correct — do not touch):
  N-05: S1-V1.2 _bear_day_count IS incremented at L1057; shorts DO unlock after bear_persist_days days
  N-15: S6 sym=="BTC" guard at L2139 IS intentional; _calibrate() requires BTC bar data at L1256

KEY FACTS TO REMEMBER:
  - _sl_on_btc_bar(high, low) — exactly 2 args, no volume, no ts_event
  - _sl_observe_close() — NO-OP STUB, calling it does nothing (empty body)
  - filter_by_rc1() — does NOT auto-resolve DSN (use read_pg_dsn())
  - discover_symbols_from_pg() — DOES auto-resolve DSN
  - N-01 fix placement: AFTER L736 (entry_signal =), NOT at L579 (AO computation)
  - N-04 is silent (swallowed by except); N-03 is the crash; fix both together
```

---

*This document was generated 2026-05-19 after 4-pass adversarial audit of all 8 live Nautilus strategies. All code evidence has been independently verified against source. No fixes have been applied to strategy code since the session reverted two premature edits. The codebase is in original pre-fix state.*

---

## PART 6 — PASS 5 VERIFICATION AUDIT (2026-05-19, current session)

**Scope:** Cross-verify all 8 commits from S2644 session were applied correctly and match planned intent. Identify new issues. Verify NT-V3 end-to-end integration.  
**Method:** 4 parallel adversarial audit agents (B1 fixes, B2 fixes, NT-V3 integration, backtest intent + new discovery).  
**Result:** All 6 batch fixes verified PASS. 4 new findings (N-18 through N-21).

---

### Pass 5 — Fix Verification Status

| Batch Item | Commit | Verification Result | Notes |
|------------|--------|---------------------|-------|
| B1-01 (S6 `_submit_exit`) | `5e63b69` | ✅ VERIFIED PASS | `ref_price` fix correct; `{sym}` applied; `meta.entry_price` confirmed on `_S6EntryMetadata` (L3369); meta validated before fix site (L3260 early return); syntax clean |
| B1-02 (S3 `st.prev_ao`) | `6f06f7b` | ✅ VERIFIED PASS | Placement at L742-744, **AFTER** `entry_signal =` at L740; preload path (`_apply_15m_bar:1314`) unchanged; `if ao is not None:` guard present; syntax clean |
| B1-03 (S7 `_flush_signal_queue`) | `bd02ef8` | ✅ VERIFIED PASS | All 3 gates present in loop (daily kill L1497, G9 volume L1500/L1522, `_sl_entry_blocked` L1503/L1525); signatures matched; no other queue-bypass entry paths found; syntax clean |
| B2-01 (RC1 DSN S2/S3/S8) | `43d4cd9` | ✅ VERIFIED PASS | `read_pg_dsn()` imported and called in all 3; `filter_by_rc1` signature confirmed accepting DSN; `read_pg_dsn()` exists at `universe_discovery.py:31`; fail-safe: min_history_months=0 in all 3 exits early |
| B2-03 (S11 pending-entry race) | `2c75017` | ✅ VERIFIED PASS (PARTIAL — see N-18) | `sym not in self._pending_entries.values()` guard added; lifecycle (add L1033 / pop-fill L1294 / pop-cancel L1402 / pop-reject L1412) correct. **BUT**: per-symbol fill cap (max_fills_per_symbol) NOT implemented — see N-18 |
| B2-04 (16-gate schema) | `b0ac28b` | ✅ VERIFIED PASS | All 10 config classes have 16 fields; all 10 YAML files match; msgspec confirmed to silently ignore extra YAML fields (safe); S1/S6/S11 toggles are no-ops (correct by design) |

---

### Pass 5 — NT-V3 Integration Verification

| Check | Result | Notes |
|-------|--------|-------|
| Docker container→config path mapping (all 8) | ✅ PASS | All 8 containers in `NT-V3/strategies.d/` correctly reference YAML files under `$STRATEGIES_DIR` |
| Strategy file mount (`STRATEGIES_DIR`) | ✅ PASS | `/home/neelesh/Nautilus_Strategies/strategies` bound correctly in `.env` |
| Redis MsgBus wiring (all 8 containers) | ✅ PASS | `REDIS_HOST=nt-v3-redis`, `REDIS_PORT=6379` present on all containers |
| YAML → config parsing (msgspec, extra-field handling) | ✅ PASS | `run.py:1264-1265` uses msgspec; extra YAML fields silently ignored — B2-04 additions are safe |
| NUI mode override (`nui_pg_wiring.py:224`) | ✅ PASS | `getattr(cfg, "nui_mode", "live")` fallback present; priority: dry_run flag > cfg.nui_mode > "live" |
| D-01 `g2_thresholds` fix | ✅ PASS | Present in S2:201, S3:127, S8:136. **Note**: field is never read anywhere — see N-20 |
| D-02 daily kill wiring (S2/S3/S7/S8) | ✅ PASS | `_daily_pnl_kill_check_reset()` at on_bar start; `_daily_pnl_kill_blocks_entry()` before entry — all 4 strategies verified |

---

### Pass 5 — Backtest Intent Verification

| Strategy | Fix | Backtest Parity | Assessment |
|----------|-----|-----------------|------------|
| S3 B1-02 | `prev_ao` persistence restored | ✅ RESTORES PARITY | Live was silently missing the `awesome_macd` long signal entirely (only long-side, AO zero-crossing ↑). Fix re-enables trades that backtest included. **Net effect: more entries in S3 live.** |
| S7 B1-03 | Queue flush gated | ⚠️ MINOR DIVERGENCE | `g7_volume_sort` defaults `False` (L163). Queue is disabled by default — **no live impact unless config explicitly sets `g7_volume_sort: true`**. When enabled, 1-bar delay + re-gating is MORE conservative than backtest (backtest fired immediately). |
| S6 B1-01 | `ref_price` from `meta.entry_price or exit_price` | ✅ RESTORES PARITY | Old code: `ref_price=0.0` always failed `min_notional` check → exits silently skipped. Fix enables exits that backtest would have taken. **Net effect: more exits processed in S6 live.** |

---

### Pass 5 — New Findings (N-18 through N-21)

---

#### N-18 — 🟠 HIGH — S11: B2-03 incomplete — per-symbol DCA fill cap not implemented

**Status:** OPEN — `⚠️ B2-03b`

**File:** `S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py`

**Discovery:** The B2-03 plan described TWO fixes for N-09: (1) the pending-entry race guard, and (2) a `max_fills_per_symbol` cap. Commit `2c75017` only implemented (1). Searching the file confirms no `max_fills_per_symbol` field, no per-symbol fill count dict, and no per-symbol cap logic anywhere.

**Risk:** In a strong trending market, the DCA strategy can stack unlimited fills on a single symbol (e.g., 15 fills at `max_open_trades=15`), blocking all other symbols from entering. The portfolio becomes single-symbol concentrated without operator awareness.

**Fix required:** Same as original B2-03 plan design:
```python
# In config class:
max_fills_per_symbol: int = 3

# In __init__ or on_start:
self._symbol_fill_count: dict[str, int] = {}

# In _check_entry (after global cap check):
if self._symbol_fill_count.get(sym, 0) >= self.cfg.max_fills_per_symbol:
    return

# After successful order submission:
self._symbol_fill_count[sym] = self._symbol_fill_count.get(sym, 0) + 1

# In exit handler (position close):
self._symbol_fill_count.pop(sym, None)
```
**Pre-implementation:** Identify the exact order-filled handler and position-close handler in S11. Confirm `max_fills_per_symbol: 3` default is appropriate for the DCA risk profile.

---

#### N-19 — 🟡 MEDIUM — S7: G7 queue live/backtest divergence when `g7_volume_sort: true`

**Status:** OPEN — document only; no code fix needed unless g7_volume_sort is activated

**File:** `S7/S7_VisionDonchianChand_Binance/VisionDonchianChand_NT.py`

**Discovery:** When `g7_volume_sort: true` in config, signals are queued instead of fired immediately. They are flushed at the START of the NEXT bar (L809), re-evaluated through all 3 gates (daily kill, G9 volume, SL extended). This introduces:
1. A mandatory 1-bar execution delay vs backtest (which presumably fired immediately)
2. Signals that passed gates when queued may be blocked at flush time if market conditions changed

**Risk:** If g7_volume_sort is enabled in live config, live performance will diverge from backtest: fewer entries (gate re-check drops some), delayed timing. Strategy performance could be significantly different from validated alpha.

**Action:** Confirm `g7_volume_sort: false` in the live `strategy_config.yaml` before enabling. If enabling: run forward WF test with g7_volume_sort=true explicitly. Document this divergence in the S7 STRATEGY.md.

---

#### N-20 — 🟢 LOW — Fleet: `g2_thresholds` declared but never read in S2/S3/S8

**Status:** OPEN — cosmetic cleanup candidate

**Files:** `S2/S2_ZvwapStrategy_Binance/ZvwapStrategy_NT.py:201`, `S3/S3_MacheteV8b_Binance/MacheteV8b_NT.py:127`, `S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py:136`

**Discovery:** The D-01 fix was correct (prevents msgspec descriptor storage bug). However, `self.cfg.g2_thresholds` is never accessed anywhere in any of the three strategy files. The field is dormant config baggage. No behavioral impact.

**Options:** (a) Remove the field entirely from all 3 classes + YAMLs (clean), or (b) Keep as a placeholder for a future G2 threshold configuration feature. Decide before next refactor pass.

---

#### [X] N-21 — NUI display mode honors STRATEGY_MODE env var — **DONE (2026-05-20)**

**Status:** CLOSED. Commit Nautilus_Strategies `124eeef`.

**File:** `shared/nui_pg_wiring.py:224` (now reads via `_resolve_nui_mode(cfg)`)

**Source verification (independent Explore-agent pass):**

- The compose overlay (`NT-V3/strategies.d/*.yml`) sets `STRATEGY_MODE: ${BINANCE_MODE:-demo}` inside every strategy container. `STRATEGY_MODE` is the container-canonical name; `BINANCE_MODE` lives on the host only.
- The previous code's `getattr(cfg, "nui_mode", "live")` fallback was effectively dead: `run.py:665` does `strategy_config_dict["nui_mode"] = mode_str`, but no production strategy config dataclass declares a `nui_mode` field, so the dict assignment was silently dropped during dataclass hydration. The wiring site has been falling through to `"live"` since day one regardless of `--demo` / `BINANCE_MODE=demo`.
- `venue_binance.py:107,115` already reads `STRATEGY_MODE` for Binance endpoint selection — so the NUI display mode now matches what HTTP/WS routing already uses.
- S2/S7/S8 strategy-side live-mode guards already read `STRATEGY_MODE` directly.
- NUI SDK `client.py:441` writes the mode string to the PG `strategies.mode` column. That is the ground truth the dashboard reads — no server-side override. Fixing the wiring site fixes the display end-to-end.
- NT-core itself does NOT read `STRATEGY_MODE` (mode resolution there comes from `run.py` CLI args). No NT-V3 changes needed.

**Implementation:**

```python
def _resolve_nui_mode(cfg) -> str:
    """Hierarchy: cfg.dry_run → "dry";  STRATEGY_MODE env → use;
                  BINANCE_MODE env (non-compose fallback) → use;
                  else → "live"."""
    if getattr(cfg, "dry_run", False):
        return "dry"
    env_mode = (
        os.environ.get("STRATEGY_MODE")
        or os.environ.get("BINANCE_MODE")
        or ""
    ).strip().lower()
    return env_mode or "live"
```

`mode=_resolve_nui_mode(cfg)` at the `NautilusUIClient` constructor call.

**Tests:** 8 new cases in `shared/tests/test_nui_pg_wiring.py` covering STRATEGY_MODE demo/live/testnet pass-through, BINANCE_MODE fallback, STRATEGY_MODE-wins precedence, dry_run-overrides-env, default-to-live fall-through, strip+lower normalization, empty-value treated as unset. One existing test hardened against developer-shell env leakage via `monkeypatch.delenv`. 33/33 NUI wiring tests + 239/239 shared tests pass.

---

### Pass 5 — Updated Finding Registry (new rows only)

Append to PART 3 registry:

| ID | Severity | Status | Strategy | File:Line | Summary |
|----|----------|--------|----------|-----------|---------|
| N-18 | 🟠 HIGH | ⚠️ B2-03b | S11 | `Newstrategy4dcaCTL_NT_Futures.py:716` | B2-03 only fixed the pending-entry race; per-symbol DCA fill cap (`max_fills_per_symbol`) was NOT implemented — single symbol can still exhaust `max_open_trades` |
| N-19 | 🟡 MEDIUM | ⚠️ document | S7 | `VisionDonchianChand_NT.py:809,L1471` | G7 queue (when `g7_volume_sort: true`) introduces 1-bar delay + re-gating vs backtest; `g7_volume_sort` defaults `false` so currently contained |
| N-20 | 🟢 LOW | ⚠️ cleanup | S2/S3/S8 | `*_NT.py:201/127/136` | `g2_thresholds` declared but never read — D-01 was cosmetic; field is dead config baggage |
| N-21 | 🟢 LOW | ⚠️ NUI | Fleet | `nui_pg_wiring.py:224` | `nui_mode` hardcoded in config; NUI shows "live" for S2/S3/S7/S8 even when container runs in demo/testnet |

---

### Pass 5 — Confirmed Fixed (update to PART 3 registry)

The following items previously marked `⚠️ Bx-xx` are now `✅ FIXED` as of the 8 commits in session S2644:

| ID | New Status | Commit |
|----|------------|--------|
| N-01 (B1-02) | ✅ FIXED | `6f06f7b` |
| N-02 (B1-03) | ✅ FIXED | `bd02ef8` |
| N-03 + N-04 (B1-01) | ✅ FIXED | `5e63b69` |
| N-07 (B2-01) | ✅ FIXED | `43d4cd9` |
| N-09 (B2-03 — race only) | ✅ PARTIAL | `2c75017` (fill cap remains open as N-18/B2-03b) |
| A-04 + A-08 (B2-04) | ✅ FIXED | `b0ac28b` |

---

## PART 7 — MASTER PRIORITIZED TODO LIST

**Current state as of Pass 5 (2026-05-19):** 8 commits on `feature/slbt-port` branch, verified correct, NOT yet pushed to origin or deployed to live containers.

---

### TIER 0 — DEPLOYMENT (do first, blocks all other value)

```
[ ] TODO-0-01: Push feature/slbt-port to origin
    Command: git -C /home/neelesh/Nautilus_Strategies push origin feature/slbt-port
    Rationale: All 8 verified fixes are local-only. Zero live improvement until pushed.
    Risk: Low — all commits verified clean.

[ ] TODO-0-02: Plan container restart sequence for strategies with Batch 1 fixes
    Strategies affected: s3-machete-v8b (B1-02), at-v11-ho (B1-01), s7-visiondonchand (B1-03)
    NOT affected (inert changes): s1-vd, s1-vd-v12-bidir, s2-zvwap, s8-elliotv5ho (B2-04 schema-only)
    S11 (B2-03 race fix) — can restart, fix is safe
    Process: Stop → pull → restart → verify health file updated
    Gate: Confirm no open positions before stopping each container.

[ ] TODO-0-03: Verify live S7 config has g7_volume_sort: false (N-19 containment check)
    File: strategies/S7/S7_VisionDonchianChand_Binance/strategy_config.yaml
    Check: grep g7_volume_sort strategy_config.yaml
    If true: document live/backtest divergence before proceeding.
```

---

### TIER 1 — CRITICAL (complete this week, live P&L impact)

```
[ ] TODO-1-01: B2-03b — Implement S11 per-symbol DCA fill cap (N-18)
    File: S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py
    Steps:
      1. Read file at _check_entry gate and order-fill handler
      2. Add max_fills_per_symbol: int = 3 to config class
      3. Add self._symbol_fill_count: dict[str, int] = {} to __init__
      4. Add per-symbol cap check in _check_entry after global max_open_trades check
      5. Increment fill count after successful order submission
      6. Pop count on position close (find the close handler)
      7. py_compile → commit: "fix(s11): N-18 per-symbol DCA fill cap"
    Priority: HIGH — single-symbol concentration risk in trending markets

[ ] TODO-1-02: B2-02 — Unblock S11 universe dynamic discovery (N-08)
    Pre-check (run first):
      docker exec ns4dca-ctl python3 -c "from strategies.shared.universe_discovery import discover_symbols_from_pg; print(discover_symbols_from_pg()[:5])"
    If SPOT symbols returned: implement dynamic discovery replacing core/config.py UNIVERSE constant
    If only Futures returned: document as blocked, open ticket for PG SPOT catalogue ingestion
    Blocker: PG catalogue must have SPOT coverage — verify before any code edit.

[ ] TODO-1-03: Confirm D-01 g2_thresholds impact (N-20 resolution)
    Decision needed: wire g2_thresholds into actual G2 logic, or remove dead field entirely.
    Read: where G2 threshold is currently hardcoded in S2/S3/S8 (sl_gate_mixin.py G2 section)
    If hardcoded: move the constant to g2_thresholds and wire self.cfg.g2_thresholds
    If not needed: remove field + YAML entries in one commit across S2/S3/S8
```

---

### TIER 2 — HIGH (complete within 2 weeks, no WF required)

```
[ ] TODO-2-01: B3-01 — S8 qty=0 tracking desync (N-11)
    File: S8/S8_ElliotV5HO_5m_Binance/ElliotV5HO_5m_NT.py
    Read L531-553 (_open_position). Move self._positions[canon] = ... assignment to AFTER
    instrument.make_qty() succeeds. Add try/except ValueError to return early with log.
    py_compile → commit: "fix(s8): N-11 position tracking desync on qty=0"

[ ] TODO-2-02: B3-02 — S2/S8 equity snapshot timing (N-12)
    Files: ZvwapStrategy_NT.py:393,485 and ElliotV5HO_5m_NT.py:295,388
    Capture equity once at top of on_bar(): _equity_snap = get_strategy_equity(self)
    Pass _equity_snap to both _daily_pnl_kill_check_reset() and _daily_pnl_kill_blocks_entry()
    py_compile both → commit: "fix(s2,s8): N-12 single equity snapshot per bar"

[X] TODO-2-03: B3-03 — S3 _sl_gates_init order (N-10) — AUDIT-INCORRECT (2026-05-20)
    Source verification: _preload_from_db() never calls _sl_on_btc_bar(). F15.2 guard does
    not fire. Current order (preload → init) matches demo canonical and is REQUIRED for the
    SMA seed at sl_gate_mixin.py:129-133. Moving init earlier would break the seed.
    Real gap (REG-V11 ATR cold-start) filed as N-10b in PART 11. No S3 code change.

[X] TODO-2-04: B3-05 — S11 NUI label (N-14) — AUDIT-INCORRECT framing, real cleanup applied (2026-05-20)
    Audit framing wrong: S11 IS spot, label "(NT Spot)" is correct in live.
    Audit line also wrong: actual NUI log site is :557, not :519.
    Real defect fixed: L557 was hardcoding the label string; now derives from
    self._cfg.nui_display_name. Commit: "fix(s11): N-14 NUI label derives from cfg"

[X] TODO-2-05: B3-06 — N-06 — AUDIT-INCORRECT framing; VSCORE non-functional fleet-wide (2026-05-20)
    Independent Explore-agent verification confirms VSCORE is broken across the ENTIRE
    SL fleet (S2/S3/S7/S8/demo + 3 strategy_league strategies). Root cause: mixin's
    sym_states lookup at sl_gate_mixin.py:578 accepts only `_sym`/`_s` as dict names;
    none of the strategies use those names. No live impact (vscore_enabled=False in
    all live configs). Redesign filed as N-06b in PART 11. No code change today.

[X] TODO-2-06: B3-04 — N-13 — AUDIT-INCORRECT framing; real bug found + fixed (2026-05-20)
    Audit's "NT cache lag → duplicate submit" framing refuted by independent Explore agent.
    Real bug: rejected/canceled entries leave _positions[canon] stuck, blocking future
    entries on same symbol until phantom hard-stop or restart. Fixed via
    _cleanup_rejected_entry_position helper in shared/fill_handlers.py + 5 new tests.
    Scope: S2/S3/S8/demo (verified). Long-term: N-13b in PART 11 (RR-W1-001 migration).
    NS commit: 60aac0d. 29/29 fill_handlers tests pass.

[X] TODO-2-07: N-21 — NUI display honors STRATEGY_MODE env (2026-05-20)
    New _resolve_nui_mode(cfg) helper at shared/nui_pg_wiring.py reads STRATEGY_MODE
    (compose-canonical container env), falls back to BINANCE_MODE (non-compose host),
    then "live". cfg.dry_run still overrides as highest precedence ("dry"). Root cause
    confirmed by Explore agent: prior cfg.nui_mode fallback was effectively dead code
    (no production config dataclass declares the field — run.py's dict injection was
    silently dropped during hydration). NS commit: 124eeef. 33 NUI wiring tests +
    239 shared tests pass.
```

---

### TIER 3 — MEDIUM (Phase R2, when convenient, WF not required)

```
[X] TODO-3-01: B3-07 — N-16 — AUDIT-INCORRECT framing; defer indefinitely (2026-05-20)
    Independent Explore-agent line-level map showed actual duplication is ~40-50%
    (not 95% as audited). Only 3 utility methods are byte-identical; core signal
    logic has drifted in signature, dataclass shape, and semantics (V1C unified
    _enter_position vs V1.2 split _enter_long/_enter_short; opposite funding-gate
    logic for shorts; ~15 short-specific config fields with no V1C equivalent;
    on_bar semantic bifurcation that cannot be expressed as a config flag).
    Refactor classified HARD (not MEDIUM) — would need strategy-factory pattern
    not base-class inheritance, ~2-3 weeks for safe rollout. Two containers
    (s1-vd, s1-vd-v12-bidir) run intentionally parallel; refactor would alter
    that independence. Refactor parked unless triggered by explicit divergence
    incident.

[X] TODO-3-02: A-07 — DEFERRED (2026-05-20)
    Audit's framing of WHAT was correct (11 strategies have hardcoded health-file path
    module constants). But the implicit FIX assumption ("derive from cfg.nui_strategy_id")
    would BREAK Docker HEALTHCHECK fleet-wide: nui_strategy_id values diverge from the
    hardcoded path strings (e.g., S2 has nui_strategy_id="s2_zvwap_binance_nt" but
    health path "/tmp/zvwap_5m_health"). The compose overlay HEALTHCHECK probes embed
    the EXACT path string (NT-V3/strategies.d/*.yml:68), so any migration must update
    both repos in coordination. Current double-hardcoded pattern is functional and
    operationally stable. Centralization remains nice-to-have but not load-bearing —
    can be picked up later if a format change is genuinely needed.

[X] TODO-3-03: N-17 — AUDIT-INCORRECT (2026-05-20)
    Verified: S2/S3/S8 ALREADY chain super().on_start() at top of on_start
    (S2:L343, S3:L334, S8:L237). The audit's "MRO init methods called directly"
    refers to self._init_order_lifecycle() / self._init_metadata_mixin() — but
    those are the DOCUMENTED contract from the mixin docstrings
    (order_lifecycle_mixin.py:9-23). The mixins do NOT define on_start()
    overrides — they expose explicit _init_*() methods meant to be called
    directly. The audit's hypothetical "fragile if mixins gain on_start()"
    concern is inverted: super().on_start() WOULD invoke a new mixin
    on_start via MRO; direct _init_*() calls would just be redundant, not
    broken. Explicit init order is also more debuggable than diamond-MRO
    super-chaining. No code change.
```

---

### TIER 4 — WF-GATED STRUCTURAL (Phase R2/R3/R4, require walk-forward sign-off)

```
[ ] TODO-4-01: B4-01 — S8 rebuild from validated 30m source (A-01) [CRITICAL ALPHA RISK]
    Current S8 is 5m variant; validated alpha is 30m with dynamic low_offset_dyn,
    1H trend filter, 12h time-based exit, full ROI table.
    Steps: (1) Tag current as s8-interim-5m, (2) port ElliotV5HO-spot-30m_Neel.py to NT,
    (3) full WF revalidation, (4) swap live only after WF sign-off.
    Find source: locate ElliotV5HO-spot-30m_Neel.py in strategy_league/ or dev repo.

[ ] TODO-4-02: B4-02 — Consolidate G1/G9/RC1 into sl_gate_mixin.py (A-02)
    5 G1 implementations, 4 G9 implementations, RC1 calendar constant diverges.
    Add canonical _sl_g1_ok(), _sl_g9_ok(), _sl_rc1_ok() to sl_gate_mixin.py.
    Add _DAYS_PER_MONTH_NS = int(30.4375 * 86400 * 1_000_000_000) to universe_discovery.py.
    Strategy-level methods become thin wrappers.

[ ] TODO-4-03: B4-03 — Retrofit S1/S6/S11 to 5-mixin tier (A-03)
    Target MRO: OrderLifecycleMixin → PositionMetadataMixin → SLGateMixin → DailyPnLKillMixin → Strategy
    Risks per strategy:
      S1: inline G1 force-exits ALL positions; SLGateMixin G1 exits only longs — audit carefully
      S6: monthly carry regime gate incompatible with SLGateMixin BTC SMA G1 — must remain separate
      S11: G1 is entry-block only (no force-exit) — must preserve this intent
    WF revalidation required for each strategy before live deployment.

[ ] TODO-4-04: B4-04 — PreloadMixin for S2/S3/S7/S8 (A-06)
    _preload_from_db() byte-for-byte duplicated in S2/S8; S3/S7 have close variants.
    Strategy overrides _preload_timeframes() returning ["5m"] or ["15m", "1h"].

[ ] TODO-4-05: B4-05 — Move _fetch_bnb_burn_status to shared/boot_checks.py (A-10)
    5 duplicate copies across S1/S2/S3/S6/S8.
    S8 has dead _run_pg6_bootstrap() wrapper calling it from nowhere — remove wrapper too.
```

---

### Quick-Reference Checklist (Current Session Priority Order)

```
DEPLOY NOW:
  [1] git push origin feature/slbt-port                                          (TODO-0-01)
  [2] Check g7_volume_sort in live S7 config → confirm false                     (TODO-0-03)
  [3] Plan container restarts: s3, at-v11-ho, s7, s11                           (TODO-0-02)

BEFORE NEXT RESTART:
  [4] Implement S11 per-symbol DCA fill cap (N-18)                              (TODO-1-01)
  [5] Check PG for SPOT symbols → unblock or document S11 universe (N-08)       (TODO-1-02)
  [6] Decide on g2_thresholds: wire or remove (N-20)                            (TODO-1-03)

THIS WEEK:
  [7]  S8 qty tracking desync fix (N-11)                                        (TODO-2-01)
  [8]  S2/S8 equity snapshot timing (N-12)                                      (TODO-2-02)
  [9]  S3 _sl_gates_init order (N-10)                                           (TODO-2-03)
  [10] S11 NUI label fix (N-14, 1-line)                                         (TODO-2-04)
  [11] S2 st.closes verification (N-06)                                         (TODO-2-05)
  [12] NUI demo mode display fix (N-21)                                         (TODO-2-07)

DESIGN REVIEW (before coding):
  [13] S3 BUG-3 race — read mixin contract first (N-13)                         (TODO-2-06)
  [14] S1 V1.2/V1C deduplication plan (N-16)                                    (TODO-3-01)

WF-GATED (do not rush):
  [15] S8 30m source rebuild (A-01)                                             (TODO-4-01)
  [16] G1/G9/RC1 consolidation (A-02)                                           (TODO-4-02)
  [17] S1/S6/S11 mixin retrofit (A-03)                                          (TODO-4-03)
  [18] PreloadMixin (A-06)                                                       (TODO-4-04)
  [19] boot_checks.py consolidation (A-10)                                      (TODO-4-05)
```

---

*Pass 5 completed 2026-05-19. 4 parallel adversarial audit agents. All 8 session-S2644 commits verified correct. 4 new findings (N-18 through N-21). 19 TODO items ordered by deployment priority and live risk.*

---

## PART 8 — LIVE EXIT FAILURE AUDIT (2026-05-19, current session)

**Trigger:** User reported exit commands sent via NUI not being executed. Live log analysis + code audit performed.  
**Evidence source:** `docker logs nt-v3-ns4dca-ctl` — live timestamps, no assumptions.  
**Scope:** All 8 live strategy containers.

---

### ROOT CAUSE 1 — 🔴 CRITICAL ACTIVE INCIDENT: NUI PG LISTEN dead since 2026-05-18 09:42:56

**Confirmed by log:**
```
2026-05-17 18:01:34  [NUIBridge] PG LISTEN connected (kill_switch, force_exit)   ← LAST connection
2026-05-18 09:42:56  [NUIBridge] PG LISTEN poll error: server closed the connection unexpectedly
2026-05-18 09:42:56  [NUIBridge] PG connect failed: FATAL: the database system is shutting down
```
**No `PG LISTEN connected` log entry exists after 2026-05-18 09:42:56 — over 17 hours ago.**

**Impact:** Every force_exit and kill_switch command sent via NUI after 09:42:56 on 2026-05-18 was published to PG via NOTIFY but the strategy's LISTEN subscription was dead. Commands were silently dropped at the transport layer. This is why user exit commands were not executed.

**Root cause in code:** `NUIBridgeActor` reconnects the write data channel (for PG upserts) on errors but does NOT re-subscribe to LISTEN channels after reconnection. The reconnect loop restores `PG connected` but never issues `LISTEN kill_switch; LISTEN force_exit` again.

**Find:** `shared/nui_pg_wiring.py` or `NT-V3/nui_bridge/actor.py` — the reconnect handler does not call `LISTEN` after reconnecting. The write path and the LISTEN path are reconnected independently, and the LISTEN path has no retry loop.

**Fix required:** Add LISTEN re-subscription inside the NUIBridgeActor reconnect handler. After any `PG connected` event following an error, re-issue all LISTEN subscriptions (kill_switch, force_exit). Also add a watchdog timer: if LISTEN has been silent for > 5 minutes and the data connection is alive, force a LISTEN reconnect.

**Affected:** ALL 8 strategy containers — they all use the same NUIBridgeActor. If PG restarted at any point, ALL containers lost their LISTEN subscriptions.

---

### ROOT CAUSE 2 — 🔴 CRITICAL: STOP_MARKET order type not supported on Binance SPOT

**Confirmed by log (every entry since strategy start):**
```
2026-05-19 02:35:12  [HARD_FLOOR] submitted SELL stop for STG trigger=0.14660000 floor_pct=12%
2026-05-19 02:35:12  [WARN] OrderDenied ... 'UNSUPPORTED_ORDER_TYPE: STOP_MARKET not supported
                     for SPOT/MARGIN accounts (valid: ['MARKET', 'LIMIT', 'STOP_LIMIT',
                     'LIMIT_IF_TOUCHED'])'
```
**Same pattern for BABY (2026-05-18 01:15:11).**

**Root cause in code:** `shared/hard_floor_stop.py` uses `order_factory.stop_market()` unconditionally. No account-type check. The module was designed for perp futures (comment says `reduce_only=True`). S11 is a SPOT strategy.

**Impact:** Every S11 position since the `hard_floor_pct` config field existed has had NO exchange-level stop protection. The hard floor is logged as "submitted" but is immediately denied. The `_hard_floor_stops` dict tracks the denied order's client_order_id — cancel logic finds it not in open orders and silently treats it as "already gone." No position has catastrophic protection.

**Fix required for SPOT:**  
`STOP_MARKET` → `STOP_LIMIT` with a `limit_price` slightly below the trigger (e.g., trigger * 0.995 for longs). Binance SPOT `STOP_LIMIT` format:
```python
order = strategy.order_factory.stop_limit(
    instrument_id=instrument_id,
    order_side=order_side,
    quantity=qty,
    price=limit_price,         # e.g., floor_price * 0.995 (small slippage buffer)
    trigger_price=trigger_price,
    trigger_type=trigger_type,
    time_in_force=TimeInForce.GTC,
    # reduce_only NOT supported on SPOT — must omit
)
```
**Or:** Add an `account_type` parameter to `submit_hard_floor_stop()` and dispatch to `stop_market` (perp) vs `stop_limit` (SPOT) accordingly.

**Affected:** S11 ONLY among current live strategies (only SPOT strategy using hard_floor_stop.py).

---

### ROOT CAUSE 3 — 🔴 CRITICAL: S11 force_exit handler passes `reduce_only=True` — invalid on SPOT

**Confirmed by code at `Newstrategy4dcaCTL_NT_Futures.py:2220`:**
```python
ok = self._nui_client.close_position(
    raw_tid,
    order_type=order_type,
    limit_price=limit_price,
    reduce_only=True,   # ← BUG: SPOT does not support reduce_only
)
```
**Also the comment at L12 of the file says "Perp: reduce_only=True (perp net-out)"** — this is a carry-over from the futures template into what is actually a SPOT strategy.

**Impact:** Even IF the NUI PG LISTEN channel was alive and the force_exit command was received, the SDK would submit a SELL order with `reduce_only=True` to Binance SPOT. Binance SPOT rejects `reduce_only` orders. Force-exit would fail silently (DENIED) or raise an exception that logs `[CMD] force_exit ALL failed`.

**Fix:** Remove `reduce_only=True` from `_handle_force_exit_command` at L2220. Change to:
```python
ok = self._nui_client.close_position(
    raw_tid,
    order_type=order_type,
    limit_price=limit_price,
    # reduce_only omitted — SPOT strategy, not supported
)
```

---

### ROOT CAUSE 4 — 🟠 HIGH: STGUSDT position discrepancy infinite reconciliation loop

**Confirmed by log (every 5 minutes since 02:35:29):**
```
2026-05-19 02:35:29  [ERROR] Position discrepancy for STGUSDT.BINANCE unresolved after 3 attempts
                     (cached_qty=602.09730000, venue_qty=602); no further reconciliation attempts
2026-05-19 02:35:22  [WARN] Found 15 missing fill(s) for STGUSDT.BINANCE
2026-05-19 02:40:21  [WARN] Position discrepancy detected ... (same)  ← 5 min later
2026-05-19 02:45:24  [WARN] Position discrepancy detected ... (same)  ← repeating
```
**Pattern repeats every 5 minutes indefinitely.**

**Root cause:** STG buy commission was taken in STG tokens (not USDT). NT accounting reduces cached position by the commission (597.50 - 0.5975 STG = 596.9025, plus 5.20 - 0.0052 = 5.1948, total = 602.0973). Binance venue reports integer qty (602). Discrepancy = 0.0973 units.

ExecEngine tries to reconcile by claiming an external SELL LIMIT order (one of user's manually placed limit sells). That order qty is 0.10 units, but the remaining reconciliation gap is only 0.09730. The inferred fill would overfill by 0.00270 → rejected. After 3 attempts, ExecEngine permanently gives up on this symbol. But the periodic position-check timer re-fires every 5 min and restarts the whole process.

**Impact:** CPU waste and log spam every 5 minutes. Does NOT block new entries or exits. But ExecEngine is permanently confused about STGUSDT, which could cause future reconciliation failures for this position.

**Fix:** The underlying discrepancy (0.0973 STG ≈ ~$0.016) is below min_notional and cannot be closed on exchange. Options:
1. Enable `allow_overfills=True` in ExecEngineConfig to let the reconciliation close the discrepancy
2. Or cancel the external SELL orders on the exchange to stop ExecEngine trying to claim them
3. Or adjust `position_check_interval_secs` to `None` for this strategy to disable the periodic check

---

### ROOT CAUSE 5 — 🟠 HIGH: Fleet-wide WebSocket instability (all futures containers)

**Confirmed by log (S2/S3/S7/S8/S1/S1-V1.2 all showing this pattern):**
```
2026-05-19 03:40:18  [WARN] S2-ZVWAP-BINANCE-NT.BinanceWebSocketClient: ws-client 2: Reconnected to wss://stream.binancefuture.com
2026-05-19 03:41:46  [WARN] S2-ZVWAP-BINANCE-NT.BinanceWebSocketClient: ws-client 0: Reconnected to wss://stream.binancefuture.com
... (multiple per minute across all 6 futures containers)
```

**Impact:** Each reconnection creates a potential gap in bar data. During reconnection, indicator state is based on the last bar before disconnect. If a bar completes during the gap, it may be missed, affecting signals for all affected strategies. Exit signals that would have fired on the missed bar do not fire.

**Root cause:** Unknown — could be network instability, Binance rate limiting per IP, too many connections per container, or upstream Binance stream server rotation. Requires investigation of container network config and Binance WS connection count per container.

**Affected:** S1, S2, S3, S7, S8, S1-V1.2 (all futures containers). NOT S11 (SPOT, different endpoint).

---

### New Findings Registry (N-22 through N-26)

| ID | Severity | Status | Strategy | File:Line | Summary |
|----|----------|--------|----------|-----------|---------|
| N-22 | 🔴 CRITICAL ACTIVE | ⚠️ IMMEDIATE FIX | All 8 | `NUIBridgeActor` (NT-V3) | PG LISTEN dead since 2026-05-18 09:42:56 — force_exit / kill_switch commands silently dropped fleet-wide. Requires NUIBridgeActor reconnect loop fix + container restart |
| N-23 | 🔴 CRITICAL | ⚠️ IMMEDIATE FIX | S11 | `shared/hard_floor_stop.py` | `stop_market()` order type denied on SPOT — no exchange-level stop protection on ANY S11 position ever. Fix: use `stop_limit()` for SPOT with slippage buffer |
| N-24 | 🔴 CRITICAL | ⚠️ IMMEDIATE FIX | S11 | `Newstrategy4dcaCTL_NT_Futures.py:2220` | force_exit handler passes `reduce_only=True` — invalid on SPOT → exits would be denied even if NUI channel was alive |
| N-25 | 🟠 HIGH | ⚠️ FIX THIS WEEK | S11 | `ExecEngineConfig` | STGUSDT 5-min reconciliation loop: cached=602.09730 vs venue=602, overfill rejected every attempt, never resolves. Blocks ExecEngine reconciliation for this instrument |
| N-26 | 🟠 HIGH | ⚠️ INVESTIGATE | Fleet | All futures containers | Fleet-wide WebSocket reconnection storm (multiple per minute) — potential bar gaps, missed signals, missed exits across S1/S2/S3/S7/S8/S1-V1.2 |

---

### Updated Prioritized TODO (TIER 0 — EMERGENCY, do NOW before anything else)

```
[EMERGENCY-01] Restart nt-v3-ns4dca-ctl container to restore NUI PG LISTEN (N-22)
    WHY: PG LISTEN dead since 2026-05-18 09:42. Container restart will reconnect.
    FIRST: Confirm no open positions that would be orphaned by restart.
    Current: open=5/15, equity=$392–394. These are DEMO positions — safe to restart.
    Command: docker restart nt-v3-ns4dca-ctl
    Verify after: docker logs nt-v3-ns4dca-ctl --tail 20 | grep "PG LISTEN connected"

[EMERGENCY-02] Fix NUIBridgeActor LISTEN reconnect in NT-V3 (N-22, root fix)
    File: find in NT-V3 — search: grep -rn "LISTEN\|listen" NT-V3/ | grep -i bridge
    Fix: After any PG reconnection event, re-issue all LISTEN channel subscriptions.
    Add watchdog: if data writes succeed but no LISTEN event received for > 300s → reconnect LISTEN.
    This prevents the silent drop from recurring on any future PG restart.
    ONE COMMIT per fix. py_compile + test before commit.

[EMERGENCY-03] Fix S11 force_exit handler: remove reduce_only=True (N-24)
    File: S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT_Futures.py:2220
    Change: Remove reduce_only=True from close_position() call.
    Also audit: grep for other reduce_only=True in S11 exit paths.
    py_compile → commit: "fix(s11): N-24 remove reduce_only=True from SPOT force_exit handler"

[EMERGENCY-04] Fix hard_floor_stop.py: STOP_LIMIT for SPOT accounts (N-23)
    File: shared/hard_floor_stop.py
    Fix: Add account_type parameter (default "perp"). When account_type="spot":
      - Use stop_limit() instead of stop_market()
      - Set limit_price = floor_price * 0.995 (long) or floor_price * 1.005 (short)
      - Do NOT pass reduce_only=True
    Update S11 call site in Newstrategy4dcaCTL_NT_Futures.py:1337 to pass account_type="spot"
    py_compile → commit: "fix(shared): N-23 STOP_LIMIT for SPOT in hard_floor_stop.py"

[EMERGENCY-05] Resolve STGUSDT reconciliation loop (N-25)
    Options (pick one):
    (A) Enable allow_overfills=True in ExecEngineConfig for ns4dca (YAML config change)
    (B) Cancel all external SELL limit orders for STGUSDT on Binance manually → stops ExecEngine
        from trying to claim them
    (C) Set position_check_interval_secs: null in ns4dca config → disables periodic check
    Recommended: Option B (cancel the tiny external SELL orders manually via Binance web UI)
    Verify: docker logs nt-v3-ns4dca-ctl --tail 5 | grep -v "discrepancy"

[EMERGENCY-06] Investigate fleet WebSocket reconnection storm (N-26)
    Check: docker logs nt-v3-s2-zvwap-strategy 2>&1 | grep "Reconnected" | wc -l
    Check: Total WS connection count per container vs Binance WS limit per IP
    Investigate: Is the same IP shared by all containers? Binance limit is 300 connections/5min.
    If rate-limited: stagger subscription intervals, reduce subscribed symbols per connection.
```

---

### Live Incident ASCII Diagram

```
FORCE EXIT FAILURE — ROOT CAUSE MAP

Timeline:
  2026-05-17 18:01:34  PG LISTEN connected ────────────────────────────────┐
  2026-05-17 18:01:38  force_exit callback registered                       │
                                                                             │ WORKING
  2026-05-18 09:42:56  PG: "database system is shutting down" ─────────────┘
                        ↓
                        NUIBridgeActor gets: "server closed the connection"
                        Reconnect loop: PG data writes reconnect ✓
                        Reconnect loop: LISTEN re-subscribe ✗ (NEVER RE-ISSUED)
                        ↓
  2026-05-18 09:43+    All force_exit / kill_switch NOTIFY events
  through present      published to PG → silently discarded → NOT received
                        ↓
                        User sends force_exit via NUI ──▶ NO ACTION
                        Positions remain open ────────────────▶ STUCK

HARD FLOOR PROTECTION — ALWAYS BROKEN FOR S11:

  Entry fills → submit_hard_floor_stop()
                  ↓ order_factory.stop_market()
                  ↓ StopMarketOrder submitted to Binance SPOT
                  ↓ IMMEDIATELY DENIED:
                    "UNSUPPORTED_ORDER_TYPE"
                  ↓ _hard_floor_stops["STG"] = denied_coid  ← dict shows stop exists
                  ↓ No stop on exchange AT ALL              ← zero protection
  Normal exit → cancel_hard_floor_stop("STG")
                  ↓ finds no open order (already denied)
                  ↓ logs "already gone" → silent, no warning
                  ↓ position closed normally, appears OK
                  ↓ but if price crashes before exit: UNPROTECTED
```

---

*Live exit failure audit completed 2026-05-19. 5 new root causes confirmed from live docker log evidence. N-22 (PG LISTEN dead) is the direct cause of force_exit commands not executing. N-23 (STOP_MARKET on SPOT) and N-24 (reduce_only on SPOT) are compounding bugs that would cause exit failure even after N-22 is fixed. 6 emergency TODOs added above existing TODO list.*

---

## PART 9 — NUI Command Flow Architecture: Why It Works the Way It Does

*Researched 2026-05-19. Sources: NT-V3/docs/_archive/WS3_OPTION_E_PLAN.md, NT-V3/docs/sys_docs/ARCHITECTURE.md, NT-V3/strategy_actor/shared/nui_bridge_actor.py, shared/nui_pg_wiring.py*

### The User's Expected Flow (Correct in Spirit)

```
NUI(User) ──────→ NT Core Engine ──────→ PG (update status) ──────→ NUI (show to user)
```

This is exactly right as a mental model. The "complication" is the implementation of the
"→ NT Core Engine" arrow — because NT core has **no native external command socket**.

### Why There Are "Extra Hops" — The Process Boundary Problem

```
┌──────────────────────────────┐     ┌──────────────────────────────────────────┐
│   NUI Web Server Process     │     │  Strategy Docker Container Process       │
│   (FastAPI, accessible from  │     │  (NT-core TradingNode, isolated)         │
│    browser)                  │     │                                          │
│                              │ IPC │  ┌─────────────────┐                    │
│  /force_exit endpoint        │─────│─→│ NUIBridgeActor  │                    │
│  INSERT nui_commands         │ PG  │  │ (in-process NT  │                    │
│  NOTIFY "force_exit"         │NTFY │  │  Actor)         │                    │
│                              │     │  └────────┬────────┘                    │
└──────────────────────────────┘     │           │ MessageBus.publish()        │
                                     │           ↓                             │
              PostgreSQL             │  ┌─────────────────┐                    │
         ┌─────────────────┐         │  │ Strategy        │                    │
         │ nui_commands    │         │  │ _handle_force_  │                    │
         │ LISTEN channel  │         │  │ exit_command()  │                    │
         │ (the IPC wire)  │         │  └────────┬────────┘                    │
         └─────────────────┘         │           │ submit_order()              │
                                     │           ↓                             │
                                     │  NT Core → Binance → Fill               │
                                     │           ↓                             │
                                     │  PG projection updated                  │
                                     └──────────────────────────────────────────┘
                                                 ↓
                                     NUI SSE feed shows updated status
```

**The core constraint**: NT-core's `MessageBus` is **in-process only**. No external process
can publish commands to it directly. The NUIBridgeActor was invented to be the "ear" that
listens outside (via PG LISTEN) and then relays commands into the in-process MessageBus.

### Why PG LISTEN/NOTIFY — 5 Alternatives Were Rejected

| Option | What it is | Why rejected |
|--------|-----------|--------------|
| **A** | Direct HTTP to strategy container | NAT/firewall — strategy containers have no public ports |
| **B** | Redis Streams (NT MsgBus) | NT Redis MsgBus is **one-way outbound only** (NT→Redis). No external producer API exists. At design time Redis integration was also unstable (3.1.14 era). |
| **C** | Separate command-dispatcher process | Adds extra failure point outside strategy lifecycle; orphaned threads on crash |
| **D** | Direct WebSocket from NUI to strategy | Connection management overhead; requires strategy to run WS server |
| **E (chosen)** | PG LISTEN/NOTIFY | PG already required; sub-100ms latency; ACID command durability; audit trail in nui_commands table; free operationally |
| **F (future)** | Full Redis migration (post-3.2) | Documented in WS3_OPTION_E_PLAN.md as long-term plan after Redis stabilizes |

**Source**: `NT-V3/docs/_archive/WS3_OPTION_E_PLAN.md` §3, lines 287-333

### Why NUIBridgeActor Lives Inside the Strategy Process (Not as a Sidecar)

1. **MessageBus access**: Only in-process Actors can subscribe to NT's internal MessageBus.
   An external process can't reach it at all.

2. **Atomic state capture**: On order fill, the bridge captures exact in-memory state
   (position, PnL) synchronously — no serialization lag.

3. **Lifecycle coupling**: Bridge crashes with strategy. No orphaned listener on a dead strategy.

4. **No extra infrastructure**: The bridge is part of `init_nui_and_pg()` startup contract
   (`nui_pg_wiring.py:176-271`), not a separate service to manage.

**Source**: `NT-V3/strategy_actor/shared/nui_bridge_actor.py` lines 1-20, 456-466

### Why Redis MessageBus Cannot Replace PG LISTEN/NOTIFY

This is **not an oversight**. The NT-V3 Redis MsgBus is:
- **One-way outbound**: NT core publishes domain events → Redis streams → CDC translator → PG
- **Not an ingestion API**: No external process can XADD to NT's MessageBus streams
- **Event replay log, not command queue**: No ACK semantics, no lease-based crash recovery
- **Source**: `NT-V3/services/cdc-translator/translator.py` — XREADGROUP consumer groups;
  `NT-V3/services/cdc-translator/encoding.py` — RedisMessageBusDatabase (Rust, outbound only)

### Why N-22 Is So Critical

PG LISTEN/NOTIFY IS the entire external-command-receiving system. There is no fallback.
When the LISTEN channel drops after PG restart and NUIBridgeActor doesn't re-subscribe,
the strategy becomes **permanently unreachable from NUI** until container restart.

The fix for N-22 must be in `NT-V3/strategy_actor/shared/nui_bridge_actor.py`:
- After any PG reconnect, re-execute `LISTEN kill_switch; LISTEN force_exit` immediately
- The write-path reconnect (connection pooling) and LISTEN re-subscribe are currently separate
  code paths — the reconnect logic restores data writes but skips the LISTEN step

### Possible Simplifications (Future Work)

The architecture is intentionally documented as "Option E — temporary bridge":

1. **Option F (long-term)**: Full Redis migration once NT-core ≥3.2 Redis stabilizes.
   Would replace PG NOTIFY with Redis Pub/Sub for commands. Still requires NUIBridgeActor
   (process boundary still exists), but removes PG dependency from command path.

2. **Lightweight HTTP in strategy**: Add a minimal HTTP server to the strategy Actor
   (e.g., aiohttp on port 8765). NUI POSTs directly. Eliminates PG NOTIFY hop.
   Tradeoff: requires port management, no command durability.

3. **Unix socket IPC**: If NUI and strategy are co-located (same host, different containers
   with shared volume), a Unix socket would be the lowest-latency IPC. Not applicable if
   multi-host deployment.

For now: **keep Option E, fix N-22 (LISTEN reconnect), keep the architecture**.

---

*Architecture research completed 2026-05-19. Sources verified from WS3_OPTION_E_PLAN.md, ARCHITECTURE.md, nui_bridge_actor.py, nui_pg_wiring.py.*

---

## PART 10 — Architecture Cost/Benefit: Embedded NT Core vs Alternatives

*Analysis completed 2026-05-19.*

### Key Correction: NT Core IS Already Per Container

The current architecture is ALREADY "NT core embedded in each strategy container." There is no
shared central NT-core container. Each strategy Docker container runs its own `TradingNode`.

Evidence: `NT-V3/runner/Dockerfile` — one image, N containers; `NT-V3/docs/sys_docs/ARCHITECTURE.md:101-105`
— "The strategy process owns NautilusTrader"; `NT-V3/strategy_actor/shared/nui_bridge_actor.py:17-19`
— "runs in the same process as the strategy."

The "complex methods" (PG LISTEN/NOTIFY, NUIBridgeActor) are the IPC layer for NUI commands only —
not a connection from strategy to a remote NT core. That IPC complexity is a fundamental cross-process
challenge: the NUI web server is a separate process with no shared memory to any strategy container.

### The Three Architectures Compared

**Architecture A — Current (Embedded NT Core + PG LISTEN/NOTIFY IPC)**

```
NUI → INSERT nui_commands + PG NOTIFY → NUIBridgeActor (PG LISTEN) → NT Core in-process
```

Costs:
- PG LISTEN reconnect is fragile (N-22 — lost for 17h after one PG restart, entire command channel severed)
- 100ms polling interval adds latency to command delivery
- NUIBridgeActor is ~1,000 lines of custom code NT core doesn't know about
- Two code paths (write reconnect + LISTEN re-subscribe) can diverge — that IS N-22

Benefits:
- Commands durable: survive strategy crash, replay on restart (nui_commands ACID table)
- Audit trail: every command logged with timestamp, operator identity, status
- PG already required — no new dependency
- No exposed ports on strategy containers

**Architecture B — Embedded NT Core + Direct HTTP Endpoint Per Container**

```
NUI → HTTP POST to container:8765 → strategy handler → NT Core in-process
```

Costs:
- Service discovery: NUI must know host:port per container (adds per-strategy config)
- Port management: 8 strategies × unique ports or container-name routing
- Auth: endpoint must be secured or any Docker-network process can trigger exits
- No command durability: POST during strategy restart = command lost, no retry
- Strategy code complexity: must run async HTTP server alongside trading loop without blocking NT event loop

Benefits:
- Simpler mental model: HTTP call goes directly to the handler
- Latency: <10ms vs 100ms polling
- Eliminates N-22 class bugs entirely (no LISTEN connection to lose)
- No PG in the command critical path

**Architecture C — Shared Central NT Core (All Strategies as Plugins on One TradingNode)**

```
NUI → NT Core REST API (hypothetical) → strategy callback
```

What NT core would SHARE across all strategies (from kernel.py:101-552):
- MessageBus — S2 signals and S11 DCA fills on the same bus
- Cache — all 8 strategies see each other's open orders and positions
- Portfolio — ONE unified P&L ledger for all 8 strategies combined
- ExecEngine — ONE order queue; S2 bulk entries compete with S11 DCA orders
- RiskEngine — ONE risk config; cannot set per-strategy daily kill limits
- DataEngine — ONE WebSocket subscription fanout

Costs:
- One crash kills all 8 strategies simultaneously
- Cannot restart or reconfigure one strategy independently
- SPOT + futures cannot share one ExecEngine (different base URLs, account types)
- Per-strategy risk limits break (global RiskEngine config only)
- NT core has NO native REST API — would need to build it anyway
- 3-4 weeks rebuild that trades independent failure isolation for single point of failure

Benefits:
- 1 process instead of 8 (conceptually simpler process count)
- One Redis MsgBus stream, one PG connection pool
- Eliminates cross-process NUI command IPC entirely

### Cost/Benefit Matrix

| Factor                    | A: Current        | B: Direct HTTP    | C: Shared Core    |
|---------------------------|-------------------|-------------------|-------------------|
| Command latency           | ~100ms (poll)     | <10ms             | N/A (no API)      |
| Command durability        | Full (PG ACID)    | None (fire+forget)| N/A               |
| N-22 class bugs           | Possible          | Eliminated        | Eliminated        |
| Crash blast radius        | 1 container       | 1 container       | All 8 strategies  |
| Independent restarts      | Yes               | Yes               | No                |
| SPOT + futures isolation  | Full              | Full              | Broken            |
| Per-strategy risk limits  | Full              | Full              | Broken            |
| Code to implement         | ~20 lines (N-22 fix)| ~300 lines new  | ~2,000+ lines new |
| Operational risk          | Low               | Medium            | Very high         |
| Implementation time       | 1 hour            | 2-3 days          | 3-4 weeks         |

### Recommendation

**Keep Architecture A. Fix N-22 (20 lines in nui_bridge_actor.py).**

The IPC architecture is correct. The current failure (N-22) is an implementation bug — the
LISTEN re-subscribe step was omitted from the reconnect path — not an architectural flaw.

Architecture C is a significant regression. Running SPOT + futures strategies on a shared
TradingNode breaks Binance account-type isolation. One crash kills the entire fleet. The
"simplification" (fewer processes) buys you catastrophic failure coupling.

Architecture B is the only valid long-term simplification candidate, but durability and
operational tradeoffs make it a post-3.2 Option F consideration, not a current priority.

### One Structural Improvement Worth Adding Now (Defense-in-Depth)

After fixing N-22, add a **polling fallback** to NUIBridgeActor:

```python
# In NUIBridgeActor._poll_pg_commands() — fire every 30s regardless of LISTEN state
SELECT id, payload FROM nui_commands
WHERE status = 'pending' AND strategy_id = %s
ORDER BY created_at ASC
LIMIT 10
```

This means even if LISTEN drops again (PG crash, network partition), commands still execute
within 30s via direct polling. LISTEN remains the fast path (<100ms); polling is the
safety net. Eliminates the class of silent command loss that N-22 caused.

---

*Cost/benefit analysis completed 2026-05-19. Verified from kernel.py, STRATEGY_DEPLOYMENT.md, nui_bridge_actor.py, WS3_OPTION_E_PLAN.md.*

---

## PART 11.5 — Out-of-canonical-fleet fixes shipped 2026-05-20/21

Neither S4 (`s4-ralli-v1`, SL-08 RalliV1) nor S5 (`s5-elliot-v5ho-30m`, SL-11 ElliotV5HO 30m) is in the canonical 8-strategy live fleet per `HANDOVER_2026_05_20.md` §1. Both are unfinished SLBT ports that crashed on the 2026-05-20 fleet restart. Investigation surfaced **two distinct defects** that compounded — the second was masked by the first until the first was fixed.

### Defect 1 — UPL-1 preflight crash loop (fixed via YAML opt-out, commit `1ccd787`)

**Symptom:**

```text
[UPL-1 preflight] UPL-1 preflight failed: nui.upnl_stream_enabled=true
but {S4/S5}_NT.py contains zero subscribe_mark_prices() or
subscribe_quote_ticks() call sites. ... or set upnl_stream_enabled=false
to opt out explicitly.
```

**Cause:** Neither strategy wired the `subscribe_mark_prices(inst_id)` calls required by `shared/upnl_preflight.py:73`. `nui.upnl_stream_enabled` defaults to True; preflight fires fatally.

**Fix:** Added `upnl_stream_enabled: false` opt-out to both YAMLs with an inline comment explaining the contract.

### Defect 2 — `_fetch_bnb_burn_status` raises NotImplementedError in demo (real fix shipped 2026-05-21, code change local to S4/S5; uncommitted at session end)

**Symptom (after Defect 1 fixed):**

```text
NotImplementedError(SL-08/SL-11 live Binance HTTP client not wired yet —
Phase 3.1.17 epic retires strategies/shared/signing.py for NT-core's
BinanceHttpClient. Implement signed GET /sapi/v1/bnbBurn/status before
flipping dry_run=False AND paper_mode=False.)
```

**Cause (verified against the runner code):** S4 / S5 `_fetch_bnb_burn_status` guards solely on `self.cfg.dry_run or self.cfg.paper_mode`. The yaml has `dry_run: true`, but `run.py:660` does `strategy_config_dict["dry_run"] = dry_run` — the CLI flag value, which `strategies.d/*.yml` overlays do NOT pass (only `--demo`). So `cfg.dry_run` is **always False** at runtime in demo containers regardless of the yaml. The guard never fires; the NotImplementedError raises.

S3 / S2 / S8 do not have this bug because S3's `_fetch_bnb_burn_status` at `MacheteV8b_NT.py:1026` checks `os.environ.get("STRATEGY_MODE", "demo") != "live"` first — the env-var path (set by every compose overlay as `STRATEGY_MODE: ${BINANCE_MODE:-demo}`) is the canonical demo discriminator inside containers.

**Fix:** Ported the S3 pattern into S4 (`RalliV1_NT.py:306-320`) and S5 (`ElliotV5HO_30m_NT.py:298-327`). Both files now check `STRATEGY_MODE != "live"` first and only fall through to the `cfg.dry_run / paper_mode` guard as a belt-and-braces fallback for non-compose invocations. After restart both reached `RUNNING` state with `RestartCount=0`.

**Wider implication (worth a feedback memory):** any future SLBT-port strategy that gates demo-vs-live on `cfg.dry_run` alone will crash on container restart. The canonical demo discriminator is `STRATEGY_MODE` env (set by the compose overlay), not `cfg.dry_run` (overridden by the runner from a CLI flag that the overlay does not pass).

### Followup if S4 / S5 are promoted to the canonical fleet

- Wire `subscribe_mark_prices(inst_id)` for each subscribed symbol in `on_start()` per `demo_strategy/DemoStrategy_NT.py` UPL-1 guide. Then flip `upnl_stream_enabled: true`.
- When Phase 3.1.17 wires NT-core's `BinanceHttpClient`, replace the NotImplementedError fallback with a real signed `GET /sapi/v1/bnbBurn/status` call (mirror S3's `MacheteV8b_NT.py:1028-1036`).

---

## PART 11.6 — DB pipeline gaps discovered during the 2026-05-20/21 fleet restart

The fleet restart on 2026-05-20 surfaced three operational gaps in the DB / backup pipeline. Two fixed, one diagnosed-not-fixed.

### Gap 1 — Data-updater has no startup catch-up (DIAGNOSED; not fixed)

**Symptom:** After the fleet was down for ~16h, every strategy refused to start with:

```text
[DBV3] DECISION=BLOCK_START issues=6h candles stale beyond grace window;
       1h candles stale (older than 4h); 5m candles stale (older than 4h)
```

**Why:** `ops/binance-data-updater/scripts/binance_data_refresh_loop.sh:131-136` self-documents the gap:

> *"Catch-up note: on container restart mid-hour, this loop sleeps until the next HH:00 before firing anything. The next HH:10 / HH:15 runs will pull all candles since the last successful fetch (within fetch_data.py's --days window), so no permanent data gap results. The trade-off is up to ~50 min of extra staleness on a startup that lands just after HH:00."*

The script runs `initial_historical_backfill.py` exactly once at first-deploy (sentinel-protected; permanent no-op afterwards), then enters the hourly loop. There is **no recent-data catch-up between the two stages**. For a normal restart this lands ≤50 min of staleness — tolerable. For a multi-hour outage like ours, the DBV3 safety check (4h grace on 1h candles) blocks every strategy until the next hourly cycle catches up — could be 60+ min.

**Manual workaround this session** — ran the same commands the hourly loop fires:

```bash
docker exec nt-v3-binance-data-updater python scripts/fetch_data.py candles --venue binance -t 1h --all      # ~2 min, 7860 rows
docker exec nt-v3-binance-data-updater python scripts/fetch_data.py candles --venue binance -t 6h --all      # ~2 min, 1572 rows
docker exec nt-v3-binance-data-updater python scripts/fetch_data.py candles --venue binance -t 5m --type spot --all --days 30   # ~2 min, 81648 rows
```

After these, all strategies passed DBV3 and started cleanly.

**Proposed fix sketch:** in `binance_data_refresh_loop.sh`, between the `initial_historical_backfill.py` block (around L120) and the `while true` main loop (L138), add a **startup catch-up block** that runs the same `fetch_data.py` invocations the hourly loop fires at HH:10 / HH:15 / HH:30 plus funding rates. Make it idempotent (the fetcher already uses ON CONFLICT) and idempotent-skippable when the candles tables are already fresh enough (timestamp delta < some threshold). Estimated effort: 30-60 min + container restart test.

### Gap 2 — Manager `pg_backup` endpoint 500 from auth-payload shadowing (FIXED; NT-V3 `a77f9d8`)

**Symptom:** Hourly + daily backup jobs failed every cycle from at least 2026-05-14 with:

```text
[hourly] ERROR: backup endpoint returned no path. Response: Internal Server Error
```

**Cause:** `manager.py:4665` had `_, err = p.communicate(timeout=1800)` — a tuple-unpack that accidentally shadowed the function parameter `_` (the `Depends(_require_authed)` auth payload). The subprocess stdout `_` was None (stdout was redirected to a file). The post-dump audit at L4691 called `_.get("sub", "web_ui")` and crashed with `AttributeError: 'NoneType' object has no attribute 'get'`, which Starlette bubbled up as 500.

**Important nuance:** the pg_dump itself ran fine BEFORE the audit crash. The dumps were being written to `/backups/nautilus_pg_<ts>.dump` (host-mounted) on every cycle — they just never got rotated into `hourly/` / `daily/` / `weekly/` subdirs because the script saw 500 and bailed. So **data was being captured** the whole time; the failure was retention + the script's success path.

**Fix:** renamed the tuple-unpack to `_stdout, err = p.communicate(…)`. Added a multi-line comment so this doesn't regress. Rebuilt the `nt-v3-manager` image and restarted the container.

### Gap 3 — `pg_restore --list -` incompatible with PostgreSQL 16 (FIXED; same commit `a77f9d8`)

**Symptom (revealed after Gap 2 fixed):** the post-dump smoke-test in `pg-backup.sh` started failing with:

```text
[hourly] ERROR: pg_restore --list failed — dump is corrupt or truncated; aborting rotation
```

(Manual trace showed: `pg_restore: error: could not open input file "-": No such file or directory`)

**Cause:** PostgreSQL 16's `pg_restore` no longer accepts `-` as the positional-arg-for-stdin sentinel — it treats `-` as a literal filename. `pg_restore` reads stdin by default when no positional arg is given.

**Fix:** dropped the trailing `-` from `scripts/pg-backup.sh:110`. End-to-end test passed:

```text
2026-05-20T20:40:14Z [hourly] ok: 281037294 bytes → /opt/nt-v3/backups/hourly/hourly_20260520_204014.dump
2026-05-20T20:40:14Z [hourly] smoke: dump TOC verified via nt-v3-postgres
```

### Gap 4 — Fleet-wide Binance -1003 storm via NUIBridgeActor recon timer (FIXED; NS `0db8aaa`)

**Symptom (observed 2026-05-21 ~04:20 UTC, ~8h after fleet restart):** all 8 futures strategies (S1, S1-V12, S2, S3, S7, S8, AT-V11-HO, plus S4/S5) continuously logging:

```text
[ERROR] ExecClient-BINANCE: Cannot generate OrderStatusReport:
  {'code': -1003, 'msg': 'Too many requests; current limit of
  IP(92.96.40.138) is 6000 requests per minute. Please use the
  websocket for live updates to avoid polling the API.'}
```

Combined rate: **166 hits / 5 min fleet-wide** (15-29 per strategy). S11 (SPOT, different endpoint) was clean. No containers in crash loop — the strategies were healthy with `online` heartbeats — but the constant red ERROR text in `docker logs` was easy to mistake for crash-looping (and that was the user's initial report).

**Root cause:** `shared/nui_bridge_actor.py:737` schedules `nui_bridge_reconciliation` as `set_timer(interval=60s)`. Each fire dispatches a `GenerateExecutionMassStatus`, which NT-core's Binance Futures adapter (`nautilus_trader/adapters/binance/futures/execution.py:286`) expands into per-instrument `query_futures_position_risk(symbol)` REST calls (5 weight each against `/fapi/v2/positionRisk`).

- 8 futures containers × ~50-150 claimed instruments × every 60s = far over 6000 weight/min on the shared external IP.
- All containers booted at the same moment so their 60s timers fired in **lockstep** — second-zero of every minute saw a coordinated burst from all 8 strategies that blew the IP limit cleanly. Same root cause as the WebSocket reconnect storm noted in handover S2657 obs 10093, manifesting through the recon-timer path.

**Fix (`0db8aaa`):** two changes in `nui_bridge_actor.py`:

1. Default `recon_interval_secs` 60 → 300 (5x base-rate reduction; position reconciliation freshness drops 60s → 5min, still inside the bounds of a 30m / 1h / 6h trading cadence).
2. Stagger the first timer fire via `set_timer(start_time=…)` with offset `abs(hash(strategy_id)) % recon_interval` seconds. Bursts spread across the interval instead of clustering at second-zero. Deterministic-by-strategy_id so a restart lands the same strategy in the same slot (debuggable).
3. New INFO log on bridge start: `[NUIBridge] recon timer scheduled: interval=300s, first-fire-offset=<N>s (stagger by hash(<strategy_id>))`.

**Verification (post-restart, all 9 futures strategies):**

- Distinct offsets confirmed via grep: `S5=41s, S8=12s, S4=62s, …`.
- Timer cadence: S5 fires at `04:30:40 → 04:36:18` = **338s gap** (was 60s pre-fix).
- Fleet -1003 rate: **166/5min → 41/5min** (4x reduction). Residual hits are from other Binance REST paths (individual order status, live position queries on entry/exit) outside the recon timer.

**Followups (NOT in `0db8aaa`):**

- If -1003 reappears under heavy live trading, the canonical solution is switching order-status updates to Binance's user-data WebSocket stream (the `-1003` message itself recommends this — NT-core's `BinanceWebSocketClient` has the subscription primitives but NUIBridgeActor doesn't use them today).
- Expose `recon_interval_secs` as a yaml field on each strategy so per-strategy tuning is possible without code edits.

### Outstanding hygiene items (NOT fixed this session)

- **Flat-dir dump accumulation:** because rotation was skipped from 2026-05-14 to 2026-05-21 (~7 days), ~30 `nautilus_pg_*.dump` files (~3 GB) sit unrotated in `backups/` root. Not a correctness issue; disk-pressure risk only. Can be moved into `backups/hourly/` or deleted once the next clean retention cycle catches up.
- **Backup-freshness Telegram alert:** `docs/sys_docs/NUI_ADVERSARIAL_AUDIT_2026-05-09.md:24` notes this is a stub — *"backup-freshness Telegram alert is a stub (silent backup outage paged to nobody)"*. Filed as `INT-AUDIT-013` / `R-17` in the NUI fix plan. Likely the reason the broken backup wasn't detected on May 14-21. Worth bringing forward.
- **Data-updater startup catch-up (Gap 1):** still not implemented. Recommended fix is to add `fetch_data.py` calls for 1h/5m/6h candles + funding rates immediately after the `initial_historical_backfill.py` block in `binance_data_refresh_loop.sh`, before the main `while true` loop. Idempotent (ON CONFLICT in the fetcher), and bounded to ~5 min wall-clock.
- **Non-recon -1003 sources:** the residual ~41 hits/5min after the recon fix points to other Binance REST polling paths. Worth a focused audit if it's not tolerable under live trading.
- **S4 / S5 bnb-burn STRATEGY_MODE fix:** code edits to `RalliV1_NT.py` and `ElliotV5HO_30m_NT.py` (port the S3 `STRATEGY_MODE != "live"` pattern) — committed alongside this doc update.

---

## PART 11 — DEFERRED PHASE 2 TASKS (filed 2026-05-20)

Items added as a result of audit-incorrect / out-of-scope findings discovered while executing TIER 1 / TIER 2. These are not blockers for the current fleet-hardening pass; they require design + backtest sign-off before any code change.

### N-10b — REG-V11 ATR/TR rolling state cold at fleet startup

**Scope:** S3, S2, S7, S8 (all SL strategies that use REG-V11 via `SLGateMixin`).

**Background:** `_sl_gates_init()` at `sl_gate_mixin.py:121-127` initialises the REG-V11 ATR history (`_sl_reg_tr_deque`, `_sl_reg_tr_sum`, `_sl_reg_atr_hist`, `_sl_reg_atr_sorted`) as empty. `_sl_reg_sma_sum` at L129-133 IS seeded from any pre-existing closes in the BTC close buffer (e.g. S3's `_btc_1h`), but the ATR side gets nothing because:

1. Preload queries fetch BTC `close` only (e.g. `MacheteV8b_NT.py:1200-1207`), never `high`/`low`.
2. `_sl_on_btc_bar(high, low)` is the only path that updates the REG-V11 ATR state, and it is only invoked from the live on_bar path.

**Consequence:** for the first ~`btc_atr_period=168` live BTC 1h bars after fleet restart (≈7 days), the REG-V11 ATR percentile rank is computed against an under-filled deque. Until `_sl_reg_atr_hist` has at least one full `atr_period` worth of TRs, the regime classification leans toward whichever regime the small sample happens to indicate — biased, not random.

**Proposed fix sketch (design only — DO NOT implement without backtest):**

1. Extend SL preload queries to fetch BTC `high`, `low`, `close` (one extra row each) at e.g. `MacheteV8b_NT.py:1200`.
2. After `_sl_gates_init()` returns, iterate the preloaded BTC OHLC rows in time order and call `_sl_on_btc_bar(high, low)` for each — this seeds `_sl_reg_tr_deque`, `_sl_reg_atr_hist`, and `_sl_reg_atr_sorted` exactly the way live bars would.
3. Keep `_preloading = True` around the seed loop so other guards know we're still in warmup.
4. Confirm that `_sl_on_btc_bar` is idempotent and side-effect-free apart from the REG-V11 state (read `sl_gate_mixin.py` for the canonical signature and verify nothing else hooks in).

**Why it's not a quick fix:**

- Changes signal/indicator state seen by REG-V11 during the live warmup window → falls under "backtest before indicator/logic swaps" feedback rule. Need a copy-of-strategy backtest at ≥95% reproducibility before swapping the live path.
- Affects all 4 SL strategies, not just S3 — multi-file change.
- The preload query expansion touches the SQLite `candles` schema usage; need to confirm BTC 1h H/L is populated for the lookback window across all fleet hosts.

**Acceptance criteria when this lands:**

- Fleet restart with a fresh `_sl_reg_atr_*` does NOT change REG-V11 outputs vs. a strategy that has been live for >7 days on the same BTC tape.
- Backtest diff ≤5% on the affected strategies' WF metrics.
- F15.2 late-call guard remains silent (no `_sl_reg_prev_close is not None` when init runs).

---

### N-06b — VSCORE non-functional fleet-wide (mixin contract mismatch)

**Scope:** All SL strategies that have `vscore_enabled` as a config field (S2/S3/S7/S8 + demo template + 3 strategy_league variants). VSCORE is silently dormant in every strategy regardless of the flag.

**Verified by independent Explore agent 2026-05-20** (read-only) — see B3-06 above for the full evidence map.

**Root cause:** `_sl_vscore` at `sl_gate_mixin.py:578-586` reads `getattr(self, "_sym", None) or getattr(self, "_s", None)`. None of the SL fleet uses `_sym` or `_s` (they use `_st`, `_s15`/`_s1h`, or parallel-dict layouts). Mixin returns `1.0` neutral before ever inspecting `.closes`. `_sl_observe_close` at L567-573 is an empty no-op stub.

**Existing scaffolding (do not waste):** Every strategy already has 2 call sites for `_sl_observe_close` — one in `on_bar` and one in `_preload_from_db`, totalling 9 call sites across the fleet (`MacheteV8b_NT.py:552/1237`, `DemoStrategy_NT.py:469/761`, `ZvwapStrategy_NT.py:865`, `ElliotV5HO_5m_NT.py:337/657`, `VisionDonchianChand_NT.py:841/2084`). These call sites currently invoke a no-op.

**Proposed fix sketch (design only — DO NOT implement without backtest sign-off):**

The cleanest path is to **make the mixin self-contained** rather than fix each strategy's state layout:

1. Add a mixin-internal buffer initialised in `_sl_gates_init`:

    ```python
    self._sl_closes: dict[str, deque] = defaultdict(lambda: deque(maxlen=200))
    ```

2. Implement `_sl_observe_close` as:

    ```python
    def _sl_observe_close(self, canon: str, close: float) -> None:
        if getattr(self.cfg, "vscore_enabled", False):
            self._sl_closes[canon].append(close)
    ```

    Guarded by the flag so the per-bar cost is paid only when VSCORE is on.

3. Rewrite `_sl_vscore` to read from `self._sl_closes[canon]` directly, dropping the `_sym`/`_s` lookup entirely:

    ```python
    def _sl_vscore(self, canon: str) -> float:
        closes_buf = self._sl_closes.get(canon)
        if closes_buf is None or len(closes_buf) < 91:
            return 1.0
        closes = list(closes_buf)[-91:]
        # ... existing realised-vol math unchanged
    ```

4. The 9 existing call sites continue working unchanged — no strategy edits needed.

**Why it's not a quick fix:**

- Touches the per-bar hot path for every strategy that ever enables VSCORE. Need a backtest harness run to confirm no measurable overhead at fleet scale (38 parallel WebSocket clients, ~50 symbols per dynamic-universe strategy).
- Requires a follow-on integration test: enable `vscore_enabled: true` on a copy of one strategy, run a backtest, confirm VSCORE actually produces non-1.0 scaling on a high-vol period (e.g. STG/BABY listing weeks).
- The mixin currently caches some funding state lazily; need to confirm the new dict initialisation doesn't conflict with `_sl_gates_init`'s F15.2 late-call guard.

**Acceptance criteria when this lands:**

- A strategy with `vscore_enabled: true` and ≥91 5m bars produces a non-`1.0` VSCORE for a known high-vol symbol in unit tests.
- Existing `vscore_enabled: false` strategies see byte-identical backtest output (no behaviour change).
- The 9 existing call sites continue to compile and run without modification.

---

### N-13b — Migrate SL strategies off `_positions` shadow dicts (RR-W1-001)

**Scope:** S2 (`ZvwapStrategy_NT.py`), S3 (`MacheteV8b_NT.py`), S8 (`ElliotV5HO_5m_NT.py`), demo template. S7 uses a similar `_open_positions` dict that warrants the same migration.

**Background:** `position_metadata_mixin.py:1-16` (RR-W1-001) documents the canonical architecture — NT cache / portfolio is the single source of truth for position state; strategies should use `self.portfolio.is_flat(iid)` for entry-gate checks and `self.cache.positions_open(strategy_id=self.id)` for enumeration. SL strategies (S2/S3/S8/demo) still maintain a `_positions: dict[str, float]` shadow dict initialised in `__init__` and written optimistically at `submit_order` time, then cleaned at `_close_position` time. N-13 fix (commit `60aac0d`) adds rejection-path cleanup for the shadow dict, but the shadow dict ITSELF is architectural debt that this task removes.

**Proposed migration steps per strategy (design only — backtest sign-off required before any code):**

1. Replace `if canon not in self._positions` (entry gate at e.g. `MacheteV8b_NT.py:759`) with `if self.portfolio.is_flat(inst_id)`. Confirm `is_flat` semantics under HEDGE mode (returns False when any LONG or SHORT side has qty > 0 — matches the intent).
2. Replace `entry = self._positions[canon]` (exit-condition lookups e.g. `MacheteV8b_NT.py:672`) with metadata lookup via `PositionMetadataMixin.iter_open_positions` or `get_open_position_for(inst_id)`. The metadata overlay stores `entry_price` via the strategy's `_EntryMeta(canon=canon, entry_price=price)`, attached at fill time.
3. Replace `len(self._positions)` capacity checks (e.g. `MacheteV8b_NT.py:768` `if len(self._positions) < self.cfg.max_open_trades`) with `open_position_count()` from the mixin (reads NT cache).
4. Remove all `self._positions[canon] = ...` and `self._positions.pop(canon, ...)` write/delete sites.
5. Remove the optimistic post-submit write at `_open_position` end (e.g. `MacheteV8b_NT.py:1099`). Re-entry protection during the in-flight window becomes the `_pending_entry_ctx` (which is canon-aware via `_EntryMeta.canon`) — write a small helper `has_pending_entry_for(canon)` that scans `_pending_entry_ctx.values()`.
6. Once `_positions` is gone from a strategy, `_cleanup_rejected_entry_position` in `shared/fill_handlers.py` becomes a no-op for that strategy (defensive `getattr(strategy, "_positions", None)` returns None). When all strategies have migrated, the helper can be removed entirely.

**Why it's not a quick fix:**

- Touches the entry-gate, exit-condition, and capacity-check paths — the hot path for every signal.
- `_positions[canon]` is also read at exit-condition sites like the deadfish exit (`ZvwapStrategy_NT.py:454-466`) and profit exit (`:469-475`). Need to verify the metadata overlay carries the equivalent state and the lookup latency is acceptable.
- HEDGE-mode behaviour: confirm `portfolio.is_flat(iid)` returns the correct sign under HEDGE mode (Binance Futures can carry simultaneous LONG and SHORT). Verify against `portfolio/portfolio.pyx:1640` reference cited in the mixin doc.
- Per the "backtest before indicator/logic swaps" feedback rule: this changes the entry gate evaluation order, which can alter signal timing on edge bars. Need a per-strategy backtest run with ≥95% reproducibility before swapping the live path.

**Acceptance criteria when this lands:**

- Backtest diff ≤5% on each migrated strategy's WF metrics vs current shadow-dict version.
- `grep -n "self\._positions\b" Nautilus_Strategies/strategies/` returns zero hits in S2/S3/S8/demo (and S7 if scoped in).
- The N-13 cleanup helper `_cleanup_rejected_entry_position` in `shared/fill_handlers.py` is no longer triggered (verify via logs — no `[N-13] cleared stuck _positions[...]` lines).
- HEDGE-mode E2E test: simultaneous LONG+SHORT positions on same instrument tracked correctly via NT cache.

---
