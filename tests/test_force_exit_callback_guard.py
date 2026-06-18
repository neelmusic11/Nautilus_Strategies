"""Behavioural regression tests for the force_exit guard in
``strategies/shared/nui_pg_wiring.py:_build_force_exit_handler``.

Phase 15 M-CL3 note (2026-06-18)
--------------------------------
force_exit no longer runs on the SDK-daemon command-callback path (the daemon
excludes force_exit from its claim query, nui/sdk/client.py:1327). The shared
wiring now builds a ``(payload, command_id) -> int`` *handler* installed on the
in-process ``commands.exec.{sid}`` msgbus subscription via
``install_command_lifecycle``. The handler cancels the hard-floor stop, then
delegates the close to the SDK ``submit_force_exit`` (which threads ``command_id``
→ ``cmd:<id>`` tags and returns the order count). The close_all-vs-single
mechanics now live in the SDK and are covered by the NT-V3
``test_sdk_command_lifecycle_helpers`` suite — these tests cover the *handler's*
malformed-payload guard and its delegation contract.

Reference incident (2026-06-03 S4 ralli-v1 production)
-----------------------------------------------------
The operator clicked Force-Exit-All. The manager serialised ``{"symbol": "all"}``
(instead of the canonical ``{"tradeid": "all"}``). The guard detected
``trade_id_or_all is None`` and tried to refuse with
``strategy.log.error("force_exit refused — … payload=%s", payload)``.

But NT-core's ``strategy.log.error(message, color=LogColor.RED)`` is Cython-backed
and rejects any extra positional argument with ``TypeError: an integer is
required`` (the second positional is the ``LogColor`` enum, int-backed). The
guard's log call itself crashed, the exception propagated, and S4's open positions
were never closed. The hard-floor stops were never cancelled because that branch
ran AFTER the (broken) log call.

These tests lock in:
1. The guard refuses (returns 0) without raising for any malformed payload shape.
2. After a refusal the guard does NOT cancel the hard-floor stop or call
   ``submit_force_exit`` — refusal is a no-op (and the position stays protected).
3. The guard's log calls use a single fully-formatted string — never stdlib
   ``("msg %s", arg)`` printf-style — because NT-core's Logger rejects that shape.

The ``_StrictLogger`` fake mimics NT-core's Cython signature constraint so a future
refactor reintroducing the printf-style call fails at the call site, not the diff.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_wiring():
    return importlib.import_module("strategies.shared.nui_pg_wiring")


class _StrictLogger:
    """Fake `strategy.log` whose call signatures match NT-core's
    Cython-backed Logger. Extra positional args raise the same
    ``TypeError: an integer is required`` that NT-core does. The
    optional ``color`` kwarg accepts an int and is stored for assertion.

    Hardened per R3 audit LOW #4: any unexpected kwarg (anything other
    than ``color``) is rejected with TypeError. This locks in against
    a future refactor that grows the call site to use stdlib-logging-
    style kwargs like ``stacklevel`` / ``exc_info`` / ``extra`` which
    NT-core's Cython binding would reject in production.
    """

    _ALLOWED_KWARGS = frozenset({"color"})

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int | None]] = []  # (level, msg, color)

    def _record(self, level: str, message, *extra_positional, **kwargs) -> None:
        # Mimic NT-core's strict signature. Any extra positional arg
        # would be interpreted as `color` (LogColor enum, int-backed).
        # NT-core raises `TypeError: an integer is required` because the
        # Cython binding rejects non-int values bound to `color`.
        if extra_positional:
            raise TypeError("an integer is required")
        unexpected = set(kwargs) - self._ALLOWED_KWARGS
        if unexpected:
            raise TypeError(
                f"{level.lower()}() got an unexpected keyword argument "
                f"{next(iter(unexpected))!r}"
            )
        color = kwargs.get("color")
        if color is not None and not isinstance(color, int):
            raise TypeError("an integer is required")
        if not isinstance(message, str):
            raise TypeError(f"message must be str, got {type(message).__name__}")
        self.calls.append((level, message, color))

    def error(self, message, *extra, **kwargs):  # type: ignore[no-untyped-def]
        self._record("ERROR", message, *extra, **kwargs)

    def warning(self, message, *extra, **kwargs):  # type: ignore[no-untyped-def]
        self._record("WARNING", message, *extra, **kwargs)

    def info(self, message, *extra, **kwargs):  # type: ignore[no-untyped-def]
        self._record("INFO", message, *extra, **kwargs)

    def debug(self, message, *extra, **kwargs):  # type: ignore[no-untyped-def]
        self._record("DEBUG", message, *extra, **kwargs)


class _RecordingNuiClient:
    """Captures every call to the SDK ``submit_force_exit`` so the guard's
    no-op-on-refusal contract and tagged-submit delegation can be asserted.
    Returns ``submit_return`` (default 1) as the order count."""

    def __init__(self, submit_return: int = 1) -> None:
        self.submit_calls: list[tuple[dict, int]] = []  # (payload, command_id)
        self.submit_return = submit_return

    def submit_force_exit(self, payload: dict, command_id: int) -> int:
        self.submit_calls.append((payload, command_id))
        return self.submit_return


def _make_strategy(submit_return: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        log=_StrictLogger(),
        _nui_client=_RecordingNuiClient(submit_return=submit_return),
        _hard_floor_stops={},
    )


# convenience: the command_id the lifecycle would pass to the handler
_CMD_ID = 4242


# ─────────────────────────────────────────────────────────────────────────────
# Guard refuses cleanly for malformed payloads (the load-bearing regression)
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "payload, expected_substring",
    [
        ({"symbol": "all"}, "missing"),  # the 2026-06-03 incident shape
        ({}, "missing"),
        ({"trade_row_id": None}, "missing"),
        ({"tradeid": None}, "missing"),
        ({"tradeid": "not-a-number"}, "must be"),
        ({"tradeid": ["1", "2"]}, "must be"),
        ({"tradeid": {"id": 1}}, "must be"),
        ({"tradeid": True}, "must be"),  # bool — see _is_numeric_tradeid
    ],
)
def test_guard_refuses_without_raising_for_malformed_payload(payload, expected_substring):
    """A malformed payload must produce a clean refusal (return 0), NOT an
    exception.

    Pre-fix behaviour: the guard's `log.error("msg %s", payload)` raised
    TypeError because NT-core's Logger rejects extra positional args. The fix
    uses a single fully-formatted f-string so the guard runs to completion.
    """
    wiring = _load_wiring()
    handler = wiring._build_force_exit_handler(_make_strategy())

    # MUST NOT raise; MUST return 0 (no order submitted).
    assert handler(payload, _CMD_ID) == 0


def test_guard_does_not_invoke_close_when_payload_malformed(monkeypatch):
    """After refusing, the guard MUST NOT call cancel_hard_floor_stop or the SDK
    close API — refusal must be a no-op so the position stays protected.

    The cancel_hard_floor_stop spy is the load-bearing assertion (the 2026-06-03
    S4 incident): the destructive protective-stop cancel must NOT run for a
    malformed payload. The incident payload ``{"symbol": "all"}`` carries a symbol
    (so the `if symbol:` cancel branch WOULD run) but no tradeid — the guard must
    refuse BEFORE reaching that branch. A spy (not the real no-op on an empty
    dict) ensures a future refactor that moves the cancel before the guard fails
    here."""
    cancel_calls: list = []
    monkeypatch.setattr(
        wiring_module := _load_wiring(),
        "cancel_hard_floor_stop",
        lambda **kw: cancel_calls.append(kw),
    )
    strategy = _make_strategy()
    handler = wiring_module._build_force_exit_handler(strategy)

    handler({"symbol": "all"}, _CMD_ID)  # incident payload (symbol present, no tradeid)

    assert cancel_calls == [], (
        "cancel_hard_floor_stop MUST NOT run for a malformed payload — it pops "
        "_hard_floor_stops and cancels the exchange protective stop, leaving the "
        f"live position un-protected. Got: {cancel_calls}"
    )
    assert strategy._nui_client.submit_calls == [], (
        "submit_force_exit must NOT be called after a refusal — the guard's "
        "purpose is to prevent the close path from running with a bad payload"
    )


def test_guard_logs_the_refusal_at_error_level():
    """The refusal must be logged at ERROR so it surfaces in operator
    monitoring (Telegram alerts wire on ERROR). One single fully-formatted
    log call — never printf-style."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    handler({"symbol": "all"}, _CMD_ID)

    error_calls = [c for c in strategy.log.calls if c[0] == "ERROR"]
    assert len(error_calls) == 1, (
        f"exactly one ERROR log expected on refusal; got {len(error_calls)}: "
        f"{error_calls!r}"
    )
    _, message, _ = error_calls[0]
    assert "tradeid" in message.lower() or "trade_row_id" in message.lower(), (
        f"refusal message should mention the missing field name so an "
        f"operator can fix the payload; got: {message!r}"
    )
    # The incident payload {"symbol": "all"} must appear verbatim in the
    # log so the operator can confirm exactly what was rejected.
    assert "'symbol'" in message or "symbol" in message, (
        f"refusal message should include the rejected payload for forensics; "
        f"got: {message!r}"
    )


