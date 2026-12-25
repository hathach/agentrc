"""Tests for pr-babysit's detached.py, the job build.py --job and hooks.py --job share; a job's life from end to end is
in test_pr_babysit_build.py and test_pr_babysit_hooks.py."""
import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, tmpdir  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'pr-babysit' / 'scripts' / 'detached.py'
spec = importlib.util.spec_from_file_location('pr_babysit_detached', SCRIPT)
detached = importlib.util.module_from_spec(spec)
spec.loader.exec_module(detached)

# The recorded run's id: other workers run these tests beside this one, and the mark it names is looked for host-wide.
RUN = f'old{os.getpid()}'
SLEEP = [sys.executable, '-c', 'import time; time.sleep(1000)']


def setUpModule():
    guard_survivors(__name__)


class Fake(detached.Work):
    """Work whose receipts never count, which waits at `meet` before each of its first two verdicts."""
    script = SCRIPT

    def __init__(self, meet=None):
        self.meet, self.asked, self.released = meet, 0, []

    def request(self, revision):
        return {'revision': revision}

    def release(self, made):
        self.released.append(made)
        return []

    def stale(self, receipt):
        self.asked += 1
        if self.meet and self.asked <= 2:
            self.meet.wait(20)
        return 'the sources changed since'


class JobTest(unittest.TestCase):
    def setUp(self):
        self.d = tmpdir(self) / 'job'
        self.args = SimpleNamespace(abandon_seconds=900, stop_grace_seconds=1)

    def record(self, silent=False, **files):
        """A job of the request Fake makes for revision r."""
        self.d.mkdir()
        self.write('request', {'id': RUN, 'request': {'revision': 'r'}, 'work': {'of': 'old'}})
        for name, value in files.items():
            self.write(name, value)
        (self.d / 'alive').touch()
        if silent:
            os.utime(self.d / 'alive', (0, 0))

    def write(self, name, value):
        (self.d / f'{name}.json').write_text(json.dumps(value))

    def attach(self, work):
        """attach() with a start that only records its request, and how often it ran."""
        starts = []

        def start(work, d, a, limit):
            starts.append(d)
            detached.write_json(d / 'request.json', {'id': f'new{len(starts)}', 'request': {'revision': 'r'}, 'work': {}})
            (d / 'alive').touch()
            return detached.read_json(d / 'request.json')
        with mock.patch.object(detached, 'start', start):
            calls = [threading.Thread(target=lambda: got.append(detached.attach(work, self.d, self.args, 9, 'r')))
                     for _ in range(2 if work.meet else 1)]
            got = []
            for c in calls:
                c.start()
            for c in calls:
                c.join(30)
        return starts, got

    def sleeper(self, **kw):
        proc = subprocess.Popen(SLEEP, **kw)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def gone(self):
        """The record of a process that ran and was reaped."""
        proc = subprocess.Popen(SLEEP)
        who = detached.identity(proc.pid)
        proc.kill()
        proc.wait()
        return who

    def test_two_calls_finding_one_stale_job_start_one_replacement(self):
        # #688: both judged the old job stale, and the second then renamed the first's fresh replacement.
        self.record(receipt={'state': 'done'})
        starts, got = self.attach(Fake(threading.Barrier(2)))
        self.assertEqual(len(starts), 1)
        self.assertEqual([req['id'] for req in got], ['new1', 'new1'], 'the other call attached to it')
        self.assertEqual(len(list(self.d.parent.glob('job.*.old'))), 1)
        self.assertFalse((self.d / 'setaside').exists())

    def test_a_claim_on_a_job_another_call_replaced_is_given_up(self):
        self.record()
        stale = {'id': 'older', 'request': {'revision': 'r'}, 'work': {}}
        self.assertFalse(detached.set_aside(Fake(), self.d, stale))
        self.assertEqual(sorted(p.name for p in self.d.iterdir()), ['alive', 'request.json'], 'no claim stays')

    def test_a_claim_whose_call_never_finished_is_named(self):
        self.record(receipt={'state': 'done'})
        (self.d / 'setaside').touch()
        with mock.patch.object(detached, 'REQUEST_WAIT', 0), self.assertRaisesRegex(detached.Unusable, 'setaside stays: remove it'):
            detached.attach(Fake(), self.d, self.args, 9, 'r')

    @unittest.skipUnless(os.path.isdir('/proc/self'), 'only /proc shows a run over')
    def test_a_silent_runner_known_to_be_gone_is_set_aside_and_its_work_released(self):
        work = Fake()
        self.record(silent=True, runner=self.gone(), child=self.gone())
        starts, got = self.attach(work)
        self.assertEqual((len(starts), got[0]['id'], work.released), (1, 'new1', [{'of': 'old'}]))

    def test_a_beating_runner_is_never_judged(self):
        self.record()
        self.assertEqual(self.attach(Fake())[1][0]['id'], RUN)

    def test_an_expired_heartbeat_alone_authorises_nothing(self):
        self.record(silent=True)
        with self.assertRaisesRegex(detached.Unusable, 'its records cannot show'):
            detached.attach(Fake(), self.d, self.args, 9, 'r')
        self.assertEqual(list(self.d.parent.glob('job.*.old')), [])

    @unittest.skipUnless(os.path.isdir('/proc/self'), 'only /proc shows a run over')
    def test_a_live_runner_or_child_stands(self):
        for name in ('runner', 'child'):
            with self.subTest(name):
                proc = self.sleeper(start_new_session=True)
                self.d = self.d.with_name(name)
                self.record(silent=True, **{'runner': self.gone(), 'child': self.gone(), name: detached.identity(proc.pid)})
                with self.assertRaisesRegex(detached.Unusable, rf'process\(es\) \[{proc.pid}\] of its run still run'):
                    detached.attach(Fake(), self.d, self.args, 9, 'r')

    @unittest.skipUnless(os.path.isdir('/proc/self'), 'only /proc shows a process that left its session and forebears')
    def test_a_survivor_is_found_by_its_session_or_the_mark_it_inherited(self):
        leader = subprocess.Popen(['sh', '-c', 'env -i sleep 1000 & echo $!'], start_new_session=True, stdout=subprocess.PIPE)
        self.addCleanup(leader.stdout.close)
        cleared = int(leader.stdout.readline())
        self.addCleanup(os.kill, cleared, signal.SIGKILL)
        who = detached.identity(leader.pid)
        leader.wait()
        own = self.sleeper(start_new_session=True, env={**os.environ, f'{detached.MARK}{RUN}': '1'})
        self.record(silent=True, runner=self.gone(), child=who)
        self.assertEqual(detached.survivors(self.d, {'id': RUN}), sorted([cleared, own.pid]))
        self.write('child', {})
        self.assertEqual(detached.survivors(self.d, {'id': RUN}), [own.pid])
        self.assertEqual(detached.survivors(self.d, {'id': 'another'}), [])

    def test_a_pid_another_process_took_is_no_survivor(self):
        proc = self.sleeper()
        who = detached.identity(proc.pid)
        self.assertTrue(detached.lives(who))
        if who['start'] is not None:
            self.assertFalse(detached.lives({**who, 'start': who['start'] + '0'}))
        self.assertTrue(detached.lives({**who, 'start': None}), 'what the host cannot tell apart stands')

    @unittest.skipIf(os.name == 'nt', 'Windows names a process gone once it exited')
    def test_a_zombie_runs_no_more(self):
        proc = subprocess.Popen(['true'])
        self.addCleanup(proc.wait)
        end = time.monotonic() + 10
        while detached.alive(proc.pid) and os.path.isdir('/proc/self'):
            self.assertLess(time.monotonic(), end, 'an unreaped process counts as running')
            time.sleep(0.05)

    def test_without_proc_a_silent_runner_stays_an_error_however_dead_its_processes(self):
        # A grandchild of the work, its parents gone, is told by nothing there: a second build started beside it.
        self.record(silent=True, runner=self.gone(), child=self.gone())
        real = os.path.isdir
        with mock.patch.object(detached.os.path, 'isdir', lambda p: p != '/proc/self' and real(p)):
            for _ in range(2):
                with self.assertRaisesRegex(detached.Unusable, r'stopped without a receipt.* cannot show .*remove that directory by hand'):
                    detached.attach(Fake(), self.d, self.args, 9, 'r')
        self.assertEqual(list(self.d.parent.glob('job.*.old')), [])

    def test_a_survivor_windows_cannot_name_gone_keeps_its_stop_standing(self):
        receipt = {'error': 'stopped, [7] still run', 'survivors': [7]}
        self.record(receipt=receipt)
        for living, want in ((True, None), (False, receipt['error'])):
            with mock.patch.object(detached.os, 'name', 'nt'), mock.patch.object(detached.windows, 'alive', return_value=living) as alive:
                self.assertEqual(detached.over(Fake(), self.d, {}), want)
            alive.assert_called_once_with(7)


if __name__ == '__main__':
    unittest.main()
