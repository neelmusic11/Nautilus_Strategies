"""
shared/environment_loader.py — Unified config source of truth for
Nautilus strategies running against Binance.

This module replaces the scattered hardcoded URL constants, duplicated
secret-name strings, and copy-pasted Redis/PG resolution defaults that
were previously spread across run.py, shared/futures_risk.py, and every
strategy's _read_binance_credentials() / _read_pg_dsn() helper.

One file, plain Python dicts, zero external dependencies.

Sections
--------

* BINANCE_ENVS  : per-environment Binance HTTP endpoints
                  (live/demo/testnet × futures/spot). demo-fapi.binance.com
                  is the canonical demo futures host (per
                  developers.binance.com); testnet.binancefuture.com is
                  the legacy alias and still resolves to the same account.

* SECRETS       : logical secret name -> docker-mounted filename under
                  /run/secrets. Captures the historical convention where
                  the compose `target:` strips "demo_" from the source
                  name, so keys appear as binance_api_key (not
                  binance_demo_api_key) inside containers.

* ENV_VARS      : logical name -> env-var registry. Single place to look
                  up "what env var name do I read for X?" instead of
                  grepping for "BINANCE_API_KEY" across the tree.

* DEFAULTS      : cross-strategy default values that used to be
                  hardcoded in each strategy (heartbeat interval,
                  subscribe batch size, Redis socket timeout, etc.).

* SYMBOL_TEMPLATES : InstrumentId string templates per (venue, account).
                     Strategies no longer need to hard-code
                     f"{base}USDT-PERP.BINANCE".

Accessors are cheap function calls; the module-level dicts are the
source of truth. Tests/tools should mutate dicts via a patch context,
never by editing a YAML at runtime.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Binance endpoints per environment
# ---------------------------------------------------------------------------

# futures_http: signed /fapi REST for order/account/leverage calls.
# spot_http:    signed /api REST for spot order/account calls.
# Note: WebSocket hosts are intentionally NOT listed here — NT core's
# Binance adapter handles WS routing internally; we only materialize
# the REST hosts for out-of-band signed calls (set_symbol_leverage etc).
BINANCE_ENVS: dict[str, dict[str, str]] = {
    "live": {
        "futures_http": "https://fapi.binance.com",
        "spot_http":    "https://api.binance.com",
    },
    "demo": {
        # Canonical Binance Demo Trading hosts (developers.binance.com).
        # demo-fapi.binance.com supersedes testnet.binancefuture.com for
        # new demo accounts; both still route to the same demo wallet.
        "futures_http": "https://demo-fapi.binance.com",
        "spot_http":    "https://demo-api.binance.com",
    },
    "testnet": {
        # Legacy sandbox — kept for backward compatibility. Prefer demo.
        "futures_http": "https://testnet.binancefuture.com",
        "spot_http":    "https://testnet.binance.vision",
    },
}


# ---------------------------------------------------------------------------
# Docker secrets — logical -> mounted filename
# ---------------------------------------------------------------------------

# Each compose file mounts secrets with a `target:` that may differ from
# the `source:`. Inside the container they appear as /run/secrets/<target>.
# Historical convention: demo keys are mounted as binance_api_key (target)
# sourced from a binance_demo_api_key.secret file on the host.
SECRETS: dict[str, str] = {
    "binance_api_key":    "binance_api_key",
    "binance_api_secret": "binance_api_secret",
    "pg_strategy_dsn":    "pg_strategy_dsn",
    "trading_ops_dsn":    "trading_ops_dsn",
    "redis_url":          "redis_url",
    "telegram_bot_token": "telegram_bot_token",
}

# Legacy secret names still probed as fallbacks. When compose files pin
# the non-demo convention (e.g. future production deployments), these
# probes never hit.
LEGACY_SECRETS: dict[str, list[str]] = {
    "binance_api_key":    ["binance_demo_api_key"],
    "binance_api_secret": ["binance_demo_api_secret"],
}


# ---------------------------------------------------------------------------
# Environment variable registry
# ---------------------------------------------------------------------------

ENV_VARS: dict[str, str] = {
    "binance_api_key":         "BINANCE_API_KEY",
    "binance_api_secret":      "BINANCE_API_SECRET",
    "binance_api_key_file":    "BINANCE_API_KEY_FILE",
    "binance_api_secret_file": "BINANCE_API_SECRET_FILE",
    "binance_fapi_base_url":   "BINANCE_FAPI_BASE_URL",
    "binance_spot_base_url":   "BINANCE_SPOT_BASE_URL",
    "postgres_dsn":            "POSTGRES_DSN",
    "postgres_dsn_file":       "POSTGRES_DSN_FILE",
    "trading_ops_dsn":         "TRADING_OPS_DSN",
    "trading_ops_dsn_file":    "TRADING_OPS_DSN_FILE",
    "redis_url":               "REDIS_URL",
    "redis_url_file":          "REDIS_URL_FILE",
}


# ---------------------------------------------------------------------------
# Cross-strategy defaults
# ---------------------------------------------------------------------------

DEFAULTS: dict[str, object] = {
    "heartbeat_interval_min": 3,
    "redis_socket_timeout_s": 3,
    "subscribe_batch_size":   50,
    "healthcheck_max_age_s":  900,
    "healthcheck_path_fmt":   "/tmp/{strategy_id}_health",
    "upnl_stream_interval_ms": 5000,
}


# ---------------------------------------------------------------------------
# Instrument ID templates per (venue, account)
# ---------------------------------------------------------------------------

# Format with .format(base="BTC"). Binance futures always trades USDT
# perpetuals (no quarterly contracts in the current fleet) so the
# template hard-codes USDT-PERP.
SYMBOL_TEMPLATES: dict[tuple[str, str], str] = {
    ("binance", "spot"):    "{base}USDT.BINANCE",
    ("binance", "futures"): "{base}USDT-PERP.BINANCE",
}


# ---------------------------------------------------------------------------
# Accessors
# ---------------------------------------------------------------------------


def resolve_mode(demo: bool = False, testnet: bool = False) -> str:
    """Collapse the two runner flags into one canonical mode string."""
    if demo:
        return "demo"
    if testnet:
        return "testnet"
    return "live"


def binance_futures_http(mode: str) -> str:
    """Return the REST host for signed /fapi calls in ``mode``."""
    return BINANCE_ENVS[mode]["futures_http"]


def binance_spot_http(mode: str) -> str:
    """Return the REST host for signed /api calls in ``mode``."""
    return BINANCE_ENVS[mode]["spot_http"]


def secret_path(logical: str) -> str:
    """Return the canonical mounted path for a logical secret name."""
    return f"/run/secrets/{SECRETS[logical]}"


def secret_candidates(logical: str) -> list[str]:
    """Return canonical + legacy mounted paths (canonical first).

    Callers iterate this list and use the first path that exists on
    disk. This supports containers still using the legacy
    ``binance_demo_api_*`` target names without requiring a compose
    file edit to migrate.
    """
    paths = [secret_path(logical)]
    for legacy in LEGACY_SECRETS.get(logical, []):
        paths.append(f"/run/secrets/{legacy}")
    return paths


def env_var(logical: str) -> str:
    """Return the env-var name registered for a logical key."""
    return ENV_VARS[logical]


def default(key: str):
    """Return a cross-strategy default value by key."""
    return DEFAULTS[key]


def symbol_template(venue: str, account: str) -> str:
    """Return the InstrumentId template for ``(venue, account)``."""
    return SYMBOL_TEMPLATES[(venue.lower(), account.lower())]


# ---------------------------------------------------------------------------
# Combined resolvers — what most strategy helpers actually need
# ---------------------------------------------------------------------------


def read_secret(
    logical: str,
    *,
    env_fallback: Optional[str] = None,
    env_file_fallback: Optional[str] = None,
) -> str:
    """Resolve a credential by logical name.

    Resolution order:
        1. /run/secrets/<canonical-or-legacy> file contents
        2. env var ``env_file_fallback`` -> file contents (if set)
        3. env var ``env_fallback`` directly (if set)

    Returns "" on complete miss — callers decide whether to warn,
    skip, or error.
    """
    for path in secret_candidates(logical):
        p = Path(path)
        if p.exists():
            try:
                v = p.read_text().strip()
                if v:
                    return v
            except (OSError, PermissionError):
                pass
    if env_file_fallback:
        path = os.environ.get(env_file_fallback, "")
        if path:
            try:
                v = Path(path).read_text().strip()
                if v:
                    return v
            except OSError:
                pass
    if env_fallback:
        v = os.environ.get(env_fallback, "")
        if v:
            return v
    return ""


def read_binance_credentials(mode: str) -> tuple[str, str, str]:
    """Return ``(api_key, api_secret, futures_http)`` or ("","","") on miss.

    The base URL is resolved from ``mode`` (BINANCE_ENVS), overridable
    via ``BINANCE_FAPI_BASE_URL`` env var (which run.py materializes
    from the same loader — so override-via-env matches the default).
    """
    key = read_secret(
        "binance_api_key",
        env_file_fallback=env_var("binance_api_key_file"),
        env_fallback=env_var("binance_api_key"),
    )
    sec = read_secret(
        "binance_api_secret",
        env_file_fallback=env_var("binance_api_secret_file"),
        env_fallback=env_var("binance_api_secret"),
    )
    if not key or not sec:
        return "", "", ""
    base = os.environ.get(env_var("binance_fapi_base_url")) or binance_futures_http(mode)
    return key, sec, base


def apply_env_defaults(mode: str) -> None:
    """Materialize the loader's URL view into os.environ.

    Called once by run.py at strategy boot. After this, any strategy
    helper that reads ``BINANCE_FAPI_BASE_URL`` (or the spot variant)
    picks up the right host for the current mode without per-strategy
    wiring.

    Uses ``setdefault`` so explicit env overrides (e.g. tests pointing
    at a mock server) win over the loader defaults.
    """
    os.environ.setdefault(env_var("binance_fapi_base_url"), binance_futures_http(mode))
    os.environ.setdefault(env_var("binance_spot_base_url"), binance_spot_http(mode))
