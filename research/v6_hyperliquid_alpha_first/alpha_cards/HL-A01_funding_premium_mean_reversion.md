# Alpha Card — HL-A01 — Funding/Premium Mean Reversion

**Status:** Draft  
**Venue:** Hyperliquid (Perps)  
**First written:** 2026‑04‑10  
**Owner:** Quant Research

> **Non‑negotiable:** This system will handle real capital; therefore all design, testing, and validation must meet production‑grade reliability and risk standards.

---

## 1) Hypothesis (mechanism)

**Statement:**  
When the perp **premium** (mark vs oracle) and/or **funding rate** become extreme, subsequent returns exhibit **mean reversion** as marginal flow flips (arb/hedging/liquidations complete).

**Mechanism:**  
- Hyperliquid funding and premium are functions of mark price vs oracle/index; extremes represent crowded positioning or transient dislocations.  
- As funding/premium extremes persist, incentives attract contrarian liquidity (position unwind, hedging) leading to reversion.

**Regime dependence:**  
- Expected to work best in high-liquidity majors; may fail during trend accelerations and liquidation cascades.

**Falsifiable predictions:**  
- P1: Conditional on premium z-score > threshold at hourly sampling, forward 1–4h return has opposite sign with statistically significant effect.  
- P2: Effect survives conservative fees/slippage assumptions and is stable across walk-forward windows.

---

## 2) Required datasets (no fabrication)

**Minimum fields required (with source):**

| Dataset | Fields | Source (official/vendor/capture) | Notes |
|---|---|---|---|
| Asset contexts | `ts_recv_ns`, `coin`, `mark_px`, `oracle_px`, `premium`, `funding`, `open_interest` | Official `/info` `metaAndAssetCtxs` snapshots; vendor `activeAssetCtx`; official S3 asset ctx archive | Needs sufficient cadence for signal sampling |
| Funding history | `time_ms`, `coin`, `funding_rate`, `premium` | Official `/info` `fundingHistory`; vendor | Confirm sign convention + exact settlement times |
| Returns proxy | `t_open_ms`, `close` (or mid from trades) | Official `candleSnapshot` or derived from trades | Use exchange timestamps only |
| Slippage proxy | L2 levels (`bids_px/sz`, `asks_px/sz`) | Official S3 L2 snapshots; vendor; WS capture | Capacity + realistic fill modeling |

**Horizon required:** ≥ 180 days (prefer ≥ 365)  
**Universe:** start with BTC/ETH/SOL + top ~20 liquid perps  
**Data QA gates required:** continuity + duplicates + invariants + cross-checks (candles vs trades where overlap exists)

---

## 3) Leakage and bias controls

- No lookahead on candles derived from trades (strict event-time ordering).  
- Enforce realistic signal delay (latency sweep).  
- Avoid survivorship bias: include delistings / universe changes where applicable.  
- Do not tune thresholds on the final OOS window.

---

## 4) Backtest protocol (must be conservative)

**Primary evaluation:**
- Walk‑forward OOS splits: e.g., 90d train / 30d test rolling; final untouched OOS block.  
- Parameter stability: threshold neighborhoods; not single best-fit.

**Cost model sweep (must pass all):**
- Fees: conservative maker/taker tier assumption (worse than expected).  
- Slippage: L2-based impact proxy + stress multiplier.  
- Latency: 250ms / 1s / 5s sensitivity (appropriate for low/medium frequency).

**Capacity proxy:**
- Max deployable notional vs L2 depth at signal times.

**Statistics / false discovery:**
- Block bootstrap by day/week; control for multiple testing across coins/thresholds.

---

## 5) Reject conditions (hard stops)

- Edge disappears under conservative costs.  
- Edge unstable across walk-forward windows or coin subsets.  
- Edge depends on data fields we cannot reproduce or verify.  
- Forward test fails tolerance bands (returns distribution, turnover, fee drag).

---

## 6) Forward test plan (mandatory)

**Testnet:**  
- Order types: limit/market only; no complex triggers initially.  
- Kill-switches: max position, max daily loss, max order rate, max leverage, hard cancel-all.  
- Metrics: fill rate, slippage vs expected, reconciliation diffs.

**Mainnet tiny-notional canary:**  
- Max position: ≤ 0.1% of intended scale.  
- Max daily loss: pre-defined hard stop.  
- Reconciliation checks: positions, balances, funding payments vs model.  
- Stop conditions: any unreconciled mismatch or abnormal slippage spikes.

---

## 7) Decision log

| Date | Change | Reason | Evidence |
|---|---|---|---|
| 2026‑04‑10 | Created | Hypothesis backlog start | Dossier + research log |

