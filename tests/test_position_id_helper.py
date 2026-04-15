"""P03 / F9.1 / K-03 regression — HEDGING PositionId helper.

Week 1 audit P03 (Development/audits/week1_critical_path/phase3_solutions/
refactorings/P03_F9_1_positionid_helper.md): HEDGING-mode PositionId
strings are built inline at four live entry sites. A suffix typo silently
mis-routes Binance reduces. Fix is a single shared helper that owns the
adapter's `endswith("LONG"/"SHORT")` contract in one place.

Byte-identity is the load-bearing property — the helper output must match
the pre-refactor inline `f"..."` byte-for-byte on every live call site.
"""

from __future__ import annotations

import pytest

from nautilus_trader.model.enums import PositionSide
from nautilus_trader.model.identifiers import PositionId

from strategies.shared.position_id import build_hedging_position_id


# ── Happy path ───────────────────────────────────────────────────────────────

def test_long_suffix_is_exact_uppercase():
    pid = build_hedging_position_id("V12", "BTCUSDT", 7, PositionSide.LONG)
    assert isinstance(pid, PositionId)
    assert pid.value == "V12-BTCUSDT-7-LONG"
    assert pid.value.endswith("LONG")


def test_short_suffix_is_exact_uppercase():
    pid = build_hedging_position_id("V12", "BTCUSDT", 7, PositionSide.SHORT)
    assert pid.value == "V12-BTCUSDT-7-SHORT"
    assert pid.value.endswith("SHORT")


def test_returns_positionid_instance():
    pid = build_hedging_position_id("S1", "ETHUSDT", 1, PositionSide.LONG)
    assert isinstance(pid, PositionId)


# ── Invalid sides rejected ───────────────────────────────────────────────────

@pytest.mark.parametrize(
    "invalid",
    [PositionSide.FLAT, PositionSide.NO_POSITION_SIDE],
)
def test_flat_and_no_position_side_are_rejected(invalid):
    with pytest.raises(ValueError, match="LONG or SHORT"):
        build_hedging_position_id("V12", "BTCUSDT", 1, invalid)


def test_non_enum_side_rejected():
    """Strings, None, ints — all must raise (no silent coercion)."""
    for bogus in ("LONG", "long", 2, None):
        with pytest.raises((ValueError, TypeError)):
            build_hedging_position_id("V12", "BTCUSDT", 1, bogus)  # type: ignore[arg-type]


# ── Byte-identity against live call sites (regression guard) ─────────────────
# These mirror the exact inline f-strings present in production before P03.
# If the helper ever diverges, these fail and the Binance adapter's suffix
# parser stops finding its position slot.

_LIVE_CALL_SITES = [
    # (prefix, symbol, sequence, side, expected_str)
    # S1_VisionDonchianV1C_NT.py:1317
    ("S1",    "BTCUSDT", 0,  PositionSide.LONG,  "S1-BTCUSDT-0-LONG"),
    ("S1",    "ETHUSDT", 42, PositionSide.LONG,  "S1-ETHUSDT-42-LONG"),
    # S1_VisionDonchianV1_2_NT.py:1334
    ("V12",   "BTCUSDT", 0,  PositionSide.LONG,  "V12-BTCUSDT-0-LONG"),
    ("V12",   "ETHUSDT", 9,  PositionSide.LONG,  "V12-ETHUSDT-9-LONG"),
    # S1_VisionDonchianV1_2_NT.py:1406
    ("V12",   "BTCUSDT", 3,  PositionSide.SHORT, "V12-BTCUSDT-3-SHORT"),
    ("V12",   "ETHUSDT", 11, PositionSide.SHORT, "V12-ETHUSDT-11-SHORT"),
    # S6_AdaptiveTrendV11_HO_NT.py:2360
    ("ATV11", "BTCUSDT", 1,  PositionSide.LONG,  "ATV11-BTCUSDT-1-LONG"),
    ("ATV11", "ETHUSDT", 5,  PositionSide.SHORT, "ATV11-ETHUSDT-5-SHORT"),
]


@pytest.mark.parametrize(
    "prefix,symbol,seq,side,expected",
    _LIVE_CALL_SITES,
    ids=[f"{p[0]}-{p[1]}-{p[2]}-{p[3].name}" for p in _LIVE_CALL_SITES],
)
def test_byte_identity_with_live_call_sites(prefix, symbol, seq, side, expected):
    """Output must equal the pre-refactor inline f-string byte-for-byte."""
    pid = build_hedging_position_id(prefix, symbol, seq, side)
    assert pid.value == expected
    # Cross-check against the literal inline form (same equivalence class):
    side_str = "LONG" if side == PositionSide.LONG else "SHORT"
    inline_form = f"{prefix}-{symbol}-{seq}-{side_str}"
    assert pid.value == inline_form


# ── Binance-adapter contract (downstream parser compatibility) ───────────────

@pytest.mark.parametrize("side", [PositionSide.LONG, PositionSide.SHORT])
def test_output_is_parseable_by_binance_adapter(side):
    """
    The Binance adapter routes reduces by calling
    ``position_id.value.endswith("LONG" | "SHORT")``
    (nautilus_trader/adapters/binance/common/enums.py:666-671).
    Every helper output must satisfy that predicate for one of the two.
    """
    pid = build_hedging_position_id("PFX", "BTCUSDT", 1, side)
    assert pid.value.endswith("LONG") ^ pid.value.endswith("SHORT")
    # And specifically the one we asked for:
    expected_suffix = "LONG" if side == PositionSide.LONG else "SHORT"
    assert pid.value.endswith(expected_suffix)


def test_zero_sequence_is_accepted():
    pid = build_hedging_position_id("V12", "BTCUSDT", 0, PositionSide.LONG)
    assert pid.value == "V12-BTCUSDT-0-LONG"


def test_large_sequence_serialises_as_int():
    big = 10**9 + 7
    pid = build_hedging_position_id("V12", "BTCUSDT", big, PositionSide.SHORT)
    assert pid.value == f"V12-BTCUSDT-{big}-SHORT"


# ── Positional-argument order regression ─────────────────────────────────────

def test_argument_order_is_prefix_symbol_sequence_side():
    """Lock the positional signature — callers at 4 live sites rely on it."""
    pid = build_hedging_position_id("A", "B", 1, PositionSide.LONG)
    assert pid.value == "A-B-1-LONG"
