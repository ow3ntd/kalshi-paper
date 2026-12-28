"""Unattended collection: continue past clock jumps, resume after a crash, single writer."""
import argparse
import json
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from batch import collect_batch, batch_inputs, BatchComplete
from evaluation import evaluate
from paper import Experiment
from test_batch import Exchange, options, ROOT
from test_collector import Clock
from test_fees import args as strategy_args
from test_resilience import SuspendClock

QUIET = lambda *a, **k: None


def manifest(root):
    return json.loads((Path(root)/'batch.json').read_text())


def resume(root):
    return argparse.Namespace(directory=str(root), resume=True)


class Crash(BaseException):
    """Simulates the process dying (power loss, kill -9): nothing gets finalized."""


class ContinueOnClockJumpTests(unittest.TestCase):
    def test_jump_during_recording_excludes_session_and_moves_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', SuspendClock(jump=0)
            exchange = Exchange(clock)
            def get(endpoint, **params):
                if endpoint == '/markets/M1/orderbook' and clock.now > 1 and not clock.offset:
                    clock.offset += .5  # Brief suspend mid-recording; fake markets stay valid.
                return exchange.get(endpoint, **params)
            collect_batch(options(root, on_clock_jump='continue'), get, clock, QUIET)
            state = manifest(root)
            self.assertEqual(state['stop_reason'], 'session_limit')
            self.assertEqual([s['ticker'] for s in state['sessions']], ['M1', 'M2'])
            self.assertEqual([s['status'] for s in state['sessions']], ['clock_discontinuity', 'final_settlement'])
            self.assertEqual(state['clock_discontinuities'], 1)
            self.assertEqual(state['settings']['on_clock_jump'], 'continue')
            paths, context = batch_inputs(root)
            r = evaluate(paths, strategy_args(), Experiment, batch_context=context)
            self.assertEqual(r['summary']['included_sessions'], 1)
            self.assertIn('clock_discontinuity', r['sessions'][0]['exclusion_reasons'])

    def test_jump_during_discovery_wait_retries_instead_of_stopping(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', SuspendClock(jump=0)
            exchange, waits = Exchange(clock), []
            def get(endpoint, **params):
                if endpoint == '/markets' and not waits:
                    waits.append(1)
                    clock.offset += .5
                return exchange.get(endpoint, **params)
            collect_batch(options(root, on_clock_jump='continue'), get, clock, QUIET)
            state = manifest(root)
            self.assertEqual(state['stop_reason'], 'session_limit')
            self.assertEqual(state['clock_discontinuities'], 1)
            self.assertEqual(state['settled_sessions'], 2)
            journal = [json.loads(l) for l in (root/'events.ndjson').read_text().splitlines()]
            jumps = [j for j in journal if j['type'] == 'clock_discontinuity']
            self.assertEqual([j['action'] for j in jumps], ['continue'])

    def test_jump_during_fee_check_marks_attempt_without_recording(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', SuspendClock(jump=0)
            exchange = Exchange(clock)
            def get(endpoint, **params):
                result = exchange.get(endpoint, **params)
                if endpoint == '/events/E1':
                    clock.offset += .5
                return result
            collect_batch(options(root, on_clock_jump='continue'), get, clock, QUIET)
            state = manifest(root)
            first = state['sessions'][0]
            self.assertEqual((first['ticker'], first['status']), ('M1', 'clock_discontinuity'))
            self.assertFalse((root/first['recording']).exists())
            self.assertEqual(state['sessions'][1]['ticker'], 'M2')

    def test_repeated_jumps_are_still_bounded_by_the_time_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', SuspendClock()  # Every sleep is a suspend.
            collect_batch(options(root, on_clock_jump='continue', sessions=50, max_minutes=.5),
                          Exchange(clock).get, clock, QUIET)
            state = manifest(root)
            self.assertEqual(state['stop_reason'], 'batch_time_limit')
            self.assertEqual(state['settled_sessions'], 0)
            self.assertGreater(state['clock_discontinuities'], 1)

    def test_default_still_stops_whole_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', SuspendClock()
            collect_batch(options(root), Exchange(clock).get, clock, QUIET)
            self.assertEqual(manifest(root)['stop_reason'], 'clock_discontinuity')
            with self.assertRaises(ValueError):
                collect_batch(options(Path(tmp)/'bad', on_clock_jump='ignore'), Exchange(clock).get, clock, QUIET)


class ResumeTests(unittest.TestCase):
    def crash_during_first_recording(self, root, clock, exchange):
        def get(endpoint, **params):
            if endpoint.endswith('/orderbook') and clock.now > 1:
                raise Crash()
            return exchange.get(endpoint, **params)
        with self.assertRaises(Crash):
            collect_batch(options(root), get, clock, QUIET)

    def test_crash_then_resume_closes_open_attempt_and_finishes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', Clock()
            exchange = Exchange(clock)
            self.crash_during_first_recording(root, clock, exchange)
            crashed = manifest(root)
            self.assertEqual((crashed['status'], crashed['sessions'][0]['status']), ('running', 'collecting'))
            collect_batch(resume(root), exchange.get, clock, QUIET)
            state = manifest(root)
            self.assertEqual(state['status'], 'stopped')
            self.assertEqual(state['stop_reason'], 'session_limit')
            self.assertEqual([s['ticker'] for s in state['sessions']], ['M1', 'M2'])
            first = state['sessions'][0]
            self.assertEqual(first['status'], 'interrupted')
            self.assertEqual(len(first['data_sha256']), 64)
            self.assertEqual(state['resumes'][0]['previous_status'], 'running')
            self.assertEqual(state['resumes'][0]['closed_unfinished_sessions'], [1])
            # Recorded time after the last checkpoint still counts against the budget.
            recovery = state['resumes'][0]
            self.assertGreater(recovery['elapsed_seconds_after_recovery'], crashed['elapsed_seconds'])
            self.assertGreater(recovery['elapsed_seconds_after_recovery'], 1)
            self.assertGreaterEqual(state['elapsed_seconds'], recovery['elapsed_seconds_after_recovery'])
            types = [json.loads(l)['type'] for l in (root/'events.ndjson').read_text().splitlines()]
            self.assertEqual((types[0], types.count('batch_resumed')), ('batch_started', 1))
            paths, context = batch_inputs(root)
            r = evaluate(paths, strategy_args(), Experiment, batch_context=context)
            self.assertEqual(r['summary']['submitted_sessions'], 2)
            self.assertEqual(r['summary']['excluded_sessions'], 1)

    def test_resume_after_clean_interrupt_uses_stored_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', Clock()
            exchange = Exchange(clock)
            def get(endpoint, **params):
                if endpoint.endswith('/orderbook') and clock.now > 1:
                    raise KeyboardInterrupt()
                return exchange.get(endpoint, **params)
            collect_batch(options(root, sessions=3), get, clock, QUIET)
            self.assertEqual(manifest(root)['stop_reason'], 'interrupted')
            collect_batch(resume(root), exchange.get, clock, QUIET)
            state = manifest(root)
            self.assertEqual(state['settings']['sessions'], 3)
            self.assertEqual([s['ticker'] for s in state['sessions']][:2], ['M1', 'M2'])

    def test_finished_or_missing_batches_are_not_resumed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', Clock()
            collect_batch(options(root, sessions=1), Exchange(clock).get, clock, QUIET)
            before = (root/'batch.json').read_bytes()
            with self.assertRaises(BatchComplete):
                collect_batch(resume(root), Exchange(clock).get, clock, QUIET)
            self.assertEqual((root/'batch.json').read_bytes(), before)
            with self.assertRaisesRegex(ValueError, 'No batch manifest'):
                collect_batch(resume(Path(tmp)/'nothing'), Exchange(clock).get, clock, QUIET)

    def test_second_writer_is_refused_while_first_holds_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', Clock()
            exchange = Exchange(clock)
            refused = []
            def get(endpoint, **params):
                if not refused:
                    with self.assertRaisesRegex(ValueError, 'in use'):
                        collect_batch(resume(root), exchange.get, Clock(), QUIET)
                    refused.append(True)
                return exchange.get(endpoint, **params)
            collect_batch(options(root, sessions=1), get, clock, QUIET)
            self.assertEqual(refused, [True])
            self.assertEqual(manifest(root)['stop_reason'], 'session_limit')

    def test_resume_of_old_manifest_without_new_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, clock = Path(tmp)/'batch', Clock()
            exchange = Exchange(clock)
            self.crash_during_first_recording(root, clock, exchange)
            state = manifest(root)
            for key in ('clock_discontinuities', 'resumes'):
                del state[key]
            del state['settings']['on_clock_jump']
            state['settings']['command'] = 'batch'  # Older manifests stored every CLI flag.
            (root/'batch.json').write_text(json.dumps(state))
            collect_batch(resume(root), exchange.get, clock, QUIET)
            state = manifest(root)
            self.assertEqual(state['stop_reason'], 'session_limit')
            self.assertEqual(len(state['resumes']), 1)


class SignalTests(unittest.TestCase):
    def test_sigterm_finalizes_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'batch'
            # No network: discovery fails and backs off, which is where a service spends idle time.
            code = ('import sys, paper\n'
                    'def offline(*a, **k):\n'
                    '    raise OSError("offline")\n'
                    'paper.get = offline\n'
                    'sys.argv = ["paper.py", "batch", "--series", "S", "--directory", sys.argv[1]]\n'
                    'paper.main()\n')
            process = subprocess.Popen([sys.executable, '-c', code, str(root)], cwd=ROOT,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic()+10
            while not (root/'batch.json').exists() and time.monotonic() < deadline:
                time.sleep(.05)
            time.sleep(.2)
            process.send_signal(signal.SIGTERM)
            out, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, err)
            state = manifest(root)
            self.assertEqual((state['status'], state['stop_reason']), ('stopped', 'interrupted'))


if __name__ == '__main__':
    unittest.main()
