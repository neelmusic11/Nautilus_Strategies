"""Regression: no active strategy module may call ``self._pg.log_trade_open(``
directly. All trade-open persistence must go through
``strategies.shared.trade_logging.record_open()`` so that:

  * dry-run paths can never pass ``qty=0.0`` / ``qty=None`` (which the
    SDK's ``log_trade_open`` started rejecting on 2026-04-16);
  * strategy code can drop the ``if self._pg:`` guard;
  * one place owns the optional-kwarg forwarding contract
    (``stop_at_entry``, ``nt_position_id``, …).

This test backstops the migration completed across S6, S1 V1C, S1 V1.2
and S11 — eight call sites refactored — and prevents future strategies
from re-introducing the direct-SDK pattern by accident (e.g. when
copy-pasting from an archived module).
"""
from __future__ import annotations

from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
STRATEGIES_DIR = REPO_ROOT / "strategies"

# Folders whose contents are intentionally excluded from the contract.
# ``archived/`` holds frozen Copy_* modules kept for git history; the
# ``shared/trade_logging.py`` wrapper itself owns the one legitimate
# call to ``pg.log_trade_open(``.
EXCLUDED_PARTS = {"archived", "__pycache__", "_template"}
EXCLUDED_FILES = {STRATEGIES_DIR / "shared" / "trade_logging.py"}

LEGACY_PATTERN = "self._pg.log_trade_open("


def _active_strategy_files() -> list[Path]:
    files: list[Path] = []
    for path in STRATEGIES_DIR.rglob("*.py"):
        if any(part in EXCLUDED_PARTS for part in path.parts):
            continue
        if path in EXCLUDED_FILES:
            continue
        files.append(path)
    return sorted(files)


def test_active_strategy_files_were_discovered() -> None:
    """Sanity check — if the glob returns nothing the assertion below is
    vacuous and the test would pass even with a regression."""
    files = _active_strategy_files()
    assert files, f"no active strategy files found under {STRATEGIES_DIR}"
    # We expect at least the four production strategy modules.
    names = {f.name for f in files}
    expected = {
        "AdaptiveTrendV11_NT.py",
        "VisionDonchianV1C_NT.py",
        "VisionDonchianV1_2_NT.py",
        "Newstrategy4dcaCTL_NT.py",
    }
    missing = expected - names
    assert not missing, f"expected strategy files not discovered: {missing}"


@pytest.mark.parametrize("path", _active_strategy_files(), ids=lambda p: p.name)
def test_no_direct_log_trade_open_call(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert LEGACY_PATTERN not in text, (
        f"{path.relative_to(REPO_ROOT)} still calls "
        f"`{LEGACY_PATTERN}` directly. Route through "
        f"`strategies.shared.trade_logging.record_open()` instead."
    )
