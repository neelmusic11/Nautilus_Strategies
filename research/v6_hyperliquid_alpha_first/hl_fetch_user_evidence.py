from __future__ import annotations

import argparse
import csv
import logging
import time
from pathlib import Path
from typing import Any

import requests

from hl_common import RawEnvelope, dump_json, env_to_urls, ensure_dir, now_iso, now_ns


log = logging.getLogger("hl_fetch_user_evidence")


def _post_info(info_url: str, payload: dict[str, Any], timeout_s: float) -> Any:
    r = requests.post(info_url, json=payload, timeout=timeout_s)
    r.raise_for_status()
    return r.json()


def _write_env(out_dir: Path, env: str, addr: str, typ: str, req: dict[str, Any], resp: Any) -> Path:
    ts = now_iso().replace(":", "").replace("-", "").replace(".", "")
    envlp = RawEnvelope(
        ts_recv_ns=now_ns(),
        ts_recv_iso=now_iso(),
        source="info",
        payload={"request": req, "response": resp},
    )
    p = out_dir / "info" / env / "evidence" / addr
    p.mkdir(parents=True, exist_ok=True)
    path = p / f"{typ}_{ts}.json"
    path.write_text(dump_json(envlp.to_dict()), encoding="utf-8")
    return path


def fetch(
    env: str,
    base_url: str,
    addresses_csv: Path,
    out_raw_root: Path,
    types: list[str],
    start_ms: int | None,
    end_ms: int | None,
    sleep_ms: int,
    max_users: int | None,
    timeout_s: float,
) -> None:
    ensure_dir(out_raw_root)
    info_url = f"{base_url}/info"

    with addresses_csv.open("r", encoding="utf-8") as f:
        r = csv.DictReader(f)
        addrs = [row.get("address") for row in r if row.get("address")]

    if max_users is not None:
        addrs = addrs[:max_users]

    for i, addr in enumerate(addrs, start=1):
        log.info("[%d/%d] user=%s", i, len(addrs), addr)
        for typ in types:
            typ_out = typ
            if typ == "userRole":
                req = {"type": "userRole", "user": addr}
            elif typ in {"userState", "clearinghouseState"}:
                # Official perps account summary type is clearinghouseState
                typ_out = "clearinghouseState"
                req = {"type": "clearinghouseState", "user": addr}
            elif typ == "userVaultEquities":
                req = {"type": "userVaultEquities", "user": addr}
            elif typ == "userFillsByTime":
                if start_ms is None:
                    log.warning("Skipping userFillsByTime (no --start-ms)")
                    continue
                req = {"type": "userFillsByTime", "user": addr, "startTime": start_ms}
                if end_ms is not None:
                    req["endTime"] = end_ms
                req["aggregateByTime"] = True
            else:
                raise ValueError(f"Unsupported type: {typ}")

            try:
                resp = _post_info(info_url, req, timeout_s=timeout_s)
            except Exception as e:
                log.warning("Request failed (%s): %s", typ_out, e)
                continue
            path = _write_env(out_raw_root, env=env, addr=addr, typ=typ_out, req=req, resp=resp)
            log.debug("Wrote %s", path)
            time.sleep(max(0.0, sleep_ms / 1000.0))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch evidence (public /info) for a set of user addresses.")
    parser.add_argument("--env", choices=["mainnet", "testnet"], default="mainnet")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--addresses", required=True, help="CSV with header 'address' (from hl_discover_users_from_trades.py).")
    parser.add_argument("--out-raw", required=True, help="Raw root (same root used by hl_info_dump/hl_capture_ws).")
    parser.add_argument(
        "--types",
        nargs="+",
        default=["userRole", "clearinghouseState", "userVaultEquities"],
        help="Info request types to fetch (public, rate-limited).",
    )
    parser.add_argument("--start-ms", type=int, default=None, help="Start ms for userFillsByTime.")
    parser.add_argument("--end-ms", type=int, default=None, help="End ms for userFillsByTime.")
    parser.add_argument("--sleep-ms", type=int, default=50, help="Sleep between requests (rate-limit hygiene).")
    parser.add_argument("--max-users", type=int, default=None)
    parser.add_argument("--timeout-s", type=float, default=30.0)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    default_base, _ = env_to_urls(args.env)
    base_url = args.base_url or default_base

    fetch(
        env=args.env,
        base_url=base_url,
        addresses_csv=Path(args.addresses),
        out_raw_root=Path(args.out_raw),
        types=args.types,
        start_ms=args.start_ms,
        end_ms=args.end_ms,
        sleep_ms=args.sleep_ms,
        max_users=args.max_users,
        timeout_s=args.timeout_s,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
