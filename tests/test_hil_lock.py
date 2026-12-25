"""skills/hil/scripts/hil_lock.py is the board-lock primitive every project on a HIL host
shares, so its boundary is frozen: the lock dir and file names, a hold that never truncates a
loser's record, the flock as the only authority (a free flock is always taken, what a task left
there logged as a failed cleanup), the holder record's fields (foreign ones kept), an older
helper's live cleanup holder refused as one, protected holders never signalled, and fail-closed
acquisition. Every lock lives in a temp dir under a name no rig uses."""
import os
import unittest

if os.name == 'nt':
    raise unittest.SkipTest('hil_lock requires POSIX flock and fork')

import ast
import contextlib
import dis
import errno
import fcntl
import importlib.util
import inspect
import io
import itertools
import json
import math
import re
import resource
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout, suppress
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import (CUT_NAME, cut_comm_stat, failed_events, guard_survivors, kill_quietly,  # noqa: E402
                     latest_failure, pid_alive, proc_open, taken_failure)

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'hil' / 'scripts' / 'hil_lock.py'


def load():
    """By file path, as a project adapter loads it."""
    spec = importlib.util.spec_from_file_location('agentrc_hil_lock', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hil_lock = load()
_sleep = time.sleep   # tests patch hil_lock.time.sleep, which is this same function

BOARD = 'hil-lock-agentrc-selftest-board'

# Another process holding BOARD's flock with the given record bytes ('PID' is replaced by its
# own pid); it prints 'ready' and holds until stdin closes.
HOLDER = r'''
import fcntl, os, sys
fh = open(os.path.join(sys.argv[1], sys.argv[2] + '.lock'), 'ab+')
fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
fh.truncate(0)
fh.write(bytes.fromhex(sys.argv[3]).replace(b'PID', str(os.getpid()).encode()))
fh.flush()
print('ready', flush=True)
sys.stdin.read()
'''

CLEANUP = {'reason': 'selftest cleanup', 'role': 'cleanup-holder', 'board': 'x',
           'detail': 'park failed', 'survivors': []}


def patched(stack, owner, mapping):
    """Enter mock.patch.object(owner, name, value) on `stack` for each of mapping's items."""
    for name, value in mapping.items():
        stack.enter_context(mock.patch.object(owner, name, value))


@contextmanager
def quiet():
    """Swallow a command's stdout and stderr; yields their buffers."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        yield out, err


def fork_child(body, timeout=10):
    """The exit code of a forked child running body() (0 once it returns, 1 when it raises), or
    None when it had to be killed past `timeout`."""
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            body()
            code = 0
        finally:
            os._exit(code)
    deadline = time.monotonic() + timeout
    while not (done := os.waitpid(pid, os.WNOHANG))[0]:
        if time.monotonic() > deadline:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            return None
        time.sleep(0.05)
    return os.waitstatus_to_exitcode(done[1])


# Prefixed to every -c script run as root: it fails at once when the child may write bytecode,
# whatever the cache holds (root rewrites nothing when a user-owned .pyc is already current).
NO_BYTECODE = "import sys\nassert sys.flags.dont_write_bytecode, 'root child runs without -B'\n"


def assert_no_root_cache(test):
    """Python run as root under `sudo -n` from a user's checkout must not write bytecode into it
    (`-I` does not stop that; `-B` does): a root-owned __pycache__ blocks `git worktree remove`."""
    if os.geteuid() == 0:
        return
    cache = SCRIPT.parent / '__pycache__'
    owned = [f.name for f in cache.iterdir() if f.lstat().st_uid == 0] if cache.is_dir() else []
    test.assertEqual(owned, [], f'root-owned bytecode under {cache}')
    if cache.is_dir():
        test.assertNotEqual(cache.lstat().st_uid, 0, f'{cache} is root-owned')


def make_receipt(test, state: Path, uid=None):
    """A run_tracked receipt in `state`, a new dir of `uid` (default ours), whose supervisor still
    holds its lock: `pending` until done()."""
    state.mkdir(mode=0o700)
    lock, record = state / 'hil_op_t.lock', state / 'hil_op_t.json'
    fh = open(lock, 'w')
    test.addCleanup(fh.close)
    fcntl.flock(fh, fcntl.LOCK_EX)
    st = os.fstat(fh.fileno())
    if uid is not None:
        os.chown(state, uid, uid)
        os.chown(lock, uid, uid)

    def done():
        fd = os.open(record, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump({'token': 't', 'lock': [st.st_dev, st.st_ino], 'cleanup': 'done'}, f)
        if uid is not None:
            os.chown(record, uid, uid)
        fh.close()
    return {'token': 't', 'supervisor': {'pid': 4242, 'start': '1', 'lock': [st.st_dev, st.st_ino]},
            'lock': str(lock), 'record': str(record), 'log': str(state / 'hil_op_t.log'), 'survivors': None}, done


def setUpModule():
    guard_survivors(__name__)


class LockDir(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name
        self.patch(hil_lock, 'BOARD_LOCK_DIR', self.dir)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('HIL_NO_BOARD_LOCK', None)
        # a hold's holder stays this process's fork, which the patches here reach, even under an hc terminal or a
        # runner job
        self.patch(hil_lock, 'ENV_DROP', ('HIL_SELFTEST_NO_SCOPE',))

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def holder(self, record: bytes):
        p = subprocess.Popen([sys.executable, '-c', HOLDER, self.dir, BOARD, record.hex()],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.stdin.close)
        self.addCleanup(p.stdout.close)
        self.assertEqual(p.stdout.readline().strip(), 'ready')
        return p

    def record(self, **fields) -> bytes:
        return json.dumps({'pid': 'PID', 'since': '2026-10-17T00:00:00+0000', **fields}
                          ).replace('"PID"', 'PID').encode()

    def lock_bytes(self) -> bytes:
        return Path(hil_lock.lock_path(BOARD)).read_bytes()

    def lock_dir_is_a_file(self):
        path = os.path.join(self.dir, 'not-a-dir')
        open(path, 'w').close()
        self.patch(hil_lock, 'BOARD_LOCK_DIR', path)

    def acquire(self):
        fh = hil_lock.acquire_board_lock(BOARD, reason='selftest')
        if fh is not None:
            self.addCleanup(fh.close)
        return fh

    def flock_is_free(self) -> bool:
        with open(hil_lock.lock_path(BOARD), 'r+') as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True


class LoadedByPath(unittest.TestCase):
    """Adapters load the module by file path and check these values (TinyUF2's runner refuses a
    helper whose protected reasons differ)."""

    def test_the_values_adapters_check(self):
        self.assertEqual(hil_lock.PROTECTED_REASONS, {'hil_test.py', 'farm_check'})
        self.assertEqual(hil_lock.CI_REASON, 'hil_test.py')
        self.assertEqual(hil_lock.CLEANUP_ROLE, 'cleanup-holder')
        self.assertTrue(issubclass(hil_lock.LockUnavailable, RuntimeError))

    def test_imports_only_the_standard_library(self):
        tree = ast.parse(SCRIPT.read_text())
        names = {a.name.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module.split('.')[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual(names, set(sys.stdlib_module_names))

    def test_lock_dir_and_file_name_are_shared_by_every_project(self):
        self.assertEqual(hil_lock.BOARD_LOCK_DIR, '/tmp/tinyusb-hil-locks')
        self.assertEqual(hil_lock.lock_path('some-board'), '/tmp/tinyusb-hil-locks/some-board.lock')


class Record(LockDir):
    def test_a_hold_records_pid_reason_and_since(self):
        self.acquire()
        info = hil_lock.read_record(BOARD)
        self.assertEqual(set(info), {'pid', 'reason', 'since'})
        self.assertEqual((info['pid'], info['reason']), (os.getpid(), 'selftest'))
        self.assertRegex(info['since'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}$')

    def test_foreign_fields_survive_read_record_and_holder_text(self):
        self.holder(self.record(**CLEANUP))
        info = hil_lock.read_record(BOARD)
        self.assertEqual({k: info[k] for k in CLEANUP}, CLEANUP)
        self.assertIsInstance(info['pid'], int)
        text = hil_lock.holder_text(info)
        self.assertIn(hil_lock.RECOVERY_BLOCKER, text)
        self.assertIn('"detail": "park failed"', text)
        plain = {'pid': 1, 'reason': 'r', 'since': 's', 'detail': 'kept'}
        self.assertEqual(hil_lock.holder_text(plain), json.dumps(plain))
        self.assertEqual(hil_lock.holder_text(None), 'unknown holder')

    def test_clear_record_says_whether_the_record_is_gone(self):
        fh = self.acquire()
        self.assertTrue(hil_lock.clear_record(fh))
        self.assertEqual(hil_lock.record_state(BOARD)[0], 'empty')
        hil_lock.write_record(fh, 'selftest')
        with mock.patch.object(fh, 'truncate', side_effect=OSError(5, 'Input/output error')):
            self.assertFalse(hil_lock.clear_record(fh))
        self.assertEqual(hil_lock.read_record(BOARD)['reason'], 'selftest')

    def test_a_take_refuses_the_fields_it_writes_itself_before_touching_anything(self):
        for protected, fields in ((False, {'pid': 1}), (False, {'since': 'x'}), (True, {'cleanupOwed': False}),
                                  (True, {'pid': 1, 'locks': [BOARD]})):
            with self.subTest(protected=protected, fields=fields):
                with self.assertRaisesRegex(ValueError, 'reserved'):
                    hil_lock.take_board_lock(BOARD, 'selftest', protected=protected, **fields)
                self.assertEqual(os.listdir(self.dir), [])
        fh = hil_lock.take_board_lock(BOARD, 'selftest', cleanupOwed=True)    # an unprotected take marks itself
        self.addCleanup(fh.close)
        self.assertTrue(hil_lock.read_record(BOARD)['cleanupOwed'])

    def test_a_missing_or_unparsable_record_reads_as_none(self):
        self.assertIsNone(hil_lock.read_record(BOARD))
        Path(hil_lock.lock_path(BOARD)).write_bytes(b'\xff\xfe garbage')
        self.assertIsNone(hil_lock.read_record(BOARD))


class NeverTruncates(LockDir):
    def test_a_losing_acquire_or_hold_leaves_the_winners_record(self):
        self.holder(self.record(reason='winner', detail='kept'))
        before = self.lock_bytes()
        with self.assertRaises(BlockingIOError):
            hil_lock.flock_nb(BOARD)
        with self.assertRaises(RuntimeError):
            self.acquire()
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD], 'loser'), 1)
        self.assertEqual(self.lock_bytes(), before)


class FlockIsTheOnlyAuthority(LockDir):
    def test_is_locked_never_flocks(self):
        self.holder(self.record(reason='live'))
        self.patch(hil_lock.fcntl, 'flock', mock.Mock(side_effect=AssertionError('is_locked flocked')))
        self.assertTrue(hil_lock.is_locked(BOARD))

    def test_flock_observed_reads_the_flock_not_the_record_and_never_flocks(self):
        """agentrc#470: /proc/locks, matched on the lock file's dev and inode, read across uids, takes nothing."""
        if not os.access(hil_lock.PROC_LOCKS, os.R_OK):
            self.skipTest(f'{hil_lock.PROC_LOCKS} is not readable here')
        self.assertIsNone(hil_lock.flock_observed(BOARD))          # no lock file yet
        p = self.holder(self.record(reason='live'))
        with mock.patch.object(hil_lock.fcntl, 'flock', mock.Mock(side_effect=AssertionError('flocked'))):
            self.assertIs(hil_lock.flock_observed(BOARD), True)
        p.stdin.close()
        p.wait()
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps({'pid': os.getpid(), 'reason': 'record left'}))
        self.assertTrue(hil_lock.is_locked(BOARD))
        self.assertIs(hil_lock.flock_observed(BOARD), False)      # a live pid's record without its flock
        st = os.stat(hil_lock.lock_path(BOARD))
        dev = f'{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}'
        fake = Path(self.dir, 'proc-locks')
        for text, seen in ((f'1: POSIX  ADVISORY  WRITE 7 {dev}:{st.st_ino} 0 EOF\n', False),
                           (f'1: FLOCK  ADVISORY  WRITE 7 {dev}:{st.st_ino + 1} 0 EOF\n', False),
                           (f'1: FLOCK  ADVISORY  WRITE 7 {dev}:{st.st_ino} 0 EOF\n'
                            f'1: -> FLOCK  ADVISORY  WRITE 8 {dev}:{st.st_ino} 0 EOF\n', True),
                           (f'2: -> FLOCK  ADVISORY  WRITE 8 {dev}:{st.st_ino} 0 EOF\n', False),   # only waiting
                           ('', False)):
            with self.subTest(text=text):
                fake.write_text(text)
                self.patch(hil_lock, 'PROC_LOCKS', str(fake))
                self.assertIs(hil_lock.flock_observed(BOARD), seen)
        self.patch(hil_lock, 'PROC_LOCKS', str(Path(self.dir, 'missing')))
        self.assertIsNone(hil_lock.flock_observed(BOARD))

    def test_flock_observed_reads_free_only_when_two_reads_miss_it(self):
        """agentrc#589: a read of /proc/locks can miss a held flock while other locks change between its chunks."""
        Path(hil_lock.lock_path(BOARD)).write_text('{}')
        st = os.stat(hil_lock.lock_path(BOARD))
        hit = f'1: FLOCK  ADVISORY  WRITE 7 {os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino} 0 EOF\n'
        miss = '1: FLOCK  ADVISORY  WRITE 7 00:00:1 0 EOF\n'
        for reads, seen in (([hit], True), ([miss, hit], True), ([miss, miss], False),
                            ([miss, OSError(errno.EACCES, 'denied')], None), ([OSError(errno.ENOENT, 'gone')], None)):
            with self.subTest(reads=reads), mock.patch.object(hil_lock, 'open', create=True, side_effect=[
                    r if isinstance(r, OSError) else io.StringIO(r) for r in reads]) as read, \
                    mock.patch.object(hil_lock.fcntl, 'flock', mock.Mock(side_effect=AssertionError('flocked'))):
                self.assertIs(hil_lock.flock_observed(BOARD), seen)
                self.assertEqual(read.call_count, len(reads))

    def test_a_live_pid_record_without_the_flock_does_not_refuse_an_acquire(self):
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps({'pid': os.getppid(), 'reason': 'stale'}))
        self.assertIsNotNone(self.acquire())
        self.assertEqual(hil_lock.read_record(BOARD)['reason'], 'selftest')

    def test_a_dead_or_missing_pid_is_not_locked(self):
        dead = subprocess.Popen([sys.executable, '-c', ''])
        dead.wait()
        for rec in ({'pid': dead.pid}, {'pid': 0}, {'pid': 'x'}, {}):
            with self.subTest(rec=rec):
                Path(hil_lock.lock_path(BOARD)).write_text(json.dumps(rec))
                self.assertFalse(hil_lock.is_locked(BOARD))
                self.assertFalse(hil_lock.holder_alive(rec))
        self.assertTrue(hil_lock.holder_alive({'pid': os.getpid()}))
        self.assertFalse(hil_lock.holder_alive(None))


class FailsClosed(LockDir):
    def assert_unavailable(self, prefix='board lock unavailable: '):
        with self.assertRaises(hil_lock.LockUnavailable) as cm:
            self.acquire()
        self.assertTrue(str(cm.exception).startswith(prefix), cm.exception)
        self.assertIsInstance(cm.exception.__cause__, OSError)
        return cm.exception

    def test_lock_dir_is_a_regular_file(self):
        self.lock_dir_is_a_file()
        self.assert_unavailable()

    @unittest.skipIf(os.geteuid() == 0, 'root ignores the dir mode')
    def test_unwritable_lock_dir(self):
        os.chmod(self.dir, stat.S_IRUSR | stat.S_IXUSR)
        self.addCleanup(os.chmod, self.dir, stat.S_IRWXU)
        self.assert_unavailable()

    @unittest.skipIf(os.geteuid() == 0, 'root ignores the file mode')
    def test_unwritable_lock_file(self):
        Path(hil_lock.lock_path(BOARD)).write_text('')
        os.chmod(hil_lock.lock_path(BOARD), stat.S_IRUSR)
        self.assert_unavailable()

    def test_record_write_failing_refuses_and_drops_the_flock(self):
        # RLIMIT_FSIZE 0 fails the record write (EFBIG); in a child, so the limit never
        # reaches this process
        r, w = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(r)
            try:
                signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
                resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
                try:
                    hil_lock.acquire_board_lock(BOARD, reason='selftest')
                    got = 'returned'
                except BaseException as e:
                    got = f'{type(e).__name__}|{type(e.__cause__).__name__}|{e}'
                with open(hil_lock.lock_path(BOARD), 'r+') as fh:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)   # raises if still held
                os.write(w, f'{got}|{hil_lock.read_record(BOARD)}'.encode())
            finally:
                os._exit(0)
        os.close(w)
        os.waitpid(pid, 0)
        with os.fdopen(r) as f:
            kind, cause, msg, record = f.read().split('|')
        self.assertEqual((kind, cause), ('LockUnavailable', 'OSError'))
        self.assertTrue(msg.startswith('board lock unavailable: holder record: '), msg)
        self.assertEqual(record, 'None')

    def test_bypass_returns_none(self):
        self.lock_dir_is_a_file()
        os.environ['HIL_NO_BOARD_LOCK'] = '1'
        self.assertIsNone(hil_lock.acquire_board_lock(BOARD))


class Contention(LockDir):
    def test_another_process_holds_it(self):
        self.holder(self.record(reason='hil_test.py'))
        with self.assertRaisesRegex(hil_lock.BoardLocked, r'^board locked: .*hil_test\.py') as cm:
            self.acquire()
        self.assertNotIsInstance(cm.exception, hil_lock.LockUnavailable)

    def test_an_unparsable_record_is_an_unknown_holder(self):
        self.holder(b'{"pid": PID, "rea')
        with self.assertRaisesRegex(RuntimeError, '^board locked: unknown holder$'):
            self.acquire()

    def test_a_live_protected_run_is_contention(self):
        self.holder(self.record(reason='hil_test.py', protected=True))
        with self.assertRaises(hil_lock.BoardLocked) as cm:
            self.acquire()
        self.assertNotIsInstance(cm.exception, hil_lock.RecoveryBlocked)

    def test_only_a_live_older_cleanup_holder_is_a_recovery_blocker(self):
        """It never frees on its own, so the refusal says so; a journal another user left beside an
        ordinary hold is contention. Neither touches anything."""
        journal = Path(self.dir, BOARD + hil_lock.JOURNAL)
        cases = (('cleanup holder', self.record(reason='selftest', role='cleanup-holder'), None, True),
                 ('journal', self.record(reason='hil_test.py'), json.dumps({'token': 't', 'locks': [BOARD]}), False),
                 ('unreadable journal', self.record(reason='hil_test.py'), '{"tok', False))
        for what, record, journal_text, blocker in cases:
            with self.subTest(what):
                if journal_text is not None:
                    journal.write_text(journal_text)
                p = self.holder(record)
                before = (self.lock_bytes(), journal.read_bytes() if journal.exists() else None)
                with self.assertRaisesRegex(hil_lock.BoardLocked, '^board locked: ') as cm:
                    self.acquire()
                self.assertEqual(isinstance(cm.exception, hil_lock.RecoveryBlocked), blocker)
                self.assertEqual(hil_lock.RECOVERY_BLOCKER in str(cm.exception), blocker)
                self.assertEqual((self.lock_bytes(), journal.read_bytes() if journal.exists() else None), before)
                p.stdin.close()
                p.wait()
                journal.unlink(missing_ok=True)


class Admission(LockDir):
    """close_admission: while held, no new lock file is created (AdmissionClosed, contention a
    board task waits out), an existing board locks as ever, and creates resume once it closes."""

    def test_a_new_name_is_refused_while_admission_is_closed_and_an_existing_one_is_not(self):
        hil_lock.ensure_lock_files([BOARD])
        self.assertEqual(hil_lock.lock_names(), [BOARD])
        self.assertTrue(self.flock_is_free())
        adm = hil_lock.close_admission()
        with self.assertRaisesRegex(hil_lock.AdmissionClosed, '^board locked: newboard has no lock file yet') as cm:
            hil_lock.acquire_board_lock('newboard', reason='selftest')
        self.assertIsInstance(cm.exception, hil_lock.BoardLocked)
        with self.assertRaises(hil_lock.AdmissionClosed):
            hil_lock.ensure_lock_files(['newboard'])
        self.assertIsNotNone(self.acquire())               # an existing lock file needs no admission
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(hil_lock.cmd_release(['newboard']), 1)
        self.assertIn('no new lock name is admitted', err.getvalue())
        self.assertEqual(hil_lock.lock_names(), [BOARD])
        adm.close()
        hil_lock.acquire_board_lock('newboard', reason='selftest').close()
        self.assertEqual(hil_lock.lock_names(), [BOARD, 'newboard'])

    def test_a_board_task_waits_out_a_closed_admission(self):
        adm = hil_lock.close_admission()
        threading.Timer(0.3, adm.close).start()
        with hil_lock.board_task(BOARD, 'selftest run', busy=lambda: [], wait=5) as task:
            self.assertTrue(task.taken)

    def test_a_second_closer_or_a_creator_mid_create_is_waited_for_then_refused(self):
        adm = hil_lock.close_admission()
        t0 = time.monotonic()
        with self.assertRaisesRegex(hil_lock.LockUnavailable, r'\.admission\.mutex still shared after 0\.2 s'):
            hil_lock.close_admission(wait=0.2)
        self.assertGreaterEqual(time.monotonic() - t0, 0.2)
        adm.close()
        with open(os.path.join(self.dir, hil_lock.ADMISSION), 'r+') as creator:
            fcntl.flock(creator, fcntl.LOCK_SH | fcntl.LOCK_NB)      # a creator between its create and its close
            threading.Timer(0.2, creator.close).start()
            hil_lock.close_admission(wait=5).close()

    def test_an_interrupt_once_admission_is_held_drops_it(self):
        """A caller that keeps the KeyboardInterrupt, and so the frame, never keeps ADMISSION closed."""
        real = hil_lock._flock_wait

        def held_then_interrupted(fd, wait):
            real(fd, wait)
            raise KeyboardInterrupt
        with mock.patch.object(hil_lock, '_flock_wait', held_then_interrupted):
            try:
                hil_lock.close_admission()
            except KeyboardInterrupt as e:
                kept = e
        self.assertIsNotNone(kept.__traceback__)
        hil_lock.close_admission(wait=0).close()


class CleanupHolder(LockDir):
    def setUp(self):
        super().setUp()
        self.holder(self.record(**CLEANUP))

    def test_acquire_names_a_recovery_blocker(self):
        with self.assertRaisesRegex(RuntimeError, '^board locked: ') as cm:
            self.acquire()
        self.assertIn(hil_lock.RECOVERY_BLOCKER, str(cm.exception))

    def test_hold_names_a_recovery_blocker(self):
        with quiet() as (_, err):
            rc = hil_lock.cmd_hold([BOARD], 'selftest hold')
        self.assertEqual(rc, 1)
        self.assertIn(hil_lock.RECOVERY_BLOCKER, err.getvalue())

    def test_status_names_a_recovery_blocker(self):
        with quiet() as (out, _):
            hil_lock.cmd_status()
        self.assertIn(hil_lock.RECOVERY_BLOCKER, out.getvalue())


class Release(LockDir):
    def setUp(self):
        super().setUp()
        self.patch(hil_lock.time, 'sleep', lambda s: None)

    def test_never_signals_a_protected_or_cleanup_holder(self):
        table = [(CLEANUP, hil_lock.RECOVERY_BLOCKER)]
        table += [({'reason': r}, 'wait for it to finish') for r in sorted(hil_lock.PROTECTED_REASONS)]
        real_kill = os.kill
        for fields, says in table:
            with self.subTest(reason=fields['reason']):
                proc = self.holder(self.record(**fields))
                before = self.lock_bytes()
                kill = mock.Mock(wraps=real_kill)
                with quiet() as (_, err), mock.patch.object(hil_lock.os, 'kill', kill):
                    rc = hil_lock.cmd_release([BOARD])
                self.assertEqual(rc, 1)
                self.assertIn(says, err.getvalue())
                self.assertEqual([c for c in kill.call_args_list if c.args[1] != 0], [])
                self.assertEqual(self.lock_bytes(), before)
                proc.stdin.close()
                proc.wait()

    def test_stale_record_with_a_dead_pid_is_cleared_never_unlinked(self):
        dead = subprocess.Popen([sys.executable, '-c', ''])
        dead.wait()
        with open(hil_lock.lock_path(BOARD), 'w') as f:
            json.dump({'pid': dead.pid, 'reason': 'gone'}, f)
        ino = os.stat(hil_lock.lock_path(BOARD)).st_ino
        with quiet():
            rc = hil_lock.cmd_release([BOARD])
        self.assertEqual(rc, 0)
        self.assertEqual(os.stat(hil_lock.lock_path(BOARD)).st_ino, ino, 'release must never unlink')
        self.assertIsNone(hil_lock.read_record(BOARD))


