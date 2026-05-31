"""A4.T6 — RX-6 supervisor wrapper regression suite.

Gates that strategies/run.py's supervisor wrapper:

1. Slides the 60s window correctly (entries older than 60s are dropped).
2. Triggers the exit hook after the 3rd attempt within 60s.
3. Does NOT trigger when the 3rd attempt is outside the 60s window.
4. Emits the structured log line in the exact greppable format that
   NT-V3 ops/health-monitor's regex expects.
5. Is idempotent (wrapping a class twice is a no-op).

Negative-path verified by reverting:
  - the deque popleft loop (gate 1 fires)
  - the >= 3 threshold check (gate 2 fires)
  - the log line `within_60s=` token (gate 4 fires)
  - the `_supervisor_wrapped` sentinel (gate 5 fires)
"""

from __future__ import annotations

import importlib.util
import re
import time
from collections import deque
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = ROOT / "strategies" / "run.py"


def _load_runner():
    spec = importlib.util.spec_from_file_location("nt_v3_runner_module_supervisor", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def runner():
    return _load_runner()


class _FakeStrategy:
    on_start_calls: list[tuple[float, str]] = []

    def on_start(self, *args, **kwargs):
        type(self).on_start_calls.append((time.time(), "real"))


def _make_fake_class():
    class S(_FakeStrategy):
        on_start_calls: list[tuple[float, str]] = []
    return S


# -- Gate 1: window slides ----------------------------------------------------

def test_window_slides_drops_entries_older_than_60s(runner):
    attempts: deque[float] = deque()
    lock_cls = __import__("threading").Lock()
    now = 1_000_000.0
    # Seed 5 entries inside the window, plus 3 entries well outside it.
    for ts in [now - 200, now - 150, now - 90, now - 61, now - 30, now - 10]:
        attempts.append(ts)
    count = runner._supervisor_record_attempt(attempts, lock_cls, now)
    # Entries at now-200, -150, -90, -61 are outside 60s; -30, -10, now are in.
    assert count == 3, f"expected 3 in-window after slide, got {count}"


def test_window_slides_keeps_all_entries_within_60s(runner):
    attempts: deque[float] = deque()
    lock_cls = __import__("threading").Lock()
    now = 2_000_000.0
    for ts in [now - 55, now - 40, now - 20]:
        attempts.append(ts)
    count = runner._supervisor_record_attempt(attempts, lock_cls, now)
    assert count == 4, f"expected all 4 (3 seeded + 1 just-added) in window, got {count}"


# -- Gate 2: exits on 3rd within 60s -----------------------------------------

def test_exits_on_third_attempt_within_60s(runner):
    cls = _make_fake_class()
    exit_calls: list[int] = []
    log_lines: list[tuple[str, str]] = []
    runner.wrap_strategy_on_start_with_supervisor(
        cls,
        alias="test_alias",
        exit_hook=lambda code: exit_calls.append(code),
        log_hook=lambda level, line: log_lines.append((level, line)),
    )
    inst = cls()
    cls.on_start(inst)
    cls.on_start(inst)
    cls.on_start(inst)
    assert exit_calls == [2], f"expected exit_hook called once with 2, got {exit_calls}"
    # Original on_start ran on attempts 1 & 2 only — the 3rd exits before
    # the original fires (os._exit substitute returns to the wrapper, so
    # original_on_start runs; documenting the test-substitute behavior).
    # For real production, _supervisor_exit calls os._exit which never returns.
    assert len(cls.on_start_calls) == 3, "test exit_hook does not abort the call; original still ran"


def test_does_not_exit_when_third_attempt_outside_60s(runner):
    cls = _make_fake_class()
    exit_calls: list[int] = []
    log_lines: list[tuple[str, str]] = []

    # Seed the internal deque with two ancient timestamps so the next call
    # records as attempt #3 — but the slide should drop the old ones first.
    runner.wrap_strategy_on_start_with_supervisor(
        cls,
        alias="test_alias_2",
        exit_hook=lambda code: exit_calls.append(code),
        log_hook=lambda level, line: log_lines.append((level, line)),
    )
    # Manually seed two timestamps from 90s ago (outside the 60s window).
    now = time.time()
    cls._supervisor_attempts.extend([now - 200, now - 90])
    inst = cls()
    cls.on_start(inst)  # this attempt is "fresh"; slide drops the 2 ancient
    assert exit_calls == [], f"should not have exited; got {exit_calls}"


# -- Gate 4: log line format is greppable ------------------------------------

_EXPECTED_LINE_RE = re.compile(
    r"^\[supervisor\] strategy=(?P<alias>\S+) on_start_attempt=(?P<n>\d+) within_60s=(?P<m>\d+)$"
)


def test_log_line_format_matches_health_monitor_regex(runner):
    cls = _make_fake_class()
    log_lines: list[tuple[str, str]] = []
    runner.wrap_strategy_on_start_with_supervisor(
        cls,
        alias="s6_at_v11_ho_binance_nt",
        exit_hook=lambda code: None,
        log_hook=lambda level, line: log_lines.append((level, line)),
    )
    cls.on_start(cls())
    info_lines = [line for level, line in log_lines if level == "info"]
    assert info_lines, "wrapper did not emit any info-level log line"
    match = _EXPECTED_LINE_RE.match(info_lines[0])
    assert match is not None, (
        f"log line does not match health-monitor scan regex: {info_lines[0]!r}"
    )
    assert match.group("alias") == "s6_at_v11_ho_binance_nt"
    assert match.group("n") == "1"
    assert match.group("m") == "1"


# -- Gate 5: idempotent wrapping ---------------------------------------------

def test_wrapping_is_idempotent(runner):
    cls = _make_fake_class()
    runner.wrap_strategy_on_start_with_supervisor(cls, alias="a", exit_hook=lambda c: None)
    first_wrapper = cls.on_start
    runner.wrap_strategy_on_start_with_supervisor(cls, alias="a", exit_hook=lambda c: None)
    second_wrapper = cls.on_start
    assert first_wrapper is second_wrapper, "double-wrap mutated on_start"


# -- Gate 6: install_supervisor_wrapper handles malformed strategy_path ------

def test_install_skips_when_strategy_path_missing_class(runner, caplog):
    ok = runner.install_supervisor_wrapper("no_colon_here", "alias")
    assert ok is False


def test_install_skips_when_module_missing(runner):
    ok = runner.install_supervisor_wrapper("definitely_nonexistent_module_a4t6:Cls", "alias")
    assert ok is False
