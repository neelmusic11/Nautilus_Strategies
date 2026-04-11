# Alpha Card — HL-A04 — Mark–Oracle Dislocation Reversion

**Status:** Draft  
**Venue:** Hyperliquid (Perps)  
**First written:** 2026‑04‑10  
**Owner:** Quant Research

> **Non‑negotiable:** This system will handle real capital; therefore all design, testing, and validation must meet production‑grade reliability and risk standards.

---

## 1) Hypothesis (mechanism)

**Statement:**  
When **mark price** deviates from **oracle price** beyond a threshold, the deviation mean-reverts, enabling a short-horizon contrarian strategy with strict risk caps.

**Mechanism:**  
- Oracle represents an external reference; mark can be temporarily displaced by local order flow / liquidity shocks.  
- Arbitrage/hedging flow (and funding incentives) tends to restore alignment.

**Regime dependence:**  
- Stronger in liquid coins and during transient shocks; weaker when oracle lags true price discovery.

**Falsifiable predictions:**  
- P1: Large `|mark_px - oracle_px| / oracle_px` predicts reversion in the next 1–30 minutes.  
- P2: Effect size correlates with spread widening and low depth (higher temporary impact).

---

## 2) Required datasets (no fabrication)

| Dataset | Fields | Source (official/vendor/capture) | Notes |
|---|---|---|---|
| Asset contexts | `mark_px`, `oracle_px`, `premium`, `impact_pxs` | `/info` `metaAndAssetCtxs`; vendor `activeAssetCtx`; S3 ctx archive | Need cadence sufficient for signal |
| L2 book | depth + bbo | S3 L2 snapshots; vendor; WS capture | Slippage/capacity |
| Trades | last price, volume | WS capture; vendor | Realized move and timing |

**Horizon required:** ≥ 180 days  
**Universe:** BTC/ETH + next 10 by volume  
**Data QA gates required:** timestamp alignment; mark/oracle plausibility checks; gap detection.

---

## 3) Leakage and bias controls

- Do not use future oracle updates; only current oracle at decision time.  
- Enforce decision latency.

---

## 4) Backtest protocol (must be conservative)

**Primary evaluation:**
- Event study on dislocation events, then strategy backtest with explicit execution.

**Cost model sweep:**
- Assume taker execution during dislocations (conservative).  
- Heavy slippage stress.

**Capacity proxy:**
- Use `impact_pxs` and L2 depth to bound notional.

---

## 5) Reject conditions (hard stops)

- Reversion is too slow relative to costs / liquidation risk.  
- Oracle lag causes false signals (requires separate validation).

---

## 6) Forward test plan (mandatory)

**Testnet:** validate data semantics only.  
**Mainnet canary:** tiny-notional with strict stop-loss and reconciliation.

---

## 7) Decision log

| Date | Change | Reason | Evidence |
|---|---|---|---|
| 2026‑04‑10 | Created | Perps-specific dislocation hypothesis | Dossier + asset_ctx evidence table |

