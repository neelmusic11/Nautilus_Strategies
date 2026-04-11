from __future__ import annotations

import argparse
import json
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow.feather as feather
import requests


def _now_ns() -> int:
    return time.time_ns()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def _ensure_dir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)


def _parse_utc_dt(s: str) -> datetime:
    # Accepts e.g. 2026-04-08T18:00:00Z or +00:00
    s2 = s.strip()
    if s2.endswith("Z"):
        s2 = s2[:-1] + "+00:00"
    dt = datetime.fromisoformat(s2)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _coerce_df_dates_utc(df: pd.DataFrame) -> pd.DataFrame:
    if "date" not in df.columns:
        raise ValueError("Expected 'date' column")
    if not pd.api.types.is_datetime64_any_dtype(df["date"]):
        df["date"] = pd.to_datetime(df["date"], utc=True)
    else:
        if getattr(df["date"].dt, "tz", None) is None:
            df["date"] = df["date"].dt.tz_localize("UTC")
        else:
            df["date"] = df["date"].dt.tz_convert("UTC")
    return df


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _finite(x: float) -> bool:
    return not (math.isnan(x) or math.isinf(x))


@dataclass(frozen=True)
class ReconcileSummary:
    coin: str
    interval: str
    start_iso: str
    end_iso: str
    n_freqtrade: int
    n_official: int
    n_intersection: int
    n_missing_in_freqtrade: int
    n_missing_in_official: int
    max_abs_diff_open: float
    max_abs_diff_high: float
    max_abs_diff_low: float
    max_abs_diff_close: float
    max_abs_diff_volume: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "coin": self.coin,
            "interval": self.interval,
            "start_iso": self.start_iso,
            "end_iso": self.end_iso,
            "n_freqtrade": self.n_freqtrade,
            "n_official": self.n_official,
            "n_intersection": self.n_intersection,
            "n_missing_in_freqtrade": self.n_missing_in_freqtrade,
            "n_missing_in_official": self.n_missing_in_official,
            "max_abs_diff_open": self.max_abs_diff_open,
            "max_abs_diff_high": self.max_abs_diff_high,
            "max_abs_diff_low": self.max_abs_diff_low,
            "max_abs_diff_close": self.max_abs_diff_close,
            "max_abs_diff_volume": self.max_abs_diff_volume,
        }


def _post_info(base_url: str, payload: dict[str, Any], timeout_s: float) -> Any:
    url = f"{base_url.rstrip('/')}/info"
    r = requests.post(url, json=payload, timeout=timeout_s)
    r.raise_for_status()
    return r.json()


def _official_candles_to_df(resp: Any) -> pd.DataFrame:
    if not isinstance(resp, list):
        raise ValueError(f"Expected list response, got {type(resp)}")
    rows: list[dict[str, Any]] = []
    for c in resp:
        if not isinstance(c, dict):
            continue
        t = c.get("t")
        if t is None:
            continue
        rows.append(
            {
                "date": pd.to_datetime(int(t), unit="ms", utc=True),
                "open": float(c.get("o")) if c.get("o") is not None else float("nan"),
                "high": float(c.get("h")) if c.get("h") is not None else float("nan"),
                "low": float(c.get("l")) if c.get("l") is not None else float("nan"),
                "close": float(c.get("c")) if c.get("c") is not None else float("nan"),
                "volume": float(c.get("v")) if c.get("v") is not None else float("nan"),
                "n_trades": int(c.get("n")) if c.get("n") is not None else None,
            }
        )
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = _coerce_df_dates_utc(df)
    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    return df


