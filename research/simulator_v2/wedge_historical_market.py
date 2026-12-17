"""Pinned historical Wedge event-cut precheck using the production predicates.

This is an archive-only diagnostic, not live-source certification or Admission.
The archived book publication and trade event clocks model availability; no
WS receipt, subscription acknowledgement, REST response or portfolio is made up.
"""
from __future__ import annotations

import argparse
from bisect import bisect_left
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal
from functools import lru_cache
from heapq import merge
from itertools import groupby
import json
from pathlib import Path

from robot_state_machine import initialize_state, wedge_flow_bounds
from terminal.application.robot_admission import candidate_snapshot_sha256
from terminal.application.robot_reentry_adapter import proven_pattern_entry
from terminal.persistence.sqlite_store import RobotCandidateRecord, Symbol, TradingAccountId
from terminal.market_data.impulse_observation import PublicTradeObservation
from terminal.market_data.passive_box_replay import (
    RECENT_BOX_WINDOW_MS, RECENT_BOX_MAX_AGE_MS, L200BookCursor,
    native_boundary_window_actionable, _recent_print_transition,
    _boundary_crossing_facts, join_wedge_recent_prints, wedge_recent_directions,
)
from terminal.market_data.sustained_absorption import (
    AvailablePrint, ReconstructedBook, observe_sustained_absorption,
)
from research.simulator_v2.taker_flow_archive import pinned_taker_window
from research.simulator_v2.historical_orderbook import BookState, iter_pinned_orderbook


@dataclass(frozen=True, slots=True)
class _ArchivePrint:
    """Only actual archive print fields used by the pure precheck."""
    trade_id: str
    timestamp_ms: int
    side: str
    price: object
    quantity: object


def _observed_record(source):
    """Validate a recorded approval/attempt observation, not a live receipt.

    Use the last persisted state timestamp as the earliest possible archive
    observation, never backdate it to the approval or reinitialize its revision.
    The input is exported evidence, not independent source attestation.
    """
    try:
        c = source['candidate']
        snapshot, state = c['signal_snapshot'], c['robot_state']
        symbol, cid = c['symbol']['value'], c['candidate_id']
        digest = candidate_snapshot_sha256(snapshot)
        approved, updated, revision = (c['approved_at_ms'], c['updated_at_ms'],
                                       c['state_revision'])
        if (c['trading_account_id'] != {'value': 'paper'}
                or c['status'] != 'APPROVED'
                or not isinstance(cid, str) or not cid
                or snapshot.get('symbol') != symbol or digest != c['snapshot_sha256']
                or any(type(v) is not int for v in (approved, updated, revision))
                or not 0 < approved <= updated or revision < 1
                or type(source['attempt']) is not int or source['attempt'] != 1):
            raise ValueError('observed Wedge identity/state unproven')
        proof = proven_pattern_entry(snapshot, now_ms=approved)
        if proof is None or proof.risk_reservation_usdt != Decimal(source['reserved_risk']):
            raise ValueError('observed Wedge original risk unproven')
        decisions = source['admission_decisions']
        if not isinstance(decisions, list) or len(decisions) != 1:
            raise ValueError('observed Wedge approval ambiguous')
        d = decisions[0]
        if (d['trading_account_id'] != {'value': 'paper'}
                or d['symbol'] != {'value': symbol} or d['pattern'] != proof.pattern
                or d['candidate_ref'] != cid or d['resulting_candidate_id'] != cid
                or d['snapshot_sha256'] != digest or d['source_identity'] != f'{cid}:{digest}'
                or (d['mode'], d['outcome'], d['reason_code']) != ('PAPER_AUTO', 'ALLOW', 'ELIGIBLE')
                or d['evaluated_at_ms'] != approved):
            raise ValueError('observed Wedge approval lineage mismatch')
        facts = json.loads(d['facts_json'])
        if (facts.get('symbol_owned') is not False or any(facts.get(k) is not True for k in (
                'candidate_fresh', 'candidate_executable', 'candidate_valid',
                'protection_healthy', 'reconciliation_clear'))):
            raise ValueError('observed Wedge approval facts unproven')
        record = RobotCandidateRecord(cid, TradingAccountId('paper'), Symbol(symbol),
                                      'APPROVED', snapshot, digest, state, revision,
                                      approved, updated)
        if wedge_recent_directions(record, decision_ms=updated) != (proof.direction,):
            raise ValueError('observed Wedge pre-breakout state unproven')
        return record
    except (AttributeError, KeyError, TypeError, ArithmeticError, IndexError) as error:
        raise ValueError('invalid observed Wedge source') from error


