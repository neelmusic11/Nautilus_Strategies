"""Tests for strategies.shared.universe_discovery.

All five cases required by T0 of DYNAMIC_UNIVERSE_PLAN_2026-05-18.md.
No real PG connection is needed — _load_candles_s1 and _load_first_bar are
monkeypatched at module level on the universe_discovery module itself.
"""
from __future__ import annotations

import logging
import time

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


def _stub_last_bar(last_ns_map: dict[str, int]):
    """Return a callable that mimics _load_last_bar returning {sym: last_ts_ns}."""
    def _fn(dsn: str, venue: str, timeframe: str):
        return last_ns_map
    return _fn


def _ns_hours_ago(hours: float) -> int:
    return int((time.time() - hours * 3600.0) * 1_000_000_000)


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
    # Recency filter disabled here to keep this test focused on the blacklist.
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=0)
    assert "LUNA" not in result
    assert "LUNC" not in result
    assert "USTC" not in result
    assert "BTC" in result
    assert "ETH" in result
    assert "SOL" in result


# ── Recency filter (drops stale/delisted symbols like TON) ────────────────


def _fresh_map(fresh_syms, hours=1):
    return {s: _ns_hours_ago(hours) for s in fresh_syms}


def test_recency_drops_stale_keeps_fresh(monkeypatch):
    """A single stale/delisted symbol (small share) is dropped; fresh kept."""
    fresh = {"BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "AVAX", "LINK"}
    raw = fresh | {"TON"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    last = _fresh_map(fresh)
    last["TON"] = _ns_hours_ago(24 * 20)  # stale 20 days — the real TON failure
    monkeypatch.setattr(ud, "_load_last_bar", _stub_last_bar(last))
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == fresh
    assert "TON" not in result


def test_recency_drops_symbol_absent_from_map(monkeypatch):
    """A symbol absent from the last-bar map (no recent data) is dropped when the
    overall drop share stays below the proportional fail-open threshold."""
    fresh = {"BTC", "ETH", "SOL", "BNB", "XRP", "ADA"}
    raw = fresh | {"DEADCOIN"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    monkeypatch.setattr(ud, "_load_last_bar", _stub_last_bar(_fresh_map(fresh)))
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == fresh
    assert "DEADCOIN" not in result


def test_recency_proportional_fail_open_on_large_drop(monkeypatch):
    """O-1/O-2: if the filter would drop MORE than the threshold share (the
    realistic partial-backfill-outage shape), keep the WHOLE universe — a
    lagging updater must never silently amputate the traded set."""
    fresh = {"BTC", "ETH"}                       # only 2 fresh …
    stale = {f"S{i}" for i in range(20)}         # … 20 stale (91% drop)
    raw = fresh | stale
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    monkeypatch.setattr(ud, "_load_last_bar", _stub_last_bar(_fresh_map(fresh)))
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == raw   # kept ALL — treated as backfill fault, not delistings


def test_recency_notable_drop_escalates_to_error(monkeypatch, caplog):
    """R2-1: a notable partial-lag drop (>10% but <35%, so the filter still
    applies) is logged at ERROR so an operator sees it; a small drop stays
    WARNING."""
    # 2 stale of 12 = 16.7% → applies (below 35%) AND above 10% → ERROR.
    fresh = {f"F{i}" for i in range(10)}
    stale = {"DEAD1", "DEAD2"}
    raw = fresh | stale
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    monkeypatch.setattr(ud, "_load_last_bar", _stub_last_bar(_fresh_map(fresh)))
    with caplog.at_level(logging.WARNING, logger="strategies.shared.universe_discovery"):
        result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == fresh
    drop_logs = [r for r in caplog.records if "Dropped 2 of 12" in r.message]
    assert drop_logs and all(r.levelno == logging.ERROR for r in drop_logs)


def test_recency_small_drop_stays_warning(monkeypatch, caplog):
    """A small drop (<=10%) — the normal delisting case (~2%) — stays WARNING."""
    fresh = {f"F{i}" for i in range(19)}
    raw = fresh | {"DEAD"}          # 1 of 20 = 5% → WARNING
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    monkeypatch.setattr(ud, "_load_last_bar", _stub_last_bar(_fresh_map(fresh)))
    with caplog.at_level(logging.WARNING, logger="strategies.shared.universe_discovery"):
        result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == fresh
    drop_logs = [r for r in caplog.records if "Dropped 1 of 20" in r.message]
    assert drop_logs and all(r.levelno == logging.WARNING for r in drop_logs)


def test_recency_caps_window_beyond_30_days(monkeypatch):
    """C-1: max_staleness_hours beyond the 30-day loader lookback is CAPPED to
    30 days. Non-vacuous: a symbol at 35 days flips verdict across the cap —
    KEPT under an (un-capped) 45-day window, DROPPED once capped to 30 days. The
    assertion that it is dropped fails if the cap is removed."""
    fresh = {"BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE", "AVAX", "LINK", "DOT"}
    raw = fresh | {"OLD35"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    last = _fresh_map(fresh)
    last["OLD35"] = _ns_hours_ago(24 * 35)  # 35 days old — inside 45d, outside 30d
    monkeypatch.setattr(ud, "_load_last_bar", _stub_last_bar(last))
    # Ask for 45 days (1080h): without the cap OLD35 (35d < 45d) would be KEPT;
    # with the cap → 30d, OLD35 (35d > 30d) is DROPPED. (1/11 ≈ 9% < 35% guard.)
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=1080)
    assert result == fresh
    assert "OLD35" not in result


def test_recency_spot_path(monkeypatch):
    """C-3: the SPOT branch dispatches the 2-arg spot loader and filters."""
    fresh = {"BTC", "ETH", "SOL", "BNB", "XRP", "ADA"}
    raw = fresh | {"DEADSPOT"}
    monkeypatch.setattr(ud, "_load_candles_s1_spot", _stub_load_candles(raw))
    # Spot loader takes (dsn, venue) — 2 args, not 3.
    def _spot_last(dsn, venue):
        return _fresh_map(fresh)
    monkeypatch.setattr(ud, "_load_last_bar_spot", _spot_last)
    result = ud.discover_symbols_from_pg(
        "postgresql://fake/test", account_type="spot", max_staleness_hours=24
    )
    assert result == fresh
    assert "DEADSPOT" not in result


def test_recency_fail_open_when_loader_returns_none(monkeypatch):
    """A loader returning None → None.get raises AttributeError → caught by the
    except → fail open (keep all)."""
    raw = {"BTC", "ETH", "SOL", "BNB"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    monkeypatch.setattr(ud, "_load_last_bar", lambda *a, **k: None)
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == raw


def test_recency_fail_open_on_non_dict_mapping(monkeypatch):
    """C-4 (non-vacuous): a non-dict that HAS .get (a pandas Series) would NOT
    raise — it would silently filter on the wrong structure. The isinstance
    guard must reject it and fail open. Without the guard this returns the
    filtered subset (BNB dropped); with it, the whole set is kept."""
    fresh = {"BTC", "ETH", "SOL"}
    raw = fresh | {"BNB"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    # Series has .get(key, default); BNB is absent → would be dropped (1/4=25%,
    # below the 35% keep-all guard) if the isinstance guard were missing.
    ser = pd.Series({s: _ns_hours_ago(1) for s in fresh})
    monkeypatch.setattr(ud, "_load_last_bar", lambda *a, **k: ser)
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == raw  # guard rejected the non-dict → fail open, not {BTC,ETH,SOL}


def test_recency_disabled_when_zero(monkeypatch):
    """max_staleness_hours=0 disables the filter — stale symbols are kept."""
    raw = {"BTC", "TON"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    # Loader must NOT be consulted when disabled; wire a raiser to prove it.
    def _must_not_call(*a, **k):
        raise AssertionError("last-bar loader called while recency disabled")
    monkeypatch.setattr(ud, "_load_last_bar", _must_not_call)
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=0)
    assert result == {"BTC", "TON"}


def test_recency_fail_open_when_loader_none(monkeypatch):
    """If the last-bar loader is unavailable (sdk missing), keep all symbols."""
    raw = {"BTC", "TON"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    monkeypatch.setattr(ud, "_load_last_bar", None)
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == {"BTC", "TON"}


def test_recency_fail_open_when_loader_raises(monkeypatch):
    """If the recency query errors, keep all symbols (never empty the universe)."""
    raw = {"BTC", "TON"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    def _bad(*a, **k):
        raise RuntimeError("PG down")
    monkeypatch.setattr(ud, "_load_last_bar", _bad)
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == {"BTC", "TON"}


def test_recency_fail_open_when_map_empty(monkeypatch):
    """An empty/broken last-bar map would drop the whole universe — fail open."""
    raw = {"BTC", "ETH"}
    monkeypatch.setattr(ud, "_load_candles_s1", _stub_load_candles(raw))
    monkeypatch.setattr(ud, "_load_last_bar", _stub_last_bar({}))
    result = ud.discover_symbols_from_pg("postgresql://fake/test", max_staleness_hours=24)
    assert result == {"BTC", "ETH"}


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
