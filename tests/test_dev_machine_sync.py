"""Tests for dev-machine-sync's dev_sync.py: two home directories on this host, `ssh` a stub that runs the command
with the target's home, and real git, rsync and SQLite between them."""
import contextlib
import hashlib
import http.server
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors, make_stub, tmpdir  # noqa: E402

if os.name == 'nt':
    raise unittest.SkipTest('syncs two Debian machines')

SKILL = Path(__file__).resolve().parents[1] / 'skills' / 'dev-machine-sync'
SCRIPT = SKILL / 'scripts' / 'dev_sync.py'

SSH = '''
import os, sys
if os.environ.get('STUB_DOWN'):
    print('ssh: no route', file=sys.stderr); sys.exit(255)
args = sys.argv[1:]
while args[0] == '-o':
    del args[:2]
assert args[0] == 'laptop', args
os.environ['HOME'] = os.environ['STUB_HOME']
os.chdir(os.environ['HOME'])
os.execvp('sh', ['sh', '-c', ' '.join(args[1:])])
'''
SUDO = '''
import os, sys
args = sys.argv[1:]
assert args[0] == '-n', args
os.execvp(args[1], args[1:])
'''
RECORD = '''
import os, sys
with open(os.environ['STUB_LOG'], 'a') as f:
    print(os.path.basename(sys.argv[0]), *sys.argv[1:], file=f)
'''
APT = RECORD + '''
if '-s' in sys.argv:
    print(open(os.environ['STUB_LOG'] + '.sim').read())
'''


def setUpModule():
    guard_survivors(__name__)


