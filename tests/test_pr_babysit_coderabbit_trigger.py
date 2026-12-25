import errno
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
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
from helpers import guard_survivors, tmpdir  # noqa: E402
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
    # No test's --request writes this host's own turn records.
    state = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(state.cleanup)
    unittest.enterModuleContext(mock.patch.dict(os.environ, {'XDG_STATE_HOME': state.name}))


class Rig:
    """A fake `gh api`: the PR, the head's statuses and check runs and the PR's comments as GET pages (run), recording each
    PATCH (attempt), which answers PATCHED when given. LATER is the PR's (state, head) on the read just before the PATCH,
    FRESH the box comment as it reads then."""

    def __init__(self, statuses=(SKIP,), comments=None, head=HEAD, readback=None, checks=(), pr=7, later=None, fresh=None, patched=None):
        self.head, self.statuses, self.checks, self.patches, self.readback = head, list(statuses), list(checks), [], readback
        self.comments = comments if comments is not None else [{'id': 5, 'user': {'login': BOT}, 'body': f'summary\n{BOX}\nend'}]
        self.pr, self.later, self.fresh, self.patched, self.pulls, self.gets = pr, later, fresh, patched, 0, 0

    def attempt(self, *argv, input=None):
        assert argv[2:4] == ('-X', 'PATCH') and argv[-2:] == ('--input', '-'), argv
        body = json.loads(input)['body']
        self.patches.append(body)
        return self.patched or (0, json.dumps({'body': self.readback if self.readback is not None else body}), '')

    def run(self, *argv, ok=(0,)):
        path = argv[-1]
        if path.endswith(f'/pulls/{self.pr}'):
            self.pulls += 1
            state, head = self.later if self.later and self.pulls > 1 else ('open', self.head)
            return 0, json.dumps({'state': state, 'head': {'sha': head}})
        if '/issues/comments/' in path:
            self.gets += 1
            return 0, json.dumps(self.fresh or next(c for c in self.comments if str(c['id']) == path.rsplit('/', 1)[1]))
        if '/statuses?' in path:
            return 0, json.dumps([self.statuses])
        if '/check-runs?' in path:
            return 0, json.dumps([{'check_runs': self.checks}])
        if '/comments?' in path:
            return 0, json.dumps([self.comments])
        raise trigger.Unusable(f'unexpected {path}')


def ran(rig, argv, turns=None, clock=None):
    """(exit status, the line) of the script with ARGV against RIG, by the turn record under TURNS, else a new empty one, at
    CLOCK when given."""
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as fresh, mock.patch.dict(os.environ, {'XDG_STATE_HOME': turns or fresh}), \
            mock.patch.object(trigger, 'clock', (lambda: harvest.stamp(clock)) if clock else trigger.clock), \
            mock.patch.object(trigger, 'attempt', rig.attempt), mock.patch.object(harvest, 'run', rig.run), \
            mock.patch.object(trigger, 'observe', getattr(rig, 'observe', trigger.observe)), redirect_stdout(out):
        code = trigger.report(trigger.collect, list(argv), seal=True)
    return code, json.loads(out.getvalue())


def ticked(rig, argv=None, turns=None, clock=None):
    """(exit status, the line) of a tick on RIG's PR."""
    return ran(rig, argv or ('--pr', str(rig.pr), '--head', HEAD, '--repo', 'o/r'), turns, clock)


