# AdaptiveTrend V11 HO — Consolidated Strategy Reference
_Last updated: 2026-07-17_

---

## 0. Operational Status

- NT-V3 live source path: `strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/` (relative to the `Nautilus_Strategies/` repo root; mounted into containers at `/app/strategies`)
- Current ownership hardening: AT-V11 mints restart-safe HEDGING `PositionId`s, scopes NT cache open-position lookups by `StrategyId`, and persists live `_S6EntryMetadata.symbol` across restarts.
- Deployment note: strategy containers bind-mount the host `Nautilus_Strategies/strategies` directory into the container at `/app/strategies`. The host path is operator-specific — set via the `STRATEGIES_DIR` env var in `.env` (see `docker-compose.yml` strategy services). Changes in the old integration repo are not live until synced here and the container is restarted.

## 1. Overview

AdaptiveTrend V11 HO is a **monthly-rebalanced long-only live momentum strategy** on cryptocurrency perpetual futures, based on arXiv paper 2602.11708v1 ("Systematic Trend-Following with Adaptive Portfolio Construction"). The research model can still form a short plan, but live config now blocks new short entries.

It runs on **6-hour bars**, holds up to **10 longs + 0 shorts** simultaneously, and exits exclusively via **ATR trailing stops**. Three layers compose the full system:

1. **V9a Core** -- paper-faithful Algorithm 1 (momentum signal, grid-search calibration, ATR stop)
2. **V11 RegimeGuard** -- 4-state BTC regime classifier that adjusts position sizing
3. **HO (AJ Carry Gate)** -- funding rate carry signal that further scales position size

**Production baseline (2020--2026):** Sharpe 0.931, MDD -15.94%, Calmar 1.222, $10k to $29,529.

