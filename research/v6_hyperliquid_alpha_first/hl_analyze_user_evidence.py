from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler


log = logging.getLogger("hl_analyze_user_evidence")


def _md_table(df: pd.DataFrame, max_rows: int = 50) -> str:
    """
    Minimal Markdown table renderer (avoids optional pandas 'tabulate' dependency).
    """
    view = df.head(max_rows).copy()
    cols = list(view.columns)
    lines: list[str] = []
    lines.append("| " + " | ".join(cols) + " |")
    lines.append("|" + "|".join(["---"] * len(cols)) + "|")
    for _, r in view.iterrows():
        vals: list[str] = []
        for v in r.tolist():
            if v is None:
                vals.append("")
            elif isinstance(v, float):
                if np.isnan(v):
                    vals.append("")
                else:
                    vals.append(f"{v:.6g}")
            else:
                vals.append(str(v))
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


def _load_envelopes(evidence_root: Path) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """
    Returns: addr -> typ -> list[envelope]
    """
    by_addr: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for addr_dir in evidence_root.glob("0x*"):
        if not addr_dir.is_dir():
            continue
        addr = addr_dir.name
        by_type: dict[str, list[dict[str, Any]]] = {}
        for p in addr_dir.glob("*.json"):
            try:
                env = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            payload = env.get("payload") if isinstance(env, dict) else None
            req = payload.get("request") if isinstance(payload, dict) else None
            typ = req.get("type") if isinstance(req, dict) else None
            if not isinstance(typ, str):
                continue
            by_type.setdefault(typ, []).append(env)
        by_addr[addr] = by_type
    return by_addr


def _latest_response(envs: list[dict[str, Any]]) -> Any | None:
    if not envs:
        return None
    # Envelope has ts_recv_ns; pick max
    best = max(envs, key=lambda e: int(e.get("ts_recv_ns") or 0))
    payload = best.get("payload") if isinstance(best, dict) else None
    if not isinstance(payload, dict):
        return None
    return payload.get("response")


def _safe_float(x: Any) -> float | None:
    if x is None:
        return None
    try:
        return float(x)
    except Exception:
        return None


def _safe_int(x: Any) -> int | None:
    if x is None:
        return None
    try:
        return int(x)
    except Exception:
        return None


def _extract_user_state_features(resp: Any) -> dict[str, Any]:
    if not isinstance(resp, dict):
        return {}
    # Some endpoints return the clearinghouse state directly (type=clearinghouseState),
    # while others may nest it under "clearinghouseState".
    ch = resp.get("clearinghouseState") if isinstance(resp.get("clearinghouseState"), dict) else resp
    if not isinstance(ch, dict):
        return {}
    ms = ch.get("marginSummary") if isinstance(ch.get("marginSummary"), dict) else {}
    cms = ch.get("crossMarginSummary") if isinstance(ch.get("crossMarginSummary"), dict) else {}
    feats: dict[str, Any] = {}
    feats["account_value"] = _safe_float(ms.get("accountValue"))
    feats["total_ntl_pos"] = _safe_float(ms.get("totalNtlPos"))
    feats["total_margin_used"] = _safe_float(ms.get("totalMarginUsed"))
    feats["withdrawable"] = _safe_float(ch.get("withdrawable"))
    feats["cross_account_value"] = _safe_float(cms.get("accountValue"))
    feats["n_asset_positions"] = len(ch.get("assetPositions") or []) if isinstance(ch.get("assetPositions"), list) else 0
    return feats


def _extract_fills_features(resp: Any) -> dict[str, Any]:
    if not isinstance(resp, list):
        return {}
    n = 0
    n_crossed = 0
    notional = 0.0
    closed_pnl = 0.0
    fee = 0.0
    for f in resp:
        if not isinstance(f, dict):
            continue
        n += 1
        if bool(f.get("crossed")):
            n_crossed += 1
        p = _safe_float(f.get("px"))
        s = _safe_float(f.get("sz"))
        if p is not None and s is not None:
            notional += abs(p * s)
        cp = _safe_float(f.get("closedPnl"))
        if cp is not None:
            closed_pnl += cp
        ff = _safe_float(f.get("fee"))
        if ff is not None:
            fee += ff
    return {
        "fills_n": n,
        "fills_crossed_frac": (n_crossed / n) if n else None,
        "fills_notional_sum": notional if n else None,
        "fills_closed_pnl_sum": closed_pnl if n else None,
        "fills_fee_sum": fee if n else None,
    }


