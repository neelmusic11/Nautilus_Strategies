# S11 ns4dca CTL — Consolidated Strategy Reference
_Last updated: 2026-07-17_

---

## 1. Overview

ns4dca CTL is a **long-only spot DCA strategy** on Binance spot markets, ported from the Freqtrade `newstrategy4dca-spot-5m_Neel_V9_DCA_FrontLoaded` strategy to NautilusTrader. It uses **10 entry signals** across multiple technical indicator families (Bollinger, RSI, VWAP, HMA, Fisher) with **6 exit conditions** including trailing stops and pattern-based exits.

It runs on **5-minute bars**, holds up to **15 concurrent positions** at **$100 stake** each, and applies two BTC-based regime gates (S13 clucha bear gate, S14 nfix29 slope gate) to suppress losing signals during adverse market conditions.

**Capital allocation: $4,000 USD.** Max concurrent exposure: $1,500 (15 x $100).

**Production baseline (2020--2026, NT engine):** Sharpe 3.711, MDD -9.1%, CAGR 17.7%, Calmar 1.940, $5k to $11,744.

**Class MRO**: `[OrderLifecycleMixin, PositionMetadataMixin, Strategy]` — see [`strategies/shared/MIXIN_ORDER.md`](../../shared/MIXIN_ORDER.md) for canonical order + update procedure.

### Canonical source
This NT implementation is the authoritative version.

---

## 2. Signal Logic

### 2.1 Entry Signals (10, priority order)

| Priority | Signal | Family | Description |
|----------|--------|--------|-------------|
| 1 | nfi_7 | RSI | RSI < threshold + volume spike + EMA200 proximity |
| 2 | nfi_37 | RSI | SRSI + RMI double-dip reversal |
| 3 | nfi_44 | ROCR | 1h ROCR momentum + BB proximity |
| 4 | vwap | VWAP | Price below session VWAP + Bollinger band squeeze |
| 5 | local_uptrend | HMA/EMA | HMA50 rising + EMA12 > EMA26 + close > EMA12 |
| 6 | nfix29 | RSI | RSI reversal + volume confirmation (gated by S14) |
| 7 | nfix39 | Fisher | Fisher transform double-cross |
| 8 | clucha | ClucHA | Heikin-Ashi close < BB lower + delta expansion (gated by S13) |
| 9 | break | BB | Bollinger breakout + volume confirmation |
| 10 | dip | RSI/BB | Multi-indicator oversold convergence |

Only the highest-priority signal fires per bar. Maximum 1 entry per pair per bar.

### 2.2 Exit Conditions (checked in order)

1. **stoploss_floor** (-12%) -- hard stop, no exceptions
2. **trail_target_1** -- profit target + drawdown trailing (configurable in TRAIL_PARAMS)
3. **trail_target_2** -- wider profit target + tighter trail
4. **EMA crossover** (sell1/sell2) -- HMA50 cross + RSI + high_offset conditions
5. **Deadfish** -- narrow BB + below EMA200 + CMF < 0 (chop detection)
6. **Fisher trend** -- HA declining + fisher threshold breach

### 2.3 Gates (Regime Filters)

| Gate | Condition | Effect |
|------|-----------|--------|
| **G1** | BTC 1h close < SMA(4800×1h) | Code path is valid entry-block-only logic, but current YAML has `g1_enabled: false`; no force-exit path |
| **S13** | BTC 1h close < BTC 1h EMA200 | Suppress `clucha_signal` entries |
| **S14** | BTC 1h EMA200 24-bar slope <= 0 | Suppress `nfix29` entries |

G1 remains correct in code as an entry-block-only gate: `_check_entry` blocks only when `self._cfg.g1_enabled and not self._btc_g1_bull`, and BTC SMA state is updated only when the toggle is on. Current live YAML keeps `g1_enabled: false`, so the filter is inert while preserving the implementation for any future backtest-approved enablement.

S13 eliminates the clucha regime flip (IS: +$957, OOS without gate: -$143). S14 prevents nfix29 from entering during BTC downtrends.

