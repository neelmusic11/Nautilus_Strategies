# SL-08 RalliV1 — Strategy Reference
_Last updated: 2026-07-26_

---

## 0. Operational Status

- Slot: **S4**; container: **`s4-ralli-v1`**; PositionId prefix: **`S4-RALLI-`**
- Source path: `strategies/S4/S4_RalliV1_Binance/` (slot S4 in the Nautilus_Strategies repo)
- Compose overlay: `NT-V3/strategies.d/s4-ralli-v1.yml` (operator-local; `*.yml.example` in git)
- Account: futures (Binance USDT-M Perps). OMS: `HEDGING`. Long-only.
- Phase status: **Phase C2 port complete, Gate-3 wire-ups inherited from G3 (SL-11) pattern**. Pre-live gates pending (T12 smoke, T14 review). Operator fills `universe`, `initial_equity`, and flips `dry_run: false` at Gate 3.

---

## 1. Overview

**RalliV1** is a 6-condition EWO dip-buy with an HMA50-based exit. The 6 entry sub-signals split into two groups (A: `ema_buy < ema_100`; B: otherwise), each with 3 variants (1: ewo-positive dip, 2: deeper-oversold, 3: macro-capitulation). All entries gate on `4 < RSI(4) < 35`.

**Source backtest:** `research_NTC/strategy_league/strategies/RalliV1_NT.py`. W1=… W3=1 (single window, below significance) / W5=20 / W2=22 — sample-size caveat applies per the brief.

