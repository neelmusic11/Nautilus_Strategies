# Hyperliquid Alpha‑First Research Dossier (Perps‑First) — **Engineering Last**

> **Objective:** Identify *verifiable* alpha opportunities on Hyperliquid, validate them conservatively, define feasible algorithmic systems, and only then build a production‑grade NautilusTrader integration targeted at the validated systems.  
> **Non‑negotiable:** **“This system will handle real capital; therefore all design, testing, and validation must meet production-grade reliability and risk standards.”**

**Status (as of 2026‑04‑10):** dossier scaffold + evidence framework created; **mainnet probes + WS capture executed**, deterministic normalization to Parquet performed, and QA gates passed on an initial BTC sample window.

**Audit trail:** `Development/research/v6_hyperliquid_alpha_first/docs/HYPERLIQUID_ALPHA_FIRST_RESEARCH_LOG.md`

---

## Executive Summary

### What this delivers (when fully executed)

1) A reproducible, evidence‑backed assessment of which strategy classes plausibly work on Hyperliquid (or a conservative “Insufficient evidence to conclude”).  
2) A defensible alpha discovery and validation framework (walk‑forward + cost/latency/capacity sensitivity + forward testing).  
3) A production‑grade implementation roadmap with the **NautilusTrader Hyperliquid trading engine explicitly last**, gated on validated alpha and proven data pipelines.

### Locked decisions

- **Integration baseline:** NautilusTrader native Hyperliquid adapter for live execution; CCXT only for data/tooling/validation where it adds value (not as the live execution backbone).
- **Phase 1 product scope:** perps first (spot later).
- **Cadence:** phased — start low/medium frequency; HFT/MM only after node‑local state + ops maturity.

### Early technical constraints (confirmed)

These constraints directly shape what alpha is feasible and how systems must be designed:

- **WebSocket liveness:** server may close idle connections; heartbeat `{"method":"ping"}` → `{"channel":"pong"}`. (Confirmed; see **References**.)
- **Rate limits:** IP‑based weight limit (REST) + explicit caps for websocket connections/subscriptions/messages, plus **address‑based** action limits. (Confirmed.)
- **Funding is hourly:** Hyperliquid computes an 8h funding rate but applies payments every hour at 1/8 of the computed rate; premium sampled at 5s cadence. (Confirmed.)
- **Liquidations use mark price:** TP/SL triggers and liquidation logic use mark price; liquidation flow includes book liquidation attempts, then backstop liquidation via liquidator vault under deeper distress. (Confirmed.)
- **Order types include built‑in TWAP:** TWAP slices every 30s with stated max slippage constraint; post‑only/IOC/GTC/reduce‑only present; TP/SL and OCO semantics exist. (Confirmed.)

**Implication:** we must treat Hyperliquid as a venue with (a) strict transport/runtime limits, (b) mark‑price‑triggered risk mechanisms, (c) potentially complex order outcome edge cases (post‑only rejections, IOC behaviors, trigger/TP‑SL semantics). Alpha claims must survive realistic fees/slippage and these venue‑specific behaviors.

---

## Research Methodology

### Research charter (R0)

**Primary goal:** find alpha that survives reality (fees, slippage, latency, capacity), and can be forward‑validated before building a production engine.

**Key research questions**

1) **What market microstructure edges are plausible on Hyperliquid perps?** (maker rebates, self‑trade prevention semantics, mark‑price triggers, liquidation flow, funding regime)  
2) **What data is available at sufficient fidelity and horizon to backtest without fabrication?** (official archive vs API limits vs paid vendors)  
3) **Which strategy classes show evidence of profitability on Hyperliquid?** (via verifiable PnL/equity history endpoints or reproducible reconstruction)  
4) **What algorithmic systems are realistically buildable given rate limits, disconnects, and execution constraints?**  
5) **Which existing internal strategies can port to Hyperliquid (perps) without breaking assumptions?**

**Constraints**

- No fabricated performance claims, no assumed exchange behavior.
- Prefer official sources; if using unofficial sources, label clearly and define a validation path.
- Forward‑test gate is mandatory for any deployment that can place orders.

**Unknowns (must be validated, not assumed)**

- Historical data coverage/fields in official archive vs what is needed for each alpha hypothesis.
- The practical stability of websocket streams under our deployment conditions (latency/jitter/reconnect frequency).
- Realistic maker/taker costs per tier for our target volumes and the robustness of maker‑only tactics under congestion.

### “No‑hallucination” classification

Every statement in this dossier must be tagged as:

- **Confirmed** — explicitly stated in official docs and/or reproduced via testnet/mainnet probes with logged raw outputs.
- **Inferred** — supported by evidence but not directly asserted; includes an explicit reproduction/validation step.
- **Hypothesis** — proposed alpha mechanism; includes dataset requirements and falsification tests.

### Success criteria (alpha validity hard gate)

An alpha is **not** considered real unless it passes all:

1) Walk‑forward or strict OOS evaluation (no iterative peeking and retuning)  
2) Fee + slippage + latency sensitivity sweeps (robust within conservative bounds)  
3) Parameter stability (not “single best fit”)  
4) Capacity proxy (impact/crowding sanity checks)  
5) Forward test consistency (testnet + tiny notional mainnet) within predefined tolerance bands

---

## Hyperliquid Analysis

> For each subsection: **Finding → Evidence → Confidence → Implications**.

### Market structure & matching

**Finding:** Order book is price‑time priority; HyperCore block ordering sorts actions into categories where cancels are processed before actions that send GTC/IOC orders.  
**Evidence:** HyperCore “Order book” doc describes on‑chain order books, price‑time priority, and block action ordering categories.  
**Confidence:** High (official).  
**Implications:**  
- Cancel responsiveness is structurally important; design kill‑switches to prefer cancels/nonces over “spam cancels”.  
- Any market‑making system must model block‑level batching and ordering; micro‑timing within a block can matter.

### Instruments / products

**Finding:** Hyperliquid supports perpetuals and spot; perps are referenced by `coin` name from perp `meta`.  
**Evidence:** Info endpoint doc “Perpetuals vs Spot” naming and meta descriptions.  
**Confidence:** High.  
**Implications:**  
- Perps‑first research should standardize symbol mapping early (coin ↔ instrument id ↔ internal symbol).

### Order types & options

