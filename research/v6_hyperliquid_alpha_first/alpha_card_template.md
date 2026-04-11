# Alpha Card — <ID> — <Short Name>

**Status:** Draft | Rejected | Validated (Forward Test)  
**Venue:** Hyperliquid (Perps)  
**First written:** YYYY‑MM‑DD  
**Owner:** <name>

> **Non‑negotiable:** This system will handle real capital; therefore all design, testing, and validation must meet production‑grade reliability and risk standards.

---

## 1) Hypothesis (mechanism)

**Statement:**  
<One sentence>

**Mechanism:**  
<Explain the causal story. What is the inefficiency? Why does it exist on Hyperliquid specifically?>

**Regime dependence:**  
<When should it work / fail?>

**Falsifiable predictions:**  
- P1: …
- P2: …

---

## 2) Required datasets (no fabrication)

**Minimum fields required (with source):**

| Dataset | Fields | Source (official/vendor/capture) | Notes |
|---|---|---|---|
| Trades | … | WS capture / official | … |
| L2 book | … | official S3 / vendor / WS | … |
| Funding | … | `/info` fundingHistory | hourly settlement |
| Mark/Index | … | assetCtxs / WS | mark-based triggers |

**Horizon required:** <e.g. 180 days>  
**Universe:** <coins>  
**Data QA gates required:** continuity + duplicates + invariants + cross-checks

---

## 3) Leakage and bias controls

- No lookahead on candles derived from trades
- Use exchange timestamps for event ordering
- Enforce realistic signal delay (latency sweep)
- Avoid survivorship bias (delistings / universe changes)

---

## 4) Backtest protocol (must be conservative)

**Primary evaluation:**
- Walk‑forward OOS splits: <define windows>
- Parameter stability: <grid / priors>

**Cost model sweep (must pass all):**
- Fees: maker/taker by tier (conservative)
- Slippage: baseline + stress
- Latency: <0ms, 250ms, 1s, 5s> (choose appropriate)

**Capacity proxy:**
- Use L2 depth / notional impact proxy
- Report max deployable notional before edge collapses

**Statistics / false discovery:**
- Bootstrap / block bootstrap where appropriate
- Permutation tests or Reality Check / FDR control if testing multiple ideas

---

## 5) Reject conditions (hard stops)

- Edge disappears under conservative costs
- Edge not stable across regimes or OOS splits
- Edge relies on unverified/unstable data fields
- Edge requires execution style not supported by validated venue semantics

---

## 6) Forward test plan (mandatory)

**Testnet:**  
- Order types: …
- Kill-switches: …
- Metrics: …

**Mainnet tiny-notional canary:**  
- Max position: …
- Max daily loss: …
- Reconciliation checks: …
- Stop conditions: …

---

## 7) Decision log

| Date | Change | Reason | Evidence |
|---|---|---|---|
| YYYY‑MM‑DD | … | … | link/log |

