"""Bounded sequential public-data collection with an auditable session manifest."""
import argparse
import hashlib
import json
import math
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from collector import collect, choose_market, quality, NoEligibleMarket, retry_delay
from clocks import RecordingClockGuard, ClockDiscontinuity
from fees import inspect_fees


class BatchDeadline(Exception):
    pass


class BatchComplete(Exception):
    """A resumable batch has no attempts or time budget left; nothing to do."""


CLOCK_JUMP_MODES = ('stop', 'continue')
# Stop reasons after which more attempts can still be made in the same directory.
RESUMABLE = ('interrupted', 'clock_discontinuity', 'storage_error', None)
# Settings that define the run; a resume always reuses the stored values.
SETTINGS = ('series', 'sessions', 'max_minutes', 'session_max_minutes', 'min_remaining_seconds',
            'interval', 'retry_seconds', 'on_clock_jump')


def validate(args):
    if isinstance(args.sessions, bool) or not isinstance(args.sessions, int) or args.sessions < 1:
        raise ValueError('sessions must be a positive integer')
    for key in ('max_minutes', 'session_max_minutes', 'retry_seconds', 'interval'):
        value = getattr(args, key)
        if not math.isfinite(value) or value <= 0:
            raise ValueError(key+' must be finite and positive')
    if args.interval < 1 or args.retry_seconds < 1:
        raise ValueError('interval and retry-seconds must be at least one second')
    if not math.isfinite(args.min_remaining_seconds) or args.min_remaining_seconds < 0:
        raise ValueError('min-remaining-seconds must be finite and nonnegative')
    if not args.series:
        raise ValueError('series is required')
    if getattr(args, 'on_clock_jump', 'stop') not in CLOCK_JUMP_MODES:
        raise ValueError('on-clock-jump must be stop or continue')


def lock_directory(root):
    """Hold an exclusive lock so two collectors never write one batch directory."""
    handle = (root/'batch.lock').open('a')
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX platforms
        return handle
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise ValueError(f'Batch directory is in use by another collector: {root}')
    return handle


def recording_start(root, number):
    """Batch elapsed time when an attempt's recording began, from the journal."""
    try:
        lines = (root/'events.ndjson').read_text().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue  # A torn final line from a crash.
        if event.get('type') == 'recording_started' and event.get('number') == number:
            return event.get('elapsed_s')
    return None


def close_unfinished(entry, root, state):
    """A session left open by a dead process is an interrupted attempt; never resumed into."""
    if entry.get('status') not in ('starting', 'collecting'):
        return False
    entry.update(status='interrupted',
                 error='Collector process ended before this attempt completed; not continued on resume.')
    path = root/entry['recording']
    if path.exists():
        try:
            q = quality(path)
        except (ValueError, OSError) as error:
            entry['quality_error'] = str(error)
        else:
            entry.update(final_payout_observed=False, data_sha256=q['data_sha256'],
                         snapshots=q['snapshots'], errors=q['errors'])
            # The manifest is only checkpointed at transitions; charge recorded time to the budget.
            began, recorded = recording_start(root, entry['number']), q['last_observation_elapsed_seconds']
            if began is not None and recorded is not None:
                state['elapsed_seconds'] = max(state.get('elapsed_seconds', 0), round(began+recorded, 6))
    return True


def open_batch(args, clock):
    """Create a new batch directory, or reopen an existing one for --resume."""
    if not getattr(args, 'resume', False):
        args = argparse.Namespace(**{'on_clock_jump': 'stop', **vars(args)})
        validate(args)
        root = Path(args.directory) if args.directory else Path('recordings')/f'batch-{uuid.uuid4().hex}'
        # A new directory is required: never merge runs or overwrite evidence by accident.
        root.mkdir(parents=True, exist_ok=False)
        (root/'sessions').mkdir()
        (root/'fees').mkdir()
        lock = lock_directory(root)
        state = {'batch_version': 1, 'status': 'running', 'stop_reason': None,
                 'started_at_utc': datetime.fromtimestamp(clock.time(), timezone.utc).isoformat(),
                 'settings': {k: getattr(args, k) for k in SETTINGS},
                 'sessions': [], 'selection_errors': 0, 'selection_waits': 0,
                 'clock_discontinuities': 0, 'resumes': []}
        return root, state, lock, args, 'x'
    if not args.directory:
        raise ValueError('--resume requires --directory')
    root = Path(args.directory)
    if not (root/'batch.json').is_file():
        raise ValueError(f'No batch manifest to resume: {root}')
    lock = lock_directory(root)
    try:
        state = json.loads((root/'batch.json').read_text())
        if state.get('batch_version') != 1:
            raise ValueError('Unsupported batch manifest version')
        settings = argparse.Namespace(**{'on_clock_jump': 'stop', **{k: v for k, v in state['settings'].items()
                                                                       if k in SETTINGS}})
        validate(settings)
        if state['status'] == 'stopped' and state['stop_reason'] not in RESUMABLE:
            raise BatchComplete(f"Batch already finished ({state['stop_reason']}); nothing to resume.")
        remaining = settings.max_minutes*60-state.get('elapsed_seconds', 0)
        if len(state['sessions']) >= settings.sessions or remaining <= 0:
            raise BatchComplete('Batch has no attempts or time budget left; nothing to resume.')
    except BaseException:
        lock.close()
        raise
    previous_elapsed = state.get('elapsed_seconds', 0)
    closed = [e['number'] for e in state['sessions'] if close_unfinished(e, root, state)]
    state.setdefault('clock_discontinuities', 0)
    state.setdefault('resumes', []).append({
        'resumed_at_utc': datetime.fromtimestamp(clock.time(), timezone.utc).isoformat(),
        'previous_status': state['status'], 'previous_stop_reason': state['stop_reason'],
        'previous_elapsed_seconds': previous_elapsed,
        'elapsed_seconds_after_recovery': state.get('elapsed_seconds', 0),
        'closed_unfinished_sessions': closed})
    state.update(status='running', stop_reason=None)
    settings.directory = str(root)
    return root, state, lock, settings, 'a'


