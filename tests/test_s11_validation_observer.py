"""Canonical, behavior-neutral observation for the source-locked S11 actor.

Task 7 owns the strategy-side injection and queue boundary only.  The real
adapter bindings arrive in Task 8 and the real BacktestEngine/order/fill parity
harness arrives in Task 9; that deferred acceptance boundary is tracked in the
implementation handoff rather than hidden behind a skipped test.
"""

from __future__ import annotations

import ast
import gc
import importlib
import importlib.util
import inspect
import json
import sys
import threading
import types
import weakref
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
OBSERVER_PY = ROOT / "strategies" / "shared" / "validation_observer.py"
S11_PY = ROOT / "strategies" / "S11" / "S11_ns4dca_Binance" / "Newstrategy4dcaCTL_NT.py"

SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64

EXPECTED_ENTRY_STAGES = (
    "global_warmup",
    "position_available",
    "capacity",
    "operator_pause",
    "warmup",
    "g1",
    "g9",
    "indicators_5m",
    "indicators_1h",
    "entry_signals",
    "signal_priority",
    "s13",
    "s14",
    "liquidity",
    "recovery",
    "execution_path",
    "instrument_resolution",
    "sizing",
    "precision",
    "minimum_quantity",
    "minimum_notional",
    "entry_decision",
)

OPEN_STAGES = EXPECTED_ENTRY_STAGES[EXPECTED_ENTRY_STAGES.index("recovery") :]

STAGE_KINDS = {
    "global_warmup": "gate",
    "position_available": "gate",
    "capacity": "gate",
    "operator_pause": "readiness",
    "warmup": "readiness",
    "g1": "gate",
    "g9": "gate",
    "indicators_5m": "indicator",
    "indicators_1h": "indicator",
    "entry_signals": "signal",
    "signal_priority": "signal",
    "s13": "gate",
    "s14": "gate",
    "liquidity": "gate",
    "recovery": "gate",
    "execution_path": "gate",
    "instrument_resolution": "gate",
    "sizing": "sizing",
    "precision": "gate",
    "minimum_quantity": "gate",
    "minimum_notional": "gate",
    "entry_decision": "decision",
}


def _load_observer_module():
    assert OBSERVER_PY.exists(), "shared validation observer has not been implemented"
    return importlib.import_module("strategies.shared.validation_observer")


def _stub_error_classifier() -> None:
    stub = types.ModuleType("strategies._binance_error_classifier")
    stub.notify_rejection = lambda *_args, **_kwargs: None
    sys.modules["strategies._binance_error_classifier"] = stub


def _load_s11_module(name: str):
    _stub_error_classifier()
    spec = importlib.util.spec_from_file_location(name, S11_PY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Recorder:
    def __init__(self, return_value: object = None) -> None:
        self.envelopes: list[object] = []
        self.return_value = return_value

    def observe(self, envelope):
        self.envelopes.append(envelope)
        return self.return_value


class _RaisingRecorder:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    def observe(self, envelope) -> None:
        del envelope
        self.calls += 1
        raise self.error


class _AwaitableResult:
    def __init__(self) -> None:
        self.closed = False

    def __await__(self):
        if False:
            yield None
        return None

    def close(self) -> None:
        self.closed = True


class _SpoofedPass(str):
    def __new__(cls):
        return super().__new__(cls, "EVIL")

    def __hash__(self) -> int:
        return hash("PASS")

    def __eq__(self, other: object) -> bool:
        return other == "PASS"


class _SpoofedKey(str):
    pass


class _ExplodingSeries:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    def __getitem__(self, index: int):
        assert index == -1
        raise self.error


class _Q:
    def __init__(self, value: float) -> None:
        self.value = float(value)

    def as_double(self) -> float:
        return self.value

    def __float__(self) -> float:
        return self.value

    def __le__(self, other) -> bool:
        return self.value <= other


class _Instrument:
    def __init__(
        self,
        *,
        size_increment: float = 1.0,
        size_precision: int = 8,
        min_quantity: float | None = None,
        min_notional: float | None = None,
    ) -> None:
        self.size_increment = _Q(size_increment)
        self.size_precision = size_precision
        self.min_quantity = None if min_quantity is None else _Q(min_quantity)
        self.min_notional = None if min_notional is None else _Q(min_notional)

    def make_qty(self, raw: float) -> _Q:
        scale = 10**self.size_precision
        return _Q(int(raw * scale) / scale)


def _stage_binding(observer_module, component_id: str):
    return observer_module.ValidationStageBinding(
        component_kind=STAGE_KINDS[component_id],
        component_id=component_id,
        component_version="v1",
        implementation_digest=SHA_A,
        configuration_digest=SHA_B,
        output_payload_schema_version=f"fixture-{component_id.replace('_', '-')}-output/v1",
    )


def _binding(observer_module, stages=EXPECTED_ENTRY_STAGES):
    return observer_module.ValidationObservationBinding(
        stages=tuple(_stage_binding(observer_module, item) for item in stages)
    )


def _context(observer_module, source_sequence: int = 0):
    return observer_module.ValidationInputContext(
        input_total_order_key=(
            "1700000000000000000",
            "1",
            "ASSET-QUOTE.VENUE",
            str(source_sequence),
        ),
        causation_id=f"input:{source_sequence}",
        input_digest=SHA_C,
    )


def _session(observer_module, *, stages=EXPECTED_ENTRY_STAGES, observer=None):
    session = observer_module.ValidationObserverSession(
        binding=_binding(observer_module, stages),
        strategy_instance_id="fixture-actor",
    )
    if observer is not None:
        session.replace_observer(observer)
    return session


def _prime(session, observer_module, source_sequence: int = 0) -> None:
    session.set_input_context(_context(observer_module, source_sequence))


def _drain(session) -> tuple[object, ...]:
    envelopes = session.envelopes()
    session.drain()
    session.raise_if_failed()
    return envelopes


def _bool_array(module, *values: bool):
    return module.np.array(values, dtype=bool)


def _five_minute_bar(*, close: float = 1.0):
    bar_type = SimpleNamespace(
        instrument_id=SimpleNamespace(symbol=SimpleNamespace(value="ASSETUSDT"))
    )
    return SimpleNamespace(
        bar_type=bar_type,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=1.0,
        ts_event=1_700_000_000_000_000_000,
    )


def _build_entry_strategy(
    module,
    monkeypatch,
    *,
    paused: bool = False,
    warmup_ready: bool = True,
    g1_enabled: bool = False,
    g1_bull: bool = True,
    g9_enabled: bool = False,
    g9_daily_notional: float = 576.0,
    indicators_available: bool = True,
    signals: dict[str, object] | None = None,
    btc_ema200_bull: bool = True,
    btc_slope_positive: bool = True,
    liquidity_volume: float = 2.0,
    neutral_1h: bool = False,
    stub_open: bool = True,
    recovery_complete: bool = True,
    dry_run: bool = True,
    strategy_class=None,
):
    monkeypatch.setattr(module, "WARMUP_BARS", 1)
    monkeypatch.setattr(module, "LIQUIDITY_LOOKBACK_BARS", 1)
    monkeypatch.setattr(module, "STAKE_AMOUNT", 10.0)
    monkeypatch.setattr(module, "LIQUIDITY_MULTIPLE_CTL", 1.0)
    monkeypatch.setattr(module, "PARAMS", {})
    monkeypatch.setattr(
        module,
        "_SIGNAL_PRIORITY",
        {
            "primary": 4,
            "nfix29": 3,
            "clucha_signal": 2,
            "fallback": 1,
        },
    )

    sym = "ASSET"
    strategy_class = strategy_class or module.Newstrategy4dcaCTL_NTStrategy
    strategy = strategy_class.__new__(strategy_class)
    strategy._cfg = SimpleNamespace(
        g1_enabled=g1_enabled,
        g9_enabled=g9_enabled,
        volume_lookback_days=1,
        min_daily_notional_usdt=g9_daily_notional,
        nui_strategy_id="fixture-actor",
        dry_run=dry_run,
        max_open_trades=15,
    )
    strategy._nui_client = SimpleNamespace(is_paused=True) if paused else None
    strategy._bars_processed = 17
    strategy._close_buffers = {sym: [2.0] if warmup_ready else []}
    strategy._volume_buffers = {sym: [1.0]}
    strategy._ts_ns_buffers = {sym: [1_700_000_000_000_000_000]}
    strategy._1H_WARMUP = 2
    strategy._1h_close_buffers = {sym: [1.0] if neutral_1h else [1.0, 2.0]}
    strategy._btc_g1_bull = g1_bull
    strategy._btc_ema200_bull = btc_ema200_bull
    strategy._btc_ema200_slope_pos = btc_slope_positive
    strategy._equity = 400.0
    strategy._open_positions = {}
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._recovery_complete = recovery_complete
    strategy._instrument_ids = {}
    strategy._orders = []
    strategy._log_trade_entry = lambda *_args, **_kwargs: None

    if g9_enabled:
        close = g9_daily_notional / 576.0
        strategy._close_buffers[sym] = [close] * 288
        strategy._volume_buffers[sym] = [1.0] * 288

    counters = {"indicators_5m": 0, "indicators_1h": 0, "signals": 0, "open": 0}

    def _get_5m_indicators(_sym: str):
        counters["indicators_5m"] += 1
        if not indicators_available:
            return None
        return {
            "close": module.np.array([10.0], dtype=float),
            "volume": module.np.array([liquidity_volume], dtype=float),
            "diagnostic": module.np.array([1.25], dtype=float),
        }

    def _compute_1h(_sym: str, n: int, **kwargs):
        counters["indicators_1h"] += 1
        result = {
            "roc_1h": module.np.full(n, 5.0),
            "sup_level_1h": module.np.full(n, module.np.nan if neutral_1h else 4.0),
        }
        metadata = kwargs.get("_validation_metadata")
        if metadata is not None:
            metadata.update(
                {
                    "mode": "neutral_fallback" if neutral_1h else "computed",
                    "last_values": {
                        "roc_1h": float(5.0).hex(),
                        "sup_level_1h": None if neutral_1h else float(4.0).hex(),
                    },
                }
            )
        return result

    if signals is None:
        signals = {
            "entry": _bool_array(module, True),
            "primary": _bool_array(module, True),
            "nfix29": _bool_array(module, False),
            "clucha_signal": _bool_array(module, False),
            "fallback": _bool_array(module, False),
        }

    def _compute_signals(_ind5m, _ind1h, _params):
        counters["signals"] += 1
        return signals

    def _stub_open_position(_sym: str, price: float, tag: str, **kwargs) -> None:
        counters["open"] += 1
        strategy._orders.append(
            {"price": float(price), "side": "BUY", "symbol": _sym, "tag": tag}
        )
        observation = kwargs.get("observation") or kwargs.get("_validation_observation")
        if observation is not None:
            observation.emit(
                "recovery",
                stage_outcome="PASS",
                output_payload={"complete": True},
                state_after_projection=strategy._validation_state_projection(_sym),
            )
            observation.emit(
                "execution_path",
                stage_outcome="PASS",
                output_payload={"mode": "unit_stub"},
                state_after_projection=strategy._validation_state_projection(_sym),
            )
            observation.emit(
                "instrument_resolution",
                stage_outcome="NOT_APPLICABLE",
                output_payload={"reason": "unit_stub"},
                state_after_projection=strategy._validation_state_projection(_sym),
            )
            observation.emit(
                "sizing",
                stage_outcome="NOT_APPLICABLE",
                output_payload={"reason": "unit_stub"},
                state_after_projection=strategy._validation_state_projection(_sym),
            )
            for component_id in (
                "precision",
                "minimum_quantity",
                "minimum_notional",
            ):
                observation.emit(
                    component_id,
                    stage_outcome="NOT_APPLICABLE",
                    output_payload={"reason": "unit_stub"},
                    state_after_projection=strategy._validation_state_projection(_sym),
                )
            observation.finish(
                decision="ENTRY_APPLIED",
                reason="unit_stub_applied",
                output_payload={"selected_tag": tag},
                state_after_projection=strategy._validation_state_projection(_sym),
            )

    strategy._get_5m_indicators = _get_5m_indicators
    strategy._compute_1h_scalars_expanded = _compute_1h
    if stub_open:
        strategy._open_position = _stub_open_position
    monkeypatch.setattr(module, "compute_entry_signals", _compute_signals)
    return strategy, sym, counters


def _enable(strategy, observer_module, *, recorder=None, source_sequence: int = 0):
    session = _session(observer_module, observer=recorder)
    _prime(session, observer_module, source_sequence)
    strategy.set_validation_observer(session)
    return session


def _stage(envelopes: tuple[object, ...] | list[object], component_id: str):
    return next(item for item in envelopes if item.component_id == component_id)


def _open_evaluation(strategy, observer_module, *, observer=None):
    session = _session(observer_module, stages=OPEN_STAGES, observer=observer)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(
        initial_state_projection=strategy._validation_state_projection("ASSET")
    )
    return session, evaluation


def _live_harness_class(module):
    class _LiveHarness(module.Newstrategy4dcaCTL_NTStrategy):
        @property
        def cache(self):
            return self._fixture_cache

        @property
        def order_factory(self):
            return self._fixture_order_factory

        def register_pending_entry(self, *args, **kwargs) -> None:
            self._registered_entry = (args, kwargs)

        def submit_order(self, order) -> None:
            self.submitted.append(order)

    return _LiveHarness


def _live_open_strategy(module, *, instrument=..., market=None):
    strategy_class = _live_harness_class(module)
    strategy = strategy_class.__new__(strategy_class)
    iid = SimpleNamespace(value="ASSET-QUOTE.VENUE")
    strategy._cfg = SimpleNamespace(dry_run=False, max_open_trades=15)
    strategy._bars_processed = 1
    strategy._equity = 400.0
    strategy._open_positions = {}
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._recovery_complete = True
    strategy._instrument_ids = {"ASSET": iid}
    strategy._log_trade_entry = lambda *_args, **_kwargs: None
    strategy._fixture_cache = SimpleNamespace(
        instrument=lambda _iid: _Instrument() if instrument is ... else instrument
    )
    order = SimpleNamespace(client_order_id=SimpleNamespace(value="COID-1"))
    strategy._fixture_order_factory = SimpleNamespace(
        market=market or (lambda **_kwargs: order)
    )
    strategy.submitted = []
    return strategy


def test_shared_observer_is_provider_and_strategy_neutral() -> None:
    _load_observer_module()
    source = OBSERVER_PY.read_text()

    assert "ntv4" not in source
    assert "Nautilus_Trader_V3" not in source
    for forbidden in ("S11", "Binance", "BTC", "USDT", "5m", "1h"):
        assert forbidden not in source


def test_observation_envelope_matches_task2_canonical_vector() -> None:
    observer_module = _load_observer_module()
    envelope = observer_module.ObservationEnvelope.create(
        schema_version="nt-v4-validation-observation/v1",
        evaluation_id=observer_module.EvaluationId(
            ("1700000000000000000", "1", "SOL-EUR.XEUR", "3"), "actor-1", 3
        ),
        stage_ordinal=2,
        component_kind="signal",
        component_id="fixture_signal",
        component_version="v2",
        implementation_digest=SHA_A,
        configuration_digest=SHA_B,
        input_digest=SHA_C,
        output_payload_schema_version="mean-revert-signal-output/v2",
        output_payload={"active": True, "strength": "0.25"},
        state_before_projection_digest=SHA_A,
        state_after_projection_digest=SHA_B,
        stage_outcome="PASS",
        final_decision=None,
        final_reason=None,
        causation_id="cause:3",
        trace_sequence=4,
    )

    assert envelope.output_payload_sha256 == (
        "ca8ae5c10b2e8e4399f437ddc76be3689692ef104fa4ea0cd3514b5c908ae871"
    )
    assert set(envelope.to_dict()) == {
        "schema_version",
        "evaluation_id",
        "stage_ordinal",
        "component_kind",
        "component_id",
        "component_version",
        "implementation_digest",
        "configuration_digest",
        "input_digest",
        "output_payload_schema_version",
        "output_payload_sha256",
        "output_payload",
        "state_before_projection_digest",
        "state_after_projection_digest",
        "stage_outcome",
        "final_decision",
        "final_reason",
        "causation_id",
        "trace_sequence",
    }
    assert json.loads(envelope.canonical_bytes) == envelope.to_dict()


def test_exact_builtin_types_and_nonfinite_numbers_are_rejected() -> None:
    observer_module = _load_observer_module()
    evaluation_id = observer_module.EvaluationId(("1", "1", "I", "0"), "actor", 0)
    common = {
        "schema_version": "nt-v4-validation-observation/v1",
        "evaluation_id": evaluation_id,
        "stage_ordinal": 0,
        "component_kind": "gate",
        "component_id": "gate",
        "component_version": "v1",
        "implementation_digest": SHA_A,
        "configuration_digest": SHA_B,
        "input_digest": SHA_C,
        "output_payload_schema_version": "fixture-gate/v1",
        "state_before_projection_digest": SHA_A,
        "state_after_projection_digest": SHA_B,
        "final_decision": None,
        "final_reason": None,
        "causation_id": "cause:0",
        "trace_sequence": 0,
    }

    with pytest.raises((TypeError, ValueError)):
        observer_module.ObservationEnvelope.create(
            **common,
            stage_outcome=_SpoofedPass(),
            output_payload={},
        )
    for invalid in (float("nan"), float("inf"), float("-inf"), 1.25):
        with pytest.raises((TypeError, ValueError)):
            observer_module.ObservationEnvelope.create(
                **common,
                stage_outcome="PASS",
                output_payload={"value": invalid},
            )


def test_from_dict_rejects_spoofed_nested_evaluation_id_keys() -> None:
    observer_module = _load_observer_module()
    envelope = observer_module.ObservationEnvelope.create(
        schema_version="nt-v4-validation-observation/v1",
        evaluation_id=observer_module.EvaluationId(("1", "1", "I", "0"), "actor", 0),
        stage_ordinal=0,
        component_kind="decision",
        component_id="entry_decision",
        component_version="v1",
        implementation_digest=SHA_A,
        configuration_digest=SHA_B,
        input_digest=SHA_C,
        output_payload_schema_version="fixture-decision/v1",
        output_payload={},
        state_before_projection_digest=SHA_A,
        state_after_projection_digest=SHA_B,
        stage_outcome="PASS",
        final_decision="BLOCK",
        final_reason="fixture",
        causation_id="cause:0",
        trace_sequence=0,
    )
    raw = envelope.to_dict()
    nested = raw["evaluation_id"]
    assert type(nested) is dict
    strategy_instance_id = nested.pop("strategy_instance_id")
    spoofed = _SpoofedKey("strategy_instance_id")
    nested[spoofed] = strategy_instance_id
    assert set(nested) == {
        "input_total_order_key",
        "strategy_instance_id",
        "evaluation_ordinal",
    }

    with pytest.raises(TypeError, match="evaluation_id keys must be exact strings"):
        observer_module.ObservationEnvelope.from_dict(raw)


def test_retained_canonical_bytes_survive_hostile_envelope_and_payload_mutation() -> (
    None
):
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 1})
    source = {"nested": {"values": [1, 2]}}
    evaluation.finish(
        decision="BLOCK",
        reason="fixture",
        output_payload=source,
        state_after_projection={"state": 2},
    )
    source["nested"]["values"].append(3)
    before = session.canonical_snapshot()
    envelope = session.envelopes()[0]

    try:
        object.__setattr__(envelope, "stage_outcome", "EVIL")
    except (AttributeError, FrozenInstanceError, TypeError):
        pass
    for referent in gc.get_referents(envelope.output_payload):
        if type(referent) is dict:
            referent["hostile"] = True

    assert session.canonical_snapshot() == before
    assert b'"stage_outcome":"PASS"' in before[0]
    assert b'"values":[1,2]' in before[0]
    assert b"hostile" not in before[0]


