"""trim_runs.py against real attempt trees made by hil_remote_core's own rig program, with real locks and processes."""
import os
import unittest

if os.name == 'nt':
    raise unittest.SkipTest('the HIL farm setup runs on Debian: fcntl, /proc')

import contextlib
import fcntl
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


T = load('trim_runs_under_test', 'skills/hil-farm-setup/scripts/trim_runs.py')
core = load('trim_runs_core', 'skills/hil/scripts/hil_remote_core.py')
OLD = time.time() - 40 * 86400
GOES = ['agentrc/skills/x.py', 'src/main.c', 'src/lib/cmsis.pack', 'bundles/a.bundle', 'test/hil/run.py',
        'build/hil/a.elf', 'build/hil/a.ino.bin', 'out/readback.bin', 'hil-run/fw.uf2', 'top.hex']
STAYS = ['src/hil.log', 'bundles/board.build.json', 'agentrc/manifest.json', 'test/notes.md', 'build/hil/b/hil.log',
         'build/hil/b/console.log', 'out/report.xml', 'hil-run/hil_report.json', 'never/seen.dat', 'result.json',
         '.attempt/stdout.log', '.attempt/odd.bin']


class TrimCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = self.tmp / 'hil-remote'
        self.root.mkdir()
        # this PC's own processes can hide their cwd: only those a test adds are seen
        self.proc = self.tmp / 'proc'
        self.proc.mkdir()
        p = mock.patch.object(T, 'PROC', self.proc)
        p.start()
        self.addCleanup(p.stop)

    def rig(self, *args):
        return subprocess.run([sys.executable, '-c', core.RIG_PY, *map(str, args)], capture_output=True, text=True,
                              timeout=60)

    def attempt(self, name='proj/a1', files=(*GOES, *STAYS), age=OLD):
        d = self.root / name
        self.rig('create', d.parent, d.name, 'tok').check_returncode()
        for f in files:
            p = d / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text('x' * 5000)
        self.age(d, age)
        return d

    def age(self, d, when):
        for p in d.rglob('*'):
            os.utime(p, (when, when), follow_symlinks=False)

    def files(self, d):
        return sorted(p.relative_to(d).as_posix() for p in d.rglob('*') if p.is_symlink() or not p.is_dir())

    def run_trim(self, delete=True):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            rc = T.main([str(self.root), *(['--delete'] if delete else [])])
        return rc, out.getvalue(), err.getvalue()

    def assert_whole(self, d, *said, rc=0):
        before = self.files(d)
        got, out, err = self.run_trim()
        self.assertEqual(got, rc, out + err)
        for s in said:
            self.assertIn(s, out + err)
        self.assertEqual(self.files(d), before)

    def see(self, pid):
        (self.proc / str(pid)).symlink_to(f'/proc/{pid}')

    def fake_process(self, pid, comm='x', argv=b'x\0'):
        p = self.proc / str(pid)
        p.mkdir()
        (p / 'comm').write_text(comm + '\n')
        (p / 'cmdline').write_bytes(argv)
        (p / 'status').write_text(f'Name:\t{comm}\nUid:\t{os.getuid()}\t0\t0\t0\n')
        (p / 'cwd').symlink_to('/')
        return p


