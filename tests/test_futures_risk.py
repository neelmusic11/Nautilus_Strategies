"""Regression coverage for G8 / F16.4 — margin_ratio_ok() contract.

The helper is the only thing between a signal-strength-sized entry and
a liquidation cascade when multiple positions move adversely together.
These tests lock in every branch of the contract documented in
``strategies/shared/futures_risk.py``.
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal
from datetime import datetime, timezone
import sys
import threading
import time
from pathlib import Path
from typing import get_type_hints
from urllib.parse import parse_qs

import pytest
import requests


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from strategies.shared import futures_risk  # noqa: E402
from strategies.shared.futures_risk import (  # noqa: E402
    FuturesRiskClient,
    LeverageApplyResult,
    SymbolRiskConfig,
    margin_ratio_ok,
)


class _Response:
    def __init__(self, status_code: int, payload: object, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self) -> object:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Session:
    def __init__(
        self, *, gets: list[object] | None = None, posts: list[object] | None = None
    ) -> None:
        self.gets = deque(gets or [])
        self.posts = deque(posts or [])
        self.calls: list[tuple[str, str, dict]] = []

    def _call(self, method: str, url: str, queue: deque, **kwargs: object) -> object:
        self.calls.append((method, url, kwargs))
        outcome = queue.popleft()
        if callable(outcome):
            return outcome(**kwargs)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def get(self, url: str, **kwargs: object) -> object:
        return self._call("GET", url, self.gets, **kwargs)

    def post(self, url: str, **kwargs: object) -> object:
        return self._call("POST", url, self.posts, **kwargs)


class _Clock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _config(
    symbol: str = "BTCUSDT", leverage: int = 3, margin_type: str = "CROSSED"
) -> dict[str, object]:
    return {"symbol": symbol, "leverage": leverage, "marginType": margin_type}


def _client(
    session: _Session, *, clock: _Clock | None = None, max_retries: int = 0
) -> FuturesRiskClient:
    clock = clock or _Clock()
    return FuturesRiskClient(
        "public-key",
        "private-secret",
        "https://example.invalid",
        session=session,  # type: ignore[arg-type]
        max_retries=max_retries,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )


def _ok(payload: object) -> _Response:
    return _Response(200, payload)


class _ReservationSDK:
    def __init__(self, authorizations=None, events=None) -> None:
        self.authorizations = deque(authorizations or [])
        self.events = events if events is not None else []

    def validate_symbol_risk_configuration_mutation(self, **kwargs):
        self.events.append(("validate", kwargs))
        if self.authorizations:
            return self.authorizations.popleft()
        return {
            "authorized": True,
            "lease_id": kwargs["lease_id"],
            "fencing_generation": kwargs["lease_generation"],
            "state": "MUTATING",
            "last_validated_step": kwargs["step_index"],
            "replayed": False,
            "mutation_kind": kwargs["mutation_plan"]["steps"][
                kwargs["step_index"] - 1
            ]["kind"],
        }


def _lease():
    return {
        "reservation_id": "00000000-0000-0000-0000-000000000010",
        "lease_id": "00000000-0000-0000-0000-000000000012",
        "fencing_generation": 7,
        "state": "HELD",
        "replayed": False,
    }


# ── authoritative Binance symbol configuration ─────────────────────────────


def test_get_symbol_configs_reads_one_symbol_and_normalizes_cross() -> None:
    session = _Session(gets=[_ok([_config(margin_type="CROSS")])])

    observed = _client(session).get_symbol_configs("btcusdt")

    assert observed == [SymbolRiskConfig("BTCUSDT", 3, "CROSSED")]
    method, url, kwargs = session.calls[0]
    assert method == "GET"
    assert url.endswith("/fapi/v1/symbolConfig")
    query = parse_qs(str(kwargs["params"]))
    assert query["symbol"] == ["BTCUSDT"]
    assert "signature" in query
    assert kwargs["timeout"] == 10.0


def test_get_symbol_configs_falls_back_to_signed_batch_when_demo_filter_is_empty() -> None:
    session = _Session(
        gets=[
            _ok([]),
            _ok(
                [
                    _config("BTCUSDT", 2, "ISOLATED"),
                    _config("PORT3USDT", 0, "CROSSED"),
                ]
            ),
        ]
    )

    observed = _client(session).get_symbol_configs("PORT3USDT")

    assert observed == [SymbolRiskConfig("PORT3USDT", 0, "CROSSED")]
    assert [call[1].rsplit("/", 1)[-1] for call in session.calls] == [
        "symbolConfig",
        "symbolConfig",
    ]
    first_query = parse_qs(str(session.calls[0][2]["params"]))
    fallback_query = parse_qs(str(session.calls[1][2]["params"]))
    assert first_query["symbol"] == ["PORT3USDT"]
    assert "symbol" not in fallback_query


def test_get_symbol_configs_fallback_still_rejects_missing_signed_symbol() -> None:
    session = _Session(
        gets=[
            _ok([]),
            _ok([_config("BTCUSDT", 2, "ISOLATED")]),
        ]
    )

    with pytest.raises(
        futures_risk.FuturesRiskServerError,
        match="missing requested symbol.*PORT3USDT",
    ):
        _client(session).get_symbol_configs("PORT3USDT")


def test_get_symbol_configs_reads_and_validates_batch() -> None:
    session = _Session(
        gets=[
            _ok(
                [
                    _config("BTCUSDT", 2, "ISOLATED"),
                    _config("ETHUSDT", 5, "CROSSED"),
                ]
            )
        ]
    )

    assert _client(session).get_symbol_configs() == [
        SymbolRiskConfig("BTCUSDT", 2, "ISOLATED"),
        SymbolRiskConfig("ETHUSDT", 5, "CROSSED"),
    ]


def test_get_symbol_configs_accepts_binance_unconfigured_leverage_zero() -> None:
    session = _Session(gets=[_ok([_config(leverage=0, margin_type="ISOLATED")])])

    observed = _client(session).get_symbol_configs("BTCUSDT")

    assert observed == [SymbolRiskConfig("BTCUSDT", 0, "ISOLATED")]


def test_ensure_configures_binance_unconfigured_leverage_zero() -> None:
    session = _Session(
        gets=[
            _ok([_config(leverage=0, margin_type="ISOLATED")]),
            _ok([_config(leverage=2, margin_type="ISOLATED")]),
        ],
        posts=[_ok({"leverage": 2})],
    )

    result = _client(session).ensure_symbol_config("BTCUSDT", 2, "ISOLATED")

    assert result == LeverageApplyResult(
        symbol="BTCUSDT",
        requested_leverage=2,
        requested_margin_type="ISOLATED",
        observed=SymbolRiskConfig("BTCUSDT", 2, "ISOLATED"),
        confirmed=True,
        changed=True,
        error=None,
    )
    assert [call[1].rsplit("/", 1)[-1] for call in session.calls] == [
        "symbolConfig",
        "leverage",
        "symbolConfig",
    ]


def test_matching_readback_causes_zero_posts() -> None:
    session = _Session(gets=[_ok([_config()])])

    result = _client(session).ensure_symbol_config("BTCUSDT", 3, "CROSS")

    assert result == LeverageApplyResult(
        symbol="BTCUSDT",
        requested_leverage=3,
        requested_margin_type="CROSSED",
        observed=SymbolRiskConfig("BTCUSDT", 3, "CROSSED"),
        confirmed=True,
        changed=False,
        error=None,
    )
    assert [call for call in session.calls if call[0] == "POST"] == []
    assert get_type_hints(LeverageApplyResult)["changed"] is bool


def test_matching_isolated_margin_skips_redundant_margin_post() -> None:
    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=2, margin_type="ISOLATED")]),
        ],
        posts=[_ok({"leverage": 2})],
    )

    result = _client(session).ensure_symbol_config("BTCUSDT", 2, "ISOLATED")

    assert result.confirmed is True
    assert result.changed is True
    assert result.observed == SymbolRiskConfig("BTCUSDT", 2, "ISOLATED")
    assert [call[1].rsplit("/", 1)[-1] for call in session.calls] == [
        "symbolConfig",
        "leverage",
        "symbolConfig",
    ]


def test_external_drift_bypasses_old_idempotency_cache_and_is_corrected() -> None:
    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=3, margin_type="CROSSED")]),
        ],
        posts=[_ok({"code": 200}), _ok({"leverage": 3})],
    )
    client = _client(session)
    client._applied.add(("BTCUSDT", 3, "CROSSED"))

    result = client.ensure_symbol_config("BTCUSDT", 3, "CROSSED")

    assert result.confirmed is True
    assert result.changed is True
    assert result.observed == SymbolRiskConfig("BTCUSDT", 3, "CROSSED")
    assert [call[1].rsplit("/", 1)[-1] for call in session.calls] == [
        "symbolConfig",
        "marginType",
        "leverage",
        "symbolConfig",
    ]
    assert client._applied == {("BTCUSDT", 3, "CROSSED")}


def test_margin_no_change_4046_is_success_then_leverage_is_confirmed() -> None:
    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=3, margin_type="CROSSED")]),
        ],
        posts=[_Response(400, {"code": -4046, "msg": "No need"}), _ok({"leverage": 3})],
    )

    result = _client(session).ensure_symbol_config("BTCUSDT", 3, "CROSSED")

    assert result.confirmed is True
    assert result.changed is True
    assert result.error is None


def test_margin_success_and_leverage_failure_returns_partial_result() -> None:
    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=1, margin_type="CROSSED")]),
        ],
        posts=[_ok({}), _Response(400, {"code": -4003, "msg": "rejected"})],
    )

    result = _client(session).ensure_symbol_config("BTCUSDT", 3, "CROSSED")

    assert result.confirmed is False
    assert result.changed is True
    assert result.observed == SymbolRiskConfig("BTCUSDT", 1, "CROSSED")
    assert "leverage" in (result.error or "").lower()


def test_timed_out_post_recovers_authoritative_partial_state() -> None:
    clock = _Clock()
    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=1, margin_type="CROSSED")]),
        ],
        posts=[requests.Timeout("outcome unknown")],
    )

    result = _client(session, clock=clock).ensure_symbol_config(
        "BTCUSDT",
        3,
        "CROSSED",
        deadline_monotonic=clock.now + 2.0,
    )

    assert result.confirmed is False
    assert result.observed == SymbolRiskConfig("BTCUSDT", 1, "CROSSED")
    assert result.changed is True
    assert sum(call[0] == "GET" for call in session.calls) == 2


def test_timed_out_post_without_read_budget_reports_unknown_state() -> None:
    clock = _Clock()

    def late_post(**kwargs: object) -> object:
        clock.now += 1.0
        return _ok({})

    session = _Session(
        gets=[_ok([_config(leverage=1, margin_type="ISOLATED")])],
        posts=[late_post],
    )

    result = _client(session, clock=clock).ensure_symbol_config(
        "BTCUSDT",
        3,
        "CROSSED",
        deadline_monotonic=clock.now + 0.5,
    )

    assert result.confirmed is False
    assert result.observed is None
    assert result.changed is False
    assert isinstance(result.changed, bool)
    assert "timeout" in (result.error or "").lower()
    assert "state unknown" in (result.error or "").lower()


@pytest.mark.parametrize(
    ("cancel_at", "expected_gets", "expected_observed"),
    [
        (4, 1, None),
        (5, 2, SymbolRiskConfig("BTCUSDT", 1, "ISOLATED")),
    ],
)
def test_partial_failure_recovery_checks_cancellation_around_final_read(
    cancel_at: int,
    expected_gets: int,
    expected_observed: SymbolRiskConfig | None,
) -> None:
    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
        ],
        posts=[_Response(400, {"code": -4003, "msg": "rejected"})],
    )
    checks = 0

    def should_continue() -> bool:
        nonlocal checks
        checks += 1
        return checks != cancel_at

    result = _client(session).ensure_symbol_config(
        "BTCUSDT",
        3,
        "CROSSED",
        should_continue=should_continue,
    )

    assert result.confirmed is False
    assert result.observed == expected_observed
    assert "cancel" in (result.error or "").lower()
    assert sum(call[0] == "GET" for call in session.calls) == expected_gets


def test_final_readback_disagreement_is_unconfirmed() -> None:
    session = _Session(
        gets=[_ok([_config(leverage=1)]), _ok([_config(leverage=2)])],
        posts=[_ok({}), _ok({})],
    )

    result = _client(session).ensure_symbol_config("BTCUSDT", 3, "CROSSED")

    assert result.confirmed is False
    assert result.changed is True
    assert result.observed == SymbolRiskConfig("BTCUSDT", 2, "CROSSED")
    assert "readback" in (result.error or "").lower()


@pytest.mark.parametrize(
    ("cancel_at", "expected_posts", "expected_gets"),
    [(1, 0, 1), (2, 0, 1), (3, 1, 1), (4, 1, 1), (5, 2, 1), (6, 2, 1), (7, 2, 2)],
)
def test_cancellation_at_every_mutation_boundary_stops_later_work(
    cancel_at: int,
    expected_posts: int,
    expected_gets: int,
) -> None:
    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=3, margin_type="CROSSED")]),
        ],
        posts=[_ok({}), _ok({})],
    )
    checks = 0

    def should_continue() -> bool:
        nonlocal checks
        checks += 1
        return checks != cancel_at

    result = _client(session).ensure_symbol_config(
        "BTCUSDT",
        3,
        "CROSSED",
        should_continue=should_continue,
    )

    assert result.confirmed is False
    assert "cancel" in (result.error or "").lower()
    assert sum(call[0] == "POST" for call in session.calls) == expected_posts
    assert sum(call[0] == "GET" for call in session.calls) == expected_gets


def test_deadline_allocates_positive_phase_timeouts_within_total_budget() -> None:
    clock = _Clock()
    seen: list[object] = []

    def exhaust_budget(**kwargs: object) -> object:
        timeout = kwargs["timeout"]
        assert timeout.total > 0
        assert timeout.connect_timeout > 0
        assert timeout._read > 0
        assert timeout.connect_timeout + timeout._read <= timeout.total
        seen.append(timeout)
        clock.now += timeout.total
        raise requests.Timeout("transport timed out")

    session = _Session(gets=[exhaust_budget])
    result = _client(session, clock=clock, max_retries=3).ensure_symbol_config(
        "BTCUSDT",
        3,
        "CROSSED",
        deadline_monotonic=clock.now + 0.4,
    )

    assert result.confirmed is False
    assert "timeout" in (result.error or "").lower()
    assert len(seen) == 1
    assert seen[0].total <= 0.4
    assert clock.now - 100.0 <= 0.4 + 1e-12


def test_matching_response_arriving_after_deadline_is_never_confirmed() -> None:
    clock = _Clock()

    def late_match(**kwargs: object) -> object:
        clock.now += 0.6
        return _ok([_config()])

    session = _Session(gets=[late_match])

    result = _client(session, clock=clock).ensure_symbol_config(
        "BTCUSDT",
        3,
        "CROSSED",
        deadline_monotonic=clock.now + 0.5,
    )

    assert result.confirmed is False
    assert result.observed is None
    assert result.changed is False
    assert "timeout" in (result.error or "").lower()


def test_symbol_lock_wait_obeys_deadline_and_returns_unconfirmed() -> None:
    session = _Session()
    client = FuturesRiskClient(
        "public-key",
        "private-secret",
        "https://example.invalid",
        session=session,  # type: ignore[arg-type]
        max_retries=0,
        monotonic=time.monotonic,
    )
    held_lock = client._get_symbol_lock("BTCUSDT")
    held_lock.acquire()

    def release_later() -> None:
        time.sleep(0.15)
        held_lock.release()

    releaser = threading.Thread(target=release_later)
    releaser.start()
    started = time.monotonic()
    result = client.ensure_symbol_config(
        "BTCUSDT",
        3,
        "CROSSED",
        deadline_monotonic=started + 0.05,
    )
    elapsed = time.monotonic() - started
    releaser.join(1.0)

    assert result.confirmed is False
    assert result.observed is None
    assert result.changed is False
    assert "lock" in (result.error or "").lower()
    assert "timeout" in (result.error or "").lower()
    assert elapsed <= 0.10
    assert session.calls == []


def test_deadline_suppresses_retry_when_backoff_cannot_fit() -> None:
    clock = _Clock()
    session = _Session(gets=[_Response(500, {}, "temporary")])

    result = _client(session, clock=clock, max_retries=3).ensure_symbol_config(
        "BTCUSDT",
        3,
        "CROSSED",
        deadline_monotonic=clock.now + 0.2,
    )

    assert result.confirmed is False
    assert len(session.calls) == 1
    assert clock.sleeps == []


def test_errors_never_expose_credentials_or_signatures() -> None:
    leaked = "public-key private-secret signature=top-secret-signature"
    session = _Session(
        gets=[_ok([_config(leverage=1)]), _ok([_config(leverage=1)])],
        posts=[_ok({}), _Response(400, {"code": -4003, "msg": leaked}, leaked)],
    )

    result = _client(session).ensure_symbol_config("BTCUSDT", 3, "CROSSED")
    rendered = repr(result)

    assert result.confirmed is False
    for secret in ("public-key", "private-secret", "top-secret-signature"):
        assert secret not in rendered


def test_signature_redaction_removes_plain_and_encoded_sensitive_tails() -> None:
    client = _client(_Session())
    error = "one signature=abcSENSITIVEtail&x=1 two signature%3DxyzOTHERsensitive value"

    rendered = client._safe_error(error)

    assert "SENSITIVE" not in rendered
    assert "OTHERsensitive" not in rendered
    assert "signature=[redacted]" in rendered
    assert "signature%3D[redacted]" in rendered


def test_legacy_post_errors_do_not_expose_response_secrets() -> None:
    leaked = "public-key private-secret signature=top-secret-signature"
    session = _Session(posts=[_Response(400, {"code": -4003, "msg": leaked}, leaked)])

    with pytest.raises(futures_risk.FuturesRiskSymbolError) as raised:
        _client(session).set_symbol_leverage("BTCUSDT", 3, "CROSSED")

    rendered = str(raised.value)
    for secret in ("public-key", "private-secret", "top-secret-signature"):
        assert secret not in rendered


@pytest.mark.parametrize(
    "bad_config",
    [
        {"symbol": "BTCUSDT", "leverage": 3.5, "marginType": "CROSSED"},
        {"symbol": "BTCUSDT", "leverage": Decimal("3.5"), "marginType": "CROSSED"},
        {"symbol": "BTCUSDT", "leverage": float("inf"), "marginType": "CROSSED"},
        {"symbol": "BTCUSDT", "leverage": float("nan"), "marginType": "CROSSED"},
        {"symbol": "BTCUSDT", "leverage": True, "marginType": "CROSSED"},
        {"symbol": "BTCUSDT", "leverage": -1, "marginType": "CROSSED"},
        {"symbol": "BTCUSDT", "leverage": 3, "marginType": "portfolio"},
    ],
)
def test_get_symbol_configs_rejects_malformed_venue_values(
    bad_config: dict[str, object],
) -> None:
    session = _Session(gets=[_ok([bad_config])])

    with pytest.raises(futures_risk.FuturesRiskServerError, match="invalid response"):
        _client(session).get_symbol_configs("BTCUSDT")


@pytest.mark.parametrize("leverage", [float("inf"), float("nan")])
def test_ensure_rejects_non_finite_leverage_as_validation_error(
    leverage: float,
) -> None:
    with pytest.raises(ValueError, match="integer"):
        _client(_Session()).ensure_symbol_config("BTCUSDT", leverage, "CROSSED")


def test_ensure_reports_malformed_venue_leverage_as_unconfirmed() -> None:
    session = _Session(gets=[_ok([_config(leverage=float("inf"))])])

    result = _client(session).ensure_symbol_config("BTCUSDT", 3, "CROSSED")

    assert result.confirmed is False
    assert result.observed is None
    assert result.changed is False
    assert "invalid response" in (result.error or "").lower()


# ── Phase 4 fenced foreground configuration ───────────────────────────────


def _set_reservation_mode(mode: str) -> None:
    from strategies.shared.capital_policy import parse_capital_policy
    from strategies.shared.strategy_capital import configure_strategy_capital_runtime

    configure_strategy_capital_runtime(
        accounting_mode="off",
        reservation_mode=mode,
        runtime_mode="demo",
        policy=parse_capital_policy(
            {
                "pool": "binance_usdtm_futures",
                "allocation_pct": None,
                "compounding": "realized_only",
                "compounding_enabled": False,
                "safety_buffer_pct": "0.00",
                "sizing_basis": "realized_wallet",
                "slicing": {
                    "mode": "equal_max_open_trade_fraction",
                    "fraction": None,
                },
            }
        ),
    )


@pytest.fixture
def _reservation_mode_off():
    _set_reservation_mode("off")
    yield
    _set_reservation_mode("off")


def test_enforce_legacy_ensure_is_signed_read_only(_reservation_mode_off) -> None:
    _set_reservation_mode("enforce")
    session = _Session(gets=[_ok([_config(leverage=1, margin_type="ISOLATED")])])

    result = _client(session).ensure_symbol_config("BTCUSDT", 3, "CROSSED")

    assert result.confirmed is False
    assert result.changed is False
    assert "fenced" in (result.error or "")
    assert [call[0] for call in session.calls] == ["GET"]


@pytest.mark.parametrize("mode", ["off", "observe"])
def test_off_and_observe_keep_legacy_mutation_behavior(
    _reservation_mode_off,
    mode,
) -> None:
    _set_reservation_mode(mode)
    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=3, margin_type="CROSSED")]),
        ],
        posts=[_ok({}), _ok({"leverage": 3})],
    )

    result = _client(session).ensure_symbol_config("BTCUSDT", 3, "CROSSED")

    assert result.confirmed is True
    assert [call[0] for call in session.calls] == ["GET", "POST", "POST", "GET"]


def test_fenced_matching_configuration_uses_no_validator_and_no_post(
    _reservation_mode_off,
) -> None:
    _set_reservation_mode("enforce")
    now = datetime.now(timezone.utc)
    session = _Session(gets=[_ok([_config()])])
    sdk = _ReservationSDK()

    proof = _client(session).prove_fenced_symbol_config(
        sdk_client=sdk,
        lease=_lease(),
        owner_instance_id="runner-instance-1",
        instrument_id="BTCUSDT-PERP.BINANCE",
        symbol="BTCUSDT",
        leverage=3,
        margin_type="CROSSED",
        now=now,
    )

    assert sdk.events == []
    assert [call[0] for call in session.calls] == ["GET"]
    assert proof == {
        "lease_id": _lease()["lease_id"],
        "lease_generation": 7,
        "owner_instance_id": "runner-instance-1",
        "instrument_id": "BTCUSDT-PERP.BINANCE",
        "desired_leverage": 3,
        "desired_margin_type": "CROSSED",
        "recovery_required": False,
        "signed_readback_at": now,
    }


def test_fenced_two_step_plan_validates_immediately_before_each_post(
    _reservation_mode_off,
) -> None:
    _set_reservation_mode("enforce")
    now = datetime.now(timezone.utc)
    events = []

    def post(name):
        def apply(**_):
            events.append(("post", name))
            return _ok({})

        return apply

    session = _Session(
        gets=[
            _ok([_config(leverage=1, margin_type="ISOLATED")]),
            _ok([_config(leverage=3, margin_type="CROSSED")]),
        ],
        posts=[post("MARGIN_TYPE"), post("LEVERAGE")],
    )
    sdk = _ReservationSDK(events=events)

    proof = _client(session).prove_fenced_symbol_config(
        sdk_client=sdk,
        lease=_lease(),
        owner_instance_id="runner-instance-1",
        instrument_id="BTCUSDT-PERP.BINANCE",
        symbol="BTCUSDT",
        leverage=3,
        margin_type="CROSSED",
        now=now,
    )

    assert [event[0] for event in events] == ["validate", "post", "validate", "post"]
    plan = events[0][1]["mutation_plan"]
    assert plan == {
        "steps": [
            {"kind": "MARGIN_TYPE", "value": "CROSSED"},
            {"kind": "LEVERAGE", "value": "3.000000000000000000"},
        ]
    }
    assert events[2][1]["mutation_plan"] == plan
    assert events[0][1]["step_index"] == 1
    assert events[2][1]["step_index"] == 2
    assert proof["recovery_required"] is False


def test_fenced_loss_between_steps_issues_no_second_post(
    _reservation_mode_off,
) -> None:
    _set_reservation_mode("enforce")
    events = []
    denied = {
        "authorized": False,
        "lease_id": _lease()["lease_id"],
        "fencing_generation": 7,
        "state": "RECOVERY_REQUIRED",
        "replayed": False,
        "block_reason": "lease expired",
    }
    sdk = _ReservationSDK(
        authorizations=[
            {
                "authorized": True,
                "lease_id": _lease()["lease_id"],
                "fencing_generation": 7,
                "state": "MUTATING",
                "last_validated_step": 1,
                "replayed": False,
                "mutation_kind": "MARGIN_TYPE",
            },
            denied,
        ],
        events=events,
    )

    def first_post(**_):
        events.append(("post", "MARGIN_TYPE"))
        return _ok({})

    session = _Session(
        gets=[_ok([_config(leverage=1, margin_type="ISOLATED")])],
        posts=[first_post],
    )
    with pytest.raises(futures_risk.FuturesRiskSymbolError, match="lease expired"):
        _client(session).prove_fenced_symbol_config(
            sdk_client=sdk,
            lease=_lease(),
            owner_instance_id="runner-instance-1",
            instrument_id="BTCUSDT-PERP.BINANCE",
            symbol="BTCUSDT",
            leverage=3,
            margin_type="CROSSED",
        )
    assert [event[0] for event in events] == ["validate", "post", "validate"]
    assert sum(call[0] == "POST" for call in session.calls) == 1


class _ConcurrentVenueSession:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.leverage = 1
        self.margin_type = "ISOLATED"
        self.calls: list[str] = []
        self.first_margin_entered = threading.Event()
        self.release_first_margin = threading.Event()
        self.second_get_entered = threading.Event()
        self._blocked_margin = False
        self._get_count = 0

    def get(self, url: str, **kwargs: object) -> _Response:
        with self._lock:
            self.calls.append("GET")
            self._get_count += 1
            if self._get_count == 2:
                self.second_get_entered.set()
            payload = [_config(leverage=self.leverage, margin_type=self.margin_type)]
        return _ok(payload)

    def post(self, url: str, **kwargs: object) -> _Response:
        body = parse_qs(str(kwargs["data"]))
        is_margin = url.endswith("/marginType")
        with self._lock:
            self.calls.append("MARGIN" if is_margin else "LEVERAGE")
            should_block = is_margin and not self._blocked_margin
            if should_block:
                self._blocked_margin = True
        if should_block:
            self.first_margin_entered.set()
            assert self.release_first_margin.wait(2.0)
        with self._lock:
            if is_margin:
                self.margin_type = body["marginType"][0]
            else:
                self.leverage = int(body["leverage"][0])
        return _ok({})


def test_conflicting_same_symbol_cycles_are_serial() -> None:
    session = _ConcurrentVenueSession()
    client = FuturesRiskClient(
        "public-key",
        "private-secret",
        "https://example.invalid",
        session=session,
        max_retries=0,  # type: ignore[arg-type]
    )
    results: dict[int, LeverageApplyResult] = {}

    first = threading.Thread(
        target=lambda: results.setdefault(
            3, client.ensure_symbol_config("BTCUSDT", 3, "CROSSED")
        )
    )
    second = threading.Thread(
        target=lambda: results.setdefault(
            5, client.ensure_symbol_config("BTCUSDT", 5, "CROSSED")
        )
    )
    first.start()
    assert session.first_margin_entered.wait(2.0)
    second.start()

    assert session.second_get_entered.wait(0.1) is False
    assert results == {}
    session.release_first_margin.set()
    first.join(2.0)
    second.join(2.0)

    assert not first.is_alive() and not second.is_alive()
    assert results[3].confirmed is True
    assert results[5].confirmed is True
    assert results[3].observed == SymbolRiskConfig("BTCUSDT", 3, "CROSSED")
    assert results[5].observed == SymbolRiskConfig("BTCUSDT", 5, "CROSSED")
    assert session.calls == [
        "GET",
        "MARGIN",
        "LEVERAGE",
        "GET",
        "GET",
        "LEVERAGE",
        "GET",
    ]
    assert client._applied == set()


def test_legacy_cache_retains_historical_tuple_for_three_five_three() -> None:
    session = _Session(posts=[_ok({}), _ok({}), _ok({}), _ok({})])
    client = _client(session)

    client.set_symbol_leverage("BTCUSDT", 3, "CROSSED")
    client.set_symbol_leverage("BTCUSDT", 5, "CROSSED")
    client.set_symbol_leverage("BTCUSDT", 3, "CROSSED")

    assert len(session.calls) == 4
    assert client._applied == {
        ("BTCUSDT", 3, "CROSSED"),
        ("BTCUSDT", 5, "CROSSED"),
    }


def test_legacy_cache_keys_remain_case_sensitive() -> None:
    session = _Session(posts=[_ok({}), _ok({}), _ok({}), _ok({})])
    client = _client(session)

    client.set_symbol_leverage("btcusdt", 3, "CROSSED")
    client.set_symbol_leverage("BTCUSDT", 3, "CROSSED")

    assert len(session.calls) == 4
    assert client._applied == {
        ("btcusdt", 3, "CROSSED"),
        ("BTCUSDT", 3, "CROSSED"),
    }


def test_singleton_read_and_ensure_apis_delegate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _Session(
        gets=[_ok([_config()]), _ok([_config()])],
    )
    client = _client(session)
    monkeypatch.setattr(futures_risk, "_client", client)

    assert futures_risk.get_futures_risk_client() is client
    assert futures_risk.get_symbol_configs("BTCUSDT") == [
        SymbolRiskConfig("BTCUSDT", 3, "CROSSED")
    ]
    assert futures_risk.ensure_symbol_config("BTCUSDT", 3, "CROSSED").confirmed


# ── happy path ──────────────────────────────────────────────────────────────


def test_plenty_of_headroom_allows_entry() -> None:
    assert (
        margin_ratio_ok(
            new_notional=1_000.0,
            equity=10_000.0,
            free_margin=10_000.0,
            leverage=10.0,
            buffer=0.30,
        )
        is True
    )


def test_exactly_at_buffer_threshold_allows() -> None:
    # required_margin = 1000/10 = 100. free_after = 10000-100 = 9900.
    # min_free = 0.99 * 10000 = 9900. equal → allowed.
    assert (
        margin_ratio_ok(
            new_notional=1_000.0,
            equity=10_000.0,
            free_margin=10_000.0,
            leverage=10.0,
            buffer=0.99,
        )
        is True
    )


def test_one_dollar_below_buffer_blocks() -> None:
    # required_margin = 101/10 = 10.1. free_after = 10000-10.1 = 9989.9.
    # min_free = 0.999 * 10000 = 9990. 9989.9 < 9990 → blocked.
    assert (
        margin_ratio_ok(
            new_notional=101.0,
            equity=10_000.0,
            free_margin=10_000.0,
            leverage=10.0,
            buffer=0.999,
        )
        is False
    )


# ── buffer semantics ────────────────────────────────────────────────────────


def test_zero_buffer_allows_up_to_free_margin() -> None:
    # required = 1000/1 = 1000. free_after = 1000-1000 = 0. min_free = 0.
    # 0 >= 0 → allowed.
    assert (
        margin_ratio_ok(
            new_notional=1_000.0,
            equity=5_000.0,
            free_margin=1_000.0,
            leverage=1.0,
            buffer=0.0,
        )
        is True
    )


def test_negative_buffer_treated_as_zero() -> None:
    assert (
        margin_ratio_ok(
            new_notional=1_000.0,
            equity=5_000.0,
            free_margin=1_000.0,
            leverage=1.0,
            buffer=-0.5,
        )
        is True
    )


def test_buffer_one_or_greater_always_blocks() -> None:
    # Can't reserve 100% of equity AND pay for a trade.
    for b in (1.0, 1.5, 100.0):
        assert (
            margin_ratio_ok(
                new_notional=1.0,
                equity=10_000.0,
                free_margin=10_000.0,
                leverage=10.0,
                buffer=b,
            )
            is False
        )


# ── new_notional edge cases ─────────────────────────────────────────────────


def test_zero_notional_always_allows() -> None:
    assert (
        margin_ratio_ok(
            new_notional=0.0,
            equity=10_000.0,
            free_margin=0.0,
            leverage=10.0,
            buffer=0.50,
        )
        is True
    )


def test_negative_notional_allows() -> None:
    """Shouldn't happen but defensive — no margin reserved on a 'free' trade."""
    assert (
        margin_ratio_ok(
            new_notional=-100.0,
            equity=10_000.0,
            free_margin=10_000.0,
            leverage=10.0,
            buffer=0.50,
        )
        is True
    )


