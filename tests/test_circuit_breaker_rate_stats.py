from __future__ import annotations

from datetime import timedelta

from strategies.shared import circuit_breaker


class _FakeThrottler:
    recv_count = 7
    sent_count = 5
    qsize = 2
    is_limiting = True


class _FakeRiskEngine:
    _order_submit_throttler = _FakeThrottler()
    _order_modify_throttler = _FakeThrottler()

    def max_order_submit_rate(self):
        return 30, timedelta(seconds=1)

    def max_order_modify_rate(self):
        return 12, timedelta(milliseconds=500)


def test_get_rate_stats_accepts_nt_timedelta_intervals():
    circuit_breaker._bind_for_test(_FakeRiskEngine())
    try:
        stats = circuit_breaker.get_rate_stats()
    finally:
        circuit_breaker._unbind()

    assert stats["submit"]["limit"] == 30
    assert stats["submit"]["interval_secs"] == 1.0
    assert stats["submit"]["recv_count"] == 7
    assert stats["submit"]["sent_count"] == 5
    assert stats["submit"]["qsize"] == 2
    assert stats["submit"]["is_limiting"] is True
    assert stats["modify"]["limit"] == 12
    assert stats["modify"]["interval_secs"] == 0.5
