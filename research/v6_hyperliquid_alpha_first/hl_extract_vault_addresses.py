from __future__ import annotations

import argparse
import csv
import json
import logging
from pathlib import Path


log = logging.getLogger("hl_extract_vault_addresses")


def extract(evidence_root: Path, out_csv: Path) -> None:
    vaults: set[str] = set()

    for addr_dir in evidence_root.glob("0x*"):
        if not addr_dir.is_dir():
            continue
        for p in addr_dir.glob("*.json"):
            try:
                env = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            payload = env.get("payload") if isinstance(env, dict) else None
            if not isinstance(payload, dict):
                continue
            req = payload.get("request")
            resp = payload.get("response")
            if not (isinstance(req, dict) and req.get("type") == "userVaultEquities" and isinstance(resp, list)):
                continue
            for item in resp:
                if isinstance(item, dict):
                    va = item.get("vaultAddress")
                    if isinstance(va, str) and va.startswith("0x"):
                        vaults.add(va)

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["vault_address"])
        w.writeheader()
        for va in sorted(vaults):
            w.writerow({"vault_address": va})

    log.info("Wrote %d vault addresses → %s", len(vaults), out_csv)


def extract_from_vault_summaries(envelope_path: Path, out_csv: Path) -> None:
    try:
        env = json.loads(envelope_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SystemExit(f"Invalid JSON: {envelope_path} ({e})") from e

    payload = env.get("payload") if isinstance(env, dict) else None
    if not isinstance(payload, dict):
        raise SystemExit(f"Envelope missing payload: {envelope_path}")

    req = payload.get("request")
    resp = payload.get("response")
    if not (isinstance(req, dict) and req.get("type") == "vaultSummaries" and isinstance(resp, list)):
        raise SystemExit(f"Envelope is not vaultSummaries: {envelope_path}")

    vaults: set[str] = set()
    for item in resp:
        if isinstance(item, dict):
            va = item.get("vaultAddress")
            if isinstance(va, str) and va.startswith("0x"):
                vaults.add(va)

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["vault_address"])
        w.writeheader()
        for va in sorted(vaults):
            w.writerow({"vault_address": va})

    log.info("Wrote %d vault addresses → %s", len(vaults), out_csv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Extract vault addresses from fetched userVaultEquities evidence.")
    parser.add_argument("--evidence-root", default=None, help="Path: <raw_root>/info/<env>/evidence/")
    parser.add_argument("--vault-summaries", default=None, help="Path to a vaultSummaries envelope JSON.")
    parser.add_argument("--out", required=True, help="Output CSV path (vault_address header).")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    out_csv = Path(args.out)
    if args.vault_summaries:
        extract_from_vault_summaries(Path(args.vault_summaries), out_csv)
    elif args.evidence_root:
        extract(Path(args.evidence_root), out_csv)
    else:
        raise SystemExit("Provide either --vault-summaries or --evidence-root")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
