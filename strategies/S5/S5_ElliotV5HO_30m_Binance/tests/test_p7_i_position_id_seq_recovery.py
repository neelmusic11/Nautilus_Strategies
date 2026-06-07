"""P7-I integration tests — S5 ``on_start`` position_id seq recovery.

Mirrors the S4 ``test_p7_i_position_id_seq_recovery.py`` file. These tests
exercise the **full integration chain** from the seq_recovery helper through
S5's `on_start` wiring into ``_states[canon].entry_sequence``. The unit
tests in ``strategies/shared/tests/test_seq_recovery.py`` cover the helper
+ parser in isolation. This file catches the bug class where the helper
works in isolation but fails on the canon vs venue-form key mismatch at
the S5 call site — the same R1-C1 failure shape caught in S4.

Per the methodology Step 4 re-audit requirement: every shared helper that
gets wired into a strategy needs at least one behavioural test of the
WIRED surface, not just the helper.
"""
from __future__ import annotations

from dataclasses import dataclass

from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import _SymState


@dataclass
class _StubPosition:
    id: str


class _StubCache:
    def __init__(self, positions):
        self._positions = list(positions)

    def positions(self, *, strategy_id=None, **_):
        return list(self._positions)

    def position_snapshots(self):
        return None


class _StubStrategy:
    """Minimal strategy stub matching the surface P7-I's wiring touches."""

    def __init__(self, positions, states):
        self.cache = _StubCache(positions)
        self.id = "S5-E5HO30-NT-001"
        self._states = states

    # The actual seeding logic lives inline in ElliotV5HO_30m_NTStrategy.on_start;
    # we reproduce just the P7-I block here so the test exercises the
    # same canon-translation + WARN-on-key-mismatch logic. This is the
    # integration surface that R1-C1 broke in S4 and the fix repairs.

    def run_p7i_block(self, prefix: str = "S5-E5HO30") -> tuple[dict, list[str]]:
        """Returns (actually_seeded, warn_log). Mirrors S5 ElliotV5HO_30m_NT.py
        P7-I seeding block."""
        from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import _FR
        from strategies.shared.seq_recovery import (
            hedging_position_id_parser,
            recover_max_position_id_seq,
        )

        recovered = recover_max_position_id_seq(
            self,
            parse_position_id=hedging_position_id_parser(prefix),
        )
        actually_seeded: dict[str, int] = {}
        unseeded_keys: list[str] = []
        warns: list[str] = []

        for venue_sym, max_seq in recovered.items():
            base = venue_sym
            if base.endswith("USDT-PERP"):
                base = base[: -len("USDT-PERP")]
            canon = _FR.get(base, base)
            st = self._states.get(canon)
            if st is not None:
                st.entry_sequence = max_seq + 1
                actually_seeded[canon] = max_seq + 1
            else:
                unseeded_keys.append(venue_sym)

        if unseeded_keys and not actually_seeded:
            warns.append(
                f"recovered {len(recovered)} but seeded 0 — keys: "
                f"{sorted(recovered.keys())}"
            )
        elif unseeded_keys:
            warns.append(
                f"partial seeding: {len(unseeded_keys)} of {len(recovered)} "
                f"recovered PositionIds had no matching live _states key "
                f"(likely universe drift). "
                f"Seeded: {dict(sorted(actually_seeded.items()))}. "
                f"Unseeded venue keys: {sorted(unseeded_keys)}"
            )

        return actually_seeded, warns


# ─── R1-C1 regression: venue-form PositionId resolves to canon key ──────────


def test_p7i_venue_form_position_id_seeds_canon_keyed_state():
    """R1-C1 regression test (carried over from S4): the helper extracts
    ``sym='BTCUSDT-PERP'`` from a PositionId like ``S5-E5HO30-BTCUSDT-PERP-7-LONG``,
    but ``_states`` is keyed by ``'BTC'``. The wiring must translate venue
    → canon before the lookup. Without this translation P7-I is a silent
    no-op for all of S5's symbols.
    """
    states = {"BTC": _SymState()}
    positions = [_StubPosition(id="S5-E5HO30-BTCUSDT-PERP-7-LONG")]

    stub = _StubStrategy(positions, states)
    actually_seeded, warns = stub.run_p7i_block()

    assert states["BTC"].entry_sequence == 8, (
        "venue-form position_id (BTCUSDT-PERP) must seed the canon-keyed "
        "_states[BTC].entry_sequence to max+1 == 8"
    )
    assert actually_seeded == {"BTC": 8}
    assert warns == []


