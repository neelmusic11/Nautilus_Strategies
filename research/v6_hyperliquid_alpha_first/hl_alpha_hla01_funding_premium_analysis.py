from __future__ import annotations

import argparse
import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from hl_common import ensure_dir


log = logging.getLogger("hl_alpha_hla01")


@dataclass
class Summary:
    coin: str
    interval: str
    n_candles: int
    n_funding: int
    t_start_ms: int | None
    t_end_ms: int | None
    corr_premium_next_ret: float | None
    corr_funding_next_ret: float | None


def _read_parquet_dir(root: Path) -> pd.DataFrame:
    paths = sorted(root.rglob("*.parquet"))
    if not paths:
        return pd.DataFrame()
    tables = [pq.read_table(p) for p in paths]
    return pd.concat([t.to_pandas() for t in tables], ignore_index=True)


def _ms_to_dt(ms: pd.Series) -> pd.Series:
    return pd.to_datetime(ms.astype("int64"), unit="ms", utc=True)


def _format_md_table(df: pd.DataFrame) -> list[str]:
    if df.empty:
        return ["(empty)"]

    headers = list(df.columns)
    rows = [[str(x) for x in r] for r in df.itertuples(index=False, name=None)]

    out: list[str] = []
    out.append("| " + " | ".join(headers) + " |")
    out.append("| " + " | ".join(["---"] * len(headers)) + " |")
    for r in rows:
        out.append("| " + " | ".join(r) + " |")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="HL-A01: funding/premium vs forward returns (evidence-first; not a performance claim)."
    )
    parser.add_argument("--normalized", required=True, help="Normalized root containing candles/ + funding_history/ parquet")
    parser.add_argument("--out", required=True, help="Output directory for analysis artifacts")
    parser.add_argument("--coin", default="BTC")
    parser.add_argument("--interval", default="1m")
    parser.add_argument("--horizon-minutes", type=int, default=60, help="Forward return horizon (minutes)")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])

    args = parser.parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")

    normalized_root = Path(args.normalized)
    out_dir = Path(args.out)
    ensure_dir(out_dir)

    candles = _read_parquet_dir(normalized_root / "candles")
    funding = _read_parquet_dir(normalized_root / "funding_history")

    candles = candles[(candles.get("coin") == args.coin) & (candles.get("interval") == args.interval)].copy()
    funding = funding[funding.get("coin") == args.coin].copy()

    if candles.empty or funding.empty:
        raise SystemExit(
            f"Missing required data (candles={len(candles)}, funding={len(funding)}). "
            "Provide a normalized set containing both candles/ and funding_history/."
        )

    candles["t_open_dt"] = _ms_to_dt(candles["t_open_ms"])
    candles = candles.sort_values("t_open_dt")

    candles["close_fwd"] = candles["close"].shift(-args.horizon_minutes)
    candles["ret_fwd"] = (candles["close_fwd"] / candles["close"]) - 1.0

    funding["time_dt"] = _ms_to_dt(funding["time_ms"])
    funding = funding.sort_values("time_dt")

    aligned = pd.merge_asof(
        funding,
        candles[["t_open_dt", "close", "ret_fwd"]].rename(columns={"t_open_dt": "time_dt"}),
        on="time_dt",
        direction="backward",
        allow_exact_matches=True,
    )

    aligned = aligned.dropna(subset=["ret_fwd"])

    corr_premium = None
    corr_funding = None
    if "premium" in aligned and aligned["premium"].notna().any():
        corr_premium = float(aligned["premium"].corr(aligned["ret_fwd"]))
    if "funding_rate" in aligned and aligned["funding_rate"].notna().any():
        corr_funding = float(aligned["funding_rate"].corr(aligned["ret_fwd"]))

    t_start_ms = int(candles["t_open_ms"].min()) if "t_open_ms" in candles else None
    t_end_ms = int(candles["t_open_ms"].max()) if "t_open_ms" in candles else None

    summary = Summary(
        coin=args.coin,
        interval=args.interval,
        n_candles=int(len(candles)),
        n_funding=int(len(funding)),
        t_start_ms=t_start_ms,
        t_end_ms=t_end_ms,
        corr_premium_next_ret=corr_premium,
        corr_funding_next_ret=corr_funding,
    )

    (out_dir / "summary.json").write_text(json.dumps(asdict(summary), indent=2), encoding="utf-8")

    # Save the aligned panel for traceability.
    aligned_out = aligned[[c for c in ["time_ms", "funding_rate", "premium", "close", "ret_fwd"] if c in aligned.columns]].copy()
    aligned_out.to_csv(out_dir / "aligned.csv", index=False)

    md_lines: list[str] = []
    md_lines.append("# HL-A01 — Funding/Premium vs Forward Returns (Exploratory)")
    md_lines.append("")
    md_lines.append("**Classification:** hypothesis test / exploratory (not a strategy PnL claim).")
    md_lines.append("")
    md_lines.append(f"- Dataset: `{normalized_root}`")
    md_lines.append(f"- Coin: `{args.coin}`")
    md_lines.append(f"- Candle interval: `{args.interval}`")
    md_lines.append(f"- Forward horizon: `{args.horizon_minutes}m`")
    md_lines.append("")

    md_lines.append("## Summary")
    md_lines.append("")
    md_lines.append(f"- n_candles: {len(candles)}")
    md_lines.append(f"- n_funding: {len(funding)}")
    md_lines.append(f"- corr(premium, next_ret): {corr_premium}")
    md_lines.append(f"- corr(funding_rate, next_ret): {corr_funding}")
    md_lines.append("")

    if "premium" in aligned and aligned["premium"].notna().any():
        md_lines.append("## Premium Quintiles → Forward Returns")
        md_lines.append("")
        try:
            tmp = aligned.copy()
            tmp["premium_q"] = pd.qcut(tmp["premium"], 5, duplicates="drop")
            g = (
                tmp.groupby("premium_q", observed=True)["ret_fwd"]
                .agg(["count", "mean", "median"])
                .reset_index()
            )
            g["mean"] = g["mean"].map(lambda x: f"{float(x):.6g}")
            g["median"] = g["median"].map(lambda x: f"{float(x):.6g}")
            md_lines.extend(_format_md_table(g))
        except Exception as e:
            md_lines.append(f"Unable to compute quintiles: {type(e).__name__}: {e}")
        md_lines.append("")

    md_lines.append("## Notes / Limitations")
    md_lines.append("")
    md_lines.append("- Small-sample diagnostic intended to validate ingestion/normalization/QA + basic signal directionality.")
    md_lines.append("- Does not include fees, slippage, latency, funding payment mechanics, liquidation risk, or position sizing.")
    md_lines.append("- For defensible conclusions: require longer history (official S3 archive w/ AWS auth or QA’d vendor data) and strict walk-forward validation.")

    (out_dir / "report.md").write_text(chr(10).join(md_lines) + chr(10), encoding="utf-8")

    log.info("Wrote %s", out_dir / "report.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
