import errno
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / 'skills/pr-babysit/scripts'
sys.path.insert(0, str(SCRIPTS))
import coderabbit_turn as turn  # noqa: E402
import facts  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import guard_survivors, tmpdir  # noqa: E402

A, B, C, D = 'o/r#1', 'o/r#2', 'o/tinyusb#3', 'o/r#4'
HEAD, NEXT = 'a' * 40, 'b' * 40


def setUpModule():
    guard_survivors(__name__)


def at(minutes):
    return turn.parsed('2026-12-21T10:00:00Z') + timedelta(minutes=minutes)


def empty():
    return {'version': turn.VERSION, 'asked': None, 'entries': {}}


class Path_(unittest.TestCase):
    def test_one_record_per_owner_under_the_state_home(self):
        with mock.patch.dict(os.environ, {'XDG_STATE_HOME': '/state'}):
            self.assertEqual(turn.record_path('Hathach/agentrc'), Path('/state/agentrc/pr-babysit/coderabbit/hathach.json'))
            self.assertEqual(turn.record_path('hathach/tinyusb'), turn.record_path('hathach/agentrc'))
            self.assertNotEqual(turn.record_path('adafruit/tinyusb'), turn.record_path('hathach/tinyusb'))
        # Path.home() reads USERPROFILE on Windows, HOME elsewhere
        with mock.patch.dict(os.environ, {'HOME': '/home/u', 'USERPROFILE': '/home/u'}):
            os.environ.pop('XDG_STATE_HOME', None)
            self.assertEqual(turn.record_path('o/r'), Path('/home/u/.local/state/agentrc/pr-babysit/coderabbit/o.json'))

    def test_an_owner_that_is_no_file_name_is_refused(self):
        for repo in ('', '/r', '../r', 'a b/r'):
            with self.assertRaises(facts.Unusable, msg=repo):
                turn.record_path(repo)