def test_binding_and_input_context_are_exact_immutable_capabilities() -> None:
    observer_module = _load_observer_module()
    stage = _stage_binding(observer_module, "entry_decision")
    binding = observer_module.ValidationObservationBinding(stages=(stage,))
    context = _context(observer_module)

    with pytest.raises((FrozenInstanceError, AttributeError, TypeError)):
        stage.component_id = "changed"
    with pytest.raises((FrozenInstanceError, AttributeError, TypeError)):
        context.causation_id = "changed"
    with pytest.raises((TypeError, ValueError)):
        observer_module.ValidationObservationBinding(stages=[stage])
    with pytest.raises((TypeError, ValueError)):
        observer_module.ValidationInputContext(
            input_total_order_key=("1", "1", "I"),
            causation_id="cause",
            input_digest=SHA_C,
        )
    for invalid_key in (
        ("01", "1", "I", "0"),
        ("1", "01", "I", "0"),
        ("1", "1", "I", "00"),
        ("-1", "1", "I", "0"),
    ):
        with pytest.raises((TypeError, ValueError)):
            observer_module.ValidationInputContext(
                input_total_order_key=invalid_key,
                causation_id="cause",
                input_digest=SHA_C,
            )
    assert binding.stages == (stage,)
    assert context.input_total_order_key == (
        "1700000000000000000",
        "1",
        "ASSET-QUOTE.VENUE",
        "0",
    )


def test_input_context_scope_reports_consumption_and_discards_skipped_input() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))
    skipped = _context(observer_module, 0)

    with session.scoped_input_context(skipped) as scope:
        assert scope.context == skipped
        assert scope.consumed is False
        assert scope.cancelled is False

    assert scope.consumed is False
    assert scope.cancelled is True

    consumed = _context(observer_module, 1)
    with session.scoped_input_context(consumed) as scope:
        evaluation = session.begin_evaluation(initial_state_projection={"state": 1})
        assert scope.consumed is True
        assert scope.cancelled is False
        evaluation.finish(
            decision="BLOCK",
            reason="fixture",
            state_after_projection={"state": 1},
        )

    assert scope.consumed is True
    assert scope.cancelled is False
    assert session.next_evaluation_ordinal == 1


def test_input_context_discard_requires_the_exact_pending_context() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))
    pending = _context(observer_module, 0)
    wrong = _context(observer_module, 1)
    scope = session.set_input_context(pending)

    with pytest.raises(ValueError, match="does not match"):
        session.discard_input_context(wrong)
    assert scope.consumed is False
    assert scope.cancelled is False

    assert scope.cancel() is None
    assert scope.cancelled is True
    replacement = session.set_input_context(wrong)
    assert replacement.cancel() is None


def test_input_context_installation_is_thread_safe_and_single_owner() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))
    barrier = threading.Barrier(8)
    scopes = []
    errors: list[BaseException] = []

    def _install(source_sequence: int) -> None:
        try:
            barrier.wait()
            scopes.append(
                session.set_input_context(_context(observer_module, source_sequence))
            )
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=_install, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(scopes) == 1
    assert len(errors) == 7
    assert all(
        isinstance(error, RuntimeError) and "already pending" in str(error)
        for error in errors
    )
    assert scopes[0].cancel() is None


