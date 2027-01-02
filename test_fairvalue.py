import argparse
import io
import json
import math
import random
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import paper
import spot
from fairvalue import FairValue, compare, fair_value_report, overview, probability
from signals import SETTLEMENT, signal_report
from test_signals import lean_yes, recording, settings as signal_settings

ROOT = Path(__file__).resolve().parent
OPEN = 1_800_000_000


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def walk(seed, start, end, sigma=5., level=80000.):
    noise, price, rows = random.Random(seed), level, []
    for s in range(start, end):
        price += noise.gauss(0, sigma)
        rows.append([s, price])
    return {'start': start, 'end': end, 'prices': rows}


def terms(strike, opened=OPEN):
    return {'ticker': 'M', 'status': 'active', 'strike_type': 'greater_or_equal', 'floor_strike': strike,
            'open_time': iso(opened), 'close_time': iso(opened+900)}


class FakeTrades:
    """One trade every half second; ids increase with time."""
    def __init__(self, first, count, fail=0):
        self.rows = [{'trade_id': i+1, 'time': iso(first+i/2), 'price': str(100+i)} for i in range(count)]
        self.fail, self.calls = fail, 0

    def __call__(self, path, limit, after=None):
        self.calls += 1
        if self.fail:
            self.fail -= 1
            raise OSError('temporary')
        rows = self.rows if after is None else self.rows[:max(0, int(after)-1)]
        return rows[-limit:][::-1]


class SpotTests(unittest.TestCase):
    def test_fetches_last_trade_of_each_second_across_pages_and_retries(self):
        source = FakeTrades(1000, 20000, fail=2)
        prices = spot.Trades(source, sleep=lambda s: None).seconds(3000, 5000)
        self.assertEqual(sorted(prices), list(range(3000, 5000)))
        # Second 3000 holds trades 4000 and 4001; the later one is priced 100+4001.
        self.assertEqual(prices[3000], 4101)
        self.assertLess(source.calls, 40)

    def test_rejects_unfinished_range_and_client_errors(self):
        trades = spot.Trades(FakeTrades(1000, 100), sleep=lambda s: None)
        with self.assertRaises(ValueError):
            trades.seconds(1000, 9999)
        def refused(*args, **kwargs):
            refused.calls += 1
            error = OSError('no')
            error.code = 403
            raise error
        refused.calls = 0
        with self.assertRaises(OSError):
            spot.Trades(refused, sleep=lambda s: None).page()
        self.assertEqual(refused.calls, 1)

    def test_file_round_trip_merges_overlaps_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)/'spot.json'
            quiet = lambda *a, **k: None
            spot.fetch(FakeTrades(0, 20000), [(100, 300), (200, 400), (900, 950)], out, quiet, quiet)
            series = spot.load([out])
            self.assertEqual([(s.start, s.end) for s in series], [(100, 400), (900, 950)])
            with self.assertRaises(FileExistsError):
                spot.fetch(FakeTrades(0, 20000), [(100, 300)], out, quiet, quiet)

    def test_series_statistics(self):
        series = spot.SpotSeries(walk(1, 0, 4000))
        prices = [p for _, p in walk(1, 0, 4000)['prices']]
        self.assertAlmostEqual(series.mean(100, 160), sum(prices[100:160])/60, places=6)
        self.assertEqual(series.last(200.9), prices[199])  # Second 200 has not finished.
        self.assertAlmostEqual(series.variance_rate(3990, 3600), 25, delta=6)
        gap = spot.SpotSeries({'start': 0, 'end': 200, 'prices': [[0, 1.], [100, 2.]]})
        self.assertEqual(gap.last(20), 1.)
        self.assertIsNone(gap.last(60))  # Stale after thirty quiet seconds.


class ModelTests(unittest.TestCase):
    def test_probability_matches_simulation_before_and_inside_the_last_minute(self):
        noise = random.Random(3)
        for left, strike in ((300, 40), (30, 5)):
            wins = 0
            for _ in range(4000):
                price, collected = 0., [0.]*(60-left if left < 60 else 0)
                for remaining in range(left, 0, -1):
                    price += noise.gauss(0, 3)
                    if remaining <= 60:
                        collected.append(price)
                wins += sum(collected)/60 >= strike
            self.assertAlmostEqual(probability(0., strike, left, 9., 0.), wins/4000, delta=.03)

    def test_uses_strike_to_remove_level_difference_and_never_looks_ahead(self):
        segment = walk(4, OPEN-3600, OPEN+900)
        base = spot.SpotSeries(segment)
        strike = base.mean(OPEN-60, OPEN)
        now = OPEN+400.5
        value, _ = FairValue([base], 1800, 1)(now, terms(strike))
        shifted = {**segment, 'prices': [[s, p+75] for s, p in segment['prices']]}
        self.assertAlmostEqual(FairValue([spot.SpotSeries(shifted)], 1800, 1)(now, terms(strike))[0], value, places=6)
        future = {**segment, 'prices': [[s, p if s < OPEN+399 else 1.] for s, p in segment['prices']]}
        self.assertAlmostEqual(FairValue([spot.SpotSeries(future)], 1800, 1)(now, terms(strike))[0], value, places=6)
        self.assertEqual(FairValue([base], 1800, 1)(now, terms(None)), (None, 'no_strike'))
        self.assertEqual(FairValue([base], 1800, 1)(OPEN+90000, terms(strike)), (None, 'no_spot_price'))

    def test_compare_needs_a_consistent_difference(self):
        better = {i: [(.1+i/1000, .2)] for i in range(20)}
        self.assertEqual(compare(better, 1, 20)['verdict'], 'model better')
        self.assertEqual(compare({i: [(b, a)] for i, [(a, b)] in better.items()}, 1, 20)['verdict'], 'market better')
        self.assertEqual(compare(better, 1, 21)['verdict'], 'too few markets')


class ReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def market(self, seed, fair):
        """A recorded market quoting either a frozen 50/50 or the model's own probability."""
        opened = OPEN+seed*10000
        segment = walk(seed, opened-3600, opened+905)
        series = spot.SpotSeries(segment)
        strike = series.mean(opened-60, opened)
        final = series.mean(opened+840, opened+900)
        info = {**terms(strike, opened), 'ticker': f'M{seed}'}
        model, rows = FairValue([series], 1800, 1), []
        def add(kind, t, **extra):
            rows.append({'type': kind, 'ticker': info['ticker'], 'received_at': t, 'requested_at': t,
                         'elapsed_s': t-opened, 'request_duration_ms': 0, **extra})
        for t in range(opened, opened+899, 6):
            add('market', t, market=info)
            mid = min(.97, max(.03, model(t, info)[0])) if fair else .5
            add('snapshot', t, book={'orderbook_fp': {'yes_dollars': [[f'{mid-.01:.2f}', '50']],
                                                      'no_dollars': [[f'{1-mid-.01:.2f}', '50']]}})
        add('market', opened+901, market={**info, 'status': 'finalized', 'result': 'yes' if final >= strike else 'no',
                                          'expiration_value': f'{final:.2f}'})
        path = self.folder/f'{info["ticker"]}.jsonl'
        path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
        return path, segment

    def run_report(self, fair):
        made = [self.market(seed, fair) for seed in range(1, 25)]
        args = argparse.Namespace(cash=1000, hold=60, latency=1, max_gap=15, threshold=.6, max_spread=.02,
            slippage=.001, fee_coefficient=.07, fee_quantum=.01, fee_model='direct', horizons=[60],
            edges=[.05], min_markets=20, window=1800, spot_delay=1)
        return fair_value_report([p for p, _ in made], [], [spot.SpotSeries(s) for _, s in made], args)

    def test_finds_an_edge_only_when_the_book_is_wrong(self):
        stale, fair = self.run_report(False), self.run_report(True)
        self.assertEqual(stale['accuracy'][0]['verdict'], 'model better')
        self.assertEqual({r['hold']: r for r in stale['rows']}[SETTLEMENT]['verdict'], 'beats costs')
        self.assertEqual(stale['recordings'][0]['tracking_error_dollars'], 0)
        # A book quoting the model's own price differs only by rounding to whole cents.
        self.assertAlmostEqual(fair['accuracy'][0]['difference'], 0, delta=.002)
        self.assertLess(stale['accuracy'][0]['difference'], -.05)
        self.assertEqual({r['hold']: r for r in fair['rows']}[SETTLEMENT]['signals'], 0)
        self.assertIn('model better', overview(stale))

    def test_command_line(self):
        path, segment = self.market(1, True)
        prices = self.folder/'spot.json'
        prices.write_text(json.dumps({'spot_version': 1, 'segments': [segment]}))
        done = subprocess.run([sys.executable, str(ROOT/'paper.py'), 'fairvalue', '--files', str(path), '--spot', str(prices),
                               '--fee-coefficient', '.07', '--fee-model', 'direct', '--report', str(self.folder/'r.json')],
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('too few markets', done.stdout)
        self.assertEqual(spot.recording_span(path), (OPEN+10000, OPEN+10900))


class SpotCommandTests(unittest.TestCase):
    def test_saves_prices_covering_the_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = terms(80000.)
            path, out = Path(tmp)/'m.jsonl', Path(tmp)/'spot.json'
            path.write_text(json.dumps({'type': 'market', 'ticker': 'M', 'market': info})+'\n')
            source = FakeTrades(OPEN-300, 4000)
            fake = lambda path, _base, **params: source(path, **params)
            command = ['paper.py', 'spot', '--files', str(path), str(Path(tmp)/'never-recorded.jsonl'),
                       '--out', str(out), '--lookback', '60']
            with mock.patch('paper.get', fake), mock.patch('spot.PAUSE', 0), mock.patch('sys.argv', command), \
                    mock.patch('sys.stdout', io.StringIO()):
                paper.main()
            series = spot.load([out])
            self.assertEqual([(s.start, s.end) for s in series], [(OPEN-60, OPEN+905)])


class RetestTests(unittest.TestCase):
    def test_only_reports_the_single_planned_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = recording(tmp, 'M', lambda t: lean_yes('.49', '.50')[::-1])
            report = signal_report([path], signal_settings(only=('no', .6, SETTLEMENT)))
            self.assertEqual([(r['buy'], r['hold']) for r in report['rows']], [('no', SETTLEMENT)])
            self.assertEqual(report['test']['comparisons'], 1)


if __name__ == '__main__':
    unittest.main()
