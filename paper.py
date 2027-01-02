#!/usr/bin/env python3
"""Public GET-only recorder and deliberately simple paper-trading experiment."""
import argparse
import json
import ssl
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from portfolio import Fill, Portfolio
from lifecycle import Lifecycle
from research import replay_recording, provenance, digest_file, compare_reports
from collector import collect, quality, selection_details
from clocks import EventClock
from fees import legacy_fee as fee, single_fill_fee, fee_parameters, BALANCE_PRECISION, inspect_fees

# Kalshi serves REST GETs from a dedicated read host. The write host (external-api.kalshi.com)
# is reported to reject GETs from 2027-01-14; this program never writes, so it needs only this one.
BASE = 'https://external-api-read.kalshi.com/trade-api/v2'
D = Decimal

def get(path, _base=BASE, **params):
    url = _base + path + '?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'User-Agent': 'kalshi-paper-research/0.1'})
    context = ssl.create_default_context()
    # python.org macOS installs may lack their own CA bundle; use system roots.
    if Path('/etc/ssl/cert.pem').exists():
        context.load_verify_locations('/etc/ssl/cert.pem')
    with urllib.request.urlopen(req, timeout=10, context=context) as response:
        return json.load(response)

def book(raw):
    b = raw['orderbook_fp']
    yes = sorted([(D(p), D(q)) for p, q in b['yes_dollars'] if D(q) > 0], reverse=True)
    no = sorted([(D(p), D(q)) for p, q in b['no_dollars'] if D(q) > 0], reverse=True)
    if not yes or not no:
        return None
    bid, bq = yes[0]
    ask, aq = 1-no[0][0], no[0][1]
    if not 0 < bid < ask < 1:
        return None
    y, n = sum(q for _, q in yes[:3]), sum(q for _, q in no[:3])
    return bid, ask, bq, aq, float((y-n)/(y+n))

