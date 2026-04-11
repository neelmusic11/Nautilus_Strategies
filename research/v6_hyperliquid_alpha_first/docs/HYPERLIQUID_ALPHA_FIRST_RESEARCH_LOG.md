# Hyperliquid Alpha‑First — Research Log (Audit Trail)

> **Non‑negotiable:** **This system will handle real capital; therefore all design, testing, and validation must meet production‑grade reliability and risk standards.**

This file is an **append‑only** operational log of what we did, when we did it, and what evidence was produced.

## Log conventions

- **Every step** must record:
  - timestamp (UTC)
  - phase tag (R0…R7)
  - exact commands (or script entrypoints)
  - artifacts written (paths)
  - validation result (pass/fail + where to see the output)
  - new/updated evidence IDs (if applicable)
- **No hallucination:** if a command was not run, do not record it as done.

## Entries

### 2026‑04‑10T00:00:00Z — R0/R1/R2 scaffold + tooling (local, no live probes yet)

- Action: created/expanded the dossier + built ingestion/QA + evidence study scripts.
- Artifacts:
  - Dossier: `nt_core_integration_work/ops/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`
  - Research log (this file): `nt_core_integration_work/ops/docs/HYPERLIQUID_ALPHA_FIRST_RESEARCH_LOG.md`
  - Ingestion + QA tooling: `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/README.md`
  - Contract test: `nt_core_integration_work/Development/tests/custom_layer/test_hyperliquid_pipeline.py`
- Validation:
  - Ran: `cd nt_core_integration_work && python3 -m pytest -q Development/tests/custom_layer/test_hyperliquid_pipeline.py`
  - Result: PASS (1 test)
- Evidence register impact:
  - No new live evidence collected; evidence IDs in dossier are currently doc‑sourced and require probe confirmation.

### 2026‑04‑10T09:18:07Z — R1 probe: `/info` meta (mainnet)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --type meta`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/meta_20260410T091807408231+0000.json`
- Notes:
  - First live network probe required escalated network access (DNS blocked in sandbox).
  - Next: capture `assetCtxs`, `allMids`, and a sample `l2Book` + `candleSnapshot` window for BTC/ETH; then normalize + QA.

### 2026‑04‑10T09:22:56Z — R1 tooling fix: `/info` asset contexts request type

- Issue encountered:
  - `hl_info_dump.py --type assetCtxs` returned `422 Unprocessable Entity`.
- Evidence:
  - Official docs show perpetual asset contexts are fetched via `/info` request type **`metaAndAssetCtxs`** (not `assetCtxs`).
- Change:
  - Updated `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py` to add `metaAndAssetCtxs` (and keep `assetCtxs` as an alias to it).
- Next:
  - Re-run the probe with `--type metaAndAssetCtxs` and log the raw envelope path.

### 2026‑04‑10T09:23:53Z — R1 probe: `/info` metaAndAssetCtxs (mainnet)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --type metaAndAssetCtxs`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/metaAndAssetCtxs_20260410T092353998255+0000.json`
- Notes:
  - This response includes mark price/current funding/OI context data (per docs). We have not normalized it yet; currently stored raw for auditability.

### 2026‑04‑10T09:26:44Z — R1 probe: `/info` allMids (mainnet)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --type allMids`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/allMids_20260410T092644049242+0000.json`

### 2026‑04‑10T09:26:58Z — R1 probe: `/info` l2Book (mainnet, BTC)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --type l2Book --coin BTC`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/l2Book_20260410T092658874451+0000.json`

### 2026‑04‑10T09:27:48Z — R1 probe: `/info` candleSnapshot (mainnet, BTC, 1m)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --type candleSnapshot --coin BTC --interval 1m --start-ms 1775812329143 --end-ms 1775813229143`
- Window (UTC):
  - start: 2026‑04‑10T09:12:09Z
  - end: 2026‑04‑10T09:27:09Z
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/candleSnapshot_20260410T092748201725+0000.json`

### 2026‑04‑10T09:28:46Z — R1 probe: `/info` fundingHistory (mainnet, BTC)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --type fundingHistory --coin BTC --start-ms 1775208480217 --end-ms 1775813280217`
- Window (UTC):
  - start: 2026‑04‑03T09:28:00Z
  - end: 2026‑04‑10T09:28:00Z
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/fundingHistory_20260410T092846384606+0000.json`

### 2026‑04‑10T09:29:31Z — R2 tooling enhancement: bounded WS capture

- Change:
  - Added `--duration-s` to `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_capture_ws.py` to make captures reproducible without relying on shell `timeout`.
- Rationale:
  - Enables safe, auditable “capture for N seconds” runs (useful for probes + CI-like checks).

### 2026‑04‑10T09:31:25Z — R2 capture: WS (mainnet) BTC `trades` + `l2Book`

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_capture_ws.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --tag btc --subscription '{"type":"trades","coin":"BTC"}' --subscription '{"type":"l2Book","coin":"BTC"}' --rotate-minutes 0 --duration-s 45`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/ws/mainnet/capture_btc_20260410_093040.jsonl`

### 2026‑04‑10T09:31:54Z — R2 normalize: raw → Parquet

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_normalize.py --raw nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized --chunk-rows 50000`
- Result: SUCCESS
- Artifacts:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized/trades/part-00000.parquet` (209 rows)
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized/l2_book/part-00000.parquet` (83 rows)
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized/candles/part-00000.parquet` (16 rows)
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized/all_mids/part-00000.parquet` (537 rows)