---

## 3. Key Parameters

### Core Parameters (immutable -- DO NOT CHANGE without full WF revalidation)

| Parameter | Value | Meaning |
|-----------|-------|---------|
| WARMUP_BARS | 220 | ~18 hours of 5m bars for indicator priming |
| MIN_BUFFER_BARS | 650 | Minimum bars in deque before signal evaluation |
| MAX_OPEN_TRADES | 15 | Max concurrent positions |
| STOPLOSS_FLOOR | -0.12 | Hard stop at -12% |
| STAKE_AMOUNT | 100.0 | USD per position |
| FEE_RATE | 0.001 | 0.10% per side (Binance spot) |
| INITIAL_EQUITY | 4000.0 | Starting capital |

### Signal Parameters

All signal thresholds, BUY_PARAMS, SELL_PARAMS, NFI_PARAMS, SIGNAL_PARAMS, and TRAIL_PARAMS are defined in `core/config.py`. These are the Freqtrade-optimised values carried forward from the original strategy.

### Signal Priority Sort (cap management)

When multiple entries fire at the same timestamp and the cap is reached:
- Sort by: `(entry_time ASC, signal_priority DESC, volume_quintile DESC)`
- Signal priority: nfi_7=9 > nfi_37=8 > nfi_44=7 > vwap=6 > local_uptrend=5 > nfix29=4 > nfix39=3 > clucha=1 > break=2 > dip=0
- Volume quintile: 1-5 buckets from per-window volume analysis

### Risk controls summary (Dynamic Universe 2026-05-18)

| Control | Value / Status |
|---|---|
| Hard stop | 12% (`STOPLOSS_FLOOR`) |
| G1 BTC SMA | `g1_enabled: false` — code path OK, YAML-disabled universally |
| G9 volume | `g9_enabled: true`, `min_daily_notional_usdt: 1_000_000` ($1M/day) — rolling per-entry on live 5m buffers |
| Other SLBT YAML filters | G2 / G9-LIQ / G7 / RC1 / REG-V11 / S13 / S14 / VSCORE / GAMMA / G2-HO / G-VWAP all disabled in current YAML |
| Universe | **explicit list** — kept in `core/config.py UNIVERSE`; PG discovery blocked (SPOT: no futures candles) |

**Bug fixed 2026-05-18:** `_sl_on_btc_bar` call — S11 does not call `_sl_on_btc_bar` (no `SLGateMixin` in MRO); this fix applied to S2/S3/S7/S8 only.

**Bug fixed 2026-07-27:** operator pause semantics. S11 now checks the NUI
pause flag at the top of `_check_entry` and returns before any entry sizing or
order submission when paused. This is intentionally entry-only: `_check_exit`
and managed sell/force-exit paths are not gated by pause, so protective exits
continue to run while the strategy is paused for new entries.

---

## 4. Configuration

### YAML Config Fields

```yaml
strategy_path: "Newstrategy4dcaCTL_NT:Newstrategy4dcaCTL_NTStrategy"
config_path:   "Newstrategy4dcaCTL_NT:Newstrategy4dcaCTL_NTConfig"
account:       spot

strategy:
  venue: binance
  timeframe: 5m
  db_path: /app/data/binance_master_data.sqlite
  trades_db_path: /app/trades/ns4dca_ctl_trades.sqlite
  initial_equity: 4000.0
  max_open_trades: 15
  fee: 0.001
  universe: []    # Empty = auto-discover from core/config.py UNIVERSE

nui:
  db_path: /app/nui_db/nautilus_ui.sqlite
  strategy_id: ns4dca_ctl_binance_nt
  display_name: "ns4dca CTL (NT Spot)"
  version: "1.0.0"
```

### Spot ownership note

All managed spot exits in S11 must preserve the same NT `PositionId`
that was recorded in PG `live_trades.nt_position_id`. This applies to
operator reductions, operator force-exits, and the strategy's own exit
logic. Submitting a spot SELL without that `position_id` can reduce the
Binance balance correctly but still create a phantom SHORT in NT cache,
which the core `MARKET_EXIT_CHECK` timer will later BUY back.