def _abs_max(series: pd.Series) -> float:
    if series.empty:
        return float("nan")
    v = series.abs().max()
    return float(v) if v is not None else float("nan")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Reconcile Freqtrade .feather OHLCV vs official Hyperliquid /info candleSnapshot.")
    ap.add_argument("--feather", required=True, help="Path to Freqtrade OHLCV .feather file")
    ap.add_argument("--coin", required=True, help="Hyperliquid coin symbol, e.g. BTC")
    ap.add_argument("--interval", required=True, help='Hyperliquid interval, e.g. "1m","5m","1h","4h","1d"')
    ap.add_argument("--base-url", default="https://api.hyperliquid.xyz")
    ap.add_argument("--timeout-s", type=float, default=30.0)

    g = ap.add_mutually_exclusive_group(required=False)
    g.add_argument("--start-iso", default=None)
    ap.add_argument("--end-iso", default=None)
    g.add_argument("--last-hours", type=float, default=None, help="If set, uses last N hours from the feather file max timestamp")

    ap.add_argument("--out", required=True, help="Output directory for audit envelope + summary artifacts")
    ap.add_argument("--max-mismatches", type=int, default=10)

    args = ap.parse_args(argv)

    feather_path = Path(args.feather)
    if not feather_path.exists():
        raise SystemExit(f"Feather file not found: {feather_path}")

    out_dir = Path(args.out)
    _ensure_dir(out_dir)

    # Load freqtrade candles
    table = feather.read_table(feather_path)
    df_ft = table.to_pandas()
    df_ft = _coerce_df_dates_utc(df_ft)
    df_ft = df_ft.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)

    if df_ft.empty:
        raise SystemExit("Freqtrade dataset is empty")

    # Determine window
    max_dt = df_ft["date"].max().to_pydatetime()
    if args.last_hours is not None:
        end_dt = max_dt
        start_dt = end_dt - timedelta(hours=float(args.last_hours))
    else:
        if args.start_iso is None:
            end_dt = max_dt
            start_dt = end_dt - timedelta(hours=24)
        else:
            start_dt = _parse_utc_dt(args.start_iso)
            end_dt = _parse_utc_dt(args.end_iso) if args.end_iso else max_dt

    # Filter to window on open time
    df_ft_w = df_ft[(df_ft["date"] >= start_dt) & (df_ft["date"] <= end_dt)].copy()

    # Fetch official candles
    start_ms = _ms(start_dt)
    # include the end minute fully: conservative +1 minute
    end_ms = _ms(end_dt + timedelta(minutes=1))
    req = {"type": "candleSnapshot", "req": {"coin": args.coin, "interval": args.interval, "startTime": start_ms, "endTime": end_ms}}

    resp = _post_info(args.base_url, req, timeout_s=float(args.timeout_s))

    envlp = {
        "ts_recv_ns": _now_ns(),
        "ts_recv_iso": _now_iso(),
        "source": "info",
        "payload": {"request": req, "response": resp},
    }

    ts = envlp["ts_recv_iso"].replace(":", "").replace("-", "").replace(".", "")
    env_path = out_dir / f"candleSnapshot_reconcile_{args.coin}_{args.interval}_{start_ms}_{end_ms}_{ts}.json"
    env_path.write_text(_dump_json(envlp), encoding="utf-8")

    df_off = _official_candles_to_df(resp)
    df_off_w = df_off[(df_off["date"] >= start_dt) & (df_off["date"] <= end_dt)].copy() if not df_off.empty else df_off

    # Compare on timestamp intersection
    df_join = df_ft_w.merge(df_off_w, on="date", how="outer", suffixes=("_ft", "_off"), indicator=True)

    # Add diff columns (NaN when one side missing)
    for col in ["open", "high", "low", "close", "volume"]:
        a = df_join.get(f"{col}_ft")
        b = df_join.get(f"{col}_off")
        if a is None or b is None:
            df_join[f"diff_{col}"] = float("nan")
        else:
            df_join[f"diff_{col}"] = a.astype(float) - b.astype(float)

    missing_in_ft = df_join[df_join["_merge"] == "right_only"]["date"]
    missing_in_off = df_join[df_join["_merge"] == "left_only"]["date"]

    df_both = df_join[df_join["_merge"] == "both"].copy()

    summary = ReconcileSummary(
        coin=args.coin,
        interval=args.interval,
        start_iso=start_dt.isoformat(),
        end_iso=end_dt.isoformat(),
        n_freqtrade=int(df_ft_w.shape[0]),
        n_official=int(df_off_w.shape[0]) if isinstance(df_off_w, pd.DataFrame) else 0,
        n_intersection=int(df_both.shape[0]),
        n_missing_in_freqtrade=int(missing_in_ft.shape[0]),
        n_missing_in_official=int(missing_in_off.shape[0]),
        max_abs_diff_open=_abs_max(df_both["diff_open"]),
        max_abs_diff_high=_abs_max(df_both["diff_high"]),
        max_abs_diff_low=_abs_max(df_both["diff_low"]),
        max_abs_diff_close=_abs_max(df_both["diff_close"]),
        max_abs_diff_volume=_abs_max(df_both["diff_volume"]),
    )

    summary_path = out_dir / f"reconcile_summary_{args.coin}_{args.interval}_{ts}.json"
    summary_path.write_text(_dump_json(summary.to_dict()), encoding="utf-8")

    # Persist mismatch sample (outer join) for audit
    sample_cols = [
        "date",
        "_merge",
        "open_ft",
        "open_off",
        "diff_open",
        "close_ft",
        "close_off",
        "diff_close",
        "volume_ft",
        "volume_off",
        "diff_volume",
    ]
    sample_path = out_dir / f"reconcile_sample_{args.coin}_{args.interval}_{ts}.csv"
    df_join[sample_cols].head(2000).to_csv(sample_path, index=False)

    # Print concise console summary
    print(_dump_json(summary.to_dict()))

    if args.max_mismatches > 0 and not df_both.empty:
        df_both["abs_diff_close"] = df_both["diff_close"].abs()
        top = df_both.sort_values("abs_diff_close", ascending=False).head(int(args.max_mismatches))
        mism = top[["date", "open_ft", "open_off", "close_ft", "close_off", "diff_close", "volume_ft", "volume_off", "diff_volume"]]
        mism_path = out_dir / f"reconcile_top_mismatches_{args.coin}_{args.interval}_{ts}.csv"
        mism.to_csv(mism_path, index=False)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
