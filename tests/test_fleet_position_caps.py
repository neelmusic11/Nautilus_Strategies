from __future__ import annotations

from pathlib import Path
import inspect
from types import SimpleNamespace

import yaml

from strategies.S3.S3_MacheteV8b_Binance.MacheteV8b_NT import MacheteV8b_NT
from strategies.S4.S4_RalliV1_Binance.RalliV1_NT import RalliV1_NTStrategy
from strategies.S5.S5_ElliotV5HO_30m_Binance.ElliotV5HO_30m_NT import (
    ElliotV5HO_30m_NTStrategy,
)
from strategies.S6.S6_AdaptiveTrend_V11_HO_Binance.AdaptiveTrendV11_NT import (
    AdaptiveTrendV11_NTStrategy,
)
from strategies.S8.S8_ElliotV5HO_5m_Binance.ElliotV5HO_5m_NT import (
    ElliotV5HO_NT,
)
from strategies.S8.S8_ElliotV5HO_5m_Binance import ElliotV5HO_5m_NT as s8_module
from strategies.shared.position_recovery import RecoveredOpenTrade
from strategies.S11.S11_ns4dca_Binance.Newstrategy4dcaCTL_NT import (
    Newstrategy4dcaCTL_NTStrategy,
)


ROOT = Path(__file__).resolve().parents[1]


class _CacheWithOpenPositions:
    def __init__(self, count: int) -> None:
        self._positions = [object() for _ in range(count)]

    def positions_open(self, **_kwargs):
        return list(self._positions)


def _shadow_states(count: int) -> dict[str, SimpleNamespace]:
    return {
        f"SYM{index}": SimpleNamespace(entry_price=100.0 + index)
        for index in range(count)
    }


def test_s3_counts_pending_entry_on_top_of_recovered_cache_positions() -> None:
    strategy = SimpleNamespace(
        _refresh_pg_recovered_positions=lambda: None,
        _cache_open_count=lambda: 9,
        _effective_open_symbols=lambda: {"PENDING"},
        _pending_entry_ctx={"pending-1": SimpleNamespace(canon="PENDING")},
    )

    assert MacheteV8b_NT._effective_open_count(strategy) == 10


def test_s4_counts_pending_entry_on_top_of_cache_positions() -> None:
    strategy = SimpleNamespace(
        cache=_CacheWithOpenPositions(9),
        id="S4",
        _states=_shadow_states(10),
        _pending_entry_ctx={"pending-1": SimpleNamespace(canon="SYM9")},
    )

    assert RalliV1_NTStrategy._count_open_positions(strategy) == 10


def test_s5_counts_pending_entry_on_top_of_cache_positions() -> None:
    strategy = SimpleNamespace(
        cache=_CacheWithOpenPositions(9),
        id="S5",
        _states=_shadow_states(10),
        _pending_entry_ctx={"pending-1": SimpleNamespace(canon="SYM9")},
    )

    assert ElliotV5HO_30m_NTStrategy._count_open_positions(strategy) == 10


def test_s8_counts_pending_entry_on_top_of_recovered_cache_positions() -> None:
    strategy = SimpleNamespace(
        cache=_CacheWithOpenPositions(9),
        id="S8",
        _positions={"PENDING": 1.0},
        _pending_entry_ctx={"pending-1": SimpleNamespace(canon="PENDING")},
    )

    assert ElliotV5HO_NT._count_open_positions(strategy) == 10


def test_s8_seeds_restart_capacity_from_existing_pg_recovery(monkeypatch) -> None:
    rows = [
        RecoveredOpenTrade(
            symbol=f"SYM{index}USDT",
            side="buy",
            pos_dir=1,
            qty=1.0,
            entry_price=10.0 + index,
            entry_ts_ns=1,
            nt_position_id=f"S8-SYM{index}-LONG",
        )
        for index in range(9)
    ]
    monkeypatch.setattr(s8_module, "load_open_positions_from_pg", lambda *_: rows)
    strategy = SimpleNamespace(
        _pg=SimpleNamespace(_conn=object()),
        cfg=SimpleNamespace(nui_strategy_id="s8_elliotv5ho_5m_binance_nt"),
        cache=_CacheWithOpenPositions(0),
        id="S8",
        _positions={},
        _pending_entry_ctx={},
    )

    assert ElliotV5HO_NT._seed_positions_from_pg(strategy) == 9
    assert len(strategy._positions) == 9
    assert ElliotV5HO_NT._count_open_positions(strategy) == 9


def test_s8_on_start_seeds_pg_capacity_after_pg_bootstrap() -> None:
    source = inspect.getsource(ElliotV5HO_NT.on_start)

    assert source.index("init_nui_and_pg(self)") < source.index(
        "self._seed_positions_from_pg()"
    )


def test_s6_side_caps_include_pending_entries() -> None:
    open_rows = [
        (object(), SimpleNamespace(direction="long", symbol=f"L{index}"))
        for index in range(9)
    ] + [
        (object(), SimpleNamespace(direction="short", symbol=f"S{index}"))
        for index in range(4)
    ]
    strategy = SimpleNamespace(
        _cfg=SimpleNamespace(dry_run=False),
        iter_open_positions=lambda: iter(open_rows),
        _pending_entry_ctx={
            "pending-long": SimpleNamespace(direction="long", symbol="L9"),
            "pending-short": SimpleNamespace(direction="short", symbol="S4"),
        },
    )

    assert AdaptiveTrendV11_NTStrategy._get_long_short_counts(strategy) == (10, 5)


def test_s11_cap_includes_pending_entries() -> None:
    strategy = SimpleNamespace(
        _cfg=SimpleNamespace(dry_run=False),
        open_position_count=lambda: 9,
        _pending_entry_ctx={"pending-1": SimpleNamespace()},
    )

    assert Newstrategy4dcaCTL_NTStrategy._get_open_count(strategy) == 10


def test_demo_configs_use_requested_capacity_and_submit_to_demo() -> None:
    config_paths = {
        "s3": "strategies/S3/S3_MacheteV8b_Binance/strategy_config.yaml",
        "s4": "strategies/S4/S4_RalliV1_Binance/strategy_config.yaml",
        "s5": "strategies/S5/S5_ElliotV5HO_30m_Binance/strategy_config.yaml",
        "s6": "strategies/S6/S6_AdaptiveTrend_V11_HO_Binance/at_v11_ho_nt_config.yaml",
        "s8": "strategies/S8/S8_ElliotV5HO_5m_Binance/strategy_config.yaml",
        "s11": "strategies/S11/S11_ns4dca_Binance/ns4dca_ctl_nt_config.yaml",
    }
    configs = {
        name: yaml.safe_load((ROOT / relative_path).read_text())["strategy"]
        for name, relative_path in config_paths.items()
    }

    assert all(config["dry_run"] is False for config in configs.values())
    for name in ("s3", "s4", "s5", "s8", "s11"):
        assert configs[name]["max_open_trades"] == 10
    assert configs["s6"]["max_long_trades"] == 10
    assert configs["s6"]["max_short_trades"] == 5
