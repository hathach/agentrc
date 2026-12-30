"""Tests for pr-babysit's harvest.py: the settle rules on fixture artifacts, and one end-to-end read through a fake gh."""
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'pr-babysit' / 'scripts' / 'harvest.py'
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors, run_gh_as  # noqa: E402
spec = importlib.util.spec_from_file_location('pr_babysit_harvest', SCRIPT)
harvest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harvest)

HEAD = 'a' * 40
OLD = 'b' * 40
EVENT = '2026-09-25T08:00:00Z'


def user(login):
    return {'login': login}


def staged(test, data):
    """A --carry-file holding data, bytes as they are and text as UTF-8, outside any checkout under test."""
    d = tempfile.TemporaryDirectory()
    test.addCleanup(d.cleanup)
    path = Path(d.name) / 'carry.in'
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return str(path)


def review(login, commit, body='', at='2026-09-25T09:00:00Z', id_=1):
    return {'id': id_, 'user': user(login), 'commit_id': commit, 'body': body, 'submitted_at': at, 'html_url': f'u/{id_}'}


def comment(login, body, at='2026-09-25T09:00:00Z', updated=None, id_=2):
    return {'id': id_, 'user': user(login), 'body': body, 'created_at': at, 'updated_at': updated or at, 'html_url': f'u/{id_}'}


def status(state, desc, at='2026-09-25T09:00:00Z'):
    return {'context': 'CodeRabbit', 'state': state, 'description': desc, 'updated_at': at}


def greptile_run(status_, conclusion=None, summary='Greptile has reviewed the Pull Request.', at='2026-09-25T09:00:00Z'):
    return {'id': 9, 'name': 'Greptile Review', 'app': {'slug': 'greptile-apps'}, 'status': status_, 'conclusion': conclusion,
            'started_at': at, 'output': {'summary': summary}}


# Check run 118615785789 on hathach/agentrc PR 165, as GitHub reports it.
BELOW_TITLE = 'Base review: Confidence 4/5 \u2014 below your required 5/5'
BELOW_SUMMARY = ("Greptile reviewed this pull request successfully \u2014 this check reflects your team's confidence threshold, not a review "
                 'failure. The review scored 4/5, below the 5/5 this repository requires for the check to pass.')
CONCLUDED = '2026-10-20T12:06:54Z'


def below_run(title=BELOW_TITLE, summary=BELOW_SUMMARY, conclusion='failure', completed=CONCLUDED):
    return {**greptile_run('completed', conclusion, summary, at='2026-10-20T12:02:14Z'), 'id': 118615785789, 'completed_at': completed,
            'output': {'title': title, 'summary': summary, 'text': None}}


def minutes_after(at, n):
    return datetime.fromisoformat(at.replace('Z', '+00:00')) + timedelta(minutes=n)


def greptile_review(commit, at='2026-10-20T12:06:52Z', id_=50, body='<h3>Greptile Summary</h3>'):
    return {**review('greptile-apps[bot]', commit, body, at, id_), 'state': 'COMMENTED'}


def setUpModule():
    guard_survivors(__name__)


class SettleRules(unittest.TestCase):
    def test_coderabbit_status_and_check_run(self):
        cases = [
            ([status('pending', 'Review queued')], [], ('queued', None)),
            ([status('pending', 'Review in progress')], [], ('working', None)),
            ([status('pending', '???')], [], ('queued', None)),
            ([status('success', 'Review completed')], [], ('reviewed', None)),
            ([status('success', 'Review skipped')], [], ('settled', 'skipped')),
            ([status('failure', 'boom')], [], ('settled', 'failed')),
            ([status('weird', 'x')], [], ('unknown', None)),
            ([status('pending', 'Review queued', '2026-09-25T09:00:00Z'), status('success', 'Review completed', '2026-09-25T09:05:00Z')], [], ('reviewed', None)),
            ([], [{'name': 'CodeRabbit', 'status': 'in_progress', 'conclusion': None, 'started_at': '2026-09-25T09:00:00Z'}], ('working', None)),
            ([], [{'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'neutral', 'started_at': '2026-09-25T09:00:00Z'}], ('unknown', None)),
            ([], [], ('absent', None)),
        ]
        for statuses, checks, want in cases:
            r = harvest.coderabbit(HEAD, statuses, checks, [], EVENT)
            self.assertEqual((r['state'], r['kind']), want, (statuses, checks))

    def test_a_skipped_coderabbit_check_run_is_a_manual_review_skip_only_when_its_summary_says_so(self):
        # #324: hathach/agentrc#323's head, which CodeRabbit skipped through a check run and no status.
        run_ = {'id': 12, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'skipped', 'started_at': '2026-09-25T09:00:00Z',
                'completed_at': '2026-09-25T09:00:01Z', 'output': {'title': 'Review skipped', 'summary': 'Result: Skipped - Review skipped'}}
        box = '> - [ ] <!-- {"checkboxId":"e9bb8d72"} --> 🔍 Trigger review'
        words = 'This repository does not receive automatic reviews because it has fewer than 10 stars.'
        bot = 'coderabbitai[bot]'
        for what, issue, want in (
                ('an unticked box', [comment(bot, f'summary\n{box}', id_=5)], 'comment 5 holds a Trigger review box'),
                ('a box ticked since, by the ask', [comment(bot, box.replace('[ ]', '[x]'), id_=5)], 'comment 5 holds a Trigger review box'),
                ('its words', [comment(bot, f'summary\n> {words}', id_=6)], 'comment 6 says the repository gets no automatic reviews')):
            with self.subTest(what):
                r = harvest.coderabbit(HEAD, [], [run_], issue, EVENT)
                self.assertEqual((r['state'], r['kind'], r['sha']), ('settled', 'skipped', HEAD))
                self.assertEqual(r['reason'], f'Review skipped: manual review required (check run; {want})')
        for what, issue in (('no summary', []),
                            ("someone else's words", [comment('hathach', f'{box}\n{words}', id_=7)])):
            with self.subTest(what):
                r = harvest.coderabbit(HEAD, [], [run_], issue, EVENT)
                self.assertEqual((r['state'], r['kind'], r['reason']), ('settled', 'skipped', 'check run skipped: Review skipped'), 'another skip')
        manual = [comment(bot, box, id_=5)]
        other = dict(run_, output={'title': 'Something else'})
        self.assertEqual(harvest.coderabbit(HEAD, [], [other], manual, EVENT)['state'], 'unknown', 'a skip it does not know')
        self.assertEqual(harvest.coderabbit(HEAD, [status('success', 'Review completed', '2026-09-25T09:05:00Z')], [run_], manual, EVENT)['state'],
                         'reviewed', 'a newer status wins')
        self.assertEqual(harvest.coderabbit(HEAD, [status('pending', 'Review in progress', '2026-09-25T09:00:01Z')], [run_], manual, EVENT)['state'],
                         'unknown', 'a status that reads otherwise at its second')
        agrees = status('success', 'Review skipped: manual review required for this OSS repository', '2026-09-25T09:00:01Z')
        self.assertEqual(harvest.coderabbit(HEAD, [agrees], [run_], manual, EVENT)['kind'], 'skipped', 'one that agrees')

    def test_a_check_run_titled_manual_review_required_is_a_manual_skip_without_a_box(self):
        # #530: hathach/agentrc#529's head 5ef6598d, whose summary held no Trigger review box and no manual-only words.
        title = 'Review skipped: manual review required for this OSS repository'
        run_ = {'id': 14, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'skipped', 'started_at': '2026-11-11T11:47:37Z',
                'completed_at': '2026-11-11T11:47:38Z', 'output': {'title': title, 'summary': 'Result: Skipped'}}
        summary = comment('coderabbitai[bot]', 'summary\n- [ ] <!-- {"checkboxId":"1"} --> Commit to this branch', id_=6)
        for what, issue in (('no summary', []), ('a summary without a box', [summary])):
            with self.subTest(what):
                r = harvest.coderabbit(HEAD, [], [run_], issue, EVENT)
                self.assertEqual((r['state'], r['kind'], r['sha']), ('settled', 'skipped', HEAD))
                self.assertEqual(r['reason'], f'Review skipped: manual review required (check run; titled "{title}")')
                self.assertTrue(r['reason'].lower().startswith(harvest.CR_MANUAL_SKIP), "the workflow's MANUAL_SKIP reads it")
        box = comment('coderabbitai[bot]', '> - [ ] 🔍 Trigger review', id_=5)
        self.assertIn('comment 5 holds a Trigger review box', harvest.coderabbit(HEAD, [], [run_], [box], EVENT)['reason'], 'a box is still named')
        agrees = status('success', title, '2026-11-11T11:47:38Z')
        self.assertEqual(harvest.coderabbit(HEAD, [agrees], [run_], [], EVENT)['kind'], 'skipped', 'a status at its second agrees')
        for other in ('Review skipped', 'Review skipped: no files changed', 'Review skipped: manual review is paused'):
            with self.subTest(other):
                r = harvest.coderabbit(HEAD, [], [dict(run_, output={'title': other})], [summary], EVENT)
                self.assertEqual(r['reason'], f'check run skipped: {other}', 'only the manual-review title says it')

    def test_a_no_files_to_review_coderabbit_check_run_is_a_skip_with_no_box_to_tick(self):
        # #372: hathach/tinyusb#4246's rebased head, check run 124595415060.
        run_ = {'id': 124595415060, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'skipped', 'started_at': '2026-09-25T09:00:00Z',
                'completed_at': '2026-09-25T09:00:01Z', 'output': {'title': 'No files to review', 'summary': 'Result: Skipped - No files to review'}}
        bot = 'coderabbitai[bot]'
        for what, issue in (('no summary', []),
                            ('a summary with a Trigger review box', [comment(bot, 'summary\n> - [ ] 🔍 Trigger review', id_=5)])):
            with self.subTest(what):
                r = harvest.coderabbit(HEAD, [], [run_], issue, EVENT)
                self.assertEqual((r['state'], r['kind'], r['sha'], r['reason']), ('settled', 'skipped', HEAD, 'check run skipped: No files to review'))
        manual = status('success', 'Review skipped: manual review required for this OSS repository', '2026-09-25T09:00:01Z')
        r = harvest.coderabbit(HEAD, [manual], [run_], [comment(bot, 'summary\n> - [ ] 🔍 Trigger review', id_=5)], EVENT)
        self.assertEqual(r['state'], 'unknown', 'a manual-review status at the no-files run\'s second')

    def test_a_review_failed_coderabbit_check_run_reads_a_failed_review_of_the_head(self):
        # #499: adafruit/Adafruit_TinyUSB_Arduino#615's head 553c7327, CodeRabbit's check run completed neutral.
        summary = 'Result: Error - Hypothesis review incomplete: 0/1 batches completed'
        run_ = {'id': 14, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'neutral', 'started_at': '2026-11-09T17:20:00Z',
                'completed_at': '2026-11-09T17:28:29Z', 'output': {'title': 'Review failed', 'summary': summary}}
        r = harvest.coderabbit(HEAD, [], [run_], [], EVENT)
        self.assertEqual((r['state'], r['kind'], r['sha'], r['reason']), ('settled', 'failed', HEAD, 'check run: Review failed'))
        for what, over in (('another neutral title', {'output': {'title': 'Review completed with notes'}}),
                           ('no title', {'output': {'title': None}}),
                           ('a failed title on a skipped run', {'conclusion': 'skipped'})):
            with self.subTest(what):
                self.assertEqual(harvest.coderabbit(HEAD, [], [{**run_, **over}], [], EVENT)['state'], 'unknown')

    def test_a_review_paused_coderabbit_check_run_reads_paused_with_its_resume_command(self):
        # #381: adafruit/Adafruit_TinyUSB_Arduino#595's head; the run completed 38s after the pause comment's last edit.
        run_ = {'id': 13, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'skipped', 'started_at': '2026-11-01T20:21:40Z',
                'completed_at': '2026-11-01T20:22:12Z', 'output': {'title': 'Review paused', 'summary': 'Result: Skipped - Review paused'}}
        bot = 'coderabbitai[bot]'
        event = '2026-11-01T20:21:12Z'
        older = comment(bot, 'Reviews paused ' + harvest.CR_PAUSED, at='2026-11-01T18:00:00Z', updated='2026-11-01T20:21:34Z', id_=6)
        for what, issue in (('a pause comment 38s older', [older]), ('no pause comment', [])):
            with self.subTest(what):
                r = harvest.coderabbit(HEAD, [], [run_], issue, event)
                self.assertEqual((r['state'], r['kind'], r['sha']), ('settled', 'paused', HEAD))
                self.assertIn('`@coderabbitai resume`', r['reason'])
        newer = dict(older, updated_at='2026-11-01T20:30:00Z')
        r = harvest.coderabbit(HEAD, [], [run_], [newer], event)
        self.assertEqual((r['kind'], r['sha']), ('paused', None), 'a newer pause comment reads paused as before')
        self.assertIn('`@coderabbitai resume`', r['reason'])

    def test_coderabbit_pause_and_rate_limit(self):
        bot = 'coderabbitai[bot]'
        paused = comment(bot, 'x ' + harvest.CR_PAUSED, at='2026-09-25T07:00:00Z', updated='2026-09-25T09:30:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [status('success', 'Review completed')], [], [paused], EVENT)['kind'], 'paused')
        resumed = status('success', 'Review completed', '2026-09-25T10:00:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [resumed], [], [paused], EVENT)['state'], 'reviewed', 'a review after the pause wins')
        rate = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T09:30:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [], [], [rate], EVENT)['kind'], 'limited')
        self.assertEqual(harvest.coderabbit(HEAD, [], [], [rate], None)['state'], 'unknown', 'no head event time: cannot date it')
        edited = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T07:00:00Z', updated='2026-09-25T09:30:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [], [], [edited], EVENT)['state'], 'unknown', 'an edited sticky proves nothing')
        before = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T07:00:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [], [], [before], EVENT)['state'], 'absent', 'a notice before the head event is about an older push')

    def test_greptile(self):
        self.assertEqual(harvest.greptile(HEAD, [greptile_run('completed', 'success')], [], [], EVENT)['state'], 'reviewed')
        self.assertEqual(harvest.greptile(HEAD, [greptile_run('queued')], [], [], EVENT)['state'], 'queued')
        self.assertEqual(harvest.greptile(HEAD, [greptile_run('in_progress')], [], [], EVENT)['state'], 'working')
        err = greptile_run('completed', 'neutral', 'Greptile encountered an error while reviewing this PR. Try again')
        self.assertEqual(harvest.greptile(HEAD, [err], [], [], EVENT)['kind'], 'failed')
        self.assertEqual(harvest.greptile(HEAD, [greptile_run('completed', 'success', 'Something new')], [], [], EVENT)['state'], 'unknown')
        ish = greptile_run('completed', 'neutral', 'Greptile encountered an error while reviewing this PR-ish new format')
        self.assertEqual(harvest.greptile(HEAD, [ish], [], [], EVENT)['state'], 'unknown', 'only the whole known prefix reads')
        self.assertEqual(harvest.greptile(HEAD, [], [], [], EVENT)['state'], 'absent')
        bot = 'greptile-apps[bot]'
        big = comment(bot, harvest.GREPTILE_STATUS + '\nToo many files changed for review', at='2026-09-25T09:30:00Z')
        self.assertEqual(harvest.greptile(HEAD, [greptile_run('completed', 'success')], [big], [], EVENT)['kind'], 'skipped', 'a newer refusal beats the run')
        late_run = greptile_run('completed', 'success', at='2026-09-25T10:00:00Z')
        self.assertEqual(harvest.greptile(HEAD, [late_run], [big], [], EVENT)['state'], 'reviewed', 'a newer run beats the refusal')
        self.assertEqual(harvest.greptile(HEAD, [], [big], [], None)['state'], 'unknown')
        paused = review(bot, OLD, 'Greptile has paused reviews on this repository — it used its 50 free open-source review credits')
        self.assertEqual(harvest.greptile(HEAD, [], [], [paused], EVENT)['state'], 'absent', 'a review on an older commit settles nothing')
        paused['commit_id'] = HEAD
        self.assertEqual(harvest.greptile(HEAD, [], [], [paused], EVENT, minutes_after(EVENT, 90))['kind'], 'limited')

    def read_below(self, runs, reviews, minutes=3):
        return harvest.greptile(HEAD, runs, [], reviews, EVENT, minutes_after(CONCLUDED, minutes))

    def test_a_confidence_result_below_the_threshold_is_a_review_once_its_review_on_the_head_is_posted(self):
        got = self.read_below([below_run()], [greptile_review(HEAD)])
        self.assertEqual((got['state'], got['sha'], got['kind']), ('reviewed', HEAD, None))
        self.assertEqual(got['evidence'], ['check run 118615785789 completed/failure at 2026-10-20T12:02:14Z', f'review 50 on {HEAD[:8]}'])
        self.assertIn(BELOW_TITLE, got['reason'])

    def test_either_arrival_order_settles_reviewed(self):
        # The check first: its result waits for the review, which then settles it.
        self.assertEqual(self.read_below([below_run()], [])['state'], 'working')
        self.assertEqual(self.read_below([below_run()], [greptile_review(HEAD, at='2026-10-20T12:08:00Z')])['state'], 'reviewed')
        # The review first, two seconds before the check concluded (PR 179): the running check is what is read.
        early = [greptile_review(HEAD, at='2026-10-20T12:06:52Z')]
        self.assertEqual(self.read_below([greptile_run('in_progress', at='2026-10-20T12:02:14Z')], early)['state'], 'working')
        self.assertEqual(self.read_below([below_run()], early)['state'], 'reviewed')

    def test_a_result_with_no_review_on_the_head_waits_then_is_settled_failed(self):
        for reviews, why in (([], 'no review'), ([greptile_review(OLD)], 'a review of an older head'),
                             ([{**greptile_review(HEAD), 'state': 'PENDING'}], 'an unsubmitted review'),
                             ([greptile_review(HEAD, at='2026-10-20T12:00:00Z', body=harvest.GREPTILE_PAUSED + ' on this repository')], 'a paused notice the run superseded')):
            with self.subTest(why):
                waiting = self.read_below([below_run()], reviews, minutes=9)
                self.assertEqual((waiting['state'], waiting['sha']), ('working', HEAD))
                self.assertIn('its review on the head not posted yet', waiting['reason'])
                late = self.read_below([below_run()], reviews, minutes=10)
                self.assertEqual((late['state'], late['kind'], late['sha']), ('settled', 'failed', HEAD))
                self.assertTrue(late['reason'].startswith('review not observed: '), late['reason'])

    def test_a_genuinely_failed_run_is_settled_failed_and_an_ambiguous_one_unknown(self):
        for conclusion in ('failure', 'cancelled', 'timed_out', 'action_required'):
            got = self.read_below([below_run('Review failed', 'Greptile could not finish this review.', conclusion)], [greptile_review(HEAD)])
            self.assertEqual((got['state'], got['kind'], got['reason']), ('settled', 'failed', f'check run {conclusion}'), conclusion)
        for run, why in ((below_run(summary='Greptile reviewed this pull request.'), 'a threshold title with another summary'),
                         (below_run(title='Base review'), 'the threshold summary under another title'),
                         (below_run(conclusion='cancelled'), 'the threshold result not concluding failure'),
                         (below_run(completed=None), 'no completion time to wait from')):
            with self.subTest(why):
                self.assertEqual(self.read_below([run], [])['state'], 'unknown')

    def test_the_wait_for_a_scored_review_is_the_workflows_review_cap(self):
        workflow_src = (SCRIPT.parents[3] / 'workflows' / 'pr-babysit.js').read_text(encoding='utf-8')
        self.assertIn(f'const REVIEW_CAP_MIN = {int(harvest.GREPTILE_REVIEW_WAIT.total_seconds() // 60)}\n', workflow_src)

    def test_digest_and_aliases_are_pr_replys_comment_digest(self):
        rabbit = 'x\n\n<!-- This is an auto-generated reply by CodeRabbit -->\n\n✅ Addressed in commit a3f8bc8'
        for body, login in ((None, 'a'), ('', 'a'), ('fix this', 'a'), ('📝 nit\r\nline', 'a'), (rabbit, 'coderabbitai[bot]')):
            got = harvest.entry('review', {'id': 1, 'user': {'login': login}, 'html_url': 'u'}, 'coderabbit', body, 't', 't')
            self.assertEqual([got['digest'], *got.get('aliases', [])], harvest.comment_digest.digests(body, login), body)
            if login == 'a':
                self.assertEqual(got['digest'], hashlib.sha256((body or '').encode()).hexdigest()[:12])
                self.assertNotIn('aliases', got)

    def test_only_coderabbits_walkthrough_issue_comment_loses_its_body(self):
        rabbit = 'coderabbitai[bot]'
        # CodeRabbit has opened its walkthrough with a version marker since 2026-11
        for lead in ('', '<!-- coderabbit-ai-generated:v1 -->\n\n'):
            walk = lead + harvest.CR_WALKTHROUGH + '\n<!-- walkthrough_start -->\n## Walkthrough\nsequence diagrams\n<!-- walkthrough_end -->'
            got = harvest.entry('issue', {'id': 5, 'user': {'login': rabbit}, 'html_url': 'u/5'}, 'coderabbit', walk, 't', 't')
            self.assertEqual((got['body'], got['bodyOmitted'], got['bodyLength']), (None, 'coderabbit-walkthrough', len(walk)), lead)
            self.assertEqual([got['digest'], *got.get('aliases', [])], harvest.comment_digest.digests(walk, rabbit), 'the real body\'s digest')
            self.assertEqual((got['commentId'], got['url'], got['kind'], got['source']), (5, 'u/5', 'issue', 'coderabbit'))
        prompt = '\n<details><summary>🤖 Prompt for AI Agents</summary>\nIn @a.c around line 3, fix it.\n</details>'
        kept = [('review-body', rabbit, 'coderabbit', harvest.CR_WALKTHROUGH + '\n<summary>🧹 Nitpick comments (1)</summary>' + prompt),
                ('review', rabbit, 'coderabbit', harvest.CR_WALKTHROUGH + '\n_⚠️ Potential issue_' + prompt),
                ('issue', rabbit, 'coderabbit', harvest.CR_RATE + '\n> ## Review limit reached'),
                ('issue', 'greptile-apps[bot]', 'greptile', harvest.CR_WALKTHROUGH + '\n<!-- greptile_summary -->')]
        for kind, login, src, body in kept:
            got = harvest.entry(kind, {'id': 6, 'user': {'login': login}, 'html_url': 'u/6'}, src, body, 't', 't')
            self.assertEqual(got['body'], body, (kind, src))
            self.assertNotIn('bodyOmitted', got)


