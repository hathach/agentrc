"""Tests for lib/gh_cli.py: gh's output read as UTF-8, a stray byte replaced."""
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
import gh_cli  # noqa: E402

ECHO = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read() + ' ✓ 修复'.encode())"
STRAY = "import sys; sys.stdout.buffer.write(b'ok \\xff'); sys.stderr.buffer.write(b'err \\xfe'); sys.exit(1)"


def setUpModule():
    guard_survivors(__name__)


class GhTest(unittest.TestCase):
    def run_as(self, code):
        real = subprocess.run
        return mock.patch.object(gh_cli.subprocess, 'run', lambda argv, **kw: real([sys.executable, '-c', code], **kw))

    def test_gh_output_is_read_as_utf8(self):
        with self.run_as(ECHO):
            self.assertEqual(gh_cli.gh(['api'], '{"body": "é"}'), (0, '{"body": "é"} ✓ 修复', ''))

    def test_a_byte_gh_prints_that_is_not_utf8_is_replaced_not_raised(self):
        with self.run_as(STRAY):
            self.assertEqual(gh_cli.gh(['api']), (1, 'ok �', 'err �'))

    def test_gh_gets_its_arguments(self):
        seen = []
        with mock.patch.object(gh_cli.subprocess, 'run', lambda argv, **kw: seen.append(argv) or mock.Mock(
                returncode=0, stdout='', stderr='')):
            gh_cli.gh(['api', '-X', 'GET', 'user'])
        self.assertEqual(seen, [['gh', 'api', '-X', 'GET', 'user']])


if __name__ == '__main__':
    unittest.main()