class TestRule(TrimCase):
    def test_drops_inputs_and_firmware_and_keeps_the_rest(self):
        d = self.attempt()
        rc, out, _ = self.run_trim()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.files(d), sorted([*STAYS, '.hil-remote-run', '.attempt/launch.claim']))
        self.assertIn(f'trim  proj/a1: {len(GOES)} files', out)
        self.assertFalse((d / 'src/lib').exists())   # emptied
        self.assertTrue((self.root / 'proj/a1.lease').is_file())

    def test_a_dry_run_lists_and_changes_nothing(self):
        d = self.attempt()
        before = self.files(d)
        rc, out, _ = self.run_trim(delete=False)
        self.assertEqual((rc, self.files(d)), (0, before))
        self.assertIn(f'would trim  proj/a1: {len(GOES)} files', out)

    def test_a_link_is_never_followed(self):
        outside = self.tmp / 'outside'
        outside.mkdir()
        (outside / 'keep.elf').touch()
        d = self.attempt(files=['build/a.elf'])
        (d / 'src').mkdir()
        (d / 'src/dir').symlink_to(outside)
        (d / 'build/dir').symlink_to(outside)
        self.age(d, OLD)
        self.assertEqual(self.run_trim()[0], 0)
        self.assertTrue((outside / 'keep.elf').exists())
        self.assertEqual(self.files(d), ['.attempt/launch.claim', '.hil-remote-run', 'build/dir'])

    def test_only_attempts_are_touched(self):
        for name in ('one-off', 'proj/no-lease', 'proj/no-token'):
            (self.root / name).mkdir(parents=True)
            (self.root / name / 'a.elf').touch()
        (self.root / 'proj/no-token.lease').touch()
        self.age(self.root, OLD)
        rc, out, _ = self.run_trim()
        self.assertEqual(rc, 0)
        self.assertIn('trimmed 0 attempts', out)
        self.assertEqual(len(list(self.root.rglob('a.elf'))), 3)

    def test_a_token_or_a_lock_that_is_no_regular_file(self):
        token, lease, driver = (self.attempt(f'proj/{n}') for n in ('a1', 'a2', 'a3'))
        for p, make in ((token / '.hil-remote-run', Path.mkdir), (Path(f'{lease}.lease'), os.mkfifo),
                        (driver / '.attempt/driver.lock', os.mkfifo)):
            p.unlink(missing_ok=True)
            make(p)
            os.utime(p, (OLD, OLD))
        before = self.files(self.root)
        rc, out, err = self.run_trim()
        self.assertEqual((rc, out.count('is no regular file'), self.files(self.root)), (0, 3, before), out + err)

    def test_a_missing_root_is_nothing_to_do(self):
        self.root.rmdir()
        self.assertEqual(self.run_trim()[0], 0)


class TestAge(TrimCase):
    def test_the_newest_file_decides(self):
        d = self.attempt(age=time.time() - 29 * 86400)
        self.assert_whole(d, '1 recent')
        self.age(d, time.time() - 31 * 86400)
        (d / 'build/hil/b/hil.log').write_text('new')
        self.assert_whole(d, '1 recent')

    def test_old_sources_staged_today_are_recent_by_the_token(self):
        d = self.attempt()
        os.utime(d / '.hil-remote-run')
        self.assert_whole(d, '1 recent')

    def test_a_trimmed_attempt_is_not_reported_again(self):
        self.attempt()
        self.run_trim()
        self.assertIn('trimmed 0 attempts', self.run_trim()[1])

    def test_a_trim_that_failed_half_way_is_finished_by_the_next(self):
        d = self.attempt()
        real, calls = os.unlink, []

        def unlink(*a, **kw):
            calls.append(a)
            if len(calls) == 3:
                raise OSError('disk')
            return real(*a, **kw)
        with mock.patch.object(T.os, 'unlink', unlink):
            rc, _, err = self.run_trim()
        self.assertEqual(rc, 1)
        self.assertIn('FAIL  proj/a1: disk', err)
        self.assertEqual(self.run_trim()[0], 0)
        self.assertEqual(self.files(d), sorted([*STAYS, '.hil-remote-run', '.attempt/launch.claim']))


