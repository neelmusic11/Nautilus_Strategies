"""Phase 3b — verify SL-11 registers pending entry/exit context at the
submit sites so L1 hook dispatch (Phase 3a PG-5+PG-7, commit 14da0a5)
actually drives L2 fill_handlers.

Per SLBT plan §5.1 (SL-11 inherits via §5.2) + STRATEGY_DEVELOPMENT_
GUIDE.md §5 "Submitting an entry order" + "Submitting an exit order".

Until this lands, the L1 hooks shipped in PG-5/PG-7 dispatched correctly
but L2 helpers no-oped on the missing pending state per fill_handlers.py
:225-230. Phase 3b closes that gap.

Three target changes:

1. **S5EntryMetadata augmented** with L2-required fields:
   - direction (read by ``_resolve_close_pnl`` at fill_handlers.py:79)
   - entry_price (read by ``_resolve_close_pnl`` at lines 88, 100 +
     ``handle_exit_fill`` at line 248 for pnl_pct fallback)
   - entry_time_ns (read by ``handle_exit_fill`` at line 237 via getattr
     with fallback to event.ts_event)

2. **_open_position** builds the order BEFORE submit, captures the
   client_order_id, builds an S5EntryMetadata with the new fields, and
   calls ``self.register_pending_entry(coid, meta)`` BEFORE
   ``self.submit_order(order, position_id=pid)``.

3. **_close_position** switches from the NT ``self.close_position(
   position)`` helper (which mints the close order internally and
   gives the strategy no handle on the coid) to the explicit pattern
   used by live S11 NS4DCA at Newstrategy4dcaCTL_NT_Futures.py:1218-
   1233: build a market(reduce_only=True) order, capture coid, call
   ``self.register_pending_exit(coid, symbol)``, then
   ``self.submit_order(order, position_id=pid)``.

Test boundaries:
  - Functional: S5EntryMetadata round-trip (to_dict/from_dict) includes
    the 3 new fields. Defaults are correct for the SL-11 long-only path.
  - Inspect-based wiring: _open_position / _close_position source
    contains the right call sites. Inspect tests are brittle but pin the
    integration without requiring full NT engine wiring (cache /
    order_factory are Cython properties not stubbable on __new__
    instances).
"""
from __future__ import annotations

import inspect
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from strategies.S5.S5_ElliotV5HO_30m_Binance.core.config import (
    S5EntryMetadata,
)
from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
    ElliotV5HO_30m_NTStrategy,
)


# ---------------------------------------------------------------------------
# S5EntryMetadata schema — Phase 3b augmentation for L2 compatibility
# ---------------------------------------------------------------------------

def test_s5_entry_metadata_has_direction_field():
    """L2 ``_resolve_close_pnl`` at fill_handlers.py:79 reads
    ``meta.direction`` directly (not via getattr) — direct attribute
    access. SL-11 is long-only so the default must be \"long\"."""
    meta = S5EntryMetadata()
    assert hasattr(meta, "direction"), (
        "S5EntryMetadata must have a 'direction' field so L2 "
        "_resolve_close_pnl at fill_handlers.py:79 doesn't AttributeError "
        "on exit fills."
    )
    assert meta.direction == "long", (
        "SL-11 is long-only futures; default direction must be 'long'"
    )


def test_s5_entry_metadata_has_entry_price_field():
    """L2 ``_resolve_close_pnl`` at fill_handlers.py:88+100 and
    ``handle_exit_fill`` at line 248 read ``meta.entry_price`` directly
    for hybrid PnL resolution and pnl_pct fallback."""
    meta = S5EntryMetadata()
    assert hasattr(meta, "entry_price"), (
        "S5EntryMetadata must have an 'entry_price' field — L2 reads it "
        "directly at fill_handlers.py:88+100+248."
    )
    assert isinstance(meta.entry_price, float)


def test_s5_entry_metadata_has_entry_time_ns_field():
    """L2 ``handle_exit_fill`` at line 237 reads
    ``getattr(meta, 'entry_time_ns', 0) or event.ts_event``. The
    explicit field lets the strategy stamp the entry timestamp at
    register-pending time rather than inferring at exit time."""
    meta = S5EntryMetadata()
    assert hasattr(meta, "entry_time_ns"), (
        "S5EntryMetadata must have 'entry_time_ns' so log_trade_close "
        "writes the correct entry timestamp via the strategy-stamped "
        "value rather than falling back to event.ts_event."
    )
    assert isinstance(meta.entry_time_ns, int)


