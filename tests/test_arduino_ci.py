"""skills/arduino/scripts/arduino_ci.py: an Arduino library's HIL contract in CI. The hosted side sets a board up
through ci-arduino's own functions and packs its clean record's tree; the rig side admits each packed tree, runs the
battery per board with lock waits, one retry and a deadline, writes summary.json and prunes old finished runs. Run
against the fake library (tests/fixtures/arduino_lib) in a temporary git checkout, the battery and ci-arduino stubbed:
stubs prove the plumbing only; the workflow is verified by a real CI run."""
import os
import unittest

if os.name == 'nt':
    raise unittest.SkipTest('the arduino engines are Linux only (fcntl)')

import contextlib
import hashlib
import io
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, load_arduino_engine, load_arduino_fixture, git_env, tmpdir  # noqa: E402

C = load_arduino_engine('skills/arduino/scripts/arduino_ci.py')
R = C.R
fake = load_arduino_fixture()
BOARD = 'rig_ocd'
ROSTER = 'test/hil/ci.json'
HEAD_RUN = '77'


def git(root, *a):
    return subprocess.run(['git', '-C', str(root), *a], check=True, capture_output=True, text=True,
                          env=git_env()).stdout.strip()


def setUpModule():
    guard_survivors(__name__)


class Checkout(unittest.TestCase):
    """The fake library as a clean git checkout with its roster and a clean build record of BOARD at HEAD."""

    def setUp(self):
        self.tmp = tmpdir(self)
        vars(self).update(vars(fake.clean_checkout(self.tmp, git, '/build/\n')))
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for target, name, value in ((C, 'P', self.HP), (R, 'P', self.HP), (R.H, 'P', self.HP), (R.B, 'P', self.BP)):
            stack.enter_context(mock.patch.object(target, name, value))
        self.record_path = self.record()

    def record(self, board=BOARD):
        return fake.hil_record(self.root, self.head, R.B.contract_identity(), board)

    def main(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            rc = C.main(list(argv))
        lines = out.getvalue().strip().splitlines()
        return rc, json.loads(lines[-1]) if lines and lines[-1].startswith('{') else None

    def pack(self, board=BOARD, out=None, run_id=HEAD_RUN):
        out = out or self.tmp / 'hosted'
        rc, res = self.main('pack', '--board', board, '--record', str(self.record_path), '--out', str(out),
                            '--run-id', run_id, '--attempt', '1', '--roster', str(self.root / ROSTER))
        self.assertEqual(rc, 0, res)
        return out


class Pack(Checkout):
    def test_packed_admission_needs_no_build_machine_core(self):
        missing = self.tmp / 'build-machine/core'
        self.assertFalse(missing.exists())
        platform = {'id': 'vend:arch', 'version': '1.0', 'install_dir': str(missing),
                    'git': {'commit': 'a' * 40, 'dirty': False, 'content': None}}
        rec = json.loads(self.record_path.read_text())
        self.record_path.write_text(json.dumps({**rec, 'platform': platform}))
        tree = self.pack() / BOARD
        self.assertIsNone(C.admit_tree(tree, BOARD, self.head, HEAD_RUN, ROSTER))
        packed = json.loads((tree / self.record_path.relative_to(self.root)).read_text())
        self.assertEqual(packed['platform'], platform)

    def test_packs_the_tree_hil_remote_would_stage_with_provenance(self):
        out = self.pack()
        tree = out / BOARD
        manifest = json.loads((tree / R.MANIFEST).read_text())
        self.assertEqual(manifest['head'], self.head)
        pinned = [*self.BP.CONTRACT_FILES, ROSTER, f'build/hil/{BOARD}.build.json',
                  f'build/hil/{BOARD}/echo/echo.ino.elf', *(f'agentrc/{f}' for f in self.agentrc['files']),
                  'agentrc/manifest.json']
        self.assertEqual(sorted(manifest['files']), sorted(pinned))
        for f in pinned:
            self.assertEqual(manifest['files'][f], hashlib.sha256((tree / f).read_bytes()).hexdigest(), f)
        self.assertEqual(json.loads((tree / C.PROVENANCE).read_text()),
                         {'board': BOARD, 'head': self.head, 'runId': HEAD_RUN, 'attempt': 1})
        self.assertEqual(sorted(p.name for p in out.iterdir()), [BOARD])   # no temporary dir left

    def test_refuses_a_dirty_tree_and_a_second_pack(self):
        out = self.pack()
        rc, res = self.main('pack', '--board', BOARD, '--record', str(self.record_path), '--out', str(out),
                            '--run-id', HEAD_RUN, '--attempt', '1', '--roster', str(self.root / ROSTER))
        self.assertEqual(rc, 2)
        self.assertIn('exists', res['error'])
        (self.root / 'src').mkdir(exist_ok=True)
        (self.root / 'library.properties').write_text('changed\n')
        rc, res = self.main('pack', '--board', BOARD, '--record', str(self.record_path), '--out',
                            str(self.tmp / 'other'), '--run-id', HEAD_RUN, '--attempt', '1', '--roster',
                            str(self.root / ROSTER))
        self.assertEqual(rc, 2)
        self.assertIn('not clean', res['error'])
        self.assertFalse((self.tmp / 'other' / BOARD).exists())


class Admit(Checkout):
    def setUp(self):
        super().setUp()
        self.tree = self.pack() / BOARD

    def admit(self, head=None, run_id=HEAD_RUN, board=BOARD):
        return C.admit_tree(self.tree, board, head or self.head, run_id, ROSTER)

    def assertRefused(self, fragment, **kw):
        with self.assertRaises(C.Refused) as cm:
            self.admit(**kw)
        self.assertIn(fragment, str(cm.exception))

    def test_admits_this_runs_tree(self):
        self.assertIsNone(self.admit())   # admitted: no refusal

    def test_inner_manifest_is_accepted_only_when_pinned(self):
        path = self.tree / R.MANIFEST
        manifest = json.loads(path.read_text())
        del manifest['files']['agentrc/manifest.json']
        path.write_text(json.dumps(manifest))
        self.assertRefused("unpinned ['agentrc/manifest.json']")
        (self.tree / 'agentrc/manifest.json').unlink()
        self.assertIsNone(self.admit())   # old trees have only the outer manifest

    def test_refuses_another_run_head_or_board(self):
        self.assertRefused('runId', run_id='78')
        self.assertRefused('head', head='b' * 40)
        self.assertRefused('board', board='rig_jlink')

    def test_refuses_links_stray_missing_and_changed_files(self):
        (self.tree / 'stray.py').write_text('import os\n')
        self.assertRefused('unpinned')
        (self.tree / 'stray.py').unlink()
        (self.tree / ROSTER).write_text('{}')
        self.assertRefused('changed')
        fake.roster(self.tree / ROSTER)
        elf = self.tree / f'build/hil/{BOARD}/echo/echo.ino.elf'
        elf.unlink()
        self.assertRefused('missing')
        elf.symlink_to('/etc/passwd')
        self.assertRefused('links')

    def test_refuses_manifest_paths_outside_the_tree(self):
        m = json.loads((self.tree / R.MANIFEST).read_text())
        m['files']['../escape'] = '0' * 64
        (self.tree / R.MANIFEST).write_text(json.dumps(m))
        self.assertRefused('outside the tree')

    def test_admission_refuses_through_the_staged_check(self):
        """agentrc#472: admit_tree asks arduino_hil's refuse_unsafe_paths, the check verify_staged makes."""
        m = json.loads((self.tree / R.MANIFEST).read_text())
        for rel in ('/etc/passwd', 'C:/x', '..\\escape'):
            with self.subTest(rel=rel):
                (self.tree / R.MANIFEST).write_text(json.dumps({**m, 'files': {**m['files'], rel: '0' * 64}}))
                self.assertRefused('outside the tree')
        (self.tree / R.MANIFEST).write_text(json.dumps(m))
        elf = f'build/hil/{BOARD}/echo/echo.ino.elf'
        real = self.tmp / 'real'
        shutil.move(self.tree / f'build/hil/{BOARD}', real)
        (self.tree / f'build/hil/{BOARD}').symlink_to(real, target_is_directory=True)
        self.assertRefused(f"manifest paths through links: ['{elf}']")
        (self.tree / f'build/hil/{BOARD}').unlink()
        shutil.move(real, self.tree / f'build/hil/{BOARD}')
        self.assertIsNone(self.admit())
        (self.tree / 'stray-link').symlink_to(self.tree / ROSTER)
        self.assertRefused("unpinned ['stray-link']")

    def test_admission_refuses_metadata_through_a_link(self):
        """manifest.json and provenance.json are read, not pinned: a link to a copy outside the tree is refused."""
        for name in (R.MANIFEST, C.PROVENANCE):
            with self.subTest(name=name):
                meta = self.tree / name
                outside = self.tmp / f'outside-{name}'
                shutil.move(meta, outside)
                meta.symlink_to(outside)
                self.assertRefused(f'{name} is a link')
                meta.unlink()
                shutil.move(outside, meta)
                self.assertIsNone(self.admit())

    def test_refuses_a_tree_whose_manifest_pins_no_roster(self):
        m = json.loads((self.tree / R.MANIFEST).read_text())
        del m['files'][ROSTER]
        (self.tree / R.MANIFEST).write_text(json.dumps(m))
        (self.tree / ROSTER).unlink()
        self.assertRefused('pins no')

    def test_refuses_a_roster_other_than_the_checkouts(self):
        fake.roster(self.root / ROSTER, rig_ocd={'uid': 'OTHER'})
        self.assertRefused('not this checkout')


def row(verdict, locked=False, tests=None, cleanup_pass=True):
    return {'verdict': verdict, 'locked': locked, 'recoveryBlocker': False, 'detail': f'{verdict} detail',
            'tests': tests or [{'test': 'echo', 'pass': verdict == 'pass', 'detail': 'x'}],
            'cleanup': {'pass': cleanup_pass, 'state': 'restored' if cleanup_pass else 'unknown', 'released': True},
            'firmware': {'fqbn': 'vend:arch:rig_ocd', 'platform': {'id': 'vend:arch', 'version': '1.0'}}}


class Loop(unittest.TestCase):
    """run_board()'s attempts against a scripted battery."""

    def setUp(self):
        self.out = tmpdir(self)
        self.sleeps = []
        for target, name, value in ((C.time, 'sleep', lambda s: self.sleeps.append(s)),
                                    (C, 'lock_observed', lambda b: None)):   # the scripted rows decide; no host read
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_board(self, rows, deadline=3600, lock_wait=600, stop=None, clock_left=None, each=None):
        rows = list(rows)
        calls = []

        def battery(tree, board, run_dir, roster):
            calls.append(run_dir.name)
            if each:
                each()
            r = rows.pop(0)
            return (0 if r and r['verdict'] == 'pass' else 1), r
        clock = C.Clock(deadline)
        if clock_left is not None:
            clock.left = lambda: clock_left(len(calls))
        with mock.patch.object(C, 'battery', battery):
            res = C.run_board(BOARD, Path('tree'), self.out, ROSTER, clock, lock_wait, stop or {'signal': False})
        return res, calls

    def test_pass_first_time(self):
        res, calls = self.run_board([row('pass')])
        self.assertEqual((res['verdict'], res['flaky'], calls), ('pass', False, ['run-1']))
        self.assertEqual(res['firmware']['platform']['version'], '1.0')

    def test_a_fail_is_retried_once_and_a_passing_retry_is_flaky(self):
        res, calls = self.run_board([row('fail'), row('pass')])
        self.assertEqual((res['verdict'], res['flaky'], calls), ('pass', True, ['run-1', 'run-2']))
        res, calls = self.run_board([row('fail'), row('fail')])
        self.assertEqual((res['verdict'], res['flaky'], len(calls)), ('fail', False, 2))

    def test_an_earlier_failed_cleanup_is_kept_and_logged_on_a_passing_run(self):
        failure = {'id': 'f1', 'at': 't', 'how': 'restore', 'reason': 'ci', 'pid': 3, 'detail': 'no echo'}
        first = {**row('fail'), 'previousCleanupFailure': failure, 'openCleanupFailures': 2}
        with mock.patch.object(C, 'log') as log:
            res, _ = self.run_board([first, row('pass')])
        self.assertEqual((res['verdict'], res['previousCleanupFailure'], res['openCleanupFailures']),
                         ('pass', failure, 2))
        self.assertEqual(res['attempts'][0]['previousCleanupFailure'], failure)
        self.assertNotIn('previousCleanupFailure', res['attempts'][1])
        lines = [c.args[0] for c in log.call_args_list]
        self.assertTrue(any("earlier task's cleanup failed" in m and 'id f1' in m for m in lines), lines)
        res, _ = self.run_board([row('pass')])
        self.assertFalse(any(k in res or k in res['attempts'][0] for k in C.EARLIER))

    def test_blocker_and_not_run_are_never_retried(self):
        for verdict in ('blocker', 'not-run'):
            res, calls = self.run_board([row(verdict)])
            self.assertEqual((res['verdict'], calls), (verdict, ['run-1']))

    def test_no_report_is_a_blocker(self):
        res, _ = self.run_board([None])
        self.assertEqual(res['verdict'], 'blocker')
        self.assertIn('no readable report', res['detail'])

    def test_a_locked_board_is_admitted_again_until_free(self):
        res, calls = self.run_board([row('not-run', locked=True), row('not-run', locked=True), row('pass')])
        self.assertEqual((res['verdict'], len(calls)), ('pass', 3))
        self.assertTrue(self.sleeps)

    def test_a_board_locked_past_the_lock_wait_is_not_run(self):
        t = [0.0]
        with mock.patch.object(C.time, 'monotonic', lambda: t[0]):
            res, calls = self.run_board([row('not-run', locked=True)] * 3, lock_wait=600,
                                        each=lambda: t.__setitem__(0, t[0] + 400))
        self.assertEqual((res['verdict'], len(calls)), ('not-run', 2))   # the wait starts with the first locked attempt
        self.assertIn('lock wait', res['detail'])

    def test_deadline_stops_a_start_and_denies_a_retry(self):
        res, calls = self.run_board([row('pass')], clock_left=lambda n: 0)
        self.assertEqual((res['verdict'], calls), ('not-run', []))
        self.assertIn('deadline', res['detail'])
        res, calls = self.run_board([row('fail')], clock_left=lambda n: 10 if n < 1 else 0)
        self.assertEqual((res['verdict'], res['retry'], calls), ('fail', 'retry not run: deadline', ['run-1']))

    def test_deadline_during_a_lock_wait_is_not_run(self):
        res, calls = self.run_board([row('not-run', locked=True)] * 3, clock_left=lambda n: 10 if n < 2 else 0)
        self.assertEqual((res['verdict'], len(calls)), ('not-run', 2))
        self.assertIn('deadline', res['detail'])

    def test_a_fail_stands_when_its_retry_is_locked_out(self):
        res, calls = self.run_board([row('fail'), row('not-run', locked=True)], clock_left=lambda n: 10 if n < 2 else 0)
        self.assertEqual((res['verdict'], res['tests'][0]['pass']), ('fail', False))
        self.assertIn('retry not run: deadline', res['retry'])
        t = [0.0]
        with mock.patch.object(C.time, 'monotonic', lambda: t[0]):
            res, calls = self.run_board([row('fail')] + [row('not-run', locked=True)] * 3, lock_wait=600,
                                        each=lambda: t.__setitem__(0, t[0] + 400))
        self.assertEqual(res['verdict'], 'fail')
        self.assertIn('lock wait', res['retry'])
        res, _ = self.run_board([row('fail'), row('not-run')])   # the retry refused, say the probe gone
        self.assertEqual((res['verdict'], res['retry']), ('fail', 'retry not run: not-run detail'))

    def test_the_lock_wait_is_checked_before_readmission_and_counts_an_admitted_wait(self):
        t = [100.0]
        with mock.patch.object(C.time, 'monotonic', lambda: t[0]):
            res, calls = self.run_board([row('not-run', locked=True), row('pass')], lock_wait=30,
                                        each=lambda: t.__setitem__(0, t[0] + 33))
        self.assertEqual((res['verdict'], len(calls)), ('not-run', 1))
        with mock.patch.object(C.time, 'monotonic', lambda: t[0]):
            res, calls = self.run_board([row('not-run', locked=True), row('pass')], lock_wait=600,
                                        each=lambda: t.__setitem__(0, t[0] + 10))
        self.assertEqual((res['verdict'], res['waitedS']), ('pass', 10))   # until the admitted attempt's start

    def test_the_lock_wait_ends_at_admission_and_never_denies_a_later_retry(self):
        t = [100.0]
        steps = iter([31, 700, 10])   # locked 31 s, a 700 s fail, the retry

        def each():
            t[0] += next(steps)
        with mock.patch.object(C.time, 'monotonic', lambda: t[0]):
            res, calls = self.run_board([row('not-run', locked=True), row('fail'), row('pass')], lock_wait=600,
                                        each=each)
        self.assertEqual((res['verdict'], res['flaky'], len(calls), res['waitedS']), ('pass', True, 3, 31))

    def test_a_signal_starts_no_attempt(self):
        res, calls = self.run_board([row('pass')], stop={'signal': True})
        self.assertEqual((res['verdict'], calls), ('not-run', []))

    def test_a_flock_unreadable_or_free_as_the_battery_found_it_locked_is_retried_every_lock_poll(self):
        for seen in (None, False):    # a lost race, or a holder /proc/locks does not show: never a hot loop
            with self.subTest(seen=seen), mock.patch.object(C, 'lock_observed', lambda b: seen):
                self.sleeps.clear()
                res, calls = self.run_board([row('not-run', locked=True), row('not-run', locked=True), row('pass')])
                self.assertEqual((res['verdict'], len(calls), sum(self.sleeps)), ('pass', 3, 2 * C.LOCK_POLL))


class LockObserved(unittest.TestCase):
    """agentrc#470: run_board launches no battery while a real holder (hil_lock in a temp dir) holds the board's
    flock, as /proc/locks shows it, and one as soon as the flock is gone, its record or not; every LOCK_POLL s when
    /proc/locks cannot be read. The lock wait, the deadline and a signal still bound the wait, and the battery's own
    take stays the authority."""

    # holds the board until stdin closes; a `drop` line first closes its flock leaving its record (a failed clear)
    HOLDER = ('import importlib.util, sys\n'
              'spec = importlib.util.spec_from_file_location("agentrc_hil_lock", sys.argv[1])\n'
              'm = importlib.util.module_from_spec(spec)\n'
              'spec.loader.exec_module(m)\n'
              'm.BOARD_LOCK_DIR = sys.argv[2]\n'
              'fh = m.take_board_lock(sys.argv[3], "selftest holder")\n'
              'print("ready", flush=True)\n'
              'if sys.stdin.readline().strip() == "drop":\n'
              '    fh.close()\n'
              '    print("dropped", flush=True)\n'
              '    sys.stdin.read()\n'
              'else:\n'
              '    m.release_board_lock(fh)\n')

    def setUp(self):
        self.lock = C.H.A.lock
        if not os.access(self.lock.PROC_LOCKS, os.R_OK):
            self.skipTest(f'{self.lock.PROC_LOCKS} is not readable here')
        p = mock.patch.object(self.lock, 'BOARD_LOCK_DIR', str(tmpdir(self)))
        p.start()
        self.addCleanup(p.stop)
        self.out, self.now, self.sleeps, self.holder = tmpdir(self), [1000.0], 0, None

    def hold(self):
        self.holder = subprocess.Popen([sys.executable, '-c', self.HOLDER, self.lock.__file__, self.lock.BOARD_LOCK_DIR,
                                        BOARD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.holder.wait)
        self.addCleanup(self.holder.stdout.close)
        self.addCleanup(lambda: self.holder.stdin.closed or self.holder.stdin.close())
        self.assertEqual(self.holder.stdout.readline().strip(), 'ready')

    def release(self):
        self.holder.stdin.close()
        self.holder.wait()          # no timeout: Popen.wait would poll the patched clock

    def run_board(self, lock_wait=600, deadline=3600, at_sleep=None, stop=None):
        """run_board with a battery that takes the real lock as the real one would: locked while the holder holds it.
        Each sleep advances the clock its length and runs at_sleep(n); returns (result, held at each launch)."""
        launches, self.sleeps = [], 0

        def battery(tree, board, run_dir, roster):
            try:
                fh = self.lock.take_board_lock(board, 'hil_test.py', protected=True, locks=[board])
            except self.lock.BoardLocked as e:
                launches.append(True)
                return 1, row('not-run', locked=True) | {'detail': f'board locked: {e}'}
            launches.append(False)
            self.lock.release_board_lock(fh)
            return 0, row('pass')

        def sleep(s):
            self.now[0] += s
            self.sleeps += 1
            if at_sleep:
                at_sleep(self.sleeps)
        with mock.patch.object(C, 'battery', battery), mock.patch.object(C.time, 'sleep', sleep), \
                mock.patch.object(C.time, 'monotonic', lambda: self.now[0]):
            res = C.run_board(BOARD, Path('tree'), self.out, ROSTER, C.Clock(deadline), lock_wait,
                              stop or {'signal': False})
        return res, launches

    def drop(self):
        self.holder.stdin.write('drop\n')
        self.holder.stdin.flush()
        self.assertEqual(self.holder.stdout.readline().strip(), 'dropped')
        self.assertTrue(self.lock.is_locked(BOARD))     # its record still names it, alive

    def test_no_launch_while_held_and_one_once_released(self):
        self.hold()
        res, launches = self.run_board(at_sleep=lambda n: n == 3 * C.LOCK_POLL and self.release())
        self.assertEqual((res['verdict'], launches, res['waitedS']), ('pass', [True, False], 3 * C.LOCK_POLL))

    def test_a_live_former_holder_whose_record_stays_is_retaken_once_its_flock_is_gone(self):
        """Its record left by a failed clear still names it, alive: the flock, not the record, ends the wait."""
        self.hold()
        res, launches = self.run_board(lock_wait=60, at_sleep=lambda n: n == 1 and self.drop())
        self.assertEqual((res['verdict'], launches, res['waitedS']), ('pass', [True, False], 1))

    def test_an_unreadable_proc_locks_falls_back_to_a_launch_every_lock_poll(self):
        self.hold()
        with mock.patch.object(self.lock, 'PROC_LOCKS', str(self.out / 'no-proc-locks')):
            res, launches = self.run_board(lock_wait=100)
        self.assertEqual((res['verdict'], launches, self.sleeps), ('not-run', [True] * 4, 100))
        self.release()

    def test_a_held_lock_still_ends_at_the_lock_wait_the_deadline_or_a_signal(self):
        self.hold()
        res, launches = self.run_board(lock_wait=100)
        self.assertEqual((res['verdict'], launches, self.sleeps), ('not-run', [True], 100))
        self.assertIn('lock wait', res['detail'])
        res, launches = self.run_board(deadline=50)
        self.assertEqual((res['verdict'], launches), ('not-run', [True]))
        self.assertIn('deadline', res['detail'])
        stop = {'signal': False}
        res, launches = self.run_board(stop=stop, at_sleep=lambda n: n == 5 and stop.update(signal=True))
        self.assertEqual((res['verdict'], launches), ('not-run', [True]))
        self.assertIn('aborted by a signal', res['detail'])
        self.assertTrue(self.lock.flock_observed(BOARD))   # the observation took nothing
        self.release()


class Prune(unittest.TestCase):
    def setUp(self):
        self.state = tmpdir(self)

    def run_dir(self, name, summary, age_days=40):
        d = self.state / name
        d.mkdir()
        if summary is not None:
            (d / C.SUMMARY).write_text(json.dumps(summary))
        old = time.time() - age_days * 86400
        os.utime(d, (old, old))
        return d

    def test_removes_only_old_runs_that_finished_clean(self):
        clean = {'kind': C.SUMMARY_KIND, 'termination': 'completed',
                 'boards': [{'verdict': 'pass', 'cleanup': {'released': True}}, {'verdict': 'not-run', 'cleanup': None}]}
        self.run_dir('1-1', clean)
        self.run_dir('2-1', clean, age_days=1)
        self.run_dir('3-1', {**clean, 'boards': [{'verdict': 'blocker', 'cleanup': {'pass': False, 'released': True}}]})
        self.run_dir('4-1', None)
        self.run_dir('5-1', {**clean, 'termination': 'aborted'})
        self.run_dir('notarun', clean)
        linked = self.run_dir('9-1', None)
        (linked / C.SUMMARY).symlink_to(self.run_dir('outside', clean) / C.SUMMARY)
        target = self.run_dir('6-1', clean)
        (self.state / '7-1').symlink_to(target)
        keep = self.run_dir('8-1', clean)
        removed = C.prune(self.state, 30, keep)
        self.assertEqual(removed, ['1-1', '6-1'])
        self.assertEqual(sorted(p.name for p in self.state.iterdir()),
                         ['2-1', '3-1', '4-1', '5-1', '7-1', '8-1', '9-1', 'notarun', 'outside'])

    def test_a_dir_another_run_removed_is_skipped(self):
        clean = {'kind': C.SUMMARY_KIND, 'termination': 'completed', 'boards': []}
        gone, raced = self.run_dir('1-1', clean), self.run_dir('2-1', clean)
        real_rmtree = shutil.rmtree

        def loads(text):    # another run removes 1-1 between this run's summary read and its stat
            if gone.exists():
                real_rmtree(gone)
            return clean

        def rmtree_raced(path):     # and empties 2-1 under this run's rmtree
            real_rmtree(path)
            raise FileNotFoundError(path)
        with mock.patch.object(C.json, 'loads', side_effect=loads), \
                mock.patch.object(C.shutil, 'rmtree', side_effect=rmtree_raced):
            removed = C.prune(self.state, 30, self.state / '9-1')
        self.assertEqual((removed, raced.exists(), gone.exists()), ([], False, False))

    def test_a_dir_it_cannot_remove_is_logged_and_skipped(self):
        clean = {'kind': C.SUMMARY_KIND, 'termination': 'completed', 'boards': []}
        stuck, other = self.run_dir('1-1', clean), self.run_dir('2-1', clean)
        real_rmtree = shutil.rmtree

        def rmtree(path):
            if Path(path) == stuck:
                raise PermissionError(13, 'Permission denied', str(path))
            real_rmtree(path)
        with mock.patch.object(C.shutil, 'rmtree', side_effect=rmtree), \
                mock.patch.object(C.sys, 'stderr', io.StringIO()) as err:
            removed = C.prune(self.state, 30, self.state / '9-1')
        self.assertEqual((removed, stuck.exists(), other.exists()), (['2-1'], True, False))
        self.assertIn(f'prune: {stuck}: ', err.getvalue())
        self.assertIn('Permission denied', err.getvalue())


class Run(Checkout):
    def setUp(self):
        super().setUp()
        self.hosted = self.pack()
        self.state = self.tmp / 'state'
        self.state.mkdir()

    def run_cmd(self, rows, *extra, boards=(BOARD,)):
        rows = dict(rows)

        def battery(tree, board, run_dir, roster):
            self.assertTrue((tree / C.R.MANIFEST).is_file())
            r = rows[board].pop(0)
            return 0, r
        argv = ['run', '--hosted', str(self.hosted), '--head', self.head, '--run-id', HEAD_RUN, '--attempt', '1',
                '--out', str(self.state / f'{HEAD_RUN}-1'), *extra]
        for b in boards:
            argv += ['-b', b]
        with mock.patch.object(C, 'battery', battery), mock.patch.object(C.signal, 'signal'):
            return self.main(*argv, str(self.root / ROSTER))

    def test_summary_of_a_passing_board_and_one_without_a_tree(self):
        rc, s = self.run_cmd({BOARD: [row('pass')]}, boards=(BOARD, 'rig_jlink'))
        self.assertEqual(rc, 1)
        by = {b['board']: b for b in s['boards']}
        self.assertEqual(by[BOARD]['verdict'], 'pass')
        self.assertEqual(by['rig_jlink']['verdict'], 'not-run')
        self.assertIn('no packed tree', by['rig_jlink']['detail'])
        self.assertEqual((s['kind'], s['head'], s['runId'], s['attempt'], s['termination']),
                         (C.SUMMARY_KIND, self.head, HEAD_RUN, 1, 'completed'))
        self.assertEqual(json.loads((self.state / f'{HEAD_RUN}-1' / C.SUMMARY).read_text()), s)
        self.assertTrue((self.state / f'{HEAD_RUN}-1' / BOARD / 'tree' / C.R.MANIFEST).is_file())

    def test_exit_codes(self):
        self.assertEqual(self.run_cmd({BOARD: [row('pass')]})[0], 0)

    def test_an_aborted_run_exits_2_even_when_its_boards_passed(self):
        def battery(tree, board, run_dir, roster):
            C.signal.getsignal(C.signal.SIGTERM)(C.signal.SIGTERM, None)
            return 0, row('pass')
        handlers = {}
        with mock.patch.object(C, 'battery', battery), \
                mock.patch.object(C.signal, 'signal', lambda s, h: handlers.__setitem__(s, h)), \
                mock.patch.object(C.signal, 'getsignal', lambda s: handlers[s]):
            rc, s = self.main('run', '--hosted', str(self.hosted), '--head', self.head, '--run-id', HEAD_RUN,
                              '--attempt', '1', '--out', str(self.state / f'{HEAD_RUN}-1'), '-b', BOARD,
                              str(self.root / ROSTER))
        self.assertEqual((rc, s['termination'], s['boards'][0]['verdict']), (2, 'aborted', 'blocker'))
        self.assertIn('aborted by a signal (pass', s['boards'][0]['detail'])
        self.assertEqual(s['boards'][0]['attempts'][0]['verdict'], 'pass')   # the attempt's own evidence kept

    def test_an_unreadable_tree_is_one_boards_refusal(self):
        with mock.patch.object(C, 'admit_tree', side_effect=FileNotFoundError('gone')):
            rc, s = self.run_cmd({})
        self.assertEqual((rc, s['boards'][0]['verdict']), (1, 'not-run'))
        self.assertIn('gone', s['boards'][0]['detail'])

    def test_a_blocker_exits_2(self):
        rc, s = self.run_cmd({BOARD: [row('blocker', cleanup_pass=False)]})
        self.assertEqual(rc, 2)

    def test_refuses_an_out_dir_not_named_run_attempt_and_an_unknown_board(self):
        rc, res = self.main('run', '--hosted', str(self.hosted), '--head', self.head, '--run-id', HEAD_RUN,
                            '--attempt', '1', '--out', str(self.state / 'latest'), str(self.root / ROSTER))
        self.assertEqual((rc, 'run id' in res['error']), (2, True))
        rc, res = self.run_cmd({}, boards=('nope',))
        self.assertEqual((rc, 'not in' in res['error']), (2, True))


def elf32(addr, size=16):
    """A little-endian ELF32 with one PT_LOAD of `size` bytes at `addr`."""
    return struct.pack('<4sBBB9xHHIIIIIHHHHHH', b'\x7fELF', 1, 1, 1, 2, 40, 1, addr, 52, 0, 0, 52, 32, 1, 40, 0, 0) + \
        struct.pack('<IIIIIIII', 1, 84, addr, addr, size, size, 5, 4) + bytes(size)


class FirmwareOnly(Checkout):
    """run --firmware-only: a fork's packed dir, its harness, roster and contract all its own, under this checkout."""
    FORK_HEAD = 'f' * 40
    MARK = 'import pathlib; pathlib.Path(__file__).with_name("RAN").write_text("x")\n'

    def setUp(self):
        super().setUp()
        shutil.rmtree(self.root / 'build')
        self.hosted = self.tmp / 'hosted'
        self.state = self.tmp / 'state'
        self.state.mkdir()
        self.fork(BOARD)

    def fork(self, board, images=None):
        """A fork's packed dir of `board`: every file in it is the fork's own."""
        self.src = self.hosted / board
        sketches = {}
        for example in R.B.hil_sketches(board):
            name = Path(example).name
            at = f'build/hil/{board}/{name}'
            files = images or {f'{name}.ino.elf': elf32(self.BP.BOARDS[board]['span'][0])}
            for f, data in files.items():
                self.plant(f'{at}/{f}', data)
            sketches[name] = {'fqbn': R.B.fqbn(board, example), 'vidPid': '239a:cafe', 'image': 'nonsense',
                              'loadSpans': 'nonsense', 'segments': 'nonsense',
                              'foreignHeaders': [{'counterpart': 'src/a.h', 'matches': False, 'path': '/x'}],
                              'sha256': {f'{at}/{f}': hashlib.sha256(d).hexdigest() for f, d in files.items()}}
        for f in (*self.BP.CONTRACT_FILES, 'hil/hil_test.py', 'agentrc/skills/hil/scripts/hil_lock.py', 'esptool.cfg'):
            self.plant(f, self.MARK.encode())
        self.plant(ROSTER, b'{"boards": []}')
        self.plant(R.MANIFEST, b'{"head": "x", "files": {"../escape": "0"}}')
        self.rec = {'kind': 'arduino-hil-build', 'version': R.B.SCHEMA, 'library': fake.NAME, 'board': board,
                    'experimental': False, 'source': {'head': self.FORK_HEAD}, 'contract': {'x': 'y'},
                    'agentrc': 'nonsense', 'roster': 'nonsense', 'chip': '--evil', 'span': [0, 1 << 32],
                    'platform': {'id': 'vend:arch', 'version': '1.0'}, 'sketches': sketches}
        self.write_record(board)

    def plant(self, rel, data):
        path = self.src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def write_record(self, board=BOARD):
        self.plant(f'build/hil/{board}.build.json', json.dumps(self.rec).encode())

    def make(self, board=BOARD):
        tree = Path(tempfile.mkdtemp(dir=self.tmp)) / 'tree'
        C.firmware_tree(self.src, tree, board, self.FORK_HEAD, ROSTER, self.head)
        return tree

    def assertRefused(self, fragment, board=BOARD):
        with self.assertRaises((C.Refused, C.F.Refused, R.core.RemoteError)) as cm:
            self.make(board)
        self.assertIn(fragment, str(cm.exception))

    def test_the_tree_is_this_checkouts_but_for_the_images(self):
        tree = self.make()
        manifest = json.loads((tree / R.MANIFEST).read_text())
        files = {p.relative_to(tree).as_posix() for p in tree.rglob('*') if p.is_file()}
        self.assertEqual(files, {*manifest['files'], R.MANIFEST})
        for rel in files - {R.MANIFEST}:
            data = (tree / rel).read_bytes()
            self.assertEqual(manifest['files'][rel], hashlib.sha256(data).hexdigest(), rel)
            self.assertNotIn(b'RAN', data, rel)
            if not rel.startswith(('build/', 'agentrc/')):
                self.assertEqual(data, (self.root / rel).read_bytes(), rel)
        self.assertEqual({f for f in files if f.startswith('build/')},
                         {f'build/hil/{BOARD}.build.json', *(f'build/hil/{BOARD}/{s}/{s}.ino.elf'
                                                             for s in ('echo', 'inout', 'probe'))})
        self.assertEqual(manifest['head'], self.FORK_HEAD)

    def test_the_record_keeps_only_checked_fields_of_the_forks(self):
        rec = json.loads((self.make() / f'build/hil/{BOARD}.build.json').read_text())
        identity = R.B.contract_identity()
        self.assertEqual((rec['contract'], rec['agentrc']), (identity['contract'], identity['agentrc']))
        self.assertEqual((rec['source'], rec['firmwareOnly']), ({'head': self.FORK_HEAD}, {'harness': self.head}))
        self.assertEqual(rec['span'], list(self.BP.BOARDS[BOARD]['span']))
        self.assertNotIn('chip', rec)
        echo = rec['sketches']['echo']
        self.assertEqual((echo['image'], echo['loadSpans'], 'segments' in echo), ('elf', [[0x10000000, 0x10000010]],
                                                                                  False))
        self.assertEqual(echo['foreignHeaders'], [{'counterpart': 'src/a.h', 'matches': False}])

    def test_the_unchanged_admission_takes_it(self):
        tree = self.make()
        hp = fake.hil_profile(fake.build_profile(tree, self.agentrc))
        with mock.patch.object(R.H, 'P', hp), mock.patch.object(R.B, 'P', hp.BUILD):
            manifest = R.H.verify_staged(tree / R.MANIFEST)
            rec, images = R.H.admit(tree / f'build/hil/{BOARD}.build.json', BOARD, tree / ROSTER, self.tmp / 'run',
                                    manifest=manifest)
        self.assertEqual((sorted(images), rec['source']['head']), (['echo', 'inout', 'probe'], self.FORK_HEAD))

    def test_an_esp_board_takes_its_flash_args_segments_and_this_profiles_chip(self):
        images = {'echo.ino.elf': elf32(0), 'app.bin': b'app', 'boot.bin': b'boot',
                  'flash_args': b'--flash_mode dio --flash_size 4MB\n0x0 boot.bin\n0x10000 app.bin\n'}
        self.fork('rig_esp', images)
        rec = json.loads((self.make('rig_esp') / 'build/hil/rig_esp.build.json').read_text())
        self.assertEqual(rec['chip'], 'esp32s3')
        self.assertEqual(rec['sketches']['echo']['segments'], [[0, 'boot.bin'], [0x10000, 'app.bin']])
        self.fork('rig_esp', {**images, 'flash_args': b'--port /dev/ttyUSB0\n0x0 boot.bin\n0x10000 app.bin\n'})
        self.assertRefused('option --port', 'rig_esp')
        self.fork('rig_esp', {**images, 'flash_args': images['flash_args'] + b'\n' * C.MAX_FLASH_ARGS})
        with mock.patch.object(R.B, 'image_fields', side_effect=AssertionError('parsed')):
            self.assertRefused('flash_args is over', 'rig_esp')

    def test_a_host_board_has_no_vid_pid(self):
        self.fork('rig_host')
        self.assertRefused('VID:PID', 'rig_host')
        for s in self.rec['sketches'].values():
            s['vidPid'] = None
        self.write_record('rig_host')
        self.assertTrue(self.make('rig_host').is_dir())

    def test_refuses_a_record_of_anything_else(self):
        for over, why in (({'board': 'rig_jlink'}, 'board'), ({'library': 'x'}, 'library'), ({'version': 2}, 'version'),
                          ({'experimental': True}, 'experimental'), ({'source': {'head': 'a' * 40}}, 'source head'),
                          ({'source': None}, 'no build record'), ({'sketches': []}, 'no build record'),
                          ({'sketches': {}}, 'no echo images')):
            with self.subTest(over=over):
                self.fork(BOARD)
                self.rec.update(over)
                self.write_record()
                self.assertRefused(why)
        for text in (b'[]', b'{', b'[' * 100000):
            with self.subTest(text=text[:2]):
                self.plant(f'build/hil/{BOARD}.build.json', text)
                self.assertRefused('build')

    def test_refuses_a_sketch_field_it_cannot_check(self):
        at = f'build/hil/{BOARD}/echo'
        for field, value, why in (('fqbn', 'vend:arch:other', 'built for'), ('vidPid', '239a:cafe; x', 'VID:PID'),
                                  ('vidPid', None, 'VID:PID'), ('sha256', [], 'no echo images'),
                                  ('foreignHeaders', [{'counterpart': 3, 'matches': True}], 'foreignHeaders'),
                                  ('sha256', {f'{at}/../x.elf': '0'}, 'no images of'),
                                  ('sha256', {f'build/hil/{BOARD}/inout/inout.ino.elf': '0'}, 'no images of'),
                                  ('sha256', {f'{at}/run.py': '0'}, 'no images of'),
                                  ('sha256', {f'{at}/echo.ino.elf': '0' * 64}, 'does not hash'),
                                  ('sha256', {}, 'no ELF')):
            with self.subTest(field=field, value=value):
                self.fork(BOARD)
                self.rec['sketches']['echo'][field] = value
                self.write_record()
                self.assertRefused(why)

    def test_a_cores_hil_sketch_under_a_sketch_root_is_taken_from_the_dir_its_build_wrote(self):
        """#686: build_all names that dir by the sketch's whole path, the record keys it on the basename."""
        example, elf = 'libraries/USB/examples/scan', elf32(0x4000)
        root = fake.core(self.tmp / 'core')
        profile = fake.core_profile(root, self.agentrc, HIL_SKETCHES={'device': (example,)})
        tree = self.tmp / 'taken'

        def compiled(board, sketch, build_dir, *a):
            build_dir.mkdir(parents=True)
            (build_dir / 'scan.ino.elf').write_bytes(elf)
            return {'board': board, 'example': sketch, 'buildDir': R.B.rel(build_dir)}
        with mock.patch.object(R.B, 'P', profile), mock.patch.object(C, 'P', mock.Mock(BUILD=profile)), \
                mock.patch.object(R.B, 'compile_sketch', compiled):
            (built,) = R.B.build_all(1, {'rig_m4': [example]}, root / 'build/hil', [], {})
            at = built['buildDir']
            rec = {'sketches': {'scan': {'fqbn': R.B.fqbn('rig_m4', example), 'vidPid': '239a:cafe',
                                         'sha256': {f'{at}/scan.ino.elf': hashlib.sha256(elf).hexdigest()}}}}
            name, entry = C.firmware_sketch(rec, 'rig_m4', example, root, tree, 'elf')
        self.assertEqual((at, name, entry['buildDir']), ('build/hil/rig_m4/libraries--USB--examples--scan', 'scan', at))
        self.assertEqual((tree / at / 'scan.ino.elf').read_bytes(), elf)

    def test_refuses_a_file_the_image_does_not_use(self):
        elf = elf32(self.BP.BOARDS[BOARD]['span'][0])
        for extra in ('extra.elf', 'flash_args', 'app.bin'):
            with self.subTest(extra=extra):
                self.fork(BOARD, {'echo.ino.elf': elf, extra: b'--port /etc/passwd'})
                self.assertRefused(extra)

    def test_refuses_an_image_that_is_malformed_or_outside_the_board(self):
        self.fork(BOARD, {'echo.ino.elf': b'\x7fELF'})
        self.assertRefused('unreadable image')
        elf = bytearray(elf32(self.BP.BOARDS[BOARD]['span'][0]))
        struct.pack_into('<H', elf, 44, 0xffff)   # e_phnum
        self.fork(BOARD, {'echo.ino.elf': bytes(elf)})
        self.assertRefused('65535 ELF program headers')
        self.fork(BOARD, {'echo.ino.elf': elf32(0x20000000)})
        self.assertRefused('outside the board span')

    def run_cmd(self, *extra, during=lambda: None):
        def battery(tree, board, run_dir, roster):
            self.assertEqual((tree / 'contract/check.py').read_bytes(), (self.root / 'contract/check.py').read_bytes())
            during()
            return 0, row('pass')
        with mock.patch.object(C, 'battery', battery), mock.patch.object(C.signal, 'signal'):
            return self.main('run', '--firmware-only', '--hosted', str(self.hosted), '--head', self.FORK_HEAD, '--run-id',
                             HEAD_RUN, '--attempt', '1', '--out', str(self.state / f'{HEAD_RUN}-1'), *extra,
                             str(self.root / ROSTER))

    def test_run_tests_the_tree_and_names_the_harness(self):
        rc, s = self.run_cmd('-b', BOARD, '-b', 'rig_jlink')
        by = {b['board']: b for b in s['boards']}
        self.assertEqual((rc, s['head'], s['harness']), (1, self.FORK_HEAD, self.head))
        self.assertEqual((by[BOARD]['verdict'], by['rig_jlink']['verdict']), ('pass', 'not-run'))
        self.assertIn('no packed tree', by['rig_jlink']['detail'])
        self.assertEqual([p for p in self.state.rglob('*') if p.name == 'RAN'], [])

    def assertSecondBoardRefused(self, *fragments, during=lambda: None):
        """BOARD passes, `during` its battery the checkout changes, and that is the next board's refusal alone."""
        self.fork('rig_esp', {'echo.ino.elf': elf32(0), 'app.bin': b'app', 'boot.bin': b'boot',
                              'flash_args': b'--flash_mode dio\n0x0 boot.bin\n0x10000 app.bin\n'})
        rc, s = self.run_cmd('-b', BOARD, '-b', 'rig_esp', during=during)
        self.assertEqual((rc, [b['verdict'] for b in s['boards']]), (1, ['pass', 'not-run']))
        for f in fragments:
            self.assertIn(f, s['boards'][1]['detail'])
        self.assertEqual(json.loads((self.state / f'{HEAD_RUN}-1' / C.SUMMARY).read_text()), s)

    def test_an_agentrc_drift_is_one_boards_refusal_and_keeps_the_finished_ones(self):
        drift = R.B.agentrc_source.SourceError('agentrc changed since it was loaded')
        with mock.patch.object(R.B, 'contract_identity', side_effect=[R.B.contract_identity(), drift]):
            self.assertSecondBoardRefused(str(drift))

    def test_a_board_gone_from_the_roster_is_its_refusal(self):
        def drop():
            path = self.root / ROSTER
            path.write_text(json.dumps({'boards': [b for b in json.loads(path.read_text())['boards']
                                                   if b['name'] != 'rig_esp']}))
        self.assertSecondBoardRefused('rig_esp', ROSTER, during=drop)

    def test_a_null_arduino_in_the_roster_is_its_boards_refusal(self):
        def null():
            path = self.root / ROSTER
            data = json.loads(path.read_text())
            for b in data['boards']:
                if b['name'] == 'rig_esp':
                    b['arduino'] = None
            path.write_text(json.dumps(data))
        self.assertSecondBoardRefused('rig_esp: arduino must be an object', ROSTER, during=null)

    def test_a_malformed_base_image_is_its_boards_refusal(self):
        self.BP.BOARDS['rig_esp']['base'] = ('base.hex',)
        for text in (b':zz\n', b'\xff', b'\n'):   # ValueError, UnicodeDecodeError, IndexError
            with self.subTest(text=text):
                self.assertSecondBoardRefused('rig_esp: unreadable base image',
                                              during=lambda: (self.root / 'base.hex').write_bytes(text))
            (self.root / 'base.hex').unlink()
            shutil.rmtree(self.state / f'{HEAD_RUN}-1')

    def test_a_failed_submodule_status_is_one_boards_refusal(self):
        self.assertSecondBoardRefused(
            'git submodule status --recursive', 'no submodule mapping found',
            during=lambda: git(self.root, 'update-index', '--add', '--cacheinfo', f'160000,{self.head},unmapped'))

    def test_run_refuses_a_dirty_checkout_and_a_profile_whose_check_needs_the_build(self):
        (self.root / 'library.properties').write_text('changed\n')
        self.assertEqual(self.run_cmd('-b', BOARD)[0], 2)
        git(self.root, 'checkout', '-q', '.')
        self.BP.record_check = lambda *a: ({}, '')
        rc, res = self.run_cmd('-b', BOARD)
        self.assertEqual((rc, 'record_check' in res['error']), (2, True))


class Setup(Checkout):
    def ci(self, platforms):
        d = self.tmp / 'ci'
        d.mkdir()
        (d / 'all_platforms.py').write_text(f'ALL_PLATFORMS = {platforms!r}\n')
        (d / 'build_platform.py').write_text(
            'import json, os\nfrom all_platforms import ALL_PLATFORMS\nCALLS = []\n'
            'def install_library_deps():\n    CALLS.append(["deps"])\n'
            'def install_platform(fqbn, full_platform_name=None):\n    CALLS.append([fqbn, full_platform_name])\n')
        for m in ('build_platform', 'all_platforms'):
            sys.modules.pop(m, None)
        self.addCleanup(lambda: [sys.modules.pop(m, None) for m in ('build_platform', 'all_platforms')])
        self.addCleanup(lambda: str(d) in sys.path and sys.path.remove(str(d)))
        return d

    def test_installs_the_way_ci_arduino_does_for_the_boards_ci_platform(self):
        d = self.ci({'dev_a': ['vend:arch:dev_a', '0x1', None]})
        versions = self.tmp / 'versions.json'
        with mock.patch.object(C, 'versions', lambda platform: {'platform': platform}), \
                mock.patch.object(C.shutil, 'which', return_value=None):
            rc, res = self.main('setup', '--board', BOARD, '--ci', str(d), '--versions', str(versions))
        self.assertEqual((rc, res['platform'], res['ciPlatform']), (0, 'vend:arch', 'dev_a'))
        self.assertEqual(sys.modules['build_platform'].CALLS,
                         [['deps'], ['vend:arch', ['vend:arch:dev_a', '0x1', None]]])
        self.assertEqual(json.loads(versions.read_text()), {'platform': 'vend:arch'})

    def test_keeps_ci_arduino_and_its_arduino_cli_out_of_the_checkouts_status(self):
        d = self.ci({'dev_a': ['vend:arch:dev_a', '0x1', None]})
        ci, cli = self.root / 'ci', self.root / 'bin [x]'
        shutil.copytree(d, ci)
        cli.mkdir()
        exclude = self.root / '.git' / 'info' / 'exclude'
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text('# own')
        for _ in range(2):   # a second setup adds nothing
            with mock.patch.object(C, 'versions', lambda platform: {}), \
                    mock.patch.object(C.shutil, 'which', return_value=str(cli / 'arduino-cli')):
                self.assertEqual(self.main('setup', '--board', BOARD, '--ci', str(ci))[0], 0)
        self.assertEqual(exclude.read_text(), '# own\n/ci/\n/bin \\[x]/\n')
        out = subprocess.run(['git', 'status', '--porcelain'], cwd=self.root, capture_output=True, text=True)
        self.assertEqual(out.stdout, '')

    def test_never_excludes_the_checkout_or_a_dir_outside_it(self):
        with mock.patch.object(C.P, 'ROOT', self.root):
            self.assertEqual(C.exclude_from_checkout([self.root, self.tmp / 'elsewhere']), [])

    def test_refuses_a_board_whose_core_is_not_what_ci_arduino_installs(self):
        d = self.ci({'dev_a': ['other:arch:dev_a', '0x1', None]})
        versions = self.tmp / 'versions.json'
        with mock.patch.object(C, 'versions', lambda platform: {'platform': platform}):
            rc, res = self.main('setup', '--board', BOARD, '--ci', str(d), '--versions', str(versions))
        self.assertEqual(rc, 2)
        self.assertIn('ci-arduino installs other:arch', res['error'])
        self.assertEqual(json.loads(versions.read_text()), {'platform': None})   # written whatever the outcome

    def test_refuses_a_board_without_a_ci_platform(self):
        d = self.ci({})
        rc, res = self.main('setup', '--board', 'dev_a', '--ci', str(d))
        self.assertEqual(rc, 2)
        self.assertIn('not a rig board', res['error'])


if __name__ == '__main__':
    unittest.main()
