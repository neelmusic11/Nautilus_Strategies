from __future__ import annotations

import inspect
from types import SimpleNamespace

import strategies.shared.nui_bridge_actor as bridge_module
from strategies.shared.nui_bridge_actor import NUIBridgeActor

def test_seed_mark_subscriptions_pg_scan_not_gated_by_empty_cache():
    """A non-empty NT cache must not suppress PG-open mark subscriptions.

    Live failure: S3/S8 had one bridge-cache position each, so the old code
    skipped the PG fallback entirely and left the remaining PG-open rows with
    no bridge mark/uPnL updates.
    """
    src = inspect.getsource(NUIBridgeActor._seed_mark_price_subscriptions)

    assert "if not seen_iids and self._pg_available" not in src
    assert "supplemental_pg_subs" in src


def _subscription_stub(account_type: str):
    calls = []
    log = SimpleNamespace(debug=lambda *args, **kwargs: None)
    return SimpleNamespace(
        config=SimpleNamespace(
            account_type=account_type,
            enable_funding_subscriptions=False,
            enable_instrument_status_subscriptions=False,
        ),
        _mark_subscribed=set(),
        _funding_subscribed=set(),
        _status_subscribed=set(),
        log=log,
        subscribe_mark_prices=lambda iid: calls.append(("mark", iid)),
        subscribe_data=lambda data_type, instrument_id=None: calls.append(
            ("data", data_type, instrument_id)
        ),
        subscribe_quote_ticks=lambda iid: calls.append(("quote", iid)),
        subscribe_trade_ticks=lambda iid: calls.append(("trade", iid)),
        calls=calls,
    )


def test_spot_subscriptions_skip_futures_index_price_custom_data(monkeypatch):
    """S11/ns4dca is SPOT; raw futures index-price data logs runtime errors there."""
    monkeypatch.setattr(bridge_module, "_BINANCE_INDEX_PRICE_AVAILABLE", True)
    monkeypatch.setattr(bridge_module, "_BinanceFuturesMarkPriceUpdate", object)
    monkeypatch.setattr(
        bridge_module,
        "_DataType",
        lambda cls, metadata=None: ("datatype", cls, metadata),
    )
    stub = _subscription_stub("spot")

    NUIBridgeActor._subscribe_instrument_data(stub, "RIFUSDT.BINANCE")

    assert ("mark", "RIFUSDT.BINANCE") in stub.calls
    assert ("quote", "RIFUSDT.BINANCE") in stub.calls
    assert ("trade", "RIFUSDT.BINANCE") in stub.calls
    assert not any(call[0] == "data" for call in stub.calls)


def test_futures_subscriptions_keep_index_price_custom_data(monkeypatch):
    monkeypatch.setattr(bridge_module, "_BINANCE_INDEX_PRICE_AVAILABLE", True)
    monkeypatch.setattr(bridge_module, "_BinanceFuturesMarkPriceUpdate", object)
    monkeypatch.setattr(
        bridge_module,
        "_DataType",
        lambda cls, metadata=None: ("datatype", cls, metadata),
    )
    stub = _subscription_stub("futures")

    NUIBridgeActor._subscribe_instrument_data(stub, "BTCUSDT-PERP.BINANCE")

    assert ("mark", "BTCUSDT-PERP.BINANCE") in stub.calls
    assert any(call[0] == "data" for call in stub.calls)
    assert ("quote", "BTCUSDT-PERP.BINANCE") in stub.calls
    assert ("trade", "BTCUSDT-PERP.BINANCE") in stub.calls