class DetachedHolder(LockDir):
    """cmd_hold's holder outlives the call in its own session and bows out on SIGTERM,
    clearing its records first."""

    def test_hold_survives_the_call_and_sigterm_clears_its_records(self):
        boards = [BOARD, BOARD + '-2']
        with quiet() as (out, _):
            self.assertEqual(hil_lock.cmd_hold(boards, 'selftest hold'), 0)
        info = hil_lock.read_record(BOARD)
        pid = info['pid']
        self.addCleanup(kill_quietly, pid)
        self.assertIn('held: ', out.getvalue())
        self.assertNotEqual(pid, os.getpid())
        self.assertNotEqual(os.getsid(pid), os.getsid(0))
        for b in boards:
            rec = hil_lock.read_record(b)
            self.assertEqual((rec['pid'], rec['reason']), (pid, 'selftest hold'))
            self.assertTrue(hil_lock.is_locked(b))

        # cmd_release's settle wait, made to wait for the holder's records to clear
        self.patch(hil_lock.time, 'sleep', lambda s: self.wait_cleared(boards))
        with quiet():
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        for b in boards:
            self.assertIsNone(hil_lock.read_record(b))
        # the records clear before the holder exits; the kernel drops the flock at its exit
        deadline = time.monotonic() + 10
        while not self.flock_is_free() and time.monotonic() < deadline:
            _sleep(0.02)
        self.assertTrue(self.flock_is_free())

    def test_release_of_one_board_waits_for_all_of_the_holders_records(self):
        boards = [BOARD, BOARD + '-2']
        real_clear, calls = hil_lock.clear_record, []

        def slow_second_clear(fh):        # runs in the forked holder
            calls.append(fh)
            if len(calls) == 2:
                _sleep(0.5)
            real_clear(fh)

        self.patch(hil_lock, 'clear_record', slow_second_clear)
        with quiet():
            self.assertEqual(hil_lock.cmd_hold(boards, 'selftest hold'), 0)
        self.addCleanup(kill_quietly, hil_lock.read_record(BOARD)['pid'])
        with quiet():
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        for b in boards:
            self.assertIsNone(hil_lock.read_record(b))

    def test_release_waits_for_the_holder_to_drop_its_flock_after_clearing_its_record(self):
        real_clear = hil_lock.clear_record

        def clear_then_linger(fh):        # runs in the forked holder
            real_clear(fh)
            _sleep(0.5)

        self.patch(hil_lock, 'clear_record', clear_then_linger)
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD], 'selftest hold'), 0)
        self.addCleanup(kill_quietly, hil_lock.read_record(BOARD)['pid'])
        with quiet():
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        self.assertTrue(self.flock_is_free())

    def test_a_board_recorded_after_the_release_scanned_is_cleared_before_the_named_one(self):
        other = BOARD + '-2'
        real_clear = hil_lock.clear_record

        def slow_other_clear(fh):         # runs in the forked holder
            if os.readlink(f'/proc/self/fd/{fh.fileno()}').endswith(f'{other}.lock'):
                _sleep(0.5)
            real_clear(fh)

        self.patch(hil_lock, 'clear_record', slow_other_clear)
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD, other], 'selftest hold'), 0)
        self.addCleanup(kill_quietly, hil_lock.read_record(BOARD)['pid'])
        self.patch(hil_lock, '_boards_of', lambda pid, start: [])     # as if scanned before `other` was recorded
        with quiet():
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        self.assertIsNone(hil_lock.read_record(other))

    def test_a_board_only_the_scan_added_is_cleared_once_another_holder_takes_it(self):
        other = BOARD + '-2'
        self.patch(hil_lock, 'RELEASE_WAIT', 0.2)
        real = hil_lock.signal.pidfd_send_signal
        # a replacement on a board the caller named is still reported, as before the scan existed
        for named, rc in (([BOARD], 0), ([BOARD, other], 1)):
            with self.subTest(named=named), ExitStack() as stack:
                with quiet():
                    self.assertEqual(hil_lock.cmd_hold([BOARD, other], 'selftest hold'), 0)
                stack.callback(kill_quietly, hil_lock.read_record(BOARD)['pid'])

                def signal_then_replace(fd, sig):
                    real(fd, sig)
                    stack.callback(hil_lock.release_board_lock, self.take_when_free(other))

                with quiet() as (_, err), mock.patch.object(hil_lock.signal, 'pidfd_send_signal', signal_then_replace):
                    self.assertEqual(hil_lock.cmd_release(named), rc, err.getvalue())
                self.assertEqual(hil_lock.read_record(other)['reason'], 'replacement')
                self.assertEqual('not released' in err.getvalue(), bool(rc))

    def test_a_sigterm_while_a_board_is_taken_still_clears_its_record(self):
        other = BOARD + '-2'
        real = hil_lock.take_board_lock

        def take_then_sigterm(b, *a, **k):    # runs in the forked holder
            fh = real(b, *a, **k)
            if b == other:
                os.kill(os.getpid(), signal.SIGTERM)    # between the record write and its handle append
            return fh

        self.patch(hil_lock, 'take_board_lock', take_then_sigterm)
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD, other], 'selftest hold'), 1)
        self.wait_cleared([BOARD, other])
        self.assertIsNone(hil_lock.read_record(BOARD))
        self.assertIsNone(hil_lock.read_record(other))

    def test_a_record_its_dead_holder_left_fails_the_release(self):
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD], 'selftest hold'), 0)
        pid = hil_lock.read_record(BOARD)['pid']
        self.addCleanup(kill_quietly, pid)
        real = hil_lock.signal.pidfd_send_signal
        self.patch(hil_lock.signal, 'pidfd_send_signal', lambda fd, sig: real(fd, signal.SIGKILL))
        self.patch(hil_lock, 'RELEASE_WAIT', 0.2)
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_release([BOARD]), 1)
        self.assertIn(f'not released (a live holder or a leftover record): {BOARD}', err.getvalue())

    def test_a_record_left_on_a_board_the_scan_missed_fails_the_release(self):
        other = BOARD + '-2'
        real_clear = hil_lock.clear_record

        def failing_other_clear(fh):      # runs in the forked holder
            if not os.readlink(f'/proc/self/fd/{fh.fileno()}').endswith(f'{other}.lock'):
                real_clear(fh)

        self.patch(hil_lock, 'clear_record', failing_other_clear)
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD, other], 'selftest hold'), 0)
        self.addCleanup(kill_quietly, hil_lock.read_record(BOARD)['pid'])
        real_scan, scans = hil_lock._boards_of, []

        def first_scan_before_other(pid, start):
            scans.append(pid)
            return real_scan(pid, start) if len(scans) > 1 else []

        self.patch(hil_lock, '_boards_of', first_scan_before_other)
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_release([BOARD]), 1)
        self.assertIn(f'leftover record): {other}', err.getvalue())

    def take_when_free(self, b):
        deadline = time.monotonic() + 10
        while True:
            try:
                return hil_lock.take_board_lock(b, 'replacement')
            except hil_lock.BoardLocked:
                if time.monotonic() >= deadline:
                    raise
                _sleep(0.02)

    def test_a_repeated_name_holds_once(self):
        with quiet() as (out, _):
            self.assertEqual(hil_lock.cmd_hold([BOARD, BOARD], 'selftest hold'), 0)
        self.addCleanup(kill_quietly, hil_lock.read_record(BOARD)['pid'])
        self.assertEqual(out.getvalue().strip(), f'held: {BOARD}')
        self.assertTrue(hil_lock.is_locked(BOARD))

    def test_a_lost_race_leaves_no_owned_record_and_the_rivals_intact(self):
        rival = self.holder(self.record(reason='rival'))
        other = BOARD + '-2'
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_hold([other, BOARD], 'selftest hold'), 1)
        self.assertIn(f'{BOARD} locked: ', err.getvalue())
        self.assertIn('"rival"', err.getvalue())
        self.wait_cleared([other])
        self.assertIsNone(hil_lock.read_record(other))     # our own record, cleared by the losing holder
        self.assertEqual(hil_lock.read_record(BOARD)['pid'], rival.pid)

    def test_a_record_write_that_fails_in_the_holder_leaves_no_owned_record(self):
        other = BOARD + '-2'
        real, calls = hil_lock._write_record, []

        def write_record(fh, *a):
            calls.append(fh)
            if len(calls) == 2:                 # the first record is written, the second fails
                raise OSError('disk full')
            real(fh, *a)
        self.patch(hil_lock, '_write_record', write_record)     # inherited by the forked holder
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_hold([BOARD, other], 'selftest hold'), 1)
        self.assertIn('holder failed to acquire locks', err.getvalue())
        self.wait_cleared([BOARD, other])
        self.assertIsNone(hil_lock.read_record(BOARD))
        self.assertIsNone(hil_lock.read_record(other))
        deadline = time.monotonic() + 10
        while not self.flock_is_free() and time.monotonic() < deadline:
            _sleep(0.02)
        self.assertTrue(self.flock_is_free())
        with open(hil_lock.lock_path(other), 'r+') as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)       # free too

    def lose_readiness(self, waits_in):
        """cmd_hold whose parent stops waiting (its select times out, the read end closes)
        before the holder, held back in `waits_in` until then, reports readiness. Returns a
        wait for the holder's exit, True once it is gone."""
        closed, holder = Path(self.dir, 'parent-closed'), Path(self.dir, 'holder-pid')
        real = getattr(hil_lock, waits_in)

        def then_wait(*a, **k):                 # runs in the forked holder
            # Renamed into place: gone() may read it the moment it exists.
            tmp = holder.with_name('holder-pid.tmp')
            tmp.write_text(str(os.getpid()))
            os.replace(tmp, holder)
            got = real(*a, **k)
            deadline = time.monotonic() + 10
            while not closed.exists() and time.monotonic() < deadline:
                _sleep(0.01)
            return got

        def timed_out(rlist, *_):
            null = os.open(os.devnull, os.O_RDONLY)
            os.dup2(null, rlist[0])              # closes the pipe's only read end
            os.close(null)
            closed.touch()
            return [], [], []
        self.patch(hil_lock, waits_in, then_wait)
        self.patch(hil_lock.select, 'select', timed_out)

        def gone():
            deadline = time.monotonic() + 10
            text = ''
            while not text and time.monotonic() < deadline:     # rewritten, so briefly empty, per board
                text = holder.read_text() if holder.exists() else ''
                _sleep(0.01)
            pid = int(text)
            self.addCleanup(kill_quietly, pid, signal.SIGKILL)     # a takeover holder ignores SIGTERM
            while time.monotonic() < deadline:
                if not pid_alive(pid):
                    return True
                _sleep(0.02)
            return False
        return gone

    def test_a_holder_whose_readiness_is_lost_leaves_no_owned_record(self):
        other = BOARD + '-2'
        gone = self.lose_readiness('take_board_lock')
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_hold([BOARD, other], 'selftest hold'), 1)
        self.assertIn('holder failed to acquire locks', err.getvalue())
        self.assertTrue(gone())
        self.assertIsNone(hil_lock.read_record(BOARD))
        self.assertIsNone(hil_lock.read_record(other))
        self.assertTrue(self.flock_is_free())

    def test_a_readiness_that_lands_as_the_wait_times_out_is_not_kept(self):
        """The holder's readiness is in the pipe when the parent's select gives up: the parent
        reports a failure, so the hold may not stay."""
        real = hil_lock.select.select

        def ready_then_timed_out(rlist, *_):
            real(rlist, [], [], 10)
            return [], [], []
        self.patch(hil_lock.select, 'select', ready_then_timed_out)
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_hold([BOARD], 'selftest hold'), 1)
        if rec := hil_lock.read_record(BOARD):
            self.addCleanup(kill_quietly, rec['pid'], signal.SIGKILL)
        self.assertIn('holder failed to acquire locks', err.getvalue())
        deadline = time.monotonic() + 10
        while not self.flock_is_free() and time.monotonic() < deadline:
            _sleep(0.02)
        self.assertTrue(self.flock_is_free())
        self.assertIsNone(hil_lock.read_record(BOARD))

    def wait_cleared(self, boards):
        deadline = time.monotonic() + 10
        while any(hil_lock.read_record(b) for b in boards) and time.monotonic() < deadline:
            _sleep(0.02)

    def scoped(self):
        """An hc terminal's environment: the holder must start without its HC_SCOPE. Returns a marker variable's
        `name=value`, which only processes started from this test carry in their starting environment."""
        self.patch(hil_lock, 'ENV_DROP', ('HC_SCOPE', 'RUNNER_TRACKING_ID'))
        marker = f'HIL_SELFTEST_MARK={secrets.token_hex(8)}'
        os.environ.update([marker.split('='), ('HC_SCOPE', 'selftest-scope')])
        return marker

    @staticmethod
    def started_env(pid) -> list:
        return Path(f'/proc/{pid}/environ').read_bytes().decode().split('\0')

    def marked(self, marker) -> list:
        """The live processes whose starting environment carries `marker`."""
        pids = []
        for d in Path('/proc').iterdir():
            with suppress(OSError, ValueError):
                if marker in self.started_env(int(d.name)) and pid_alive(int(d.name)):
                    pids.append(int(d.name))
        return pids

    def test_a_holder_started_from_an_hc_terminal_starts_without_its_scope(self):
        """#365: hc ends every process that started with a terminal's HC_SCOPE when it cleans up after that terminal;
        os.environ cannot drop it from a fork, so the holder is exec'd without it, the rest of the environment kept."""
        marker = self.scoped()
        with quiet() as (out, _):
            self.assertEqual(hil_lock.cmd_hold([BOARD, BOARD + '-2'], 'selftest hold'), 0)
        pid = hil_lock.read_record(BOARD)['pid']
        self.addCleanup(kill_quietly, pid)
        self.assertIn('held: ', out.getvalue())
        env = self.started_env(pid)
        self.assertFalse([e for e in env if e.startswith('HC_SCOPE=')], env)
        self.assertIn(marker, env)
        self.assertEqual(Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')[1:3], [b'-I', b'-c'])
        self.assertNotEqual(os.getsid(pid), os.getsid(0))
        self.assertEqual(sorted(os.readlink(f'/proc/{pid}/fd/{fd}') for fd in (0, 1, 2)), [os.devnull] * 3)
        self.assertEqual(hil_lock.read_record(BOARD + '-2')['pid'], pid)
        self.patch(hil_lock.time, 'sleep', lambda s: self.wait_cleared([BOARD, BOARD + '-2']))
        with quiet():
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        self.assertIsNone(hil_lock.read_record(BOARD + '-2'))
        deadline = time.monotonic() + 10
        while not self.flock_is_free() and time.monotonic() < deadline:
            _sleep(0.02)
        self.assertTrue(self.flock_is_free())
        self.assertEqual(self.marked(marker), [])

    def test_an_execd_holder_that_cannot_hold_leaves_no_daemon(self):
        rival = self.holder(self.record(reason='rival'))       # started before the marker
        marker = self.scoped()
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_hold([BOARD + '-2', BOARD], 'selftest hold'), 1)
        self.assertIn(f'{BOARD} locked: ', err.getvalue())
        self.wait_cleared([BOARD + '-2'])
        self.assertIsNone(hil_lock.read_record(BOARD + '-2'))
        self.assertEqual(hil_lock.read_record(BOARD)['pid'], rival.pid)
        deadline = time.monotonic() + 10
        while self.marked(marker) and time.monotonic() < deadline:
            _sleep(0.02)
        self.assertEqual(self.marked(marker), [])
        self.patch(hil_lock.sys, 'executable', str(Path(self.dir, 'no-python')))      # inherited by the fork
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_hold([BOARD + '-2'], 'selftest hold'), 1)
        self.assertIn('ERROR: holder not started: ', err.getvalue())
        self.assertIsNone(hil_lock.read_record(BOARD + '-2'))


class EnvDrop(unittest.TestCase):
    def test_whether_a_process_starts_scoped_reads_its_environment_and_a_runner_jobs_too(self):
        # actions/runner's JobExtension ends every process started with its job's RUNNER_TRACKING_ID
        self.assertIn('RUNNER_TRACKING_ID', hil_lock.ENV_DROP)
        with mock.patch.dict(os.environ, {'RUNNER_TRACKING_ID': 'github_selftest'}):
            self.assertTrue(hil_lock._starts_scoped())
        with mock.patch.object(hil_lock, 'ENV_DROP', ('HIL_SELFTEST_SCOPE',)):
            self.assertFalse(hil_lock._starts_scoped())
            with mock.patch.dict(os.environ, {'HIL_SELFTEST_SCOPE': 'x'}):
                self.assertTrue(hil_lock._starts_scoped())


class SafeFiles(LockDir):
    """The shared dir is writable by others: nothing in it is opened through a link, a FIFO or
    a second name, and nothing is repaired; the target of a planted link stays untouched."""

    def plant(self, kind):
        target = Path(self.dir, 'victim')
        target.write_text('precious\n')
        path = hil_lock.lock_path(BOARD)
        if kind == 'symlink':
            os.symlink(target, path)
        elif kind == 'hardlink':
            os.link(target, path)
        elif kind == 'fifo':
            os.mkfifo(path)
        else:
            os.mkdir(path)
        return target

    def test_take_hold_and_release_refuse_an_unsafe_lock_file(self):
        for kind in ('symlink', 'hardlink', 'fifo', 'dir'):
            with self.subTest(kind=kind):
                target = self.plant(kind)
                with self.assertRaisesRegex(hil_lock.LockUnavailable, 'board lock unavailable'):
                    self.acquire()
                with quiet() as (_, err):
                    self.assertEqual(hil_lock.cmd_hold([BOARD], 'selftest hold'), 1)
                    self.assertEqual(hil_lock.cmd_release([BOARD, BOARD + '-2']), 1)
                self.assertEqual(target.read_text(), 'precious\n')
                self.assertEqual(hil_lock.record_state(BOARD)[0], 'unreadable')
                path = hil_lock.lock_path(BOARD)
                os.rmdir(path) if kind == 'dir' else os.unlink(path)
                target.unlink()

    def test_a_symlinked_lock_dir_or_an_invalid_name_is_refused(self):
        real = Path(self.dir, 'real')
        real.mkdir()
        link = Path(self.dir, 'link')
        link.symlink_to(real)
        self.patch(hil_lock, 'BOARD_LOCK_DIR', str(link))
        with self.assertRaises(hil_lock.LockUnavailable):
            self.acquire()
        self.assertEqual(os.listdir(real), [])
        self.patch(hil_lock, 'BOARD_LOCK_DIR', str(real))
        for bad in ('../escape', 'a/b', '', '.hidden'):
            with self.subTest(name=bad), self.assertRaisesRegex(hil_lock.LockUnavailable, 'invalid board lock name'):
                hil_lock.take_board_lock(bad, 'selftest')

    @unittest.skipIf(os.geteuid() == 0, 'a dir root owns passes as root-owned')
    def test_a_dir_another_user_owns_needs_the_sticky_bit(self):
        self.patch(hil_lock.os, 'geteuid', lambda: os.getuid() + 1)    # the dir is now "someone else's"
        os.chmod(self.dir, 0o777)
        with self.assertRaisesRegex(hil_lock.LockUnavailable, 'not sticky'):
            self.acquire()
        os.chmod(self.dir, 0o1777)
        self.assertIsNotNone(self.acquire())

    def test_modes_ignore_the_umask_and_leave_widening_to_the_host(self):
        sub = os.path.join(self.dir, 'locks')
        self.patch(hil_lock, 'BOARD_LOCK_DIR', sub)
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        self.acquire()
        self.assertEqual(stat.S_IMODE(os.stat(sub).st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(os.stat(hil_lock.lock_path(BOARD)).st_mode), 0o666)
        hil_lock.cleanup_restored(BOARD, 'x')
        for suffix in (hil_lock.CLEANUP_LOG, hil_lock.CLEANUP_LOG + '.mutex'):   # every runner's uid appends
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(sub, BOARD + suffix)).st_mode), 0o666)

    def test_a_create_refused_by_the_dir_names_the_host_step(self):
        os.chmod(self.dir, 0o555)
        self.addCleanup(os.chmod, self.dir, 0o755)
        if os.access(self.dir, os.W_OK):
            self.skipTest('running as root: the dir is writable anyway')
        with self.assertRaisesRegex(hil_lock.LockUnavailable, 'install -d -m 1777'):
            self.acquire()


class Records(LockDir):
    def test_absent_empty_unreadable_and_non_object_records_are_told_apart(self):
        self.assertEqual(hil_lock.record_state(BOARD), ('absent', None))
        path = Path(hil_lock.lock_path(BOARD))
        for data, state in (('', 'empty'), ('{bad', 'unreadable'), ('["x"]', 'unreadable'),
                            ('7', 'unreadable'), ('{"pid": 1}', 'record')):
            path.write_text(data)
            self.assertEqual(hil_lock.record_state(BOARD)[0], state, data)

    def test_release_reports_a_non_object_record_and_goes_on(self):
        later = BOARD + '-2'
        Path(hil_lock.lock_path(later)).write_text(json.dumps({'pid': 999999999, 'reason': 'gone'}))
        self.holder(b'["x"]')
        with quiet() as (_, err):
            rc = hil_lock.cmd_release([BOARD, later])
        self.assertEqual(rc, 1)
        self.assertIn('record is unreadable', err.getvalue())
        self.assertIsNone(hil_lock.read_record(later), 'the board after the bad record was not processed')


class SignalsOnlyProvenHolds(LockDir):
    """release SIGTERMs only this CLI's own hold holder, proven by its start time and by an
    open file description of its that holds the flock; everything else is named, never signalled."""

    def setUp(self):
        super().setUp()
        self.signals = []
        real = signal.pidfd_send_signal
        self.patch(hil_lock.signal, 'pidfd_send_signal', lambda fd, sig: (self.signals.append(sig), real(fd, sig)))

    def bystander(self):
        """A live process that has the lock file open without holding its flock."""
        p = subprocess.Popen([sys.executable, '-c', 'import sys; f = open(sys.argv[1]); print("ready", flush=True); sys.stdin.read()',
                              hil_lock.lock_path(BOARD)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait)
        self.addCleanup(p.stdin.close)
        self.addCleanup(p.stdout.close)
        self.assertEqual(p.stdout.readline().strip(), 'ready')
        return p

    def test_a_record_naming_a_bystander_is_never_signalled(self):
        Path(hil_lock.lock_path(BOARD)).touch()
        by = self.bystander()
        rec = {'pid': by.pid, 'reason': 'selftest', 'holder': hil_lock.HOLD_KIND, 'start': hil_lock.proc_start(by.pid)}
        self.holder(json.dumps(rec).encode())
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_release([BOARD]), 1)
        self.assertIn('does not hold the flock', err.getvalue())
        self.assertEqual(self.signals, [])
        self.assertIsNone(by.poll())

    def test_a_reused_pid_or_a_foreign_taker_is_never_signalled(self):
        for fields, says in (({'holder': hil_lock.HOLD_KIND, 'start': '1'}, 'not the process that wrote'),
                             ({}, 'not a hil_lock.py hold')):
            with self.subTest(says=says):
                p = self.holder(self.record(reason='selftest', **fields))
                with quiet() as (_, err):
                    self.assertEqual(hil_lock.cmd_release([BOARD]), 1)
                self.assertIn(says, err.getvalue())
                self.assertEqual(self.signals, [])
                p.stdin.close()
                p.wait()

    def test_a_malformed_mark_never_cancels_legacy_protection(self):
        p = self.holder(self.record(reason='hil_test.py', protected='no', holder=hil_lock.HOLD_KIND))
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_release([BOARD]), 1)
        self.assertIn('wait for it to finish', err.getvalue())
        self.assertIsNone(p.poll())

    def test_a_proven_hold_is_signalled_through_a_pidfd_and_waited_for(self):
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD], 'selftest hold'), 0)
        pid = hil_lock.read_record(BOARD)['pid']
        self.addCleanup(kill_quietly, pid)
        with quiet() as (out, _):
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        self.assertEqual(self.signals, [signal.SIGTERM])
        self.assertIsNone(hil_lock.read_record(BOARD))


