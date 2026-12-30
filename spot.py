"""Public Coinbase BTC-USD trades reduced to one last price per second. GET-only, no account.

Kalshi settles on CF Benchmarks' BRTI, which is not freely available. Coinbase is a stand-in;
fairvalue.py removes the level difference using each market's published strike.
"""
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path

from lifecycle import timestamp

BASE = 'https://api.exchange.coinbase.com'
PRODUCT = 'BTC-USD'
PAGE = 1000
PAUSE = .15  # Below the public per-IP request limit.


def recording_span(path):
    """(open, close) of the recorded market in calendar seconds, or None."""
    with Path(path).open() as f:
        for line in f:
            row = json.loads(line)
            if row.get('type') == 'market':
                opened = timestamp(row['market'].get('open_time'))
                closed = timestamp(row['market'].get('close_time'))
                return (opened, closed) if opened and closed else None
    return None


def merge(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


class Trades:
    def __init__(self, getter, sleep=time.sleep, retries=6):
        self.getter, self.sleep, self.retries = getter, sleep, retries

    def page(self, after=None):
        """Newest-first trades with id below `after`, as (id, time, price)."""
        params = {'limit': PAGE}
        if after is not None:
            params['after'] = after
        for attempt in range(self.retries):
            self.sleep(PAUSE if not attempt else min(60, 2**attempt))
            try:
                raw = self.getter(f'/products/{PRODUCT}/trades', **params)
                break
            except OSError as error:
                # Retry throttling, server errors and dropped connections; other HTTP errors are final.
                code = getattr(error, 'code', None)
                if attempt == self.retries-1 or (code is not None and code != 429 and code < 500):
                    raise
        rows = [(int(r['trade_id']), timestamp(r['time']), float(r['price'])) for r in raw]
        if any(not math.isfinite(p) or p <= 0 for _, _, p in rows) or any(a[0] <= b[0] for a, b in zip(rows, rows[1:])):
            raise ValueError('Invalid or unordered trade response')
        return rows

    def cursor_after(self, when):
        """Smallest known id whose page starts at or after `when`, found by bisection."""
        newest = self.page()
        if not newest or newest[0][1] < when:
            raise ValueError('Requested range has not finished yet')
        low, high = 1, newest[0][0]+1
        while high-low > PAGE:
            middle = (low+high)//2
            rows = self.page(middle)
            if rows and rows[0][1] >= when:
                high = middle
            else:
                low = middle
        return high

    def seconds(self, start, end):
        """{whole second: last trade price} for start <= time < end."""
        after, prices = self.cursor_after(end), {}
        while True:
            rows = self.page(after)
            if not rows:
                raise ValueError('Trade history ended before the requested range')
            for _, at, price in rows:
                if start <= at < end:
                    prices.setdefault(math.floor(at), price)  # Newest first: first seen is the last trade.
            if rows[-1][1] < start:
                return prices
            after = rows[-1][0]


def fetch(getter, spans, out, output=print, sleep=time.sleep):
    out = Path(out)
    if out.exists():
        raise FileExistsError(f'Spot file already exists: {out}')
    trades, segments = Trades(getter, sleep), []
    for start, end in merge(spans):
        prices = trades.seconds(start, end)
        segments.append({'start': start, 'end': end, 'prices': [[s, prices[s]] for s in sorted(prices)]})
        output(f'{datetime.fromtimestamp(start, timezone.utc):%Y-%m-%d %H:%M} UTC, '
               f'{(end-start)/3600:.1f}h: {len(prices)} seconds with trades', flush=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x') as f:
        json.dump({'spot_version': 1, 'source': BASE, 'product': PRODUCT,
                   'fetched_at_utc': datetime.now(timezone.utc).isoformat(), 'segments': segments}, f, allow_nan=False)
        f.write('\n')
    return out


class SpotSeries:
    """Per-second prices, carried forward over quiet seconds, with fast windowed statistics."""
    STEP = 10  # Seconds per return; long enough to mute bid/ask bounce.

    def __init__(self, segment, max_quiet=30):
        prices = segment['prices']
        if not prices:
            raise ValueError('Spot segment has no trades')
        self.start = prices[0][0]
        self.end = min(math.ceil(segment['end']), prices[-1][0]+max_quiet)
        self.price, self.fresh = [], []
        known, last, seen = dict(map(tuple, prices)), None, None
        for s in range(self.start, self.end):
            if s in known:
                last, seen = known[s], s
            self.price.append(last)
            self.fresh.append(s-seen <= max_quiet)
        self.total, self.square = [0.], [0.]
        for i, p in enumerate(self.price):
            self.total.append(self.total[-1]+p-self.price[0])
            change = p-self.price[i-self.STEP] if i >= self.STEP else 0.
            self.square.append(self.square[-1]+change*change)

    def covers(self, start, end):
        """Whole seconds start..end-1 are inside the series."""
        return self.start <= start < end <= self.end

    def last(self, now):
        """Price of the latest second fully finished by `now`."""
        i = math.floor(now)-1-self.start
        return self.price[i] if 0 <= i < len(self.price) and self.fresh[i] else None

    def mean(self, start, end):
        a, b = start-self.start, end-self.start
        return self.price[0]+(self.total[b]-self.total[a])/(end-start)

    def variance_rate(self, now, window):
        """Dollar variance per second over the window of finished seconds before `now`."""
        b = math.floor(now)-self.start
        a = b-window
        if a < self.STEP or b > len(self.price):
            return None
        return (self.square[b]-self.square[a])/(window*self.STEP)


def load(paths):
    series = []
    for path in paths:
        data = json.loads(Path(path).read_text())
        if data.get('spot_version') != 1:
            raise ValueError(f'Not a supported spot file: {path}')
        series += [SpotSeries(s) for s in data['segments']]
    return series