class Load(unittest.TestCase):
    def setUp(self):
        self.path = tmpdir(self) / 'o.json'

    def test_no_record_yet_is_an_empty_one_and_a_written_one_reads_back(self):
        record = turn.load(self.path)
        self.assertEqual(record, empty())
        turn.take(record, A, HEAD, at(1), at(0))
        turn.claim(record, A, HEAD, at(1))
        facts.write_record(self.path, record)
        self.assertEqual(turn.load(self.path), record)

    @unittest.skipIf(os.name == 'nt', 'Windows has no directory fsync')
    def test_the_directories_made_for_a_first_record_reach_the_disk_before_it_is_written(self):
        state, synced, real = tmpdir(self) / 'home' / 'state', [], os.fsync  # neither the state home nor its parent is there
        with mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(state)}):
            path = turn.record_path('o/r')

        def loads():
            synced.clear()
            with mock.patch.object(os, 'fsync', lambda fd: (synced.append(os.fstat(fd).st_ino), real(fd))), facts.locked(path):
                turn.load(path)
            return list(synced)
        first = loads()
        holders = [d.stat().st_ino for d in (state / 'agentrc/pr-babysit', state / 'agentrc', state, *state.parents)]
        self.assertEqual(first, holders, 'each new directory in its parent, whichever were new')
        self.assertEqual(loads(), holders, 'again while there is no record: an earlier call may have stopped before its sync')
        facts.write_record(path, empty())
        self.assertEqual(loads(), [])

    @unittest.skipIf(os.name == 'nt' or os.geteuid() == 0, 'needs a directory the user can neither read nor write')
    def test_an_ancestor_that_cannot_be_opened_stops_a_first_record_only_when_it_could_hold_a_new_entry(self):
        shut = tmpdir(self) / 'shut'
        state, synced, real = shut / 'home' / 'state', [], os.fsync
        state.parent.mkdir(parents=True)
        self.addCleanup(shut.chmod, 0o700)
        with mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(state)}):
            path = turn.record_path('o/r')
        shut.chmod(0o111)
        with mock.patch.object(os, 'fsync', lambda fd: (synced.append(os.fstat(fd).st_ino), real(fd))), facts.locked(path):
            self.assertEqual(turn.load(path), empty())
        self.assertEqual(synced, [d.stat().st_ino for d in path.parents[1:] if d != shut], 'every other one, those above it too')
        with mock.patch.object(os, 'fsync', side_effect=OSError(errno.EIO, 'EIO')), self.assertRaisesRegex(OSError, 'EIO'):
            turn.load(path)
        shut.chmod(0o333)
        with self.assertRaises(PermissionError):
            turn.load(path)

    @unittest.skipIf(os.name == 'nt', 'Windows has no directory fsync')
    def test_an_ancestor_whose_file_system_syncs_no_directory_is_passed_over(self):
        root, real = tmpdir(self), os.fsync
        state = root / 'home' / 'state'
        state.parent.mkdir(parents=True)
        with mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(state)}):
            path = turn.record_path('o/r')

        def refusing(directory, code):
            def fsync(fd):
                if os.path.samestat(os.fstat(fd), os.stat(directory)):
                    raise OSError(code, os.strerror(code))
                real(fd)
            return mock.patch.object(os, 'fsync', fsync)
        with facts.locked(path):
            for code in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
                with self.subTest(errno.errorcode[code]):
                    for ancestor in (root, state.parent, state, state / 'agentrc'):  # an entry made in it or not
                        with refusing(ancestor, code):
                            self.assertEqual(turn.load(path), empty(), ancestor)
                    with refusing(path.parents[1], code), self.assertRaises(OSError, msg='the directory itself'):
                        turn.load(path)
            with refusing(root, errno.EIO), self.assertRaises(OSError):
                turn.load(path)

    def test_a_record_of_another_shape_is_refused_never_emptied(self):
        entry = {'head': HEAD, 'joined': turn.iso(at(0)), 'seen': turn.iso(at(0)), 'due': turn.iso(at(1)), 'again': turn.iso(at(1))}
        good = {'version': 1, 'asked': {'at': turn.iso(at(0)), 'key': A, 'head': HEAD, 'commentId': None}, 'entries': {A: entry}}
        self.path.write_text(json.dumps(good))
        self.assertEqual(turn.load(self.path), good)
        asked = good['asked']
        for bad in (None, [], {}, {**good, 'version': 2}, {**good, 'entries': []}, {**good, 'asked': {**asked, 'at': 'soon'}},
                    {**good, 'asked': {k: v for k, v in asked.items() if k != 'commentId'}}, {**good, 'asked': {**asked, 'commentId': '9'}},
                    {**good, 'asked': {**asked, 'head': None}},
                    {**good, 'entries': {A: {**entry, 'again': '2026-13-01T00:00:00Z'}}}, {**good, 'entries': {A: {**entry, 'head': None}}},
                    {**good, 'entries': {A: {k: v for k, v in entry.items() if k != 'due'}}}, {**good, 'entries': {A: None}},
                    {**good, 'entries': {A: {**entry, 'limited': 0}}}, {**good, 'entries': {A: {**entry, 'done': 1}}}):
            self.path.write_text(json.dumps(bad))
            with self.assertRaisesRegex(facts.Unusable, 'does not read as a CodeRabbit turn record', msg=bad):
                turn.load(self.path)
            self.assertEqual(json.loads(self.path.read_text()), bad)
        self.path.write_text('{')
        with self.assertRaises(facts.Unusable):
            turn.load(self.path)