class Experiment:
    def __init__(self, args, trade_enabled=True, output=print):
        self.a = args
        self.trade_enabled = trade_enabled
        self.output = output
        self.portfolio = Portfolio(D(str(args.cash)))
        self.fee_model = getattr(args, 'fee_model', 'legacy')
        if self.fee_model not in ('legacy', *BALANCE_PRECISION):
            raise ValueError('Unknown fee model')
        if self.fee_model != 'legacy' and self.cash % BALANCE_PRECISION[self.fee_model]:
            raise ValueError('Starting cash must align to the selected balance precision')
        self.fee_details = []
        self.position = None
        self.pending = None
        self.completed = []
        self.last = None
        self.mark = None
        self.mark_at = None
        self.lifecycle = Lifecycle()
        self.clock = EventClock()
        self.lifecycle_elapsed = None

    def invalidate(self):
        self.pending = None
        self.mark = None
        self.mark_at = None

    def ingest(self, row):
        """Same event processing for live recording and offline replay."""
        kind = row.get('type')
        if kind not in ('market', 'snapshot', 'error', 'recording_end'):
            return
        wall, t = self.clock.observe(row)
        if self.clock.discontinuities:
            # Calendar deadlines cannot be repaired without an authoritative clock anchor.
            # Preserve/settle inventory, but suspend simulated trading for this session.
            self.invalidate()
        if kind == 'error':
            self.invalidate()
            self.last = t
            return
        if kind not in ('market', 'snapshot'):
            return
        if self.last is not None and t < self.last:
            raise ValueError('Events must be chronological')
        if self.last is not None and t-self.last > self.a.max_gap:
            self.invalidate()
        duration = row.get('request_duration_ms')
        request_seconds = duration/1000 if duration is not None else wall-row.get('requested_at', wall)
        if request_seconds > self.a.max_gap or request_seconds < 0:
            self.invalidate()
            return
        if kind == 'market':
            if row.get('ticker') != row['market']['ticker']:
                raise ValueError('Market event ticker mismatch')
            payout = self.lifecycle.update(row['market'], wall)
            self.lifecycle_elapsed = t
            if payout is not None:
                first_settlement = self.portfolio.settlement is None
                self.portfolio.settle(payout, wall)
                self.position = None
                if first_settlement:
                    self.output(f'{t:.0f} PAPER SETTLEMENT YES payout={payout}', flush=True)
            if not self.lifecycle.can_trade(wall) or self.portfolio.settlement is not None:
                self.invalidate()
            self.last = t
        else:
            self.step(row)

    @property
    def cash(self):
        return self.portfolio.cash

    @property
    def fees(self):
        return self.portfolio.fees

    def step(self, row):
        wall, t = self.clock.observe(row)
        if not self.trade_enabled:
            self.last = t
            return
        # Legacy files without lifecycle events retain snapshot-only behavior.
        if self.clock.discontinuities or self.portfolio.settlement is not None or (self.lifecycle.ticker is not None and
                (not self.lifecycle.can_trade(wall) or t-self.lifecycle_elapsed > self.a.max_gap)):
            self.invalidate()
            self.last = t
            return
        b = book(row['book'])
        # Expire pending instructions across recording/network gaps.
        if self.last is not None and t-self.last > self.a.max_gap:
            self.pending = None
        self.last = t
        if b is None:
            self.pending = None
            self.mark = None
            self.mark_at = None
            return
        bid, ask, bq, aq, imbalance = b
        self.mark = bid if bq >= 1 else None
        self.mark_at = wall if self.mark is not None else None
        slip = D(str(self.a.slippage))
        if self.pending and t >= self.pending[1]:
            action = self.pending[0]
            self.pending = None
            p = ask+slip if action == 'buy' else bid-slip
            components = (single_fill_fee(action, p, D(str(self.a.fee_coefficient)),
                          self.fee_model, D(str(self.a.fee_quantum))) if 0 < p < 1 else None)
            f = components['net_fee'] if components else D(0)
            filled = False
            if action == 'buy' and aq >= 1 and 0 < p < 1 and self.cash >= p+f:
                self.portfolio.apply(Fill('buy', p, D(1), f, wall))
                self.position = (p+f, t)
                filled = True
                self.output(f'{t:.0f} PAPER BUY 1 YES @ {p} fee={f}', flush=True)
            elif action == 'sell' and self.position and bq >= 1 and 0 < p < 1:
                pnl = p-f-self.position[0]
                self.portfolio.apply(Fill('sell', p, D(1), f, wall))
                self.completed.append(float(pnl))
                self.position = None
                filled = True
                self.output(f'{t:.0f} PAPER SELL 1 YES @ {p} net_pnl={pnl}', flush=True)
            if filled:
                self.fee_details.append({'order_number': len(self.portfolio.fills), 'side': action,
                    'timestamp': wall, **{k: str(v) if v is not None else None for k, v in components.items()}})
        if self.pending is None:
            if self.position and t-self.position[1] >= self.a.hold:
                self.pending = ('sell', t+self.a.latency)
            elif not self.position and imbalance >= self.a.threshold and ask-bid <= D(str(self.a.max_spread)):
                self.pending = ('buy', t+self.a.latency)

    def report(self):
        return {'report_version': 5,
                'fee_assumptions': fee_parameters(vars(self.a)),
                'fee_details': self.fee_details,
                'strategy_clock': self.clock.mode,
                'clock_discontinuities': self.clock.discontinuities,
                'trading_suspended_for_clock': bool(self.clock.discontinuities),
                'market_status': self.lifecycle.status,
                'lifecycle_observed_at': self.lifecycle.last_observed,
                'lifecycle_tracking': self.lifecycle.ticker is not None,
                'settlement': self.portfolio.settlement,
                'completed_round_trips': len(self.completed),
                **{k: float(v) if v is not None else None for k, v in self.portfolio.valuation(self.mark).items()},
                'bid_mark_received_at': self.mark_at,
                'fills': [{'side': f.side, 'price': str(f.price), 'quantity': str(f.quantity),
                           'fee': str(f.fee), 'timestamp': f.timestamp} for f in self.portfolio.fills],
                'pending_action': self.pending[0] if self.pending else None,
                'warning': 'Snapshot fills are hypothetical. Clock discontinuities suspend trading for the remainder of the session; observed final settlement remains supported. Unsettled inventory may have unknown value. No settlement fee assumed. Legacy wall-only recordings cannot provide monotonic duration guarantees.'}

