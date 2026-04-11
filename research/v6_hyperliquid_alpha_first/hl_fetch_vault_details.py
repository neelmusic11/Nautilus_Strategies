from __future__ import annotations

import argparse
import csv
import logging
import time
from pathlib import Path
from typing import Any

import requests

from hl_common import RawEnvelope, dump_json, env_to_urls, ensure_dir, now_iso, now_ns


log = logging.getLogger("hl_fetch_vault_details")


def _post_info(info_url: str, payload: dict[str, Any], timeout_s: float) -> Any:
    r = requests.post(info_url, json=payload, timeout=timeout_s)
    r.raise_for_status()
    return r.json()


def fetch(env: str, base_url: str, vaults_csv: Path, out_raw_root: Path, user: str | None, sleep_ms: int, timeout_s: float) -> None:
    ensure_dir(out_raw_root)
    info_url = f"{base_url}/info"

    with vaults_csv.open("r", encoding="utf-8") as f:
        r = csv.DictReader(f)
        vaults = [row.get("vault_address") for row in r if row.get("vault_address")]

    for i, vault in enumerate(vaults, start=1):
        req: dict[str, Any] = {"type": "vaultDetails", "vaultAddress": vault}
        if user:
            req["user"] = user
        log.info("[%d/%d] vault=%s", i, len(vaults), vault)
        try:
            resp = _post_info(info_url, req, timeout_s=timeout_s)
        except Exception as e:
            log.warning("vaultDetails failed: %s", e)
            continue

        envlp = RawEnvelope(
            ts_recv_ns=now_ns(),
            ts_recv_iso=now_iso(),
            source="info",
            payload={"request": req, "response": resp},
        )
        ts = envlp.ts_recv_iso.replace(":", "").replace("-", "").replace(".", "")
        out_dir = out_raw_root / "info" / env / "evidence_vaults" / vault
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"vaultDetails_{ts}.json"
        out_path.write_text(dump_json(envlp.to_dict()), encoding="utf-8")
        time.sleep(max(0.0, sleep_ms / 1000.0))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch vaultDetails for a list of vault addresses.")
    parser.add_argument("--env", choices=["mainnet", "testnet"], default="mainnet")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--vaults", required=True, help="CSV with header 'vault_address'.")
    parser.add_argument("--out-raw", required=True, help="Raw root (same root used by hl_info_dump/hl_capture_ws).")
    parser.add_argument("--user", default=None, help="Optional user param for vaultDetails (relationship fields).")
    parser.add_argument("--sleep-ms", type=int, default=50)
    parser.add_argument("--timeout-s", type=float, default=30.0)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    default_base, _ = env_to_urls(args.env)
    base_url = args.base_url or default_base

    fetch(
        env=args.env,
        base_url=base_url,
        vaults_csv=Path(args.vaults),
        out_raw_root=Path(args.out_raw),
        user=args.user,
        sleep_ms=args.sleep_ms,
        timeout_s=args.timeout_s,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

