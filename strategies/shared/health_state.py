"""RC-005 / CR-002 — structured strategy health as an explicit data contract.

The pre-RC-004 heartbeat file was a bare ``str(time.time())`` — a single
opaque liveness bit. Multiple health paths (Docker file-check, manager,
health-monitor) then inferred state independently and disagreed, so a soak
could neither prove a strategy safe nor distinguish "process dead" from
"bridge down" from "data stale" from "reconciliation diverged".

This module defines the structured health document — a stable, serialised
contract every consumer (Docker healthcheck, manager, operator) reads instead
of guessing. RC-004 already enriched the file to JSON and supplied the
reconciliation-status fields (``recon_state`` / ``mismatches``); RC-005 wraps
those plus the remaining lifecycle / data-freshness / connectivity signals the
plan requires:

  process_alive · nt_node_started · last_bar_ts (per subscribed timeframe) ·
  bridge_connected · command_poll · db_writer · recon_state · last_critical_error

Design decisions carried from RC-004 (operator, 2026-06-11):
  * ``ts`` stays a top-level float so the Docker healthcheck gates on liveness
    ONLY — none of the richer fields (a degraded recon, a down bridge) flip the
    container unhealthy by themselves. They are observability for the manager /
    operator / RC-005 agreement proof, not a liveness gate.
  * Connectivity signals are an explicit TRI-STATE ("ok"/"down"/"unknown")
    rather than a bool, so "not yet checked" is never silently reported as a
    definite "down".

Dependency-free (no nautilus / no I/O) so the schema is unit-provable offline;
the strategy gathers the live signals and calls ``build_health_state``. The
runtime agreement proof (Docker + manager + logs report the same status) lands
at Re-Arm per LD-RD-1 (fleet down).
"""
from __future__ import annotations

from typing import Optional

# Bump when the field set changes so consumers can detect a contract change.
HEALTH_SCHEMA_VERSION = 1

# The stable field set (the contract). Kept as a constant so a serialisation
# test can assert no field silently appears/disappears.
HEALTH_FIELDS = (
    "schema",
    "ts",
    "process_alive",
    "nt_node_started",
    "last_bar_ts",
    "bridge_connected",
    "command_poll",
    "db_writer",
    "recon_state",
    "mismatches",
    "last_critical_error",
)

TRI_OK = "ok"
TRI_DOWN = "down"
TRI_UNKNOWN = "unknown"


def tri(value) -> str:
    """Explicit tri-state: True->'ok', False->'down', None->'unknown'."""
    if value is None:
        return TRI_UNKNOWN
    return TRI_OK if bool(value) else TRI_DOWN


def build_health_state(
    *,
    ts: float,
    nt_node_started,
    last_bar_ts_by_tf: Optional[dict] = None,
    bridge_connected=None,
    command_poll_ok=None,
    db_writer_ok=None,
    recon: Optional[dict] = None,
    last_critical_error: Optional[str] = None,
) -> dict:
    """Assemble the structured health document.

    ``recon`` is the RC-004 ``compute_recon_state`` result (``{recon_state,
    mismatches}``); its fields are surfaced top-level so the existing RC-004
    reader/consumers keep working unchanged. Connectivity args accept
    True/False/None and are rendered as the explicit tri-state.
    """
    recon = recon or {}
    return {
        "schema": HEALTH_SCHEMA_VERSION,
        # Liveness — the ONLY field the Docker healthcheck reads.
        "ts": round(float(ts), 3),
        # process_alive is True by construction: emitting this document means
        # the strategy process is running the heartbeat/bar path.
        "process_alive": True,
        "nt_node_started": bool(nt_node_started),
        # epoch-seconds float per subscribed bar-type/timeframe.
        "last_bar_ts": {
            str(k): round(float(v), 3)
            for k, v in (last_bar_ts_by_tf or {}).items()
            if v is not None
        },
        "bridge_connected": tri(bridge_connected),
        "command_poll": tri(command_poll_ok),
        "db_writer": tri(db_writer_ok),
        # Reconciliation status (RC-004), surfaced top-level.
        "recon_state": recon.get("recon_state", TRI_UNKNOWN),
        "mismatches": recon.get("mismatches", []),
        # Most recent critical error string, or None if clean.
        "last_critical_error": last_critical_error,
    }


class HealthTracker:
    """Holds a strategy's mutable health signals and renders the structured
    document. Framework-free (no nautilus) so the stateful recovery/snapshot
    behaviour is unit-provable offline (RC-005 R1 audit F5) — the strategy
    just delegates lifecycle/heartbeat events to it.

    Connectivity starts at ``None`` ("unknown" tri-state) — never a false
    "down" before the first check.
    """

    def __init__(self) -> None:
        self.nt_node_started: bool = False
        self.last_bar_ts_by_tf: dict = {}
        self.bridge_poll_ok = None      # True/False/None
        self.last_critical_error: Optional[str] = None

    def mark_started(self) -> None:
        self.nt_node_started = True

    def record_bar(self, bar_type, ts_seconds) -> None:
        try:
            self.last_bar_ts_by_tf[str(bar_type)] = float(ts_seconds)
        except (TypeError, ValueError):
            pass

    def record_poll_ok(self) -> None:
        # RC-005 R1 audit F1: a recovered bridge must CLEAR the stale error,
        # or the doc reports a red error forever after a transient blip.
        self.bridge_poll_ok = True
        self.last_critical_error = None

    def record_poll_error(self, exc) -> None:
        self.bridge_poll_ok = False
        self.last_critical_error = f"nui_poll: {type(exc).__name__}: {exc}"

    def snapshot(self, *, ts: float, recon: Optional[dict], db_writer_ok) -> dict:
        """Render the structured health document from the tracked signals.

        ``command_poll`` currently mirrors the bridge poll: the NUI client
        multiplexes the heartbeat poll and command polling over one connection,
        so a single liveness signal is the honest source until an independent
        command-ACK probe is added (RC-005 R1 audit F3 — deferred to the
        fleet generalisation). Both fields are kept so the contract is stable.
        """
        return build_health_state(
            ts=ts,
            nt_node_started=self.nt_node_started,
            last_bar_ts_by_tf=self.last_bar_ts_by_tf,
            bridge_connected=self.bridge_poll_ok,
            command_poll_ok=self.bridge_poll_ok,
            db_writer_ok=db_writer_ok,
            recon=recon,
            last_critical_error=self.last_critical_error,
        )
