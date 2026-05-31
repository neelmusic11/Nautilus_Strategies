# DemoStrategy — Canonical Strategy Template

> **Status:** reference implementation  
> **Created:** 2026-05-18 after adversarial audit ([STRATEGY_AUDIT_2026_05_18.md](../STRATEGY_AUDIT_2026_05_18.md))  
> **Replaces:** `_template/MyStrategy_NT.py` (outdated — missing SLGateMixin + DailyPnLKillMixin)

## Purpose

`DemoStrategy_NT.py` is the gold-standard template for building new strategies in the NT-V3 fleet. Every functional and wiring pattern is pre-implemented. You **only need to fill in your signal logic** in three methods:

```python
_update_indicators(st, close, high, low, volume)   # update your rolling state
_entry_signal(st, close) -> bool                   # when to buy
_exit_signal(st, close) -> bool                    # when to sell
```

## Architecture overview

```
5-component MRO:
  OrderLifecycleMixin → PositionMetadataMixin → SLGateMixin → DailyPnLKillMixin → Strategy

on_start() canonical sequence (11 steps — do not reorder):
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
  11. _sl_gates_init()                ← ALWAYS LAST

on_bar() canonical sequence:
  write_health → F-A14 anchor → G7 flush → route BTC/symbol →
  _process_bar: update_indicators → sl_observe_close → warmup guard →
  stop check → exit signal → G1 → G9 → daily_kill → SLGateMixin extended →
  RC1 → capacity → entry signal → size with _sl_size_mult → submit
```

## Gate stack (all pre-wired)

| Gate | Config field | Default | Provided by |
|------|-------------|---------|-------------|
| G1 BTC regime | `g1_enabled` | `true` | per-strategy `_g1_ok()` |
| G2 Funding | `g2_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| G7 Volume sort | `g7_volume_sort` | `true` | per-strategy `_flush_signal_queue()` |
| G9 Volume filter | `g9_enabled` | `true` | per-strategy `_g9_ok()` |
| G9-LIQ | `g9_liq_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| RC1 History age | `rc1_enabled` | `false` | per-strategy `_rc1_ok()` |
| REG-V11 scaler | `reg_v11_enabled` | `true` | `SLGateMixin._sl_size_mult()` |
| S13 EMA level | `s13_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| S14 EMA slope | `s14_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| VSCORE scaler | `vscore_enabled` | `false` | `SLGateMixin._sl_size_mult()` |
| GAMMA | `gamma_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` (stub) |
| G2-HO carry | `g2_ho_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| G-VWAP macro | `gvwap_macro_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| G-VWAP dev | `gvwap_dev_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| G-VWAP width | `gvwap_width_enabled` | `false` | `SLGateMixin._sl_entry_blocked()` |
| Daily PnL kill | `daily_kill_threshold` | `0.08` | `DailyPnLKillMixin` |
| Hard floor | `hard_floor_pct` | `0.12` | `hard_floor_stop.py` (via SDK) |

## Creating a new strategy from this template

1. Copy this directory: `cp -r demo_strategy/ SX/SX_YourName_Binance/`
2. Rename files: `DemoStrategy_NT.py → YourStrategy_NT.py`
3. Rename class, config class, `_EntryMeta` to match your strategy name
4. Update all `DEMO` log prefixes to your strategy tag
5. Set `position_id_prefix: "SX-YOURNAME-"` — must be unique per slot
6. Set `nui_strategy_id: "sx_yourname_binance_nt"` — unique per slot
7. Add your signal parameters to the `# YOUR SIGNAL PARAMS` section
8. Implement `_update_indicators`, `_entry_signal`, `_exit_signal`
9. Add your indicator fields to `_SymState`
10. Add your entry metadata fields to `_EntryMeta`
11. Set `timeframe` and calibrate `min_daily_notional_usdt` for that TF
12. Run `pytest strategies/shared/tests/` to verify MRO and shared modules

## Fleet status (see FLEET_AUDIT_COMPLETE_2026_05_18.md for full detail)

> **Pass 4 cross-check (2026-05-19):** N-05 and N-15 refuted; N-04 revised to HIGH (silent); N-06 revised to MEDIUM (no-op stub); N-07 scope expanded to S2/S3/S8; N-02 gains G9 gate gap. Tables below reflect verified state.

### Fixed 2026-05-18 (applied to S2/S3/S7/S8)

- **D-01:** `g2_thresholds: dict = field(default_factory=dict)` → `{}` in S2/S3/S8 config classes (msgspec.Struct does not support `field()`; stores descriptor instead of dict)
- **D-02:** `_daily_pnl_kill_check_reset()` + `_daily_pnl_kill_blocks_entry()` wired into `on_bar()` and entry path of S2/S3/S7/S8 — daily kill switch was completely inactive since deployment

### CRITICAL — fix before next live session

