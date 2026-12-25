"""Tests for headless-chief's denials.py on run directories in chief_run.py's record shape: its run.json is written by
chief_run's own Denials over the same stream. The events are data/chief_run/denials.jsonl's real captures, and synthetic
ones for what no capture holds: more than 50 denials and a reissue."""
import importlib.util
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, tmpdir  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[1] / 'skills' / 'headless-chief' / 'scripts' / 'denials.py'
CAPTURE = Path(__file__).resolve().parent / 'data' / 'chief_run' / 'denials.jsonl'
spec = importlib.util.spec_from_file_location('chief_run', SCRIPT.with_name('chief_run.py'))
chief_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chief_run)


def setUpModule():
    guard_survivors(__name__)


def tool_use(i, **given):
    return {'type': 'assistant', 'message': {'id': f'm{i}', 'content': [
        {'type': 'tool_use', 'id': f't{i}', 'name': 'Bash', **given}]}}


def call(i, command):
    return tool_use(i, input={'command': command})


def event(i, reason, **more):
    return {'type': 'system', 'subtype': 'permission_denied', 'tool_name': 'Bash', 'tool_use_id': f't{i}',
            'decision_reason_type': 'classifier', 'decision_reason': reason, 'message': f'message {i}', **more}


def reject(i, said='refused', kind='classifier'):
    return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': f't{i}', 'content': said}]},
            'tool_result_meta': [{'id': f't{i}', 'permission_decision': {'decision': 'reject', 'reason_type': kind}}]}


