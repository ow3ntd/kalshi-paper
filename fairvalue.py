"""Price each 15-minute Bitcoin market from Bitcoin itself, then compare with the order book.

The contract pays if the average of the last 60 one-second index prices is at least the strike,
which is the same average taken before the market opened. With no drift and recent volatility,
that final average is treated as normal around the current price.
"""
import hashlib
import math
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from statistics import NormalDist, fmean, median, stdev

from lifecycle import timestamp
from research import digest_file, provenance, replay_recording
from signals import (CONFIDENCE, SETTLEMENT, SignalTape, closing_lines, measure, row_lines,
                     summary_rows, t_critical, tally, trade_fee)

AVERAGING = 60  # Seconds in Kalshi's settlement and strike averages.
EITHER = 'either'
TIME_LEFT = (('over 10 min', 600, math.inf), ('5-10 min', 300, 600), ('1-5 min', 60, 300), ('last minute', 0, 60))


def probability(price, strike, left, rate, average_so_far=None):
    """P(final average >= strike), `left` seconds before close, for variance `rate` per second."""
    if left >= AVERAGING:
        mean = price
        variance = rate*(left-AVERAGING+AVERAGING/3)
    else:
        done = AVERAGING-left
        mean = (done*average_so_far+left*price)/AVERAGING if done else price
        variance = rate*left**3/(3*AVERAGING**2)
    if variance <= 0:
        return 1. if mean >= strike else 0.
    return NormalDist().cdf((mean-strike)/math.sqrt(variance))


class FairValue:
    """Model probability for one market, using only prices finished `delay` seconds before now."""
    def __init__(self, series, window, delay):
        self.series, self.window, self.delay = series, window, delay

    def __call__(self, wall, market):
        """Probability, or a reason why there is none."""
        strike = market.get('floor_strike')
        opened, closed = timestamp(market.get('open_time')), timestamp(market.get('close_time'))
        if (market.get('strike_type') != 'greater_or_equal' or isinstance(strike, bool)
                or not isinstance(strike, (int, float)) or opened is None or closed is None):
            return None, 'no_strike'
        opened, closed = round(opened), round(closed)
        known = wall-self.delay
        spot = next((s for s in self.series if s.covers(opened-AVERAGING, opened) and s.last(known) is not None), None)
        if spot is None:
            return None, 'no_spot_price'
        # The strike is the index's own average before the open: the gap to ours is the level difference.
        shift = strike-spot.mean(opened-AVERAGING, opened)
        rate = spot.variance_rate(known, self.window)
        left = closed-wall
        if rate is None:
            return None, 'not_enough_spot_history'
        if left <= 0:
            return None, 'closed'
        price, so_far = spot.last(known)+shift, None
        if left < AVERAGING:
            begin, end = closed-AVERAGING, math.floor(known)
            so_far = spot.mean(begin, end)+shift if end > begin else price
        return probability(price, strike, left, rate, so_far), None


    def tracking_error(self, market):
        """Dollars between our estimate of the settlement average and the official one."""
        try:
            official = float(market.get('expiration_value') or 'nan')
            strike = float(market.get('floor_strike') or 'nan')
        except ValueError:
            return None
        opened, closed = timestamp(market.get('open_time')), timestamp(market.get('close_time'))
        if not math.isfinite(official) or not math.isfinite(strike) or opened is None or closed is None:
            return None
        opened, closed = round(opened), round(closed)
        for spot in self.series:
            if spot.covers(opened-AVERAGING, closed):
                return (spot.mean(closed-AVERAGING, closed)-spot.mean(opened-AVERAGING, opened)
                        +strike-official)
        return None


def edge_signals(tape, values, args):
    """Buy whichever side the model prices above its full entry cost."""
    slip = D(str(args.slippage))
    for t, book, value in zip(tape.times, tape.books, values):
        if value is None:
            continue
        for side, chance in (('yes', value), ('no', 1-value)):
            quote = book.ask(side)
            price = quote[0]+slip if quote else None
            if price is not None and quote[1] >= 1 and 0 < price < 1:
                edge = chance-float(price+trade_fee('buy', price, args))
                if edge > 0:
                    yield t, side, edge


def compare(per_market, tests, min_markets):
    """Squared error of the model and of the market mid; negative difference favors the model."""
    pairs = [(fmean(m for m, _ in rows), fmean(k for _, k in rows)) for rows in per_market.values()]
    n = len(pairs)
    result = {'markets': n, 'observations': sum(map(len, per_market.values())), 'model_error': None,
              'market_error': None, 'difference': None, 'low': None, 'high': None, 'verdict': 'too few markets'}
    if n:
        gaps = [m-k for m, k in pairs]
        result.update(model_error=round(fmean(m for m, _ in pairs), 6),
                      market_error=round(fmean(k for _, k in pairs), 6), difference=round(fmean(gaps), 6))
        if n >= min_markets:
            half = t_critical(1-(1-CONFIDENCE)/(2*tests), n-1)*stdev(gaps)/math.sqrt(n)
            low, high = fmean(gaps)-half, fmean(gaps)+half
            result.update(low=round(low, 6), high=round(high, 6),
                          verdict='model better' if high < 0 else 'market better' if low > 0 else 'unclear')
    return result


