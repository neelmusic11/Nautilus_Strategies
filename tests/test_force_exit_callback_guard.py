"""Behavioural regression tests for the force_exit guard in
``strategies/shared/nui_pg_wiring.py:_build_force_exit_callback``.

Reference incident (2026-06-03 S4 ralli-v1 production)
-----------------------------------------------------
The operator clicked the Force-Exit-All button on the dashboard. The
manager API serialised a payload of ``{"symbol": "all"}`` (instead of the
canonical ``{"tradeid": "all"}``) into ``nui_commands``. The SDK's
CommandProcessor dispatched it to ``_force_exit_cb`` on S4. The guard at
nui_pg_wiring.py:178 correctly detected ``trade_id_or_all is None`` and
tried to refuse with ``strategy.log.error("force_exit refused — …
payload=%s", payload)``.

But NT-core's ``strategy.log.error(message, color=LogColor.RED)`` is
Cython-backed and rejects any extra positional argument with
``TypeError: an integer is required`` (the second positional is the
``LogColor`` enum, which is int-backed). The guard's log call itself
crashed. The exception propagated out of ``_force_exit_cb`` past the
``return`` statement, the CommandProcessor caught it and marked the
command as failed, and S4's 6 open positions were never closed despite
the operator's intent. The hard-floor stops on those symbols also were
never cancelled because that branch ran AFTER the (broken) log call.

These tests lock in:
1. The guard must refuse without raising for any malformed payload shape.
2. The guard must not invoke ``cancel_hard_floor_stop`` or
   ``close_all_positions`` / ``close_position`` after a refusal.
3. The guard's log calls must use a single fully-formatted string —
   never stdlib ``("msg %s", arg)`` printf-style — because NT-core's
   Logger rejects that shape at runtime.

The test harness includes a ``_StrictLogger`` fake whose ``error`` /
``warning`` / ``info`` / ``debug`` methods mimic NT-core's signature
constraint: only ``(message)`` or ``(message, color=int)`` is accepted.
Anything else raises the same ``TypeError`` NT-core does in production.
This is the load-bearing piece — if a future refactor reintroduces the
printf-style call, these tests fail at the call site, not just by
inspecting the diff.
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
    """Captures every call to the SDK close-position API so the guard's
    no-op contract can be asserted."""

    def __init__(self) -> None:
        self.close_all_calls: list[dict] = []
        self.close_single_calls: list[dict] = []

    def close_all_positions(self, **kwargs) -> None:
        self.close_all_calls.append(kwargs)

    def close_position(self, **kwargs) -> None:
        self.close_single_calls.append(kwargs)


def _make_strategy() -> SimpleNamespace:
    return SimpleNamespace(
        log=_StrictLogger(),
        _nui_client=_RecordingNuiClient(),
        _hard_floor_stops={},
    )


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
    """A malformed payload must produce a clean refusal, NOT an exception.

    Pre-fix behaviour: the guard's `log.error("msg %s", payload)` raised
    TypeError because NT-core's Logger rejects extra positional args.
    The exception bubbled up to CommandProcessor and the operator's
    Force-Exit-All silently did nothing. The fix uses a single
    fully-formatted f-string so the guard runs to completion.
    """
    wiring = _load_wiring()
    cb = wiring._build_force_exit_callback(_make_strategy())

    # MUST NOT raise. Pre-fix this raised TypeError("an integer is required").
    cb(payload)


def test_guard_does_not_invoke_close_when_payload_malformed():
    """After refusing, the guard MUST NOT call cancel_hard_floor_stop or
    the SDK close API — refusal must be a no-op."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"symbol": "all"})  # incident payload

    assert strategy._nui_client.close_all_calls == [], (
        "close_all_positions must NOT be called after a refusal — the "
        "guard's purpose is to prevent the close path from running with "
        "a bad payload"
    )
    assert strategy._nui_client.close_single_calls == [], (
        "close_position must NOT be called after a refusal"
    )