def pooled(a):
    """Recording paths from --files and stopped --batch directories, with batch evidence."""
    paths, contexts = list(a.files), []
    for directory in a.batch:
        from batch import batch_inputs
        found, context = batch_inputs(directory)
        paths += found
        contexts.append(context)
    return paths, contexts

def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='command', required=True)
    listing = sub.add_parser('markets', help='List open markets; optional series filter')
    listing.add_argument('--series')
    listing.add_argument('--details', action='store_true', help='Explain contract selection using raw lifecycle times')
    listing.add_argument('--min-remaining-seconds', type=float, default=300)
    comparison = sub.add_parser('compare', help='Compare two versioned experiment reports')
    comparison.add_argument('left')
    comparison.add_argument('right')
    fee_check = sub.add_parser('fees', help='Save a dated public fee-metadata check; no account or orders')
    fee_selection = fee_check.add_mutually_exclusive_group(required=True)
    fee_selection.add_argument('--series')
    fee_selection.add_argument('--ticker', help='Also check this market, its event overrides, and event fee changes')
    fee_check.add_argument('--report', help='New evidence report path; existing files are never overwritten')
    recording = sub.add_parser('collect', help='Record public data without running a strategy')
    selection = recording.add_mutually_exclusive_group(required=True)
    selection.add_argument('--ticker')
    selection.add_argument('--series', help='Automatically choose earliest-closing active binary market')
    recording.add_argument('--file', help='New recording path; otherwise generated under recordings/')
    recording.add_argument('--minutes', type=float, default=5)
    recording.add_argument('--until-settlement', action='store_true',
                           help='Follow the selected contract until a final payout; replaces --minutes')
    recording.add_argument('--max-wait-minutes', type=float, default=30,
                           help='Total collection cap with --until-settlement, including trading (default: 30)')
    recording.add_argument('--interval', type=float, default=2)
    recording.add_argument('--min-remaining-seconds', type=float, default=300,
                           help='Minimum lifetime for automatic --series selection (default: 300; 0 allows any unexpired market)')
    diagnostic = sub.add_parser('quality', help='Inspect recording quality without a strategy')
    diagnostic.add_argument('--file', required=True)
    batch = sub.add_parser('batch', help='Record consecutive distinct markets, bounded by attempts and elapsed time')
    batch.add_argument('--series', required=True)
    batch.add_argument('--sessions', type=int, default=3, help='Maximum attempted sessions, including timeouts/failures (default 3)')
    batch.add_argument('--max-minutes', type=float, default=60, help='Total batch time limit, including discovery and settlement waits')
    batch.add_argument('--session-max-minutes', type=float, default=25, help='Maximum recording time per contract')
    batch.add_argument('--min-remaining-seconds', type=float, default=300)
    batch.add_argument('--interval', type=float, default=2)
    batch.add_argument('--retry-seconds', type=float, default=15, help='Discovery retry interval; errors use capped backoff')
    batch.add_argument('--directory', help='New batch directory; generated under recordings/ if omitted')
    spot = sub.add_parser('spot', help='Save public Coinbase BTC-USD prices covering the given recordings')
    spot.add_argument('--files', nargs='+', default=[], help='Recordings to cover')
    spot.add_argument('--batch', nargs='+', default=[], help='Stopped batch directories to cover')
    spot.add_argument('--out', required=True, help='New spot price file')
    spot.add_argument('--lookback', type=int, default=3600, help='Seconds of history before each market opens')
    for name in ('run', 'replay', 'evaluate', 'signals', 'fairvalue'):
        s = sub.add_parser(name, help='Measure price moves after each book lean against trading costs'
                           if name == 'signals' else 'Test a Bitcoin fair-value model against the order book'
                           if name == 'fairvalue' else None)
        if name in ('signals', 'fairvalue'):
            s.add_argument('--files', nargs='+', default=[], help='Recordings to pool')
            s.add_argument('--batch', nargs='+', default=[], help='Stopped batch directories to pool')
            s.add_argument('--horizons', nargs='+', type=float, default=[10, 30, 60, 120],
                           help='Seconds held; settlement is always added')
            s.add_argument('--min-markets', type=int, default=20, help='Distinct markets needed for a verdict (at least 10)')
        if name == 'signals':
            s.add_argument('--thresholds', nargs='+', type=float, default=[.3, .6, .8],
                           help='Minimum absolute lean, tested on both sides (replaces --threshold)')
            s.add_argument('--only', nargs=3, metavar=('SIDE', 'LEAN', 'HOLD'),
                           help='Retest one row chosen in advance, such as: no 0.6 settlement. Use only new recordings')
            s.add_argument('--synthetic', action='store_true', help='Label this as a mechanics demo')
        elif name == 'fairvalue':
            s.add_argument('--spot', nargs='+', required=True, help='Price files saved by the spot command')
            s.add_argument('--edges', nargs='+', type=float, default=[.02, .05, .1],
                           help='Minimum model edge in dollars after entry costs')
            s.add_argument('--window', type=int, default=1800, help='Seconds of prices used to estimate volatility')
            s.add_argument('--spot-delay', type=float, default=1, help='Seconds before a spot price counts as known')
        elif name == 'evaluate':
            inputs = s.add_mutually_exclusive_group(required=True)
            inputs.add_argument('--files', nargs='+', help='Recordings to evaluate as a fixed cohort')
            inputs.add_argument('--batch', help='Stopped batch directory; includes every attempted session')
            s.add_argument('--synthetic', action='store_true', help='Label this entire evaluation as a mechanics demo')
        else:
            s.add_argument('--file', required=True, help='New JSONL recording (run) or existing recording (replay)')
        s.add_argument('--report', help='New report path; existing reports are never overwritten')
        s.add_argument('--fee-coefficient', type=float, required=True, help='Explicit effective taker coefficient (base rate times multiplier); verify market and date')
        s.add_argument('--fee-model', choices=['legacy', 'direct', 'non-direct'], default='legacy',
                       help='legacy reproduces fee-only rounding; direct/non-direct model documented cash alignment')
        s.add_argument('--fee-quantum', type=float, help='Legacy fee-only rounding increment (default .01); unavailable with direct/non-direct')
        s.add_argument('--cash', type=float, default=1000)
        s.add_argument('--hold', type=float, default=60)
        s.add_argument('--latency', type=float, default=1)
        s.add_argument('--max-gap', type=float, default=15)
        s.add_argument('--threshold', type=float, default=.6)
        s.add_argument('--max-spread', type=float, default=.02)
        s.add_argument('--slippage', type=float, default=.001, help='Extra dollars per contract on EACH leg')
        if name == 'run':
            s.add_argument('--ticker', required=True)
            s.add_argument('--interval', type=float, default=2)
            s.add_argument('--minutes', type=float, default=30)
    a = p.parse_args()
    if a.command == 'batch':
        from batch import collect_batch
        try:
            collect_batch(a, get)
        except (OSError, ValueError, KeyError, TypeError) as error:
            p.exit(2, f'Batch error: {error}\n')
        return
    if a.command == 'fees':
        from evaluation import save_report
        target = Path(a.report) if a.report else Path('reports')/f'fee-check-{uuid.uuid4().hex}.json'
        try:
            if target.exists():
                raise FileExistsError(f'Report already exists: {target}')
            result = inspect_fees(get, series_ticker=a.series, ticker=a.ticker)
            save_report(result, target)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
            p.exit(2, f'Fee check error: {error}\n')
        print(json.dumps({k: v for k, v in result.items() if k != 'evidence'}, indent=2))
        print('Fee evidence report:', target)
        return
    if a.command == 'quality':
        print(json.dumps(quality(a.file), indent=2))
        return
    if a.command == 'collect':
        if not 1 <= a.interval < float('inf') or not 0 < a.minutes < float('inf'):
            p.error('interval must be finite and >=1 second; minutes finite and positive')
        if not 0 <= a.min_remaining_seconds < float('inf'):
            p.error('min-remaining-seconds must be finite and nonnegative')
        if not 0 < a.max_wait_minutes < float('inf'):
            p.error('max-wait-minutes must be finite and positive')
        try:
            collect(a, get)
        except (OSError, ValueError, KeyError) as error:
            p.exit(2, f'Collection error: {error}\n')
        return
    if a.command == 'compare':
        result = compare_reports(json.loads(Path(a.left).read_text()), json.loads(Path(a.right).read_text()))
        print(json.dumps(result, indent=2))
        return
    if a.command == 'markets':
        if not 0 <= a.min_remaining_seconds < float('inf'):
            p.error('min-remaining-seconds must be finite and nonnegative')
        params = {'status': 'open', 'limit': 100, 'mve_filter': 'exclude'}
        if a.series:
            params['series_ticker'] = a.series
        markets = get('/markets', **params)['markets']
        now = time.time()
        if a.details:
            print(json.dumps({'computer_time_utc': datetime.fromtimestamp(now, timezone.utc).isoformat(),
                              'markets': [selection_details(m, now, a.min_remaining_seconds) for m in markets]}, indent=2))
        else:
            for m in markets:
                print(m['ticker'], '|', m.get('title', ''), '| bid', m.get('yes_bid_dollars'), 'ask', m.get('yes_ask_dollars'))
        print('First page only. Use --series to narrow the selection.')
        return
    if a.command in ('spot', 'signals', 'fairvalue') and not a.files and not a.batch:
        p.error('Give --files, --batch, or both')
    if a.command == 'spot':
        from functools import partial
        import spot as spot_prices
        if a.lookback < 60:
            p.error('lookback must be at least 60 seconds')
        try:
            paths, _ = pooled(a)
            # A batch can list an attempt that stopped before its recording file was created.
            missing = [path for path in paths if not Path(path).exists()]
            for path in missing:
                print('No recording, skipped:', path)
            spans = [span for span in map(spot_prices.recording_span, (q for q in paths if q not in missing)) if span]
            if not spans:
                raise ValueError('No recording states when its market opens and closes')
            print('Spot prices:', spot_prices.fetch(partial(get, _base=spot_prices.BASE),
                                                    [(o-a.lookback, c+5) for o, c in spans], a.out))
        except (OSError, ValueError, KeyError, TypeError) as error:
            p.exit(2, f'Spot price error: {error}\n')
        return
    if a.fee_model != 'legacy' and a.fee_quantum is not None:
        p.error('fee-quantum applies only to the legacy model; direct/non-direct use fixed balance precision')
    if a.fee_quantum is None:
        a.fee_quantum = .01
    for field in ('cash', 'hold', 'latency', 'max_gap', 'fee_quantum', 'max_spread'):
        if not 0 < getattr(a, field) < float('inf'):
            p.error(field+' must be finite and positive')
    if not 0 <= a.threshold <= 1 or not 0 <= a.slippage < 1 or not 0 <= a.fee_coefficient < float('inf'):
        p.error('Invalid threshold, slippage, or fee coefficient')
    if a.fee_model != 'legacy' and D(str(a.cash)) % BALANCE_PRECISION[a.fee_model]:
        p.error('Starting cash must align to the selected balance precision')
    if a.command in ('signals', 'fairvalue'):
        from evaluation import save_report
        levels = a.thresholds if a.command == 'signals' else a.edges
        if not all(0 < h < float('inf') for h in a.horizons) or not all(0 < t <= 1 for t in levels):
            p.error('horizons must be finite and positive; thresholds and edges above 0 and at most 1')
        if len(set(a.horizons)) < len(a.horizons) or len(set(levels)) < len(levels):
            p.error('horizons, thresholds and edges must not repeat')
        if a.command == 'signals' and a.only:
            side, lean, hold = a.only
            try:
                a.only = (side, float(lean), hold if hold == 'settlement' else float(hold))
            except ValueError:
                p.error('--only needs a side, a lean and a hold, such as: no 0.6 settlement')
            if side not in ('yes', 'no') or a.only[1] not in a.thresholds or a.only[2] not in (*a.horizons, 'settlement'):
                p.error('--only must name a row that the table would contain')
        if a.command == 'fairvalue' and (a.window < 60 or not 0 <= a.spot_delay < float('inf')):
            p.error('window must be at least 60 seconds; spot-delay finite and nonnegative')
        if a.min_markets < 10:
            p.error('min-markets must be at least 10')
        try:
            report_path = Path(a.report) if a.report else Path('reports')/f'{a.command}-{uuid.uuid4().hex}.json'
            if report_path.exists():
                raise FileExistsError(f'Report already exists: {report_path}')
            paths, contexts = pooled(a)
            if a.command == 'signals':
                from signals import signal_report, table
                result = signal_report(paths, a, contexts)
            else:
                from fairvalue import fair_value_report, overview as table
                from spot import load
                result = fair_value_report(paths, a.spot, load(a.spot), a, contexts)
            save_report(result, report_path)
        except (OSError, ValueError, KeyError) as error:
            p.exit(2, f'{a.command} error: {error}\n')
        print(table(result))
        print('Report:', report_path)
        return
    if a.command == 'evaluate':
        from evaluation import evaluate, save_report, overview
        try:
            report_path = Path(a.report) if a.report else Path('reports')/f'evaluation-{uuid.uuid4().hex}.json'
            if report_path.exists():
                raise FileExistsError(f'Report already exists: {report_path}')
            paths, context = a.files, None
            if a.batch:
                from batch import batch_inputs
                paths, context = batch_inputs(a.batch)
            result = evaluate(paths, a, Experiment, synthetic=a.synthetic, batch_context=context)
            save_report(result, report_path)
        except (OSError, ValueError, KeyError) as error:
            p.exit(2, f'Evaluation error: {error}\n')
        print(overview(result))
        print('Evaluation report:', report_path)
        return
    e = Experiment(a)
    path = Path(a.file)
    report_path = Path(a.report) if a.report else path.parent/'reports'/f'{path.stem}-{uuid.uuid4().hex}.json'
    if report_path.exists():
        p.error(f'Report already exists: {report_path}. Choose a new --report filename.')
    if a.command == 'replay':
        # Fail without publishing a success report if replay is invalid or interrupted.
        data_hash = replay_recording(path, e)
    try:
        if a.command == 'run':
            if a.interval < 1 or a.minutes <= 0:
                p.error('interval must be >=1 second and minutes positive')
            market = get('/markets/'+urllib.parse.quote(a.ticker, safe=''))['market']
            end = time.monotonic()+a.minutes*60
            # Exclusive creation avoids mixing runs or accidentally overwriting evidence.
            with path.open('x') as f:
                f.write(json.dumps({'type': 'metadata', 'market': market, 'settings': vars(a)})+'\n')
                f.flush()
                failures = 0
                while time.monotonic() < end:
                    start = time.time()
                    try:
                        market = get('/markets/'+urllib.parse.quote(a.ticker, safe=''))['market']
                        row = {'type': 'market', 'ticker': a.ticker, 'requested_at': start,
                               'received_at': time.time(), 'market': market}
                        f.write(json.dumps(row)+'\n')
                        f.flush()
                        e.ingest(row)
                        if e.portfolio.settlement is not None:
                            break
                        if e.lifecycle.can_trade(time.time()):
                            requested = time.time()
                            raw = get('/markets/'+urllib.parse.quote(a.ticker, safe='')+'/orderbook', depth=10)
                            row = {'type': 'snapshot', 'ticker': a.ticker, 'requested_at': requested, 'received_at': time.time(), 'book': raw}
                            f.write(json.dumps(row)+'\n')
                            f.flush()
                            e.ingest(row)
                        else:
                            e.invalidate()
                        failures = 0
                    except (OSError, ValueError, KeyError) as error:
                        failures += 1
                        event = {'type': 'error', 'at': time.time(), 'message': str(error)}
                        e.ingest(event)
                        f.write(json.dumps(event)+'\n')
                        f.flush()
                        print('Data error:', error, flush=True)
                        time.sleep(min(30, 2**min(failures, 5)))
                    time.sleep(max(0, a.interval-(time.time()-start)))
    except KeyboardInterrupt:
        print('\nStopped; recording preserved.')
    if a.command == 'run':
        data_hash = digest_file(path)
    report = {'settings': vars(a), 'created_at_utc': datetime.now(timezone.utc).isoformat(),
              'provenance': provenance(data_hash, vars(a)), **e.report()}
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open('x') as f:
        f.write(json.dumps(report, indent=2, allow_nan=False)+'\n')
    print(json.dumps(report, indent=2))
    print('Report:', report_path)

if __name__ == '__main__':
    main()