def sh(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(shutil.which('rsync') and shutil.which('flock'), 'needs rsync and flock')
class Rig(unittest.TestCase):
    def setUp(self):
        self.t = Path(tmpdir(self))
        self.here, self.there, bin_dir = self.t / 'here', self.t / 'there', self.t / 'bin'
        for d in (self.here, self.there, bin_dir):
            d.mkdir()
        cfg = self.t / 'gitconfig'
        cfg.write_text('[init]\n defaultBranch = main\n[protocol "file"]\n'
                       ' allow = always\n[uploadpack]\n allowAnySHA1InWant = true\n')
        make_stub(bin_dir, 'ssh', SSH)
        make_stub(bin_dir, 'sudo', SUDO)
        make_stub(bin_dir, 'systemctl', RECORD)
        make_stub(bin_dir, 'arduino-cli', RECORD)
        make_stub(bin_dir, 'apt-get', APT)
        make_stub(bin_dir, 'apt-mark', "print('heldpkg')")
        make_stub(bin_dir, 'dpkg-query', "print('git git installed')")
        make_stub(bin_dir, 'dpkg', "import sys; [print('pkg:', a) for a in sys.argv if a.endswith('owned.rules')]")
        self.log = self.t / 'log'
        self.log.write_text('')
        self.bin = bin_dir
        # a login shell on the target reads this; the host's /etc/profile resets PATH before it
        for home in (self.here, self.there):
            (home / '.bash_profile').write_text(f'PATH="{bin_dir}:$PATH"\n')
        env = git_env(GIT_CONFIG_GLOBAL=str(cfg), HOME=str(self.here),
                      PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}', STUB_HOME=str(self.there),
                      STUB_LOG=str(self.log))
        env.pop('XDG_CONFIG_HOME', None)
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        spec = importlib.util.spec_from_file_location('dev_sync', SCRIPT)
        self.ds = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.ds)
        # one host plays both machines: this side claims the target's home and another machine id
        real = self.ds.facts()
        self.ds.facts = lambda: {**real, 'machine': 'main', 'home': str(self.there)}
        self.ds.SPARE = 0
        self.ds.users_of_library = lambda: []
        connect = self.ds.Target.__init__

        def quiet(target, host):  # a Calibre the host itself runs is not the target's
            connect(target, host)
            target.source = target.source.replace(b'\nserve()\n', b'\nusers_of_library = lambda: []\nserve()\n')
        self.ds.Target.__init__ = quiet

    def manifest(self, text):
        path = self.here / '.config/agentrc/dev-machine-sync/laptop.toml'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def call(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = self.ds.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, stdout.getvalue(), stderr.getvalue()

    def diff(self, expect=1, only=()):
        code, text, err = self.call('diff', 'laptop', *[a for o in only for a in ('--only', o)])
        self.assertEqual(code, expect, text + err)
        return text

    def token(self, text):
        return re.search(r'^token (\w+)$', text, re.M)[1]

    def apply(self, expect=0, only=(), token=None):
        token = token or self.token(self.diff(only=only))
        code, text, err = self.call('apply', 'laptop', '--proceed', token, *[a for o in only for a in ('--only', o)])
        self.assertEqual(code, expect, text + err)
        return text + err

    def before(self, request, change):
        """change() runs on the target just before it is sent this request, after apply compared the machines."""
        ask = self.ds.Target.ask

        def late(target, do, **kw):
            if do == request:
                change()
            return ask(target, do, **kw)
        return mock.patch.object(self.ds.Target, 'ask', late)

    def origin(self, name='origin', **files):
        """A published repository with one commit, cloned at ~/code/<name> here."""
        bare, clone = self.t / f'{name}.git', self.here / 'code' / name
        sh(self.t, 'init', '-q', '--bare', str(bare))
        sh(self.t, 'clone', '-q', str(bare), str(clone))
        self.commit(clone, push=True, **(files or {'a': '1'}))
        return clone

    def commit(self, repo, push=False, **files):
        for name, text in files.items():
            (repo / name).write_text(text)
            sh(repo, 'add', '-f', name)
        sh(repo, 'commit', '-qm', 'c')
        if push:
            sh(repo, 'push', '-q', 'origin', 'HEAD')
        return sh(repo, 'rev-parse', 'HEAD')


class ListTests(Rig):
    def bad(self, text, why):
        self.manifest(text)
        code, _, err = self.call('diff', 'laptop')
        self.assertEqual(code, 2, err)
        self.assertIn(why, err)
        self.assertNotIn('hunter2', err)

    def test_a_bad_list_is_refused_with_the_reason(self):
        item = '[[item]]\nid = "x"\n'
        tool = item + f'kind = "tool"\npath = "a"\nsha256 = "{"0" * 64}"\n'
        for text, why in (
                ('', 'no [[item]]'),
                ('item = ["x"]', 'item is a list of tables'),
                ('item = 3', 'item is a list of tables'),
                ('[item]\nid = "x"\nkind = "review"\npath = "a"', 'item is a list of tables'),
                ('[[item]]\nkind = "apt"\n', 'unique id'),
                (item + 'kind = []', 'kind is one of'),
                (item + 'kind = "nope"', 'kind is one of'),
                (item + 'kind = "repo"', 'missing or unknown path'),
                (item + 'kind = "review"\npath = "a"\nurl = "b"', 'missing or unknown url'),
                (item + 'kind = "repo"\npath = "/abs"', 'only a file item'),
                (item + 'kind = "review"\npath = "a/../b"', 'a plain path'),
                (item + 'kind = "review"\npath = "~/b"', 'a plain path'),
                (item + 'kind = "tool"\npath = "a"\nurl = "b"', 'url and sha256'),
                (tool + 'url = "https://user:hunter2@example.com/t.tgz"', 'url holds a credential'),
                (tool + 'url = "user:hunter2@example.com/t.tgz"', 'url holds a credential'),
                (item + 'kind = "review"\npath = "//b"', 'a plain path'),
                (item + 'kind = "check"\nprograms = ["a b"]', 'bare name'),
                (item + 'kind = "apt"\npackages = ["-y"]', 'not a package name'),
                (item + 'kind = "apt"\npackages = "git"', 'list of strings'),
                (item + 'kind = "apt"\npackages = 3', 'list of strings'),
                (item + 'kind = "review"\npath = "a"\nneeds = true', 'list of strings'),
                (item + 'kind = "review"\npath = "a"\nneeds = ["y"]', 'not applied before it'),
                ('ssh = "-oProxyCommand=x"\n' + item + 'kind = "review"\npath = "a"', 'bad ssh')):
            with self.subTest(why=why, text=text):
                self.bad(text, why)

    def test_credentials_and_overlaps_are_refused(self):
        (self.here / '.ssh').mkdir()
        (self.here / 'keys').symlink_to('.ssh')
        for text, why in (
                ('[[item]]\nid = "x"\nkind = "file"\npath = ".ssh/config"', 'holds credentials'),
                ('[[item]]\nid = "x"\nkind = "tool"\npath = ".claude-other"', 'holds credentials'),
                (f'[[item]]\nid = "x"\nkind = "file"\npath = "{self.here}/.ssh/config"', 'holds credentials'),
                ('[[item]]\nid = "x"\nkind = "file"\npath = "keys/config"', 'holds credentials'),
                ('[[item]]\nid = "x"\nkind = "file"\npath = "x"\n'
                 f'[[item]]\nid = "y"\nkind = "file"\npath = "{self.here}/x"', 'overlaps'),
                ('[[item]]\nid = "x"\nkind = "tool"\npath = "app/t"\n'
                 '[[item]]\nid = "y"\nkind = "file"\npath = "app/t/f"', 'overlaps')):
            with self.subTest(why=why, text=text):
                self.manifest(text)
                code, _, err = self.call('diff', 'laptop')
                self.assertEqual(code, 3, err)
                self.assertIn(why, err)

    def test_the_example_in_the_skill_page_is_a_valid_list(self):
        self.manifest(re.search(r'```toml\n(.*?)```', (SKILL / 'SKILL.md').read_text(), re.S)[1])
        _, items = self.ds.load('laptop')
        self.assertEqual({i['kind'] for i in items}, set(self.ds.KINDS), 'an example of every kind')

    def test_an_unreachable_or_wrong_machine_is_refused(self):
        self.manifest('[[item]]\nid = "x"\nkind = "review"\npath = "a"')
        with mock.patch.dict(os.environ, STUB_DOWN='1'):
            self.assertEqual(self.call('diff', 'laptop')[0], 3)
        facts = self.ds.facts()
        self.assertIsNone(self.ds.mismatch(facts, {**facts, 'machine': 'other'}))
        self.assertIn('this machine', self.ds.mismatch(facts, facts))
        for key in ('user', 'home', 'release', 'arch'):
            self.assertIn(key, self.ds.mismatch(facts, {**facts, 'machine': 'other', key: 'x'}))


class RepoTests(Rig):
    def test_a_missing_checkout_is_cloned_at_the_same_commit_and_then_is_the_same(self):
        repo = self.origin()
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.assertIn('clone', self.diff())
        self.apply()
        self.assertEqual(sh(self.there / 'code/origin', 'rev-parse', 'HEAD'), sh(repo, 'rev-parse', 'HEAD'))
        self.diff(expect=0)

    def test_diff_changes_nothing_on_the_target(self):
        self.origin()
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.diff()
        self.assertEqual(sorted(p.name for p in self.there.iterdir()), ['.bash_profile'])

    def pair(self, **files):
        """The repo here and its copy there, one commit behind."""
        repo = self.origin(**files)
        there = self.there / 'code/origin'
        sh(self.t, 'clone', '-q', str(self.t / 'origin.git'), str(there))
        return repo, there

    def test_a_pin_moves_a_detached_head_and_leaves_branches_stashes_and_untracked_files(self):
        repo, there = self.pair(a='1')
        old = sh(there, 'rev-parse', 'HEAD')
        (there / 'a').write_text('wip')
        sh(there, 'stash')
        (there / 'mine').write_text('keep')
        new = self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.apply()
        self.assertEqual([sh(there, 'rev-parse', r) for r in ('HEAD', 'main')], [new, old])
        self.assertEqual(((there / 'mine').read_text(), len(sh(there, 'stash', 'list').splitlines())), ('keep', 1))

    def test_what_an_update_could_lose_blocks_it(self):
        repo, there = self.pair(a='1')
        self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        (there / 'a').write_text('edited')
        self.assertRegex(self.diff(), r'blocked .*changed tracked files there: a')
        sh(there, 'checkout', '-q', '--', 'a')
        sh(there, 'checkout', '-q', '--detach')
        self.commit(there, b='mine')
        self.assertRegex(self.diff(), 'blocked .*commits no branch holds')

    def test_an_untracked_or_ignored_file_in_the_way_is_kept_and_fails_the_item(self):
        repo, there = self.pair(a='1', **{'.gitignore': 'out\n'})
        self.commit(repo, push=True, out='theirs')
        (there / 'out').write_text('mine')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.assertIn(f'failed   r: git -C {there} checkout: error: ', self.apply(expect=1))
        self.assertEqual((there / 'out').read_text(), 'mine')

    def test_unpushed_commits_need_follow_which_fast_forwards_to_the_published_tip(self):
        repo, there = self.pair(a='1')
        tip = self.commit(repo, push=True, a='2')
        self.commit(repo, a='wip')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.assertIn('1 unpushed commits here; name a published branch', self.diff())
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\nfollow = "origin/main"')
        self.assertIn('stays here: 1 unpushed commits', self.diff())
        self.apply()
        self.assertEqual([sh(there, 'rev-parse', 'main'), sh(there, 'branch', '--show-current')], [tip, 'main'])

    def test_follow_never_moves_another_branch_or_over_unpushed_commits(self):
        repo, there = self.pair(a='1')
        self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\nfollow = "origin/main"')
        self.commit(there, b='mine')
        self.assertIn('1 unpushed commits there', self.diff())
        sh(there, 'checkout', '-qb', 'topic')
        self.assertIn('it is on topic there', self.diff())

    def test_a_published_branch_that_was_rewound_fails_and_records_no_install(self):
        repo, there = self.pair(a='1')
        tip = self.commit(repo, push=True, a='2')
        sh(there, 'pull', '-q')
        sh(repo, 'reset', '-q', '--hard', 'HEAD~1')
        sh(repo, 'push', '-qf', 'origin', 'HEAD')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\nfollow = "origin/main"\n'
                      'install = ["true"]')
        self.assertRegex(self.apply(expect=1), f'failed   r: .*{tip[:10]}')
        self.assertEqual(sh(there, 'rev-parse', 'main'), tip)
        self.assertFalse((self.there / self.ds.STATE / 'installed.json').exists())

    def test_a_branch_switched_there_after_the_comparison_is_not_moved(self):
        repo, there = self.pair(a='1')
        old = sh(there, 'rev-parse', 'HEAD')
        self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\nfollow = "origin/main"')
        with self.before('repo', lambda: sh(there, 'checkout', '-qb', 'topic')):
            self.assertIn('failed   r: it is on topic there', self.apply(expect=1))
        self.assertEqual(sh(there, 'rev-parse', 'topic'), old)

    def test_a_branch_switched_there_at_the_same_commit_gets_no_remote_and_no_install(self):
        _, there = self.pair(a='1')
        sh(there, 'config', '--remove-section', 'remote.origin')  # unlike `remote remove`, main keeps its upstream
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\nfollow = "origin/main"\n'
                      'install = ["touch", "ran"]')
        with self.before('repo', lambda: sh(there, 'checkout', '-qb', 'topic')):
            self.assertIn('failed   r: it is on topic there', self.apply(expect=1))
        self.assertEqual((sh(there, 'remote'), (there / 'ran').exists()), ('', False))
        self.assertFalse((self.there / self.ds.STATE / 'installed.json').exists())

    def test_a_branch_switched_there_during_the_fetch_is_not_moved(self):
        repo, there = self.pair(a='1')
        old = sh(there, 'rev-parse', 'HEAD')
        self.commit(repo, push=True, a='2')
        sh(there, 'config', 'remote.origin.uploadpack', f"git -C '{there}' checkout -qb topic; git-upload-pack")
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\nfollow = "origin/main"')
        self.assertIn('failed   r: it is on topic there', self.apply(expect=1))
        self.assertEqual(sh(there, 'rev-parse', 'topic'), old)

    def test_a_file_edited_there_after_the_comparison_stops_the_update_and_the_install(self):
        repo, there = self.pair(a='1')
        text = '[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\ninstall = ["touch", "ran"]\n'
        old = sh(there, 'rev-parse', 'HEAD')
        for behind in (False, True):
            if behind:
                self.commit(repo, push=True, b='2')  # git itself would carry the edit of a over
            for follow in ('', 'follow = "origin/main"\n'):
                with self.subTest(behind=behind, follow=follow):
                    self.manifest(text + follow)
                    with self.before('repo', lambda: (there / 'a').write_text('edited')):
                        self.assertIn('failed   r: 1 changed tracked files there: a', self.apply(expect=1))
                    self.assertEqual((sh(there, 'rev-parse', 'HEAD'), (there / 'a').read_text()), (old, 'edited'))
                    self.assertFalse((there / 'ran').exists())
                    self.assertFalse((self.there / self.ds.STATE / 'installed.json').exists())
                sh(there, 'checkout', '-q', '--', 'a')

    def test_a_commit_made_there_on_a_detached_head_after_the_comparison_stops_the_update(self):
        repo, there = self.pair(a='1')
        sh(there, 'checkout', '-q', '--detach')
        self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        mine = []
        with self.before('repo', lambda: mine.append(self.commit(there, b='mine'))):
            self.assertIn('failed   r: commits no branch holds there, in .', self.apply(expect=1))
        self.assertEqual([sh(there, 'rev-parse', 'HEAD')], mine)

    def test_work_in_a_submodule_there_after_the_comparison_stops_the_update(self):
        self.origin('lib', x='1')
        repo = self.origin()
        sh(repo, 'submodule', 'add', '-q', str(self.t / 'lib.git'), 'lib')
        self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.apply()
        there = self.there / 'code/origin'
        old = sh(there, 'rev-parse', 'HEAD')
        self.commit(repo, push=True, a='3')
        with self.before('repo', lambda: (there / 'lib/x').write_text('edited')):
            self.assertIn('failed   r: 1 changed tracked files there: lib/x', self.apply(expect=1))
        sh(there / 'lib', 'checkout', '-q', '--', 'x')
        with self.before('repo', lambda: self.commit(there / 'lib', x='mine')):
            self.assertIn('failed   r: commits no branch holds there, in lib/', self.apply(expect=1))
        self.assertEqual((sh(there, 'rev-parse', 'HEAD'), (there / 'lib/x').read_text()), (old, 'mine'))

    def test_work_made_there_during_a_fetch_stops_the_update_and_the_install(self):
        lib = self.origin('lib', x='1')
        repo = self.origin()
        sh(repo, 'submodule', 'add', '-q', str(self.t / 'lib.git'), 'lib')
        self.commit(repo, push=True, a='2')
        text = '[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\n'
        self.manifest(text)
        self.apply()
        self.manifest(text + 'install = ["touch", "ran"]')
        there = self.there / 'code/origin'
        commit = 'git commit -q --allow-empty -m mine'
        for n, (fetched, worked, work, why) in enumerate((
                (there, there, 'echo edited > a', 'changed tracked files there: a'),
                (there, there, commit, 'commits no branch holds there, in .'),
                (there / 'lib', there / 'lib', commit, 'commits no branch holds there, in lib/'),
                (there / 'lib', there, 'echo edited > a', 'changed tracked files there: a'),
                (there / 'lib', there, 'git checkout -q HEAD~1', 'it left'))):
            with self.subTest(fetched=fetched.name, worked=worked.name, work=work):
                self.commit(lib, push=True, x=f'new {n}')
                sh(repo / 'lib', 'pull', '-q', 'origin', 'main')
                sh(repo, 'add', 'lib')
                self.commit(repo, push=True, a=f'new {n}')
                old = sh(worked, 'rev-parse', 'HEAD')
                sh(fetched, 'config', 'remote.origin.uploadpack',
                   f"(unset GIT_DIR; cd '{worked}' && {work}); git-upload-pack")
                self.assertRegex(self.apply(expect=1), f'failed   r: .*{why}')
                self.assertFalse((there / 'ran').exists())
                sh(fetched, 'config', '--unset', 'remote.origin.uploadpack')
                sh(worked, 'checkout', '-qf', old)

    def test_a_pin_whose_branch_was_rewritten_upstream_is_no_work_of_the_target(self):
        repo = self.origin()
        w = self.here / 'code/w'
        sh(repo, 'worktree', 'add', '-q', '--detach', str(w))
        self.commit(w, b='1')
        sh(w, 'push', '-q', 'origin', 'HEAD:refs/heads/side')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\n[[item]]\nid = "w"\nkind = "repo"\n'
                      'path = "code/w"\nworktree_of = "code/origin"')
        self.apply()
        for checkout, branch in ((repo, 'main'), (w, 'side')):  # the fetch for r takes side from under w too
            sh(checkout, 'commit', '-q', '--amend', '-m', 'again')
            sh(checkout, 'push', '-qf', 'origin', f'HEAD:refs/heads/{branch}')
        self.assertRegex(self.apply(), r'done     r\ndone     w')
        self.diff(expect=0)

    def test_a_pin_whose_branch_was_deleted_upstream_is_no_work_of_the_target(self):
        repo = self.origin()
        sh(repo, 'checkout', '-qb', 'topic')
        self.commit(repo, push=True, b='1')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.apply()
        sh(self.there / 'code/origin', 'config', 'fetch.prune', 'true')
        sh(repo, 'push', '-q', 'origin', ':topic')
        sh(repo, 'checkout', '-q', 'main')
        self.commit(repo, push=True, c='1')
        self.assertIn('done     r', self.apply())

    def test_an_update_killed_in_its_fetch_can_be_applied_again(self):
        repo = self.origin()
        there = self.there / 'code/origin'
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.apply()
        sh(repo, 'commit', '-q', '--amend', '-m', 'again')
        sh(repo, 'push', '-qf', 'origin', 'HEAD')
        hook = there / '.git/hooks/reference-transaction'
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\n[ "$1" = committed ] && grep -q refs/remotes/ || exit 0\n'
                        'read -r _ _ _ python _ < "/proc/$PPID/stat"\nkill -9 "$python"\n')
        hook.chmod(0o755)
        self.assertIn('no answer from laptop', self.apply(expect=3))
        subprocess.run(['flock', self.there / self.ds.STATE / 'lock', 'true'], check=True)  # git outlives the kill
        hook.unlink()
        self.assertIn('done     r', self.apply())
        self.assertEqual(sh(there, 'rev-parse', 'HEAD'), sh(repo, 'rev-parse', 'HEAD'))

    def test_only_commits_no_other_ref_holds_stay_kept(self):
        repo = self.origin()
        there = self.there / 'code/origin'
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.apply()
        self.commit(repo, push=True, a='2')
        self.apply()
        self.assertEqual(sh(there, 'for-each-ref', self.ds.KEPT), '')
        old = sh(repo, 'rev-parse', 'HEAD')
        sh(repo, 'commit', '-q', '--amend', '-m', 'again')
        sh(repo, 'push', '-qf', 'origin', 'HEAD')
        self.apply()
        self.assertEqual(sh(there, 'for-each-ref', '--format=%(objectname)', self.ds.KEPT), old)

    def test_an_update_that_failed_after_its_fetch_can_be_applied_again(self):
        repo = self.origin()
        there = self.there / 'code/origin'
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.apply()
        (there / 'out').write_text('mine')
        (repo / 'out').write_text('theirs')
        sh(repo, 'add', 'out')
        sh(repo, 'commit', '-q', '--amend', '-m', 'again')
        sh(repo, 'push', '-qf', 'origin', 'HEAD')
        self.assertIn('failed   r', self.apply(expect=1))
        (there / 'out').unlink()
        self.assertIn('done     r', self.apply())

    def test_a_submodule_commit_on_no_branch_is_no_work_of_the_target(self):
        lib = self.origin('lib', x='1')
        repo = self.origin()
        sh(repo, 'submodule', 'add', '-q', str(self.t / 'lib.git'), 'lib')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\ninstall = ["test", "-e", "ok"]')
        for text in '23':  # the first is cloned there, the second fetched
            with self.subTest(text):
                (self.there / 'code/origin/ok').unlink(missing_ok=True)
                sh(lib, 'checkout', '-q', '--detach')
                pin = self.commit(lib, x=text)
                sh(lib, 'push', '-q', 'origin', f'{pin}:refs/keep/{text}')
                sh(repo / 'lib', 'fetch', '-q', 'origin', pin)
                sh(repo / 'lib', 'checkout', '-q', pin)
                sh(repo, 'add', 'lib')
                self.commit(repo, push=True, a=text)
                self.assertIn('failed   r', self.apply(expect=1))
                (self.there / 'code/origin/ok').write_text('')
                self.assertIn('done     r', self.apply())

    def with_submodule(self, path='lib'):
        """(lib here, repo here, its copy there made by plain git) with it at a commit no branch of lib holds."""
        lib = self.origin('lib', x='1')
        repo = self.origin()
        sh(repo, 'submodule', 'add', '-q', str(self.t / 'lib.git'), path)
        self.commit(repo, push=True, a='2')
        sh(lib, 'commit', '-q', '--amend', '-m', 'again')
        sh(lib, 'push', '-qf', 'origin', 'HEAD')
        there = self.there / 'code/origin'
        sh(self.t, 'clone', '-q', '--recurse-submodules', str(self.t / 'origin.git'), str(there))
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        return lib, repo, there

    def repin(self, repo):
        sh(repo / 'lib', 'fetch', '-q')
        sh(repo / 'lib', 'checkout', '-q', '--detach', 'origin/main')
        sh(repo, 'add', 'lib')

    def test_a_submodule_plain_git_left_on_no_branch_is_not_taken_for_work_there(self):
        lib, repo, there = self.with_submodule()
        self.assertEqual(sh(there / 'lib', 'branch', '-r', '--contains', 'HEAD'), '', 'the case under test')
        self.diff(expect=0)
        self.repin(repo)
        self.commit(repo, push=True, a='3')
        self.apply()
        self.assertEqual(sh(there / 'lib', 'rev-parse', 'HEAD'), sh(lib, 'rev-parse', 'HEAD'))
        self.diff(expect=0)

    def rewrite_with_a_new_pin(self, repo):
        self.repin(repo)
        sh(repo, 'commit', '-q', '--amend', '-m', 'rewritten')
        sh(repo, 'push', '-qf', 'origin', 'HEAD')

    def test_a_recorded_submodule_commit_outlives_a_rewrite_of_the_branch_that_published_it(self):
        lib, repo, there = self.with_submodule()
        self.rewrite_with_a_new_pin(repo)
        self.apply()
        self.assertEqual(sh(there / 'lib', 'rev-parse', 'HEAD'), sh(lib, 'rev-parse', 'HEAD'))
        self.diff(expect=0)

    def test_it_outlives_one_whose_update_an_edit_made_since_diff_stops(self):
        lib, repo, there = self.with_submodule()
        self.rewrite_with_a_new_pin(repo)
        with self.before('repo', lambda: (there / 'a').write_text('mine')):
            self.assertIn('changed tracked files there: a', self.apply(expect=1))
        sh(there, 'checkout', '-q', '--', 'a')
        self.apply()
        self.assertEqual(sh(there / 'lib', 'rev-parse', 'HEAD'), sh(lib, 'rev-parse', 'HEAD'))

    def test_a_nested_submodule_is_spared_when_only_the_outer_repository_was_pulled_there(self):
        _, repo, there = self.with_submodule()
        outer = self.origin('outer')
        sh(outer, 'submodule', 'add', '-q', str(self.t / 'origin.git'), 'mid')
        sh(outer, 'submodule', 'update', '-q', '--init', '--recursive')
        self.commit(outer, push=True, a='2')
        there = self.there / 'code/outer'
        sh(self.t, 'clone', '-q', '--recurse-submodules', str(self.t / 'outer.git'), str(there))
        self.repin(repo)
        self.commit(repo, push=True, a='3')
        sh(outer / 'mid', 'pull', '-q', 'origin', 'main')
        sh(outer / 'mid', 'submodule', 'update', '-q')
        sh(outer, 'add', 'mid')
        self.commit(outer, push=True, a='3')
        sh(there, 'pull', '-q', '--no-recurse-submodules')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/outer"')
        self.assertIn('check out submodules', self.diff())
        self.apply()
        self.assertEqual(sh(there / 'mid/lib', 'rev-parse', 'HEAD'), sh(outer / 'mid/lib', 'rev-parse', 'HEAD'))
        self.diff(expect=0)

    def test_a_submodule_commit_staged_there_since_diff_is_never_kept_as_published(self):
        _, repo, there = self.with_submodule('café')  # git quotes such a path unless asked for -z
        self.commit(repo, push=True, a='3')

        def stage():
            self.commit(there / 'café', x='mine')
            sh(there, 'add', 'café')
        with self.before('repo', stage):
            self.assertIn('changed tracked files there: café', self.apply(expect=1))
        sh(there, 'reset', '-q', '--', 'café')
        self.assertRegex(self.diff(), 'blocked .*commits no branch holds there, in café/')

    def test_a_submodule_commit_only_an_unpushed_commit_there_records_blocks(self):
        _, repo, there = self.with_submodule()
        self.commit(there / 'lib', x='mine')
        sh(there, 'add', 'lib')
        self.commit(there, b='mine')
        self.commit(repo, push=True, a='3')
        self.assertRegex(self.diff(), 'blocked .*commits no branch holds there, in lib/')

    def test_submodules_follow_the_pin_and_local_work_in_one_blocks(self):
        lib = self.origin('lib', x='1')
        repo = self.origin()
        sh(repo, 'submodule', 'add', '-q', str(self.t / 'lib.git'), 'lib')
        self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.apply()
        there = self.there / 'code/origin/lib'
        self.assertEqual((there / 'x').read_text(), '1')
        want = self.commit(lib, push=True, x='2')
        sh(repo / 'lib', 'pull', '-q', 'origin', 'main')
        sh(repo, 'add', 'lib')
        self.commit(repo, push=True, a='3')
        (there / 'x').write_text('edited')
        self.assertIn('changed tracked files there: lib/x', self.diff())
        sh(there, 'checkout', '-q', '--', 'x')
        self.apply()
        self.assertEqual(sh(there, 'rev-parse', 'HEAD'), want)
        self.diff(expect=0)

    def test_a_worktree_is_added_to_its_own_checkout_there(self):
        repo, there = self.pair(a='1')
        sh(repo, 'worktree', 'add', '-q', '--detach', '.worktrees/w')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\n[[item]]\nid = "w"\nkind = "repo"\n'
                      'path = "code/origin/.worktrees/w"\nworktree_of = "code/origin"')
        self.apply()
        self.assertIn(str(there / '.worktrees/w'), sh(there, 'worktree', 'list'))

    def test_install_runs_until_it_succeeded_for_this_commit_and_its_outputs_exist(self):
        self.origin(**{'install.sh': 'echo ran >> "$HOME/ran"; test -e "$HOME/ok" && touch "$HOME/built"\n'})
        text = ('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\ninstall = ["sh", "install.sh"]\n'
                'outputs = ["built"]\n')
        self.manifest(text)
        self.assertIn('failed   r', self.apply(expect=1))
        (self.there / 'ok').write_text('')
        self.assertIn('run sh install.sh', self.diff())
        self.apply()
        self.diff(expect=0)
        (self.there / 'built').unlink()
        self.assertIn('run sh install.sh', self.diff())
        self.apply()
        self.manifest(text.replace('"install.sh"]', '"install.sh", "more"]'))
        self.assertIn('run sh install.sh more', self.diff())
        self.assertEqual((self.there / 'ran').read_text().count('ran'), 3)

    def test_a_checkout_behind_a_symlink_there_is_not_touched(self):
        repo, there = self.pair(a='1')
        old = sh(there, 'rev-parse', 'HEAD')
        there.rename(self.there / 'elsewhere')
        there.symlink_to(self.there / 'elsewhere')
        self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        self.assertRegex(self.diff(), 'blocked .*origin is a symlink on the target')
        self.assertEqual(sh(self.there / 'elsewhere', 'rev-parse', 'HEAD'), old)

    def test_a_remote_of_another_repository_there_shows_in_diff(self):
        repo, there = self.pair(a='1')
        self.commit(repo, push=True, a='2')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        sh(there, 'remote', 'rename', 'origin', 'mine')
        self.assertNotIn('adds the remote', self.diff())
        sh(there, 'remote', 'set-url', 'mine', 'https://user:hunter2@example.com/fork')
        self.assertIn('adds the remote origin', self.diff())
        sh(there, 'remote', 'rename', 'mine', 'origin')
        text = self.diff()
        self.assertRegex(text, 'blocked .*origin is another repository there')
        self.assertNotIn('hunter2', text)

    def test_a_glob_makes_one_item_per_checkout_and_only_selects_among_them(self):
        self.origin('one')
        self.origin('two')
        self.manifest('[[item]]\nid = "all"\nkind = "repo"\npath = "code/*"')
        self.apply(only=['all:code/two'])
        self.assertEqual([p.name for p in (self.there / 'code').iterdir()], ['two'])
        self.assertEqual(self.diff(only=['all']).count('clone'), 1)

    def test_a_remote_url_with_a_credential_is_not_sent(self):
        repo = self.origin()
        sh(repo, 'remote', 'add', 'x', 'https://user:hunter2@example.com/r.git')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"')
        text = self.diff()
        self.assertIn('holds a credential', text)
        self.assertNotIn('hunter2', text)


