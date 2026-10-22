from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
from pathlib import Path

import pytest


RUNNER_PATH = Path(__file__).resolve().parents[1] / "strategies" / "run.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("nt_v3_runner_dbv3_scope", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _Connection:
    def close(self):
        return None


def _run_gate(monkeypatch, *, account: str, missing: str | None = None):
    runner = _load_runner()
    queries: list[str] = []
    monkeypatch.setattr(runner, "_read_dsn_from_file_env", lambda *_args: ("dsn", "test"))
    monkeypatch.setattr(runner, "_pg_connect", lambda _dsn: _Connection())
    monkeypatch.setattr(runner, "_pg_table_exists", lambda *_args: True)

    def max_ts(_conn, query, _params):
        queries.append(query)
        if missing and missing in query:
            return None
        return datetime.now(timezone.utc)

    monkeypatch.setattr(runner, "_pg_max_ts", max_ts)
    runner.run_dbv3_startup_gates(mode="demo", account=account)
    return queries


def test_futures_gate_does_not_require_unrelated_spot_5m_history(monkeypatch):
    queries = _run_gate(monkeypatch, account="futures")

    assert any("timeframe='6h'" in query for query in queries)
    assert any("timeframe='1h'" in query for query in queries)
    assert not any("candles_5m" in query for query in queries)


def test_spot_gate_requires_only_spot_5m_history(monkeypatch):
    queries = _run_gate(monkeypatch, account="spot")

    assert any("candles_5m" in query for query in queries)
    assert not any("timeframe='6h'" in query for query in queries)
    assert not any("timeframe='1h'" in query for query in queries)


def test_dual_gate_requires_both_futures_and_spot_history(monkeypatch):
    with pytest.raises(SystemExit):
        _run_gate(monkeypatch, account="dual", missing="candles_5m")

