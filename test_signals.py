import argparse
import json
import random
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path

from signals import SETTLEMENT, signal_report, summarize, t_critical, table

ROOT = Path(__file__).resolve().parent


def settings(**overrides):
    values = dict(cash=1000, hold=60, latency=1, max_gap=15, threshold=.6, max_spread=.02,
                  slippage=.001, fee_coefficient=.07, fee_quantum=.01, fee_model='direct',
                  horizons=[10], thresholds=[.6], min_markets=10, synthetic=False)
    return argparse.Namespace(**{**values, **overrides})


def recording(folder, ticker, quote, seconds=40, step=2, result='yes', sleep_at=None, settle=True):
    """quote(t) gives (yes levels, no levels). A sleep shifts wall time but not elapsed time."""
    rows = []
    def add(kind, t, **extra):
        wall = 1000+t+(500 if sleep_at is not None and t >= sleep_at else 0)
        rows.append({'type': kind, 'ticker': ticker, 'requested_at': wall, 'received_at': wall,
                     'elapsed_s': t, 'request_duration_ms': 0, **extra})
    for t in range(0, seconds, step):
        add('market', t, market={'ticker': ticker, 'status': 'active'})
        yes, no = quote(t)
        add('snapshot', t, book={'orderbook_fp': {'yes_dollars': yes, 'no_dollars': no}})
    if settle:
        add('market', seconds, market={'ticker': ticker, 'status': 'finalized', 'result': result})
    path = Path(folder)/f'{ticker}.jsonl'
    path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
    return path


def lean_yes(bid, no_bid):
    return [[bid, '90']], [[no_bid, '10']]


def rows(report):
    return {(r['buy'], r['hold']): r for r in report['rows']}


class SignalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = temporary.name

    def one(self, quote, args=None, **kwargs):
        return rows(signal_report([recording(self.folder, 'M', quote, **kwargs)], args or settings()))

    def test_yes_move_cost_and_settlement_match_hand_calculation(self):
        # The only signal is at t=0. It fills at t=2 for .50+.001 and exits at t=12 for .55-.001.
        def quote(t):
            if t == 0:
                return lean_yes('.49', '.50')
            return ([['.49', '10']], [['.50', '10']]) if t < 12 else ([['.55', '10']], [['.44', '10']])
        got = self.one(quote)
        timed, final = got['yes', 10], got['yes', SETTLEMENT]
        # .07*p*(1-p) is .0175 at .501; and .017332 at .549, which cash alignment lifts to .0174.
        self.assertEqual((timed['markets'], timed['signals']), (1, 1))
        self.assertEqual(timed['mean_move'], .06)
        self.assertEqual(timed['mean_cost'], round(.01+.001+.0175+.001+.0174, 6))
        self.assertEqual(final['mean_move'], .51)
        self.assertEqual(final['mean_cost'], round(.01+.001+.0175, 6))

    def test_no_side_mirrors_yes_side(self):
        up = self.one(lambda t: lean_yes('.49', '.50') if t < 7 else lean_yes('.55', '.44'))
        down = self.one(lambda t: lean_yes('.49', '.50')[::-1] if t < 7 else lean_yes('.55', '.44')[::-1], result='no')
        for hold in (10, SETTLEMENT):
            a, b = dict(up['yes', hold], buy=None), dict(down['no', hold], buy=None)
            self.assertEqual(a, b)
            self.assertEqual(up['no', hold]['signals'], 0)

    def test_vanished_bid_is_a_total_loss_not_a_missing_row(self):
        got = self.one(lambda t: lean_yes('.49', '.50') if t < 3 else ([], [['.99', '10']]))['yes', 10]
        self.assertEqual(got['signals'], 1)
        self.assertEqual(got['mean_move'], -.49)

    def test_sleep_stops_timed_measurement_but_keeps_payout(self):
        flat = lambda t: lean_yes('.49', '.50')
        whole = self.one(flat)
        slept = self.one(flat, sleep_at=20)
        self.assertLess(slept['yes', 10]['signals'], whole['yes', 10]['signals'])
        self.assertGreater(slept['yes', SETTLEMENT]['signals'], 0)

    def test_unsettled_and_late_holds_are_counted_as_unmeasured(self):
        got = self.one(lambda t: lean_yes('.49', '.50'), settings(horizons=[60]), settle=False)
        self.assertEqual(got['yes', 60]['signals'], 0)
        self.assertGreater(got['yes', 60]['unmeasured']['no_later_quote'], 0)
        self.assertGreater(got['yes', SETTLEMENT]['unmeasured']['no_payout'], 0)

    def test_duplicates_synthetic_and_invalid_files_are_reported_not_used(self):
        flat = lambda t: lean_yes('.49', '.50')
        path = recording(self.folder, 'M', flat)
        demo = recording(self.folder, 'SYNTHETIC-X', flat)
        bad = Path(self.folder)/'bad.jsonl'
        bad.write_text('{}\n')
        report = signal_report([path, path, demo, bad, Path(self.folder)/'missing'], settings())
        self.assertEqual([r['used'] for r in report['recordings']], [True, False, False, False, False])
        self.assertEqual(rows(report)['yes', 10]['markets'], 1)
        self.assertIn('NOT USED', table(report))

    def test_verdicts_need_enough_markets_and_clear_the_whole_table(self):
        def cell(values, tests=30, minimum=10):
            return summarize({i: [(D(str(v)), D('.05'))]*50 for i, v in enumerate(values)}, tests, minimum)
        noise = random.Random(1)
        around = lambda centre, n: [round(centre+noise.uniform(-.01, .01), 4) for _ in range(n)]
        self.assertEqual(cell(around(.2, 9))['verdict'], 'too few markets')
        self.assertEqual(cell(around(.2, 20))['verdict'], 'beats costs')
        self.assertEqual(cell(around(0, 20))['verdict'], 'loses')
        self.assertEqual(cell(around(.05, 20))['verdict'], 'unclear')

    def test_t_critical_matches_published_values(self):
        self.assertAlmostEqual(t_critical(.975, 9), 2.262, places=2)
        self.assertAlmostEqual(t_critical(.975, 19), 2.093, places=3)
        self.assertAlmostEqual(t_critical(.9995, 19), 3.883, places=1)

    def test_command_line_prints_table_and_never_overwrites(self):
        path = recording(self.folder, 'M', lambda t: lean_yes('.49', '.50'))
        report = Path(self.folder)/'r.json'
        command = [sys.executable, str(ROOT/'paper.py'), 'signals', '--files', str(path),
                   '--fee-coefficient', '.07', '--fee-model', 'direct', '--report', str(report)]
        first = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn('Not enough data', first.stdout)
        self.assertEqual(len(json.loads(report.read_text())['rows']), 30)
        self.assertEqual(subprocess.run(command, capture_output=True).returncode, 2)


if __name__ == '__main__':
    unittest.main()