def _extract_vault_equities_features(resp: Any) -> dict[str, Any]:
    if not isinstance(resp, list):
        return {}
    n = 0
    eq = 0.0
    for r in resp:
        if not isinstance(r, dict):
            continue
        n += 1
        e = _safe_float(r.get("equity"))
        if e is not None:
            eq += e
    return {"vaults_n": n, "vaults_equity_sum": eq if n else None}


def analyze(evidence_root: Path, out_dir: Path, k: int) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    by_addr = _load_envelopes(evidence_root)

    rows: list[dict[str, Any]] = []
    for addr, by_type in by_addr.items():
        row: dict[str, Any] = {"address": addr}
        # Official perps account summary type is "clearinghouseState" (legacy alias: userState)
        state_envs = by_type.get("clearinghouseState") or by_type.get("userState") or []
        row.update(_extract_user_state_features(_latest_response(state_envs)))
        row.update(_extract_fills_features(_latest_response(by_type.get("userFillsByTime", []))))
        row.update(_extract_vault_equities_features(_latest_response(by_type.get("userVaultEquities", []))))
        rows.append(row)

    df = pd.DataFrame(rows).set_index("address")
    feature_cols = [c for c in df.columns if c not in {"address"}]
    df_num = df[feature_cols].copy()
    df_num = df_num.replace([np.inf, -np.inf], np.nan).fillna(0.0)

    if df_num.empty:
        raise RuntimeError("No evidence rows loaded. Did you run hl_fetch_user_evidence.py?")

    scaler = StandardScaler()
    x = scaler.fit_transform(df_num.values)
    km = KMeans(n_clusters=min(k, len(df_num)), n_init="auto", random_state=42)
    labels = km.fit_predict(x)
    df["cluster"] = labels

    out_csv = out_dir / "user_features.csv"
    df.reset_index().to_csv(out_csv, index=False)

    # Markdown summary
    out_md = out_dir / "user_evidence_report.md"
    with out_md.open("w", encoding="utf-8") as f:
        f.write("# Hyperliquid Evidence Study — User Behavior (AUTO‑GENERATED)\n\n")
        f.write("This report is **evidence-only**: it summarizes observable behavior from public `/info` responses.\n\n")
        f.write("## Dataset\n\n")
        f.write(f"- Evidence root: `{evidence_root}`\n")
        f.write(f"- Users analyzed: **{len(df)}**\n")
        f.write(f"- Clusters: **{df['cluster'].nunique()}** (k={k})\n\n")
        f.write("## Top users (by notional in fetched fills window)\n\n")
        if "fills_notional_sum" in df.columns:
            top = df.sort_values("fills_notional_sum", ascending=False).head(25)
            f.write(
                _md_table(
                    top[["cluster", "fills_notional_sum", "fills_crossed_frac", "fills_closed_pnl_sum", "fills_fee_sum"]].reset_index(),
                    max_rows=25,
                )
            )
            f.write("\n\n")
        f.write("## Cluster centroids (feature means)\n\n")
        centroids = df.groupby("cluster")[feature_cols].mean(numeric_only=True).reset_index()
        f.write(_md_table(centroids, max_rows=50))
        f.write("\n\n")
        f.write("## Interpretation policy\n\n")
        f.write("- Cluster labels are **not** strategy labels.\n")
        f.write("- Any mapping from a behavior cluster to a strategy class must be marked **Hypothesis** and requires follow-up validation.\n")
        f.write("- If return series cannot be verified (vault APR/PNL history or reconstructed equity), conclude **Insufficient evidence to conclude**.\n")
    log.info("Wrote %s and %s", out_csv, out_md)
    return out_md


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze fetched /info evidence for users and cluster behaviors.")
    parser.add_argument("--evidence-root", required=True, help="Path: <raw_root>/info/<env>/evidence/")
    parser.add_argument("--out", required=True, help="Output directory for report + features CSV.")
    parser.add_argument("--k", type=int, default=6, help="Number of clusters for KMeans.")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    analyze(Path(args.evidence_root), Path(args.out), k=args.k)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