class LeftCleanup(LockDir):
    """agentrc#464: a lock ends with its task. What a task that ended without its cleanup left on a
    free flock is logged as a failed cleanup and the board is taken; an ordinary release clears it
    the same way. Only the flock refuses."""

    def dead_record(self, **fields):
        dead = subprocess.Popen([sys.executable, '-c', ''])
        dead.wait()
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps({'pid': dead.pid, 'reason': 'selftest', **fields}))
        return dead.pid

    def test_a_dead_cleanup_owing_record_is_logged_and_the_board_taken(self):
        for fields in ({'protected': True}, {'role': 'cleanup-holder', 'token': 't'}, {'cleanupOwed': True},
                       {'cleanupOwed': True, 'detail': 'restore failed'}):
            with self.subTest(fields=fields):
                pid = self.dead_record(**fields)
                with quiet() as (out, _):
                    hil_lock.cmd_status()
                self.assertIn('stale', out.getvalue())
                self.assertIn('the next task takes the board', out.getvalue())
                fh = self.acquire()
                f = taken_failure(fh)
                self.assertEqual((f['event'], f['how'], f['pid'], f['task']['reason']),
                                 ('failed', 'found-left', pid, 'selftest'))
                self.assertEqual(f['detail'], fields.get('detail', 'the task ended without its cleanup'))
                self.assertEqual(hil_lock.read_record(BOARD)['reason'], 'selftest')    # ours now
                hil_lock.release_board_lock(fh)
                self.assertEqual(latest_failure(hil_lock, BOARD)['id'], f['id'], 'a release is neutral')

    def test_hold_and_release_take_it_too(self):
        self.dead_record(protected=True)
        with quiet():
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        self.assertIsNone(hil_lock.read_record(BOARD))
        self.assertEqual(latest_failure(hil_lock, BOARD)['how'], 'found-left')
        self.dead_record(role='cleanup-holder')
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD], 'selftest hold'), 0)
        rec = hil_lock.read_record(BOARD)
        self.addCleanup(kill_quietly, rec['pid'])
        self.assertEqual(rec['reason'], 'selftest hold')
        self.assertEqual(len(failed_events(hil_lock, BOARD)), 2)

    def test_an_unmarked_legacy_runner_record_or_an_interrupted_acquisition_is_not_a_failure(self):
        """tinyusb's runner admits after a killed run; a tinyuf2 record left by a helper older
        than the mark looks the same and is taken too (documented in the hil skill)."""
        self.dead_record(reason='hil_test.py')
        self.assertIsNone(taken_failure(self.acquire()))
        self.assertEqual(hil_lock.cleanup_events(BOARD), [])

    def test_an_older_helpers_journal_is_logged_unlinked_and_never_refuses(self):
        journal = Path(self.dir, BOARD + hil_lock.JOURNAL)
        journal.write_text(json.dumps({'token': 't', 'pid': 999999999, 'locks': [BOARD]}))
        self.dead_record(role='cleanup-holder', token='t')
        fh = self.acquire()
        self.assertEqual(taken_failure(fh)['journal']['token'], 't')
        self.assertFalse(journal.exists())
        hil_lock.release_board_lock(fh)
        # another user's journal in a sticky dir cannot be unlinked: it stays, and never refuses
        journal.write_text('{"tok')
        self.patch(hil_lock.os, 'unlink', mock.Mock(side_effect=PermissionError(1, 'Operation not permitted')))
        fh = self.acquire()
        self.assertEqual(taken_failure(fh)['journal'], {'unreadable': '{"tok'})
        hil_lock.release_board_lock(fh)
        with quiet() as (out, _):
            hil_lock.cmd_status()
        self.assertIn('takeover journal of an older helper', out.getvalue())
        # logged once: a later task's own failure stays the latest
        fh = self.acquire()
        hil_lock.end_failed({BOARD: fh}, 'selftest', detail='missing USB stick', receipts=[{'token': 'r'}])
        f = taken_failure(self.acquire())
        self.assertEqual((f['detail'], f['receipts']), ('missing USB stick', [{'token': 'r'}]))
        self.assertEqual(len([e for e in hil_lock.cleanup_events(BOARD) if 'journalDigest' in e]), 2)

    def test_a_journal_that_cannot_be_read_is_logged_and_kept(self):
        journal = Path(self.dir, BOARD + hil_lock.JOURNAL)
        journal.write_text(json.dumps({'token': 't'}))
        real = hil_lock._read_file

        def unreadable(board, suffix):
            if suffix == hil_lock.JOURNAL:
                raise PermissionError(13, 'Permission denied')
            return real(board, suffix)
        self.patch(hil_lock, '_read_file', unreadable)
        self.assertIn('Permission denied', taken_failure(self.acquire())['journal']['unreadable'])
        self.assertTrue(journal.exists())

    def test_a_journal_stays_until_its_evidence_is_logged(self):
        journal = Path(self.dir, BOARD + hil_lock.JOURNAL)
        journal.write_text(json.dumps({'token': 't'}))
        self.patch(hil_lock, '_log_append', mock.Mock(side_effect=OSError(28, 'No space left on device')))
        self.assertRegex(taken_failure(self.acquire())['noteError'], 'No space left')
        self.assertTrue(journal.exists())

    def test_a_leftover_not_logged_stays_when_our_record_write_fails(self):
        pid = self.dead_record(cleanupOwed=True, detail='restore failed')
        old = self.lock_bytes()

        def cut_short(fh, *a):
            os.pwrite(fh.fileno(), hil_lock.ACQUIRING, 0)
            raise OSError(28, 'No space left on device')
        with mock.patch.object(hil_lock, '_log_append', mock.Mock(side_effect=OSError(28, 'No space left on device'))), \
                mock.patch.object(hil_lock, '_write_record', cut_short), \
                self.assertRaises(hil_lock.LockUnavailable) as cm:
            self.acquire()
        self.assertIn('leftover kept for the next taker, cleanup log not written', str(cm.exception))
        self.assertEqual(self.lock_bytes(), old)
        f = taken_failure(self.acquire())
        self.assertEqual((f['pid'], f['detail']), (pid, 'restore failed'))
        self.assertNotIn('noteError', f)

    def test_a_restore_cut_short_never_reads_as_our_new_record(self):
        """Log append, our record's last write and then the restore's write k all fail, each write
        cut after its first byte (agentrc#477): the old record or an unreadable one, never ours."""
        real = hil_lock._pwrite_all
        for k in (1, 2, 3):                # the restore's sentinel, body and first byte
            with self.subTest(restore_write=k):
                pid = self.dead_record(cleanupOwed=True, detail='restore failed')
                old = self.lock_bytes()
                calls = []

                def faulty(fd, data, offset):
                    calls.append(data)
                    if len(calls) == 3:    # _write_record's final first byte
                        raise OSError(28, 'No space left on device')
                    if len(calls) == 3 + k:
                        os.pwrite(fd, data[:1], offset)
                        raise OSError(28, 'No space left on device')
                    real(fd, data, offset)
                with mock.patch.object(hil_lock, '_log_append', mock.Mock(side_effect=OSError(28, 'full'))), \
                        mock.patch.object(hil_lock, '_pwrite_all', faulty), \
                        self.assertRaises(hil_lock.LockUnavailable) as cm:
                    self.acquire()
                self.assertIn('leftover record not restored', str(cm.exception))
                state, rec = hil_lock.record_state(BOARD)
                self.assertTrue(state == 'unreadable' or self.lock_bytes() == old, (state, rec))
                f = taken_failure(self.acquire())
                self.assertEqual(f['how'], 'found-left')
                self.assertTrue(f['pid'] == pid or 'unreadable' in f['task'], f)
                os.unlink(hil_lock.lock_path(BOARD))

    def interrupted_take(self, **patches):
        """A take interrupted by KeyboardInterrupt under `patches`, its exception kept as an
        interactive caller keeps it; returns that exception."""
        with ExitStack() as stack:
            patched(stack, hil_lock, patches)
            try:
                hil_lock.take_board_lock(BOARD, 'selftest')
            except KeyboardInterrupt as e:
                return e                # with its traceback: assertRaises would clear its frames
        self.fail('not interrupted')

    def test_an_interrupt_between_flock_and_return_drops_the_flock(self):
        """A caller that keeps the exception, and so the frame, never keeps the flock (agentrc#477);
        the record is left as found, cleared once its leftover is logged, or put back."""
        real_pwrite = hil_lock._pwrite_all

        def interrupt(*a, **k):
            raise KeyboardInterrupt

        def at_body(fd, data, offset):    # our record's second write, once
            if offset == 1 and not interrupted:
                interrupted.append(1)
                raise KeyboardInterrupt
            real_pwrite(fd, data, offset)
        full = mock.Mock(side_effect=OSError(28, 'full'))
        for name, patches, left in (
                ('checking the host fence', {'_refuse_fenced': interrupt}, 'old'),
                ('logging the leftover', {'_log_append': interrupt}, 'old'),
                ('writing our record, leftover logged', {'_pwrite_all': at_body}, 'empty'),
                ('writing our record, leftover not logged', {'_pwrite_all': at_body, '_log_append': full}, 'old'),
                ('reading the open failures', {'open_cleanup_failures': interrupt}, 'empty')):
            with self.subTest(name):
                interrupted = []
                pid = self.dead_record(cleanupOwed=True, detail='restore failed')
                old = self.lock_bytes()
                kept = self.interrupted_take(**patches)
                self.assertIsNotNone(kept.__traceback__)
                self.assertTrue(self.flock_is_free())
                self.assertEqual(self.lock_bytes(), old if left == 'old' else b'')
                if left == 'old':
                    self.assertEqual(taken_failure(self.acquire())['pid'], pid)
                os.unlink(hil_lock.lock_path(BOARD))

    def test_a_sigint_in_the_log_mutex_wait_drops_the_flock(self):
        """A real SIGINT while the take waits for the cleanup log's mutex, in a process that keeps
        the KeyboardInterrupt: the flock is free while it still runs, the leftover still there."""
        pid = self.dead_record(cleanupOwed=True, detail='restore failed')
        old = self.lock_bytes()
        hil_lock._log_append(BOARD, {'event': 'probe'})      # creates the mutex file
        mutex = open(os.path.join(self.dir, BOARD + hil_lock.CLEANUP_LOG + '.mutex'), 'r+')
        self.addCleanup(mutex.close)
        fcntl.flock(mutex, fcntl.LOCK_EX)
        child = subprocess.Popen([sys.executable, '-c', r'''
import importlib.util, sys
spec = importlib.util.spec_from_file_location('agentrc_hil_lock', sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.BOARD_LOCK_DIR = sys.argv[2]
m.LOG_WAIT = 30
real_wait = m._flock_wait


def in_mutex_wait(fd, wait):      # the take's first blocking flock: its cleanup log's mutex, held here
    print('waiting', flush=True)
    return real_wait(fd, wait)
m._flock_wait = in_mutex_wait
try:
    m.take_board_lock(sys.argv[3], 'selftest')
except KeyboardInterrupt as e:
    kept = e
    print('interrupted', flush=True)
sys.stdin.read()
''', str(SCRIPT), self.dir, BOARD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)
        self.addCleanup(child.stdout.close)
        self.assertEqual(child.stdout.readline().strip(), 'waiting')
        self.assertFalse(self.flock_is_free())       # it holds the board's flock while it waits for the mutex
        child.send_signal(signal.SIGINT)
        self.assertEqual(child.stdout.readline().strip(), 'interrupted')
        self.assertIsNone(child.poll())
        self.assertTrue(self.flock_is_free())
        self.assertEqual(self.lock_bytes(), old)
        mutex.close()
        self.assertEqual(taken_failure(self.acquire())['pid'], pid)

    def test_a_dead_cleanup_holders_record_under_a_live_taker_is_contention(self):
        """A taker logging a dead holder's record holds the flock with that record still in place."""
        dead = subprocess.Popen([sys.executable, '-c', ''])
        dead.wait()
        self.holder(json.dumps({'pid': dead.pid, 'start': '1', 'reason': 'selftest', 'role': 'cleanup-holder'}).encode())
        with self.assertRaises(hil_lock.BoardLocked) as cm:
            self.acquire()
        self.assertNotIsInstance(cm.exception, hil_lock.RecoveryBlocked)

    def test_a_rewrite_of_a_cleanup_owing_record_cut_short_anywhere_is_still_logged(self):
        """A record rewritten by a consumer dies mid-rewrite: cut at every byte (RLIMIT_FSIZE) and
        before every write call, the next taker still logs it."""
        locks = [BOARD, 'x' * 40]
        fh = hil_lock.take_board_lock(BOARD, 'selftest', protected=True, tool='t', locks=locks)
        old = self.lock_bytes()
        fh.close()

        def rewrite(cut=None, kill_before=None):
            Path(hil_lock.lock_path(BOARD)).write_bytes(old)
            pid = os.fork()
            if pid == 0:
                try:
                    fh = hil_lock.flock_nb(BOARD)
                    calls = []

                    def counted(real):
                        def call(*a):
                            calls.append(1)
                            if len(calls) == kill_before:
                                os._exit(9)
                            return real(*a)
                        return call
                    for name in ('write', 'pwrite', 'ftruncate'):
                        setattr(os, name, counted(getattr(os, name)))
                    if cut is not None:
                        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
                        resource.setrlimit(resource.RLIMIT_FSIZE, (cut, cut))
                    hil_lock.write_record(fh, 'selftest', tool='t', locks=locks, cleanupOwed=True, detail='d')
                    os._exit(0)
                finally:
                    os._exit(1)
            status = os.waitpid(pid, 0)[1] >> 8
            with hil_lock.flock_nb(BOARD) as fh:
                return status, hil_lock._leftover(BOARD, fh)

        self.assertEqual([cut for cut in range(len(old) + 40) if not rewrite(cut=cut)[1]], [])
        kill_before = 1
        while True:
            status, left = rewrite(kill_before=kill_before)
            self.assertTrue(left, f'killed before write call {kill_before}')
            if status == 0:
                break
            kill_before += 1

    def test_a_protected_take_writes_the_new_mark_and_a_release_leaves_a_free_board(self):
        fh = hil_lock.take_board_lock(BOARD, 'selftest', protected=True)
        rec = hil_lock.read_record(BOARD)
        self.assertEqual((rec.get('cleanupOwed'), 'protected' in rec, rec['locks']), (True, False, [BOARD]))
        self.assertTrue(hil_lock.is_protected(rec))
        hil_lock.release_board_lock(fh)
        self.assertIsNone(taken_failure(self.acquire()))

    def test_an_older_helper_takes_a_board_a_killed_task_left(self):
        """A task of this helper killed outright leaves its cleanupOwed record: an older pin's helper
        reads it as plain stale and takes the board; its own leftovers are taken here."""
        old = load_pre154()
        self.patch(old, 'BOARD_LOCK_DIR', self.dir)
        hil_lock.take_board_lock(BOARD, 'selftest', protected=True).close()      # killed: no release
        old.release_board_lock(old.take_board_lock(BOARD, 'older'))
        old.take_board_lock(BOARD, 'older', protected=True).close()
        with self.assertRaises(old.RecoveryBlocked):
            old.take_board_lock(BOARD, 'older')
        self.assertEqual(taken_failure(self.acquire())['task']['reason'], 'older')


# The hil_lock.py of helpers older than ACQUIRING, byte-identical: skills/hil/scripts/hil_lock.py at
# 9e41f6fc89375df73d453c45e4c5a97103830fcd.
PRE_154 = Path(__file__).resolve().parent / 'data' / 'hil_lock_pre154.py'


def load_pre154():
    """The hil_lock.py installed consumers on older agentrc pins run."""
    mod = types.ModuleType('agentrc_hil_lock_pre154')
    exec(compile(PRE_154.read_bytes(), str(PRE_154), 'exec'), mod.__dict__)
    return mod


class AcquisitionSentinel(LockDir):
    """agentrc#154: take_board_lock's first record is written behind ACQUIRING, so a taker killed
    before acquisition returned leaves a free board; every other rewrite keeps REWRITING, which
    this helper logs as a failed cleanup (it may have owed one) and the pre-#154 one refuses.
    Each transition is killed before every write, truncate, fsync, rename, unlink and record
    clear it makes (with whole and with one-byte writes), and the board is then read by both:
    this helper reads `owed` (its next taker logs a failed cleanup) or `free`, the old one
    `blocked` or `free`. The old one refuses a record whose byte 0 is ACQUIRING or REWRITING, or
    that carries its own marks; this helper's `cleanupOwed` mark reads free to it (agentrc#464)."""

    DEAD = {'pid': 999999999, 'reason': 'selftest dead holder', 'since': '2026-10-21T00:00:00+0700',
            'detail': 'longer than the record that replaces it, so a cut leaves a splice of both'}
    PROTECTED = {'pid': 999999999, 'reason': 'selftest run', 'protected': True, 'locks': [BOARD]}

    @classmethod
    def setUpClass(cls):
        cls.old = load_pre154()

    def setUp(self):
        super().setUp()
        self.patch(self.old, 'BOARD_LOCK_DIR', self.dir)

    def prepare(self, record):
        """The lock file holds `record` (bytes, or a dict as JSON), same inode every time; every
        other file (cleanup logs, temp files) is gone."""
        for fn in os.listdir(self.dir):
            if fn != f'{BOARD}.lock':
                os.unlink(os.path.join(self.dir, fn))
        data = record if isinstance(record, bytes) else json.dumps(record).encode()
        with open(hil_lock.lock_path(BOARD), 'ab') as f:   # created once, never replaced
            f.truncate(0)
            f.write(data)
        return os.stat(hil_lock.lock_path(BOARD)).st_ino

    @staticmethod
    def run_child(action, writer, kill_at=None, pwrite=None):
        """Exit status of a child running action(arm): 9 when it died right before its kill_at-th
        counted call after arm(), 0 when it finished, 3 when it raised, else -signal."""
        pid = os.fork()
        if pid == 0:
            try:
                signal.alarm(20)                  # a write loop that never ends fails, not hangs
                armed, calls = [], []

                def counted(real):
                    def call(*a, **k):
                        if armed:
                            calls.append(1)
                            if len(calls) == kill_at:
                                os._exit(9)
                        return real(*a, **k)
                    return call
                if pwrite is not None:
                    os.pwrite = pwrite(os.pwrite)
                for name in ('pwrite', 'write', 'ftruncate', 'fsync', 'rename', 'unlink'):
                    setattr(os, name, counted(getattr(os, name)))
                writer.clear_record = counted(writer.clear_record)
                try:
                    action(writer, lambda: armed.append(1))
                except Exception:
                    os._exit(3)
                os._exit(0)
            finally:
                os._exit(1)
        status = os.waitpid(pid, 0)[1]
        return os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)

    def reads(self, mod) -> str:
        fh = mod.flock_nb(BOARD)
        try:
            if mod is hil_lock:
                return 'owed' if hil_lock._leftover(BOARD, fh) else 'free'
            return 'blocked' if mod._blocker(BOARD, fh) else 'free'
        finally:
            fh.close()

    def old_reading(self) -> str:
        """What the pre-#154 helper must read from the lock file's bytes."""
        data = self.lock_bytes()
        try:
            rec = json.loads(data) if data.strip() else {}
        except ValueError:
            return 'blocked'
        return 'blocked' if isinstance(rec, dict) and (rec.get('protected') is True or
                                                       rec.get('role') == 'cleanup-holder') else 'free'

    # --- transitions: action(writer module, arm) -------------------------------------------
    @staticmethod
    def ordinary(m, arm):
        arm()
        m.take_board_lock(BOARD, 'selftest', tool='t')

    @staticmethod
    def protected(m, arm):
        arm()
        m.take_board_lock(BOARD, 'selftest', protected=True, tool='t', locks=[BOARD])

    @staticmethod
    def to_cleanup(m, arm):               # hil_reserve: drops `protected`, adds `role`
        fh = m.flock_nb(BOARD)
        arm()
        m.write_record(fh, 'selftest', tool='t', locks=[BOARD], role='cleanup-holder', detail='d')

    @staticmethod
    def release(protected):
        def action(m, arm):
            fh = m.take_board_lock(BOARD, 'selftest', protected=protected)
            arm()
            m.release_board_lock(fh)
        return action

    @staticmethod
    def one_byte(real):
        return lambda fd, data, offset: real(fd, data[:1], offset)

    # (name, action, starting record, reading at every interruption, reading once it finished)
    ROWS = (
        ('ordinary acquisition over a stale record', 'ordinary', DEAD, 'free', 'free'),
        ('ordinary acquisition over an empty record', 'ordinary', b'', 'free', 'free'),
        ('protected acquisition over a stale record', 'protected', DEAD, 'free', 'owed'),
        ('protected acquisition over an empty record', 'protected', b'', 'free', 'owed'),
        ('protected -> cleanup-holder', 'to_cleanup', PROTECTED, 'owed', 'owed'),
        ('ordinary release', 'release-ordinary', b'', 'free', 'free'),
        ('protected release', 'release-protected', b'', 'owed', 'free'),
    )
    ACQUISITIONS = ('ordinary', 'protected')

    def action(self, key):
        if key.startswith('release-'):
            return self.release(key == 'release-protected')
        return getattr(self, key)

    def matrix(self, writer, rows=ROWS):
        """[(row, writes, boundary, exit status, byte 0, this helper's reading, the old one's)];
        boundary k is a kill right before the k-th counted call, the last one the run that
        finished. Asserts the inode never changes and every interrupted run died where cut."""
        out = []
        for name, key, start, _, _ in rows:
            for writes, pwrite in (('whole', None), ('1-byte', self.one_byte)):
                k = 0
                while True:
                    k += 1
                    ino = self.prepare(start)
                    status = self.run_child(self.action(key), writer, kill_at=k, pwrite=pwrite)
                    self.assertIn(status, (0, 9), f'{name}, {writes} writes, boundary {k}')
                    self.assertEqual(os.stat(hil_lock.lock_path(BOARD)).st_ino, ino, f'{name}: inode replaced')
                    old = self.reads(self.old)
                    self.assertEqual(old, 'blocked' if self.lock_bytes()[:1] in (b'~', b'#')
                                     else self.old_reading(), f'{name}, {writes} writes, boundary {k}')
                    out.append((name, writes, k, status, self.lock_bytes()[:1], self.reads(hil_lock), old))
                    if status == 0:
                        break
        return out

    @staticmethod
    def table(m) -> str:
        return '\n'.join(f'{r[0]:45} {r[1]:6} k={r[2]:<3} exit={r[3]} byte0={r[4]!r:5} new={r[5]:7} old={r[6]}'
                          for r in m)

    def test_only_an_interrupted_acquisition_reads_free(self):
        m = self.matrix(hil_lock)
        expected = {name: (cut, done) for name, _, _, cut, done in self.ROWS}
        acquisitions = {name for name, key, *_ in self.ROWS if key in self.ACQUISITIONS}
        for name, writes, k, status, byte0, new, old in m:
            where = f'{name}, {writes} writes, boundary {k}\n{self.table(m)}'
            self.assertEqual(new, expected[name][0 if status == 9 else 1], where)
            # ACQUIRING only after an acquisition's first write and before it returned
            self.assertEqual(byte0 == b'~', name in acquisitions and status == 9 and k > 1, where)
            if byte0 == b'~':
                self.assertEqual(old, 'blocked', where)
            elif old == 'blocked':
                self.assertEqual(new, 'owed', where)   # whatever the old one refuses is logged here

    def test_a_pre154_writer_reads_the_same_to_both_helpers(self):
        rows = [r for r in self.ROWS if r[1] in self.ACQUISITIONS + ('to_cleanup',)]
        m = self.matrix(self.old, rows)
        for name, writes, k, status, byte0, new, old in m:
            where = f'{name}, {writes} writes, boundary {k}\n{self.table(m)}'
            self.assertEqual(new == 'owed', old == 'blocked', where)
            self.assertNotEqual(byte0, b'~', where)
            if status == 9 and k > 1:      # behind REWRITING: refused by the old one, logged here
                self.assertEqual(new, 'owed', where)

    def test_a_public_rewrite_never_writes_the_acquisition_sentinel(self):
        def rewrite(m, arm):
            fh = m.flock_nb(BOARD)
            arm()
            m.write_record(fh, 'selftest', acquiring=True, first='~')
        self.prepare(self.DEAD)
        self.assertEqual(self.run_child(rewrite, hil_lock, kill_at=2), 9)
        self.assertEqual(self.lock_bytes()[:1], b'#')
        self.prepare(self.DEAD)
        self.assertEqual(self.run_child(rewrite, hil_lock), 0)
        self.assertEqual({k: v for k, v in hil_lock.read_record(BOARD).items() if k in ('acquiring', 'first')},
                         {'acquiring': True, 'first': '~'}, 'only fields of the record')

    def test_a_write_that_makes_no_progress_fails_instead_of_looping(self):
        def zero_at(n):
            def wrap(real):
                calls = []

                def pwrite(fd, data, offset):
                    calls.append(1)
                    return 0 if len(calls) == n else real(fd, data, offset)
                return pwrite
            return wrap
        for n in (1, 2, 3):                    # the sentinel, the body, byte 0
            for key, start, reading in (('ordinary', self.DEAD, 'free'), ('protected', self.DEAD, 'free'),
                                        ('to_cleanup', self.PROTECTED, 'owed')):
                with self.subTest(write=n, transition=key):
                    self.prepare(start)
                    # 3: raised; a loop that never ends dies by its child's SIGALRM instead
                    self.assertEqual(self.run_child(self.action(key), hil_lock, pwrite=zero_at(n)), 3)
                    self.assertEqual(self.reads(hil_lock), reading)

    def test_an_interrupted_acquisition_is_free_to_take_release_and_status(self):
        def killed_mid_acquisition():
            self.prepare(b'')
            self.assertEqual(self.run_child(self.protected, hil_lock, kill_at=2), 9)
            self.assertEqual(self.lock_bytes()[:1], b'~')
        killed_mid_acquisition()
        with quiet() as (out, _):
            hil_lock.cmd_status()
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        self.assertEqual(out.getvalue().strip(), f'{BOARD}: acquisition in progress or interrupted '
                                                 f'(free once its taker is gone)')
        self.assertEqual(hil_lock.record_state(BOARD)[0], 'empty')
        killed_mid_acquisition()
        self.assertIsNotNone(self.acquire())
        self.assertEqual(hil_lock.read_record(BOARD)['reason'], 'selftest')

    def test_a_journal_beside_an_acquiring_record_is_still_logged(self):
        self.prepare(b'~' + json.dumps(self.DEAD).encode()[1:])
        Path(self.dir, BOARD + hil_lock.JOURNAL).write_text(json.dumps({'token': 't', 'locks': [BOARD]}))
        f = taken_failure(self.acquire())
        self.assertEqual((f['journal']['token'], 'task' in f), ('t', False))

    def test_two_uids_share_the_sentinel(self):
        if os.geteuid() != 0:
            self.skipTest('needs root to act as two OS users')
        shared = tempfile.mkdtemp(prefix='hil-lock-uids-', dir='/tmp')
        self.addCleanup(shutil.rmtree, shared)
        os.chmod(shared, 0o1777)
        self.patch(hil_lock, 'BOARD_LOCK_DIR', shared)
        self.patch(self.old, 'BOARD_LOCK_DIR', shared)

        def as_user(uid, action, **kw):
            def run(m, arm):
                os.setgid(uid)
                os.setuid(uid)
                action(m, arm)
            return self.run_child(run, hil_lock, **kw)
        self.assertEqual(as_user(65534, self.protected, kill_at=2), 9)
        st = os.stat(hil_lock.lock_path(BOARD))
        self.assertEqual((st.st_uid, Path(hil_lock.lock_path(BOARD)).read_bytes()[:1]), (65534, b'~'))
        self.assertEqual(self.reads(self.old), 'blocked')
        self.assertEqual(as_user(65533, self.protected), 0)          # another user takes it
        self.assertEqual(os.stat(hil_lock.lock_path(BOARD)).st_ino, st.st_ino)
        self.assertEqual((self.reads(hil_lock), self.reads(self.old)), ('owed', 'free'))   # its finished record
        self.assertEqual(as_user(65534, self.to_cleanup, kill_at=2), 9)
        self.assertEqual((self.reads(hil_lock), self.reads(self.old)), ('owed', 'blocked'))


def start_legacy_holder(test, boards, uid=None, **fields):
    """(token, pid) of a forked stand-in for an older helper's cleanup holder of `boards`, as `uid`
    when given: it holds their flocks under `role: cleanup-holder` records carrying `fields`
    (receipts, retained) and, on SIGUSR1, clears them and exits once every receipt rechecks done."""
    token = 'legacy' + secrets.token_hex(4)
    receipts = fields.get('receipts', [])
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            for fd in map(int, os.listdir('/proc/self/fd')):
                if fd > 2 and fd != w:        # a receipt's lock among them: its flock is the supervisor's
                    with suppress(OSError):
                        os.close(fd)
            if uid is not None:
                os.setgroups([])
                os.setresgid(uid, uid, uid)
                os.setresuid(uid, uid, uid)
            fhs = [hil_lock.flock_nb(b) for b in boards]

            def bow_out(*_):
                if all(hil_lock._process().recheck(rc) == 'done' for rc in receipts):
                    for fh in fhs:
                        hil_lock.release_board_lock(fh)
                    os._exit(0)
            signal.signal(signal.SIGUSR1, bow_out)
            me = os.getpid()
            for fh in fhs:
                hil_lock.write_record(fh, 'farm_check', protected=True, holder='hil_farm_check',
                                      role=hil_lock.CLEANUP_ROLE, detail='d', pid=me, start=hil_lock.proc_start(me),
                                      token=token, locks=sorted(boards), **fields)
            os.write(w, b'1')
            while True:
                signal.pause()
        finally:
            os._exit(1)
    os.close(w)

    def reap():
        kill_quietly(pid, signal.SIGKILL)
        with suppress(ChildProcessError):     # reaped by the test
            os.waitpid(pid, 0)
    test.addCleanup(reap)
    with os.fdopen(r, 'rb') as f:
        test.assertEqual(f.read(1), b'1')
    return token, pid


class LegacyRelease(LockDir):
    """release_token ends an older helper's live cleanup holder, which never frees on its own:
    its records must agree, its release predicate (run_tracked receipts done, retained sessions
    ended) hold up front, and SIGUSR1 reach it through a pidfd."""

    OTHER = BOARD + '-2'

    def signals(self):
        sent = []
        real = hil_lock.signal.pidfd_send_signal
        self.patch(hil_lock.signal, 'pidfd_send_signal', lambda fd, sig: (sent.append(sig), real(fd, sig)))
        return sent

    def test_it_is_refused_as_a_recovery_blocker_and_ends_by_token(self):
        token, pid = start_legacy_holder(self, [BOARD, self.OTHER])
        with self.assertRaisesRegex(hil_lock.RecoveryBlocked, re.escape(hil_lock.RECOVERY_BLOCKER)):
            self.acquire()
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_release([BOARD]), 1)     # never signalled by name
        self.assertIn(hil_lock.RECOVERY_BLOCKER, err.getvalue())
        self.assertEqual(hil_lock.release_token(token),
                         (pid, sorted([BOARD, self.OTHER])))
        for b in (BOARD, self.OTHER):
            self.assertIsNone(hil_lock.read_record(b))
        self.assertIsNotNone(self.acquire())

    def test_an_open_receipt_refuses_up_front(self):
        receipt, done = make_receipt(self, Path(self.dir, 'state'))
        token, pid = start_legacy_holder(self, [BOARD], receipts=[receipt])
        sent = self.signals()
        with self.assertRaisesRegex(hil_lock.ReleaseRefused,
                                    rf'not signalled: holder pid {pid} of token {token} keeps {BOARD}: '
                                    r'its operations are not proven ended: receipt t \(supervisor pid 4242\) pending'):
            hil_lock.release_token(token)
        self.assertEqual(sent, [])
        done()
        self.assertEqual(hil_lock.release_token(token), (pid, [BOARD]))
        self.assertEqual(sent, [signal.SIGUSR1])

    def test_a_retained_session_refuses_up_front_until_its_receipt_reads_ended(self):
        receipt = Path(self.dir, 'session', 'receipt.json')
        token, pid = start_legacy_holder(self, [BOARD], retained=[str(receipt)])
        sent = self.signals()
        receipt.parent.mkdir()
        tool = {'tool': 'hil_openocd_esp', 'pid': 4242, 'startTime': '123456'}
        for content, state in ((None, 'unreadable'), ({**tool, 'closed': False, 'cleanup': None}, 'not closed'),
                               ({**tool, 'closed': True, 'cleanup': 'unknown'}, "closed with cleanup 'unknown'")):
            if content is not None:
                receipt.write_text(json.dumps(content))
            with self.assertRaisesRegex(hil_lock.ReleaseRefused,
                                        rf'not signalled: holder pid {pid} of token {token} keeps {BOARD}: its '
                                        r'retained sessions are not proven ended \(end each with '
                                        rf'`hil_openocd_esp.py end --receipt`, exit 0\): .*receipt.json\' {state}'):
                hil_lock.release_token(token)
        self.assertEqual(sent, [])
        receipt.write_text(json.dumps({**tool, 'closed': True, 'cleanup': 'done'}))
        self.assertEqual(hil_lock.release_token(token), (pid, [BOARD]))

    def test_a_retained_session_reads_ended_only_from_a_closed_receipt_file(self):
        fifo = Path(self.dir, 'fifo')
        os.mkfifo(fifo)
        for receipt, state in (({'closed': True, 'cleanup': 'done'}, 'not a receipt path, so never proven ended'),
                               (str(fifo), 'not a regular file'),
                               (str(Path(self.dir, 'none.json')), 'unreadable (FileNotFoundError')):
            self.assertTrue(hil_lock.retained_state(receipt).startswith(state), receipt)
        ended = Path(self.dir, 'ended.json')
        whole = {'tool': 'hil_openocd_esp', 'pid': 4242, 'startTime': '123456', 'closed': True, 'cleanup': 'done'}
        ended.write_text(json.dumps(whole))
        self.assertEqual(hil_lock.retained_state(str(ended)), 'ended')
        for rec in ({'closed': True, 'cleanup': 'done'}, {'tool': 'other', 'closed': True, 'cleanup': 'done'}):
            foreign = Path(self.dir, 'foreign.json')
            foreign.write_text(json.dumps(rec))
            self.assertEqual(hil_lock.retained_state(str(foreign)), 'not a hil_openocd_esp session receipt', rec)
        # what hil_openocd_esp_receipt.session_state calls unreadable is never ended here either
        partial = Path(self.dir, 'partial.json')
        for rec in ([{**whole, **broken} for broken in ({'pid': None}, {'pid': True}, {'pid': 0}, {'pid': '4242'},
                                                        {'startTime': None}, {'startTime': '12x'}, {'closed': 1})]
                    + [{k: v for k, v in whole.items() if k != missing} for missing in ('pid', 'startTime', 'closed')]):
            partial.write_text(json.dumps(rec))
            self.assertEqual(hil_lock.retained_state(str(partial)), 'not a whole session receipt (pid, startTime, closed)',
                             rec)

    def test_token_mismatch_pid_reuse_and_a_partial_lock_set_signal_nothing(self):
        token, pid = start_legacy_holder(self, [BOARD, self.OTHER])
        sent = self.signals()
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, 'no holder record carries token nope'):
            hil_lock.release_token('nope')
        recs = {b: hil_lock.read_record(b) for b in (BOARD, self.OTHER)}
        for b, rec in recs.items():
            Path(hil_lock.lock_path(b)).write_text(json.dumps({**rec, 'start': '1'}))
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, rf'pid {pid} is not the recorded holder'):
            hil_lock.release_token(token)
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps(recs[BOARD]))
        Path(hil_lock.lock_path(self.OTHER)).write_text('')
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, r'record lock set .* != files carrying it'):
            hil_lock.release_token(token)
        self.assertEqual(sent, [])
        Path(hil_lock.lock_path(self.OTHER)).write_text(json.dumps(recs[self.OTHER]))
        self.assertEqual(hil_lock.release_token(token), (pid, sorted([BOARD, self.OTHER])))   # no predicate

    def test_a_malformed_or_disagreeing_predicate_refuses_up_front(self):
        token, pid = start_legacy_holder(self, [BOARD, self.OTHER], receipts=[])
        sent = self.signals()
        recs = {b: hil_lock.read_record(b) for b in (BOARD, self.OTHER)}
        for receipts, why in (('x', r"its receipts 'x' are not a list"), (None, 'its receipts None are not a list')):
            for b, rec in recs.items():
                Path(hil_lock.lock_path(b)).write_text(json.dumps({**rec, 'receipts': receipts}))
            with self.assertRaisesRegex(hil_lock.ReleaseRefused, f'release predicate cannot be evaluated: {why}'):
                hil_lock.release_token(token)
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps(recs[BOARD]))
        Path(hil_lock.lock_path(self.OTHER)).write_text(json.dumps({k: v for k, v in recs[self.OTHER].items()
                                                                    if k != 'receipts'}))
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, 'its records disagree on their receipts'):
            hil_lock.release_token(token)
        self.assertEqual(sent, [])

    def test_a_dead_holder_is_refused_and_its_boards_are_free(self):
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps(
            {'pid': 999999999, 'start': '1', 'token': 'tok', 'locks': [BOARD], 'role': 'cleanup-holder',
             'reason': 'selftest'}))
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, 'is gone; its flocks are free and the next task takes'):
            hil_lock.release_token('tok')
        self.assertEqual(taken_failure(self.acquire())['task']['token'], 'tok')

    def test_token_release_proves_the_holder_holds_every_flock(self):
        Path(hil_lock.lock_path(BOARD)).touch()
        by = SignalsOnlyProvenHolds.bystander(self)
        rec = {'pid': by.pid, 'start': hil_lock.proc_start(by.pid), 'token': 'tok', 'locks': [BOARD],
               'role': 'cleanup-holder', 'reason': 'selftest'}
        self.holder(json.dumps(rec).encode())
        signals = []
        self.patch(hil_lock.signal, 'pidfd_send_signal', lambda fd, sig: signals.append(sig))
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, 'does not hold the flocks'):
            hil_lock.release_token('tok')
        self.assertEqual(signals, [])


