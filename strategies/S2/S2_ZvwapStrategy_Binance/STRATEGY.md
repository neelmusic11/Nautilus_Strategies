# SL-06 ZvwapStrategy — Strategy Reference

Last updated: 2026-05-17

---

## 0. Operational Status

- Slot: **S2**; container: **`s2-zvwap-strategy`**; PositionId prefix: **`S2-ZVWAP-`**
- Source path: `strategies/S2/S2_ZvwapStrategy_Binance/`
- Compose overlay: `NT-V3/strategies.d/s2-zvwap-strategy.yml`
- Account: futures (Binance USDT-M Perps). OMS: `HEDGING`. Long-only.
- Phase status: **Phase C1 port complete**. Pre-live gates pending (T12 smoke, Gate-3 sign-off).

---

## 1. Overview

**ZvwapStrategy** is a ZVWAP z-score dip-buy with CTI + RSI filters and a deadfish exit guard.
Three OR-logic entry signals (zvwap, zvwap2, zvwap_pricedown). 5m bars.

**Source backtest:** `research_NTC/strategy_league/strategies/ZvwapStrategy_NT.py`.

**Class MRO:** `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../../shared/MIXIN_ORDER.md).

---

## 2. Signal Logic (5m bars)

ZVWAP z-score: `(mean_close_14 - vwap) / std_close` over 14 bars.

Three OR-logic entry signals:

- **zvwap**: `close < zvwap_line AND tcp_percent_4 > 0.04 AND CTI(20) < -0.087 AND rsi < 35 AND rsi_84 < 60 AND rsi_112 < 60 AND deadfish == 0`
- **zvwap2**: `prev_zvwap <= -0.5 AND zvwap crossed above 0 AND EMA13 > EMA55 AND close < vwap_line`
- **zvwap_pricedown**: `close < vwap_line AND tcp_percent_4 > 0.065 AND CTI < -0.8 AND rsi < 35 AND rsi_84 < 60 AND rsi_112 < 60 AND tcp_percent_72 < 0.45`

Exit: hard stop at -39%; deadfish guard (loss > 10.9% while deadfish active); custom exit (profit > 5% AND rsi < 42 AND CMF < -0.4).

---

## 3. Risk controls

| Control | Default |
| --- | --- |
| Hard stop | 39% (`cfg.stoploss`) |
| Deadfish exit | profit < -10.9% while deadfish active |
| Custom exit | profit > 5% AND rsi < 42 AND CMF < -0.4 |
| Daily PnL kill | `daily_kill_threshold = 0.08` |
| Hard-floor | 12% via `shared.hard_floor_stop` |
| SLGate stack | all OFF by default |

---

## 4. Pre-live gates (Gate 3 checklist)

- [ ] T12 smoke: 30-day dry_run replay; trade count within ±5% of SLBT W9
- [ ] Cold-start preload latency logged; within 600s budget
- [ ] `universe` baked into `strategy_config.yaml`
- [ ] `initial_equity` baked into `strategy_config.yaml`
- [ ] NUI bridge logs trade open + close events (`nui_strategy_id = s2_zvwap_binance_nt`)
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
| _TBD_ | T12 smoke | trade count vs SLBT W9 |
| _TBD_ | Gate 3 | operator sign-off |
