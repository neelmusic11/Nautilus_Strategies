from __future__ import annotations

import argparse
import json
import logging
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from hl_common import ensure_dir
from hl_schema import QAFinding


log = logging.getLogger("hl_qa")


def _parquet_paths(root: Path, table: str) -> list[Path]:
    tdir = root / table
    if not tdir.exists():
        return []
    return sorted(tdir.rglob("*.parquet"))


def _qa_trades(paths: list[Path], max_rows: int | None) -> list[QAFinding]:
    if not paths:
        return [QAFinding(check="trades.present", ok=False, details={"reason": "no parquet files"})]

    n = 0
    neg_px = 0
    neg_sz = 0
    null_time = 0
    dup_keys = 0
    seen: set[tuple[Any, Any, Any]] = set()
    last_time_by_coin: dict[str, int] = {}
    non_monotonic = 0

    for path in paths:
        pf = pq.ParquetFile(path)
        for batch in pf.iter_batches(batch_size=50_000):
            df = batch.to_pandas()
            n += len(df)
            neg_px += int((df["px"] <= 0).sum()) if "px" in df else 0
            neg_sz += int((df["sz"] <= 0).sum()) if "sz" in df else 0
            null_time += int(df["time_ms"].isna().sum()) if "time_ms" in df else 0

            if {"coin", "time_ms", "tid"}.issubset(df.columns):
                for coin, time_ms, tid in zip(df["coin"], df["time_ms"], df["tid"], strict=False):
                    if max_rows is not None and len(seen) >= max_rows:
                        break
                    key = (coin, time_ms, tid)
                    if key in seen:
                        dup_keys += 1
                    else:
                        seen.add(key)

                    if isinstance(coin, str) and time_ms is not None:
                        t = int(time_ms)
                        last = last_time_by_coin.get(coin)
                        if last is not None and t < last:
                            non_monotonic += 1
                        last_time_by_coin[coin] = t

            if max_rows is not None and n >= max_rows:
                break
        if max_rows is not None and n >= max_rows:
            break

    return [
        QAFinding(check="trades.present", ok=True, details={"files": len(paths)}),
        QAFinding(check="trades.non_negative_px", ok=(neg_px == 0), details={"violations": neg_px, "rows_scanned": n}),
        QAFinding(check="trades.non_negative_sz", ok=(neg_sz == 0), details={"violations": neg_sz, "rows_scanned": n}),
        QAFinding(check="trades.time_non_null", ok=(null_time == 0), details={"null_time_ms": null_time, "rows_scanned": n}),
        QAFinding(check="trades.duplicate_keys", ok=(dup_keys == 0), details={"dups": dup_keys, "keys_scanned": len(seen), "limit": max_rows}),
        QAFinding(check="trades.monotonic_by_coin", ok=(non_monotonic == 0), details={"violations": non_monotonic, "coins": len(last_time_by_coin)}),
    ]


def _is_desc(xs: list[float]) -> bool:
    return all(xs[i] >= xs[i + 1] for i in range(len(xs) - 1))


def _is_asc(xs: list[float]) -> bool:
    return all(xs[i] <= xs[i + 1] for i in range(len(xs) - 1))