**Finding:** Supported order types include Market, Limit, Stop Market/Limit, Take Market/Limit, Scale, TWAP; options include Reduce‑Only, GTC, Post‑Only (ALO), IOC, and TP/SL (market or limit).  
**Evidence:** “Order types” doc; “TP/SL” doc clarifies mark‑price triggering and market TP/SL 10% slippage tolerance.  
**Confidence:** High.  
**Implications:**  
- For production systems, prefer deterministic order types with strict pre‑trade checks; avoid relying on UI‑only behaviors.  
- TP/SL triggers use **mark price**; risk engines and simulations must use mark price, not last trade.  
- TWAP exists natively — useful for low‑frequency execution algos (but must validate real fill outcomes and catch‑up behavior).

### Fees (maker/taker) & incentives

**Finding:** Fees depend on rolling 14‑day volume; maker rebates are paid continuously per trade; perps vs spot have separate schedules; spot volume counts double towards tier.  
**Evidence:** “Fees” doc.  
**Confidence:** High.  
**Implications:**  
- Market‑making hypotheses must incorporate tier progression and maker rebates.  
- Any reported backtest must include conservative fee assumptions and prove sensitivity.

### Funding mechanics

**Finding:** Funding is paid every hour; formula uses an 8h rate but pays 1/8 each hour; interest component is predetermined (0.01% per 8h); premium sampled every 5 seconds.  
**Evidence:** “Funding” doc.  
**Confidence:** High.  
**Implications:**  
- Funding‑based alphas need **hourly** settlement modeling (not 8h bars).  
- Data pipeline must capture funding history at hourly resolution and align funding times to position holding periods.

### Margin / leverage

**Finding:** Cross and isolated margin are supported; liquidations occur when account value falls below maintenance margin; maintenance margin is half initial margin at max leverage.  
**Evidence:** “Margining” doc + “Liquidations” doc.  
**Confidence:** High.  
**Implications:**  
- Risk controls must track liquidation thresholds using mark price and margin mode.  
- Forward test harness must validate margin accounting invariants and reconcile positions/available collateral.

### Margin tiers (max leverage vs notional)

**Finding:** Margin tiers follow tiered leverage formula; maintenance margin rate at tier is half of initial margin rate at max leverage; tiers depend on notional bounds; documentation lists max leverage per notional for major assets.  
**Evidence:** “Margin tiers” doc.  
**Confidence:** High.  
**Implications:**  
- Capacity/capital deployment must respect leverage tiers for large notionals; alpha that only works at high leverage may be non‑scalable.  
- Any liquidation monitoring must incorporate tier selection at the liquidation price for tiered assets.

### Liquidations & ADL

**Finding:** Liquidations use mark price; system attempts market orders to book first; if deeper distress (< 2/3 maintenance margin without successful liquidation through the book), backstop liquidation occurs via liquidator vault; partial liquidation rules exist above certain sizes; ADL is the final solvency safeguard.  
**Evidence:** “Liquidations” doc; “Auto‑deleveraging” doc.  
**Confidence:** High.  
**Implications:**  
- Any alpha relying on liquidation flow requires datasets covering liquidation events and must consider backstop/ADL tail risks.  
- Market‑making systems must include ADL risk and worst‑case position closure assumptions.

### Self‑trade prevention (STP)

**Finding:** Trades between the same address cancel the resting order (expire‑maker behavior); no fees deducted; cancel not shown in trade feed.  
**Evidence:** “Self‑trade prevention” doc.  
**Confidence:** High.  
**Implications:**  
- Market‑making bots must not assume self‑trades will fill; testing must include STP scenarios and detect silent cancels.

### API design & websocket behavior

**Finding:** WebSocket supports subscriptions (trades, l2Book, candle, user events, bbo, etc.) and snapshot‑then‑stream semantics for some user feeds; WS also supports “post” requests for info/actions; reconnects can occur without notice; heartbeats are required for idle feeds.  
**Evidence:** Websocket docs (subscriptions + post requests + timeouts/heartbeats).  
**Confidence:** High.  
**Implications:**  
- Data ingestion must be reconnect‑safe and able to dedupe snapshot payloads (`isSnapshot`).  
- Forward test harness must implement heartbeats + resubscribe logic + replayable raw capture.

### Rate limits & execution constraints

**Finding:** REST uses aggregated weight limit per minute; websocket connection/subscription/message caps exist; address‑based limits depend on traded volume and include an initial buffer; batched requests have specific weight logic.  
**Evidence:** “Rate limits and user limits” doc.  
**Confidence:** High.  
**Implications:**  
- Any system that can place orders must implement rate‑limit aware scheduling, backoff, and request budgeting.  
- “Spam cancel/modify” tactics are operationally dangerous; prefer state reconciliation and nonce invalidation patterns where applicable (validate first).

### Latency considerations

**Finding:** Official docs recommend node‑local state construction for latency sensitivity and reference an order book server example; also note nonce invalidation vs cancel spamming as a latency/rate‑limit optimization.  
**Evidence:** “Optimizing latency” doc.  
**Confidence:** High.  
**Implications:**  
- HFT/MM systems are out of scope until a node‑local pipeline exists and is proven.  
- Alpha discovery should prefer low/medium frequency edges until infrastructure maturity.

---

## Architecture Plan

### Research pipeline architecture (build first)

```text
        ┌──────────────────────┐
        │ Raw capture (JSONL)  │  ← WS (public) + REST snapshots
        └─────────┬────────────┘
                  │ normalize (deterministic parsers)
        ┌─────────▼────────────┐
        │ Normalized Parquet   │  ← trades / l2 / candles / funding / events
        └─────────┬────────────┘
                  │ QA gates (continuity, duplicates, invariants)
        ┌─────────▼────────────┐
        │ Research datasets    │  ← features, cohorts, strategy signals
        └─────────┬────────────┘
                  │ alpha tests (WF/OOS, costs, capacity, stability)
        ┌─────────▼────────────┐
        │ Forward test harness │  ← testnet + tiny mainnet (strict kill-switch)
        └──────────────────────┘
```

### Production engine architecture (build last; gated)

**Deferred until:** (a) ingestion+QA proven, (b) alpha shortlist validated, (c) forward test passes.  
When enabled, use NautilusTrader Hyperliquid adapter with strict reconciliation, kill‑switch, and invariants aligned to Hyperliquid semantics above.

### Testing & validation framework (R6/R7 — required before live capital)

**Principle:** validate against **real captured data** and **testnet/mainnet probes** — no artificial backfills.

**Unit tests (fast, deterministic)**

- Message parsing + normalization invariants (schemas, types, OHLC constraints)
- Order-state mapping tables (status → internal state) once execution layer exists
- Fee/funding calculators (timestamp alignment, hourly settlement modeling)

**Integration tests (testnet + public endpoints)**

