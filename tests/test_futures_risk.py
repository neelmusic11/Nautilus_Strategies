"""Regression coverage for G8 / F16.4 — margin_ratio_ok() contract.

The helper is the only thing between a signal-strength-sized entry and
a liquidation cascade when multiple positions move adversely together.
These tests lock in every branch of the contract documented in
``strategies/shared/futures_risk.py``.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from strategies.shared.futures_risk import margin_ratio_ok  # noqa: E402


# ── happy path ──────────────────────────────────────────────────────────────

def test_plenty_of_headroom_allows_entry() -> None:
    assert margin_ratio_ok(
        new_notional=1_000.0,
        equity=10_000.0,
        free_margin=10_000.0,
        leverage=10.0,
        buffer=0.30,
    ) is True


def test_exactly_at_buffer_threshold_allows() -> None:
    # required_margin = 1000/10 = 100. free_after = 10000-100 = 9900.
    # min_free = 0.99 * 10000 = 9900. equal → allowed.
    assert margin_ratio_ok(
        new_notional=1_000.0,
        equity=10_000.0,
        free_margin=10_000.0,
        leverage=10.0,
        buffer=0.99,
    ) is True


def test_one_dollar_below_buffer_blocks() -> None:
    # required_margin = 101/10 = 10.1. free_after = 10000-10.1 = 9989.9.
    # min_free = 0.999 * 10000 = 9990. 9989.9 < 9990 → blocked.
    assert margin_ratio_ok(
        new_notional=101.0,
        equity=10_000.0,
        free_margin=10_000.0,
        leverage=10.0,
        buffer=0.999,
    ) is False


# ── buffer semantics ────────────────────────────────────────────────────────

def test_zero_buffer_allows_up_to_free_margin() -> None:
    # required = 1000/1 = 1000. free_after = 1000-1000 = 0. min_free = 0.
    # 0 >= 0 → allowed.
    assert margin_ratio_ok(
        new_notional=1_000.0,
        equity=5_000.0,
        free_margin=1_000.0,
        leverage=1.0,
        buffer=0.0,
    ) is True


def test_negative_buffer_treated_as_zero() -> None:
    assert margin_ratio_ok(
        new_notional=1_000.0,
        equity=5_000.0,
        free_margin=1_000.0,
        leverage=1.0,
        buffer=-0.5,
    ) is True


def test_buffer_one_or_greater_always_blocks() -> None:
    # Can't reserve 100% of equity AND pay for a trade.
    for b in (1.0, 1.5, 100.0):
        assert margin_ratio_ok(
            new_notional=1.0,
            equity=10_000.0,
            free_margin=10_000.0,
            leverage=10.0,
            buffer=b,
        ) is False


# ── new_notional edge cases ─────────────────────────────────────────────────

def test_zero_notional_always_allows() -> None:
    assert margin_ratio_ok(
        new_notional=0.0,
        equity=10_000.0,
        free_margin=0.0,
        leverage=10.0,
        buffer=0.50,
    ) is True


def test_negative_notional_allows() -> None:
    """Shouldn't happen but defensive — no margin reserved on a 'free' trade."""
    assert margin_ratio_ok(
        new_notional=-100.0,
        equity=10_000.0,
        free_margin=10_000.0,
        leverage=10.0,
        buffer=0.50,
    ) is True


# ── account-state edge cases ────────────────────────────────────────────────

def test_zero_equity_blocks() -> None:
    assert margin_ratio_ok(
        new_notional=1_000.0,
        equity=0.0,
        free_margin=10_000.0,
        leverage=10.0,
        buffer=0.30,
    ) is False


def test_negative_equity_blocks() -> None:
    assert margin_ratio_ok(
        new_notional=1_000.0,
        equity=-1.0,
        free_margin=10_000.0,
        leverage=10.0,
        buffer=0.30,
    ) is False


def test_zero_leverage_blocks() -> None:
    assert margin_ratio_ok(
        new_notional=1_000.0,
        equity=10_000.0,
        free_margin=10_000.0,
        leverage=0.0,
        buffer=0.30,
    ) is False


def test_negative_free_margin_blocks() -> None:
    assert margin_ratio_ok(
        new_notional=1_000.0,
        equity=10_000.0,
        free_margin=-1.0,
        leverage=10.0,
        buffer=0.30,
    ) is False


# ── leverage scaling ────────────────────────────────────────────────────────

def test_higher_leverage_reduces_required_margin() -> None:
    base = dict(new_notional=10_000.0, equity=5_000.0,
                free_margin=2_000.0, buffer=0.20)
    # leverage=5 → required=2000 → free_after=0 → min_free=1000 → blocked
    assert margin_ratio_ok(**base, leverage=5.0) is False
    # leverage=20 → required=500 → free_after=1500 → min_free=1000 → allowed
    assert margin_ratio_ok(**base, leverage=20.0) is True


# ── kw-only enforcement ─────────────────────────────────────────────────────

def test_positional_args_rejected() -> None:
    """Protect call sites from mis-ordered positional args (money-at-stake)."""
    with pytest.raises(TypeError):
        margin_ratio_ok(1_000.0, 10_000.0, 10_000.0, 10.0, 0.30)  # type: ignore[misc]


# ── realistic canary scenario ───────────────────────────────────────────────

def test_canary_50pct_buffer_typical_entry() -> None:
    # Operator sets buffer=0.50 (aggressive). Account has $10k equity,
    # $7k free (i.e., $3k already in used margin). New $4k notional at
    # 10x leverage needs $400 margin. free_after = 6600. min_free = 5000.
    # 6600 >= 5000 → allowed.
    assert margin_ratio_ok(
        new_notional=4_000.0,
        equity=10_000.0,
        free_margin=7_000.0,
        leverage=10.0,
        buffer=0.50,
    ) is True


def test_canary_50pct_buffer_overextended_account() -> None:
    # Same account, but the operator has already piled on positions that
    # eat the free margin down to $5300. New $4k entry at 10x needs
    # $400 margin. free_after = 4900 < min_free = 5000. Blocked.
    # (This is exactly the scenario the gate is designed to catch.)
    assert margin_ratio_ok(
        new_notional=4_000.0,
        equity=10_000.0,
        free_margin=5_300.0,
        leverage=10.0,
        buffer=0.50,
    ) is False