class TestInUse(TrimCase):
    def test_a_held_lease_or_driver_lock(self):
        d = self.attempt()
        (d / '.attempt/driver.lock').touch()
        self.age(d, OLD)
        for lock, mode in ((Path(f'{d}.lease'), fcntl.LOCK_SH), (d / '.attempt/driver.lock', fcntl.LOCK_EX)):
            with self.subTest(lock=lock.name), open(lock) as f:
                fcntl.flock(f, mode)
                self.assert_whole(d, f'skip  proj/a1: {lock.name} is held')

    def test_the_real_holder_of_an_open_manual_session(self):
        d = self.attempt()
        locks = self.tmp / 'locks'
        locks.mkdir()
        script = ('import sys, importlib.util as u\n'
                  's = u.spec_from_file_location("hl", sys.argv[1]); m = u.module_from_spec(s); sys.modules["hl"] = m\n'
                  's.loader.exec_module(m); m.BOARD_LOCK_DIR = sys.argv[2]\n'
                  'm.exec_fresh("agentrc_hil_lock", sys.argv[1], "_fresh_holder", '
                  '[sys.argv[2], ["b1"], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])], '
                  '(int(sys.argv[4]), int(sys.argv[5])))\n')
        r, w = os.pipe()
        ar, aw = os.pipe()
        hil_lock = ROOT / 'skills/hil/scripts/hil_lock.py'
        holder = subprocess.Popen([sys.executable, '-c', script, str(hil_lock), str(locks),
                                   f'arduino-hil session {d} 0123456789abcdef', str(w), str(ar)], pass_fds=(w, ar),
                                  cwd='/', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        for fd in (w, ar):
            os.close(fd)
        self.addCleanup(os.close, aw)
        self.addCleanup(os.close, r)
        self.assertTrue(os.read(r, 100))   # it reports once it holds, after its re-exec
        self.assertIn(b'_fresh_holder', Path(f'/proc/{holder.pid}/cmdline').read_bytes())
        self.see(holder.pid)
        self.assert_whole(d, f'skip  proj/a1: in use by {holder.pid} (')

    def test_a_process_working_in_it(self):
        d = self.attempt()
        p = subprocess.Popen(['sleep', '60'], cwd=d / 'build')
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.see(p.pid)
        self.assert_whole(d, f'in use by {p.pid} (sleep)')

    def test_an_argument_must_name_this_attempt(self):
        d = self.attempt()
        self.fake_process(7, argv=f'x\0{d}2/a\0{d}.lease\0{d}-b\0'.encode())
        self.assertIn('trimmed 1 attempts', self.run_trim()[1])

    def test_a_process_that_cannot_be_read_stops_the_trim(self):
        d = self.attempt()
        self.fake_process(7, 'mystery')
        real = os.readlink

        def readlink(p, *a, **kw):
            if str(p).startswith(str(self.proc)):
                raise PermissionError(13, 'Permission denied')
            return real(p, *a, **kw)
        with mock.patch.object(T.os, 'readlink', readlink):
            self.assert_whole(d, 'process 7 (mystery) hides where it works', rc=1)
            (self.proc / '7/comm').write_text('sudo\n')
            self.assert_whole(d, 'in use by 7 (sudo)')
            (self.proc / '7/cmdline').write_bytes(b'sudo\0python3\0systemctl\0')
            self.assert_whole(d, 'in use by 7 (sudo)')
            (self.proc / '7/cmdline').write_bytes(b'sudo\0-n\0systemctl\0start\0hil-trim-runs\0')
            self.assertIn('would trim 1 attempts', self.run_trim(delete=False)[1])
            (self.proc / '7/comm').write_text('sshd-session\n')
            self.assertEqual(self.run_trim()[0], 0)

    def test_a_mount_inside(self):
        d = self.attempt()
        mounts = self.tmp / 'mountinfo'
        mounts.write_text(f'1 0 8:1 / / rw - ext4 x rw\n2 1 8:1 /x {d}/src/lib rw - ext4 x rw\n')
        with mock.patch.object(T, 'MOUNTS', mounts):
            self.assert_whole(d, f'skip  proj/a1: {d}/src/lib is mounted')

    @unittest.skipIf(os.getuid() == 0, 'root reads every directory')
    def test_an_unreadable_tree_is_left_whole_and_the_others_are_trimmed(self):
        d, other = self.attempt(), self.attempt('proj/a2')
        (d / 'src/lib').chmod(0)
        rc, out, err = self.run_trim()
        (d / 'src/lib').chmod(0o755)
        self.assertEqual(rc, 1)
        self.assertIn('FAIL  proj/a1: ', err)
        self.assertTrue((d / 'src/main.c').exists() and (d / 'build/hil/a.elf').exists())
        self.assertFalse((other / 'src/main.c').exists())


class TestReplaced(TrimCase):
    """The path of an attempt changes under the trim: what is there then is not what was checked."""
    def assert_skipped_when_moved(self, *replacement):
        """The attempt proj/a1 moves away, and replacement to its path, between its checks and the process scan."""
        d, moved = self.root / 'proj/a1', self.root / 'proj/moved'
        before, real = self.files(d), T.users

        def move(path):
            d.rename(moved)
            for new in replacement:
                new.rename(d)
            return real(path)
        with mock.patch.object(T, 'users', move):
            rc, out, err = self.run_trim()
        self.assertEqual((rc, self.files(moved)), (0, before), out + err)
        self.assertIn('skip  proj/a1: moved while it was checked', out)

    def test_an_attempt_replaced_under_the_checks_is_left_whole(self):
        d, new = self.attempt(), self.attempt('proj/new').rename(self.tmp / 'new')
        before = self.files(new)
        self.assert_skipped_when_moved(new)
        self.assertEqual(self.files(d), before)

    def test_an_attempt_moved_away_with_a_process_in_it_is_left_whole(self):
        d = self.attempt()
        p = subprocess.Popen(['sleep', '60'], cwd=d / 'build')
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.see(p.pid)
        self.assert_skipped_when_moved()

    def test_a_linked_records_dir_never_leads_to_another_attempt(self):
        d, other = self.attempt(), self.attempt('proj/a2', age=time.time())
        shutil.rmtree(d / '.attempt')
        (d / '.attempt').symlink_to(other / '.attempt')
        self.assert_whole(d, 'FAIL  proj/a1: ', rc=1)
        self.assertFalse((other / '.attempt/launch.claim').exists())

    @unittest.skipIf(os.getuid() == 0, 'root reads every directory')
    def test_a_project_that_cannot_be_read_fails_and_the_others_are_trimmed(self):
        d, other = self.attempt(), self.attempt('zeta/a1')
        d.parent.chmod(0)
        rc, _, err = self.run_trim()
        d.parent.chmod(0o755)
        self.assertEqual((rc, (d / 'src/main.c').exists(), (other / 'src/main.c').exists()), (1, True, False))
        self.assertIn('FAIL  proj: ', err)


class TestAfterwards(TrimCase):
    """What hil_remote_core's rig program, as any client sends it, makes of a trimmed attempt."""
    def test_it_is_never_launched_or_created_again_and_still_answers(self):
        d = self.attempt()
        self.run_trim()
        r = self.rig('launch', d, f'{d}.lease', 'tok', '.', '{}', '--', 'true')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('was launched before', r.stderr)
        self.assertIn('an attempt id is used once', self.rig('create', d.parent, d.name, 'tok2').stderr)
        out = self.rig('status', d, f'{d}.lease', 'tok').stdout
        probe = json.loads(out.split('HIL_REMOTE_STATUS=')[1])
        self.assertEqual(core.attempt_state(probe), 'dead')

    def test_a_done_attempt_stays_done(self):
        d = self.attempt(files=['build/a.elf', 'build/hil.log'])
        self.rig('launch', d, f'{d}.lease', 'tok', '.', '{}', '--', 'true').check_returncode()
        with open(d / '.attempt/driver.lock') as f:
            fcntl.flock(f, fcntl.LOCK_EX)   # the supervisor holds it until done.json is out
        self.age(d, OLD)
        records = {p.name: p.read_bytes() for p in (d / '.attempt').iterdir()}
        self.assertIn('trimmed 1 attempts', self.run_trim()[1])
        self.assertEqual({p.name: p.read_bytes() for p in (d / '.attempt').iterdir()}, records)
        out = self.rig('status', d, f'{d}.lease', 'tok').stdout
        self.assertEqual(core.attempt_state(json.loads(out.split('HIL_REMOTE_STATUS=')[1])), 'done')


def setUpModule():
    guard_survivors(__name__)


if __name__ == '__main__':
    unittest.main()
