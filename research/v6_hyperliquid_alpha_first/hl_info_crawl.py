from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path
from typing import Any

import requests

from hl_common import RawEnvelope, dump_json, env_to_urls, ensure_dir, now_iso, now_ns


log = logging.getLogger("hl_info_crawl")


class _RateLimited(RuntimeError):
    pass


def _post_json(url: str, payload: dict[str, Any], timeout_s: float) -> Any:
    r = requests.post(url, json=payload, timeout=timeout_s)
    if r.status_code == 429:
        raise _RateLimited(f"HTTP 429 for {payload.get('type')}")
    r.raise_for_status()
    return r.json()


def _request_with_retries(
    info_url: str,
    payload: dict[str, Any],
    *,
    timeout_s: float,
    max_retries: int,
    backoff_ms: int,
) -> Any:
    last_exc: BaseException | None = None
    for attempt in range(max_retries + 1):
        try:
            return _post_json(info_url, payload, timeout_s=timeout_s)
        except (_RateLimited, requests.RequestException) as e:
            last_exc = e
            if attempt >= max_retries:
                raise
            sleep_s = (backoff_ms * (2**attempt)) / 1000.0
            log.warning("Request failed (%s). Retry %s/%s in %.2fs", type(e).__name__, attempt + 1, max_retries, sleep_s)
            time.sleep(sleep_s)
    raise RuntimeError("unreachable") from last_exc


def _write_envelope(out_dir: Path, type_name: str, tag: str, request_obj: dict[str, Any], resp: Any) -> Path:
    envlp = RawEnvelope(
        ts_recv_ns=now_ns(),
        ts_recv_iso=now_iso(),
        source="info",
        payload={"request": request_obj, "response": resp},
    )
    ts = envlp.ts_recv_iso.replace(":", "").replace("-", "").replace(".", "")
    safe_tag = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in tag)
    out_path = out_dir / f"{type_name}_{safe_tag}_{ts}.json"
    out_path.write_text(dump_json(envlp.to_dict()), encoding="utf-8")
    return out_path


def _max_int(values: list[Any]) -> int | None:
    best: int | None = None
    for v in values:
        try:
            i = int(v)
        except (TypeError, ValueError):
            continue
        if best is None or i > best:
            best = i
    return best


def _crawl_candles(
    *,
    info_url: str,
    out_dir: Path,
    coin: str,
    interval: str,
    start_ms: int,
    end_ms: int,
    window_ms: int,
    sleep_ms: int,
    timeout_s: float,
    max_pages: int,
    max_retries: int,
    backoff_ms: int,
) -> None:
    cursor = start_ms
    pages = 0

    while cursor < end_ms:
        if pages >= max_pages:
            raise SystemExit(f"max pages reached ({max_pages}); cursor={cursor} end={end_ms}")

        window_end = min(end_ms, cursor + window_ms)
        request_obj: dict[str, Any] = {
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": interval, "startTime": cursor, "endTime": window_end},
        }

        resp = _request_with_retries(info_url, request_obj, timeout_s=timeout_s, max_retries=max_retries, backoff_ms=backoff_ms)
        if not isinstance(resp, list):
            raise SystemExit(f"Unexpected response type for candleSnapshot: {type(resp)}")

        tag = f"{coin}_{interval}_{cursor}_{window_end}"
        out_path = _write_envelope(out_dir, "candleSnapshot", tag, request_obj, resp)
        log.info("Wrote %s (n=%s)", out_path, len(resp))

        if not resp:
            break

        last_close = _max_int([c.get("T") for c in resp if isinstance(c, dict)])
        if last_close is None:
            raise SystemExit("Unable to advance cursor: no candle close timestamps in response")
        if last_close <= cursor:
            raise SystemExit(f"Non-advancing cursor: last_close={last_close} cursor={cursor}")

        cursor = last_close
        pages += 1
        time.sleep(max(0.0, sleep_ms / 1000.0))


