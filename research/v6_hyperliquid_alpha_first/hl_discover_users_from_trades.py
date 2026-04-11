from __future__ import annotations

import argparse
import csv
import logging
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import pyarrow.dataset as ds


log = logging.getLogger("hl_discover_users")


@dataclass
class _Agg:
    n_buy: int = 0
    n_sell: int = 0
    notional_buy: float = 0.0
    notional_sell: float = 0.0

    @property
    def n_total(self) -> int:
        return self.n_buy + self.n_sell

    @property
    def notional_total(self) -> float:
        return self.notional_buy + self.notional_sell


def discover(trades_parquet_dir: Path, out_csv: Path, top_n: int, min_trades: int) -> None:
    dataset = ds.dataset(trades_parquet_dir, format="parquet")
    cols = ["buyer", "seller", "px", "sz"]
    scanner = dataset.scanner(columns=cols, batch_size=200_000)

    agg: dict[str, _Agg] = defaultdict(_Agg)

    for batch in scanner.to_batches():
        buyer = batch.column("buyer").to_pylist()
        seller = batch.column("seller").to_pylist()
        px = batch.column("px").to_pylist()
        sz = batch.column("sz").to_pylist()
        for b, s, p, z in zip(buyer, seller, px, sz, strict=False):
            if p is None or z is None:
                continue
            try:
                notional = float(p) * float(z)
            except Exception:
                continue
            if isinstance(b, str) and b.startswith("0x"):
                a = agg[b]
                a.n_buy += 1
                a.notional_buy += abs(notional)
            if isinstance(s, str) and s.startswith("0x"):
                a = agg[s]
                a.n_sell += 1
                a.notional_sell += abs(notional)

    rows = [
        {
            "address": addr,
            "n_trades_buy": a.n_buy,
            "n_trades_sell": a.n_sell,
            "n_trades_total": a.n_total,
            "notional_buy": a.notional_buy,
            "notional_sell": a.notional_sell,
            "notional_total": a.notional_total,
        }
        for addr, a in agg.items()
        if a.n_total >= min_trades
    ]
    rows.sort(key=lambda r: r["notional_total"], reverse=True)
    rows = rows[:top_n]

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "address",
                "n_trades_buy",
                "n_trades_sell",
                "n_trades_total",
                "notional_buy",
                "notional_sell",
                "notional_total",
            ],
        )
        w.writeheader()
        w.writerows(rows)
    log.info("Wrote %d addresses → %s", len(rows), out_csv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Discover active user addresses from normalized trades parquet.")
    parser.add_argument("--trades", required=True, help="Directory: <normalized_root>/trades/")
    parser.add_argument("--out", required=True, help="Output CSV path.")
    parser.add_argument("--top-n", type=int, default=500)
    parser.add_argument("--min-trades", type=int, default=25)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    discover(Path(args.trades), Path(args.out), top_n=args.top_n, min_trades=args.min_trades)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