class Take(unittest.TestCase):
    def test_the_front_asks_when_due_and_each_later_entry_a_grace_after_the_one_ahead(self):
        record = empty()
        self.assertEqual(turn.take(record, A, HEAD, at(61), at(0)), at(61))
        self.assertEqual(turn.take(record, B, HEAD, at(30), at(5)), at(66), 'due earlier than the front, but behind it')
        self.assertEqual(turn.take(record, C, HEAD, at(90), at(6)), at(90), 'its own clock is later than its place')
        self.assertEqual(turn.take(record, D, HEAD, at(30), at(7)), at(95))
        self.assertEqual(record['entries'][B], {'head': HEAD, 'joined': turn.iso(at(5)), 'seen': turn.iso(at(5)),
                                               'due': turn.iso(at(30)), 'again': turn.iso(at(66))})
        # A front whose own reset is later holds the chain behind it.
        self.assertEqual(turn.take(record, A, HEAD, at(120), at(8)), at(120))
        self.assertEqual(turn.take(record, B, HEAD, at(30), at(9)), at(125))

    def test_entries_joined_in_one_second_are_ordered_by_key(self):
        record = empty()
        turn.take(record, B, HEAD, at(10), at(0))
        self.assertEqual(turn.take(record, A, HEAD, at(10), at(0)), at(10))
        self.assertEqual(turn.take(record, B, HEAD, at(10), at(0)), at(15))

    def test_no_entry_asks_within_an_hour_and_the_margin_of_the_last_ask(self):
        record = empty()
        turn.take(record, A, HEAD, at(0), at(0))
        turn.take(record, B, HEAD, at(0), at(0))
        turn.claim(record, A, HEAD, at(1), 99)
        self.assertEqual(turn.take(record, B, HEAD, at(0), at(2)), at(67), 'behind A, which may ask again at 62')
        self.assertEqual(turn.take(record, A, HEAD, at(62), at(4)), at(62), 'refused, it keeps the front')
        # A claim whose comment never read back blocks a grace longer.
        turn.claim(record, A, HEAD, at(1))
        self.assertEqual(turn.take(record, A, HEAD, at(0), at(5)), at(67))

    def test_a_front_that_does_not_ask_costs_a_grace_and_keeps_its_place(self):
        record = empty()
        turn.take(record, A, HEAD, at(10), at(0))
        turn.take(record, B, HEAD, at(10), at(1))
        # B arrives at its slot with A silent: it may ask, and A may still claim a window nobody took.
        self.assertEqual(turn.take(record, B, HEAD, at(10), at(15)), at(15))
        self.assertEqual(turn.take(record, A, HEAD, at(10), at(16)), at(10))
        self.assertEqual(sorted(record['entries']), [A, B])

    def test_an_entry_is_dropped_ninety_minutes_after_its_last_call_or_the_time_it_was_given(self):
        record = empty()
        turn.take(record, A, HEAD, at(10), at(0))
        turn.take(record, B, HEAD, at(240), at(1))
        self.assertEqual(turn.take(record, C, HEAD, at(10), at(99)), at(245), 'A, last told 10, is still held at 99')
        self.assertEqual(sorted(record['entries']), [A, B, C])
        self.assertEqual(turn.take(record, C, HEAD, at(10), at(100)), at(245), 'A is dropped; B, told 240, is not')
        self.assertEqual(sorted(record['entries']), [B, C])
        # An entry that returns after it was due to be dropped joins again, at the back.
        turn.take(record, D, HEAD, at(240), at(329))
        self.assertEqual(turn.take(record, B, HEAD, at(240), at(330)), at(245), 'ninety minutes past 240: behind D now')
        self.assertEqual(record['entries'][B]['joined'], turn.iso(at(330)))

    def test_the_entry_that_asked_last_is_dropped_a_grace_after_the_time_it_would_ask_again(self):
        record = empty()
        turn.take(record, A, HEAD, at(0), at(0))
        turn.take(record, B, HEAD, at(0), at(1))
        turn.claim(record, A, HEAD, at(1), 99)
        self.assertEqual(turn.take(record, A, HEAD, turn.spent_until(record['asked']), at(1)), at(62))
        self.assertEqual(turn.take(record, B, HEAD, at(0), at(66)), at(67), 'A may yet call: refused, it asks first')
        late = json.loads(json.dumps(record))
        self.assertEqual(turn.take(record, B, HEAD, at(0), at(67)), at(62), 'silent a grace past 62, A was reviewed')
        self.assertEqual(sorted(record['entries']), [B])
        # Refused but more than a grace late, A has lost its place.
        self.assertEqual(turn.take(late, A, HEAD, at(62), at(67)), at(67))
        self.assertEqual(late['entries'][A]['joined'], turn.iso(at(67)))

    def test_a_new_head_of_the_pr_that_asked_last_is_held_like_any_other_entry(self):
        record = empty()
        turn.take(record, A, HEAD, at(0), at(0))
        turn.claim(record, A, HEAD, at(0), 99)
        turn.take(record, A, NEXT, at(61), at(1))
        self.assertEqual(turn.take(record, B, HEAD, at(0), at(66)), at(66), 'behind the new head, joined at 1 and told 61')
        self.assertEqual(sorted(record['entries']), [A, B])
        self.assertEqual(turn.take(record, B, HEAD, at(0), at(151)), at(61), 'dropped ninety minutes after 61')
        self.assertEqual(sorted(record['entries']), [B])

    def test_a_head_that_is_not_limited_asks_when_due_unless_another_waits_out_a_limit(self):
        record = empty()
        turn.claim(record, C, HEAD, at(0), 99)
        self.assertEqual(turn.take(record, A, HEAD, at(1), at(1), limited=False), at(1), 'the window C spent holds nobody back')
        self.assertIs(record['entries'][A]['limited'], False)
        self.assertEqual(turn.take(record, B, HEAD, at(2), at(2), limited=False), at(2), "nor does A's entry")
        # D is limited: the order binds everyone, by when each joined.
        self.assertEqual(turn.take(record, D, HEAD, at(30), at(3)), at(71), 'behind A and B, each a grace apart')
        self.assertNotIn('limited', record['entries'][D])
        self.assertEqual(turn.take(record, A, HEAD, at(4), at(4), limited=False), at(61))
        self.assertEqual(turn.take(record, B, HEAD, at(4), at(4), limited=False), at(66))

    def test_an_entry_written_before_the_member_reads_limited(self):
        record = empty()
        turn.take(record, A, HEAD, at(30), at(0))
        self.assertEqual(turn.take(record, B, HEAD, at(1), at(1), limited=False), at(35))

    def test_a_head_keeps_its_place_when_coderabbit_limits_it_after_its_ask(self):
        record = empty()
        turn.take(record, A, HEAD, at(0), at(0), limited=False)
        turn.claim(record, A, HEAD, at(0), 5)
        # coderabbit_trigger.turned(): the asker's entry advanced to its next turn, still not limited.
        self.assertEqual(turn.take(record, A, HEAD, turn.spent_until(record['asked']), at(0), limited=False), at(61))
        self.assertEqual(turn.take(record, A, HEAD, at(2), at(2), limited=False), at(2), 'free to ask again, as after a failed review')
        self.assertEqual(record['entries'][A]['again'], turn.iso(at(2)))
        self.assertEqual(turn.take(record, B, HEAD, at(20), at(20), limited=False), at(20), 'another free ask is not held')
        turn.claim(record, B, HEAD, at(20), 6)
        turn.take(record, B, HEAD, turn.spent_until(record['asked']), at(20), limited=False, done=True)
        turn.take(record, C, HEAD, at(50), at(25))
        self.assertIn(A, record['entries'], 'kept to the end of the window it spent, not a grace past its last call')
        # Past the 30-minute review cap A reads limited, with a reset at 50: ahead of C, which joined after it.
        self.assertEqual(turn.take(record, A, HEAD, at(50), at(40)), at(81), "an hour and the margin after B's ask")
        self.assertEqual(record['entries'][A]['joined'], turn.iso(at(0)))
        self.assertNotIn('limited', record['entries'][A])
        self.assertEqual(turn.take(record, C, HEAD, at(50), at(41)), at(86), "behind A; B's ask is made")
        self.assertIn(B, record['entries'], 'its place is kept for a limit that answers it')
        self.assertEqual(turn.take(record, B, HEAD, at(50), at(42)), at(86), 'which it now waits out, ahead of C')
        self.assertEqual(turn.take(record, C, HEAD, at(50), at(43)), at(91))

    def test_a_done_ask_is_dropped_a_grace_after_its_window_whoever_asked_last(self):
        record = empty()
        for key, t in ((A, 0), (B, 10)):
            turn.take(record, key, HEAD, at(t), at(t), limited=False)
            turn.claim(record, key, HEAD, at(t), 5)
            turn.take(record, key, HEAD, turn.spent_until(record['asked']), at(t), limited=False, done=True)
        turn.take(record, C, HEAD, at(65), at(65), limited=False)
        self.assertEqual(sorted(record['entries']), [A, B, C])
        turn.take(record, C, HEAD, at(66), at(66), limited=False)
        self.assertEqual(sorted(record['entries']), [B, C])

    def test_a_limited_entry_that_missed_its_time_by_a_grace_binds_only_other_limited_heads(self):
        record = empty()
        turn.take(record, A, HEAD, at(56), at(10))
        self.assertEqual(turn.take(record, B, HEAD, at(20), at(20), limited=False), at(61))
        self.assertEqual(turn.take(record, B, HEAD, at(60), at(60), limited=False), at(61), 'A may be a moment late')
        turn.claim(record, B, HEAD, at(61), 5)
        self.assertEqual(turn.take(record, C, HEAD, at(70), at(70), limited=False), at(70), 'no limit is in evidence any more')
        self.assertEqual(turn.take(record, A, HEAD, at(56), at(71)), at(122), 'it kept its place, and the spent window binds it')

    def test_a_new_head_joins_at_the_back(self):
        record = empty()
        turn.take(record, A, HEAD, at(10), at(0))
        turn.take(record, B, HEAD, at(10), at(1))
        self.assertEqual(turn.take(record, A, NEXT, at(10), at(2)), at(15))
        self.assertEqual(record['entries'][A]['joined'], turn.iso(at(2)))
        self.assertEqual(turn.take(record, B, HEAD, at(10), at(3)), at(10))

    def test_four_waiters_are_served_one_a_window_in_the_order_they_joined(self):
        record, now, served = empty(), at(0), []
        for i, key in enumerate((A, B, C, D)):
            turn.take(record, key, HEAD, at(10), at(i))
        waiting = {A: at(10), B: at(10), C: at(10), D: at(10)}
        for _ in range(4):
            # Each launch calls when it was told to; the first whose time has come asks and is reviewed.
            calls = sorted((turn.parsed(record['entries'][k]['again']), k) for k in waiting)
            for now, key in calls:
                if turn.take(record, key, HEAD, waiting[key], now) <= now:
                    turn.claim(record, key, HEAD, now, 99)
                    turn.take(record, key, HEAD, turn.spent_until(record['asked']), now)
                    served.append((key, now))
                    del waiting[key]
                    break
            for key in waiting:
                turn.take(record, key, HEAD, waiting[key], now)
        self.assertEqual([k for k, _ in served], [A, B, C, D])
        # The reviewed front is dropped a grace after the time it would ask again, so each next ask comes a grace late.
        self.assertEqual([t for _, t in served], [at(10), at(76), at(142), at(208)])


