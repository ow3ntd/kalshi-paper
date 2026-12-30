"""Does an order-book lean predict price moves larger than the cost of trading them?

Measurement only: no portfolio, cash limit, or parameter selection. Every qualifying
snapshot is one hypothetical one-contract taker trade on the side the book leans toward.
"""
import hashlib
import json
import math
from bisect import bisect_left
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from statistics import NormalDist, fmean, stdev

from clocks import EventClock
from collector import quotes
from fees import single_fill_fee
from lifecycle import Lifecycle
from research import provenance, replay_recording

HORIZONS = (10, 30, 60, 120)
THRESHOLDS = (.3, .6, .8)
SETTLEMENT = 'settlement'
SIDES = ('yes', 'no')
CONFIDENCE = .95


class SignalTape:
    """Collect trustworthy book observations and the final payout from one recording."""
    def __init__(self, max_gap):
        self.max_gap = max_gap
        self.clock = EventClock()
        self.lifecycle = Lifecycle()
        self.lifecycle_elapsed = None
        self.payout = None
        self.times, self.books = [], []
        self.walls, self.markets = [], []  # Calendar time and latest contract terms per snapshot.
        self.market = None
        self.skipped = Counter()

    def ingest(self, row):
        kind = row['type']
        if kind not in ('market', 'snapshot', 'error'):
            return
        wall, t = self.clock.observe(row)
        if kind == 'error':
            return
        if kind == 'market':
            if row['ticker'] != row['market']['ticker']:
                raise ValueError('Market event ticker mismatch')
            payout = self.lifecycle.update(row['market'], wall)
            self.lifecycle_elapsed = t
            self.market = row['market']
            if payout is not None:
                if self.payout not in (None, payout):
                    raise ValueError('Conflicting settlement; manual reconciliation required')
                self.payout = payout
            return
        duration = row.get('request_duration_ms')
        seconds = duration/1000 if duration is not None else wall-row.get('requested_at', wall)
        bid, ask = quotes(row['book'])
        if self.clock.discontinuities:
            # Elapsed time is not trustworthy after a sleep; the payout above still is.
            self.skipped['after_clock_discontinuity'] += 1
        elif (self.lifecycle_elapsed is None or t-self.lifecycle_elapsed > self.max_gap
                or not self.lifecycle.can_trade(wall)):
            self.skipped['market_not_observed_active'] += 1
        elif not 0 <= seconds <= self.max_gap:
            self.skipped['slow_request'] += 1
        elif bid is not None and ask is not None and bid >= ask:
            self.skipped['locked_or_crossed_book'] += 1
        else:
            self.times.append(t)
            self.books.append(Book(row['book'], bid, ask))
            self.walls.append(wall)
            self.markets.append(self.market)

    def at(self, target):
        """First observation at or after target, unless it arrives more than max_gap late."""
        i = bisect_left(self.times, target)
        if i == len(self.times) or self.times[i]-target > self.max_gap:
            return None
        return self.times[i], self.books[i]


class Book:
    """Quotes seen from either side. Buying NO means matching a resting YES bid."""
    def __init__(self, raw, bid, ask):
        depth = [sorted(((D(str(p)), D(str(q))) for p, q in raw['orderbook_fp'][name] if D(str(q)) > 0), reverse=True)
                 for name in ('yes_dollars', 'no_dollars')]
        yes, no = depth
        self.bids = {'yes': yes[0] if yes else None, 'no': no[0] if no else None}
        self.spread = ask-bid if bid is not None and ask is not None else None
        y, n = (sum(q for _, q in levels[:3]) for levels in depth)
        # Same three-level definition as the baseline strategy.
        self.imbalance = float((y-n)/(y+n)) if self.spread is not None and 0 < bid < ask < 1 else None

    def bid(self, side):
        return self.bids[side]

    def ask(self, side):
        other = self.bids['no' if side == 'yes' else 'yes']
        return (1-other[0], other[1]) if other else None


def trade_fee(action, price, args):
    return single_fill_fee(action, price, D(str(args.fee_coefficient)), args.fee_model,
                           D(str(args.fee_quantum)))['net_fee']


def lean_signals(tape, args):
    """(time, side, strength) for every snapshot whose book leans and whose spread is acceptable."""
    max_spread = D(str(args.max_spread))
    for t, seen in zip(tape.times, tape.books):
        if seen.imbalance and seen.spread <= max_spread:
            yield t, 'yes' if seen.imbalance > 0 else 'no', abs(seen.imbalance)


