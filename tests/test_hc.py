import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
import hc  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import cut_comm_stat, guard_survivors, proc_open  # noqa: E402

LINUX = sys.platform.startswith('linux')


def setUpModule():
    guard_survivors(__name__)


class ProcessTest(unittest.TestCase):
    @unittest.skipUnless(LINUX, '/proc is Linux-only')
    def test_start_time_is_an_int_and_an_exited_process_is_gone(self):
        with open(f'/proc/{os.getpid()}/stat') as f:
            self.assertEqual(hc.proc_start(os.getpid()), int(f.read().rsplit(')', 1)[1].split()[19]))
        child = subprocess.Popen([sys.executable, '-c', ''])
        child.wait()
        with self.assertRaises(hc.Gone):
            hc.proc_start(child.pid)
        with mock.patch('builtins.open', side_effect=PermissionError(13, 'denied')), \
             self.assertRaisesRegex(hc.Error, 'cannot inspect'):
            hc.proc_start(os.getpid())

    @unittest.skipUnless(LINUX, '/proc is Linux-only')
    def test_a_comm_cut_mid_character_still_gives_the_start_time(self):
        with mock.patch.object(hc, 'open', proc_open({'/proc/4242/stat': cut_comm_stat(4242, start=777)}), create=True):
            self.assertEqual(hc.proc_start(4242), 777)

    def test_off_linux_there_is_no_start_time(self):
        with mock.patch.object(hc.sys, 'platform', 'darwin'):
            self.assertIsNone(hc.proc_start(os.getpid()))
            self.assertEqual(hc.ancestors(os.getpid()), [os.getpid()])

    @unittest.skipUnless(LINUX, '/proc is Linux-only')
    def test_ancestors_run_up_from_this_process(self):
        chain = hc.ancestors(os.getpid())
        self.assertEqual(chain[:2], [os.getpid(), os.getppid()])


if __name__ == '__main__':
    unittest.main()