def _record(candidate):
    if 'candidate' in candidate:
        return _observed_record(candidate)
    frozen = candidate['signal_snapshot']
    symbol = candidate['symbol']
    approved = candidate['approved_at_ms']
    digest = candidate_snapshot_sha256(frozen)
    if (digest != candidate['snapshot_sha256'] or frozen.get('symbol') != symbol
            or type(approved) is not int or approved <= 0
            or frozen.get('pattern') not in ('Falling Wedge', 'Rising Wedge')
            or not isinstance(candidate['candidate_id'], str) or not candidate['candidate_id']):
        raise ValueError('invalid pinned Wedge candidate identity/snapshot')
    state, _ = initialize_state({'status': 'APPROVED', 'timeframe': '1',
                                 'signal_snapshot': frozen})
    if state['phase'] != 'WAITING_BREAKOUT':
        raise ValueError('candidate cannot initialize pre-breakout targeting')
    # Model the initial state at the recorded approval, not the actual later
    # durable lifecycle or ownership. This object never enters a store.
    return RobotCandidateRecord(candidate['candidate_id'], TradingAccountId('paper'),
                                Symbol(symbol), 'APPROVED', frozen, digest,
                                state, 0, approved, approved)


def _archive_window(cursor, times, *, newest_book, newest_trade, decision, known):
    """Mirror only the production window's clock/bracket rules on archive cuts.

    Live _recent_pattern_window additionally requires authentic source binding,
    observed print receipt times and ACKs; those cannot be produced here.
    """
    if newest_book is None or newest_trade is None:
        return None, 'archive_no_tape_or_book'
    end = min(newest_trade, newest_book.engine_at_ms)
    start = end - RECENT_BOX_WINDOW_MS
    available = bisect_left(times, decision)
    retained = max(0, available - PublicTradeObservation.CERTIFICATION_LIMIT)

    def reject(left, right):
        if not known < left < right <= decision <= right + RECENT_BOX_MAX_AGE_MS:
            return ('window_stale' if decision > right + RECENT_BOX_MAX_AGE_MS
                    else 'window_interval_clock')
        if retained >= available or times[retained] >= left or times[available - 1] < right:
            return 'window_print_bracket'
        a, b, d = (bisect_left(times, t) for t in (left, left + RECENT_BOX_WINDOW_MS // 2, right))
        if not a < b < d:
            return 'window_print_halves'
        return None

    reason = reject(start, end)
    if reason:
        return None, reason
    status, states = cursor.window(start=start, end=end, decision=decision)
    if not states and status == 'BASELINE_NOT_AVAILABLE':
        earlier = cursor.previous_causal_start(
            start=start, earliest=decision - RECENT_BOX_MAX_AGE_MS - RECENT_BOX_WINDOW_MS)
        if earlier is not None:
            right = earlier + RECENT_BOX_WINDOW_MS
            if reject(earlier, right) is None and cursor.window(
                    start=earlier, end=right, decision=decision)[1]:
                return (earlier, right), None
    if not states:
        return None, status
    return (start, end), None


def sweep_pinned_wedge_impulse(*, candidate, trade_path: Path, trade_sha256: str,
                              book_path: Path, book_sha256: str,
                              end_exclusive_ms: int,
                              admission_probe_tick_size: Decimal | None = None,
                              simulation_execution_terms=None) -> dict:
    """Stop at the first positive native precheck or the bounded scope's end.

    Batch equal archive timestamps, expose only the past at decision=stamp+1,
    use the canonical geometry/acceleration/crossing and absorption functions,
    never pass archive-derived data off as independent live receipts. The
    A reconstructed source retains unknown lineage. An observed source may
    exercise the isolated, rollback-only native preconditions diagnostic.
    """
    record = _record(candidate)
    observed = 'candidate' in candidate
    symbol, known = record.symbol.value, record.updated_at_ms
    if simulation_execution_terms is not None:
        from research.simulator_v2.wedge_virtual_entry import SimulationWedgeTerms
        if (not observed or admission_probe_tick_size is None
                or not isinstance(simulation_execution_terms, SimulationWedgeTerms)):
            raise ValueError("explicit terms require observed Wedge archive and Admission probe")
    direction = record.robot_state['direction']
    if type(end_exclusive_ms) is not int or not known < end_exclusive_ms:
        raise ValueError('invalid archive end')
    prints = pinned_taker_window(trade_path, symbol=symbol, sha256=trade_sha256,
                                 start_ms=known, end_ms=end_exclusive_ms)
    tape = tuple(_ArchivePrint(p.trade_id, p.event_ms, p.side, p.price, p.size_base)
                 for p in prints)
    times = tuple(p.timestamp_ms for p in tape)
    stream = iter_pinned_orderbook(book_path, symbol=symbol, depth=200, sha256=book_sha256,
                                    start_ms=known, end_exclusive_ms=end_exclusive_ms)
    cursor = L200BookCursor(symbol, 0, known)
    counts, accels = Counter(), Counter()
    book_count = cuts = 0
    last_book = last_print = first_quote = first_hit = None
    decision = known

    @lru_cache(maxsize=16384)
    def bounds(stamp):
        return wedge_flow_bounds(record, stamp)

    try:
        events = merge(((b.available_at_ms, b) for b in stream),
                       ((p.event_ms, p) for p in prints), key=lambda e: e[0])
        groups = groupby(events, key=lambda e: e[0])
        for stamp, group in groups:
            for _, b in group:
                if not isinstance(b, BookState):
                    last_print = stamp
                    continue
                book_count += 1
                if last_book is not None and (b.update_id != last_book.update_id + 1
                                              or b.engine_at_ms < last_book.engine_at_ms):
                    cursor.states.clear()
                    counts['archive_book_epoch_reset'] += 1
                last_book = b
                cursor.states.append(ReconstructedBook(symbol, 0, b.update_id, b.engine_at_ms,
                                                        b.available_at_ms, b.bids, b.asks))
                value = bounds(b.available_at_ms)
                if value is not None and first_quote is None:
                    crossed = (b.best_bid[0] > value[1] if direction == 'LONG'
                               else b.best_ask[0] < value[0])
                    if crossed:
                        first_quote = {'available_at_ms': b.available_at_ms,
                                       'engine_at_ms': b.engine_at_ms,
                                       'bid': str(b.best_bid[0]), 'ask': str(b.best_ask[0]),
                                       'boundary': str(value[1 if direction == 'LONG' else 0])}
            decision = stamp + 1
            if decision >= end_exclusive_ms:
                break
            cuts += 1
            if cuts > 1_000_000:
                raise ValueError('historical Wedge sweep decision budget exceeded')
            window, reason = _archive_window(cursor, times, newest_book=last_book,
                                             newest_trade=last_print, decision=decision, known=known)
            if reason:
                counts[reason] += 1
                continue
            start, end = window
            left, right = bisect_left(times, start), bisect_left(times, end)
            selected = tape[left:right]
            snapshot = {'tape': {'prints': selected}}
            failures = []
            ok = native_boundary_window_actionable(
                record, snapshot, cursor, directions=(direction,), window=window,
                decision_ms=decision, bounds_at_ms=bounds, on_failure=failures.append,
                on_acceleration=lambda label: accels.update((label,)))
            if not ok:
                counts[failures[0] if failures else 'unexplained'] += 1
                continue
            counts['ARCHIVE_LOCAL_PRECHECK_MATCH'] += 1
            transition = _recent_print_transition(selected, symbol=symbol, start=start,
                                                   end=end, decision_ms=decision)
            crossing = _boundary_crossing_facts(snapshot, cursor, direction=direction,
                                                start=start, end=end, decision_ms=decision,
                                                transition=transition, bounds_at_ms=bounds)
            reversed_ties = tuple(p for _, ps in groupby(selected, key=lambda p: p.timestamp_ms)
                                  for p in reversed(tuple(ps)))
            reverse_ok = native_boundary_window_actionable(
                record, {'tape': {'prints': reversed_ties}}, cursor, directions=(direction,),
                window=window, decision_ms=decision, bounds_at_ms=bounds)
            _, states = cursor.window(start=start, end=end, decision=decision)
            absorption = observe_sustained_absorption(
                states, tuple(AvailablePrint(p, 0, p.event_ms) for p in prints[left:right]),
                symbol=symbol, direction=direction, generation=0, start_ms=start,
                end_ms=end, decision_ms=decision, window_ms=RECENT_BOX_WINDOW_MS // 2,
                max_quote_age_ms=2000, level_count=5, allow_sparse_updates=True)
            # Exact production join MUST fail on the actual archive-only input.
            # Never fabricate independent REST or native lease metadata.
            joined = join_wedge_recent_prints(record, snapshot, cursor, None,
                                               window=window, decision_ms=decision)
            if joined is not None:
                raise RuntimeError('archive input unexpectedly certified live source')
            first_hit = {'decision_ms': decision, 'window': window, 'print_count': right-left,
                         'direction': direction, 'crossing': asdict(crossing),
                         'transition': asdict(transition),
                         'reverse_timestamp_ties_precheck': reverse_ok,
                         'archive_absorption': (None if absorption is None else {
                             'repeated_recovery': absorption.repeated_recovery_observed,
                             'adverse_quote_break': absorption.adverse_quote_break,
                             'minimum_depth_notional': str(absorption.minimum_depth_notional),
                         }),
                         'production_join': 'UNPROVEN_NO_INDEPENDENT_LIVE_SOURCE'}
            if admission_probe_tick_size is not None:
                from research.simulator_v2.wedge_historical_admission import (
                    probe_historical_wedge_admission,
                )
                if observed:
                    from research.simulator_v2.wedge_historical_admission import (
                        _probe_observed_wedge_admission,
                    )
                    first_hit['admission_probe'] = _probe_observed_wedge_admission(
                        candidate, record, last_book, decision_ms=decision,
                        tick_size=admission_probe_tick_size, window=window,
                        crossing=crossing, transition=transition, print_count=right-left,
                        trade_sha256=trade_sha256, book_sha256=book_sha256,
                        reverse_timestamp_ties_precheck=reverse_ok,
                        execution_terms=simulation_execution_terms, future_groups=groups)
                else:
                    first_hit['admission_probe'] = probe_historical_wedge_admission(
                        record, last_book, decision_ms=decision,
                        tick_size=admission_probe_tick_size)
            break
    finally:
        stream.close()
    effect = ((first_hit or {}).get('admission_probe') or {}).get('execution_effect', 'NONE')
    return {'scope': ('ARCHIVE_FIRST_PROTECTED_VIRTUAL_ENTRY' if effect == 'PROTECTED_VIRTUAL_ENTRY'
                      else 'ARCHIVE_EVENT_CUT_LOCAL_PRECHECK_ONLY'), 'symbol': symbol,
            'candidate_id': record.candidate_id, 'snapshot_sha256': record.snapshot_sha256,
            'approved_ms': record.approved_at_ms, 'source_state_available_ms': known,
            'source_state_revision': record.state_revision,
            'planned_end_exclusive_ms': end_exclusive_ms,
            'last_decision_ms': decision, 'trade_count_planned_scope': len(tape),
            'book_count': book_count, 'sampled_cuts': cuts, 'status_counts': dict(counts),
            'acceleration_diagnostics': dict(accels), 'first_two_sided_cross': first_quote,
            'first_precheck_match': first_hit, 'trade_sha256': trade_sha256,
            'book_sha256': book_sha256, 'initial_candidate_state_reconstructed': not observed,
            'sampling': 'EACH_DISTINCT_ARCHIVE_EVENT_TIMESTAMP_PLUS_ONE_MS',
            'clock': 'ARCHIVE_BOOK_PUBLICATION_PRINT_EVENT_TIME_ASSUMED_AVAILABLE',
            'host_receipts_proven': False, 'rest_overlap_proven': False,
             'admission_authorized': False, 'execution_effect': effect,
            'simulation_entry_protected': effect == 'PROTECTED_VIRTUAL_ENTRY'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--trade-path', type=Path, required=True)
    parser.add_argument('--trade-sha256', required=True)
    parser.add_argument('--book-path', type=Path, required=True)
    parser.add_argument('--book-sha256', required=True)
    parser.add_argument('--end-ms', type=int, required=True)
    parser.add_argument('--admission-probe-tick-size', type=Decimal,
                        help='explicit SIMULATION tick assumption; run native preconditions probe')
    parser.add_argument('--simulation-terms', type=Path,
                        help='explicit JSON instrument and one_wv_usdt research assumptions; opt in to virtual fill')
    args = parser.parse_args()
    if args.candidate.is_symlink() or not 0 < args.candidate.stat().st_size <= 1_000_000:
        raise ValueError('explicit bounded candidate JSON required')
    candidate = json.loads(args.candidate.read_text(encoding='utf-8'))
    terms = None
    if args.simulation_terms is not None:
        from research.simulator_v2.wedge_virtual_entry import SimulationWedgeTerms
        from terminal.exchange.events import InstrumentSnapshot
        from terminal.domain.models import Category
        path = args.simulation_terms
        if path.is_symlink() or not 0 < path.stat().st_size <= 16384:
            raise ValueError('explicit bounded SIMULATION terms JSON required')
        data = json.loads(path.read_text(encoding='utf-8'), parse_float=Decimal)
        instrument = dict(data['instrument'])
        instrument['category'] = Category(instrument['category'])
        for key in ('min_price', 'max_price', 'tick_size', 'min_order_quantity',
                    'max_order_quantity', 'max_market_order_quantity', 'quantity_step',
                    'min_notional_value'):
            if isinstance(instrument[key], bool):
                raise ValueError('boolean is not an instrument term')
            instrument[key] = Decimal(instrument[key])
        if isinstance(data['one_wv_usdt'], bool):
            raise ValueError('boolean is not a WV assumption')
        terms = SimulationWedgeTerms(InstrumentSnapshot(**instrument), Decimal(data['one_wv_usdt']))
    result = sweep_pinned_wedge_impulse(candidate=candidate, trade_path=args.trade_path,
                                       trade_sha256=args.trade_sha256, book_path=args.book_path,
                                       book_sha256=args.book_sha256, end_exclusive_ms=args.end_ms,
                                       admission_probe_tick_size=args.admission_probe_tick_size,
                                       simulation_execution_terms=terms)
    print(json.dumps(result, default=str, indent=2))


if __name__ == '__main__':
    main()