### Universe & Data

- **Universe source**: `core/config.py UNIVERSE` list (~152 pairs)
- **Dynamic discovery**: empty `universe: []` triggers full auto-discovery
- **Data**: BTC 1h, per-pair 1h, and 5m warmup bars load from the NT-V3 marketdata PostgreSQL store when available.
- **Fallback**: if marketdata is unavailable, 5m bars warm up from live WebSocket and BTC gates remain fail-closed until enough BTC 1h history is loaded.

---

## 5. Backtest Results

### 5.1 Summary Table (NT Engine, 152 pairs, $5k start, 2020--2026)

| Period | Trades | Sharpe | MDD | CAGR | Calmar | Win% | Total PnL |
|--------|--------|--------|------|------|--------|------|-----------|
| **Full (2020-2026)** | 4,604 | **3.711** | -9.1% | 17.7% | 1.940 | 78.1% | **$6,744** |
| IS (2020-2022) | 2,869 | 5.512 | -9.1% | 29.9% | 3.276 | 77.3% | $3,464 |
| OOS (2023-2026) | 1,735 | **2.834** | **-3.3%** | 17.1% | **5.227** | 79.5% | $3,280 |
| WF (combined OOS) | 2,333 | 2.514 | -6.4% | 11.2% | 1.753 | 76.5% | $3,242 |

**IS to OOS Sharpe degradation: -48.6%**

### 5.2 Year-by-Year (NT Engine)

| Year | Trades | Win% | PnL | Sharpe | MDD | Market Context |
|------|--------|------|-----|--------|------|----------------|
| 2020 | 33 | 78.8% | $55 | 8.199 | -0.6% | COVID recovery (limited pairs) |
| 2021 | 2,110 | 79.6% | $3,208 | 7.610 | -9.2% | Full bull market |
| 2022 | 726 | 70.7% | $200 | 1.160 | -6.9% | Bear market (LUNA/FTX) |
| 2023 | 447 | 84.6% | $808 | 8.252 | -0.7% | Recovery |
| 2024 | 654 | 76.5% | $660 | 3.910 | -3.0% | BTC ETF, alt season |
| 2025 | 499 | 77.8% | $1,503 | 2.486 | -4.2% | Mixed/chop |
| 2026 | 135 | 83.7% | $309 | 6.703 | -0.7% | Partial year |

**Every single year is profitable.** 2022 is weakest (bear market) but still net positive.

### 5.3 Entry Signal Breakdown (Full Period)

| Signal | N | Win% | Avg$ | Total$ | IS to OOS |
|--------|---|------|------|--------|-----------|
| local_uptrend | 914 | 80.1% | $2.94 | $2,691 | STABLE |
| vwap | 905 | 78.8% | $1.46 | $1,322 | STABLE |
| clucha_signal | 1,660 | 76.1% | $0.66 | $1,090 | STABLE (gated) |
| nfi_7 | 303 | 80.5% | $2.20 | $668 | STABLE |
| break_signal | 299 | 78.3% | $1.46 | $438 | STABLE |
| nfix39 | 188 | 85.6% | $1.77 | $333 | STABLE |
| nfi_44 | 28 | 71.4% | $6.11 | $171 | FLIP (2 OOS trades) |
| nfi_37 | 91 | 72.5% | $0.58 | $53 | STABLE |
| nfix29 | 216 | 75.9% | -$0.10 | -$22 | IMPROVED |

**8/9 signals stable or improved OOS.** nfi_44 has only 2 OOS trades (statistically irrelevant).

### 5.4 Exit Reason Breakdown

| Exit Reason | Count | % |
|-------------|-------|---|
| static_exit (EMA/deadfish/fisher) | 4,059 | 88.2% |
| stoploss_floor (-12%) | 436 | 9.5% |
| trail_target_2 | 106 | 2.3% |
| trail_target_1 | 2 | 0.04% |

---

## 6. Walk-Forward Validation (NT Engine)