### 2026‑04‑10T09:32:02Z — R2 QA gate: normalized datasets

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_qa.py --normalized nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/qa --strict`
- Result: PASS (`ok=True`)
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/qa/qa_report.json`
- Implication:
  - Data QA gate satisfied for this BTC sample window; we can proceed to evidence study steps (R3) on the same capture, scaling up cautiously.

### 2026‑04‑10T09:34:58Z — R3 tooling fix: perps account summary request type

- Issue encountered:
  - `hl_fetch_user_evidence.py` requests using `type=userState` returned `422 Unprocessable Entity`.
- Evidence:
  - Official docs specify perps account summary via `/info` request type **`clearinghouseState`**.
- Changes:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py`: added `clearinghouseState` and mapped legacy `userState` alias → `clearinghouseState`.
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_fetch_user_evidence.py`: map `userState|clearinghouseState` → request `clearinghouseState` and store envelopes under `clearinghouseState_*`.
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_analyze_user_evidence.py`: tolerate both nested and direct clearinghouse response shapes.
- Next:
  - Re-fetch evidence for a small user subset including `clearinghouseState`, then run `hl_analyze_user_evidence.py` to generate the first evidence-only report.

### 2026‑04‑10T09:32:27Z — R3 evidence: discover active addresses from trades

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_discover_users_from_trades.py --trades nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized/trades --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/users_top.csv --top-n 50 --min-trades 1`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/users_top.csv`

### 2026‑04‑10T09:33:29Z — R3 evidence: initial `/info` fetch for discovered users (partial)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_fetch_user_evidence.py --env mainnet --addresses nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/users_top.csv --out-raw nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --types userRole userState userVaultEquities userFillsByTime --start-ms 1775812329143 --max-users 10`
- Result: PARTIAL
- Artifacts:
  - Evidence dirs created under `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/evidence/0x*/`
- Notes:
  - `userState` requests failed with 422; other types succeeded (userRole/userVaultEquities/userFillsByTime). This is resolved by the `clearinghouseState` fix above.

### 2026‑04‑10T09:35:22Z — R3 evidence: re-fetch with `clearinghouseState` (subset)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_fetch_user_evidence.py --env mainnet --addresses nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/users_top.csv --out-raw nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --types userRole clearinghouseState userVaultEquities userFillsByTime --start-ms 1775812329143 --max-users 5`
- Result: SUCCESS (no 422s observed in this run)
- Artifact:
  - New envelopes under each address dir, filenames `clearinghouseState_*.json`

### 2026‑04‑10T09:35:51Z — R3 tooling fix: remove `tabulate` dependency from evidence report

- Issue:
  - `hl_analyze_user_evidence.py` failed because pandas `to_markdown()` required optional dependency `tabulate` (not installed).
- Change:
  - Implemented a minimal internal Markdown table renderer (`_md_table`) in `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_analyze_user_evidence.py`.

### 2026‑04‑10T09:35:59Z — R3 evidence: generate first user evidence report (auto)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_analyze_user_evidence.py --evidence-root nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/evidence --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence --k 3`
- Result: SUCCESS
- Artifacts:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/user_features.csv`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/user_evidence_report.md`
- Interpretation constraint:
  - This report is **behavioral evidence only**; strategy-class mapping remains **Hypothesis** until validated.

