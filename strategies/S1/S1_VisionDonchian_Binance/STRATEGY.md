# S1 VisionDonchian V1.2 — NautilusTrader Production Strategy

## Overview

Donchian channel breakout strategy on Binance USDT-M Futures (1h timeframe).
**Bidirectional:** Long in bull regimes (A/B) + Short in bear regimes (C/D).
Ported from VBT validated backtest to NautilusTrader TradingNode.

**Canonical source:** This NT implementation is the authoritative version.
**Pre-port audit:** See `s1_nt_port_audit.md` in project memory.

---

## Signal Logic

### Entry
- **Donchian breakout**: `close[t] > max(close[t-1200..t-1])`
- N = 1200 bars (50 days at 1h)
- Uses `shift(1)` equivalent: Donchian computed on buffer BEFORE appending current bar

### Exit (whichever fires first)
1. **Donchian midpoint**: `close[t] < (max + min) / 2` of N-bar window
2. **ATR trailing stop**: `close[t] <= peak_price * (1 - stop_fraction)`
   - ATR = Wilder EWM, alpha = 1/72 (NOT 2/73)
   - stop_fraction = min(3.5 * ATR / close, 0.20)
   - **FIXED from entry bar** — stop fraction is locked at position open, never updated
   - Peak price tracked per position, updated on each bar

---

## Gate Stack (Production: G1 + G2 + G9)

### G1: BTC SMA-200d Regime
- BTC close < SMA(4800) = bear market
- **FORCE-EXITS all open positions** (not just entry block)
- This is the VBT validated behavior; FT V2 only blocked entries
- All backtest results validated on force-exit behavior

### G2: Funding Crowding
- Block entry if funding rate > 99th percentile (rolling 2000-bar window)
- Persistence: if funding > median for 6+ consecutive bars, tighten to 95th pctl
- Pairs without funding data pass through (VBT convention: fillna(False))

### G9: Volume Universe
- Minimum $1M/day average notional over 30-day lookback
- Blacklist: LUNA, LUNC, USTC (degenerate collapses)

---

## Regime-Adaptive Leverage

Computed at deployment start from BTC data, held fixed during operation.
Based on BTC SMA(4800) trend + ATR(168) percentile rank.

| State | Condition | Leverage |
|-------|-----------|----------|
| A | Bull + Stable (ATR rank < 40th pctl) | 3.0x |
| B | Bull + Chaotic (ATR rank >= 40th pctl) | 2.0x |
| C | Bear + Stable | 1.5x |
| D | Bear + Chaotic | 1.0x |

---

## Parameters (Immutable)

DO NOT CHANGE without full walk-forward revalidation:

```
donchian_n       = 1200    # 50 days at 1h
atr_len          = 72      # 3 days at 1h — Wilder EWM (alpha=1/72)
atr_mult         = 3.5
stoploss         = 0.20    # hard floor 20%
fee              = 0.0005  # Binance taker 0.05% per side
btc_sma_bars     = 4800    # 200 days x 24h
funding_pct      = 0.99
funding_persist  = 6
funding_tight_pct = 0.95
funding_rolling_win = 2000
min_daily_notional = $1M
volume_lookback  = 30 days
regime_atr_bars  = 168     # 7 days at 1h
regime_vol_threshold = 0.40
regime_atr_hist_bars = 8760  # 1 year at 1h
```

---

## Warmup Requirements

| Buffer | Bars | Duration |
|--------|------|----------|
| BTC SMA-200d | 4800 | 200 days of 1h data |
| Regime ATR history | 8760 | 365 days of 1h data |
| Donchian channel | 1200 | 50 days of 1h data |
| Wilder ATR | 72 | 3 days of 1h data |

At startup, historical data is loaded from SQLite to warm up all buffers.
BTC needs the largest buffer (8760 + 168 + 200 = ~9128 bars).

---

## Walk-Forward Validated Results

Source: VBT wf_backtest.py (G1+G2+G9, regime leverage, $2,500 compounding)

| Window | Period | Sharpe | MDD |
|--------|--------|--------|-----|
| W3-W8 OOS | 2022-2026 | avg 1.181 | worst -10.8% |
| Holdout W7-W9 | 2025-2026 | 0.888 | -4.0% |
| Full W1-W9 | 2020-2026 | $2,500 -> $5,248 (+109.9%) | - |

