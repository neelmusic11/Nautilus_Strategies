# S7 FundingRateArb Cnc P1 -- Strategy Reference

_Consolidated strategy document. Last updated: 2026-03-27._

---

## 1. Overview

S7 is a **cash-and-carry funding rate arbitrage** strategy on Binance perpetual futures. It exploits the structural bullish bias of retail crypto traders: because retail participants persistently hold leveraged long positions, they pay an 8-hourly funding fee to short sellers -- averaging 12-16% per year across 16-20 major assets.

The strategy enters a delta-neutral position (short futures + long spot simultaneously) when the futures-to-spot basis exceeds a no-arbitrage fee threshold, then holds until the basis converges back to zero. Both basis convergence and funding income contribute to returns.

**Source papers:**

| Paper | Reference | Contribution |
|-------|-----------|-------------|
| He, Manela, Ross, von Wachter (2024) | arXiv:2212.06888v6 | Entry/exit signal (rho threshold), fee-implied bounds, cash-and-carry mechanics |
| Borrageiro, Firoozye, Barucca (2022) | arXiv:2201.04699v4 | ESN+RRL position sizing, EKF online adaptation, reward function |

**Strategy ID:** `fra_cnc_p1` (FundingRateArb Cash-and-Carry Phase 1)

**Implementation phases completed:** Phase 1 (binary C&C), Phase 2 (rule-based sizer), Phase 3 (Nautilus cross-validation), Phase 4 (ESN), Phase 5 (RRL+EKF), Phase 6 (IS/OOS holdout). Live dry-run active.

---

## 2. Signal Logic

### The rho signal (He et al. Eq. 8)

```python
rho = 1095 * log(futures_close / spot_close)    # annualised basis deviation
```

- `1095 = 3 * 365` (number of 8h funding periods per year)
- rho > 0: futures expensive vs spot (contango) -- short futures, long spot
- rho < 0: futures cheap vs spot (backwardation) -- long futures, short spot
- **NEVER** include `funding_rate` in the rho signal -- it is a consequence, not the signal

### Entry rules

| Condition | Direction | Action |
|-----------|-----------|--------|
| rho > +179.2%/yr | pos_dir = +1 | Short futures + Long spot (cash-and-carry) |
| rho < -179.5%/yr | pos_dir = -1 | Long futures + Short spot (reverse carry) |

Both legs are placed simultaneously. The spot hedge scales 1:1 with futures position size.

### Exit rule

Exit when **rho returns to zero** (not back to the entry threshold):

```python
exit_now = (pos_dir * rho <= 0)    # basis has reversed -- mispricing closed
```

99% of exits are EXIT_RHO_ZERO; 1% are EXIT_EOD (end-of-data in backtests only).

### Fee constants (He et al. Table 3, High tier -- retail maker)

```python
FEE_HIGH_RT    = 2 * (0.000675 + 0.000144)           # 0.001638 (0.1638% round-trip)
RHO_U_HIGH     = 1095 * log(1 + FEE_HIGH_RT)         # +179.2%/yr
RHO_L_HIGH     = 1095 * log(1 - FEE_HIGH_RT)         # -179.5%/yr
```

### Sharpe ratio (active-only, Lucca-Moench 2015)

```python
active_mask = (position != 0)
mu    = active_pnl.mean()
sigma = active_pnl.std()
N_a   = active_mask.mean() * 1095    # active fraction * periods/year
SR    = (mu / sigma) * sqrt(N_a)
```

Computed ONLY on in-position bars. Flat periods are excluded. This is the method used in He et al. Table 6.

### P&L decomposition

```
total_pnl  = funding_pnl + conv_pnl + fee_pnl
funding_pnl = pos_dir * funding_rate_8h                    # carry income (dominant)
conv_pnl    = pos_dir * (basis_prev - basis_curr)          # basis convergence
fee_pnl     = -FEE_HIGH_RT * size                          # maker fee, both legs
```

Funding is the dominant return source across all assets (38-69% of total return). Price convergence is secondary but consistently positive.

---

## 3. Configuration

**Config file:** `fra_cnc_p1_config.yaml`

```yaml
strategy_path: "FundingCarryP1:FundingRateArb_Cnc_P1"
config_path:   "FundingCarryP1:FundingRateArb_Cnc_P1Config"
account:       dual    # spot + futures venues required

strategy:
  entry_threshold: 1.7921       # +/-179.2%/yr
  fee_rt:          0.001638     # 0.1638% round-trip (maker)
  both_directions: true         # contango + backwardation
  notional_usdt:   50           # USDT per leg per asset
  warmup_bars:     24           # 1 day of 1h bars before signal activates
  assets: [BTC, ETH, XRP, LTC, ADA, DOGE, LINK, UNI, AAVE, ETC,
           ATOM, NEAR, DOT, AVAX, FIL, BCH, SNX, SEI, CRV, FET]
  asset_trade_starts:
    FIL: "2021-01-01"           # BUG-S7-002: skip 2020 listing artifacts

nui:
  strategy_id:  "fra_cnc_p1"
  display_name: "FundingRateArb Cnc P1"
  db_path:      "/app/nui_db/nautilus_ui.sqlite"
```

