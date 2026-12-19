"""Passive historical observation, never execution or historical receipt authority."""
from research.simulator_v2.causal_ingress import CausalIngress


class PassiveFlowReplay:
    def __init__(self, events, *, end_ms):
        self.events = iter(events)
        self.end_ms = end_ms
        self.decisions = []
        self.candidate_id = None
        self.processed = 0

    def __call__(self, robot, observation):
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
        try:
            for event in self.events:
                if event.available_ms > self.end_ms:
                    break
                self.processed += 1
                if event.tick < start * 10:
                    ingress.publish(event)
                    driver.rest.observe(event)
                    continue
                decision = driver.publish(event)
                if decision is not None:
                    self.decisions.append(decision)
            if not self.decisions:
                raise RuntimeError("no post-preparation observer pass")
        finally:
            driver.close()
