# SL-04 ElliotV5HO-5m — Strategy Reference

Last updated: 2026-07-17

---

## 0. Operational Status

- Slot: **S8**; container: **`s8-elliotv5ho-5m`**; PositionId prefix: **`S8-ELLIOT-`**
- Source path: `strategies/S8/S8_ElliotV5HO_5m_Binance/`
- Compose overlay: `NT-V3/strategies.d/s8-elliotv5ho-5m.yml`
- Account: futures (Binance USDT-M Perps). OMS: `HEDGING`. Long-only.
- Phase status: **Phase C1 port complete + Dynamic Universe applied (2026-05-18)**. Pre-live gates pending (T12 smoke, Gate-3 sign-off).
- Note: This is the **5m original** (pure 5m EWO). The 30m Neel variant (with dynamic `low_offset_dyn` + 1h trend filter) is in slot S5.

---

## 1. Overview

**ElliotV5HO-5m** is an EWO (Elliott Wave Oscillator) dip-buy with EMA offset, Freqtrade ROI table, and trailing profit stop.
Two entry paths (Entry 1: EWO high, Entry 2: EWO low / deep capitulation). Trailing stop activates at +3% profit.

Look-ahead audit: **DISMISSED** (2026-05-17). NT port uses only 5m closed bars; the 1h informative declared in the Freqtrade source is NOT used in NT entry/exit logic. See `SL_DRIFT_FIX_LOG_2026-04-09.md`.

**Source backtest:** `research_NTC/strategy_league/strategies/ElliotV5HO_NT.py`.

**Class MRO:** `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../../shared/MIXIN_ORDER.md).

---

## 2. Signal Logic (5m bars)

EWO = `(EMA(50) - EMA(200)) / close × 100`

Entry signals:

- **Entry 1**: `close < EMA(17) × 0.978 AND EWO > 3.34 AND RSI(14) < 60`
- **Entry 2**: `close < EMA(17) × 0.978 AND EWO < -17.457`

Exit:

- Signal exit: `close > EMA(39) × 1.011`
- Hard stop: -18.9% from entry
- ROI table: `{0: 21.5%, 40: 13.2%, 87: 8.6%, 201: 3.0%}` by minutes held; skipped while a buy signal is live when `ignore_roi_if_buy_signal: true`
- Trailing: activates at +3% profit, trails at 0.5%

---

## 3. Risk controls

| Control | Value / Status |
| --- | --- |
| Hard stop | 18.9% (`cfg.stoploss`) |
| ROI tier exits | `cfg.roi_*` = 21.5 / 13.2 / 8.6 / 3.0% at 0 / 40 / 87 / 201 minutes |
| Trailing stop | +3% activate, 0.5% trail |
| Daily PnL kill | `daily_kill_threshold = 0.08` |
| Hard-floor | 12% via `shared.hard_floor_stop` |
| G1 BTC SMA | `g1_enabled: false` — universally disabled by operator ruling; code path remains but is inactive in YAML |
| G9 volume | `min_daily_notional_usdt: 5_000_000` ($5M/day, ~185 symbols) — ON |
| G7 signal sort | `g7_volume_sort: true` — signals sorted by `close × volume` desc per bar; also updates `self._peak[sym]` when executing from queue |
| REG-V11 | `reg_v11_enabled: false` — disabled until BTC 365d 1h backfill + REG-V11 seeding are validated |
| RC1 history | `rc1_enabled: false` — DEFERRED (instrument_listing_dates table not ready) |
| Universe | `universe: []` — dynamic, PG-discovered via `shared/universe_discovery.py` |

### 3.1 ROI Exit Evidence

- Live strategy code defines the Freqtrade ROI table in `ElliotV5HO_5m_NT.py`: `roi_0=0.215`, `roi_40=0.132`, `roi_87=0.086`, `roi_201=0.03`, with `ignore_roi_if_buy_signal=True`.
- The live exit path checks the ROI threshold after hard/custom stop handling and before later bookkeeping/signal handling; matching positions close with `reason="roi"`.
- Decision evidence is commit `c664dc2` on 2026-06-14: "faithful freqtrade port -- ROI table + gated custom-SL". The commit message records the operator decision to keep S8 as the faithful plain-5m variant, add Freqtrade `minimal_roi {0:0.215,40:0.132,87:0.086,201:0.03}`, and notes "Re-backtest: ROI near-neutral (faithfulness fix); per-window mean OOS ~1.5 Sharpe, HOLDOUT 1.28."
- The older `research/strategy_league/logs/SL-04_ElliotV5HO.md` and `strategies/strategy_league/ElliotV5HO_NT.py` are stale for this decision: they document the earlier missing-ROI/wrong-source state rather than the 2026-06-14 live S8 correction.

**Bug fixed 2026-05-18:** `_sl_on_btc_bar` call site was passing 4 args `(high, low, volume, ts_event)`. Mixin signature takes only `(self, high, low)`. Fixed at `ElliotV5HO_5m_NT.py:307`.

---

## 4. Pre-live gates (Gate 3 checklist)

- [ ] T12 smoke: 30-day dry_run replay; trade count within ±5% of SLBT W9
- [ ] Cold-start preload latency logged; within 600s budget
- [ ] `universe: []` (dynamic — PG-discovered); verify non-empty at startup log
- [ ] `initial_equity` baked into `strategy_config.yaml`
- [ ] NUI bridge logs trade open + close events (`nui_strategy_id = s8_elliotv5ho_5m_binance_nt`)
- [ ] PG `live_trades` row written on open + close
- [ ] Trailing stop behaviour smoke-validated (NT native trailing vs soft in-bar)
- [ ] `dry_run: false`

---

## 5. Operations gate

Run through [`strategies/OPS_GATE_CHECKLIST.md`](../../OPS_GATE_CHECKLIST.md) and paste
the signed-off table into the deployment PR description.

---

## 6. Validation log

| Date | Phase | Outcome |
| --- | --- | --- |
| 2026-05-17 | C1 port | Production wiring applied; look-ahead audit DISMISSED |
| 2026-05-18 | Dynamic Universe | G9($5M)/G1/G7/REG-V11 code wired; `universe:[]`→PG-discovered; `_sl_on_btc_bar` 4-arg bug fixed; `_peak[sym]` updated in `_flush_signal_queue` |
| 2026-06-14 | Faithful 5m correction | ROI table and gated custom-SL added by commit `c664dc2`; ROI re-backtest recorded as near-neutral with per-window mean OOS ~1.5 Sharpe and HOLDOUT 1.28 |
| 2026-07-17 | Gate config audit | G1 documented as universally disabled; REG-V11 documented disabled in current YAML |
| _TBD_ | T12 smoke | trade count vs SLBT W9 |
| _TBD_ | Gate 3 | operator sign-off |
