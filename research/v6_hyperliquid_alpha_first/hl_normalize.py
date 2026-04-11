from __future__ import annotations

import argparse
import gzip
import json
import logging
from pathlib import Path
from typing import Any, Iterable, Iterator

import pyarrow as pa
import pyarrow.parquet as pq

from hl_common import ensure_dir, parse_float, parse_int
from hl_schema import all_mids_schema, asset_ctxs_schema, candle_schema, funding_history_schema, l2_book_schema, trade_schema


log = logging.getLogger("hl_normalize")


def _iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    opener = gzip.open if path.suffix == ".gz" else open
    mode = "rt"
    with opener(path, mode=mode, encoding="utf-8") as f:  # type: ignore[arg-type]
        for line in f:
            s = line.strip()
            if not s:
                continue
            yield json.loads(s)


def _iter_raw_envelopes(raw_root: Path) -> Iterator[dict[str, Any]]:
    # WS captures (jsonl or jsonl.gz)
    ws_dir = raw_root / "ws"
    if ws_dir.exists():
        for path in sorted(ws_dir.rglob("*.jsonl*")):
            yield from _iter_jsonl(path)

    # Info dumps (single json files written by hl_info_dump.py)
    info_dir = raw_root / "info"
    if info_dir.exists():
        for path in sorted(info_dir.rglob("*.json")):
            try:
                yield json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue


def _normalize_ws_trades(ts_recv_ns: int, payload: dict[str, Any]) -> Iterable[dict[str, Any]]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    for t in data:
        if not isinstance(t, dict):
            continue
        time_ms = parse_int(t.get("time"))
        ts_event_ns = (time_ms * 1_000_000) if time_ms is not None else None
        users = t.get("users") if isinstance(t.get("users"), list) else []
        buyer = users[0] if len(users) >= 2 else None
        seller = users[1] if len(users) >= 2 else None
        rows.append(
            {
                "ts_recv_ns": ts_recv_ns,
                "ts_event_ns": ts_event_ns,
                "time_ms": time_ms,
                "coin": t.get("coin"),
                "side": t.get("side"),
                "px": parse_float(t.get("px")),
                "sz": parse_float(t.get("sz")),
                "hash": t.get("hash"),
                "tid": parse_int(t.get("tid")),
                "buyer": buyer,
                "seller": seller,
            }
        )
    return rows


def _normalize_ws_l2_book(ts_recv_ns: int, payload: dict[str, Any]) -> dict[str, Any] | None:
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    coin = data.get("coin")
    time_ms = parse_int(data.get("time"))
    ts_event_ns = (time_ms * 1_000_000) if time_ms is not None else None
    levels = data.get("levels")
    if not (isinstance(levels, list) and len(levels) == 2 and all(isinstance(x, list) for x in levels)):
        return None
    bids = levels[0]
    asks = levels[1]

    bids_px: list[float] = []
    bids_sz: list[float] = []
    for lvl in bids:
        if not isinstance(lvl, dict):
            continue
        px = parse_float(lvl.get("px"))
        sz = parse_float(lvl.get("sz"))
        if px is None or sz is None:
            continue
        bids_px.append(px)
        bids_sz.append(sz)

    asks_px: list[float] = []
    asks_sz: list[float] = []
    for lvl in asks:
        if not isinstance(lvl, dict):
            continue
        px = parse_float(lvl.get("px"))
        sz = parse_float(lvl.get("sz"))
        if px is None or sz is None:
            continue
        asks_px.append(px)
        asks_sz.append(sz)

    best_bid_px = max(bids_px) if bids_px else None
    best_bid_sz = bids_sz[bids_px.index(best_bid_px)] if best_bid_px is not None else None
    best_ask_px = min(asks_px) if asks_px else None
    best_ask_sz = asks_sz[asks_px.index(best_ask_px)] if best_ask_px is not None else None

    return {
        "ts_recv_ns": ts_recv_ns,
        "ts_event_ns": ts_event_ns,
        "time_ms": time_ms,
        "coin": coin,
        "bids_px": bids_px,
        "bids_sz": bids_sz,
        "asks_px": asks_px,
        "asks_sz": asks_sz,
        "best_bid_px": best_bid_px,
        "best_bid_sz": best_bid_sz,
        "best_ask_px": best_ask_px,
        "best_ask_sz": best_ask_sz,
    }


