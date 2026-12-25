"""Tests for pr-babysit's build.py against fake build commands in a temp repository."""
import importlib.util
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors, pid_alive  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'pr-babysit' / 'scripts' / 'build.py'
spec = importlib.util.spec_from_file_location('pr_babysit_build', SCRIPT)
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


# A child in a new session where setsid(1) exists (util-linux); plain elsewhere.
SETSID = 'setsid ' if shutil.which('setsid') else ''


def native(name):
    """A build's child that writes its own pid to ../name and sleeps: native Python's, which on Windows is the pid
    Windows knows, never Git Bash's $!."""
    code = f'import os, time; open("../{name}.tmp", "w").write(str(os.getpid())); os.replace("../{name}.tmp", "../{name}"); time.sleep(1000)'
    return f'{shlex.quote(Path(sys.executable).as_posix())} -c {shlex.quote(code)}'


def setUpModule():
    guard_survivors(__name__)


class BuildTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        # up to 30 s: on Windows a job runner holds its runner.log open until it exits, after writing its receipt
        self.addCleanup(build.windows.retry, tmp.cleanup, tries=1500)
        self.repo = Path(tmp.name) / 'repo'
        self.repo.mkdir()
        self.env = git_env()
        self.git('init', '-q')
        (self.repo / 'src.c').write_text('int ok;\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD').strip()

    def git(self, *argv):
        return subprocess.run(['git', *argv], cwd=self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def run_script(self, *argv, cwd=None):
        done = subprocess.run([sys.executable, str(SCRIPT), *argv], cwd=cwd or self.repo, env=self.env,
                              capture_output=True, text=True)
        out = json.loads(done.stdout.splitlines()[-1])
        if 'log' in out:
            self.addCleanup(lambda: os.path.exists(out['log']) and os.remove(out['log']))
        return done.returncode, out

    def test_candidate_builds_the_checkout_as_it_stands_in_a_fresh_dir(self):
        (self.repo / 'src.c').write_text('int broken\n')
        code, out = self.run_script('--path=.', '--command', 'grep -q "int ok;" src.c && touch <BUILD>/out')
        self.assertEqual(code, 0)
        self.assertEqual((out['revision'], out['exit']), (self.base, 1))
        self.assertIn(out['buildDir'], out['command'])
        self.assertNotIn('\\', out['buildDir'], 'a Windows dir is spelled C:/..., which bash reads unquoted')
        self.assertNotIn('<BUILD>', out['command'])
        self.assertEqual(out['retained'], [])
        self.assertFalse(os.path.exists(out['buildDir']))
        self.assertIn('$ grep -q', Path(out['log']).read_text(), 'the log is kept')
        self.assertNotIn('\\', out['log'])

    def test_the_snapshot_follows_uncommitted_and_untracked_changes(self):
        snaps = []
        for change in (lambda: None, lambda: (self.repo / 'src.c').write_text('int x;\n'),
                       lambda: (self.repo / 'new.c').write_text('a'), lambda: (self.repo / 'new.c').write_text('b')):
            change()
            snaps.append(self.run_script('--path=.', '--command', 'true')[1]['snapshot'])
        self.assertEqual(len(set(snaps)), 4)

    @unittest.skipIf(os.name == 'nt', 'Windows has no directory permission bits to keep a removal out')
    def test_a_retained_build_dir_is_reported(self):
        code, out = self.run_script('--path=.', '--command', 'mkdir <BUILD>/ro && touch <BUILD>/ro/f && chmod 555 <BUILD>/ro')
        self.addCleanup(lambda: subprocess.run(['rm', '-rf', out['buildDir']]))
        self.addCleanup(lambda: subprocess.run(['chmod', '-R', 'u+w', out['buildDir']]))
        if os.geteuid() == 0:
            self.skipTest('root can remove a read-only directory')
        self.assertEqual((code, out['exit']), (0, 0))
        self.assertEqual(out['retained'], [out['buildDir']])

    def test_a_build_that_rewrites_the_candidate_sources_shows_in_the_snapshots(self):
        (self.repo / 'src.c').write_text('int fixed;\n')
        (self.repo / 'other.c').write_text('x')
        code, out = self.run_script('--path=src.c', '--command', 'git checkout -- src.c')
        self.assertEqual(code, 0)
        self.assertNotEqual(out['snapshot'], out['snapshotAfter'])
        code, out = self.run_script('--path=src.c', '--command', 'echo y > other.c && touch <BUILD>/o')
        self.assertEqual(out['snapshot'], out['snapshotAfter'], 'a path outside the candidate may change')

    @unittest.skipIf(os.name == 'nt', 'NTFS forbids : and * in a file name')
    def test_a_path_named_like_pathspec_magic_snapshots_only_itself(self):
        (self.repo / ':(top)*').write_text('odd')
        snap = lambda: self.run_script('--path=:(top)*', '--command', 'true')[1]['snapshot']
        before = snap()
        (self.repo / 'src.c').write_text('int x;\n')
        (self.repo / 'new.c').write_text('a')
        self.assertEqual(snap(), before, 'no other path joins the snapshot')

    def test_values_may_start_with_a_dash(self):
        code, out = self.run_script('--path=-weird', '--command=true')
        self.assertEqual((code, out['exit']), (0, 0), out)

    @unittest.skipIf(os.name == 'nt', 'chmod cannot make a file unreadable on Windows')
    def test_a_filesystem_error_is_reported_and_cleaned_up(self):
        if os.geteuid() == 0:
            self.skipTest('root reads an unreadable file')
        (self.repo / 'secret.c').write_text('x')
        os.chmod(self.repo / 'secret.c', 0)
        self.addCleanup(os.chmod, self.repo / 'secret.c', 0o644)
        own = self.repo.parent / 'tmp'     # parallel tests make build dirs in the shared temp dir
        own.mkdir()
        self.env['TMPDIR'] = str(own)
        code, out = self.run_script('--path=.', '--command', 'true')
        self.assertEqual(code, 2)
        self.assertIn('Permission denied', out['error'])
        self.assertEqual(list(own.glob('pr-babysit-build-*')), [], 'the build dir is gone')

    def toolchain(self):
        """An export script that puts a fake idf.py on PATH, as ESP-IDF's does."""
        tools = Path(self.repo.parent / 'idf')
        (tools / 'bin').mkdir(parents=True)
        (tools / 'bin' / 'idf.py').write_text('#!/bin/sh\necho idf "$@"\n')
        os.chmod(tools / 'bin' / 'idf.py', 0o755)
        (tools / 'export.sh').write_text('export PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/bin:$PATH"\n')
        return tools / 'export.sh'

    def test_setup_reaches_the_build_and_its_tools_are_checked_after_it(self):
        export = self.toolchain()
        code, out = self.run_script('--path=.', f'--setup=. "{export}"', '--require=idf.py', '--command', 'idf.py build')
        self.assertEqual((code, out['stage'], out['exit']), (0, 'build', 0), out)
        self.assertEqual((out['setup'], out['requires']), (f'. "{export}"', ['idf.py']))
        self.assertIn('idf build', Path(out['log']).read_text())

    def test_a_missing_tool_or_failed_setup_never_reaches_the_build(self):
        export = self.toolchain()
        for argv, stage, code in (
            (['--require=idf.py'], 'prerequisite', 127),
            ([f'--setup=. "{export}"', '--require=idf.py', '--require=no-such-tool'], 'prerequisite', 127),
            (['--setup=false'], 'setup', 1),
            (['--setup=exit 0'], 'setup', 0),
            (['--setup=set -e\nfalse\necho setup continued'], 'setup', 1),
        ):
            _, out = self.run_script('--path=.', *argv, '--command', 'touch built')
            self.assertEqual((out['stage'], out['exit']), (stage, code), argv)
            self.assertFalse((self.repo / 'built').exists(), argv)
        _, out = self.run_script('--path=.', '--require=no-such-tool', '--command', 'true')
        self.assertIn('missing tool: no-such-tool', Path(out['log']).read_text())
        # The limit: a tool only the command's wrapper runs, named in no --require, is found missing by the build itself.
        _, out = self.run_script('--path=.', '--command', 'sh -c no-such-tool')
        self.assertEqual((out['stage'], out['exit']), ('build', 127))

    def test_a_missing_or_empty_prerequisite_directory_stops_before_the_build_naming_it(self):
        # #645: a licensed SDK absent from the host has no tool --require could name.
        (self.repo / 'empty sdk').mkdir()
        (self.repo / 'sdk').mkdir()
        (self.repo / 'sdk' / 'ssp.h').write_text('')
        for path in ('no/such sdk', 'empty sdk'):
            _, out = self.run_script('--path=.', '--require-path=sdk', f'--require-path={path}', '--command', 'touch built')
            self.assertEqual((out.get('stage'), out.get('exit')), ('prerequisite', 127), out)
            self.assertEqual(out['requirePaths'], ['sdk', path])
            self.assertIn(f'missing or empty: {path}', Path(out['log']).read_text().splitlines())
            self.assertFalse((self.repo / 'built').exists())
        _, out = self.run_script('--path=.', '--require-path=sdk', '--require-path=sdk/ssp.h', '--command', 'true')
        self.assertEqual((out['stage'], out['exit']), ('build', 0), out)

    def test_a_command_refusing_its_own_arguments_is_told_from_a_failed_build(self):
        # #557: check_build.py's refusal of --worktree without --base failed every candidate as a broken build.
        py = shlex.quote(Path(sys.executable).as_posix())
        (self.repo / 'check_build.py').write_text(
            'import sys\n'
            'if "--worktree" in sys.argv and "--base" not in sys.argv:\n'
            '    print("\\x1b[31merror:\\x1b[0m" if "--color" in sys.argv else "error:", "--worktree needs --base", file=sys.stderr)\n'
            '    print(\'{"pass": false, "boards": [], "error": "--worktree needs --base"}\')\n'
            '    sys.exit(2)\n')
        parse = 'import argparse; p = argparse.ArgumentParser(prog="check_build.py"); p.add_argument("--base", required=True); p.parse_args()'
        for command, usage in (
            (f'{py} check_build.py --scope src.c --worktree', 'error: --worktree needs --base'),
            (f'{py} check_build.py --scope src.c --worktree --color', 'error: --worktree needs --base'),
            (f"{py} check_build.py --scope src.c '--worktree'", 'error: --worktree needs --base'),
            (f'{py} check_build.py --scope src.c "--worktree"', 'error: --worktree needs --base'),
            (f'{py} -c {shlex.quote(parse)} --scope src.c', 'check_build.py: error: the following arguments are required: --base'),
            (f'{py} no_such_check_build.py --scope src.c', ": can't open file '"),
        ):
            with self.subTest(command):
                code, out = self.run_script('--path=.', '--setup=echo "error: setup says so"', '--command', command)
                self.assertEqual((code, out['stage'], out['exit']), (0, 'build', 2), out)
                self.assertIn(usage, out['usageError'])
                self.assertTrue(out['usageError'].isprintable(), out['usageError'])
        # a compiler's error names none of the command's options: make -s exits 2 on rustc's or clang's
        for command, exit in (('f() { echo "error: this file contains an unclosed delimiter" >&2; return 2; }; f -s', 2),
                              ("f() { echo \"clang: error: no such file or directory: 'src/new.c'\" >&2; return 2; }; f -c src/new.c", 2),
                              ('f() { echo "gcc: error: x.c: No such file or directory" >&2; return 2; }; f -o x x.c', 2),
                              ('echo "src.c:1:5: error: expected ;"; exit 2', 2), ('echo "error: x"; exit 1', 1),
                              ('echo "[ 1%] Building src.c"; echo "error: x"; exit 2', 2), ('exit 2', 2), ('true', 0)):
            with self.subTest(command):
                code, out = self.run_script('--path=.', '--setup=echo "error: setup says so"', '--command', command)
                self.assertEqual((out['exit'], out['usageError']), (exit, None), out)
        _, out = self.run_script('--path=.', '--setup=echo "usage: x"; exit 2', '--command', 'true')
        self.assertEqual((out['stage'], out['usageError']), ('setup', None), 'only the build step can refuse its arguments')

    def commit(self, name, text):
        (self.repo / name).write_text(text)
        self.git('add', '-A')
        self.git('commit', '-qm', name)
        return self.git('rev-parse', 'HEAD').strip()

    def test_base_is_the_merge_base_with_the_prs_recorded_base_never_a_stale_branch(self):
        # #587: a stale local master diffed changes the PR never made. Here master lags the base the PR branched from,
        # which moved on again after the PR branched, as GitHub's baseRefOid does.
        self.git('branch', '-M', 'master')
        self.git('checkout', '-qb', 'upstream')
        forked = self.commit('upstream.c', 'int up;\n')
        self.git('checkout', '-qb', 'pr')
        self.commit('src.c', 'int pr;\n')
        self.git('checkout', '-q', 'upstream')
        recorded = self.commit('later.c', 'int later;\n')
        self.git('checkout', '-q', 'pr')
        (self.repo / 'new.c').write_text('int untracked;\n')
        self.assertIn('upstream.c', self.git('diff', '--name-only', 'master'), 'the stale branch would select it')
        selects = '{ git diff --name-only <BASE>; git ls-files --others --exclude-standard; } > ../selected && touch <BUILD>/out'
        code, out = self.run_script('--path=.', '--command', selects, f'--base-sha={recorded}')
        self.assertEqual((code, out['exit']), (0, 0), out)
        self.assertEqual((out['baseSha'], out['base']), (recorded, forked))
        self.assertEqual(out['command'], selects.replace('<BASE>', forked).replace('<BUILD>', out['buildDir']))
        self.assertEqual((self.repo.parent / 'selected').read_text().split(), ['src.c', 'new.c'])
        _, out = self.run_script('--path=.', '--command', 'true', f'--base-sha={recorded}')
        self.assertEqual((out['baseSha'], out['base'], out['command']), (None, None, 'true'), 'a command without <BASE> ignores it')

    def test_a_base_not_in_the_checkout_or_unrelated_fails_before_anything_is_made(self):
        own = self.repo.parent / 'tmp'     # parallel tests make build dirs in the shared temp dir
        own.mkdir()
        self.env['TMPDIR'] = str(own)
        branch = self.git('rev-parse', '--abbrev-ref', 'HEAD').strip()
        self.git('checkout', '-q', '--orphan', 'unrelated')
        orphan = self.commit('other.c', 'int other;\n')
        self.git('checkout', '-q', branch)
        for argv, why in [
            (['--base-sha=' + 'f' * 40], f"the PR's base {'f' * 40} is not in the checkout: fetch it"),
            ([f'--base-sha={orphan}'], f"the PR's base {orphan} has no merge-base with HEAD"),
            ([], 'usage: <BASE> in --command needs --base-sha'),
            (['--base-sha=' + self.base[:7]], 'usage: <BASE> in --command needs --base-sha, a full commit SHA'),
        ]:
            code, out = self.run_script('--path=.', '--command', 'touch ../ran && echo --base <BASE> > <BUILD>/out', *argv)
            self.assertEqual(code, 2, argv)
            self.assertIn(why, out['error'])
            self.assertFalse((self.repo.parent / 'ran').exists(), argv)
        self.assertEqual(list(own.glob('pr-babysit-build-*')), [], 'no build dir was made')

    def test_a_jobs_request_names_its_base(self):
        command = 'echo --base <BASE> > <BUILD>/out'
        job = lambda sha: self.run_script('--path=src.c', '--command', command, f'--base-sha={sha}', f'--job={self.repo.parent / "job"}',
                                          '--wait-seconds=30', '--timeout-seconds=60')
        code, out = job(self.base)
        self.assertEqual((code, out['state'], out['base']), (0, 'done', self.base), out)
        self.assertEqual(json.loads((self.repo.parent / 'job' / 'request.json').read_text())['request']['baseSha'], self.base)
        later = self.commit('src.c', 'int later;\n')
        self.git('reset', '-q', '--soft', 'HEAD~')
        code, out = job(later)
        self.assertEqual(code, 2)
        self.assertIn('holds another request', out['error'])

    def test_a_build_that_fails_or_kills_its_shell_is_a_build_failure(self):
        for command, exit in (('exit 3', 3), ('kill -9 $$', -9)):
            code, out = self.run_script('--path=.', '--command', command)
            if os.name == 'nt' and exit < 0:  # Windows reports no signal, only a failing status
                self.assertNotEqual(out['exit'], 0, command)
                exit = out['exit']
            self.assertEqual((code, out['stage'], out['exit'], out['setup'], out['requires']), (0, 'build', exit, '', []), command)

    def test_no_bash_on_path_is_its_error(self):
        # the lookup itself is windows.bash()'s, tested in test_windows_runtime
        with mock.patch.object(build.windows, 'bash', return_value=None), self.assertRaisesRegex(build.Unusable, 'no bash.exe on PATH'):
            build.bash()

    @unittest.skipUnless(os.name == 'nt', "POSIX runs bash by name; the checkout's bash.bat is a Windows hijack")
    def test_a_checkouts_bash_bat_or_a_system32_first_path_never_runs(self):
        (self.repo / 'bash.bat').write_text('@echo hijacked> hijacked\n')
        env = {k: v for k, v in self.env.items() if k.upper() not in ('PATH', 'NODEFAULTCURRENTDIRECTORYINEXEPATH')}
        system32 = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32')
        self.env = {**env, 'PATH': os.pathsep.join([system32, os.environ['PATH']])}  # where `where bash` finds WSL's first
        code, out = self.run_script('--path=.', '--command', 'true')
        self.assertEqual((code, out.get('stage'), out.get('exit')), (0, 'build', 0), out)
        self.assertFalse((self.repo / 'hijacked').exists())
        empty = self.repo.parent / 'empty'
        empty.mkdir()
        self.env = {**env, 'PATH': str(empty)}
        code, out = self.run_script('--path=.', '--command', 'true')
        self.assertEqual(code, 2)
        self.assertIn('no bash.exe on PATH', out['error'])
        self.assertFalse((self.repo / 'hijacked').exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows temp dirs sit under the user name, which may hold a blank')
    def test_a_temp_dir_a_blank_would_split_is_refused_before_anything_is_made(self):
        spaced = self.repo.parent / 'John Smith'
        spaced.mkdir()
        self.env.update(TMP=str(spaced), TEMP=str(spaced))
        code, out = self.run_script('--path=.', '--command', 'touch <BUILD>/out')
        self.assertEqual(code, 2, out)
        self.assertIn('point TMP and TEMP at a plain path', out['error'])
        self.assertEqual(list(spaced.iterdir()), [])

    def job(self, command, wait, timeout=60, abandon=None, grace=1):
        """build.py --job on src.c in a job dir beside the repository, a stop's grace test-sized."""
        return self.run_script('--path=src.c', '--command', command, f'--job={self.repo.parent / "job"}', f'--wait-seconds={wait}',
                               f'--timeout-seconds={timeout}', *([f'--abandon-seconds={abandon}'] if abandon else []),
                               f'--stop-grace-seconds={grace}')

    def receipt(self, seconds=30):
        """The job's receipt once its runner wrote one."""
        end = time.monotonic() + seconds
        while not (self.repo.parent / 'job' / 'receipt.json').exists():
            self.assertLess(time.monotonic(), end, 'the runner wrote no receipt')
            time.sleep(0.2)
        return json.loads((self.repo.parent / 'job' / 'receipt.json').read_text())

    def started(self, *names):
        """The pids the build's native() children wrote, each seen running."""
        pids, end = [], time.monotonic() + 10
        for name in names:
            while not (self.repo.parent / name).exists():
                self.assertLess(time.monotonic(), end, f'the build started no {name}')
                time.sleep(0.05)
            pids.append(int((self.repo.parent / name).read_text()))
            self.assertTrue(pid_alive(pids[-1]), name)
        return pids

    def gone(self, pid):
        end = time.monotonic() + 10
        while pid_alive(pid):
            self.assertLess(time.monotonic(), end, f'process {pid} survived its build')
            time.sleep(0.2)

    def test_a_job_outlives_the_call_that_starts_it_and_each_call_waits_on_the_same_build(self):
        command = 'echo run >> ../count; sleep 1; touch <BUILD>/out'
        code, out = self.job(command, 0)
        self.assertEqual((code, out['state'], out['revision']), (0, 'running', self.base), out)
        self.assertEqual(set(out), {'state', 'revision', 'elapsed', 'seal'})
        self.assertEqual(self.job(command, 0, grace=7)[0], 0, 'an attaching call may name another grace')
        self.assertEqual(json.loads((self.repo.parent / 'job' / 'request.json').read_text())['stopGrace'], 1,
                         "but never changes the running job's")
        code, out = self.job(command, 30)
        self.assertEqual((code, out['state'], out['exit'], out['stage'], out['revision']), (0, 'done', 0, 'build', self.base), out)
        self.assertEqual(out['snapshot'], out['snapshotAfter'])
        self.assertEqual(self.job(command, 0)[1]['log'], out['log'], 'a later call reads the same receipt')
        self.assertEqual((self.repo.parent / 'count').read_text(), 'run\n', 'built once')
        # Other arguments in the same job are an error; changed sources build again, the old job set aside.
        code, out = self.job('true', 0)
        self.assertEqual(code, 2)
        self.assertIn('holds another request', out['error'])
        (self.repo / 'src.c').write_text('int changed;\n')
        code, out = self.job(command, 30)
        self.assertEqual((code, out['state']), (0, 'done'), out)
        self.assertEqual((self.repo.parent / 'count').read_text(), 'run\nrun\n')
        self.assertEqual(len(list(self.repo.parent.glob('job.*.old'))), 1)

    def silent(self):
        """The running job's runner, killed by hand, its heartbeat then old."""
        d = self.repo.parent / 'job'
        runner = json.loads((d / 'runner.json').read_text())['pid']
        os.kill(runner, signal.SIGTERM if os.name == 'nt' else signal.SIGKILL)
        self.gone(runner)
        os.utime(d / 'alive', (0, 0))
        return json.loads((d / 'request.json').read_text())['work']

    def test_a_runner_that_left_no_receipt_is_built_again_once_nothing_of_its_run_survives(self):
        # #688: every later call on DIR failed for good.
        slow = f"echo run >> ../count; [ -e ../quick ] || {{ {native('child')} & {SETSID}{native('escaped')} & wait; }}"
        self.assertEqual(self.job(slow, 0, timeout=600)[1]['state'], 'running')
        pids = self.started('child', 'escaped')
        made = self.silent()
        self.addCleanup(lambda: os.path.exists(made['log']) and os.remove(made['log']))
        code, out = self.job(slow, 0, timeout=600)
        self.assertEqual(code, 2, out)
        proc = os.path.isdir('/proc/self')
        self.assertIn('of its run still run' if proc else 'this host cannot show', out['error'])
        for pid in pids if proc else ():
            self.assertIn(str(pid), out['error'])
        self.assertEqual((self.repo.parent / 'count').read_text(), 'run\n', 'nothing built over a survivor')
        self.assertTrue(os.path.isdir(made['buildDir']))
        (self.repo.parent / 'quick').touch()
        for pid in pids:
            os.kill(pid, signal.SIGTERM if os.name == 'nt' else signal.SIGKILL)
        for pid in (*pids, json.loads((self.repo.parent / 'job' / 'child.json').read_text())['pid']):
            self.gone(pid)
        if not proc:  # nothing tells there that the run is over: DIR goes by hand
            self.assertEqual(self.job(slow, 0, timeout=600)[0], 2)
            build.windows.retry(lambda: shutil.rmtree(self.repo.parent / 'job'))
            self.addCleanup(shutil.rmtree, made['buildDir'], ignore_errors=True)
        code, out = self.job(slow, 30, timeout=600)
        self.assertEqual((code, out.get('state'), out.get('exit')), (0, 'done', 0), out)
        if not proc:
            return
        self.assertEqual((self.repo.parent / 'count').read_text(), 'run\nrun\n')
        self.assertEqual(len(list(self.repo.parent.glob('job.*.old'))), 1)
        self.assertFalse(os.path.exists(made['buildDir']) or os.path.exists(made['stageFile']), "the dead run's files stay")

    def test_a_start_that_fails_leaves_neither_the_job_nor_what_it_prepared(self):
        logs = self.repo.parent / 'logs'
        logs.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        argv = ['--path=src.c', '--command=true', f'--job={self.repo.parent / "job"}', '--wait-seconds=0', '--timeout-seconds=9']
        real = subprocess.Popen

        def no_runner(args, *a, **kw):
            if '--run-job' in args:
                raise OSError('no more processes')
            return real(args, *a, **kw)

        def full(path, value):
            raise OSError('disk full')
        for shell in ('bash', 'powershell'):  # no shell ever starts, so a host without PowerShell shows its script file going too
            for fault in (mock.patch.object(subprocess, 'Popen', no_runner), mock.patch.object(build.detached, 'write_json', full),
                          mock.patch.object(build, 'snapshot', side_effect=OSError('unreadable'))):
                with self.subTest(shell=shell, fault=fault.attribute), mock.patch.object(build, 'LOGS', logs), \
                        mock.patch.object(build, 'powershell', return_value='pwsh'), \
                        mock.patch.object(tempfile, 'tempdir', str(logs)), mock.patch.dict(os.environ, self.env, clear=True), \
                        fault, self.assertRaises((OSError, build.Unusable)):
                    build.collect([*argv, f'--shell={shell}'])
                self.assertFalse((self.repo.parent / 'job').exists())
                self.assertEqual(list(logs.iterdir()), [])

    def test_a_job_past_its_limit_is_killed_with_its_tree_and_reported_timed_out(self):
        # A child that ignores SIGTERM, and one in a session of its own, which no process-group kill reaches.
        command = f"trap '' TERM; {native('child')} & {SETSID}{native('escaped')} & wait"
        self.assertEqual(self.job(command, 0, timeout=4)[1]['state'], 'running')
        pids = self.started('child', 'escaped')
        code, out = self.job(command, 30, timeout=4)
        self.addCleanup(lambda: os.path.exists(out.get('log', '')) and os.remove(out['log']))
        self.assertEqual((code, out['state'], out['stage']), (0, 'timedOut', 'build'), out)
        if os.name != 'nt':  # Windows' taskkill /T may end the shell's children first, and `wait` then returns 0
            self.assertNotEqual(out['exit'], 0)
        for pid in pids:
            self.gone(pid)

    def test_a_job_no_call_waits_on_is_killed_with_its_tree(self):
        code, out = self.job(f'{native("child")} & {SETSID}{native("escaped")} & wait', 0, timeout=600, abandon=3)
        self.assertEqual((code, out['state']), (0, 'running'), out)
        pids = self.started('child', 'escaped')
        out = self.receipt()
        self.addCleanup(lambda: os.path.exists(out['log']) and os.remove(out['log']))
        self.assertEqual(out['state'], 'abandoned')
        for pid in pids:
            self.gone(pid)

    def test_a_build_that_survives_its_stop_is_reported_with_its_resources_left_to_it(self):
        # A shell stuck in uninterruptible I/O outlives SIGKILL: no unbounded wait, no cleanup under it.
        d = self.repo.parent / 'stuck'
        d.mkdir()
        (d / 'build').mkdir()
        uses = [str(d / 'build'), str(d / 'log')]
        b = {'buildDir': uses[0], 'log': uses[1], 'stageFile': str(d / 'stage'), 'uses': uses}
        (d / 'request.json').write_text(json.dumps({'request': {'timeoutSeconds': 1}, 'work': b, 'started': time.time() - 100,
                                                    'limit': 1, 'abandon': 900, 'stopGrace': 10}))
        (d / 'poll').touch()

        class Stuck:
            pid = 4242

            def poll(self):
                return None

            def wait(self, timeout=None):
                if timeout is None:
                    raise AssertionError('an unbounded wait on a process that survived its stop')
                raise subprocess.TimeoutExpired('sh', timeout)
        with mock.patch.object(build, 'spawn', return_value=Stuck()), mock.patch.object(build.detached, 'kill', return_value=[4242, 4343]), \
                mock.patch.object(build.detached, 'subreaper'):
            build.detached.run(build.Build(), d)
        receipt = json.loads((d / 'receipt.json').read_text())
        self.assertIn('[4242, 4343] still run', receipt['error'])
        self.assertEqual(receipt['survivors'], [4242, 4343])
        self.assertTrue((d / 'build').is_dir(), 'the build dir is left to the processes that may still use it')

    def test_a_stop_whose_survivor_still_runs_is_not_built_over_until_it_is_gone(self):
        command = 'echo run >> ../count; sleep 1; touch <BUILD>/out'
        self.assertEqual(self.job(command, 30)[1]['state'], 'done')
        survivor = subprocess.Popen(['sleep', '1000'])
        self.addCleanup(survivor.wait)
        self.addCleanup(survivor.kill)
        error = f'the build was stopped timedOut, and process(es) [{survivor.pid}] still run'
        (self.repo.parent / 'job' / 'receipt.json').write_text(json.dumps({'error': error, 'survivors': [survivor.pid]}))
        code, out = self.job(command, 0)
        self.assertEqual((code, out['error']), (2, error))
        self.assertEqual(((self.repo.parent / 'count').read_text(), list(self.repo.parent.glob('job.*.old'))), ('run\n', []), 'nothing built again')
        survivor.kill()
        survivor.wait()
        code, out = self.job(command, 30)
        self.assertEqual((code, out['state']), (0, 'done'), out)
        self.assertEqual(((self.repo.parent / 'count').read_text(), len(list(self.repo.parent.glob('job.*.old')))), ('run\nrun\n', 1))

    def test_refusals(self):
        for argv, why in [
            (['--command', 'true'], 'usage'),
            (['--path=.'], 'usage'),
            (['--path=.', '--rev', self.base, '--command', 'true'], 'usage'),
            (['--path=.', '--command', 'true', '--job=j', '--wait-seconds=0', '--timeout-seconds=1', '--stop-grace-seconds=0'],
             '--stop-grace-seconds'),
        ]:
            code, out = self.run_script(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn(why, out['error'])
        (self.repo / 'sub').mkdir()
        code, out = self.run_script('--path=.', '--command', 'true', cwd=self.repo / 'sub')
        self.assertEqual(code, 2)
        self.assertIn('run from the checkout top level', out['error'])


@unittest.skipUnless(build.windows.powershell(), 'needs Windows PowerShell (pwsh off Windows)')
class PowerShellBuildTest(unittest.TestCase):
    """--shell powershell: SETUP and CMD as Windows PowerShell code, for a Windows host that runs no bash."""
    setUp = BuildTest.setUp
    git = BuildTest.git
    job = BuildTest.job

    def run_script(self, *argv, cwd=None):
        return BuildTest.run_script(self, *argv, '--shell=powershell', cwd=cwd)

    def py(self, code):
        return f"& '{Path(sys.executable).as_posix()}' -c '{code}'"

    def test_the_build_runs_in_powershell_and_its_status_is_the_last_native_programs(self):
        (self.repo / 'src.c').write_text('int broken\n')
        # a temp dir of this test's own, so the logs dir holds only this build's files
        temp = self.repo.parent / 'temp'
        temp.mkdir()
        self.env = {**self.env, 'TMP': str(temp), 'TEMP': str(temp), 'TMPDIR': str(temp)}
        code, out = self.run_script('--path=.', '--command',
                                    "$null = New-Item -ItemType File -Path '<BUILD>/out'; "
                                    f"if ((Get-Content src.c) -ne 'int ok;') {{ {self.py('import sys; sys.exit(3)')} }}")
        self.assertEqual((code, out['stage'], out['exit'], out['revision']), (0, 'build', 3, self.base), out)
        self.assertNotIn('<BUILD>', out['command'])
        self.assertEqual(out['retained'], [])
        self.assertFalse(os.path.exists(out['buildDir']))
        log = Path(out['log']).read_text(encoding='utf-8', errors='replace')
        self.assertIn('$ $null = New-Item', log, 'the log shows the script')
        self.assertIn(f'\n{build.BUILD_MARK}\n', log, 'the build step announced itself')
        logs = temp / build.LOGS.name
        self.assertEqual(Path(out['log']).parent, logs)
        self.assertEqual(list(logs.glob('*.ps1')), [], 'no script file left behind')

    def test_a_temp_dir_holding_a_powershell_quote_is_refused_before_anything_is_made(self):
        # <BUILD> goes into the PowerShell source raw: a curly quote there would end a string
        for name in ('O’Brien', 'a“b'):
            with self.subTest(name=name):
                odd = self.repo.parent / name
                odd.mkdir()
                self.env = {**self.env, 'TMP': str(odd), 'TEMP': str(odd), 'TMPDIR': str(odd)}
                code, out = self.run_script('--path=.', '--command', "$null = New-Item -ItemType File -Path '<BUILD>/out'")
                self.assertEqual(code, 2, out)
                self.assertIn('holds a PowerShell quote: point TMP and TEMP at a plain path', out['error'])
                self.assertEqual(list(odd.iterdir()), [])

    def test_ps_quote_keeps_every_single_quote_powershell_reads_literal(self):
        for text in ("it's", 'a‘b’c', "‚'‛", "x'; Write-Output injected; #"):
            with self.subTest(text=text):
                done = subprocess.run([build.windows.powershell(), '-NoProfile', '-NonInteractive', '-Command',
                                       f'[Console]::OutputEncoding = [Text.Encoding]::UTF8; Write-Output {build.ps_quote(text)}'],
                                      capture_output=True, encoding='utf-8')
                self.assertEqual(done.stdout.strip(), text, done.stderr)

    def test_a_failed_cmdlet_fails_the_build_and_a_clean_one_passes(self):
        for command, status in (('Get-Item no-such-file', 1), ('Write-Output ok', 0), (self.py('pass'), 0),
                                # a later success masks no failed cmdlet; a native status is the last program's
                                ('Get-Item no-such-file; Write-Output after', 1),
                # a native program's stderr is no failed cmdlet
                (self.py('import sys; sys.stderr.write(chr(119) + chr(10))'), 0),
                                (f"{self.py('import sys; sys.exit(4)')}; Write-Output after", 4)):
            _, out = self.run_script('--path=.', '--command', command)
            self.assertEqual((out['stage'], out['exit']), ('build', status), command)

    def test_a_missing_tool_or_failed_setup_never_reaches_the_build_and_setup_reaches_it(self):
        for argv, stage, code in (
            (['--require=no-such-tool'], 'prerequisite', 127),
            (['--require=git', '--require=no-such-tool'], 'prerequisite', 127),
            (['--setup=exit 3'], 'setup', 3),
            (['--setup=Get-Item no-such-file'], 'setup', 1),
            (['--setup=Get-Item no-such-file; Write-Output after'], 'setup', 1),
            ([f"--setup={self.py('import sys; sys.exit(2)')}"], 'setup', 2),
        ):
            _, out = self.run_script('--path=.', *argv, '--command', "$null = New-Item -ItemType File -Path built")
            self.assertEqual((out['stage'], out['exit']), (stage, code), argv)
            self.assertFalse((self.repo / 'built').exists(), argv)
        _, out = self.run_script('--path=.', '--require=no-such-tool', '--command', 'Write-Output never')
        self.assertIn('missing tool: no-such-tool', Path(out['log']).read_text(encoding='utf-8', errors='replace'))
        (self.repo / 'empty').mkdir()
        for path in ('no-such-dir', 'empty'):
            _, out = self.run_script('--path=.', '--require-path=.git', f'--require-path={path}', '--command', 'Write-Output never')
            self.assertEqual((out['stage'], out['exit']), ('prerequisite', 127), out)
            self.assertIn(f'missing or empty: {path}', Path(out['log']).read_text(encoding='utf-8', errors='replace'))
        _, out = self.run_script('--path=.', "--setup=$env:PR_BABYSIT_T = 'set'", '--require=git',
                                 '--command', "if ($env:PR_BABYSIT_T -ne 'set') { exit 5 }")
        self.assertEqual((out['stage'], out['exit'], out['setup']), ('build', 0, "$env:PR_BABYSIT_T = 'set'"), out)

    def test_a_job_builds_detached_and_its_request_names_the_shell(self):
        command = "Add-Content -Path ../count -Value run; Start-Sleep 1"
        code, out = self.job(command, 60)
        self.assertEqual((code, out['state'], out['exit'], out['stage']), (0, 'done', 0, 'build'), out)
        self.assertEqual(json.loads((self.repo.parent / 'job' / 'request.json').read_text())['request']['shell'], 'powershell')
        self.assertEqual((self.repo.parent / 'count').read_text().split(), ['run'], 'built once')
        # the same job asked under bash is another request
        code, out = BuildTest.run_script(self, '--path=src.c', '--command', command, f'--job={self.repo.parent / "job"}',
                                         '--wait-seconds=0', '--timeout-seconds=60', '--stop-grace-seconds=1')
        self.assertEqual(code, 2)
        self.assertIn('holds another request', out['error'])

    @unittest.skipUnless(os.name == 'nt', 'console windows exist only on Windows')
    def test_a_job_builds_in_a_console_with_no_window(self):
        # a detached runner with no console left the build shell to open a visible one, which closing stopped the build;
        # the build prints 101 when its console has a visible window, 100 otherwise
        code, out = self.job(self.py('import ctypes; h = ctypes.windll.kernel32.GetConsoleWindow(); '
                                     'print(100 + int(bool(h) and bool(ctypes.windll.user32.IsWindowVisible(h))))'), 60)
        self.assertEqual((code, out['state'], out['exit']), (0, 'done', 0), out)
        lines = Path(out['log']).read_text(encoding='utf-8', errors='replace').split()
        self.assertIn('100', lines)
        self.assertNotIn('101', lines)


if __name__ == '__main__':
    unittest.main()
