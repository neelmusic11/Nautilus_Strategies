"""Canonical, strategy-neutral validation observation transport.

Actors enqueue immutable evidence only.  Observer callbacks run later, when a
runner explicitly drains the session after actor and engine settlement.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import hashlib
import inspect
import json
import math
import re
import threading
from types import MappingProxyType
from typing import Protocol


OBSERVATION_SCHEMA_VERSION = "nt-v4-validation-observation/v1"
_TRACE_RECORD_PAYLOAD_HASH_DOMAIN = "trace-record-payload/v1"
_STATE_PROJECTION_HASH_DOMAIN = "strategy-state-projection/v1"
_MAX_JSON_COUNT = (1 << 53) - 1
_MAX_U64 = (1 << 64) - 1
_OUTCOMES = frozenset({"PASS", "BLOCK", "NOT_APPLICABLE", "ERROR"})
_COMPONENT_KINDS = frozenset(
    {"readiness", "indicator", "signal", "gate", "decision", "sizing"}
)
_VERSIONED_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*/v[1-9][0-9]*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*$")


class CanonicalizationError(ValueError):
    """A value cannot be represented by the canonical JSON profile."""


@dataclass(frozen=True, slots=True)
class _FailureRecord:
    failure_type: str
    message: str
    phase: str


class ValidationObserverFailure(RuntimeError):
    """Terminal validation transport failure surfaced outside actor settlement."""

    __slots__ = ("failure_type", "phase")

    def __init__(self, record: _FailureRecord) -> None:
        self.failure_type = record.failure_type
        self.phase = record.phase
        super().__init__(
            f"validation observation failed during {record.phase}: "
            f"{record.failure_type}: {record.message}"
        )


def _failure_record(failure: BaseException, phase: str) -> _FailureRecord:
    """Copy failure identity without retaining exception or traceback graphs."""

    try:
        failure_type = type(failure).__name__
    except BaseException:
        failure_type = "BaseException"
    if type(failure_type) is not str or not failure_type:
        failure_type = "BaseException"
    try:
        message = str(failure)
    except BaseException:
        message = "exception text unavailable"
    if type(message) is not str:
        message = "exception text unavailable"
    try:
        failure.__traceback__ = None
        failure.__cause__ = None
        failure.__context__ = None
    except BaseException:
        pass
    if type(phase) is not str or not phase:
        phase = "validation observation"
    return _FailureRecord(
        failure_type=failure_type,
        message=message,
        phase=phase,
    )


def _required_text(value: object, field_name: str) -> str:
    if type(value) is not str or not value:
        raise ValueError(f"{field_name} must be a nonempty exact string")
    return _unicode_string(value, field_name)


def _unicode_string(value: object, field_name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{field_name} must be an exact string")
    for character in value:
        if 0xD800 <= ord(character) <= 0xDFFF:
            raise CanonicalizationError(f"{field_name} contains a lone surrogate")
    return value


def _require_count(value: object, field_name: str) -> int:
    if type(value) is not int or not 0 <= value <= _MAX_JSON_COUNT:
        raise ValueError(f"{field_name} must be a nonnegative I-JSON integer")
    return value


def _require_u64_string(value: object, field_name: str) -> str:
    if type(value) is not str or not value.isascii() or not value.isdigit():
        raise ValueError(f"{field_name} must be a canonical unsigned integer string")
    if (len(value) > 1 and value.startswith("0")) or int(value) > _MAX_U64:
        raise ValueError(f"{field_name} must be a canonical unsigned 64-bit string")
    return value


def _require_sha256(value: object, field_name: str) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{field_name} must be a lowercase SHA-256 digest")
    return value


def _require_versioned_id(value: object, field_name: str) -> str:
    text = _required_text(value, field_name)
    if _VERSIONED_ID_RE.fullmatch(text) is None:
        raise ValueError(f"{field_name} must be a versioned name/vN ID")
    return text


def canonical_float_hex(value: float) -> str:
    """Encode one finite binary float without a JSON-number round trip."""

    if type(value) is not float:
        raise TypeError("calculated float must be an exact binary float")
    if not math.isfinite(value):
        raise CanonicalizationError("calculated float must be finite")
    return value.hex().lower()


def _utf16_sort_key(value: str) -> bytes:
    return value.encode("utf-16-be")


def _canonical_json_value(value: object) -> object:
    value_type = type(value)
    if value is None or type(value) is bool:
        return value
    if type(value) is str:
        return _unicode_string(value, "JSON string")
    if type(value) is int:
        if abs(value) > _MAX_JSON_COUNT:
            raise CanonicalizationError("JSON integer exceeds the I-JSON safe range")
        return value
    if type(value) is float:
        raise CanonicalizationError(
            "binary floats are unsupported; encode them with canonical_float_hex"
        )
    if value_type is dict or value_type is MappingProxyType:
        items = tuple(value.items())
        for key, _ in items:
            _unicode_string(key, "JSON object key")
        return {
            key: _canonical_json_value(item)
            for key, item in sorted(items, key=lambda pair: _utf16_sort_key(pair[0]))
        }
    if value_type is list or value_type is tuple:
        return [_canonical_json_value(item) for item in value]
    raise CanonicalizationError("unsupported canonical JSON type")


def canonical_json_bytes(value: object) -> bytes:
    """Return deterministic UTF-8 JSON bytes for the supported profile."""

    return json.dumps(
        _canonical_json_value(value),
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _domain_prefix(domain: str) -> bytes:
    if type(domain) is not str or _DOMAIN_RE.fullmatch(domain) is None:
        raise ValueError("invalid hash domain")
    encoded = domain.encode("ascii")
    return b"nt-v4\x00" + len(encoded).to_bytes(4, "big") + encoded


def length_prefixed_hash(domain: str, chunks: Iterable[bytes]) -> str:
    """Hash a domain-separated byte stream with length framing."""

    digest = hashlib.sha256(_domain_prefix(domain))
    for chunk in chunks:
        if type(chunk) is not bytes:
            raise TypeError("hash chunks must be exact bytes")
        digest.update(len(chunk).to_bytes(8, "big"))
        digest.update(chunk)
    return digest.hexdigest()


def canonical_json_hash(domain: str, value: object) -> str:
    return length_prefixed_hash(domain, (canonical_json_bytes(value),))


def _freeze_json(value: object) -> object:
    normalized = _canonical_json_value(value)
    if type(normalized) is dict:
        for key in normalized:
            _required_text(key, "JSON object key")
        return MappingProxyType(
            {key: _freeze_json(item) for key, item in normalized.items()}
        )
    if type(normalized) is list:
        return tuple(_freeze_json(item) for item in normalized)
    return normalized


def _thaw_json(value: object) -> object:
    value_type = type(value)
    if value_type is dict or value_type is MappingProxyType:
        return {key: _thaw_json(item) for key, item in value.items()}
    if value_type is list or value_type is tuple:
        return [_thaw_json(item) for item in value]
    return value


def _payload_hash(schema_version: str, payload: object) -> str:
    return canonical_json_hash(
        _TRACE_RECORD_PAYLOAD_HASH_DOMAIN,
        {"payload_schema_version": schema_version, "payload": payload},
    )


def _projection_digest(projection: Mapping[str, object]) -> str:
    projection_type = type(projection)
    if projection_type is not dict and projection_type is not MappingProxyType:
        raise TypeError("state projection must be an exact object")
    return canonical_json_hash(_STATE_PROJECTION_HASH_DOMAIN, projection)


@dataclass(frozen=True, slots=True)
class EvaluationId:
    """Deterministic identity for one real actor evaluation."""

    input_total_order_key: tuple[str, ...]
    strategy_instance_id: str
    evaluation_ordinal: int

    def __post_init__(self) -> None:
        key_type = type(self.input_total_order_key)
        if key_type is not list and key_type is not tuple:
            raise TypeError("input_total_order_key must be a list or tuple")
        key = tuple(
            _required_text(item, "input_total_order_key")
            for item in self.input_total_order_key
        )
        if not key:
            raise ValueError("input_total_order_key cannot be empty")
        object.__setattr__(self, "input_total_order_key", key)
        _required_text(self.strategy_instance_id, "strategy_instance_id")
        _require_count(self.evaluation_ordinal, "evaluation_ordinal")

    def to_dict(self) -> dict[str, object]:
        return {
            "input_total_order_key": list(self.input_total_order_key),
            "strategy_instance_id": self.strategy_instance_id,
            "evaluation_ordinal": self.evaluation_ordinal,
        }


@dataclass(frozen=True, slots=True)
class ObservationEnvelope:
    """Canonical structural twin of the validation observation contract."""

    schema_version: str
    evaluation_id: EvaluationId
    stage_ordinal: int
    component_kind: str
    component_id: str
    component_version: str
    implementation_digest: str
    configuration_digest: str
    input_digest: str
    output_payload_schema_version: str
    output_payload_sha256: str
    output_payload: Mapping[str, object]
    state_before_projection_digest: str
    state_after_projection_digest: str
    stage_outcome: str
    final_decision: str | None
    final_reason: str | None
    causation_id: str
    trace_sequence: int

    def __post_init__(self) -> None:
        if (
            type(self.schema_version) is not str
            or self.schema_version != OBSERVATION_SCHEMA_VERSION
        ):
            raise ValueError("invalid ObservationEnvelope schema_version")
        if type(self.evaluation_id) is not EvaluationId:
            raise TypeError("evaluation_id must be an exact EvaluationId")
        _require_count(self.stage_ordinal, "stage_ordinal")
        _require_count(self.trace_sequence, "trace_sequence")
        for value, name in (
            (self.component_kind, "component_kind"),
            (self.component_id, "component_id"),
            (self.component_version, "component_version"),
            (self.stage_outcome, "stage_outcome"),
            (self.causation_id, "causation_id"),
        ):
            _required_text(value, name)
        if self.component_kind not in _COMPONENT_KINDS:
            raise ValueError("unsupported component_kind")
        if self.stage_outcome not in _OUTCOMES:
            raise ValueError("unsupported stage_outcome")
        _require_versioned_id(
            self.output_payload_schema_version, "output_payload_schema_version"
        )
        for value, name in (
            (self.implementation_digest, "implementation_digest"),
            (self.configuration_digest, "configuration_digest"),
            (self.input_digest, "input_digest"),
            (self.output_payload_sha256, "output_payload_sha256"),
            (self.state_before_projection_digest, "state_before_projection_digest"),
            (self.state_after_projection_digest, "state_after_projection_digest"),
        ):
            _require_sha256(value, name)
        frozen = _freeze_json(self.output_payload)
        if not isinstance(frozen, Mapping):
            raise TypeError("output_payload must be an object")
        object.__setattr__(self, "output_payload", frozen)
        expected = _payload_hash(self.output_payload_schema_version, frozen)
        if self.output_payload_sha256 != expected:
            raise ValueError("observation output_payload_sha256 mismatch")
        if (self.final_decision is None) != (self.final_reason is None):
            raise ValueError(
                "final_decision and final_reason must both be null or strings"
            )
        if self.final_decision is not None:
            _required_text(self.final_decision, "final_decision")
            _required_text(self.final_reason, "final_reason")

    @classmethod
    def create(
        cls,
        *,
        schema_version: str,
        evaluation_id: EvaluationId,
        stage_ordinal: int,
        component_kind: str,
        component_id: str,
        component_version: str,
        implementation_digest: str,
        configuration_digest: str,
        input_digest: str,
        output_payload_schema_version: str,
        output_payload: Mapping[str, object],
        state_before_projection_digest: str,
        state_after_projection_digest: str,
        stage_outcome: str,
        final_decision: str | None,
        final_reason: str | None,
        causation_id: str,
        trace_sequence: int,
    ) -> ObservationEnvelope:
        frozen = _freeze_json(output_payload)
        if not isinstance(frozen, Mapping):
            raise TypeError("output_payload must be an object")
        return cls(
            schema_version=schema_version,
            evaluation_id=evaluation_id,
            stage_ordinal=stage_ordinal,
            component_kind=component_kind,
            component_id=component_id,
            component_version=component_version,
            implementation_digest=implementation_digest,
            configuration_digest=configuration_digest,
            input_digest=input_digest,
            output_payload_schema_version=output_payload_schema_version,
            output_payload_sha256=_payload_hash(output_payload_schema_version, frozen),
            output_payload=frozen,
            state_before_projection_digest=state_before_projection_digest,
            state_after_projection_digest=state_after_projection_digest,
            stage_outcome=stage_outcome,
            final_decision=final_decision,
            final_reason=final_reason,
            causation_id=causation_id,
            trace_sequence=trace_sequence,
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> ObservationEnvelope:
        if type(raw) is not dict:
            raise TypeError("ObservationEnvelope must be an exact object")
        expected = {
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
        if any(type(key) is not str for key in raw):
            raise TypeError("ObservationEnvelope keys must be exact strings")
        if set(raw) != expected:
            raise ValueError("ObservationEnvelope fields do not match the schema")
        evaluation = raw.get("evaluation_id")
        if type(evaluation) is not dict:
            raise TypeError("evaluation_id must be an exact object")
        if any(type(key) is not str for key in evaluation):
            raise TypeError("evaluation_id keys must be exact strings")
        if set(evaluation) != {
            "input_total_order_key",
            "strategy_instance_id",
            "evaluation_ordinal",
        }:
            raise ValueError("evaluation_id fields do not match the schema")
        payload = raw["output_payload"]
        if type(payload) is not dict:
            raise TypeError("output_payload must be an exact object")
        return cls(
            schema_version=raw["schema_version"],
            evaluation_id=EvaluationId(
                input_total_order_key=evaluation["input_total_order_key"],
                strategy_instance_id=evaluation["strategy_instance_id"],
                evaluation_ordinal=evaluation["evaluation_ordinal"],
            ),
            stage_ordinal=raw["stage_ordinal"],
            component_kind=raw["component_kind"],
            component_id=raw["component_id"],
            component_version=raw["component_version"],
            implementation_digest=raw["implementation_digest"],
            configuration_digest=raw["configuration_digest"],
            input_digest=raw["input_digest"],
            output_payload_schema_version=raw["output_payload_schema_version"],
            output_payload_sha256=raw["output_payload_sha256"],
            output_payload=payload,
            state_before_projection_digest=raw["state_before_projection_digest"],
            state_after_projection_digest=raw["state_after_projection_digest"],
            stage_outcome=raw["stage_outcome"],
            final_decision=raw["final_decision"],
            final_reason=raw["final_reason"],
            causation_id=raw["causation_id"],
            trace_sequence=raw["trace_sequence"],
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "evaluation_id": self.evaluation_id.to_dict(),
            "stage_ordinal": self.stage_ordinal,
            "component_kind": self.component_kind,
            "component_id": self.component_id,
            "component_version": self.component_version,
            "implementation_digest": self.implementation_digest,
            "configuration_digest": self.configuration_digest,
            "input_digest": self.input_digest,
            "output_payload_schema_version": self.output_payload_schema_version,
            "output_payload_sha256": self.output_payload_sha256,
            "output_payload": _thaw_json(self.output_payload),
            "state_before_projection_digest": self.state_before_projection_digest,
            "state_after_projection_digest": self.state_after_projection_digest,
            "stage_outcome": self.stage_outcome,
            "final_decision": self.final_decision,
            "final_reason": self.final_reason,
            "causation_id": self.causation_id,
            "trace_sequence": self.trace_sequence,
        }

    @property
    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.to_dict())


@dataclass(frozen=True, slots=True)
class ValidationStageBinding:
    """Adapter-supplied immutable binding for one ordered actor stage."""

    component_kind: str
    component_id: str
    component_version: str
    implementation_digest: str
    configuration_digest: str
    output_payload_schema_version: str

    def __post_init__(self) -> None:
        _required_text(self.component_kind, "component_kind")
        if self.component_kind not in _COMPONENT_KINDS:
            raise ValueError("unsupported component_kind")
        _required_text(self.component_id, "component_id")
        _required_text(self.component_version, "component_version")
        _require_sha256(self.implementation_digest, "implementation_digest")
        _require_sha256(self.configuration_digest, "configuration_digest")
        _require_versioned_id(
            self.output_payload_schema_version, "output_payload_schema_version"
        )


@dataclass(frozen=True, slots=True)
class ValidationObservationBinding:
    """Exact ordered stage bindings supplied by an external adapter."""

    stages: tuple[ValidationStageBinding, ...]

    def __post_init__(self) -> None:
        if type(self.stages) is not tuple or not self.stages:
            raise TypeError("stages must be a nonempty exact tuple")
        if any(type(stage) is not ValidationStageBinding for stage in self.stages):
            raise TypeError(
                "stages must contain exact ValidationStageBinding instances"
            )
        ids = tuple(stage.component_id for stage in self.stages)
        if len(ids) != len(set(ids)):
            raise ValueError("stage component IDs must be unique")
        if self.stages[-1].component_kind != "decision":
            raise ValueError("stage bindings must end with a decision")


@dataclass(frozen=True, slots=True)
class ValidationInputContext:
    """Runner-supplied identity and digest for one canonical input event."""

    input_total_order_key: tuple[str, str, str, str]
    causation_id: str
    input_digest: str

    def __post_init__(self) -> None:
        if type(self.input_total_order_key) is not tuple:
            raise TypeError("input_total_order_key must be an exact tuple")
        if len(self.input_total_order_key) != 4:
            raise ValueError("input_total_order_key must contain exactly four fields")
        ts_init, interval_priority, instrument_id, source_sequence = (
            self.input_total_order_key
        )
        _require_u64_string(ts_init, "input_total_order_key.ts_init")
        _require_u64_string(
            interval_priority, "input_total_order_key.interval_priority"
        )
        _required_text(instrument_id, "input_total_order_key.instrument_id")
        _require_u64_string(source_sequence, "input_total_order_key.source_sequence")
        _required_text(self.causation_id, "causation_id")
        _require_sha256(self.input_digest, "input_digest")


class ValidationInputScope:
    """Public lifecycle handle for one pending runner-supplied input context."""

    __slots__ = ("_cancelled", "_consumed", "_context", "_session", "_token")

    def __init__(
        self,
        *,
        session: ValidationObserverSession,
        context: ValidationInputContext,
        token: object,
    ) -> None:
        self._session = session
        self._context = context
        self._token = token
        self._consumed = False
        self._cancelled = False

    @property
    def context(self) -> ValidationInputContext:
        return ValidationInputContext(
            input_total_order_key=tuple(self._context.input_total_order_key),
            causation_id=self._context.causation_id,
            input_digest=self._context.input_digest,
        )

    @property
    def consumed(self) -> bool:
        with self._session._lock:
            return self._consumed

    @property
    def cancelled(self) -> bool:
        with self._session._lock:
            return self._cancelled

    def cancel(self) -> None:
        self._session._cancel_input_scope(self)
        return None

    def discard(self) -> None:
        return self.cancel()

    def __enter__(self) -> ValidationInputScope:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        del exc_type, exc_value, traceback
        if not self.consumed:
            self.cancel()
        return False


class ValidationObserver(Protocol):
    def observe(self, envelope: ObservationEnvelope) -> None:
        """Consume a canonical envelope outside actor settlement."""


class NoOpValidationObserver:
    __slots__ = ()

    def observe(self, envelope: ObservationEnvelope) -> None:
        del envelope


NO_OP_VALIDATION_OBSERVER = NoOpValidationObserver()


class ValidationObserverSession:
    """Thread-safe canonical queue for one adapter-bound validation session."""

    __slots__ = (
        "_active_evaluations",
        "_binding",
        "_closed",
        "_completed_batches",
        "_drain_lock",
        "_draining",
        "_failure",
        "_input_scope",
        "_lock",
        "_next_commit_ordinal",
        "_next_evaluation_ordinal",
        "_next_trace_sequence",
        "_observer",
        "_pending_records",
        "_strategy_instance_id",
    )

    def __init__(
        self,
        *,
        binding: ValidationObservationBinding,
        strategy_instance_id: str,
    ) -> None:
        if type(binding) is not ValidationObservationBinding:
            raise TypeError("binding must be an exact ValidationObservationBinding")
        self._binding = ValidationObservationBinding(
            stages=tuple(
                ValidationStageBinding(
                    component_kind=stage.component_kind,
                    component_id=stage.component_id,
                    component_version=stage.component_version,
                    implementation_digest=stage.implementation_digest,
                    configuration_digest=stage.configuration_digest,
                    output_payload_schema_version=stage.output_payload_schema_version,
                )
                for stage in binding.stages
            )
        )
        self._strategy_instance_id = _required_text(
            strategy_instance_id, "strategy_instance_id"
        )
        self._lock = threading.RLock()
        self._drain_lock = threading.Lock()
        self._observer: ValidationObserver | None = None
        self._input_scope: ValidationInputScope | None = None
        self._next_commit_ordinal = 0
        self._next_evaluation_ordinal = 0
        self._next_trace_sequence = 0
        self._pending_records: list[tuple[ObservationEnvelope, bytes]] = []
        self._completed_batches: dict[
            int, tuple[tuple[ObservationEnvelope, bytes], ...]
        ] = {}
        self._active_evaluations: dict[int, object] = {}
        self._failure: _FailureRecord | None = None
        self._closed = False
        self._draining = False

    @property
    def next_evaluation_ordinal(self) -> int:
        with self._lock:
            return self._next_evaluation_ordinal

    @property
    def next_trace_sequence(self) -> int:
        with self._lock:
            return self._next_trace_sequence

    @property
    def active_evaluation_count(self) -> int:
        with self._lock:
            return len(self._active_evaluations)

    @property
    def is_quiescent(self) -> bool:
        with self._lock:
            return (
                not self._active_evaluations
                and self._input_scope is None
                and not self._completed_batches
                and not self._pending_records
                and not self._draining
            )

    @property
    def is_terminal(self) -> bool:
        with self._lock:
            return self._failure is not None or self._closed

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def _ensure_accepting_locked(self) -> None:
        if self._failure is not None:
            raise RuntimeError("validation session is terminal after failure")
        if self._closed:
            raise RuntimeError("validation session is closed")

    def _reject_actor_operation_during_drain_locked(self, operation: str) -> None:
        if not self._draining:
            return None
        failure = RuntimeError(f"cannot {operation} while validation drain is active")
        self._terminate_locked(_failure_record(failure, "trace sink reentrancy"))
        raise failure

    def _reject_actor_operation_during_drain(self, operation: str) -> None:
        with self._lock:
            self._reject_actor_operation_during_drain_locked(operation)
        return None

    def _recording_enabled(self) -> bool:
        with self._lock:
            return self._failure is None and not self._closed

    def _evaluation_recording_enabled(
        self,
        evaluation_ordinal: int,
        evaluation: object,
    ) -> bool:
        with self._lock:
            return (
                self._failure is None
                and not self._closed
                and self._active_evaluations.get(evaluation_ordinal) is evaluation
            )

    def _authorize_evaluation(
        self,
        evaluation_ordinal: int,
        evaluation: object,
        *,
        operation: str,
    ) -> bool:
        with self._lock:
            if self._failure is not None or self._closed:
                return False
            if (
                type(evaluation_ordinal) is int
                and self._active_evaluations.get(evaluation_ordinal) is evaluation
            ):
                return True
            self._terminate_locked(
                _failure_record(
                    RuntimeError("evaluation was not issued by this session"),
                    f"evaluation {operation} authority",
                )
            )
            return False

    def replace_observer(self, observer: ValidationObserver | None) -> None:
        if observer is not None:
            observe = getattr(observer, "observe", None)
            if not callable(observe):
                raise TypeError("observer must provide callable observe(envelope)")
            if inspect.iscoroutinefunction(observe):
                raise TypeError("async validation observer methods are unsupported")
        with self._lock:
            self._ensure_accepting_locked()
            self._observer = observer

    def set_input_context(
        self, context: ValidationInputContext
    ) -> ValidationInputScope:
        with self._lock:
            self._reject_actor_operation_during_drain_locked("set input context")
            self._ensure_accepting_locked()
            if type(context) is not ValidationInputContext:
                raise TypeError("context must be an exact ValidationInputContext")
            snapshot = ValidationInputContext(
                input_total_order_key=tuple(context.input_total_order_key),
                causation_id=context.causation_id,
                input_digest=context.input_digest,
            )
            if self._input_scope is not None:
                raise RuntimeError("an input context is already pending")
            scope = ValidationInputScope(
                session=self,
                context=snapshot,
                token=object(),
            )
            self._input_scope = scope
            return scope

    def scoped_input_context(
        self, context: ValidationInputContext
    ) -> ValidationInputScope:
        return self.set_input_context(context)

    def discard_input_context(self, context: ValidationInputContext) -> None:
        with self._lock:
            self._reject_actor_operation_during_drain_locked("discard input context")
            self._ensure_accepting_locked()
            if type(context) is not ValidationInputContext:
                raise TypeError("context must be an exact ValidationInputContext")
            scope = self._input_scope
            if scope is None:
                raise RuntimeError("no input context is pending")
            if scope.context != context:
                raise ValueError("input context does not match the pending context")
            scope._cancelled = True
            self._input_scope = None
        return None

    def _cancel_input_scope(self, scope: ValidationInputScope) -> None:
        with self._lock:
            self._reject_actor_operation_during_drain_locked("cancel input context")
            if scope._consumed or scope._cancelled:
                return None
            if self._input_scope is scope:
                scope._cancelled = True
                self._input_scope = None
                return None
            if self._failure is not None or self._closed:
                scope._cancelled = True
                return None
            raise RuntimeError("input scope is not the pending session context")

    def begin_evaluation(
        self, *, initial_state_projection: Mapping[str, object]
    ) -> ValidationEvaluation:
        with self._lock:
            self._reject_actor_operation_during_drain_locked("begin evaluation")
            self._ensure_accepting_locked()
            scope = self._input_scope
            if scope is None:
                raise RuntimeError("validation input context is required")
            context = scope.context
            evaluation_id = EvaluationId(
                input_total_order_key=context.input_total_order_key,
                strategy_instance_id=self._strategy_instance_id,
                evaluation_ordinal=self._next_evaluation_ordinal,
            )
            trace_sequence_start = self._next_trace_sequence
            scope._consumed = True
            self._input_scope = None
            self._next_evaluation_ordinal += 1
            self._next_trace_sequence += len(self._binding.stages)
            reservation = object()
            self._active_evaluations[evaluation_id.evaluation_ordinal] = reservation
        try:
            initial_digest = _projection_digest(initial_state_projection)
        except BaseException as error:
            self.fail_observation(error, phase="initial state projection")
            return DISABLED_VALIDATION_EVALUATION
        evaluation = ValidationEvaluation(
            session=self,
            evaluation_id=evaluation_id,
            context=context,
            stages=self._binding.stages,
            initial_state_digest=initial_digest,
            trace_sequence_start=trace_sequence_start,
        )
        with self._lock:
            if self._failure is not None or self._closed:
                return DISABLED_VALIDATION_EVALUATION
            if (
                self._active_evaluations.get(evaluation_id.evaluation_ordinal)
                is not reservation
            ):
                self._terminate_locked(
                    _failure_record(
                        RuntimeError("evaluation reservation identity changed"),
                        "evaluation issuance",
                    )
                )
                return DISABLED_VALIDATION_EVALUATION
            self._active_evaluations[evaluation_id.evaluation_ordinal] = evaluation
        return evaluation

    def fail_observation(self, failure: BaseException, *, phase: str) -> None:
        if not isinstance(failure, BaseException):
            failure = TypeError("validation failure must be an exception")
        record = _failure_record(failure, phase)
        with self._lock:
            self._terminate_locked(record)
        return None

    def _build_record(
        self,
        *,
        evaluation_id: EvaluationId,
        context: ValidationInputContext,
        stage_ordinal: int,
        stage: ValidationStageBinding,
        state_before_digest: str,
        state_after_digest: str,
        stage_outcome: str,
        output_payload: Mapping[str, object],
        final_decision: str | None,
        final_reason: str | None,
        trace_sequence: int,
    ) -> tuple[ObservationEnvelope, bytes]:
        envelope = ObservationEnvelope.create(
            schema_version=OBSERVATION_SCHEMA_VERSION,
            evaluation_id=evaluation_id,
            stage_ordinal=stage_ordinal,
            component_kind=stage.component_kind,
            component_id=stage.component_id,
            component_version=stage.component_version,
            implementation_digest=stage.implementation_digest,
            configuration_digest=stage.configuration_digest,
            input_digest=context.input_digest,
            output_payload_schema_version=stage.output_payload_schema_version,
            output_payload=output_payload,
            state_before_projection_digest=state_before_digest,
            state_after_projection_digest=state_after_digest,
            stage_outcome=stage_outcome,
            final_decision=final_decision,
            final_reason=final_reason,
            causation_id=context.causation_id,
            trace_sequence=trace_sequence,
        )
        return envelope, envelope.canonical_bytes

    def _commit_evaluation(
        self,
        evaluation_ordinal: int,
        evaluation: object,
        records: tuple[tuple[ObservationEnvelope, bytes], ...],
    ) -> None:
        with self._lock:
            if self._failure is not None or self._closed:
                return None
            self._reject_actor_operation_during_drain_locked("commit evaluation")
            if type(evaluation_ordinal) is not int:
                raise TypeError("evaluation_ordinal must be an exact integer")
            if self._active_evaluations.get(evaluation_ordinal) is not evaluation:
                self._terminate_locked(
                    _failure_record(
                        RuntimeError("evaluation was not issued by this session"),
                        "evaluation commit authority",
                    )
                )
                return None
            if type(records) is not tuple or len(records) != len(self._binding.stages):
                raise ValueError("evaluation batch must contain every declared stage")
            if (
                evaluation_ordinal < self._next_commit_ordinal
                or evaluation_ordinal in self._completed_batches
            ):
                raise RuntimeError("evaluation batch was already committed")
            self._completed_batches[evaluation_ordinal] = records
            while self._next_commit_ordinal in self._completed_batches:
                batch = self._completed_batches.pop(self._next_commit_ordinal)
                for envelope, canonical in batch:
                    self._pending_records.append((envelope, canonical))
                self._next_commit_ordinal += 1
            del self._active_evaluations[evaluation_ordinal]
        return None

    def _abort_evaluation(
        self,
        evaluation_ordinal: int,
        evaluation: object,
        reason: str,
    ) -> None:
        with self._lock:
            self._reject_actor_operation_during_drain_locked("abort evaluation")
            if self._failure is not None or self._closed:
                return None
            if (
                type(evaluation_ordinal) is not int
                or self._active_evaluations.get(evaluation_ordinal) is not evaluation
            ):
                self._terminate_locked(
                    _failure_record(
                        RuntimeError("evaluation was not issued by this session"),
                        "evaluation abort authority",
                    )
                )
                return None
            if type(reason) is not str or not reason:
                reason = "evaluation aborted without a valid reason"
            self._terminate_locked(
                _failure_record(
                    RuntimeError(f"evaluation aborted: {reason}"),
                    "evaluation lifecycle",
                )
            )
        return None

    def envelopes(self) -> tuple[ObservationEnvelope, ...]:
        with self._lock:
            return tuple(envelope for envelope, _ in self._pending_records)

    def canonical_snapshot(self) -> tuple[bytes, ...]:
        with self._lock:
            return tuple(canonical for _, canonical in self._pending_records)

    def _terminate_locked(self, record: _FailureRecord) -> None:
        if self._failure is None:
            self._failure = record
        if self._input_scope is not None:
            self._input_scope._cancelled = True
            self._input_scope = None
        self._active_evaluations.clear()
        self._completed_batches.clear()
        self._pending_records.clear()
        self._observer = None

    def assert_quiescent(self) -> None:
        with self._lock:
            if self._active_evaluations:
                ordinals = ",".join(
                    str(item) for item in sorted(self._active_evaluations)
                )
                raise RuntimeError(f"unfinished evaluation ordinals: {ordinals}")
            if self._input_scope is not None:
                raise RuntimeError("an unconsumed input context is pending")
            if self._completed_batches:
                raise RuntimeError(
                    "completed evaluations are blocked by a missing ordinal"
                )
            if self._pending_records:
                raise RuntimeError("undrained validation records remain")
            if self._draining:
                raise RuntimeError("validation drain is active")
        return None

    def close(self) -> None:
        with self._lock:
            if self._failure is not None or self._closed:
                return None
            issue = None
            if self._active_evaluations:
                issue = "unfinished evaluation remains at session close"
            elif self._input_scope is not None:
                issue = "unconsumed input context remains at session close"
            elif self._completed_batches:
                issue = "completed evaluation batch is blocked at session close"
            elif self._draining:
                issue = "validation drain is active at session close"
            elif self._pending_records:
                issue = "undrained validation records remain at session close"
            if issue is not None:
                self._terminate_locked(
                    _failure_record(RuntimeError(issue), "session close")
                )
                return None
            self._closed = True
            self._observer = None
        return None

    def drain(self) -> None:
        if not self._drain_lock.acquire(blocking=False):
            self.fail_observation(
                RuntimeError("validation drain is not reentrant"),
                phase="trace sink",
            )
            return None
        try:
            return self._drain_once()
        finally:
            self._drain_lock.release()

    def _drain_once(self) -> None:
        with self._lock:
            if self._failure is not None or self._closed:
                return None
            if self._draining:
                self._terminate_locked(
                    _failure_record(
                        RuntimeError("validation drain is not reentrant"),
                        "trace sink",
                    )
                )
                return None
            if self._active_evaluations or self._completed_batches:
                self._terminate_locked(
                    _failure_record(
                        RuntimeError("cannot drain with an unfinished evaluation"),
                        "evaluation lifecycle",
                    )
                )
                return None
            if self._input_scope is not None:
                self._terminate_locked(
                    _failure_record(
                        RuntimeError("cannot drain with an unconsumed input context"),
                        "input context lifecycle",
                    )
                )
                return None
            if not self._pending_records:
                return None
            observer = self._observer
            if observer is None:
                self._terminate_locked(
                    _failure_record(
                        RuntimeError("validation observer is not configured"),
                        "trace sink",
                    )
                )
                return None
            records = tuple(self._pending_records)
            self._draining = True

        delivered = 0
        try:
            for _, canonical in records:
                with self._lock:
                    if self._failure is not None or self._closed:
                        break
                raw = json.loads(canonical.decode("utf-8"))
                result = observer.observe(ObservationEnvelope.from_dict(raw))
                if inspect.isawaitable(result):
                    close = getattr(result, "close", None)
                    if callable(close):
                        try:
                            close()
                        except BaseException:
                            pass
                    raise TypeError("validation observer returned an awaitable")
                if result is not None:
                    raise TypeError("validation observer returned a value")
                with self._lock:
                    if self._failure is not None or self._closed:
                        break
                delivered += 1
        except BaseException as exc:
            self.fail_observation(exc, phase="trace sink")
        finally:
            with self._lock:
                if self._failure is None and delivered:
                    del self._pending_records[:delivered]
                self._draining = False
        return None

    def raise_if_failed(self) -> None:
        with self._lock:
            failure = self._failure
        if failure is not None:
            raise ValidationObserverFailure(failure) from None
        return None


class ValidationEvaluation:
    """Ordered, non-returning emitter for one actor evaluation."""

    __slots__ = (
        "_aborted",
        "_context",
        "_evaluation_id",
        "_finished",
        "_lock",
        "_next_stage",
        "_records",
        "_session",
        "_state_digest",
        "_stages",
        "_trace_sequence_start",
    )

    def __init__(
        self,
        *,
        session: ValidationObserverSession,
        evaluation_id: EvaluationId,
        context: ValidationInputContext,
        stages: tuple[ValidationStageBinding, ...],
        initial_state_digest: str,
        trace_sequence_start: int,
    ) -> None:
        self._session = session
        self._evaluation_id = evaluation_id
        self._context = context
        self._stages = stages
        self._state_digest = initial_state_digest
        self._next_stage = 0
        self._finished = False
        self._aborted = False
        self._records: list[tuple[ObservationEnvelope, bytes]] = []
        self._trace_sequence_start = trace_sequence_start
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        with self._lock:
            if self._finished or self._aborted:
                return False
        return self._session._evaluation_recording_enabled(
            self._evaluation_id.evaluation_ordinal,
            self,
        )

    def fail(self, failure: BaseException, *, phase: str = "actor observation") -> None:
        with self._lock:
            if self._aborted:
                return None
            self._aborted = True
            self._finished = True
        self._session.fail_observation(failure, phase=phase)
        return None

    def abort(self, reason: str) -> None:
        self._session._reject_actor_operation_during_drain("abort evaluation")
        with self._lock:
            if self._finished or self._aborted:
                return None
            if not self._session._authorize_evaluation(
                self._evaluation_id.evaluation_ordinal,
                self,
                operation="abort",
            ):
                self._aborted = True
                self._finished = True
                return None
            self._aborted = True
            self._finished = True
        self._session._abort_evaluation(
            self._evaluation_id.evaluation_ordinal,
            self,
            reason,
        )
        return None

    def emit(
        self,
        component_id: str,
        *,
        stage_outcome: str,
        output_payload: Mapping[str, object],
        state_after_projection: Mapping[str, object],
    ) -> None:
        failure = None
        with self._lock:
            if self._aborted or not self._session._authorize_evaluation(
                self._evaluation_id.evaluation_ordinal,
                self,
                operation="emit",
            ):
                self._aborted = True
                self._finished = True
                return None
            try:
                if self._finished:
                    raise RuntimeError("evaluation is already finished")
                if self._next_stage >= len(self._stages) - 1:
                    raise ValueError(
                        "non-final stage emitted after declared stage order"
                    )
                expected = self._stages[self._next_stage]
                if (
                    type(component_id) is not str
                    or component_id != expected.component_id
                ):
                    raise ValueError("stage emitted out of order")
                after_digest = _projection_digest(state_after_projection)
                self._records.append(
                    self._session._build_record(
                        evaluation_id=self._evaluation_id,
                        context=self._context,
                        stage_ordinal=self._next_stage,
                        stage=expected,
                        state_before_digest=self._state_digest,
                        state_after_digest=after_digest,
                        stage_outcome=stage_outcome,
                        output_payload=output_payload,
                        final_decision=None,
                        final_reason=None,
                        trace_sequence=self._trace_sequence_start + self._next_stage,
                    )
                )
                self._state_digest = after_digest
                self._next_stage += 1
            except BaseException as error:
                self._aborted = True
                self._finished = True
                failure = error
        if failure is not None:
            self._session.fail_observation(failure, phase="actor stage record")
        return None

    def finish(
        self,
        *,
        decision: str,
        reason: str,
        state_after_projection: Mapping[str, object],
        stage_outcome: str | None = None,
        output_payload: Mapping[str, object] | None = None,
    ) -> None:
        failure = None
        records = None
        with self._lock:
            if self._aborted or not self._session._authorize_evaluation(
                self._evaluation_id.evaluation_ordinal,
                self,
                operation="finish",
            ):
                self._aborted = True
                self._finished = True
                return None
            try:
                if self._finished:
                    raise RuntimeError("evaluation is already finished")
                _required_text(decision, "decision")
                _required_text(reason, "reason")
                after_digest = _projection_digest(state_after_projection)
                fatal_stage_pending = decision == "ERROR"
                while self._next_stage < len(self._stages) - 1:
                    stage = self._stages[self._next_stage]
                    filler_outcome = (
                        "ERROR" if fatal_stage_pending else "NOT_APPLICABLE"
                    )
                    filler_reason = (
                        "evaluation_failed_at_stage"
                        if fatal_stage_pending
                        else "prior_stage_terminated_evaluation"
                    )
                    self._records.append(
                        self._session._build_record(
                            evaluation_id=self._evaluation_id,
                            context=self._context,
                            stage_ordinal=self._next_stage,
                            stage=stage,
                            state_before_digest=self._state_digest,
                            state_after_digest=self._state_digest,
                            stage_outcome=filler_outcome,
                            output_payload={"reason": filler_reason},
                            final_decision=None,
                            final_reason=None,
                            trace_sequence=(
                                self._trace_sequence_start + self._next_stage
                            ),
                        )
                    )
                    fatal_stage_pending = False
                    self._next_stage += 1
                final = self._stages[self._next_stage]
                outcome = stage_outcome
                if outcome is None:
                    if decision == "ERROR":
                        outcome = "ERROR"
                    else:
                        outcome = "PASS"
                self._records.append(
                    self._session._build_record(
                        evaluation_id=self._evaluation_id,
                        context=self._context,
                        stage_ordinal=self._next_stage,
                        stage=final,
                        state_before_digest=self._state_digest,
                        state_after_digest=after_digest,
                        stage_outcome=outcome,
                        output_payload=(
                            {} if output_payload is None else output_payload
                        ),
                        final_decision=decision,
                        final_reason=reason,
                        trace_sequence=self._trace_sequence_start + self._next_stage,
                    )
                )
                self._state_digest = after_digest
                self._next_stage += 1
                self._finished = True
                records = tuple(self._records)
            except BaseException as error:
                self._aborted = True
                self._finished = True
                failure = error
        if failure is not None:
            self._session.fail_observation(failure, phase="actor final record")
            return None
        try:
            self._session._commit_evaluation(
                self._evaluation_id.evaluation_ordinal,
                self,
                records,
            )
        except BaseException as error:
            self._session.fail_observation(error, phase="evaluation commit")
        return None


class _DisabledValidationEvaluation:
    __slots__ = ()
    enabled = False

    def emit(
        self,
        component_id: str,
        *,
        stage_outcome: str,
        output_payload: Mapping[str, object],
        state_after_projection: Mapping[str, object],
    ) -> None:
        del component_id, stage_outcome, output_payload, state_after_projection
        return None

    def finish(
        self,
        *,
        decision: str,
        reason: str,
        state_after_projection: Mapping[str, object],
        stage_outcome: str | None = None,
        output_payload: Mapping[str, object] | None = None,
    ) -> None:
        del decision, reason, state_after_projection, stage_outcome, output_payload
        return None

    def fail(self, failure: BaseException, *, phase: str = "actor observation") -> None:
        del failure, phase
        return None

    def abort(self, reason: str) -> None:
        del reason
        return None


DISABLED_VALIDATION_EVALUATION = _DisabledValidationEvaluation()
ValidationStageEnvelope = ObservationEnvelope


__all__ = (
    "DISABLED_VALIDATION_EVALUATION",
    "EvaluationId",
    "NO_OP_VALIDATION_OBSERVER",
    "NoOpValidationObserver",
    "OBSERVATION_SCHEMA_VERSION",
    "ObservationEnvelope",
    "ValidationEvaluation",
    "ValidationInputContext",
    "ValidationInputScope",
    "ValidationObservationBinding",
    "ValidationObserver",
    "ValidationObserverFailure",
    "ValidationObserverSession",
    "ValidationStageBinding",
    "ValidationStageEnvelope",
    "canonical_float_hex",
    "canonical_json_bytes",
)
