"""Regression coverage for S7 / G9 — pending-order rehydration on restart.

G9 walks `self.cache.orders(strategy_id=self.id)` in `on_start` and
rebuilds `_pending_entries` / `_pending_closes` / `_order_to_pending`
/ `_close_order_to_sym` from the orders NT has persisted across the
restart. Half-populated because we cannot recover the original
intended_size / prev_pos_dir / fill quantities — the point is to
ensure subsequent fill/cancel/reject events are routed to the correct
sym rather than silently dropped.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

S7_MODULE = "strategies.S7.S7_FundingCarryP1.Copy_FundingCarryP1"


def _load_module():
    return importlib.import_module(S7_MODULE)


def _make_logger(sink: list[str]):
    return SimpleNamespace(
        info=lambda *a, **k: sink.append(("INFO", str(a[0]) if a else "")),
        debug=lambda *a, **k: None,
        warning=lambda *a, **k: sink.append(("WARN", str(a[0]) if a else "")),
        error=lambda *a, **k: sink.append(("ERR", str(a[0]) if a else "")),
    )


class _FakeOrder:
    def __init__(self, cid: str, iid: str, is_reduce_only: bool, is_open: bool = True):
        self.client_order_id = SimpleNamespace(value=cid, __str__=lambda self=None, c=cid: c)
        self.instrument_id = iid
        self.is_reduce_only = is_reduce_only
        self.is_open = is_open

    def __repr__(self):  # easier debug
        return f"FakeOrder({self.client_order_id.value})"


def _make_strategy(monkeypatch, orders: list[_FakeOrder]):
    module = _load_module()

    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "log",
                        property(lambda self: self._test_log))
    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "cache",
                        property(lambda self: self._test_cache))
    monkeypatch.setattr(module.FundingRateArb_Cnc_P1, "id",
                        property(lambda self: "S7-TEST"))

    s = module.FundingRateArb_Cnc_P1.__new__(module.FundingRateArb_Cnc_P1)
    s._log_sink: list[str] = []
    s._test_log = _make_logger(s._log_sink)

    # Cache stub — strategy_id kwarg accepted.
    def _orders_fn(strategy_id=None, **kwargs):
        if strategy_id is None:
            return list(orders)
        return [o for o in orders if getattr(o, "strategy_id", "S7-TEST") == strategy_id]

    s._test_cache = SimpleNamespace(orders=_orders_fn)

    s._iid_to_asset = {
        "BTC-spot-iid": ("BTC", "spot"),
        "BTC-fut-iid": ("BTC", "fut"),
        "ETH-spot-iid": ("ETH", "spot"),
        "ETH-fut-iid": ("ETH", "fut"),
    }
    s._pending_entries = {}
    s._order_to_pending = {}
    s._pending_closes = {}
    s._close_order_to_sym = {}
    return module, s


# Wrap _FakeOrder client_order_id so str() returns cid:
def _ord(cid: str, iid: str, is_reduce_only: bool, is_open: bool = True):
    class _Cid:
        def __init__(self, v): self.value = v
        def __str__(self): return self.value
    o = SimpleNamespace(
        client_order_id=_Cid(cid),
        instrument_id=iid,
        is_reduce_only=is_reduce_only,
        is_open=is_open,
    )
    return o


def test_empty_cache_no_rehydration(monkeypatch) -> None:
    module, s = _make_strategy(monkeypatch, orders=[])
    s._rehydrate_pending_from_cache()
    assert s._pending_entries == {}
    assert s._pending_closes == {}
    assert s._order_to_pending == {}
    assert s._close_order_to_sym == {}
    assert any("fresh start" in msg for _, msg in s._log_sink)


def test_two_open_entry_legs_rehydrated_as_pending_entry(monkeypatch) -> None:
    orders = [
        _ord("cid-btc-spot-entry", "BTC-spot-iid", is_reduce_only=False),
        _ord("cid-btc-fut-entry", "BTC-fut-iid", is_reduce_only=False),
    ]
    module, s = _make_strategy(monkeypatch, orders=orders)
    s._rehydrate_pending_from_cache()

    assert "BTC" in s._pending_entries
    pe = s._pending_entries["BTC"]
    assert str(pe.fut_client_id) == "cid-btc-fut-entry"
    assert str(pe.spot_client_id) == "cid-btc-spot-entry"
    assert s._order_to_pending["cid-btc-spot-entry"] == "BTC"
    assert s._order_to_pending["cid-btc-fut-entry"] == "BTC"
    assert s._pending_closes == {}
    # Warning about manual verification was logged
    assert any("MANUAL VERIFICATION REQUIRED" in msg for _, msg in s._log_sink)


def test_two_open_close_legs_rehydrated_as_pending_close(monkeypatch) -> None:
    orders = [
        _ord("cid-btc-spot-close", "BTC-spot-iid", is_reduce_only=True),
        _ord("cid-btc-fut-close", "BTC-fut-iid", is_reduce_only=True),
    ]
    module, s = _make_strategy(monkeypatch, orders=orders)
    s._rehydrate_pending_from_cache()

    assert "BTC" in s._pending_closes
    pc = s._pending_closes["BTC"]
    assert pc.fut_client_id == "cid-btc-fut-close"
    assert pc.spot_client_id == "cid-btc-spot-close"
    assert s._close_order_to_sym["cid-btc-spot-close"] == "BTC"
    assert s._close_order_to_sym["cid-btc-fut-close"] == "BTC"
    assert s._pending_entries == {}


def test_mixed_multi_asset_rehydration(monkeypatch) -> None:
    orders = [
        _ord("cid-btc-fut-entry", "BTC-fut-iid", is_reduce_only=False),
        _ord("cid-btc-spot-entry", "BTC-spot-iid", is_reduce_only=False),
        _ord("cid-eth-fut-close", "ETH-fut-iid", is_reduce_only=True),
        _ord("cid-eth-spot-close", "ETH-spot-iid", is_reduce_only=True),
    ]
    module, s = _make_strategy(monkeypatch, orders=orders)
    s._rehydrate_pending_from_cache()

    assert "BTC" in s._pending_entries
    assert "ETH" in s._pending_closes
    assert s._order_to_pending["cid-btc-fut-entry"] == "BTC"
    assert s._close_order_to_sym["cid-eth-fut-close"] == "ETH"


def test_single_leg_rehydration_partial(monkeypatch) -> None:
    """If only one leg is open (the other already filled pre-restart),
    the pending entry is half-populated with a placeholder for the
    missing cid. Downstream fill for the single leg still routes."""
    orders = [
        _ord("cid-btc-fut-entry", "BTC-fut-iid", is_reduce_only=False),
    ]
    module, s = _make_strategy(monkeypatch, orders=orders)
    s._rehydrate_pending_from_cache()

    assert "BTC" in s._pending_entries
    pe = s._pending_entries["BTC"]
    assert str(pe.fut_client_id) == "cid-btc-fut-entry"
    # Placeholder for missing spot leg
    assert "rehydrate-missing-spot" in str(pe.spot_client_id)
    assert s._order_to_pending["cid-btc-fut-entry"] == "BTC"


def test_closed_orders_are_ignored(monkeypatch) -> None:
    """Only orders with is_open=True should be rehydrated."""
    orders = [
        _ord("cid-filled", "BTC-fut-iid", is_reduce_only=False, is_open=False),
        _ord("cid-open", "BTC-spot-iid", is_reduce_only=False, is_open=True),
    ]
    module, s = _make_strategy(monkeypatch, orders=orders)
    s._rehydrate_pending_from_cache()

    # Only the open order should rehydrate.
    assert s._order_to_pending == {"cid-open": "BTC"}
    assert "cid-filled" not in s._order_to_pending


def test_unmapped_instrument_logs_warning_skips_rehydration(monkeypatch) -> None:
    """An order for an instrument not in _iid_to_asset should skip."""
    orders = [
        _ord("cid-unmapped", "UNKNOWN-iid", is_reduce_only=False),
    ]
    module, s = _make_strategy(monkeypatch, orders=orders)
    s._rehydrate_pending_from_cache()

    assert s._pending_entries == {}
    assert any("unmapped instrument" in msg for _, msg in s._log_sink)


def test_is_reduce_only_discriminates_entry_vs_close(monkeypatch) -> None:
    """Same sym, same leg, different is_reduce_only → routed differently."""
    orders = [
        _ord("cid-entry", "BTC-fut-iid", is_reduce_only=False),
        _ord("cid-close", "BTC-spot-iid", is_reduce_only=True),
    ]
    module, s = _make_strategy(monkeypatch, orders=orders)
    s._rehydrate_pending_from_cache()

    # Entry was seen on fut, close was seen on spot — we get a
    # half-populated pending entry AND a half-populated pending close.
    assert "BTC" in s._pending_entries
    assert "BTC" in s._pending_closes
    assert s._order_to_pending["cid-entry"] == "BTC"
    assert s._close_order_to_sym["cid-close"] == "BTC"
