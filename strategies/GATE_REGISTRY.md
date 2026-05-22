# Gate Registry — Canonical Schema for the NT-V3 Strategy Fleet

**Last updated:** 2026-05-22 (A1.T5 / AUD-036)
**Status:** authoritative — every strategy YAML must list every gate in this registry. Where a gate is unwired in a given strategy, the YAML key is informational only. **CI-enforced** by `NT-V3/tests/test_w_gate_registry_uniformity.py` (A1.T5) — a missing canonical toggle now fails CI on the offending YAML.

---

## Why this exists

Two layers must align for a gate to take effect inside a running strategy:

1. **Config CLASS** — the `msgspec.Struct(frozen=True)` field. Defines what attributes the strategy can read (`self.cfg.g1_enabled`).
2. **YAML key** — provides a value that overrides the class default at runtime.

**As of W1.T1 / AUD-035 (2026-05-21):** every Config class declares `forbid_unknown_fields=True` alongside `frozen=True`, so `msgspec.Struct` now **raises `msgspec.ValidationError` on unknown YAML keys** with the offending key named in the error message — replacing the prior silent-drop behaviour. This is enforced fleet-wide by `tests/test_forbid_unknown_fields_coverage.py` and exercised end-to-end by `tests/test_yaml_typo_loud_fail.py`. A YAML key without a matching Config field now fails strategy boot loudly. A Config field without a YAML key still uses its default. A Config field the strategy code never reads is still inert.

The registry guarantees a **uniform menu of gates** across every strategy. Operators can read any strategy's YAML and see the full set of available knobs. Each strategy's "wired status" column below documents whether the gate is actually consulted by that strategy's code.

---

## Canonical gate stack (15 toggles + 2 risk thresholds + supporting params)

> **AUD-036 reconciliation (2026-05-22):** the prior "16 toggles" header double-counted `upnl_stream_enabled` — that key is a UI streaming toggle, NOT a gate, and is intentionally absent from this table. The verified canonical gate count is **15**, enforced by `tests/test_w_gate_registry_uniformity.py` (A1.T5). Pre-A1.T5 state: S5 declared only 11 of 15 gate toggles and S4 declared 14 of 15; the 5-key A1.T5 backfill (`g7_volume_sort` to both, plus `gvwap_macro/dev/width_enabled` to S5) brings every production YAML to the canonical 15.

| Gate | Field | Default | What it does | Consumer |
|------|-------|---------|--------------|----------|
| **G1** | `g1_enabled` | `false` | BTC SMA-200d regime entry block (no longs in bear) | `SLGateMixin._sl_entry_blocked` + strategy direct-path checks |
| **G2** | `g2_enabled` | `false` | Funding-rate crowding block (long when funding ≥ 99th pct, short when ≤ 1st pct) | `SLGateMixin._sl_g2_ok` |
| **G9** | `g9_enabled` | `true` | Volume-universe filter (avg daily notional ≥ `min_daily_notional_usdt`) | `SLGateMixin._sl_g9_*` + strategy `_passes_volume_gate` |
| **G9-LIQ** | `g9_liq_enabled` | `false` | Per-entry intraday liquidity gate (stake × multiplier vs current bar notional) | `SLGateMixin._sl_g9_liq_ok` |
| **G7** | `g7_volume_sort` | `false` | Defer entry signals to next bar boundary, then flush sorted by volume desc (gives liquid breakouts slot priority) | strategy `_flush_signal_queue` |
| **RC1** | `rc1_enabled` | `false` | Minimum listing-history filter (requires `min_history_months`); excludes new tokens with no IS data | `filter_by_rc1` at on_start |
| **REG-V11** | `reg_v11_enabled` | `false` | 4-state BTC regime (trend × vol) size scaler. Bull+stable → 3×, bear+chaotic → 0× | `SLGateMixin._sl_regime_state` |
| **S13** | `s13_enabled` | `false` | BTC EMA-200 soft suppress (block longs when BTC < EMA200 by ≥ threshold) | `SLGateMixin._sl_s13_ok` |
| **S14** | `s14_enabled` | `false` | BTC EMA-200 slope suppress (variant of S13 — slope-based) | `SLGateMixin._sl_s14_ok` |
| **VSCORE** | `vscore_enabled` | `false` | Per-symbol realised-vol size scaler (down-weight high-vol names) | `SLGateMixin._sl_vscore` |
| **GAMMA** | `gamma_enabled` | `false` | IS-Sharpe per-symbol gate (stub — not active in production) | `SLGateMixin` (skeleton only) |
| **G2-HO** | `g2_ho_enabled` | `false` | Carry-based size scaler (uses funding contract pre-computed thresholds) | `SLGateMixin._sl_g2_ho_mult` |
| **G-VWAP macro** | `gvwap_macro_enabled` | `false` | BTC session VWAP slope as macro filter (block longs when BTC VWAP slope ≤ 0) | `SLGateMixin._sl_gvwap_*` |
| **G-VWAP dev** | `gvwap_dev_enabled` | `false` | Symbol VWAP deviation minimum (require breakout above VWAP band) | `SLGateMixin._sl_gvwap_*` |
| **G-VWAP width** | `gvwap_width_enabled` | `false` | VWAP band width gate (block entries when band collapses) | `SLGateMixin._sl_gvwap_*` |

**Supporting params (must be set for the gate that uses them):**

