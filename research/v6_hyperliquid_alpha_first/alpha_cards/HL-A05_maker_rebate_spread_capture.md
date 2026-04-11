# Alpha Card — HL-A05 — Maker Rebate + Spread Capture (Toxicity‑Filtered)

**Status:** Draft  
**Venue:** Hyperliquid (Perps)  
**First written:** 2026‑04‑10  
**Owner:** Quant Research

> **Non‑negotiable:** This system will handle real capital; therefore all design, testing, and validation must meet production‑grade reliability and risk standards.

---

## 1) Hypothesis (mechanism)

**Statement:**  
In selected regimes, passive quoting can capture **spread + maker rebate** while avoiding adverse selection using simple toxicity filters (volatility/imbalance/spread).

**Mechanism:**  
- Maker rebates and spreads compensate liquidity providers.  
- Edge exists only if we can avoid toxic periods (information-driven flow) and manage inventory risk (mark-price liquidation).

**Regime dependence:**  
- Likely only in highly liquid coins and at specific times; fragile under competition and latency disadvantage.

**Falsifiable predictions:**  
- P1: A conservative, maker-only simulator shows positive expectancy in stable regimes net of rebates/fees assumptions.  
- P2: Forward test fill-to-model discrepancy stays within tolerance; otherwise reject.

---

## 2) Required datasets (no fabrication)

| Dataset | Fields | Source (official/vendor/capture) | Notes |
|---|---|---|---|
| L2 book | depth arrays; bbo; spread | Official S3 L2; vendor `l2Book`; WS capture | Must be high-fidelity |
| Trades | trade prints for micro-vol + direction | WS capture; vendor | Used for toxicity filters |
| Fees | maker rebates/taker fees by tier | Official docs | Must model our tier conservatively |
| Asset contexts | mark/oracle/premium | `/info` `metaAndAssetCtxs` | Inventory risk triggers use mark price |

**Horizon required:** ≥ 180 days  
**Universe:** BTC/ETH only initially  
**Data QA gates required:** strict book invariants + gap detector.

---

## 3) Leakage and bias controls

- Fill simulation must not assume fills that are impossible (queue priority, cancels).  
- Avoid “mid-touch” fill bias; require conservative fill probability assumptions.  
- Include latency in quote placement/cancel logic.

---

## 4) Backtest protocol (must be conservative)

**Primary evaluation:**
- Build a maker-only simulator with explicit assumptions and stress parameters.
- Sensitivity sweeps over:
  - queue position disadvantage,
  - cancel latency,
  - partial fills,
  - spread regime.

**Cost model sweep:**
- Maker rebate: use worse-than-expected tier.  
- Slippage: adverse selection penalty model.

**Capacity proxy:**
- Inventory limits and L2 depth.

---

## 5) Reject conditions (hard stops)

- Edge collapses under modest queue disadvantage assumptions.  
- Requires sub-second latency without node-local infra (out of current scope).  
- Forward test shows systematic model error (fills/slippage mismatch).

---

## 6) Forward test plan (mandatory)

**Testnet:** validate OMS semantics, post-only behavior, cancels, and reconciliation.  
**Mainnet canary:** tiny size, strict inventory caps, immediate kill on abnormal adverse selection.

---

## 7) Decision log

| Date | Change | Reason | Evidence |
|---|---|---|---|
| 2026‑04‑10 | Created | MM hypothesis backlog (deferred until infra maturity) | Dossier + Hyperliquid rate-limit/latency constraints |