- `/info` contract tests per request type (meta, assetCtxs, fundingHistory, candleSnapshot, userState/userFills)  
- WS subscription tests (connect, subscribe, heartbeat, reconnect) + snapshot semantics

**Replay tests (event-driven, evidence-based)**

- Re-run strategy signals and execution logic on captured WS+REST envelopes
- Reconciliation checks: trades vs derived candles vs official candles where overlapping
- Deterministic “same inputs → same outputs” gates

**Dry-run validation**

- Live data + no orders; verify signal timing, regime transitions, and state recovery
- Detect mismatches between expected fills and observed market conditions (spread/impact)

**Live canary (tiny notional)**

- Hard position limits + max loss/day + kill-switches
- Continuous reconciliation: open orders, positions, equity, funding payments
- Stop immediately on any unreconciled divergence (order/fill/position mismatch)

**Reconciliation systems (mandatory for production)**

- Periodic account snapshots (`userState`, open orders) cross-checked against internal state
- Fill ledger reconstruction + fee/funding aggregation; compare to venue-reported summaries
- Alerting on: stale WS, missed heartbeats, throttle errors, persistent divergences

---

## Implementation Roadmap

1) R0: Charter + evidence/risk registers + dossier scaffold  
2) R1: Hyperliquid technical constraints + API contract probes (testnet where needed)  
3) R2: Data sources + ingestion + QA + replayability  
4) R3: Evidence study (“what works”) using verifiable endpoints and/or reproducible trade‑stream discovery  
5) R4: Hypothesis backlog → backtests → robustness gauntlet → shortlist  
6) R5: Algo systems design for shortlisted edges  
7) R6: Strategy compatibility analysis for internal strategies  
8) R7: Forward validation harness (testnet + tiny mainnet)  
9) **LAST:** NautilusTrader production integration targeted at validated systems

---

## Strategy Research

### Current state

**Confirmed:** Hyperliquid exposes endpoints to query user state/fills/roles and vault details (see Info endpoint docs).  
**Implemented (this repo):** a reproducible evidence pipeline for (a) discovering active addresses from trade streams, (b) fetching public `/info` evidence for those addresses, and (c) clustering behaviors for hypothesis generation.  
**Executed (limited-scope, mainnet):** WS trade captures + address discovery + `/info` evidence fetch (small subset) + auto-generated wallet/vault evidence reports (see Appendix A artifacts).  
**Still pending:** scale wallet/vault analysis to longer windows (days/weeks) and confirm any profitability evidence via verifiable series (vault APR history/returns, or reconstructed equity where feasible).

### Method (to be executed)

1) Build candidate wallet/vault set via documented endpoints and reproducible discovery from trade feeds.  
2) Pull portfolio history/equity where available; reconstruct PnL where possible from fills/positions.  
3) Compute behavioral features and cluster; map clusters to strategy classes as **Hypothesis** unless directly evidenced.  
4) Produce per‑class evidence table with requirements, risks, and validation plan.

**Default stance:** if PnL cannot be verified, conclude **Insufficient evidence to conclude**.

### Implemented evidence pipeline (R3 tooling)

Scripts:

- `Development/research/v6_hyperliquid_alpha_first/hl_discover_users_from_trades.py`  
  Reads normalized `trades.parquet` and produces a ranked address list (top‑N by notional).
- `Development/research/v6_hyperliquid_alpha_first/hl_fetch_user_evidence.py`  
  Fetches public `/info` evidence per address (role, state, vault equities, fills window) and stores audit envelopes.
- `Development/research/v6_hyperliquid_alpha_first/hl_analyze_user_evidence.py`  
  Extracts features + clusters behaviors (KMeans) and generates `user_evidence_report.md`.
- `Development/research/v6_hyperliquid_alpha_first/hl_extract_vault_addresses.py`  
  Extracts vault addresses from fetched `userVaultEquities` responses (reproducible).
- `Development/research/v6_hyperliquid_alpha_first/hl_fetch_vault_details.py`  
  Fetches `vaultDetails` for discovered vaults and stores audit envelopes.
- `Development/research/v6_hyperliquid_alpha_first/hl_analyze_vault_details.py`  
  Summarizes `vaultDetails` responses into `vault_details_report.md` (evidence-only).

Outputs:

- Candidate set (`users_top.csv`) is **reproducible** from captured trades.
- All fetched evidence is stored as raw `/info` envelopes (request + response + timestamp).
- Cluster labels are **not** strategy labels; they are only inputs to hypothesis formulation.

---

## Algo Systems

> This section defines what systems are *realistically buildable* on Hyperliquid given constraints, independent of whether they are profitable. Profitability is handled in **Alpha Framework** and **Strategy Research**.

### Phase‑1 candidates (low/medium frequency)

- Execution algorithms: TWAP/VWAP‑style wrappers that use native TWAP where valid; strict rate‑limit budgeting.
- Perp momentum/regime engines using bars + mark price; minimal order types (limit/market with strict pre‑trade checks).
- Funding regime engines (hourly alignment) and funding‑risk hedging overlays.

### Phase‑2 candidates (requires node‑local state + ops maturity)

- Market making / order‑book engines; liquidation‑flow systems; sub‑second signal engines.

---

## Strategy Compatibility

Compatibility is evaluated against **Phase 1 constraints**:

- **Perps-first** (spot later)
- Conservative execution (low/medium frequency first)
- Must operate within Hyperliquid API semantics (funding cadence, mark-price triggers, rate limits)

### Current internal strategies (initial pass)

| Strategy | Current venue/instruments | Data requirements | Execution style | Hyperliquid (perps) | Required changes | Key risks / unknowns |
|---|---|---|---|---|---|---|
| `S6 AdaptiveTrend V11 HO` (`user_data/strategies/S6/.../AdaptiveTrendV11_NT.py`) | Binance USDT‑M perps, long/short, 6h bars | 6h OHLCV, (carry/funding inputs), universe selection (mcap) | Low frequency rebalance; market orders | **Modifiable** | Map symbols; replace universe/mcap source; re‑calibrate carry gate for HL funding; validate leverage tiers | HL universe smaller; funding cadence differs; open interest caps; margin tiers |
| `S1 VisionDonchian V1C` (`user_data/strategies/S1/.../VisionDonchianV1C_NT.py`) | Binance USDT‑M perps, long‑only, 1h bars | 1h OHLCV, funding history for crowding gate, BTC regime series | Medium frequency; market stops on bar close | **Modifiable** | Replace funding gate with HL hourly funding; map symbols; validate stop/market behavior vs HL execution constraints | Funding distribution differs; tick/lot constraints; market impact on HL |
| `S7 FundingCarry P1 (Cash‑and‑Carry)` (`user_data/strategies/S7/.../FundingCarryP1.py`) | Binance spot + perp pair, 1h bars, funding settlement 0/8/16 UTC | Spot+perp prices, funding, borrow/fees, pair mapping | Low frequency; hedged two‑leg | **Unsuitable (Phase 1)** | Requires **spot leg** (out of scope per perps-first); funding cadence rework (hourly) | Without spot: becomes directional; spot support later could revive |
| `S11 ns4dca CTL` (`user_data/strategies/S11/.../Newstrategy4dcaCTL_NT.py`) | Binance spot, long-only, 5m bars | 5m OHLCV, BTC 1h | Medium frequency spot DCA | **Unsuitable (Phase 1)** | Needs spot support; perps rewrite changes risk model materially | Perps DCA has liquidation risk; not comparable to spot results |

