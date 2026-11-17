#!/usr/bin/env python3
"""
run.py — Universal NautilusTrader strategy runner.

NOTE (2026-06-04): the B.0 safety-first-boot helpers wired in this
file (`b0_phase0_pg_health_check` Phase 0 PG-reachability gate at the
post-`run_dbv3_startup_gates` call site, `_build_external_order_claims`,
etc.) implement what is now Phase D per NT-V3 canonical plan §7.
Symbol names retain the historical ``B.0`` / ``b0_`` prefix for
git-history continuity; the work belongs to Phase D. Per-strategy
boot-sequence migrations (the D.0.2 family) remain frozen until the
Phase D shared-module rewrite ships per canonical plan §7.2.

ONE runner for ALL NautilusTrader strategies. Each strategy is defined by:
  1. A Python module (.py) with a Strategy subclass + StrategyConfig
  2. A YAML config file with 3 runner fields + all strategy params

The runner reads the YAML, builds a TradingNode, and launches the strategy.
It knows nothing about any specific strategy — all strategy-specific logic
lives in the strategy module.

Required YAML fields (top-level):
  strategy_path: "ModuleName:StrategyClass"     # NautilusTrader importable path
  config_path:   "ModuleName:StrategyConfigClass"
  account:       futures | spot | dual           # Binance account type(s)

Usage:
  python run.py --config path/to/config.yaml --dry-run
  python run.py --config path/to/config.yaml --demo
  python run.py --config path/to/config.yaml --testnet
  python run.py --config path/to/config.yaml --live

Modes:
  --dry-run   Live Binance data, zero orders (safe — no API key needed)
  --demo      Paper orders on Binance Demo Trading (demo.binance.com)
  --testnet   Paper orders on legacy Binance testnet
  --live      REAL MONEY — production Binance accounts

Account types:
  futures     Single venue: Binance USDT-M Futures (S6 AdaptiveTrend, S1 VisionDonchian)
  spot        Single venue: Binance Spot (S13 ns4dca)
  dual        Two venues: Binance Spot + USDT-M Futures (S7 FundingCarry)

Docker:
  Strategies are volume-mounted at /app/strategies/:ro
  This file lives at /app/strategies/run.py
  CMD: python /app/strategies/run.py --config /app/strategies/S6/.../config.yaml --demo
"""
from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from typing import NamedTuple

import yaml
from strategies.shared.symbol_normalization import (
    normalize_logical_symbol,
    to_futures_ticker,
)
from strategies.shared.capital_policy import (
    parse_capital_policy,
    resolve_capital_reservation_mode,
    resolve_strategy_accounting_mode,
)
from strategies.shared.strategy_capital import (
    bind_fixed_capital_entry_authority,
    bootstrap_fixed_capital_reservations,
    configure_strategy_capital_runtime,
)


# ---------------------------------------------------------------------------
# A4.T2 / A-6 — instrument-provider sidecar health probe
# ---------------------------------------------------------------------------
def _probe_instrument_provider_sidecar() -> None:
    """Probe the NT-V3 instrument-provider sidecar at startup.

    Per canonical §4.5.2 + §9.6.2 — the sidecar is the shared cache for
    Binance ``/exchangeInfo`` data, reached over mTLS. This probe logs
    whether the sidecar is reachable from this strategy container so an
    operator can spot mTLS misconfiguration (wrong CA, missing client
    cert, expired cert) at strategy startup rather than at first cache
    miss.

    No-op when ``INSTRUMENT_PROVIDER_URL`` is not configured — preserves
    pre-A-6 behavior on hosts where the sidecar service is absent.

    The actual ``≤24/24h /exchangeInfo`` budget enforcement requires a
    custom NT-core ``BinanceInstrumentProvider`` subclass that pulls
    from this sidecar (see docs/A6_SIDECAR_INTEGRATION_2026_05_31.md
    §3 — focused follow-up). This probe is the operational-visibility
    half of A-6 that lands today.
    """
    url = os.environ.get("INSTRUMENT_PROVIDER_URL", "").strip()
    if not url:
        return  # sidecar not configured for this deployment

    log = logging.getLogger("run.sidecar")
    try:
        # The sidecar client lives in NT-V3 (ops/instrument-provider/);
        # strategies mount it on PYTHONPATH or expect it as a bind-mount
        # peer module. Use a defensive import + handle missing gracefully.
        from ops.instrument_provider.client import get_default_client  # type: ignore
    except ImportError:
        try:
            # Alt import path: strategies image bind-mounts the sidecar
            # client alongside the sdk dir at /app/ops/instrument_provider/.
            sys.path.insert(0, "/app/ops")
            from instrument_provider.client import get_default_client  # type: ignore
        except ImportError as exc:
            log.warning(
                f"[sidecar] INSTRUMENT_PROVIDER_URL={url} but client module "
                f"not importable ({exc}); skipping probe."
            )
            return

    try:
        client = get_default_client()
        health = client.health()
    except Exception as exc:
        log.warning(f"[sidecar] health probe raised: {exc}")
        return

    if health is None:
        log.warning(
            f"[sidecar] UNREACHABLE at {url} — strategy will continue, "
            f"but the ≤24/24h /exchangeInfo budget cannot be enforced "
            f"until the sidecar is back online."
        )
        return

    cache = health.get("cache", {})
    fut_age = cache.get("futures", {}).get("age_s")
    spot_age = cache.get("spot", {}).get("age_s")
    log.info(
        f"[sidecar] reachable at {url} — status={health.get('status')} "
        f"futures_cache_age_s={fut_age} spot_cache_age_s={spot_age}"
    )


_probe_instrument_provider_sidecar()


# ---------------------------------------------------------------------------
# A-6 budget enforcement: monkeypatch NT-core's BinanceInstrumentProvider
# factories so they return the sidecar-backed subclasses. Must run BEFORE
# TradingNode.build() so the first factory lookup binds to the patched
# versions. No-op when the sidecar client isn't on PYTHONPATH (preserves
# pre-A-6 behaviour on hosts without the sidecar deployed).
# ---------------------------------------------------------------------------
try:
    from strategies.shared.sidecar_instrument_provider import (
        install_sidecar_provider_classes,
    )
    install_sidecar_provider_classes()
except ImportError as _sidecar_imp_exc:
    logging.getLogger("run.sidecar").warning(
        f"[sidecar-provider] install skipped: {_sidecar_imp_exc}"
    )

# ---------------------------------------------------------------------------
# Logging — matches existing strategy runner format
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("nautilus_runner")

_SECRET_METADATA_TOKENS = (
    "api_key",
    "api_secret",
    "apikey",
    "secret",
    "token",
    "password",
)
_ALLOWED_NT_CAPABILITIES = frozenset({
    "native_stop",
    "native_trailing_stop",
    "contingent_orders",
    "managed_gtd",
    "external_order_claims",
})
_ORDER_ID_TAG_RE = re.compile(r"^[A-Z0-9]{2,8}$")
_ORDER_ID_TAG_BY_NUI_STRATEGY_ID = {
    "at_v11_ho_binance_nt": "AT",
    "ns4dca_ctl_binance_nt": "N4",
    "s3_machete_v8b_binance_nt": "S3",
    "s4_ralli_v1_binance_nt": "S4",
    "s5_elliotv5ho_30m_binance_nt": "S5",
    "s8_elliotv5ho_5m_binance_nt": "S8",
    "s17_elliotwave_binance_nt": "S17",
    "demo_strategy_binance_nt": "DEMO",
    "doomed_binance_nt": "DOOM",
}
_ALLOWED_EXEC_ENGINE_KEYS = frozenset({
    "reconciliation",
    "reconciliation_lookback_mins",       # RR-W0-003: NT live/config.py:200 NonNegativeInt|None
    "filter_unclaimed_external_orders",
    "filter_position_reports",
    "open_check_interval_secs",
    "open_check_lookback_mins",
    "open_check_threshold_ms",             # AL-P2-MISC-001: open order age threshold before alert (ms)
    "position_check_interval_secs",
    "position_check_lookback_mins",
    "purge_closed_orders_interval_mins",  # RR-W0-007: NT live/config.py:222 PositiveInt|None
    "purge_closed_positions_interval_mins",  # AL-P2-CACHE-004: prevent memory growth from closed positions
    "snapshot_orders",                     # AL-P1-CFG-004: order state snapshots for audit trail
    "snapshot_positions",                  # AL-P1-CFG-004: position state snapshots
    "snapshot_positions_interval_secs",    # AL-P1-CFG-004: position snapshot interval
    "own_books_audit_interval_secs",       # AL-P1-ADPT-004: periodic audit own vs public order books
    "allow_overfills",                     # AL-P2-ACCT-005: graceful overfill handling (log warning, don't crash)
})
_ALLOWED_RISK_ENGINE_KEYS = frozenset({
    "bypass",
    "max_order_submit_rate",
    "max_order_submit_safety_rate",     # Phase I (I-1b): never-drop safety lane rate
    "max_order_modify_rate",
    "max_notional_per_order",
    "throttle_exempt_reduce_only",      # Phase I (I-1b): reduce_only → safety lane (interim)
    "safety_backlog_warning_threshold", # Phase I: safety lane backlog WARN threshold
    "safety_backlog_critical_threshold",# Phase I: safety lane backlog CRITICAL threshold
    "safety_backlog_max_threshold",     # Phase I: safety lane backlog escalation threshold
    "safety_backlog_block_non_safety_at_max",
    "debug",
})
# G6 / K-05: keys that MUST be explicitly set in nt.risk_engine when running
# in live mode. NT defaults (100/00:00:01 submit, 100/00:00:01 modify, empty
# notional dict, implicit safety lane defaults) are too permissive for
# real-capital deployment; the YAML must force the operator to think about
# both the standard and protective-order envelopes. See
# Development/audits/week1_critical_path/phase3_solutions/PHASE3_HIGH_GROUPS.md §G6
# and Obsidian vault KNOWN_ISSUES_FLAGGED.md K-05.
_REQUIRED_LIVE_RISK_KEYS: tuple[str, ...] = (
    "max_order_submit_rate",
    "max_order_modify_rate",
    "max_notional_per_order",
    "max_order_submit_safety_rate",
    "throttle_exempt_reduce_only",
    "safety_backlog_warning_threshold",
    "safety_backlog_critical_threshold",
    "safety_backlog_max_threshold",
    "safety_backlog_block_non_safety_at_max",
)
# AL-P1-ADPT-001..002: BinanceExecClientConfig keys exposed via nt.adapter YAML.
# These are adapter-level (not exec-engine-level) and passed through to the
# BinanceExecClientConfig constructor in _build_exec_clients().
_ALLOWED_ADAPTER_KEYS = frozenset({
    "treat_expired_as_canceled",           # AL-P1-ADPT-001: map EXPIRED → CANCELED for GTD cleanup
    "use_position_ids",                    # AL-P1-ADPT-002: hedge-mode position IDs (default True)
})
# AL-P2-DENG-004: MessageBusConfig keys exposed via nt.message_bus YAML section.
# NT core ref: common/config.py:360-418 — MessageBusConfig params.
_ALLOWED_MESSAGE_BUS_KEYS = frozenset({
    "heartbeat_interval_secs",             # AL-P2-DENG-004: periodic liveness signal (PositiveInt|None)
    "buffer_interval_ms",                  # MessageBusConfig: buffer events before publishing
    "autotrim_mins",                       # MessageBusConfig: auto-trim stream length
    "timestamps_as_iso8601",               # MessageBusConfig: ISO 8601 timestamp encoding
    # WS-3 Option E (2026-05-03): wire MessageBus to a Redis backend so
    # NT-core's RedisMessageBusDatabase publishes every domain event to a
    # stream the CDC translator can consume. See docs/WS3_OPTION_E_PLAN.md.
    "database",                            # MessageBusConfig.database: DatabaseConfig | None
    "encoding",                            # MessageBusConfig.encoding: 'msgpack' | 'json'
    "use_trader_prefix",                   # MessageBusConfig: trader-<id> stream key prefix
    "use_instance_id",                     # MessageBusConfig: append instance_id to stream key
    "use_trader_id",                       # MessageBusConfig: include trader_id in stream key
    "streams_prefix",                      # MessageBusConfig: top-level stream prefix
    "types_filter",                        # MessageBusConfig: optional event-type allowlist
    "stream_per_topic",                    # MessageBusConfig: one stream per topic vs one shared
})
_ALLOWED_LOGGING_KEYS = frozenset({
    "log_level",
    "log_level_file",
    "log_directory",
    "log_file_name",
    "log_file_format",
    "log_file_max_size",
    "log_file_max_backup_count",
    "log_colors",
    "log_component_levels",
    "log_components_only",
    "bypass_logging",
    "print_config",
    "use_tracing",
    "use_pyo3",
    "clear_log_file",
})
_NAUTILUS_LOG_LEVELS = frozenset({
    "OFF",
    "TRACE",
    "DEBUG",
    "INFO",
    "WARNING",
    "ERROR",
})
_SINGLE_ACCOUNT_OMS_TYPES = {
    "futures": "HEDGING",
    "spot": "NETTING",
}
_DUAL_ACCOUNT_OMS_TYPES = {
    "BINANCE_SPOT": "NETTING",
    "BINANCE_FUTURES": "HEDGING",
}
# Readiness is admitted only for strategy implementations whose order-ID path
# has been audited to use the standard core generator. Configuration flags are
# necessary but not sufficient because a custom strategy can mint IDs itself.
_POSITION_READINESS_V1_APPROVED_NUI_STRATEGIES = frozenset({
    "at_v11_ho_binance_nt",
    "ns4dca_ctl_binance_nt",
    "s3_machete_v8b_binance_nt",
    "s4_ralli_v1_binance_nt",
    "s5_elliotv5ho_30m_binance_nt",
    "s8_elliotv5ho_5m_binance_nt",
})


class _PositionReadinessDecision(NamedTuple):
    """Immutable runner decision for the public readiness-v1 route."""

    enabled: bool
    client_id: str | None
    contract_version: int | None
    disabled_reason: str | None


def _resolve_mode_str(dry_run: bool, demo: bool, testnet: bool) -> str:
    return (
        "dry" if dry_run else
        "demo" if demo else
        "testnet" if testnet else
        "live"
    )


def _nt_core_build_mode() -> str:
    raw = str(os.environ.get("NTV3_NT_CORE_BUILD_MODE", "vendor") or "vendor").strip().lower()
    return raw or "vendor"


def _trusted_nt_core_build_available() -> bool:
    return _nt_core_build_mode() in {"local", "release-wheel"}


def _is_public_metadata_key(key: str) -> bool:
    lowered = key.lower()
    return not any(token in lowered for token in _SECRET_METADATA_TOKENS)


def _validate_known_keys(section_name: str, values: dict[str, Any], allowed: frozenset[str]) -> None:
    unknown = sorted(set(values) - allowed)
    if unknown:
        raise ValueError(f"{section_name} contains unsupported keys: {', '.join(unknown)}")


def _normalize_log_level(value: Any, *, field_name: str) -> str:
    level = str(value).strip().upper()
    if level == "WARN":
        level = "WARNING"
    if level not in _NAUTILUS_LOG_LEVELS:
        raise ValueError(
            f"{field_name} must be one of "
            f"{', '.join(sorted(_NAUTILUS_LOG_LEVELS))}"
        )
    return level


