from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

import aiohttp

from hl_common import RawEnvelope, dump_json, env_to_urls, ensure_dir, now_iso, now_ns


log = logging.getLogger("hl_capture_ws")


@dataclass
class _RunState:
    stop: bool = False


def _open_outfile(path: Path) -> TextIO:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".gz":
        return gzip.open(path, mode="at", encoding="utf-8")
    return path.open(mode="a", encoding="utf-8")


def _outfile_path(out_dir: Path, env: str, tag: str | None, t_ns: int, gz: bool) -> Path:
    ts = time.strftime("%Y%m%d_%H%M%S", time.gmtime(t_ns / 1e9))
    safe_tag = f"_{tag}" if tag else ""
    ext = ".jsonl.gz" if gz else ".jsonl"
    return out_dir / "ws" / env / f"capture{safe_tag}_{ts}{ext}"


async def _ping_loop(ws: aiohttp.ClientWebSocketResponse, interval_s: float, state: _RunState) -> None:
    if interval_s <= 0:
        return
    while not state.stop:
        await asyncio.sleep(interval_s)
        if state.stop:
            return
        try:
            await ws.send_str('{"method":"ping"}')
        except Exception:
            # Connection is likely closing; let the receiver loop handle reconnect
            return


async def capture_ws(
    ws_url: str,
    env: str,
    out_dir: Path,
    tag: str | None,
    subscriptions: list[dict[str, Any]],
    ping_interval_s: float,
    rotate_minutes: int,
    gzip_output: bool,
    reconnect_backoff_s: float,
    duration_s: float | None,
) -> None:
    ensure_dir(out_dir)

    rotate_s = max(60, rotate_minutes * 60) if rotate_minutes > 0 else 0
    state = _RunState(stop=False)
    deadline_monotonic = (time.monotonic() + duration_s) if (duration_s is not None and duration_s > 0) else None

    def _sigint(_signum, _frame):  # noqa: ANN001
        state.stop = True

    signal.signal(signal.SIGINT, _sigint)
    signal.signal(signal.SIGTERM, _sigint)

    session_timeout = aiohttp.ClientTimeout(total=None)
    async with aiohttp.ClientSession(timeout=session_timeout) as session:
        out_fp: TextIO | None = None
        out_path: Path | None = None
        last_rotate_monotonic = time.monotonic()

        try:
            while not state.stop:
                if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                    state.stop = True
                    break
                try:
                    log.info("Connecting to %s ...", ws_url)
                    async with session.ws_connect(ws_url, autoping=True, heartbeat=None) as ws:
                        log.info("Connected. Subscribing to %d streams ...", len(subscriptions))
                        for sub in subscriptions:
                            await ws.send_str(dump_json({"method": "subscribe", "subscription": sub}))

                        ping_task = asyncio.create_task(_ping_loop(ws, ping_interval_s, state))

                        async for msg in ws:
                            if state.stop:
                                break
                            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                                state.stop = True
                                break

                            if rotate_s and (time.monotonic() - last_rotate_monotonic) >= rotate_s:
                                if out_fp:
                                    out_fp.close()
                                t_ns = now_ns()
                                out_path = _outfile_path(out_dir, env=env, tag=tag, t_ns=t_ns, gz=gzip_output)
                                out_fp = _open_outfile(out_path)
                                last_rotate_monotonic = time.monotonic()

                            if out_fp is None:
                                t_ns = now_ns()
                                out_path = _outfile_path(out_dir, env=env, tag=tag, t_ns=t_ns, gz=gzip_output)
                                out_fp = _open_outfile(out_path)

                            if msg.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    payload = json.loads(msg.data)
                                except json.JSONDecodeError:
                                    payload = {"_decode_error": True, "raw": msg.data}

                                envlp = RawEnvelope(
                                    ts_recv_ns=now_ns(),
                                    ts_recv_iso=now_iso(),
                                    source="ws",
                                    payload=payload,
                                )
                                out_fp.write(dump_json(envlp.to_dict()) + "\n")

                            elif msg.type == aiohttp.WSMsgType.BINARY:
                                envlp = RawEnvelope(
                                    ts_recv_ns=now_ns(),
                                    ts_recv_iso=now_iso(),
                                    source="ws",
                                    payload={"_binary": True, "len": len(msg.data)},
                                )
                                out_fp.write(dump_json(envlp.to_dict()) + "\n")
                            elif msg.type in {aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR}:
                                log.warning("WebSocket closed/error: %s", msg)
                                break

                        state.stop = state.stop or False
                        ping_task.cancel()
                        try:
                            await ping_task
                        except asyncio.CancelledError:
                            pass

                except Exception as e:
                    if state.stop:
                        break
                    log.warning("WS error (%s). Reconnecting in %.1fs ...", e, reconnect_backoff_s)
                    await asyncio.sleep(reconnect_backoff_s)

        finally:
            if out_fp:
                out_fp.close()
            if out_path:
                log.info("Capture file: %s", out_path)


def _parse_subscription(s: str) -> dict[str, Any]:
    try:
        obj = json.loads(s)
    except json.JSONDecodeError as e:
        raise argparse.ArgumentTypeError(f"Invalid JSON for --subscription: {e}") from e
    if not isinstance(obj, dict):
        raise argparse.ArgumentTypeError("--subscription must be a JSON object")
    if "type" not in obj:
        raise argparse.ArgumentTypeError("--subscription must include a 'type' field")
    return obj


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture Hyperliquid WS streams into JSONL (audit-safe).")
    parser.add_argument("--env", choices=["mainnet", "testnet"], default="mainnet")
    parser.add_argument("--ws-url", default=None, help="Override WS URL (defaults per --env).")
    parser.add_argument("--out", required=True, help="Output root directory (raw JSONL files under ws/<env>/).")
    parser.add_argument("--tag", default=None, help="Optional tag to include in output filenames.")
    parser.add_argument(
        "--subscription",
        action="append",
        required=True,
        type=_parse_subscription,
        help='Subscription JSON, e.g. \'{"type":"trades","coin":"BTC"}\'. Repeatable.',
    )
    parser.add_argument("--ping-interval-s", type=float, default=30.0)
    parser.add_argument("--rotate-minutes", type=int, default=60, help="Rotate output file every N minutes (0=off).")
    parser.add_argument("--duration-s", type=float, default=None, help="Optional max runtime (seconds).")
    parser.add_argument("--gzip", action="store_true", help="Write .jsonl.gz instead of .jsonl.")
    parser.add_argument("--reconnect-backoff-s", type=float, default=3.0)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])

    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")

    base_url, default_ws = env_to_urls(args.env)
    _ = base_url  # only used for parity; ws capture uses WS URL
    ws_url = args.ws_url or default_ws
    out_dir = Path(args.out)

    asyncio.run(
        capture_ws(
            ws_url=ws_url,
            env=args.env,
            out_dir=out_dir,
            tag=args.tag,
            subscriptions=args.subscription,
            ping_interval_s=args.ping_interval_s,
            rotate_minutes=args.rotate_minutes,
            gzip_output=args.gzip,
            reconnect_backoff_s=args.reconnect_backoff_s,
            duration_s=args.duration_s,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