**Class MRO**: `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../../shared/MIXIN_ORDER.md) for canonical order + update procedure.

---

## 2. Signal Logic

### 2.1 Monthly Calibration (1st of each month, 00:00 UTC)

1. **Build universe**: all USDT perps with >=5M USD 6H volume, >=6 months listing age, not blacklisted
2. **Rank longs**: top-15 candidates by CMC market cap
3. **Rank shorts**: bottom-15 by CMC market cap, with quality filters (no meme prefix, >=18mo age, prior-month gain <30%, volume spike <10x, monthly vol cap <50%)
4. **Grid-search** each candidate using prior calendar month's bars:
   - theta in {0.01, 0.02, 0.04, 0.06, 0.08} (momentum threshold)
   - alpha in {1.5, 2.0, 2.5, 3.0, 3.5} (ATR multiplier)
   - L in {5, 10, 20, 40} (momentum lookback bars)
   - 100 combinations per symbol; alpha >= ALPHA_FLOOR (2.5) enforced
5. **Select**: top 10 longs (IS-Sharpe >= 1.3). Short-plan calibration may still be logged by the research model, but `max_short_trades: 0` blocks new short entries in live execution.
6. **Compute regime** from BTC bar history (see Section 3)
7. **Compute carry multiplier** from funding rates (HO variant only)

### 2.2 Entry Rules (every 6H bar)

- Symbol must be in the calibrated plan for current month
- Max 1 entry per symbol per month
- Entry signal: `MOM = (close - close[L]) / close[L]`; live entries are long-only (`MOM > theta`)
- Initial ATR stop: `close - alpha * ATR` for longs
- **Position weight = base_weight x regime_mult x carry_mult**
- Capital: 70% to the long sleeve under the current model; the 30% short sleeve is inactive/unallocated in live long-only config.

### 2.3 Exit Rules

- **ATR trailing stop is the ONLY exit mechanism**
- Stop ratchets: `stop = max(stop, close - alpha * ATR)` for longs (every bar)
- Positions carry across month boundaries -- never force-closed at month end
- `entry_after` carryover: if a symbol exits mid-month, re-entry is blocked until after the exit timestamp (inclusive: `bar_ts <= entry_after`)
- The exchange hard-floor stop is intentionally disabled in live config: `hard_floor_pct: 0.0`. The original/backtest intention is ATR-only exits; a separate hard-floor can block normal ATR exits through the open-exit gate unless the safety-order path is separately validated.

### 2.4 Carry Gate (HO variant)

Scales position size based on 168-bar rolling average of 8h funding rates. AJ-optimised parameters:

| Carry Level | Multiplier | Effect |
|-------------|-----------|--------|
| Low carry | 0.4x | Reduce position (weak tailwind) |
| High carry | 0.8x | Moderate position |
| Very high (tailwind) | 1.3x | Boost position |
| Negative (headwind) | 0.7x | Reduce position |

CCV validation: rho=0.611, p=0.0002. All 25 parameter combos beat baseline OOS. Carry gate confirmed safe to deploy.

---

## 3. Regime States

Computed **once per month** from BTC 6H bar history. Two signals:
- **Trend**: BTC close vs 200-bar SMA (50 days). Above = Bull.
- **Volatility**: ATR percentile rank over 168-bar window (42 days). Rank < 40th pct = Stable.

| State | Condition | Long Mult | Short Mult | Interpretation |
|-------|-----------|-----------|------------|----------------|
| **A** | Bull + Stable | 1.00x | 1.00x | Best environment -- full size |
| **B** | Bull + Chaotic | 0.70x | 0.70x | Trend intact but volatile -- reduce |
| **C** | Bear + Stable | 0.50x | 1.00x | Protect longs; shorts benefit |
| **D** | Bear + Chaotic | 0.00x | 0.50x | No new longs; cautious shorts only |

**Distribution (2020--2026):** A ~52%, B ~22%, C ~16%, D ~10%.

State D was observed in 9 months. Long trades in those months would have lost -$4,646 in the baseline. V11 blocked them. State D shorts: 20 trades, net +$354, 45% WR -- justifies dhybrid (0.50x) over fully flat.

---

## 4. Key Parameters

### V9a Core (immutable)

| Parameter | Value | Meaning |
|-----------|-------|---------|
| GAMMA_L | 1.3 | Min IS-Sharpe for long candidates |
| GAMMA_S | 1.7 | Min IS-Sharpe for short candidates |
| MAX_LONG_TRADES | 10 | Max simultaneous longs |
| MAX_SHORT_TRADES | 0 | Live short entries disabled; existing shorts, if any, remain managed for exit/recovery |
| LAMBDA | 0.70 | Capital fraction to longs |
| ALPHA_FLOOR | 2.5 | Min ATR multiplier for stops |
| ATR_WINDOW | 14 | Wilder's ATR period (alpha = 1/k, NOT 2/(k+1)) |
| FEE_RATE | 0.0004 | Taker fee per side |
| MIN_VOL_USDT_6H | 5,000,000 | Min 6H volume for universe |
| MIN_LISTING_MONTHS | 6 | Min months listed to qualify |

### Live Runtime Guardrails

| Parameter | Value | Meaning |
|-----------|-------|---------|
| hard_floor_pct | 0.0 | Exchange hard-floor disabled; ATR trailing stop remains the only strategy exit |
| calibration_lookback_days | 365 | Long-only calibration lookback; 730d is only required for the 18-month short-quality filter |
| daily_kill_threshold | 0.08 | Fleet field present but S6 uses its own -25% circuit breaker |
| g1_enabled | false | Fleet G1 toggle present for schema/NUI uniformity; S6 does not use it for entries |

### V11 Regime (immutable)

| Parameter | Value | Meaning |
|-----------|-------|---------|
| REGIME_SMA_BARS | 200 | BTC SMA window (50 days at 6H) |
| REGIME_ATR_BARS | 168 | ATR percentile lookback (42 days at 6H) |
| REGIME_VOL_THRESHOLD | 0.40 | ATR rank < 40th pct = Stable |
| REGIME_D_SHORT_MULT | 0.50 | State D short multiplier (dhybrid) |

### HO Carry Gate (AJ-optimised)

| Parameter | Value | Meaning |
|-----------|-------|---------|
| CARRY_ROLL | 168 | Funding rate rolling window (56 days) |
| LO_MULT | 0.4 | Low-carry scale |
| HI_MULT | 0.8 | High-carry scale |
| UP_MULT | 1.3 | Very-high-carry (tailwind) scale |
| DN_MULT | 0.7 | Negative-carry (headwind) scale |

---

## 5. Configuration

### YAML Config Fields

```yaml
strategy:
  name: "AdaptiveTrendV11_HO"
  version: "v11_ho_binance"