@pytest.mark.parametrize(
    ("skip_reason", "blocked_stage", "final_reason"),
    [
        ("warmup", "global_warmup", "global_warmup_incomplete"),
        ("open_position", "position_available", "position_unavailable"),
        ("capacity", "capacity", "capacity_reached"),
    ],
)
def test_primed_s11_on_bar_skip_emits_one_complete_truthful_sequence(
    monkeypatch,
    skip_reason: str,
    blocked_stage: str,
    final_reason: str,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_input_scope_{skip_reason}")
    monkeypatch.setattr(module, "heartbeat", lambda: None)
    monkeypatch.setattr(module, "WARMUP_BARS", 10 if skip_reason == "warmup" else 1)
    strategy = module.Newstrategy4dcaCTL_NTStrategy.__new__(
        module.Newstrategy4dcaCTL_NTStrategy
    )
    sym = "ASSET"
    strategy._1h_bar_types = {}
    strategy._bar_type_to_symbol = lambda _bar_type: sym
    strategy._open_buffers = {sym: []}
    strategy._high_buffers = {sym: []}
    strategy._low_buffers = {sym: []}
    strategy._close_buffers = {sym: []}
    strategy._volume_buffers = {sym: []}
    strategy._ts_ns_buffers = {sym: []}
    strategy._bars_processed = 0 if skip_reason == "warmup" else 1
    strategy._cfg = SimpleNamespace(max_open_trades=3)
    strategy._nui_log = lambda *_args, **_kwargs: None
    gate_calls = {"has_open_position": 0, "open_count": 0, "check_exit": 0}

    def _has_open_position(_sym: str) -> bool:
        gate_calls["has_open_position"] += 1
        return skip_reason == "open_position"

    def _get_open_count() -> int:
        gate_calls["open_count"] += 1
        return 3 if skip_reason == "capacity" else 0

    def _check_exit(*_args, **_kwargs) -> None:
        gate_calls["check_exit"] += 1

    strategy._check_exit = _check_exit
    strategy._check_entry = lambda *_args, **_kwargs: pytest.fail(
        "skip path unexpectedly evaluated entry"
    )
    strategy._has_open_position = _has_open_position
    strategy._get_open_count = _get_open_count

    bar_type = SimpleNamespace(
        instrument_id=SimpleNamespace(symbol=SimpleNamespace(value="ASSETUSDT"))
    )
    bar = SimpleNamespace(
        bar_type=bar_type,
        open=1.0,
        high=1.0,
        low=1.0,
        close=1.0,
        volume=1.0,
        ts_event=1_700_000_000_000_000_000,
    )
    session = _session(observer_module)
    strategy.set_validation_observer(session)

    with session.scoped_input_context(_context(observer_module)) as scope:
        strategy.on_bar(bar)

    assert scope.consumed is True
    assert scope.cancelled is False
    envelopes = session.envelopes()
    assert tuple(item.component_id for item in envelopes) == EXPECTED_ENTRY_STAGES
    assert [item.stage_ordinal for item in envelopes] == list(
        range(len(EXPECTED_ENTRY_STAGES))
    )
    assert _stage(envelopes, blocked_stage).stage_outcome == "BLOCK"
    blocked_ordinal = EXPECTED_ENTRY_STAGES.index(blocked_stage)
    assert all(
        item.stage_outcome == "NOT_APPLICABLE"
        for item in envelopes[blocked_ordinal + 1 : -1]
    )
    assert envelopes[-1].stage_outcome == "BLOCK"
    assert envelopes[-1].final_decision == "BLOCK"
    assert envelopes[-1].final_reason == final_reason
    if skip_reason == "warmup":
        assert gate_calls == {
            "has_open_position": 0,
            "open_count": 0,
            "check_exit": 0,
        }
    elif skip_reason == "open_position":
        assert gate_calls == {
            "has_open_position": 2,
            "open_count": 0,
            "check_exit": 1,
        }
    else:
        assert gate_calls == {
            "has_open_position": 2,
            "open_count": 1,
            "check_exit": 0,
        }
    replacement = session.set_input_context(_context(observer_module, 1))
    assert replacement.cancel() is None


def test_primed_s11_on_bar_passes_pre_entry_gates_into_one_evaluation(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_on_bar_pre_entry_pass")
    monkeypatch.setattr(module, "heartbeat", lambda: None)
    strategy, sym, counters = _build_entry_strategy(module, monkeypatch)
    strategy._1h_bar_types = {}
    strategy._bar_type_to_symbol = lambda _bar_type: sym
    strategy._open_buffers = {sym: []}
    strategy._high_buffers = {sym: []}
    strategy._low_buffers = {sym: []}
    strategy._nui_log = lambda *_args, **_kwargs: None
    gate_calls = {"has_open_position": 0, "open_count": 0, "check_exit": 0}

    def _has_open_position(_sym: str) -> bool:
        gate_calls["has_open_position"] += 1
        return False

    def _get_open_count() -> int:
        gate_calls["open_count"] += 1
        return 0

    def _check_exit(*_args, **_kwargs) -> None:
        gate_calls["check_exit"] += 1

    strategy._has_open_position = _has_open_position
    strategy._get_open_count = _get_open_count
    strategy._check_exit = _check_exit
    session = _enable(strategy, observer_module)

    strategy.on_bar(_five_minute_bar(close=10.0))

    envelopes = session.envelopes()
    assert tuple(item.component_id for item in envelopes) == EXPECTED_ENTRY_STAGES
    assert tuple(
        _stage(envelopes, component_id).stage_outcome
        for component_id in (
            "global_warmup",
            "position_available",
            "capacity",
        )
    ) == ("PASS", "PASS", "PASS")
    assert envelopes[-1].final_decision == "ENTRY_APPLIED"
    assert gate_calls == {
        "has_open_position": 2,
        "open_count": 1,
        "check_exit": 0,
    }
    assert counters == {
        "indicators_5m": 1,
        "indicators_1h": 1,
        "signals": 1,
        "open": 1,
    }


def test_on_bar_enabled_and_disabled_actor_paths_are_identical(monkeypatch) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_on_bar_enabled_disabled_parity")
    monkeypatch.setattr(module, "heartbeat", lambda: None)

    def _run(enabled: bool):
        strategy, sym, counters = _build_entry_strategy(module, monkeypatch)
        strategy._1h_bar_types = {}
        strategy._bar_type_to_symbol = lambda _bar_type: sym
        strategy._open_buffers = {sym: []}
        strategy._high_buffers = {sym: []}
        strategy._low_buffers = {sym: []}
        strategy._nui_log = lambda *_args, **_kwargs: None
        gate_calls = {"has_open_position": 0, "open_count": 0}

        def _has_open_position(_sym: str) -> bool:
            gate_calls["has_open_position"] += 1
            return False

        def _get_open_count() -> int:
            gate_calls["open_count"] += 1
            return 0

        strategy._has_open_position = _has_open_position
        strategy._get_open_count = _get_open_count
        strategy._check_exit = lambda *_args, **_kwargs: None
        session = _enable(strategy, observer_module) if enabled else None

        strategy.on_bar(_five_minute_bar(close=10.0))

        projection = (
            dict(counters),
            dict(gate_calls),
            strategy._bars_processed,
            tuple(strategy._open_buffers[sym]),
            tuple(strategy._high_buffers[sym]),
            tuple(strategy._low_buffers[sym]),
            tuple(strategy._close_buffers[sym]),
            tuple(strategy._volume_buffers[sym]),
            tuple(strategy._ts_ns_buffers[sym]),
            tuple(strategy._orders),
        )
        return projection, session

    disabled_projection, _ = _run(False)
    enabled_projection, session = _run(True)

    assert enabled_projection == disabled_projection
    assert session is not None
    assert tuple(item.component_id for item in session.envelopes()) == (
        EXPECTED_ENTRY_STAGES
    )


@pytest.mark.parametrize("enabled", (False, True))
def test_on_bar_pre_entry_exception_reraises_the_exact_actor_exception(
    monkeypatch,
    enabled: bool,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_on_bar_pre_entry_exception_{enabled}")
    monkeypatch.setattr(module, "heartbeat", lambda: None)
    monkeypatch.setattr(module, "WARMUP_BARS", 1)
    strategy = module.Newstrategy4dcaCTL_NTStrategy.__new__(
        module.Newstrategy4dcaCTL_NTStrategy
    )
    sym = "ASSET"
    strategy._1h_bar_types = {}
    strategy._bar_type_to_symbol = lambda _bar_type: sym
    strategy._open_buffers = {sym: []}
    strategy._high_buffers = {sym: []}
    strategy._low_buffers = {sym: []}
    strategy._close_buffers = {sym: []}
    strategy._volume_buffers = {sym: []}
    strategy._ts_ns_buffers = {sym: []}
    strategy._bars_processed = 1
    strategy._cfg = SimpleNamespace(max_open_trades=3)
    strategy._equity = 400.0
    strategy._open_positions = {}
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._nui_log = lambda *_args, **_kwargs: None
    error = RuntimeError("position gate failed")

    def _raise(_sym: str) -> bool:
        raise error

    strategy._has_open_position = _raise
    strategy._get_open_count = lambda: 0
    strategy._check_exit = lambda *_args, **_kwargs: None
    session = _enable(strategy, observer_module) if enabled else None

    caught = None
    try:
        strategy.on_bar(_five_minute_bar())
    except BaseException as actor_error:
        caught = actor_error

    assert caught is error
    if session is not None:
        envelopes = session.envelopes()
        assert tuple(item.component_id for item in envelopes) == EXPECTED_ENTRY_STAGES
        assert _stage(envelopes, "global_warmup").stage_outcome == "PASS"
        assert _stage(envelopes, "position_available").stage_outcome == "ERROR"
        assert envelopes[-1].stage_outcome == "ERROR"
        assert envelopes[-1].final_decision == "ERROR"
        assert envelopes[-1].final_reason == "on_bar_entry_gate_exception"


def test_enabled_session_fails_closed_before_evaluation_without_input_context() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))

    with pytest.raises(RuntimeError, match="input context"):
        session.begin_evaluation(initial_state_projection={"state": 1})
    assert session.envelopes() == ()
    assert session.next_evaluation_ordinal == 0
    assert session.next_trace_sequence == 0


def test_initial_projection_canonicalization_failure_is_latched_not_returned_to_actor() -> (
    None
):
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))
    _prime(session, observer_module)

    evaluation = session.begin_evaluation(
        initial_state_projection={"invalid": object()}
    )
    actor_state = ["continued"]
    assert (
        evaluation.finish(
            decision="BLOCK",
            reason="fixture",
            state_after_projection={"state": 1},
        )
        is None
    )

    assert actor_state == ["continued"]
    assert session.is_terminal is True
    assert session.active_evaluation_count == 0
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="unsupported canonical JSON type",
    ):
        session.raise_if_failed()


def test_non_none_observer_return_fails_validation_without_actor_return_channel() -> (
    None
):
    observer_module = _load_observer_module()
    recorder = _Recorder(return_value="BLOCK")
    session = _session(observer_module, stages=("entry_decision",), observer=recorder)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 1})

    assert (
        evaluation.finish(
            decision="ENTRY_APPLIED",
            reason="fixture",
            output_payload={"applied": True},
            state_after_projection={"state": 2},
        )
        is None
    )
    assert recorder.envelopes == []
    assert len(session.envelopes()) == 1

    assert session.drain() is None
    assert len(recorder.envelopes) == 1
    with pytest.raises(
        observer_module.ValidationObserverFailure, match="returned a value"
    ):
        session.raise_if_failed()
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()


def test_async_observer_methods_and_awaitable_results_are_rejected(recwarn) -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))

    class _AsyncObserver:
        async def observe(self, envelope) -> None:
            del envelope

    assert inspect.iscoroutinefunction(_AsyncObserver().observe)
    with pytest.raises(TypeError, match="async"):
        session.replace_observer(_AsyncObserver())

    result = _AwaitableResult()
    recorder = _Recorder(return_value=result)
    session.replace_observer(recorder)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 1})
    evaluation.finish(
        decision="BLOCK",
        reason="fixture",
        state_after_projection={"state": 1},
    )

    session.drain()
    assert result.closed is True
    with pytest.raises(observer_module.ValidationObserverFailure, match="awaitable"):
        session.raise_if_failed()

    class _CoroutineReturningObserver:
        async def _result(self) -> None:
            return None

        def observe(self, envelope):
            del envelope
            return self._result()

    coroutine_session = _session(
        observer_module,
        stages=("entry_decision",),
        observer=_CoroutineReturningObserver(),
    )
    _prime(coroutine_session, observer_module)
    evaluation = coroutine_session.begin_evaluation(
        initial_state_projection={"state": 1}
    )
    evaluation.finish(
        decision="BLOCK",
        reason="fixture",
        state_after_projection={"state": 1},
    )
    coroutine_session.drain()
    gc.collect()

    with pytest.raises(observer_module.ValidationObserverFailure, match="awaitable"):
        coroutine_session.raise_if_failed()
    assert not [
        warning for warning in recwarn if issubclass(warning.category, RuntimeWarning)
    ]


def test_error_finish_marks_first_unemitted_stage_fatal_then_completes_sequence() -> (
    None
):
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=OPEN_STAGES)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 1})
    for component_id in ("recovery", "execution_path"):
        evaluation.emit(
            component_id,
            stage_outcome="PASS",
            output_payload={"complete": True},
            state_after_projection={"state": 1},
        )

    evaluation.finish(
        decision="ERROR",
        reason="fixture_error",
        state_after_projection={"state": 1},
    )

    envelopes = session.envelopes()
    assert tuple(item.component_id for item in envelopes) == OPEN_STAGES
    assert _stage(envelopes, "instrument_resolution").stage_outcome == "ERROR"
    assert _stage(envelopes, "sizing").stage_outcome == "NOT_APPLICABLE"
    assert envelopes[-1].stage_outcome == "ERROR"
    assert envelopes[-1].final_decision == "ERROR"


