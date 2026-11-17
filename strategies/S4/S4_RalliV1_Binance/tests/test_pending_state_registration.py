"""Phase 3c — SL-08 Phase-3b pending-state registration at submit sites.

Mirrors strategies/S5/.../tests/test_pending_state_registration.py with
SL-08 class names. S4EntryMetadata already has entry_price; adds direction
and entry_time_ns for L2 _resolve_close_pnl / handle_exit_fill compat.

Per SLBT plan §5.1 + STRATEGY_DEVELOPMENT_GUIDE.md §5.
"""
from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from strategies.S4.S4_RalliV1_Binance.core.config import S4EntryMetadata
from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy


# ---------------------------------------------------------------------------
# S4EntryMetadata schema — Phase 3b augmentation
# ---------------------------------------------------------------------------

def test_s4_entry_metadata_has_direction_field():
    """L2 _resolve_close_pnl reads meta.direction directly. SL-08 is
    long-only futures so default must be 'long'."""
    meta = S4EntryMetadata()
    assert hasattr(meta, "direction"), (
        "S4EntryMetadata must have a 'direction' field so L2 "
        "_resolve_close_pnl doesn't AttributeError on exit fills."
    )
    assert meta.direction == "long", (
        "SL-08 is long-only futures; default direction must be 'long'"
    )


def test_s4_entry_metadata_has_entry_price_field():
    """L2 fill_handlers reads meta.entry_price directly."""
    meta = S4EntryMetadata()
    assert hasattr(meta, "entry_price")
    assert isinstance(meta.entry_price, float)


def test_s4_entry_metadata_has_entry_time_ns_field():
    """L2 handle_exit_fill reads getattr(meta, 'entry_time_ns', 0)."""
    meta = S4EntryMetadata()
    assert hasattr(meta, "entry_time_ns"), (
        "S4EntryMetadata must have 'entry_time_ns' so log_trade_close "
        "writes the correct entry timestamp."
    )
    assert isinstance(meta.entry_time_ns, int)


def test_s4_entry_metadata_to_dict_includes_all_fields():
    """to_dict() must include direction and entry_time_ns."""
    meta = S4EntryMetadata(
        entry_tag="A1",
        entry_price=99.5,
        size_usdt=1_000.0,
        entry_bar_count=42,
        direction="long",
        entry_time_ns=1_700_000_000_000_000_000,
    )
    d = meta.to_dict()
    assert d["direction"] == "long"
    assert d["entry_time_ns"] == 1_700_000_000_000_000_000


def test_s4_entry_metadata_from_dict_restores_new_fields():
    """Round-trip: from_dict restores direction and entry_time_ns."""
    d = {
        "entry_tag": "B2",
        "entry_price": 99.5,
        "size_usdt": 1_000.0,
        "entry_bar_count": 42,
        "direction": "long",
        "entry_time_ns": 1_700_000_000_000_000_000,
    }
    meta = S4EntryMetadata.from_dict(d)
    assert meta.direction == "long"
    assert meta.entry_time_ns == 1_700_000_000_000_000_000


def test_s4_entry_metadata_from_dict_back_compat_for_missing_fields():
    """Pre-Phase-3b on_save state missing new fields must still restore."""
    old_state = {
        "entry_tag": "legacy",
        "entry_price": 50.0,
        "size_usdt": 500.0,
        "entry_bar_count": 10,
    }
    meta = S4EntryMetadata.from_dict(old_state)
    assert meta.entry_tag == "legacy"
    assert meta.direction == "long", "default applied for legacy state"
    assert meta.entry_time_ns == 0


# ---------------------------------------------------------------------------
# _open_position wiring — register_pending_entry before submit_order
# ---------------------------------------------------------------------------

def test_open_position_source_calls_register_pending_entry():
    src = inspect.getsource(RalliV1_NTStrategy._open_position)
    assert "register_pending_entry" in src, (
        "Phase 3b: _open_position must call self.register_pending_entry("
        "coid, meta) BEFORE self.submit_order(...)."
    )


def test_open_position_source_registers_before_submit():
    src = inspect.getsource(RalliV1_NTStrategy._open_position)
    reg_idx = src.find("register_pending_entry")
    sub_idx = src.find("submit_order")
    assert reg_idx != -1, "register_pending_entry call missing"
    assert sub_idx != -1, "submit_order call missing"
    assert reg_idx < sub_idx, (
        "register_pending_entry MUST appear before submit_order in source"
    )