class ReservationRelease(LockDir):
    """A hil_reserve keeper's cleanup holder (agentrc#586) is refused as one, and release_token signals it only
    once its host fence, the one record of its phase, says its command's subtree ended."""

    signals = LegacyRelease.signals

    def test_only_a_keeper_whose_own_fence_says_ended_is_signalled(self):
        sent = self.signals()
        token, pid = start_legacy_holder(self, [BOARD], tool='hil_reserve')
        start = hil_lock.proc_start(pid)
        me = {'pid': os.getpid(), 'start': hil_lock.proc_start(os.getpid())}
        with self.assertRaisesRegex(hil_lock.RecoveryBlocked, re.escape(hil_lock.RESERVATION_BLOCKER)):
            self.acquire()
        for fence, why in ((None, 'its host fence is missing or not its own'),
                           ({**me, 'phase': 'ended'}, 'its host fence is missing or not its own'),
                           ({'pid': pid, 'start': start, 'phase': 'survivors', 'survivors': [me]},
                            rf"its command's descendants are not proven ended \(surviving pids \[{os.getpid()}\]\)"),
                           ({'pid': pid, 'start': start, 'phase': 'command'},
                            "its host fence says 'command', not that its subtree ended")):
            with self.subTest(fence=fence):
                if fence is not None:
                    hil_lock.arm_fence({'token': token, **fence})
                with self.assertRaisesRegex(hil_lock.ReleaseRefused,
                                            f'not signalled: holder pid {pid} of token {token} keeps {BOARD}: {why}'):
                    hil_lock.release_token(token)
        self.assertEqual(sent, [])
        hil_lock.arm_fence({'token': token, 'pid': pid, 'start': start, 'phase': 'ended', 'survivors': []})
        self.assertEqual(hil_lock.release_token(token), (pid, [BOARD]))
        self.assertEqual(sent, [signal.SIGUSR1])


class HostFence(LockDir):
    """A hil_reserve keeper's host fence (agentrc#586): checked once a flock is taken, it refuses every take, of an
    existing lock name or a new one, at once (FenceHeld, a RecoveryBlocked) and names what ends it; release_token
    clears it, under ADMISSION, only for a gone keeper whose fence says `ended`."""

    def fence(self, pid=999999999, start='1', phase='command', token='tok'):
        hil_lock.arm_fence({'token': token, 'pid': pid, 'start': start, 'phase': phase, 'survivors': []})

    def test_a_gone_keepers_fence_refuses_every_take_until_a_reboot(self):
        hil_lock.ensure_lock_files([BOARD])
        self.fence()
        why = "host fenced by hil_reserve pid 999999999 \\(token tok\\), gone without proving its command's " \
              "subtree ended: only a host reboot clears it"
        for take in (self.acquire, lambda: hil_lock.acquire_board_lock('newboard', reason='selftest'),
                     lambda: hil_lock.flock_nb(BOARD).close()):
            with self.assertRaisesRegex(hil_lock.FenceHeld, why) as cm:
                take()
            self.assertIsInstance(cm.exception, hil_lock.RecoveryBlocked)
        self.assertTrue(self.flock_is_free())
        t0 = time.monotonic()
        with self.assertRaises(hil_lock.FenceHeld):
            with hil_lock.board_task(BOARD, 'selftest run', busy=lambda: [], wait=5):
                pass
        self.assertLess(time.monotonic() - t0, 2, 'a fence is never waited on')
        with quiet() as (out, err):
            self.assertEqual(hil_lock.cmd_release([BOARD]), 1)
            hil_lock.cmd_status()
        self.assertRegex(err.getvalue(), why)
        self.assertRegex(out.getvalue(), why)
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, 'only a host reboot clears it'):
            hil_lock.release_token('tok')
        self.assertIsNotNone(hil_lock.fence_state())

    def test_a_gone_keeper_whose_fence_says_ended_is_cleared_by_its_token(self):
        self.fence(phase='ended')
        with self.assertRaisesRegex(hil_lock.FenceHeld, r'gone after its command.s subtree ended: '
                                                        r'`hil_lock.py release --token tok` clears it'):
            self.acquire()
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, 'no holder record carries token other'):
            hil_lock.release_token('other')
        with quiet() as (out, _):
            self.assertEqual(hil_lock.cmd_release_token('tok'), 0)
        self.assertIn('cleared the host fence of gone keeper pid 999999999 (token tok)', out.getvalue())
        self.assertIsNone(hil_lock.fence_state())
        self.assertIsNotNone(self.acquire())

    def test_a_stale_release_racing_another_and_a_new_keeper_never_removes_the_new_fence(self):
        real = hil_lock.close_admission
        for keeper_holds in (False, True):
            with self.subTest(keeper_holds=keeper_holds):
                self.fence(phase='ended')
                held = []

                def close_admission(wait=None):
                    # between this release's read and its admission: another release cleared the stale fence and
                    # a new keeper armed its own, holding ADMISSION or just gone from it
                    if keeper_holds:
                        held.append(real())
                    self.fence(pid=os.getpid(), start=hil_lock.proc_start(os.getpid()), token='new')
                    return real(wait=0.2)
                with mock.patch.object(hil_lock, 'close_admission', close_admission):
                    with self.assertRaisesRegex(hil_lock.ReleaseRefused, 'not cleared: the host fence of token tok'):
                        hil_lock.release_token('tok')
                for h in held:
                    h.close()
                self.assertEqual(hil_lock.fence_state()['token'], 'new')

    def test_a_live_keepers_or_an_unreadable_fence_refuses_too(self):
        me = os.getpid()
        self.fence(pid=me, start=hil_lock.proc_start(me))
        with self.assertRaisesRegex(hil_lock.FenceHeld, 'its command or a descendant of it may still change the rig'):
            self.acquire()
        with self.assertRaisesRegex(hil_lock.ReleaseRefused, 'no holder record carries token tok'):
            hil_lock.release_token('tok')        # a live keeper's fence goes only with its records
        Path(self.dir, hil_lock.FENCE).write_text('{"tok')
        with self.assertRaisesRegex(hil_lock.FenceHeld, r'unreadable \.fence\.json: only a host reboot clears it'):
            self.acquire()
        with self.assertRaisesRegex(OSError, r'\.fence\.json is unreadable'):
            hil_lock.clear_fence('tok')           # it may be tok's: it stays
        self.assertEqual(hil_lock.fence_state(), {})

    def test_a_fence_armed_while_a_take_gets_its_flock_is_seen(self):
        hil_lock.ensure_lock_files([BOARD])
        real = fcntl.flock

        def flock(fd, op):
            real(fd, op)
            if op & fcntl.LOCK_EX and hil_lock.fence_state() is None:
                self.fence()                      # a keeper that held this flock until it died, just after arming
        with mock.patch.object(hil_lock.fcntl, 'flock', flock):
            with self.assertRaises(hil_lock.FenceHeld):
                self.acquire()
        self.assertTrue(self.flock_is_free())
        self.assertEqual(self.lock_bytes(), b'')

    def test_only_its_own_token_clears_a_fence(self):
        self.fence()
        hil_lock.clear_fence('other')
        self.assertEqual(hil_lock.fence_state()['token'], 'tok')
        hil_lock.clear_fence('tok')
        self.assertIsNone(hil_lock.fence_state())
        hil_lock.clear_fence('tok')               # none is no error

    def test_a_fence_that_cannot_be_read_is_never_taken_for_cleared(self):
        self.fence()
        with mock.patch.object(hil_lock, '_read_name', side_effect=OSError(errno.EIO, 'Input/output error')):
            with self.assertRaisesRegex(OSError, 'Input/output error'):
                hil_lock.clear_fence('tok')
        for data, state in ((b'', 'empty'), (b' \n', 'empty'), (b'{"tok', 'unreadable'), (b'[]', 'unreadable')):
            with self.subTest(data=data):
                Path(self.dir, hil_lock.FENCE).write_bytes(data)
                with self.assertRaisesRegex(OSError, rf'\.fence\.json is {state}'):
                    hil_lock.clear_fence('tok')
                self.assertEqual(Path(self.dir, hil_lock.FENCE).read_bytes(), data)


class ProtectedGroup(LockDir):
    """A protected take declares its task's group on its first record (agentrc#197): descriptive
    since agentrc#464, still validated before anything is touched."""

    A, B = BOARD, BOARD + '-2'

    def test_the_group_is_declared_on_the_first_record_and_a_malformed_one_touches_nothing(self):
        fh = hil_lock.take_board_lock(self.A, 'selftest run', protected=True)
        self.addCleanup(fh.close)
        self.assertEqual(hil_lock.read_record(self.A)['locks'], [self.A])
        for locks in ([self.A], [self.B, self.B], [self.B, '../x'], [self.B, 1], self.B, None):
            with self.subTest(locks=locks), self.assertRaises(ValueError):
                hil_lock.take_board_lock(self.B, 'selftest run', protected=True, locks=locks)
        self.assertFalse(os.path.exists(hil_lock.lock_path(self.B)))

    def test_a_partial_acquisition_whose_rollback_failed_is_taken_by_the_next_task(self):
        boards = [self.A, self.B]
        rival = hil_lock.take_board_lock(self.B, 'rival')
        taken = []
        with mock.patch.object(hil_lock, 'clear_record', lambda fh: False):
            with self.assertRaises(hil_lock.BoardLocked):
                for b in boards:
                    taken.append(hil_lock.take_board_lock(b, 'selftest run', protected=True, locks=boards))
            for fh in taken:
                hil_lock.release_board_lock(fh)             # its clear failed: the record stays
        self.assertEqual(hil_lock.read_record(self.A)['locks'], boards)
        self.assertEqual(taken_failure(hil_lock.take_board_lock(self.A, 'next'))['task']['locks'], boards)
        hil_lock.release_board_lock(rival)


class CleanupLog(LockDir):
    """<board>.cleanup.jsonl: end_failed's and a found leftover's `failed` events, a later task's
    `restored` naming the failure it restored after; open_cleanup_failures lists those no
    `restored` names. Appends are whole lines under a bounded mutex, never the board flock."""

    def failed_end(self, **kw):
        fh = hil_lock.take_board_lock(BOARD, 'selftest run', protected=True, runDir='/r')
        return fh, hil_lock.end_failed({BOARD: fh}, 'selftest run', detail='restore failed', **kw)

    def test_end_failed_logs_clears_and_frees_and_the_next_task_reports_it(self):
        receipt = {'token': 'r'}
        _, errors = self.failed_end(receipts=[receipt], retained=['/s.json'], evidence='stick missing')
        self.assertEqual(errors, {})
        self.assertEqual(hil_lock.record_state(BOARD)[0], 'empty')
        self.assertTrue(self.flock_is_free())
        f = taken_failure(self.acquire())
        self.assertEqual((f['how'], f['reason'], f['detail'], f['receipts'], f['retained'], f['evidence']),
                         ('ended-failed', 'selftest run', 'restore failed', [receipt], ['/s.json'], 'stick missing'))
        self.assertEqual((f['task']['runDir'], f['task']['cleanupOwed'], f['uid'], f['v']), ('/r', True, os.geteuid(), 1))
        self.assertEqual(stat.S_IMODE(os.stat(Path(self.dir, BOARD + hil_lock.CLEANUP_LOG)).st_mode), 0o666)
        with quiet() as (out, _):
            hil_lock.cmd_status()
        self.assertIn(f'{BOARD}: last failed cleanup', out.getvalue())
        self.assertIn('restore failed', out.getvalue())

    def test_only_the_named_failure_is_restored(self):
        self.failed_end()
        first = latest_failure(hil_lock, BOARD)
        self.failed_end()
        second = latest_failure(hil_lock, BOARD)
        hil_lock.cleanup_restored(BOARD, first['id'], evidence='late')    # a delayed restoration
        self.assertEqual(latest_failure(hil_lock, BOARD)['id'], second['id'])
        hil_lock.cleanup_restored(BOARD, second['id'])
        self.assertIsNone(latest_failure(hil_lock, BOARD))
        self.assertIsNone(taken_failure(self.acquire()))
        self.assertEqual([e['event'] for e in hil_lock.cleanup_events(BOARD)], ['failed', 'failed', 'restored', 'restored'])

    def test_a_later_restored_failure_leaves_an_earlier_one_open(self):
        self.failed_end(receipts=[{'unrecheckable': ['x']}])
        first = latest_failure(hil_lock, BOARD)
        self.failed_end()
        second = latest_failure(hil_lock, BOARD)
        fh = self.acquire()
        self.assertEqual([f['id'] for f in fh.cleanup_failures], [first['id'], second['id']])
        self.assertEqual(taken_failure(fh)['id'], second['id'])
        with quiet() as (out, _):
            hil_lock.cmd_status()
        self.assertIn('(1 earlier still open)', out.getvalue())
        hil_lock.cleanup_restored(BOARD, second['id'])
        self.assertEqual(latest_failure(hil_lock, BOARD)['id'], first['id'])
        self.assertEqual([f['id'] for f in hil_lock.open_cleanup_failures(BOARD)], [first['id']])

    def test_malformed_ids_never_refuse_and_never_restore(self):
        hil_lock._log_append(BOARD, {'event': 'probe'})       # creates the mutex file
        with open(Path(self.dir, BOARD + hil_lock.CLEANUP_LOG), 'a') as log:
            log.write('{"event":"restored","failure":[]}\n{"event":"failed","id":["x"],"detail":"odd"}\n'
                       '{"event":"restored","failure":["x"]}\n')
        fh = self.acquire()
        self.assertEqual(taken_failure(fh)['detail'], 'odd')
        self.assertEqual(len(hil_lock.open_cleanup_failures(BOARD)), 1)

    def test_a_restore_resolves_each_open_failure_on_its_own_evidence(self):
        process = types.SimpleNamespace(recheck=lambda r: 'done' if r.get('ok') else 'pending')
        self.patch(hil_lock, '_process', lambda: process)
        self.patch(hil_lock, 'retained_state', lambda r: 'ended' if r == '/ended.json' else 'not closed')
        cases = {'open child': {'receipts': [{'pid': 7}]}, 'unrecheckable': {'receipts': [{'unrecheckable': ['x']}]},
                 'open session': {'retained': ['/open.json']}, 'legacy task': {'task': {'receipts': [{'pid': 8}]}},
                 'resolved': {'receipts': [{'ok': 1}], 'retained': ['/ended.json']},
                 'nothing left': {}}
        for evidence in cases.values():
            hil_lock.log_cleanup_failure(BOARD, 'selftest run', detail='x', **{k: v for k, v in evidence.items()
                                                                               if k != 'task'},
                                         task=evidence.get('task'))
        malformed = ({'receipts': 'r'}, {'receipts': {}}, {'retained': ''}, {'receipts': [], 'task': {'receipts': 0}})
        for i, fields in enumerate(malformed):   # hand-written lines: log_cleanup_failure lists its evidence
            hil_lock._log_append(BOARD, {'event': 'failed', 'id': f'hand-{i}', **fields})

        def taken_over(predecessor, prior=None):   # an older helper's takeover journal
            return {'token': 't', 'predecessor': json.dumps(predecessor) if isinstance(predecessor, dict)
                    else predecessor, 'prior': prior}
        holder = {'role': hil_lock.CLEANUP_ROLE, 'pid': 9}
        journals = {'journal-open-child': taken_over({**holder, 'receipts': [{'pid': 7}]}),
                    'journal-open-session': taken_over(holder, taken_over({**holder, 'retained': ['/open.json']})),
                    'journal-unreadable': {'unreadable': 'x'},
                    'journal-predecessor-unreadable': taken_over('{cut'),
                    'journal-prior-unreadable': taken_over(holder, {}),
                    'journal-malformed': taken_over({**holder, 'receipts': 'r'}),
                    'journal-resolved': taken_over('', taken_over(b'~{"reason": "x"}'.decode(),
                                                                  taken_over({**holder, 'receipts': [{'ok': 1}]})))}
        for jid, journal in journals.items():
            hil_lock._log_append(BOARD, {'event': 'failed', 'id': jid, 'how': 'found-left',
                                         'task': {**holder, 'reason': 'takeover'}, 'journal': journal})
        failures = hil_lock.open_cleanup_failures(BOARD) + [{'unavailable': 'no id'}]
        notes = hil_lock.resolve_restored(BOARD, failures, evidence='restored')
        left = [f['id'] for f in hil_lock.open_cleanup_failures(BOARD)]
        self.assertEqual(left, [f['id'] for f in failures[:4]] + [f'hand-{i}' for i in range(len(malformed))]
                         + list(journals)[:-1])
        self.assertEqual(len(notes), 14)
        self.assertIn('not proven ended', notes[1])
        self.assertTrue(all('malformed' in n for n in notes[4:8]), notes[4:8])
        self.assertIn('not proven ended', notes[9])
        self.assertTrue(all('journal cannot be read' in n for n in notes[10:13]), notes[10:13])
        self.assertIn('malformed', notes[13])

    def test_an_unrecheckable_marker_stays_open_naming_its_command_and_survivors(self):
        """A run without a receipt (hil_reserve's survivor, the farm check's lost supervisor, recheck_dir's
        diagnostic) is named by what it recorded, never as `receipt None (supervisor pid None)` (agentrc#475)."""
        markers = [{'unrecheckable': ['sudo', '-n', 'recover', 'reset', '3-1.1'],
                    'survivors': [4242, {'pid': 4243, 'start': '7'}]},
                   {'unrecheckable': ['JLinkExe'], 'at': 1.0},
                   {'token': 'tok', 'unrecheckable': 'no .json file', 'files': []},
                   {'unrecheckable': {'odd': 1}}]
        hil_lock.log_cleanup_failure(BOARD, 'hil_reserve', detail='survivors', receipts=markers)
        [note] = hil_lock.resolve_restored(BOARD, hil_lock.open_cleanup_failures(BOARD), evidence='restored')
        self.assertNotIn('receipt None', note)
        for text in ("unrecheckable run (sudo -n recover reset 3-1.1, surviving pids [4242, 4243]) unknown",
                     'unrecheckable run (JLinkExe) unknown', "unrecheckable run 'tok' (no .json file) unknown",
                     "unrecheckable run ({'odd': 1}) unknown"):
            self.assertIn(text, note)
        self.assertEqual(len(hil_lock.open_cleanup_failures(BOARD)), 1)
        self.assertEqual(hil_lock.open_runs([{'token': 't', 'supervisor': {'pid': 7}}, 'path'], ['pending', 'gone']),
                         ['receipt t (supervisor pid 7) pending', "receipt 'path' gone"])

    def test_a_session_command_logs_a_failure_without_the_flock(self):
        self.acquire()   # a detached hold: the command logging runs under it, not as its holder
        event = hil_lock.log_cleanup_failure(BOARD, 'hil_test.py', detail='restore failed', receipts=[{'pid': 5}])
        self.assertEqual(latest_failure(hil_lock, BOARD)['id'], event['id'])
        self.assertEqual((event['how'], event['receipts'], event['pid']), ('ended-failed', [{'pid': 5}], os.getpid()))
        self.assertEqual(hil_lock.record_state(BOARD)[1]['reason'], 'selftest')

    def test_a_held_mutex_bounds_the_wait_and_never_keeps_the_board(self):
        self.patch(hil_lock, 'LOG_WAIT', 0.2)
        hil_lock._log_append(BOARD, {'event': 'probe'})       # creates the mutex file
        mutex = open(Path(self.dir, BOARD + hil_lock.CLEANUP_LOG + '.mutex'), 'r+')
        self.addCleanup(mutex.close)
        fcntl.flock(mutex, fcntl.LOCK_EX)
        _, errors = self.failed_end()
        self.assertRegex(errors[BOARD][0], r'cleanup log not written: .*mutex held past 0.2s')
        self.assertTrue(self.flock_is_free())
        unavailable, left = self.acquire().cleanup_failures
        self.assertRegex(unavailable['unavailable'], 'cleanup log unreadable: .*mutex held')
        self.assertEqual(left['how'], 'found-left')       # the record kept, as its found-left could not be logged
        self.assertRegex(left['noteError'], 'mutex held')

    def test_a_reader_waits_for_an_append_and_creates_nothing(self):
        fh = self.acquire()
        self.assertIsNone(taken_failure(fh))
        self.assertEqual(sorted(os.listdir(self.dir)), [hil_lock.ADMISSION, BOARD + '.lock'],    # the lock file's create
                         'a read without a log creates nothing')
        hil_lock.release_board_lock(fh)
        real, seen = hil_lock._read_file, []

        def read(board, suffix):
            if suffix == hil_lock.CLEANUP_LOG:          # an append in flight cannot run now
                mutex = open(Path(self.dir, BOARD + hil_lock.CLEANUP_LOG + '.mutex'))
                with mutex:
                    try:
                        fcntl.flock(mutex, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        seen.append('free')
                    except BlockingIOError:
                        seen.append('held')
            return real(board, suffix)
        self.failed_end()
        self.patch(hil_lock, '_read_file', read)
        latest_failure(hil_lock, BOARD)
        self.assertEqual(seen, ['held'])
        os.unlink(Path(self.dir, BOARD + hil_lock.CLEANUP_LOG + '.mutex'))   # no mutex: nothing read
        self.assertEqual((hil_lock.cleanup_events(BOARD), seen), ([], ['held']))

    def test_an_unreadable_log_is_reported_as_unavailable(self):
        hil_lock.cleanup_restored(BOARD, 'x')
        os.unlink(Path(self.dir, BOARD + hil_lock.CLEANUP_LOG))
        Path(self.dir, BOARD + hil_lock.CLEANUP_LOG).mkdir()
        self.assertRegex(taken_failure(self.acquire())['unavailable'], 'cleanup log unreadable')

    def test_a_leftover_whose_log_write_fails_is_still_reported_and_taken(self):
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps({'pid': 999999999, 'reason': 'x', 'cleanupOwed': True}))
        self.patch(hil_lock, '_log_append', mock.Mock(side_effect=OSError(28, 'No space left on device')))
        f = taken_failure(self.acquire())
        self.assertEqual((f['how'], f['task']['reason']), ('found-left', 'x'))
        self.assertRegex(f['noteError'], 'No space left')

    def test_end_failed_goes_on_whatever_fails(self):
        boards = [BOARD, BOARD + '-2']
        fhs = {b: hil_lock.take_board_lock(b, 'selftest run', protected=True, locks=boards) for b in boards}
        self.patch(hil_lock, 'clear_record', lambda fh: False)
        errors = hil_lock.end_failed(fhs, 'selftest run', detail='d', receipts=[object()])
        self.assertEqual(sorted(errors), boards)
        for b in boards:       # not logged: the record is kept, never cleared
            self.assertEqual([e.split(':')[0] for e in errors[b]], ['cleanup log not written'])
            self.assertTrue(fhs[b].closed)
        fhs = {b: hil_lock.take_board_lock(b, 'selftest run', protected=True, locks=boards) for b in boards}
        self.assertEqual({b: fh.cleanup_failures[-1]['how'] for b, fh in fhs.items()}, dict.fromkeys(boards, 'found-left'))
        errors = hil_lock.end_failed(fhs, 'selftest run', detail='d')
        for b in boards:
            self.assertEqual(errors[b], ['record not cleared'])
            self.assertTrue(fhs[b].closed)

    def test_an_interrupt_anywhere_still_releases_every_board_then_propagates(self):
        boards = [BOARD, BOARD + '-2']

        def interrupt_once(real):
            calls = []

            def call(*a, **k):
                calls.append(1)
                if len(calls) == 1:
                    raise KeyboardInterrupt
                return real(*a, **k)
            return call

        def receipts():
            raise KeyboardInterrupt
            yield
        for where in ('_log_failure', 'clear_record', 'receipts'):
            with self.subTest(where=where):
                fhs = {b: hil_lock.take_board_lock(b, 'selftest run', protected=True, locks=boards) for b in boards}
                with ExitStack() as stack:
                    if where != 'receipts':
                        stack.enter_context(mock.patch.object(hil_lock, where, interrupt_once(getattr(hil_lock, where))))
                    with self.assertRaises(KeyboardInterrupt):
                        hil_lock.end_failed(fhs, 'selftest run', detail='d',
                                            receipts=receipts() if where == 'receipts' else ())
                for b in boards:
                    self.assertTrue(fhs[b].closed, (where, b))
                    self.assertTrue(self.flock_is_free() if b == BOARD else True)
                    unlogged = where == '_log_failure' and b == BOARD    # kept for the next take
                    if where != 'clear_record' or b != BOARD:
                        self.assertEqual(hil_lock.record_state(b)[0], 'record' if unlogged else 'empty', (where, b))
                    if unlogged:
                        os.unlink(hil_lock.lock_path(b))

    def test_a_signal_between_the_steps_still_logs_and_releases_every_board_then_propagates(self):
        boards = [BOARD, BOARD + '-2']
        fhs = {b: hil_lock.take_board_lock(b, 'selftest run', protected=True, locks=boards) for b in boards}
        prev = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, prev)
        lines, first = inspect.getsourcelines(hil_lock._end_failed_each)
        # the first board's failure is logged, its record not yet cleared: no patched callable reaches here
        gap = first + next(i for i, line in enumerate(lines) if "'record not cleared'" in line)
        fired = []

        def local(frame, event, arg):
            if not fired and event == 'line' and frame.f_lineno == gap:
                fired.append(1)
                signal.raise_signal(signal.SIGINT)
            return local

        def tracer(frame, event, arg):
            return local if frame.f_code is hil_lock._end_failed_each.__code__ else None
        prev_trace = sys.gettrace()
        sys.settrace(tracer)
        try:
            with self.assertRaises(KeyboardInterrupt):
                hil_lock.end_failed(fhs, 'selftest run', detail='d')
        finally:
            sys.settrace(prev_trace)
        self.assertTrue(fired)
        for b in boards:
            self.assertTrue(fhs[b].closed, b)
            self.assertEqual(hil_lock.record_state(b)[0], 'empty', b)
            self.assertEqual(latest_failure(hil_lock, b)['detail'], 'd', b)
            hil_lock.flock_nb(b).close()      # BlockingIOError while still held
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_iterable_receipts_reach_every_board(self):
        boards = [BOARD, BOARD + '-2']
        fhs = {b: hil_lock.take_board_lock(b, 'selftest run', protected=True, locks=boards) for b in boards}
        hil_lock.end_failed(fhs, 'selftest run', detail='d', receipts=iter([{'token': 'r'}]), retained=iter(['/s']))
        for b in boards:
            f = latest_failure(hil_lock, b)
            self.assertEqual((f['receipts'], f['retained']), ([{'token': 'r'}], ['/s']))

    def test_a_torn_line_is_cut_before_the_next_append_and_never_read(self):
        self.failed_end()
        log = Path(self.dir, BOARD + hil_lock.CLEANUP_LOG)
        with open(log, 'ab') as f:
            f.write(b'{"event": "restored", "fail')
        self.assertEqual(len(hil_lock.cleanup_events(BOARD)), 1)
        self.assertIsNotNone(latest_failure(hil_lock, BOARD))
        self.failed_end()
        self.assertEqual([e['event'] for e in hil_lock.cleanup_events(BOARD)], ['failed', 'failed'])
        self.assertTrue(log.read_bytes().endswith(b'}\n'))

    def test_another_os_user_appends_to_the_log(self):
        if os.geteuid() != 0:
            self.skipTest('needs root to act as two OS users')
        shared = tempfile.mkdtemp(prefix='hil-lock-log-', dir='/tmp')
        self.addCleanup(shutil.rmtree, shared)
        os.chmod(shared, 0o1777)
        self.patch(hil_lock, 'BOARD_LOCK_DIR', shared)

        def as_user(uid):
            def body():
                os.setgroups([])
                os.setresgid(uid, uid, uid)
                os.setresuid(uid, uid, uid)
                hil_lock.end_failed({BOARD: hil_lock.take_board_lock(BOARD, f'as {uid}', protected=True)},
                                    f'as {uid}', detail=str(uid))
                if latest_failure(hil_lock, BOARD)['uid'] != uid:
                    raise AssertionError('not appended')
            return fork_child(body)
        self.assertEqual(as_user(65534), 0)
        self.assertEqual(as_user(65533), 0)          # the first user's files, appended in place
        self.assertEqual([e['uid'] for e in hil_lock.cleanup_events(BOARD)], [65534, 65533])