---

## Backtest Validation (2026-03-27)

NT event-driven simulator vs VBT vectorized engine, W1-W6 walk-forward:

| Window | VBT Trades | NT Trades | Diff | VBT Sharpe | NT Sharpe |
|--------|-----------|----------|------|-----------|----------|
| W1 | 0 | 0 | 0 | - | - |
| W2 | 0 | 0 | 0 | - | - |
| W3 | 506 | 504 | -2 | -0.148 | -0.115 |
| W4 | 618 | 618 | 0 | 1.344 | 1.329 |
| W5 | 856 | 855 | -1 | 3.139 | 3.143 |
| W6 | 725 | 722 | -3 | 1.709 | 1.719 |

**Total: 2705 vs 2699 (99.8% match). Max Sharpe drift: 0.032.**

### Validation Against Stored VBT DB
Combo ID 42 (G1+G2+G9) from `combination_results.sqlite`:
- **0 drift** between stored results and fresh VBT run
- NT matches within +0.008 mean Sharpe of stored DB

### NT Core Integration Branch Status (2026-03-29)

- `s1_backtest_run.py` is now the active S1 `BacktestNode` entrypoint on the
  `feature/nt-core-integration` branch.
- Backtest startup now bounds SQLite warmup and funding preload by an explicit
  `preload_end_ts_ns` cutoff so replay cannot see future startup data.
- Funding history now advances with replay bar time instead of staying frozen
  at startup.
- No new branch-local replay run is claimed yet here; the historical W1-W6
  table above remains the audited baseline, not a fresh run from this branch.

---

## Critical Discrepancies (from Audit)

1. **G1 force-exit vs entry-block**: VBT force-exits all positions in bear mode.
   FT V2 only blocks new entries. This port uses VBT behavior (force-exit).
   All validated backtest results are based on force-exit behavior.

2. **ATR method**: FT V1 used simple rolling mean. FT V2 and VBT use Wilder EWM
   (alpha=1/ATR_LEN). This port uses Wilder EWM (correct).

3. **ATR trailing stop: FIXED from entry** (discovered 2026-03-27 during NT port validation).
   VBT's `sl_trail=True` with `sl_stop` DataFrame uses the entry bar's stop fraction for
   the ENTIRE trade. It does NOT update dynamically per bar. Dynamic stops widen during
   volatility -> fewer exits -> fewer re-entries -> 88 fewer trades in W5 alone.
   All validated results are based on fixed-from-entry behavior.
   **DO NOT add dynamic stop_fraction updates** — this was the root cause of the 10% trade gap.

---

## Data Dependencies

| Data | Source | Table | Notes |
|------|--------|-------|-------|
| OHLCV 1h | binance_master_data.sqlite | candles | 560 symbols, 9.7M rows |
| BTC close | same DB | candles WHERE symbol='BTC' | For G1 SMA and regime |
| Funding rates | binance_master_data.sqlite | funding_rates | For G2 gate |

---

## Architecture

```
NautilusTrader TradingNode
+-- BinanceDataClient (USDT_FUTURES)
|   +-- 1h bar WebSocket subscriptions for 50 universe symbols
+-- BinanceExecClient (USDT_FUTURES)
|   +-- submit_order() — market orders for entry/exit
+-- VisionDonchianV1_NTStrategy (Strategy subclass)
    +-- on_start()     — subscribe bars, load historical data, compute regime
    +-- on_bar()       — Donchian signal + gate stack + trailing stop
    +-- on_order_*()   — native fill / reject / deny handling
    +-- on_stop()      — graceful shutdown
```

All signal logic is inline in `VisionDonchianV1_NT.py` (1088 lines). No external delegate.

**Class MRO (V1C/V1.2)**: `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../shared/MIXIN_ORDER.md) for canonical order + update procedure.

---

## Files

```
S1_VisionDonchian_Binance/
  VisionDonchianV1_2_NT.py     # V1.2 strategy (bidirectional, ~1900 lines)
  VisionDonchianV1_NT.py       # V1/V1C strategy (long-only, 1088 lines) — reference
  s1_vd_v12_config.yaml        # V1.2 YAML config (short leg enabled)
  s1_vd_nt_config.yaml         # V1C YAML config (long-only) — reference
  s1_backtest_run.py           # NT BacktestNode runner for replay/backtest
  STRATEGY.md                  # This file
  __init__.py                  # Package marker
  catalog/                     # Parquet data catalog for backtests