data:
  db_path: "db/binance_master_data.sqlite"       # market data (mounted :ro)
  trades_db_path: "trades/at_v11_ho_trades.sqlite" # strategy trades (:rw)

runtime:
  poll_interval_secs: 1800    # check for new bars every 30 min
  recovery_mode: true         # DB-first crash recovery
```

### Universe & Symbol Map

- **Universe source**: CMC market cap rankings (CoinGecko daily overwrites CMC for dates >= 2025-03-16)
- **MCap merge priority**: CoinGecko > CMC live > CMC hist_csv
- **Blacklisted**: BNB (all backtest runs)
- **Structural longs**: ETH, SOL, BNB, XRP, ADA, AVAX always eligible for long universe

---

## 6. Backtest Results

### Summary Table (2020--2026, $10k start, bar-by-bar walk-forward)

| Variant | Sharpe | MDD | Calmar | Final Equity | Trades |
|---------|--------|-----|--------|-------------|--------|
| V9a (no regime) | 0.686 | -33.1% | 0.512 | $25,889 | 459 |
| V11 regime_dhybrid | 0.875 | -18.2% | 0.922 | $25,725 | 420 |
| **V11 HO (AJ carry)** | **0.931** | **-15.94%** | **1.222** | **$29,529** | **420** |

### Year-by-Year (V11 HO)

| Year | V9a | V11 dhybrid | V11 HO | Market Context |
|------|-----|-------------|--------|----------------|
| 2020 | +15.8% | +11.3% | -- | COVID recovery |
| 2021 | +48.3% | +34.9% | -- | Full bull |
| 2022 | -25.6% | -13.8% | -- | Bear (LUNA/FTX) |
| 2023 | +76.0% | +74.8% | -- | Recovery + bull |
| 2024 | +32.2% | +7.6% | -- | BTC ETF, alt season |
| 2025 | -4.7% | +5.9% | -- | Chop/bear |
| 2026 | -8.6% | -0.2% | -- | Continued bear |

**Key insight**: V11 sacrifices ~1.6pp total return over 6 years. In exchange: Sharpe +27%, MDD cut by 45%, Calmar +80%. The carry gate (HO) adds another 6.4% Sharpe and reduces MDD by a further 2.3pp.

### Bootstrap Robustness (V9a)

1,000-block bootstrap: Sharpe 95% CI = [-0.186, +1.249], P(Sharpe > 0) = 94.5%.

### IS/OOS Split

| Split | V9a Sharpe | V11 Sharpe | V11 MDD |
|-------|-----------|-----------|---------|
| IS: 2020--2022 | 0.418 | 0.536 | -18.22% |
| OOS: 2023--2026 | 0.925 | 1.161 | -8.46% |

V11 OOS Sharpe exceeds IS -- regime alpha is genuine, not overfit.

---

## 7. Walk-Forward Validation

**61 total runs** (30 periods x 2 variants + 1 rerun). Covers every regime: pure bear, recovery, bull, high-vol chaos, low-vol grind, CoinGecko era.

| Metric | V9a | V11 | Delta |
|--------|-----|-----|-------|
| Avg Sharpe (30 periods) | -0.389 | +0.301 | +0.690 |
| % Periods Positive Sharpe | 44.8% | 56.7% | +11.9pp |
| Avg MDD | -7.79% | -4.21% | +3.58% |
| Worst MDD | -25.63% | -14.08% | +11.55% |

**When V11 helps most** (delta > +1.0 Sharpe): Bear/chaotic markets (2022-Q1 +2.12, 2025-Q1 +3.16, 2026-H1 +2.48). Prevents over-allocation during downtrends.

**When V11 hurts** (delta < -1.0 Sharpe): Rapid bull breakouts (2024-H1 -1.69, 2024-Q1 -1.45). State B 0.70x sizing cuts alpha during fast directional moves without proportional MDD protection.

---

## 8. Research Roadmap Status

Nine overlay improvements were tested on V11 HO. **All rejected or neutral.** The AJ carry gate baseline stands as production.

| ID | Overlay | Result | Sharpe | Decision |
|----|---------|--------|--------|----------|
| T1-1 | ATR Winsorization | 0.828 (-11%) | Calmar improved but equity lower | REJECTED |
| T1-2 | TSMOM Veto Filter | 0.785 (-16%) | MDD -10.65% but trades cut 16% | REJECTED |
| T4-11 | CCV Carry Params | rho=0.611, p=0.0002 | All 25 combos beat baseline OOS | PASS (validation) |
| T2-4 | Vol-Targeted Sizing | 0.735 (-21%) | Under-weights high-return assets | REJECTED |
| T2-5 | Drawdown Scaler | 0.799 (-14%) | De-leverages at bottom, misses recovery | REJECTED |
| T2-6 | Short Funding Guard | 0.931 (0%) | Guard fires but never trims | NEUTRAL |
| T2-7 | BTC-Rally Suppressor | 0.952 (+2%) | Below +20% threshold; 2023 hurt | REJECTED |
| T2-8 | Wash Trading Filter | 0.923 (-1%) | Never fires on final pool | REJECTED |
| T3-9 | Residual Momentum | 0.826 (-11%) | Strips core BTC-correlated alpha | REJECTED |

**Pending (not yet tested)**: T1-3 Position Buffer Zone (turnover reduction, zero fit risk).

---

## 9. Known Issues & Lessons (Top 15)

1. **Wilder ATR alpha**: Must be `1/k`, NOT `2/(k+1)`. Wrong alpha = stops too tight, excessive false exits. (A2)
2. **Sharpe annualization**: `sqrt(n_trades x 12)`, not `sqrt(n_trades)` alone. (A3)
3. **Short universe = bottom-K by MCap**: Not top-K. Paper Algorithm 1 is explicit. (A5)
4. **No force-close at month end**: Destroys multi-month trends. Paper does not force-close. (A7)
5. **entry_after gate must be inclusive**: `bar_ts <= entry_after`, not strict `<`. Off-by-one allows same-bar re-entry. (A8)
6. **ALPHA_FLOOR = 2.5 is immutable**: Lower values (2.0) cut winners short; higher values are too loose. (V4b/V8a)
7. **CMC market cap is optimal ranking**: All alternatives tested (OI proxy, Amihud, composites) are worse. (V9b-V9f)
8. **2024 State D false positive**: Feb 2024 classified State D, missed post-ETF rally. Known cost of monthly regime; not fixable without intra-month update. (V11)
9. **Regime blocks ENTRY only, not exits**: Open positions continue under ATR stop regardless of mid-month regime change.
10. **Docker: never mount symlinks**: Containers cannot follow symlinks pointing outside their namespace. Always mount actual files directly. (Deployment bug)
11. **Trades DB must be separate from market DB**: `trades_db_path` must point to a writable volume; market DB is `:ro`.
12. **BTC warmup = 219 bars minimum**: SMA-200 + ATR window + margin. Runner loads 360 bars (90 days) for safety.
13. **IS-Sharpe formula bias**: Rewards high-turnover combos (short L). Not correctable without changing calibration scoring.
14. **Survivorship bias**: 546-symbol universe uses currently-listed perps. Delisted tokens (LUNA, FTT) absent. Understates historical drawdowns.
15. **Realistic net Sharpe**: Multiply gross Sharpe by ~0.85 for slippage + funding drag estimate.

---

## 10. Architecture

### NautilusTrader Integration

The strategy runs as a NautilusTrader `Strategy` subclass (`AdaptiveTrendV11_NT.py`, ~950 lines) that delegates all signal logic to `AdaptiveTrendV11HO`. Calibration loads all 650+ symbols from SQLite.

### Shared Framework

```
user_data/base/
  abstract_strategy.py    -- Strategy interface
  strategy_runtime.py     -- DB polling, equity tracking, DB-first crash recovery, position snapshots
  runtime_config.py       -- RuntimeConfig dataclass
  health.py               -- File-based liveness heartbeat