def test_open_position_source_constructs_metadata_with_l2_fields():
    src = inspect.getsource(RalliV1_NTStrategy._open_position)
    assert "direction=" in src or '"direction"' in src, (
        "_open_position must build S4EntryMetadata with direction= kwarg"
    )
    assert "entry_time_ns=" in src or "entry_time_ns =" in src, (
        "_open_position must set entry_time_ns on the pending metadata"
    )


# ---------------------------------------------------------------------------
# _close_position wiring — explicit reduce_only market order
# ---------------------------------------------------------------------------

def test_close_position_source_calls_register_pending_exit():
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    assert "register_pending_exit" in src, (
        "Phase 3b: _close_position must call self.register_pending_exit("
        "coid, symbol) BEFORE self.submit_order(...)."
    )


def test_close_position_source_uses_explicit_reduce_only_market_order():
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    assert "order_factory.market" in src, (
        "Phase 3b: _close_position must use self.order_factory.market(..., "
        "reduce_only=True) to get the coid for register_pending_exit."
    )
    assert "reduce_only=True" in src, (
        "perp futures close: reduce_only=True is mandatory"
    )


def test_close_position_source_no_longer_calls_nt_close_position_helper():
    """The NT self.close_position(position) helper is replaced."""
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    assert "self.close_position(" not in src, (
        "Phase 3b: _close_position must NOT call NT helper self.close_position("
        "). It's replaced by order_factory.market(reduce_only=True)."
    )


def test_close_position_source_registers_pending_exit_before_submit():
    src = inspect.getsource(RalliV1_NTStrategy._close_position)
    reg_idx = src.find("register_pending_exit")
    sub_idx = src.find("submit_order")
    if reg_idx == -1 or sub_idx == -1:
        pytest.skip("Wiring not yet present; covered by other tests")
    assert reg_idx < sub_idx, (
        "register_pending_exit MUST appear before submit_order in source"
    )


# ---------------------------------------------------------------------------
# P7-E (2026-06-05) — _on_entry_rejected state restoration hook
# ---------------------------------------------------------------------------


def test_s4_entry_metadata_has_canon_field():
    """P7-E: canon field is required so _on_entry_rejected can identify
    which _states[canon] to reset on rejection."""
    meta = S4EntryMetadata()
    assert hasattr(meta, "canon"), (
        "S4EntryMetadata must have a 'canon' field so P7-E "
        "_on_entry_rejected can identify the affected _states entry."
    )
    assert meta.canon == "", (
        "default canon must be '' so legacy deserialised metadata is "
        "still valid; the hook skips on empty canon."
    )


def test_s4_entry_metadata_from_dict_back_compat_for_missing_canon():
    """Pre-P7-E on_save state missing canon must still restore (canon='')."""
    old_state = {
        "entry_tag": "legacy",
        "entry_price": 50.0,
        "size_usdt": 500.0,
        "entry_bar_count": 10,
        "direction": "long",
        "entry_time_ns": 1_700_000_000_000_000_000,
    }
    meta = S4EntryMetadata.from_dict(old_state)
    assert meta.canon == ""


def test_open_position_source_passes_canon_to_metadata():
    """P7-E AST guard: _open_position must include canon=canon in the
    S4EntryMetadata(...) constructor call so the rejection hook can find
    the state to reset."""
    src = inspect.getsource(RalliV1_NTStrategy._open_position)
    assert "S4EntryMetadata(" in src
    assert "canon=canon" in src, (
        "P7-E: _open_position must pass canon=canon when constructing "
        "S4EntryMetadata; otherwise _on_entry_rejected cannot identify "
        "the state to reset."
    )


# ── Behavioural tests of the _on_entry_rejected hook ─────────────────────────


from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import _SymState


class _FakeS4:
    """Minimal stub for invoking RalliV1_NTStrategy._on_entry_rejected
    without booting the full Strategy machinery. Only the attributes the
    hook reads are populated."""

    def __init__(self):
        self._pending_entry_ctx = {}
        self._states = {}


