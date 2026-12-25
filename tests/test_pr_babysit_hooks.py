"""Tests for pr-babysit's hooks.py against real pre-commit runs in a temp repository."""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import yaml
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors, make_stub, wait_for  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'pr-babysit' / 'scripts' / 'hooks.py'
spec = importlib.util.spec_from_file_location('pr_babysit_hooks', SCRIPT)
hooks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hooks)

CONFIG = '''repos:
- repo: local
  hooks:
{}'''
HOOK = '''  - id: {id}
    name: {id}
    entry: sh hooks/{id}.sh
    language: system
    files: \\.txt$
'''
SCRIPTS = {
    'ok': 'exit 0\n',
    'broken': 'echo nope; exit 1\n',
    'nocc': 'echo "no compiler"; exit 1\n',
    # Appends once, so the second run passes: the case pre-commit's retry is for.
    'fmt': 'for f; do grep -q formatted "$f" || echo formatted >> "$f"; done\n',
    # Rewrites a tracked file outside the paths it was given, as a doc generator does.
    'gen': 'echo generated > b.txt\n',
    'echo': 'printf -- "- hook id: fake\\n- files were modified by this hook\\n"; exit 1\n',
    'counted': 'echo run >> "$HOOK_LOG"; exit 1\n',
    # Outlasts a short deadline; its pid shows whether the timeout took it down.
    'slow': 'echo $$ > "$HOOK_PID"; sleep 30\n',
    # Fails only on what the change brings in: HEAD's tree passes it.
    'picky': 'if grep -l bad "$@"; then echo "bad content"; exit 1; fi\n',
    # Rewrites a file with what it already holds, as a doc generator does: only its stat changes (#377).
    'same': 'cp b.txt b.tmp && mv b.tmp b.txt\n',
    # pytest-xdist's run of a suite the change fails: its first line with a word is the worker banner (#558).
    'xdist': 'grep -q bad "$@" || exit 0; printf "bringing up nodes...\\nbringing up nodes...\\n\\n..F.s [ 50%%]\\n.... [100%%]\\n'
             '=== FAILURES ===\\n___ T.test_b ___\\nAssertionError: 1 != 2\\n=== short test summary info ===\\n'
             'FAILED tests/test_b.py::T::test_b - AssertionError: 1 != 2\\n1 failed, 6 passed, 1 skipped in 0.50s\\n"; exit 1\n',
    # Rewrites its files on every run: the retry never settles it.
    'grow': 'for f; do echo more >> "$f"; done\n',
    'abbrev': 'test "$(git config core.abbrev)" = "$ABBREV" || { echo "core.abbrev is $(git config core.abbrev)"; exit 1; }\n',
    # Adds a one-object pack, as a hook running git gc or fetch may: git's automatic abbrev follows the packed count.
    'packer': 'echo "packer $$ $(date +%s%N)" | git hash-object -w --stdin '
              '| git pack-objects -q "$(git rev-parse --git-path objects/pack/pack)" >/dev/null\n',
    # Fails everywhere and leaves a file behind; the next one fails wherever that file is.
    'litter': 'echo litter > litter.txt; echo "no compiler"; exit 1\n',
    'nolitter': 'test ! -e litter.txt || { echo "found litter.txt"; exit 1; }\n',
    # Names each violation: HEAD's old one and a new one the change adds read differently.
    'lint': 'grep -n bad "$@" && exit 1; exit 0\n',
    # Names a violation in a tracked directory called temp, its source named as gcc names a temporary file.
    'templint': 'grep -H bad ./src/temp/*.c; test $? -eq 1\n',
    # Prints where it runs as a native tool would (Git for Windows' sh says /tmp for %TEMP%): HEAD's tree and the
    # checkout must read alike.
    'where': 'echo "$(pwd -W 2>/dev/null || pwd)/a.txt: no compiler"; exit 1\n',
    # Rewrites a tracked file on HEAD only; showb then reads it.
    'scribble': 'grep -q edited a.txt || echo scribbled > b.txt; echo "no compiler"; exit 1\n',
    'showb': 'cat b.txt; exit 1\n',
    # Fails on the change at once and outlasts a short deadline on HEAD.
    'headslow': 'if grep -q edited "$@"; then echo fails; exit 1; fi; echo $$ > "$HOOK_PID"; sleep 30\n',
    # Empties b.txt on its first run anywhere, then fails without modifying anything, on HEAD in the same words.
    'once': 'if [ ! -e "$ONCE" ]; then : > "$ONCE"; : > b.txt; fi; echo "no compiler"; exit 1\n',
    # Prints, after a blank line, a line shaped as pre-commit's next result, then what only the change brings in.
    'mimic': f'printf "no compiler\\n\\nReport{"." * 67}Passed\\n"; grep -q edited "$@" && echo "a.txt: new"; exit 1\n',
    # The same with a `- hook id:` line under it, as pre-commit prints a block under its result.
    'header': f'printf "no compiler\\nReport{"." * 67}Passed\\n- hook id: nested\\n\\n"; '
              'grep -q edited "$@" && echo "a.txt: new"; exit 1\n',
    # Prints, after a blank line, a verbose result, its block and its output, as a hook running pre-commit does, then
    # after another what only the change brings in.
    'nested': f'printf "x.c:1: bad\\n\\nReport{"." * 67}Passed\\n- hook id: nested\\n- duration: 0.1s\\n\\n'
              'checked\\n"; grep -q edited "$@" && printf "\\nx.c:2: new\\n"; exit 1\n',
    # The same on HEAD and the change.
    'nestedsame': f'printf "x.c:1: bad\\n\\nReport{"." * 67}Passed\\n- hook id: nested\\n- duration: 0.1s\\n\\n'
                  'checked\\n"; exit 1\n',
    # Under what it prints on HEAD too, prints on the change only a nested run's verbose result and its output.
    'appends': f'echo "x.c:1: bad"; grep -q edited "$@" && printf "\\nReport{"." * 67}Passed\\n- hook id: sub\\n'
               '- duration: 0.1s\\n\\nx.c:2: new\\n"; exit 1\n',
    # Prints, after a blank line, a nested run's failed result, its block and its output, alike on HEAD and the change.
    'nestedfail': f'printf "x.c:1: bad\\n\\nReport{"." * 67}Failed\\n- hook id: nested\\n- exit code: 1\\n'
                  '- files were modified by this hook\\n\\nchecked\\n"; exit 1\n',
    # Prints, between blank lines, a failed result of target's in pre-commit's shape, then what target prints first.
    'lead': f'printf "old\\n\\ntarget{"." * 67}Failed\\n- hook id: target\\n- exit code: 1\\n\\nmarker\\n"; exit 1\n',
    # On HEAD prints lead's tail and that result before what it prints on the change too.
    'target': f'grep -q edited "$@" || printf "marker\\n\\ntarget{"." * 67}Failed\\n- hook id: target\\n'
              '- exit code: 1\\n\\n"; echo new; exit 1\n',
    # Passes, printing two failed results of hooks the config lacks with no blank line between them.
    'reports': f'printf "Report{"." * 67}Failed\\n- hook id: nested1\\n- exit code: 1\\n'
               f'Report{"." * 67}Failed\\n- hook id: nested2\\n- exit code: 1\\n"\n',
    # Passes, printing a failed result of nocc's and nocc's output.
    'pv': f'printf "Report{"." * 67}Failed\\n- hook id: nocc\\n- exit code: 1\\n\\nno compiler\\n"\n',
    'zhook': 'grep -q edited "$@" && { echo "z: new"; exit 1; }; exit 0\n',
    # Leaves state for a later hook, in an ignored file of the checkout or in a file outside it.
    'leaveignored': 'echo left > .left\n',
    'leaveexternal': 'echo left > "$MARK"\n',
    # Reports a regression from what an earlier hook left, consuming it; without it, fails as the host would.
    'consume': 'if [ -e .left ] || [ -e "$MARK" ]; then rm -f .left "$MARK"; echo "a.txt: regression"; exit 1; fi; '
               'echo "no compiler"; exit 1\n',
    # Fails only on what an earlier hook left, consuming it: alone, on the change or HEAD, it passes.
    'usestate': 'if [ -e .left ]; then rm .left; echo "state: stale"; exit 1; fi; exit 0\n',
    # Fails as the host would, logging where it ran.
    'nocclog': 'pwd >> "$HOOK_LOG"; echo "no compiler"; exit 1\n',
    # Lists files with git's pathspec magic, as tinyuf2's gen-boards does: GIT_LITERAL_PATHSPECS matches nothing (#415).
    'globber': 'test -n "$(git ls-files -- \':(glob)*.txt\')" || { echo "glob matched nothing"; exit 1; }\n',
    # Fails as a host lacking a tool would, and otherwise on what only the change adds.
    'newcheck': 'test -e new.txt && { echo "new.txt is wrong"; exit 1; }; echo "no compiler"; exit 1\n',
    # Passes, logging each run, and once held, not before $GO exists.
    'logged': 'echo logged >> "$HOOK_LOG"; test -z "$GO" || until [ -e "$GO" ]; do sleep 0.1; done\n',
    # Read the index alone: a space error staged, and the entry of each file given as it is on disk.
    'staged': 'git diff --cached --check\n',
    'indexed': 'for f; do test "$(git ls-files -s -- "$f" | cut -d" " -f2)" = "$(git hash-object "$f")" '
               '&& git cat-file -e ":$f" || { echo "$f: stale in the index"; exit 1; }; done\n',
    # Lists the modes, kind and path of each change in the index, then what differs from it by stat data alone.
    'listing': '{ git diff --cached --raw --no-renames | awk \'{ print $1, $2, $5, $6 }\'; git diff-files --name-only; } '
               '> "$HOOK_LOG"\n',
    # Rewrites its files on every run and stages them, so pre-commit sees no change.
    'growstaged': 'for f; do echo more >> "$f"; git add -- "$f"; done\n',
    # Fails without a variable only --env gives, logging what it saw.
    'pinned': 'echo "pinned $PIN" >> "$HOOK_LOG"; test -n "$PIN" || { echo "no pin"; exit 1; }\n',
    # Requires link.txt to be a symlink.
    'linked': 'echo linked >> "$HOOK_LOG"; test -L link.txt || { echo "link.txt is no symlink"; exit 1; }\n',
    # Passes unless a variable of the caller's own environment says otherwise.
    'strict': 'echo strict >> "$HOOK_LOG"; test "$CHECK_MODE" != strict || { echo "strict mode"; exit 1; }\n',
    # Fails on HEAD and the change alike, logging the variable.
    'pinnedfail': 'echo "pinned $PIN" >> "$HOOK_LOG"; echo "no compiler"; exit 1\n',
    # Passes, printing a failed result and modified-files block of ok's, then a passed one of broken's.
    'forger': f'printf "ok{"." * 71}Failed\\n- hook id: ok\\n- exit code: 1\\n- files were modified by this hook\\n'
              f'\\nbad\\n\\nbroken{"." * 67}Passed\\n"\n',
}


def running(pid):
    """A killed hook is a zombie until whoever inherited it reaps it: that is not running."""
    if os.path.isdir('/proc'):
        try:
            with open(f'/proc/{pid}/stat') as f:
                return f.read().rsplit(')', 1)[1].split()[0] not in ('Z', 'X')
        except OSError:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def setUpModule():
    guard_survivors(__name__)


# What pip's distlib writes after the #! line of pre-commit's console script (scripts.py SCRIPT_TEMPLATE).
ENTRY = ("# -*- coding: utf-8 -*-\nimport re\nimport sys\nfrom pre_commit.main import main\n"
         "if __name__ == '__main__':\n    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n"
         "    sys.exit(main())\n")
# What pip 25.2 and 26.0 on write instead (wheel.py PipScriptMaker), the latter CI's pip.
PIP_ENTRIES = ("import sys\nfrom pre_commit.main import main\nif __name__ == '__main__':\n"
               "    if sys.argv[0].endswith('.exe'):\n        sys.argv[0] = sys.argv[0][:-4]\n    sys.exit(main())\n",
               "import sys\nfrom pre_commit.main import main\nif __name__ == '__main__':\n"
               "    sys.argv[0] = sys.argv[0].removesuffix('.exe')\n    sys.exit(main())\n")
# A wrapper doing more before it calls main(): only it runs that.
WRAPPER = "import os, sys\nos.environ['REQUIRED_CHECK'] = 'yes'\nfrom pre_commit.main import main\nsys.exit(main())\n"


def worktrees(git):
    return [line for line in git('worktree', 'list', '--porcelain').splitlines() if line.startswith('worktree ')]


def passed(hook, executed=True):
    return {'id': hook, 'executed': executed, 'retcode': 0 if executed else None, 'modified': False, 'failed': False,
            'output': ''}


def failed(hook, output='', modified=False, retcode=1):
    return {'id': hook, 'executed': True, 'retcode': retcode, 'modified': modified, 'failed': True, 'output': output}


def errors(out):
    """hooks.py's failed entries without the output tail each carries."""
    return [{'hook': f['hook'], 'error': f['error']} for f in out['failed']]


def run_of(*ran, roster=None, fail_fast=False, everywhere=None):
    """(exit code, records) of a run hook_runner.py recorded: ran, each hook it ran in order (passed(), failed());
    roster, (id, alias) of each hook it selected, by default ran's; everywhere, (id, alias) of every hook at any stage,
    by default roster's."""
    roster = [(r['id'], '') for r in ran] if roster is None else roster
    everywhere = roster if everywhere is None else everywhere
    code = int(any(r['failed'] for r in ran))
    records = [{'record': 'start', 'version': '4.2.0', 'supported': True},
               {'record': 'hooks', 'hooks': [{'id': i, 'alias': a, 'stages': ['pre-commit']} for i, a in everywhere]},
               {'record': 'roster', 'failFast': fail_fast,
                'hooks': [{'id': i, 'alias': a, 'failFast': False} for i, a in roster]},
               *({'record': 'hook', 'index': n, **r} for n, r in enumerate(ran)), {'record': 'end', 'code': code}]
    return code, ''.join(json.dumps(r) + '\n' for r in records)


class RepoConfigTest(unittest.TestCase):
    def test_the_suite_hook_runs_for_a_change_to_any_tracked_file(self):
        config = yaml.safe_load((SCRIPT.parents[3] / hooks.CONFIG).read_text(encoding='utf-8'))
        hook = next(h for repo in config['repos'] for h in repo['hooks'] if h['id'] == 'skill-tests')
        # a path filter, or the default `types: [file]` that skips a symlink-only change, would leave a component untested
        self.assertTrue(hook.get('always_run'))


