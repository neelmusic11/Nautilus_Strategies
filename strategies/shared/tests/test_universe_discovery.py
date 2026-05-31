"""Tests for strategies.shared.universe_discovery.

All five cases required by T0 of DYNAMIC_UNIVERSE_PLAN_2026-05-18.md.
No real PG connection is needed — _load_candles_s1 and _load_first_bar are
monkeypatched at module level on the universe_discovery module itself.
"""
from __future__ import annotations

import pandas as pd
import pytest

from strategies.shared import universe_discovery as ud


# ── helpers ────────────────────────────────────────────────────────────────


def _stub_load_candles(syms: set[str]):
    """Return a callable that mimics _load_candles_s1 returning (syms, empty_df)."""
    def _fn(dsn: str, db_path_unused: str, max_bars: int):
        return syms, pd.DataFrame()
    return _fn


def _stub_first_bar(first_ns_map: dict[str, int]):
    """Return a callable that mimics _load_first_bar returning {sym: ts_ns}."""
    def _fn(dsn: str, venue: str, timeframe: str):
        return first_ns_map
    return _fn


# ── Test 1: discover_symbols_from_pg returns empty set on ImportError ──────


def test_discover_returns_empty_set_when_sdk_unavailable(monkeypatch):
    """If _load_candles_s1 is None (sdk not installed), return empty set."""
    monkeypatch.setattr(ud, "_load_candles_s1", None)
    result = ud.discover_symbols_from_pg("postgresql://fake/test")
    assert result == set()


# ── Test 2: hard blacklist always removes LUNA / LUNC / USTC ──────────────


def test_discover_removes_hard_blacklist(monkeypatch):
    """LUNA, LUNC, USTC are removed regardless of what PG returns."""
    raw = {"BTC", "ETH", "LUNA", "LUNC", "USTC", "SOL"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    result = ud.discover_symbols_from_pg("postgresql://fake/test")
    assert "LUNA" not in result
    assert "LUNC" not in result
    assert "USTC" not in result
    assert "BTC" in result
    assert "ETH" in result
    assert "SOL" in result


# ── Test 3: filter_by_rc1 with min_history_months=0 is a no-op ───────────


def test_filter_by_rc1_noop_when_months_zero(monkeypatch):
    """filter_by_rc1 with min_history_months=0 returns input unchanged."""
    monkeypatch.setattr(ud, "_load_first_bar", None)  # should not be called
    syms = ["BTC", "ETH", "SOL"]
    result = ud.filter_by_rc1("postgresql://fake/test", syms, min_history_months=0)
    assert result == syms


# ── Test 4: filter_by_rc1 drops new symbols and keeps old ones ────────────


def test_filter_by_rc1_drops_new_keeps_old(monkeypatch):
    """Symbols with first_bar > cutoff (too new) are dropped; old ones kept."""
    import datetime as _dt

    now = _dt.datetime(2026, 5, 18, tzinfo=_dt.timezone.utc)
    # cutoff = 2026-05-18 - 12 months = ~2025-05-18
    # OLD_SYM: first_bar = 2024-01-01 (24 months old) → KEEP
    # NEW_SYM: first_bar = 2025-11-01 (6 months old)  → DROP

    old_ns = int(pd.Timestamp("2024-01-01", tz="UTC").timestamp() * 1e9)
    new_ns = int(pd.Timestamp("2025-11-01", tz="UTC").timestamp() * 1e9)

    monkeypatch.setattr(ud, "_load_first_bar", _stub_first_bar({"OLD_SYM": old_ns, "NEW_SYM": new_ns}))

    result = ud.filter_by_rc1(
        "postgresql://fake/test",
        ["OLD_SYM", "NEW_SYM"],
        min_history_months=12,
        now_dt=now,
    )
    assert "OLD_SYM" in result
    assert "NEW_SYM" not in result


# ── Test 5: filter_by_rc1 returns input unchanged on PG failure ───────────


def test_filter_by_rc1_returns_input_on_pg_failure(monkeypatch):
    """When _load_first_bar raises, return all symbols unchanged (fail-open)."""

    def _bad_load(*args, **kwargs):
        raise RuntimeError("PG connection refused")

    monkeypatch.setattr(ud, "_load_first_bar", _bad_load)
    syms = ["BTC", "ETH", "SOL"]
    result = ud.filter_by_rc1("postgresql://fake/test", syms, min_history_months=12)
    assert result == syms