# hil_lock loaded by path in a board task's subprocess; argv: hil_lock.py, lock dir, board.
TASK_PRELUDE = r'''
import importlib.util, signal, sys
spec = importlib.util.spec_from_file_location('agentrc_hil_lock', sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.BOARD_LOCK_DIR = sys.argv[2]
'''

# A board task's owner that prints 'ready' inside its with block and waits on stdin.
TASK_OWNER = TASK_PRELUDE + r'''
with m.board_task(sys.argv[3], 'selftest run', busy=lambda: [], runDir='/r'):
    print('ready', flush=True)
    sys.stdin.read()
'''

# A board task whose __exit__ is entered with a SIGINT pending: CPython delivers it on entry, before
# any of __exit__ runs. Prints 'interrupted' with the task still referenced; on an 'exit' line it
# calls __exit__ again, then waits for EOF.
EXIT_ENTRY = TASK_PRELUDE + r'''
task = m.board_task(sys.argv[3], 'selftest run', busy=lambda: [])


def tracer(frame, event, arg):
    if event == 'call' and frame.f_code is m.BoardTask.__exit__.__code__:
        sys.settrace(None)
        signal.raise_signal(signal.SIGINT)


try:
    with task:
        task.clean()
        sys.settrace(tracer)
except KeyboardInterrupt:
    print('interrupted', task._state, flush=True)
if sys.stdin.readline().strip() == 'exit':
    task.finish()
    print('ended', task._state, task.released, flush=True)
sys.stdin.read()
'''


class OperatorResolution(LockDir):
    """`hil_lock.py resolve` and `compact` (agentrc#475): an operator's acknowledgement closes one named failure,
    logged apart from a restoration and refused while its evidence is known live; compaction drops only closed
    failures with what closed them, in a durable replace under the log's mutex."""

    def setUp(self):
        super().setUp()
        self.log = Path(self.dir, BOARD + hil_lock.CLEANUP_LOG)
        self.mutex = Path(self.dir, BOARD + hil_lock.CLEANUP_LOG + '.mutex')

    def failure(self, **evidence):
        return hil_lock.log_cleanup_failure(BOARD, 'selftest run', detail='restore failed', **evidence)['id']

    def resolve(self, fid, reason='checked by hand: board flashed and tested'):
        with quiet() as (out, err):
            rc = hil_lock.cmd_resolve(BOARD, fid, reason)
        return rc, out.getvalue() + err.getvalue()

    def open_ids(self):
        return [f['id'] for f in hil_lock.open_cleanup_failures(BOARD)]

    def test_an_acknowledgement_closes_only_its_failure_and_is_no_restoration(self):
        first = self.failure(receipts=[{'unrecheckable': ['JLinkExe']}])
        second = self.failure(receipts=[{'unrecheckable': ['sudo', 'recover'], 'survivors': [999999999]}])
        self.assertEqual(self.resolve(first), (0, f'{BOARD}: failure {first} acknowledged (closed by an operator, '
                                                  f'not proven restored)\n'))
        self.assertEqual(self.open_ids(), [second])
        ack = hil_lock.cleanup_events(BOARD)[-1]
        self.assertEqual((ack['event'], ack['failure'], ack['reason'], ack['uid']),
                         ('acknowledged', first, 'checked by hand: board flashed and tested', os.geteuid()))
        self.assertNotIn('restored', [e['event'] for e in hil_lock.cleanup_events(BOARD)])
        self.assertEqual(self.resolve(second)[0], 0)
        self.assertEqual(self.open_ids(), [])

    def test_a_closed_unknown_or_unexplained_failure_is_refused(self):
        restored, acked, fid = self.failure(), self.failure(), self.failure()
        hil_lock.cleanup_restored(BOARD, restored)
        self.assertEqual(self.resolve(acked)[0], 0)
        before = self.log.read_bytes()
        for target, reason, says in ((restored, 'x', 'already closed (restored'),
                                     (acked, 'x', 'already closed (acknowledged'),
                                     ('feedfacefeedface', 'x', 'no failure feedfacefeedface'),
                                     (fid, '  ', 'a reason is required')):
            with self.subTest(says=says):
                rc, text = self.resolve(target, reason)
                self.assertEqual(rc, 1)
                self.assertIn(says, text)
        self.assertEqual(self.log.read_bytes(), before)
        self.assertEqual(self.open_ids(), [fid])

    def test_known_live_evidence_refuses_and_unrecheckable_evidence_does_not(self):
        me = {'pid': os.getpid(), 'start': hil_lock.proc_start(os.getpid())}
        session = Path(self.dir, 'session.json')
        session.write_text(json.dumps({'tool': 'hil_openocd_esp', 'pid': me['pid'], 'startTime': me['start'],
                                       'closed': False}))
        fifo = os.path.join(self.dir, 'session.fifo')
        os.mkfifo(fifo)
        survey = hil_lock._process()._survey(os.getppid())     # what a supervisor reports: this process among them
        self.assertIn(os.getpid(), [p['pid'] for p in survey['processes']])
        states = {'pending-op': 'pending'}
        self.patch(hil_lock, '_process', lambda: types.SimpleNamespace(recheck=lambda r: states.get(r.get('token'),
                                                                                                    'unknown')))
        live = {'pending receipt': {'receipts': [{'token': 'pending-op'}]},
                'live survivor': {'receipts': [{'unrecheckable': ['x'], 'survivors': [me]}]},
                'live bare pid': {'receipts': [{'unrecheckable': ['x'], 'survivors': [me['pid']]}]},
                # run_tracked's pending receipt: survivors as its supervisor's survey reported them
                'surveyed process': {'receipts': [{'token': 'unknown-op', 'survivors': survey}]},
                'running session': {'retained': [str(session)]},
                'journal receipt': {'task': {'role': hil_lock.CLEANUP_ROLE, 'reason': 'takeover'},
                                    'journal': {'token': 't', 'prior': None, 'predecessor': json.dumps(
                                        {'role': hil_lock.CLEANUP_ROLE, 'receipts': [{'token': 'pending-op'}]})}}}
        fids = {}
        for name, evidence in live.items():
            with self.subTest(name=name):
                fid = fids[name] = secrets.token_hex(8)
                hil_lock._log_append(BOARD, {'event': 'failed', 'id': fid, **evidence})
                rc, text = self.resolve(fid)
                self.assertEqual(rc, 1)
                self.assertIn('its evidence is still live', text)
                self.assertIn(fid, self.open_ids())
        # ended or never rechecked: the operator's to judge
        states.clear()
        session.write_text(json.dumps({'tool': 'hil_openocd_esp', 'pid': me['pid'], 'startTime': me['start'],
                                       'closed': True}))
        for evidence in ({'receipts': [{'unrecheckable': ['x'], 'survivors': [{**me, 'start': '1'}]}]},
                         {'receipts': [{'token': 'x', 'survivors': {'processes': [{'pid': 999999999}],
                                                                    'unreadable': [999999998]}}]},
                         # a survey's unreadable entries are any /proc entry it could not read: not its survivors
                         {'receipts': [{'token': 'x', 'survivors': {**survey, 'processes': [],
                                                                    'unreadable': [me['pid']]}}]},
                         {'receipts': [{'token': 'x', 'survivors': None}]},
                         {'receipts': [{'token': 'gone'}, 'not a receipt']}, {'retained': ['/no/such.json']},
                         {'retained': [fifo]}):     # read without blocking, as retained_state reads it
            fid = secrets.token_hex(8)
            hil_lock._log_append(BOARD, {'event': 'failed', 'id': fid, **evidence})
            self.assertEqual(self.resolve(fid)[0], 0, evidence)
        still = [fids[k] for k in ('live survivor', 'live bare pid', 'surveyed process')]
        for fid in self.open_ids():
            self.assertEqual(self.resolve(fid)[0], 1 if fid in still else 0, fid)
        self.assertEqual(self.open_ids(), still)

    def test_a_journal_not_read_whole_or_a_live_journal_holder_refuses(self):
        """A takeover journal link that cannot be read drops every record before it too: refused, never resolved on
        what remains; a holder the journal kept that still runs is live evidence."""
        me = {'role': hil_lock.CLEANUP_ROLE, 'pid': os.getpid(), 'start': hil_lock.proc_start(os.getpid())}
        task = {'role': hil_lock.CLEANUP_ROLE, 'reason': 'takeover'}
        cases = {'cannot be read': {'token': 't', 'predecessor': json.dumps(me), 'prior': {}},
                 'holder pid': {'token': 't', 'predecessor': json.dumps(me), 'prior': None}}
        for says, journal in cases.items():
            with self.subTest(says=says):
                fid = secrets.token_hex(8)
                hil_lock._log_append(BOARD, {'event': 'failed', 'id': fid, 'how': 'found-left', 'task': task,
                                             'journal': journal})
                rc, text = self.resolve(fid)
                self.assertEqual(rc, 1)
                self.assertIn(says, text)
                self.assertIn(fid, self.open_ids())
        fid = secrets.token_hex(8)
        hil_lock._log_append(BOARD, {'event': 'failed', 'id': fid, 'receipts': 'r'})
        rc, text = self.resolve(fid)
        self.assertEqual(rc, 1)
        self.assertIn('its evidence is malformed', text)
        real, reads = hil_lock._journal_records, []
        self.patch(hil_lock, '_journal_records', lambda j: reads.append(j) or real(j))
        gone = {**me, 'start': '1'}       # the same pid, another start: not the holder the journal kept
        fid = secrets.token_hex(8)
        hil_lock._log_append(BOARD, {'event': 'failed', 'id': fid, 'how': 'found-left', 'task': task,
                                     'journal': {'token': 't', 'predecessor': json.dumps(gone), 'prior': None}})
        self.assertEqual(self.resolve(fid)[0], 0)
        self.assertEqual(len(reads), 1, 'one snapshot of the journal decides')

    def test_a_helper_that_cannot_load_or_a_restoration_meanwhile_refuses(self):
        fid = self.failure(receipts=[{'unrecheckable': ['x']}])
        with mock.patch.object(hil_lock, '_process', side_effect=ImportError('no hil_process')):
            rc, text = self.resolve(fid)
        self.assertEqual((rc, self.open_ids()), (1, [fid]))
        self.assertIn('its evidence cannot be rechecked', text)
        self.assertIn('no hil_process', text)
        real = hil_lock._live_evidence

        def restored_meanwhile(*a):
            hil_lock.cleanup_restored(BOARD, fid)
            return real(*a)
        self.patch(hil_lock, '_live_evidence', restored_meanwhile)
        rc, text = self.resolve(fid)
        self.assertEqual(rc, 1)
        self.assertIn('already closed (restored', text)
        self.assertEqual([e['event'] for e in hil_lock.cleanup_events(BOARD)], ['failed', 'restored'])

    def lines(self):
        return [json.loads(ln) for ln in self.log.read_text().splitlines()]

    def test_compaction_drops_only_closed_failures_and_what_closed_them(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        restored, acked, kept = self.failure(), self.failure(), self.failure()
        hil_lock.cleanup_restored(BOARD, restored)
        hil_lock.cleanup_restored(BOARD, restored)          # a duplicate restoration goes with its failure
        self.assertEqual(self.resolve(acked)[0], 0)
        hil_lock.cleanup_restored(BOARD, 'not-in-this-log')
        hil_lock._log_append(BOARD, {'event': 'probe'})
        hil_lock._log_append(BOARD, {'event': 'failed', 'id': ['odd'], 'detail': 'never closable'})
        hil_lock._log_append(BOARD, {'event': 'restored', 'failure': ['odd']})
        mutex = os.stat(self.mutex).st_ino
        with quiet() as (out, _):
            self.assertEqual(hil_lock.cmd_compact([BOARD, BOARD]), 0)
        self.assertEqual(out.getvalue(), f'{BOARD}: 5 events of closed failures dropped, 5 kept\n')
        self.assertEqual([(e['event'], e.get('id', e.get('failure'))) for e in self.lines()],
                         [('failed', kept), ('restored', 'not-in-this-log'), ('probe', None), ('failed', ['odd']),
                          ('restored', ['odd'])])
        self.assertEqual(self.open_ids(), [kept, ['odd']])
        self.assertEqual((os.stat(self.mutex).st_ino, stat.S_IMODE(os.stat(self.log).st_mode)), (mutex, 0o666))
        self.assertEqual(os.stat(self.log).st_uid, os.geteuid())
        self.assertEqual(sorted(os.listdir(self.dir)), sorted([self.log.name, self.mutex.name]))
        ino = os.stat(self.log).st_ino
        self.assertEqual(hil_lock.compact_cleanup_log(BOARD), {'dropped': 0, 'kept': 5})
        self.assertEqual(os.stat(self.log).st_ino, ino, 'nothing closed: nothing rewritten')
        self.assertEqual(hil_lock.compact_cleanup_log(BOARD + '-none'), {'dropped': 0, 'kept': 0})

    def test_a_closed_failure_stays_while_its_journal_cannot_be_unlinked(self):
        journal = Path(self.dir, BOARD + hil_lock.JOURNAL)
        journal.write_text(json.dumps({'token': 't', 'predecessor': '', 'prior': None}))
        # another user's journal in a sticky dir: logged, never unlinked
        with mock.patch.object(hil_lock.os, 'unlink', side_effect=PermissionError(1, 'Operation not permitted')):
            fh = self.acquire()
            fid = taken_failure(fh)['id']
            hil_lock.release_board_lock(fh)
            self.assertEqual(self.resolve(fid)[0], 0)
            self.assertEqual(hil_lock.compact_cleanup_log(BOARD), {'dropped': 0, 'kept': 2})
            fh = self.acquire()
            self.assertIsNone(taken_failure(fh), 'the journal was logged once')
            hil_lock.release_board_lock(fh)
        self.assertEqual([e['event'] for e in self.lines()], ['failed', 'acknowledged'])
        journal.unlink()
        self.assertEqual(hil_lock.compact_cleanup_log(BOARD), {'dropped': 2, 'kept': 0})

    def test_the_replacement_keeps_mode_owner_and_group_and_starts_private(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        fid = self.failure()
        hil_lock.cleanup_restored(BOARD, fid)
        os.chmod(self.log, 0o660)
        before = os.stat(self.log)
        real, seen = os.fchmod, []

        def fchmod(fd, mode):
            seen.append((stat.S_IMODE(os.fstat(fd).st_mode), mode))
            real(fd, mode)
        with mock.patch.object(hil_lock.os, 'fchmod', fchmod):
            self.assertEqual(hil_lock.compact_cleanup_log(BOARD), {'dropped': 2, 'kept': 0})
        after = os.stat(self.log)
        self.assertEqual(seen, [(0o600, 0o660)])       # the temp file is private until it takes the log's mode
        self.assertEqual((stat.S_IMODE(after.st_mode), after.st_uid, after.st_gid),
                         (0o660, before.st_uid, before.st_gid))
        self.assertNotEqual(after.st_ino, before.st_ino)

    def test_a_malformed_whole_line_refuses_and_a_torn_tail_goes(self):
        fid = self.failure()
        hil_lock.cleanup_restored(BOARD, fid)
        kept = self.failure()
        with open(self.log, 'ab') as f:
            f.write(b'{"event": "failed", "id": "torn')
        self.assertEqual(hil_lock.compact_cleanup_log(BOARD), {'dropped': 2, 'kept': 1})
        self.assertEqual([e['id'] for e in self.lines()], [kept])
        for bad in (b'not json\n', b'[1]\n', b'\xff\n'):
            with self.subTest(bad=bad):
                hil_lock.cleanup_restored(BOARD, kept)
                with open(self.log, 'ab') as f:
                    f.write(bad)
                before = self.log.read_bytes()
                with quiet() as (_, err):
                    self.assertEqual(hil_lock.cmd_compact([BOARD]), 1)
                self.assertIn('is not a JSON object, not compacted', err.getvalue())
                self.assertEqual(self.log.read_bytes(), before)
                self.log.write_bytes(before[:-len(bad)])        # as the operator would repair it

    def test_an_append_during_compaction_waits_and_lands_in_the_new_log(self):
        fid = self.failure()
        hil_lock.cleanup_restored(BOARD, fid)
        real, appended = os.rename, []

        def rename(*a, **k):
            t = threading.Thread(target=lambda: appended.append(self.failure()))
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive(), 'the append did not wait for the mutex')
            real(*a, **k)
            self.addCleanup(t.join)
        with mock.patch.object(hil_lock.os, 'rename', rename):
            self.assertEqual(hil_lock.compact_cleanup_log(BOARD), {'dropped': 2, 'kept': 0})
        deadline = time.monotonic() + 10
        while not appended and time.monotonic() < deadline:
            _sleep(0.02)
        self.assertEqual([e['id'] for e in self.lines()], appended)

    def test_a_failed_replace_or_another_owner_leaves_the_log_as_it_was(self):
        fid = self.failure()
        hil_lock.cleanup_restored(BOARD, fid)
        before, ino = self.log.read_bytes(), os.stat(self.log).st_ino
        os.chmod(self.dir, stat.S_IMODE(os.stat(self.dir).st_mode) | stat.S_ISVTX)    # a shared dir, as the host step
        for name, patch, error in (
                ('rename', mock.patch.object(hil_lock.os, 'rename', side_effect=OSError(errno.EIO, 'rename failed')),
                 OSError),
                ('fsync', mock.patch.object(hil_lock.os, 'fsync', side_effect=OSError(errno.EIO, 'fsync failed')),
                 OSError),
                ('owner', mock.patch.object(hil_lock.os, 'geteuid', return_value=os.geteuid() + 1),
                 hil_lock.LogRefused),
                # root may give any group: checked only for another user
                *([('group', mock.patch.multiple(hil_lock.os,
                                                 getegid=mock.Mock(return_value=os.stat(self.log).st_gid + 1),
                                                 getgroups=mock.Mock(return_value=[])), hil_lock.LogRefused)]
                  if os.geteuid() else []),
                ('fchown', mock.patch.object(hil_lock.os, 'fchown', side_effect=PermissionError(errno.EPERM, 'no')),
                 PermissionError)):
            with self.subTest(name=name):
                with patch, self.assertRaises(error):
                    hil_lock.compact_cleanup_log(BOARD)
                self.assertEqual((self.log.read_bytes(), os.stat(self.log).st_ino), (before, ino))
                self.assertEqual(sorted(os.listdir(self.dir)), sorted([self.log.name, self.mutex.name]))

    def test_the_cli_takes_resolve_and_compact(self):
        fid = self.failure()
        for argv, rc in ((['resolve', BOARD, fid, '--reason', 'checked'], 0), (['compact', BOARD], 0),
                         (['log-failure', BOARD, '--detail', 'x'], 1), (['log-failure', BOARD], 2),
                         (['resolve', BOARD, fid], 2), (['compact'], 2)):
            with self.subTest(argv=argv), mock.patch.object(sys, 'argv', ['hil_lock.py', *argv]), quiet(), \
                    self.assertRaises(SystemExit) as done:
                hil_lock.main()
            self.assertEqual(done.exception.code, rc)
        self.assertEqual(self.log.read_bytes(), b'')

    def log_failure(self, detail='debug build left on the board'):
        with quiet() as (out, err):
            rc = hil_lock.cmd_log_failure(BOARD, detail)
        return rc, out.getvalue() + err.getvalue()

    def test_a_manual_holds_failed_restoration_is_logged_and_the_next_restore_closes_it(self):
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD], 'gdb session'), 0)
            self.addCleanup(hil_lock.cmd_release, [BOARD])
        self.assertEqual(self.log_failure(' '), (1, f'ERROR: {BOARD}: say what the board was left with\n'))
        rc, said = self.log_failure()
        failure, = hil_lock.open_cleanup_failures(BOARD)
        self.assertEqual((rc, said), (0, f'{BOARD}: failure {failure["id"]} logged; now release the hold\n'))
        self.assertEqual((failure['how'], failure['reason'], failure['detail'], failure['task']['reason']),
                         ('ended-failed', 'gdb session', 'debug build left on the board', 'gdb session'))
        self.assertTrue(hil_lock.is_locked(BOARD))
        self.assertEqual(hil_lock.resolve_restored(BOARD, [failure]), [])
        self.assertEqual(self.open_ids(), [])

    def test_a_failure_is_logged_only_under_a_live_manual_hold(self):
        self.assertEqual(self.log_failure(), (1, f'ERROR: {BOARD}: no live `hil_lock.py hold` holds it\n'))
        with hil_lock.board_task(BOARD, 'selftest run', busy=lambda: []) as task:
            self.assertEqual(self.log_failure()[0], 1)
            task.clean()
        stale = {'pid': os.getpid(), 'reason': 'gdb session', 'holder': hil_lock.HOLD_KIND}
        for start in ('1', hil_lock.proc_start(os.getpid())):     # a recycled pid, then one without the flock
            Path(self.dir, BOARD + '.lock').write_text(json.dumps({**stale, 'start': start}))
            self.assertEqual(self.log_failure()[0], 1)
        with mock.patch.object(hil_lock, '_holds_flock', side_effect=PermissionError(errno.EACCES, 'no')):
            self.assertEqual(self.log_failure(), (1, f'ERROR: {BOARD}: no live `hil_lock.py hold` holds it: cannot '
                                                     f'prove it holds the flock: [Errno 13] no\n'))
        self.assertEqual(self.open_ids(), [])