def test_s5_entry_metadata_to_dict_includes_new_fields():
    """The to_dict() serialiser must include all 3 new fields so
    on_save / on_load preserves them across container restart."""
    meta = S5EntryMetadata(
        entry_tag="dca_dip",
        peak_price=100.0,
        size_usdt=1_000.0,
        entry_bar_count=42,
        direction="long",
        entry_price=99.5,
        entry_time_ns=1_700_000_000_000_000_000,
    )
    d = meta.to_dict()
    assert d["direction"] == "long"
    assert d["entry_price"] == 99.5
    assert d["entry_time_ns"] == 1_700_000_000_000_000_000


def test_s5_entry_metadata_from_dict_restores_new_fields():
    """Round-trip: from_dict() must restore the 3 new fields."""
    d = {
        "entry_tag": "dca_dip",
        "peak_price": 100.0,
        "size_usdt": 1_000.0,
        "entry_bar_count": 42,
        "direction": "long",
        "entry_price": 99.5,
        "entry_time_ns": 1_700_000_000_000_000_000,
    }
    meta = S5EntryMetadata.from_dict(d)
    assert meta.direction == "long"
    assert meta.entry_price == pytest.approx(99.5)
    assert meta.entry_time_ns == 1_700_000_000_000_000_000


def test_s5_entry_metadata_from_dict_back_compat_for_missing_new_fields():
    """on_load of a pre-Phase-3b saved state (missing new fields) must
    still restore — defaults applied. Prevents container-restart breakage
    when an old on_save state is loaded by a new container."""
    old_state = {
        "entry_tag": "legacy_entry",
        "peak_price": 50.0,
        "size_usdt": 500.0,
        "entry_bar_count": 10,
        # NEW fields absent — pre-Phase-3b on_save format
    }
    meta = S5EntryMetadata.from_dict(old_state)
    assert meta.entry_tag == "legacy_entry"
    assert meta.direction == "long", "default applied for legacy state"
    assert meta.entry_price == 0.0
    assert meta.entry_time_ns == 0


# ---------------------------------------------------------------------------
# _open_position wiring — register_pending_entry before submit_order
# ---------------------------------------------------------------------------

def test_open_position_source_calls_register_pending_entry():
    """The live-path _open_position must call ``self.register_pending_entry(
    coid, meta)`` so PG-5 L1 dispatch lands in L2 handle_entry_fill
    rather than no-opping on empty pending dict."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._open_position)
    assert "register_pending_entry" in src, (
        "Phase 3b: _open_position must call self.register_pending_entry("
        "coid, meta) BEFORE self.submit_order(...). Without this, the "
        "Phase 3a PG-5 L1 hook dispatch lands in L2 handle_entry_fill "
        "but pop_pending_entry_context returns None (fill_handlers.py:"
        "133-139), and the entry never reaches PG."
    )


def test_open_position_source_registers_before_submit():
    """Ordering: register_pending_entry MUST come BEFORE submit_order in
    source order. Otherwise the fill event could arrive (synchronously
    in some test paths or fast venues) before the pending dict is
    populated, causing the L1 dispatch to no-op."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._open_position)
    reg_idx = src.find("register_pending_entry")
    sub_idx = src.find("submit_order")
    assert reg_idx != -1, "register_pending_entry call missing"
    assert sub_idx != -1, "submit_order call missing"
    assert reg_idx < sub_idx, (
        "register_pending_entry MUST appear before submit_order in source. "
        "Otherwise a fast/synchronous fill could arrive before the pending "
        "dict is populated."
    )


def test_open_position_source_constructs_metadata_with_l2_fields():
    """The pending-entry metadata must be built with the L2-required
    fields (direction, entry_price, entry_time_ns) so L2 handle_exit_fill
    can resolve hybrid PnL at close time."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._open_position)
    assert "direction=" in src or '"direction"' in src, (
        "_open_position must build S5EntryMetadata with explicit "
        "direction= kwarg (or equivalent) so L2 _resolve_close_pnl can "
        "read meta.direction at exit time."
    )
    assert "entry_price=" in src or "entry_price =" in src, (
        "_open_position must set entry_price on the pending metadata"
    )


# ---------------------------------------------------------------------------
# _close_position wiring — switch to explicit market(reduce_only) +
# register_pending_exit (matches live S11 NS4DCA pattern at
# Newstrategy4dcaCTL_NT_Futures.py:1218-1233)
# ---------------------------------------------------------------------------

def test_close_position_source_calls_register_pending_exit():
    """The live-path _close_position must call ``self.register_pending_exit
    (coid, symbol)`` so PG-5 L1 dispatch lands in L2 handle_exit_fill —
    same rationale as the entry side."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
    assert "register_pending_exit" in src, (
        "Phase 3b: _close_position must call self.register_pending_exit("
        "coid, symbol) BEFORE self.submit_order(...). Without this, the "
        "Phase 3a PG-5 L1 hook dispatch lands in L2 handle_exit_fill "
        "but the no-metadata branch fires (fill_handlers.py:223-229), "
        "and the close never updates live_trades to status='closed'."
    )


