"""G1 / K-07 regression — ClientOrderId sequence recovery helper.

Week 1 audit G1 (Development/audits/week1_critical_path/phase3_solutions/
PHASE3_HIGH_GROUPS.md §G1): strategies that mint structured CIDs of shape
``{PREFIX}-{sym}-{seq}`` and keep an in-memory ``_order_seq`` counter
collide with pre-existing orders on container restart because the counter
resets to zero. The fix is a shared helper that rescans the NT cache and
returns the max-seq-per-symbol, for the strategy to seed its counter.

This test locks the helper's contract without pulling in nautilus_trader
(tests run on any box — strategies import the real module in live mode).
``strategy`` and ``order`` are duck-typed fakes.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


# Shared/ lives under Nautilus_Strategies/strategies/shared; make it importable.
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "strategies"))

from shared.seq_recovery import (  # noqa: E402
    prefix_sym_seq_parser,
    recover_max_order_seq,
)


# ── Duck-typed fakes ─────────────────────────────────────────────────────────

class _FakeOrder:
    """Minimal stand-in for NT's Order — only client_order_id is read."""

    def __init__(self, cid: str):
        self.client_order_id = cid

    def __repr__(self):  # pragma: no cover - debug aid
        return f"_FakeOrder({self.client_order_id!r})"


class _FakeCache:
    """Stand-in for strategy.cache — only .orders(strategy_id=...) is called."""

    def __init__(self, orders: list[_FakeOrder]):
        self._orders = orders
        self.last_strategy_id = None

    def orders(self, *, strategy_id):
        self.last_strategy_id = strategy_id
        return list(self._orders)


def _fake_strategy(cids: list[str], strategy_id: str = "STRAT-1"):
    return SimpleNamespace(
        id=strategy_id,
        cache=_FakeCache([_FakeOrder(c) for c in cids]),
    )


# ── recover_max_order_seq ────────────────────────────────────────────────────

def test_empty_cache_returns_empty_dict():
    strat = _fake_strategy([])
    out = recover_max_order_seq(strat, prefix_sym_seq_parser("V12-LENTRY"))
    assert out == {}


def test_single_match_returns_that_seq():
    strat = _fake_strategy(["V12-LENTRY-BTCUSDT-7"])
    out = recover_max_order_seq(strat, prefix_sym_seq_parser("V12-LENTRY"))
    assert out == {"BTCUSDT": 7}


def test_max_wins_across_duplicates_per_symbol():
    strat = _fake_strategy([
        "V12-LENTRY-BTCUSDT-3",
        "V12-LENTRY-BTCUSDT-11",
        "V12-LENTRY-BTCUSDT-5",
    ])
    out = recover_max_order_seq(strat, prefix_sym_seq_parser("V12-LENTRY"))
    assert out == {"BTCUSDT": 11}


def test_independent_sequences_per_symbol():
    strat = _fake_strategy([
        "V12-LENTRY-BTCUSDT-8",
        "V12-LENTRY-ETHUSDT-2",
        "V12-LENTRY-BTCUSDT-3",
    ])
    out = recover_max_order_seq(strat, prefix_sym_seq_parser("V12-LENTRY"))
    assert out == {"BTCUSDT": 8, "ETHUSDT": 2}


def test_multiple_prefixes_share_namespace():
    strat = _fake_strategy([
        "V12-LENTRY-BTCUSDT-4",
        "V12-SENTRY-BTCUSDT-9",
        "V12-LENTRY-ETHUSDT-2",
    ])
    parse = prefix_sym_seq_parser("V12-LENTRY", "V12-SENTRY")
    out = recover_max_order_seq(strat, parse)
    assert out == {"BTCUSDT": 9, "ETHUSDT": 2}


