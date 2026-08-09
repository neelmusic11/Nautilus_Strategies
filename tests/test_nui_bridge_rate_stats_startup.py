from __future__ import annotations

from pathlib import Path


BRIDGE = (
    Path(__file__).resolve().parents[1]
    / "strategies" / "shared" / "nui_bridge_actor.py"
)


def _method_body(src: str, signature: str) -> str:
    i = src.index(signature)
    nxt = src.find("\n    def ", i + len(signature))
    return src[i: nxt if nxt != -1 else len(src)]


def test_on_start_seeds_rate_stats_before_periodic_timer_refresh():
    body = _method_body(BRIDGE.read_text(encoding="utf-8"), "def on_start(self)")

    seed_idx = body.find("self._publish_rate_stats()")
    timer_idx = body.find('name="nui_bridge_calc_stats"')
    data_signal_idx = body.find('topic="data.signals.*"')

    assert seed_idx != -1, (
        "NUIBridgeActor.on_start must seed RiskEngine rate stats immediately; "
        "otherwise the Health page can show empty submit/modify utilization "
        "until the 15-minute portfolio-stats timer fires."
    )
    assert timer_idx != -1 and seed_idx > timer_idx
    assert data_signal_idx != -1 and seed_idx < data_signal_idx