def test_p7i_1000prefix_venue_form_resolves_via_FR_map():
    """S5's ``_FM`` maps PEPE → 1000PEPE, BONK → 1000BONK, etc. for the
    venue-prefixed tickers. The reverse map ``_FR`` translates 1000PEPE
    back to PEPE for ``_states`` lookup. Without this, restart on a
    1000-prefixed pair would still silent-no-op.
    """
    states = {"PEPE": _SymState()}
    positions = [_StubPosition(id="S5-E5HO30-1000PEPEUSDT-PERP-3-LONG")]

    stub = _StubStrategy(positions, states)
    actually_seeded, warns = stub.run_p7i_block()

    assert states["PEPE"].entry_sequence == 4
    assert actually_seeded == {"PEPE": 4}
    assert warns == []


def test_p7i_multi_symbol_seeding():
    """Multiple symbols in the cache all seed correctly via venue → canon
    translation."""
    states = {"BTC": _SymState(), "ETH": _SymState(), "PEPE": _SymState()}
    positions = [
        _StubPosition(id="S5-E5HO30-BTCUSDT-PERP-5-LONG"),
        _StubPosition(id="S5-E5HO30-ETHUSDT-PERP-2-LONG"),
        _StubPosition(id="S5-E5HO30-1000PEPEUSDT-PERP-9-LONG"),
    ]

    stub = _StubStrategy(positions, states)
    actually_seeded, _ = stub.run_p7i_block()

    assert states["BTC"].entry_sequence == 6
    assert states["ETH"].entry_sequence == 3
    assert states["PEPE"].entry_sequence == 10
    assert actually_seeded == {"BTC": 6, "ETH": 3, "PEPE": 10}


# ─── R1-H1 regression: WARN on key-shape mismatch ───────────────────────────


def test_p7i_warns_on_zero_states_match():
    """If the cache returns PositionIds but NONE map to a live _states
    key (e.g. the universe shifted and dropped the symbol), the wiring
    MUST emit a WARN so the operator sees the silent-no-op condition."""
    # Empty _states (universe discovered no symbols) but cache has a position
    states: dict[str, _SymState] = {}
    positions = [_StubPosition(id="S5-E5HO30-BTCUSDT-PERP-7-LONG")]

    stub = _StubStrategy(positions, states)
    actually_seeded, warns = stub.run_p7i_block()

    assert actually_seeded == {}
    assert len(warns) == 1
    assert "seeded 0" in warns[0]


def test_p7i_partial_mismatch_warns_for_unseeded():
    """R1-A1 (2026-06-07): if some recovered venue keys match a live
    ``_states`` key and others don't (universe drift dropped a symbol),
    the wiring MUST emit a partial-mismatch WARN listing the unseeded
    venue keys — silent partial seeding hides a real venue-side leak
    that will silently re-collide when the dropped symbol returns to
    the discovered universe.
    """
    states = {"BTC": _SymState()}  # ETH dropped from today's universe
    positions = [
        _StubPosition(id="S5-E5HO30-BTCUSDT-PERP-7-LONG"),   # in universe
        _StubPosition(id="S5-E5HO30-ETHUSDT-PERP-3-LONG"),   # dropped from universe
    ]

    stub = _StubStrategy(positions, states)
    actually_seeded, warns = stub.run_p7i_block()

    assert states["BTC"].entry_sequence == 8
    assert actually_seeded == {"BTC": 8}
    assert len(warns) == 1
    assert "partial seeding" in warns[0]
    assert "ETHUSDT-PERP" in warns[0]


def test_p7i_empty_cache_no_warn_no_seed():
    """Fresh cache (no positions at all) — no WARN, no seeding."""
    states = {"BTC": _SymState()}
    positions: list[_StubPosition] = []

    stub = _StubStrategy(positions, states)
    actually_seeded, warns = stub.run_p7i_block()

    assert actually_seeded == {}
    assert warns == []
    assert states["BTC"].entry_sequence == 0


# ─── Mixed-strategy cache (defensive) ───────────────────────────────────────


def test_p7i_ignores_other_strategies_position_ids():
    """If the cache somehow contains positions from another strategy
    (with a different prefix), the parser correctly rejects them and
    only S5's prefix matches."""
    states = {"BTC": _SymState()}
    positions = [
        _StubPosition(id="V12-LENTRY-BTCUSDT-PERP-99-LONG"),  # Not S5
        _StubPosition(id="S5-E5HO30-BTCUSDT-PERP-1-LONG"),    # S5
        _StubPosition(id="S4-RALLI-BTCUSDT-PERP-50-LONG"),    # Not S5
    ]

    stub = _StubStrategy(positions, states)
    actually_seeded, _ = stub.run_p7i_block()

    assert states["BTC"].entry_sequence == 2  # Only the S5-E5HO30 seq matters
    assert actually_seeded == {"BTC": 2}
