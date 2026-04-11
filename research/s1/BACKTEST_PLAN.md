# S1 VisionDonchian — NT vs VBT Backtest Comparison Plan

**Purpose:** Validate that the NautilusTrader `BacktestNode` event-driven replay produces
results statistically equivalent to the VBT vectorized walk-forward backtest.

---

## 1. VBT Walk-Forward Methodology

**Source:** `[ARCHIVED_PATH]/claude_dev_strats/S1_VisionDonchian/vbt/wf_backtest.py`

### Walk-Forward Design

| Parameter | Value |
|-----------|-------|
| IS window | 18 months (rolling) |
| OOS window | 6 months (non-overlapping) |
| Step | 6 months |
| WF pool | 2020-06-01 → 2024-11-30 (6 windows) |
| Holdout | 2024-12-01 → 2026-03-24 (sealed — Stage 4 only) |

### Walk-Forward Windows

| Window | IS Period | OOS Period | Regime |
|--------|-----------|------------|--------|
| W1 | 2020-06-01 → 2021-11-30 | 2021-12-01 → 2022-05-31 | Alt peak + crash |
| W2 | 2020-12-01 → 2022-05-31 | 2022-06-01 → 2022-11-30 | Deep bear, LUNA |
| W3 | 2021-06-01 → 2022-11-30 | 2022-12-01 → 2023-05-31 | Bear bottom |
| W4 | 2021-12-01 → 2023-05-31 | 2023-06-01 → 2023-11-30 | Mid-bull |
| W5 | 2022-06-01 → 2023-11-30 | 2023-12-01 → 2024-05-31 | BTC ETF run-up |
| W6 | 2022-12-01 → 2024-05-31 | 2024-06-01 → 2024-11-30 | Post-halving |
| Holdout W7–W9 | — | 2024-12-01 → 2026-03-24 | Current regime |

### VBT Execution Model

- **Fill price:** entries fill at `open[t+1]` (next bar open after signal) — no lookahead
- **Stops:** ATR trailing stop (Wilder ATR 72 bars × 3.5 mult) with -20% hard floor
- **Stop fraction:** FIXED from entry bar (VBT `sl_trail=True` with `sl_stop` DataFrame locks
  the fraction from the entry bar for the entire trade duration)
- **G1 behavior:** FORCE-EXIT all open positions when BTC < SMA(4800) (not just entry block)
- **G2 thresholds:** computed on IS data, applied to OOS — no OOS lookahead
- **0-trade windows:** excluded from WF mean Sharpe calculation
- **Capital:** $10k compounding across the full sequence (not reset per window)
- **Universe:** BINANCE USDT-M Futures 1h, G9 volume filter ($1M/day avg notional, 30-day lookback)

### Running VBT

```bash
# Activate VBT venv
cd [ARCHIVED_PATH]/claude_dev_strats/S1_VisionDonchian/vbt/

# G1+G2+G7+G9 full run (current production gate stack)
[ARCHIVED_PATH]/.venv/bin/python wf_backtest.py \
    --gate-btc-sma \
    --gate-funding \
    --gate-portfolio-cap 10 \
    --ns4dca-filter \
    --save

# Holdout only (W7–W9, Stage 4)
[ARCHIVED_PATH]/.venv/bin/python wf_backtest.py \
    --gate-btc-sma \
    --gate-funding \
    --gate-portfolio-cap 10 \
    --ns4dca-filter \
    --holdout
```

---

## 2. NT BacktestNode Runner

**Source:** `user_data/strategies/S1/S1_VisionDonchian_Binance/s1_backtest_run.py`

### What it does

1. Loads YAML config from `s1_vd_nt_config.yaml`
2. Discovers universe from SQLite (`binance_master_data.sqlite`) bounded by `preload_end_ts_ns`
3. Builds Parquet catalog bar types for the discovered universe
4. Computes G2 funding gate contract from IS data (IS-bounded percentiles, no OOS lookahead)
5. Creates `VisionDonchianV1_NTConfig` with `backtest_fixed_window_universe=True` and
   `preload_end_ts_ns` set to the OOS start timestamp (prevents future-data leakage in warmup)