# ── account-state edge cases ────────────────────────────────────────────────


def test_zero_equity_blocks() -> None:
    assert (
        margin_ratio_ok(
            new_notional=1_000.0,
            equity=0.0,
            free_margin=10_000.0,
            leverage=10.0,
            buffer=0.30,
        )
        is False
    )


def test_negative_equity_blocks() -> None:
    assert (
        margin_ratio_ok(
            new_notional=1_000.0,
            equity=-1.0,
            free_margin=10_000.0,
            leverage=10.0,
            buffer=0.30,
        )
        is False
    )


def test_zero_leverage_blocks() -> None:
    assert (
        margin_ratio_ok(
            new_notional=1_000.0,
            equity=10_000.0,
            free_margin=10_000.0,
            leverage=0.0,
            buffer=0.30,
        )
        is False
    )


def test_negative_free_margin_blocks() -> None:
    assert (
        margin_ratio_ok(
            new_notional=1_000.0,
            equity=10_000.0,
            free_margin=-1.0,
            leverage=10.0,
            buffer=0.30,
        )
        is False
    )


# ── leverage scaling ────────────────────────────────────────────────────────


def test_higher_leverage_reduces_required_margin() -> None:
    base = dict(new_notional=10_000.0, equity=5_000.0, free_margin=2_000.0, buffer=0.20)
    # leverage=5 → required=2000 → free_after=0 → min_free=1000 → blocked
    assert margin_ratio_ok(**base, leverage=5.0) is False
    # leverage=20 → required=500 → free_after=1500 → min_free=1000 → allowed
    assert margin_ratio_ok(**base, leverage=20.0) is True