class TransientReads(unittest.TestCase):
    """#523: gh_json and pages make a read again on HTTP 502, 503 or 504, as collect.py does; nothing else."""

    def gh(self, answers, call):
        calls, waits = [], []

        def run(*argv, ok=(0,)):
            calls.append(argv)
            got = answers.pop(0) if len(answers) > 1 else answers[0]
            if isinstance(got, Exception):
                raise got
            return 0, got
        with mock.patch.object(harvest, 'run', run), mock.patch.object(harvest.gh_retry.time, 'sleep', waits.append):
            try:
                return call(), calls, waits
            except harvest.Unusable as e:
                return e, calls, waits

    def test_a_transient_error_is_read_again(self):
        got, calls, waits = self.gh([harvest.Unusable('gh pr view 7: HTTP 503'), '{"headRefOid": "x"}'],
                                    lambda: harvest.gh_json('pr', 'view', '7', '--json', 'headRefOid'))
        self.assertEqual((got, len(calls), waits), ({'headRefOid': 'x'}, 2, [2]))

    def test_a_paginated_read_is_read_again_whole(self):
        got, calls, waits = self.gh([harvest.Unusable('gh api: gh: Server Error (HTTP 502)'), '[[1, 2], [3]]'],
                                    lambda: harvest.pages('repos/o/r/issues/7/comments'))
        self.assertEqual((got, waits), ([1, 2, 3], [2]))
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(calls[0][:4], ('gh', 'api', '--paginate', '--slurp'))

    def test_exhaustion_keeps_the_error_contract(self):
        got, calls, waits = self.gh([harvest.Unusable('gh api x: HTTP 504')], lambda: harvest.gh_json('api', 'x'))
        self.assertEqual((type(got), str(got), len(calls), waits), (harvest.Unusable, 'gh api x: HTTP 504', 3, [2, 5]))

    def test_no_retry_of_a_rate_limit_a_mutation_or_a_malformed_answer(self):
        limited = harvest.RateLimited('gh api x: HTTP 503: secondary rate limit', {'resetAt': None})
        mutation = ('api', 'graphql', '-f', 'query=mutation { resolveReviewThread(input: {threadId: "t"}) { thread { id } } }')
        for what, answers, argv, want in (('a rate limit', [limited, '{}'], ('api', 'x'), limited),
                                          ('a mutation', [harvest.Unusable('gh api graphql: HTTP 502'), '{}'], mutation, None),
                                          ('a POST', [harvest.Unusable('gh api: HTTP 502'), '{}'], ('api', 'x', '-f', 'body=y'), None),
                                          ('JSON it cannot read', ['<html>', '{}'], ('api', 'x'), None)):
            with self.subTest(what):
                got, calls, waits = self.gh(answers, lambda: harvest.gh_json(*argv))
                self.assertIsInstance(got, harvest.Unusable)
                if want:
                    self.assertIs(got, want)
                self.assertEqual((len(calls), waits), (1, []))


# hathach/agentrc#614's head (#615): its only CodeRabbit artifact a skipped check run, then our Trigger review tick on
# summary comment 7442856572, an edit of CodeRabbit's without the notice and one appending it.
EVENT_614 = '2026-12-05T18:07:00Z'
SKIP_RUN_614 = {'id': 12, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'skipped', 'started_at': '2026-12-05T18:27:20Z',
                'completed_at': '2026-12-05T18:27:21Z', 'output': {'title': 'Review skipped: manual review required for this OSS repository'}}
SUMMARY_614 = harvest.CR_WALKTHROUGH + '\nsummary\n> - [ ] 🔍 Trigger review'
TICKED_614 = SUMMARY_614.replace('[ ]', '[x]')


def limit_notice(countdown='39 minutes', text=TICKED_614):
    return text + '\n' + harvest.CR_RATE + f'\n> ## Review limit reached\n> **Next included review available in {countdown}.**'


def too_many_notice(text=TICKED_614):
    return text + '\n' + harvest.CR_RATE + ('\n\n> [!IMPORTANT]\n> ## Review skipped\n> \n> Too many files!\n> \n'
                                             '> This PR contains 101 files, which is 1 over the limit of 100.\n')


def revision(body, at, login='coderabbitai', typename='Bot', deleted=None):
    """One userContentEdits node as GitHub gives it: diff holds the whole body at that revision."""
    return {'editedAt': at, 'deletedAt': deleted, 'editor': {'__typename': typename, 'login': login}, 'diff': body}


HISTORY_614 = [revision(limit_notice(), '2026-12-05T18:29:55Z'), revision(TICKED_614 + '\nmore', '2026-12-05T18:29:51Z'),
               revision(TICKED_614, '2026-12-05T18:29:47Z', 'hathach', 'User'), revision(SUMMARY_614, '2026-12-05T18:27:19Z'),
               revision(SUMMARY_614, '2026-12-05T18:08:00Z')]


def summary_614(history=HISTORY_614):
    """Comment 7442856572 as REST reads it at the newest of HISTORY."""
    return {**comment('coderabbitai[bot]', history[0]['diff'], at='2026-12-05T18:08:00Z', updated=history[0]['editedAt'], id_=7442856572),
            'node_id': 'IC_kwDOUTYqXc8AAAABu6D6fA'}


def edits_page(nodes, after=None):
    return {'data': {'node': {'userContentEdits': {'pageInfo': {'hasNextPage': after is not None, 'endCursor': after}, 'nodes': nodes}}}}