def measure(tape, args, horizons, signals):
    """Return (side, strength, horizon, move, cost) per signal, and what could not be measured."""
    slip = D(str(args.slippage))
    results, missing = [], []
    for t, side, lean in signals:
        entry = tape.at(t+args.latency)
        quote = entry and entry[1].ask(side)
        held = entry and entry[1].bid(side)
        price = quote[0]+slip if quote else None
        if not quote or not held or quote[1] < 1 or not 0 < price < 1:
            missing += [(side, lean, h, 'no_entry') for h in horizons]
            continue
        entry_cost = price+trade_fee('buy', price, args)-held[0]
        for h in horizons:
            if h == SETTLEMENT:
                if tape.payout is None:
                    missing.append((side, lean, h, 'no_payout'))
                    continue
                value = tape.payout if side == 'yes' else 1-tape.payout
                results.append((side, lean, h, value-held[0], entry_cost))
                continue
            later = tape.at(entry[0]+h)
            if later is None:
                # Usually the market closed first, or the recording has a hole there.
                missing.append((side, lean, h, 'no_later_quote'))
                continue
            best = later[1].bid(side)
            if best is None:
                # Nobody is bidding. Dropping these would hide the worst losses: value at zero.
                results.append((side, lean, h, -held[0], entry_cost))
                continue
            if best[1] < 1:
                missing.append((side, lean, h, 'no_exit_size'))
                continue
            sale = best[0]-slip
            exit_cost = best[0] if sale <= 0 else slip+trade_fee('sell', sale, args)
            results.append((side, lean, h, best[0]-held[0], entry_cost+exit_cost))
    return results, missing


def t_critical(probability, df):
    """Student-t quantile (Cornish-Fisher expansion); adequate for the df >= 9 used here."""
    z = NormalDist().inv_cdf(probability)
    return (z + (z**3+z)/(4*df) + (5*z**5+16*z**3+3*z)/(96*df**2)
            + (3*z**7+19*z**5+17*z**3-15*z)/(384*df**3)
            + (79*z**9+776*z**7+1482*z**5-1920*z**3-945*z)/(92160*df**4))


def summarize(by_market, tests, min_markets):
    """Average within each market first: signals seconds apart are not independent evidence."""
    markets = list(by_market.values())
    nets = [fmean(float(move-cost) for move, cost in rows) for rows in markets]
    n = len(markets)
    cell = {'markets': n, 'signals': sum(len(rows) for rows in markets),
            'mean_move': None, 'mean_cost': None, 'mean_net': None,
            'net_low': None, 'net_high': None, 'verdict': 'too few markets'}
    if not n:
        return cell
    cell.update(mean_move=round(fmean(fmean(float(m) for m, _ in rows) for rows in markets), 6),
                mean_cost=round(fmean(fmean(float(c) for _, c in rows) for rows in markets), 6),
                mean_net=round(fmean(nets), 6))
    if n >= min_markets:
        # Bonferroni: the whole table, not each row, has the stated confidence.
        half = t_critical(1-(1-CONFIDENCE)/(2*tests), n-1)*stdev(nets)/math.sqrt(n)
        low, high = fmean(nets)-half, fmean(nets)+half
        cell.update(net_low=round(low, 6), net_high=round(high, 6),
                    verdict='beats costs' if low > 0 else 'loses' if high < 0 else 'unclear')
    return cell


def tally(ticker, measured, thresholds, cells, gone):
    """Group one recording's results. Two recordings of one market are one piece of evidence."""
    results, missing = measured
    for threshold in thresholds:
        for side, strength, h, move, cost in results:
            if strength >= threshold:
                cells.setdefault((side, threshold, h), {}).setdefault(ticker, []).append((move, cost))
        for side, strength, h, reason in missing:
            if strength >= threshold:
                gone[side, threshold, h, reason] += 1


def summary_rows(grid, cells, gone, min_markets, strength='min_lean'):
    return [{'buy': key[0], strength: key[1], 'hold': key[2],
             **summarize(cells.get(key, {}), len(grid), min_markets),
             'unmeasured': {k[3]: v for k, v in gone.items() if k[:3] == key}} for key in grid]