**Unknown items must be converted to concrete validation tests** before any live port:

- Verify Hyperliquid candle intervals required by S1/S6 (`1h`, `6h`) are available and consistent across REST vs WS derived candles.
- Verify funding series availability and alignment (hourly payments) for gates/carry features.
- Verify execution edge cases: post-only, market order fill behavior under low liquidity, and rejection taxonomies.

---

## Alpha Framework

### Standard alpha card (required for every idea)

- Hypothesis (mechanism)  
- Required datasets (fields + horizon)  
- Leakage controls  
- Backtest design (walk‑forward/OOS)  
- Costs & latency sensitivity  
- Capacity proxy  
- Reject conditions  
- Forward test plan (testnet + tiny mainnet)

**Template:** `Development/research/v6_hyperliquid_alpha_first/alpha_card_template.md`

### Current hypothesis backlog (draft; no performance claims)

| Alpha ID | Short name | Strategy class | Required data (minimum) | Status | Card |
|---|---|---|---|---|---|
| HL-A01 | Funding/Premium Mean Reversion | Funding / mean reversion | asset ctx + funding history + returns + L2 | Draft | `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A01_funding_premium_mean_reversion.md` |
| HL-A02 | Open Interest Shock Reversal | Liquidation/constraint-flow | high-cadence OI + trades + L2 | Draft | `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A02_open_interest_shock_reversal.md` |
| HL-A03 | Order Book Imbalance Micro‑Momentum | Order-book | L2 + trades | Draft | `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A03_order_book_imbalance_micro_momentum.md` |
| HL-A04 | Mark–Oracle Dislocation Reversion | Basis/dislocation | asset ctx + trades + L2 | Draft | `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A04_mark_oracle_dislocation_reversion.md` |
| HL-A05 | Maker Rebate + Spread Capture | Market making | L2 + trades + fees + asset ctx | Draft | `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A05_maker_rebate_spread_capture.md` |

### Robustness gauntlet (minimum)

Every alpha candidate must pass:

1) **Walk-forward / strict OOS** (no iterative re-tuning on OOS)  
2) **Cost sensitivity sweeps** (fees, slippage, latency)  
3) **Parameter stability** (edge persists across a reasonable neighborhood)  
4) **Capacity proxy** (L2 depth / impact sanity)  
5) **Forward test consistency** (testnet + tiny mainnet)

If any step fails, the alpha is rejected or re-scoped with explicit rationale.

---

## GitHub Engine Review

### Evaluation rubric (conservative)

Each repo is reviewed on:

1) **Source authority:** official vs community vs unknown  
2) **Scope:** SDK / engine / infra / UI  
3) **Safety:** key management patterns, kill-switch, position limits, rate-limit/backoff, idempotency  
4) **Reliability:** reconnect handling, reconciliation, explicit error taxonomies  
5) **Testability:** unit/integration tests; determinism; CI  
6) **Reuse value for NautilusTrader:** concepts/code we can safely port without inheriting risk

**Rule:** no third-party bot code is used for live trading without a full internal audit. Only patterns may be reused.

### Verified repos (as of 2026‑04‑10; web-verified existence only)

> “Verified” here means **the repo exists and we recorded a first-pass read of the README/metadata**. It does **not** mean production-ready.

| Repo | Category | Lang | Signals (as-of 2026‑04‑10) | Reuse for NT (alpha-first) |
|---|---|---:|---|---|
| https://github.com/hyperliquid-dex/hyperliquid-python-sdk | Official SDK | Python | Official org; also published on PyPI (`hyperliquid-python-sdk`); MIT per PyPI | **High** (canonical signing + request/response semantics) |
| https://github.com/hyperliquid-dex/hyperliquid-rust-sdk | Official SDK | Rust | Official org | Medium (reference implementation for signing/encoding) |
| https://github.com/hyperliquid-dex/node | Official infra | Docker/Rust | Official org; required for node-local state (HFT/MM later) | Medium‑High (future; informs low-latency + state reconstruction) |
| https://github.com/hyperliquid-dex/order_book_server | Official sample | Rust | Official org; order book server example | Medium (patterns; not production code) |
| https://github.com/nktkas/hyperliquid | Community SDK | TypeScript | Typed + tests claimed in README | Medium (payload examples, edge cases, multi-runtime TS) |
| https://github.com/hummingbot/hummingbot/tree/master/hummingbot/connector/derivative/hyperliquid_perpetual | Engine connector | Python | Hummingbot provides Hyperliquid perp connector docs; connector implements WS + order tracking patterns | **Medium‑High** (real-world connector edge cases + test ideas) |
| https://github.com/chainstacklabs/hyperliquid-trading-bot | Trading bot | Python | ~48★ / 21 forks; Apache‑2.0; `.env` w/ testnet private key; grid strategy; “educational” warning | Medium (risk-controls/config patterns; not execution backbone) |
| https://github.com/mooncitydev/asterdex-hl-trading-bot | Trading workstation | TypeScript (Bun) | ~62★ / 18 forks; has `tests/`; claims WS+REST fallbacks + reconciliation + restart recovery | Medium (resilience patterns; useful for reconnection/recovery design) |
| https://github.com/Novus-Tech-LLC/Hyperliquid-Market-Maker | Trading bot | Rust (+TS frontend) | Updated Nov 18, 2025; `.env` includes `PRIVATE_KEY`; indicator-driven strategy; “experimental and unaudited” disclaimer | Low‑Medium (architecture ideas; must audit heavily) |
| https://github.com/lorine93s/hyperliquid-market-macker | Market making UI/app | TypeScript | ~1★; “not affiliated”; dev-fee; browser wallet UX; not hardened | Low (ideas only) |
| https://github.com/hyperliquid-ai-trading-bot/hyperliquid-ai-trading-bot | “AI bot” | Python | ~37★; marketing-heavy positioning; requires audit | Low (ideas only; high risk) |
| https://github.com/bwroniszewski/hyperliquid-realtime-data | Data collector | Python | Updated Jul 4, 2025; collects real-time perps data (per topic listing) | Medium (data capture patterns; QA still required) |
| https://github.com/machenxi/Hyperliquid-DotNET-SDK | Community SDK | C# | Updated Oct 1, 2025; .NET SDK | Low‑Medium (reference for payloads; not reused directly) |
| https://github.com/ccxt/ccxt | Library | Multi | Our CCXT baseline (research tooling only) | Medium (data/validation; execution avoided for production) |

