"""Archive-only Wedge replay: real loaders/predicate, never native authorization."""
from decimal import Decimal
import gzip
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research.simulator_v2.wedge_historical_market import _record, sweep_pinned_wedge_impulse
from robot_state_machine import initialize_state
from scanner_geometry_cursor import (
    build_scanner_geometry_cursor_anchor, project_frozen_geometry_to_robot_1m,
)
from terminal.application.robot_admission import candidate_snapshot_sha256
from tests.test_robot_state_machine import _snapshot


class HistoricalWedgeTests(unittest.TestCase):
    def fixture(self, root):
        frozen = _snapshot()
        frozen.update(scanner_source_timeframe='1', scanner_source_candle_time_ms=60_000,
                      robot_handoff_ready=True, robot_geometry=project_frozen_geometry_to_robot_1m(
                          frozen['geometry'], source_timeframe='1'),
                      scanner_geometry_cursor=build_scanner_geometry_cursor_anchor(
                          geometry_index=100, source_candle_time_ms=60_000, timeframe='1'))
        candidate = {'candidate_id': 'historical-test', 'symbol': 'TESTUSDT',
                     'approved_at_ms': 120_000, 'snapshot_sha256': candidate_snapshot_sha256(frozen),
                     'signal_snapshot': frozen}
        trade_path = root / 'TESTUSDT1970-01-01.csv.gz'
        with gzip.open(trade_path, 'wt', encoding='utf-8') as f:
            f.write('timestamp,symbol,trdMatchID,price,size,side\n')
            for i, t, p, q, side in ((1, '120.5', '98', '1', 'Sell'),
                                      (2, '123', '98', '1', 'Sell'),
                                      (3, '133', '100', '2', 'Buy'),
                                      (4, '134', '101', '3', 'Buy'),
                                      (5, '142', '101', '1', 'Buy'),
                                      (6, '143', '90', '2', 'Sell')):
                f.write(f'{t},TESTUSDT,t{i},{p},{q},{side}\n')
        book_path = root / 'TESTUSDT.data'
        frames = []
        for i, stamp in enumerate((120000, 121000, 123100, 133100, 134100, 140500, 141500), 1):
            initial = i == 1
            crossed = i == 4
            bids = [['98', '10']] if initial else [['98', '0'], ['100', '10']] if crossed else []
            asks = [['99', '10']] if initial else [['99', '0'], ['102', '10']] if crossed else []
            frames.append({'topic': 'orderbook.200.TESTUSDT', 'type': 'snapshot' if initial else 'delta',
                           'ts': stamp, 'cts': stamp, 'data': {'s': 'TESTUSDT', 'u': i,
                           'seq': 2*i, 'b': bids, 'a': asks}})
        book_path.write_text('\n'.join(json.dumps(f) for f in frames)+'\n')
        sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        return dict(candidate=candidate, trade_path=trade_path, trade_sha256=sha(trade_path),
                    book_path=book_path, book_sha256=sha(book_path), end_exclusive_ms=144000)

    def observed_fixture(self, root):
        args = self.fixture(root)
        old = args['candidate']
        state, _ = initialize_state({'status': 'APPROVED', 'timeframe': '1',
                                     'signal_snapshot': old['signal_snapshot']})
        cid, digest = old['candidate_id'], old['snapshot_sha256']
        source = {
            'candidate': {**old, 'symbol': {'value': old['symbol']},
                          'trading_account_id': {'value': 'paper'}, 'status': 'APPROVED',
                          'updated_at_ms': 121000, 'state_revision': 2, 'robot_state': state},
            'attempt': 1, 'reserved_risk': '4.5500',
            'admission_decisions': [{
                'candidate_ref': cid, 'resulting_candidate_id': cid,
                'trading_account_id': {'value': 'paper'}, 'symbol': {'value': old['symbol']},
                'pattern': old['signal_snapshot']['pattern'],
                'snapshot_sha256': digest, 'source_identity': f'{cid}:{digest}',
                'mode': 'PAPER_AUTO', 'outcome': 'ALLOW', 'reason_code': 'ELIGIBLE',
                'evaluated_at_ms': old['approved_at_ms'],
                'facts_json': json.dumps({'candidate_fresh': True, 'candidate_executable': True,
                    'candidate_valid': True, 'protection_healthy': True,
                    'reconciliation_clear': True, 'symbol_owned': False}),
            }],
        }
        args['candidate'] = source
        return args

    def test_observed_source_preserves_revision_and_causal_cutoff(self):
        with TemporaryDirectory() as td:
            args = self.observed_fixture(Path(td))
            rec = _record(args['candidate'])
            self.assertEqual((rec.approved_at_ms, rec.updated_at_ms, rec.state_revision),
                             (120000, 121000, 2))
            self.assertEqual(rec.robot_state, args['candidate']['candidate']['robot_state'])
            result = sweep_pinned_wedge_impulse(**args)
            self.assertFalse(result['initial_candidate_state_reconstructed'])
            self.assertEqual(result['approved_ms'], 120000)
            self.assertEqual(result['source_state_available_ms'], 121000)
            self.assertEqual(result['source_state_revision'], 2)
            self.assertFalse(result['admission_authorized'])
            self.assertEqual(result['execution_effect'], 'NONE')

    def test_observed_source_rejects_mismatched_lineage_or_risk(self):
        with TemporaryDirectory() as td:
            args = self.observed_fixture(Path(td))
            src = args['candidate']
            src['reserved_risk'] = '99'
            with self.assertRaises(ValueError):
                _record(src)
            src['reserved_risk'] = '4.5500'
            src['admission_decisions'][0]['resulting_candidate_id'] = 'foreign'
            with self.assertRaises(ValueError):
                _record(src)

    def test_observed_source_cannot_run_before_state_timestamp(self):
        with TemporaryDirectory() as td:
            args = self.observed_fixture(Path(td))
            args['end_exclusive_ms'] = 121000
            with self.assertRaisesRegex(ValueError, 'invalid archive end'):
                sweep_pinned_wedge_impulse(**args)

    def observed_positive_fixture(self, root):
        # A wholly synthetic archive fixture, shifted to support a prior-day
        # virtual deposit. These are not exchange or host receipts.
        args = self.observed_fixture(root)
        src = args['candidate']
        c = src['candidate']
        shift = 172800000
        c['updated_at_ms'] = 120001 + shift
        c['approved_at_ms'] += shift
        snapshot = c['signal_snapshot']
        snapshot['scanner_source_candle_time_ms'] += shift
        snapshot['scanner_geometry_cursor']['source_candle_time_ms'] += shift
        snapshot['geometry']['touches'] = {
            'lower_touch_points': [{'price': '99', 'counted': True}]}
        snapshot['geometry']['pair_metrics'] = {'reference_price': '100', 'start_width': '25'}
        snapshot['robot_geometry'] = project_frozen_geometry_to_robot_1m(
            snapshot['geometry'], source_timeframe='1')
        digest = candidate_snapshot_sha256(snapshot)
        c['snapshot_sha256'] = digest
        c['robot_state']['entry_capital_stage'] = {
            'stage': 'TARGETING_ONLY_V1', 'snapshot_sha256': digest}
        d = src['admission_decisions'][0]
        d['evaluated_at_ms'] += shift
        d['snapshot_sha256'] = digest
        d['source_identity'] = f"{c['candidate_id']}:{digest}"
        old_trade = args['trade_path']
        new_trade = root / 'TESTUSDT1970-01-03.csv.gz'
        with gzip.open(old_trade, 'rt') as f, gzip.open(new_trade, 'wt') as out:
            out.write(f.readline())
            for line in f:
                stamp, rest = line.split(',', 1)
                out.write(str(Decimal(stamp) + Decimal(shift) / 1000) + ',' + rest)
        book = args['book_path']
        frames = [json.loads(line) for line in book.read_text().splitlines()]
        for frame in frames:
            frame['ts'] += shift
            frame['cts'] += shift
        # Fresh executable L2 at the decision cut (no future quote).
        last = dict(frames[-1])
        last.update(ts=shift + 142000, cts=shift + 142000)
        last['data'] = {**last['data'], 'u': 8, 'seq': 16}
        frames.append(last)
        book.write_text('\n'.join(json.dumps(f) for f in frames) + '\n')
        args.update(trade_path=new_trade,
                    trade_sha256=hashlib.sha256(new_trade.read_bytes()).hexdigest(),
                    book_sha256=hashlib.sha256(book.read_bytes()).hexdigest(),
                    end_exclusive_ms=args['end_exclusive_ms'] + shift)
        return args

    def test_observed_archive_bound_to_native_reservation_and_capital_without_order(self):
        with TemporaryDirectory() as td:
            args = self.observed_positive_fixture(Path(td))
            result = sweep_pinned_wedge_impulse(**args, admission_probe_tick_size=Decimal('1'))
            hit = result['first_precheck_match']
            self.assertIsNotNone(hit, result['status_counts'])
            proof = hit['admission_probe']
            self.assertTrue(proof['archive_source_valid'], proof)
            self.assertEqual(proof['source_revision'], 2)
            self.assertEqual(proof['simulation_candidate_revision'], 1)
            self.assertEqual(proof['campaign_risk_usdt'], '4.5500')
            self.assertEqual(Decimal(proof['account_risk_limit_usdt']), Decimal('100'))
            self.assertTrue(proof['entry_capital_proven'])
            self.assertEqual(proof['maximum_loss_usdt'], '4.5500')
            self.assertEqual(proof['blocker'], 'SIMULATION_EXPLICIT_INSTRUMENT_AND_WV_REQUIRED')
            self.assertGreaterEqual(Decimal(proof['quote_preview']['net_rr']), Decimal('2'))
            self.assertFalse(proof['admission_authorized'])
            self.assertFalse(proof['host_receipts_proven'])
            self.assertTrue(proof['inventory_after']['candidate_unchanged'])
            self.assertFalse(any(value for key, value in proof['inventory_after'].items()
                                 if key != 'candidate_unchanged'))

    def test_observed_archive_bad_tick_refuses_and_rolls_back(self):
        with TemporaryDirectory() as td:
            args = self.observed_positive_fixture(Path(td))
            result = sweep_pinned_wedge_impulse(**args, admission_probe_tick_size=Decimal('7'))
            proof = result['first_precheck_match']['admission_probe']
            self.assertEqual(proof['blocker'], 'SIMULATION_QUOTE_ECONOMICS_REFUSED')
            self.assertNotIn('quote_preview', proof)
            self.assertFalse(proof['admission_authorized'])
            self.assertTrue(proof['inventory_after']['candidate_unchanged'])
            self.assertFalse(any(value for key, value in proof['inventory_after'].items()
                                 if key != 'candidate_unchanged'))

    def virtual_terms(self, *, wv='250'):
        from research.simulator_v2.wedge_virtual_entry import SimulationWedgeTerms
        from terminal.exchange.events import InstrumentSnapshot
        from terminal.domain.models import Category
        return SimulationWedgeTerms(InstrumentSnapshot(
            Category.LINEAR, 'TESTUSDT', 'LinearPerpetual', 'Trading',
            'TEST', 'USDT', 'USDT', Decimal('1'), Decimal('10000'),
            Decimal('0.001'), Decimal('0.1'), Decimal('10000'), Decimal('10000'),
            Decimal('0.1'), Decimal('5')), Decimal(wv))

    def test_virtual_wedge_protected_fill_only_on_later_pinned_book(self):
        with TemporaryDirectory() as td:
            args = self.observed_positive_fixture(Path(td))
            book = args['book_path']
            frames = [json.loads(line) for line in book.read_text().splitlines()]
            last = dict(frames[-1])
            last.update(ts=172942500, cts=172942500)
            last['data'] = {**last['data'], 'u': 9, 'seq': 18, 'b': [['100', '0'], ['101', '10']]}
            frames.append(last)
            book.write_text('\n'.join(json.dumps(f) for f in frames) + '\n')
            args['book_sha256'] = hashlib.sha256(book.read_bytes()).hexdigest()
            result = sweep_pinned_wedge_impulse(
                **args, admission_probe_tick_size=Decimal('0.001'),
                simulation_execution_terms=self.virtual_terms())
            proof = result['first_precheck_match']['admission_probe']
            execution = proof['virtual_execution']
            self.assertTrue(execution['entry_protected'], execution)
            self.assertEqual(result['execution_effect'], 'PROTECTED_VIRTUAL_ENTRY')
            self.assertFalse(result['admission_authorized'])
            self.assertEqual(execution['virtual_fill']['virtual_time_ms'], 172942500)
            self.assertGreater(execution['virtual_fill']['virtual_time_ms'], proof['decision_ms'])
            self.assertEqual(execution['virtual_fill']['namespace'], 'SIMULATION')
            self.assertEqual(Decimal(execution['active_virtual_stop']), Decimal(proof['quote_preview']['stop']))
            self.assertEqual(Decimal(execution['active_virtual_take']), Decimal(proof['quote_preview']['take']))
            self.assertTrue(proof['inventory_after']['candidate_unchanged'])
            self.assertFalse(any(value for key, value in proof['inventory_after'].items()
                                 if key != 'candidate_unchanged'))

    def test_virtual_wedge_market_event_at_submit_time_fails_closed(self):
        with TemporaryDirectory() as td:
            args = self.observed_positive_fixture(Path(td))
            book = args['book_path']
            frames = [json.loads(line) for line in book.read_text().splitlines()]
            last = dict(frames[-1])
            last.update(ts=172942001, cts=172942001)
            last['data'] = {**last['data'], 'u': 9, 'seq': 18,
                            'b': [['100', '0'], ['101', '10']]}
            frames.append(last)
            book.write_text('\n'.join(json.dumps(f) for f in frames) + '\n')
            args['book_sha256'] = hashlib.sha256(book.read_bytes()).hexdigest()
            result = sweep_pinned_wedge_impulse(
                **args, admission_probe_tick_size=Decimal('0.001'),
                simulation_execution_terms=self.virtual_terms())
            proof = result['first_precheck_match']['admission_probe']
            self.assertEqual(proof['blocker'], 'SIMULATION_FILL_CHRONOLOGY_UNPROVEN')
            self.assertFalse(result['simulation_entry_protected'])
            self.assertNotIn('virtual_fill', proof['virtual_execution'])

    def test_virtual_wedge_refuses_oversized_native_wv(self):
        with TemporaryDirectory() as td:
            args = self.observed_positive_fixture(Path(td))
            result = sweep_pinned_wedge_impulse(
                **args, admission_probe_tick_size=Decimal('0.001'),
                simulation_execution_terms=self.virtual_terms(wv='1000'))
            proof = result['first_precheck_match']['admission_probe']
            self.assertEqual(proof['blocker'], 'SIMULATION_NORMALIZED_LIMIT_REFUSED')
            self.assertNotIn('intent', proof['virtual_execution'])
            self.assertFalse(result['simulation_entry_protected'])

    def test_virtual_wedge_never_fills_at_admission_cut(self):
        with TemporaryDirectory() as td:
            args = self.observed_positive_fixture(Path(td))
            args['end_exclusive_ms'] = 172942002
            result = sweep_pinned_wedge_impulse(
                **args, admission_probe_tick_size=Decimal('0.001'),
                simulation_execution_terms=self.virtual_terms())
            proof = result['first_precheck_match']['admission_probe']
            self.assertEqual(proof['blocker'], 'SIMULATION_NO_PROVEN_FILL_IN_WAVE')
            self.assertFalse(result['simulation_entry_protected'])
            self.assertNotIn('virtual_fill', proof['virtual_execution'])

    def test_native_precheck_match_is_not_live_join_or_admission(self):
        with TemporaryDirectory() as td:
            args = self.fixture(Path(td))
            result = sweep_pinned_wedge_impulse(**args)
            hit = result['first_precheck_match']
            self.assertIsNotNone(hit)
            self.assertEqual(hit['decision_ms'], 142001)
            self.assertEqual(hit['crossing']['outside_print_at_ms'], 133000)
            self.assertTrue(hit['crossing']['wave_accelerating'])
            self.assertTrue(hit['reverse_timestamp_ties_precheck'])
            self.assertEqual(hit['production_join'], 'UNPROVEN_NO_INDEPENDENT_LIVE_SOURCE')
            self.assertFalse(result['host_receipts_proven'])
            self.assertFalse(result['rest_overlap_proven'])
            self.assertFalse(result['admission_authorized'])
            self.assertEqual(result['execution_effect'], 'NONE')
            self.assertEqual(len(list(Path(td).iterdir())), 2)

    def test_native_admission_refuses_private_simulation_and_missing_receipt(self):
        with TemporaryDirectory() as td:
            args = self.fixture(Path(td))
            result = sweep_pinned_wedge_impulse(**args, admission_probe_tick_size=Decimal('1'))
            probe = result['first_precheck_match']['admission_probe']
            self.assertTrue(probe['simulation_ready'])
            self.assertFalse(probe['historical_runtime_proven'])
            self.assertFalse(probe['historical_lineage_proven'])
            self.assertEqual(probe['native_admission_rejection'],
                             'COMMIT_RESERVATION_RUNTIME_NOT_READY')
            self.assertEqual(probe['native_source_reads'], [])
            self.assertIn('impulse receipt or quote clock unavailable', probe['native_quote_refusal'])
            self.assertEqual(probe['inventory_before'], probe['inventory_after'])
            self.assertEqual(probe['inventory_after'], {
                'active_limits': 0, 'executions': 0, 'open_trades': 0,
                'position_present': False, 'protection_present': False,
                'protection_obligations': 0, 'reentry_attempt_present': False,
                'candidate_unchanged': True, 'paper_runtime_present': False,
                'paper_candidates': 0,
            })
            self.assertFalse(probe['admission_authorized'])
            self.assertEqual(probe['execution_effect'], 'NONE')
            self.assertEqual(len(list(Path(td).iterdir())), 2)

    def test_cutoff_cannot_use_future_bracketing_print(self):
        with TemporaryDirectory() as td:
            args = self.fixture(Path(td))
            result = sweep_pinned_wedge_impulse(**{**args, 'end_exclusive_ms': 142000})
            self.assertIsNone(result['first_precheck_match'])
            self.assertFalse(result['admission_authorized'])

    def test_hash_mismatch_fails_before_market_evaluation(self):
        with TemporaryDirectory() as td:
            args = self.fixture(Path(td))
            args['candidate']['snapshot_sha256'] = '0'*64
            with self.assertRaisesRegex(ValueError, 'candidate identity/snapshot'):
                sweep_pinned_wedge_impulse(**args)

    def test_unpinned_market_archive_fails_closed(self):
        with TemporaryDirectory() as td:
            args = self.fixture(Path(td))
            with self.assertRaisesRegex(ValueError, 'SHA-256 mismatch'):
                sweep_pinned_wedge_impulse(**{**args, 'trade_sha256': '0'*64})
            with self.assertRaisesRegex(ValueError, 'archive SHA mismatch'):
                sweep_pinned_wedge_impulse(**{**args, 'book_sha256': '0'*64})
