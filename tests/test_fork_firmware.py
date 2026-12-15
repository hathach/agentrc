"""skills/hil/scripts/fork_firmware.py: the firmware of a fork's build taken as data. Real files in a temporary dir;
no hardware."""
import os
import unittest

if os.name == 'nt':
    raise unittest.SkipTest('the hil scripts need fcntl')

import contextlib
import hashlib
import sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, load_arduino_engine, tmpdir  # noqa: E402

F = load_arduino_engine('skills/hil/scripts/fork_firmware.py')
ELF = 'build/hil/b/echo/echo.ino.elf'


def setUpModule():
    guard_survivors(__name__)


class AdmitFiles(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir(self)
        self.src, self.dest = self.tmp / 'src', self.tmp / 'dest'
        (self.src / ELF).parent.mkdir(parents=True)
        (self.src / ELF).write_bytes(b'elf')

    def assertRefused(self, fragment, files, **kw):
        with self.assertRaises(F.Refused) as cm:
            F.admit_files(self.src, self.dest, files, **kw)
        self.assertIn(fragment, str(cm.exception))

    def test_copies_only_the_named_files_and_returns_their_digests(self):
        (self.src / 'hil_test.py').write_text('import os\n')
        digest = hashlib.sha256(b'elf').hexdigest()
        for want in (digest, None):
            with self.subTest(want=want):
                dest = self.tmp / f'dest-{want}'
                self.assertEqual(F.admit_files(self.src, dest, {ELF: want}), {ELF: digest})
                self.assertEqual([p.relative_to(dest).as_posix() for p in dest.rglob('*') if p.is_file()], [ELF])
                self.assertEqual((dest / ELF).read_bytes(), b'elf')

    def test_refuses_a_path_that_is_not_plain(self):
        for rel in ('/etc/passwd', '../x', 'a/../x', './x', 'a//x', '', 'a/', '-x', 'a/-x', 'a b', 'a\\b', 'C:x', 'x\n',
                    'é', '@x', None, 3):
            with self.subTest(rel=rel):
                self.assertRefused('not a plain relative path', {rel: None})

    def test_refuses_a_link_at_any_depth(self):
        outside = self.tmp / 'outside'
        outside.mkdir()
        (outside / 'x.bin').write_bytes(b'secret')
        (self.src / 'file.bin').symlink_to(outside / 'x.bin')
        (self.src / 'dir').symlink_to(outside, target_is_directory=True)
        for rel in ('file.bin', 'dir/x.bin'):
            with self.subTest(rel=rel):
                self.assertRefused('through a link', {rel: None})
        self.assertFalse(self.dest.exists())
        (self.tmp / 'src-link').symlink_to(self.src, target_is_directory=True)
        with self.assertRaises(F.Refused):
            F.admit_files(self.tmp / 'src-link', self.dest, {ELF: None})

    def test_checks_the_file_it_opened_and_bounds_the_read(self):
        """A file that grows between its check and its read stays inside the limit."""
        real = os.fstat

        def grow(fd):
            st = real(fd)
            (self.src / 'b.bin').write_bytes(b'grown')
            return st
        (self.src / 'b.bin').write_bytes(b'x')
        with mock.patch.object(F.os, 'fstat', grow):
            self.assertRefused('over the 1 bytes limit', {'b.bin': None}, max_file=1)

    def test_leaves_no_descriptor_open(self):
        before = len(os.listdir('/proc/self/fd'))
        for rel in (ELF, 'build/gone/x.bin', 'build/hil', f'{ELF}/x'):
            with contextlib.suppress(F.Refused):
                F.read_file(self.src, rel)
        self.assertEqual(len(os.listdir('/proc/self/fd')), before)

    def test_refuses_what_is_no_regular_file(self):
        os.mkfifo(self.src / 'fifo.bin')   # a read would block
        self.assertRefused('not a regular file', {'fifo.bin': None})
        self.assertRefused('not a regular file', {'build/hil': None})
        self.assertRefused('No such file', {'gone.bin': None})

    def test_refuses_sizes_past_the_limits_and_a_changed_file(self):
        (self.src / 'b.bin').write_bytes(b'four')
        self.assertRefused('over the 3 bytes limit', {'b.bin': None}, max_file=3)
        self.assertRefused('total limit', {ELF: None, 'b.bin': None}, max_total=6)
        self.assertRefused('does not hash', {'b.bin': '0' * 64})

    def test_never_overwrites(self):
        self.dest.mkdir()
        (self.dest / 'b.bin').write_bytes(b'mine')
        (self.src / 'b.bin').write_bytes(b'theirs')
        with self.assertRaises(FileExistsError):
            F.admit_files(self.src, self.dest, {'b.bin': None})
        self.assertEqual((self.dest / 'b.bin').read_bytes(), b'mine')


if __name__ == '__main__':
    unittest.main()