def fair_value_report(paths, spot_paths, series, args, batches=()):
    horizons = [*args.horizons, SETTLEMENT]
    model = FairValue(series, args.window, args.spot_delay)
    recordings, seen, cells, gone = [], {}, {}, Counter()
    scores = {name: {} for name, _, _ in TIME_LEFT}
    overall = {}
    for path in map(Path, paths):
        tape = SignalTape(args.max_gap)
        record = {'recording': str(path), 'used': False}
        recordings.append(record)
        try:
            digest = replay_recording(path, tape)
        except (ValueError, KeyError, TypeError, OSError, ArithmeticError) as error:
            record['reason'] = f'invalid_recording: {error}'
            continue
        ticker = tape.lifecycle.ticker
        record.update(data_sha256=digest, ticker=ticker, usable_snapshots=len(tape.times),
                      payout=str(tape.payout) if tape.payout is not None else None)
        if digest in seen:
            record['reason'] = f'duplicate_of: {seen[digest]}'
            continue
        seen[digest] = str(path)
        found = [model(wall, market) for wall, market in zip(tape.walls, tape.markets)]
        values = [value for value, _ in found]
        record['unpriced_snapshots'] = dict(Counter(reason for value, reason in found if value is None))
        error = model.tracking_error(tape.market) if tape.market else None
        record['tracking_error_dollars'] = round(error, 2) if error is not None else None
        if all(value is None for value in values):
            record['reason'] = 'no_priced_snapshots'
            continue
        record['used'] = True
        results, missing = measure(tape, args, horizons, edge_signals(tape, values, args))
        tally(ticker, ([(EITHER, *r[1:]) for r in results], [(EITHER, *r[1:]) for r in missing]),
              args.edges, cells, gone)
        if tape.payout is None:
            continue
        payout = float(tape.payout)
        for wall, market, book, value in zip(tape.walls, tape.markets, tape.books, values):
            if value is None or book.imbalance is None:
                continue
            mid = float(book.bid('yes')[0]+book.ask('yes')[0])/2
            pair = ((value-payout)**2, (mid-payout)**2)
            left = timestamp(market['close_time'])-wall
            overall.setdefault(ticker, []).append(pair)
            for name, low, high in TIME_LEFT:
                if low <= left < high:
                    scores[name].setdefault(ticker, []).append(pair)
    grid = [(EITHER, e, h) for e in args.edges for h in horizons]
    accuracy = [{'time_left': 'all', **compare(overall, 1, args.min_markets)}]
    accuracy += [{'time_left': name, **compare(scores[name], len(TIME_LEFT), args.min_markets)} for name, _, _ in TIME_LEFT]
    root = Path(__file__).resolve().parent
    data = hashlib.sha256('\n'.join(sorted(seen)).encode()).hexdigest()
    return {'fair_value_report_version': 1, 'created_at_utc': datetime.now(timezone.utc).isoformat(),
            'dataset_kind': 'research_recordings',
            'test': {'horizons': horizons, 'edges': list(args.edges), 'window': args.window,
                     'spot_delay': args.spot_delay, 'min_markets': args.min_markets,
                     'confidence': CONFIDENCE, 'comparisons': len(grid)},
            'accuracy': accuracy, 'rows': summary_rows(grid, cells, gone, args.min_markets, 'min_edge'),
            'recordings': recordings, 'batches': list(batches),
            'provenance': {**provenance(data, vars(args)),
                           'spot_sha256': {str(p): digest_file(Path(p)) for p in spot_paths},
                           'model_source_sha256': {n: digest_file(root/n) for n in ('fairvalue.py', 'signals.py', 'spot.py')}},
            'limitations': [
                'Coinbase last trades stand in for BRTI. The level difference is fixed at the open and can drift.',
                'Returns are treated as normal with recent volatility and no drift; sudden jumps are more common than that.',
                'min_edge is the model price minus ask, slippage and entry fee; timed holds also pay to exit.',
                'Errors are averaged within each market first. Nearby markets are not fully independent.',
                'Snapshot fills are hypothetical. Confirm any promising row on new recordings with settings fixed first.']}


def overview(report):
    used = [r for r in report['recordings'] if r['used']]
    p, t = report['provenance']['parameters'], report['test']
    misses = [abs(r['tracking_error_dollars']) for r in used if r.get('tracking_error_dollars') is not None]
    lines = ['Fair-value test',
             f"Recordings: {len(used)} used / {len(report['recordings'])} submitted; "
             f"{len({r['ticker'] for r in used})} distinct markets",
             f"Volatility window {t['window']}s, spot delay {t['spot_delay']:g}s; "
             f"{p['fee_model']} fees, coefficient {p['fee_coefficient']}",
             *([f"Coinbase stand-in missed the official settlement average by ${median(misses):.2f} "
                f"(median), ${max(misses):.2f} (worst)"] if misses else []),
             '', 'Squared error against the final payout (lower is better; 0.25 is a coin flip)',
             f"{'time left':<13}{'markets':>8}{'model':>9}{'market':>9}{'diff':>9}  {'diff range':<20}verdict"]
    show = lambda v, sign='': '-' if v is None else format(v, sign+'.4f')
    for r in report['accuracy']:
        span = '-' if r['low'] is None else f"{show(r['low'], '+')} to {show(r['high'], '+')}"
        lines.append(f"{r['time_left']:<13}{r['markets']:>8}{show(r['model_error']):>9}{show(r['market_error']):>9}"
                     f"{show(r['difference'], '+'):>9}  {span:<20}{r['verdict']}")
    lines += ['', 'Buying the side the model likes, cents per contract', *row_lines(report['rows'], 'min_edge', 'edge')]
    return '\n'.join(lines+closing_lines(report))