def test_actor_record_canonicalization_failure_is_non_returning_and_latched() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("warmup", "entry_decision"))
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    actor_state = []

    assert (
        evaluation.emit(
            "warmup",
            stage_outcome="PASS",
            output_payload={"invalid": object()},
            state_after_projection={"state": 0},
        )
        is None
    )
    actor_state.append("continued")
    assert (
        evaluation.finish(
            decision="BLOCK",
            reason="fixture",
            state_after_projection={"state": 1},
        )
        is None
    )

    assert actor_state == ["continued"]
    assert session.is_terminal is True
    assert session.active_evaluation_count == 0
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="unsupported canonical JSON type",
    ):
        session.raise_if_failed()


def test_sink_failure_is_latched_and_raised_only_after_actor_settlement(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_sink_failure")
    strategy, sym, counters = _build_entry_strategy(module, monkeypatch)
    error = RuntimeError("sink failed")
    sink = _RaisingRecorder(error)
    session = _enable(strategy, observer_module, recorder=sink)

    strategy._check_entry(sym)

    assert counters == {
        "indicators_5m": 1,
        "indicators_1h": 1,
        "signals": 1,
        "open": 1,
    }
    assert sink.calls == 0
    assert session.envelopes()[-1].final_decision == "ENTRY_APPLIED"
    assert session.drain() is None
    assert sink.calls == 1
    with pytest.raises(
        observer_module.ValidationObserverFailure, match="sink failed"
    ) as caught:
        session.raise_if_failed()
    assert caught.value.failure_type == "RuntimeError"
    assert error.__traceback__ is None
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()


def test_successful_streaming_drain_releases_all_session_records() -> None:
    observer_module = _load_observer_module()
    recorder = _Recorder()
    session = _session(observer_module, stages=("entry_decision",), observer=recorder)

    for ordinal in range(2_000):
        _prime(session, observer_module, ordinal)
        evaluation = session.begin_evaluation(
            initial_state_projection={"state": ordinal}
        )
        evaluation.finish(
            decision="BLOCK",
            reason="fixture",
            state_after_projection={"state": ordinal},
        )
        session.drain()
        session.raise_if_failed()
        assert session.envelopes() == ()
        assert session.canonical_snapshot() == ()

    assert len(recorder.envelopes) == 2_000
    assert session.next_evaluation_ordinal == 2_000
    assert session.next_trace_sequence == 2_000


def test_sink_failure_is_terminal_bounded_and_repeated_raise_does_not_retain_traceback() -> (
    None
):
    observer_module = _load_observer_module()
    original = RuntimeError("terminal sink failure")
    session = _session(
        observer_module,
        stages=("entry_decision",),
        observer=_RaisingRecorder(original),
    )
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK", reason="fixture", state_after_projection={"state": 0}
    )
    session.drain()

    assert session.is_terminal is True
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    for _ in range(1_000):
        with pytest.raises(observer_module.ValidationObserverFailure):
            session.raise_if_failed()
    assert original.__traceback__ is None

    next_evaluation = session.next_evaluation_ordinal
    next_trace = session.next_trace_sequence
    with pytest.raises(RuntimeError, match="terminal"):
        session.set_input_context(_context(observer_module, 1))
    with pytest.raises(RuntimeError, match="terminal"):
        session.begin_evaluation(initial_state_projection={"state": 1})
    assert session.next_evaluation_ordinal == next_evaluation
    assert session.next_trace_sequence == next_trace
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()


def test_abandoned_evaluation_is_detected_and_cannot_head_of_line_retain_batches() -> (
    None
):
    observer_module = _load_observer_module()
    recorder = _Recorder()
    session = _session(observer_module, stages=("entry_decision",), observer=recorder)
    _prime(session, observer_module, 0)
    abandoned = session.begin_evaluation(initial_state_projection={"state": 0})
    _prime(session, observer_module, 1)
    complete = session.begin_evaluation(initial_state_projection={"state": 1})
    complete.finish(
        decision="BLOCK", reason="fixture", state_after_projection={"state": 1}
    )

    assert session.envelopes() == ()
    assert session.active_evaluation_count == 1
    assert session.is_quiescent is False
    with pytest.raises(RuntimeError, match="unfinished evaluation"):
        session.assert_quiescent()
    session.close()

    assert session.is_terminal is True
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure, match="unfinished evaluation"
    ):
        session.raise_if_failed()
    assert abandoned.abort("late runner cancellation") is None
    assert recorder.envelopes == []


def test_explicit_evaluation_abort_is_terminal_and_releases_pending_batches() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})

    assert evaluation.abort("runner cancelled input") is None

    assert session.is_terminal is True
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure, match="runner cancelled input"
    ):
        session.raise_if_failed()


def test_clean_close_requires_quiescence_and_rejects_new_contexts() -> None:
    observer_module = _load_observer_module()
    recorder = _Recorder()
    session = _session(observer_module, stages=("entry_decision",), observer=recorder)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK", reason="fixture", state_after_projection={"state": 0}
    )
    session.drain()
    session.raise_if_failed()

    assert session.close() is None
    assert session.is_closed is True
    assert session.is_terminal is True
    with pytest.raises(RuntimeError, match="closed"):
        session.set_input_context(_context(observer_module, 1))


def test_reentrant_sink_replacement_applies_to_next_drain_without_resetting_ids() -> (
    None
):
    observer_module = _load_observer_module()
    replacement = _Recorder()
    session = _session(observer_module, stages=("entry_decision",))

    class _ReplacingRecorder(_Recorder):
        def observe(self, envelope):
            super().observe(envelope)
            session.replace_observer(replacement)

    original = _ReplacingRecorder()
    session.replace_observer(original)
    for ordinal in range(2):
        _prime(session, observer_module, ordinal)
        evaluation = session.begin_evaluation(
            initial_state_projection={"state": ordinal}
        )
        evaluation.finish(
            decision="BLOCK",
            reason="fixture",
            state_after_projection={"state": ordinal},
        )

    session.drain()
    session.raise_if_failed()
    assert [item.trace_sequence for item in original.envelopes] == [0, 1]
    assert replacement.envelopes == []

    _prime(session, observer_module, 2)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 2})
    evaluation.finish(
        decision="BLOCK", reason="fixture", state_after_projection={"state": 2}
    )
    session.drain()
    session.raise_if_failed()
    assert [item.trace_sequence for item in replacement.envelopes] == [2]
    assert session.next_evaluation_ordinal == 3
    assert session.next_trace_sequence == 3


def test_sink_callback_cannot_create_a_synthetic_evaluation() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))

    class _SyntheticProducer(_Recorder):
        def __init__(self) -> None:
            super().__init__()
            self.synthetic_evaluation = None
            self.rejections = []

        def observe(self, envelope):
            super().observe(envelope)
            try:
                session.set_input_context(_context(observer_module, 1))
            except RuntimeError as error:
                self.rejections.append(str(error))
            try:
                self.synthetic_evaluation = session.begin_evaluation(
                    initial_state_projection={"state": "synthetic"}
                )
            except RuntimeError as error:
                self.rejections.append(str(error))
            if self.synthetic_evaluation is not None:
                self.synthetic_evaluation.finish(
                    decision="BLOCK",
                    reason="synthetic_sink_record",
                    state_after_projection={"state": "synthetic"},
                )

    producer = _SyntheticProducer()
    session.replace_observer(producer)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK",
        reason="real_actor_decision",
        state_after_projection={"state": 0},
    )

    assert session.drain() is None

    assert len(producer.envelopes) == 1
    assert producer.envelopes[0].final_reason == "real_actor_decision"
    assert producer.synthetic_evaluation is None
    assert producer.rejections == [
        "cannot set input context while validation drain is active",
        "cannot begin evaluation while validation drain is active",
    ]
    assert session.next_evaluation_ordinal == 1
    assert session.next_trace_sequence == 1
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="cannot set input context while validation drain is active",
    ):
        session.raise_if_failed()


@pytest.mark.parametrize(
    ("operation", "expected_message"),
    (
        ("set", "cannot set input context while validation drain is active"),
        ("scoped", "cannot set input context while validation drain is active"),
        ("begin", "cannot begin evaluation while validation drain is active"),
        (
            "discard",
            "cannot discard input context while validation drain is active",
        ),
        ("cancel", "cannot cancel input context while validation drain is active"),
        ("abort", "cannot abort evaluation while validation drain is active"),
    ),
)
def test_sink_callback_rejects_every_actor_facing_lifecycle_operation(
    operation: str,
    expected_message: str,
) -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))
    original_context = _context(observer_module)
    original_scope = session.set_input_context(original_context)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK",
        reason="real_actor_decision",
        state_after_projection={"state": 0},
    )

    class _LifecycleMutator(_Recorder):
        def __init__(self) -> None:
            super().__init__()
            self.rejection = None

        def observe(self, envelope):
            super().observe(envelope)
            try:
                if operation == "set":
                    session.set_input_context(_context(observer_module, 1))
                elif operation == "scoped":
                    session.scoped_input_context(_context(observer_module, 1))
                elif operation == "begin":
                    session.begin_evaluation(
                        initial_state_projection={"state": "synthetic"}
                    )
                elif operation == "discard":
                    session.discard_input_context(_context(observer_module, 1))
                elif operation == "cancel":
                    original_scope.cancel()
                else:
                    assert operation == "abort"
                    evaluation.abort("sink attempted actor abort")
            except RuntimeError as error:
                self.rejection = str(error)

    mutator = _LifecycleMutator()
    session.replace_observer(mutator)

    assert session.drain() is None

    assert len(mutator.envelopes) == 1
    assert mutator.envelopes[0].final_reason == "real_actor_decision"
    assert mutator.rejection == expected_message
    assert session.next_evaluation_ordinal == 1
    assert session.next_trace_sequence == 1
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match=expected_message,
    ):
        session.raise_if_failed()


def _forge_validation_evaluation(observer_module, session, mode: str):
    context = _context(observer_module, 1)
    evaluation_id = observer_module.EvaluationId(
        input_total_order_key=context.input_total_order_key,
        strategy_instance_id="fixture-actor",
        evaluation_ordinal=1,
    )
    stages = (_stage_binding(observer_module, "entry_decision"),)
    evaluation_type = observer_module.ValidationEvaluation
    if mode == "subclass":

        class _ForgedSubclass(evaluation_type):
            pass

        evaluation_type = _ForgedSubclass
    if mode != "object":
        return evaluation_type(
            session=session,
            evaluation_id=evaluation_id,
            context=context,
            stages=stages,
            initial_state_digest=SHA_A,
            trace_sequence_start=1,
        )

    forged = object.__new__(evaluation_type)
    attributes = {
        "_session": session,
        "_evaluation_id": evaluation_id,
        "_context": context,
        "_stages": stages,
        "_state_digest": SHA_A,
        "_next_stage": 0,
        "_finished": False,
        "_aborted": False,
        "_records": [],
        "_trace_sequence_start": 1,
        "_lock": threading.Lock(),
    }
    for name, value in attributes.items():
        object.__setattr__(forged, name, value)
    try:
        object.__setattr__(forged, "_issuance_token", object())
    except AttributeError:
        pass
    return forged


@pytest.mark.parametrize("mode", ("direct", "object", "subclass"))
def test_sink_callback_cannot_finish_a_forged_evaluation(mode: str) -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))

    class _ForgingSink(_Recorder):
        def observe(self, envelope):
            super().observe(envelope)
            forged = _forge_validation_evaluation(
                observer_module,
                session,
                mode,
            )
            forged.finish(
                decision="BLOCK",
                reason="synthetic_forged_decision",
                state_after_projection={"state": "synthetic"},
            )

    sink = _ForgingSink()
    session.replace_observer(sink)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK",
        reason="real_actor_decision",
        state_after_projection={"state": 0},
    )

    session.drain()

    assert [item.final_reason for item in sink.envelopes] == ["real_actor_decision"]
    assert session.next_evaluation_ordinal == 1
    assert session.next_trace_sequence == 1
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="evaluation was not issued by this session",
    ):
        session.raise_if_failed()