### Reuse policy (non-negotiable)

1) Do not run third-party bot code live without a full internal audit.  
2) Treat third-party strategies as **hypothesis inputs** only; no performance claims transfer.  
3) Prefer official SDKs for signing and request shapes; re-implement OMS semantics inside NautilusTrader (engine last).

**Actionable next step (validation):** for every repo above we intend to reuse, perform:

1) local clone + dependency audit  
2) static review (signing, nonce, order lifecycle, error handling)  
3) test execution (if present)  
4) compare request/response payloads against Hyperliquid official docs + our own probes

Until then: **“Insufficient evidence to conclude production readiness.”**

---

## Data Sources & Backtesting

### Source hierarchy (hard rule)

1) **Official Hyperliquid historical archive + official API** (baseline truth)  
2) **Tardis.dev Hyperliquid** if long‑span WS needed beyond official bounds  
3) Other sources only with explicit license + QA + “questionable until proven” label

### Official sources (confirmed, but still require QA)

- **Official API (REST + WS):** baseline truth for *semantics* and for any fields it exposes historically (e.g., `candleSnapshot`, `fundingHistory`).  
  - **Observed (probe):** `/info` `candleSnapshot` returns recent data, but a 7d lookback crawl returned an empty response for an older 1d window; treat multi-day candle history via `/info` as **limited/unknown** until proven. (See Evidence: `E-HL-CANDLESNAP-LOOKBACK-20260411-022006`.)
- **Official historical archive (S3):** provides **L2 book snapshots** and **asset contexts** (documented as monthly updated).  
  - Important operational note: the official S3 bucket is documented as **Requester Pays** and (confirmed) rejects anonymous requests; access requires authenticated AWS requests and explicit egress-cost controls. (See Evidence: `E-HL-S3-REQPAYS-AUTH-20260411-022525`.)
  - **Current blocker:** no AWS credentials/config are present in this environment; official archive ingestion is blocked until credentials are provisioned or a vendor dataset is selected.
- **Node fill data (official S3):** trade/fill history by block is documented as available in a separate S3 bucket (large; must scope carefully).

### Vendor / third-party sources (useful, but must be independently QA’d)

- **Tardis.dev Hyperliquid** (verified via vendor blog):
  - Claims coverage starting **2024‑10‑29**.
  - Channels listed: `l2Book`, `trades`, `activeAssetCtx` (perps), `activeSpotAssetCtx` (spot), `bbo`.
  - Storage format described as **gzip JSONL**, with S3-compatible access patterns.
- **QuickNode Hyperliquid L2 Book by Block** (verified via QuickNode docs):
  - Streams an **aggregated price-level L2 snapshot each block**, intended to simplify indexing (does not require local order-book state management).
  - Must validate field coverage, timestamps, and consistency against official sources before using for alpha claims.

- **Community-collected Freqtrade dataset (FrequentHippos)** (third-party; *questionable until proven*):
  - Repo: https://github.com/FrequentHippos/freqtrade_hyperliquid_download-data
  - Generated by: GitHub Actions running `freqtrade download-data --exchange hyperliquid` (CCXT-based) (see repo workflows + logs).
  - Local mirror (this environment; ignored by git): `Development/research/v6_hyperliquid_alpha_first/_data/third_party/freqtrade_hyperliquid_download-data`
  - Contents: spot + futures OHLCV in `.feather`; futures also include `funding_rate` and `mark` series encoded as OHLCV-like tables.
  - Current status: useful for hypothesis generation, but sample QC shows large gaps and placeholder segments; requires reconciliation vs official `/info` before use in any alpha claims.

### Implemented ingestion + QA tooling (this repo)

Code location (versioned R&D workspace):

- `Development/research/v6_hyperliquid_alpha_first/README.md`
- `Development/research/v6_hyperliquid_alpha_first/hl_capture_ws.py` — WS JSONL capture (heartbeat + reconnect + rotation)
- `Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py` — `/info` dumps wrapped in an audit envelope
- `Development/research/v6_hyperliquid_alpha_first/hl_normalize.py` — deterministic raw → Parquet normalization
- `Development/research/v6_hyperliquid_alpha_first/hl_qa.py` — QA gates (invariants + basic dedupe/monotonic checks)
- `Development/tests/custom_layer/test_hyperliquid_pipeline.py` — contract smoke test for normalize+QA (synthetic doc-shaped payloads)

**Dataset layout (default, user-chosen root):**

```text
<RAW_ROOT>/
  ws/<env>/*.jsonl[.gz]          # WS envelopes (one JSON per line)
  info/<env>/*.json              # Info envelopes (one JSON per file)
<NORMALIZED_ROOT>/
  trades/part-*.parquet
  l2_book/part-*.parquet
  candles/part-*.parquet
  all_mids/part-*.parquet
  funding_history/part-*.parquet
  asset_ctxs/part-*.parquet
<QA_ROOT>/
  qa_report.json
```

**Hard gate:** no alpha research is considered valid unless `hl_qa.py --strict` passes for the target instruments and time windows.

### Backtesting policy

- Two‑engine validation recommended:
  - fast research iteration (pandas)
  - event-driven replay validation (NautilusTrader BacktestEngine) once datasets exist

---

## Evidence Register