### 2026‑04‑10T09:36:54Z — R3 evidence: vault addresses from user deposits (none found)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_extract_vault_addresses.py --evidence-root nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/evidence --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/vaults.csv`
- Result: SUCCESS (0 vaults)
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/vaults.csv`
- Next:
  - Use `vaultSummaries` to discover vaults directly.

### 2026‑04‑10T09:39:00Z — R3 probe: `/info` vaultSummaries (mainnet)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --type vaultSummaries`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/vaultSummaries_20260410T093900920306+0000.json`

### 2026‑04‑10T09:39:23Z — R3 tooling enhancement: extract vaults from `vaultSummaries`

- Change:
  - Extended `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_extract_vault_addresses.py` to support `--vault-summaries <envelope.json>` input.

### 2026‑04‑10T09:39:33Z — R3 evidence: vault address list (from vaultSummaries)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_extract_vault_addresses.py --vault-summaries nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/vaultSummaries_20260410T093900920306+0000.json --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/vaults_from_summaries.csv`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/vaults_from_summaries.csv` (1 vault)

### 2026‑04‑10T09:40:20Z — R3 evidence: fetch `vaultDetails` (mainnet)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_fetch_vault_details.py --env mainnet --vaults nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/vaults_from_summaries.csv --out-raw nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw`
- Result: SUCCESS
- Artifact:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/evidence_vaults/0xd0d3315ebed2e50056dbdc8d7793cea2b40da822/vaultDetails_20260410T094020247985+0000.json`

### 2026‑04‑10T09:40:45Z — R3 tooling fix: remove `tabulate` dependency from vault report

- Issue:
  - `hl_analyze_vault_details.py` failed because pandas `to_markdown()` required optional dependency `tabulate` (not installed).
- Change:
  - Implemented minimal internal Markdown table renderer (`_md_table`) in `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_analyze_vault_details.py`.

### 2026‑04‑10T09:40:53Z — R3 evidence: generate first vault details report (auto)

- Command:
  - `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_analyze_vault_details.py --vault-evidence-root nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/evidence_vaults --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence`
- Result: SUCCESS
- Artifacts:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/vault_details_summary.csv`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/vault_details_report.md`

### 2026‑04‑10T09:49:39Z — R0 dossier alignment: headings + evidence/risk register updates

- Action:
  - Updated dossier section headers to match the required “output contract” names exactly.
  - Updated dossier status to reflect completed mainnet probes + WS capture + normalization + QA pass.
  - Expanded dossier Evidence Register with new evidence IDs referencing raw/parquet/QA/report artifacts.
  - Corrected dossier Risk Register language to avoid claiming “validated” for nonce invalidation without a testnet probe.
  - Marked GitHub repo list + Downloads paper review as **verification pending** (no unsupported “already reviewed” claims).
- Artifact:
  - `nt_core_integration_work/ops/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`
- Validation:
  - N/A (documentation update only; evidence is in the linked artifacts already collected).

### 2026‑04‑10T09:54:31Z — R2 tooling: normalize + QA extended (fundingHistory + metaAndAssetCtxs)

- Changes:
  - Extended normalization to include:
    - `/info` `l2Book` → `l2_book` parquet (same schema as WS; ignores per-level `n` count for now)
    - `/info` `fundingHistory` → `funding_history` parquet
    - `/info` `metaAndAssetCtxs` → `asset_ctxs` parquet (universe-aligned)
  - Extended QA gates to include `funding_history` + `asset_ctxs` presence + invariants.
  - Extended contract test to cover the new tables.
  - Updated dossier dataset layout to include new parquet tables.
- Code artifacts updated:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_schema.py`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_normalize.py`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_qa.py`
  - `nt_core_integration_work/Development/tests/custom_layer/test_hyperliquid_pipeline.py`
  - `nt_core_integration_work/ops/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`
- Validation:
  - Ran: `cd nt_core_integration_work && python3 -m pytest -q Development/tests/custom_layer/test_hyperliquid_pipeline.py`
  - Result: PASS (1 test)
- Validation on existing live raw captures (mainnet sample):
  - Ran: `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_normalize.py --raw nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v2 --chunk-rows 50000`
  - Ran: `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_qa.py --normalized nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v2 --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/qa_v2 --strict`
  - Result: PASS (`ok=True`)
  - Artifacts:
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v2/funding_history/part-00000.parquet`
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v2/asset_ctxs/part-00000.parquet`
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/qa_v2/qa_report.json`

### 2026‑04‑10T10:01:15Z — R2/R3 scale-up: WS capture (BTC+ETH) → normalize+QA → wallet evidence refresh

- R2 capture (mainnet WS):
  - Attempt (sandboxed) failed with DNS error (expected; sandbox blocks network).
  - Successful command (escalated network):  
    `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_capture_ws.py --env mainnet --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --tag btcext --subscription '{"type":"trades","coin":"BTC"}' --subscription '{"type":"trades","coin":"ETH"}' --subscription '{"type":"l2Book","coin":"BTC"}' --rotate-minutes 0 --duration-s 120 --ping-interval-s 30`
  - Artifact:
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/ws/mainnet/capture_btcext_20260410_095653.jsonl`
- R2 normalize + QA gate (includes funding_history + asset_ctxs):
  - Ran:  
    `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_normalize.py --raw nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v3 --chunk-rows 200000`  
    `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_qa.py --normalized nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v3 --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/qa_v3 --strict`
  - Result: PASS (`ok=True`)
  - Artifacts:
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v3/trades/part-00000.parquet` (701 rows)
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v3/l2_book/part-00000.parquet` (307 rows)
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v3/funding_history/part-00000.parquet` (168 rows)
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v3/asset_ctxs/part-00000.parquet` (229 rows)
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/qa_v3/qa_report.json`
- R3 evidence refresh (wallet discovery + `/info` fetch + behavior clustering):
  - Ran:  
    `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_discover_users_from_trades.py --trades nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/normalized_v3/trades --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/users_top_v3.csv --top-n 100 --min-trades 1`
  - Artifact:
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/users_top_v3.csv`
  - Ran (escalated network, 5-user subset):  
    `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_fetch_user_evidence.py --env mainnet --addresses nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/users_top_v3.csv --out-raw nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw --types userRole clearinghouseState userVaultEquities userFillsByTime --start-ms 1775208480217 --max-users 5 --sleep-ms 75`
  - Tooling fix:
    - Updated `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_analyze_user_evidence.py` to read `clearinghouseState` (official) and fall back to legacy `userState`.
  - Ran:
    `python3 nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/hl_analyze_user_evidence.py --evidence-root nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/evidence --out nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/v3_20260410_btcext --k 4`
  - Artifacts:
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/v3_20260410_btcext/user_features.csv`
    - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/evidence/v3_20260410_btcext/user_evidence_report.md`

### 2026‑04‑10T10:07:55Z — R0/R11 paper intake: pdftotext extracts + first-pass reviews

