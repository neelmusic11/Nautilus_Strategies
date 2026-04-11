# Alpha Card — HL-A02 — Open Interest Shock Reversal (Liquidation Proxy)

**Status:** Draft  
**Venue:** Hyperliquid (Perps)  
**First written:** 2026‑04‑10  
**Owner:** Quant Research

> **Non‑negotiable:** This system will handle real capital; therefore all design, testing, and validation must meet production‑grade reliability and risk standards.

---

## 1) Hypothesis (mechanism)

**Statement:**  
Large, fast **open interest drops** around extreme moves indicate liquidation/forced deleveraging; after the forced flow completes, price exhibits **short-horizon mean reversion**.

**Mechanism:**  
- Liquidations/forced closes mechanically reduce OI.  
- After a cascade ends, marginal pressure subsides and liquidity replenishes, often producing snap-back.

**Regime dependence:**  
- Most relevant in high-leverage, high-vol regimes; may fail when the move is information-driven and continues trending.

**Falsifiable predictions:**  
- P1: Conditional on OI drop exceeding threshold within Δt (e.g., 1–5 min), next 1–30 min returns show reversal.  
- P2: Edge concentrates around high premium / widened spreads, and fails outside those regimes.

---

## 2) Required datasets (no fabrication)

**Minimum fields required (with source):**

| Dataset | Fields | Source (official/vendor/capture) | Notes |
|---|---|---|---|
| Asset contexts | `ts_recv_ns`, `coin`, `open_interest`, `premium`, `mark_px`, `oracle_px` | Vendor `activeAssetCtx` or high-cadence official capture; official S3 ctx archive | Requires high cadence; sparse snapshots may be insufficient |
| L2 book | `best_bid_px`, `best_ask_px`, depth | Official S3 L2; vendor; WS capture | Needed for spread/liquidity regime + slippage |
| Trades | `time_ms`, `px`, `sz`, `side` | WS capture; vendor | Needed for realized move and timing |
| Funding | hourly funding series | `/info` `fundingHistory` | Secondary filter / regime |

**Horizon required:** ≥ 180 days (to cover multiple vol regimes)  
**Universe:** majors + volatile midcaps (where liquidations are frequent)  
**Data QA gates required:** OI continuity checks, timestamp monotonicity, gap detection.

---

## 3) Leakage and bias controls

- Use only information available up to decision time (no post-event OI readings).  
- Enforce decision latency; avoid “instantaneous” reaction in backtest.  
- Avoid conditioning on outcomes (e.g., do not define “cascade” using future lows/highs).

---

## 4) Backtest protocol (must be conservative)

**Primary evaluation:**
- Event study + strategy backtest:
  - Identify OI shock events (predefined thresholds).
  - Measure forward returns with slippage and spread costs.

**Cost model sweep:**
- Apply worse-than-expected taker fees (likely taker during cascades).  
- Stress slippage heavily (liquidity impaired during cascades).  
- Latency: 250ms / 1s / 5s.

**Capacity proxy:**
- Use immediate post-event depth; assume partial fills.

**Statistics:**
- Bootstrap across events; control for multiple testing (thresholds × horizons × coins).

---

## 5) Reject conditions (hard stops)

- Edge disappears under stressed slippage assumptions.  
- Events are too rare or too clustered to support stable inference.  
- The signal cannot be computed reliably from available data cadence.

---

## 6) Forward test plan (mandatory)

**Testnet:**  
- Validate data plumbing + event detection only; do not infer PnL realism.

**Mainnet tiny-notional canary:**  
- Very tight loss limits; hard stop on repeated slippage spikes.  
- Require real-time reconciliation (positions vs expected).

---

## 7) Decision log

| Date | Change | Reason | Evidence |
|---|---|---|---|
| 2026‑04‑10 | Created | Liquidation/constraint-flow hypothesis backlog | Dossier + paper P-RISK-001 review |

