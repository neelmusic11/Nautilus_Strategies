"""Focused contract tests for the lazy executor transport."""

from __future__ import annotations

import inspect
import sys
import types
from pathlib import Path

import pytest

from strategies.shared.identity_repair_executor_transport import (
    IdentityRepairExecutorTransport,
    IdentityRepairExecutorUnavailable,
)
import strategies.shared.identity_repair_executor_transport as transport_module


class Conn:
    def __init__(self):
        self.autocommit = None
        self.rollback_count = 0
        self.commit_count = 0
        self.closed = 0

    def commit(self):
        self.commit_count += 1

    def rollback(self):
        self.rollback_count += 1

    def close(self):
        self.closed += 1


def install(
    monkeypatch,
    *,
    apply=None,
    claim=None,
    claim_verification=None,
    finalize_verification=None,
    recover=None,
    connect=None,
):
    def request_type(name):
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

        return type(name, (), {"__init__": __init__})

    sdk = types.SimpleNamespace(
        IdentityRepairApplyRequest=request_type("Req"),
        apply_identity_repair=apply or (lambda *_: {"ok": True}),
        ClaimIdentityRepairCommandRequest=request_type("ClaimReq"),
        claim_identity_repair_command=claim or (lambda *_: {"claimed": True}),
        ClaimIdentityRepairVerificationRequest=request_type("VerifyClaimReq"),
        claim_identity_repair_verification=(
            claim_verification or (lambda *_: {"verification_claimed": True})
        ),
        FinalizeIdentityRepairVerificationRequest=request_type("VerifyFinalizeReq"),
        finalize_identity_repair_verification=(
            finalize_verification or (lambda *_: {"verification_finalized": True})
        ),
        RecoverIdentityRepairCommandRequest=request_type("RecoverReq"),
        recover_identity_repair_command=recover or (lambda *_: {"recovered": True}),
    )
    monkeypatch.setitem(sys.modules, "sdk.identity_repair_executor", sdk)
    monkeypatch.setitem(
        sys.modules,
        "psycopg2",
        types.SimpleNamespace(connect=connect or (lambda *_a, **_k: Conn())),
    )
    return sdk


def test_task18_wrappers_construct_only_core_sdk_requests(monkeypatch):
    calls = []
    sdk = install(
        monkeypatch,
        claim_verification=lambda _conn, request: calls.append(("claim", request)) or "claimed",
        finalize_verification=lambda _conn, request: calls.append(("finalize", request)) or "finalized",
        recover=lambda _conn, request: calls.append(("recover", request)) or "recovered",
    )
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")

    assert transport.claim_verification(
        command_id=7, lease_id="verify", lease_seconds=30,
    ) == "claimed"
    assert transport.finalize_verification(
        command_id=7,
        lease_id="verify",
        verification_attempt=2,
        outcome="unproven",
        readiness_receipt={"committed_position_id": "P", "same_side_report_ids": []},
        error_detail="empty",
    ) == "finalized"
    assert transport.recover_command(command_id=7) == "recovered"
    assert [kind for kind, _request in calls] == ["claim", "finalize", "recover"]
    assert type(calls[0][1]) is sdk.ClaimIdentityRepairVerificationRequest
    assert type(calls[1][1]) is sdk.FinalizeIdentityRepairVerificationRequest
    assert calls[1][1].verification_attempt == 2
    assert type(calls[2][1]) is sdk.RecoverIdentityRepairCommandRequest


def test_absent_dsn_is_disabled_without_importing_or_connecting(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "psycopg2",
        types.SimpleNamespace(connect=lambda *_a, **_k: pytest.fail("connect")),
    )
    transport = IdentityRepairExecutorTransport()
    assert not transport.enabled
    with pytest.raises(RuntimeError):
        transport.execute(object())


