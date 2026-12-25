"""Tests for pr-review's scripts: real git in temporary repositories, a fake GitHub behind gh."""
import contextlib
import copy
import errno
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'skills' / 'pr-review' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(ROOT / 'skills' / 'pr-babysit' / 'scripts'))

import ci_approval  # noqa: E402
import facts  # noqa: E402
import harvest  # noqa: E402
import ledger  # noqa: E402
import post  # noqa: E402
import prepare  # noqa: E402
import result  # noqa: E402
import threads  # noqa: E402
sys.path.insert(0, str(ROOT / 'lib'))
import gh_reads as lib_gh_reads  # noqa: E402  gh_reads() below is the tests' own oracle
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors, make_stub, remotes_checkout, tmpdir  # noqa: E402

REPO, PR, ME = 'o/r', 7, 'reviewer'
REAL_RUN = facts.run


def sh(cwd, *argv):
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True, env=git_env()).stdout.strip()


# GitHub's own refusals of a review POST, answered before it creates anything.
REFUSALS = {'refused': 'gh: API rate limit exceeded for user ID 1. (HTTP 403)',
            'invalid': 'gh: Validation Failed: {"resource":"PullRequestReview","code":"custom"} (HTTP 422)',
            'secondary': 'gh: You have exceeded a secondary rate limit. (HTTP 429)'}


def setUpModule():
    guard_survivors(__name__)


# gh 2.103.3's rewrite of a response's JSON text, as seen: the body text `\u001b` (#461) reads back `\^[`, and `\u001c`
# reads back `\^\`, so gh turns a sent `\u001cu001b` into `\^\u001b`.
GH_REWRITES = {'b': r'\\^[', 'c': r'\\^\\'}


def gh_reads(text):
    """A gh response as gh returns it: one pass, as gh streams it, so what a rewrite writes is not rewritten again."""
    return re.sub(r'\\\\u001([bc])', lambda m: GH_REWRITES[m.group(1)], text)


class FakeGitHub:
    def __init__(self):
        self.head = None
        self.state = 'OPEN'
        self.checks = []
        self.checks_code = 0
        self.run_pages = [[]]  # the head's Actions runs, a list per page; a str fails the read with it
        self.reviews = {}
        self.review_comments = {}
        self.inline = []
        self.issue = []
        self.threads = []
        self.posts = []
        self.post_fails = False
        self.list_fails = False
        self.comments_fail = False
        self.readback_state = None
        self.readback_body = None
        self.next_id = 500
        self.deleted = set()
        self.mutations = []
        self.reply_fails = None
        self.submits = []
        self.submit_fails = False
        self.notes = []
        self.note_fails = None
        self.clock = 0
        self.maintainer_can_modify = True
        self.perms = {}  # repo: this account's permissions, or a str for gh's error

    def tick(self):
        self.clock += 1
        return f'{self.clock:06d}'

    def publish(self, rid):
        """A submitted review's comments turn public: each root opens a thread, each reply joins its root's."""
        for c in self.review_comments[rid]:
            self.inline.append({**c, 'user': {'login': ME}, 'pull_request_review_id': rid, 'created_at': self.tick()})
            root = c.get('in_reply_to_id')
            if root is None:
                self.threads.append({'id': f"T{c['id']}", 'isResolved': False, 'isOutdated': False,
                                     'comments': {'nodes': [{'databaseId': c['id']}]}})
            else:
                t = next(t for t in self.threads if t['comments']['nodes'][0]['databaseId'] == root)
                t['comments']['nodes'].append({'databaseId': c['id']})

    def submit(self, rid, event='COMMENT', delete=(), edit=None):
        self.review_comments[rid] = [{**c, 'body': (edit or {}).get(c['id'], c['body']), 'line': c.get('drafted_line', c['line'])}
                                     for c in self.review_comments[rid] if c['id'] not in delete]
        self.reviews[rid]['state'] = post.STATE[event]
        self.publish(rid)

    def delete(self, rid):
        self.deleted.add(rid)
        del self.reviews[rid]

    def graphql(self, argv):
        f = dict(argv[i + 1].split('=', 1) for i in range(len(argv) - 1) if argv[i] in ('-f', '-F'))
        if 'addPullRequestReviewThreadReply' in f['query']:
            self.mutations.append(f)
            rid = next(r['id'] for r in self.reviews.values() if r.get('node_id') == f['r'])
            root = next(t['comments']['nodes'][0]['databaseId'] for t in self.threads if t['id'] == f['t'])
            cid = self.next_id = self.next_id + 1
            if self.reply_fails == 'errors':
                return 0, json.dumps({'data': {'addPullRequestReviewThreadReply': None}, 'errors': [{'message': 'thread is outdated'}]})
            if self.reply_fails != 'refused':
                self.review_comments[rid].append({'id': cid, 'in_reply_to_id': root, 'path': 'src/core/a.c', 'line': None, 'body': f['b']})
            if self.reply_fails:
                return 1, '', 'HTTP 502'
            return 0, json.dumps({'data': {'addPullRequestReviewThreadReply': {'comment': {'databaseId': cid}}}})
        if 'resolveReviewThread' in f['query']:
            self.mutations.append(f)
            t = next(t for t in self.threads if t['id'] == f['t'])
            t['isResolved'] = True
            return 0, json.dumps({'data': {'resolveReviewThread': {'thread': {'isResolved': True}}}})
        if 'node(id:' in f['query']:
            t = next((t for t in self.threads if t['id'] == f['t']), None)
            if t is None:
                # GitHub's answer for an id that names nothing, a thread deleted with its comments included.
                return 0, json.dumps({'data': {'node': None}, 'errors': [{'message': f"Could not resolve to a node with the global id of '{f['t']}'"}]})
            body = {c['id']: c['body'] for c in self.inline}
            nodes = [{**c, 'body': body.get(c['databaseId'])} for c in t['comments']['nodes']]
            return 0, json.dumps({'data': {'node': {**t, 'comments': {'nodes': nodes},
                                                    'pullRequest': {'headRefOid': self.head, 'state': self.state}}}})
        return 0, json.dumps({'data': {'repository': {'pullRequest': {'reviewThreads': {
            'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': self.threads}}}}})

    def gh(self, argv, stdin=None):
        if argv[:2] == ['pr', 'view']:
            fields = argv[argv.index('--json') + 1]
            if fields == 'headRefOid':
                return 0, json.dumps({'headRefOid': self.head})
            if fields == 'headRefOid,state':
                return 0, json.dumps({'headRefOid': self.head, 'state': self.state})
            return 0, json.dumps({'number': PR, 'url': f'https://github.com/{REPO}/pull/{PR}', 'title': 't',
                                  'state': 'OPEN', 'author': {'login': 'contrib'}, 'headRefOid': self.head,
                                  'headRefName': 'feature', 'headRepository': {'name': 'r'},
                                  'headRepositoryOwner': {'login': 'contrib'}, 'isCrossRepository': True,
                                  'maintainerCanModify': self.maintainer_can_modify, 'baseRefName': 'main'})
        if argv[:2] == ['pr', 'checks']:
            return self.checks_code, json.dumps(self.checks) if self.checks else ''
        if argv[:2] == ['api', 'user']:
            return 0, json.dumps({'login': ME})
        if argv[:2] == ['api', 'graphql']:
            return self.graphql(argv)
        if argv[0] == 'api' and '--method' in argv and argv[argv.index('--method') + 2].endswith('/events'):
            rid = int(argv[argv.index('--method') + 2].split('/')[-2])
            event = json.loads(stdin)['event']
            self.submits.append((rid, event))
            if self.submit_fails is True:
                return 1, '', 'HTTP 502'
            self.submit(rid, event)
            if self.submit_fails == 'lost':
                return 1, '', 'HTTP 502'
            return 0, json.dumps({'id': rid, 'state': post.STATE[event]})
        if argv[0] == 'api' and '--method' in argv and argv[argv.index('--method') + 2].endswith('/replies'):
            # A standalone reply: public at once, on its root's thread.
            root = int(argv[argv.index('--method') + 2].split('/')[-2])
            self.notes.append((root, json.loads(stdin)['body']))
            if self.note_fails is True:
                return 1, '', 'HTTP 502'
            cid = self.next_id = self.next_id + 1
            self.inline.append({'id': cid, 'in_reply_to_id': root, 'body': json.loads(stdin)['body'], 'user': {'login': ME},
                                'created_at': self.tick()})
            next(t for t in self.threads if t['comments']['nodes'][0]['databaseId'] == root)['comments']['nodes'].append({'databaseId': cid})
            if self.note_fails == 'lost':
                return 1, '', 'HTTP 502'
            return 0, json.dumps({'id': cid})
        if argv[0] == 'api' and '--method' in argv:
            self.posts.append(json.loads(stdin))
            if self.post_fails is True:
                return 1, '', 'HTTP 502'
            if self.post_fails in REFUSALS:
                return 1, '', REFUSALS[self.post_fails]
            if self.post_fails == 'proxy':
                return 1, '', 'gh: Forbidden (HTTP 403)'
            rid = self.next_id = self.next_id + 1
            body = json.loads(stdin)
            state = post.STATE[body.get('event')]
            self.reviews[rid] = {'id': rid, 'node_id': f'PRR_{rid}', 'body': body['body'], 'state': state, 'user': {'login': ME}}
            # A pending review's comments have no line until it is submitted, as on GitHub.
            self.review_comments[rid] = [{'id': rid * 10 + i, 'path': c['path'], 'line': c['line'] if body.get('event') else None,
                                          'drafted_line': c['line'], 'body': c['body']} for i, c in enumerate(body['comments'])]
            if body.get('event'):
                self.publish(rid)
            if self.post_fails == 'lost':
                return 1, '', 'HTTP 502'
            if self.post_fails == 'created-twice-refused':
                self.reviews[rid + 1] = {**self.reviews[rid], 'id': rid + 1, 'node_id': f'PRR_{rid + 1}'}
                self.next_id += 1
            if self.post_fails in ('created-refused', 'created-twice-refused'):
                return 1, '', REFUSALS['refused']
            return 0, json.dumps({'id': rid, 'node_id': f'PRR_{rid}'})
        if argv[0] == 'api':
            path = next(a for a in argv[1:] if a.startswith('repos/')).split('?')[0]
            page = lambda xs: [list(xs)]  # noqa: E731 - --paginate --slurp shape
            if path == f'repos/{REPO}/actions/runs':
                if isinstance(self.run_pages, str):
                    return 1, '', self.run_pages
                query = next(a for a in argv if a.startswith('repos/')).split('?')[1]
                assert query.startswith(f'head_sha={self.head}&event=pull_request&status=action_required&') and '--paginate' in argv, argv
                # GitHub's own filter: the pull_request runs concluded action_required.
                pages = [[r for r in rs if r.get('event') == 'pull_request' and r.get('conclusion') == 'action_required'] for rs in self.run_pages]
                return 0, json.dumps([{'total_count': sum(map(len, pages)), 'workflow_runs': rs} for rs in pages])
            if path.count('/') == 2 and '--jq' in argv and argv[argv.index('--jq') + 1] == '.permissions':
                got = self.perms.get(path[len('repos/'):])
                return (1, '', got) if isinstance(got, str) else (0, json.dumps(got))
            m = re.fullmatch(rf'repos/{REPO}/pulls/{PR}/reviews/(\d+)/comments', path)
            if m:
                return 0, json.dumps(page(self.review_comments.get(int(m.group(1)), [])))
            m = re.fullmatch(rf'repos/{REPO}/pulls/{PR}/reviews/(\d+)', path)
            if m and int(m.group(1)) in self.deleted:
                return 1, '', 'gh: Not Found (HTTP 404)'
            if m:
                r = dict(self.reviews[int(m.group(1))])
                if self.readback_state:
                    r['state'] = self.readback_state
                if self.readback_body:
                    r['body'] += self.readback_body
                return 0, json.dumps(r)
            if path == f'repos/{REPO}/pulls/{PR}/reviews':
                if self.list_fails and self.posts:
                    return 1, '', 'HTTP 502'
                return 0, json.dumps(page(self.reviews.values()))
            if path == f'repos/{REPO}/pulls/{PR}/comments':
                if self.comments_fail:
                    return 1, '', 'gh: Bad Gateway (HTTP 502)'
                return 0, json.dumps(page(self.inline))
            if path == f'repos/{REPO}/issues/{PR}/comments':
                return 0, json.dumps(page(self.issue))
        return 1, '', f'unexpected gh {argv}'


class Case(unittest.TestCase):
    """A bare 'remote' at .../o/r.git with main and refs/pull/7/head, and a clone of it."""

    def setUp(self):
        # Undone by cleanups, which run last-in first-out per setUp call: a test that calls setUp again for each subtest
        # leaves each clone before its directory is removed, and stops each env patch it started. The removal handles
        # git's read-only objects and fails the test if it fails, where `rm -rf` in tearDown removed only the last
        # setUp's directory, silently, and left the others (and any fsmonitor daemon watching them) behind.
        self.tmp = tmpdir(self)
        self.remote = self.tmp / 'o' / 'r.git'
        self.remote.parent.mkdir()
        sh(self.tmp, 'git', 'init', '--quiet', '--bare', '-b', 'main', str(self.remote))
        self.work = self.tmp / 'work'
        sh(self.tmp, 'git', 'clone', '--quiet', self.remote.as_posix(), str(self.work))
        for k, v in (('user.name', 't'), ('user.email', 't@t'), ('commit.gpgsign', 'false')):
            sh(self.work, 'git', 'config', k, v)
        self.env = mock.patch.dict(os.environ, {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'commit.gpgsign', 'GIT_CONFIG_VALUE_0': 'false'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.commit('src/core/a.c', 'int a;\n' * 20, 'base')
        sh(self.work, 'git', 'push', '--quiet', 'origin', 'HEAD:main')
        self.base = sh(self.work, 'git', 'rev-parse', 'HEAD')
        self.clone = self.tmp / 'clone'
        sh(self.tmp, 'git', 'clone', '--quiet', self.remote.as_posix(), str(self.clone))
        self.gh = FakeGitHub()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.clone)

    def commit(self, path, text, msg):
        f = self.work / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        sh(self.work, 'git', 'add', path)
        sh(self.work, 'git', 'commit', '--quiet', '-m', msg)
        return sh(self.work, 'git', 'rev-parse', 'HEAD')

    def push_pr(self, force=False):
        sh(self.work, 'git', 'push', '--quiet', *(['--force'] if force else []), 'origin', f'HEAD:refs/pull/{PR}/head')
        self.gh.head = sh(self.work, 'git', 'rev-parse', 'HEAD')
        return self.gh.head

    def fake_run(self, *argv, ok=(0,)):
        if argv[0] != 'gh':
            return REAL_RUN(*argv, ok=ok)
        code, out, *err = self.gh.gh(list(argv[1:]))
        if code not in ok:
            raise facts.Unusable(f"{' '.join(argv)}: {err[0] if err else ''}")
        return code, gh_reads(out)

    def fake_attempt(self, *argv, input=None):
        code, out, *err = self.gh.gh(list(argv[1:]), stdin=input)
        return code, gh_reads(out), err[0] if err else ''

    def call(self, module, argv):
        patches = [mock.patch.object(m, 'run', self.fake_run) for m in (facts, harvest, prepare)]
        patches.append(mock.patch.object(post, 'attempt', self.fake_attempt))
        for p in patches:
            p.start()
        try:
            return module.collect(argv)
        finally:
            for p in patches:
                p.stop()

    def prepare(self, *extra, hold=False):
        """A launch's prepare; unless `hold`, the launch then ends and releases the lock it took, as SKILL.md's step 8 does."""
        got = self.call(prepare, ['--pr', str(PR), '--repo', REPO, *extra])
        if not hold and got['lock']['state'] == 'taken':
            self.call(prepare, ['--release', '--pr', str(PR), '--repo', REPO, '--token', got['lock']['token']])
        return got

    def save(self, out, reason=None):
        f = self.tmp / 'out.json'
        f.write_text(json.dumps({'result': out}))
        return self.call(ledger, ['save', '--pr', str(PR), '--repo', REPO, '--output', str(f), *(['--reason', reason] if reason else [])])

    def mark_posted(self, p, status='posted'):
        led = json.loads(Path(p['ledger']).read_text())
        led['reviews'][-1]['status'] = status
        Path(p['ledger']).write_text(json.dumps(led))

    def result_for(self, p, **over):
        r = {'status': 'reviewed', 'pr': PR, 'head': p['head'], 'mergeBase': p['mergeBase'], 'mode': p['mode'],
             'verdict': {'event': 'COMMENT', 'reasons': ['one open finding']},
             'findings': [{'file': 'src/core/a.c', 'line': 21, 'why': 'b is never initialised', 'severity': 'high',
                           'dimension': 'correctness', 'status': 'open'}],
             'claims': [], 'coverage': {'dropped': [], 'unverified': [], 'unjudged': []}, 'ci': {'state': 'green'},
             'hil': None,
             'draft': {'event': 'COMMENT', 'body': 'Summary.',
                       'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'b is never initialised', 'finding': 0},
                                    {'path': 'src/core/a.c', 'line': 1, 'body': 'far from the diff', 'finding': 0}],
                       'replies': []}}
        r.update(over)
        return r



class CallerGitLocation(unittest.TestCase):
    def test_a_caller_exporting_git_dir_keeps_its_repository_untouched(self):
        """A run with GIT_DIR, GIT_WORK_TREE and GIT_INDEX_FILE exported, as a hook or a validator exports them, commits
        and configures only the fixture's repositories (#337)."""
        sentinel = tmpdir(self)
        sh(sentinel, 'git', 'init', '--quiet', '-b', 'main')
        sh(sentinel, 'git', 'commit', '--quiet', '--allow-empty', '-m', 'sentinel')
        state = lambda: (sh(sentinel, 'git', 'for-each-ref'), (sentinel / '.git' / 'config').read_bytes(),
                         sorted(p.name for p in (sentinel / '.git').iterdir()))
        before = state()
        env = {**os.environ, 'GIT_DIR': str(sentinel / '.git'), 'GIT_WORK_TREE': str(sentinel),
               'GIT_INDEX_FILE': str(sentinel / '.git' / 'index')}
        done = subprocess.run([sys.executable, '-m', 'unittest',
                               'test_pr_review.Ledger.test_save_refuses_a_word_off_the_scale_before_anything_is_stored'],
                              cwd=Path(__file__).parent, env=env, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertEqual(state(), before)


class Prepare(Case):
    def test_first_review_is_full_with_groups_tooling_and_a_worktree_on_its_branch(self):
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b;\n', 'b')
        self.commit('tools/gen.py', 'print(1)\n', 'tool')
        head = self.push_pr()
        p = self.prepare()
        self.assertEqual((p['mode'], p['head'], p['mergeBase'], p['scopeBase']), ('full', head, self.base, self.base))
        self.assertEqual(p['groups'], ['src/core', 'tools'])
        self.assertEqual(p['tooling'], ['tools/gen.py'])
        self.assertEqual(p['ci']['state'], 'unobserved')
        self.assertEqual(sh(p['worktree'], 'git', 'rev-parse', 'HEAD'), head)
        self.assertEqual(sh(p['worktree'], 'git', 'branch', '--show-current'), f'pr-review-{PR}')
        self.assertEqual(json.loads(Path(p['facts']).read_text())['changed'], ['src/core/a.c', 'tools/gen.py'])
        self.assertEqual(Path(p['changedFile']).read_text(), 'src/core/a.c\ntools/gen.py\n')
        self.assertTrue(p['ledger'].endswith(f'.git/agentrc/pr-review/o__r/{PR}.json'))

    def test_a_fast_forward_push_is_incremental_over_the_new_commits_only(self):
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b;\n', 'b')
        self.push_pr()
        p = self.prepare()
        self.save(self.result_for(p))
        self.commit('src/usb/b.c', 'int c;\n', 'c')
        head = self.push_pr()
        self.assertEqual(self.prepare()['mode'], 'full', 'a draft never posted is no base')
        self.mark_posted(p, 'uncertain')
        with self.assertRaisesRegex(facts.Unusable, 'may have landed unseen: reconcile it first'):
            self.prepare()
        self.mark_posted(p)
        q = self.prepare()
        self.assertEqual((q['mode'], q['scopeBase'], q['priorHead']), ('incremental', p['head'], p['head']))
        self.assertEqual(q['groups'], ['src/usb'])
        self.assertEqual(sh(q['worktree'], 'git', 'rev-parse', 'HEAD'), head)

    def test_a_force_push_or_an_unchanged_head_picks_full_or_same(self):
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b;\n', 'b')
        self.push_pr()
        p = self.prepare()
        self.save(self.result_for(p))
        with self.assertRaisesRegex(facts.Unusable, 'pending draft .* post or reconcile it first'):
            self.prepare()
        self.mark_posted(p)
        self.assertEqual(self.prepare()['mode'], 'same')
        sh(self.work, 'git', 'commit', '--quiet', '--amend', '-m', 'b again')
        self.push_pr(force=True)
        q = self.prepare()
        self.assertEqual((q['mode'], q['scopeBase']), ('full', self.base))
        self.assertEqual(self.prepare('--full')['mode'], 'full')

    def test_a_dirty_or_foreign_worktree_is_refused_never_reset(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        p = self.prepare()
        Path(p['worktree'], 'src/core/a.c').write_text('local edit\n')
        with self.assertRaisesRegex(facts.Unusable, 'uncommitted changes'):
            self.prepare()
        sh(p['worktree'], 'git', 'checkout', '--', '.')
        Path(p['worktree'], 'x').write_text('x')
        sh(p['worktree'], 'git', 'add', 'x')
        sh(p['worktree'], 'git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '--quiet', '-m', 'local')
        with self.assertRaisesRegex(facts.Unusable, 'not a head this script pinned'):
            self.prepare()

    def linked(self):
        """Make the clone a linked worktree, on main, of a primary checkout beside it."""
        primary = self.tmp / 'primary'
        os.chdir(self.tmp)
        self.clone.rename(primary)
        sh(primary, 'git', 'checkout', '--quiet', '--detach')
        sh(primary, 'git', 'worktree', 'add', '--quiet', str(self.clone), 'main')
        os.chdir(self.clone)

    def test_a_linked_checkout_gets_its_review_worktree_beside_it(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        head = self.push_pr()
        sibling = self.tmp / f'clone--pr-review-{PR}'
        self.linked()
        p = self.prepare(hold=True)
        self.assertEqual(p['worktree'], sibling.as_posix())
        self.assertEqual(sh(sibling, 'git', 'rev-parse', 'HEAD'), head)
        self.assertFalse((self.clone / '.worktrees').exists())
        token = p['lock']['token']
        with mock.patch.object(prepare, 'beside', side_effect=AssertionError('placed again')):
            q = self.prepare('--token', token, hold=True)  # an existing tree is reused, under the lock of the run that prepared it
        self.assertEqual((q['worktree'], q['lock']), (sibling.as_posix(), {'state': 'held', 'token': token}))
        Path(sibling, 'src/core/a.c').write_text('local edit\n')
        with self.assertRaisesRegex(facts.Unusable, 'uncommitted changes'):
            self.prepare('--token', token)
        sh(sibling, 'git', 'checkout', '--', '.')
        sh(self.clone, 'git', 'worktree', 'add', '--quiet', '--detach', str(self.clone / '.worktrees' / f'pr-review-{PR}'))
        with self.assertRaisesRegex(facts.Unusable, 'both .* exist'):
            self.prepare('--token', token)

    def test_a_review_worktree_nests_in_a_primary_checkout_and_refuses_when_git_cannot_say(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        nested = (self.clone / '.worktrees' / f'pr-review-{PR}').as_posix()
        self.assertEqual(self.prepare()['worktree'], nested)
        sh(self.clone, 'git', 'worktree', 'remove', nested)
        real, missing = prepare.git, (self.tmp / 'missing').as_posix()
        for answer, message in ((None, f'git -C {re.escape(missing)} rev-parse .*--absolute-git-dir'),
                                (f'{self.tmp}\n', 'cannot tell where the review worktree goes'),
                                ('relative\nother\n', 'cannot tell where the review worktree goes'),
                                (f'{self.tmp}\n\n', 'cannot tell where the review worktree goes')):
            def git(*argv):
                if '--absolute-git-dir' not in argv:
                    return real(*argv)
                return real('-C', missing, *argv[2:]) if answer is None else answer
            with self.subTest(answer=answer), mock.patch.object(prepare, 'git', git), \
                    self.assertRaisesRegex(facts.Unusable, message):
                self.prepare()
        self.assertFalse(Path(nested).exists())
        self.assertFalse((self.tmp / f'clone--pr-review-{PR}').exists())
        self.linked()
        with mock.patch.object(prepare, 'beside', return_value=False):  # placed before the checkout was linked
            self.assertEqual(self.prepare()['worktree'], nested)
        self.assertEqual(self.prepare()['worktree'], nested, 'a nested tree from before is reused where it is')

    def test_herdr_on_path_or_in_the_environment_never_changes_where_a_review_worktree_goes(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        bin_dir, log = self.tmp / 'bin', self.tmp / 'herdr.log'
        bin_dir.mkdir()
        stub = make_stub(bin_dir, 'herdr', f'import sys\nopen({str(log)!r}, "a").write("called\\n")\nsys.exit(1)\n')
        os.environ.update(HERDR_ENV='1', HERDR_BIN_PATH=str(stub), PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
        p = self.prepare()
        self.assertEqual(p['worktree'], (self.clone / '.worktrees' / f'pr-review-{PR}').as_posix(), 'a primary nests')
        sh(self.clone, 'git', 'worktree', 'remove', p['worktree'])
        self.linked()
        self.assertEqual(self.prepare()['worktree'], (self.tmp / f'clone--pr-review-{PR}').as_posix(),
                         'a linked checkout gets it beside')
        self.assertFalse(log.exists(), 'herdr is never run')

    def release(self, token):
        return self.call(prepare, ['--release', '--pr', str(PR), '--repo', REPO, '--token', token])

    def reason(self, tree):
        return prepare.locks().get(os.path.realpath(tree))

    def sibling_run(self):
        """A pinned PR whose next prepare places its tree beside the checkout."""
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        self.linked()

    def test_a_nested_or_sibling_review_tree_is_locked_for_its_run(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        for place in ('nested', 'sibling'):
            if place == 'sibling':
                self.linked()
            p = self.prepare(hold=True)
            token = p['lock']['token']
            self.assertEqual(p['lock']['state'], 'taken', place)
            self.assertRegex(token, r'^[0-9a-f]{16}$')
            self.assertEqual(self.reason(p['worktree']), f'pr-review {PR} running {token}', place)
            self.assertEqual(self.release(token)['released'], [Path(p['worktree']).resolve().as_posix()], place)
            sh(self.clone, 'git', 'worktree', 'remove', p['worktree'])

    def test_a_nested_tree_under_a_symlinked_worktrees_dir_is_released(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        elsewhere = self.tmp / 'elsewhere'
        elsewhere.mkdir()
        try:
            (self.clone / '.worktrees').symlink_to(elsewhere, target_is_directory=True)
        except OSError as e:  # Windows without Developer Mode
            self.skipTest(f'cannot create a symlink: {e}')
        other = self.tmp / 'other'
        sh(self.clone, 'git', 'worktree', 'add', '--quiet', '--detach', str(other))
        tree = (elsewhere / f'pr-review-{PR}').resolve().as_posix()
        # SKILL.md: --release works from any worktree, the review tree's own included.
        for where in (self.clone, Path(tree), other):
            p = self.prepare(hold=True)
            self.assertEqual(p['lock']['state'], 'taken', where)
            with contextlib.chdir(where):
                self.assertEqual(self.release(p['lock']['token'])['released'], [tree], where)
            self.assertIsNone(self.reason(tree), where)

    def test_another_run_holding_the_tree_refuses_before_anything_is_checked_out(self):
        """A second launch of the PR from the same checkout, nested or beside it: the two would share the tree, and
        approve-ci's inspection and receipts, whose report would then read this launch's approve as an earlier one."""
        for place in ('nested', 'sibling'):
            with self.subTest(place):
                if place == 'sibling':
                    self.setUp()
                    self.sibling_run()
                else:
                    self.commit('src/core/a.c', 'int b;\n', 'b')
                    self.push_pr()
                a = self.prepare(hold=True)  # its launcher killed, or still running: the lock stays
                token = a['lock']['token']
                with self.assertRaisesRegex(facts.Unusable, f'locked by pr-review run {token} of PR {PR}: once you know that run '
                                            f'ended, release it with prepare.py --release --pr {PR} --token {token}'):
                    self.prepare()
                self.commit('src/core/a.c', 'int c;\n', 'c')
                self.push_pr()
                with self.assertRaisesRegex(facts.Unusable, f'locked by pr-review run {token} of PR {PR}'):
                    self.prepare()
                self.assertEqual(sh(a['worktree'], 'git', 'rev-parse', 'HEAD'), a['head'])
                self.assertEqual(sh(self.clone, 'git', 'rev-parse', f'pr-review-{PR}'), a['head'])
                self.assertEqual(self.reason(a['worktree']), f'pr-review {PR} running {token}')

    def test_release_unlocks_only_the_runs_own_lock_once_and_a_stale_release_is_refused(self):
        self.sibling_run()
        a = self.prepare(hold=True)
        old, tree = a['lock']['token'], Path(a['worktree']).resolve().as_posix()
        self.assertEqual(self.release(old), {'pr': PR, 'token': old, 'released': [tree]})
        self.assertIsNone(self.reason(tree))
        self.assertEqual(self.release(old)['released'], [])
        new = self.prepare(hold=True)['lock']['token']
        self.assertNotEqual(new, old)
        with self.assertRaisesRegex(facts.Unusable, f'another pr-review run of PR {PR} holds .*: nothing released'):
            self.release(old)
        self.assertEqual(self.reason(tree), f'pr-review {PR} running {new}')
        self.assertEqual(self.release(new)['released'], [tree])

    def test_a_foreign_lock_refuses_prepare_and_is_left_by_it_and_release(self):
        """Under it no run could hold the tree, so two launches would share it, and approve-ci's inspection and receipts."""
        self.sibling_run()
        p = self.prepare(hold=True)
        token, tree = p['lock']['token'], p['worktree']
        self.release(token)
        self.commit('src/core/a.c', 'int c;\n', 'c')
        self.push_pr()
        for foreign in ('kept by hand', '', f'pr-review {PR + 1} running {token}'):
            with self.subTest(foreign):
                sh(self.clone, 'git', 'worktree', 'lock', *(('--reason', foreign) if foreign else ()), tree)
                for extra in ([], ['--token', token]):
                    with self.assertRaisesRegex(facts.Unusable, re.escape(f'is locked by something else ({foreign or "no reason given"})') +
                                                '.*report it for the human, never unlock it yourself'):
                        self.prepare(*extra)
                self.assertEqual(sh(tree, 'git', 'rev-parse', 'HEAD'), p['head'])
                self.assertEqual(self.release(token)['released'], [])
                self.assertEqual(self.reason(tree), foreign)
                sh(self.clone, 'git', 'worktree', 'unlock', tree)

    def test_a_foreign_lock_taken_after_the_tree_was_checked_refuses_prepare(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        real, trees = prepare.worktree, []

        def then_locked(*args):
            tree, branch = real(*args)
            trees.append(tree)
            sh(self.clone, 'git', 'worktree', 'lock', '--reason', 'kept by hand', tree)
            return tree, branch
        with mock.patch.object(prepare, 'worktree', then_locked), self.assertRaisesRegex(facts.Unusable, 'kept by hand'):
            self.prepare()
        self.assertEqual(self.reason(trees[0]), 'kept by hand')

    def test_release_refuses_a_tree_that_is_not_the_prs_review_tree_and_a_missing_or_malformed_token(self):
        other = self.tmp / 'clone--elsewhere'
        sh(self.clone, 'git', 'worktree', 'add', '--quiet', '--detach', str(other))
        sh(self.clone, 'git', 'worktree', 'lock', '--reason', f'pr-review {PR} running abc123', str(other))
        with self.assertRaisesRegex(facts.Unusable, f"carries run abc123's lock but is not a pr-review-{PR} tree"):
            self.release('abc123')
        self.assertEqual(self.reason(other), f'pr-review {PR} running abc123')
        with self.assertRaisesRegex(facts.Unusable, '--release needs --token'):
            self.call(prepare, ['--release', '--pr', str(PR), '--repo', REPO])
        with self.assertRaisesRegex(facts.Unusable, '--token must be the hex token'):
            self.release('abc 123')

    def test_a_symlinked_review_tree_is_refused_untouched(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        launcher = (sh(self.clone, 'git', 'branch', '--show-current'), sh(self.clone, 'git', 'rev-parse', 'HEAD'))
        sibling = self.tmp / f'clone--pr-review-{PR}'
        try:
            sibling.symlink_to(self.clone, target_is_directory=True)  # the launcher's HEAD, main at the base, is a pinned commit
        except OSError as e:  # Windows without Developer Mode
            self.skipTest(f'cannot create a symlink: {e}')
        with self.assertRaisesRegex(facts.Unusable, 'is a symlink'):
            self.prepare()
        self.assertEqual((sh(self.clone, 'git', 'branch', '--show-current'), sh(self.clone, 'git', 'rev-parse', 'HEAD')),
                         launcher)

    def test_an_existing_tree_that_is_not_our_linked_worktree_is_refused_untouched(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        launcher = (sh(self.clone, 'git', 'branch', '--show-current'), sh(self.clone, 'git', 'rev-parse', 'HEAD'))
        sibling = self.tmp / f'clone--pr-review-{PR}'
        sh(self.tmp, 'git', 'clone', '--quiet', self.remote.as_posix(), str(sibling))
        with self.assertRaisesRegex(facts.Unusable, 'not a linked worktree of this repository'):
            self.prepare()
        subprocess.run(['rm', '-rf', str(sibling)])
        (self.clone / '.worktrees' / f'pr-review-{PR}').mkdir(parents=True)
        with self.assertRaisesRegex(facts.Unusable, 'not a linked worktree of this repository'):
            self.prepare()
        self.assertEqual((sh(self.clone, 'git', 'branch', '--show-current'), sh(self.clone, 'git', 'rev-parse', 'HEAD')),
                         launcher)

    def test_ci_states(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        for checks, code, want in (
            ([{'name': 'a', 'state': 'SUCCESS'}], 0, 'green'),
            ([{'name': 'a', 'state': 'SUCCESS'}, {'name': 'b', 'state': 'ACTION_REQUIRED'}], 8, 'pending'),
            ([{'name': 'a', 'state': 'FAILURE'}, {'name': 'b', 'state': 'PENDING'}], 8, 'red'),
            ([], 1, 'unobserved'),
            ([{'name': 'a', 'state': 'SUCCESS'}, {'name': 'b', 'state': 'SOMETHING_NEW'}], 0, 'unknown'),
        ):
            self.gh.checks, self.gh.checks_code = checks, code
            ci = self.prepare()['ci']
            self.assertEqual(ci['state'], want, checks)
            self.assertEqual(ci.get('failed'), [{'name': 'a', 'link': ''}] if want == 'red' else None, checks)

    def test_ci_failed_names_each_failed_check_with_its_workflow_and_link(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        link = 'https://github.com/o/r/actions/runs/1/job/2'
        self.gh.checks, self.gh.checks_code = [
            {'name': 'arm-gcc (stm32f4)', 'workflow': 'Build', 'state': 'FAILURE', 'link': link},
            {'name': 'ok', 'workflow': 'Build', 'state': 'SUCCESS', 'link': 'https://x'},
            {'name': 'hil', 'state': 'TIMED_OUT'},
            {'name': 'slow', 'workflow': 'Build', 'state': 'IN_PROGRESS', 'link': 'https://y'},
            {'name': 'superseded', 'workflow': 'Build', 'state': 'CANCELLED', 'link': 'https://z'},
            {'name': 'old', 'state': 'STALE'}], 8
        ci = self.prepare()['ci']
        self.assertEqual(ci['state'], 'red')
        self.assertEqual(ci['failed'], [{'name': 'Build / arm-gcc (stm32f4)', 'link': link}, {'name': 'hil', 'link': ''},
                                        {'name': 'Build / superseded', 'link': 'https://z'}])
        self.gh.checks = [{'name': 'old', 'state': 'STALE'}]
        ci = self.prepare()['ci']
        self.assertEqual((ci['state'], ci.get('failed')), ('red', None), 'stale is red with nothing to list')
        # A fail-fast matrix: the failing leg cancels its siblings, which gh may list first.
        self.gh.checks = [{'name': f'leg {i}', 'state': 'CANCELLED'} for i in range(11)] + [
            {'name': 'leg x', 'state': 'FAILURE'}, {'name': 'leg y', 'state': 'CANCELLED'}, {'name': 'hil', 'state': 'ERROR'}]
        self.assertEqual([c['name'] for c in self.prepare()['ci']['failed']],
                         ['leg x', 'hil'] + [f'leg {i}' for i in range(11)] + ['leg y'], 'cancelled ones last, else in order')

    def test_a_head_whose_actions_runs_wait_for_approval_is_pending_never_green(self):
        # #545: adafruit/Adafruit_TinyUSB_Arduino#591, Build and HIL completed/action_required, only the bots' checks listed.
        self.commit('src/core/a.c', 'int b;\n', 'b')
        head = self.push_pr()
        gate = lambda i, name, sha=None, event='pull_request': {'id': i, 'name': name, 'head_sha': sha or head, 'event': event,  # noqa: E731
                                                                'status': 'completed', 'conclusion': 'action_required'}
        done = lambda i, sha=None: {'id': i, 'name': 'Lint', 'head_sha': sha or head, 'status': 'completed', 'conclusion': 'success'}  # noqa: E731
        bots = [{'name': 'CodeRabbit', 'state': 'SUCCESS'}, {'name': 'Greptile Review', 'state': 'SUCCESS'}]
        blocker = '2 Actions run(s) wait for maintainer approval: Build (run 43344617970), HIL (run 43344617967)'
        for what, checks, code, pages, want in (
            ('bot checks pass', bots, 0, [[gate(43344617970, 'Build'), gate(43344617967, 'HIL')]], ('pending', 2, blocker)),
            ('no check at all', [], 1, [[gate(43344617970, 'Build'), gate(43344617967, 'HIL')]], ('pending', 2, blocker)),
            ('a gated run on a later page', bots, 0, [[done(1)], [gate(43344617970, 'Build'), gate(43344617967, 'HIL')]],
             ('pending', 2, blocker)),
            ('a check also action_required', bots + [{'name': 'x', 'state': 'ACTION_REQUIRED'}], 8,
             [[gate(43344617970, 'Build'), gate(43344617967, 'HIL')]], ('pending', 3, blocker)),
            ('a failed check outranks it', bots + [{'name': 'x', 'state': 'FAILURE'}], 0, [[gate(43344617970, 'Build'), gate(43344617967, 'HIL')]],
             ('red', 2, blocker)),
            ("another head's gated run", bots, 0, [[done(1), gate(2, 'Build', sha='f' * 40)]], ('green', 0, None)),
            # hathach/tinyusb run 43103189104: a fork contributor's review comment, held, on a head whose CI ran.
            ("a review comment's gated run", bots, 0, [[done(1), gate(43103189104, 'Claude Code', event='pull_request_review_comment')]],
             ('green', 0, None)),
            ('ordinary pending', bots + [{'name': 'x', 'state': 'PENDING'}], 8, [[done(1)]], ('pending', 0, None)),
            ('ordinary failure', bots + [{'name': 'x', 'state': 'FAILURE'}], 0, [[done(1)]], ('red', 0, None)),
            ('ordinary success', bots, 0, [[done(1)], []], ('green', 0, None)),
        ):
            with self.subTest(what):
                self.gh.checks, self.gh.checks_code, self.gh.run_pages = checks, code, pages
                got = self.prepare()
                ci = got['ci']
                self.assertEqual((ci['state'], ci['actionRequired'], ci.get('blocker')), want)
                os.chdir(got['worktree'])
                again = self.call(prepare, ['--check', '--pr', str(PR), '--repo', REPO, '--expected-head', head])['ci']
                self.assertEqual(again, ci, '--check reads the same')
                os.chdir(self.clone)

    def test_unreadable_actions_runs_never_read_green(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        self.gh.run_pages = 'gh: Not Found (HTTP 404)'
        for checks, code, want in (([{'name': 'a', 'state': 'SUCCESS'}], 0, 'unknown'), ([], 1, 'unknown'),
                                   ([{'name': 'a', 'state': 'PENDING'}], 8, 'pending'), ([{'name': 'a', 'state': 'FAILURE'}], 0, 'red')):
            with self.subTest(checks=checks):
                self.gh.checks, self.gh.checks_code = checks, code
                ci = self.prepare()['ci']
                self.assertEqual(ci['state'], want)
                self.assertRegex(ci['blocker'], "^the head's Actions runs could not be read: .*HTTP 404")

    def test_check_refuses_a_moved_head(self):
        self.commit('src/core/a.c', 'int b;\n', 'b')
        head = self.push_pr()
        p = self.prepare()
        os.chdir(p['worktree'])
        ok = self.call(prepare, ['--check', '--pr', str(PR), '--repo', REPO, '--expected-head', head])
        want = {'mergeBase': p['mergeBase'], 'scopeBase': p['scopeBase'], 'mode': 'full', 'groups': p['groups'], 'recheckFrom': None,
                'priorHead': None, 'review': None}
        self.assertEqual(ok['pins'], want)
        pinned = json.loads(Path(p['facts']).read_text())
        del pinned['recheckFrom'], pinned['priorHead']
        Path(p['facts']).write_text(json.dumps(pinned))
        self.assertEqual(self.call(prepare, ['--check', '--pr', str(PR), '--repo', REPO, '--expected-head', head])['pins'], want,
                         "a prepare from before --recheck-from or priorHead pinned neither")
        self.assertEqual(ok['top'], Path(os.path.realpath(p['worktree'])).as_posix())
        self.assertEqual((ok['repo'], ok['pr']), (REPO, PR))
        with self.assertRaisesRegex(facts.Unusable, 'a full SHA'):
            self.call(prepare, ['--check', '--pr', str(PR), '--repo', REPO, '--expected-head', head + '\n'])
        Path('src/core/a.c').write_text('edited\n')
        with self.assertRaisesRegex(facts.Unusable, 'uncommitted changes'):
            self.call(prepare, ['--check', '--pr', str(PR), '--repo', REPO, '--expected-head', head])
        sh('.', 'git', 'checkout', '--', '.')
        self.commit('src/core/a.c', 'int c;\n', 'c')
        self.push_pr()
        with self.assertRaisesRegex(facts.Unusable, 'head moved'):
            self.call(prepare, ['--check', '--pr', str(PR), '--repo', REPO, '--expected-head', head])

    def test_a_non_ascii_path_is_one_utf8_line_of_the_changed_file(self):
        self.commit('src/\u00e9t\u00e9.c', 'int a;\n', 'odd')
        self.push_pr()
        p = self.prepare()
        self.assertNotIn('\\', p['worktree'] + p['ledger'] + p['facts'] + p['changedFile'])
        self.assertEqual(Path(p['changedFile']).read_bytes(), 'src/\u00e9t\u00e9.c\n'.encode('utf-8'))

    @unittest.skipIf(os.name == 'nt', 'NTFS refuses a newline in a filename')
    def test_a_filename_with_a_newline_is_one_changed_path(self):
        self.commit('src/a\nb.c', 'int a;\n', 'odd')
        self.push_pr()
        p = self.prepare()
        self.assertEqual(json.loads(Path(p['facts']).read_text())['changed'], ['src/a\nb.c'])
        self.assertIsNone(p['changedFile'], 'the selector file cannot hold that path')
        self.assertEqual(p['groups'], ['src'])

    @unittest.skipIf(os.name == 'nt', 'NTFS refuses a carriage return in a filename')
    def test_a_filename_with_a_carriage_return_gets_no_changed_file(self):
        self.commit('src/a\rb.c', 'int a;\n', 'odd')
        self.push_pr()
        self.assertIsNone(self.prepare()['changedFile'])

    def test_a_remote_that_is_not_the_repo_is_refused(self):
        self.push_pr()
        with self.assertRaisesRegex(facts.Unusable, 'no remote of this checkout is x/y'):
            self.call(prepare, ['--pr', str(PR), '--repo', 'x/y'])

    def test_groups_get_shallower_until_they_fit_the_cap(self):
        paths = ['src/a/x/1.c', 'src/a/y/2.c', 'src/b/z/3.c', 'README.md']
        self.assertEqual(prepare.groups_of(paths, 4), (['README.md', 'src/a/x', 'src/a/y', 'src/b/z'], False))
        self.assertEqual(prepare.groups_of(paths, 3), (['README.md', 'src/a', 'src/b'], False))
        self.assertEqual(prepare.groups_of(paths, 2), (['README.md', 'src'], False))
        self.assertEqual(prepare.groups_of(paths, 1), (['.'], True))
        self.assertEqual(prepare.groups_of(['a.c', 'b.c'], 6), (['a.c', 'b.c'], False))
        # #271: skills/cowork/scripts was scanned again under skills/cowork.
        nested = ['skills/cowork/SKILL.md', 'skills/cowork/scripts/cowork.py', 'agents/coworker.md']
        self.assertEqual(prepare.groups_of(nested, 6), (['agents', 'skills/cowork'], False))


REVIEW_MD = ('# Review policy\n\nIntro, left out.\n\n## Evidence\n\nEvery finding names `file:line`.\n\n## Dimensions\n\n'
             '- correctness: logic,\n  error paths\n* `API`: kept\n\n## Limits\n\n- nits: 5\n\n## Nits\n\nThe useful ones.\n')
REVIEW_PARSED = {'dimensions': ['correctness: logic, error paths', '`API`: kept'],
                 'policy': '## Evidence\n\nEvery finding names `file:line`.\n\n## Nits\n\nThe useful ones.', 'nitCap': 5}


class ReviewPolicy(Case):
    """prepare's `review`: REVIEW.md read from the pinned base commit, never the PR head's copy."""

    def on_base(self, text):
        self.commit('REVIEW.md', text, 'policy')
        sh(self.work, 'git', 'push', '--quiet', 'origin', 'HEAD:main')
        return sh(self.work, 'git', 'rev-parse', 'HEAD')

    def check(self, p):
        os.chdir(p['worktree'])
        return self.call(prepare, ['--check', '--pr', str(PR), '--repo', REPO, '--expected-head', p['head']])

    def test_a_pr_editing_or_deleting_review_md_is_reviewed_under_the_base_branchs_copy(self):
        base = self.on_base(REVIEW_MD)
        want = {'source': f'{base}:REVIEW.md', **REVIEW_PARSED}
        self.commit('REVIEW.md', '# Review policy\n\n## Dimensions\n\n- anything goes\n', 'loosen')
        self.push_pr()
        p = self.prepare()
        self.assertEqual(p['review'], want)
        self.assertEqual(json.loads(Path(p['facts']).read_text())['review'], want)
        self.assertEqual(self.check(p)['pins']['review'], want, "--check pins the rules the facts file recorded")
        os.chdir(self.clone)
        sh(self.work, 'git', 'rm', '--quiet', 'REVIEW.md')
        sh(self.work, 'git', 'commit', '--quiet', '-m', 'drop it')
        self.push_pr()
        self.assertEqual(self.prepare('--full')['review'], want, "a PR deleting it still gets the base's")

    def test_a_review_md_only_the_pr_adds_is_none_and_facts_pinning_no_rules_refuse_the_check(self):
        self.commit('REVIEW.md', REVIEW_MD, 'policy in the PR')
        self.push_pr()
        p = self.prepare()
        self.assertIsNone(p['review'])
        self.assertIsNone(self.check(p)['pins']['review'], 'null: the base has none')
        pinned = json.loads(Path(p['facts']).read_text())
        del pinned['review']
        Path(p['facts']).write_text(json.dumps(pinned))
        with self.assertRaisesRegex(facts.Unusable, 'pin no review rules: run prepare again'):
            self.check(p)

    def test_an_unusable_base_copy_refuses_naming_it_and_its_commit_before_any_worktree(self):
        base = self.on_base('# Review policy\n\n## Nits\n\nAt most five.\n')
        self.commit('src/core/a.c', 'int b;\n', 'b')
        self.push_pr()
        with self.assertRaisesRegex(facts.Unusable, rf'^REVIEW\.md at base commit {base} has no `## Dimensions` section: .*on the base branch'):
            self.prepare()
        self.assertFalse(prepare.places(self.clone, PR)[0].exists())

    def test_a_base_copy_that_is_no_regular_file_or_cannot_be_read_refuses_never_reads_as_none(self):
        os.chdir(self.work)
        tree = self.commit('REVIEW.md/x', 'x\n', 'a directory')
        with self.assertRaisesRegex(facts.Unusable, rf'^REVIEW\.md at base commit {tree} is not a regular file \(git mode 040000\)'):
            prepare.review_policy(tree)
        with self.assertRaisesRegex(facts.Unusable, 'git ls-tree -z 0{40} -- REVIEW.md: '):
            prepare.review_policy('0' * 40)
        sh(self.work, 'git', 'rm', '--quiet', '-r', 'REVIEW.md')
        (self.work / 'REVIEW.md').write_bytes(b'## Dimensions\n- \xff\n')
        sh(self.work, 'git', 'add', 'REVIEW.md')
        sh(self.work, 'git', 'commit', '--quiet', '-m', 'not UTF-8')
        binary = sh(self.work, 'git', 'rev-parse', 'HEAD')
        with self.assertRaisesRegex(facts.Unusable, rf'^REVIEW\.md at base commit {binary}: .*not UTF-8'):
            prepare.review_policy(binary)
        sh(self.work, 'git', 'rm', '--quiet', 'REVIEW.md')
        sh(self.work, 'git', 'commit', '--quiet', '-m', 'none')
        self.assertIsNone(prepare.review_policy(sh(self.work, 'git', 'rev-parse', 'HEAD')))


class ParseReview(unittest.TestCase):
    WHERE = 'REVIEW.md at base commit ' + 'a' * 40

    def parse(self, text):
        return prepare.parse_review(text, self.WHERE)

    def test_wrapped_bullets_join_section_order_stays_and_title_dimensions_and_limits_are_left_out(self):
        self.assertEqual(self.parse(REVIEW_MD), REVIEW_PARSED)
        text = '# Title\n\n## B first\n\nb\n### sub\n\n## Dimensions\n- one\n  two\n\tthree\n\n- `four`\n## A last\n\na\n'
        self.assertEqual(self.parse(text), {'dimensions': ['one two three', '`four`'], 'policy': '## B first\n\nb\n### sub\n\n## A last\n\na',
                                            'nitCap': None})
        self.assertEqual(self.parse('## Dimensions\n\n- only\n'), {'dimensions': ['only'], 'policy': None, 'nitCap': None})
        self.assertEqual(self.parse('# T\r\n## Dimensions\r\n- crlf\r\n## Limits\r\n- nits: 0\r\n')['nitCap'], 0)
        self.assertEqual(self.parse('## Dimensions\n- a\n## Limits\n')['nitCap'], None, 'no nits entry is uncapped')
        self.assertEqual(self.parse(f'## Dimensions\n- a\n## Limits\n- nits: {"0" * 5000}{prepare.LIMIT_MAX}\n')['nitCap'],
                         prepare.LIMIT_MAX, 'leading zeros count for nothing')

    def test_a_heading_inside_a_fence_is_content(self):
        example = '## Example\n\n````md\n## Dimensions\n```\n- not a dimension\n````\n\n~~~\n## Limits\n~~~\n'
        got = self.parse('## Dimensions\n- real\n' + example)
        self.assertEqual((got['dimensions'], got['policy']), (['real'], example.rstrip()))
        self.assertEqual(self.parse('## Dimensions ##\n- x\n## Dimensions\n- y\n')['dimensions'], ['y'], '`## Dimensions ##` is another section')
        self.assertEqual(self.parse('```\n## Dimensions\n- fenced\n```\n## Dimensions\n- y\n')['dimensions'], ['y'])
        self.assertEqual(self.parse('```inline code```\n\n## Dimensions\n- y\n')['dimensions'], ['y'], 'a code span opens no fence')

    def test_each_unusable_review_md_refuses_naming_the_file(self):
        cases = {
            '# T\n\n## Nits\n\nfive\n': 'has no `## Dimensions` section',
            '~~~\n## Dimensions\n- a\n': 'has no `## Dimensions` section',
            '## Dimensions\n- a\n## Dimensions\n- b\n': 'has 2 `## Dimensions` sections',
            '## Dimensions\n- a\n## Limits\n## Limits\n': 'has 2 `## Limits` sections',
            '## Dimensions\n\n## Nits\n': 'lists no dimension',
            '## Dimensions\n- a\n-\n': 'dimension 2 of its `## Dimensions` section is blank',
            '## Dimensions\n- a\n- \n  \n': 'dimension 2 of its `## Dimensions` section is blank',
            '## Dimensions\nprose\n- a\n': "line 'prose' is neither a bullet",
            '## Dimensions\n  - indented first\n': "line '- indented first' is neither a bullet",
            '## Dimensions\n- a\n---\n': "line '---' is neither a bullet",
            '## Dimensions\n- a\n## Limits\nnits: 5\n': "`## Limits` line 'nits: 5' is not a `- key: N` bullet",
            '## Dimensions\n- a\n## Limits\n- bugs: 5\n': "`## Limits` names 'bugs', not one of nits",
            '## Dimensions\n- a\n## Limits\n- nits: 5\n- nits: 6\n': '`## Limits` names nits twice',
            '## Dimensions\n- a\n## Limits\n- nits: -1\n': "`## Limits` gives nits '-1', not a nonnegative integer",
            '## Dimensions\n- a\n## Limits\n- nits: five\n': "`## Limits` gives nits 'five', not a nonnegative integer",
            '## Dimensions\n- a\n## Limits\n- nits:\n': "`## Limits` gives nits '', not a nonnegative integer",
            f'## Dimensions\n- a\n## Limits\n- nits: {prepare.LIMIT_MAX + 1}\n': f'`## Limits` gives nits over {prepare.LIMIT_MAX}',
            '## Dimensions\n- a\n## Limits\n- nits: ' + '9' * 309 + '\n': f'`## Limits` gives nits over {prepare.LIMIT_MAX}',
            '## Dimensions\n- a\n## Limits\n- nits: ' + '9' * 4301 + '\n': f'`## Limits` gives nits over {prepare.LIMIT_MAX}',
            '## Dimensions\n- a\n' + 'x' * prepare.REVIEW_MAX: f'is {prepare.REVIEW_MAX + 18} bytes, over {prepare.REVIEW_MAX}',
        }
        for text, why in cases.items():
            with self.subTest(text=text[:60]), self.assertRaisesRegex(facts.Unusable, f'^{re.escape(self.WHERE)}.*{re.escape(why)}.*fix it on the base branch'):
                self.parse(text)
        whole = '## Dimensions\n- a\n## P\n'
        self.assertEqual(self.parse(whole + '\u00e9' * ((prepare.REVIEW_MAX - len(whole)) // 2))['dimensions'], ['a'],
                         'the cap counts UTF-8 bytes of the whole file, itself allowed')

    def test_agentrcs_own_review_md_parses_to_three_dimensions_a_policy_and_a_nit_cap_of_five(self):
        got = prepare.parse_review((ROOT / 'REVIEW.md').read_text(encoding='utf-8'), 'REVIEW.md')
        self.assertEqual((len(got['dimensions']), got['policy'] is not None, got['nitCap']), (3, True, 5))


class MergeCase(Case):
    """A posted review of a PR whose base the contributor may merge since."""

    LINES = [f'int v{i};\n' for i in range(20)]

    def text(self, **edits):
        return ''.join(edits.get(f'l{i}', line) for i, line in enumerate(self.LINES))

    def setUp(self):
        super().setUp()
        self.commit('src/core/a.c', self.text(), 'lines')
        sh(self.work, 'git', 'push', '--quiet', 'origin', 'HEAD:main')
        self.base = sh(self.work, 'git', 'rev-parse', 'HEAD')
        self.commit('src/core/a.c', self.text(l5='int pr;\n'), 'pr')
        self.reviewed = self.push_pr()
        p = self.prepare()
        self.save(self.result_for(p))
        led = json.loads(Path(p['ledger']).read_text())
        led['reviews'][-1].update(status='posted', receipts={'review': {'submitted': True}})
        Path(p['ledger']).write_text(json.dumps(led))

    def on_main(self, path, text, msg):
        """A commit on the base branch, None text deleting path, the PR's own branch checked out again after it."""
        sh(self.work, 'git', 'fetch', '--quiet', 'origin')
        sh(self.work, 'git', 'checkout', '--quiet', '--detach', 'origin/main')
        if text is None:
            sh(self.work, 'git', 'rm', '--quiet', path)
            sh(self.work, 'git', 'commit', '--quiet', '-m', msg)
        else:
            self.commit(path, text, msg)
        sh(self.work, 'git', 'push', '--quiet', 'origin', 'HEAD:main')
        sh(self.work, 'git', 'checkout', '--quiet', 'main')

    def merge_main(self, *strategy):
        sh(self.work, 'git', 'fetch', '--quiet', 'origin')
        return subprocess.run(['git', 'merge', '--quiet', '--no-edit', *strategy, 'origin/main'], cwd=self.work,
                              capture_output=True, text=True, env=git_env()).returncode

    def scan(self, p):
        return sh(self.clone, 'git', 'diff', p['scopeBase'], p['head'])


class Recheck(MergeCase):
    """prepare --recheck-from R: the auto-fix recheck scans only what the repair changed, a base merge's imports left out."""

    def recheck(self):
        return self.prepare('--recheck-from', self.reviewed)

    def test_a_repair_without_a_base_merge_is_incremental_from_the_reviewed_head(self):
        self.commit('src/fix/f.c', 'int f;\n', 'repair')
        self.push_pr()
        p = self.recheck()
        self.assertEqual((p['mode'], p['scopeBase'], p['priorHead'], p['recheckFrom']),
                         ('incremental', self.reviewed, self.reviewed, self.reviewed))
        self.assertEqual(p['groups'], ['src/fix'])

    def test_an_unmoved_head_is_the_same_head_and_an_unmerged_base_is_no_merge(self):
        self.assertEqual(self.recheck()['mode'], 'same')
        self.commit('src/fix/f.c', 'int f;\n', 'repair')
        self.push_pr()
        self.on_main('src/usb/m.c', 'int main_only;\n', 'main, not merged')
        p = self.recheck()
        self.assertEqual((p['mode'], p['scopeBase'], p['mergeBase']), ('incremental', self.reviewed, self.base))

    def test_a_base_merge_leaves_its_imports_out_and_keeps_the_repair_and_a_later_fix(self):
        self.commit('src/fix/f.c', 'int f;\n', 'repair')
        self.on_main('src/usb/m.c', 'int main_only;\n', 'main: new file')
        self.on_main('src/core/a.c', self.text(l15='int main_far;\n'), 'main: same file, far from the PR')
        self.assertEqual(self.merge_main(), 0)
        self.commit('src/ci/c.c', 'int ci;\n', 'pr-babysit fix')
        head = self.push_pr()
        before = (sh(self.clone, 'git', 'rev-parse', 'HEAD'), sh(self.clone, 'git', 'status', '--porcelain'))
        p = self.recheck()
        self.assertEqual((p['mode'], p['priorHead'], p['recheckFrom']), ('incremental', self.reviewed, self.reviewed))
        self.assertNotIn(p['scopeBase'], (self.reviewed, p['mergeBase']))
        self.assertEqual(sh(self.clone, 'git', 'diff', '--name-only', p['scopeBase'], head).split(), ['src/ci/c.c', 'src/fix/f.c'])
        self.assertEqual(p['groups'], ['src/ci', 'src/fix'])
        self.assertEqual(p['conflicts'], [])
        self.assertEqual(sh(self.clone, 'git', 'log', '--format=%s', f"{p['scopeBase']}..{head}").splitlines(),
                         ['pr-babysit fix', "Merge remote-tracking branch 'origin/main'", 'repair'])
        self.assertEqual(sh(self.clone, 'git', 'rev-parse', f'refs/pr-review-scope/{PR}/{head}'), p['scopeBase'])
        self.assertEqual(sh(p['worktree'], 'git', 'cat-file', '-t', p['scopeBase']), 'commit')
        self.assertEqual((sh(self.clone, 'git', 'rev-parse', 'HEAD'), sh(self.clone, 'git', 'status', '--porcelain')), before)
        self.assertEqual(self.recheck()['scopeBase'], p['scopeBase'], 'the same inputs give the same base')
        os.chdir(p['worktree'])
        try:
            pins = self.call(prepare, ['--check', '--pr', str(PR), '--repo', REPO, '--expected-head', head])['pins']
        finally:
            os.chdir(self.clone)
        self.assertEqual((pins['recheckFrom'], pins['scopeBase'], pins['priorHead']), (self.reviewed, p['scopeBase'], self.reviewed))
        q = self.prepare()
        self.assertEqual((q['mode'], q['recheckFrom'], q['scopeBase']), ('incremental', None, p['scopeBase']),
                         'an ordinary prepare after a base merge takes the same scope')

    def test_two_base_merges_leave_both_imports_out(self):
        self.commit('src/fix/f.c', 'int f;\n', 'repair')
        self.on_main('src/usb/m.c', 'int one;\n', 'main 1')
        self.assertEqual(self.merge_main(), 0)
        self.commit('src/fix/g.c', 'int g;\n', 'repair 2')
        self.on_main('src/usb/n.c', 'int two;\n', 'main 2')
        self.assertEqual(self.merge_main(), 0)
        self.push_pr()
        p = self.recheck()
        self.assertEqual(sh(self.clone, 'git', 'diff', '--name-only', p['scopeBase'], p['head']).split(),
                         ['src/fix/f.c', 'src/fix/g.c'])

    def test_a_content_conflict_puts_its_resolution_in_scope_and_not_the_base_side_elsewhere(self):
        self.on_main('src/core/a.c', self.text(l5='int main5;\n', l15='int main_far;\n'), 'main: the same line')
        self.assertNotEqual(self.merge_main(), 0)
        (self.work / 'src/core/a.c').write_text(self.text(l5='int resolved;\n', l15='int main_far;\n'))
        sh(self.work, 'git', 'commit', '--quiet', '-am', 'merge main, resolved')
        self.push_pr()
        p = self.recheck()
        self.assertEqual((p['mode'], p['conflicts'], p['groups']), ('incremental', ['src/core/a.c'], ['src/core']))
        diff = self.scan(p)
        self.assertIn('+int resolved;', diff)
        self.assertNotIn('main_far', diff)

    def test_another_conflict_kind_is_refused_never_widened(self):
        self.on_main('src/core/a.c', None, 'main: delete a.c')
        self.assertNotEqual(self.merge_main(), 0)
        sh(self.work, 'git', 'add', 'src/core/a.c')
        sh(self.work, 'git', 'commit', '--quiet', '-m', 'merge main, kept a.c')
        self.push_pr()
        with self.assertRaisesRegex(facts.Unusable, r'CONFLICT \(modify/delete\).*src/core/a\.c'):
            self.recheck()

    def test_a_recheck_s_suppressed_nits_are_saved_with_its_review_and_never_stand(self):
        self.commit('src/fix/f.c', 'int f;\n', 'repair')
        self.push_pr()
        p = self.recheck()
        nit = {'file': 'src/fix/f.c', 'line': 1, 'dimension': 'correctness', 'severity': 'nit', 'why': 'naming', 'reason': 'recheck-nit'}
        self.save(self.result_for(p, recheckFrom=self.reviewed, suppressed=[nit]))
        rev = json.loads(Path(p['ledger']).read_text())['reviews'][-1]
        self.assertEqual((rev['recheckFrom'], rev['suppressed']), (self.reviewed, [nit]))
        self.assertNotIn('naming', [f['why'] for f in rev['findings']])

    def test_a_clean_merge_alone_leaves_nothing_to_scan(self):
        self.on_main('src/usb/m.c', 'int main_only;\n', 'main')
        self.assertEqual(self.merge_main(), 0)
        self.push_pr()
        p = self.recheck()
        self.assertEqual((p['mode'], p['groups'], p['scoped']), ('incremental', [], 0))

    def test_a_merge_that_drops_the_base_side_shows_it_as_scope(self):
        """Exact scope is claimed only for a default merge: what `-s ours` discarded reads as the repair's change."""
        self.on_main('src/usb/m.c', 'int main_only;\n', 'main')
        self.assertEqual(self.merge_main('-s', 'ours'), 0)
        self.push_pr()
        self.assertEqual(self.recheck()['groups'], ['src/usb'])

    def test_a_rewritten_history_is_a_full_recheck(self):
        sh(self.work, 'git', 'commit', '--quiet', '--amend', '-m', 'pr again')
        self.push_pr(force=True)
        p = self.recheck()
        self.assertEqual((p['mode'], p['scopeBase'], p['priorHead'], p['recheckFrom']),
                         ('full', p['mergeBase'], self.reviewed, self.reviewed))

    def test_the_reviewed_head_must_be_our_last_review_submitted_on_it(self):
        self.commit('src/fix/f.c', 'int f;\n', 'repair')
        head = self.push_pr()
        with self.assertRaisesRegex(facts.Unusable, 'not one submitted on'):
            self.prepare('--recheck-from', head)
        ledger_file = Path(self.recheck()['ledger'])
        led = json.loads(ledger_file.read_text())
        led['reviews'][-1]['receipts'] = {}
        ledger_file.write_text(json.dumps(led))
        with self.assertRaisesRegex(facts.Unusable, 'not one submitted on'):
            self.recheck()
        for extra in (['--full'], ['--auto-fix'], ['--check', '--expected-head', head], ['--release', '--token', 'ab']):
            with self.assertRaisesRegex(facts.Unusable, '--recheck-from'):
                self.prepare('--recheck-from', self.reviewed, *extra)
        with self.assertRaisesRegex(facts.Unusable, 'full SHA'):
            self.prepare('--recheck-from', self.reviewed[:12])


class BaseMerge(MergeCase):
    """An ordinary re-review after the contributor merged the base: scoped from the same synthetic base as a recheck,
    so only what the contributor changed is reviewed again (#450)."""

    def review(self):
        return self.prepare()

    def test_a_clean_base_merge_scopes_the_contributors_changes_only(self):
        self.commit('src/fix/f.c', 'int f;\n', 'contributor')
        self.on_main('src/usb/m.c', 'int main_only;\n', 'main: new file')
        self.on_main('src/core/a.c', self.text(l15='int main_far;\n'), 'main: same file, far from the PR')
        self.assertEqual(self.merge_main(), 0)
        head = self.push_pr()
        p = self.review()
        self.assertEqual((p['mode'], p['priorHead'], p['recheckFrom'], p['conflicts']), ('incremental', self.reviewed, None, []))
        self.assertNotIn(p['scopeBase'], (self.reviewed, p['mergeBase']))
        self.assertNotEqual(p['mergeBase'], self.base)
        self.assertEqual(sh(self.clone, 'git', 'diff', '--name-only', p['scopeBase'], head).split(), ['src/fix/f.c'])
        self.assertEqual(p['groups'], ['src/fix'])
        facts_ = json.loads(Path(p['facts']).read_text())
        self.assertEqual((facts_['scopeBase'], facts_['priorHead']), (p['scopeBase'], self.reviewed))
        # Saved from that scope, the review keeps the new merge base: the next push compares as before.
        self.save(self.result_for(p))
        self.mark_posted(p)
        self.commit('src/fix/g.c', 'int g;\n', 'contributor again')
        nxt = self.push_pr()
        q = self.review()
        self.assertEqual((q['mode'], q['scopeBase'], q['priorHead'], q['mergeBase']), ('incremental', head, head, p['mergeBase']))
        self.assertEqual(sh(self.clone, 'git', 'diff', '--name-only', q['scopeBase'], nxt).split(), ['src/fix/g.c'])

    def test_a_content_conflict_resolution_is_in_scope(self):
        self.on_main('src/core/a.c', self.text(l5='int main5;\n', l15='int main_far;\n'), 'main: the same line')
        self.assertNotEqual(self.merge_main(), 0)
        (self.work / 'src/core/a.c').write_text(self.text(l5='int resolved;\n', l15='int main_far;\n'))
        sh(self.work, 'git', 'commit', '--quiet', '-am', 'merge main, resolved')
        self.push_pr()
        p = self.review()
        self.assertEqual((p['mode'], p['conflicts'], p['groups']), ('incremental', ['src/core/a.c'], ['src/core']))
        diff = self.scan(p)
        self.assertIn('+int resolved;', diff)
        self.assertNotIn('main_far', diff)

    def test_another_conflict_kind_is_refused_and_full_reviews_the_whole_pr(self):
        self.on_main('src/core/a.c', None, 'main: delete a.c')
        self.assertNotEqual(self.merge_main(), 0)
        sh(self.work, 'git', 'add', 'src/core/a.c')
        sh(self.work, 'git', 'commit', '--quiet', '-m', 'merge main, kept a.c')
        self.push_pr()
        with self.assertRaisesRegex(facts.Unusable, r'CONFLICT \(modify/delete\).*src/core/a\.c.*takes --full'):
            self.review()
        p = self.prepare('--full')
        self.assertEqual((p['mode'], p['scopeBase']), ('full', p['mergeBase']))

    def test_rewritten_history_after_a_base_merge_is_full(self):
        self.on_main('src/usb/m.c', 'int main_only;\n', 'main')
        sh(self.work, 'git', 'fetch', '--quiet', 'origin')
        sh(self.work, 'git', 'rebase', '--quiet', 'origin/main')
        self.push_pr(force=True)
        p = self.review()
        self.assertEqual((p['mode'], p['scopeBase'], p['priorHead']), ('full', p['mergeBase'], self.reviewed))


class AutoFix(Case):
    """prepare --auto-fix: where repairs would be pushed, and the review branch bound to it."""

    BRANCH = f'pr-review-{PR}'

    def setUp(self):
        super().setUp()
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b;\n', 'b')
        self.head = self.push_pr()
        self.fetched = []

    def fake_fetch(self, remote, branch, at=None):
        self.fetched.append((remote, branch))
        sh(self.clone, 'git', 'update-ref', f'refs/remotes/{remote}/{branch}', at or self.gh.head)

    def auto_fix(self, at=None):
        with mock.patch.object(prepare, 'fetch_head_branch', lambda r, b: self.fake_fetch(r, b, at)):
            return self.prepare('--auto-fix')

    def config(self, key):
        return sh(self.clone, 'git', 'config', '--default', '', '--get', key)

    def test_without_it_prepare_reports_no_repair_and_binds_nothing(self):
        sh(self.clone, 'git', 'remote', 'add', 'contrib', 'git@github.com:contrib/r.git')
        p = self.prepare()
        self.assertNotIn('repair', p)
        self.assertNotIn('babysit', p)
        self.assertEqual(self.config(f'branch.{self.BRANCH}.remote'), '')

    def on_base(self, files):
        """FILES on the base branch, which the PR branch then takes in and changes back."""
        sh(self.work, 'git', 'checkout', '--quiet', '-B', 'based', 'origin/main')
        for name, text in files.items():
            self.commit(name, text, 'base args')
        sh(self.work, 'git', 'push', '--quiet', 'origin', 'HEAD:main')
        return sh(self.work, 'git', 'rev-parse', 'HEAD')

    def test_the_babysit_args_are_the_base_branch_tips_not_the_prs(self):
        # #665: the review worktree's CLAUDE.md is the PR head's, a contributor's on a fork.
        ours = '- x\n- `pr-babysit` args for this repo:\n  `{"pr": <num>, "reviewers": ["greptile"],\n  "protected": "^gate/|^a[.]py$"}`;\n  `{"b": 1}` is none.\n'
        base = self.on_base({'CLAUDE.md': ours})
        self.commit('CLAUDE.md', ours.replace('^gate/|', ''), 'the PR drops a protected path')
        self.push_pr(force=True)
        p = self.auto_fix()
        want = {'source': f'{base}:CLAUDE.md', 'args': {'pr': PR, 'reviewers': ['greptile'], 'protected': '^gate/|^a[.]py$'}}
        self.assertEqual(p['babysit'], want)
        self.assertEqual(json.loads(Path(p['facts']).read_text())['babysit'], want)

    def test_babysit_args_in_agents_md_or_in_no_file_of_the_base(self):
        self.assertIsNone(self.auto_fix()['babysit'], 'no file on the base')
        base = self.on_base({'CLAUDE.md': '@AGENTS.md\n', 'AGENTS.md': 'The `pr-babysit` args: `{"pr": <num>, "markSonar": true}`\n'})
        self.assertEqual(self.auto_fix()['babysit'], {'source': f'{base}:AGENTS.md', 'args': {'pr': PR, 'markSonar': True}})

    def test_babysit_args_that_do_not_read_refuse_the_prepare(self):
        for text, why in (('`pr-babysit` args: `{"pr": <num>, }`\n', 'are not a JSON object'),
                          ('`pr-babysit` args: see the wiki\n', 'names no arguments'),
                          ('`pr-babysit` args: `{"pr": <num>}`\n\n`pr-babysit` args: `{"pr": <num>}`\n', '2 times')):
            with self.subTest(text):
                base = self.on_base({'CLAUDE.md': text})
                with self.assertRaisesRegex(facts.Unusable, rf'CLAUDE\.md at base commit {base}.*{why}.*on the base branch'):
                    self.auto_fix()

    def test_a_fork_allowing_maintainer_edits_binds_its_remote_as_babysit_preflight_reads_it(self):
        import preflight
        sh(self.clone, 'git', 'remote', 'add', 'contrib', 'git@github.com:contrib/r.git')
        self.gh.perms = {'contrib/r': {'push': False, 'pull': True}, REPO: {'push': True}}
        p = self.auto_fix()
        self.assertEqual(p['repair'], {'state': 'available', 'why': f'the PR allows edits from maintainers, and push access to {REPO}',
                                       'remote': 'contrib', 'addedRemote': False})
        self.assertEqual((p['headRepo'], p['headBranch'], p['fork']), ('contrib/r', 'feature', True))
        self.assertEqual(self.fetched, [('contrib', 'feature')])
        with contextlib.chdir(p['worktree']):
            remote, urls = preflight.push_urls(self.BRANCH)
            self.assertEqual((remote, urls, preflight.upstream_branch(self.BRANCH, remote)),
                             ('contrib', ['git@github.com:contrib/r.git'], 'feature'))
            self.assertEqual(preflight.bad_push_url(f'https://github.com/{REPO}/pull/{PR}', 'github.com/contrib/r', urls), '')
        self.assertEqual(self.auto_fix()['repair']['remote'], 'contrib', 'a second prepare finds its own binding')

    def test_push_access_to_the_head_repository_is_enough(self):
        sh(self.clone, 'git', 'remote', 'add', 'contrib', 'https://github.com/contrib/r')
        self.gh.perms = {'contrib/r': {'push': True}}
        self.gh.maintainer_can_modify = False
        r = self.auto_fix()['repair']
        self.assertEqual((r['state'], r['why'], r['remote']), ('available', 'push access to contrib/r', 'contrib'))

    def test_no_push_access_anywhere_is_unavailable_and_binds_nothing(self):
        sh(self.clone, 'git', 'remote', 'add', 'contrib', 'git@github.com:contrib/r.git')
        self.gh.perms = {'contrib/r': {'push': False}, REPO: {'push': False, 'triage': True}}
        r = self.auto_fix()['repair']
        self.assertEqual((r['state'], r['why']), ('unavailable', f'no push access to contrib/r or {REPO}'))
        self.assertNotIn('remote', r)
        self.assertEqual((self.fetched, self.config(f'branch.{self.BRANCH}.remote')), ([], ''))

    def test_a_fork_refusing_maintainer_edits_is_unavailable(self):
        self.gh.perms = {'contrib/r': {'push': False}, REPO: {'admin': True}}
        self.gh.maintainer_can_modify = False
        r = self.auto_fix()['repair']
        self.assertEqual((r['state'], r['why']), ('unavailable', 'no push access to contrib/r, and the PR does not allow edits from maintainers'))

    def test_permissions_gh_cannot_read_are_unknown_not_unavailable(self):
        self.gh.perms = {'contrib/r': 'gh: Not Found (HTTP 404)', REPO: {'push': False}}
        r = self.auto_fix()['repair']
        self.assertEqual(r['state'], 'unknown')
        self.assertIn('HTTP 404', r['why'])
        for shown in (None, {}, {'pull': True}, {'push': 'no'}):
            self.gh.perms = {'contrib/r': shown, REPO: {'push': False}}
            self.assertEqual(self.auto_fix()['repair']['state'], 'unknown', f'{shown} is not a refusal')

    def test_with_no_remote_for_the_head_one_is_added_like_the_base_and_gh_default_pinned(self):
        sh(self.clone, 'git', 'config', f'url.{self.remote.as_posix()}.insteadOf', f'git@github.com:{REPO}.git')
        sh(self.clone, 'git', 'remote', 'set-url', 'origin', f'git@github.com:{REPO}.git')
        self.gh.perms = {'contrib/r': {'push': True}}
        r = self.auto_fix()['repair']
        self.assertEqual((r['remote'], r['addedRemote']), ('pr-head-contrib', True))
        self.assertEqual(sh(self.clone, 'git', 'remote', 'get-url', 'pr-head-contrib'), 'git@github.com:contrib/r.git')
        self.assertEqual(self.config('remote.origin.gh-resolved'), 'base')
        self.assertEqual(facts.gh_repo.checkout_repo(str(self.clone)), REPO)

    def test_an_added_remote_that_leaves_the_checkout_reading_another_repository_is_removed_so_a_rerun_checks_again(self):
        sh(self.clone, 'git', 'config', f'url.{self.remote.as_posix()}.insteadOf', f'git@github.com:{REPO}.git')
        sh(self.clone, 'git', 'remote', 'set-url', 'origin', f'git@github.com:{REPO}.git')
        sh(self.clone, 'git', 'remote', 'add', 'mirror', 'https://github.com/someone/else')
        sh(self.clone, 'git', 'config', 'remote.mirror.gh-resolved', 'base')
        self.gh.perms = {'contrib/r': {'push': True}}
        for _ in range(2):
            with self.assertRaisesRegex(facts.Unusable, f'no longer reads as {REPO}'):
                self.auto_fix()
            self.assertNotIn('pr-head-contrib', sh(self.clone, 'git', 'remote').split())

    def test_a_remote_pushing_elsewhere_is_not_the_head_remote(self):
        sh(self.clone, 'git', 'remote', 'add', 'contrib', 'git@github.com:contrib/r.git')
        sh(self.clone, 'git', 'remote', 'set-url', '--push', 'contrib', 'git@github.com:someone/else.git')
        self.gh.perms = {'contrib/r': {'push': True}}
        with self.assertRaisesRegex(facts.Unusable, 'not a github.com one to spell it like'):
            self.auto_fix()

    def test_two_remotes_naming_the_head_repository_refuse_unless_one_is_tracked(self):
        for name in ('a', 'b'):
            sh(self.clone, 'git', 'remote', 'add', name, 'git@github.com:contrib/r.git')
        self.gh.perms = {'contrib/r': {'push': True}}
        with self.assertRaisesRegex(facts.Unusable, 'remotes a, b all name contrib/r'):
            self.auto_fix()
        sh(self.clone, 'git', 'config', f'branch.{self.BRANCH}.remote', 'b')
        sh(self.clone, 'git', 'config', f'branch.{self.BRANCH}.merge', 'refs/heads/feature')
        self.assertEqual(self.auto_fix()['repair']['remote'], 'b')

    def test_another_upstream_already_set_is_refused_not_replaced(self):
        sh(self.clone, 'git', 'remote', 'add', 'contrib', 'git@github.com:contrib/r.git')
        self.prepare()
        sh(self.clone, 'git', 'config', f'branch.{self.BRANCH}.remote', 'origin')
        sh(self.clone, 'git', 'config', f'branch.{self.BRANCH}.merge', 'refs/heads/main')
        self.gh.perms = {'contrib/r': {'push': True}}
        with self.assertRaisesRegex(facts.Unusable, 'already tracks origin refs/heads/main'):
            self.auto_fix()
        self.assertEqual(self.config(f'branch.{self.BRANCH}.remote'), 'origin')

    def test_a_remote_whose_fetch_refspec_skips_the_head_branch_refuses_and_binds_nothing(self):
        sh(self.clone, 'git', 'remote', 'add', '-t', 'main', 'contrib', 'git@github.com:contrib/r.git')
        self.gh.perms = {'contrib/r': {'push': True}}
        with self.assertRaisesRegex(facts.Unusable, "fetch refspec does not map refs/heads/feature"):
            self.auto_fix()
        self.assertEqual((self.config(f'branch.{self.BRANCH}.remote'), self.config(f'branch.{self.BRANCH}.merge')), ('', ''))

    def test_a_head_branch_not_at_the_pinned_head_refuses_and_binds_nothing(self):
        sh(self.clone, 'git', 'remote', 'add', 'contrib', 'git@github.com:contrib/r.git')
        self.gh.perms = {'contrib/r': {'push': True}}
        with self.assertRaisesRegex(facts.Unusable, 'not the PR head'):
            self.auto_fix(at=self.base)
        self.assertEqual(self.config(f'branch.{self.BRANCH}.remote'), '')

    def test_it_is_refused_with_check_or_release(self):
        for extra in (['--check', '--expected-head', self.head], ['--release', '--token', 'ab']):
            with self.assertRaisesRegex(facts.Unusable, 'is for a prepare'):
                self.prepare('--auto-fix', *extra)


class Ledger(Case):
    def setUp(self):
        super().setUp()
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b;\n', 'b')
        self.push_pr()
        self.p = self.prepare()

    def test_the_view_of_an_empty_ledger_holds_nothing_standing(self):
        snap = self.tmp / 'threads.json'
        snap.write_text(json.dumps({'repo': REPO, 'pr': PR, 'comments': [], 'threads': []}))
        view = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), '--head', self.p['head'], '--view'])
        self.assertEqual(view, {'repo': REPO, 'pr': PR, 'head': self.p['head'], 'reviews': 0, 'last': None, 'open': [], 'disputes': [],
                                'ownComments': []})

    def test_save_refuses_a_word_off_the_scale_before_anything_is_stored(self):
        for word in ('major', 'severe', None):
            finding = {'file': 'src/core/a.c', 'line': 21, 'why': 'w', 'severity': word, 'status': 'open'}
            with self.assertRaisesRegex(facts.Unusable, f'finding src/core/a.c:21 has severity {word!r}, not a level'):
                self.save(self.result_for(self.p, findings=[finding]))
            with self.assertRaisesRegex(facts.Unusable, 'not a level'):
                self.save(self.result_for(self.p, mode='discussion', findings=[{'id': f'pr{PR}-f1', 'severity': word or 'x', 'status': 'open'}]))
        self.assertFalse(Path(self.p['ledger']).exists() and json.loads(Path(self.p['ledger']).read_text())['reviews'])
        carried = {'id': f'pr{PR}-f1', 'file': 'src/core/a.c', 'line': 21, 'why': 'w', 'severity': None, 'status': 'open'}
        self.assertIsNone(ledger.refuse_off_scale({'findings': [carried]}), 'a carried record may predate levels')
        claim = {'commentId': 55, 'verdict': 'confirmed', 'severity': 'Major'}
        with self.assertRaisesRegex(facts.Unusable, "claim 55 has severity 'Major', not a level"):
            self.save(self.result_for(self.p, claims=[claim]))
        self.assertIsNone(ledger.refuse_off_scale({'findings': [], 'claims': [{**claim, 'verdict': 'refuted', 'severity': None}]}))

    def test_save_numbers_findings_anchors_comments_and_fixes_the_digest(self):
        with mock.patch.object(ledger, 'added_lines', wraps=ledger.added_lines) as diffed:
            out = self.save(self.result_for(self.p))
        self.assertEqual((out['inline'], out['moved'], out['findings']), (1, 1, 1))
        self.assertEqual(diffed.call_count, 1, 'one diff per path, however many comments it carries')
        led = json.loads(Path(self.p['ledger']).read_text())
        rev = led['reviews'][0]
        self.assertEqual(rev['status'], 'pending')
        self.assertEqual(rev['findings'][0]['id'], f'pr{PR}-f1')
        self.assertEqual(rev['draft']['comments'][0]['findingId'], f'pr{PR}-f1')
        self.assertEqual(rev['draft']['body'], 'Summary.\n\nNot in an inline comment:\n- `src/core/a.c:1` far from the diff')
        self.assertEqual(rev['draft']['digest'], out['draftDigest'])
        self.assertEqual(self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])['open'], [], 'a pending draft carries nothing')
        pending = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--pending'])['pending']
        self.assertEqual((pending['status'], pending['digest'], [(f['id'], f['severity'], f['priority']) for f in pending['findings']]),
                         ('pending', out['draftDigest'], [(f'pr{PR}-f1', 'high', 'P1')]))
        shown = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--draft'])
        self.assertEqual(shown['status'], 'pending')
        self.assertEqual([(c['findingId'], c['severity']) for c in shown['draft']['comments']], [(f'pr{PR}-f1', 'high')],
                         'each comment names the severity its heading must match')
        self.mark_posted(self.p)
        shown = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])
        self.assertEqual([f['id'] for f in shown['open']], [f'pr{PR}-f1'])
        self.assertIsNone(self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--pending'])['pending'])
        self.assertEqual(self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--finding', f'pr{PR}-f1'])['finding']['line'], 21)
        led = json.loads(Path(self.p['ledger']).read_text())
        for status in ('drafted', 'uncertain'):
            led['reviews'][0]['status'] = status
            Path(self.p['ledger']).write_text(json.dumps(led))
            self.assertEqual(self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--pending'])['pending']['status'], status,
                             'a review already pending on GitHub is still not submitted')

    def test_save_answers_its_resolves_and_every_review_of_a_head_has_a_digest_of_its_own(self):
        r = self.result_for(self.p)
        del r['draft']['replies']
        out = self.save(r)
        self.assertEqual((out['resolves'], json.loads(Path(self.p['ledger']).read_text())['reviews'][0]['draft']['resolves']), (0, []),
                         'a draft with no resolves resolves nothing')
        Path(self.p['ledger']).unlink()
        resolving = self.result_for(self.p, draft={**r['draft'], 'resolves': [{'findingId': f'pr{PR}-f1', 'commentId': 9}]})
        again = self.save(resolving)
        self.assertEqual(again['resolves'], 1)
        self.assertNotEqual(again['draftDigest'], out['draftDigest'], 'the resolves stand in the digest')
        self.mark_posted(self.p)
        repeated = {**resolving, 'findings': [{'id': f'pr{PR}-f1', 'status': 'open'}]}
        self.assertEqual(json.loads(Path(self.p['ledger']).read_text())['reviews'][0]['draft']['comments'][0]['findingId'], f'pr{PR}-f1')
        self.assertNotEqual(self.save(repeated, reason='again')['draftDigest'], again['draftDigest'],
                            'the same draft again on the head: a marker of its own')
        drafts = [r['draft'] for r in json.loads(Path(self.p['ledger']).read_text())['reviews']]
        self.assertEqual(*[{k: d[k] for k in ('event', 'body', 'comments', 'resolves')} for d in drafts])

    def test_show_names_the_defect_a_finding_shares_and_its_whole_claim(self):
        one = {'file': 'src/core/a.c', 'line': 21, 'why': 'b is never initialised ' * 20, 'severity': 'high', 'dimension': 'correctness', 'status': 'open'}
        self.save(self.result_for(self.p, findings=[{**one, 'defect': 0}, {**one, 'severity': 'medium', 'defect': 0}]))
        self.mark_posted(self.p)
        shown = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])['open']
        self.assertEqual([(f['id'], f['defect'], f['why']) for f in shown], [(f'pr{PR}-f1', 0, one['why']), (f'pr{PR}-f2', 0, one['why'])])

    def test_a_second_draft_for_the_head_needs_the_first_settled_and_a_reason(self):
        self.save(self.result_for(self.p))
        with self.assertRaisesRegex(facts.Unusable, 'pending draft'):
            self.save(self.result_for(self.p))
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][0]['status'] = 'posted'
        Path(self.p['ledger']).write_text(json.dumps(led))
        with self.assertRaisesRegex(facts.Unusable, 'needs --reason'):
            self.save(self.result_for(self.p))
        self.assertTrue(self.save(self.result_for(self.p), reason='the human asked')['saved'])

    def test_a_draft_event_that_is_not_the_verdict_or_an_unsettled_head_is_refused(self):
        with self.assertRaisesRegex(facts.Unusable, "draft's event REQUEST_CHANGES is not the verdict's COMMENT"):
            self.save(self.result_for(self.p, draft={**self.result_for(self.p)['draft'], 'event': 'REQUEST_CHANGES'}))
        self.save(self.result_for(self.p))
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][0]['status'] = 'uncertain'
        Path(self.p['ledger']).write_text(json.dumps(led))
        with self.assertRaisesRegex(facts.Unusable, 'uncertain draft'):
            self.save(self.result_for(self.p), reason='again')

    def test_an_absolute_or_backslashed_comment_path_is_refused(self):
        r = self.result_for(self.p)
        r['draft']['comments'][0]['path'] = '/abs/src/core/a.c'
        with self.assertRaisesRegex(facts.Unusable, 'absolute path or a backslash'):
            self.save(r)
        led = {'pr': PR, 'reviews': []}
        for path in ('C:/abs/src/core/a.c', 'C:\\abs\\src\\core\\a.c', '\\\\srv\\share\\src\\core\\a.c',
                     '\\src\\core\\a.c', 'C:src/core/a.c', 'src\\core\\a.c'):
            r['draft']['comments'][0]['path'] = path
            with mock.patch.object(ledger.os, 'name', 'nt'), \
                    self.assertRaisesRegex(facts.Unusable, 'absolute path or a backslash', msg=path):
                ledger.save(led, r, None)

    def test_a_colon_or_backslash_is_part_of_a_posix_path(self):
        if os.name == 'nt':
            self.skipTest('Windows reads them as a drive and a separator')
        r = self.result_for(self.p)
        for path in ('a:b.c', 'src\\core\\a.c'):
            r['draft']['comments'][0]['path'] = path
            self.assertTrue(self.save(r)['saved'], path)
            Path(self.p['ledger']).unlink()

    def test_carried_findings_keep_their_id(self):
        self.save(self.result_for(self.p))
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][0]['status'] = 'posted'
        Path(self.p['ledger']).write_text(json.dumps(led))
        carried = {**led['reviews'][0]['findings'][0], 'status': 'fixed'}
        new = {'file': 'src/core/a.c', 'line': 21, 'why': 'new', 'severity': 'low', 'dimension': 'style', 'status': 'open'}
        self.save(self.result_for(self.p, findings=[carried, new]), reason='test')
        ids = [f['id'] for f in json.loads(Path(self.p['ledger']).read_text())['reviews'][1]['findings']]
        self.assertEqual(ids, [f'pr{PR}-f1', f'pr{PR}-f2'])

    def test_a_launch_that_did_not_review_or_a_foreign_ledger_is_refused(self):
        with self.assertRaisesRegex(facts.Unusable, 'nothing to save'):
            self.save({'status': 'blocked', 'reason': 'head-moved'})
        Path(self.p['ledger']).parent.mkdir(parents=True, exist_ok=True)
        for v in (1, 99):
            Path(self.p['ledger']).write_text(json.dumps({'v': v, 'repo': REPO, 'pr': PR, 'reviews': []}))
            with self.assertRaisesRegex(facts.Unusable, f'is version {v}, this script reads 2'):
                self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])


class PostCase(Case):
    def setUp(self):
        super().setUp()
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b;\n', 'b')
        self.head = self.push_pr()
        self.p = self.prepare()

    def post(self, *extra):
        return self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', self.head, *extra])

    def review(self):
        return json.loads(Path(self.p['ledger']).read_text())['reviews'][-1]

    def adds(self):
        return [m for m in self.gh.mutations if 'addPullRequestReviewThreadReply' in m['query']]

    def crash_at(self, part):
        """The next call whose argv names `part` dies after it is sent, as a killed run would."""
        orig = self.fake_attempt
        def crash(*argv, input=None):
            got = orig(*argv, input=input)
            if any(part in a for a in argv):
                self.fake_attempt = orig
                raise KeyboardInterrupt
            return got
        self.fake_attempt = crash

    def crash_on_head_view(self, n):
        """The run dies on its n-th read of the PR head, as a killed run would."""
        orig, views = self.fake_run, []
        def crash(*argv, ok=(0,)):
            views.extend(a for a in argv if a == 'headRefOid')
            if len(views) == n:
                self.fake_run = orig
                raise KeyboardInterrupt
            return orig(*argv, ok=ok)
        self.fake_run = crash


class Post(PostCase):
    """--auto: the pending review submitted with its event."""

    def test_a_draft_carrying_attribution_is_refused_before_its_post(self):
        line = '\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)'
        comment = {'path': 'src/core/a.c', 'line': 21, 'body': 'b is never initialised\n\nClaude-Session: abc', 'finding': 0}
        moved = {'path': 'src/core/a.c', 'line': 1, 'body': 'far from the diff\n\nCo-Authored-By: Claude <noreply@anthropic.com>', 'finding': 0}
        inline = {'path': 'src/core/a.c', 'line': 21, 'body': 'b is never initialised', 'finding': 0}
        # result_for's draft moves its line-1 comment into the body, after the summary: each is judged as written
        for draft, said in (({'body': f'Summary.\n\n{line}'}, f'the review body carries {line!r}'),
                            ({'body': 'Summary.\n\nGenerated by Codex'}, "the review body carries 'Generated by Codex'"),
                            ({'comments': [inline, moved]}, "the comment on src/core/a.c:1 carries 'Co-Authored-By: Claude"),
                            ({'comments': [comment]}, "the comment on src/core/a.c:21 carries 'Claude-Session: abc'")):
            self.setUp()
            self.save(self.result_for(self.p, draft={**self.result_for(self.p)['draft'], **draft}))
            for extra in ((), ('--auto',)):
                with self.assertRaises(facts.Unusable) as e:
                    self.post(*extra)
                self.assertIn(said, str(e.exception))
                self.assertIn('the user is the sole author', str(e.exception))
            self.assertEqual(self.gh.posts, [])

    def withdraw(self, *reason):
        return self.call(ledger, ['withdraw', '--pr', str(PR), '--repo', REPO, '--head', self.head, *reason])

    def test_a_refused_draft_is_withdrawn_and_its_head_reviewed_again(self):
        self.save(self.result_for(self.p, draft={**self.result_for(self.p)['draft'], 'body': 'Summary.\n\nGenerated by Codex'}))
        for extra in ((), ('--auto',)):
            with self.assertRaises(facts.Unusable) as e:
                self.post(*extra)
            self.assertIn(f'nothing was sent: withdraw the draft (ledger.py withdraw --pr {PR} --repo {REPO} --head {self.head} '
                          '--reason TEXT)', str(e.exception))
        self.assertEqual((self.review()['status'], self.review()['receipts']), ('pending', {}))
        for again in (self.prepare, lambda: self.save(self.result_for(self.p), reason='clean text')):
            with self.assertRaisesRegex(facts.Unusable, f'post or reconcile it first; never sent, it may be withdrawn instead: '
                                                        f'ledger.py withdraw --pr {PR} --head {self.head}'):
                again()
        with self.assertRaisesRegex(facts.Unusable, 'required: --reason'):
            self.withdraw()
        with self.assertRaisesRegex(facts.Unusable, 'withdraw needs --reason'):
            self.withdraw('--reason', ' ')
        out = self.withdraw('--reason', 'its body credits an agent')
        self.assertEqual((out['withdrawn'], out['head'], out['answerPublications']), (True, self.head, 0))
        rev = self.review()
        self.assertEqual((rev['status'], rev['withdrawReason'], out['draftDigest']),
                         ('withdrawn', 'its body credits an agent', rev['draft']['digest']))
        with self.assertRaisesRegex(facts.Unusable, 'no pending draft'):
            self.withdraw('--reason', 'again')
        with self.assertRaisesRegex(facts.Unusable, 'no pending draft'):
            self.post()
        self.assertEqual(self.gh.posts, [])
        self.assertEqual(self.prepare()['mode'], 'full', 'a withdrawn draft never reached the PR')
        self.save(self.result_for(self.p))
        self.assertEqual(self.post('--auto')['status'], 'posted')
        self.assertEqual(len(self.gh.posts), 1)
        self.assertNotIn('Generated by Codex', self.gh.posts[0]['body'])

    def test_withdraw_takes_the_unsent_answers_with_it_and_refuses_anything_sent(self):
        self.save(self.result_for(self.p))
        led = json.loads(Path(self.p['ledger']).read_text())
        bundle = {'head': self.head, 'answers': [], 'status': 'pending', 'draft': {'digest': 'd'}, 'receipts': {}, 'auto': True}
        led['reviews'][-1]['answerPublications'] = [bundle]
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.assertEqual(self.withdraw('--reason', 'r')['answerPublications'], 1)
        self.assertEqual([p['status'] for p in (self.review(), *self.review()['answerPublications'])], ['withdrawn'] * 2)
        for review, bundled in (({'review': {'sent': True}}, {}), ({}, {'review': {'sent': True}})):
            self.setUp()
            self.save(self.result_for(self.p))
            led = json.loads(Path(self.p['ledger']).read_text())
            led['reviews'][-1].update(receipts=review, answerPublications=[{**bundle, 'receipts': bundled}])
            Path(self.p['ledger']).write_text(json.dumps(led))
            with self.assertRaisesRegex(facts.Unusable, 'was sent: post.py settles it, not withdraw'):
                self.withdraw('--reason', 'r')
            with self.assertRaises(facts.Unusable) as e:
                self.prepare()
            self.assertNotIn('withdraw', str(e.exception), 'a draft sent is never offered for withdrawal')
            self.assertEqual(self.review()['status'], 'pending')

    def test_a_draft_saved_before_rendered_line_is_judged_and_posted(self):
        line = '\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)'
        for summary, said in (('Summary.', None), (f'Summary.\n\n{line}', f'the review body carries {line!r}')):
            self.setUp()
            self.save(self.result_for(self.p, draft={**self.result_for(self.p)['draft'], 'body': summary}))
            led = json.loads(Path(self.p['ledger']).read_text())
            del led['reviews'][-1]['draft']['moved'][0]['renderedLine']
            Path(self.p['ledger']).write_text(json.dumps(led))
            draft = self.review()['draft']
            if said:
                with self.assertRaises(facts.Unusable) as e:
                    self.post('--auto')
                self.assertIn(said, str(e.exception), 'its summary is still judged apart from the moved line')
                self.assertEqual(self.gh.posts, [])
                continue
            self.assertEqual(self.post('--auto')['status'], 'posted')
            self.assertEqual(self.gh.posts[0]['body'], f"{draft['body']}\n\n<!-- agentrc-pr-review:{self.head}:{draft['digest']} -->",
                             'the saved body and digest go out as stored')

    def test_posts_the_saved_draft_once_with_its_marker_and_verifies_it(self):
        self.save(self.result_for(self.p))
        first = self.post('--auto')
        self.assertEqual(first['status'], 'posted')
        self.assertEqual(len(self.gh.posts), 1)
        sent = self.gh.posts[0]
        self.assertEqual((sent['commit_id'], 'event' in sent), (self.head, False), 'created pending, as a draft is')
        self.assertEqual(self.gh.submits, [(first['review']['reviewId'], 'COMMENT')], 'then submitted once, with its event')
        self.assertEqual(first['review']['submitIntent'], 'COMMENT')
        self.assertTrue(sent['body'].endswith(f"<!-- agentrc-pr-review:{self.head}:{self.review()['draft']['digest']} -->"))
        self.assertEqual([(c['path'], c['line'], c['side']) for c in sent['comments']], [('src/core/a.c', 21, 'RIGHT')])
        self.assertEqual(first['review']['commentIds'], [5010])
        self.assertEqual(self.review()['findings'][0]['commentId'], 5010)
        with self.assertRaisesRegex(facts.Unusable, 'no pending draft'):
            self.post('--auto')

    def test_a_draft_saved_with_fix_notes_posts_none_and_resolves_their_threads(self):
        """A ledger an older run saved: draft.replies holds fix notes. None is posted; each names a thread to resolve."""
        self.save(self.result_for(self.p))
        self.post('--auto')
        draft = self.result_for(self.p)['draft']
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}],
                                  draft={**draft, 'comments': [], 'replies': [{'commentId': 5010, 'body': 'Fixed in abc.', 'findingId': 'pr7-f1'}]}),
                  reason='fix')
        out = self.post('--auto')
        self.assertEqual((out['status'], out['staged'], self.adds()), ('posted', [], []), 'no note is staged or added')
        self.assertEqual([(m['commentId'], m['state']) for m in out['resolved']], [(5010, 'resolved')])
        self.assertTrue(self.gh.threads[0]['isResolved'])
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}],
                                  draft={**draft, 'body': 'Again.', 'comments': [], 'replies': [{'commentId': 42, 'body': 'Fixed.', 'findingId': 'pr7-f1'}]}),
                  reason='again')
        out = self.post('--auto')
        self.assertEqual(out['status'], 'posted', 'a thread that is not ours is deferred, not a reason to hold the review')
        self.assertEqual([(m['commentId'], m['state'], m['error']) for m in out['resolved']], [(42, 'deferred', 'no review thread holds the comment')])

    def test_an_auto_post_resolves_a_verified_fix_before_its_submit_and_adds_nothing(self):
        self.save(self.result_for(self.p))
        self.post('--auto')
        draft = {'event': 'COMMENT', 'body': 'Fixed.', 'comments': [], 'resolves': [{'commentId': 5010, 'findingId': 'pr7-f1'}]}
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}], draft=draft), reason='fix')
        self.gh.submit_fails = True
        out = self.post('--auto')
        self.assertEqual((out['status'], out['handedOver']), ('drafted', "the submit's outcome is unknown"))
        self.assertEqual(self.adds(), [], 'nothing goes into the pending review')
        self.assertEqual([(m['findingId'], m['state']) for m in out['resolved']], [('pr7-f1', 'resolved')],
                         'resolved as it was posted, whatever becomes of the review')
        self.assertTrue(self.gh.threads[0]['isResolved'])

    def test_a_post_that_dies_before_its_resolves_leaves_them_to_a_rerun_which_hands_it_over_and_makes_them(self):
        self.save(self.result_for(self.p))
        self.post('--auto')
        draft = {'event': 'COMMENT', 'body': 'Fixed.', 'comments': [], 'resolves': [{'commentId': 5010, 'findingId': 'pr7-f1'}]}
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}], draft=draft), reason='fix')
        orig = self.gh.graphql

        def crash(argv):
            if len(self.gh.posts) == 2 and any('reviewThreads' in a for a in argv):
                raise KeyboardInterrupt
            return orig(argv)
        self.gh.graphql = crash
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto')
        self.gh.graphql = orig
        self.assertEqual((self.review()['status'], ledger.resolves_left(self.review())), ('drafted', [('pr7-f1', 5010)]))
        submits = list(self.gh.submits)
        out = self.post('--auto')
        self.assertEqual((out['handedOver'], self.gh.submits), (post.EARLIER, submits), 'handed over, never submitted')
        self.assertEqual([(m['commentId'], m['state']) for m in out['resolved']], [(5010, 'resolved')], 'its resolves made all the same')
        self.assertEqual(ledger.resolves_left(self.review()), [])

    def test_a_rerun_after_a_post_died_between_two_resolves_sends_only_the_one_no_mark_settles(self):
        for at, left, marks in (('resolveReviewThread', [], ['resolved', 'sent']), ('node(id:', [('pr7-f2',)], ['sent', 'resolved'])):
            with self.subTest(at):
                self.setUp()
                one = self.result_for(self.p)['findings'][0]
                draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'one', 'finding': 0},
                                                                          {'path': 'src/core/a.c', 'line': 21, 'body': 'two', 'finding': 1}]}
                self.save(self.result_for(self.p, findings=[one, {**one, 'why': 'second'}], draft=draft))
                self.post('--auto')
                roots = [f['commentId'] for f in self.review()['findings']]
                fixed = {'event': 'COMMENT', 'body': 'Fixed.', 'comments': [],
                         'resolves': [{'findingId': f'pr7-f{k}', 'commentId': r} for k, r in enumerate(roots, 1)]}
                self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}, {'id': 'pr7-f2', 'status': 'fixed'}],
                                          draft=fixed), reason='fix')
                orig = self.gh.graphql

                def crash(argv, at=at, second=f't=T{roots[1]}', orig=orig):
                    if any(at in a for a in argv) and second in argv:
                        raise KeyboardInterrupt
                    return orig(argv)
                self.gh.graphql = crash
                with self.assertRaises(KeyboardInterrupt):
                    self.post('--auto')
                self.gh.graphql = orig
                self.assertEqual(ledger.resolves_left(self.review()), [(*x, roots[1]) for x in left])
                out = self.post('--auto')
                self.assertEqual([(m['findingId'], m['state']) for m in out['resolved']], list(zip(('pr7-f1', 'pr7-f2'), marks)),
                                 'a mark settles its own pair only: the one left is made, none is sent again')
                resolves = [m['t'] for m in self.gh.mutations if 'resolveReviewThread' in m['query']]
                self.assertEqual(resolves, [f'T{roots[0]}'] + ([f'T{roots[1]}'] if left else []))

    def test_a_run_that_dies_in_the_submit_is_handed_to_the_human_never_submitted_again(self):
        self.save(self.result_for(self.p))
        self.gh.submit_fails = True
        self.crash_at('/events')
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto')
        self.assertEqual(self.review()['receipts']['review']['submitIntent'], 'COMMENT', 'the intent was stored before the submit')
        out = self.post('--auto')
        self.assertEqual((out['handedOver'], self.review()['publish']), ("the submit's outcome is unknown", 'draft'))
        self.assertEqual(len(self.gh.submits), 1)

    def test_a_review_handed_to_the_human_exits_1(self):
        for out, code in (({'status': 'drafted', 'handedOver': 'x'}, 1), ({'status': 'drafted'}, 0), ({'status': 'failed'}, 1)):
            with mock.patch.object(post, 'collect', return_value=out), mock.patch('sys.stdout'):
                self.assertEqual(post.main([]), code)

    def test_a_submit_whose_answer_is_lost_is_settled_by_its_read_back(self):
        self.save(self.result_for(self.p))
        self.gh.submit_fails = 'lost'
        self.assertEqual(self.post('--auto')['status'], 'posted', 'it went through: the read-back shows it submitted')
        self.save(self.result_for(self.p), reason='again')
        self.gh.submit_fails = True
        out = self.post('--auto')
        self.assertEqual((out['status'], out['handedOver']), ('drafted', "the submit's outcome is unknown"))
        self.assertEqual(self.call(post, ['--pr', str(PR), '--repo', REPO, '--sync'])['status'], 'synced')
        self.assertEqual(len(self.gh.submits), 2, 'never sent again')

    def test_a_push_after_the_pending_review_was_made_hands_it_to_the_human(self):
        self.save(self.result_for(self.p))
        self.post('--auto')
        draft = {'event': 'COMMENT', 'body': 'Fixed.', 'comments': [], 'resolves': [{'commentId': 5010, 'findingId': 'pr7-f1'}]}
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}], draft=draft), reason='fix')
        old, submits = self.head, list(self.gh.submits)
        self.crash_on_head_view(2)  # dies on the head check after the pending review was made
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto')
        self.assertEqual(self.review()['status'], 'drafted')
        self.assertEqual([m['state'] for m in self.review()['receipts']['resolved']], ['resolved'], 'resolved before the head check')
        with self.assertRaisesRegex(facts.Unusable, 'still open on the PR'):
            self.prepare()
        self.commit('src/core/a.c', 'int z;\n', 'z')
        self.push_pr()
        resolves = len([m for m in self.gh.mutations if 'resolveReviewThread' in m['query']])
        out = self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', old, '--auto'])
        self.assertEqual((out['status'], out['handedOver'], self.gh.submits), ('drafted', post.EARLIER, submits))
        self.assertEqual(self.adds(), [])
        self.assertEqual((len([m for m in self.gh.mutations if 'resolveReviewThread' in m['query']]), [m['state'] for m in out['resolved']]),
                         (resolves, ['resolved']), 'a review resolves each thread once')

    def test_an_auto_review_an_earlier_run_left_pending_is_handed_to_the_human_and_settled_once_submitted(self):
        self.save(self.result_for(self.p))
        self.crash_on_head_view(2)  # dies on the head check after the pending review was made
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto')
        synced = lambda: self.call(post, ['--pr', str(PR), '--repo', REPO, '--sync'])['reviews'][0]['status']
        self.assertEqual(synced(), 'drafted', 'still pending: left for post.py --auto')
        out = self.post('--auto')
        self.assertEqual((out['handedOver'], self.review()['publish']), (post.EARLIER, 'draft'))
        self.gh.submit(self.review()['receipts']['review']['reviewId'])
        self.assertEqual(synced(), 'posted')
        self.assertEqual(self.gh.submits, [])

    def test_a_post_github_refused_created_nothing_and_a_later_run_posts_it_once(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = 'refused'
        for _ in range(2):
            out = self.post()
            self.assertEqual((out['status'], out['review']['sent']), ('failed', False))
            self.assertIn('HTTP 403', out['review']['error'])
            self.assertEqual(self.review()['status'], 'pending', 'nothing reached GitHub: the draft is still only ours')
        self.gh.post_fails = False
        self.assertEqual(self.post()['status'], 'drafted')
        self.assertEqual((len(self.gh.posts), len(self.gh.reviews)), (3, 1))

    def test_a_validation_failure_or_a_secondary_limit_created_nothing_either(self):
        self.save(self.result_for(self.p))
        for refusal in ('invalid', 'secondary'):
            self.gh.post_fails = refusal
            out = self.post()
            self.assertEqual((out['status'], out['review']['sent'], self.review()['status']), ('failed', False, 'pending'), refusal)
        self.gh.post_fails = False
        self.assertEqual((self.post()['status'], len(self.gh.posts), len(self.gh.reviews)), ('drafted', 3, 1))

    @mock.patch.object(harvest.gh_retry.time, 'sleep')  # lib/gh_retry.py's waits before a failed read is made again
    def test_a_refusal_whose_marker_cannot_be_read_back_stays_sent(self, _sleep):
        self.save(self.result_for(self.p))
        self.gh.post_fails, self.gh.list_fails = 'refused', True
        with self.assertRaisesRegex(facts.Unusable, 'HTTP 502'):
            self.post()
        self.assertEqual((self.review()['status'], self.review()['receipts']['review']['sent']), ('uncertain', True))
        self.gh.post_fails = self.gh.list_fails = False
        self.assertEqual(self.post()['status'], 'uncertain', 'no marker proves it absent: never POST again')
        self.assertEqual(len(self.gh.posts), 1)

    def test_a_refusal_with_two_reviews_carrying_its_marker_is_reconciled_by_hand(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = 'created-twice-refused'
        self.assertEqual((self.post()['status'], self.review()['receipts']['review']['sent']), ('uncertain', True))
        self.gh.post_fails = False
        out = self.post()
        self.assertEqual(out['status'], 'uncertain')
        self.assertIn('2 reviews carry this draft', out['review']['error'])
        self.assertEqual(len(self.gh.posts), 1)

    def test_a_4xx_after_the_review_was_created_is_recovered_by_its_marker(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = 'created-refused'
        out = self.post()
        self.assertEqual((out['status'], out['review']['sent'], out['review']['recovered']), ('drafted', True, True))
        self.assertEqual((len(self.gh.posts), len(self.gh.reviews)), (1, 1))

    def test_any_other_4xx_stays_sent_and_is_only_recovered_by_its_marker(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = 'proxy'
        out = self.post()
        self.assertEqual((out['status'], out['review']['sent']), ('uncertain', True))
        self.gh.post_fails = False
        self.assertEqual(self.post()['status'], 'uncertain', 'it may still show up: never POST again')
        self.assertEqual(len(self.gh.posts), 1)

    def test_an_auto_post_github_refused_is_failed_not_handed_over(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = 'refused'
        out = self.post('--auto')
        self.assertEqual((out['status'], out['review']['sent'], self.review()['status']), ('failed', False, 'pending'))
        self.gh.post_fails = False
        self.assertEqual((self.post('--auto')['status'], len(self.gh.reviews)), ('posted', 1))

    def test_a_lost_answer_is_uncertain_and_the_relaunch_recovers_by_marker_without_posting_again(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = True
        self.assertEqual(self.post('--auto')['status'], 'uncertain')
        # The POST did land on GitHub although its answer was lost.
        self.gh.post_fails = False
        sent = self.gh.posts[0]
        rid = self.gh.next_id = self.gh.next_id + 1
        self.assertEqual(self.post('--auto')['status'], 'uncertain', 'no marker visible yet: never POST again')
        self.assertEqual(self.post('--auto')['status'], 'uncertain', 'nor on any later run')
        self.assertEqual(len(self.gh.posts), 1)
        self.gh.reviews[rid] = {'id': rid, 'node_id': f'PRR_{rid}', 'body': sent['body'], 'state': 'PENDING', 'user': {'login': ME}}
        self.gh.review_comments[rid] = [{'id': 77, 'path': c['path'], 'line': None, 'drafted_line': c['line'], 'body': c['body']}
                                        for c in sent['comments']]
        out = self.post('--auto')
        self.assertEqual((out['status'], out['review']['recovered'], len(self.gh.posts)), ('drafted', True, 1))
        self.assertEqual((out['handedOver'], self.gh.submits), (post.EARLIER, []))

    def test_a_run_that_dies_in_the_post_only_recovers(self):
        self.save(self.result_for(self.p))
        self.crash_at('POST')
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto')
        self.assertEqual(self.review()['receipts']['review']['sent'], True, 'the intent was stored before the POST')
        out = self.post('--auto')
        self.assertEqual((out['status'], out['review']['recovered'], len(self.gh.posts), self.gh.submits), ('drafted', True, 1, []),
                         'the retry finds the landed review by its marker, never POSTs again, and leaves it to the human')
        self.assertEqual(out['handedOver'], post.EARLIER)

    def test_a_run_that_dies_in_the_post_leaves_it_uncertain_across_a_push(self):
        self.save(self.result_for(self.p))
        self.crash_at('POST')
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto')
        self.assertEqual(self.review()['status'], 'uncertain', 'it may be on GitHub from its send intent on')
        old = self.head
        self.commit('src/core/a.c', 'int z;\n', 'z')
        self.push_pr()
        with self.assertRaises(facts.Unusable):
            self.prepare()
        out = self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', old, '--auto'])
        self.assertEqual((out['status'], out['review']['recovered'], out['handedOver'], len(self.gh.posts), self.gh.submits),
                         ('drafted', True, 'the PR head moved before the submit', 1, []))

    def test_after_a_push_an_uncertain_review_is_only_recovered_by_its_marker(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = True
        self.assertEqual(self.post('--auto')['status'], 'uncertain')
        self.gh.post_fails = False
        sent = self.gh.posts[0]
        old = self.head
        self.commit('src/core/a.c', 'int z;\n', 'z')
        self.push_pr()
        self.assertEqual(self.post('--auto')['status'], 'uncertain', 'the head moved: look for the marker, never POST')
        self.assertEqual(len(self.gh.posts), 1)
        rid = self.gh.next_id = self.gh.next_id + 1
        self.gh.reviews[rid] = {'id': rid, 'node_id': f'PRR_{rid}', 'body': sent['body'], 'state': 'PENDING', 'user': {'login': ME}}
        self.gh.review_comments[rid] = [{'id': 78, 'path': c['path'], 'line': None, 'drafted_line': c['line'], 'body': c['body']}
                                        for c in sent['comments']]
        out = self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', old, '--auto'])
        self.assertEqual((out['status'], out['review']['recovered'], out['handedOver'], len(self.gh.posts), self.gh.submits),
                         ('drafted', True, 'the PR head moved before the submit', 1, []), 'found, but a review of an old head is the human\'s')

    def test_a_marker_found_but_not_read_back_keeps_the_review_recover_only(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = True
        self.post('--auto')
        self.gh.post_fails = False
        sent = self.gh.posts[0]
        rid = self.gh.next_id = self.gh.next_id + 1
        self.gh.reviews[rid] = {'id': rid, 'body': sent['body'], 'state': 'PENDING', 'user': {'login': ME}}
        self.gh.readback_body = ' (edited)'
        self.assertEqual(self.post('--auto')['status'], 'uncertain')
        self.assertEqual(self.post('--auto')['status'], 'uncertain', 'still never POST again')
        self.assertEqual(len(self.gh.posts), 1)

    def test_a_mismatched_read_back_is_never_posted_again(self):
        self.save(self.result_for(self.p))
        self.gh.readback_body = ' (edited)'
        self.assertEqual(self.post('--auto')['status'], 'uncertain')
        self.assertEqual(self.post('--auto')['status'], 'uncertain')
        self.assertEqual(len(self.gh.posts), 1)

    def test_an_unverified_auto_review_the_human_submitted_is_settled_by_sync(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = 'lost'
        self.assertEqual(self.post('--auto')['status'], 'uncertain')
        self.gh.post_fails = False
        self.gh.submit(max(self.gh.reviews))
        self.prepare()
        self.assertEqual((self.review()['status'], self.gh.submits, len(self.gh.posts)), ('posted', [], 1))

    def test_refusals_post_nothing(self):
        self.save(self.result_for(self.p, verdict={'event': 'APPROVE', 'reasons': []}, draft={**self.result_for(self.p)['draft'], 'event': 'APPROVE'}))
        with self.assertRaisesRegex(facts.Unusable, 'never approves'):
            self.post('--auto')
        self.gh.head = 'f' * 40
        with self.assertRaisesRegex(facts.Unusable, 'head moved'):
            self.post()
        self.assertEqual(self.gh.posts, [])

    def test_a_comment_citing_a_json_escape_reads_back_verified_and_unedited(self):
        r"""gh returns the text `\u001b` as `\^[` (#461): the read-back compares what we sent as gh reads it."""
        body = '**low**: The JSON line escapes ESC as `\\u001b`, so only a relay that decodes the field and copies it is at risk.'
        draft = {'event': 'COMMENT', 'body': 'Cites `\\u001b` too.', 'replies': [],
                 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': body, 'finding': 0}]}
        self.save(self.result_for(self.p, draft=draft))
        got = self.post('--auto')
        self.assertEqual((got['status'], got['review']['verified'], got['review']['error']), ('posted', True, None))
        self.assertEqual(self.gh.posts[0]['comments'][0]['body'], body, 'sent as drafted')
        self.assertIn('Cites `\\u001b` too.', self.gh.posts[0]['body'])
        f = self.review()['findings'][0]
        self.assertEqual((f['commentId'], f.get('published')), (got['review']['commentIds'][0], None), 'not taken for an edit')
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        self.assertIn('`\\^[`', json.loads(snap.read_text())['comments'][-1]['body'], 'gh reads it rewritten')
        fx = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--fixable', '--threads', str(snap), '--head', self.head])['fixable']
        self.assertEqual((fx['held'], fx['autoPost']), ([], True), 'its text still stands as posted')

    def test_long_text_is_auto_posted_whole(self):
        draft = self.result_for(self.p)['draft']
        long = ' '.join(['w'] * 200) + '\n- ' + 'x' * 700
        self.save(self.result_for(self.p, draft={**draft, 'comments': [{**draft['comments'][0], 'body': long}]}))
        out = self.post('--auto')
        self.assertEqual((out['status'], len(self.gh.submits)), ('posted', 1))
        self.assertNotIn('handedOver', out)
        self.assertNotIn('overLength', out)
        self.assertEqual(self.gh.posts[0]['comments'][0]['body'], long, 'never cut')

    def test_a_held_review_is_never_submitted_by_a_retry_after_a_crash(self):
        draft = self.result_for(self.p)['draft']
        self.save(self.result_for(self.p, draft={**draft, 'comments': [{'path': 'src/core/a.c', 'line': 1, 'body': '**high**: b.\n- only here: b is never initialised', 'finding': 0, 'firstLineUnchecked': True}]}))
        with mock.patch.object(post, 'publish_review', side_effect=RuntimeError('crash before the POST')):
            with self.assertRaises(RuntimeError):
                self.post('--auto')
        self.assertEqual(self.gh.posts, [])
        out = self.post('--auto')
        self.assertEqual((out['status'], len(self.gh.posts), self.gh.submits), ('drafted', 1, []))
        self.assertRegex(out['handedOver'], 'first line no check verified')

    def test_a_held_review_whose_post_response_is_lost_is_recovered_and_still_handed_over(self):
        draft = self.result_for(self.p)['draft']
        self.save(self.result_for(self.p, draft={**draft, 'comments': [{'path': 'src/core/a.c', 'line': 1, 'body': '**high**: b.\n- only here: b is never initialised', 'finding': 0, 'firstLineUnchecked': True}]}))
        self.gh.post_fails = True
        self.assertEqual(self.post('--auto')['status'], 'uncertain')
        self.gh.post_fails = False
        sent = self.gh.posts[0]
        rid = self.gh.next_id = self.gh.next_id + 1
        self.gh.reviews[rid] = {'id': rid, 'node_id': f'PRR_{rid}', 'body': sent['body'], 'state': 'PENDING', 'user': {'login': ME}}
        self.gh.review_comments[rid] = [{'id': 78, 'path': c['path'], 'line': None, 'drafted_line': c['line'], 'body': c['body']}
                                        for c in sent['comments']]
        out = self.post('--auto')
        self.assertEqual((out['status'], out['review']['recovered'], len(self.gh.posts), self.gh.submits), ('drafted', True, 1, []))
        self.assertRegex(out['handedOver'], 'first line no check verified', 'recovered by its marker, still handed over')

    def test_a_body_entry_posts_only_its_first_line(self):
        long = '**low**: short problem.\n- ' + 'cause ' * 90
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 1, 'body': long, 'finding': 0}]}
        self.save(self.result_for(self.p, draft=draft))
        self.assertEqual(self.review()['draft']['moved'][0]['renderedLine'], '- `src/core/a.c:1` **low**: short problem.')
        self.assertNotIn('cause', self.review()['draft']['body'], 'only the first line is posted')

    def test_a_long_body_entry_is_auto_posted_whole(self):
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 1, 'body': '**low**: ' + 'x' * 700, 'finding': 0}]}
        self.save(self.result_for(self.p, draft=draft))
        out = self.post('--auto')
        self.assertEqual((out['status'], len(self.gh.submits)), ('posted', 1))
        self.assertIn('x' * 700, self.gh.posts[0]['body'])

    def test_a_body_entry_whose_first_line_no_check_verified_is_handed_over_in_a_pending_review(self):
        unchecked = {'body': '**high**: b.\n- only here: b is never initialised', 'finding': 0, 'firstLineUnchecked': True}
        self.assertEqual(post.first_line_unchecked({'draft': {'comments': [unchecked], 'moved': []}}), [], 'an inline comment shows whole')
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 1, **unchecked}]}
        self.save(self.result_for(self.p, draft=draft))
        out = self.post('--auto')
        self.assertRegex(out['handedOver'], r'first line no check verified \(src/core/a\.c:1\)')
        self.assertEqual((out['status'], out['firstLineUnchecked'], len(self.gh.posts), self.gh.submits), ('drafted', ['src/core/a.c:1'], 1, []))

    def test_a_long_comment_moved_into_the_body_is_auto_posted(self):
        draft = self.result_for(self.p)['draft']
        self.save(self.result_for(self.p, draft={**draft, 'comments': [draft['comments'][0], {**draft['comments'][1], 'body': ' '.join(['w'] * 81)}]}))
        self.assertEqual([c['line'] for c in self.review()['draft']['moved']], [1], 'moved into the body, kept as the comment it was')
        self.assertEqual((self.post('--auto')['status'], len(self.gh.submits)), ('posted', 1))


class Draft(PostCase):
    """The default: a pending review, which the human finishes on GitHub."""

    def rid(self):
        return self.review()['receipts']['review']['reviewId']

    def show(self):
        """ledger.py show over a threads.py snapshot of the PR as it stands, as the workflow runs it."""
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        return self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap)])

    def due(self):
        return {o['id']: o['resolveDue'] for o in self.show()['open'] if o['resolveDue']}

    def fixed(self, resolves=True):
        """Our review posted on the head, then a second review of it that finds pr7-f1 fixed and resolves its thread."""
        self.save(self.result_for(self.p))
        self.post('--auto')
        root = self.review()['findings'][0]['commentId']
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}],
                                  draft={'event': 'COMMENT', 'body': 'Fixed.', 'comments': [],
                                         'resolves': [{'findingId': 'pr7-f1', 'commentId': root}] if resolves else []}), reason='fixed')
        return root

    def test_a_pending_review_without_an_event_is_created_once(self):
        self.save(self.result_for(self.p))
        self.assertEqual(self.post()['status'], 'drafted')
        self.assertNotIn('event', self.gh.posts[0])
        self.assertEqual(self.gh.reviews[self.rid()]['state'], 'PENDING')
        self.assertEqual((self.review()['status'], self.review()['publish']), ('drafted', 'draft'))
        self.assertEqual(self.post()['status'], 'drafted')
        self.assertEqual(len(self.gh.posts), 1)
        with self.assertRaisesRegex(facts.Unusable, 'published without --auto'):
            self.post('--auto')

    def test_another_pending_review_of_ours_refuses(self):
        self.save(self.result_for(self.p))
        self.gh.reviews[1] = {'id': 1, 'body': 'by hand', 'state': 'PENDING', 'user': {'login': ME}}
        with self.assertRaisesRegex(facts.Unusable, 'your pending review 1 is open'):
            self.post()
        self.assertEqual(self.gh.posts, [])

    def test_prepare_refuses_while_it_is_pending_and_records_what_the_human_submitted(self):
        self.save(self.result_for(self.p, verdict={'event': 'REQUEST_CHANGES', 'reasons': []},
                                  draft={**self.result_for(self.p)['draft'], 'event': 'REQUEST_CHANGES'}))
        self.post()
        with self.assertRaisesRegex(facts.Unusable, 'still open on the PR'):
            self.prepare()
        self.assertEqual(self.show()['last'], None, 'a pending review is not on the PR')
        self.gh.submit(self.rid(), 'COMMENT')
        out = self.prepare()
        self.assertEqual((out['synced'], out['mode']), ([{'head': self.head, 'status': 'posted', 'event': 'COMMENT'}], 'same'))
        self.assertEqual(self.review()['findings'][0]['commentId'], self.rid() * 10)
        shown = self.show()
        self.assertEqual((shown['last']['status'], [f['id'] for f in shown['open']]), ('posted', ['pr7-f1']))

    def test_a_review_created_unseen_and_submitted_keeps_the_comment_ids_it_can_tell(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = 'lost'
        self.assertEqual(self.post()['status'], 'uncertain')
        rid = max(self.gh.reviews)
        self.gh.submit(rid)
        self.prepare()
        self.assertEqual((self.review()['status'], self.review()['findings'][0]['commentId']), ('posted', rid * 10))

    def test_an_unseen_review_never_takes_a_changed_comment_for_its_own(self):
        self.save(self.result_for(self.p))
        self.gh.post_fails = 'lost'
        self.post()
        rid = max(self.gh.reviews)
        self.gh.submit(rid, edit={rid * 10: 'a comment of the human in its place'})
        self.prepare()
        f = self.review()['findings'][0]
        self.assertEqual((f['status'], f.get('commentId'), f.get('published')), ('open', None, None),
                         'an edit and a replacement look alike: the finding stands, with no thread of ours')

    def test_an_unseen_review_with_a_shared_place_never_swaps_its_findings(self):
        one = self.result_for(self.p)['findings'][0]
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'one', 'finding': 0},
                                                                  {'path': 'src/core/a.c', 'line': 21, 'body': 'two', 'finding': 1}]}
        self.save(self.result_for(self.p, findings=[one, {**one, 'why': 'second'}], draft=draft))
        self.gh.post_fails = 'lost'
        self.post()
        rid = max(self.gh.reviews)
        self.gh.submit(rid, delete={rid * 10}, edit={rid * 10 + 1: 'two, softened'})
        self.prepare()
        self.assertEqual([(f['status'], f.get('commentId')) for f in self.review()['findings']], [('open', None), ('open', None)],
                         'which finding the edited comment is cannot be told: neither is dropped or given the other\'s thread')

    def test_an_unseen_review_with_two_identical_comments_never_swaps_them(self):
        one = self.result_for(self.p)['findings'][0]
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'same', 'finding': 0},
                                                                  {'path': 'src/core/a.c', 'line': 21, 'body': 'same', 'finding': 1}]}
        self.save(self.result_for(self.p, findings=[one, {**one, 'why': 'second'}], draft=draft))
        self.gh.post_fails = 'lost'
        self.post()
        rid = max(self.gh.reviews)
        self.gh.submit(rid, edit={rid * 10: 'edited'})
        self.prepare()
        self.assertEqual([(f['status'], f.get('commentId')) for f in self.review()['findings']], [('open', None), ('open', None)])

    def test_two_pending_comments_alike_but_on_different_lines_are_matched_once_submitted(self):
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b;\nint c;\n', 'c')
        self.head = self.push_pr()
        self.p = self.prepare()
        one = self.result_for(self.p)['findings'][0]
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'same', 'finding': 0},
                                                                  {'path': 'src/core/a.c', 'line': 22, 'body': 'same', 'finding': 1}]}
        self.save(self.result_for(self.p, findings=[one, {**one, 'line': 22}], draft=draft))
        self.post()
        rid = self.rid()
        self.gh.review_comments[rid].reverse()
        self.post()
        self.assertIsNone(self.review()['receipts']['review']['commentIds'], 'a pending read-back cannot tell them apart')
        self.gh.submit(rid)
        self.prepare()
        self.assertEqual([f['commentId'] for f in self.review()['findings']], [rid * 10, rid * 10 + 1])

    def test_an_unseen_review_never_gives_a_deleted_finding_the_comment_edited_into_its_words(self):
        one = self.result_for(self.p)['findings'][0]
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'one', 'finding': 0},
                                                                  {'path': 'src/core/a.c', 'line': 21, 'body': 'two', 'finding': 1}]}
        self.save(self.result_for(self.p, findings=[one, {**one, 'why': 'second'}], draft=draft))
        self.gh.post_fails = 'lost'
        self.post()
        rid = max(self.gh.reviews)
        self.gh.submit(rid, delete={rid * 10}, edit={rid * 10 + 1: 'one'})
        self.prepare()
        self.assertEqual([(f['status'], f.get('commentId')) for f in self.review()['findings']], [('open', None), ('open', None)])

    def test_an_unseen_review_never_follows_bodies_swapped_on_a_shared_place(self):
        one = self.result_for(self.p)['findings'][0]
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'one', 'finding': 0},
                                                                  {'path': 'src/core/a.c', 'line': 21, 'body': 'two', 'finding': 1}]}
        self.save(self.result_for(self.p, findings=[one, {**one, 'why': 'second'}], draft=draft))
        self.gh.post_fails = 'lost'
        self.post()
        rid = max(self.gh.reviews)
        self.gh.submit(rid, edit={rid * 10: 'two', rid * 10 + 1: 'one'})
        self.prepare()
        self.assertEqual([(f['status'], f.get('commentId')) for f in self.review()['findings']], [('open', None), ('open', None)])

    def test_a_retry_after_the_human_submitted_records_it_and_publishes_nothing(self):
        self.save(self.result_for(self.p))
        self.post()
        self.gh.submit(self.rid())
        self.assertEqual(self.post()['status'], 'posted', 'reported as the sync found it, never an error')
        self.assertEqual((self.review()['status'], len(self.gh.posts)), ('posted', 1))
        with self.assertRaisesRegex(facts.Unusable, 'no pending draft'):
            self.post()

    def test_a_dismissed_review_is_recorded_as_submitted(self):
        self.save(self.result_for(self.p))
        self.post()
        self.gh.submit(self.rid())
        self.gh.reviews[self.rid()]['state'] = 'DISMISSED'
        self.assertEqual(self.prepare()['synced'], [{'head': self.head, 'status': 'posted', 'event': None}])

    def test_a_review_deleted_on_github_is_declined(self):
        self.save(self.result_for(self.p))
        self.post()
        self.gh.delete(self.rid())
        self.assertEqual(self.prepare()['synced'][0]['status'], 'declined')
        self.assertEqual((self.review()['status'], self.show()['last']), ('declined', None))

    def test_a_deleted_inline_comment_drops_its_finding_and_an_edited_one_keeps_what_was_published(self):
        one = self.result_for(self.p)['findings'][0]
        draft = {**self.result_for(self.p)['draft'], 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'one', 'finding': 0},
                                                                  {'path': 'src/core/a.c', 'line': 21, 'body': 'two', 'finding': 1}]}
        self.save(self.result_for(self.p, findings=[one, {**one, 'why': 'second'}], draft=draft))
        self.post()
        rid = self.rid()
        self.gh.submit(rid, delete={rid * 10}, edit={rid * 10 + 1: 'two, softened'})
        self.prepare()
        f1, f2 = self.review()['findings']
        self.assertEqual((f1['status'], f1.get('commentId')), ('dropped', None))
        self.assertEqual((f2['status'], f2['commentId'], f2['published']), ('open', rid * 10 + 1, 'two, softened'))
        self.assertEqual([f['id'] for f in self.show()['open']], [f2['id']])

    def resolves(self):
        return len([m for m in self.gh.mutations if 'resolveReviewThread' in m['query']])

    def marks(self, out):
        return [(m['state'], m['error']) for m in out['resolved']]

    def reply(self, root, cid, body, who='contrib'):
        self.gh.inline.append({'id': cid, 'in_reply_to_id': root, 'body': body, 'created_at': self.gh.tick(), 'user': {'login': who}})
        self.gh.threads[0]['comments']['nodes'].append({'databaseId': cid})

    def test_a_verified_fix_resolves_its_thread_as_the_pending_review_is_made_with_no_reply(self):
        root = self.fixed()
        out = self.post()
        self.assertEqual((out['status'], out['staged'], self.adds()), ('drafted', [], []), 'the pending review carries no fix note')
        self.assertEqual(out['resolved'], [{'findingId': 'pr7-f1', 'commentId': root, 'state': 'resolved', 'error': None, 'seq': 1}])
        self.assertTrue(self.gh.threads[0]['isResolved'], 'resolved before the human submits')
        self.assertEqual(self.post()['resolved'], out['resolved'], 'a rerun resolves nothing again')
        self.assertEqual(self.resolves(), 1)
        self.gh.submit(self.rid())
        self.prepare()
        self.assertEqual((self.due(), self.show()['heldThreads']), ({}, []), 'resolved: nothing due')

    def test_a_verified_fix_stays_resolved_when_the_human_deletes_the_review(self):
        self.fixed()
        self.post()
        self.gh.delete(self.rid())
        self.prepare()
        self.assertEqual((self.review()['status'], self.review()['receipts']['resolved'][0]['state']), ('declined', 'resolved'))
        self.assertTrue(self.gh.threads[0]['isResolved'])
        self.assertEqual([(o['id'], o['status'], o['resolvedByUs']) for o in self.show()['open']], [('pr7-f1', 'open', True)],
                         'standing again on the review before, on a thread our resolve closed: the recheck raises it again')
        self.gh.threads[0]['isResolved'] = False
        self.assertEqual([o['resolvedByUs'] for o in self.show()['open']], [False], 'reopened: the thread states it again')

    def test_a_later_deleted_recheck_that_found_the_thread_resolved_keeps_our_resolve_attributed(self):
        root = self.fixed()
        self.post()
        self.gh.delete(self.rid())
        p = self.prepare()
        self.recheck(p, root)
        self.assertEqual(self.marks(self.post()), [('observed', None)])
        self.gh.delete(self.rid())
        p = self.prepare()
        self.assertEqual([(o['id'], o['resolvedByUs']) for o in self.show()['open']], [('pr7-f1', True)],
                         'the later post sent no resolve: the thread stays closed by ours')
        self.gh.threads[0]['isResolved'] = False
        self.recheck(p, root)
        self.assertEqual(self.marks(self.post()), [('held', 'reopened after it was resolved')])

    def test_a_finding_standing_again_after_a_deleted_review_resolved_it_is_resolved_once_fixed_again(self):
        root = self.fixed()
        self.post()
        self.gh.delete(self.rid())
        self.prepare()
        self.gh.threads[0]['isResolved'] = False
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'open'}],
                                  draft={'event': 'COMMENT', 'body': 'Still open.', 'comments': []}), reason='open')
        self.post()
        self.gh.submit(self.rid())
        p = self.prepare()
        self.assertEqual(self.show()['heldThreads'], [], 'standing again: the deleted review\'s resolve no longer holds it')
        self.recheck(p, root)
        self.assertEqual(self.marks(self.post()), [('resolved', None)])
        self.assertTrue(self.gh.threads[0]['isResolved'])

    def test_a_thread_reopened_after_the_resolve_of_a_deleted_review_is_held(self):
        root = self.fixed()
        self.post()
        self.gh.delete(self.rid())
        self.prepare()
        self.gh.threads[0]['isResolved'] = False
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}],
                                  draft={'event': 'COMMENT', 'body': 'Still fixed.', 'comments': [],
                                         'resolves': [{'findingId': 'pr7-f1', 'commentId': root}]}), reason='again')
        out = self.post()
        self.assertEqual(self.marks(out), [('held', 'reopened after it was resolved')], 'the deleted review\'s resolve still counts')
        self.assertEqual((self.resolves(), self.gh.threads[0]['isResolved']), (1, False))
        self.gh.submit(self.rid())
        self.prepare()
        self.assertEqual(self.show()['heldThreads'], [{'findingId': 'pr7-f1', 'commentId': root, 'why': 'reopened after it was resolved'}])

    def test_a_held_review_is_handed_over_and_its_verified_fix_still_resolved(self):
        self.fixed()
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['draft']['moved'] = [{'path': 'src/core/a.c', 'line': 1, 'body': '**high**: b.', 'finding': 0, 'firstLineUnchecked': True,
                                                 'renderedLine': '- `src/core/a.c:1` **high**: b.'}]
        Path(self.p['ledger']).write_text(json.dumps(led))
        submits = list(self.gh.submits)
        out = self.post('--auto')
        self.assertRegex(out['handedOver'], r'first line no check verified \(src/core/a\.c:1\)')
        self.assertEqual((self.gh.submits, self.adds()), (submits, []), 'nothing is submitted, and nothing added to the review')
        self.assertEqual(self.marks(out), [('resolved', None)])
        self.assertTrue(self.gh.threads[0]['isResolved'])

    def test_a_moved_head_resolves_nothing_and_leaves_the_resolve_due(self):
        root = self.fixed()
        self.gh.post_fails = 'lost'
        self.assertEqual(self.post()['status'], 'uncertain')
        self.gh.post_fails = False
        old = self.head
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b = 0;\n', 'fix')
        self.head = self.push_pr()
        out = self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', old])
        self.assertEqual(self.marks(out), [('deferred', f'the PR head moved to {self.head} since the review')])
        self.assertFalse(self.gh.threads[0]['isResolved'])
        self.gh.submit(out['review']['reviewId'])
        p = self.prepare()
        self.assertEqual([(o['id'], o['status']) for o in self.show()['open']], [('pr7-f1', 'fixed')], 'carried for its recheck')
        self.assertEqual(self.due(), {'pr7-f1': {'replied': False}})
        self.save(self.result_for(p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}],
                                  draft={'event': 'COMMENT', 'body': 'Still fixed.', 'comments': [],
                                         'resolves': [{'findingId': 'pr7-f1', 'commentId': root}]}))
        self.assertEqual(self.marks(self.post()), [('resolved', None)])
        self.assertEqual(self.adds(), [])
        self.gh.submit(self.rid())
        self.prepare()
        self.assertEqual(self.show()['open'], [])

    def test_a_closed_pr_resolves_nothing(self):
        self.fixed()
        self.gh.state = 'CLOSED'
        self.assertEqual(self.marks(self.post()), [('deferred', 'the PR is closed')])
        self.assertFalse(self.gh.threads[0]['isResolved'])

    def test_pushback_after_the_recheck_defers_the_resolve(self):
        root = self.fixed()
        self.reply(root, 990, 'not fixed on RP2040')
        self.assertEqual(self.marks(self.post()), [('deferred', 'new replies since its recheck')])
        self.assertFalse(self.gh.threads[0]['isResolved'])
        self.gh.submit(self.rid())
        self.prepare()
        self.assertEqual(self.due(), {'pr7-f1': {'replied': False}}, 'due, for the next recheck to judge the reply first')

    def test_a_reply_the_recheck_judged_fixed_does_not_stop_the_resolve(self):
        """The author answers "Done in <sha>"; the recheck judges it fixed: resolved with no reply, unless more came since."""
        self.save(self.result_for(self.p))
        self.post('--auto')
        root = self.review()['findings'][0]['commentId']
        self.reply(root, 990, 'Done in 3c4880797')
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        d = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), '--head', self.head])['disputes'][0]
        judged = {'key': d['key'], 'replies': d['replies'], 'judgedHead': self.head, 'threadsFile': str(snap), 'state': 'fixed', 'reason': 'r'}
        draft = {'event': 'COMMENT', 'body': 'Fixed.', 'comments': [], 'resolves': [{'findingId': 'pr7-f1', 'commentId': root}]}
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed', 'disputes': [judged]}], draft=draft), reason='fixed')
        self.reply(root, 991, 'also on RP2040?')
        self.assertEqual(self.marks(self.post()), [('deferred', 'new replies since its recheck')])
        self.gh.submit(self.rid())
        self.call(post, ['--pr', str(PR), '--repo', REPO, '--sync'])
        self.gh.inline = [c for c in self.gh.inline if c['id'] != 991]
        self.gh.threads[0]['comments']['nodes'].pop()
        # The same draft again: the second review of the head has a marker of its own, never found as the first.
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed', 'disputes': [judged]}], draft=draft), reason='again')
        out = self.post()
        self.assertEqual((self.marks(out), self.adds()), ([('resolved', None)], []), 'only the replies the recheck judged: resolved, no note')
        self.assertTrue(self.gh.threads[0]['isResolved'])

    def test_a_judged_reply_edited_after_the_snapshot_defers_the_resolve(self):
        self.save(self.result_for(self.p))
        self.post('--auto')
        root = self.review()['findings'][0]['commentId']
        self.reply(root, 990, 'Done in 3c4880797')
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        d = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), '--head', self.head])['disputes'][0]
        judged = {'key': d['key'], 'replies': d['replies'], 'judgedHead': self.head, 'threadsFile': str(snap), 'state': 'fixed', 'reason': 'r'}
        draft = {'event': 'COMMENT', 'body': 'Fixed.', 'comments': [], 'resolves': [{'findingId': 'pr7-f1', 'commentId': root}]}
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed', 'disputes': [judged]}], draft=draft), reason='fixed')
        orig = self.gh.graphql

        def late_edit(argv):
            if any('node(id:' in a for a in argv):
                next(c for c in self.gh.inline if c['id'] == 990)['body'] = 'Not done after all'
            return orig(argv)
        self.gh.graphql = late_edit
        self.assertEqual(self.marks(self.post()), [('deferred', 'a comment on the thread was edited since its recheck')])
        self.assertEqual((self.resolves(), self.gh.threads[0]['isResolved']), (0, False))

    def test_a_root_edited_since_the_recheck_defers_the_resolve(self):
        root = self.fixed()
        next(c for c in self.gh.inline if c['id'] == root)['body'] = 'b may be uninitialised'
        self.assertEqual(self.marks(self.post()), [('deferred', 'our comment was edited since its recheck')])
        self.assertFalse(self.gh.threads[0]['isResolved'])

    def test_a_finding_settled_otherwise_than_fixed_needs_a_reply_of_ours_on_the_thread(self):
        self.save(self.result_for(self.p))
        self.post('--auto')
        root = self.review()['findings'][0]['commentId']
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'na'}],
                                  draft={'event': 'COMMENT', 'body': 'Gone.', 'comments': [],
                                         'resolves': [{'findingId': 'pr7-f1', 'commentId': root}]}), reason='na')
        self.assertEqual(self.marks(self.post()), [('deferred', 'no published reply of ours on the thread')])

    def test_a_thread_reopened_after_our_resolve_is_held_never_resolved_again(self):
        self.fixed()
        self.post()
        self.gh.submit(self.rid())
        self.prepare()
        self.gh.threads[0]['isResolved'] = False
        shown = self.show()
        self.assertEqual((shown['open'], [h['why'] for h in shown['heldThreads']]), ([], ['reopened after it was resolved']))

    def test_a_run_that_dies_in_a_resolve_leaves_its_intent_held(self):
        self.fixed()
        orig = self.gh.graphql
        def crash(argv):
            got = orig(argv)
            if any('resolveReviewThread' in a for a in argv):
                raise KeyboardInterrupt
            return got
        self.gh.graphql = crash
        with self.assertRaises(KeyboardInterrupt):
            self.post()
        self.gh.graphql = orig
        self.assertEqual(self.review()['receipts']['resolved'][0]['state'], 'sent', 'stored before the mutation')
        self.assertEqual(self.marks(self.post()), [('sent', None)], 'never sent again')
        self.assertEqual(self.resolves(), 1)

    def test_a_resolve_not_confirmed_is_held_never_tried_again(self):
        refused = (0, json.dumps({'data': {'resolveReviewThread': None}, 'errors': [{'message': 'no'}]}))
        for answer in ((1, '', 'HTTP 502'), (0, json.dumps({'data': {}})), refused):
            with self.subTest(answer=answer):
                self.setUp()
                self.fixed()
                orig = self.gh.graphql
                self.gh.graphql = lambda argv: answer if any('resolveReviewThread' in a for a in argv) else orig(argv)  # noqa: B023
                self.assertEqual(self.post()['resolved'][0]['state'], 'sent')
                self.gh.graphql = orig
                self.gh.submit(self.rid())
                self.prepare()
                shown = self.show()
                self.assertEqual((shown['open'], [h['why'] for h in shown['heldThreads']]), ([], ['resolve unconfirmed']))

    def test_a_pending_review_an_older_run_staged_a_fix_note_in_resolves_its_thread_once_submitted(self):
        """A ledger an older run left with its pending review holding a fix note: the human's submit settles it as before."""
        root = self.fixed(resolves=False)
        self.post()
        rid, cid = self.rid(), 9999
        self.gh.review_comments[rid].append({'id': cid, 'in_reply_to_id': root, 'path': 'src/core/a.c', 'line': None, 'body': 'Fixed in abc.'})
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['receipts']['staged'] = [{'kind': 'fixnote', 'findingId': 'pr7-f1', 'commentId': root, 'digest': ledger.digest('Fixed in abc.'),
                                                     'resolve': True, 'threadId': f'T{root}', 'replyId': cid, 'state': 'staged', 'error': None}]
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.gh.submit(rid)
        self.prepare()
        self.assertEqual(self.review()['receipts']['staged'][0]['state'], 'published')
        self.assertTrue(self.gh.threads[0]['isResolved'])
        self.assertEqual((self.due(), self.show()['heldThreads']), ({}, []))

    def test_a_legacy_fix_note_resolved_at_post_and_reopened_is_not_resolved_again_at_submit(self):
        """An older run's pending review holds a fix note, its draft the note too: the post resolves the thread; the
        human reopens it, then submits the review. The note's submit never resolves it a second time."""
        self.save(self.result_for(self.p))
        self.post('--auto')
        root = self.review()['findings'][0]['commentId']
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'fixed'}],
                                  draft={'event': 'COMMENT', 'body': 'Fixed.', 'comments': [],
                                         'replies': [{'commentId': root, 'body': 'Fixed in abc.', 'findingId': 'pr7-f1'}]}), reason='fixed')
        self.post()
        self.assertEqual((self.resolves(), self.gh.threads[0]['isResolved']), (1, True), 'resolved as the review is posted')
        rid, cid = self.rid(), 9999
        self.gh.review_comments[rid].append({'id': cid, 'in_reply_to_id': root, 'path': 'src/core/a.c', 'line': None, 'body': 'Fixed in abc.'})
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['receipts']['staged'] = [{'kind': 'fixnote', 'findingId': 'pr7-f1', 'commentId': root, 'digest': ledger.digest('Fixed in abc.'),
                                                     'resolve': True, 'threadId': f'T{root}', 'replyId': cid, 'state': 'staged', 'error': None}]
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.gh.threads[0]['isResolved'] = False
        self.gh.submit(rid)
        self.prepare()
        self.assertEqual(self.review()['receipts']['staged'][0]['state'], 'published')
        self.assertEqual((self.resolves(), self.gh.threads[0]['isResolved']), (1, False), 'the reopened thread is left as the human left it')
        self.assertEqual([(m['state'], m['error']) for m in self.review()['receipts']['resolved']],
                         [('resolved', None), ('held', 'reopened after it was resolved')])
        self.assertEqual(self.show()['heldThreads'], [{'findingId': 'pr7-f1', 'commentId': root, 'why': 'reopened after it was resolved'}])

    def recheck(self, p, root, disputes=()):
        """A recheck of the same head that finds pr7-f1 fixed again and resolves its thread, its draft the one fixed() saved."""
        self.save(self.result_for(p, findings=[{'id': 'pr7-f1', 'status': 'fixed', **({'disputes': list(disputes)} if disputes else {})}],
                                  draft={'event': 'COMMENT', 'body': 'Fixed.', 'comments': [],
                                         'resolves': [{'findingId': 'pr7-f1', 'commentId': root}]}), reason='again')

    def test_a_resolve_a_late_reply_deferred_resolves_once_the_next_recheck_judges_the_reply(self):
        root = self.fixed()
        self.reply(root, 990, 'Done in 3c4880797')
        self.assertEqual(self.marks(self.post()), [('deferred', 'new replies since its recheck')])
        self.gh.submit(self.rid())
        p = self.prepare()
        self.assertEqual(self.due(), {'pr7-f1': {'replied': False}})
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        show = ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), '--head', self.head]
        got = self.call(ledger, show)['disputes']
        self.assertEqual([(d['findingId'], [r['id'] for r in d['replies']]) for d in got], [('pr7-f1', [990])],
                         "the reply on a due resolve's thread is the recheck's to judge")
        d = got[0]
        self.recheck(p, root, [{'key': d['key'], 'replies': d['replies'], 'judgedHead': self.head, 'threadsFile': str(snap),
                                'state': 'fixed', 'reason': 'r'}])
        self.assertEqual((self.marks(self.post()), self.adds()), ([('resolved', None)], []), 'resolved for the replies it judged, no note')
        self.assertTrue(self.gh.threads[0]['isResolved'])
        self.gh.submit(self.rid())
        self.prepare()
        self.assertEqual((self.due(), self.show()['heldThreads']), ({}, []))

    def test_a_root_edited_on_a_fixed_finding_resolves_once_the_next_recheck_judges_its_text(self):
        root = self.fixed()
        next(c for c in self.gh.inline if c['id'] == root)['body'] = 'b may be uninitialised'
        self.assertEqual(self.marks(self.post()), [('deferred', 'our comment was edited since its recheck')])
        self.gh.submit(self.rid())
        p = self.prepare()
        self.assertEqual(p['reconciled'], [{'findingId': 'pr7-f1', 'commentId': root, 'change': 'edited'}])
        self.assertEqual(self.review()['findings'][0]['published'], 'b may be uninitialised', 'the recheck reads the text the PR shows')
        self.assertEqual(self.prepare()['reconciled'], [], 'once recorded, nothing changes again')
        self.recheck(p, root)
        self.assertEqual(self.marks(self.post()), [('resolved', None)])
        self.assertTrue(self.gh.threads[0]['isResolved'])

    def test_a_reply_or_a_push_after_the_snapshot_defers_the_resolve(self):
        for late, why in (('reply', 'new replies since its recheck'), ('push', f"the PR head moved to {'f' * 40} since the review"),
                          ('close', 'the PR is closed'), ('edit', 'a comment on the thread was edited since its recheck')):
            with self.subTest(late):
                self.setUp()
                root = self.fixed()
                orig = self.gh.graphql

                def late_read(argv, late=late, root=root, orig=orig):
                    if any('node(id:' in a for a in argv):
                        if late == 'reply':
                            self.reply(root, 990, 'not fixed on RP2040')
                        elif late == 'push':
                            self.gh.head = 'f' * 40
                        elif late == 'edit':
                            next(c for c in self.gh.inline if c['id'] == root)['body'] = 'b may be uninitialised'
                        else:
                            self.gh.state = 'CLOSED'
                    return orig(argv)
                self.gh.graphql = late_read
                self.assertEqual(self.marks(self.post()), [('deferred', why)], 'read again just before the resolve')
                self.assertEqual((self.resolves(), self.gh.threads[0]['isResolved']), (0, False))

    def test_a_thread_resolved_gone_or_unread_at_its_read_again_is_observed_or_deferred(self):
        unread = (0, json.dumps({'data': None, 'errors': [{'message': 'Something went wrong'}]}))
        for late, mark in (('resolved', ('observed', None)),
                           ('gone', ('deferred', "the thread could not be read again: Could not resolve to a node with the global id of 'T5010'")),
                           ('unread', ('deferred', 'the thread could not be read again: Something went wrong'))):
            with self.subTest(late):
                self.setUp()
                self.fixed()
                orig = self.gh.graphql

                def late_read(argv, late=late, orig=orig):
                    if any('node(id:' in a for a in argv):
                        if late == 'unread':
                            return unread
                        if late == 'resolved':
                            self.gh.threads[0]['isResolved'] = True
                        else:
                            self.gh.threads.clear()
                    return orig(argv)
                self.gh.graphql = late_read
                self.assertEqual(self.marks(self.post()), [mark])
                self.assertEqual(self.resolves(), 0, 'nothing resolved: one someone else resolved is never ours')

    def stop_before_resolves(self):
        """A pending post of fixed()'s review that dies once it is read back, before any resolve mark."""
        root = self.fixed()
        orig = self.gh.graphql

        def crash(argv):
            if len(self.gh.posts) == 2 and any('reviewThreads' in a for a in argv):
                raise KeyboardInterrupt
            return orig(argv)
        self.gh.graphql = crash
        with self.assertRaises(KeyboardInterrupt):
            self.post()
        self.gh.graphql = orig
        return root

    def test_a_pending_post_that_dies_before_its_resolves_is_drafted_and_a_rerun_makes_them(self):
        root = self.stop_before_resolves()
        rev = self.review()
        self.assertEqual((rev['status'], ledger.resolves_left(rev)), ('drafted', [('pr7-f1', root)]), 'stored drafted before the resolves')
        self.assertTrue(ledger.stopped_post(rev, {'head': self.head}, self.head), 'next names the post again')
        out = self.post()
        self.assertEqual((out['status'], self.marks(out), len(self.gh.posts)), ('drafted', [('resolved', None)], 2))
        self.assertTrue(self.gh.threads[0]['isResolved'])

    def test_a_stopped_post_the_human_finished_since_is_reported_as_synced_never_an_error(self):
        for finish, status in (('submit', 'posted'), ('delete', 'declined')):
            with self.subTest(finish):
                self.setUp()
                self.stop_before_resolves()
                getattr(self.gh, finish)(self.rid())
                with mock.patch('builtins.print') as printed:
                    code = self.call(mock.Mock(collect=post.main), ['--pr', str(PR), '--repo', REPO, '--expected-head', self.head])
                out = json.loads(printed.call_args[0][0])
                self.assertEqual((code, out['status'], out['resolved'], len(self.gh.posts)), (0, status, [], 2))
                self.assertEqual((self.review()['status'], self.resolves()), (status, 0), 'its resolves are left to the next review')
                self.assertFalse(ledger.stopped_post(self.review(), {'head': self.head}, self.head))

    def test_a_thread_resolved_with_no_confirmed_resolve_of_ours_is_not_resolved_by_us(self):
        refused = (0, json.dumps({'data': {'resolveReviewThread': None}, 'errors': [{'message': 'no'}]}))
        for how in ('human', 'observed', 'sent'):
            with self.subTest(how):
                self.setUp()
                if how == 'human':
                    self.save(self.result_for(self.p))
                    self.post('--auto')
                else:
                    self.fixed()
                    orig = self.gh.graphql
                    if how == 'observed':
                        self.gh.threads[0]['isResolved'] = True
                    else:
                        self.gh.graphql = lambda argv, orig=orig: refused if any('resolveReviewThread' in a for a in argv) else orig(argv)
                    self.assertEqual(self.marks(self.post()), [(how, None if how == 'observed' else 'resolve unconfirmed: no')])
                    self.gh.graphql = orig
                    self.gh.delete(self.rid())
                    self.prepare()
                self.gh.threads[0]['isResolved'] = True
                shown = self.show()
                self.assertEqual([(o['id'], o['status'], o['resolvedByUs']) for o in shown['open']], [('pr7-f1', 'open', False)],
                                 'resolved, but by no resolve of ours that GitHub confirmed: nothing to raise again')
                self.assertEqual(shown['heldThreads'], [{'findingId': 'pr7-f1', 'commentId': 5010, 'why': 'resolve unconfirmed'}] if how == 'sent' else [],
                                 'standing on a thread our unconfirmed resolve may have closed: named for the human')

    def test_an_auto_recheck_raising_a_finding_again_on_a_thread_reopened_since_goes_to_the_human(self):
        for reopened in (False, 'before', 'during'):
            with self.subTest(reopened=reopened):
                self.setUp()
                self.fixed()
                self.post()
                self.gh.delete(self.rid())
                self.prepare()
                again = {'path': 'src/core/a.c', 'line': 21, 'finding': 0,
                         'body': '**high**: b is never initialised\n- An earlier recheck found this fixed and resolved its thread; it still stands.'}
                self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'open'}],
                                          draft={'event': 'COMMENT', 'body': 'Again.', 'comments': [again]}), reason='again')
                # Reopened after the recheck read it resolved: before the post, or once its pending review is made.
                self.gh.threads[0]['isResolved'] = reopened != 'before'
                orig, posts = self.gh.graphql, len(self.gh.posts)

                def reopen(argv, orig=orig, posts=posts):
                    if reopened == 'during' and len(self.gh.posts) > posts:
                        self.gh.threads[0]['isResolved'] = False
                    return orig(argv)
                self.gh.graphql = reopen
                submits = list(self.gh.submits)
                out = self.post('--auto')
                if reopened:
                    self.assertEqual((out['status'], out['handedOver'], self.gh.submits),
                                     ('drafted', 'findings raised again whose earlier thread was reopened since (pr7-f1)', submits))
                else:
                    self.assertEqual((out['status'], 'handedOver' in out), ('posted', False))

    def test_a_resolve_naming_no_finding_of_the_review_is_deferred_as_such(self):
        root = self.fixed()
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['draft']['resolves'] = [{'findingId': 'pr7-f9', 'commentId': root}]
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.assertEqual(self.marks(self.post()), [('deferred', 'the review holds no such finding')])

    def test_a_failed_post_still_reports_the_marks(self):
        self.fixed()
        self.gh.post_fails = 'invalid'
        out = self.post()
        self.assertEqual((out['status'], out['resolved']), ('failed', []))

    def test_a_deleted_root_leaves_a_settled_finding_settled_and_defers_its_resolve(self):
        for status in ('fixed', 'withdrawn'):
            with self.subTest(status):
                self.setUp()
                self.save(self.result_for(self.p))
                self.post('--auto')
                root = self.review()['findings'][0]['commentId']
                self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': status}],
                                          draft={'event': 'COMMENT', 'body': 'Settled.', 'comments': [],
                                                 'resolves': [{'findingId': 'pr7-f1', 'commentId': root}]}), reason='settled')
                # The root deleted with the thread left, as GitHub leaves one that holds a reply.
                self.gh.inline = [c for c in self.gh.inline if c['id'] != root]
                self.assertEqual(self.marks(self.post()), [('deferred', 'our comment was deleted')])
                self.gh.submit(self.rid())
                self.assertEqual(self.prepare()['reconciled'], [], 'a deleted root drops only a standing finding')
                self.assertEqual(self.review()['findings'][0]['status'], status)


class Pushback(PostCase):
    """Our review posted on the head, then replies on its thread."""

    def setUp(self):
        super().setUp()
        self.save(self.result_for(self.p))
        self.post('--auto')
        self.root = self.review()['findings'][0]['commentId']

    def led(self):
        return json.loads(Path(self.p['ledger']).read_text())

    def finding(self):
        return self.led()['reviews'][0]['findings'][0]

    def comment(self, cid, who, body, bot=False):
        self.gh.inline.append({'id': cid, 'in_reply_to_id': self.root, 'body': body, 'created_at': self.gh.tick(),
                               'user': {'login': who, **({'type': 'Bot'} if bot else {})}})
        self.gh.threads[0]['comments']['nodes'].append({'databaseId': cid})

    def snapshot(self, *thread):
        """thread: (id, author, body, bot) after our root comment."""
        comments = [{'kind': 'review', 'id': self.root, 'author': ME, 'bot': False, 'digest': 'r0', 'body': 'root', 'url': 'https://x/r0'}]
        comments += [{'kind': 'review', 'id': i, 'author': who, 'bot': bot, 'digest': harvest.digest(body), 'body': body}
                     for i, who, body, bot in thread]
        f = Path(self.p['facts']).parent / f'threads-{self.head}.json'
        f.write_text(json.dumps({'repo': REPO, 'pr': PR, 'viewer': ME, 'comments': comments,
                                 'threads': [{'threadId': 'T', 'resolved': False, 'outdated': False, 'commentIds': [c['id'] for c in comments]}]}))
        return f

    def disputes(self, snap):
        return self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), '--head', self.head])['disputes']

    def dispute(self, state, answer=None):
        snap = self.snapshot((950, 'contrib', 'intentional', False))
        d = self.disputes(snap)[0]
        return {'key': d['key'], 'replies': d['replies'], 'judgedHead': self.head, 'threadsFile': str(snap), 'state': state,
                'reason': 'r', **({'answer': answer} if answer else {})}

    def discuss(self, state, answer=None):
        rec = self.dispute(state, answer)
        return self.save(self.result_for(self.p, mode='discussion', findings=[{'id': 'pr7-f1', 'status': state, 'disputes': [rec]}]))

    def concede(self):
        """A concession on the contributor's reply, staged in a pending review; returns our reply's id."""
        self.discuss('withdrawn', {'body': 'Agreed, withdrawing.', 'resolve': True})
        self.comment(950, 'contrib', 'intentional')
        out = self.post()
        self.assertEqual([(e['kind'], e['state']) for e in out['staged']], [('answer', 'staged')])
        return out['staged'][0]['replyId']

    def pub(self):
        """The newest publication: an answer publication once one is made."""
        return list(ledger.publications(self.led()))[-1][0]

    def rid(self):
        return self.pub()['receipts']['review']['reviewId']

    def test_replies_after_our_last_comment_are_pushback_ours_and_bots_excluded(self):
        self.assertEqual(self.disputes(self.snapshot()), [])
        self.assertEqual(self.disputes(self.snapshot((951, 'coderabbitai[bot]', 'agree', True))), [], 'a bot reply is not pushback')
        got = self.disputes(self.snapshot((950, 'contrib', 'intentional', False), (951, 'coderabbitai[bot]', 'agree', True)))
        self.assertEqual([r['id'] for r in got[0]['replies']], [950])
        self.assertEqual((got[0]['findingId'], got[0]['rootCommentId']), ('pr7-f1', self.root))
        chat = self.disputes(self.snapshot((950, 'contrib', 'intentional', False), (960, ME, 'thanks', False)))
        self.assertEqual([r['id'] for r in chat[0]['replies']], [950], 'a comment of ours no receipt verified settles nothing')
        edited = self.disputes(self.snapshot((950, 'contrib', 'intentional, see line 3', False)))
        self.assertNotEqual(edited[0]['key'], got[0]['key'])

    def test_show_with_a_head_carries_the_disputes_of_that_snapshot(self):
        snap = self.snapshot((950, 'contrib', 'intentional', False))
        show = ['show', '--pr', str(PR), '--repo', REPO]
        shown = self.call(ledger, [*show, '--threads', str(snap), '--head', self.head])
        self.assertEqual([(d['findingId'], [r['id'] for r in d['replies']]) for d in shown['disputes']], [('pr7-f1', [950])])
        self.assertEqual({k: v for k, v in shown.items() if k != 'disputes'}, self.call(ledger, [*show, '--threads', str(snap)]))
        with self.assertRaisesRegex(facts.Unusable, 'full SHA'):
            self.call(ledger, [*show, '--threads', str(snap), '--head', self.head[:12]])
        with self.assertRaisesRegex(facts.Unusable, 'needs --threads'):
            self.call(ledger, [*show, '--head', self.head])

    def test_view_is_the_workflows_projection_bound_to_its_repository_pr_and_head(self):
        snap = self.snapshot((950, 'contrib', 'intentional', False))
        show = ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), '--head', self.head]
        view = self.call(ledger, [*show, '--view'])
        plain = self.call(ledger, show)
        want = {k: v for k, v in plain.items() if k not in ('ledger', 'answers')}
        want['open'] = [{k: v for k, v in f.items() if k not in ('impact', 'severityReason')} for f in plain['open']]
        own = sorted(ledger.receipted(json.loads(Path(self.p['ledger']).read_text()))[1])
        self.assertEqual(own, [5010])
        self.assertEqual(view, {'repo': REPO, 'pr': PR, 'head': self.head, **want, 'ownComments': own},
                         'the plain answer less what the workflow never reads, with the comments our receipts hold')
        self.assertEqual((len(view['open']), len(view['disputes'])), (1, 1))
        for bad in (['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap)],
                    [*show, '--fixable']):
            with self.assertRaisesRegex(facts.Unusable, '--view needs --threads and --head, and not --fixable'):
                self.call(ledger, [*bad, '--view'])

    def test_a_finding_read_back_from_the_snapshot_saves_with_its_whole_text(self):
        path = Path(self.p['ledger'])
        led = json.loads(path.read_text())
        text = {'why': 'b is read before set — “é” \\ "q" ' * 40, 'severityReason': 'graded ✓ ' * 30,
                'impact': {'consequence': 'wrong data ' * 50, 'path': 'p', 'recovery': 'r', 'variants': 'v'}, 'confidence': 'high'}
        led['reviews'][0]['findings'][0].update(text)
        path.write_text(json.dumps(led))
        snap = self.snapshot((950, 'contrib', 'intentional', False))
        row = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), '--head', self.head, '--view'])['open'][0]
        self.assertEqual((row['why'], row['confidence']), (text['why'], text['confidence']))
        self.assertFalse({'impact', 'severityReason'} & set(row))
        grade = {k: row[k] for k in ('severity', 'confidence')}  # the workflow's gradeOf(f), its absent members dropped
        self.save(self.result_for(self.p, mode='discussion', findings=[{'id': row['id'], 'status': 'upheld', **grade,
                                                                        'disputes': [self.dispute('upheld')]}]))
        self.assertEqual({k: self.finding()[k] for k in text}, text, 'a discussion merge keeps the stored grading')
        self.save(self.result_for(self.p, findings=[{'id': row['id'], 'file': row['file'], 'line': row['line'], 'status': 'open', **grade}]),
                  reason='again')
        saved = self.led()['reviews'][-1]['findings'][0]
        self.assertEqual({k: saved[k] for k in text}, text, 'number() carries the record, its grading included')
        regrade = {'severity': 'medium', 'confidence': 'low', 'severityReason': 'worse', 'impact': {**text['impact'], 'path': 'q'}}
        self.mark_posted(self.p)
        self.save(self.result_for(self.p, findings=[{'id': row['id'], 'file': row['file'], 'line': row['line'], 'status': 'open', **regrade}]),
                  reason='regraded')
        saved = self.led()['reviews'][-1]['findings'][0]
        self.assertEqual({k: saved[k] for k in regrade}, regrade, 'a regrade replaces it')

    def test_a_snapshot_of_another_repository_or_none_named_is_refused(self):
        snap = self.snapshot((950, 'contrib', 'intentional', False))
        self.assertEqual(len(self.disputes(snap)), 1)
        good = json.loads(snap.read_text())
        for wrong in ({**good, 'repo': 'other/r'}, {k: v for k, v in good.items() if k != 'repo'}, {**good, 'pr': PR + 1}):
            snap.write_text(json.dumps(wrong))
            for head in ([], ['--head', self.head]):
                with self.subTest(repo=wrong.get('repo'), pr=wrong['pr'], head=bool(head)):
                    with self.assertRaisesRegex(facts.Unusable, f'--threads is a snapshot of .*, not {REPO}#{PR}'):
                        self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), *head])

    def test_a_long_answer_goes_into_its_pending_review_whole(self):
        self.discuss('upheld', {'body': ' '.join(['w'] * 61), 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        out = self.post()
        self.assertEqual(out['status'], 'drafted')
        self.assertNotIn('overLength', out)
        self.assertEqual(self.adds()[-1]['b'], ' '.join(['w'] * 61))

    def stage_answer(self, body='Still stands.'):
        self.discuss('upheld', {'body': body, 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        return self.post()

    def test_an_answer_carrying_attribution_is_skipped_never_added(self):
        before = len(self.adds())
        out = self.stage_answer('Still stands.\n\nhttps://claude.ai/code/session_01ABC')
        self.assertEqual([e['state'] for e in out['staged']], ['skipped'])
        self.assertIn("the answer carries 'https://claude.ai/code/session_01ABC'", out['staged'][0]['error'])
        self.assertEqual(len(self.adds()), before)

    def test_a_reply_whose_answer_was_lost_is_found_again_never_added_twice(self):
        self.gh.reply_fails = 'lost'
        out = self.stage_answer()
        self.assertEqual((out['status'], out['staged'][0]['state']), ('partial', 'uncertain'))
        self.gh.reply_fails = None
        self.assertEqual(self.post()['status'], 'drafted', 'found by its thread and body digest')
        self.assertEqual(len(self.adds()), 1)

    def test_an_answer_citing_a_json_escape_is_matched_as_gh_reads_it_also_when_found_again(self):
        """#461 for replies: a staged answer reads back with gh's rewrite, through a lost answer and the human's submit."""
        self.gh.reply_fails = 'lost'
        self.assertEqual(self.stage_answer('Still stands: `\\u001b` is not escaped.')['staged'][0]['state'], 'uncertain')
        self.gh.reply_fails = None
        self.assertEqual(self.post()['status'], 'drafted', 'found by its thread and its body as gh reads it')
        self.assertEqual(len(self.adds()), 1)
        self.gh.submit(self.rid())
        self.call(post, ['--pr', str(PR), '--repo', REPO, '--sync'])
        self.assertEqual(self.pub()['receipts']['staged'][0]['state'], 'published', 'not taken for an edit')

    def test_a_duplicated_lost_reply_is_the_answer_published(self):
        self.gh.reply_fails = 'lost'
        self.stage_answer()
        rid = self.rid()
        dup = self.gh.review_comments[rid][-1]
        self.gh.review_comments[rid].append({**dup, 'id': dup['id'] + 1000})
        self.gh.submit(rid)
        self.prepare()
        staged = self.pub()['receipts']['staged'][0]
        self.assertEqual((staged['state'], staged['replyId']), ('published', dup['id']))

    def test_a_graphql_error_is_kept_in_the_receipt(self):
        self.gh.reply_fails = 'errors'
        out = self.stage_answer()
        self.assertEqual((out['staged'][0]['state'], out['staged'][0]['error']), ('uncertain', 'thread is outdated'))

    def test_a_reply_never_confirmed_is_not_added_again_and_is_lost_once_submitted(self):
        self.gh.reply_fails = 'refused'
        self.stage_answer()
        self.gh.reply_fails = None
        self.assertEqual(self.post()['status'], 'partial')
        self.assertEqual(len(self.adds()), 1)
        self.gh.submit(self.rid())
        self.prepare()
        self.assertEqual(self.pub()['receipts']['staged'][0]['state'], 'lost')

    def test_a_discussion_merges_into_the_review_and_keeps_its_answers_on_it(self):
        out = self.discuss('withdrawn', {'body': 'Agreed, withdrawing.', 'resolve': True})
        self.assertEqual((out['mode'], out['answers']), ('discussion', 1))
        reviews = self.led()['reviews']
        self.assertEqual(len(reviews), 1, 'answers are no review of their own')
        self.assertEqual([(a['status'], a['answers']) for a in reviews[0]['answerPublications']],
                         [('pending', [['pr7-f1', ledger.digest('Agreed, withdrawing.')]])])
        f = self.finding()
        self.assertEqual((f['status'], f['disputes'][0]['answer']['status']), ('open', 'withdrawn'),
                         'a concession still to publish leaves its finding standing')
        self.assertEqual(f['disputes'][0]['answer']['digest'], ledger.digest('Agreed, withdrawing.'))
        self.assertEqual(self.disputes(self.snapshot((950, 'contrib', 'intentional', False))), [])
        shown = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])
        self.assertEqual(shown['last']['mode'], 'full')
        self.assertEqual(shown['answers'], [{'findingId': 'pr7-f1', 'commentId': self.root, 'state': 'withdrawn', 'resolve': True,
                                             'body': 'Agreed, withdrawing.', 'reason': 'r', 'url': 'https://x/r0',
                                             'replies': [{'author': 'contrib', 'excerpt': 'intentional'}]}])
        self.snapshot((950, 'contrib', 'the opposite claim', False))
        shown = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])
        self.assertEqual(shown['answers'][0]['replies'], [{'author': 'contrib', 'excerpt': None}], 'an edited reply is not the one judged')
        draft = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--draft'])
        self.assertTrue(draft['draft']['body'].startswith('Summary.'), 'the review is the draft shown')
        with self.assertRaisesRegex(facts.Unusable, 'a pending draft'):
            self.save(self.result_for(self.p, mode='discussion', findings=[{'id': 'pr7-f1', 'status': 'upheld', 'disputes': []}]))

    def test_an_answer_publication_carries_only_its_own_answers(self):
        self.discuss('upheld', {'body': 'Still stands.', 'resolve': False})
        led = self.led()
        led['reviews'][0]['answerPublications'][0]['answers'] = [['pr7-f1', 'another digest']]
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.comment(950, 'contrib', 'intentional')
        self.assertEqual(self.post()['staged'], [], 'an answer it was not made for is not staged')

    def test_an_answers_pending_review_left_open_stops_the_next_prepare(self):
        self.concede()
        with self.assertRaisesRegex(facts.Unusable, 'still open on the PR'):
            self.prepare()

    def test_answers_wait_for_the_review_they_answer_to_reach_the_pr(self):
        rec = self.dispute('upheld', {'body': 'Still stands.', 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'upheld', 'disputes': [rec]}],
                                  draft={'event': 'COMMENT', 'body': 'Again.', 'comments': [], 'replies': []}), reason='again')
        self.gh.post_fails = True
        self.post('--auto')
        self.gh.post_fails = False
        with self.assertRaisesRegex(facts.Unusable, 'not on the PR yet'):
            self.post()

    def test_a_published_answer_settles_the_pushback_before_it(self):
        self.discuss('upheld', {'body': 'Still stands.', 'resolve': False})
        led = self.led()
        staged = {'kind': 'answer', 'findingId': 'pr7-f1', 'commentId': self.root, 'resolve': False, 'state': 'published', 'replyId': 960}
        led['reviews'][0]['answerPublications'][-1]['receipts']['staged'] = [staged]
        Path(self.p['ledger']).write_text(json.dumps(led))
        got = self.disputes(self.snapshot((950, 'contrib', 'intentional', False), (960, ME, 'Still stands.', False),
                                          (970, 'contrib', 'still intentional', False)))
        self.assertEqual([r['id'] for r in got[0]['replies']], [970])

    def test_an_answer_goes_into_a_pending_review_and_its_thread_resolves_once_submitted(self):
        reply = self.concede()
        sent = self.gh.posts[-1]
        self.assertEqual(sent, {'commit_id': self.head, 'comments': [],
                                'body': f"<!-- agentrc-pr-review:{self.head}:{self.pub()['draft']['digest']} -->"})
        self.assertFalse(self.gh.threads[0]['isResolved'])
        self.gh.submit(self.rid())
        self.prepare()
        f = self.finding()
        self.assertEqual((f['status'], f['disputes'][-1]['answer']['outcome']), ('withdrawn', 'published'))
        self.assertTrue(self.gh.threads[0]['isResolved'])
        self.assertIn(reply, ledger.answered_ids(self.led()))
        self.assertEqual(self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])['answers'], [])

    def test_a_submitted_answer_on_a_closed_pr_is_recorded_and_never_resolves(self):
        self.concede()
        self.gh.submit(self.rid())
        self.gh.state = 'CLOSED'
        self.call(post, ['--pr', str(PR), '--repo', REPO, '--sync'])
        self.assertEqual(self.finding()['disputes'][-1]['answer']['outcome'], 'published', 'the receipt still settles')
        self.assertFalse(self.gh.threads[0]['isResolved'])
        self.assertEqual([(m['state'], m['error']) for m in self.pub()['receipts']['resolved']], [('deferred', 'the PR is closed')])

    def test_an_edited_concession_reopens_its_finding_answers_the_pushback_and_is_never_resolved(self):
        reply = self.concede()
        self.gh.submit(self.rid(), edit={reply: 'Fair point, but see line 3.'})
        self.prepare()
        f = self.finding()
        a = f['disputes'][-1]['answer']
        self.assertEqual((f['status'], a['outcome'], a['published']), ('open', 'edited', 'Fair point, but see line 3.'))
        self.assertFalse(self.gh.threads[0]['isResolved'])
        self.assertIn(reply, ledger.answered_ids(self.led()))

    def test_a_concession_deleted_before_the_submit_or_with_its_review_reopens_its_finding(self):
        reply = self.concede()
        self.gh.submit(self.rid(), delete={reply})
        self.prepare()
        self.assertEqual((self.finding()['status'], self.finding()['disputes'][-1]['answer']['outcome']), ('open', 'rejected'))
        self.assertFalse(self.gh.threads[0]['isResolved'])

    def test_a_concession_whose_pending_review_is_deleted_reopens_its_finding(self):
        self.concede()
        self.gh.delete(self.rid())
        self.prepare()
        self.assertEqual((self.finding()['status'], self.finding()['disputes'][-1]['answer']['outcome']), ('open', 'rejected'))

    def test_auto_withdraws_a_conceded_finding_only_once_the_answer_is_published(self):
        rec = self.dispute('withdrawn', {'body': 'Agreed, withdrawing.', 'resolve': True})
        self.comment(950, 'contrib', 'intentional')
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'withdrawn', 'disputes': [rec]}],
                                  draft={'event': 'COMMENT', 'body': 'Again.', 'comments': [], 'replies': []}), reason='again')
        out = self.post('--auto')
        self.assertEqual(out['answers']['status'], 'drafted')
        auto = lambda: self.led()['reviews'][1]['findings'][0]  # noqa: E731
        self.assertEqual(auto()['status'], 'open', 'submitted without the concession: the finding still stands')
        self.gh.submit(self.rid())
        self.prepare()
        self.assertEqual(auto()['status'], 'withdrawn')
        self.assertTrue(self.gh.threads[0]['isResolved'])

    def test_a_reply_after_the_judgment_keeps_the_answer_out_until_rejudged(self):
        self.discuss('upheld', {'body': 'Still stands.', 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        self.comment(951, 'contrib', 'and see line 9')
        out = self.post()
        self.assertEqual((out['staged'][0]['state'], out['staged'][0]['error']), ('skipped', 'the thread changed since it was judged; review again'))
        self.assertEqual(self.adds(), [])
        self.gh.submit(self.rid())
        self.prepare()
        self.assertEqual((self.finding()['status'], self.finding()['disputes'][-1]['answer']['outcome']), ('upheld', 'skipped'))
        self.assertEqual(self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])['answers'], [], 'settled, not awaiting submission')

    def test_an_answer_judged_on_an_earlier_head_is_never_staged_on_a_later_one(self):
        self.discuss('withdrawn', {'body': 'Old-head answer.', 'resolve': True})
        self.comment(950, 'contrib', 'intentional')
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b = 0;\n', 'push')
        self.head = self.push_pr()
        p = self.prepare()
        self.save(self.result_for(p, findings=[{'id': 'pr7-f1', 'status': 'open'}],
                                  draft={'event': 'COMMENT', 'body': 'New head.', 'comments': [], 'replies': []}))
        self.assertEqual((self.post()['staged'], self.adds()), ([], []))

    def test_a_bot_reply_after_the_judgment_leaves_the_answer_current(self):
        self.discuss('upheld', {'body': 'Still stands.', 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        self.comment(955, 'coderabbitai[bot]', 'agree', bot=True)
        self.assertEqual(self.post()['staged'][0]['state'], 'staged')

    def test_auto_posts_with_a_long_answer_and_puts_it_whole_in_the_answers_pending_review(self):
        rec = self.dispute('upheld', {'body': ' '.join(['w'] * 61), 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'upheld', 'disputes': [rec]}],
                                  draft={'event': 'COMMENT', 'body': 'Again.', 'comments': [], 'replies': []}), reason='again')
        out = self.post('--auto')
        self.assertEqual((out['status'], out['answers']['status']), ('posted', 'drafted'))
        self.assertNotIn('overLength', out['answers'])
        self.assertEqual(self.adds()[-1]['b'], ' '.join(['w'] * 61))

    def test_auto_keeps_one_answer_publication_across_a_crash_and_publishes_it_once_its_review_is_submitted(self):
        rec = self.dispute('upheld', {'body': 'Still stands.', 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'upheld', 'disputes': [rec]}],
                                  draft={'event': 'COMMENT', 'body': 'Again.', 'comments': [], 'replies': []}), reason='again')
        self.crash_at('POST')
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto')
        out = self.post('--auto')
        self.assertEqual((out['status'], out['review']['recovered'], 'answers' in out), ('drafted', True, False), 'handed over; no answers yet')
        self.gh.submit(self.led()['reviews'][1]['receipts']['review']['reviewId'])
        out = self.post()
        self.assertEqual(out['status'], 'drafted')
        self.assertEqual(len(self.led()['reviews'][1]['answerPublications']), 1)
        self.assertEqual([p.get('event') for p in self.gh.posts], [None, None, None])
        self.assertEqual([e for _, e in self.gh.submits], ['COMMENT'], 'the answers are never submitted')
        self.assertEqual(self.led()['reviews'][1]['findings'][0]['status'], 'upheld')
        self.post()
        self.assertEqual(len(self.gh.posts), 3, 'a rerun finds the answers\' pending review, never a second one')

    def test_auto_fix_defers_the_answers_so_the_repair_may_list_its_findings_then_plain_post_publishes_them(self):
        rec = self.dispute('upheld', {'body': 'Still stands.', 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'upheld', 'disputes': [rec]},
                                                    {'file': 'src/core/a.c', 'line': 1, 'why': 'a shadows a global', 'severity': 'medium',
                                                     'dimension': 'correctness', 'status': 'open'}],
                                  draft={'event': 'COMMENT', 'body': 'Again.', 'replies': [],
                                         'comments': [{'path': 'src/core/a.c', 'line': 1, 'body': 'a shadows a global', 'finding': 1}]}),
                  reason='again')
        out = self.post('--auto', '--defer-answers')
        self.assertEqual((out['status'], out['answers']), ('posted', {'status': 'deferred'}))
        self.assertEqual((len(self.gh.posts), self.adds()), (2, []), 'no pending review holds the answers')
        with mock.patch.object(post, 'collect', return_value=out), mock.patch('sys.stdout'):
            self.assertEqual(post.main([]), 0)
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        got = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--fixable', '--threads', str(snap), '--head', self.head])['fixable']
        self.assertEqual(([f['id'] for f in got['fix']], [h['why'] for h in got['held']]), (['pr7-f2'], ['replied']))
        with self.assertRaisesRegex(facts.Unusable, 'a pending draft'):
            self.prepare()
        out = self.post()
        self.assertEqual((out['status'], [(e['kind'], e['state']) for e in out['staged']]), ('drafted', [('answer', 'staged')]))
        with self.assertRaisesRegex(facts.Unusable, '--defer-answers goes with --auto'):
            self.post('--defer-answers')

    def upheld_again(self, *extra, comments=()):
        """A second review of the head, pr7-f1 upheld on the contributor's pushback with an answer, plus `extra` findings
        and their `comments`."""
        rec = self.dispute('upheld', {'body': 'Still stands.', 'resolve': False})
        self.comment(950, 'contrib', 'intentional')
        self.save(self.result_for(self.p, findings=[{'id': 'pr7-f1', 'status': 'upheld', 'disputes': [rec]}, *extra],
                                  draft={'event': 'COMMENT', 'body': 'Again.', 'comments': list(comments), 'replies': []}), reason='again')

    def deferred(self):
        """Our review submitted on the head by an auto-fix run, its answer to the contributor's pushback deferred."""
        self.upheld_again({'file': 'src/core/a.c', 'line': 1, 'why': 'a shadows a global', 'severity': 'medium',
                           'dimension': 'correctness', 'status': 'open'},
                          comments=[{'path': 'src/core/a.c', 'line': 1, 'body': 'a shadows a global', 'finding': 1}])
        self.assertEqual(self.post('--auto', '--defer-answers')['answers'], {'status': 'deferred'})

    def test_auto_fix_on_the_same_head_reuses_our_submitted_review_and_lets_its_deferred_answers_wait(self):
        self.deferred()
        p = self.prepare('--auto-fix')
        rid = self.review()['receipts']['review']['reviewId']
        self.assertEqual((p['mode'], p['repair']['submittedReview'], p['repair']['deferredAnswers']), ('same', rid, 1))
        self.assertNotIn('submittedWhy', p['repair'])
        with self.assertRaisesRegex(facts.Unusable, 'a pending draft'):
            self.prepare()
        not_auto, sent, two, other = (self.led() for _ in range(4))
        not_auto['reviews'][-1]['answerPublications'][0]['auto'] = False
        sent['reviews'][-1]['answerPublications'][0]['receipts'] = {'answer': {'sent': True}}
        two['reviews'][-1]['answerPublications'].append({**two['reviews'][-1]['answerPublications'][0], 'auto': False})
        other['reviews'][0].setdefault('answerPublications', []).append(other['reviews'][-1]['answerPublications'].pop())
        for name, led in (('not auto', not_auto), ('sent', sent), ('two bundles', two), ("another review's", other)):
            Path(self.p['ledger']).write_text(json.dumps(led))
            with self.subTest(name), self.assertRaisesRegex(facts.Unusable, 'a pending draft'):
                self.prepare('--auto-fix')

    def test_a_reply_after_the_deferred_judgment_keeps_its_finding_held_and_its_stale_answer_out(self):
        self.deferred()
        self.comment(951, 'contrib', 'still intentional')
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        got = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--fixable', '--threads', str(snap), '--head', self.head])['fixable']
        self.assertEqual(([f['id'] for f in got['fix']], [(h['findingId'], h['why']) for h in got['held']]), (['pr7-f2'], [('pr7-f1', 'replied')]))
        out = self.post()
        self.assertEqual([(e['findingId'], e['state']) for e in out['staged']], [('pr7-f1', 'skipped')], 'the stale answer is never sent')
        self.gh.submit(out['review']['reviewId'])
        snap = self.snapshot((950, 'contrib', 'intentional', False), (951, 'contrib', 'still intentional', False))
        self.assertEqual([d['findingId'] for d in self.disputes(snap)], ['pr7-f1'], 'the newer reply waits for its judgment')

    def test_auto_fix_reuses_a_handed_over_review_once_the_human_submitted_it(self):
        self.upheld_again()
        self.crash_at('POST')
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto', '--defer-answers')
        out = self.post('--auto', '--defer-answers')
        self.assertEqual(out['status'], 'drafted', 'handed over')
        with self.assertRaisesRegex(facts.Unusable, 'still open on the PR'):
            self.prepare('--auto-fix')
        self.gh.submit(self.review()['receipts']['review']['reviewId'])
        p = self.prepare('--auto-fix')
        self.assertEqual((p['mode'], p['repair']['submittedReview'], p['repair']['deferredAnswers']),
                         ('same', self.review()['receipts']['review']['reviewId'], 1))
        out = self.post()
        self.assertEqual([(e['kind'], e['state']) for e in out['staged']], [('answer', 'staged')], 'plain post.py still publishes them')

    def test_auto_fix_on_the_same_head_without_a_submitted_review_names_why(self):
        self.save(self.result_for(self.p, draft={'event': 'COMMENT', 'body': 'Again.', 'comments': [], 'replies': []}), reason='again')
        self.mark_posted(self.p)
        p = self.prepare('--auto-fix')
        self.assertEqual((p['mode'], p['repair']['submittedReview']), ('same', None))
        self.assertRegex(p['repair']['submittedWhy'], 'not one submitted on')
        self.assertNotIn('deferredAnswers', p['repair'])

    def test_deferred_answers_leave_the_recheck_free_and_are_judged_again_on_the_repaired_head(self):
        self.upheld_again()
        self.assertEqual(self.post('--auto', '--defer-answers')['answers'], {'status': 'deferred'})
        self.commit('src/core/c.c', 'int c;\n', 'repair')
        self.head = self.push_pr()
        p = self.prepare()
        self.assertEqual(p['mode'], 'incremental')
        self.assertEqual([d['findingId'] for d in self.disputes(self.snapshot((950, 'contrib', 'intentional', False)))], ['pr7-f1'],
                         'the pushback is judged again on the repaired head')
        rec = self.dispute('upheld', {'body': 'Still stands after the repair.', 'resolve': False})
        self.save(self.result_for(p, findings=[{'id': 'pr7-f1', 'status': 'upheld', 'disputes': [rec]}],
                                  draft={'event': 'COMMENT', 'body': 'Recheck.', 'comments': [], 'replies': []}))
        out = self.post('--auto')
        self.assertEqual((out['status'], out['answers']['status']), ('posted', 'drafted'))
        self.assertEqual([[p['head'] == self.head, p['status']] for p, r in ledger.publications(self.led()) if p is not r],
                         [[False, 'pending'], [True, 'drafted']], 'the earlier head\'s answers are never published on this one')


class Threads(Case):
    def test_every_comment_with_its_thread_and_ours_marked(self):
        self.push_pr()
        self.gh.reviews = {1: {'id': 1, 'body': 'Looks off <!-- agentrc-pr-review:x:y -->', 'user': {'login': ME, 'type': 'User'}},
                           2: {'id': 2, 'body': '', 'user': {'login': 'coderabbitai[bot]', 'type': 'Bot'}}}
        self.gh.inline = [{'id': 10, 'body': 'nit', 'user': {'login': ME, 'type': 'User'}, 'path': 'a.c', 'line': 3,
                           'pull_request_review_id': 1},
                          {'id': 11, 'body': 'bug', 'user': {'login': 'coderabbitai[bot]', 'type': 'Bot'}, 'path': 'b.c',
                           'line': None, 'original_line': 9, 'pull_request_review_id': 2}]
        self.gh.issue = [{'id': 20, 'body': 'thanks', 'user': {'login': 'contrib', 'type': 'User'}}]
        self.gh.threads = [{'id': 'T1', 'isResolved': False, 'isOutdated': False, 'comments': {'nodes': [{'databaseId': 10}]}},
                           {'id': 'T2', 'isResolved': True, 'isOutdated': True, 'comments': {'nodes': [{'databaseId': 11}]}}]
        f = self.tmp / 'threads.json'
        out = self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(f)])
        self.assertEqual((out['count'], out['kinds'], out['unresolvedThreads'], out['ours']),
                         (4, {'review-body': 1, 'review': 2, 'issue': 1}, 1, 2))
        got = {c['id']: c for c in json.loads(f.read_text())['comments']}
        self.assertEqual((got[11]['line'], got[11]['bot'], got[11]['threadId'], got[11]['outdated']), (9, True, 'T2', True))
        self.assertEqual(got[11]['digest'], harvest.digest('bug'))


class Reconcile(PostCase):
    """A posted review's inline comments edited or deleted since are reconciled before a recheck, and an auto post whose
    recheck judged text the PR no longer shows goes to the human (#383)."""

    def posted(self):
        """Our auto review on the head: pr7-f1 inline on line 21, pr7-f2 inline on line 20, pr7-f3 in the body."""
        one = self.result_for(self.p)['findings'][0]
        findings = [one, {**one, 'line': 20, 'why': 'a is shadowed'}, {**one, 'line': 1, 'why': 'far away'}]
        draft = {'event': 'COMMENT', 'body': 'Summary.', 'replies': [],
                 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'b is never initialised', 'finding': 0},
                              {'path': 'src/core/a.c', 'line': 20, 'body': 'a is shadowed', 'finding': 1},
                              {'path': 'src/core/a.c', 'line': 1, 'body': 'far away', 'finding': 2}]}
        self.save(self.result_for(self.p, findings=findings, draft=draft))
        self.assertEqual(self.post('--auto')['status'], 'posted')
        return {f['id']: f.get('commentId') for f in self.review()['findings']}

    def comment(self, cid):
        return next(c for c in self.gh.inline if c['id'] == cid)

    def recheck(self, reason='again'):
        """A second auto review of the head carrying every standing finding, as a recheck saves it."""
        carried = [{'id': i, 'status': 'open'} for i in ('pr7-f1', 'pr7-f2', 'pr7-f3')
                   if any(f['id'] == i and f['status'] == 'open' for f in self.review()['findings'])]
        self.save(self.result_for(self.p, findings=carried, draft={'event': 'COMMENT', 'body': f'Still open: {reason}.', 'comments': [], 'replies': []}),
                  reason=reason)

    def test_prepare_records_an_edit_as_published_and_a_deletion_as_dropped_keeping_ids_and_disputes(self):
        ids = self.posted()
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['findings'][1]['disputes'] = [{'key': 'k', 'judgedHead': self.head, 'state': 'upheld'}]
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.comment(ids['pr7-f1'])['body'] = 'b is never initialised, softened'
        self.gh.inline = [c for c in self.gh.inline if c['id'] != ids['pr7-f2']]
        rid = self.review()['receipts']['review']['reviewId']
        self.gh.reviews[rid]['body'] = 'Edited summary.'
        got = self.prepare()
        self.assertEqual(got['reconciled'], [{'findingId': 'pr7-f1', 'commentId': ids['pr7-f1'], 'change': 'edited'},
                                             {'findingId': 'pr7-f2', 'commentId': ids['pr7-f2'], 'change': 'deleted'}])
        f1, f2, f3 = self.review()['findings']
        self.assertEqual((f1['id'], f1['status'], f1['commentId'], f1['published']),
                         ('pr7-f1', 'open', ids['pr7-f1'], 'b is never initialised, softened'))
        self.assertEqual((f2['id'], f2['status'], f2['disputes']), ('pr7-f2', 'dropped', [{'key': 'k', 'judgedHead': self.head, 'state': 'upheld'}]))
        self.assertEqual((f3['status'], f3.get('published')), ('open', None), 'a body line is left for the auto-post hold')
        self.assertEqual(self.review()['draft']['comments'][0]['body'], 'b is never initialised', 'the draft keeps what we posted')
        self.assertEqual(self.prepare()['reconciled'], [], 'once recorded, nothing changes again')

    def test_an_edit_gh_rewrites_into_a_new_escape_is_recorded_once(self):
        """gh's rewrite is not idempotent: `\\u001cu001b` reads back `\\^\\u001b`, which read again would be `\\^\\^[`."""
        ids = self.posted()
        self.comment(ids['pr7-f1'])['body'] = 'edited: \\u001cu001b'
        self.assertEqual([r['change'] for r in self.prepare()['reconciled']], ['edited'])
        self.assertEqual(self.review()['findings'][0]['published'], 'edited: \\^\\u001b')
        self.assertEqual(self.prepare()['reconciled'], [], 'the text recorded as read is the text read')
        self.recheck()
        self.assertEqual(self.post('--auto')['status'], 'posted')

    @mock.patch.object(harvest.gh_retry.time, 'sleep')  # lib/gh_retry.py's waits before a failed read is made again
    def test_an_unreadable_listing_never_reads_as_a_deletion(self, _sleep):
        self.posted()
        before = Path(self.p['ledger']).read_text()
        self.gh.comments_fail = True
        with self.assertRaisesRegex(facts.Unusable, 'HTTP 502'):
            self.prepare()
        self.assertEqual(Path(self.p['ledger']).read_text(), before)

    def test_an_auto_post_whose_recheck_judged_text_edited_or_deleted_since_goes_to_the_human(self):
        ids = self.posted()
        self.recheck()
        self.comment(ids['pr7-f1'])['body'] = 'edited after the recheck'
        got = self.post('--auto')
        self.assertEqual(got['status'], 'drafted')
        self.assertIn('pr7-f1 edited', got['handedOver'])
        self.assertEqual(len(self.gh.submits), 1, 'only the first review was submitted')

    def test_an_auto_post_recovered_after_a_push_reads_no_snapshot_for_stale_text(self):
        self.posted()
        self.recheck()
        self.crash_at('POST')
        with self.assertRaises(KeyboardInterrupt):
            self.post('--auto')
        old = self.head
        self.commit('src/core/a.c', 'int z;\n', 'z')
        self.push_pr()
        with mock.patch.object(post, 'snapshot', side_effect=AssertionError('a snapshot while recovering')):
            got = self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', old, '--auto'])
        self.assertEqual((got['status'], got['review']['recovered'], got['handedOver']), ('drafted', True, 'the PR head moved before the submit'))

    def test_an_auto_post_after_a_reconciled_edit_is_submitted_and_a_body_edit_holds_it(self):
        ids = self.posted()
        first = self.review()['receipts']['review']['reviewId']
        self.comment(ids['pr7-f1'])['body'] = 'b is never initialised, softened'
        self.assertEqual(len(self.prepare()['reconciled']), 1)
        self.recheck()
        self.assertEqual(self.post('--auto')['status'], 'posted', 'the recheck judged the text the PR shows')
        self.gh.reviews[self.review()['receipts']['review']['reviewId']]['body'] = 'Still open, edited.'
        self.recheck('a third')
        self.assertEqual(self.post('--auto')['status'], 'posted', 'an edit of a body that states no finding holds nothing')
        self.gh.reviews[first]['body'] = self.gh.reviews[first]['body'].replace('far away', 'far')
        self.recheck('a fourth')
        got = self.post('--auto')
        self.assertEqual(got['status'], 'drafted')
        self.assertIn('pr7-f3 edited', got['handedOver'])


class Ownership(PostCase):
    """threads.py takes the comments our ledger receipted for ours, whatever the human made of the review body (#433)."""

    def ours(self):
        f = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(f)])
        return {(c['kind'], c['id']): c['ours'] for c in json.loads(f.read_text())['comments']}

    def test_a_blanked_review_body_keeps_its_receipted_comments_ours_and_an_unrelated_one_of_ours_stays_external(self):
        self.save(self.result_for(self.p))
        rid = self.post('--auto')['review']['reviewId']
        root = self.review()['findings'][0]['commentId']
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['repairs'] = [{'findingId': 'pr7-f1', 'commentId': root, 'replyId': 990}]
        Path(self.p['ledger']).write_text(json.dumps(led))
        # A fix note lands in a marker-less review of its own, as post.py --fixed's reply does; 991 is ours by
        # author only, in a review of no run of ours.
        self.gh.reviews[77] = {'id': 77, 'body': '', 'state': 'COMMENTED', 'user': {'login': ME}}
        self.gh.reviews[78] = {'id': 78, 'body': 'my own aside', 'state': 'COMMENTED', 'user': {'login': ME}}
        self.gh.inline += [{'id': 990, 'in_reply_to_id': root, 'body': 'Fixed in abc: x', 'user': {'login': ME},
                            'pull_request_review_id': 77, 'created_at': self.gh.tick()},
                           {'id': 991, 'in_reply_to_id': root, 'body': 'also see b.c', 'user': {'login': ME},
                            'pull_request_review_id': 78, 'created_at': self.gh.tick()}]
        want = {('review', root): True, ('review', 990): True, ('review', 991): False, ('review-body', 78): False}
        got = self.ours()
        self.assertEqual(({k: got[k] for k in want}, got[('review-body', rid)]), (want, True))
        self.gh.reviews[rid]['body'] = ''
        got = self.ours()
        self.assertEqual(({k: got[k] for k in want}, ('review-body', rid) in got), (want, False), 'a blanked body keeps what was receipted')
        next(c for c in self.gh.inline if c['id'] == 990)['user'] = {'login': 'contrib'}
        self.assertFalse(self.ours()[('review', 990)], 'a receipted id is ours only while we wrote it')


class GhReads(unittest.TestCase):
    """lib/gh_reads.py's as_gh_reads over the exact bytes of hathach/agentrc#461's body: as GitHub serves it (curl)
    and as gh 2.103.3 printed it."""
    GITHUB = rb'"- The JSON line escapes ESC as `\\u001b`, so only a relay that decodes the field and copies it is at risk."'
    GH = rb'"- The JSON line escapes ESC as `\\^[`, so only a relay that decodes the field and copies it is at risk."'

    def test_the_text_gh_returns_for_what_github_stores(self):
        self.assertEqual(lib_gh_reads.as_gh_reads(json.loads(self.GITHUB)), json.loads(self.GH))
        self.assertEqual(lib_gh_reads.as_gh_reads(json.loads(self.GH)), json.loads(self.GH), 'read text reads the same again')

    def test_each_control_escape_and_character_as_the_sanitizer_writes_it_and_neighbours_stay_apart(self):
        for sent, read in (('\\u001b', '\\^['), ('\\u001B', '\\^['), ('\x1b', '^['), ('\\\x1b', '\\^['),
                           ('\\\\u001b', '\\\\^['), ('\\u001a', '\\^Z'), ('\\u001c', '\\^\\'), ('\x9b\x9c', '^[^\\'),
                           ('\\U001b', '\\U001b'), ('\\u0009', '\\u0009'), ('\\u007f', '\\u007f'), ('\t\n\r\x0b\x7f', '\t\n\r\x0b\x7f'),
                           ('plain text', 'plain text')):
            with self.subTest(sent=sent):
                self.assertEqual(lib_gh_reads.as_gh_reads(sent), read)
        self.assertNotEqual(lib_gh_reads.as_gh_reads('\\u001b'), lib_gh_reads.as_gh_reads('\x1b'))
        self.assertNotEqual(lib_gh_reads.as_gh_reads('`\\u001b`'), lib_gh_reads.as_gh_reads('`\\u001a`'))

    def test_read_text_is_compared_with_ours_mapped_once(self):
        sent, read = json.loads(self.GITHUB), json.loads(self.GH)
        self.assertTrue(lib_gh_reads.reads_as_sent(read, sent))
        self.assertFalse(lib_gh_reads.reads_as_sent(sent, sent), 'the text as sent is not what gh reads')
        self.assertFalse(lib_gh_reads.reads_as_sent(read, read.replace('^[', '^Z')))
        self.assertFalse(lib_gh_reads.reads_as_sent(None, ''))


class TransientReads(unittest.TestCase):
    """#523: prepare.py's gh_json makes a read again on HTTP 502, 503 or 504; an exit it accepts is an answer."""

    def gh(self, answers, *argv, ok=(0,)):
        calls, waits = [], []

        def run(*a, ok=(0,)):
            calls.append(a)
            got = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(got, Exception):
                raise got
            return got
        with mock.patch.object(prepare, 'run', run), mock.patch.object(prepare.gh_retry.time, 'sleep', waits.append):
            try:
                return prepare.gh_json(*argv, ok=ok), calls, waits
            except facts.Unusable as e:
                return e, calls, waits

    def test_a_transient_error_is_read_again_and_exhaustion_raises_the_last(self):
        argv = ('api', f'repos/{REPO}', '--jq', '.permissions')
        self.assertEqual(self.gh([facts.Unusable('gh api: HTTP 503'), (0, '{"push": true}')], *argv), ((0, {'push': True}), [mock.ANY] * 2, [2]))
        got, calls, waits = self.gh([facts.Unusable('gh api: HTTP 502')], *argv)
        self.assertEqual((str(got), len(calls), waits), ('gh api: HTTP 502', 3, [2, 5]))

    def test_an_accepted_exit_a_malformed_answer_and_a_rate_limit_are_read_once(self):
        checks = ('pr', 'checks', str(PR), '--repo', REPO, '--json', 'name,state,workflow,link')
        self.assertEqual(self.gh([(8, '[]'), (0, '[{}]')], *checks, ok=(0, 1, 8)), ((8, []), [mock.ANY], []), 'gh exits 8 while checks are pending')
        for what, answers in (('not JSON', [(0, '<html>'), (0, '{}')]),
                              ('a rate limit', [facts.RateLimited('gh api: HTTP 503 rate limit', {'resetAt': None}), (0, '{}')])):
            with self.subTest(what):
                got, calls, waits = self.gh(answers, 'api', 'user')
                self.assertIsInstance(got, facts.Unusable)
                self.assertEqual((len(calls), waits), (1, []))


class ResolveDue(unittest.TestCase):
    """ledger.resolve_due over reviews on the PR and a snapshot with our thread open."""
    SNAP = {'threads': [{'threadId': 'T', 'resolved': False, 'commentIds': [9, 10]}]}

    def due(self, *reviews):
        led = {'reviews': [{'status': 'posted', 'receipts': rec, 'findings': [{'id': 'f1', 'commentId': 9, 'status': st}]}
                           for st, rec in reviews]}
        return ledger.resolve_due(led, self.SNAP)

    def test_what_closed_a_finding_before_it_stood_again_no_longer_counts(self):
        closed = {'staged': [{'kind': 'fixnote', 'findingId': 'f1', 'commentId': 9, 'replyId': 10, 'state': 'published', 'resolve': True}],
                  'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'resolved'}]}
        self.assertEqual(self.due(('fixed', closed), ('upheld', {}), ('fixed', {})), ({'f1': {'replied': False}}, []))

    def test_a_settled_finding_our_published_reply_closes_is_due_though_not_fixed(self):
        conceded = {'staged': [{'kind': 'answer', 'findingId': 'f1', 'commentId': 9, 'replyId': 10, 'state': 'published', 'resolve': True}],
                    'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'deferred'}]}
        self.assertEqual(self.due(('withdrawn', conceded)), ({'f1': {'replied': True}}, []))
        conceded['staged'][0]['replyId'] = 11
        self.assertEqual(self.due(('withdrawn', conceded)), ({}, []), 'our reply was deleted since: nothing closes it')
        self.assertEqual(self.due(('withdrawn', {})), ({}, []), 'no reply of ours: never resolved bare')

    def test_a_fixed_finding_is_due_with_no_reply_and_a_held_mark_holds_it(self):
        self.assertEqual(self.due(('fixed', {'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'deferred', 'error': 'x'}]})),
                         ({'f1': {'replied': False}}, []), 'a deferred resolve is due again')
        held = {'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'held', 'error': 'reopened after it was resolved'}]}
        self.assertEqual(self.due(('fixed', held)), ({}, [{'findingId': 'f1', 'commentId': 9, 'why': 'reopened after it was resolved'}]))
        self.assertEqual(self.due(('fixed', held), ('open', {}), ('fixed', {})), ({'f1': {'replied': False}}, []),
                         'standing again: the hold no longer counts')

    def test_a_resolve_a_deleted_review_sent_holds_its_reopened_thread(self):
        led = {'reviews': [{'status': 'posted', 'receipts': {}, 'findings': [{'id': 'f1', 'commentId': 9, 'status': 'fixed'}]},
                           {'status': 'declined', 'receipts': {'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'resolved'}]},
                            'findings': [{'id': 'f1', 'commentId': 9, 'status': 'fixed'}]}]}
        self.assertEqual(ledger.resolve_due(led, self.SNAP), ({}, [{'findingId': 'f1', 'commentId': 9, 'why': 'reopened after it was resolved'}]),
                         'its resolve stands on GitHub whatever became of the review')
        led['reviews'].append({'status': 'posted', 'receipts': {}, 'findings': [{'id': 'f1', 'commentId': 9, 'status': 'open'}]})
        self.assertEqual(ledger.resolve_marks(led), {}, 'standing again on the PR: the mark no longer counts')

    def test_a_concession_resolve_deferred_after_our_resolve_was_reopened_is_due_again(self):
        ours = {'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'resolved'}]}
        conceded = {'staged': [{'kind': 'answer', 'findingId': 'f1', 'commentId': 9, 'replyId': 10, 'state': 'published', 'resolve': True}],
                    'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'deferred', 'error': 'the PR is closed'}]}
        self.assertEqual(self.due(('fixed', ours), ('withdrawn', conceded)), ({'f1': {'replied': True}}, []),
                         'the deferred mark replaces our reopened resolve: due again, not held')
        conceded['resolved'][0].update(state='observed', error=None)
        self.assertEqual(self.due(('fixed', ours), ('withdrawn', conceded)),
                         ({}, [{'findingId': 'f1', 'commentId': 9, 'why': 'reopened after it was resolved'}]),
                         'an observed mark leaves our resolve the last: reopened since, it is held')

    def test_marks_are_read_in_the_order_they_were_made_not_the_ledger_order(self):
        """A concession on review A resolved after a later review B of the same head, which the human deleted, deferred."""
        conceded = {'staged': [{'kind': 'answer', 'findingId': 'f1', 'commentId': 9, 'replyId': 10, 'state': 'published', 'resolve': True}],
                    'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'sent', 'error': None, 'seq': 2}]}
        led = {'reviews': [{'status': 'posted', 'receipts': {}, 'findings': [{'id': 'f1', 'commentId': 9, 'status': 'withdrawn'}],
                            'answerPublications': [{'status': 'posted', 'receipts': conceded}]},
                           {'status': 'declined', 'findings': [{'id': 'f1', 'commentId': 9, 'status': 'fixed'}],
                            'receipts': {'resolved': [{'findingId': 'f1', 'commentId': 9, 'state': 'deferred', 'error': 'x', 'seq': 1}]}}]}
        self.assertEqual(ledger.resolve_due(led, self.SNAP), ({}, [{'findingId': 'f1', 'commentId': 9, 'why': 'resolve unconfirmed'}]),
                         'the later unconfirmed resolve holds the thread, never tried again')
        self.assertEqual(ledger.next_seq(led), 3)


class Lock(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        self.path = tmp / 'pr-review' / '7.json'

    def test_a_second_process_waits_for_the_holder_to_leave_the_block(self):
        holder = subprocess.Popen(
            [sys.executable, '-c', 'import sys; sys.path.insert(0, sys.argv[1]); import ledger; from pathlib import Path\n'
             'with ledger.locked(Path(sys.argv[2])):\n print("held", flush=True); sys.stdin.readline()\n'
             'print("released", flush=True); sys.stdin.read()',
             str(SCRIPTS), str(self.path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.stdin.close)
        self.addCleanup(holder.stdout.close)
        self.assertEqual(holder.stdout.readline().strip(), 'held')
        got, again = threading.Event(), threading.Event()

        def take():
            with ledger.locked(self.path):
                got.set()
            with ledger.locked(self.path):
                again.set()
        t = threading.Thread(target=take, daemon=True)
        t.start()
        self.assertFalse(got.wait(0.5), 'the lock was taken while another process held it')
        holder.stdin.write('\n')
        holder.stdin.flush()
        self.assertEqual(holder.stdout.readline().strip(), 'released')
        self.assertTrue(got.wait(10), 'the lock was not taken once its holder left the block')
        self.assertTrue(again.wait(10), 'the lock was not taken again in the process that released it')
        self.assertIsNone(holder.poll(), 'the holder is still alive: leaving the block released it, not exiting')
        t.join()

    @unittest.skipUnless(os.name == 'nt', 'msvcrt locking')
    def test_a_locking_error_that_is_not_contention_is_raised(self):
        raised = []

        def take():
            try:
                with ledger.locked(self.path):
                    pass
            except OSError as e:
                raised.append(e.errno)
        with mock.patch.object(facts.msvcrt, 'locking', side_effect=OSError(errno.EBADF, 'bad file descriptor')):
            t = threading.Thread(target=take, daemon=True)
            t.start()
            t.join(5)
        self.assertEqual(raised, [errno.EBADF], 'retried as if the lock were held')


class Store(unittest.TestCase):
    def test_a_reader_holding_the_ledger_open_only_delays_the_write(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / '7.json'
        path.write_text('{}\n', encoding='utf-8')
        reader = open(path, encoding='utf-8')
        self.addCleanup(reader.close)
        later = threading.Timer(0.2, reader.close)
        later.start()
        self.addCleanup(later.join)
        ledger.store(path, {'v': 1})
        self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'v': 1})


class RepoOf(unittest.TestCase):
    def test_without_repo_the_checkouts_one_github_repository_is_named(self):
        with contextlib.chdir(remotes_checkout(self, ('origin', 'https://github.com/o/r.git'))), \
                mock.patch.dict(os.environ, git_env(), clear=True):
            self.assertEqual(ledger.repo_of(None), 'o/r')
        with contextlib.chdir(remotes_checkout(self, ('origin', 'https://github.com/me/r.git'),
                                               ('upstream', 'https://github.com/o/r.git'))), \
                mock.patch.dict(os.environ, git_env(), clear=True), \
                self.assertRaisesRegex(ledger.Unusable, 'none is marked gh-resolved: name the repository'):
            ledger.repo_of(None)


class Result(unittest.TestCase):
    def test_counts_never_bodies(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump({'result': {'status': 'reviewed', 'pr': PR, 'head': 'a' * 40, 'mode': 'full',
                                  'verdict': {'event': 'REQUEST_CHANGES', 'reasons': ['r']},
                                  'findings': [{'status': 'open', 'severity': 'high'}, {'status': 'covered', 'severity': 'low'}],
                                  'claims': [{'verdict': 'refuted'}], 'coverage': {'dropped': [1], 'unverified': [], 'unjudged': []},
                                  'ci': {'state': 'green'}, 'hil': None, 'heldThreads': [{'findingId': 'pr7-f1', 'why': 'resolve unconfirmed'}],
                                  'suppressed': [{'why': 'secret nit', 'severity': 'nit', 'reason': 'recheck-nit'}],
                                  'draft': {'body': 'secret words', 'comments': [{}], 'resolves': [{'findingId': 'pr7-f2', 'commentId': 9}]}}}, f)
        out = result.collect(['--output', f.name])
        self.assertEqual((out['event'], out['findings'], out['openBySeverity'], out['claims'], out['coverage']['dropped']),
                         ('REQUEST_CHANGES', {'open': 1, 'covered': 1}, {'P1 high': 1}, {'refuted': 1}, 1))
        self.assertNotIn('secret words', json.dumps(out))
        self.assertNotIn('secret nit', json.dumps(out))
        self.assertEqual(out['suppressedNits'], 1)
        r = json.loads(Path(f.name).read_text())
        r['result']['suppressed'].append({'why': 'capped nit', 'severity': 'nit', 'reason': 'nit-cap'})
        Path(f.name).write_text(json.dumps(r))
        self.assertEqual(result.collect(['--output', f.name])['suppressedNits'], 2, 'every reason counts')
        self.assertEqual(out['heldThreads'], [{'findingId': 'pr7-f1', 'why': 'resolve unconfirmed'}])
        self.assertEqual(out['draft'], {'inline': 1, 'resolves': 1, 'bodyChars': 12})
        Path(f.name).write_text('')
        self.assertEqual(result.collect(['--output', f.name])['status'], 'no-result')


class Severity(unittest.TestCase):
    """The one scale: no other word read, reports ordered by it, every copy of it the same."""

    def led(self, *findings):
        rev = {'status': 'posted', 'head': 'a' * 40, 'mergeBase': 'b' * 40, 'mode': 'full', 'reviewedAt': 't',
               'verdict': {'event': 'COMMENT'}, 'findings': [{'status': 'open', 'file': 'src/a.c', 'line': 1, 'why': 'w', **f} for f in findings]}
        return {'v': ledger.VERSION, 'repo': REPO, 'pr': PR, 'reviews': [rev]}

    def test_a_word_off_the_scale_is_refused(self):
        for word in ('major', 'severe'):
            with self.assertRaisesRegex(facts.Unusable, f"severity '{word}' is on no known scale"):
                ledger.show(self.led({'id': 'f1', 'severity': word}))

    def test_fixed_and_withdrawn_ids_stay_on_their_record_and_are_never_recycled(self):
        led = self.led({'id': f'pr{PR}-f1', 'status': 'fixed', 'severity': 'high'}, {'id': f'pr{PR}-f2', 'status': 'withdrawn', 'severity': 'low'},
                       {'id': f'pr{PR}-f3', 'severity': 'medium'})
        self.assertEqual([f['id'] for f in ledger.show(led)['open']], [f'pr{PR}-f3'])
        again = {'status': 'open', 'file': 'src/a.c', 'line': 1, 'why': 'w', 'severity': 'high'}
        out = ledger.number(led, {'findings': [{'id': f'pr{PR}-f3', 'status': 'open'}, again]})
        self.assertEqual([f['id'] for f in out], [f'pr{PR}-f3', f'pr{PR}-f4'], 'a closed id is never recycled')
        self.assertEqual({f['id']: f['status'] for f in led['reviews'][0]['findings']},
                         {f'pr{PR}-f1': 'fixed', f'pr{PR}-f2': 'withdrawn', f'pr{PR}-f3': 'open'})

    def test_reports_order_by_severity_then_confidence_then_place_and_ids_never_move(self):
        led = self.led({'id': 'pr7-f1', 'severity': 'low', 'confidence': 'high'}, {'id': 'pr7-f2', 'severity': 'high', 'confidence': 'low'},
                       {'id': 'pr7-f3', 'severity': 'high', 'confidence': 'high', 'line': 9}, {'id': 'pr7-f4', 'severity': 'high', 'confidence': 'high', 'line': 2},
                       {'id': 'pr7-f5', 'severity': 'nit'})
        self.assertEqual([f['id'] for f in ledger.show(led)['open']], ['pr7-f4', 'pr7-f3', 'pr7-f2', 'pr7-f1', 'pr7-f5'])
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            self.addCleanup(os.unlink, f.name)
            json.dump({'result': {'status': 'reviewed', 'pr': PR, 'head': 'a' * 40, 'findings': [
                {'status': 'open', 'severity': s} for s in ('nit', 'high', 'critical', 'high', 'medium')]}}, f)
        self.assertEqual(list(result.collect(['--output', f.name])['openBySeverity'].items()),
                         [('P0 critical', 1), ('P1 high', 2), ('P2 medium', 1), ('P4 nit', 1)])

    def test_every_copy_of_the_scale_is_the_one_in_finding_verifier(self):
        role = (ROOT / 'agents' / 'finding-verifier.md').read_text(encoding='utf-8')
        self.assertEqual(tuple(re.findall(r'^\| `(\w+)` \|', role, re.M)), ledger.LEVELS)
        facts_ = re.findall(r'^- `(\w+)`: ', role.split('## Severity')[1], re.M)
        self.assertEqual(facts_, ['consequence', 'path', 'variants', 'recovery'])
        for wf in ('code-audit.js', 'pr-review.js'):
            src = (ROOT / 'workflows' / wf).read_text(encoding='utf-8')
            for const, want in (('LEVELS', ledger.LEVELS), ('CONFIDENCE', ledger.CONFIDENCE)):
                got = re.search(rf"^const {const} = \[([^\]]*)\]", src, re.M).group(1)
                self.assertEqual(tuple(re.findall(r"'(\w+)'", got)), want, f'{wf} {const}')
            got = re.search(r"^const IMPACT = \{.*?required: \[([^\]]*)\]", src, re.M | re.S).group(1)
            self.assertEqual(re.findall(r"'(\w+)'", got), facts_, f'{wf} IMPACT')


class Workflow(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'needs Node.js')
    def test_stub_harness_passes(self):
        done = subprocess.run(['node', str(ROOT / 'tests' / 'pr_review_harness.mjs')], capture_output=True, encoding='utf-8', errors='replace')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class Fixable(PostCase):
    """ledger.py show --fixable: what an auto-fix repair may take from the review we submitted."""

    def setUp(self):
        super().setUp()
        two = [{'file': 'src/core/a.c', 'line': 21, 'why': 'b is never initialised', 'severity': 'high', 'dimension': 'correctness', 'status': 'open'},
               {'file': 'src/core/a.c', 'line': 1, 'why': 'a shadows a global', 'severity': 'medium', 'dimension': 'correctness', 'status': 'open'}]
        draft = {'event': 'REQUEST_CHANGES', 'body': 'Summary.', 'replies': [],
                 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'b is never initialised', 'finding': 0},
                              {'path': 'src/core/a.c', 'line': 1, 'body': 'a shadows a global', 'finding': 1}]}
        self.save(self.result_for(self.p, findings=two, draft=draft, verdict={'event': 'REQUEST_CHANGES', 'reasons': ['r']}))
        self.assertEqual(self.post('--auto')['status'], 'posted')
        self.root = self.review()['findings'][0]['commentId']
        self.pristine = Path(self.p['ledger']).read_text()

    def snap(self):
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        return snap, json.loads(snap.read_text())

    def show_fixable(self, snap, head=None):
        return self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--fixable', '--threads', str(snap),
                                  '--head', head or self.head])['fixable']

    def fixable(self, head=None):
        return self.show_fixable(self.snap()[0], head)

    def held(self, got):
        return [(h['findingId'], h['why']) for h in got['held']]

    def test_an_untouched_review_offers_every_standing_finding_inline_or_moved_into_the_body(self):
        got = self.fixable()
        self.assertEqual(([f['id'] for f in got['fix']], got['held'], got['autoPost']), (['pr7-f1', 'pr7-f2'], [], True))
        self.assertIsNone(self.review()['findings'][1].get('commentId'), 'the second finding stands in the review body')

    def test_a_recheck_s_suppressed_nit_is_nothing_to_repair_or_hold(self):
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['suppressed'] = [{'file': 'src/core/a.c', 'line': 5, 'dimension': 'correctness', 'severity': 'nit',
                                            'why': 'naming', 'reason': 'recheck-nit'}]
        Path(self.p['ledger']).write_text(json.dumps(led))
        got = self.fixable()
        self.assertEqual(([f['id'] for f in got['fix']], got['held'], got['autoPost']), (['pr7-f1', 'pr7-f2'], [], True))

    def test_an_edited_inline_comment_is_held_and_sends_the_recheck_to_the_human(self):
        next(c for c in self.gh.inline if c['id'] == self.root)['body'] = 'b is never initialised (edited)'
        got = self.fixable()
        self.assertEqual((self.held(got), [f['id'] for f in got['fix']], got['autoPost']), ([('pr7-f1', 'edited')], ['pr7-f2'], False))

    def test_a_deleted_inline_comment_is_held(self):
        self.gh.inline = [c for c in self.gh.inline if c['id'] != self.root]
        self.gh.threads = []
        self.assertEqual(self.held(self.fixable()), [('pr7-f1', 'deleted')])

    def test_an_edited_review_body_holds_the_finding_moved_into_it(self):
        rid = self.review()['receipts']['review']['reviewId']
        self.gh.reviews[rid]['body'] = self.gh.reviews[rid]['body'].replace('a shadows', 'a may shadow')
        got = self.fixable()
        self.assertEqual((self.held(got), [f['id'] for f in got['fix']], got['autoPost']), ([('pr7-f2', 'edited')], ['pr7-f1'], False))

    def in_body(self):
        out = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(self.snap()[0])])
        return {f['id']: f.get('inBody', False) for f in out['open']}

    def test_a_finding_is_in_the_body_only_while_the_pr_shows_that_body_as_posted(self):
        self.assertEqual(self.in_body(), {'pr7-f1': False, 'pr7-f2': True}, 'the inline one has its thread, not a body line')
        led = json.loads(Path(self.p['ledger']).read_text())
        del led['reviews'][-1]['draft']['moved'][0]['renderedLine']
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.assertEqual(self.in_body()['pr7-f2'], True, 'a draft saved before renderedLine is placed by its body too')
        rid = self.review()['receipts']['review']['reviewId']
        posted = self.gh.reviews[rid]['body']
        self.gh.reviews[rid]['body'] = posted.replace('a shadows', 'a may shadow')
        self.assertEqual(self.in_body()['pr7-f2'], False, 'an edited body no longer states it as we did')
        self.gh.reviews[rid]['body'] = posted
        del self.gh.reviews[rid]
        self.assertEqual(self.in_body()['pr7-f2'], False, 'a body the PR no longer shows states nothing')

    def test_a_contributor_reply_holds_the_finding_but_not_the_auto_recheck_and_a_bot_reply_holds_nothing(self):
        self.gh.inline.append({'id': 950, 'in_reply_to_id': self.root, 'body': 'intentional', 'created_at': self.gh.tick(),
                               'user': {'login': 'contrib'}})
        self.gh.threads[0]['comments']['nodes'].append({'databaseId': 950})
        got = self.fixable()
        self.assertEqual((self.held(got), got['autoPost']), ([('pr7-f1', 'replied')], True))
        self.gh.inline[-1]['user'] = {'login': 'bot[bot]', 'type': 'Bot'}
        self.assertEqual(self.fixable()['held'], [])

    def test_a_snapshot_missing_a_reply_or_the_thread_refuses_rather_than_hide_pushback(self):
        self.gh.inline.append({'id': 950, 'in_reply_to_id': self.root, 'body': 'intentional', 'created_at': self.gh.tick(),
                               'user': {'login': 'contrib'}})
        self.gh.threads[0]['comments']['nodes'].append({'databaseId': 950})
        for drop in ('reply', 'thread'):
            snap, got = self.snap()
            if drop == 'reply':
                got['comments'] = [c for c in got['comments'] if c['id'] != 950]
            else:
                got['threads'] = []
            snap.write_text(json.dumps(got))
            with self.assertRaisesRegex(facts.Unusable, "does not hold pr7-f1's whole thread"):
                self.show_fixable(snap)

    def test_a_disputed_finding_with_edited_text_still_sends_the_recheck_to_the_human(self):
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['findings'][0]['status'] = 'disputed'
        Path(self.p['ledger']).write_text(json.dumps(led))
        next(c for c in self.gh.inline if c['id'] == self.root)['body'] = 'edited'
        got = self.fixable()
        self.assertEqual((self.held(got), got['autoPost']), ([('pr7-f1', 'edited')], False))

    def test_an_unsettled_publication_refuses_since_the_last_review_on_the_pr_is_unknown(self):
        for status in ledger.ONLINE:
            led = json.loads(Path(self.p['ledger']).read_text())
            led['reviews'].append({**led['reviews'][-1], 'status': status, 'head': self.head})
            Path(self.p['ledger']).write_text(json.dumps(led))
            with self.assertRaisesRegex(facts.Unusable, f'a {status} publication .* is not settled'):
                self.fixable()
            led['reviews'].pop()
            led['reviews'][-1]['answerPublications'] = [{'head': self.head, 'status': status, 'answers': [], 'receipts': {}}]
            Path(self.p['ledger']).write_text(json.dumps(led))
            with self.assertRaisesRegex(facts.Unusable, 'is not settled'):
                self.fixable()
            del led['reviews'][-1]['answerPublications']
            Path(self.p['ledger']).write_text(json.dumps(led))

    def test_a_disputed_or_unplaced_finding_is_held(self):
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['findings'][0]['status'] = 'disputed'
        led['reviews'][-1]['draft']['moved'] = []
        Path(self.p['ledger']).write_text(json.dumps(led))
        got = self.fixable()
        self.assertEqual((self.held(got), got['autoPost']), ([('pr7-f1', 'disputed'), ('pr7-f2', 'unmapped')], False))

    def carried(self, found, name='c'):
        """A later review on a new head (a commit of src/core/<name>.c) carrying `found`, posted; the fixable view of it."""
        self.commit(f'src/core/{name}.c', f'int {name};\n', name)
        head = self.push_pr()
        p = self.prepare()
        self.assertEqual(p['mode'], 'incremental')
        self.save(self.result_for(p, findings=found, draft={'event': 'REQUEST_CHANGES', 'body': 'Still open.', 'comments': [], 'replies': []},
                                  verdict={'event': 'REQUEST_CHANGES', 'reasons': ['r']}))
        self.head = head
        self.assertEqual(self.post('--auto')['status'], 'posted')
        return self.fixable(head)

    def test_a_carried_finding_is_placed_by_the_review_that_published_it(self):
        got = self.carried([{'id': 'pr7-f1', 'file': 'src/core/a.c', 'line': 21, 'why': 'b is never initialised', 'severity': 'high',
                             'dimension': 'correctness', 'status': 'open'}])
        self.assertEqual(([f['id'] for f in got['fix']], got['held']), (['pr7-f1'], []))

    def group(self, change=None, muted=True):
        """The setUp review as one defect led by its first finding, its second left out as the muted member (no text
        of its own); muted=None leaves the key out, as a review saved before the flag does."""
        led = json.loads(self.pristine)
        rev = led['reviews'][-1]
        rev['draft']['moved'] = []
        for k, f in enumerate(rev['findings']):
            f.update(defect=0, lead=k == 0)
        if muted is None:
            rev['findings'][1].pop('muted', None)
        else:
            rev['findings'][1]['muted'] = muted
        if change:
            change(rev)
        Path(self.p['ledger']).write_text(json.dumps(led))
        return self.fixable()

    def outcome(self, got):
        return [f['id'] for f in got['fix']], self.held(got), got['autoPost']

    def test_a_muted_finding_is_held_grouped_and_does_not_hold_the_recheck(self):
        got = self.group()
        self.assertEqual(([f['id'] for f in got['fix']], got['held'], got['autoPost']),
                         (['pr7-f1'], [{'findingId': 'pr7-f2', 'commentId': None, 'why': 'grouped'}], True))
        self.assertEqual(self.outcome(self.group(lambda r: r['findings'].reverse())), (['pr7-f1'], [('pr7-f2', 'grouped')], True))

    def test_an_unplaced_finding_not_muted_stays_unmapped_as_one_saved_before_the_flag(self):
        for muted in (False, None):
            with self.subTest(muted=muted):
                self.assertEqual(self.outcome(self.group(muted=muted)), (['pr7-f1'], [('pr7-f2', 'unmapped')], False))

    def test_a_muted_finding_with_text_of_its_own_on_the_pr_is_judged_by_it(self):
        self.assertEqual(self.outcome(self.group(lambda r: r['draft'].update(moved=json.loads(self.pristine)['reviews'][-1]['draft']['moved']))),
                         (['pr7-f1', 'pr7-f2'], [], True))

    def test_a_contested_lead_no_longer_states_its_group(self):
        # The recheck may withdraw a disputed or replied lead and judge its muted mate without the lead's thread.
        self.assertEqual(self.outcome(self.group(lambda r: r['findings'][0].update(status='disputed'))),
                         ([], [('pr7-f1', 'disputed'), ('pr7-f2', 'unmapped')], False))
        self.gh.inline.append({'id': 950, 'in_reply_to_id': self.root, 'body': 'intentional', 'created_at': self.gh.tick(),
                               'user': {'login': 'contrib'}})
        self.gh.threads[0]['comments']['nodes'].append({'databaseId': 950})
        self.assertEqual(self.outcome(self.group()), ([], [('pr7-f1', 'replied'), ('pr7-f2', 'unmapped')], False))

    def test_a_muted_finding_whose_group_text_no_longer_stands_is_unmapped(self):
        self.assertEqual(self.outcome(self.group(lambda r: r['findings'][0].update(defect=1))), (['pr7-f1'], [('pr7-f2', 'unmapped')], False),
                         'a lead of another defect does not state it')
        # The lead's text edited or deleted on the PR, or deleted from the pending review before the human submitted it.
        next(c for c in self.gh.inline if c['id'] == self.root)['body'] = 'edited'
        self.assertEqual(self.outcome(self.group()), ([], [('pr7-f1', 'edited'), ('pr7-f2', 'unmapped')], False))
        self.gh.inline = [c for c in self.gh.inline if c['id'] != self.root]
        self.gh.threads = []
        self.assertEqual(self.outcome(self.group()), ([], [('pr7-f1', 'deleted'), ('pr7-f2', 'unmapped')], False))
        self.assertEqual(self.outcome(self.group(lambda r: r['findings'][0].update(status='dropped'))), ([], [('pr7-f2', 'unmapped')], False))

    def test_a_lead_saved_without_the_flag_or_a_mate_posted_beside_its_group_does_not_state_it(self):
        self.assertEqual(self.outcome(self.group(lambda r: r['findings'][0].pop('lead'))), (['pr7-f1'], [('pr7-f2', 'unmapped')], False))

        def beside(r):
            # The lead dropped; pr7-f1's comment, still standing, is that of a mate posted beside its group.
            r['findings'].append({**r['findings'][0], 'id': 'pr7-f3', 'commentId': None, 'status': 'dropped'})
            r['findings'][0]['lead'] = False
        self.assertEqual(self.outcome(self.group(beside)), (['pr7-f1'], [('pr7-f2', 'unmapped')], False))

    def bot_claim(self, resolved=False):
        """A bot's inline comment 900, on its own thread, claiming the group's defect; the change adding its claim."""
        self.gh.inline.append({'id': 900, 'path': 'src/core/a.c', 'line': 1, 'body': 'a shadows a global', 'created_at': self.gh.tick(),
                               'user': {'login': 'bot[bot]', 'type': 'Bot'}})
        self.gh.threads.append({'id': 'T900', 'isResolved': resolved, 'isOutdated': False, 'comments': {'nodes': [{'databaseId': 900}]}})

        def claimed(r):
            r['findings'][0]['status'] = 'dropped'
            r['claims'] = [{'commentId': 900, 'author': 'bot[bot]', 'claim': 'a shadows a global', 'verdict': 'confirmed',
                            'severity': 'medium', 'defect': 0}]
        return claimed

    def test_a_thread_claim_of_the_group_states_a_muted_finding_whose_lead_text_is_gone(self):
        self.assertEqual(self.outcome(self.group(self.bot_claim())), ([], [('pr7-f2', 'grouped')], True))

    def test_a_claim_led_group_holds_every_muted_finding_grouped_while_its_comment_is_listed(self):
        claimed = self.bot_claim()

        def led_by_claim(r):
            claimed(r)
            r['findings'][0].update(status='open', muted=True, commentId=None)
        self.assertEqual(self.outcome(self.group(led_by_claim)), ([], [('pr7-f1', 'grouped'), ('pr7-f2', 'grouped')], True))
        self.gh.inline = [c for c in self.gh.inline if c['id'] != 900]
        self.gh.threads = [t for t in self.gh.threads if t['id'] != 'T900']
        self.assertEqual(self.outcome(self.group(led_by_claim)), ([], [('pr7-f1', 'unmapped'), ('pr7-f2', 'unmapped')], False))

    def test_a_claim_on_a_resolved_thread_still_states_its_group(self):
        self.assertEqual(self.outcome(self.group(self.bot_claim(resolved=True))), ([], [('pr7-f2', 'grouped')], True))

    def test_a_claim_whose_comment_is_gone_from_the_pr_no_longer_states_its_group(self):
        claimed = self.bot_claim()
        self.gh.inline = [c for c in self.gh.inline if c['id'] != 900]
        self.gh.threads = [t for t in self.gh.threads if t['id'] != 'T900']
        self.assertEqual(self.outcome(self.group(claimed)), ([], [('pr7-f2', 'unmapped')], False))

    def test_a_carried_finding_the_latest_review_no_longer_mutes_is_unmapped(self):
        lead = {'id': 'pr7-f1', 'file': 'src/core/a.c', 'line': 21, 'why': 'b is never initialised', 'severity': 'high',
                'dimension': 'correctness', 'status': 'open', 'defect': 0, 'muted': False, 'lead': True}
        mate = {'file': 'src/core/c.c', 'line': 1, 'why': 'b is never initialised, seen from c', 'severity': 'high',
                'dimension': 'concurrency', 'status': 'open', 'defect': 0, 'muted': True, 'lead': False}
        self.assertEqual(self.outcome(self.carried([lead, mate])), (['pr7-f1'], [('pr7-f3', 'grouped')], True))
        self.assertEqual(self.outcome(self.carried([lead, {**mate, 'id': 'pr7-f3', 'defect': None, 'muted': False}], 'd')),
                         (['pr7-f1'], [('pr7-f3', 'unmapped')], False), 'the saved record keeps no stale muted')

    def test_a_carried_finding_the_human_edited_before_submitting_offers_the_published_text(self):
        # The state post.submitted leaves when the human edited the pending comment before submitting it.
        edited = 'b is initialised only on the error path'
        next(c for c in self.gh.inline if c['id'] == self.root)['body'] = edited
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['findings'][0]['published'] = edited
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.commit('src/core/c.c', 'int c;\n', 'c')
        head = self.push_pr()
        p = self.prepare()
        carried = [{'id': 'pr7-f1', 'file': 'src/core/a.c', 'line': 21, 'why': 'b is never initialised', 'severity': 'high',
                    'dimension': 'correctness', 'status': 'open'}]
        self.save(self.result_for(p, findings=carried, draft={'event': 'REQUEST_CHANGES', 'body': 'Still open.', 'comments': [], 'replies': []},
                                  verdict={'event': 'REQUEST_CHANGES', 'reasons': ['r']}))
        self.head = head
        self.assertEqual(self.post('--auto')['status'], 'posted')
        got = self.fixable(head)
        row = next(f for f in got['fix'] if f['id'] == 'pr7-f1')
        self.assertEqual((got['held'], row['why'], row.get('published')), ([], 'b is never initialised', edited))

    def test_it_refuses_a_head_that_is_not_the_last_submitted_review(self):
        with self.assertRaisesRegex(facts.Unusable, 'not one submitted on'):
            self.fixable(self.base)
        with self.assertRaisesRegex(facts.Unusable, '--fixable needs --threads and --head'):
            self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--fixable'])


class Repair(PostCase):
    """post.py --fixed: once an auto-fix repair is pushed, a fix note and a resolve on each finding it fixed."""

    def setUp(self):
        super().setUp()
        two = [{'file': 'src/core/a.c', 'line': 21, 'why': 'b is never initialised', 'severity': 'high', 'dimension': 'correctness', 'status': 'open'},
               {'file': 'src/core/a.c', 'line': 1, 'why': 'a shadows a global', 'severity': 'medium', 'dimension': 'correctness', 'status': 'open'}]
        draft = {'event': 'COMMENT', 'body': 'Summary.', 'replies': [],
                 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': 'b is never initialised', 'finding': 0},
                              {'path': 'src/core/a.c', 'line': 1, 'body': 'a shadows a global', 'finding': 1}]}
        self.save(self.result_for(self.p, findings=two, draft=draft))
        self.assertEqual(self.post('--auto')['status'], 'posted')
        self.root = self.review()['findings'][0]['commentId']
        self.reviewed = self.head
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b = 0;\n', 'fix')
        self.fixed_head = self.push_pr()
        self.evidence = self.tmp / 'fix-check.json'
        self.evidence.write_text('{"verdict": "verified"}')

    def row(self, fid='pr7-f1', **over):
        f = next(f for f in self.review()['findings'] if f['id'] == fid)
        return {'id': fid, 'claimDigest': ledger.digest(ledger.claim(f)), 'verdict': 'verified', 'checkedSha': self.fixed_head,
                'note': 'b is now initialised.', 'evidence': str(self.evidence), **over}

    def fixed(self, *rows, head=None):
        m = self.tmp / 'fixed.json'
        m.write_text(json.dumps({'reviewedHead': self.reviewed, 'findings': list(rows) or [self.row()]}))
        return self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', head or self.fixed_head, '--fixed', str(m)])

    def thread(self):
        return next(t for t in self.gh.threads if t['comments']['nodes'][0]['databaseId'] == self.root)

    def show(self, head=None):
        snap = self.tmp / 'threads.json'
        self.call(threads, ['--pr', str(PR), '--repo', REPO, '--out', str(snap)])
        return self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO, '--threads', str(snap), *(['--head', head] if head else [])])

    def reply(self, author='contrib'):
        self.gh.inline.append({'id': 950, 'in_reply_to_id': self.root, 'body': 'not fixed for me', 'created_at': self.gh.tick(),
                               'user': {'login': author}})
        self.thread()['comments']['nodes'].append({'databaseId': 950})

    def test_next_walks_an_auto_fix_from_the_submitted_review_through_its_fix_notes_to_the_recheck(self):
        facts_file = Path(ledger.facts_path(REPO, PR, self.reviewed))
        pins = json.loads(facts_file.read_text())
        self.assertIsNone(pins['repair'], 'a prepare without --auto-fix pins no repair')
        out = self.tmp / 'out.json'
        nxt = lambda *extra: self.call(ledger, ['next', '--pr', str(PR), '--repo', REPO, '--head', self.reviewed,  # noqa: E731
                                                '--review-output', str(out), *extra])
        self.assertEqual(self.review()['output'], out.resolve().as_posix(), 'a saved review names the launch it came from')
        self.assertEqual(self.review()['outputDigest'], hashlib.sha256(out.read_bytes()).hexdigest(), 'and its content')
        self.assertEqual(nxt('--publish', 'auto-post')['step'], 'report')
        self.assertEqual(nxt('--publish', 'auto-fix')['step'], 'blocked', 'auto-fix words on a prepare without --auto-fix')
        facts_file.write_text(json.dumps({**pins, 'repair': {'state': 'available', 'why': 'push access'}}))
        manifest, reading = self.tmp / 'fixed.json', self.tmp / 'reading.json'
        manifest.write_text(json.dumps({'reviewedHead': self.reviewed, 'findings': [self.row()]}))
        reading.write_text('progress\n' + json.dumps({'result': {'pass': True}, 'receipts': {'adoption': {'publication': 'pushed'}},
                                                       'checkout': {'head': self.fixed_head}, 'stateRef': {'digest': 'L1'}}) + '\n')
        got = nxt('--publish', 'auto-fix', '--manifest', str(manifest), '--babysit-reading', str(reading), '--token', 'ab12')
        self.assertEqual((got['step'], got['argv'][2:]), ('fixed', ['--expected-head', self.fixed_head, '--fixed', str(manifest),
                                                                    '--launch', 'L1', '--pr', str(PR), '--repo', REPO]))
        self.assertEqual(Path(got['argv'][1]).name, 'post.py')
        self.assertEqual(self.call(post, got['argv'][2:])['status'], 'repaired')
        self.assertEqual(self.review()['fixedLaunches'], ['L1'])
        got = nxt('--publish', 'auto-fix', '--manifest', str(manifest), '--babysit-reading', str(reading), '--token', 'ab12')
        self.assertEqual((got['step'], Path(got['argv'][1]).name, got['argv'][2:]),
                         ('recheck', 'prepare.py', ['--recheck-from', self.reviewed, '--token', 'ab12', '--pr', str(PR), '--repo', REPO]))

    def test_next_finds_the_saved_launch_by_a_copy_of_its_output_once_the_file_is_gone(self):
        """#622: the harness's /tmp task files do not outlive a session."""
        out, kept = self.tmp / 'out.json', self.tmp / 'retained.json'
        kept.write_bytes(out.read_bytes())
        out.unlink()
        nxt = lambda: self.call(ledger, ['next', '--pr', str(PR), '--repo', REPO, '--head', self.reviewed,  # noqa: E731
                                         '--review-output', str(kept), '--publish', 'auto-post'])
        self.assertEqual((nxt()['step'], nxt()['why']), ('report', 'post: posted'))
        kept.write_text(json.dumps(json.loads(kept.read_text()), indent=1))
        self.assertEqual((nxt()['step'], nxt()['argv']), ('review', None), 'other bytes are another launch, to save only with --reason')

    def test_next_refuses_a_file_it_reads_that_holds_no_object(self):
        nxt = lambda *extra: self.call(ledger, ['next', '--pr', str(PR), '--repo', REPO, '--head', self.reviewed,  # noqa: E731
                                                '--publish', 'auto-post', *extra])
        listed = self.tmp / 'listed.json'
        listed.write_text('progress\n[1]\n')
        for flag in ('--manifest', '--babysit-reading'):
            with self.assertRaisesRegex(facts.Unusable, f'{flag} {re.escape(str(listed))} is not an object'):
                nxt(flag, str(listed))
        Path(ledger.facts_path(REPO, PR, self.reviewed)).write_text('"pins"')
        with self.assertRaisesRegex(facts.Unusable, 'prepare facts .* is not an object'):
            nxt()


    def test_a_long_note_is_posted_whole(self):
        note = ' '.join(['word'] * 70)
        self.assertEqual(self.fixed(self.row(note=note))['status'], 'repaired')
        self.assertEqual(self.gh.notes, [(self.root, f'Fixed in {self.fixed_head[:12]}: {note}')])

    def test_an_indented_note_is_judged_and_posted_stripped(self):
        self.assertEqual(self.fixed(self.row(note='    b is now initialised.'))['status'], 'repaired')
        self.assertEqual(self.gh.notes, [(self.root, f'Fixed in {self.fixed_head[:12]}: b is now initialised.')])

    def test_a_note_citing_a_json_escape_is_read_back_and_found_again_as_gh_reads_it(self):
        """#461 for --fixed notes: the read-back, a lost answer's recovery and the edit check all take gh's rewrite."""
        self.gh.note_fails = 'lost'
        out = self.fixed(self.row(note='`\\u001b` is escaped now.'))
        self.assertEqual((out['status'], out['repairs'][0]['state'], out['repairs'][0]['resolve']), ('repaired', 'published', 'resolved'))
        self.assertEqual(len(self.gh.notes), 1)
        self.thread()['isResolved'] = False
        self.assertNotIn('our repair note was edited', json.dumps(self.show()), 'the note still reads as sent')

    def test_a_verified_repair_gets_one_note_and_its_resolve_and_no_review(self):
        posts, submits = len(self.gh.posts), len(self.gh.submits)
        out = self.fixed()
        self.assertEqual(out['status'], 'repaired')
        self.assertEqual(self.gh.notes, [(self.root, f'Fixed in {self.fixed_head[:12]}: b is now initialised.')])
        self.assertTrue(self.thread()['isResolved'])
        self.assertEqual((len(self.gh.posts), len(self.gh.submits)), (posts, submits), 'no review is created or submitted')
        x = self.review()['repairs'][0]
        self.assertEqual((x['state'], x['resolve'], x['head'], x['evidence']), ('published', 'resolved', self.fixed_head, str(self.evidence)))
        mutations = len(self.gh.mutations)
        self.assertEqual(self.fixed()['status'], 'repaired', 'a rerun returns the receipt')
        self.assertEqual((len(self.gh.notes), len(self.gh.mutations)), (1, mutations), 'and sends nothing')
        row = next(o for o in self.show()['open'] if o['id'] == 'pr7-f1')
        self.assertEqual(row['repair'], {'head': self.fixed_head, 'state': 'published', 'resolved': True},
                         'the recheck sees the note, so it drafts none')

    def test_rows_no_fix_check_verified_on_this_head_refuse_before_anything_is_sent(self):
        for over, why in (({'verdict': 'refuted'}, "not 'verified'"), ({'checkedSha': self.reviewed}, 'not the expected head'),
                          ({'claimDigest': ''}, 'no claimDigest'), ({'evidence': str(self.tmp / 'nope')}, 'is not a file'),
                          ({'note': 'two\nlines'}, 'not one nonempty line'), ({'note': '  '}, 'not one nonempty line'),
                          ({'note': 'https://claude.ai/code/session_01ABC'}, "its note carries 'https://claude.ai/code/session_01ABC'"),
                          ({'note': '    Generated by Codex'}, "its note carries 'Generated by Codex'")):
            with self.assertRaisesRegex(facts.Unusable, why):
                self.fixed(self.row(**over))
        with self.assertRaisesRegex(facts.Unusable, 'twice'):
            self.fixed(self.row(), self.row())
        nameless = self.row()
        del nameless['id']
        for bad in (nameless, {**self.row(), 'id': ''}, {**self.row(), 'id': ['pr7-f1']}, {**self.row(), 'id': 1}):
            with self.assertRaisesRegex(facts.Unusable, 'not an object with an id', msg=bad.get('id')):
                self.fixed(self.row('pr7-f2'), bad)
        out = self.fixed(self.row(checkedSha=self.reviewed), head=self.reviewed)
        self.assertEqual([(r['state'], r['error']) for r in out['repairs']],
                         [('skipped', f'the PR head moved to {self.fixed_head}; the repair was checked on {self.reviewed}')])
        self.assertEqual(self.gh.notes, [])

    def test_a_finding_in_the_body_with_a_changed_claim_or_pushback_is_skipped_and_the_rest_resolve(self):
        self.reply()
        out = self.fixed(self.row(), self.row('pr7-f2'))
        self.assertEqual(out['status'], 'partial')
        self.assertEqual([(r['findingId'], r['state'], r['error']) for r in out['repairs']],
                         [('pr7-f1', 'skipped', 'replied'), ('pr7-f2', 'skipped', 'no thread: it stands in the review body')])
        self.gh.inline = [c for c in self.gh.inline if c['id'] != 950]
        self.thread()['comments']['nodes'].pop()
        out = self.fixed(self.row(claimDigest='0' * 16))
        self.assertEqual(out['repairs'][0]['error'], 'the claim changed since its fix check')
        self.assertEqual(self.gh.notes, [])

    def test_a_reply_landing_before_the_resolve_defers_it_and_stays_pushback_to_judge(self):
        orig = self.gh.gh
        def gh(argv, stdin=None):
            got = orig(argv, stdin)
            if argv[0] == 'api' and '--method' in argv and argv[argv.index('--method') + 2].endswith('/replies'):
                self.reply()
            return got
        self.gh.gh = gh
        out = self.fixed()
        self.gh.gh = orig
        self.assertEqual((out['repairs'][0]['state'], out['repairs'][0]['resolve'], out['repairs'][0]['error']),
                         ('published', 'deferred', 'replied'))
        self.assertFalse(self.thread()['isResolved'])
        self.assertEqual(self.fixed()['repairs'][0]['resolve'], 'deferred', 'never resolved past that reply')
        self.assertEqual(len(self.gh.notes), 1)
        self.assertEqual([d['findingId'] for d in self.show(self.fixed_head)['disputes']], ['pr7-f1'],
                         'our note does not count as an answer to the reply it was not sent against')

    def test_a_note_whose_answer_was_lost_is_found_again_and_one_never_seen_is_never_sent_twice(self):
        self.gh.note_fails = 'lost'
        self.assertEqual(self.fixed()['status'], 'repaired')
        self.assertEqual(len(self.gh.notes), 1)
        self.setUp_second_finding_thread()
        self.gh.note_fails = True
        out = self.fixed(self.row('pr7-f3'))
        self.assertEqual((out['repairs'][0]['state'], out['status']), ('uncertain', 'partial'))
        self.gh.note_fails = None
        self.assertEqual(self.fixed(self.row('pr7-f3'))['repairs'][0]['state'], 'uncertain')
        self.assertEqual(len(self.gh.notes), 2, 'an unconfirmed note is reconciled by hand, never sent again')

    def setUp_second_finding_thread(self):
        """A third finding with its own thread, added to the posted review as if it had been posted with it."""
        led = json.loads(Path(self.p['ledger']).read_text())
        rev = led['reviews'][-1]
        rev['findings'].append({**rev['findings'][0], 'id': 'pr7-f3', 'commentId': 777, 'why': 'c leaks'})
        rev['receipts']['review']['commentIds'].append(777)
        rev['draft']['comments'].append({'path': 'src/core/a.c', 'line': 21, 'body': 'c leaks', 'findingId': 'pr7-f3'})
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.gh.inline.append({'id': 777, 'body': 'c leaks', 'path': 'src/core/a.c', 'line': 21, 'user': {'login': ME},
                               'created_at': self.gh.tick(), 'pull_request_review_id': rev['receipts']['review']['reviewId']})
        self.gh.threads.append({'id': 'T777', 'isResolved': False, 'isOutdated': False, 'comments': {'nodes': [{'databaseId': 777}]}})

    def test_a_reopened_or_unconfirmed_resolve_is_held_never_resolved_again(self):
        self.fixed()
        self.thread()['isResolved'] = False
        out = self.fixed()
        self.assertEqual((out['repairs'][0]['state'], out['repairs'][0]['error']), ('held', 'reopened after it was resolved'))
        self.assertFalse(self.thread()['isResolved'])
        self.assertEqual(self.show()['heldThreads'], [{'findingId': 'pr7-f1', 'commentId': self.root, 'why': 'reopened after it was resolved'}])
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['repairs'][0]['resolve'] = 'sent'
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.assertEqual(self.fixed()['repairs'][0]['error'], 'resolve unconfirmed')

    def after_note(self, act):
        """Run act right after the fake GitHub takes a note."""
        orig = self.gh.gh
        def gh(argv, stdin=None):
            got = orig(argv, stdin)
            if argv[0] == 'api' and '--method' in argv and argv[argv.index('--method') + 2].endswith('/replies'):
                act()
            return got
        self.gh.gh = gh

    def test_a_push_after_one_note_stops_the_next_before_it_is_sent(self):
        self.setUp_second_finding_thread()
        self.after_note(lambda: setattr(self.gh, 'head', 'f' * 40))
        out = self.fixed(self.row(), self.row('pr7-f3'))
        self.assertEqual([(r['findingId'], r['resolve'], r['error']) for r in out['repairs']],
                         [('pr7-f1', 'deferred', f"the PR head moved to {'f' * 40} since the repair"),
                          ('pr7-f3', None, f"the PR head moved to {'f' * 40} since the repair")])
        self.assertEqual(len(self.gh.notes), 1, 'the second note is never sent on a moved head')

    def test_a_closed_or_merged_pr_takes_no_note_and_no_resolve(self):
        for state in ('CLOSED', 'MERGED'):
            self.gh.state = state
            out = self.fixed()
            self.assertEqual((out['status'], out['repairs'][0]['state'], out['repairs'][0]['error']),
                             ('partial', 'skipped', f'the PR is {state.lower()}'))
        self.assertEqual(self.gh.notes, [])
        self.gh.state = 'OPEN'
        self.setUp_second_finding_thread()
        self.after_note(lambda: setattr(self.gh, 'state', 'MERGED'))
        out = self.fixed(self.row(), self.row('pr7-f3'))
        self.assertEqual([(r['findingId'], r['resolve'], r['error']) for r in out['repairs']],
                         [('pr7-f1', 'deferred', 'the PR is merged'), ('pr7-f3', None, 'the PR is merged')])
        self.assertEqual(len(self.gh.notes), 1, 'no note is sent once the PR is merged')
        self.assertFalse(self.thread()['isResolved'])

    def test_a_rerun_on_a_closed_pr_reads_back_a_note_left_sent_and_sends_and_resolves_nothing(self):
        with mock.patch.object(post, 'settle_note', side_effect=RuntimeError('crash after the POST')):
            with self.assertRaises(RuntimeError):
                self.fixed()
        self.assertEqual(self.review()['repairs'][0]['state'], 'sent')
        self.gh.state = 'CLOSED'
        mutations = len(self.gh.mutations)
        out = self.fixed()
        self.assertEqual([(r['state'], r['resolve'], r['error']) for r in out['repairs']], [('published', 'deferred', 'the PR is closed')])
        self.assertEqual((len(self.gh.notes), len(self.gh.mutations)), (1, mutations), 'nothing sent, nothing resolved')
        self.assertFalse(self.thread()['isResolved'])

    def test_an_edited_repair_note_holds_its_thread_from_a_later_review_despite_an_older_answer(self):
        self.reply(author=ME)  # an older verified answer of ours on the thread
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['receipts']['staged'] = [{'kind': 'answer', 'findingId': 'pr7-f1', 'commentId': self.root, 'replyId': 950,
                                                     'state': 'published', 'resolve': False}]
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.after_note(lambda: setattr(self.gh, 'head', 'f' * 40))
        self.fixed()
        del self.gh.gh
        self.gh.head = self.fixed_head
        self.gh.inline[-1]['body'] = 'Correction: not actually fixed'
        out = self.fixed()
        self.assertEqual((out['repairs'][0]['resolve'], out['repairs'][0]['error']), ('deferred', 'our repair note was edited'))
        sh(self.clone, 'git', 'fetch', '--quiet', 'origin', f'refs/pull/{PR}/head')
        resolves = [{'findingId': 'pr7-f1', 'commentId': self.root}]
        for reason in ('recheck', 'another full review'):
            draft = {'event': 'COMMENT', 'body': reason, 'comments': [], 'replies': [], 'resolves': resolves}
            self.save(self.result_for(self.p, head=self.fixed_head, findings=[{'id': 'pr7-f1', 'status': 'fixed'}], draft=draft), reason=reason)
            self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', self.fixed_head, '--auto'])
            self.assertEqual([(m['state'], m['error']) for m in self.review()['receipts']['resolved']], [('held', 'our repair note was edited')])
        self.assertEqual(self.show()['heldThreads'], [{'findingId': 'pr7-f1', 'commentId': self.root, 'why': 'our repair note was edited'}])
        self.assertFalse(self.thread()['isResolved'])

    def test_a_note_deferred_on_one_head_resolves_on_another_only_for_the_same_claim(self):
        self.after_note(lambda: setattr(self.gh, 'head', 'f' * 40))
        self.assertEqual(self.fixed()['repairs'][0]['resolve'], 'deferred')
        del self.gh.gh  # the head stays moved; a fix check on it comes next
        out = self.fixed(self.row(checkedSha='f' * 40, claimDigest='0' * 16), head='f' * 40)
        self.assertEqual((out['repairs'][0]['resolve'], out['repairs'][0]['error']), ('deferred', 'the claim changed since its fix check'))
        self.assertFalse(self.thread()['isResolved'])
        out = self.fixed(self.row(checkedSha='f' * 40), head='f' * 40)
        self.assertEqual(out['status'], 'repaired')
        self.assertEqual(self.review()['repairs'][0]['resolveCheck'], {'head': 'f' * 40, 'evidence': str(self.evidence)})

    def test_a_root_edited_after_the_note_is_never_resolved(self):
        self.after_note(lambda: next(c for c in self.gh.inline if c['id'] == self.root).update(body='b may be uninitialised'))
        out = self.fixed()
        self.assertEqual((out['status'], out['repairs'][0]['resolve'], out['repairs'][0]['error']), ('partial', 'deferred', 'edited'))
        self.assertFalse(self.thread()['isResolved'])

    def test_an_unconfirmed_note_is_shown_to_the_recheck_and_held(self):
        self.gh.note_fails = True
        self.fixed()
        row = next(o for o in self.show()['open'] if o['id'] == 'pr7-f1')
        self.assertEqual(row['repair'], {'head': self.fixed_head, 'state': 'uncertain', 'resolved': False})
        self.assertEqual(self.show()['heldThreads'], [{'findingId': 'pr7-f1', 'commentId': self.root, 'why': 'repair note unconfirmed'}])

    def test_a_finding_raised_again_after_its_repair_takes_its_new_comment_as_root_once_published(self):
        self.fixed()
        sh(self.clone, 'git', 'fetch', '--quiet', 'origin', f'refs/pull/{PR}/head')
        draft = {'event': 'COMMENT', 'body': 'Again.', 'replies': [],
                 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': '**high**: b is never initialised\n- The repair did not fix this.', 'finding': 0}]}
        self.save(self.result_for(self.p, head=self.fixed_head, findings=[{'id': 'pr7-f1', 'status': 'open'}], draft=draft), reason='recheck')
        self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', self.fixed_head, '--auto'])
        f = self.review()['findings'][0]
        self.assertNotEqual(f['commentId'], self.root, 'the new comment is its root')
        row = next(o for o in self.show()['open'] if o['id'] == 'pr7-f1')
        self.assertEqual((row['repair'], row['resolveDue']), (None, None), 'the old repair stays on the old root')
        self.assertEqual(json.loads(Path(self.p['ledger']).read_text())['reviews'][-2]['repairs'][0]['commentId'], self.root)

    def recheck(self, comments, replies=()):
        """A recheck review of the repaired head, saved and submitted with its event."""
        sh(self.clone, 'git', 'fetch', '--quiet', 'origin', f'refs/pull/{PR}/head')
        draft = {'event': 'COMMENT', 'body': 'Again.', 'replies': list(replies), 'comments': comments}
        self.save(self.result_for(self.p, head=self.fixed_head, findings=[{'id': 'pr7-f1', 'status': 'open'}], draft=draft), reason='recheck')
        return self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', self.fixed_head, '--auto'])

    def test_a_recheck_draft_saved_before_the_repair_note_never_repeats_it(self):
        sh(self.clone, 'git', 'fetch', '--quiet', 'origin', f'refs/pull/{PR}/head')
        draft = {'event': 'COMMENT', 'body': 'Fixed.', 'comments': [], 'replies': [{'commentId': self.root, 'body': 'Fixed in abc.', 'findingId': 'pr7-f1'}]}
        self.save(self.result_for(self.p, head=self.fixed_head, findings=[{'id': 'pr7-f1', 'status': 'fixed'}], draft=draft), reason='recheck')
        self.fixed()
        self.assertEqual(self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', self.fixed_head, '--auto'])['status'], 'posted')
        self.assertEqual((len(self.gh.notes), self.adds()), (1, []), 'only the repair note reaches the thread')

    def upheld_raised_again(self, *flags):
        """An auto-post whose recheck upholds the pushback on a repaired finding and raises it again on a new comment."""
        self.fixed()
        self.reply()
        d = self.show(self.fixed_head)['disputes'][0]
        self.assertEqual(d['rootCommentId'], self.root)
        rec = {'key': d['key'], 'replies': d['replies'], 'judgedHead': self.fixed_head, 'threadsFile': str(self.tmp / 'threads.json'),
               'state': 'upheld', 'reason': 'r', 'rootCommentId': d['rootCommentId'],
               'answer': {'body': 'Still stands: b is read before it is set.', 'resolve': False}}
        sh(self.clone, 'git', 'fetch', '--quiet', 'origin', f'refs/pull/{PR}/head')
        draft = {'event': 'COMMENT', 'body': 'Again.', 'replies': [],
                 'comments': [{'path': 'src/core/a.c', 'line': 21, 'body': '**high**: b is never initialised\n- The repair did not fix this.', 'finding': 0}]}
        self.save(self.result_for(self.p, head=self.fixed_head, findings=[{'id': 'pr7-f1', 'status': 'upheld', 'disputes': [rec]}], draft=draft),
                  reason='recheck')
        out = self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', self.fixed_head, '--auto', *flags])
        self.assertNotEqual(self.review()['findings'][0]['commentId'], self.root, 'the raised-again comment is its root now')
        return out

    def test_an_upheld_finding_raised_again_answers_its_pushback_on_the_thread_judged(self):
        out = self.upheld_raised_again()
        self.assertEqual([(e['commentId'], e['state']) for e in out['answers']['staged']], [(self.root, 'staged')],
                         'the answer goes on the thread whose pushback it answers')

    def test_a_deferred_answer_on_a_finding_raised_again_lists_the_thread_judged(self):
        next(c for c in self.gh.inline if c['id'] == self.root)['html_url'] = 'https://x/root'
        self.assertEqual(self.upheld_raised_again('--defer-answers')['answers'], {'status': 'deferred'})
        shown = self.call(ledger, ['show', '--pr', str(PR), '--repo', REPO])['answers']
        self.assertEqual([(a['findingId'], a['commentId'], a['url']) for a in shown], [('pr7-f1', self.root, 'https://x/root')],
                         'the answer awaiting the human names the thread post.py stages it on')

    def test_a_raised_again_comment_keeps_the_claim_the_human_edited_and_reads_unedited(self):
        next(c for c in self.gh.inline if c['id'] == self.root)['body'] = 'b may be uninitialised'
        self.call(post, ['--pr', str(PR), '--repo', REPO, '--sync'])
        led = json.loads(Path(self.p['ledger']).read_text())
        led['reviews'][-1]['findings'][0]['published'] = 'b may be uninitialised'
        Path(self.p['ledger']).write_text(json.dumps(led))
        self.fixed(self.row())
        body = 'b may be uninitialised\n- The repair did not fix this.'
        self.recheck([{'path': 'src/core/a.c', 'line': 21, 'body': body, 'finding': 0}])
        f = self.review()['findings'][0]
        self.assertEqual(f['published'], body)
        snap, _ = Fixable.snap(self)
        self.assertIsNone(ledger.holder(json.loads(Path(self.p['ledger']).read_text()), json.loads(snap.read_text()))(f),
                          'its new root reads as published')

    def test_a_finding_raised_again_in_the_body_has_no_thread_and_keeps_its_old_repair(self):
        self.fixed()
        self.recheck([{'path': 'src/core/a.c', 'line': 1, 'body': '**high**: b is never initialised\n- The repair did not fix this.', 'finding': 0}])
        self.assertIsNone(self.review()['findings'][0]['commentId'])
        row = next(o for o in self.show()['open'] if o['id'] == 'pr7-f1')
        self.assertEqual((row['commentId'], row['repair']), (None, None))
        self.reviewed = self.fixed_head  # the recheck is now the review a repair answers
        self.assertEqual(self.fixed()['repairs'][0]['error'], 'no thread: it stands in the review body')

    def test_a_finding_raised_again_off_the_diff_holds_auto_post_for_its_dropped_lines(self):
        self.fixed()
        body = '**high**: b is uninitialised.\n- Only when mode is enabled.\n- The repair in cccccccccccc did not fix this; its earlier thread was resolved.'
        submits = list(self.gh.submits)
        out = self.recheck([{'path': 'src/core/a.c', 'line': 1, 'body': body, 'finding': 0, 'firstLineUnchecked': True}])
        self.assertRegex(out['handedOver'], r'first line no check verified \(src/core/a\.c:1\)')
        self.assertEqual((self.review()['status'], self.gh.submits), ('drafted', submits), 'pending for the human, never submitted')

    def test_a_saved_draft_never_resolves_a_repaired_thread_reopened_since(self):
        self.fixed()
        sh(self.clone, 'git', 'fetch', '--quiet', 'origin', f'refs/pull/{PR}/head')
        draft = {'event': 'COMMENT', 'body': 'Fixed.', 'comments': [], 'replies': [], 'resolves': [{'findingId': 'pr7-f1', 'commentId': self.root}]}
        self.save(self.result_for(self.p, head=self.fixed_head, findings=[{'id': 'pr7-f1', 'status': 'fixed'}], draft=draft), reason='recheck')
        self.thread()['isResolved'] = False
        resolves = len([m for m in self.gh.mutations if 'resolveReviewThread' in m['query']])
        self.assertEqual(self.call(post, ['--pr', str(PR), '--repo', REPO, '--expected-head', self.fixed_head, '--auto'])['status'], 'posted')
        self.assertEqual(len([m for m in self.gh.mutations if 'resolveReviewThread' in m['query']]), resolves)
        self.assertEqual([(m['state'], m['error']) for m in self.review()['receipts']['resolved']], [('held', 'reopened after it was resolved')])
        self.assertFalse(self.thread()['isResolved'])
        self.assertEqual(self.show()['heldThreads'], [{'findingId': 'pr7-f1', 'commentId': self.root, 'why': 'reopened after it was resolved'}])

    def test_a_pending_review_of_ours_blocks_a_new_note_only(self):
        self.gh.reviews[1] = {'id': 1, 'body': 'by hand', 'state': 'PENDING', 'user': {'login': ME}}
        self.assertEqual(self.fixed()['repairs'][0]['error'], 'a pending review of ours is open on the PR')
        self.assertEqual(self.gh.notes, [])

    def test_a_repaired_note_counts_as_replied_once_a_later_review_finds_it_fixed(self):
        orig = self.gh.gh
        def gh(argv, stdin=None):
            got = orig(argv, stdin)
            if argv[0] == 'api' and '--method' in argv and argv[argv.index('--method') + 2].endswith('/replies'):
                self.reply(author='bot[bot]')
                self.gh.inline[-1]['user']['type'] = 'Bot'
            return got
        self.gh.gh = gh
        self.assertEqual(self.fixed()['status'], 'repaired', 'a bot reply is no pushback')
        self.gh.gh = orig
        self.assertEqual(self.review()['repairs'][0]['replyId'] in ledger.answered_ids(json.loads(Path(self.p['ledger']).read_text())), True)


R, N, X = '1' * 40, '2' * 40, '3' * 40  # the reviewed head, the head a repair left, any other head
AVAILABLE, UNAVAILABLE = {'state': 'available', 'why': 'push access'}, {'state': 'unavailable', 'why': 'no push access'}
DISPUTE = {'key': 'k1', 'judgedHead': R}


def outcome(head=R, status='reviewed', mode='full', recheck_from=None, path='out.json', answer='conceded', digest=None):
    """A launch's output file, each path's its own content unless `digest` names it; a discussion judges one reply on
    pr7-f1, answering it unless answer is None."""
    findings = ([{'id': 'pr7-f1', 'status': 'open', 'disputes': [{**DISPUTE, 'judgedHead': head,
                                                                  **({'answer': {'body': answer}} if answer else {})}]}]
                if mode == 'discussion' else [])
    return {'output': path, 'outputDigest': digest or f'of {path}', 'result': {'status': status, 'reason': 'why', 'pr': PR, 'head': head, 'mode': mode,
                                     'recheckFrom': recheck_from, 'findings': findings}}


def launch(review):
    """What a save records of the launch it saved."""
    return {k: review[k] for k in ('output', 'outputDigest')}


def pub(head=R, status='posted', review=None, sent=None, bundle=None, launches=(), answers_of=None, legacy=False):
    """A review of ours on `head`, saved from launch `review` (legacy: before saves recorded it); bundle, the status of
    the answers an auto-fix deferred on it; answers_of, the discussion merged into it and its answer publication."""
    got = sent or ({'submitted': True} if status == 'posted' else {})
    r = {'head': head, 'status': status, 'receipts': {'review': got} if got else {}, 'findings': [], 'draft': {'digest': 'd'}}
    if review and not legacy:
        r.update(launch(review))
    if bundle:
        r['answerPublications'] = [{'head': head, 'answers': [['pr7-f1', 'a']], 'status': bundle, 'auto': True,
                                    'receipts': {'review': {'verified': True}} if bundle != 'pending' else {}, 'draft': {'digest': 'b'}}]
    if answers_of:
        d = answers_of['result']['findings'][0]['disputes'][0]
        r['findings'] = [{'id': 'pr7-f1', 'status': 'open', 'disputes': [d]}]
        r['discussions'] = [launch(answers_of)]
        if d.get('answer'):
            r['answerPublications'] = [{'head': head, 'answers': [['pr7-f1', ledger.digest(d['answer']['body'])]], 'status': 'pending',
                                        'receipts': {}, 'draft': {'digest': 'c'}, **launch(answers_of)}]
    if launches:
        r['fixedLaunches'] = list(launches)
    return r


def undigested(r):
    """Review `r` as saved while saves recorded only the launch's path."""
    got = {k: v for k, v in r.items() if k != 'outputDigest'}
    if 'discussions' in r:
        got['discussions'] = [d['output'] for d in r['discussions']]
    return got


def posted_answers(r):
    """Review `r` with its answer publication on the PR."""
    return {**r, 'answerPublications': [{**a, 'status': 'posted', 'receipts': {'review': {'verified': True}}} for a in r['answerPublications']]}


MANIFEST = {'path': 'fixed.json', 'reviewedHead': R, 'findings': [{'id': 'pr7-f1'}]}


def reading(left=N, passed=True, adoption=None, reason=None, launch='L1'):
    return {'result': {'pass': passed, 'reason': reason}, 'receipts': {'adoption': adoption and {'publication': adoption}},
            'checkout': {'head': left} if left else None, 'stateRef': {'outputFile': 'b.json', 'digest': launch}}


FULL, SAME, SAME_NONE = outcome(), outcome(mode='discussion'), outcome(mode='discussion', answer=None)
OLD, OLD_SAME = outcome(path='old.json'), outcome(mode='discussion', path='old.json')
# The bytes of FULL and SAME, retained elsewhere once /tmp was cleared.
COPY, COPY_SAME = outcome(path='copy.json', digest='of out.json'), outcome(mode='discussion', path='copy.json', digest='of out.json')
RECHECK, RECHECK_SAME = outcome(N, recheck_from=R), outcome(R, mode='discussion', recheck_from=R)
POST = ['post.py', '--expected-head']
FIX = {'publish': 'auto-fix', 'repair': AVAILABLE, 'review': FULL}
# A post that died after its review read back, before its resolves.
STOPPED = {**pub(status='drafted', review=FULL, sent={'verified': True}), 'draft': {'digest': 'd', 'resolves': [{'findingId': 'pr7-f1', 'commentId': 9}]}}
# (name, next_step's inputs, (step, postMode, argv)): one row per branch of the recipe's steps 3 to 6.4.
TRANSITIONS = [
    ('no prepare facts for the head', {'facts': None}, ('blocked', None, None)),
    ('a closed PR', {'state': 'CLOSED'}, ('report', None, None)),
    ('auto-fix words on a prepare without --auto-fix', {'publish': 'auto-fix'}, ('blocked', None, None)),
    ('pending words on a prepare with --auto-fix', {'repair': AVAILABLE}, ('blocked', None, None)),
    ('nothing launched yet', {}, ('review', 'pending', None)),
    ('the head moved before the review', {'live': X, 'publish': 'auto-post'}, ('report', None, None)),
    ('a launch that did not review', {'review': outcome(status='blocked')}, ('report', None, None)),
    ('an empty launch output', {'review': {'output': 'out.json', 'result': None}}, ('report', None, None)),
    ('an earlier phase\'s output is not this one\'s', {'review': outcome(X)}, ('review', 'pending', None)),
    ('a reviewed launch not saved yet', {'review': FULL}, ('review', 'pending', ['ledger.py', 'save', '--output', 'out.json'])),
    ('a second review of a posted head needs the request\'s words', {'review': FULL, 'reviews': [pub(review=OLD)]},
     ('review', 'pending', None)),
    ('the same result from another launch is still this launch\'s to save', {'publish': 'auto-post', 'review': FULL,
                                                                            'reviews': [pub(review=OLD)]},
     ('review', 'auto', None)),
    ('a draft saved before saves recorded their launch: prepare left none, so it is this run\'s',
     {'review': FULL, 'reviews': [pub(status='pending', review=FULL, legacy=True)]}, ('post', 'pending', POST + [R])),
    ('a posted review saved before saves recorded their launch', {'review': FULL, 'reviews': [pub(review=FULL, legacy=True)]},
     ('blocked', None, None)),
    ('a posted review by a copy of its output', {'review': COPY, 'reviews': [pub(review=FULL)]}, ('report', None, None)),
    ('a draft by a copy of its output', {'review': COPY, 'reviews': [pub(status='pending', review=FULL)]}, ('post', 'pending', POST + [R])),
    ('auto-fix goes on from a copy of its review\'s output', {**FIX, 'review': COPY, 'reviews': [pub(review=FULL)]}, ('repair', None, None)),
    ('of two reviews of one head, a copy finds its own', {'review': COPY, 'reviews': [pub(review=OLD), pub(status='pending', review=FULL)]},
     ('post', 'pending', POST + [R])),
    ('and never the later one', {'review': COPY, 'reviews': [pub(review=FULL), pub(status='pending', review=OLD)]}, ('report', None, None)),
    ('an output edited since its save', {'review': outcome(digest='edited'), 'reviews': [pub(review=FULL)]}, ('blocked', None, None)),
    ('a draft saved from another launch', {'review': FULL, 'reviews': [pub(status='pending', review=OLD)]}, ('blocked', None, None)),
    ('a review saved before saves recorded the digest, by its path', {'review': FULL, 'reviews': [undigested(pub(review=FULL))]},
     ('report', None, None)),
    ('a review saved before saves recorded the digest, by another path', {'review': COPY, 'reviews': [undigested(pub(review=FULL))]},
     ('blocked', None, None)),
    ('a draft saved before saves recorded the digest, by another path',
     {'review': COPY, 'reviews': [undigested(pub(status='pending', review=FULL))]}, ('blocked', None, None)),
    ('a withdrawn one too', {'review': COPY, 'reviews': [undigested(pub(status='withdrawn', review=FULL))]}, ('blocked', None, None)),
    ('a discussion by a copy of its output', {'mode': 'same', 'review': COPY_SAME, 'reviews': [pub(answers_of=SAME)]},
     ('post', 'pending', POST + [R])),
    ('a discussion with no answer by a copy of its output', {'mode': 'same', 'review': {**COPY_SAME, 'result': SAME_NONE['result']},
                                                             'reviews': [pub(answers_of=SAME_NONE)]}, ('report', None, None)),
    ('a discussion\'s output edited since its save', {'mode': 'same', 'review': {**SAME_NONE, 'outputDigest': 'edited'},
                                                      'reviews': [pub(answers_of=SAME_NONE)]}, ('blocked', None, None)),
    ('another discussion of a head whose answers are posted',
     {'mode': 'same', 'review': SAME, 'reviews': [posted_answers(pub(answers_of=OLD_SAME))]},
     ('review', 'pending', ['ledger.py', 'save', '--output', 'out.json'])),
    ('a discussion saved before saves recorded the digest, by its path',
     {'mode': 'same', 'review': SAME_NONE, 'reviews': [undigested(pub(answers_of=SAME_NONE))]}, ('report', None, None)),
    ('a discussion saved before saves recorded the digest, by another path',
     {'mode': 'same', 'review': COPY_SAME, 'reviews': [undigested(pub(answers_of=SAME_NONE))]}, ('blocked', None, None)),
    ('pending: the saved draft', {'review': FULL, 'reviews': [pub(status='pending', review=FULL)]}, ('post', 'pending', POST + [R])),
    ('auto-post: the saved draft', {'publish': 'auto-post', 'review': FULL, 'reviews': [pub(status='pending', review=FULL)]},
     ('post', 'auto', POST + [R, '--auto'])),
    ('auto-fix: the saved draft', {**FIX, 'reviews': [pub(status='pending', review=FULL)]},
     ('post', 'auto-defer', POST + [R, '--auto', '--defer-answers'])),
    ('a discussion not saved yet', {'mode': 'same', 'review': SAME, 'reviews': [pub()]},
     ('review', 'pending', ['ledger.py', 'save', '--output', 'out.json'])),
    ('a discussion with no dispute record, a regrade, not saved yet',
     {'mode': 'same', 'review': {**SAME_NONE, 'result': {**SAME_NONE['result'], 'findings': [{'id': 'pr7-f1', 'severity': 'low'}]}},
      'reviews': [pub()]}, ('review', 'pending', ['ledger.py', 'save', '--output', 'out.json'])),
    ('the same answer from an earlier discussion is not this one\'s publication',
     {'mode': 'same', 'review': SAME, 'reviews': [{**pub(answers_of=SAME), 'discussions': [launch(OLD_SAME), launch(SAME)], 'answerPublications': [
         {**pub(answers_of=SAME)['answerPublications'][0], 'status': 'posted', **launch(OLD_SAME), 'receipts': {'review': {'verified': True}}},
         pub(answers_of=SAME)['answerPublications'][0]]}]},
     ('post', 'pending', POST + [R])),
    ('a discussion posted before saves recorded their launch may be this one',
     {'mode': 'same', 'review': SAME, 'reviews': [{**pub(answers_of=SAME), 'discussions': [], 'answerPublications': [
         {k: v for k, v in pub(answers_of=SAME)['answerPublications'][0].items() if not k.startswith('output')} | {
             'status': 'posted', 'receipts': {'review': {'verified': True}}}]}]},
     ('blocked', None, None)),
    ('a discussion always posts plain', {'publish': 'auto-post', 'mode': 'same', 'review': SAME, 'reviews': [pub(answers_of=SAME)]},
     ('post', 'pending', POST + [R])),
    ('a discussion with no answer', {'mode': 'same', 'review': SAME_NONE, 'reviews': [pub(answers_of=SAME_NONE)]}, ('report', None, None)),
    ('a post GitHub refused', {'review': FULL, 'reviews': [pub(status='pending', review=FULL, sent={'sent': False})]}, ('report', None, None)),
    ('auto-fix: a handed-over post ends it', {**FIX, 'reviews': [pub(status='drafted', review=FULL, sent={'handedOver': 'held text'})]},
     ('report', None, None)),
    ('a post that stopped before its resolves runs again', {'review': FULL, 'reviews': [STOPPED]}, ('post', 'pending', POST + [R])),
    ('auto-post: a handed-over post that stopped before its resolves runs again',
     {'publish': 'auto-post', 'review': FULL, 'reviews': [{**STOPPED, 'publish': 'draft', 'receipts': {'review': {'verified': True, 'handedOver': 'x'}}}]},
     ('post', 'auto', POST + [R, '--auto'])),
    ('auto-post: a stopped post the human then submitted is not posted again',
     {'publish': 'auto-post', 'review': FULL, 'reviews': [{**STOPPED, 'status': 'posted', 'publish': 'auto', 'receipts': {
         'review': {'verified': True, 'handedOver': 'x', 'submitted': True}}}]}, ('report', None, None)),
    ('auto-post: a stopped post the human then deleted is not posted again',
     {'publish': 'auto-post', 'review': FULL, 'reviews': [{**STOPPED, 'status': 'declined', 'publish': 'auto', 'receipts': {
         'review': {'verified': True, 'handedOver': 'x'}}}]}, ('report', None, None)),
    ('a post whose resolves are all marked is done', {'review': FULL, 'reviews': [
        {**STOPPED, 'receipts': {'review': {'verified': True}, 'resolved': [{'findingId': 'pr7-f1', 'commentId': 9, 'state': 'deferred'}]}}]},
     ('report', None, None)),
    ('a post that stopped before its resolves on a head since moved is left', {'review': FULL, 'live': X, 'reviews': [STOPPED]},
     ('report', None, None)),
    ('auto-fix: an uncertain post ends it', {**FIX, 'reviews': [pub(status='uncertain', review=FULL, sent={'sent': True})]},
     ('report', None, None)),
    ('auto-post: submitted', {'publish': 'auto-post', 'review': FULL, 'reviews': [pub(review=FULL)], 'token': 'ab'},
     ('report', None, ['prepare.py', '--release', '--token', 'ab'])),
    ('auto-fix blocked', {**FIX, 'repair': UNAVAILABLE, 'reviews': [pub(review=FULL)]}, ('report', None, None)),
    ('auto-fix blocked publishes its deferred answers', {**FIX, 'repair': UNAVAILABLE, 'reviews': [pub(review=FULL, bundle='pending')]},
     ('publish-answers', 'pending', POST + [R])),
    ('head moved before repair: the answers wait', {**FIX, 'live': X, 'reviews': [pub(review=FULL, bundle='pending')]}, ('report', None, None)),
    ('auto-fix: repair', {**FIX, 'reviews': [pub(review=FULL)]}, ('repair', None, None)),
    ('auto-fix: the repairs go to pr-babysit', {**FIX, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST}, ('babysit', None, None)),
    ('a manifest for another review', {**FIX, 'reviews': [pub(review=FULL)], 'manifest': {**MANIFEST, 'reviewedHead': X}},
     ('blocked', None, None)),
    ('a reading without the manifest', {**FIX, 'reviews': [pub(review=FULL)], 'reading': reading(), 'live': N}, ('blocked', None, None)),
    ('the adoption pushed: fix notes', {**FIX, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST, 'live': N,
                                        'reading': reading(passed=False, adoption='already-published', reason='yielded')},
     ('fixed', None, POST + [N, '--fixed', 'fixed.json', '--launch', 'L1'])),
    ('fix notes again after a later launch shows the adoption, on the same head', {**FIX, 'live': N, 'manifest': MANIFEST,
                                                                                   'reviews': [pub(review=FULL, launches=['L1'])],
                                                                                   'reading': reading(adoption='already-published', launch='L2')},
     ('fixed', None, POST + [N, '--fixed', 'fixed.json', '--launch', 'L2'])),
    ('a reading naming no launch', {**FIX, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST, 'live': N,
                                    'reading': reading(adoption='pushed', launch=None)}, ('blocked', None, None)),
    ('fix notes done, the launch yielded: relaunch', {**FIX, 'live': N, 'reviews': [pub(review=FULL, launches=['L1'])], 'manifest': MANIFEST,
                                                      'reading': reading(passed=False, adoption='pushed', reason='yielded')},
     ('babysit', None, None)),
    ('a launch that threw: relaunch from its stateRef', {**FIX, 'live': N, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST,
                                                         'reading': {**reading(), 'result': None}}, ('babysit', None, None)),
    ('the cycle budget spent ends pr-babysit: the deferred answers', {**FIX, 'reviews': [pub(review=FULL, bundle='pending')], 'manifest': MANIFEST,
                                                                      'reading': reading(R, passed=False, reason='budget-exhausted')},
     ('publish-answers', 'pending', POST + [R])),
    ('reviews pending on a spent budget ends pr-babysit', {**FIX, 'live': N, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST,
                                                           'reading': {**reading(passed=False, reason='reviews-pending'),
                                                                       'budget': {'cyclesUsed': 3, 'maxCycles': 3}}},
     ('report', None, None)),
    ('an unchanged blocker ends pr-babysit', {**FIX, 'live': N, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST,
                                              'reading': reading(passed=False, reason='ci-red-rig-side')}, ('report', None, None)),
    ('Actions runs awaiting approval end pr-babysit, its budget unspent: the deferred answers',
     {**FIX, 'reviews': [pub(review=FULL, bundle='pending')], 'manifest': MANIFEST,
      'reading': {**reading(R, passed=False, reason='ci-awaiting-approval'), 'budget': {'cyclesUsed': 1, 'maxCycles': 3}}},
     ('publish-answers', 'pending', POST + [R])),
    ('and once they are published, report the runs still held', {**FIX, 'reviews': [pub(review=FULL, bundle='drafted')], 'manifest': MANIFEST,
                                                                 'reading': reading(R, passed=False, reason='ci-awaiting-approval')},
     ('report', None, None)),
    ('a stop the recipe does not place', {**FIX, 'live': N, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST,
                                          'reading': reading(passed=False, reason='wrong-head')}, ('blocked', None, None)),
    ('no fix check verified: no fix notes', {**FIX, 'live': N, 'reviews': [pub(review=FULL)], 'manifest': {**MANIFEST, 'findings': []},
                                             'reading': reading(adoption='pushed'), 'token': 'ab'},
     ('recheck', None, ['prepare.py', '--recheck-from', R, '--token', 'ab'])),
    ('a reading with no checkout', {**FIX, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST, 'reading': reading(left=None)},
     ('blocked', None, None)),
    ('head moved after repair', {**FIX, 'live': X, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST, 'reading': reading()},
     ('report', None, None)),
    ('pr-babysit left the reviewed head: the deferred answers', {**FIX, 'reviews': [pub(review=FULL, bundle='pending')], 'manifest': MANIFEST,
                                                                 'reading': reading(left=R)}, ('publish-answers', 'pending', POST + [R])),
    ('and once they are published, report', {**FIX, 'reviews': [pub(review=FULL, bundle='drafted')], 'manifest': MANIFEST,
                                             'reading': reading(left=R)}, ('report', None, None)),
    ('pr-babysit left the reviewed head, no answers: a same-head recheck', {**FIX, 'reviews': [pub(review=FULL)], 'manifest': MANIFEST,
                                                                            'reading': reading(left=R)},
     ('recheck', None, ['prepare.py', '--recheck-from', R])),
    ('a reviewed head with our submitted review: repair from it', {'publish': 'auto-fix', 'mode': 'same', 'reviews': [pub()],
                                                                   'repair': {**AVAILABLE, 'submittedReview': 9}}, ('repair', None, None)),
    ('its deferred answers, auto-fix blocked', {'publish': 'auto-fix', 'mode': 'same', 'reviews': [pub(bundle='pending')],
                                                'repair': {**UNAVAILABLE, 'submittedReview': 9, 'deferredAnswers': 1}},
     ('publish-answers', 'pending', POST + [R])),
    ('a reviewed head, auto-fix blocked: the discussion first', {'publish': 'auto-fix', 'mode': 'same', 'reviews': [pub()],
                                                                 'repair': {**UNAVAILABLE, 'submittedReview': 9}}, ('review', 'pending', None)),
    ('then auto-fix blocked', {'publish': 'auto-fix', 'mode': 'same', 'review': SAME, 'repair': {**UNAVAILABLE, 'submittedReview': 9},
                               'reviews': [{**pub(answers_of=SAME), 'answerPublications': [
                                   {**pub(answers_of=SAME)['answerPublications'][0], 'status': 'drafted',
                                    'receipts': {'review': {'verified': True}}}]}]},
     ('report', None, None)),
    ('no submitted review: the discussion repairs nothing', {'publish': 'auto-fix', 'mode': 'same', 'review': SAME_NONE,
                                                             'reviews': [pub(sent={'verified': True}, answers_of=SAME_NONE)],
                                                             'repair': {**AVAILABLE, 'submittedReview': None, 'submittedWhy': 'not submitted'}},
     ('report', None, None)),
    ('recheck: pending words', {'recheck': R, 'head': N, 'reading': reading()}, ('blocked', None, None)),
    ('recheck: no reading', {'publish': 'auto-fix', 'recheck': R, 'head': N}, ('blocked', None, None)),
    ('recheck: the head moved after repair', {'publish': 'auto-fix', 'recheck': R, 'head': N, 'reading': reading(X)}, ('report', None, None)),
    ('recheck: the review', {'publish': 'auto-fix', 'recheck': R, 'head': N, 'live': N, 'reading': reading(), 'mode': 'incremental',
                             'review': FULL}, ('review', None, None)),
    ('recheck: the ledger vouches, auto', {'publish': 'auto-fix', 'recheck': R, 'head': N, 'live': N, 'reading': reading(),
                                           'mode': 'incremental', 'review': RECHECK, 'reviews': [pub(), pub(N, 'pending', RECHECK)],
                                           'fixable': {'fix': [], 'held': [], 'autoPost': True}},
     ('post', 'auto', POST + [N, '--auto'])),
    ('recheck: held text, pending', {'publish': 'auto-fix', 'recheck': R, 'head': N, 'live': N, 'reading': reading(),
                                     'mode': 'incremental', 'review': RECHECK, 'reviews': [pub(), pub(N, 'pending', RECHECK)],
                                     'fixable': {'fix': [], 'held': [{'findingId': 'pr7-f1', 'why': 'edited'}], 'autoPost': False}},
     ('post', 'pending', POST + [N])),
    ('recheck: show --fixable refuses', {'publish': 'auto-fix', 'recheck': R, 'head': N, 'live': N, 'reading': reading(),
                                         'mode': 'incremental', 'review': RECHECK, 'reviews': [pub(), pub(N, 'pending', RECHECK)],
                                         'fixable': facts.Unusable('rerun threads.py')}, ('blocked', None, None)),
    ('recheck: an auto post that stopped before its resolves runs again',
     {'publish': 'auto-fix', 'recheck': R, 'head': N, 'live': N, 'reading': reading(), 'mode': 'incremental', 'review': RECHECK,
      'reviews': [pub(), {**STOPPED, 'head': N, **launch(RECHECK), 'publish': 'auto'}]}, ('post', 'auto', POST + [N, '--auto'])),
    ('recheck: a handed-over auto post that stopped before its resolves runs again with --auto',
     {'publish': 'auto-fix', 'recheck': R, 'head': N, 'live': N, 'reading': reading(), 'mode': 'incremental', 'review': RECHECK,
      'reviews': [pub(), {**STOPPED, 'head': N, **launch(RECHECK), 'publish': 'draft',
                          'receipts': {'review': {'verified': True, 'handedOver': 'x'}}}]}, ('post', 'auto', POST + [N, '--auto'])),
    ('recheck: a pending post that stopped before its resolves runs again',
     {'publish': 'auto-fix', 'recheck': R, 'head': N, 'live': N, 'reading': reading(), 'mode': 'incremental', 'review': RECHECK,
      'reviews': [pub(), {**STOPPED, 'head': N, **launch(RECHECK), 'publish': 'draft'}]}, ('post', 'pending', POST + [N])),
    ('recheck: posted', {'publish': 'auto-fix', 'recheck': R, 'head': N, 'live': N, 'reading': reading(), 'mode': 'incremental',
                         'review': RECHECK, 'reviews': [pub(), pub(N, review=RECHECK)]}, ('report', None, None)),
    ('recheck on the same head: no new reply', {'publish': 'auto-fix', 'recheck': R, 'reading': reading(R), 'mode': 'same',
                                                'review': outcome(status='nothing-new'), 'reviews': [pub()]}, ('report', None, None)),
    ('recheck on the same head: replies, pending', {'publish': 'auto-fix', 'recheck': R, 'reading': reading(R), 'mode': 'same',
                                                    'review': RECHECK_SAME, 'reviews': [pub(answers_of=RECHECK_SAME)]},
     ('post', 'pending', POST + [R])),
]


class Next(unittest.TestCase):
    """ledger.py next: the recipe's transitions, owned by next_step and read whole from this table."""

    def run_row(self, publish='pending', head=R, mode='full', recheck=None, repair=None, facts=False, state='OPEN', live=R,
                reviews=(), review=None, manifest=None, reading=None, fixable=None, token=None):
        led = {'v': ledger.VERSION, 'repo': REPO, 'pr': PR, 'reviews': list(reviews)}
        pins = None if facts is None else {'head': head, 'mode': mode, 'recheckFrom': recheck, 'repair': repair}

        def fixable_now(h):
            self.assertEqual(h, R, 'the recheck asks show --fixable of the reviewed head')
            if isinstance(fixable, Exception):
                raise fixable
            return fixable
        return ledger.next_step(led, pins, {'head': live, 'state': state}, publish, lambda s, *a: [s, *a], review, manifest, reading,
                                fixable_now, token)

    def test_each_transition(self):
        for name, given, want in TRANSITIONS:
            with self.subTest(name):
                got = self.run_row(**given)
                self.assertEqual((got['step'], got['postMode'], got['argv']), want, got['why'])
                self.assertTrue(got['why'])

    def test_every_step_is_reached(self):
        steps = {want[0] for _, _, want in TRANSITIONS}
        self.assertEqual(steps, {'review', 'post', 'repair', 'babysit', 'fixed', 'publish-answers', 'recheck', 'report', 'blocked'})


class ApprovalGitHub(FakeGitHub):
    """The fake GitHub with what ci_approval.py reads and sends: branch tips, pinned sources, single runs, approvals."""

    def __init__(self):
        super().__init__()
        self.tips, self.default, self.sources = {}, 'main', {}
        self.runs = {}
        self.fork, self.pr_state = True, 'OPEN'
        self.approves = []
        # run id: 'refused' (HTTP 403), 'refused-bare' (HTTP 403 without a message), 'lost' (HTTP 502, the run still held), 'lost-cancelled' (HTTP 502, the run cancelled),
        # 'unapplied' (2xx, the run still held), 'not-installed' and 'not-started' (gh never ran)
        self.approve_fails = {}
        self.lag = {}  # run id: how many reads after its 2xx POST still show it held
        self.on_approve = None
        # other PRs from the PR's head repository and branch: {number, headRefOid[, state, created_at, closed_at]}
        self.other_prs = []
        self.events = []  # the PR's issue events
        self.opened = '2026-01-01T00:00:00Z'
        # the base branch's updates, newest first: {before, after, timestamp, activity_type}; None reads one creation
        # of the branch, long before the PR opened, at its tip
        self.activity = None

    def gh(self, argv, stdin=None):
        target = next((a for a in argv[1:] if a.startswith('repos/')), '')
        path, _, query = target.partition('?')
        if argv[:2] == ['pr', 'view'] and argv[argv.index('--json') + 1].startswith('number,'):
            code, out = super().gh(argv)
            return code, json.dumps({**json.loads(out), 'state': self.pr_state, 'isCrossRepository': self.fork, 'createdAt': self.opened})
        if argv[0] != 'api' or not path:
            return super().gh(argv, stdin)
        m = re.fullmatch(rf'repos/{REPO}/actions/runs/(\d+)/approve', path)
        if m and '--method' in argv:
            rid = int(m[1])
            fail = self.approve_fails.get(rid)
            if fail == 'not-installed':
                raise facts.Unusable('gh is not installed')
            if fail == 'not-started':
                return facts.NOT_STARTED
            self.approves.append(rid)
            if fail == 'refused':
                return 1, '', 'gh: Must have admin rights to Repository. (HTTP 403)'
            if fail == 'refused-bare':
                return 1, '', 'gh: HTTP 403'
            if fail == 'lost-cancelled':
                self.runs[rid].update(status='completed', conclusion='cancelled')
            elif fail not in ('lost', 'unapplied') and not self.lag.get(rid):
                self.start(rid)
            if self.on_approve:
                self.on_approve(rid)
            return (1, '', 'gh: Bad Gateway (HTTP 502)') if fail in ('lost', 'lost-cancelled') else (0, '')
        if '--method' in argv:
            return super().gh(argv, stdin)
        if path == f'repos/{REPO}/pulls':
            q = {k: urllib.parse.unquote(v) for k, v in (q.split('=', 1) for q in query.split('&'))}
            assert '--paginate' in argv and (q['head'], q['state']) == ('contrib:feature', 'all'), argv
            rest = lambda p: {'number': p['number'], 'state': p.get('state', 'open'), 'head': {'sha': p['headRefOid']},  # noqa: E731
                              **{k: p[k] for k in ('created_at', 'closed_at') if k in p}}
            return 0, json.dumps([[rest({'number': PR, 'headRefOid': self.head, 'created_at': self.opened})],
                                  [rest(p) for p in self.other_prs]])
        if path == f'repos/{REPO}/issues/{PR}/events':
            assert '--paginate' in argv, argv
            return 0, json.dumps([self.events])
        if path == f'repos/{REPO}/activity':
            assert '--paginate' in argv and dict(q.split('=', 1) for q in query.split('&'))['ref'] == 'refs/heads/main', argv
            return 0, json.dumps([self.activity if self.activity is not None else [
                {'before': '0' * 40, 'after': self.tips['main'], 'timestamp': '2020-01-01T00:00:00Z', 'activity_type': 'branch_creation'}]])
        if path == f'repos/{REPO}/actions/runs':
            sha = dict(q.split('=', 1) for q in query.split('&'))['head_sha']
            runs = [r for r in self.runs.values()
                    if r['head_sha'] == sha and r['event'] == 'pull_request' and r['conclusion'] == 'action_required']
            return 0, json.dumps([{'total_count': len(runs), 'workflow_runs': runs}])
        m = re.fullmatch(rf'repos/{REPO}/actions/runs/(\d+)', path)
        if m and self.lag.get(int(m[1])) and int(m[1]) in self.approves:
            rid = int(m[1])
            self.lag[rid] -= 1
            got = json.dumps(self.runs[rid])
            if not self.lag[rid]:
                self.start(rid)
            return 0, got
        if m:
            return (0, json.dumps(self.runs[int(m[1])])) if int(m[1]) in self.runs else (1, '', 'gh: Not Found (HTTP 404)')
        if path == f'repos/{REPO}' and '--jq' not in argv:
            return 0, json.dumps({'full_name': REPO, 'default_branch': self.default})
        m = re.fullmatch(rf'repos/{REPO}/git/ref/heads/(.+)', path)
        if m:
            if m[1] not in self.tips:
                return 1, '', 'gh: Not Found (HTTP 404)'
            return 0, json.dumps({'ref': f'refs/heads/{m[1]}', 'object': {'type': 'commit', 'sha': self.tips[m[1]]}})
        m = re.fullmatch(r'repos/([^/]+/[^/]+)/commits/(.+)', path)
        if m:
            sha = self.sources.get(f'{m[1]}@{m[2]}')
            return (0, json.dumps({'sha': sha})) if sha else (1, '', 'gh: No commit found for SHA: x (HTTP 422)')
        return super().gh(argv, stdin)

    def start(self, rid):
        """Approve a held run as GitHub does: the held attempt stays completed/action_required and a new one starts,
        which the run now reads (hathach/tinyusb run 50709019124: run_attempt 2, attempts/1 action_required)."""
        r = self.runs[rid]
        r.update(run_attempt=r['run_attempt'] + 1, status='queued', conclusion=None)


A, B = 43344617970, 43344617967


class CiApproval(Case):
    """ci_approval.py on a fork PR (tinyusb#4718's shape) whose Build and pre-commit runs wait for approval."""

    def setUp(self):
        super().setUp()
        self.gh = ApprovalGitHub()
        self.gh.tips['main'] = self.base
        self.commit('src/core/a.c', 'int a;\n' * 20 + 'int b;\n', 'b')
        self.commit('test/unit-test/project.yml', ':project:\n', 'unit test')
        self.head = self.push_pr()
        self.prepare()
        self.held(A, 'build')
        self.held(B, 'pre-commit')

    def held(self, rid, name, event='pull_request'):
        self.gh.runs[rid] = {'id': rid, 'run_attempt': 1, 'name': name, 'path': f'.github/workflows/{name}.yml', 'event': event,
                             'head_sha': self.head, 'head_branch': 'feature', 'head_repository': {'full_name': 'contrib/r'},
                             'pull_requests': [], 'created_at': '2099-01-01T00:00:00Z', 'status': 'completed',
                             'conclusion': 'action_required', 'referenced_workflows': []}

    def ci(self, *argv):
        with mock.patch.object(ci_approval, 'attempt', self.fake_attempt), mock.patch.object(ci_approval, 'READBACK_WAIT', 0):
            return self.call(ci_approval, [*argv, '--pr', str(PR), '--repo', REPO])

    def inspect(self, *extra):
        return self.ci('inspect', '--expected-head', self.head, *extra)

    def inputs(self, insp, grant=None, **over):
        assessment = {'inspection': insp['digest'], 'repo': REPO, 'pr': PR, 'head': self.head,
                      'runs': [{'id': r['id'], 'attempt': r['attempt']} for r in insp['held']], 'verdict': 'safe',
                      'reasons': ['every held job runs on ubuntu-latest; hil-fork flashes the firmware only'], 'sources': [], **over}
        paths = self.tmp / 'assessment.json', self.tmp / 'grant.json'
        paths[0].write_text(json.dumps(assessment))
        paths[1].write_text(json.dumps(grant if grant is not None else
                                       {'words': 'review PR 7 and approve its workflow if it is safe to run hil', 'repo': REPO,
                                        'pr': PR, 'head': self.head, 'restrictions': []}))
        return paths

    def approve(self, paths, *extra):
        return self.ci('approve', '--expected-head', self.head, '--assessment', str(paths[0]), '--grant', str(paths[1]), *extra)

    def outcomes(self, got):
        return [(r['id'], r['outcome'], r['sent']) for r in got['runs']]

    def report(self, step=None):
        extra = []
        if step is not None:
            (self.tmp / 'step.json').write_text(json.dumps(step))
            extra = ['--step-result', str(self.tmp / 'step.json')]
        return self.ci('report', '--expected-head', self.head, *extra)

    def reported(self, runs):
        return [(r['id'], r['outcome']) for r in runs]

    def assertRefused(self, got, want, runs):
        """`runs`: the ids of the inspection's held runs, each of which the refusal withholds in stdout and the receipts."""
        self.assertEqual(got['status'], 'incomplete')
        self.assertRegex(got['refused'], want)
        self.assertEqual([(r['id'], r['outcome'], r['sent'], r['why']) for r in got['runs']],
                         [(rid, 'withheld', False, got['refused']) for rid in runs])
        records = [json.loads(line) for line in Path(got['receipts']).read_text().splitlines()]
        last = max(i for i, r in enumerate(records) if r['kind'] == 'approve')
        self.assertEqual(records[last]['refused'], got['refused'], 'the receipts carry the refusal for the report')
        self.assertEqual([(r['run'], r['outcome'], r['why']) for r in records[last + 1:]],
                         [(rid, 'withheld', got['refused']) for rid in runs])

    def test_a_safe_assessment_and_the_grant_approve_each_held_run_once(self):
        insp = self.inspect()
        self.assertEqual((insp['status'], [r['id'] for r in insp['held']]), ('held', [A, B]))
        pinned = json.loads(Path(insp['inspection']).read_text())
        self.assertEqual((pinned['head'], pinned['base'], pinned['mergeBase'], pinned['headRepo']), (self.head, self.base, self.base, 'contrib/r'))
        self.assertEqual(pinned['changed'], ['src/core/a.c', 'test/unit-test/project.yml'], 'every changed path, not only tooling')
        self.assertEqual(pinned['fingerprints'], {'base': {'branch': 'main', 'sha': self.base}, 'default': {'branch': 'main', 'sha': self.base},
                                                  'sources': []})
        self.assertEqual(pinned['runs'][0], {'id': A, 'attempt': 1, 'path': '.github/workflows/build.yml', 'name': 'build',
                                             'event': 'pull_request', 'headSha': self.head, 'headBranch': 'feature',
                                             'headRepo': 'contrib/r', 'pullRequests': [], 'createdAt': '2099-01-01T00:00:00Z',
                                             'referencedWorkflows': []})
        self.assertEqual(self.inspect()['digest'], insp['digest'], 'the same facts read again are the same inspection')
        got = self.approve(self.inputs(insp))
        self.assertEqual((got['status'], self.outcomes(got)), ('approved', [(A, 'approved', True), (B, 'approved', True)]))
        self.assertEqual([(self.gh.runs[r]['run_attempt'], self.gh.runs[r]['status']) for r in (A, B)], [(2, 'queued')] * 2)
        records = [json.loads(line) for line in Path(got['receipts']).read_text().splitlines()]
        self.assertEqual([(r['run'], r['attempt']) for r in records if r['kind'] == 'outcome'], [(A, 1), (B, 1)],
                         'the outcome is the assessed attempt\'s')
        again = self.approve(self.inputs(insp))
        self.assertEqual((again['status'], self.outcomes(again)), ('approved', [(A, 'approved', False), (B, 'approved', False)]))
        self.assertEqual(self.gh.approves, [A, B], 'a run approved is never sent again')
        with mock.patch.object(ci_approval, 'collect', return_value={'status': 'incomplete'}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ci_approval.main([]), 1)

    def test_inspect_writes_the_inspection_under_the_receipts_lock(self):
        """write_record replaces it through one path.tmp, which two writers at once lose or mix; approve reads it under
        the same lock."""
        path, real, asked, done, got = ci_approval.inspection_path(REPO, PR, self.head), ci_approval.locked, threading.Event(), threading.Event(), {}

        def locked(at, *args, **kwargs):
            asked.set()
            return real(at, *args, **kwargs)

        def inspect():
            got['inspect'] = self.inspect()
            done.set()
        with mock.patch.object(ci_approval, 'locked', locked):
            with real(ci_approval.receipts_path(REPO, PR)):
                t = threading.Thread(target=inspect, daemon=True)
                t.start()
                self.assertTrue(asked.wait(30), 'inspect never asked for the lock')
                self.assertFalse(done.wait(0.5), 'inspect wrote while the lock was held')
                self.assertFalse(path.exists())
            self.assertTrue(done.wait(30), 'inspect did not write once the lock was free')
            t.join()
        self.assertEqual(json.loads(path.read_text())['digest'], got['inspect']['digest'])

    def test_no_held_run_is_no_step(self):
        self.gh.runs.clear()
        self.held(1, 'claude', event='pull_request_review_comment')
        self.gh.runs[2] = {**self.gh.runs[1], 'id': 2, 'event': 'pull_request', 'conclusion': 'success'}
        got = self.inspect()
        self.assertEqual((got['status'], got['held']), ('none', []))
        self.assertFalse(ci_approval.inspection_path(REPO, PR, self.head).exists())
        self.assertRefused(self.approve(self.inputs({'digest': 'x', 'held': []})), r'no inspection \(run inspect first\)', [])

    def test_a_change_under_dot_github_refuses(self):
        self.commit('.github/workflows/build.yml', 'on: pull_request\n', 'ci')
        self.head = self.push_pr()
        self.prepare()
        for r in self.gh.runs.values():
            r['head_sha'] = self.head
        with self.assertRaisesRegex(facts.Unusable, r'\.github/workflows/build\.yml under \.github/'):
            self.inspect()

    def test_a_head_whose_dot_github_differs_from_the_base_tips_refuses_even_with_none_changed(self):
        """A run merged the head with an earlier base tip, whose merge base may predate the head's .github/ change: here
        the base later took the fork's ci commit and dropped its .github/ in one push, so the merge base now is that
        commit, no changed path is under .github/, and every base tip reads the same .github/."""
        ci = self.commit('.github/workflows/build.yml', 'on: pull_request\n', 'ci')
        self.commit('src/core/c.c', 'int c;\n', 'c')
        self.head = self.push_pr()
        for r in self.gh.runs.values():
            r['head_sha'] = self.head
        sh(self.work, 'git', 'checkout', '--quiet', self.base)
        sh(self.work, 'git', 'merge', '--quiet', '--no-ff', '-m', 'merge ci', ci)
        sh(self.work, 'git', 'rm', '--quiet', '-r', '.github')
        sh(self.work, 'git', 'commit', '--quiet', '-m', 'drop ci')
        self.update_base(sh(self.work, 'git', 'rev-parse', 'HEAD'), '2026-02-01T00:00:00Z')
        self.assertEqual(json.loads(prepare.facts_path(REPO, PR, self.head).read_text())['changed'], ['src/core/c.c'])
        with self.assertRaisesRegex(facts.Unusable, rf"the head's \.github/ differs .* merge base with base tip {self.base}"):
            self.inspect()

    def test_a_moved_head_a_pr_not_from_a_fork_an_unpinned_base_or_source_refuses_inspect(self):
        closed_sibling = {'number': PR + 1, 'headRefOid': 'f' * 40, 'state': 'closed', 'created_at': '2025-12-01T00:00:00Z',
                          'closed_at': '2099-01-02T00:00:00Z'}
        for what, change, want in (
            ('head moved', lambda: setattr(self.gh, 'head', 'f' * 40), f'the PR head moved to {"f" * 40}'),
            ('closed', lambda: setattr(self.gh, 'pr_state', 'CLOSED'), 'the PR is closed'),
            ('not a fork', lambda: setattr(self.gh, 'fork', False), 'not from a fork'),
            ('base moved', lambda: self.gh.tips.update(main='e' * 40), 'prepare fetched'),
            ('no default tip', lambda: setattr(self.gh, 'default', 'gone'), 'HTTP 404'),
            ('another PR on the head', lambda: self.gh.other_prs.append({'number': PR + 1, 'headRefOid': self.head}),
             rf'PR #{PR + 1} \(open\) shares head {self.head}'),
            ('a closed PR on the head, whose runs stay held',
             lambda: self.gh.other_prs.extend([{'number': PR - 1, 'headRefOid': 'f' * 40, 'state': 'closed'},
                                               {'number': PR + 1, 'headRefOid': self.head, 'state': 'closed'}]),
             rf'PR #{PR + 1} \(closed\) shares head'),
            ('the PRs on the head unreadable', lambda: self.gh.other_prs.append({'number': None, 'headRefOid': self.head}),
             'reads without a number or head'),
            ('a retargeted PR', lambda: self.gh.events.extend([{'event': 'labeled', 'created_at': '2026-01-02T00:00:00Z'},
                                                               {'event': 'base_ref_changed', 'created_at': '2026-01-03T00:00:00Z'}]),
             "base branch changed at 2026-01-03T00:00:00Z"),
            ('a PR GitHub retargeted when its base branch was merged and deleted',
             lambda: self.gh.events.append({'event': 'automatic_base_change_succeeded', 'created_at': '2026-01-03T00:00:00Z'}),
             "base branch changed at 2026-01-03T00:00:00Z"),
            ('an automatic retarget that failed',
             lambda: self.gh.events.append({'event': 'automatic_base_change_failed', 'created_at': '2026-01-03T00:00:00Z'}),
             "base branch changed at 2026-01-03T00:00:00Z"),
            ('other events of the PR', lambda: self.gh.events.append({'event': 'labeled', 'created_at': '2026-01-02T00:00:00Z'}), None),
            ('the PR events unreadable', lambda: setattr(self.gh, 'events', {'message': 'x'}), 'events of #'),
            ('a PR from the branch it replaced, closed before the runs',
             lambda: self.gh.other_prs.append({**closed_sibling, 'closed_at': '2026-01-01T00:00:00Z'}), None),
            ('a closed PR from the branch, open when a run was created, its branch pushed back since',
             lambda: self.gh.other_prs.append(closed_sibling),
             rf'PR #{PR + 1} \(closed\) from contrib:feature was open from 2025-12-01T00:00:00Z to 2099-01-02T00:00:00Z, '
             rf'when held runs {A}, {B} were created'),
            ('a run created within seconds of another PR from the branch closing',
             lambda: self.gh.other_prs.append({**closed_sibling, 'closed_at': '2098-12-31T23:59:58Z'}), rf'PR #{PR + 1} \(closed\) from'),
            ('an open PR from the branch at another head',
             lambda: self.gh.other_prs.append({'number': PR + 1, 'headRefOid': 'f' * 40, 'created_at': '2026-01-01T00:00:00Z'}),
             rf'PR #{PR + 1} \(open\) from contrib:feature was open from 2026-01-01T00:00:00Z to now'),
            ('a PR from the branch with no creation time',
             lambda: self.gh.other_prs.append({k: v for k, v in closed_sibling.items() if k != 'created_at'}), f'PR #{PR + 1} reads no time'),
            ('a closed PR from the branch with no closing time',
             lambda: self.gh.other_prs.append({k: v for k, v in closed_sibling.items() if k != 'closed_at'}),
             f'PR #{PR + 1} from contrib:feature is closed and reads no closing time'),
            ('a run naming another PR', lambda: self.gh.runs[A].update(pull_requests=[{'number': PR + 1}]), rf'names PRs \[{PR + 1}\]'),
            ('a run of another branch', lambda: self.gh.runs[B].update(head_branch='other'), 'triggered from contrib/r:other'),
            ('a run of another repository', lambda: self.gh.runs[B].update(head_repository={'full_name': 'x/r'}), 'triggered from x/r:feature'),
            ('a run with no creation time', lambda: self.gh.runs[A].update(created_at=None), f'held run {A} reads no time'),
            ('a run created before the PR opened', lambda: self.gh.runs[B].update(created_at='2025-12-31T23:59:59Z'),
             rf'held runs {B} \(2025-12-31T23:59:59Z\) were created before the PR opened'),
            ('a PR with no creation time', lambda: setattr(self.gh, 'opened', None), 'the PR reads no time'),
        ):
            with self.subTest(what):
                saved = copy.deepcopy(self.gh.__dict__)
                change()
                if want is None:
                    self.assertEqual(self.inspect()['status'], 'held')
                else:
                    with self.assertRaisesRegex(facts.Unusable, want):
                        self.inspect()
                self.gh.__dict__.update(saved)
        with self.assertRaisesRegex(facts.Unusable, 'HTTP 422'):
            self.inspect('--source', 'hathach/agentrc@v9')
        with self.assertRaisesRegex(facts.Unusable, 'OWNER/REPO@REF'):
            self.inspect('--source', 'hathach/agentrc@../x')
        with self.assertRaisesRegex(facts.Unusable, 'run prepare.py first'):
            self.ci('inspect', '--expected-head', 'a' * 40)

    def test_approve_needs_the_grant_and_a_safe_assessment_of_exactly_the_inspected_runs(self):
        insp = self.inspect()
        assessment, grant = self.inputs(insp)
        for argv, want in ((['--assessment', str(assessment)], 'needs both'), (['--grant', str(grant)], 'needs both'),
                           (['--assessment', str(assessment), '--grant', str(self.tmp / 'none.json')], 'no grant at')):
            with self.subTest(argv=argv), self.assertRaisesRegex(facts.Unusable, want):
                self.ci('approve', '--expected-head', self.head, *argv)
        words = {'words': 'approve-ci', 'repo': REPO, 'pr': PR, 'head': self.head, 'restrictions': []}
        for what, over, want in (
            ('no words', {'grant': {**words, 'words': ' '}}, 'holds no words'),
            ('another head', {'grant': {**words, 'head': 'f' * 40}}, 'the grant is for'),
            ('no restrictions field', {'grant': {k: v for k, v in words.items() if k != 'restrictions'}}, 'restrictions'),
            ('an assessment of another PR', {'pr': PR + 1}, 'the assessment is for'),
        ):
            with self.subTest(what), self.assertRaisesRegex(facts.Unusable, want):
                self.approve(self.inputs(insp, **over))
        with self.assertRaisesRegex(facts.Unusable, 'no assessment at'):
            self.approve((self.tmp / 'none.json', grant))
        with self.assertRaisesRegex(facts.Unusable, '--withhold needs the reason'):
            self.approve((assessment, grant), '--withhold', ' ')
        with self.assertRaisesRegex(facts.Unusable, 'are for approve'):
            self.inspect('--withhold', 'x')
        self.assertFalse(ci_approval.receipts_path(REPO, PR).exists(), 'no valid grant or assessment: nothing to record')
        for what, over, want in (
            ('withheld', {'verdict': 'withhold'}, "verdict is 'withhold', not 'safe': every held job runs on ubuntu-latest"),
            ('no verdict', {'verdict': None}, "not 'safe'"),
            ('no reasons', {'reasons': []}, 'no reasons'),
            ('one run of two', {'runs': [{'id': A, 'attempt': 1}]}, 'covers runs'),
            ('another attempt', {'runs': [{'id': A, 'attempt': 2}, {'id': B, 'attempt': 1}]}, 'covers runs'),
        ):
            with self.subTest(what):
                self.assertRefused(self.approve(self.inputs(insp, **over)), want, [A, B])
        self.assertRefused(self.approve(self.inputs(insp), '--withhold', 'a restriction rules out build'),
                           'the launcher withheld it: a restriction rules out build', [A, B])
        self.assertEqual(self.gh.approves, [])

    def test_a_stale_assessment_refuses(self):
        insp = self.inspect()
        paths = self.inputs(insp)
        for what, change, want in (
            ('head moved', lambda: setattr(self.gh, 'head', 'f' * 40), 'head moved'),
            ('a new run', lambda: self.held(5, 'cifuzz'), 'does not hold: 5 attempt 1'),
            ('a new attempt', lambda: self.gh.runs[A].update(run_attempt=2), f'does not hold: {A} attempt 2'),
            ('base moved', lambda: self.gh.tips.update(main='e' * 40), 'base .* now reads'),
            ('default moved', lambda: (self.gh.tips.update(release='d' * 40), setattr(self.gh, 'default', 'release')), 'default .* now reads'),
            ('a run of another head', lambda: self.gh.runs[B].update(head_sha='d' * 40), f'run {B} belongs to head {"d" * 40}'),
            ('another PR on the head', lambda: self.gh.other_prs.append({'number': PR + 1, 'headRefOid': self.head}), rf'PR #{PR + 1} \(open\)'),
            ('a closed PR on the head', lambda: self.gh.other_prs.append({'number': PR + 1, 'headRefOid': self.head, 'state': 'closed'}),
             rf'PR #{PR + 1} \(closed\)'),
            ('a closed PR from the branch, open when a run was created',
             lambda: self.gh.other_prs.append({'number': PR + 1, 'headRefOid': 'f' * 40, 'state': 'closed',
                                               'created_at': '2025-12-01T00:00:00Z', 'closed_at': '2099-01-02T00:00:00Z'}),
             rf'PR #{PR + 1} \(closed\) from contrib:feature was open'),
            ('a run of another branch', lambda: self.gh.runs[A].update(head_branch='other'), 'triggered from contrib/r:other'),
        ):
            with self.subTest(what):
                saved = copy.deepcopy(self.gh.__dict__)
                change()
                self.assertRefused(self.approve(paths), want, [A, B])
                self.gh.__dict__.update(saved)
        self.assertEqual(self.gh.approves, [])

    def test_a_source_the_assessment_relied_on_must_be_fingerprinted_and_unchanged(self):
        self.gh.sources['hathach/agentrc@v1'] = 'a' * 40
        self.gh.sources[f'{REPO}@release'] = 'c' * 40
        insp = self.inspect()
        self.assertRefused(self.approve(self.inputs(insp, sources=['hathach/agentrc@v1'])),
                           'did not fingerprint: inspect again with --source hathach/agentrc@v1', [A, B])
        again = self.inspect('--source', 'hathach/agentrc@v1', '--source', f'{REPO}@release')
        self.assertNotEqual(again['digest'], insp['digest'])
        self.assertEqual(again['fingerprints']['sources'][1], {'source': f'{REPO}@release', 'sha': 'c' * 40},
                         "a source pinned at its own ref in this repository is fingerprinted too")
        self.assertRefused(self.approve(self.inputs(insp)), 'judged inspection', [A, B])
        paths = self.inputs(again, sources=['hathach/agentrc@v1', f'{REPO}@release'])
        for source in ('hathach/agentrc@v1', f'{REPO}@release'):
            with self.subTest(source):
                self.gh.sources[source] = 'b' * 40
                self.assertRefused(self.approve(paths), 'sources .* now reads', [A, B])
                self.gh.sources[source] = 'c' * 40 if source.startswith(REPO) else 'a' * 40
        self.assertEqual(self.approve(paths)['status'], 'approved')

    def test_the_head_moving_between_two_posts_withholds_the_rest(self):
        insp = self.inspect()
        self.gh.on_approve = lambda rid: setattr(self.gh, 'head', 'f' * 40)
        got = self.approve(self.inputs(insp))
        self.assertEqual((got['status'], self.outcomes(got)), ('incomplete', [(A, 'approved', True), (B, 'withheld', False)]))
        self.assertRegex(got['runs'][1]['why'], f'head moved to {"f" * 40}')
        self.assertEqual(self.gh.approves, [A])

    def test_another_pr_opened_on_the_head_between_two_posts_withholds_the_rest(self):
        insp = self.inspect()
        self.gh.on_approve = lambda rid: self.gh.other_prs.append({'number': PR + 1, 'headRefOid': self.head})
        got = self.approve(self.inputs(insp))
        self.assertEqual(self.outcomes(got), [(A, 'approved', True), (B, 'withheld', False)])
        self.assertRegex(got['runs'][1]['why'], rf'PR #{PR + 1} \(open\) shares head')
        self.assertEqual(self.gh.approves, [A])

    def test_another_pr_from_the_branch_open_when_the_runs_were_created_read_between_two_posts_withholds_the_rest(self):
        insp = self.inspect()
        self.gh.on_approve = lambda rid: self.gh.other_prs.append({'number': PR + 1, 'headRefOid': 'f' * 40, 'state': 'closed',
                                                                   'created_at': '2026-01-01T00:00:00Z', 'closed_at': '2099-01-02T00:00:00Z'})
        got = self.approve(self.inputs(insp))
        self.assertEqual(self.outcomes(got), [(A, 'approved', True), (B, 'withheld', False)])
        self.assertRegex(got['runs'][1]['why'], rf'PR #{PR + 1} \(closed\) from contrib:feature was open .* when held runs {A}, {B}')
        self.assertEqual(self.gh.approves, [A])

    def test_a_base_ref_moved_without_new_facts_refuses_inspect(self):
        moved = sh(self.clone, 'git', '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit-tree', f'{self.base}^{{tree}}', '-p', self.base,
                   '-m', 'base moved')
        sh(self.clone, 'git', 'update-ref', f'refs/pr-review/{PR}/base', moved)
        self.gh.tips['main'] = moved
        with self.assertRaisesRegex(facts.Unusable, f'its facts pin main at {self.base}: run prepare.py again'):
            self.inspect()
        path = prepare.facts_path(REPO, PR, self.head)
        pinned = json.loads(path.read_text())
        for what, over, want in (('another base branch', {'base': moved, 'baseBranch': 'dev'}, 'its facts pin dev at'),
                                 ('no base, an older prepare', {'base': None}, 'pin no base')):
            with self.subTest(what):
                path.write_text(json.dumps({**pinned, **over}))
                with self.assertRaisesRegex(facts.Unusable, want):
                    self.inspect()
        path.write_text(json.dumps({**pinned, 'base': moved}))
        self.assertEqual(self.inspect()['base'], moved, "facts of the ref's base inspect")

    def update_base(self, tip, when, kind='push'):
        """Push tip to the base branch, GitHub's activity recording it at `when`, and prepare on it."""
        sh(self.work, 'git', 'push', '--quiet', '--force', 'origin', f'{tip}:refs/heads/main')
        before = self.gh.tips['main']
        self.gh.activity = [{'before': before, 'after': tip, 'timestamp': when, 'activity_type': kind},
                            *(self.gh.activity or [{'before': '0' * 40, 'after': before, 'timestamp': '2020-01-01T00:00:00Z',
                                                    'activity_type': 'branch_creation'}])]
        self.gh.tips['main'] = tip
        self.prepare()

    def dated_commit(self, path, text, msg, date):
        env = {'GIT_AUTHOR_DATE': date, 'GIT_COMMITTER_DATE': date}
        with mock.patch.dict(os.environ, env):
            return self.commit(path, text, msg)

    def test_a_base_whose_workflows_changed_since_the_pr_opened_refuses_inspect(self):
        """A held run runs the .github/ of the base tip GitHub merged the head into, so every tip since the PR opened
        must read the judged one's; the tips come from GitHub's record of each update, not from commit dates."""
        old = self.base
        sh(self.work, 'git', 'checkout', '--quiet', '-b', 'ci', old)
        ci = self.dated_commit('.github/workflows/build.yml', 'on: pull_request\n', 'ci', '2020-01-01T00:00:00Z')
        sh(self.work, 'git', 'checkout', '--quiet', old)
        sh(self.work, 'git', 'merge', '--quiet', '--no-ff', '-m', 'merge ci', 'ci')
        merge = sh(self.work, 'git', 'rev-parse', 'HEAD')
        self.update_base(merge, '2026-02-01T00:00:00Z', 'pr_merge')
        self.assertEqual(sh(self.clone, 'git', 'log', '--format=%H', merge, '--', '.github'), ci,
                         "git log lists only the merged commit, dated before the PR, not the merge that brought it")
        with self.assertRaisesRegex(facts.Unusable, rf"read otherwise than at {merge} since the PR opened, at {old} \(until 2026-02-01"):
            self.inspect()
        self.gh.activity[0]['timestamp'] = '2025-12-01T00:00:00Z'
        self.assertEqual(self.inspect()['status'], 'held', 'a merge before the PR opened is the tip every run merged with')

    def test_a_pre_dated_fast_forward_of_the_base_workflows_refuses_inspect(self):
        old = self.base
        sh(self.work, 'git', 'checkout', '--quiet', old)
        ci = self.dated_commit('.github/workflows/build.yml', 'on: pull_request\n', 'ci', '2020-01-01T00:00:00Z')
        self.update_base(ci, '2026-02-01T00:00:00Z')
        with self.assertRaisesRegex(facts.Unusable, rf'at {old} \(until 2026-02-01T00:00:00Z\)'):
            self.inspect()

    def test_base_workflows_changed_and_restored_since_the_pr_opened_refuse_inspect(self):
        sh(self.work, 'git', 'checkout', '--quiet', self.base)
        ci = self.commit('.github/workflows/build.yml', 'on: pull_request\n', 'ci')
        self.update_base(ci, '2026-02-01T00:00:00Z')
        sh(self.work, 'git', 'rm', '--quiet', '-r', '.github')
        sh(self.work, 'git', 'commit', '--quiet', '-m', 'revert ci')
        back = sh(self.work, 'git', 'rev-parse', 'HEAD')
        self.update_base(back, '2026-02-02T00:00:00Z')
        with self.assertRaisesRegex(facts.Unusable, rf'read otherwise than at {back} since the PR opened, at {ci} \(until 2026-02-02'):
            self.inspect()

    def test_base_activity_that_does_not_reach_the_pr_opening_refuses_inspect(self):
        sh(self.work, 'git', 'checkout', '--quiet', self.base)
        tip = self.commit('src/core/c.c', 'int c;\n', 'c')
        self.update_base(tip, '2026-02-01T00:00:00Z')
        self.assertEqual(self.inspect()['status'], 'held', 'a tip whose .github/ reads as the judged one is no change')
        self.gh.activity.insert(1, {**self.gh.activity[0], 'id': 2})
        self.assertEqual(self.inspect()['status'], 'held', 'GitHub records some updates twice: an exact repeat is no gap')
        self.gh.activity[1]['timestamp'] = '2026-02-01T00:00:01Z'
        self.assertEqual(self.inspect()['status'], 'held', 'a repeat within a second of the update is the same update')
        self.gh.activity.pop(1)
        creation = self.gh.activity.pop()
        for what, activity, want in (
            ('stops after the PR opened', [*self.gh.activity], "reaches back to .* only, not to the PR's opening at 2026-01-01"),
            ('misses the newest update', [creation], f'left {self.base}, not {tip}: its activity does not chain back'),
            ('a gap', [self.gh.activity[0], {**creation, 'after': 'e' * 40}], f'left {"e" * 40}, not {self.base}'),
            ('a repeat of an update that is not exact', [self.gh.activity[0], {**self.gh.activity[0], 'before': 'e' * 40}, creation],
             f'left {tip}, not {self.base}'),
            ('a repeat of an update at another time', [self.gh.activity[0], {**self.gh.activity[0], 'timestamp': '2026-02-01T00:00:02Z'},
                                                       creation], f'left {tip}, not {self.base}'),
            ('the branch created after the PR', [self.gh.activity[0], {**creation, 'timestamp': '2026-01-02T00:00:00Z'}],
             'names no earlier tip'),
            ('a tip this checkout lacks', [{**self.gh.activity[0], 'before': 'e' * 40}], f'base tip {"e" * 40} cannot be read'),
        ):
            with self.subTest(what):
                self.gh.activity = activity
                with self.assertRaisesRegex(facts.Unusable, want):
                    self.inspect()

    def test_a_post_that_never_started_is_failed_unsent_and_sent_again(self):
        paths = self.inputs(self.inspect())
        self.gh.approve_fails = {A: 'not-installed', B: 'not-started'}
        got = self.approve(paths)
        self.assertEqual(self.outcomes(got), [(A, 'failed', False), (B, 'failed', False)])
        self.assertRegex(got['runs'][0]['why'], 'not sent: gh is not installed')
        self.gh.approve_fails = {}
        self.assertEqual(self.outcomes(self.approve(paths)), [(A, 'approved', True), (B, 'approved', True)])
        self.assertEqual(self.gh.approves, [A, B])

    def test_a_run_that_cannot_be_read_after_a_post_withholds_the_rest_and_is_recorded(self):
        insp = self.inspect()
        self.gh.on_approve = lambda rid: self.gh.runs.pop(B)
        got = self.approve(self.inputs(insp))
        self.assertEqual(self.outcomes(got), [(A, 'approved', True), (B, 'withheld', False)])
        self.assertRegex(got['runs'][1]['why'], 'could not read: .*HTTP 404')
        self.assertEqual(json.loads(Path(got['receipts']).read_text().splitlines()[-1])['outcome'], 'withheld')

    def test_a_2xx_post_is_approved_only_once_the_run_reads_back_no_longer_held(self):
        paths = self.inputs(self.inspect())
        self.gh.lag = {B: 1}
        self.gh.approve_fails = {A: 'unapplied'}
        got = self.approve(paths)
        self.assertEqual(self.outcomes(got), [(A, 'uncertain', True), (B, 'approved', True)],
                         'B reads held once more after its POST, then queued: a short re-read confirms it')
        self.assertRegex(got['runs'][0]['why'], 'answered 2xx, yet the run read back .* still waits')
        self.gh.approve_fails = {}
        again = self.approve(paths)
        self.assertEqual(self.outcomes(again), [(A, 'uncertain', False), (B, 'approved', False)])
        self.assertIn('not sent again', again['runs'][0]['why'])
        self.gh.runs[A].update(status='queued', conclusion=None)
        third = self.approve(paths)
        self.assertEqual(self.outcomes(third), [(A, 'no-longer-held', False), (B, 'approved', False)])
        self.assertEqual(self.gh.approves, [A, B], 'a 2xx never confirmed is read again, never sent again')

    def test_a_later_attempt_before_the_post_withholds_the_run(self):
        paths = self.inputs(self.inspect())
        self.gh.on_approve = lambda rid: rid == A and self.gh.runs[B].update(run_attempt=2)
        got = self.approve(paths)
        self.assertEqual(self.outcomes(got), [(A, 'approved', True), (B, 'withheld', False)])
        self.assertRegex(got['runs'][1]['why'], 'its attempt is 2, not the 1 assessed: a new attempt or run needs a new assessment')
        self.assertEqual(self.gh.approves, [A])

    def test_a_2xx_post_whose_run_cannot_be_read_back_or_reads_otherwise_is_uncertain(self):
        paths = self.inputs(self.inspect())
        real = ci_approval.run_now

        def after_post(repo, row, head, later=False):
            if row['id'] in self.gh.approves and row['id'] == A:
                raise facts.Unusable('temporary read failure')
            return real(repo, row, head, later)
        self.gh.on_approve = lambda rid: rid == B and self.gh.runs[B].update(head_sha='f' * 40)
        with mock.patch.object(ci_approval, 'run_now', after_post):
            got = self.approve(paths)
        self.assertEqual(self.outcomes(got), [(A, 'uncertain', True), (B, 'uncertain', True)])
        self.assertRegex(got['runs'][0]['why'], 'answered 2xx, yet the run could not be read back: temporary read failure')
        self.assertRegex(got['runs'][1]['why'], f'answered 2xx, yet the run read back otherwise: its headSha is {"f" * 40}')
        self.gh.runs[B]['head_sha'] = self.head
        again = self.approve(paths)
        self.assertEqual(self.outcomes(again), [(A, 'no-longer-held', False), (B, 'no-longer-held', False)])
        self.assertEqual(self.gh.approves, [A, B])

    def test_a_2xx_post_read_back_at_an_earlier_attempt_is_uncertain(self):
        paths = self.inputs(self.inspect())
        self.gh.on_approve = lambda rid: self.gh.runs[rid].update(run_attempt=0)
        got = self.approve(paths)
        self.assertEqual(self.outcomes(got), [(A, 'uncertain', True), (B, 'uncertain', True)])
        self.assertRegex(got['runs'][0]['why'], 'read back otherwise: its attempt is 0, not the 1 assessed')

    def test_a_failed_post_is_reported_and_a_later_approve_sends_it_again(self):
        for fail in ('refused', 'refused-bare'):
            with self.subTest(fail):
                self.setUp()
                paths = self.inputs(self.inspect())
                self.gh.approve_fails = {A: fail}
                got = self.approve(paths)
                self.assertEqual((got['status'], self.outcomes(got)), ('incomplete', [(A, 'failed', True), (B, 'approved', True)]))
                self.assertIn('HTTP 403', got['runs'][0]['why'])
                self.gh.approve_fails = {}
                again = self.approve(paths)
                self.assertEqual((again['status'], self.outcomes(again)), ('approved', [(A, 'approved', True), (B, 'approved', False)]))
                self.assertEqual(self.gh.approves, [A, B, A])

    def test_an_uncertain_post_is_never_sent_again_and_a_cancelled_run_is_no_longer_held(self):
        insp = self.inspect()
        paths = self.inputs(insp)
        self.gh.approve_fails = {A: 'lost-cancelled', B: 'lost'}
        got = self.approve(paths)
        self.assertEqual(self.outcomes(got), [(A, 'no-longer-held', True), (B, 'uncertain', True)])
        again = self.approve(paths)
        self.assertEqual(self.outcomes(again), [(A, 'no-longer-held', False), (B, 'uncertain', False)])
        self.assertIn('not sent again', again['runs'][1]['why'])
        self.gh.runs[B].update(conclusion='cancelled')
        third = self.approve(paths)
        self.assertEqual((third['status'], self.outcomes(third)), ('incomplete', [(A, 'no-longer-held', False), (B, 'no-longer-held', False)]))
        self.assertEqual(self.gh.approves, [A, B])

    def test_a_withheld_run_after_an_unsettled_post_is_never_sent_again(self):
        paths = self.inputs(self.inspect())
        self.gh.approve_fails = {A: 'lost'}
        self.assertEqual(self.outcomes(self.approve(paths)), [(A, 'uncertain', True), (B, 'approved', True)])
        real = ci_approval.run_now

        def unreadable(repo, row, head):
            if row['id'] == A:
                raise facts.Unusable('temporary read failure')
            return real(repo, row, head)
        with mock.patch.object(ci_approval, 'run_now', unreadable):
            got = self.approve(paths)
        self.assertEqual(self.outcomes(got), [(A, 'uncertain', False), (B, 'approved', False)])
        self.assertRegex(got['runs'][0]['why'], 'may have been sent and never settled: not sent again; withheld: .*temporary read failure')
        self.gh.approve_fails = {}
        self.assertEqual(self.outcomes(self.approve(paths)), [(A, 'uncertain', False), (B, 'approved', False)])
        self.assertEqual(self.gh.approves, [A, B])

    def test_a_post_cut_by_a_crash_stays_unsettled_through_a_refused_approve(self):
        paths = self.inputs(self.inspect())
        self.gh.approve_fails = {A: 'lost'}

        def crash(rid):
            raise KeyboardInterrupt
        self.gh.on_approve = crash
        with self.assertRaises(KeyboardInterrupt):
            self.approve(paths)
        self.gh.on_approve, self.gh.approve_fails = None, {}
        got = self.approve(paths, '--withhold', 'no hardware conflicts with approve-ci')
        self.assertEqual(self.outcomes(got), [(A, 'uncertain', False), (B, 'withheld', False)])
        receipts = Path(got['receipts'])
        ci_approval.append(receipts, {'kind': 'outcome', 'run': A, 'attempt': 1, 'outcome': 'withheld', 'sent': False})
        self.assertEqual(ci_approval.last_states(receipts)[(A, 1)], 'uncertain', 'a withheld run sent nothing: it settles no send')
        self.assertEqual(self.outcomes(self.approve(paths)), [(A, 'uncertain', False), (B, 'approved', True)])
        self.assertEqual(self.gh.approves, [A, B])

    def test_a_withheld_approve_reads_an_unsettled_run_back(self):
        paths = self.inputs(self.inspect())
        self.gh.approve_fails = {A: 'lost'}

        def crash(rid):
            raise KeyboardInterrupt
        self.gh.on_approve = crash
        with self.assertRaises(KeyboardInterrupt):
            self.approve(paths)
        self.gh.on_approve, self.gh.approve_fails = None, {}
        self.gh.runs[A].update(conclusion='cancelled')
        got = self.approve(paths, '--withhold', 'no hardware conflicts with approve-ci')
        self.assertEqual(self.outcomes(got), [(A, 'no-longer-held', False), (B, 'withheld', False)])
        self.assertRegex(got['runs'][0]['why'], 'may have been sent and never settled, and the run no longer waits: withheld: the launcher withheld it')
        self.assertEqual(self.outcomes(self.approve(paths)), [(A, 'no-longer-held', False), (B, 'approved', True)])
        self.assertEqual(self.gh.approves, [A, B])

    def lost_send(self):
        """(the approve's inputs, the receipts) once a launch died in A's POST, its send the last line."""
        paths = self.inputs(self.inspect())
        self.gh.approve_fails = {A: 'lost'}
        self.gh.on_approve = mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.approve(paths)
        self.gh.on_approve, self.gh.approve_fails = None, {}
        receipts = ci_approval.receipts_path(REPO, PR)
        self.assertEqual(json.loads(receipts.read_bytes().splitlines()[-1])['kind'], 'send')
        return paths, receipts

    def cut_append(self, receipts, record, keep):
        """An append of `record` that died with its line on disk but for what `keep`, a slice, leaves out."""
        size = receipts.stat().st_size
        with mock.patch.object(ci_approval.os, 'fsync', side_effect=OSError('No space left on device')), self.assertRaises(OSError):
            ci_approval.append(receipts, record)
        data = receipts.read_bytes()
        receipts.write_bytes(data[:size] + data[size:][keep])

    def test_an_unterminated_receipts_tail_after_a_send_never_sends_it_again(self):
        """An outcome cut short is dropped; the send itself, whole but for its newline, is kept."""
        outcome = {'attempt': 1, 'kind': 'outcome', 'outcome': 'approved', 'run': A}
        for name, tear in (('cut outcome', lambda receipts: self.cut_append(receipts, outcome, slice(28))),
                           ('whole outcome, not yet stored', lambda receipts: self.cut_append(receipts, outcome, slice(None))),
                           ('send', lambda receipts: receipts.write_bytes(receipts.read_bytes()[:-1]))):
            with self.subTest(name):
                self.setUp()
                paths, receipts = self.lost_send()
                intact = receipts.read_bytes()
                tear(receipts)
                self.assertNotEqual(receipts.read_bytes(), intact)
                self.assertEqual(self.reported(self.report()['runs']), [(A, 'uncertain'), (B, 'not-processed')])
                self.assertEqual(self.reported(self.report({'error': 'x'})['runs']), [(A, 'uncertain'), (B, 'withheld')])
                self.assertEqual(self.outcomes(self.approve(paths)), [(A, 'uncertain', False), (B, 'approved', True)])
                self.assertEqual(self.gh.approves, [A, B])
                after = receipts.read_bytes()
                self.assertTrue(after.startswith(intact), 'every record before the tail is kept')
                self.assertEqual([json.loads(line)['kind'] for line in after[len(intact):].splitlines()],
                                 ['approve', 'outcome', 'send', 'outcome'])

    def test_a_cut_approve_or_send_was_never_acted_on(self):
        for kind, result in (('approve', 'not-approved'), ('send', 'approve')):
            for name, keep in (('its first byte', slice(1)), ('all but its closing brace and newline', slice(-2)), ('whole', slice(None))):
                with self.subTest(kind, kept=name):
                    self.setUp()
                    insp = self.inspect()
                    receipts, record = ci_approval.receipts_path(REPO, PR), self.read_approve(insp)
                    receipts.touch()
                    if kind == 'send':
                        ci_approval.append(receipts, record)
                        record = {'kind': 'send', 'run': A, 'attempt': 1}
                    self.cut_append(receipts, record, keep)
                    got = self.report()
                    self.assertEqual((got['result'], self.reported(got['runs'])), (result, [(A, 'not-processed'), (B, 'not-processed')]))
                    self.assertEqual(self.outcomes(self.approve(self.inputs(insp))), [(A, 'approved', True), (B, 'approved', True)])
                    self.assertEqual(self.gh.approves, [A, B])
                    self.assertEqual(self.report()['result'], 'approve')

    def test_a_last_send_damaged_by_hand_is_refused_never_sent_again(self):
        paths, receipts = self.lost_send()
        intact = receipts.read_bytes()
        for name, data in (('a stray comma', intact[:-2] + b',}'), ('cut by hand', intact[:-2])):
            receipts.write_bytes(data)
            for reader in (lambda: self.approve(paths), self.report):
                with self.subTest(name), self.assertRaisesRegex(facts.Unusable, 'line 2 unreadable: settle it by hand'):
                    reader()
            self.assertEqual((self.gh.approves, receipts.read_bytes()), ([A], data), name)

    def test_receipts_saved_with_other_line_ends_keep_every_record(self):
        for end, cut in ((b'\r\n', False), (b'\r\n', True), (b'\r', False), (b'\r', True)):
            with self.subTest(end=end, cut=cut):
                self.setUp()
                paths, receipts = self.lost_send()
                edited = receipts.read_bytes().replace(b'\n', end)
                receipts.write_bytes(edited)
                if cut:
                    self.cut_append(receipts, {'kind': 'outcome', 'run': A, 'attempt': 1, 'outcome': 'approved'}, slice(9))
                self.assertEqual(self.outcomes(self.approve(paths)), [(A, 'uncertain', False), (B, 'approved', True)])
                self.assertEqual(self.gh.approves, [A, B])
                self.assertTrue(receipts.read_bytes().startswith(edited))

    def test_any_other_unreadable_receipts_line_stops_approve_and_both_reports(self):
        insp = self.inspect()
        paths, receipts = self.inputs(insp), ci_approval.receipts_path(REPO, PR)
        ci_approval.append(receipts, self.read_approve(insp))
        whole = receipts.read_bytes()
        for name, data, line in (('ends in a newline', whole + b'{"kind": "send\n', 2), ('not last', b'{"kind": "send\n' + whole, 1),
                                 ('not UTF-8', whole + b'\xff\n', 2)):
            receipts.write_bytes(data)
            for reader in (lambda: self.approve(paths), self.report, lambda: self.report({'error': 'x'})):
                with self.subTest(name), self.assertRaisesRegex(facts.Unusable, f'line {line} unreadable: settle it by hand'):
                    reader()
            self.assertEqual((self.gh.approves, receipts.read_bytes()), ([], data), name)

    def test_receipts_are_appended_across_attempts(self):
        insp = self.inspect()
        paths = self.inputs(insp)
        self.gh.approve_fails = {A: 'refused'}
        first = Path(self.approve(paths)['receipts']).read_text()
        self.gh.approve_fails = {}
        text = Path(self.approve(paths)['receipts']).read_text()
        self.assertTrue(text.startswith(first), 'an approve appends, never rewrites')
        records = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([(r['kind'], r.get('run'), r.get('outcome')) for r in records], [
            ('approve', None, None), ('send', A, None), ('outcome', A, 'failed'), ('send', B, None), ('outcome', B, 'approved'),
            ('approve', None, None), ('send', A, None), ('outcome', A, 'approved'), ('outcome', B, 'approved')])
        self.assertEqual((records[-1]['sent'], records[-1]['why']), (False, 'settled by an earlier approve'),
                         'each approve records every run, so its record and the outcomes after it are the whole report')
        grant = json.loads(paths[1].read_text())
        for r in (records[0], records[5]):
            self.assertEqual((r['grant'], r['assessment']['verdict'], r['inspection']), (grant, 'safe', insp['digest']))


    def test_report_reads_the_last_approve_of_the_head_and_its_refusal(self):
        got = self.report()
        self.assertEqual((got['result'], got['runs'], got['receipts']), ('not-inspected', [], None))
        paths = self.inputs(self.inspect())
        self.gh.approve_fails = {A: 'refused'}
        self.approve(paths)
        got = self.report()
        self.assertEqual((got['result'], got['earlier']), ('approve', []))
        self.assertEqual([(r['id'], r['name'], r['outcome'], r['sent']) for r in got['runs']],
                         [(A, 'build', 'failed', True), (B, 'pre-commit', 'approved', True)], 'a partial batch reads as it ended')
        self.assertIn('HTTP 403', got['runs'][0]['why'])
        refused = self.approve(paths, '--withhold', 'boards conflict with approve-ci')
        got = self.report()
        self.assertEqual((got['result'], got['refused']), ('approve', refused['refused']))
        self.assertEqual(self.reported(got['runs']), [(A, 'withheld'), (B, 'approved')], 'only the last approve of the head')
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(ci_approval, 'collect', return_value={'status': 'reported'}):
            self.assertEqual(ci_approval.main([]), 0)

    def test_report_of_a_handed_in_held_none_or_error_lists_earlier_approves_apart(self):
        insp = self.inspect()
        self.approve(self.inputs(insp))
        got = self.report({'status': 'none', 'repo': REPO, 'pr': PR, 'head': self.head, 'held': []})
        self.assertEqual((got['result'], got['runs']), ('none', []), 'an earlier approve is not this launch\'s')
        self.assertEqual([(e['inspection'], self.reported(e['runs'])) for e in got['earlier']],
                         [(insp['digest'], [(A, 'approved'), (B, 'approved')])])
        error = 'the PR head moved to ' + 'f' * 40
        got = self.report({'error': error})
        self.assertEqual((got['result'], got['error'], self.reported(got['runs'])), ('error', error, [(A, 'withheld'), (B, 'withheld')]),
                         'an earlier approve\'s outcomes stay in `earlier`, never this launch\'s runs')
        self.assertEqual({r['why'] for r in got['runs']}, {error})
        self.assertEqual([self.reported(e['runs']) for e in got['earlier']], [[(A, 'approved'), (B, 'approved')]])
        for bad in ({'status': 'held', 'held': [{'id': A}]}, {'status': 'none', 'head': 'f' * 40, 'held': []}, {'error': ' '}):
            with self.subTest(bad), self.assertRaisesRegex(facts.Unusable, 'neither an {"error"} nor `held: \\[\\]`'):
                self.report(bad)

    def test_report_reads_an_unsettled_send_as_uncertain_whatever_follows(self):
        paths = self.inputs(self.inspect())
        self.gh.approve_fails = {A: 'lost'}

        def crash(rid):
            raise KeyboardInterrupt
        self.gh.on_approve = crash
        with self.assertRaises(KeyboardInterrupt):
            self.approve(paths)
        got = self.report()
        self.assertEqual((got['coverage'], [(r['id'], r['outcome'], r.get('sent')) for r in got['runs']]),
                         ('incomplete', [(A, 'uncertain', None), (B, 'not-processed', False)]),
                         'a batch cut after its first POST: the send, no outcome, and the run it never reached')
        self.assertNotIn('sent', got['runs'][0], 'the receipts hold the send intent, not whether the POST went out')
        self.assertRegex(got['runs'][0]['why'], 'may have been sent')
        error = 'gh: Bad Gateway (HTTP 502)'
        got = self.report({'error': error})
        self.assertEqual(self.reported(got['runs']), [(A, 'uncertain'), (B, 'withheld')])
        self.assertEqual(got['runs'][1]['why'], error)
        self.assertEqual(self.report({'status': 'none', 'repo': REPO, 'pr': PR, 'head': self.head, 'held': []})['runs'][0]['outcome'],
                         'uncertain', 'held: [] settles no earlier send')
        self.gh.on_approve, self.gh.approve_fails = None, {}
        receipts = Path(self.approve(paths, '--withhold', 'boards conflict with approve-ci')['receipts'])
        ci_approval.append(receipts, {'kind': 'outcome', 'run': A, 'attempt': 1, 'outcome': 'withheld', 'sent': False, 'why': 'x'})
        got = self.report()
        self.assertEqual(self.reported(got['runs']), [(A, 'uncertain'), (B, 'withheld')])
        self.assertRegex(got['runs'][0]['why'], 'may have been sent and never settled; the receipts read withheld: x')

    def read_approve(self, insp):
        """The approve record an approve that read `insp`, the current inspection, appends before its runs'."""
        written = json.loads(ci_approval.inspection_path(REPO, PR, self.head).read_text())['id']
        return {'kind': 'approve', 'head': self.head, 'inspection': insp['digest'], 'inspected': written}

    def test_report_lists_the_runs_a_stopped_approve_never_reached(self):
        insp = self.inspect()
        paths = self.inputs(insp)
        receipts = ci_approval.receipts_path(REPO, PR)
        ci_approval.append(receipts, self.read_approve(insp))
        ci_approval.append(receipts, {'kind': 'outcome', 'run': A, 'attempt': 1, 'outcome': 'failed', 'sent': True, 'why': 'x'})
        got = self.report()
        self.assertEqual((got['result'], got['coverage'], self.outcomes(got)),
                         ('approve', 'incomplete', [(A, 'failed', True), (B, 'not-processed', False)]))
        self.assertEqual(got['runs'][1]['why'], 'the approve stopped before reaching it')
        self.assertNotIn('coverage', self.report({'error': 'x'}), 'an error lists every inspected run itself')
        self.approve(paths)
        self.assertNotIn('coverage', self.report(), 'an approve that recorded every run is complete')
        ci_approval.append(receipts, self.read_approve(insp))
        got = self.report()
        self.assertEqual((got['coverage'], self.reported(got['runs'])), ('incomplete', [(A, 'approved'), (B, 'approved')]))
        self.assertEqual(got['runs'][0]['why'], 'settled by an earlier approve')
        ci_approval.inspection_path(REPO, PR, self.head).unlink()
        got = self.report()
        self.assertEqual((got['coverage'], got['runs']), ('unknown', []), 'the inspection the approve read is gone')

    def assertNotApproved(self, got, runs, earlier):
        """`runs`: (id, outcome) of each inspected run; `earlier`: the outcomes of each earlier approve, apart."""
        self.assertEqual((got['result'], self.reported(got['runs'])), ('not-approved', runs))
        self.assertNotIn('coverage', got)
        for r in got['runs']:
            if r['outcome'] == 'not-processed':
                self.assertEqual((r['sent'], r['why']), (False, 'no approve was recorded after the inspection'))
        self.assertEqual([self.reported(e['runs']) for e in got['earlier']], earlier)

    def test_report_of_an_inspection_no_approve_recorded_reads_not_approved(self):
        self.inspect()
        self.assertNotApproved(self.report(), [(A, 'not-processed'), (B, 'not-processed')], [])
        self.assertFalse(ci_approval.receipts_path(REPO, PR).exists(), 'the approve ended before recording anything')
        self.assertEqual(self.report({'error': 'x'})['result'], 'error', "a handed-in step result is this launch's")

    def test_report_of_an_inspection_newer_than_the_only_approve_reads_not_approved(self):
        first = self.inspect()
        self.gh.approve_fails = {A: 'refused'}
        self.approve(self.inputs(first))
        self.assertEqual(self.report()['result'], 'approve')
        again = self.inspect()
        self.assertEqual([r['id'] for r in again['held']], [A], 'the approved run no longer waits')
        self.assertNotApproved(self.report(), [(A, 'not-processed')], [[(A, 'failed'), (B, 'approved')]])

    def test_report_of_the_same_inspection_written_again_after_a_withheld_batch_reads_not_approved(self):
        first = self.inspect()
        paths = self.inputs(first)
        self.approve(paths, '--withhold', 'boards conflict with approve-ci')
        self.assertEqual(self.reported(self.report()['runs']), [(A, 'withheld'), (B, 'withheld')])
        self.assertEqual(self.inspect()['digest'], first['digest'], 'the same facts: only the write is new')
        self.assertNotApproved(self.report(), [(A, 'not-processed'), (B, 'not-processed')], [[(A, 'withheld'), (B, 'withheld')]])
        self.approve(paths)
        got = self.report()
        self.assertEqual((got['result'], self.reported(got['runs']), got['earlier']), ('approve', [(A, 'approved'), (B, 'approved')], []))


if __name__ == '__main__':
    unittest.main()
