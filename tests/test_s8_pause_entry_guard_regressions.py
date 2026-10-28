"""S8 operator pause regressions.

S8 can defer entry signals through the G7 volume-sort queue.  Operator pause
must block both direct entries and queued entries; otherwise a paused strategy
can continue opening positions after a pause/force_exit command.
"""

from types import SimpleNamespace

from strategies.S8.S8_ElliotV5HO_5m_Binance.ElliotV5HO_5m_NT import ElliotV5HO_NT


def test_entries_paused_reads_nui_client_pause_state():
    strategy = SimpleNamespace(_nui_client=SimpleNamespace(is_paused=True))

    assert ElliotV5HO_NT._entries_paused(strategy) is True


def test_flush_signal_queue_drops_pending_entries_while_paused():
    opened = []
    strategy = SimpleNamespace(
        _nui_client=SimpleNamespace(is_paused=True),
        _signal_queue={1: [{"sym": "BTC", "bar": SimpleNamespace(close=100.0), "volume": 1000.0}]},
        _positions={},
        _peak={},
        cfg=SimpleNamespace(max_open_trades=5),
        _open_position=lambda sym, bar: opened.append((sym, bar)),
    )
    strategy._entries_paused = lambda: ElliotV5HO_NT._entries_paused(strategy)

    ElliotV5HO_NT._flush_signal_queue(strategy, current_ts_nanos=2)

    assert opened == []
    assert strategy._signal_queue == {}


def test_flush_signal_queue_still_opens_entries_when_not_paused():
    opened = []
    bar = SimpleNamespace(close=100.0)
    strategy = SimpleNamespace(
        _nui_client=SimpleNamespace(is_paused=False),
        _signal_queue={1: [{"sym": "BTC", "bar": bar, "volume": 1000.0}]},
        _positions={},
        _peak={},
        cfg=SimpleNamespace(max_open_trades=5),
        _count_open_positions=lambda: 0,
        _open_position=lambda sym, queued_bar: opened.append((sym, queued_bar)),
    )
    strategy._entries_paused = lambda: ElliotV5HO_NT._entries_paused(strategy)

    ElliotV5HO_NT._flush_signal_queue(strategy, current_ts_nanos=2)

    assert opened == [("BTC", bar)]
    assert strategy._peak == {"BTC": 100.0}