class FailClosed(unittest.TestCase):
    """What a first review found failing open: each case must end unknown or with the older, provable state."""

    def test_an_undated_check_run_cannot_be_ordered(self):
        queued = greptile_run('queued', at=None)
        queued['id'] = 10
        self.assertEqual(harvest.greptile(HEAD, [greptile_run('completed', 'success'), queued], [], [], EVENT)['state'], 'unknown')
        self.assertEqual(harvest.greptile(HEAD, [queued], [], [], EVENT)['state'], 'queued', 'a lone queued run needs no ordering')
        cr = {'id': 11, 'name': 'CodeRabbit', 'status': 'queued', 'conclusion': None, 'started_at': None}
        self.assertEqual(harvest.coderabbit(HEAD, [], [cr], [], EVENT)['state'], 'queued')

    def test_coderabbit_reads_the_newer_of_its_status_and_check_run(self):
        queued = status('pending', 'Review queued', '2026-09-25T09:00:00Z')
        done = {'id': 11, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'success',
                'started_at': '2026-09-25T09:50:00Z', 'completed_at': '2026-09-25T10:00:00Z'}
        paused = comment('coderabbitai[bot]', harvest.CR_PAUSED, at='2026-09-25T09:30:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [queued], [done], [paused], EVENT)['state'], 'reviewed', 'a newer run beats the pause and the older status')
        self.assertEqual(harvest.coderabbit(HEAD, [status('success', 'Review completed', '2026-09-25T10:30:00Z')], [done], [], EVENT)['state'], 'reviewed')
        undated = {**done, 'started_at': None, 'completed_at': None, 'status': 'queued'}
        self.assertEqual(harvest.coderabbit(HEAD, [queued], [undated], [], EVENT)['state'], 'unknown', 'a status and an undated run')

    def test_disagreeing_artifacts_at_one_timestamp_are_unknown(self):
        at = '2026-09-25T09:00:00Z'
        run_ = {'id': 11, 'name': 'CodeRabbit', 'status': 'in_progress', 'conclusion': None, 'started_at': at}
        self.assertEqual(harvest.coderabbit(HEAD, [status('success', 'Review completed', at)], [run_], [], EVENT)['state'], 'unknown')
        done = {**run_, 'status': 'completed', 'conclusion': 'success', 'completed_at': at}
        self.assertEqual(harvest.coderabbit(HEAD, [status('success', 'Review completed', at)], [done], [], EVENT)['state'], 'reviewed', 'agreeing artifacts need no order')
        big = comment('greptile-apps[bot]', harvest.GREPTILE_STATUS + '\nToo many files changed for review', at=at)
        self.assertEqual(harvest.greptile(HEAD, [greptile_run('completed', 'success', at=at)], [big], [], EVENT)['state'], 'unknown')
        for pair in ([status('pending', 'Review queued', at), status('success', 'Review completed', at)],
                     [status('success', 'Review completed', at), status('pending', 'Review queued', at)]):
            self.assertEqual(harvest.coderabbit(HEAD, pair, [], [], EVENT)['state'], 'unknown', 'statuses tied in either order')
        working = {**greptile_run('in_progress', at=at), 'id': 10}
        for runs in ([greptile_run('completed', 'success', at=at), working], [working, greptile_run('completed', 'success', at=at)]):
            self.assertEqual(harvest.greptile(HEAD, runs, [], [], EVENT)['state'], 'unknown', 'runs tied in either order')
        self.assertEqual(harvest.greptile(HEAD, [greptile_run('completed', 'success', at=at), {**greptile_run('completed', 'success', at=at), 'id': 10}], [], [], EVENT)['state'],
                         'reviewed', 'runs that read the same need no order')
        failed = comment('greptile-apps[bot]', harvest.GREPTILE_STATUS + '\n' + harvest.GREPTILE_ERROR, at='2026-09-25T09:30:00Z', id_=3)
        big_late = {**big, 'created_at': '2026-09-25T09:30:00Z', 'updated_at': '2026-09-25T09:30:00Z'}
        for issue in ([failed, big_late], [big_late, failed]):
            self.assertEqual(harvest.greptile(HEAD, [], issue, [], EVENT)['state'], 'unknown', 'refusals tied in either order')
        undated = {**status('success', 'Review completed'), 'updated_at': None}
        self.assertEqual(harvest.coderabbit(HEAD, [undated], [], [], EVENT)['state'], 'unknown', 'a lone undated status')
        self.assertEqual(harvest.coderabbit(HEAD, [undated, status('success', 'Review completed')], [], [], EVENT)['state'], 'unknown')
        bot = 'coderabbitai[bot]'
        chatter = comment(bot, 'No rate limit was reached; see coderabbit.ai docs', at='2026-09-25T09:30:00Z', id_=8)
        self.assertEqual(harvest.coderabbit(HEAD, [], [], [chatter], EVENT)['state'], 'absent', 'only the marked notice is a refusal')
        old_pause = comment(bot, harvest.CR_PAUSED, at='2026-09-25T08:30:00Z', id_=9)
        new_pause = comment(bot, harvest.CR_PAUSED, at='2026-09-25T10:30:00Z', id_=10)
        done = status('success', 'Review completed', '2026-09-25T10:00:00Z')
        for issue in ([old_pause, new_pause], [new_pause, old_pause]):
            self.assertEqual(harvest.coderabbit(HEAD, [done], [], issue, EVENT)['kind'], 'paused', 'the newest pause decides, in either order')
        mixed = greptile_run('completed', 'success', 'Greptile encountered an error while reviewing this PR. Try again')
        self.assertEqual(harvest.greptile(HEAD, [mixed], [], [], EVENT)['state'], 'unknown', 'an error summary under success is conflicting')

    def test_an_edited_rate_notice_is_unknown_in_any_order(self):
        bot = 'coderabbitai[bot]'
        plain = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T09:30:00Z', id_=3)
        edited = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T09:40:00Z', updated='2026-09-25T09:45:00Z', id_=4)
        for issue in ([plain, edited], [edited, plain]):
            self.assertEqual(harvest.coderabbit(HEAD, [], [], issue, EVENT)['state'], 'unknown', issue)
        stale = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T06:00:00Z', updated='2026-09-25T07:00:00Z', id_=5)
        self.assertEqual(harvest.coderabbit(HEAD, [], [], [stale], EVENT)['state'], 'absent', 'edited before the head event: an older push')
        superseded = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T08:30:00Z', updated='2026-09-25T09:00:00Z', id_=6)
        done = status('success', 'Review completed', '2026-09-25T10:00:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [done], [], [superseded], EVENT)['state'], 'reviewed', 'older than a status on the head')
        at_once = status('success', 'Review completed', '2026-09-25T09:00:00Z')
        tie = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T09:00:00Z', id_=7)
        self.assertEqual(harvest.coderabbit(HEAD, [at_once], [], [tie], EVENT)['state'], 'unknown', 'one timestamp orders nothing')
        self.assertEqual(harvest.coderabbit(HEAD, [at_once], [], [comment(bot, harvest.CR_PAUSED, at='2026-09-25T09:00:00Z')], EVENT)['state'], 'unknown')

    def test_an_edited_rate_notice_is_dated_by_the_coderabbit_edit_that_introduced_it(self):
        """#615: the summary edited into a notice after our tick, with no rate-limit status or run, is the head's limit."""
        r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614()], EVENT_614, lambda c: iter(HISTORY_614))
        self.assertEqual((r['state'], r['kind'], r['sha'], r['retryAt']), ('settled', 'limited', None, '2026-12-05T19:08:55Z'))
        self.assertIn('comment 7442856572: notice edited in at 2026-12-05T18:29:55Z, its reset counted from 2026-12-05T18:29:55Z', r['evidence'])
        self.assertEqual(harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614()], EVENT_614)['state'], 'unknown', 'no history to read: as before')
        later = [revision(limit_notice() + '\nfooter', '2026-12-05T18:40:00Z'), revision(limit_notice().replace('[x]', '[ ]'), '2026-12-05T18:35:00Z', 'hathach', 'User'),
                 *HISTORY_614]
        r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(later)], EVENT_614, lambda c: iter(later))
        self.assertEqual(r['retryAt'], '2026-12-05T19:08:55Z', 'later edits keeping the countdown, a person\'s included, move no reset')
        bare = [revision(TICKED_614 + '\n' + harvest.CR_RATE, '2026-12-05T18:29:55Z'), *HISTORY_614[1:]]
        self.assertEqual(harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(bare)], EVENT_614, lambda c: iter(bare))['retryAt'],
                         '2026-12-05T19:29:55Z', 'no countdown: an hour after the introduction')
        posted = [revision(limit_notice('10 minutes'), '2026-12-05T18:50:00Z'), revision(limit_notice(), '2026-12-05T18:30:00Z')]
        c = dict(summary_614(posted), created_at='2026-12-05T18:30:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [c], EVENT_614, lambda c: iter(posted))['retryAt'], '2026-12-05T19:00:00Z',
                         'a comment posted with the notice: introduced at its creation')

    def test_a_too_many_files_notice_is_a_skip_and_never_a_rate_limit(self):
        """#733: hathach/agentrc#731's comment 8057683003 at 2026-12-25T08:30:11Z, two minutes after a manual-review check run."""
        reason = 'review skipped: too many files (101, limit 100)'
        history = [revision(too_many_notice(), '2026-12-05T18:29:55Z'), *HISTORY_614[1:]]
        after_limit = [revision(too_many_notice(), '2026-12-05T18:29:55Z'), revision(limit_notice(), '2026-12-05T18:00:00Z'),
                       revision(SUMMARY_614, '2026-12-05T17:00:00Z')]
        for what, h in (('edited in after the manual skip', history), ('a rate limit of an older push before it', after_limit)):
            with self.subTest(what):
                r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(h)], EVENT_614, lambda c: iter(h))
                self.assertEqual((r['state'], r['kind'], r['reason'], r.get('retryAt')), ('settled', 'skipped', reason, None))
        limited = status('success', 'Review rate limited', '2026-12-05T18:29:56Z')
        r = harvest.coderabbit(HEAD, [limited], [], [summary_614(history)], EVENT_614, lambda c: iter(history))
        self.assertEqual((r['kind'], r['reason'], r['sha']), ('skipped', reason, HEAD), 'the notice of a rate-limit status')
        uncounted = [revision(too_many_notice().replace('101 files', 'more files'), '2026-12-05T18:29:55Z'), *HISTORY_614[1:]]
        r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(uncounted)], EVENT_614, lambda c: iter(uncounted))
        self.assertEqual((r['kind'], r['reason']), ('skipped', 'review skipped: too many files'))
        # A real limit after the refusal still waits, from its own edit; so does one whose summary only quotes the words.
        back = [revision(limit_notice(), '2026-12-05T18:40:00Z'), *history]
        r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(back)], EVENT_614, lambda c: iter(back))
        self.assertEqual((r['kind'], r['retryAt']), ('limited', '2026-12-05T19:19:00Z'))
        quoted = [revision(limit_notice(text=TICKED_614 + '\nHandles "Too many files!" notices'), '2026-12-05T18:29:55Z'), *HISTORY_614[1:]]
        self.assertEqual(harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(quoted)], EVENT_614, lambda c: iter(quoted))['kind'], 'limited')
        done = status('success', 'Review completed', '2026-12-05T18:50:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [done], [], [summary_614(history)], EVENT_614, lambda c: iter(history))['state'], 'reviewed')

    def test_tied_notices_of_different_kinds_are_unknown_in_either_order(self):
        at, bot = '2026-09-25T09:30:00Z', 'coderabbitai[bot]'
        run_ = {'id': 11, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'neutral', 'started_at': '2026-09-25T09:29:00Z',
                'completed_at': '2026-09-25T09:30:01Z', 'output': {'title': 'Review rate limited'}}
        files = comment(bot, too_many_notice(), at=at, id_=3)
        for what, body in (('with a countdown', limit_notice()), ('without one', harvest.CR_RATE + '\n> ## Review limit reached')):
            rate = comment(bot, body, at=at, id_=4)
            for path, statuses, checks in (('fresh', [], []), ('status', [status('success', 'Review rate limited', '2026-09-25T09:30:01Z')], []),
                                           ('run', [], [run_])):
                for issue in ([files, rate], [rate, files]):
                    with self.subTest(what, path=path, first=issue[0]['id']):
                        r = harvest.coderabbit(HEAD, statuses, checks, issue, EVENT)
                        self.assertEqual((r['state'], r['kind'], r['retryAt']), ('unknown', None, None), r['reason'])
                        self.assertIn('share 2026-09-25T09:30:00Z and read differently', r['reason'])
                newer = dict(rate, id=5, created_at='2026-09-25T09:30:01Z', updated_at='2026-09-25T09:30:01Z')
                with self.subTest(what, path=path, newest='a rate limit alone'):
                    self.assertEqual(harvest.coderabbit(HEAD, statuses, checks, [files, rate, newer], EVENT)['kind'], 'limited')

    def test_tied_rate_limits_outrank_an_older_files_notice_in_either_order(self):
        bot, at = 'coderabbitai[bot]', '2026-09-25T09:30:00Z'
        files = comment(bot, too_many_notice(), at='2026-09-25T09:00:00Z', id_=3)
        rates = [comment(bot, limit_notice(f'{n} minutes'), at=at, id_=n) for n in (10, 20)]
        for issue in ([files, *rates], [*rates, files]):
            with self.subTest(first=issue[0]['id']):
                r = harvest.coderabbit(HEAD, [], [], issue, EVENT)
                self.assertEqual((r['state'], r['kind'], r['retryAt']), ('settled', 'limited', None), r['reason'])
                self.assertIn(f'share {at} and read differently', r['reason'])

    def test_an_edited_notice_is_dated_by_its_current_episode_and_countdown(self):
        again = [revision(limit_notice('20 minutes'), '2026-12-05T18:50:00Z'), revision(TICKED_614, '2026-12-05T18:45:00Z'), *HISTORY_614]
        r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(again)], EVENT_614, lambda c: iter(again))
        self.assertEqual(r['retryAt'], '2026-12-05T19:10:00Z', 'removed, then reintroduced: the second introduction')
        self.assertIn('comment 7442856572: notice edited in at 2026-12-05T18:50:00Z, its reset counted from 2026-12-05T18:50:00Z', r['evidence'])
        aba = [revision(limit_notice('39 minutes'), '2026-12-05T18:50:00Z'), revision(limit_notice('5 minutes'), '2026-12-05T18:40:00Z'), *HISTORY_614]
        r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(aba)], EVENT_614, lambda c: iter(aba))
        self.assertEqual(r['retryAt'], '2026-12-05T19:29:00Z', 'countdown A, B, A: from the latest A')
        self.assertIn('notice edited in at 2026-12-05T18:29:55Z, its reset counted from 2026-12-05T18:50:00Z', r['evidence'][-2])

    def test_a_coderabbit_edit_repeating_an_ended_countdown_is_a_new_limit(self):
        """PR #598 comment 7184321114: separate limits an hour apart, each "37 minutes"."""
        first = revision(limit_notice('37 minutes'), '2026-12-05T18:29:55Z')
        cases = {
            'a re-limit after the window': [revision(limit_notice('37 minutes'), '2026-12-05T19:31:00Z'), first, *HISTORY_614[1:]],
            'a person\'s edit between them': [revision(limit_notice('37 minutes'), '2026-12-05T19:31:00Z'),
                                              revision(limit_notice('37 minutes').replace('[x]', '[ ]'), '2026-12-05T19:00:00Z', 'hathach', 'User'),
                                              first, *HISTORY_614[1:]],
        }
        for what, history in cases.items():
            with self.subTest(what):
                r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(history)], EVENT_614, lambda c: iter(history))
                self.assertEqual(r['retryAt'], '2026-12-05T20:08:00Z')
                self.assertIn('notice edited in at 2026-12-05T18:29:55Z, its reset counted from 2026-12-05T19:31:00Z', r['evidence'][-2])
        for between in ('2026-12-05T18:50:00Z', '2026-12-05T19:00:00Z'):
            with self.subTest('a CodeRabbit edit keeping the countdown before the repeat', at=between):
                history = [revision(limit_notice('37 minutes'), '2026-12-05T19:10:00Z'), revision(limit_notice('37 minutes') + '\nfooter', between),
                           first, *HISTORY_614[1:]]
                r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(history)], EVENT_614, lambda c: iter(history))
                self.assertEqual(r['retryAt'], '2026-12-05T19:47:00Z')
                self.assertIn('notice edited in at 2026-12-05T18:29:55Z, its reset counted from 2026-12-05T19:10:00Z', r['evidence'][-2])
        chained = [revision(limit_notice('37 minutes') + '\nfooter', '2026-12-05T19:40:00Z'), revision(limit_notice('37 minutes'), '2026-12-05T19:10:00Z'),
                   revision(limit_notice('37 minutes') + '\nfooter', '2026-12-05T19:00:00Z'), first, *HISTORY_614[1:]]
        r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(chained)], EVENT_614, lambda c: iter(chained))
        self.assertEqual(r['retryAt'], '2026-12-05T19:47:00Z', 'an edit inside the repeat\'s window starts no limit, though past an earlier edit\'s')
        renewed = [revision(limit_notice('37 minutes'), '2026-12-05T19:10:00Z'), first, *HISTORY_614[1:]]
        between = comment('coderabbitai[bot]', harvest.CR_RATE + '\n> ## Review limit reached\n> **Next included review available in 17 minutes.**',
                          at='2026-12-05T18:50:00Z', id_=99)
        for issue in ([summary_614(renewed), between], [between, summary_614(renewed)]):
            with self.subTest('an unedited notice between its introduction and its repeat', first=issue[0]['id']):
                r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], issue, EVENT_614, lambda c: iter(renewed))
                self.assertEqual(r['retryAt'], '2026-12-05T19:47:00Z', 'the newest proven limit decides, not the newest introduction')
        late = [revision(limit_notice('37 minutes').replace('[x]', '[ ]'), '2026-12-05T19:31:00Z', 'hathach', 'User'), first, *HISTORY_614[1:]]
        r = harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614(late)], EVENT_614, lambda c: iter(late))
        self.assertEqual(r['retryAt'], '2026-12-05T19:06:55Z', 'a person\'s edit after the window starts no new limit')

    def test_an_edited_notice_is_dated_by_a_revision_a_second_before_the_comments_update(self):
        """#650: REST's updated_at may trail the edit's own time by a second."""
        read = [harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [dict(summary_614(), updated_at=at)], EVENT_614, lambda c: iter(HISTORY_614))
                for at in ('2026-12-05T18:29:55Z', '2026-12-05T18:29:56Z')]
        self.assertEqual((read[1]['kind'], read[1]['retryAt']), ('limited', '2026-12-05T19:08:55Z'), read[1]['reason'])
        self.assertEqual(*read)

    def test_an_edited_notice_stays_unknown_when_its_history_proves_nothing(self):
        def read(history, c=None, event=EVENT_614, statuses=()):
            return harvest.coderabbit(HEAD, list(statuses), [SKIP_RUN_614], [c or summary_614(history)], event, lambda c: iter(history))
        cases = {
            'a person changed the countdown': [revision(limit_notice('1 minute'), '2026-12-05T18:40:00Z', 'hathach', 'User'), *HISTORY_614],
            'a person took the countdown out': [revision(TICKED_614 + '\n' + harvest.CR_RATE, '2026-12-05T18:40:00Z', 'hathach', 'User'),
                                                *HISTORY_614],
            'a person introduced it': [revision(limit_notice(), '2026-12-05T18:29:55Z', 'hathach', 'User'), *HISTORY_614[1:]],
            'a user named like the bot': [revision(limit_notice(), '2026-12-05T18:29:55Z', 'coderabbitai', 'User'), *HISTORY_614[1:]],
            'a deleted revision in the walk': [revision(limit_notice() + '\nx', '2026-12-05T18:40:00Z'),
                                               revision(limit_notice(), '2026-12-05T18:35:00Z', deleted='2026-12-05T18:36:00Z'), *HISTORY_614],
            'a revision with no body': [HISTORY_614[0], dict(HISTORY_614[1], diff=None), *HISTORY_614[2:]],
            'no boundary: the history ends with the notice': HISTORY_614[:1],
            'no history at all': [],
        }
        for what, history in cases.items():
            with self.subTest(what):
                r = read(history, summary_614(history) if history else summary_614())
                self.assertEqual(r['state'], 'unknown')
                self.assertIn('cannot be dated', r['reason'])
        self.assertEqual(read(HISTORY_614, dict(summary_614(), body=limit_notice('38 minutes')))['state'], 'unknown', 'the body moved on since')
        for what, updated in (('its edit time moved on since', '2026-12-05T18:29:57Z'), ('the revision is later than the comment', '2026-12-05T18:29:54Z')):
            with self.subTest(what):
                r = read(HISTORY_614, dict(summary_614(), updated_at=updated))
                self.assertEqual(r['state'], 'unknown')
                self.assertIn('its newest revision is not the comment as read', r['reason'])
        self.assertEqual(read(HISTORY_614, dict(summary_614(), body=limit_notice('38 minutes'), updated_at='2026-12-05T18:29:56Z'))['state'], 'unknown',
                         'a second apart with another body')
        tie = [revision(limit_notice() + '\nfooter', '2026-12-05T18:40:00Z'), *HISTORY_614]
        r = read(tie, statuses=[status('success', 'Review completed', '2026-12-05T18:29:55Z')])
        self.assertEqual(r['state'], 'unknown', 'introduced at a status\'s second: one timestamp orders nothing')
        self.assertIn('share one timestamp', r['reason'])
        r = read(tie, event='2026-12-05T18:29:55Z')
        self.assertEqual(r['state'], 'unknown', 'introduced at the head event\'s second: one timestamp orders nothing')
        self.assertIn('head event\'s second', r['reason'])

    def test_an_edited_notice_does_not_outrank_what_came_after_it(self):
        cosmetic = [revision(limit_notice() + '\nfooter', '2026-12-05T18:40:00Z'), *HISTORY_614]
        done = status('success', 'Review completed', '2026-12-05T18:35:00Z')
        r = harvest.coderabbit(HEAD, [done], [SKIP_RUN_614], [summary_614(cosmetic)], EVENT_614, lambda c: iter(cosmetic))
        self.assertEqual(r['state'], 'reviewed', 'a review after its introduction stands, whatever edit came later')
        r = harvest.coderabbit(HEAD, [done], [SKIP_RUN_614], [summary_614(cosmetic)], '2026-12-05T18:29:55Z', lambda c: iter(cosmetic))
        self.assertEqual(r['state'], 'reviewed', 'introduced at the head event\'s second: a later review still stands')
        relimit = [revision(limit_notice('37 minutes') + '\nfooter', '2026-12-05T19:35:00Z'), revision(limit_notice('37 minutes'), '2026-12-05T19:31:00Z'),
                   revision(limit_notice('37 minutes'), '2026-12-05T18:29:55Z'), *HISTORY_614[1:]]
        for at in ('2026-12-05T19:20:00Z', '2026-12-05T19:31:00Z'):
            with self.subTest('a re-limit after a newer review', at=at):
                r = harvest.coderabbit(HEAD, [status('success', 'Review completed', at)], [SKIP_RUN_614], [summary_614(relimit)], EVENT_614,
                                       lambda c: iter(relimit))
                self.assertEqual(r['state'], 'unknown')
                self.assertIn('counted again after a newer status or run', r['reason'])
        r = harvest.coderabbit(HEAD, [], [], [summary_614()], '2026-12-05T18:35:00Z', lambda c: iter(HISTORY_614))
        self.assertEqual(r['state'], 'absent', 'introduced before the head event: an older push\'s')

    def test_the_edit_history_is_read_only_for_an_edited_notice_nothing_else_dates(self):
        def never(c):
            raise AssertionError('the edit history was read')
        bot = 'coderabbitai[bot]'
        body = harvest.CR_WALKTHROUGH + '\n' + harvest.CR_RATE + '\n> ## Review limit reached\n> **Next included review available in 51 minutes.**'
        paired = comment(bot, body, at='2026-09-25T08:54:33Z', updated='2026-09-25T09:04:19Z', id_=3)
        cases = {'an unedited notice': ([], [], [comment(bot, harvest.CR_RATE, at='2026-09-25T09:30:00Z')], EVENT),
                 'a notice its status dates': ([status('success', 'Review rate limited', '2026-09-25T09:04:18Z')], [], [paired], EVENT),
                 'an edited comment with no notice': ([], [SKIP_RUN_614], [dict(summary_614(), body=TICKED_614)], EVENT_614),
                 'no head event time': ([], [SKIP_RUN_614], [summary_614()], None)}
        for what, (statuses, checks, issue, event) in cases.items():
            with self.subTest(what):
                harvest.coderabbit(HEAD, statuses, checks, issue, event, never)
        self.assertEqual(harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614()], None, never)['state'], 'unknown')

    def test_the_edit_history_is_read_a_bounded_page_at_a_time(self):
        key = lambda cursor=None: ('api', 'graphql', '-f', f'query={harvest.EDITS_QUERY}', '-f', 'id=IC_kwDOUTYqXc8AAAABu6D6fA',
                                   *(['-f', f'c={cursor}'] if cursor else []))
        def read(answers):
            calls = []
            def gh(*argv):
                calls.append(argv)
                return answers[argv]
            with mock.patch.object(harvest, 'gh_json', gh):
                return harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614()], EVENT_614, harvest.edit_history), calls
        r, calls = read({key(): edits_page(HISTORY_614[:2], after='p2')})
        self.assertEqual((r['kind'], r['retryAt'], calls), ('limited', '2026-12-05T19:08:55Z', [key()]),
                         'more edits than one page, but the page holds the boundary: no older page read')
        r, calls = read({key(): edits_page(HISTORY_614[:1], after='p2'), key('p2'): edits_page(HISTORY_614[1:])})
        self.assertEqual((r['retryAt'], calls), ('2026-12-05T19:08:55Z', [key(), key('p2')]))
        endless = {key(): edits_page(HISTORY_614[:1], after='p2'), key('p2'): edits_page([HISTORY_614[0]], after='p3'),
                   key('p3'): edits_page([HISTORY_614[0]], after='p4')}
        r, calls = read(endless)
        self.assertEqual((r['state'], len(calls)), ('unknown', harvest.EDIT_PAGES), 'no boundary within the bound')
        for what, answer in (('errors', {'errors': [{'message': 'Something went wrong'}], 'data': edits_page(HISTORY_614)['data']}),
                             ('no node', {'data': {'node': None}}), ('no cursor', edits_page(HISTORY_614[:1], after=''))):
            with self.subTest(what):
                self.assertEqual(read({key(): answer})[0]['state'], 'unknown')
        with mock.patch.object(harvest, 'gh_json', side_effect=harvest.Unusable('gh api graphql: HTTP 502')):
            self.assertEqual(harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614()], EVENT_614, harvest.edit_history)['state'], 'unknown')
        with mock.patch.object(harvest, 'gh_json', side_effect=harvest.RateLimited('limited', {'resetAt': 'x'})):
            with self.assertRaises(harvest.RateLimited, msg='GitHub\'s own limit is reported as harvest reports it, never unknown'):
                harvest.coderabbit(HEAD, [], [SKIP_RUN_614], [summary_614()], EVENT_614, harvest.edit_history)

    def test_a_rate_limit_status_dates_the_notice_it_edits(self):
        """#82: CodeRabbit edited its walkthrough into a rate-limit notice a second after its "Review rate limited" status."""
        bot = 'coderabbitai[bot]'
        body = harvest.CR_WALKTHROUGH + '\n' + harvest.CR_RATE + '\n> ## Review limit reached\n> **Next included review available in 51 minutes.**'
        notice = comment(bot, body, at='2026-09-25T08:54:33Z', updated='2026-09-25T09:04:19Z', id_=3)
        limited = status('success', 'Review rate limited', '2026-09-25T09:04:18Z')
        r = harvest.coderabbit(HEAD, [limited], [], [notice], EVENT)
        self.assertEqual((r['state'], r['kind'], r['sha'], r['retryAt']), ('settled', 'limited', HEAD, '2026-09-25T09:55:19Z'))
        self.assertIn('comment 3', r['evidence'])
        tie = comment(bot, body, at='2026-09-25T08:54:33Z', updated='2026-09-25T09:04:18Z', id_=3)
        self.assertEqual(harvest.coderabbit(HEAD, [limited], [], [tie], EVENT)['retryAt'], '2026-09-25T09:55:18Z', 'a notice at the status\'s second agrees with it')
        alone = harvest.coderabbit(HEAD, [limited], [], [], EVENT)
        self.assertEqual((alone['kind'], alone['retryAt']), ('limited', '2026-09-25T10:04:18Z'), 'the status alone: an hour after it')
        self.assertIn('no notice, reset estimated an hour after the limit', alone['reason'])
        older = comment(bot, body, at='2026-09-25T08:00:00Z', updated='2026-09-25T08:10:00Z', id_=4)
        self.assertEqual(harvest.coderabbit(HEAD, [limited], [], [older], EVENT)['retryAt'], '2026-09-25T09:01:00Z',
                         'a notice after the head event with nothing between it and the status is its notice (#138)')
        self.assertEqual(harvest.coderabbit(HEAD, [], [], [notice], EVENT)['state'], 'unknown', 'without the status the edit still cannot be dated')
        later = status('success', 'Review completed', '2026-09-25T10:00:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [limited, later], [], [notice], EVENT)['state'], 'reviewed', 'a newer review supersedes the limit')
        run_ = {'id': 11, 'name': 'CodeRabbit', 'status': 'in_progress', 'conclusion': None, 'started_at': '2026-09-25T09:30:00Z'}
        self.assertEqual(harvest.coderabbit(HEAD, [limited], [run_], [notice], EVENT)['state'], 'working', 'a newer run supersedes it too')
        pause = comment(bot, harvest.CR_PAUSED, at='2026-09-25T09:10:00Z', id_=5)
        self.assertEqual(harvest.coderabbit(HEAD, [limited], [], [notice, pause], EVENT)['kind'], 'paused')
        soon = comment(bot, body.replace('51 minutes', '1 minute'), at='2026-09-25T08:54:33Z', updated='2026-09-25T09:04:19Z', id_=6)
        for issue in ([notice, soon], [soon, notice]):
            r = harvest.coderabbit(HEAD, [limited], [], issue, EVENT)
            self.assertEqual((r['kind'], r['retryAt']), ('limited', None), 'tied notices with different countdowns give no reset time')
            self.assertIn('read differently', r['reason'])
        posted = [comment(bot, harvest.CR_RATE + f'\n> **Next included review available in {n}.**', at='2026-09-25T09:30:00Z', id_=i)
                  for i, n in ((7, '1 minute'), (8, '51 minutes'))]
        for issue in (posted, posted[::-1]):
            r = harvest.coderabbit(HEAD, [], [], issue, EVENT)
            self.assertEqual((r['kind'], r['retryAt']), ('limited', None), 'so do tied unedited ones')

    def test_a_rate_limit_status_pairs_its_notice_either_side_unless_something_came_between(self):
        """#138: the notice was edited a second before its "Review rate limited" status, and no reset was read."""
        bot = 'coderabbitai[bot]'
        body = harvest.CR_WALKTHROUGH + '\n' + harvest.CR_RATE + '\n> ## Review limit reached\n> **Next included review available in 40 minutes.**'
        limited = status('success', 'Review rate limited', '2026-09-25T12:08:35Z')
        notice = lambda updated, text=body: comment(bot, text, at='2026-09-25T07:00:00Z', updated=updated, id_=3)
        for updated, reset in (('2026-09-25T12:08:30Z', '2026-09-25T12:48:30Z'), ('2026-09-25T12:08:34Z', '2026-09-25T12:48:34Z'),
                               ('2026-09-25T12:08:35Z', '2026-09-25T12:48:35Z'), ('2026-09-25T12:08:36Z', '2026-09-25T12:48:36Z')):
            with self.subTest(updated):
                r = harvest.coderabbit(HEAD, [limited], [], [notice(updated)], EVENT)
                self.assertEqual((r['kind'], r['retryAt']), ('limited', reset))
        unpaired = '2026-09-25T13:08:35Z'  # no notice of its own: an hour after the status
        self.assertEqual(harvest.coderabbit(HEAD, [limited], [], [notice('2026-09-25T07:59:59Z')], EVENT)['retryAt'], unpaired, 'about an older push')
        run_ = {'id': 11, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': 'success',
                'started_at': '2026-09-25T12:08:31Z', 'completed_at': '2026-09-25T12:08:32Z'}
        self.assertEqual(harvest.coderabbit(HEAD, [limited], [run_], [notice('2026-09-25T12:08:30Z')], EVENT)['retryAt'], unpaired, 'a run came between')
        working = status('pending', 'Review in progress', '2026-09-25T12:08:32Z')
        self.assertEqual(harvest.coderabbit(HEAD, [working, limited], [], [notice('2026-09-25T12:08:30Z')], EVENT)['retryAt'], unpaired,
                         'another status came between')
        self.assertEqual(harvest.coderabbit(HEAD, [working, limited], [], [notice('2026-09-25T12:08:34Z')], EVENT)['retryAt'], '2026-09-25T12:48:34Z')
        self.assertEqual(harvest.coderabbit(HEAD, [limited], [], [notice('2026-09-25T12:08:30Z')], None)['retryAt'], unpaired,
                         'nothing dates the head: only a notice at or after the status is its')
        bare = notice('2026-09-25T12:08:34Z', harvest.CR_WALKTHROUGH + '\n' + harvest.CR_RATE + '\n> ## Review limit reached')
        first, again = (harvest.coderabbit(HEAD, [limited], [], [bare], EVENT) for _ in range(2))
        self.assertEqual((first['retryAt'], again['retryAt']), ('2026-09-25T13:08:34Z', '2026-09-25T13:08:34Z'),
                         'no countdown: an hour after the notice, the same on every harvest')
        self.assertIn('reset estimated an hour after the notice', first['reason'])
        posted = comment(bot, harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T09:30:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [], [], [posted], EVENT)['retryAt'], '2026-09-25T10:30:00Z', 'an unedited one alike')
        unread = harvest.coderabbit(HEAD, [limited], [], [notice('2026-09-25T12:08:34Z', body.replace('40 minutes', '3 days'))], EVENT)
        self.assertEqual((unread['kind'], unread['retryAt']), ('limited', None), 'a countdown that does not read is not estimated')
        self.assertIn('its countdown did not read', unread['reason'])

    def test_a_rate_limited_check_run_dates_the_notice_edited_before_it(self):
        """#336: the summary was edited into the notice a second or two before the run completed neutral."""
        bot = 'coderabbitai[bot]'
        body = harvest.CR_WALKTHROUGH + '\n' + harvest.CR_RATE + '\n> ## Review limit reached\n> **Next included review available in 33 minutes.**'
        notice = lambda updated, text=body: comment(bot, text, at='2026-09-25T07:00:00Z', updated=updated, id_=3)
        run = lambda done='2026-09-25T09:56:48Z', conclusion='neutral', title='Review rate limited', id_=11: {
            'id': id_, 'name': 'CodeRabbit', 'status': 'completed', 'conclusion': conclusion, 'started_at': minutes_after(done, -1).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'completed_at': done, 'output': {'title': title}}
        for updated in ('2026-09-25T09:56:46Z', '2026-09-25T09:56:47Z', '2026-09-25T09:56:48Z', '2026-09-25T09:56:49Z'):
            with self.subTest(updated):
                first, again = (harvest.coderabbit(HEAD, [], [run()], [notice(updated)], EVENT) for _ in range(2))
                self.assertEqual((first['state'], first['kind'], first['sha']), ('settled', 'limited', HEAD))
                self.assertEqual(first['retryAt'], harvest.after({'updated_at': updated}, timedelta(minutes=33)))
                self.assertEqual(again['retryAt'], first['retryAt'], 'the same on every harvest')
                self.assertIn('comment 3', first['evidence'])
        alone = harvest.coderabbit(HEAD, [], [run()], [], EVENT)
        self.assertEqual((alone['kind'], alone['retryAt']), ('limited', '2026-09-25T10:56:48Z'), 'no notice: an hour after the run')
        self.assertEqual(harvest.coderabbit(HEAD, [], [run()], [notice('2026-09-25T07:59:59Z')], EVENT)['retryAt'], '2026-09-25T10:56:48Z',
                         'a notice before the head event is about an older push')
        skipped = run('2026-09-25T09:50:00Z', 'skipped', 'Review skipped', 10)
        self.assertEqual(harvest.coderabbit(HEAD, [], [skipped, run()], [notice('2026-09-25T09:49:00Z')], EVENT)['retryAt'], '2026-09-25T10:56:48Z',
                         'an earlier run came between the notice and the limit')
        self.assertEqual(harvest.coderabbit(HEAD, [], [skipped, run()], [notice('2026-09-25T09:56:47Z')], EVENT)['retryAt'], '2026-09-25T10:29:47Z')
        working = status('pending', 'Review in progress', '2026-09-25T09:52:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [working], [run()], [notice('2026-09-25T09:51:00Z')], EVENT)['retryAt'], '2026-09-25T10:56:48Z',
                         'a status came between')
        later = status('success', 'Review completed', '2026-09-25T10:30:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [later], [run()], [notice('2026-09-25T09:56:47Z')], EVENT)['state'], 'reviewed')
        unread = harvest.coderabbit(HEAD, [], [run()], [notice('2026-09-25T09:56:47Z', body.replace('33 minutes', '3 days'))], EVENT)
        self.assertEqual((unread['kind'], unread['retryAt']), ('limited', None), 'a countdown that does not read is not estimated')
        other = harvest.coderabbit(HEAD, [], [run(title='Something else')], [], EVENT)
        self.assertEqual(other['state'], 'unknown', 'only the rate-limit title reads')
        tie = status('success', 'Review rate limited', '2026-09-25T09:56:48Z')
        for updated, reset in ((None, '2026-09-25T10:56:48Z'), ('2026-09-25T09:56:47Z', '2026-09-25T10:29:47Z'),
                               ('2026-09-25T09:56:48Z', '2026-09-25T10:29:48Z'), ('2026-09-25T09:56:49Z', '2026-09-25T10:29:49Z')):
            with self.subTest(tie=updated):
                r = harvest.coderabbit(HEAD, [tie], [run()], [notice(updated)] if updated else [], EVENT)
                self.assertEqual((r['kind'], r['retryAt']), ('limited', reset), 'a status and run at one second agree, and pair as either does')
        self.assertEqual(harvest.coderabbit(HEAD, [tie], [skipped, run()], [notice('2026-09-25T09:49:00Z')], EVENT)['retryAt'], '2026-09-25T10:56:48Z',
                         'an earlier run came between the notice and a tied limit too')
        pending = status('pending', 'Review in progress', '2026-09-25T09:50:00Z')
        self.assertEqual(harvest.coderabbit(HEAD, [pending], [run()], [notice('2026-09-25T09:55:00Z')], '2026-09-25T09:56:48Z')['retryAt'],
                         '2026-09-25T10:56:48Z', 'a head event at the limit still floors its notice')
        twins = [run(title='Something else', id_=12), run()]
        for runs in (twins, twins[::-1]):
            self.assertEqual(harvest.coderabbit(HEAD, [], runs, [], EVENT)['state'], 'unknown', 'runs at one start that read differently')

    def test_a_rate_limit_countdown_reads_or_is_none(self):
        def at(countdown, updated='2026-09-25T09:00:00Z'):
            return harvest.retry_at({'body': f'> **Next included review available in {countdown}.**', 'updated_at': updated})
        self.assertEqual(at('51 minutes'), '2026-09-25T09:51:00Z')
        self.assertEqual(at('1 minute'), '2026-09-25T09:01:00Z')
        self.assertEqual(at('1 hour and 3 minutes'), '2026-09-25T10:03:00Z')
        self.assertEqual(at('2 hours, 5 minutes and 30 seconds'), '2026-09-25T11:05:30Z')
        self.assertEqual(at('0 minutes'), '2026-09-25T09:00:00Z')
        for bad in ('a few minutes', '51 minutes or so', '5 minutes and 3 minutes', '3 days', ''):
            self.assertIsNone(at(bad), bad)
        self.assertIsNone(harvest.retry_at({'body': 'Review limit reached', 'updated_at': '2026-09-25T09:00:00Z'}))
        self.assertIsNone(harvest.retry_at(None))
        plain = comment('coderabbitai[bot]', harvest.CR_RATE + '\n> **Next included review available in 10 minutes.**', at='2026-09-25T09:30:00Z')
        r = harvest.coderabbit(HEAD, [], [], [plain], EVENT)
        self.assertEqual((r['kind'], r['retryAt']), ('limited', '2026-09-25T09:40:00Z'), 'an unedited notice counts from its posting')

    def test_copilot_reads_its_newest_submitted_review_on_the_head(self):
        cop = 'copilot-pull-request-reviewer[bot]'
        def v(body, commit=HEAD, at='2026-09-25T09:00:00Z', state='COMMENTED', id_=1):
            return review(cop, commit, body, at, id_) | {'state': state}
        overview = '<!-- ccr-overview-v2 -->\n### Approval recommended'
        excluded = harvest.COPILOT_NO_FILES + ' Check if the **Files changed** are included in default exclusions.'
        cases = [
            ([v(harvest.COPILOT_QUOTA[0])], ('settled', 'limited', HEAD)),
            ([v('Copilot was unable to review this pull request because the user who requested the review has insufficient remaining quota.')],
             ('settled', 'limited', HEAD)),
            ([v('Copilot was unable to review this pull request because the user who requested the review has insufficient remaining quota. '
                'Try requesting a review at a lower effort level.')], ('settled', 'limited', HEAD)),
            ([v(harvest.COPILOT_QUOTA[0] + '\n\n' + harvest.COPILOT_QUOTA_HINT)], ('settled', 'limited', HEAD)),
            ([v(harvest.COPILOT_QUOTA[1] + ' Try requesting a review at a lower effort level. Or upgrade.')], ('unknown', None, None)),
            ([v(harvest.COPILOT_QUOTA[1] + ' Try something else.')], ('unknown', None, None)),
            ([v(harvest.COPILOT_QUOTA_HINT)], ('unknown', None, None)),
            ([v('Copilot was unable to review this pull request because the user who requested the review has no seat.')], ('unknown', None, None)),
            ([v(excluded)], ('settled', 'skipped', HEAD)),
            ([v(overview)], ('reviewed', None, HEAD)),
            ([v('## Pull request overview\nx')], ('reviewed', None, HEAD)),
            ([v('Copilot was unable to review this pull request because it is on fire.')], ('unknown', None, None)),
            ([v('Something new')], ('unknown', None, None)),
            ([v(overview, commit=OLD)], ('absent', None, None)),
            ([v(overview, state='PENDING')], ('absent', None, None)),
            ([v(overview, state='DISMISSED')], ('absent', None, None)),
            ([review('coderabbitai[bot]', HEAD, overview)], ('absent', None, None)),
            ([], ('absent', None, None)),
            ([v(overview, at='2026-09-25T09:00:00Z', id_=1), v(harvest.COPILOT_QUOTA[0], at='2026-09-25T10:00:00Z', id_=2)], ('settled', 'limited', HEAD)),
            ([v(overview, id_=1), v(harvest.COPILOT_QUOTA[0], id_=2)], ('unknown', None, None)),
            ([v(overview, id_=1), v(harvest.COPILOT_QUOTA[0], at=None, id_=2)], ('unknown', None, None)),
        ]
        for reviews, want in cases:
            r = harvest.copilot(HEAD, reviews)
            self.assertEqual((r['state'], r['kind'], r['sha']), want, reviews)

    def test_unfamiliar_artifacts_are_unknown(self):
        self.assertEqual(harvest.coderabbit(HEAD, [status('success', 'Something new')], [], [], EVENT)['state'], 'unknown')
        undated = greptile_run('completed', 'success', at=None)
        refusal = comment('greptile-apps[bot]', harvest.GREPTILE_STATUS + '\nToo many files changed for review', at='2026-09-25T09:30:00Z')
        self.assertEqual(harvest.greptile(HEAD, [undated], [refusal], [], EVENT)['state'], 'unknown')

    def test_a_timeline_event_about_another_commit_dates_nothing(self):
        timeline = [{'event': 'reopened', 'created_at': '2026-09-25T09:00:00Z', 'commit_id': OLD}]
        view = {'headRefName': 'fix', 'headRepository': {'name': 'r', 'nameWithOwner': 'o/r'}, 'headRepositoryOwner': {'login': 'o'}}
        with mock.patch.object(harvest, 'gh_json', return_value=[{'workflow_runs': []}]), mock.patch.object(harvest, 'pages', return_value=timeline):
            self.assertEqual(harvest.head_event('o/r', 7, view, HEAD)[0], None)
            timeline[0]['commit_id'] = None
            self.assertEqual(harvest.head_event('o/r', 7, view, HEAD)[0], '2026-09-25T09:00:00Z', 'GitHub leaves a reopen\'s commit_id null')


SEARCH = ('api', '-X', 'GET', 'search/issues', '-f', 'q=repo:o/r is:pr reviewed-by:app/greptile-apps', '-f', 'sort=updated', '-f', 'order=desc',
          '-f', 'per_page=10')
# hathach/agentrc#498's review 5830338135, the one pause notice the repository got (#515).
PAUSE_498 = ('Greptile has paused reviews on this repository \u2014 it used its 100 free open-source review credits for this billing period. '
             'Reviews resume automatically on December 1. To continue before then, an organization admin can keep reviews running.')
CREDIT_PAUSE = comment('greptile-apps[bot]', "Your organization's open-source credits are used up. Approved open-source repositories resume "
                       'when the next monthly credits arrive, or a billing admin can [let them use standard credits](https://x) to resume '
                       'now.\n\n<!-- greptile-credit-pause:99e64249-e9cb-4714-8d4b-877faeb2b786 -->', at='2026-12-25T16:05:49Z', id_=8070654969)


class RepositoryPause(unittest.TestCase):
    """#515: Greptile posts its pause on one PR; an absent Greptile on another reads it from the repository."""
    ABSENT = harvest.record('greptile', 'absent', 'no check run and no applicable refusal on the head')
    NOW = datetime.fromisoformat('2026-11-10T09:00:00+00:00')

    def read(self, by_pr, issue=(), own=(), now=NOW, fail=None, incomplete=False, first=None, since=None, since_total=None, event_at=None):
        """repo_paused on PR 503 with each other PR's reviews in by_pr and the repository's issue comments: `first` the
        PRs the newest-ten search finds (503 and by_pr's by default), `since` those the search of PRs updated since the
        notice finds (by_pr's), of since_total in all (all of them)."""
        calls = []
        first = [503, *by_pr] if first is None else first
        since = list(by_pr) if since is None else since

        def gh_json(*argv):
            calls.append(argv[-1])
            if fail and fail in ' '.join(argv):
                raise fail_with
            if argv[1:] == SEARCH[1:]:
                return {'total_count': 99, 'incomplete_results': incomplete, 'items': [{'number': n} for n in first]}
            if argv[:4] == SEARCH[:4] and argv[5].startswith(SEARCH[5] + ' updated:>=') and argv[6:-1] == SEARCH[6:-1] and argv[-1] == 'per_page=100':
                calls[-1] = argv[5]
                return {'total_count': len(since) if since_total is None else since_total, 'incomplete_results': incomplete,
                        'items': [{'number': n} for n in since]}
            if argv[-1] == 'repos/o/r/issues/comments?sort=created&direction=desc&per_page=100':
                return list(issue)
            raise AssertionError(argv)

        def pages(path, key=None):
            calls.append(path)
            if fail and fail in path:
                raise fail_with
            return by_pr[int(path.split('/')[-2])]
        fail_with = harvest.Unusable('gh: HTTP 502') if fail else None
        with mock.patch.object(harvest, 'gh_json', gh_json), mock.patch.object(harvest, 'pages', pages):
            return harvest.repo_paused('o/r', 503, list(own), dict(self.ABSENT), event_at, now), calls

    def test_a_pause_on_another_pr_settles_greptile_limited_until_its_resume_date(self):
        notice = greptile_review(OLD, at='2026-11-09T18:01:03Z', id_=5830338135, body=PAUSE_498)
        r, calls = self.read({498: [notice], 500: []})
        self.assertEqual((r['state'], r['kind'], r['sha'], r['retryAt']), ('settled', 'limited', None, '2026-12-01T00:00:00Z'))
        self.assertEqual(r['evidence'], ['review 5830338135 on PR #498'])
        self.assertIn('at 2026-11-09T18:01:03Z, until 2026-12-01T00:00:00Z (as it states)', r['reason'])
        self.assertIn('no newer Greptile review on the 2 PR(s) it reviewed updated since', r['reason'])
        self.assertIn('q=repo:o/r is:pr reviewed-by:app/greptile-apps updated:>=2026-11-09T18:01:03Z', calls)
        self.assertNotIn('repos/o/r/pulls/503/reviews', calls, "the PR's own reviews are not read twice")

    def test_a_newer_review_is_looked_for_on_this_pr_and_every_pr_updated_since_the_notice(self):
        # Coordinator review of #515: this PR and a PR with a newer review both outside the newest ten.
        notice = greptile_review(OLD, at='2026-11-09T18:01:03Z', id_=1, body=PAUSE_498)
        own = [greptile_review(HEAD, at='2026-11-09T19:00:00Z', id_=3)]
        r, _ = self.read({498: [notice]}, own=own, first=[498])
        self.assertEqual(r['state'], 'absent', "this PR's own newer review ends it")
        self.assertIn('ended by review 3 on PR #503', r['reason'])
        later = greptile_review(OLD, at='2026-11-09T19:00:00Z', id_=2)
        r, _ = self.read({498: [notice], 600: [later]}, first=[498])
        self.assertEqual(r['state'], 'absent', 'a PR past the newest ten, updated since the notice')
        r, _ = self.read({498: [notice]}, since_total=harvest.PAUSE_SINCE + 1)
        self.assertEqual(r['state'], 'unknown', 'more PRs updated since than one page holds')
        self.assertIn('no newer review can be ruled out', r['reason'])
        r, calls = self.read({498: [notice]}, since_total=harvest.PAUSE_SINCE + 1, now=datetime.fromisoformat('2026-12-01T00:00:00+00:00'))
        self.assertEqual(r['state'], 'absent', 'a notice past its resume date needs no newer review ruled out')
        self.assertIn('ended 2026-12-01T00:00:00Z', r['reason'])
        self.assertFalse([c for c in calls if 'updated:>=' in c], 'nor the search for one')

    def test_a_credit_pause_comment_settles_greptile_limited(self):
        """#737: adafruit/tinyuf2#697's notice, by the hidden marker alone."""
        self.assertNotIn(harvest.GREPTILE_PAUSED, CREDIT_PAUSE['body'])
        now = datetime.fromisoformat('2026-12-26T00:00:00+00:00')
        r, _ = self.read({498: []}, issue=[CREDIT_PAUSE], now=now)
        self.assertEqual((r['state'], r['kind'], r['retryAt']), ('settled', 'limited', None))
        self.assertIn('until 2027-01-25T16:05:49Z (a billing period, as it names no resume date)', r['reason'])
        r, _ = self.read({498: []}, issue=[CREDIT_PAUSE | {'user': user('greptile-fan')}], now=now)
        self.assertEqual(r['state'], 'absent')
        r = harvest.greptile(HEAD, [], [CREDIT_PAUSE], [], EVENT, now)
        self.assertEqual((r['state'], r['kind']), ('settled', 'limited'), 'on the head itself')

    def test_a_pause_on_the_head_counts_only_while_it_stands(self):
        at, within = '2026-11-09T18:01:03Z', datetime.fromisoformat('2026-11-30T23:59:59+00:00')
        undated = harvest.GREPTILE_PAUSED + '.'
        for shape, notice in (('comment', lambda body: ([comment(harvest.GREPTILE_BOT, body, at=at, id_=9)], [])),
                              ('review', lambda body: ([], [greptile_review(HEAD, at=at, id_=1, body=body)]))):
            for what, body, newer, now, stands in (
                    ('in force', PAUSE_498, [], within, True),
                    ('undated, in force', undated, [], within, True),
                    ('credit pause, in force', CREDIT_PAUSE['body'], [], within, True),
                    ('an older review', PAUSE_498, [greptile_review(OLD, at='2026-11-09T18:01:02Z', id_=2)], within, True),
                    ('its resume date passed', PAUSE_498, [], datetime.fromisoformat('2026-12-01T00:00:00+00:00'), False),
                    ('undated, a billing period on', undated, [], minutes_after(at, 31 * 24 * 60), False),
                    ('credit pause, a billing period on', CREDIT_PAUSE['body'], [], minutes_after(at, 31 * 24 * 60), False),
                    ('a newer review', PAUSE_498, [greptile_review(OLD, at='2026-11-09T19:00:00Z', id_=2)], within, False)):
                issue, reviews = notice(body)
                with self.subTest(what, shape=shape):
                    r = harvest.greptile(HEAD, [], issue, reviews + newer, EVENT, now)
                    self.assertEqual((r['state'], r['kind']), ('settled', 'limited') if stands else ('absent', None), r['reason'])
                    run_ = greptile_run('completed', 'success', at='2026-11-09T18:00:00Z')
                    r = harvest.greptile(HEAD, [run_], issue, reviews + newer, EVENT, now)
                    self.assertEqual(r['state'], 'settled' if stands else 'reviewed', 'an ended pause leaves the check run to read')

    def test_a_newer_greptile_review_or_the_resume_date_ends_it(self):
        notice = greptile_review(OLD, at='2026-11-09T18:01:03Z', id_=1, body=PAUSE_498)
        later = greptile_review(OLD, at='2026-11-09T19:00:00Z', id_=2)
        r, _ = self.read({498: [notice], 500: [later]})
        self.assertEqual(r['state'], 'absent')
        self.assertIn('ended by review 2 on PR #500 at 2026-11-09T19:00:00Z', r['reason'])
        r, _ = self.read({498: [notice]}, own=[greptile_review(HEAD, at='2026-11-09T19:00:00Z', id_=3)])
        self.assertEqual(r['state'], 'absent', "a review on this PR's older head ends it too")
        r, _ = self.read({498: [notice]}, now=datetime.fromisoformat('2026-12-01T00:00:00+00:00'))
        self.assertEqual(r['state'], 'absent')
        self.assertIn('ended 2026-12-01T00:00:00Z', r['reason'])
        earlier = greptile_review(OLD, at='2026-11-09T17:00:00Z', id_=4)
        self.assertEqual(self.read({498: [notice], 500: [earlier]})[0]['state'], 'settled', 'a review before the notice ends nothing')

    def test_the_first_newer_review_ends_the_search_but_not_the_choice_of_notice(self):
        old = greptile_review(OLD, at='2026-11-08T00:00:00Z', id_=1, body=PAUSE_498)
        ended_old = greptile_review(OLD, at='2026-11-08T12:00:00Z', id_=2)
        notice = greptile_review(OLD, at='2026-11-09T18:01:03Z', id_=3, body=PAUSE_498)
        r, calls = self.read({497: [old, ended_old], 498: [notice]}, since=[497, 498])
        self.assertEqual((r['state'], r['evidence']), ('settled', ['review 3 on PR #498']), 'the newest notice is chosen from every PR read')
        later = greptile_review(OLD, at='2026-11-09T19:00:00Z', id_=4)
        r, calls = self.read({498: [notice], 500: [later], 600: []}, since=[500, 600, 498], first=[498])
        self.assertIn('ended by review 4 on PR #500', r['reason'])
        self.assertNotIn('repos/o/r/pulls/600/reviews', calls, 'no PR is read past the first newer review')

    def test_a_head_event_inside_the_trigger_grace_reads_no_repository(self):
        notice = greptile_review(OLD, at='2026-11-09T18:01:03Z', id_=1, body=PAUSE_498)
        r, calls = self.read({498: [notice]}, event_at='2026-11-10T08:58:01Z')
        self.assertEqual((r['state'], calls), ('absent', []))
        self.assertIn('read from 2 minutes after the head event at 2026-11-10T08:58:01Z', r['reason'])
        self.assertEqual(self.read({498: [notice]}, event_at='2026-11-10T08:58:00Z')[0]['state'], 'settled', 'read once the grace is out')
        self.assertEqual(self.read({498: [notice]}, event_at=None)[0]['state'], 'settled', 'an undated head event postpones nothing')

    def test_the_grace_is_the_workflows_greptile_trigger_grace(self):
        # Longer than the workflow's, an @greptileai could be posted before the notices are read.
        js = (Path(__file__).resolve().parents[1] / 'workflows' / 'pr-babysit.js').read_text(encoding='utf-8')
        minutes = int(re.search(r'^const GREPTILE_GRACE_MIN = (\d+)$', js, re.M)[1])
        self.assertEqual(harvest.PAUSE_GRACE, timedelta(minutes=minutes))

    def test_a_notice_naming_no_resume_date_stands_one_billing_period(self):
        undated = greptile_review(OLD, at='2026-11-01T00:00:00Z', id_=1, body=harvest.GREPTILE_PAUSED + '.')
        r, _ = self.read({498: [undated]})
        self.assertEqual((r['state'], r['retryAt']), ('settled', None))
        self.assertIn('until 2026-12-02T00:00:00Z (a billing period, as it names no resume date)', r['reason'])
        old = dict(undated, submitted_at='2026-09-01T00:00:00Z')
        self.assertEqual(self.read({498: [old]})[0]['state'], 'absent', 'a historic pause is not carried forever')

    def test_only_greptiles_own_account_pauses_it(self):
        for login in ('hathach', 'greptile-fan', 'greptile-apps'):
            with self.subTest(login):
                prose = greptile_review(OLD, at='2026-11-09T18:01:03Z', id_=1, body=PAUSE_498) | {'user': user(login)}
                comment_ = comment(login, PAUSE_498, at='2026-11-09T18:01:03Z', id_=9)
                r, _ = self.read({498: [prose]}, issue=[comment_])
                self.assertEqual(r['state'], 'absent', login)
                self.assertIn('no Greptile pause notice on this PR, among', r['reason'])

    def test_a_notice_in_an_issue_comment_counts(self):
        notice = comment(harvest.GREPTILE_BOT, PAUSE_498, at='2026-11-09T18:01:03Z', id_=9) | {'html_url': 'https://github.com/o/r/pull/498#c9'}
        r, _ = self.read({498: []}, issue=[notice])
        self.assertEqual((r['state'], r['kind'], r['evidence']), ('settled', 'limited', ['comment 9 on https://github.com/o/r/pull/498#c9']))

    def test_an_unreadable_repository_is_unknown_never_absent(self):
        notice = greptile_review(OLD, at='2026-11-09T18:01:03Z', id_=1, body=PAUSE_498)
        for where in ('search/issues', 'updated:>=', 'pulls/498/reviews', 'issues/comments'):
            with self.subTest(where):
                r, _ = self.read({498: [notice]}, fail=where)
                self.assertEqual(r['state'], 'unknown')
                self.assertIn("the repository's Greptile pause notices did not read (gh: HTTP 502)", r['reason'])
        r, _ = self.read({498: []}, incomplete=True)
        self.assertEqual(r['state'], 'unknown', 'a search that may have missed the notice proves no absence')
        self.assertIn('incomplete results', r['reason'])
        with mock.patch.object(harvest, 'gh_json', side_effect=harvest.RateLimited('limited', {'resetAt': 'x'})):
            with self.assertRaises(harvest.RateLimited):
                harvest.repo_paused('o/r', 503, [], dict(self.ABSENT), None, self.NOW)


def threads_key(cursor=None):
    """FakeGh's key for one page of harvest.py's review threads query on o/r PR 7."""
    return ' '.join(['api', 'graphql', '-f', f'query={harvest.THREADS_QUERY}', '-f', 'o=o', '-f', 'r=r', '-F', 'p=7',
                     *(['-f', f'c={cursor}'] if cursor else [])])


def threads_page(nodes, after=None, viewer='runner'):
    return {'data': {'viewer': {'login': viewer},
                     'repository': {'pullRequest': {'reviewThreads': {'pageInfo': {'hasNextPage': after is not None, 'endCursor': after},
                                                                      'nodes': nodes}}}}}


def thread(login, association='COLLABORATOR', resolved=False, typename='User', id_=70, body='keep it', line=12):
    return {'id': f'T{id_}', 'isResolved': resolved, 'comments': {'pageInfo': {'hasPreviousPage': False, 'startCursor': None}, 'nodes': [{
        'databaseId': id_, 'author': {'__typename': typename, 'login': login}, 'authorAssociation': association, 'url': f'u/{id_}',
        'path': 'src/a.c', 'line': line, 'originalLine': 9, 'createdAt': EVENT, 'body': body}]}}


def thread_key(thread_id, before):
    """The gh argv of harvest.py's query for a review thread's comments before a cursor."""
    return ('api', 'graphql', '-f', f'query={harvest.THREAD_QUERY}', '-f', f't={thread_id}', '-f', f'b={before}')


def said(login, body, at, id_, association='COLLABORATOR', type_='User'):
    """An issue comment by a person, with the author_association GitHub gives it."""
    return {**comment(login, body, at, id_=id_), 'user': {'login': login, 'type': type_}, 'author_association': association}


def reviewed(login, body, at, id_, association='COLLABORATOR', state='COMMENTED', type_='User'):
    return {**review(login, HEAD, body, at, id_), 'user': {'login': login, 'type': type_}, 'author_association': association, 'state': state}


class HumanWaiting(unittest.TestCase):
    """#591: a trusted person's comment that waits for an answer, read apart from the bots' comments."""
    AUTHOR, RUNNER = 'alice', 'runner'

    def waiting(self, issue=(), reviews=(), threads=(), viewer=RUNNER):
        pages_ = iter([threads_page(list(threads), viewer=viewer)])
        with mock.patch.object(harvest, 'gh_json', side_effect=lambda *a: next(pages_)):
            return [(w['kind'], w['id']) for w in harvest.human_waiting('o/r', 7, self.AUTHOR, list(issue), list(reviews))]

    def test_only_a_trusted_person_other_than_the_author_is_waited_for(self):
        for name, c, want in (
                ('owner', said('bob', 'no', EVENT, 1, 'OWNER'), [('issue', 1)]),
                ('member', said('bob', 'no', EVENT, 1, 'MEMBER'), [('issue', 1)]),
                ('collaborator', said('bob', 'no', EVENT, 1), [('issue', 1)]),
                ('contributor', said('bob', 'no', EVENT, 1, 'CONTRIBUTOR'), []),
                ('no association', said('bob', 'no', EVENT, 1, 'NONE'), []),
                ('a bot account', said('ci-helper[bot]', 'no', EVENT, 1, 'MEMBER', 'Bot'), []),
                ('the author', said('alice', 'no', EVENT, 1, 'OWNER'), []),
                ('the author, cased otherwise', said('Alice', 'no', EVENT, 1, 'OWNER'), [])):
            with self.subTest(name):
                self.assertEqual(self.waiting(issue=[c]), want)
        for name, t, want in (
                ('collaborator', thread('bob'), [('inline', 70)]),
                ('contributor', thread('bob', 'CONTRIBUTOR'), []),
                ('a bot', thread('coderabbitai', 'NONE', typename='Bot'), []),
                ('a bot the repository trusts', thread('helper', 'MEMBER', typename='Bot'), []),
                ('the author', thread('alice', 'OWNER'), []),
                ('a deleted account', {**thread('bob'), 'comments': {**thread('bob')['comments'], 'nodes': [
                    {**thread('bob')['comments']['nodes'][0], 'author': None}]}}, [])):
            with self.subTest(name):
                self.assertEqual(self.waiting(threads=[t]), want)
        self.assertEqual(self.waiting(reviews=[reviewed('bob', 'Keep TUSB_SPEED_LOW', EVENT, 3, state='CHANGES_REQUESTED')]), [('review', 3)])
        self.assertEqual(self.waiting(reviews=[reviewed('bob', '', EVENT, 3, state='APPROVED')]), [], 'an empty review body says nothing to answer')
        self.assertEqual(self.waiting(reviews=[reviewed('bob', 'no', EVENT, 3, state='PENDING')]), [], 'an unsubmitted review')

    def test_the_account_the_run_acts_as_neither_waits_nor_answers_unless_it_is_the_author(self):
        own = [said('Runner', '@greptileai', EVENT, 1, 'OWNER')]
        self.assertEqual(self.waiting(issue=own), [], 'its trigger comment')
        self.assertEqual(self.waiting(reviews=[reviewed('runner', 'Found 2 issues', EVENT, 3, 'OWNER')]), [], 'its review body')
        self.assertEqual(self.waiting(threads=[thread('runner', 'OWNER')]), [], 'its reply, last in an unresolved bot thread')
        asked = said('bob', 'why?', '2026-09-25T09:00:00Z', 2)
        self.assertEqual(self.waiting(issue=[asked, said('runner', 'x', '2026-09-25T09:00:01Z', 4, 'OWNER')]), [('issue', 2)],
                         'not the author, so no answer')
        self.assertEqual(self.waiting(issue=[asked, said('alice', 'x', '2026-09-25T09:00:01Z', 4, 'OWNER')], viewer='alice'), [],
                         "the author's own run answers as the author")

    def test_an_inline_thread_waits_while_unresolved_and_its_last_comment_is_a_trusted_persons(self):
        self.assertEqual(self.waiting(threads=[thread('bob', resolved=True)]), [], 'resolved')
        self.assertEqual(self.waiting(threads=[thread('alice', 'OWNER', id_=71)]), [], "the author's reply is the thread's last comment")
        self.assertEqual(self.waiting(threads=[thread('bob', id_=72)]), [('inline', 72)], "the person's comment after the author's is its last")
        self.assertEqual(self.waiting(threads=[{'id': 'T0', 'isResolved': False,
                                                'comments': {'pageInfo': {'hasPreviousPage': False, 'startCursor': None}, 'nodes': []}}]), [])
        pages_ = iter([threads_page([thread('bob', line=None)])])
        with mock.patch.object(harvest, 'gh_json', side_effect=lambda *a: next(pages_)):
            w, = harvest.human_waiting('o/r', 7, self.AUTHOR, [], [])
        self.assertEqual(w, {'kind': 'inline', 'id': 70, 'author': 'bob', 'url': 'u/70', 'path': 'src/a.c', 'line': 9, 'createdAt': EVENT,
                             'digest': harvest.digest('keep it')}, 'an outdated thread is located on its original line; no body')

    def test_a_top_level_comment_is_answered_only_by_a_strictly_later_issue_comment_or_review_of_the_author(self):
        asked = said('bob', 'why?', '2026-09-25T09:00:00Z', 1)
        for name, answer, want in (
                ('no answer', [], [('issue', 1)]),
                ('an earlier comment', [said('alice', 'x', '2026-09-25T08:59:59Z', 2, 'OWNER')], [('issue', 1)]),
                ('one at the same second', [said('alice', 'x', '2026-09-25T09:00:00Z', 2, 'OWNER')], [('issue', 1)]),
                ('a later comment', [said('alice', 'x', '2026-09-25T09:00:01Z', 2, 'OWNER')], [])):
            with self.subTest(name):
                self.assertEqual(self.waiting(issue=[asked, *answer]), want)
        for name, answer, want in (
                ('an empty later review, a thread reply', reviewed('alice', '', '2026-09-25T09:00:01Z', 5, 'OWNER'), [('issue', 1)]),
                ('a later review with a body', reviewed('alice', 'done', '2026-09-25T09:00:01Z', 5, 'OWNER'), []),
                ('an unsubmitted later review', reviewed('alice', '', '2026-09-25T09:00:01Z', 5, 'OWNER', state='PENDING'), [('issue', 1)])):
            with self.subTest(name):
                self.assertEqual(self.waiting(issue=[asked], reviews=[answer]), want)
        body = reviewed('bob', 'needs work', '2026-09-25T09:00:00Z', 3, state='CHANGES_REQUESTED')
        self.assertEqual(self.waiting(issue=[said('alice', 'x', '2026-09-25T09:00:01Z', 2, 'OWNER')], reviews=[body]), [], 'a review body too')
        self.assertEqual(self.waiting(reviews=[body], threads=[thread('alice', 'OWNER')]), [('review', 3)], 'an inline reply answers no top-level comment')

    def test_the_runs_own_posts_as_the_author_answer_no_person(self):
        asked = said('bob', 'why?', '2026-09-25T09:00:00Z', 1)
        later = '2026-09-25T09:00:01Z'
        for name, answer, want in (
                ('a request to CodeRabbit', said('alice', '@coderabbitai review', later, 2, 'OWNER'), [('issue', 1)]),
                ('a request to Greptile', said('alice', ' @GreptileAI', later, 2, 'OWNER'), [('issue', 1)]),
                ('a reply quoting a bot comment', said('alice', '> https://github.com/o/r/pull/7#issuecomment-9\n\nFixed in abc', later, 2, 'OWNER'),
                 [('issue', 1)]),
                ('a reply quoting a bot review', said('alice', '> https://github.com/o/r/pull/7#pullrequestreview-9\n\nNot a bug', later, 2, 'OWNER'),
                 [('issue', 1)]),
                ('a person quoting a line of text', said('alice', '> why?\n\nbecause', later, 2, 'OWNER'), []),
                ('a mention later in the text', said('alice', 'Done, thanks @coderabbitai', later, 2, 'OWNER'), [])):
            with self.subTest(name):
                self.assertEqual(self.waiting(issue=[asked, answer]), want)
        own = {**asked, 'html_url': 'https://github.com/o/r/pull/7#issuecomment-1'}
        self.assertEqual(self.waiting(issue=[own, said('alice', '> https://github.com/o/r/pull/7#issuecomment-1\n\nok', later, 2, 'OWNER')]),
                         [], "pr-reply's quote of that comment answers it")
        body = reviewed('bob', 'needs work', '2026-09-25T09:00:00Z', 3, state='CHANGES_REQUESTED')
        self.assertEqual(self.waiting(reviews=[body, reviewed('alice', '> https://github.com/o/r/pull/7#issuecomment-9\n\nx', later, 5, 'OWNER')]),
                         [('review', 3)], 'a review body quoting another comment')
        for name, ask in (('Copilot', '@copilot review'), ('CodeRabbit', ' @CodeRabbitAI review')):
            with self.subTest(f'a review body asking {name}'):
                self.assertEqual(self.waiting(issue=[asked], reviews=[body, reviewed('alice', ask, later, 5, 'OWNER')]),
                                 [('issue', 1), ('review', 3)])
        self.assertEqual(self.waiting(issue=[asked], reviews=[reviewed('alice', 'Done, thanks @copilot', later, 5, 'OWNER')]), [],
                         'a review body that mentions a bot later in its text')

    def test_an_issue_comment_edited_after_its_answer_waits_again(self):
        answer = said('alice', 'x', '2026-09-25T09:00:01Z', 2, 'OWNER')
        asked = said('bob', 'why?', '2026-09-25T09:00:00Z', 1)
        self.assertEqual(self.waiting(issue=[asked, answer]), [])
        self.assertEqual(self.waiting(issue=[{**asked, 'updated_at': '2026-09-25T09:00:02Z'}, answer]), [('issue', 1)])
        self.assertEqual(self.waiting(issue=[{**asked, 'updated_at': '2026-09-25T09:00:02Z'}, answer,
                                             said('alice', 'y', '2026-09-25T09:00:03Z', 4, 'OWNER')]), [], 'answered again')

    def test_a_bots_reply_after_a_persons_inline_comment_answers_nothing(self):
        def tail(*who, resolved=False):
            nodes = [thread(login, association, typename=typename, id_=70 + i)['comments']['nodes'][0]
                     for i, (login, association, typename) in enumerate(who)]
            return {'id': 'T70', 'isResolved': resolved, 'comments': {'pageInfo': {'hasPreviousPage': False, 'startCursor': None}, 'nodes': nodes}}
        bot = ('coderabbitai', 'NONE', 'Bot')
        self.assertEqual(self.waiting(threads=[tail(bot, ('bob', 'COLLABORATOR', 'User'), bot)]), [('inline', 71)],
                         "a person's reply in a bot's thread, the bot answering it")
        self.assertEqual(self.waiting(threads=[tail(('bob', 'COLLABORATOR', 'User'), bot, bot)]), [('inline', 70)])
        self.assertEqual(self.waiting(threads=[tail(('bob', 'COLLABORATOR', 'User'), ('eve', 'CONTRIBUTOR', 'User'))]), [('inline', 70)],
                         'nor does an untrusted account')
        self.assertEqual(self.waiting(threads=[tail(('bob', 'COLLABORATOR', 'User'), ('carol', 'MEMBER', 'User'), bot)]), [('inline', 71)],
                         "another person's comment waits in its place")
        self.assertEqual(self.waiting(threads=[tail(('bob', 'COLLABORATOR', 'User'), ('alice', 'OWNER', 'User'), bot)]), [], 'the author answered')
        self.assertEqual(self.waiting(threads=[tail(bot, ('bob', 'COLLABORATOR', 'User'), ('runner', 'OWNER', 'User'))]), [('inline', 71)],
                         'the account gh acts as replied after it, which answers no one')
        self.assertEqual(self.waiting(threads=[tail(('bob', 'COLLABORATOR', 'User'), bot, resolved=True)]), [], 'resolved')
        self.assertEqual(self.waiting(threads=[tail(bot, bot)]), [])
        self.assertIn('comments(last:100)', harvest.THREADS_QUERY)

    def test_when_the_run_is_the_author_only_a_resolve_settles_an_inline_comment(self):
        replied = {'id': 'T70', 'isResolved': False, 'comments': {'pageInfo': {'hasPreviousPage': False, 'startCursor': None}, 'nodes': [
            thread('bob', id_=70)['comments']['nodes'][0], thread('alice', 'OWNER', id_=71)['comments']['nodes'][0]]}}
        self.assertEqual(self.waiting(threads=[replied]), [], 'the author, another account, answered')
        self.assertEqual(self.waiting(threads=[replied], viewer='alice'), [('inline', 70)], 'the author is the run: no answer')
        self.assertEqual(self.waiting(threads=[{**replied, 'isResolved': True}], viewer='alice'), [], 'resolved by hand')

    def test_a_tail_of_bot_replies_is_read_on_backward_to_the_comment_that_decides(self):
        def node(login, association, typename, id_):
            return thread(login, association, typename=typename, id_=id_)['comments']['nodes'][0]

        def comments(nodes, before=None):
            return {'pageInfo': {'hasPreviousPage': before is not None, 'startCursor': before}, 'nodes': nodes}

        bots = [node('coderabbitai', 'NONE', 'Bot', 200 + i) for i in range(harvest.THREAD_TAIL)]
        untrusted = [node('eve', 'CONTRIBUTOR', 'User', 400 + i) for i in range(harvest.THREAD_TAIL)]
        bob, alice = node('bob', 'COLLABORATOR', 'User', 70), node('alice', 'OWNER', 'User', 71)

        def read(*older, resolved=False, tail=bots):
            """The PR's one thread, its tail `tail` with older comments before cursor b1, then each of `older` in turn: a
            list of comments, with a further cursor when it is a (nodes, cursor) pair, or a whole gh answer when a dict."""
            t = {'id': 'TX', 'isResolved': resolved, 'comments': comments(tail, 'b1')}
            answers = {threads_key(): threads_page([t])}
            for i, got in enumerate(older, 1):
                nodes, before = got if isinstance(got, tuple) else (got, None)
                answers[' '.join(thread_key('TX', f'b{i}'))] = got if isinstance(got, dict) else {'data': {'node': {'comments': comments(nodes, before)}}}
            seen = []

            def gh(*argv):
                seen.append(' '.join(argv))
                return answers[' '.join(argv)]
            with mock.patch.object(harvest, 'gh_json', side_effect=gh):
                got = [(w['kind'], w['id']) for w in harvest.human_waiting('o/r', 7, self.AUTHOR, [], [])]
            return got, len(seen) - 1

        self.assertEqual(read([bob]), ([('inline', 70)], 1), "a person's comment behind a full tail of bot replies")
        self.assertEqual(read([bob], tail=untrusted), ([('inline', 70)], 1), 'and behind a full tail of untrusted replies')
        self.assertEqual(read(([*bots], 'b2'), [bob, *bots[:3]]), ([('inline', 70)], 2), 'two pages back')
        self.assertEqual(read([bob, alice]), ([], 1), 'the author answered before the bots')
        self.assertEqual(read([node('coderabbitai', 'NONE', 'Bot', 9)]), ([], 1), 'only bots, to the thread start')
        self.assertEqual(read(tail=[*bots[:99], bob]), ([('inline', 70)], 0), 'a decider in the tail reads nothing older')
        self.assertEqual(read([bob], resolved=True), ([], 0), 'a resolved thread is not read on')
        for name, answer, why in (('errors', {'errors': [{'message': 'Something went wrong'}], 'data': None}, 'Something went wrong'),
                                  ('no thread', {'data': {'node': None}}, 'review thread TX did not read')):
            with self.subTest(name), self.assertRaisesRegex(harvest.Unusable, why):
                read(answer)
        with mock.patch.object(harvest, 'gh_json', side_effect=[threads_page([{'id': 'TX', 'isResolved': False, 'comments': comments(bots, 'b1')}]),
                                                               harvest.Unusable('gh api graphql: HTTP 502')]):
            with self.assertRaises(harvest.Unusable, msg='a failed read is never the thread start'):
                harvest.human_waiting('o/r', 7, self.AUTHOR, [], [])
        no_cursor = {'id': 'TX', 'isResolved': False, 'comments': {'pageInfo': {'hasPreviousPage': True, 'startCursor': None}, 'nodes': bots}}
        with mock.patch.object(harvest, 'gh_json', side_effect=[threads_page([no_cursor])]):
            with self.assertRaisesRegex(harvest.Unusable, 'no cursor'):
                harvest.human_waiting('o/r', 7, self.AUTHOR, [], [])

    def test_the_threads_are_read_page_by_page_and_a_failed_read_is_an_error(self):
        seen = []
        answers = {None: threads_page([thread('bob', resolved=True, id_=80)], after='c1'), 'c1': threads_page([thread('bob', id_=81)])}

        def gh(*argv):
            seen.append(argv)
            cursor = next((a[2:] for a in argv if a.startswith('c=')), None)
            return answers[cursor]
        with mock.patch.object(harvest, 'gh_json', side_effect=gh):
            self.assertEqual([w['id'] for w in harvest.human_waiting('o/r', 7, self.AUTHOR, [], [])], [81])
        self.assertEqual([a[-2:] for a in seen], [('-F', 'p=7'), ('-f', 'c=c1')])
        with mock.patch.object(harvest, 'gh_json', side_effect=harvest.Unusable('gh api graphql: HTTP 502')):
            with self.assertRaises(harvest.Unusable):
                harvest.human_waiting('o/r', 7, self.AUTHOR, [], [])
        with mock.patch.object(harvest, 'gh_json', return_value={'errors': [{'message': 'Something went wrong'}], 'data': None}):
            with self.assertRaisesRegex(harvest.Unusable, 'Something went wrong'):
                harvest.human_waiting('o/r', 7, self.AUTHOR, [], [])

    def test_a_waiting_comment_is_in_the_fingerprint(self):
        def fp(*waiting):
            return harvest.fingerprint(['coderabbit'], ['coderabbit'], [], [], [], [], [{'kind': k, 'id': i, 'digest': d} for k, i, d in waiting])
        base = fp(('issue', 1, 'd1'))
        for name, other in (('none waiting', fp()), ('another one', fp(('issue', 1, 'd1'), ('inline', 2, 'd2'))),
                            ('an edit', fp(('issue', 1, 'd9'))), ('another kind', fp(('review', 1, 'd1')))):
            with self.subTest(name):
                self.assertNotEqual(other, base)
        self.assertEqual(fp(('issue', 1, 'd1')), base)


class FakeGh:
    """A gh answering from a {joined argv: [answers...]} map; each call pops the first answer that remains."""

    def __init__(self, root, answers):
        self.file = root / 'answers.json'
        self.file.write_text(json.dumps(answers))
        self.stub = root / 'gh.py'
        self.stub.write_text(f'''import json, sys
f = {str(self.file)!r}
answers = json.load(open(f))
key = ' '.join(sys.argv[1:])
got = answers.get(key)
if not got:
    sys.stderr.write('no answer for ' + key); sys.exit(1)
out = got.pop(0) if len(got) > 1 else got[0]
json.dump(answers, open(f, 'w'))
if isinstance(out, dict) and 'stderr' in out and len(out) == 1:
    sys.stderr.write(out['stderr']); sys.exit(1)
print(json.dumps(out))
''')


def workflow(on):
    return {'content': base64.b64encode(on.encode()).decode()}


class WithoutPyYaml(unittest.TestCase):
    def test_only_reading_a_workflow_needs_pyyaml_and_without_it_none_is_read(self):
        """sonar.py and coderabbit_trigger.py import this file for its gh helpers, under a python3 that may lack PyYAML."""
        with mock.patch.dict(sys.modules, {'yaml': None}):
            bare = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(bare)
            with mock.patch.object(bare, 'gh_json', side_effect=AssertionError('a workflow was fetched')):
                self.assertIsNone(bare.pr_types('o/r', '.github/workflows/build.yml', HEAD))


class Fingerprint(unittest.TestCase):
    REVIEWERS, AUTO = ['coderabbit', 'greptile'], ['coderabbit', 'greptile']

    def evidence(self):
        inline = harvest.entry('review', {'id': 40, 'user': user('coderabbitai[bot]'), 'html_url': 'u/40'}, 'coderabbit', 'fix this', EVENT, EVENT)
        reviews = [review('coderabbitai[bot]', HEAD, '', id_=31) | {'state': 'COMMENTED'}, review('hathach', HEAD, 'lgtm', id_=32) | {'state': 'APPROVED'}]
        statuses = [status('success', 'Review completed') | {'id': 5}, {'id': 6, 'context': 'ci', 'state': 'pending', 'description': ''}]
        checks = [below_run(), {'id': 7, 'name': 'build', 'status': 'in_progress', 'conclusion': None}]
        return [inline], reviews, statuses, checks

    def fp(self, harvested, reviews, statuses, checks):
        return harvest.fingerprint(self.REVIEWERS, self.AUTO, harvested, reviews, statuses, checks, [])

    def test_it_changes_with_the_review_evidence_and_nothing_else(self):
        base = self.fp(*self.evidence())
        self.assertTrue(base.startswith('coderabbit,greptile|coderabbit,greptile|'))
        changes = {
            'an edited comment': lambda h, r, s, c: h[0].update(digest='0' * 12),
            'a new comment': lambda h, r, s, c: h.append({**h[0], 'commentId': 41}),
            'an empty review': lambda h, r, s, c: r.append(review('greptile-apps[bot]', HEAD, '', id_=33) | {'state': 'COMMENTED'}),
            'a dismissed review': lambda h, r, s, c: r[0].update(state='DISMISSED'),
            'a CodeRabbit status': lambda h, r, s, c: s[0].update(description='Review skipped'),
            'a rerun Greptile check': lambda h, r, s, c: c[0].update(id=8),
            'a new Greptile score': lambda h, r, s, c: c[0]['output'].update(title='Base review: Confidence 5/5'),
        }
        for name, change in changes.items():
            with self.subTest(name):
                ev = self.evidence()
                change(*ev)
                self.assertNotEqual(self.fp(*ev), base)
        same = {
            'a human review': lambda h, r, s, c: r[1].update(state='CHANGES_REQUESTED'),
            'another status': lambda h, r, s, c: s[1].update(state='success'),
            'another check': lambda h, r, s, c: c[1].update(status='completed', conclusion='success'),
            'a later edit time': lambda h, r, s, c: (h[0].update(updatedAt='2026-09-26T00:00:00Z'), s[0].update(updated_at='2026-09-26T00:00:00Z')),
            'the order read': lambda h, r, s, c: r.reverse(),
        }
        for name, change in same.items():
            with self.subTest(name):
                ev = self.evidence()
                change(*ev)
                self.assertEqual(self.fp(*ev), base)

    def test_the_reviewer_lists_are_part_of_it(self):
        ev = self.evidence()
        self.assertNotEqual(harvest.fingerprint(['coderabbit', 'greptile'], ['coderabbit'], *ev, []), self.fp(*ev))


class EndToEnd(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        harvest.pr_types.cache_clear()

    def answers(self, heads):
        R, N = 'o/r', 7
        view = lambda h: {'headRefOid': h, 'headRefName': 'fix', 'headRepository': {'name': 'r', 'nameWithOwner': 'o/r'}, 'author': {'login': 'alice'}}
        run = lambda id_, event, path, at, h=HEAD: {'id': id_, 'event': event, 'path': path, 'created_at': at, 'head_sha': h,
                                                    'head_branch': 'fix', 'head_repository': {'full_name': 'o/r'}}
        a = {f'pr view {N} -R {R} --json headRefOid,headRefName,headRepository,author': [view(h) for h in heads],
             threads_key(): [threads_page([])],
             f'pr view {N} -R {R} --json headRefOid': [{'headRefOid': h} for h in heads[1:] + heads[-1:]]}
        for h in set(heads):
            a[f'api --paginate --slurp repos/{R}/actions/runs?head_sha={h}&per_page=100'] = [[{'workflow_runs': [
                run(1, 'pull_request', '.github/workflows/label.yml', '2026-09-25T09:00:00Z', h),
                run(2, 'pull_request', '.github/workflows/build.yml', '2026-09-25T08:00:00Z', h),
                run(3, 'pull_request', '.github/workflows/other-branch.yml', '2026-09-25T09:30:00Z', h) | {'head_branch': 'main'}]}]]
            a[f'api repos/{R}/contents/.github/workflows/label.yml?ref={h}'] = [workflow('on:\n  pull_request:\n    types: [labeled]\n')]
            a[f'api repos/{R}/contents/.github/workflows/build.yml?ref={h}'] = [workflow('on: [push, pull_request]\n')]
            a[f'api --paginate --slurp repos/{R}/commits/{h}/statuses?per_page=100'] = [[[status('success', 'Review completed')]]]
            a[f'api --paginate --slurp repos/{R}/commits/{h}/check-runs?per_page=100'] = [[{'check_runs': []}]]
        a[f'api --paginate --slurp repos/{R}/issues/{N}/timeline?per_page=100'] = [[[]]]
        a[f'api --paginate --slurp repos/{R}/issues/{N}/comments?per_page=100'] = [[[comment('coderabbitai[bot]', 'walkthrough', id_=20), comment('hathach', 'mine', id_=21)]]]
        a[f'api --paginate --slurp repos/{R}/pulls/{N}/reviews?per_page=100'] = [[[review('coderabbitai[bot]', HEAD, '**Actionable comments posted: 1**', id_=30),
                                                                     review('coderabbitai[bot]', HEAD, '', id_=31)]]]
        a[f'api --paginate --slurp repos/{R}/pulls/{N}/comments?per_page=100'] = [[[{'id': 40, 'user': user('coderabbitai[bot]'), 'body': 'fix this', 'path': 'a.c',
                                                                       'line': 3, 'commit_id': HEAD, 'created_at': EVENT, 'updated_at': EVENT,
                                                                       'in_reply_to_id': None, 'html_url': 'u/40'}]]]
        return a

    def harvest(self, answers, *argv):
        gh = FakeGh(self.root, answers)
        out = io.StringIO()
        with run_gh_as(gh.stub), redirect_stdout(out):
            argv = list(argv) or ['--pr', '7', '--reviewers', 'coderabbit,copilot', '--auto-run', 'coderabbit']
            code = harvest.report(harvest.collect, argv if '--repo' in argv else [*argv, '--repo', 'o/r'], limits=True)
        return code, json.loads(out.getvalue().splitlines()[-1])

    def test_one_read(self):
        code, got = self.harvest(self.answers([HEAD]))
        self.assertEqual(code, 0, got)
        self.assertEqual((got['headSha'], got['headEventAt']), (HEAD, '2026-09-25T08:00:00Z'), 'the labeled run and the other branch date nothing')
        self.assertIn('run 2', got['headEventEvidence'])
        self.assertEqual([(b['bot'], b['state']) for b in got['bots']], [('coderabbit', 'reviewed'), ('copilot', 'absent')], 'one record per reviewer')
        self.assertEqual([(c['kind'], c['commentId']) for c in got['comments']], [('review', 40), ('issue', 20), ('review-body', 30)],
                         'only the named reviewers, and no empty review body')
        self.assertEqual(got['comments'][0]['digest'], harvest.digest('fix this'))
        self.assertEqual(got['comments'][0]['body'], 'fix this')
        self.assertRegex(got['fingerprint'], r'^coderabbit,copilot\|coderabbit\|[0-9a-f]{32}$')
        self.assertEqual(self.harvest(self.answers([HEAD]))[1]['fingerprint'], got['fingerprint'], 'a second read of the same evidence')
        self.assertEqual(got['carry'], [], 'no --carry-file, nothing carried')
        entry = {'commentId': 40, 'digest': harvest.digest('fix this'), 'judgedSha': HEAD, 'paths': ['a.c']}
        code, carried = self.harvest(self.answers([HEAD]), '--pr', '7', '--reviewers', 'coderabbit,copilot', '--auto-run', 'coderabbit',
                                     '--carry-file', staged(self, json.dumps([entry])))
        self.assertEqual((code, [(c['commentId'], c['eligible']) for c in carried['carry']]), (0, [(40, False)]),
                         'this checkout is not at the fixture head')

    def test_a_probe_is_the_same_reading_without_comments(self):
        """#359: a quota wait compares a probe's fingerprint and bots with its last full harvest."""
        _, full = self.harvest(self.answers([HEAD]))
        argv = ['--pr', '7', '--reviewers', 'coderabbit,copilot', '--auto-run', 'coderabbit', '--probe']
        code, probe = self.harvest(self.answers([HEAD]), *argv)
        self.assertEqual(code, 0, probe)
        self.assertEqual(sorted(probe), ['bots', 'fingerprint', 'headEventAt', 'headEventEvidence', 'headSha', 'humanWaiting', 'observedAt'],
                         'what the workflow relays, whole, so its seal holds')
        self.assertEqual({k: probe[k] for k in probe if k != 'observedAt'}, {k: full[k] for k in probe if k != 'observedAt'})

    def test_the_script_seals_its_full_line_as_its_probe(self):
        """#582: pr-babysit reads the full harvest from the relay's file as it reads the probe, refusing a line off its seal."""
        for extra in ([], ['--probe']):
            with self.subTest(extra=extra):
                gh = FakeGh(self.root, self.answers([HEAD]))
                out = io.StringIO()
                argv = [str(SCRIPT), '--pr', '7', '--reviewers', 'coderabbit,copilot', '--auto-run', 'coderabbit', '--repo', 'o/r', *extra]
                with run_gh_as(gh.stub), redirect_stdout(out), mock.patch.object(sys, 'argv', argv), self.assertRaises(SystemExit) as done:
                    runpy.run_path(str(SCRIPT), run_name='__main__')
                self.assertEqual(done.exception.code, 0)
                line = json.loads(out.getvalue().splitlines()[-1])
                self.assertEqual('carry' in line, not extra)
                rest = {k: v for k, v in line.items() if k != 'seal'}
                self.assertEqual(line['seal'], sys.modules['facts'].sealed(rest)['seal'])

    def test_under_emit_the_bodies_go_to_the_reading_file_and_the_line_keeps_their_index(self):
        """#582: nine 60,000-character bodies would pass the runtime's 524288-byte limit on a Workflow script file, and a
        validator's prompt: the line holds only their index, the reading file all of it."""
        answers = self.answers([HEAD])
        big = [{'id': 40 + i, 'user': user('coderabbitai[bot]'), 'body': f'{i} "\\ ' + 'é' * 60000, 'path': 'a.c', 'line': 3, 'commit_id': HEAD,
                'created_at': EVENT, 'updated_at': EVENT, 'in_reply_to_id': None, 'html_url': f'u/{40 + i}'} for i in range(9)]
        answers['api --paginate --slurp repos/o/r/pulls/7/comments?per_page=100'] = [[big]]
        argv = ['--pr', '7', '--reviewers', 'coderabbit,copilot', '--auto-run', 'coderabbit', '--repo', 'o/r']
        with run_gh_as(FakeGh(self.root, answers).stub):
            whole = harvest.line(argv)
        self.assertIn('comments', whole, 'no AGENTRC_EMIT: the reading whole, as printed')
        emit = str(self.root / 'h.1.js')
        patched = (lambda to: (mock.patch.object(harvest, 'EMIT_TO', to), mock.patch.object(sys.modules['seal'], 'EMIT_TO', to)))
        a, b = patched(emit)
        with run_gh_as(FakeGh(self.root, answers).stub), a, b:
            got = harvest.line(argv)
        self.assertNotIn('comments', got)
        self.assertEqual(got['seal'], sys.modules['facts'].sealed({k: v for k, v in got.items() if k != 'seal'})['seal'])
        self.assertEqual(got['index'], [{k: c[k] for k in ('commentId', 'digest', 'aliases', 'source') if k in c} for c in whole['comments']])
        self.assertLess(len(json.dumps(got)), 524288 // 50)
        # The reading the validator reads in pieces: the line's members with the comments in place of their index.
        data = Path(f'{emit}.reading.json').read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), got['readingSha256'])
        reading = json.loads(data)
        self.assertEqual(data, (json.dumps(reading, ensure_ascii=False, indent=1) + '\n').encode())
        rest = {k: v for k, v in got.items() if k not in ('index', 'readingSha256', 'seal', 'observedAt')}
        self.assertEqual({k: v for k, v in reading.items() if k != 'observedAt'}, rest | {'comments': whole['comments']})
        # A file already there, an earlier run's, is never overwritten: the harvest fails closed.
        a, b = patched(emit)
        with run_gh_as(FakeGh(self.root, answers).stub), a, b, \
                self.assertRaisesRegex(harvest.Unusable, f'cannot create {re.escape(emit)}\\.reading\\.json: File exists'):
            harvest.line(argv)
        probe = str(self.root / 'p.1.js')
        a, b = patched(probe)
        with run_gh_as(FakeGh(self.root, answers).stub), a, b:
            self.assertEqual(sorted(harvest.line([*argv, '--probe'])), sorted([*harvest.PROBE, 'seal']), 'a probe reads no comments, so writes no reading')
        self.assertFalse(Path(f'{probe}.reading.json').exists())

    def test_a_trusted_persons_waiting_comments_are_listed_apart_from_the_bots(self):
        """#591: hathach/tinyusb#4613's shape, a collaborator's inline objection and review body the run never saw."""
        answers = self.answers([HEAD])
        answers[threads_key()] = [threads_page([thread('bob', resolved=True, id_=70)], after='p2')]
        answers[threads_key('p2')] = [threads_page([thread('bob', id_=71, body='Keep TUSB_SPEED_LOW supported')])]
        answers['api --paginate --slurp repos/o/r/pulls/7/reviews?per_page=100'][0][0].append(
            reviewed('bob', 'see inline', '2026-09-25T09:10:00Z', 33, state='CHANGES_REQUESTED'))
        code, got = self.harvest(answers)
        self.assertEqual(code, 0, got)
        self.assertEqual([(w['kind'], w['id'], w['author']) for w in got['humanWaiting']], [('inline', 71, 'bob'), ('review', 33, 'bob')])
        self.assertEqual(got['humanWaiting'][0]['digest'], harvest.digest('Keep TUSB_SPEED_LOW supported'))
        self.assertNotIn(33, [c['commentId'] for c in got['comments']], 'never a bot comment to judge')
        self.assertTrue(all('body' not in w for w in got['humanWaiting']))
        alone = {k: v for k, v in answers.items() if '/pulls/7/comments' not in k}
        probe = self.harvest(alone, '--pr', '7', '--reviewers', '', '--probe')
        self.assertEqual((probe[0], probe[1]['humanWaiting'], probe[1]['bots']), (0, got['humanWaiting'], []),
                         'with no reviewer named, and no inline REST comment read')
        fps = {got['fingerprint']}
        for name, change in (
                ('an edit', lambda a: a[threads_key('p2')][0]['data']['repository']['pullRequest']['reviewThreads']['nodes'][0]
                 ['comments']['nodes'][0].update(body='Keep TUSB_SPEED_LOW, please')),
                ('a resolution', lambda a: a[threads_key('p2')][0]['data']['repository']['pullRequest']['reviewThreads']['nodes'][0]
                 .update(isResolved=True)),
                ("the author's answer", lambda a: a['api --paginate --slurp repos/o/r/issues/7/comments?per_page=100'][0][0].append(
                    said('alice', 'done', '2026-09-25T09:20:00Z', 23, 'OWNER')))):
            with self.subTest(name):
                changed = json.loads(json.dumps(answers))
                change(changed)
                code, again = self.harvest(changed)
                self.assertEqual(code, 0, again)
                self.assertNotIn(again['fingerprint'], fps)
                fps.add(again['fingerprint'])

    def test_an_unread_run_account_fails_the_harvest(self):
        for name, page in (('no login', threads_page([], viewer=None)), ('no viewer', {'data': {**threads_page([])['data'], 'viewer': None}})):
            with self.subTest(name):
                answers = self.answers([HEAD])
                answers[threads_key()] = [page]
                code, got = self.harvest(answers)
                self.assertEqual(code, 2, got)
                self.assertNotIn('humanWaiting', got)

    def test_a_failed_thread_read_fails_the_harvest(self):
        for answer in ({'stderr': 'HTTP 401: Bad credentials'}, {'errors': [{'message': 'Could not resolve to a PullRequest'}], 'data': None}):
            with self.subTest(answer):
                answers = self.answers([HEAD])
                answers[threads_key()] = [answer]
                code, got = self.harvest(answers)
                self.assertEqual(code, 2, got)
                self.assertNotIn('humanWaiting', got)

    def test_the_repo_named_is_read_instead_of_the_checkouts(self):
        answers = {k.replace('o/r', 'up/r'): v for k, v in self.answers([HEAD]).items()}
        answers[threads_key().replace(' -f o=o ', ' -f o=up ')] = answers.pop(threads_key())
        code, got = self.harvest(answers, '--pr', '7', '--reviewers', 'coderabbit,copilot', '--auto-run', 'coderabbit', '--repo', 'up/r')
        self.assertEqual((code, got['headSha']), (0, HEAD), got)

    def test_without_pyyaml_no_pull_request_run_dates_the_head_and_the_evidence_says_why(self):
        answers = self.answers([HEAD])
        answers[f'api --paginate --slurp repos/o/r/commits/{HEAD}/statuses?per_page=100'] = [[[]]]
        answers['api --paginate --slurp repos/o/r/issues/7/comments?per_page=100'][0][0].append(
            comment('coderabbitai[bot]', harvest.CR_RATE + '\n> ## Review limit reached', at='2026-09-25T09:30:00Z', id_=22))
        code, got = self.harvest(answers)
        self.assertEqual((code, got['headEventAt'], got['bots'][0]['state']), (0, '2026-09-25T08:00:00Z', 'settled'), 'with PyYAML')
        harvest.pr_types.cache_clear()
        with mock.patch.object(harvest, 'yaml', None):
            code, got = self.harvest(answers)
        self.assertEqual((code, got['headEventAt'], got['bots'][0]['state']), (0, None, 'unknown'), 'the notice is not settled on a guess')
        self.assertTrue(got['headEventEvidence'].endswith('; PyYAML is not installed, so no pull_request run was read'), got['headEventEvidence'])

    def test_the_walkthrough_is_harvested_without_its_body(self):
        answers = self.answers([HEAD])
        walk = harvest.CR_WALKTHROUGH + '\n## Walkthrough'
        answers['api --paginate --slurp repos/o/r/issues/7/comments?per_page=100'][0][0].append(comment('coderabbitai[bot]', walk, id_=22))
        code, got = self.harvest(answers)
        self.assertEqual(code, 0, got)
        by_id = {c['commentId']: c for c in got['comments']}
        self.assertEqual((by_id[22]['body'], by_id[22]['bodyOmitted'], by_id[22]['digest']), (None, 'coderabbit-walkthrough', harvest.digest(walk)))
        self.assertEqual(by_id[20]['body'], 'walkthrough', 'a CodeRabbit issue comment without the marker stays verbatim')

    def test_greptiles_confidence_result_is_read_with_its_review_on_the_head(self):
        argv = ['--pr', '7', '--reviewers', 'coderabbit,greptile', '--auto-run', 'coderabbit,greptile']
        for reviews, state in (([greptile_review(HEAD)], 'reviewed'), ([], 'settled')):
            with self.subTest(state):
                answers = self.answers([HEAD])
                answers[f'api --paginate --slurp repos/o/r/commits/{HEAD}/check-runs?per_page=100'] = [[{'check_runs': [below_run()]}]]
                answers['api --paginate --slurp repos/o/r/pulls/7/reviews?per_page=100'][0][0].extend(reviews)
                code, got = self.harvest(answers, *argv)
                self.assertEqual(code, 0, got)
                self.assertEqual([(b['bot'], b['state']) for b in got['bots']], [('coderabbit', 'reviewed'), ('greptile', state)],
                                 'the result concluded long before this read: without a review it is not observed')

    def test_copilot_is_harvested_and_read_from_its_review(self):
        answers = self.answers([HEAD])
        answers['api --paginate --slurp repos/o/r/pulls/7/reviews?per_page=100'][0][0].append(
            review('copilot-pull-request-reviewer[bot]', HEAD, '## Pull request overview', id_=32) | {'state': 'COMMENTED'})
        answers['api --paginate --slurp repos/o/r/pulls/7/comments?per_page=100'][0][0].append(
            {'id': 41, 'user': user('Copilot'), 'body': 'nit', 'path': 'a.c', 'line': 5, 'commit_id': HEAD, 'created_at': EVENT, 'updated_at': EVENT,
             'in_reply_to_id': None, 'html_url': 'u/41'})
        code, got = self.harvest(answers)
        self.assertEqual(code, 0, got)
        self.assertEqual([(c['kind'], c['commentId']) for c in got['comments'] if c['source'] == 'copilot'], [('review', 41), ('review-body', 32)])
        self.assertEqual([(b['bot'], b['state'], b['evidence']) for b in got['bots']],
                         [('coderabbit', 'reviewed', got['bots'][0]['evidence']), ('copilot', 'reviewed', [f'review 32 on {HEAD[:8]}'])])

    def test_a_copilot_refusal_has_no_body_and_reads_settled(self):
        answers = self.answers([HEAD])
        answers['api --paginate --slurp repos/o/r/pulls/7/reviews?per_page=100'][0][0].append(
            review('copilot-pull-request-reviewer[bot]', HEAD, harvest.COPILOT_QUOTA[0], id_=33) | {'state': 'COMMENTED'})
        code, got = self.harvest(answers)
        self.assertEqual(code, 0, got)
        mine = [c for c in got['comments'] if c['source'] == 'copilot']
        self.assertEqual([(c['commentId'], c['body'], c['bodyOmitted'], c['digest']) for c in mine],
                         [(33, None, 'copilot-refusal', harvest.digest(harvest.COPILOT_QUOTA[0]))])
        self.assertEqual([(b['state'], b['kind'], b['evidence']) for b in got['bots'] if b['bot'] == 'copilot'],
                         [('settled', 'limited', [f'review 33 on {HEAD[:8]}'])])

    def test_each_comment_endpoint_is_read_once(self):
        answers = self.answers([HEAD])
        quota = review('copilot-pull-request-reviewer[bot]', HEAD, harvest.COPILOT_QUOTA[0], id_=33) | {'state': 'COMMENTED'}
        # A second read would get the second page set, with no Copilot review in it.
        answers['api --paginate --slurp repos/o/r/pulls/7/reviews?per_page=100'] = [[[quota]], [[]]]
        answers['api --paginate --slurp repos/o/r/issues/7/comments?per_page=100'].append([[]])
        code, got = self.harvest(answers)
        self.assertEqual(code, 0, got)
        self.assertEqual([b['kind'] for b in got['bots'] if b['bot'] == 'copilot'], ['limited'])
        self.assertEqual(sorted(c['commentId'] for c in got['comments']), [20, 33, 40])

    def test_a_moving_head_is_read_again_then_refused(self):
        code, got = self.harvest(self.answers([OLD, HEAD]))
        self.assertEqual((code, got['headSha']), (0, HEAD))
        code, got = self.harvest(self.answers([OLD, HEAD, 'c' * 40]))
        self.assertEqual(code, 2)
        self.assertIn('head moved', got['error'])

    def test_a_rate_limit_is_reported_with_its_reset(self):
        limited = {'stderr': 'HTTP 403: API rate limit exceeded for user ID 249515.'}
        for name, resources, want in (
                ('primary', {'core': {'remaining': 0, 'reset': 1790000000}, 'graphql': {'remaining': 0, 'reset': 1790000060},
                             'search': {'remaining': 30, 'reset': 1790009999}}, ('2026-09-21T14:14:20Z', False)),
                ('secondary', {'core': {'remaining': 5000, 'reset': 1790000000}}, (None, True))):
            with self.subTest(name):
                answers = self.answers([HEAD])
                answers['pr view 7 -R o/r --json headRefOid,headRefName,headRepository,author'] = [limited]
                answers['api rate_limit'] = [{'resources': resources}]
                code, got = self.harvest(answers)
                self.assertEqual(code, 2)
                self.assertIn('API rate limit exceeded', got['error'])
                self.assertEqual((got['rateLimit']['resetAt'], got['rateLimit']['secondary']), want)
                self.assertRegex(got['rateLimit']['observedAt'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        answers = self.answers([HEAD])
        answers['pr view 7 -R o/r --json headRefOid,headRefName,headRepository,author'] = [{'stderr': 'HTTP 404: Not Found'}]
        code, got = self.harvest(answers)
        self.assertEqual((code, 'rateLimit' in got), (2, False), 'another failure keeps its plain error line')

    def test_a_rate_limit_on_a_workflow_read_is_reported(self):
        """#90: an unreadable workflow dates nothing, but a rate limit on its read stops the harvest."""
        answers = self.answers([HEAD])
        answers[f'api repos/o/r/contents/.github/workflows/label.yml?ref={HEAD}'] = [{'stderr': 'HTTP 403: You have exceeded a secondary rate limit.'}]
        answers['api rate_limit'] = [{'resources': {'core': {'remaining': 5000}}}]
        for later in ('statuses', 'check-runs'):
            del answers[f'api --paginate --slurp repos/o/r/commits/{HEAD}/{later}?per_page=100']
        code, got = self.harvest(answers)
        self.assertEqual(code, 2, got)
        self.assertIn('secondary rate limit', got['error'])
        self.assertEqual((got['rateLimit']['resetAt'], got['rateLimit']['secondary']), (None, True))

    @mock.patch('time.sleep')  # lib/gh_retry.py's waits before a failed read is made again
    def test_a_workflow_read_that_fails_twice_leaves_the_head_undated_and_says_so(self, _sleep):
        """#242: the runs date the head, but a failed read of the workflow that would date it is not "nothing dates the head"."""
        path = f'api repos/o/r/contents/.github/workflows/build.yml?ref={HEAD}'
        answers = self.answers([HEAD])
        answers[path] = [{'stderr': 'HTTP 500'}, workflow('on: [push, pull_request]\n')]
        with mock.patch.object(harvest, 'WORKFLOW_RETRY_S', 0):
            code, got = self.harvest(answers)
        self.assertEqual((code, got['headEventAt']), (0, '2026-09-25T08:00:00Z'), 'one failed read is read again')
        harvest.pr_types.cache_clear()
        answers[path] = [{'stderr': 'HTTP 503'}]
        with mock.patch.object(harvest, 'WORKFLOW_RETRY_S', 0):
            code, got = self.harvest(answers)
        self.assertEqual((code, got['headEventAt']), (0, None), got)
        self.assertIn('workflow .github/workflows/build.yml at aaaaaaaaa could not be read', got['headEventEvidence'])
        self.assertIn('HTTP 503', got['headEventEvidence'])
        self.assertNotIn('no push or head-activity', got['headEventEvidence'])

    def test_a_malformed_answer_is_an_error(self):
        answers = self.answers([HEAD])
        answers['api --paginate --slurp repos/o/r/pulls/7/reviews?per_page=100'] = [[[{'id': 30, 'user': None}]]]
        code, got = self.harvest(answers)
        self.assertEqual(code, 2)
        self.assertIn('shape harvest.py does not read', got['error'])

    def test_nothing_auto_running_reads_no_head_event_or_settle_artifacts(self):
        answers = self.answers([HEAD])
        for k in [k for k in answers if '/actions/runs' in k or '/timeline' in k or '/contents/' in k or '/statuses' in k or '/check-runs' in k]:
            del answers[k]
        code, got = self.harvest(answers, '--pr', '7', '--reviewers', 'coderabbit,code-scanning')
        self.assertEqual((code, got['headEventAt'], [(b['bot'], b['state']) for b in got['bots']]),
                         (0, None, [('coderabbit', 'harvested'), ('code-scanning', 'harvested')]), got)
        self.assertIn('3 comment(s) harvested', got['bots'][0]['reason'])
        self.assertIn('no reviewer auto-runs', got['headEventEvidence'])
        self.assertEqual(len(got['comments']), 3, 'the comments are still harvested')

    def test_a_greptile_outside_autorun_whose_only_output_on_the_head_is_a_pause_reads_settled_limited(self):
        """#193: PR #189's shape, Greptile requested but not auto-run, its one review on the head a pause notice."""
        paused = greptile_review(HEAD, id_=51, body=harvest.GREPTILE_PAUSED + ' -- it used its 100 free open-source review credits.')
        inline = {'id': 42, 'user': user('greptile-apps[bot]'), 'body': 'nit', 'path': 'a.c', 'line': 5, 'commit_id': HEAD,
                  'created_at': EVENT, 'updated_at': EVENT, 'in_reply_to_id': None, 'html_url': 'u/42'}
        for name, reviews, comments, want in (
                ('pause only', [paused], [], ('settled', 'limited')),
                ('pause on an older head', [paused | {'commit_id': OLD}], [], ('harvested', None)),
                ('pause and a review', [paused, greptile_review(HEAD, id_=52)], [], ('harvested', None)),
                ('pause and an inline comment', [paused], [inline], ('harvested', None)),
                ('another author', [paused | {'user': user('hathach')}], [], ('harvested', None)),
                ('a login like it', [paused | {'user': user('greptile-fan')}], [], ('harvested', None))):
            with self.subTest(name):
                answers = self.answers([HEAD])
                answers['api --paginate --slurp repos/o/r/pulls/7/reviews?per_page=100'][0][0].extend(reviews)
                answers['api --paginate --slurp repos/o/r/pulls/7/comments?per_page=100'][0][0].extend(comments)
                code, got = self.harvest(answers, '--pr', '7', '--reviewers', 'coderabbit,copilot,greptile', '--auto-run', 'coderabbit')
                self.assertEqual(code, 0, got)
                g = next(b for b in got['bots'] if b['bot'] == 'greptile')
                self.assertEqual((g['state'], g['kind']), want, g)
                if want[0] == 'settled':
                    self.assertEqual((g['sha'], g['evidence']), (HEAD, [f'review 51 on {HEAD[:8]}']))
                    self.assertIn(51, [c['commentId'] for c in got['comments']], 'the notice is still harvested')

    def test_a_credit_pause_comment_outside_autorun_reads_settled_limited(self):
        """#737: the notice is an issue comment, which names no head."""
        now = datetime.fromisoformat('2026-12-26T00:00:00+00:00')
        for name, issue, reviews, want in (
                ('credit pause', [CREDIT_PAUSE], [], 'limited'),
                ('credit pause after a review of an older head', [CREDIT_PAUSE], [greptile_review(OLD, at='2026-12-25T10:00:00Z', id_=52)], 'limited'),
                ('a review since', [CREDIT_PAUSE], [greptile_review(OLD, at='2026-12-25T20:00:00Z', id_=52)], None),
                ('a review of the head', [CREDIT_PAUSE], [greptile_review(HEAD, at='2026-12-25T10:00:00Z', id_=52)], None),
                ('past its bound', [CREDIT_PAUSE | {'created_at': '2026-11-20T00:00:00Z'}], [], None),
                ('another author', [CREDIT_PAUSE | {'user': user('greptile-fan')}], [], None)):
            with self.subTest(name):
                g = harvest.greptile_paused(HEAD, reviews, [], issue, now)
                self.assertEqual(g and g['kind'], want, g)
                if g:
                    self.assertEqual((g['sha'], g['evidence']), (None, ['comment 8070654969']))

    def test_a_greptile_pause_reads_without_any_auto_run_artifact(self):
        answers = self.answers([HEAD])
        for k in [k for k in answers if '/actions/runs' in k or '/timeline' in k or '/contents/' in k or '/statuses' in k or '/check-runs' in k]:
            del answers[k]
        answers['api --paginate --slurp repos/o/r/pulls/7/reviews?per_page=100'] = [
            [[greptile_review(HEAD, id_=51, body=harvest.GREPTILE_PAUSED)]], [[]]]
        code, got = self.harvest(answers, '--pr', '7', '--reviewers', 'greptile')
        self.assertEqual((code, [(b['state'], b['kind']) for b in got['bots']]), (0, [('settled', 'limited')]), got)
        self.assertEqual([c['commentId'] for c in got['comments']], [51], 'the reviews are read once')

    def test_an_absent_auto_run_greptile_reads_the_repositorys_pause(self):
        argv = ['--pr', '7', '--reviewers', 'coderabbit,greptile', '--auto-run', 'coderabbit,greptile']
        answers = self.answers([HEAD])
        answers[' '.join(SEARCH)] = [{'total_count': 2, 'incomplete_results': False, 'items': [{'number': 7}, {'number': 498}]}]
        answers['api --paginate --slurp repos/o/r/pulls/498/reviews?per_page=100'] = [[[
            greptile_review(OLD, at='2099-01-01T00:00:00Z', id_=5830338135, body=harvest.GREPTILE_PAUSED + '. Reviews resume automatically on December 1.')]]]
        answers['api repos/o/r/issues/comments?sort=created&direction=desc&per_page=100'] = [[]]
        since = [*SEARCH[:5], f'{SEARCH[5]} updated:>=2099-01-01T00:00:00Z', *SEARCH[6:-1], 'per_page=100']
        answers[' '.join(since)] = [{'total_count': 1, 'incomplete_results': False, 'items': [{'number': 498}]}]
        code, got = self.harvest(answers, *argv)
        self.assertEqual(code, 0, got)
        g = got['bots'][1]
        self.assertEqual((g['state'], g['kind'], g['evidence']), ('settled', 'limited', ['review 5830338135 on PR #498']), g)
        answers = self.answers([HEAD])
        answers[f'api --paginate --slurp repos/o/r/commits/{HEAD}/check-runs?per_page=100'] = [[{'check_runs': [greptile_run('in_progress')]}]]
        code, got = self.harvest(answers, *argv)
        self.assertEqual((code, got['bots'][1]['state']), (0, 'working'), 'a Greptile at work on the head reads no repository')

    def test_usage(self):
        for argv in (['--pr', '7', '--reviewers', 'coderabbit', '--auto-run', 'greptile'], ['--pr', '7', '--reviewers', 'bard'], ['--pr', '7'],
                     ['--pr', '7', '--reviewers', 'code-scanning', '--auto-run', 'code-scanning'],
                     ['--pr', '7', '--reviewers', 'copilot', '--auto-run', 'copilot'], ['--pr', '7', '--reviewers', 'codex']):
            code, got = self.harvest({}, *argv)
            self.assertEqual(code, 2, argv)


class Carry(unittest.TestCase):
    """#393: --carry-file says which settled comments keep their findings, from git in a real checkout."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        env = mock.patch.dict(os.environ, git_env(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        self.git('init', '-q')
        self.write({'a.c': 'a\n', 'b.c': 'b\n', 'x/c.h': 'c\n'})
        self.judged = self.commit('judged')

    def git(self, *argv):
        return subprocess.run(['git', *argv], check=True, capture_output=True, text=True).stdout.strip()

    def write(self, files):
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text)

    def commit(self, message):
        self.git('add', '-A')
        self.git('commit', '-q', '--allow-empty', '-m', message)
        return self.git('rev-parse', 'HEAD')

    def comment(self, id_=1, body='fix this', **over):
        return {'commentId': id_, 'source': 'coderabbit', 'body': body, 'digest': harvest.digest(body), **over}

    def entry(self, paths, id_=1, body='fix this', judged=None):
        return {'commentId': id_, 'digest': harvest.digest(body), 'judgedSha': judged or self.judged, 'paths': paths}

    def one(self, paths, comments=None, judged=None, head=None):
        head = head or self.git('rev-parse', 'HEAD')
        [got] = harvest.carried([self.entry(paths, judged=judged)], comments or [self.comment()], head)
        return got

    def test_a_comment_whose_paths_did_not_change_is_carried_with_its_current_identity(self):
        self.write({'b.c': 'b2\n'})
        self.commit('elsewhere')
        got = self.one(['a.c', 'x/c.h'], [self.comment(aliases=['old'])])
        self.assertEqual(got, {'commentId': 1, 'eligible': True, 'reason': f'unchanged since {self.judged[:8]}',
                               'commentDigest': harvest.digest('fix this'), 'commentAliases': ['old'], 'source': 'coderabbit'})

    def test_only_an_eligible_comment_loses_its_body_its_identity_kept(self):
        self.write({'a.c': 'a2\n'})
        self.commit('a.c changed')
        walk = self.comment(id_=3, body=None, bodyOmitted='coderabbit-walkthrough', bodyLength=9)
        comments = [self.comment(), self.comment(id_=2), walk]
        entries = [self.entry(['b.c']), self.entry(['a.c'], id_=2), {**self.entry(['b.c'], id_=3), 'digest': walk['digest']}]
        got = harvest.carried(entries, comments, self.git('rev-parse', 'HEAD'))
        self.assertEqual([c['eligible'] for c in got], [True, False, True])
        self.assertEqual({k: comments[0][k] for k in ('body', 'bodyOmitted', 'bodyLength', 'digest')},
                         {'body': None, 'bodyOmitted': 'carried', 'bodyLength': len('fix this'), 'digest': harvest.digest('fix this')})
        self.assertEqual(comments[1]['body'], 'fix this', 'an ineligible comment is judged, so its body stays')
        self.assertEqual((walk['bodyOmitted'], walk['bodyLength']), ('coderabbit-walkthrough', 9), 'an omission already made stays as it was')

    def test_a_changed_deleted_or_renamed_dependency_is_judged_again(self):
        for change in ({'a.c': 'a2\n'}, None, 'rename'):
            with self.subTest(change):
                self.git('reset', '-q', '--hard', self.judged)
                if change == 'rename':
                    self.git('mv', 'a.c', 'z.c')
                elif change is None:
                    self.git('rm', '-q', 'a.c')
                else:
                    self.write(change)
                self.commit('change')
                got = self.one(['a.c'])
                self.assertFalse(got['eligible'])
                self.assertEqual(got['reason'], f"changed since {self.judged[:8]}: ['a.c']")
                self.assertNotIn('commentDigest', got)

    def test_uncommitted_or_untracked_content_on_a_path_is_judged_again(self):
        self.write({'a.c': 'dirty\n'})
        self.assertEqual(self.one(['a.c'])['reason'], "uncommitted changes: ['a.c']")
        self.git('checkout', '--', 'a.c')
        self.write({'x/new.h': 'n\n'})
        self.assertEqual(self.one(['x/new.h'])['reason'], "uncommitted changes: ['x/new.h']")
        self.assertTrue(self.one(['a.c'])['eligible'], 'dirt elsewhere does not touch these paths')

    @unittest.skipIf(sys.platform == 'win32', 'Windows has no file named by a space alone')
    def test_a_name_of_only_whitespace_is_still_a_change(self):
        self.write({' ': 'x\n'})
        self.assertEqual(self.one([' '])['reason'], "uncommitted changes: [' ']")
        self.commit('blank name')
        self.assertEqual(self.one([' '])['reason'], f"changed since {self.judged[:8]}: [' ']")

    def test_run_below_the_top_level_carries_nothing(self):
        os.chdir(self.repo / 'x')
        got = self.one(['a.c'])
        self.assertFalse(got['eligible'])
        self.assertTrue(got['reason'].startswith('run from the checkout top level'), got['reason'])

    def test_paths_are_literal_never_pathspec_magic(self):
        self.write({'a.c': 'a2\n'})
        self.commit('a.c changed')
        self.assertTrue(self.one(['*.c'])['eligible'], 'a glob would have matched a.c')
        self.assertFalse(self.one([':(glob)*.c', 'a.c'])['eligible'])

    def test_a_missing_commit_or_a_path_outside_the_repository_is_never_carried(self):
        self.commit('later')
        got = self.one(['a.c'], judged='f' * 40)
        self.assertRegex(got['reason'], r'^git cannot compare ffffffff with the head: ')
        for bad in ('/etc/passwd', '../a.c', 'x/../../a.c', '', 'a\\b'):
            with self.subTest(bad):
                self.assertEqual(self.one([bad])['reason'], f'not repository-relative: {[bad]}')

    def test_unbounded_paths_carry_only_on_the_judged_head_with_a_clean_tree(self):
        self.assertTrue(self.one(None)['eligible'])
        self.assertTrue(self.one([])['eligible'])
        self.write({'b.c': 'dirty\n'})
        self.assertEqual(self.one(None)['reason'], "uncommitted changes: ['b.c']")
        self.commit('next')
        self.assertEqual(self.one(None)['reason'], 'its verdicts name no bounded dependencies, and were judged on another head')

    def test_an_edited_or_missing_comment_or_a_checkout_off_the_head_is_judged_again(self):
        self.assertEqual(self.one(['a.c'], [self.comment(body='edited')])['reason'], 'its body changed')
        self.assertTrue(self.one(['a.c'], [self.comment(body='edited', aliases=[harvest.digest('fix this')])])['eligible'])
        self.assertEqual(self.one(['a.c'], [self.comment(id_=2)])['reason'], 'not in this harvest')
        self.assertEqual(self.one(['a.c'], head='e' * 40)['reason'], f'the checkout is at {self.judged}, not the head')

    def test_a_malformed_carry_list_is_unusable(self):
        good = self.entry(['a.c'])
        for text in ('nope', '{}', json.dumps([{**good, 'extra': 1}]), json.dumps([{**good, 'judgedSha': 'abc'}]),
                     json.dumps([{**good, 'commentId': True}]), json.dumps([{**good, 'paths': 'a.c'}]), json.dumps([good, good]),
                     b'[{"paths": ["\xff"]}]'):
            with self.subTest(text), self.assertRaises(harvest.Unusable):
                harvest.carry_entries(staged(self, text))
        with self.assertRaisesRegex(harvest.Unusable, 'cannot read --carry-file'):
            harvest.carry_entries(str(self.repo / 'gone.in'))
        self.assertEqual(harvest.carry_entries(staged(self, json.dumps([good]))), [good])
        with self.assertRaises(harvest.Unusable):
            harvest.collect(['--pr', '7', '--reviewers', 'coderabbit', '--probe', '--carry-file', staged(self, '[]')])


if __name__ == '__main__':
    unittest.main()
