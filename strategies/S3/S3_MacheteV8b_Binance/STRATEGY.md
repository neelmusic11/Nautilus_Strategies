# SL-05 MacheteV8b — Strategy Reference

Last updated: 2026-07-26

---

## 0. Operational Status

- Slot: **S3**; container: **`s3-machete-v8b`**; PositionId prefix: **`S3-MACHETE-`**
- Source path: `strategies/S3/S3_MacheteV8b_Binance/`
- Compose overlay: `NT-V3/strategies.d/s3-machete-v8b.yml`
- Account: futures (Binance USDT-M Perps). OMS: `HEDGING`. Long-only.
- Phase status: **Phase C1 port complete + Dynamic Universe applied (2026-05-18)**. Pre-live gates pending (T12 smoke, Gate-3 sign-off).

---

## 1. Overview

**MacheteV8b** is a multi-signal 15m strategy with 1h informative SSL+Ichimoku filter/exit.
Six active buy sub-signals. Entry gate: 1h SSL up-trend AND Ichimoku up_trend AND go_long.
Exit: 1h SSL crossover AND Tenkan/Kijun cross OR close < Kijun. Hard stop -10%.

**Source backtest:** `research_NTC/strategy_league/strategies/MacheteV8b_NT.py`.

**Short-side status:** no S3/MacheteV8b short-side variant is approved for live. The validated Strategy League evidence is the long-only SL-05/MacheteV8b run (`research/strategy_league/BACKTEST_METHODOLOGY.md`, SL-05 rank #2, Sharpe +2.064, 9/9 windows). Repo history also records S3 as long-only in the HEDGING PositionId fix (`fix(S3/machete): mint HEDGING position_id on entry so orders fill + persist`). Short-side research found in this repo applies to S1/S7-style VisionDonchian bear-regime systems, not S3/MacheteV8b.

**Class MRO:** `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../../shared/MIXIN_ORDER.md).

---

## 2. Signal Logic (15m bars + 1h informative)

15m sub-signals (OR logic, default all enabled):

- **quickie**: ADX>30, TEMA9 < BB_mid20, TEMA rising, SMA200 > close
- **scalp**: open < EMA5(low), ADX>30, STOCHF fastK&D < 30, fastK crossed above fastD
- **adx_smas**: ADX>25, SMA3(close) crossed above SMA6(close)
- **awesome_macd**: MACD(12,26,9)>0, AO just crossed above 0
- **gettin_moist**: 3 consecutive green bars, MACD crossed above signal, ROC6 > mean(ROC6,12)
- **hlhb**: RSI10(hl2) crossed above 50, EMA5(close) crossed above EMA10(close), ADX>25

1h filter gate: `sslUp > sslDown AND up_trend > 0 AND go_long > 0`

1h exit gate: `sslDown crossed above sslUp AND (tenkan crossed below kijun OR close < kijun)`

Ichimoku params (1h): conversion=20, base=60, senkou_b_period=120, displacement=30.
SSL params (1h): length=10, ATR(14) Wilder.

---

## 3. Risk controls

| Control | Value / Status |
| --- | --- |
| Hard stop | 10% (`cfg.stoploss`) |
| Daily PnL kill | `daily_kill_threshold = 0.08` |
| Hard-floor | 12% via `shared.hard_floor_stop` |
| G1 BTC SMA | `g1_enabled: false` — universally disabled by operator ruling 2026-07-11; code path remains but is inactive in YAML |
| G9 volume | `min_daily_notional_usdt: 5_000_000` ($5M/day, ~185 symbols) — ON |
| G7 signal sort | `g7_volume_sort: true` — signals sorted by `close × volume` desc per bar |
| Operator pause | NUI pause blocks new entries and drops stale G7 queued entry signals; G7 also revalidates current 1h/gate state before order submission. Exits and protective order management continue while paused. See `TICKET_2026_07_26_PAUSE_G7_ENTRY_GUARD.md`. |
| REG-V11 | `reg_v11_enabled: false` — disabled until BTC 365d 1h backfill + REG-V11 seeding are validated |
| RC1 history | `rc1_enabled: false` — DEFERRED (instrument_listing_dates table not ready) |
| Universe | `universe: []` — dynamic, PG-discovered via `shared/universe_discovery.py` |
| Capacity | Long-only `max_open_trades: 10`; live capacity counts PG-recovered open rows, NT cache positions, in-memory open positions, and pending exits. A pending exit does not free a slot until a confirmed fill closes it. Boot-recovered PG rows are refreshed and released only after PG/cache confirm they are closed. |

**Bug fixed 2026-05-18:** `_sl_on_btc_bar` call site was passing 4 args `(high, low, volume, ts_event)`. Mixin signature takes only `(self, high, low)`. Fixed at `MacheteV8b_NT.py:438`.

---

## 4. Pre-live gates (Gate 3 checklist)

- [ ] T12 smoke: 30-day dry_run replay; trade count within ±5% of SLBT W9
- [ ] Cold-start preload latency logged; within 600s budget
- [ ] `universe: []` (dynamic — PG-discovered); verify non-empty at startup log
- [ ] `initial_equity` baked into `strategy_config.yaml`
- [ ] NUI bridge logs trade open + close events (`nui_strategy_id = s3_machete_v8b_binance_nt`)
- [ ] PG `live_trades` row written on open + close
- [ ] `dry_run: false`

---

## 5. Operations gate

Run through [`strategies/OPS_GATE_CHECKLIST.md`](../../OPS_GATE_CHECKLIST.md) and paste
the signed-off table into the deployment PR description.

---

## 6. Validation log

| Date | Phase | Outcome |
| --- | --- | --- |
| 2026-05-17 | C1 port | Production wiring applied (imports, MRO, bootstrap, event hooks) |
| 2026-05-18 | Dynamic Universe | G9($5M)/G1/G7/REG-V11 code wired; `universe:[]`→PG-discovered; `_sl_on_btc_bar` 4-arg bug fixed |
| 2026-07-17 | Gate config audit | G1 documented as universally disabled; REG-V11 documented disabled in current YAML |
| 2026-07-17 | Capacity drift fix | S3 remains long-only; no S3 short-side validation found. Live entry capacity now fails closed to the 10-long design by seeding open rows from PG and keeping rejected/pending exits counted until confirmed close. |
| 2026-07-26 | Pause/G7 guard | NUI pause now blocks direct entry queueing and drops stale G7 queued signals before order submission; queued signals revalidate current 1h/gate state before opening. |
| _TBD_ | T12 smoke | trade count vs SLBT W9 |
| _TBD_ | Gate 3 | operator sign-off |