def _make_populated_state(entry_price=100.0, entry_tag="A1",
                         entry_bar_count=10, position_id="S4-BTC-1-LONG",
                         entry_sequence=1):
    """Build a _SymState in the post-_open_position state (pre-fill)."""
    st = _SymState()
    st.entry_price = entry_price
    st.entry_tag = entry_tag
    st.entry_bar_count = entry_bar_count
    st.position_id = position_id
    st.entry_sequence = entry_sequence
    return st


def test_on_entry_rejected_resets_state_fields_to_pre_open():
    """P7-E behavioural: hook resets entry_price, entry_tag, entry_bar_count,
    and position_id back to pre-_open_position values. entry_sequence stays
    monotonic per operator decision 2026-06-05 (don't decrement)."""
    fake = _FakeS4()
    fake._states["BTC"] = _make_populated_state(entry_sequence=5)
    fake._pending_entry_ctx["coid-123"] = S4EntryMetadata(
        canon="BTC", entry_price=100.0, entry_tag="A1",
    )

    RalliV1_NTStrategy._on_entry_rejected(fake, "coid-123")

    st = fake._states["BTC"]
    assert st.entry_price is None
    assert st.entry_tag == ""
    assert st.entry_bar_count == 0
    assert st.position_id is None
    # entry_sequence stays MONOTONIC.
    assert st.entry_sequence == 5, (
        "P7-E operator decision 2026-06-05: entry_sequence must NOT "
        "decrement to avoid late-fill position_id collision"
    )


def test_on_entry_rejected_logs_forensic_message():
    """Operator-visible log line records the wasted sequence number so
    grep can surface high-rejection-rate symbols."""
    fake = _FakeS4()
    fake._states["BTC"] = _make_populated_state(entry_sequence=3)
    fake._pending_entry_ctx["coid-x"] = S4EntryMetadata(
        canon="BTC", entry_price=99.0, entry_tag="A2",
    )

    # The hook uses the module-level `log`, not self.log. Capture via the
    # method's logger by patching the module attribute.
    from strategies.S4.S4_RalliV1_Binance import RalliV1_NT as ralli_module
    captured = []
    original_log_info = ralli_module.log.info

    def capture(msg, *args, **kwargs):
        captured.append(msg % args if args else msg)
        return original_log_info(msg, *args, **kwargs)

    ralli_module.log.info = capture
    try:
        RalliV1_NTStrategy._on_entry_rejected(fake, "coid-x")
    finally:
        ralli_module.log.info = original_log_info

    p7e_logs = [m for m in captured if "[P7-E]" in m]
    assert p7e_logs, f"expected a [P7-E] log; captured {captured!r}"
    # R1-L2: tighten — exact substring confirming the wasted-sequence
    # narrative. Previous `"3" in p7e_logs[0]` matched accidentally if
    # any field happened to contain "3".
    assert "entry_sequence 3 stays monotonic" in p7e_logs[0], (
        f"forensic log must record the preserved entry_sequence number; "
        f"got: {p7e_logs[0]!r}"
    )


def test_on_entry_rejected_idempotent_when_state_already_clean():
    """Re-entering the hook (e.g. duplicate event delivery) must be a
    no-op when entry_price is already None."""
    fake = _FakeS4()
    st = _make_populated_state(entry_sequence=2)
    st.entry_price = None  # already cleaned
    st.entry_tag = ""
    st.position_id = None
    fake._states["BTC"] = st
    fake._pending_entry_ctx["coid-x"] = S4EntryMetadata(canon="BTC")

    # Must not raise; must not flip entry_sequence.
    RalliV1_NTStrategy._on_entry_rejected(fake, "coid-x")

    assert fake._states["BTC"].entry_sequence == 2
    assert fake._states["BTC"].entry_price is None


def test_on_entry_rejected_silent_skip_when_meta_missing():
    """coid not in _pending_entry_ctx (exit-coid or unknown order) must
    be a silent no-op — no AttributeError, no _states mutation."""
    fake = _FakeS4()
    fake._states["BTC"] = _make_populated_state(entry_sequence=4)

    RalliV1_NTStrategy._on_entry_rejected(fake, "unknown-coid")

    # _states untouched.
    assert fake._states["BTC"].entry_price is not None
    assert fake._states["BTC"].entry_sequence == 4


