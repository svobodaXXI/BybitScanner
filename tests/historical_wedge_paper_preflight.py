"""Read-only Wedge archive preflight: conditional PAPER next-quote witness.

Run with the existing AXIS archive runner's arguments, including --paper-auto
and --quote-owner. No live PAPER runtime, orders, DB or account access.
The historical source and owner remain SIMULATION; this is deliberately not
proof of independent REST, live coverage, queue latency or source continuity.
"""
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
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


def compare_entry_receipts(fills, quote_result):
    """Compare actual SIMULATION entry fills with conditional PAPER matching.

    This is execution parity only, not source/dispatch/protection authority.
    Zero fills is evidence only when the original deadline was observed.
    """
    historical = [
        {"quote_ms": fill.virtual_time_ms, "quantity": str(fill.quantity),
         "vwap": str(fill.price)}
        for fill in fills
    ]
    status = quote_result["status"]
    if status == "NO_MATCH_WITHIN_DEADLINE":
        verdict = "DIVERGENCE" if historical else "CONDITIONAL_NO_FILL_AGREEMENT"
    elif status != "CONDITIONAL_MATCH":
        verdict = "UNPROVEN"
    elif len(historical) != 1:
        verdict = "DIVERGENCE"
    else:
        actual = historical[0]
        equal = (
            actual["quote_ms"] == quote_result["quote_ms"]
            and Decimal(actual["quantity"]) == Decimal(quote_result["quantity"])
            and Decimal(actual["vwap"]) == Decimal(quote_result["vwap"])
        )
        verdict = "CONDITIONAL_FILL_AGREEMENT" if equal else "DIVERGENCE"
    return {"status": verdict, "simulation_entry_fills": historical,
            "conditional_paper": quote_result}


class _BoundedEntryComplete(Exception):
    """Stop only the isolated archive runner after the original entry deadline."""


def archive_quote_payload(book):
    """Preserve received L2 levels and identity, never synthesize depth."""
    return {
        "symbol": book.symbol.value,
        "health": book.health.value,
        "received_at_ms": book.received_at_ms,
        "source_generation": book.source_generation,
        "source_sequence": book.source_sequence,
        "source_update_id": book.source_update_id,
        "source_event_at_ms": book.source_event_at_ms,
        "source_matching_engine_cts_ms": book.source_matching_engine_cts_ms,
        "available_depth": book.available_depth,
        "bids": [[str(level.price.value), str(level.quantity.value)] for level in book.bids],
        "asks": [[str(level.price.value), str(level.quantity.value)] for level in book.asks],
    }


def append_bounded_quote(capture, book):
    """Keep immutable post-commit books up to the original expiry. No fresh TTL."""
    now = book.received_at_ms
    intent = capture["intent"]
    if now > intent["expires_at_ms"]:
        return False
    if now < intent["decision_ms"]:
        raise RuntimeError("archive quote predates original decision")
    if len(capture["quotes"]) >= 1024:
        raise RuntimeError("bounded entry witness capacity exceeded")
    if capture["quotes"] and now < capture["quotes"][-1]["received_at_ms"]:
        raise RuntimeError("archive book clock moved backwards")
    capture["quotes"].append(archive_quote_payload(book))
    return True


def _archive_json_value(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (Decimal, Fraction)):
        return str(value)
    raise TypeError(f"unserializable original archive fact: {type(value).__name__}")


