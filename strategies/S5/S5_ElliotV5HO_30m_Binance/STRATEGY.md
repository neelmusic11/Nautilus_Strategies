# SL-11 ElliotV5HO_30m — Strategy Reference
_Last updated: 2026-07-26_

---

## 0. Operational Status

- Slot: **S5**; container: **`s5-elliot-v5ho-30m`**; PositionId prefix: **`S5-E5HO30-`**
- Source path: `strategies/S5/S5_ElliotV5HO_30m_Binance/` (slot S5 in the Nautilus_Strategies repo)
- Deployment: strategy containers bind-mount `/home/neelesh/Nautilus_Strategies/strategies` into `/app/strategies`.
- Compose overlay: `NT-V3/strategies.d/s5-elliot-v5ho-30m.yml` (operator-local; `*.yml.example` checked into git).
- Account: futures (Binance USDT-M Perps), OMS: `HEDGING`. Long-only.
- Phase status: **Phase C1 port complete**. Pre-live gates pending (T12 smoke, T14 review). Operator must set `universe`, `initial_equity`, and flip `dry_run: false` at Gate 3.

---

## 1. Overview

**ElliotV5HO 30m** is a long-only mean-reversion strategy on Binance perpetuals. The alpha is an EWO dip-buy with a **dynamic volatility-adjusted offset** plus multi-timeframe trend filters. It runs on **synthesised 30m bars** assembled from 5m feeds (6:1 aggregation).

**Source backtest:** `research_NTC/strategy_league/strategies/ElliotV5HO_30m_NT.py` (line refs below). W9 OOS metrics are the gate for the smoke test (T12).