- Purpose:
  - Convert a prioritized subset of PDFs in `/home/neelesh/Downloads/` into text extracts and evidence-backed review notes usable by the dossier (no performance claims accepted without reproduction).
- Commands:
  - Create output dirs:  
    `mkdir -p nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews`
  - Extract first pages with `pdftotext` (1–3 pages each) to evidence files under `.../_data/papers/text/`:
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-3380177.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-EXEC-001.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-5150912.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-EXEC-002.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-5161201.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-EXEC-003.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-5178290.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-EXEC-004.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-6091906.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-EXEC-005.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-2664567.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-MM-001.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-6328819.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-RISK-001.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-6371598.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-EXEC-006.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-6088906.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-IND-001.txt`
    - `pdftotext -f 1 -l 3 /home/neelesh/Downloads/ssrn-4631351.pdf nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-CAUTION-001.txt`
    - `pdftotext -f 1 -l 3 "/home/neelesh/Downloads/Generative AI for Trading and Asset Management -- Hamlet Jesse Medina Ruiz & Ernest Chan -- 2025 -- John Wiley & Sons, Incorporated -- 9781394266999 -- d2531b4a71af4dd53960909b0eba419a -- Anna’s Archive.pdf" nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-BOOK-001.txt`
    - `pdftotext -f 1 -l 3 "/home/neelesh/Downloads/Hands-On AI Trading with Python, QuantConnect, and AWS -- Jiri Pik & Ernest P_ Chan & Jared Broad & Philip Sun & Vivek -- 2023 -- Wiley & Sons, -- 9781394267668 -- 981f2bd7d4a6d546e06413412da53551 -- Anna’s Archive.pdf" nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/text/P-BOOK-002.txt`
- Review artifacts written (first-pass, evidence-only):
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-001.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-002.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-003.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-004.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-005.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-MM-001.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-RISK-001.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-EXEC-006.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-IND-001.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-CAUTION-001.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-BOOK-001.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/_data/papers/reviews/P-BOOK-002.md`
- Dossier update:
  - Updated Appendix B with extracted+reviewed paper list: `nt_core_integration_work/ops/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`
- Validation:
  - N/A (document + extraction artifacts; no model/backtest claims made).

### 2026‑04‑10T10:13:43Z — R16/R17 web survey: GitHub engines + data sources (evidence-only)

- Purpose:
  - Identify and conservatively triage open-source Hyperliquid SDKs/bots/connectors and defensible data sources for backtesting/validation.
- Evidence collection method:
  - Web search + repo page reads (README/license/metadata where visible) + official docs for historical data.
  - No code was cloned/executed from third-party repos in this step.
- Key sources reviewed (URLs):
  - Official docs:
    - Hyperliquid historical data: https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/historical-data
  - Official org / SDKs:
    - hyperliquid-dex GitHub org: https://github.com/hyperliquid-dex
    - hyperliquid-python-sdk (also PyPI): https://github.com/hyperliquid-dex/hyperliquid-python-sdk
  - Community SDKs / connectors:
    - nktkas/hyperliquid (TypeScript SDK): https://github.com/nktkas/hyperliquid
    - Hummingbot connector path: https://github.com/hummingbot/hummingbot/tree/master/hummingbot/connector/derivative/hyperliquid_perpetual
  - Example bots / workstations (patterns only):
    - chainstacklabs/hyperliquid-trading-bot: https://github.com/chainstacklabs/hyperliquid-trading-bot
    - mooncitydev/asterdex-hl-trading-bot: https://github.com/mooncitydev/asterdex-hl-trading-bot
    - Novus-Tech-LLC/Hyperliquid-Market-Maker: https://github.com/Novus-Tech-LLC/Hyperliquid-Market-Maker
  - Data vendors / third-party:
    - Tardis.dev Hyperliquid data announcement: https://tardis.dev/blog/hyperliquid-historical-data/
    - QuickNode “Hyperliquid L2 Book by Block”: https://marketplace.quicknode.com/add-on/hyperliquid-l2-book-by-block
- Dossier updates:
  - Updated `nt_core_integration_work/ops/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`:
    - `GitHub Engine Review` → replaced “candidate lists” with “verified existence (as-of)” triage + reuse policy.
    - `Data Sources & Backtesting` → added vendor/third-party options and validation warnings.
    - `Evidence Register` → added E-DATA-* and E-GH-* entries for traceability.
- Validation:
  - N/A (research triage only; no backtests/claims made).

### 2026‑04‑10T10:18:22Z — R4 alpha backlog: draft alpha cards (hypotheses only)

- Purpose:
  - Convert initial strategy ideas into falsifiable, dataset-specified alpha hypotheses with conservative validation requirements (no performance claims).
- Artifacts created:
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A01_funding_premium_mean_reversion.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A02_open_interest_shock_reversal.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A03_order_book_imbalance_micro_momentum.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A04_mark_oracle_dislocation_reversion.md`
  - `nt_core_integration_work/Development/research/v6_hyperliquid_alpha_first/alpha_cards/HL-A05_maker_rebate_spread_capture.md`
- Dossier updates:
  - Added alpha backlog table + Appendix A alpha card links: `nt_core_integration_work/ops/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`
- Validation:
  - N/A (hypothesis documentation only; next step is dataset acquisition + walk-forward backtests per card).

### 2026‑04‑11T01:41:59Z — R0 ops change: canonicalize locations under Nautilus_Trader `Development/`

- Purpose:
  - Per user directive, the **canonical** workspace for this effort is now:
    - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/Development/`
  - All future artifacts (docs, datasets, logs, research scripts, tests) are expected to live under that `Development/` tree.