def test_close_position_source_uses_explicit_reduce_only_market_order():
    """Per STRATEGY_DEVELOPMENT_GUIDE.md §5 + live S11 NS4DCA pattern:
    use ``self.order_factory.market(..., reduce_only=True)`` so we get
    the coid for register_pending_exit. NT's ``self.close_position(
    position)`` helper mints the close order internally — operator
    loses the handle, can't wire pending state."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
    assert "order_factory.market" in src, (
        "Phase 3b: _close_position must use self.order_factory.market(..., "
        "reduce_only=True) to build the close order explicitly so the "
        "client_order_id is available for register_pending_exit. "
        "self.close_position(position) — the NT helper — mints the close "
        "order internally and loses the coid."
    )
    assert "reduce_only=True" in src, (
        "perp futures close: reduce_only=True is mandatory so the close "
        "order doesn't accidentally open an opposite-side position if NT "
        "thinks the long is already flat."
    )


def test_close_position_source_no_longer_calls_nt_close_position_helper():
    """The NT ``self.close_position(position)`` helper is REPLACED by the
    explicit market(reduce_only=True) pattern in Phase 3b. Calling it in
    parallel would double-close the position (one explicit order + one
    NT-helper-minted order)."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
    assert "self.close_position(" not in src, (
        "Phase 3b: _close_position must NOT call the NT helper "
        "self.close_position(...) — it's replaced by the explicit "
        "order_factory.market(reduce_only=True) pattern. Keeping both "
        "would double-close (one explicit + one NT-minted)."
    )


def test_close_position_source_registers_pending_exit_before_submit():
    """Ordering: register_pending_exit MUST come BEFORE submit_order in
    source order — same race protection as the entry side."""
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._close_position)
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


def test_s5_entry_metadata_has_canon_field():
    """P7-E: canon field is required so _on_entry_rejected can identify
    which _states[canon] to reset on rejection."""
    meta = S5EntryMetadata()
    assert hasattr(meta, "canon"), (
        "S5EntryMetadata must have a 'canon' field so P7-E "
        "_on_entry_rejected can identify the affected _states entry."
    )
    assert meta.canon == "", (
        "default canon must be '' so legacy deserialised metadata is "
        "still valid; the hook skips on empty canon."
    )


def test_s5_entry_metadata_from_dict_back_compat_for_missing_canon():
    """Pre-P7-E on_save state missing canon must still restore (canon='')."""
    old_state = {
        "entry_tag": "legacy",
        "peak_price": 50.0,
        "size_usdt": 500.0,
        "entry_bar_count": 10,
        "direction": "long",
        "entry_price": 49.5,
        "entry_time_ns": 1_700_000_000_000_000_000,
    }
    meta = S5EntryMetadata.from_dict(old_state)
    assert meta.canon == ""


def test_s5_open_position_source_passes_canon_to_metadata():
    """P7-E AST guard: _open_position must include canon=canon in the
    S5EntryMetadata(...) constructor call."""
    import inspect
    src = inspect.getsource(ElliotV5HO_30m_NTStrategy._open_position)
    assert "S5EntryMetadata(" in src
    assert "canon=canon" in src, (
        "P7-E: _open_position must pass canon=canon when constructing "
        "S5EntryMetadata; otherwise _on_entry_rejected cannot identify "
        "the state to reset."
    )


# ── Behavioural tests of the _on_entry_rejected hook ─────────────────────────


from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import _SymState


class _FakeS5:
    def __init__(self):
        self._pending_entry_ctx = {}
        self._states = {}


def _make_populated_s5_state(entry_price=100.0, peak_price=101.0,
                             entry_bar_count=10,
                             position_id="S5-BTC-1-LONG",
                             entry_sequence=1):
    st = _SymState()
    st.entry_price = entry_price
    st.peak_price = peak_price
    st.entry_bar_count = entry_bar_count
    st.position_id = position_id
    st.entry_sequence = entry_sequence
    return st