def test_on_entry_rejected_warns_and_skips_when_canon_unset(caplog):
    """Legacy meta without canon (canon='') must NOT crash; the hook
    skips state restoration but emits a one-shot WARN so operators see
    the gap. Per R1-M1 + R2-M2 (2026-06-05) the WARN dedupes per
    strategy lifetime — repeated rejections produce a single line."""
    import logging
    fake = _FakeS4()
    fake._states["BTC"] = _make_populated_state(entry_sequence=4)
    fake._pending_entry_ctx["coid-legacy"] = S4EntryMetadata(canon="")

    with caplog.at_level(logging.WARNING):
        RalliV1_NTStrategy._on_entry_rejected(fake, "coid-legacy")

    # State untouched (canon-empty → can't identify _states entry).
    assert fake._states["BTC"].entry_price is not None
    assert fake._states["BTC"].entry_sequence == 4
    # R1-M1: operator-visible WARN tagged [P7-E] + identifies the gap.
    p7e_warns = [
        rec for rec in caplog.records
        if "[P7-E]" in rec.getMessage()
        and "no canon field" in rec.getMessage()
    ]
    assert p7e_warns, (
        f"R1-M1 contract: canon-empty meta must emit a [P7-E] WARN; "
        f"captured {[r.getMessage() for r in caplog.records]!r}"
    )


def test_on_entry_rejected_canon_empty_warn_dedupes_per_strategy_lifetime(
    caplog
):
    """R2-M2: repeated canon-empty rejections produce ONE WARN per
    strategy instance, not one per attempt."""
    import logging
    fake = _FakeS4()
    fake._states["BTC"] = _make_populated_state(entry_sequence=4)

    with caplog.at_level(logging.WARNING):
        for i in range(3):
            coid = f"coid-legacy-{i}"
            fake._pending_entry_ctx[coid] = S4EntryMetadata(canon="")
            RalliV1_NTStrategy._on_entry_rejected(fake, coid)

    canon_warns = [
        rec for rec in caplog.records
        if "no canon field" in rec.getMessage()
    ]
    assert len(canon_warns) == 1, (
        f"R2-M2 contract: canon-empty WARN must dedup; got "
        f"{len(canon_warns)} ({[r.getMessage() for r in canon_warns]!r})"
    )


def test_on_entry_rejected_silent_skip_when_canon_not_in_states():
    """canon is set but _states[canon] doesn't exist (race: state torn
    down before hook runs). Silent no-op."""
    fake = _FakeS4()
    # _states["BTC"] missing intentionally.
    fake._pending_entry_ctx["coid-x"] = S4EntryMetadata(canon="BTC")

    # Must not raise.
    RalliV1_NTStrategy._on_entry_rejected(fake, "coid-x")

    assert "BTC" not in fake._states