@pytest.mark.parametrize(
    "dsn",
    [
        "",
        "not a dsn",
        "postgresql:///db",
        "postgresql://?foo",
        "postgresql://#x",
        "postgresql://:",
        "postgresql://user@:5432/db",
        "postgresql://db:abc/db",
        "postgresql://db:0/db",
        "postgresql://db:65536/db",
        "postgresql://db:5432:1/db",
        "postgresql://db host/db",
        "postgresql://db\n/db",
        "host=",
    ],
)
def test_invalid_dsn_disables_without_importing_sdk_or_connecting(monkeypatch, dsn):
    imports = []
    monkeypatch.setattr(
        transport_module,
        "_import_module",
        lambda name: imports.append(name) or pytest.fail("unexpected import"),
    )
    transport = IdentityRepairExecutorTransport(dsn)
    assert not transport.enabled
    assert imports == []


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://db/db",
        "postgres://user:password@db:5432/trades",
        "postgresql://[2001:db8::1]:5432/trades",
        "postgresql://user@db/trades",
    ],
)
def test_valid_url_dsn_requires_host_but_accepts_userinfo_and_ipv6(monkeypatch, dsn):
    sdk = install(monkeypatch)
    monkeypatch.setattr(
        transport_module,
        "_import_module",
        lambda name: sdk if name == "sdk.identity_repair_executor" else pytest.fail(name),
    )
    assert IdentityRepairExecutorTransport(dsn).enabled


@pytest.mark.parametrize(
    "dsn",
    [
        "host=db foo=bar",
        "host=db host=other",
        "host= dbname=trades",
        "host=db dbname=",
        "host=db malformed",
        'host="unterminated dbname=trades',
    ],
)
def test_keyword_dsn_rejects_unknown_duplicate_blank_or_malformed_fields(
    monkeypatch, dsn
):
    imports = []
    monkeypatch.setattr(
        transport_module,
        "_import_module",
        lambda name: imports.append(name) or pytest.fail("unexpected import"),
    )
    transport = IdentityRepairExecutorTransport(dsn)
    assert not transport.enabled
    assert transport.disabled_reason == "executor DSN is malformed"
    assert imports == []


@pytest.mark.parametrize(
    "dsn",
    [
        "host=db port=5432 user=repair dbname=trades",
        'host="db primary" user=repair password="p a s s" dbname=trades',
        r"host=db\ primary user=repair dbname=trades",
    ],
)
def test_supported_keyword_dsn_constructs_without_connecting(monkeypatch, dsn):
    sdk = install(monkeypatch)
    imports = []
    monkeypatch.setattr(
        transport_module,
        "_import_module",
        lambda name: imports.append(name) or sdk,
    )
    transport = IdentityRepairExecutorTransport(dsn)
    assert transport.enabled
    assert imports == ["sdk.identity_repair_executor"]


def test_constructor_rejects_non_exact_string_without_sdk_import(monkeypatch):
    imports = []
    monkeypatch.setattr(
        transport_module,
        "_import_module",
        lambda name: imports.append(name) or pytest.fail("unexpected import"),
    )
    class Dsn(str):
        pass

    transport = IdentityRepairExecutorTransport(Dsn("postgresql://u:p@h/db"))
    assert transport.enabled is False
    assert imports == []


def test_constructor_has_no_timeout_knobs():
    assert tuple(inspect.signature(IdentityRepairExecutorTransport).parameters) == (
        "executor_dsn",
    )


@pytest.mark.parametrize(
    "sdk",
    [
        types.SimpleNamespace(
            IdentityRepairApplyRequest=type("Req", (), {}),
            apply_identity_repair=lambda *_: None,
        ),
        types.SimpleNamespace(
            IdentityRepairApplyRequest=type("Req", (), {}),
            apply_identity_repair=lambda *_: None,
            ClaimIdentityRepairCommandRequest=object(),
            claim_identity_repair_command=lambda *_: None,
        ),
        types.SimpleNamespace(
            IdentityRepairApplyRequest=type("Req", (), {}),
            apply_identity_repair=lambda *_: None,
            ClaimIdentityRepairCommandRequest=type("ClaimReq", (), {}),
            claim_identity_repair_command=None,
        ),
    ],
)
def test_missing_or_incompatible_claim_sdk_disables_construction_before_connect(
    monkeypatch, sdk
):
    imports = []
    monkeypatch.setattr(
        transport_module,
        "_import_module",
        lambda name: imports.append(name) or sdk,
    )
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    assert not transport.enabled
    assert imports == ["sdk.identity_repair_executor"]


@pytest.mark.parametrize(
    "sdk",
    [
        types.SimpleNamespace(apply_identity_repair=lambda *_: None),
        types.SimpleNamespace(IdentityRepairApplyRequest=object()),
        types.SimpleNamespace(
            IdentityRepairApplyRequest=type("Req", (), {}),
            apply_identity_repair=None,
        ),
    ],
)
def test_incompatible_sdk_disables_construction_without_connect(monkeypatch, sdk):
    calls = []
    monkeypatch.setattr(
        transport_module,
        "_import_module",
        lambda name: sdk if name == "sdk.identity_repair_executor" else pytest.fail(name),
    )
    monkeypatch.setitem(
        sys.modules,
        "psycopg2",
        types.SimpleNamespace(connect=lambda *_a, **_k: calls.append(True)),
    )
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    assert not transport.enabled
    with pytest.raises(IdentityRepairExecutorUnavailable):
        transport.execute(object())
    assert calls == []


