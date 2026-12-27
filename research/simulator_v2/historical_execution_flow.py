"""Causal historical L2 delivery for an explicitly execution-capable replay.

Unlike PassiveFlowReplay this adapter may advance VirtualExchange.  It never
invents cross-channel ordering: every integer-millisecond bucket is complete
before the venue sees it, and mixed BOOK/TRADE buckets use the venue's
fail-closed ambiguity gate.
"""
from robot_entry_flow_evidence import normalize_bybit_taker_print

from research.simulator_v2.causal_ingress import CausalIngress


class HistoricalExecutionFlowReplay:
    def __init__(self, events, *, end_ms, history=(), retain_decisions=True):
        self.events = iter(events)
        self.end_ms = end_ms
        self.history = tuple(history or ())
        if type(retain_decisions) is not bool:
            raise TypeError("retain_decisions must be boolean")
        self.retain_decisions = retain_decisions
        self.decisions = []
        self.decision_count = 0
        self.candidate_id = None
        self.processed = 0
        self._robot = None
        self._driver = None
        self._ingress = None
        self._start = None
        self._pending_event = None
        self._pending_bucket = None

    def begin(self, robot, observation):
        if self.candidate_id is not None:
            raise RuntimeError("historical execution replay accepts one candidate")
        if robot.session.exchange.execution_mode != "HISTORICAL_L2":
            raise ValueError("historical execution replay requires HISTORICAL_L2")
        self.candidate_id = robot.current_candidate_id
        if not self.candidate_id:
            raise RuntimeError("missing native candidate")
        start = robot.virtual_clock_ms()
        if self.end_ms <= start:
            raise ValueError("historical execution replay ends before candidate preparation")
        ingress = CausalIngress(observation.symbol)
        self._robot = robot
        self._driver = robot.create_passive_flow_driver(ingress, history=self.history)
        self._ingress = ingress
        self._start = start

    def _next_bucket(self):
        first = self._pending_event
        self._pending_event = None
        if first is None:
            first = next(self.events, None)
        if first is None:
            return None
        stamp = first.tick // 10
        bucket = [first]
        while True:
            event = next(self.events, None)
            if event is None:
                break
            if event.tick // 10 != stamp:
                self._pending_event = event
                break
            bucket.append(event)
            if len(bucket) > 4000:
                raise ValueError("historical execution bucket budget exceeded")
        return tuple(bucket)

    def _deliver(self, bucket):
        books, trades = [], []
        for event in bucket:
            self._driver.ingest(event)
            self.processed += 1
            if event.channel == "L2":
                state = self._ingress.current_book_state
                if state is None:
                    raise RuntimeError("historical L2 reconstruction produced no state")
                books.append(state)
            else:
                trade = normalize_bybit_taker_print(
                    event.payload, layout="PUBLIC_TRADE_ARCHIVE",
                )
                if trade.event_ms != event.tick // 10:
                    raise ValueError("historical trade tick normalization disagrees")
                trades.append(trade)

        stamp = bucket[0].tick // 10
        venue = self._robot.session.exchange
        # Reject ambiguous quote-owner buckets before any venue mutation.
        # A post-commit rejection would leave unowned native receipts behind.
        if (venue.account_quote_protection_enabled and books
                and (trades or len(books) != 1)):
            raise ValueError(
                "quote-owner historical execution requires one unambiguous L2 book"
            )
        fill_index = len(self._robot.session.account.fills)
        event_index = len(venue.events)
        if books and trades:
            venue.on_historical_same_ms_inert_bucket(
                books=tuple(books), trades=tuple(trades),
            )
        elif books:
            for book in books:
                venue.on_historical_book(book)
        else:
            venue.on_historical_trade_batch(tuple(trades))
        fills = self._robot.session.account.fills[fill_index:]
        receipt_events = tuple(
            event for event in venue.events[event_index:]
            if event.kind in {"FILLED", "PARTIALLY_FILLED", "STOP_FILLED", "TAKE_FILLED"}
        )
        # Quote-owner replay is an explicit opt-in. The complete single-book
        # bucket is the only supported causal boundary: mixed or multiple-book
        # buckets cannot prove which residual depth belongs to the owner.
        if venue.account_quote_protection_enabled and books:
            self._robot.after_historical_book_with_protection(
                books[0],
                source_generation=self._ingress.current_book_generation,
                fills=tuple(fills), events=receipt_events,
            )
        elif fills or receipt_events:
            self._robot.after_historical_events(tuple(fills), receipt_events)

        cut = stamp + 1
        self._ingress.advance_decision_cut(cut)
        decision = self._driver.decide()
        if decision is not None:
            self.decision_count += 1
            if self.retain_decisions:
                self.decisions.append(decision)

    def advance_before(self, boundary_ms):
        if self._driver is None:
            raise RuntimeError("historical execution replay is not active")
        boundary = min(boundary_ms, self.end_ms + 1)
        while True:
            bucket = self._pending_bucket
            self._pending_bucket = None
            if bucket is None:
                bucket = self._next_bucket()
            if bucket is None:
                return
            if max(event.available_ms for event in bucket) >= boundary:
                self._pending_bucket = bucket
                return
            if all(event.tick < self._start * 10 for event in bucket):
                for event in bucket:
                    self._driver.ingest(event)
                    self.processed += 1
                continue
            if any(event.tick < self._start * 10 for event in bucket):
                raise ValueError("historical execution bucket straddles admission")
            self._deliver(bucket)

    def close(self):
        if self._driver is not None:
            driver, self._driver = self._driver, None
            driver.close()
        self._robot = None

    def __call__(self, robot, observation):
        self.begin(robot, observation)
        try:
            self.advance_before(self.end_ms + 1)
            if not self.decision_count:
                raise RuntimeError("no post-preparation historical execution pass")
        finally:
            self.close()