class DenialEvidence(unittest.TestCase):
    def setUp(self):
        self.out = tmpdir(self)

    def record(self, *events, **fields):
        """A finished run over these events (each a record or a raw line), with chief_run's own count and denials."""
        lines = [e if isinstance(e, str) else json.dumps(e) for e in events]
        (self.out / 'stream.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')
        kept = chief_run.Denials(mock.Mock())
        for line in lines:
            try:
                kept.event(json.loads(line))
            except ValueError:
                kept.unread = True
        self.run_json({'endedAt': 'x', 'denied': len(kept.seen) if kept.verified() else None, 'denials': kept.kept, **fields})

    def run_json(self, rec):
        (self.out / 'run.json').write_text(json.dumps(rec), encoding='utf-8')

    def evidence(self, code):
        done = subprocess.run([sys.executable, str(SCRIPT), str(self.out)], capture_output=True, encoding='utf-8')
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        got = json.loads(done.stdout)
        self.assertEqual(got['complete'], code == 0)
        self.assertEqual(got['complete'], got['incomplete'] == [], got['incomplete'])
        return got

    def test_real_denials_are_matched_with_what_claude_streams_for_each_kind(self):
        self.record(*CAPTURE.read_text(encoding='utf-8').splitlines())
        got = self.evidence(0)
        self.assertEqual([(d['tool'], d['by']) for d in got['denials']],
                         [('Bash', 'rule'), ('Bash', 'classifier'), ('Bash', 'prompt'), ('Read', 'rule'), ('Bash', 'rule'),
                          ('Bash', 'hook')])
        self.assertEqual(got['denials'][1]['reason'], '[Undermining Oversight]')
        self.assertIn('denied by the Claude Code auto mode classifier', got['denials'][1]['result'])
        self.assertEqual(got['denials'][3]['input'], {'file_path': '/tmp/probe/w/TODO.md'})
        self.assertIsNone(got['denials'][5]['reason'], 'a hook streams no permission_denied event')
        self.assertIn('hook-probe is refused by the probe hook', got['denials'][5]['result'])

    def test_every_denial_past_the_fifty_run_json_keeps_is_printed_uncut(self):
        long = 'echo ' + 'é' * 300
        self.record(*(e for i in range(60) for e in (call(i, f'{long} {i}'), event(i, f'[{long}]'), reject(i))))
        self.assertEqual(len(json.loads((self.out / 'run.json').read_text(encoding='utf-8'))['denials']), 50)
        got = self.evidence(0)
        self.assertEqual((got['denied'], len(got['denials'])), (60, 60))
        self.assertEqual(got['denials'][59]['input'], {'command': f'{long} 59'})
        self.assertEqual(got['denials'][59]['reason'], f'[{long}]')

    def test_a_reissue_is_told_from_the_classifier_and_gives_its_cause(self):
        self.record(call(0, 'a'), event(0, 'Classifier unavailable', decision_reason_code='auto_mode_reissue_asked'), reject(0),
                    call(1, 'b'), event(1, 'Classifier unavailable'), reject(1))
        got = self.evidence(0)
        self.assertEqual([(d['by'], d['reason']) for d in got['denials']],
                         [('reissue', 'message 0'), ('classifier', 'Classifier unavailable')])

    def test_an_unmatched_id_is_named_incomplete(self):
        accept = {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'ok'}]},
                  'tool_result_meta': [{'id': 'ok', 'permission_decision': {'decision': 'accept'}}]}
        for name, events, why in (
                ('no tool_use', [event(0, 'r'), reject(0)], 't0: no tool_use'),
                ('a tool_use without input', [tool_use(0), event(0, 'r'), reject(0)], 't0: its tool_use holds no input'),
                ('a null input', [tool_use(0, input=None), event(0, 'r'), reject(0)], 't0: its tool_use holds no input'),
                ('no tool_result', [call(0, 'a'), event(0, 'r'), {**reject(0), 'message': {'content': []}}],
                 't0: no tool_result'),
                ('no reject', [accept, call(0, 'a'), event(0, 'r')], 't0: no reject permission_decision'),
                ('no event', [call(0, 'a'), reject(0)], 't0: no permission_denied event')):
            with self.subTest(name):
                self.record(*events)
                got = self.evidence(1)
                self.assertEqual([w for w in got['incomplete'] if why in w], got['incomplete'])
                self.assertEqual(len(got['denials']), 1, 'what was read is still printed')

    def test_an_empty_input_or_result_is_complete_evidence(self):
        self.record(tool_use(0, input={}), event(0, 'r'), reject(0, said=''))
        (d,) = self.evidence(0)['denials']
        self.assertEqual((d['input'], d['result']), ({}, ''))

    def test_a_run_json_that_disagrees_with_the_stream_is_named_incomplete(self):
        events = call(0, 'a'), event(0, 'r'), reject(0)
        for name, fields, why in (
                ('an id the stream lacks', {'denials': [{'id': 't0'}, {'id': 'gone'}], 'denied': 1}, 'gone'),
                ('another count', {'denied': 3}, 'run.json counts 3 denials, stream.jsonl holds 1'),
                ('an unverified count', {'denied': None}, 'denied'),
                ('a run not ended', {'endedAt': None}, 'has not ended')):
            with self.subTest(name):
                self.record(*events, **fields)
                (said,) = self.evidence(1)['incomplete']
                self.assertIn(why, said)

    def test_what_cannot_be_read_is_named_by_its_line(self):
        self.record(call(0, 'a'), event(0, 'r'), reject(0), '{"type": "user", "tool_result_meta": [',
                    {**reject(1), 'tool_result_meta': [{'id': 't1', 'permission_decision': {'decision': 'new-shape'}}]})
        got = self.evidence(1)
        self.assertTrue(any(w.startswith('stream.jsonl:4: ') for w in got['incomplete']), got['incomplete'])
        self.assertTrue(any(w.startswith('stream.jsonl:5: ') for w in got['incomplete']), got['incomplete'])
        self.assertEqual(len(got['denials']), 1)

    def test_tool_results_without_a_decision_are_incomplete_not_clean(self):
        self.record(call(0, 'a'), {**reject(0), 'tool_result_meta': []}, denied=0)
        self.assertIn('no permission decision', self.evidence(1)['incomplete'][0])

    def test_a_missing_file_is_named_and_the_other_still_read(self):
        self.record(call(0, 'a'), event(0, 'r'), reject(0))
        (self.out / 'run.json').unlink()
        got = self.evidence(1)
        self.assertIn('run.json', got['incomplete'][0])
        self.assertEqual(len(got['denials']), 1)
        self.record(call(0, 'a'), event(0, 'r'), reject(0))
        (self.out / 'stream.jsonl').unlink()
        self.assertTrue(any('stream.jsonl' in w for w in self.evidence(1)['incomplete']))

    def test_a_directory_that_is_no_run_is_refused(self):
        done = subprocess.run([sys.executable, str(SCRIPT), str(self.out / 'none')], capture_output=True, encoding='utf-8')
        self.assertEqual((done.returncode, done.stdout), (2, ''))


if __name__ == '__main__':
    unittest.main()
