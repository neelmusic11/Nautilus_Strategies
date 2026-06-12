"""F-001 — the bridge portfolio_stats writers must UPSERT, not insert-only.

PG Audit 01 RS-001: `_insert_portfolio_stat` / `_insert_portfolio_stats_batch`
in nui_bridge_actor.py were plain INSERTs with no ON CONFLICT, appending rows
forever (the portfolio_stats disk-bomb). Both must now upsert to the latest row
per (strategy_id, stat_name, currency) against the unique key from NT-V3
init/40_portfolio_stats_covering_indexes.sql. This source-level gate catches a
regression to insert-only; the behavioural upsert proof (real postgres) lives in
NT-V3 tests/test_f001_portfolio_stats_upsert.py.
"""
from __future__ import annotations

from pathlib import Path

BRIDGE = (
    Path(__file__).resolve().parents[1]
    / "strategies" / "shared" / "nui_bridge_actor.py"
)


def _method_body(src: str, signature: str) -> str:
    """Return the text of a method from its `def` to the next top-level `def`."""
    i = src.index(signature)
    nxt = src.find("\n    def ", i + len(signature))
    return src[i: nxt if nxt != -1 else len(src)]


def test_both_portfolio_stats_writers_upsert_on_conflict():
    src = BRIDGE.read_text(encoding="utf-8")
    for sig in ("def _insert_portfolio_stat(", "def _insert_portfolio_stats_batch("):
        body = _method_body(src, sig)
        assert "INSERT INTO portfolio_stats" in body, sig
        assert "ON CONFLICT (strategy_id, stat_name, COALESCE(currency, ''))" in body, (
            f"{sig} must upsert on the F-001 unique key, not insert-only "
            f"(portfolio_stats disk-bomb)."
        )
        assert "DO UPDATE SET" in body, sig
        # latest-wins: the updated row carries the new value + a refreshed
        # created_at so the diagnostics latest-value ORDER BY still works.
        assert "stat_value    = EXCLUDED.stat_value" in body or \
               "stat_value = EXCLUDED.stat_value" in body, sig
        assert "created_at" in body and "now()" in body, sig