| Evidence ID | Claim | Source | Confidence | Implications | Reproduction steps |
|---|---|---|---|---|---|
| E-HL-WS-001 | WS server closes if no message in 60s; heartbeat ping/pong supported | Hyperliquid Docs: WS timeouts/heartbeats | High | Must implement heartbeats for idle feeds | Capture WS feed with no msgs >60s; validate disconnect; send ping; observe pong |
| E-HL-RL-001 | REST and WS rate limits/caps exist (connections/subscriptions/messages); address-based limits depend on traded volume | Hyperliquid Docs: rate limits | High | Need request budgeting + backoff + kill-switch | Query userRateLimit; induce throttling in testnet |
| E-HL-FUND-001 | Funding paid hourly; 8h formula; premium sampled every 5s | Hyperliquid Docs: funding | High | Align funding data hourly; avoid 8h-only modeling | Pull fundingHistory vs WS userFundings; align timestamps |
| E-HL-LIQ-001 | Liquidations use mark price; book liquidation then backstop liquidation; partial liquidation rules | Hyperliquid Docs: liquidations | High | Must compute liquidation monitoring using mark price; tail risk modeling | Reproduce liquidation formula via account snapshots + mark px |
| E-HL-WS-TRADES-001 | WS `trades` payload includes `users: [buyer, seller]` addresses | Hyperliquid Docs: WS subscriptions (WsTrade type) | High | Enables reproducible wallet discovery from trade capture | Subscribe to `trades` for a coin; verify `users` field appears; store raw JSONL |
| E-HL-INFO-USERFILLSTIME-001 | `/info` supports `userFillsByTime` (time-windowed fills) with per-response limits | Hyperliquid Docs: Info endpoint | High | Evidence study must paginate and rate-limit; avoid assuming full history in one call | Call `userFillsByTime` for short windows; validate max rows; implement sliding window |
| E-HL-INFO-VAULT-001 | `/info` supports `vaultDetails` and `userVaultEquities` | Hyperliquid Docs: Info endpoint | High | Enables vault-based evidence study without reconstructing fills | Query `userVaultEquities` for a known user; query `vaultDetails` for known vault address; store envelopes |
| E-HL-PROBE-INFO-META-20260410-091807 | Captured `/info` `meta` (mainnet) envelope | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/meta_20260410T091807408231+0000.json` | High | Canonical perps instrument list + constraints for symbol mapping/normalization | Run `hl_info_dump.py --type meta` (see research log) and diff schema vs expected |
| E-HL-PROBE-INFO-METAASSET-20260410-092353 | Captured `/info` `metaAndAssetCtxs` (mainnet) envelope | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/metaAndAssetCtxs_20260410T092353998255+0000.json` | High | Source for mark/ctx state; required for funding/mark‑price modeling | Run `hl_info_dump.py --type metaAndAssetCtxs` and validate field coverage vs docs |
| E-HL-PROBE-INFO-ALLMIDS-20260410-092644 | Captured `/info` `allMids` (mainnet) envelope | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/allMids_20260410T092644049242+0000.json` | High | Useful sanity feed for mid/mark comparisons; basic price coverage | Run `hl_info_dump.py --type allMids` and validate coin coverage |
| E-HL-PROBE-INFO-L2BOOK-20260410-092658 | Captured `/info` `l2Book` (mainnet, BTC) envelope | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/l2Book_20260410T092658874451+0000.json` | High | Confirms public L2 snapshot availability via `/info` | Run `hl_info_dump.py --type l2Book --coin BTC` and validate level ordering invariants |
| E-HL-PROBE-INFO-CANDLESNAP-20260410-092748 | Captured `/info` `candleSnapshot` (mainnet, BTC, 1m) window | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/candleSnapshot_20260410T092748201725+0000.json` | High | Baseline OHLCV truth source; can be cross‑checked vs trade aggregation | Run `hl_info_dump.py --type candleSnapshot ...` and compare derived candles where overlap exists |
| E-HL-PROBE-INFO-FUNDHIST-20260410-092846 | Captured `/info` `fundingHistory` (mainnet, BTC, 7d) window | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/fundingHistory_20260410T092846384606+0000.json` | High | Baseline funding series for carry/funding alphas | Run `hl_info_dump.py --type fundingHistory ...` and validate cadence + alignment to hour boundaries |
| E-HL-CAPTURE-WS-BTC-20260410-093040 | Captured WS JSONL (mainnet) BTC `trades` + `l2Book` (45s) | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/ws/mainnet/capture_btc_20260410_093040.jsonl` | High | Demonstrates WS capture + address discovery feasibility | Run `hl_capture_ws.py --duration-s 45` with subscriptions; verify envelope structure |
| E-HL-NORM-001 | Normalized raw → Parquet for BTC sample window | Parquet: `Development/research/v6_hyperliquid_alpha_first/_data/normalized/*/part-00000.parquet` | High | Enables reproducible backtests/replay without raw JSON parsing | Run `hl_normalize.py` against raw root; validate row counts match expectations |
| E-HL-QA-001 | QA gates passed (`ok=True`) for normalized BTC sample window | QA: `Development/research/v6_hyperliquid_alpha_first/_data/qa/qa_report.json` | High | Blocks research on malformed/deduped datasets; establishes minimum data hygiene | Run `hl_qa.py --strict`; require `ok=True` before analysis |
| E-HL-EVIDENCE-USERS-001 | Produced behavioral wallet evidence report (subset of discovered addresses) | Report: `Development/research/v6_hyperliquid_alpha_first/_data/evidence/user_evidence_report.md` | Medium | Generates candidate strategy‑class hypotheses (not profitability proof) | Re-run evidence fetch + `hl_analyze_user_evidence.py` for larger address set and validate stability |
| E-HL-EVIDENCE-VAULT-001 | Produced first vault details report (1 vault) | Report: `Development/research/v6_hyperliquid_alpha_first/_data/evidence/vault_details_report.md` | Medium | Vaults may provide verifiable, aggregate PnL evidence; requires scaling | Re-run `vaultSummaries`→`vaultDetails` across vault set; confirm fields + history horizon |
| E-DATA-TARDIS-001 | Tardis.dev claims Hyperliquid historical data coverage and lists channels + start date | Tardis blog: https://tardis.dev/blog/hyperliquid-historical-data/ | Medium | Candidate long-span dataset; must QA vs official sources before alpha claims | Acquire small sample; run cross-source candle/funding checks; reject if inconsistent |
| E-DATA-QN-001 | QuickNode documents “Hyperliquid L2 Book by Block” snapshots each block | QuickNode docs: https://marketplace.quicknode.com/add-on/hyperliquid-l2-book-by-block | Medium | Candidate per-block L2 dataset; verify timestamping and book invariants | Compare snapshots vs official `/info` l2Book and WS l2Book over overlap windows |
| E-GH-CHAINSTACK-001 | chainstacklabs/hyperliquid-trading-bot exists; README indicates `.env` private key usage and grid bot scope | GitHub repo: https://github.com/chainstacklabs/hyperliquid-trading-bot | Medium | Source of operational patterns only (not strategy evidence) | Clone + audit; never reuse execution logic without internal review |
| E-GH-MOONCITY-001 | mooncitydev/asterdex-hl-trading-bot exists; README claims reconciliation + restart recovery | GitHub repo: https://github.com/mooncitydev/asterdex-hl-trading-bot | Medium | Potential patterns for reconnect/recovery and multi-venue routing | Clone + audit; compare restart invariants to our Nautilus recovery design |
| E-HL-CANDLESNAP-LIMIT-1M-20260411-071716 | `/info` `candleSnapshot` 1m requests can be truncated to ~1421 candles (24h BTC window missing first 20m) | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/third_party_validation/freqtrade_vs_info_raw/info/mainnet/candleSnapshot_20260411T071716825330+0000.json` + reconcile outputs under `Development/research/v6_hyperliquid_alpha_first/_data/third_party_validation/freqtrade_vs_info/BTC_1m_futures_last24h/` | Medium | Candle ingestion must paginate; do not rely on single 24h pull for 1m | Run `hl_info_dump.py` for BTC 1m with a 24h window and inspect first returned `t`; repeat across coins/intervals |
| E-HL-CANDLESNAP-LOOKBACK-20260411-022006 | `/info` `candleSnapshot` appears to have limited historical lookback (older windows can return empty) | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/candleSnapshot_BTC_1m_1775268287944_1775354687944_20260411T021329893993+0000.json` (empty) + Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/candleSnapshot_20260411T022006492605+0000.json` (recent window) | Medium | Multi-day/month candle backtests require official archive/vendor or forward capture; do not assume `/info` provides long-span candles | Probe multiple lookbacks and record cutoff; validate against archive/vendor when available |
| E-HL-S3-REQPAYS-AUTH-20260411-022525 | Official Hyperliquid S3 archives are Requester Pays and deny anonymous access | Raw: `Development/research/v6_hyperliquid_alpha_first/_data/raw/s3_probes/s3_get_hyperliquid_archive_anonymous_403_20260411T022525298753+0000.json` | High | Official archive ingestion requires AWS credentials + requester-payer enabled + budget/ops controls | Attempt anonymous GET (expect 403); then authenticate and retry with `--request-payer requester` |
| E-3P-FT-HL-DATASET-20260411 | FrequentHippos repo contains community-collected Hyperliquid OHLCV/funding `.feather` datasets generated via Freqtrade/CCXT; sample QC shows gaps and placeholder history | Repo README/workflows + local mirror `Development/research/v6_hyperliquid_alpha_first/_data/third_party/freqtrade_hyperliquid_download-data` + research log 2026‑04‑11T07:00:34Z | Medium | Accelerates research, but cannot be baseline truth; must reconcile vs official sources and fence gaps | Clone repo; inspect workflows/logs; profile gaps; reconcile random windows vs official `/info` `candleSnapshot`/`fundingHistory` |


## Risk Register

| Risk ID | Category | Risk | Impact | Mitigation | Monitoring | Stop conditions |
|---|---|---|---|---|---|---|
| R-EX-001 | Exchange | API disconnects / reconnect snapshot gaps | Missed fills / stale state → financial loss | reconnect-safe capture; reconciliation loops; idempotent processing | WS uptime, lag, gap detector | Any unreconciled mismatch persists N cycles |
| R-EX-002 | Exchange | Rate-limit / address throttling | Order failures, cancel failures, bans | request budgeting, exponential backoff, nonce invalidation patterns (doc-sourced; validate in testnet) | throttle events, 429-like errors, request debt | sustained throttling beyond threshold |
| R-EXEC-001 | Execution | Post-only/IOC/trigger semantics mismatch vs local model | unexpected fills/cancels; unhedged exposure | strict pre-trade validation; simulate venue rules; conservative defaults | rejection reason taxonomy; order lifecycle audit | duplicate submission or uncontrolled position growth |
| R-MODEL-001 | Model | Overfitting / leakage | false alpha → real losses | walk-forward; stability tests; false discovery control | drift monitors; live vs backtest divergence | forward-test fails tolerance bands |
| R-OPS-001 | Ops | Key management / secret leakage | catastrophic loss | docker secrets; no keys in YAML; redaction; least privilege | secret scans; log review | any detected leakage |
| R-DATA-001 | Data | Official historical archive is Requester Pays and requires AWS auth/billing; without it long-horizon backtests are blocked | research stalls or relies on questionable data | decide data path early; set AWS budget/alerts; vendor contingency; forward capture | ingestion failures; AWS billing alerts; vendor QA failures | cannot acquire required horizon for target hypotheses |
| R-DATA-002 | Data | Third-party dataset gaps / placeholder history / unclear semantics | false alpha, incorrect risk estimates | treat as questionable; reconcile vs official; strict gap fences; document semantics mapping | gap dashboards; diff vs official samples; QA pass/fail | mismatches beyond tolerance; semantics unresolved |

---

## Open Questions

1) Do we have AWS credentials + budget approval to access Requester Pays official S3 archives (`hyperliquid-archive`, `hl-mainnet-node-data`)? If not, what vendor/capture-only path is approved?  
2) What is the exact field coverage and time horizon of the official historical archive for perps?  
3) What data is required to robustly estimate capacity/impact for each alpha hypothesis?  
4) Which endpoints provide verifiable portfolio history for wallets/vaults at scale without violating rate limits?  
5) What minimum viable forward-test harness can be run safely under strict kill-switch constraints?

---

## References

**Hyperliquid Docs (official)**

- WebSocket timeouts & heartbeats: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/timeouts-and-heartbeats  
- WebSocket subscriptions: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions  
- WebSocket post requests: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/post-requests  
- Rate limits and user limits: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits  
- Info endpoint (pagination, spot/perp naming, order statuses): https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint  
- Historical data (S3 archive): https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/historical-data  
- Optimizing latency: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/optimizing-latency  
- Fees: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees  
- Funding: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding  
- Margining: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margining  
- Margin tiers: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margin-tiers  
- Liquidations: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/liquidations  
- Auto-deleveraging: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/auto-deleveraging  
- Order types: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/order-types  
- TP/SL orders: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/take-profit-and-stop-loss-orders-tp-sl  
- Self-trade prevention: https://hyperliquid.gitbook.io/hyperliquid-docs/trading/self-trade-prevention  
- HyperCore order book semantics: https://hyperliquid.gitbook.io/hyperliquid-docs/hypercore/order-book

**Open-source repos (reference only; execution requires audit)**

- hyperliquid-dex/hyperliquid-python-sdk: https://github.com/hyperliquid-dex/hyperliquid-python-sdk  
- hyperliquid-dex/hyperliquid-rust-sdk: https://github.com/hyperliquid-dex/hyperliquid-rust-sdk  
- hyperliquid-dex/node: https://github.com/hyperliquid-dex/node  
- hyperliquid-dex/order_book_server: https://github.com/hyperliquid-dex/order_book_server  
- nktkas/hyperliquid: https://github.com/nktkas/hyperliquid  
- hummingbot/hummingbot Hyperliquid connector: https://github.com/hummingbot/hummingbot/tree/master/hummingbot/connector/derivative/hyperliquid_perpetual  
- chainstacklabs/hyperliquid-trading-bot: https://github.com/chainstacklabs/hyperliquid-trading-bot  
- mooncitydev/asterdex-hl-trading-bot: https://github.com/mooncitydev/asterdex-hl-trading-bot  
- Novus-Tech-LLC/Hyperliquid-Market-Maker: https://github.com/Novus-Tech-LLC/Hyperliquid-Market-Maker  
- bwroniszewski/hyperliquid-realtime-data: https://github.com/bwroniszewski/hyperliquid-realtime-data  
- machenxi/Hyperliquid-DotNET-SDK: https://github.com/machenxi/Hyperliquid-DotNET-SDK  
- ccxt/ccxt: https://github.com/ccxt/ccxt  
- freqtrade/freqtrade: https://github.com/freqtrade/freqtrade

**Data vendors / third-party**

- Tardis.dev Hyperliquid historical data announcement: https://tardis.dev/blog/hyperliquid-historical-data/  
- QuickNode Hyperliquid L2 Book by Block dataset: https://marketplace.quicknode.com/add-on/hyperliquid-l2-book-by-block
- FrequentHippos Freqtrade Hyperliquid download-data repo: https://github.com/FrequentHippos/freqtrade_hyperliquid_download-data

---

## Appendices

### Appendix A — Artifacts (generated so far)

- Wallet evidence report: `Development/research/v6_hyperliquid_alpha_first/_data/evidence/user_evidence_report.md`
- Vault evidence report: `Development/research/v6_hyperliquid_alpha_first/_data/evidence/vault_details_report.md`
- Dataset QA report: `Development/research/v6_hyperliquid_alpha_first/_data/qa/qa_report.json`
- Alpha cards (draft):
  - `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A01_funding_premium_mean_reversion.md`
  - `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A02_open_interest_shock_reversal.md`
  - `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A03_order_book_imbalance_micro_momentum.md`
  - `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A04_mark_oracle_dislocation_reversion.md`
  - `Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A05_maker_rebate_spread_capture.md`

### Appendix B — Downloads paper review (selected, evidence-only)

**Status:** first-pass extraction completed for a prioritized subset.  
**Method (executed):** titles/abstracts extracted with `pdftotext` from `/home/neelesh/Downloads/*.pdf` (see per-paper `text/*.txt` artifacts). All performance claims are treated as **author‑reported** until independently reproduced.

**Status update:** extracted first pages + wrote evidence-backed review notes under `Development/research/v6_hyperliquid_alpha_first/_data/papers/`.

| Paper ID | Local file | Extract | Review artifact | Primary relevance |
|---|---|---|---|---|
| P-EXEC-001 | `/home/neelesh/Downloads/ssrn-3380177.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-001.md` | Transient-impact VWAP execution theory (execution cost modeling) |
| P-EXEC-002 | `/home/neelesh/Downloads/ssrn-5150912.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-002.md` | Direct objective optimization for VWAP execution (ML scheduling ideas) |
| P-EXEC-003 | `/home/neelesh/Downloads/ssrn-5161201.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-003.md` | Dynamic neural VWAP (closed-loop execution ideas; high overfit risk) |
| P-EXEC-004 | `/home/neelesh/Downloads/ssrn-5178290.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-004.md` | Multi-asset VWAP execution (parameter sharing / signatures) |
| P-EXEC-005 | `/home/neelesh/Downloads/ssrn-6091906.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-005.md` | VWAP system synthesis (checklist; secondary source) |
| P-MM-001 | `/home/neelesh/Downloads/ssrn-2664567.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-MM-001.md` | Regime-switching limit+market control near no-arb bounds |
| P-RISK-001 | `/home/neelesh/Downloads/ssrn-6328819.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-RISK-001.md` | Risk-constraint induced flow/manipulation (liquidation/constraint hypotheses) |
| P-EXEC-006 | `/home/neelesh/Downloads/ssrn-6371598.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-006.md` | Execution with environment factor (OBI/flow features) |
| P-IND-001 | `/home/neelesh/Downloads/ssrn-6088906.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-IND-001.md` | Feature idea generator (OBI/VWAP/funding) — not evidence |
| P-CAUTION-001 | `/home/neelesh/Downloads/ssrn-4631351.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-CAUTION-001.md` | Caution: backtest claims are not evidence |
| P-BOOK-001 | `/home/neelesh/Downloads/Generative AI for Trading and Asset Management -- Hamlet Jesse Medina Ruiz & Ernest Chan -- 2025 -- John Wiley & Sons, Incorporated -- 9781394266999 -- d2531b4a71af4dd53960909b0eba419a -- Anna’s Archive.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-BOOK-001.md` | Research tooling patterns only |
| P-BOOK-002 | `/home/neelesh/Downloads/Hands-On AI Trading with Python, QuantConnect, and AWS -- Jiri Pik & Ernest P_ Chan & Jared Broad & Philip Sun & Vivek -- 2023 -- Wiley & Sons, -- 9781394267668 -- 981f2bd7d4a6d546e06413412da53551 -- Anna’s Archive.pdf` | `pdftotext -f 1 -l 3` | `Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-BOOK-002.md` | Bias/leakage + margin modeling checklists |

### Appendix C — Prioritized execution plan (alpha-first, engine last)

1) **Research tasks:** charter + evidence/risk registers + Hyperliquid mechanics/API constraints audit  
2) **Data tasks:** official/vendored data acquisition + ingestion + QA + replayability  
3) **Strategy intelligence:** verifiable “what works” study (wallets/vaults/trade behavior) + open-source engine survey  
4) **Alpha discovery:** hypothesis backlog → backtests → robustness gauntlet → shortlist  
5) **Algo systems design:** translate shortlist into buildable systems + infra requirements  
6) **Compatibility:** map existing internal strategies to Hyperliquid constraints; pick port candidates  
7) **Forward validation:** testnet + tiny-notional live harness; reconcile outcomes vs backtests  
8) **Engineering (LAST):** build/port NautilusTrader Hyperliquid production integration targeting the validated systems  
9) **Deployment stages:** canary ladder → limited production → scale-up gates