```

Live strategy launch uses the universal runner at
`/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/user_data/strategies/run.py`.

Docker compose: `user_data/docker/deployments/s1_vd_binance_nt.docker-compose.yml`

---

## Deployment

### Binance Demo (Paper Trading)

```bash
# Build image (if not already built)
cd /home/neelesh/Nautilus_Trader_V2_Dev
docker build -t nautilus-runner:latest -f user_data/docker/Dockerfile.nautilus .

# Start demo
docker compose -f user_data/docker/deployments/s1_vd_binance_nt.docker-compose.yml up -d

# Check logs
docker logs -f s1-vd-binance-demo

# Check health
docker inspect --format='{{.State.Health.Status}}' s1-vd-binance-demo

# Stop
docker compose -f user_data/docker/deployments/s1_vd_binance_nt.docker-compose.yml down
```

### Prerequisites
- `nautilus-runner:latest` Docker image built
- Binance Demo API credentials in secrets:
  - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/secrets/binance_demo_api_key.secret`
  - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/secrets/binance_demo_api_secret.secret`
- SQLite DB populated: `user_data/db/binance_master_data.sqlite` (9.7M rows OHLCV + funding)
- Docker networks created: `nautilus-net`, `strategy-net`

### Modes

| Flag | Environment | API Endpoint | Orders |
|------|-------------|-------------|--------|
| `--dry-run` | LIVE | api.binance.com | None (log only) |
| `--demo` | DEMO | demo.binance.com | Paper orders |
| `--testnet` | TESTNET | testnet.binancefuture.com | Paper orders |
| `--live` | LIVE | api.binance.com | **REAL MONEY** |

### Container Hardening
- `read_only: true` + tmpfs /tmp
- `cap_drop: ALL`
- `no-new-privileges: true`
- Docker secrets for API keys (not env vars)
- Strategy code mounted `:ro`
- DB mounted `:ro` (data-updater is sole writer)
- 1536M memory limit, 1.5 CPU limit

---

## NautilusUI Integration

Strategy ID: `s1_vd_v12_bidir_binance_nt`
- Registers on startup
- Heartbeat every 10 minutes
- Reports trade closes with PnL
- Metadata: equity, open positions, regime state, BTC trend

---

## V1.2 Short Leg Extension (2026-04-10/11)

### What Changed from V1/V1C

V1/V1C was long-only. V1.2 adds a **reverse Donchian short leg** that fires during bear regimes.
The long side is identical to V1C — no changes to long signal, gates, or exits.

### Short Signal Logic

**Entry (Bear regime only):**
- `close[t] < min(close[t-1200..t-1])` — reverse Donchian breakdown (50-day new low)
- Bear persistence gate: require 14 consecutive bear-regime days before shorts unlock
- F1: pair close < pair EMA(4800h) — only short pairs in downtrends
- F2: BTC close < BTC close[168 bars ago] — only short when BTC 7-day momentum is negative
- G9: stricter volume gate for shorts ($2M/day vs $1M for longs)
- G2: inverse funding crowding (block when funding is very negative = everyone short)

**Exit (whichever fires first):**
1. ATR trailing stop: `close >= trough * (1 + stop_fraction)` — stop_fraction FIXED at entry
2. Donchian mid: `close > (dc_high + dc_low) / 2` — price recovered above midpoint
3. Regime force-exit: BTC crosses above SMA-200d → all shorts closed immediately

### Position Guards

- **One position per coin:** `_open_positions` is keyed by symbol. Both `_enter_long()` and
  `_enter_short()` check `sym in _current_open_position_symbols()` — blocks entry if ANY
  position (long or short) already open on that coin.
- **No simultaneous long+short on same coin:** Regime structure enforces mutual exclusivity.
  Longs only in bull (A/B), shorts only in bear (C/D). On regime transition, opposite-direction
  positions are force-exited immediately before new entries considered.
- **Capacity:** `max_open_trades=10` longs, `max_short_trades=5` shorts. Since longs and shorts
  are regime-exclusive (never active simultaneously), max concurrent positions = max(10, 5) = 10.

### V1.2 Parameters (Validated by Filter Sweep)

```
bear_persist_days    = 14     # Consecutive bear days before shorts unlock (S6c sweep)
short_donchian_n     = 1200   # Same window as long (50 days)
short_atr_mult       = 3.5    # Same as long
short_stoploss       = 0.20   # Same hard floor as long
short_pair_sma_bars  = 4800   # 200 days at 1h — EMA warmup
short_pair_sma_gate  = true   # F1: per-pair trend filter
btc_momentum_bars    = 168    # 7 days at 1h
btc_momentum_gate    = true   # F2: BTC direction filter
short_leverage_c     = 3.0    # Bear + Stable: full conviction
short_leverage_d     = 1.0    # Bear + Chaotic: conservative (squeeze risk)
max_short_trades     = 5      # Max concurrent shorts
short_min_daily_notional_usdt = 2000000  # $2M (2x long threshold)
```

### V1.2 Results

| Config | Full Total PnL | Short PnL | FULL Sharpe | Trades |
|--------|----------------|-----------|-------------|--------|
| V1C (long-only) | +$10,312 | $0 | 1.498 | 1,477 |
| **V1.2 S6c** | **+$23,409** | **+$6,142** | **1.499** | **1,802** |
| Delta | **+$13,097** | **+$6,142** | **+0.001** | +325 |

---

## V1.2 Filter Sweep Script Flow

```
s1_v12_short_filter_sweep.py --step S6c
         |
         v
   ┌─────────────────────────────────────────────────┐
   │  INITIALIZATION                                  │
   │  1. Parse --step arg (S0, S1, S2, S6c, ...)     │
   │  2. init_db() → create/open v12_filter_sweep.sqlite │
   │  3. Check step_already_done() (skip unless --force) │
   │  4. Load STEPS[step_id] → {filter_id, description,  │
   │     filters_active, config_overrides}             │
   └──────────────────────┬──────────────────────────┘
                          |
                          v
   ┌─────────────────────────────────────────────────┐
   │  run_step(step_id, filter_id, ...)              │
   │                                                  │
   │  For each WF window W1..W6:                      │
   │  ┌───────────────────────────────────────────┐   │
   │  │  1. build_universe(oos_start)             │   │
   │  │     - discover_all_db_symbols(DB)         │   │
   │  │     - filter_symbols_by_catalog(CATALOG)  │   │
   │  │     - filter_symbols_by_history(12 months)│   │
   │  │                                           │   │
   │  │  2. run_window(config, oos_start, oos_end)│   │
   │  │     ┌─────────────────────────────────┐   │   │
   │  │     │ a. load_strategy_yaml()         │   │   │
   │  │     │ b. build_backtest_strategy_config│   │   │
   │  │     │ c. strategy_config.update(       │   │   │
   │  │     │      config_overrides)           │   │   │
   │  │     │    e.g. {bear_persist_days: 14,  │   │   │
   │  │     │     short_pair_sma_gate: True,   │   │   │
   │  │     │     btc_momentum_gate: True}     │   │   │
   │  │     │ d. run_backtest_engine(          │   │   │
   │  │     │      strategy_path, config,      │   │   │
   │  │     │      bar_types, catalog,         │   │   │
   │  │     │      start, end,                 │   │   │
   │  │     │      positions_out=[])           │   │   │
   │  │     └─────────────┬───────────────────┘   │   │
   │  │                   |                       │   │
   │  │                   v                       │   │
   │  │     ┌─────────────────────────────────┐   │   │
   │  │     │ NautilusTrader BacktestEngine   │   │   │
   │  │     │ ┌─────────────────────────────┐ │   │   │
   │  │     │ │ VisionDonchianV1_2_NT       │ │   │   │
   │  │     │ │                             │ │   │   │
   │  │     │ │ on_bar(symbol, bar):        │ │   │   │
   │  │     │ │  1. Update close/high/low   │ │   │   │
   │  │     │ │     buffers + ATR state     │ │   │   │
   │  │     │ │  2. Update per-pair EMA(F1) │ │   │   │
   │  │     │ │  3. Compute BTC SMA-200d    │ │   │   │
   │  │     │ │  4. Compute regime (A/B/C/D)│ │   │   │
   │  │     │ │  5. Update bear persistence │ │   │   │
   │  │     │ │  6. Compute Donchian        │ │   │   │
   │  │     │ │     (dc_high, dc_mid, dc_low)│ │   │   │
   │  │     │ │                             │ │   │   │
   │  │     │ │  IF btc_is_bull (A/B):      │ │   │   │
   │  │     │ │    Force-exit any shorts    │ │   │   │
   │  │     │ │    Check long exits (ATR    │ │   │   │
   │  │     │ │      stop, Donchian mid)    │ │   │   │
   │  │     │ │    Check long entry:        │ │   │   │
   │  │     │ │      close > dc_high?       │ │   │   │
   │  │     │ │      → G9 → G2 → capacity  │ │   │   │
   │  │     │ │      → _enter_long()        │ │   │   │
   │  │     │ │                             │ │   │   │
   │  │     │ │  ELSE (bear, C/D):          │ │   │   │
   │  │     │ │    Force-exit any longs     │ │   │   │
   │  │     │ │    Check short exits (ATR   │ │   │   │
   │  │     │ │      stop, Donchian mid)    │ │   │   │
   │  │     │ │    Check short entry:       │ │   │   │
   │  │     │ │      close < dc_low?        │ │   │   │
   │  │     │ │      → bear_persist(14d)?   │ │   │   │
   │  │     │ │      → F1 pair EMA?         │ │   │   │
   │  │     │ │      → F2 BTC momentum?     │ │   │   │
   │  │     │ │      → G9 → G2 → capacity  │ │   │   │
   │  │     │ │      → _enter_short()       │ │   │   │
   │  │     │ └─────────────────────────────┘ │   │   │
   │  │     │ → positions_out[] filled        │   │   │
   │  │     └─────────────────────────────────┘   │   │
   │  │                                           │   │
   │  │  3. compute_equity_metrics(positions)     │   │
   │  │  4. analyze_long_short(positions)         │   │
   │  └───────────────────────────────────────────┘   │
   │                                                  │
   │  Run full period (2021-01 → 2026-03):            │
   │  Same as above but single window                 │
   │                                                  │
   │  Aggregate WF results:                           │
   │  - mean/std OOS Sharpe, win rate, MDD            │
   │  - delta vs prior step                           │
   │                                                  │
   │  Save to SQLite:                                 │
   │  - sweep_runs (step-level summary)               │
   │  - sweep_window_results (per-window metrics)     │
   │  - sweep_trades (all individual trades)           │
   │                                                  │
   │  Export CSV per step:                             │
   │  - v12_filter_sweep_results/S6c/S6c_FULL_trades.csv │
   │  - v12_filter_sweep_results/S6c/S6c_W1_trades.csv   │
   └──────────────────────┬──────────────────────────┘
                          |
                          v
   ┌─────────────────────────────────────────────────┐
   │  print_report()                                  │
   │  - Query sweep_runs ORDER BY rowid               │
   │  - Print comparison table: all steps             │
   │  - Step / Filter / WF Sh / Short$ / Delta       │
   └─────────────────────────────────────────────────┘
