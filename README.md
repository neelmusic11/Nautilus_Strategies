# Nautilus Strategies

**Private strategy implementations** for the [Nautilus_Trader_V2_Dev](https://github.com/neelmusic11/Nautilus_Trader_V2_Dev) trading system. 4 production strategies + 11 Strategy League backtesting ports on NautilusTrader/Binance.

> **Status (2026-04-11):** All 4 strategies deployed on Binance Demo. S6 is primary alpha. S7 dry-run active. S1/S11 in forward-test. Strategy League 10/10 ported, WF sweep pending.

---

## Contents

1. [Portfolio Overview](#1-portfolio-overview)
2. [Strategy Details](#2-strategy-details)
   - [S6 — AdaptiveTrend V11 HO](#s6--adaptivetrend-v11-ho)
   - [S1 — VisionDonchian V1C + V1.2 Bidir](#s1--visiondonchian-v1c--v12-bidir)
   - [S7 — FundingCarry P1](#s7--fundingcarry-p1)
   - [S11 — ns4dca CTL](#s11--ns4dca-ctl)
3. [Strategy League](#3-strategy-league)
4. [Shared Components](#4-shared-components)
5. [Research](#5-research)
6. [Tests](#6-tests)
7. [Deployment](#7-deployment)
8. [Backtest Methodology](#8-backtest-methodology)

---

## 1. Portfolio Overview

| Strategy | Timeframe | Direction | Venue | Mode | Backtest Sharpe | Backtest MDD |
|----------|-----------|-----------|-------|------|-----------------|--------------|
| **S6** AdaptiveTrend V11 HO | 6h bars | Long + Short | Binance | Demo dry-run | **0.931** | **-15.94%** |
| **S1** VisionDonchian V1C | 1h bars | Long only | Binance | Demo dry-run | 0.888 | -4.0% |
| **S1** VisionDonchian V1.2 Bidir | 1h bars | Long + Short | Binance | Demo dry-run | — | — |
| **S7** FundingCarry P1 | 8h funding | Cash-and-carry | Binance | Demo dry-run | **8.16** (mean) | -0.75% |
| **S11** ns4dca CTL | 5m bars | Long (DCA) | Binance | Demo dry-run | 1.851 (WF mean) | -6.08% |

**Combined portfolio (backtested):** Sharpe ~1.506, MDD ~-6.2%, CAGR ~+25% ($10k pool, 60/40 allocation).

---

## 2. Strategy Details

### S6 -- AdaptiveTrend V11 HO

**File:** `strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/AdaptiveTrendV11_NT.py`

**What it is:** Momentum/regime strategy trading top-K long and bottom-K short crypto assets on Binance 6h bars, guided by a 4-state BTC regime classifier and CWM carry gate.

**Academic basis:** arXiv:2602.11708v1 (Adaptive Trend Following), Section 3. Key choices: Wilder ATR (alpha=1/k), short universe = bottom-K by mcap, no month-end force-close, regime scales size (not entry).

**Backtest results (2020-01 to 2026-04, $10k start):**

| Variant | Sharpe | MDD | Calmar | Trades | $10k to |
|---------|--------|-----|--------|--------|---------|
| V9a baseline | 0.635 | -17.8% | -- | -- | -- |
| V11 regime_dhybrid | 0.875 | -18.22% | 0.922 | 420 | $25,725 |
| **V11 HO (AJ carry)** | **0.931** | **-15.94%** | **1.222** | **420** | **$29,529** |

**4-state regime classifier (BTC SMA-200, ATR rank vs 40th pct):**

| State | Condition | Long | Short |
|-------|-----------|------|-------|
| A | Bull + Stable | 1.00x | 1.00x |
| B | Bull + Chaotic | 0.70x | 0.70x |
| C | Bear + Stable | 0.50x | 1.00x |
| D | Bear + Chaotic | 0.00x | 0.50x |

**AJ carry gate params (grid-searched, 25 combos):** `carry_lo=0.4, carry_hi=0.8, carry_up=1.3, carry_dn=0.7`

**Walk-forward (60 runs, blind OOS):** Mean Sharpe 1.161, worst -0.12, 57/60 positive (95%).

**Immutable constants (do not change without full backtest):**
```python
REGIME_SMA_BARS = 200, REGIME_ATR_BARS = 168, REGIME_VOL_THRESHOLD = 0.40
MIN_VOL_USDT_6H = 5_000_000, MAX_LONG_TRADES = 10, MAX_SHORT_TRADES = 5, ALPHA_FLOOR = 2.5
```

---

### S1 -- VisionDonchian V1C + V1.2 Bidir

**Files:**
- `strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1C_NT.py` -- V1C long-only
- `strategies/S1/S1_VisionDonchian_Binance/VisionDonchianV1_2_NT.py` -- V1.2 bidirectional

**What it is:** Donchian channel breakout on 1h bars with ATR trailing stop, BTC trend gate (G1), volume gate (G9), funding crowding gate (G2), and capacity cap.

**Gate stack (NT implementation):** G1 (BTC EMA trend) -> G9 (24h volume) -> G2 (funding crowding) -> max_open_trades -> SUBMIT

**V1.2 Bidir additions:** Short reverse Donchian in bear regimes (State C/D), with additional short-specific filters (F1/F2/persist-14d).

**Backtest:** V1C holdout PASS -- Sharpe 0.888, MDD -4.0%.

---

### S7 -- FundingCarry P1

**File:** `strategies/S7/S7_FundingCarryP1/FundingCarryP1.py`

**What it is:** Cash-and-carry arbitrage on Binance perpetual futures. Exploits structural bullish bias: when futures premium > fee threshold, short futures + long spot to earn premium convergence + 8h funding payments.

**Academic basis:** He et al. arXiv:2212.06888v6 (entry criterion: rho = 1095 x log(F/S)), Borrageiro arXiv:2201.04699v4 (ESN/RRL sizing).

**Universe:** 16 Binance assets (BTC, ETH, XRP, LTC, ADA, DOGE, LINK, UNI, AAVE, ETC, ATOM, NEAR, DOT, AVAX, FIL, BCH). SOL excluded (FTX collapse bias). FIL restricted to 2021+.

**Key results (Phase 1, binary size, 2020-2024):**

| Metric | Value |
|--------|-------|
| Mean Sharpe (16 assets) | **8.16** |
| Mean Ann Return | 18.3%/yr |
| Mean Max DD | -0.75% |
| Win rate | 94.2% |
| Walk-forward (14/14 positive) | 100% |

**Key signal formula:**
```python
rho_ann = np.log(fut_close / spot_close) * 1095   # NEVER add funding_rate
# Entry: rho > +179.2%/yr (long carry) or rho < -179.5%/yr (short carry)
# Exit:  pos_dir * rho <= 0  (crosses zero, NOT back to threshold)
FEE_HIGH_RT = 2 * (0.000675 + 0.000144)  # 0.001638
```

---

### S11 -- ns4dca CTL

**File:** `strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py`

**What it is:** 5-minute DCA (Dollar Cost Averaging) spot strategy. Enters on dip signals (EWO + RSI + volume), adds to position on further dips with front-loaded DCA sizing, exits on ROI targets or trailing stop.

**Core subpackage:** `core/config.py`, `core/indicators.py`, `core/signals.py` -- modular indicator/signal computation extracted from main strategy class.

**Backtest (152-pair streaming WF, W1-W8):** Mean Sharpe 1.851, 7/8 windows pass, worst MDD -6.08%.

---

## 3. Strategy League

11 NautilusTrader BacktestEngine ports of Freqtrade strategies for systematic backtesting comparison.

**Files:** `strategies/strategy_league/`

| # | Strategy | Timeframe | Lines | Status |
|---|----------|-----------|-------|--------|
| SL-01 | VigorTrendStrategy | 1h | ~450 | Ported, 3/3 smoke |
| SL-02 | PowerMACD | 1h | ~380 | Ported, 3/3 smoke |
| SL-03 | RollingWeekdaySharpe | 1h | ~350 | Ported, 3/3 smoke |
| SL-04 | ElliotV5HO | 5m | ~428 | Ported, 3/3 smoke |
| SL-05 | MacheteV8b | 15m+1h | ~580 | Ported, 3/3 smoke |
| SL-06 | ZvwapStrategy | 5m | ~652 | Ported, 3/3 smoke |
| SL-07 | SMAOffsetProtectOptV1 | 5m | ~483 | Ported, 3/3 smoke |
| SL-08 | RalliV1 | 5m | ~535 | Ported, 3/3 smoke |
| SL-09 | ElliotV8Ichi | 5m | ~477 | Ported, 3/3 smoke |
| SL-10 | E0V1E | 5m | ~472 | Ported, 3/3 smoke |
| SL-11 | ElliotV5HO_30m | 30m | ~450 | Ported, 3/3 smoke |

**Runner:** `research/strategy_league/scripts/sl_backtest_run.py`
**Dev logs:** `research/strategy_league/logs/SL-*.md`

**Universal NT port bugs (fixed in all 11 ports):**
- BUG-1: Instrument ID must be `USDT-PERP.BINANCE` (not `USDT.BINANCE`)
- BUG-2: `on_bar` symbol parsing must strip `-PERP` before extracting canon name
- BUG-3: HEDGING-mode accumulation guard via NT cache
- BUG-4: `strategy_class` in registry must be dotted module path
- BUG-8: BNB blacklisted from all universes

---

## 4. Shared Components

### `strategies/shared/gates.py`

Shared gate stack used by Strategy League strategies:
- **G1** -- BTC Trend gate (BTC price vs EMA threshold)
- **G9** -- Volume gate (24h volume threshold)
- **G2** -- Funding Crowding gate (funding rate threshold)
- Capacity cap (max open trades)

---

## 5. Research

| Folder | Contents |
|--------|----------|
| `research/s1/` | S1 VisionDonchian backtest scripts, V1.2 bear/short filter sweep results |
| `research/s7/` | S7 FundingCarry A/B test scripts |
| `research/s11b/` | S11 bidirectional variant (Ns4dcaBidir_NT.py) -- in development |
| `research/strategy_league/` | SL backtest methodology, runner scripts, dev logs |
| `research/v6_hyperliquid_alpha_first/` | Hyperliquid alpha research -- 5 alpha cards, crawlers, normalization tools |

---

## 6. Tests

24 strategy-specific regression tests in `tests/`:

| Pattern | Strategy | Count |
|---------|----------|-------|
| `test_s1_*` | S1 VisionDonchian | 6 |
| `test_s6_*` | S6 AdaptiveTrend | 10 |
| `test_s7_*` | S7 FundingCarry | 2 |
| `test_s11_*` | S11 ns4dca | 4 |
| `test_sl_*` | Strategy League | 2 |

These tests require the system repo's `Deployment_Engine/` framework to be on `PYTHONPATH`.

```bash
# Run strategy tests (from system repo root)
PYTHONPATH=/path/to/Nautilus_Trader_V2_Dev_nt_core_integration:$PYTHONPATH \
  python3 -m pytest tests/ -v
```

---

## 7. Deployment

Strategy files are deployed via the system repo's Docker compose files. Each compose file mounts `user_data/strategies:/app/strategies:ro` and uses the universal `run.py` runner.

### Adding a new strategy

1. Copy `template/` from the system repo as starting point
2. Create `strategies/S<N>/S<N>_<Name>_Binance/<StrategyName>_NT.py`
3. Create config YAML in the same directory
4. Create Docker compose file in system repo: `user_data/docker/deployments/`
5. Add regression tests in `tests/`

### Config YAML structure

```yaml
strategy_path: "S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT:AdaptiveTrendV11"
account: BINANCE
instruments: ["BTCUSDT-PERP.BINANCE", ...]
# ... strategy-specific params
```

The universal runner (`run.py`) reads this YAML and dynamically imports the strategy class.

---

## 8. Backtest Methodology

All strategies follow a common validation framework:

1. **In-Sample (IS):** Full historical backtest with walk-forward parameter selection
2. **Out-of-Sample (OOS):** Blind holdout windows the strategy has never seen
3. **Walk-Forward (WF):** Rolling IS/OOS windows (typically 6m IS / 3m OOS)
4. **Acceptance criteria:**
   - Sharpe > strategy-specific threshold
   - MDD < strategy-specific limit
   - Trade count > minimum (avoids curve-fitting)
   - WF: >80% of windows profitable

**Mandatory data capture** (every backtest run):
- Per-trade CSV with entry/exit timestamps, PnL, duration
- Summary JSON with Sharpe, MDD, Calmar, trade stats
- Naming convention: `{strategy}_{variant}_{date}_{window}.csv`

---

_Pairs with: [`Nautilus_Trader_V2_Dev`](https://github.com/neelmusic11/Nautilus_Trader_V2_Dev) (system repo)_
## Phase 3 strategy-accounting integration

Source checkpoint: `7de4d936a85420d04078cd6f6c29b3fb52da3048` (2026-10-29).

The runner now hydrates one shared typed `capital` policy from `strategies/shared/capital_policy.py` for S3, S4, S5, S6, S8, and S11. `STRATEGY_ACCOUNTING_MODE` is `off|shadow|display` and defaults to `off` through NT-V3 settings. In `shadow`, every approved entry path records an `ENTRY_INTENT` after its existing readiness/leverage checks and before pending-entry registration/submission. Failures are diagnostic and fail open to the pre-existing entry behavior; shadow does not reject an entry, change quantity, acquire an authoritative claim, or mutate Binance.

`strategies/shared/strategy_capital.py` compares each strategy's existing sizing formula with the frozen allocated budget. It does not replace submitted sizing in Phase 3. S3/S4/S5/S8 retain the existing `1/max_open_trades` formula shape, S6 retains signal weights, and S11 retains its existing fixed-stake behavior. Backtest/simulation and off-mode `initial_equity` behavior remain compatible.

`strategies/shared/nui_bridge_actor.py` emits exact immutable fill evidence using client order, venue order, trade, position, instrument, and side identity. Spot/netting evidence is canonical `BOTH`. Futures funding evidence comes only from complete isolated Binance `ACCOUNT_UPDATE/FUNDING_FEE` position legs with exact signed Decimal quantities and transaction time. Missing, crossed, ambiguous, external, or incomplete evidence is left unattributed; no symbol/time ownership guess is made.

The Phase 3 source is present in the active runtime checkout, but runners were intentionally not recreated at the deployment checkpoint. Therefore this document does not claim that runner-loaded Phase 3 code is active, shadow-soaked, displayed, release-approved, or ready for Phase 4.

See [Strategy Architecture — Three-Layer Reference](strategies/STRATEGY_ARCHITECTURE.md#9-phase-3-strategy-accounting-shadow-integration--2026-10-29) and the six live strategy architecture documents for the exact entry hook.

_Last updated: 2026-10-29_