**Account type:** `dual` -- requires both BINANCE_SPOT and BINANCE_FUTURES venues. Spot instruments: `{SYM}USDT.BINANCE_SPOT`. Futures instruments: `{SYM}USDT-PERP.BINANCE_FUTURES`.

**Universe:** 20 assets (original 16 from GATE 0.1 + 4 extended). SOL excluded (FTX event dragged mean carry to 0.2%/yr). FIL restricted to 2021+ (extreme listing-period basis in 2020).

---

## 4. Key Parameters

| Parameter | Value | Source | Do Not Change Without |
|-----------|-------|--------|-----------------------|
| PERIODS_PER_YR | 1095 | He et al. (kappa = 3 x 365) | Paper derivation |
| FEE_HIGH_RT | 0.001638 | He et al. Table 3, High tier | Full backtest |
| RHO_U_HIGH | +179.2%/yr | Derived from FEE_HIGH_RT | Fee tier change |
| RHO_L_HIGH | -179.5%/yr | Derived from FEE_HIGH_RT | Fee tier change |
| PAYMENT_HOURS | [0, 8, 16] UTC | Binance funding schedule | Exchange change |
| PAPER_START | 2020-01-01 | Data availability | -- |
| PAPER_END | 2024-03-11 | He et al. data cutoff | -- |

**Phase 2 sizer parameters (rule-based Borrageiro approximation):**

| Parameter | Value | Purpose |
|-----------|-------|---------|
| EXCESS_Q_HIGH | 0.90 | IS q90 of excess carry (top-decile threshold) |
| DEFAULT_VOL_FLOOR | 1.50 | Penalise only crash-level vol >= 150%/yr |
| MIN_SIZE | 0.10 | Skip entry if computed size < 10% of max |
| MAX_SIZE | 1.00 | Upper bound on position multiplier |
| VOL_LOOKBACK_BARS | 90 | 30 days x 3 bars/day |

**Phase 4/5 ESN+RRL parameters (from Borrageiro):**

| Parameter | Value | Purpose |
|-----------|-------|---------|
| n_hidden | 100 | Reservoir units |
| n_back | 10 | Feedback connections from past positions |
| sparsity | 0.75 | 75% of reservoir weights zeroed |
| spectral_radius | < 1.0 | Guarantees echo state property |
| beta (Ridge) | 1 | EKF initialization |
| tau (EKF decay) | 0.999 | Exponential decay factor |
| lambda (risk) | 0.00001 | Risk appetite in quadratic utility |

---

## 5. Backtest Results

### Phase 1: Binary C&C (16 assets, 2020-01 to 2024-03)

| Metric | Value |
|--------|-------|
| Mean Sharpe (16 assets) | 8.16 |
| Mean Ann Return | 18.3%/yr |
| Mean Max DD | -0.75% |
| Total trades | 1,275 |
| Win rate | 94.5% |
| Walk-forward: 14/14 windows positive | 100% |
| WF Mean OOS Sharpe | 9.50 |
| WF IS/OOS Pearson r | 0.600 |
| $10,000 equity (4.19 yr) | $20,029 |

**Per-asset highlights (Phase 1):**

| Asset | SR | Ann Ret% | MDD% | Active% | Trades |
|-------|-----|---------|------|---------|--------|
| BTC | 6.61 | 10.4% | -0.35% | 20.2% | 15 |
| ETH | 7.74 | 13.6% | -0.70% | 26.4% | 22 |
| ADA | 9.35 | 17.1% | -0.31% | 23.9% | 65 |
| DOT | 9.45 | 18.9% | -0.37% | 33.7% | 90 |
| BCH | 5.06 | 18.2% | -2.00% | 39.6% | 63 |

### Phase 2: Rule-based sizer (conditionally validated)

| Metric | Phase 1 | Phase 2 | Change |
|--------|---------|---------|--------|
| Mean Sharpe | 8.16 | 7.75 | -0.41 |
| Mean Ann Return | 18.3%/yr | 9.66%/yr | -8.6pp |
| Mean Max DD | -0.75% | -0.50% | Better |
| WF OOS SR (mean) | 9.50 | 9.73 | Better |
| Avg position size | 1.00x | 0.506x | Sizer active |
| Skip rate | 0% | 46% | -- |