@pytest.mark.parametrize("operation", ("emit", "abort", "finish"))
def test_forged_evaluation_has_no_emit_abort_or_commit_authority(
    operation: str,
) -> None:
    observer_module = _load_observer_module()
    session = _session(
        observer_module,
        stages=("warmup", "entry_decision"),
    )
    forged = _forge_validation_evaluation(observer_module, session, "direct")

    if operation == "emit":
        forged.emit(
            "warmup",
            stage_outcome="PASS",
            output_payload={"ready": True},
            state_after_projection={"state": "synthetic"},
        )
    elif operation == "abort":
        forged.abort("synthetic abort")
    else:
        forged.finish(
            decision="BLOCK",
            reason="synthetic_forged_decision",
            state_after_projection={"state": "synthetic"},
        )

    assert session.next_evaluation_ordinal == 0
    assert session.next_trace_sequence == 0
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="evaluation was not issued by this session",
    ):
        session.raise_if_failed()


def test_commit_attempt_during_drain_is_terminal_before_reservation_checks() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))

    class _DirectCommitSink(_Recorder):
        def observe(self, envelope):
            super().observe(envelope)
            session._commit_evaluation(
                1,
                object(),
                (session._pending_records[0],),
            )

    sink = _DirectCommitSink()
    session.replace_observer(sink)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK",
        reason="real_actor_decision",
        state_after_projection={"state": 0},
    )

    session.drain()

    assert [item.final_reason for item in sink.envelopes] == ["real_actor_decision"]
    assert session.next_evaluation_ordinal == 1
    assert session.next_trace_sequence == 1
    assert session.envelopes() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="cannot commit evaluation while validation drain is active",
    ):
        session.raise_if_failed()


def test_undrained_records_are_not_quiescent() -> None:
    observer_module = _load_observer_module()
    session = _session(
        observer_module,
        stages=("entry_decision",),
        observer=_Recorder(),
    )
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK",
        reason="fixture",
        state_after_projection={"state": 0},
    )

    assert len(session.envelopes()) == 1
    assert session.is_quiescent is False
    with pytest.raises(RuntimeError, match="undrained validation records"):
        session.assert_quiescent()

    session.drain()
    session.raise_if_failed()
    assert session.is_quiescent is True
    assert session.assert_quiescent() is None


def test_reentrant_drain_failure_stops_the_current_delivery_batch() -> None:
    observer_module = _load_observer_module()
    session = _session(
        observer_module,
        stages=("warmup", "liquidity", "entry_decision"),
    )

    class _ReentrantDrainSink(_Recorder):
        def observe(self, envelope):
            super().observe(envelope)
            if len(self.envelopes) == 1:
                session.drain()

    sink = _ReentrantDrainSink()
    session.replace_observer(sink)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.emit(
        "warmup",
        stage_outcome="PASS",
        output_payload={"ready": True},
        state_after_projection={"state": 0},
    )
    evaluation.emit(
        "liquidity",
        stage_outcome="PASS",
        output_payload={"liquid": True},
        state_after_projection={"state": 0},
    )
    evaluation.finish(
        decision="BLOCK",
        reason="fixture",
        state_after_projection={"state": 0},
    )

    session.drain()

    assert [item.stage_ordinal for item in sink.envelopes] == [0]
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="validation drain is not reentrant",
    ):
        session.raise_if_failed()


def test_cross_thread_reentrant_drain_rejects_without_blocking_callback() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))

    class _CrossThreadDrainSink(_Recorder):
        def __init__(self) -> None:
            super().__init__()
            self.worker_completed_during_callback = False
            self.worker: threading.Thread | None = None

        def observe(self, envelope):
            super().observe(envelope)
            completed = threading.Event()

            def drain_from_worker() -> None:
                session.drain()
                completed.set()

            self.worker = threading.Thread(target=drain_from_worker, daemon=True)
            self.worker.start()
            self.worker_completed_during_callback = completed.wait(timeout=0.5)

    sink = _CrossThreadDrainSink()
    session.replace_observer(sink)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK",
        reason="real_actor_decision",
        state_after_projection={"state": 0},
    )

    session.drain()

    assert sink.worker is not None
    sink.worker.join(timeout=0.5)
    assert sink.worker_completed_during_callback is True
    assert sink.worker.is_alive() is False
    assert [item.final_reason for item in sink.envelopes] == ["real_actor_decision"]
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="validation drain is not reentrant",
    ):
        session.raise_if_failed()


def test_hostile_type_name_cannot_deadlock_stage_record_rejection() -> None:
    observer_module = _load_observer_module()
    session = _session(
        observer_module,
        stages=("warmup", "entry_decision"),
    )
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    actor_continued: list[bool] = []
    completed = threading.Event()
    evaluation_holder = {"evaluation": evaluation}

    class _ReenteringNameMeta(type):
        def __getattribute__(cls, name):
            if name == "__name__":
                evaluation_holder["evaluation"].emit(
                    "warmup",
                    stage_outcome="PASS",
                    output_payload={"ready": True},
                    state_after_projection={"state": 0},
                )
            return super().__getattribute__(name)

    class _HostileInt(int, metaclass=_ReenteringNameMeta):
        pass

    def emit_invalid_payload() -> None:
        evaluation.emit(
            "warmup",
            stage_outcome="PASS",
            output_payload={"hostile": _HostileInt(1)},
            state_after_projection={"state": 0},
        )
        actor_continued.append(True)
        completed.set()

    worker = threading.Thread(target=emit_invalid_payload, daemon=True)
    worker.start()

    assert completed.wait(timeout=0.5), "stage rejection deadlocked on type metadata"
    worker.join(timeout=0.5)
    assert worker.is_alive() is False
    assert actor_continued == [True]
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="unsupported canonical JSON type",
    ):
        session.raise_if_failed()


def test_hostile_component_repr_cannot_deadlock_stage_order_rejection() -> None:
    observer_module = _load_observer_module()
    session = _session(
        observer_module,
        stages=("warmup", "entry_decision"),
    )
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    actor_continued: list[bool] = []
    completed = threading.Event()

    class _ReenteringComponent(str):
        def __repr__(self) -> str:
            evaluation.emit(
                "warmup",
                stage_outcome="PASS",
                output_payload={"ready": True},
                state_after_projection={"state": 0},
            )
            return "hostile-component"

    def emit_invalid_component() -> None:
        evaluation.emit(
            _ReenteringComponent("warmup"),
            stage_outcome="PASS",
            output_payload={"ready": True},
            state_after_projection={"state": 0},
        )
        actor_continued.append(True)
        completed.set()

    worker = threading.Thread(target=emit_invalid_component, daemon=True)
    worker.start()

    assert completed.wait(timeout=0.5), "stage rejection deadlocked on repr"
    worker.join(timeout=0.5)
    assert worker.is_alive() is False
    assert actor_continued == [True]
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="stage emitted out of order",
    ):
        session.raise_if_failed()


@pytest.mark.parametrize(
    "dispatch_path",
    ("payload_dict", "payload_list", "projection"),
)
def test_hostile_metaclass_equality_cannot_deadlock_actor_stage_rejection(
    dispatch_path: str,
) -> None:
    observer_module = _load_observer_module()
    session = _session(
        observer_module,
        stages=("warmup", "entry_decision"),
    )
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    actor_continued: list[bool] = []
    completed = threading.Event()
    equality_calls: list[type[object]] = []
    target = list if dispatch_path == "payload_list" else dict

    class _ReenteringEqualityMeta(type):
        def __eq__(cls, other):
            equality_calls.append(other)
            if other is target:
                evaluation.emit(
                    "warmup",
                    stage_outcome="PASS",
                    output_payload={"ready": True},
                    state_after_projection={"state": 0},
                )
            return False

    class _HostileValue(metaclass=_ReenteringEqualityMeta):
        pass

    def emit_invalid_stage() -> None:
        output_payload = (
            {"ready": True}
            if dispatch_path == "projection"
            else {"hostile": _HostileValue()}
        )
        state_after_projection = (
            _HostileValue() if dispatch_path == "projection" else {"state": 0}
        )
        evaluation.emit(
            "warmup",
            stage_outcome="PASS",
            output_payload=output_payload,
            state_after_projection=state_after_projection,
        )
        actor_continued.append(True)
        completed.set()

    worker = threading.Thread(target=emit_invalid_stage, daemon=True)
    worker.start()

    assert completed.wait(timeout=0.5), (
        f"stage rejection deadlocked in {dispatch_path} type dispatch"
    )
    worker.join(timeout=0.5)
    assert worker.is_alive() is False
    assert actor_continued == [True]
    assert equality_calls == []
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    expected_message = (
        "state projection must be an exact object"
        if dispatch_path == "projection"
        else "unsupported canonical JSON type"
    )
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match=expected_message,
    ):
        session.raise_if_failed()


@pytest.mark.parametrize(
    ("dispatch_path", "target"),
    (("thaw_dict", dict), ("thaw_list", list), ("evaluation_key", list)),
)
def test_exact_container_dispatch_never_invokes_hostile_metaclass_equality(
    dispatch_path: str,
    target: type[object],
) -> None:
    observer_module = _load_observer_module()
    completed = threading.Event()
    equality_calls: list[type[object]] = []
    errors: list[BaseException] = []
    guard = threading.Lock()
    operation_holder: dict[str, object] = {}

    class _ReenteringEqualityMeta(type):
        def __eq__(cls, other):
            equality_calls.append(other)
            if other is target:
                operation_holder["run"]()
            return False

    class _HostileContainer(metaclass=_ReenteringEqualityMeta):
        pass

    def operation() -> None:
        if dispatch_path.startswith("thaw_"):
            observer_module._thaw_json(_HostileContainer())
        else:
            observer_module.EvaluationId(
                input_total_order_key=_HostileContainer(),
                strategy_instance_id="actor",
                evaluation_ordinal=0,
            )

    def run_guarded() -> None:
        with guard:
            operation()

    operation_holder["run"] = run_guarded

    def invoke() -> None:
        try:
            run_guarded()
        except BaseException as error:
            errors.append(error)
        finally:
            completed.set()

    worker = threading.Thread(target=invoke, daemon=True)
    worker.start()

    assert completed.wait(timeout=0.5), (
        f"exact container dispatch deadlocked in {dispatch_path}"
    )
    worker.join(timeout=0.5)
    assert worker.is_alive() is False
    assert equality_calls == []
    if dispatch_path == "evaluation_key":
        assert len(errors) == 1
        assert isinstance(errors[0], TypeError)
    else:
        assert errors == []


def test_observer_exact_type_dispatch_never_uses_membership_comparison() -> None:
    tree = ast.parse(OBSERVER_PY.read_text())
    unsafe_lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        if not (
            isinstance(node.left, ast.Call)
            and isinstance(node.left.func, ast.Name)
            and node.left.func.id == "type"
        ):
            continue
        if any(isinstance(operator, (ast.In, ast.NotIn)) for operator in node.ops):
            unsafe_lines.append(node.lineno)

    assert unsafe_lines == []


def test_terminal_failure_releases_the_observer_reference() -> None:
    observer_module = _load_observer_module()
    session = _session(observer_module, stages=("entry_decision",))

    class _LargeFailingSink:
        def __init__(self) -> None:
            self.payload = bytearray(1_000_000)

        def observe(self, envelope) -> None:
            del envelope
            raise RuntimeError("terminal sink failure")

    sink = _LargeFailingSink()
    retained = weakref.ref(sink)
    session.replace_observer(sink)
    _prime(session, observer_module)
    evaluation = session.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK",
        reason="fixture",
        state_after_projection={"state": 0},
    )
    session.drain()

    del sink
    gc.collect()

    assert retained() is None
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="terminal sink failure",
    ):
        session.raise_if_failed()