# ── kw-only enforcement ─────────────────────────────────────────────────────


def test_positional_args_rejected() -> None:
    """Protect call sites from mis-ordered positional args (money-at-stake)."""
    with pytest.raises(TypeError):
        margin_ratio_ok(1_000.0, 10_000.0, 10_000.0, 10.0, 0.30)  # type: ignore[misc]


# ── realistic canary scenario ───────────────────────────────────────────────


def test_canary_50pct_buffer_typical_entry() -> None:
    # Operator sets buffer=0.50 (aggressive). Account has $10k equity,
    # $7k free (i.e., $3k already in used margin). New $4k notional at
    # 10x leverage needs $400 margin. free_after = 6600. min_free = 5000.
    # 6600 >= 5000 → allowed.
    assert (
        margin_ratio_ok(
            new_notional=4_000.0,
            equity=10_000.0,
            free_margin=7_000.0,
            leverage=10.0,
            buffer=0.50,
        )
        is True
    )


def test_canary_50pct_buffer_overextended_account() -> None:
    # Same account, but the operator has already piled on positions that
    # eat the free margin down to $5300. New $4k entry at 10x needs
    # $400 margin. free_after = 4900 < min_free = 5000. Blocked.
    # (This is exactly the scenario the gate is designed to catch.)
    assert (
        margin_ratio_ok(
            new_notional=4_000.0,
            equity=10_000.0,
            free_margin=5_300.0,
            leverage=10.0,
            buffer=0.50,
        )
        is False
    )