def _qa_l2_book(paths: list[Path], max_rows: int | None) -> list[QAFinding]:
    if not paths:
        return [QAFinding(check="l2_book.present", ok=False, details={"reason": "no parquet files"})]

    n = 0
    crossed = 0
    bad_sort = 0
    bad_sizes = 0

    for path in paths:
        pf = pq.ParquetFile(path)
        for batch in pf.iter_batches(batch_size=10_000):
            df = batch.to_pandas()
            n += len(df)
            for best_bid, best_ask, bids_px, asks_px, bids_sz, asks_sz in zip(
                df.get("best_bid_px", []),
                df.get("best_ask_px", []),
                df.get("bids_px", []),
                df.get("asks_px", []),
                df.get("bids_sz", []),
                df.get("asks_sz", []),
                strict=False,
            ):
                if best_bid is not None and best_ask is not None and best_bid >= best_ask:
                    crossed += 1
                if isinstance(bids_px, list) and bids_px and not _is_desc([float(x) for x in bids_px]):
                    bad_sort += 1
                if isinstance(asks_px, list) and asks_px and not _is_asc([float(x) for x in asks_px]):
                    bad_sort += 1
                if isinstance(bids_sz, list) and any(float(x) < 0 for x in bids_sz):
                    bad_sizes += 1
                if isinstance(asks_sz, list) and any(float(x) < 0 for x in asks_sz):
                    bad_sizes += 1

            if max_rows is not None and n >= max_rows:
                break
        if max_rows is not None and n >= max_rows:
            break

    return [
        QAFinding(check="l2_book.present", ok=True, details={"files": len(paths)}),
        QAFinding(check="l2_book.not_crossed", ok=(crossed == 0), details={"violations": crossed, "rows_scanned": n}),
        QAFinding(check="l2_book.sorted_levels", ok=(bad_sort == 0), details={"violations": bad_sort, "rows_scanned": n}),
        QAFinding(check="l2_book.non_negative_sizes", ok=(bad_sizes == 0), details={"violations": bad_sizes, "rows_scanned": n}),
    ]


def _qa_candles(paths: list[Path], max_rows: int | None) -> list[QAFinding]:
    if not paths:
        return [QAFinding(check="candles.present", ok=False, details={"reason": "no parquet files"})]

    n = 0
    bad_ohlc = 0
    bad_time = 0
    bad_vol = 0
    dup_keys = 0
    seen: set[tuple[Any, Any, Any]] = set()
    last_time_by_key: dict[tuple[str, str], int] = {}
    non_monotonic = 0

    for path in paths:
        pf = pq.ParquetFile(path)
        for batch in pf.iter_batches(batch_size=50_000):
            df = batch.to_pandas()
            n += len(df)
            for o, h, l, c, v, t0, t1 in zip(
                df.get("open", []),
                df.get("high", []),
                df.get("low", []),
                df.get("close", []),
                df.get("volume", []),
                df.get("t_open_ms", []),
                df.get("t_close_ms", []),
                strict=False,
            ):
                if t0 is not None and t1 is not None and int(t0) >= int(t1):
                    bad_time += 1
                if v is not None and float(v) < 0:
                    bad_vol += 1
                if None not in (o, h, l, c):
                    oo = float(o)
                    hh = float(h)
                    ll = float(l)
                    cc = float(c)
                    if not (ll <= min(oo, cc) and hh >= max(oo, cc) and ll <= hh):
                        bad_ohlc += 1

            if {"coin", "interval", "t_open_ms"}.issubset(df.columns):
                for coin, interval, t_open_ms in zip(df["coin"], df["interval"], df["t_open_ms"], strict=False):
                    if max_rows is not None and len(seen) >= max_rows:
                        break
                    key = (coin, interval, t_open_ms)
                    if key in seen:
                        dup_keys += 1
                    else:
                        seen.add(key)

                    if isinstance(coin, str) and isinstance(interval, str) and t_open_ms is not None:
                        t = int(t_open_ms)
                        k = (coin, interval)
                        last = last_time_by_key.get(k)
                        if last is not None and t < last:
                            non_monotonic += 1
                        last_time_by_key[k] = t

            if max_rows is not None and n >= max_rows:
                break
        if max_rows is not None and n >= max_rows:
            break

    return [
        QAFinding(check="candles.present", ok=True, details={"files": len(paths)}),
        QAFinding(check="candles.ohlc_invariants", ok=(bad_ohlc == 0), details={"violations": bad_ohlc, "rows_scanned": n}),
        QAFinding(check="candles.time_invariants", ok=(bad_time == 0), details={"violations": bad_time, "rows_scanned": n}),
        QAFinding(check="candles.non_negative_volume", ok=(bad_vol == 0), details={"violations": bad_vol, "rows_scanned": n}),
        QAFinding(check="candles.duplicate_keys", ok=(dup_keys == 0), details={"dups": dup_keys, "keys_scanned": len(seen), "limit": max_rows}),
        QAFinding(check="candles.monotonic_by_coin_interval", ok=(non_monotonic == 0), details={"violations": non_monotonic, "series": len(last_time_by_key)}),
    ]



