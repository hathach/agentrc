"""Tests for fold-commits' fold.py against real temporary repositories and a bare remote."""
import contextlib
import importlib.util
import io
import json
import ntpath
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors, pid_alive, tmpdir, wait_for  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'fold-commits' / 'scripts' / 'fold.py'
spec = importlib.util.spec_from_file_location('fold_commits_fold', SCRIPT)
fold = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fold)

ENV = git_env()
# git exports its location to a hook; one that runs git elsewhere must drop it first.
ELSEWHERE = 'unset $(git rev-parse --local-env-vars)'


def setUpModule():
    guard_survivors(__name__)


class FoldTest(unittest.TestCase):
    def setUp(self):
        self.repo = tmpdir(self) / 'repo'
        self.remote = tmpdir(self) / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(self.remote)], check=True, env=ENV)
        subprocess.run(['git', 'init', '-q', '-b', 'task', str(self.repo)], check=True, env=ENV)
        self.git('remote', 'add', 'origin', str(self.remote))
        self.base = self.commit('base', a='a\n')
        self.git('push', '-q', 'origin', 'task:main')

    def git(self, *argv, env=ENV):
        return subprocess.run(['git', *argv], cwd=self.repo, env=env, check=True,
                              capture_output=True, encoding='utf-8').stdout

    def commit(self, message, env=ENV, **files):
        for name, text in files.items():
            path = self.repo / name.replace('__', '/')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', message, env=env)
        return self.head()

    def head(self):
        return self.git('rev-parse', 'HEAD').strip()

    def hook(self, body, name='pre-commit'):
        hook = self.repo / '.git' / 'hooks' / name
        hook.write_text(f'#!/bin/sh\n{body}\n', newline='\n')
        hook.chmod(0o755)

    def state(self):
        """What a refusal leaves alone: HEAD and its branch, the index, the worktrees' number, the checkout's files."""
        def read(*argv):
            # bytes: a branch or folder name may not be UTF-8
            return subprocess.run(['git', *argv], cwd=self.repo, env=ENV, check=True, capture_output=True).stdout
        files = {}
        for path in self.repo.rglob('*'):
            name = path.relative_to(self.repo)
            if name.parts[0] != '.git' and (path.is_symlink() or path.is_file()):
                files[str(name)] = (path.lstat().st_mode, os.readlink(path) if path.is_symlink() else path.read_bytes())
        return {'head': read('rev-parse', 'HEAD', '--symbolic-full-name', 'HEAD'), 'index': read('ls-files', '-s'),
                'worktrees': len(read('worktree', 'list').splitlines()), 'files': files}

    def run_script(self, *argv, env=ENV, cwd=None, hook_moves=False):
        """The script's exit code and JSON line; a refusal must leave state() as it was, unless a hook_moves it."""
        before = self.state()
        done = subprocess.run([sys.executable, str(SCRIPT), *argv], cwd=cwd or self.repo, env=env,
                              capture_output=True, encoding='utf-8')
        out = json.loads(done.stdout.splitlines()[-1])
        if out['outcome'] == 'refused' and not hook_moves:
            self.assertEqual(self.state(), before, f'changed by a refusal: {out}')
        return done.returncode, out

    def plan(self, base=None):
        return self.run_script('plan', '--base', base or self.base)

    def plan_by_fetch(self):
        """plan with no push destination listed: what the fetches alone protect."""
        with mock.patch.object(fold, 'push_sources', return_value={}):
            return self.run_main('plan', '--base', self.base)

    def groups_file(self, *groups, head=None, base=None):
        spec = tmpdir(self) / 'groups.json'
        spec.write_text(json.dumps({'base': base or self.base, 'head': head or self.head(), 'groups': [
            {'commits': g} if isinstance(g, list) else g for g in groups]}), encoding='utf-8')
        return str(spec)

    def apply(self, *groups, **pins):
        return self.run_script('apply', '--groups', self.groups_file(*groups, **pins))

    def fetches(self, *refspecs, remote='origin'):
        self.git('config', '--unset-all', f'remote.{remote}.fetch')
        for refspec in refspecs:
            self.git('config', '--add', f'remote.{remote}.fetch', refspec)

    def series(self):
        """Two units, each with a later repair: the series a fold exists for."""
        return [self.commit('msc: add the reader', msc='1\n'), self.commit('hid: add the parser', hid='1\n'),
                self.commit('fix the reader', msc='1\n2\n'), self.commit('fix the parser', hid='1\n2\n')]

    def refused(self, result, *said):
        """A refusal naming said; run_script checked that it changed nothing."""
        code, out = result
        self.assertEqual((code, out['outcome']), (2, 'refused'), out)
        for phrase in said:
            self.assertIn(phrase, out['error'])

    def test_plan_lists_only_what_no_remote_or_base_holds(self):
        pushed = self.commit('pushed', b='b\n')
        self.git('push', '-q', 'origin', 'task:review')
        self.git('update-ref', '-d', 'refs/remotes/origin/review')   # a stale view: the fetch must bring it back
        first = self.commit('one', c__d='c\n')
        second = self.commit('two', a='a2\n', e='e\n')
        self.git('branch', 'lane', first)
        code, out = self.plan()
        self.assertEqual((code, out['outcome'], out['branch'], out['head'], out['onto']),
                         (0, 'planned', 'task', second, pushed))
        self.assertEqual([(c['sha'], c['subject'], c['author'], c['paths']) for c in out['commits']],
                         [(first, 'one', 't <t@t>', ['c/d']), (second, 'two', 't <t@t>', ['a', 'e'])])
        self.assertEqual((out['remotes'], out['alsoOn']), (['origin'], ['lane']))
        code, out = self.plan(base=first)
        self.assertEqual((out['onto'], [c['sha'] for c in out['commits']]), (first, [second]), 'base is a lower bound')

    def test_plan_with_nothing_unpublished(self):
        code, out = self.plan()
        self.assertEqual((code, out['outcome'], out['commits'], out['onto']), (0, 'nothing', [], self.base))

    def test_every_remote_is_read_and_none_is_fine(self):
        fork = tmpdir(self) / 'fork.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(fork)], check=True, env=ENV)
        self.git('remote', 'add', 'fork', str(fork))
        self.git('config', 'remote.fork.skipFetchAll', 'true')
        pushed = self.commit('on the fork', b='b\n')
        self.git('push', '-q', 'fork', 'task:review')
        self.git('update-ref', '-d', 'refs/remotes/fork/review')
        later = self.commit('later', c='c\n')
        code, out = self.plan()
        self.assertEqual((out['remotes'], out['onto'], [c['sha'] for c in out['commits']]),
                         (['fork', 'origin'], pushed, [later]))
        for remote in ('fork', 'origin'):
            self.git('remote', 'remove', remote)
        code, out = self.plan()
        self.assertEqual((code, out['remotes'], [c['sha'] for c in out['commits']]), (0, [], [pushed, later]))

    def test_a_remote_is_read_by_its_exact_name(self):
        fork = tmpdir(self) / 'fork.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(fork)], check=True, env=ENV)
        pushed = self.commit('on the fork', b='b\n')
        self.git('push', '-q', str(fork), 'task:review')
        later = self.commit('later', c='c\n')
        # -n is an option of fetch, -q one of ls-remote too, which only a named source beside a negative refspec runs
        for name, refspecs in (('-n', ()), ('-q', ('review:upstream', '^refs/heads/main')), ('fork\u00a0', ()),
                               ('fo\u2028rk', ())):
            with self.subTest(name):
                self.git('remote', 'add', '--', name, str(fork))
                if refspecs:
                    self.fetches(*refspecs, remote=name)
                code, out = self.plan_by_fetch()
                self.git('remote', 'remove', '--', name)
                self.git('update-ref', '-d', 'refs/heads/upstream')
                self.assertEqual(code, 0, out)
                self.assertEqual((sorted(out['remotes']), out['onto'], [c['sha'] for c in out['commits']]),
                                 (sorted((name, 'origin')), pushed, [later]))

    def test_a_ref_name_holding_a_unicode_line_separator_protects_what_it_holds(self):
        pushed = self.commit('pushed', b='b\n')
        later = self.commit('later', c='c\n')
        for separator in ('\u2028', '\x85'):
            name = f'x{separator}y'
            # the first and the last on no remote, so that no fetch reports them
            cases = {'a glob destination': ([['update-ref', f'refs/upstream/{name}', pushed]],
                                            ['+refs/heads/*:refs/upstream/*']),
                     'a named source and destination': (
                         [['push', '-q', 'origin', f'{pushed}:refs/heads/{name}']],
                         [f'{name}:refs/upstream/{name}', '^refs/heads/main']),
                     'a tag the next remote prunes': (
                         [['tag', name, pushed], ['remote', 'add', 'pruner', str(self.remote)],
                          ['config', 'remote.pruner.prune', 'true'], ['config', 'remote.pruner.pruneTags', 'true'],
                          ['push', '-q', 'origin', f':refs/heads/{name}']],
                         ['+refs/heads/*:refs/remotes/origin/*'])}
            for case, (setup, refspecs) in cases.items():
                with self.subTest(case, separator=separator):
                    for argv in setup:
                        self.git(*argv)
                    self.fetches(*refspecs)
                    code, out = self.plan_by_fetch()
                    self.git('update-ref', '-d', f'refs/upstream/{name}')
                    self.assertEqual((code, out.get('onto'), [c['sha'] for c in out.get('commits', ())]),
                                     (0, pushed, [later]), out)
            self.git('remote', 'remove', 'pruner')

    def test_a_refspec_writing_outside_refs_remotes_protects_what_it_fetches(self):
        pushed = self.commit('pushed', b='b\n')
        self.git('push', '-q', 'origin', 'task:review')
        later = self.commit('later', c='c\n')
        # the second a name git spells out as refs/heads/upstream; the third writes beside the branch itself, which
        # its negative refspec keeps the fetch from writing; the fourth a short source a negative does not exclude; the
        # fifth a glob under refs/ that matches nothing; the last HEAD by its other name
        self.git('--git-dir', str(self.remote), 'symbolic-ref', 'HEAD', 'refs/heads/review')
        for refspecs in (['+refs/heads/*:refs/upstream/*'], ['refs/heads/review:upstream'],
                         ['+refs/heads/*:refs/heads/*', '^refs/heads/task'], ['review:upstream', '^refs/heads/main'],
                         ['refs/heads/review:upstream', '+refs/pull/*/head:refs/pull/*'],
                         ['@:upstream', '^refs/heads/main']):
            with self.subTest(refspecs):
                self.fetches(*refspecs)
                for ref in self.git('for-each-ref', '--format=%(refname)', 'refs/remotes', 'refs/upstream',
                                    'refs/heads/upstream', 'refs/heads/main', 'refs/heads/review').split():
                    self.git('update-ref', '-d', ref)
                code, out = self.plan_by_fetch()
                self.assertEqual((code, out['onto'], [c['sha'] for c in out['commits']]), (0, pushed, [later]))
        # git matches a negative against the remote ref a short source resolves to
        for source in ('refs/heads/review', 'review'):
            with self.subTest('a negative refspec excludes a named source', source=source):
                self.fetches(f'{source}:refs/heads/task', '^refs/heads/review')
                for ref in self.git('for-each-ref', '--format=%(refname)', 'refs/heads/main',
                                    'refs/heads/review').split():
                    self.git('update-ref', '-d', ref)
                code, out = self.plan_by_fetch()
                self.assertEqual((code, out['onto'], [c['sha'] for c in out['commits']]),
                                 (0, self.base, [pushed, later]))

    def test_a_remote_fetched_into_no_local_ref_refuses(self):
        pushed = self.commit('pushed', b='b\n')
        self.git('push', '-q', 'origin', 'task:review')
        self.git('update-ref', '-d', 'refs/remotes/origin/review')
        # what git fetches from a remote without a refspec
        self.git('--git-dir', str(self.remote), 'symbolic-ref', 'HEAD', 'refs/heads/review')
        later = self.commit('later', c='c\n')
        groups = self.groups_file([pushed, later])
        nowhere = 'origin has the fetch refspec {}, which maps to no local ref'
        tracked = '+refs/heads/main:refs/remotes/origin/main'
        for refspecs, said in ((['refs/heads/review'], nowhere.format('refs/heads/review')),
                               (['refs/heads/review:'], nowhere.format('refs/heads/review:')),
                               ([tracked, '+refs/heads/review'], nowhere.format('+refs/heads/review')),
                               (['+refs/heads/*:upstream/*'], nowhere.format('+refs/heads/*:upstream/*')),
                               (['^refs/heads/main'], 'origin has no fetch refspec'),
                               ([], 'origin has no fetch refspec')):
            self.fetches(*refspecs)
            for argv in (('plan', '--base', self.base), ('apply', '--groups', groups)):
                with self.subTest(refspecs, command=argv[0]):
                    self.git('reset', '-q', '--hard', later)
                    self.refused(self.run_script(*argv), said)
                    self.assertEqual(self.head(), later)

    def test_a_later_fetch_cannot_erase_what_an_earlier_one_recorded(self):
        pushed = self.commit('pushed', b='b\n')
        self.git('push', '-q', 'origin', 'task:main')
        later = self.commit('later', c='c\n')
        other = tmpdir(self) / 'other.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(other)], check=True, env=ENV)
        subprocess.run(['git', 'push', '-q', str(other), f'{self.base}:refs/heads/main'], cwd=self.repo, check=True,
                       env=ENV, capture_output=True)
        self.git('remote', 'add', 'other', str(other))
        # git remote lists origin first, so other's fetch comes later and would undo what origin's wrote
        alias = ['symbolic-ref', 'refs/shared/one', 'refs/shared/two']
        cases = {'a shared destination': ([], ['+refs/heads/*:refs/shared/*'], ['+refs/heads/*:refs/shared/*']),
                 'a symbolic destination': ([alias], ['+refs/heads/main:refs/shared/one'],
                                            ['+refs/heads/main:refs/shared/two']),
                 # one fetch: git before 2.51 writes one, through to two, then two; later ones, which batch a fetch's
                 # updates, reject the pair and fail the fetch
                 'a symbolic destination in one fetch': (
                     [['push', '-q', 'origin', f'{self.base}:refs/heads/old'], alias],
                     ['+refs/heads/main:refs/shared/one', '+refs/heads/old:refs/shared/two'],
                     ['+refs/heads/*:refs/remotes/other/*']),
                 'a pruned tag': ([], ['+refs/heads/none/*:refs/remotes/origin/*'],
                                  ['+refs/heads/*:refs/remotes/other/*'])}
        batches = tuple(map(int, re.search(r'(\d+)\.(\d+)', self.git('version')).groups())) >= (2, 51)
        for case, (setup, ours, theirs) in cases.items():
            with self.subTest(case):
                for ref in self.git('for-each-ref', '--format=%(refname)', 'refs/shared', 'refs/remotes',
                                    'refs/tags').split():
                    self.git('update-ref', '--no-deref', '-d', ref)
                for argv in setup:
                    self.git(*argv)
                self.fetches(*ours)
                self.git('config', '--unset-all', 'remote.other.fetch')
                for spec in theirs:
                    self.git('config', '--add', 'remote.other.fetch', spec)
                if case == 'a pruned tag':
                    # only a tag holds pushed, and other's fetch prunes every tag other lacks
                    subprocess.run(['git', '--git-dir', str(self.remote), 'tag', 'v1', pushed], check=True, env=ENV)
                    for key, value in (('remote.origin.tagOpt', '--tags'), ('remote.other.prune', 'true'),
                                       ('remote.other.pruneTags', 'true')):
                        self.git('config', key, value)
                code, out = self.plan_by_fetch()
                if case == 'a symbolic destination in one fetch' and batches and code:
                    self.refused((code, out), 'cannot fetch origin, so what it holds is unknown')
                    continue
                self.assertEqual((code, out['onto'], [c['sha'] for c in out['commits']]), (0, pushed, [later]), out)

    def test_a_remote_whose_refs_cannot_be_checked_after_the_fetch_refuses(self):
        self.commit('pushed', b='b\n')
        self.git('push', '-q', 'origin', 'task:review')
        spec = 'refs/heads/review:refs/upstream/review'
        self.fetches(spec, '^refs/heads/main')
        real = fold.tried

        def unlisted(*argv, **kw):
            if argv[0] == 'ls-remote':
                return subprocess.CompletedProcess(argv, 128, '', 'fatal: hung up')
            return real(*argv, **kw)

        def deleted(*argv, **kw):
            if argv[0] == 'ls-remote':
                self.git('push', '-q', 'origin', ':review')
            return real(*argv, **kw)
        for tried, said in (
                (unlisted, f'cannot list origin, so what its refspec {spec} fetched is unknown: fatal: hung up'),
                (deleted, f'origin no longer has the ref its refspec {spec} fetched')):
            with self.subTest(tried.__name__), mock.patch.dict(os.environ, ENV, clear=True), \
                    contextlib.chdir(self.repo), mock.patch.object(fold, 'tried', tried), \
                    self.assertRaisesRegex(fold.Refused, said):
                fold.survey(self.base)

    def bare(self, name):
        path = tmpdir(self) / name
        subprocess.run(['git', 'init', '-q', '--bare', str(path)], check=True, env=ENV)
        return path

    def published(self, commits):
        """plan lists none of commits, and apply, run without a plan before it, refuses them."""
        groups = self.groups_file(commits)
        for argv in (('apply', '--groups', groups), ('plan', '--base', self.base)):
            code, out = self.run_script(*argv)
            if argv[0] == 'plan':
                self.assertEqual((code, out['outcome'], out.get('commits')), (0, 'nothing', []), out)
            else:
                self.refused((code, out), 'unplanned or repeated')
            self.assertEqual(self.head(), commits[-1])

    def test_a_push_destination_no_fetch_reads_protects_what_it_holds(self):
        commits = self.series()
        fork = self.bare('fork.git')
        self.git('config', 'fetch.prune', 'true')
        # up as origin's URL spells it, backslashes on Windows: pushInsteadOf compares text
        url, up = fork.as_posix(), str(self.remote)
        cases = {'a pushurl': [('remote.origin.pushurl', url)],
                 'a second url': [('remote.origin.url', url)],
                 'a pushInsteadOf': [(f'url.{url}.pushInsteadOf', up)],
                 'a pushRemote URL': [('branch.task.pushRemote', url)],
                 'a pushDefault URL': [('remote.pushDefault', url)],
                 "the branch's remote a URL": [('branch.task.remote', url), ('branch.task.merge', 'refs/heads/task')],
                 'a pushRemote URL pushInsteadOf rewrites': [
                     ('branch.task.pushRemote', 'fork:x.git'), (f'url.{url[:-len("fork.git")]}.pushInsteadOf', 'fork:'),
                     (f'url.{url}.pushInsteadOf', 'fork:x.git')],
                 'a pushRemote naming such a remote': [
                     ('remote.fork.url', up), ('remote.fork.fetch', '+refs/heads/*:refs/remotes/fork/*'),
                     ('remote.fork.pushurl', url), ('branch.task.pushRemote', 'fork')]}
        config = (self.repo / '.git' / 'config').read_bytes()
        for case, settings in cases.items():
            with self.subTest(case):
                for key, value in settings:
                    self.git('config', '--add', key, value)
                to = next((v for k, v in settings if k.endswith(('pushRemote', 'pushDefault'))), 'origin')
                self.git('push', '-q', url if case.startswith("the branch's") else to, 'task:refs/heads/task')
                subprocess.run(['git', '--git-dir', str(fork), 'rev-parse', '--verify', '-q', 'refs/heads/task'],
                               check=True, env=ENV, capture_output=True)
                self.published(commits)
            (self.repo / '.git' / 'config').write_bytes(config)
            for path, ref in ((fork, 'refs/heads/task'), (self.remote, 'refs/heads/task')):
                subprocess.run(['git', '--git-dir', str(path), 'update-ref', '-d', ref], env=ENV, capture_output=True)
            self.git('fetch', '-q', 'origin')

    def test_a_push_destination_tip_missing_here_protects_what_it_is_built_on(self):
        commits = self.series()
        fork, other = self.bare('fork.git'), tmpdir(self) / 'other'
        self.git('config', 'fetch.prune', 'true')
        self.git('remote', 'set-url', '--push', 'origin', str(fork))
        self.git('push', '-q', 'origin', 'task')
        subprocess.run(['git', 'clone', '-q', '-b', 'task', str(fork), str(other)], check=True, env=ENV,
                       capture_output=True)
        for argv in (['commit', '-q', '--allow-empty', '-m', 'theirs'], ['push', '-q', 'origin', 'task']):
            subprocess.run(['git', *argv], cwd=other, check=True, env=ENV)
        refs = self.git('for-each-ref')
        self.published(commits)
        self.assertEqual(self.git('for-each-ref').splitlines(),
                         [r for r in refs.splitlines() if 'origin/task' not in r], 'fetched into no ref')

    def test_a_push_destination_that_cannot_be_read_refuses(self):
        commits = self.series()
        groups = self.groups_file(commits)
        gone = (self.repo / 'no-such-repo').as_posix()
        elsewhere = self.bare('elsewhere.git').as_posix()
        for key, value, more, said in (
                ('remote.origin.pushurl', gone, (), 'cannot list where a push to origin goes'),
                ('branch.task.pushRemote', gone, (), 'cannot list where what branch.task.pushRemote names goes'),
                ('remote.pushDefault', gone, (), 'cannot list where what remote.pushDefault names goes'),
                # written to mid:x, which reading would turn into elsewhere
                ('remote.origin.pushurl', 'far:x',
                 (('url.mid:.insteadOf', 'far:'), (f'url.{elsewhere}.insteadOf', 'mid:x')),
                 'a push to origin goes to a URL that insteadOf rewrites')):
            with self.subTest(key, value=value):
                for each in ((key, value), *more):
                    self.git('config', *each)
                for argv in (('plan', '--base', self.base), ('apply', '--groups', groups)):
                    self.refused(self.run_script(*argv), said)
                for each in ((key, value), *more):
                    self.git('config', '--unset', each[0])

    def test_a_refusal_holds_no_password_of_a_url(self):
        # git's own words: of an unescaped / the part before it is the host, named again after the URL
        for said, want in (
                ("could not read Password for 'https://SECRET@h.io': terminal prompts disabled",
                 "could not read Password for 'https://***@h.io': terminal prompts disabled"),
                ("unable to access 'https://ci:SEC@RET@h.io/r/': Could not resolve host: h.io",
                 "unable to access 'https://***@h.io/r/': Could not resolve host: h.io"),
                ("unable to access 'https://ci:SEC'RET@h.io/r/': no", "unable to access 'https://***@h.io/r/': no"),
                ("unable to access 'https://SEC/RET@h.io/r/': Could not resolve host: SEC",
                 "unable to access 'https://***@h.io/r/': Could not resolve host: ***"),
                ("unable to access 'https://ci:12/RET@h.io/r/': Failed to connect to ci port 12 after 9 ms",
                 "unable to access 'https://***@h.io/r/': Failed to connect to *** port *** after 9 ms"),
                ("https://h.io/a failed\nmail me@h.io", "https://h.io/a failed\nmail me@h.io")):
            with self.subTest(said):
                self.assertEqual(str(fold.Refused(said)), want)
        self.series()
        for key, what in (('remote.origin.url', 'cannot fetch origin'),
                          ('remote.origin.pushurl', 'cannot list where a push to origin goes')):
            with self.subTest(key):
                before = self.git('config', '--get', 'remote.origin.url').strip()
                self.git('config', key, 'https://ci:SEC/RET@127.0.0.1/r')   # refused for its port, nothing connected to
                code, out = self.plan()
                self.git('config', 'remote.origin.url', before)
                self.refused((code, out), what, "unable to access 'https://***@127.0.0.1/r/'")
                self.assertNotRegex(out['error'], 'SEC|RET')

    def test_a_refusal_naming_the_command_holds_no_password_either(self):
        with mock.patch.dict(os.environ, ENV, clear=True), contextlib.chdir(self.repo), \
                self.assertRaisesRegex(fold.Refused, r'^git rev-parse --verify https://\*\*\*@host/r: fatal: ') as raised:
            fold.git('rev-parse', '--verify', 'https://ci:SECRET@host/r')
        self.assertNotIn('SECRET', str(raised.exception))

    def test_a_remote_whose_refspec_leaves_the_pushed_branch_out_protects_it(self):
        commits = self.series()
        fork = self.bare('fork.git')
        groups = self.groups_file(commits)
        main = '+refs/heads/main:refs/remotes/{0}/main'
        cases = {'pushed through another remote': [
                     ('remote.origin.pushurl', str(fork)), ('remote.fork.url', str(fork)),
                     ('remote.fork.fetch', main.format('fork')), ('fetch.prune', 'true')],
                 'a single-branch clone': [], 'a single-branch clone that prunes': [('fetch.prune', 'true')]}
        config = (self.repo / '.git' / 'config').read_bytes()
        for case, settings in cases.items():
            with self.subTest(case):
                for key, value in settings:
                    self.git('config', key, value)
                if case.startswith('a single'):
                    self.fetches(main.format('origin'))
                self.git('push', '-q', 'origin', f'{self.base}:refs/heads/main', 'task')
                if case == 'a single-branch clone':
                    # what its own push may have recorded is gone, as in a clone made after the push
                    self.git('update-ref', '-d', 'refs/remotes/origin/task')
                code, out = self.plan()
                self.assertEqual((code, out['outcome']), (0, 'nothing'), out)
                self.refused(self.run_script('apply', '--groups', groups), 'unplanned or repeated')
                self.assertEqual(self.head(), commits[-1])
            self.git('push', '-q', 'origin', ':task')
            (self.repo / '.git' / 'config').write_bytes(config)

    def test_a_remote_is_listed_by_name_and_this_repository_not_at_all(self):
        commits = self.series()
        up = self.remote.as_posix()
        # a fetch and a push of up:x reach the remote; the URL that gives, read bare, would be rewritten once more
        for key, value in ((f'url.{up}.insteadOf', 'up:x'), ('url.nowhere:.insteadOf', up),
                           ('remote.origin.url', 'up:x'), ('remote.pushDefault', 'origin'),
                           ('branch.task.remote', '.')):
            self.git('config', key, value)
        real, read = fold.listed, []

        def listed(source, what):
            read.append(source)
            return real(source, what)
        with mock.patch.dict(os.environ, ENV, clear=True), contextlib.chdir(self.repo), \
                mock.patch.object(fold, 'listed', listed):
            self.assertEqual([c['sha'] for c in fold.survey(self.base)['commits']], commits)
        self.assertEqual(read, ['origin'])

    def test_a_tag_protects_what_it_holds(self):
        tagged = self.commit('released', b='b\n')
        self.git('tag', 'v1')
        later = self.commit('later', c='c\n')
        code, out = self.plan()
        self.assertEqual((out['onto'], [c['sha'] for c in out['commits']]), (tagged, [later]))

    def test_plan_refusals(self):
        self.commit('one', b='b\n')
        with self.subTest('dirty'):
            (self.repo / 'a').write_text('edited\n')
            self.refused(self.plan(), 'uncommitted changes', 'a')
            self.git('add', 'a')
            self.git('checkout', '-q', 'HEAD', '--', 'b')
            (self.repo / 'a').write_text('a\n')   # staged, the file put back: HEAD and the file agree
            self.refused(self.plan(), 'uncommitted changes', 'a')
            self.git('reset', '-q', '--hard')
        with self.subTest('dirty outside the current directory, diff.relative set'):
            self.commit('sub', sub__x='x\n')
            sub = self.repo / 'sub'
            self.git('config', 'diff.relative', 'true')
            (self.repo / 'a').write_text('edited\n')
            self.refused(self.run_script('plan', '--base', self.base, cwd=sub), 'uncommitted changes', 'a')
            self.git('add', 'a')
            self.refused(self.run_script('plan', '--base', self.base, cwd=sub), 'uncommitted changes', 'a')
            self.git('reset', '-q', '--hard')
            self.git('config', '--unset', 'diff.relative')
        with self.subTest('base'):
            self.refused(self.plan(base='nope'), '--base nope names no commit')
            self.git('branch', 'side', self.base)
            self.git('checkout', '-q', 'side')
            side = self.commit('side', s='s\n')
            self.git('checkout', '-q', 'task')
            self.refused(self.plan(base=side), 'is not an ancestor of HEAD')
        with self.subTest('hook environment'):
            self.refused(self.run_script('plan', '--base', self.base, env={**ENV, 'GIT_INDEX_FILE': 'x'}),
                         'GIT_INDEX_FILE set: run it outside a git hook')
        with self.subTest('merge'):
            self.git('merge', '-q', '--no-ff', '-m', 'merge side', 'side')
            self.refused(self.plan(), f'{self.head()} is a merge')
            self.git('reset', '-q', '--hard', 'HEAD^')
        with self.subTest('empty'):
            self.git('commit', '-q', '--allow-empty', '-m', 'empty')
            self.refused(self.plan(), f'{self.head()} is an empty commit')
            self.git('reset', '-q', '--hard', 'HEAD^')
        with self.subTest('detached'):
            self.git('checkout', '-q', '--detach')
            self.refused(self.plan(), 'HEAD is detached')
            self.git('checkout', '-q', 'task')
        with self.subTest('unreachable remote'):
            self.git('remote', 'add', 'gone', str(self.repo / 'no-such-repo'))
            self.refused(self.plan(), 'cannot fetch gone, so what it holds is unknown')

    def test_apply_folds_each_repair_into_its_unit(self):
        reader, parser, fix_reader, fix_parser = self.series()
        old = self.head()
        (self.repo / 'notes.txt').write_text('untracked\n')
        code, out = self.apply([reader, fix_reader],
                               {'commits': [parser, fix_parser], 'message': 'hid: add the parser\n\nWhy.\n'})
        self.assertEqual((code, out['outcome'], out['branch'], out['onto'], out['old']),
                         (0, 'folded', 'task', self.base, old), out)
        new = self.head()
        self.assertEqual((out['new'], out['left'], out['backup']), (new, [], 'refs/fold/task'))
        self.assertEqual(self.git('rev-parse', f'{new}^{{tree}}'), self.git('rev-parse', f'{old}^{{tree}}'))
        self.assertEqual(self.git('rev-parse', 'refs/fold/task').strip(), old)
        self.assertEqual(self.git('log', '-1', '--format=%B|%an <%ae>').split(),
                         ['hid:', 'add', 'the', 'parser', 'Why.', '|t', '<t@t>'])
        self.assertEqual(self.git('log', '--reverse', '--format=%s', f'{self.base}..HEAD').splitlines(),
                         ['msc: add the reader', 'hid: add the parser'])
        self.assertEqual([(g['sha'], g['subject'], g['from']) for g in out['groups']],
                         [(self.git('rev-parse', 'HEAD^').strip(), 'msc: add the reader', [reader, fix_reader]),
                          (new, 'hid: add the parser', [parser, fix_parser])])
        self.assertEqual(self.git('show', '--format=', '--name-only', 'HEAD^').split(), ['msc'])
        self.assertEqual(self.git('log', '-1', '--format=%aI', 'HEAD^'), self.git('log', '-1', '--format=%aI', reader))
        self.assertEqual(self.git('status', '--porcelain').split(), ['??', 'notes.txt'], 'index and files untouched')
        self.assertEqual(len(self.git('worktree', 'list').splitlines()), 1)
        self.assertIn('fold-commits: 4 commits into 2', self.git('reflog', 'show', 'task', '-1'))

    def test_dirty_ide_metadata_is_left_as_it_is(self):
        self.commit('track ide', **{'.idea__cmake.xml': 'profile A\n'})
        self.git('push', '-q', 'origin', 'task:main')
        commits = [self.commit('one', b='1\n'), self.commit('fix one', b='1\n2\n')]
        (self.repo / '.idea' / 'cmake.xml').write_text('profile B\n')
        code, out = self.apply(commits, base=self.git('rev-parse', 'HEAD~2').strip())
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        self.assertEqual((self.repo / '.idea' / 'cmake.xml').read_text(), 'profile B\n')
        self.assertEqual(self.git('status', '--porcelain').split(), ['M', '.idea/cmake.xml'])

    def test_a_tag_named_like_the_branch(self):
        reader, parser, fix_reader, fix_parser = self.series()
        old = self.head()
        self.git('tag', 'task', self.base)
        self.git('branch', 'lane', reader)
        code, out = self.plan()
        self.assertEqual((out['branch'], out['alsoOn']), ('task', ['lane']))
        code, out = self.apply([reader, fix_reader], [parser, fix_parser])
        self.assertEqual((code, out['outcome'], out['branch'], out['backup']),
                         (0, 'folded', 'task', 'refs/fold/task'), out)
        self.assertEqual(self.git('rev-parse', 'refs/heads/task', 'refs/fold/task').split(), [out['new'], old])

    def test_a_branch_ending_in_unicode_whitespace_is_not_its_stripped_twin(self):
        reader, parser, fix_reader, fix_parser = self.series()
        old = self.head()
        self.git('branch', 'lane\u2028two', reader)
        self.git('checkout', '-q', '-b', 'task\u00a0')
        code, out = self.plan()
        self.assertEqual((out['branch'], out['alsoOn']), ('task\u00a0', ['lane\u2028two', 'task']))
        code, out = self.apply([reader, fix_reader], [parser, fix_parser])
        self.assertEqual((code, out['outcome'], out['branch'], out['backup']),
                         (0, 'folded', 'task\u00a0', 'refs/fold/task\u00a0'), out)
        self.assertEqual(self.git('rev-parse', 'refs/heads/task\u00a0', 'refs/heads/task').split(), [out['new'], old])

    def test_a_backup_that_cannot_be_written_leaves_the_branch(self):
        commits = self.series()
        old = self.head()
        self.git('update-ref', 'refs/fold/task/earlier', self.base)   # refs/fold/task cannot be made beside it
        self.refused(self.apply(commits), f'refs/heads/task holds {old}, the old tip, and refs/fold/task holds nothing')
        self.assertEqual(self.head(), old)
        self.assertEqual(self.git('for-each-ref', '--format=%(refname)', 'refs/fold').split(),
                         ['refs/fold/task/earlier'])

    def test_a_missing_backup_refuses_though_the_rebuilt_tip_is_the_old_one(self):
        env = {**ENV, 'GIT_COMMITTER_DATE': '2001-01-01T00:00:00+00:00'}
        old = self.commit('one', env=env, b='b\n')
        groups = self.groups_file({'commits': [old], 'message': 'one\n'})
        code, out = self.run_script('apply', '--groups', groups, env=env)
        self.assertEqual((code, out.get('new')), (0, old), 'rebuilt as the same commit')
        self.git('update-ref', '-d', 'refs/fold/task')
        self.git('update-ref', 'refs/fold/task/earlier', self.base)   # refs/fold/task cannot be made beside it
        self.refused(self.run_script('apply', '--groups', groups, env=env), 'refs/fold/task holds nothing')

    def test_a_branch_moved_without_its_backup_is_moved_back(self):
        commits = self.series()
        old = self.head()
        # git moves the branch, then cannot open the backup's log: a folder is in its place
        self.git('config', 'core.logAllRefUpdates', 'always')
        stale = self.repo / '.git' / 'logs' / 'refs' / 'fold' / 'task' / 'stale'
        stale.parent.mkdir(parents=True)
        stale.touch()
        with self.subTest('moved back'):
            self.refused(self.apply(commits),
                         f'refs/heads/task holds {old}, the old tip, and refs/fold/task holds nothing')
        with self.subTest('a hook blocks the move back'):
            self.hook(f'[ "$1" != prepared ] || ! grep -q " {old} refs/heads/task$"', name='reference-transaction')
            before = self.state()
            result = self.run_script('apply', '--groups', self.groups_file(commits), hook_moves=True)
            new = self.head()
            self.assertNotEqual(new, old)
            self.refused(result, f'refs/heads/task holds {new}, not the old tip {old}, and refs/fold/task',
                         'not moved back: ')
            self.assertEqual({**self.state(), 'head': before['head']}, before, 'only the branch moved')

    def tracked_hooks(self, folder='.hooks', log=None, event='pre-commit', body=None):
        """A tracked hooks folder whose event hook sources a helper beside it, pushed with base: it is in every tree.
        With log, the helper records where each hook ran; with body, it runs that; without either, the hook rejects
        every commit. core.hooksPath is left unset for the commits a test makes next."""
        body = body or (f'echo "$PWD" >> "{log}"' if log else 'echo "the hook ran" >&2; exit 1')
        files = {f'{folder}__{event}': '#!/bin/sh\n. "$(dirname "$0")/lib.sh"\n', f'{folder}__lib.sh': f'{body}\n'}
        for name, text in files.items():
            path = self.repo / name.replace('__', '/')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        hook = f"{folder.replace('__', '/')}/{event}"
        (self.repo / hook).chmod(0o755)
        self.git('add', '-A')
        # the index, not the file: core.fileMode=false (Windows) sees no executable bit on disk
        self.git('update-index', '--chmod=+x', hook)
        self.git('commit', '-q', '-m', 'add the hooks')
        self.base = self.head()
        self.git('push', '-q', 'origin', 'task:main')

    def link(self, path, target):
        """A tracked symlink, made through the index so it is one on Windows too."""
        blob = subprocess.run(['git', 'hash-object', '-w', '--stdin'], cwd=self.repo, env=ENV, input=target,
                              check=True, capture_output=True, encoding='utf-8').stdout.strip()
        self.git('update-index', '--add', '--cacheinfo', f'120000,{blob},{path}')
        self.git('checkout', '--', path)

    def test_an_unset_or_absolute_hooks_path_runs_the_checkouts_hooks(self):
        commits = self.series()
        old = self.head()
        log = tmpdir(self) / 'ran.log'
        prepare = f'echo prepared >> "{log.as_posix()}"'
        self.hook('echo "the hook ran" >&2; exit 1')
        self.hook(prepare, 'post-checkout')
        self.refused(self.apply(commits), 'group 1 was not committed', 'the hook ran')
        elsewhere = tmpdir(self) / 'hooks'
        elsewhere.mkdir()
        for name, body in (('pre-commit', 'echo "the absolute hook ran" >&2; exit 1'),
                           ('post-checkout', prepare)):
            (elsewhere / name).write_text(f'#!/bin/sh\n{body}\n')
            (elsewhere / name).chmod(0o755)
        self.git('config', 'core.hooksPath', str(elsewhere))
        self.refused(self.apply(commits), 'group 1 was not committed', 'the absolute hook ran')
        self.assertFalse(log.exists(), 'making the worktree runs no hook')
        self.assertEqual(self.head(), old)

    def test_a_hooks_own_git_runs_elsewhere_do_not_inherit_the_hooks_path(self):
        # A hook whose tests commit in a scratch repository (tinyusb's change-impact suite) must not run itself there.
        log = tmpdir(self) / 'nested.log'
        scratch = tmpdir(self) / 'scratch'
        # keeps GIT_CONFIG_PARAMETERS, which ELSEWHERE would drop with the location variables
        probe = ('unset $(git rev-parse --local-env-vars | grep -v "^GIT_CONFIG"); '
                 f'git init -q "{scratch}" && '
                 f'echo "$(git -C "{scratch}" config --get core.hooksPath)" >> "{log}"')
        self.tracked_hooks(body=probe)
        elsewhere = tmpdir(self) / 'hooks'
        elsewhere.mkdir()
        (elsewhere / 'pre-commit').write_text(f'#!/bin/sh\n{probe}\n')
        (elsewhere / 'pre-commit').chmod(0o755)
        self.hook(probe)
        reader, parser, fix_reader, fix_parser = self.series()
        old = self.head()
        for path in (None, str(elsewhere), '.hooks'):
            with self.subTest(path):
                self.git('reset', '-q', '--hard', old)
                if path:
                    self.git('config', 'core.hooksPath', path)
                log.unlink(missing_ok=True)
                code, out = self.apply([reader, fix_reader], [parser, fix_parser])
                self.assertEqual((code, out['outcome']), (0, 'folded'), out)
                self.assertEqual(log.read_text().splitlines(), ['', ''], 'each group ran the hook, none leaked')

    def test_a_per_worktree_hooks_path_is_still_the_one_run(self):
        # git worktree add copies the checkout's config.worktree, so the rebuilt worktree picks the same folder
        commits = self.series()
        elsewhere = tmpdir(self) / 'hooks'
        elsewhere.mkdir()
        (elsewhere / 'pre-commit').write_text('#!/bin/sh\necho "the per-worktree hook ran" >&2; exit 1\n')
        (elsewhere / 'pre-commit').chmod(0o755)
        self.git('config', 'extensions.worktreeConfig', 'true')
        self.git('config', '--worktree', 'core.hooksPath', str(elsewhere))
        self.refused(self.apply(commits), 'group 1 was not committed', 'the per-worktree hook ran')

    def test_a_hooks_path_the_temporary_worktree_would_not_pick_refuses(self):
        commits = self.series()
        elsewhere = tmpdir(self) / 'hooks'
        elsewhere.mkdir()
        include = tmpdir(self) / 'hooks.inc'
        include.write_text(f'[core]\n\thooksPath = {elsewhere.as_posix()}\n', encoding='utf-8')
        # matches the checkout's branch, not the detached temporary worktree
        self.git('config', 'includeIf.onbranch:task.path', str(include))
        self.refused(self.apply(commits), 'the temporary worktree would run the hooks in')

    def test_a_hooks_path_the_temporary_worktree_cannot_reach_refuses(self):
        commits = self.series()
        parent = tmpdir(self)
        own, blocked = parent / 'hooks', f'{parent.as_posix()}/blocker/../hooks'
        own.mkdir()
        (parent / 'blocker').write_text('')
        if os.path.isdir(blocked):
            self.skipTest('.. is collapsed as text here (Windows): the path reaches the folder')
        include = tmpdir(self) / 'hooks.inc'
        include.write_text(f'[core]\n\thooksPath = {own.as_posix()}\n', encoding='utf-8')
        # the checkout's branch reads own, the detached temporary worktree a path to it through a file
        self.git('config', 'core.hooksPath', blocked)
        self.git('config', 'includeIf.onbranch:task.path', str(include))
        self.refused(self.apply(commits), f'the temporary worktree would run the hooks in {blocked}')

    def test_no_hook_of_another_folder_runs_before_the_refusal(self):
        reader, parser, fix_reader, fix_parser = self.series()
        groups = [reader, fix_reader], [parser, fix_parser]
        own, other, log = tmpdir(self) / 'own', tmpdir(self) / 'other', tmpdir(self) / 'ran.log'
        for folder, name, body in ((own, 'pre-commit', f'git config core.hooksPath "{other.as_posix()}"'),
                                   (other, 'post-index-change', f'echo $(git ls-files) >> "{log.as_posix()}"')):
            folder.mkdir()
            (folder / name).write_text(f'#!/bin/sh\n{body}\n')
            (folder / name).chmod(0o755)
        include = tmpdir(self) / 'hooks.inc'
        include.write_text(f'[core]\n\thooksPath = {own.as_posix()}\n', encoding='utf-8')
        with self.subTest('making the worktree'):
            # the checkout's branch reads own, the detached temporary worktree other
            self.git('config', 'core.hooksPath', other.as_posix())
            self.git('config', 'includeIf.onbranch:task.path', str(include))
            self.refused(self.apply(*groups), 'group 1: the temporary worktree would run the hooks in')
            self.assertFalse(log.exists())
        with self.subTest("picking after an earlier group's hook switched the folder"):
            self.git('config', '--unset', 'includeIf.onbranch:task.path')
            self.git('config', 'core.hooksPath', own.as_posix())
            log.unlink(missing_ok=True)
            self.refused(self.apply(*groups), 'group 2: the temporary worktree would run the hooks in', 'other')
            self.assertFalse(log.exists())

    def test_a_group_that_repoints_the_hooks_alias_refuses(self):
        self.tracked_hooks(body='exit 0')
        self.link('h', '.hooks')
        if not os.path.islink(self.repo / 'h'):
            self.skipTest('core.symlinks=false: no link to follow')
        self.base = self.commit('alias the hooks')
        self.git('push', '-q', 'origin', 'task:main')
        commits = [self.commit('one', b='1\n'), self.commit('fix one', b='1\n2\n')]
        self.link('h', 'none')
        self.git('commit', '-q', '-m', 'repoint the alias')
        commits.append(self.head())
        include = tmpdir(self) / 'hooks.inc'
        include.write_text('[core]\n\thooksPath = .hooks\n', encoding='utf-8')
        # the checkout's branch reads .hooks, the detached temporary worktree h
        self.git('config', 'core.hooksPath', 'h')
        self.git('config', 'includeIf.onbranch:task.path', str(include))
        self.refused(self.apply(commits[:2], commits[2:]),
                     'group 2: the temporary worktree would run the hooks in')

    def test_a_linked_checkout_runs_the_shared_hooks(self):
        lane = tmpdir(self) / 'lane'
        self.git('worktree', 'add', '-q', '-b', 'lane', str(lane), self.base)
        (lane / 'b').write_text('1\n')
        subprocess.run(['git', 'add', 'b'], cwd=lane, env=ENV, check=True)
        subprocess.run(['git', 'commit', '-qm', 'one'], cwd=lane, env=ENV, check=True)
        self.hook('echo "the shared hook ran" >&2; exit 1')
        head = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=lane, env=ENV, check=True, capture_output=True,
                              encoding='utf-8').stdout.strip()
        code, out = self.run_script('apply', '--groups', self.groups_file({'commits': [head], 'message': 'b: one'},
                                                                         head=head), cwd=lane)
        self.assertEqual((code, out['outcome']), (2, 'refused'), out)
        self.assertIn('the shared hook ran', out['error'])

    def test_a_tracked_hooks_folder_runs_in_every_group(self):
        log = tmpdir(self) / 'ran.log'
        self.tracked_hooks(log=log)
        reader, parser, fix_reader, fix_parser = self.series()
        self.git('config', 'core.hooksPath', '.hooks')
        code, out = self.apply([reader, fix_reader], [parser, fix_parser])
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        ran = log.read_text().splitlines()
        self.assertEqual(len(ran), 2, 'each group ran the hook and its helper')
        self.assertNotIn(str(self.repo), ran, "in the rebuilt tree, not the checkout's")

    def test_a_checkout_folder_ending_in_unicode_whitespace_runs_its_hooks(self):
        log = tmpdir(self) / 'ran.log'
        self.tracked_hooks(log=log)
        reader, parser, fix_reader, fix_parser = self.series()
        old = self.head()
        self.hook(f'echo own >> "{log}"')
        self.repo = self.repo.rename(self.repo.with_name('repo\u00a0'))
        for path in (None, '.hooks'):
            with self.subTest(path):
                self.git('reset', '-q', '--hard', old)
                if path:
                    self.git('config', 'core.hooksPath', path)
                log.unlink(missing_ok=True)
                code, out = self.apply([reader, fix_reader], [parser, fix_parser])
                self.assertEqual((code, out['outcome']), (0, 'folded'), out)
                ran = log.read_text().splitlines()
                self.assertEqual((len(ran), 'own' in ran), (2, path is None), ran)

    def test_a_tracked_hook_runs_only_once_compared(self):
        log = tmpdir(self) / 'ran.log'
        self.tracked_hooks(log=log, event='reference-transaction')   # the starting commit's copy logs its folder
        commits = [self.commit(f'log {copy}', **{'.hooks__lib.sh': f'echo {copy} >> "{log}"\n'})
                   for copy in ('picked', 'compared')]
        self.git('config', 'core.hooksPath', '.hooks')
        code, out = self.apply(commits)
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        self.assertEqual(set(log.read_text().splitlines()), {'compared'})

    def test_a_hooks_change_folds_only_inside_one_group(self):
        log = tmpdir(self) / 'ran.log'
        self.tracked_hooks(log=log)
        changed = self.commit('try another helper', c='c\n', **{'.hooks__lib.sh': 'exit 0\n'})
        restored = self.commit('put the helper back', **{'.hooks__lib.sh': f'echo "$PWD" >> "{log}"\n'})
        later = self.commit('later', b='b\n')
        self.git('config', 'core.hooksPath', '.hooks')
        old = self.head()
        self.refused(self.apply([changed], [restored, later]),
                     "group 1: core.hooksPath .hooks in its rebuilt tree differs from the checkout's at lib.sh")
        self.assertEqual(self.head(), old)
        code, out = self.apply([changed, restored], [later])
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)

    def test_a_hooks_path_outside_the_rule_refuses(self):
        self.tracked_hooks()
        commits = [self.commit('one', b='1\n'), self.commit('fix one', b='1\n2\n')]
        old = self.head()
        untracked = self.repo / '.untracked'
        untracked.mkdir()
        # what git init found; unset means true, which on Windows reads the tracked +x hook as modified
        file_mode = self.git('config', 'core.fileMode').strip()

        def cases():
            yield 'empty', lambda: self.git('config', 'core.hooksPath', ''), 'core.hooksPath is set but empty'
            yield 'up', lambda: self.git('config', 'core.hooksPath', '../hooks'), 'neither absolute nor a plain folder'
            yield 'untracked folder', lambda: self.git('config', 'core.hooksPath', '.untracked'), \
                'is no folder HEAD tracks'
            if not (self.repo / '.HOOKS').exists():
                yield 'case alias', lambda: self.git('config', 'core.hooksPath', '.HOOKS'), 'is no folder HEAD tracks'
            yield 'untracked file', lambda: (self.repo / '.hooks' / 'extra').write_text('x\n'), \
                'holds files HEAD does not track: .hooks/extra'
            yield 'ignored file', lambda: ((self.repo / '.git' / 'info' / 'exclude').write_text('*.log\n'),
                                           (self.repo / '.hooks' / 'x.log').write_text('x\n')), \
                'holds files HEAD does not track: .hooks/x.log'
            yield 'skip-worktree', lambda: (self.git('update-index', '--skip-worktree', '.hooks/lib.sh'),
                                            (self.repo / '.hooks' / 'lib.sh').unlink()), \
                "group 1: core.hooksPath .hooks in its rebuilt tree differs from the checkout's at lib.sh"
            if os.name != 'nt':
                yield 'filemode', lambda: (self.git('config', 'core.fileMode', 'false'),
                                           (self.repo / '.hooks' / 'pre-commit').chmod(0o644)), \
                    "differs from the checkout's at pre-commit"
            yield 'filter', lambda: (self.git('config', 'filter.up.smudge', 'tr a-z A-Z'),
                                     self.git('config', 'filter.up.clean', 'cat'),
                                     (self.repo / '.git' / 'info' / 'attributes').write_text('*.sh filter=up\n')), \
                "differs from the checkout's at lib.sh"

        for name, setup, said in cases():
            with self.subTest(name):
                self.git('config', 'core.hooksPath', '.hooks')
                setup()
                self.refused(self.apply(commits), said)
                self.assertEqual(self.head(), old)
                for undo in (('config', 'core.fileMode', file_mode), ('config', '--remove-section', 'filter.up'),
                             ('update-index', '--no-skip-worktree', '.hooks/lib.sh')):
                    subprocess.run(['git', *undo], cwd=self.repo, env=ENV, capture_output=True)
                for path in ('.git/info/exclude', '.git/info/attributes', '.hooks/extra', '.hooks/x.log'):
                    (self.repo / path).unlink(missing_ok=True)
                self.git('checkout', '-q', '--', '.hooks')
                (self.repo / '.hooks' / 'pre-commit').chmod(0o755)

    def test_a_root_only_windows_hooks_path_refuses(self):
        found = subprocess.CompletedProcess([], 0, '\\hooks\0', '')
        with mock.patch.object(fold, 'tried', return_value=found), mock.patch.object(fold.os, 'name', 'nt'), \
                mock.patch.object(fold.os, 'path', ntpath), mock.patch.object(ntpath, 'isabs', return_value=True), \
                self.assertRaisesRegex(fold.Refused, 'neither absolute nor a plain folder'):
            fold.hooks_rule()

    def test_a_link_on_the_hooks_path_refuses(self):
        self.tracked_hooks()
        self.link('h', '.hooks')
        self.link('.hooks/up', '..')
        if not os.path.islink(self.repo / 'h'):
            self.skipTest('core.symlinks=false: no link to follow')
        self.base = self.commit('link the hooks')
        self.git('push', '-q', 'origin', 'task:main')
        commits = [self.commit('one', b='1\n')]
        for path, said in (('h', 'is no folder HEAD tracks'), ('.hooks', 'holds up, a link or special file')):
            with self.subTest(path):
                self.git('config', 'core.hooksPath', path)
                self.refused(self.apply({'commits': commits, 'message': 'one, reworded'}), said)

    @unittest.skipIf(os.name == 'nt', 'a Windows path is text, never undecodable bytes')
    def test_a_hooks_path_that_is_not_utf8_refuses(self):
        self.tracked_hooks()
        commits = self.series()
        self.hook('echo "the hook ran" >&2; exit 1')
        old, groups = self.head(), self.groups_file(commits)
        plain, odd = self.repo, self.repo.with_name(os.fsdecode(b'caf\xe9'))
        for case, path in (('unset', None), ('absolute', str(odd / '.git' / 'hooks')), ('relative', '.hooks')):
            with self.subTest(case):
                self.git('reset', '-q', '--hard', old)
                if path:
                    self.git('config', 'core.hooksPath', path)
                try:
                    self.repo = plain.rename(odd)
                except OSError:
                    self.skipTest('this filesystem refuses a non-UTF-8 name')
                try:
                    result = self.run_script('apply', '--groups', groups)
                finally:
                    self.repo = odd.rename(plain)
                self.refused(result, 'not UTF-8')
                self.assertEqual(self.head(), old)

    def raw_commit(self, rev):
        return subprocess.run(['git', 'cat-file', 'commit', rev], cwd=self.repo, env=ENV, check=True,
                              capture_output=True).stdout

    def reset_to_raw(self, raw):
        """The branch moved to the commit these bytes make, its tree the current one."""
        sha = subprocess.run(['git', 'hash-object', '-t', 'commit', '-w', '--stdin'], cwd=self.repo, env=ENV,
                             input=raw, check=True, capture_output=True).stdout.decode().strip()
        self.git('reset', '-q', '--soft', sha)
        return sha

    def test_metadata_keeps_its_bytes_whatever_the_encoding_settings(self):
        who = {**ENV, 'GIT_AUTHOR_NAME': 'Jörg Ñandú'}
        commits = [self.commit('msc: läs den', env=who, b='1\n'), self.commit('fix ü', env=who, b='1\n2\n')]
        self.git('config', 'i18n.logOutputEncoding', 'ISO-8859-1')
        self.git('config', 'i18n.commitEncoding', 'ISO-8859-1')
        code, out = self.run_script('plan', '--base', self.base)
        self.assertEqual([(c['author'], c['subject']) for c in out['commits']],
                         [('Jörg Ñandú <t@t>', 'msc: läs den'), ('Jörg Ñandú <t@t>', 'fix ü')])
        code, out = self.apply(commits)
        self.assertEqual((code, out['outcome'], out['groups'][0]['subject']), (0, 'folded', 'msc: läs den'), out)
        old, new = (self.raw_commit(rev).split(b'\n\n', 1) for rev in (commits[0], 'HEAD'))
        author = [line.rsplit(b'>', 1)[0] for line in old[0].splitlines() if line.startswith(b'author ')]
        self.assertEqual([line.rsplit(b'>', 1)[0] for line in new[0].splitlines() if line.startswith(b'author ')],
                         author)
        self.assertEqual(author, ['author Jörg Ñandú <t@t'.encode()])
        self.assertEqual(new[1], old[1])
        self.assertNotIn(b'\nencoding ', new[0])

    def test_metadata_leaves_out_the_signature_check_git_is_configured_to_show(self):
        gpg = tmpdir(self) / 'gpg'
        gpg.write_text('#!/bin/sh\necho "gpg: Good signature" >&2\n', newline='\n')
        gpg.chmod(0o755)
        self.git('config', 'gpg.program', gpg.as_posix())
        self.git('config', 'log.showSignature', 'true')
        made = self.commit('msc: add the reader', b='1\n')
        signature = b'\ngpgsig -----BEGIN PGP SIGNATURE-----\n \n stub\n -----END PGP SIGNATURE-----\n\n'
        signed = self.reset_to_raw(self.raw_commit(made).replace(b'\n\n', signature, 1))
        self.assertIn('gpg: Good signature', self.git('show', '-s', '--format=%s', signed), 'the config takes effect')
        commits = [signed, self.commit('fix the reader', b='1\n2\n')]
        code, out = self.plan()
        self.assertEqual([(c['author'], c['subject']) for c in out['commits']],
                         [('t <t@t>', 'msc: add the reader'), ('t <t@t>', 'fix the reader')])
        code, out = self.apply(commits)
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        self.assertEqual(self.message_bytes('HEAD'), b'msc: add the reader\n')

    def make_branch(self, name, start):
        """A branch whose name is these bytes, where the platform can hold it."""
        if os.name == 'nt' or subprocess.run(['git', 'branch', name, start], cwd=self.repo, env=ENV,
                                             capture_output=True).returncode:
            self.skipTest('this platform refuses a non-UTF-8 ref')

    def test_a_ref_the_fold_relies_on_that_is_not_utf8_refuses(self):
        pushed = self.commit('pushed', b='b\n')
        later = self.commit('later', c='c\n')
        self.make_branch(b'caf\xe9', pushed)
        self.fetches('+refs/heads/*:refs/upstream/*')
        self.git('push', '-q', 'origin', b'caf\xe9')
        self.git('fetch', '-q', 'origin')
        # published, then deleted there: only refs/upstream still says so, and the local branch is no part of the fold
        self.git('--git-dir', str(self.remote), 'update-ref', '-d', b'refs/heads/caf\xe9')
        self.git('branch', '-f', b'caf\xe9', self.base)
        self.refused(self.plan(), 'not UTF-8')
        self.refused(self.apply([pushed, later]), 'not UTF-8')
        self.assertEqual(self.head(), later)
        self.git('update-ref', '-d', b'refs/upstream/caf\xe9')
        code, out = self.plan()
        self.assertEqual((code, out['outcome']), (0, 'planned'), out)
        self.git('branch', '-f', b'caf\xe9', later)
        self.refused(self.plan(), 'not UTF-8')   # alsoOn would name it

    def test_a_current_branch_that_is_not_utf8_refuses(self):
        commits = self.series()
        old = self.head()
        self.make_branch(b'caf\xe9', old)
        self.git('branch', 'caf\ufffd', old)   # what a replaced byte would name
        self.git('checkout', '-q', b'caf\xe9')
        self.refused(self.plan(), 'not UTF-8')
        self.refused(self.apply(commits), 'not UTF-8')
        self.assertEqual((self.head(), self.git('rev-parse', 'refs/heads/caf\ufffd').strip()), (old, old))

    def test_metadata_that_is_not_utf8_refuses(self):
        made = self.commit('to be redone', b='1\n')
        # ISO-8859-1 in a commit that names no encoding: hash-object, as `git commit` would convert it to UTF-8
        bad = self.reset_to_raw(self.raw_commit(made).replace(b'to be redone', b'l\xe4s den'))
        commits = [bad, self.commit('fix', b='1\n2\n')]
        self.refused(self.plan(), 'not UTF-8')
        self.refused(self.apply(commits), 'not UTF-8')

    def test_groups_kept_as_they_are_fold_nothing(self):
        commits = self.series()
        old = self.head()
        code, out = self.apply(*[[sha] for sha in commits])
        self.assertEqual((code, out['outcome'], out['new'], self.head()), (0, 'nothing', old, old))
        code, out = self.apply(*[[sha] for sha in commits[:3]],
                               {'commits': [commits[3]], 'message': 'hid: fix the parser'})
        self.assertEqual((code, out['outcome']), (0, 'folded'), 'a reworded commit is a fold')
        self.assertEqual(self.git('log', '-1', '--format=%s').strip(), 'hid: fix the parser')

    def test_apply_refuses_groups_that_do_not_hold_the_plan(self):
        reader, parser, fix_reader, fix_parser = commits = self.series()
        old = self.head()
        for said, result in (
                ((f'missing {fix_parser}',), self.apply([reader, fix_reader], [parser])),
                ((f'unplanned or repeated {reader}',), self.apply([reader, fix_reader, reader], [parser, fix_parser])),
                ((f'unplanned or repeated {self.base}',), self.apply(commits + [self.base])),
                (('the groups were planned on',), self.apply(commits, head=self.base)),
                (('group 1: "fixup! x" is an autosquash subject',),
                 self.apply({'commits': commits, 'message': 'fixup! x'})),
                (('group 1: its message has no subject',), self.apply({'commits': commits, 'message': '\nbody'})),
                (('group 1: its message has no subject',), self.apply({'commits': commits, 'message': ''})),
                (('group 1: its message is not valid Unicode',),
                 self.apply({'commits': commits, 'message': 'x \ud800'})),
                (('group 2: its message credits an agent or links a session',),
                 self.apply([reader, fix_reader],
                            {'commits': [parser, fix_parser],
                             'message': 'hid: x\n\nCo-Authored-By: Claude <noreply@anthropic.com>'}))):
            with self.subTest(said=said):
                self.refused(result, *said)
                self.assertEqual(self.head(), old)
        spec = tmpdir(self) / 'groups.json'
        for text in ('not json', '[]', json.dumps({'base': self.base, 'head': old, 'groups': [{'commits': ['abc']}]}),
                     json.dumps({'base': self.base, 'head': old, 'groups': [{'commits': []}]})):
            with self.subTest(text=text):
                spec.write_text(text)
                self.refused(self.run_script('apply', '--groups', str(spec)), '--groups')

    def test_a_persons_co_author_line_is_kept_and_never_dropped(self):
        jane, joe = 'Co-authored-by: Jane Doe <jane@x.org>', 'Co-authored-by: Joe Roe <joe@x.org>'
        first = self.commit(f'one\n\n{jane}', b='1\n')
        second = self.commit('fix one\n\nCo-Authored-By: Joe Roe\n <joe@x.org>\n'
                             'Co-authored-by: Claude <noreply@anthropic.com>', b='1\n2\n')
        old = self.head()
        for groups, dropped in (([[first, second]], 'Joe Roe <joe@x.org>'),
                                ([{'commits': [first, second], 'message': f'one\n\n{joe}\n'}], jane),
                                ([{'commits': [first], 'message': 'one, reworded'}, [second]], jane)):
            with self.subTest(dropped=dropped, groups=groups):
                self.refused(self.apply(*groups), 'group 1: its message drops a person its commits credit: ', dropped)
        self.refused(self.apply([first], [second]), 'group 2: its message credits an agent or links a session')
        code, out = self.apply({'commits': [first, second], 'message': f'one\n\n{jane}\n{joe}\n'})
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        self.assertEqual(self.message_bytes('HEAD').decode(), f'one\n\n{jane}\n{joe}\n')
        self.git('reset', '-q', '--hard', old)
        self.hook('grep -v Joe "$1" > "$1.new"; mv "$1.new" "$1"', name='commit-msg')
        self.refused(self.apply({'commits': [first, second], 'message': f'one\n\n{jane}\n{joe}\n'}),
                     'group 1, as its hooks left it: its message drops a person its commits credit: ', 'Joe Roe')

    def test_a_credit_git_reads_as_a_trailer_stays_one(self):
        jane, joe = 'Co-authored-by: Jane Doe <jane@x.org>', 'Co-authored-by: Joe Roe <joe@x.org>'
        first = self.commit(f'one\n\n{jane}', b='1\n')
        second = self.commit(f'two\n\n{joe}\n\nJoe found it.', b='1\n2\n')     # Joe's line is no trailer
        old = self.head()
        said = 'its message credits a person where git reads no trailer: '
        self.refused(self.apply({'commits': [first, second], 'message': f'one\n\n{jane}\n\nMore.\n\n{joe}\n'}),
                     f'group 1: {said}{jane}')
        for message in (f'one\n\n{joe}\n\nMore.\n\n{jane}\n', f'one\n\nBefore\n---\nafter.\n\n{jane}\n{joe}\n'):
            with self.subTest(message=message):
                code, out = self.apply({'commits': [first, second], 'message': message})
                self.assertEqual((code, out['outcome']), (0, 'folded'), out)
                self.git('reset', '-q', '--hard', old)
        code, out = self.apply({'commits': [first], 'message': f'one, reworded\n\n{jane}\n'}, [second])
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        self.git('reset', '-q', '--hard', old)
        self.hook('printf "\\nChecked.\\n" >> "$1"', name='commit-msg')
        self.refused(self.apply({'commits': [first, second], 'message': f'one\n\n{joe}\n{jane}\n'}),
                     f'group 1, as its hooks left it: {said}{jane}')

    def test_a_reused_autosquash_subject_needs_a_message(self):
        commits = [self.commit('fixup! later', b='1\n'), self.commit('later', c='1\n')]
        self.refused(self.apply(commits), 'group 1: "fixup! later" is an autosquash subject')
        code, out = self.apply({'commits': commits, 'message': 'add b and c'})
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)

    def test_a_group_of_several_authors_is_refused(self):
        mine = self.commit('mine', b='1\n')
        theirs = self.commit('theirs', env={**ENV, 'GIT_AUTHOR_NAME': 'other', 'GIT_AUTHOR_EMAIL': 'o@o'},
                             b='1\n2\n')
        old = self.head()
        self.refused(self.apply([mine, theirs]), 'group 1 mixes authors: other <o@o>, t <t@t>')
        self.assertEqual(self.head(), old)
        code, out = self.apply({'commits': [mine], 'message': 'mine, reworded'}, [theirs])
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        self.assertEqual(self.git('log', '--reverse', '--format=%an', f'{self.base}..HEAD').split(), ['t', 'other'])

    def test_an_order_that_conflicts_leaves_the_branch(self):
        first = self.commit('first', b='1\n')
        second = self.commit('second', b='2\n')
        other = self.commit('other', c='c\n')
        old = self.head()
        self.refused(self.apply([second, other], [first]), f'group 1: {second} does not apply in this order')
        self.assertEqual((self.head(), self.git('status', '--porcelain')), (old, ''))

    def test_commits_that_cancel_out_are_not_a_group(self):
        added = self.commit('add', b='1\n')
        self.git('rm', '-q', 'b')
        self.git('commit', '-q', '-m', 'drop')
        dropped, kept = self.head(), self.commit('keep', c='c\n')
        self.refused(self.apply([added, dropped], [kept]), 'group 1 was not committed')
        self.assertEqual(self.head(), kept)

    def test_a_hook_failing_on_an_intermediate_commit_refuses(self):
        commits = self.series()
        old = self.head()
        # the tip passes; hid without msc's repair does not
        self.hook('if [ -f hid ] && [ "$(wc -l < msc)" -lt 2 ]; then echo "hid needs the fixed reader" >&2; exit 1; fi')
        reader, parser, fix_reader, fix_parser = commits
        self.refused(self.apply([reader], [parser, fix_parser], [fix_reader]), 'group 2 was not committed',
                     'hid needs the fixed reader')
        self.assertEqual(self.head(), old)
        code, out = self.apply([reader, fix_reader], [parser, fix_parser])
        self.assertEqual((code, out['outcome']), (0, 'folded'), 'regrouped so every commit passes')

    def test_a_hook_that_changes_the_content_refuses(self):
        commits = self.series()
        old = self.head()
        self.hook('echo generated >> stamp && git add stamp')
        self.refused(self.apply(commits[::2], commits[1::2]), 'a hook or the new order changed the content')
        self.assertEqual(self.head(), old)
        self.assertFalse((self.repo / 'stamp').exists())

    def test_a_branch_published_or_moved_while_folding_refuses(self):
        reader, parser, fix_reader, fix_parser = self.series()
        old = self.head()
        with self.subTest('published'):
            self.hook(f'{ELSEWHERE}\ngit -C "{self.repo.as_posix()}" push -q origin task:review')
            self.refused(self.apply([reader, fix_reader], [parser, fix_parser]), 'changed while folding')
            self.assertEqual(self.head(), old)
            self.assertEqual(self.plan()[1]['outcome'], 'nothing', 'the whole series is published now')
        with self.subTest('moved'):
            self.git('push', '-q', 'origin', ':review')
            self.git('fetch', '-q', '--prune', 'origin')
            self.hook(f'{ELSEWHERE}\ncd "{self.repo.as_posix()}" && [ -f later ] || '
                      '{ echo l > later && git add later && git commit -q --no-verify -m later; }')
            groups = self.groups_file([reader, fix_reader], [parser, fix_parser])
            self.refused(self.run_script('apply', '--groups', groups, hook_moves=True), 'changed while folding')
            self.assertEqual(self.state()['worktrees'], 1, 'the temporary worktree is gone')
            self.assertEqual(self.git('log', '-1', '--format=%s').strip(), 'later')
            self.assertEqual(self.git('rev-parse', 'HEAD^').strip(), old)

    def test_what_a_hook_made_of_a_commit_is_what_is_judged(self):
        commits = self.series()
        old = self.head()
        with self.subTest('message'):
            self.hook('printf "fixup! rewritten\\n" > "$1"', name='commit-msg')
            self.refused(self.apply(commits),
                         'group 1, as its hooks left it: "fixup! rewritten" is an autosquash subject')
            self.hook('printf "msc and hid, as the hook words it\\n" > "$1"', name='commit-msg')
            code, out = self.apply(commits)
            self.assertEqual((code, out['groups'][0]['subject']), (0, 'msc and hid, as the hook words it'), out)
            self.assertEqual(self.git('log', '-1', '--format=%s').strip(), 'msc and hid, as the hook words it')
            (self.repo / '.git' / 'hooks' / 'commit-msg').unlink()
            self.git('reset', '-q', '--hard', old)
        with self.subTest('parent'):
            # the old tip's tree on the old tip itself: the same content, none of it folded
            self.hook('git reset -q --soft "$(git commit-tree "HEAD^{tree}" -p task -m replaced)"', name='post-commit')
            self.refused(self.apply(commits), f'on {old}, not on {self.base}')
            self.assertEqual(self.head(), old)
        for what, amend, said in (
                ('author', '--author="other <o@o>"', 'author other <o@o>, not t <t@t>'),
                ('author date', '--date=2001-01-01T00:00:00+02:00', 'author date 2001-01-01T00:00:00+02:00, not')):
            with self.subTest(what):
                # the amend runs post-commit again: the mark stops it there
                mark = '"$(git rev-parse --git-dir)/amended"'
                self.hook(f'[ -f {mark} ] || {{ touch {mark} && git commit -q --amend --no-edit --no-verify '
                          f'{amend}; }}', name='post-commit')
                self.refused(self.apply(commits), 'group 1: a hook left', said)
                self.assertEqual(self.head(), old)

    def run_fold(self, *groups, before_swap=None, swap_exit=None, remove_fails=False):
        """fold.fold in this process on groups, its branch update-ref preceded by before_swap and exiting swap_exit,
        and with remove_fails its `worktree remove` failing without a change."""
        real = fold.tried

        def tried(*argv, **kw):
            if remove_fails and argv[:2] == ('worktree', 'remove'):
                return subprocess.CompletedProcess(argv, 1, '', 'failed')
            swap = argv[:2] == ('update-ref', '-m')
            if swap and before_swap:
                before_swap()
            done = real(*argv, **kw)
            if swap and swap_exit is not None:
                done.returncode = swap_exit
            return done
        path = self.groups_file(*groups)
        with mock.patch.dict(os.environ, ENV, clear=True), contextlib.chdir(self.repo), \
                mock.patch.object(fold, 'tried', tried):
            return fold.fold(path)

    def test_the_branch_is_read_back_after_the_swap(self):
        commits = self.series()
        old = self.head()
        with self.subTest('moved since the second plan'):
            with self.assertRaisesRegex(fold.Refused, r'refs/heads/task holds \w+, not the old tip'):
                self.run_fold(commits, before_swap=lambda: self.git('commit', '-q', '--allow-empty', '-m', 'late'))
            self.assertEqual(self.git('rev-parse', 'HEAD^').strip(), old, 'the late commit stands')
            self.git('reset', '-q', '--hard', old)
        with self.subTest('moved by a command that then failed'):
            out = self.run_fold(commits, swap_exit=1)
            self.assertEqual((out['outcome'], out['new'], out['old']), ('folded', self.head(), old))
            self.assertEqual(self.git('rev-parse', 'refs/fold/task').strip(), old)

    def test_the_ref_transaction_reaches_git_as_bytes(self):
        # A text-mode file would write each \n as \r\n on Windows.
        commits = self.series()
        old = self.head()
        real, sent = subprocess.Popen, []

        def popen(argv, **kw):
            if kw.get('stdin'):
                sent.append(kw['stdin'].read())
                kw['stdin'].seek(0)
            return real(argv, **kw)
        with mock.patch.object(fold.subprocess, 'Popen', popen):
            out = self.run_fold(commits)
        self.assertIn(f"update refs/heads/task {out['new']} {old}\nupdate refs/fold/task {old}\n".encode(), sent)

    def message_bytes(self, rev):
        # bytes: a text-mode read would turn \r\n into \n
        return self.raw_commit(rev).split(b'\n\n', 1)[1]

    def test_a_kept_message_ignores_the_configured_cleanup_and_a_given_one_does_not(self):
        reader, parser, fix_reader, fix_parser = self.series()
        text = 'msc: add the reader\n\n# a heading\n\n\nWhy.  \n'
        self.git('reset', '-q', '--hard', reader)
        self.git('commit', '-q', '--amend', '--cleanup=verbatim', '-m', text)
        kept = self.head()
        self.git('cherry-pick', parser, fix_reader, fix_parser)
        _, parser, fix_reader, fix_parser = self.git('rev-list', '--reverse', f'{self.base}..HEAD').split()
        self.git('config', 'commit.cleanup', 'strip')
        code, out = self.apply([kept, fix_reader], {'commits': [parser, fix_parser], 'message': 'hid: x\n\n# y\nz\n'})
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        self.assertEqual([self.message_bytes(rev) for rev in (kept, 'HEAD^', 'HEAD')],
                         [text.encode(), text.encode(), b'hid: x\n\nz\n'])

    def test_the_message_file_is_not_newline_translated(self):
        # What Windows text mode does to a write_text given no newline=; verbatim cleanup would keep the \r.
        commits = self.series()
        self.git('config', 'commit.cleanup', 'verbatim')
        real = Path.write_text

        def windows(path, data, encoding=None, errors=None, newline=None):
            return real(path, data, encoding, errors, '\r\n' if newline is None else newline)
        with mock.patch.object(Path, 'write_text', windows):
            self.run_fold({'commits': commits, 'message': 'msc and hid\n\nWhy.\n'})
        self.assertEqual(self.message_bytes('HEAD'), b'msc and hid\n\nWhy.\n')

    def test_a_failed_worktree_remove_still_drops_its_registration(self):
        commits = self.series()
        out = self.run_fold(commits, remove_fails=True)
        self.assertEqual((out['outcome'], out['left']), ('folded', []), out)
        self.assertEqual(len(self.git('worktree', 'list').splitlines()), 1)

    def recover(self, head, **kw):
        return self.run_script('recover', '--head', head, **kw)

    def killed_apply(self, before, *groups):
        """An apply that ends as SIGKILL would end it, just before the git command whose arguments hold before runs; the
        temporary directory it made."""
        code = ('import os, sys; sys.path.insert(0, sys.argv[1]); import fold; real = fold.tried\n'
                'def tried(*argv, **kw):\n'
                '    if sys.argv[2] in argv: os._exit(9)\n'
                '    return real(*argv, **kw)\n'
                'fold.tried = tried; fold.main(["apply", "--groups", sys.argv[3]])')
        folder = tmpdir(self)
        env = {**ENV, 'TMPDIR': str(folder), 'TEMP': str(folder), 'TMP': str(folder)}
        done = subprocess.run([sys.executable, '-c', code, str(SCRIPT.parent), before, self.groups_file(*groups)],
                              cwd=self.repo, env=env, capture_output=True, encoding='utf-8')
        self.assertEqual((done.returncode, done.stdout), (9, ''), done.stderr)
        tmp, = folder.glob('fold-*')
        return tmp

    def test_recover_tells_what_a_killed_apply_did_and_removes_its_worktree(self):
        commits = self.series()
        old = self.head()
        for before, folded in (('commit', False), ('update-ref', False), ('refs/fold/task', True)):
            with self.subTest(f'killed before {before}'):
                self.git('reset', '-q', '--hard', old)
                self.git('update-ref', '-d', 'refs/fold/task')
                tmp = self.killed_apply(before, commits)
                self.assertIn('locked fold-commits', self.git('worktree', 'list', '--porcelain'))
                self.assertEqual(self.head() != old, folded)
                code, out = self.recover(old, hook_moves=True)
                self.assertEqual(out['left'], [], out)
                self.assertFalse(tmp.exists())
                self.assertEqual(len(self.git('worktree', 'list').splitlines()), 1)
                if folded:
                    self.assertEqual((code, out['outcome'], out['old'], out['new'], out['backup']),
                                     (0, 'folded', old, self.head(), 'refs/fold/task'), out)
                else:
                    self.refused((code, out), 'the apply was cut short', f'refs/heads/task holds {old}, the old tip')
                self.assertEqual(self.recover(old)[1], out, 'told again')

    def test_recover_repeats_what_apply_printed(self):
        commits = self.series()
        old = self.head()
        self.refused(self.recover(old), f'no apply of groups planned on {old} got as far', 'the old tip')
        self.hook('echo no >&2; exit 1')
        error = self.apply(commits)[1]['error']
        self.refused(self.recover(old), error, f'refs/heads/task holds {old}, the old tip')
        self.hook('exit 0')
        out = self.apply(commits)
        self.assertEqual(self.recover(old), out)
        self.refused(self.recover(self.base), f'no apply of groups planned on {self.base}')
        later = self.commit('later', later='x\n')
        self.refused(self.recover(old), f"cut short into {out[1]['new']}", f'holds {later}, not the old tip {old}')

    def test_an_apply_overtaken_before_its_lock_keeps_the_record_of_the_one_that_folded(self):
        commits = self.series()
        old = self.head()
        path, real, first = self.groups_file(commits), fold.alone, []

        def overtaken(record, branch):
            first.append(self.apply(commits))
            return real(record, branch)
        with mock.patch.object(fold, 'alone', overtaken):
            result = self.run_main('apply', '--groups', path)
        (code, out), = first
        self.assertEqual((code, out['outcome']), (0, 'folded'), out)
        self.refused(result, f"refs/heads/task holds {out['new']}, not the old tip {old}")
        self.assertEqual(self.head(), out['new'])
        self.assertEqual(self.recover(old), (0, out))

    def test_recover_leaves_a_worktree_the_fold_did_not_make(self):
        commits = self.series()
        old = self.head()
        tmp = self.killed_apply('commit', commits)
        self.git('worktree', 'remove', '-f', '-f', str(tmp / 'fold'))
        for lock in ((), ('--lock', '--reason', 'mine')):
            with self.subTest(lock):
                self.git('worktree', 'add', '-q', '--detach', *lock, str(tmp / 'fold'))
                self.assertEqual(self.recover(old)[1]['left'], [])
                self.assertTrue((tmp / 'fold' / 'msc').exists())
                self.assertEqual(len(self.git('worktree', 'list').splitlines()), 2)
                self.git('worktree', 'remove', '-f', '-f', str(tmp / 'fold'))

    def test_the_next_apply_removes_what_a_killed_one_left(self):
        commits = self.series()
        tmp = self.killed_apply('commit', commits)
        code, out = self.apply(commits)
        self.assertEqual((code, out['outcome'], tmp.exists()), (0, 'folded', False), out)
        self.assertEqual(len(self.git('worktree', 'list').splitlines()), 1)

    def test_a_running_apply_is_left_alone(self):
        commits = self.series()
        old = self.head()
        with mock.patch.dict(os.environ, ENV, clear=True), contextlib.chdir(self.repo):
            record = fold.recorded('task')[1]
            with fold.alone(record, 'task'):
                self.refused(self.recover(old), 'an apply on task, or a git command a killed one left, is still running')
                self.refused(self.apply(commits), 'an apply on task, or a git command a killed one left, is still running')
        self.assertEqual(self.apply(commits)[0], 0)

    def test_only_an_error_of_taking_the_lock_is_the_locks(self):
        record = tmpdir(self) / 'deep' / 'run.json'
        for error in (OSError(5, 'the block failed'), fold.Busy('the block waited')):
            with self.subTest(error=error), self.assertRaises(type(error)) as raised, fold.alone(record, 'task'):
                raise error
            self.assertIs(raised.exception, error)
        record.with_suffix('.lock').unlink()
        record.with_suffix('.lock').mkdir()
        with self.assertRaisesRegex(fold.Refused, 'cannot lock .*run.lock'), fold.alone(record, 'task'):
            self.fail('entered')

    def test_a_record_that_does_not_read_refuses(self):
        commits = self.series()
        old = self.head()
        self.apply({'commits': commits, 'message': 'all'})
        record, = (self.repo / '.git' / 'fold-commits').glob('*.json')
        record.write_text('{')
        self.git('reset', '-q', '--hard', old)
        for result in (self.recover(old), self.apply(commits)):
            self.refused(result, 'cannot read what the last apply recorded', record.name)

    def test_the_commit_a_killed_apply_left_running_keeps_its_lock(self):
        commits = self.series()
        old = self.head()
        folder, started, go = tmpdir(self), tmpdir(self) / 'started', tmpdir(self) / 'go'
        self.addCleanup(go.touch)
        self.hook(f'''test -f hid || exit 1; touch "{started.as_posix()}"
until test -e "{go.as_posix()}"; do sleep 0.05; done
test -f hid || touch "{started.as_posix()}.torn"''')
        groups = self.groups_file(commits)
        proc = subprocess.Popen([sys.executable, str(SCRIPT), 'apply', '--groups', groups], cwd=self.repo,
                                env={**ENV, 'TMPDIR': str(folder)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            wait_for(self, started.exists, seconds=60)
        finally:
            proc.kill()
            proc.wait()
        for result in (self.recover(old), self.apply(commits)):
            self.refused(result, 'an apply on task, or a git command a killed one left, is still running')
        self.assertEqual(len(list(folder.glob('fold-*'))), 1)
        go.touch()

        def recovered():
            result = self.recover(old, hook_moves=True)
            return 'still running' not in result[1]['error'] and result
        self.refused(wait_for(self, recovered, seconds=60), 'the apply was cut short', f'refs/heads/task holds {old}, the old tip')
        self.assertEqual((list(folder.glob('fold-*')), Path(f'{started}.torn').exists()), ([], False))
        self.assertEqual(self.apply(commits)[0], 0)
        self.assertEqual({p.suffix for p in (self.repo / '.git' / 'fold-commits').iterdir()}, {'.json', '.lock'})

    def test_a_process_a_hook_left_behind_holds_no_finished_applys_lock(self):
        commits = self.series()
        go, done = tmpdir(self) / 'go', tmpdir(self) / 'done'
        self.addCleanup(wait_for, self, done.exists, seconds=60)
        self.addCleanup(go.touch)
        # cd /: Windows removes no folder a process runs in
        self.hook(f'''(cd /; until test -e "{go.as_posix()}"; do sleep 0.05; done; touch "{done.as_posix()}") \\
> /dev/null 2>&1 < /dev/null &''')
        self.assertEqual(self.apply(commits)[0], 0)
        self.assertEqual(self.recover(commits[-1])[1]['outcome'], 'folded')
        self.assertFalse(done.exists())

    @unittest.skipIf(os.name == 'nt', 'Windows delivers no such signal to another process')
    def test_a_signal_while_a_hook_runs_refuses_and_cleans_up(self):
        commits = self.series()
        old = self.head()
        folder, pid = tmpdir(self), tmpdir(self) / 'pid'
        # sleep ignores SIGTERM and holds no pipe of git's: only the kill of the group ends it
        told = f'echo $$ > "{pid}.new"; mv "{pid}.new" "{pid}"; exec sleep 60'
        self.hook(f'''(trap "" TERM HUP INT; exec sh -c '{told}') > /dev/null 2>&1 < /dev/null''')
        groups = self.groups_file(commits)

        def undo():     # a worker may start us with one ignored
            for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(s, signal.SIG_DFL)
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(number.name):
                pid.unlink(missing_ok=True)
                before = self.state()
                proc = subprocess.Popen([sys.executable, str(SCRIPT), 'apply', '--groups', groups], cwd=self.repo,
                                        env={**ENV, 'TMPDIR': str(folder)}, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, encoding='utf-8', preexec_fn=undo)
                try:
                    wait_for(self, pid.exists, seconds=60)
                    hook = int(pid.read_text())
                    proc.send_signal(number)
                    stdout, stderr = proc.communicate(timeout=60)
                finally:
                    proc.kill()
                    proc.communicate()
                self.refused((proc.returncode, json.loads(stdout)), f'stopped by {number.name} before the branch')
                self.assertEqual((self.state(), list(folder.iterdir()), stderr), (before, [], ''))
                wait_for(self, lambda: not pid_alive(hook), seconds=60)
                self.refused(self.recover(old), f'stopped by {number.name}', 'the old tip')

    def test_a_signal_once_the_branch_moves_or_the_cleanup_runs_is_held(self):
        commits = self.series()
        old = self.head()
        real = fold.tried

        def run(at):
            def tried(*argv, **kw):
                if at in argv:
                    for number in fold.SIGNALS:
                        signal.raise_signal(number)
                    done = real(*argv, **kw)
                    signal.raise_signal(signal.SIGTERM)
                    return done
                return real(*argv, **kw)
            before = [signal.getsignal(s) for s in fold.SIGNALS]
            path = self.groups_file(commits)
            with mock.patch.object(fold, 'tried', tried):
                out = self.run_main('apply', '--groups', path)
            self.assertEqual([signal.getsignal(s) for s in fold.SIGNALS], before, 'handlers put back')
            self.assertEqual(len(self.git('worktree', 'list').splitlines()), 1)
            return out
        for at in ('update-ref', 'remove'):
            with self.subTest(at):
                self.git('reset', '-q', '--hard', old)
                code, out = run(at)
                self.assertEqual((code, out['outcome'], out.get('new')), (0, 'folded', self.head()), out)
        with self.subTest('the cleanup of a refusal'):
            self.git('reset', '-q', '--hard', old)
            self.hook('exit 1')
            self.refused(run('remove'), 'group 1 was not committed')
        with self.subTest('before the branch moves'):
            self.hook('exit 0')
            self.refused(run('add'), 'before the branch was moved')
            self.assertEqual(self.head(), old)

    def test_the_cleanup_gives_up_at_its_budget(self):
        commits = self.series()
        release = threading.Event()
        self.addCleanup(release.set)
        tmp, real = tmpdir(self) / 'fold-x', shutil.rmtree
        tmp.mkdir()

        def slow(path, *a, **kw):
            if path == str(tmp):
                release.wait(60)
            return real(path, *a, **kw)
        with mock.patch.object(fold, 'CLEANUP', 1), mock.patch.object(shutil, 'rmtree', slow), \
                mock.patch.object(fold.tempfile, 'mkdtemp', return_value=str(tmp)), \
                contextlib.redirect_stderr(io.StringIO()):
            out = self.run_fold(commits, remove_fails=True)
        self.assertEqual((out['outcome'], out['left'][0]), ('folded', str(tmp)))

    def test_a_record_that_cannot_be_written_moves_nothing(self):
        commits = self.series()
        old = self.head()
        path = self.groups_file(commits)
        for fails_at in (1, 2):
            calls = []

            def replace(src, dst):
                calls.append(dst)
                if len(calls) >= fails_at:
                    raise OSError(28, 'No space left on device')
                os.replace(src, dst)
            with self.subTest(fails_at), mock.patch.object(fold.windows, 'replace', replace), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.refused(self.run_main('apply', '--groups', path), 'cannot write')
                self.assertEqual((self.head(), self.state()['worktrees']), (old, 1))

    def run_main(self, *argv):
        """fold.main's exit code and JSON line, run in this process for a test that patches it."""
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, ENV, clear=True), contextlib.chdir(self.repo), \
                contextlib.redirect_stdout(stdout):
            code = fold.main(argv)
        return code, json.loads(stdout.getvalue().splitlines()[-1])

    def test_a_refusal_names_what_its_cleanup_could_not_remove(self):
        path = self.groups_file(self.series())
        self.hook('exit 1')
        tmp = tmpdir(self)
        stderr = io.StringIO()
        with mock.patch.object(fold.tempfile, 'mkdtemp', return_value=str(tmp)), \
                mock.patch.object(shutil, 'rmtree'), contextlib.redirect_stderr(stderr):
            result = self.run_main('apply', '--groups', path)
        self.refused(result, 'group 1 was not committed')
        self.assertEqual(result[1].get('left'), [str(tmp)])
        self.assertIn(f'could not remove {tmp}', stderr.getvalue())
        self.assertEqual(self.run_main('apply', '--groups', path)[1].get('left'), [], 'nothing left')

    def test_a_temporary_directory_that_cannot_be_made_refuses(self):
        commits = self.series()
        old = self.head()
        path = self.groups_file(commits)
        with mock.patch.object(fold.tempfile, 'mkdtemp', side_effect=OSError(28, 'No space left on device')):
            self.refused(self.run_main('apply', '--groups', path), 'cannot make a temporary directory')
        self.assertEqual(self.head(), old)


if __name__ == '__main__':
    unittest.main()