**Class MRO**: `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../../shared/MIXIN_ORDER.md) for canonical order + update procedure.

---

## 2. Signal Logic (5m bars)

Indicators per pair:
- `EMA(buy=14)`, `EMA(sell=24)`, `EMA(50)`, `EMA(100)`, `EMA(200)` — 5 EMAs
- `HMA(50)` — exit-A confirmation
- `SMA(9)` — exit-A + Group-A entry gate
- `RSI(14, Wilder)` — entry RSI gate (rsi_buy=60 / rsi_buy_2=45)
- `RSI(4, Wilder)` — universal rsi_fast filter `4 < x < 35`
- `RSI(20, Wilder)` — rsi_slow for exit `rsi_fast > rsi_slow`
- `EWO(50, 200, divisor="low")` — **CRITICAL preservation** per SLBT line 392

No per-pair 1h informative (SLBT docstring says "inf_1h declared but not used").
BTC 1h consumed by SLGateMixin (G1, S13/S14) only.

### Entry rules

Universal pre-filter: `4 < RSI(4) < 35` AND `close < ema_sell * 0.991`.

**Group A** (`ema_buy < ema_100`, requires `sma_9 < ema_buy`):
- **A1**: `close < ema_buy * 0.975` AND `EWO > 2.327` AND `RSI(14) < 45`
- **A2**: `close < ema_buy * 0.955` AND `EWO > -2.327` AND `RSI(14) < 45` AND `RSI(14) < 25`
- **A3**: `close < ema_buy * 0.975` AND `EWO < -20.988`

**Group B** (`ema_buy >= ema_100`):
- **B1**: `close < ema_buy * 0.975` AND `EWO > 2.327` AND `RSI(14) < 60`
- **B2**: `close < ema_buy * 0.955` AND `EWO > -2.327` AND `RSI(14) < 60` AND `RSI(14) < 25`
- **B3**: `close < ema_buy * 0.975` AND `EWO < -20.988`

### Exit rules (priority order)

1. **Stop**: `close <= entry * (1 - stoploss)`; `stoploss = 30%`.
2. **Custom-SL tighten (FIX-SL08-B)**: after `28` 5m-bars (140 min) with profit `< 0.1%`, stop tightens to `0.5%`.
3. **ROI (FIX-SL08-A)** — descending tiers:
   - `bars >= 201 -> 0.0` (breakeven)
   - `bars >= 87 -> 1.8%`
   - `bars >= 40 -> 3.2%`
   - `bars >= 0 -> 4.0%`
4. **Signal exit (with suppress guard)**:
   - Exit A: `hma_50 > ema_100` AND `close > sma_9` AND `close > ema_sell * 0.997` AND `rsi_fast > rsi_slow`
   - Exit B: `close < ema_100` AND `close > ema_sell * 0.991` AND `rsi_fast > rsi_slow`
   - **Suppress guard**: if `RSI(14) < 45` AND `hma_50 > ema_100` -> hold (FT `confirm_trade_exit` pattern).

No trailing stop, no time-exit.

---

## 3. NT-core vs custom indicators

| Indicator | Source | Notes |
|---|---|---|
| EMA(buy/sell/50/100/200) | NT-core `ExponentialMovingAverage` | seeding differs; converges after ~3*period bars (preload covers) |
| HMA(50) | NT-core `HullMovingAverage` | standard |
| SMA(9) | NT-core `SimpleMovingAverage` | standard |
| RSI(14, 4, 20, Wilder) | NT-core `RelativeStrengthIndex(ma_type=WILDER)` | **NT-core RSI returns `[0,1]` not `[0,100]`**; strategy multiplies by 100 at read site so SLBT-scale thresholds keep their meaning |
| EWO low-divisor | `strategies.shared.custom_indicators.EWO` (C0.1.1) | wraps NT-core EMA x2; **divisor='low'** per SLBT line 392 — CRITICAL preservation |

Pure decision functions in `core/decisions.py`:
- `evaluate_entry(...) -> "A1"|"A2"|"A3"|"B1"|"B2"|"B3"|None`
- `evaluate_exit(...) -> "stop"|"custom_sl"|"roi"|"signal"|None`

Reuses `effective_stop` + `roi_should_exit` from SL-11's `signals.py` (same algebraic shape — different config values).

---

## 4. Cold-start preload

Triggered in `on_start()` when `cfg.pg_marketdata_dsn` is set (live/paper) or
when `cfg.preload_end_ts_ns` + `cfg.db_path` are set (backtest point-in-time
replay). Preload window per pair:
- `("BTC", "1h")` — `cfg.btc_sma_bars` (4800) bars for G1 SMA
- `(canon, "5m")` — 200 bars per pair (matches SLBT warmup)

**Live/paper** — `strategies.shared.pg_cold_start_preload.preload_indicators_from_pg`
(PG-primary; reads `cfg.pg_marketdata_dsn` via `PG_MARKETDATA_DSN_FILE` secret).

**Backtest** — `strategies.shared.cold_start_preload.preload_indicators_from_sqlite`
(SQLite point-in-time replay to `cfg.preload_end_ts_ns`).

`verify_all_initialized` fail-fast on missing indicator warmth.

---

## 5. Risk controls

| Control | Default |
|---|---|
| Hard drawdown stop | 30% (`cfg.stoploss`) |
| Custom-SL tighten | -0.5% after 28 bars / profit < 0.1% (FIX-SL08-B) |
| ROI tiers | 4.0 / 3.2 / 1.8 / 0.0 % at 0 / 40 / 87 / 201 bars (FIX-SL08-A) |
| Daily PnL kill | `daily_kill_threshold = 0.08` (live equity via `get_strategy_equity`) |
| Hard-floor (exchange-side) | 12% via `shared.hard_floor_stop` |
| Operator pause | NUI pause blocks new entries before `evaluate_entry()`; exits and protective order management continue while paused. See `TICKET_2026_07_26_PAUSE_ENTRY_GUARD.md`. |
| SLGate stack | G1 disabled universally; G9 + RC1 are ON in current YAML; G2 / S13 / S14 / G9-LIQ / GAMMA / REG-V11 are OFF |
| G-VWAP regime gates | macro / dev / width — all OFF by default (W3 bear-grind fix configurable) |

---

## 6. PositionId prefix

Bound at runtime via `cfg.position_id_prefix = "S4-RALLI-"`. Admitted by `STRATEGY_PREFIX_TOKENS` in `shared/log_truth.py`. NT-internal `RALLIV1` class-name token also admitted (rule a).

---

## 7. Known limitations + deferred items

- **Sample-size caveat**: SL-08 OOS distribution has W3=1 / W5=20 / W2=22 — below the 30-trade significance per Citadel Rule 5. Aggregated W1-W9 result remains the production metric; document any single-window anomaly.
- **RSI [0, 1] compensation**: documented inline at the read site. SL-05 + SL-06 ports will need the same when wired.
- **EWO low-divisor preservation**: CRITICAL — `divisor='low'` is the SL-08-specific variant of EWO. Test `test_build_pair_indicators_uses_low_divisor_ewo` is the regression guard.
- **NT-core EMA / ATR seeding divergence**: within the 95% threshold per backtest-before-swap rule; T12 smoke verifies.
- **Fill-event handlers + on_mark_price**: `on_order_filled`/`rejected`/`canceled`/`expired` dispatch to L2 `fill_handlers`; `on_mark_price` hook deferred (populate `_latest_mark` for live mark-to-market equity inside `get_strategy_equity`).
- **HI-5 fail-safe**: In live mode, `_fetch_bnb_burn_status` raises `NotImplementedError` until a signed Binance HTTP client is wired (Phase 3.1.17 signing-unification epic).
- **Partial-fill recovery**: Minimum-viable order routing has no resubmit logic on REJECTED / EXPIRED.

---

## 8. Pre-live gates (Gate 3 checklist)

### 8.1 Strategy code-correctness

- [ ] `pytest strategies/S4/S4_RalliV1_Binance/tests/` — 281+ green (Phase 3c adds PG-6/PG-8 + L1 hook + pending-state tests; was ~250)
- [ ] T12 smoke: 30-day dry_run replay; trade count within ±5% of SLBT W9
- [ ] Cold-start preload latency logged; within 600s budget
- [ ] Operator-provided `universe` baked into `strategy_config.yaml`
- [ ] Operator-provided `initial_equity` baked into `strategy_config.yaml`
- [ ] Cross-strategy correlation vs existing 4 live strategies + SL-11 ≤ 0.7 (QF-6)
- [ ] Monte Carlo bootstrap 95% Sharpe CI > 0.5 (QF-8)
- [ ] PositionMetadata persists across container restart (synthetic kill test)
- [ ] NUI bridge logs trade open + close events (verify `nui_strategy_id = s4_ralli_v1_binance_nt`)
- [ ] PG `live_trades` row written on open + close
- [ ] `paper_mode: false` AND `dry_run: false`
- [ ] `superpowers:requesting-code-review` skill invoked; sign-off appended below

### 8.2 Phase 3c SLBT-port retrofit (PG-1..PG-9)

Per [`docs/SLBT_GATE3_REMEDIATION_2026-05-15.md`](../../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md) §5.1 SL-08 checklist:

- [x] **PG-1** — cfg fields shipped: `pg_dsn`, `pg_marketdata_dsn`, `nui_display_name`, `nui_version`, `heartbeat_interval_secs`, `allow_bnb_discount`, `settlement_currency`; `S4EntryMetadata` augmented with `direction` + `entry_time_ns` (`41e5fb7`)
- [x] **PG-2** — PG-primary cold-start warmup with SQLite fallback for backtest point-in-time replay (`3e1f1df`)
- [x] **PG-5/PG-7** — L1 event hook dispatch (`on_order_filled`/`rejected`/`canceled`/`expired`) to L2 `fill_handlers` (`a5764f7`)
- [x] **PG-6** — HI-5 BNB-burn preflight + L3 SDK bootstrap (`init_nui_and_pg` + `register_force_exit_callback`) + `_nui_heartbeat` method (`60e9e2a`)
- [x] **PG-8** — Daily-kill threshold uses PG-primary `get_strategy_realized_pnl_today` (durable across container restarts) via `_daily_kill_equity()` helper; `_realized_pnl_tally` removed (`df046e9`)
- [x] **Phase 3b** — `_open_position` / `_close_position` call `register_pending_entry` / `register_pending_exit` before `submit_order`; `_close_position` uses explicit `order_factory.market(reduce_only=True)` (`2cf4e39`)
- [x] **PG-9** — Compose overlay updated: `pg_marketdata_dsn` secret + `PG_MARKETDATA_DSN_FILE` env + healthcheck TTL confirmed 600s (5m × 2) (NT-V3 `HEAD`)
- [ ] **HI-5 fail-safe** — `_fetch_bnb_burn_status` raises `NotImplementedError` in live mode until Phase 3.1.17 signing-unification wires a signed Binance HTTP client. Acknowledge in promotion PR.
- [ ] **HI-8 backtest replay** — SL-08 W9 (2024H2) hard-floor at-bar-close vs at-fill-price ≤5% trade-count drift, ≤0.2 Sharpe drift

---

## 9. Rollback plan

If post-live behaviour degrades (3 consecutive losing days OR NAV drift > 10% from backtest OR stuck-position count > 2):
1. Identify failure via NUI dashboard / health-monitor Telegram.
2. `nt-v3-ack <strategy_id> <alert_id>` to log operator awareness.
3. `docker compose down s4-ralli-v1`.
4. Inspect PG `live_trades` rows for open positions; manual close on Binance if needed.
5. Restart in `paper_mode: true` for 48 hours of diff analysis.
6. Decision: re-port vs shelve.

---

## 10. Validation log

| Date | Phase | Outcome |
|---|---|---|
| 2026-05-15 | C2 port baseline | Phase C2 initial port; ~250 unit tests green |
| 2026-05-17 | Phase 3c retrofit | PG-1 (`41e5fb7`), PG-2 (`3e1f1df`), PG-5+PG-7 (`a5764f7`), PG-6 (`60e9e2a`), PG-8 (`df046e9`), Phase 3b (`2cf4e39`), PG-9 (NT-V3 HEAD); 281/281 SL-08 + shared regression green |
| _TBD_ | C2 T12 smoke | trade count vs SLBT W9 |
| _TBD_ | Gate 3 promotion | operator sign-off |

---

## 11. Operations gate

Run through [`strategies/OPS_GATE_CHECKLIST.md`](../../OPS_GATE_CHECKLIST.md)
and paste the signed-off table into the deployment PR description. All 10
items must pass before live cutover (`paper_mode: false` AND `dry_run: false`).

This is the cross-strategy operations gate — separate from §8 above which
covers SL-08 strategy-specific code correctness. Both gates must pass.

Item highlights for SL-08:
- **Item 1** (48-hour paper soak): 5m bar cadence — soak window covers
  576 5m bars per pair × N universe pairs, so attribution to single
  bars is feasible in post-soak debrief.
- **Item 6** (healthcheck TTL = bar period × 2): SL-08 compose overlay
  ships TTL=600s per PG-9 — verify [`NT-V3/strategies.d/s4-ralli-v1.yml.example`](../../../NT-V3/strategies.d/s4-ralli-v1.yml.example) matches.
- **Item 9** (position-recovery test): SL-08's `on_load` + `PositionMetadataMixin._load_metadata_state` covers `_SymState` indicator-warmth + position metadata restore across container restart.