DRIVER = '''
import sys
sys.path.insert(0, sys.argv[1])
import coderabbit_turn as turn
from facts import locked, write_record
key, now = sys.argv[2], turn.parsed('2026-12-21T10:00:00Z')
path = turn.record_path('o/r')
with locked(path, timeout=60):
    record = turn.load(path)
    asks = turn.take(record, key, 'a' * 40, now, now) <= now
    if asks:
        turn.claim(record, key, 'a' * 40, now, 1)
    write_record(path, record)
print('asked' if asks else 'waits')
'''


class Concurrent(unittest.TestCase):
    def test_launches_deciding_at_once_make_one_ask(self):
        with tempfile.TemporaryDirectory() as state:
            env = {**os.environ, 'XDG_STATE_HOME': state}
            procs = [subprocess.Popen([sys.executable, '-c', DRIVER, str(SCRIPTS), f'o/r#{n}'], env=env, stdout=subprocess.PIPE, text=True)
                     for n in range(8)]
            said = [p.communicate(timeout=120)[0].strip() for p in procs]
            self.assertEqual([p.returncode for p in procs], [0] * 8)
            self.assertEqual(sorted(said), ['asked'] + ['waits'] * 7)
            record = turn.load(Path(state) / 'agentrc/pr-babysit/coderabbit/o.json')
            self.assertEqual(len(record['entries']), 8)
            self.assertEqual(record['asked']['commentId'], 1)


if __name__ == '__main__':
    unittest.main()