@unittest.skipUnless(shutil.which('pre-commit'), 'pre-commit is not installed')
class HooksTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / 'repo'
        self.repo.mkdir()
        self.env = git_env(PRE_COMMIT_HOME=str(Path(tmp.name) / 'cache'))
        self.git('init', '-q')
        (self.repo / 'hooks').mkdir()
        for name, body in SCRIPTS.items():
            (self.repo / 'hooks' / f'{name}.sh').write_text(body)
        (self.repo / 'a.txt').write_text('a\n')
        (self.repo / 'b.txt').write_text('b\n')

    def git(self, *argv):
        return subprocess.run(['git', *argv], cwd=self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def configure(self, *ids):
        if ids:
            (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(''.join(HOOK.format(id=i) for i in ids)))
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')

    def abbrev(self):
        """The length git abbreviates HEAD to here, unpinned."""
        return len(self.git('rev-parse', '--short', 'HEAD').strip())

    def run_script(self, *paths, cwd=None, env=None):
        done = subprocess.run([sys.executable, str(SCRIPT), *paths], cwd=cwd or self.repo,
                              env=env or self.env, capture_output=True, text=True)
        lines = done.stdout.splitlines()
        self.assertTrue(lines, f'hooks.py printed nothing (exit {done.returncode}); stderr:\n{done.stderr}')
        return done.returncode, json.loads(lines[-1])

    def snap(self, lines):
        return {line.split(' ', 2)[2]: line.split(' ', 2)[:2] for line in lines}

    def test_no_config_reports_hooks_not_run(self):
        self.configure()
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual(code, 0)
        self.assertEqual((out['ran'], out['passed'], out['modifiedBy']), (False, True, []))
        self.assertEqual((out['failed'], out['baselineFailed'], out['notRerun']), ([], [], []))
        self.assertEqual(out['before'], [' M a.txt'])
        self.assertEqual(out['before'], out['after'])
        self.assertEqual(self.snap(out['snapshotBefore'])['a.txt'][0], '644')
        self.assertEqual(out['snapshotBefore'], out['snapshotAfter'])

    def test_passing_hooks(self):
        self.configure('ok')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['ran'], out['passed'], out['modifiedBy']), (0, True, True, []))

    def test_a_modifying_hook_is_named_and_the_retry_decides(self):
        self.configure('fmt', 'gen')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual(code, 0)
        self.assertEqual((out['ran'], out['passed']), (True, True))
        self.assertEqual(out['modifiedBy'], ['fmt', 'gen'])
        self.assertEqual(out['after'], [' M a.txt', ' M b.txt'])
        before, after = self.snap(out['snapshotBefore']), self.snap(out['snapshotAfter'])
        self.assertNotEqual(before['a.txt'], after['a.txt'])
        self.assertNotIn('b.txt', before)
        self.assertEqual(after['b.txt'][1], self.git('hash-object', 'b.txt').strip())

    def test_a_failing_hook_that_modified_nothing_runs_once_on_the_change(self):
        # A second run repairs only what a hook rewrote (#140): the same failure again costs a whole slow pass.
        self.configure('counted')
        log = Path(self.repo.parent) / 'runs.log'
        code, out = self.run_script('a.txt', env={**self.env, 'HOOK_LOG': str(log)})
        self.assertEqual((code, out['ran'], out['passed'], out['modifiedBy']), (0, True, False, []))
        # the change's run, then HEAD's rerun of the hook alone in another tree; without fail_fast no pass follows
        self.assertEqual(log.read_text().splitlines(), ['run', 'run'])
        self.assertEqual(out['baselineFailed'], ['counted'])

    @unittest.skipIf(os.name == 'nt', 'POSIX process groups; Windows takes the tree with taskkill')
    def test_hooks_past_the_deadline_are_killed_and_reported(self):
        self.configure('slow')
        pid = Path(self.repo.parent) / 'hook.pid'
        code, out = self.run_script('--deadline-seconds', '2', 'a.txt', env={**self.env, 'HOOK_PID': str(pid)})
        self.assertEqual(code, 2)
        self.assertRegex(out['error'], r'pre-commit did not finish within 2 s')
        hook = int(pid.read_text())
        wait_for(self, lambda: not running(hook), f'the hook ({hook}) outlived the kill')

    @unittest.skipIf(os.name == 'nt', 'POSIX signals')
    def test_hooks_go_down_with_an_interrupted_or_terminated_run(self):
        self.configure('slow')
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig.name):
                pid = Path(self.repo.parent) / f'hook-{sig.name}.pid'
                proc = subprocess.Popen([sys.executable, str(SCRIPT), 'a.txt'], cwd=self.repo,
                                        env={**self.env, 'HOOK_PID': str(pid)}, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
                self.addCleanup(proc.kill)
                wait_for(self, lambda: pid.exists() and pid.read_text().strip(), 'the hook never started', 20)
                hook = int(pid.read_text())
                self.addCleanup(subprocess.run, ['kill', '-9', str(hook)], capture_output=True)
                proc.send_signal(sig)
                self.assertNotEqual(proc.wait(timeout=10), 0)
                wait_for(self, lambda: not running(hook), f'the hook ({hook}) outlived the {sig.name}')

    @unittest.skipUnless(shutil.which('setsid') and os.name != 'nt', 'needs setsid')
    def test_a_process_that_escapes_the_kill_does_not_hold_the_result(self):
        # pre-commit keeps a hook's output on its own pipes; a pre-commit whose child starts another session
        # and keeps ours outlives the group kill.
        self.configure('ok')
        bin_dir = Path(self.repo.parent) / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'pre-commit').write_text('#!/bin/sh\nsetsid sleep 30 &\necho $! > "$HOOK_PID"\nsleep 30\n')
        (bin_dir / 'pre-commit').chmod(0o755)
        pid = Path(self.repo.parent) / 'hook.pid'
        started = time.monotonic()
        env = {**self.env, 'HOOK_PID': str(pid), 'PATH': f"{bin_dir}{os.pathsep}{self.env['PATH']}"}
        code, out = self.run_script('--deadline-seconds', '2', 'a.txt', env=env)
        self.addCleanup(lambda: subprocess.run(['kill', '-9', pid.read_text().strip()], capture_output=True))
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(code, 2)
        self.assertRegex(out['error'], r'did not finish within 2 s .*may still be running')

    def worktrees(self):
        return worktrees(self.git)

    def test_a_hook_using_pathspec_magic_passes_the_pre_check_and_the_commit_alike(self):
        # #415: git --literal-pathspecs commit handed its hooks GIT_LITERAL_PATHSPECS=1; a caller's own reaches neither.
        self.configure('globber')
        subprocess.run(['pre-commit', 'install'], cwd=self.repo, env=self.env, check=True, capture_output=True)
        for n, env in enumerate((self.env, {**self.env, 'GIT_LITERAL_PATHSPECS': '1'})):
            with self.subTest(inherited='GIT_LITERAL_PATHSPECS' in env):
                (self.repo / 'a.txt').write_text(f'edited {n}\n')
                code, out = self.run_script('a.txt', env=env)
                self.assertEqual((code, out['passed'], out['failed']), (0, True, []), out)
                done = subprocess.run([sys.executable, str(SCRIPT.with_name('commits.py')), 'commit', 'a.txt'], cwd=self.repo,
                                      env=env, input='Fix\n', capture_output=True, text=True)
                line = json.loads(done.stdout.splitlines()[-1])
                self.assertEqual(line['committed'], True, line)
                self.assertEqual(self.git('show', '--name-only', '--format=', 'HEAD').split(), ['a.txt'])

    def test_a_failing_hook_is_named_with_its_first_line_and_rerun_on_head(self):
        # A host that cannot run a hook fails it on HEAD too: that is no evidence against the change (#378).
        self.configure('ok', 'broken')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['ran'], out['passed']), (0, True, False))
        self.assertEqual(out['failed'], [{'hook': 'broken', 'error': 'nope', 'tail': ['nope']}])
        self.assertEqual(out['baselineFailed'], ['broken'])
        self.assertEqual(len(self.worktrees()), 1, 'the HEAD worktree is removed')
        self.assertEqual(out['snapshotBefore'], out['snapshotAfter'])

    def test_a_runner_banner_is_passed_over_for_the_failing_test_and_the_output_tail_kept(self):
        self.configure('xdist')
        (self.repo / 'a.txt').write_text('bad\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], out['baselineFailed']), (0, False, []))
        self.assertEqual(errors(out), [{'hook': 'xdist', 'error': 'FAILED tests/test_b.py::T::test_b - AssertionError: 1 != 2'}])
        self.assertEqual(out['failed'][0]['tail'], [
            'bringing up nodes...', 'bringing up nodes...', '..F.s [ 50%]', '.... [100%]', '=== FAILURES ===', '___ T.test_b ___', 'AssertionError: 1 != 2',
            '=== short test summary info ===', 'FAILED tests/test_b.py::T::test_b - AssertionError: 1 != 2',
            '1 failed, 6 passed, 1 skipped in 0.50s'][-hooks.TAIL_LINES:])

    def test_a_consumed_failure_is_not_excused_by_matching_lone_reruns(self):
        # Alone, on the change and on HEAD, consume fails alike as the host would; in the ordered run it reported a
        # regression from what the earlier hook left, in an ignored file or outside the checkout, and consumed it.
        (self.repo / '.gitignore').write_text('.left\n')
        mark = Path(self.repo.parent) / 'mark'
        for leave in ('leaveignored', 'leaveexternal'):
            with self.subTest(leave):
                (self.repo / 'a.txt').write_text('a\n')
                (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(
                    HOOK.format(id=leave) + HOOK.format(id='consume')))
                self.git('add', '-A')
                self.git('commit', '-qm', leave)
                (self.repo / 'a.txt').write_text('edited\n')
                code, out = self.run_script('a.txt', env={**self.env, 'MARK': str(mark)})
                self.assertEqual((code, out['passed']), (0, False))
                self.assertEqual(errors(out), [{'hook': 'consume', 'error': 'a.txt: regression'}])
                self.assertEqual((out['baselineFailed'], out['notRerun']), ([], []))
                self.assertFalse(mark.exists() or (self.repo / '.left').exists())

    def test_a_failure_depending_on_an_earlier_hook_is_preserved(self):
        # usestate passes alone anywhere: only the ordered run, after leaveignored, fails it.
        (self.repo / '.gitignore').write_text('.left\n')
        self.configure('leaveignored', 'usestate')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'usestate', 'error': 'state: stale'}])
        self.assertEqual((out['baselineFailed'], out['notRerun']), ([], []))

    def remote(self, *manifest):
        """(uri, rev) of a hook repository whose manifest declares the hooks in manifest."""
        remote = Path(self.repo.parent) / 'remote'
        remote.mkdir()
        subprocess.run(['git', 'init', '-q'], cwd=remote, env=self.env, check=True)
        (remote / '.pre-commit-hooks.yaml').write_text(yaml.safe_dump(list(manifest)))
        for argv in (('add', '-A'), ('commit', '-qm', 'hooks')):
            subprocess.run(['git', *argv], cwd=remote, env=self.env, check=True)
        rev = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=remote, env=self.env, check=True, capture_output=True,
                             text=True).stdout.strip()
        return remote.as_uri(), rev

    def test_manifest_alias_hidden_by_fail_fast_is_not_excused(self):
        # nocclog fails alike on HEAD and its fail_fast stops the run before other, whose remote manifest alone
        # gives it the alias nocclog: SKIP=nocclog would skip other too, which the change breaks.
        uri, rev = self.remote({'id': 'other', 'name': 'other', 'entry': 'sh hooks/picky.sh', 'language': 'system',
                                'files': r'\.txt$', 'alias': 'nocclog'})
        (self.repo / '.pre-commit-config.yaml').write_text(
            CONFIG.format(HOOK.format(id='nocclog') + '    fail_fast: true\n')
            + f'- repo: {uri}\n  rev: {rev}\n  hooks:\n  - id: other\n')
        self.configure()
        (self.repo / 'a.txt').write_text('bad\n')
        log = Path(self.repo.parent) / 'runs.log'
        code, out = self.run_script('a.txt', env={**self.env, 'HOOK_LOG': str(log)})
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'nocclog', 'error': 'no compiler'}])
        self.assertEqual(out['baselineFailed'], [])
        self.assertEqual(out['notRerun'], [{'hook': 'nocclog', 'why': 'SKIP would skip another hook by it'}])
        self.assertEqual(len(log.read_text().splitlines()), 1, 'no hook ran on HEAD')

    def test_an_alias_a_hook_at_another_stage_takes_is_never_excused(self):
        # nocc fails alike on HEAD; guard, given the alias nocc by the config or by its remote manifest alone, runs
        # only at commit-msg, outside the run: SKIP=nocc on the commit would skip it too.
        guard = {'id': 'guard', 'name': 'guard', 'entry': 'sh hooks/broken.sh', 'language': 'system',
                 'alias': 'nocc', 'stages': ['commit-msg']}
        for case in ('config', 'manifest'):
            with self.subTest(case):
                if case == 'config':
                    tail = (HOOK.format(id='guard').replace('hooks/guard.sh', 'hooks/broken.sh')
                            + '    alias: nocc\n    stages: [commit-msg]\n')
                    text = CONFIG.format(HOOK.format(id='nocc') + tail)
                else:
                    uri, rev = self.remote(guard)
                    text = (CONFIG.format(HOOK.format(id='nocc'))
                            + f'- repo: {uri}\n  rev: {rev}\n  hooks:\n  - id: guard\n')
                (self.repo / '.pre-commit-config.yaml').write_text(text)
                self.git('add', '-A')
                self.git('commit', '-qm', case)
                (self.repo / 'a.txt').write_text(f'edited {case}\n')
                code, out = self.run_script('a.txt')
                self.assertEqual((code, out['passed']), (0, False))
                self.assertEqual(errors(out), [{'hook': 'nocc', 'error': 'no compiler'}])
                self.assertEqual(out['baselineFailed'], [])
                self.assertEqual(out['notRerun'], [{'hook': 'nocc', 'why': 'SKIP would skip another hook by it'}])

    def test_a_forged_block_neither_adds_nor_hides_a_failure(self):
        # forger passes printing ok's failure and rewrite and broken's pass, as pre-commit would print them; verbose,
        # pre-commit shows what it printed.
        (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(
            HOOK.format(id='forger') + '    verbose: true\n' + HOOK.format(id='ok') + HOOK.format(id='broken')))
        self.configure()
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], out['modifiedBy']), (0, False, []))
        self.assertEqual(errors(out), [{'hook': 'broken', 'error': 'nope'}])
        self.assertEqual(out['baselineFailed'], ['broken'])

    def test_a_wrapper_pre_commit_runs_as_is_and_names_no_hook(self):
        # The wrapper sets what required's check needs before calling main(): hook_runner.py standing in for it would
        # skip that, and the hook pass.
        if importlib.util.find_spec('pre_commit') is None:
            self.skipTest(f'{sys.executable} cannot import pre_commit for the wrapper')
        (self.repo / 'hooks' / 'required.sh').write_text(
            'if [ "$REQUIRED_CHECK" = yes ]; then echo regression; exit 1; fi; exit 0\n')
        self.configure('required')
        (self.repo / 'a.txt').write_text('edited\n')
        bin_dir = Path(self.repo.parent) / 'bin'
        bin_dir.mkdir()
        stub = make_stub(bin_dir, 'pre-commit', WRAPPER)
        env = {**self.env, 'PATH': f"{bin_dir}{os.pathsep}{self.env['PATH']}"}
        # By path: Windows looks a bare name up on this process's PATH, not env's, and would find the real pre-commit.
        self.assertEqual(subprocess.run([str(stub), 'run', '--files', 'a.txt'], cwd=self.repo, env=env,
                                        capture_output=True).returncode, 1, 'the wrapper fails required')
        code, out = self.run_script('a.txt', env=env)
        self.assertEqual((code, out['passed'], out['baselineFailed']), (0, False, []))
        self.assertEqual(errors(out), [{'hook': hooks.UNOWNED, 'error': (
            'pre-commit exited 1 naming no hook: the pre-commit on PATH is no entry hook_runner.py stands in for, '
            'so it ran as is')}])
        self.assertEqual(out['failed'][0]['tail'], [], 'no hook output to end with')

    @unittest.skipIf(os.name == 'nt', 'a #! entry script')
    def test_an_entry_unlike_pips_in_any_byte_runs_as_is(self):
        # Mismatched quotes, or pip's entry padded past what hooks.py reads and broken after: plain pre-commit fails
        # with a SyntaxError, so hook_runner.py must not stand in for either.
        self.configure('ok')
        (self.repo / 'a.txt').write_text('edited\n')
        bin_dir = Path(self.repo.parent) / 'bin'
        bin_dir.mkdir()
        env = {**self.env, 'PATH': f"{bin_dir}{os.pathsep}{self.env['PATH']}"}
        for case, body in (('quotes', ENTRY.replace("== '__main__'", '== "__main__\'')),
                           ('padded', ENTRY + ' ' * 4096 + '\ndef (\n')):
            with self.subTest(case):
                (bin_dir / 'pre-commit').write_text(f'#!{sys.executable}\n{body}')
                (bin_dir / 'pre-commit').chmod(0o755)
                plain = subprocess.run(['pre-commit', 'run', '--files', 'a.txt'], cwd=self.repo, env=env,
                                       capture_output=True, text=True)
                self.assertEqual(plain.returncode, 1)
                self.assertIn('SyntaxError', plain.stderr)
                code, out = self.run_script('a.txt', env=env)
                self.assertEqual((code, out['passed']), (0, False))
                self.assertEqual([f['hook'] for f in out['failed']], [hooks.UNOWNED])

    def configure_unfed(self, *ids, unfed=()):
        """configure() with each id in unfed given `pass_filenames: false`."""
        hooks = ''.join(HOOK.format(id=i) + ('    pass_filenames: false\n' if i in unfed else '') for i in ids)
        (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(hooks))
        self.configure()

    def test_a_hook_passed_no_filenames_runs_on_heads_files_for_a_change_that_only_adds_one(self):
        # #491: tinyusb's unit-test hook, pass_filenames false, failing for a ceedling the host lacks; the change adds
        # the only file it is given, which HEAD's tree lacks, so pre-commit skipped it there.
        self.configure_unfed('nocc', 'newcheck', 'scribble', 'broken', unfed=('nocc', 'newcheck', 'scribble'))
        (self.repo / 'new.txt').write_text('new\n')
        (self.repo / 'a.txt').write_text('edited\n')  # scribble rewrites b.txt on HEAD only
        code, out = self.run_script('new.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual([f['hook'] for f in out['failed']], ['nocc', 'newcheck', 'scribble', 'broken'])
        self.assertEqual((out['baselineFailed'], out['notRerun']), (['nocc'], []),
                         'only the identical failure is excused: newcheck fails otherwise on HEAD, scribble modifies a '
                         'file there, and broken is passed filenames, so HEAD has none to give it')
        self.assertEqual(len(self.worktrees()), 1, 'the HEAD worktree is removed')

    def test_a_head_run_that_modifies_files_is_not_excused(self):
        # scribble fails alike on HEAD but rewrites b.txt there, not on the change.
        self.configure('scribble')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], out['modifiedBy']), (0, False, []))
        self.assertEqual(errors(out), [{'hook': 'scribble', 'error': 'no compiler'}])
        self.assertEqual((out['baselineFailed'], out['notRerun']), ([], []))

    def test_the_runner_leaves_pre_commits_exit_status_files_and_stdout_as_they_are(self):
        # hook_runner.py only observes: the same run with and without it, and its records name what pre-commit did.
        found = hooks.pre_commit_python()
        self.assertIsNotNone(found, f"pre-commit's interpreter is not known from {shutil.which('pre-commit')}")
        python, entry = found
        path0 = entry if entry.lower().endswith('.exe') else os.path.dirname(entry)
        hook = HOOK.format
        config = CONFIG.format(hook(id='ok') + '    verbose: true\n' + hook(id='nocc').replace('\\.txt$', '\\.md$')
                               + hook(id='broken') + hook(id='fmt') + hook(id='picky') + '    alias: lint\n')
        cases = (('plain', config, [], {}), ('SKIP', config, [], {'SKIP': 'broken'}),
                 ('fail_fast', 'fail_fast: true\n' + config, [], {}), ('alias', config, ['lint'], {}))
        for case, text, select, env in cases:
            with self.subTest(case):
                runs = []
                for side in ('plain', 'runner'):
                    repo = Path(self.repo.parent) / f'{case}-{side}'
                    shutil.copytree(self.repo / 'hooks', repo / 'hooks')
                    (repo / 'a.txt').write_text('a\n')
                    (repo / '.pre-commit-config.yaml').write_text(text)
                    for argv in (('init', '-q'), ('add', '-A'), ('commit', '-qm', 'base')):
                        subprocess.run(['git', *argv], cwd=repo, env=self.env, check=True, capture_output=True)
                    (repo / 'a.txt').write_text('bad\n')
                    records = Path(self.repo.parent) / f'{case}.records'
                    records.write_text('')
                    argv = ['run', '--color', 'never', *select, '--files', 'a.txt']
                    command = ['pre-commit', *argv] if side == 'plain' else [*python, str(hooks.RUNNER), path0,
                                                                             str(records), *argv]
                    done = subprocess.run(command, cwd=repo, env={**self.env, **env}, capture_output=True)
                    status = subprocess.run(['git', 'status', '--porcelain'], cwd=repo, env=self.env,
                                            capture_output=True).stdout
                    # a verbose hook's duration differs between any two runs
                    stdout = re.sub(rb'- duration: [\d.]+s', b'- duration: #', done.stdout)
                    runs.append((done.returncode, stdout, status, (repo / 'a.txt').read_bytes()))
                self.assertEqual(runs[0], runs[1])
                roster, ran = hooks.attributed(records.read_text(encoding='utf-8'), runs[1][0])
                self.assertEqual([h['id'] for h in roster['hooks']], ['picky'] if select else
                                 ['ok', 'nocc', 'broken', 'fmt', 'picky'])
                self.assertEqual([(h['id'], h['alias']) for h in roster['everywhere']],
                                 [('ok', ''), ('nocc', ''), ('broken', ''), ('fmt', ''), ('picky', 'lint')])
                self.assertEqual([r['id'] for r in ran if r['failed']], {
                    'plain': ['broken', 'fmt', 'picky'], 'SKIP': ['fmt', 'picky'], 'fail_fast': ['broken'],
                    'alias': ['picky']}[case])
                self.assertEqual([r['id'] for r in ran if r['modified']], [] if case in ('fail_fast', 'alias')
                                 else ['fmt'])

    @unittest.skipIf(os.name == 'nt', 'POSIX process groups and a #! interpreter that is a script')
    def test_a_runner_that_never_starts_is_killed_at_the_deadline(self):
        self.configure('ok')
        bin_dir = Path(self.repo.parent) / 'bin'
        bin_dir.mkdir()
        pid = Path(self.repo.parent) / 'runner.pid'
        (bin_dir / 'python3').write_text('#!/bin/sh\necho $$ > "$HOOK_PID"\nexec sleep 30\n')
        (bin_dir / 'pre-commit').write_text(f'#!{bin_dir / "python3"}\n{ENTRY}')
        for name in ('python3', 'pre-commit'):
            (bin_dir / name).chmod(0o755)
        env = {**self.env, 'HOOK_PID': str(pid), 'PATH': f"{bin_dir}{os.pathsep}{self.env['PATH']}"}
        code, out = self.run_script('--deadline-seconds', '2', 'a.txt', env=env)
        self.assertEqual(code, 2)
        self.assertRegex(out['error'], r'pre-commit did not finish within 2 s \(run 1\)')
        runner = int(pid.read_text())
        wait_for(self, lambda: not running(runner), f'the runner ({runner}) outlived the kill')

    @unittest.skipIf(os.name == 'nt', 'POSIX signals')
    def test_a_run_cut_short_leaves_partial_records_and_names_no_hook(self):
        # The hook kills pre-commit under it: no end record, so nothing is attributed, retried or rerun on HEAD.
        (self.repo / 'hooks' / 'killer.sh').write_text('kill -9 $PPID\n')
        self.configure('nocc', 'killer')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], out['modifiedBy'], out['baselineFailed']), (0, False, [], []))
        self.assertEqual(errors(out), [{'hook': hooks.UNOWNED,
                                          'error': 'pre-commit exited -9 naming no hook: its records stop short'}])
        self.assertEqual(len(self.worktrees()), 1)

    def test_heads_tree_is_checked_out_without_the_repositorys_git_hooks(self):
        # A post-checkout hook failing, or writing into the tree, would fail or change the first rerun.
        self.configure('ok', 'broken')
        hook = self.repo / '.git' / 'hooks' / 'post-checkout'
        hook.write_text('#!/bin/sh\necho hooked > hooked.txt; exit 1\n')
        hook.chmod(0o755)
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out.get('error'), out['baselineFailed']), (0, None, ['broken']))
        self.assertEqual(len(self.worktrees()), 1)

    def test_heads_tree_is_reset_between_reruns_without_the_repositorys_git_hooks(self):
        # reset --hard updates HEAD through a ref transaction; a failing reference-transaction hook would fail it.
        self.configure('broken', 'nocc')
        hook = self.repo / '.git' / 'hooks' / 'reference-transaction'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out.get('error'), out['baselineFailed']), (0, None, ['broken', 'nocc']))
        self.assertEqual(len(self.worktrees()), 1)

    def test_each_head_rerun_starts_from_a_clean_head(self):
        # nolitter fails here only on what litter left: on HEAD it must not inherit litter's rerun.
        self.configure('litter', 'nolitter')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual([f['hook'] for f in out['failed']], ['litter', 'nolitter'])
        self.assertEqual(out['baselineFailed'], ['litter'])
        self.assertEqual(len(self.worktrees()), 1)

    def test_head_reruns_never_reach_the_checkout_a_callers_git_dir_names(self):
        # The resets between HEAD reruns, and the reruns, must act on HEAD's tree, not on what GIT_DIR names.
        self.configure('broken', 'litter')
        (self.repo / 'a.txt').write_text('edited\n')
        (self.repo / 'c.txt').write_text('staged\n')
        self.git('add', 'c.txt')
        (self.repo / 'd.txt').write_text('untracked\n')
        git_dir = self.repo / '.git'
        env = {**self.env, 'GIT_DIR': str(git_dir), 'GIT_WORK_TREE': str(self.repo),
               'GIT_INDEX_FILE': str(git_dir / 'index')}
        code, out = self.run_script('a.txt', env=env)
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(out['baselineFailed'], ['broken', 'litter'])
        self.assertEqual((self.repo / 'a.txt').read_text(), 'edited\n')
        self.assertEqual(self.git('diff', '--cached', '--name-only'), 'c.txt\n')
        self.assertEqual((self.repo / 'd.txt').read_text(), 'untracked\n')
        self.assertEqual(len(self.worktrees()), 1)

    def test_head_reruns_reach_an_object_store_a_callers_git_object_directory_names(self):
        # The tree shares the checkout's objects: without them its reset before the second rerun cannot resolve HEAD.
        self.configure('broken', 'litter')
        (self.repo / 'a.txt').write_text('edited\n')
        shutil.move(self.repo / '.git' / 'objects', self.repo.parent / 'objects')
        (self.repo / '.git' / 'objects').mkdir()
        # relative to the checkout, where HEAD's tree's commands do not run
        env = {**self.env, 'GIT_OBJECT_DIRECTORY': os.path.join('..', 'objects')}
        code, out = self.run_script('a.txt', env=env)
        self.assertEqual((code, out.get('error'), out.get('passed')), (0, None, False))
        self.assertEqual(out['baselineFailed'], ['broken', 'litter'])

    def test_each_head_rerun_starts_from_heads_tracked_files(self):
        # scribble rewrites b.txt on HEAD (so is not excused: pre-commit says it modified files there); showb must
        # read HEAD's b.txt, not scribble's.
        self.configure('scribble', 'showb')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual([f['hook'] for f in out['failed']], ['scribble', 'showb'])
        self.assertEqual(out['baselineFailed'], ['showb'])

    def test_a_hook_failing_on_head_in_other_words_is_not_excused(self):
        # HEAD already fails lint; the change adds a violation of its own.
        (self.repo / 'a.txt').write_text('old bad typo\n')
        self.configure('lint')
        (self.repo / 'a.txt').write_text('old bad typo\nnew bad regression\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'lint', 'error': '1:old bad typo'}])
        self.assertEqual(out['baselineFailed'], [])

    def test_a_new_violation_in_a_tracked_temp_directory_is_not_excused(self):
        # HEAD fails on ccdriver.c, the change on ccsensor.c: a lowercase cc name in a temp directory is a source.
        sources = self.repo / 'src' / 'temp'
        sources.mkdir(parents=True)
        (sources / 'ccdriver.c').write_text('bad\n')
        (sources / 'ccsensor.c').write_text('good\n')
        self.configure('templint')
        (sources / 'ccdriver.c').write_text('good\n')
        (sources / 'ccsensor.c').write_text('bad\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'templint', 'error': './src/temp/ccsensor.c:bad'}])
        self.assertEqual(out['baselineFailed'], [])

    def test_where_a_hook_runs_is_read_alike_on_head_and_the_checkout(self):
        self.configure('where')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], [f['hook'] for f in out['failed']]), (0, False, ['where']))
        self.assertEqual(out['baselineFailed'], ['where'])

    def test_an_id_entries_share_is_never_rerun_on_head(self):
        # pre-commit runs, and SKIP drops, every entry with the id: one failing on HEAD excuses none of the others.
        (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(
            HOOK.format(id='dup').replace('hooks/dup.sh', 'hooks/broken.sh')
            + HOOK.format(id='dup').replace('hooks/dup.sh', 'hooks/picky.sh')))
        self.configure()
        (self.repo / 'a.txt').write_text('bad\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], [f['hook'] for f in out['failed']]), (0, False, ['dup', 'dup']))
        self.assertEqual(out['baselineFailed'], [])
        self.assertEqual(out['notRerun'], [{'hook': 'dup', 'why': 'SKIP would skip another hook by it'}])

    def test_an_id_entries_share_is_never_excused_past_a_fail_fast_stop(self):
        # The first entry fails alike on HEAD and stops both runs; SKIP=dup would skip the second, which the change breaks.
        (self.repo / '.pre-commit-config.yaml').write_text('fail_fast: true\n' + CONFIG.format(
            HOOK.format(id='dup').replace('hooks/dup.sh', 'hooks/broken.sh')
            + HOOK.format(id='dup').replace('hooks/dup.sh', 'hooks/picky.sh')))
        self.configure()
        (self.repo / 'a.txt').write_text('bad\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'dup', 'error': 'nope'}])
        self.assertEqual(out['baselineFailed'], [])

    def test_a_hook_that_modified_files_in_any_run_is_never_excused(self):
        # The emptied b.txt would otherwise be committed with the hook skipped.
        self.configure('once')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt', env={**self.env, 'ONCE': str(Path(self.repo.parent) / 'once')})
        self.assertEqual((code, out['passed'], out['modifiedBy']), (0, False, ['once']))
        self.assertEqual(errors(out), [{'hook': 'once', 'error': 'no compiler'}])
        self.assertEqual(out['baselineFailed'], [])

    def test_a_head_rerun_past_the_deadline_is_killed_its_worktree_removed_and_the_failure_kept(self):
        self.configure('headslow')
        (self.repo / 'a.txt').write_text('edited\n')
        pid = Path(self.repo.parent) / 'hook.pid'
        # The deadline covers the change's run and `worktree add` too: Windows' slow pre-commit startup needs more.
        deadline = '20' if os.name == 'nt' else '6'
        code, out = self.run_script('--deadline-seconds', deadline, 'a.txt', env={**self.env, 'HOOK_PID': str(pid)})
        self.assertEqual((code, out['passed'], errors(out)), (0, False, [{'hook': 'headslow', 'error': 'fails'}]))
        self.assertEqual(([n['hook'] for n in out['notRerun']], out['baselineFailed']), (['headslow'], []))
        late = rf'did not finish within {deadline} s \((HEAD headslow|git worktree)\)'
        self.assertRegex(out['notRerun'][0]['why'], rf'^HEAD ran out of time: \S+ {late}')
        self.assertEqual(len(self.worktrees()), 1, 'the HEAD worktree is removed')
        # an MSYS pid is not a Windows one; no pid, the kill came before the hook started
        if os.name != 'nt' and pid.exists() and pid.read_text().strip():
            hook = int(pid.read_text())
            wait_for(self, lambda: not running(hook), f'the hook ({hook}) outlived the kill')

    def test_a_head_tree_git_cannot_check_out_leaves_the_failure_counted_and_unjudged(self):
        # A required smudge filter that fails stops `worktree add`; the change's failures must survive it.
        (self.repo / 'c.bin').write_text('c\n')
        (self.repo / '.gitattributes').write_text('c.bin filter=broken\n')
        for key, value in (('clean', 'cat'), ('smudge', 'false'), ('required', 'true')):
            self.git('config', f'filter.broken.{key}', value)
        self.configure('nocc')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], errors(out)), (0, False, [{'hook': 'nocc', 'error': 'no compiler'}]))
        self.assertEqual(([n['hook'] for n in out['notRerun']], out['baselineFailed']), (['nocc'], []))
        self.assertRegex(out['notRerun'][0]['why'], r'^HEAD could not judge it: git worktree: .*smudge filter')
        self.assertNotIn('\n', out['notRerun'][0]['why'])
        self.assertEqual(len(self.worktrees()), 1, 'the HEAD worktree is removed')

    def test_a_fail_fast_stop_at_an_excused_hook_still_runs_the_rest_on_the_change(self):
        self.configure('broken', 'picky')
        (self.repo / '.pre-commit-config.yaml').write_text(
            'fail_fast: true\n' + CONFIG.format(HOOK.format(id='broken') + HOOK.format(id='picky')))
        self.git('commit', '-qam', 'fail fast')
        (self.repo / 'a.txt').write_text('bad\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'broken', 'error': 'nope'}, {'hook': 'picky', 'error': 'a.txt'}])
        self.assertEqual(out['baselineFailed'], ['broken'])

    def test_a_hook_fail_fast_hid_that_fails_on_head_too_is_excused_in_turn(self):
        # Each stop hides the next hook: nocc fails on HEAD as well, picky only on the change.
        (self.repo / '.pre-commit-config.yaml').write_text(
            'fail_fast: true\n' + CONFIG.format(''.join(HOOK.format(id=i) for i in ('broken', 'nocc', 'picky'))))
        self.configure()
        (self.repo / 'a.txt').write_text('bad\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual([f['hook'] for f in out['failed']], ['broken', 'nocc', 'picky'])
        self.assertEqual(out['baselineFailed'], ['broken', 'nocc'])
        self.assertEqual(out['notRerun'], [], 'picky was rerun on HEAD and passed there')

    def test_an_id_another_hook_takes_as_its_alias_is_never_excused(self):
        # SKIP=broken would skip picky too (pre-commit matches aliases), and fail_fast stopped the run before it.
        picky = HOOK.format(id='picky') + '    alias: broken\n'
        (self.repo / '.pre-commit-config.yaml').write_text(
            'fail_fast: true\n' + CONFIG.format(HOOK.format(id='broken') + picky))
        self.configure()
        (self.repo / 'a.txt').write_text('bad\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'broken', 'error': 'nope'}])
        self.assertEqual(out['baselineFailed'], [])
        self.assertEqual(out['notRerun'], [{'hook': 'broken', 'why': 'SKIP would skip another hook by it'}])

    def test_a_hook_the_change_breaks_passes_on_head(self):
        self.configure('picky')
        (self.repo / 'a.txt').write_text('bad\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'picky', 'error': 'a.txt'}])
        self.assertEqual(out['baselineFailed'], [])
        self.assertEqual(len(self.worktrees()), 1)

    def test_what_a_hook_prints_after_a_result_line_of_its_own_is_compared_with_head(self):
        self.configure('mimic', 'ok')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'mimic', 'error': 'no compiler'}])
        self.assertEqual(out['baselineFailed'], [])

    def test_what_a_hook_prints_after_a_block_of_its_own_is_compared_with_head(self):
        self.configure('header', 'ok')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'header', 'error': 'no compiler'}])
        self.assertEqual(out['baselineFailed'], [])

    def test_what_a_hook_prints_after_a_verbose_result_of_its_own_is_compared_with_head(self):
        # HEAD's run of nested alone ends with its block; the change's line after it is no part of HEAD's output.
        for ids in (('nested', 'ok'), ('nested',)):
            with self.subTest(ids):
                (self.repo / 'a.txt').write_text('a\n')
                self.configure(*ids)
                (self.repo / 'a.txt').write_text('edited\n')
                code, out = self.run_script('a.txt')
                self.assertEqual((code, out['passed']), (0, False))
                self.assertEqual(errors(out), [{'hook': 'nested', 'error': 'x.c:1: bad'}])
                self.assertEqual(out['baselineFailed'], [])

    def test_a_verbose_result_a_hook_prints_alike_on_head_is_excused_with_it(self):
        self.configure('nestedsame', 'ok')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual(errors(out), [{'hook': 'nestedsame', 'error': 'x.c:1: bad'}])
        self.assertEqual(out['baselineFailed'], ['nestedsame'])

    def test_a_result_the_change_adds_under_heads_output_ends_it_only_naming_a_later_hook(self):
        # sub is no hook the config runs after appends: its result is one appends printed, x.c:2 its own.
        self.configure('appends', 'ok')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual(errors(out), [{'hook': 'appends', 'error': 'x.c:1: bad'}])
        self.assertEqual(out['baselineFailed'], [])

    def test_a_verbose_result_the_change_adds_naming_a_later_hook_never_ends_heads_output(self):
        # sub runs after appends, but appends may have printed its result too, x.c:2 then its own.
        (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(
            HOOK.format(id='appends') + HOOK.format(id='sub').replace('hooks/sub.sh', 'hooks/ok.sh')))
        self.configure()
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual(errors(out), [{'hook': 'appends', 'error': 'x.c:1: bad'}])
        self.assertEqual(out['baselineFailed'], [])

    def test_a_failed_result_a_hook_prints_alike_on_head_is_no_failure_of_a_hook_the_config_lacks(self):
        self.configure('nestedfail', 'ok')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], out['modifiedBy']), (0, False, []))
        self.assertEqual(errors(out), [{'hook': 'nestedfail', 'error': 'x.c:1: bad'}])
        self.assertEqual((out['baselineFailed'], out['notRerun']), (['nestedfail'], []))

    def test_a_failed_result_a_hook_prints_naming_a_configured_hook_never_hides_that_hooks_own(self):
        self.configure('lead', 'target')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'lead', 'error': 'old'}, {'hook': 'target', 'error': 'new'}])
        self.assertEqual(out['baselineFailed'], ['lead'])

    def test_a_failed_result_a_passing_hook_prints_never_hides_a_later_hooks_failure(self):
        verbose = HOOK.format(id='pv') + '    verbose: true\n'
        (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(verbose + HOOK.format(id='zhook')
                                                                         + HOOK.format(id='nocc')))
        self.configure()
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual([f['hook'] for f in out['failed']], ['zhook', 'nocc'])
        self.assertEqual(out['baselineFailed'], ['nocc'])

    def test_failed_results_a_passing_hook_prints_are_no_failures(self):
        verbose = HOOK.format(id='reports') + '    verbose: true\n'
        (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(verbose + HOOK.format(id='broken')))
        self.configure()
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual(errors(out), [{'hook': 'broken', 'error': 'nope'}])
        self.assertEqual(out['baselineFailed'], ['broken'])

    def test_hooks_failing_alike_on_head_are_each_excused_whatever_follows(self):
        (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(''.join(
            HOOK.format(id=i).replace(f'hooks/{i}.sh', 'hooks/nocc.sh') for i in ('aaa', 'bbb', 'ccc'))))
        self.configure()
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual(errors(out), [{'hook': i, 'error': 'no compiler'} for i in ('aaa', 'bbb', 'ccc')])
        self.assertEqual(out['baselineFailed'], ['aaa', 'bbb', 'ccc'])

    def test_a_verbose_hook_after_a_failure_ends_its_output_skipped_or_not(self):
        # pre-commit prints a verbose hook's `- hook id:` under its Skipped result too: no output of broken's.
        ok = HOOK.format(id='ok') + '    verbose: true\n'
        for case, hook, env in (('no files', ok.replace('\\.txt$', '\\.none$'), {}), ('SKIP', ok, {'SKIP': 'ok'}),
                                ('passed', ok, {})):
            with self.subTest(case):
                (self.repo / 'a.txt').write_text('a\n')
                (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(HOOK.format(id='broken') + hook))
                self.git('add', '-A')
                self.git('commit', '-qm', case, '--allow-empty')
                (self.repo / 'a.txt').write_text('edited\n')
                code, out = self.run_script('a.txt', env={**self.env, **env})
                self.assertEqual((code, errors(out)), (0, [{'hook': 'broken', 'error': 'nope'}]))
                self.assertEqual(out['baselineFailed'], ['broken'])

    def test_a_hook_head_does_not_configure_is_never_excused_by_it(self):
        # pre-commit refusing an unknown id exits 1 on HEAD, but that is not the hook failing there.
        self.configure('ok')
        (self.repo / '.pre-commit-config.yaml').write_text(CONFIG.format(HOOK.format(id='ok') + HOOK.format(id='broken')))
        code, out = self.run_script('a.txt', '.pre-commit-config.yaml')
        self.assertEqual((code, out['passed']), (0, False))
        self.assertEqual([f['hook'] for f in out['failed']], ['broken'])
        self.assertEqual(out['baselineFailed'], [])

    def test_a_hook_still_rewriting_files_is_not_rerun_on_head(self):
        self.configure('grow')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], out['modifiedBy']), (0, False, ['grow']))
        self.assertEqual(errors(out), [{'hook': 'grow', 'error': 'files were modified by this hook'}])
        self.assertEqual(out['baselineFailed'], [])
        self.assertEqual(out['notRerun'], [{'hook': 'grow', 'why': 'it modified files'}])
        self.assertEqual(len(self.worktrees()), 1)

    def test_hooks_run_with_the_checkouts_abbrev_and_a_same_content_rewrite_passes(self):
        # pre-commit compares `git diff` text around each hook: same's stat-only rewrite leaves it alike, pinned or
        # not. abbrev checks the hooks get the length the checkout abbreviates to, not a full one; the pack test
        # below is the one that fails unpinned (#377).
        self.configure('same', 'abbrev')
        (self.repo / 'a.txt').write_text('edited\n')
        code, out = self.run_script('a.txt', 'b.txt', env={**self.env, 'ABBREV': str(self.abbrev())})
        self.assertEqual((code, out['passed'], out['modifiedBy'], out['failed']), (0, True, [], []))

    def pack(self, count):
        """Add count blobs in one pack: 16383 packed objects abbreviate to 7 hex digits, 16384 to 8."""
        blobs = ''.join(f'blob\ndata {len(str(i)) + 1}\n{i}\n' for i in range(count))
        # Bytes: text mode writes '\n' as '\r\n' on Windows and corrupts the stream.
        subprocess.run(['git', 'fast-import', '--quiet'], input=blobs.encode(), cwd=self.repo, env=self.env, check=True,
                       capture_output=True)

    def test_a_hook_adding_a_pack_across_the_abbrev_boundary_is_no_modification(self):
        # Unpinned, the pack packer adds lengthens the unstaged diff's index hashes and pre-commit reports it
        # modified files (#377).
        self.pack(16383)
        self.configure('packer')
        (self.repo / 'a.txt').write_text('edited\n')
        self.assertEqual(self.abbrev(), 7)
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], out['modifiedBy'], out['failed']), (0, True, [], []))
        self.assertEqual(self.abbrev(), 8, 'the pack crossed the boundary')

    def test_markers_a_hook_prints_are_not_read_as_pre_commits(self):
        self.configure('echo')
        code, out = self.run_script('a.txt')
        self.assertEqual((code, out['passed'], out['modifiedBy']), (0, False, []))

    def test_deleted_and_renamed_paths_are_snapshotted(self):
        self.configure()
        self.git('mv', 'b.txt', 'c.txt')
        (self.repo / 'a.txt').unlink()
        code, out = self.run_script('a.txt')
        self.assertEqual(code, 0)
        snap = self.snap(out['snapshotBefore'])
        self.assertEqual(snap['a.txt'], ['absent', '-'])
        self.assertEqual(snap['b.txt'], ['absent', '-'])
        self.assertEqual(snap['c.txt'][0], '644')

    def test_files_in_a_new_directory_are_each_a_record_and_snapshotted(self):
        # One `?? new/` record matched no scope file and refused the fix (#322); a stray neighbour stays outside.
        self.configure()
        for f in ('new/x.txt', 'new/y.txt', 'stray/z.txt'):
            (self.repo / f).parent.mkdir(exist_ok=True)
            (self.repo / f).write_text(f'{f}\n')
        scope = ['new/x.txt', 'new/y.txt']
        code, out = self.run_script(*scope)
        self.assertEqual(code, 0)
        self.assertEqual(out['before'], ['?? new/x.txt', '?? new/y.txt', '?? stray/z.txt'])
        self.assertEqual([r[3:] for r in out['before'] if r[3:] not in scope], ['stray/z.txt'])
        self.assertEqual(set(self.snap(out['snapshotAfter'])), {*scope, 'stray/z.txt'})

    def test_an_executable_is_snapshotted_with_the_mode_git_commits(self):
        self.configure()
        if os.name == 'nt':
            self.git('update-index', '--chmod=+x', 'a.txt')  # Windows keeps the exec bit in the index alone
        else:
            os.chmod(self.repo / 'a.txt', 0o755)
        (self.repo / 'a.txt').write_text('edited\n')
        (self.repo / 'new.txt').write_text('new\n')
        code, out = self.run_script('a.txt', 'new.txt')
        self.assertEqual(code, 0)
        snap = self.snap(out['snapshotAfter'])
        self.git('add', '--', 'a.txt', 'new.txt')
        staged = {line.split('\t')[1]: line.split()[0][3:] for line in self.git('ls-files', '-s', '--', 'a.txt', 'new.txt').splitlines()}
        self.assertEqual({f: snap[f][0] for f in staged}, {'a.txt': '755', 'new.txt': '644'})
        self.assertEqual({f: snap[f][0] for f in staged}, staged, 'what git add commits')

    def test_a_symlink_checked_out_as_a_file_never_snapshots_as_the_mode_it_commits(self):
        self.configure()
        self.git('config', 'core.symlinks', 'false')  # Windows' default: the link is a file holding its target
        (self.repo / 'link').write_text('a.txt')
        self.git('update-index', '--add', '--cacheinfo', f"120000,{self.git('hash-object', '-w', 'link').strip()},link")
        self.git('commit', '-qm', 'link')
        (self.repo / 'link').write_text('b.txt')
        code, out = self.run_script('link')
        self.assertEqual(code, 0)
        self.git('add', '--', 'link')
        self.assertTrue(self.git('ls-files', '-s', '--', 'link').startswith('120000 '), 'git add keeps the symlink')
        self.assertEqual(self.snap(out['snapshotAfter'])['link'][0], '644', "never ls-tree's 000: the workflow refuses its commit")

    @unittest.skipIf(os.name == 'nt', 'Windows file names are Unicode: none is not UTF-8')
    def test_a_status_that_is_not_utf8_is_an_error(self):
        self.configure()
        (self.repo / b'bad\xff.c'.decode('utf-8', 'surrogateescape')).write_text('stray\n')
        code, out = self.run_script('a.txt')
        self.assertEqual(code, 2)
        self.assertIn('not UTF-8', out['error'])

    def test_refuses_outside_the_top_level(self):
        self.configure()
        code, out = self.run_script('a.txt', cwd=self.repo / 'hooks')
        self.assertEqual(code, 2)
        self.assertIn('top level', out['error'])

    def test_a_config_without_pre_commit_is_an_error(self):
        self.configure('ok')
        if os.name == 'nt':
            # Windows runs no symlinked git, and Git for Windows' launcher needs its own install around it.
            path = os.path.dirname(shutil.which('git'))
            if shutil.which('pre-commit', path=path):
                self.skipTest(f'pre-commit sits beside git in {path}')
        else:
            path = self.repo.parent / 'bin'
            path.mkdir()
            (path / 'git').symlink_to(shutil.which('git'))
        code, out = self.run_script('a.txt', env={**self.env, 'PATH': str(path)})
        self.assertEqual(code, 2)
        self.assertIn('pre-commit is not installed', out['error'])

    def test_no_paths_is_a_usage_error(self):
        code, out = self.run_script()
        self.assertEqual(code, 2)
        self.assertIn('usage', out['error'])