class Trigger(unittest.TestCase):
    run_with = staticmethod(ticked)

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
        self.assertEqual((out['outcome'], out['phase'], out['detail']), ('failed', 'box', '0 CodeRabbit comments hold one Trigger review box, not 1'),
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
        self.assertEqual((out['outcome'], out['phase'], out['detail']), ('failed', 'box', '0 CodeRabbit comments hold one Trigger review box, not 1'))
        self.assertEqual(rig.patches, [])

    def test_failures(self):
        other = {'id': 6, 'user': {'login': 'someone'}, 'body': BOX}
        cases = {'no box': (Rig(comments=[other]), 'box'),
                 'two boxes': (Rig(comments=[{'id': 5, 'user': {'login': BOT}, 'body': BOX}] * 2), 'box'),
                 'read-back unticked': (Rig(readback=BOX), 'post')}
        for what, (rig, phase) in cases.items():
            with self.subTest(what):
                code, out = self.run_with(rig)
                self.assertEqual((code, out['outcome'], out['phase']), (0, 'failed', phase))
                self.assertNotIn('commentId', out)

    def test_a_github_answer_it_cannot_read_failed_before_the_edit(self):
        for answer, why in (('not json', 'not JSON'), ('{}', 'a shape coderabbit_trigger.py does not read')):
            for ask in (ticked, requested):
                with self.subTest(answer, ask=ask.__name__):
                    rig = Rig() if ask is ticked else RequestRig()
                    rig.run = lambda *argv, ok=(0,): (0, answer)
                    code, out = ask(rig)
                    self.assertEqual((code, out['outcome'], out['phase']), (0, 'failed', 'read'))
                    self.assertIn(why, out['detail'])

    def test_a_short_sha_is_refused(self):
        code, out = self.run_with(Rig(), ('--pr', '7', '--head', 'abc', '--repo', 'o/r'))
        self.assertEqual(code, 2)
        self.assertIn('full SHA', out['error'])



LIMITED = {'bot': 'coderabbit', 'state': 'settled', 'kind': 'limited', 'sha': HEAD, 'reason': 'Review rate limited',
           'evidence': ["status success 'Review rate limited' at 2026-10-13T10:04:18Z", 'comment 5'], 'retryAt': '2026-10-13T10:55:19Z'}
SKIPPED = dict(LIMITED, kind='skipped', reason=SKIP['description'], retryAt=None)
TICKED = BOX.replace('[ ]', '[x]', 1)
NOW = '2026-10-13T11:00:00Z'


class RequestRig:
    """A fake `gh api` for --request: the PR, harvest.observe's reading, the PR's comments, and each POST of BODY with its
    read-back (BODY unless READBACK). TURNS is the state home holding the owner's turn record, a new empty one for each
    run unless given; SENT the time the request is sent, OBSERVED unless given."""

    def __init__(self, cr=LIMITED, observed=NOW, comments=(), state='open', head=HEAD, readback=None, post_code=0, later=None,
                 event_at='2026-10-13T09:00:00Z', body=trigger.REQUEST, turns=None, pr=7, posted_at='2026-10-13T11:00:01Z', sent=None, err='boom'):
        self.cr, self.observed, self.comments, self.state, self.head, self.event_at = dict(cr), observed, list(comments), state, head, event_at
        self.turns, self.pr, self.posted_at, self.sent, self.err = turns, pr, posted_at, sent, err
        self.later, self.pulls, self.lists = later, 0, 0  # later: the PR's (state, head) on the read just before posting
        self.body, self.readback, self.post_code, self.posts = body, body if readback is None else readback, post_code, []

    def observe(self, repo, n, reviewers, auto):
        assert (repo, n, reviewers, auto) == ('o/r', self.pr, ['coderabbit'], ['coderabbit'])
        return {'headSha': self.head, 'observedAt': self.observed, 'headEventAt': self.event_at, 'bots': [self.cr], 'comments': []}

    def attempt(self, *argv, input=None):
        assert argv[2:5] == ('-X', 'POST', f'repos/{{owner}}/{{repo}}/issues/{self.pr}/comments') and argv[5:] == ('-f', f'body={self.body}'), argv
        self.posts.append(argv)
        return self.post_code, json.dumps({'id': 99, 'body': self.body}), self.err if self.post_code else ''

    def run(self, *argv, ok=(0,)):
        path = argv[-1]
        if path == 'nameWithOwner':
            return 0, json.dumps({'nameWithOwner': 'o/r'})
        if path.endswith(f'/pulls/{self.pr}'):
            self.pulls += 1
            state, head = self.later if self.later and self.pulls > 1 else (self.state, self.head)
            return 0, json.dumps({'state': state, 'head': {'sha': head}})
        if path.endswith('/issues/comments/99'):
            return 0, json.dumps({'id': 99, 'body': self.readback, 'created_at': self.posted_at})
        if '/comments?' in path:
            self.lists += 1
            return 0, json.dumps([self.comments])
        raise trigger.Unusable(f'unexpected {path}')


def requested(rig, *extra):
    """(exit status, the line) of --request on RIG's PR."""
    return ran(rig, ['--pr', str(rig.pr), '--head', HEAD, '--repo', 'o/r', '--request', *extra], rig.turns, rig.sent or rig.observed)


class Request(unittest.TestCase):
    def run_with(self, rig, *extra):
        return requested(rig, *extra)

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


class Turns(unittest.TestCase):
    """#664: launches on one host share the owner's turn record, so one asks in a window, in the order they began waiting.
    LIMITED's reset is 10:55:19, so a PR's own clock lets it ask from 10:56:19."""

    def setUp(self):
        home = tmpdir(self)
        self.turns, self.record = str(home), home / 'agentrc/pr-babysit/coderabbit/o.json'

    def at(self, clock, pr=7, **rig):
        """(the line, the rig) of PR's --request observed at CLOCK on 2026-10-13."""
        rig = RequestRig(observed=f'2026-10-13T{clock}Z', pr=pr, turns=self.turns, posted_at=f'2026-10-13T{clock}Z', **rig)
        code, out = requested(rig)
        self.assertEqual(code, 0, out)
        return out, rig

    def tick(self, clock, pr=7, **rig):
        """(the line, the rig) of PR's tick at CLOCK on 2026-10-13."""
        rig = Rig(pr=pr, **rig)
        code, out = ticked(rig, turns=self.turns, clock=f'2026-10-13T{clock}Z')
        self.assertEqual(code, 0, out)
        return out, rig

    def asked(self):
        return json.loads(self.record.read_text())['asked']

    def entry(self, pr=7):
        return json.loads(self.record.read_text())['entries'][f'o/r#{pr}']

    def test_a_call_before_the_reset_registers_the_wait_and_reads_no_comment(self):
        out, rig = self.at('10:10:00')
        self.assertEqual((out['outcome'], out['again'], out['retryAt']), ('notDue', '2026-10-13T10:56:19Z', LIMITED['retryAt']))
        self.assertEqual((rig.posts, rig.pulls, rig.lists), ([], 1, 0), 'the PR is read once, as open at the head')
        entry = json.loads(self.record.read_text())['entries']['o/r#7']
        self.assertEqual(entry, {'head': HEAD, 'joined': '2026-10-13T10:10:00Z', 'seen': '2026-10-13T10:10:00Z',
                                 'due': '2026-10-13T10:56:19Z', 'again': '2026-10-13T10:56:19Z'})
        self.assertIsNone(self.asked())

    def test_one_pr_asks_in_a_window_and_the_next_in_the_next(self):
        self.assertEqual(self.at('10:10:00', pr=7)[0]['again'], '2026-10-13T10:56:19Z')
        self.assertEqual(self.at('10:20:00', pr=8)[0]['again'], '2026-10-13T11:01:19Z', 'a grace behind PR 7')
        first, rig = self.at('10:56:30', pr=7)
        self.assertEqual((first['outcome'], first['again'], len(rig.posts)), ('requested', '2026-10-13T11:57:30Z', 1))
        self.assertEqual(self.asked(), {'at': '2026-10-13T10:56:30Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': 99})
        waits, rig = self.at('11:01:19', pr=8)
        self.assertEqual((waits['outcome'], waits['again'], rig.posts), ('notDue', '2026-10-13T12:02:30Z', []))
        self.assertEqual(rig.lists, 0, "in another head's window its comments are not read")
        self.assertIn("this host's launches ask in turn", waits['detail'])
        self.assertNotIn('commentId', waits)
        # PR 7 was reviewed and never calls again: a grace past its time, PR 8 asks.
        self.assertEqual(self.at('12:02:29', pr=8)[0]['outcome'], 'notDue')
        second, rig = self.at('12:02:30', pr=8)
        self.assertEqual((second['outcome'], second['again'], len(rig.posts)), ('requested', '2026-10-13T13:03:30Z', 1))

    def test_a_refused_front_asks_again_before_the_pr_behind_it(self):
        self.at('10:10:00', pr=7)
        self.at('10:20:00', pr=8)
        self.at('10:56:30', pr=7)
        self.at('11:01:19', pr=8)
        refused = dict(LIMITED, retryAt='2026-10-13T11:40:00Z')
        again, rig = self.at('11:57:30', pr=7, cr=refused)
        self.assertEqual((again['outcome'], len(rig.posts)), ('requested', 1))
        self.assertEqual(self.at('12:02:30', pr=8)[0]['outcome'], 'notDue')

    def test_a_front_that_stays_silent_is_passed_a_grace_later(self):
        self.at('10:10:00', pr=7)
        self.at('10:20:00', pr=8)
        self.assertEqual(self.at('11:01:18', pr=8)[0]['outcome'], 'notDue')
        out, rig = self.at('11:01:19', pr=8)
        self.assertEqual((out['outcome'], len(rig.posts)), ('requested', 1))
        self.assertEqual(self.at('11:02:00', pr=7)[0]['outcome'], 'notDue', 'the window is spent')

    def test_a_late_front_claims_a_window_nobody_took(self):
        self.at('10:10:00', pr=7)
        self.at('10:20:00', pr=8)
        out, rig = self.at('11:30:00', pr=7)
        self.assertEqual((out['outcome'], len(rig.posts)), ('requested', 1))

    def test_a_request_standing_in_the_window_spends_it_for_the_others(self):
        typed = {'id': 50, 'body': trigger.REQUEST, 'created_at': '2026-10-13T10:57:00Z'}
        self.at('10:10:00', pr=7)
        self.at('10:20:00', pr=8)
        out, rig = self.at('10:58:00', pr=7, comments=[typed])
        self.assertEqual((out['outcome'], out['commentId'], out['again'], rig.posts), ('already', 50, '2026-10-13T11:58:00Z', []))
        self.assertEqual(self.asked(), {'at': '2026-10-13T10:57:00Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': 50})
        self.assertEqual(self.at('11:01:19', pr=8)[0]['outcome'], 'notDue')
        # A rerun finds the same comment and moves no claim back.
        self.at('10:59:00', pr=7, comments=[typed])
        self.assertEqual(self.asked()['at'], '2026-10-13T10:57:00Z')

    def test_the_newest_of_several_standing_requests_dates_the_claim(self):
        typed = [{'id': 50 + n, 'body': trigger.REQUEST, 'created_at': f'2026-10-13T{clock}Z'} for n, clock in enumerate(('10:57:00', '11:50:00'))]
        out, _ = self.at('11:51:00', comments=typed)
        self.assertEqual((out['outcome'], out['commentId'], out['again']), ('already', 50, '2026-10-13T12:51:00Z'))
        self.assertEqual(self.asked(), {'at': '2026-10-13T11:50:00Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': 51})

    def test_a_claim_is_dated_when_the_request_is_sent_not_when_the_head_was_observed(self):
        out, _ = self.at('10:56:30', sent='2026-10-13T11:20:00Z', post_code=1)
        self.assertEqual((out['outcome'], out['phase']), ('failed', 'post'))
        self.assertEqual(self.asked()['at'], '2026-10-13T11:20:00Z')
        self.assertEqual(self.at('12:25:59', pr=8)[0]['again'], '2026-10-13T12:31:00Z', 'an hour, the margin and two graces on')

    def test_a_post_the_budget_never_let_start_posted_nothing_and_spends_no_window(self):
        self.at('10:10:00', pr=7)
        rig = RequestRig(observed='2026-10-13T10:56:30Z', turns=self.turns)
        rig.attempt = lambda *argv, input=None: trigger.NOT_STARTED
        out = requested(rig)[1]
        self.assertEqual((out['outcome'], out['phase']), ('failed', 'read'))
        self.assertIsNone(self.asked())
        self.assertEqual(json.loads(self.record.read_text())['entries']['o/r#7']['again'], '2026-10-13T10:56:19Z')
        self.assertEqual(self.at('10:57:30', pr=7)[0]['outcome'], 'requested')

    def test_a_record_that_cannot_be_written_fails_by_whether_the_request_was_posted(self):
        full = OSError(28, 'No space left on device')
        with mock.patch.object(trigger, 'write_record', side_effect=full):
            out, rig = self.at('10:56:30')
        self.assertEqual((out['outcome'], out['phase'], rig.posts), ('failed', 'read', []))
        self.assertIn('No space left', out['detail'])
        real, writes = trigger.write_record, []

        def third_fails(path, record):
            writes.append(record['asked'])
            if len(writes) == 3:
                raise full
            real(path, record)
        with mock.patch.object(trigger, 'write_record', third_fails):
            out, rig = self.at('10:56:30')
        self.assertEqual((out['outcome'], out['phase'], len(rig.posts)), ('failed', 'post', 1))
        self.assertIn('comment 99 is posted, the turn record not written', out['detail'])
        self.assertEqual(self.asked()['commentId'], None, 'the claim made before the POST stands')

    def test_a_read_back_the_system_refuses_is_a_post_that_may_have_landed(self):
        rig = RequestRig(observed='2026-10-13T10:56:30Z', turns=self.turns)
        real = trigger.gh_json

        def read_back_refused(*argv):
            if '/issues/comments/' in argv[-1]:
                raise OSError(24, 'Too many open files')
            return real(*argv)
        with mock.patch.object(trigger, 'gh_json', read_back_refused):
            out = requested(rig)[1]
        self.assertEqual((out['outcome'], out['phase'], len(rig.posts)), ('failed', 'post', 1))
        self.assertIsNone(self.asked()['commentId'])

    def test_a_request_whose_line_was_lost_is_found_standing_in_its_own_window(self):
        self.at('10:56:30', readback='else')
        landed = {'id': 99, 'body': trigger.REQUEST, 'created_at': '2026-10-13T10:56:31Z'}
        out, rig = self.at('10:58:00', comments=[landed])
        self.assertEqual((out['outcome'], out['commentId'], rig.posts, rig.lists), ('already', 99, [], 1))
        self.assertEqual(self.asked()['commentId'], 99)

    def test_a_post_that_may_have_landed_keeps_its_claim_a_grace_longer(self):
        for what, rig in (('post failed', {'post_code': 1}), ('timed out', {'post_code': 124}), ('read back differs', {'readback': 'else'})):
            with self.subTest(what):
                self.record.unlink(missing_ok=True)
                self.at('10:10:00', pr=7)
                self.at('10:20:00', pr=8)
                out, _ = self.at('10:56:30', pr=7, **rig)
                self.assertEqual((out['outcome'], out['phase']), ('failed', 'post'))
                self.assertEqual(self.asked(), {'at': '2026-10-13T10:56:30Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': None})
                # An hour, the margin and a grace after the claim, PR 7 first: its request may not have landed.
                waits, posted = self.at('11:57:30', pr=8)
                self.assertEqual((waits['outcome'], waits['again'], posted.posts), ('notDue', '2026-10-13T12:07:30Z', []))
                self.assertEqual(self.at('11:57:30', pr=7)[0]['again'], '2026-10-13T12:02:30Z')
                self.assertEqual(self.at('12:02:30', pr=7)[0]['outcome'], 'requested')

    def test_a_pr_closed_or_pushed_during_the_reads_claims_nothing(self):
        out, rig = self.at('10:56:30', later=('closed', HEAD))
        self.assertEqual((out['outcome'], rig.posts), ('notLimited', []))
        self.assertIsNone(self.asked())

    def test_a_record_that_does_not_read_blocks_the_request_before_any_post(self):
        self.record.parent.mkdir(parents=True)
        for text in ('null', '{"version": 1}', '{'):
            with self.subTest(text):
                self.record.write_text(text)
                out, rig = self.at('10:56:30')
                self.assertEqual((out['outcome'], out['phase'], rig.posts), ('failed', 'read', []))
                self.assertEqual(self.record.read_text(), text)

    def test_a_record_another_launch_holds_past_the_wait_fails_before_any_post(self):
        self.record.parent.mkdir(parents=True)
        with trigger.locked(self.record), mock.patch.object(trigger, 'LOCK_WAIT', 0):
            out, rig = self.at('10:56:30')
        self.assertEqual((out['outcome'], out['phase'], rig.posts), ('failed', 'read', []))
        self.assertIn('stayed held by another process', out['detail'])

    def test_one_budget_bounds_the_reads_the_lock_wait_and_the_write(self):
        # facts.run and facts.attempt themselves, over a gh whose reads before the lock take SPENT seconds in all.
        for ask, rig_of in ((ticked, lambda: Rig()), (requested, lambda: RequestRig(observed='2026-10-13T10:56:30Z', turns=self.turns))):
            for spent, outcome in ((0, None), (trigger.BUDGET - 10, None), (trigger.BUDGET, 'failed')):
                with self.subTest(ask.__name__, spent=spent):
                    self.record.unlink(missing_ok=True)
                    rig, given, waits, now, real = rig_of(), [], [], [1000.0], trigger.facts.locked
                    answers, posts = {'run': rig.run, 'attempt': rig.attempt}, rig.patches if ask is ticked else rig.posts

                    def gh(argv, capture_output, env, timeout, input=None):
                        given.append((now[0], timeout))
                        code, out, *err = answers['attempt'](*argv, input=input) if '-X' in argv else answers['run'](*argv)
                        if '/pulls/' in argv[-1]:
                            now[0] += spent if len(given) == 1 else 0
                        return subprocess.CompletedProcess(argv, code, out.encode(), ''.join(err).encode())

                    def locked(path, timeout=None):
                        waits.append((now[0], timeout))
                        return real(path, timeout)
                    rig.run, rig.attempt = trigger.facts.run, trigger.facts.attempt
                    with mock.patch.object(trigger.facts.subprocess, 'run', gh), mock.patch.object(trigger, 'locked', locked), \
                            mock.patch.object(trigger.facts.time, 'monotonic', lambda: now[0]):
                        out = ask(rig, **({'turns': self.turns, 'clock': '2026-10-13T10:56:30Z'} if ask is ticked else {}))[1]
                    ends = 1000 + trigger.BUDGET
                    self.assertTrue(all(timeout is not None and at + timeout <= ends for at, timeout in given + waits), (given, waits))
                    if outcome:
                        self.assertEqual((out['outcome'], out['phase'], posts, self.record.exists()), ('failed', 'read', [], False))
                        self.assertIn('the time budget ran out', out['detail'])
                    else:
                        self.assertIn(out['outcome'], ('ticked', 'requested'), out)
                        self.assertEqual(len(waits), 1)
        self.assertLess(trigger.BUDGET, 540, 'the rest of the relay\'s 600 s covers its start and its line')

    def test_each_gh_command_under_the_lock_runs_against_the_budget(self):
        seen = []
        rig = RequestRig(observed='2026-10-13T10:56:30Z', turns=self.turns)
        post = rig.attempt
        rig.attempt = lambda *argv, input=None: (seen.append(trigger.facts.time_left()), post(*argv, input=input))[1]
        self.assertEqual(requested(rig)[1]['outcome'], 'requested')
        self.assertTrue(0 < seen[0] <= trigger.LOCK_HELD, seen)
        self.assertIsNone(trigger.facts.DEADLINE, 'cleared at the end')
        self.assertLess(trigger.LOCK_WAIT + trigger.LOCK_HELD, trigger.turn.GRACE.total_seconds())

    def test_an_ask_of_a_head_that_is_not_limited_goes_at_once_and_spends_the_window(self):
        out, rig = self.tick('10:00:00')
        self.assertEqual((out['outcome'], out['commentId'], len(rig.patches), rig.gets), ('ticked', 5, 1, 1))
        self.assertNotIn('again', out, 'a head that is not limited is free to ask again')
        self.assertEqual(self.asked(), {'at': '2026-10-13T10:00:00Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': 5})
        self.assertEqual(self.entry(), {'head': HEAD, 'joined': '2026-10-13T10:00:00Z', 'seen': '2026-10-13T10:00:00Z', 'limited': False,
                                        'done': True, 'due': '2026-10-13T11:01:00Z', 'again': '2026-10-13T11:01:00Z'})
        # No limit is in evidence: the account reviews several PRs an hour, so neither ask waits for the other's window.
        self.assertEqual(self.tick('10:05:00', pr=8)[0]['outcome'], 'ticked')
        out, rig = self.at('10:06:00', pr=9, cr=SKIPPED)
        self.assertEqual((out['outcome'], out['commentId'], len(rig.posts)), ('requested', 99, 1))
        self.assertNotIn('again', out)
        self.assertEqual(self.asked(), {'at': '2026-10-13T10:06:00Z', 'key': 'o/r#9', 'head': HEAD, 'commentId': 99})

    def test_a_tick_behind_a_head_waiting_out_a_limit_takes_its_turn(self):
        self.at('10:10:00', pr=7)
        waits, rig = self.tick('10:20:00', pr=8)
        self.assertEqual((waits['outcome'], waits['again'], rig.patches, rig.gets), ('notDue', '2026-10-13T11:01:19Z', [], 0))
        self.assertEqual(waits['detail'], "this host's launches ask in turn, this one after 2026-10-13T11:01:19Z")
        self.assertNotIn('commentId', waits)
        self.assertEqual(self.entry(8)['joined'], '2026-10-13T10:20:00Z')
        first, _ = self.at('10:56:30', pr=7)
        self.assertEqual(first['outcome'], 'requested')
        waits, rig = self.tick('11:01:19', pr=8)
        self.assertEqual((waits['outcome'], waits['again'], rig.patches), ('notDue', '2026-10-13T12:02:30Z', []), "PR 7's window")
        out, rig = self.tick('12:02:30', pr=8)
        self.assertEqual((out['outcome'], len(rig.patches)), ('ticked', 1))
        self.assertEqual(self.asked(), {'at': '2026-10-13T12:02:30Z', 'key': 'o/r#8', 'head': HEAD, 'commentId': 5})
        self.assertEqual(self.entry(8)['joined'], '2026-10-13T10:20:00Z')

    def test_a_once_per_head_request_behind_a_head_waiting_out_a_limit_takes_its_turn(self):
        failed = dict(LIMITED, kind='failed', reason='Review failed', retryAt=None)
        self.at('10:10:00', pr=7)
        waits, rig = self.at('10:20:00', pr=8, cr=failed)
        self.assertEqual((waits['outcome'], waits['again'], waits['retryAt'], rig.posts, rig.lists), ('notDue', '2026-10-13T11:01:19Z', None, [], 0))
        # PR 7 stays silent: a grace past its time the request is posted, and PR 7 finds the window spent.
        out, rig = self.at('11:01:19', pr=8, cr=failed)
        self.assertEqual((out['outcome'], len(rig.posts)), ('requested', 1))
        self.assertEqual(self.at('11:02:00', pr=7)[0]['again'], '2026-10-13T12:02:19Z')

    def test_a_head_limited_after_its_tick_keeps_the_place_it_ticked_from(self):
        self.tick('10:00:00', pr=7)
        self.assertEqual(self.at('10:30:00', pr=8)[0]['again'], '2026-10-13T11:01:00Z', "the end of PR 7's window, its ask made")
        # Past the review cap PR 7 reads limited: its entry is still there, and it asks first.
        out, _ = self.at('10:40:00', pr=7)
        self.assertEqual((out['outcome'], out['again']), ('notDue', '2026-10-13T11:01:00Z'))
        self.assertEqual({k: v for k, v in self.entry(7).items() if k in ('joined', 'limited', 'done')}, {'joined': '2026-10-13T10:00:00Z'})
        self.assertEqual(self.at('10:41:00', pr=8)[0]['again'], '2026-10-13T11:06:00Z', 'behind it again')

    def test_a_tick_found_standing_by_its_fallback_request_keeps_the_place_it_ticked_from(self):
        ticked_box = {'id': 5, 'user': {'login': BOT}, 'body': TICKED, 'updated_at': '2026-10-13T10:00:02Z'}
        self.assertEqual(self.tick('10:00:00', patched=(124, '', ''))[0]['outcome'], 'failed', 'timed out: it may have landed')
        out, rig = self.at('10:01:00', cr=SKIPPED, comments=[ticked_box])
        self.assertEqual((out['outcome'], out['commentId'], rig.posts), ('already', 5, []))
        self.assertEqual(self.asked(), {'at': '2026-10-13T10:00:00Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': None}, 'not redated')
        self.at('10:10:00', pr=8)
        # Past the review cap PR 7 reads limited: still ahead of PR 8, which joined after its tick.
        self.assertEqual(self.at('10:40:00', pr=7)[0]['again'], '2026-10-13T11:06:00Z')
        self.assertEqual(self.entry()['joined'], '2026-10-13T10:00:00Z')
        self.assertEqual(self.at('10:41:00', pr=8)[0]['again'], '2026-10-13T11:11:00Z')

    def test_a_standing_ask_of_a_head_that_is_not_limited_spends_the_window_too(self):
        typed = {'id': 50, 'body': trigger.REQUEST, 'created_at': '2026-10-13T10:57:00Z'}
        out, rig = self.at('10:58:00', cr=SKIPPED, comments=[typed])
        self.assertEqual((out['outcome'], out['commentId'], rig.posts), ('already', 50, []))
        self.assertEqual(self.asked(), {'at': '2026-10-13T10:57:00Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': 50})
        self.assertEqual(self.at('10:59:00', pr=8)[0]['again'], '2026-10-13T11:58:00Z', "an hour and the margin after PR 7's ask")

    def test_a_tick_that_never_started_spends_no_window_and_one_that_may_have_landed_keeps_its_claim(self):
        self.at('10:10:00', pr=8)
        out, rig = self.tick('11:10:00', patched=trigger.NOT_STARTED)
        self.assertEqual((out['outcome'], len(rig.patches)), ('failed', 1))
        self.assertIsNone(self.asked())
        self.assertEqual(self.entry()['again'], '2026-10-13T11:10:00Z', 'its wait stays registered, due as it was')
        for what, rig in (('patch failed', {'patched': (1, '', 'boom')}), ('timed out', {'patched': (124, '', '')}), ('read back unticked', {'readback': BOX})):
            with self.subTest(what):
                self.assertEqual(self.tick('11:10:00', **rig)[0]['outcome'], 'failed')
                self.assertEqual(self.asked(), {'at': '2026-10-13T11:10:00Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': None})
                self.record.write_text(json.dumps({**json.loads(self.record.read_text()), 'asked': None}))

    def test_a_write_whose_process_never_started_gives_its_claim_back_and_an_unclear_error_keeps_it(self):
        def refused(e):
            def attempt(*argv, input=None):
                raise e
            return attempt
        never = {'EMFILE': OSError(errno.EMFILE, 'Too many open files'), 'ENFILE': OSError(errno.ENFILE, 'Too many open files in system'),
                 'EAGAIN': OSError(errno.EAGAIN, 'Resource temporarily unavailable'), 'ETXTBSY': OSError(errno.ETXTBSY, 'Text file busy'),
                 'no gh': trigger.Unusable('gh is not installed')}
        unclear = {'ENOMEM': OSError(errno.ENOMEM, 'Cannot allocate memory'), 'EIO': OSError(errno.EIO, 'Input/output error'),
                   'EACCES': OSError(errno.EACCES, 'Permission denied')}
        for what, e in {**never, **unclear}.items():
            for ask in ('tick', 'request'):
                with self.subTest(what, ask=ask):
                    self.record.unlink(missing_ok=True)
                    self.at('10:56:30', pr=8)
                    before = self.asked()
                    if ask == 'tick':
                        rig = Rig()
                        rig.attempt = refused(e)
                        code, out = ticked(rig, turns=self.turns, clock='2026-10-13T12:20:00Z')
                    else:
                        rig = RequestRig(observed='2026-10-13T12:20:00Z', turns=self.turns)
                        rig.attempt = refused(e)
                        code, out = requested(rig)
                    self.assertEqual((code, out['outcome'], out['phase']), (0, 'failed', 'read' if what in never else 'post'))
                    self.assertIn(str(e), out['detail'])
                    claim = {'at': '2026-10-13T12:20:00Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': None}
                    self.assertEqual(self.asked(), before if what in never else claim)

    def test_the_box_is_read_again_under_the_lock_and_nothing_is_claimed_unless_it_is_still_to_tick(self):
        box = {'id': 5, 'user': {'login': BOT}, 'body': f'summary\n{BOX}\nend'}
        cases = {'ticked meanwhile': (Rig(fresh=dict(box, body=TICKED)), 'already'),
                 'no box left': (Rig(fresh=dict(box, body='Review in progress')), 'failed'),
                 'pushed meanwhile': (Rig(later=('open', 'b' * 40)), 'notSkipped'),
                 'closed meanwhile': (Rig(later=('closed', HEAD)), 'notSkipped')}
        for what, (rig, outcome) in cases.items():
            with self.subTest(what):
                code, out = ticked(rig, turns=self.turns, clock='2026-10-13T10:00:00Z')
                self.assertEqual((code, out['outcome'], out.get('phase'), rig.patches), (0, outcome, 'box' if outcome == 'failed' else None, []))
                self.assertIsNone(self.asked())
        edited = Rig(fresh=dict(box, body=f'edited since\n{BOX}'))
        self.assertEqual(ticked(edited, turns=self.turns, clock='2026-10-13T10:00:00Z')[1]['outcome'], 'ticked')
        self.assertEqual(edited.patches, [f'edited since\n{BOX.replace("[ ]", "[x]", 1)}'], 'the body as it read under the lock')

    def test_a_head_with_nothing_to_tick_leaves_the_record_alone(self):
        for what, rig in (('not skipped', Rig(head='b' * 40)), ('already ticked', Rig(comments=[{'id': 5, 'user': {'login': BOT}, 'body': TICKED}])),
                          ('no box', Rig(comments=[]))):
            with self.subTest(what):
                ticked(rig, turns=self.turns, clock='2026-10-13T10:00:00Z')
                self.assertEqual((rig.patches, rig.gets, self.record.exists()), ([], 0, False))

    def test_a_record_that_does_not_read_or_stays_held_blocks_a_tick(self):
        self.record.parent.mkdir(parents=True)
        self.record.write_text('null')
        out, rig = self.tick('10:00:00')
        self.assertEqual((out['outcome'], out['phase'], rig.patches, rig.gets), ('failed', 'read', [], 0))
        self.assertIn('does not read as a CodeRabbit turn record', out['detail'])
        self.record.unlink()
        with trigger.locked(self.record), mock.patch.object(trigger, 'LOCK_WAIT', 0):
            out, rig = self.tick('10:00:00')
        self.assertEqual((out['outcome'], out['phase'], rig.patches), ('failed', 'read', []))
        self.assertIn('stayed held by another process', out['detail'])

    def test_a_tick_whose_record_is_not_written_fails_by_whether_the_box_was_ticked(self):
        full = OSError(28, 'No space left on device')
        with mock.patch.object(trigger, 'write_record', side_effect=full):
            out, rig = self.tick('10:00:00')
        self.assertEqual((out['outcome'], out['phase'], rig.patches), ('failed', 'read', []))
        real, writes = trigger.write_record, []

        def third_fails(path, record):
            writes.append(record['asked'])
            if len(writes) == 3:
                raise full
            real(path, record)
        with mock.patch.object(trigger, 'write_record', third_fails):
            out, rig = self.tick('10:00:00')
        self.assertEqual((out['outcome'], out['phase'], len(rig.patches)), ('failed', 'post', 1))
        self.assertIn('comment 5 is ticked, the turn record not written', out['detail'])
        self.assertIsNone(self.asked()['commentId'], 'the claim made before the PATCH stands')

    REFUSALS = ('gh: Resource not accessible by personal access token (HTTP 403)', 'gh: HTTP 403', 'gh: Unable to create comment\nbecause issue is locked. (HTTP 403)',
                'gh: Validation Failed (HTTP 422)\ngh: This API operation needs the "repo" scope.',
                'gh: You have exceeded a secondary rate limit. (HTTP 403)', 'gh: Too Many Requests (HTTP 429)')
    UNCLEAR = ('gh: Request Timeout (HTTP 408)', 'gh: Bad Gateway (HTTP 502)', 'gh: HTTP 503', 'boom', '',
               'gh: Post "https://api.github.com/repos/o/r/issues/403/comments": EOF', 'proxy said HTTP 403 and hung up')

    def test_a_request_github_refuses_spends_no_window_and_leaves_the_queue_for_an_hour(self):
        for err in self.REFUSALS:
            with self.subTest(err):
                self.record.unlink(missing_ok=True)
                self.at('10:10:00', pr=7)
                self.at('10:20:00', pr=8)
                out, rig = self.at('10:56:30', pr=7, post_code=1, err=err)
                self.assertEqual((out['outcome'], out['phase'], out['again'], len(rig.posts)), ('failed', 'refused', '2026-10-13T11:57:30Z', 1))
                self.assertIn(err, out['detail'])
                self.assertIsNone(self.asked(), 'CodeRabbit was never asked')
                # PR 8 is not held behind it, and PR 7 joins again behind PR 8.
                self.assertEqual(self.at('10:56:40', pr=8)[0]['outcome'], 'requested')
                self.assertEqual(self.at('10:57:30', pr=7)[0]['again'], '2026-10-13T12:02:40Z')
                self.assertEqual(self.entry(7)['joined'], '2026-10-13T10:57:30Z')

    def test_a_refusal_gives_back_the_window_another_head_spent_before_it(self):
        self.tick('10:00:00', pr=8)
        before = self.asked()
        out, _ = self.at('11:30:00', pr=7, post_code=1, err=self.REFUSALS[0])
        self.assertEqual((out['phase'], self.asked()), ('refused', before))

    def test_a_write_with_no_clear_refusal_keeps_its_claim(self):
        for err in self.UNCLEAR:
            for ask in ('tick', 'request'):
                with self.subTest(err, ask=ask):
                    self.record.unlink(missing_ok=True)
                    out, _ = self.tick('10:56:30', patched=(1, '', err)) if ask == 'tick' else self.at('10:56:30', post_code=1, err=err)
                    self.assertEqual((out['outcome'], out['phase']), ('failed', 'post'))
                    self.assertNotIn('again', out)
                    self.assertEqual(self.asked(), {'at': '2026-10-13T10:56:30Z', 'key': 'o/r#7', 'head': HEAD, 'commentId': None})

    def test_a_write_whose_answer_has_another_shape_may_have_landed(self):
        rig = RequestRig(observed='2026-10-13T10:56:30Z', turns=self.turns, readback=trigger.REQUEST)
        with mock.patch.object(trigger, 'gh_json', lambda *argv: {'body': trigger.REQUEST} if '/issues/comments/' in argv[-1] else harvest.gh_json(*argv)):
            code, out = requested(rig)
        self.assertEqual((code, out['outcome'], out['phase'], len(rig.posts)), (0, 'failed', 'post', 1))
        self.assertIsNone(self.asked()['commentId'])

    def test_a_refusal_whose_claim_cannot_be_given_back_says_so(self):
        real, writes = trigger.write_record, []

        def third_fails(path, record):
            writes.append(record)
            if len(writes) == 3:
                raise OSError(28, 'No space left on device')
            real(path, record)
        with mock.patch.object(trigger, 'write_record', third_fails):
            out, _ = self.at('10:56:30', post_code=1, err=self.REFUSALS[0])
        self.assertEqual((out['outcome'], out['phase'], out['again']), ('failed', 'refused', '2026-10-13T11:57:30Z'))
        self.assertIn('HTTP 403', out['detail'])
        self.assertIn('its claim still stands in the turn record', out['detail'])

    def test_a_refused_tick_leaves_the_turn_to_its_fallback_request(self):
        # PR 9's limit holds the order on; PR 7 joined ahead of it.
        self.at('10:00:00', pr=8)
        self.assertEqual(self.tick('10:05:00', pr=7)[0]['again'], '2026-10-13T11:01:19Z')
        self.assertEqual(self.at('10:10:00', pr=9)[0]['again'], '2026-10-13T11:06:19Z')
        out, rig = self.tick('11:01:19', pr=7, patched=(1, '', self.REFUSALS[0]))
        self.assertEqual((out['outcome'], out['phase'], len(rig.patches)), ('failed', 'refused', 1))
        self.assertNotIn('again', out)
        self.assertIsNone(self.asked())
        fallback, rig = self.at('11:01:30', pr=7, cr=SKIPPED)
        self.assertEqual((fallback['outcome'], len(rig.posts)), ('requested', 1))
        self.assertEqual(self.at('11:06:19', pr=9)[0]['outcome'], 'notDue', "PR 7's window")

    def register(self, clock, pr=7, **rig):
        rig = RequestRig(observed=f'2026-10-13T{clock}Z', pr=pr, turns=self.turns, **rig)
        rig.attempt = lambda *argv, input=None: self.fail(f'registration wrote {argv}')
        code, out = requested(rig, '--register')
        self.assertEqual(code, 0, out)
        return out, rig

    def test_registration_joins_the_order_and_never_asks_whatever_it_reads(self):
        out, rig = self.register('10:10:00')
        self.assertEqual((out['outcome'], out['again'], out['retryAt'], rig.lists), ('notDue', '2026-10-13T10:56:19Z', LIMITED['retryAt'], 0))
        joined = self.entry()['joined']
        failed = dict(LIMITED, kind='failed', reason='Review failed', retryAt=None)
        nothing = dict(SKIPPED, reason='check run skipped: No files to review')
        for what, cr, again in (('its reset passed meanwhile', LIMITED, '2026-10-13T10:56:19Z'), ('a manual-review skip', SKIPPED, '2026-10-13T11:30:00Z'),
                                ('a failed review', failed, '2026-10-13T11:30:00Z'), ('no files to review', nothing, '2026-10-13T11:30:00Z')):
            with self.subTest(what):
                out, rig = self.register('11:30:00', cr=cr)
                self.assertEqual((out['outcome'], out['again'], rig.lists), ('notDue', again, 0), 'its turn has come: --request asks')
                self.assertEqual((self.entry()['joined'], self.asked()), (joined, None))
        self.assertEqual(self.at('11:31:00')[0]['outcome'], 'requested')

    def test_registration_needs_request(self):
        code, out = ticked(Rig(), ('--pr', '7', '--head', HEAD, '--repo', 'o/r', '--register'))
        self.assertEqual(code, 2)
        self.assertIn('--register', out['error'])

    REVIEWED = dict(LIMITED, state='reviewed', kind=None, reason='Review completed', retryAt=None)

    def test_an_entry_goes_once_its_head_is_closed_moved_or_reviewed_and_its_spent_window_stays(self):
        cases = {'closed': {'state': 'closed'}, 'moved': {'head': 'b' * 40}, 'reviewed': {'cr': self.REVIEWED},
                 'paused': {'cr': dict(LIMITED, kind='paused', retryAt=None)}, 'closed during the reads': {'later': ('closed', HEAD)},
                 'pushed during the reads': {'later': ('open', 'b' * 40)}}
        for what, rig in cases.items():
            for call in (self.at, self.register):
                if call == self.register and 'later' in rig:
                    continue
                with self.subTest(what, call=call.__name__):
                    self.record.unlink(missing_ok=True)
                    self.assertEqual(self.at('10:56:30')[0]['outcome'], 'requested')
                    spent = self.asked()
                    out, _ = call('12:10:00', **rig)
                    self.assertEqual(out['outcome'], 'notLimited', out)
                    self.assertEqual(json.loads(self.record.read_text()), {'version': 1, 'asked': spent, 'entries': {}})
        for what, rig in {'closed': {'later': ('closed', HEAD)}, 'moved': {'head': 'b' * 40},
                          'reviewed': {'statuses': (dict(SKIP, description='Review completed'),)}}.items():
            with self.subTest(what, call='tick'):
                self.record.unlink(missing_ok=True)
                self.at('10:10:00')
                self.assertEqual(self.tick('11:10:00', **rig)[0]['outcome'], 'notSkipped')
                self.assertEqual(json.loads(self.record.read_text())['entries'], {})

    def test_a_head_that_may_still_be_limited_keeps_its_place_and_holds_nobody(self):
        for what, cr in (('working', dict(LIMITED, state='working', kind=None, retryAt=None)), ('unknown', dict(LIMITED, state='unknown', kind=None, retryAt=None))):
            with self.subTest(what):
                self.record.unlink(missing_ok=True)
                self.at('10:10:00', pr=7)
                self.assertEqual(self.at('10:20:00', pr=7, cr=cr)[0]['outcome'], 'notLimited')
                self.assertEqual(self.at('10:21:00', pr=8)[0]['again'], '2026-10-13T10:56:19Z')
                self.assertEqual(self.at('10:30:00', pr=7)[0]['again'], '2026-10-13T10:56:19Z', 'limited again')
                self.assertEqual(self.entry(7)['joined'], '2026-10-13T10:10:00Z')
                self.assertEqual(self.at('10:31:00', pr=8)[0]['again'], '2026-10-13T11:01:19Z')

    def test_a_call_for_an_older_head_leaves_the_entry_of_the_head_the_pr_is_at(self):
        self.at('10:10:00')
        entry = self.entry()
        rig = RequestRig(observed='2026-10-13T10:11:00Z', turns=self.turns)
        out = ran(rig, ['--pr', '7', '--head', 'b' * 40, '--repo', 'o/r', '--request'], self.turns, rig.observed)[1]
        self.assertEqual((out['outcome'], self.entry()), ('notLimited', entry))

    def test_a_head_pushed_between_the_two_reads_gives_up_its_place_whatever_the_new_one_reads(self):
        self.at('10:10:00')
        rig = RequestRig(observed='2026-10-13T10:11:00Z', turns=self.turns)
        seen = rig.observe
        rig.observe = lambda *a: {**seen(*a), 'headSha': 'b' * 40}  # limited there too
        self.assertEqual(requested(rig)[1]['outcome'], 'notLimited')
        self.assertEqual(json.loads(self.record.read_text())['entries'], {})

    def test_a_tick_on_a_limited_head_leaves_its_wait_registered(self):
        self.at('10:10:00')
        entry = self.entry()
        out, _ = self.tick('10:11:00', statuses=(dict(SKIP, description='Review rate limited'),))
        self.assertEqual((out['outcome'], self.entry()), ('notSkipped', entry))

    def test_a_record_that_cannot_give_up_a_turn_does_not_hide_why_nothing_is_asked(self):
        self.record.parent.mkdir(parents=True)
        self.record.write_text('null')
        out, _ = self.at('10:10:00', cr=self.REVIEWED)
        self.assertEqual(out['outcome'], 'notLimited')
        self.assertIn('Review completed', out['detail'])
        self.assertIn('its turn is not given up', out['detail'])

    def test_a_finished_limited_pr_holds_nobody_back(self):
        # #721: PR 7's review came while it waited.
        self.at('10:10:00', pr=7)
        self.register('10:15:00', pr=7, cr=self.REVIEWED)
        for clock, pr in (('10:20:00', 8), ('10:21:00', 9)):
            self.assertEqual(self.tick(clock, pr=pr)[0]['outcome'], 'ticked')
        # Its launch ended without a word: the order binds until a grace past the time PR 7 was told to call, no longer.
        self.record.unlink()
        self.at('10:10:00', pr=7)
        self.assertEqual(self.tick('10:20:00', pr=8)[0]['again'], '2026-10-13T11:01:19Z')
        self.assertEqual(self.tick('10:21:00', pr=9)[0]['again'], '2026-10-13T11:06:19Z')
        self.assertEqual(self.tick('11:01:19', pr=8)[0]['outcome'], 'ticked')
        self.assertEqual(self.tick('11:10:00', pr=9)[0]['outcome'], 'ticked')

    def test_asks_that_are_done_hold_no_place_before_a_limited_pr(self):
        # #721: five asks made while nothing was limited, then a limit.
        for minute in range(5):
            self.assertEqual(self.tick(f'10:0{minute}:00', pr=1 + minute)[0]['outcome'], 'ticked')
        soon = dict(LIMITED, retryAt='2026-10-13T10:30:00Z')
        self.assertEqual(self.at('10:10:00', pr=9, cr=soon)[0]['again'], '2026-10-13T11:05:00Z', "the end of the last ask's window")
        self.assertEqual(self.at('11:05:00', pr=9, cr=soon)[0]['outcome'], 'requested')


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