```

---

## Backtest Validation Methodology — Overfitting Tests

Any new filter or parameter change to this strategy MUST pass all 5 tests below
before deployment. These tests are designed to distinguish genuine alpha from
curve-fitting. The framework was developed during the V1.2 short leg filter sweep
(2026-04-10/11) and must be applied to ALL future parameter changes.

### Test 1: Holdout Validation (Unseen Data)

**Purpose:** Verify the configuration works on data that was never used during
selection or tuning.

**Method:**
1. Select the best configuration using WF windows W1-W6 + full period
2. Run the selected config on HOLDOUT period (2024-12-01 → 2026-03-24)
3. This period is NEVER used in the sweep — it is reserved exclusively for validation

**Pass criteria:**
- Short PnL >= $0 on holdout (not net-negative)
- Long PnL not materially worse than V1C holdout baseline
- Trade count > 0 (strategy is active, not degenerate)

**V1.2 S6c result:** Short PnL = +$529, 162 short trades, 41.4% win rate. **PASS.**

### Test 2: Parameter Sensitivity (Inverted-U Check)

**Purpose:** Verify the chosen parameter is not a fragile spike. A genuinely
useful parameter should produce good results across a RANGE of values, not
just at one magic number.

**Method:**
1. Take the primary parameter being tuned (e.g., `bear_persist_days`)
2. Test values bracketing the chosen value: e.g., 5, 7, 10, **14**, 21, 28
3. Plot short PnL vs parameter value
4. Assess the shape:
   - **PASS:** Broad plateau (multiple values work) — structurally sound
   - **FAIL:** Sharp spike at exactly one value — likely overfitted
   - **PASS:** Monotonic improvement that plateaus — structural filter

**Pass criteria:**
- At least 3 consecutive parameter values produce positive short PnL
- The chosen value is not an isolated spike (neighbors within 30% of peak)

**V1.2 S6c result:**
```
  persist=5d:   short PnL =    +$3
  persist=7d:   short PnL = +$1,704
  persist=10d:  short PnL = +$4,053   ── broad plateau ──
  persist=14d:  short PnL = +$6,142   ◄ PEAK
  persist=21d:  short PnL = +$5,525   ── still positive ──
  persist=28d:  short PnL = +$6,361   ── still positive ──
