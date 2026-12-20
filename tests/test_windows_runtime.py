"""Tests for lib/windows.py: the PATH-only program lookup, Git Bash, the bounded tree kill, liveness, the retry and
the replace, the
exclusive create.
The Windows branches run here with os.name and the system calls stood in for; the real ones run on Windows CI."""
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import windows  # noqa: E402
sys.path.insert(0, str(ROOT / 'tests'))
from helpers import guard_survivors, pid_alive, tmpdir  # noqa: E402

NT = os.name == 'nt'
SLEEP = [sys.executable, '-c', 'import time; time.sleep(60)']


def setUpModule():
    guard_survivors(__name__)


class OnPathTest(unittest.TestCase):
    def found(self, files, name, exts, path):
        with mock.patch.object(windows.os.path, 'isfile', lambda p: p in files):
            return windows.on_path(name, exts, path)

    def test_path_order_then_extension_order(self):
        first, second = 'C:\\first', 'D:\\second'
        files = {os.path.join(first, 'codex.cmd'), os.path.join(second, 'codex.exe')}
        exts = ('.exe', '.cmd')
        self.assertEqual(self.found(files, 'codex', exts, [first, second]), os.path.join(first, 'codex.cmd'))
        self.assertEqual(self.found(files, 'codex', exts, [second, first]), os.path.join(second, 'codex.exe'))
        self.assertIsNone(self.found(files, 'codex', ('.bat',), [first, second]))

    def test_an_entry_without_drive_and_root_is_never_searched(self):
        # each names a directory of the working directory or its drive, perhaps a contributor's checkout
        for entry in ('', '.', 'bin', '\\bin', 'C:bin', '/usr/bin'):
            with self.subTest(entry=entry):
                self.assertIsNone(self.found({os.path.join(entry, 'git.exe')}, 'git', ('.exe',), [entry]))

    def test_a_quoted_entry_is_the_directory_it_quotes(self):
        directory = 'C:\\Program Files\\Git\\cmd'
        git = os.path.join(directory, 'git.exe')
        self.assertEqual(self.found({git}, 'git', ('.exe',), [f'"{directory}"']), git)

    def test_path_defaults_to_the_path_variable(self):
        with mock.patch.dict(os.environ, {'PATH': ''}):
            self.assertIsNone(windows.on_path('git', ('.exe',)))

    @unittest.skipUnless(NT, 'real PATH entries are Windows directories on Windows only')
    def test_a_program_in_the_working_directory_is_not_found(self):
        base = tmpdir(self)
        (base / 'cwd' / 'bin').mkdir(parents=True)
        (base / 'path').mkdir()
        for d in ('cwd', 'cwd/bin', 'path'):
            (base / d / 'tool.exe').write_bytes(b'')
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(base / 'cwd')
        path = os.pathsep.join(['', '.', 'bin', os.path.splitdrive(base / 'cwd' / 'bin')[1], str(base / 'path')])
        with mock.patch.dict(os.environ, {'PATH': path}):
            self.assertEqual(windows.on_path('tool', ('.exe',)), os.path.join(base / 'path', 'tool.exe'))


class BashTest(unittest.TestCase):
    def found(self, files, *path):
        with mock.patch.object(windows.os, 'name', 'nt'), mock.patch.object(windows.os, 'pathsep', ';'), \
                mock.patch.dict(os.environ, {'SystemRoot': 'C:\\Windows', 'PATH': ';'.join(path)}), \
                mock.patch.object(windows.os.path, 'isfile', lambda p: p in files):
            return windows.bash()

    def test_git_bash_comes_from_path_alone_never_system32s_wsl_launcher(self):
        system32, git = os.path.join('C:\\Windows', 'System32'), 'C:\\Program Files\\Git\\bin'
        files = {os.path.join(d, 'bash.exe') for d in (system32, git, '.', 'bin')}
        for entry in (system32, f'"{system32}"'):
            with self.subTest(entry=entry):
                self.assertEqual(self.found(files, entry, '.', 'bin', f'"{git}"'), os.path.join(git, 'bash.exe'))
        self.assertIsNone(self.found(files, system32, '.', 'bin', ''))

    def test_elsewhere_bash_runs_by_name(self):
        with mock.patch.object(windows.os, 'name', 'posix'):
            self.assertEqual(windows.bash(), 'bash')


