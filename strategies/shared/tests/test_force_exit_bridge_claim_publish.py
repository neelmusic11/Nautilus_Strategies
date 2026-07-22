"""Phase 15 M-CL3 (3c) — the NUI bridge CLAIMS + PUBLISHES force_exit; it does
NOT execute or complete it.

Supersedes the reverted "bridge EXECUTES force_exit in-process" design (the
interim `cache.strategy()` / `_resolve_strategy_obj()` executor — that Cache
method does not exist on NT `Cache`, so every force_exit raised AttributeError
and was marked FAILED). Forensics: NT-V3
`docs/sys_docs/_forensics/2026-06-16/FINDING_force_exit_bridge_silent_noop_drift.md`.

Current design (locked §6a):
- The bridge is the SOLE claimer of force_exit (the SDK daemon excludes it from
  its own claim query) — no SDK-vs-bridge race.
- On claiming force_exit the bridge clears the lease ATOMICALLY (lease_expires_ts
  = NULL) so the lease-reaper can never re-queue it into a DOUBLE force_exit, then
  publishes `commands.exec.{sid}` on the in-process msgbus and returns. It does
  NOT execute the close and does NOT mark the row done.
- Completion is owned by the CommandProjection (driven by REAL order/position
  events). A never-completing row is swept by the M-CL3 processing-age reaper
  backstop (3f), NOT the lease-reaper.
- kill_switch keeps the legacy in-process execute + 120s crash-recovery lease +
  _mark_command_done path (unified into the lifecycle in M-CL5).

Invariants pinned here:
  1. The fallback poll CLAIMS both kill_switch and force_exit, and claims
     force_exit lease-free (lease_expires_ts NULL for force_exit only).
  2. The poll's force_exit branch calls `_publish_command_exec` and does NOT
     `_mark_command_done`; kill_switch does mark done.
  3. `_publish_command_exec` publishes `commands.exec.{sid}` and never marks done.
  4. The reverted in-process executor is GONE: `_handle_pg_command` no longer
     resolves/executes force_exit, and no `cache.strategy(` / `_resolve_strategy_obj`
     resurrection survives.
  5. The dead msgbus `_on_nui_command` force_exit path REJECTS (no FORCE_EXIT_ACK).
  6. The bridge LISTENs `nui_cmd_pending` (fast wake) + `kill_switch`, NOT
     `force_exit`.
"""
from __future__ import annotations

from pathlib import Path

from strategies.shared.nui_bridge_actor import NUIBridgeActor, NUIBridgeConfig

BRIDGE = Path(__file__).resolve().parents[1] / "nui_bridge_actor.py"


def _method_body(sig: str) -> str:
    src = BRIDGE.read_text(encoding="utf-8")
    i = src.index(sig)
    nxt = src.find("\n    def ", i + len(sig))
    return src[i: nxt if nxt != -1 else len(src)]


# ── Structural: the fallback poll claims BOTH, lease-free for force_exit ─────

def test_fallback_poll_claims_force_exit_and_kill_switch_lease_free_force_exit():
    body = _method_body("def _poll_pending_nui_commands(")
    assert "lower(command) IN ('kill_switch', 'force_exit')" in body, (
        "bridge poll must claim BOTH kill_switch and force_exit (it is the sole "
        "claimer of force_exit; the SDK daemon excludes it). I-2: case-insensitive."
    )
    assert "UPDATE nui_commands" in body and "RETURNING" in body
    assert "status = 'pending'" in body or "status='pending'" in body
    assert "lifecycle_state = 'claimed'" in body
    # force_exit is claimed lease-free so the lease-reaper can't double-execute it.
    assert "WHEN lower(command) = 'force_exit'" in body and "THEN NULL" in body, (
        "force_exit must be claimed with lease_expires_ts=NULL (projection owns "
        "completion; a live lease would let the reaper re-queue a DOUBLE force_exit)"
    )


# ── Structural: force_exit publishes, never executes/marks-done ─────────────

def test_poll_force_exit_publishes_not_executes_not_marks_done():
    body = _method_body("def _poll_pending_nui_commands(")
    assert 'if command == "force_exit":' in body
    assert "_publish_command_exec(command_id, command, payload_str)" in body, (
        "the force_exit branch must publish commands.exec, not execute in-process"
    )
    # The reverted in-process executor must NOT be referenced for force_exit.
    assert "_resolve_strategy_obj" not in body, (
        "regression: the reverted cache.strategy()/_resolve_strategy_obj executor "
        "was reintroduced into the poll"
    )


def test_mark_command_done_writes_terminal_lifecycle_state():
    body = _method_body("def _mark_command_done(")
    assert "lifecycle_state = %s" in body
    assert '"completed" if success else "failed"' in body


