"""Behavioural tests for the s99-demo dev-playground strategy (Phase B+ BP-005).

These drive the actual ``on_start`` → ``on_bar`` sequence through a real
``BacktestEngine`` with a synthetic in-memory bar stream — no Postgres, no NUI,
no catalog. They prove the strategy boots offline, that the SMA-crossover signal
fires entries/exits, and that the inline gates short-circuit as designed.
"""
from __future__ import annotations

import math
from decimal import Decimal

import pytest

from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.config import (
    BacktestEngineConfig,
    ImportableStrategyConfig,
    LoggingConfig,
)
from nautilus_trader.model.currencies import USDT
from nautilus_trader.model.data import Bar, BarType
from nautilus_trader.model.enums import AccountType, OmsType
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency, Money, Price, Quantity
from nautilus_trader.trading.config import StrategyFactory

from strategies.s99_demo.S99Demo_NT import (
    S99Demo_NT,
    S99DemoConfig,
    _SymState,
    timeframe_to_nt,
)

_NS_5M = 5 * 60 * 1_000_000_000


def _make_instrument(canon: str) -> CryptoPerpetual:
    raw = f"{canon}USDT-PERP"
    return CryptoPerpetual(
        instrument_id=InstrumentId(Symbol(raw), Venue("BINANCE")),
        raw_symbol=Symbol(raw),
        base_currency=Currency.from_str(canon),
        quote_currency=USDT,
        settlement_currency=USDT,
        is_inverse=False,
        price_precision=2,
        size_precision=3,
        price_increment=Price(0.01, 2),
        size_increment=Quantity(0.001, 3),
        margin_init=Decimal("0.05"),
        margin_maint=Decimal("0.025"),
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.0005"),
        ts_event=0,
        ts_init=0,
    )


def _make_bars(bar_type: BarType, n: int = 120) -> list[Bar]:
    bars = []
    prev = 100.0
    for i in range(n):
        close = 100.0 + 0.02 * i + 8.0 * math.sin(2 * math.pi * i / 24)
        open_ = prev
        high = max(open_, close) + 0.4
        low = min(open_, close) - 0.4
        ts = i * _NS_5M
        bars.append(
            Bar(
                bar_type,
                Price(round(open_, 2), 2),
                Price(round(high, 2), 2),
                Price(round(low, 2), 2),
                Price(round(close, 2), 2),
                Quantity(1000.0, 3),
                ts,
                ts,
            )
        )
        prev = close
    return bars


def _run(
    symbols: tuple[str, ...] = ("BTC",),
    config_overrides: dict | None = None,
    n_bars: int = 120,
) -> dict:
    engine = BacktestEngine(
        config=BacktestEngineConfig(
            logging=LoggingConfig(log_level="ERROR", bypass_logging=False),
        )
    )
    engine.add_venue(
        venue=Venue("BINANCE"),
        oms_type=OmsType.HEDGING,
        account_type=AccountType.MARGIN,
        base_currency=USDT,
        starting_balances=[Money(100_000.0, USDT)],
        default_leverage=Decimal("1"),
    )
    # Identical series per symbol (no phase offset) so all symbols cross on the
    # same bars — this is what makes the max_open gate actually bind.
    for canon in symbols:
        engine.add_instrument(_make_instrument(canon))
        bt = BarType.from_str(f"{canon}USDT-PERP.BINANCE-5-MINUTE-LAST-EXTERNAL")
        engine.add_data(_make_bars(bt, n_bars))
    cfg = {"universe": tuple(symbols), "timeframe": "5m"}
    cfg.update(config_overrides or {})
    engine.add_strategy(
        StrategyFactory.create(
            ImportableStrategyConfig(
                strategy_path="strategies.s99_demo.S99Demo_NT:S99Demo_NT",
                config_path="strategies.s99_demo.S99Demo_NT:S99DemoConfig",
                config=cfg,
            )
        )
    )
    engine.run()
    out = {
        "total": engine.cache.positions_total_count(),
        "closed": engine.cache.positions_closed_count(),
        "open": engine.cache.positions_open_count(),
    }
    engine.dispose()
    return out