@unittest.skipUnless(shutil.which('pre-commit'), 'pre-commit is not installed')
class EvidenceTest(unittest.TestCase):
    """hooks.py --evidence, --env and --job, and what commits.py's commit makes of them."""
    git = HooksTest.git
    run_script = HooksTest.run_script

    def setUp(self):
        HooksTest.setUp(self)
        self.log = self.repo.parent / 'runs.log'
        self.env['HOOK_LOG'] = str(self.log)
        self.evidence = self.repo.parent / 'evidence.json'

    def configure(self, *ids, later='', types=()):
        """Hooks ids at the pre-commit stage alone, the YAML of later after them, and git hooks of types installed."""
        config = CONFIG.format(''.join(HOOK.format(id=i) + '    stages: [pre-commit]\n' for i in ids) + later)
        (self.repo / '.pre-commit-config.yaml').write_text(config)
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')
        for t in ('pre-commit', *types):
            subprocess.run(['pre-commit', 'install', '-t', t], cwd=self.repo, env=self.env, check=True, capture_output=True)
        (self.repo / 'a.txt').write_text('edited\n')

    def commit(self, *argv, env=None):
        done = subprocess.run([sys.executable, str(SCRIPT.with_name('commits.py')), 'commit', *argv], cwd=self.repo,
                              env=env or self.env, input='Fix\n', capture_output=True, text=True)
        return done.returncode, json.loads(done.stdout.splitlines()[-1])

    def runs(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def prove(self, *argv, env=None):
        self.evidence.unlink(missing_ok=True)
        code, out = self.run_script(*argv, f'--evidence={self.evidence}', 'a.txt', env=env)
        self.assertEqual(code, 0, out)
        return out

    def test_a_commit_runs_only_the_hooks_its_evidence_does_not_cover(self):
        # #659: the installed hook ran the same slow suite a second time, inside the commit's one bounded call.
        self.configure('logged', 'nocclog', later="""  - id: message
    name: message
    entry: sh -c 'echo message >> "$HOOK_LOG"'
    language: system
    stages: [commit-msg]
""", types=('commit-msg',))
        out = self.prove()
        self.assertEqual((out['baselineFailed'], out['covers'], out['evidence']),
                         (['nocclog'], ['nocclog', 'logged'], self.evidence.as_posix()))
        self.log.unlink()
        code, line = self.commit(f'--evidence={self.evidence}', 'a.txt')
        self.assertEqual((code, line['committed']), (0, True), line)
        self.assertEqual(self.runs(), ['message'])

    def test_a_covered_hook_that_also_runs_at_a_later_stage_runs_again(self):
        self.configure(later=HOOK.format(id='logged').replace(r"\.txt$", "''") + '    always_run: true\n', types=('commit-msg',))
        self.prove()
        self.log.unlink()
        self.assertEqual(self.commit(f'--evidence={self.evidence}', 'a.txt')[1]['committed'], True)
        self.assertEqual(self.runs(), ['logged', 'logged'], 'at pre-commit, and on the message, which no evidence is of')

    def test_a_hook_that_failed_on_the_change_is_not_covered_and_stops_the_commit(self):
        self.configure('logged', 'picky')
        (self.repo / 'a.txt').write_text('bad\n')
        self.assertEqual(self.prove()['covers'], ['logged'])
        code, line = self.commit(f'--evidence={self.evidence}', 'a.txt')
        self.assertEqual((code, line['committed']), (0, False))
        self.assertIn('bad content', line['detail'])
        self.assertEqual(self.runs(), ['logged'])

    def test_evidence_is_of_the_content_the_last_run_saw(self):
        # pre-commit tells no change a hook stages: the hook passes, and what ran before it judged the old text.
        self.configure('logged', 'growstaged')
        (self.repo / 'a.txt').write_text('a\n')
        (self.repo / 'new.txt').write_text('new\n')
        code, out = self.run_script(f'--evidence={self.evidence}', 'new.txt')
        self.assertEqual((code, out['passed']), (0, True), out)
        code, line = self.commit(f'--evidence={self.evidence}', 'new.txt')
        self.assertEqual((code, line['committed']), (0, False))
        self.assertIn('content changed since the hooks last ran on it: new.txt', line['detail'])

    def test_evidence_is_of_the_index_the_commit_gives_its_hooks(self):
        self.configure('staged', 'indexed')
        (self.repo / 'b.txt').write_text('staged beside\n')
        self.git('add', 'b.txt')
        index = self.git('ls-files', '-s')
        # bytes: git's whitespace check takes the \r of a text-mode line end on Windows for trailing whitespace
        for name, text, covers in (('a.txt', b'trailing \n', ['indexed']), ('new.txt', b'trailing \n', ['indexed']),
                                   ('a.txt', b'clean\n', ['staged', 'indexed']),
                                   ('new.txt', b'clean\n', ['staged', 'indexed'])):
            with self.subTest(name, text=text):
                (self.repo / name).write_bytes(text)
                self.evidence.unlink(missing_ok=True)
                out = self.run_script(f'--evidence={self.evidence}', name)[1]
                self.assertEqual((out['covers'], out['passed'], out['baselineFailed']),
                                 (covers, len(covers) == 2, []), out)
                self.assertEqual(self.git('ls-files', '-s'), index, "the checkout's index is as it was")
                (self.repo / name).unlink()
                self.git('restore', '--source=HEAD', '--', 'a.txt')
        self.git('reset', '-q', '--hard')
        (self.repo / 'a.txt').write_bytes(b'clean\n')
        self.prove()
        line = self.commit(f'--evidence={self.evidence}', 'a.txt')[1]
        self.assertTrue(line['committed'], 'the private index is no part of the environment the evidence binds')

    def test_the_index_is_made_anew_for_the_retry(self):
        self.configure('fmt', 'indexed')
        out = self.prove()
        self.assertEqual((out['passed'], out['modifiedBy'], out['covers']), (True, ['fmt'], ['fmt', 'indexed']), out)

    def test_the_index_holds_each_kind_of_change_and_nothing_else(self):
        self.configure(later=HOOK.format(id='listing') + '    stages: [pre-commit]\n    always_run: true\n')
        for name in ('gone', 'old', 'mode', 'kind', 'sparse', 'dir/in', 'staged', 'touched'):
            path = self.repo / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(f'{name}\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'files', '--no-verify')
        (self.repo / 'gone').unlink()
        self.git('rm', '-q', '--cached', 'gone')    # a deletion already staged
        (self.repo / 'old').rename(self.repo / 'new')
        shutil.rmtree(self.repo / 'dir')
        (self.repo / 'dir').write_text('a file now\n')
        (self.repo / 'staged').write_text('beside\n')
        self.git('add', 'staged')
        self.git('update-index', '--skip-worktree', 'sparse')
        (self.repo / 'sparse').unlink()
        os.utime(self.repo / 'touched', (1, 1))
        want = {'gone': ':100644 000000 D', 'old': ':100644 000000 D', 'new': ':000000 100644 A',
                'dir': ':000000 100644 A', 'dir/in': ':100644 000000 D'}
        if os.name != 'nt':
            (self.repo / 'mode').chmod(0o755)
            (self.repo / 'kind').unlink()
            (self.repo / 'kind').symlink_to('b.txt')
            want |= {'mode': ':100644 100755 M', 'kind': ':100644 120000 T'}
        code, out = self.run_script(f'--evidence={self.evidence}', *want)
        self.assertEqual((code, out['passed']), (0, True), out)
        # what the commit leaves out is unstaged there; a file only touched, or left out of the checkout, is no change
        self.assertEqual(sorted(self.runs()), sorted([*(f'{change} {path}' for path, change in want.items()), 'staged']))

    def test_evidence_of_anything_else_is_refused_naming_what_and_nothing_is_committed(self):
        self.configure('logged')
        other = 'edited after\n'
        changes = [
            ('content changed since the hooks last ran on it: a.txt', lambda: (self.repo / 'a.txt').write_text(other), {}, ['a.txt']),
            ('content changed since the hooks last ran on it: new.txt', lambda: (self.repo / 'new.txt').write_text(''), {}, ['a.txt']),
            ('the hooks ran on a.txt, not a.txt, b.txt', lambda: None, {}, ['a.txt', 'b.txt']),
            ('.pre-commit-config.yaml changed', lambda: (self.repo / hooks.CONFIG).write_text('repos: []\n'), {}, ['a.txt']),
            ('SKIP changed since', lambda: None, {'SKIP': 'x'}, ['a.txt']),
            ('--env gives another PIN', lambda: None, {}, ['--env=PIN=2', 'a.txt']),
            ('does not match its seal', lambda: self.evidence.write_text(
                self.evidence.read_text().replace('"excused": []', '"excused": ["logged"]')), {}, ['a.txt']),
            ('is unreadable', self.evidence.unlink, {}, ['a.txt']),
            ('holds no hook evidence', lambda: self.evidence.write_text('{}'), {}, ['a.txt']),
            # last: the evidence, made once, is of the HEAD this one moves
            ('HEAD is', lambda: self.git('commit', '-q', '--no-verify', '--allow-empty', '-m', 'moved'), {}, ['a.txt']),
        ]
        self.prove('--env=PIN=1')
        evidence = self.evidence.read_bytes()
        for why, change, env, argv in changes:
            with self.subTest(why):
                self.git('checkout', '-q', '--', '.')
                self.git('clean', '-qfd')
                (self.repo / 'a.txt').write_text('edited\n')
                self.evidence.write_bytes(evidence)
                change()
                head, ran = self.git('rev-parse', 'HEAD'), self.runs()
                argv = argv if argv[0].startswith('--env') else ['--env=PIN=1', *argv]
                code, line = self.commit(f'--evidence={self.evidence}', *argv, env={**self.env, **env})
                self.assertEqual((code, line['committed']), (0, False), line)
                self.assertIn('the hook evidence is refused', line['detail'])
                self.assertIn(why, line['detail'])
                self.assertEqual((self.git('rev-parse', 'HEAD'), self.runs()), (head, ran), 'no commit, no hook run')
                self.assertEqual(self.git('diff', '--cached', '--name-only'), '')

    @unittest.skipIf(os.name == 'nt', 'needs a symlink')
    def test_a_symlink_replaced_by_a_file_of_its_targets_bytes_is_other_content(self):
        self.configure(later=HOOK.format(id='linked') + '    stages: [pre-commit]\n    always_run: true\n')
        link = self.repo / 'link.txt'
        for retarget in (False, True):
            with self.subTest(retarget=retarget):
                (self.repo / 'b.txt').write_text('a\n')
                (self.repo / 'a.txt').write_text('a\n')
                link.unlink(missing_ok=True)
                link.symlink_to('a.txt')
                self.evidence.unlink(missing_ok=True)
                self.git('add', 'b.txt')
                self.git('commit', '-qm', 'same bytes', '--no-verify', '--allow-empty')
                out = self.run_script(f'--evidence={self.evidence}', 'link.txt')[1]
                self.assertEqual((out['passed'], out['covers']), (True, ['linked']), out)
                self.assertRegex(' '.join(out['snapshotAfter']), r'^644 [0-9a-f]{40} link\.txt$', 'the line the workflow parses is as it was')
                link.unlink()
                if retarget:
                    link.symlink_to('b.txt')
                else:
                    link.write_text('a\n')
                line = self.commit(f'--evidence={self.evidence}', 'link.txt')[1]
                self.assertFalse(line['committed'])
                self.assertIn('content changed since the hooks last ran on it: link.txt', line['detail'])

    def contents(self, *paths):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        with mock.patch.dict(os.environ, self.env, clear=True):
            return hooks.contents(paths)

    def test_contents_are_what_git_would_record(self):
        self.configure('logged')
        inner = self.repo / 'sub'
        in_sub = lambda *argv: subprocess.run(['git', *argv], cwd=inner, env=self.env, check=True, capture_output=True, text=True).stdout.strip()
        for d in (inner, self.repo / 'nested'):
            d.mkdir()
            subprocess.run(['git', 'init', '-q'], cwd=d, env=self.env, check=True)
        in_sub('commit', '-q', '--allow-empty', '-m', 'one')
        self.git('add', 'sub')
        self.git('commit', '-qm', 'sub', '--no-verify')
        in_sub('commit', '-q', '--allow-empty', '-m', 'two')
        (self.repo / 'b.txt').unlink()
        (self.repo / 'hooks' / 'ok.sh').chmod(0o755)
        want = {'a.txt': f"100644 {self.git('hash-object', 'a.txt').strip()}", 'b.txt': 'absent -', 'nested/': 'repository -',
                'sub': f"160000 {in_sub('rev-parse', 'HEAD')}"}
        if os.name != 'nt':
            want['hooks/ok.sh'] = f"100755 {self.git('hash-object', 'hooks/ok.sh').strip()}"
        before = self.git('count-objects')
        got = {line.split(' ', 2)[2]: line.rsplit(' ', 1)[0] for line in self.contents('a.txt')}
        self.assertEqual(got, want)
        self.assertEqual(self.git('count-objects'), before, 'no object written')
        self.assertEqual(self.git('diff', '--cached', '--name-only'), '', 'nor anything staged')
        # What a submodule holds beside its commit is in no line, so no evidence may stand on it.
        self.evidence.unlink(missing_ok=True)
        (inner / 'loose.txt').write_text('x')
        self.git('checkout', '-q', '--', 'b.txt', 'hooks')
        (self.repo / 'nested').rename(self.repo.parent / 'nested')
        self.run_script(f'--evidence={self.evidence}', 'a.txt', 'sub')
        self.assertIn('uncommitted changes in submodule(s) sub', self.commit(f'--evidence={self.evidence}', 'a.txt', 'sub')[1]['detail'])

    def test_a_symlink_checked_out_as_a_file_is_bound_as_the_symlink_git_keeps(self):
        self.configure('logged')
        blob = subprocess.run(['git', 'hash-object', '-w', '--stdin'], cwd=self.repo, env=self.env, input='a.txt', check=True,
                              capture_output=True, text=True).stdout.strip()
        self.git('config', 'core.symlinks', 'false')
        self.git('update-index', '--add', '--cacheinfo', f'120000,{blob},link.txt')
        self.git('commit', '-qm', 'link', '--no-verify')
        (self.repo / 'link.txt').write_text('b.txt')
        self.assertIn(f"120000 {self.git('hash-object', 'link.txt').strip()} link.txt", self.contents('link.txt'))

    def test_any_inherited_variable_binds_the_evidence_but_those_of_one_shell_call(self):
        self.configure('strict')
        secret = {**self.env, 'CHECK_MODE': 'lenient', 'TOKEN': 'hunter2'}
        self.prove(env=secret)
        self.assertNotIn('hunter2', self.evidence.read_text(), 'a value is never written')
        for why, then in (('added', {**secret, 'NEW': '1'}), ('removed', {k: v for k, v in secret.items() if k != 'TOKEN'}),
                          ('changed', {**secret, 'CHECK_MODE': 'strict'})):
            with self.subTest(why):
                ran, line = self.runs(), self.commit(f'--evidence={self.evidence}', 'a.txt', env=then)[1]
                self.assertEqual((line['committed'], self.runs()), (False, ran), line)
                self.assertIn({'added': 'NEW', 'removed': 'TOKEN', 'changed': 'CHECK_MODE'}[why], line['detail'])
        # a job's mark as Windows' os.environ has it, its id in upper case
        mark = f'{hooks.detached.MARK}0123456789ABCDEF'
        call = dict.fromkeys(('_', 'SHLVL', 'PWD', 'OLDPWD', '__CLAUDE_CC_COMMAND_TEXT', mark), 'other')
        line = self.commit(f'--evidence={self.evidence}', 'a.txt', env={**secret, **call})[1]
        self.assertTrue(line['committed'], line)

    def test_evidence_of_hooks_that_saw_a_change_the_commit_leaves_out_is_refused(self):
        self.configure('logged')
        (self.repo / 'b.txt').write_text('other\n')
        self.prove()
        self.assertIn('beside changes the commit leaves out: b.txt', self.commit(f'--evidence={self.evidence}', 'a.txt')[1]['detail'])

    def test_evidence_of_another_pre_commit_is_refused(self):
        self.configure('logged')
        self.prove()
        found = json.loads(self.evidence.read_text())
        del found['seal']
        found['preCommit']['version'] = 'pre-commit 1.0.0'
        self.evidence.write_text(json.dumps(hooks.sealed(found)))
        self.assertIn('pre-commit 1.0.0', self.commit(f'--evidence={self.evidence}', 'a.txt')[1]['detail'])
        self.prove()
        script = self.repo / '.git' / 'hooks' / 'pre-commit'
        script.write_text(script.read_text().replace('--config=.pre-commit-config.yaml', '--config=other.yaml'))
        self.assertIn('the installed pre-commit hook reads other.yaml', self.commit(f'--evidence={self.evidence}', 'a.txt')[1]['detail'])

    def test_an_installed_hook_of_another_pre_commit_version_is_refused(self):
        script = Path(self.repo.parent) / 'pre-commit'
        text = f"#!/bin/sh\n# {hooks.INSTALLED}\nINSTALL_PYTHON='{sys.executable}'\nARGS=(hook-impl --config={hooks.CONFIG} --hook-type=pre-commit)\n"
        script.write_text(text)
        bound = {'preCommit': {'python': ['/usr/bin/python9'], 'version': 'pre-commit 4.2.0'}}
        for runs, want in (('pre-commit 4.2.0', ''), ('pre-commit 3.0.0', 'the installed hook runs pre-commit 3.0.0, not pre-commit 4.2.0')):
            with mock.patch.object(hooks, 'installed', return_value=script), mock.patch.object(hooks, 'version', return_value=runs):
                self.assertEqual(hooks.other_pre_commit(bound, 60, time.monotonic()), want)
        with mock.patch.object(hooks, 'installed', return_value=script):
            script.write_text(text.replace('ARGS=', 'ELSE='))
            self.assertIn('does not say which pre-commit', hooks.other_pre_commit(bound, 60, time.monotonic()))
            script.write_text('#!/bin/sh\nexit 0\n')
            self.assertEqual(hooks.other_pre_commit(bound, 60, time.monotonic()), '', "not pre-commit's script")

    def test_evidence_never_replaces_a_file(self):
        self.configure('logged')
        self.evidence.write_text('earlier')
        code, out = self.run_script(f'--evidence={self.evidence}', 'a.txt')
        self.assertEqual((code, self.runs(), self.evidence.read_text()), (2, [], 'earlier'))
        self.assertIn('already exists', out['error'])

    def test_a_given_environment_reaches_the_change_heads_rerun_and_the_commit(self):
        # #638: only a caller could point a repository's hook at the agentrc its CI pins.
        self.configure('pinned', 'pinnedfail')
        value = 'a b$HOME;"x"'
        out = self.prove(f'--env=PIN={value}')
        self.assertEqual((out['baselineFailed'], self.runs()), (['pinnedfail'], [f'pinned {value}'] * 3))
        self.assertEqual(json.loads(self.evidence.read_text())['env'], {'PIN': value})
        self.log.unlink()
        skip = {**self.env, 'SKIP': 'pinnedfail'}
        code, line = self.commit('--env', f'PIN={value}', 'a.txt', env=skip)
        self.assertEqual((line['committed'], self.runs()), (True, [f'pinned {value}']), line)
        (self.repo / 'a.txt').write_text('again\n')
        code, line = self.commit('a.txt', env=skip)
        self.assertEqual((code, line['committed']), (0, False))
        self.assertIn('no pin', line['detail'])

    def test_a_given_environment_that_is_no_variable_or_moves_the_scripts_is_refused(self):
        self.configure('logged')
        for pairs, why in ((['PIN'], 'is no NAME=VALUE'), (['=x'], 'is no NAME=VALUE'), (['A-B=x'], 'is no NAME=VALUE'),
                           (['1A=x'], 'is no NAME=VALUE'), (['SKIP=logged'], 'cannot set SKIP'), (['GIT_DIR=x'], 'cannot set GIT_DIR'),
                           (['AGENTRC_EMIT=x'], 'cannot set AGENTRC_EMIT'), (['A=1', 'A=2'], 'names A twice')):
            argv = [f'--env={p}' for p in pairs]
            for code, out in (self.run_script(*argv, 'a.txt'), self.commit(*argv, 'a.txt')):
                self.assertEqual(code, 2, pairs)
                self.assertIn(why, out['error'])
        self.assertEqual(self.runs(), [])

    def job(self, wait, *argv, timeout=60, env=None, paths=('a.txt',)):
        return self.run_script(f'--job={self.repo.parent / "job"}', f'--wait-seconds={wait}', f'--timeout-seconds={timeout}',
                               *argv, *paths, env=env)

    def test_a_job_outlives_the_call_that_starts_it_and_its_evidence_spares_the_commit_the_hooks(self):
        self.configure('logged')
        go = self.repo.parent / 'go'
        held = f'--env=GO={go.as_posix()}'
        code, out = self.job(0, held)
        self.assertEqual((code, out['state'], out['revision']), (0, 'running', self.git('rev-parse', 'HEAD').strip()), out)
        self.assertEqual(set(out), {'state', 'revision', 'elapsed', 'seal'})
        wait_for(self, self.runs, 'the hook never started', 30)
        self.assertEqual(self.job(0, held)[1]['state'], 'running')
        go.touch()
        code, out = self.job(30, held)
        self.assertEqual((code, out['state'], out['passed'], out['covers']), (0, 'done', True, ['logged']), out)
        self.assertEqual(out['evidence'], (self.repo.parent / 'job' / 'evidence.json').as_posix())
        self.assertEqual(self.job(0, held)[1], out, 'a later call reads the same line')
        self.assertEqual(self.commit('--evidence', out['evidence'], held, 'a.txt')[1]['committed'], True)
        self.assertEqual(self.runs(), ['logged'], 'run once in all')

    def test_a_jobs_runs_are_made_again_once_their_evidence_no_longer_holds(self):
        self.configure('logged')
        self.assertEqual(self.job(30)[1]['state'], 'done')
        (self.repo / 'a.txt').write_text('changed\n')
        self.assertEqual(self.job(30)[1]['state'], 'done')
        self.assertEqual((self.runs(), len(list(self.repo.parent.glob('job.*.old')))), (['logged', 'logged'], 1))
        code, out = self.job(0, '--env=PIN=1')
        self.assertEqual(code, 2)
        self.assertIn('holds another request', out['error'])

    def test_a_job_whose_hook_changed_the_files_is_not_made_again(self):
        self.configure('logged', 'growstaged')
        (self.repo / 'new.txt').write_text('new\n')
        (self.repo / 'a.txt').write_text('a\n')
        first = self.job(30, paths=('new.txt',))[1]
        self.assertEqual((first['state'], first['passed']), ('done', True))
        self.assertEqual(self.job(30, paths=('new.txt',))[1], first)
        self.assertEqual(self.runs(), ['logged'])

    def temp(self):
        """A temp dir of this test's own, its scripts' files countable."""
        temp = self.repo.parent / 'temp'
        temp.mkdir()
        self.env.update(TMP=str(temp), TEMP=str(temp), TMPDIR=str(temp))
        return temp

    @unittest.skipIf(os.name == 'nt', 'POSIX process groups; Windows takes the tree with taskkill')
    def test_a_pre_commit_that_never_tells_its_version_is_killed_at_the_deadline(self):
        self.configure('logged')
        bin_dir, pid, hang = (self.repo.parent / name for name in ('bin', 'version.pid', 'hang'))
        bin_dir.mkdir()
        (bin_dir / 'pre-commit').write_text(
            f'#!/bin/sh\nif [ -e "{hang}" ] && [ "$1" = --version ]; then sleep 30 & echo $! > "{pid}"; wait; fi\n'
            f'exec "{shutil.which("pre-commit")}" "$@"\n')
        (bin_dir / 'pre-commit').chmod(0o755)
        self.env['PATH'] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        self.prove()
        self.assertEqual(self.job(30)[1]['state'], 'done')
        ran = self.runs()
        hang.touch()

        def in_process(call):
            """call's error in the repository, its limits cut to a second."""
            with contextlib.chdir(self.repo), mock.patch.dict(os.environ, self.env, clear=True), \
                    mock.patch.object(hooks, 'DEADLINE', 1), mock.patch.object(hooks, 'VERSION_GRACE', 1), \
                    self.assertRaises(hooks.Unusable) as raised:
                call()
            return str(raised.exception)
        job = [f'--job={self.repo.parent / "job"}', '--wait-seconds=0', '--timeout-seconds=60', 'a.txt']
        for name, error in (
                ('evidence', lambda: self.run_script('--deadline-seconds=1', f'--evidence={self.repo.parent / "e"}', 'a.txt')[1]['error']),
                ('a finished job', lambda: in_process(lambda: hooks.collect(job))),
                ('a commit', lambda: in_process(lambda: hooks.covered(self.evidence, ['a.txt'], {})))):
            with self.subTest(name):
                pid.unlink(missing_ok=True)
                started = time.monotonic()
                self.assertIn('pre-commit did not finish within 1 s (--version)', error())
                self.assertLess(time.monotonic() - started, 20)
                child = int(pid.read_text())
                wait_for(self, lambda: not running(child), f"the version probe's child ({child}) outlived the kill")
        self.assertEqual(self.runs(), ran, 'no hook ran')
        hang.unlink()
        self.assertEqual((self.job(0)[1]['state'], self.runs()), ('done', ran), 'the finished job still stands')

    def test_a_job_past_its_limit_is_the_deadlines_error(self):
        self.configure('logged')
        temp = self.temp()
        code, out = self.job(30, f"--env=GO={(self.repo.parent / 'never').as_posix()}", timeout=2)
        self.assertEqual(code, 2, out)
        self.assertIn('did not finish within 2 s', out['error'])
        self.assertEqual(list(temp.glob('*hooks-*')), [])

    def test_a_job_no_call_waits_on_is_stopped_with_heads_tree_removed(self):
        self.configure('headslow')
        temp = self.temp()
        pid = self.repo.parent / 'hook.pid'
        job = self.repo.parent / 'job'
        self.assertEqual(self.job(0, timeout=600, env={**self.env, 'HOOK_PID': str(pid)})[1].get('state'), 'running')
        wait_for(self, pid.exists, "HEAD's rerun never started", 60)
        os.utime(job / 'poll', (0, 0))
        receipt = job / 'receipt.json'
        wait_for(self, receipt.exists, 'the runner wrote no receipt', 60)
        self.assertEqual(json.loads(receipt.read_text())['state'], 'abandoned')
        self.assertEqual((list(temp.glob('*hooks-*')), len(worktrees(self.git))), ([], 1))

    def test_a_stopped_hooks_py_that_left_heads_tree_has_it_removed_by_its_runner(self):
        # Windows' kill, or SIGKILL, gives hooks.py no chance to.
        self.configure('logged')
        scratch = self.temp() / 'pr-babysit-hooks-x'
        tree = scratch / 'hooks-base-y' / 'head'
        tree.parent.mkdir(parents=True)
        self.git('worktree', 'add', '-q', '--lock', '--detach', str(tree), 'HEAD')
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertEqual(hooks.HooksJob().release({'scratch': str(scratch)}), [])
        self.assertEqual((scratch.exists(), len(worktrees(self.git))), (False, 1))

    def test_without_evidence_the_line_is_as_it_was(self):
        self.configure('logged')
        self.assertEqual(set(self.run_script('a.txt')[1]), {'ran', 'passed', 'modifiedBy', 'failed', 'baselineFailed', 'notRerun',
                                                           'before', 'after', 'snapshotBefore', 'snapshotAfter', 'seal'})
        for argv in (['--job=x', 'a.txt'], ['--job=x', '--wait-seconds=0', '--timeout-seconds=1', '--evidence=e', 'a.txt'],
                     ['--job=x', '--wait-seconds=0', '--timeout-seconds=1', '--deadline-seconds=3', 'a.txt'], ['--deadline-seconds=0', 'a.txt']):
            code, out = self.run_script(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn('usage', out['error'])


class ForgetTest(unittest.TestCase):
    """forget's cleanup of the HEAD worktree, and baseline's around it, with git alone: no pre-commit runs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / 'repo'
        self.repo.mkdir()
        self.env = git_env()
        self.git('init', '-q')
        # git 2.56's auto maintenance, detached by the commit below, prunes the prunable entries these tests make
        self.git('config', 'maintenance.auto', 'false')
        (self.repo / 'a.txt').write_text('a\n')
        self.git('add', '-A')
        self.git('commit', '-qm', 'base')
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        patch = mock.patch.dict(os.environ, self.env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)

    def git(self, *argv):
        return subprocess.run(['git', *argv], cwd=self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def worktrees(self):
        return worktrees(self.git)

    def head_tree(self):
        tmp = tempfile.mkdtemp(prefix='hooks-base-')
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        tree = os.path.join(tmp, 'head')
        self.git('worktree', 'add', '--detach', '--quiet', tree, 'HEAD')
        return tmp, tree

    def test_a_failed_removal_still_drops_the_head_worktree_even_left_locked(self):
        # A killed `worktree add` leaves its entry locked; prune drops it only once the tree is gone and unlocked.
        tmp, tree = self.head_tree()
        self.git('worktree', 'lock', '--reason', 'initializing', tree)
        real = hooks.git_within

        def failing_remove(deadline, start, *argv, cwd=None):
            if argv[:2] == ('worktree', 'remove'):
                raise hooks.Unusable('git worktree remove: refused')
            return real(deadline, start, *argv, cwd=cwd)
        with mock.patch.object(hooks, 'git_within', failing_remove):
            hooks.forget(tmp, 10, time.monotonic())
        self.assertFalse(os.path.exists(tmp))
        self.assertEqual(len(self.worktrees()), 1)

    def test_another_worktree_whose_tree_is_missing_keeps_its_registration(self):
        # A moved or unmounted worktree of the user's is prunable, but not this run's to drop.
        other = self.repo.parent / 'other'
        self.git('worktree', 'add', '--detach', '--quiet', str(other), 'HEAD')
        shutil.rmtree(other)
        tmp, tree = self.head_tree()
        with mock.patch.object(hooks, 'git_within', side_effect=hooks.Unusable('git worktree remove: refused')):
            hooks.forget(tmp, 10, time.monotonic())
        self.assertFalse(os.path.exists(tmp))
        self.assertEqual(len(self.worktrees()), 2, 'the head tree goes, the other stays registered')

    def forget_with(self, tmp, rmtree, deadline=10):
        """forget(tmp) with its `worktree remove` refused and shutil.rmtree(tmp) replaced by rmtree(tmp, the real
        rmtree); its stderr."""
        real = shutil.rmtree

        def removal(path, *a, **k):
            return rmtree(path, real) if os.fspath(path) == tmp else real(path, *a, **k)
        stderr = io.StringIO()
        with mock.patch.object(hooks, 'git_within', side_effect=hooks.Unusable('git worktree remove: refused')), \
                mock.patch.object(hooks.shutil, 'rmtree', removal), contextlib.redirect_stderr(stderr):
            hooks.forget(tmp, deadline, time.monotonic())
        return stderr.getvalue()

    def test_what_cannot_be_removed_is_named_and_never_raises(self):
        tmp, tree = self.head_tree()
        admin = hooks.registration(tree)
        stderr = self.forget_with(tmp, lambda *_: None)
        self.assertIn(f"HEAD's worktree could not be removed: {tmp}, {admin}", stderr)
        self.assertTrue(admin.exists(), 'a registration whose tree stays is kept')

    def test_an_entry_another_worktree_took_once_the_tree_went_is_kept(self):
        # Another session's prune, then its `worktree add`, may reuse the name of an entry whose tree is gone.
        tmp, tree = self.head_tree()
        admin = hooks.registration(tree)
        theirs = self.repo.parent / 'theirs' / '.git'

        def removed_then_taken(path, rmtree):
            rmtree(path)
            (admin / 'gitdir').write_text(f'{theirs}\n')
        self.forget_with(tmp, removed_then_taken)
        self.assertEqual((admin / 'gitdir').read_text(), f'{theirs}\n')

    def test_a_tree_slow_to_delete_is_left_past_the_cleanups_budget_and_named(self):
        tmp, tree = self.head_tree()
        released, removing = threading.Event(), []

        def slow(*_):
            removing.append(threading.current_thread())
            released.wait(30)
        started = time.monotonic()
        try:
            with mock.patch.object(hooks, 'CLEANUP', 0):
                stderr = self.forget_with(tmp, slow, deadline=0)
            self.assertLess(time.monotonic() - started, 10)
            self.assertIn(f"HEAD's worktree could not be removed: {tmp}", stderr)
        finally:
            # a thread alive past the test would make another test's fork warn
            released.set()
            for thread in removing:
                thread.join(10)

    def test_heads_tree_stays_locked_while_it_runs_and_goes_after(self):
        # Unlocked, another session's prune could drop its entry once the tree goes, and its `worktree add` take the
        # name before forget deletes the entry.
        seen = []

        def pre_commit(*_, **__):
            seen.append(self.git('worktree', 'list', '--porcelain'))
            return 0, ''
        with mock.patch.object(hooks, 'pre_commit', pre_commit):
            hooks.baseline({'a': []}, ['a.txt'], 10, time.monotonic())
        self.assertRegex(seen[0], r'\nlocked\b')
        self.assertEqual(len(self.worktrees()), 1)

    def test_a_rerun_head_cannot_judge_leaves_it_and_those_after_it_unjudged_and_keeps_those_before(self):
        # b's records contradicting pre-commit's exit status
        runs = [run_of(failed('a', 'bad')), (0, run_of(failed('b', 'bad'))[1])]
        expected = {h: [hooks.comparable('bad', '/x')] for h in 'abc'}
        with mock.patch.object(hooks, 'pre_commit', side_effect=runs):
            failing, unjudged = hooks.baseline(expected, ['a.txt'], 10, time.monotonic())
        self.assertEqual(failing, ['a'])
        self.assertEqual(list(unjudged), ['b', 'c'])
        self.assertTrue(all(why.startswith('HEAD could not judge it: ') for why in unjudged.values()), unjudged)
        self.assertEqual(len(self.worktrees()), 1)

    def test_a_rerun_the_deadline_cuts_short_leaves_it_and_those_after_it_unjudged(self):
        late = hooks.Late('pre-commit did not finish within 9 s (HEAD a)')
        with mock.patch.object(hooks, 'pre_commit', side_effect=late):
            failing, unjudged = hooks.baseline({'a': [], 'b': []}, ['a.txt'], 10, time.monotonic())
        self.assertEqual(failing, [])
        self.assertEqual(unjudged, {h: f'HEAD ran out of time: {late}' for h in 'ab'})
        self.assertEqual(len(self.worktrees()), 1)

    @unittest.skipUnless(threading.current_thread() is threading.main_thread(), 'handlers run on the main thread')
    def test_a_signal_during_the_cleanup_is_delivered_after_it(self):
        tmp, tree = self.head_tree()
        held = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        self.addCleanup(signal.signal, signal.SIGTERM, held)

        def terminated_remove(*_, **__):
            signal.raise_signal(signal.SIGTERM)
            raise hooks.Unusable('git worktree remove: killed')
        with mock.patch.object(hooks, 'git_within', terminated_remove), self.assertRaises(SystemExit):
            hooks.forget(tmp, 10, time.monotonic())
        self.assertFalse(os.path.exists(tmp))
        self.assertEqual(len(self.worktrees()), 1)

    def admin(self, gitdir):
        admin = self.repo / '.git' / 'worktrees' / 'other'
        admin.mkdir(parents=True)
        (admin / 'gitdir').write_bytes(gitdir)
        return admin

    def test_another_worktree_registered_at_a_path_that_is_not_utf8_is_passed_over(self):
        self.admin(b'/tmp/bad\xff/.git\n')
        tmp, tree = self.head_tree()
        self.assertIsNotNone(hooks.registration(tree))
        self.assertIsNone(hooks.registration(os.path.join(tmp, 'gone')))

    def test_a_relative_gitdir_is_read_against_its_admin_dir(self):
        # worktree.useRelativePaths (git 2.48) writes the tree's .git relative to the admin dir.
        tree = self.repo.parent / 'rel'
        admin = self.admin(f'{os.path.relpath(tree / ".git", self.repo / ".git" / "worktrees" / "other")}\n'.encode())
        # registration builds on the resolved common dir: Windows' TEMP may be an 8.3 short name (RUNNER~1)
        self.assertEqual(hooks.registration(str(tree)), admin.resolve())


class KillTreeTest(unittest.TestCase):
    def test_windows_takes_the_tree_with_a_bounded_taskkill(self):
        # the Windows branch, run anywhere with taskkill stood in for: it must not hang the deadline's cleanup
        proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(proc.wait)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        with mock.patch.object(hooks.os, 'name', 'nt'), mock.patch.dict(os.environ, {'SystemRoot': 'C:\\Windows'}), \
                mock.patch.object(hooks.windows.subprocess, 'run') as taskkill:
            hooks.kill_tree(proc)
        self.assertEqual(taskkill.call_args.args[0][1:], ['/T', '/F', '/PID', str(proc.pid)])
        self.assertEqual(taskkill.call_args.kwargs['timeout'], 10)
        self.assertIsNotNone(proc.poll(), 'the run itself is killed whatever taskkill did')


class DiscardTest(unittest.TestCase):
    def test_a_file_still_held_is_retried_then_left_and_never_raises(self):
        # Windows: a killed child not yet reaped holds the records file (WinError 32), which must not replace Late
        held = PermissionError(32, 'The process cannot access the file because it is being used by another process')
        with mock.patch.object(hooks.os, 'unlink', side_effect=held) as unlink, \
                mock.patch.object(hooks.time, 'sleep') as sleep:
            self.assertFalse(hooks.discard('records', tries=3, pause=0.1))
        self.assertEqual(unlink.call_count, 3)
        self.assertEqual(sleep.call_count, 3)

    def test_a_file_released_on_a_retry_or_already_gone_is_removed(self):
        with mock.patch.object(hooks.os, 'unlink', side_effect=[PermissionError(32, 'held'), None]), \
                mock.patch.object(hooks.time, 'sleep'):
            self.assertTrue(hooks.discard('records'))
        with mock.patch.object(hooks.os, 'unlink', side_effect=FileNotFoundError):
            self.assertTrue(hooks.discard('records'))

    def test_pre_commits_own_error_survives_a_records_file_it_cannot_remove(self):
        late = hooks.Late('pre-commit did not finish within 20 s (HEAD slow)')
        with mock.patch.object(hooks, 'pre_commit_python', return_value=([sys.executable], 'entry.py')), \
                mock.patch.object(hooks, 'bounded', side_effect=late), \
                mock.patch.object(hooks.os, 'unlink', side_effect=PermissionError(32, 'held')), \
                mock.patch.object(hooks.time, 'sleep'):
            with self.assertRaises(hooks.Late) as caught:
                hooks.pre_commit(['a.txt'], 20, 0, 'HEAD slow')
        self.assertIs(caught.exception, late)


class PinnedAbbrevTest(unittest.TestCase):
    def test_appends_after_the_callers_own_config_entries(self):
        env = hooks.pinned_abbrev({'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.abbrev', 'GIT_CONFIG_VALUE_0': '7'}, 9)
        self.assertEqual((env['GIT_CONFIG_COUNT'], env['GIT_CONFIG_KEY_1'], env['GIT_CONFIG_VALUE_1']), ('2', 'core.abbrev', '9'))
        self.assertEqual(env['GIT_CONFIG_VALUE_0'], '7')
        self.assertEqual(hooks.pinned_abbrev({}, 9)['GIT_CONFIG_KEY_0'], 'core.abbrev')
        with self.assertRaisesRegex(hooks.Unusable, 'not a count'):
            hooks.pinned_abbrev({'GIT_CONFIG_COUNT': 'x'}, 9)


class OtherRepoEnvTest(unittest.TestCase):
    REPO = {'GIT_DIR': '.git', 'GIT_WORK_TREE': '.', 'GIT_COMMON_DIR': '.git', 'GIT_INDEX_FILE': 'index'}

    def test_the_object_store_stays_absolute_and_the_repository_goes(self):
        alternates = os.pathsep.join(['alt', os.path.abspath('abs'), hooks.c_quoted(os.path.abspath('quoted'))])
        with mock.patch.dict(os.environ, {**self.REPO, 'GIT_OBJECT_DIRECTORY': 'objs',
                                          'GIT_ALTERNATE_OBJECT_DIRECTORIES': alternates}):
            env = hooks.other_repo_env()
        self.assertFalse(set(self.REPO) & set(env))
        self.assertEqual(env['GIT_OBJECT_DIRECTORY'], os.path.abspath('objs'))
        self.assertEqual(env['GIT_ALTERNATE_OBJECT_DIRECTORIES'],
                         os.pathsep.join([os.path.abspath('alt'), os.path.abspath('abs'),
                                          hooks.c_quoted(os.path.abspath('quoted'))]))

    def test_git_without_a_tree_keeps_the_callers_repository_and_drops_only_its_index(self):
        seen = []
        with mock.patch.dict(os.environ, self.REPO), \
                mock.patch.object(hooks, 'bounded', lambda *a: seen.append(a[-1]) or (0, '', '')):
            hooks.git_within(10, time.monotonic(), 'worktree', 'add')
            hooks.git_within(10, time.monotonic(), 'reset', cwd='tree')
        self.assertEqual({k: seen[0].get(k) for k in self.REPO}, {**self.REPO, 'GIT_INDEX_FILE': None})
        self.assertFalse(set(self.REPO) & set(seen[1]))

    def test_a_quoted_alternate_holding_the_separator_stays_whole_and_is_made_absolute(self):
        # git reads a quoted entry up to its closing quote, past any separator inside it, and resolves it relative
        # to where it runs.
        quoted = '"../a' + os.pathsep + 'l\\"t\\303\\251"'
        alternates = os.pathsep.join([quoted, 'alt', '', '#note', quoted])
        with mock.patch.dict(os.environ, {'GIT_ALTERNATE_OBJECT_DIRECTORIES': alternates}):
            env = hooks.other_repo_env()
        made = hooks.c_quoted(os.path.abspath('../a' + os.pathsep + 'l"t\u00e9'))
        self.assertEqual(env['GIT_ALTERNATE_OBJECT_DIRECTORIES'],
                         os.pathsep.join([made, os.path.abspath('alt'), '', '#note', made]))
        self.assertEqual(hooks.c_unquoted(made[1:-1]), os.path.abspath('../a' + os.pathsep + 'l"t\u00e9'))

    def test_an_alternate_quoted_wrongly_is_read_as_a_plain_entry(self):
        # unquote_c_style refuses an unknown escape, so git reads the entry unquoted, up to the separator.
        alternates = os.pathsep.join(['"bad\\q', 'x"'])
        with mock.patch.dict(os.environ, {'GIT_ALTERNATE_OBJECT_DIRECTORIES': alternates}):
            env = hooks.other_repo_env()
        self.assertEqual(env['GIT_ALTERNATE_OBJECT_DIRECTORIES'],
                         os.pathsep.join([os.path.abspath('"bad\\q'), os.path.abspath('x"')]))


class RunHooksTest(unittest.TestCase):
    # fail_fast: once every failure is excused, the hooks run again without them
    BROKEN = run_of(failed('broken', 'nope'), fail_fast=True)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        Path(tmp.name, hooks.CONFIG).write_text('repos: []\n')
        cwd = os.getcwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, cwd)

    def test_a_run_without_the_excused_that_fails_naming_no_hook_is_its_own_failure(self):
        def pre_commit(paths, deadline, start, what, hook=None, cwd=None, skip=(), index=None):
            return (1, '') if skip else self.BROKEN
        with mock.patch.object(hooks, 'pre_commit', pre_commit), \
                mock.patch.object(hooks, 'baseline', return_value=(['broken'], {})):
            ran, passed, ids, failures, excused, _ = hooks.run_hooks(['a.txt'])
        self.assertEqual((ran, passed, ids, excused), (True, False, [], ['broken']))
        self.assertEqual([(f['hook'], f['error']) for f in failures], [
            ('broken', 'nope'), (hooks.UNOWNED, 'pre-commit exited 1 naming no hook: it left no records')])

    def test_a_run_without_the_excused_past_the_deadline_is_its_own_failure(self):
        late = hooks.Late('pre-commit did not finish within 540 s (without the excused 1)')

        def pre_commit(paths, deadline, start, what, hook=None, cwd=None, skip=(), index=None):
            if skip:
                raise late
            return self.BROKEN
        with mock.patch.object(hooks, 'pre_commit', pre_commit), \
                mock.patch.object(hooks, 'baseline', return_value=(['broken'], {})):
            _, passed, _, failures, excused, _ = hooks.run_hooks(['a.txt'])
        self.assertEqual((passed, excused), (False, ['broken']))
        self.assertEqual([(f['hook'], f['error']) for f in failures], [('broken', 'nope'), (hooks.UNOWNED, str(late))])

    def test_why_a_run_names_no_hook_reaches_its_failure_copyable(self):
        start = {'record': 'start', 'version': '\x1b[31m9.9\x07', 'supported': False}

        def pre_commit(paths, deadline, start_, what, hook=None, cwd=None, skip=(), index=None):
            return (1, json.dumps(start)) if skip else self.BROKEN
        with mock.patch.object(hooks, 'pre_commit', pre_commit), \
                mock.patch.object(hooks, 'baseline', return_value=(['broken'], {})):
            failures = hooks.run_hooks(['a.txt'])[3]
        self.assertEqual(failures[-1], {'hook': hooks.UNOWNED, 'error': (
            'pre-commit exited 1 naming no hook: pre-commit 9.9  is not a version hook_runner.py supports'), 'tail': []})

    def test_a_padded_id_is_named_as_pre_commit_holds_it_and_never_rerun_on_head(self):
        # SKIP strips each name it gives, so it cannot skip that hook.
        run = run_of(failed('broken', 'nope'), failed('pad ', 'worse'))
        with mock.patch.object(hooks, 'pre_commit', return_value=run), \
                mock.patch.object(hooks, 'baseline', return_value=(['broken'], {})) as baseline:
            _, _, _, failures, excused, not_rerun = hooks.run_hooks(['a.txt'])
        self.assertEqual(list(baseline.call_args.args[0]), ['broken'])
        self.assertEqual(([f['hook'] for f in failures], excused), (['broken', 'pad '], ['broken']))
        self.assertEqual(not_rerun, [{'hook': 'pad ', 'why': 'SKIP cannot name it'}])

    def test_a_head_rerun_the_deadline_cut_short_says_why(self):
        why = 'HEAD ran out of time: pre-commit did not finish within 540 s (HEAD broken)'
        with mock.patch.object(hooks, 'pre_commit', return_value=self.BROKEN), \
                mock.patch.object(hooks, 'baseline', return_value=([], {'broken': why})):
            *_, failures, excused, not_rerun = hooks.run_hooks(['a.txt'])
        self.assertEqual(([f['hook'] for f in failures], excused), (['broken'], []))
        self.assertEqual(not_rerun, [{'hook': 'broken', 'why': why}])

    def test_without_fail_fast_every_hook_ran_and_none_runs_again(self):
        # fail_fast as the roster resolved it: the config's or the run's, or a hook's, a remote manifest's included
        code, text = self.BROKEN
        roster = json.loads(text.splitlines()[2])
        for case, fail_fast, hook_fail_fast in (('none', False, False), ('config', True, False), ('hook', False, True)):
            with self.subTest(case):
                record = {**roster, 'failFast': fail_fast,
                          'hooks': [{**roster['hooks'][0], 'failFast': hook_fail_fast}]}
                run = (code, text.replace(json.dumps(roster), json.dumps(record)))
                runs = mock.Mock(side_effect=lambda *_, skip=(), **__: run_of() if skip else run)
                with mock.patch.object(hooks, 'pre_commit', runs) as pre_commit, \
                        mock.patch.object(hooks, 'baseline', return_value=(['broken'], {})):
                    *_, failures, excused, _ = hooks.run_hooks(['a.txt'])
                self.assertEqual(([f['hook'] for f in failures], excused), (['broken'], ['broken']))
                self.assertEqual(pre_commit.call_count, 1 if case == 'none' else 2)

    def test_the_run_without_the_excused_gets_its_retry(self):
        # A formatter fail_fast hid rewrites in that run and passes on its retry, as it would with fail_fast off.
        runs = iter([self.BROKEN, run_of(failed('fmt', modified=True, retcode=0)), run_of()])
        with mock.patch.object(hooks, 'pre_commit', lambda *a, **k: next(runs)), \
                mock.patch.object(hooks, 'baseline', return_value=(['broken'], {})):
            ran, passed, ids, failures, excused, _ = hooks.run_hooks(['a.txt'])
        self.assertEqual((ids, [f['hook'] for f in failures], excused), (['fmt'], ['broken'], ['broken']))

    def test_a_hook_the_run_without_the_excused_finds_unexcusable_is_never_rerun_and_says_why(self):
        # fail_fast hid them behind broken: one rewrites files there, one SKIP cannot name, one shares its id.
        ids = ('broken', 'fmt', 'a,b', 'dup', 'dup')
        Path(hooks.CONFIG).write_text('fail_fast: true\n' + CONFIG.format(''.join(HOOK.format(id=i) for i in ids)))
        roster = [(i, '') for i in ids]
        first = run_of(failed('broken', 'nope'), roster=roster, fail_fast=True)
        hidden = run_of(passed('broken', executed=False), failed('fmt', modified=True), failed('a,b', 'nope'),
                        failed('dup', 'nope'), passed('dup'))
        with mock.patch.object(hooks, 'pre_commit', lambda *a, skip=(), **k: hidden if skip else first), \
                mock.patch.object(hooks, 'baseline', return_value=(['broken'], {})) as baseline:
            _, _, ids, failures, excused, not_rerun = hooks.run_hooks(['a.txt'])
        baseline.assert_called_once()
        self.assertEqual((ids, excused), (['fmt'], ['broken']))
        self.assertEqual([f['hook'] for f in failures], ['broken', 'fmt', 'a,b', 'dup'])
        self.assertEqual(not_rerun, [{'hook': 'fmt', 'why': 'it modified files'},
                                     {'hook': 'a,b', 'why': 'SKIP cannot name it'},
                                     {'hook': 'dup', 'why': 'SKIP would skip another hook by it'}])

    def test_nothing_is_rerun_on_head_without_a_whole_record_of_every_stages_hooks(self):
        # Every stage's aliases unknown, SKIP could skip a hook the commit runs at another stage.
        code, text = self.BROKEN
        lines = text.splitlines(keepends=True)
        for case, records in (('missing', lines[:1] + lines[2:]),
                              ('malformed', [lines[0], json.dumps({'record': 'hooks', 'hooks': [{'id': 'broken'}]})
                                             + '\n', *lines[2:]])):
            with self.subTest(case), mock.patch.object(hooks, 'pre_commit', return_value=(code, ''.join(records))), \
                    mock.patch.object(hooks, 'baseline') as baseline:
                *_, failures, excused, not_rerun = hooks.run_hooks(['a.txt'])
            baseline.assert_not_called()
            self.assertEqual(([f['hook'] for f in failures], excused), (['broken'], []))
            self.assertEqual(not_rerun, [{'hook': 'broken', 'why': (
                "hook_runner.py's record of the hooks at every stage is missing or malformed")}])

    def test_an_alias_a_hook_at_another_stage_takes_is_never_rerun_on_head(self):
        run = run_of(failed('broken', 'nope'), everywhere=[('broken', ''), ('guard', 'broken')])
        with mock.patch.object(hooks, 'pre_commit', return_value=run), \
                mock.patch.object(hooks, 'baseline') as baseline:
            *_, excused, not_rerun = hooks.run_hooks(['a.txt'])
        baseline.assert_not_called()
        self.assertEqual((excused, not_rerun), ([], [{'hook': 'broken', 'why': 'SKIP would skip another hook by it'}]))

    def test_an_id_skip_cannot_name_is_never_rerun_on_head(self):
        with mock.patch.object(hooks, 'pre_commit', return_value=run_of(failed('a,b', 'nope'))), \
                mock.patch.object(hooks, 'baseline') as baseline:
            *_, excused, not_rerun = hooks.run_hooks(['a.txt'])
        baseline.assert_not_called()
        self.assertEqual((excused, not_rerun), ([], [{'hook': 'a,b', 'why': 'SKIP cannot name it'}]))


class PreCommitPythonTest(unittest.TestCase):
    def setUp(self):
        # Cached per process: each case changes what it reads.
        hooks.pre_commit_python.cache_clear()
        self.addCleanup(hooks.pre_commit_python.cache_clear)

    def entry(self, first_line, body=ENTRY):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        script = Path(tmp.name, 'pre-commit')
        script.write_bytes(first_line + b'\n' + body.encode())
        hooks.pre_commit_python.cache_clear()
        with mock.patch.object(hooks.shutil, 'which', return_value=str(script)):
            return hooks.pre_commit_python(), os.path.realpath(script)

    def launcher(self, shebang, body=ENTRY):
        """pre_commit_python() of a pre-commit.exe as pip's distlib writes one: a launcher stub, shebang, then the
        zip archive it runs, body its __main__.py."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as z:
            z.writestr('__main__.py', body)
        exe = Path(tmp.name, 'pre-commit.exe')
        exe.write_bytes(b'MZ\x90\x00 launcher stub ' + shebang + archive.getvalue())
        hooks.pre_commit_python.cache_clear()
        with mock.patch.object(hooks.shutil, 'which', return_value=str(exe)):
            return hooks.pre_commit_python(), os.path.realpath(exe)

    def test_the_interpreter_and_its_one_argument_are_read_as_the_kernel_does(self):
        found, entry = self.entry(b'#! /usr/bin/python3 -s -E')
        self.assertEqual(found, (['/usr/bin/python3', '-s -E'], entry))
        for python in (b'/opt/venvs/pre-commit/bin/python3.12', b'/usr/bin/python3.13t', b'/usr/bin/python3-dbg',
                       b'/opt/pypy/bin/pypy3'):
            found, entry = self.entry(b'#!' + python)
            self.assertEqual(found, ([python.decode()], entry))

    def test_a_windows_launcher_runs_the_python_its_archive_names(self):
        for shebang, words in ((b'#!C:\\hostedtoolcache\\Python\\3.13\\x64\\python.exe\r\n',
                                ['C:\\hostedtoolcache\\Python\\3.13\\x64\\python.exe']),
                               (b'#!"C:\\Program Files\\Python313\\python.exe"\n',
                                ['C:\\Program Files\\Python313\\python.exe']),
                               (b'#!"C:\\Program Files\\Python313\\python.exe" -E\n',
                                ['C:\\Program Files\\Python313\\python.exe', '-E']),
                               (b'#!"C:\\Program Files\\Python313\\python.exe" -E -s\n',
                                ['C:\\Program Files\\Python313\\python.exe', '-E', '-s']),
                               (b'#!C:\\Python313\\python.exe -E\t -s\r\n', ['C:\\Python313\\python.exe', '-E', '-s'])):
            with self.subTest(shebang):
                found, entry = self.launcher(shebang)
                self.assertEqual(found, (words, entry))
        # no archive after it, a relative python, an unclosed quote, a quoted option, or no python at all
        for shebang in (b'', b'#!python.exe\n', b'#!"C:\\Program Files\\python.exe\n',
                        b'#!C:\\Python313\\python.exe -X "utf8"\n', b'#!C:\\tools\\uv.exe\n'):
            with self.subTest(shebang):
                self.assertIsNone(self.launcher(shebang)[0])
        self.assertIsNone(self.launcher(b'#!C:\\Python313\\python.exe\n', WRAPPER)[0], 'a wrapper')

    def test_only_an_entry_calling_pre_commits_main_as_pip_writes_it_is_stood_in_for(self):
        # installer (distro packages) writes the same script with double quotes, its coding line optional
        for body in (ENTRY.replace("'", '"'), ENTRY.split('\n', 1)[1], ENTRY.replace('\n', '\r\n'), *PIP_ENTRIES):
            with self.subTest(body):
                self.assertIsNotNone(self.entry(b'#!/usr/bin/python3', body)[0])
        for body in PIP_ENTRIES:
            self.assertIsNotNone(self.launcher(b'#!C:\\Python313\\python.exe\r\n', body)[0], body)
        for body in (WRAPPER, ENTRY + 'print(1)\n', ENTRY.replace('main()', 'main(["run"])'), '',
                     ENTRY.replace("== '__main__'", '== "__main__\''), ENTRY + ' ' * 4096 + 'def (\n'):
            with self.subTest(body):
                self.assertIsNone(self.entry(b'#!/usr/bin/python3', body)[0])

    def test_a_line_naming_no_python_by_absolute_path_is_no_interpreter(self):
        # env, distlib's /bin/sh form for a long path, a launcher .exe, a relative path, or no #! at all
        for line in (b'#!/usr/bin/env python3', b'#!/bin/sh', b'MZ\x90\x00', b'#!python', b'#!', b'import sys'):
            self.assertIsNone(self.entry(line)[0], line)

    def test_no_pre_commit_on_path_is_no_interpreter(self):
        with mock.patch.object(hooks.shutil, 'which', return_value=None):
            self.assertIsNone(hooks.pre_commit_python())

    def test_a_pre_commit_run_as_is_is_the_one_judged(self):
        # A wrapper pre-commit.cmd ahead of a pip pre-commit.exe on PATH: Windows would run the .exe by a bare name.
        wrapper = os.path.abspath('pre-commit.cmd')
        with mock.patch.object(hooks.shutil, 'which', return_value=wrapper), \
                mock.patch.object(hooks, 'abbrev_length', return_value=7), \
                mock.patch.object(hooks, 'bounded', return_value=(1, '', '')) as bounded:
            self.assertEqual(hooks.pre_commit(['a.txt'], 10, time.monotonic(), 'test'), (1, None))
        self.assertEqual(bounded.call_args.args[0][0], wrapper)


class AsCheckoutTest(unittest.TestCase):
    def test_a_temp_dir_inside_the_checkout_is_no_temp_dir(self):
        # Read as the checkout first, its path would end at a boundary the temp dir's could follow.
        root = '/srv/co'
        self.assertNotEqual(hooks.comparable(f'{root}{tempfile.gettempdir()}/ccdriver.c: bad\n', root),
                            hooks.comparable(f'{root}{tempfile.gettempdir()}/ccsensor.c: bad\n', root))

    def test_every_spelling_of_the_tree_reads_as_the_placeholder(self):
        tree = os.path.join(tempfile.gettempdir(), 'hooks-base-x', 'head')
        posix = tree.replace('\\', '/')
        said = f'{tree}/a.c: no compiler\n{posix}/b.c'
        if os.name == 'nt':
            said += f'\n/{posix[0].lower()}{posix[2:]}/c.c\n{tree.upper()}'
        self.assertNotIn('hooks-base-x', hooks.as_checkout(said, tree).lower())

    def test_two_runs_of_one_failure_compare_equal_and_a_new_violation_does_not(self):
        # What tinyusb's unit-test hooks printed on HEAD and on the change (#378): timings, tempfile names, order.
        change = "FAIL: a\nPermissionError: 'C:/T/tmpl1lb44ri'\nPermissionError: 'C:/T/tmpabcdefgh.json'\nRan 9 tests in 4.357s\n"
        head = "PermissionError: 'C:/T/tmpld2ovkrs'\nFAIL: a\nPermissionError: 'C:/T/tmpzyxwvuts.json'\n\nRan 9 tests in 6.3s\n"
        self.assertEqual(hooks.comparable(change, '/x'), hooks.comparable(head, '/x'))
        self.assertNotEqual(hooks.comparable('1:old bad\n', '/x'), hooks.comparable('1:old bad\n2:new bad\n', '/x'))

    def test_only_numbers_standing_alone_are_masked(self):
        # A pid, a line, a duration or an address differs between runs; a file, rule or symbol naming a digit does not.
        self.assertEqual(hooks.comparable('a.c:12:3: E501 in 0.5s (pid 4242) at 0x7f00ab\n', '/x'),
                         hooks.comparable('a.c:14:9: E501 in 125ms (pid 77) at 0x7f11cd\n', '/x'))
        for head, change in (('usb2.c:1: bad\n', 'usb3.c:1: bad\n'), ('a.c:1: E501 bad\n', 'a.c:1: E502 bad\n'),
                             ('a.c:1: x1 unused\n', 'a.c:1: x2 unused\n'),
                             ('src/ccdriver.c: bad\n', 'src/ccsensor.c: bad\n'),
                             ('./src/temp/ccdriver.c:bad\n', './src/temp/ccsensor.c:bad\n'),
                             # a source directory whose path ends as the temp dir's does is no temp dir
                             (f'./src{tempfile.gettempdir()}/ccdriver.c: bad\n',
                              f'./src{tempfile.gettempdir()}/ccsensor.c: bad\n'),
                             (f'/srv/build{tempfile.gettempdir()}/ccdriver.c: bad\n',
                              f'/srv/build{tempfile.gettempdir()}/ccsensor.c: bad\n'),
                             ('gw1 unused\n', 'gw2 unused\n'),
                             # a source named as gcc names a temporary file, outside the temp dir
                             ('hw/bsp/cc2640r2.c: bad\n', 'hw/bsp/cc1352p7.c: bad\n'),
                             ('src/ccDriver.c: bad\n', 'src/ccSensor.c: bad\n'),
                             # an identifier or a source named as tempfile names a file
                             ('a.c:1: tmpcounter1 unused\n', 'a.c:1: tmpindexes2 unused\n'),
                             ('src/tmpcounter1.c: bad\n', 'src/tmpindexes2.c: bad\n'),
                             ('src/tmpl_engine.c:3: E1 bad\n', 'src/tmpl_loader.c:3: E1 bad\n'),
                             ('/x/src/tmpl_engine.c:3: E1 bad\n', '/x/src/tmpl_loader.c:3: E1 bad\n'),
                             ('a.c:1: v2m bad\n', 'a.c:1: v3m bad\n')):
            self.assertNotEqual(hooks.comparable(head, '/x'), hooks.comparable(change, '/x'), change)

    def test_times_compound_durations_worker_numbers_and_tool_temp_names_are_masked(self):
        # Run-varying words that hold a digit: an ISO time, 3m12s, pytest-xdist's [gwN] failure header, gcc's and
        # mktemp's temporary names.
        for head, change in (('at 2026-11-03T12:34:56Z\n', 'at 2026-11-04T01:02:03.250Z\n'),
                             ('at 2026-11-03T12:34:56+07:00\n', 'at 2026-11-03T12:35:07+07:00\n'),
                             ('took 3m12s\n', 'took 4m01s\n'), ('took 12.5sec\n', 'took 9.1sec\n'),
                             ('[gw0] linux -- Python 3.12.3 /usr/bin/python\n',
                              '[gw3] linux -- Python 3.12.3 /usr/bin/python\n'),
                             (f'{tempfile.gettempdir()}/ccAb12Cd.o: undefined reference\n',
                              f'{tempfile.gettempdir()}/cco1y76V.o: undefined reference\n'),
                             (f'{tempfile.gettempdir()}/ccabcdef.s: Error\n',
                              f'{tempfile.gettempdir()}/ccAb12Cd.s: Error\n'),
                             ('/tmp/tmp.Ab3dE5fG7h: denied\n', '/tmp/tmp.yiJuMi1EqI: denied\n'),
                             # Python's repr of a Windows path, and one tempfile name inside another
                             ("'C:\\\\Users\\\\u\\\\AppData\\\\Local\\\\Temp\\\\tmpl1lb44ri'\n",
                              "'C:\\\\Users\\\\u\\\\AppData\\\\Local\\\\Temp\\\\tmpld2ovkrs'\n"),
                             ('/tmp/tmpab12cd_x/tmpabcdefgh.json: bad\n', '/tmp/tmpzz98yy_w/tmpzyxwvuts.json: bad\n')):
            self.assertEqual(hooks.comparable(head, '/x'), hooks.comparable(change, '/x'), change)


class RecordsTest(unittest.TestCase):
    """What results() and attributed() take from hook_runner.py's records, and what they refuse."""

    def records(self, *records):
        return ''.join(json.dumps(r) + '\n' for r in records)

    def test_records_saying_a_hook_failed_while_pre_commit_exited_0_are_refused(self):
        with self.assertRaisesRegex(hooks.Unusable, 'exited 0 but its records say hook fmt failed'):
            hooks.results(run_of(failed('fmt', 'bad'))[1], 0)

    def test_a_failed_hook_carries_its_first_output_line(self):
        code, text = run_of(failed('fmt', f'\n\n{"=" * 70}\n  error: no compiler  \nmore\n'), failed('gen', retcode=2),
                            passed('doc', executed=False), failed('cut', 'x' * 300), failed('fix', modified=True))
        modified, failures, roster = hooks.results(text, code)
        self.assertEqual([{k: f[k] for k in ('hook', 'index', 'error')} for f in failures], [
            {'hook': 'fmt', 'index': 0, 'error': 'error: no compiler'},
            {'hook': 'gen', 'index': 1, 'error': 'exit code: 2'},
            {'hook': 'cut', 'index': 3, 'error': 'x' * hooks.ERROR_CHARS},
            {'hook': 'fix', 'index': 4, 'error': 'files were modified by this hook'},
        ])
        # what the HEAD rerun is compared on: all the hook printed in this run
        self.assertEqual(failures[0]['output'], f'\n\n{"=" * 70}\n  error: no compiler  \nmore\n')
        self.assertEqual((modified, [h['id'] for h in roster['hooks']]), (['fix'], ['fmt', 'gen', 'doc', 'cut', 'fix']))

    def test_a_test_runners_banner_never_stands_for_the_error(self):
        # #558: pytest-xdist's `bringing up nodes...` was the whole record of a failing skill-tests hook.
        banner = ('bringing up nodes...\n=== test session starts ===\nplatform linux -- Python 3.13.5, pytest-8.3.5\n'
                  'rootdir: /x\nplugins: xdist-3.6.1\ncreated: 16/16 workers\n16 workers [5405 items]\ncollected 5 items\n'
                  '..F.s   [ 40%]\n..F\n')
        for output, error in (
                (banner + '=== short test summary info ===\nFAILED a.py::t - boom\nERROR b.py::u\n', 'FAILED a.py::t - boom'),
                (banner + 'ERROR b.py::u - collection\nFAILED a.py::t - boom\n', 'ERROR b.py::u - collection'),
                (banner + '=== short test summary info ===\n\nsomething broke\n', 'something broke'),
                (banner + 'Traceback (most recent call last):\nboom\n', 'Traceback (most recent call last):'),
                (banner, 'bringing up nodes...')):
            with self.subTest(error):
                code, text = run_of(failed('suite', output))
                self.assertEqual(hooks.results(text, code)[1][0]['error'], error)

    def test_the_tail_is_the_last_worded_lines_bounded(self):
        output = ''.join(f'line {n}\n=====\n' for n in range(hooks.TAIL_LINES + 5)) + 'x' * 300 + '\n\x1b[31mend\x07\n'
        code, text = run_of(failed('suite', output), failed('quiet'))
        loud, quiet = hooks.results(text, code)[1]
        self.assertEqual(loud['tail'], [f'line {n}' for n in range(7, hooks.TAIL_LINES + 5)] + ['x' * hooks.ERROR_CHARS, 'end'])
        self.assertEqual(len(loud['tail']), hooks.TAIL_LINES)
        self.assertEqual(quiet['tail'], [])

    def test_terminal_escapes_and_control_characters_never_reach_the_error(self):
        code, text = run_of(failed('fmt', '\x1b[31m\x1b[0m\n\x1b[31merror:\x07\tbad\x1b[0m\n'))
        self.assertEqual(hooks.results(text, code)[1][0]['error'], 'error:  bad')

    def test_a_fail_fast_stop_leaves_the_rest_of_the_roster_unrun(self):
        roster = [('ok', ''), ('broken', ''), ('nocc', '')]
        code, text = run_of(passed('ok'), failed('broken', 'nope'), roster=roster, fail_fast=True)
        self.assertEqual([f['hook'] for f in hooks.results(text, code)[1]], ['broken'])
        code, text = run_of(passed('ok'), failed('broken', 'nope'), roster=roster)
        self.assertEqual(hooks.results(text, code)[1][0]['hook'], hooks.UNOWNED, 'no stop explains nocc unrun')

    def test_records_that_cannot_attribute_a_run_name_no_hook(self):
        start = {'record': 'start', 'version': '4.2.0', 'supported': True}
        roster = {'record': 'roster', 'failFast': False, 'hooks': [{'id': 'a', 'alias': '', 'failFast': False}]}
        hook = {'record': 'hook', 'index': 0, **failed('a', 'bad')}
        end = {'record': 'end', 'code': 1}
        for why, text in (
                ('the pre-commit on PATH is no entry hook_runner.py stands in for, so it ran as is', None),
                ('it left no records', ''),
                ('its records are malformed', self.records(start)[:-5]),
                ('pre-commit 9.9 is not a version hook_runner.py supports',
                 self.records({**start, 'version': '9.9', 'supported': False})),
                ('its records stop short', self.records(start, roster, hook)),
                ('its records stop short', self.records(start, hook, end)),
                ('it selected a, a, not that hook alone',
                 self.records(start, {**roster, 'hooks': roster['hooks'] * 2, 'refused': True}, end)),
                ('its records contradict themselves', self.records(start, roster, {**hook, 'index': 1}, end)),
                ('its records contradict themselves', self.records(start, roster, {**hook, 'id': 'b'}, end)),
                ('its records contradict themselves', self.records(start, roster, hook, hook, end)),
                ('its records contradict themselves', self.records(
                    start, {**roster, 'hooks': roster['hooks'] * 2}, hook, end)),
                ("its records contradict pre-commit's exit status 1", self.records(start, {**roster, 'hooks': []},
                                                                                     end)),
                ("its records contradict pre-commit's exit status 1", self.records(
                    start, roster, hook, {**end, 'code': 3})),
                ('its records are malformed', self.records(start, roster, {'record': 'hook', 'index': 0}, end))):
            with self.subTest(why):
                self.assertEqual(hooks.results(text, 1), ([], [{
                    'hook': hooks.UNOWNED, 'error': f'pre-commit exited 1 naming no hook: {why}', 'tail': []}], None))
                with self.assertRaisesRegex(hooks.Unattributed, f'^{re.escape(why)}$'):
                    hooks.attributed(text, 1)
        # a run that passed has no failure to name
        self.assertEqual(hooks.results(None, 0), ([], [], None))

    def test_skip_must_select_the_failed_hook_alone_among_the_roster(self):
        selected = [{'id': 'a', 'alias': ''}, {'id': 'b', 'alias': 'a'}, {'id': 'c', 'alias': ''},
                    {'id': 'c', 'alias': ''}, {'id': ' d', 'alias': ''}, {'id': 'e', 'alias': ''}]
        # e's alias taken by a hook at another stage
        roster = {'hooks': selected, 'everywhere': [*selected, {'id': 'f', 'alias': 'e'}]}
        for hook, index, why in (('a', 0, 'SKIP would skip another hook by it'), ('b', 1, ''),
                                 ('c', 2, 'SKIP would skip another hook by it'), (' d', 4, 'SKIP cannot name it'),
                                 ('a,b', 0, 'SKIP would skip another hook by it'),
                                 ('e', 5, 'SKIP would skip another hook by it')):
            with self.subTest(hook):
                self.assertEqual(hooks.unselected({'hook': hook, 'index': index}, roster), why)
        for everywhere in (None, selected[:1]):
            self.assertEqual(hooks.unselected({'hook': 'b', 'index': 1}, {**roster, 'everywhere': everywhere}),
                             "hook_runner.py's record of the hooks at every stage is missing or malformed")

    def test_every_stages_hooks_come_whole_or_not_at_all(self):
        code, text = run_of(failed('a', 'bad'))
        start, everywhere, *rest = text.splitlines(keepends=True)
        self.assertEqual(hooks.attributed(text, code)[0]['everywhere'],
                         [{'id': 'a', 'alias': '', 'stages': ['pre-commit']}])
        for case, records in (('missing', [start, *rest]),
                              ('no stages', [start, everywhere.replace(', "stages": ["pre-commit"]', ''), *rest]),
                              ('not a list', [start, json.dumps({'record': 'hooks', 'hooks': {}}) + '\n', *rest])):
            with self.subTest(case):
                roster, ran = hooks.attributed(''.join(records), code)
                self.assertEqual((roster['everywhere'], [r['id'] for r in ran]), (None, ['a']))


if __name__ == '__main__':
    unittest.main()