def collect_batch(args, getter, clock=time, output=print):
    root, state, lock, args, journal_mode = open_batch(args, clock)
    continue_on_jump = args.on_clock_jump == 'continue'
    # Time already used by earlier runs counts against the same budget; time between runs does not.
    start = clock.monotonic()-state.get('elapsed_seconds', 0)
    guard = RecordingClockGuard(clock)
    deadline = start+args.max_minutes*60
    attempted = {s['ticker'] for s in state['sessions']}
    active = None
    reason = 'session_limit'
    verb = 'RESUME' if journal_mode == 'a' else 'directory'
    output(f'BATCH {verb}={root} attempts={len(state["sessions"])}/{args.sessions} '
           f'time_limit={args.max_minutes:g}m on_clock_jump={args.on_clock_jump}', flush=True)

    with lock, (root/'events.ndjson').open(journal_mode) as journal:
        def checkpoint(kind, **details):
            state['elapsed_seconds'] = round(clock.monotonic()-start, 6)
            state['attempted_sessions'] = len(state['sessions'])
            state['settled_sessions'] = sum(s.get('final_payout_observed', False) for s in state['sessions'])
            journal.write(json.dumps({'type': kind, 'elapsed_s': state['elapsed_seconds'],
                                      'observed_at': clock.time(), **details}, allow_nan=False)+'\n')
            journal.flush()
            temporary = root/'batch.json.tmp'
            temporary.write_text(json.dumps(state, indent=2, allow_nan=False)+'\n')
            temporary.replace(root/'batch.json')

        def bounded_get(path, **params):
            guard.check()
            # Check every discovery/fee page, not just the start of an API operation.
            if clock.monotonic() >= deadline:
                raise BatchDeadline()
            result = getter(path, **params)
            guard.check()
            return result

        def pause(seconds):
            clock.sleep(min(seconds, max(0, deadline-clock.monotonic())))
            guard.check()

        checkpoint('batch_resumed' if journal_mode == 'a' else 'batch_started')
        failures = 0
        try:
            while len(state['sessions']) < args.sessions:
                try:
                    guard.check()
                    if clock.monotonic() >= deadline:
                        reason = 'batch_time_limit'
                        break
                    try:
                        ticker = choose_market(bounded_get, args.series, clock.time(),
                                               args.min_remaining_seconds, exclude=attempted)
                    except NoEligibleMarket:
                        state['selection_waits'] += 1
                        checkpoint('waiting_for_market')
                        output(f'BATCH WAIT no new eligible market; retry in {args.retry_seconds:g}s', flush=True)
                        pause(args.retry_seconds)
                        continue
                    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
                        failures += 1
                        state['selection_errors'] += 1
                        delay = min(60, args.retry_seconds*2**min(failures-1, 4))
                        delay = retry_delay(error, delay, clock.time())
                        checkpoint('selection_error', message=str(error), retry_seconds=delay)
                        output(f'BATCH discovery error: {error}; retry in {delay:g}s', flush=True)
                        pause(delay)
                        continue
                    failures = 0
                    if clock.monotonic() >= deadline:
                        reason = 'batch_time_limit'
                        break
                    attempted.add(ticker)
                    number = len(state['sessions'])+1
                    active = {'number': number, 'ticker': ticker, 'status': 'starting',
                              'recording': f'sessions/{number:04d}.jsonl',
                              'fee_report': None, 'fee_check_error': None, 'final_payout_observed': False}
                    state['sessions'].append(active)
                    checkpoint('session_started', number=number, ticker=ticker)
                    output(f'BATCH session={number}/{args.sessions} ticker={ticker}', flush=True)
                    # Fee lookup failure is visible but does not discard potentially useful raw data.
                    try:
                        evidence = inspect_fees(bounded_get, ticker=ticker,
                            now=datetime.fromtimestamp(clock.time(), timezone.utc))
                    except (OSError, ValueError, KeyError, TypeError, ArithmeticError) as error:
                        active['fee_check_error'] = str(error)
                        checkpoint('fee_check_error', number=number, message=str(error))
                        output(f'BATCH fee check unavailable: {error}; continuing data collection.', flush=True)
                        pause(retry_delay(error, 0, clock.time()))
                    else:
                        fee_path = f'fees/{number:04d}.json'
                        with (root/fee_path).open('x') as f:
                            f.write(json.dumps(evidence, indent=2, allow_nan=False)+'\n')
                        active['fee_report'] = fee_path
                    if clock.monotonic() >= deadline:
                        raise BatchDeadline()
                    active['status'] = 'collecting'
                    checkpoint('recording_started', number=number)
                    single = argparse.Namespace(ticker=ticker, series=None, file=str(root/active['recording']),
                        interval=args.interval, minutes=5, until_settlement=True,
                        max_wait_minutes=args.session_max_minutes, min_remaining_seconds=args.min_remaining_seconds)
                    try:
                        path = collect(single, getter, clock, output, stop_at=deadline, show_summary=False)
                        q = quality(path)
                    except (ValueError, KeyError, TypeError, ArithmeticError) as error:
                        active.update(status='failed', error=str(error))
                        checkpoint('session_failed', number=number, message=str(error))
                        output(f'BATCH session failed; evidence retained: {error}', flush=True)
                        active = None
                        continue
                    finally:
                        # The recorder checks its own clock; restart the batch's comparison window.
                        guard = RecordingClockGuard(clock)
                    active.update(status=q['recording_stop_reason'],
                        final_payout_observed=q['recording_stop_reason'] == 'final_settlement',
                        data_sha256=q['data_sha256'], snapshots=q['snapshots'], errors=q['errors'],
                        quality_report=active['recording']+'.quality.json')
                    checkpoint('session_finished', number=number, outcome=active['status'])
                    output(f"BATCH session={number} outcome={active['status']} snapshots={q['snapshots']} errors={q['errors']}", flush=True)
                    outcome = active['status']
                    active = None
                    if outcome == 'clock_discontinuity':
                        state['clock_discontinuities'] += 1
                        if continue_on_jump:
                            output('BATCH clock jump ended this session; it will be excluded. Continuing.', flush=True)
                            continue
                    if outcome in ('interrupted', 'clock_discontinuity'):
                        reason = outcome
                        break
                    if outcome == 'batch_time_limit':
                        reason = 'batch_time_limit'
                        break
                except ClockDiscontinuity as error:
                    if not continue_on_jump:
                        raise
                    # Discovery, fee lookup, or a wait spanned a suspend/clock change. Drop that
                    # response, mark any not-yet-recording attempt, and look again from scratch.
                    state['clock_discontinuities'] += 1
                    guard = RecordingClockGuard(clock)
                    if active is not None:
                        active.update(status='clock_discontinuity',
                                      error='Clock jump before recording began; no recording made.')
                        active = None
                    checkpoint('clock_discontinuity', message=str(error), action='continue')
                    output(f'BATCH clock jump: {error}; continuing with fresh discovery.', flush=True)
        except ClockDiscontinuity as error:
            state['clock_discontinuities'] += 1
            reason = 'clock_discontinuity'
            checkpoint('clock_discontinuity', message=str(error), action='stop')
            output(f'BATCH stopped: {error}', flush=True)
        except BatchDeadline:
            reason = 'batch_time_limit'
        except KeyboardInterrupt:
            reason = 'interrupted'
        except OSError as error:
            # Disk failures must not masquerade as successful sessions or HTTP retries.
            state.update(status='stopped', stop_reason='storage_error')
            if active is not None:
                active.update(status='failed', error=str(error))
            try:
                checkpoint('storage_error', message=str(error))
            except OSError:
                pass  # The most recent checkpoint/journal still provides recovery evidence.
            raise
        if active is not None:
            active.update(status=reason, error='Stopped before recording completed; no success inferred.')
        state.update(status='stopped', stop_reason=reason)
        checkpoint('batch_finished', reason=reason)
    output(f"BATCH STOP reason={reason} attempts={len(state['sessions'])} final_payouts={state['settled_sessions']} manifest={root/'batch.json'}", flush=True)
    return root


def batch_inputs(directory):
    """Keep every attempted recording in evaluation, including missing/failed files."""
    root = Path(directory).resolve()
    raw = (root/'batch.json').read_bytes()
    state = json.loads(raw)
    if state.get('batch_version') != 1 or state.get('status') != 'stopped':
        raise ValueError('Batch is not stopped or has an unsupported manifest; stop collection before evaluation')
    entries = state['sessions']
    if not isinstance(entries, list) or state['attempted_sessions'] != len(entries):
        raise ValueError('Invalid batch session count')
    paths = []
    for entry in entries:
        relative = Path(entry['recording'])
        path = (root/relative).resolve()
        if relative.is_absolute() or not path.is_relative_to(root/'sessions'):
            raise ValueError('Recording path escapes batch sessions directory')
        paths.append(path)
    context = {'manifest_sha256': hashlib.sha256(raw).hexdigest(), 'stop_reason': state['stop_reason'],
               'attempted_sessions': len(entries), 'selection_errors': state['selection_errors'],
               'fee_check_failures': sum(bool(s.get('fee_check_error')) for s in entries)}
    return paths, context