def _qa_all_mids(paths: list[Path], max_rows: int | None) -> list[QAFinding]:
    if not paths:
        return [QAFinding(check="all_mids.present", ok=False, details={"reason": "no parquet files"})]

    n = 0
    bad_mid = 0
    for path in paths:
        pf = pq.ParquetFile(path)
        for batch in pf.iter_batches(batch_size=200_000):
            df = batch.to_pandas()
            n += len(df)
            if "mid" in df:
                bad_mid += int((df["mid"] <= 0).sum())
            if max_rows is not None and n >= max_rows:
                break
        if max_rows is not None and n >= max_rows:
            break

    return [
        QAFinding(check="all_mids.present", ok=True, details={"files": len(paths)}),
        QAFinding(check="all_mids.positive", ok=(bad_mid == 0), details={"violations": bad_mid, "rows_scanned": n}),
    ]


def _qa_funding_history(paths: list[Path], max_rows: int | None) -> list[QAFinding]:
    if not paths:
        return [QAFinding(check="funding_history.present", ok=False, details={"reason": "no parquet files"})]

    n = 0
    null_time = 0
    dup_keys = 0
    seen: set[tuple[Any, Any]] = set()
    last_time_by_coin: dict[str, int] = {}
    non_monotonic = 0
    null_rate = 0

    for path in paths:
        pf = pq.ParquetFile(path)
        for batch in pf.iter_batches(batch_size=50_000):
            df = batch.to_pandas()
            n += len(df)
            if "time_ms" in df:
                null_time += int(df["time_ms"].isna().sum())
            if "funding_rate" in df:
                null_rate += int(df["funding_rate"].isna().sum())

            if {"coin", "time_ms"}.issubset(df.columns):
                for coin, time_ms in zip(df["coin"], df["time_ms"], strict=False):
                    if max_rows is not None and len(seen) >= max_rows:
                        break
                    key = (coin, time_ms)
                    if key in seen:
                        dup_keys += 1
                    else:
                        seen.add(key)
                    if isinstance(coin, str) and time_ms is not None:
                        t = int(time_ms)
                        last = last_time_by_coin.get(coin)
                        if last is not None and t < last:
                            non_monotonic += 1
                        last_time_by_coin[coin] = t

            if max_rows is not None and n >= max_rows:
                break
        if max_rows is not None and n >= max_rows:
            break

    return [
        QAFinding(check="funding_history.present", ok=True, details={"files": len(paths)}),
        QAFinding(
            check="funding_history.time_non_null",
            ok=(null_time == 0),
            details={"null_time_ms": null_time, "rows_scanned": n},
        ),
        QAFinding(
            check="funding_history.funding_rate_non_null",
            ok=(null_rate == 0),
            details={"null_funding_rate": null_rate, "rows_scanned": n},
        ),
        QAFinding(
            check="funding_history.duplicate_keys",
            ok=(dup_keys == 0),
            details={"dups": dup_keys, "keys_scanned": len(seen), "limit": max_rows},
        ),
        QAFinding(
            check="funding_history.monotonic_by_coin",
            ok=(non_monotonic == 0),
            details={"violations": non_monotonic, "coins": len(last_time_by_coin)},
        ),
    ]