class FileTests(Rig):
    def write(self, home, path, text):
        p = home / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def test_a_file_is_replaced_with_a_backup_that_keeps_its_mode(self):
        self.write(self.here, '.config/x', 'new')
        old = self.write(self.there, '.config/x', 'old')
        old.chmod(0o600)
        self.manifest('[[item]]\nid = "f"\nkind = "file"\npath = ".config/x"')
        self.apply()
        self.assertEqual((old.read_text(), old.stat().st_mode & 0o777), ('new', 0o600))
        saved = [p for p in (self.there / '.local/state/dev-machine-sync/backup').rglob('x') if p.is_file()]
        self.assertEqual([(p.read_text(), p.stat().st_mode & 0o777) for p in saved], [('old', 0o600)])
        self.diff(expect=0)

    def test_a_change_after_diff_needs_a_new_diff(self):
        self.write(self.here, 'x', 'new')
        there = self.write(self.there, 'x', 'old')
        self.manifest('[[item]]\nid = "f"\nkind = "file"\npath = "x"')
        token = self.token(self.diff())
        there.write_text('other')
        self.assertIn('something changed since that diff', self.apply(expect=3, token=token))
        self.assertEqual(there.read_text(), 'other')
        token = self.token(self.diff())
        (self.here / 'x').chmod(0o600)
        self.assertIn('something changed since that diff', self.apply(expect=3, token=token))

    def test_a_target_changed_after_the_comparison_is_left(self):
        self.write(self.here, 'new', 'new')
        self.write(self.here, 'old', 'new')
        (self.here / 'l').symlink_to('new')
        self.write(self.there, 'old', 'old')
        self.write(self.there, 'l', 'old')
        for kind, path in (('file', 'old'), ('file', 'new'), ('link', 'l')):
            with self.subTest(kind=kind, path=path):
                self.manifest(f'[[item]]\nid = "i"\nkind = "{kind}"\npath = "{path}"')
                if kind == 'link':
                    (self.there / 'new').write_text('what it points to')
                with self.before(kind, lambda: (self.there / path).write_text('late edit')):
                    self.assertIn('changed there since diff', self.apply(expect=1))
                self.assertEqual((self.there / path).read_text(), 'late edit')
                self.assertFalse((self.there / path).is_symlink())

    def test_a_file_that_seems_to_hold_a_secret_is_blocked_and_never_shown(self):
        self.manifest('[[item]]\nid = "f"\nkind = "file"\npath = "x"')
        for held in ('export SOME_TOKEN=hunter2\n', '{"api_key":"hunter2"}', "{'password' : 'hunter2'}"):
            with self.subTest(held=held):
                self.write(self.here, 'x', held)
                text = self.diff()
                self.assertIn('seems to hold a secret', text)
                self.assertNotIn('hunter2', text)

    def test_review_reports_and_apply_leaves_it(self):
        self.write(self.here, 'x', 'a hunter2')
        there = self.write(self.there, 'x', 'b')
        self.write(self.here, 'y', 'y')
        self.manifest('[[item]]\nid = "v"\nkind = "review"\npath = "x"\n[[item]]\nid = "f"\nkind = "file"\npath = "y"')
        self.assertRegex(self.diff(), 'differs .*v: edit it by hand')
        self.assertNotIn('hunter2', self.apply(expect=1))
        self.assertEqual((there.read_text(), (self.there / 'y').read_text()), ('b', 'y'))

    def test_a_symlinked_parent_there_blocks(self):
        self.write(self.here, 'd/x', 'new')
        (self.there / 'real').mkdir()
        (self.there / 'd').symlink_to('real')
        self.manifest('[[item]]\nid = "f"\nkind = "file"\npath = "d/x"')
        self.assertRegex(self.diff(), 'blocked .*is a symlink on the target')

    def lock_check(self):
        """The exit code of the skill page's command for whether an apply still runs there."""
        command, = re.findall(r'`ssh <target> (flock .*?)`', (SKILL / 'SKILL.md').read_text())
        return subprocess.run(['ssh', 'laptop', command]).returncode

    def test_a_running_apply_there_holds_the_lock(self):
        self.write(self.here, 'x', 'new')
        self.manifest('[[item]]\nid = "f"\nkind = "file"\npath = "x"')
        token = self.token(self.diff())
        state = self.there / '.local/state/dev-machine-sync'
        state.mkdir(parents=True)
        holder = subprocess.Popen(['flock', str(state / 'lock'), 'sh', '-c', 'echo held; read x'],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(holder.stdout.close)
        try:
            holder.stdout.readline()
            self.assertIn('an earlier apply still runs', self.apply(expect=1, token=token))
            self.assertEqual(self.lock_check(), 1)
        finally:
            holder.communicate(b'\n')
        self.assertEqual(self.lock_check(), 0)
        self.assertFalse((self.there / 'x').exists())

    def test_udev_rules_wait_for_their_group_and_a_missed_restart_is_made_up(self):
        # the absolute path is one file for both machines here, so the target is asked directly
        rules = self.t / 'rules.d/9-x.rules'
        self.ds.UDEV = f'{rules.parent}/'
        target = self.ds.Target('laptop')
        target.source = target.source.replace(b"UDEV = '/etc/udev/rules.d/'", f'UDEV = {self.ds.UDEV!r}'.encode())
        pending = self.there / self.ds.STATE / 'udev-pending'
        request = {'path': str(rules), 'data': 'YQ==', 'mode': '644', 'stamp': 's', 'have': {'exists': False}}
        with self.assertRaisesRegex(self.ds.Fail, 'no group no-such-group'):
            target.ask('file', groups=['no-such-group'], **request)
        self.assertFalse(rules.exists() or pending.exists())
        target.ask('file', groups=['root'], **request)
        self.assertEqual((rules.read_text(), rules.stat().st_mode & 0o777), ('a', 0o644))
        self.assertTrue(pending.exists())
        rules.write_text('# GROUP="no"\nA=="b", GROUP="plugdev", MODE="0660"\n')
        self.assertEqual(self.ds.probe_file({'path': str(rules)}, 'main')['groups'], ['plugdev'])
        # the restart an earlier apply missed is a change of its own
        self.manifest('[[item]]\nid = "f"\nkind = "file"\npath = "same"')
        for home in (self.here, self.there):
            (home / 'same').write_text('same')
        self.assertIn('restart systemd-udevd', self.diff())
        self.apply()
        self.assertEqual(self.log.read_text(), 'systemctl restart systemd-udevd\n')
        self.diff(expect=0)

    def test_a_glob_of_files_leaves_out_what_a_package_owns(self):
        for name in ('owned.rules', 'mine.rules'):
            self.write(self.here, f'rules/{name}', 'x')
        self.manifest('[[item]]\nid = "u"\nkind = "file"\npath = "rules/*.rules"')
        self.apply()
        self.assertEqual([p.name for p in (self.there / 'rules').iterdir()], ['mine.rules'])

    def test_needs_holds_an_item_back_when_the_other_failed(self):
        self.origin()
        self.write(self.here, 'x', 'new')
        self.write(self.here, 'y', 'new')
        self.manifest('[[item]]\nid = "r"\nkind = "repo"\npath = "code/origin"\ninstall = ["false"]\n'
                      '[[item]]\nid = "f"\nkind = "file"\npath = "x"\nneeds = ["r"]\n'
                      '[[item]]\nid = "g"\nkind = "file"\npath = "y"')
        self.assertIn('failed   f: needs r', self.apply(expect=1))
        self.assertEqual([(self.there / n).exists() for n in 'xy'], [False, True])


class ToolTests(Rig):
    def test_a_tool_is_copied_when_missing_and_left_when_it_differs(self):
        d = self.here / 'app/tool'
        (d / 'bin').mkdir(parents=True)
        (d / 'bin/cc').write_text('#!/bin/sh\n')
        (d / 'bin/cc').chmod(0o755)
        (d / 'bin/link').symlink_to('cc')
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = "app/tool"')
        part = self.there / self.ds.staging('app/tool')
        part.mkdir(parents=True)
        (part / 'left').write_text('of an interrupted copy')
        own = self.there / 'app/tool.sync-new'
        own.mkdir(parents=True)
        (own / 'file').write_text("the owner's")
        self.apply()
        there = self.there / 'app/tool'
        self.assertEqual(sorted(p.name for p in there.rglob('*')), ['bin', 'cc', 'link'])
        self.assertTrue(os.access(there / 'bin/cc', os.X_OK))
        self.assertFalse(part.exists())
        self.assertTrue((own / 'file').exists())
        self.diff(expect=0)
        (d / 'bin/cc').write_text('#!/bin/ab\n')
        self.assertRegex(self.diff(), 'differs .*left as it is', 'the same size is not the same tool')
        (d / 'bin/cc').write_text('#!/bin/sh\n')
        (there / 'own').write_text('x')
        self.assertRegex(self.diff(), 'differs .*left as it is')

    def test_a_download_is_checked_then_unpacked_into_place(self):
        src = self.t / 'cli-1.0'
        src.mkdir()
        (src / 'cli').write_text('v1')
        subprocess.run(['tar', '-C', self.t, '-czf', self.t / 'cli.tar.gz', 'cli-1.0'], check=True)
        text = f'[[item]]\nid = "t"\nkind = "tool"\npath = "app/cli"\nurl = "{(self.t / "cli.tar.gz").as_uri()}"\n'
        self.manifest(text + f'sha256 = "{"0" * 64}"')
        self.assertIn('the list says', self.apply(expect=1))
        self.assertFalse((self.there / 'app/cli').exists())
        good = subprocess.run(['sha256sum', self.t / 'cli.tar.gz'], capture_output=True, text=True).stdout.split()[0]
        self.manifest(text + f'sha256 = "{good}"')
        self.apply()
        self.assertEqual([(p.name, p.read_text()) for p in (self.there / 'app/cli').iterdir()], [('cli', 'v1')])
        self.assertEqual([p.name for p in (self.there / 'app').iterdir()], ['cli'], 'no download left')
        self.diff(expect=0)
        (self.there / 'app/cli/cli').write_text('v2')
        self.assertRegex(self.diff(), 'differs .*not what this downloaded')

    def test_an_interrupted_download_starts_over_when_the_server_cannot_resume(self):
        (self.t / 'cli-1.0').mkdir()
        (self.t / 'cli-1.0/cli').write_text('v1')
        subprocess.run(['tar', '-C', self.t, '-czf', self.t / 'cli.tar.gz', 'cli-1.0'], check=True)
        data = (self.t / 'cli.tar.gz').read_bytes()

        class NoRange(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                with contextlib.suppress(ConnectionError):  # curl hangs up once it sees no range
                    self.wfile.write(data)

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), NoRange)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.manifest(f'[[item]]\nid = "t"\nkind = "tool"\npath = "app/cli"\n'
                      f'url = "http://127.0.0.1:{server.server_port}/cli.tar.gz"\n'
                      f'sha256 = "{hashlib.sha256(data).hexdigest()}"')
        part = self.there / f'{self.ds.staging("app/cli")}.download'
        part.parent.mkdir(parents=True)
        part.write_bytes(data[:20])
        with mock.patch.dict(os.environ, no_proxy='127.0.0.1'):
            self.apply()
        self.assertEqual((self.there / 'app/cli/cli').read_text(), 'v1')
        self.assertFalse(part.exists())

    def test_a_tool_that_holds_a_credential_directory_is_blocked(self):
        gh = self.here / '.config/gh'
        gh.mkdir(parents=True)
        (gh / 'hosts.yml').write_text('synthetic')
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = ".config"')
        self.assertRegex(self.diff(), 'blocked .*holds credentials: gh/hosts.yml')
        (self.here / 'me').symlink_to('.')
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = "me/.config"')
        self.assertRegex(self.diff(), 'blocked .*holds credentials: gh/hosts.yml')

    def test_credential_files_nested_in_a_copied_tool_are_reported(self):
        for name in ('sdk/.env', 'sdk/deep/er/.npmrc', 'sdk/env'):
            (self.here / name).parent.mkdir(parents=True, exist_ok=True)
            (self.here / name).write_text('synthetic')
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = "sdk"')
        text = self.diff()
        self.assertRegex(text, 'change .*t: copy')
        self.assertRegex(text, r'credential files.*: \.env, deep/er/\.npmrc\n')

    def test_python_caches_in_a_tool_are_not_copied(self):
        for name in ('run.py', '__pycache__/.env', 'lib/__pycache__/run.pyc'):
            path = self.here / 'app/t' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('x')
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = "app/t"')
        self.apply()
        self.assertEqual([p.name for p in (self.there / 'app/t').rglob('*') if not p.is_dir()], ['run.py'])
        self.assertIn('1 same', self.diff(0))

    def test_a_python_cache_left_in_staging_does_not_reach_the_place(self):
        (self.here / 'app/t').mkdir(parents=True)
        (self.here / 'app/t/run.py').write_text('x')
        left = self.there / self.ds.staging('app/t') / '__pycache__/.env'
        left.parent.mkdir(parents=True)
        left.write_text('of a failed extraction')
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = "app/t"')
        self.apply()
        self.assertEqual([p.name for p in (self.there / 'app/t').rglob('*')], ['run.py'])

    def test_a_partial_file_left_in_staging_does_not_reach_the_place(self):
        (self.here / 'app/t/sub').mkdir(parents=True)
        (self.here / 'app/t/sub/run.py').write_text('x')
        left = self.there / self.ds.staging('app/t') / 'sub/.rsync-partial/gone'
        left.parent.mkdir(parents=True)
        left.write_text('of a file since deleted here')
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = "app/t"')
        self.apply()
        self.assertEqual(sorted(p.name for p in (self.there / 'app/t').rglob('*')), ['run.py', 'sub'])

    def test_a_tool_that_is_one_file_is_not_placed_inside_a_directory_left_in_staging(self):
        (self.here / 'app').mkdir()
        (self.here / 'app/cli').write_text('v1')
        left = self.there / self.ds.staging('app/cli') / '__pycache__/.env'
        left.parent.mkdir(parents=True)
        left.write_text('of a failed extraction')
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = "app/cli"')
        self.assertIn('a directory was staged in its place', self.apply(expect=1))
        self.assertFalse((self.there / 'app/cli').exists())
        self.apply()
        self.assertEqual((self.there / 'app/cli').read_text(), 'v1')

    def test_only_a_real_directory_counts_as_a_python_cache(self):
        t = self.here / 'app/t'
        for name in ('file', 'to_file', 'to_dir', 'to_nothing'):
            (t / name).mkdir(parents=True)
        (t / 'file/__pycache__').write_text('x')
        for name, to in (('to_file', '../file/__pycache__'), ('to_dir', '../file'), ('to_nothing', 'gone')):
            (t / name / '__pycache__').symlink_to(to)
        self.manifest('[[item]]\nid = "t"\nkind = "tool"\npath = "app/t"')
        self.apply()
        there = self.there / 'app/t'
        self.assertEqual((there / 'file/__pycache__').read_text(), 'x')
        self.assertEqual([os.readlink(there / n / '__pycache__') for n in ('to_file', 'to_dir', 'to_nothing')],
                         ['../file/__pycache__', '../file', 'gone'])
        self.assertIn('1 same', self.diff(0))
        (there / 'to_dir/__pycache__').unlink()
        self.assertIn('differs', self.diff())

    def test_an_item_waits_for_a_need_that_differs(self):
        for home, text in ((self.here, 'v2'), (self.there, 'v1')):
            (home / 'app/t').mkdir(parents=True)
            (home / 'app/t/x').write_text(text)
        text = '[[item]]\nid = "t"\nkind = "tool"\npath = "app/t"\n'
        self.manifest(text + '[[item]]\nid = "l"\nkind = "link"\npath = "l"\nto = "app/t"\nneeds = ["t"]')
        self.assertRegex(self.diff(), 'blocked .*l: needs t')
        self.assertIn('needs t, not looked at in this run', self.diff(only=['l']))

    def test_links_are_made_as_here_replacing_a_file_but_not_a_directory(self):
        for home in (self.here, self.there):
            (home / 'app/v2').mkdir(parents=True)
            (home / 'bin').mkdir()
        (self.here / 'bin/tool').symlink_to('../app/v2')
        (self.there / 'bin/tool').write_text('the old program')
        self.manifest('[[item]]\nid = "l"\nkind = "link"\npath = "bin/*"')
        self.apply()
        self.assertEqual(os.readlink(self.there / 'bin/tool'), '../app/v2')
        saved = (self.there / '.local/state/dev-machine-sync/backup').rglob('tool')
        self.assertEqual([p.read_text() for p in saved], ['the old program'])
        self.diff(expect=0)
        (self.there / 'bin/tool').unlink()
        (self.there / 'bin/tool').write_text('one')
        token = self.token(self.diff())
        (self.there / 'bin/tool').write_text('two')
        self.assertIn('something changed', self.apply(expect=3, token=token))
        (self.there / 'bin/tool').unlink()
        (self.there / 'bin/tool').mkdir()
        self.assertIn('a real directory is there', self.diff())

    def test_a_link_to_nothing_there_fails(self):
        (self.here / 'l').symlink_to('gone')
        self.manifest('[[item]]\nid = "l"\nkind = "link"\npath = "l"')
        self.assertIn('gone is not on the target', self.apply(expect=1))

    def test_apt_installs_only_the_missing_and_refuses_what_it_must_not_change(self):
        self.manifest('[[item]]\nid = "a"\nkind = "apt"\npackages = ["git", "ninja-build"]')
        sim = Path(f'{self.log}.sim')
        for text, why in (('Inst linux-image-6.12-amd64 (6.12)', 'changes kernel packages: linux-image'),
                          ('Remv vim [1]', 'removes: vim'), ('Inst heldpkg [1] (2)', 'changes held: heldpkg')):
            sim.write_text(f'Inst ninja-build (1.12)\n{text}\n')
            self.assertRegex(self.diff(), f'blocked .*{why}')
        sim.write_text('Inst ninja-build (1.12)\nInst libc6 [2.40] (2.41)\nConf ninja-build (1.12)\n')
        self.assertIn('upgrades libc6', self.diff())
        self.log.write_text('')
        self.apply()
        real = [line for line in self.log.read_text().splitlines() if ' -s ' not in line]
        self.assertEqual(real, ['apt-get install -y --no-remove -o Dpkg::Options::=--force-confold ninja-build'])

    def test_check_compares_versions_and_a_missing_program(self):
        make_stub(self.bin, 'both', "print('both 1.0')")
        make_stub(self.bin, 'mixed', "import os; print('mixed', os.environ['HOME'][-5:])")
        self.manifest('[[item]]\nid = "c"\nkind = "check"\nprograms = ["both", "mixed", "no-such-program"]')
        text = self.diff()
        self.assertIn('mixed: mixed there there, mixed /here here', text)
        self.assertNotIn('both', text)