def _normalize_component_log_levels(raw: Any, *, field_name: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{field_name} must be a mapping")

    normalized: dict[str, str] = {}
    for component, level in raw.items():
        component_id = str(component).strip()
        if not component_id:
            raise ValueError(f"{field_name} contains an empty component ID")
        normalized[component_id] = _normalize_log_level(
            level,
            field_name=f"{field_name}.{component_id}",
        )
    return normalized


def _build_logging_config_values(nt_cfg: dict) -> dict[str, Any]:
    """Build kwargs for Nautilus ``LoggingConfig`` from ``nt.logging``.

    Supports legacy ``nt.log_level`` and ``nt.log_component_levels`` while
    exposing the full safe core logging surface under ``nt.logging``.
    """
    raw_logging = nt_cfg.get("logging") or {}
    if raw_logging and not isinstance(raw_logging, dict):
        raise ValueError("nt.logging must be a mapping")
    _validate_known_keys("nt.logging", raw_logging, _ALLOWED_LOGGING_KEYS)

    if bool(raw_logging.get("bypass_logging", False)):
        raise ValueError("nt.logging.bypass_logging is forbidden for NT-V3 live runners")

    values: dict[str, Any] = {
        "log_level": _normalize_log_level(
            raw_logging.get("log_level", nt_cfg.get("log_level", "INFO")),
            field_name="nt.logging.log_level",
        ),
    }

    if raw_logging.get("log_level_file") is not None:
        values["log_level_file"] = _normalize_log_level(
            raw_logging["log_level_file"],
            field_name="nt.logging.log_level_file",
        )

    legacy_component_levels = _normalize_component_log_levels(
        nt_cfg.get("log_component_levels"),
        field_name="nt.log_component_levels",
    )
    logging_component_levels = _normalize_component_log_levels(
        raw_logging.get("log_component_levels"),
        field_name="nt.logging.log_component_levels",
    )
    component_levels = {
        **legacy_component_levels,
        **logging_component_levels,
    }
    if component_levels:
        values["log_component_levels"] = component_levels

    passthrough_keys = (
        "log_directory",
        "log_file_name",
        "log_file_max_size",
        "log_file_max_backup_count",
        "log_colors",
        "log_components_only",
        "print_config",
        "use_tracing",
        "use_pyo3",
        "clear_log_file",
    )
    for key in passthrough_keys:
        if key in raw_logging:
            values[key] = raw_logging[key]

    if raw_logging.get("log_file_format") is not None:
        log_file_format = str(raw_logging["log_file_format"]).strip().lower()
        if log_file_format != "json":
            raise ValueError("nt.logging.log_file_format must be 'json' when set")
        values["log_file_format"] = log_file_format

    if values.get("log_components_only") and not values.get("log_component_levels"):
        raise ValueError(
            "nt.logging.log_components_only requires at least one component in "
            "nt.logging.log_component_levels or nt.log_component_levels"
        )

    return values


# ── Subscription Lifecycle Contract (NTI-031/036, UPL-1) ──────────────────────
# Every strategy using this runner MUST follow this subscription lifecycle:
#
# 1. DECLARE (on_start, before subscribe_bars):
#    - Call self.subscribe_bars(bar_type) for each subscribed instrument
#    - Call self.subscribe_mark_prices(instrument_id) — MANDATORY for futures
#      live uPnL (UPL-1). Futures legs without this fall back to stale data.
#    - Call self.subscribe_quote_ticks(instrument_id) — MANDATORY for spot
#      live uPnL (UPL-1). Spot strategies with >100 symbols should scope
#      the subscription to open positions only (see S11 pattern).
#    - Call self.subscribe_funding_rates(instrument_id) if funding needed (S7)
#
# 2. WARMUP (on_start, after subscribe):
#    - Load historical bars from SQLite for signal initialization only
#    - Do NOT use SQLite bars as live feed — they are warmup-only
#    - Set a warmup_complete flag; do not trade until warmup_complete=True
#
# 3. LIVE FEED (on_bar / on_mark_price / on_quote_tick):
#    - All bars during live execution come from NT subscriptions, not SQLite
#    - Historical preload is complete before first live on_bar fires
#    - on_mark_price / on_quote_tick drive UPL-1 UPNL_TICK emission; no timer
#      polling, no avg_px_open fallback. Positions with no fresh mark are
#      OMITTED from the envelope, never backfilled.
#
# 4. TEARDOWN (on_stop):
#    - Call self.unsubscribe_bars(bar_type) for each subscribed bar type
#    - Call self.unsubscribe_mark_prices / unsubscribe_quote_ticks symmetric
#      to step 1 (tracked via _mark_subscribed_iids / _quote_subscribed_iids)
#    - Call self.unsubscribe_funding_rates if subscribed
#    - Clear internal state that should not persist (signal buffers, etc.)
#    NOTE: The template strategy (template/MyStrategy_NT.py) enforces this via
#    _subscribe_bars() wrapper + _subscribed_bar_types tracking. New strategies
#    MUST use this pattern. Existing strategies (S1/S6/S7/S11) should be
#    backfilled to call unsubscribe_bars() in their own on_stop() methods.
#
# NTI-031: Live-bar source authority — NT subscriptions, not DB polling
# NTI-036: Explicit unsubscribe on stop — template enforces pattern; existing strategies pending
# UPL-1:   Push-driven uPnL — subscribe_mark_prices (futures) or
#          subscribe_quote_ticks (spot) is MANDATORY when
#          nui.upnl_stream_enabled=true. Enforced by the preflight check
#          in main() via strategies/shared/upnl_preflight.py.
# ─────────────────────────────────────────────────────────────────────────────


def build_nt_platform_contract(
    cfg: dict,
    dry_run: bool,
    *,
    demo: bool = False,
    testnet: bool = False,
) -> dict[str, Any]:
    nt_cfg = cfg.get("nt")
    if not isinstance(nt_cfg, dict):
        raise ValueError("Missing required top-level nt section")

    account = str(cfg.get("account", "") or "")
    oms_type = str(nt_cfg.get("oms_type", "") or "").upper()

    raw_capabilities = nt_cfg.get("capabilities") or []
    if not isinstance(raw_capabilities, list):
        raise ValueError("nt.capabilities must be a list")
    capabilities = tuple(str(item) for item in raw_capabilities)
    unknown_capabilities = sorted(set(capabilities) - _ALLOWED_NT_CAPABILITIES)
    if unknown_capabilities:
        raise ValueError(
            f"nt.capabilities contains unsupported values: {', '.join(unknown_capabilities)}"
        )

    raw_exec_engine = nt_cfg.get("exec_engine") or {}
    raw_risk_engine = nt_cfg.get("risk_engine") or {}
    if not isinstance(raw_exec_engine, dict):
        raise ValueError("nt.exec_engine must be a mapping")
    if not isinstance(raw_risk_engine, dict):
        raise ValueError("nt.risk_engine must be a mapping")

    # AL-P1-ADPT-001..002: adapter-level overrides for BinanceExecClientConfig.
    raw_adapter = nt_cfg.get("adapter") or {}
    if not isinstance(raw_adapter, dict):
        raise ValueError("nt.adapter must be a mapping")
    adapter = dict(raw_adapter)
    _validate_known_keys("nt.adapter", adapter, _ALLOWED_ADAPTER_KEYS)

    exec_engine = dict(raw_exec_engine)
    risk_engine = dict(raw_risk_engine)
    _validate_known_keys("nt.exec_engine", exec_engine, _ALLOWED_EXEC_ENGINE_KEYS)
    _validate_known_keys("nt.risk_engine", risk_engine, _ALLOWED_RISK_ENGINE_KEYS)

    if risk_engine.get("bypass"):
        raise ValueError("nt.risk_engine.bypass must remain false in Phase 1")

    # G6 / K-05: fail-fast config assertion — in live mode (not dry-run, not
    # demo, not testnet) the YAML must explicitly specify all rate/notional
    # limit keys. Absence is treated as accepting NT's permissive defaults,
    # which is not acceptable for real-capital deployment.
    if not dry_run and not demo and not testnet:
        missing_risk_keys = [k for k in _REQUIRED_LIVE_RISK_KEYS if k not in raw_risk_engine]
        if missing_risk_keys:
            raise ValueError(
                "nt.risk_engine missing required keys in live mode: "
                f"{missing_risk_keys}. All of {list(_REQUIRED_LIVE_RISK_KEYS)} "
                "must be set explicitly with non-empty values. "
                "See REPAIR_VS_REDO_CHECKLIST.md RR-W0-002."
            )
        # RR-W0-002: Reject empty max_notional_per_order in live mode.
        # NT default is {} (no cap per risk/config.py:44 — dict[str, int]).
        # For real-capital deployment, every order must have a notional cap
        # to prevent fat-finger errors. Use per-instrument caps:
        #   {"BTCUSDT-PERP.BINANCE": 5000, "ETHUSDT-PERP.BINANCE": 3000}
        # Formula: initial_equity × max_leverage × 1.5 (safety margin).
        max_notional = raw_risk_engine.get("max_notional_per_order")
        if isinstance(max_notional, dict) and not max_notional:
            raise ValueError(
                "nt.risk_engine.max_notional_per_order must not be empty {} "
                "in live mode — fat-finger protection requires per-instrument "
                "caps. Formula: initial_equity × max_leverage × 1.5. "
                "Example: {\"BTCUSDT-PERP.BINANCE\": 5000}. "
                "See REPAIR_VS_REDO_CHECKLIST.md RR-W0-002."
            )

    strategy_oms_type: str | None = None
    venue_oms_types: dict[str, str] = {}

    if account in _SINGLE_ACCOUNT_OMS_TYPES:
        expected = _SINGLE_ACCOUNT_OMS_TYPES[account]
        if oms_type != expected:
            raise ValueError(
                f"nt.oms_type {oms_type!r} does not match account {account!r}; expected {expected}"
            )
        strategy_oms_type = expected
    elif account == "dual":
        if oms_type != "MIXED":
            raise ValueError("nt.oms_type must be 'MIXED' for dual account strategies")
        raw_venue_oms_types = nt_cfg.get("venue_oms_types") or {}
        if not isinstance(raw_venue_oms_types, dict):
            raise ValueError("nt.venue_oms_types must be a mapping")
        venue_oms_types = {
            str(key): str(value).upper()
            for key, value in raw_venue_oms_types.items()
        }
        if venue_oms_types != _DUAL_ACCOUNT_OMS_TYPES:
            raise ValueError(
                "nt.venue_oms_types must explicitly declare BINANCE_SPOT=NETTING "
                "and BINANCE_FUTURES=HEDGING"
            )
    else:
        raise ValueError(f"Unsupported account type for nt contract: {account!r}")

    return {
        "oms_type": oms_type,
        "strategy_oms_type": strategy_oms_type,
        "venue_oms_types": venue_oms_types,
        "capabilities": capabilities,
        "exec_engine": exec_engine,
        "risk_engine": risk_engine,
        "adapter": adapter,
        "dry_run": dry_run,
    }


def build_exec_engine_config_values(
    cfg: dict,
    dry_run: bool,
    *,
    demo: bool = False,
    testnet: bool = False,
) -> dict[str, Any] | None:
    if dry_run:
        return None

    contract = build_nt_platform_contract(cfg, dry_run=dry_run, demo=demo, testnet=testnet)
    trusted_core_build = _trusted_nt_core_build_available()
    values = {"reconciliation": trusted_core_build}
    values.update(contract["exec_engine"])

    if not trusted_core_build:
        if values.get("reconciliation", True):
            log.warning(
                "[runner] NTV3_NT_CORE_BUILD_MODE=%s -> disabling execution reconciliation. "
                "Only local/release-wheel NT builds are supported for managed reduce/reconciliation.",
                _nt_core_build_mode(),
            )
        values["reconciliation"] = False
        values.pop("position_check_interval_secs", None)
        values.pop("reconciliation_lookback_mins", None)
        return values

    # RR-W0-003: Default reconciliation intervals for non-dry-run mode.
    # NT defaults are None (no interval checks). Without these, orphan
    # orders and ghost positions go undetected until manual intervention.
    # NT core types: open_check_interval_secs: PositiveFloat|None (live/config.py:210)
    #                position_check_interval_secs: PositiveFloat|None (live/config.py:217)
    #                reconciliation_lookback_mins: NonNegativeInt|None (live/config.py:200)
    values.setdefault("open_check_interval_secs", 10.0)
    values.setdefault("position_check_interval_secs", 30.0)
    lookback_override = os.environ.get("NTV3_RECONCILIATION_LOOKBACK_MINS")
    if lookback_override is not None:
        normalized = str(lookback_override).strip().lower()
        if normalized in {"", "none", "unset", "max", "maximum"}:
            values.pop("reconciliation_lookback_mins", None)
            log.info(
                "[runner] reconciliation_lookback_mins unset via "
                "NTV3_RECONCILIATION_LOOKBACK_MINS=%r for maximum venue history",
                lookback_override,
            )
        else:
            values["reconciliation_lookback_mins"] = int(normalized)
            log.warning(
                "[runner] finite reconciliation_lookback_mins=%s set via "
                "NTV3_RECONCILIATION_LOOKBACK_MINS; this intentionally limits "
                "startup recovery history",
                values["reconciliation_lookback_mins"],
            )
    elif str(values.get("reconciliation_lookback_mins", "")).strip() in {"", "0", "None", "none"}:
        values.pop("reconciliation_lookback_mins", None)
        log.info("[runner] reconciliation_lookback_mins unset for maximum venue history")

    # Scope NT-core's continuous position-check loop to instruments this
    # strategy actually trades or holds. Without this, NT-core's Path B
    # (_process_venue_reported_positions, live/execution_engine.py:1091)
    # walks every venue position every position_check_interval_secs and
    # synthesizes inferred fills for cross-strategy holdings, producing
    # "Position discrepancy unresolved", "Order overfill rejected", and
    # "rounded to zero" error storms on multi-strategy single-account
    # setups. Path B skips the is_within_single_unit_tolerance check
    # (live/reconciliation.py:51) so dust deltas trip it indefinitely.
    # See NT-core docs: live/config.py:91 — "include list of instrument
    # IDs for execution reconciliation; if None or empty all are
    # reconciled".
    #
    # Universal fix: every strategy gets either scoped continuous checks
    # or none. When the include-list is non-empty, use it. When it's
    # empty (dynamic-universe strategies with no current positions, or
    # cold-boot before any fills), disable the continuous loop entirely
    # — there are no managed positions for it to protect anyway, and any
    # holdings it might see are by definition cross-strategy noise. The
    # other safety nets remain active: startup reconciliation, in-flight
    # checks (open_check_interval_secs), and own-books audits.
    recon_ids = _build_reconciliation_instrument_ids(cfg)
    if recon_ids:
        values["reconciliation_instrument_ids"] = recon_ids
    else:
        values["position_check_interval_secs"] = None
        log.warning(
            "[runner] continuous position-check disabled: no "
            "reconciliation_instrument_ids could be derived from strategy.universe, "
            "strategy_instrument_claims, or open live_trades. Startup reconciliation "
            "and open-order checks remain active, but venue positions outside a "
            "future claim scope will not be continuously checked by this process."
        )

    return values


def build_risk_engine_config_values(
    cfg: dict,
    dry_run: bool,
    *,
    demo: bool = False,
    testnet: bool = False,
) -> dict[str, Any] | None:
    if dry_run:
        return None

    contract = build_nt_platform_contract(cfg, dry_run=dry_run, demo=demo, testnet=testnet)
    values = {"bypass": False}
    values.update(contract["risk_engine"])
    return values


def _to_venue_base(sym: str) -> str:
    """Normalize a possibly-venue-form symbol to its Binance futures base.

    Robust against both bare-logical inputs (``LAB``, ``PEPE``) and
    already-suffixed venue-form inputs (``LABUSDT-PERP``,
    ``1000PEPEUSDT-PERP``). The latter appear in PG ``live_trades`` for
    historical rows written before NS PR #17's bridge normalization
    (2026-06-02) — the writer used to emit venue-form symbols which
    survived as ``reconciled_closed`` rows.

    Pipeline:

      1. ``normalize_logical_symbol`` strips any ``.VENUE`` /
         ``-PERP`` / ``USDT`` exchange suffix and reverses
         ``1000``/``1M``/``1000000`` prefixes, yielding the bare
         logical symbol (``LABUSDT-PERP`` → ``LAB``,
         ``1000PEPEUSDT-PERP`` → ``PEPE``).

      2. ``to_futures_ticker`` re-applies the Binance futures prefix
         mapping (``PEPE`` → ``1000PEPE``, ``BABYDOGE`` →
         ``1MBABYDOGE``, ``MOG`` → ``1000000MOG``). Bare symbols
         without a prefix mapping (``LAB``, ``BTC``) pass through.

    R2 audit R2-1 + R2-7 follow-up: a defensive ``USD`` suffix strip
    was considered (R1 F-6 proposal) but withdrawn — Binance USDM
    Futures does not carry ``USD``-margined tickers in production, so
    the strip would defend against nothing real while introducing
    silent stablecoin collisions (``TUSD → T``, ``BUSD → B``,
    ``FDUSD → FD``). The helper instead lets through any non-canonical
    input shape and relies on ``_build_external_order_claims``'s
    ``_resolve_base`` to skip the well-known non-instrument literals
    (``""``, ``"USD"``).

    Returns ``""`` for empty/whitespace input or for the bare
    ``USDT`` / ``USDT-PERP`` literal (because ``normalize_logical_symbol``
    collapses those to empty). Callers MUST treat empty output as a
    skip signal and not emit a phantom claim like
    ``USDT-PERP.BINANCE`` downstream (R1 audit F-1 + R2 audit R2-2
    follow-up; ``_build_external_order_claims`` does this).

    The caller appends the exchange suffix (``USDT-PERP``) and venue
    (``BINANCE``) to build the final InstrumentId. Pre-normalization
    defends against double-suffix outputs like
    ``LABUSDT-PERPUSDT-PERP.BINANCE`` that triggered NT-V3 #44.
    """
    return to_futures_ticker(normalize_logical_symbol(sym))


def _build_external_order_claims(cfg: dict, *, include_universe: bool = False) -> list[str]:
    """Derive NT `external_order_claims` InstrumentId strings.

    Two sources are merged:

    1. ``strategy.universe`` + ``symbol_map`` (YAML-declared seed universe)
       only when ``include_universe=True``. This mode is for
       ``reconciliation_instrument_ids`` scoping only; universe membership is
       not ownership and must not be registered as StrategyConfig
       ``external_order_claims`` on shared accounts.
    2. ``live_trades`` ownership hints from Postgres:
       - currently open rows with positive quantity
       - recently ``reconciled_closed`` rows

       The second bucket matters when a restart lands after PG was
       conservatively closed by reconciliation while the venue position
       still exists. Seeding ``external_order_claims`` from that recent
       ownership hint lets NT re-tag the venue position to the strategy
       instead of leaving it ``EXTERNAL`` forever.

    Strategy_id attribution for venue-reconciled positions requires NT to
    know which strategy owns which instruments at boot time (see
    ``nautilus_trader/live/execution_engine.py:3415-3426`` — unclaimed
    reconciliation fills get tagged ``StrategyId("EXTERNAL")``, which
    permanently orphans them from ``cache.positions_open(strategy_id=...)``).
    PG ``live_trades`` is the per-strategy ownership source of truth:
    every dual-written fill carries ``strategy_id`` + ``nt_position_id``,
    so on restart we can re-claim exactly the symbols this strategy
    actually holds on the venue.

    R1 audit F-3 — ``symbol_map`` keys are looked up against the
    *canonical* bare-logical form (``_to_venue_base(sym)``), not the
    raw input. Without this, an operator-declared override on
    ``{LAB: LABSPECIAL}`` would be silently bypassed when PG returns
    the venue-form ``LABUSDT-PERP`` for the same symbol (lookup miss
    on the venue-form key). Normalizing the lookup key first makes the
    override work uniformly across both YAML and PG input shapes.

    R1 audit F-1 — empty bases produced by ``_to_venue_base`` (e.g.
    from a stray ``""``, ``"USDT"``, or ``"USDT-PERP"`` row in PG)
    are SKIPPED with a WARN log instead of emitting a phantom
    ``"USDT-PERP.BINANCE"`` claim. The downstream NT-core
    ``InstrumentId.from_str`` call cannot recover from such a claim.

    Returns [] if no ownership source yields any symbol. Normal
    StrategyConfig external claims call this with ``include_universe=False``;
    the exec-engine reconciliation include-list calls it with
    ``include_universe=True`` to keep position checks scoped without granting
    order ownership.
    """
    strat_cfg = cfg.get("strategy", {}) or {}
    account = str(cfg.get("account", "") or "").lower()
    venue = str(strat_cfg.get("venue", "binance") or "binance").upper()
    symbol_map = cfg.get("symbol_map", {}) or {}
    if account == "futures":
        suffix = "USDT-PERP"
    elif account == "spot":
        suffix = "USDT"
    else:
        return []

    # R2 audit R2-2 — non-instrument literals that must NEVER produce a
    # phantom claim. ``""`` is the post-normalize-empty case (stray
    # whitespace, ``"USDT"``, ``"USDT-PERP"``). ``"USD"`` is preserved
    # by ``normalize_logical_symbol`` as a 3-char base but is NOT a
    # real Binance USDM Futures instrument; emitting
    # ``"USDUSDT-PERP.BINANCE"`` would either crash
    # ``InstrumentId.from_str`` or silently seed reconciliation with a
    # non-existent ticker. Reject explicitly.
    _NON_INSTRUMENT_LITERALS = {"", "USD"}

    def _resolve_base(sym: str, source_label: str) -> str | None:
        """R1 audit F-1 + F-3 + R2-2 + R2-3 — canonical-form override
        lookup with two-step key resolution and non-instrument-literal
        skip.

        Returns ``None`` if the symbol normalizes to a non-instrument
        literal (``""`` / ``"USD"``); otherwise returns the base
        string to embed in the InstrumentId. ``source_label``
        (``"YAML universe"`` or ``"PG live_trades"``) is purely for
        the WARN message so the operator can locate the offending row
        at 3 AM.

        R2 audit R2-3 — the ``symbol_map`` lookup is a TWO-STEP
        resolution to support both key shapes uniformly:

          1. Try the RAW input ``sym`` (operator's original key form).
             If an operator declared ``symbol_map: {PEPE: PEPESPECIAL}``
             and the input is bare-logical ``"PEPE"``, the raw lookup
             hits and the override fires.

          2. Fall back to the CANONICAL form
             ``_to_venue_base(sym)`` (post-normalization,
             post-futures-prefix). If the operator declared
             ``symbol_map: {LAB: LABSPECIAL}`` and PG returned the
             venue-form ``"LABUSDT-PERP"``, the canonical lookup hits
             and the override fires on the venue-form input too.

          3. Final fallback is the canonical form itself (passthrough
             when no override matches either key shape).

        Without the two-step lookup, R1 F-3's normalize-before-lookup
        change silently inverted the override semantics for every
        existing fleet config (PEPE/BONK/SHIB overrides became
        coincidentally inert).
        """
        canonical = _to_venue_base(sym)
        if canonical in _NON_INSTRUMENT_LITERALS:
            log.warning(
                "Skipping claim build for %s entry %r — symbol "
                "normalizes to a non-instrument literal "
                "(empty / USD / USDT / USDT-PERP). The kill-switch "
                "and reconciliation paths cannot use this as an "
                "instrument ID; investigate the source row to remove "
                "the stray value.",
                source_label, sym,
            )
            return None
        # Two-step lookup: raw key first (preserves operator-declared
        # bare-logical overrides like ``{PEPE: PEPESPECIAL}``), then
        # canonical key (catches venue-form PG inputs like
        # ``{LAB: LABSPECIAL}`` applying to ``"LABUSDT-PERP"``), then
        # canonical-as-passthrough.
        return str(symbol_map.get(sym, symbol_map.get(canonical, canonical)))

    # Source 1: YAML universe (static seed — may be empty for dynamic strategies).
    # This is reconciliation scope only. Do NOT use it for external order
    # ownership claims on a shared account; broad static ownership let AT claim
    # S3/S8 tagged live orders by instrument.
    claims: set[str] = set()
    if include_universe:
        for sym in strat_cfg.get("universe", []) or []:
            base = _resolve_base(sym, "YAML universe")
            if base is None:
                continue
            claims.add(f"{base}{suffix}.{venue}")

    # Source 2: PG live_trades (authoritative per-strategy ownership ledger)
    nui_strategy_id = str((cfg.get("nui", {}) or {}).get("strategy_id", "") or "")
    if nui_strategy_id:
        durable_snapshot = _pg_strategy_claim_snapshot_for_strategy(nui_strategy_id)
        for instrument_id in _pg_explicit_claim_instrument_ids_for_strategy(
            nui_strategy_id, snapshot=durable_snapshot
        ):
            claims.add(instrument_id)
        if not durable_snapshot.lookup_available:
            log.error(
                "Durable strategy claim lookup unavailable for %s; refusing to "
                "synthesize wildcard ownership from live_trades",
                nui_strategy_id,
            )
            return sorted(claims)
        exact_instrument_ids = {
            instrument_id
            for instrument_id, side, _venue_id, _state, _owner in durable_snapshot.rows
            if side in {"LONG", "SHORT"}
        }
        for sym in _pg_claim_symbols_for_strategy(nui_strategy_id):
            base = _resolve_base(sym, "PG live_trades")
            if base is None:
                continue
            instrument_id = f"{base}{suffix}.{venue}"
            if instrument_id in exact_instrument_ids:
                log.warning(
                    "Skipping live_trades wildcard claim for %s because exact-side "
                    "durable ownership evidence exists; Phase 3 does not broaden it",
                    instrument_id,
                )
                continue
            claims.add(instrument_id)

    return sorted(claims)


class _StrategyClaimSnapshot(NamedTuple):
    rows: tuple[tuple[str, str, str | None, str, str], ...]
    strategy_id: str
    lookup_available: bool = True


def _is_pre014_undefined_claim_column(exc: Exception) -> bool:
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if sqlstate != "42703":
        return False
    diag = getattr(exc, "diag", None)
    column_name = str(getattr(diag, "column_name", "") or "").lower().rsplit(".", 1)[-1]
    expected_columns = {"position_side", "venue_position_id", "lifecycle_state"}
    if column_name:
        return column_name in expected_columns
    message = str(exc).lower()
    return any(column in message for column in expected_columns)


def _pg_strategy_claim_snapshot_for_strategy(strategy_id: str) -> _StrategyClaimSnapshot:
    """Read wildcard and exact-side claim evidence in one durable lookup.

    The returned evidence is diagnostic in Phase 3.  Only legacy ``BOTH`` rows
    continue into NT's existing instrument-wildcard registry.  Exact claims are
    resolved by the extended core registry and are never broadened here.
    """
    dsn, _src = _read_dsn_from_file_env("POSTGRES_DSN_FILE", "pg_strategy_dsn")
    if not dsn:
        return _StrategyClaimSnapshot((), strategy_id, False)
    try:
        conn = _pg_connect(dsn)
    except Exception:
        return _StrategyClaimSnapshot((), strategy_id, False)
    try:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    """
                    SELECT claims.instrument_id,
                           claims.position_side,
                           claims.venue_position_id,
                           claims.lifecycle_state,
                           claims.strategy_id
                    FROM strategy_instrument_claims AS claims
                    WHERE claims.active IS TRUE
                      AND claims.lifecycle_state <> 'RELEASED'
                    ORDER BY claims.instrument_id, claims.position_side, claims.strategy_id
                    """,
                    (),
                )
                raw_rows = cur.fetchall() or []
                rows = tuple(
                    (
                        str(row[0]),
                        str(row[1]).upper(),
                        str(row[2]) if row[2] else None,
                        str(row[3]).upper(),
                        str(row[4]),
                    )
                    for row in raw_rows
                    if row and row[0]
                )
            except Exception as exc:
                if not _is_pre014_undefined_claim_column(exc):
                    raise
                # Rolling compatibility with the pre-014 table.  PostgreSQL
                # aborts the transaction after an undefined-column error.
                try:
                    conn.rollback()
                except Exception:
                    pass
                cur.execute(
                    """
                    SELECT DISTINCT instrument_id
                    FROM strategy_instrument_claims
                    WHERE strategy_id = %s AND active IS TRUE
                    ORDER BY instrument_id
                    """,
                    (strategy_id,),
                )
                rows = tuple(
                    (str(row[0]), "BOTH", None, "ACTIVE", strategy_id)
                    for row in (cur.fetchall() or [])
                    if row and row[0]
                )
            return _StrategyClaimSnapshot(rows, strategy_id, True)
    except Exception as exc:
        if "strategy_instrument_claims" not in str(exc):
            log.warning("[runner] explicit external_order_claims lookup failed: %s", exc)
        return _StrategyClaimSnapshot((), strategy_id, False)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _pg_explicit_claim_instrument_ids_for_strategy(
    strategy_id: str,
    *,
    snapshot: _StrategyClaimSnapshot | None = None,
) -> list[str]:
    """Return only legacy ``BOTH`` wildcard claims for NT compatibility."""
    evidence = snapshot or _pg_strategy_claim_snapshot_for_strategy(strategy_id)
    own_wildcards = {
        instrument_id
        for instrument_id, side, _venue_position_id, _state, owner in evidence.rows
        if owner == strategy_id and side == "BOTH"
    }
    conflicting_wildcards = sorted({
        instrument_id
        for instrument_id, side, _venue_position_id, _state, owner in evidence.rows
        if owner != strategy_id and side == "BOTH" and instrument_id in own_wildcards
    })
    if conflicting_wildcards:
        raise RuntimeError(
            "conflicting active external_order_claims in strategy_instrument_claims "
            f"for {strategy_id}: {', '.join(conflicting_wildcards)}"
        )
    return sorted(own_wildcards)