**18-month train / 6-month test / 6-month step, 10 windows, 152 pairs.**

| W | Period | Pairs | Trades | Sharpe | MDD | CAGR | PnL | Result |
|---|--------|-------|--------|--------|------|------|------|--------|
| 1 | 2021-07 to 2022-01 | 82 | 368 | 6.169 | -6.1% | 19.8% | $453 | PASS |
| 2 | 2022-01 to 2022-07 | 95 | 375 | **-0.871** | -7.0% | -3.1% | -$77 | **FAIL** |
| 3 | 2022-07 to 2023-01 | 102 | 192 | 1.924 | -3.5% | 3.9% | $94 | PASS |
| 4 | 2023-01 to 2023-07 | 84 | 157 | **10.272** | -0.2% | 16.5% | $374 | PASS |
| 5 | 2023-07 to 2024-01 | 100 | 137 | 6.768 | -0.6% | 8.8% | $215 | PASS |
| 6 | 2024-01 to 2024-07 | 123 | 357 | 4.860 | -3.0% | 22.7% | $525 | PASS |
| 7 | 2024-07 to 2025-01 | 132 | 242 | 3.034 | -2.2% | 5.5% | $134 | PASS |
| 8 | 2025-01 to 2025-07 | 142 | 219 | 2.806 | -4.0% | 6.4% | $153 | PASS |
| 9 | 2025-07 to 2026-01 | 127 | 187 | 2.992 | -5.0% | 50.5% | $1,122 | PASS |
| 10 | 2026-01 to 2026-07 | 113 | 99 | 6.369 | -0.6% | 28.2% | $248 | PASS |

**Pass rate: 9/10 (90%).** Only W2 fails (Jan-Jul 2022 bear market crash, LUNA/FTX era). Mean Sharpe: 4.432.

---

## 7. NT vs VBT Engine Comparison

### 7.1 Walk-Forward Per-Window Comparison (152 pairs)

| W | VBT Sharpe | NT Sharpe | NT vs VBT | VBT MDD | NT MDD |
|---|-----------|-----------|-----------|---------|--------|
| 1 | 3.017 | 6.169 | +104% | -1.0% | -6.1% |
| 2 | -0.613 | -0.871 | both fail | -6.1% | -7.0% |
| 3 | 1.608 | 1.924 | +20% | -1.4% | -3.5% |
| 4 | 3.867 | 10.272 | +166% | -0.1% | -0.2% |
| 5 | 2.891 | 6.768 | +134% | -0.5% | -0.6% |
| 6 | 2.265 | 4.860 | +115% | -2.7% | -3.0% |
| 7 | 1.339 | 3.034 | +126% | -1.0% | -2.2% |
| 8 | 0.436 | 2.806 | +543% | -3.3% | -4.0% |
| 9 | 1.409 | 2.992 | +112% | -0.7% | -5.0% |
| 10 | 2.193 | 6.369 | +190% | -0.4% | -0.6% |
| **Mean** | **1.841** | **4.432** | **+141%** | | |
| **Overall** | **0.931** | **2.514** | **+170%** | **-5.6%** | **-6.4%** |

### 7.2 IS/OOS Comparison

| Metric | VBT IS | NT IS | VBT OOS | NT OOS |
|--------|--------|-------|---------|--------|
| Trades | 2,159 | 2,869 | 477 | 1,735 |
| Sharpe | 3.429 | 5.512 | 0.710 | 2.834 |
| MDD | -2.0% | -9.1% | -0.9% | -3.3% |
| CAGR | 20.7% | 29.9% | 7.1% | 17.1% |
| Win% | 71.5% | 77.3% | 72.5% | 79.5% |
| IS to OOS degrad | | | -79.3% | -48.6% |

### 7.3 Signal Stability Comparison (OOS)