- Actions (migration):
  - Moved:
    - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/ops/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`
    - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/ops/docs/HYPERLIQUID_ALPHA_FIRST_RESEARCH_LOG.md`
  - To:
    - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/Development/research/v6_hyperliquid_alpha_first/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`
    - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/Development/research/v6_hyperliquid_alpha_first/docs/HYPERLIQUID_ALPHA_FIRST_RESEARCH_LOG.md`
  - Copied contract test into canonical repo tree:
    - `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/Development/tests/custom_layer/test_hyperliquid_pipeline.py`
- Path mapping for older entries:
  - Historical artifact paths in this log may use the prefix `nt_core_integration_work/Development/…`; interpret those as the canonical repo-relative `Development/…`.
  - Historical artifact paths in this log may use the prefix `nt_core_integration_work/ops/docs/…`; interpret those as the canonical repo-relative `Development/research/v6_hyperliquid_alpha_first/docs/…`.
- Validation:
  - Verified migrated files exist via `ls` in the target locations.


### 2026‑04‑11T02:04:16Z — R2 tooling: added `/info` crawler for candles + funding

- Purpose:
  - Enable reproducible, chunked historical pulls from official `/info` endpoints (no fabricated backfills), with audit envelopes written to raw storage.
  - Reduce the manual loop burden for candle/funding history acquisition prior to alpha validation.
- Artifact:
  - Added: `Development/research/v6_hyperliquid_alpha_first/hl_info_crawl.py`
- Validation:
  - Ran: `cd /home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration && PYTHONDONTWRITEBYTECODE=1 python3 -m py_compile Development/research/v6_hyperliquid_alpha_first/hl_info_crawl.py`
  - Result: PASS


### 2026‑04‑11T02:25:29Z — R2 data reality check: `/info` candle history limits + official S3 archive requires AWS auth

- Actions:
  - Attempted candle history crawl via official `/info` `candleSnapshot` (BTC, 1m, 7d lookback; 1d windows):
    - Ran: `python3 Development/research/v6_hyperliquid_alpha_first/hl_info_crawl.py --env mainnet --out Development/research/v6_hyperliquid_alpha_first/_data/raw --type candleSnapshot --coin BTC --interval 1m --start-ms 1775268287944 --end-ms 1775873087944 --window-ms 86400000`
    - Result: **empty response** on first window (n=0)
    - Artifact: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/candleSnapshot_BTC_1m_1775268287944_1775354687944_20260411T021329893993+0000.json`
  - Confirmed `candleSnapshot` does return data for recent windows:
    - Ran: `python3 Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out Development/research/v6_hyperliquid_alpha_first/_data/raw --type candleSnapshot --coin BTC --interval 1m --start-ms 1775829887944 --end-ms 1775873087944`
    - Result: SUCCESS (721 candles)
    - Artifact: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/candleSnapshot_20260411T022006492605+0000.json`
  - Tested official Hyperliquid historical archive bucket access (Requester Pays):
    - Ran (anonymous HTTP GET with `x-amz-request-payer: requester`): `https://hyperliquid-archive.s3.amazonaws.com/market_data/20230916/9/l2Book/SOL.lz4`
    - Result: **HTTP 403 AccessDenied** — “Anonymous users cannot invoke requests against Requester Pays buckets. Please authenticate.”
    - Artifact (raw evidence): `Development/research/v6_hyperliquid_alpha_first/_data/raw/s3_probes/s3_get_hyperliquid_archive_anonymous_403_20260411T022525298753+0000.json`

- Implications:
  - **API-only candleSnapshot is insufficient** for multi-day/month historical backtests; retention/horizon appears limited (exact cutoff still unknown).
  - **Official S3 archive ingestion is currently blocked** because the environment has no AWS credentials/config (`~/.aws` absent; no `AWS_*` env vars). To proceed with official archive we must authenticate and accept requester-pays egress billing.

- Next validation steps (decision required):
  1) **Official archive path (preferred):** install `awscli` or `boto3`, configure AWS credentials + region, then download `hyperliquid-archive` and `hl-mainnet-node-data` with requester-payer enabled.
  2) **Vendor path:** acquire a paid dataset (e.g., Tardis.dev) and run cross-source QA vs overlapping `/info` snapshots + our own WS captures.
  3) **Capture-only path:** restrict alpha claims to windows we can capture ourselves going forward; increase WS capture duration/coverage.


### 2026‑04‑11T02:32:30Z — R0/R2 dossier update: document data-access constraints (S3 auth) + `/info` lookback limits

- Purpose:
  - Keep the dossier internally consistent with newly collected evidence regarding data availability and acquisition blockers.
- Artifact updated:
  - `Development/research/v6_hyperliquid_alpha_first/docs/HYPERLIQUID_ALPHA_FIRST_DOSSIER.md`