def _pg_exact_claim_diagnostics_for_strategy(
    strategy_id: str,
    *,
    snapshot: _StrategyClaimSnapshot | None = None,
) -> dict[str, Any]:
    """Classify exact ownership conflicts without any trading side effect."""
    evidence = snapshot or _pg_strategy_claim_snapshot_for_strategy(strategy_id)
    own = [row for row in evidence.rows if row[4] == strategy_id]
    others = [row for row in evidence.rows if row[4] != strategy_id]
    exact_claims = sorted({
        venue_position_id
        for _instrument, side, venue_position_id, _state, _owner in own
        if side in {"LONG", "SHORT"} and venue_position_id
    })
    conflicts: list[dict[str, str]] = []
    for instrument, side, venue_position_id, _state, _owner in own:
        for other_instrument, other_side, other_venue_id, _other_state, other_owner in others:
            if instrument != other_instrument:
                continue
            conflict_involves_exact = side in {"LONG", "SHORT"} or other_side in {
                "LONG", "SHORT"
            }
            if conflict_involves_exact and (
                side == "BOTH" or other_side == "BOTH" or side == other_side
            ):
                conflicts.append({
                    "instrument_id": instrument,
                    "position_side": side,
                    "venue_position_id": venue_position_id or "",
                    "conflicting_strategy_id": other_owner,
                    "conflicting_position_side": other_side,
                    "conflicting_venue_position_id": other_venue_id or "",
                })
    return {
        "exact_claims": exact_claims,
        "conflicts": conflicts,
        "lookup_available": evidence.lookup_available,
        "display_blocked": bool(conflicts) or not evidence.lookup_available,
    }