| Signal | VBT OOS | NT OOS | NT Advantage |
|--------|---------|--------|--------------|
| clucha_signal | REGIME FLIP (-$143) | STABLE (+$133) | Gate + universe size |
| local_uptrend | STABLE ($737) | STABLE ($1,771) | 2.4x more PnL |
| vwap | STABLE ($118) | STABLE ($683) | 5.8x more PnL |
| nfi_7 | degraded ($9) | STABLE ($135) | 15x more PnL |

**Key difference**: NT's 152-pair universe provides diversification that stabilises signals. VBT's 37-pair universe concentrates risk and makes clucha flip negative OOS.

### 7.4 37-Pair Direct Comparison (NT sim vs VBT)

| Engine | Trades | Sharpe | MDD | Win% | Total PnL |
|--------|--------|--------|------|------|-----------|
| NT (37 pairs) | 468 | 3.592 | -2.8% | 79.9% | $1,442 |
| VBT (37 pairs) | ~470 | ~3.5 | ~-3% | ~80% | ~$1,440 |

Near-perfect parity between engines on matched universe.

---

## 8. IS to OOS Degradation Analysis

| Metric | IS | OOS | Delta |
|--------|-----|-----|-------|
| Sharpe | 5.512 | 2.834 | -48.6% |
| MDD | -9.1% | -3.3% | improved |
| CAGR | 29.9% | 17.1% | -42.8% |
| Win Rate | 77.3% | 79.5% | +2.2pp |
| Trades | 2,869 | 1,735 | -39.5% |
| Avg PnL/trade | $1.21 | $1.89 | +56.2% |
| Avg Hold (h) | 2.3 | 3.2 | +39% |

**Sharpe degradation -48.6% is driven by IS being inflated by 2021 bull (2,110 trades, Sharpe 7.6).** OOS risk metrics actually improve: MDD -9.1% to -3.3%, win rate up, avg PnL/trade up 56%.

Per-signal IS to OOS:

| Signal | IS N | IS WR | IS Avg$ | OOS N | OOS WR | OOS Avg$ | Verdict |
|--------|------|-------|---------|-------|--------|----------|---------|
| local_uptrend | 608 | 77.8% | $1.51 | 306 | 84.6% | $5.79 | STABLE |
| vwap | 532 | 75.6% | $1.20 | 373 | 83.4% | $1.83 | STABLE |
| clucha_signal | 1,058 | 77.7% | $0.90 | 602 | 73.4% | $0.22 | STABLE |
| nfi_7 | 217 | 81.6% | $2.45 | 86 | 77.9% | $1.57 | STABLE |
| break_signal | 133 | 77.4% | $1.28 | 166 | 78.9% | $1.61 | STABLE |
| nfix39 | 91 | 85.7% | $1.80 | 97 | 85.6% | $1.75 | STABLE |
| nfi_44 | 26 | 73.1% | $6.63 | 2 | 50.0% | -$0.56 | FLIP (irrelevant N) |
| nfi_37 | 42 | 71.4% | $0.76 | 49 | 73.5% | $0.43 | STABLE |
| nfix29 | 162 | 71.0% | -$0.76 | 54 | 90.7% | $1.87 | IMPROVED |

---

## 9. Acceptance Gate Status

| Gate | Threshold | Result | Status |
|------|-----------|--------|--------|
| OOS Sharpe >= 0.5 (minimum) | >= 0.5 | **2.834** | PASS |
| OOS Sharpe >= 1.0 (target) | >= 1.0 | **2.834** | PASS |
| WF pass rate >= 80% | >= 80% | **9/10 (90%)** | PASS |
| Every year profitable | all years | **7/7** | PASS |
| OOS MDD < -10% | < -10% | **-3.3%** | PASS |
| Signal stability >= 80% | >= 80% | **8/9 (89%)** | PASS |

---

## 10. Known Issues & Lessons

