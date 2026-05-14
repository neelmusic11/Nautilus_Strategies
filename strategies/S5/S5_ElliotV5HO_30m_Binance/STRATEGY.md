# SL-11 ElliotV5HO_30m — Strategy Reference
_Last updated: 2026-05-15_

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
| SLGate stack | `SLGateMixin` (G1/G2/S13/S14/G9/RC1/REG-V11) | all disabled by default; flip via NUI at Gate 3 |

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
- **SLGate funding state**: requires PG `funding_rates` table populated. Strategy currently runs with `g2_enabled: false`; flip after operator confirms funding data is fresh.
- **Sample-size caveat**: SL-11 W3=1 in OOS distribution — single-window outlier. Aggregated W1-W9 result is the metric; document any single-window anomaly per Rule 5.

### Deferred items from independent code review (Gate-3 blockers)

- **I-1 Daily-PnL kill reads `cfg.initial_equity` (constant), not live equity.** Drawdown formula always evaluates to 0 → kill never trips. Needs to source equity from `self.portfolio.account_balance(...)` or equivalent NT API. Fix before live promotion. Wire concurrently with order-routing TODO.
- **I-2 G1 / G9 / RC1 cfg flags orphaned.** Declared in `core/config.py:62-67` but no consumer in the port — `SLGateMixin._sl_entry_blocked` only covers G2/S13/S14/G9-LIQ/GAMMA/size-scalers. Either wire the missing gates (matching SLBT lines 505-507) or remove the cfg flags. Default `False` so silent today.
- **I-3 `startup_bars` gate missing.** SLBT enforces `bar_count >= cfg.startup_bars` (400) before evaluating entries. Port relies on `_all_30m_indicators_ready` (EMA(200) initialised at ~200 bars). With `db_path` preload set, parity restored. Add the redundant gate for live mode without DB.
- **I-5 `_count_open_positions` reads shadow state, not NT cache.** After container restart with order-routing wired, `entry_price` is None even when NT cache has open positions → `max_open_trades` cap is bypassed. Combine with `self.cache.positions_open(strategy_id=self.id)` at promotion time.
- **I-7 Asymmetric position lifecycle clear** in `_close_position`: clears `entry_price`/`peak_price`/`entry_bar_count` but not `bar_count_30m`. Currently correct because next `_open_position` sets `entry_bar_count = bar_count_30m`. Fragile; add an explicit invariant comment.
- **M-1 Exit attribution drift** between `custom_sl` and SLBT's `hard_stop` label when conditions overlap. Action is identical; telemetry only.

---

## 8. Pre-live gates (Gate 3 checklist)

- [ ] `pytest strategies/S5/S5_ElliotV5HO_30m_Binance/tests/` — 59 green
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

---

## 9. Rollback plan

If post-live behaviour degrades (3 consecutive losing days OR NAV drift > 10% from backtest OR stuck-position count > 2):
1. Identify failure via NUI dashboard / health-monitor Telegram.
2. `nt-v3-ack <strategy_id> <alert_id>` to log operator awareness.
3. `docker compose down s5-elliot-v5ho-30m`.
4. Inspect PG `live_trades` rows for open positions; manual close on Binance if needed.
5. Restart in `paper_mode: true` for 1 week of diff analysis.
6. Decision: re-port vs shelve.

---

## 10. Validation log

| Date | Phase | Outcome |
|---|---|---|
| 2026-05-15 | C1 port | Phase C1 T1-T11 complete; 63 unit tests green |
| _TBD_ | C1 T12 smoke | trade count vs SLBT W9 |
| _TBD_ | Gate 3 promotion | operator sign-off |
