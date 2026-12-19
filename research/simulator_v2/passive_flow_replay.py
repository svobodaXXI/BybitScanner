"""Passive historical observation, never execution or historical receipt authority."""
from research.simulator_v2.causal_ingress import CausalIngress


class PassiveFlowReplay:
    def __init__(self, events, *, end_ms):
        self.events = iter(events)
        self.end_ms = end_ms
        self.decisions = []
        self.candidate_id = None
        self.processed = 0
        self._driver = None
        self._ingress = None
        self._start = None
        self._pending_event = None

    def begin(self, robot, observation):
        if self.candidate_id is not None:
            raise RuntimeError("passive replay accepts one candidate")
        self.candidate_id = robot.current_candidate_id
        if not self.candidate_id:
            raise RuntimeError("missing native candidate")
        start = robot.virtual_clock_ms()
        if self.end_ms <= start:
            raise ValueError("passive replay ends before candidate preparation")
        ingress = CausalIngress(observation.symbol)
        driver = robot.create_passive_flow_driver(ingress)
        self._driver = driver
        self._ingress = ingress
        self._start = start

    def advance_before(self, boundary_ms):
        if self._driver is None:
            raise RuntimeError("passive replay is not active")
        boundary = min(boundary_ms, self.end_ms + 1)
        while True:
            event = self._pending_event
            if event is None:
                event = next(self.events, None)
            if event is None:
                return
            if event.available_ms >= boundary:
                self._pending_event = event
                return
            self._pending_event = None
            self.processed += 1
            if event.tick < self._start * 10:
                self._ingress.publish(event)
                self._driver.rest.observe(event)
                continue
            decision = self._driver.publish(event)
            if decision is not None:
                self.decisions.append(decision)

    def close(self):
        if self._driver is not None:
            driver, self._driver = self._driver, None
            driver.close()

    def __call__(self, robot, observation):
        self.begin(robot, observation)
        try:
            self.advance_before(self.end_ms + 1)
            if not self.decisions:
                raise RuntimeError("no post-preparation observer pass")
        finally:
            self.close()
