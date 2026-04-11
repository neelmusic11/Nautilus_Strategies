# Strategy League — NT Port Research Plan
**Status:** Phase 0 (Data Download Running) | **Created:** 2026-04-08
**Research root:** `Development/research/strategy_league/`
**Strategy source:** `/home/neelesh/Downloads/Strategy League/`

---

## Contents
1. [Scope & Objectives](#1-scope--objectives)
2. [10 Strategy Roster](#2-10-strategy-roster)
3. [Data Infrastructure](#3-data-infrastructure)
4. [Walk-Forward Methodology](#4-walk-forward-methodology)
5. [Gate Inventory — All 22 Active Gates](#5-gate-inventory--all-22-active-gates)
6. [Gate Relevance Matrix](#6-gate-relevance-matrix)
7. [Test Configurations Per Strategy](#7-test-configurations-per-strategy)
8. [Implementation Checklist](#8-implementation-checklist)
9. [Results Tracking](#9-results-tracking)

---

## 1. Scope & Objectives

Convert 10 Freqtrade strategies to NautilusTrader, apply the full gate library from S1/S6/S7/S11, and determine the optimal gate combination for each strategy through systematic walk-forward testing.

**Objective:** Identify which gate stack maximises OOS Sharpe while holding MDD ≤ −20% for each strategy.

**Pass gate (hard):** Stage 4 holdout Sharpe ≥ 0.7 **AND** MDD ≤ −20%.

**Universe:** BINANCE USDT-M Futures — all symbols with 1h data in PG DB (~559 symbols, G9 filters to ~200–300 liquid pairs dynamically).

**Methodology:** NT BacktestNode event-driven replay (same engine used in production). No VBT intermediate step.

---

## 2. Ten Strategy Roster

| ID | Strategy | Source TF | Informative TF | Alpha Type | NT Slot | Data Status |
|----|----------|:---------:|:--------------:|:----------:|:-------:|:-----------:|
| SL-01 | VigorTrendStrategy | 1d | — | Trend-follow (RVGI+PSAR) | S20 | 🔄 1d downloading |
| SL-02 | PowerMACD | 1d | — | Momentum trend (MACD+SMA+RSI) | S21 | 🔄 1d downloading |
| SL-03 | RollingWeekdaySharpe | 1d | — | Calendar anomaly | S22 | 🔄 1d downloading |
| SL-04 | ElliotV5HO | 5m | 1h | Mean-rev dip-buy (EWO+RSI) | S23 | ⏳ needs 5m-fut |
| SL-05 | MacheteV8b | 15m | 1h | BB mean-reversion | S24 | 🔄 15m downloading |
| SL-06 | x_zvwap06 | 5m | dynamic | VWAP microstructure | S25 | ⏳ needs 5m-fut |
| SL-07 | SMAOffsetProtectOptV1 | 5m | 1h | SMA dip-buy | S26 | ⏳ needs 5m-fut |
| SL-08 | RalliV1 | 5m | — | Dip-buy | S27 | ⏳ needs 5m-fut |
| SL-09 | ElliotV8_ichiv3 | 5m | — | Mean-rev + Ichimoku | S28 | ⏳ needs 5m-fut |
| SL-10 | E0V1E | 5m | — | Ensemble mean-rev | S29 | ⏳ needs 5m-fut |

**Source files:**
```
SL-01  /Downloads/Strategy League/VigorTrendStrategy.py
SL-02  /Downloads/Strategy League/PowerMACD-spot-1d-2025-10-28_20-11-02_PowerMACD.py
SL-03  /Downloads/Strategy League/RollingWeekdaySharpe.py
SL-04  /Downloads/Strategy League/Tested and Deployed.../ElliotV5HO.py
SL-05  /Downloads/Strategy League/MacheteV8b_Fixed.py
SL-06  /Downloads/Strategy League/x_zvwap06.py
SL-07  /Downloads/Strategy League/Tested and Deployed.../SMAOffsetProtectOptV1.py
SL-08  /Downloads/Strategy League/2024.42.RalliV1/RalliV1/RalliV1.py
SL-09  /Downloads/Strategy League/2024.24.ElliotV8_original_ichiv3-NoBias/.../ElliotV8_original_ichiv3.py
SL-10  /Downloads/Strategy League/E0V1E_20231004_085308.py
```

---

## 3. Data Infrastructure

### 3.1 Database

**Primary store:** `user_data/db/binance_master_data.sqlite`
**Mirror:** PostgreSQL `nautilus` DB — `public.candles` table (TimescaleDB hypertable)
**Timeframe coverage as of 2026-04-08:**

| Timeframe | Symbols | Rows | Range | Status |
|-----------|:-------:|-----:|-------|:------:|
| 1h | 559 | 11.99M | 2019-01-01 → 2026-04-07 | ✅ Complete |
| 6h | 665 | 1.99M | 2020-03-10 → 2026-04-08 | ✅ Complete |
| 5m (spot, ns4dca) | 152 | 788K | rolling 30d | ✅ ns4dca only |
| **1d** | **~545** | **growing** | **2019 → present** | **🔄 Downloading** |
| **15m** | **~545** | **growing** | **2019 → present** | **🔄 Downloading** |
| **5m (futures)** | **~545** | **needed** | **2019 → present** | **⏳ Pending** |

### 3.2 Download Scripts

All scripts in `user_data/scripts/`:

| Script | TF | Needed For | Run Command |
|--------|----|-----------|-------------|
| `fetch_binance_1d_ohlcv.py` | 1d | SL-01, SL-02, SL-03 | `python3 ... (PID 2039690 running)` |
| `fetch_binance_15m_ohlcv.py` | 15m | SL-05 | `python3 ... (PID 2030416 running)` |
| `fetch_binance_5m_futures_historical.py` | 5m fut | SL-04/06–10 | Run after 15m completes |

All scripts: incremental (`INSERT OR IGNORE`), safe to re-run, write SQLite + mirror to PG.

### 3.3 Monitor Downloads

```bash
tail -f /tmp/fetch_1d.log      # 1d progress
tail -f /tmp/fetch_15m.log     # 15m progress

# Current DB counts
python3 -c "
import sqlite3
db = 'user_data/db/binance_master_data.sqlite'
con = sqlite3.connect(db)
for tf in ('1d', '15m', '5m'):
    r = con.execute('SELECT COUNT(*), COUNT(DISTINCT symbol) FROM candles WHERE timeframe=?', (tf,)).fetchone()
    print(f'{tf}: {r[0]:,} rows, {r[1]} symbols')
"
```

### 3.4 Cron Schedule (add after scripts verified complete)

```cron
# Daily refresh for new timeframes — add to crontab after first full run
30  1  * * *  python3 /path/to/fetch_binance_1d_ohlcv.py
45  1  * * *  python3 /path/to/fetch_binance_15m_ohlcv.py
00  2  * * *  python3 /path/to/fetch_binance_5m_futures_historical.py
```

---

## 4. Walk-Forward Methodology

**Identical to S1 VisionDonchian** — same windows, same boundaries, same G2 calibration rule.

### 4.1 Walk-Forward Windows

| Window | IS Period | OOS Period | Market Regime |
|--------|-----------|------------|---------------|
| W1 | 2020-01-01 → 2021-06-30 | 2021-07-01 → 2021-12-31 | Alt season peak |
| W2 | 2020-01-01 → 2021-12-31 | 2022-01-01 → 2022-06-30 | Bear start, LUNA |
| W3 | 2020-01-01 → 2022-06-30 | 2022-07-01 → 2022-12-31 | Deep bear |
| W4 | 2020-01-01 → 2022-12-31 | 2023-01-01 → 2023-06-30 | Bear bottom → recovery |
| W5 | 2020-01-01 → 2023-06-30 | 2023-07-01 → 2023-12-31 | Mid-bull |
| W6 | 2020-01-01 → 2023-12-31 | 2024-01-01 → 2024-06-30 | ETF approval run-up |
| W7 | 2020-01-01 → 2024-06-30 | 2024-07-01 → 2024-12-31 | Post-halving |
| W8 | 2020-01-01 → 2024-12-31 | 2025-01-01 → 2025-06-30 | Early 2025 bull |
| W9 | 2020-01-01 → 2025-06-30 | 2025-07-01 → 2025-12-31 | Mid 2025 |
| **Stage 4** | W1–W9 all IS | **2024-01-01 → present** | **SEALED HOLDOUT** |

**Anchored expanding IS.** G2 threshold calibrated on IS portion only — never OOS.

### 4.2 Execution Model

| Parameter | Value |
|-----------|-------|
| Fill price | Next bar open after signal (no same-bar fill) |
| Capital | $10k compounding, not reset between windows |
| Fees | Binance USDT-M taker 0.05% per leg |
| Universe | G9 volume filter applied dynamically per bar |
| Warmup | Min 4800 bars (1h BTC buffer) before first entry |
| Stage 4 status | SEALED — do not inspect until all gate configs tested |

### 4.3 Reporting Per Run

**Mandatory exports after every backtest run** (per `feedback_backtest_data_capture.md`):

```
results/{strategy_id}/{cfg_id}/
    trades_{timestamp}.csv      # per-trade: entry/exit price, PnL, bars held, gates active
    summary_{timestamp}.json    # Sharpe, MDD, CAGR, trades, WF window, config
```

Minimum fields in summary JSON:
```json
{
  "strategy": "SL-01",
  "config": "CFG-6",
  "gates_active": ["G1", "G2", "G9", "RC1"],
  "wf_window": "W4",
  "is_start": "2020-01-01",
  "oos_start": "2023-01-01",
  "oos_end": "2023-06-30",
  "sharpe": 0.84,
  "mdd": -0.142,
  "cagr": 0.312,
  "n_trades": 247,
  "timestamp": "2026-04-08T14:30:00Z"
}
```

---

## 5. Gate Inventory — All 22 Active Gates

### 5.1 Tier 1 — High Impact, Proven (implement and test first)

---

#### G1 — BTC SMA Trend Gate + Force-Exit
**Origin:** S1 VisionDonchian | **Validated impact:** +0.98 Sharpe (S1 standalone → G1-added)
**File:** `user_data/strategies/S1/.../VisionDonchianV1C_NT.py` L687–693, L848, L873

**Mechanism:**
- BTC close vs SMA(N bars) on native BTC timeframe
  - Sub-daily strategies: BTC 1h SMA(4800) = 200 calendar days
  - 1d strategies: BTC 1d SMA(200) = 200 trading days (~9 months)
- `btc_close > sma` → **BULL** — entries allowed
- `btc_close ≤ sma` → **BEAR** — all entries blocked **AND** all open positions force-exited immediately

**Blocks:** New entries + force-exits all open positions
**Data:** BTC 1h candles (4800-bar buffer) or 1d candles (200-bar buffer)
**Config params:** `btc_sma_bars=4800` (1h), `btc_sma_bars=200` (1d)
**Notes:** The force-exit on G1 flip is the critical mechanism. Without force-exit, existing positions continue to lose during the bear. Hard binary — no graduation.

---

#### G1-REG — G1 + 4-State Regime Leverage Scaler
**Origin:** S1 VisionDonchian | **Validated:** yes (part of production S1)
**File:** `user_data/strategies/S1/.../VisionDonchianV1C_NT.py` L873–974

**Mechanism (builds on G1):**
- Same BTC SMA(4800) for trend direction
- Add ATR percentile rank: current 168-bar Wilder ATR vs 1-year (8760-bar) history
- `pct_rank < 0.40` = Stable; `pct_rank ≥ 0.40` = Chaotic

| State | BTC Trend | Volatility | Long Size | Short Size |
|-------|-----------|-----------|:---------:|:----------:|
| A | Bull | Stable | 1.00× | 1.00× |
| B | Bull | Chaotic | 0.70× | 0.70× |
| C | Bear | Stable | 0.50× | 1.00× |
| D | Bear | Chaotic | 0.00× | 0.50× |

**Blocks:** State D blocks longs entirely (0×); all bear states reduce size
**Data:** BTC OHLC, 4800+8760 bars of history
**Config params:** `regime_atr_bars=168, regime_vol_threshold=0.40, regime_atr_hist_bars=8760`
**Notes:** In S1, State D long suppression partially overlaps G1 force-exit. In strategies without hard G1, this provides graduated protection.

---

#### G2 — Funding Crowding Gate (Hard Block)
**Origin:** S1 VisionDonchian | **Validated impact:** +0.14 Sharpe
**File:** `user_data/strategies/S1/.../VisionDonchianV1C_NT.py` L1057–1113

**Mechanism:**
- Rolling 2000-bar funding rate history per symbol (or IS-calibrated for backtest)
- **Primary:** `current_funding > 99th percentile of IS rates` → BLOCK
- **Secondary (persistence):** `current_funding > 95th percentile` for ≥6 consecutive bars → BLOCK
- No data for symbol → PASS through (conservative)
- IS calibration window: IS_START → IS_END of each WF window

**Blocks:** Entry only — does NOT force-exit open positions
**Data:** `funding_rates` table, per-symbol (PG + SQLite, 2.09M rows from 2020-03-10)
**Config params:** `funding_rolling_win=2000, funding_pct=0.99, funding_tight_pct=0.95, funding_persist=6`
**Notes:** Only relevant for LONG entries. Short strategies may invert logic (low/negative funding = crowded shorts).

---

#### REG-V11 — V11 4-State Regime Classifier (Full AdaptiveTrend version)
**Origin:** S6 AdaptiveTrend V11 | **Validated impact:** MDD −33% → −18%
**File:** `user_data/strategies/S6/.../AdaptiveTrendV11_NT.py` L762–837

**Mechanism:** Same 4-state logic as G1-REG but operating on 6h BTC bars:
- BTC 6h SMA(1200 bars = 200 × 6h = ~50 days)
- ATR(14 bars) percentile rank vs 1-year history at 6h

**States identical to G1-REG table above**
**Blocks:** State D blocks longs entirely; size-scales all other states
**Data:** BTC 6h candles (1200 + 8760×(1h/6h) history)
**Config params:** `REGIME_SMA_BARS=200, REGIME_ATR_BARS=168, REGIME_VOL_THRESHOLD=0.40`
**Notes:** For sub-hourly strategies, can adapt to use 1h BTC data with scaled window.

---

#### G9 — Volume Universe Filter
**Origin:** S1 VisionDonchian | **Validated:** production standard
**File:** `user_data/strategies/S1/.../VisionDonchianV1C_NT.py` L1119–1156

**Mechanism:**
- 30d rolling window = 720 1h bars per symbol
- `avg_daily_notional = mean(close × volume) × 24`
- Pass if `avg_daily_notional ≥ $1,000,000`
- Insufficient history (< 24 bars) → FAIL (conservative)
- Permanent blacklist: LUNA, LUNC, USTC

**Blocks:** Entry — symbol dynamically excluded when below threshold
**Data:** 1h close + volume (720-bar rolling buffer)
**Config params:** `volume_lookback_days=30, min_daily_notional_usdt=1_000_000`
**Notes:** Threshold is in notional USDT/day, not raw volume. Close×volume converts to USD terms regardless of token price.

---

### 5.2 Tier 2 — Validated, Moderate Impact

---

#### G2-HO — HO Carry Gate (Funding Size Scaler)
**Origin:** S6 AdaptiveTrend V11 HO | **Validated:** Sharpe 0.915→0.931, ρ_spearman=0.611 p=0.0002
**File:** `user_data/strategies/S6/.../AdaptiveTrendV11_NT.py` L1443–1553

**Mechanism (continuous scaler, not a hard block):**
- `pct_rank` = fraction of last 168 funding bars where `rate < current_rate`
- `building` = `current_rate > rate[t-8]` (rate trending up vs 8 bars ago)
- Size multiplier:
  - `pct_rank ∈ [0.40, 0.80)` AND `building` → **1.30×** (favourable carry building)
  - `pct_rank ≥ 0.80` → **0.70×** (crowded — reduce)
  - Otherwise → **1.00×** (neutral)
- Stale data guard: skip if funding data > 7 days old

**Blocks:** Nothing — pure size scaler
**Data:** Funding rates per symbol, 176-bar lookback (168 + 8 lag)
**Config params:** `CARRY_ROLL=168, CARRY_LAG=8, CARRY_LO=0.40, CARRY_HI=0.80, CARRY_UP=1.30, CARRY_DN=0.70`
**Notes:** Tested as IS rank #1/25, OOS rank #4/25 across 25 parameter combinations. All 25 beat baseline OOS. Different from G2 — G2 is a binary block, G2-HO is a continuous scaler.

---

#### RC1 — Minimum History Age Filter
**Origin:** S1 VisionDonchian research | **Validated:** new listings avg −$3.28/trade vs IS +$0.83/trade
**File:** `user_data/strategies/S1/.../VisionDonchianV1C_NT.py` L499–502

**Mechanism:**
- At universe construction (on_start): exclude symbols whose first bar is < N months before `trade_start`
- Default: `min_history_months=12`

**Blocks:** Universe pre-filtering (symbols excluded before any bar processing)
**Data:** First bar timestamp per symbol (query `MIN(ts_ns)` from candles table)
**Config params:** `min_history_months=12` (0 to disable)
**Notes:** New listings attract pump-and-dump attention, have unreliable calibration data, and generate noisy signals during the first 6–12 months.

---

#### S13 — Clucha Bear Gate (BTC EMA200 Level, Soft Suppress)
**Origin:** S11 ns4dca | **Validated:** in S11 signal architecture
**File:** `user_data/strategies/S11/.../Newstrategy4dcaCTL_NT.py` L694–708

**Mechanism:**
- BTC 1h close vs EMA(200) — 200-bar exponential moving average
- When `btc_close ≤ ema200`: suppress the specific signal, try next-priority fallback
- If no fallback available: skip entry entirely
- Does NOT force-exit open positions

**Blocks:** Specific signal class (soft suppress with fallback); no force-exit
**Data:** BTC 1h close (200-bar EMA window)
**Config params:** `BTC_EMA200_BARS=200`
**Notes:** Key distinction vs G1: G1 is a hard binary block with force-exit. S13 is a soft suppress — the strategy can still enter via a fallback signal if one exists. For strategies with a single entry signal (most of the 10), S13 and G1 produce identical entry-blocking behaviour, but G1 additionally force-exits open positions.

---

#### S14 — EMA200 Slope Gate (BTC EMA200 Momentum, Soft Suppress)
**Origin:** S11 ns4dca | **Validated:** in S11 signal architecture
**File:** `user_data/strategies/S11/.../Newstrategy4dcaCTL_NT.py` L708–710

**Mechanism:**
- Compute EMA(200) over 24h window (24 × 1h bars)
- `slope = ema200[t] - ema200[t-24]` — change over last 24h
- `slope > 0` (rising) → allow signal; `slope ≤ 0` → suppress, try fallback
- Does NOT force-exit open positions

**Blocks:** Specific signal class (soft suppress); no force-exit
**Data:** BTC 1h close (200 + 24 = 224-bar lookback)
**Config params:** `BTC_EMA200_SLOPE_BARS=24`
**Notes:** More nuanced than S13 — S13 blocks when BTC is below EMA (level), S14 blocks when the EMA is decelerating/declining (momentum). S14 can block entries even when BTC is above EMA if trend is losing steam. Tests whether momentum quality of the macro trend matters more than just direction.

---

#### VSCORE — Realized Volatility Score Sizer
**Origin:** S7 FundingCarry Phase 2 | **Validated:** S7 specific
**File:** `user_data/strategies/S7/.../FundingCarryP1.py` L1087–1107

**Mechanism:**
- Rolling 90-bar realized volatility (annualised)
- `score = clip(1 − (rv − vol_floor) / vol_floor, 0, 1)`
- `vol_floor = 1.50` (150%/yr) — only penalises crash conditions
- At `rv ≤ 1.50`: score = 1.0 (normal crypto vol, no penalty)
- At `rv = 3.00`: score = 0.0 (crash regime, position → 0)

**Blocks:** Pure size scaler (0–1.0× multiplier on position size)
**Data:** Per-symbol 90-bar OHLCV (close returns)
**Config params:** `vol_floor=1.50, vol_lookback_bars=90, min_size=0.10, max_size=1.00`
**Notes:** Originally designed for S7 cash-and-carry. Broader applicability: any strategy where crash-period vol should reduce exposure. Different from G1-REG which uses BTC aggregate vol — VSCORE uses per-symbol realised vol.

---

### 5.3 Tier 3 — Strategy-Specific Gates

---

#### G9-LIQ — Per-Entry Intraday Liquidity Gate
**Origin:** S11 ns4dca | **Validated:** in S11 production
**File:** `user_data/strategies/S11/.../Newstrategy4dcaCTL_NT.py` L721–728

**Mechanism:**
- At entry check: `avg_notional_5bars = mean(close × volume, last 5 bars)`
- Pass if `avg_notional_5bars ≥ STAKE_AMOUNT × LIQUIDITY_MULTIPLE`
- `LIQUIDITY_MULTIPLE = 10` (default) — ensures ≥10× our stake in recent 5-bar volume

**Blocks:** Entry only (per-bar, intraday check)
**Data:** 5m close + volume (5-bar rolling)
**Config params:** `liquidity_lookback_bars=5, liquidity_multiple=10, stake_amount=100`
**Notes:** Very short lookback (25 min at 5m). Catches micro-liquidity droughts: even G9-qualifying symbols can have brief illiquid windows. Most relevant for VWAP and mean-reversion strategies that require tight spread execution.

---

#### RC2 — Short Quality Filter
**Origin:** S6 AdaptiveTrend | **Validated:** S6 short universe quality
**File:** `user_data/strategies/S6/.../AdaptiveTrendV11_NT.py` L681–710

**Mechanism:** Multi-condition filter applied to short candidates only:
1. Meme prefix: reject `1000SHIB`, `1000000MOG` etc.
2. Age: reject symbols < 18 months old
3. Prior-month pump: reject if prior-month return > +30%
4. Volume spike: reject if max volume > 10× median (wash trading signal)
5. Vol ceiling: reject if annualised volatility > 50%/month
6. Structural longs: ETH, SOL, BNB, XRP, ADA, AVAX never shorted

**Blocks:** Short universe exclusion at monthly calibration
**Data:** 6h OHLCV history (calibration window)
**Config params:** `MIN_SHORT_AGE_MONTHS=18, MAX_SHORT_PRIOR_PUMP=0.30, MAX_SHORT_VOL_SPIKE=10.0`
**Notes:** Only relevant for strategies that take short positions. The 10 Strategy League strategies are all long-only from Freqtrade. RC2 is not applicable unless they are adapted for long+short.

---

#### GAMMA — IS-Sharpe Entry Gate (Per-Symbol Calibration)
**Origin:** S6 AdaptiveTrend | **Validated:** S6 production
**File:** `user_data/strategies/S6/.../AdaptiveTrendV11_NT.py` L341–348

**Mechanism:**
- Simulate each symbol on IS period (historical P&L distribution)
- Include long only if `IS_Sharpe ≥ 1.3` AND `ATR_multiplier ≥ 2.5`
- This is a per-symbol inclusion gate calibrated each month in S6

**Blocks:** Universe calibration exclusion (statistical)
**Data:** Full IS-period simulation per symbol
**Config params:** `GAMMA_L=1.3, ALPHA_FLOOR=2.5`
**Notes:** Expensive to implement for these strategies (requires running IS simulation per symbol every WF window). Lower priority — include only in full-stack test (CFG-11).

---

#### G7 — Volume Burst Cap (VBT-only — OMIT FROM NT)
**Origin:** S1 VisionDonchian VBT | **NT status:** NOT IMPLEMENTABLE
**Notes:** Requires simultaneous cross-symbol visibility (vectorized). In NT event-driven processing, symbols are processed sequentially one bar at a time. `max_open_trades` is the sole capacity gate in NT. **Never conflate G7 with max_open_trades.** G7 is permanently excluded from all NT configurations.

---

### 5.4 Rejected Gates — Do Not Test

These have been tested on similar alpha types and produced negative results. Do not include in any combination.

| ID | Name | Tested On | Result | Why Rejected |
|----|------|-----------|:------:|--------------|
| R1 | ATR Winsorization | S6 trend | −11.1% Sharpe | Caps suppress stops during profitable trends |
| R2 | TSMOM Veto Filter | S6 trend | −15.7% Sharpe | Blocks fast breakouts (highest-alpha trades) |
| R3 | Vol-Targeted Sizing | S6 trend | −21.1% Sharpe | Downweights exactly when edge is largest |
| R4 | DD-Sensitive Scaler | S6 trend | −14.2% Sharpe, MDD worse | De-levers at bottom, can't recover during rally |
| R5 | Short Funding Guard | S6 trend | 0% impact | Upstream filters already eliminate these cases |
| R6 | BTC-Rally Suppressor | S6 trend | +2.3% (below threshold) | Blocks profitable short divergence in 2023 |
| R7 | Wash Trade Filter | S6 trend | −0.86% Sharpe | Vol/meme filter upstream already catches |
| R8 | Residual Momentum | S6 trend | −11.3% Sharpe | Strips the BTC-correlation that IS the alpha |
| R9 | G3 Vol Pump Guard | S1 momentum | −49% Sharpe | Blocks momentum entries (core alpha) |
| R10 | G4 RV Circuit Breaker | S1 momentum | −52.8% Sharpe | High-vol periods have highest alpha |
| R11 | G5 Time-of-Day Block | S1 | Neutral | Binance 24/7, no time-of-day edge |
| R12 | G6 Entry Volume Filter | S1 | −0.9% Sharpe | Blocks valid pre-breakout low-vol entries |

---

## 6. Gate Relevance Matrix

```
CRITICAL  — Survival-level. Strategy likely loses money without it.
STRONG    — High-prior-probability improvement expected (> 0.10 Sharpe delta).
MODERATE  — May help, depends on signal mechanics. Test with/without.
WEAK      — Low prior, minor expected impact. Include in full-stack only.
NO        — Mechanically irrelevant or internally redundant.
ALT-G1    — Test as alternative to G1, not in addition (both check BTC EMA200).
```

| Gate | SL-01 Vigor (1d) | SL-02 MACD (1d) | SL-03 Weekday (1d) | SL-04 EV5HO (5m) | SL-05 Machete (15m) | SL-06 ZVWAP (5m) | SL-07 SMAOff (5m) | SL-08 Ralli (5m) | SL-09 EV8 (5m) | SL-10 E0V1E (5m) |
|------|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| **G1** (BTC SMA + force-exit) | STRONG | STRONG | MODERATE | **CRITICAL** | **CRITICAL** | STRONG | **CRITICAL** | **CRITICAL** | STRONG | STRONG |
| **G1-REG** (4-state lever) | MODERATE | MODERATE | WEAK | STRONG | STRONG | MODERATE | STRONG | MODERATE | MODERATE | MODERATE |
| **G2** (funding hard block 99th) | STRONG | STRONG | **NO** | STRONG | STRONG | MODERATE | STRONG | STRONG | STRONG | STRONG |
| **G2-HO** (carry size scaler) | MODERATE | MODERATE | **NO** | MODERATE | MODERATE | WEAK | MODERATE | WEAK | MODERATE | MODERATE |
| **G9** (daily vol $1M) | STRONG | STRONG | STRONG | STRONG | STRONG | STRONG | STRONG | STRONG | STRONG | STRONG |
| **G9-LIQ** (per-entry 5-bar) | NO | NO | NO | MODERATE | MODERATE | **CRITICAL** | MODERATE | MODERATE | MODERATE | MODERATE |
| **RC1** (min history 12m) | STRONG | STRONG | MODERATE | STRONG | STRONG | MODERATE | STRONG | STRONG | STRONG | STRONG |
| **REG-V11** (V11 full regime) | MODERATE | MODERATE | WEAK | STRONG | STRONG | MODERATE | STRONG | STRONG | MODERATE | MODERATE |
| **S13** (BTC EMA200 soft/level) | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 |
| **S14** (BTC EMA200 slope) | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 | ALT-G1 |
| **VSCORE** (per-symbol RV scaler) | MODERATE | MODERATE | WEAK | MODERATE | MODERATE | WEAK | MODERATE | MODERATE | MODERATE | MODERATE |
| **GAMMA** (IS-Sharpe calibration) | MODERATE | MODERATE | NO | MODERATE | MODERATE | NO | MODERATE | MODERATE | MODERATE | MODERATE |
| **RC2** (short quality) | NO | NO | NO | NO | NO | NO | NO | NO | NO | NO |

### Relevance Rationale

**G1 CRITICAL for dip-buy family (SL-04, SL-07, SL-08, SL-10):**
These strategies buy pullbacks against the prevailing trend. In a bear market, a pullback is not a temporary dip to a higher-low — it is a continuation of a downtrend. Without G1, these strategies buy at every lower-low through the entire 2022 bear market. S1 validation showed +0.98 Sharpe delta from G1 alone on a momentum strategy; dip-buy strategies typically show larger G1 impact.

**G2 NO for RollingWeekdaySharpe (SL-03):**
Calendar anomaly enters on a fixed weekday based on historical Sharpe. There is no momentum or crowding rationale — the strategy does not chase price strength. Funding rate state is irrelevant to a time-based entry rule.

**G2 MODERATE for x_zvwap06 (SL-06):**
VWAP microstructure has very short holding periods (minutes to hours). Funding rates update every 8h. The 8h signal is too coarse to be meaningful at intrabar VWAP timescales. Test with 95th-percentile threshold (looser) rather than standard 99th.

**G9-LIQ CRITICAL for x_zvwap06 (SL-06):**
VWAP mean-reversion requires liquid order flow. An illiquid pair's VWAP deviation never reverts because there is no depth to absorb the trade — the strategy is providing liquidity to no one. Even G9-qualifying symbols ($1M/day) can have illiquid 5m windows during low-volume periods. G9-LIQ catches these intrabar.

**S13 / S14 as G1 ALTERNATIVES (all strategies):**
S13 (EMA200 level) and S14 (EMA200 slope) are mutually exclusive with G1 in the test matrix — they are softer regime filters that suppress entries without force-exiting open positions. For strategies with longer hold periods, keeping open positions alive through temporary BTC dips may preserve more P&L than G1 force-exit. For strategies with very short holds (VWAP, 5m mean-reversion), the distinction matters less.

---

## 7. Test Configurations Per Strategy

### Master Configuration Table

Two tiers of configs are run for each strategy:

**Tier 1 — Isolation (ISO-):** One gate active, all others off.
Compares directly to CFG-0 (baseline). Answers: "What does this gate do by itself?"
Delta = ISO-X Sharpe − CFG-0 Sharpe = gate's raw, unconfounded contribution.

**Tier 2 — Cumulative (CFG-):** Sequential stacking.
Each step adds one gate on top of the previous stack.
Delta = CFG-N Sharpe − CFG-(N-1) Sharpe = gate's marginal contribution on top of prior stack.

#### Tier 1 — Isolation configs

| CFG | G1 | G2 | G9 | G9-LIQ | RC1 | REG-V11 | G2-HO | S13 | S14 | VSCORE |
|-----|:--:|:--:|:--:|:------:|:---:|:-------:|:-----:|:---:|:---:|:------:|
| **CFG-0** (Baseline — no gates) | — | — | — | — | — | — | — | — | — | — |
| **ISO-G1** | ✓ | — | — | — | — | — | — | — | — | — |
| **ISO-G2** | — | ✓ | — | — | — | — | — | — | — | — |
| **ISO-G9** | — | — | ✓ | — | — | — | — | — | — | — |
| **ISO-RC1** | — | — | — | — | ✓ | — | — | — | — | — |
| **ISO-S13** | — | — | — | — | — | — | — | ✓ | — | — |
| **ISO-S14** | — | — | — | — | — | — | — | — | ✓ | — |
| **ISO-REG** | — | — | — | — | — | ✓ | — | — | — | — |
| **ISO-LIQ** | — | — | — | ✓ | — | — | — | — | — | — |
| **ISO-VS** | — | — | — | — | — | — | — | — | — | ✓ |
| **ISO-HO** | — | — | — | — | — | — | ✓ | — | — | — |

#### Tier 2 — Cumulative stack configs

| CFG | G1 | G2 | G9 | G9-LIQ | RC1 | REG-V11 | G2-HO | S13 | S14 | VSCORE | GAMMA |
|-----|:--:|:--:|:--:|:------:|:---:|:-------:|:-----:|:---:|:---:|:------:|:-----:|
| **CFG-1** (G9+RC1 quality floor) | — | — | ✓ | — | ✓ | — | — | — | — | — | — |
| **CFG-2** (CFG-1+G1) | ✓ | — | ✓ | — | ✓ | — | — | — | — | — | — |
| **CFG-3** (CFG-2+G2) | ✓ | ✓ | ✓ | — | ✓ | — | — | — | — | — | — |
| **CFG-4** (CFG-3+REG-V11) | ✓ | ✓ | ✓ | — | ✓ | ✓ | — | — | — | — | — |
| **CFG-5** (CFG-3+G2-HO) | ✓ | ✓ | ✓ | — | ✓ | — | ✓ | — | — | — | — |
| **CFG-6** (CFG-3+VSCORE) | ✓ | ✓ | ✓ | — | ✓ | — | — | — | — | ✓ | — |
| **CFG-7** (S13 replaces G1) | — | ✓ | ✓ | — | ✓ | — | — | ✓ | — | — | — |
| **CFG-8** (S14 replaces G1) | — | ✓ | ✓ | — | ✓ | — | — | — | ✓ | — | — |
| **CFG-9** (CFG-3+G9-LIQ) | ✓ | ✓ | ✓ | ✓ | ✓ | — | — | — | — | — | — |
| **CFG-10** (CFG-4+G2-HO) | ✓ | ✓ | ✓ | — | ✓ | ✓ | ✓ | — | — | — | — |
| **CFG-11** (Full stack) | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | — | — | ✓ | ✓ |

### Per-Strategy Priority Order

Run in the listed priority. If CFG-0 (baseline) already passes Sharpe ≥ 0.7, still run all configs to find the best.

#### SL-01 VigorTrendStrategy
_Internal signal: RVGI>0+signal, ATR>mean, PSAR bull. Strong internal trend filter — G1 is 2nd-order._
```
Priority: CFG-2 → CFG-3 → CFG-7 → CFG-4 → CFG-5 → CFG-10 → CFG-11 → CFG-0 (baseline)
Key question: Does G1 force-exit hurt a 1d trend strategy that naturally stops out?
             Does S13 (soft suppress, no force-exit) outperform hard G1?
```

#### SL-02 PowerMACD
_Internal signal: SMA+RSI>50+Stoch>50+MACD_hist>0. Strong internal momentum filter._
```
Priority: CFG-2 → CFG-3 → CFG-7 → CFG-4 → CFG-5 → CFG-6 → CFG-10 → CFG-11 → CFG-0
Key question: G2-HO carry scaler vs G2 hard block — which preserves more momentum trades?
```

#### SL-03 RollingWeekdaySharpe
_Pure calendar rule. No momentum rationale._
```
Priority: CFG-1 → CFG-2 → CFG-4 → CFG-0
G2, G2-HO: SKIP — no momentum rationale for calendar strategy
Key question: Does G1 improve or destroy the calendar anomaly's edge?
```

#### SL-04 ElliotV5HO
_5m dip-buy. G1 is survival-critical. EWO+RSI conditions._
```
Priority: CFG-2 → CFG-3 → CFG-4 → CFG-7 → CFG-8 → CFG-9 → CFG-10 → CFG-11 → CFG-0
Key question: G1 (hard) vs S13 (soft) vs S14 (slope) — which regime filter fits dip-buy best?
             G9-LIQ: does intrabar liquidity gate help at 5m?
```

#### SL-05 MacheteV8b
_15m BB mean-reversion. G1 critical. BB lower band in high-funding = trapped longs._
```
Priority: CFG-2 → CFG-3 → CFG-8 → CFG-4 → CFG-9 → CFG-10 → CFG-11 → CFG-0
Key question: S14 slope particularly interesting — does declining EMA slope predict
             BB lower band keep-breaking vs reverting?
```

#### SL-06 x_zvwap06
_5m VWAP microstructure. G9-LIQ is CRITICAL. G2 at 95th pct (looser)._
```
Priority: CFG-9-LIQ-only → CFG-2+LIQ → CFG-3+LIQ → CFG-8+LIQ → CFG-0
Special config: ZV-CFG-G2LOOSE = G9+G9-LIQ+RC1+G1+G2(95th pct threshold)
Key question: Does G2 at 99th pct over-suppress intraday VWAP trades?
             VWAP: is S14 (slope) more appropriate than G1 level check?
```

#### SL-07 SMAOffsetProtectOptV1
_5m SMA dip-buy. Same family as EV5HO. G1 critical._
```
Priority: CFG-2 → CFG-3 → CFG-4 → CFG-7 → CFG-9 → CFG-10 → CFG-11 → CFG-0
Follow SL-04 results — likely similar gate performance profile.
```

#### SL-08 RalliV1
_5m pure dip-buy. No informative TF. G1 critical._
```
Priority: CFG-2 → CFG-3 → CFG-4 → CFG-7 → CFG-9 → CFG-11 → CFG-0
Simplest of the 5m family. Results serve as clean G1/G2/G9 validation.
```

#### SL-09 ElliotV8_ichiv3
_5m EWO+Ichimoku. Has internal cloud trend filter. G1 is 2nd-order macro check._
```
Priority: CFG-2 → CFG-3 → CFG-7 → CFG-4 → CFG-10 → CFG-0
Key question: Does G1 add value when Ichimoku cloud already filters trend?
             Ichimoku = per-symbol trend. G1 = macro BTC regime. Complementary.
```

#### SL-10 E0V1E
_5m multi-condition ensemble. G1 critical. Most complex signal._
```
Priority: CFG-2 → CFG-3 → CFG-4 → CFG-7 → CFG-9 → CFG-10 → CFG-11 → CFG-0
```

### Total Planned Runs: 220
- 10 strategies × 1 baseline (CFG-0) = 10
- 10 strategies × 10 isolation configs (ISO-) = 100
- 10 strategies × 11 cumulative configs (CFG-1…CFG-11) = 110

Each run = 9 OOS windows (W1–W9). Stage 4 holdout sealed until all W1–W9 runs complete.

---

## 8. Implementation Checklist

### Phase A — Shared Gate Library ✅ COMPLETE

**File:** `user_data/strategies/shared/gates.py` (501 lines)

- [x] G1: `g1_ok(btc_closes)` — BTC SMA level check + force-exit semantics
- [x] G2: `g2_ok(symbol, funding)` + `calibrate_g2(db, is_start, is_end)`
- [x] G9: `g9_ok(symbol, vol_30d)` — daily notional + LUNA/LUNC/USTC blacklist
- [x] capacity: `capacity_ok(open_count)`
- [x] `all_entry_gates_ok()` convenience method
- [x] **G1-REG:** `g1_regime_state(btc_closes, btc_highs, btc_lows)` → `(state, long_mult, short_mult)`
- [x] **S13:** `s13_ok(btc_closes)` — BTC EMA(200) level, soft suppress, no force-exit
- [x] **S14:** `s14_ok(btc_closes)` — BTC EMA(200) slope (24-bar), soft suppress, no force-exit
- [x] **G9-LIQ:** `g9_liq_ok(recent_closes, recent_volumes)` — 5-bar intrabar notional
- [x] **RC1:** `rc1_ok(first_bar_ts, reference_date)` — listing age filter
- [x] **G2-HO:** `g2_ho_mult(symbol, funding_history)` → float multiplier (0.7/1.0/1.3×)
- [x] **VSCORE:** `vscore(recent_closes)` → float scaler (0–1.0×, penalises crash-level vol)
- [ ] Unit tests for each new method in `Development/tests/`

### Phase B — Backtest Runner ✅ COMPLETE

**File:** `Development/research/strategy_league/scripts/sl_backtest_run.py` (970 lines)

- [x] `--strategy` flag: SL-01 through SL-10
- [x] `--config` flag: CFG-0/ISO-*/CFG-1…CFG-11
- [x] `--window` flag: W1..W9, 'all', 'holdout'
- [x] `--list-configs`: print ISO + cumulative config tables
- [x] `--report`: query sl_results.db, print mean Sharpe matrix + best config per strategy
- [x] `--build-catalog`: build Parquet catalog without running backtest
- [x] WF loop: anchored expanding IS, per-window G2 calibration
- [x] Per-run exports: `results/{strategy}/{config}/trades_{label}_{ts}.csv` + `summary_{label}_{ts}.json`
- [x] **Results DB:** `results/sl_results.db` — SQLite, `runs` + `trades` tables, INSERT OR REPLACE
- [x] G2 IS-only calibration per window (never touches OOS data)
- [x] Universe discovery from candles table by timeframe
- [x] RC1 pre-filter applied before catalog build
- [x] Catalog build incremental (skips existing symbols)

### Phase C — NT Strategy Classes (per strategy)

For each of SL-01 through SL-10:

```
[ ] Read Freqtrade source → extract entry conditions + indicator params
[ ] Create strategy folder: user_data/strategies/S{N}/S{N}_{Name}_Binance/
[ ] Implement NT Strategy subclass:
    - on_start(): load BTC buffer, call gates.calibrate_g2(), build universe
    - on_bar(): gate stack → signal check → order submission
    - stop logic: strategy-specific (NATR trail / BB TSL / fixed %)
[ ] Create config YAML: timeframe, is_start, gate_config, max_open_trades
[ ] Smoke test: run CFG-0 baseline on single WF window, verify non-zero trades
```

### Phase D — Execution Order

Ordered by data readiness:

```
Batch 1 (1d data ready in ~30 min):
  → SL-03 RollingWeekdaySharpe (simplest signal, fastest to validate)
  → SL-01 VigorTrend
  → SL-02 PowerMACD

Batch 2 (15m download completes ~ETA 6h):
  → SL-05 MacheteV8b

Batch 3 (5m futures historical — run after Batch 2 completes):
  → SL-08 RalliV1   (simplest 5m dip-buy — reference for the family)
  → SL-04 ElliotV5HO
  → SL-07 SMAOffset
  → SL-09 ElliotV8
  → SL-10 E0V1E
  → SL-06 x_zvwap06 (last — unique VWAP session logic)
```

---

## 9. Results Tracking

### 9.1 Per-Strategy Results Table

Copy and fill in after each strategy completes all configs.

```markdown
### SL-{N} — {Strategy Name}

| Config | Gates | WF Mean OOS Sharpe | Stage 4 Sharpe | Stage 4 MDD | Trades | PASS? |
|--------|-------|:-----------------:|:--------------:|:-----------:|:------:|:-----:|
| CFG-0 | none | | | | | |
| CFG-1 | G9+RC1 | | | | | |
| CFG-2 | G9+RC1+G1 | | | | | |
| CFG-3 | G9+RC1+G1+G2 | | | | | |
| CFG-4 | G9+RC1+G1+G2+REG-V11 | | | | | |
| CFG-7 | G9+RC1+S13+G2 | | | | | |
| CFG-8 | G9+RC1+S14+G2 | | | | | |
| ... | | | | | | |
| CFG-11 | ALL | | | | | |

**Winner:** CFG-{N} — {gates} — Sharpe {X}, MDD {Y%}
**Decision:** DEPLOY / REJECT
**Notes:**
```

### 9.2 Strategy League Summary Table

Master results — update after each strategy completes.

| Strategy | Best Config | Gates | WF OOS Sharpe | Stage 4 Sharpe | MDD | Decision |
|----------|:-----------:|-------|:-------------:|:--------------:|:---:|:--------:|
| SL-01 VigorTrend | — | — | — | — | — | ⬜ |
| SL-02 PowerMACD | — | — | — | — | — | ⬜ |
| SL-03 Weekday | — | — | — | — | — | ⬜ |
| SL-04 ElliotV5HO | — | — | — | — | — | ⬜ |
| SL-05 MacheteV8b | — | — | — | — | — | ⬜ |
| SL-06 x_zvwap06 | — | — | — | — | — | ⬜ |
| SL-07 SMAOffset | — | — | — | — | — | ⬜ |
| SL-08 RalliV1 | — | — | — | — | — | ⬜ |
| SL-09 ElliotV8 | — | — | — | — | — | ⬜ |
| SL-10 E0V1E | — | — | — | — | — | ⬜ |

### 9.3 Key Invariants (Never Violate)

1. **G2 calibration is IS-only.** The funding rate threshold is computed from `[is_start, is_end]` of each WF window. Using OOS data to set the threshold is lookahead bias.
2. **Stage 4 is sealed.** Do not look at holdout period results until all gate configs for a strategy have been run on W1–W9.
3. **G7 is never used in NT.** `max_open_trades` is the capacity gate. Do not conflate.
4. **Per-trade CSV export is mandatory** after every run. See `feedback_backtest_data_capture.md`.
5. **G1 and S13/S14 are mutually exclusive.** Never run G1 + S13 simultaneously — both check BTC EMA200, the combination double-counts the same signal.
6. **REG-V11 and G1-REG are mutually exclusive alternatives.** Use one size-scaling regime classifier per run.

---

_Next action: extend `user_data/strategies/shared/gates.py` with G1-REG, S13, S14, G9-LIQ, RC1, G2-HO, VSCORE methods, then implement `sl_backtest_run.py` runner._
