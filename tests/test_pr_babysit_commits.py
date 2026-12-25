"""Tests for pr-babysit's commits.py against a real temp repository."""
import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'pr-babysit' / 'scripts' / 'commits.py'
spec = importlib.util.spec_from_file_location('pr_babysit_commits', SCRIPT)
commits = importlib.util.module_from_spec(spec)
spec.loader.exec_module(commits)

ENV = git_env()
# Names git quotes outside -z; NTFS forbids " and a newline, so Windows takes non-ASCII ones git quotes too.
QUOTED = 'src/quote"name.c' if os.name != 'nt' else 'src/naïve name.c'
NEWLINE = 'c\nd.c' if os.name != 'nt' else 'cé d.c'


def setUpModule():
    guard_survivors(__name__)


class CommitsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git('init', '-q')
        self.write('a.c', 'a\n')
        self.base = self.commit('base', 'a.c')

    def git(self, *argv):
        return subprocess.run(['git', *argv], cwd=self.repo, env=ENV, check=True,
                              capture_output=True, encoding='utf-8').stdout

    def write(self, path, text):
        (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / path).write_text(text, encoding='utf-8')

    def commit(self, message, *paths):
        self.git('add', '-A', '--', *paths)
        self.git('commit', '-q', '-m', message)
        return self.git('rev-parse', 'HEAD').strip()

    def hook(self, body):
        hook = self.repo / '.git' / 'hooks' / 'pre-commit'
        hook.write_text(f'#!/bin/sh\n{body}\n')
        hook.chmod(0o755)

    def run_script(self, *argv, cwd=None, stdin='', env=None):
        done = subprocess.run([sys.executable, str(SCRIPT), *argv], cwd=cwd or self.repo, env=env or ENV,
                              capture_output=True, encoding='utf-8', input=stdin)
        return done.returncode, json.loads(done.stdout.splitlines()[-1])

    def test_head_reads_the_commit_and_the_scope_unquoted(self):
        odd = ['src/space name.c', QUOTED, '-x.c']
        for p in odd:
            self.write(p, 'x\n')
        self.write('a.c', 'changed\n')
        self.write('left.c', 'left\n')
        sha = self.commit('fix: the thing\n\nWhy it matters.', *odd)
        code, out = self.run_script('head', '--parent', self.base, *odd)
        self.assertEqual(code, 0)
        self.assertEqual((out['sha'], out['parent'], out['scope'], out['refusal']), (sha, self.base, odd, ''),
                         'a change outside the scope is not left behind')
        self.assertEqual(len(out['entries']), 3)
        blob = self.git('rev-parse', f'{sha}:{QUOTED}').strip()
        self.assertIn(f'100644 blob {blob}\t{QUOTED}', out['entries'])
        rest = {k: v for k, v in out.items() if k != 'seal'}
        self.assertEqual(out['seal'], sys.modules['facts'].sealed(rest)['seal'], 'the line is sealed over what it says')

    def test_status_names_each_untracked_file_a_renames_source_and_takes_paths_literally(self):
        status = sys.modules['facts'].status
        self.write('new/x.c', 'x\n')
        self.write('new/y.c', 'y\n')
        self.write('[ab].c', 'glob\n')
        self.git('mv', 'a.c', 'b.c')
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        with mock.patch.dict(os.environ, git_env(), clear=True):
            self.assertEqual(status(), ['R  b.c', 'a.c', '?? [ab].c', '?? new/x.c', '?? new/y.c'])
            self.assertEqual(status('[ab].c'), ['?? [ab].c'], 'a pathspec is literal, never a glob over b.c')
            self.assertEqual(status('new'), ['?? new/x.c', '?? new/y.c'])

    def test_the_seal_leaves_null_members_out_and_ignores_key_order(self):
        sealed = sys.modules['facts'].sealed
        self.assertEqual(sealed({'a': 1, 'b': None, 'c': [{'d': None, 'e': 'é'}]})['seal'], sealed({'c': [{'e': 'é'}], 'a': 1})['seal'])
        self.assertNotEqual(sealed({'a': 'x' * 40})['seal'], sealed({'a': 'x' * 35})['seal'])

    def test_head_reports_a_deletion_by_its_absence(self):
        self.git('rm', '-q', 'a.c')
        self.git('commit', '-q', '-m', 'drop')
        code, out = self.run_script('head', '--parent', self.base, 'a.c')
        self.assertEqual((code, out['entries'], out['refusal']), (0, [], ''))

    def test_head_refuses_a_commit_it_cannot_publish(self):
        self.assertEqual(self.refusal('head', '--parent', self.base, 'a.c'), 'nothing was committed: HEAD is still the parent')
        self.write('a.c', 'one\n')
        self.write('b.c', 'b\n')
        one = self.commit('one', 'a.c', 'b.c')
        self.assertIn(f'sits on {self.base[:7]}, not 1111111', self.refusal('head', '--parent', '1' * 40, 'a.c', 'b.c'))
        self.assertEqual(self.refusal('head', '--parent', self.base, 'a.c'), 'the commit carries unowned path(s): b.c')
        self.write('c.c', 'c\n')
        self.assertEqual(self.refusal('head', '--parent', self.base, 'a.c', 'b.c', 'c.c'), 'the commit left owned change(s) behind: ?? c.c')
        self.write('new/d.c', 'd\n')
        self.assertEqual(self.refusal('head', '--parent', self.base, 'a.c', 'b.c', 'new/d.c'), 'the commit left owned change(s) behind: ?? new/d.c')
        self.git('commit', '-q', '--amend', '--allow-empty-message', '-m', '')
        self.assertEqual(self.refusal('head', '--parent', self.base, 'a.c', 'b.c'), 'the commit has no message')
        # A merge whose first parent is right still brings history nothing audited.
        self.git('checkout', '-q', '-b', 'side', self.base)
        self.write('s.c', 's\n')
        side = self.commit('side', 's.c')
        self.git('checkout', '-q', '--detach', one)
        self.git('merge', '-q', '--no-ff', '--no-edit', side)
        self.assertIn('has 2 parents', self.refusal('head', '--parent', one, 's.c'))

    def test_head_moving_while_read_is_an_error(self):
        real = commits.git
        heads = iter([self.base + '\n', '2' * 40 + '\n'])
        with mock.patch.object(commits, 'git', side_effect=lambda *a: next(heads) if a == ('rev-parse', 'HEAD') else real(*a)):
            cwd = os.getcwd()
            os.chdir(self.repo)
            try:
                with self.assertRaisesRegex(commits.Unusable, 'HEAD moved'):
                    commits.head(self.base, ['a.c'])
            finally:
                os.chdir(cwd)

    def test_cited_tells_a_kept_repair_from_one_a_rewrite_replaced(self):
        """#361: after a rebase, a fix note's commit is still on the head, replaced by one patch, or by none or several."""
        self.write('kept.c', 'k\n')
        kept = self.commit('kept', 'kept.c')
        self.write('fix.c', 'f\n')
        old = self.commit('fix', 'fix.c')
        self.write('gone.c', 'g\n')
        gone = self.commit('gone', 'gone.c')
        self.git('checkout', '-q', '-b', 'rewritten', kept)
        self.write('other.c', 'o\n')
        self.commit('other', 'other.c')
        self.git('cherry-pick', old)
        new = self.git('rev-parse', 'HEAD').strip()
        missing = 'f' * 40
        code, out = self.run_script('cited', new, kept, old, gone, missing)
        self.assertEqual(code, 0, out)
        self.assertEqual((out['head'], out['cited']), (new, [
            {'sha': kept, 'reachable': True, 'replacement': None},
            {'sha': old, 'reachable': False, 'replacement': new},
            {'sha': gone, 'reachable': False, 'replacement': None},
            {'sha': missing, 'reachable': None, 'replacement': None}]))
        self.assertIn('seal', out)
        self.git('cherry-pick', '--allow-empty', '--keep-redundant-commits', old)  # two commits carrying the same patch
        twice = self.git('rev-parse', 'HEAD').strip()
        _, out = self.run_script('cited', twice, old)
        self.assertEqual(out['cited'][0]['replacement'], new, 'an empty pick carries no patch')
        code, out = self.run_script('cited', new, 'abc')
        self.assertEqual((code, out['error']), (2, "not a full SHA: 'abc'"))

    def test_chain_lists_each_commit_oldest_first(self):
        self.write('b.c', 'b\n')
        one = self.commit('one', 'b.c')
        self.write(NEWLINE, 'c\n')
        self.write('b.c', 'bb\n')
        two = self.commit('two', NEWLINE, 'b.c')
        code, out = self.run_script('chain', self.base, two, '--published', self.base, '--base', self.base, '--tip', self.base)
        self.assertEqual(code, 0)
        self.assertEqual({k: v for k, v in out.items() if k != 'seal'}, {
            'from': self.base, 'to': two, 'published': self.base, 'base': self.base, 'tip': self.base, 'commits': [one, two], 'refusal': '',
            'paths': ['b.c', NEWLINE], 'unpublished': ['b.c', NEWLINE], 'mergeOnly': [],
            'changes': [{'sha': one, 'paths': ['b.c']}, {'sha': two, 'paths': ['b.c', NEWLINE]}]}, 'each path once, a name holding a newline whole')

    def test_unpublished_holds_only_what_the_commits_after_the_published_head_touch(self):
        self.write('b.c', 'b\n')
        one = self.commit('one', 'b.c')
        self.write('c.c', 'c\n')
        two = self.commit('two', 'c.c')
        self.write('b.c', 'bb\n')
        three = self.commit('three', 'b.c')
        for published, want in ((self.base, ['b.c', 'c.c']), (one, ['c.c', 'b.c']), (two, ['b.c']), (three, []), ('f' * 40, ['b.c', 'c.c'])):
            code, out = self.run_script('chain', self.base, three, '--published', published, '--base', self.base, '--tip', self.base)
            self.assertEqual(code, 0)
            self.assertEqual(out['unpublished'], want, f'{published[:7]}: a published path edited again later is unpublished again; a foreign head publishes nothing')

    def test_changes_hold_each_unpublished_commit_and_the_paths_it_touches(self):
        self.write('b.c', 'b\n')
        self.write('d.c', 'd\n')
        one = self.commit('one', 'b.c', 'd.c')
        self.git('mv', 'b.c', 'r.c')
        self.git('rm', '-q', 'd.c')
        two = self.commit('rename and delete')
        self.write('r.c', 'rr\n')
        three = self.commit('three', 'r.c')
        for published, want in ((self.base, [(one, ['b.c', 'd.c']), (two, ['b.c', 'd.c', 'r.c']), (three, ['r.c'])]),
                                (two, [(three, ['r.c'])]), (three, [])):
            out = self.chain_of(three, published, self.base)
            self.assertEqual(out['changes'], [{'sha': c, 'paths': ps} for c, ps in want],
                             f'{published[:7]}: a rename is both its names, a deletion its path, and a published commit is not listed')

    def test_changes_list_a_base_merge_by_the_paths_it_owns(self):
        one, tip, merge = self.base_merge(base_files={'a.c': 'base\n'}, pr_files={'a.c': 'pr\n'}, resolve=lambda: self.write('a.c', 'both\n'))
        self.write('a.c', 'more\n')
        two = self.commit('after', 'a.c')
        self.assertEqual(self.chain_of(two, one, tip)['changes'], [{'sha': merge, 'paths': ['a.c']}, {'sha': two, 'paths': ['a.c']}])

    def refusal(self, *argv):
        code, out = self.run_script(*argv)
        self.assertEqual(code, 0)
        return out['refusal']

    def chain_refusal(self, start, end, base=None):
        """The refusal with one base: the tip given as the base itself."""
        base = base or self.base
        return self.refusal('chain', start, end, '--published', start, '--base', base, '--tip', base)

    def test_a_chain_that_cannot_be_adopted_is_refused(self):
        self.write('b.c', 'b\n')
        one = self.commit('one', 'b.c')
        self.assertIn('no commits in', self.chain_refusal(one, self.base))
        self.git('commit', '-q', '--allow-empty', '-m', 'nothing')
        self.assertIn('touches no path', self.chain_refusal(self.base, self.git('rev-parse', 'HEAD').strip()))
        # A side commit on `one` merged back with --no-ff: the merge is no single-parent link.
        self.git('checkout', '-q', '-b', 'side', one)
        self.write('s.c', 's\n')
        side = self.commit('side', 's.c')
        self.git('checkout', '-q', '--detach', one)
        self.git('merge', '-q', '--no-ff', '--no-edit', side)
        merge = self.git('rev-parse', 'HEAD').strip()
        self.assertIn(f"{merge[:7]} merges {side[:7]}, which is not on the PR's base {self.base[:7]}", self.chain_refusal(one, merge))
        # From a commit beside the chain: its first commit does not sit on it.
        self.git('checkout', '-q', '--detach', one)
        self.write('t.c', 't\n')
        self.assertIn(f'sits on {one[:7]}, not {side[:7]}', self.chain_refusal(side, self.commit('two', 't.c')))

    def test_an_empty_link_the_pr_head_already_has_is_adopted_and_no_other(self):
        # #429: Adafruit_TinyUSB_Arduino#602, an empty commit pushed to resync the PR head after a GitHub outage.
        self.write('b.c', 'b\n')
        one = self.commit('one', 'b.c')
        self.git('commit', '-q', '--allow-empty', '-m', 'Resync the PR head after GitHub\'s outage (empty)')
        empty = self.git('rev-parse', 'HEAD').strip()
        out = self.chain_of(empty, empty, self.base)
        self.assertEqual((out['refusal'], out['unpublished'], out['changes']), ('', [], []), 'the published empty head')
        self.write('c.c', 'c\n')
        two = self.commit('two', 'c.c')
        out = self.chain_of(two, empty, self.base)
        self.assertEqual((out['refusal'], out['unpublished']), ('', ['c.c']), 'a published empty link under an unpublished one')
        self.assertIn(f'{empty[:7]} touches no path', self.chain_of(two, one, self.base)['refusal'], 'not yet published')
        self.git('commit', '-q', '--allow-empty', '-m', 'nothing')
        later = self.git('rev-parse', 'HEAD').strip()
        self.assertIn(f'{later[:7]} touches no path', self.chain_of(later, empty, self.base)['refusal'], 'an empty link after the published head')
        self.git('checkout', '-q', '--detach', one)
        self.git('commit', '-q', '--allow-empty', '-m', 'Resync\n\nCo-Authored-By: Claude <noreply@anthropic.com>')
        credited = self.git('rev-parse', 'HEAD').strip()
        self.assertIn('carries attribution', self.chain_of(credited, credited, self.base)['refusal'], 'published, but credited')
        self.assertIn('touches no path', self.refusal('head', '--parent', one, 'b.c'), 'a commit at the head is never empty')

    def base_merge(self, base_files=None, pr_files=None, resolve=None, message='Merge the base', start=None):
        """A PR commit and base's own commit beside it on start, and the PR merging base, after resolve() edits the tree: (one, tip, merge)."""
        self.git('checkout', '-q', '-b', 'main', start or self.base)
        for path, text in (base_files or {'m.c': 'base\n'}).items():
            self.write(path, text)
        tip = self.commit('base moved')
        self.git('checkout', '-q', '-b', 'pr', start or self.base)
        for path, text in (pr_files or {'b.c': 'pr\n'}).items():
            self.write(path, text)
        one = self.commit('one')
        subprocess.run(['git', 'merge', '-q', '--no-ff', '--no-commit', tip], cwd=self.repo, env=ENV, capture_output=True)
        if resolve:
            resolve()
        return one, tip, self.commit(message)

    def chain_of(self, end, published, base, tip=None):
        code, out = self.run_script('chain', self.base, end, '--published', published, '--base', base, '--tip', base if tip is None else tip)
        self.assertEqual(code, 0, out)
        return out

    def test_a_merge_from_the_base_is_one_link_owning_only_what_it_leaves_unlike_both_parents(self):
        one, tip, merge = self.base_merge()
        self.write('c.c', 'c\n')
        two = self.commit('two', 'c.c')
        out = self.chain_of(two, one, tip)
        self.assertEqual((out['commits'], out['paths'], out['unpublished'], out['refusal']), ([one, merge, two], ['b.c', 'c.c'], ['c.c'], ''),
                         "the base's own commit is no link, and what it alone changed is not the merge's")
        self.git('checkout', '-q', 'main')
        self.write('n.c', 'n\n')
        later = self.commit('base moved on', 'n.c')
        self.assertEqual(self.chain_of(two, one, later)['refusal'], '', 'a base that moved on still holds the merged commit')
        self.assertEqual(self.chain_of(merge, tip, tip)['unpublished'], ['b.c'], 'a PR head on the merged side is no chain commit, so it publishes nothing')
        self.assertEqual(self.refusal('chain', merge, two, '--published', merge, '--base', 'e' * 40, '--tip', 'e' * 40), '',
                         'a chain without a merge never reads the base')

    def test_a_merge_of_the_live_base_tip_is_a_link_while_the_recorded_base_is_stale(self):
        one, tip, merge = self.base_merge()
        self.assertIn("not on the PR's base", self.chain_of(merge, one, self.base)['refusal'], 'the recorded base alone predates the merged tip')
        self.assertEqual(self.chain_of(merge, one, self.base, tip)['refusal'], '')
        self.git('checkout', '-q', 'main')
        self.write('n.c', 'n\n')
        later = self.commit('base moved on', 'n.c')
        self.assertEqual(self.chain_of(merge, one, self.base, later)['refusal'], '', 'a live tip that moved on still holds the merged commit')
        self.assertEqual(self.chain_of(merge, one, tip, 'e' * 40)['refusal'], '', 'a recorded base holding the merge needs no tip in the checkout')
        code, out = self.run_script('chain', self.base, merge, '--published', one, '--base', self.base, '--tip', 'e' * 40)
        self.assertEqual(code, 2)
        self.assertEqual(out['error'], f"the PR's base {'e' * 40} is not in the checkout: fetch it")
        self.git('checkout', '-q', '-b', 'side', tip)
        self.write('s.c', 's\n')
        side = self.commit('side', 's.c')
        self.git('checkout', '-q', '--detach', one)
        self.git('merge', '-q', '--no-ff', '--no-edit', side)
        foreign = self.git('rev-parse', 'HEAD').strip()
        self.assertIn(f"{foreign[:7]} merges {side[:7]}, which is not on the PR's base {self.base[:7]} or {tip[:7]}",
                      self.chain_of(foreign, one, self.base, tip)['refusal'])

    def test_a_merge_owns_each_path_whose_entry_differs_from_both_parents(self):
        self.write('l.c', ''.join(f'{n}\n' for n in range(1, 8)))
        lines = self.commit('lines', 'l.c')
        conflict = {'base_files': {'a.c': 'base\n'}, 'pr_files': {'a.c': 'pr\n'}}
        for name, case, owned in (
                ('a novel resolution', {**conflict, 'resolve': lambda: self.write('a.c', 'resolved\n')}, ['a.c']),
                ("the base's side of a conflict", {**conflict, 'resolve': lambda: self.write('a.c', 'base\n')}, []),
                ("the PR's side of a conflict", {**conflict, 'resolve': lambda: self.write('a.c', 'pr\n')}, []),
                ('a clean merge of both sides of one file',
                 {'start': lines, 'base_files': {'l.c': '1b\n2\n3\n4\n5\n6\n7\n'}, 'pr_files': {'l.c': '1\n2\n3\n4\n5\n6\n7p\n'}}, ['l.c']),
                ('a new mode', {'resolve': lambda: (self.repo / 'a.c').chmod(0o755)}, ['a.c']),
                ('a deletion of a file both parents hold', {'resolve': lambda: self.git('rm', '-q', 'a.c')}, ['a.c'])):
            with self.subTest(name):
                if os.name == 'nt' and name == 'a new mode':
                    self.skipTest('chmod sets no exec bit on Windows')
                self.git('checkout', '-q', '--detach', self.base)
                for branch in ('main', 'pr'):
                    subprocess.run(['git', 'branch', '-q', '-D', branch], cwd=self.repo, env=ENV, capture_output=True)
                one, tip, merge = self.base_merge(**case)
                self.assertEqual(self.chain_of(merge, one, tip)['unpublished'], owned)

    def test_merge_only_holds_the_unpublished_paths_no_ordinary_link_touches(self):
        one, tip, merge = self.base_merge(base_files={'a.c': 'base\n'}, pr_files={'a.c': 'pr\n', 'b.c': 'b\n'},
                                          resolve=lambda: self.write('a.c', 'base\npr\n'))
        self.assertEqual(self.chain_of(merge, one, tip)['mergeOnly'], ['a.c'], 'a conflict resolved in the merge')
        self.assertEqual(self.chain_of(merge, self.base, tip)['mergeOnly'], [], 'the unpublished PR commit before it touches a.c too')
        self.assertEqual(self.chain_of(merge, merge, tip)['mergeOnly'], [], 'a published merge publishes nothing')
        self.write('a.c', 'base\npr\nmore\n')
        two = self.commit('edit after the merge', 'a.c')
        out = self.chain_of(two, one, tip)
        self.assertEqual((out['unpublished'], out['mergeOnly']), (['a.c'], []), 'an ordinary link touching the same path')
        self.assertEqual(self.chain_of(two, merge, tip)['mergeOnly'], [])

    def test_a_merge_that_changes_no_path_is_still_a_link(self):
        self.git('checkout', '-q', '-b', 'main')
        self.write('m.c', 'm\n')
        tip = self.commit('base moved', 'm.c')
        self.git('checkout', '-q', '-b', 'pr', self.base)
        self.git('merge', '-q', '--no-ff', '-s', 'ours', '-m', 'Merge the base, keeping ours', tip)
        merge = self.git('rev-parse', 'HEAD').strip()
        out = self.chain_of(merge, self.base, tip)
        self.assertEqual((out['commits'], out['paths'], out['refusal']), ([merge], [], ''))

    def test_a_merge_the_base_cannot_vouch_for_is_refused(self):
        one, tip, merge = self.base_merge(message='Merge the base\n\nClaude-Session: https://claude.ai/code/session_x')
        self.assertIn('commit message carries attribution', self.chain_refusal(self.base, merge, tip))
        self.git('checkout', '-q', '-b', 'other', self.base)
        self.write('o.c', 'o\n')
        other = self.commit('other', 'o.c')
        self.git('checkout', '-q', '--detach', one)
        self.git('merge', '-q', '--no-ff', '--no-edit', tip, other)
        self.assertIn('has 3 parents', self.chain_refusal(self.base, self.git('rev-parse', 'HEAD').strip(), tip))
        self.assertIn(f'not on the PR\'s base {self.base[:7]}', self.chain_refusal(self.base, merge, self.base),
                      'the merged commit is newer than the base given')

    def test_a_merge_link_needs_the_base_in_the_checkout_and_reports_git_failing(self):
        one, tip, merge = self.base_merge()
        code, out = self.run_script('chain', self.base, merge, '--published', one, '--base', 'e' * 40, '--tip', 'e' * 40)
        self.assertEqual(code, 2)
        self.assertEqual(out['error'], f"the PR's base {'e' * 40} is not in the checkout: fetch it")
        cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with self.assertRaisesRegex(commits.Unusable, 'merge-base --is-ancestor 1{40} .*: fatal: Not a valid commit name 1{40}'):
                commits.on_base('1' * 40, [tip])
        finally:
            os.chdir(cwd)

    def test_a_message_crediting_an_agent_is_refused(self):
        for line, said in (
                ('Co-Authored-By: Claude Sonnet 5 <noreply@anthropic.com>', 'Co-Authored-By: Claude Sonnet 5'),
                # A human co-author is still not this run's to claim.
                ('co-authored-by: Ha Thach <thach@tinyusb.org>', 'co-authored-by: Ha Thach'),
                ('Claude-Session: https://claude.ai/code/session_01BtCFFdnNVDJfQU8Y1umjeQ', 'Claude-Session:'),
                ('Codex-Session-Id: 0192', 'Codex-Session-Id: 0192'),
                ('Session-URL: https://example', 'Session-URL:'),
                ('🤖 Generated with [Claude Code](https://claude.com/claude-code)', '🤖 Generated with [Claude Code]'),
                ('Generated by Codex', 'Generated by Codex'),
                # \b is ASCII, as in the JavaScript it was ported from.
                ('Generated by Codex助手', 'Generated by Codex助手'),
                ('Generated with ChatGPT', 'Generated with ChatGPT'),
                ('Authored-by: Claude', 'Authored-by: Claude'),
                ('Written by an AI agent', 'Written by an AI agent'),
                ('https://claude.ai/code/session_01BtCFFdnNVDJfQU8Y1umjeQ', 'https://claude.ai/code/session_01BtCFFdnNVDJfQU8Y1umjeQ'),
                # A session link anywhere on a line, in any of its forms, a bare prefix included.
                ('See https://claude.ai/code/session_01Bt for the run.', 'See https://claude.ai/code/session_01Bt for the run.'),
                ('Run: [log](https://claude.ai/code/session_x)', 'Run: [log](https://claude.ai/code/session_x)'),
                ('mentions claude.ai/code/session_', 'mentions claude.ai/code/session_'),
                ('Thread https://chatgpt.com/c/abc', 'Thread https://chatgpt.com/c/abc'),
                ('Task https://chatgpt.com/codex/tasks/t', 'Task https://chatgpt.com/codex/tasks/t'),
                ('Shared https://chatgpt.com/share/abc', 'Shared https://chatgpt.com/share/abc')):
            self.git('reset', '-q', '--hard', self.base)
            self.write('b.c', line)
            sha = self.commit(f'Fix the finding\n\n{line}\n', 'b.c')
            self.assertIn(f'commit message carries attribution: {said}', self.chain_refusal(self.base, sha), line)
            self.assertIn(f'commit message carries attribution: {said}', self.refusal('head', '--parent', self.base, 'b.c'), line)

    def test_a_crlf_session_link_is_attribution_too(self):
        self.write('b.c', 'b\n')
        self.git('add', 'b.c')
        self.git('commit', '-q', '--cleanup=verbatim', '-m', 'Fix it\r\n\r\nhttps://claude.ai/code/session_abc\r\nMore.\r\n')
        sha = self.git('rev-parse', 'HEAD').strip()
        self.assertIn('carries attribution', self.chain_refusal(self.base, sha))
        self.assertIn('carries attribution', self.refusal('head', '--parent', self.base, 'b.c'))

    def test_the_first_offending_line_is_named_and_unicode_lookalikes_are_not_recognized(self):
        facts = sys.modules['facts']
        self.assertEqual(facts.attribution_in('Fix\n\nGenerated by Codex\nCo-Authored-By: x\n'), 'Generated by Codex')
        for text in ('Fix\n\nſession-url: x', 'Fix\n\nClaude-Seſsion: x', 'claude.aı/code/session_abc', 'Generated by GPTimer'):
            self.assertIsNone(facts.attribution_in(text), text)

    def test_a_message_that_talks_about_attribution_is_not_attribution(self):
        for message in (
                'Fix handling of claude.ai/code/ URLs in the reply script\n',
                'Session: reject expired tokens\n',
                'Fix the finding\n\nSigned-off-by: Ha Thach <thach@tinyusb.org>\n',
                'Refuse a commit generated with a session trailer\n\nThe audit reads the message back.\n',
                'Drop the Generated-with footer from PR bodies\n',
                'Generated by GPTimer\n\nWritten by an aide, generated by an aircraft simulator.\n'):
            self.git('reset', '-q', '--hard', self.base)
            self.write('b.c', message)
            sha = self.commit(message, 'b.c')
            self.assertEqual(self.chain_refusal(self.base, sha), '', message)

    @unittest.skipIf(os.name == 'nt', 'Windows file names are Unicode: none is not UTF-8')
    def test_a_name_that_is_not_utf8_is_an_error_not_a_lookalike(self):
        self.write('bad\ufffd.c', 'owned\n')
        (self.repo / b'bad\xff.c'.decode('utf-8', 'surrogateescape')).write_text('stray\n')
        self.commit('both', '.')
        code, out = self.run_script('head', '--parent', self.base, 'bad\ufffd.c')
        self.assertEqual(code, 2)
        self.assertIn('not UTF-8', out['error'])

    def test_commit_takes_exactly_its_paths_with_the_message_on_stdin(self):
        for f in ('-x.c', 'space name.c', 'other.c'):
            self.write(f, 'new\n')
        self.git('add', '--', 'other.c')
        code, out = self.run_script('commit', '-x.c', 'space name.c', stdin='Fix the thing\n\nWhy.\n')
        self.assertEqual((code, out['committed']), (0, True), out)
        self.assertEqual(sorted(self.git('show', '--name-only', '--format=', 'HEAD').split('\n')[:-1]), ['-x.c', 'space name.c'])
        self.assertEqual(self.git('log', '-1', '--format=%B'), 'Fix the thing\n\nWhy.\n\n')
        self.assertIn('A  other.c', self.git('status', '--porcelain'), 'what was staged beside it stays staged, uncommitted')

    def test_commit_takes_a_utf8_message_on_stdin_verbatim(self):
        # Windows once decoded it in the console code page and committed mojibake.
        message = 'Fix the naïve check — ✓ 修复\n\nWhy: “quoted”.\n'
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', 'a.c', stdin=message)
        self.assertEqual((code, out['committed']), (0, True), out)
        self.assertEqual(self.git('log', '-1', '--format=%B'), message + '\n')

    def test_commit_takes_its_message_from_the_file_agentrc_stdin_names_and_hands_hooks_no_agentrc_stdin(self):
        # A PowerShell relay has no `<`: the file stands in for stdin, read as bytes, and the hook never sees the name.
        message = 'Fix the naïve check — ✓\n\nWhy.\n'
        # outside the repository, in a directory this test alone owns
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        inputs = Path(tmp.name)
        msg = inputs / 'msg.in'
        msg.write_bytes(message.encode('utf-8'))
        seen = inputs / 'seen'
        self.hook(f'echo "${{AGENTRC_STDIN-unset}}" > "{seen.as_posix()}"')
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', 'a.c', stdin='ignored\n', env={**ENV, 'AGENTRC_STDIN': str(msg)})
        self.assertEqual((code, out['committed']), (0, True), out)
        self.assertEqual(self.git('log', '-1', '--format=%B'), message + '\n')
        if seen.exists():   # a hook runs where sh does
            self.assertEqual(seen.read_text().strip(), 'unset')
        self.write('a.c', 'again\n')
        code, out = self.run_script('commit', 'a.c', env={**ENV, 'AGENTRC_STDIN': str(inputs / 'missing.in')})
        self.assertEqual(code, 2)
        self.assertIn('AGENTRC_STDIN names is unreadable', out['error'])

    def test_attempt_reads_utf8_output_whatever_the_locale(self):
        code, out, err = sys.modules['facts'].attempt(sys.executable, '-c', "import sys; sys.stdout.buffer.write('é ✓ 修复'.encode())")
        self.assertEqual((code, out, err), (0, 'é ✓ 修复', ''))

    def test_attempt_sends_its_input_byte_for_byte_and_reads_newlines_as_text_mode_does(self):
        echo = "import sys; sys.stdout.buffer.write(repr(sys.stdin.buffer.read()).encode() + b'\\r\\n' + 'é'.encode())"
        code, out, _ = sys.modules['facts'].attempt(sys.executable, '-c', echo, input='a\nb ✓\n')
        self.assertEqual((code, out), (0, repr('a\nb ✓\n'.encode()) + '\né'), 'Windows text-mode stdin once wrote \\r\\n')

    def test_a_leading_bom_does_not_hide_an_attribution_subject(self):
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', 'a.c', stdin='﻿Co-Authored-By: Claude <x@y>\n\nFix\n')
        self.assertEqual((code, out['committed']), (0, True), out)
        self.assertEqual(self.git('log', '-1', '--format=%B'), 'Co-Authored-By: Claude <x@y>\n\nFix\n\n', 'the BOM is not committed')
        self.assertIn('carries attribution', self.refusal('head', '--parent', self.base, 'a.c'))

    def test_commit_refused_by_a_hook_is_not_committed(self):
        self.hook('echo "trailing whitespace fixed in a.c" >&2\nexit 1')
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', 'a.c', stdin='Fix\n')
        self.assertEqual((code, out['committed']), (0, False))
        self.assertIn('trailing whitespace', out['detail'])
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)

    def commit_skipping(self, *ids, env=ENV):
        """outcome() of a commit of a.c whose evidence covers the hooks ids."""
        self.write('a.c', 'changed\n')
        with mock.patch.dict(os.environ, env, clear=True), contextlib.chdir(self.repo), \
                mock.patch.object(commits, 'evidence_skip', return_value=list(ids)), \
                mock.patch.object(commits, 'stdin_bytes', return_value=b'Fix\n'):
            return commits.outcome(['a.c'], evidence='e')

    def test_the_hooks_evidence_covers_add_to_the_skip_the_commit_inherits(self):
        self.hook('test "$SKIP" = inherited,lint/py,host-broken')
        out = self.commit_skipping('lint/py', 'host-broken', env={**ENV, 'SKIP': 'inherited'})
        self.assertEqual(out['committed'], True, out)

    def test_evidence_of_an_id_skip_cannot_name_is_refused_before_staging(self):
        # pre-commit splits SKIP at commas and strips each id: these name no hook there, or others.
        for bad in ('', ' a', 'a ', 'a,b'):
            with self.subTest(bad):
                out = self.commit_skipping('ok', bad)
                self.assertEqual(out['committed'], False)
                self.assertIn(f'the hook evidence is refused: {bad!r} names no hook SKIP can skip', out['detail'])
                self.assertEqual(self.git('diff', '--cached', '--name-only'), '', 'nothing is staged')
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)

    @unittest.skipIf(os.name == 'nt', 'NTFS forbids : and * in a file name')
    def test_commit_reads_a_path_named_like_pathspec_magic_literally(self):
        self.write(':(top)*', 'odd\n')
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', ':(top)*', stdin='Fix\n')
        self.assertEqual((code, out['committed']), (0, True), out)
        self.assertEqual(self.git('show', '--name-only', '--format=', 'HEAD').split('\n')[:-1], [':(top)*'])
        self.assertIn(' M a.c', self.git('status', '--porcelain'))
        code, seen = self.run_script('head', '--parent', self.base, ':(top)*')
        self.assertEqual((code, seen['refusal'], len(seen['entries'])), (0, '', 1), 'the audit reads back the same one file')

    @unittest.skipIf(os.name == 'nt', 'NTFS forbids : and * in a file name')
    def test_the_commits_hooks_read_pathspec_magic_while_its_paths_stay_literal(self):
        # #415: a hook listing files with git's own magic matched nothing under the committer's GIT_LITERAL_PATHSPECS.
        self.hook('env | grep -q "^GIT_[A-Z]*_PATHSPECS=" && { echo "pathspec variable leaked" >&2; exit 1; }\n'
                  'test -n "$(git ls-files -- \':(glob)*.c\')" || { echo "glob matched nothing" >&2; exit 1; }')
        self.write(':(glob)*.c', 'odd\n')
        self.write('a.c', 'changed\n')
        self.write('b.c', 'staged\n')
        self.git('add', 'b.c')
        for env in (ENV, {**ENV, 'GIT_LITERAL_PATHSPECS': '1'}):
            with self.subTest(inherited=env is not ENV):
                self.write(':(glob)*.c', f'odd {len(env)}\n')
                code, out = self.run_script('commit', ':(glob)*.c', stdin='Fix\n', env=env)
                self.assertEqual((code, out['committed']), (0, True), out)
                self.assertEqual(self.git('show', '--name-only', '--format=', 'HEAD').split('\n')[:-1], [':(glob)*.c'],
                                 'that one file, never what its name would match')
                self.assertEqual(self.git('diff', '--cached', '--name-only').split(), ['b.c'], 'what was staged beside it stays staged')
                self.assertIn(' M a.c', self.git('status', '--porcelain'))

    def with_receipt(self, *paths):
        """commit's line on paths and what its receipt says."""
        receipt = self.repo / '.git' / 'made.json'
        self.addCleanup(receipt.unlink, missing_ok=True)
        code, out = self.run_script('commit', '--receipt', str(receipt), '--request', 'r', *paths, stdin='Fix\n')
        self.assertEqual(code, 0, out)
        code, back = self.run_script('receipt', str(receipt), '--request', 'r', '--parent', self.base, *paths)
        self.assertEqual((code, back.get('committed'), back.get('detail')), (0, out['committed'], out['detail']), back)
        return out

    def test_a_declared_path_neither_in_the_tree_nor_tracked_is_a_receipted_refusal_naming_it(self):
        # #643: git add's failure left no receipt, so a commit never made read as an uncertain publication.
        self.write('a.c', 'changed\n')
        self.write('new.c', 'new\n')
        out = self.with_receipt('a.c', 'new.c', 'tests/no.c')
        self.assertFalse(out['committed'])
        self.assertIn('neither in the tree nor tracked: tests/no.c', out['detail'])
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), self.base)
        self.assertEqual(self.git('status', '--porcelain'), ' M a.c\n?? new.c\n', 'nothing staged either')

    def test_a_failed_git_add_is_a_receipted_refusal_with_gits_error(self):
        self.write('.git/info/exclude', 'ignored.c\n')
        self.write('ignored.c', 'x\n')
        out = self.with_receipt('ignored.c')
        self.assertFalse(out['committed'])
        self.assertRegex(out['detail'], r'^nothing committed: git add: .*ignored\.c')

    def test_deletions_staged_or_not_and_new_files_are_committed(self):
        self.write('b.c', 'b\n')
        self.base = self.commit('two', 'b.c')
        (self.repo / 'a.c').unlink()
        self.git('rm', '-q', 'b.c')
        self.write('new.c', 'new\n')
        self.assertTrue(self.with_receipt('a.c', 'b.c', 'new.c')['committed'])
        self.assertEqual(self.git('show', '--no-renames', '--name-status', '--format=', 'HEAD').split(), ['D', 'a.c', 'D', 'b.c', 'A', 'new.c'])
        self.assertEqual(self.git('status', '--porcelain'), '')

    def test_a_hook_that_moves_head_and_fails_is_no_clean_refusal(self):
        self.hook('git commit -q --allow-empty -m nested --no-verify\nexit 1')
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', 'a.c', stdin='Fix\n')
        self.assertEqual(code, 2)
        self.assertIn('HEAD moved', out['error'])

    def test_a_blank_message_commits_and_stages_nothing(self):
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', 'a.c', stdin=' \n\n')
        self.assertEqual((code, out['committed']), (0, False))
        self.assertIn('blank', out['detail'])
        self.assertEqual(self.git('status', '--porcelain'), ' M a.c\n', 'nothing was staged')

    def test_hook_output_is_bounded_and_rid_of_escapes_and_control_characters(self):
        # #266: a long or escaped hook detail is what a relay mis-copies.
        self.hook('printf "\\033[31mFailed\\033[0m\\ttab\\a \\"q\\"\\n" >&2\nhead -c 4000 /dev/zero | tr "\\0" x >&2\nexit 1')
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', 'a.c', stdin='Fix\n')
        self.assertEqual((code, out['committed']), (0, False), out)
        self.assertEqual(len(out['detail']), commits.DETAIL_MAX)
        self.assertTrue(out['detail'].startswith('Failed tab  "q" / xxx'), out['detail'][:40])
        self.assertTrue(out['detail'].endswith('x…'))
        self.assertTrue(out['detail'].isprintable())

    def test_a_receipt_keeps_the_line_for_its_request_parent_and_scope_only(self):
        receipt = str(self.repo.parent / f'{self.repo.name}-commit#1-review.json')
        self.addCleanup(lambda: Path(receipt).unlink(missing_ok=True))
        self.write('a.c', 'changed\n')
        code, out = self.run_script('commit', '--receipt', receipt, '--request', 'commit#1-review', 'a.c', stdin='Fix\n')
        self.assertEqual((code, out['committed']), (0, True), out)
        sha = self.git('rev-parse', 'HEAD').strip()
        read = ['receipt', receipt, '--request', 'commit#1-review', '--parent', self.base, 'a.c']
        code, back = self.run_script(*read)
        self.assertEqual(code, 0, back)
        self.assertEqual({k: v for k, v in back.items() if k != 'seal'},
                         {'request': 'commit#1-review', 'parent': self.base, 'scope': ['a.c'], 'committed': True, 'detail': out['detail'], 'sha': sha})
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), sha, 'reading commits nothing')
        for i, want in ((3, 'another request'), (5, 'another parent'), (6, 'another scope')):
            argv = list(read)
            argv[i] = {3: 'commit#2-review', 5: sha, 6: 'b.c'}[i]
            code, stale = self.run_script(*argv)
            self.assertEqual(code, 2)
            self.assertIn(want, stale['error'])
        self.write('a.c', 'again\n')
        code, out = self.run_script('commit', '--receipt', receipt, '--request', 'commit#1-review', 'a.c', stdin='Fix\n')
        self.assertEqual(code, 2)
        self.assertIn('already exists', out['error'])
        self.assertEqual(self.git('rev-parse', 'HEAD').strip(), sha, 'a stale receipt stops the commit before it starts')
        saved = json.loads(Path(receipt).read_text(encoding='utf-8'))
        saved['line']['detail'] = 'edited'
        Path(receipt).write_text(json.dumps(saved), encoding='utf-8')
        self.assertIn('does not match its seal', self.run_script(*read)[1]['error'])
        Path(receipt).unlink()
        self.assertIn('no receipt at', self.run_script(*read)[1]['error'])

    def test_a_full_sha_is_exactly_forty_lowercase_hex(self):
        self.assertTrue(commits.FULL_SHA.match('a' * 40))
        for bad in ('a' * 40 + '\n', 'a' * 40 + ' ', 'a' * 39, 'a' * 41, 'A' * 40, '\n' + 'a' * 40):
            self.assertIsNone(commits.FULL_SHA.match(bad), repr(bad))

    def test_errors(self):
        chain = ['chain', self.base, self.base, '--published', self.base]
        tip = ['--tip', self.base]
        for argv, want in ((['chain', 'HEAD~1', 'HEAD', '--published', 'HEAD~1', '--base', self.base, *tip], 'not a full SHA'),
                           ([*chain[:4], 'not-a-sha', '--base', self.base, *tip], 'not a full SHA'), (['chain', self.base], 'usage'), (['chain', self.base, self.base], 'usage'),
                           (chain, 'usage'), ([*chain, '--base', 'HEAD', *tip], 'not a full SHA'),
                           ([*chain, '--base', self.base], 'usage'),
                           ([*chain, '--base', self.base, '--tip', 'HEAD'], 'not a full SHA'), ([*chain, '--base', self.base, '--tip'], 'usage'),
                           ([*chain, '--base', self.base, '--tip', ''], 'not a full SHA'),
                           ([*chain, '--base', self.base, '--tip', self.base + '\n'], 'not a full SHA'),
                           ([*chain, '--base', self.base, '--frob', self.base], 'usage'),
                           (['head'], 'usage'), (['head', 'a.c'], 'usage'), (['head', '--parent', 'HEAD', 'a.c'], 'not a full SHA'),
                           (['frob'], 'usage'), (['commit'], 'usage'),
                           (['commit', '--receipt', 'r', 'a.c'], 'usage'), (['commit', '--evidence=e'], 'usage'),
                           (['commit', '--evidence', 'e', '--evidence', 'f', 'a.c'], 'usage'),
                           (['chain', self.base, 'f' * 40, '--published', self.base, '--base', self.base, *tip], 'git rev-list')):
            code, out = self.run_script(*argv)
            self.assertEqual(code, 2, argv)
            self.assertIn(want, out['error'], argv)


if __name__ == '__main__':
    unittest.main()
