from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd


log = logging.getLogger("hl_analyze_vault_details")


def _md_table(df: pd.DataFrame, max_rows: int = 50) -> str:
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


def _latest_env(dir_path: Path) -> dict[str, Any] | None:
    envs: list[dict[str, Any]] = []
    for p in dir_path.glob("vaultDetails_*.json"):
        try:
            envs.append(json.loads(p.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            continue
    if not envs:
        return None
    return max(envs, key=lambda e: int(e.get("ts_recv_ns") or 0))


def _safe_float(x: Any) -> float | None:
    try:
        return float(x)
    except Exception:
        return None


def _safe_int(x: Any) -> int | None:
    try:
        return int(x)
    except Exception:
        return None


def _extract_timeseries_lengths(resp: Any) -> dict[str, Any]:
    """
    vaultDetails responses may include a nested "portfolio" with histories.
    We do not assume schema; we only report presence + lengths for audit.
    """
    if not isinstance(resp, dict):
        return {}
    out: dict[str, Any] = {}
    portfolio = resp.get("portfolio")
    if isinstance(portfolio, dict):
        for k in ["accountValueHistory", "pnlHistory"]:
            v = portfolio.get(k)
            if isinstance(v, list):
                out[f"portfolio_{k}_len"] = len(v)
    return out


def analyze(vault_evidence_root: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []

    for vault_dir in vault_evidence_root.glob("0x*"):
        if not vault_dir.is_dir():
            continue
        env = _latest_env(vault_dir)
        if env is None:
            continue
        payload = env.get("payload") if isinstance(env, dict) else None
        resp = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(resp, dict):
            continue

        followers = resp.get("followers")
        followers_n = len(followers) if isinstance(followers, list) else None

        row = {
            "vault_address": resp.get("vaultAddress") or vault_dir.name,
            "name": resp.get("name"),
            "leader": resp.get("leader"),
            "apr": _safe_float(resp.get("apr")),
            "leader_fraction": _safe_float(resp.get("leaderFraction")),
            "leader_commission": _safe_float(resp.get("leaderCommission")),
            "allow_deposits": resp.get("allowDeposits"),
            "is_closed": resp.get("isClosed"),
            "followers_n": followers_n,
            "max_withdrawable": _safe_float(resp.get("maxWithdrawable")),
            "max_distributable": _safe_float(resp.get("maxDistributable")),
        }
        row.update(_extract_timeseries_lengths(resp))
        rows.append(row)

    df = pd.DataFrame(rows)
    out_csv = out_dir / "vault_details_summary.csv"
    df.to_csv(out_csv, index=False)

    out_md = out_dir / "vault_details_report.md"
    with out_md.open("w", encoding="utf-8") as f:
        f.write("# Hyperliquid Evidence Study — Vault Details (AUTO‑GENERATED)\n\n")
        f.write("This report summarizes fields present in fetched `vaultDetails` responses.\n\n")
        f.write(f"- Vaults analyzed: **{len(df)}**\n")
        f.write(f"- Evidence root: `{vault_evidence_root}`\n\n")
        if not df.empty:
            view = df.copy()
            # Prefer sorting by apr when present
            if "apr" in view.columns:
                view["apr"] = pd.to_numeric(view["apr"], errors="coerce")
                view = view.sort_values("apr", ascending=False)
            f.write("## Vault summary (top 50)\n\n")
            f.write(_md_table(view, max_rows=50))
            f.write("\n\n")
        f.write("## Interpretation policy\n\n")
        f.write("- `apr` is treated as a **reported metric** until independently validated.\n")
        f.write("- Any alpha claim based on vault performance requires:\n")
        f.write("  - reproducible data retrieval logs\n")
        f.write("  - cost modeling (fees/funding)\n")
        f.write("  - forward test confirmation\n")
    log.info("Wrote %s and %s", out_csv, out_md)
    return out_md


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze vaultDetails evidence and generate a report.")
    parser.add_argument("--vault-evidence-root", required=True, help="Path: <raw_root>/info/<env>/evidence_vaults/")
    parser.add_argument("--out", required=True, help="Output directory for report + CSV.")
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    analyze(Path(args.vault_evidence_root), Path(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
