from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.historical_dispatch_gate import HistoricalDispatchGate


def test_dispatch_wait_requires_explicit_resume():
    gate = HistoricalDispatchGate()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(gate.wait, 0.02)
        try:
            seconds, resumed = gate.requests.get(timeout=5)
            assert seconds == 0.02
            assert not future.done()
            resumed.set()
            future.result(timeout=5)
        finally:
            gate.close()


def test_dispatch_wait_aborts_on_close():
    gate = HistoricalDispatchGate()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(gate.wait, 0.02)
        try:
            gate.requests.get(timeout=5)
        finally:
            gate.close()
        with pytest.raises(RuntimeError, match="closed"):
            future.result(timeout=5)


def test_dispatch_pump_preserves_minute_boundary():
    from threading import Event
    from types import SimpleNamespace
    from tests.historical_dispatch_gate import HistoricalDispatchPump

    gate = HistoricalDispatchGate()
    now = [59990]
    calls = []
    resumed = Event()
    gate.requests.put((0.02, resumed))

    def advance(boundary):
        calls.append(boundary)
        now[0] = boundary

    replay = SimpleNamespace(advance_wait_before=advance)
    pump = HistoricalDispatchPump(gate, replay, lambda: now[0])
    pump.receive()

    assert pump.advance_before(60000) is False
    assert not resumed.is_set()
    assert pump.advance_before(120000) is True
    assert resumed.is_set()
    assert calls == [60000, 60010]


def test_dispatch_pump_does_not_invent_clock_progress():
    from threading import Event
    from types import SimpleNamespace
    from tests.historical_dispatch_gate import HistoricalDispatchPump

    gate = HistoricalDispatchGate()
    resumed = Event()
    gate.requests.put((0.02, resumed))
    replay = SimpleNamespace(advance_wait_before=lambda *a, **kw: None)
    pump = HistoricalDispatchPump(gate, replay, lambda: 1000)
    pump.receive()

    assert pump.advance_before(60000) is False
    assert not resumed.is_set()


def test_empty_interval_clock_preserves_book():
    from research.simulator_v2.causal_ingress import CausalIngress

    ingress = CausalIngress("AXISUSDT")
    with pytest.raises(RuntimeError):
        ingress._advance_empty_interval(1000)

    ingress._tick = 10000
    book = ingress.current_book_state
    generation = ingress.current_book_generation

    ingress._advance_empty_interval(1020)
    assert ingress.clock_ms() == 1020
    assert ingress.current_book_state is book
    assert ingress.current_book_generation == generation

    for invalid in (1019, 1020.5, True):
        with pytest.raises(ValueError):
            ingress._advance_empty_interval(invalid)

    assert ingress.clock_ms() == 1020


def test_wait_cursor_preserves_boundary_event():
    from types import SimpleNamespace
    from research.simulator_v2.causal_ingress import CausalIngress
    from research.simulator_v2.historical_execution_flow import (
        HistoricalExecutionFlowReplay,
    )

    event = SimpleNamespace(tick=10200)
    replay = HistoricalExecutionFlowReplay([event], end_ms=1100)
    ingress = CausalIngress("AXISUSDT")
    ingress._tick = 10000

    replay._ingress = ingress
    replay._start = 1000
    replay._driver = object()
    replay._robot = SimpleNamespace(current_candidate_id=None)

    delivered = []

    def deliver(bucket, *, decide):
        assert decide is False
        delivered.extend(bucket)
        ingress._tick = bucket[-1].tick
        ingress.advance_decision_cut(bucket[-1].tick // 10 + 1)

    replay._deliver = deliver

    replay.advance_wait_before(1010)
    assert ingress.clock_ms() == 1010
    assert delivered == []
    assert replay._pending_bucket == (event,)

    replay.advance_wait_before(1020)
    assert ingress.clock_ms() == 1020
    assert delivered == []
    assert replay._pending_bucket == (event,)

    replay.advance_wait_before(1021)
    assert ingress.clock_ms() == 1021
    assert delivered == [event]
    assert replay._pending_bucket is None

    with pytest.raises(ValueError):
        replay.advance_wait_before(1020)

    with pytest.raises(ValueError):
        replay.advance_wait_before(1102)


def test_dispatch_pump_with_causal_cursor():
    from threading import Event
    from types import SimpleNamespace
    from tests.historical_dispatch_gate import HistoricalDispatchPump
    from research.simulator_v2.causal_ingress import CausalIngress
    from research.simulator_v2.historical_execution_flow import (
        HistoricalExecutionFlowReplay,
    )

    ingress = CausalIngress("AXISUSDT")
    ingress._tick = 599900
    replay = HistoricalExecutionFlowReplay([], end_ms=120000)
    replay._ingress = ingress
    replay._start = 59990
    replay._driver = object()
    replay._robot = SimpleNamespace(current_candidate_id=None)

    gate = HistoricalDispatchGate()
    resumed = Event()
    gate.requests.put((0.02, resumed))
    pump = HistoricalDispatchPump(gate, replay, ingress.clock_ms)
    pump.receive()

    assert pump.advance_before(60000) is False
    assert ingress.clock_ms() == 60000
    assert not resumed.is_set()

    assert pump.advance_before(120000) is True
    assert ingress.clock_ms() == 60010
    assert resumed.is_set()
    assert replay.decision_count == 0
    assert replay.processed == 0