# --------------------------------------------------------------------------- #
# config + structure
# --------------------------------------------------------------------------- #
def test_config_defaults_and_forbid_unknown():
    cfg = S99DemoConfig()
    assert cfg.universe == ("BTC",)
    assert cfg.timeframe == "5m"
    assert cfg.fast_n < cfg.slow_n
    assert cfg.nui_strategy_id.startswith("DO-NOT-DEPLOY")  # M3: non-deployable sentinel
    with pytest.raises(TypeError):
        S99DemoConfig(bogus_field=1)


def test_canonical_mro_forwarder_before_strategy():
    names = [c.__name__ for c in S99Demo_NT.__mro__]
    assert names.index("OrderEventLogForwarder") < names.index("Strategy")


def test_timeframe_to_nt_maps_and_rejects():
    assert timeframe_to_nt("5m") == "5-MINUTE"
    assert timeframe_to_nt("1h") == "1-HOUR"
    with pytest.raises(ValueError):
        timeframe_to_nt("3d")


# --------------------------------------------------------------------------- #
# pure signal/indicator logic (no engine)
# --------------------------------------------------------------------------- #
def test_entry_signal_fires_on_fresh_cross_and_first_warm_uptrend():
    strat = S99Demo_NT.__new__(S99Demo_NT)  # bypass NT init; pure-method test
    strat.cfg = S99DemoConfig()
    st = _SymState()
    # Not warm yet → no signal.
    assert strat._entry_signal(st) is False
    # L3 / H2: FIRST warm bar already above (fast_above is None) MUST fire, else a
    # series trending up at warmup never signals.
    st.fast_sma, st.slow_sma = 12.0, 11.0
    assert strat._entry_signal(st) is True
    # Staying above must NOT re-fire.
    assert strat._entry_signal(st) is False
    # Drop below, then cross back up → fires again.
    st.fast_sma, st.slow_sma = 10.0, 11.0
    assert strat._entry_signal(st) is False
    st.fast_sma, st.slow_sma = 12.0, 11.0
    assert strat._entry_signal(st) is True


def test_exit_reason_hard_stop_and_signal():
    strat = S99Demo_NT.__new__(S99Demo_NT)
    strat.cfg = S99DemoConfig(stop_loss_pct=0.05)
    st = _SymState(entry_price=100.0, fast_sma=10.0, slow_sma=9.0)
    assert strat._exit_reason(st, close=100.0) == ""          # holding
    assert strat._exit_reason(st, close=94.9) == "hard_stop"  # -5.1%
    st2 = _SymState(entry_price=100.0, fast_sma=9.0, slow_sma=10.0)
    assert strat._exit_reason(st2, close=100.0) == "signal"   # fast<slow


# --------------------------------------------------------------------------- #
# behavioural — full on_start → on_bar through the engine
# --------------------------------------------------------------------------- #
def test_offline_run_opens_and_closes_positions():
    out = _run()
    assert out["total"] >= 2, "SMA crossover should open multiple positions"
    assert out["closed"] >= 1, "exit signal should close at least one position"


def test_max_open_gate_throttles_across_symbols():
    # 4 symbols with IDENTICAL series cross on the same bars. With max_open=2 the
    # gate must block the 3rd/4th symbol's entry each cross-cycle, so STRICTLY
    # fewer total positions open than an effectively-ungated run (max_open=99).
    gated = _run(symbols=("BTC", "ETH", "SOL", "BNB"), config_overrides={"max_open_trades": 2})
    ungated = _run(symbols=("BTC", "ETH", "SOL", "BNB"), config_overrides={"max_open_trades": 99})
    assert gated["total"] < ungated["total"], (
        f"max_open gate did not throttle: gated={gated['total']} ungated={ungated['total']}"
    )
    # And the final open count never exceeds the cap.
    assert gated["open"] <= 2


def test_warmup_gate_blocks_until_warm():
    # Huge warmup → no entry can pass the gate → zero positions.
    out = _run(config_overrides={"warmup_bars": 10_000})
    assert out["total"] == 0