**Class MRO**: `[OrderLifecycleMixin, PositionMetadataMixin, SLGateMixin, DailyPnLKillMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../../shared/MIXIN_ORDER.md) for canonical order + update procedure.

---

## 2. Signal Logic (30m bars)

Indicators per pair:
- `EMA(buy_period=17)` — entry band
- `EMA(sell_period=39)` — exit band
- `EMA(50)`, `EMA(200)` — for EWO
- `RSI(14, Wilder)` — Entry-1 filter
- `ATR(14, Wilder)` — dynamic-offset volatility input
- `EWO = (EMA(50) - EMA(200)) / close * 100` (custom, close-divisor variant)

Informative:
- Pair `1h`: `EMA(50)`, `EMA(200)` — Entry-2 trend filter
- BTC `1h`: `EMA(50)`, `EMA(200)` — Entry-2 macro-trend filter

Dynamic offset (per `core/signals.py`):
```
atr_pct       = ATR / prev_close
vol_ratio     = clip(atr_pct / atr_pct_sma_50, 0.5, 2.0)
low_offset_dyn = clip(low_offset - vol_k * (vol_ratio - 1), 0.90, 0.99)
```
(`atr_pct_sma_50` rolling mean of last 50 `atr_pct` samples; falls back to base `low_offset = 0.978` when warmup < 10 samples.)

Health filter (entry gate):
```
quote_vol_24h_mean >= 200_000
atr_pct <= 10%
candle_range_pct <= 12%
```

### Entry rules

- **Entry 1** (classic dip):
  ```
  close < EMA(buy) * low_offset_dyn
  AND  EWO > 3.34
  AND  RSI(14) < 60
  AND  health_ok
  ```
- **Entry 2** (macro capitulation, requires uptrend confirmation):
  ```
  close < EMA(buy) * low_offset_dyn
  AND  EWO < -17.457
  AND  ema50_1h > ema200_1h           (pair-trend up)
  AND  btc_ema50_1h > btc_ema200_1h   (BTC-trend up)
  AND  health_ok
  ```
- Entry-1 takes priority if both could match (disjoint on EWO under default config).

### Exit rules (priority order)

1. **Stop**: `close <= entry * (1 - stoploss)` — default `stoploss = 18.9%` hard.
2. **Custom-SL tighten**: after `5` 30m-bars (≈2.5h) with profit `< 0.1%`, stop tightens to `0.5%`.
3. **Trailing**: arms at `+3%` profit; fires when `close < peak * (1 - 0.5%)`.
4. **ROI tier**: `{0: 21.5%, 40: 13.2%, 87: 8.6%, 201: 3.0%}` — checked descending.
5. **Time exit**: at `bars_held >= 24` AND `profit <= -1%`.
6. **Exit signal**: `close > EMA(sell) * 1.011`.

---

## 3. NT-core vs custom indicators

| Indicator | Source | Notes |
|---|---|---|
| `EMA(buy/sell/50/200)` | NT-core `ExponentialMovingAverage` | seeding differs from SLBT (SMA-of-first-N vs first-close); converges after ~3×period bars — preload covers it |
| `RSI(14)` | NT-core `RelativeStrengthIndex(ma_type=WILDER)` | Wilder smoothing matches SLBT. **Note**: NT-core RSI returns the `[0, 1]` range (not the canonical `[0, 100]`). The strategy multiplies by 100 at the read site before evaluating against `cfg.rsi_buy = 60`. Confirmed via T12 smoke. |
| `ATR(14)` | NT-core `AverageTrueRange(ma_type=WILDER)` | small Wilder seeding drift documented; within 95% backtest tolerance |
| `EWO` | `strategies.shared.custom_indicators.EWO` (C0.1.1) | wraps NT-core EMA × 2; close-divisor variant |

Pure-function helpers (`core/signals.py`):
- `dynamic_offset(...)` — vol-adjusted entry band
- `health_ok(...)` — 3-way entry filter
- `roi_should_exit(...)` — descending-tier ROI
- `effective_stop(...)` — custom-SL tighten
- `trailing_stop_triggered(...)`
- `time_exit_triggered(...)`

Top-level decisions (`core/decisions.py`):
- `evaluate_entry(...) -> "entry_1" | "entry_2" | None`
- `evaluate_exit(...) -> "stop" | "custom_sl" | "trail_stop" | "roi" | "time_exit" | "signal" | None`

---

## 4. Cold-start preload

Triggered in `on_start()` when `cfg.db_path` is set. Driven by `strategies.shared.cold_start_preload.preload_indicators_from_sqlite` (C0.4).

Per-pair preload windows (T7 `_required_preload_bar_specs`):
- `("BTC", "1h")`: **4800** bars (~200 days for BTC 1h informative + SLGate G1)
- `(canon, "1h")`: **250** bars per pair (informative trend EMAs)
- `(canon, "5m")`: **2400** bars per pair (≈8.3 days of 5m feed → 400 30m signal bars)

After replay completes, `strategies.shared.indicator_health.verify_all_initialized(registry)` (C0.3) raises `IndicatorHealthError` if any indicator failed to warm — strategy fails fast.

Budget: 600s wall-clock. Typical observed latency: TBD at T12 smoke.

---

## 5. Risk controls (port-time)

| Control | Source | Default |
|---|---|---|
| Hard drawdown stop per position | `cfg.stoploss` (SLBT) | 18.9% |
| Custom-SL tighten | `cfg.custom_sl_*` | -0.5% after 5 bars/profit < 0.1% |
| Trailing stop | `cfg.trailing_*` | arm 3% / trail 0.5% |
| ROI tier exits | `cfg.roi_*` | 21.5 / 13.2 / 8.6 / 3.0% at 0 / 40 / 87 / 201 bars |
| Time exit | `cfg.time_exit_*` | 24 bars + profit <= -1% |
| Daily PnL kill | `DailyPnLKillMixin` (C0.5) | `daily_kill_threshold = 0.08` (block entries on -8% intraday) |
| Hard-floor stop | `cfg.hard_floor_pct` | 0.12 (synthetic; not yet wired in this port) |
| Operator pause | NUI SDK | Blocks new entries before `evaluate_entry()`; exits and protective order management continue while paused. See `TICKET_2026_07_26_PAUSE_ENTRY_GUARD.md`. |
| SLGate stack | `SLGateMixin` (G1/G2/S13/S14/G9/RC1/REG-V11) | all YAML-disabled; G1 is universally disabled and must not be re-enabled without a new backtest decision |

---

## 6. PositionId prefix

Bound at runtime via `cfg.position_id_prefix = "S5-E5HO30-"`. Admitted by `strategies.shared.log_truth.STRATEGY_PREFIX_TOKENS` (added in T11). NT-internal `ELLIOTV5HO` class-name token also admitted via rule (a).

---

## 7. Deferred items (known limitations)

These are documented now and revisited at Gate 3 or post-live:

- **SLBT EMA seeding divergence**: NT-core EMA uses SMA-of-first-N seeding while SLBT seeds with first close. Convergence after ~3×period bars; preload window covers EMA(200) ≈ 600 bars. Acceptable per backtest-before-swap rule (within 95% trade-count tolerance).
- **NT-core ATR Wilder seeding**: ~1.5e-5 relative drift from SL-08 hand-rolled equivalent. Within the same 95% tolerance band. If T12 smoke shows >5% trade-count drift, swap to hand-rolled ATR.
- **NT-core RSI returns `[0, 1]` (not canonical `[0, 100]`)**: discovered during T12 smoke. The strategy compensates by multiplying RSI by 100 at the read site so `cfg.rsi_buy = 60` keeps its canonical-scale semantics. SL-08 (RalliV1) and SL-05 (MacheteV8b) ports will need the same compensation when they wire RSI gates.
- **Hard-floor stop not yet wired**: `cfg.hard_floor_pct = 0.12` is configured but not enforced by a separate stop submission. Pre-live gate (§7 of plan) requires this.
- **Order routing TODOs**: `_open_position` / `_close_position` currently log-and-mutate `_SymState` only. Real NT order submission lands before live promotion.
- **SLGate funding state**: requires PG `funding_rates` table populated. Strategy currently runs with `g2_enabled: false`; keep disabled until a backtest-approved enablement decision exists.
- **Sample-size caveat**: SL-11 W3=1 in OOS distribution — single-window outlier. Aggregated W1-W9 result is the metric; document any single-window anomaly per Rule 5.

### Gate-3 review items — Phase G3 wire-ups (RESOLVED 2026-05-15)

The C1 independent code review surfaced six wire-ups that have since been completed and tagged `c1-gate3-ready`:

- **I-1 Live equity via `get_strategy_equity` ✓** (`G3.T1` commit `851807d`). Daily-kill rollover + entry block now use `strategies.shared.futures_risk.get_strategy_equity(self)`. `_realized_pnl_tally` updated on every `_close_position`. `_latest_mark` cache reserved for future `on_mark_price` integration.
- **I-2 G1 / G9 / RC1 wired ✓** (`G3.T4` commit `b387e0f`). Private methods `_g1_ok` / `_g9_ok` / `_rc1_ok` mirror SLBT lines 696-710. State (`_btc_sma_buf`, `_btc_sma`, `_first_bar_ts`) maintained in `_update_btc_1h` / `_on_pair_5m`. 10 unit tests in `test_gates.py` lock in semantics.
- **I-3 startup_bars gate enforced ✓** (`G3.T3`). `_process_30m_bar` checks `st.bar_count_30m >= cfg.startup_bars` (400) before entry evaluation.
- **I-5 NT-cache-backed open-position count ✓** (`G3.T2`). `_count_open_positions` prefers `self.cache.positions_open(strategy_id=self.id)` with shadow-state fallback for unit-test / preload paths.
- **I-7 Lifecycle invariant comment ✓** (`G3.T3`). `_close_position` carries an explicit comment about why `bar_count_30m` is *not* reset.
- **Order routing ✓** (`G3.T5` commit `330d0ca`). `_open_position` mints HEDGING `PositionId` via `strategies.shared.position_id` and submits a market BUY (paper_mode/dry_run continues shadow-state-only). `_close_position` cancels and calls NT `close_position(...)`.
- **Hard-floor stop ✓** (`G3.T6` commit `8675af3`). `submit_hard_floor_stop` on entry, `cancel_hard_floor_stop` on exit, both from `strategies.shared.hard_floor_stop`. Sized at the bar close (1-2% fill drift << 12% floor).

### Still deferred (post-G3, pre-live)

- **Fill-event handlers**: `on_order_filled` should update `_realized_pnl_tally` from actual fills rather than the synchronous notional estimate, and re-issue the hard-floor stop sized at the real fill price.
- **`on_mark_price` hook**: populate `_latest_mark` for live mark-to-market equity inside `get_strategy_equity`.
- **Partial-fill recovery + retry-on-error**: minimum-viable order routing has no resubmit logic on REJECTED / EXPIRED.
- **M-1 telemetry drift**: SLBT's `hard_stop` vs port's `custom_sl` exit-reason attribution when stoploss and custom-SL tighten conditions coincide.
- **Sample-size caveat**: SL-11 W3=1 in OOS distribution — single-window outlier. Aggregated W1-W9 is the metric.

---

## 8. Pre-live gates (Gate 3 checklist)

### 8.1 Strategy code-correctness

- [ ] `pytest strategies/S5/S5_ElliotV5HO_30m_Binance/tests/` — 105+ green (Phase 3a Gate-3 adds PG-6/PG-8 + L1 hook tests; was 89)
- [ ] T12 smoke: 30-day dry_run replay; trade count within ±5% of SLBT W9
- [ ] Cold-start preload latency logged; within 600s budget
- [ ] Operator-provided `universe` baked into `strategy_config.yaml`
- [ ] Operator-provided `initial_equity` baked into `strategy_config.yaml`
- [ ] Cross-strategy correlation vs existing 4 live strategies ≤ 0.7 (QF-6)
- [ ] Monte Carlo bootstrap 95% Sharpe CI > 0.5 (QF-8)
- [ ] PositionMetadata persists across container restart (synthetic kill test)
- [ ] NUI bridge logs trade open + close events (verify `nui_strategy_id`)
- [ ] PG `live_trades` row written on open + close
- [ ] `paper_mode: false` and `dry_run: false` set
- [ ] `superpowers:requesting-code-review` skill invoked; sign-off appended below

### 8.2 Phase 3a SLBT-port retrofit (PG-1..PG-9)

Per [`docs/SLBT_GATE3_REMEDIATION_2026-05-15.md`](../../docs/SLBT_GATE3_REMEDIATION_2026-05-15.md) §5.2 SL-11 checklist:

- [ ] **PG-1** — cfg fields shipped: `pg_dsn`, `pg_marketdata_dsn`, `nui_display_name`, `nui_version`, `heartbeat_interval_secs` (`23a45eb`)
- [ ] **PG-2** — PG-primary cold-start warmup with SQLite fallback for backtest point-in-time replay (`6ae23ba`)
- [ ] **PG-5/PG-7** — L1 event hook dispatch (`on_order_filled`/`rejected`/`canceled`/`expired`) to L2 `fill_handlers` (`14da0a5`)
- [ ] **PG-6** — HI-5 BNB-burn preflight + L3 SDK bootstrap (`init_nui_and_pg` + `register_force_exit_callback`) + `_nui_heartbeat` method (`b6d813d`)
- [ ] **PG-8** — Daily-kill threshold uses PG-primary `get_strategy_realized_pnl_today` (durable across container restarts) via `_daily_kill_equity()` helper (`3e32657`)
- [ ] **PG-9** — Compose overlay updated: `pg_marketdata_dsn` secret + `PG_MARKETDATA_DSN_FILE` env + healthcheck TTL 3600s (30m × 2) (`NT-V3 bddd25a`)
- [ ] **Pending-state registration follow-up** — `_open_position` / `_close_position` call `register_pending_entry` / `register_pending_exit` before `submit_order` (Phase 3b; until this lands, L1 dispatch is a no-op for L2 because pending dicts are empty per `fill_handlers.py:225-230`)
- [ ] **HI-5 fail-safe** — In live mode (`paper_mode=False AND dry_run=False`), `_fetch_bnb_burn_status` raises `NotImplementedError` until the operator wires a signed Binance HTTP client (Phase 3.1.17 epic retires `strategies/shared/signing.py`). Acknowledge in the PR description.
- [ ] **HI-8 backtest replay** — SL-11 W9 (2024H2) hard-floor at-bar-close vs at-fill-price ≤5% trade-count drift, ≤0.2 Sharpe drift

---

## 9. Rollback plan

If post-live behaviour degrades (3 consecutive losing days OR NAV drift > 10% from backtest OR stuck-position count > 2):
1. Identify failure via NUI dashboard / health-monitor Telegram.
2. `nt-v3-ack <strategy_id> <alert_id>` to log operator awareness.
3. `docker compose down s5-elliot-v5ho-30m`.
4. Inspect PG `live_trades` rows for open positions; manual close on Binance if needed.
5. Restart in `paper_mode: true` for 48 hours of diff analysis.
6. Decision: re-port vs shelve.

---

## 10. Validation log

| Date | Phase | Outcome |
|---|---|---|
| 2026-05-15 | C1 port | Phase C1 T1-T11 complete; 63 unit tests green |
| 2026-05-16 | Phase 3a retrofit | PG-1 (`23a45eb`), PG-2 (`6ae23ba`), PG-5+PG-7 (`14da0a5`), PG-6 (`b6d813d`), PG-8 (`3e32657`), PG-9 (NT-V3 `bddd25a`); 312/312 SL-11 + shared regression green |
| _TBD_ | C1 T12 smoke | trade count vs SLBT W9 |
| _TBD_ | Gate 3 promotion | operator sign-off |

---

## 11. Operations gate

Run through [`strategies/OPS_GATE_CHECKLIST.md`](../../OPS_GATE_CHECKLIST.md)
and paste the signed-off table into the deployment PR description. All 10
items must pass before live cutover (`paper_mode: false` AND `dry_run: false`).

This is the cross-strategy operations gate — separate from §8 above which
covers SL-11 strategy-specific code correctness. Both gates must pass.

Item highlights for SL-11:
- **Item 1** (48-hour paper soak): 30m bar cadence — soak window covers
  96 30m bars per pair × N universe pairs, so attribution to single
  bars is feasible in post-soak debrief.
- **Item 6** (healthcheck TTL = bar period × 2): SL-11 compose overlay
  ships TTL=3600s per PG-9 — verify [`NT-V3/strategies.d/s5-elliot-v5ho-30m.yml.example`](../../../NT-V3/strategies.d/s5-elliot-v5ho-30m.yml.example) matches.
- **Item 9** (position-recovery test): SL-11's `on_load`+`PositionMetadataMixin._load_metadata_state` covers aggregator + position metadata restore; `_save_aggregators_state` HI-9 invariant pins the 30m bar-accumulator continuity across restart.
