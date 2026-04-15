"""Persistent risk state for NautilusTrader strategies (Week 1 audit P02 / G4).

Problem
-------
NautilusTrader's in-memory cache is NOT persistent in our ``run.py``
(``TradingNodeConfig`` has no ``cache=CacheConfig(database=...)``). Strategies
that track ``_peak_equity`` (high-water mark used by the drawdown circuit
breaker) and ``_halted`` (kill-switch flag) hard-reset these values in
``__init__``, so a container restart loses the state and the next drawdown
check measures from the wrong baseline.

Concrete failure mode (S6 V11):
  - Session high ``_peak_equity = $12,500`` after a +$2,500 run.
  - Container restarts (deploy, OOM, manual).
  - ``__init__`` resets ``_peak_equity = initial_equity = $10,000``.
  - Equity dips to $9,500 — a real 24% drawdown from the HWM — but the
    circuit breaker computes ``(9,500 - 10,000) / 10,000 = -5%`` and does not
    halt. The kill-switch is deaf.

Fix
---
Persist ``_peak_equity`` and ``_halted`` to Redis. On ``on_start()`` load the
last-known values; on every in-memory update, write through. The Redis
connection, URL resolution, timeouts, and fail-safe policy mirror
``redis_events.RedisEventPublisher``.

Schema
------
Keys use the strategy id as the partitioning dimension (same id passed to the
NautilusUI SDK and the Redis event publisher)::

    risk:{strategy_id}:peak       string, float serialized with repr()
    risk:{strategy_id}:halted     string, "1" or "0"

No TTL. Risk state must never expire silently.

Fail-safe policy
----------------
Every function returns the caller's ``fallback`` on ANY Redis error
(connection timeout, parse error, key missing). The helper never raises.
Worst-case behaviour is today's behaviour (fresh ``__init__`` values) — this
is strictly additive.

Adoption
--------
Gated at the call site with ``risk_state_persistence_enabled: bool = False``
in each strategy's config. While the flag is off the helper is never called
and there is zero behavioural change.

Example (S6)::

    from strategies.shared.risk_state import load_peak, load_halted, save_peak, save_halted

    # on_start — after super().on_start():
    if self.config.risk_state_persistence_enabled:
        self._peak_equity = load_peak(self._cfg.nui_strategy_id,
                                      fallback=self._cfg.initial_equity)
        self._halted      = load_halted(self._cfg.nui_strategy_id,
                                        fallback=False)

    # every place _peak_equity changes:
    new_peak = max(self._peak_equity, self._equity)
    if new_peak != self._peak_equity:
        self._peak_equity = new_peak
        if self.config.risk_state_persistence_enabled:
            save_peak(self._cfg.nui_strategy_id, new_peak)

    # every place _halted transitions:
    if not self._halted and drawdown_triggered:
        self._halted = True
        if self.config.risk_state_persistence_enabled:
            save_halted(self._cfg.nui_strategy_id, True)

Container reachability
----------------------
All live strategy containers mount ``user_data/strategies/`` at
``/app/strategies`` and set ``REDIS_URL_FILE=/run/secrets/redis_url``. The
helper reuses the env-var resolution used by ``redis_events.py`` so no new
infra wiring is required.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


_KEY_PEAK   = "risk:{sid}:peak"
_KEY_HALTED = "risk:{sid}:halted"
_WARN_INTERVAL_S = 60.0


# ── Redis URL resolution (mirror redis_events._resolve_redis_url) ─────────────

def _resolve_redis_url() -> str:
    file_path = os.environ.get("REDIS_URL_FILE", "").strip()
    if file_path:
        p = Path(file_path)
        if p.exists():
            return p.read_text().strip()
    direct = os.environ.get("REDIS_URL", "").strip()
    if direct and "/" in direct:
        p = Path(direct)
        if p.exists():
            return p.read_text().strip()
    return direct


# ── Process-wide lazy client ──────────────────────────────────────────────────

_lock = threading.Lock()
_client: Any = None
_last_warn_ts: float = 0.0


def _get_client() -> Any:
    """Return a cached redis.Redis client, or None if Redis is unavailable.

    Never raises. On failure, logs at most once per ``_WARN_INTERVAL_S``.
    """
    global _client, _last_warn_ts
    with _lock:
        if _client is not None:
            return _client
        url = _resolve_redis_url()
        if not url:
            return None
        try:
            import redis as _redis
            c = _redis.from_url(
                url,
                socket_connect_timeout = 3,
                socket_timeout         = 3,
                decode_responses       = True,
            )
            c.ping()
            _client = c
            return _client
        except Exception as exc:
            now = time.time()
            if now - _last_warn_ts >= _WARN_INTERVAL_S:
                _last_warn_ts = now
                log.warning(
                    "[risk_state] Redis connect failed (%s: %s) — using fallbacks",
                    type(exc).__name__, exc,
                )
            return None


def _invalidate_client() -> None:
    global _client
    with _lock:
        _client = None


# Test/diagnostic hook — replace the cached client with a fake during tests.
def _set_client_for_test(fake: Any) -> None:
    global _client
    with _lock:
        _client = fake


# ── Public API ────────────────────────────────────────────────────────────────

def load_peak(strategy_id: str, *, fallback: float) -> float:
    """Return the persisted equity HWM for ``strategy_id``.

    Falls back to ``fallback`` when Redis is unavailable, the key is missing,
    or the stored value cannot be parsed. Never raises.
    """
    if not strategy_id:
        return float(fallback)
    c = _get_client()
    if c is None:
        return float(fallback)
    try:
        raw = c.get(_KEY_PEAK.format(sid=strategy_id))
    except Exception as exc:
        log.debug("[risk_state] GET peak failed: %s", type(exc).__name__)
        _invalidate_client()
        return float(fallback)
    if raw is None:
        return float(fallback)
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        log.warning(
            "[risk_state] peak value unparseable for %s: %r (%s) — using fallback",
            strategy_id, raw, exc,
        )
        return float(fallback)


def save_peak(strategy_id: str, peak: float) -> bool:
    """Persist ``peak`` as the equity HWM for ``strategy_id``.

    Returns True on success, False on any failure. Never raises.
    """
    if not strategy_id:
        return False
    c = _get_client()
    if c is None:
        return False
    try:
        c.set(_KEY_PEAK.format(sid=strategy_id), repr(float(peak)))
        return True
    except Exception as exc:
        log.debug("[risk_state] SET peak failed: %s", type(exc).__name__)
        _invalidate_client()
        return False


def load_halted(strategy_id: str, *, fallback: bool) -> bool:
    """Return the persisted halted flag for ``strategy_id``.

    Falls back to ``fallback`` on any failure. Never raises.
    """
    if not strategy_id:
        return bool(fallback)
    c = _get_client()
    if c is None:
        return bool(fallback)
    try:
        raw = c.get(_KEY_HALTED.format(sid=strategy_id))
    except Exception as exc:
        log.debug("[risk_state] GET halted failed: %s", type(exc).__name__)
        _invalidate_client()
        return bool(fallback)
    if raw is None:
        return bool(fallback)
    return raw == "1"


def save_halted(strategy_id: str, halted: bool) -> bool:
    """Persist the halted flag for ``strategy_id``.

    Returns True on success, False on any failure. Never raises.
    """
    if not strategy_id:
        return False
    c = _get_client()
    if c is None:
        return False
    try:
        c.set(_KEY_HALTED.format(sid=strategy_id), "1" if halted else "0")
        return True
    except Exception as exc:
        log.debug("[risk_state] SET halted failed: %s", type(exc).__name__)
        _invalidate_client()
        return False