6. Instantiates NautilusTrader `BacktestEngine` with the strategy
7. Replays 1h bars for the window using the Parquet catalog
8. Reports trade count, Sharpe, MDD at completion

### Key NT backtest correctness guarantees

- `preload_end_ts_ns` cutoff: SQLite historical preload (warmup) cannot see bars after OOS start
- Funding gate contract: IS-computed percentiles passed in config, not recomputed from OOS data
- `backtest_fixed_window_universe=True`: universe locked to the IS-period survivors, no OOS additions
- `fixed_regime_state` / `fixed_regime_leverage`: regime computed from IS data only, held fixed in OOS
- Funding history advances with replay bar time (not frozen at startup load)

### Running NT BacktestNode

```bash
cd /home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/

# Single window comparison (W5 example)
python user_data/strategies/S1/S1_VisionDonchian_Binance/s1_backtest_run.py \
    --config user_data/strategies/S1/S1_VisionDonchian_Binance/s1_vd_nt_config.yaml \
    --window W5 \
    --compare-vbt

# Full W1–W6 comparison
python user_data/strategies/S1/S1_VisionDonchian_Binance/s1_backtest_run.py \
    --config user_data/strategies/S1/S1_VisionDonchian_Binance/s1_vd_nt_config.yaml \
    --all-windows \
    --compare-vbt \
    --output results/nt_vs_vbt_comparison.csv
```

---

## 3. Comparison Methodology

### Same-data guarantee
Both runners must use the same input data:
- **OHLCV source:** `binance_master_data.sqlite` (NT) and `binance_1h.sqlite` (VBT) — same Binance
  USDT-M Futures 1h bars. Verify row counts match before any comparison.
- **Funding source:** same `binance_master_data.sqlite` for both NT and VBT funding gate computation.
- **Universe:** same G9-filtered pair list, same LUNA/LUNC/USTC blacklist.

### Per-window comparison table
For each window W1–W6, record:

| Metric | VBT | NT | Diff | Pass? |
|--------|-----|----|------|-------|
| Trade count | N | M | N-M | ≥ 95% match |
| OOS Sharpe | X | Y | X-Y | ≤ 0.05 drift |
| OOS MDD | A | B | A-B | (record only) |
| OOS CAGR | C | D | C-D | (record only) |

### Pass/fail criteria

| Check | Threshold | Rationale |
|-------|-----------|-----------|
| Trade match per window | ≥ 95% (i.e., `abs(N - M) / N ≤ 0.05`) | VBT is vectorized, NT is event-driven — tiny ordering differences on same-bar signals are acceptable |
| Sharpe drift per window | ≤ 0.05 absolute | Allows for minor execution timing differences (same-bar tie resolution) |
| Across all W1–W6 | Both pass thresholds in every window | One failing window invalidates the comparison |

**Automatic failure conditions (investigate before proceeding):**
- Any window with trade count diff > 5%
- Any window with Sharpe drift > 0.05
- Total W1–W6 trade count diff > 1% (should be ~0.2% based on historical baseline)

### Known acceptable discrepancies
1. **Same-bar tie resolution:** VBT uses volume-rank tiebreak; NT uses first-signal-wins. This can
   cause ±1–3 trade differences per window on high-signal days (already observed: max 3 trades).
2. **G7 portfolio cap tiebreak:** same reason — identical primary cap effect, different tie resolution.
3. **W1 and W2:** 0 trades expected in both VBT and NT (BTC bear regime throughout, G1 blocks all entries).

---

## 4. Execution Steps

### Step 1 — Verify data parity