class ArduinoTests(Rig):
    def setup_home(self, home, core, library, urls):
        (home / f'.arduino15/packages/acme/hardware/avr/{core}').mkdir(parents=True)
        (home / '.arduino15/arduino-cli.yaml').write_text(f'board_manager:\n    additional_urls:{urls}\nlibrary:\n')
        self.library(home, 'Lib', library)

    def library(self, home, name, version):
        d = home / 'Arduino/libraries' / name
        d.mkdir(parents=True)
        (d / 'library.properties').write_text(f'name={name}\nversion={version}\n')
        return d

    def test_urls_cores_and_libraries_reach_this_machines_versions(self):
        self.setup_home(self.here, '2.0', '1.1', '\n        - http://a,http://b')
        self.setup_home(self.there, '1.0', '1.0', ' [http://c]')
        (self.library(self.here, 'Git', '3') / '.git').mkdir()
        self.library(self.there, 'Extra', '1')
        (self.here / '.arduino15/packages/acme/hardware/avr/.settings').mkdir()
        self.manifest('[[item]]\nid = "a"\nkind = "arduino"')
        text = self.diff()
        self.assertIn('replacing acme:avr 1.0', text)
        self.assertEqual(self.log.read_text(), '', 'diff never starts arduino-cli')
        self.apply()
        self.assertEqual(self.log.read_text().splitlines(), [
            'arduino-cli config set board_manager.additional_urls http://c http://a http://b',
            'arduino-cli core update-index', 'arduino-cli core install acme:avr@2.0',
            'arduino-cli lib update-index', 'arduino-cli lib install --no-deps Lib@1.1'])

    def test_several_versions_of_a_core_there_are_reported_and_left(self):
        self.setup_home(self.here, '2.0', '1', ' []')
        self.setup_home(self.there, '1.0', '1', ' []')
        (self.there / '.arduino15/packages/acme/hardware/avr/2.0').mkdir()
        self.manifest('[[item]]\nid = "a"\nkind = "arduino"')
        self.assertRegex(self.diff(), 'differs .*acme:avr has several versions there: 1.0, 2.0')
        self.library(self.here, 'New', '1')
        self.assertRegex(self.apply(expect=1), 'partly +a')
        self.assertNotIn(' core ', self.log.read_text())

    def test_a_library_that_is_a_checkout_there_is_left_and_reported(self):
        self.setup_home(self.here, '1', '1', ' []')
        self.setup_home(self.there, '1', '1', ' []')
        self.library(self.here, 'Dev', '2')
        (self.library(self.there, 'Dev', '1') / '.git').mkdir()
        (self.here / 'x').write_text('new')
        self.manifest('[[item]]\nid = "a"\nkind = "arduino"\n'
                      '[[item]]\nid = "f"\nkind = "file"\npath = "x"\nneeds = ["a"]')
        self.assertRegex(self.diff(), 'differs .*Dev is a git checkout or link there, left')
        self.library(self.here, 'New', '1')
        self.assertRegex(self.diff(), r'change +arduino +a: [\s\S]*blocked +file +f: needs a')
        self.assertRegex(self.apply(expect=1), 'partly +a')