def test_guard_message_uses_operator_plain_english_not_dev_jargon():
    """Per ~/.claude/.../feedback_operator_facing_message_style.md the
    refusal message must NOT leak internal table or API names.
    """
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    handler({"symbol": "all"}, _CMD_ID)
    error_calls = [c for c in strategy.log.calls if c[0] == "ERROR"]
    message = error_calls[0][1]

    forbidden_jargon = ("live_trades", "nui_commands", "psycopg", "Cython")
    for needle in forbidden_jargon:
        assert needle not in message, (
            f"operator-facing refusal must not leak dev jargon {needle!r}; "
            f"got message: {message!r}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Pathological payload defence (R1 audit finding #2 — MEDIUM)
# ─────────────────────────────────────────────────────────────────────────────


class _RaisingRepr:
    """A value whose __repr__ raises. Mirrors the kind of pathological
    object an upstream caller might pickle into a JSON-decoded payload
    (e.g. a Decimal subclass whose __repr__ touches a closed file)."""

    def __repr__(self) -> str:
        raise RuntimeError("repr deliberately broken")


def test_guard_does_not_blow_up_on_raising_repr_payload():
    """The lesson of the original incident is "the guard itself must never
    raise on operator input". If the payload contains an object whose __repr__
    raises, the guard must still refuse cleanly — falling back to a sentinel
    string rather than propagating the exception."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    assert handler({"symbol": _RaisingRepr()}, _CMD_ID) == 0  # malformed AND pathological

    # Must have logged exactly one refusal, did NOT submit.
    assert len(strategy.log.calls) == 1
    assert strategy._nui_client.submit_calls == []
    message = strategy.log.calls[0][1]
    assert "repr failed" in message, (
        f"when repr(payload) raises, the refusal log should carry the "
        f"sentinel '<repr failed: …>' marker; got: {message!r}"
    )


def test_guard_truncates_pathologically_large_payload():
    """A payload with thousands of keys would produce a multi-KB log line that
    truncates in Telegram (4096 char limit) or docker log viewers. The guard
    must cap repr to a readable size with an explicit truncation marker."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    huge_payload = {f"k{i}": "x" * 50 for i in range(200)}  # ~10 KB repr
    handler(huge_payload, _CMD_ID)

    assert len(strategy.log.calls) == 1
    message = strategy.log.calls[0][1]
    assert len(message) < 1500, (
        f"refusal log line must stay under ~1.5 KB to fit Telegram + "
        f"log viewer constraints; got {len(message)} chars"
    )
    assert "[truncated]" in message, (
        f"truncation must be explicit so the operator knows the repr "
        f"was cut; got: {message[-200:]!r}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# _safe_truncated_repr unit-level coverage
# ─────────────────────────────────────────────────────────────────────────────


def test_safe_truncated_repr_short_value_round_trips():
    wiring = _load_wiring()
    assert wiring._safe_truncated_repr({"tradeid": "all"}) == "{'tradeid': 'all'}"


def test_safe_truncated_repr_truncates_long_value():
    wiring = _load_wiring()
    value = "x" * 1000
    out = wiring._safe_truncated_repr(value)
    assert out.endswith("…[truncated]")
    # Cap is the data length, not the marker length.
    assert len(out) == wiring._PAYLOAD_REPR_MAX_CHARS + len("…[truncated]")


def test_safe_truncated_repr_swallows_raising_repr():
    wiring = _load_wiring()
    out = wiring._safe_truncated_repr(_RaisingRepr())
    assert out.startswith("<repr failed:")
    assert "RuntimeError" in out


# ─────────────────────────────────────────────────────────────────────────────
# R2 audit hardening: BaseException + second-refusal-path safe-wrap
# ─────────────────────────────────────────────────────────────────────────────


class _BaseExceptionRaisingRepr:
    """A value whose __repr__ raises a BaseException-but-not-Exception
    type (KeyboardInterrupt). Mirrors the R2 audit finding #1: a
    `try/except Exception` would let this propagate and crash the
    guard the original incident was supposed to seal."""

    def __repr__(self) -> str:
        raise KeyboardInterrupt("interrupt deliberately raised in __repr__")


def test_safe_truncated_repr_swallows_baseexception_repr():
    """R2 audit CRITICAL #1 lock: KeyboardInterrupt / SystemExit /
    GeneratorExit raised from __repr__ must be caught."""
    wiring = _load_wiring()
    out = wiring._safe_truncated_repr(_BaseExceptionRaisingRepr())
    assert out.startswith("<repr failed:")
    assert "KeyboardInterrupt" in out


def test_guard_does_not_crash_on_raising_tradeid_value():
    """R2 audit CRITICAL #2 lock: the second refusal branch (non-'all',
    non-numeric tradeid) logs `{trade_id_or_all!r}`. If the value's __repr__
    raises, a bare !r in the f-string would crash the guard. Wrapping via
    _safe_truncated_repr keeps the refusal clean."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    # tradeid is a non-numeric, non-'all' object whose repr raises. First guard
    # ('is None') doesn't catch it; _is_numeric_tradeid rejects it; the second
    # refusal branch's log call therefore runs against it.
    assert handler({"tradeid": _RaisingRepr()}, _CMD_ID) == 0

    assert len(strategy.log.calls) == 1
    assert strategy._nui_client.submit_calls == []
    message = strategy.log.calls[0][1]
    assert "repr failed" in message, (
        f"second refusal branch must wrap trade_id_or_all through the "
        f"safe-repr helper; got: {message!r}"
    )


def test_guard_does_not_crash_on_baseexception_raising_tradeid():
    """Same as above but the tradeid's __repr__ raises a BaseException-only
    type. Combined R2 #1 + R2 #2 lock."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    assert handler({"tradeid": _BaseExceptionRaisingRepr()}, _CMD_ID) == 0

    assert len(strategy.log.calls) == 1
    assert strategy._nui_client.submit_calls == []
    message = strategy.log.calls[0][1]
    assert "KeyboardInterrupt" in message


def test_guard_happy_path_does_not_invoke_safe_repr(monkeypatch):
    """R2 audit HIGH #3 lock: `_safe_truncated_repr` must NOT be called on the
    happy paths (tradeid='all' or valid integer). The helper is invoked only
    inside refusal branches."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    calls = []
    real_helper = wiring._safe_truncated_repr

    def _spy(value):
        calls.append(value)
        return real_helper(value)

    monkeypatch.setattr(wiring, "_safe_truncated_repr", _spy)

    # Happy path: close-all.
    handler({"tradeid": "all"}, _CMD_ID)
    assert calls == [], (
        f"happy path must NOT invoke _safe_truncated_repr; got {calls!r}"
    )

    # Happy path: single tradeid.
    handler({"tradeid": 7}, _CMD_ID)
    assert calls == [], (
        f"single-tradeid happy path must NOT invoke _safe_truncated_repr; "
        f"got {calls!r}"
    )

    # Refusal path: MUST invoke (sanity check that the spy works).
    handler({"symbol": "all"}, _CMD_ID)  # missing tradeid → refusal
    assert len(calls) == 1, (
        f"refusal path must invoke _safe_truncated_repr exactly once on "
        f"payload; got {len(calls)} invocations"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Happy path — delegates to the SDK submit_force_exit with command_id, returns
# the order count. The close_all-vs-single mechanics + cmd:<id> tagging live in
# the SDK (NT-V3 test_sdk_command_lifecycle_helpers) — here we lock the handler's
# delegation contract: it threads payload + command_id and returns the count.
# ─────────────────────────────────────────────────────────────────────────────


def test_handler_close_all_delegates_with_command_id_and_returns_count():
    """The canonical close-all payload must reach submit_force_exit(payload,
    command_id) and the handler must return the SDK's order count."""
    wiring = _load_wiring()
    strategy = _make_strategy(submit_return=3)
    handler = wiring._build_force_exit_handler(strategy)

    assert handler({"tradeid": "all"}, _CMD_ID) == 3
    assert strategy._nui_client.submit_calls == [({"tradeid": "all"}, _CMD_ID)]


def test_handler_single_trade_id_int_delegates_with_command_id():
    """An integer tradeid must reach submit_force_exit unchanged, threading the
    command_id; cancel_hard_floor_stop for the symbol runs first without error."""
    wiring = _load_wiring()
    strategy = _make_strategy(submit_return=1)
    handler = wiring._build_force_exit_handler(strategy)

    payload = {"tradeid": 4321, "symbol": "BTCUSDT"}
    assert handler(payload, _CMD_ID) == 1
    assert strategy._nui_client.submit_calls == [(payload, _CMD_ID)]


def test_handler_single_trade_id_numeric_string_delegates():
    """A numeric-string tradeid (from JSON) must pass the guard and delegate."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    payload = {"tradeid": "4321", "symbol": "ETHUSDT"}
    assert handler(payload, _CMD_ID) == 1
    assert strategy._nui_client.submit_calls == [(payload, _CMD_ID)]


def test_handler_accepts_legacy_trade_row_id():
    """The legacy 'trade_row_id' wire field must still pass the guard."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    handler = wiring._build_force_exit_handler(strategy)

    payload = {"trade_row_id": "100"}
    assert handler(payload, _CMD_ID) == 1
    assert strategy._nui_client.submit_calls == [(payload, _CMD_ID)]
