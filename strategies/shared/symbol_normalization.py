"""Central symbol normalization helpers (AL-P3-ID-001)."""
from __future__ import annotations


_FUTURES_PREFIX_MAP = {
    "1000PEPE": "PEPE",
    "1000SHIB": "SHIB",
    "1000BONK": "BONK",
    "1000FLOKI": "FLOKI",
    "1000XEC": "XEC",
    "1000LUNC": "LUNC",
    "1000SATS": "SATS",
    "1000RATS": "RATS",
    "1000CAT": "CAT",
    "1000CHEEMS": "CHEEMS",
    "1000000MOG": "MOG",
    # NT-V3 #44 R1 audit F-7 — add the inverse for 1M-prefixed Binance
    # tickers so the round-trip through `normalize_logical_symbol`
    # → `to_futures_ticker` is lossless. Without this entry,
    # `1MBABYDOGE` → `BABYDOGE` → `BABYDOGE` (forward map miss) →
    # `BABYDOGEUSDT-PERP.BINANCE`, which is not a real Binance ticker.
    "1MBABYDOGE": "BABYDOGE",
}

# Forward map: logical symbol → Binance USDT-M Futures base (e.g. PEPE → 1000PEPE).
# WHY and X added 2026-05-17; absent from earlier _FUTURES_PREFIX_MAP (inverse-only).
# NT-V3 #44 R1 audit F-7 — `BABYDOGE` and `MOG` added so the round-trip
# through `normalize_logical_symbol` → `to_futures_ticker` preserves the
# Binance venue form (1MBABYDOGE / 1000000MOG). Without these entries the
# helper produces non-existent venue symbols when a future strategy adds
# these instruments to its YAML universe or its PG history.
_FUTURES_SYMBOL_MAP: dict[str, str] = {
    "PEPE": "1000PEPE", "BONK": "1000BONK", "SHIB": "1000SHIB",
    "FLOKI": "1000FLOKI", "SATS": "1000SATS", "LUNC": "1000LUNC",
    "XEC": "1000XEC", "RATS": "1000RATS", "CAT": "1000CAT",
    "CHEEMS": "1000CHEEMS", "WHY": "1000WHY", "X": "1000X",
    "BABYDOGE": "1MBABYDOGE", "MOG": "1000000MOG",
}
_FUTURES_SYMBOL_REVERSE: dict[str, str] = {v: k for k, v in _FUTURES_SYMBOL_MAP.items()}


def to_futures_ticker(sym: str) -> str:
    """Map logical symbol to Binance futures base (e.g. PEPE → 1000PEPE)."""
    return _FUTURES_SYMBOL_MAP.get(sym, sym)


def from_futures_ticker(base: str) -> str:
    """Map Binance futures base back to logical symbol (e.g. 1000PEPE → PEPE)."""
    return _FUTURES_SYMBOL_REVERSE.get(base, base)


def normalize_binance_base(base: str) -> str:
    """Normalize Binance base asset (e.g. 1000PEPE -> PEPE, 1MBABYDOGE -> BABYDOGE)."""
    raw = str(base or "").upper().strip()
    if raw.startswith("1000000"):
        return raw[7:]
    if raw.startswith("1000"):
        return raw[4:]
    if raw.startswith("1M"):
        return raw[2:]
    return raw


def normalize_logical_symbol(value: str) -> str:
    """Normalize full symbols/tickers into canonical logical symbols."""
    raw = str(value or "").upper().strip()
    if "." in raw:
        raw = raw.split(".", 1)[0]
    if "-" in raw:
        raw = raw.split("-", 1)[0]
    if raw.endswith("USDT"):
        raw = raw[:-4]
    raw = _FUTURES_PREFIX_MAP.get(raw, raw)
    return normalize_binance_base(raw)