```

### Calibration Pipeline

```
Monthly boundary detected
  -> Load prior month's bars for all universe candidates
  -> Grid-search 100 param combos per symbol (theta x alpha x L)
  -> Rank by IS-Sharpe, apply GAMMA_L/GAMMA_S hurdles
  -> Compute BTC regime state (SMA-200 + ATR percentile)
  -> Compute carry multipliers from funding rates (HO only)
  -> Emit MonthPlan: list of (symbol, direction, params, weight)
```

### Data Pipeline (automated, no Freqtrade dependency)

| UTC | Script | Data |
|-----|--------|------|
| 00:07 | fetch_daily_mcap.py | CMC market caps |
| 00:30 | fetch_daily_mcap_cg.py | CoinGecko market caps |
| 01:00 | fetch_funding_rates.py | Funding rates (ccxt direct) |
| 01:30 | fetch_ohlcv.py | 6H OHLCV candles (ccxt direct) |

Central DB is the sole data store. Strategies mount it `:ro`; `data-updater` container is the sole writer.

---

## 11. Deployment

### Docker Stack

```bash
# Start everything (data-updater + strategies)
bash ops/scripts/start_stack.sh

# Rebuild + start
bash ops/scripts/start_stack.sh --build

# Stop
bash ops/scripts/start_stack.sh --stop