def _qa_asset_ctxs(paths: list[Path], max_rows: int | None) -> list[QAFinding]:
    if not paths:
        return [QAFinding(check="asset_ctxs.present", ok=False, details={"reason": "no parquet files"})]

    n = 0
    bad_mark = 0
    bad_oracle = 0
    bad_mid = 0
    neg_oi = 0
    bad_impact = 0

    for path in paths:
        pf = pq.ParquetFile(path)
        for batch in pf.iter_batches(batch_size=50_000):
            df = batch.to_pandas()
            n += len(df)
            for mark_px, oracle_px, mid_px, open_interest, impact_pxs in zip(
                df.get("mark_px", []),
                df.get("oracle_px", []),
                df.get("mid_px", []),
                df.get("open_interest", []),
                df.get("impact_pxs", []),
                strict=False,
            ):
                if mark_px is not None and float(mark_px) <= 0:
                    bad_mark += 1
                if oracle_px is not None and float(oracle_px) <= 0:
                    bad_oracle += 1
                if mid_px is not None and float(mid_px) <= 0:
                    bad_mid += 1
                if open_interest is not None and float(open_interest) < 0:
                    neg_oi += 1
                if isinstance(impact_pxs, list) and impact_pxs:
                    if len(impact_pxs) != 2:
                        bad_impact += 1
                    elif any(float(x) <= 0 for x in impact_pxs):
                        bad_impact += 1

            if max_rows is not None and n >= max_rows:
                break
        if max_rows is not None and n >= max_rows:
            break

    return [
        QAFinding(check="asset_ctxs.present", ok=True, details={"files": len(paths)}),
        QAFinding(check="asset_ctxs.mark_px_positive", ok=(bad_mark == 0), details={"violations": bad_mark, "rows_scanned": n}),
        QAFinding(
            check="asset_ctxs.oracle_px_positive", ok=(bad_oracle == 0), details={"violations": bad_oracle, "rows_scanned": n}
        ),
        QAFinding(check="asset_ctxs.mid_px_positive", ok=(bad_mid == 0), details={"violations": bad_mid, "rows_scanned": n}),
        QAFinding(check="asset_ctxs.open_interest_non_negative", ok=(neg_oi == 0), details={"violations": neg_oi, "rows_scanned": n}),
        QAFinding(check="asset_ctxs.impact_pxs_shape", ok=(bad_impact == 0), details={"violations": bad_impact, "rows_scanned": n}),
    ]


def run_qa(
    normalized_root: Path,
    out_dir: Path,
    max_rows: int | None,
    strict: bool,
    tables: list[str] | None,
) -> int:
    ensure_dir(out_dir)

    supported = ["trades", "l2_book", "candles", "all_mids", "funding_history", "asset_ctxs"]
    tables_to_check = tables or supported
    unknown = sorted(set(tables_to_check) - set(supported))
    if unknown:
        raise SystemExit(f"Unsupported --tables entries: {unknown}. Supported: {supported}")

    findings: list[QAFinding] = []
    if "trades" in tables_to_check:
        findings.extend(_qa_trades(_parquet_paths(normalized_root, "trades"), max_rows=max_rows))
    if "l2_book" in tables_to_check:
        findings.extend(_qa_l2_book(_parquet_paths(normalized_root, "l2_book"), max_rows=max_rows))
    if "candles" in tables_to_check:
        findings.extend(_qa_candles(_parquet_paths(normalized_root, "candles"), max_rows=max_rows))
    if "all_mids" in tables_to_check:
        findings.extend(_qa_all_mids(_parquet_paths(normalized_root, "all_mids"), max_rows=max_rows))
    if "funding_history" in tables_to_check:
        findings.extend(_qa_funding_history(_parquet_paths(normalized_root, "funding_history"), max_rows=max_rows))
    if "asset_ctxs" in tables_to_check:
        findings.extend(_qa_asset_ctxs(_parquet_paths(normalized_root, "asset_ctxs"), max_rows=max_rows))

    ok = all(f.ok for f in findings)
    report = {
        "ok": ok,
        "normalized_root": str(normalized_root),
        "tables": tables_to_check,
        "max_rows": max_rows,
        "findings": [asdict(f) for f in findings],
    }
    out_path = out_dir / "qa_report.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("QA report: %s (ok=%s)", out_path, ok)
    return 0 if (ok or not strict) else 1



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run QA gates on normalized Hyperliquid datasets.")
    parser.add_argument("--normalized", required=True, help="Normalized root (parquet directories).")
    parser.add_argument("--out", required=True, help="Output directory for QA report.")
    parser.add_argument("--tables", default=None, help="Comma-separated subset of tables to QA (default: all)")
    parser.add_argument("--max-rows", type=int, default=None, help="Limit rows scanned per table (for quick checks).")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any QA check fails.")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    tables = [t.strip() for t in args.tables.split(',') if t.strip()] if args.tables else None
    return run_qa(Path(args.normalized), Path(args.out), max_rows=args.max_rows, strict=args.strict, tables=tables)


if __name__ == "__main__":
    raise SystemExit(main())