def test_s5_on_entry_rejected_resets_state_fields_to_pre_open():
    """P7-E behavioural: hook resets entry_price, peak_price,
    entry_bar_count, and position_id. entry_sequence stays monotonic."""
    fake = _FakeS5()
    fake._states["BTC"] = _make_populated_s5_state(entry_sequence=7)
    fake._pending_entry_ctx["coid-456"] = S5EntryMetadata(
        canon="BTC", entry_price=100.0, entry_tag="bullish_engulf",
    )

    ElliotV5HO_30m_NTStrategy._on_entry_rejected(fake, "coid-456")

    st = fake._states["BTC"]
    assert st.entry_price is None
    assert st.peak_price is None
    assert st.entry_bar_count == 0
    assert st.position_id is None
    assert st.entry_sequence == 7, (
        "P7-E: entry_sequence must NOT decrement (operator decision 2026-06-05)"
    )


def test_s5_on_entry_rejected_idempotent_when_already_clean():
    """Idempotent re-entry: already-None state means no-op."""
    fake = _FakeS5()
    st = _make_populated_s5_state(entry_sequence=4)
    st.entry_price = None  # already cleaned
    st.peak_price = None
    st.entry_bar_count = 0
    st.position_id = None
    fake._states["BTC"] = st
    fake._pending_entry_ctx["coid-x"] = S5EntryMetadata(canon="BTC")

    ElliotV5HO_30m_NTStrategy._on_entry_rejected(fake, "coid-x")

    assert fake._states["BTC"].entry_sequence == 4


def test_s5_on_entry_rejected_silent_skip_when_meta_missing():
    fake = _FakeS5()
    fake._states["BTC"] = _make_populated_s5_state(entry_sequence=4)

    ElliotV5HO_30m_NTStrategy._on_entry_rejected(fake, "unknown-coid")

    assert fake._states["BTC"].entry_price is not None


def test_s5_on_entry_rejected_warns_and_skips_when_canon_unset(caplog):
    """Legacy meta without canon — same R1-M1 + R2-M2 contract as S4."""
    import logging
    fake = _FakeS5()
    fake._states["BTC"] = _make_populated_s5_state(entry_sequence=4)
    fake._pending_entry_ctx["coid-legacy"] = S5EntryMetadata(canon="")

    with caplog.at_level(logging.WARNING):
        ElliotV5HO_30m_NTStrategy._on_entry_rejected(fake, "coid-legacy")

    assert fake._states["BTC"].entry_price is not None
    p7e_warns = [
        rec for rec in caplog.records
        if "[P7-E]" in rec.getMessage()
        and "no canon field" in rec.getMessage()
    ]
    assert p7e_warns, (
        f"R1-M1 contract: canon-empty meta must emit a [P7-E] WARN; "
        f"captured {[r.getMessage() for r in caplog.records]!r}"
    )


def test_s5_on_entry_rejected_canon_empty_warn_dedupes_per_strategy_lifetime(
    caplog
):
    """R2-M2: repeated canon-empty rejections produce ONE WARN per
    S5 strategy instance."""
    import logging
    fake = _FakeS5()
    fake._states["BTC"] = _make_populated_s5_state(entry_sequence=4)

    with caplog.at_level(logging.WARNING):
        for i in range(3):
            coid = f"coid-legacy-{i}"
            fake._pending_entry_ctx[coid] = S5EntryMetadata(canon="")
            ElliotV5HO_30m_NTStrategy._on_entry_rejected(fake, coid)

    canon_warns = [
        rec for rec in caplog.records
        if "no canon field" in rec.getMessage()
    ]
    assert len(canon_warns) == 1, (
        f"R2-M2 contract: S5 canon-empty WARN must dedup; got "
        f"{len(canon_warns)}"
    )