| ID | Strategy | File:Line | Issue |
|----|----------|-----------|-------|
| N-01 | S3 | `MacheteV8b_NT.py:732` | `st.prev_ao` never updated in live `_process_15m()` — `awesome_macd` signal permanently blocked. Fix must go AFTER `_sig_awesome_macd()` call at L732, not at AO computation L579. |
| N-02 | S7 | `VisionDonchianChand_NT.py:1482` | G7 `_flush_signal_queue()` bypasses `_daily_pnl_kill_blocks_entry()`, `_sl_entry_blocked()`, AND G9 volume gate — all three present in direct path (L910-930, L1003-1026) but absent from flush loop |
| N-03 | S6 | `AdaptiveTrendV11_NT.py:3295` | `{symbol}` in f-string but parameter is `sym` — NameError on live exit when LOT_SIZE rounding fails; no surrounding try/except |

### HIGH — fix before next live session or before enabling affected features

| ID | Strategy | File:Line | Issue |
|----|----------|-----------|-------|
| N-04 | S6 | `AdaptiveTrendV11_NT.py:3288` | `entry_price` undefined — silently caught by bare `except Exception:` at L3290; `ref_price` always 0.0; fix with `meta.entry_price` (meta retrieved at L3234). Fix together with N-03. |
| N-07 | S2/S3/S8 | L361 / L362 / L255 | `filter_by_rc1("", ...)` hardcoded empty DSN in all three strategies — RC1 gate silently skipped (fail-open) when `rc1_enabled: true`. Fix: add `read_pg_dsn` to local import and call `filter_by_rc1(read_pg_dsn(), ...)` |
| N-08 | S11 | `Newstrategy4dcaCTL_NT_Futures.py:534` | Universe hardcoded from `core/config.py`, ignores PG catalogue updates |
| N-09 | S11 | `Newstrategy4dcaCTL_NT_Futures.py:716` | No per-symbol DCA max-fills guard — only global `max_open_trades` check |
| A-01 | S8 | `ElliotV5HO_5m_NT.py:3` | Deployed from wrong source (5m vs 30m) — ⛔ warning active in docstring |
| A-02 | Fleet | multiple | G1/G9 have 4+ independent implementations with diverging semantics |
| A-03 | S1/S6/S11 | class def | Missing SLGateMixin + DailyPnLKillMixin |

### MEDIUM

| ID | Strategy | File:Line | Issue |
|----|----------|-----------|-------|
| N-06 | S2 | `sl_gate_mixin.py:567` | `_sl_observe_close()` is a **no-op stub** (empty body) — VSCORE reads `st.closes` from strategy's own state directly; question is whether `_S5m.closes` is populated in live `_process_5m()` |
| N-11 | S8 | `ElliotV5HO_5m_NT.py:543` | `_positions[canon]` set after `submit_order()` — if `make_qty()` raises, symbol never entered into tracking dict; BUG-3 guard partially compensates but root cause remains |
| N-12 | S2/S8 | L393+L485 / L295+L388 | `get_strategy_equity()` called twice per bar — violates single-snapshot mixin contract |
| N-10 | S3 | `MacheteV8b_NT.py:402` | `_sl_gates_init()` called after preload — BTC ATR/SMA history underseeded for first REG-V11 calculation |
| N-13 | S3 | `MacheteV8b_NT.py:748` | BUG-3 pattern: NT cache check and `_positions` update not atomic — race condition under cache lag |
| N-14 | S11 | `Newstrategy4dcaCTL_NT_Futures.py:519` | NUI log hardcodes "NT Spot" for Futures strategy — 1-line string fix |
| N-16 | S1-V1.2 | class | 95% code duplication with V1C — manual port required for any V1C bug fixes |

### Refuted (do not fix)

| ID | Strategy | Refutation |
|----|----------|-----------|
| ~~N-05~~ | S1-V1.2 | `_bear_day_count += 1` IS at L1057; `_shorts_unlocked` IS set at L1059-1060; warmup seeds at L1221. Short-leg functional. |
| ~~N-15~~ | S6 | `sym == "BTC"` guard at L2139 is intentional — `_calibrate()` requires BTC data (L1256); regime shared across all symbols after computation. |

### Structural — Phase R1/R2/R4 roadmap

- Standard gate fields missing from S1/S6/S11 configs — Phase R1
- gvwap fields missing from S2/S3/S8 configs — Phase R1
- N-10: S3 `_sl_gates_init()` called after preload — Phase R1 reorder
- N-11: S8 qty=0 tracking desync — Phase R1
- N-14: S11 NUI log says "NT Spot" for Futures strategy — Phase R1 (1-line fix)
- G1/G9/RC1 → SLGateMixin — Phase R2
- PreloadMixin — Phase R2
- `_fetch_bnb_burn_status` → `boot_checks.py` — Phase R2
- Retrofit S1/S6/S11 to 4-mixin tier — Phase R4 (WF-gated)