def test_strategy_prohibits_replacing_or_detaching_an_attached_session(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_whole_session_identity")
    strategy, _sym, _counters = _build_entry_strategy(module, monkeypatch)
    attached = _session(observer_module)
    fresh = _session(observer_module)

    assert strategy.set_validation_observer(attached) is None
    assert strategy.set_validation_observer(attached) is None
    with pytest.raises(RuntimeError, match="cannot replace"):
        strategy.set_validation_observer(fresh)
    with pytest.raises(RuntimeError, match="cannot detach"):
        strategy.set_validation_observer(None)

    assert strategy._validation_observer_session is attached
    assert attached.next_evaluation_ordinal == 0
    assert attached.next_trace_sequence == 0
    assert fresh.next_evaluation_ordinal == 0
    assert fresh.next_trace_sequence == 0


def test_reentrant_whole_session_replacement_fails_sink_not_session_identity(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_reentrant_whole_session_identity")
    strategy, _sym, _counters = _build_entry_strategy(module, monkeypatch)
    attached = _session(observer_module, stages=("entry_decision",))
    fresh = _session(observer_module, stages=("entry_decision",))

    class _ReplacingSession:
        def observe(self, envelope) -> None:
            del envelope
            strategy.set_validation_observer(fresh)

    attached.replace_observer(_ReplacingSession())
    strategy.set_validation_observer(attached)
    _prime(attached, observer_module)
    evaluation = attached.begin_evaluation(initial_state_projection={"state": 0})
    evaluation.finish(
        decision="BLOCK", reason="fixture", state_after_projection={"state": 0}
    )

    attached.drain()

    assert strategy._validation_observer_session is attached
    assert attached.next_evaluation_ordinal == 1
    assert attached.next_trace_sequence == 1
    assert fresh.next_evaluation_ordinal == 0
    assert fresh.next_trace_sequence == 0
    with pytest.raises(
        observer_module.ValidationObserverFailure, match="cannot replace"
    ):
        attached.raise_if_failed()


def test_interleaved_active_evaluations_publish_as_contiguous_ordinal_batches() -> None:
    observer_module = _load_observer_module()
    stages = ("warmup", "liquidity", "entry_decision")
    session = _session(observer_module, stages=stages)

    evaluations = []
    for ordinal in range(2):
        _prime(session, observer_module, ordinal)
        evaluations.append(
            session.begin_evaluation(initial_state_projection={"state": ordinal})
        )

    evaluations[0].emit(
        "warmup",
        stage_outcome="PASS",
        output_payload={"ready": True},
        state_after_projection={"state": 0},
    )
    evaluations[1].emit(
        "warmup",
        stage_outcome="PASS",
        output_payload={"ready": True},
        state_after_projection={"state": 1},
    )
    evaluations[1].emit(
        "liquidity",
        stage_outcome="PASS",
        output_payload={"liquid": True},
        state_after_projection={"state": 1},
    )
    evaluations[1].finish(
        decision="BLOCK",
        reason="fixture",
        state_after_projection={"state": 1},
    )
    evaluations[0].emit(
        "liquidity",
        stage_outcome="PASS",
        output_payload={"liquid": True},
        state_after_projection={"state": 0},
    )
    evaluations[0].finish(
        decision="BLOCK",
        reason="fixture",
        state_after_projection={"state": 0},
    )

    envelopes = session.envelopes()
    assert [
        (item.evaluation_id.evaluation_ordinal, item.stage_ordinal)
        for item in envelopes
    ] == [
        (0, 0),
        (0, 1),
        (0, 2),
        (1, 0),
        (1, 1),
        (1, 2),
    ]
    assert [item.trace_sequence for item in envelopes] == list(range(6))


def test_concurrent_publication_is_contiguous_and_deterministic_by_evaluation() -> None:
    observer_module = _load_observer_module()
    stages = ("warmup", "liquidity", "entry_decision")
    session = _session(observer_module, stages=stages)
    evaluations = []
    for ordinal in range(24):
        _prime(session, observer_module, ordinal)
        evaluations.append(
            session.begin_evaluation(initial_state_projection={"state": ordinal})
        )

    barrier = threading.Barrier(len(evaluations))
    errors: list[BaseException] = []

    def _finish(ordinal: int) -> None:
        try:
            barrier.wait()
            evaluations[ordinal].emit(
                "warmup",
                stage_outcome="PASS",
                output_payload={"ready": True},
                state_after_projection={"state": ordinal},
            )
            barrier.wait()
            evaluations[ordinal].emit(
                "liquidity",
                stage_outcome="PASS",
                output_payload={"liquid": True},
                state_after_projection={"state": ordinal},
            )
            barrier.wait()
            evaluations[ordinal].finish(
                decision="BLOCK",
                reason="fixture",
                state_after_projection={"state": ordinal},
            )
        except BaseException as exc:  # pragma: no cover - assertion reports details
            errors.append(exc)

    threads = [threading.Thread(target=_finish, args=(i,)) for i in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    envelopes = session.envelopes()
    assert len(envelopes) == 24 * len(stages)
    assert [
        (item.evaluation_id.evaluation_ordinal, item.stage_ordinal)
        for item in envelopes
    ] == [
        (evaluation_ordinal, stage_ordinal)
        for evaluation_ordinal in range(24)
        for stage_ordinal in range(len(stages))
    ]
    assert [item.trace_sequence for item in envelopes] == list(range(len(envelopes)))


def test_s11_observation_is_default_disabled_and_does_not_add_actor_state(
    monkeypatch,
) -> None:
    module = _load_s11_module("task7_default_disabled")
    strategy, sym, counters = _build_entry_strategy(module, monkeypatch)
    before = set(strategy.__dict__)

    strategy._check_entry(sym)

    assert counters == {
        "indicators_5m": 1,
        "indicators_1h": 1,
        "signals": 1,
        "open": 1,
    }
    assert set(strategy.__dict__) - before == set()
    assert not hasattr(strategy, "_validation_observer_session")


def test_s11_rejects_a_raw_sink_and_requires_a_preconfigured_session(
    monkeypatch,
) -> None:
    module = _load_s11_module("task7_session_capability")
    strategy, _sym, _counters = _build_entry_strategy(module, monkeypatch)

    with pytest.raises(TypeError, match="ValidationObserverSession"):
        strategy.set_validation_observer(_Recorder())


def test_s11_enabled_evaluation_requires_runner_context_before_calculations(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_missing_context")
    strategy, sym, counters = _build_entry_strategy(module, monkeypatch)
    session = _session(observer_module)
    strategy.set_validation_observer(session)

    with pytest.raises(RuntimeError, match="input context"):
        strategy._check_entry(sym)
    assert counters == {
        "indicators_5m": 0,
        "indicators_1h": 0,
        "signals": 0,
        "open": 0,
    }


@pytest.mark.parametrize("failing_component", EXPECTED_ENTRY_STAGES)
def test_record_build_failure_at_every_stage_never_changes_actor_decision(
    monkeypatch, failing_component: str
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_record_failure_{failing_component}")
    disabled, sym, disabled_calls = _build_entry_strategy(module, monkeypatch)
    disabled._check_entry(sym)
    disabled_projection = (dict(disabled_calls), tuple(disabled._orders))

    enabled, sym, enabled_calls = _build_entry_strategy(module, monkeypatch)
    error = RuntimeError(f"record build failed at {failing_component}")
    original = observer_module.ValidationObserverSession._build_record

    def _failing_build(session, **kwargs):
        if kwargs["stage"].component_id == failing_component:
            raise error
        return original(session, **kwargs)

    monkeypatch.setattr(
        observer_module.ValidationObserverSession, "_build_record", _failing_build
    )
    session = _enable(enabled, observer_module)

    assert enabled._check_entry(sym) is None

    assert (dict(enabled_calls), tuple(enabled._orders)) == disabled_projection
    assert enabled._orders == [
        {"price": 10.0, "side": "BUY", "symbol": sym, "tag": "primary"}
    ]
    assert session.is_terminal is True
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match=f"record build failed at {failing_component}",
    ):
        session.raise_if_failed()


@pytest.mark.parametrize("failure_call", [1, 2, 6, 10])
def test_state_projection_failure_never_suppresses_existing_entry_path(
    monkeypatch, failure_call: int
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_projection_failure_{failure_call}")
    disabled, sym, disabled_calls = _build_entry_strategy(module, monkeypatch)
    disabled._check_entry(sym)
    disabled_projection = (dict(disabled_calls), tuple(disabled._orders))

    enabled, sym, enabled_calls = _build_entry_strategy(module, monkeypatch)
    original_projection = enabled._validation_state_projection
    calls = 0
    error = RuntimeError(f"projection failed at call {failure_call}")

    def _failing_projection(symbol: str):
        nonlocal calls
        calls += 1
        if calls == failure_call:
            raise error
        return original_projection(symbol)

    enabled._validation_state_projection = _failing_projection
    session = _enable(enabled, observer_module)

    assert enabled._check_entry(sym) is None

    assert (dict(enabled_calls), tuple(enabled._orders)) == disabled_projection
    assert session.is_terminal is True
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match=f"projection failed at call {failure_call}",
    ):
        session.raise_if_failed()


def test_unused_indicator_projection_failure_does_not_suppress_buy(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_unused_indicator_projection_failure")
    disabled, sym, disabled_calls = _build_entry_strategy(module, monkeypatch)
    disabled._check_entry(sym)
    disabled_projection = (dict(disabled_calls), tuple(disabled._orders))

    enabled, sym, enabled_calls = _build_entry_strategy(module, monkeypatch)
    original_indicators = enabled._get_5m_indicators
    error = RuntimeError("unused diagnostic projection failed")

    def _indicators_with_exploding_diagnostic(symbol: str):
        values = original_indicators(symbol)
        values["unused_diagnostic"] = _ExplodingSeries(error)
        return values

    enabled._get_5m_indicators = _indicators_with_exploding_diagnostic
    session = _enable(enabled, observer_module)

    assert enabled._check_entry(sym) is None

    assert (dict(enabled_calls), tuple(enabled._orders)) == disabled_projection
    assert session.is_terminal is True
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="unused diagnostic projection failed",
    ):
        session.raise_if_failed()


def test_one_hour_metadata_projection_failure_does_not_suppress_buy(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_1h_metadata_projection_failure")
    disabled, sym, disabled_calls = _build_entry_strategy(
        module, monkeypatch, neutral_1h=True
    )
    del disabled._compute_1h_scalars_expanded
    disabled._check_entry(sym)
    disabled_projection = (dict(disabled_calls), tuple(disabled._orders))

    enabled, sym, enabled_calls = _build_entry_strategy(
        module, monkeypatch, neutral_1h=True
    )
    del enabled._compute_1h_scalars_expanded
    original_number = module._validation_number
    error = RuntimeError("1h metadata projection failed")

    def _failing_number(value):
        if float(value) == 1.5:
            raise error
        return original_number(value)

    monkeypatch.setattr(module, "_validation_number", _failing_number)
    session = _enable(enabled, observer_module)

    assert enabled._check_entry(sym) is None

    assert (dict(enabled_calls), tuple(enabled._orders)) == disabled_projection
    assert session.is_terminal is True
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="1h metadata projection failed",
    ):
        session.raise_if_failed()


def test_open_sizing_output_projection_failure_does_not_suppress_dry_run_entry(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_open_output_projection_failure")
    disabled, sym, _disabled_calls = _build_entry_strategy(
        module, monkeypatch, stub_open=False, dry_run=True
    )
    enabled, sym, _enabled_calls = _build_entry_strategy(
        module, monkeypatch, stub_open=False, dry_run=True
    )
    monkeypatch.setattr(module, "STAKE_AMOUNT", 13.0)
    disabled._check_entry(sym)
    disabled_position = disabled._open_positions[sym]
    disabled_projection = (
        disabled_position.entry_price,
        disabled_position.size_usdt,
        disabled_position.peak_price,
        disabled_position.entry_tag,
    )
    original_number = module._validation_number
    error = RuntimeError("sizing output projection failed")

    def _failing_number(value):
        if float(value) == 13.0:
            raise error
        return original_number(value)

    monkeypatch.setattr(module, "_validation_number", _failing_number)
    session = _enable(enabled, observer_module)

    assert enabled._check_entry(sym) is None

    enabled_position = enabled._open_positions[sym]
    assert (
        enabled_position.entry_price,
        enabled_position.size_usdt,
        enabled_position.peak_price,
        enabled_position.entry_tag,
    ) == disabled_projection
    assert session.is_terminal is True
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="sizing output projection failed",
    ):
        session.raise_if_failed()


def test_sizing_audit_construction_failure_is_observation_only(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_sizing_audit_construction_failure")
    monkeypatch.setattr(module, "STAKE_AMOUNT", 10.0)
    disabled = _live_open_strategy(
        module,
        instrument=_Instrument(min_quantity=1.0, min_notional=5.0),
    )
    enabled = _live_open_strategy(
        module,
        instrument=_Instrument(min_quantity=1.0, min_notional=5.0),
    )
    error = RuntimeError("sizing audit construction failed")
    constructor_calls = 0

    def _raise_audit_error():
        nonlocal constructor_calls
        constructor_calls += 1
        raise error

    monkeypatch.setattr(module, "QuantitySizingAudit", _raise_audit_error)

    assert disabled._open_position("ASSET", 5.0, "primary") is None
    session, evaluation = _open_evaluation(enabled, observer_module)
    assert (
        enabled._open_position(
            "ASSET",
            5.0,
            "primary",
            observation=evaluation,
        )
        is None
    )

    assert constructor_calls == 1
    assert len(disabled.submitted) == 1
    assert len(enabled.submitted) == 1
    assert disabled._pending_entries == enabled._pending_entries
    assert session.is_terminal is True
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="sizing audit construction failed",
    ):
        session.raise_if_failed()


def test_s11_emits_one_complete_canonical_sequence_per_real_evaluation(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_complete_sequence")
    recorder = _Recorder()
    strategy, sym, counters = _build_entry_strategy(module, monkeypatch)
    session = _enable(strategy, observer_module, recorder=recorder)

    strategy._check_entry(sym)
    _prime(session, observer_module, 1)
    strategy._check_entry(sym)
    envelopes = _drain(session)

    assert counters == {
        "indicators_5m": 2,
        "indicators_1h": 2,
        "signals": 2,
        "open": 2,
    }
    assert len(envelopes) == 2 * len(EXPECTED_ENTRY_STAGES)
    for ordinal in range(2):
        start = ordinal * len(EXPECTED_ENTRY_STAGES)
        sequence = envelopes[start : start + len(EXPECTED_ENTRY_STAGES)]
        assert tuple(item.component_id for item in sequence) == EXPECTED_ENTRY_STAGES
        assert [item.stage_ordinal for item in sequence] == list(
            range(len(EXPECTED_ENTRY_STAGES))
        )
        assert {item.evaluation_id.evaluation_ordinal for item in sequence} == {ordinal}
        assert tuple(
            _stage(sequence, component_id).stage_outcome
            for component_id in (
                "global_warmup",
                "position_available",
                "capacity",
            )
        ) == (
            "NOT_APPLICABLE",
            "NOT_APPLICABLE",
            "NOT_APPLICABLE",
        )
        assert sequence[-1].final_decision == "ENTRY_APPLIED"
        assert sequence[-1].final_reason == "unit_stub_applied"
    assert [item.trace_sequence for item in envelopes] == list(range(len(envelopes)))
    assert recorder.envelopes == list(envelopes)


@pytest.mark.parametrize(
    ("case", "kwargs", "blocked_stage", "reason"),
    [
        ("paused", {"paused": True}, "operator_pause", "entries_paused"),
        ("warmup", {"warmup_ready": False}, "warmup", "warmup_incomplete"),
        ("g1", {"g1_enabled": True, "g1_bull": False}, "g1", "g1_blocked"),
        (
            "g9",
            {"g9_enabled": True, "g9_daily_notional": 1_000.0},
            "g9",
            "g9_blocked",
        ),
        (
            "indicators",
            {"indicators_available": False},
            "indicators_5m",
            "indicators_5m_unavailable",
        ),
        (
            "liquidity",
            {"liquidity_volume": 0.0},
            "liquidity",
            "liquidity_blocked",
        ),
    ],
)
def test_s11_terminal_outcomes_complete_exactly_one_sequence(
    monkeypatch, case: str, kwargs: dict[str, object], blocked_stage: str, reason: str
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_terminal_{case}")
    strategy, sym, counters = _build_entry_strategy(module, monkeypatch, **kwargs)
    session = _enable(strategy, observer_module)

    strategy._check_entry(sym)
    envelopes = session.envelopes()

    assert tuple(item.component_id for item in envelopes) == EXPECTED_ENTRY_STAGES
    assert _stage(envelopes, blocked_stage).stage_outcome == "BLOCK"
    assert envelopes[-1].stage_outcome == "BLOCK"
    assert envelopes[-1].final_decision == "BLOCK"
    assert envelopes[-1].final_reason == reason
    assert counters["open"] == 0


def test_disabled_g1_and_untriggered_s13_s14_are_not_applicable(monkeypatch) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_not_applicable")
    strategy, sym, _counters = _build_entry_strategy(
        module,
        monkeypatch,
        g1_enabled=False,
        signals={
            "entry": _bool_array(module, True),
            "primary": _bool_array(module, True),
            "nfix29": _bool_array(module, False),
            "clucha_signal": _bool_array(module, False),
            "fallback": _bool_array(module, False),
        },
    )
    session = _enable(strategy, observer_module)

    strategy._check_entry(sym)
    envelopes = session.envelopes()

    assert _stage(envelopes, "g1").stage_outcome == "NOT_APPLICABLE"
    assert _stage(envelopes, "s13").stage_outcome == "NOT_APPLICABLE"
    assert _stage(envelopes, "s14").stage_outcome == "NOT_APPLICABLE"


@pytest.mark.parametrize(
    ("case", "signals", "gate_kwargs", "gate_id", "selected"),
    [
        (
            "s13",
            {"entry": (True,), "clucha_signal": (True,), "fallback": (True,)},
            {"btc_ema200_bull": False},
            "s13",
            "fallback",
        ),
        (
            "s14",
            {"entry": (True,), "nfix29": (True,), "fallback": (True,)},
            {"btc_slope_positive": False},
            "s14",
            "fallback",
        ),
    ],
)
def test_s11_records_existing_fallback_without_re_evaluating(
    monkeypatch,
    case: str,
    signals: dict[str, tuple[bool, ...]],
    gate_kwargs: dict[str, object],
    gate_id: str,
    selected: str,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_fallback_{case}")
    arrays = {key: _bool_array(module, *values) for key, values in signals.items()}
    strategy, sym, counters = _build_entry_strategy(
        module, monkeypatch, signals=arrays, **gate_kwargs
    )
    session = _enable(strategy, observer_module)

    strategy._check_entry(sym)
    gate = _stage(session.envelopes(), gate_id)

    assert gate.stage_outcome == "PASS"
    assert gate.output_payload["fallback_selected"] == selected
    assert strategy._orders == [
        {"price": 10.0, "side": "BUY", "symbol": sym, "tag": selected}
    ]
    assert counters == {
        "indicators_5m": 1,
        "indicators_1h": 1,
        "signals": 1,
        "open": 1,
    }


def test_indicator_and_signal_payloads_bind_actual_already_computed_outputs(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_actual_outputs")
    strategy, sym, _counters = _build_entry_strategy(module, monkeypatch)
    session = _enable(strategy, observer_module)

    strategy._check_entry(sym)
    indicators = _stage(session.envelopes(), "indicators_5m").output_payload
    signals = _stage(session.envelopes(), "entry_signals").output_payload

    assert indicators["last_values"] == {
        "close": float(10.0).hex(),
        "diagnostic": float(1.25).hex(),
        "volume": float(2.0).hex(),
    }
    assert signals["signal_values"] == {
        "primary": True,
        "nfix29": False,
        "clucha_signal": False,
        "fallback": False,
    }


def test_neutral_1h_fallback_is_traced_as_fallback_not_computed(monkeypatch) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_neutral_1h")
    strategy, sym, _counters = _build_entry_strategy(
        module, monkeypatch, neutral_1h=True
    )
    session = _enable(strategy, observer_module)

    strategy._check_entry(sym)
    indicator = _stage(session.envelopes(), "indicators_1h")

    assert indicator.stage_outcome == "PASS"
    assert indicator.output_payload["mode"] == "neutral_fallback"
    assert indicator.output_payload["last_values"]["sup_level_1h"] is None


@pytest.mark.parametrize("enabled", (False, True))
def test_hostile_exception_metadata_never_substitutes_the_actor_exception(
    monkeypatch,
    enabled: bool,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_hostile_exception_metadata_{enabled}")
    strategy, sym, _counters = _build_entry_strategy(module, monkeypatch)

    class _HostileExceptionType(type):
        def __getattribute__(cls, name):
            if name == "__name__":
                raise RuntimeError("hostile exception name accessed")
            return super().__getattribute__(name)

    class _HostileError(BaseException, metaclass=_HostileExceptionType):
        pass

    original = _HostileError("original actor failure")

    def _raise_original() -> None:
        raise original

    strategy._entries_paused = _raise_original
    session = _enable(strategy, observer_module) if enabled else None

    caught = None
    try:
        strategy._check_entry(sym)
    except BaseException as error:
        caught = error

    assert caught is original
    if session is not None:
        assert session.envelopes() == ()
        with pytest.raises(
            observer_module.ValidationObserverFailure,
            match="hostile exception name accessed",
        ):
            session.raise_if_failed()


@pytest.mark.parametrize(
    ("case", "strategy_factory", "reason"),
    [
        (
            "recovery",
            lambda module: SimpleNamespace(
                _cfg=SimpleNamespace(dry_run=False),
                _bars_processed=1,
                _equity=400.0,
                _open_positions={},
                _pending_entries={},
                _pending_exits={},
                _recovery_complete=False,
                _instrument_ids={},
            ),
            "recovery_incomplete",
        ),
        (
            "missing_id",
            lambda module: SimpleNamespace(
                _cfg=SimpleNamespace(dry_run=False),
                _bars_processed=1,
                _equity=400.0,
                _open_positions={},
                _pending_entries={},
                _pending_exits={},
                _recovery_complete=True,
                _instrument_ids={},
            ),
            "instrument_id_missing",
        ),
        (
            "missing_instrument",
            lambda module: _live_open_strategy(module, instrument=None),
            "instrument_not_found",
        ),
    ],
)
def test_open_position_normal_noop_paths_never_claim_enter(
    monkeypatch, case, strategy_factory, reason
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_open_noop_{case}")
    raw = strategy_factory(module)
    if isinstance(raw, module.Newstrategy4dcaCTL_NTStrategy):
        strategy = raw
    else:
        strategy = module.Newstrategy4dcaCTL_NTStrategy.__new__(
            module.Newstrategy4dcaCTL_NTStrategy
        )
        strategy.__dict__.update(raw.__dict__)
    session, evaluation = _open_evaluation(strategy, observer_module)

    result = strategy._open_position("ASSET", 10.0, "primary", observation=evaluation)

    assert result is None
    final = session.envelopes()[-1]
    assert final.final_decision == "BLOCK"
    assert final.final_reason == reason
    assert final.final_decision != "ENTER"


def test_direct_open_noop_observation_failure_does_not_leave_active_evaluation(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_direct_open_noop_observation_failure")
    strategy = module.Newstrategy4dcaCTL_NTStrategy.__new__(
        module.Newstrategy4dcaCTL_NTStrategy
    )
    strategy._cfg = SimpleNamespace(dry_run=False)
    strategy._bars_processed = 1
    strategy._equity = 400.0
    strategy._open_positions = {}
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._recovery_complete = False
    strategy._instrument_ids = {}
    session, evaluation = _open_evaluation(strategy, observer_module)
    error = RuntimeError("recovery observation failed")
    original = observer_module.ValidationObserverSession._build_record

    def _failing_build(bound_session, **kwargs):
        if kwargs["stage"].component_id == "recovery":
            raise error
        return original(bound_session, **kwargs)

    monkeypatch.setattr(
        observer_module.ValidationObserverSession, "_build_record", _failing_build
    )

    assert (
        strategy._open_position("ASSET", 10.0, "primary", observation=evaluation)
        is None
    )

    assert session.is_terminal is True
    assert session.active_evaluation_count == 0
    assert session.envelopes() == ()
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="recovery observation failed",
    ):
        session.raise_if_failed()


def test_s11_noop_open_cannot_leave_an_abandoned_evaluation_reporting_clean(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_s11_noop_open_abandonment")
    strategy, sym, counters = _build_entry_strategy(module, monkeypatch)
    strategy._open_position = lambda *_args, **_kwargs: None
    session = _enable(strategy, observer_module, recorder=_Recorder())

    assert strategy._check_entry(sym) is None
    assert counters == {
        "indicators_5m": 1,
        "indicators_1h": 1,
        "signals": 1,
        "open": 0,
    }
    assert session.envelopes() == ()
    assert session.active_evaluation_count == 1

    session.drain()

    assert session.is_terminal is True
    assert session.active_evaluation_count == 0
    assert session.canonical_snapshot() == ()
    with pytest.raises(
        observer_module.ValidationObserverFailure,
        match="unfinished evaluation",
    ):
        session.raise_if_failed()


@pytest.mark.parametrize(
    ("case", "instrument", "expected_filter_outcomes"),
    [
        (
            "precision_step",
            _Instrument(size_increment=2.0),
            ("BLOCK", "NOT_APPLICABLE", "NOT_APPLICABLE"),
        ),
        (
            "minimum_quantity",
            _Instrument(size_increment=1.0, min_quantity=2.0),
            ("PASS", "BLOCK", "NOT_APPLICABLE"),
        ),
        (
            "minimum_notional",
            _Instrument(size_increment=1.0, min_quantity=1.0, min_notional=20.0),
            ("PASS", "PASS", "BLOCK"),
        ),
    ],
)
def test_open_position_real_quantity_rejections_are_truthful_blocks(
    monkeypatch,
    case: str,
    instrument: _Instrument,
    expected_filter_outcomes: tuple[str, str, str],
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_open_sizing_{case}")
    monkeypatch.setattr(module, "STAKE_AMOUNT", 10.0)
    strategy = _live_open_strategy(module, instrument=instrument)
    session, evaluation = _open_evaluation(strategy, observer_module)

    result = strategy._open_position("ASSET", 10.0, "primary", observation=evaluation)

    assert result is None
    sizing = _stage(session.envelopes(), "sizing")
    assert sizing.stage_outcome == "PASS"
    assert sizing.output_payload["quantized_quantity"] is None
    assert tuple(
        _stage(session.envelopes(), component_id).stage_outcome
        for component_id in (
            "precision",
            "minimum_quantity",
            "minimum_notional",
        )
    ) == expected_filter_outcomes
    assert _stage(session.envelopes(), "precision").output_payload[
        "size_increment"
    ] == float(instrument.size_increment).hex()
    assert _stage(session.envelopes(), "minimum_quantity").output_payload[
        "minimum_quantity"
    ] == (
        None if instrument.min_quantity is None else float(instrument.min_quantity).hex()
    )
    assert session.envelopes()[-1].final_decision == "BLOCK"
    assert session.envelopes()[-1].final_reason == "quantity_rejected"
    assert strategy.submitted == []


def test_open_position_dry_run_reports_entry_applied_after_existing_mutation(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_open_dry")
    monkeypatch.setattr(module, "STAKE_AMOUNT", 10.0)
    strategy, _sym, _counters = _build_entry_strategy(
        module, monkeypatch, stub_open=False, dry_run=True
    )
    session, evaluation = _open_evaluation(strategy, observer_module)

    result = strategy._open_position("ASSET", 10.0, "primary", observation=evaluation)

    assert result is None
    assert "ASSET" in strategy._open_positions
    assert tuple(
        _stage(session.envelopes(), component_id).stage_outcome
        for component_id in (
            "sizing",
            "precision",
            "minimum_quantity",
            "minimum_notional",
        )
    ) == (
        "NOT_APPLICABLE",
        "NOT_APPLICABLE",
        "NOT_APPLICABLE",
        "NOT_APPLICABLE",
    )
    assert session.envelopes()[-1].final_decision == "ENTRY_APPLIED"
    assert session.envelopes()[-1].final_reason == "dry_run_entry_applied"


def test_open_position_live_path_reports_order_submitted_only_after_submit(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_open_live")
    monkeypatch.setattr(module, "STAKE_AMOUNT", 10.0)
    strategy = _live_open_strategy(
        module,
        instrument=_Instrument(min_quantity=1.0, min_notional=5.0),
    )
    session, evaluation = _open_evaluation(strategy, observer_module)

    result = strategy._open_position("ASSET", 5.0, "primary", observation=evaluation)

    assert result is None
    assert len(strategy.submitted) == 1
    assert strategy._pending_entries == {"COID-1": "ASSET"}
    assert tuple(
        _stage(session.envelopes(), component_id).stage_outcome
        for component_id in (
            "sizing",
            "precision",
            "minimum_quantity",
            "minimum_notional",
        )
    ) == ("PASS", "PASS", "PASS", "PASS")
    assert session.envelopes()[-1].final_decision == "ORDER_SUBMITTED"
    assert session.envelopes()[-1].final_reason == "market_ioc_submitted"


@pytest.mark.parametrize(
    ("case", "failing_boundary", "fatal_stage"),
    [
        ("operator_pause", "operator_pause", "operator_pause"),
        ("indicators_5m", "indicators_5m", "indicators_5m"),
        ("indicators_1h", "indicators_1h", "indicators_1h"),
        ("entry_signals", "entry_signals", "entry_signals"),
    ],
)
def test_check_entry_exception_at_any_stage_completes_error_and_reraises_exactly(
    monkeypatch,
    case: str,
    failing_boundary: str,
    fatal_stage: str,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module(f"task7_check_entry_exception_{case}")
    strategy, sym, _counters = _build_entry_strategy(module, monkeypatch)
    error = RuntimeError(f"{case} failed")

    def _raise(*_args, **_kwargs):
        raise error

    if failing_boundary == "operator_pause":
        strategy._entries_paused = _raise
    elif failing_boundary == "indicators_5m":
        strategy._get_5m_indicators = _raise
    elif failing_boundary == "indicators_1h":
        strategy._compute_1h_scalars_expanded = _raise
    else:
        monkeypatch.setattr(module, "compute_entry_signals", _raise)

    session = _enable(strategy, observer_module)

    with pytest.raises(RuntimeError, match=f"{case} failed") as caught:
        strategy._check_entry(sym)

    assert caught.value is error
    envelopes = session.envelopes()
    assert tuple(item.component_id for item in envelopes) == EXPECTED_ENTRY_STAGES
    assert [item.stage_ordinal for item in envelopes] == list(
        range(len(EXPECTED_ENTRY_STAGES))
    )
    assert _stage(envelopes, fatal_stage).stage_outcome == "ERROR"
    final = envelopes[-1]
    assert final.stage_outcome == "ERROR"
    assert final.final_decision == "ERROR"
    assert final.final_reason == "check_entry_exception"
    assert final.output_payload == {"exception_type": "RuntimeError"}


def test_check_entry_open_exception_finishes_error_then_reraises_same_exception(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_open_exception")
    strategy_class = _live_harness_class(module)
    strategy, sym, _counters = _build_entry_strategy(
        module,
        monkeypatch,
        stub_open=False,
        dry_run=False,
        strategy_class=strategy_class,
    )
    iid = SimpleNamespace(value="ASSET-QUOTE.VENUE")
    strategy._instrument_ids = {sym: iid}
    strategy._fixture_cache = SimpleNamespace(instrument=lambda _iid: _Instrument())
    error = RuntimeError("order factory failed")

    def _raise(**_kwargs):
        raise error

    strategy._fixture_order_factory = SimpleNamespace(market=_raise)
    strategy.submitted = []
    session = _enable(strategy, observer_module)

    with pytest.raises(RuntimeError, match="order factory failed") as caught:
        strategy._check_entry(sym)

    assert caught.value is error
    final = session.envelopes()[-1]
    assert (
        tuple(item.component_id for item in session.envelopes())
        == EXPECTED_ENTRY_STAGES
    )
    assert final.final_decision == "ERROR"
    assert final.final_reason == "check_entry_exception"


def test_enabled_and_disabled_unit_characterization_preserves_actor_path(
    monkeypatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("task7_unit_characterization")

    disabled, sym, disabled_calls = _build_entry_strategy(module, monkeypatch)
    disabled._check_entry(sym)
    disabled_projection = (
        dict(disabled_calls),
        disabled._bars_processed,
        disabled._equity,
        tuple(disabled._orders),
    )

    enabled, sym, enabled_calls = _build_entry_strategy(module, monkeypatch)
    session = _enable(enabled, observer_module)
    enabled._check_entry(sym)
    enabled_projection = (
        dict(enabled_calls),
        enabled._bars_processed,
        enabled._equity,
        tuple(enabled._orders),
    )

    assert enabled_projection == disabled_projection
    assert session.envelopes()[-1].final_decision == "ENTRY_APPLIED"


def test_s11_overlay_keeps_frozen_entry_flow_in_public_check_entry() -> None:
    source = S11_PY.read_text()
    tree = ast.parse(source)
    check_entry = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_check_entry"
    )
    assert not any(
        isinstance(node, ast.FunctionDef) and node.name == "_check_entry_evaluation"
        for node in ast.walk(tree)
    )
    method_source = ast.get_source_segment(source, check_entry)
    assert method_source is not None

    calls = [node for node in ast.walk(check_entry) if isinstance(node, ast.Call)]

    def _call_count(attribute: str) -> int:
        return sum(
            isinstance(node.func, ast.Attribute) and node.func.attr == attribute
            for node in calls
        )

    assert _call_count("_begin_entry_observation") == 1
    assert _call_count("_check_entry_evaluation") == 0
    assert _call_count("_entries_paused") == 1
    assert _call_count("_get_5m_indicators") == 1
    assert _call_count("_compute_1h_scalars_expanded") == 1
    assert _call_count("_open_position") == 2
    assert all(
        node.value is None
        for node in ast.walk(check_entry)
        if isinstance(node, ast.Return)
    )
    assert "if self._entries_paused():" in method_source
    assert "except BaseException as error:" in method_source
    assert any(
        isinstance(node, ast.Raise) and node.exc is None
        for node in ast.walk(check_entry)
    )
    assert "entry = self._check_entry_evaluation" not in method_source
    assert "return entry_price, tag" not in method_source
    assert 'entry_price = float(ind5m["close"][-1])' in method_source
    assert method_source.count("compute_entry_signals(ind5m, ind1h, PARAMS)") == 1
    assert "if len(self._close_buffers.get(sym, [])) < WARMUP_BARS:" in method_source
    assert "if self._cfg.g1_enabled and not self._btc_g1_bull:" in method_source
    assert "if avg_daily < self._cfg.min_daily_notional_usdt:" in method_source
    assert 'if not sigs["entry"][idx]:' in method_source
    assert (
        "if sig_name in sigs and idx < len(sigs[sig_name]) and sigs[sig_name][idx]:"
        in method_source
    )
    assert 'if tag == "clucha_signal" and not self._btc_ema200_bull:' in method_source
    assert 'if tag == "nfix29" and not self._btc_ema200_slope_pos:' in method_source
    assert (
        "if recent_notional.mean() < STAKE_AMOUNT * LIQUIDITY_MULTIPLE_CTL:"
        in method_source
    )
    assert method_source.count("recent_notional.mean()") == 1
    assert "self._1h_close_buffers.get(sym)" not in method_source


def test_s11_overlay_keeps_frozen_on_bar_and_sizing_control_flow() -> None:
    source = S11_PY.read_text()
    tree = ast.parse(source)
    methods = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        and node.name in {"on_bar", "_open_position"}
    }
    on_bar = methods["on_bar"]
    open_position = methods["_open_position"]
    on_bar_source = ast.get_source_segment(source, on_bar)
    open_source = ast.get_source_segment(source, open_position)
    assert on_bar_source is not None
    assert open_source is not None

    on_bar_calls = [node for node in ast.walk(on_bar) if isinstance(node, ast.Call)]
    open_calls = [
        node for node in ast.walk(open_position) if isinstance(node, ast.Call)
    ]

    def _attribute_call_count(calls, attribute: str) -> int:
        return sum(
            isinstance(node.func, ast.Attribute) and node.func.attr == attribute
            for node in calls
        )

    assert _attribute_call_count(on_bar_calls, "_has_open_position") == 2
    assert _attribute_call_count(on_bar_calls, "_get_open_count") == 2
    assert _attribute_call_count(on_bar_calls, "_check_exit") == 1
    assert _attribute_call_count(on_bar_calls, "_check_entry") == 1
    assert on_bar_source.count("if self._bars_processed < WARMUP_BARS:") == 1
    assert on_bar_source.count("if self._bars_processed == WARMUP_BARS:") == 1
    assert on_bar_source.count("if self._has_open_position(sym):") == 1
    assert on_bar_source.count("if not self._has_open_position(sym):") == 1
    assert (
        on_bar_source.count(
            "if self._get_open_count() < self._cfg.max_open_trades:"
        )
        == 1
    )
    assert sum(
        isinstance(node.func, ast.Name)
        and node.func.id == "quantize_qty_to_step"
        for node in open_calls
    ) == 1
    assert open_source.count("raw_quantity = STAKE_AMOUNT / price") == 1
    assert open_source.count("if qty is None or qty <= 0:") == 1
