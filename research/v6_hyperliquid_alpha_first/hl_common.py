from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MAINNET_BASE_URL = "https://api.hyperliquid.xyz"
TESTNET_BASE_URL = "https://api.hyperliquid-testnet.xyz"

MAINNET_WS_URL = "wss://api.hyperliquid.xyz/ws"
TESTNET_WS_URL = "wss://api.hyperliquid-testnet.xyz/ws"


def now_ns() -> int:
    return time.time_ns()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_dir(path: str | Path) -> Path:
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return p


def dump_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=False)


def parse_float(x: Any) -> float | None:
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    if isinstance(x, str):
        s = x.strip()
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    return None


def parse_int(x: Any) -> int | None:
    if x is None:
        return None
    if isinstance(x, bool):
        return None
    if isinstance(x, int):
        return x
    if isinstance(x, float) and x.is_integer():
        return int(x)
    if isinstance(x, str):
        s = x.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None
    return None


def env_to_urls(env: str) -> tuple[str, str]:
    e = env.strip().lower()
    if e in {"main", "mainnet"}:
        return MAINNET_BASE_URL, MAINNET_WS_URL
    if e in {"test", "testnet"}:
        return TESTNET_BASE_URL, TESTNET_WS_URL
    raise ValueError(f"Unknown env: {env!r} (expected mainnet|testnet)")


@dataclass(frozen=True)
class RawEnvelope:
    """
    Wrapper we persist for every captured message to guarantee auditability.
    """

    ts_recv_ns: int
    ts_recv_iso: str
    source: str
    payload: Any

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts_recv_ns": self.ts_recv_ns,
            "ts_recv_iso": self.ts_recv_iso,
            "source": self.source,
            "payload": self.payload,
        }