- Changes (high level):
  - `Data Sources & Backtesting`:
    - Added observed `/info` `candleSnapshot` lookback limitation note.
    - Marked official S3 archive access as requiring authenticated AWS (Requester Pays) + noted current missing credentials as a blocker.
  - `Evidence Register`:
    - Added: `E-HL-CANDLESNAP-LOOKBACK-20260411-022006`
    - Added: `E-HL-S3-REQPAYS-AUTH-20260411-022525`
  - `Risk Register`:
    - Added: `R-DATA-001` (Requester Pays + auth/billing requirement can block research)
  - `Open Questions`:
    - Added explicit decision question on AWS credentials/budget vs vendor/capture-only path.
- Validation:
  - N/A (documentation update; evidence artifacts referenced are already stored under `_data/raw/`).


### 2026‑04‑11T04:09:36Z — R2 QA hardening: add candle duplicate + monotonic checks

- Purpose:
  - Prevent accidental double-counting and time-order errors in candle datasets, especially when overlapping `/info` `candleSnapshot` probe windows exist.
- Artifact updated:
  - `Development/research/v6_hyperliquid_alpha_first/hl_qa.py`
- Change summary:
  - Added `candles.duplicate_keys` gate using key `(coin, interval, t_open_ms)`.
  - Added `candles.monotonic_by_coin_interval` gate to detect time regressions per `(coin, interval)` series.
- Validation:
  - Ran: `python3 -m py_compile Development/research/v6_hyperliquid_alpha_first/hl_qa.py`
  - Result: PASS


### 2026‑04‑11T04:20:07Z — R2 dataset packaging: clean candles-only set + strict QA on table subsets

- Purpose:
  - Create a **non-overlapping** normalized dataset for immediate alpha research (candles-based), while keeping QA strict.
  - Allow strict QA on **partial** datasets (e.g., candles-only) without forcing unrelated tables to exist.
- Actions:
  - Created raw subset (single-envelope raw set):
    - `Development/research/v6_hyperliquid_alpha_first/_data/raw_sets/20260411_recent_24h/info/mainnet/candleSnapshot_20260411T023337848899+0000.json`
  - Normalized the subset:
    - Ran: `python3 Development/research/v6_hyperliquid_alpha_first/hl_normalize.py --raw Development/research/v6_hyperliquid_alpha_first/_data/raw_sets/20260411_recent_24h --out Development/research/v6_hyperliquid_alpha_first/_data/normalized_sets/20260411_recent_24h`
    - Result: wrote 1441 candle rows
    - Artifact: `Development/research/v6_hyperliquid_alpha_first/_data/normalized_sets/20260411_recent_24h/candles/part-00000.parquet`
  - Extended QA runner to support table subsets:
    - Updated: `Development/research/v6_hyperliquid_alpha_first/hl_qa.py` (added `--tables`)
    - Fixed a transient syntax error in `def main(...)` introduced during edit; validated with `py_compile`.
  - Ran strict QA on candles only:
    - Ran: `python3 Development/research/v6_hyperliquid_alpha_first/hl_qa.py --normalized Development/research/v6_hyperliquid_alpha_first/_data/normalized_sets/20260411_recent_24h --out Development/research/v6_hyperliquid_alpha_first/_data/qa_sets/20260411_recent_24h_candles_only --tables candles --strict`
    - Result: PASS (`ok=True`)
    - Artifact: `Development/research/v6_hyperliquid_alpha_first/_data/qa_sets/20260411_recent_24h_candles_only/qa_report.json`


### 2026‑04‑11T04:27:41Z — R2 dataset packaging: clean BTC candles+funding 24h set (strict QA pass)

- Purpose:
  - Produce a minimal **QA-passed** dataset subset containing both candles and funding inputs to begin HL‑A01 hypothesis testing.
- Actions:
  - Pulled funding history aligned to the 24h candle window:
    - Ran: `python3 Development/research/v6_hyperliquid_alpha_first/hl_info_dump.py --env mainnet --out Development/research/v6_hyperliquid_alpha_first/_data/raw --type fundingHistory --coin BTC --start-ms 1775786687944 --end-ms 1775873087944`
    - Artifact: `Development/research/v6_hyperliquid_alpha_first/_data/raw/info/mainnet/fundingHistory_20260411T042249198872+0000.json`
  - Created a clean raw subset containing candles + funding:
    - `Development/research/v6_hyperliquid_alpha_first/_data/raw_sets/20260411_recent_24h_candles_funding/info/mainnet/candleSnapshot_20260411T023337848899+0000.json`
    - `Development/research/v6_hyperliquid_alpha_first/_data/raw_sets/20260411_recent_24h_candles_funding/info/mainnet/fundingHistory_20260411T042249198872+0000.json`
  - Normalized the subset:
    - Ran: `python3 Development/research/v6_hyperliquid_alpha_first/hl_normalize.py --raw Development/research/v6_hyperliquid_alpha_first/_data/raw_sets/20260411_recent_24h_candles_funding --out Development/research/v6_hyperliquid_alpha_first/_data/normalized_sets/20260411_recent_24h_candles_funding`
    - Artifacts:
      - `Development/research/v6_hyperliquid_alpha_first/_data/normalized_sets/20260411_recent_24h_candles_funding/candles/part-00000.parquet` (1441 rows)
      - `Development/research/v6_hyperliquid_alpha_first/_data/normalized_sets/20260411_recent_24h_candles_funding/funding_history/part-00000.parquet` (24 rows)
  - Ran strict QA:
    - Ran: `python3 Development/research/v6_hyperliquid_alpha_first/hl_qa.py --normalized Development/research/v6_hyperliquid_alpha_first/_data/normalized_sets/20260411_recent_24h_candles_funding --out Development/research/v6_hyperliquid_alpha_first/_data/qa_sets/20260411_recent_24h_candles_funding --tables candles,funding_history --strict`
    - Result: PASS (`ok=True`)
    - Artifact: `Development/research/v6_hyperliquid_alpha_first/_data/qa_sets/20260411_recent_24h_candles_funding/qa_report.json`

