"""S3 live capacity-drift regression guards.

These tests protect the long-only 10-slot design from the live failure where
an exit submission freed a slot before the close was confirmed.
"""

from __future__ import annotations

import ast
from pathlib import Path


SRC = Path(__file__).resolve().parents[1] / "MacheteV8b_NT.py"


def _source() -> str:
    return SRC.read_text()


def _method_source(name: str) -> str:
    tree = ast.parse(_source())
    lines = _source().splitlines()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return "\n".join(lines[node.lineno - 1 : node.end_lineno])
    raise AssertionError(f"method {name!r} not found")


def test_close_submission_does_not_free_capacity_slot() -> None:
    close_src = _method_source("_close_position")

    assert "register_pending_exit" in close_src
    assert "self.submit_order(close_order" in close_src
    assert "self._positions.pop(canon, None)" not in close_src
    assert "keeping capacity slot consumed" in close_src


def test_entry_paths_use_effective_open_count() -> None:
    process_src = _method_source("_process_15m")
    flush_src = _method_source("_flush_signal_queue")

    assert "open_count = self._effective_open_count()" in process_src
    assert "self._effective_open_count() >= self.cfg.max_open_trades" in flush_src
    assert "self._has_open_or_pending" in process_src
    assert "self._has_open_or_pending" in flush_src


def test_pg_boot_seed_counts_existing_live_rows() -> None:
    start_src = _method_source("on_start")
    seed_src = _method_source("_seed_positions_from_pg")
    count_src = _method_source("_effective_open_count")
    refresh_src = _method_source("_refresh_pg_recovered_positions")

    assert "recovered_open_symbols = self._seed_positions_from_pg()" in start_src
    assert "load_open_positions_from_pg" in seed_src
    assert "self._positions[canon]" in seed_src
    assert "self._pg_recovered_symbols.add(canon)" in seed_src
    assert "self._refresh_pg_recovered_positions()" in count_src
    assert "cache_and_pending = self._cache_open_count() + len(" in count_src
    assert "max(cache_and_pending, len(self._effective_open_symbols()))" in count_src
    assert "self._positions.pop(canon, None)" in refresh_src
    assert "self._cache_has_open_symbol(canon)" in refresh_src


def test_nt_cache_position_checks_are_strategy_scoped() -> None:
    process_src = _method_source("_process_15m")
    cache_symbol_src = _method_source("_cache_has_open_symbol")
    open_src = _method_source("_open_position")
    close_src = _method_source("_close_position")

    for src in (process_src, cache_symbol_src, open_src):
        assert "positions_open(instrument_id=inst_id)" not in src
        assert "strategy_id=self.id" in src
        assert "instrument_id=inst_id" in src

    assert "strategy_id=self.id" in close_src
