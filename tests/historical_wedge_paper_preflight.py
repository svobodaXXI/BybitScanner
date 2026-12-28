"""Read-only Wedge archive preflight: conditional PAPER next-quote witness.

Run with the existing AXIS archive runner's arguments, including --paper-auto
and --quote-owner. No live PAPER runtime, orders, DB or account access.
The historical source and owner remain SIMULATION; this is deliberately not
proof of independent REST, live coverage, queue latency or source continuity.
"""
from contextlib import nullcontext
from dataclasses import dataclass
import json
import os
import sys
from unittest.mock import patch

from robot_state_machine import wedge_flow_bounds
from terminal.application.triangle_impulse_entry import wedge_owned_order_identity_valid
from terminal.domain.models import Price, Quantity
from terminal.market_data.passive_box_replay import BoundaryCrossingObservation
from terminal.market_data.pattern_flow_observer import PatternFlowObserver
from terminal.paper.matching import match_limit_order


class _QuoteOnlyContext:
    """Invoke only the canonical event quote/clock checks, conditional on source.

    Never installed on an observer or a runtime. The real source-current gate
    is explicitly NOT evaluated: historical modeled receipts cannot be PAPER
    evidence. The result cannot authorize any order.
    """
    def __init__(self, original):
        self._lock = nullcontext()
        self._boundary_entry_pin = (original, None)

    def _boundary_impulse_source_current(self, *args, **kwargs):
        return True  # Explicit counterfactual, local to this read-only check.

    @staticmethod
    def _boundary_bounds(record, stamp):
        return wedge_flow_bounds(record, stamp, account=record.trading_account_id.value)


def conditional_quote_match(original, committed, order, book, *, ready_version, now_ms):
    if not wedge_owned_order_identity_valid(
            committed, order, account=committed.trading_account_id):
        raise ValueError("unproven durable Wedge order identity")
    if order.status != "open" or order.filled_quantity != 0:
        raise ValueError("preflight requires the original unfilled order")
    if not PatternFlowObserver._boundary_impulse_event_valid(
            _QuoteOnlyContext(original), committed, book,
            ready_version=ready_version, now_ms=now_ms, wedge=True):
        return "QUOTE_FENCED", None
    match = match_limit_order(
        book, side=order.side, limit_price=Price(order.price),
        remaining_quantity=Quantity(order.quantity))
    return ("CONDITIONAL_MATCH" if match is not None else "NO_LIQUIDITY"), match


def strict_paper_crossing_witness(receipt):
    """Report one necessary PAPER chronology predicate, never source authority.

    The SIMULATION-only CR allows the confirming book after the first outside
    print; PAPER's _observe_boundary_crossing requires it strictly after the
    LAST outside print. Do not treat the archive's relaxed join as PAPER.
    """
    crossing = getattr(receipt, "boundary_crossing", None)
    if not isinstance(crossing, BoundaryCrossingObservation):
        return {"status": "UNPROVEN"}
    first = crossing.outside_print_at_ms
    last = crossing.last_outside_print_at_ms
    book = crossing.book_event_at_ms
    if (any(type(stamp) is not int for stamp in (first, last, book))
            or not 0 <= first <= last or book <= first):
        return {"status": "UNPROVEN"}
    return {
        "status": "STRICT_BOOK_AFTER_LAST_PRINT" if book > last else "SIMULATION_ONLY_CHRONOLOGY",
        "first_outside_print_ms": first,
        "last_outside_print_ms": last,
        "confirming_book_event_ms": book,
        "book_minus_last_print_ms": book - last,
    }


@dataclass
class NextQuoteWitness:
    original: object
    committed: object
    order: object
    ready_version: int
    additional_wait_ms: int = 0
    strict_crossing: dict | None = None
    quotes: int = 0
    fenced: int = 0
    no_liquidity: int = 0
    first_quote_ms: int | None = None
    result: dict | None = None

    @property
    def intent(self):
        return self.committed.robot_state["execution"]["wedge_impulse_intent"]

    def observe(self, book):
        if self.result is not None:
            return
        now = book.received_at_ms
        if now < self.intent["decision_ms"]:
            return
        if now > self.intent["expires_at_ms"]:
            self.result = {"status": "NO_MATCH_WITHIN_DEADLINE"}
            return
        if now < self.intent["decision_ms"] + self.additional_wait_ms:
            return
        if self.first_quote_ms is None:
            self.first_quote_ms = now
        self.quotes += 1
        status, match = conditional_quote_match(
            self.original, self.committed, self.order, book,
            ready_version=self.ready_version, now_ms=now)
        if status == "QUOTE_FENCED":
            self.fenced += 1
        elif status == "NO_LIQUIDITY":
            self.no_liquidity += 1
        else:
            self.result = {
                "status": status, "quote_ms": now,
                "source_update_id": book.source_update_id,
                "quantity": str(match.filled_quantity.value),
                "vwap": str(match.vwap.value),
            }

    def report(self):
        return {
            "candidate_id": self.committed.candidate_id,
            "pattern": self.original.signal_snapshot["pattern"],
            "decision_ms": self.intent["decision_ms"],
            "expires_at_ms": self.intent["expires_at_ms"],
            "first_quote_ms": self.first_quote_ms,
            "additional_wait_ms": self.additional_wait_ms,
            "quotes": self.quotes, "fenced": self.fenced,
            "no_liquidity": self.no_liquidity,
            "result": self.result or {"status": "NO_MATCH_OBSERVED"},
            "source": "MODELED_ARCHIVE_NOT_PAPER_AUTHORITY",
            "paper_crossing_chronology": self.strict_crossing or {"status": "UNPROVEN"},
            "limitations": [
                "source_current_assumed_for_quote_check_only",
                "post_commit_wait_sensitivity_only_not_dispatch_or_owner_latency",
                "no_live_coverage_or_portfolio_witness",
                "no_counterfactual_STOP_TAKE_settlement",
            ],
        }


