import importlib.util
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'skills/pr-babysit/scripts'))
spec = importlib.util.spec_from_file_location('coderabbit_trigger', ROOT / 'skills/pr-babysit/scripts/coderabbit_trigger.py')
trigger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trigger)
import harvest  # noqa: E402  the script's GET helpers, which call facts.run through harvest
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors  # noqa: E402
from test_pr_babysit_harvest import EVENT_614, HISTORY_614, SKIP_RUN_614, edits_page, summary_614, threads_page  # noqa: E402

HEAD = 'a' * 40
BOX = '> - [ ] <!-- {"checkboxId":"e9bb8d72-00e8-4f67-9cb2-caf3b22574fe"} --> 🔍 Trigger review'
BOT = 'coderabbitai[bot]'
SKIP = {'context': 'CodeRabbit', 'state': 'success', 'updated_at': '2026-10-12T11:41:10Z',
        'description': 'Review skipped: manual review required for this OSS repository'}
# #324: hathach/agentrc#323's head, which CodeRabbit skipped through a check run and no status.
SKIP_RUN = {'id': 12, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'skipped', 'started_at': '2026-10-12T11:41:09Z',
            'completed_at': '2026-10-12T11:41:10Z', 'output': {'title': 'Review skipped', 'summary': 'Result: Skipped - Review skipped'}}
# #530: hathach/agentrc#529's head, skipped by a check run whose title alone says manual review.
TITLED_RUN = dict(SKIP_RUN, output={'title': SKIP['description'], 'summary': 'Result: Skipped'})
NO_AUTO = 'This repository does not receive automatic reviews because it has fewer than 10 stars.'


def setUpModule():
    guard_survivors(__name__)


class Rig:
    """A fake `gh api`: the PR, the head's statuses and check runs and the PR's comments as GET pages (run), recording each
    PATCH (attempt)."""

    def __init__(self, statuses=(SKIP,), comments=None, head=HEAD, readback=None, checks=()):
        self.head, self.statuses, self.checks, self.patches, self.readback = head, list(statuses), list(checks), [], readback
        self.comments = comments if comments is not None else [{'id': 5, 'user': {'login': BOT}, 'body': f'summary\n{BOX}\nend'}]

    def attempt(self, *argv, input=None):
        assert argv[2:4] == ('-X', 'PATCH') and argv[-2:] == ('--input', '-'), argv
        body = json.loads(input)['body']
        self.patches.append(body)
        return 0, json.dumps({'body': self.readback if self.readback is not None else body}), ''

    def run(self, *argv, ok=(0,)):
        path = argv[-1]
        if path.endswith('/pulls/7'):
            return 0, json.dumps({'head': {'sha': self.head}})
        if '/statuses?' in path:
            return 0, json.dumps([self.statuses])
        if '/check-runs?' in path:
            return 0, json.dumps([{'check_runs': self.checks}])
        if '/comments?' in path:
            return 0, json.dumps([self.comments])
        raise trigger.Unusable(f'unexpected {path}')