def signal_report(paths, args, batches=()):
    horizons = [*args.horizons, SETTLEMENT]
    recordings, seen = [], {}
    cells, gone = {}, Counter()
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
                      skipped_snapshots=dict(tape.skipped),
                      clock_discontinuities=len(tape.clock.discontinuities),
                      payout=str(tape.payout) if tape.payout is not None else None)
        if digest in seen:
            record['reason'] = f'duplicate_of: {seen[digest]}'
            continue
        seen[digest] = str(path)
        if (ticker or '').upper().startswith('SYNTHETIC') and not args.synthetic:
            record['reason'] = 'synthetic_input_requires_synthetic_flag'
            continue
        if not tape.times:
            record['reason'] = 'no_usable_snapshots'
            continue
        record['used'] = True
        tally(ticker, measure(tape, args, horizons, lean_signals(tape, args)), args.thresholds, cells, gone)
    grid = [(s, th, h) for s in SIDES for th in args.thresholds for h in horizons]
    only = getattr(args, 'only', None)
    if only:
        grid = [key for key in grid if key == tuple(only)]
    rows = summary_rows(grid, cells, gone, args.min_markets)
    data = hashlib.sha256('\n'.join(sorted(seen)).encode()).hexdigest()
    test = {'horizons': horizons, 'thresholds': list(args.thresholds), 'min_markets': args.min_markets,
            'confidence': CONFIDENCE, 'comparisons': len(grid)}
    source = {'signals.py': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    return {'signal_report_version': 1, 'created_at_utc': datetime.now(timezone.utc).isoformat(),
            'dataset_kind': 'synthetic_mechanics_demo' if args.synthetic else 'research_recordings',
            'test': test, 'rows': rows, 'recordings': recordings, 'batches': list(batches),
            'provenance': {**provenance(data, vars(args)), 'signal_source_sha256': source},
            'limitations': [
                'move is the change in the best bid of the side bought; cost is spread, slippage and fees.',
                'Hold time runs from the simulated fill to the first snapshot at or after it.',
                'Every qualifying snapshot counts, including overlapping ones; each market is averaged first, so intervals reflect markets, not snapshots.',
                'Intervals assume markets are independent and roughly normal means; nearby markets share the same underlying price.',
                'A position nobody bids for is valued at zero. Timed holds that run past the close are unmeasured, not zero.',
                'Snapshot fills are hypothetical. Confirm any promising row on new recordings with settings fixed first.']}


def cents(value):
    return '-' if value is None else f'{100*value:+.2f}'


def row_lines(rows, strength='min_lean', label='lean'):
    lines = [f"{'buy':<7}{label:>5}{'hold':>12}{'markets':>9}{'signals':>9}{'move':>8}{'cost':>8}{'net':>8}  {'net range':<18}verdict"]
    for r in rows:
        hold = r['hold'] if r['hold'] == SETTLEMENT else f"{r['hold']:g}s"
        span = '-' if r['net_low'] is None else f"{cents(r['net_low'])} to {cents(r['net_high'])}"
        lines.append(f"{r['buy']:<7}{r[strength]:>5g}{hold:>12}{r['markets']:>9}{r['signals']:>9}"
                     f"{cents(r['mean_move']):>8}{cents(r['mean_cost']):>8}{cents(r['mean_net']):>8}  {span:<18}{r['verdict']}")
    return lines


def closing_lines(report):
    lines = [f"NOT USED {r['recording']}: {r['reason']}" for r in report['recordings'] if not r['used']]
    winners = [r for r in report['rows'] if r['verdict'] == 'beats costs']
    if winners:
        lines.append(f'{len(winners)} row(s) beat their costs here. Fix the settings, then confirm on new recordings.')
    elif all(r['verdict'] == 'too few markets' for r in report['rows']):
        lines.append(f"Not enough data: no row has the {report['test']['min_markets']} markets needed for a verdict.")
    else:
        lines.append('No row is shown to beat its costs.')
    return lines


def table(report):
    used = [r for r in report['recordings'] if r['used']]
    p = report['provenance']['parameters']
    return '\n'.join([
        f"Signal test: {report['dataset_kind']}",
        f"Recordings: {len(used)} used / {len(report['recordings'])} submitted; "
        f"{len({r['ticker'] for r in used})} distinct markets",
        f"Fees: {p['fee_model']} model, coefficient {p['fee_coefficient']}; cents per contract",
        '', *row_lines(report['rows']), *closing_lines(report)])