def run_archive_with_native_reservation(archive_main):
    """Select the native first-attempt campaign in this isolated test only.

    The canonical Admission adapter is opt-in. Without this setting it can
    legitimately return ALLOW without creating the reservation that native
    Wedge entry requires. Do not inherit a workstation shell default.
    """
    with patch.dict(os.environ, {"BYBITSCANNER_STOP_REENTRY_AUTO": "1"}):
        print("PREFLIGHT_NATIVE_REENTRY_AUTO 1 (ISOLATED_SIMULATION)", flush=True)
        return archive_main()


def main():
    from research.simulator_v2.axis_rising_wedge_followthrough import main as archive_main
    from research.simulator_v2.robot_sandbox import ConnectedSimulationRobot

    if "--help" in sys.argv or "-h" in sys.argv:
        return archive_main()
    if not {"--paper-auto", "--quote-owner"}.issubset(sys.argv):
        raise SystemExit("preflight requires --paper-auto and --quote-owner")
    witnesses = []
    commit = ConnectedSimulationRobot._commit_simulation_wedge
    deliver = ConnectedSimulationRobot.after_historical_book_with_protection
    arrive = ConnectedSimulationRobot.observe_closed_wedge_paper_auto

    def verify_arrival(robot):
        if not robot.account_id.value.startswith("simulation:"):
            raise RuntimeError("archive arrival requires SIMULATION account")
        results = arrive(robot)
        if any(outcome == "ALLOW" for _, outcome, _ in results):
            candidate_id = robot.current_candidate_id
            attempt = robot._store.get_robot_reentry_attempt_index(
                robot.account_id, candidate_id)
            risk = robot._store.get_robot_reentry_attempt_risk(
                robot.account_id, candidate_id)
            if attempt != 1 or risk is None or not risk.is_finite() or risk <= 0:
                raise RuntimeError("historical ALLOW without first-attempt reservation")
            print("PREFLIGHT_FIRST_ATTEMPT_RESERVED", candidate_id, attempt, risk,
                  flush=True)
        return results

    def capture(robot, original, ready_epoch, **kwargs):
        receipt = kwargs["get_pinned_receipt"](original)
        strict_crossing = strict_paper_crossing_witness(receipt)
        committed = commit(robot, original, ready_epoch, **kwargs)
        if committed is not None:
            if not robot.account_id.value.startswith("simulation:"):
                raise RuntimeError("archive witness requires SIMULATION account")
            intent = committed.robot_state["execution"]["wedge_impulse_intent"]
            order = robot._store.get_paper_limit(intent["order_id"], robot.account_id)
            if not wedge_owned_order_identity_valid(
                    committed, order, account=robot.account_id):
                raise RuntimeError("archive durable Wedge order is unproven")
            # Keep the canonical intent and expiry frozen. This only tests
            # how much later the original quote stream could still match an
            # already committed order, not whether a delayed commit is valid.
            for wait_ms in (0, 500, 1000, 2000, 4000, 4421):
                witnesses.append(NextQuoteWitness(
                    original, committed, order, ready_epoch, additional_wait_ms=wait_ms,
                    strict_crossing=strict_crossing))
        return committed

    def observe(robot, state, **kwargs):
        # Original L2 has already arrived through CausalIngress. Evaluate the
        # counterfactual resting LIMIT before normal historical owner handling;
        # never consume depth, create fills or change simulated state.
        if any(w.result is None for w in witnesses):
            book = robot.market_book(state.symbol)
            if book is None or book.received_at_ms != state.available_at_ms:
                raise RuntimeError("next archive quote identity is unproven")
            for witness in witnesses:
                witness.observe(book)
        return deliver(robot, state, **kwargs)

    with patch.object(ConnectedSimulationRobot, "_commit_simulation_wedge", capture), patch.object(
            ConnectedSimulationRobot, "after_historical_book_with_protection", observe), patch.object(
            ConnectedSimulationRobot, "observe_closed_wedge_paper_auto", verify_arrival):
        run_archive_with_native_reservation(archive_main)
    reports = [w.report() for w in witnesses]
    print("PAPER_NEXT_QUOTE_PREFLIGHT", json.dumps(reports, sort_keys=True), flush=True)
    baseline = [r for r in reports if r["additional_wait_ms"] == 0]
    if not baseline or any(r["result"]["status"] != "CONDITIONAL_MATCH" for r in baseline):
        raise SystemExit("no conditional PAPER next-quote match; do not infer readiness")
    if any(r["paper_crossing_chronology"]["status"] != "STRICT_BOOK_AFTER_LAST_PRINT"
           for r in baseline):
        raise SystemExit("strict PAPER crossing chronology unproven; do not infer readiness")


if __name__ == "__main__":
    main()
