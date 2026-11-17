"""
Regression coverage for S6-002: live fills must preserve the planned initial
stop in the position metadata instead of replacing it with ``0.0``.
"""

from __future__ import annotations

import importlib
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from nautilus_trader.core.uuid import UUID4
from nautilus_trader.model.enums import LiquiditySide, OrderSide, OrderStatus, OrderType
from nautilus_trader.model.events import OrderFilled
from nautilus_trader.model.identifiers import (
    AccountId,
    ClientOrderId,
    InstrumentId,
    PositionId,
    StrategyId,
    TradeId,
    TraderId,
    VenueOrderId,
)
from nautilus_trader.model.objects import Currency, Money, Price, Quantity


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

S6_MODULE = "strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT"


def _load_module():
    return importlib.import_module(S6_MODULE)


def _filled_event() -> OrderFilled:
    currency = Currency.from_str("USDT")
    timestamp = pd.Timestamp("2026-03-28T00:00:00Z").value
    return OrderFilled(
        trader_id=TraderId("TRADER-001"),
        strategy_id=StrategyId("S6-001"),
        instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
        client_order_id=ClientOrderId("entry-coid"),
        venue_order_id=VenueOrderId("123"),
        account_id=AccountId("BINANCE-001"),
        trade_id=TradeId("trade-1"),
        position_id=PositionId("ATV11-BTC-1-LONG"),
        order_side=OrderSide.BUY,
        order_type=OrderType.MARKET,
        last_qty=Quantity.from_str("2.5"),
        last_px=Price.from_str("100.0"),
        currency=currency,
        commission=Money(0, currency),
        liquidity_side=LiquiditySide.TAKER,
        event_id=UUID4(),
        ts_event=timestamp,
        ts_init=timestamp,
    )


def _exercise_live_entry_fill(monkeypatch, module, pending_entry, metadata):
    event = _filled_event()
    order = SimpleNamespace(
        status=OrderStatus.FILLED,
        avg_px=event.last_px,
        filled_qty=event.last_qty,
    )
    strategy = module.AdaptiveTrendV11_NTStrategy.__new__(
        module.AdaptiveTrendV11_NTStrategy,
    )
    strategy._pending_entries = {"entry-coid": pending_entry}
    strategy._pending_exits = {}
    strategy._entered_this_month = set()
    strategy._order_log = SimpleNamespace(log_event=lambda *_args, **_kwargs: None)
    strategy._nui_client = None
    strategy._test_cache = SimpleNamespace(order=lambda _client_order_id: order)
    strategy.get_metadata = lambda _position_id: metadata
    reports = []
    strategy._nui_report_open = lambda *args, **kwargs: reports.append((args, kwargs))

    monkeypatch.setattr(
        module.AdaptiveTrendV11_NTStrategy,
        "cache",
        property(lambda self: self._test_cache),
    )
    monkeypatch.setattr(
        module._fill_handlers,
        "handle_entry_fill",
        lambda *_args, **_kwargs: None,
    )

    module.AdaptiveTrendV11_NTStrategy.on_order_filled(strategy, event)
    return strategy, reports


def test_s6_live_fill_preserves_initial_stop_in_metadata(monkeypatch):
    module = _load_module()
    metadata = module._S6EntryMetadata(
        symbol="BTC",
        direction="long",
        stop_level=95.0,
    )

    strategy, reports = _exercise_live_entry_fill(
        monkeypatch,
        module,
        {"sym": "BTC", "initial_stop": 95.0},
        metadata,
    )

    assert metadata.stop_level == 95.0
    assert metadata.entry_qty == 2.5
    assert strategy._pending_entries == {}
    assert strategy._entered_this_month == {"BTC"}
    assert reports[0][0][1] is metadata


def test_s6_live_fill_handles_legacy_pending_entry_without_fabricating_metadata(monkeypatch):
    module = _load_module()

    strategy, reports = _exercise_live_entry_fill(
        monkeypatch,
        module,
        "BTC",
        None,
    )

    assert strategy._pending_entries == {}
    assert strategy._entered_this_month == {"BTC"}
    assert reports[0][0][:2] == ("BTC", None)