| Field | Default | Used by |
|-------|---------|---------|
| `btc_sma_bars` | `4800` | G1 (200 days × 24 bars/day) |
| `min_history_months` | `0` | RC1 (e.g. 12 for HOLDOUT period) |
| `min_daily_notional_usdt` | `1_000_000.0` | G9 |
| `volume_lookback_days` | `30` | G9 |
| `g2_thresholds` | `{}` | G2, G2-HO (frozen msgspec.Struct — use `{}` default, NOT `field(default_factory=dict)`) |
| `g2_fail_mode` | `"closed"` | G2 (`"closed"` blocks on funding lookup failure; `"open"` allows) |

**Risk thresholds (always present, always read):**

| Field | Default | What it does |
|-------|---------|--------------|
| `daily_kill_threshold` | `0.08` | -8 % daily PnL drawdown → block all new entries for the rest of the UTC day |
| `hard_floor_pct` | `0.12` | -12 % per-position catastrophic floor → emergency exit regardless of indicator state |

---

## Per-strategy wired-status matrix

`live` = strategy code reads the toggle and the gate logic fires.
`unwired` = field present in class/YAML for schema uniformity but never read by this strategy (no-op).
`hardcoded` = the strategy has its own implementation of an equivalent gate, independent of the toggle.

| Gate | demo | S1-V1C | S1-V1.2 | S2 | S3 | S4 | S5 | S6 | S7 | S8 | S11-spot | S11-fut |
|------|:----:|:------:|:-------:|:--:|:--:|:--:|:--:|:--:|:--:|:--:|:--------:|:-------:|
| g1_enabled | live | hardcoded* | hardcoded* | live | live | unwired† | unwired† | unwired | live | live | live | unwired |
| g2_enabled | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| g9_enabled | live | hardcoded* | hardcoded* | live | live | unwired† | unwired† | unwired | live | live | live | unwired |
| g9_liq_enabled | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| g7_volume_sort | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| rc1_enabled | live | live | live | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| reg_v11_enabled | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| s13_enabled | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| s14_enabled | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| vscore_enabled | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| gamma_enabled | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| g2_ho_enabled | live | unwired | unwired | live | live | unwired† | unwired† | unwired | live | live | unwired | unwired |
| gvwap_macro_enabled | live | unwired | unwired | unwired | unwired | unwired† | unwired† | unwired | live | unwired | unwired | unwired |
| gvwap_dev_enabled | live | unwired | unwired | unwired | unwired | unwired† | unwired† | unwired | live | unwired | unwired | unwired |
| gvwap_width_enabled | live | unwired | unwired | unwired | unwired | unwired† | unwired† | unwired | live | unwired | unwired | unwired |
| daily_kill_threshold | live | unwired | unwired | live | live | live | live | unwired | live | live | unwired | unwired |
| hard_floor_pct | live | unwired | unwired | live | live | live | live | unwired | live | live | unwired | unwired |

\* **hardcoded** notes:
- **S1-V1C / S1-V1.2 G1:** the V1 family implements its own BTC SMA-200d regime gate inline via `_btc_is_bull` rather than through `SLGateMixin`. Adding `g1_enabled: false` to a V1 YAML has no effect on the inline gate.
- **S1-V1C / S1-V1.2 G9:** the V1 family computes its own rolling/monthly volume universe via `g9_mode` and `min_daily_notional_usdt`. The `g9_enabled` boolean is not consulted.

† **A1.T5 backfill — S4 / S5 columns added 2026-05-22.** Both strategies inherit `SLGateMixin` so the gate methods exist on `self`, but per-gate **call-site classification (live vs unwired)** for S4 and S5 is deferred to **A1.T6** (mixin MRO + signature snapshot — canonical plan §4.2.3). The current `unwired†` markings are the safe default until A1.T6 audits each gate's call sites; some cells will likely flip to `live` after that audit. `daily_kill_threshold` and `hard_floor_pct` are marked `live` for S4/S5 because both strategies use `DailyPnLKillMixin`-equivalent inline logic.

---

## Adding a new strategy

1. Copy `demo_strategy/strategy_config.yaml`. Its GATE_STACK section is the canonical menu.
2. Copy the SLBT gate-stack block from `demo_strategy/DemoStrategy_NT.py` (DemoStrategyConfig L155-211) into your new strategy's `Config` class — all 16 toggles + risk thresholds.
3. Wire the gates your strategy actually uses by adding `SLGateMixin` to the MRO (mixin chain) and following the call patterns in S2/S3/S7/S8 (`_sl_entry_blocked`, `_sl_size_mult`, `_sl_on_btc_bar`, etc.).
4. Update this registry's matrix: add a column for your strategy and mark each gate `live`/`unwired`/`hardcoded`.
5. Update `MIXIN_ORDER.md` (forthcoming) if you introduce a new mixin combination.

## Adding a new gate to the canonical schema

1. Land the gate logic in `shared/sl_gate_mixin.py`.
2. Add the `*_enabled` field and any supporting params to **every** Config class (defaulting `False`).
3. Add the YAML key to **every** strategy YAML in the same GATE_STACK position with `false` default and a one-line comment.
4. Update this registry's gate table + add the column to the matrix above.
5. Update `demo_strategy/strategy_config.yaml` and `demo_strategy/DemoStrategy_NT.py` as the reference implementation.

## Why "unwired but present" is the standard

- **Operator UX:** every YAML reads the same — `grep -c '_enabled' strategy_config.yaml` returns the same count for every strategy. Operators don't have to ask "does this strategy have this gate?"
- **NUI dashboard:** NUI introspects the strategy's Config class to enumerate toggles. Uniform schema → uniform dashboard.
- **Retrofit safety:** when a future PR wires an `unwired` gate into a strategy (e.g., by adding SLGateMixin to its MRO), the toggle is already in YAML + class. Zero config-deployment lag, no breaking change.
- **Schema drift detection:** a single missing field becomes obvious instead of getting buried in per-strategy YAML divergence.
