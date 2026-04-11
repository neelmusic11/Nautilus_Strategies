# v6 — Hyperliquid Alpha‑First (Research + Validation Tooling)

This folder implements the **research-first** portion of the Hyperliquid plan:

- Raw capture (**no fabricated backfills**): WebSocket JSONL + Info endpoint dumps
- Deterministic normalization → **partitionable Parquet**
- Dataset QA gates (continuity/duplicates/invariants) to block bad research

> **Real capital warning:** even if these scripts are used for forward tests, **do not place live orders** from here. Execution/OMS integration is explicitly deferred until alpha is validated and risk controls are production-grade.

## Quick start (public data only)

From repo root:

```bash
cd Development/research/v6_hyperliquid_alpha_first
```

### 1) Capture WS streams to JSONL

```bash
python hl_capture_ws.py \
  --env mainnet \
  --out _data/raw \
  --subscription '{"type":"trades","coin":"BTC"}' \
  --subscription '{"type":"l2Book","coin":"BTC"}' \
  --ping-interval-s 30 \
  --rotate-minutes 60
```

### 2) Dump Info endpoint snapshots

```bash
python hl_info_dump.py --env mainnet --out _data/raw --type meta
python hl_info_dump.py --env mainnet --out _data/raw --type assetCtxs
python hl_info_dump.py --env mainnet --out _data/raw --type l2Book --coin BTC
python hl_info_dump.py --env mainnet --out _data/raw --type fundingHistory --coin BTC --start-ms <ms> --end-ms <ms>
```

### 3) Normalize raw → Parquet

```bash
python hl_normalize.py \
  --raw _data/raw \
  --out _data/normalized
```

### 4) Run QA gates

```bash
python hl_qa.py \
  --normalized _data/normalized \
  --out _data/qa
```

## Evidence study (wallet/vault behavior)

These scripts implement the **verifiable evidence** approach to “what works on Hyperliquid”.
They do **not** claim profitability; they extract **observable** behavior from public endpoints.

### 1) Discover active addresses from trades

```bash
python hl_discover_users_from_trades.py \
  --trades _data/normalized/trades \
  --out _data/evidence/users_top.csv \
  --top-n 500 --min-trades 25
```

### 2) Fetch `/info` evidence for those users

```bash
python hl_fetch_user_evidence.py \
  --env mainnet \
  --addresses _data/evidence/users_top.csv \
  --out-raw _data/raw \
  --types userRole userState userVaultEquities userFillsByTime \
  --start-ms 1700000000000 \
  --sleep-ms 50
```

### 3) Analyze and cluster behaviors (hypothesis generation only)

```bash
python hl_analyze_user_evidence.py \
  --evidence-root _data/raw/info/mainnet/evidence \
  --out _data/evidence \
  --k 6
```

### 4) Vault follow-up (from user vault deposits → vaultDetails)

```bash
python hl_extract_vault_addresses.py \
  --evidence-root _data/raw/info/mainnet/evidence \
  --out _data/evidence/vaults.csv

python hl_fetch_vault_details.py \
  --env mainnet \
  --vaults _data/evidence/vaults.csv \
  --out-raw _data/raw

python hl_analyze_vault_details.py \
  --vault-evidence-root _data/raw/info/mainnet/evidence_vaults \
  --out _data/evidence
```

## Notes

- WebSocket heartbeat is **application-level** (`{"method":"ping"}`), per official docs. Use `--ping-interval-s < 60`.
- Normalization currently targets these channels:
  - `trades` → `trades.parquet`
  - `l2Book` → `l2_book.parquet`
  - `candle` → `candles.parquet`
  - `allMids` → `all_mids.parquet`
  - `/info` `fundingHistory` → `funding_history.parquet`
  - `/info` `metaAndAssetCtxs` → `asset_ctxs.parquet`
- For large captures, prefer hourly rotation and batch normalization (`--chunk-rows`).