def write_bounded_entry_witness(path, capture, reports):
    """Exclusive file creation; incomplete attempts never masquerade as proof."""
    payload = {
        **capture,
        "schema": "HISTORICAL_WEDGE_BOUNDED_ENTRY_V1",
        "source": "MODELED_ARCHIVE_NOT_PAPER_AUTHORITY",
        "reports": reports,
        "exit_lifecycle": "NOT_REPLAYED_TO_CLOSE",
    }
    encoded = json.dumps(payload, sort_keys=True, default=_archive_json_value).encode("utf-8")
    with Path(path).open("xb") as file:
        file.write(encoded)
    print("BOUNDED_ENTRY_WITNESS", str(path), hashlib.sha256(encoded).hexdigest(),
          len(capture["quotes"]), flush=True)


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
    from terminal.market_data import pattern_flow_observer as observer_module

    argv = list(sys.argv)
    output = None
    if "--entry-witness-out" in argv:
        i = argv.index("--entry-witness-out")
        if argv.count("--entry-witness-out") != 1 or i + 1 >= len(argv):
            raise SystemExit("--entry-witness-out requires exactly one new output path")
        output = Path(argv[i + 1])
        if output.exists():
            raise SystemExit("entry witness output already exists")
        del argv[i:i + 2]
    if "--help" in argv or "-h" in argv:
        print("preflight option --entry-witness-out PATH: capture to original expiry only")
        with patch.object(sys, "argv", argv):
            return archive_main()
    if not {"--paper-auto", "--quote-owner"}.issubset(argv):
        raise SystemExit("preflight requires --paper-auto and --quote-owner")
    witnesses = []
    entry_accounts = {}
    captures = []
    original_join = []
    join = observer_module.join_wedge_recent_prints
    commit = ConnectedSimulationRobot._commit_simulation_wedge
    deliver = ConnectedSimulationRobot.after_historical_book_with_protection
    arrive = ConnectedSimulationRobot.observe_closed_wedge_paper_auto

    def capture_join(record, snapshot, cursor, recent_response, **kwargs):
        result = join(record, snapshot, cursor, recent_response, **kwargs)
        if output is not None and result is not None and result.boundary_crossing is not None:
            # Keep the exact original *inputs*, not a new REST request or
            # reconstructed tape. A later successful join replaces this slot.
            original_join[:] = [(result, {
                "namespace": "SIMULATION",
                "source": "MODELED_ARCHIVE_NOT_PAPER_AUTHORITY",
                "detached": deepcopy(snapshot),
                "recent_response": deepcopy(recent_response),
                "window": list(kwargs["window"]),
                "decision_ms": kwargs["decision_ms"],
            })]
        return result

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
        initial_book = robot.market_book(original.symbol.value) if output is not None else None
        committed = commit(robot, original, ready_epoch, **kwargs)
        if committed is not None:
            if not robot.account_id.value.startswith("simulation:"):
                raise RuntimeError("archive witness requires SIMULATION account")
            intent = committed.robot_state["execution"]["wedge_impulse_intent"]
            order = robot._store.get_paper_limit(intent["order_id"], robot.account_id)
            if intent["order_id"] in entry_accounts:
                raise RuntimeError("duplicate historical entry identity")
            entry_accounts[intent["order_id"]] = robot.session.account
            if not wedge_owned_order_identity_valid(
                    committed, order, account=robot.account_id):
                raise RuntimeError("archive durable Wedge order is unproven")
            if output is not None:
                if (captures or initial_book is None or receipt is None or not original_join
                        or original_join[0][0] != receipt):
                    raise RuntimeError("single original archive entry and exact joined source required")
                captures.append({
                    "candidate_id": original.candidate_id,
                    "snapshot_sha256": original.snapshot_sha256,
                    "candidate_revision": original.state_revision,
                    "candidate_updated_at_ms": original.updated_at_ms,
                    "signal_snapshot": original.signal_snapshot,
                    "pre_entry_robot_state": original.robot_state,
                    "intent": intent,
                    "entry_order": asdict(order),
                    "instrument": asdict(kwargs["instrument"]),
                    "original_receipt": asdict(receipt),
                    "original_join": original_join[0][1],
                    "decision_book": archive_quote_payload(initial_book),
                    "quotes": [],
                })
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
        if captures or any(w.result is None for w in witnesses):
            book = robot.market_book(state.symbol)
            if book is None or book.received_at_ms != state.available_at_ms:
                raise RuntimeError("next archive quote identity is unproven")
            complete = bool(captures) and not append_bounded_quote(captures[0], book)
            for witness in witnesses:
                witness.observe(book)
            if complete:
                # The normal isolated owner still sees this next event;
                # stop only *after* delivery, never during a transaction.
                deliver(robot, state, **kwargs)
                raise _BoundedEntryComplete()
        return deliver(robot, state, **kwargs)

    with patch.object(observer_module, "join_wedge_recent_prints", capture_join), patch.object(
            ConnectedSimulationRobot, "_commit_simulation_wedge", capture), patch.object(
            ConnectedSimulationRobot, "after_historical_book_with_protection", observe), patch.object(
            ConnectedSimulationRobot, "observe_closed_wedge_paper_auto", verify_arrival):
        with patch.object(sys, "argv", argv):
            try:
                run_archive_with_native_reservation(archive_main)
            except _BoundedEntryComplete:
                if output is None or len(captures) != 1:
                    raise
                print("BOUNDED_ENTRY_DEADLINE_REACHED (ISOLATED_SIMULATION)", flush=True)
            else:
                if output is not None:
                    raise SystemExit("original entry deadline not observed; no witness written")
    reports = []
    for witness in witnesses:
        report = witness.report()
        if witness.additional_wait_ms == 0:
            order_id = witness.intent["order_id"]
            fills = tuple(fill for fill in entry_accounts[order_id].fills
                          if fill.fill_id == order_id + "_fill")
            report["entry_execution_comparison"] = compare_entry_receipts(
                fills, report["result"])
        reports.append(report)
    if output is not None:
        write_bounded_entry_witness(output, captures[0], reports)
    print("PAPER_NEXT_QUOTE_PREFLIGHT", json.dumps(reports, sort_keys=True), flush=True)
    baseline = [r for r in reports if r["additional_wait_ms"] == 0]
    if any(r["entry_execution_comparison"]["status"] == "DIVERGENCE"
           for r in baseline):
        raise SystemExit("SIMULATION/PAPER entry execution divergence; do not infer readiness")
    if not baseline or any(r["result"]["status"] != "CONDITIONAL_MATCH" for r in baseline):
        raise SystemExit("no conditional PAPER next-quote match; do not infer readiness")
    if any(r["paper_crossing_chronology"]["status"] != "STRICT_BOOK_AFTER_LAST_PRINT"
           for r in baseline):
        raise SystemExit("strict PAPER crossing chronology unproven; do not infer readiness")


if __name__ == "__main__":
    main()