def test_s5_real_enforce_lease_failure_submits_nothing_and_keeps_state(monkeypatch):
    from strategies.S5.S5_ElliotV5HO_30m_Binance import ElliotV5HO_30m_NT as module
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

    class LeaseFailureClient:
        def __init__(self, preparation):
            self.preparation = preparation
            self.events = []

        def read_strategy_capital_snapshot(self, *, pool):
            self.events.append(("snapshot", pool))
            return snapshot

        def record_strategy_entry_intent(self, **kwargs):
            self.events.append(("intent", kwargs))
            return True

        def prepare_strategy_capital_reservation(self, **kwargs):
            self.events.append(("prepare", kwargs))
            return self.preparation

        def authorize_symbol_risk_configuration(self, **kwargs):
            self.events.append(("lease", kwargs))
            raise RuntimeError("lease unavailable")

    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=policy,
        )
        quantity = Decimal("0.0999")
        authorization = {
            "eligible": True,
            "block_reason": None,
            "approved_order_quantity": quantity,
            "approved_reservation_requirement": Decimal("1"),
            "reservation_asset": "USDT",
            "native_side": "BUY",
            "capital_policy_hash": policy.policy_hash,
            "epoch_id": snapshot["epoch_id"],
            "reservation_id": "00000000-0000-0000-0000-000000000010",
            "claim_id": "00000000-0000-0000-0000-000000000011",
            "state": "HELD",
        }
        preparation = SimpleNamespace(
            mode="enforce",
            submitted_quantity=quantity,
            authorization=authorization,
            approved_reservation_requirement=Decimal("1"),
            reservation_id=authorization["reservation_id"],
            claim_id=authorization["claim_id"],
            native_side="BUY",
        )
        client = LeaseFailureClient(preparation)
        instrument_id = SimpleNamespace(
            symbol=SimpleNamespace(value="ETHUSDT-PERP"),
        )
        state = SimpleNamespace(
            instrument_id=instrument_id,
            entry_price=None,
            entry_tag="",
            peak_price=None,
            entry_bar_count=0,
            entry_sequence=6,
            position_id=None,
            bar_count_30m=12,
        )
        submitted = []
        strategy = SimpleNamespace(
            cfg=SimpleNamespace(
                paper_mode=False,
                dry_run=False,
                initial_equity=400,
                max_open_trades=10,
                fee=0.001,
                position_id_prefix="S5-",
            ),
            id="S5-TEST",
            _nui_client=client,
            log=SimpleNamespace(warning=lambda *_: None),
            cache=SimpleNamespace(
                instrument=lambda _: SimpleNamespace(
                    make_qty=lambda value: Decimal(str(value)),
                ),
            ),
            order_factory=SimpleNamespace(
                generate_client_order_id=lambda: SimpleNamespace(value="S5-CID"),
                market=lambda **_: pytest.fail("lease failure created an order"),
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

        ElliotV5HO_30m_NTStrategy._open_position(
            strategy,
            "ETH",
            state,
            entry_tag="tag",
            entry_price=100,
        )

        assert [name for name, _ in client.events] == [
            "snapshot", "intent", "prepare", "lease",
        ]
        assert submitted == []
        assert state.entry_price is None
        assert state.peak_price is None
        assert state.entry_bar_count == 0
        assert state.entry_sequence == 6
        assert state.position_id is None
    finally:
        _reset_strategy_capital_runtime_for_tests()


def test_s5_synchronous_submit_failure_restores_state_and_clears_pending(monkeypatch):
    from strategies.S5.S5_ElliotV5HO_30m_Binance import ElliotV5HO_30m_NT as module

    order = SimpleNamespace(
        client_order_id=SimpleNamespace(value="S5-SYNC-DENIED"),
        quantity=Decimal("0.0999"),
    )
    instrument_id = SimpleNamespace(symbol=SimpleNamespace(value="ETHUSDT-PERP"))
    state = SimpleNamespace(
        instrument_id=instrument_id,
        entry_price=None,
        entry_tag="",
        peak_price=None,
        entry_bar_count=0,
        entry_sequence=6,
        position_id=None,
        bar_count_30m=12,
    )
    pending = {}
    strategy = SimpleNamespace(
        cfg=SimpleNamespace(
            paper_mode=False,
            dry_run=False,
            initial_equity=400,
            max_open_trades=10,
            fee=0.001,
            position_id_prefix="S5-",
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
        ElliotV5HO_30m_NTStrategy._on_entry_rejected(
            strategy,
            coid,
            reason=reason,
        )
    )
    monkeypatch.setattr(module, "configured_capital_reservation_mode", lambda: "enforce")
    monkeypatch.setattr(
        module,
        "_prepare_accounted_entry_order",
        lambda *args, **kwargs: (order, {"accounting": {"order_class": "ENTRY_INCREASE"}}),
    )
    monkeypatch.setattr(module, "build_hedging_position_id", lambda *args: "PID")

    ElliotV5HO_30m_NTStrategy._open_position(
        strategy,
        "ETH",
        state,
        entry_tag="tag",
        entry_price=100,
    )

    assert pending == {}
    assert state.entry_price is None
    assert state.peak_price is None
    assert state.entry_bar_count == 0
    assert state.entry_sequence == 7
    assert state.position_id is None