class LibraryTests(Rig):
    def shelf(self, home, *books):
        root = home / 'Books'
        root.mkdir(exist_ok=True)
        db = sqlite3.connect(root / 'metadata.db')
        db.execute('CREATE TABLE IF NOT EXISTS books (uuid, title, path, last_modified)')
        for title, text in books:
            (root / title).mkdir(exist_ok=True)
            (root / title / 'book.pdf').write_text(text)
            db.execute('INSERT INTO books VALUES (?, ?, ?, ?)', (f'u-{title}', title, title, '2026'))
        db.commit()
        db.close()
        return root

    def setUp(self):
        super().setUp()
        self.manifest('[[item]]\nid = "b"\nkind = "library"\npath = "Books"')

    def olds(self):
        return sorted(self.there.glob('Books.old-*'))

    def test_the_library_is_replaced_whole_and_the_old_one_is_independent(self):
        self.shelf(self.here, ('One', '1'), ('Two', '2'), ('Same', 's'))
        root = self.shelf(self.there, ('One', 'edited'), ('Mine', 'm'), ('Same', 's'))
        text = self.diff()
        self.assertIn('only there, goes to the old copy: Mine', text)
        self.assertIn('differs, the one here wins: One', text)
        self.assertNotIn('Same', text)
        self.apply()
        self.assertEqual(sorted(p.name for p in root.iterdir()), ['One', 'Same', 'Two', 'metadata.db'])
        self.diff(expect=0)
        old, = self.olds()
        self.assertEqual((old / 'Mine/book.pdf').read_text(), 'm')
        with open(root / 'Same/book.pdf', 'a') as f:
            f.write('note')
        self.assertEqual((old / 'Same/book.pdf').read_text(), 's')

    def test_an_open_library_blocks(self):
        root = self.shelf(self.here, ('One', '1'))
        self.ds.users_of_library = lambda: ['calibre']
        self.assertRegex(self.diff(), 'blocked .*close calibre here first')
        self.ds.users_of_library = lambda: []
        (root / 'metadata.db-journal').write_text('')
        self.assertRegex(self.diff(), 'blocked .*close metadata.db-journal here first')

    def test_a_change_here_during_the_copy_stops_before_the_swap(self):
        self.shelf(self.here, ('One', '1'))
        there = self.shelf(self.there, ('Old', 'o'))
        rsync = self.ds.Target.rsync

        def late(target, *args):
            result = rsync(target, *args)
            (self.here / 'Books/One/book.pdf').write_text('later')
            return result
        with mock.patch.object(self.ds.Target, 'rsync', late):
            self.assertIn('changed or was opened during the copy', self.apply(expect=1))
        self.assertTrue((there / 'Old').exists())
        self.assertEqual(self.olds(), [])
        self.apply()
        self.assertEqual((there / 'One/book.pdf').read_text(), 'later')

    def test_a_partial_file_left_in_staging_does_not_reach_the_library(self):
        self.shelf(self.here, ('One', '1'))
        left = self.there / self.ds.staging('Books') / 'One/.rsync-partial/gone.pdf'
        left.parent.mkdir(parents=True)
        left.write_text('of a book since renamed here')
        self.apply()
        self.assertEqual([p.name for p in (self.there / 'Books/One').iterdir()], ['book.pdf'])
        self.diff(expect=0)

    def test_a_swap_cut_between_its_renames_is_completed_by_the_next_apply(self):
        self.shelf(self.here, ('One', '1'))
        there = self.shelf(self.there, ('Old', 'o'))
        there.rename(self.there / 'Books.old-20260101T000000Z')
        shutil.copytree(self.here / 'Books', self.there / self.ds.staging('Books'))
        self.assertIn('only there, goes to the old copy: Old', self.diff())
        self.apply()
        self.assertTrue((there / 'One/book.pdf').exists())
        self.assertEqual(len(self.olds()), 1)
        self.diff(expect=0)

    def test_a_library_left_beside_its_place_is_put_back_even_when_it_is_the_same(self):
        self.shelf(self.here, ('One', '1'))
        shutil.copytree(self.here / 'Books', self.there / 'Books.old-20260101T000000Z')
        self.assertRegex(self.diff(), r'change [\s\S]*Books\.old-20260101T000000Z')
        self.apply()
        self.assertEqual((self.there / 'Books/One/book.pdf').read_text(), '1')
        self.assertEqual(len(self.olds()), 1)
        self.diff(expect=0)

    def test_another_filesystem_there_blocks_before_anything_moves(self):
        self.shelf(self.here, ('One', '1'))
        there = self.shelf(self.there, ('Old', 'o'))
        with mock.patch.object(self.ds, 'HOME', self.there), \
                mock.patch.object(self.ds, 'device', lambda p: str(p).endswith(self.ds.STATE)):
            seen = self.ds.probe([{'id': 'b', 'kind': 'library', 'path': 'Books'}], 'target')
        self.assertIn('another filesystem', seen['b']['error'])
        self.assertTrue((there / 'Old').exists())

    def test_no_space_there_blocks(self):
        self.shelf(self.here, ('One', '1'))
        self.ds.SPARE = 1 << 60
        self.assertRegex(self.diff(), 'blocked .*GB free there')


class AnswerTests(Rig):
    def test_a_lost_connection_is_not_reported_as_done(self):
        self.manifest('[[item]]\nid = "f"\nkind = "file"\npath = "x"')
        (self.here / 'x').write_text('1')
        token = self.token(self.diff())
        ask = self.ds.Target.ask

        def cut(target, do, **request):
            if do == 'file':
                with mock.patch.dict(os.environ, STUB_DOWN='1'):
                    return ask(target, do, **request)
            return ask(target, do, **request)
        with mock.patch.object(self.ds.Target, 'ask', cut):
            text = self.apply(expect=3, token=token)
        self.assertIn('may still run there', text)
        self.assertNotIn('done', text)

    def test_the_answer_is_one_json_line_after_any_noise(self):
        p = mock.Mock(stdout=b'motd\n' + json.dumps({'done': None}).encode() + b'\n', returncode=0)
        with mock.patch.object(self.ds.subprocess, 'run', return_value=p):
            self.assertEqual(self.ds.Target('laptop').ask('udev'), {'done': None})


if __name__ == '__main__':
    unittest.main()