def _normalize_ws_candles(ts_recv_ns: int, payload: dict[str, Any]) -> Iterable[dict[str, Any]]:
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    for c in data:
        if not isinstance(c, dict):
            continue
        t_open_ms = parse_int(c.get("t"))
        t_close_ms = parse_int(c.get("T"))
        ts_event_ns = (t_open_ms * 1_000_000) if t_open_ms is not None else None
        rows.append(
            {
                "ts_recv_ns": ts_recv_ns,
                "ts_event_ns": ts_event_ns,
                "t_open_ms": t_open_ms,
                "t_close_ms": t_close_ms,
                "coin": c.get("s"),
                "interval": c.get("i"),
                "open": parse_float(c.get("o")),
                "high": parse_float(c.get("h")),
                "low": parse_float(c.get("l")),
                "close": parse_float(c.get("c")),
                "volume": parse_float(c.get("v")),
                "n_trades": parse_int(c.get("n")),
            }
        )
    return rows


def _normalize_all_mids(ts_recv_ns: int, mids: dict[str, Any]) -> Iterable[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for coin, mid in mids.items():
        rows.append({"ts_recv_ns": ts_recv_ns, "coin": coin, "mid": parse_float(mid)})
    return rows


def _normalize_info_funding_history(ts_recv_ns: int, resp: list[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for r in resp:
        if not isinstance(r, dict):
            continue
        time_ms = parse_int(r.get("time"))
        ts_event_ns = (time_ms * 1_000_000) if time_ms is not None else None
        rows.append(
            {
                "ts_recv_ns": ts_recv_ns,
                "ts_event_ns": ts_event_ns,
                "time_ms": time_ms,
                "coin": r.get("coin"),
                "funding_rate": parse_float(r.get("fundingRate")),
                "premium": parse_float(r.get("premium")),
            }
        )
    return rows


def _normalize_info_asset_ctxs(ts_recv_ns: int, resp: list[Any]) -> Iterable[dict[str, Any]]:
    """
    metaAndAssetCtxs response: [meta, assetCtxs]
      meta: {"universe":[{"name":...}, ...], ...}
      assetCtxs: list of dicts (aligned by universe index)
    """
    if not (isinstance(resp, list) and len(resp) == 2):
        return []
    meta, ctxs = resp[0], resp[1]
    if not (isinstance(meta, dict) and isinstance(ctxs, list)):
        return []
    universe = meta.get("universe")
    if not isinstance(universe, list):
        return []

    rows: list[dict[str, Any]] = []
    n = min(len(universe), len(ctxs))
    for i in range(n):
        u = universe[i]
        c = ctxs[i]
        if not (isinstance(u, dict) and isinstance(c, dict)):
            continue
        coin = u.get("name")
        impact = c.get("impactPxs")
        impact_pxs: list[float] = []
        if isinstance(impact, list):
            for x in impact:
                fx = parse_float(x)
                if fx is not None:
                    impact_pxs.append(fx)
        rows.append(
            {
                "ts_recv_ns": ts_recv_ns,
                "coin": coin,
                "funding": parse_float(c.get("funding")),
                "open_interest": parse_float(c.get("openInterest")),
                "prev_day_px": parse_float(c.get("prevDayPx")),
                "day_ntl_vlm": parse_float(c.get("dayNtlVlm")),
                "premium": parse_float(c.get("premium")),
                "oracle_px": parse_float(c.get("oraclePx")),
                "mark_px": parse_float(c.get("markPx")),
                "mid_px": parse_float(c.get("midPx")),
                "impact_pxs": impact_pxs,
                "day_base_vlm": parse_float(c.get("dayBaseVlm")),
            }
        )
    return rows


def _write_chunk(out_dir: Path, table: str, chunk_idx: int, rows: list[dict[str, Any]], schema: pa.Schema) -> None:
    if not rows:
        return
    tdir = out_dir / table
    tdir.mkdir(parents=True, exist_ok=True)
    path = tdir / f"part-{chunk_idx:05d}.parquet"
    table_obj = pa.Table.from_pylist(rows, schema=schema)
    pq.write_table(table_obj, path)
    log.info("Wrote %s rows → %s", len(rows), path)


def normalize(raw_root: Path, out_dir: Path, chunk_rows: int) -> None:
    ensure_dir(out_dir)

    trades_buf: list[dict[str, Any]] = []
    l2_buf: list[dict[str, Any]] = []
    candles_buf: list[dict[str, Any]] = []
    mids_buf: list[dict[str, Any]] = []
    funding_buf: list[dict[str, Any]] = []
    asset_ctx_buf: list[dict[str, Any]] = []

    trades_idx = l2_idx = candles_idx = mids_idx = funding_idx = asset_ctx_idx = 0

    trade_s = trade_schema()
    l2_s = l2_book_schema()
    candle_s = candle_schema()
    mids_s = all_mids_schema()
    funding_s = funding_history_schema()
    asset_ctx_s = asset_ctxs_schema()

    for envlp in _iter_raw_envelopes(raw_root):
        ts_recv_ns = parse_int(envlp.get("ts_recv_ns")) or 0
        source = envlp.get("source")
        payload = envlp.get("payload")

        # WS envelopes: payload has {"channel":..., "data":...}
        if source == "ws" and isinstance(payload, dict) and "channel" in payload:
            channel = payload.get("channel")
            if channel == "trades":
                trades_buf.extend(_normalize_ws_trades(ts_recv_ns, payload))
                if len(trades_buf) >= chunk_rows:
                    _write_chunk(out_dir, "trades", trades_idx, trades_buf, trade_s)
                    trades_buf = []
                    trades_idx += 1
            elif channel == "l2Book":
                row = _normalize_ws_l2_book(ts_recv_ns, payload)
                if row:
                    l2_buf.append(row)
                    if len(l2_buf) >= chunk_rows:
                        _write_chunk(out_dir, "l2_book", l2_idx, l2_buf, l2_s)
                        l2_buf = []
                        l2_idx += 1
            elif channel == "candle":
                candles_buf.extend(_normalize_ws_candles(ts_recv_ns, payload))
                if len(candles_buf) >= chunk_rows:
                    _write_chunk(out_dir, "candles", candles_idx, candles_buf, candle_s)
                    candles_buf = []
                    candles_idx += 1
            elif channel == "allMids":
                data = payload.get("data")
                if isinstance(data, dict):
                    mids_buf.extend(_normalize_all_mids(ts_recv_ns, data))
                    if len(mids_buf) >= chunk_rows:
                        _write_chunk(out_dir, "all_mids", mids_idx, mids_buf, mids_s)
                        mids_buf = []
                        mids_idx += 1

        # Info envelopes: payload is {"request":..., "response":...}
        if source == "info" and isinstance(payload, dict):
            req = payload.get("request")
            resp = payload.get("response")
            if isinstance(req, dict) and req.get("type") == "l2Book" and isinstance(resp, dict):
                row = _normalize_ws_l2_book(ts_recv_ns, {"data": resp})
                if row:
                    l2_buf.append(row)
                    if len(l2_buf) >= chunk_rows:
                        _write_chunk(out_dir, "l2_book", l2_idx, l2_buf, l2_s)
                        l2_buf = []
                        l2_idx += 1

            if isinstance(req, dict) and req.get("type") == "candleSnapshot" and isinstance(resp, list):
                # response candle fields are typically strings in the REST response
                coin = (req.get("req") or {}).get("coin") if isinstance(req.get("req"), dict) else None
                interval = (req.get("req") or {}).get("interval") if isinstance(req.get("req"), dict) else None
                for c in resp:
                    if not isinstance(c, dict):
                        continue
                    t_open_ms = parse_int(c.get("t"))
                    t_close_ms = parse_int(c.get("T"))
                    ts_event_ns = (t_open_ms * 1_000_000) if t_open_ms is not None else None
                    candles_buf.append(
                        {
                            "ts_recv_ns": ts_recv_ns,
                            "ts_event_ns": ts_event_ns,
                            "t_open_ms": t_open_ms,
                            "t_close_ms": t_close_ms,
                            "coin": c.get("s") or coin,
                            "interval": c.get("i") or interval,
                            "open": parse_float(c.get("o")),
                            "high": parse_float(c.get("h")),
                            "low": parse_float(c.get("l")),
                            "close": parse_float(c.get("c")),
                            "volume": parse_float(c.get("v")),
                            "n_trades": parse_int(c.get("n")),
                        }
                    )
                if len(candles_buf) >= chunk_rows:
                    _write_chunk(out_dir, "candles", candles_idx, candles_buf, candle_s)
                    candles_buf = []
                    candles_idx += 1

            if isinstance(req, dict) and req.get("type") == "allMids" and isinstance(resp, dict):
                mids_buf.extend(_normalize_all_mids(ts_recv_ns, resp))
                if len(mids_buf) >= chunk_rows:
                    _write_chunk(out_dir, "all_mids", mids_idx, mids_buf, mids_s)
                    mids_buf = []
                    mids_idx += 1

            if isinstance(req, dict) and req.get("type") == "fundingHistory" and isinstance(resp, list):
                funding_buf.extend(_normalize_info_funding_history(ts_recv_ns, resp))  # type: ignore[arg-type]
                if len(funding_buf) >= chunk_rows:
                    _write_chunk(out_dir, "funding_history", funding_idx, funding_buf, funding_s)
                    funding_buf = []
                    funding_idx += 1

            if (
                isinstance(req, dict)
                and req.get("type") in {"metaAndAssetCtxs", "assetCtxs"}
                and isinstance(resp, list)
                and len(resp) == 2
            ):
                asset_ctx_buf.extend(_normalize_info_asset_ctxs(ts_recv_ns, resp))
                if len(asset_ctx_buf) >= chunk_rows:
                    _write_chunk(out_dir, "asset_ctxs", asset_ctx_idx, asset_ctx_buf, asset_ctx_s)
                    asset_ctx_buf = []
                    asset_ctx_idx += 1

    # Flush remaining
    _write_chunk(out_dir, "trades", trades_idx, trades_buf, trade_s)
    _write_chunk(out_dir, "l2_book", l2_idx, l2_buf, l2_s)
    _write_chunk(out_dir, "candles", candles_idx, candles_buf, candle_s)
    _write_chunk(out_dir, "all_mids", mids_idx, mids_buf, mids_s)
    _write_chunk(out_dir, "funding_history", funding_idx, funding_buf, funding_s)
    _write_chunk(out_dir, "asset_ctxs", asset_ctx_idx, asset_ctx_buf, asset_ctx_s)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Normalize Hyperliquid raw capture → Parquet datasets.")
    parser.add_argument("--raw", required=True, help="Raw root (contains ws/ and/or info/).")
    parser.add_argument("--out", required=True, help="Normalized output directory (parquet partition dirs).")
    parser.add_argument("--chunk-rows", type=int, default=200_000, help="Rows per parquet chunk file.")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    normalize(raw_root=Path(args.raw), out_dir=Path(args.out), chunk_rows=args.chunk_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