class Trigger(unittest.TestCase):
    def run_with(self, rig, argv=('--pr', '7', '--head', HEAD, '--repo', 'o/r')):
        out = io.StringIO()
        with mock.patch.object(trigger, 'attempt', rig.attempt), mock.patch.object(harvest, 'run', rig.run), redirect_stdout(out):
            code = trigger.report(trigger.collect, list(argv), seal=True)
        return code, json.loads(out.getvalue())

    def test_an_unticked_box_on_a_skipped_head_is_ticked_and_read_back(self):
        rig = Rig()
        code, out = self.run_with(rig)
        self.assertEqual((code, out['outcome'], out['detail'], out['commentId']), (0, 'ticked', 'comment 5', 5))
        self.assertRegex(out['at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(rig.patches, [f'summary\n{BOX.replace("[ ]", "[x]", 1)}\nend'])

    def test_a_ticked_box_is_left_alone(self):
        rig = Rig(comments=[{'id': 5, 'user': {'login': BOT}, 'body': BOX.replace('[ ]', '[x]', 1)}])
        self.assertEqual(self.run_with(rig)[1], {'outcome': 'already', 'detail': 'comment 5', 'commentId': 5, 'at': mock.ANY, 'seal': mock.ANY})
        self.assertEqual(rig.patches, [])

    def test_nothing_is_edited_unless_coderabbit_skipped_this_head(self):
        cases = {'not the head': Rig(head='b' * 40), 'no status': Rig(statuses=()),
                 'reviewed': Rig(statuses=(dict(SKIP, description='Review completed'),)),
                 'newer status wins': Rig(statuses=(SKIP, dict(SKIP, state='pending', description='Review in progress',
                                                              updated_at='2026-10-12T11:42:00Z'))),
                 'a tie that reads differently': Rig(statuses=(SKIP, dict(SKIP, id=2, state='pending', description='Review in progress'))),
                 'undated': Rig(statuses=(dict(SKIP, updated_at=None),))}
        for what, rig in cases.items():
            with self.subTest(what):
                out = self.run_with(rig)[1]
                self.assertEqual(out['outcome'], 'notSkipped')
                self.assertNotIn('commentId', out)
                self.assertEqual(rig.patches, [])

    def test_a_check_run_skip_is_ticked_only_when_the_summary_says_manual_review(self):
        rig = Rig(statuses=(), checks=(SKIP_RUN,))
        self.assertEqual(self.run_with(rig)[1]['outcome'], 'ticked', 'its unticked box says it')
        self.assertEqual(len(rig.patches), 1)
        words = Rig(statuses=(), checks=(SKIP_RUN,), comments=[{'id': 5, 'user': {'login': BOT}, 'body': f'summary\n> {NO_AUTO}'}])
        code, out = self.run_with(words)
        self.assertEqual((out['outcome'], out['detail']), ('failed', '0 CodeRabbit comments hold one Trigger review box, not 1'),
                         'its words say it, and no box is left to tick')
        cases = {'another skip': Rig(statuses=(), checks=(SKIP_RUN,), comments=[{'id': 5, 'user': {'login': BOT}, 'body': 'summary'}]),
                 'a newer status': Rig(statuses=(dict(SKIP, description='Review completed', updated_at='2026-10-12T11:45:00Z'),), checks=(SKIP_RUN,)),
                 'a status that reads otherwise at its second': Rig(statuses=(dict(SKIP, state='pending', description='Review in progress'),),
                                                                    checks=(SKIP_RUN,)),
                 'a newer run in progress': Rig(statuses=(), checks=(SKIP_RUN, dict(SKIP_RUN, id=13, status='in_progress', conclusion=None,
                                                                                     started_at='2026-10-12T11:50:00Z', completed_at=None)))}
        for what, rig in cases.items():
            with self.subTest(what):
                out = self.run_with(rig)[1]
                self.assertEqual(out['outcome'], 'notSkipped', out)
                self.assertEqual(rig.patches, [])
        self.assertIn('check run skipped: Review skipped', self.run_with(cases['another skip'])[1]['detail'])

    def test_a_check_run_titled_manual_review_required_with_no_box_fails_its_tick(self):
        # #530: no box to tick, so the tick fails and the workflow falls back to its one request.
        rig = Rig(statuses=(), checks=(TITLED_RUN,), comments=[{'id': 5, 'user': {'login': BOT}, 'body': 'summary'}])
        out = self.run_with(rig)[1]
        self.assertEqual((out['outcome'], out['detail']), ('failed', '0 CodeRabbit comments hold one Trigger review box, not 1'))
        self.assertEqual(rig.patches, [])

    def test_failures(self):
        other = {'id': 6, 'user': {'login': 'someone'}, 'body': BOX}
        cases = {'no box': Rig(comments=[other]),
                 'two boxes': Rig(comments=[{'id': 5, 'user': {'login': BOT}, 'body': BOX}] * 2),
                 'read-back unticked': Rig(readback=BOX)}
        for what, rig in cases.items():
            with self.subTest(what):
                code, out = self.run_with(rig)
                self.assertEqual((code, out['outcome']), (0, 'failed'))
                self.assertNotIn('commentId', out)

    def test_an_unreadable_github_answer_is_an_error_line(self):
        rig = Rig()
        rig.run = lambda *argv, ok=(0,): (0, 'not json')
        code, out = self.run_with(rig)
        self.assertEqual(code, 2)
        self.assertIn('not JSON', out['error'])
        self.assertEqual(rig.patches, [])

    def test_a_short_sha_is_refused(self):
        code, out = self.run_with(Rig(), ('--pr', '7', '--head', 'abc', '--repo', 'o/r'))
        self.assertEqual(code, 2)
        self.assertIn('full SHA', out['error'])



LIMITED = {'bot': 'coderabbit', 'state': 'settled', 'kind': 'limited', 'sha': HEAD, 'reason': 'Review rate limited',
           'evidence': ["status success 'Review rate limited' at 2026-10-13T10:04:18Z", 'comment 5'], 'retryAt': '2026-10-13T10:55:19Z'}
NOW = '2026-10-13T11:00:00Z'


class RequestRig:
    """A fake `gh api` for --request: the PR, harvest.observe's reading, the PR's comments, and each POST of BODY with its
    read-back (BODY unless READBACK)."""

    def __init__(self, cr=LIMITED, observed=NOW, comments=(), state='open', head=HEAD, readback=None, post_code=0, later=None,
                 event_at='2026-10-13T09:00:00Z', body=trigger.REQUEST):
        self.cr, self.observed, self.comments, self.state, self.head, self.event_at = dict(cr), observed, list(comments), state, head, event_at
        self.later, self.pulls = later, 0  # later: the PR's (state, head) on the read just before posting
        self.body, self.readback, self.post_code, self.posts = body, body if readback is None else readback, post_code, []

    def observe(self, repo, n, reviewers, auto):
        assert (repo, n, reviewers, auto) == ('o/r', 7, ['coderabbit'], ['coderabbit'])
        return {'headSha': self.head, 'observedAt': self.observed, 'headEventAt': self.event_at, 'bots': [self.cr], 'comments': []}

    def attempt(self, *argv, input=None):
        assert argv[2:5] == ('-X', 'POST', 'repos/{owner}/{repo}/issues/7/comments') and argv[5:] == ('-f', f'body={self.body}'), argv
        self.posts.append(argv)
        return self.post_code, json.dumps({'id': 99, 'body': self.body}), 'boom' if self.post_code else ''

    def run(self, *argv, ok=(0,)):
        path = argv[-1]
        if path == 'nameWithOwner':
            return 0, json.dumps({'nameWithOwner': 'o/r'})
        if path.endswith('/pulls/7'):
            self.pulls += 1
            state, head = self.later if self.later and self.pulls > 1 else (self.state, self.head)
            return 0, json.dumps({'state': state, 'head': {'sha': head}})
        if path.endswith('/issues/comments/99'):
            return 0, json.dumps({'id': 99, 'body': self.readback, 'created_at': '2026-10-13T11:00:01Z'})
        if '/comments?' in path:
            return 0, json.dumps([self.comments])
        raise trigger.Unusable(f'unexpected {path}')


class Request(unittest.TestCase):
    def run_with(self, rig, *extra):
        out = io.StringIO()
        with mock.patch.object(trigger, 'attempt', rig.attempt), mock.patch.object(harvest, 'run', rig.run), \
                mock.patch.object(trigger, 'observe', rig.observe), redirect_stdout(out):
            code = trigger.report(trigger.collect, ['--pr', '7', '--head', HEAD, '--repo', 'o/r', '--request', *extra], seal=True)
        return code, json.loads(out.getvalue())

    def test_the_request_waits_a_minute_past_the_reset(self):
        for observed, outcome in (('2026-10-13T10:55:19Z', 'notDue'), ('2026-10-13T10:56:18Z', 'notDue'), ('2026-10-13T10:56:19Z', 'requested')):
            with self.subTest(observed):
                rig = RequestRig(observed=observed)
                self.assertEqual(self.run_with(rig)[1]['outcome'], outcome)
                self.assertEqual(len(rig.posts), outcome == 'requested')

    def test_an_unchanged_limit_is_asked_again_once_past_the_callers_deadline(self):
        first = {'id': 50, 'body': trigger.REQUEST, 'created_at': '2026-10-13T10:57:00Z'}
        later = '2026-10-13T11:57:00Z'
        for observed, outcome in (('2026-10-13T11:30:00Z', 'notDue'), ('2026-10-13T11:57:00Z', 'requested')):
            with self.subTest(observed):
                rig = RequestRig(observed=observed, comments=[first])
                code, out = self.run_with(rig, '--not-before', later)
                self.assertEqual((code, out['outcome'], out['retryAt']), (0, outcome, LIMITED['retryAt']), 'the line keeps CodeRabbit\'s own reset')
                self.assertEqual(len(rig.posts), outcome == 'requested', 'the request before the deadline is the last window\'s')
        second = dict(first, id=51, created_at='2026-10-13T11:57:30Z')
        rig = RequestRig(observed='2026-10-13T12:10:00Z', comments=[first, second])
        self.assertEqual(self.run_with(rig, '--not-before', later)[1]['outcome'], 'already')
        self.assertEqual(rig.posts, [])

    def test_a_reset_read_later_than_the_callers_deadline_still_waits_its_minute(self):
        moved = dict(LIMITED, retryAt='2026-10-13T11:40:00Z')
        for observed, outcome in (('2026-10-13T11:40:00Z', 'notDue'), ('2026-10-13T11:41:00Z', 'requested')):
            with self.subTest(observed):
                rig = RequestRig(cr=moved, observed=observed)
                self.assertEqual(self.run_with(rig, '--not-before', '2026-10-13T11:10:00Z')[1]['outcome'], outcome)
        mine = {'id': 52, 'body': trigger.REQUEST, 'created_at': '2026-10-13T11:41:00Z'}
        rig = RequestRig(cr=moved, observed='2026-10-13T11:50:00Z', comments=[mine])
        self.assertEqual(self.run_with(rig, '--not-before', '2026-10-13T11:10:00Z')[1]['outcome'], 'already')
        self.assertEqual(rig.posts, [])

    def test_a_limit_with_no_reset_is_asked_after_the_callers_deadline(self):
        rig = RequestRig(cr=dict(LIMITED, retryAt=None))
        code, out = self.run_with(rig, '--not-before', '2026-10-13T10:59:00Z')
        self.assertEqual((code, out['outcome'], out['retryAt']), (0, 'requested', None))
        rig = RequestRig(cr=dict(LIMITED, retryAt=None))
        self.assertEqual(self.run_with(rig, '--not-before', '2026-10-13T11:30:00Z')[1]['outcome'], 'notDue')
        self.assertEqual(rig.posts, [])

    def test_not_before_needs_request_and_a_utc_time(self):
        for argv in (['--not-before', '2026-10-13T11:00:00Z'], ['--request', '--not-before', '2026-10-13 11:00'], ['--request', '--not-before', 'soon'],
                     ['--request', '--not-before', '2026-02-30T11:00:00Z'], ['--request', '--not-before', '2026-10-13T11:00:00Z\n']):
            with self.subTest(argv):
                out, rig = io.StringIO(), RequestRig()
                with mock.patch.object(trigger, 'attempt', rig.attempt), mock.patch.object(harvest, 'run', rig.run), \
                        mock.patch.object(trigger, 'observe', rig.observe), redirect_stdout(out):
                    code = trigger.report(trigger.collect, ['--pr', '7', '--head', HEAD, '--repo', 'o/r', *argv], seal=True)
                self.assertEqual((code, rig.pulls, rig.posts), (2, 0, []), 'refused before any read')
                self.assertIn('--not-before', json.loads(out.getvalue())['error'])

    def test_a_reset_limit_is_asked_once_and_read_back(self):
        rig = RequestRig()
        code, out = self.run_with(rig)
        self.assertEqual((code, out['outcome'], out['detail'], out['commentId'], out['at']), (0, 'requested', 'comment 99', 99, '2026-10-13T11:00:01Z'))
        self.assertEqual(out['retryAt'], LIMITED['retryAt'])
        self.assertEqual(len(rig.posts), 1)

    def test_an_earlier_request_after_the_reset_is_not_repeated(self):
        mine = {'id': 50, 'body': '@coderabbitai review\n', 'created_at': '2026-10-13T10:56:00Z'}
        code, out = self.run_with(rig := RequestRig(comments=[mine]))
        self.assertEqual((out['outcome'], out['detail'], out['commentId'], out['at']), ('already', 'comment 50', 50, '2026-10-13T10:56:00Z'))
        self.assertEqual(rig.posts, [])
        before = dict(mine, created_at='2026-10-13T10:50:00Z')
        self.assertEqual(self.run_with(RequestRig(comments=[before]))[1]['outcome'], 'requested', 'one asked before the reset was rate-limited too')

    def test_nothing_is_posted_before_the_reset_or_without_one(self):
        later = dict(LIMITED, retryAt='2026-10-13T11:20:00Z')
        for what, rig, retry in (('extended after the harvest', RequestRig(cr=later), '2026-10-13T11:20:00Z'),
                                 ('no reset time', RequestRig(cr=dict(LIMITED, retryAt=None)), None)):
            with self.subTest(what):
                code, out = self.run_with(rig)
                self.assertEqual((code, out['outcome'], out['retryAt']), (0, 'notDue', retry))
                self.assertNotIn('commentId', out)
                self.assertEqual(rig.posts, [])

    def test_nothing_is_posted_unless_limited_on_the_open_head(self):
        cases = {'closed': RequestRig(state='closed'), 'another head': RequestRig(head='b' * 40),
                 'working': RequestRig(cr=dict(LIMITED, state='working', kind=None, retryAt=None)),
                 'paused': RequestRig(cr=dict(LIMITED, kind='paused', retryAt=None))}
        for what, rig in cases.items():
            with self.subTest(what):
                code, out = self.run_with(rig)
                self.assertEqual((code, out['outcome'], out['retryAt']), (0, 'notLimited', None))
                self.assertEqual(rig.posts, [])

    def test_a_pr_closed_or_pushed_during_the_reads_is_not_asked_about(self):
        for what, later in (('closed', ('closed', HEAD)), ('pushed', ('open', 'b' * 40))):
            with self.subTest(what):
                rig = RequestRig(later=later)
                code, out = self.run_with(rig)
                self.assertEqual((code, out['outcome']), (0, 'notLimited'))
                self.assertEqual(rig.posts, [])

    def test_a_manual_review_skip_no_tick_asked_for_is_asked_once_by_comment(self):
        # #274: hathach/agentrc#300's head, whose refreshed summary held no Trigger review box.
        skip = dict(LIMITED, kind='skipped', reason=SKIP['description'], retryAt=None)
        cases = {'no box': [], 'an unticked box, its tick failed': [{'id': 5, 'user': {'login': BOT}, 'body': BOX, 'updated_at': NOW}],
                 "an older head's request": [{'id': 50, 'body': '@coderabbitai review', 'created_at': '2026-10-13T08:00:00Z'}]}
        for what, comments in cases.items():
            with self.subTest(what):
                code, out = self.run_with(rig := RequestRig(cr=skip, comments=comments))
                self.assertEqual((code, out['outcome'], out['commentId'], out['retryAt']), (0, 'requested', 99, None))
                self.assertEqual(len(rig.posts), 1)
        ticked = {'id': 5, 'user': {'login': BOT}, 'body': BOX.replace('[ ]', '[x]'), 'updated_at': '2026-10-13T10:00:00Z'}
        mine = {'id': 51, 'body': '@coderabbitai review', 'created_at': '2026-10-13T09:30:00Z'}
        at_event = dict(mine, id=52, created_at='2026-10-13T09:00:00Z')
        for what, comments, want in (('a ticked box', [ticked], (5, '2026-10-13T10:00:00Z')), ('a request after the head event', [mine], (51, mine['created_at'])),
                                     ("a request at the head event's second", [at_event], (52, at_event['created_at']))):
            with self.subTest(what):
                code, out = self.run_with(rig := RequestRig(cr=skip, comments=comments))
                self.assertEqual((out['outcome'], out['commentId'], out['at']), ('already', *want), 'never a second ask on the head')
                self.assertEqual(rig.posts, [])
        code, out = self.run_with(rig := RequestRig(cr=skip, comments=[mine], event_at=None))
        self.assertEqual((out['outcome'], out['phase']), ('failed', 'read'), 'a request it cannot place')
        self.assertEqual(rig.posts, [])
        self.assertEqual(self.run_with(RequestRig(cr=skip, event_at=None))[1]['outcome'], 'requested', 'none to place')
        other = dict(skip, reason='check run skipped: Review skipped')
        self.assertEqual(self.run_with(rig := RequestRig(cr=other))[1]['outcome'], 'notLimited', 'another skip is not asked about')
        self.assertEqual(rig.posts, [])

    def test_a_check_run_titled_manual_review_required_is_asked_once_by_comment(self):
        # #530: the recheck reads the head as harvest.py does, so a title-only skip with no box is asked about.
        summary = {'id': 6, 'user': {'login': BOT}, 'body': 'summary, no box', 'updated_at': NOW}
        skip = harvest.coderabbit(HEAD, [], [TITLED_RUN], [summary], '2026-10-12T11:00:00Z')
        code, out = self.run_with(rig := RequestRig(cr=skip, comments=[summary]))
        self.assertEqual((code, out['outcome'], out['commentId']), (0, 'requested', 99))
        self.assertEqual(len(rig.posts), 1)
        mine = {'id': 51, 'body': '@coderabbitai review', 'created_at': '2026-10-13T09:30:00Z'}
        code, out = self.run_with(rig := RequestRig(cr=skip, comments=[summary, mine]))
        self.assertEqual((out['outcome'], out['commentId']), ('already', 51), 'never a second ask on the head')
        self.assertEqual(rig.posts, [])
        code, out = self.run_with(rig := RequestRig(cr=skip, comments=[summary, mine], head='b' * 40))
        self.assertEqual(out['outcome'], 'notLimited', 'a changed head is not asked about here')
        self.assertEqual(rig.posts, [])

    def test_a_failed_review_of_the_head_is_asked_once_by_comment(self):
        # #499: a CodeRabbit check run completed neutral, titled Review failed.
        failed = dict(LIMITED, kind='failed', reason='check run: Review failed', retryAt=None)
        ticked = {'id': 5, 'user': {'login': BOT}, 'body': BOX.replace('[ ]', '[x]'), 'updated_at': '2026-10-13T10:00:00Z'}
        older = {'id': 50, 'body': '@coderabbitai review', 'created_at': '2026-10-13T08:00:00Z'}
        for what, comments in (('nothing asked', []), ('a box ticked before the review failed', [ticked]), ("an older head's request", [older])):
            with self.subTest(what):
                code, out = self.run_with(rig := RequestRig(cr=failed, comments=comments))
                self.assertEqual((code, out['outcome'], out['commentId'], out['retryAt']), (0, 'requested', 99, None))
                self.assertNotIn('full', out, 'an incremental ask')
                self.assertEqual(len(rig.posts), 1)
        mine = dict(older, id=51, created_at='2026-10-13T09:30:00Z')
        code, out = self.run_with(rig := RequestRig(cr=failed, comments=[mine]))
        self.assertEqual((out['outcome'], out['commentId']), ('already', 51), 'never a second ask on the head')
        self.assertEqual(rig.posts, [])
        code, out = self.run_with(rig := RequestRig(cr=failed, comments=[mine], event_at=None))
        self.assertEqual((out['outcome'], out['phase']), ('failed', 'read'), 'a request it cannot place')
        self.assertEqual(rig.posts, [])

    def test_a_no_files_to_review_skip_is_asked_once_for_a_full_review_never_by_its_box(self):
        # #577: adafruit/Adafruit_TinyUSB_Arduino#637's adopted base merge 693f5f6e, its check run skipped.
        run_ = {'id': 1, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'skipped', 'started_at': '2026-10-13T08:35:58Z',
                'completed_at': '2026-10-13T08:35:59Z', 'output': {'title': 'No files to review', 'summary': 'Result: Skipped - No files to review'}}
        unticked = {'id': 5, 'user': {'login': BOT}, 'body': BOX, 'updated_at': '2026-10-13T08:00:00Z'}
        ticked = dict(unticked, body=BOX.replace('[ ]', '[x]'), updated_at='2026-10-13T10:00:00Z')
        skip = harvest.coderabbit(HEAD, [], [run_], [unticked], '2026-10-13T08:35:00Z')
        self.assertEqual((skip['state'], skip['kind'], skip['reason']), ('settled', 'skipped', 'check run skipped: No files to review'))
        older = {'id': 50, 'body': '@coderabbitai full review', 'created_at': '2026-10-13T08:00:00Z'}
        # An incremental `@coderabbitai review` reviews from the last reviewed commit: it would answer the same skip.
        incremental = {'id': 49, 'body': '@coderabbitai review', 'created_at': '2026-10-13T09:30:00Z'}
        for what, comments in (('nothing asked', []), ('a ticked box, which asks no review here', [ticked]), ("an older head's request", [older]),
                               ('an incremental request on the head', [incremental])):
            with self.subTest(what):
                code, out = self.run_with(rig := RequestRig(cr=skip, comments=comments, body=trigger.FULL_REQUEST))
                self.assertEqual((code, out['outcome'], out['commentId'], out['retryAt'], out['full']), (0, 'requested', 99, None, True))
                self.assertEqual(len(rig.posts), 1)
        mine = dict(older, id=51, created_at='2026-10-13T09:30:00Z')
        code, out = self.run_with(rig := RequestRig(cr=skip, comments=[mine], body=trigger.FULL_REQUEST))
        self.assertEqual((out['outcome'], out['commentId'], out['full']), ('already', 51, True), 'never a second ask on the head')
        self.assertEqual(rig.posts, [])
        code, out = self.run_with(rig := RequestRig(cr=skip, comments=[mine], event_at=None, body=trigger.FULL_REQUEST))
        self.assertEqual((out['outcome'], out['phase']), ('failed', 'read'), 'a request it cannot place')
        self.assertEqual(rig.posts, [])
        code, out = self.run_with(rig := RequestRig(cr=skip, body=trigger.FULL_REQUEST, readback=trigger.REQUEST))
        self.assertEqual((out['outcome'], out['phase']), ('failed', 'post'), 'read back as the incremental ask, not ours')
        code, out = self.run_with(rig := RequestRig(cr=skip, head='b' * 40))
        self.assertEqual(out['outcome'], 'notLimited', 'a changed head is not asked about here')
        self.assertEqual(rig.posts, [])

    def test_a_full_review_ask_that_hit_the_limit_is_asked_again_in_full(self):
        # A no-files skip asked in full, then limited: an incremental retry would meet the same skip, and its full ask
        # standing after the head event would then read as already asked.
        full_ask = {'id': 50, 'body': trigger.FULL_REQUEST, 'created_at': '2026-10-13T09:30:00Z'}
        for what, event_at in (('after the head event', '2026-10-13T09:00:00Z'), ('an unknown head event', None)):
            with self.subTest(what):
                code, out = self.run_with(rig := RequestRig(comments=[full_ask], event_at=event_at, body=trigger.FULL_REQUEST))
                self.assertEqual((code, out['outcome'], out['commentId'], out['retryAt'], out['full']), (0, 'requested', 99, LIMITED['retryAt'], True))
                self.assertEqual(len(rig.posts), 1)
        again = dict(full_ask, id=51, created_at='2026-10-13T10:57:00Z')
        code, out = self.run_with(rig := RequestRig(comments=[full_ask, again], body=trigger.FULL_REQUEST))
        self.assertEqual((out['outcome'], out['commentId'], out['full']), ('already', 51, True), 'one full ask past the reset stands')
        self.assertEqual(rig.posts, [])
        older = dict(full_ask, created_at='2026-10-13T08:00:00Z')
        code, out = self.run_with(rig := RequestRig(comments=[older]))
        self.assertEqual((out['outcome'], out['commentId']), ('requested', 99), "an older head's full ask leaves the retry incremental")
        self.assertNotIn('full', out)
        incremental = {'id': 52, 'body': trigger.REQUEST, 'created_at': '2026-10-13T09:45:00Z'}
        code, out = self.run_with(rig := RequestRig(comments=[full_ask, incremental]))
        self.assertEqual(out['outcome'], 'requested', 'the newest ask on the head is the one the limit answered')
        self.assertNotIn('full', out)

    def test_a_failed_or_unconfirmed_post_is_failed_with_its_limit(self):
        for what, rig in (('post failed', RequestRig(post_code=1)), ('read back differs', RequestRig(readback='something else'))):
            with self.subTest(what):
                code, out = self.run_with(rig)
                self.assertEqual((code, out['outcome'], out['retryAt'], out['phase']), (0, 'failed', None, 'post'), 'it may have posted')
                self.assertNotIn('commentId', out)
                self.assertIsInstance(out['detail'], str)

    @mock.patch.object(harvest.gh_retry.time, 'sleep')  # lib/gh_retry.py's waits before a failed read is made again
    def test_a_read_that_fails_before_the_post_says_nothing_was_posted(self, _sleep):
        # #276: a 503 on the pull read, which comes before the POST.
        rig = RequestRig()

        def unavailable(*argv, ok=(0,)):
            raise trigger.Unusable('gh api repos/{owner}/{repo}/pulls/7: gh: HTTP 503')
        rig.run = unavailable
        code, out = self.run_with(rig)
        self.assertEqual((code, out['outcome'], out['phase'], out['detail']), (0, 'failed', 'read', 'gh api repos/{owner}/{repo}/pulls/7: gh: HTTP 503'))
        self.assertEqual(rig.posts, [])
        mine = {'id': 50, 'body': '@coderabbitai review', 'created_at': '2026-10-13T10:56:00Z'}
        self.assertEqual(self.run_with(retry := RequestRig(comments=[mine]))[1]['outcome'], 'already', 'a retry still finds a standing request first')
        self.assertEqual(retry.posts, [])
        self.assertNotIn('phase', self.run_with(RequestRig())[1], 'only a failed line has a phase')


class LimitDatedByItsEditHistory(unittest.TestCase):
    """#615 through harvest.observe: hathach/agentrc#614's edited notice is asked about only past its reset plus a minute."""

    class Clock(datetime):
        at = None

        @classmethod
        def now(cls, tz=None):
            return cls.at

    class Rig(RequestRig):
        """RequestRig's POST and read-back, with the reads harvest.observe makes of hathach/agentrc#614's head."""

        def run(self, *argv, ok=(0,)):
            args, path = argv[1:], argv[-1]
            if args[:2] == ('api', 'graphql'):
                return 0, json.dumps(edits_page(HISTORY_614) if args[3] == f'query={harvest.EDITS_QUERY}' else threads_page([]))
            if args[:2] == ('pr', 'view'):
                return 0, json.dumps({'headRefOid': HEAD, 'headRefName': 'fix', 'headRepository': {'name': 'r'}, 'author': {'login': 'alice'}})
            pages = {'/statuses?': [], '/check-runs?': {'check_runs': [SKIP_RUN_614]}, '/issues/7/comments?': [summary_614()],
                     '/pulls/7/reviews?': [], '/pulls/7/comments?': []}
            got = next((v for k, v in pages.items() if k in path), None)
            return (0, json.dumps([got])) if got is not None else super().run(*argv, ok=ok)

    def test_the_request_is_posted_after_the_deadline_and_never_before(self):
        for now, outcome in (('2026-12-05T19:09:54Z', 'notDue'), ('2026-12-05T19:10:00Z', 'requested')):
            with self.subTest(now):
                rig = self.Rig()
                self.Clock.at = datetime.fromisoformat(now.replace('Z', '+00:00'))
                out = io.StringIO()
                with mock.patch.object(harvest, 'run', rig.run), mock.patch.object(trigger, 'attempt', rig.attempt), \
                        mock.patch.object(harvest, 'head_event', return_value=(EVENT_614, 'run 1')), \
                        mock.patch.object(harvest, 'datetime', self.Clock), redirect_stdout(out):
                    code = trigger.report(trigger.collect, ['--pr', '7', '--head', HEAD, '--repo', 'o/r', '--request'], seal=True)
                got = json.loads(out.getvalue())
                self.assertEqual((code, got['outcome'], got['retryAt']), (0, outcome, '2026-12-05T19:08:55Z'), got)
                self.assertEqual(len(rig.posts), outcome == 'requested')


if __name__ == '__main__':
    unittest.main()