# Emergency restart single container
bash ops/scripts/emergency_restart.sh at-v11-ho-binance-dry
```

### Volume Mount Design

| Container | Market DB | Trades DB |
|-----------|-----------|-----------|
| data-updater | `:rw` (sole writer) | -- |
| strategy containers | `:ro` (reads only) | `./trades:rw` |

### Container Hardening

- `read_only: true` + tmpfs for /tmp
- `cap_drop: [ALL]` + `security_opt: [no-new-privileges:true]`
- Non-root user (UID 1000)
- Docker secrets for API keys (not env vars)
- `PYTHONDONTWRITEBYTECODE=1`
- HEALTHCHECK: `test -f /tmp/health && find /tmp/health -mmin -15`

### Monitoring

```bash
# Tail logs
docker logs -f at-v11-ho-binance-dry

# Check open trades
sqlite3 trades/at_v11_ho_trades.sqlite \
  "SELECT symbol, direction, weight, entry_price, status FROM live_trades WHERE status='open'"

# NautilusUI dashboard
http://localhost:8090
```

### Watchdog

`ops/scripts/watchdog.sh` runs as a */5 cron. Restarts unhealthy containers automatically.

---

## 12. Version History

| Version | Key Change | Result | Decision |
|---------|-----------|--------|----------|
| **V1** | First implementation (BTC SMA10/40 regime, static mcap) | OOS Sharpe -0.05 | Full rewrite |
| **V2** | Paper-faithful core (Wilder ATR, correct shorts, IS-Sharpe gates) | OOS Sharpe -1.02 | Foundation locked |
| **V3c** | Extended IS to 2020-2022, force-close tested | OOS Sharpe +0.91 | Force-close later removed |
| **V4b** | ALPHA_FLOOR = 2.0 | OOS Sharpe +0.83 | Floor raised to 2.5 |
| **V5a** | Liquidity filter (7.5M volume threshold) | OOS Sharpe +0.91 | Retained |
| **V6** | BTC dominance regime signal | No improvement | Rejected |
| **V7a-c** | Short volatility filters | OOS -0.30 to -1.03 | All rejected |
| **V7d** | Meme coin quality filter (5 filters) | Full Sharpe 0.58 | Designated baseline |
| **V8a-d** | ATR floor, blacklist, re-entry variants | OOS 0.36-0.81 | All except 2.5 floor rejected |
| **V9a** | MIN_VOL 7.5M -> 5M | **Full Sharpe 0.686, MDD -33.1%** | Active baseline |
| **V9b-f** | OI proxy, Amihud, composites | OOS 0.41-0.85 | All worse than CMC -- rejected |
| **V11** | 4-state BTC regime classifier (dhybrid) | **Sharpe 0.875, MDD -18.2%** | Production |
| **V11 HO** | AJ carry gate (funding rate sizing) | **Sharpe 0.931, MDD -15.94%** | **Current production** |

**Paper gap explanation**: Paper Sharpe 2.41 vs our 0.931. Root cause: paper's short universe included LUNA/FTT/STEPN (-80-95% crashes in 2022). Our 546-pair universe excludes these. Data limitation, not code bug.

---

_Sources: STRATEGY_REFERENCE.md, USER_MANUAL.md, lessons.md, BACKTEST_SUMMARY.md, BACKTESTING_METHODOLOGY.md, RESEARCH_IMPROVEMENT_ROADMAP.md, VERSION_LOG.md, WALKFORWARD_VALIDATION_2026-03-17.md_