- Notes:
  - This is a **pipeline validation dataset**, not sufficient for alpha claims (horizon too short).


### 2026‑04‑11T05:57:19Z — R4 alpha tooling: HL‑A01 exploratory diagnostic script (created; execution pending)

- Purpose:
  - Start **evidence-based** alpha validation for HL‑A01 (funding/premium mean reversion hypothesis) using QA-passed datasets.
  - This tool computes simple **correlation + bucket diagnostics** only; it does **not** claim strategy PnL.
- Artifact:
  - Added: `Development/research/v6_hyperliquid_alpha_first/hl_alpha_hla01_funding_premium_analysis.py`
- Validation:
  - Ran: `python3 -m py_compile Development/research/v6_hyperliquid_alpha_first/hl_alpha_hla01_funding_premium_analysis.py`
  - Result: PASS
- Execution status:
  - Attempted to run the script to write results under `_data/alpha_results/HL-A01/...` but the command was **not executed** (user rejected the run approval); therefore **no alpha outputs were produced** in this step.


### 2026‑04‑11T06:13:28Z — R2 data source check: Freqtrade Hyperliquid data download limitations

- Purpose:
  - Validate whether **Freqtrade** can be used as a reliable historical data downloader for Hyperliquid (to support alpha research/backtests).
- Method (evidence-based):
  - Read Freqtrade docs: `Exchange-specific Notes` → `Hyperliquid` section.
- Findings (Freqtrade-stated):
  - Freqtrade documents that Hyperliquid offers only a limited number of historic candles (stated as 5000) and that the Hyperliquid API does not provide proper historic data beyond a single call returning current candles; therefore downloading sufficient backtest history is not possible via Freqtrade’s normal downloader.
- Evidence (URLs):
  - https://docs.freqtrade.io/en/stable/exchanges/ (Hyperliquid section; includes “Historic Hyperliquid data” note)
  - https://www.freqtrade.io/en/stable/exchanges/ (same content, stable site)
- Implications for our plan:
  - Freqtrade is **not** a suitable solution for acquiring long-horizon Hyperliquid historical data for alpha validation.
  - Data acquisition still needs one of:
    1) Official S3 archives (Requester Pays; requires AWS auth/budget controls),
    2) A QA’d vendor dataset (e.g., Tardis),
    3) Forward-only accumulation via our own capture pipelines (slower; limits claims).
- Validation:
  - N/A (documentation review; no downloads executed in this step).

### 2026‑04‑11T07:00:34Z — R2 third‑party dataset acquisition: FrequentHippos Freqtrade Hyperliquid download-data (local-only)

- Purpose:
  - Bring in an **already-collected** Hyperliquid OHLCV dataset to accelerate alpha research, while treating it as **third‑party** until validated against official sources.
  - Ensure the dataset is **not accidentally staged/committed** to the Nautilus repo.

- Source:
  - Repo URL: `https://github.com/FrequentHippos/freqtrade_hyperliquid_download-data.git`
  - License file present: `GPL-3.0` (see the repo `LICENSE`).
  - Commit observed in local clone (for provenance): `b26fa0e8e906aaa138421103694ac179c7c0d3d3`.
  - Workflows indicate the data is produced via `freqtradeorg/freqtrade:stable` running `download-data --exchange hyperliquid` (CCXT-based) on a daily schedule.

- Actions:
  - Cloned the repo to a transient workspace for inspection:
    - `/tmp/freqtrade_hyperliquid_download-data`
  - Copied the repo contents **excluding `.git/`** into the canonical research location (so we keep the data without doubling disk usage):
    - Destination: `Development/research/v6_hyperliquid_alpha_first/_data/third_party/freqtrade_hyperliquid_download-data`
    - Size on disk (dest): ~3.9G
  - Added a git safety guard to prevent any local research datasets under `_data/` from being staged:
    - Updated: `/home/neelesh/Nautilus_Trader_V2_Dev_nt_core_integration/.gitignore`
    - Added ignore rule: `Development/research/**/_data/`

- Quick structural inspection (NOT a validity claim):
  - Data inventory (dest working tree):
    - Spot: `user_data/data/hyperliquid/*.feather` (observed count: 4408)
    - Futures: `user_data/data/hyperliquid/futures/*.feather` (observed count: 5421)
  - Feather schema (sampled): `date, open, high, low, close, volume` with `date` as `timestamp[ns, tz=UTC]`.
  - Freqtrade logs show repeated `429 Too Many Requests` and at least one “Giving up” for some pairs/timeframes; therefore completeness cannot be assumed.