def test_internal_sdk_import_error_disables_without_layout_fallback(monkeypatch):
    imports = []

    def import_module(name):
        imports.append(name)
        if name == "sdk.identity_repair_executor":
            raise ImportError("missing internal dependency", name="internal_dependency")
        pytest.fail(f"unexpected fallback import: {name}")

    monkeypatch.setattr(transport_module, "_import_module", import_module)
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    assert not transport.enabled
    assert imports == ["sdk.identity_repair_executor"]


def test_construction_is_lazy_and_exact_request_is_checked_before_connect(monkeypatch):
    sdk = types.SimpleNamespace(
        IdentityRepairApplyRequest=type("Req", (), {}),
        apply_identity_repair=lambda *_a: None,
        ClaimIdentityRepairCommandRequest=type("ClaimReq", (), {}),
        claim_identity_repair_command=lambda *_a: None,
    )
    monkeypatch.setitem(sys.modules, "sdk.identity_repair_executor", sdk)
    calls = []
    monkeypatch.setitem(
        sys.modules,
        "psycopg2",
        types.SimpleNamespace(connect=lambda *a, **k: calls.append((a, k))),
    )
    IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    assert calls == []


def test_subclassed_request_is_rejected_before_connect(monkeypatch):
    calls = []
    sdk = install(monkeypatch, connect=lambda *_a, **_k: calls.append(True))
    class Derived(sdk.IdentityRepairApplyRequest):
        pass

    with pytest.raises(TypeError, match="exact IdentityRepairApplyRequest"):
        IdentityRepairExecutorTransport("postgresql://u:p@h/db").execute(Derived())
    assert calls == []


def test_wrong_request_object_is_rejected_before_connect(monkeypatch):
    calls = []
    install(monkeypatch, connect=lambda *_a, **_k: calls.append(True))
    with pytest.raises(TypeError, match="exact IdentityRepairApplyRequest"):
        IdentityRepairExecutorTransport("postgresql://u:p@h/db").execute(object())
    assert calls == []


def test_claim_subclassed_request_is_rejected_before_connect(monkeypatch):
    calls = []
    sdk = install(monkeypatch, connect=lambda *_a, **_k: calls.append(True))

    class Derived(sdk.ClaimIdentityRepairCommandRequest):
        pass

    with pytest.raises(TypeError, match="exact ClaimIdentityRepairCommandRequest"):
        IdentityRepairExecutorTransport("postgresql://u:p@h/db").claim(Derived())
    assert calls == []


def test_claim_command_constructs_exact_sdk_request_and_delegates_once(monkeypatch):
    constructed = []

    class ClaimRequest:
        def __init__(self, *, command_id, lease_id, lease_seconds):
            constructed.append((command_id, lease_id, lease_seconds))

    sdk = install(monkeypatch)
    sdk.ClaimIdentityRepairCommandRequest = ClaimRequest
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    delegated = []
    transport.claim = lambda request: delegated.append(request) or {"claimed": True}

    assert transport.claim_command(
        command_id=42,
        lease_id="lease-42",
        lease_seconds=30,
    ) == {"claimed": True}
    assert constructed == [(42, "lease-42", 30)]
    assert len(delegated) == 1
    assert delegated[0].__class__ is ClaimRequest


def test_claim_command_invalid_core_request_fails_before_delegation_or_connect(monkeypatch):
    calls = []

    class ValidatingClaimRequest:
        def __init__(self, *, command_id, lease_id, lease_seconds):
            if command_id != 1:
                raise ValueError("Core rejected command_id")

    sdk = install(
        monkeypatch,
        connect=lambda *_a, **_k: calls.append(True) or pytest.fail("connect"),
    )
    sdk.ClaimIdentityRepairCommandRequest = ValidatingClaimRequest
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    transport.claim = lambda _request: pytest.fail("delegate")

    with pytest.raises(ValueError, match="Core rejected command_id"):
        transport.claim_command(command_id=0, lease_id="lease", lease_seconds=30)
    assert calls == []