def test_s4_real_enforce_reservation_refusal_reads_one_authority_and_keeps_state(
    monkeypatch,
):
    from strategies.S4.S4_RalliV1_Binance import RalliV1_NT as module
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        bind_fixed_capital_entry_authority,
        configure_strategy_capital_runtime,
    )
    from strategies.shared.capital_policy import parse_capital_policy

    policy = parse_capital_policy(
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
    )
    snapshot = {
        "pool_key": "binance_usdtm_futures",
        "epoch_id": "00000000-0000-0000-0000-000000000001",
        "epoch_state": "ACTIVE",
        "pool_eligibility": "ELIGIBLE",
        "allocation_version": 3,
        "allocation_config_hash": "allocation-hash",
        "activation_state": "ACTIVE",
        "allocation_pct": Decimal("10"),
        "opening_allocation": Decimal("100"),
        "approved_capital_transfers": Decimal("0"),
        "frozen_allocated_budget": Decimal("100"),
        "allocation_basis": "FIXED_AMOUNT",
        "capital_adjustment_version": 0,
        "capital_adjustment_hash": "adjustment-hash",
        "realized_wallet": Decimal("107.25"),
        "held_quantity": Decimal("7"),
        "committed_quantity": Decimal("3"),
        "physical_headroom": Decimal("97.25"),
        "max_deployable": Decimal("97.25"),
        "source_fresh_at": datetime.now(timezone.utc) - timedelta(seconds=5),
        "block_reason": None,
    }

    class RefusalClient:
        def __init__(self):
            self.events = []

        def read_strategy_capital_snapshot(self, *, pool):
            self.events.append(("snapshot", pool))
            return snapshot

        def record_strategy_entry_intent(self, **kwargs):
            self.events.append(("intent", kwargs))
            return True

        def prepare_strategy_capital_reservation(self, **kwargs):
            self.events.append(("prepare", kwargs))
            return None

    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=policy,
        )
        client = RefusalClient()
        instrument_id = SimpleNamespace(
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
        )
        state = SimpleNamespace(
            instrument_id=instrument_id,
            entry_price=None,
            entry_tag="",
            entry_bar_count=0,
            entry_sequence=4,
            position_id=None,
            bar_count_5m=12,
        )
        submitted = []
        strategy = SimpleNamespace(
            cfg=SimpleNamespace(
                paper_mode=False,
                dry_run=False,
                initial_equity=400,
                max_open_trades=10,
                fee=0.001,
                position_id_prefix="S4-",
            ),
            id="S4-TEST",
            _nui_client=client,
            log=SimpleNamespace(warning=lambda *_: None),
            cache=SimpleNamespace(
                instrument=lambda _: SimpleNamespace(
                    make_qty=lambda value: Decimal(str(value)),
                ),
            ),
            order_factory=SimpleNamespace(
                generate_client_order_id=lambda: SimpleNamespace(value="S4-CID"),
                market=lambda **_: pytest.fail("refused reservation created an order"),
            ),
            submit_order=lambda *args, **kwargs: submitted.append((args, kwargs)),
        )
        bind_fixed_capital_entry_authority(
            strategy=strategy,
            owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            futures_leverages={"ETHUSDT": 5},
            futures_margin_types={"ETHUSDT": "ISOLATED"},
            futures_default_margin_type=None,
        )
        monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

        RalliV1_NTStrategy._open_position(
            strategy,
            "ETH",
            state,
            entry_tag="tag",
            entry_price=100,
        )

        assert [name for name, _ in client.events] == ["snapshot", "intent", "prepare"]
        assert submitted == []
        assert state.entry_price is None
        assert state.entry_tag == ""
        assert state.entry_bar_count == 0
        assert state.entry_sequence == 4
        assert state.position_id is None
    finally:
        _reset_strategy_capital_runtime_for_tests()


def test_s4_synchronous_submit_failure_restores_state_and_clears_pending(monkeypatch):
    from strategies.S4.S4_RalliV1_Binance import RalliV1_NT as module

    order = SimpleNamespace(
        client_order_id=SimpleNamespace(value="S4-SYNC-DENIED"),
        quantity=Decimal("0.0999"),
    )
    instrument_id = SimpleNamespace(symbol=SimpleNamespace(value="ETHUSDT-PERP"))
    state = SimpleNamespace(
        instrument_id=instrument_id,
        entry_price=None,
        entry_tag="",
        entry_bar_count=0,
        entry_sequence=4,
        position_id=None,
        bar_count_5m=12,
    )
    pending = {}
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            paper_mode=False,
            dry_run=False,
            initial_equity=400,
            max_open_trades=10,
            fee=0.001,
            position_id_prefix="S4-",
        ),
        cache=SimpleNamespace(
            instrument=lambda _: SimpleNamespace(
                make_qty=lambda value: Decimal(str(value)),
            ),
        ),
        clock=SimpleNamespace(timestamp_ns=lambda: 123),
        _states={"ETH": state},
        _pending_entry_ctx=pending,
        register_pending_entry=lambda coid, meta: pending.__setitem__(coid, meta),
        clear_pending_order=lambda coid: pending.pop(coid, None),
        submit_order=lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("compiled local denial")
        ),
    )
    strategy._on_entry_rejected = lambda coid, reason="": (
        RalliV1_NTStrategy._on_entry_rejected(strategy, coid, reason=reason)
    )
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        module,
        "_prepare_accounted_entry_order",
        lambda *args, **kwargs: (order, {"accounting": {"order_class": "ENTRY_INCREASE"}}),
    )
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

    RalliV1_NTStrategy._open_position(
        strategy,
        "ETH",
        state,
        entry_tag="tag",
        entry_price=100,
    )

    assert pending == {}
    assert state.entry_price is None
    assert state.entry_tag == ""
    assert state.entry_bar_count == 0
    assert state.entry_sequence == 5
    assert state.position_id is None