1. **Marketdata warmup required**: Live NT deployment expects the data-updater to maintain BTC 1h, pair 1h, and 5m candles in PostgreSQL. If the marketdata DSN or history is missing, BTC-gated entries fail closed and 5m indicators warm up from live WebSocket.
2. **Clucha regime flip**: Without S13 gate, clucha flips from +$957 IS to -$143 OOS. The S13 gate (BTC 1h < EMA200) keeps it positive.
3. **nfix29 negative IS**: -$123 IS but +$101 OOS. S14 gate suppresses the worst entries. Net effect: marginal, but gate prevents downside in bear.
4. **W2 is structural**: Jan-Jul 2022 (LUNA/FTX crash) fails in both VBT and NT. This is a known bear market window, not a strategy bug.
5. **2021 dominates IS**: 2,110 of 2,869 IS trades are from 2021 alone. IS Sharpe inflated by bull market volume.
6. **HMA uses WMA not EMA**: FT qtpylib.hull_moving_average uses WMA internally. Port uses WMA (correct). Do not substitute EMA.
7. **RSI SMA-seeded Wilder init**: ta.RSI uses n-1 diffs with SMA seed + 1-bar shift. Implemented faithfully from FT.
8. **1h merge lookahead**: +55m shift applied to prevent future data leakage on 1h timeframe signals.
9. **Next-bar fill model**: VBT shifts entry signals by 1 bar. NT runtime inherently has next-bar fill via event-driven architecture.
10. **Indicator computation bottleneck**: 152 pairs x 900K bars x 30 indicators takes ~100 minutes. This is the startup warm-up cost.

---

## 11. Architecture

### NautilusTrader Integration

```
NautilusTrader TradingNode
+-- BinanceDataClient (SPOT)
|   +-- 5m bar WebSocket subscriptions for 152 universe pairs
|   +-- 1h bar subscription for BTC (S13/S14 gates)
+-- BinanceExecClient (SPOT)
|   +-- submit_order() -- market orders for entry/exit
+-- Newstrategy4dcaCTL_NTStrategy (Strategy subclass)
    +-- on_start()     -- subscribe bars, load BTC 1h from DB, init state
    +-- on_bar()       -- 5m signal logic via core/ + position management
    +-- on_stop()      -- graceful shutdown
```

### Signal Pipeline

```
5m bar received (on_bar)
  -> Append to pair's deque buffer (700 bar max)
  -> Convert deque to numpy arrays
  -> compute_all_5m(arrays)      -- 30+ indicators
  -> compute_entry_signals()      -- 10 signals, priority-sorted
  -> Apply S13/S14 gates          -- suppress clucha/nfix29 if BTC bearish
  -> Check max_open_trades cap    -- signal-priority + volume-quintile sort
  -> If entry: submit MarketOrder, record trade in SQLite
  -> compute_exit_signals()       -- 6 exit conditions on open positions
  -> If exit: submit MarketOrder, close trade in SQLite
  -> Write health file
```

### Core Module

```
S11/S11_ns4dca_Binance/
  Newstrategy4dcaCTL_NT.py       <- NT Strategy subclass (~950 lines)
  ns4dca_ctl_nt_config.yaml      <- YAML config
  STRATEGY.md                    <- This file
  core/
    __init__.py
    config.py                    <- All params, universe, signal thresholds
    indicators.py                <- compute_all_5m(), compute_all_1h(), ema()
    signals.py                   <- 10 entry signals, 6 exit conditions
```

### Data Dependencies

| Data | Source | Table | Notes |
|------|--------|-------|-------|
| BTC 1h close | NT-V3 marketdata PG | candles | For G1/S13/S14 gates; 4900 bars are loaded only if G1 is enabled |
| 5m bars | NT-V3 marketdata PG + live WebSocket fallback | candles / live feed | DB warmup passes immediately when updater has history |
| Universe list | core/config.py | N/A | ~152 USDT spot pairs |

---

## 12. Deployment

### Docker Stack

```bash
# Build image (if not already built)
cd /home/neelesh/Nautilus_Trader_V2_Dev
docker build -t nautilus-runner:latest -f user_data/docker/Dockerfile.nautilus .

# Start demo
docker compose -f user_data/docker/deployments/ns4dca_ctl_binance_nt.docker-compose.yml up -d

# Check logs
docker logs -f ns4dca-ctl-binance-demo

# Check health
docker inspect --format='{{.State.Health.Status}}' ns4dca-ctl-binance-demo

# Stop
docker compose -f user_data/docker/deployments/ns4dca_ctl_binance_nt.docker-compose.yml down
```