class PowerShellTest(unittest.TestCase):
    def found(self, files, system_root, path=''):
        with mock.patch.object(windows.os, 'name', 'nt'), \
                mock.patch.dict(os.environ, {'SystemRoot': system_root, 'PATH': path}), \
                mock.patch.object(windows.os.path, 'isfile', lambda p: p in files):
            return windows.powershell()

    def test_windows_powershell_comes_from_system32_alone(self):
        program = os.path.join('C:\\Windows', 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
        planted = os.path.join('.', 'powershell.exe')
        self.assertEqual(self.found({program, planted}, 'C:\\Windows', '.'), program)
        self.assertIsNone(self.found({planted}, 'C:\\Windows', '.'), 'never one PATH or the working directory holds')
        self.assertIsNone(self.found({os.path.join('Windows', 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')}, 'Windows'),
                          'a SystemRoot that is not absolute names none')

    def test_elsewhere_pwsh_from_path(self):
        with mock.patch.object(windows.os, 'name', 'posix'), mock.patch.object(windows.shutil, 'which', return_value='/usr/bin/pwsh') as which:
            self.assertEqual(windows.powershell(), '/usr/bin/pwsh')
        which.assert_called_once_with('pwsh')


class VolumeMountTest(unittest.TestCase):
    @unittest.skipUnless(NT, 'Windows volumes')
    def test_the_drive_mounting_a_volume_names_it(self):
        import ctypes
        drive = os.path.splitdrive(os.getcwd())[0] + '\\'
        name = ctypes.create_unicode_buffer(64)
        self.assertTrue(ctypes.windll.kernel32.GetVolumeNameForVolumeMountPointW(drive, name, 64))
        self.assertEqual(windows.volume_mount(name.value).upper(), drive.upper())
        self.assertIsNone(windows.volume_mount('\\\\?\\Volume{00000000-0000-0000-0000-000000000000}\\'))

    def test_elsewhere_nothing_mounts_one(self):
        with mock.patch.object(windows.os, 'name', 'posix'):
            self.assertIsNone(windows.volume_mount('\\\\?\\Volume{1}\\'))


class AliveTest(unittest.TestCase):
    """windows.alive with kernel32 stood in for: only Windows naming the process gone reads as gone."""
    def alive(self, opened, last_error=0, wait=0x102):
        import ctypes
        kernel32 = mock.Mock()
        kernel32.OpenProcess.return_value = 0x44 if opened else None
        kernel32.WaitForSingleObject.return_value = wait
        with mock.patch.object(ctypes, 'WinDLL', return_value=kernel32, create=True) as dll, \
                mock.patch.object(ctypes, 'get_last_error', return_value=last_error, create=True):
            result = windows.alive(1234)
        dll.assert_called_once_with('kernel32', use_last_error=True)
        self.assertEqual(kernel32.OpenProcess.call_args.args, (0x00100000, False, 1234))
        self.assertEqual(len(kernel32.OpenProcess.argtypes), 3)
        self.assertIsNotNone(kernel32.WaitForSingleObject.restype)
        if opened:
            kernel32.CloseHandle.assert_called_once_with(0x44)
        return result

    def test_a_running_process_is_alive(self):
        self.assertTrue(self.alive(True, wait=0x102))   # WAIT_TIMEOUT

    def test_an_exited_process_is_gone(self):
        self.assertFalse(self.alive(True, wait=0))   # WAIT_OBJECT_0

    def test_no_such_process_is_gone(self):
        self.assertFalse(self.alive(False, last_error=87))   # ERROR_INVALID_PARAMETER

    def test_what_windows_cannot_tell_stays_alive(self):
        self.assertTrue(self.alive(False, last_error=5))   # ERROR_ACCESS_DENIED: it exists
        self.assertTrue(self.alive(False, last_error=8))   # ERROR_NOT_ENOUGH_MEMORY
        self.assertTrue(self.alive(True, wait=0xFFFFFFFF))   # WAIT_FAILED

    @unittest.skipUnless(NT, 'native Windows processes')
    def test_windows_tells_a_running_process_from_an_exited_one(self):
        proc = subprocess.Popen(SLEEP)
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        self.assertTrue(windows.alive(proc.pid))
        proc.kill()
        proc.wait()
        self.assertFalse(windows.alive(proc.pid))


class KillTreeTest(unittest.TestCase):
    def spawn(self):
        proc = subprocess.Popen(SLEEP)
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        return proc

    def nt(self, proc, system_root, run):
        """kill_tree's Windows branch, with taskkill stood in for by run."""
        env = {k: v for k, v in os.environ.items() if k.upper() != 'SYSTEMROOT'}
        if system_root is not None:
            env['SystemRoot'] = system_root
        with mock.patch.object(windows.os, 'name', 'nt'), mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(windows.subprocess, 'run', run) as ran:
            code = windows.kill_tree(proc, 5)
        return code, ran

    def test_taskkill_runs_from_system32_bounded_then_the_child_is_killed(self):
        proc = self.spawn()
        code, ran = self.nt(proc, 'C:\\Windows', mock.Mock())
        argv = ran.call_args.args[0]
        self.assertEqual(argv, [os.path.join('C:\\Windows', 'System32', 'taskkill.exe'), '/T', '/F', '/PID',
                                str(proc.pid)])
        self.assertEqual(ran.call_args.kwargs['timeout'], 5)
        self.assertIsNotNone(code, 'the child is killed even though taskkill (stood in for) killed nothing')

    def test_a_system_root_that_is_not_absolute_runs_no_taskkill(self):
        # a relative one would run a taskkill.exe from the working directory
        for root in (None, '', 'Windows', '\\Windows'):
            with self.subTest(root=root):
                code, ran = self.nt(self.spawn(), root, mock.Mock())
                ran.assert_not_called()
                self.assertIsNotNone(code)

    def test_a_failed_or_hung_taskkill_still_kills_the_child(self):
        for failure in (FileNotFoundError(2, 'gone'), subprocess.TimeoutExpired('taskkill', 5)):
            with self.subTest(failure=failure):
                code, ran = self.nt(self.spawn(), 'C:\\Windows', mock.Mock(side_effect=failure))
                ran.assert_called_once()
                self.assertIsNotNone(code)

    def test_an_exited_child_is_left_alone(self):
        # its pid may already name another process's tree
        proc = self.spawn()
        proc.kill()
        proc.wait()
        code, ran = self.nt(proc, 'C:\\Windows', mock.Mock())
        ran.assert_not_called()
        self.assertEqual(code, proc.returncode)

    def test_a_child_that_outlives_the_wait_is_reported_running(self):
        proc = mock.Mock(**{'poll.return_value': 0, 'wait.side_effect': subprocess.TimeoutExpired('x', 5)})
        self.assertIsNone(windows.kill_tree(proc, 5))
        proc.kill.assert_called_once()

    def test_a_total_budget_bounds_taskkill_and_the_wait_together(self):
        proc = mock.Mock(**{'poll.return_value': None, 'wait.side_effect': subprocess.TimeoutExpired('x', 1)})
        slow = mock.Mock(side_effect=lambda *a, **k: time.sleep(0.3))
        with mock.patch.object(windows.os, 'name', 'nt'), mock.patch.dict(os.environ, {'SystemRoot': 'C:\\Windows'}), \
                mock.patch.object(windows.subprocess, 'run', slow):
            self.assertIsNone(windows.kill_tree(proc, 1, total=True))
        self.assertEqual(slow.call_args.kwargs['timeout'], 1)
        proc.kill.assert_called_once()
        wait, = proc.wait.call_args.args
        self.assertLess(wait, 0.75)    # what the slow taskkill left of the second

    def test_elsewhere_the_child_alone_is_killed(self):
        with mock.patch.object(windows.subprocess, 'run') as ran:
            code = windows.kill_tree(self.spawn(), 5)
        if not NT:
            ran.assert_not_called()
        self.assertIsNotNone(code)

    @unittest.skipUnless(NT, 'taskkill /T')
    def test_a_grandchild_dies_with_the_tree(self):
        pid_file = tmpdir(self) / 'grandchild'
        grandchild = 'import time; time.sleep(60)'
        parent = (f'import subprocess, sys, time; p = subprocess.Popen([sys.executable, "-c", {grandchild!r}]); '
                  f'open({str(pid_file)!r}, "w").write(str(p.pid)); time.sleep(60)')
        proc = subprocess.Popen([sys.executable, '-c', parent])
        self.addCleanup(proc.wait)
        deadline = time.monotonic() + 10
        while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        grandchild_pid = int(pid_file.read_text())
        self.assertIsNotNone(windows.kill_tree(proc, 10))
        deadline = time.monotonic() + 5
        while pid_alive(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(pid_alive(grandchild_pid), 'the grandchild outlived the tree kill')


class RetryTest(unittest.TestCase):
    def test_windows_retries_a_refused_step_until_it_succeeds(self):
        step = mock.Mock(side_effect=[PermissionError(13, 'in use'), PermissionError(13, 'in use'), 'done'])
        with mock.patch.object(windows.os, 'name', 'nt'), mock.patch.object(windows.time, 'sleep') as sleep:
            self.assertEqual(windows.retry(step, tries=5), 'done')
        self.assertEqual((step.call_count, sleep.call_count), (3, 2))

    def test_windows_raises_the_last_refusal_after_its_tries(self):
        refusals = [PermissionError(13, f'in use {n}') for n in range(3)]
        step = mock.Mock(side_effect=refusals)
        with mock.patch.object(windows.os, 'name', 'nt'), mock.patch.object(windows.time, 'sleep'), \
                self.assertRaises(PermissionError) as raised:
            windows.retry(step, tries=3)
        self.assertEqual((step.call_count, raised.exception), (3, refusals[-1]))

    def test_any_other_failure_escapes_at_once(self):
        step = mock.Mock(side_effect=FileExistsError(17, 'exists'))
        with mock.patch.object(windows.os, 'name', 'nt'), mock.patch.object(windows.time, 'sleep') as sleep, \
                self.assertRaises(FileExistsError):
            windows.retry(step)
        self.assertEqual((step.call_count, sleep.call_count), (1, 0))

    def test_elsewhere_the_step_runs_once(self):
        step = mock.Mock(side_effect=PermissionError(13, 'denied'))
        with mock.patch.object(windows.os, 'name', 'posix'), self.assertRaises(PermissionError):
            windows.retry(step)
        self.assertEqual(step.call_count, 1)


class ReplaceTest(unittest.TestCase):
    def setUp(self):
        base = tmpdir(self)
        self.src, self.dst = base / 'new', base / 'old'
        self.src.write_text('new')
        self.dst.write_text('old')

    def test_windows_retries_while_the_target_is_held(self):
        real = os.replace
        calls = []

        def held_twice(src, dst):
            calls.append(src)
            if len(calls) < 3:
                raise PermissionError(13, 'in use', str(dst))
            return real(src, dst)
        with mock.patch.object(windows.os, 'name', 'nt'), mock.patch.object(windows.os, 'replace', held_twice), \
                mock.patch.object(windows.time, 'sleep'):
            windows.replace(self.src, self.dst, tries=3)
        self.assertEqual((len(calls), self.dst.read_text(), self.src.exists()), (3, 'new', False))

    def test_windows_gives_up_after_its_tries_with_the_target_untouched(self):
        with mock.patch.object(windows.os, 'name', 'nt'), \
                mock.patch.object(windows.os, 'replace', side_effect=PermissionError(13, 'in use')) as replace, \
                mock.patch.object(windows.time, 'sleep'), self.assertRaises(PermissionError):
            windows.replace(self.src, self.dst, tries=4)
        self.assertEqual(replace.call_count, 4)
        self.assertEqual((self.dst.read_text(), self.src.read_text()), ('old', 'new'))

    def test_elsewhere_a_failure_is_not_retried(self):
        with mock.patch.object(windows.os, 'name', 'posix'), \
                mock.patch.object(windows.os, 'replace', side_effect=PermissionError(13, 'denied')) as replace, \
                self.assertRaises(PermissionError):
            windows.replace(self.src, self.dst)
        self.assertEqual(replace.call_count, 1)

    @unittest.skipUnless(NT, 'os.replace onto an open file fails on Windows only')
    def test_a_reader_holding_the_target_only_delays_the_replace(self):
        reader = open(self.dst, 'rb')
        self.addCleanup(reader.close)
        threading.Timer(0.2, reader.close).start()
        windows.replace(self.src, self.dst)
        self.assertEqual(self.dst.read_text(), 'new')

    @unittest.skipUnless(NT, 'os.replace onto an open file fails on Windows only')
    def test_a_reader_holding_the_target_throughout_leaves_it_whole(self):
        with open(self.dst, 'rb'), self.assertRaises(PermissionError):
            windows.replace(self.src, self.dst, tries=3)
        self.assertEqual((self.dst.read_text(), self.src.read_text()), ('old', 'new'))


class CreateTest(unittest.TestCase):
    """windows.create with advapi32, kernel32 and msvcrt stood in for: the file is born exclusive, with like's DACL."""
    DESCRIPTOR, HANDLE = 0x99, 0x44

    def create(self, like, dacl=0x50, error=0, handle=HANDLE, last_error=80, wrap=None):
        import ctypes
        advapi32, kernel32, msvcrt = mock.Mock(), mock.Mock(), mock.Mock()

        def security(name, kind, info, owner, group, dacl_out, sacl, descriptor_out):
            dacl_out._obj.value, descriptor_out._obj.value = dacl, self.DESCRIPTOR
            return error
        advapi32.GetNamedSecurityInfoW.side_effect = security
        kernel32.CreateFileW.return_value = handle
        msvcrt.open_osfhandle.side_effect = wrap or (lambda h, flags: 7)
        self.advapi32, self.kernel32, self.msvcrt = advapi32, kernel32, msvcrt
        with mock.patch.object(ctypes, 'WinDLL', lambda name, **_: {'advapi32': advapi32, 'kernel32': kernel32}[name],
                               create=True), \
                mock.patch.object(ctypes, 'WinError', lambda code=None: OSError(code, 'windows'), create=True), \
                mock.patch.object(ctypes, 'get_last_error', return_value=last_error, create=True), \
                mock.patch.dict(sys.modules, {'msvcrt': msvcrt}):
            return windows.create('C:\\new', like)

    def created(self):
        """CreateFileW's arguments, its security attributes as their fields (None for none)."""
        name, access, share, attributes, disposition, flags, template = self.kernel32.CreateFileW.call_args.args
        if attributes is not None:
            a = attributes.contents
            attributes = (a.nLength, a.lpSecurityDescriptor, a.bInheritHandle)
        return name, access, share, attributes, disposition, flags, template

    def freed(self):
        return [c.args[0].value for c in self.kernel32.LocalFree.call_args_list]

    def test_a_like_with_a_dacl_gives_it_to_the_file_at_its_creation(self):
        import ctypes
        self.assertEqual(self.create('C:\\settings.json'), 7)
        self.assertEqual(self.advapi32.GetNamedSecurityInfoW.call_args.args[:3], ('C:\\settings.json', 1, 0x4))
        name, access, share, attributes, disposition, flags, template = self.created()
        self.assertEqual((name, access, disposition, flags, template), ('C:\\new', 0xC0000000, 1, 0x80, None))
        self.assertEqual(share, 0, 'no other open may read it before its DACL holds')
        self.assertEqual(attributes[1:], (self.DESCRIPTOR, False), "like's descriptor, a handle no child inherits")
        self.assertGreater(attributes[0], 0)
        self.assertEqual(self.msvcrt.open_osfhandle.call_args.args, (self.HANDLE, 0))
        self.assertEqual(self.freed(), [self.DESCRIPTOR])
        self.assertEqual(len(self.kernel32.CreateFileW.argtypes), 7)
        self.assertIs(self.kernel32.CreateFileW.restype, ctypes.wintypes.HANDLE)

    def test_a_like_with_no_dacl_leaves_the_directorys(self):
        self.assertEqual(self.create('C:\\fat\\settings.json', dacl=0), 7)
        self.assertEqual(self.created()[2:4], (0, None))
        self.assertEqual(self.freed(), [self.DESCRIPTOR])

    def test_without_a_like_the_file_is_still_exclusive(self):
        self.assertEqual(self.create(None), 7)
        self.advapi32.GetNamedSecurityInfoW.assert_not_called()
        self.assertEqual(self.created()[2:4], (0, None))
        self.assertEqual(self.freed(), [])

    def test_a_dacl_that_cannot_be_read_creates_nothing(self):
        with self.assertRaises(OSError) as raised:
            self.create('C:\\settings.json', error=5)
        self.assertEqual(raised.exception.errno, 5)
        self.kernel32.CreateFileW.assert_not_called()

    def test_a_refused_creation_raises_and_frees_the_descriptor(self):
        import ctypes.wintypes
        with self.assertRaises(OSError) as raised:
            self.create('C:\\settings.json', handle=ctypes.wintypes.HANDLE(-1).value)   # INVALID_HANDLE_VALUE
        self.assertEqual(raised.exception.errno, 80)   # ERROR_FILE_EXISTS
        self.assertEqual(self.freed(), [self.DESCRIPTOR])
        self.msvcrt.open_osfhandle.assert_not_called()

    def test_a_handle_the_crt_cannot_wrap_is_closed_and_its_file_removed(self):
        def refused(handle, flags):
            raise OSError(24, 'too many open files')
        unlinked = []   # (path, closed by then): share mode 0 refuses the delete while the handle is open
        with mock.patch.object(windows.os, 'unlink', side_effect=lambda p: unlinked.append(
                (p, self.kernel32.CloseHandle.called))):
            with self.assertRaises(OSError) as raised:
                self.create('C:\\settings.json', wrap=refused)
        self.assertEqual(raised.exception.errno, 24)
        self.kernel32.CloseHandle.assert_called_once_with(self.HANDLE)
        self.assertEqual(unlinked, [('C:\\new', True)])

    def test_a_file_the_crt_failure_cannot_remove_still_raises_the_crt_error(self):
        def refused(handle, flags):
            raise OSError(24, 'too many open files')
        with mock.patch.object(windows.os, 'unlink', side_effect=PermissionError(13, 'denied')):
            with self.assertRaises(OSError) as raised:
                self.create('C:\\settings.json', wrap=refused)
        self.assertEqual(raised.exception.errno, 24)

    @unittest.skipUnless(NT, 'CreateFileW, icacls and share modes are Windows\'')
    def test_windows_creates_the_file_exclusive_with_likes_protected_dacl(self):
        base = tmpdir(self)
        like, new = base / 'settings.json', base / 'new'
        like.write_text('{}')
        subprocess.run(['icacls', str(like), '/inheritance:r', '/grant:r', f'{os.environ["USERNAME"]}:(F)'],
                       capture_output=True, check=True)

        def dacl(name):  # icacls: the name, then its ACEs one per line, a blank line and a summary
            listed = subprocess.run(['icacls', str(name)], capture_output=True, text=True, check=True).stdout
            return [ace.strip() for ace in listed.replace(str(name), '', 1).split('\n\n')[0].splitlines()]
        with os.fdopen(windows.create(new, like), 'w', encoding='utf-8') as out:
            with self.assertRaises(PermissionError):   # ERROR_SHARING_VIOLATION
                open(new, 'rb').close()
            out.write('text')
        self.assertEqual((dacl(new), new.read_text()), (dacl(like), 'text'))
        with self.assertRaises(FileExistsError):
            windows.create(new)


if __name__ == '__main__':
    unittest.main()
