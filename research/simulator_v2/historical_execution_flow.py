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
        if not robot.current_candidate_id:
            raise RuntimeError("missing native candidate")
        self._begin(robot, observation.symbol)

    def begin_before_admission(self, robot):
        """Start the same owner feed before Scanner/PAPER_AUTO has a candidate.

        Only a new, empty quote-owner run may use this route. This provides
        observed owner ingress, NOT evidence of archive capture completeness
        or permission to admit. The native driver still selects APPROVED only.
        """
        venue = robot.session.exchange
        if (robot.current_candidate_id is not None
                or not venue.account_quote_protection_enabled
                or robot.robot_protection_coverage_roles()
                or robot.session.account.fills or venue.events
                or venue.pending is not None or venue.active_protection is not None
                or venue.robot_limits or venue.robot_markets
                or venue.robot_stop is not None):
            raise ValueError("pre-admission replay requires an empty quote-owner run")
        self._begin(robot, robot.session.account.symbol)

    def _begin(self, robot, symbol):
        if self._start is not None:
            raise RuntimeError("historical execution replay accepts one candidate")
        if robot.session.exchange.execution_mode != "HISTORICAL_L2":
            raise ValueError("historical execution replay requires HISTORICAL_L2")
        if symbol != robot.session.account.symbol:
            raise ValueError("historical execution replay symbol mismatch")
        start = robot.virtual_clock_ms()
        if self.end_ms <= start:
            raise ValueError("historical execution replay ends before candidate preparation")
        ingress = CausalIngress(symbol)
        driver = robot.create_passive_flow_driver(ingress, history=self.history)
        self.candidate_id = robot.current_candidate_id
        self._robot = robot
        self._driver = driver
        self._ingress = ingress
        self._start = start

    def _sync_candidate(self):
        candidate = self._robot.current_candidate_id
        if self.candidate_id is None:
            self.candidate_id = candidate
        elif candidate != self.candidate_id:
            raise RuntimeError("historical execution replay candidate changed")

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
                "quote-owner historical execution requires one unambiguous L2 book "
                f"at {stamp} (books={len(books)}, trades={len(trades)})"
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
        if self.candidate_id is None:
            # Feed protection before admission, without running any entry
            # decision pass or consuming the native observer's pass schedule.
            return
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
            self._sync_candidate()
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