class BoardTasks(LockDir):
    """board_task: a protected take, the busy check under it before the body, and an end on the
    body's verdict that releases the board whatever fails or interrupts it."""

    def setUp(self):
        super().setUp()
        self.patch(hil_lock, 'TASK_POLL', 0.02)

    def task(self, busy=None, **kw):
        return hil_lock.board_task(BOARD, 'selftest run', busy=busy or (lambda: []), **kw)

    def assert_released(self, task, events=0, record='empty'):
        self.assertTrue(task.released)
        self.assertTrue(self.flock_is_free())
        self.assertEqual(len(failed_events(hil_lock, BOARD)), events)
        if record is not None:
            self.assertEqual(hil_lock.record_state(BOARD)[0], record)

    def signals(self, sigint=signal.default_int_handler):
        """SIGINT to `sigint` and SIGTERM to a SystemExit, as a runner installs them; restored after the test."""
        def sigterm(sig, frame):
            raise SystemExit(143)
        for sig, handler in ((signal.SIGINT, sigint), (signal.SIGTERM, sigterm)):
            self.addCleanup(signal.signal, sig, signal.signal(sig, handler))
        return sigint, sigterm

    def assert_handlers(self, sigint, sigterm):
        self.assertIs(signal.getsignal(signal.SIGINT), sigint)
        self.assertIs(signal.getsignal(signal.SIGTERM), sigterm)

    def raising(self, name, *sigs, after=False, owner=None):
        """A patch of `owner`'s (hil_lock's) `name` raising each of `sigs` for real before (or
        `after`) the call it wraps."""
        owner = owner or hil_lock
        real = getattr(owner, name)

        def call(*a, **k):
            if not after:
                for sig in sigs:
                    signal.raise_signal(sig)
            out = real(*a, **k)
            if after:
                for sig in sigs:
                    signal.raise_signal(sig)
            return out
        return mock.patch.object(owner, name, call)

    def test_construction_takes_nothing_and_refuses_bad_arguments_first(self):
        self.assertIs(hil_lock.board_task, hil_lock.BoardTask)
        task = self.task()
        self.assertEqual(os.listdir(self.dir), [])
        for kw in ({'protected': False}, {'locks': [BOARD, 'other']}, {'cleanupOwed': False}, {'role': 'x'},
                   {'pid': 1}, {'since': 'x'}, {'wait': -1}, {'wait': math.inf}, {'wait': math.nan}, {'wait': '1'},
                   {'wait': True}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.task(**kw)
        with self.assertRaises(TypeError):
            hil_lock.board_task(BOARD, busy=None)
        self.assertEqual(os.listdir(self.dir), [])
        with task:
            task.clean()

    def test_clean_releases_and_logs_nothing(self):
        task = self.task(runDir='/r')
        with task as entered:
            self.assertIs(entered, task)
            rec = hil_lock.read_record(BOARD)
            self.assertEqual((rec['reason'], rec['cleanupOwed'], rec['locks'], rec['runDir']),
                             ('selftest run', True, [BOARD], '/r'))
            self.assertFalse(self.flock_is_free())
            with self.assertRaises(hil_lock.BoardLocked):         # a competing task in this process
                with self.task():
                    pass
            task.clean()
        self.assert_released(task)
        self.assertEqual((task.errors, task.restore_notes, task.bypassed), ([], [], False))

    def test_restored_resolves_while_holding_and_leaves_unresolved_evidence_open(self):
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='resolvable')
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='open child', receipts=[{'unrecheckable': ['x']}],
                                     retained=['/open.json'])
        resolvable, unresolved = hil_lock.open_cleanup_failures(BOARD)
        seen = []
        real = hil_lock.cleanup_restored

        def restored(*a, **k):
            seen.append(self.flock_is_free())
            return real(*a, **k)
        self.patch(hil_lock, 'cleanup_restored', restored)
        task = self.task()
        with task:
            self.assertEqual(hil_lock.failure_report(task.cleanup_failures),
                             {'previousCleanupFailure': unresolved, 'openCleanupFailures': 2})
            task.restored(evidence='restoration firmware passed its check')
        self.assertEqual(seen, [False])
        self.assert_released(task, events=2)
        self.assertEqual([f['id'] for f in hil_lock.open_cleanup_failures(BOARD)], [unresolved['id']])
        [note] = task.restore_notes
        self.assertRegex(note, f"^{unresolved['id']} stays open: .*retained sessions .*unrecheckable run")
        [event] = [e for e in hil_lock.cleanup_events(BOARD) if e['event'] == 'restored']
        self.assertEqual((event['failure'], event['evidence']),
                         (resolvable['id'], 'restoration firmware passed its check'))

    def test_failed_ends_through_end_failed_with_its_evidence(self):
        task = self.task(runDir='/r')
        with task:
            task.failed(detail='restore failed', receipts=iter([{'token': 'r'}]), retained=['/s.json'])
        self.assert_released(task, events=1)
        f = latest_failure(hil_lock, BOARD)
        self.assertEqual((f['how'], f['reason'], f['detail'], f['receipts'], f['retained']),
                         ('ended-failed', 'selftest run', 'restore failed', [{'token': 'r'}], ['/s.json']))
        self.assertEqual((f['task']['cleanupOwed'], f['task']['runDir']), (True, '/r'))

    def test_no_verdict_is_a_failed_cleanup_naming_what_escaped(self):
        cases = ((None, 'the task ended without a cleanup verdict'),
                 (ValueError('boom'), 'the task ended without a cleanup verdict: ValueError: boom'),
                 (KeyboardInterrupt(), 'the task ended without a cleanup verdict: KeyboardInterrupt'),
                 (SystemExit(3), 'the task ended without a cleanup verdict: SystemExit: 3'))
        for n, (exc, detail) in enumerate(cases, 1):
            with self.subTest(exc=exc):
                task = self.task()
                try:
                    with task:
                        if exc is not None:
                            raise exc
                except BaseException as e:
                    self.assertIs(e, exc)
                self.assert_released(task, events=n)
                self.assertEqual(latest_failure(hil_lock, BOARD)['detail'], detail)

    def test_a_verdict_given_before_an_exception_stands(self):
        """A failed test after a proven restoration, and a passing test with failed cleanup."""
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='resolvable')
        task = self.task()
        with self.assertRaisesRegex(AssertionError, 'test failed'):
            with task:
                task.restored(evidence='restored')
                raise AssertionError('test failed')
        self.assert_released(task, events=1)
        self.assertEqual(hil_lock.open_cleanup_failures(BOARD), [])
        task = self.task()
        with task:
            task.failed(detail='park failed')
        self.assertEqual(latest_failure(hil_lock, BOARD)['detail'], 'park failed')
        task = self.task()
        with self.assertRaises(RuntimeError):
            with task:
                task.failed(detail='park failed')
                raise RuntimeError('later')
        self.assertEqual(latest_failure(hil_lock, BOARD)['detail'], 'park failed; then RuntimeError: later')
        self.assert_released(task, events=3)

    def test_contention_is_waited_out_within_its_budget_only(self):
        p = self.holder(self.record(reason='hil_test.py'))
        busy = mock.Mock(return_value=[])
        for wait in (0, 0.1):
            with self.subTest(wait=wait):
                start = time.monotonic()
                with self.assertRaisesRegex(hil_lock.BoardLocked, 'hil_test.py') as cm:
                    with self.task(busy, wait=wait):
                        self.fail('entered')
                self.assertNotIsInstance(cm.exception, hil_lock.BoardBusy)
                self.assertGreaterEqual(time.monotonic() - start, wait)
                self.assertLess(time.monotonic() - start, wait + 2)
        busy.assert_not_called()
        threading.Timer(0.1, p.stdin.close).start()
        start = time.monotonic()
        with self.task(busy, wait=10) as task:
            self.assertGreaterEqual(time.monotonic() - start, 0.05)
            task.clean()
        busy.assert_called_once_with()
        self.assertEqual(failed_events(hil_lock, BOARD), [])

    def test_a_wait_shorter_than_the_poll_still_takes_once_more_at_its_end(self):
        self.patch(hil_lock, 'TASK_POLL', 5.0)
        p = self.holder(self.record(reason='hil_test.py'))
        real, calls = hil_lock.take_board_lock, []

        def take(*a, **k):
            calls.append(1)
            try:
                return real(*a, **k)
            except hil_lock.BoardLocked:
                p.stdin.close()
                p.wait()
                raise
        self.patch(hil_lock, 'take_board_lock', take)
        start = time.monotonic()
        with self.task(wait=0.1) as task:
            task.clean()
        self.assertEqual(len(calls), 2)
        self.assertLess(time.monotonic() - start, 2)

    def test_recovery_infrastructure_and_busy_refusals_are_never_retried(self):
        take = mock.Mock(wraps=hil_lock.take_board_lock)
        self.patch(hil_lock, 'take_board_lock', take)
        p = self.holder(self.record(**CLEANUP))
        start = time.monotonic()
        with self.assertRaises(hil_lock.RecoveryBlocked):
            self.task(wait=10).__enter__()
        p.stdin.close()
        p.wait()
        busy = mock.Mock(return_value=['JLinkExe pid 7'])
        with self.assertRaises(hil_lock.BoardBusy):
            self.task(busy, wait=10).__enter__()
        busy.assert_called_once_with()
        self.lock_dir_is_a_file()
        with self.assertRaises(hil_lock.LockUnavailable):
            self.task(wait=10).__enter__()
        self.assertLess(time.monotonic() - start, 5)
        self.assertEqual(take.call_count, 3)

    def test_the_busy_check_runs_under_the_lock_before_the_body(self):
        order = []

        def busy():
            self.assertFalse(self.flock_is_free())
            self.assertTrue(hil_lock.read_record(BOARD)['cleanupOwed'])
            order.append('busy')
            return []
        with self.task(busy) as task:
            order.append('body')
            task.clean()
        self.assertEqual(order, ['busy', 'body'])

    def test_a_busy_board_or_a_failing_check_releases_without_a_failure(self):
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='left')
        task = self.task(lambda: ['JLinkExe pid 7', 'picocom /dev/ttyACM0'])
        with self.assertRaisesRegex(hil_lock.BoardBusy, 'JLinkExe pid 7, picocom') as cm:
            with task:
                self.fail('entered')
        self.assertIsInstance(cm.exception, hil_lock.BoardLocked)
        self.assertEqual(cm.exception.users, ['JLinkExe pid 7', 'picocom /dev/ttyACM0'])
        self.assertEqual(cm.exception.cleanup_failures, task.cleanup_failures)
        self.assertEqual(hil_lock.failure_report(task.cleanup_failures)['previousCleanupFailure']['detail'], 'left')
        self.assert_released(task, events=1)
        for exc in (OSError(13, 'Permission denied'), KeyboardInterrupt()):
            with self.subTest(exc=exc):
                task = self.task(mock.Mock(side_effect=exc))
                with self.assertRaises(type(exc)) as cm:
                    with task:
                        self.fail('entered')
                self.assertIs(cm.exception, exc)
                self.assert_released(task, events=1)
        with self.assertRaisesRegex(RuntimeError, 'entered once'):
            task.__enter__()

    def test_a_busy_result_that_is_not_a_collection_fails_closed(self):
        for result in (None, 'JLinkExe pid 7', False, 0):
            with self.subTest(result=result):
                task = self.task(lambda: result)
                with self.assertRaisesRegex(TypeError, 'not a list, tuple or set'):
                    with task:
                        self.fail('entered')
                self.assert_released(task)
        for idle in ((), set(), frozenset()):
            with self.task(lambda: idle) as task:
                task.clean()

    def test_take_time_evidence_reaches_the_report(self):
        hil_lock._log_append(BOARD, {'event': 'failed', 'id': ['x'], 'detail': 'malformed id'})
        dead = subprocess.Popen([sys.executable, '-c', ''])
        dead.wait()
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps({'pid': dead.pid, 'reason': 'stale', 'protected': True}))
        with self.task() as task:
            report = hil_lock.failure_report(task.cleanup_failures)
            task.clean()
        self.assertEqual(report['openCleanupFailures'], 2)
        self.assertEqual(task.cleanup_failures[0]['detail'], 'malformed id')
        self.assertEqual((report['previousCleanupFailure']['how'], report['previousCleanupFailure']['pid']),
                         ('found-left', dead.pid))
        Path(hil_lock.lock_path(BOARD)).write_bytes(b'{"pid": 1, "rea')
        with self.assertRaises(hil_lock.BoardBusy) as cm:
            with self.task(lambda: ['x']):
                pass
        self.assertEqual(cm.exception.cleanup_failures[-1]['task'], {'unreadable': '{"pid": 1, "rea'})
        os.unlink(Path(self.dir, BOARD + hil_lock.CLEANUP_LOG))
        Path(self.dir, BOARD + hil_lock.CLEANUP_LOG).mkdir()
        with self.task() as task:
            task.clean()
        self.assertRegex(task.cleanup_failures[-1]['unavailable'], 'cleanup log unreadable')

    def test_finalization_failures_are_surfaced_without_skipping_the_release(self):
        def closes_then_fails(fh):
            real_close = fh.close

            def close():
                real_close()
                raise OSError(5, 'Input/output error')
            fh.close = close
            return real_clear(fh)
        real_clear = hil_lock.clear_record
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='resolvable')
        cases = (('log write', {'_log_append': mock.Mock(side_effect=OSError(28, 'No space left on device'))},
                  ('failed', {'detail': 'd'}), ['cleanup log not written: OSError'], 'record'),
                 ('serialization', {}, ('failed', {'detail': 'd', 'receipts': [object()]}),
                  ['cleanup log not written: TypeError'], 'record'),
                 ('restoration log', {}, ('restored', {'evidence': object()}), ['restoration: TypeError'], 'empty'),
                 ('close', {'clear_record': closes_then_fails}, ('clean', {}), ['close: OSError'], 'empty'),
                 ('record clear raising', {'clear_record': mock.Mock(side_effect=OSError(5, 'Input/output error'))},
                  ('clean', {}), ['record not cleared: OSError'] * 2, 'record'),
                 ('record clear', {'clear_record': lambda fh: False}, ('clean', {}),
                  ['record not cleared', 'record not cleared'], 'record'))
        for what, patches, (verdict, kw), errors, left in cases:
            with self.subTest(what):
                with ExitStack() as stack:
                    patched(stack, hil_lock, patches)
                    task = self.task()
                    with task:
                        getattr(task, verdict)(**kw)
                self.assertEqual([e.split('(')[0] for e in task.errors], errors)
                self.assertTrue(task.released)
                self.assertTrue(self.flock_is_free())
                self.assertEqual(hil_lock.record_state(BOARD)[0], left)
        self.assertEqual(latest_failure(hil_lock, BOARD)['detail'], 'record not cleared after a clean verdict')
        self.assertEqual(taken_failure(self.acquire())['how'], 'found-left')    # the record it could not clear

    def test_outcome_attributes_say_how_the_lock_ended(self):
        """ended, taken, failure_logged and ended_cleanly: what a caller decides on instead of
        `errors`; describe() says it in one line."""
        def outcome(task):
            return task.ended, task.taken, task.failure_logged, task.ended_cleanly
        log = os.path.join(self.dir, BOARD + '.cleanup.jsonl')
        no_log = {'_log_append': mock.Mock(side_effect=OSError(28, 'No space left on device'))}
        no_hold = {'InterruptHold': mock.Mock(side_effect=OSError(24, 'Too many open files'))}
        cases = (('clean', {}, {}, ('clean', {}), (True, True, None, True), f'{BOARD}: lock released'),
                 ('no interrupt hold, advisory', {}, no_hold, ('clean', {}), (True, True, None, True), None),
                 ('failed, logged', {}, {}, ('failed', {'detail': 'd'}), (True, True, True, True),
                  f'{BOARD}: lock released, failure logged in {log}'),
                 ('restored, its restoration error advisory', {}, {}, ('restored', {'evidence': object()}),
                  (True, True, None, True), f'{BOARD}: lock released, errors: restoration: TypeError'),
                 ('failed, log not written', no_log, {}, ('failed', {'detail': 'd'}), (True, True, False, False),
                  f'{BOARD}: lock released, failure NOT logged in {log}, errors: cleanup log not written: OSError'),
                 ('clean, record not cleared', {'clear_record': lambda fh: False}, {}, ('clean', {}),
                  (True, True, True, False), None),
                 ('no verdict, a body that raised', {}, {}, None, (True, True, True, True), None))
        for what, patches, process, verdict, want, line in cases:
            with self.subTest(what), ExitStack() as stack:
                patched(stack, hil_lock, patches)
                patched(stack, hil_lock._process(), process)
                task = self.task()
                self.assertEqual(outcome(task), (False, False, None, False))
                with suppress(ValueError), task:
                    self.assertEqual(outcome(task), (False, True, None, False))
                    if verdict is None:
                        raise ValueError('boom')
                    getattr(task, verdict[0])(**verdict[1])
                self.assertEqual(outcome(task), want)
                if line is not None:
                    self.assertEqual(task.describe().split('(')[0], line)

        busy = self.task(busy=lambda: ['JLinkExe pid 7'])
        with self.assertRaises(hil_lock.BoardBusy), busy:
            pass
        self.assertEqual(outcome(busy), (True, True, None, True))

        os.environ['HIL_NO_BOARD_LOCK'] = '1'
        for patches, want in (({}, (True, False, True, True)), (no_log, (True, False, False, False))):
            with self.subTest(bypass=bool(patches)), ExitStack() as stack:
                patched(stack, hil_lock, patches)
                with self.task(allow_bypass=True) as task:
                    task.failed(detail='d')
                self.assertEqual(outcome(task), want)
                self.assertTrue(task.describe().startswith(f'{BOARD}: lock bypassed (HIL_NO_BOARD_LOCK=1), failure '))
        with self.task(allow_bypass=True) as task:
            task.clean()
        self.assertEqual(outcome(task), (True, False, None, True))
        del os.environ['HIL_NO_BOARD_LOCK']

        p = self.holder(self.record(reason='hil_test.py'))
        refused = self.task()
        with self.assertRaises(hil_lock.BoardLocked), refused:
            pass
        self.assertEqual(outcome(refused), (True, False, None, True))
        self.assertEqual(refused.describe(), f'{BOARD}: lock not taken')
        self.assertIsNone(p.poll())

    def test_a_failure_logged_without_its_evidence_never_ends_cleanly(self):
        """What the evidence yielded before it raised is logged, with a marker no restore resolves."""
        def lost():
            yield {'token': 'r'}
            raise OSError(5, 'Input/output error')
        for n, key in enumerate(('receipts', 'retained'), 1):
            with self.subTest(key):
                with self.task() as task:
                    task.failed(detail='d', **{key: lost()})
                self.assertEqual((task.ended, task.failure_logged, task.ended_cleanly), (True, True, False))
                self.assert_released(task, events=n)
                f = latest_failure(hil_lock, BOARD)
                self.assertEqual((f['detail'], f[key][0]), ('d', {'token': 'r'}))
                self.assertEqual(f['receipts'][-1], {'unrecheckable': f'its {key} were not all collected'})
                self.assertEqual([e.split(':')[1].strip() for e in task.errors], [key])
                [note] = hil_lock.resolve_restored(BOARD, [f], evidence='restored')
                self.assertIn(f'{f["id"]} stays open', note)
                self.assertIn(f'unrecheckable run (its {key} were not all collected)', note)
                self.assertIn(f['id'], [e['id'] for e in hil_lock.open_cleanup_failures(BOARD)])

    def test_the_bypass_is_opt_in_and_never_touches_another_holders_record(self):
        os.environ['HIL_NO_BOARD_LOCK'] = '1'
        with self.task() as task:
            self.assertFalse(self.flock_is_free())
            task.clean()
        self.assertFalse(task.bypassed)
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='left')
        p = self.holder(self.record(reason='hil_test.py', cleanupOwed=True))
        held = self.lock_bytes()
        busy = mock.Mock(return_value=[])
        with self.task(busy, allow_bypass=True) as task:
            self.assertEqual(task.cleanup_failures[-1]['detail'], 'left')
            task.restored(evidence='restored')
        self.assertTrue(task.bypassed)
        busy.assert_called_once_with()
        self.assertEqual(task.restore_notes, ['nothing resolved: the board lock was bypassed (HIL_NO_BOARD_LOCK=1)'])
        self.assertEqual(len(hil_lock.open_cleanup_failures(BOARD)), 1)
        with self.task(allow_bypass=True) as task:
            task.failed(detail='restore failed', receipts=[{'token': 'r'}])
        f = latest_failure(hil_lock, BOARD)
        self.assertEqual((f['how'], f['detail'], f['task'], f['receipts']),
                         ('ended-failed', 'restore failed', None, [{'token': 'r'}]))
        with self.assertRaises(hil_lock.BoardBusy):
            with self.task(lambda: ['JLinkExe pid 7'], allow_bypass=True):
                pass
        self.assertEqual((self.lock_bytes(), task.released), (held, False))
        self.assertIsNone(p.poll())

    def test_an_owner_killed_outright_leaves_its_record_for_the_next_take(self):
        child = subprocess.Popen([sys.executable, '-c', TASK_OWNER, str(SCRIPT), self.dir, BOARD],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.stdin.close)
        self.assertEqual(child.stdout.readline().strip(), 'ready')
        child.kill()
        child.wait()
        with self.task() as task:
            task.clean()
        f = task.cleanup_failures[-1]
        self.assertEqual((f['how'], f['pid'], f['task']['reason'], f['task']['runDir'], f['task']['cleanupOwed']),
                         ('found-left', child.pid, 'selftest run', '/r', True))

    def test_verdict_misuse_raises_and_never_leaks_the_lock(self):
        task = self.task()
        with self.assertRaisesRegex(RuntimeError, 'inside its with block'):
            task.clean()
        for n, (first, second, detail) in enumerate((
                (('clean', {}), ('restored', {'evidence': 'e'}), 'cleanup verdict misuse: clean then restored'),
                (('clean', {}), ('clean', {}), 'cleanup verdict misuse: clean then clean'),
                (('failed', {'detail': 'd', 'receipts': [{'token': 'r'}]}), ('clean', {}),
                 'cleanup verdict misuse: failed then clean; d')), 1):
            with self.subTest(first=first, second=second):
                task = self.task()
                with self.assertRaisesRegex(RuntimeError, 'ends as a failed cleanup') as cm:
                    with task:
                        getattr(task, first[0])(**first[1])
                        getattr(task, second[0])(**second[1])
                self.assert_released(task, events=n)
                f = latest_failure(hil_lock, BOARD)
                self.assertEqual(f['detail'], f'{detail}; then RuntimeError: {cm.exception}')
                self.assertEqual(f['receipts'], first[1].get('receipts', []))
        with self.assertRaisesRegex(RuntimeError, 'inside its with block'):
            task.failed(detail='late')
        task = self.task()
        with self.assertRaisesRegex(RuntimeError, 'entered once'):
            with task:
                with task:
                    pass
        self.assert_released(task, events=4)
        self.assertRegex(latest_failure(hil_lock, BOARD)['detail'], 'without a cleanup verdict: RuntimeError')
        task = self.task()
        with task:
            task.failed(detail='child pending', receipts=iter([{'unrecheckable': 'live child'}]),
                        retained=iter(['/session.json']))
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    task.clean()
        self.assert_released(task, events=5)
        f = latest_failure(hil_lock, BOARD)
        self.assertEqual((f['receipts'], f['retained']), ([{'unrecheckable': 'live child'}], ['/session.json']))

        def unreadable():
            raise OSError('receipt enumeration failed')
            yield
        for n, misuse in enumerate((False, True), 6):
            with self.subTest(misuse=misuse):
                task = self.task()
                with contextlib.suppress(RuntimeError):
                    with task:
                        task.failed(detail='child pending', receipts=unreadable(), retained=iter(['/live.json']))
                        if misuse:
                            task.clean()
                self.assert_released(task, events=n, record=None)
                self.assertEqual(latest_failure(hil_lock, BOARD)['retained'], ['/live.json'])

    def test_a_signal_as_the_take_returns_is_replayed_with_the_handle_and_its_failures_kept(self):
        """The interrupt lands between take_board_lock's flock and the task keeping the handle: it
        is held until the handle and the take's failures are kept, then ends as a refusal, while
        the caller still holds the exception (and so every frame) and the task."""
        handlers = self.signals()
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='left')
        self.enterContext(self.raising('take_board_lock', signal.SIGINT, after=True))
        busy = mock.Mock(return_value=[])
        task = self.task(busy)
        try:
            with task:
                self.fail('entered')
        except KeyboardInterrupt as e:
            kept = e
        self.assertIsNotNone(kept.__traceback__)
        self.assertEqual(hil_lock.failure_report(task.cleanup_failures)['previousCleanupFailure']['detail'], 'left')
        self.assert_released(task, events=1)
        busy.assert_not_called()
        self.assert_handlers(*handlers)

    def test_a_signal_delivered_as_exit_is_entered(self):
        """The documented limit: the flock stays held while the process lives. A second __exit__
        then ends the task; without one, the next take logs the record the process left."""
        for again in (True, False):
            with self.subTest(again=again):
                child = subprocess.Popen([sys.executable, '-c', EXIT_ENTRY, str(SCRIPT), self.dir, BOARD],
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
                self.addCleanup(child.wait)
                self.addCleanup(child.stdout.close)
                self.addCleanup(child.stdin.close)
                self.assertEqual(child.stdout.readline().strip(), 'interrupted active')
                self.assertFalse(self.flock_is_free())
                if again:
                    child.stdin.write('exit\n')
                    child.stdin.flush()
                    self.assertEqual(child.stdout.readline().strip(), 'ended done True')
                    self.assertIsNone(child.poll())
                    self.assertTrue(self.flock_is_free())
                child.stdin.close()
                child.wait()
                with self.task() as task:
                    task.clean()
                if again:
                    self.assertEqual(task.cleanup_failures, [])
                else:
                    f = task.cleanup_failures[-1]
                    self.assertEqual((f['how'], f['pid'], f['task']['reason']),
                                     ('found-left', child.pid, 'selftest run'))

    def test_without_a_hold_an_interrupted_end_still_closes_the_handle(self):
        """InterruptHold cannot be built and a real SIGINT lands as the verdict's steps or end_failed
        are entered: the backstop still closes the handle; the record left is logged by the next take."""
        self.signals()
        self.patch(hil_lock._process(), 'InterruptHold', mock.Mock(side_effect=OSError(24, 'Too many open files')))
        hold_error = "interrupt hold: OSError(24, 'Too many open files')"
        for n, (owner, name, errors) in enumerate(((hil_lock.BoardTask, '_end_on', [hold_error]),
                                                   (hil_lock, '_end_failed_each',
                                                    [hold_error, 'end_failed: KeyboardInterrupt()']))):
            with self.subTest(name), self.raising(name, signal.SIGINT, owner=owner):
                task = self.task()
                with self.assertRaises(KeyboardInterrupt):
                    with task:
                        task.failed(detail='restore failed')
                self.assert_released(task, events=n, record='record')     # n: the earlier case's found-left
                self.assertEqual(task.errors, errors)
                self.assertEqual(taken_failure(self.acquire())['how'], 'found-left')
                os.unlink(hil_lock.lock_path(BOARD))
        self.assertEqual(len(failed_events(hil_lock, BOARD)), 2)       # the two found-left, nothing else

    def test_a_handle_that_does_not_close_is_kept_for_a_later_exit(self):
        real_clear, kept = hil_lock.clear_record, []

        def clear(fh):
            kept.append(fh)
            fh.close = mock.Mock(side_effect=OSError(5, 'Input/output error'))
            return real_clear(fh)
        self.patch(hil_lock, 'clear_record', clear)
        task = self.task()
        with task:
            task.clean()
        self.assertEqual((task.released, task.errors), (False, ["close: OSError(5, 'Input/output error')"]))
        self.assertEqual((task.ended, task.ended_cleanly), (False, False))
        self.assertTrue(task.describe().startswith(f'{BOARD}: lock NOT released, errors: close: OSError'))
        self.assertFalse(self.flock_is_free())
        with self.assertRaisesRegex(RuntimeError, 'inside its with block'):
            task.failed(detail='late')
        del kept[0].close
        task.__exit__(None, None, None)
        self.assert_released(task)
        self.assertEqual((task.ended, task.ended_cleanly, len(task.errors)), (True, True, 1))
        task.__exit__(None, None, None)                  # done: never finalized twice
        self.assertEqual((failed_events(hil_lock, BOARD), len(task.errors)), ([], 1))

    def test_real_signals_around_the_verdict_and_while_logging(self):
        """Repeated SIGINT and SIGTERM while the failure is logged are deferred, then replayed over
        the body's exception, which stays its __context__; one after the verdict keeps it."""
        handlers = self.signals()
        boom = ValueError('boom')

        def interrupted(task):
            signal.raise_signal(signal.SIGINT)

        def restore_then_term(task):
            task.clean()
            signal.raise_signal(signal.SIGTERM)

        def fail(task):
            task.failed(detail='restore failed')

        def raise_boom(task):
            raise boom
        cases = (('before the verdict', interrupted, (signal.SIGINT, signal.SIGTERM), KeyboardInterrupt, 1,
                  'the task ended without a cleanup verdict: KeyboardInterrupt'),
                 ('after the verdict', restore_then_term, (signal.SIGINT,), SystemExit, 0, None),
                 ('while logging a failure', fail, (signal.SIGTERM, signal.SIGINT, signal.SIGTERM), SystemExit, 1,
                  'restore failed'),
                 ('over the body exception', raise_boom, (signal.SIGINT,), KeyboardInterrupt, 1,
                  'the task ended without a cleanup verdict: ValueError: boom'))
        events = 0
        for what, body, sigs, raised, logged, detail in cases:
            with self.subTest(what), self.raising('_log_append', *sigs):
                task = self.task()
                try:
                    with task:
                        body(task)
                except raised as e:
                    caught = e
                events += logged
                self.assert_released(task, events=events)
                if detail:
                    self.assertEqual(latest_failure(hil_lock, BOARD)['detail'], detail)
                if body is raise_boom:
                    self.assertIs(caught.__context__, boom)
                self.assert_handlers(*handlers)

    def test_a_finalization_error_never_replaces_the_body_exception(self):
        boom = ValueError('boom')
        self.patch(hil_lock, '_log_append', mock.Mock(side_effect=OSError(28, 'No space left')))
        task = self.task()
        with self.assertRaises(ValueError) as cm:
            with task:
                raise boom
        self.assertIs(cm.exception, boom)
        self.assertEqual([e.split('(')[0] for e in task.errors], ['cleanup log not written: OSError'])
        self.assert_released(task, record='record')

    def test_a_real_signal_at_exit_entry_and_between_clear_and_close(self):
        """A SIGINT before the finalization's hold is installed, then SIGINT and SIGTERM again after
        the record is cleared: the task still ends once, then the interrupt propagates."""
        handlers = self.signals()
        process = hil_lock._process()
        real_hold, holds = process.InterruptHold, []

        def hold():
            holds.append(1)
            if len(holds) == 2:           # the first is the take attempt's, the second finalization's
                signal.raise_signal(signal.SIGINT)
            return real_hold()
        self.patch(process, 'InterruptHold', hold)
        self.enterContext(self.raising('clear_record', signal.SIGINT, signal.SIGTERM, signal.SIGINT, after=True))
        task = self.task()
        with self.assertRaises(KeyboardInterrupt):
            with task:
                task.clean()
        self.assertEqual(len(holds), 3)
        self.assert_released(task)
        self.assertEqual(task.errors, [])
        self.assert_handlers(*handlers)

    def test_a_signal_during_deferred_delivery_keeps_the_committed_restoration(self):
        def sigint(sig, frame):
            signal.raise_signal(signal.SIGTERM)       # another signal while the deferred one is delivered
            raise KeyboardInterrupt
        handlers = self.signals(sigint)
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='resolvable')
        self.enterContext(self.raising('cleanup_restored', signal.SIGINT, signal.SIGINT))
        task = self.task()
        with self.assertRaises(SystemExit):
            with task:
                task.restored(evidence='restored')
        self.assert_released(task, events=1)
        self.assertEqual(hil_lock.open_cleanup_failures(BOARD), [])
        self.assertEqual(task.restore_notes, [])
        self.assert_handlers(*handlers)

    def test_the_collector_gives_the_verdict_once_under_the_hold(self):
        handlers = self.signals()
        hil_lock.log_cleanup_failure(BOARD, 'earlier', detail='resolvable')
        cases = (('clean', lambda t: t.clean(), 0),
                 ('restored', lambda t: t.restored(evidence='restored'), 0),
                 ('failed', lambda t: t.failed(detail='restore failed', receipts=[{'token': 'r'}]), 1))
        events = 1
        for what, give, logged in cases:
            with self.subTest(what):
                calls = []

                def collect(task, exc, give=give):
                    calls.append((task, exc, signal.getsignal(signal.SIGINT) is handlers[0]))
                    give(task)
                task = self.task(verdict=collect)
                with task:
                    pass
                events += logged
                self.assertEqual(calls, [(task, None, False)])     # a hold's handler, not the runner's
                self.assert_released(task, events=events)
                self.assertTrue(task.ended_cleanly)
        self.assertEqual(hil_lock.open_cleanup_failures(BOARD)[-1]['detail'], 'restore failed')
        self.assert_handlers(*handlers)

    def test_a_signal_in_the_collector_is_deferred_until_the_task_ended(self):
        handlers = self.signals()

        def collect(task, exc):
            signal.raise_signal(signal.SIGINT)
            task.failed(detail='restore failed', receipts=[{'token': 'r'}])
        task = self.task(verdict=collect)
        with self.assertRaises(KeyboardInterrupt):
            with task:
                pass
        self.assert_released(task, events=1)
        self.assertEqual(latest_failure(hil_lock, BOARD)['receipts'], [{'token': 'r'}])
        self.assertTrue(task.ended_cleanly)
        self.assert_handlers(*handlers)

    def test_a_body_verdict_stands_and_a_refusal_never_collects(self):
        collect = mock.Mock()
        with self.task(verdict=collect) as task:
            task.clean()
        collect.assert_not_called()
        self.assert_released(task)
        with self.assertRaises(hil_lock.BoardBusy):
            with self.task(lambda: [{'pid': 7, 'cmd': 'JLinkExe'}], verdict=collect):
                pass
        collect.assert_not_called()
        with self.assertRaises(TypeError):
            self.task(verdict='clean')

    def test_the_collector_sees_the_body_exception_and_never_suppresses_it(self):
        boom, seen = ValueError('boom'), []

        def collect(task, exc):
            seen.append(exc)
            task.clean()
        with self.assertRaises(ValueError) as cm:
            with self.task(verdict=collect):
                raise boom
        self.assertIs(cm.exception, boom)
        self.assertEqual(seen, [boom])

    def test_a_collector_failure_ends_failed_and_never_cleanly(self):
        def raises(task):
            raise RuntimeError('ledger unreadable')

        def failed_then_raises(task):
            task.failed(detail='restore failed', receipts=iter([{'token': 'r'}]), retained=['/s.json'])
            raise RuntimeError('ledger unreadable')

        def clean_then_raises(task):
            task.clean()
            raise RuntimeError('ledger unreadable')

        def restored_then_raises(task):
            task.restored(evidence='restored')
            raise RuntimeError('ledger unreadable')

        def twice(task):
            task.clean()
            task.failed(detail='restore failed')
        unfinished = {'unrecheckable': 'the verdict collector did not finish'}
        cases = ((raises, 'the verdict collector did not finish', [unfinished], []),
                 (failed_then_raises, 'restore failed; then the verdict collector did not finish',
                  [{'token': 'r'}, unfinished], ['/s.json']),
                 (clean_then_raises, 'the verdict collector did not finish after a clean verdict', [unfinished], []),
                 (restored_then_raises, 'the verdict collector did not finish after a restored verdict',
                  [unfinished], []),
                 (lambda task: None, 'the verdict collector gave no verdict',
                  [{'unrecheckable': 'the verdict collector gave no verdict'}], []),
                 (twice, 'cleanup verdict misuse: clean then failed; restore failed; then the verdict collector '
                  'did not finish', [unfinished], []))
        for bypass in (False, True):
            if bypass:
                os.environ['HIL_NO_BOARD_LOCK'] = '1'
                self.addCleanup(os.environ.pop, 'HIL_NO_BOARD_LOCK', None)
            for n, (body, detail, receipts, retained) in enumerate(cases):
                with self.subTest(body=body.__name__, bypass=bypass):
                    task = self.task(verdict=lambda t, exc, body=body: body(t), allow_bypass=bypass)
                    with task:
                        pass
                    f = latest_failure(hil_lock, BOARD)
                    self.assertEqual((f['detail'], f['receipts'], f['retained']), (detail, receipts, retained))
                    self.assertEqual((task.bypassed, task.ended, task.ended_cleanly, task.failure_logged),
                                     (bypass, True, False, True))
                    self.assertEqual(len(failed_events(hil_lock, BOARD)), n + 1 + bypass * len(cases))
                    self.assertTrue(task.errors[-1] == 'verdict collector: gave no verdict' if body is cases[4][0]
                                    else task.errors[-1].startswith('verdict collector: RuntimeError('))

    def test_without_a_hold_an_interrupted_collector_ends_failed_then_raises(self):
        self.signals()
        self.patch(hil_lock._process(), 'InterruptHold', mock.Mock(side_effect=OSError(24, 'Too many open files')))
        calls = []

        def at_entry(task, exc):
            calls.append(1)
            signal.raise_signal(signal.SIGINT)

        def after_a_verdict(task, exc):
            calls.append(1)
            task.failed(detail='restore failed', receipts=[{'token': 'r'}])
            signal.raise_signal(signal.SIGINT)
        unfinished = {'unrecheckable': 'the verdict collector did not finish'}
        for n, (collect, receipts) in enumerate(((at_entry, [unfinished]),
                                                 (after_a_verdict, [{'token': 'r'}, unfinished]))):
            with self.subTest(collect.__name__):
                task = self.task(verdict=collect)
                with self.assertRaises(KeyboardInterrupt):
                    with task:
                        pass
                self.assertEqual(len(calls), n + 1)
                self.assert_released(task, events=n + 1)
                self.assertEqual(latest_failure(hil_lock, BOARD)['receipts'], receipts)
                self.assertFalse(task.ended_cleanly)

    def test_a_pre_hold_interrupt_reaches_the_collector_and_stays_first(self):
        """A SIGINT as finalization's hold is installed: the retry's collector gets it as `exc`, and a
        SIGTERM the collector raises (deferred, then replayed) never replaces it."""
        handlers = self.signals()
        process = hil_lock._process()
        real_hold, holds, seen = process.InterruptHold, [], []

        def hold():
            holds.append(1)
            if len(holds) == 2:           # the first is the take attempt's, the second finalization's
                signal.raise_signal(signal.SIGINT)
            return real_hold()
        self.patch(process, 'InterruptHold', hold)

        def collect(task, exc):
            seen.append(exc)
            signal.raise_signal(signal.SIGTERM)
            task.clean()
        task = self.task(verdict=collect)
        with self.assertRaises(KeyboardInterrupt):
            with task:
                pass
        self.assertEqual([type(e) for e in seen], [KeyboardInterrupt])
        self.assert_released(task)
        self.assertTrue(task.ended_cleanly)
        self.assert_handlers(*handlers)

    def test_a_body_interrupt_stays_first(self):
        handlers = self.signals()

        def collect(task, exc):
            signal.raise_signal(signal.SIGTERM)
            task.clean()
        stop = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt) as cm:
            with self.task(verdict=collect) as task:
                raise stop
        self.assertIs(cm.exception, stop)
        self.assert_released(task)
        self.assert_handlers(*handlers)

    def test_finish_ends_once_and_drops_a_new_interrupt_under_the_callers(self):
        task = self.task()
        task.finish()
        self.assertEqual((task.ended, task.taken, os.listdir(self.dir)), (True, False, []))
        with self.assertRaisesRegex(RuntimeError, 'entered once'):
            task.__enter__()
        handlers = self.signals()
        stop = KeyboardInterrupt()

        def collect(task, exc):
            self.assertIs(exc, stop)
            signal.raise_signal(signal.SIGINT)
        task = self.task(verdict=collect)
        task.__enter__()
        task.finish(stop)                     # the new SIGINT is dropped: the caller re-raises its own
        self.assert_released(task, events=1)
        self.assertEqual(latest_failure(hil_lock, BOARD)['detail'],
                         'the verdict collector gave no verdict; then KeyboardInterrupt')
        task.finish()
        task.finish(ValueError('late'))
        self.assertEqual(len(failed_events(hil_lock, BOARD)), 1)
        self.assert_handlers(*handlers)

    def signal_at_enter_line(self, source):
        """A tracer raising a real SIGINT once, at the line of BoardTask.__enter__ whose source is `source`."""
        code = hil_lock.BoardTask.__enter__.__code__
        lines = inspect.getsourcelines(hil_lock)[0]
        line = next(n for _, _, n in code.co_lines() if n and lines[n - 1].strip() == source)

        def tracer(frame, event, arg):
            if frame.f_code is code:
                if event == 'line' and frame.f_lineno == line:
                    sys.settrace(None)
                    frame.f_trace = None
                    signal.raise_signal(signal.SIGINT)
                return tracer
            return None
        return tracer

    def test_finish_after_an_interrupt_left_enter_ends_it_as_a_refusal(self):
        self.signals()
        tracer = self.signal_at_enter_line("self._state = 'active'")
        collect = mock.Mock()
        task = self.task(verdict=collect)
        prev = sys.gettrace()
        sys.settrace(tracer)
        try:
            with self.assertRaises(KeyboardInterrupt):
                with task:
                    self.fail('the body ran')
        finally:
            sys.settrace(prev)
        self.assertEqual(task._state, 'entering')
        self.assertFalse(self.flock_is_free())
        task.finish()
        collect.assert_not_called()
        self.assert_released(task)
        self.assertTrue(task.ended_cleanly)

    def test_without_a_hold_a_signal_as_the_collector_is_entered_leaves_the_record_for_the_next_take(self):
        self.signals()
        self.patch(hil_lock._process(), 'InterruptHold', mock.Mock(side_effect=OSError(24, 'Too many open files')))

        def tracer(frame, event, arg):
            if event == 'call' and frame.f_code is hil_lock._guarded.__code__ and \
                    frame.f_locals.get('what') == 'verdict collector':
                sys.settrace(None)
                signal.raise_signal(signal.SIGINT)
        collect = mock.Mock()
        task = self.task(verdict=collect)
        prev = sys.gettrace()
        with self.assertRaises(KeyboardInterrupt):
            with task:
                sys.settrace(tracer)
        sys.settrace(prev)
        collect.assert_not_called()
        self.assert_released(task, record='record')
        self.assertEqual(taken_failure(self.acquire())['how'], 'found-left')

    def test_a_signal_as_enter_returns_leaves_an_empty_body_for_finish(self):
        self.signals()
        tracer = self.signal_at_enter_line('return self')
        seen = []

        def collect(task, exc):
            seen.append(exc)
            task.clean()
        task = self.task(verdict=collect)
        prev = sys.gettrace()
        sys.settrace(tracer)
        try:
            with self.assertRaises(KeyboardInterrupt) as cm:
                with task:
                    self.fail('the body ran')
        finally:
            sys.settrace(prev)
        self.assertEqual(task._state, 'active')
        task.finish(cm.exception)
        self.assertEqual(seen, [cm.exception])
        self.assert_released(task)
        self.assertTrue(task.ended_cleanly)

    def test_a_failure_that_could_not_be_logged_keeps_its_record_for_the_next_take(self):
        """agentrc#538: the record is the failure's only evidence once its event is not logged."""
        task = self.task(runDir='/r')
        with mock.patch.object(hil_lock, '_log_append', mock.Mock(side_effect=OSError(28, 'No space left'))):
            with task:
                task.failed(detail='restore failed', receipts=[{'token': 'r'}])
        self.assertEqual((task.failure_logged, task.ended, task.ended_cleanly), (False, True, False))
        self.assert_released(task, record='record')
        with self.task() as nxt:
            left = nxt.cleanup_failures[-1]
            nxt.clean()
        self.assertEqual((left['how'], left['task']['runDir']), ('found-left', '/r'))
        self.assertEqual(hil_lock.open_cleanup_failures(BOARD)[-1]['how'], 'found-left')
        self.assertEqual((left['detail'], left['task']['receipts']), ('restore failed', [{'token': 'r'}]))
        with mock.patch.object(hil_lock, '_rechecks', lambda receipts: ['pending'] * len(receipts)):
            with self.task() as again:
                again.restored(evidence='restored')
        self.assertTrue(any('not proven ended' in n for n in again.restore_notes), again.restore_notes)
        self.assertEqual([f['id'] for f in hil_lock.open_cleanup_failures(BOARD)], [left['id']])
        with mock.patch.object(hil_lock, '_rechecks', lambda receipts: ['done'] * len(receipts)):
            with self.task() as last:
                last.restored(evidence='restored')
        self.assertEqual(hil_lock.open_cleanup_failures(BOARD), [])

    def test_an_unlogged_failure_whose_evidence_rewrite_is_cut_short_stays_open(self):
        real = hil_lock._overwrite

        def cut(fd, first, data):
            if first != hil_lock.UNLOGGED:
                return real(fd, first, data)
            os.pwrite(fd, first, 0)
            raise OSError(28, 'No space left')
        task = self.task()
        with mock.patch.object(hil_lock, '_log_append', mock.Mock(side_effect=OSError(28, 'No space left'))), \
                mock.patch.object(hil_lock, '_overwrite', cut):
            with task:
                task.failed(detail='restore failed', receipts=[{'token': 'r'}])
        self.assertTrue(any('evidence not kept in the record' in e for e in task.errors), task.errors)
        self.assert_released(task, record='unreadable')
        with self.task() as nxt:
            left = nxt.cleanup_failures[-1]
            nxt.restored(evidence='restored')
        self.assertEqual((left['how'], left['task']['receipts'][0]['unrecheckable']),
                         ('found-left', 'an unlogged failure whose evidence was not kept'))
        self.assertTrue(any('not proven ended' in n for n in nxt.restore_notes), nxt.restore_notes)
        self.assertEqual([f['id'] for f in hil_lock.open_cleanup_failures(BOARD)], [left['id']])

    def test_an_unlogged_failure_whose_evidence_json_cannot_hold_keeps_an_unrecheckable_receipt(self):
        task = self.task()
        with mock.patch.object(hil_lock, '_log_append', mock.Mock(side_effect=OSError(28, 'No space left'))):
            with task:
                task.failed(detail='restore failed', receipts=[{('a', 'tuple'): 'key'}, object()])
        self.assertEqual(hil_lock.record_state(BOARD)[1]['receipts'][0]['unrecheckable'][:33],
                         'its evidence cannot be recorded: ')

    def test_report_is_a_snapshot_of_the_outcome(self):
        task = self.task()
        with task:
            task.clean()
        report = task.report()
        self.assertEqual(report, {'taken': True, 'released': True, 'bypassed': False, 'ended': True,
                                  'endedCleanly': True, 'failureLogged': None, 'errors': [],
                                  'describe': f'{BOARD}: lock released', 'restoreNotes': []})
        report['errors'].append('x')
        report['restoreNotes'].append('y')
        self.assertEqual((task.errors, task.restore_notes), ([], []))
        busy = self.task(lambda: [{'pid': 7, 'cmd': 'JLinkExe'}])
        with self.assertRaises(hil_lock.BoardBusy):
            with busy:
                pass
        self.assertEqual({k: busy.report()[k] for k in ('taken', 'released', 'ended', 'endedCleanly')},
                         {'taken': True, 'released': True, 'ended': True, 'endedCleanly': True})
        unused = self.task()
        self.assertEqual({k: unused.report()[k] for k in ('taken', 'ended', 'failureLogged')},
                         {'taken': False, 'ended': False, 'failureLogged': None})
        self.assertFalse(unused.ended)

