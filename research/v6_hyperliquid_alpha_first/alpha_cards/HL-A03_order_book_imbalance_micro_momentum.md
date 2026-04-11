# Alpha Card — HL-A03 — Order Book Imbalance Micro‑Momentum

**Status:** Draft  
**Venue:** Hyperliquid (Perps)  
**First written:** 2026‑04‑10  
**Owner:** Quant Research

> **Non‑negotiable:** This system will handle real capital; therefore all design, testing, and validation must meet production‑grade reliability and risk standards.

---

## 1) Hypothesis (mechanism)

**Statement:**  
Short-horizon order book imbalance (OBI) predicts near-term returns; a low/medium-frequency version can extract edge net of fees on Hyperliquid for liquid perps.

**Mechanism:**  
- Persistent bid/ask depth asymmetry can reflect informed flow, inventory pressure, or latency in liquidity provision.  
- If the venue’s L2 feed is sufficiently consistent and we control latency/fees, imbalance can be monetized via small directional trades or skewed quoting.

**Regime dependence:**  
- Strongest in high-liquidity coins; likely degrades in noisy illiquid tails.  
- May fail under fast regime shifts or when imbalance is dominated by spoofing/toxic flow.

**Falsifiable predictions:**  
- P1: Imbalance signal has monotonic relationship with forward returns at 5s–5m horizons.  
- P2: After adding realistic latency + taker fees, only some horizons remain positive.

---

## 2) Required datasets (no fabrication)

| Dataset | Fields | Source (official/vendor/capture) | Notes |
|---|---|---|---|
| L2 book | best bid/ask + depth arrays | Official S3 L2 snapshots; vendor `l2Book`; WS capture | Must handle gaps/reconnect snapshots |
| Trades | `time_ms`, `px`, `sz`, `side` | WS capture; vendor | For return labeling + aggressor proxies |
| Fees | maker/taker schedule | Official docs | Must parameterize by our tier |

**Horizon required:** ≥ 180 days (high-frequency signals need lots of samples)  
**Universe:** start with BTC/ETH, then top ~10 perps  
**Data QA gates required:** monotonic timestamps; book sorting; crossed-book detection; gap detector.

---

## 3) Leakage and bias controls

- Use strictly event-time features; no future book levels.  
- Enforce signal delay (latency sweep).  
- Avoid label leakage when building features (e.g., do not use return window overlapping feature aggregation window).

---

## 4) Backtest protocol (must be conservative)

**Primary evaluation:**
- Start with an event study (signal → forward return curve) to confirm shape.  
- Only then implement a strategy with explicit execution model.

**Cost model sweep:**
- Taker fees baseline + stress.  
- Slippage modeled from L2 depth (impact proxy).  
- Latency: 250ms / 1s / 5s.

**Capacity proxy:**
- Report edge vs notional; expect small capacity.

**Statistics:**
- Block bootstrap by time-of-day and day to control autocorrelation.

---

## 5) Reject conditions (hard stops)

- Edge disappears with latency ≥ 1s or with stressed slippage.  
- Edge fails out-of-sample or is unstable across coins.  
- Data feed quality insufficient (frequent gaps / inconsistent book).

---

## 6) Forward test plan (mandatory)

**Testnet:**  
- Validate event-time ordering and book handling; do not rely on testnet liquidity for PnL.

**Mainnet tiny-notional canary:**  
- Strict cap on order rate; stop on any drift in book lag metrics.  
- Run with kill-switches and reconciliation.

---

## 7) Decision log

| Date | Change | Reason | Evidence |
|---|---|---|---|
| 2026‑04‑10 | Created | Order-book hypothesis backlog | Dossier + paper P-EXEC-006 review |