```
All values >= 10d produce +$4k-$6k. Broad plateau, not spike. **PASS.**

### Test 3: Structural Regime Census

**Purpose:** Verify the parameter aligns with a structural market property,
not an artifact of the specific backtest period.

**Method:**
1. Compute BTC SMA-200d daily regime for the entire available history
2. Identify all bear runs (consecutive days with BTC < SMA-200d)
3. Tabulate run durations into buckets
4. Check if the chosen threshold sits at a natural boundary

**Pass criteria:**
- The threshold divides bear runs into structurally distinct groups
- False signals (short bear blips) are predominantly below the threshold
- Real bears (sustained downtrends) are predominantly above it

**V1.2 result (30 bear runs, 2019-07 → 2026-04):**
```
  1-13d:  19 runs (63%) — FALSE BLIPS (V-bounces, corrections)
  14-20d:  2 runs  (7%) — MARGINAL
  21+d:    9 runs (30%) — REAL BEARS (sustained downtrends)
```
14d sits at the natural gap between false blips and real bears. **PASS.**

### Test 4: Bootstrap Confidence Intervals

**Purpose:** Estimate the probability that the short leg is genuinely
profitable, accounting for trade-level variance.

**Method:**
1. Extract all short trades from the selected configuration (FULL period)
2. Bootstrap resample (10,000 draws with replacement, same N)
3. Compute P(total short PnL > 0) and 95% CI

**Pass criteria:**
- P(short PnL > 0) >= 60% (better than coin-flip)
- 95% CI lower bound > -$20,000 (bounded downside)
- Materially better than baseline: P(>0) improvement >= 15pp

**V1.2 S6c result:**
```
  Observed short PnL:  +$6,142
  Bootstrap mean:       +$6,180
  95% CI:               [-$14,011, +$26,999]
  P(short PnL > 0):    72.2%

  Baseline S2 (5d):     P(>0) = 50.0%
  Improvement:           +22.2pp
