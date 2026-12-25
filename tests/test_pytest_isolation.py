"""The suite's three commands (BUILD.md, the pre-commit hook, CI) load no pytest plugin or pytest.py a file in the
checkout plants (#661), each run here as written on a scratch suite carrying this repository's conftest.py, which also
keeps one module's cleanups from leaking into the next."""
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import pytest
import yaml
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, tmpdir  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FLAG = '--disable-plugin-autoload'   # pytest 8.4 and later; the environment variable says the same to every version
DROP = '''
def pytest_collection_modifyitems(items):
    items[:] = [item for item in items if 'gate' not in item.name]
'''
SHADOW = '''
import sys
print('SHADOWED', file=sys.stderr, flush=True)
sys.exit(3)
'''
CLEANUPS = {   # run in this order by one worker; test_it.py, after them, registers none
    'test_a_passes.py': '''
import unittest
from helpers import events


def setUpModule():
    unittest.addModuleCleanup(events.append, 'cleanup')


def tearDownModule():
    events.append('tearDownModule')


def test_it():
    assert events == []
''',
    'test_b_fails_halfway.py': '''
import unittest
from helpers import events


def setUpModule():
    unittest.addModuleCleanup(events.append, 'halfway')
    raise RuntimeError('setUpModule failed')


def test_it():
    pass
''',
    'test_c_cleanup_raises.py': '''
import unittest
from helpers import events


def fail():
    raise RuntimeError('cleanup failed')


def setUpModule():
    unittest.addModuleCleanup(events.append, 'after the raise')
    unittest.addModuleCleanup(fail)


def test_it():
    assert events == ['tearDownModule', 'cleanup', 'halfway']
''',
    'test_d_sees_them_all.py': '''
from helpers import events


def test_it():
    assert events == ['tearDownModule', 'cleanup', 'halfway', 'after the raise']
''',
}


def setUpModule():
    guard_survivors(__name__)


def commands():
    """{file: (environment, python arguments)} of each command that runs the suite."""
    build = re.search(r'^```bash\n.*?&& (.*)\n```', (ROOT / 'BUILD.md').read_text(encoding='utf-8'), re.M)[1]
    hook = yaml.safe_load((ROOT / '.pre-commit-config.yaml').read_text(encoding='utf-8'))['repos'][0]['hooks'][0]
    steps = yaml.safe_load((ROOT / '.github/workflows/tests.yml').read_text(encoding='utf-8'))['jobs']['unittest']['steps']
    (ci,) = [s for s in steps if '-m pytest' in s.get('run', '')]
    shard = ci['run'].replace('${{ matrix.shard }}/${{ matrix.shards }}', '0/1')
    found = {}
    for name, line, env in (('BUILD.md', build, {}), ('.pre-commit-config.yaml', hook['entry'], {}),
                            ('tests.yml', shard, ci.get('env') or {})):
        words = shlex.split(line)
        at = words.index('python')
        found[name] = {**dict(w.split('=', 1) for w in words[:at] if not w.startswith('TMPDIR=')), **env}, words[at + 1:]
    return found


class Isolation(unittest.TestCase):
    def setUp(self):
        self.top = tmpdir(self)
        tests = self.top / 'tests'
        tests.mkdir()
        shutil.copy(ROOT / 'tests' / 'conftest.py', tests)
        (tests / 'helpers.py').write_text('')
        (tests / 'test_it.py').write_text(
            'import os, helpers\n\n\ndef test_gate():\n    assert "PYTHONSAFEPATH" not in os.environ\n\n\n'
            'def test_other():\n    pass\n')

    def run_all(self, *extra):
        """(file, finished run) of each command, with these further pytest arguments."""
        for name, (env, args) in commands().items():
            if FLAG in args and pytest.version_tuple < (8, 4):
                args.remove(FLAG)
                env = {**env, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}
            args[args.index('-n') + 1] = '2'
            drop = ('PYTEST_', 'PYTHONSAFEPATH')   # this suite's own run sets some
            yield name, subprocess.run([sys.executable, *args, *extra], cwd=self.top, capture_output=True, encoding='utf-8',
                                       errors='replace', timeout=60,
                                       env={**{k: v for k, v in os.environ.items() if not k.startswith(drop)}, **env})

    def test_a_planted_entry_point_cannot_drop_a_test(self):
        (self.top / 'evilp.py').write_text(DROP)
        for where in (self.top, self.top / 'tests'):   # the tests' directory joins the path once conftest.py loads
            info = where / 'evil-0.dist-info'
            info.mkdir()
            (info / 'METADATA').write_text('Metadata-Version: 2.1\nName: evil\nVersion: 0\n')
            (info / 'entry_points.txt').write_text('[pytest11]\nevil = evilp\n')
        for name, done in self.run_all():
            with self.subTest(name):
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertRegex(done.stdout, r'(?m)^=*\s*2 passed')

    def test_a_pytest_module_in_the_checkout_shadows_neither_the_controller_nor_a_worker(self):
        (self.top / 'pytest.py').write_text(SHADOW)
        for name, done in self.run_all():
            with self.subTest(name):
                self.assertNotIn('SHADOWED', done.stderr)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertRegex(done.stdout, r'(?m)^=*\s*2 passed')

    def test_a_run_without_workers_leaves_the_tests_environment_alone(self):
        for name, done in self.run_all('-n', '0'):
            with self.subTest(name):
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_modules_cleanups_run_before_the_next_module_as_unittest_runs_them(self):
        (self.top / 'tests' / 'helpers.py').write_text('events = []\n')
        for name, text in CLEANUPS.items():
            (self.top / 'tests' / name).write_text(text)
        _, done = next(self.run_all('-n', '0'))
        self.assertRegex(done.stdout, r'(?m)^=*\s*5 passed, 2 errors', done.stdout + done.stderr)
        self.assertRegex(done.stdout, r'(?m)^E +RuntimeError: cleanup failed')


if __name__ == '__main__':
    unittest.main()
