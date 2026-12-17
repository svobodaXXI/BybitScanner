"""Archive-only Wedge replay: real loaders/predicate, never native authorization."""
from decimal import Decimal
from dataclasses import replace
from unittest.mock import patch
import gzip
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from research.simulator_v2.wedge_historical_market import sweep_pinned_wedge_impulse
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
            check = probe['simulation_reservation_check']
            self.assertTrue(check['historical_source_valid'])
            self.assertTrue(check['shared_preconditions_passed'])
            self.assertEqual(check['campaign_risk_usdt'], '4.5500')
            self.assertFalse(check['portfolio_available'])
            self.assertEqual(check['portfolio_error'], 'PAPER account is unavailable')
            self.assertIsNone(check['native_account_headroom_usdt'])
            self.assertEqual(check['blocker'], 'COMMIT_ACCOUNT_RISK')
            self.assertFalse(probe['admission_authorized'])
            self.assertEqual(probe['execution_effect'], 'NONE')
            self.assertEqual(len(list(Path(td).iterdir())), 2)

    def test_historical_proof_rejects_mismatched_identity_future_and_noncausal_ties(self):
        from research.simulator_v2 import wedge_historical_admission as adapter
        from terminal.domain.models import TradingAccountId
        original = adapter._check_simulation_reservation
        def verify(store, record, runtime, proof):
            self.assertTrue(proof.matches(record, record.trading_account_id, proof.decision_ms))
            for bad in (
                replace(proof, account=TradingAccountId('paper')),
                replace(proof, revision=proof.revision+1),
                replace(proof, snapshot_sha256='0'*64),
                replace(proof, book=replace(proof.book, available_at_ms=proof.decision_ms+1)),
                replace(proof, reverse_timestamp_ties_precheck=False),
            ):
                self.assertFalse(bad.matches(record, record.trading_account_id, proof.decision_ms))
            self.assertFalse(proof.matches(record, TradingAccountId('paper'), proof.decision_ms))
            rejection = []
            with store.robot_admission_transaction():
                self.assertIsNone(adapter.read_simulation_wedge_reservation_preconditions(
                    store, account=TradingAccountId('paper'), candidate_id=record.candidate_id,
                    expected_revision=record.state_revision, expected_ready_version=runtime.version,
                    rejection=rejection))
            self.assertEqual(rejection, ['SIMULATION_ACCOUNT_REQUIRED'])
            return original(store, record, runtime, proof)
        with TemporaryDirectory() as td, patch.object(adapter, '_check_simulation_reservation', side_effect=verify):
            result = sweep_pinned_wedge_impulse(**self.fixture(Path(td)), admission_probe_tick_size=Decimal('1'))
            self.assertEqual(result['first_precheck_match']['admission_probe']['simulation_reservation_check']['blocker'],
                             'COMMIT_ACCOUNT_RISK')

    def test_approval_before_source_close_cannot_retroactively_reserve_campaign(self):
        with TemporaryDirectory() as td:
            args = self.fixture(Path(td))
            args['candidate']['approved_at_ms'] = 119999
            book = args['book_path']
            frames = [json.loads(line) for line in book.read_text().splitlines()]
            frames[0]['ts'] = frames[0]['cts'] = 119999
            book.write_text('\n'.join(json.dumps(f) for f in frames)+'\n')
            args['book_sha256'] = hashlib.sha256(book.read_bytes()).hexdigest()
            result = sweep_pinned_wedge_impulse(**args, admission_probe_tick_size=Decimal('1'))
            probe = result['first_precheck_match']['admission_probe']
            check = probe['simulation_reservation_check']
            self.assertTrue(check['historical_source_valid'])
            self.assertFalse(check['shared_preconditions_passed'])
            self.assertFalse(check['native_pattern_proven_at_approval'])
            self.assertTrue(check['native_pattern_proven_at_decision'])
            self.assertEqual(check['approval_minus_source_close_ms'], -1)
            self.assertEqual(check['blocker'], 'SIMULATION_INITIAL_CAMPAIGN_UNPROVEN')
            self.assertEqual(check['blocker_detail'], 'SOURCE_CANDLE_NOT_CLOSED_AT_APPROVAL')
            self.assertEqual(probe['inventory_before'], probe['inventory_after'])
            self.assertFalse(probe['inventory_after']['reentry_attempt_present'])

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
