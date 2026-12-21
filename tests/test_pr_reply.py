"""Tests for pr-reply's reply.py against a fake GitHub behind the gh calls."""
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors, remotes_checkout  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'pr-reply' / 'scripts' / 'reply.py'
spec = importlib.util.spec_from_file_location('pr_reply', SCRIPT)
reply = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reply)

REPO, PR, ME = 'o/r', 7, 'hathach'
# A gh stand-in that echoes stdin and appends UTF-8 text: a real process, so the pipe decoding is the script's own.
ECHO = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read() + ' ✓ 修复'.encode())"
STRAY = "import sys; sys.stdout.buffer.write(b'ok \\xff'); sys.stderr.buffer.write(b'err \\xfe'); sys.exit(1)"
GH = reply.gh  # the real one: ReplyCase patches it


def setUpModule():
    guard_survivors(__name__)


class FakeGitHub:
    """Review and issue comments on one PR, threads over the review comments,
    and a log of every mutation the script performed."""

    def __init__(self):
        self.review = {}   # id -> comment
        self.issue = {}    # id -> comment
        self.reviews = {}  # id -> review
        self.down = set()  # collection paths answering 404, as gh reports a failed GET
        self.threads = {}  # thread node id -> {ids: [...], resolved: bool}
        self.next_id = 900
        self.mutations = []
        self.calls = []
        self.reads = lambda out: out  # a response's JSON text as gh returns it
        self.author = 'contributor'

    def review_comment(self, cid, body='bot says', login='bot', thread=None, parent=None, association=None, type='User'):
        self.review[cid] = {'id': cid, 'body': body, 'user': {'login': login, 'type': type}, 'in_reply_to_id': parent,
                            'author_association': association,
                            'pull_request_url': f'https://api.github.com/repos/{REPO}/pulls/{PR}',
                            'html_url': f'https://github.com/{REPO}/pull/{PR}#discussion_r{cid}'}
        t = thread or f'T{cid}'
        self.threads.setdefault(t, {'ids': [], 'resolved': False})['ids'].append(cid)

    def add_review(self, rid, body='bot review body', login='bot', state='COMMENTED'):
        self.reviews[rid] = {'id': rid, 'body': body, 'user': {'login': login}, 'state': state,
                             'html_url': f'https://github.com/{REPO}/pull/{PR}#pullrequestreview-{rid}'}

    def issue_comment(self, cid, body='bot summary', login='bot'):
        self.issue[cid] = {'id': cid, 'body': body, 'user': {'login': login},
                           'issue_url': f'https://api.github.com/repos/{REPO}/issues/{PR}',
                           'html_url': f'https://github.com/{REPO}/pull/{PR}#issuecomment-{cid}'}

    def gh(self, args, stdin=None):
        self.calls.append(args)
        if args[:2] == ['api', 'graphql']:
            return self.graphql(args)
        if args[0] != 'api':
            return 1, '', 'unexpected gh call'
        method, path = args[2], args[3]
        body = json.loads(stdin) if stdin else None
        try:
            return 0, self.reads(json.dumps(self.rest(method, path, body, '--paginate' in args))), ''
        except KeyError:
            return 1, '', f'gh: Not Found (HTTP 404)\n{path}'

    def rest(self, method, path, body, paginate):
        path = path.split('?')[0]
        if path in self.down:
            raise KeyError(path)
        pages = (lambda xs: [list(xs)]) if paginate else (lambda xs: list(xs))
        if path == 'user':
            return {'login': ME}
        if path == f'repos/{REPO}/pulls/{PR}' and method == 'GET':
            return {'number': PR, 'user': {'login': self.author}}
        m = re.fullmatch(rf'repos/{REPO}/pulls/{PR}/comments', path)
        if m and method == 'GET':
            return pages(self.review.values())
        m = re.fullmatch(rf'repos/{REPO}/issues/{PR}/comments', path)
        if m and method == 'GET':
            return pages(self.issue.values())
        if m and method == 'POST':
            self.mutations.append(('post-issue', body['body']))
            cid = self.next_id = self.next_id + 1
            self.issue_comment(cid, body['body'], ME)
            return self.issue[cid]
        m = re.fullmatch(rf'repos/{REPO}/pulls/{PR}/reviews', path)
        if m and method == 'GET':
            return pages(self.reviews.values())
        m = re.fullmatch(rf'repos/{REPO}/pulls/{PR}/comments/(\d+)/replies', path)
        if m and method == 'POST':
            parent = int(m.group(1))
            if parent not in self.review:
                raise KeyError(parent)
            self.mutations.append(('post-reply', parent, body['body']))
            cid = self.next_id = self.next_id + 1
            thread = next(t for t, v in self.threads.items() if parent in v['ids'])
            # GitHub files a reply to a reply under the thread's first comment.
            self.review_comment(cid, body['body'], ME, thread=thread, parent=self.review[parent]['in_reply_to_id'] or parent)
            return self.review[cid]
        m = re.fullmatch(rf'repos/{REPO}/(pulls|issues)/comments/(\d+)', path)
        pool = m and (self.review if m.group(1) == 'pulls' else self.issue)
        if m and method == 'GET':
            return pool[int(m.group(2))]
        if m and method == 'PATCH':
            self.mutations.append(('edit', int(m.group(2)), body['body']))
            pool[int(m.group(2))]['body'] = body['body']
            return pool[int(m.group(2))]
        m = re.fullmatch(rf'repos/{REPO}/pulls/{PR}/reviews/(\d+)', path)
        if m and method == 'GET':
            return self.reviews[int(m.group(1))]
        self.mutations.append(('unexpected', method, path))
        raise KeyError(path)

    def graphql(self, args):
        q = next(a for a in args if a.startswith('query='))
        if q.startswith('query=mutation'):
            tid = next(a for a in args if a.startswith('id=')).split('=', 1)[1]
            self.mutations.append(('resolve', tid))
            self.threads[tid]['resolved'] = True
            return 0, json.dumps({'data': {'resolveReviewThread': {'thread': {'isResolved': True}}}}), ''
        first = int(re.search(r'comments\(first:(\d+)\)', q).group(1))
        nodes = [{'id': t, 'isResolved': v['resolved'], 'comments': {'nodes': [{'databaseId': i} for i in v['ids'][:first]]}}
                 for t, v in self.threads.items()]
        return 0, json.dumps({'data': {'repository': {'pullRequest': {'reviewThreads': {
            'pageInfo': {'hasNextPage': False, 'endCursor': None}, 'nodes': nodes}}}}}), ''


