"""Behavior-neutral observation contract for the deployed S11 comparison."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
OBSERVER_PY = ROOT / "strategies/shared/validation_observer.py"
S11_PY = ROOT / "strategies/S11/S11_ns4dca_Binance/Newstrategy4dcaCTL_NT.py"
ACCEPTED_OBSERVER_SHA256 = (
    "cdd6b68feb1d0d8a3c71c4109d4731d9791cfbd5190f543745aca267e42afc1c"
)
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
STAGE_KINDS = {
    "operator_pause": "readiness",
    "warmup": "readiness",
    "indicators_5m": "indicator",
    "indicators_1h": "indicator",
    "entry_signals": "signal",
    "signal_priority": "signal",
    "sizing": "sizing",
    "entry_decision": "decision",
}


def _load_observer_module():
    return importlib.import_module("strategies.shared.validation_observer")


def _load_s11_module(name: str):
    stub = types.ModuleType("strategies._binance_error_classifier")
    stub.notify_rejection = lambda *_args, **_kwargs: None
    sys.modules["strategies._binance_error_classifier"] = stub
    spec = importlib.util.spec_from_file_location(name, S11_PY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _session(observer_module):
    stages = tuple(
        observer_module.ValidationStageBinding(
            component_kind=STAGE_KINDS.get(component_id, "gate"),
            component_id=component_id,
            component_version="v1",
            implementation_digest=SHA_A,
            configuration_digest=SHA_B,
            output_payload_schema_version=f"fixture-{component_id.replace('_', '-')}/v1",
        )
        for component_id in EXPECTED_ENTRY_STAGES
    )
    session = observer_module.ValidationObserverSession(
        binding=observer_module.ValidationObservationBinding(stages=stages),
        strategy_instance_id="deployed-comparison-fixture",
    )
    session.set_input_context(
        observer_module.ValidationInputContext(
            input_total_order_key=("1700000000000000000", "1", "ASSET.VENUE", "0"),
            causation_id="input:fixture",
            input_digest=SHA_C,
        )
    )
    return session


def _build_strategy(module, monkeypatch):
    monkeypatch.setattr(module, "WARMUP_BARS", 1)
    monkeypatch.setattr(module, "LIQUIDITY_LOOKBACK_BARS", 1)
    monkeypatch.setattr(module, "STAKE_AMOUNT", 10.0)
    monkeypatch.setattr(module, "LIQUIDITY_MULTIPLE_CTL", 1.0)
    monkeypatch.setattr(module, "PARAMS", {})
    monkeypatch.setattr(module, "_SIGNAL_PRIORITY", {"primary": 1})

    strategy_class = module.Newstrategy4dcaCTL_NTStrategy
    strategy = strategy_class.__new__(strategy_class)
    strategy._cfg = SimpleNamespace(
        g1_enabled=False,
        g9_enabled=False,
        volume_lookback_days=1,
        min_daily_notional_usdt=1.0,
        nui_strategy_id="deployed-comparison-fixture",
        dry_run=True,
        max_open_trades=10,
    )
    strategy._nui_client = None
    strategy._bars_processed = 17
    strategy._close_buffers = {"ASSET": [10.0]}
    strategy._volume_buffers = {"ASSET": [2.0]}
    strategy._ts_ns_buffers = {"ASSET": [1_700_000_000_000_000_000]}
    strategy._1h_close_buffers = {"ASSET": [1.0, 2.0]}
    strategy._btc_g1_bull = True
    strategy._btc_ema200_bull = True
    strategy._btc_ema200_slope_pos = True
    strategy._equity = 400.0
    strategy._open_positions = {}
    strategy._pending_entries = {}
    strategy._pending_exits = {}
    strategy._recovery_complete = True
    strategy._instrument_ids = {}
    strategy._orders = []

    calls = {"indicators_5m": 0, "indicators_1h": 0, "signals": 0, "open": 0}

    def indicators(_symbol):
        calls["indicators_5m"] += 1
        return {
            "close": module.np.array([10.0]),
            "volume": module.np.array([2.0]),
        }

    def one_hour(_symbol, count, **kwargs):
        calls["indicators_1h"] += 1
        metadata = kwargs.get("_validation_metadata")
        if metadata is not None:
            metadata.update(
                {
                    "mode": "computed",
                    "last_values": {"roc_1h": float(5.0).hex()},
                }
            )
        return {"roc_1h": module.np.full(count, 5.0)}

    def signals(_five, _hour, _params):
        calls["signals"] += 1
        return {
            "entry": module.np.array([True], dtype=bool),
            "primary": module.np.array([True], dtype=bool),
        }

    def open_position(symbol, price, tag, *, observation=None):
        calls["open"] += 1
        strategy._orders.append((symbol, float(price), tag))
        if observation is None:
            return None
        for component_id in (
            "recovery",
            "execution_path",
            "instrument_resolution",
            "sizing",
            "precision",
            "minimum_quantity",
            "minimum_notional",
        ):
            observation.emit(
                component_id,
                stage_outcome="PASS",
                output_payload={"fixture": True},
                state_after_projection=strategy._validation_state_projection(symbol),
            )
        observation.finish(
            decision="ORDER_SUBMITTED",
            reason="fixture_submitted",
            output_payload={"selected_tag": tag},
            state_after_projection=strategy._validation_state_projection(symbol),
        )

    strategy._get_5m_indicators = indicators
    strategy._compute_1h_scalars_expanded = one_hour
    strategy._open_position = open_position
    monkeypatch.setattr(module, "compute_entry_signals", signals)
    return strategy, calls


def test_shared_observer_matches_independently_accepted_bytes() -> None:
    assert OBSERVER_PY.is_file()
    assert hashlib.sha256(OBSERVER_PY.read_bytes()).hexdigest() == (
        ACCEPTED_OBSERVER_SHA256
    )


def test_enabled_observer_is_behavior_neutral_and_emits_complete_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observer_module = _load_observer_module()
    module = _load_s11_module("deployed_delta_observer_fixture")

    disabled, disabled_calls = _build_strategy(module, monkeypatch)
    disabled._check_entry("ASSET")
    disabled_projection = (
        dict(disabled_calls),
        tuple(disabled._orders),
        disabled._bars_processed,
        disabled._equity,
    )

    enabled, enabled_calls = _build_strategy(module, monkeypatch)
    session = _session(observer_module)
    enabled.set_validation_observer(session)
    enabled._check_entry("ASSET")
    enabled_projection = (
        dict(enabled_calls),
        tuple(enabled._orders),
        enabled._bars_processed,
        enabled._equity,
    )

    assert enabled_projection == disabled_projection
    records = session.envelopes()
    assert tuple(item.component_id for item in records) == EXPECTED_ENTRY_STAGES
    assert tuple(item.stage_ordinal for item in records) == tuple(
        range(len(EXPECTED_ENTRY_STAGES))
    )
    assert records[-1].final_decision == "ORDER_SUBMITTED"
    assert records[-1].final_reason == "fixture_submitted"


def test_observation_is_default_disabled_and_adds_no_actor_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_s11_module("deployed_delta_default_disabled")
    strategy, _calls = _build_strategy(module, monkeypatch)
    before = set(strategy.__dict__)

    strategy._check_entry("ASSET")

    assert set(strategy.__dict__) == before
    assert not hasattr(strategy, "_validation_observer_session")