def _crawl_funding(
    *,
    info_url: str,
    out_dir: Path,
    coin: str,
    start_ms: int,
    end_ms: int,
    window_ms: int,
    sleep_ms: int,
    timeout_s: float,
    max_pages: int,
    max_retries: int,
    backoff_ms: int,
) -> None:
    cursor = start_ms
    pages = 0

    while cursor < end_ms:
        if pages >= max_pages:
            raise SystemExit(f"max pages reached ({max_pages}); cursor={cursor} end={end_ms}")

        window_end = min(end_ms, cursor + window_ms)
        request_obj: dict[str, Any] = {"type": "fundingHistory", "coin": coin, "startTime": cursor, "endTime": window_end}
        resp = _request_with_retries(info_url, request_obj, timeout_s=timeout_s, max_retries=max_retries, backoff_ms=backoff_ms)
        if not isinstance(resp, list):
            raise SystemExit(f"Unexpected response type for fundingHistory: {type(resp)}")

        tag = f"{coin}_{cursor}_{window_end}"
        out_path = _write_envelope(out_dir, "fundingHistory", tag, request_obj, resp)
        log.info("Wrote %s (n=%s)", out_path, len(resp))

        if not resp:
            break

        last_time = _max_int([r.get("time") for r in resp if isinstance(r, dict)])
        if last_time is None:
            raise SystemExit("Unable to advance cursor: no time values in response")
        if last_time < cursor:
            raise SystemExit(f"Non-advancing cursor: last_time={last_time} cursor={cursor}")

        cursor = last_time + 1
        pages += 1
        time.sleep(max(0.0, sleep_ms / 1000.0))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Crawl Hyperliquid /info historical endpoints (audit-enveloped).")
    parser.add_argument("--env", choices=["mainnet", "testnet"], default="mainnet")
    parser.add_argument("--base-url", default=None, help="Override base REST URL (defaults per --env).")
    parser.add_argument("--out", required=True, help="Output root directory (raw JSON under info/<env>/).")
    parser.add_argument("--type", required=True, choices=["candleSnapshot", "fundingHistory"])
    parser.add_argument("--coin", required=True)
    parser.add_argument("--interval", default=None, help='Required for candleSnapshot, e.g. "1m","5m","1h".')
    parser.add_argument("--start-ms", type=int, required=True)
    parser.add_argument("--end-ms", type=int, required=True)
    parser.add_argument(
        "--window-ms",
        type=int,
        default=86_400_000,
        help="Request window size (ms). Default 1 day. The crawler advances by the last returned timestamp.",
    )
    parser.add_argument("--sleep-ms", type=int, default=50)
    parser.add_argument("--timeout-s", type=float, default=30.0)
    parser.add_argument("--max-pages", type=int, default=10_000)
    parser.add_argument("--max-retries", type=int, default=5)
    parser.add_argument("--backoff-ms", type=int, default=250)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])

    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")

    if args.end_ms <= args.start_ms:
        raise SystemExit("--end-ms must be > --start-ms")

    default_base, _default_ws = env_to_urls(args.env)
    base_url = args.base_url or default_base
    info_url = f"{base_url}/info"

    ensure_dir(args.out)
    out_dir = Path(args.out) / "info" / args.env
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.type == "candleSnapshot":
        if not args.interval:
            raise SystemExit("--interval is required for --type candleSnapshot")
        _crawl_candles(
            info_url=info_url,
            out_dir=out_dir,
            coin=args.coin,
            interval=args.interval,
            start_ms=args.start_ms,
            end_ms=args.end_ms,
            window_ms=args.window_ms,
            sleep_ms=args.sleep_ms,
            timeout_s=args.timeout_s,
            max_pages=args.max_pages,
            max_retries=args.max_retries,
            backoff_ms=args.backoff_ms,
        )
    elif args.type == "fundingHistory":
        _crawl_funding(
            info_url=info_url,
            out_dir=out_dir,
            coin=args.coin,
            start_ms=args.start_ms,
            end_ms=args.end_ms,
            window_ms=args.window_ms,
            sleep_ms=args.sleep_ms,
            timeout_s=args.timeout_s,
            max_pages=args.max_pages,
            max_retries=args.max_retries,
            backoff_ms=args.backoff_ms,
        )
    else:
        raise SystemExit(f"Unsupported --type {args.type!r}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