class ReplyCase(unittest.TestCase):
    """The fake GitHub and reply.py's entry point; no tests of its own."""

    def setUp(self):
        self.gh = FakeGitHub()
        patcher = mock.patch.object(reply, 'gh', self.gh.gh)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def json_file(self, obj):
        fd, path = tempfile.mkstemp(suffix='.json', dir=self.tmp)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False)  # raw UTF-8, as a model's file tool writes it
        return path

    def main(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = reply.main(['--pr', str(PR), '--repo', REPO, *args])
        lines = out.getvalue().strip().splitlines()
        return rc, json.loads(lines[-1]) if lines else None

    def receipts(self, out):
        """The printed receipts, with the nulls the script leaves out put back as pr-babysit does."""
        if not out or 'error' in out:
            return None
        for r in out['receipts']:
            self.assertNotIn(None, (r.get('resolved', False), r.get('error', '')), 'a null resolved or error is printed')
        return [{'resolved': None, 'error': None, **r} for r in out['receipts']]

    def run_script(self, replies, raw=False):
        path = self.json_file({'replies': replies if raw else [{'digest': reply.fnv1a(r['body']), **r} if isinstance(r.get('body'), str) else r
                                                               for r in replies]})
        rc, out = self.main('--manifest', path)
        return rc, self.receipts(out) or []

    def reuse(self, *items):
        rc, out = self.main('--reuse', self.json_file({'reuses': list(items)}))
        return rc, self.receipts(out)

    def edit(self, *items):
        rc, out = self.main('--edit', self.json_file({'edits': [{'digest': reply.fnv1a(i['body']), **i} for i in items]}))
        return rc, self.receipts(out)


class ReplyTest(ReplyCase):
    def test_review_reply_is_posted_read_back_and_resolved(self):
        self.gh.review_comment(10)
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'not so: see line 3'}])
        self.assertEqual(rc, 0)
        self.assertEqual(receipts, [{'commentId': 10, 'kind': 'review', 'replyId': 901, 'digest': reply.fnv1a('not so: see line 3'),
                                     'sent': True, 'posted': True, 'verified': True, 'resolved': True, 'error': None}])
        self.assertEqual(self.gh.mutations, [('post-reply', 10, 'not so: see line 3'), ('resolve', 'T10')])
        self.assertTrue(self.gh.threads['T10']['resolved'])

    def test_identical_existing_reply_is_reused_not_reposted(self):
        self.gh.review_comment(10)
        self.gh.review_comment(55, 'already said', ME, thread='T10', parent=10)
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'already said'}])
        self.assertEqual(rc, 0)
        self.assertEqual(receipts[0]['replyId'], 55)
        self.assertFalse(receipts[0]['posted'])
        self.assertEqual(self.gh.mutations, [('resolve', 'T10')])

    def test_read_back_mismatch_leaves_thread_open(self):
        self.gh.review_comment(10)
        real_post = self.gh.rest

        def mangling(method, path, body, paginate):
            if method == 'POST' and body:
                body = {'body': '@/tmp/body.txt'}  # what a wrong flag would have sent
            return real_post(method, path, body, paginate)
        self.gh.rest = mangling
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'the intended text'}])
        self.assertEqual(rc, 1)
        r = receipts[0]
        self.assertEqual((r['replyId'], r['posted'], r['verified'], r['resolved']), (901, True, False, None))
        self.assertIn('body', r['error'])
        self.assertFalse(self.gh.threads['T10']['resolved'])
        self.assertNotIn(('resolve', 'T10'), self.gh.mutations)

    def test_issue_comment_gets_quote_line_and_no_resolve(self):
        self.gh.issue_comment(20)
        rc, receipts = self.run_script([{'commentId': 20, 'body': 'seven points answered'}])
        self.assertEqual(rc, 0)
        r = receipts[0]
        self.assertEqual((r['kind'], r['verified'], r['resolved']), ('issue', True, None))
        self.assertEqual(self.gh.mutations, [('post-issue', f'> https://github.com/{REPO}/pull/{PR}#issuecomment-20\n\nseven points answered')])

    def test_unknown_comment_posts_nothing(self):
        rc, receipts = self.run_script([{'commentId': 99, 'body': 'x'}])
        self.assertEqual(rc, 1)
        self.assertEqual((receipts[0]['kind'], receipts[0]['sent'], receipts[0]['error']),
                         ('none', False, f'comment 99 is not on PR #{PR}'))
        self.assertEqual(self.gh.mutations, [])

    def test_failed_lookup_is_not_none(self):
        # The reviews listing failing stops a manifest outright (the pending-review check); the issue comments' is per entry.
        self.gh.down.add(f'repos/{REPO}/issues/{PR}/comments')
        rc, receipts = self.run_script([{'commentId': 99, 'body': 'x'}])
        self.assertEqual(rc, 1)
        self.assertEqual((receipts[0]['kind'], receipts[0]['sent']), (None, False))
        self.assertIn('404', receipts[0]['error'])
        self.assertEqual(self.gh.mutations, [])

    def test_review_body_reply_is_an_issue_comment_quoting_the_review(self):
        self.gh.add_review(30, 'Actionable comments posted: 1\n\nOutside the diff: x')
        body = 'Fixed in abc1234.\n\n- a.c:3: x'
        rc, receipts = self.run_script([{'commentId': 30, 'body': body}])
        self.assertEqual(rc, 0)
        r = receipts[0]
        self.assertEqual((r['kind'], r['replyId'], r['posted'], r['verified'], r['resolved']), ('review-body', 901, True, True, None))
        quoted = f'> https://github.com/{REPO}/pull/{PR}#pullrequestreview-30\n\n{body}'
        self.assertEqual(self.gh.mutations, [('post-issue', quoted)])
        rc, receipts = self.run_script([{'commentId': 30, 'body': body}])
        self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['posted']), (0, 901, False), 'the retry reuses the reply')
        self.assertEqual(len(self.gh.mutations), 1)

    def test_a_listing_of_another_shape_posts_nothing(self):
        # a malformed listing must not read as one without our reply, which would post it again
        body = 'Fixed in abc1234.'
        self.gh.add_review(10)
        self.gh.issue_comment(800, f'> https://github.com/{REPO}/pull/{PR}#pullrequestreview-10\n\n{body}', ME)
        real = self.gh.rest
        for shape in ({}, [{}], [[], {}], [], [[7]]):
            with self.subTest(shape=shape):
                self.gh.rest = lambda method, path, b, paginate: (
                    shape if paginate and path.split('?')[0] == f'repos/{REPO}/issues/{PR}/comments' else real(method, path, b, paginate))
                rc, receipts = self.run_script([{'commentId': 10, 'body': body}])
                self.assertEqual((rc, receipts[0]['sent'], receipts[0]['posted'], receipts[0]['verified']), (1, False, False, False))
                self.assertIn('unusable response', receipts[0]['error'])
                self.assertEqual(self.gh.mutations, [])
        self.gh.rest = real
        rc, receipts = self.run_script([{'commentId': 10, 'body': body}])
        self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['posted']), (0, 800, False), 'read whole, the reply is found')

    def test_quoted_reply_of_the_same_kind_in_other_words_is_left_to_a_human(self):
        self.gh.add_review(30)
        quote = f'> https://github.com/{REPO}/pull/{PR}#pullrequestreview-30\n\n'
        self.gh.issue_comment(60, quote + 'Not applying this: the old wording.', ME)
        rc, receipts = self.run_script([{'commentId': 30, 'body': 'Not applying this: a fresh draft.'}])
        self.assertEqual(rc, 1)
        r = receipts[0]
        self.assertEqual((r['replyId'], r['sent'], r['posted'], r['verified']), (60, False, False, False))
        self.assertIn('reconcile', r['error'])
        self.assertEqual(self.gh.mutations, [])

    def test_identical_quoted_reply_wins_over_a_reworded_one(self):
        self.gh.issue_comment(20)
        quote = f'> https://github.com/{REPO}/pull/{PR}#issuecomment-20\n\n'
        self.gh.issue_comment(60, quote + 'Not so: an older draft.', ME)
        self.gh.issue_comment(61, quote + 'Not so: see line 3.', ME)
        rc, receipts = self.run_script([{'commentId': 20, 'body': 'Not so: see line 3.'}])
        self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['posted'], receipts[0]['verified']), (0, 61, False, True))

    def test_a_second_answer_posts_a_fix_note_beside_a_refutation(self):
        self.gh.add_review(30)
        quote = f'> https://github.com/{REPO}/pull/{PR}#pullrequestreview-30\n\n'
        self.gh.issue_comment(60, quote + 'Fixed in abc1234.\n\n- a.c:3: x', ME)
        rc, receipts = self.run_script([{'commentId': 30, 'body': 'Not applying the second point: y.', 'secondAnswer': True}])
        self.assertEqual((rc, receipts[0]['posted']), (0, True))
        self.gh.issue_comment(20)
        quote = f'> https://github.com/{REPO}/pull/{PR}#issuecomment-20\n\n'
        self.gh.issue_comment(61, quote + 'Not applying the first point: y.', ME)
        rc, receipts = self.run_script([{'commentId': 20, 'body': 'Fixed in def5678.', 'secondAnswer': True}])
        self.assertEqual((rc, receipts[0]['posted']), (0, True))

    def test_without_second_answer_any_reply_of_ours_holds(self):
        # A caller that lost its state: a fix note, or an inline reply in other words, is ours already.
        self.gh.add_review(30)
        self.gh.issue_comment(60, f'> https://github.com/{REPO}/pull/{PR}#pullrequestreview-30\n\nFixed in abc1234.', ME)
        self.gh.review_comment(10)
        self.gh.review_comment(55, 'Fixed in abc1234.', ME, thread='T10', parent=10)
        rc, receipts = self.run_script([{'commentId': 30, 'body': 'Not applying this: y.'}, {'commentId': 10, 'body': 'Not so: see line 3.'}])
        self.assertEqual(rc, 1)
        self.assertEqual([(r['replyId'], r['sent'], r['verified']) for r in receipts], [(60, False, False), (55, False, False)])
        self.assertTrue(all('reconcile' in r['error'] for r in receipts))
        self.assertEqual(self.gh.mutations, [])

    def test_other_quotes_and_second_inline_answers_are_not_reused(self):
        self.gh.add_review(3)
        self.gh.issue_comment(60, f'> https://github.com/{REPO}/pull/{PR}#pullrequestreview-30\n\nNot so.', ME)
        self.gh.issue_comment(61, f'> https://github.com/{REPO}/pull/{PR}#pullrequestreview-3\n\nNot so.', 'someone')
        self.gh.review_comment(10)
        self.gh.review_comment(55, 'said differently', ME, thread='T10', parent=10)
        self.gh.review_comment(56, 'said by someone', 'someone', thread='T10', parent=10)
        rc, receipts = self.run_script([{'commentId': 3, 'body': 'Not so either.'}, {'commentId': 10, 'body': 'said again', 'secondAnswer': True}])
        self.assertEqual(rc, 0)
        self.assertEqual([r['posted'] for r in receipts], [True, True])

    def test_an_id_in_two_spaces_is_refused(self):
        self.gh.review_comment(40)
        self.gh.add_review(40)
        rc, receipts = self.run_script([{'commentId': 40, 'body': 'x'}])
        self.assertEqual(rc, 1)
        self.assertEqual(receipts[0]['kind'], None)
        self.assertIn('ambiguous', receipts[0]['error'])
        self.assertEqual(self.gh.mutations, [])

    def test_one_failure_does_not_stop_the_others(self):
        self.gh.review_comment(10)
        rc, receipts = self.run_script([{'commentId': 99, 'body': 'x'}, {'commentId': 10, 'body': 'ok'}])
        self.assertEqual(rc, 1)
        self.assertEqual([r['verified'] for r in receipts], [False, True])

    def refusing(self, refused):
        """A gh that answers each call refused(args) picks with a rate-limit refusal, logging every call."""
        real = self.gh.gh

        def gh(args, stdin=None):
            if refused(args):
                self.gh.calls.append(args)
                return 1, '', 'gh: You have exceeded a secondary rate limit. (HTTP 403)'
            return real(args, stdin)
        return mock.patch.object(reply, 'gh', gh)

    def test_a_rate_limit_ends_the_batch_with_no_further_call(self):
        self.gh.review_comment(10)
        self.gh.review_comment(11)
        self.gh.issue_comment(20)
        with self.refusing(lambda args: args[:3] == ['api', '-X', 'POST']):
            rc, receipts = self.run_script([{'commentId': 10, 'body': 'a'}, {'commentId': 11, 'body': 'b'}, {'commentId': 20, 'body': 'c'}])
        self.assertEqual(rc, 1)
        self.assertEqual(self.gh.calls[-1][:3], ['api', '-X', 'POST'], 'no call after the refusal')
        self.assertEqual(sum(a[:3] == ['api', '-X', 'POST'] for a in self.gh.calls), 1)
        self.assertEqual((receipts[0]['sent'], receipts[0]['posted'], receipts[0]['replyId']), (True, False, None))
        self.assertIn('rate limit', receipts[0]['error'])
        for r, cid, body in zip(receipts[1:], (11, 20), 'bc'):
            self.assertEqual(r, {'commentId': cid, 'kind': None, 'replyId': None, 'digest': reply.fnv1a(body), 'sent': False, 'posted': False,
                                 'verified': False, 'resolved': None, 'error': 'not tried: GitHub refused an earlier call in this batch for a rate limit'})
        self.assertEqual(self.gh.mutations, [])

    def test_a_refused_post_keeps_githubs_message_beside_ghs(self):
        # #321: gh prints the bare status on stderr and GitHub's reason only in the body on stdout.
        self.gh.review_comment(10)
        real = self.gh.gh
        answer = {'message': 'Validation Failed', 'errors': [{'resource': 'PullRequestReviewComment', 'code': 'custom',
                                                               'message': 'user_id can only have one pending review per pull request'}],
                  'documentation_url': 'https://docs.github.com/rest', 'status': '422'}

        def gh(args, stdin=None):
            if args[:3] == ['api', '-X', 'POST']:
                return 1, json.dumps(answer), 'gh: Validation Failed (HTTP 422)\n'
            return real(args, stdin)
        with mock.patch.object(reply, 'gh', gh):
            rc, receipts = self.run_script([{'commentId': 10, 'body': 'a'}])
        self.assertEqual(rc, 1)
        error = receipts[0]['error']
        self.assertTrue(error.startswith('gh: Validation Failed (HTTP 422): Validation Failed; [{'), error)
        self.assertIn('one pending review per pull request', error)
        answer['errors'] = [{'message': 'x' * 2000}]
        with mock.patch.object(reply, 'gh', gh):
            _, receipts = self.run_script([{'commentId': 10, 'body': 'a'}])
        self.assertEqual(len(receipts[0]['error']), len('gh: Validation Failed (HTTP 422): ') + reply.BODY_MAX)
        self.assertTrue(receipts[0]['error'].endswith('…'))
        self.assertEqual(reply.failure('', 'gh: Not Found (HTTP 404)\n'), 'gh: Not Found (HTTP 404)')
        self.assertEqual(reply.failure('plain words\n', ''), 'plain words', 'with nothing on stderr, stdout is the diagnostic')

    def test_a_pending_review_of_ours_stops_a_manifest_before_anything_is_posted(self):
        self.gh.review_comment(10)
        self.gh.add_review(77, body='', login=ME, state='PENDING')
        rc, out = self.main('--manifest', self.json_file({'replies': [{'commentId': 10, 'body': 'a', 'digest': reply.fnv1a('a')}]}))
        self.assertEqual(rc, 2)
        self.assertTrue(out['error'].startswith(f'pending review 77 of {ME} on PR #{PR} blocks replies: '), out)
        self.assertEqual(out['pendingReview'], {'id': 77, 'login': ME}, 'pr-babysit reads the member, not the text')
        self.assertEqual(self.gh.mutations, [], 'nothing posted, and the review is neither submitted nor deleted')
        # Settling on a reply already there posts nothing, so the pending review does not stop it.
        self.gh.review_comment(11, 'ok', ME, thread='T10', parent=10)
        rc, receipts = self.reuse({'commentId': 10, 'replyId': 11, 'bodyDigest': reply.fnv1a('ok'), 'originalDigest': reply.original_digest(self.gh.review[10])})
        self.assertEqual((rc, receipts[0]['verified']), (0, True))

    def test_a_failed_pending_review_check_posts_nothing(self):
        # The next listing could hold our pending review: a failed check is never read as none.
        self.gh.review_comment(10)
        self.gh.add_review(77, body='', login=ME, state='PENDING')
        real = self.gh.gh
        answers = iter([(1, '', 'gh: Service Unavailable (HTTP 503)'), (1, '', 'gh: API rate limit exceeded for user ID 1 (HTTP 403)')])

        def gh(args, stdin=None):
            if args[:4] == ['api', '-X', 'GET', f'repos/{REPO}/pulls/{PR}/reviews?per_page=100']:
                self.gh.calls.append(args)
                return next(answers)
            return real(args, stdin)
        for said in ('HTTP 503', 'rate limit'):
            with mock.patch.object(reply, 'gh', gh):
                rc, out = self.main('--manifest', self.json_file({'replies': [{'commentId': 10, 'body': 'a', 'digest': reply.fnv1a('a')}]}))
            self.assertEqual(rc, 2)
            self.assertTrue(out['error'].startswith(f'the reviews on PR #{PR} could not be listed to check for a pending review of ours: '), out)
            self.assertIn(said, out['error'])
            self.assertEqual(self.gh.mutations, [])
            self.assertFalse(any(a[:3] == ['api', '-X', 'POST'] for a in self.gh.calls), 'no POST attempted')

    def test_another_accounts_pending_review_or_our_submitted_one_posts(self):
        self.gh.review_comment(10)
        self.gh.add_review(77, login='someone', state='PENDING')
        self.gh.add_review(78, login=ME, state='COMMENTED')
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'a'}])
        self.assertEqual((rc, receipts[0]['verified']), (0, True))

    def test_a_rate_limit_ends_a_reuse_or_edit_batch_too(self):
        listing = f'repos/{REPO}/pulls/{PR}/comments?per_page=100'
        items = [{'commentId': 10, 'replyId': 55, 'body': 'x', 'bodyDigest': reply.fnv1a('y'), 'originalDigest': 'z'},
                 {'commentId': 11, 'replyId': 56, 'body': 'x', 'bodyDigest': reply.fnv1a('y'), 'originalDigest': 'z'}]
        for settle in (self.reuse, self.edit):
            with self.subTest(settle=settle.__name__):
                self.setUp()
                with self.refusing(lambda args: listing in args):
                    rc, receipts = settle(*(dict(i) for i in items))
                self.assertEqual(rc, 1)
                self.assertIn(listing, self.gh.calls[-1], 'no call after the refusal')
                self.assertIn('rate limit', receipts[0]['error'])
                self.assertEqual((receipts[1]['commentId'], receipts[1]['replyId'], receipts[1]['verified']), (11, 56, False))
                self.assertIn('not tried', receipts[1]['error'])

    def test_a_comment_deep_in_a_long_thread_resolves_it(self):
        # a thread lists its comments in pages; its first comment names it
        self.gh.review_comment(10)
        for cid in range(11, 71):
            self.gh.review_comment(cid, f'note {cid}', thread='T10', parent=10)
        rc, receipts = self.run_script([{'commentId': 65, 'body': 'answered'}])
        self.assertEqual((rc, receipts[0]['resolved'], receipts[0]['error']), (0, True, None))
        self.assertEqual(self.gh.mutations[-1], ('resolve', 'T10'))

    def test_already_resolved_thread_is_left_alone(self):
        self.gh.review_comment(10)
        self.gh.threads['T10']['resolved'] = True
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        self.assertEqual(rc, 0)
        self.assertTrue(receipts[0]['resolved'])
        self.assertEqual([m[0] for m in self.gh.mutations], ['post-reply'])

    def test_bad_manifest_is_exit_2_without_api_calls(self):
        for bad in ([], [{'commentId': '10', 'body': 'x'}], [{'commentId': 10, 'body': ' '}],
                    [{'commentId': 10, 'body': 'a'}, {'commentId': 10, 'body': 'b'}],
                    [{'commentId': 10, 'body': 'a', 'digest': None}], [{'commentId': 10, 'body': 'x', 'secondAnswer': 1}]):
            with self.subTest(bad=bad):
                rc, receipts = self.run_script(bad)
                self.assertEqual(rc, 2)
                self.assertEqual(self.gh.calls, [])

    def test_an_early_failure_ends_stdout_with_an_error_line(self):
        # A relay copies the last stdout line: with none it improvises (#115).
        with redirect_stderr(io.StringIO()):
            rc, out = self.main('--manifest', self.json_file({'replies': []}))
        self.assertEqual(rc, 2)
        self.assertEqual(list(out), ['error'])
        self.gh.down.add('user')
        with redirect_stderr(io.StringIO()):
            rc, out = self.main('--manifest', self.json_file({'replies': [{'commentId': 10, 'body': 'ok', 'digest': reply.fnv1a('ok')}]}))
        self.assertEqual(rc, 2)
        self.assertEqual(list(out), ['error'])
        self.assertIn('HTTP 404', out['error'])
        self.assertEqual(self.gh.mutations, [])

    def test_digest_mismatch_posts_nothing(self):
        self.gh.review_comment(10)
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'transcribed wrong', 'digest': reply.fnv1a('the intended text')}])
        self.assertEqual(rc, 1)
        self.assertEqual(receipts[0]['error'], 'manifest body does not match its digest')
        self.assertEqual(self.gh.mutations, [])
        self.assertEqual([a for a in self.gh.calls if a[0] == 'api' and a[2] != 'GET'], [])

    def test_a_body_carrying_attribution_is_not_posted_and_a_clean_one_is(self):
        self.gh.review_comment(10)
        self.gh.review_comment(11)
        bad = 'not so: see line 3\n\nhttps://claude.ai/code/session_01ABC\n'
        rc, receipts = self.run_script([{'commentId': 10, 'body': bad}, {'commentId': 11, 'body': 'not so: see line 3'}])
        self.assertEqual(rc, 1)
        self.assertEqual((receipts[0]['sent'], receipts[0]['verified']), (False, False))
        self.assertIn("body carries 'https://claude.ai/code/session_01ABC'", receipts[0]['error'])
        self.assertIn('the user is the sole author', receipts[0]['error'])
        self.assertEqual((receipts[1]['verified'], receipts[1]['error']), (True, None))
        self.assertEqual(self.gh.mutations, [('post-reply', 11, 'not so: see line 3'), ('resolve', 'T11')])

    def test_an_edit_carrying_attribution_is_refused(self):
        self.gh.review_comment(10, 'two points')
        self.gh.review_comment(55, 'deliberately', ME, thread='T10', parent=10)
        rc, receipts = self.edit({'commentId': 10, 'replyId': 55, 'body': 'precisely\n\nClaude-Session: abc',
                                  'bodyDigest': reply.fnv1a('deliberately'), 'originalDigest': reply.comment_digest.sha12('two points')})
        self.assertEqual((rc, receipts[0]['sent']), (1, False))
        self.assertIn("body carries 'Claude-Session: abc'", receipts[0]['error'])
        self.assertEqual(self.gh.mutations, [])

    def test_a_refused_footer_naming_a_rate_limit_does_not_end_the_batch(self):
        # The refusal quotes the line; it made no call, so GitHub limited nothing.
        footer = 'Generated with Claude Code after a rate limit'
        self.gh.review_comment(10, 'two points')
        self.gh.review_comment(11)
        self.gh.review_comment(55, 'deliberately', ME, thread='T10', parent=10)
        rc, receipts = self.run_script([{'commentId': 10, 'body': f'not so\n\n{footer}'}, {'commentId': 11, 'body': 'ok'}])
        self.assertEqual(rc, 1)
        self.assertIn(f'body carries {footer!r}', receipts[0]['error'])
        self.assertEqual((receipts[1]['verified'], receipts[1]['error']), (True, None))
        rc, receipts = self.edit({'commentId': 10, 'replyId': 55, 'body': f'precisely\n\n{footer}', 'bodyDigest': reply.fnv1a('deliberately'),
                                  'originalDigest': reply.comment_digest.sha12('two points')},
                                 {'commentId': 11, 'replyId': 56, 'body': 'x', 'bodyDigest': reply.fnv1a('y'), 'originalDigest': 'z'})
        self.assertIn(f'body carries {footer!r}', receipts[0]['error'])
        self.assertNotIn('not tried', receipts[1]['error'])

    def test_matching_digest_is_echoed_in_the_receipt(self):
        self.gh.review_comment(10)
        d = reply.fnv1a('right')
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'right', 'digest': d}])
        self.assertEqual((rc, receipts[0]['digest'], receipts[0]['verified']), (0, d, True))

    def test_unavailable_read_back_is_null_not_a_mismatch(self):
        self.gh.review_comment(10)
        real = self.gh.rest

        def flaky(method, path, body, paginate):
            if method == 'GET' and re.fullmatch(rf'repos/{REPO}/pulls/comments/\d+', path):
                raise KeyError('HTTP 502')
            return real(method, path, body, paginate)
        self.gh.rest = flaky
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        self.assertEqual(rc, 1)
        r = receipts[0]
        self.assertEqual((r['replyId'], r['verified'], r['resolved']), (901, None, None))
        self.assertIn('read-back unavailable', r['error'])
        self.assertFalse(self.gh.threads['T10']['resolved'])
        # the retry with the same body reuses the reply and only resolves
        self.gh.rest = real
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['posted'], receipts[0]['resolved']), (0, 901, False, True))
        self.assertEqual([m[0] for m in self.gh.mutations], ['post-reply', 'resolve'])

    def test_graphql_strings_go_through_f_and_the_number_through_F(self):
        self.gh.review_comment(10)
        self.run_script([{'commentId': 10, 'body': 'ok'}])
        q = next(a for a in self.gh.calls if a[:2] == ['api', 'graphql'] and any(x.startswith('o=') for x in a))
        self.assertIn('-f', q[q.index('o=o') - 1])
        self.assertIn('-f', q[q.index('r=r') - 1])
        self.assertEqual(q[q.index(f'p={PR}') - 1], '-F')

    def test_documented_manifest_works_as_written(self):
        # SKILL.md's example, digest computed the way it says, no test-side augmentation
        self.gh.review_comment(10)
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(reply.main(['--digest', 'hello']), 0)
        digest = out.getvalue().strip()
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'hello', 'digest': digest}], raw=True)
        self.assertEqual((rc, receipts[0]['verified']), (0, True))
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'hello'}], raw=True)
        self.assertEqual(rc, 2, 'an entry without a digest is refused')

    def failing_post(self, landed=lambda body: body, login=ME, lookup_down=False):
        """POSTs that fail as a 5xx or a lost answer does while GitHub may store the reply: landed(body) the body it
        stores, None for none, by login; lookup_down fails every listing after the POST."""
        real = self.gh.rest
        posted = []

        def rest(method, path, body, paginate):
            if method == 'POST':
                posted.append(path)
                stored = landed(body['body'])
                if stored is not None:
                    r = real(method, path, {'body': stored}, paginate)
                    (self.gh.review if '/replies' in path else self.gh.issue)[r['id']]['user'] = {'login': login}
                raise KeyError(path)
            if posted and lookup_down and method == 'GET' and paginate:
                raise KeyError(path)
            return real(method, path, body, paginate)
        self.gh.rest = rest
        return posted

    def test_a_post_answered_with_a_server_error_adopts_the_reply_it_left_and_resolves(self):
        # #431: Adafruit_SPIFlash#196, a refutation answered 502 that landed as comment 4466463338.
        self.gh.review_comment(10)
        self.gh.issue_comment(20)
        posted = self.failing_post()
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}, {'commentId': 20, 'body': 'fine'}])
        self.assertEqual(rc, 0, receipts)
        self.assertEqual([(r['sent'], r['posted'], r['verified'], r['resolved'], r['error']) for r in receipts],
                         [(True, False, True, True, None), (True, False, True, None, None)])
        self.assertEqual([r['replyId'] for r in receipts], [901, 902])
        self.assertEqual(len(posted), 2, 'never posted again')
        self.assertTrue(self.gh.threads['T10']['resolved'])

    def test_a_failed_post_lists_again_only_the_comments_its_reply_is_among(self):
        self.gh.review_comment(10)
        self.gh.issue_comment(20)
        self.failing_post()
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}, {'commentId': 20, 'body': 'fine'}])
        self.assertEqual(rc, 0, receipts)
        listings = [a[3].split('?')[0] for a in self.gh.calls if a[:3] == ['api', '-X', 'GET'] and '--paginate' in a]
        self.assertEqual({p: listings.count(p) for p in (f'repos/{REPO}/pulls/{PR}/comments', f'repos/{REPO}/issues/{PR}/comments')},
                         {f'repos/{REPO}/pulls/{PR}/comments': 4, f'repos/{REPO}/issues/{PR}/comments': 2},
                         'once, then once after its own POST; a review thread also before its POST and its resolve')

    def test_a_failed_post_citing_a_json_escape_adopts_the_reply_as_it_reads_back(self):
        self.gh.reads = GhReadsTest.reads
        self.gh.review_comment(10)
        posted = self.failing_post()
        rc, receipts = self.run_script([{'commentId': 10, 'body': GhReadsTest.BODY}])
        self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['verified'], len(posted)), (0, 901, True, 1), receipts)

    def test_a_failed_post_that_left_no_identical_reply_of_ours_stays_unsettled(self):
        for what, over in (('absent', {'landed': lambda body: None}),
                           ('another body', {'landed': lambda body: body + ' (edited)'}),
                           ('another author', {'login': 'someone'}),
                           ('the look fails', {'lookup_down': True})):
            with self.subTest(what):
                self.setUp()
                self.gh.review_comment(10)
                posted = self.failing_post(**over)
                rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
                r = receipts[0]
                self.assertEqual((rc, r['sent'], r['posted'], r['replyId'], r['verified']), (1, True, False, None, False))
                self.assertEqual(len(posted), 1, 'never posted again')
                self.assertFalse(self.gh.threads['T10']['resolved'])
                if what == 'the look fails':
                    self.assertIn('looking for the reply after it failed', r['error'])

    def test_a_failure_before_any_post_says_so(self):
        rc, receipts = self.run_script([{'commentId': 99, 'body': 'x'}])
        self.assertEqual((receipts[0]['sent'], receipts[0]['replyId']), (False, None))

    def test_never_edits_or_deletes(self):
        self.gh.review_comment(10)
        self.gh.review_comment(55, 'wrong text', ME, thread='T10', parent=10)
        self.run_script([{'commentId': 10, 'body': 'right text'}])
        methods = {a[2] for a in self.gh.calls if a[0] == 'api' and len(a) > 3 and a[1] == '-X'}
        self.assertLessEqual(methods, {'GET', 'POST'})