- Quick QC observations (still requires cross-validation):
  - **Futures BTC 1m** (`.../futures/BTC_USDC_USDC-1m-futures.feather`):
    - Observed start: `2025-07-21 11:28:00+00:00`
    - Observed end: `2026-04-08 18:54:00+00:00`
    - Observed: two large timestamp gaps (missing contiguous minutes) totaling ~34 days:
      - Gap 1: `2026-02-26 17:54:00` → `2026-03-14 04:29:00` (~15.4 days)
      - Gap 2: `2026-03-17 18:19:00` → `2026-04-05 06:43:00` (~18.5 days)
  - **Futures BTC 1d** (`.../futures/BTC_USDC_USDC-1d-futures.feather`):
    - Observed start: `2020-08-19`
    - Observed: `volume == 0` until `2023-02-25` (inclusive); treat early history as **non-trading placeholder** until proven otherwise.
  - **Funding-rate files appear encoded as OHLCV-like series** (sample `.../futures/BTC_USDC_USDC-1h-funding_rate.feather`):
    - Observed time step is `8h` (not `1h`), and the funding value appears stored in the `open` column with other price fields mostly zero.

- Implications (conservative):
  - This dataset is **useful for hypothesis generation** and as a “second opinion” dataset.
  - It is **not acceptable as baseline truth** for alpha claims until we cross-check it against:
    1) Hyperliquid official `/info` (`candleSnapshot`, `fundingHistory`) for overlapping windows, and
    2) (if available) official S3 archive or a vetted vendor (e.g., Tardis) for longer horizons.

- Next validation steps (required):
  1) Random-window reconciliation tests (per symbol/timeframe): compare OHLCV and funding series against official `/info` for the same interval.
  2) Completeness profiling: quantify gap distributions per instrument/timeframe; decide whether to impute, drop, or fence gaps (no silent fill).
  3) Semantics validation for derived series: confirm whether “funding_rate” is truly funding (and cadence) and how it maps into our normalized schema.

### 2026‑04‑11T07:19:41Z — R2 validation: reconcile FrequentHippos Freqtrade BTC 1m futures candles vs official `/info` `candleSnapshot`

- Purpose:
  - Validate whether the FrequentHippos Freqtrade `.feather` candles match **official** Hyperliquid `/info` `candleSnapshot` over overlapping windows.
  - Empirically characterize **`candleSnapshot` response limits** that impact our own ingestion/backfill design.

- Artifacts:
  - Added tool (reproducible): `Development/research/v6_hyperliquid_alpha_first/hl_reconcile_freqtrade_vs_info.py`
  - Input dataset:
    - `Development/research/v6_hyperliquid_alpha_first/_data/third_party/freqtrade_hyperliquid_download-data/user_data/data/hyperliquid/futures/BTC_USDC_USDC-1m-futures.feather`
  - Output root (audit + summaries):
    - `Development/research/v6_hyperliquid_alpha_first/_data/third_party_validation/freqtrade_vs_info/BTC_1m_futures_last24h/`
  - Official probe (exact 24h window, no +1m extension):
    - `Development/research/v6_hyperliquid_alpha_first/_data/third_party_validation/freqtrade_vs_info_raw/info/mainnet/candleSnapshot_20260411T071716825330+0000.json`

- Results (evidence-based):
  - **12h window** (`--last-hours 12`):
    - `n_freqtrade = 721`, `n_official = 721`, `n_intersection = 721`
    - `max_abs_diff_{open,high,low,close,volume} = 0.0`
    - Interpretation: in this window, the third‑party candles exactly match official candles.
  - **24h window** (last 24h ending at `2026-04-08T18:54:00Z` per file max timestamp):
    - `n_freqtrade = 1441`
    - `n_official (within window) = 1421`
    - `n_missing_in_official = 20` (the first 20 minutes of the requested 24h window)
    - `max_abs_diff_{open,high,low,close,volume} = 0.0` on the intersection.

- Key observation (confirmed behavior; cause still unknown):
  - The official `/info` `candleSnapshot` response for **BTC 1m** did **not** return the full 24h window when requested; it returned candles starting at `2026-04-07T19:14:00Z` even though `startTime` requested `2026-04-07T18:54:00Z`.
  - This strongly suggests a **per-request max-candles cap** for `interval=1m` around ~1421–1422 candles (needs validation across other coins/windows).

- Implications for our alpha-first plan:
  1) Our official `/info` ingestion for 1m candles must be **paginated**; single-call “24h pulls” are unsafe.
  2) The FrequentHippos dataset shows **exact equality** with official candles where overlap exists, increasing confidence that it is sourced from official `candleSnapshot` (but it still remains third‑party and must be gap/profile QA’d globally).
  3) For longer-horizon research, we still require an official archive/vendor/forward-capture path; `/info` alone is not sufficient.

- Next validation steps:
  - Repeat the same reconciliation for `ETH`, `SOL` (1m) and for at least one longer interval (`5m`, `1h`) to confirm whether the apparent cap is 1m-specific.
  - If the cap persists: implement an official candle crawler that paginates backwards by `endTime = first_returned_t - 1` until the desired horizon is covered (rate-limit aware).