PENDING_AS = r'''
import importlib.util, json, os, sys
spec = importlib.util.spec_from_file_location('agentrc_hil_lock', sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.BOARD_LOCK_DIR, lock, uid = sys.argv[2], sys.argv[3], int(sys.argv[4])
os.setgroups([])
os.setresgid(uid, uid, uid)
os.setresuid(uid, uid, uid)
out = {}
for name, f in (('read', lambda: m.PendingSessions(lock, 'selftest').read()),
                ('add', lambda: m.PendingSessions(lock, 'selftest').add([{'receipt': 'theirs'}])),
                ('clear', lambda: m.PendingSessions(lock, 'selftest').clear(lambda e: True)),
                ('own', lambda: m.PendingSessions(lock + '-theirs', 'selftest').add([{'receipt': 'theirs'}]))):
    try:
        out[name] = ['ok', f()]
    except Exception as e:
        out[name] = [type(e).__name__, str(e)]
print(json.dumps(out))
'''


# Takes <lock>.session.mutex as session_mutex would from another process; prints 'ready' and
# holds until stdin closes, or prints 'busy'.
SESSION_HOLDER = r'''
import importlib.util, sys
spec = importlib.util.spec_from_file_location('agentrc_hil_lock', sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.BOARD_LOCK_DIR = sys.argv[2]
try:
    with m.session_mutex(sys.argv[3]):
        print('ready', flush=True)
        sys.stdin.read()
except m.SessionBusy as e:
    print('busy', e, flush=True)
'''


class SessionMutex(LockDir):
    """session_mutex: one command at a time under a manual hold, across processes and trees, on a
    file that is never a board lock and never removed."""

    def other(self):
        p = subprocess.Popen([sys.executable, '-c', SESSION_HOLDER, str(SCRIPT), self.dir, BOARD],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.wait, 30)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.stdin.close)
        return p

    def test_a_second_take_is_refused_at_once(self):
        path = os.path.join(self.dir, BOARD + '.session.mutex')
        with hil_lock.session_mutex(BOARD):
            ino = os.stat(path).st_ino
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o666)
            started = time.monotonic()
            with self.assertRaisesRegex(hil_lock.SessionBusy, re.escape(BOARD)):
                with hil_lock.session_mutex(BOARD):
                    self.fail('taken twice')
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(self.other().stdout.readline().startswith('busy'))
        p = self.other()
        self.assertEqual(p.stdout.readline().strip(), 'ready')
        with self.assertRaises(hil_lock.SessionBusy):
            with hil_lock.session_mutex(BOARD):
                pass
        p.stdin.close()
        p.wait(30)
        with hil_lock.session_mutex(BOARD):
            pass
        self.assertEqual(os.stat(path).st_ino, ino)        # kept: every taker locks one inode

    def test_released_on_an_exception(self):
        with self.assertRaises(ValueError):
            with hil_lock.session_mutex(BOARD):
                raise ValueError('boom')
        with hil_lock.session_mutex(BOARD):
            pass

    def test_an_interrupted_take_closes_its_fds_and_leaves_the_mutex_free(self):
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        real = fcntl.flock

        def flock(fd, op):
            signal.raise_signal(signal.SIGINT)
            return real(fd, op)
        with hil_lock.session_mutex(BOARD):     # the dir and the file exist: only this take's fds are counted
            pass
        fds = len(os.listdir('/proc/self/fd'))
        with mock.patch.object(hil_lock.fcntl, 'flock', flock), self.assertRaises(KeyboardInterrupt):
            with hil_lock.session_mutex(BOARD):
                self.fail('the body ran')
        self.assertEqual(len(os.listdir('/proc/self/fd')), fds)
        real_close = os.close

        def close(fd):                          # an interrupt as the lock dir's fd closes
            is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
            real_close(fd)
            if is_dir:
                signal.raise_signal(signal.SIGINT)
        with self.assertRaises(KeyboardInterrupt):
            with mock.patch.object(hil_lock.os, 'close', close), hil_lock.session_mutex(BOARD):
                pass
        self.assertEqual(len(os.listdir('/proc/self/fd')), fds)
        p = self.other()
        self.assertEqual(p.stdout.readline().strip(), 'ready')

    def test_an_interrupt_in_its_cleanup_still_frees_the_mutex(self):
        """A caller that catches the interrupt runs its next command under the hold, not SessionBusy."""
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        with hil_lock.session_mutex(BOARD):
            pass
        fds = len(os.listdir('/proc/self/fd'))
        real_close, real_process = os.close, hil_lock._process

        def close(fd):                          # an interrupt just before the mutex fd closes
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                signal.raise_signal(signal.SIGINT)
            real_close(fd)
        with self.assertRaises(KeyboardInterrupt):
            with mock.patch.object(hil_lock.os, 'close', close), hil_lock.session_mutex(BOARD):
                pass
        self.assertEqual(len(os.listdir('/proc/self/fd')), fds)
        with hil_lock.session_mutex(BOARD):
            pass
        interrupts = [KeyboardInterrupt()]

        def process():                          # an interrupt before the hold goes in
            if interrupts:
                raise interrupts.pop()
            return real_process()
        with self.assertRaises(KeyboardInterrupt):
            with mock.patch.object(hil_lock, '_process', process), hil_lock.session_mutex(BOARD):
                pass
        self.assertEqual(len(os.listdir('/proc/self/fd')), fds)
        with hil_lock.session_mutex(BOARD):
            pass

    def check_points(self):
        """{code: offsets} of hil_lock's own code and InterruptHold.rearm where CPython runs a pending signal's
        Python handler: just after a call returns, a backward jump, a frame's resume."""
        process = hil_lock._process()
        codes, todo = {}, [f.__code__ for f in vars(hil_lock).values() if isinstance(f, types.FunctionType)]
        todo += [inspect.unwrap(hil_lock.session_mutex).__code__, process.InterruptHold.rearm.__code__]
        while todo:
            code = todo.pop()
            if code in codes or code.co_filename not in (hil_lock.__file__, process.__file__):
                continue
            ins = list(dis.get_instructions(code))
            codes[code] = {b.offset for a, b in zip(ins, ins[1:]) if a.opname.startswith('CALL')
                           and a.opname != 'CALL_INTRINSIC_1'}
            codes[code] |= {i.offset for i in ins if i.opname in ('JUMP_BACKWARD', 'RESUME')}
            todo += [c for c in code.co_consts if isinstance(c, types.CodeType)]
        return codes

    def interrupt_every_take(self, sig, fires, body=lambda: None):
        """Take and drop the mutex once per injection plan, body() run under it, `sig` raised at the check points
        the plan names: fires(n) yields, per take, the 1-based indexes of the points where it is raised, ending when a
        take reaches none of them. Each take ends interrupted with no fd kept, the handlers back, and the mutex free
        here."""
        class Terminated(BaseException):
            pass

        def term(signum, frame):
            raise Terminated(signum)
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        self.addCleanup(signal.signal, signal.SIGTERM, signal.signal(signal.SIGTERM, term))
        mon, tool = sys.monitoring, sys.monitoring.DEBUGGER_ID
        if mon.get_tool(tool) is not None:
            self.skipTest('sys.monitoring debugger id in use')
        codes = self.check_points()
        with hil_lock.session_mutex(BOARD):     # the dir and the file exist: only a take's fds are counted
            pass
        fds = sorted(os.listdir('/proc/self/fd'))
        seen, plan = 0, None

        def at(code, offset):
            nonlocal seen
            if offset in codes.get(code, ()):
                seen += 1
                if plan(seen):
                    signal.raise_signal(sig)

        def take():
            nonlocal seen
            seen = 0
            for code in codes:
                mon.set_local_events(tool, code, mon.events.INSTRUCTION)
            try:
                with hil_lock.session_mutex(BOARD):
                    body()
            except (KeyboardInterrupt, Terminated):
                interrupted = True
            else:
                interrupted = False
            finally:
                for code in codes:
                    mon.set_local_events(tool, code, 0)
            return interrupted
        mon.use_tool_id(tool, 'session_mutex interrupts')
        takes = 0
        try:
            mon.register_callback(tool, mon.events.INSTRUCTION, at)
            for plan in fires():
                interrupted = take()
                plan.seen = seen
                if seen < plan.points[-1]:      # not every point reached: nothing to check
                    continue
                takes += 1
                with self.subTest(sig=sig, plan=plan.name):
                    self.assertTrue(interrupted)
                    self.assertEqual(sorted(os.listdir('/proc/self/fd')), fds)
                    self.assertEqual((signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)),
                                     (signal.default_int_handler, term))
                    with hil_lock.session_mutex(BOARD):     # reacquired in this process
                        pass
        finally:
            mon.register_callback(tool, mon.events.INSTRUCTION, None)
            mon.free_tool_id(tool)
        self.assertGreater(takes, 10)

    class Plan:
        """Raise at each of `points` and, with `storm`, at every point after the first; `seen`, set once taken, is how
        many points the take reached."""

        def __init__(self, points, storm=False):
            self.points, self.storm, self.name, self.seen = points, storm, (points, storm), 0

        def __call__(self, seen):
            return seen in self.points or self.storm and seen > self.points[0]

    def plans(self, storm=False, pairs=False):
        """Every single point (with `storm`, every point and all after it), or with `pairs` every ordered pair."""
        def fires():
            for n in itertools.count(1):
                plan = self.Plan([n], storm)
                yield plan
                if plan.seen < n:
                    return
                for m in itertools.count(n + 1) if pairs else ():
                    plan = self.Plan([n, m])
                    yield plan
                    if plan.seen < m:
                        break
        return fires

    def test_an_interrupt_at_any_check_point_frees_the_mutex(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.interrupt_every_take(sig, self.plans())

    def test_a_second_interrupt_in_its_cleanup_still_frees_the_mutex(self):
        """#537: a first interrupt before the cleanup and a second on its back-edge leaked both fds."""
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.interrupt_every_take(sig, self.plans(storm=True))

    def test_a_handler_the_body_installed_still_defers_in_its_cleanup(self):
        """A with block that installs its own handler (signal.default_int_handler here) replaces the deferring one:
        the cleanup installs it again before it lets go of an fd, though a first interrupt cuts that short and a
        second lands after an fd is popped (every ordered pair of check points)."""
        def body():
            signal.signal(signal.SIGINT, signal.default_int_handler)
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.interrupt_every_take(sig, self.plans(), body=body)
        self.interrupt_every_take(signal.SIGINT, self.plans(pairs=True), body=body)

    def test_a_helper_that_cannot_load_acquires_nothing(self):
        fds = sorted(os.listdir('/proc/self/fd'))
        for e in (ImportError('no hil_process'), OSError(errno.ENOENT, 'gone')):
            with self.subTest(e=e), mock.patch.object(hil_lock, '_process', side_effect=e), \
                    self.assertRaisesRegex(hil_lock.LockUnavailable, 'interrupt hold'):
                with hil_lock.session_mutex(BOARD):
                    self.fail('the body ran')
            self.assertEqual(sorted(os.listdir('/proc/self/fd')), fds)
            self.assertEqual(os.listdir(self.dir), [])
        with hil_lock.session_mutex(BOARD):
            pass

    def test_a_failed_close_closes_each_fd_once(self):
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))
        with hil_lock.session_mutex(BOARD):
            pass
        fds = sorted(os.listdir('/proc/self/fd'))
        real_close = os.close
        for body, raised in ((None, OSError), (ValueError('body'), OSError), (KeyboardInterrupt(), KeyboardInterrupt)):
            closed = []

            def close(fd):                      # the fd is freed, as Linux frees it whatever close returns
                closed.append(fd)
                real_close(fd)
                raise OSError(errno.EIO, 'close failed')
            with self.subTest(body=body), self.assertRaises(raised):
                with mock.patch.object(hil_lock.os, 'close', close), hil_lock.session_mutex(BOARD):
                    if body is not None:
                        raise body
            self.assertEqual(len(closed), 2)
            self.assertEqual(len(set(closed)), 2)
            self.assertEqual(sorted(os.listdir('/proc/self/fd')), fds)
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
            with hil_lock.session_mutex(BOARD):
                pass

    def test_never_a_board_lock(self):
        with hil_lock.session_mutex(BOARD):
            self.assertEqual(hil_lock.lock_names(), [])
            with mock.patch.object(sys, 'argv', ['hil_lock.py', 'release', '--all']), quiet() as (_, err), \
                    self.assertRaises(SystemExit) as done:
                hil_lock.main()
            self.assertEqual(done.exception.code, 2)
            self.assertIn('no boards given', err.getvalue())
        self.assertEqual(os.listdir(self.dir), [BOARD + '.session.mutex'])

    def test_an_unsafe_file_or_name_is_refused(self):
        os.symlink('/dev/null', os.path.join(self.dir, BOARD + '.session.mutex'))
        with self.assertRaises(hil_lock.LockUnavailable):
            with hil_lock.session_mutex(BOARD):
                pass
        with self.assertRaises(OSError):
            with hil_lock.session_mutex('../x'):
                pass