NEW = "waits for the PR author's answer or a resolve by hand"


class WaitingPersonTest(ReplyCase):
    """A person's comment in the thread after our last answer: harvest.py would read our reply or the resolve as its answer."""

    def answer(self, reply_id=11):
        return {'commentId': 10, 'replyId': reply_id, 'bodyDigest': reply.fnv1a('ok'), 'originalDigest': reply.original_digest(self.gh.review[10])}

    def test_a_persons_reply_blocks_the_post(self):
        self.gh.review_comment(10)
        self.gh.review_comment(11, 'wait, I disagree', 'maint', thread='T10', parent=10, association='MEMBER')
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        self.assertEqual(rc, 1)
        self.assertEqual((receipts[0]['sent'], receipts[0]['replyId'], receipts[0]['verified'], receipts[0]['resolved']), (False, None, False, None))
        self.assertEqual(receipts[0]['error'], "comment 11 by maint in this thread waits for the PR author's answer or a resolve by hand: not posted")
        self.assertEqual(self.gh.mutations, [])

    def test_a_thread_resolved_by_hand_takes_a_reply_past_a_persons_comment(self):
        # The resolve settled maintainer 11 for the post as for the resolve; unresolved, the post is refused (above).
        self.gh.review_comment(10)
        self.gh.review_comment(11, 'wait, I disagree', 'maint', thread='T10', parent=10, association='MEMBER')
        self.gh.threads['T10']['resolved'] = True
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        r = receipts[0]
        self.assertEqual((rc, r['sent'], r['posted'], r['verified'], r['resolved'], r['error']), (0, True, True, True, True, None), receipts)
        self.assertEqual([m[0] for m in self.gh.mutations], ['post-reply'], 'posted, never resolved again')

    def test_a_persons_reply_blocks_the_resolve(self):
        self.gh.review_comment(10)
        self.gh.review_comment(11, 'ok', ME, thread='T10', parent=10, association='OWNER')
        self.gh.review_comment(12, 'not ok', 'maint', thread='T10', parent=10, association='COLLABORATOR')
        for settle in (lambda: self.reuse(self.answer()), lambda: self.run_script([{'commentId': 10, 'body': 'ok'}])):
            rc, receipts = settle()
            self.assertEqual(rc, 1)
            self.assertEqual((receipts[0]['replyId'], receipts[0]['verified'], receipts[0]['resolved']), (11, True, False))
            self.assertIn('comment 12 by maint', receipts[0]['error'])
            self.assertTrue(receipts[0]['error'].endswith('thread not resolved'))
        self.assertEqual(self.gh.mutations, [])
        self.assertFalse(self.gh.threads['T10']['resolved'])

    def test_a_thread_resolved_by_hand_reads_resolved(self):
        self.gh.review_comment(10)
        self.gh.review_comment(11, 'ok', ME, thread='T10', parent=10, association='OWNER')
        self.gh.review_comment(12, 'not ok', 'maint', thread='T10', parent=10, association='COLLABORATOR')
        self.gh.threads['T10']['resolved'] = True
        for settle in (lambda: self.run_script([{'commentId': 10, 'body': 'ok'}]), lambda: self.reuse(self.answer()),
                       lambda: self.edit({**self.answer(), 'body': 'ok'})):
            rc, receipts = settle()
            self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['verified'], receipts[0]['resolved'], receipts[0]['error']),
                             (0, 11, True, True, None), receipts)
        self.assertEqual(self.gh.mutations, [])

    def test_a_persons_reply_landing_after_our_post_blocks_the_resolve(self):
        self.gh.review_comment(10)
        real = self.gh.rest

        def rest(method, path, body, paginate):
            got = real(method, path, body, paginate)
            if method == 'POST':
                self.gh.review_comment(950, 'hold on', 'maint', thread='T10', parent=10, association='OWNER')
            return got
        self.gh.rest = rest
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        self.assertEqual((rc, receipts[0]['posted'], receipts[0]['verified'], receipts[0]['resolved']), (1, True, True, False))
        self.assertIn('comment 950 by maint', receipts[0]['error'])
        self.assertEqual([m[0] for m in self.gh.mutations], ['post-reply'])

    def inject_before_post(self, login='maint', association='MEMBER', type='User', then=()):
        """A comment by login landing after the pre-post listing and before GitHub takes our reply, so its id is below the
        reply's; then: (id, login, association) comments landing after the reply."""
        real = self.gh.rest

        def rest(method, path, body, paginate):
            if method == 'POST':
                self.gh.next_id += 1
                self.gh.review_comment(self.gh.next_id, 'hold on', login, thread='T10', parent=10, association=association, type=type)
            got = real(method, path, body, paginate)
            if method == 'POST':
                for cid, who, assoc in then:
                    self.gh.review_comment(cid, 'later', who, thread='T10', parent=10, association=assoc)
            return got
        self.gh.rest = rest

    def test_a_persons_reply_landing_before_our_post_is_not_answered_by_it(self):
        self.gh.review_comment(10)
        self.inject_before_post()
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        r = receipts[0]
        self.assertEqual((rc, r['replyId'], r['posted'], r['verified'], r['resolved']), (1, 902, True, True, False), receipts)
        self.assertEqual(r['error'], "comment 901 by maint in this thread waits for the PR author's answer or a resolve by hand: "
                                     "thread not resolved")
        self.assertEqual([m[0] for m in self.gh.mutations], ['post-reply'])
        self.assertFalse(self.gh.threads['T10']['resolved'])

    def test_reuse_and_edit_keep_an_unseen_comment_open_until_a_later_answer(self):
        # Maintainer 11 sits between the bot's comment and our reply 12, with no answer of ours or the author's before it.
        for name in ('reuse', 'edit'):
            with self.subTest(name):
                self.setUp()
                self.gh.review_comment(10)
                self.gh.review_comment(11, 'hold on', 'maint', thread='T10', parent=10, association='MEMBER')
                self.gh.review_comment(12, 'ok', ME, thread='T10', parent=10, association='OWNER')
                settle = (lambda: self.reuse(self.answer(12))) if name == 'reuse' else (lambda: self.edit({**self.answer(12), 'body': 'ok'}))
                rc, receipts = settle()
                r = receipts[0]
                self.assertEqual((rc, r['replyId'], r['verified'], r['resolved']), (1, 12, True, False), receipts)
                self.assertEqual(r['error'], "comment 11 by maint in this thread waits for the PR author's answer or a resolve by hand: "
                                             "thread not resolved")
                self.assertEqual(self.gh.mutations, [])
                self.assertFalse(self.gh.threads['T10']['resolved'])
                self.gh.review_comment(13, 'answered', 'contributor', thread='T10', parent=10, association='CONTRIBUTOR')
                rc, receipts = settle()
                self.assertEqual((rc, receipts[0]['resolved'], receipts[0]['error']), (0, True, None), receipts)
                self.assertEqual([m[0] for m in self.gh.mutations], ['resolve'])

    def test_a_rerun_keeps_an_unseen_comment_open_until_a_later_answer(self):
        # The rerun finds reply 902 and posts nothing: maintainer 901, which our POST never saw, still waits.
        self.gh.review_comment(10)
        self.inject_before_post()
        manifest = [{'commentId': 10, 'body': 'ok'}]
        rc, receipts = self.run_script(manifest)
        self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['posted'], receipts[0]['resolved']), (1, 902, True, False), receipts)
        rc, receipts = self.run_script(manifest)
        r = receipts[0]
        self.assertEqual((rc, r['replyId'], r['sent'], r['posted'], r['verified'], r['resolved']), (1, 902, False, False, True, False), receipts)
        self.assertEqual(r['error'], "comment 901 by maint in this thread waits for the PR author's answer or a resolve by hand: "
                                     "thread not resolved")
        self.assertEqual([m[0] for m in self.gh.mutations], ['post-reply'])
        self.assertFalse(self.gh.threads['T10']['resolved'])
        self.gh.review_comment(960, 'answered', 'contributor', thread='T10', parent=10, association='CONTRIBUTOR')
        rc, receipts = self.run_script(manifest)
        r = receipts[0]
        self.assertEqual((rc, r['replyId'], r['sent'], r['posted'], r['verified'], r['resolved'], r['error']),
                         (0, 902, False, False, True, True, None), receipts)
        self.assertEqual([m[0] for m in self.gh.mutations], ['post-reply', 'resolve'])

    def test_an_unseen_comment_answered_later_or_by_no_person_does_not_block(self):
        for what, over in (('a bot', {'login': 'coderabbitai[bot]', 'type': 'Bot'}),
                           ('untrusted', {'association': 'NONE'}),
                           ('the PR author', {'login': 'contributor'}),
                           ('answered by the PR author after our reply', {'then': ((960, 'contributor', 'CONTRIBUTOR'),)})):
            with self.subTest(what):
                self.setUp()
                self.gh.review_comment(10)
                self.inject_before_post(**over)
                rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
                self.assertEqual((rc, receipts[0]['resolved'], receipts[0]['error']), (0, True, None), receipts)

    def test_a_bots_or_an_untrusted_or_an_answered_comment_does_not_block(self):
        self.gh.review_comment(10)
        self.gh.review_comment(11, 'early word', 'maint', thread='T10', parent=10, association='MEMBER')
        self.gh.review_comment(12, 'answered', ME, thread='T10', parent=10, association='OWNER')
        self.gh.review_comment(13, 'bot again', 'coderabbitai[bot]', thread='T10', parent=10, association='MEMBER', type='Bot')
        self.gh.review_comment(14, 'drive-by', 'stranger', thread='T10', parent=10, association='NONE')
        self.gh.review_comment(15, 'thanks', 'contributor', thread='T10', parent=10, association='CONTRIBUTOR')
        rc, receipts = self.run_script([{'commentId': 13, 'body': 'ok'}])
        self.assertEqual((rc, receipts[0]['verified'], receipts[0]['resolved'], receipts[0]['error']), (0, True, True, None), receipts)
        self.assertEqual([m[0] for m in self.gh.mutations], ['post-reply', 'resolve'])

    def test_the_pr_authors_reply_does_not_block_and_is_read_only_when_needed(self):
        self.gh.review_comment(10)
        self.gh.review_comment(11, 'done', 'contributor', thread='T10', parent=10, association='MEMBER')
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        self.assertEqual((rc, receipts[0]['resolved']), (0, True), receipts)
        self.assertEqual(sum(a[:4] == ['api', '-X', 'GET', f'repos/{REPO}/pulls/{PR}'] for a in self.gh.calls), 1, 'read once, then cached')
        self.setUp()
        self.gh.review_comment(10)
        self.run_script([{'commentId': 10, 'body': 'ok'}])
        self.assertFalse(any(a[:4] == ['api', '-X', 'GET', f'repos/{REPO}/pulls/{PR}'] for a in self.gh.calls), 'no person, no PR read')

    def test_a_bot_typed_pr_authors_reply_does_not_answer_a_person(self):
        # harvest.py skips Bot-typed comments, so a Bot-typed PR author's reply leaves the maintainer waiting.
        self.gh.review_comment(10)
        self.gh.review_comment(11, 'wait, I disagree', 'maint', thread='T10', parent=10, association='MEMBER')
        self.gh.review_comment(12, 'auto note', 'contributor', thread='T10', parent=10, association='CONTRIBUTOR', type='Bot')
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'ok'}])
        self.assertEqual((rc, receipts[0]['sent'], receipts[0]['replyId'], receipts[0]['resolved']), (1, False, None, None), receipts)
        self.assertIn('comment 11 by maint', receipts[0]['error'])
        self.assertEqual(self.gh.mutations, [])
        self.setUp()
        self.gh.review_comment(10)
        self.gh.review_comment(11, 'ok', ME, thread='T10', parent=10, association='OWNER')
        self.gh.review_comment(12, 'not ok', 'maint', thread='T10', parent=10, association='COLLABORATOR')
        self.gh.review_comment(13, 'auto note', 'contributor', thread='T10', parent=10, association='CONTRIBUTOR', type='Bot')
        rc, receipts = self.reuse(self.answer())
        self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['verified'], receipts[0]['resolved']), (1, 11, True, False), receipts)
        self.assertIn('comment 12 by maint', receipts[0]['error'])
        self.assertEqual(self.gh.mutations, [])
        self.assertFalse(self.gh.threads['T10']['resolved'])

    def test_a_reply_to_a_persons_comment_posts_but_only_the_author_or_a_hand_settles_it(self):
        # Our reply answers no one, as in harvest.py: it may answer the person it targets, but never resolves over them.
        self.gh.review_comment(10, 'please rename', 'maint', association='MEMBER')
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'renamed'}])
        r = receipts[0]
        self.assertEqual((rc, r['posted'], r['verified'], r['resolved']), (1, True, True, False), receipts)
        self.assertEqual(r['error'], f"comment 10 by maint in this thread {NEW}: thread not resolved")
        self.gh.review_comment(950, 'done', 'contributor', thread='T10', parent=10, association='CONTRIBUTOR')
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'renamed'}])
        self.assertEqual((rc, receipts[0]['sent'], receipts[0]['resolved'], receipts[0]['error']), (0, False, True, None),
                         "the PR author's later reply settles it; our reply is reused")

    def test_our_own_reply_answers_no_person_even_when_we_are_the_author(self):
        for author in ('contributor', ME):
            with self.subTest(author=author):
                self.setUp()
                self.gh.author = author
                self.gh.review_comment(10)
                self.gh.review_comment(11, 'hold on', 'maint', thread='T10', parent=10, association='MEMBER')
                self.gh.review_comment(12, 'ok', ME, thread='T10', parent=10, association='OWNER')
                rc, receipts = self.reuse(self.answer(12))
                self.assertEqual((rc, receipts[0]['resolved']), (1, False), receipts)
                self.assertEqual(receipts[0]['error'], f"comment 11 by maint in this thread {NEW}: thread not resolved")
                self.assertEqual(self.gh.mutations, [])