```bash
# Check VBT DB row count
sqlite3 [ARCHIVED_PATH]/data/binance_1h.sqlite \
    "SELECT COUNT(*) FROM candles WHERE timeframe='1h'"

# Check NT DB row count
sqlite3 /home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/user_data/db/binance_master_data.sqlite \
    "SELECT COUNT(*) FROM candles WHERE venue='BINANCE' AND timeframe='1h'"

# Both should be within 0.1% of each other (daily cron adds rows)
```

### Step 2 — Run VBT W1–W6 and record results

```bash
cd [ARCHIVED_PATH]/claude_dev_strats/S1_VisionDonchian/vbt/
[ARCHIVED_PATH]/.venv/bin/python wf_backtest.py \
    --gate-btc-sma --gate-funding --gate-portfolio-cap 10 --ns4dca-filter \
    --save --output vbt_w1_w6_results.csv
```

### Step 3 — Run NT W1–W6 and compare

```bash
cd /home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/
python user_data/strategies/S1/S1_VisionDonchian_Binance/s1_backtest_run.py \
    --all-windows --compare-vbt \
    --output results/nt_vs_vbt_$(date +%Y%m%d).csv
```

### Step 4 — Evaluate pass/fail per window

For each window, check:
- [ ] `abs(vbt_trades - nt_trades) / vbt_trades <= 0.05`
- [ ] `abs(vbt_sharpe - nt_sharpe) <= 0.05`

If any window fails: investigate by comparing trade-level logs (symbol, entry ts, exit ts, pnl).

### Step 5 — Run holdout (W7–W9) after W1–W6 pass

Holdout is sealed. Only run after W1–W6 comparison passes all checks.

```bash
# VBT holdout
[ARCHIVED_PATH]/.venv/bin/python wf_backtest.py \
    --gate-btc-sma --gate-funding --gate-portfolio-cap 10 --ns4dca-filter \
    --holdout

# NT holdout
python user_data/strategies/S1/S1_VisionDonchian_Binance/s1_backtest_run.py \
    --holdout --compare-vbt
```

Expected holdout results (G1+G2+G7+G9, as of 2026-03-29):
- VBT: Sharpe 1.010, MDD -4.9%, 566 trades
- NT: expected ≥ 95% trade match, Sharpe drift ≤ 0.05

---

## 5. Historical Baseline (W1–W6, pre-G7)

This is the validated baseline from `feature/nt-core-integration` HEAD before G7 addition.
After G7 is applied, a new baseline run must be recorded and this table updated.

| Window | VBT Trades | NT Trades | Diff | VBT Sharpe | NT Sharpe | Drift |
|--------|-----------|----------|------|-----------|----------|-------|
| W1 | 0 | 0 | 0 | — | — | 0 |
| W2 | 0 | 0 | 0 | — | — | 0 |
| W3 | 506 | 504 | -2 | -0.148 | -0.115 | 0.033 |
| W4 | 618 | 618 | 0 | 1.344 | 1.329 | 0.015 |
| W5 | 856 | 855 | -1 | 3.139 | 3.143 | 0.004 |
| W6 | 725 | 722 | -3 | 1.709 | 1.719 | 0.010 |
| **Total** | **2705** | **2699** | **-6** | — | — | **max 0.032** |

Gate stack at baseline: G1+G2+G9 (no G7).
G7 is expected to reduce trade counts by ~24% based on holdout analysis (745 → 566 trades in W7–W9).
A new W1–W6 baseline run with G7 applied should be recorded when resources allow.

---

## 6. Critical Reminders

- **Never change signal parameters** (donchian_n, atr_len, atr_mult, stoploss, btc_sma_bars) without
  full WF revalidation from W1 to holdout.
- **ATR stop fraction is FIXED from entry** — do not add dynamic stop updates. This was the root
  cause of an 88-trade gap in W5 (Lesson L2 in `lessons.md`).
- **preload_end_ts_ns must always be set** in backtest config to prevent future-data leakage
  (Lesson L10 in `lessons.md`).
- **Run tests before and after any change:**
  ```bash
  cd /home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration && \
  python3 -B -m pytest tests/custom_layer/ -q --tb=short
  ```