def test_guard_logs_the_refusal_at_error_level():
    """The refusal must be logged at ERROR so it surfaces in operator
    monitoring (Telegram alerts wire on ERROR). One single fully-
    formatted log call — never printf-style."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"symbol": "all"})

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
    refusal message must NOT leak internal table or API names. R1 audit
    finding #1 (HIGH): the pre-fix wording mentioned "live_trades row"
    which is a PostgreSQL implementation detail an operator should not
    need to know.

    Note on what's banned vs intentional:
    - "live_trades", "nui_commands", "psycopg" — Postgres table / driver
      names. Implementation detail. Banned.
    - "Cython" — Python-runtime implementation detail. Banned.
    - "open position", "stop-loss", "tradeid" — trader-facing vocabulary
      that an operator already understands. INTENTIONAL, not in the
      forbidden list.
    """
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"symbol": "all"})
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
    """The lesson of the original incident is "the guard itself must
    never raise on operator input". If the operator's payload contains
    an object whose __repr__ raises, the guard must still produce a
    clean refusal — falling back to a sentinel string rather than
    propagating the exception."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"symbol": _RaisingRepr()})  # malformed AND pathological

    # Must have logged exactly one refusal, did NOT call close.
    assert len(strategy.log.calls) == 1
    assert strategy._nui_client.close_all_calls == []
    assert strategy._nui_client.close_single_calls == []
    message = strategy.log.calls[0][1]
    assert "repr failed" in message, (
        f"when repr(payload) raises, the refusal log should carry the "
        f"sentinel '<repr failed: …>' marker; got: {message!r}"
    )


def test_guard_truncates_pathologically_large_payload():
    """A payload with thousands of keys would produce a multi-KB log
    line that truncates in Telegram (4096 char limit per message) or
    docker log viewers. The guard must cap repr to a readable size
    with an explicit truncation marker."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    huge_payload = {f"k{i}": "x" * 50 for i in range(200)}  # ~10 KB repr
    cb(huge_payload)

    assert len(strategy.log.calls) == 1
    message = strategy.log.calls[0][1]
    # Message itself bounded — refusal preamble + the truncated repr.
    # ~1 KB ceiling is generous; the 500-char repr cap is the
    # load-bearing piece.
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
    GeneratorExit raised from __repr__ must be caught. The original
    `except Exception` would have let these escape. Per the
    operator-safety contract this helper MUST NOT propagate any
    exception class so the guard above it can finish refusing."""
    wiring = _load_wiring()
    out = wiring._safe_truncated_repr(_BaseExceptionRaisingRepr())
    assert out.startswith("<repr failed:")
    assert "KeyboardInterrupt" in out


def test_guard_does_not_crash_on_raising_tradeid_value():
    """R2 audit CRITICAL #2 lock: the second refusal branch (non-'all',
    non-numeric tradeid) logs `{trade_id_or_all!r}`. If the value's
    __repr__ raises, the bare !r in the f-string would crash the
    guard. Wrapping via _safe_truncated_repr keeps the refusal clean."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    # tradeid is a non-numeric, non-'all' object whose repr raises.
    # First guard ('is None') doesn't catch it (the value is not None);
    # _is_numeric_tradeid rejects it (it's neither int / str / bool);
    # the second refusal branch's log call therefore runs against it.
    cb({"tradeid": _RaisingRepr()})

    # Must have logged a single refusal, did NOT call close.
    assert len(strategy.log.calls) == 1
    assert strategy._nui_client.close_all_calls == []
    assert strategy._nui_client.close_single_calls == []
    message = strategy.log.calls[0][1]
    assert "repr failed" in message, (
        f"second refusal branch must wrap trade_id_or_all through the "
        f"safe-repr helper; got: {message!r}"
    )


def test_guard_does_not_crash_on_baseexception_raising_tradeid():
    """Same as above but the tradeid's __repr__ raises a BaseException-
    only type. Combined R2 #1 + R2 #2 lock."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"tradeid": _BaseExceptionRaisingRepr()})

    assert len(strategy.log.calls) == 1
    assert strategy._nui_client.close_all_calls == []
    assert strategy._nui_client.close_single_calls == []
    message = strategy.log.calls[0][1]
    assert "KeyboardInterrupt" in message


def test_guard_happy_path_does_not_invoke_safe_repr(monkeypatch):
    """R2 audit HIGH #3 lock: `_safe_truncated_repr` must NOT be called
    on the happy paths (tradeid='all' or valid integer). Pre-R2-fix
    `_payload_repr` was computed eagerly at the top of `_force_exit_cb`,
    meaning every successful dispatch paid the repr() + truncation cost
    AND was exposed to pathological-repr crashes even on the happy
    path. After the fix, the helper is invoked only inside refusal
    branches."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    calls = []
    real_helper = wiring._safe_truncated_repr

    def _spy(value):
        calls.append(value)
        return real_helper(value)

    monkeypatch.setattr(wiring, "_safe_truncated_repr", _spy)

    # Happy path: close-all.
    cb({"tradeid": "all"})
    assert calls == [], (
        f"happy path must NOT invoke _safe_truncated_repr; got {calls!r}"
    )

    # Happy path: single tradeid.
    cb({"tradeid": 7})
    assert calls == [], (
        f"single-tradeid happy path must NOT invoke _safe_truncated_repr; "
        f"got {calls!r}"
    )

    # Refusal path: MUST invoke (sanity check that the spy works).
    cb({"symbol": "all"})  # missing tradeid → refusal
    assert len(calls) == 1, (
        f"refusal path must invoke _safe_truncated_repr exactly once on "
        f"payload; got {len(calls)} invocations"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Happy path still works
# ─────────────────────────────────────────────────────────────────────────────


def test_guard_accepts_close_all_sentinel():
    """The canonical close-all payload must reach close_all_positions."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"tradeid": "all"})

    assert strategy._nui_client.close_all_calls == [{"order_type": "market"}]
    assert strategy._nui_client.close_single_calls == []


def test_guard_accepts_single_trade_id_int():
    """An integer tradeid must reach close_position(trade_id=int)."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"tradeid": 4321, "symbol": "BTCUSDT"})

    assert strategy._nui_client.close_all_calls == []
    assert strategy._nui_client.close_single_calls == [
        {"trade_id": 4321, "order_type": "market"}
    ]


def test_guard_accepts_single_trade_id_numeric_string():
    """A numeric-string tradeid (from JSON) must be coerced to int."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"tradeid": "4321", "symbol": "ETHUSDT"})

    assert strategy._nui_client.close_single_calls == [
        {"trade_id": 4321, "order_type": "market"}
    ]


def test_guard_accepts_legacy_trade_row_id():
    """The legacy 'trade_row_id' wire field must still work."""
    wiring = _load_wiring()
    strategy = _make_strategy()
    cb = wiring._build_force_exit_callback(strategy)

    cb({"trade_row_id": "100"})

    assert strategy._nui_client.close_single_calls == [
        {"trade_id": 100, "order_type": "market"}
    ]