class Pending(LockDir):
    """PendingSessions: a board's pending-session record beside its lock, read, extended and
    cleared under its own mutex, replaced atomically; it reads TinyUF2's existing marks
    (<lock>.tinyuf2-openocd-pending.json) unchanged. Whether a session ended stays the caller's."""

    KIND = 'tinyuf2-openocd'

    def setUp(self):
        super().setUp()
        self.mark = hil_lock.PendingSessions(BOARD, self.KIND)

    def file(self, suffix=''):
        return Path(self.dir, f'{BOARD}.{self.KIND}-pending.json{suffix}')

    @staticmethod
    def sessions(*names):
        return [{'cmd': 'openocd', 'receipt': f'/run/{n}/receipt.json', 'pid': 1, 'start': 2} for n in names]

    def test_reads_and_writes_tinyuf2_marks_unchanged(self):
        old, new = self.sessions('a'), self.sessions('b')
        with open(self.file('.mutex'), 'w'):            # TinyUF2 made the mutex first
            pass
        self.file().write_text(json.dumps({'sessions': old}, indent=1))     # its write_mark
        logged = {'mark': str(self.file()), 'sessions': old, 'notEnded': [], 'note': 'n', 'hold': {}, 'at': 'x'}
        self.file('.cleared.jsonl').write_text(json.dumps(logged) + '\nnot json\n')
        self.assertEqual((os.fspath(self.mark), str(self.mark)), (str(self.file()), str(self.file())))
        self.assertEqual(self.mark.read(), old)
        self.assertEqual(self.mark.cleared(), [logged])
        self.assertEqual(self.mark.add(new + old), old + new)
        self.assertEqual(self.file().read_text(), json.dumps({'sessions': old + new}, indent=1))
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(p.name for p in (
            self.file(), self.file('.mutex'), self.file('.cleared.jsonl'))))
        for name in (f'{BOARD}.lock', f'{BOARD}.takeover'):
            self.assertNotIn(name, os.listdir(self.dir))
        self.assertEqual((hil_lock.lock_names(), hil_lock.journal_names()), ([], []))

    def test_modes_ignore_the_umask(self):
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        self.mark.add(self.sessions('a'))
        self.mark.clear(lambda e: False, note='reviewed')
        self.mark.add(self.sessions('b'))
        modes = {p.name: stat.S_IMODE(p.stat().st_mode) for p in Path(self.dir).iterdir()}
        self.assertEqual(modes, {self.file().name: 0o644, self.file('.mutex').name: 0o666,
                                 self.file('.cleared.jsonl').name: 0o666})

    def test_an_unreadable_record_is_kept_and_refuses_until_a_reviewed_clear(self):
        for data in (b'{', b'[]', b'{"sessions": "x"}', b'{"sessions": [1]}', b'{"sessions": [{"pid": 1}]}',
                     b'\xff'):
            with self.subTest(data=data):
                self.file().write_bytes(data)
                self.assertIsNone(self.mark.read())
                with self.assertRaisesRegex(hil_lock.PendingRefused, 'unreadable: kept'):
                    self.mark.add(self.sessions('a'))
                with self.assertRaisesRegex(hil_lock.PendingRefused, 'unreadable: a session may still be pending'):
                    self.mark.clear(lambda e: True)
                self.assertEqual(self.file().read_bytes(), data)
                cleared = self.mark.clear(lambda e: True, note='reviewed', hold={'pid': 7})
                self.assertFalse(self.file().exists())
                self.assertEqual((cleared['sessions'], cleared['unreadable'], cleared['hold']),
                                 (None, data.decode(errors='replace'), {'pid': 7}))
                self.assertEqual(self.mark.cleared()[-1]['unreadable'], data.decode(errors='replace'))

    def test_a_clear_is_refused_while_a_session_is_not_ended(self):
        a, b = self.sessions('a', 'b')
        self.mark.add([a, b])
        before = self.file().read_bytes()

        def only_a(e):
            if e is not a and e['receipt'] == b['receipt']:
                raise RuntimeError('receipt unreadable')
            return e['receipt'] == a['receipt']
        for ended in (only_a, lambda e: 'yes'):
            with self.subTest(ended=ended):
                with self.assertRaisesRegex(hil_lock.PendingRefused, 'not ended'):
                    self.mark.clear(ended)
                self.assertEqual(self.file().read_bytes(), before)
        self.assertFalse(self.file('.cleared.jsonl').exists())
        self.assertEqual(self.mark.clear(lambda e: True), {'mark': str(self.file()), 'sessions': [a, b],
                                                           'notEnded': []})
        self.assertFalse(self.file().exists())
        self.assertEqual(self.mark.clear(lambda e: False), {'mark': str(self.file()), 'sessions': [],
                                                            'notEnded': []})
        self.mark.add([a, b])
        cleared = self.mark.clear(only_a, note='ended by hand', hold={'pid': 7})
        self.assertEqual((cleared['notEnded'], cleared['note']), ([b['receipt']], 'ended by hand'))
        logged = self.mark.cleared()
        self.assertEqual(len(logged), 1)
        self.assertEqual({k: v for k, v in logged[0].items() if k != 'at'}, cleared)
        self.assertFalse(self.file().exists())

    def test_a_failed_append_leaves_no_torn_entry_and_loses_none(self):
        a = self.sessions('a')[0]
        self.mark.add([a])
        self.mark.clear(lambda e: False, note='first')
        self.mark.add([a])
        real, calls = os.write, []

        def short_then_full(fd, data):
            calls.append(1)
            if len(calls) == 1:
                return real(fd, data[:10])
            raise OSError(28, 'No space left on device')
        with mock.patch.object(hil_lock.os, 'write', short_then_full), self.assertRaises(OSError):
            self.mark.clear(lambda e: False, note='second')
        self.assertTrue(self.file().exists())
        self.assertFalse(self.file('.cleared.jsonl').read_bytes().endswith(b'\n'))
        self.assertEqual([e['note'] for e in self.mark.cleared()], ['first'])
        self.mark.clear(lambda e: False, note='retry')
        self.assertFalse(self.file().exists())
        self.assertEqual([e['note'] for e in self.mark.cleared()], ['first', 'retry'])
        self.assertEqual(len(self.file('.cleared.jsonl').read_bytes().splitlines()), 2)

    def test_the_log_is_durable_in_its_dir_before_the_record_goes(self):
        self.mark.add(self.sessions('a'))
        events, fsync, unlink = [], os.fsync, os.unlink

        def logged_fsync(fd):
            events.append('dir' if stat.S_ISDIR(os.fstat(fd).st_mode) else 'file')
            return fsync(fd)

        def logged_unlink(name, *a, **k):
            events.append(f'unlink {name}')
            return unlink(name, *a, **k)
        with mock.patch.object(hil_lock.os, 'fsync', logged_fsync), \
                mock.patch.object(hil_lock.os, 'unlink', logged_unlink):
            self.mark.clear(lambda e: False, note='reviewed')
        self.assertEqual(events, ['file', 'dir', f'unlink {self.file().name}'])

    def test_a_bounded_wait_on_a_held_mutex_times_out_and_keeps_the_record(self):
        a = self.sessions('a')[0]
        self.mark.add([a])
        before = self.file().read_bytes()
        with open(self.file('.mutex'), 'r+') as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            for call in (lambda: self.mark.read(wait=0.2), lambda: self.mark.withdraw(a['receipt'], wait=0)):
                t0 = time.monotonic()
                with self.assertRaisesRegex(TimeoutError, r'\.mutex held past'):
                    call()
                self.assertLess(time.monotonic() - t0, 2)
        self.assertEqual(self.file().read_bytes(), before)
        self.assertEqual(self.mark.read(wait=0), [a])
        self.assertEqual(self.mark.withdraw(a['receipt'], wait=0.2), [])
        self.assertFalse(self.file().exists())

    def test_a_malformed_session_is_refused_before_anything_is_touched(self):
        for sessions in ([{'pid': 1}], [{'receipt': 3}], ['x']):
            with self.subTest(sessions=sessions), self.assertRaises(ValueError):
                self.mark.add(sessions)
        self.assertEqual(os.listdir(self.dir), [])
        with self.assertRaises(OSError):
            hil_lock.PendingSessions('../x', self.KIND)

    def test_concurrent_updates_lose_nothing(self):
        def writer(n):
            def body():
                for i in range(10):
                    self.mark.add(self.sessions(f'{n}-{i}'))
            return body
        pids = []
        for n in range(8):
            pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    writer(n)()
                    code = 0
                finally:
                    os._exit(code)
            pids.append(pid)
        self.assertEqual([os.waitstatus_to_exitcode(os.waitpid(p, 0)[1]) for p in pids], [0] * 8)
        got = [e['receipt'] for e in self.mark.read()]
        self.assertEqual(sorted(got), sorted(f'/run/{n}-{i}/receipt.json' for n in range(8) for i in range(10)))
        self.assertEqual([f for f in os.listdir(self.dir) if f.startswith('.')], [])

    def interrupted(self, action):
        """For each k, a child running action() killed right before its k-th call that can persist
        or remove anything; yields after each, until one completes."""
        names = ('open', 'fchmod', 'pwrite', 'write', 'fsync', 'close', 'rename', 'unlink')
        for k in range(1, 60):
            pid = os.fork()
            if pid == 0:
                try:
                    calls = []

                    def counted(real):
                        def call(*a, **kw):
                            calls.append(1)
                            if len(calls) == k:
                                os._exit(9)
                            return real(*a, **kw)
                        return call
                    for name in names:
                        setattr(os, name, counted(getattr(os, name)))
                    action()
                    os._exit(0)
                finally:
                    os._exit(1)
            code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
            self.assertIn(code, (0, 9))
            yield code
            if code == 0:
                return
        self.fail('never completed')

    def reset(self, *sessions):
        for f in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, f))
        self.mark.add(sessions)

    def test_an_interrupted_add_leaves_the_old_record_or_the_new_one(self):
        a, b = self.sessions('a', 'b')
        seen = set()
        self.reset(a)
        for code in self.interrupted(lambda: self.mark.add([b])):
            got = self.mark.read()
            self.assertIn(got, ([a], [a, b]))
            seen.add(len(got))
            self.assertEqual(self.mark.add([b]), [a, b])     # the next writer is never stuck
            self.reset(a)
        self.assertEqual(seen, {1, 2})

    def test_an_interrupted_reviewed_clear_never_removes_the_record_before_its_note_is_logged(self):
        a = self.sessions('a')[0]
        seen = set()
        self.reset(a)
        for code in self.interrupted(lambda: self.mark.clear(lambda e: False, note='reviewed')):
            logged = [e for e in self.mark.cleared() if e.get('note') == 'reviewed']
            present = self.file().exists()
            self.assertTrue(present or logged, 'removed without its note')
            seen.add((present, bool(logged)))
            if present:
                self.assertEqual(self.mark.read(), [a])
            self.reset(a)
        self.assertIn((True, False), seen)
        self.assertIn((False, True), seen)

    def test_another_os_user_reads_the_record_and_can_neither_replace_nor_remove_it(self):
        if os.geteuid() == 0:
            argv = [sys.executable]
        elif shutil.which('sudo') and subprocess.run(['sudo', '-n', 'true'], capture_output=True).returncode == 0:
            argv = ['sudo', '-n', sys.executable]
        else:
            self.skipTest('needs root, or sudo -n, to act as another OS user')
        shared = tempfile.mkdtemp(prefix='hil-lock-pending-', dir='/tmp')
        root = argv[:-1]                    # [] as root, else sudo -n
        self.addCleanup(subprocess.run, [*root, 'rm', '-rf', shared])
        os.chmod(shared, 0o1777)
        subprocess.run([*root, 'chown', '0:0', shared], check=True)    # as the host step makes it: root's
        self.patch(hil_lock, 'BOARD_LOCK_DIR', shared)
        ours = hil_lock.PendingSessions(BOARD, 'selftest')
        ours.add([{'receipt': 'ours'}])
        before = Path(ours.path).read_bytes()
        r = subprocess.run([*argv, '-B', '-I', '-c', NO_BYTECODE + PENDING_AS, str(SCRIPT), shared, BOARD, '65534'],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        assert_no_root_cache(self)
        out = json.loads(r.stdout)
        self.assertEqual(out['read'], ['ok', [{'receipt': 'ours'}]])
        self.assertEqual((out['add'][0], out['clear'][0]), ('PermissionError', 'PermissionError'))
        self.assertEqual(out['own'], ['ok', [{'receipt': 'theirs'}]])
        self.assertEqual(Path(ours.path).read_bytes(), before)
        theirs = hil_lock.PendingSessions(BOARD + '-theirs', 'selftest')
        self.assertEqual(theirs.read(), [{'receipt': 'theirs'}])
        if os.geteuid() != 0:
            with self.assertRaises(PermissionError):
                theirs.add([{'receipt': 'ours'}])
            with self.assertRaises(PermissionError):
                theirs.clear(lambda e: True)
            self.assertEqual(theirs.read(), [{'receipt': 'theirs'}])
        self.assertEqual([f for f in os.listdir(shared) if f.startswith('.')], [])


class RechecksAs(LockDir):
    """_rechecks_as's child, here under our own ids: signalled and reaped only through its pidfd,
    its fds never leaked, and the whole recheck bounded by RELEASE_WAIT."""

    def setUp(self):
        super().setUp()
        self.ids = (os.geteuid(), os.getegid(), os.getgroups())
        if os.geteuid() != 0:
            self.patch(os, 'setgroups', lambda groups: None)    # needs CAP_SETGID even for our own groups
        self.receipt, self.done = make_receipt(self, Path(self.dir, 'state'))
        self.process = hil_lock._process()
        self.kill = os.kill
        self.patch(os, 'kill', lambda *a: self.fail('signalled by a bare pid'))

    def test_the_child_rechecks_and_is_reaped_through_its_pidfd(self):
        self.assertEqual(hil_lock._rechecks_as(self.ids, [self.receipt]), ['pending'])
        self.done()
        self.assertEqual(hil_lock._rechecks_as(self.ids, [self.receipt]), ['done'])

    def test_an_ignored_sigchld_reaps_it_first(self):
        real = self.process._Reports

        class Slow(real):
            def next(self, deadline):
                msg = super().next(deadline)
                _sleep(0.3)               # the kernel reaps the exited child meanwhile
                return msg
        self.patch(self.process, '_Reports', Slow)
        old = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGCHLD, old)
        self.done()
        self.assertEqual(hil_lock._rechecks_as(self.ids, [self.receipt]), ['done'])

    def test_a_fork_failure_leaks_no_descriptor(self):
        def fork():
            raise BlockingIOError(11, 'Resource temporarily unavailable')
        self.patch(os, 'fork', fork)
        before = sorted(os.listdir('/proc/self/fd'))
        states = hil_lock._rechecks_as(self.ids, [self.receipt])
        self.assertEqual(sorted(os.listdir('/proc/self/fd')), before)
        self.assertRegex(states[0], r'^unknown \(not rechecked as uid \d+: BlockingIOError\(11')

    def test_an_interrupt_after_a_close_closes_nothing_twice_and_still_reaps(self):
        pipes, pids, me = [], [], os.getpid()
        real_pipe, real_close, real_pidfd_open = os.pipe, os.close, os.pidfd_open
        self.patch(os, 'pipe', lambda: (pipes.append(real_pipe()), pipes[-1])[1])
        self.patch(os, 'pidfd_open', lambda pid, *a: (pids.append(pid), real_pidfd_open(pid, *a))[1])

        def close(fd):
            real_close(fd)
            if os.getpid() == me and pipes and fd == pipes[0][1] and not hasattr(close, 'fired'):
                close.fired = True        # right after the report writer is closed
                raise KeyboardInterrupt
        self.patch(os, 'close', close)
        before = sorted(os.listdir('/proc/self/fd'))
        with self.assertRaises(KeyboardInterrupt):
            hil_lock._rechecks_as(self.ids, [self.receipt])
        self.assertEqual(sorted(os.listdir('/proc/self/fd')), before)
        with self.assertRaises(ChildProcessError):      # reaped through its pidfd
            os.waitpid(pids[0], os.WNOHANG)

    def test_a_child_that_never_exits_is_abandoned_within_the_bound(self):
        pids, real = [], os.pidfd_open
        self.patch(os, 'pidfd_open', lambda pid, *a: (pids.append(pid), real(pid, *a))[1])
        self.patch(hil_lock, '_rechecks', lambda receipts: _sleep(60))           # in the child
        self.patch(hil_lock.signal, 'pidfd_send_signal', lambda fd, sig: None)   # as a D-state wait ignores SIGKILL
        self.patch(hil_lock, 'RELEASE_WAIT', 0.5)
        t = time.monotonic()
        states = hil_lock._rechecks_as(self.ids, [self.receipt])
        self.assertLess(time.monotonic() - t, 2)
        self.assertEqual(states, [f'unknown (the recheck child as uid {os.geteuid()} did not exit within 0.5s; '
                                  f'abandoned)'])
        self.assertEqual(len(pids), 1)
        self.kill(pids[0], signal.SIGKILL)
        os.waitpid(pids[0], 0)


# Run as root by CrossUserRelease: release_token of argv[3] with hil_lock argv[1] over lock dir argv[2].
RELEASE_AS_ROOT = r'''
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location('agentrc_hil_lock', sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.BOARD_LOCK_DIR = sys.argv[2]
try:
    print(json.dumps(['released', m.release_token(sys.argv[3])]))
except m.ReleaseRefused as e:
    print(json.dumps(['refused', str(e)]))
'''


class CrossUserRelease(LockDir):
    """Root releasing another user's receipt-backed cleanup holder (an older helper's) rechecks the
    receipts as that holder: hil_process.recheck trusts only files of the evaluating euid. As
    root the holder is uid 65534; otherwise root is `sudo -n`, skipped without it."""

    NOBODY = 65534

    def setUp(self):
        super().setUp()
        if os.geteuid() == 0:
            self.holder_uid = self.NOBODY
        elif shutil.which('sudo') and subprocess.run(['sudo', '-n', 'true'], capture_output=True).returncode == 0:
            self.holder_uid = None
        else:
            self.skipTest('needs root, or sudo -n, to release as another OS user')
        shared = tempfile.mkdtemp(prefix='hil-lock-release-', dir='/tmp')
        self.addCleanup(shutil.rmtree, shared)
        os.chmod(shared, 0o1777)              # root's _open_dir refuses another user's dir unless sticky
        self.patch(hil_lock, 'BOARD_LOCK_DIR', shared)
        self.states = Path(shared if self.holder_uid else self.dir)
        hil_lock._process()                   # loaded here: a holder dropped to 65534 may not read it

    def release_as_root(self, token) -> list:
        if os.geteuid() == 0:
            try:
                return json.loads(json.dumps(['released', hil_lock.release_token(token)]))
            except hil_lock.ReleaseRefused as e:
                return ['refused', str(e)]
        r = subprocess.run(['sudo', '-n', sys.executable, '-B', '-I', '-c', NO_BYTECODE + RELEASE_AS_ROOT, str(SCRIPT),
                            hil_lock.BOARD_LOCK_DIR, token], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        assert_no_root_cache(self)
        return json.loads(r.stdout)

    def test_root_rechecks_the_receipts_as_the_holder(self):
        receipt, done = make_receipt(self, self.states / 'state', self.holder_uid)
        token, pid = start_legacy_holder(self, [BOARD], self.holder_uid, receipts=[receipt])
        verdict, why = self.release_as_root(token)
        self.assertEqual(verdict, 'refused')
        self.assertRegex(why, r'not proven ended: receipt t \(supervisor pid 4242\) pending$')
        done()
        self.assertEqual(self.release_as_root(token), ['released', [pid, [BOARD]]])
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 0)
        self.assertEqual(hil_lock.record_state(BOARD)[0], 'empty')


class UnreadableRecords(LockDir):
    def test_a_free_board_with_an_unreadable_record_is_logged_cleared_and_the_next_one_processed(self):
        later = BOARD + '-2'
        Path(hil_lock.lock_path(BOARD)).write_bytes(b'\xff\xfe{"pid"')
        Path(hil_lock.lock_path(later)).write_text(json.dumps({'pid': 999999999, 'reason': 'gone'}))
        with quiet() as (out, _):
            hil_lock.cmd_status()
        self.assertIn(f'{BOARD}: unreadable record', out.getvalue())
        with quiet():
            self.assertEqual(hil_lock.cmd_release([BOARD, later]), 0)
        self.assertEqual(hil_lock.record_state(BOARD)[0], 'empty')
        self.assertIsNone(hil_lock.read_record(later))
        self.assertIn('{"pid"', latest_failure(hil_lock, BOARD)['task']['unreadable'])
        self.assertIsNotNone(self.acquire())

    def test_a_holder_that_leaves_an_unreadable_record_fails_the_release(self):
        with quiet():
            self.assertEqual(hil_lock.cmd_hold([BOARD], 'selftest hold'), 0)
        pid = hil_lock.read_record(BOARD)['pid']
        self.addCleanup(kill_quietly, pid)

        def garble(fd, sig):                       # stands in for a holder whose cleanup went wrong
            Path(hil_lock.lock_path(BOARD)).write_bytes(b'\xff')
        self.patch(hil_lock.signal, 'pidfd_send_signal', garble)
        self.patch(hil_lock, 'RELEASE_WAIT', 0.1)
        with quiet() as (_, err):
            self.assertEqual(hil_lock.cmd_release([BOARD]), 1)
        self.assertIn('not released', err.getvalue())

    def test_a_record_left_unreadable_is_not_a_completed_release(self):
        self.patch(hil_lock.time, 'sleep', lambda s: None)
        Path(hil_lock.lock_path(BOARD)).write_bytes(b'\xff')
        self.assertEqual(hil_lock._wait_cleared([BOARD], 999999999, None, time.monotonic()), [BOARD])

    def test_a_holder_still_on_its_flock_is_not_a_completed_release(self):
        self.patch(hil_lock.time, 'sleep', lambda s: None)
        fh = hil_lock.flock_nb(BOARD)               # records cleared, flock not yet dropped
        me = (os.getpid(), hil_lock.proc_start(os.getpid()))
        self.assertEqual(hil_lock._wait_cleared([BOARD], *me, time.monotonic()), [BOARD])
        fh.close()
        self.assertEqual(hil_lock._wait_cleared([BOARD], *me, time.monotonic()), [])

    def test_an_exited_holder_not_yet_reaped_has_dropped_its_flock(self):
        self.patch(hil_lock.time, 'sleep', lambda s: None)
        pid = os.fork()
        if pid == 0:
            try:
                fh = hil_lock.flock_nb(BOARD)      # kept open: only the kernel's exit drops it
                os._exit(0 if fh else 1)
            finally:
                os._exit(1)
        self.addCleanup(os.waitpid, pid, 0)
        start = hil_lock.proc_start(pid)
        deadline = time.monotonic() + 5
        while not hil_lock._exited(pid, start) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(hil_lock._wait_cleared([BOARD], pid, start, time.monotonic()), [])

    def test_a_thread_set_that_changes_during_the_scan_is_not_an_exit(self):
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        self.addCleanup(os.waitpid, pid, 0)
        start = hil_lock.proc_start(pid)
        deadline = time.monotonic() + 5
        while not hil_lock._exited(pid, start) and time.monotonic() < deadline:
            time.sleep(0.01)
        real, scans = os.listdir, []

        def listdir(path):                      # a worker appears between the two scans
            got = real(path)
            if path == f'/proc/{pid}/task':
                scans.append(1)
                return got + ['999999999'] if len(scans) > 1 else got
            return got
        self.patch(hil_lock.os, 'listdir', listdir)
        self.assertFalse(hil_lock._exited(pid, start))


class HolderFields(LockDir):
    def test_a_token_holder_without_its_start_or_with_a_bad_set_is_refused(self):
        self.assertEqual(set(hil_lock.holder_fields('t', [BOARD])), {'token', 'start', 'locks'})
        for locks in ([], [BOARD, BOARD], ['a/b']):
            with self.subTest(locks=locks), self.assertRaises((ValueError, OSError)):
                hil_lock.holder_fields('t', locks)
        self.patch(hil_lock, 'proc_start', lambda pid: None)
        with self.assertRaisesRegex(OSError, 'start time unreadable'):
            hil_lock.holder_fields('t', [BOARD])

    def test_a_comm_cut_mid_character_still_gives_the_start_and_the_thread_states(self):
        stat = cut_comm_stat(4242, state='Z', start=777)
        files = {'/proc/4242/stat': stat, '/proc/4242/task/4242/stat': stat}
        self.patch(hil_lock.os, 'listdir', lambda path: ['4242'])
        with mock.patch.object(hil_lock, 'open', proc_open(files), create=True):
            self.assertEqual(hil_lock.proc_start(4242), '777')
            self.assertTrue(hil_lock._exited(4242, '777'))

    def test_a_holder_whose_comm_is_cut_mid_character_still_has_its_ids(self):
        status = (b'Name:\t' + CUT_NAME.encode()[:15] + b'\nUid:\t1000\t1000\t1000\t1000\n'
                  b'Gid:\t1001\t1001\t1001\t1001\nGroups:\t4 20 \n')
        files = {'/proc/4242/status': status, '/proc/4242/stat': cut_comm_stat(4242, start=777)}
        self.patch(hil_lock.os, 'geteuid', lambda: 0)
        with mock.patch.object(hil_lock, 'open', proc_open(files), create=True):
            self.assertEqual(hil_lock._holder_ids(4242, '777'), (1000, 1001, [4, 20]))


class Cheap(LockDir):
    def test_release_waits_only_after_a_signal_and_status_reads_each_record_once(self):
        slept = []
        self.patch(hil_lock.time, 'sleep', slept.append)
        Path(hil_lock.lock_path(BOARD)).write_text(json.dumps({'pid': 999999999, 'reason': 'gone'}))
        with quiet():
            self.assertEqual(hil_lock.cmd_release([BOARD]), 0)
        self.assertEqual(slept, [])
        self.holder(self.record(reason='selftest'))
        reads = []
        real = hil_lock._read_file
        self.patch(hil_lock, '_read_file', lambda b, suffix: (reads.append((b, suffix)), real(b, suffix))[1])
        with quiet() as (out, _):
            hil_lock.cmd_status()
        self.assertEqual(reads.count((BOARD, '.lock')), 1)
        self.assertIn('selftest', out.getvalue())


class Cli(unittest.TestCase):
    def test_hold_takes_named_boards_only(self):
        r = subprocess.run([sys.executable, str(SCRIPT), 'hold', '--all', '--reason', 'x'],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_a_token_release_takes_no_boards_and_a_takeover_is_gone(self):
        for argv in (['release', '--token', 't', 'b'], ['release', '--token', 't', '--all'],
                     ['hold', '--take-over', 'c', '--reason', 'x'], ['hold', '--reason', 'x']):
            with self.subTest(argv=argv):
                r = subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True, text=True)
                self.assertEqual(r.returncode, 2, r.stderr)
                if '--take-over' in argv:
                    self.assertIn('--take-over is gone (agentrc#464)', r.stderr)


if __name__ == '__main__':
    unittest.main()