def test_s6_real_short_entry_config_mismatch_preserves_native_identity_and_denies(
    monkeypatch,
):
    module = _load_module()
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

    class CapitalClient:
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
            return {
                "reservation_id": kwargs["reservation_id"],
                "lease_id": "00000000-0000-0000-0000-000000000012",
                "fencing_generation": 7,
                "state": "HELD",
                "replayed": False,
            }

    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=policy,
        )
        quantity = Decimal("0.095")
        authorization = {
            "eligible": True,
            "block_reason": None,
            "approved_order_quantity": quantity,
            "approved_reservation_requirement": Decimal("1"),
            "reservation_asset": "USDT",
            "native_side": "SELL",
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
            native_side="SELL",
        )
        client = CapitalClient(preparation)
        instrument_id = InstrumentId.from_str("ETHUSDT-PERP.BINANCE")
        submitted = []
        strategy = SimpleNamespace(
            _instrument_ids={"ETH": instrument_id},
            _recovery_complete=True,
            cache=SimpleNamespace(
                instrument=lambda _: SimpleNamespace(
                    make_qty=lambda value: Decimal(str(value)),
                ),
            ),
            _cfg=SimpleNamespace(
                mark_price_enabled=True,
                margin_buffer_pct=0.05,
                dry_run=False,
                leverage_enabled=True,
                leverage_margin_type="ISOLATED",
            ),
            _nui_client=client,
            log=SimpleNamespace(warning=lambda *_: None),
            _equity=400,
            _fr_ready=True,
            _leverage_for_regime=lambda: 3,
            _next_hedging_position_id=lambda *args: "PID",
            order_factory=SimpleNamespace(
                generate_client_order_id=lambda: SimpleNamespace(value="S6-SHORT-CID"),
                market=lambda **_: pytest.fail("config mismatch created an order"),
            ),
            _pending_entries={},
            _current_month="2026-10",
            _bar_buffers={"ETH": []},
            register_pending_entry=lambda *args: pytest.fail(
                "config mismatch registered pending state"
            ),
            submit_order=lambda *args, **kwargs: submitted.append((args, kwargs)),
            id="S6-TEST",
        )
        bind_fixed_capital_entry_authority(
            strategy=strategy,
            owner_instance_id="4f0f0d7c-676c-4dc8-900f-f75f651111d2",
            futures_leverages={"ETHUSDT": 3},
            futures_margin_types={"ETHUSDT": "ISOLATED"},
            futures_default_margin_type=None,
        )
        monkeypatch.setattr(module, "get_strategy_equity", lambda _: 650)
        monkeypatch.setattr(
            module,
            "quantize_qty_to_step",
            lambda value, *args, **kwargs: value,
        )

        def mismatched_risk(**kwargs):
            lease = kwargs["lease"]
            return {
                "lease_id": lease["lease_id"],
                "lease_generation": lease["fencing_generation"],
                "owner_instance_id": kwargs["owner_instance_id"],
                "instrument_id": kwargs["instrument_id"],
                "desired_leverage": 99,
                "desired_margin_type": "ISOLATED",
                "recovery_required": False,
                "signed_readback_at": datetime.now(timezone.utc),
            }

        monkeypatch.setattr(module, "prove_fenced_symbol_config", mismatched_risk)

        module.AdaptiveTrendV11_NTStrategy._submit_entry(
            strategy,
            "ETH",
            "short",
            100,
            110,
            0.1,
            ("ETH", 1, 2, 3, False),
            pd.Timestamp("2026-10-28T00:00:00Z"),
        )

        assert [name for name, _ in client.events] == [
            "snapshot", "intent", "prepare", "lease",
        ]
        intent = client.events[1][1]
        assert intent["side"] == "SELL"
        assert intent["position_side"] == "SHORT"
        assert submitted == []
        assert strategy._pending_entries == {}
    finally:
        _reset_strategy_capital_runtime_for_tests()


def test_s6_short_protective_exit_submits_when_accounting_authority_is_unavailable(
    monkeypatch,
):
    module = _load_module()
    from strategies.shared.capital_policy import parse_capital_policy
    from strategies.shared.strategy_capital import (
        _reset_strategy_capital_runtime_for_tests,
        configure_strategy_capital_runtime,
    )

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
    _reset_strategy_capital_runtime_for_tests()
    try:
        configure_strategy_capital_runtime(
            accounting_mode="off",
            reservation_mode="enforce",
            runtime_mode="demo",
            policy=policy,
        )
        instrument_id = InstrumentId.from_str("ETHUSDT-PERP.BINANCE")
        position_id = PositionId("ATV11-ETH-1-SHORT")
        nt_position = SimpleNamespace(id=position_id, quantity=Decimal("0.4"))
        metadata = SimpleNamespace(
            direction="short",
            entry_qty=0.4,
            weight=0.1,
            entry_price=100.0,
        )
        order = SimpleNamespace(client_order_id=ClientOrderId("S6-EXIT"))
        submitted = []
        strategy = SimpleNamespace(
            _instrument_ids={"ETH": instrument_id},
            _cfg=SimpleNamespace(dry_run=False),
            _get_sym_position_and_metadata=lambda sym: (nt_position, metadata),
            _lookup_pg_open_qty=lambda sym: None,
            cache=SimpleNamespace(
                orders_open=lambda **kwargs: [],
                instrument=lambda iid: object(),
            ),
            id=StrategyId("S6-EXIT-TEST"),
            order_factory=SimpleNamespace(market=lambda **kwargs: order),
            _pending_exits={},
            submit_order=lambda *args, **kwargs: submitted.append((args, kwargs)),
            _equity=400,
        )
        monkeypatch.setattr(
            module,
            "quantize_qty_to_step",
            lambda raw_qty, instrument, price: Decimal(str(raw_qty)),
        )

        result = module.AdaptiveTrendV11_NTStrategy._submit_exit(
            strategy,
            "ETH",
            95.0,
            pd.Timestamp("2026-10-28T00:00:00Z"),
            "protective_stop",
        )

        assert result is True
        assert len(submitted) == 1
        assert submitted[0][0][0] is order
        assert submitted[0][1]["position_id"] == position_id
    finally:
        _reset_strategy_capital_runtime_for_tests()