### Prerequisites

- `nautilus-runner:latest` Docker image built
- Binance Demo API credentials in secrets:
  - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/secrets/binance_demo_api_key.secret`
  - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/secrets/binance_demo_api_secret.secret`
- SQLite DB populated: `user_data/db/binance_master_data.sqlite`
- Docker networks created: `nautilus-net`, `strategy-net`

### Modes

| Flag | Environment | API Endpoint | Orders |
|------|-------------|-------------|--------|
| `--dry-run` | LIVE | api.binance.com | None (log only) |
| `--demo` | DEMO | demo.binance.com | Paper orders |
| `--live` | LIVE | api.binance.com | **REAL MONEY** |

### Container Hardening

- `read_only: true` + tmpfs /tmp:64m
- `cap_drop: [ALL]` + `security_opt: [no-new-privileges:true]`
- Docker secrets for API keys (not env vars)
- Strategy code mounted `:ro`
- DB mounted `:rw` (for SQLite WAL only)
- 2048M memory limit, 1.5 CPU limit
- HEALTHCHECK: 7200s max age on `/tmp/ns4dca_ctl_nt_health`

### Monitoring

```bash
# Tail logs
docker logs -f ns4dca-ctl-binance-demo

# Check open trades
sqlite3 user_data/trades/ns4dca_ctl_trades.sqlite \
  "SELECT symbol, entry_tag, entry_price, pnl, status FROM trades WHERE status='open'"

# NautilusUI dashboard
http://localhost:8090
```

---

## 13. NautilusUI Integration

Strategy ID: `ns4dca_ctl_binance_nt`
- Registers on startup
- Heartbeat every 10 minutes
- Reports trade opens/closes with PnL
- Display name: "ns4dca CTL (NT Spot)"

---

## 14. Files

```
S11/S11_ns4dca_Binance/
  Newstrategy4dcaCTL_NT.py       # Strategy subclass (all signal logic via core/, ~950 lines)
  ns4dca_ctl_nt_config.yaml      # YAML config ($4,000 capital, spot, 5m)
  STRATEGY.md                    # This file
  core/
    __init__.py                  # Package marker
    config.py                    # All params, universe, signal thresholds (12KB)
    indicators.py                # 30+ indicators: HMA, RSI, BB, VWAP, Fisher, etc. (43KB)
    signals.py                   # 10 entry signals, 6 exit conditions (39KB)
```

Docker compose: `user_data/docker/deployments/ns4dca_ctl_binance_nt.docker-compose.yml`

---

## 15. Version History

| Version | Change | Result | Decision |
|---------|--------|--------|----------|
| **VBT Phase 1** | Freqtrade to VBT port, 13 bugs fixed (HMA, RSI, sell1x1.01, 1h lookahead) | Parity achieved | Foundation |
| **S12** | Signal-priority + volume-quintile cap sort (fixes FIFO alphabetical bias) | Structural fix | Retained |
| **S13** | Clucha bear gate (BTC 1h < EMA200 suppresses clucha) | Eliminates -$364 WF drag | **Production** |
| **S14** | nfix29 slope gate (BTC 1h EMA200 slope <= 0 suppresses nfix29) | Minor improvement | Retained |
| **NT Port** | NautilusTrader Strategy subclass, event-driven execution | 99.8% VBT parity | **Current** |
| **Dynamic Universe (2026-05-18)** | G1 entry block (no force-exit Phase 1); G9 $1M rolling per-entry on live buffers; `_btc_1h_close` depth raised to `max(300, btc_sma_bars+100)`; universe kept explicit (SPOT blocker) | G1 adds BTC bear suppression | **Production** |

---

_Sources: nt_full_backtest.py results (2026-03-27), BACKTEST_REPORT.md, ns4dca_vbt_port.md, core/config.py, Newstrategy4dcaCTL_NT.py_