def test_non_matching_prefixes_ignored():
    strat = _fake_strategy([
        "V12-LENTRY-BTCUSDT-4",
        "V12-STOP-BTCUSDT-99",        # different prefix, different seq namespace
        "ATV11-BTCUSDT-7-LONG",       # different strategy's schema entirely
        "random-nonsense",
    ])
    out = recover_max_order_seq(strat, prefix_sym_seq_parser("V12-LENTRY"))
    assert out == {"BTCUSDT": 4}


def test_parser_returning_none_skips_order():
    strat = _fake_strategy(["whatever-1", "skip-me-2", "good-BTC-5"])

    def custom(cid: str):
        if cid.startswith("good-"):
            # sym=BTC, seq=5
            _, sym, seq = cid.split("-", 2)
            return sym, int(seq)
        return None

    out = recover_max_order_seq(strat, custom)
    assert out == {"BTC": 5}


def test_strategy_id_is_passed_to_cache_orders():
    strat = _fake_strategy(["V12-LENTRY-BTCUSDT-1"], strategy_id="MY-STRAT-X")
    recover_max_order_seq(strat, prefix_sym_seq_parser("V12-LENTRY"))
    assert strat.cache.last_strategy_id == "MY-STRAT-X"


# ── prefix_sym_seq_parser edge cases ─────────────────────────────────────────

def test_parser_rejects_cid_without_seq_suffix():
    parse = prefix_sym_seq_parser("V12-LENTRY")
    assert parse("V12-LENTRY-BTCUSDT") is None         # no trailing seq
    assert parse("V12-LENTRY-") is None                # empty tail


def test_parser_rejects_non_integer_seq():
    parse = prefix_sym_seq_parser("V12-LENTRY")
    assert parse("V12-LENTRY-BTCUSDT-abc") is None


def test_parser_rejects_prefix_mismatch():
    parse = prefix_sym_seq_parser("V12-LENTRY")
    assert parse("V12-SENTRY-BTCUSDT-1") is None
    assert parse("V12-LENTRYX-BTCUSDT-1") is None      # prefix-substring must not false-match


def test_parser_accepts_zero_seq():
    parse = prefix_sym_seq_parser("V12-LENTRY")
    assert parse("V12-LENTRY-BTCUSDT-0") == ("BTCUSDT", 0)


def test_parser_handles_large_seq():
    parse = prefix_sym_seq_parser("V12-LENTRY")
    big = 10**9 + 7
    assert parse(f"V12-LENTRY-BTCUSDT-{big}") == ("BTCUSDT", big)


def test_longest_prefix_first_wins_on_overlap():
    """Register longest prefix first so V12-LENTRY doesn't swallow V12-LENTRYX."""
    parse = prefix_sym_seq_parser("V12-LENTRYX", "V12-LENTRY")
    assert parse("V12-LENTRYX-BTCUSDT-5") == ("BTCUSDT", 5)
    assert parse("V12-LENTRY-BTCUSDT-3") == ("BTCUSDT", 3)


# ── integration: helper + parser together on realistic CID corpus ────────────

def test_realistic_v12_corpus():
    """Mirror of S1 V1.2 production CIDs — two entry directions, two symbols."""
    cids = [
        "V12-LENTRY-BTCUSDT-1",
        "V12-LENTRY-BTCUSDT-2",
        "V12-SENTRY-BTCUSDT-3",   # seq continues across L/S
        "V12-LENTRY-ETHUSDT-1",
        "V12-SENTRY-ETHUSDT-4",
        "V12-STOP-BTCUSDT-999",   # separate SL namespace — must be ignored
        "random-nt-auto-abc123",  # NT-auto CID — must be ignored
    ]
    strat = _fake_strategy(cids)
    out = recover_max_order_seq(
        strat,
        prefix_sym_seq_parser("V12-LENTRY", "V12-SENTRY"),
    )
    assert out == {"BTCUSDT": 3, "ETHUSDT": 4}
    # Caller seeds: _order_seq[sym] = max_seq + 1
    next_counters = {sym: s + 1 for sym, s in out.items()}
    assert next_counters == {"BTCUSDT": 4, "ETHUSDT": 5}
