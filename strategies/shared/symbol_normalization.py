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
}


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