def test_claim_command_is_keyword_only_and_has_no_caller_timeout_knobs():
    assert tuple(inspect.signature(IdentityRepairExecutorTransport.claim_command).parameters) == (
        "self",
        "command_id",
        "lease_id",
        "lease_seconds",
    )
    assert all(
        parameter.kind is inspect.Parameter.KEYWORD_ONLY
        for parameter in tuple(
            inspect.signature(IdentityRepairExecutorTransport.claim_command).parameters.values()
        )[1:]
    )


def test_claim_success_uses_fresh_connection_and_delegates_transaction_to_sdk(monkeypatch):
    calls = []
    conn = Conn()
    claimed = []

    def claim(c, request):
        claimed.append((c, request))
        return {"status": "claimed"}

    sdk = install(
        monkeypatch,
        claim=claim,
        connect=lambda *a, **k: calls.append((a, k)) or conn,
    )
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    request = sdk.ClaimIdentityRepairCommandRequest()
    assert transport.claim(request) == {"status": "claimed"}
    assert calls == [
        (("postgresql://u:p@h/db",), {
            "connect_timeout": 3,
            "options": "-c statement_timeout=10000 -c lock_timeout=2000",
        })
    ]
    assert conn.autocommit is False
    assert claimed == [(conn, request)]
    assert conn.commit_count == 0
    assert conn.closed == 1


@pytest.mark.parametrize("code", ["55000", "22023", "XX000"])
def test_claim_operation_errors_roll_back_close_and_leave_capability_enabled(
    monkeypatch, code
):
    conn = Conn()
    error = RuntimeError(code)
    error.pgcode = code
    sdk = install(
        monkeypatch,
        claim=lambda *_: (_ for _ in ()).throw(error),
        connect=lambda *_a, **_k: conn,
    )
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    with pytest.raises(RuntimeError, match=code):
        transport.claim(sdk.ClaimIdentityRepairCommandRequest())
    assert conn.rollback_count == 1
    assert conn.closed == 1
    assert transport.enabled


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("42883", "migration function unavailable"),
        ("42501", "lacks identity-repair permission"),
    ],
)
def test_claim_capability_errors_latch_and_raise_unavailable(monkeypatch, code, reason):
    conn = Conn()
    error = RuntimeError(code)
    error.pgcode = code
    sdk = install(
        monkeypatch,
        claim=lambda *_: (_ for _ in ()).throw(error),
        connect=lambda *_a, **_k: conn,
    )
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    with pytest.raises(IdentityRepairExecutorUnavailable, match=reason):
        transport.claim(sdk.ClaimIdentityRepairCommandRequest())
    assert conn.rollback_count == 1
    assert conn.closed == 1
    assert not transport.enabled


def test_claim_connect_failure_latches_and_second_call_does_not_retry(monkeypatch):
    attempts = []
    sdk = install(
        monkeypatch,
        connect=lambda *_a, **_k: attempts.append(True)
        or (_ for _ in ()).throw(OSError("down")),
    )
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    request = sdk.ClaimIdentityRepairCommandRequest()
    with pytest.raises(IdentityRepairExecutorUnavailable):
        transport.claim(request)
    with pytest.raises(IdentityRepairExecutorUnavailable):
        transport.claim(request)
    assert attempts == [True]


def test_success_exact_dsn_kwargs_autocommit_apply_once_and_close(monkeypatch):
    calls = []
    conn = Conn()
    applied = []

    def apply(c, r):
        applied.append((c, r))
        return {"ok": 1}

    sdk = install(
        monkeypatch, apply=apply, connect=lambda *a, **k: calls.append((a, k)) or conn
    )
    t = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    req = sdk.IdentityRepairApplyRequest()
    assert t.execute(req) == {"ok": 1}
    assert calls == [
        (
            ("postgresql://u:p@h/db",),
            {
                "connect_timeout": 3,
                "options": "-c statement_timeout=10000 -c lock_timeout=2000",
            },
        )
    ]
    assert (
        conn.autocommit is False
        and applied == [(conn, req)]
        and conn.commit_count == 0
        and conn.closed == 1
    )


def test_each_success_uses_a_fresh_connection(monkeypatch):
    issued = [Conn(), Conn()]
    connections = list(issued)
    sdk = install(monkeypatch, connect=lambda *_a, **_k: connections.pop(0))
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    transport.execute(sdk.IdentityRepairApplyRequest())
    transport.execute(sdk.IdentityRepairApplyRequest())
    assert all(connection.closed == 1 for connection in issued)


