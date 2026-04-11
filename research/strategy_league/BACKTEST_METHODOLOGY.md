# Strategy League — Backtest Methodology
**Version 2.0** | **Last updated:** 2026-04-11

---

## Contents
1. [Executive Summary](#1-executive-summary)
2. [Version History](#2-version-history)
3. [Test Architecture](#3-test-architecture)
4. [V1 — CFG-0 Baseline Sweep](#4-v1--cfg-0-baseline-sweep)
5. [V2 — Full Gate Attribution Matrix](#5-v2--full-gate-attribution-matrix)
6. [Gate Definitions](#6-gate-definitions)
7. [Run Execution Plan](#7-run-execution-plan)
8. [Analysis Framework](#8-analysis-framework)
9. [Results Database Schema](#9-results-database-schema)
10. [Acceptance Criteria](#10-acceptance-criteria)

---

## 1. Executive Summary

The Strategy League backtest suite evaluates 11 NautilusTrader strategies across 22 gate configurations using anchored expanding walk-forward windows (W1–W9) plus a FULL-period continuous run (2020→2026). The goal is to determine the optimal gate stack for each strategy through systematic isolation testing (single-gate attribution) and cumulative stacking (marginal contribution analysis).

**Scale:**
- 11 strategies × 22 configs × 10 windows (W1–W9 + FULL) = **2,420 total backtest runs**
- Results stored in SQLite (`sl_results.db`) with per-trade granularity
- Estimated sequential runtime: ~315 hours (~13 days)
- Optimised execution: window-first ordering — catalog built once per (strategy, window), reused across all 22 configs

---

## 2. Version History

### V1 — CFG-0 Baseline (2026-04-10/11)
- All 11 strategies × 9 windows = 99 runs
- No gates active — pure strategy signal performance
- Purpose: establish baseline Sharpe/MDD/trade count for gate attribution delta calculation
- **Status: COMPLETE**

### V2 — Full Gate Attribution Matrix (2026-04-11)
- All 11 strategies × 22 configs × 10 windows (W1–W9 + FULL) = 2,420 total runs
- 99 already complete (CFG-0 × W1–W9), **2,321 remaining**
- Two-tier testing: isolation (ISO-) + cumulative (CFG-)
- FULL window: continuous 2020-07-01 → 2026-04-30 run (entire data range, no WF split)
- Purpose: identify optimal gate stack per strategy, cross-strategy gate value ranking
- Execution: `--sweep` mode (window-first ordering for catalog reuse)
- **Status: PLANNED**

---

## 3. Test Architecture

### 3.1 Walk-Forward Windows (Anchored Expanding IS)

| Window | IS Start | IS End | OOS Start | OOS End | OOS Regime |
|--------|----------|--------|-----------|---------|------------|
| W1 | 2020-01-01 | 2021-06-30 | 2021-07-01 | 2021-12-31 | Alt season peak |
| W2 | 2020-01-01 | 2021-12-31 | 2022-01-01 | 2022-06-30 | Bear start, LUNA |
| W3 | 2020-01-01 | 2022-06-30 | 2022-07-01 | 2022-12-31 | Deep bear |
| W4 | 2020-01-01 | 2022-12-31 | 2023-01-01 | 2023-06-30 | Bear bottom → recovery |
| W5 | 2020-01-01 | 2023-06-30 | 2023-07-01 | 2023-12-31 | Mid-bull |
| W6 | 2020-01-01 | 2023-12-31 | 2024-01-01 | 2024-06-30 | ETF approval run-up |
| W7 | 2020-01-01 | 2024-06-30 | 2024-07-01 | 2024-12-31 | Post-halving |
| W8 | 2020-01-01 | 2024-12-31 | 2025-01-01 | 2025-06-30 | Early 2025 bull |
| W9 | 2020-01-01 | 2025-06-30 | 2025-07-01 | 2025-12-31 | Mid 2025 |
| **FULL** | 2020-01-01 | 2022-12-31 | **2020-07-01** | **2026-04-30** | **All regimes** |
| **HOLDOUT** | 2020-01-01 | 2025-12-31 | 2024-01-01 | 2026-12-31 | **SEALED** |

**Key properties:**
- IS always anchored at 2020-01-01 (expanding window)
- OOS = 6-month non-overlapping slices covering 2021-H2 through 2025-H2
- G2 funding thresholds calibrated on IS only (never OOS)
- Stage 4 HOLDOUT sealed until all W1–W9 configs complete

### 3.2 Execution Model

| Parameter | Value |
|-----------|-------|
| Engine | NautilusTrader BacktestEngine (event-driven) |
| Fill model | Next bar open after signal |
| Capital | $10,000 initial, compounding |
| Fees | Binance USDT-M taker 0.05% per leg |
| Universe | G9 pre-filtered dynamically per window |
| Warmup | 4800 bars (1h BTC) or 200 bars (1d BTC) |
| OMS | HEDGING mode |
| Max open trades | 10 per strategy |

### 3.3 Strategy Roster

| ID | Name | TF | Informative TF | Alpha Type | Avg Time/Window |
|----|------|----|:-:|------------|:-:|
| SL-01 | VigorTrendStrategy | 1d | — | Trend (RVGI+PSAR) | 2s |
| SL-02 | PowerMACD | 1d | — | Momentum (MACD+RSI) | 2s |
| SL-03 | RollingWeekdaySharpe | 1d | — | Calendar anomaly | 3s |
| SL-04 | ElliotV5HO | 5m | 1h | Dip-buy (EWO+RSI) | 939s |
| SL-05 | MacheteV8b | 15m | 1h | BB mean-reversion | 215s |
| SL-06 | x_zvwap06 | 5m | — | VWAP microstructure | 733s |
| SL-07 | SMAOffsetProtectOptV1 | 5m | 1h | SMA dip-buy | 591s |
| SL-08 | RalliV1 | 5m | — | Pure dip-buy (EWO+HMA) | 1,628s |
| SL-09 | ElliotV8Ichi | 5m | — | EWO+Ichimoku | 612s |
| SL-10 | E0V1E | 5m | — | CTI+RSI ensemble | 609s |
| SL-11 | ElliotV5HO_30m | 5m | 1h | EWO dip-buy (30m variant) | 67s |

---

## 4. V1 — CFG-0 Baseline Sweep

### 4.1 Results (Completed 2026-04-11)

| Rank | Strategy | Mean Sharpe | Pass Rate (≥0.7) | Mean MDD | Mean Trades | Windows |
|:----:|----------|:----------:|:---------:|:--------:|:-----------:|:-------:|
| 1 | SL-08 RalliV1 | **+2.600** | 77.8% | -0.88% | 810 | 9/9 |
| 2 | SL-05 MacheteV8b | **+2.064** | 77.8% | -1.80% | 541 | 9/9 |
| 3 | SL-04 ElliotV5HO | **+1.581** | 66.7% | -0.93% | 518 | 9/9 |
| 4 | SL-11 ElliotV5HO_30m | **+1.058** | 66.7% | -1.10% | 1,067 | 9/9 |
| 5 | SL-10 E0V1E | +0.733 | 44.4% | -0.54% | 52 | 9/9 |
| 6 | SL-06 x_zvwap06 | +0.563 | 44.4% | -3.32% | 187 | 9/9 |
| 7 | SL-09 ElliotV8Ichi | +0.176 | 44.4% | -1.43% | 747 | 9/9 |
| 8 | SL-07 SMAOffset | -0.061 | 44.4% | -0.65% | 259 | 9/9 |
| 9 | SL-01 VigorTrend | -0.407 | 22.2% | -3.70% | 435 | 9/9 |
| 10 | SL-03 WeekdaySharpe | -0.507 | 33.3% | -2.75% | 727 | 9/9 |
| 11 | SL-02 PowerMACD | -0.719 | 44.4% | -3.76% | 170 | 9/9 |

### 4.2 Key Findings
- **Top tier** (Sharpe > 1.0, pass rate ≥ 67%): SL-08, SL-05, SL-04, SL-11
- All 4 top performers are dip-buy/mean-reversion on 5m/15m — most likely to benefit from G1 bear protection
- 1d strategies (SL-01/02/03) all negative baseline Sharpe — need gates to become viable
- SL-10 has very few trades (52 avg) — may be too selective for robust gate attribution
- SL-06 (VWAP) has high MDD (-3.32%) — G9-LIQ may be critical

---

## 5. V2 — Full Gate Attribution Matrix

### 5.1 Two-Tier Design

**Tier 1 — Isolation (ISO-X):** Single gate active, all others off.
- Delta vs CFG-0 = gate's raw, unconfounded contribution
- 10 ISO configs × 11 strategies × 10 windows = **1,100 runs**

**Tier 2 — Cumulative (CFG-N):** Sequential stacking in prescribed order.
- Delta vs CFG-(N-1) = gate's marginal contribution on top of prior stack
- 12 cumulative configs (CFG-0..CFG-11) × 11 strategies × 10 windows = **1,320 runs**

**Total: 2,420 runs** (99 already complete from V1 CFG-0 baseline, **2,321 remaining**)

**FULL window:** Each (strategy, config) also runs a single continuous backtest from 2020-07-01 → 2026-04-30 with G2 calibrated on 2020-01–2022-12. This tests each config across ALL market regimes in a single shot — no walk-forward splitting.

### 5.2 Isolation Configs (Tier 1)

Each ISO config enables exactly ONE gate to measure its standalone effect.

| Config | Gate Enabled | What It Tests |
|--------|-------------|---------------|
| ISO-G1 | G1 (BTC SMA + force-exit) | Macro trend hard block |
| ISO-G2 | G2 (funding hard block) | Crowding suppression |
| ISO-G9 | G9 (volume universe) | Liquidity pre-filter |
| ISO-RC1 | RC1 (listing age) | New-coin exclusion |
| ISO-S13 | S13 (BTC EMA200 level) | Soft bear suppress (no force-exit) |
| ISO-S14 | S14 (BTC EMA200 slope) | Momentum-quality suppress |
| ISO-REG | REG-V11 (4-state regime) | Graduated regime scaler |
| ISO-LIQ | G9-LIQ (5-bar liquidity) | Intrabar liquidity check |
| ISO-VS | VSCORE (vol scaler) | Per-symbol crash vol penalty |
| ISO-HO | G2-HO (carry scaler) | Funding-based size scaling |

### 5.3 Cumulative Configs (Tier 2)

Gates added sequentially to measure marginal contribution.

| Config | Stack Description | Gates Active |
|--------|-------------------|-------------|
| CFG-0 | Baseline (no gates) | — |
| CFG-1 | Quality floor | G9 + RC1 |
| CFG-2 | + Macro trend | G9 + RC1 + G1 |
| CFG-3 | + Funding block | G9 + RC1 + G1 + G2 |
| CFG-4 | + Regime scaler | G9 + RC1 + G1 + G2 + REG-V11 |
| CFG-5 | + Carry scaler (no regime) | G9 + RC1 + G1 + G2 + G2-HO |
| CFG-6 | + Vol scaler (no regime) | G9 + RC1 + G1 + G2 + VSCORE |
| CFG-7 | S13 replaces G1 | G9 + RC1 + G2 + S13 |
| CFG-8 | S14 replaces G1 | G9 + RC1 + G2 + S14 |
| CFG-9 | + Intrabar liquidity | G9 + RC1 + G1 + G2 + G9-LIQ |
| CFG-10 | Regime + Carry | G9 + RC1 + G1 + G2 + REG-V11 + G2-HO |
| CFG-11 | Full stack | G9 + RC1 + G1 + G2 + REG-V11 + G2-HO + G9-LIQ + VSCORE + GAMMA |

### 5.4 Full Test Matrix — All Strategy × Config Combinations

```
           CFG-0  ISO-G1 ISO-G2 ISO-G9 ISO-RC1 ISO-S13 ISO-S14 ISO-REG ISO-LIQ ISO-VS ISO-HO  CFG-1  CFG-2  CFG-3  CFG-4  CFG-5  CFG-6  CFG-7  CFG-8  CFG-9  CFG-10 CFG-11
SL-01 (1d)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-02 (1d)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-03 (1d)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-04 (5m)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-05 (15m) ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-06 (5m)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-07 (5m)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-08 (5m)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-09 (5m)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-10 (5m)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○
SL-11 (5m)  ✅      ○      ○      ○      ○       ○       ○       ○       ○       ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○      ○

Legend: ✅ = complete  ○ = pending  Each cell = 9 WF windows (W1–W9)
```

### 5.5 Runtime Estimate

| TF Group | Strategies | Runs | Est. Time | % of Total |
|----------|:----------:|:----:|:---------:|:----------:|
| 1d (SL-01/02/03) | 3 | 660 | ~0.5h | 0.2% |
| 15m (SL-05) | 1 | 220 | ~13h | 4.1% |
| 5m (SL-04/06-11) | 7 | 1,540 | ~302h | 95.7% |
| **Total** | **11** | **2,420** | **~315h** | **100%** |

**Per-strategy breakdown (22 configs × 10 windows = 220 runs each):**

| Strategy | Avg/Window | Total Est. |
|----------|:---------:|:----------:|
| SL-01 | 2s | 7 min |
| SL-02 | 2s | 7 min |
| SL-03 | 3s | 11 min |
| SL-04 | 939s | 57h |
| SL-05 | 215s | 13h |
| SL-06 | 733s | 45h |
| SL-07 | 591s | 36h |
| SL-08 | 1,628s | 99h |
| SL-09 | 612s | 37h |
| SL-10 | 609s | 37h |
| SL-11 | 67s | 4h |

**Optimisation:** Window-first ordering means catalog is built once per (strategy, window) then reused for all 22 configs. Saves ~10-30s of catalog rebuild per config on 5m strategies.

---

## 6. Gate Definitions

### 6.1 Hard Block Gates (prevent entries)

| Gate | Mechanism | Data Source | Blocks |
|------|-----------|-------------|--------|
| **G1** | BTC close > SMA(N) → allow; ≤ → block ALL entries + force-exit open | BTC 1h/1d OHLC | Entry + force-exit |
| **G2** | Funding rate > 99th pctile (IS-calibrated) → block | Funding rates table | Entry only |
| **G9** | Avg daily notional ≥ $1M (90d lookback before OOS) | 1d candles | Universe pre-filter |
| **G9-LIQ** | 5-bar avg notional ≥ 10× stake → allow | 5m close×volume | Per-entry check |
| **RC1** | First bar ≥ 12 months before trade_start → allow | MIN(ts_ns) per symbol | Universe pre-filter |

### 6.2 Soft Suppress Gates (prevent specific signal, no force-exit)

| Gate | Mechanism | Data Source | Blocks |
|------|-----------|-------------|--------|
| **S13** | BTC close > EMA(200) → allow | BTC 1h close | Signal-level suppress |
| **S14** | EMA(200) slope > 0 over 24h → allow | BTC 1h close | Signal-level suppress |

### 6.3 Size Scaler Gates (modify position size)

| Gate | Mechanism | Range | Data Source |
|------|-----------|-------|-------------|
| **REG-V11** | 4-state regime (BTC SMA + ATR rank) | 0.0×–1.0× | BTC OHLC |
| **G2-HO** | Carry pctile rank + building flag | 0.7×–1.3× | Funding rates |
| **VSCORE** | Realized vol vs floor (1.50 ann.) | 0.0×–1.0× | Per-symbol close |
| **GAMMA** | IS-Sharpe ≥ 1.3 per symbol | Include/exclude | IS simulation |

---

## 7. Run Execution Plan

### 7.1 Execution Strategy — Window-First Ordering

The sweep uses `--sweep` mode which iterates **window-first**:
```
for each window (W1..W9, FULL):
    build catalog ONCE for this (strategy, window)
    for each config (CFG-0..CFG-11, ISO-G1..ISO-HO):
        run backtest (catalog already in memory)
```

This avoids rebuilding the Parquet catalog 22× per window. On 5m strategies where catalog build takes 10-30s per symbol, this saves significant time.

### 7.2 Batch Order (fastest first for early results)

| Batch | Strategies | Runs | Est. Time |
|-------|-----------|:----:|:---------:|
| 1 — 1d | SL-01, SL-02, SL-03 | 660 | ~30 min |
| 2 — Fast | SL-11, SL-05 | 440 | ~17h |
| 3 — Medium 5m | SL-07, SL-09, SL-10, SL-06 | 880 | ~155h |
| 4 — Heavy 5m | SL-04, SL-08 | 440 | ~156h |

### 7.3 Runner Commands

```bash
# Full sweep (all strategies, all configs, all windows incl. FULL):
nohup bash run_full_sweep.sh > /tmp/sl_full_sweep.log 2>&1 &

# Single strategy sweep:
python3 sl_backtest_run.py --strategy SL-04 --sweep --window all+full --log-level ERROR

# Single (strategy, config, window):
python3 sl_backtest_run.py --strategy SL-04 --config CFG-3 --window W5

# FULL period only:
python3 sl_backtest_run.py --strategy SL-08 --config CFG-0 --window full

# Monitor:
tail -f /tmp/sl_full_sweep.log
python3 sl_backtest_run.py --report
```

---

## 8. Analysis Framework

### 8.1 Gate Attribution Analysis

For each strategy, compute:

1. **Isolation delta** = ISO-X mean Sharpe − CFG-0 mean Sharpe
   - Positive delta = gate improves strategy in isolation
   - Magnitude = raw gate value

2. **Marginal delta** = CFG-N mean Sharpe − CFG-(N-1) mean Sharpe
   - Shows each gate's contribution ON TOP of the existing stack
   - Diminishing returns expected (gates share protective coverage)

3. **Cross-strategy gate ranking**
   - For each gate: average isolation delta across all 11 strategies
   - Identifies universally valuable gates vs strategy-specific ones

### 8.2 Heatmap Queries

```sql
-- Cross-strategy × config Sharpe heatmap
SELECT strategy, config, ROUND(AVG(sharpe), 3) AS mean_sharpe
FROM runs GROUP BY strategy, config
ORDER BY strategy, config;

-- Gate isolation deltas vs baseline
WITH baseline AS (
    SELECT strategy, AVG(sharpe) AS base_sharpe
    FROM runs WHERE config='CFG-0' GROUP BY strategy
)
SELECT r.strategy, r.config,
       ROUND(AVG(r.sharpe) - b.base_sharpe, 3) AS sharpe_delta
FROM runs r JOIN baseline b ON r.strategy = b.strategy
WHERE r.config LIKE 'ISO-%'
GROUP BY r.strategy, r.config
ORDER BY sharpe_delta DESC;

-- Best config per strategy
SELECT strategy, config, ROUND(AVG(sharpe), 3) AS mean_sharpe,
       ROUND(100.0 * SUM(CASE WHEN sharpe >= 0.7 THEN 1 ELSE 0 END) / COUNT(*), 1) AS pass_pct
FROM runs GROUP BY strategy, config
ORDER BY strategy, mean_sharpe DESC;
```

### 8.3 Cross-Verification Checks

1. **ISO-G9 ≈ CFG-0**: G9 is always-ON as pre-filter in CFG-0. ISO-G9 should produce near-identical results. Large delta = bug.
2. **CFG-7 vs CFG-2**: S13 (soft) vs G1 (hard+force-exit). For short-hold strategies, should be similar. For long-hold, G1 force-exit may hurt.
3. **CFG-4 vs CFG-5 vs CFG-6**: All branch from CFG-3. The addon (REG vs G2-HO vs VSCORE) with highest delta is the best single add-on.
4. **CFG-10 ≥ max(CFG-4, CFG-5)**: Combined regime+carry should beat either alone (unless they cancel).
5. **Monotonicity check**: CFG-11 (full stack) should not be dramatically worse than the best sub-stack. If it is → gate interaction conflict.

---

## 9. Results Database Schema

**File:** `Development/research/strategy_league/results/sl_results.db`

### Table: `runs`
| Column | Type | Description |
|--------|------|-------------|
| id | INTEGER PK | Auto-increment |
| strategy | TEXT | SL-01..SL-11 |
| config | TEXT | CFG-0..CFG-11, ISO-G1..ISO-HO |
| wf_window | TEXT | W1..W9, HOLDOUT |
| is_start | TEXT | IS period start date |
| is_end | TEXT | IS period end date |
| oos_start | TEXT | OOS period start date |
| oos_end | TEXT | OOS period end date |
| timeframe | TEXT | Strategy primary timeframe |
| universe_sz | INTEGER | Number of symbols after G9 filter |
| n_trades | INTEGER | Total closed trades in OOS |
| sharpe | REAL | OOS annualised Sharpe ratio |
| mdd | REAL | OOS max drawdown (negative %) |
| cagr | REAL | OOS compound annual growth rate |
| total_pnl | REAL | OOS total P&L in USD |
| elapsed_s | REAL | Wall-clock seconds for this run |
| gates_active | TEXT | JSON array of active gate names |
| timestamp | TEXT | ISO timestamp of run completion |

**UNIQUE constraint:** `(strategy, config, wf_window)` — re-runs overwrite previous results.

### Table: `trades`
| Column | Type | Description |
|--------|------|-------------|
| id | INTEGER PK | Auto-increment |
| run_id | INTEGER FK | References runs.id |
| strategy | TEXT | SL-01..SL-11 |
| config | TEXT | Config ID |
| wf_window | TEXT | W1..W9 |
| symbol | TEXT | e.g. BTCUSDT |
| ts_opened | TEXT | Entry timestamp |
| ts_closed | TEXT | Exit timestamp |
| entry_price | REAL | Entry fill price |
| exit_price | REAL | Exit fill price |
| realized_pnl | REAL | Trade P&L in USD |
| realized_return_pct | REAL | Trade return % |
| duration_h | REAL | Trade duration in hours |

---

## 10. Acceptance Criteria

### Per-Strategy Pass Gate
- Mean OOS Sharpe ≥ 0.7 across W1–W9
- Pass rate ≥ 50% (≥5 of 9 windows with Sharpe ≥ 0.7)
- MDD ≤ −20% in worst window

### Gate Attribution Thresholds
- **Significant improvement**: Sharpe delta ≥ +0.10 (isolation or marginal)
- **Significant harm**: Sharpe delta ≤ −0.10
- **Neutral**: |delta| < 0.10

### Stage 4 Holdout (SEALED)
- Only opened AFTER all V2 runs complete
- Best config per strategy applied to holdout window
- Final pass: holdout Sharpe ≥ 0.7 AND MDD ≤ −20%

---

*Runner:* `Development/research/strategy_league/scripts/sl_backtest_run.py`
*Results:* `Development/research/strategy_league/results/sl_results.db`
*Research plan:* `Development/research/strategy_league/RESEARCH_PLAN.md`
