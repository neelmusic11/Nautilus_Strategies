# SL-16 VisionDonchianChand — Strategy Reference

Last updated: 2026-05-18

---

## 0. Operational Status

- Slot: **S7**; container: **`s7-visiondonchand`**; PositionId prefix: **`S7-VDC-`**
- Source path: `strategies/S7/S7_VisionDonchianChand_Binance/`
- Compose overlay: `NT-V3/strategies.d/s7-visiondonchand.yml`
- Account: futures (Binance USDT-M Perps). OMS: `HEDGING`. **Bidirectional** (long bull + short bear).
- Phase status: **Phase C1 port complete + Dynamic Universe applied (2026-05-18)**. Pre-live gates pending (T12 smoke, Gate-3 sign-off).

---

## 1. Overview

**VisionDonchianChand** is the Chandelier-stop variant of VisionDonchian V1.2. Long-only in bull regimes (A/B); short-only in bear regimes (C/D). The Chandelier variant uses a rolling-low anchor (22 bars) + ATR×3.0 cushion for short stop tracking, vs the all-time trough used in the base V1.2.

Regime detection: BTC SMA200 (4800 1h bars). Bear confirmed after `bear_persist_days = 14` consecutive bear days.

**Source backtest:** `research_NTC/strategy_league/strategies/VisionDonchianV12BidirChand_SLBT.py`.

**Class MRO:** `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../../shared/MIXIN_ORDER.md).

---

## 2. Signal Logic (1h bars)

Long entry (bull regimes A/B): `close[t] > max(close[t-N..t-1])` where `N = donchian_n = 1200`.

Short entry (bear regimes C/D): `close[t] < min(close[t-N..t-1])` where `N = short_donchian_n = 1200`.

Long exit: `close < dc_mid OR close <= peak × (1 - atr_trail)` where `atr_trail = ATR(72) × 3.5`.

Short exit (Chandelier): `close >= rolling_low(22) + ATR(72) × 3.0`.

Regime leverage:

- State A (Bull+Stable): 3.0× long
- State B (Bull+Chaotic): 1.5× long
- State C (Bear+Stable): 1.5× short
- State D (Bear+Chaotic): 3.0× short

---

## 3. Risk controls

| Control | Value / Status |
| --- | --- |
| Long hard stop | 20% from entry (`cfg.stoploss`) |
| Short hard stop | 20% from entry (`cfg.short_stoploss`) |
| Chandelier stop | rolling_low(22) + ATR(72)×3.0 |
| Bear persist filter | 14 days before shorts unlocked |
| Daily PnL kill | `daily_kill_threshold = 0.08` |
| Hard-floor | 12% via `shared.hard_floor_stop` |
| G1 BTC SMA | `g1_enabled: true` — ON by default (`VisionDonchianChand_NT.py:229`) |
| G9 volume | `min_daily_notional_usdt: 2_000_000` ($2M/day, ~291 symbols) — ON |
| G7 signal sort | `g7_volume_sort: true` — signals sorted by raw base-currency volume `v` desc |
| REG-V11 | `reg_v11_enabled: true` — ON |
| RC1 history | `rc1_enabled: false` — DEFERRED (instrument_listing_dates table not ready) |
| Universe | `universe: []` — dynamic, PG-discovered via `shared/universe_discovery.py` |

**Note:** S7 local `_discover_universe_from_db()` and `_filter_universe_by_history()` methods removed 2026-05-18 — replaced by shared `discover_symbols_from_pg()`.

**Bug fixed 2026-05-18:** `_sl_on_btc_bar` call site was passing 4 args `(high, low, volume, ts_event)`. Mixin signature takes only `(self, high, low)`. Fixed at `VisionDonchianChand_NT.py:856`.

---

## 4. Pre-live gates (Gate 3 checklist)

- [ ] T12 smoke: 30-day dry_run replay; trade count within ±5% of SLBT W9
- [ ] Cold-start preload latency logged; within 600s budget
- [ ] `universe: []` (dynamic — PG-discovered); verify non-empty at startup log
- [ ] `initial_equity` baked into `strategy_config.yaml`
- [ ] NUI bridge logs trade open + close events (`nui_strategy_id = s7_visiondonchand_binance_nt`)
- [ ] PG `live_trades` row written on open + close
- [ ] Short leg validated: bear-period short entries + Chandelier exits reviewed
- [ ] `dry_run: false`

---

## 5. Operations gate

Run through [`strategies/OPS_GATE_CHECKLIST.md`](../../OPS_GATE_CHECKLIST.md) and paste
the signed-off table into the deployment PR description.

---

## 6. Validation log

| Date | Phase | Outcome |
| --- | --- | --- |
| 2026-05-17 | C1 port | Production wiring applied (imports, MRO, bootstrap, super() hooks) |
| 2026-05-18 | Dynamic Universe | G9($2M)/G1/G7/REG-V11 wired; local discover methods removed; `universe:[]`→PG-discovered; `_sl_on_btc_bar` 4-arg bug fixed |
| _TBD_ | T12 smoke | trade count vs SLBT W9 |
| _TBD_ | Gate 3 | operator sign-off |