def test_handle_pg_command_no_longer_executes_force_exit():
    body = _method_body("def _handle_pg_command(")
    assert 'elif channel == "force_exit":' not in body, (
        "force_exit must NOT have an execute branch in _handle_pg_command anymore"
    )
    assert "_handle_force_exit_command" not in body, (
        "the bridge must not call a strategy's force_exit handler in-process"
    )
    # The whole-file resurrection guard. `_resolve_strategy_obj` is the gateway
    # the reverted executor used to reach the (nonexistent) `cache.strategy()`
    # getter — its absence proves the broken in-process executor is gone.
    # (`cache.strategy()` itself still appears in explanatory comments/docstrings
    # documenting the revert, so we guard on the method symbol, not that string.)
    src = BRIDGE.read_text(encoding="utf-8")
    assert "_resolve_strategy_obj" not in src, (
        "regression: _resolve_strategy_obj (the broken executor) was reintroduced"
    )


def test_publish_command_exec_publishes_and_never_marks_done():
    body = _method_body("def _publish_command_exec(")
    assert "commands.exec." in body and "self._msgbus.publish(" in body
    assert "_mark_command_done" not in body, (
        "the projection owns completion — _publish_command_exec must never mark done"
    )


def test_no_force_exit_ack_anywhere_and_listen_channels():
    src = BRIDGE.read_text(encoding="utf-8")
    assert '_pg_notify("FORCE_EXIT_ACK"' not in src, (
        "regression: a FORCE_EXIT_ACK silent-success emit was re-introduced"
    )
    assert "LISTEN force_exit" not in src, "no producer NOTIFYs force_exit; dead channel"
    assert "LISTEN nui_cmd_pending" in src, "bridge needs the fast-path command wake"
    assert "LISTEN kill_switch" in src


def test_dead_msgbus_force_exit_path_rejects():
    body = _method_body("def _on_nui_command(")
    assert 'cmd_type == "force_exit":' in body
    assert "REJECTED" in body, "dead msgbus force_exit path must reject, not ACK/forward"
    assert '_pg_notify("FORCE_EXIT_ACK"' not in body


def test_legacy_messagebus_heartbeat_monitor_is_disabled_by_default():
    assert NUIBridgeConfig().heartbeat_timeout_secs == 0


def test_event_topics_prefer_configured_nt_strategy_id():
    bridge = NUIBridgeActor(NUIBridgeConfig(
        strategy_id="s3_machete_v8b_binance_nt",
        nt_strategy_id="MacheteV8b_NT-S3",
    ))

    assert bridge._event_topics("events.order") == ["events.order.MacheteV8b_NT-S3"]
    assert bridge._event_topics("events.position") == ["events.position.MacheteV8b_NT-S3"]


def test_event_topics_fall_back_to_wildcard_without_nt_strategy_id():
    bridge = NUIBridgeActor(NUIBridgeConfig(strategy_id="s3_machete_v8b_binance_nt"))

    assert bridge._event_topics("events.order") == ["events.order.*"]
    assert bridge._event_topics("events.position") == ["events.position.*"]


def test_on_start_skips_heartbeat_subscription_when_disabled():
    body = _method_body("def on_start(")
    assert "if self._heartbeat_timeout_ns > 0:" in body
    assert 'topic="health.heartbeat"' in body
    assert "MessageBus heartbeat monitor disabled" in body


# ── Behavioural: _publish_command_exec emits the right msgbus message ───────

class _Log:
    def info(self, *a, **k):  pass
    def warning(self, *a, **k):  pass
    def debug(self, *a, **k):  pass


class _Cursor:
    def __init__(self, sink):
        self._sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **k):
        self._sink.append(a)


class _Conn:
    def __init__(self):
        self.executed: list = []

    def cursor(self):
        return _Cursor(self.executed)


class _Msgbus:
    def __init__(self):
        self.published: list = []

    def publish(self, *, topic, msg):
        self.published.append((topic, msg))


class _StubBridge:
    """force_exit publish path uses only _pg_conn, _msgbus, _strategy_id, log."""
    _strategy_id = "NS4DCA-CTL-000"

    def __init__(self):
        self._pg_conn = _Conn()
        self._msgbus = _Msgbus()
        self.log = _Log()
        self.marked: list = []

    def _mark_command_done(self, *a, **k):  # must NEVER be called from publish
        self.marked.append((a, k))


def test_publish_command_exec_publishes_commands_exec_topic_with_payload():
    bridge = _StubBridge()
    NUIBridgeActor._publish_command_exec(bridge, 42, "force_exit", '{"tradeid": "all"}')

    assert bridge._msgbus.published == [
        (
            "commands.exec.NS4DCA-CTL-000",
            {"command_id": 42, "command": "force_exit", "payload": {"tradeid": "all"}},
        )
    ]
    # completion is the projection's job — publish must never mark the row done.
    assert bridge.marked == []


def test_publish_command_exec_tolerates_malformed_payload_json():
    bridge = _StubBridge()
    NUIBridgeActor._publish_command_exec(bridge, 7, "force_exit", "not-json")

    topic, msg = bridge._msgbus.published[0]
    assert topic == "commands.exec.NS4DCA-CTL-000"
    assert msg["command_id"] == 7
    assert msg["payload"] == {"raw": "not-json"}
    assert bridge.marked == []
