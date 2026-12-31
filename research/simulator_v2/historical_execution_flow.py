"""Causal historical L2 delivery for an explicitly execution-capable replay.

Unlike PassiveFlowReplay this adapter may advance VirtualExchange.  It never
invents cross-channel ordering: every integer-millisecond bucket is complete
before the venue sees it, and mixed BOOK/TRADE buckets use the venue's
fail-closed ambiguity gate.
"""
import os
import sys

from robot_entry_flow_evidence import normalize_bybit_taker_print

from research.simulator_v2.causal_ingress import CausalIngress
from research.simulator_v2.replay_performance import ReplayPerformanceMeter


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
        self._performance = None
        self._performance_cut = None
        self._performance_last_print = 0.0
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
        if os.environ.get("REPLAY_PERFORMANCE") == "1":
            self._performance = ReplayPerformanceMeter(start_ms=start, end_ms=self.end_ms)
            self._performance_cut = start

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

    def _deliver(self, bucket, *, decide=True):
        books, trades = [], []
        stamp = bucket[0].tick // 10
        venue = self._robot.session.exchange
        for event in bucket:
            if event.channel == "TRADE":
                trade = normalize_bybit_taker_print(
                    event.payload, layout="PUBLIC_TRADE_ARCHIVE",
                )
                if trade.event_ms != event.tick // 10:
                    raise ValueError("historical trade tick normalization disagrees")
                trades.append(trade)

        # The complete bucket is known for venue preflight, but a fractional
        # print is not available at the earlier integer book-owner boundary.
        # Publish such prints only after receipts and the owner quote, and
        # still run the strategy decision after the entire bucket.
        book_count = sum(event.channel == "L2" for event in bucket)
        late = ()
        early = bucket
        if venue.account_quote_protection_enabled and book_count == 1 and trades:
            early = tuple(event for event in bucket if event.tick == stamp * 10)
            late = tuple(event for event in bucket if event.tick > stamp * 10)
            if early + late != bucket or any(event.channel != "TRADE" for event in late):
                raise ValueError("invalid mixed quote-owner event chronology")
        for event in early:
            self._driver.ingest(event)
            self.processed += 1
            if event.channel == "L2":
                state = self._ingress.current_book_state
                if state is None:
                    raise RuntimeError("historical L2 reconstruction produced no state")
                books.append(state)

        # Multiple original books still have no supported owner sequence.
        if venue.account_quote_protection_enabled and len(books) > 1:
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
        # The venue has accepted the single original book and proved that
        # any mixed public prints cannot change its execution outcome.
        if venue.account_quote_protection_enabled and books:
            self._robot.after_historical_book_with_protection(
                books[0],
                source_generation=self._ingress.current_book_generation,
                fills=tuple(fills), events=receipt_events,
            )
        elif fills or receipt_events:
            self._robot.after_historical_events(tuple(fills), receipt_events)

        for event in late:
            self._driver.ingest(event)
            self.processed += 1

        cut = stamp + 1
        self._ingress.advance_decision_cut(cut)
        if not decide:
            return
        if self.candidate_id is None:
            # Feed protection before admission, without running any entry
            # decision pass or consuming the native observer's pass schedule.
            return
        decision = self._driver.decide()
        if decision is not None:
            self.decision_count += 1
            if self.retain_decisions:
                self.decisions.append(decision)

    def _take_bucket_before(self, boundary):
        # Preserve the complete raw-ms bucket at the boundary.
        # Exact-boundary events belong to the next interval.
        bucket = self._pending_bucket
        self._pending_bucket = None
        if bucket is None:
            bucket = self._next_bucket()
        if bucket is None:
            return None
        if bucket[0].tick // 10 >= boundary:
            self._pending_bucket = bucket
            return None
        return bucket

    def advance_before(self, boundary_ms, *, decide=True):
        if self._driver is None:
            raise RuntimeError("historical execution replay is not active")
        boundary = min(boundary_ms, self.end_ms + 1)
        while True:
            self._sync_candidate()
            bucket = self._take_bucket_before(boundary)
            if bucket is None:
                return
            if all(event.tick < self._start * 10 for event in bucket):
                for event in bucket:
                    self._driver.ingest(event)
                    self.processed += 1
                continue
            if any(event.tick < self._start * 10 for event in bucket):
                raise ValueError("historical execution bucket straddles admission")
            self._deliver(bucket, decide=decide)
            if self._performance is not None:
                self._performance_cut = min(bucket[0].tick // 10 + 1, self.end_ms)
                self._emit_performance()

    def advance_wait_before(self, boundary_ms):
        """Deliver without deciding, then advance across a proven empty tail."""
        if type(boundary_ms) is not int:
            raise TypeError("integer wait boundary required")
        if not self._start <= boundary_ms <= self.end_ms + 1:
            raise ValueError("wait boundary outside replay")
        if boundary_ms < self._ingress.clock_ms():
            raise ValueError("wait boundary regresses causal clock")
        self.advance_before(boundary_ms, decide=False)
        pending = self._pending_bucket
        if pending is not None and pending[0].tick // 10 < boundary_ms:
            raise RuntimeError("undelivered historical event")
        self._ingress._advance_empty_interval(boundary_ms)
        if self._performance is not None:
            self._performance_cut = min(boundary_ms, self.end_ms)
            self._emit_performance()

    def _emit_performance(self, final=False):
        if self._performance is None:
            return
        stats = self._performance.snapshot(self._performance_cut)
        if not final and stats.elapsed_seconds - self._performance_last_print < 5:
            return
        rate = self.processed / max(stats.elapsed_seconds, 1e-9)
        eta = stats.eta_seconds
        try:
            print(
                f"[REPLAY L2] elapsed={stats.elapsed_seconds:.3f}s "
                f"simulated={stats.simulated_seconds / 60:.2f}min "
                f"speed={stats.speed_multiplier or 0:.2f}x "
                f"events={self.processed} events/s={rate:.1f} "
                f"progress={stats.progress_percent:.2f}% "
                f"eta={eta if eta is not None else 'N/A'}",
                file=sys.stderr, flush=True,
            )
        except (OSError, ValueError):
            # Diagnostic output must not interrupt causal delivery.
            pass
        self._performance_last_print = stats.elapsed_seconds

    def close(self):
        if self._performance is not None:
            self._emit_performance(final=True)
            self._performance = None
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
