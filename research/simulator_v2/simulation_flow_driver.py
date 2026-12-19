"""Deterministic passive observation; never dispatches a trading order."""
from terminal.market_data.pattern_flow_observer import PatternFlowObserver
from research.simulator_v2.simulation_flow_hub import SimulationFlowHub


class UnavailableHistoricalREST:
    def __init__(self):
        self.requests = []

    def get(self, url, *, params, **kwargs):
        self.requests.append((url, dict(params)))
        raise RuntimeError("INDEPENDENT_HISTORICAL_REST_UNAVAILABLE")

    def close(self):
        pass


class SimulationFlowDriver:
    def __init__(self, ingress, database_path, *, select_candidate_ids,
                 box_capture_path, simulation_account):
        self.ingress = ingress
        self.hub = SimulationFlowHub(ingress)
        self.rest = UnavailableHistoricalREST()
        self.notifications = []
        self.observer = PatternFlowObserver(
            self.hub, self.rest, database_path,
            clock_ms=ingress.clock_ms, box_capture_path=box_capture_path,
            simulation_account=simulation_account)
        self.observer.bind_native_monitor_selection(select_candidate_ids)
        self.observer.bind_box_entry_callback(self._notify)
        self._next_pass = None

    def _notify(self, *args, **kwargs):
        self.notifications.append((args, kwargs))

    def publish(self, event):
        self.ingress.publish(event)
        now = self.ingress.clock_ms()
        if self._next_pass is not None and now < self._next_pass:
            return None
        self._next_pass = now + 8000
        count = self.observer.once(include_recent=True)
        return {
            "decision_ms": now,
            "legacy_certificates": count,
            "native_stages": dict(self.observer._native_stage_counts),
            "rest_requests": len(self.rest.requests),
            "notifications": len(self.notifications),
        }

    def close(self):
        self.observer.close()
