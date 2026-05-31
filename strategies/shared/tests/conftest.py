"""pytest configuration for strategies.shared.tests.

Adds an autouse fixture that resets the module-level monotonic counters in
strategies.shared.tests._fixtures before every test. Tests that assert
against specific counter formats or rely on counter starting at 1 stay
deterministic regardless of test execution order.

Resolves audit LEGIT 6 (counter pollution risk).
"""
from __future__ import annotations

from itertools import count

import pytest

from strategies.shared.tests import _fixtures as _fixtures_mod


@pytest.fixture(autouse=True)
def _reset_fixture_counters():
    """Reset monotonic ID counters in _fixtures.py before each test.

    Module-level ``_client_order_counter`` / ``_trade_counter`` survive
    across tests by default (Python imports are cached). Re-binding the
    module attribute is safe because the ``_next_*`` helpers look up the
    counter via module-global lookup at call time, not via closure.
    """
    _fixtures_mod._client_order_counter = count(1)
    _fixtures_mod._trade_counter = count(1)
    yield
