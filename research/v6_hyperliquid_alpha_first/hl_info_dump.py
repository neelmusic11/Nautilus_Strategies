from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

import requests

from hl_common import RawEnvelope, dump_json, env_to_urls, ensure_dir, now_iso, now_ns


log = logging.getLogger("hl_info_dump")


def _post_json(url: str, payload: dict[str, Any], timeout_s: float = 30.0) -> Any:
    r = requests.post(url, json=payload, timeout=timeout_s)
    r.raise_for_status()
    return r.json()


def _request_for_type(args) -> dict[str, Any]:  # noqa: ANN001
    t = args.type
    if t == "meta":
        return {"type": "meta"}
    if t == "spotMeta":
        return {"type": "spotMeta"}
    if t == "metaAndAssetCtxs":
        return {"type": "metaAndAssetCtxs"}
    if t == "spotMetaAndAssetCtxs":
        return {"type": "spotMetaAndAssetCtxs"}
    if t == "assetCtxs":
        # Backward-compat alias (official method name is metaAndAssetCtxs)
        return {"type": "metaAndAssetCtxs"}
    if t == "allMids":
        return {"type": "allMids"}
    if t == "l2Book":
        if not args.coin:
            raise SystemExit("--coin is required for --type l2Book")
        # Docs: l2Book info endpoint returns at most 20 levels per side.
        return {"type": "l2Book", "coin": args.coin}
    if t == "candleSnapshot":
        if not args.coin or not args.interval or args.start_ms is None or args.end_ms is None:
            raise SystemExit("--coin --interval --start-ms --end-ms are required for --type candleSnapshot")
        return {
            "type": "candleSnapshot",
            "req": {"coin": args.coin, "interval": args.interval, "startTime": args.start_ms, "endTime": args.end_ms},
        }
    if t == "fundingHistory":
        if not args.coin or args.start_ms is None or args.end_ms is None:
            raise SystemExit("--coin --start-ms --end-ms are required for --type fundingHistory")
        return {"type": "fundingHistory", "coin": args.coin, "startTime": args.start_ms, "endTime": args.end_ms}
    if t == "clearinghouseState":
        if not args.address:
            raise SystemExit("--address is required for --type clearinghouseState")
        return {"type": "clearinghouseState", "user": args.address}
    if t == "userState":
        # Backward-compat alias: official perps summary endpoint is clearinghouseState
        if not args.address:
            raise SystemExit("--address is required for --type userState")
        return {"type": "clearinghouseState", "user": args.address}
    if t == "userRole":
        if not args.address:
            raise SystemExit("--address is required for --type userRole")
        return {"type": "userRole", "user": args.address}
    if t == "userFills":
        if not args.address:
            raise SystemExit("--address is required for --type userFills")
        payload: dict[str, Any] = {"type": "userFills", "user": args.address}
        if args.start_ms is not None:
            payload["startTime"] = args.start_ms
        return payload
    if t == "userFillsByTime":
        if not args.address or args.start_ms is None:
            raise SystemExit("--address and --start-ms are required for --type userFillsByTime")
        payload = {"type": "userFillsByTime", "user": args.address, "startTime": args.start_ms}
        if args.end_ms is not None:
            payload["endTime"] = args.end_ms
        if args.aggregate_by_time is not None:
            payload["aggregateByTime"] = args.aggregate_by_time.lower() == "true"
        return payload
    if t == "userVaultEquities":
        if not args.address:
            raise SystemExit("--address is required for --type userVaultEquities")
        return {"type": "userVaultEquities", "user": args.address}
    if t == "vaultDetails":
        if not args.vault_address:
            raise SystemExit("--vault-address is required for --type vaultDetails")
        payload = {"type": "vaultDetails", "vaultAddress": args.vault_address}
        if args.address:
            payload["user"] = args.address
        return payload
    if t == "vaultSummaries":
        return {"type": "vaultSummaries"}
    raise SystemExit(f"Unsupported --type {t!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dump Hyperliquid /info responses with audit envelope.")
    parser.add_argument("--env", choices=["mainnet", "testnet"], default="mainnet")
    parser.add_argument("--base-url", default=None, help="Override base REST URL (defaults per --env).")
    parser.add_argument("--out", required=True, help="Output root directory (raw JSON under info/<env>/).")
    parser.add_argument(
        "--type",
        required=True,
        choices=[
            "meta",
            "spotMeta",
            "metaAndAssetCtxs",
            "spotMetaAndAssetCtxs",
            "assetCtxs",
            "allMids",
            "l2Book",
            "candleSnapshot",
            "fundingHistory",
            "clearinghouseState",
            "userState",
            "userRole",
            "userFills",
            "userFillsByTime",
            "userVaultEquities",
            "vaultDetails",
            "vaultSummaries",
        ],
    )
    parser.add_argument("--coin", default=None)
    parser.add_argument("--interval", default=None, help='Candle interval, e.g. "1m","5m","1h","4h","1d".')
    parser.add_argument("--start-ms", type=int, default=None)
    parser.add_argument("--end-ms", type=int, default=None)
    parser.add_argument("--address", default=None, help="User address for userState/userFills (public, rate-limited).")
    parser.add_argument("--vault-address", default=None, help="Vault address for vaultDetails.")
    parser.add_argument(
        "--aggregate-by-time",
        default=None,
        choices=["true", "false"],
        help="userFillsByTime only: aggregate partial fills in same block/time.",
    )
    parser.add_argument("--timeout-s", type=float, default=30.0)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])

    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")

    default_base, _default_ws = env_to_urls(args.env)
    base_url = args.base_url or default_base
    info_url = f"{base_url}/info"

    ensure_dir(args.out)
    out_dir = Path(args.out) / "info" / args.env
    out_dir.mkdir(parents=True, exist_ok=True)

    request_obj = _request_for_type(args)
    log.info("POST %s %s", info_url, request_obj.get("type"))
    resp = _post_json(info_url, request_obj, timeout_s=args.timeout_s)

    envlp = RawEnvelope(ts_recv_ns=now_ns(), ts_recv_iso=now_iso(), source="info", payload={"request": request_obj, "response": resp})
    ts = envlp.ts_recv_iso.replace(":", "").replace("-", "").replace(".", "")
    out_path = out_dir / f"{args.type}_{ts}.json"
    out_path.write_text(dump_json(envlp.to_dict()), encoding="utf-8")
    log.info("Wrote %s", out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
