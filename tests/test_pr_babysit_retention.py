"""Tests for retention.py on temporary state and ledger directories, GitHub stubbed."""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors, remotes_checkout, tmpdir  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'pr-babysit' / 'scripts'))
import retention  # noqa: E402

DIGEST = '0123abcd'
OLD, NEW = 30, 1            # days, around --older-than 14
QUERY = re.compile(r'(p\d+):repository\(owner:"([^"]+)",name:"([^"]+)"\)\{pullRequest\(number:(\d+)\)')


def setUpModule():
    guard_survivors(__name__)


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tmpdir(self)
        self.states = self.dir / 'states'
        self.states.mkdir()
        self.clone = remotes_checkout(self, ('origin', 'https://github.com/O/r.git'))
        self.pulls, self.asked = {}, []
        for patch in (mock.patch.object(retention.launch_result, 'STATES', self.states),
                      mock.patch.object(retention, 'attempt', self.gh), mock.patch.dict(os.environ, git_env(), clear=True)):
            patch.start()
            self.addCleanup(patch.stop)

    def gh(self, *argv):
        """`gh api graphql` over self.pulls {number: (state, head branch)} of o/r: a PR it lacks fails the call beside
        the others' answers."""
        self.assertEqual(argv[:4], ('gh', 'api', 'graphql', '-f'))
        data = {}
        for alias, owner, name, number in QUERY.findall(argv[4]):
            self.asked.append(int(number))
            state, branch = self.pulls.get(int(number), (None, None))
            data[alias] = {'pullRequest': state and {'state': state, 'headRefName': branch}}
        missing = any(v['pullRequest'] is None for v in data.values())
        return (1, json.dumps({'data': data}), 'gh: Could not resolve') if missing else (0, json.dumps({'data': data}), '')

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.clone), *args], check=True, capture_output=True, env=git_env())

    def state(self, pr, days=OLD, checkout='.', pin=True, result=None, **state):
        """A kept state of PR pr, written days ago; result and state override the output's fields."""
        body = {'result': {'stateDigest': DIGEST, 'reason': 'yielded', 'state': {
            'digest': DIGEST, 'pin': {'prUrl': f'https://github.com/o/r/pull/{pr}'} if pin else None, 'pending': None, 'debt': [],
            'config': {'pr': pr, 'checkoutDir': checkout}, **state}, **(result or {})}, 'n': len(list(self.states.iterdir()))}
        raw = json.dumps(body).encode()
        return self.aged(self.states / f'{DIGEST}-{hashlib.sha256(raw).hexdigest()[:16]}.json', raw, days)

    def ledger(self, pr, days=OLD, status='posted', **review):
        body = {'v': retention.ledger.VERSION, 'repo': 'o/r', 'pr': pr, 'reviews': [
            {'head': 'a' * 40, 'status': status, 'findings': [], 'draft': {}, **review}]}
        path = self.clone / '.git' / 'agentrc' / 'pr-review' / 'o__r' / f'{pr}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        return self.aged(path, json.dumps(body).encode(), days)

    def aged(self, path, raw, days):
        path.write_bytes(raw)
        then = time.time() - days * retention.DAY
        os.utime(path, (then, then))
        return path

    def run_it(self, *argv, clone=True):
        """(exit code, {path: (verdict, why)}, the JSON line)"""
        out = io.StringIO()
        with redirect_stdout(out):
            rc = retention.report(retention.collect, ['--older-than', '14', *(['--checkout', str(self.clone)] if clone else []), *argv])
        *lines, last = out.getvalue().splitlines()
        rows = [re.fullmatch(r'(\w+) +\d+ B +-?\d+ d  \S+  (.*?\.\w+): (.*)', line).groups() for line in lines]
        return rc, {Path(path): (verdict, why) for verdict, path, why in rows}, json.loads(last)

    def test_only_an_old_closed_and_unreferenced_state_goes_and_only_with_apply(self):
        self.pulls = {n: ('MERGED', f'topic-{n}') for n in range(1, 20)} | {2: ('OPEN', 'topic-2'), 4: ('CLOSED', 'topic-4')}
        del self.pulls[3]
        here = tmpdir(self)
        stray = self.aged(self.states / f'{DIGEST}-{"0" * 16}.json', b'{}', OLD)
        torn = self.states / f'{DIGEST}-{hashlib.sha256(b"{").hexdigest()[:16]}.json'
        gone = [self.state(1), self.state(1, days=40), self.state(4), self.state(5, checkout=str(here / 'gone'))]
        kept = {self.state(2): 'its PR is OPEN',
                self.state(3): 'its PR state is unread: gh: Could not resolve',
                self.state(6, days=NEW): 'not older than 14 days',
                self.state(6): 'another record of its PR is not older than 14 days',
                self.state(7, checkout=str(here)): f'its checkout {here} still exists',
                self.state(8, pending={'sha': 'x'}): 'holds an unpublished candidate',
                self.state(9, debt=[[1, {}]], result={'handoffs': [{}]}): 'holds comment debt, handoffs',
                self.state(10, result={'held': [{}]}): 'holds held findings',
                self.state(11, result={'humanWaiting': [{}]}): "holds people's comments waiting",
                self.state(12, pin=False): 'unclassified: its launch stopped before it pinned a PR',
                self.state(13, result={'stateDigest': 'f' * 8}): 'unclassified: its state has another digest than its name',
                stray: 'unclassified: not a copy launch_result.py named by its content',
                self.aged(torn, b'{', OLD): 'unclassified: no launch state (JSONDecodeError'}
        rc, rows, totals = self.run_it()
        self.assertEqual((rc, set(rows)), (0, {*gone, *kept}))
        for path in gone:
            self.assertEqual(rows[path][0], 'removable', rows[path])
        for path, why in kept.items():
            self.assertEqual((rows[path][0], rows[path][1][:len(why)]), ('stays', why))
        self.assertEqual(totals['states']['removable'], {'files': 4, 'bytes': sum(p.stat().st_size for p in gone)})
        self.assertTrue(all(p.exists() for p in (*gone, *kept)), 'a listing deletes nothing')
        self.assertEqual(sorted(set(self.asked)), [1, 2, 3, 4, 5, 7], 'GitHub is asked only about what may go')
        rc, rows, totals = self.run_it('--apply')
        self.assertEqual((rc, {p for p, (verdict, _) in rows.items() if verdict == 'removed'}), (0, set(gone)))
        self.assertEqual((totals['states']['removed']['files'], set(self.states.iterdir())), (4, set(kept)))

    def test_a_pr_whose_branch_a_worktree_still_has_out_stays(self):
        self.pulls = {n: ('MERGED', f'topic-{n}') for n in range(1, 5)}
        self.git('commit', '-q', '--allow-empty', '-m', 'c')
        trees = tmpdir(self)
        self.git('worktree', 'add', '-q', '-b', 'topic-1', str(trees / 'one'))
        self.git('worktree', 'add', '-q', '-b', 'local', str(trees / 'two'))
        self.git('config', 'branch.local.remote', 'origin')
        self.git('config', 'branch.local.merge', 'refs/heads/topic-2')
        self.git('worktree', 'add', '-q', '-b', 'pr-review-3', str(trees / 'three'))
        self.git('branch', 'topic-4')           # a branch alone runs nothing
        paths = [self.state(n) for n in range(1, 5)]
        rows = self.run_it()[1]
        self.assertEqual([rows[p][0] for p in paths], ['stays'] * 3 + ['removable'])
        for path, name in zip(paths, ('topic-1', 'topic-2', 'pr-review-3')):
            self.assertIn(f'{name} is still checked out in ', rows[path][1])

    def test_a_detached_worktree_keeps_every_record_of_its_repository(self):
        """A detached HEAD names no branch, so nothing says whose task the worktree is."""
        self.pulls = {1: ('CLOSED', 'topic-1')}
        self.git('commit', '-q', '--allow-empty', '-m', 'c')
        tree = tmpdir(self) / 'task'
        self.git('worktree', 'add', '-q', '--detach', str(tree))
        paths = [self.state(1), self.state(1, checkout=str(self.dir / 'gone')), self.ledger(1)]
        rows = self.run_it('--ledgers', '--apply')[1]
        why = f'uncertain: the worktree {tree.as_posix()} is detached, so its task is unknown'
        self.assertEqual([rows[p] for p in paths], [('stays', why)] * 3)
        self.assertTrue(all(p.exists() for p in paths))
        self.git('worktree', 'remove', str(tree))
        self.assertEqual([self.run_it('--ledgers')[1][p][0] for p in paths], ['removable'] * 3)

    def test_a_state_stays_without_a_checkout_of_its_repository(self):
        self.pulls = {1: ('MERGED', 'topic'), 2: ('MERGED', 'topic')}
        paths = [self.state(1), self.state(2, checkout=str(self.dir / 'gone'))]
        rows = self.run_it(clone=False)[1]
        why = 'uncertain: no --checkout of o/r to look for a worktree of the PR in'
        self.assertEqual([rows[p] for p in paths], [('stays', why)] * 2)

    def test_ledgers_are_listed_only_when_asked_and_one_with_anything_pending_stays(self):
        self.pulls = {n: ('MERGED', f'topic-{n}') for n in range(1, 12)}
        answer = {'id': 'F1', 'status': 'upheld', 'disputes': [{'answer': {'digest': 'd'}, 'judgedHead': 'a' * 40}]}

        def marks(*made):
            # (thread, state, why), in the order a publication made them
            return {'receipts': {'resolved': [{'findingId': f'F{t}', 'commentId': t, 'state': state, 'error': why, 'seq': n}
                                              for n, (t, state, why) in enumerate(made)]}}

        def note(resolve):
            return {'findingId': 'F1', 'commentId': 5, 'state': 'published', 'resolve': resolve}
        settled = marks((1, 'resolved', None), (2, 'deferred', 'moved'), (3, 'held', 'reopened after it was resolved'),
                        (4, 'observed', None), (5, 'sent', None), (5, 'resolved', None))
        sent = marks((1, 'sent', None), (1, 'held', 'resolve unconfirmed'))
        done = self.ledger(1, repairs=[note(s) for s in (None, 'resolved', 'deferred', 'observed')], **settled)
        kept = {self.ledger(9, **marks((1, 'sent', None))): 'holds an unconfirmed resolve',
                self.ledger(11, answerPublications=[{'head': 'a' * 40, 'status': 'posted', 'draft': {}, **sent}]):
                    'holds an unconfirmed resolve',
                self.ledger(10, repairs=[note('sent')]): 'holds an unconfirmed resolve',
                self.ledger(2, status='pending'): 'holds an unsettled review',
                self.ledger(3, findings=[answer]): 'holds an unpublished answer',
                self.ledger(4, draft={'resolves': [{'findingId': 'F1', 'commentId': 5}]}): 'holds a resolve left to send',
                self.ledger(5, repairs=[{'findingId': 'F1', 'commentId': 5, 'state': 'sent'}]):
                    'holds an unconfirmed repair note',
                self.ledger(6, days=NEW): 'not older than 14 days',
                self.aged(done.with_name('7.json'), b'{"v": 1}', OLD): 'unclassified: ledger ',
                self.aged(done.with_name('8.json'), b'{', OLD): 'unclassified: ledger '}
        rc, rows, totals = self.run_it('--apply')
        self.assertEqual((rc, rows, totals), (0, {}, {'states': {}}))
        rc, rows, _ = self.run_it('--ledgers', '--apply')
        self.assertEqual((rc, set(rows), rows[done][0]), (0, {done, *kept}, 'removed'))
        for path, why in kept.items():
            self.assertEqual((rows[path][0], rows[path][1][:len(why)]), ('stays', why))
        self.assertEqual(({p for p in kept if p.exists()}, done.exists()), (set(kept), False))

    def test_a_recent_ledger_keeps_its_prs_state_listed_or_not(self):
        self.pulls = {n: ('MERGED', f'topic-{n}') for n in (1, 2)}
        kept, going = self.state(1), self.state(2)
        ledgers = [self.ledger(1, days=NEW), self.ledger(2)]
        rc, rows, totals = self.run_it('--apply')
        self.assertEqual((rc, set(rows), set(totals)), (0, {kept, going}, {'states'}))
        self.assertEqual(rows[kept], ('stays', 'another record of its PR is not older than 14 days'))
        self.assertEqual((rows[going][0], self.asked), ('removed', [2]))
        self.assertTrue(all(p.exists() for p in (kept, *ledgers)))
        self.assertEqual(self.run_it('--ledgers')[1][kept], rows[kept])

    def test_a_record_changed_since_the_listing_or_in_use_stays(self):
        self.pulls = {n: ('MERGED', f'topic-{n}') for n in range(1, 5)}
        rewritten, going, saved, held = self.state(1), self.state(2), self.ledger(3), self.ledger(4)
        judge = retention.judge

        def judged(*args):
            judge(*args)
            rewritten.write_bytes(rewritten.read_bytes())       # launch_result.py keeping the same bytes anew
            saved.write_text(saved.read_text() + '\n')
        with mock.patch.object(retention, 'judge', judged), mock.patch.object(retention, 'LOCK_WAIT', 0), \
                retention.locked(held):
            rc, rows, totals = self.run_it('--ledgers', '--apply')
        self.assertEqual((rc, rows[going][0], going.exists()), (0, 'removed', False))
        for path in (rewritten, saved):
            self.assertEqual((rows[path], path.exists()), (('stays', 'not removed: changed since it was listed'), True))
        self.assertIn('stayed held by another process', rows[held][1])
        self.assertTrue(held.exists())
        self.assertEqual({v: n['files'] for v, n in totals['ledgers'].items()}, {'stays': 2})

    def test_an_argument_it_cannot_use_deletes_nothing(self):
        self.pulls = {1: ('MERGED', 'topic')}
        path = self.state(1)
        plain = remotes_checkout(self)
        for argv, why in ((['--apply'], '--older-than'), (['--older-than', '0', '--apply'], 'at least 1'),
                          (['--older-than', '14', '--ledgers', '--apply'], '--ledgers needs --checkout'),
                          (['--older-than', '14', '--checkout', str(plain), '--apply'], 'no remote names a github.com')):
            with self.subTest(why):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = retention.report(retention.collect, argv)
                self.assertEqual(rc, 2)
                self.assertIn(why, json.loads(out.getvalue())['error'])
        self.assertTrue(path.exists())


if __name__ == '__main__':
    unittest.main()