def test_apply_failure_rolls_back_closes_and_ordinary_error_stays_enabled(monkeypatch):
    conn = Conn()
    failure = RuntimeError("boom")
    sdk = install(
        monkeypatch,
        apply=lambda *_: (_ for _ in ()).throw(failure),
        connect=lambda *_a, **_k: conn,
    )
    t = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    with pytest.raises(RuntimeError, match="boom"):
        t.execute(sdk.IdentityRepairApplyRequest())
    assert conn.rollback_count == 1 and conn.closed == 1 and t.enabled


def test_autocommit_failure_rolls_back_closes_and_stays_enabled(monkeypatch):
    class BrokenAutocommitConn(Conn):
        @property
        def autocommit(self):
            return None

        @autocommit.setter
        def autocommit(self, value):
            if value is False:
                raise RuntimeError("autocommit denied")

    conn = BrokenAutocommitConn()
    sdk = install(monkeypatch, connect=lambda *_a, **_k: conn)
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    with pytest.raises(RuntimeError, match="autocommit denied"):
        transport.execute(sdk.IdentityRepairApplyRequest())
    assert conn.rollback_count == 1 and conn.closed == 1 and transport.enabled


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("42883", "migration function unavailable"),
        ("42501", "lacks identity-repair permission"),
    ],
)
def test_capability_failures_latch_and_raise_unavailable(monkeypatch, code, reason):
    conn = Conn()
    error = RuntimeError(code)
    error.pgcode = code
    sdk = install(
        monkeypatch,
        apply=lambda *_: (_ for _ in ()).throw(error),
        connect=lambda *_a, **_k: conn,
    )
    t = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    with pytest.raises(IdentityRepairExecutorUnavailable, match=reason):
        t.execute(sdk.IdentityRepairApplyRequest())
    assert conn.rollback_count == 1 and conn.closed == 1 and not t.enabled
    with pytest.raises(IdentityRepairExecutorUnavailable):
        t.execute(sdk.IdentityRepairApplyRequest())


def test_unknown_sqlstate_is_an_ordinary_error_and_remains_enabled(monkeypatch):
    conn = Conn()
    error = RuntimeError("unexpected")
    error.pgcode = "XX000"
    sdk = install(
        monkeypatch,
        apply=lambda *_: (_ for _ in ()).throw(error),
        connect=lambda *_a, **_k: conn,
    )
    transport = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    with pytest.raises(RuntimeError, match="unexpected"):
        transport.execute(sdk.IdentityRepairApplyRequest())
    assert conn.rollback_count == 1 and conn.closed == 1 and transport.enabled


def test_connect_failure_latches_and_raises_unavailable(monkeypatch):
    attempts = []
    sdk = install(
        monkeypatch,
        connect=lambda *_a, **_k: attempts.append(True)
        or (_ for _ in ()).throw(OSError("down")),
    )
    t = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    with pytest.raises(IdentityRepairExecutorUnavailable):
        t.execute(sdk.IdentityRepairApplyRequest())
    assert not t.enabled
    with pytest.raises(IdentityRepairExecutorUnavailable):
        t.execute(sdk.IdentityRepairApplyRequest())
    assert attempts == [True]


def test_missing_sdk_disables_without_connect(monkeypatch):
    monkeypatch.delitem(sys.modules, "sdk.identity_repair_executor", raising=False)
    monkeypatch.setitem(
        sys.modules,
        "psycopg2",
        types.SimpleNamespace(connect=lambda *_a, **_k: pytest.fail("connect")),
    )
    monkeypatch.setattr(
        transport_module,
        "_import_module",
        lambda name: (_ for _ in ()).throw(ImportError(name)),
    )
    t = IdentityRepairExecutorTransport("postgresql://u:p@h/db")
    assert not t.enabled
    with pytest.raises(IdentityRepairExecutorUnavailable):
        t.execute(object())


def test_source_boundary_has_no_configuration_or_bridge_tokens():
    source = transport_module.__file__
    assert source is not None
    text = Path(source).read_text(encoding="utf-8")
    forbidden = (
        "os.environ", "getenv", "_read_dsn", "_pg_conn", "pg_listen",
        "command claim", "command enqueue", "journal sql",
        "command enqueue", "journal sql",
    )
    assert not any(token in text.lower() for token in forbidden)