class FollowUpTest(ReplyCase):
    """A bot's follow-up in a thread: every reply, ours included, is filed under the thread's first comment (#18)."""

    def thread(self, *ours):
        """#3988's shape: root 10, our early reply 15 to it, the follow-up 20, then any (id, body) replies of ours."""
        self.gh.review_comment(10, 'root finding')
        self.gh.review_comment(15, 'answer to the root', ME, thread='T10', parent=10)
        self.gh.review_comment(20, 'follow-up', 'bot', thread='T10', parent=10)
        for cid, body in ours:
            self.gh.review_comment(cid, body, ME, thread='T10', parent=10)

    def test_a_reply_to_a_follow_up_is_filed_under_the_root_and_verifies(self):
        self.thread()
        rc, receipts = self.run_script([{'commentId': 20, 'body': 'not so: line 3'}])
        self.assertEqual(rc, 0, receipts)
        self.assertEqual((receipts[0]['verified'], receipts[0]['resolved']), (True, True))
        self.assertEqual(self.gh.mutations, [('post-reply', 10, 'not so: line 3'), ('resolve', 'T10')],
                         'posted to the root, not over our earlier reply to it')

    def test_only_a_reply_of_ours_after_the_target_counts_as_its_answer(self):
        self.thread((25, 'not so: line 3'))
        rc, receipts = self.run_script([{'commentId': 20, 'body': 'not so: line 3'}])
        self.assertEqual((rc, receipts[0]['replyId'], receipts[0]['posted']), (0, 25, False))
        rc, receipts = self.run_script([{'commentId': 20, 'body': 'said otherwise'}])
        self.assertEqual((receipts[0]['replyId'], receipts[0]['sent']), (25, False))
        rc, receipts = self.run_script([{'commentId': 10, 'body': 'root again'}])
        self.assertEqual((receipts[0]['replyId'], receipts[0]['sent']), (15, False), 'for the root, every later reply of ours counts')

    def test_inspect_reuse_and_edit_pair_a_reply_with_the_follow_up_it_came_after(self):
        self.thread((25, 'deliberately'))
        rc, out = self.main('--inspect', '20:25', '20:15')
        self.assertEqual(rc, 1)
        good, early = out['inspected']
        self.assertEqual((good['error'], good['body']), (None, 'deliberately'))
        self.assertIn('mismatch on thread', early['error'], 'our reply from before the follow-up cannot answer it')
        pair = {'commentId': 20, 'replyId': 25, 'bodyDigest': reply.fnv1a('deliberately'), 'originalDigest': reply.comment_digest.sha12('follow-up')}
        rc, receipts = self.edit({**pair, 'body': 'precisely'})
        self.assertEqual((rc, receipts[0]['verified'], receipts[0]['resolved']), (0, True, True))
        mutations = len(self.gh.mutations)
        rc, out = self.main('--reuse', self.json_file({'reuses': [{**pair, 'bodyDigest': reply.fnv1a('precisely')}]}))
        self.assertEqual((rc, out['receipts'][0]['verified']), (0, True))
        self.assertEqual([m[0] for m in self.gh.mutations[mutations:]], [], 'the thread was already resolved: nothing written')

    def test_a_reply_in_another_thread_fails_on_parent(self):
        self.thread()
        self.gh.review_comment(30, 'elsewhere')
        self.gh.review_comment(35, 'not so', ME, thread='T30', parent=30)
        rc, out = self.main('--inspect', '20:35')
        self.assertIn('mismatch on thread', out['inspected'][0]['error'])