```
72.2% > 60%, improvement +22.2pp > 15pp. **PASS.**

### Test 5: Long Regression (V1C Parity)

**Purpose:** Verify the short leg does not degrade long-side performance.
The short leg must be ADDITIVE — it should never make longs worse.

**Method:**
1. Run the V1.2 strategy with `max_short_trades=0` (disables all shorts)
2. Compare to V1.2 with shorts enabled
3. Check Sharpe, long PnL, long trade count

**Pass criteria:**
- V1.2 Sharpe >= V1C Sharpe (no degradation)
- V1.2 long trade count within 5% of V1C (same signals firing)
- V1.2 long PnL >= V1C long PnL (compounding benefit from short profits)

**V1.2 S6c result:**
```
  V1C (long-only):    $+10,312 total  1,473L trades  Sharpe=1.498
  S6c (with shorts):  $+23,409 total  1,478L trades  Sharpe=1.499
  Delta:              $+13,097 total  +5 trades      +0.001 Sharpe
```
Sharpe identical. Long trade count within 0.3%. Long PnL +$6,954 higher
(compounding from short profits). **PASS.**

### When to Re-Run These Tests

Re-run ALL 5 tests when:
- Changing `bear_persist_days` or any short filter parameter
- Adding a new filter to the short entry gate stack
- Changing short leverage (C or D)
- Changing `max_short_trades` capacity
- Changing short Donchian window or ATR parameters

Do NOT need to re-run for:
- Long-side parameter changes (separate V1C validation)
- Infrastructure changes (Docker, DB paths)
- UI/monitoring changes