IS (2020-22): 15/16 assets SR improved (+1.795 mean). OOS (2022-24): 16/16 SR > 0, sizer correctly dormant (avg_size = 0.981). BCH transformed: SR 5.06 -> 8.97, MDD -2.00% -> -0.23%.

### Phase 4+5: ESN + RRL+EKF

| Metric | P1 | P4 (ESN) | P5 (RRL+EKF) |
|--------|-----|---------|-------------|
| Mean SR | 8.050 | 7.847 | **8.113** |
| Best SR | -- | 7.999 | **8.113** |
| Assets improved vs P4 | -- | 5/16 | 9/16 |
| WF OOS % positive | -- | 99% | 99% |

Phase 6 holdout (IS 2020-22, OOS 2023-Mar24): P5 OOS SR = 6.73 (beats P4 = 6.71, P1 = 6.68). BCH: P4 collapses (3.8) but P5 rescues (6.1).

### Regime performance (16-asset portfolio)

| Regime | % Time | SR | Ann Ret% | MDD% | Trades |
|--------|--------|-----|---------|------|--------|
| Choppy | 45.2% | 9.93 | 26.4% | -0.62% | 732 |
| Bull | 28.2% | 8.09 | 18.3% | -1.12% | 289 |
| Bear | 9.2% | 4.34 | 5.3% | -0.19% | 125 |
| Ranging | 6.3% | 2.50 | 2.4% | -0.14% | 29 |

Strategy is profitable in ALL regimes. In 2022 bear, 15/16 assets had zero trades (correct behavior -- rho never exceeded threshold).

### Nautilus BacktestNode cross-validation

| Config | Nautilus SR | VBT SR | Gap | Result |
|--------|-------------|--------|-----|--------|
| P1 4-asset | 5.866 | 5.24 | 12% | PASS |
| P2 4-asset | 6.167 | ~7.95 | 22% | PASS |
| P1 16-asset | 3.504 | ~5.56 | 37% | PASS (>= 60%) |
| P2 16-asset | 2.718 | ~2.81 | 3.3% | PASS |

---

## 6. Known Issues and Lessons

### Critical formula lessons

1. **rho = log(F/S) x 1095 ONLY** -- never include funding_rate in the signal. Adding it double-counts. (Lesson 1)

2. **Sharpe must be active-only** -- computing over all bars (including flat periods) inflates SR by 3-4x. (Lesson 2)

3. **Exit at rho = 0, not at entry threshold** -- He et al. Figure 4 explicitly shows the exit boundary at zero. (Lesson 4)

4. **Both directions required** -- paper's Table 6 is "unrestricted" (pos_dir = +/-1). Table 8 (long-spot-only) has lower SR. (Lesson 5)

5. **Naked short universally fails** -- price vol (35-65%/yr) overwhelms carry income (6-16%/yr). BTC naked short SR = -0.69, ETH = -3.06. The spot leg is essential. (Lesson 10)

### Implementation lessons

6. **FIL start date must be 2021-01-01** -- 2020 listing events create extreme basis (mean|rho| = 207%/yr vs 58-88 for others), MDD = -9.79%. (BUG-S7-002)

7. **Nautilus venue setup** -- must use `venue=Venue("BINANCE_SPOT")` and `venue=Venue("BINANCE_FUTURES")` separately for data/exec clients, with `InstrumentProviderConfig(load_all=True)`. (BUG-S7-003)

8. **Nautilus BacktestDataConfig** -- use ONE config with all bar_types in a single list. Separate configs per bar type cause each bar to be delivered N times, inflating hold_bars and corrupting SR. (Lesson 22)

9. **Partial fill risk (BUG-S7-001)** -- Nautilus sets pos_dir before order confirmation. If futures leg fills but spot rejects, strategy holds unhedged directional position. No rollback mechanism. Risk Score: HIGH.

10. **2023 zero-trade periods are NORMAL** -- BTC/ETH/XRP/DOGE had zero trades in 2023 because rho never exceeded +-179%/yr. This is correct He et al. gate behavior, not a bug.

11. **Carry edge decays ~11%/yr** (He et al. Table 10) -- |rho| shrinks over time as institutional arbitrageurs compress the basis. By 2026+, fewer entries expected. EKF adaptation (Phase 5) helps but cannot prevent structural decay.

12. **Win rate ~94-98% is normal** for C&C -- not evidence of overfitting. The delta-neutral hedge means nearly every trade profits from basis convergence + funding.

13. **Phase 2 sizer is regime-conditional** -- works well in high-carry bull regimes (IS: +1.795 SR improvement) but is correctly dormant in low-carry regimes (OOS avg_size = 1.0). Full-period delta SR = -0.289 masks this regime dependency.

14. **EKF carry_t must be annualised** -- `carry_t = funding_rate * PERIODS_PER_YR`. Using raw 8h funding rate produces wrong reward scaling. (Lesson 30)