def _pg_claim_symbols_for_strategy(strategy_id: str) -> list[str]:
    """Return symbols that should be boot-time-claimed for ``strategy_id``.

    Sources (each row must have a managed-format ``nt_position_id`` —
    i.e. NOT ending in ``-EXTERNAL`` and NOT empty):

    - **status='open'** with ``qty > 0``: the managed-format
      ``nt_position_id`` is itself sufficient proof of ownership.
      NT-core constructs ``PositionId`` as ``f"{instrument_id}-{strategy_id}"``
      and the bridge actor cannot fabricate that string — it can only
      copy what NT-core created from a real fill event. So a row with
      ``…-Newstrategy4dcaCTL_NTStrategy-000`` (or any non-EXTERNAL
      suffix) and an open positive qty represents a position the
      strategy should manage.

    - **status='reconciled_closed'** within a 24h lookback: requires
      additional audit-trail evidence (``reason='fill'`` OR
      ``entry_tag<>''`` OR ``opening_order_id<>''`` OR
      ``trade_id<>''`` OR ``venue_order_id<>''``) in the row's history.
      This defends against re-claiming a row that was conservatively
      closed by reconciliation but never had real ownership (e.g. an
      EXTERNAL row that was upgraded to managed format briefly, then
      closed). For closed rows we cannot trust nt_position_id format
      alone since they no longer have a venue side to verify against.

    History
    -------
    The 24h ``reconciled_closed`` lookback was added in 89746a7
    (2026-04-30, "Heal startup ownership drift") to fix Failure
    Mode 3 — bridge conservatively closes rows post-reconciliation
    while the venue position survives.

    The same commit added an ``EXISTS`` audit-trail requirement to
    BOTH branches as protection against re-claiming "unproven managed
    rows the venue has cleared" (Failure Mode 2). That requirement was
    too strict for the open-row branch: the bridge's
    ``_project_cache_to_pg`` UPSERTs overwrite the original entry-fill
    row's ``reason``/``entry_tag``/``opening_order_id`` fields with
    ``reason='Position recorded from live engine state'`` (formerly
    ``'WS-2 Stage 3b cache projection'``) and empty audit
    fields. After enough projection cycles, no proof rows remain in
    history, and the strategy can never re-claim the position on
    next boot — the position falls into permanent EXTERNAL
    classification (BABY/LA case, surfaced 2026-05-04).

    The fix preserves the ``EXISTS`` requirement for the
    ``reconciled_closed`` branch (where format alone isn't trustworthy
    because there's no live venue side to verify against) and uses
    format-based proof for the ``open`` branch (where the position
    physically exists right now and the managed nt_position_id encodes
    NT-core's own ownership decision).

    Shared-account duplicate-owner guard: if another strategy has a newer
    open row for the same ``(symbol, pos_dir)``, this strategy must not seed an
    ``external_order_claims`` instrument from the older row. Binance futures
    exposes one aggregate account position per symbol/direction, so claiming
    from the older row can replay a sibling strategy's client orders and
    double-count open uPnL.

    Best-effort: returns [] on any failure (missing DSN, table absent,
    connection error). Callers must be resilient to an empty result.
    """
    dsn, _src = _read_dsn_from_file_env("POSTGRES_DSN_FILE", "pg_strategy_dsn")
    if not dsn:
        return []
    try:
        conn = _pg_connect(dsn)
    except Exception:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT symbol
                FROM live_trades
                WHERE strategy_id = %s
                  AND COALESCE(nt_position_id, '') <> ''
                  AND COALESCE(nt_position_id, '') NOT LIKE '%%-EXTERNAL'
                  AND NOT EXISTS (
                    SELECT 1
                    FROM live_trades AS newer_owner
                    WHERE newer_owner.strategy_id <> live_trades.strategy_id
                      AND newer_owner.symbol = live_trades.symbol
                      AND COALESCE(newer_owner.pos_dir, 1) = COALESCE(live_trades.pos_dir, 1)
                      AND newer_owner.status = 'open'
                      AND (
                        COALESCE(newer_owner.entry_ts, newer_owner.created_ts, 'epoch'::timestamptz)
                          > COALESCE(live_trades.entry_ts, live_trades.created_ts, 'epoch'::timestamptz)
                        OR (
                          COALESCE(newer_owner.entry_ts, newer_owner.created_ts, 'epoch'::timestamptz)
                            = COALESCE(live_trades.entry_ts, live_trades.created_ts, 'epoch'::timestamptz)
                          AND newer_owner.id > live_trades.id
                        )
                      )
                  )
                  AND (
                    -- Currently-open managed position: format is sufficient proof.
                    -- NT-core's PositionId construction (f"{instrument_id}-{strategy_id}")
                    -- means a non-EXTERNAL suffix is by definition NT-core's own
                    -- ownership claim from a real fill event.
                    (status = 'open' AND qty IS NOT NULL AND qty > 0)
                    OR (
                        -- Recently-closed managed position: need audit-trail
                        -- evidence to defend against reclaiming a row that was
                        -- conservatively closed but never had real ownership.
                        status = 'reconciled_closed'
                        AND recon_status = 'reconciled_closed'
                        AND COALESCE(exit_ts, recon_ts, created_ts) >= now() - interval '24 hours'
                        AND EXISTS (
                          SELECT 1
                          FROM live_trades AS proven
                          WHERE proven.strategy_id = live_trades.strategy_id
                            AND proven.symbol = live_trades.symbol
                            AND COALESCE(proven.pos_dir, 1) = COALESCE(live_trades.pos_dir, 1)
                            AND COALESCE(proven.nt_position_id, '') NOT LIKE '%%-EXTERNAL'
                            AND (
                              COALESCE(proven.reason, '') = 'fill'
                              OR COALESCE(proven.entry_tag, '') <> ''
                              OR COALESCE(proven.opening_order_id, '') <> ''
                              OR COALESCE(proven.trade_id, '') <> ''
                              OR COALESCE(proven.venue_order_id, '') <> ''
                            )
                        )
                    )
                  )
                """,
                (strategy_id,),
            )
            rows = cur.fetchall()
    except Exception:
        rows = []
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return [str(r[0]) for r in rows if r and r[0]]


def _build_reconciliation_instrument_ids(cfg: dict) -> list:
    """Derive NT ``reconciliation_instrument_ids`` for the exec engine.

    Reuses the same normalization as ``_build_external_order_claims`` but
    includes YAML universe symbols for reconciliation scope only. This does
    not register those symbols as strategy ownership claims.

    The set is exactly: strategy YAML universe (∪ symbol_map) ∪ live PG
    claims for this strategy_id — i.e. everything we'd want NT-core to
    attribute to this strategy. Anything outside this set belongs to a
    sibling strategy on the same account; reconciling it from this
    process produces noise and cannot resolve to a meaningful action
    here.

    Returns ``[]`` when neither source yields a symbol — callers must
    omit the field rather than pass an empty list, since NT-core treats
    empty as "reconcile all" (live/config.py:91).
    """
    claim_strings = _build_external_order_claims(cfg, include_universe=True)
    if not claim_strings:
        return []
    # Lazy import — only fired when there are actual instruments to
    # convert. Lets test environments without nautilus_trader exercise
    # the empty-cfg path without importing the heavyweight wheel.
    from nautilus_trader.model.identifiers import InstrumentId

    return [InstrumentId.from_str(s) for s in claim_strings]


def _validate_order_id_tag(tag: object, *, source: str) -> str:
    value = str(tag or "").strip().upper()
    if not _ORDER_ID_TAG_RE.fullmatch(value):
        raise ValueError(
            f"Invalid NT order_id_tag {tag!r} from {source}: expected 2-8 "
            "uppercase ASCII alphanumeric characters. Keep this short because "
            "Binance receives it inside newClientOrderId."
        )
    return value


def _derive_order_id_tag(cfg: dict) -> str:
    """Return the stable NT ``order_id_tag`` used in ClientOrderId generation.

    Live runs are one strategy per process, so NT-core's in-process fallback
    assigns ``000`` in every container. That is not account-unique. Derive the
    tag from the NUI strategy identity instead so journal scans and venue order
    reports carry the strategy slot directly, e.g. ``O-...-NT-S8-1``.
    """
    strat_cfg = cfg.get("strategy", {}) or {}
    explicit = strat_cfg.get("order_id_tag")
    if explicit not in (None, "", "None"):
        return _validate_order_id_tag(explicit, source="strategy.order_id_tag")

    nui_strategy_id = str((cfg.get("nui", {}) or {}).get("strategy_id", "") or "").strip().lower()
    if nui_strategy_id in _ORDER_ID_TAG_BY_NUI_STRATEGY_ID:
        return _ORDER_ID_TAG_BY_NUI_STRATEGY_ID[nui_strategy_id]

    slot_match = re.match(r"^s(\d{1,2})(?:[_-]|$)", nui_strategy_id)
    if slot_match:
        return _validate_order_id_tag(f"S{slot_match.group(1)}", source="nui.strategy_id")

    raise ValueError(
        "Cannot derive NT order_id_tag: set strategy.order_id_tag explicitly "
        "or provide a nui.strategy_id with a known strategy slot prefix."
    )


def _derive_nt_strategy_id(strategy_path: str, strategy_config: dict[str, Any]) -> str:
    """Return the NT StrategyId used in event topics.

    NT publishes order/position events on ``events.*.<StrategyId>`` where the
    id is ``<component_id>-<order_id_tag>``. For this fleet the component id is
    the strategy class name unless ``strategy.strategy_id`` is explicitly set.
    """
    _module, _sep, class_name = str(strategy_path or "").partition(":")
    component_id = str(strategy_config.get("strategy_id") or class_name).strip()
    order_id_tag = str(strategy_config.get("order_id_tag") or "").strip()
    if not component_id or not order_id_tag:
        return ""
    return f"{component_id}-{order_id_tag}"


def _env_flag_enabled(name: str) -> bool:
    value = str(os.environ.get(name, "") or "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _build_strategy_config_dict(
    cfg: dict,
    dry_run: bool,
    demo: bool,
    testnet: bool,
) -> dict[str, Any]:
    """Build the effective strategy config passed into ImportableStrategyConfig."""
    strat_cfg = cfg.get("strategy", {})
    nui_cfg = cfg.get("nui", {})
    mode_str = _resolve_mode_str(dry_run, demo, testnet)
    nt_contract = build_nt_platform_contract(cfg, dry_run=dry_run, demo=demo, testnet=testnet)

    strategy_config_dict = dict(strat_cfg)
    # Phase E.5 (2026-06-22): NT StrategyId distinctness is enforced by the CI fleet
    # gate (tests/test_command_lifecycle_fleet_gate.py), NOT by pinning strategy_id
    # here. Pinning is infeasible against NT-core: StrategyConfig.strategy_id is typed
    # StrategyId (must contain a hyphen) and Strategy.__init__ builds
    # StrategyId(f"{component_id}-{order_id_tag}") where component_id = config.strategy_id
    # when set — so a bare class name fails the hyphen rule (fleet won't boot) and a
    # full id double-appends the tag (changes the live id). The id is therefore left
    # as NT derives it from the class name (component_id), and the gate fails loud if
    # two runnable strategies ever resolve to the same class-name component.
    if "order_id_tag" not in strategy_config_dict:
        strategy_config_dict["order_id_tag"] = _derive_order_id_tag(cfg)
    else:
        strategy_config_dict["order_id_tag"] = _validate_order_id_tag(
            strategy_config_dict["order_id_tag"],
            source="strategy.order_id_tag",
        )
    if nt_contract["strategy_oms_type"] is not None:
        strategy_config_dict["oms_type"] = nt_contract["strategy_oms_type"]
    if "contingent_orders" in nt_contract["capabilities"]:
        strategy_config_dict["manage_contingent_orders"] = True
    if "managed_gtd" in nt_contract["capabilities"]:
        strategy_config_dict["manage_gtd_expiry"] = True
    # `manage_stop=True` makes NT auto-call market_exit() during strategy.stop().
    # In container deployments that turns an ordinary restart/recompile into live
    # position flattening; the NUI bridge can already be stopped before those fills
    # are journaled. Keep it as an explicit operator action only.
    if (
        "native_stop" in nt_contract["capabilities"]
        and _env_flag_enabled("NTV3_ENABLE_NATIVE_STOP_ON_SHUTDOWN")
    ):
        strategy_config_dict["manage_stop"] = True
    if "external_order_claims" in nt_contract["capabilities"]:
        claims = _build_external_order_claims(cfg)
        if claims:
            strategy_config_dict["external_order_claims"] = claims
            log.info(
                f"[runner] external_order_claims: {len(claims)} instruments "
                f"registered for venue attribution"
            )
        else:
            log.warning(
                "[runner] nt.capabilities includes 'external_order_claims' but "
                "strategy.universe is empty (dynamic) — venue-reconciled "
                "positions will not carry strategy_id on this boot."
            )
    strategy_config_dict["dry_run"] = dry_run
    strategy_config_dict["nui_db_path"] = nui_cfg.get("db_path", "")
    strategy_config_dict["nui_strategy_id"] = nui_cfg.get("strategy_id", "")
    strategy_config_dict["nui_display_name"] = nui_cfg.get("display_name", "")
    strategy_config_dict["nui_version"] = nui_cfg.get("version", "1.0.0")
    strategy_config_dict["nui_mode"] = mode_str
    strategy_config_dict["nui_heartbeat_interval_m"] = nui_cfg.get("heartbeat_interval_m", 3)
    strategy_config_dict["nui_upnl_stream_interval_ms"] = int(
        nui_cfg.get("upnl_stream_interval_ms", 5000) or 5000,
    )
    strategy_config_dict["nui_upnl_stream_enabled"] = bool(
        nui_cfg.get("upnl_stream_enabled", True),
    )
    return strategy_config_dict


# AL-P1-CFG-003: Data engine config from YAML nt.data_engine section
_ALLOWED_DATA_ENGINE_KEYS = frozenset({
    "time_bars_skip_first_non_full_bar",
    "time_bars_interval_type",
    "time_bars_timestamp_on_close",
    "time_bars_build_with_no_updates",
    "time_bars_origin_offset",
    "time_bars_build_delay",
    "validate_data_sequence",              # AL-P2-DENG-001: reject out-of-order data in live mode
    "buffer_deltas",                       # AL-P2-DATA-003: buffer order book deltas until F_LAST
    "emit_quotes_from_book",               # DataEngineConfig: emit quotes from order book updates
    "emit_quotes_from_book_depths",        # DataEngineConfig: emit quotes from depth updates
})


def _build_data_engine_config(nt_cfg: dict):
    """Build LiveDataEngineConfig from nt.data_engine YAML section."""
    from nautilus_trader.config import LiveDataEngineConfig

    raw = nt_cfg.get("data_engine") or {}
    if not isinstance(raw, dict) or not raw:
        return LiveDataEngineConfig()
    filtered = {k: v for k, v in raw.items() if k in _ALLOWED_DATA_ENGINE_KEYS}
    unknown = sorted(set(raw) - _ALLOWED_DATA_ENGINE_KEYS)
    if unknown:
        log.warning(f"[runner] nt.data_engine ignoring unknown keys: {', '.join(unknown)}")
    return LiveDataEngineConfig(**filtered)


# AL-P2-DENG-004: MessageBusConfig from nt.message_bus YAML section.
# NT core ref: common/config.py:360-418.
def _build_message_bus_config(nt_cfg: dict):
    """Build MessageBusConfig from nt.message_bus YAML section.

    Returns None if no message_bus section is configured (NT uses defaults).
    """
    raw = nt_cfg.get("message_bus") or {}
    if not isinstance(raw, dict) or not raw:
        return None
    filtered = {k: v for k, v in raw.items() if k in _ALLOWED_MESSAGE_BUS_KEYS}
    unknown = sorted(set(raw) - _ALLOWED_MESSAGE_BUS_KEYS)
    if unknown:
        log.warning(f"[runner] nt.message_bus ignoring unknown keys: {', '.join(unknown)}")
    if not filtered:
        return None
    try:
        from nautilus_trader.common.config import DatabaseConfig, MessageBusConfig
        # WS-3 Option E (2026-05-03): coerce nested `database:` dict (from YAML)
        # to a `DatabaseConfig` object so MessageBusConfig accepts it. Without
        # this coercion, msgspec's struct decoding would either reject the
        # dict or pass it through as-is and the kernel's pyo3 dispatch at
        # kernel.py:290 would raise. NT-core uses this exact constructor
        # pattern in its own example configs.
        if "database" in filtered and isinstance(filtered["database"], dict):
            filtered["database"] = DatabaseConfig(**filtered["database"])
        msg_bus_cfg = MessageBusConfig(**filtered)
        _safe = {k: ("[redacted]" if k == "database" else v) for k, v in filtered.items()}
        log.info("[runner] MessageBusConfig: %s", _safe)
        return msg_bus_cfg
    except ImportError:
        log.warning("[runner] MessageBusConfig import failed — using defaults")
        return None


def _build_cache_config(nt_cfg: dict):
    """Build CacheConfig from nt.cache YAML section.

    Reads `nt.cache.database.type` and constructs the corresponding
    NT-core CacheConfig. Currently supported by upstream NT-core kernel:

      - "redis" — fully implemented in nautilus_trader/cache/database.pyx
                  + redis/cache.rs. This is the recommended cache
                  backing under WS-3 (see docs/WS3_OPTION_E_PLAN.md
                  Phase 5 — optional cache persistence).

      - "postgres" — NT-core kernel raises ValueError for this type at
                  v1.224.0..v1.226.0. CachePostgresAdapter exists in
                  the codebase but is partial (15 of 41 abstract
                  methods overridden). Attempted on canary 2026-05-02
                  via NT-V3 Patch 05 + Patch 06-stub strategy and
                  reverted same day — see PATCHES.md §05 for the
                  forensic trace. Don't set type=postgres unless a
                  future Patch 06 lands.

    Connection plumbing for redis: NT-core reads REDIS_HOST / REDIS_PORT
    env vars at boot (set on the docker-compose service env). The
    DatabaseConfig host/port fields are intentionally left None here so
    NT-core falls back to env vars.

    Returns None if no cache section is configured (NT-core boots with
    in-memory cache only — fast, no persistence across restart).
    """
    raw = nt_cfg.get("cache") or {}
    if not isinstance(raw, dict) or not raw:
        return None
    db_raw = raw.get("database") or {}
    if not isinstance(db_raw, dict) or not db_raw:
        return None
    db_type = str(db_raw.get("type", "")).lower()
    if db_type not in {"redis", "postgres"}:
        log.warning(
            f"[runner] nt.cache.database.type='{db_type}' is not supported "
            f"(want 'redis'); ignoring."
        )
        return None
    if db_type == "postgres":
        log.warning(
            "[runner] nt.cache.database.type='postgres' is NOT supported by "
            "pristine NT-core v1.224.0+; CachePostgresAdapter is partial. "
            "Strategy will crash at boot. See nautilus_core/PATCHES.md §05 "
            "for context. Falling back to in-memory cache."
        )
        return None
    try:
        from nautilus_trader.cache.config import CacheConfig
        from nautilus_trader.common.config import DatabaseConfig
        cache_cfg = CacheConfig(database=DatabaseConfig(type=db_type))
        log.info(f"[runner] CacheConfig: database.type={db_type} (env-var connection)")
        return cache_cfg
    except ImportError as exc:
        log.warning(f"[runner] CacheConfig import failed ({exc}) — using in-memory cache")
        return None


def validate_strategy_accounting_startup(cfg: dict) -> tuple[str, Any | None]:
    """Validate immutable Phase 3 mode/policy before any node can run."""
    accounting_mode = resolve_strategy_accounting_mode()
    capital_raw = cfg.get("capital")
    if capital_raw is None:
        if accounting_mode != "off":
            raise ValueError(
                "capital block is required when STRATEGY_ACCOUNTING_MODE is not off"
            )
        return accounting_mode, None

    policy = parse_capital_policy(capital_raw)
    expected_pool = {
        "futures": "binance_usdtm_futures",
        "spot": "binance_spot",
    }.get(str(cfg.get("account", "")).lower())
    if expected_pool is not None and policy.pool != expected_pool:
        raise ValueError(
            f"capital.pool {policy.pool!r} does not match account {cfg.get('account')!r}"
        )
    return accounting_mode, policy


def build_nui_runtime_metadata(
    cfg: dict,
    dry_run: bool,
    demo: bool,
    testnet: bool,
) -> dict[str, Any]:
    """
    Build the effective runtime config metadata published to NautilusUI.

    This makes the deployed YAML the source of truth for config displays, rather
    than relying on strategy-class defaults or container-local file discovery.
    """
    strategy_config = _build_strategy_config_dict(cfg, dry_run, demo, testnet)
    nt_contract = build_nt_platform_contract(cfg, dry_run=dry_run, demo=demo, testnet=testnet)
    metadata = {
        key: value
        for key, value in strategy_config.items()
        if not key.startswith("nui_") and _is_public_metadata_key(key)
    }
    metadata["account"] = cfg.get("account", "")
    metadata["strategy_path"] = cfg.get("strategy_path", "")
    metadata["config_path"] = cfg.get("config_path", "")
    metadata["runtime_mode"] = _resolve_mode_str(dry_run, demo, testnet)
    metadata["nt_core_build_mode"] = _nt_core_build_mode()
    metadata["config_source"] = "deployment_yaml"
    metadata["oms_type"] = nt_contract["oms_type"]
    metadata["nt_capabilities"] = list(nt_contract["capabilities"])
    metadata["exec_reconciliation"] = (
        _trusted_nt_core_build_available()
        and nt_contract["exec_engine"].get("reconciliation", True)
    )
    metadata["operator_reduce_enabled"] = _trusted_nt_core_build_available()
    metadata["risk_bypass"] = nt_contract["risk_engine"].get("bypass", False)
    if "open_check_interval_secs" in nt_contract["exec_engine"]:
        metadata["exec_open_check_interval_secs"] = nt_contract["exec_engine"]["open_check_interval_secs"]
    if "position_check_interval_secs" in nt_contract["exec_engine"]:
        metadata["exec_position_check_interval_secs"] = nt_contract["exec_engine"]["position_check_interval_secs"]
    # G6 / K-05: surface all three rate/notional keys to UI metadata, not
    # only submit_rate (F4.1). Makes the full risk envelope visible in NUI.
    if "max_order_submit_rate" in nt_contract["risk_engine"]:
        metadata["risk_max_order_submit_rate"] = nt_contract["risk_engine"]["max_order_submit_rate"]
    if "max_order_modify_rate" in nt_contract["risk_engine"]:
        metadata["risk_max_order_modify_rate"] = nt_contract["risk_engine"]["max_order_modify_rate"]
    # Phase I (I-1b): surface the never-drop safety lane envelope (default-aware).
    metadata["risk_max_order_submit_safety_rate"] = nt_contract["risk_engine"].get(
        "max_order_submit_safety_rate", "50/00:00:01"
    )
    metadata["risk_throttle_exempt_reduce_only"] = nt_contract["risk_engine"].get(
        "throttle_exempt_reduce_only", False
    )
    metadata["risk_safety_backlog_warning_threshold"] = nt_contract["risk_engine"].get(
        "safety_backlog_warning_threshold", 50
    )
    metadata["risk_safety_backlog_critical_threshold"] = nt_contract["risk_engine"].get(
        "safety_backlog_critical_threshold", 100
    )
    metadata["risk_safety_backlog_max_threshold"] = nt_contract["risk_engine"].get(
        "safety_backlog_max_threshold", 250
    )
    metadata["risk_safety_backlog_block_non_safety_at_max"] = nt_contract["risk_engine"].get(
        "safety_backlog_block_non_safety_at_max", True
    )
    if "max_notional_per_order" in nt_contract["risk_engine"]:
        metadata["risk_max_notional_per_order"] = nt_contract["risk_engine"]["max_notional_per_order"]
    if nt_contract["venue_oms_types"]:
        metadata["venue_oms_types"] = nt_contract["venue_oms_types"]

    accounting_mode, policy = validate_strategy_accounting_startup(cfg)
    metadata["strategy_accounting_mode"] = accounting_mode
    if policy is not None:
        allocation_text = (
            "" if policy.allocation_pct is None else format(policy.allocation_pct, "f")
        )
        fraction_text = (
            "" if policy.slicing.fraction is None else format(policy.slicing.fraction, "f")
        )
        metadata.update({
            "capital_pool": policy.pool,
            "capital_allocation_pct": allocation_text,
            "capital_compounding": policy.compounding,
            "capital_compounding_enabled": policy.compounding_enabled,
            "capital_safety_buffer_pct": format(policy.safety_buffer_pct, "f"),
            "capital_sizing_basis": policy.sizing_basis,
            "capital_slicing_mode": policy.slicing.mode,
            "capital_slicing_fraction": fraction_text,
            "capital_policy_hash": policy.policy_hash,
        })
        blockers: list[str] = []
        if policy.allocation_pct is None:
            blockers.append("allocation_pct_missing")
        strategy_id = str((cfg.get("nui", {}) or {}).get("strategy_id", "") or "")
        if accounting_mode != "off" and strategy_id:
            claim_diagnostics = _pg_exact_claim_diagnostics_for_strategy(strategy_id)
            if claim_diagnostics["display_blocked"]:
                blocker = (
                    "claim_lookup_unavailable"
                    if not claim_diagnostics["lookup_available"]
                    else "exact_side_claim_conflict"
                )
                blockers.append(blocker)
            metadata["strategy_claim_exact_count"] = len(claim_diagnostics["exact_claims"])
            metadata["strategy_claim_conflict_count"] = len(claim_diagnostics["conflicts"])
        if accounting_mode == "display":
            # Task 3.1 does not activate/version allocations or attest the
            # epoch/reconciliation/external-activity prerequisites.  Later
            # Phase 3 projection work replaces this conservative blocker with
            # the authoritative prerequisite result; never infer readiness
            # from a YAML percentage alone.
            blockers.append("authoritative_prerequisites_unverified")
        metadata["strategy_accounting_display_blockers"] = blockers
        metadata["strategy_accounting_display_available"] = (
            accounting_mode == "display" and not blockers
        )
    if "initial_equity" in metadata:
        initial_equity = float(metadata["initial_equity"])
        if accounting_mode == "off":
            metadata.update({
                "capital_model": "initial_equity",
                "capital_config_key": "initial_equity",
                "configured_capital": initial_equity,
                "configured_capital_label": "Initial Equity",
                "configured_capital_currency": "USD",
            })
        else:
            metadata.pop("initial_equity", None)
            metadata["simulation_initial_equity"] = initial_equity
            metadata["initial_equity_scope"] = "simulation_only"
    elif "notional_usdt" in metadata:
        notional_usdt = float(metadata["notional_usdt"])
        assets = strategy_config.get("assets") or strategy_config.get("asset_pairs") or ()
        configured_assets = len(assets)
        configured_capital = (
            notional_usdt * configured_assets if configured_assets else notional_usdt
        )
        gross_notional = (
            notional_usdt * configured_assets * 2 if configured_assets else notional_usdt * 2
        )
        metadata.update({
            "capital_model": "notional_usdt",
            "capital_config_key": "notional_usdt",
            "configured_assets": configured_assets,
            "configured_capital": configured_capital,
            "configured_capital_label": "Configured Capital",
            "configured_capital_currency": "USDT",
            "gross_notional_usdt": gross_notional,
        })

    return metadata


def _metadata_value_to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value)
    return str(value)


_MANAGED_CAPITAL_METADATA_KEYS = frozenset({
    "initial_equity",
    "simulation_initial_equity",
    "initial_equity_scope",
    "capital_model",
    "capital_config_key",
    "configured_assets",
    "configured_capital",
    "configured_capital_label",
    "configured_capital_currency",
    "gross_notional_usdt",
    "capital_pool",
    "capital_allocation_pct",
    "capital_compounding",
    "capital_compounding_enabled",
    "capital_safety_buffer_pct",
    "capital_sizing_basis",
    "capital_slicing_mode",
    "capital_slicing_fraction",
    "capital_policy_hash",
    "strategy_accounting_display_blockers",
    "strategy_accounting_display_available",
    "strategy_claim_exact_count",
    "strategy_claim_conflict_count",
})


def _stale_capital_metadata_keys(metadata: dict[str, Any]) -> list[str]:
    return sorted(
        f"config_{key}"
        for key in _MANAGED_CAPITAL_METADATA_KEYS
        if key not in metadata
    )


def write_nui_runtime_metadata(
    db_path: str,
    strategy_id: str,
    metadata: dict[str, Any],
) -> None:
    """Upsert flattened runtime config into NautilusUI metadata as config_* keys."""
    if not db_path or not strategy_id:
        return

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                strategy_id TEXT NOT NULL,
                key         TEXT NOT NULL,
                value       TEXT,
                updated_at  REAL,
                PRIMARY KEY (strategy_id, key)
            )
            """
        )
        now = time.time()
        rows = [
            (strategy_id, f"config_{key}", _metadata_value_to_text(value), now)
            for key, value in metadata.items()
        ]
        stale_keys = _stale_capital_metadata_keys(metadata)
        if stale_keys:
            placeholders = ",".join("?" for _ in stale_keys)
            conn.execute(
                f"DELETE FROM metadata WHERE strategy_id = ? AND key IN ({placeholders})",
                (strategy_id, *stale_keys),
            )
        conn.executemany(
            """
            INSERT INTO metadata (strategy_id, key, value, updated_at)
            VALUES (?,?,?,?)
            ON CONFLICT(strategy_id, key) DO UPDATE SET
                value      = excluded.value,
                updated_at = excluded.updated_at
            """,
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def write_nui_runtime_metadata_pg(
    dsn: str,
    strategy_id: str,
    metadata: dict[str, Any],
) -> None:
    """Upsert flattened runtime config into the PG-canonical NUI metadata table."""
    if not dsn or not strategy_id:
        return

    now = time.time()
    rows = [
        (strategy_id, f"config_{key}", _metadata_value_to_text(value), now)
        for key, value in metadata.items()
    ]

    conn = _pg_connect(dsn)
    try:
        with conn.cursor() as cur:
            stale_keys = _stale_capital_metadata_keys(metadata)
            if stale_keys:
                cur.execute(
                    "DELETE FROM metadata WHERE strategy_id = %s AND key = ANY(%s)",
                    (strategy_id, stale_keys),
                )
            if rows:
                cur.executemany(
                    """
                    INSERT INTO metadata (strategy_id, key, value, updated_at)
                    -- T-P2-05: metadata.updated_at is timestamptz; the 4th bind is a
                    -- float epoch (time.time()) → cast on the PG side. (The SQLite
                    -- fallback above is untyped and binds the float directly.)
                    VALUES (%s,%s,%s,to_timestamp(%s))
                    ON CONFLICT(strategy_id, key) DO UPDATE SET
                        value      = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def publish_nui_runtime_metadata(
    cfg: dict,
    dry_run: bool,
    demo: bool,
    testnet: bool,
) -> bool:
    """Publish the effective deployed config to NautilusUI if NUI is configured."""
    nui_cfg = cfg.get("nui", {})
    db_path = str(nui_cfg.get("db_path", "") or "")
    strategy_id = str(nui_cfg.get("strategy_id", "") or "")
    if not strategy_id:
        return False

    metadata = build_nui_runtime_metadata(cfg, dry_run, demo, testnet)
    dsn, _src = _read_dsn_from_file_env("POSTGRES_DSN_FILE", "pg_strategy_dsn")
    if dsn:
        write_nui_runtime_metadata_pg(dsn, strategy_id, metadata)
        return True
    if not db_path:
        return False
    write_nui_runtime_metadata(db_path, strategy_id, metadata)
    return True


# ---------------------------------------------------------------------------
# Credential handling — Docker secrets with env var fallback
# ---------------------------------------------------------------------------
def _read_secret(name: str, env_fallback: str = "") -> str:
    """Read credential from Docker secret file at /run/secrets/<name>.

    Precedence:
      1. /run/secrets/<name>       — Docker secret file (production)
      2. os.environ[env_fallback]  — env var (local dev without Docker)
      3. ""                        — missing (caller decides if fatal)

    Never logs the value — only presence/absence.
    """
    p = Path(f"/run/secrets/{name}")
    if p.exists():
        val = p.read_text().strip()
        if val:
            return val
    if env_fallback:
        return os.environ.get(env_fallback, "")
    return ""


# ---------------------------------------------------------------------------
# Account type → Binance client configuration
# ---------------------------------------------------------------------------
_VALID_ACCOUNTS = ("futures", "spot", "dual")


def _build_data_clients(
    account: str,
    universe: list[str],
    symbol_map: dict,
    api_key: str | None,
    api_secret: str | None,
    environment,
) -> dict:
    """Build BinanceDataClientConfig dict keyed by venue string.

    When universe is non-empty, only those instruments are loaded (faster startup).
    When universe is empty, load_all=True for dynamic discovery at runtime.
    """
    from nautilus_trader.adapters.binance.config import BinanceDataClientConfig
    from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment
    from nautilus_trader.config import InstrumentProviderConfig
    from nautilus_trader.model.identifiers import InstrumentId
    from nautilus_trader.model.venues import Venue

    clients: dict = {}

    # Pin HTTP to canonical demo-fapi host on DEMO; leave WS at NT defaults
    # (stream.binancefuture.com works for demo listen-key + market streams).
    fut_http = None
    if environment == BinanceEnvironment.DEMO:
        from strategies.shared.environment_loader import binance_futures_http
        fut_http = binance_futures_http("demo")

    if account == "futures":
        provider = InstrumentProviderConfig(load_all=True)

        clients["BINANCE"] = BinanceDataClientConfig(
            api_key=api_key,
            api_secret=api_secret,
            account_type=BinanceAccountType.USDT_FUTURES,
            instrument_provider=provider,
            environment=environment,
            base_url_http=fut_http,
        )

    elif account == "spot":
        # Mirror the exec-client SPOT branch (_build_exec_clients): when the
        # strategy provides a static `universe:`, restrict the data client's
        # instrument provider to those IDs only. Otherwise NT loads ALL
        # Binance SPOT instruments (~3590), which takes 8-9 min on the demo
        # cluster and routinely races NT5's `timeout_connection`, causing
        # `Strategy.on_start` to never fire (the 2026-05-26 ns4dca-ctl chronic
        # `unhealthy` regression). `load_all=True` is preserved only when the
        # strategy declares an empty universe for dynamic discovery at runtime.
        _sym_map = symbol_map or {}
        if universe:
            _spot_data_ids = frozenset(
                InstrumentId.from_str(f"{_sym_map.get(s, s)}USDT.BINANCE")
                for s in universe
            )
            provider = InstrumentProviderConfig(load_ids=_spot_data_ids)
        else:
            provider = InstrumentProviderConfig(load_all=True)

        clients["BINANCE"] = BinanceDataClientConfig(
            api_key=api_key,
            api_secret=api_secret,
            account_type=BinanceAccountType.SPOT,
            instrument_provider=provider,
            environment=environment,
        )

    elif account == "dual":
        # Spot venue
        spot_provider = InstrumentProviderConfig(load_all=True)

        clients["BINANCE_SPOT"] = BinanceDataClientConfig(
            api_key=api_key,
            api_secret=api_secret,
            account_type=BinanceAccountType.SPOT,
            venue=Venue("BINANCE_SPOT"),
            instrument_provider=spot_provider,
            environment=environment,
        )

        # Futures venue
        fut_provider = InstrumentProviderConfig(load_all=True)

        clients["BINANCE_FUTURES"] = BinanceDataClientConfig(
            api_key=api_key,
            api_secret=api_secret,
            account_type=BinanceAccountType.USDT_FUTURES,
            venue=Venue("BINANCE_FUTURES"),
            instrument_provider=fut_provider,
            environment=environment,
            base_url_http=fut_http,
        )

    return clients


# Binance Futures Demo HTTP host now lives in
# strategies/shared/environment_loader.BINANCE_ENVS["demo"]["futures_http"].
# WebSocket host is intentionally NOT pinned here — NT's default
# stream.binancefuture.com handles listen-key + market streams for demo.
# The demo-fapi.binance.com/ws-fapi/v1 endpoint is the signed-WS API
# (different contract) and rejects NT's listen-key handshake with HTTP 403.
# See 2026-04-14 futures leverage fix audit.


def _build_exec_clients(
    account: str,
    api_key: str,
    api_secret: str,
    environment,
    *,
    universe: list | None = None,
    symbol_map: dict | None = None,
    futures_leverages: dict | None = None,
    futures_margin_types: dict | None = None,
    adapter_overrides: dict | None = None,
) -> dict:
    """Build BinanceExecClientConfig dict keyed by venue string.

    RR-W0-006: futures_leverages and futures_margin_types are passed through
    to BinanceExecClientConfig for explicit leverage/margin control.
    NT types: dict[BinanceSymbol, PositiveInt] and
    dict[BinanceSymbol, BinanceFuturesMarginType] (adapters/binance/config.py:220-221).

    AL-P1-ADPT-001..002: adapter_overrides are validated keys from nt.adapter
    YAML section, passed through to BinanceExecClientConfig constructor
    (e.g. treat_expired_as_canceled, use_position_ids).
    """
    from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
    from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment
    from nautilus_trader.config import InstrumentProviderConfig
    from nautilus_trader.model.venues import Venue

    clients: dict = {}
    adpt_kw: dict = dict(adapter_overrides or {})

    # Pin HTTP only; leave WS at NT defaults (see URL constants above).
    fut_http = None
    if environment == BinanceEnvironment.DEMO:
        from strategies.shared.environment_loader import binance_futures_http
        fut_http = binance_futures_http("demo")

    # RR-W0-006: Build optional futures kwargs for BinanceExecClientConfig.
    # Only included for futures accounts. None values are not passed.
    fut_kwargs: dict = {}
    if futures_leverages:
        fut_kwargs["futures_leverages"] = futures_leverages
    if futures_margin_types:
        fut_kwargs["futures_margin_types"] = futures_margin_types
    # G0 (2026-07-03): account-wide default margin type — env-gated for a per-node
    # canary rollout. `FUTURES_DEFAULT_MARGIN_TYPE=ISOLATED` enforces ISOLATED on every
    # futures symbol (new entries switched before their first entry; existing CROSS
    # positions migrate when they next go flat — G0-C). Unset → no change (default).
    # Enable per node only after the H3 per-strategy sizing sign-off (docs/dev_plan/10d).
    _g0_dmt = os.environ.get("FUTURES_DEFAULT_MARGIN_TYPE", "").strip().upper()
    if _g0_dmt in ("ISOLATED", "CROSS", "CROSSED"):
        from nautilus_trader.adapters.binance.futures.enums import BinanceFuturesMarginType
        fut_kwargs["futures_default_margin_type"] = (
            BinanceFuturesMarginType.ISOLATED
            if _g0_dmt == "ISOLATED"
            else BinanceFuturesMarginType.CROSS
        )

    if account == "futures":
        clients["BINANCE"] = BinanceExecClientConfig(
            api_key=api_key,
            api_secret=api_secret,
            account_type=BinanceAccountType.USDT_FUTURES,
            instrument_provider=InstrumentProviderConfig(load_all=True),
            environment=environment,
            # Binance demo/mainnet account is in Hedge Mode (dualSidePosition=true).
            # NT's BinanceFuturesExecutionClient._init_dual_side_position() fails
            # connect if use_reduce_only is True while the account is in hedge mode:
            # position direction is expressed via positionSide, not reduceOnly.
            # Without this override every futures strategy fails to connect.
            use_reduce_only=False,
            base_url_http=fut_http,
            **fut_kwargs,
            **adpt_kw,
        )

    elif account == "spot":
        _sym_map = symbol_map or {}
        if universe:
            from nautilus_trader.model.identifiers import InstrumentId
            _spot_ids = frozenset(
                InstrumentId.from_str(f"{_sym_map.get(s, s)}USDT.BINANCE")
                for s in universe
            )
            _spot_provider = InstrumentProviderConfig(load_ids=_spot_ids)
        else:
            _spot_provider = InstrumentProviderConfig(load_all=True)
        clients["BINANCE"] = BinanceExecClientConfig(
            api_key=api_key,
            api_secret=api_secret,
            account_type=BinanceAccountType.SPOT,
            instrument_provider=_spot_provider,
            environment=environment,
            **adpt_kw,
        )

    elif account == "dual":
        clients["BINANCE_SPOT"] = BinanceExecClientConfig(
            api_key=api_key,
            api_secret=api_secret,
            account_type=BinanceAccountType.SPOT,
            venue=Venue("BINANCE_SPOT"),
            instrument_provider=InstrumentProviderConfig(load_all=True),
            environment=environment,
            **adpt_kw,
        )
        clients["BINANCE_FUTURES"] = BinanceExecClientConfig(
            api_key=api_key,
            api_secret=api_secret,
            account_type=BinanceAccountType.USDT_FUTURES,
            venue=Venue("BINANCE_FUTURES"),
            instrument_provider=InstrumentProviderConfig(load_all=True),
            environment=environment,
            # See comment in "futures" branch above — hedge mode requires
            # use_reduce_only=False.
            use_reduce_only=False,
            base_url_http=fut_http,
            **fut_kwargs,
            **adpt_kw,
        )

    return clients


def _position_readiness_v1_available() -> bool:
    """Return whether the imported core exposes the complete public v1 boundary."""
    try:
        from nautilus_trader.execution.messages import GeneratePositionReadiness
        from nautilus_trader.execution.reports import PositionReadinessEnvelope
        from nautilus_trader.execution.reports import PositionReadinessHealth
        from nautilus_trader.execution.reports import PositionReadinessOutcome
        from nautilus_trader.execution.reports import PositionReadinessRequest
        from nautilus_trader.execution.reports import PositionReportProvenance
        from nautilus_trader.live.execution_engine import LiveExecutionEngine
    except (AttributeError, ImportError):
        return False

    return (
        GeneratePositionReadiness is not None
        and PositionReadinessEnvelope is not None
        and PositionReadinessHealth is not None
        and PositionReadinessOutcome is not None
        and PositionReadinessRequest is not None
        and PositionReportProvenance is not None
        and callable(getattr(LiveExecutionEngine, "generate_position_readiness", None))
    )


def _is_approved_binance_futures_readiness_client(config: object) -> bool:
    """Return whether config is the sole Phase 1 adapter capability."""
    try:
        from nautilus_trader.adapters.binance.common.enums import BinanceAccountType
        from nautilus_trader.adapters.binance.config import BinanceExecClientConfig
    except ImportError:
        return False

    return (
        type(config) is BinanceExecClientConfig
        and config.account_type is BinanceAccountType.USDT_FUTURES
    )


def _disabled_position_readiness(reason: str) -> _PositionReadinessDecision:
    return _PositionReadinessDecision(False, None, None, reason)


def _resolve_position_readiness_decision(
    *,
    nui_strategy_id: str,
    dry_run: bool,
    account: str,
    exec_clients: dict,
    strategy_config: dict[str, Any],
    core_v1_available: bool | None = None,
) -> _PositionReadinessDecision:
    """Resolve the exact, code-approved readiness route without inference."""
    if type(nui_strategy_id) is not str or not nui_strategy_id.strip():
        return _disabled_position_readiness("no_nui_actor")
    if dry_run:
        return _disabled_position_readiness("dry_run")

    available = _position_readiness_v1_available() if core_v1_available is None else core_v1_available
    if available is not True:
        return _disabled_position_readiness("core_v1_unavailable")
    if (
        strategy_config.get("use_uuid_client_order_ids", False) is not False
        or strategy_config.get("use_hyphens_in_client_order_ids", True) is not True
    ):
        return _disabled_position_readiness("unsupported_order_id_format")
    if nui_strategy_id.strip() not in _POSITION_READINESS_V1_APPROVED_NUI_STRATEGIES:
        return _disabled_position_readiness("unsupported_strategy_capability")
    if type(exec_clients) is not dict or len(exec_clients) != 1:
        return _disabled_position_readiness("ambiguous_execution_clients")

    raw_client_id, client_config = next(iter(exec_clients.items()))
    if (
        account != "futures"
        or type(raw_client_id) is not str
        or raw_client_id != "BINANCE"
        or not _is_approved_binance_futures_readiness_client(client_config)
    ):
        return _disabled_position_readiness("unsupported_adapter_capability")

    return _PositionReadinessDecision(True, "BINANCE", 1, None)


_IDENTITY_REPAIR_EXECUTOR_DSN_FILE_ENV = "IDENTITY_REPAIR_EXECUTOR_DSN_FILE"
_IDENTITY_REPAIR_EXECUTOR_DSN_FILE_FALLBACK = "/run/secrets/pg_identity_repair_executor_dsn"


def _resolve_identity_repair_executor_dsn_file(
    *,
    position_readiness_decision: _PositionReadinessDecision,
    nui_strategy_id: str,
) -> str:
    """Return only the path of a dedicated executor secret, never its value.

    This is deliberately a capability input, not a secret loader.  The
    executor transport owns opening the file at a later integration boundary.
    Disabled readiness and absent NUI actors must not even inspect candidates.
    """
    if not position_readiness_decision.enabled or not nui_strategy_id.strip():
        return ""

    candidates = []
    explicit = os.environ.get(_IDENTITY_REPAIR_EXECUTOR_DSN_FILE_ENV, "")
    if explicit.strip():
        candidates.append(explicit.strip())
    candidates.append(_IDENTITY_REPAIR_EXECUTOR_DSN_FILE_FALLBACK)

    for candidate in candidates:
        path = Path(candidate)
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            continue
        try:
            mode = path.stat().st_mode
        except OSError:
            continue
        if mode & 0o444 == 0:
            continue
        return str(path)
    return ""


def _validate_built_node_identity(
    node,
    *,
    expected_nt_strategy_id: str,
    position_readiness_decision: _PositionReadinessDecision,
) -> None:
    """Fail closed when built core identity differs from the routed identity."""
    actual_strategy_ids = [str(value) for value in node.kernel.trader.strategy_ids()]
    if len(actual_strategy_ids) != 1:
        raise RuntimeError(
            "Identity readiness requires exactly one runtime strategy; "
            f"found {actual_strategy_ids!r}",
        )
    if actual_strategy_ids[0] != expected_nt_strategy_id:
        raise RuntimeError(
            "Identity readiness runtime StrategyId mismatch: "
            f"expected {expected_nt_strategy_id!r}, found {actual_strategy_ids[0]!r}",
        )

    if not position_readiness_decision.enabled:
        return

    registered = node.kernel.exec_engine.registered_clients
    if callable(registered):
        registered = registered()
    actual_client_ids = [str(value) for value in registered]
    if len(actual_client_ids) != 1:
        raise RuntimeError(
            "Identity readiness requires exactly one execution client; "
            f"found {actual_client_ids!r}",
        )
    if actual_client_ids[0] != position_readiness_decision.client_id:
        raise RuntimeError(
            "Identity readiness execution ClientId mismatch: "
            f"expected {position_readiness_decision.client_id!r}, "
            f"found {actual_client_ids[0]!r}",
        )


# ---------------------------------------------------------------------------
# A4.T6 — RX-6 in-container supervisor wrapper
# ---------------------------------------------------------------------------
# NautilusTrader's TradingNode can call Strategy.on_start more than once
# during a single container life (re-entry after recoverable errors). When
# this happens silently, `docker inspect RestartCount` stays at 0 and the
# external health-monitor sees a "healthy" container that is in fact
# repeatedly crashing inside. Per COMPLEXITY_REDESIGN_PLAN_A_B_BPLUS_2026_05_20
# §4.5.6 (A4.T6 / IMP-4 / RX-6), wrap on_start to:
#   (a) emit a structured log line counting attempts in a sliding 60s window
#       so an external scanner (NT-V3 ops/health-monitor) can detect the
#       hidden retry storm,
#   (b) os._exit(2) after the 3rd attempt in a 60s window so docker's
#       RestartCount finally reflects truth and the existing external
#       restart-alert path fires.
#
# Substrate note: the canonical plan specifies a Prometheus counter, but
# this fleet has no Prometheus stack — the structured log line is the
# Phase-A-compatible substitute. See HANDOVER_2026_05_30_POLISH_BATCH.md
# next-session pickup decision.
_SUPERVISOR_WINDOW_SECS = 60.0
_SUPERVISOR_MAX_ATTEMPTS_IN_WINDOW = 3
_SUPERVISOR_LOG_PREFIX = "[supervisor]"


def _supervisor_record_attempt(
    attempts: deque,
    lock: threading.Lock,
    now: float,
) -> int:
    """Append `now` to the sliding window, drop entries older than the
    window, and return the count currently in-window. Thread-safe via the
    caller-supplied lock."""
    with lock:
        attempts.append(now)
        cutoff = now - _SUPERVISOR_WINDOW_SECS
        while attempts and attempts[0] < cutoff:
            attempts.popleft()
        return len(attempts)


def _supervisor_exit(code: int = 2) -> None:
    """Force-terminate the container. Uses os._exit to bypass NT cleanup
    so the strategy framework cannot recover and reschedule on_start."""
    os._exit(code)


def wrap_strategy_on_start_with_supervisor(
    cls,
    alias: str,
    *,
    exit_hook=None,
    log_hook=None,
) -> None:
    """Monkeypatch `cls.on_start` to count attempts and exit on storm.

    Parameters
    ----------
    cls : type
        Strategy class (a NautilusTrader Strategy subclass).
    alias : str
        Stable identifier used by the external scanner to attribute
        attempts to a specific strategy. Should equal nui.strategy_id.
    exit_hook : callable, optional
        Override for the exit primitive. Defaults to _supervisor_exit.
        Tests inject a counter instead of terminating the process.
    log_hook : callable, optional
        Override for the log emitter. Defaults to the module logger's
        info / critical methods. Tests inject a list collector to assert
        line format.

    Notes
    -----
    The decorator is idempotent: wrapping a class twice is a no-op.
    """
    if getattr(cls, "_supervisor_wrapped", False):
        return

    original_on_start = cls.on_start
    attempts: deque[float] = deque()
    lock = threading.Lock()

    def emit_info(line: str) -> None:
        if log_hook is not None:
            log_hook("info", line)
        else:
            log.info(line)

    def emit_critical(line: str) -> None:
        if log_hook is not None:
            log_hook("critical", line)
        else:
            log.critical(line)

    def supervised_on_start(self, *args, **kwargs):
        now = time.time()
        count = _supervisor_record_attempt(attempts, lock, now)
        emit_info(
            f"{_SUPERVISOR_LOG_PREFIX} strategy={alias} on_start_attempt={count} "
            f"within_60s={count}"
        )
        if count >= _SUPERVISOR_MAX_ATTEMPTS_IN_WINDOW:
            emit_critical(
                f"{_SUPERVISOR_LOG_PREFIX} strategy={alias} RX-6 trip "
                f"({count} attempts in {_SUPERVISOR_WINDOW_SECS:.0f}s) — "
                f"exiting container so docker RestartCount reflects truth"
            )
            (exit_hook or _supervisor_exit)(2)
        return original_on_start(self, *args, **kwargs)

    supervised_on_start.__name__ = original_on_start.__name__
    supervised_on_start.__qualname__ = original_on_start.__qualname__
    cls.on_start = supervised_on_start
    cls._supervisor_wrapped = True
    cls._supervisor_attempts = attempts
    cls._supervisor_lock = lock


def install_supervisor_wrapper(strategy_path: str, alias: str) -> bool:
    """Load `module:Class` and wrap its on_start. Returns True on success."""
    if ":" not in strategy_path:
        log.warning(
            "%s skipped wrapping %r: strategy_path missing ':Class' suffix",
            _SUPERVISOR_LOG_PREFIX,
            strategy_path,
        )
        return False
    module_name, _, class_name = strategy_path.partition(":")
    try:
        module = importlib.import_module(module_name)
        cls = getattr(module, class_name)
    except (ImportError, AttributeError) as exc:
        log.warning(
            "%s skipped wrapping %s: %s",
            _SUPERVISOR_LOG_PREFIX,
            strategy_path,
            exc,
        )
        return False
    if not hasattr(cls, "on_start"):
        log.warning(
            "%s skipped wrapping %s: no on_start attribute",
            _SUPERVISOR_LOG_PREFIX,
            strategy_path,
        )
        return False
    wrap_strategy_on_start_with_supervisor(cls, alias)
    log.info(
        "%s installed for strategy=%s class=%s",
        _SUPERVISOR_LOG_PREFIX,
        alias,
        strategy_path,
    )
    return True


# ---------------------------------------------------------------------------
# TradingNode builder
# ---------------------------------------------------------------------------
def build_trading_node(
    cfg: dict,
    dry_run: bool,
    demo: bool,
    testnet: bool,
):
    """Build a NautilusTrader TradingNode from a YAML config dict.

    Parameters
    ----------
    cfg : dict
        Full YAML config (must contain strategy_path, config_path, account).
    dry_run : bool
        If True, data clients only — no exec clients, no orders.
    demo : bool
        If True, connect to Binance Demo Trading (demo.binance.com).
    testnet : bool
        If True, connect to legacy Binance testnet.

    Returns
    -------
    TradingNode
        Fully configured node ready for .build() and .run().
    """
    from nautilus_trader.live.node import TradingNode
    from nautilus_trader.config import (
        TradingNodeConfig,
        ImportableStrategyConfig,
        ImportableActorConfig,
        LoggingConfig,
        LiveExecEngineConfig,
        LiveRiskEngineConfig,
    )
    from nautilus_trader.adapters.binance.common.enums import BinanceEnvironment

    # ── Required top-level fields ─────────────────────────────────────────
    strategy_path = cfg["strategy_path"]
    config_path = cfg["config_path"]
    account = cfg["account"]

    strat_cfg = cfg.get("strategy", {})
    nui_cfg = cfg.get("nui", {})

    # Universe — supports both "universe" (S6/S1/S13) and "assets" (S7) keys
    universe = strat_cfg.get("universe") or strat_cfg.get("assets") or []

    # Symbol map — optional per-account ticker overrides (e.g. PEPE→1000PEPE)
    symbol_map = cfg.get("symbol_map", {})

    # ── Environment ───────────────────────────────────────────────────────
    if demo:
        environment = BinanceEnvironment.DEMO
    elif testnet:
        environment = BinanceEnvironment.TESTNET
    else:
        environment = BinanceEnvironment.LIVE

    # Materialize per-mode URLs into os.environ so strategy-level helpers
    # (shared/environment_loader.read_binance_credentials, each strategy's
    # _read_binance_credentials fallback) pick up the right REST host
    # without per-strategy wiring. Without this, on_start re-configures
    # the FuturesRiskClient against production fapi.binance.com and demo
    # keys fail with -2015.
    from strategies.shared.environment_loader import (
        apply_env_defaults as _apply_loader_env,
        resolve_mode as _resolve_loader_mode,
    )
    _apply_loader_env(_resolve_loader_mode(demo=demo, testnet=testnet))

    # ── Credentials ───────────────────────────────────────────────────────
    api_key = _read_secret("binance_api_key", "BINANCE_API_KEY")
    api_secret = _read_secret("binance_api_secret", "BINANCE_API_SECRET")
    data_api_key = api_key if not dry_run else None
    data_api_secret = api_secret if not dry_run else None

    # ── Strategy config dict ──────────────────────────────────────────────
    # Start with the full strategy: section from YAML, then add runtime fields.
    # The StrategyConfig class (specified by config_path) validates and uses
    # only the fields it declares — extra keys are silently ignored by msgspec.
    strategy_config_dict = _build_strategy_config_dict(cfg, dry_run, demo, testnet)

    # ── Trader ID ─────────────────────────────────────────────────────────
    # Derived from NUI strategy_id (e.g. "at_v11_ho_binance_nt" → "AT-V11-HO-BINANCE-NT")
    raw_id = nui_cfg.get("strategy_id", "NAUTILUS")
    trader_id = raw_id.upper().replace("_", "-")[:32]  # NT max 32 chars

    # ── Data clients ──────────────────────────────────────────────────────
    data_clients = _build_data_clients(
        account=account,
        universe=universe,
        symbol_map=symbol_map,
        api_key=data_api_key,
        api_secret=data_api_secret,
        environment=environment,
    )

    # ── Exec clients (omitted in dry-run) ─────────────────────────────────
    exec_clients: dict = {}
    exec_engine_cfg = None
    risk_engine_cfg = None

    if not dry_run:
        # RR-W0-006: Read optional leverage/margin overrides from nt: section.
        # NT types: dict[BinanceSymbol, PositiveInt] and
        # dict[BinanceSymbol, BinanceFuturesMarginType].
        nt_cfg = cfg.get("nt", {})
        # AL-P1-ADPT-001..002: adapter-level overrides validated in
        # build_nt_platform_contract() — pass through to exec client config.
        nt_contract = build_nt_platform_contract(
            cfg, dry_run=dry_run, demo=demo, testnet=testnet,
        )
        exec_clients = _build_exec_clients(
            account=account,
            api_key=api_key,
            api_secret=api_secret,
            environment=environment,
            universe=universe,
            symbol_map=symbol_map,
            futures_leverages=nt_cfg.get("futures_leverages"),
            futures_margin_types=nt_cfg.get("futures_margin_types"),
            adapter_overrides=nt_contract.get("adapter"),
        )
        # Wire the shared futures_risk helper so strategies can set per-symbol
        # leverage and margin type dynamically from within on_start / signal
        # code via `set_symbol_leverage()`. See shared/futures_risk.py.
        if account in ("futures", "dual"):
            try:
                from strategies.shared.environment_loader import (
                    binance_futures_http as _loader_futures_http,
                    resolve_mode as _loader_resolve_mode,
                )
                from strategies.shared.futures_risk import configure as _configure_futures_risk
                fut_base = _loader_futures_http(
                    _loader_resolve_mode(demo=demo, testnet=testnet),
                )
                _configure_futures_risk(api_key, api_secret, fut_base)
            except Exception as exc:
                logging.warning("Could not configure shared futures_risk: %s", exc)
        exec_engine_values = build_exec_engine_config_values(
            cfg, dry_run=dry_run, demo=demo, testnet=testnet,
        )
        risk_engine_values = build_risk_engine_config_values(
            cfg, dry_run=dry_run, demo=demo, testnet=testnet,
        )
        if exec_engine_values is not None:
            exec_engine_cfg = LiveExecEngineConfig(**exec_engine_values)
        if risk_engine_values is not None:
            risk_engine_cfg = LiveRiskEngineConfig(**risk_engine_values)

    # ── Node config ───────────────────────────────────────────────────────
    # RR-W0-007: Config hardening — expose log_level, kernel timeouts,
    # save_state/load_state from YAML nt: section.
    # NT core refs:
    #   LoggingConfig.log_level:        common/config.py:607  str = "INFO"
    #   TradingNodeConfig.timeout_connection:    system/config.py:127  PositiveFloat = 120.0
    #   TradingNodeConfig.timeout_reconciliation: system/config.py:128 PositiveFloat = 30.0
    #   TradingNodeConfig.timeout_portfolio:     system/config.py:129  PositiveFloat = 10.0
    #   TradingNodeConfig.save_state:   system/config.py:123  bool = False
    #   TradingNodeConfig.load_state:   system/config.py:122  bool = False
    nt_cfg = cfg.get("nt", {})
    logging_values = _build_logging_config_values(nt_cfg)

    node_config_kwargs = dict(
        trader_id=trader_id,
        data_clients=data_clients,
        exec_clients=exec_clients,
        strategies=[
            ImportableStrategyConfig(
                strategy_path=strategy_path,
                config_path=config_path,
                config=strategy_config_dict,
            )
        ],
        data_engine=_build_data_engine_config(nt_cfg),
        logging=LoggingConfig(**logging_values),
    )

    # AL-P0-ARCH-001: NUIBridgeActor — event-driven bridge to PG + NOTIFY.
    # Only enabled when nui.strategy_id is configured (all production strategies).
    runtime_nt_strategy_id = _derive_nt_strategy_id(strategy_path, strategy_config_dict)
    nui_bridge_strategy_id = str((cfg.get("nui", {}) or {}).get("strategy_id", "") or "")
    position_readiness_decision = _resolve_position_readiness_decision(
        nui_strategy_id=nui_bridge_strategy_id,
        dry_run=dry_run,
        account=account,
        exec_clients=exec_clients,
        strategy_config=strategy_config_dict,
    )
    if position_readiness_decision.enabled:
        log.info(
            "[identity-readiness] enabled client_id=%s contract_version=%s",
            position_readiness_decision.client_id,
            position_readiness_decision.contract_version,
        )
    else:
        log.info(
            "[identity-readiness] disabled reason=%s",
            position_readiness_decision.disabled_reason,
        )
    if nui_bridge_strategy_id:
        identity_repair_executor_dsn_file = _resolve_identity_repair_executor_dsn_file(
            position_readiness_decision=position_readiness_decision,
            nui_strategy_id=nui_bridge_strategy_id,
        )
        # Thread the YAML's top-level account ('spot' or 'futures') into the
        # bridge so it can write config_account metadata at startup. Without
        # this, the SDK's _resolve_account_type auto-probes both Binance
        # endpoints and mis-classifies spot strategies whose API key also has
        # futures access (futures probe runs first and wins).
        nui_bridge_account_type = str(cfg.get("account", "") or "").lower()
        node_config_kwargs["actors"] = [
            ImportableActorConfig(
                actor_path="strategies.shared.nui_bridge_actor:NUIBridgeActor",
                config_path="strategies.shared.nui_bridge_actor:NUIBridgeConfig",
                config={
                    "strategy_id": nui_bridge_strategy_id,
                    "nt_strategy_id": runtime_nt_strategy_id,
                    "order_id_tag": strategy_config_dict["order_id_tag"],
                    "account_type": nui_bridge_account_type,
                    "oms_type": nt_contract["strategy_oms_type"] or "",
                    "position_readiness_client_id": position_readiness_decision.client_id or "",
                    "identity_repair_executor_dsn_file": identity_repair_executor_dsn_file,
                },
            )
        ]

    # Kernel timeouts — optional overrides from nt: section.
    for timeout_key in (
        "timeout_connection",
        "timeout_reconciliation",
        "timeout_portfolio",
        "timeout_disconnection",
        "timeout_post_stop",
    ):
        val = nt_cfg.get(timeout_key)
        if val is not None:
            node_config_kwargs[timeout_key] = float(val)

    # State persistence — save_state/load_state for NT kernel.
    if nt_cfg.get("save_state"):
        node_config_kwargs["save_state"] = True
    if nt_cfg.get("load_state"):
        node_config_kwargs["load_state"] = True

    if exec_engine_cfg is not None:
        node_config_kwargs["exec_engine"] = exec_engine_cfg
    if risk_engine_cfg is not None:
        node_config_kwargs["risk_engine"] = risk_engine_cfg

    # AL-P2-DENG-004: MessageBus config — heartbeat, buffering from nt.message_bus YAML.
    msg_bus_cfg = _build_message_bus_config(nt_cfg)
    if msg_bus_cfg is not None:
        node_config_kwargs["message_bus"] = msg_bus_cfg

    # WS-3 Phase 1: Cache config — wires NT-core's CachePostgresAdapter
    # when `nt.cache.database.type: postgres`. Requires NT-V3 patch 05
    # (kernel.py dispatch). See nautilus_core/PATCHES.md §05.
    cache_cfg = _build_cache_config(nt_cfg)
    if cache_cfg is not None:
        node_config_kwargs["cache"] = cache_cfg

    # AL-P1-CFG-002: Portfolio config — use_mark_prices for futures uPnL accuracy
    raw_portfolio = nt_cfg.get("portfolio") or {}
    if isinstance(raw_portfolio, dict) and raw_portfolio:
        from nautilus_trader.portfolio.config import PortfolioConfig
        node_config_kwargs["portfolio"] = PortfolioConfig(**raw_portfolio)

    # AL-P2-ARCH-003: Streaming config for live event persistence to Feather files.
    # Enable via nt.streaming.catalog_path in YAML. Creates StreamingConfig that
    # wires the kernel to write live events to Parquet/Feather catalog.
    raw_streaming = nt_cfg.get("streaming") or {}
    if isinstance(raw_streaming, dict) and raw_streaming.get("catalog_path"):
        try:
            from nautilus_trader.config import StreamingConfig
            streaming_kwargs = {
                "catalog_path": str(raw_streaming["catalog_path"]),
            }
            if raw_streaming.get("fs_protocol"):
                streaming_kwargs["fs_protocol"] = str(raw_streaming["fs_protocol"])
            if raw_streaming.get("flush_interval_ms"):
                streaming_kwargs["flush_interval_ms"] = int(raw_streaming["flush_interval_ms"])
            node_config_kwargs["streaming"] = StreamingConfig(**streaming_kwargs)
            log.info(f"[runner] StreamingConfig: catalog_path={streaming_kwargs['catalog_path']}")
        except ImportError:
            log.warning("[runner] StreamingConfig import failed — streaming disabled")

    if logging_values.get("log_component_levels"):
        log.info(f"[runner] log_component_levels: {logging_values['log_component_levels']}")
    if logging_values.get("log_level_file"):
        log.info(
            "[runner] Nautilus file logging: directory=%s file_name=%s format=%s level=%s",
            logging_values.get("log_directory"),
            logging_values.get("log_file_name"),
            logging_values.get("log_file_format") or "text",
            logging_values["log_level_file"],
        )

    node_config = TradingNodeConfig(**node_config_kwargs)

    # ── Build node + register Binance factories ───────────────────────────
    from nautilus_trader.adapters.binance.factories import (
        BinanceLiveDataClientFactory,
        BinanceLiveExecClientFactory,
    )

    node = TradingNode(config=node_config)
    node._ntv3_expected_nt_strategy_id = runtime_nt_strategy_id
    node._ntv3_position_readiness_decision = position_readiness_decision
    for venue_key in data_clients:
        node.add_data_client_factory(venue_key, BinanceLiveDataClientFactory)
    if not dry_run:
        for venue_key in exec_clients:
            node.add_exec_client_factory(venue_key, BinanceLiveExecClientFactory)

    return node


def _load_reservation_bootstrap_client_class():
    """Load the already-mounted NT SDK without weakening missing-SDK startup."""
    try:
        from sdk.client import NautilusUIClient  # type: ignore[import-not-found]
    except ImportError:
        try:
            from nui.sdk.client import NautilusUIClient  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("reservation bootstrap SDK is unavailable") from exc
    return NautilusUIClient


def _register_fixed_capital_bootstrap_claims(
    node: Any,
    claims: tuple[Any, ...],
    *,
    nt_strategy_id: str,
) -> None:
    """Register exact Hedge/netting claims; never turn a side claim into a wildcard."""
    from nautilus_trader.model.identifiers import InstrumentId, PositionId, StrategyId

    owner = StrategyId(str(nt_strategy_id))
    for claim in claims:
        if claim.position_side not in {"LONG", "SHORT", "BOTH"}:
            raise RuntimeError("bootstrap claim has unsupported position side")
        instrument = InstrumentId.from_str(claim.instrument_id)
        expected_position_id = f"{claim.instrument_id}-{claim.position_side}"
        position_id = claim.venue_position_id or expected_position_id
        if position_id != expected_position_id:
            raise RuntimeError("bootstrap venue position differs from exact side")
        node.kernel.trader.register_external_order_claim(
            owner,
            instrument,
            PositionId(position_id),
        )


def _bind_fixed_capital_entry_authority(
    *,
    node: Any,
    cfg: dict[str, Any],
    reservation_mode: str,
) -> None:
    """Bind enforce entry authority only after the node has built its strategy."""
    if reservation_mode != "enforce":
        return None
    strategies = node.kernel.trader.strategies()
    if len(strategies) != 1:
        raise RuntimeError(
            "fixed capital entry authority requires exactly one built strategy",
        )
    instance = getattr(getattr(node, "instance_id", None), "value", None)
    if not isinstance(instance, str) or not instance:
        raise RuntimeError("fixed capital entry authority requires the node instance UUID")
    nt_cfg = cfg.get("nt", {})
    if not isinstance(nt_cfg, dict):
        raise RuntimeError("fixed capital entry authority requires the nt mapping")
    bind_fixed_capital_entry_authority(
        strategy=strategies[0],
        owner_instance_id=instance,
        futures_leverages=nt_cfg.get("futures_leverages"),
        futures_margin_types=nt_cfg.get("futures_margin_types"),
        futures_default_margin_type=os.environ.get("FUTURES_DEFAULT_MARGIN_TYPE"),
    )


class _FixedCapitalEntryStartupError(RuntimeError):
    """A post-build bind/bootstrap failure which must block node execution."""


def _build_and_bootstrap_fixed_capital_runtime(
    *,
    node: Any,
    cfg: dict[str, Any],
    reservation_mode: str,
    capital_policy: Any,
    runtime_mode: str,
    nt_strategy_id: str,
) -> tuple[Any, ...]:
    """Build once, bind exact entry authority, then restore durable claims."""
    node.build()
    try:
        _bind_fixed_capital_entry_authority(
            node=node,
            cfg=cfg,
            reservation_mode=reservation_mode,
        )
        return bootstrap_fixed_capital_runtime(
            node=node,
            cfg=cfg,
            reservation_mode=reservation_mode,
            capital_policy=capital_policy,
            runtime_mode=runtime_mode,
            nt_strategy_id=nt_strategy_id,
        )
    except Exception as exc:
        raise _FixedCapitalEntryStartupError(str(exc)) from exc


def bootstrap_fixed_capital_runtime(
    *,
    node: Any,
    cfg: dict[str, Any],
    reservation_mode: str,
    capital_policy: Any,
    runtime_mode: str,
    nt_strategy_id: str,
) -> tuple[Any, ...]:
    """Read and install durable claims before execution reconciliation."""
    if reservation_mode != "enforce" or runtime_mode not in {"demo", "live"}:
        return ()
    if capital_policy is None:
        raise RuntimeError("enforce bootstrap requires a validated capital policy")
    nui = cfg.get("nui", {}) or {}
    strategy_id = str(nui.get("strategy_id", "") or "").strip()
    if not strategy_id:
        raise RuntimeError("enforce bootstrap requires an exact NUI strategy id")
    client_class = _load_reservation_bootstrap_client_class()
    client = client_class(
        strategy_id=strategy_id,
        display_name=str(nui.get("display_name", strategy_id) or strategy_id),
        version=str(nui.get("version", "unknown") or "unknown"),
        mode=runtime_mode,
        venue="BINANCE",
        db_path=str(nui.get("db_path", "") or ""),
        account_type=str(cfg.get("account", "") or ""),
    )
    claims: list[Any] = []
    result = bootstrap_fixed_capital_reservations(
        client=client,
        pool=capital_policy.pool,
        strategy_id=strategy_id,
        register_claim=claims.append,
    )
    _register_fixed_capital_bootstrap_claims(
        node,
        tuple(claims),
        nt_strategy_id=nt_strategy_id,
    )
    return result


# ---------------------------------------------------------------------------
# DBV3 Startup Gates (PG-canonical, fail-closed)
# ---------------------------------------------------------------------------

def _read_dsn_from_file_env(env_var: str, fallback_secret: str) -> tuple[str, str]:
    """Return (dsn, source_label). Never returns the DSN in logs."""
    p = os.environ.get(env_var, "").strip()
    if p:
        fp = Path(p)
        if fp.exists():
            dsn = fp.read_text().strip()
            if dsn:
                return dsn, f"file:{env_var}"
    secret_path = Path(f"/run/secrets/{fallback_secret}")
    if secret_path.exists():
        dsn = secret_path.read_text().strip()
        if dsn:
            return dsn, f"secret:{fallback_secret}"
    return "", "missing"


def _pg_connect(dsn: str):
    import psycopg2  # noqa: PLC0415

    return psycopg2.connect(dsn, connect_timeout=5)


def _pg_table_exists(conn, table_name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", (f"public.{table_name}",))
        return cur.fetchone()[0] is not None


def _pg_max_ts(conn, query: str, params: tuple) -> Any:
    from datetime import timezone  # noqa: PLC0415

    with conn.cursor() as cur:
        cur.execute(query, params)
        row = cur.fetchone()
    if not row or row[0] is None:
        return None
    ts = row[0]
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts


def _format_ts(ts) -> str:
    from datetime import timezone  # noqa: PLC0415

    if ts is None:
        return "none"
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_dbv3_startup_gates(*, mode: str, account: str) -> None:
    """Fail-closed DB gates for live execution.

    Blocks startup when:
      - PG is unreachable
      - Required tables are missing
      - Marketdata freshness for the configured account route is outside the
        required windows

    Notes:
      - For --dry-run we still enforce gates (safe-by-default).
      - Never logs DSN values.
    """
    from datetime import datetime, timedelta, timezone  # noqa: PLC0415

    marketdata_dsn, marketdata_src = _read_dsn_from_file_env("POSTGRES_DSN_FILE", "pg_strategy_dsn")
    trading_ops_dsn, trading_ops_src = _read_dsn_from_file_env("TRADING_OPS_DSN_FILE", "trading_ops_dsn")

    log.info("[DBV3] DB STARTUP SAFETY REPORT")
    log.info("[DBV3] mode=%s", mode)
    log.info("[DBV3] marketdata_dsn_source=%s", marketdata_src)
    log.info("[DBV3] trading_ops_dsn_source=%s", trading_ops_src)

    if not marketdata_dsn:
        log.error("[DBV3] Missing marketdata DSN (POSTGRES_DSN_FILE or /run/secrets/pg_strategy_dsn)")
        raise SystemExit(2)
    if not trading_ops_dsn:
        log.error("[DBV3] Missing trading ops DSN (TRADING_OPS_DSN_FILE or /run/secrets/trading_ops_dsn)")
        raise SystemExit(2)

    now = datetime.now(timezone.utc)
    issues: list[str] = []

    # ── Marketdata DB checks ─────────────────────────────────────────────
    try:
        md_conn = _pg_connect(marketdata_dsn)
    except Exception as exc:
        log.error("[DBV3] marketdata_db reachable=no err=%s", exc)
        raise SystemExit(2) from exc

    try:
        required_md_tables = ("candles", "candles_5m", "funding_rates", "market_caps")
        for table in required_md_tables:
            exists = _pg_table_exists(md_conn, table)
            log.info("[DBV3] marketdata_table %s exists=%s", table, exists)
            if not exists:
                issues.append(f"missing marketdata table: {table}")

        needs_futures = account in {"futures", "dual"}
        needs_spot = account in {"spot", "dual"}
        max_6h = None
        max_1h = None
        max_5m = None

        if needs_futures:
            max_6h = _pg_max_ts(
                md_conn,
                "SELECT MAX(ts) FROM candles WHERE venue=%s AND timeframe='6h'",
                ("BINANCE",),
            )
            max_1h = _pg_max_ts(
                md_conn,
                "SELECT MAX(ts) FROM candles WHERE venue=%s AND timeframe='1h'",
                ("BINANCE",),
            )
            log.info("[DBV3] candles timeframe=6h max_ts=%s", _format_ts(max_6h))
            log.info("[DBV3] candles timeframe=1h max_ts=%s", _format_ts(max_1h))
            if max_6h is None:
                issues.append("no 6h candles present in PG (candles timeframe='6h')")
            if max_1h is None:
                issues.append("no 1h candles present in PG (candles timeframe='1h')")

        if needs_spot:
            max_5m = _pg_max_ts(
                md_conn,
                "SELECT MAX(ts) FROM candles_5m WHERE venue=%s",
                ("BINANCE",),
            )
            log.info("[DBV3] candles_5m max_ts=%s", _format_ts(max_5m))
            if max_5m is None:
                issues.append("no 5m candles present in PG (candles_5m)")

        # Freshness policy:
        #   - 6h: boundary-based with a 2h grace window.
        #   - 1h: max lag 4h.
        #   - 5m: max lag 4h.
        if max_6h is not None:
            tf_seconds = 6 * 3600
            current_open = datetime.fromtimestamp(
                int(now.timestamp() // tf_seconds) * tf_seconds,
                tz=timezone.utc,
            )
            grace_deadline = current_open + timedelta(hours=2)
            required_open = (
                current_open - timedelta(hours=12)
                if now < grace_deadline
                else current_open - timedelta(hours=6)
            )
            ok_6h = max_6h >= required_open
            log.info(
                "[DBV3] freshness 6h required_open>=%s pass=%s",
                _format_ts(required_open),
                ok_6h,
            )
            if not ok_6h:
                issues.append("6h candles stale beyond grace window")

        if max_1h is not None:
            age_1h = now - max_1h.astimezone(timezone.utc)
            ok_1h = age_1h <= timedelta(hours=4)
            log.info(
                "[DBV3] freshness 1h max_age<=4h actual_age=%s pass=%s",
                str(age_1h).split(".")[0],
                ok_1h,
            )
            if not ok_1h:
                issues.append("1h candles stale (older than 4h)")

        if max_5m is not None:
            age_5m = now - max_5m.astimezone(timezone.utc)
            ok_5m = age_5m <= timedelta(hours=4)
            log.info(
                "[DBV3] freshness 5m max_age<=4h actual_age=%s pass=%s",
                str(age_5m).split(".")[0],
                ok_5m,
            )
            if not ok_5m:
                issues.append("5m candles stale (older than 4h)")

    finally:
        try:
            md_conn.close()
        except Exception:
            pass

    # ── Trading ops DB checks ─────────────────────────────────────────────
    try:
        ops_conn = _pg_connect(trading_ops_dsn)
    except Exception as exc:
        log.error("[DBV3] trading_ops_db reachable=no err=%s", exc)
        raise SystemExit(2) from exc

    try:
        required_ops_tables = (
            # T-P2-08: the legacy `commands` table was dropped (durable command bus
            # is `nui_commands`; its readers were removed/repointed). It is NO LONGER
            # a required ops table — leaving it here would fail-closed SystemExit(2)
            # every strategy boot after the drop (trim-before-drop rule).
            # T-P2-07: the dead 01/11 cluster `order_attempts` + `fills` was likewise
            # dropped (0 live rows, no live writer; the execution_quality view and the
            # /pnl_decomposition + /execution_quality endpoints that read them were
            # removed). Both are NO LONGER required ops tables — leaving either here
            # would fail-closed SystemExit(2) every strategy boot after the drop
            # (trim-before-drop rule).
            "position_snapshots",
            "strategy_state",
            "audit_log",
            # Plan 14 S3: health_events was consolidated into the unified `events`
            # table (category-discriminated). Verify `events` exists instead — the
            # post-cutover boot invariant — since health_events no longer exists.
            "events",
        )
        for table in required_ops_tables:
            exists = _pg_table_exists(ops_conn, table)
            log.info("[DBV3] trading_ops_table %s exists=%s", table, exists)
            if not exists:
                issues.append(f"missing trading ops table: {table}")
    finally:
        try:
            ops_conn.close()
        except Exception:
            pass

    if issues:
        log.error("[DBV3] DECISION=BLOCK_START issues=%s", "; ".join(issues))
        raise SystemExit(2)

    log.info("[DBV3] DECISION=ALLOW_START")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(
        description="NautilusTrader Universal Strategy Runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python run.py --config strategies/S6/.../config.yaml --dry-run\n"
            "  python run.py --config strategies/S7/.../config.yaml --demo\n"
            "  python run.py --config strategies/S1/.../config.yaml --live\n"
        ),
    )
    parser.add_argument(
        "--config", required=True,
        help="Path to strategy YAML config file (required).",
    )

    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--dry-run", action="store_true",
        help="Log-only: live Binance data, zero orders (no API key needed)",
    )
    mode_group.add_argument(
        "--demo", action="store_true",
        help="Demo trading: paper orders on Binance Demo (demo.binance.com)",
    )
    mode_group.add_argument(
        "--testnet", action="store_true",
        help="Legacy testnet: paper orders on testnet.binancefuture.com",
    )
    mode_group.add_argument(
        "--live", action="store_true",
        help="LIVE TRADING: real Binance accounts (REAL MONEY)",
    )

    args = parser.parse_args()

    # ── Load config ───────────────────────────────────────────────────────
    config_path = Path(args.config)
    if not config_path.exists():
        log.error(f"Config file not found: {config_path}")
        sys.exit(1)

    with open(config_path) as f:
        cfg = yaml.safe_load(f) or {}
    log.info(f"Config loaded: {config_path}")

    # ── Add strategy directory to sys.path ────────────────────────────────
    # NautilusTrader's ImportableStrategyConfig uses importlib to load the
    # strategy module. The module file must be importable, so we add its
    # directory to sys.path. This is the same pattern used by all existing
    # per-strategy run files.
    strategy_dir = str(config_path.resolve().parent)
    if strategy_dir not in sys.path:
        sys.path.insert(0, strategy_dir)
    log.info(f"Strategy dir added to sys.path: {strategy_dir}")

    # ── Validate required top-level fields ────────────────────────────────
    required_fields = ("strategy_path", "config_path", "account")
    missing_fields = [f for f in required_fields if f not in cfg]
    if missing_fields:
        log.error(
            f"Missing required fields in {config_path}: {', '.join(missing_fields)}\n"
            f"  Required: strategy_path, config_path, account\n"
            f"  See: user_data/strategies/template/ for examples."
        )
        sys.exit(1)

    account = cfg["account"]
    if account not in _VALID_ACCOUNTS:
        log.error(
            f"Invalid account type: {account!r}. "
            f"Must be one of: {', '.join(_VALID_ACCOUNTS)}"
        )
        sys.exit(1)

    # ── Resolve mode ──────────────────────────────────────────────────────
    dry_run = args.dry_run
    demo = args.demo
    testnet = getattr(args, "testnet", False)

    # Phase 3 configuration is a hard startup contract.  Validate it before
    # any node construction or non-local startup work; persistence of the
    # resulting metadata remains best-effort later, but invalid mode/policy
    # must never be reduced to a warning followed by node.run().
    # Reservation mode is mounted immutable NT Settings authority. The shared
    # entry seam remains an exact no-op in off, diagnostic in observe, and may
    # reserve only in enforce after the later per-entry contracts are met.
    reservation_mode = resolve_capital_reservation_mode()
    accounting_mode, capital_policy = validate_strategy_accounting_startup(cfg)
    configure_strategy_capital_runtime(
        accounting_mode=accounting_mode,
        reservation_mode=reservation_mode,
        runtime_mode=_resolve_mode_str(dry_run, demo, testnet),
        policy=capital_policy,
    )

    # ── API key check (skip for dry-run — uses public endpoints) ──────────
    if not dry_run:
        missing = []
        if not _read_secret("binance_api_key", "BINANCE_API_KEY"):
            missing.append("binance_api_key")
        if not _read_secret("binance_api_secret", "BINANCE_API_SECRET"):
            missing.append("binance_api_secret")
        if missing:
            log.error(f"Missing API credentials: {', '.join(missing)}")
            log.error("  Docker: ensure secrets are configured in compose file")
            log.error("  Local:  export BINANCE_API_KEY=... BINANCE_API_SECRET=...")
            sys.exit(1)

    # ── LIVE secrets discipline ───────────────────────────────────────────
    # In live mode, refuse env-var credentials: require Docker secrets.
    if args.live:
        for secret_name in ("binance_api_key", "binance_api_secret"):
            p = Path(f"/run/secrets/{secret_name}")
            if not (p.exists() and p.read_text().strip()):
                log.error(f"LIVE requires Docker secret /run/secrets/{secret_name} (env vars are not allowed)")
                sys.exit(1)

    # ── Mode summary ──────────────────────────────────────────────────────
    strat_cfg = cfg.get("strategy", {})
    nui_cfg = cfg.get("nui", {})
    universe = strat_cfg.get("universe") or strat_cfg.get("assets") or []
    display_name = nui_cfg.get("display_name", cfg["strategy_path"].split(":")[0])

    account_label = {
        "futures": "Binance USDT-M Futures",
        "spot": "Binance Spot",
        "dual": "Binance Spot + USDT-M Futures",
    }[account]
    mode_label = {
        True: "DRY RUN (no orders)",
    }.get(dry_run) or (
        "DEMO (Binance Demo Trading)" if demo else
        "TESTNET (legacy Binance testnet)" if testnet else
        "MAINNET — LIVE TRADING"
    )

    log.info("=" * 70)
    log.info(f"{display_name} — {mode_label}")
    log.info("Engine:   NautilusTrader TradingNode")
    log.info(f"Account:  {account_label}")
    log.info(f"Universe: {len(universe)} symbols" + (" (dynamic)" if not universe else ""))
    if strat_cfg.get("timeframe"):
        log.info(f"Timeframe: {strat_cfg['timeframe']}")
    log.info(f"Config:   {config_path}")
    log.info("=" * 70)

    # ── DBV3 startup gates (fail-closed) ─────────────────────────────────
    # Blocks strategy start if PG is unreachable/stale or required tables are missing.
    run_dbv3_startup_gates(
        mode=_resolve_mode_str(dry_run, demo, testnet),
        account=account,
    )

    # ── B.0 Phase 0 — trading_ops PG reachability (fail-closed) ──────────
    # Complements run_dbv3_startup_gates above: that gate validates the
    # marketdata DSN connection + table freshness, but only validates the
    # trading_ops DSN as a config string. B.0 Phase 0 is the missing
    # round-trip check against the DB that holds ``live_trades`` — the
    # strategy's own open-position record. If we can't reach this DB, we
    # cannot know which positions to safety-load in Phase 1, so the
    # honest stance is to refuse to start and let the supervisor recreate.
    # See NT-V3 docs/B0_SAFETY_FIRST_BOOT_DESIGN.md §5.
    try:
        from strategies.shared.b0_boot_phase import b0_phase0_pg_health_check
        trading_ops_dsn, _src = _read_dsn_from_file_env(
            "TRADING_OPS_DSN_FILE", "trading_ops_dsn",
        )
        b0_phase0_pg_health_check(trading_ops_dsn)
    except SystemExit:
        # Phase 0 fired — propagate the exit so Docker recreates.
        raise
    except Exception as exc:
        # Module-level import or unexpected failure. Treat as a Phase 0
        # configuration error (loud-fail) so deployment-time mistakes
        # surface immediately rather than degrade silently.
        log.error(
            "Pre-start safety check FAILED with an unexpected error. This "
            "usually means a configuration or deployment problem rather "
            "than a transient database outage. Strategy will not start. "
            "Underlying error: %r",
            exc,
        )
        sys.exit(2)

    # ── UPL-1 preflight (fail-closed) ────────────────────────────────────
    # Blocks start when nui.upnl_stream_enabled=true but the strategy source
    # contains no subscribe_mark_prices() or subscribe_quote_ticks() call
    # sites. Prevents the UPNL_TICK stream from silently backfilling to
    # stale data when the live-mark wiring was dropped. See
    # strategies/shared/upnl_preflight.py.
    try:
        from strategies.shared.upnl_preflight import (
            assert_upnl_wiring,
            resolve_strategy_file,
        )
        upnl_enabled = bool(nui_cfg.get("upnl_stream_enabled", True))
        strategy_file = resolve_strategy_file(cfg, strategy_dir)
        assert_upnl_wiring(strategy_file, enabled=upnl_enabled)
    except Exception as exc:
        log.error(f"[UPL-1 preflight] {exc}")
        sys.exit(2)

    # ── RR-W0-004: Lifecycle handler preflight (warn-only) ─────────────────
    # Checks strategy source for required NT event handlers. Warns but does
    # not block — strategies are live. Missing handlers cause silent event
    # drops. See strategies/shared/lifecycle_preflight.py.
    try:
        from strategies.shared.lifecycle_preflight import assert_lifecycle_handlers
        lifecycle_warnings = assert_lifecycle_handlers(strategy_file)
        if lifecycle_warnings:
            log.warning(
                "[lifecycle preflight] %d warning(s) — review before production",
                len(lifecycle_warnings),
            )
    except Exception as exc:
        log.warning(f"[lifecycle preflight] skipped: {exc}")

    # ── Live trading safety gate ──────────────────────────────────────────
    if args.live:
        log.warning("LIVE TRADING — real orders will be placed (REAL MONEY)")
        log.warning("Press Ctrl+C within 10 seconds to abort...")
        time.sleep(10)

    # ── A4.T6: RX-6 supervisor wrapper around Strategy.on_start ──────────
    # Wraps the strategy class so each on_start invocation emits a counter
    # log line and the container exits after 3 attempts in 60s. See
    # COMPLEXITY_REDESIGN_PLAN_A_B_BPLUS_2026_05_20 §4.5.6 (A4.T6 / RX-6).
    supervisor_alias = (
        str(nui_cfg.get("strategy_id", "") or "").strip()
        or str(display_name or "").strip()
        or "unknown"
    )
    install_supervisor_wrapper(cfg["strategy_path"], supervisor_alias)

    # ── Build and run TradingNode ─────────────────────────────────────────
    node = build_trading_node(cfg, dry_run, demo, testnet)

    try:
        try:
            _build_and_bootstrap_fixed_capital_runtime(
                node=node,
                cfg=cfg,
                reservation_mode=reservation_mode,
                capital_policy=capital_policy,
                runtime_mode=_resolve_mode_str(dry_run, demo, testnet),
                nt_strategy_id=node._ntv3_expected_nt_strategy_id,
            )
        except _FixedCapitalEntryStartupError as exc:
            log.error("Fixed-capital restart bootstrap blocked execution: %s", exc)
            raise SystemExit(2) from exc
        _validate_built_node_identity(
            node,
            expected_nt_strategy_id=node._ntv3_expected_nt_strategy_id,
            position_readiness_decision=node._ntv3_position_readiness_decision,
        )
        # Item 51-A: bind shared circuit-breaker helpers to the live NT
        # RiskEngine and seed risk_trading_state metadata so the Health
        # page's risk envelopes table populates immediately. Restored from
        # V2 run.py (was dropped during V3 cutover; circuit_breaker module
        # was kept but never wired up).
        try:
            from strategies.shared.circuit_breaker import (
                bind_nui_metadata,
                bind_risk_engine,
                publish_risk_state,
            )
            bind_risk_engine(node.kernel.risk_engine)
            sid = ""
            if isinstance(nui_cfg, dict):
                sid = str(nui_cfg.get("strategy_id", "") or "").strip()
            if sid:
                # db_path is unused on PG-backed deploys (publish_risk_state
                # uses POSTGRES_DSN(_FILE) directly) but kept for the
                # legacy SQLite fallback so older deploys still work.
                bind_nui_metadata(db_path=str(nui_cfg.get("db_path", "") or "").strip(), strategy_id=sid)
            publish_risk_state()
        except Exception as exc:
            log.warning(f"Circuit breaker runtime binding skipped: {exc}")
        try:
            if publish_nui_runtime_metadata(cfg, dry_run, demo, testnet):
                log.info("Published runtime config metadata to NautilusUI DB.")
        except Exception as exc:
            log.warning(f"Failed to publish runtime config metadata: {exc}")
        node.run()
    except KeyboardInterrupt:
        log.info("Interrupt received — stopping gracefully...")
        node.stop()
    finally:
        node.dispose()
        log.info("TradingNode disposed.")


if __name__ == "__main__":
    main()
