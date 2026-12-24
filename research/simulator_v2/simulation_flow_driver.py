"""Deterministic passive observation; never dispatches a trading order."""
from collections import deque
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


class ModeledRecentREST(UnavailableHistoricalREST):
    """Archive prefix, not independent exchange evidence.

    /v5/market/kline is served from verified HistoryChunk candles with the
    forming minute cut off by the virtual clock; every payload is stamped
    MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT so it can never be certified as
    independent exchange evidence.
    """
    def __init__(self, symbol, clock_ms, history=()):
        super().__init__()
        self.symbol = symbol
        self.clock_ms = clock_ms
        self.history = tuple(history or ())
        self.rows = deque(maxlen=1000)
        self.sequence = 0

    @staticmethod
    def _response(payload):
        class Response:
            status_code = 200
            def raise_for_status(self):
                pass
            def json(self):
                return payload
        return Response()

    def _kline(self, params):
        if (params.get("symbol") != self.symbol
                or params.get("category") != "linear"
                or params.get("interval") != "1"):
            raise RuntimeError("HISTORICAL_ENDPOINT_UNAVAILABLE")
        try:
            start = int(params.get("start"))
            end = int(params.get("end"))
            limit = int(params.get("limit", 1))
        except (TypeError, ValueError):
            raise RuntimeError("HISTORICAL_ENDPOINT_UNAVAILABLE")
        # Only candles fully closed at the virtual clock are served; the
        # forming minute is never presented as a closed M1 fact.
        cutoff = self.clock_ms() // 60_000 * 60_000
        rows = [
            [str(c.start_ms), str(c.open), str(c.high), str(c.low),
             str(c.close), str(c.volume), "0"]
            for chunk in self.history
            if chunk.symbol == self.symbol
            for c in chunk.candles
            if start <= c.start_ms <= end and c.start_ms + c.interval_ms <= cutoff
        ]
        rows.sort(key=lambda row: row[0])
        rows = rows[-limit:]
        return self._response({
            "time": self.clock_ms(), "retCode": 0,
            "result": {"category": "linear", "symbol": self.symbol,
                       "list": rows},
            "simulation_provenance": "MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT",
        })

    def observe(self, event):
        if event.channel != "TRADE":
            return
        row = event.payload
        if row["symbol"] != self.symbol:
            raise ValueError("foreign archive trade")
        self.sequence += 1
        self.rows.append(dict(symbol=self.symbol, execId=row["trdMatchID"],
                              time=str(event.tick // 10), seq=str(self.sequence),
                              side=row["side"], price=str(row["price"]),
                              size=str(row["size"])))

    def get(self, url, *, params, **kwargs):
        self.requests.append((url, dict(params)))
        if url.endswith("/v5/market/kline"):
            return self._kline(params)
        if not url.endswith("/v5/market/recent-trade") or params.get("symbol") != self.symbol or params.get("category") != "linear":
            raise RuntimeError("HISTORICAL_ENDPOINT_UNAVAILABLE")
        limit = int(params.get("limit", 1000))
        if not 1 <= limit <= 1000:
            raise ValueError("invalid recent trade limit")
        payload = {"time": self.clock_ms(), "retCode": 0, "result": {"category": "linear", "list": list(reversed(list(self.rows)[-limit:]))},
                   "simulation_provenance": "MODELED_ARCHIVE_PREFIX_NOT_INDEPENDENT"}
        return self._response(payload)


class SimulationFlowDriver:
    def __init__(self, ingress, database_path, *, select_candidate_ids,
                 box_capture_path, simulation_account, owner_gate=None,
                 history=None, wedge_owner_gate=None):
        if not str(getattr(simulation_account, "value", "")).startswith("simulation:"):
            raise ValueError("flow driver requires isolated SIMULATION account")
        if owner_gate is not None and not callable(owner_gate):
            raise TypeError("owner gate must be callable")
        if wedge_owner_gate is not None and not callable(wedge_owner_gate):
            raise TypeError("wedge owner gate must be callable")
        self.ingress = ingress
        self.hub = SimulationFlowHub(ingress)
        self.rest = ModeledRecentREST(ingress.symbol, ingress.clock_ms,
                                      history=history)
        self.notifications = []
        self.owner_outcomes = []
        self._owner_gate = owner_gate
        self.observer = PatternFlowObserver(
            self.hub, self.rest, database_path,
            clock_ms=ingress.clock_ms, box_capture_path=box_capture_path,
            simulation_account=simulation_account)
        self.observer.bind_native_monitor_selection(select_candidate_ids)
        self.observer.bind_box_entry_callback(self._notify)
        if wedge_owner_gate is not None:
            self.observer.bind_wedge_flow(wedge_owner_gate)
        self._next_pass = None
        self._last_pass_ms = None
        self._trade_wakeup = False

    def _notify(self, *args, **kwargs):
        self.notifications.append((args, kwargs))
        outcome = None if self._owner_gate is None else self._owner_gate(*args, **kwargs)
        self.owner_outcomes.append(outcome)
        return outcome

    def ingest(self, event):
        """Publish one original event without running a decision pass."""
        self.ingress.publish(event)
        self.rest.observe(event)
        if event.channel == "TRADE":
            self._trade_wakeup = True

    def decide(self):
        """Run at most one observer pass at the caller-proven causal cut."""
        now = self.ingress.clock_ms()
        if self._next_pass is not None and now < self._next_pass:
            last_rest = self.observer._last_recent_request_ms
            if not (
                self._trade_wakeup
                and now - self._last_pass_ms >= 1000
                and (last_rest is None or now - last_rest >= 8000)
            ):
                return None
        self._trade_wakeup = False
        self._last_pass_ms = now
        self._next_pass = now + 8000
        count = self.observer.once(include_recent=True)
        return {
            "decision_ms": now,
            "legacy_certificates": count,
            "native_stages": dict(self.observer._native_stage_counts),
            "rest_requests": len(self.rest.requests),
            "notifications": len(self.notifications),
            "owner_outcomes": list(self.owner_outcomes),
        }

    def publish(self, event):
        self.ingest(event)
        return self.decide()

    def close(self):
        self.observer.close()