---

## 7. Architecture

### Integration with universal runner

S7 uses the NautilusTrader universal runner (`run.py`). The config YAML specifies:

```yaml
strategy_path: "FundingCarryP1:FundingRateArb_Cnc_P1"    # module:class
config_path:   "FundingCarryP1:FundingRateArb_Cnc_P1Config"
account:       dual                                        # spot + futures
```

The runner dynamically imports the strategy class via `importlib` and configures dual-venue TradingNode with BINANCE_SPOT and BINANCE_FUTURES clients.

### File structure

```
S7_FundingCarryP1/
  FundingCarryP1.py            -- NautilusTrader Strategy subclass (S7CarryArbitrage)
  fra_cnc_p1_config.yaml       -- Production config
  fra_cnc_p1_config_dev.yaml   -- Dev config
  STRATEGY.md                  -- This file
```

### Signal flow

```
Every 1h bar received:
  1. Compute rho = log(F/S) * 1095 for each asset
  2. Check warmup (>= 24 bars since subscription)
  3. If not in position:
     - If |rho| > entry_threshold: compute direction, enter both legs
  4. If in position:
     - If pos_dir * rho <= 0: exit both legs (basis converged)
  5. Report to NautilusUI via SDK (heartbeat, position updates)
```

### Data dependencies

| Data | Source | Frequency |
|------|--------|-----------|
| Spot OHLCV 1h | Binance spot via NautilusTrader | Live streaming |
| Futures OHLCV 1h | Binance futures via NautilusTrader | Live streaming |
| Funding rate | Binance futures (8h settlement) | Every 8h at 00/08/16 UTC |

Backtest data: Freqtrade feather files in `data/binance/` and `data/binance/futures/`.

### ML model files (Phase 4/5)

```
ml_models/s7_esn_{ASSET}_2022-12-31.pkl    -- 16 trained ESN models (IS end 2022-12-31)
freqaimodels/s7_esn.py                      -- ESN class (100 units, sparsity 0.75)
freqaimodels/s7_features.py                 -- 6 features (log_return, funding, carry_excess,
                                               log_vol_ratio, rv_20h, basis)
freqaimodels/s7_rrl.py                      -- RRLEKF class (Borrageiro Algorithm 1)
```

---

## 8. Deployment

### Docker

The strategy runs in a NautilusTrader container via the universal runner. Production compose file references the shared `nautilus-runner:latest` image.

Key container configuration:
- **Image:** `nautilus-runner:latest`
- **Account:** dual (spot + futures venues)
- **DB mounts:** `binance_master_data.sqlite` (read-only), NautilusUI DB (read-write)
- **Secrets:** Binance API key/secret via Docker secrets (never hardcoded)
- **Container hardening:** `read_only: true`, `cap_drop: [ALL]`, `security_opt: [no-new-privileges:true]`, `tmpfs: [/tmp]`
- **Memory limit:** 1024M

### Running

```bash
# Via universal runner
python run.py --config fra_cnc_p1_config.yaml --demo

# Via Docker compose
docker compose -f ops/deployments/fra_cnc_p1.docker-compose.yml up -d

# Full stack
bash ops/scripts/start_stack.sh
```

### Healthcheck

```yaml
healthcheck:
  test: ["CMD", "python", "-c", "import os; assert os.path.exists('/tmp/heartbeat')"]
  interval: 15m
  timeout: 10s
  retries: 3
  start_period: 120s
```

NautilusUI heartbeat: 10-minute timer writes to NUI database. Dashboard shows strategy online/offline status.

### Monitoring

- **NautilusUI dashboard:** `fra_cnc_p1` registered, shows heartbeat + open positions + equity
- **Watchdog cron:** `ops/scripts/watchdog.sh` runs every 5 minutes, restarts unhealthy containers
- **Key metrics to watch live:**
  - Mean carry per trade (should be > 0.1% per RT)
  - Active % (expect 20-40% in normal markets, 0-5% in bear)
  - Both legs filling simultaneously (partial fill = unhedged risk)

### Known operational risks

| Risk | Severity | Mitigation |
|------|----------|------------|
| Partial fill (one leg only) | HIGH | Monitor fill ratio; manual intervention if unhedged |
| Funding mechanism change | CRITICAL | Strategy collapses; monitor mean carry weekly |
| Edge decay (-11%/yr) | MEDIUM | EKF adapts; fewer trades expected by 2026+ |
| Exchange outage mid-position | MEDIUM | Max hold timer (not yet implemented in live) |
| Dead-zone periods (months of 0 trades) | LOW | Normal; no capital at risk when flat |

---

_Consolidated from 11 source documents on 2026-03-27._
_Papers: arXiv:2212.06888v6 (He et al.) + arXiv:2201.04699v4 (Borrageiro et al.)_