class ReceiptFileTest(ReplyCase):
    """--receipt: a relay retry gets the first run's receipt back instead of a rerun's (#53)."""

    def run_saved(self, path, body='not so'):
        manifest = self.json_file({'replies': [{'commentId': 10, 'body': body, 'digest': reply.fnv1a(body)}]})
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = reply.main(['--pr', str(PR), '--repo', REPO, '--manifest', manifest, '--receipt', path])
        return rc, out.getvalue(), err.getvalue()

    def test_a_saved_receipt_is_replayed_without_calling_github(self):
        self.gh.review_comment(10)
        path = os.path.join(self.tmp, 'replies#1.json')
        rc, first, _ = self.run_saved(path)
        r = json.loads(first)['receipts'][0]
        self.assertEqual((rc, r['sent'], r['posted']), (0, True, True))
        with mock.patch.object(reply, 'gh', side_effect=AssertionError('a replay calls GitHub')):
            self.assertEqual(self.run_saved(path)[:2], (0, first))
        self.assertEqual(self.gh.mutations, [('post-reply', 10, 'not so'), ('resolve', 'T10')])

    def test_a_saved_unverified_run_replays_its_exit_code_and_a_new_path_reads_again(self):
        self.gh.review_comment(10)
        real = self.gh.rest

        def flaky(method, path, body, paginate):
            if method == 'GET' and re.fullmatch(rf'repos/{REPO}/pulls/comments/\d+', path):
                raise KeyError('HTTP 502')
            return real(method, path, body, paginate)
        self.gh.rest = flaky
        path = os.path.join(self.tmp, 'replies#1.json')
        rc, first, _ = self.run_saved(path)
        self.assertEqual((rc, json.loads(first)['receipts'][0]['verified']), (1, None))
        self.gh.rest = real
        self.assertEqual(self.run_saved(path)[:2], (1, first))
        rc, again, _ = self.run_saved(os.path.join(self.tmp, 'replies#2.json'))
        r = json.loads(again)['receipts'][0]
        self.assertEqual((rc, r['replyId'], r['sent'], r['posted'], r['verified'], r['resolved']), (0, 901, False, False, True, True))

    def test_a_receipt_that_is_not_this_requests_sealed_line_is_refused_and_nothing_posts(self):
        self.gh.review_comment(10)
        path = os.path.join(self.tmp, 'replies#1.json')
        self.run_saved(path)
        saved = json.loads(Path(path).read_text())
        tampered = {**saved, 'line': {**saved['line'], 'receipts': [{**saved['line']['receipts'][0], 'sent': False}]}}
        for content, why in [('{"line"', 'unreadable'), (json.dumps({**saved, 'code': 3}), 'malformed'),
                             (json.dumps(saved), 'another request'), (json.dumps(tampered), 'seal')]:
            Path(path).write_text(content)
            rc, out, err = self.run_saved(path, body='other words' if why == 'another request' else 'not so')
            self.assertEqual((rc, list(json.loads(out))), (2, ['error']), why)
            self.assertIn(why, err)
        self.assertEqual(len(self.gh.mutations), 2, 'only the first run posted')

    def test_replay_only_prints_a_saved_receipt_and_never_runs_the_request(self):
        self.gh.review_comment(10)
        path = os.path.join(self.tmp, 'replies#1.json')
        manifest = self.json_file({'replies': [{'commentId': 10, 'body': 'not so', 'digest': reply.fnv1a('not so')}]})

        def replay():
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(io.StringIO()), \
                    mock.patch.object(reply, 'gh', side_effect=AssertionError('a replay calls GitHub')):
                rc = reply.main(['--pr', str(PR), '--repo', REPO, '--manifest', manifest, '--receipt', path, '--replay-only'])
            return rc, out.getvalue()
        self.assertEqual(replay(), (2, json.dumps({'error': f'no receipt saved at {path}: nothing was run'}) + '\n'))
        self.assertEqual(self.gh.mutations, [], 'no receipt: nothing posted')
        rc, first, _ = self.run_saved(path)
        self.assertEqual(replay(), (rc, first))
        self.assertEqual(len(self.gh.mutations), 2, 'only the run that saved it posted')

    def test_replay_only_needs_a_receipt(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            reply.main(['--pr', str(PR), '--repo', REPO, '--manifest', self.json_file({'replies': []}), '--replay-only'])
        self.assertEqual(json.loads(out.getvalue()), {'error': 'usage: --replay-only needs --receipt'})

    def test_a_receipt_that_cannot_be_saved_is_exit_2_with_the_line(self):
        self.gh.review_comment(10)
        path = os.path.join(self.tmp, 'replies#1.json')
        with mock.patch.object(reply.os, 'replace', side_effect=OSError('disk full')):
            rc, out, err = self.run_saved(path)
        self.assertEqual((rc, json.loads(out)['receipts'][0]['posted'], os.path.exists(path)), (2, True, False))
        self.assertIn('receipt not saved: disk full', err)

    def test_inspect_takes_no_receipt(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            reply.main(['--pr', str(PR), '--repo', REPO, '--inspect', '10', '--receipt', os.path.join(self.tmp, 'x')])
        self.assertEqual(json.loads(out.getvalue()), {'error': 'usage: --receipt is for --manifest, --reuse and --edit'})


class DefaultRepoTest(ReplyCase):
    def run_without_repo(self, *remotes):
        out = io.StringIO()
        with chdir(remotes_checkout(self, *remotes)), redirect_stdout(out), redirect_stderr(io.StringIO()), \
                mock.patch.dict(os.environ, git_env(), clear=True):
            rc = reply.main(['--pr', str(PR), '--inspect', '10:25'])
        return rc, json.loads(out.getvalue().strip().splitlines()[-1])

    def test_without_repo_the_checkouts_one_github_repository_is_named(self):
        self.gh.review_comment(10)
        self.gh.review_comment(25, 'deliberately', ME, thread='T10', parent=10)
        rc, out = self.run_without_repo(('origin', f'https://github.com/{REPO}.git'))
        self.assertEqual((rc, out['inspected'][0]['body']), (0, 'deliberately'))

    def test_without_repo_several_repositories_refuse_before_any_gh_call(self):
        rc, out = self.run_without_repo(('origin', 'https://github.com/me/fork.git'), ('upstream', f'https://github.com/{REPO}.git'))
        self.assertEqual((rc, out), (2, {'error': 'the remotes name 2 GitHub repositories (origin me/fork, upstream o/r) and none '
                                                  'is marked gh-resolved: name the repository (--repo OWNER/NAME)'}))
        self.assertEqual(self.gh.calls, [])


class SealTest(ReplyCase):
    """The seal pr-babysit checks a relayed copy against, as its facts.py computes it."""

    def test_receipts_and_inspected_lines_carry_facts_seal(self):
        facts_spec = importlib.util.spec_from_file_location('facts', SCRIPT.parents[2] / 'pr-babysit' / 'scripts' / 'facts.py')
        facts = importlib.util.module_from_spec(facts_spec)
        facts_spec.loader.exec_module(facts)
        self.gh.review_comment(10)
        path = self.json_file({'replies': [{'commentId': 10, 'body': 'naïve ✓ "q"', 'digest': reply.fnv1a('naïve ✓ "q"')},
                                           {'commentId': 99, 'body': 'x', 'digest': reply.fnv1a('x')}]})
        for args in (['--manifest', path], ['--inspect', '10:901']):
            _, out = self.main(*args)
            line = {k: v for k, v in out.items() if k != 'seal'}
            self.assertEqual(out['seal'], facts.sealed(line)['seal'], args)


class ReconcileTest(ReplyCase):
    """--inspect and --reuse: settle on a reply of ours already there, never posting."""

    QUOTE20 = f'> https://github.com/{REPO}/pull/{PR}#issuecomment-20\n\n'

    def reworded(self):
        """Comment 20 and our quoting answer 901 in other words than any manifest now holds; returns its text."""
        self.gh.issue_comment(20, 'three points')
        self.gh.issue_comment(901, self.QUOTE20 + 'all three answered', ME)
        return 'all three answered'

    def test_inspect_reads_our_reply_and_both_digests(self):
        body = self.reworded()
        rc, out = self.main('--inspect', '20:901')
        self.assertEqual(rc, 0)
        self.assertEqual(out['inspected'], [{'commentId': 20, 'replyId': 901, 'kind': 'issue', 'body': body,
                                             'bodyDigest': reply.fnv1a(body), 'original': 'three points',
                                             'originalDigest': reply.comment_digest.sha12('three points'),
                                             'error': None}])
        self.assertEqual(reply.comment_digest.sha12('three points'),
                         __import__('hashlib').sha256(b'three points').hexdigest()[:12], 'the validator\'s digest')
        self.assertEqual(self.gh.mutations, [])

    def test_a_bare_comment_inspects_our_newest_reply_to_it(self):
        body = self.reworded()
        self.gh.issue_comment(905, 'someone else quoting', 'bot')
        later = 'answered by hand'
        self.gh.issue_comment(906, self.QUOTE20 + later, ME)
        self.gh.review_comment(10, 'one point')
        self.gh.review_comment(55, 'first answer', ME, thread='T10', parent=10)
        self.gh.review_comment(57, 'newer answer', ME, thread='T10', parent=10)
        self.gh.review_comment(12)
        rc, out = self.main('--inspect', '20', '10', '12')
        self.assertEqual(rc, 1)
        self.assertEqual([(i['replyId'], i['body'], i['error']) for i in out['inspected']],
                         [(906, later, None), (57, 'newer answer', None), (None, None, 'no reply of ours on comment 12')])
        self.assertNotEqual(body, later)
        self.assertEqual(self.gh.mutations, [])

    def test_inspect_refuses_a_reply_that_is_not_ours_on_that_comment(self):
        self.reworded()
        self.gh.issue_comment(902, 'someone else', 'bot')
        self.gh.issue_comment(903, f'> https://github.com/{REPO}/pull/{PR}#issuecomment-77\n\nelsewhere', ME)
        self.gh.review_comment(10)
        self.gh.review_comment(55, 'ours, other thread', ME, parent=11)
        rc, out = self.main('--inspect', '20:902', '20:903', '10:55', '99:901')
        self.assertEqual(rc, 1)
        errors = [i['error'] for i in out['inspected']]
        self.assertIn('mismatch on author', errors[0])
        self.assertIn('mismatch on quote', errors[1])
        self.assertIn('mismatch on thread', errors[2])
        self.assertEqual(errors[3], f'comment 99 is not on PR #{PR}')
        self.assertTrue(all(i['body'] is None for i in out['inspected']))

    def test_reuse_settles_without_posting_and_resolves_an_inline_thread(self):
        self.gh.review_comment(10, 'two points')
        self.gh.review_comment(55, 'both answered', ME, thread='T10', parent=10)
        rc, receipts = self.reuse({'commentId': 10, 'replyId': 55, 'bodyDigest': reply.fnv1a('both answered'),
                                   'originalDigest': reply.comment_digest.sha12('two points')})
        self.assertEqual(rc, 0)
        self.assertEqual(receipts, [{'commentId': 10, 'kind': 'review', 'replyId': 55, 'digest': reply.fnv1a('both answered'),
                                     'sent': False, 'posted': False, 'verified': True, 'resolved': True, 'error': None}])
        self.assertEqual(self.gh.mutations, [('resolve', 'T10')])
        body = self.reworded()
        rc, receipts = self.reuse({'commentId': 20, 'replyId': 901, 'bodyDigest': reply.fnv1a(body),
                                   'originalDigest': reply.comment_digest.sha12('three points')})
        self.assertEqual((rc, receipts[0]['kind'], receipts[0]['verified'], receipts[0]['resolved']), (0, 'issue', True, None))
        self.assertEqual(self.gh.mutations, [('resolve', 'T10')], 'nothing posted, nothing more resolved')

    def test_reuse_refuses_anything_changed_since_the_inspection(self):
        body = self.reworded()
        good = {'commentId': 20, 'replyId': 901, 'bodyDigest': reply.fnv1a(body), 'originalDigest': reply.comment_digest.sha12('three points')}
        for change, expected in [
            (lambda: self.gh.issue[20].update(body='four points'), 'comment 20 was edited since the inspection'),
            (lambda: self.gh.issue[901].update(body=self.QUOTE20 + body + ' and more'), 'reply 901 was edited since the inspection'),
            (lambda: self.gh.issue[901].update(body=self.QUOTE20.replace('-20', '-21') + body), 'mismatch on quote'),
            (lambda: self.gh.issue[901]['user'].update(login='bot'), 'mismatch on author'),
        ]:
            self.setUp()
            self.reworded()
            change()
            rc, receipts = self.reuse(good)
            self.assertEqual((rc, receipts[0]['verified']), (1, False))
            self.assertIn(expected, receipts[0]['error'])
            self.assertEqual(self.gh.mutations, [])
        self.setUp()
        self.reworded()
        del self.gh.issue[901]
        rc, receipts = self.reuse(good)
        self.assertEqual((rc, receipts[0]['verified']), (1, None), 'an unreadable reply is unknown, not a mismatch')
        self.assertEqual(self.gh.mutations, [])

    def test_each_reuse_reads_its_comment_afresh(self):
        self.gh.review_comment(10, 'two points')
        self.gh.review_comment(55, 'both answered', ME, thread='T10', parent=10)
        body = self.reworded()
        real = self.gh.graphql

        def resolve_then_edit(args):
            out = real(args)
            if any(a.startswith('query=mutation') for a in args):
                self.gh.issue[20]['body'] = 'three points and a fourth'  # edited while comment 10 settled
            return out
        self.gh.graphql = resolve_then_edit
        rc, receipts = self.reuse(
            {'commentId': 10, 'replyId': 55, 'bodyDigest': reply.fnv1a('both answered'), 'originalDigest': reply.comment_digest.sha12('two points')},
            {'commentId': 20, 'replyId': 901, 'bodyDigest': reply.fnv1a(body), 'originalDigest': reply.comment_digest.sha12('three points')})
        self.assertEqual(rc, 1)
        self.assertEqual([r['verified'] for r in receipts], [True, False])
        self.assertEqual(receipts[1]['error'], 'comment 20 was edited since the inspection')

    def test_reuse_reads_a_review_body_afresh_too(self):
        self.gh.add_review(30, 'outside the diff: x')
        self.gh.issue_comment(901, f'> https://github.com/{REPO}/pull/{PR}#pullrequestreview-30\n\nnot so', ME)
        rc, receipts = self.reuse({'commentId': 30, 'replyId': 901, 'bodyDigest': reply.fnv1a('not so'),
                                   'originalDigest': reply.comment_digest.sha12('outside the diff: x')})
        self.assertEqual((rc, receipts[0]['kind'], receipts[0]['verified']), (0, 'review-body', True))

    def test_a_failed_resolve_keeps_the_reuse_verified_and_the_thread_open(self):
        self.gh.review_comment(10, 'two points')
        self.gh.review_comment(55, 'both answered', ME, thread='T10', parent=10)
        self.gh.graphql = lambda args: (1, '', 'HTTP 502')
        rc, receipts = self.reuse({'commentId': 10, 'replyId': 55, 'bodyDigest': reply.fnv1a('both answered'),
                                   'originalDigest': reply.comment_digest.sha12('two points')})
        self.assertEqual((rc, receipts[0]['verified'], receipts[0]['resolved']), (1, True, None))
        self.assertIn('502', receipts[0]['error'])

    def test_edit_puts_the_intended_body_on_our_reply_and_resolves(self):
        self.gh.review_comment(10, 'two points')
        self.gh.review_comment(55, 'deliberately', ME, thread='T10', parent=10)
        rc, receipts = self.edit({'commentId': 10, 'replyId': 55, 'body': 'precisely', 'bodyDigest': reply.fnv1a('deliberately'),
                                  'originalDigest': reply.comment_digest.sha12('two points')})
        self.assertEqual(rc, 0)
        self.assertEqual(receipts, [{'commentId': 10, 'kind': 'review', 'replyId': 55, 'digest': reply.fnv1a('precisely'),
                                     'sent': True, 'posted': True, 'verified': True, 'resolved': True, 'error': None}])
        self.assertEqual(self.gh.mutations, [('edit', 55, 'precisely'), ('resolve', 'T10')])
        body = self.reworded()
        rc, receipts = self.edit({'commentId': 20, 'replyId': 901, 'body': 'the draft', 'bodyDigest': reply.fnv1a(body),
                                  'originalDigest': reply.comment_digest.sha12('three points')})
        self.assertEqual((rc, receipts[0]['verified'], receipts[0]['resolved']), (0, True, None))
        self.assertEqual(self.gh.mutations[-1], ('edit', 901, self.QUOTE20 + 'the draft'))

    def test_edit_refuses_anything_changed_since_the_inspection(self):
        body = self.reworded()
        good = {'commentId': 20, 'replyId': 901, 'body': 'the draft', 'bodyDigest': reply.fnv1a(body), 'originalDigest': reply.comment_digest.sha12('three points')}
        for change, expected in [
            (lambda: self.gh.issue[20].update(body='four points'), 'comment 20 was edited since the inspection'),
            (lambda: self.gh.issue[901].update(body=self.QUOTE20 + body + ' and more'), 'reply 901 was edited since the inspection'),
            (lambda: self.gh.issue[901]['user'].update(login='bot'), 'mismatch on author'),
        ]:
            self.setUp()
            self.reworded()
            change()
            rc, receipts = self.edit(good)
            self.assertEqual((rc, receipts[0]['sent'], receipts[0]['verified']), (1, False, False))
            self.assertIn(expected, receipts[0]['error'])
            self.assertEqual(self.gh.mutations, [])
        rc, out = self.main('--edit', self.json_file({'edits': [{**good, 'digest': reply.fnv1a('other')}]}))
        self.assertEqual((rc, out['receipts'][0]['error']), (1, 'edit body does not match its digest'))
        self.assertEqual(self.gh.mutations, [])

    def test_a_rerun_after_a_lost_receipt_finds_its_edit_and_makes_no_other(self):
        self.gh.review_comment(10, 'two points')
        self.gh.review_comment(55, 'deliberately', ME, thread='T10', parent=10)
        body = self.reworded()
        items = [{'commentId': 10, 'replyId': 55, 'body': 'precisely', 'bodyDigest': reply.fnv1a('deliberately'),
                  'originalDigest': reply.comment_digest.sha12('two points')},
                 {'commentId': 20, 'replyId': 901, 'body': 'the draft', 'bodyDigest': reply.fnv1a(body),
                  'originalDigest': reply.comment_digest.sha12('three points')}]
        self.edit(*items)
        edits = [m for m in self.gh.mutations if m[0] == 'edit']
        self.gh.threads['T10']['resolved'] = False
        rc, receipts = self.edit(*items)
        self.assertEqual(rc, 0)
        self.assertEqual([(r['sent'], r['posted'], r['verified']) for r in receipts], [(False, False, True)] * 2)
        self.assertEqual([m for m in self.gh.mutations if m[0] == 'edit'], edits, 'no second edit')
        self.assertTrue(self.gh.threads['T10']['resolved'])

    def test_edit_that_does_not_read_back_is_not_verified(self):
        self.gh.review_comment(10, 'two points')
        self.gh.review_comment(55, 'deliberately', ME, thread='T10', parent=10)
        real = self.gh.rest
        self.gh.rest = lambda method, path, body, paginate: real(method, path, {'body': body['body'] + ' '} if method == 'PATCH' else body, paginate)
        rc, receipts = self.edit({'commentId': 10, 'replyId': 55, 'body': 'precisely', 'bodyDigest': reply.fnv1a('deliberately'),
                                  'originalDigest': reply.comment_digest.sha12('two points')})
        self.assertEqual((rc, receipts[0]['posted'], receipts[0]['verified'], receipts[0]['resolved']), (1, True, False, None))
        self.assertFalse(self.gh.threads['T10']['resolved'])

    def test_a_posting_or_edit_receipt_digest_settles_its_reply(self):
        """#56: a quoted reply's receipt digest is its text's, the one --inspect and --reuse read back."""
        self.gh.review_comment(10, 'two points')
        self.gh.issue_comment(20, 'three points')
        self.gh.add_review(30, 'outside the diff: x')
        texts = {10: 'not so', 20: '> a quote of our own\n\nnot so', 30: 'not so either'}
        rc, posted = self.run_script([{'commentId': c, 'body': t} for c, t in texts.items()])
        self.assertEqual(rc, 0, posted)
        rc, out = self.main('--inspect', *(f'{r["commentId"]}:{r["replyId"]}' for r in posted))
        self.assertEqual([(i['body'], i['bodyDigest']) for i in out['inspected']], [(t, reply.fnv1a(t)) for t in texts.values()])
        pairs = [{'commentId': r['commentId'], 'replyId': r['replyId'], 'bodyDigest': r['digest'],
                  'originalDigest': i['originalDigest']} for r, i in zip(posted, out['inspected'])]
        rc, receipts = self.reuse(*pairs)
        self.assertEqual((rc, [(r['verified'], r['digest']) for r in receipts]), (0, [(True, r['digest']) for r in posted]))
        rc, edited = self.edit(*({**p, 'body': 'reworded'} for p in pairs))
        self.assertEqual(rc, 0, edited)
        rc, receipts = self.reuse(*({**p, 'bodyDigest': r['digest']} for p, r in zip(pairs, edited)))
        self.assertEqual((rc, [r['verified'] for r in receipts]), (0, [True] * 3))

    def test_a_quoted_replys_whole_body_digest_from_before_56_needs_a_new_inspection(self):
        text = self.reworded()
        pair = {'commentId': 20, 'replyId': 901, 'originalDigest': reply.comment_digest.sha12('three points')}
        rc, receipts = self.reuse({**pair, 'bodyDigest': reply.fnv1a(self.QUOTE20 + text)})
        self.assertEqual((rc, receipts[0]['error']), (1, 'reply 901 was edited since the inspection'))
        rc, out = self.main('--inspect', '20:901')
        rc, receipts = self.reuse({**pair, 'bodyDigest': out['inspected'][0]['bodyDigest']})
        self.assertEqual((rc, receipts[0]['verified']), (0, True))
        self.assertEqual(self.gh.mutations, [])

    def test_bad_pairs_and_reuse_files_are_usage_errors(self):
        out = io.StringIO()
        with self.assertRaises(SystemExit) as e, redirect_stdout(out), redirect_stderr(io.StringIO()):
            reply.main(['--pr', str(PR), '--repo', REPO, '--inspect', '20-901'])
        self.assertEqual(e.exception.code, 2)
        self.assertEqual(list(json.loads(out.getvalue().strip().splitlines()[-1])), ['error'], 'a usage error ends stdout with an error line too')
        path = self.json_file({'reuses': [{'commentId': 20, 'replyId': 901, 'bodyDigest': 'x'}]})
        self.assertEqual(self.main('--reuse', path)[0], 2)
        dup = {'commentId': 20, 'replyId': 901, 'bodyDigest': 'x', 'originalDigest': 'y'}
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(self.main('--reuse', self.json_file({'reuses': [dup, dup]}))[0], 2)
        self.assertIn('commentId 20 listed twice', err.getvalue())
        with self.assertRaises(SystemExit):
            self.main('--reuse', path, '--inspect', '20:901')




DATA = Path(__file__).resolve().parent / 'data' / 'comment_digest'
RABBIT = reply.comment_digest.CODERABBIT
FOOTER = reply.comment_digest.FOOTER


def walkthroughs():
    """agentrc#556's CodeRabbit summary at 14:22:34Z, answered, and at 14:26:32Z, after our Trigger review tick, the
    rate-limit banner in the skip banner's place."""
    return tuple(json.loads((DATA / f'6976119728-{t}.json').read_text(encoding='utf-8'))['body'] for t in ('142234', '142632'))


class GhReadsTest(ReplyCase):
    """Our reply as gh reads it back: gh's sanitizer rewrites a cited `\\u001b` to `\\^[` (#461)."""
    BODY = 'Not so: the line escapes ESC as `\\u001b`.'
    reads = staticmethod(lambda out: out.replace(r'\\u001b', r'\\^['))  # as gh 2.103.3 rewrote #461's body

    def setUp(self):
        super().setUp()
        self.gh.reads = self.reads
        self.gh.review_comment(10)
        self.gh.issue_comment(20)

    def posts(self):
        return [m for m in self.gh.mutations if m[0].startswith('post')]

    def test_a_reply_citing_a_json_escape_is_verified_as_it_reads_back(self):
        rc, receipts = self.run_script([{'commentId': 10, 'body': self.BODY}, {'commentId': 20, 'body': self.BODY}])
        self.assertEqual(rc, 0, receipts)
        self.assertEqual([(r['replyId'], r['verified'], r['error']) for r in receipts], [(901, True, None), (902, True, None)])
        self.assertTrue(self.gh.threads['T10']['resolved'])

    def test_our_reply_citing_it_already_there_is_reused_and_never_posted_again(self):
        self.gh.review_comment(55, self.BODY, ME, thread='T10', parent=10)
        self.gh.issue_comment(56, reply.issue_body(self.gh.issue[20], self.BODY), ME)
        for second in (False, True):
            with self.subTest(secondAnswer=second):
                rc, receipts = self.run_script([{'commentId': 10, 'body': self.BODY, 'secondAnswer': second},
                                                {'commentId': 20, 'body': self.BODY, 'secondAnswer': second}])
                self.assertEqual(rc, 0, receipts)
                self.assertEqual([(r['replyId'], r['sent'], r['verified']) for r in receipts], [(55, False, True), (56, False, True)])
                self.assertEqual(self.posts(), [])

    def edit_to(self, now):
        """An edit of our reply 55, inspected as 'deliberately', to BODY, the reply reading `now` when it runs."""
        self.gh.review_comment(55, now, ME, thread='T10', parent=10)
        return self.edit({'commentId': 10, 'replyId': 55, 'body': self.BODY, 'bodyDigest': reply.fnv1a('deliberately'),
                          'originalDigest': reply.comment_digest.sha12('bot says')})

    def test_an_edit_citing_it_is_verified_as_it_reads_back(self):
        rc, receipts = self.edit_to('deliberately')
        self.assertEqual((rc, receipts[0]['posted'], receipts[0]['verified'], receipts[0]['error']), (0, True, True, None))

    def test_an_edit_citing_it_already_on_the_reply_is_not_made_again(self):
        rc, receipts = self.edit_to(self.BODY)
        self.assertEqual((rc, receipts[0]['sent'], receipts[0]['verified'], receipts[0]['error']), (0, False, True, None))
        self.assertEqual([m for m in self.gh.mutations if m[0] == 'edit'], [])


class EncodingTest(ReplyCase):
    def test_a_manifest_body_is_read_as_utf8(self):
        body = 'Fixed — naïve ✓ 修复 🙂'
        path = self.json_file({'replies': [{'commentId': 1, 'body': body, 'digest': reply.fnv1a(body)}]})
        self.assertEqual(reply.load_entries(path, 'replies', 'manifest', reply.check_reply)[0]['body'], body)

    def test_gh_output_is_read_as_utf8(self):
        real = subprocess.run
        with mock.patch.object(reply.subprocess, 'run', lambda argv, **kw: real([sys.executable, '-c', ECHO], **kw)):
            self.assertEqual(GH(['api'], '{"body": "é"}'), (0, '{"body": "é"} ✓ 修复', ''))

    def test_a_byte_gh_prints_that_is_not_utf8_is_replaced_not_raised(self):
        real = subprocess.run
        with mock.patch.object(reply.subprocess, 'run', lambda argv, **kw: real([sys.executable, '-c', STRAY], **kw)):
            self.assertEqual(GH(['api']), (1, 'ok �', 'err �'))

    def test_a_refusal_prints_utf8_whatever_the_console(self):
        path = self.json_file({'replies': [{'commentId': 1, 'body': '修复 🙂'}]})
        # PATH an empty dir: no gh to reach; and none of Python's own UTF-8 switches, so the script's is what is tested
        bare = os.path.join(self.tmp, 'bin')
        os.mkdir(bare)
        env = {**{k: v for k, v in os.environ.items() if k.upper() not in ('PATH', 'PYTHONUTF8', 'PYTHONIOENCODING')}, 'PATH': bare}
        done = subprocess.run([sys.executable, str(SCRIPT), '--pr', str(PR), '--repo', REPO, '--manifest', path], capture_output=True, env=env)
        self.assertEqual(done.returncode, 2)
        self.assertIn('修复 🙂', done.stderr.decode('utf-8'))


class CommentDigestTest(unittest.TestCase):
    """What CodeRabbit rewrites at the end of its own comment leaves the digest alone; nothing else does."""

    cd = reply.comment_digest

    def digest(self, body, author):
        return self.cd.digests(body, author)[0]

    def aliases(self, body, author):
        return self.cd.digests(body, author)[1:]

    def live(self, cid):
        return json.loads((DATA / f'{cid}.json').read_text(encoding='utf-8'))

    def test_live_comments_keep_the_digest_recorded_before_their_rewrite(self):
        # tinyusb#4055 and #3862: pr-babysit recorded these before CodeRabbit added a status, or flipped its footer to reply.
        # agentrc#556: 4612691321's second footer flipped to reply as well.
        for cid, before, now in (('4154162329', 'e2bfa191d40d', 'b8a6c31d627f'), ('4135986177', '679c9f9aaf47', 'd755e5bbc27a'),
                                 ('4612691321', 'ffa0e76dd6b9', '2d44ae043035')):
            c = self.live(cid)
            self.assertEqual(self.cd.sha12(c['body']), now)
            self.assertEqual(self.digest(c['body'], c['user']), before, cid)
            self.assertIn(now, self.aliases(c['body'], c['user']), cid)

    def test_every_supported_tail_digests_as_the_first_form(self):
        head = 'claim\n\n<!-- cr-comment:v1:abc -->\n\n'
        first = head + FOOTER.format('comment')
        statuses = ['', '\n\n✅ Addressed in commit a3f8bc8', '\n\n✅ Addressed in commits a3f8bc8 to 0123abcd',
                    '\n\n✅ Confirmed as addressed by @hathach']
        for word in ('comment', 'reply'):
            for status in statuses:
                for again in ('', f'\n\n{FOOTER.format("comment")}', f'\n\n{FOOTER.format("reply")}') if status else ('',):
                    body = head + FOOTER.format(word) + status + again
                    self.assertEqual(self.digest(body, RABBIT), self.cd.sha12(first), repr(body))
                    also = self.aliases(body, RABBIT)
                    self.assertNotIn(self.cd.sha12(first), also)
                    if body != first:
                        self.assertIn(self.cd.sha12(body), also, repr(body))
        self.assertEqual(self.aliases(first, RABBIT), [self.cd.sha12(head + FOOTER.format('reply'))])

    def test_anything_else_counts_as_it_is(self):
        footer = FOOTER.format('comment')
        for body, author in [
            ('claim\n\n' + footer + '\n', RABBIT),                                  # a byte after the structure
            ('claim\n\n' + footer + '\n\n✅ Addressed in commit xyz1234', RABBIT),   # not a SHA
            ('claim\n\n' + footer + '\n\n✅ Addressed soon', RABBIT),                # no known status
            ('```\n' + FOOTER.format('reply') + '\n```', RABBIT),                    # fenced
            ('claim\n\n' + FOOTER.format('reply'), 'greptile-apps[bot]'),           # another author
            ('<!-- greptile_summary -->\n\nsummary', 'greptile-apps[bot]'),
            (None, RABBIT),
        ]:
            self.assertEqual(self.digest(body, author), self.cd.sha12(body or ''), repr(body))
            self.assertEqual(self.aliases(body, author), [], repr(body))
        self.assertNotEqual(self.digest('claim\n\n' + footer, RABBIT), self.digest('claim edited\n\n' + footer, RABBIT))


class WalkthroughDigestTest(unittest.TestCase):
    """CodeRabbit's summary comment digests without the banners and checkboxes it swaps in and out (agentrc#556)."""

    cd = reply.comment_digest
    BOX = '> - [ ] <!-- {"checkboxId":"e9bb8d72-00e8-4f67-9cb2-caf3b22574fe"} --> Trigger review'

    def setUp(self):
        self.before, self.after = walkthroughs()

    def digest(self, body):
        return self.cd.digests(body, RABBIT)[0]

    def test_a_banner_only_edit_keeps_the_digest(self):
        self.assertNotEqual(self.before, self.after)
        self.assertEqual(self.digest(self.after), self.digest(self.before))
        self.assertEqual(self.digest(self.before.replace(self.BOX, '> - Running review...')), self.digest(self.before))
        self.assertIn(self.cd.sha12(self.after), self.cd.digests(self.after, RABBIT)[1:], 'the raw body, which a digest recorded before may be')

    def test_a_checkbox_only_edit_keeps_the_digest(self):
        self.assertIn(self.BOX, self.before)
        boxes = [self.BOX, '- [ ] <!-- {"checkboxId":"2708ad07-9f24-4260-9c11-7dc76a49f2e3"} -->',
                 '- [ ] <!-- {"checkboxId": "6ba7b810-9dad-11d1-80b4-00c04fd430c8"']
        for box in boxes:
            with self.subTest(box):
                self.assertIn(box, self.before)
                self.assertEqual(self.digest(self.before.replace(box, box.replace('[ ]', '[x]'))), self.digest(self.before))

    def test_an_approval_notice_or_a_moved_head_keeps_the_digest(self):
        notice = ('<!-- review_stack_entry_end -->\n<!-- approval_notice_start -->\n**Automatic approval withheld**\n\n'
                  '1 CodeRabbit review thread is still open.\n<!-- approval_notice_end -->\n')
        self.assertEqual(self.digest(self.before.replace('<!-- review_stack_entry_end -->\n', notice)), self.digest(self.before))
        self.assertIn('· previous review <code>7eb86</code>', self.before)
        self.assertEqual(self.digest(self.before.replace('· previous review <code>', '· up to <code>')), self.digest(self.before))

    def test_a_change_to_what_it_claims_changes_the_digest(self):
        for old, new in (('It applies RP2350 halt-first handling', 'It applies RP2040 halt-first handling'),
                         ('Linked Issues check', 'Linked Issue check'), ('The risk to merging is low.', 'The risk to merging is high.')):
            with self.subTest(old):
                self.assertIn(old, self.before)
                self.assertNotEqual(self.digest(self.before.replace(old, new)), self.digest(self.before))
                self.assertNotEqual(self.digest(self.after.replace(old, new)), self.digest(self.after))

    def test_only_coderabbits_summary_is_read_so(self):
        self.assertEqual(self.cd.digests(self.after, 'greptile-apps[bot]'), [self.cd.sha12(self.after)])
        quoted = 'a reply\n\n' + self.after
        self.assertEqual(self.cd.digests(quoted, RABBIT), [self.cd.sha12(quoted)])


class CanonicalReuseTest(ReplyCase):
    """--reuse reads a CodeRabbit comment under its canonical digest; one recorded before that rule needs a new inspection."""

    def test_reuse_settles_on_the_canonical_digest_only(self):
        first = 'two points\n\n' + FOOTER.format('comment')
        now = 'two points\n\n' + FOOTER.format('reply') + '\n\n✅ Addressed in commit a3f8bc8'
        sha12 = reply.comment_digest.sha12
        for recorded, verified in ((sha12(first), True), (sha12(now), False)):
            self.setUp()
            self.gh.review_comment(10, now, RABBIT)
            self.gh.review_comment(55, 'both answered', ME, thread='T10', parent=10)
            rc, receipts = self.reuse({'commentId': 10, 'replyId': 55, 'bodyDigest': reply.fnv1a('both answered'), 'originalDigest': recorded})
            self.assertEqual(receipts[0]['verified'], verified, recorded)
            self.assertEqual(self.gh.mutations, [('resolve', 'T10')] if verified else [])
        rc, out = self.main('--inspect', '10:55')
        self.assertEqual(out['inspected'][0]['originalDigest'], sha12(first))

    def test_reuse_on_a_summary_holds_over_a_banner_swap_not_over_a_claim_edit(self):
        before, after = walkthroughs()
        for now, verified in ((after, True), (after.replace('Linked Issues check', 'Linked Issue check'), False)):
            with self.subTest(verified=verified):
                self.setUp()
                self.gh.issue_comment(20, before, RABBIT)
                self.gh.issue_comment(56, reply.issue_body(self.gh.issue[20], 'answered'), ME)
                rc, out = self.main('--inspect', '20:56')
                pair = {k: out['inspected'][0][k] for k in ('commentId', 'replyId', 'bodyDigest', 'originalDigest')}
                self.gh.issue[20]['body'] = now
                rc, receipts = self.reuse(pair)
                self.assertEqual(receipts[0]['verified'], verified, receipts)
                if not verified:
                    self.assertIn('comment 20 was edited since the inspection', receipts[0]['error'])


if __name__ == '__main__':
    unittest.main()
