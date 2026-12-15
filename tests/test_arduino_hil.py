"""skills/arduino/scripts/arduino_hil.py is the HIL harness mechanics an Arduino library's hil_test.py binds its profile
to: roster checks, build record admission (schema 3), DUT identity, flashing, the battery's lock and cleanup paths,
manual sessions, commissioning, verdicts and the report. Moved from Adafruit_TinyUSB_Arduino's hil_test.py (2989bca)
with its .claude/test/test_hil.py, run here against a fake library (tests/fixtures/arduino_lib) with agentrc's lock,
flash, process, report and USB modules and pyserial stubbed. Stubs prove the plumbing only; hardware behaviour is a
real run's."""
import os
import unittest

if os.name == 'nt':
    raise unittest.SkipTest('the arduino engines are Linux only (fcntl)')

import argparse
import contextlib
import hashlib
import inspect
import io
import json
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import zlib
import types
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import (guard_survivors, interrupt_first_exit, kill_quietly, load_arduino_engine,  # noqa: E402
                     load_arduino_fixture, pid_alive, tmpdir)

H = load_arduino_engine('skills/arduino/scripts/arduino_hil.py')
REAL = H.A   # agentrc's own modules, before a test stubs them
fake = load_arduino_fixture()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def setUpModule():
    guard_survivors(__name__)



class FakeTask:
    """hil_lock.board_task over FakeLock's take, release, end_failed and resolve_restored, its verdict recorded in
    `lock.verdicts`; the real lifecycle is hil_lock's, tested there and in BoardTaskOnTheRealLock."""

    def __init__(self, lock, board, reason, busy, fields, collector=None):
        self.lock, self.board, self.reason, self.busy, self.fields = lock, board, reason, busy, fields
        self.collector = collector
        self.cleanup_failures, self.errors, self.restore_notes, self.retained = [], [], [], []
        self.released = self.ended = self.ended_cleanly = False
        self.verdict = self.fh = None

    def __enter__(self):
        try:
            self.fh = self.lock.take_board_lock(self.board, self.reason, protected=True, **self.fields)
        except BaseException:   # nothing taken: a clean end
            self.ended = self.ended_cleanly = True
            raise
        self.cleanup_failures = list(self.fh.cleanup_failures)
        try:
            users = self.busy()
            if users:
                raise FakeLock.BoardBusy(self.board, users, self.cleanup_failures)
        except BaseException:
            self.lock.verdicts.append('refused')
            self.end(lambda: self.lock.release_board_lock(self.fh), not self.lock.uncleared)
            raise
        return self

    def clean(self):
        self.decide(('clean',))

    def restored(self, *, evidence):
        self.decide(('restored', evidence))

    def failed(self, *, detail, receipts=(), retained=()):
        self.decide(('failed', detail, list(receipts)))
        self.retained = list(retained)

    def decide(self, verdict):
        if self.verdict is not None:
            raise RuntimeError(f'verdict {verdict[0]} after {self.verdict[0]}')
        self.verdict = verdict

    def end(self, step, cleanly):
        self.ended = self.released = True   # as the real task: an interrupt in its finalization comes after it
        self.ended_cleanly = cleanly
        step()

    def __exit__(self, exc_type=None, exc=None, tb=None):
        if self.verdict is None and self.collector is not None:
            self.collector(self, exc)
        v = self.verdict or ('failed', 'the task ended without a cleanup verdict', [])
        self.lock.verdicts.append(v[0])
        if v[0] == 'failed':
            errors = self.lock.end_failed({self.board: self.fh}, self.reason, detail=v[1], receipts=v[2],
                                          retained=self.retained).get(self.board, [])
            self.errors.extend(errors)
            self.end(lambda: None, not errors)
        else:
            if v[0] == 'restored':
                self.restore_notes.extend(self.lock.resolve_restored(self.board, self.cleanup_failures, evidence=v[1]))
            self.end(lambda: self.lock.release_board_lock(self.fh), not self.lock.uncleared)
        return False

    def finish(self, exc=None):
        if not self.ended:
            self.__exit__(type(exc), exc, None)

    def describe(self):
        return f'{self.board}: fake lock'


class FakeLock:
    CLEANUP_OWED = REAL.lock.CLEANUP_OWED

    class BoardLocked(Exception):
        pass

    class RecoveryBlocked(BoardLocked):
        pass

    class BoardBusy(BoardLocked):
        def __init__(self, board, users, cleanup_failures):
            super().__init__(f'board busy: {board} in use by {REAL.lock.users_text(users)}')
            self.users, self.cleanup_failures = users, cleanup_failures

    class LockUnavailable(Exception):
        pass

    class SessionBusy(Exception):
        pass

    class PendingRefused(Exception):
        pass

    def __init__(self):
        self.taken, self.released, self.ended, self.logged, self.restored = [], [], [], [], []
        self.records, self.pending, self.failures, self.end_errors = {}, {}, {}, {}
        self.verdicts, self.sessions = [], []   # sessions: the boards whose session mutex is held
        self.retained = []   # ([boards], retained sessions) per logged failure
        self.uncleared = False   # a task's record is not cleared: it does not end cleanly
        lock = self

        class PendingSessions:
            def __init__(self, name, kind):
                self.key = (name, kind)

            def clear(self, ended):
                left = [s for s in lock.pending.get(self.key, []) if not ended(s)]
                if left:
                    raise FakeLock.PendingRefused(f'{left} not ended')
                lock.pending.pop(self.key, None)
        self.PendingSessions = PendingSessions

    users_text = staticmethod(REAL.lock.users_text)
    retained_state = staticmethod(REAL.lock.retained_state)

    def board_task(self, board, reason='hil_test.py', *, busy, verdict=None, **fields):
        return FakeTask(self, board, reason, busy, fields, verdict)

    @contextlib.contextmanager
    def session_mutex(self, lock):
        if lock in self.sessions:
            raise FakeLock.SessionBusy(f'session busy: another command under the hold of {lock} is running')
        self.sessions.append(lock)
        try:
            yield
        finally:
            self.sessions.remove(lock)

    def take_board_lock(self, board, reason, protected=False, **extra):
        self.taken.append((board, reason, protected, extra))
        fh = mock.Mock(name=f'fh-{board}')
        fh.cleanup_failures = self.open_cleanup_failures(board)
        return fh

    def release_board_lock(self, fh):
        self.released.append(fh)

    def end_failed(self, handles, reason, *, detail, receipts=(), retained=(), **extra):
        self.ended.append((list(handles), detail, list(receipts)))
        self.retained.append((list(handles), list(retained)))
        return {b: e for b, e in self.end_errors.items() if b in handles}

    def log_cleanup_failure(self, board, reason, *, detail, task=None, receipts=(), retained=(), **extra):
        self.logged.append((board, detail, list(receipts)))
        self.retained.append(([board], list(retained)))
        if task is not None:
            self.failures.setdefault(board, []).append({'id': f'f{len(self.logged)}', 'task': task,
                                                        'receipts': list(receipts)})
        return {'event': 'failed', 'id': 'f2'}

    def open_cleanup_failures(self, board):
        return [f for f in self.failures.get(board, []) if (board, f.get('id')) not in self.restored]

    def resolve_restored(self, board, failures, **evidence):   # the real rule is hil_lock's, tested there
        notes = []
        for f in failures:
            if f.get('stays'):
                notes.append(f'{f["id"]} stays open')
            elif 'id' in f:
                self.restored.append((board, f['id']))
        return notes

    def failure_report(self, failures):
        out = {'previousCleanupFailure': failures[-1]} if failures else {}
        return {**out, 'openCleanupFailures': len(failures)} if len(failures) > 1 else out

    def cleanup_restored(self, board, failure_id, **evidence):
        self.restored.append((board, failure_id))

    def read_record(self, board):
        return self.records.get(board)

    def record_state(self, board):
        rec = self.records.get(board)
        return ('absent', None) if rec is None else ('unreadable', None) if rec == 'unreadable' else ('record', rec)

    def is_locked(self, board):   # as the real one: the record's holder, never the flock
        return self.holder_alive(self.records.get(board))

    def holder_alive(self, record):
        return isinstance(record, dict)


def fake_serial():
    """pyserial's surface the harness touches; each test sets Serial."""
    mod = types.ModuleType('serial')

    class SerialException(OSError):
        pass

    class SerialTimeoutException(SerialException):
        pass
    mod.SerialException, mod.SerialTimeoutException = SerialException, SerialTimeoutException
    mod.Serial = None
    return mod


def write_session_receipt(path, closed, cleanup=None):
    """An openocd_esp session receipt as hil_openocd_esp writes one; `cleanup` only once its end ran."""
    path.write_text(json.dumps({'tool': 'hil_openocd_esp', 'pid': 2 ** 22 + 1, 'startTime': '1', 'closed': closed,
                                **({'cleanup': cleanup} if cleanup else {})}))
    return str(path)


def fake_tracker_init(self, run_dir):
    self.__dict__.update(receipts=['r1'], pending=[], unclean='', log=Path(run_dir) / 'hil.log',
                         state_dir=str(Path(run_dir) / 'tracked'))


class Base(unittest.TestCase):
    """The fake library bound to the harness, its roster at test/hil/ci.json, agentrc's modules stubbed."""

    def setUp(self):
        self.dir = tmpdir(self)
        self.root = fake.library(self.dir / 'lib')
        self.agentrc = fake.agentrc(self.dir / 'agentrc')
        self.BP = fake.build_profile(self.root, self.agentrc)
        self.HP = fake.hil_profile(self.BP)
        self.lock = FakeLock()
        self.A = argparse.Namespace(lock=self.lock, flash=mock.Mock(), process=mock.Mock(), report=mock.Mock(),
                                    usb=mock.Mock(), esp=mock.Mock(), root=self.agentrc['root'])
        real_esp = REAL.esp()
        self.A.esp.return_value = mock.Mock(USJ_VID_PID=('303a', '1001'),   # hil_openocd_esp's
                                            route_mod=real_esp.route_mod,
                                            USJ_SHARES_OTG_PHY=real_esp.USJ_SHARES_OTG_PHY)
        self.A.esp.return_value.admit.side_effect = real_esp.admit   # the provider's route grammar, no hardware
        self.A.esp.return_value.pending_refusal.return_value = ''
        self.A.flash.probe_users.return_value = []
        for target, name, value in ((H, 'P', self.HP), (H.B, 'P', self.BP), (H, 'A', self.A)):
            self.patch(target, name, value)
        H.esptool_exe.cache_clear()
        self.addCleanup(H.esptool_exe.cache_clear)
        self.serial = fake_serial()
        old = sys.modules.get('serial')
        sys.modules['serial'] = self.serial
        self.addCleanup(lambda: sys.modules.__setitem__('serial', old) if old else sys.modules.pop('serial', None))
        self.roster = fake.roster(self.root / 'test/hil/ci.json')

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def board(self, name):
        return H.load_roster(self.roster)[name]

    def record(self, board='rig_jlink', **over):
        """A record for `board` whose images live under the checkout, bound to the current contract and agentrc."""
        rel = f'build/hil/{board}/echo/echo.ino.elf'
        (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.root / rel).write_bytes(b'elf')
        rec = {'kind': 'arduino-hil-build', 'version': 3, 'library': fake.NAME, 'board': board, 'experimental': False,
               'fqbn': 'f', 'platform': {}, 'source': {'head': 'abc', 'dirty': False}, 'role': 'device',
               'roster': {'sha256': sha(self.roster.read_bytes())}, **H.B.contract_identity(),
               'sketches': {'echo': {'example': 'examples/Basic/echo', 'vidPid': '1234:5678', 'elf': rel, 'hex': None,
                                     'image': 'hex', 'sha256': {rel: sha(b'elf')}}}}
        rec.update(over)
        path = self.dir / 'rec.json'
        path.write_text(json.dumps(rec))
        return path

    def main(self, argv):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = H.main(argv)
        return code, json.loads(out.getvalue().strip().splitlines()[-1])


class Binding(Base):
    def test_bind_takes_the_build_profile_too_and_refuses_a_second(self):
        self.patch(H, 'P', None)
        self.patch(H.B, 'P', None)
        self.assertIs(H.bind(self.HP), H)
        self.assertEqual((H.P, H.B.P), (self.HP, self.BP))
        with self.assertRaisesRegex(RuntimeError, 'bound to another profile'):
            H.bind(fake.hil_profile(self.BP, REPORT_SCHEMA='other-hil'))
        self.assertIs(H.P, self.HP)
        H.P = None   # a HIL profile whose build profile is not the one arduino_build holds
        other_build = fake.build_profile(self.root, self.agentrc, LIBRARY_NAME='Other Library')
        with self.assertRaisesRegex(RuntimeError, 'arduino_build is bound to another profile'):
            H.bind(fake.hil_profile(other_build))
        self.assertEqual((H.P, H.B.P), (None, self.BP))

    def test_bind_refuses_disagreeing_profile_tables(self):
        self.patch(H, 'P', None)
        for kw, why in (({'RESTORE_TEST': {'device': 'inout', 'host': 'info'}}, "runs 'inout', not the first"),
                        ({'RESTORE_TEST': {'device': 'echo'}}, "RESTORE_TEST 'host' runs None"),
                        ({'TESTS': {'echo': 'echo', 'inout': 'inout', 'probe': 'probe'}}, 'union of ROLE_TESTS'),
                        ({'TEST_FUNCS': {'echo': lambda *a: (True, '')}}, 'TEST_FUNCS')):
            with self.subTest(kw=list(kw)), self.assertRaisesRegex(RuntimeError, why):
                H.bind(fake.hil_profile(self.BP, **kw))
            self.assertIsNone(H.P)

    def test_a_named_build_can_be_the_restoration_sketch(self):
        self.patch(H, 'P', None)
        self.patch(self.BP, 'HIL_SKETCHES', {**self.BP.HIL_SKETCHES, 'device': (
            {'echo_b': ('examples/Basic/echo', 'usb=b')}, *self.BP.HIL_SKETCHES['device'])})
        with self.assertRaisesRegex(RuntimeError, "runs 'echo', not the first HIL sketch 'echo_b'"):
            H.bind(fake.hil_profile(self.BP))
        H.bind(fake.hil_profile(self.BP, TESTS={**fake.hil_profile(self.BP).TESTS, 'echo': 'echo_b'}))
        self.assertEqual(H.restore_sketch('rig_ocd'), 'echo_b')
        seen = []
        with mock.patch.object(H, 'step', lambda name, board, image, test, *a: seen.append((image, test)) or
                               {'pass': True, 'detail': 'ok'}):
            H.restore('rig_ocd', {}, {'echo': 'echo image', 'echo_b': 'echo_b image'}, self.dir, None)
        self.assertEqual(seen, [('echo_b image', 'echo')])

    def test_budget_reserve_covers_the_restore(self):
        self.assertGreaterEqual(H.CLEANUP_RESERVE, H.FLASH_TIMEOUT + H.VERIFY_TIMEOUT + H.ENUM_TIMEOUT +
                                H.TEST_TIMEOUT)
        self.assertEqual(H.PENDING_KIND, 'arduino-hil')   # every library's older record, reported by each


class Roster(Base):
    def test_fake_roster_loads(self):
        self.assertEqual(sorted(H.load_roster(self.roster)), ['rig_esp', 'rig_host', 'rig_jlink', 'rig_ocd'])

    def test_refusals(self):
        esp_dbg = {'openocd': '-f board/esp32s3-builtin.cfg', 'tool': 'openocd-esp32', 'uid': 'M'}
        ftdi_dbg = {'openocd': '-f board/esp32s3-ftdi.cfg', 'tool': 'openocd-esp32', 'uid': '86666369'}
        usj_target = '-f interface/esp_usb_jtag.cfg -f target/esp32s3.cfg'
        shared = 'shares the DUT\'s PHY and needs a uids entry naming debug.uid'
        cases = (('rig_ocd', {'flasher': {'name': 'esptool', 'uid': 'x'}}, 'ESP chip profile'),
                 ('rig_ocd', {'flasher': {'name': 'pyocd', 'uid': 'x'}}, 'flasher must be'),
                 ('rig_host', {'arduino': {'tests': ['echo']}}, 'not host tests'),
                 ('rig_ocd', {'arduino': {'tests': ['info']}}, 'not device tests'),
                 ('rig_ocd', {'debug': None}, None),   # absent debug: no GDB route, admitted
                 ('rig_ocd', {'debug': 'x'}, 'debug must be an object'),
                 ('rig_ocd', {'debug': {'openocd': 'x', 'tool': 'pyocd'}}, 'debug.tool is openocd'),
                 ('rig_esp', {'debug': {'openocd': '-f x', 'tool': 'openocd-esp32'}}, 'debug.uid'),
                 ('rig_esp', {'debug': ftdi_dbg}, None),   # the S3's FTDI board cfg
                 ('rig_esp', {'debug': {**ftdi_dbg, 'vid_pid': '0x0403 0x6010'}}, 'debug route takes no vid_pid'),
                 ('rig_esp', {'debug': {**ftdi_dbg, 'openocd': '-f board/esp32s2-kaluga-1.cfg'}},
                  r"rig_esp: debug: openocd_esp args '-f board/esp32s2-kaluga-1.cfg': want"),   # the provider's
                 ('rig_esp', {'debug': {**esp_dbg, 'vid_pid': '0x303a 0x1001'}}, 'debug route takes no vid_pid'),
                 ('rig_esp', {'debug': {**esp_dbg, 'openocd': '-f board/esp32p4-builtin.cfg'}},
                  'debug route is an esp32p4, the board is an esp32s3'),
                 ('rig_ocd', {'debug': esp_dbg}, 'debug route is an esp32s3, the board has no ESP chip profile'),
                 ('rig_esp', {'debug': {**esp_dbg, 'openocd': usj_target}}, shared),   # the same USJ as builtin
                 ('rig_esp', {'debug': esp_dbg}, shared),
                 *(('rig_esp', {'debug': {**ftdi_dbg, 'openocd': bad}}, 'rig_esp: debug: .*want a string')
                   for bad in (42, ['-f', 'board/esp32s3-ftdi.cfg'], {'f': 'x'})))
        for name, over, why in cases:
            path = fake.roster(self.dir / 'r.json', **{name: over})
            with self.subTest(name=name, over=over):
                if why is None:
                    H.load_roster(path)
                    continue
                with self.assertRaisesRegex(H.Refused, why):
                    H.load_roster(path)

    def test_a_malformed_arduino_field_is_refused(self):
        data = json.loads(self.roster.read_text())
        for value in (None, 'x', [], {'tests': None}, {'tests': 5}, {'tests': 'echo'}, {'tests': [{}]}):
            for b in data['boards']:
                if b['name'] == 'rig_ocd':
                    b['arduino'] = value
            self.roster.write_text(json.dumps(data))
            with self.subTest(value=value), self.assertRaisesRegex(H.Refused, 'rig_ocd: arduino'):
                H.load_roster(self.roster)
        H.load_roster(fake.roster(self.roster, rig_ocd={'arduino': None}))   # absent

    def test_a_roster_nested_too_deep_is_refused(self):
        text = self.roster.read_text()
        for depth in (900, 100000):   # past copy.deepcopy's limit, past the JSON parser's
            self.roster.write_text(text.replace('{', '{"x": ' + '[' * depth + ']' * depth + ', ', 1))
            with self.subTest(depth=depth), self.assertRaisesRegex(H.Refused, r'roster .*ci\.json: '):
                H.load_roster(self.roster)

    def test_a_host_board_needs_the_profiles_host_step(self):
        del self.HP.step_host
        with self.assertRaisesRegex(H.Refused, 'rig_host: a host board, and this harness has no host step'):
            H.load_roster(self.roster)

    def test_a_board_without_a_rig_profile_refused(self):
        data = json.loads(self.roster.read_text())
        data['boards'].append({'name': 'dev_a', 'flasher': {'name': 'jlink'}})
        self.roster.write_text(json.dumps(data))
        with self.assertRaisesRegex(H.Refused, 'no rig profile'):
            H.load_roster(self.roster)

    def test_the_profiles_board_check_runs_last(self):
        seen = []

        def check_board(name, b, path):
            seen.append(name)
            if name == 'rig_host':
                raise H.Refused(f'roster {path}: {name}: no dev_attached')
        self.HP.check_board = check_board
        with self.assertRaisesRegex(H.Refused, 'rig_host: no dev_attached'):
            H.load_roster(self.roster)
        self.assertEqual(seen, ['rig_jlink', 'rig_ocd', 'rig_host'])

    def test_selection_drops_boards_without_a_requested_test(self):
        roster = H.load_roster(self.roster)
        self.assertEqual(H.selection(roster, ['rig_ocd', 'rig_host'], ['echo']), {'rig_ocd': ['echo']})
        self.assertEqual(H.selection(roster, ['rig_host'], None), {'rig_host': ['info']})
        self.assertEqual(H.selection(roster, None, None)['rig_ocd'], ['echo', 'inout'])
        with self.assertRaisesRegex(H.Refused, 'no selected board'):
            H.selection(roster, ['rig_host'], ['echo'])
        with self.assertRaisesRegex(H.Refused, 'not in the roster'):
            H.selection(roster, ['nope'], None)


class Admission(Base):
    def admit(self, rec, head='abc', status='', **kw):
        with mock.patch.object(H, 'git_identity', return_value=(head, status)):
            return H.admit(rec, 'rig_jlink', self.roster, self.dir / 'run', **kw)

    def test_good_record_copies_images(self):
        _, images = self.admit(self.record())
        self.assertEqual(Path(images['echo']['elf']).read_bytes(), b'elf')
        self.assertTrue(images['echo']['elf'].startswith(str(self.dir / 'run')))
        self.assertEqual((images['echo']['vidPid'], images['echo']['hex']), ('1234:5678', None))
        self.assertEqual(images['echo']['fqbn'], json.loads(self.record().read_text())['fqbn'])   # no per-sketch one

    def test_record_admission_hashes_the_agentrc_closure_once(self):
        rec = json.loads(self.record().read_text())
        with mock.patch.object(H.B.agentrc_source, 'sha256', wraps=H.B.agentrc_source.sha256) as hashes:
            self.assertEqual(H.record_problems(rec, 'rig_jlink', 'abc', False, 'HEAD'), [])
        self.assertEqual(hashes.call_count, len(self.agentrc['files']))

    def test_admission_needs_no_core_installation_on_the_rig(self):
        missing = self.dir / 'build-machine/core'
        self.assertFalse(missing.exists())
        platform = {'id': 'vend:arch', 'version': '1.0', 'install_dir': str(missing),
                    'git': {'commit': 'a' * 40, 'dirty': True, 'content': 'b' * 64}}
        path = self.record(platform=platform)
        rec = json.loads(path.read_text())
        self.assertEqual(H.record_problems(rec, 'rig_jlink', 'abc', False, 'staged tree'), [])
        admitted, images = self.admit(path, manifest={'head': 'abc'})
        self.assertEqual(admitted['platform'], platform)
        self.assertEqual(Path(images['echo']['elf']).read_bytes(), b'elf')
        (self.root / 'build/hil/rig_jlink/echo/echo.ino.elf').write_bytes(b'tampered')
        with self.assertRaisesRegex(H.Refused, 'changed since the record'):
            self.admit(path, manifest={'head': 'abc'})

    def test_two_named_builds_of_one_source_are_admitted_by_name(self):
        rec = self.record()
        data = json.loads(rec.read_text())
        rel = 'build/hil/rig_jlink/echo_b/echo.ino.elf'
        (self.root / rel).parent.mkdir(parents=True)
        (self.root / rel).write_bytes(b'elf b')
        data['sketches']['echo_b'] = {**data['sketches']['echo'], 'example': 'echo_b', 'source': 'examples/Basic/echo',
                                      'fqbn': 'f:usb=b', 'elf': rel, 'sha256': {rel: sha(b'elf b')}}
        rec.write_text(json.dumps(data))
        _, images = self.admit(rec)
        self.assertEqual({k: (Path(v['elf']).read_bytes(), Path(v['elf']).parent.name, v['fqbn'])
                          for k, v in images.items()},
                         {'echo': (b'elf', 'echo', 'f'), 'echo_b': (b'elf b', 'echo_b', 'f:usb=b')})

    def test_admission_sees_the_build_sides_worktree_status(self):
        # a core's dirty submodule hidden by an ignore setting: the build side reports it, admission refuses on it
        with mock.patch.object(H.B, 'worktree_status', return_value='~~ libraries/USB/nested\n'):
            self.assertEqual(H.git_identity()[1], '~~ libraries/USB/nested')
            with mock.patch.object(H, 'git_identity', return_value=('abc', H.B.worktree_status().strip())), \
                    self.assertRaisesRegex(H.Refused, 'changes since the record'):
                H.admit(self.record(), 'rig_jlink', self.roster, self.dir / 'run')

    def test_a_sketchs_own_fqbn_is_carried(self):
        rec = self.record()
        data = json.loads(rec.read_text())
        data['sketches']['echo']['fqbn'] = 'vend:arch:rig_jlink:usb=other'
        rec.write_text(json.dumps(data))
        _, images = self.admit(rec)
        self.assertEqual(images['echo']['fqbn'], 'vend:arch:rig_jlink:usb=other')

    def test_refusals(self):
        rec = self.record()
        (self.root / 'build/hil/rig_jlink/echo/echo.ino.elf').write_bytes(b'tampered')
        with self.assertRaisesRegex(H.Refused, 'changed since the record'):
            self.admit(rec)
        for over, why in (({'board': 'rig_ocd'}, 'not rig_jlink'),
                          ({'experimental': True}, 'experimental'),
                          ({'source': {'head': 'old'}}, 'built at old, the checkout is at abc: rebuild'),
                          ({'roster': {'sha256': '0'}}, 'changed since the record was built'),
                          ({'role': 'host'}, 'a host record, rig_jlink is a device board'),
                          ({'kind': 'other'}, 'not a version 3'),
                          ({'version': 2}, 'not a version 3 arduino-hil-build record: rebuild it with the build '
                                           'contract\'s --record'),
                          ({'library': 'Other Library'}, 'it is a Other Library record, this harness is Fake USB '
                                                         'Library\'s')):
            with self.subTest(over=over), self.assertRaisesRegex(H.Refused, why):
                self.admit(self.record(**over))

    def test_contract_file_drift_refused(self):
        rec = self.record()
        (self.root / 'contract/check.py').write_text('# edited\n')
        with self.assertRaisesRegex(H.Refused, r"the contract files \['contract/check.py'\] differ from the ones it "
                                               r"was built with: rebuild it"):
            self.admit(rec)
        (self.root / 'contract/check.py').write_text('# the build profile\n')
        self.admit(rec)
        (self.root / 'contract/pin.json').unlink()   # a file gone counts as differing too
        with self.assertRaisesRegex(H.Refused, 'contract/pin.json'):
            self.admit(rec)

    def test_agentrc_drift_refused(self):
        rec = self.record()
        data = json.loads(rec.read_text())
        self.assertEqual(data['agentrc'], {'commit': 'a' * 40, 'sha256': self.agentrc['sha256']})   # portable form
        lock = self.agentrc['root'] / 'skills/hil/scripts/hil_lock.py'
        loaded = lock.read_text()
        lock.write_text('# another agentrc\n')
        with self.assertRaisesRegex(H.Refused, 'agentrc skills/hil/scripts/hil_lock.py changed since this process '
                                               'loaded it; rerun'):
            self.admit(rec)
        lock.write_text(loaded)
        self.agentrc['commit'] = 'b' * 40   # another commit with the same closure: the files decide
        self.admit(rec)
        other = {**data['agentrc']['sha256'], 'skills/hil/scripts/hil_lock.py': '0' * 64}
        rec.write_text(json.dumps({**data, 'agentrc': {'commit': 'c' * 40, 'sha256': other}}))
        with self.assertRaisesRegex(H.Refused, f'it was built with agentrc {"c" * 12}, this run loads {"b" * 12} '
                                               r'\(files differ: skills/hil/scripts/hil_lock.py\): rebuild it'):
            self.admit(rec)
        rec.write_text(json.dumps({**data, 'agentrc': {'commit': 'a' * 40, 'files': data['agentrc']['sha256']}}))
        with self.assertRaisesRegex(H.Refused, 'it binds no agentrc identity: rebuild it'):   # an older record
            self.admit(rec)

    def test_image_must_match_the_flasher(self):
        rec = self.record()
        data = json.loads(rec.read_text())
        data['sketches']['echo']['image'] = 'elf'
        rec.write_text(json.dumps(data))
        with self.assertRaisesRegex(H.Refused, 'a jlink board flashes the hex'):
            self.admit(rec)

    def test_dirty_checkout_refused(self):
        with self.assertRaisesRegex(H.Refused, 'changes since'):
            self.admit(self.record(), status=' M src/fake.h')

    def test_experimental_allowed_for_flash(self):
        self.admit(self.record(experimental=True), status=' M src/fake.h', experimental_ok=True)   # dirty tree
        with self.assertRaisesRegex(H.Refused, 'rebuild'):
            self.admit(self.record(experimental=True, source={'head': 'other'}), experimental_ok=True)

    def test_staged_head_must_match_manifest(self):
        rec = self.record()
        with self.assertRaisesRegex(H.Refused, 'the staged tree is at zzz'):
            self.admit(rec, manifest={'head': 'zzz'})
        self.admit(rec, head=None, manifest={'head': 'abc'})

    def test_staged_manifest_digest_mismatch(self):
        m = self.dir / 'manifest.json'
        m.write_text(json.dumps({'head': 'abc', 'files': {'src/fake.h': sha(b'y')}}))
        with self.assertRaisesRegex(H.Refused, 'differ from the manifest'):
            H.verify_staged(m)
        m.write_text(json.dumps({'head': 'abc', 'files': {'src/fake.h': sha((self.root / 'src/fake.h').read_bytes())}}))
        self.assertEqual(H.verify_staged(m)['head'], 'abc')

    def test_staged_paths_outside_the_tree_or_through_links_are_refused_before_hashing(self):
        """agentrc#472: the check every staged run (hil_remote's, CI's) goes through, not only CI admission."""
        m = self.dir / 'manifest.json'
        good = {'src/fake.h': sha((self.root / 'src/fake.h').read_bytes())}
        outside = self.dir / 'outside'
        outside.mkdir()
        (outside / 'fake.h').write_bytes((self.root / 'src/fake.h').read_bytes())
        (self.root / 'parent-link').symlink_to(outside, target_is_directory=True)
        (self.root / 'file-link.h').symlink_to(self.root / 'src/fake.h')
        digest = good['src/fake.h']
        cases = {'/etc/passwd': 'outside', '../escape': 'outside', 'src/../../escape': 'outside',
                 'C:/x': 'outside', 'C:x': 'outside', '\\\\host\\share\\x': 'outside', '..\\escape': 'outside',
                 '': 'outside', 'parent-link/fake.h': 'through links', 'file-link.h': 'through links'}
        hashed = mock.Mock(side_effect=AssertionError('hashed before the path check'))
        for rel, why in cases.items():
            with self.subTest(rel=rel), mock.patch.object(H.B, 'sha256', hashed):
                m.write_text(json.dumps({'head': 'abc', 'files': {**good, rel: digest}}))
                with self.assertRaisesRegex(H.Refused, why):
                    H.verify_staged(m)
        for files in ([], {'src/fake.h': 7}, None):
            with self.subTest(files=files):
                m.write_text(json.dumps({'head': 'abc', 'files': files}))
                with self.assertRaisesRegex(H.Refused, 'malformed|no JSON object'):
                    H.verify_staged(m)
        m.write_text(json.dumps({'head': 'abc', 'files': good}))
        self.assertEqual(H.verify_staged(m)['files'], good)

    def test_record_problems_without_a_head_skip_the_head_check(self):
        rec = json.loads(self.record(source={'head': 'old'}).read_text())
        self.assertEqual(H.record_problems(rec, 'rig_jlink', None, False, 'HEAD'), [])


class Identity(Base):
    def test_the_dut_is_its_serial_at_whatever_bus_port(self):
        ocd = self.board('rig_ocd')
        for busport, ino in (('21-1.3', 1), ('21-1.4', 2)):   # replugged elsewhere between two operations
            with self.subTest(busport):
                dev = {'busport': busport, 'ino': ino, 'serial': 'OUID'}
                self.A.usb.usb_scan.return_value = [dev]
                self.assertEqual(H.dut_devices('239a:cafe', ocd), [dev])
                self.assertEqual(self.A.usb.usb_scan.call_args[1], {'vid_pid': ('239a', 'cafe'), 'serial': 'OUID'})
                self.assertEqual(H.enumeration_of('239a:cafe', ocd), ino)
        self.assertEqual(H.dut_name(ocd), 'with serial OUID')
        self.A.usb.usb_devices.assert_not_called()

    def test_two_devices_with_the_duts_serial_are_refused(self):
        devs = [{'busport': '21-1.3', 'ino': 1, 'serial': 'OUID'}, {'busport': '21-1.4', 'ino': 2, 'serial': 'ouid'}]
        self.A.usb.usb_scan.return_value = devs
        ocd = self.board('rig_ocd')
        with self.assertRaisesRegex(H.DuplicateSerial, r"2 239a:cafe devices carry the DUT's serial OUID, at "
                                                       r"\['21-1.3', '21-1.4'\]"):
            H.dut_devices('239a:cafe', ocd)
        image = {'vidPid': '239a:cafe'}
        with mock.patch.object(H, 'flash') as flash:
            why, detached, dev = H.flash_and_enumerate('rig_ocd', ocd, image, self.dir, mock.Mock())
        flash.assert_not_called()   # refused before the board is touched
        self.assertEqual((why[:12], detached, dev), ('not flashed:', '', None))
        scans = iter([[devs[0]]] + [devs] * 5)   # a second board with the serial shows up after the flash
        self.A.usb.usb_scan.side_effect = lambda **k: next(scans)
        with mock.patch.object(H, 'flash', return_value=''), mock.patch.object(H, 'detach', return_value='n/a'):
            why, detached, dev = H.flash_and_enumerate('rig_ocd', ocd, image, self.dir, mock.Mock())
        self.assertEqual((why.split(':')[0], detached, dev), ('flashed, then 2 239a', 'n/a', None))

    def test_wait_enumerated_takes_a_new_enumeration_stable_for_a_second(self):
        now = [0.0]

        def tick():
            now[0] += 0.25
            return now[0]
        seq = iter([[{'ino': 1}], [{'ino': 2}], [{'ino': 2}, {'ino': 3}]] + [[{'ino': 3}]] * 20)
        with mock.patch.object(H, 'dut_devices', lambda *a: next(seq)), mock.patch.object(H.time, 'sleep'), \
                mock.patch.object(H.time, 'monotonic', tick):
            self.assertEqual(H.wait_enumerated('1:2', {}, 1), {'ino': 3})
        with mock.patch.object(H, 'dut_devices', lambda *a: [{'ino': 1}]), mock.patch.object(H.time, 'sleep'), \
                mock.patch.object(H.time, 'monotonic', tick):
            self.assertIsNone(H.wait_enumerated('1:2', {}, 1))   # only the old enumeration

    def test_the_debug_adapter_is_located_by_its_serial_at_launch(self):
        """No roster port: the provider resolves the USJ or FTDI adapter's bus-port from debug.uid (its tests have the
        cases)."""
        esp = self.A.esp()
        esp.find_openocd.return_value = {'exe': '/o/bin/openocd', 'scripts': '/o/scripts'}
        esp.adapter_location.return_value = '11-1.2'
        self.A.esp = lambda: esp
        H.esp_openocd({'uid': '60:55:F9', 'openocd': '-f board/esp32s3-builtin.cfg', 'tool': 'openocd-esp32'},
                      'esp32s3')
        esp.adapter_location.assert_called_once_with('60:55:F9', ['board/esp32s3-builtin.cfg'])
        esp.admit.assert_called_once()   # the cfgs it admitted locate the adapter, no second admission
        esp.adapter_location.side_effect = RuntimeError('USJ serial 60:55:F9: no 303a:1001 with that serial')
        with self.assertRaisesRegex(RuntimeError, 'no 303a:1001 with that serial'):
            H.esp_openocd({'uid': '60:55:F9', 'openocd': '-f board/esp32s3-builtin.cfg', 'tool': 'openocd-esp32'},
                          'esp32s3')

    def test_probe_presence(self):
        usb = self.A.usb
        usb.jlink_serial_candidates = lambda uid, serials: [k for k, v in serials.items() if v.lstrip('0') == uid]
        usb.usb_scan.return_value = [{'busport': '11-2.4', 'serial': '000000123456'}]
        self.assertEqual(H.probe_present({'name': 'jlink', 'uid': '123456'}), '')
        self.assertEqual(usb.usb_scan.call_args[1], {'vid': '1366'})
        usb.usb_scan.return_value = []
        self.assertIn('not on this host', H.probe_present({'name': 'jlink', 'uid': '123456'}))
        usb.usb_scan.return_value = [{'busport': '21-1.4', 'serial': 'E66'}, {'busport': '21-1.5', 'serial': 'E66'}]
        self.assertIn('ambiguous', H.probe_present(self.board('rig_ocd')['flasher']))
        self.assertEqual(usb.usb_scan.call_args[1], {'vid_pid': ('2e8a', '000c'), 'serial': 'E66'})


class Esp(Base):
    def image(self, segments=2):
        d = self.dir / 'img'
        d.mkdir(exist_ok=True)
        (d / 'flash_args').write_text('--flash-mode dio\n0x0 b.bin\n0x10000 a.bin\n')
        return {'dir': str(d), 'chip': 'esp32s3', 'segments': [[0, 'b.bin'], [0x10000, 'a.bin']][:segments],
                'elf': str(d / 'a.elf'), 'vidPid': '303a:1001'}

    def test_flash_runs_flash_args_and_counts_verified_images(self):
        f = self.A.flash
        f.esptool_input_problem.return_value, f.esptool_problem.return_value = '', ''
        f.esptool_port.return_value, f.esptool_runtime.return_value = '/dev/ttyUSB1', {'exe': '/opt/esptool'}
        f.flash_esptool.return_value = mock.Mock(stdout='Hash of data verified.\nHash of data verified.\n', stderr='')
        tracker = mock.Mock()
        flasher = self.board('rig_esp')['flasher']
        self.assertEqual(H.flash(flasher, self.image(), self.dir, tracker), '')
        kw = f.flash_esptool.call_args[1]
        self.assertEqual((kw['chip'], kw['port'], kw['flash_args'], kw['esptool']),
                         ('esp32s3', '/dev/ttyUSB1', '--flash-mode dio 0x0 b.bin 0x10000 a.bin', '/opt/esptool'))
        f.flash_esptool.return_value.stdout = 'Hash of data verified.\n'
        self.assertEqual(H.flash(flasher, self.image(), self.dir, tracker), 'esptool verified 1 of 2 images')
        f.esptool_problem.return_value = "exit 0, but the output says 'Chip was NOT reset'"
        self.assertIn('NOT reset', H.flash(flasher, self.image(), self.dir, tracker))
        f.esptool_input_problem.return_value = 'flash_args names b.bin, which is missing'
        f.flash_esptool.reset_mock()
        self.assertIn('esptool inputs', H.flash(flasher, self.image(), self.dir, tracker))
        f.flash_esptool.assert_not_called()
        f.esptool_input_problem.return_value, f.esptool_port.side_effect = '', RuntimeError('want one link')
        self.assertIn('want one link', H.flash(flasher, self.image(), self.dir, tracker))

    def test_probe_presence_and_reset_through_the_bridge(self):
        flasher = {'name': 'esptool', 'uid': '3ea6'}
        self.A.flash.esptool_port.side_effect = RuntimeError('found none')
        self.assertEqual(H.probe_present(flasher), 'found none')
        self.A.flash.esptool_port.side_effect, self.A.flash.esptool_port.return_value = None, '/dev/ttyUSB1'
        self.assertEqual(H.probe_present(flasher), '')
        self.A.flash.esptool_runtime.return_value, self.A.flash.esptool_problem.return_value = {'exe': 'e'}, ''
        self.assertEqual(H.reset(flasher, mock.Mock()), '')
        self.assertEqual(self.A.flash.reset_esptool.call_args[1]['port'], '/dev/ttyUSB1')
        H.reset(flasher, mock.Mock())
        self.assertEqual(self.A.flash.esptool_runtime.call_count, 1)   # identity once per invocation
        self.assertEqual(self.A.flash.esptool_port.call_count, 4)      # the tty afresh each time

    def test_gdb_runs_espressif_openocd_on_the_usb_serial_jtag(self):
        which = mock.patch.object(H.shutil, 'which', return_value='/usr/local/bin/xtensa-esp32s3-elf-gdb')
        which.start()
        self.addCleanup(which.stop)
        esp = self.A.esp()
        esp.find_openocd.return_value = {'exe': '/o/bin/openocd', 'scripts': '/o/scripts'}
        self.A.esp = lambda: esp
        esp.adapter_location.return_value = '11-1.2'
        board = {**self.board('rig_esp'), 'debug': {'openocd': '-f board/esp32s3-builtin.cfg', 'tool': 'openocd-esp32',
                                                    'uid': '60:55:F9'}}
        pipe = shlex.split(H.gdb_argv('rig_esp', board, 'fw.elf', [])[4].removeprefix('target extended-remote | '))
        esp.adapter_location.assert_called_once_with('60:55:F9', ['board/esp32s3-builtin.cfg'])
        self.assertEqual(esp.admit.call_args[0][0], {'name': 'openocd_esp', 'uid': '60:55:F9',
                                                     'args': '-f board/esp32s3-builtin.cfg'})
        self.assertEqual(esp.find_openocd.call_args[0][0], 'openocd-esp32')
        esp.check_cfgs.assert_called_once_with('esp32s3', ['board/esp32s3-builtin.cfg'], '/o/scripts')
        flash_size, board_cfg = pipe.index('set ESP_FLASH_SIZE 0'), pipe.index('/o/scripts/board/esp32s3-builtin.cfg')
        self.assertEqual(pipe[:3], ['/o/bin/openocd', '-s', '/o/scripts'])
        self.assertLess(flash_size, board_cfg)   # read when the target cfg is sourced
        self.assertEqual(pipe[board_cfg + 1:board_cfg + 5], ['-c', 'adapter usb location 11-1.2',
                                                             '-c', 'adapter serial 60:55:F9'])
        self.assertFalse(any('vid_pid' in w for w in pipe))
        self.assertIn('tcl port disabled', pipe)
        self.assertIn('foreach t [target names] { $t configure -event gdb-detach { resume } }', pipe)
        esp.admit.side_effect = None
        esp.admit.return_value = ('esp32p4', ['board/esp32p4-builtin.cfg'])
        with self.assertRaisesRegex(ValueError, 'names esp32p4'):
            H.gdb_argv('rig_esp', board, 'fw.elf', [])

    def test_gdb_runs_espressif_openocd_on_an_ftdi_adapter(self):
        which = mock.patch.object(H.shutil, 'which', return_value='/usr/local/bin/xtensa-esp32s3-elf-gdb')
        which.start()
        self.addCleanup(which.stop)
        esp = self.A.esp()
        esp.find_openocd.return_value = {'exe': '/o/bin/openocd', 'scripts': '/o/scripts'}
        esp.adapter_location.return_value = '1-4.2'
        self.A.esp = lambda: esp
        argv = H.gdb_argv('rig_esp', self.board('rig_esp'), 'fw.elf', [])   # the fixture's route: the Metro's FTDI
        pipe = shlex.split(argv[4].removeprefix('target extended-remote | '))
        self.assertEqual(argv[0], 'xtensa-esp32s3-elf-gdb')
        self.assertEqual(esp.admit.call_args[0][0], {'name': 'openocd_esp', 'uid': '86666369',
                                                     'args': '-f board/esp32s3-ftdi.cfg'})
        esp.adapter_location.assert_called_once_with('86666369', ['board/esp32s3-ftdi.cfg'])
        esp.check_cfgs.assert_called_once_with('esp32s3', ['board/esp32s3-ftdi.cfg'], '/o/scripts')
        board_cfg = pipe.index('/o/scripts/board/esp32s3-ftdi.cfg')
        self.assertLess(pipe.index('set ESP_FLASH_SIZE 0'), board_cfg)
        self.assertEqual(pipe[board_cfg + 1:board_cfg + 5], ['-c', 'adapter usb location 1-4.2',
                                                             '-c', 'adapter serial 86666369'])

    def test_gdb_on_an_espressif_route_is_the_chips(self):
        esp = self.A.esp()
        esp.find_openocd.return_value = {'exe': '/o/bin/openocd', 'scripts': '/o/scripts'}
        self.A.esp = lambda: esp
        board = self.board('rig_esp')
        esp.admit.side_effect = None
        for chip, gdb in (('esp32s3', 'xtensa-esp32s3-elf-gdb'), ('esp32', 'xtensa-esp32-elf-gdb'),
                          ('esp32p4', 'riscv32-esp-elf-gdb'), ('esp32c6', 'riscv32-esp-elf-gdb')):
            esp.admit.return_value = (chip, [f'board/{chip}-builtin.cfg'])
            with self.subTest(chip), mock.patch.dict(H.B.P.BOARDS['rig_esp'], chip=chip), \
                    mock.patch.object(H.shutil, 'which', return_value=f'/usr/local/bin/{gdb}'):
                self.assertEqual(H.gdb_argv('rig_esp', board, 'fw.elf', [])[0], gdb)
        with mock.patch.object(H.shutil, 'which', return_value=None), \
                self.assertRaisesRegex(RuntimeError, 'xtensa-esp32s3-elf-gdb, the esp32s3 gdb, is not on PATH'):
            esp.admit.return_value = ('esp32s3', ['board/esp32s3-builtin.cfg'])
            H.gdb_argv('rig_esp', board, 'fw.elf', [])
        esp.admit.return_value = ('esp32c2', ['board/esp32c2-builtin.cfg'])
        with mock.patch.dict(H.B.P.BOARDS['rig_esp'], chip='esp32c2'), \
                self.assertRaisesRegex(RuntimeError, 'no Espressif gdb listed for esp32c2'):
            H.gdb_argv('rig_esp', board, 'fw.elf', [])

    def test_flash_names_what_the_flasher_wrote(self):
        image = {'elf': '/r/echo.ino.elf', 'hex': '/r/echo.ino.hex', 'segments': [[0, 'a'], [1, 'b']], 'uid': 'JUID'}
        self.assertEqual([H.written({'name': n}, image) for n in ('openocd', 'jlink', 'esptool')],
                         ['echo.ino.elf', 'echo.ino.hex', '2 flash_args images'])
        dev = {'busport': '9-1.4', 'devnum': 95, 'ino': 3, 'after': 1.9}
        with mock.patch.object(H, 'flash_and_enumerate', return_value=('', 'n/a', dev)):
            row = H.flash_only('rig_jlink', self.board('rig_jlink'), {**image, 'vidPid': '1234:5678'}, self.dir, None)
        self.assertEqual((row['detail'], row['device']), ('flashed echo.ino.hex; enumerated as 1234:5678 at 9-1.4',
                                                          {'busport': '9-1.4', 'devnum': 95, 'after': 1.9}))
        with mock.patch.object(H, 'flash_and_enumerate', return_value=('', 'n/a', None)):
            row = H.flash_only('rig_jlink', self.board('rig_jlink'), {**image, 'vidPid': '1234:5678'}, self.dir, None)
        self.assertEqual(row['pass'], True)
        self.assertIn('the image may not run USB', row['detail'])
        with mock.patch.object(H, 'flash', return_value=''):
            row = H.flash_only('rig_host', self.board('rig_host'), image, self.dir, None)
        self.assertEqual(row, {'pass': True, 'detail': 'flashed echo.ino.elf (a host board: read its console)'})

    def test_admit_carries_the_flash_inputs(self):
        b = self.root / 'build/hil/rig_esp/echo'
        b.mkdir(parents=True)
        files = {'echo.ino.elf': b'elf', 'flash_args': b'--x y\n0x0 a.bin\n', 'a.bin': b'app'}
        for n, data in files.items():
            (b / n).write_bytes(data)
        rel = 'build/hil/rig_esp/echo/'
        path = self.record(board='rig_esp', chip='esp32s3', sketches={'echo': {
            'image': 'esptool', 'elf': rel + 'echo.ino.elf', 'hex': None, 'vidPid': '303a:1001',
            'segments': [[0, 'a.bin']], 'sha256': {rel + n: sha(d) for n, d in files.items()}}})
        with mock.patch.object(H, 'git_identity', return_value=('abc', '')):
            _, images = H.admit(path, 'rig_esp', self.roster, self.dir / 'run')
        img = images['echo']
        self.assertEqual((img['chip'], img['segments']), ('esp32s3', [[0, 'a.bin']]))
        self.assertEqual(sorted(p.name for p in Path(img['dir']).iterdir()), sorted(files))


class OpenocdEsp(Base):
    """An openocd_esp board: agentrc's provider (A.esp()) stubbed, its receipt helpers real."""
    USJ = {'name': 'openocd_esp', 'uid': '7C:DF:A1:00:00:01', 'args': '-f board/esp32s3-builtin.cfg'}

    def setUp(self):
        super().setUp()
        self.esp = self.A.esp.return_value
        self.esp.is_ftdi.return_value = False
        self.esp.CLEANUP_TIMEOUT, self.esp.BOOT_SETTLE = 30, 1.0
        real = REAL.esp()
        self.esp.receipt_kind, self.esp.describe = real.receipt_kind, real.describe
        self.esp.pending_entries.return_value = {'receipts': [], 'retained': [], 'unrecheckable': []}
        self.esp.segments_from_flash_args.return_value = ['segments']
        self.esp.read_security.return_value = self.op(serial=self.USJ['uid'])
        self.esp.flash_openocd_esp.return_value = self.op()
        self.esp.reset_openocd_esp.return_value = self.op()
        self.A.flash.esptool_runtime.return_value = {'exe': '/opt/esptool'}
        self.roster = fake.roster(self.root / 'test/hil/ci.json', rig_esp={'flasher': self.USJ})
        (self.dir / 'run').mkdir()
        self.tracker = H.Tracker(self.dir / 'run')

    @staticmethod
    def op(cleanup='done', rc=0, receipts=(), **kw):
        return mock.Mock(cleanup=cleanup, returncode=rc, receipts=list(receipts), session={'failure': 'boom'}, **kw)

    def session_receipt(self, closed, cleanup='done'):
        return write_session_receipt(self.dir / f'receipt-{closed}-{cleanup}.json', closed, cleanup)

    def left(self, receipts=(), retained=()):
        """What the provider lists in the probe's pending record for an Operation not proven ended."""
        self.esp.pending_entries.return_value = {'receipts': list(receipts), 'retained': list(retained),
                                                 'unrecheckable': []}

    def image(self):
        return {'dir': str(self.dir / 'img'), 'chip': 'esp32s3', 'segments': [[0, 'b.bin']], 'vidPid': '303a:1001'}

    def flash(self, flasher=None):
        return H.flash(flasher or self.USJ, self.image(), self.dir / 'run', self.tracker)

    def test_the_roster_admits_an_openocd_esp_board_by_its_provider(self):
        self.assertEqual(self.board('rig_esp')['flasher'], self.USJ)
        self.esp.admit.assert_any_call(self.USJ)
        self.assertEqual(H.B.IMAGE_KIND['openocd_esp'], 'esptool')

    def test_roster_refusals(self):
        for name, entry, setup, why in (
                ('rig_esp', {}, lambda: setattr(self.esp.admit, 'side_effect', ValueError('args refused')),
                 'rig_esp: args refused'),
                ('rig_esp', {}, lambda: setattr(self.esp.admit, 'side_effect', lambda f: ('esp32p4', [])),
                 'route is an esp32p4, the board is an esp32s3'),
                ('rig_ocd', {'flasher': self.USJ}, lambda: None, 'ESP chip profile')):
            with self.subTest(why=why):
                self.esp.admit.side_effect = REAL.esp().admit
                setup()
                roster = fake.roster(self.dir / 'r.json', **{name: {'flasher': self.USJ, **entry}})
                with self.assertRaisesRegex(H.Refused, why):
                    H.load_roster(roster)

    def test_a_usj_flash_reads_the_security_state_then_runs_one_session(self):
        self.assertEqual(self.flash(), '')
        args, kw = self.esp.segments_from_flash_args.call_args
        self.assertEqual((args, kw['config_env'], kw['timeout'], kw['run'], kw['esptool']),
                         ((str(self.dir / 'img'), 'esp32s3'), False, H.VERIFY_TIMEOUT, self.tracker.run,
                          '/opt/esptool'))
        workdir = str(self.dir / 'run/openocd_esp')
        args, kw = self.esp.read_security.call_args
        self.assertEqual((args, kw['chip'], kw['workdir'], kw['retains_lock'], kw['esptool']),
                         ((self.USJ['uid'],), 'esp32s3', workdir, True, '/opt/esptool'))
        args, kw = self.esp.flash_openocd_esp.call_args
        self.assertEqual((args, kw['security'], kw['workdir'], kw['timeout'], kw['retains_lock']),
                         ((self.USJ, ['segments']), self.esp.read_security.return_value, workdir, H.FLASH_TIMEOUT,
                          True))
        self.assertTrue(Path(workdir).is_dir())
        self.assertEqual(H.written(self.USJ, self.image()), '1 flash_args images')

    def test_an_ftdi_route_reads_no_security_over_esptool(self):
        self.esp.is_ftdi.return_value = True
        self.assertEqual(self.flash(), '')
        self.esp.read_security.assert_not_called()
        self.assertIsNone(self.esp.flash_openocd_esp.call_args[1]['security'])

    def test_failures_name_why(self):
        self.esp.flash_openocd_esp.return_value = self.op(rc=1)
        self.assertEqual(self.flash(), 'openocd_esp exit 1: boom')
        self.esp.flash_openocd_esp.side_effect = ValueError('segment leaves the bank')
        self.assertEqual(self.flash(), 'openocd_esp: segment leaves the bank')
        self.esp.flash_openocd_esp.reset_mock()
        self.esp.segments_from_flash_args.side_effect = ValueError('esptool would rewrite b.bin')
        self.assertEqual(self.flash(), 'openocd_esp segments: esptool would rewrite b.bin')
        self.esp.flash_openocd_esp.assert_not_called()
        self.assertEqual((self.tracker.unclean, self.tracker.pending), ('', []))

    def test_a_session_left_pending_is_retained_and_stops_the_board(self):
        receipt = self.session_receipt(False)
        self.esp.flash_openocd_esp.return_value = self.op(cleanup='pending', receipts=[receipt])
        self.left(retained=[receipt])
        with self.assertRaisesRegex(H.Unclean, 'openocd_esp: cleanup pending'):
            self.flash()
        self.esp.pending_entries.assert_called_with(self.USJ['uid'])
        self.assertEqual(self.tracker.pending, [{'retained': receipt}])
        self.assertEqual(H.cleanup_evidence(self.tracker.pending), {'receipts': [], 'retained': [receipt]})
        self.esp.segments_from_flash_args.reset_mock()
        with self.assertRaises(H.Unclean):
            self.flash()                                     # the task's latch: nothing more on the board
        self.esp.segments_from_flash_args.assert_not_called()

    def test_an_operation_ended_since_it_returned_stops_the_board_with_no_invented_evidence(self):
        self.esp.flash_openocd_esp.return_value = self.op(cleanup='pending', receipts=[self.session_receipt(True)])
        with self.assertRaisesRegex(H.Unclean, 'openocd_esp: cleanup pending'):
            self.flash()                                     # the record no longer lists it: pending_entries empty
        self.assertEqual(self.tracker.pending, [])

    def test_a_raised_operation_is_noted_and_an_interrupt_kept(self):
        receipt = self.session_receipt(False)
        self.left(retained=[receipt])
        for exc, raised in ((RuntimeError('lost'), H.Unclean), (KeyboardInterrupt(), KeyboardInterrupt)):
            with self.subTest(exc=type(exc).__name__):
                self.tracker = H.Tracker(self.dir / 'run')
                exc.operation = self.op(cleanup='pending', receipts=[receipt])
                self.esp.flash_openocd_esp.side_effect = exc
                with self.assertRaises(raised):
                    self.flash()
                self.assertEqual(self.tracker.pending, [{'retained': receipt}])

    def test_a_signal_as_the_operation_returns_waits_until_it_is_noted_and_logged(self):
        """A SIGINT landing after the provider returned a retained session, before the tracker noted it, still leaves
        the session pending and in the board's cleanup log."""
        self.A.process.InterruptHold = load_arduino_engine('skills/hil/scripts/hil_process.py').InterruptHold
        prev = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, prev)
        receipt = self.session_receipt(False)
        self.esp.reset_openocd_esp.return_value = self.op(cleanup='pending', receipts=[receipt])
        self.left(retained=[receipt])
        note_op = H.Tracker.note_op

        def late_signal(tracker, op, uid):
            signal.raise_signal(signal.SIGINT)
            note_op(tracker, op, uid)
        args = argparse.Namespace(board='rig_esp', cmd='reset', roster=str(self.roster), staged=None)
        ops = {'reset': lambda args, board, run_dir, tracker, manifest: {'pass': not H.reset(board['flasher'],
                                                                                              tracker)}}
        with mock.patch.object(H.Tracker, 'note_op', late_signal), mock.patch.object(H, 'OPS', ops), \
                mock.patch.object(H, 'legacy_pending', return_value=''):
            try:
                out, code, interrupt = H._session_op(args, self.dir / 'manual')
            except KeyboardInterrupt:
                self.fail('the interrupt unwound past the retained session before it was noted')
        self.assertIsInstance(interrupt, KeyboardInterrupt)
        self.assertEqual((code, out['survivors']), (4, [{'retained': receipt}]))
        self.assertEqual(self.lock.retained, [(['rig_esp'], [receipt])])

    def test_a_signal_after_the_provider_listed_its_operation_takes_the_record(self):
        """A SIGINT landing after the provider listed a retained session and released its own hold, before call()
        returned, carries no Operation: the probe's pending record stands for it."""
        self.A.process.InterruptHold = load_arduino_engine('skills/hil/scripts/hil_process.py').InterruptHold
        prev = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, prev)
        receipt = self.session_receipt(False)
        self.left(retained=[receipt])
        self.esp.pending_refusal.side_effect = ['', 'USJ 7C:DF: 1 operation not proven ended']

        def listed_then_signalled(*a, **kw):
            signal.raise_signal(signal.SIGINT)
            return self.op(cleanup='pending', receipts=[receipt])
        self.esp.reset_openocd_esp.side_effect = listed_then_signalled
        args = argparse.Namespace(board='rig_esp', cmd='reset', roster=str(self.roster), staged=None)
        ops = {'reset': lambda args, board, run_dir, tracker, manifest: {'pass': not H.reset(board['flasher'],
                                                                                              tracker)}}
        with mock.patch.object(H, 'OPS', ops), mock.patch.object(H, 'legacy_pending', return_value=''):
            try:
                out, code, interrupt = H._session_op(args, self.dir / 'manual')
            except KeyboardInterrupt:
                self.fail('the interrupt unwound past the listed session with no survivor')
        self.assertIsInstance(interrupt, KeyboardInterrupt)
        self.assertEqual((code, out['survivors']), (4, [{'retained': receipt}]))
        self.assertEqual(self.lock.retained, [(['rig_esp'], [receipt])])

    def test_a_security_read_left_pending_starts_no_session(self):
        tracked = {'token': 't', 'supervisor': 1, 'lock': '/l', 'record': '/r'}
        self.esp.read_security.return_value = self.op(cleanup='pending', receipts=[tracked])
        self.left(receipts=[tracked])
        with self.assertRaises(H.Unclean):
            self.flash()
        self.esp.flash_openocd_esp.assert_not_called()
        self.assertEqual((self.tracker.pending, self.tracker.receipts), ([{'receipt': tracked}], [tracked]))

    def test_an_error_carrying_no_operation_takes_the_record(self):
        """An OSError raised after the provider listed its child (read_security's temporary directory cleanup) carries
        no Operation: the probe's pending record stands for it."""
        tracked = {'token': 't', 'supervisor': 1, 'lock': '/l', 'record': '/r'}
        self.left(receipts=[tracked])
        self.esp.pending_refusal.side_effect = ['', 'USJ 7C:DF: 1 operation not proven ended']
        self.esp.read_security.side_effect = OSError('rmdir hil_security_x')
        with self.assertRaises(OSError):
            self.flash()
        self.esp.flash_openocd_esp.assert_not_called()
        self.assertEqual((self.tracker.unclean, self.tracker.pending),
                         ('USJ 7C:DF: 1 operation not proven ended', [{'receipt': tracked}]))

    def test_a_merge_left_pending_starts_no_provider_operation(self):
        def merge(*a, **kw):
            self.tracker.unclean = 'esptool: cleanup pending'
            return ['segments']
        self.esp.segments_from_flash_args.side_effect = merge
        with self.assertRaisesRegex(H.Unclean, 'esptool: cleanup pending'):
            self.flash()
        self.esp.read_security.assert_not_called()
        self.esp.flash_openocd_esp.assert_not_called()

    def test_a_pending_record_latches_the_board_with_its_evidence(self):
        receipt, tracked = self.session_receipt(False), {'token': 't', 'supervisor': 1, 'lock': '/l', 'record': '/r'}
        self.esp.pending_refusal.return_value = 'USJ 7C:DF: 1 operation not proven ended'
        self.esp.pending_entries.return_value = {'receipts': [tracked], 'retained': [receipt],
                                                 'unrecheckable': [{'unreceipted': 'a flash'}]}
        with self.assertRaisesRegex(H.Unclean, 'not proven ended'):
            self.flash()
        self.esp.segments_from_flash_args.assert_not_called()
        self.assertEqual(self.tracker.pending, [{'receipt': tracked}, {'retained': receipt},
                                                {'receipt': {'unrecheckable': 'an operation that left no receipt: '
                                                                              'a flash'}}])
        self.esp.pending_refusal.return_value = ''            # the record cleared since: the task's latch holds
        with self.assertRaises(H.Unclean):
            H.reset(self.USJ, self.tracker)
        self.esp.reset_openocd_esp.assert_not_called()
        self.tracker = H.Tracker(self.dir / 'run')
        self.esp.pending_refusal.return_value = 'unreadable record'
        self.esp.pending_entries.return_value = {'receipts': [], 'retained': [],
                                                 'unrecheckable': [{'unreadable': '/rec', 'error': 'bad json'}]}
        with self.assertRaises(H.Unclean):
            self.flash()
        self.assertEqual(len(self.tracker.pending), 1)
        self.assertIn('unrecheckable', self.tracker.pending[0]['receipt'])
        self.tracker = H.Tracker(self.dir / 'run')
        self.left()                                          # all listed ended between the refusal and the read
        with self.assertRaisesRegex(H.Unclean, 'unreadable record'):
            self.flash()
        self.assertEqual(self.tracker.pending, [])

    def test_reset_is_a_managed_session(self):
        self.assertEqual(H.reset(self.USJ, self.tracker), '')
        kw = self.esp.reset_openocd_esp.call_args[1]
        self.assertEqual((kw['retains_lock'], kw['timeout'], kw['workdir']),
                         (True, H.VERIFY_TIMEOUT, str(self.dir / 'run/openocd_esp')))
        self.esp.reset_openocd_esp.return_value = self.op(rc=1)
        self.assertEqual(H.reset(self.USJ, self.tracker), 'openocd_esp reset exit 1: boom')

    def test_gdb_on_the_route_is_refused_while_its_usj_is_latched(self):
        self.esp.pending_refusal.return_value = 'USJ listed'
        board = {**self.board('rig_esp'), 'debug': {'openocd': '-f board/esp32s3-builtin.cfg', 'tool': 'openocd-esp32',
                                                    'uid': '60:55:F9'}}
        args = argparse.Namespace(board='rig_esp', roster=str(self.roster), sketch='echo', ex=[], timeout=5)
        image = {'uid': '60:55:F9', 'elf': 'e', 'fqbn': 'f'}
        with mock.patch.object(H, 'admit_sketch', return_value=({}, image, {})), \
                mock.patch.object(H, 'shared_debug_mode', return_value=None), \
                mock.patch.object(H, 'gdb_argv') as argv, self.assertRaises(H.Unclean):
            H.op_gdb(args, board, self.dir, self.tracker, None)
        self.esp.pending_refusal.assert_called_with('60:55:F9')
        argv.assert_not_called()

    def test_probe_presence_and_no_console(self):
        self.assertEqual(H.probe_present(self.USJ), '')
        self.esp.usj_node.assert_called_once_with(self.USJ['uid'])
        self.esp.is_ftdi.return_value = True
        self.esp.ftdi_node.side_effect = RuntimeError('FTDI 86666369: none on the bus')
        self.assertEqual(H.probe_present(self.USJ), 'FTDI 86666369: none on the bus')
        with self.assertRaisesRegex(RuntimeError, 'no console route for an openocd_esp board'):
            H.console_tty(self.board('rig_esp'), time.monotonic() + 1)

    def test_run_refuses_a_missing_openocd_esp32_or_esptool_before_hardware(self):
        args = argparse.Namespace(board=['rig_esp'], test=None, roster=str(self.roster), record_dir=str(self.dir),
                                  run_dir=None, staged=None)
        for setup, why in ((lambda: setattr(self.esp.find_openocd, 'side_effect', RuntimeError('openocd not found')),
                            'rig_esp: openocd_esp: openocd not found'),
                           (lambda: setattr(self.A.flash.esptool_runtime, 'side_effect',
                                            RuntimeError('esptool is not on PATH')),
                            'rig_esp: openocd_esp: esptool is not on PATH')):
            with self.subTest(why=why):
                self.esp.find_openocd.side_effect = self.A.flash.esptool_runtime.side_effect = None
                H.esptool_exe.cache_clear()
                setup()
                with mock.patch.object(H, 'run_board', side_effect=AssertionError('ran')), \
                        self.assertRaisesRegex(H.Refused, why):
                    H.cmd_run(args)

    def test_the_budget_carries_the_flash_s_extra_legs(self):
        """Each step's need and the board's budget both grow by the extra: a fresh battery starts, and a second test
        starts as late as the extra allows, not later."""
        extra = H.esp_flash_extra()
        self.assertEqual(extra, 2 * (H.VERIFY_TIMEOUT + H.REAP + H.SETTLE) + 30 + 1)
        rec = {'source': {'head': 'abc'}, 'fqbn': 'f', 'platform': {}, 'sketches': {}}
        latest = H.BOARD_BUDGET + 3 * extra - (H.STEP_MAX + H.CLEANUP_RESERVE + 2 * extra)   # 2 tests and the restore
        for elapsed, steps in ((0, 2), (latest, 2), (latest + 1, 1)):
            with self.subTest(elapsed=elapsed):
                row = {'tests': [], 'cleanup': {}, 'ran': False}
                clock = iter([1000.0, 1000.0, 1000.0 + elapsed] + [1000.0 + elapsed] * 5)
                with mock.patch.object(H, 'admit', return_value=(rec, {'echo': {'sha256': {}, 'fqbn': 'f'}})), \
                        mock.patch.object(H, 'step', return_value={'test': 'echo', 'pass': True}) as step, \
                        mock.patch.object(H, 'restore', return_value={'pass': True}), \
                        mock.patch.object(H, 'legacy_pending', return_value=''), \
                        mock.patch.object(H.time, 'monotonic', lambda: next(clock)):
                    H.battery('rig_esp', self.board('rig_esp'), ['echo', 'echo'], 'rec', self.roster, self.dir, None,
                              self.tracker, row)
                self.assertEqual(step.call_count, steps)

    def test_a_session_receipt_is_proven_ended_only_when_it_reads_ended(self):
        self.assertTrue(H.proven_ended(self.session_receipt(True)))
        self.assertFalse(H.proven_ended(self.session_receipt(True, cleanup='failed')))   # closed without the end
        self.assertFalse(H.proven_ended(self.session_receipt(False)))                      # not closed
        self.assertFalse(H.proven_ended(str(self.dir / 'gone.json')))

    def test_restore_waits_for_a_retained_session_of_the_report(self):
        receipt = self.dir / 'receipt.json'
        write_session_receipt(receipt, False)
        report = self.dir / 'hil_report.json'
        report.write_text(json.dumps({'results': [{'board': 'rig_esp', 'cleanup': {
            'receipts': [], 'pending': [{'retained': str(receipt)}]}}]}))
        args = argparse.Namespace(board='rig_esp', report=str(report))
        with mock.patch.object(H, 'restore', return_value={'pass': True}) as restore, \
                mock.patch.object(H, 'admit_sketch', return_value=({}, None, {})):
            with self.assertRaisesRegex(H.Refused, 'not proven ended'):
                H.op_restore(args, None, self.dir / 'run', None, None)
            restore.assert_not_called()
            write_session_receipt(receipt, True, 'done')
            self.assertTrue(H.op_restore(args, None, self.dir / 'run', None, None)['pass'])


class ArduinoEspSegments(unittest.TestCase):
    """agentrc's real segments_from_flash_args on an admitted Arduino ESP image dir (flash_args and the files it names,
    no config.env), the record's chip as its target; merge-bin is a stand-in writing the files at their offsets."""

    def test_an_arduino_build_converts_with_its_record_s_chip(self):
        d = tmpdir(self)
        for name, data in (('bootloader.bin', b'\xe9\x03\x02\x20' + b'\x01' * 60), ('partitions.bin', b'\xaa\x50' * 16),
                           ('boot_app0.bin', b'\xff' * 32), ('app.bin', b'\xe9\x05' * 300)):
            (d / name).write_bytes(data)
        (d / 'flash_args').write_text('--flash-mode dio --flash-freq 80m --flash-size 4MB\n0x2000 bootloader.bin\n'
                                      '0x8000 partitions.bin\n0xe000 boot_app0.bin\n0x10000 app.bin\n')
        esp = REAL.esp()

        def merge(argv, **kw):
            args = argv[argv.index('merge-bin') + 1:]
            out, rest = args[1], [a for a in args[2:] if not a.startswith('--')]
            image = bytearray()
            for off, name in zip(rest[::2], rest[1::2]):
                image += b'\xff' * (int(off, 0) - len(image))
                image[int(off, 0):] = Path(name).read_bytes()
            Path(out).write_bytes(image)
            return subprocess.CompletedProcess(argv, 0, '', '')
        segs = esp.segments_from_flash_args(str(d), 'esp32p4', config_env=False, timeout=30, run=merge)
        self.assertEqual([(s['offset'], Path(s['file']).name) for s in segs],
                         [(0x2000, 'bootloader.bin'), (0x8000, 'partitions.bin'), (0xe000, 'boot_app0.bin'),
                          (0x10000, 'app.bin')])
        with self.assertRaisesRegex(ValueError, 'config.env'):
            esp.segments_from_flash_args(str(d), 'esp32p4', timeout=30, run=merge)


class ImageIdentity(Base):
    """agentrc#487: an ESP32-S3 image identifies by its USB stack (the FQBN's USBMode), TinyUSB and the
    USB-Serial/JTAG sharing one PHY with different serials; the serials here are opaque, as the roster's must be
    observed ones."""
    S3_USJ = {'openocd': '-f board/esp32s3-builtin.cfg', 'tool': 'openocd-esp32', 'uid': 'USJ-SN'}

    def setUp(self):
        super().setUp()
        self.patch(self.BP, 'BOARDS', {**self.BP.BOARDS, 'rig_esp': {
            **self.BP.BOARDS['rig_esp'], 'fqbn': 'esp:esp32:s3:USBMode=default,CDCOnBoot=cdc'}})

    def s3(self, **over):
        """rig_esp as the S3: its TinyUSB serial `uid`, the USJ's in `uids`, the debug route the USJ on the DUT's
        PHY."""
        entry = {'uid': 'TUSB-SN', 'uids': {'default': 'TUSB-SN', 'hwcdc': 'USJ-SN'},
                 'debug': self.S3_USJ, **over}
        self.roster = fake.roster(self.root / 'test/hil/ci.json', rig_esp=entry)
        return self.board('rig_esp')

    def admit(self, modes):
        """Admit a rig_esp record with one sketch per {name: USBMode} (None: no USBMode in its FQBN)."""
        sketches = {}
        for name, mode in modes.items():
            rel = f'build/hil/rig_esp/{name}/'
            (self.root / rel).mkdir(parents=True, exist_ok=True)
            (self.root / rel / 'a.elf').write_bytes(name.encode())
            sketches[name] = {'image': 'esptool', 'elf': rel + 'a.elf', 'hex': None, 'vidPid': '303a:1001',
                              'segments': [], 'sha256': {rel + 'a.elf': sha(name.encode())},
                              'fqbn': 'esp:esp32:s3:' + (f'USBMode={mode},' if mode else '') + 'CDCOnBoot=cdc'}
        path = self.record(board='rig_esp', chip='esp32s3', sketches=sketches)
        with mock.patch.object(H, 'git_identity', return_value=('abc', '')):
            return H.admit(path, 'rig_esp', self.roster, self.dir / 'run')[1]

    def test_uids_are_validated(self):
        shape = r'uids maps each USBMode option|uids( \'x\'|\.hwcdc \' \'): want'   # hil_boards refuses some first
        cases = (({'uids': 'x'}, shape),
                 ({'uids': {}}, 'uids maps each USBMode option'),
                 ({'uids': {'default': 'TUSB-SN', 'hwcdc': ' '}}, shape),
                 ({'uids': {'default': 'TUSB-SN', 'hwcdc': 'tusb-sn'}}, 'distinct serials'),
                 ({'uids': {'default': 'OTHER', 'hwcdc': 'USJ-SN'}}, 'uid among them'),
                 ({'uids': {'default': 'TUSB-SN'}}, "debug route shares the DUT's PHY and needs a uids entry"),
                 ({'uids': None}, "debug route shares the DUT's PHY and needs a uids entry"))
        for over, why in cases:
            with self.subTest(over=over), self.assertRaisesRegex(H.Refused, why):
                self.s3(**over)
        self.assertEqual(self.s3(debug=None)['uids'], {'default': 'TUSB-SN', 'hwcdc': 'USJ-SN'})

    def test_each_image_takes_the_identity_its_usb_mode_names(self):
        self.s3()
        images = self.admit({'echo': 'default', 'echo_usj': 'hwcdc'})
        self.assertEqual({k: v['uid'] for k, v in images.items()}, {'echo': 'TUSB-SN', 'echo_usj': 'USJ-SN'})
        for modes, why in (({'echo': 'cdc'}, r'no identity for USBMode=cdc \(esp:esp32:s3:USBMode=cdc'),
                           ({'echo': None}, 'no identity for no USBMode'),
                           ({'echo': 'hwcdc,Bad'}, r"menu options \['Bad'\] have no")):
            with self.subTest(modes=modes), self.assertRaisesRegex(H.Refused, why):
                self.admit(modes)

    def test_without_uids_only_the_rig_usb_mode_takes_the_roster_uid(self):
        self.s3(uids=None, debug=None)
        self.assertEqual(self.admit({'echo': 'default'})['echo']['uid'], 'TUSB-SN')
        with self.assertRaisesRegex(H.Refused, "builds USBMode=hwcdc, not the rig FQBN's.*give the board uids"):
            self.admit({'echo': 'default', 'echo_usj': 'hwcdc'})

    def test_flash_check_and_step_find_the_images_own_identity(self):
        board = self.s3()
        image = {**self.admit({'echo_usj': 'hwcdc'})['echo_usj'], 'segments': [[0, 'a.bin']]}
        usj = {'busport': '11-1.3', 'ino': 4, 'devnum': 9, 'serial': 'USJ-SN'}
        self.A.usb.usb_scan.side_effect = lambda vid_pid=None, serial=None: [usj] if serial == 'USJ-SN' else []
        self.A.usb.usb_devices.return_value = [usj]
        self.assertEqual(H.dut_devices('303a:1001', H.imaged(board, image)), [usj])
        self.assertEqual(H.dut_devices('303a:1001', board), [])   # the TinyUSB serial: the misleading "no USB"
        with mock.patch.object(H, 'flash', return_value=''), \
                mock.patch.object(H, 'wait_enumerated', return_value=usj) as waited:
            row = H.flash_only('rig_esp', board, image, self.dir, mock.Mock())
        self.assertEqual(waited.call_args[0][1]['uid'], 'USJ-SN')
        self.assertEqual(row['detail'], 'flashed 1 flash_args images; enumerated as 303a:1001 at 11-1.3')
        args = argparse.Namespace(board='rig_esp', test=None)
        with mock.patch.object(H, 'admit_sketch', return_value=({'record': 'r'}, image, {})):
            row = H.op_check(args, board, self.dir, mock.Mock(), None)
        self.assertEqual((row['pass'], row['device']['busport']), (True, '11-1.3'))
        with mock.patch.object(H, 'flash', return_value=''), \
                mock.patch.object(H, 'wait_enumerated', return_value=None) as waited:
            row = H.step('rig_esp', board, image, 'echo', self.dir, mock.Mock())
        self.assertEqual(waited.call_args[0][1]['uid'], 'USJ-SN')
        self.assertIn('no 303a:1001 with serial USJ-SN enumerated anew', row['detail'])

    @staticmethod
    def usj_flasher(serial, chip='esp32s3', ftdi=False):
        """An openocd_esp flasher named `serial`: `chip`'s USB-Serial/JTAG, or with `ftdi` the S3's FTDI board cfg."""
        return {'name': 'openocd_esp', 'uid': serial,
                'args': '-f board/esp32s3-ftdi.cfg' if ftdi else f'-f board/{chip}-builtin.cfg'}

    def test_a_usj_flasher_on_the_duts_phy_refuses_an_image_that_takes_it(self):
        """A TinyUSB image takes the S3's one PHY from the USB-Serial/JTAG that flashes it."""
        self.s3(flasher=self.usj_flasher('USJ-SN'))
        with self.assertRaisesRegex(H.Refused, r"\['echo'\] enumerate as another serial than the USB-Serial/JTAG "
                                               r"USJ-SN .*Build every sketch with USBMode=hwcdc, or flash through an "
                                               r"independent probe"):
            self.admit({'echo': 'default', 'echo_usj': 'hwcdc'})
        self.assertEqual(self.admit({'echo_usj': 'hwcdc'})['echo_usj']['uid'], 'USJ-SN')
        self.s3(uids=None, debug=None, flasher=self.usj_flasher('MAC'))   # the roster never names the S3's USJ
        with self.assertRaisesRegex(H.Refused, r"\['echo'\] .*USB-Serial/JTAG MAC .*the USBMode whose uids entry is "
                                               r"MAC"):
            self.admit({'echo': 'default'})

    def test_a_p4_whose_firmware_reports_the_usj_mac_flashes_its_image(self):
        """Its TinyUSB image enumerates with the MAC the USJ reports too, so that image keeps the USJ's serial."""
        self.patch(self.BP, 'BOARDS', {**self.BP.BOARDS, 'rig_esp': {**self.BP.BOARDS['rig_esp'], 'chip': 'esp32p4'}})
        self.s3(uid='60:55:F9', uids=None, debug=None, flasher=self.usj_flasher('60:55:F9', 'esp32p4'))
        self.assertEqual(self.admit({'echo': 'default'})['echo']['uid'], '60:55:F9')

    def test_an_independent_probe_flashes_any_image(self):
        for serial, chip, ftdi in (('FTDI-SN', 'esp32s3', True),
                                   ('60:55:F9', 'esp32p4', False)):   # the P4's USJ on its own port
            with self.subTest(chip=chip, serial=serial):
                self.patch(self.BP, 'BOARDS', {**self.BP.BOARDS, 'rig_esp': {**self.BP.BOARDS['rig_esp'],
                                                                             'chip': chip}})
                self.s3(debug=None, flasher=self.usj_flasher(serial, chip, ftdi))
                self.assertEqual(self.admit({'echo': 'default'})['echo']['uid'], 'TUSB-SN')
        self.s3(debug=None, uids={'default': 'TUSB-SN', 'hwcdc': '60:55:F9'}, flasher=self.usj_flasher('60:55:F9',
                                                                                                        'esp32p4'))
        with self.assertRaisesRegex(H.Refused, 'Build every sketch with USBMode=hwcdc'):   # the roster says it shares
            self.admit({'echo': 'default'})

    def gdb(self, board, image):
        args = argparse.Namespace(board='rig_esp', roster=str(self.roster), sketch='echo', ex=[], timeout=5)
        with mock.patch.object(H, 'admit_sketch', return_value=({'record': 'r'}, image, {})), \
                mock.patch.object(H, 'gdb_argv', return_value=['gdb']) as argv, \
                mock.patch.object(H, 'run_child', return_value={'pass': True}):
            row = H.op_gdb(args, board, self.dir, mock.Mock(unclean=''), None)
        return row, argv

    def test_gdb_on_the_s3s_usj_refuses_under_a_tinyusb_image(self):
        """Either spelling of the S3's USB-Serial/JTAG route, its board cfg or the interface and target cfgs."""
        for openocd in ('-f board/esp32s3-builtin.cfg', '-f interface/esp_usb_jtag.cfg -f target/esp32s3.cfg'):
            with self.subTest(openocd):
                board = self.s3(debug={**self.S3_USJ, 'openocd': openocd})
                self.assertEqual(H.shared_debug_mode('rig_esp', board), 'hwcdc')
                images = self.admit({'echo': 'default', 'echo_usj': 'hwcdc'})
                with self.assertRaisesRegex(H.Refused, r"USB-Serial/JTAG USJ-SN, which shares the DUT's PHY and is "
                                                       r"there only under a USBMode=hwcdc image; echo is built "
                                                       r"esp:esp32:s3:USBMode=default,CDCOnBoot=cdc and enumerates as "
                                                       r"TUSB-SN"):
                    self.gdb(board, images['echo'])
                row, argv = self.gdb(board, images['echo_usj'])
                self.assertEqual((row['pass'], argv.call_args[0][2]), (True, images['echo_usj']['elf']))

    def test_gdb_on_an_independent_debug_route_runs_under_a_tinyusb_image(self):
        """The P4's USB-Serial/JTAG on a PHY of its own, or an S3's FTDI adapter, is there whatever the image; neither
        needs a uids entry."""
        p4 = {**self.S3_USJ, 'openocd': '-f board/esp32p4-builtin.cfg', 'uid': '30:ED:A0:E0:C9:02'}
        p4_target = {**p4, 'openocd': '-f interface/esp_usb_jtag.cfg -f target/esp32p4.cfg'}
        ftdi = {**self.S3_USJ, 'openocd': '-f board/esp32s3-ftdi.cfg', 'uid': '86666369'}
        for chip, debug in (('esp32p4', p4), ('esp32p4', p4_target), ('esp32s3', ftdi)):
            with self.subTest(chip=chip, openocd=debug['openocd']):
                self.patch(self.BP, 'BOARDS', {**self.BP.BOARDS, 'rig_esp': {**self.BP.BOARDS['rig_esp'],
                                                                             'chip': chip}})
                board = self.s3(uids=None, debug=debug)
                self.assertIsNone(H.shared_debug_mode('rig_esp', board))
                row, argv = self.gdb(board, self.admit({'echo': 'default'})['echo'])
                self.assertTrue(row['pass'])
                argv.assert_called_once()


class Console(Base):
    def capture(self, board_name, reset, fail=False, pending=()):
        board = self.board(board_name)
        calls, reads = [], []

        class Port:
            def __init__(self, tty, baud, timeout):
                calls.append(('open', tty, baud))

            def __setattr__(self, name, value):
                calls.append((name, value))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                calls.append('close')

            def reset_input_buffer(self):
                pass

            def read(self, n):
                reads.append(n)
                if fail and len(reads) > 1:
                    raise fail
                return b'boot\n' if len(calls) < 6 else b''
        self.serial.Serial = Port
        now = [0.0]

        def tick():
            now[0] += 1
            return now[0]
        args = argparse.Namespace(board=board_name, reset=reset, baud=115200, seconds=10)
        with mock.patch.object(H, 'console_tty', return_value='/dev/ttyX'), \
                mock.patch.object(H, 'reset', lambda *a: calls.append('reset') or ''), \
                mock.patch.object(H.time, 'monotonic', tick), mock.patch.object(H.time, 'sleep'):
            row = H.op_console(args, board, self.dir, mock.Mock(pending=list(pending)), None)
        return row, calls

    def test_probe_reset_happens_with_the_console_open(self):
        row, calls = self.capture('rig_host', True)
        self.assertEqual(calls[:2], [('open', '/dev/ttyX', 115200), 'reset'])
        self.assertTrue(row['pass'])
        self.assertIn('boot', (self.dir / 'console.log').read_text())

    def test_detach_family_console_reset_detaches_first(self):
        detached = []
        with mock.patch.object(H, 'detach', lambda *a: detached.append(a[2]) or 'detached'):
            _, calls = self.capture('rig_ocd', True)
        self.assertEqual((detached, calls[:2]), ([None], [('open', '/dev/ttyX', 115200), 'reset']))
        with mock.patch.object(H, 'detach', return_value='still enumerated 5s after the detach'):
            row, calls = self.capture('rig_ocd', True)
        self.assertEqual((row['pass'], 'reset' in calls), (False, False))
        self.assertIn('detach: still enumerated', row['detail'])

    def test_esptool_reset_pulses_en_with_the_bridge_open(self):
        row, calls = self.capture('rig_esp', True)
        self.assertEqual(calls[:4], [('open', '/dev/ttyX', 115200), ('dtr', False), ('rts', True), ('rts', False)])
        self.assertNotIn('reset', calls)
        times = [json.loads(x) for x in (self.dir / 'console.times').read_text().splitlines()]
        self.assertTrue(times[0]['reset'])
        self.assertEqual([t['len'] for t in times[1:]], [5] * (len(times) - 1))
        _, calls = self.capture('rig_esp', False)
        self.assertFalse([c for c in calls if c[0] in ('dtr', 'rts')])

    def test_serial_error_keeps_the_capture_and_fails(self):
        for error in (self.serial.SerialException('device disconnected'), OSError(5, 'device disconnected')):
            row, _ = self.capture('rig_host', False, fail=error)
            self.assertFalse(row['pass'])
            self.assertIn('device disconnected', row['detail'])
            self.assertIn('boot', (self.dir / 'console.log').read_text())

    def test_interrupt_keeps_the_capture(self):
        row, _ = self.capture('rig_host', False, fail=KeyboardInterrupt())
        self.assertEqual((row['pass'], row['detail']), (False, '/dev/ttyX: interrupted'))
        self.assertEqual((self.dir / 'console.log').read_text(), 'boot\n')
        (self.dir / 'console.log').unlink()
        with self.assertRaises(KeyboardInterrupt):   # a pending child: _manual records it
            self.capture('rig_host', False, fail=KeyboardInterrupt(), pending=[{'receipt': 'r'}])
        self.assertEqual((self.dir / 'console.log').read_text(), 'boot\n')

    def test_console_route(self):
        self.A.usb.usb_scan.return_value = [{'busport': '21-2.3', 'dir': '/sys/x'}]
        with mock.patch.object(H, 'node', return_value='/dev/ttyACM19') as node:
            self.assertEqual(H.console_tty(self.board('rig_host'), 5), '/dev/ttyACM19')
        self.assertEqual(self.A.usb.usb_scan.call_args[1], {'vid_pid': ('2e8a', '000c'), 'serial': 'H66'})
        self.assertEqual(node.call_args[0][1], '*:*/tty/tty*')
        self.A.usb.usb_scan.return_value = []
        with self.assertRaisesRegex(RuntimeError, 'want one on the bus, found 0'):
            H.console_tty(self.board('rig_host'), 5)
        self.A.flash.esptool_port.return_value = '/dev/ttyUSB1'
        self.assertEqual(H.console_tty(self.board('rig_esp'), 5), '/dev/ttyUSB1')
        with self.assertRaisesRegex(RuntimeError, 'no console route'):
            H.console_tty(self.board('rig_jlink'), 5)

    def test_check_is_a_session_command(self):
        with mock.patch.object(H, 'manual', return_value=0) as manual, mock.patch.object(H.signal, 'signal'):
            H.main(['check', '-b', 'rig_ocd', '--under-hold', 'x', '--build-record', 'r.json', 'ci.json'])
        self.assertEqual((manual.call_args[0][0].cmd, manual.call_args[0][0].test), ('check', None))

    def test_bounds(self):
        for argv, why in ((['console', '-b', 'b', '--under-hold', 'x', '--seconds', '500', 'r.json'], '--seconds'),
                          (['console', '-b', 'b', '--under-hold', 'x', '--baud', '-1', 'r.json'], '--baud must be '
                                                                                                 'positive'),
                          (['exec', '-b', 'b', '--under-hold', 'r', '--timeout', '601', 'ci.json', 'true'],
                           '--timeout')):
            code, out = self.main(argv)
            self.assertEqual(code, 2)
            self.assertIn(why, out['error'])


class Detach(Base):
    def device(self, busport, ino, serial=None):
        """A device dir; serial None: no `serial` file, as for an enumeration without iSerialNumber."""
        d = self.dir / f'dev{ino}'
        d.mkdir()
        if serial is not None:
            (d / 'serial').write_text(serial + '\n')
        return {'busport': busport, 'ino': ino, 'dir': str(d)}

    def wait(self, board, vid_pid, polls, serials):
        """detach over the usb_devices lists in `polls`, each serial read from `serials` (None: inconclusive)."""
        self.A.flash.run_openocd_commands.return_value = mock.Mock(returncode=0, stdout=b'', stderr=b'')
        self.A.usb.usb_devices.side_effect = polls
        self.A.usb.read_sysfs = lambda path: serials.get(Path(path).parent.name)
        self.A.usb.enumeration_id = lambda d: int(Path(d).name[3:])
        now = [0.0]

        def tick():
            now[0] += 1
            return now[0]
        with mock.patch.object(H.time, 'sleep'), mock.patch.object(H.time, 'monotonic', tick):
            return H.detach('rig_ocd', board, vid_pid, mock.Mock())

    def test_detach_only_where_the_flasher_targets_an_rp_chip(self):
        self.A.flash.run_openocd_commands.return_value = mock.Mock(returncode=0, stdout='', stderr='')
        self.A.usb.usb_devices.return_value = []
        board = self.board('rig_ocd')
        self.assertEqual(H.detach('rig_ocd', board, '239a:cafe', mock.Mock()), 'detached')
        self.assertEqual(self.A.flash.run_openocd_commands.call_args[0][1], ['mww 0x5011304c 0x00010000'])
        board['flasher']['args'] = board['flasher']['args'].replace('rp2040', 'rp2350')
        self.assertEqual(H.detach('rig_ocd', board, '239a:cafe', mock.Mock()), 'detached')
        self.assertEqual(self.A.flash.run_openocd_commands.call_args[0][1], ['mww 0x5011304c 0x00010000'])
        self.A.flash.run_openocd_commands.reset_mock()
        self.assertEqual(H.detach('rig_jlink', self.board('rig_jlink'), '1234:5678', mock.Mock()), '')
        self.assertEqual(H.detach('rig_host', self.board('rig_host'), None, mock.Mock()), '')   # a host board
        board['flasher']['args'] = '-f interface/cmsis-dap.cfg -f target/atsame5x.cfg'   # another chip
        self.assertEqual(H.detach('rig_ocd', board, '239a:cafe', mock.Mock()), '')
        self.A.flash.run_openocd_commands.assert_not_called()

    def test_detach_without_a_record_waits_for_the_serial(self):
        dut, other = self.device('21-1.3', 1, 'OUID'), self.device('21-1.4', 3, 'X')
        serials = {'dev1': 'ouid', 'dev3': 'X'}   # serial compared case aside
        self.A.usb.usb_scan.return_value = [{**dut, 'serial': 'ouid'}]
        self.assertEqual(self.wait(self.board('rig_ocd'), None, [[dut, other], [other]], serials), 'detached')
        self.assertEqual(self.A.usb.usb_scan.call_args, mock.call(serial='OUID'))   # any VID: no record names one
        self.assertEqual(self.A.usb.usb_devices.call_args, mock.call())

    def test_a_console_reset_waits_on_the_dut_alone(self):
        board = self.board('rig_ocd')
        dut, peer = self.device('21-1.3', 1, 'OUID'), self.device('21-1.4', 2, 'P')
        again, moved = self.device('21-1.3', 3), self.device('21-1.3', 4)   # new enumerations at the DUT's port
        self.A.usb.usb_scan.return_value = [{**dut, 'serial': 'OUID'}]
        held = f'still enumerated {H.DETACH_WAIT}s after the detach'
        for label, polls, serials, want in (
                ("a peer's inconclusive read", [[dut, peer], [peer]], {'dev1': 'OUID'}, 'detached'),
                ("the DUT's inconclusive read", [[dut, peer]] * 10, {'dev2': 'P'}, held),
                ('the serial re-enumerated at its port', [[again, peer]] * 10, {'dev3': 'OUID'}, held),
                ('an inconclusive read re-enumerated at its port', [[again, peer]] * 10, {}, held),
                ('another serial at its port', [[dut, peer], [moved, peer]], {'dev1': 'OUID', 'dev4': 'Q'},
                 'detached')):
            with self.subTest(label):
                self.assertEqual(self.wait(board, None, polls, serials), want)

    def test_a_console_reset_reports_a_dut_not_on_the_bus(self):
        self.A.usb.usb_scan.return_value = []
        self.assertEqual(self.wait(self.board('rig_ocd'), None, [], {}),
                         'no device with serial OUID on the bus before the detach')
        self.assertGreater(self.A.usb.usb_scan.call_count, 1)   # rescanned for the detach wait
        self.A.flash.run_openocd_commands.assert_not_called()
        self.A.usb.usb_devices.assert_not_called()

    def test_a_dut_missed_by_one_scan_is_found_by_the_next(self):
        dut = self.device('21-1.3', 1, 'OUID')
        self.A.usb.usb_scan.side_effect = [[], [dut]]
        self.assertEqual(self.wait(self.board('rig_ocd'), None, [[]] * 3, {}), 'detached')
        self.A.flash.run_openocd_commands.assert_called_once()

    def test_a_record_keeps_the_vid_pid_wide_wait(self):
        peer = self.device('21-1.4', 2, 'P')
        self.assertEqual(self.wait(self.board('rig_ocd'), '239a:cafe', [[peer]] * 10, {}),
                         f'still enumerated {H.DETACH_WAIT}s after the detach')
        self.A.usb.usb_scan.assert_not_called()

    def test_an_inconclusive_serial_read_is_no_detach(self):
        dut = self.device('21-1.3', 1, 'OUID')
        polls = [[dut]] * 10
        self.assertEqual(self.wait(self.board('rig_ocd'), '239a:cafe', polls, {}),
                         f'still enumerated {H.DETACH_WAIT}s after the detach')
        self.assertEqual(self.A.usb.usb_devices.call_args[1], {'vid_pid': ('239a', 'cafe')})
        self.A.usb.usb_devices.side_effect = None
        self.A.usb.enumeration_id = lambda d: 99   # read across a re-enumeration
        self.A.usb.read_sysfs = lambda path: 'X'
        self.A.usb.usb_devices.return_value = [dut]
        self.assertFalse(H.dut_absent('239a:cafe', self.board('rig_ocd')))

    def test_a_missing_serial_holds_a_scoped_wait(self):
        board = self.board('rig_ocd')
        dut = self.device('21-1.3', 1)   # its serial string not cached, or its enumeration still being added
        self.assertEqual(self.wait(board, '239a:cafe', [[dut]] * 10, {}),
                         f'still enumerated {H.DETACH_WAIT}s after the detach')
        self.A.usb.usb_scan.return_value = [{**dut, 'serial': 'OUID'}]   # at its port before the detach
        self.assertEqual(self.wait(board, None, [[dut]] * 10, {}), f'still enumerated {H.DETACH_WAIT}s after the detach')

    def test_a_failed_detach_is_evidence(self):
        self.A.flash.run_openocd_commands.return_value = mock.Mock(returncode=0, stdout='Error: x', stderr='')
        self.assertEqual(H.detach('rig_ocd', self.board('rig_ocd'), '239a:cafe', mock.Mock()),
                         'detach session failed (exit 0)')


class Flash(Base):
    def test_openocd_transcript_must_show_verify(self):
        op = mock.Mock(returncode=0, stdout='** Programming Finished **\n', stderr='', cleanup='done')
        self.A.flash.flash_openocd.return_value = op
        tracker = mock.Mock()
        self.assertIn('Verified OK', H.flash({'name': 'openocd', 'verify': True}, {'elf': 'x.elf'}, self.dir, tracker))
        op.stdout += '** Verified OK **\n'
        self.assertEqual(H.flash({'name': 'openocd', 'verify': True}, {'elf': 'x.elf'}, self.dir, tracker), '')
        op.returncode = 1
        self.assertIn('openocd exit 1', H.flash({'name': 'openocd'}, {'elf': 'x.elf'}, self.dir, tracker))

    def test_jlink_verifies_every_hex_run(self):
        hexfile = self.dir / 'a.hex'

        def rec(addr, data):
            r = bytes([len(data), addr >> 8, addr & 0xff, 0]) + data
            return ':' + (r + bytes([(-sum(r)) & 0xff])).hex().upper()
        hexfile.write_text('\n'.join([rec(0x4000, b'\x01\x02\x03\x04'), rec(0x5000, b'\x05\x06\x07\x08'),
                                     ':00000001FF']) + '\n')
        self.A.flash.jlink_problem.return_value = ''
        why = H.flash({'name': 'jlink', 'args': '-device ATSAMD51J19'}, {'hex': str(hexfile)}, self.dir, mock.Mock())
        self.assertEqual(why, '')
        cmds = self.A.flash.run_jlink_commands.call_args[0][1]
        self.assertEqual([c.split(',')[1] for c in cmds[:2]], ['0x4000', '0x5000'])
        self.assertEqual(cmds[2:], ['r', 'go'])
        self.assertEqual(self.A.flash.run_jlink_commands.call_args[1]['device'], 'ATSAMD51J19')
        self.assertEqual(H.flash({'name': 'jlink'}, {'hex': None}, self.dir, mock.Mock()), 'no HEX for a J-Link flash')

    def test_flash_and_enumerate_keeps_snapshot_detach_flash_wait_order(self):
        calls = []
        with mock.patch.object(H, 'enumeration_of', lambda *a: calls.append('snapshot') or 'ino1'), \
                mock.patch.object(H, 'detach', lambda *a: calls.append('detach') or 'detached'), \
                mock.patch.object(H, 'flash', lambda *a: calls.append('flash') or ''), \
                mock.patch.object(H, 'wait_enumerated', lambda v, u, before: calls.append(('wait', before)) or {}):
            self.assertEqual(H.flash_and_enumerate('b', {'uid': 'U', 'flasher': {}}, {'vidPid': '1:2'}, self.dir,
                                                   None), ('', 'detached', {}))
        self.assertEqual(calls, ['snapshot', 'detach', 'flash', ('wait', 'ino1')])
        with mock.patch.object(H, 'enumeration_of', return_value=None), mock.patch.object(H, 'detach'), \
                mock.patch.object(H, 'flash', return_value='openocd exit 1'), \
                mock.patch.object(H, 'wait_enumerated') as wait:
            self.assertIsNone(H.flash_and_enumerate('b', {'uid': 'U', 'flasher': {}}, {'vidPid': '1:2'}, self.dir,
                                                    None)[2])
        wait.assert_not_called()

    def test_tracker_marks_unclean(self):
        t = H.Tracker.__new__(H.Tracker)
        t.receipts, t.pending, t.unclean = [], [], ''
        t._note('pending', {'pid': 1}, ['openocd'])
        with self.assertRaises(H.Unclean):
            t.check()
        with self.assertRaises(H.Unclean):   # nothing more is launched
            t.run(['JLinkExe'], timeout=1)
        self.A.process.run_tracked.assert_not_called()
        self.assertEqual((t.receipts, t.pending), ([{'pid': 1}], [{'receipt': {'pid': 1}}]))
        t._note('unknown', None, ['openocd'])
        self.assertIn('unrecheckable', t.pending[-1]['receipt'])

    def test_tracker_runs_in_the_run_dirs_tracked_state_dir(self):
        self.A.process.state_dir.return_value = '/trusted/tracked'
        self.assertEqual(H.Tracker(self.dir / 'run').state_dir, '/trusted/tracked')
        self.A.process.state_dir.assert_called_once_with(str(self.dir / 'run'), 'tracked')


class BaseImage(Base):
    """A rig board's base image: admitted with its record, checked before every J-Link flash, rewritten only on a
    proven difference."""

    def setUp(self):
        super().setUp()
        H.B.write_hex([(0x1000, bytes(range(32)))], self.root / 'sd.hex')
        H.B.write_hex([(0x10001014, bytes(8))], self.root / 'uicr.hex')
        self.BP.BOARDS['rig_jlink'].update(base=('sd.hex', 'uicr.hex'), base_exclude=((0x10001000, 0x10002000),))
        self.flasher = {'name': 'jlink', 'uid': '123456', 'args': '-device X'}

    def base_record(self, **over):
        files = {f: sha((self.root / f).read_bytes()) for f in ('sd.hex', 'uicr.hex')}
        return self.record(base={'files': files, 'segments': [[0x1000, 0x1020]], **over})

    def admit(self, rec):
        with mock.patch.object(H, 'git_identity', return_value=('abc', '')):
            return H.admit(rec, 'rig_jlink', self.roster, self.dir / 'run')

    def test_admission_writes_the_runs_it_checks_and_never_the_excluded_ones(self):
        _, images = self.admit(self.base_record())
        base = images['echo']['base']
        self.assertEqual(H.B.hex_runs(base['hex']), [(0x1000, bytes(range(32)))])
        self.assertEqual([(a, Path(f).read_bytes()) for a, f in base['bins']], [(0x1000, bytes(range(32)))])
        self.assertIsNone(base['state'])

    def test_admission_refuses_a_base_that_is_not_the_records(self):
        with self.assertRaisesRegex(H.Refused, 'runs differ from the record'):
            self.admit(self.base_record(segments=[[0x1000, 0x1010]]))
        rec = self.base_record()
        H.B.write_hex([(0x1000, bytes(32))], self.root / 'sd.hex')
        with self.assertRaisesRegex(H.Refused, 'base image sd.hex is missing or changed since the record'):
            self.admit(rec)
        with self.assertRaisesRegex(H.Refused, r"its base image \[\] is not the profile's \['sd.hex', 'uicr.hex'\]"):
            self.admit(self.record())
        H.B.write_hex([(0x1000, bytes(range(32)))], self.root / 'sd.hex')
        rec = self.base_record()
        del self.BP.BOARDS['rig_jlink']['base']
        with self.assertRaisesRegex(H.Refused, r"is not the profile's \[\]: rebuild it"):
            self.admit(rec)

    def test_admission_refuses_a_base_with_nothing_to_verify(self):
        (self.root / 'sd.hex').write_text(':00000001FF\n')   # EOF only; uicr.hex's run is all excluded
        with self.assertRaisesRegex(H.Refused, 'base image: sd.hex, uicr.hex: no runs outside the excluded ranges'):
            self.admit(self.base_record(segments=[]))

    def sessions(self, *problems):
        """run_jlink_commands' scripts, each session judged by the next of `problems`."""
        self.A.flash.jlink_problem.side_effect = list(problems)
        self.A.flash.run_jlink_commands.side_effect = lambda f, cmds, **kw: mock.Mock(cmds=cmds)
        return lambda: [c[0][1] for c in self.A.flash.run_jlink_commands.call_args_list]

    def base(self):
        return {'hex': 'b.hex', 'bins': [(0x1000, 'b-1000.bin')], 'state': None}

    def test_a_matching_base_is_left_alone(self):
        base, scripts = self.base(), self.sessions('')
        self.assertEqual(H.ensure_base(self.flasher, base, self.dir, mock.Mock()), '')
        self.assertEqual((scripts(), base['state']), ([['halt', 'verifybin b-1000.bin,0x1000']], 'matched'))

    def test_a_proven_difference_rewrites_the_base_with_no_reset_or_go(self):
        base, scripts = self.base(), self.sessions('stopped', '')
        self.A.flash.jlink_verify_differs.return_value = 'verifybin b-1000.bin,0x1000'
        self.assertEqual(H.ensure_base(self.flasher, base, self.dir, mock.Mock()), '')
        self.assertEqual(scripts()[1], ['halt', 'loadfile b.hex 0 noreset', 'verifybin b-1000.bin,0x1000'])
        self.assertEqual(base['state'], 'rewritten: the run at 0x1000 differed')
        self.sessions('stopped', 'loadfile failed')
        self.assertEqual(H.ensure_base(self.flasher, self.base(), self.dir, mock.Mock()),
                         'base rewrite after the run at 0x1000 differed: loadfile failed')

    def test_a_check_that_proves_nothing_writes_nothing(self):
        base, scripts = self.base(), self.sessions('JLinkExe exit 1')
        self.A.flash.jlink_verify_differs.return_value = None
        why = H.ensure_base(self.flasher, base, self.dir, mock.Mock())
        self.assertEqual((why, len(scripts()), base['state']),
                         ('base check: JLinkExe exit 1 (nothing written)', 1, None))

    def test_admission_parses_the_bytes_it_hashed(self):
        seen = []
        real = H.B.base_runs
        with mock.patch.object(H.B, 'base_runs', lambda b, root: seen.append(root) or real(b, root=root)):
            self.admit(self.base_record())
        self.assertEqual(seen, [self.dir / 'run' / 'base' / 'files'])   # the run dir's copies, never the checkout

    def test_a_jlink_flash_checks_the_base_first_and_the_row_names_its_state(self):
        calls = []
        with mock.patch.object(H, 'ensure_base', lambda f, b, d, t: calls.append('base') or 'base check: x'):
            why = H.flash(self.flasher, {'hex': 'a.hex', 'base': {'state': None}}, self.dir, mock.Mock())
        self.assertEqual((why, calls), ('base check: x', ['base']))
        self.A.flash.flash_jlink.assert_not_called()

    def test_a_failed_check_after_a_matched_one_reports_no_stale_state(self):
        base, _ = {**self.base(), 'state': 'matched'}, self.sessions('JLinkExe exit 1')
        self.A.flash.jlink_verify_differs.return_value = None
        H.ensure_base(self.flasher, base, self.dir, mock.Mock())
        self.assertIsNone(base['state'])

    def rewritten(self, why, dev):
        """flash_and_enumerate after a base rewrite, then (why, dev)."""
        def fe(name, board, image, *a):
            image['base']['state'] = 'rewritten: the run at 0x1000 differed'
            return why, 'detached', dev
        return mock.patch.object(H, 'flash_and_enumerate', fe)

    def test_every_row_after_a_flash_names_the_base_state(self):
        image = {'vidPid': '1234:5678', 'elf': 'a.elf', 'hex': 'a.hex', 'base': self.base(), 'uid': 'JUID'}
        board, said = self.board('rig_jlink'), 'rewritten: the run at 0x1000 differed'
        self.A.usb.usb_devices.return_value = []
        for why, dev in (('J-Link flash: x', None), ('', None)):
            with self.rewritten(why, dev):
                self.assertEqual(H.step('rig_jlink', board, image, 'echo', self.dir, mock.Mock())['base'], said)
            with self.rewritten(why, dev):
                self.assertEqual(H.flash_only('rig_jlink', board, image, self.dir, None)['base'], said)
        with mock.patch.object(H, 'flash', lambda f, image, *a: image['base'].update(state='matched') or ''):
            self.assertEqual(H.flash_only('rig_host', self.board('rig_host'), image, self.dir, None)['base'],
                             'matched')
        with mock.patch.object(H, 'step', return_value={'pass': False, 'detail': 'x', 'base': said}):
            self.assertEqual(H.restore('rig_jlink', board, {'echo': image}, self.dir, None)['base'], said)


class Step(Base):
    def test_a_test_function_gets_the_roster_board(self):
        seen = mock.Mock(return_value=(True, 'echoed'))
        self.HP.TEST_FUNCS['echo'] = seen
        board = self.board('rig_jlink')
        dev = {'busport': '1-1', 'dir': '/x'}
        with mock.patch.object(H, 'flash_and_enumerate', return_value=('', '', dev)):
            row = H.step('rig_jlink', board, {'vidPid': '1234:5678', 'uid': 'JUID'}, 'echo', self.dir, mock.Mock())
        self.assertEqual((row['pass'], row['device']), (True, '1-1'))
        a = seen.call_args[0]
        self.assertEqual((a[0], len(a[1]), a[4], a[5]), (dev, 8, self.dir, board))   # dev, nonce, ..., run_dir, board

    def test_host_side_failure_is_the_tests_and_an_unproven_child_is_unclean(self):
        tracker = mock.Mock()
        self.HP.TEST_FUNCS['inout'] = mock.Mock(side_effect=OSError('boom'))
        self.assertEqual(H.run_test('inout', {}, tracker, self.dir, {}), (False, 'OSError: boom'))
        tracker.check.side_effect = H.Unclean('read-block: cleanup unknown')
        with mock.patch.object(H, 'flash_and_enumerate', return_value=('', '', {'busport': '1-1', 'dir': '/x'})), \
                self.assertRaises(H.Unclean):
            H.step('rig_jlink', self.board('rig_jlink'), {'vidPid': '1234:5678', 'uid': 'JUID'}, 'inout', self.dir,
                   tracker)

    def test_no_new_enumeration_fails_naming_the_dut(self):
        self.A.usb.usb_devices.return_value = [{'busport': '3-1'}]
        with mock.patch.object(H, 'flash_and_enumerate', return_value=('', 'detached', None)):
            row = H.step('rig_ocd', self.board('rig_ocd'), {'vidPid': '239a:cafe', 'uid': 'OUID'}, 'echo', self.dir,
                         mock.Mock())
        self.assertFalse(row['pass'])
        self.assertIn("no 239a:cafe with serial OUID enumerated anew within 20s (that VID:PID at: ['3-1'])",
                      row['detail'])

    def test_a_host_board_runs_the_profiles_host_step(self):
        self.HP.step_host = mock.Mock(return_value={'test': 'info', 'pass': True})
        board, tracker = self.board('rig_host'), mock.Mock()
        self.assertEqual(H.step('rig_host', board, {'elf': 'x'}, 'info', self.dir, tracker)['pass'], True)
        self.HP.step_host.assert_called_once_with('rig_host', board, {'elf': 'x'}, 'info', self.dir, tracker)
        tracker.check.side_effect = H.Unclean('openocd: cleanup unknown')   # its passing row proves nothing then
        with self.assertRaises(H.Unclean):
            H.step('rig_host', board, {'elf': 'x'}, 'info', self.dir, tracker)

    def test_a_check_returning_past_an_unproven_child_is_unclean(self):
        tracker = mock.Mock()
        tracker.check.side_effect = H.Unclean('read-block: cleanup unknown')
        self.HP.TEST_FUNCS['echo'] = lambda *a: (True, 'echoed')
        with self.assertRaises(H.Unclean):
            H.run_test('echo', {}, tracker, self.dir, {})

    def test_restore_runs_the_roles_restore_test_on_its_restoration_sketch(self):
        seen = []
        images = {'echo': 'echo image', 'info': 'info image'}
        with mock.patch.object(H, 'step', lambda name, board, image, test, *a: seen.append((image, test)) or
                               {'pass': True, 'detail': 'ok'}):
            self.assertEqual(H.restore('rig_ocd', {}, images, self.dir, None),
                             {'pass': True, 'state': 'echo restored', 'evidence': 'ok'})
            H.restore('rig_host', {}, images, self.dir, None)
        self.assertEqual(seen, [('echo image', 'echo'), ('info image', 'info')])


class Battery(Base):
    def run_board(self, step=None, restore=None, admit=None, probe='', **over):
        rec = self.record(**over)
        board = self.board('rig_jlink')
        with mock.patch.object(H, 'probe_present', return_value=probe), \
                mock.patch.object(H, 'admit', admit or (lambda *a, **k: (json.loads(rec.read_text()),
                                                                         {'echo': {'sha256': {},
                                                                                   'fqbn': 'vend:arch:rig_jlink'}}))), \
                mock.patch.object(H, 'step', step or (lambda *a: {'test': 'echo', 'pass': True, 'detail': 'ok'})), \
                mock.patch.object(H, 'restore', restore or (lambda *a: {'pass': True, 'state': 'echo restored',
                                                                        'evidence': 'ok'})), \
                mock.patch.object(H.Tracker, '__init__', fake_tracker_init):
            return H.run_board('rig_jlink', board, ['echo'], rec, self.roster, self.dir / 'run', None)

    def test_pass_releases_the_protected_lock(self):
        row = self.run_board()
        self.assertTrue(row['pass'])
        self.assertEqual(H.verdict(row), 'pass')
        self.assertEqual(self.lock.taken[0][:3], ('rig_jlink', 'hil_test.py', True))
        self.assertEqual(self.lock.taken[0][3], {'runDir': str(self.dir / 'run' / 'rig_jlink')})   # the board alone
        self.assertEqual((len(self.lock.released), self.lock.verdicts), (1, ['restored']))
        self.assertEqual(row['firmware']['head'], 'abc')
        self.assertEqual(row['firmware']['fqbns'], {'echo': 'vend:arch:rig_jlink'})
        self.assertEqual(row['firmware']['driftedHeaders'], [])

    def test_firmware_names_the_headers_a_core_copy_drifted(self):
        hdr = lambda c, m: {'path': f'/core/{c}', 'counterpart': c, 'matches': m}
        sketches = {'echo': {'foreignHeaders': [hdr('src/b.h', False), hdr('src/ok.h', True)]},
                    'info': {'foreignHeaders': [hdr('src/a.h', False), hdr('src/b.h', False)]}}
        row = self.run_board(sketches=sketches)
        self.assertEqual(row['firmware']['driftedHeaders'], ['src/a.h', 'src/b.h'])

    def test_failed_test_is_a_fail_after_cleanup(self):
        row = self.run_board(step=lambda *a: {'test': 'echo', 'pass': False, 'detail': 'no echo'})
        self.assertEqual((H.verdict(row), len(self.lock.released)), ('fail', 1))
        self.assertEqual(H.exit_code([row]), 1)

    def test_surviving_child_ends_the_lock_and_logs_its_receipt(self):
        def step(*a):
            a[-1].pending.append({'receipt': {'pid': 7}})
            raise H.Unclean('openocd: cleanup pending')
        row = self.run_board(step=step)
        self.assertEqual(H.verdict(row), 'blocker')
        self.assertEqual((row['cleanup']['state'], row['cleanup']['released']), ('pending', True))
        self.assertEqual(self.lock.ended, [(['rig_jlink'], row['cleanup']['evidence'], [{'pid': 7}])])
        self.assertEqual((self.lock.released, self.lock.pending), ([], {}))
        self.assertNotIn('logError', row['cleanup'])
        self.assertEqual(H.exit_code([row]), 4)

    def test_a_passing_restore_check_past_an_unproven_child_fails_the_cleanup(self):
        calls = []

        def echo(dev, nonce, deadline, tracker, *a):   # the test step clean, the restore's leaves a child unproven
            calls.append(dev)
            if len(calls) == 2:
                tracker._note('unknown', {'pid': 7}, ['probe-tool'])
            return True, 'echoed'
        self.HP.TEST_FUNCS['echo'] = echo
        images = {'echo': {'sha256': {}, 'fqbn': 'vend:arch:rig_jlink', 'vidPid': '1234:5678', 'uid': 'JUID'}}
        with mock.patch.object(H, 'flash_and_enumerate', return_value=('', '', {'busport': '1-1', 'dir': '/x'})):
            row = self.run_board(step=H.step, restore=H.restore,
                                 admit=lambda *a, **k: (json.loads(self.record().read_text()), images))
        self.assertEqual(len(calls), 2)
        self.assertEqual((row['tests'][0]['pass'], row['cleanup']['state'], H.verdict(row)),
                         (True, 'pending', 'blocker'))
        self.assertEqual((self.lock.verdicts, self.lock.ended[0][2]), (['failed'], [{'pid': 7}]))
        self.assertEqual(row['cleanup']['pending'], [{'receipt': {'pid': 7}}])

    def test_unrecheckable_child_is_logged_and_the_next_run_proceeds(self):
        lost = {'receipt': {'unrecheckable': ['JLinkExe'], 'at': 1.0}}

        def step(*a):
            a[-1].pending.append(lost)
            raise H.Unclean('JLinkExe: cleanup unknown')
        row = self.run_board(step=step)
        self.assertEqual((row['cleanup']['pending'], H.verdict(row)), ([lost], 'blocker'))
        self.assertEqual(self.lock.ended[0][2], [lost['receipt']])
        self.lock.failures['rig_jlink'] = [{'id': 'f1', 'receipts': [lost['receipt']], 'stays': True}]
        row = self.run_board()   # the next run is not refused: it reports the failure and runs
        self.assertEqual((H.verdict(row), row['ran'], row['previousCleanupFailure']['id']), ('pass', True, 'f1'))
        self.assertEqual((row['cleanup']['restoredNote'], self.lock.restored), ('f1 stays open', []))

    def test_a_passing_restore_marks_the_earlier_failure_restored(self):
        self.lock.failures['rig_jlink'] = [{'id': 'f1', 'receipts': [{'pid': 9}]}]
        self.A.process.recheck.return_value = 'done'
        row = self.run_board()
        self.assertEqual((H.verdict(row), self.lock.restored), ('pass', [('rig_jlink', 'f1')]))
        self.assertNotIn('restoredNote', row['cleanup'])

    def test_a_passing_restore_hands_every_open_failure_to_hil_lock(self):
        self.lock.failures['rig_jlink'] = [{'id': 'fA', 'stays': True}, {'id': 'fB'}]
        row = self.run_board()
        self.assertEqual((row['previousCleanupFailure']['id'], row['openCleanupFailures']), ('fB', 2))
        self.assertEqual(self.lock.restored, [('rig_jlink', 'fB')])
        self.assertEqual(row['cleanup']['restoredNote'], 'fA stays open')

    def test_a_failed_restore_resolves_nothing(self):
        self.lock.failures['rig_jlink'] = [{'id': 'f1'}]
        self.run_board(restore=lambda *a: {'pass': False, 'state': 'unknown', 'evidence': 'no echo'})
        self.assertEqual(self.lock.restored, [])

    def test_failed_restore_releases_the_board_and_logs_it(self):
        row = self.run_board(restore=lambda *a: {'pass': False, 'state': 'unknown', 'evidence': 'no echo'})
        self.assertEqual((H.verdict(row), row['cleanup']['released']), ('blocker', True))
        self.assertEqual(self.lock.ended, [(['rig_jlink'], 'no echo', [])])

    def test_an_unlogged_failure_is_reported(self):
        self.lock.end_errors = {'rig_jlink': ['log: disk full']}
        row = self.run_board(restore=lambda *a: {'pass': False, 'state': 'unknown', 'evidence': 'x'})
        self.assertEqual((row['cleanup']['logError'], row['cleanup']['released']), ('log: disk full', True))
        self.assertEqual(H.exit_code([row]), 4)

    def test_harness_error_is_a_blocker(self):
        def step(*a):
            raise RuntimeError('bug')
        row = self.run_board(step=step)
        self.assertEqual((H.verdict(row), row['cleanup']['state']), ('blocker', 'unknown'))

    def test_refused_record_is_not_run_and_untouched(self):
        def admit(*a, **k):
            raise H.Refused('stale')
        row = self.run_board(admit=admit)
        self.assertEqual((H.verdict(row), row['cleanup']['state'], len(self.lock.released)),
                         ('not-run', 'untouched', 1))

    def test_an_older_engines_pending_children_are_reported_not_a_refusal(self):
        self.lock.pending[('rig_jlink', H.PENDING_KIND)] = [{'receipt': {'pid': 9}}]
        self.A.process.recheck.return_value = 'pending'
        row = self.run_board()
        self.assertEqual((H.verdict(row), row['ran'], len(self.lock.released)), ('pass', True, 1))
        self.assertIn('older engine', row['previousPending'])
        self.A.process.recheck.return_value = 'done'
        row = self.run_board()
        self.assertNotIn('previousPending', row)
        self.assertEqual(self.lock.pending, {})

    def test_the_cleanup_verdict(self):
        """A failed cleanup over a restoration over an untouched board, whatever the tests did."""
        failed_step = lambda *a: {'test': 'echo', 'pass': False, 'detail': 'no echo'}   # noqa: E731
        bad_restore = lambda *a: {'pass': False, 'state': 'unknown', 'evidence': 'no echo'}   # noqa: E731

        def interrupted(*a):
            raise KeyboardInterrupt

        def refused(*a, **k):
            raise H.Refused('stale')
        for kw, verdict, row_verdict in (({}, 'restored', 'pass'), ({'step': failed_step}, 'restored', 'fail'),
                                         ({'admit': refused}, 'clean', 'not-run'),
                                         ({'step': failed_step, 'restore': bad_restore}, 'failed', 'blocker'),
                                         ({'step': interrupted}, 'failed', 'blocker')):
            with self.subTest(kw=list(kw), verdict=verdict):
                self.lock.verdicts.clear()
                row = self.run_board(**kw)
                self.assertEqual((self.lock.verdicts, H.verdict(row)), ([verdict], row_verdict))
        with mock.patch.object(H, 'BOARD_BUDGET', H.STEP_MAX):   # no test ran: nothing touched
            self.lock.verdicts.clear()
            self.run_board()
        self.assertEqual(self.lock.verdicts, ['clean'])

    def test_a_lock_that_did_not_end_as_its_verdict_said_is_a_blocker(self):
        def unlogged(handles, reason, **kw):
            return {'rig_jlink': ['cleanup log not written: disk full']}
        self.lock.end_failed = unlogged
        row = self.run_board(restore=lambda *a: {'pass': False, 'state': 'unknown', 'evidence': 'no echo'})
        self.assertEqual((H.verdict(row), row['cleanup']['lock'], row['cleanup']['logError']),
                         ('blocker', 'rig_jlink: fake lock', 'cleanup log not written: disk full'))

    def test_interrupt_keeps_the_row_and_ends_the_lock(self):
        def step(*a):
            raise KeyboardInterrupt
        row = self.run_board(step=step)
        self.assertTrue(row['interrupted'])
        self.assertEqual((row['cleanup']['released'], len(self.lock.ended)), (True, 1))

    def test_an_interrupt_in_the_bodys_handler_before_it_fails_the_cleanup_is_no_restoration(self):
        class Bug(RuntimeError):
            def __str__(self):   # the handler formats it first: the interrupt lands before it fails the cleanup
                raise KeyboardInterrupt

        def step(*a):
            raise Bug
        row = self.run_board(step=step)
        self.assertEqual((self.lock.verdicts, row['cleanup']['pass'], row['interrupted']), (['failed'], False, True))
        self.assertEqual(len(self.lock.ended), 1)

    def test_absent_probe_is_not_run_before_the_lock(self):
        row = self.run_board(probe='probe 1 is not on this host\'s bus')
        self.assertEqual((H.verdict(row), self.lock.taken), ('not-run', []))

    def test_locked_and_blocked_boards(self):
        def locked(*a, **k):
            raise FakeLock.BoardLocked('held by ci')
        self.lock.take_board_lock = locked
        row = self.run_board()
        self.assertEqual((row['locked'], H.verdict(row)), (True, 'not-run'))

        def blocked(*a, **k):
            raise FakeLock.RecoveryBlocked('cleanup holder')
        self.lock.take_board_lock = blocked
        row = self.run_board()
        self.assertEqual((row['recoveryBlocker'], H.verdict(row)), (True, 'blocker'))

    def test_budget_stops_starting_tests(self):
        with mock.patch.object(H, 'BOARD_BUDGET', H.STEP_MAX):
            row = self.run_board()
        self.assertFalse(row['ran'])
        self.assertIn('budget', row['tests'][0]['detail'])

    def test_run_gives_each_board_the_requested_tests_of_its_role(self):
        seen = {}

        def run_board(name, board, tests, *a):
            seen[name] = tests
            return {'board': name, 'ran': True, 'pass': True, 'locked': False, 'recoveryBlocker': False,
                    'tests': [], 'cleanup': {'pass': True, 'state': 'x'}, 'detail': ''}
        args = argparse.Namespace(board=['rig_ocd', 'rig_host'], test=['echo'], roster=str(self.roster),
                                  record_dir=str(self.dir), run_dir=str(self.dir / 'run'), staged=None)
        self.A.report.ReportError, self.A.report.publish.return_value = Exception, ('hil_report.json',)
        self.A.report.BodySchema = lambda **kw: argparse.Namespace(**kw)
        with mock.patch.object(H, 'run_board', run_board), \
                mock.patch.object(H.shutil, 'which', return_value='/bin/x'), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(H.cmd_run(args), 0)
        self.assertEqual(seen, {'rig_ocd': ['echo']})   # the host board is not run, nor reported
        self.assertEqual(self.A.report.make_meta.call_args.kwargs['selection'], ['rig_ocd'])
        self.assertEqual(self.A.report.start_attempt.call_args[0][1].name, 'fake-usb-hil')   # the profile's schema

    def test_run_fails_unless_its_report_stands(self):
        row = {'board': 'rig_ocd', 'ran': True, 'pass': True, 'locked': False, 'recoveryBlocker': False, 'tests': [],
               'cleanup': {'pass': True, 'state': 'restored'}, 'detail': ''}
        args = argparse.Namespace(board=['rig_ocd'], test=['echo'], roster=str(self.roster), record_dir=str(self.dir),
                                  run_dir=str(self.dir / 'run'), staged=None)

        class ReportError(Exception):
            pass
        self.A.report.ReportError = ReportError
        self.A.report.publish.side_effect = ReportError('replace: disk full')
        for outcome, code in (('repaired', 0), ('withdrawn', 1), ('removed', 1), ('unresolved', 1), ('refused', 1)):
            self.A.report.recover_publish.return_value = argparse.Namespace(outcome=outcome, problems=[])
            with self.subTest(outcome=outcome), mock.patch.object(H, 'run_board', return_value=dict(row)), \
                    mock.patch.object(H.shutil, 'which', return_value='/bin/x'), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(H.cmd_run(args), code)
                got = json.loads(out.getvalue())
                self.assertEqual((got['pass'], got['exitCode'], got['reportPath'] is None),
                                 (code == 0, code, outcome != 'repaired'))
                self.assertIn(f'recovery {outcome}', got['reportError'])

    def test_run_refuses_a_missing_flasher_tool_before_hardware(self):
        args = argparse.Namespace(board=['rig_esp'], test=None, roster=str(self.roster), record_dir=str(self.dir),
                                  run_dir=None, staged=None)
        with mock.patch.object(H.shutil, 'which', return_value=None), \
                self.assertRaisesRegex(H.Refused, 'rig_esp: esptool not on PATH'):
            H.cmd_run(args)

    def test_unknown_board_refused_before_hardware(self):
        code, out = self.main(['run', '-b', 'nope', str(self.roster)])
        self.assertEqual(code, 2)
        self.assertIn('nope', out['error'])


class FakeCoreDut:
    """A core HIL sketch on a fake pyserial port: answers INFO, ECHO, TIME and DELAY (arduino_hil's core battery
    protocol) off the host's monotonic clock; `info`, `clock` (DUT ms per host ms) and `corrupt` bend it."""

    def __init__(self, info, clock=1.0, corrupt=False):
        self.info, self.clock, self.corrupt = info, clock, corrupt
        self.inbuf, self.out, self.t0 = b'', b'', time.monotonic()
        self.in_waiting, self.write_timeout = 0, None

    def __call__(self, tty, baud, timeout):   # serial.Serial(tty, 115200, timeout=...)
        self.tty = tty
        return self

    def now_us(self):
        return int((time.monotonic() - self.t0) * 1e6 * self.clock)

    def reset_input_buffer(self):
        self.out = b''

    def close(self):
        pass

    def write(self, data):
        self.inbuf += data
        while b'\n' in self.inbuf:
            line, rest = self.inbuf.split(b'\n', 1)
            words = line.decode().split()
            if words[0] == 'ECHO':
                n = int(words[2])
                if len(rest) < n:
                    return
                data, self.inbuf = rest[:n], rest[n:]
                back = bytes([data[0] ^ 1]) + data[1:] if self.corrupt else data
                self.out += back + f'HIL_RESULT {words[1]} echo PASS len={n} crc={zlib.crc32(data):08x}\n'.encode()
                continue
            self.inbuf = rest
            if words[0] == 'INFO':
                self.out += (f'HIL_INFO {words[1]} ' + ' '.join(f'{k}={v}' for k, v in self.info.items()) +
                             '\n').encode()
            elif words[0] == 'TIME':
                us = self.now_us()
                self.out += f'HIL_RESULT {words[1]} time PASS ms={us // 1000} us={us}\n'.encode()
            elif words[0] == 'DELAY':
                self.out += f'HIL_RESULT {words[1]} delay PASS us={int(words[2]) * 1000 + 50}\n'.encode()

    def read(self, n):
        got, self.out = self.out[:n], self.out[n:]
        return got


class CoreBattery(Base):
    """#488: the shared core battery: CORE_TESTS entries run arduino_hil's cdc and timing checks."""

    def setUp(self):
        super().setUp()
        self.HP.ECHO_LENGTHS, self.HP.TIMING_SPAN, self.HP.DELAY_MS = (1, 64, 65), 0.05, 20   # a fresh profile
        self.patch(H, 'node', lambda dev, pattern, deadline: '/dev/ttyACM9')
        self.dev = {'busport': '1-1', 'dir': '/sys/x'}
        self.run_dir = tmpdir(self)
        self.board = {'name': 'rig_ocd'}   # BUILD.BOARDS family 'fa', no chip

    def check(self, kind, stack, dut):
        self.serial.Serial = dut
        return H.CORE_KINDS[kind](stack)(self.dev, 'n1', time.monotonic() + 10, None, self.run_dir, self.board)

    def test_cdc_passes_against_a_well_behaved_sketch_and_logs_the_exchange(self):
        ok, detail = self.check('cdc', 'tinyusb', FakeCoreDut({'stack': 'tinyusb', 'chip': 'fa', 'f_cpu': '48'}))
        self.assertTrue(ok, detail)
        self.assertEqual(detail, '/dev/ttyACM9: tinyusb stack, f_cpu=48: echoed [1, 64, 65] bytes')
        log = (self.run_dir / 'core-n1.log').read_text()
        self.assertIn('> INFO n1i', log)
        self.assertIn('HIL_RESULT n1e2 echo PASS len=65', log)

    def test_cdc_fails_on_the_wrong_stack_or_chip_or_bytes(self):
        for info, corrupt, why in (({'stack': 'arduino', 'chip': 'fa'}, False, "INFO {'stack': 'arduino'}"),
                                   ({'stack': 'tinyusb', 'chip': 'fb'}, False, "INFO {'chip': 'fb'}"),
                                   ({'stack': 'tinyusb', 'chip': 'fa'}, True, 'ECHO 1: 1 bytes back, differing')):
            with self.subTest(why=why):
                ok, detail = self.check('cdc', 'tinyusb', FakeCoreDut(info, corrupt=corrupt))
                self.assertFalse(ok)
                self.assertIn(why, detail)

    def test_the_chip_is_the_boards_chip_else_its_family(self):
        self.assertEqual(H.core_chip({'name': 'rig_ocd'}), 'fa')
        self.assertEqual(H.core_chip({'name': 'rig_esp'}), 'esp32s3')
        self.assertIsNone(H.core_chip({'name': 'nowhere'}))

    def test_timing_passes_on_a_true_clock_and_fails_on_a_fast_one(self):
        self.HP.INFO_DETAIL = ('crystalless',)
        info = {'stack': 'arduino', 'chip': 'fa', 'f_cpu': '120', 'crystalless': '1'}
        ok, detail = self.check('timing', 'arduino', FakeCoreDut(info))
        self.assertTrue(ok, detail)
        self.assertRegex(detail, r'^/dev/ttyACM9: f_cpu=120 crystalless=1: millis \d+ ms over host .* delay\(20\) '
                                 r'20050 us$')
        ok, detail = self.check('timing', 'arduino', FakeCoreDut(info, clock=1.2))
        self.assertFalse(ok)
        self.assertIn('millis()', detail)

    def test_the_timing_bracket_allows_one_millis_tick_either_way(self):
        # two whole-ms readings 50.9 ms apart can differ by 50: a true clock is not refused for its resolution
        self.assertEqual(H.core_timing_problem(50, 50.9, 51.0), '')
        self.assertEqual(H.core_timing_problem(51, 50.0, 50.0), '')
        self.assertIn('outside the host bracket', H.core_timing_problem(49, 50.9, 51.0))
        self.assertIn('outside the host bracket', H.core_timing_problem(52, 50.0, 50.0))

    def test_a_rejected_reply_fails_the_test_naming_it(self):
        dut = FakeCoreDut({'stack': 'tinyusb', 'chip': 'fa'})
        real = dut.write

        def write(data):
            real(data)
            dut.out = dut.out.replace(b'echo PASS', b'echo FAIL')
        dut.write = write
        ok, detail = self.check('cdc', 'tinyusb', dut)
        self.assertEqual((ok, detail), (False, '/dev/ttyACM9: echo: HIL_RESULT n1e0 echo FAIL len=1 crc='
                                               + detail.rsplit('crc=', 1)[1]))

    def test_core_tests_resolve_and_bind_checks_them(self):
        self.patch(H, 'P', None)
        hp = fake.hil_profile(self.BP, TEST_FUNCS={'inout': lambda *a: (True, ''), 'probe': lambda *a: (True, '')},
                              CORE_TESTS={'echo': ('cdc', 'tinyusb')})
        self.assertIs(H.bind(hp), H)
        self.assertEqual(H.test_func('echo').__qualname__, 'core_cdc_test.<locals>.test')
        self.assertIs(H.test_func('probe'), hp.TEST_FUNCS['probe'])
        for core, why in (({'echo': ('rtos', 'x')}, 'CORE_TESTS entries neither'),
                          ({'echo': ('cdc', 'x'), 'probe': ('cdc', 'x')}, 'both define'),
                          ({}, 'TEST_FUNCS with CORE_TESTS and ROLE_TESTS')):
            self.patch(H, 'P', None)
            with self.subTest(why=why), self.assertRaisesRegex(RuntimeError, why):
                H.bind(fake.hil_profile(self.BP, TEST_FUNCS=hp.TEST_FUNCS, CORE_TESTS=core))
        self.assertIn('battery', H.B.PROFILE_FEATURES)


class Manual(Base):
    def held(self, **kw):
        self.lock.records['rig_jlink'] = {'reason': 'mine', 'pid': 1}
        return argparse.Namespace(**{'board': 'rig_jlink', 'under_hold': 'mine', 'roster': str(self.roster),
                                     'staged': None, 'bundle': None, **kw})

    def test_unclean_manual_flash_logs_a_failed_cleanup(self):
        for exc in (H.Unclean('JLinkExe: cleanup pending'), RuntimeError('boom'), KeyboardInterrupt()):
            with self.subTest(exc=type(exc).__name__):
                self.lock.logged.clear()
                args = self.held(cmd='flash', build_record=str(self.record(experimental=True)), sketch='echo')

                def unclean(*a):
                    a[-1].pending.append({'receipt': {'pid': 7}})
                    raise exc
                with mock.patch.object(H, 'git_identity', return_value=('abc', '')), \
                        mock.patch.object(H, 'flash_only', unclean), contextlib.redirect_stdout(io.StringIO()), \
                        mock.patch.object(H.Tracker, '__init__', fake_tracker_init):
                    self.assertEqual(H.manual(args), 4)
                self.assertEqual([(b, r) for b, _, r in self.lock.logged], [('rig_jlink', [{'pid': 7}])])
                self.assertEqual(self.lock.pending, {})

    def test_staged_flash_admits_against_the_manifest_and_keeps_a_result(self):
        rec = self.record()
        args = self.held(cmd='flash', build_record=str(rec), staged='manifest.json', sketch='echo')
        flashed = mock.Mock(return_value={'pass': True, 'detail': 'flashed'})
        with mock.patch.object(H, 'verify_staged', return_value={'head': 'abc', 'files': {}}), \
                mock.patch.object(H, 'git_identity', side_effect=AssertionError('a staged tree has no git')), \
                mock.patch.object(H, 'flash_only', flashed), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(H.Tracker, '__init__', fake_tracker_init):
            self.assertEqual(H.manual(args), 0)
        result = json.loads(next((self.root / 'build/hil-manual').glob('rig_jlink-flash-*/result.json')).read_text())
        self.assertEqual((result['pass'], result['record'], result['experimental']), (True, str(rec), False))

    def test_exec_with_a_surviving_child_is_unclean_not_a_pass(self):
        args = self.held(cmd='exec', argv=['sleep', '9'], timeout=5)
        self.A.process.run_tracked.return_value = mock.Mock(returncode=0, stdout='', stderr='', cleanup='pending',
                                                            receipt={'pid': 5})
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(H.manual(args), 4)
        self.assertEqual(json.loads(out.getvalue())['survivors'], [{'receipt': {'pid': 5}}])
        self.assertEqual([r for _, _, r in self.lock.logged], [[{'pid': 5}]])

    def test_a_console_reset_raising_past_an_unproven_child_is_unclean(self):
        args = self.held(cmd='console', reset=True, baud=115200, seconds=1)
        lost = OSError(5, 'supervisor lost')
        lost.cleanup, lost.receipt = 'unknown', {'pid': 5}
        self.A.process.run_tracked.side_effect = lost
        self.A.flash.reset_jlink.side_effect = lambda flasher, timeout, run: run(['JLinkExe'], timeout)
        self.serial.Serial = mock.MagicMock()
        with mock.patch.object(H, 'console_tty', return_value='/dev/ttyX'), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(H.manual(args), 4)
        result = json.loads(next((self.root / 'build/hil-manual').glob('rig_jlink-console-*/result.json')).read_text())
        self.assertEqual(result['survivors'], [{'receipt': {'pid': 5}}])
        self.assertEqual([r for _, _, r in self.lock.logged], [[{'pid': 5}]])

    def test_check_refuses_two_devices_carrying_the_duts_serial(self):
        """Neither is known to be the DUT: a structured refusal on stdout and in result.json, not a crash."""
        self.lock.records['rig_jlink'] = {'reason': 'mine', 'pid': 1}
        self.A.usb.usb_scan.return_value = [{'busport': '21-1.3', 'ino': 1, 'serial': 'JUID'},
                                            {'busport': '21-1.4', 'ino': 2, 'serial': 'JUID'}]
        image = {'uid': 'JUID', 'vidPid': '1234:5678'}
        with mock.patch.object(H, 'admit_sketch', return_value=({'record': 'r'}, image, {})), \
                mock.patch.object(H, 'run_test') as run_test:
            code, out = self.main(['check', '-b', 'rig_jlink', '--under-hold', 'mine', '--build-record', 'r.json',
                                   str(self.roster)])
        why = "rig_jlink: 2 1234:5678 devices carry the DUT's serial JUID, at ['21-1.3', '21-1.4']"
        self.assertEqual((code, out), (2, {'pass': False, 'error': why}))
        self.assertEqual(self.refusal_recorded('check'), {'pass': False, 'board': 'rig_jlink', 'error': why})
        run_test.assert_not_called()

    def test_a_busy_probe_refuses_a_session_command_before_its_tool(self):
        self.lock.records['rig_jlink'] = {'reason': 'mine', 'pid': 1}
        self.lock.failures['rig_jlink'] = [{'id': 'f1', 'receipts': []}]
        for outcome, why in (({'return_value': [{'pid': 7, 'cmd': 'openocd'}]},
                              'board busy: rig_jlink in use by pid 7 (openocd)'),
                             ({'side_effect': RuntimeError('/proc hides other users')},
                              'rig_jlink: probe check: RuntimeError')):
            with self.subTest(why=why):
                self.A.flash.probe_users.configure_mock(**outcome)
                code, out = self.main(['exec', '-b', 'rig_jlink', '--under-hold', 'mine', str(self.roster), '--',
                                       'true'])
                self.assertEqual(code, 2)
                self.assertIn(why, out['error'])
                self.assertFalse(self.A.process.run_tracked.called)
                self.assertEqual((self.lock.logged, self.lock.taken, self.lock.sessions), ([], [], []))
                self.assertEqual(self.refusal_recorded('exec'), {'pass': False, 'board': 'rig_jlink',
                                                                 'error': out['error'],
                                                                 'previousCleanupFailure': {'id': 'f1',
                                                                                            'receipts': []}})
        args = self.held(cmd='restore', release=False, report=None, build_record='r.json')
        with self.assertRaisesRegex(H.Refused, 'probe check'):   # a refused restore is logged as ever
            H.manual(args)
        self.assertEqual([d for _, d, _ in self.lock.logged], ['restore refused or raised: Refused: rig_jlink: probe '
                                                               'check: RuntimeError: /proc hides other users'])
        self.lock.logged.clear()
        args = self.held(cmd='restore', release=True, report=None, build_record='r.json')
        for release_exit, code in ((0, H.RESTORE_FAILED), (1, H.RELEASE_FAILED)):   # the hold is released all the same
            with self.subTest(release_exit=release_exit), \
                    mock.patch.object(H, 'release_hold', return_value={'exit': release_exit}) as release, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(H.manual(args), code)
            release.assert_called_once_with('rig_jlink')
        self.assertEqual(len(self.lock.logged), 2)

    def test_the_session_mutex_is_taken_before_the_hold_is_checked(self):
        seen = []
        self.lock.record_state = lambda board: seen.append(list(self.lock.sessions)) or ('absent', None)
        args = self.held(cmd='exec', argv=['true'], timeout=5)
        with self.assertRaises(H.NotHeld):
            H.manual(args)
        self.assertEqual((seen, self.lock.sessions), ([['rig_jlink']], []))

    def refusal_recorded(self, cmd):
        """The result.json a refused session command left in its run dir, removed so the next one is its own."""
        results = list((self.root / 'build/hil-manual').glob(f'rig_jlink-{cmd}-*/result.json'))
        self.assertEqual(len(results), 1, results)
        out = json.loads(results[0].read_text())
        results[0].unlink()
        return out

    def test_one_session_command_at_a_time(self):
        args = self.held(cmd='exec', argv=['true'], timeout=5)
        with H.one_session_command('rig_jlink'):
            with self.assertRaisesRegex(H.Refused, 'still running: session busy') as refused:
                H.manual(args)
        self.assertEqual(self.refusal_recorded('exec'), {'pass': False, 'board': 'rig_jlink',
                                                         'error': str(refused.exception)})
        with H.one_session_command('rig_jlink'):
            pass
        self.lock.session_mutex = mock.Mock(side_effect=FakeLock.LockUnavailable('lock dir unusable'))
        with self.assertRaisesRegex(H.Refused, 'session mutex of rig_jlink is unavailable: lock dir unusable'):
            H.manual(args)
        self.assertIn('lock dir unusable', self.refusal_recorded('exec')['error'])

    def test_invocations_in_one_second_never_share_a_run_dir(self):
        """A command refused while another holds the session mutex, after that one wrote its result, and a command
        run after it, all within one second: each result.json is its own invocation's."""
        args = self.held(cmd='exec', argv=['true'], timeout=5)
        self.A.process.run_tracked.return_value = mock.Mock(returncode=0, stdout='', stderr='', cleanup='done',
                                                            receipt=None)
        real, refused = self.lock.session_mutex, []

        @contextlib.contextmanager
        def held_on(lock):
            with real(lock):
                yield
                if not refused:   # its result written, its mutex still held
                    with self.assertRaises(H.NotAdmitted) as e:
                        H.manual(args)
                    refused.append(str(e.exception))
        self.lock.session_mutex = held_on
        with mock.patch.object(H.time, 'strftime', return_value='20261112-120000'), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(H.manual(args), 0)
            self.assertEqual(H.manual(args), 0)
        results = {p.parent.name: json.loads(p.read_text())
                   for p in (self.root / 'build/hil-manual').glob('rig_jlink-exec-*/result.json')}
        self.assertEqual(sorted(results), ['rig_jlink-exec-20261112-120000', 'rig_jlink-exec-20261112-120000-2',
                                           'rig_jlink-exec-20261112-120000-3'])
        self.assertEqual([(r['pass'], r.get('error')) for _, r in sorted(results.items())],
                         [(True, None), (False, refused[0]), (True, None)])

    def test_bundle_holds_the_record_and_its_images(self):
        rec = self.record()
        bundle = self.root / 'bundles/1'
        shutil.copytree(self.root / 'build', bundle / 'build')
        (self.root / 'build/hil/rig_jlink/echo/echo.ino.elf').write_bytes(b'overwritten')
        shutil.copy2(rec, bundle / 'rec.json')
        args = self.held(build_record='rec.json', bundle='bundles/1')
        with mock.patch.object(H, 'git_identity', return_value=('abc', '')):
            _, image, _ = H.admit_sketch(args, 'echo', self.dir / 'run', None, False)
            self.assertEqual(Path(image['elf']).read_bytes(), b'elf')
            with self.assertRaisesRegex(H.Refused, 'has no sketch inout'):
                H.admit_sketch(args, 'inout', self.dir / 'run2', None, False)
            args.bundle = '../..'
            with self.assertRaisesRegex(H.Refused, 'not a directory inside'):
                H.admit_sketch(args, 'echo', self.dir / 'run', None, False)

    def test_restore_refuses_an_unrecheckable_child_of_the_report(self):
        report = self.dir / 'hil_report.json'
        report.write_text(json.dumps({'results': [{'board': 'rig_jlink', 'cleanup': {
            'receipts': [], 'pending': [{'receipt': {'unrecheckable': ['JLinkExe'], 'at': 1.0}}]}}]}))
        args = self.held(build_record=str(self.record()), report=str(report), release=False)
        with mock.patch.object(H, 'restore', return_value={'pass': True}) as restore:
            with self.assertRaisesRegex(H.Refused, 'unrecheckable'):
                H.op_restore(args, None, self.dir / 'run', None, None)
        restore.assert_not_called()

    def test_restore_refuses_a_session_result_as_its_report(self):
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True)
        failed = {'pass': False, 'state': 'unknown', 'evidence': 'no echo'}
        with mock.patch.object(H, 'restore', return_value=failed), \
                mock.patch.object(H, 'git_identity', return_value=('abc', '')), \
                mock.patch.object(H.Tracker, '__init__', fake_tracker_init), \
                mock.patch.object(H, 'release_hold', return_value={'exit': 0}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(H.manual(args), H.RESTORE_FAILED)
        session = next((self.root / 'build/hil-manual').glob('rig_jlink-restore-*/result.json'))
        self.lock.logged.clear()
        args = self.held(cmd='restore', build_record=str(self.record()), report=str(session), release=True)
        with mock.patch.object(H, 'restore') as restore, mock.patch.object(H, 'admit_sketch') as admit, \
                mock.patch.object(H.Tracker, '__init__', fake_tracker_init), \
                mock.patch.object(H, 'release_hold', return_value={'exit': 0}) as release, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(H.manual(args), H.RESTORE_FAILED)
        self.assertIn(f'--report {session} is no run report or commissioning result: no results',
                      json.loads(out.getvalue())['error'])
        admit.assert_not_called()
        restore.assert_not_called()
        release.assert_called_once_with('rig_jlink')
        self.assertEqual(len(self.lock.logged), 1)

    def test_restore_refuses_a_report_with_no_usable_results(self):
        report = self.dir / 'report.json'
        args = self.held(build_record=str(self.record()), report=str(report), release=False)
        for body, why in (('[1]', 'not a JSON object but a list'), ('{"results": {}}', 'results is a dict, not a list'),
                          ('{"results": [{"board": "rig_jlink"}]}', r'results rows \[0\] have no board and cleanup'),
                          ('{"res', 'Unterminated string')):
            with self.subTest(body=body):
                report.write_text(body)
                with mock.patch.object(H, 'admit_sketch') as admit, \
                        self.assertRaisesRegex(H.Refused, f'--report {re.escape(str(report))}.*{why}'):
                    H.op_restore(args, None, self.dir / 'run', None, None)
                admit.assert_not_called()

    def test_restore_checks_the_receipts_of_a_run_report_and_a_commissioning_result(self):
        receipt = {'pid': 7, 'at': 1.0}
        cleanup = {'evidence': 'x', 'released': True, 'receipts': [receipt]}
        run = {'pass': False, 'caveat': '', 'exitCode': 1, '_hil': {'version': 1},
               'results': [{'board': 'rig_ocd', 'cleanup': {'receipts': []}},
                           {'board': 'rig_jlink', 'cleanup': cleanup}]}
        commission = {'board': 'rig_jlink', 'rosterUid': 'JUID', 'error': 'x',
                      'results': [{'board': 'rig_jlink', 'cleanup': cleanup}]}
        report = self.dir / 'report.json'
        args = self.held(build_record=str(self.record()), report=str(report), release=False)
        for body in (run, commission):
            report.write_text(json.dumps(body))
            with self.subTest(body=body), mock.patch.object(H, 'proven_ended', return_value=False) as ended, \
                    mock.patch.object(H, 'admit_sketch') as admit, \
                    self.assertRaisesRegex(H.Refused, 'not proven ended'):
                H.op_restore(args, None, self.dir / 'run', None, None)
            ended.assert_called_once_with(receipt)
            admit.assert_not_called()

    def test_restore_release_releases_the_hold_whatever_the_restore_did(self):
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True)
        restored = {'pass': True, 'state': 'echo restored', 'evidence': 'echo'}
        failed = {'pass': False, 'state': 'unknown', 'evidence': 'no echo'}
        for restore, release_exit, code, logged in ((restored, 0, 0, 0), (failed, 0, H.RESTORE_FAILED, 1),
                                                    (restored, 1, H.RELEASE_FAILED, 0),
                                                    (H.Refused('stale'), 0, H.RESTORE_FAILED, 1)):
            with self.subTest(restore=restore, release_exit=release_exit):
                self.lock.logged.clear()
                outcome = {'side_effect': restore} if isinstance(restore, Exception) else {'return_value': restore}
                with mock.patch.object(H, 'restore', **outcome), \
                        mock.patch.object(H, 'git_identity', return_value=('abc', '')), \
                        mock.patch.object(H.Tracker, '__init__', fake_tracker_init), \
                        mock.patch.object(H, 'release_hold', return_value={'exit': release_exit}) as release, \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(H.manual(args), code)
                release.assert_called_once_with('rig_jlink')
                self.assertEqual(json.loads(out.getvalue())['pass'], code == 0)
                self.assertEqual(len(self.lock.logged), logged)

    def test_restore_release_keeps_the_final_verdict_in_result_json(self):
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True)
        with mock.patch.object(H, 'restore', return_value={'pass': True, 'state': 'echo restored', 'evidence': 'e'}), \
                mock.patch.object(H, 'git_identity', return_value=('abc', '')), \
                mock.patch.object(H.Tracker, '__init__', fake_tracker_init), \
                mock.patch.object(H, 'release_hold', return_value={'exit': 1, 'output': 'ssh dropped'}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(H.manual(args), H.RELEASE_FAILED)
        result = json.loads(next((self.root / 'build/hil-manual').glob('rig_jlink-restore-*/result.json')).read_text())
        self.assertEqual(result, json.loads(out.getvalue()))
        self.assertEqual((result['pass'], result['restored'], result['released']),
                         (False, True, {'exit': 1, 'output': 'ssh dropped'}))

    def test_restore_release_refused_before_its_run_dir_still_keeps_a_result(self):
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True,
                         staged='manifest.json')
        code, out, _ = self.release_restore(args, verify_staged=mock.Mock(side_effect=H.Refused('staged tree changed')))
        self.assertEqual(code, H.RESTORE_FAILED)
        result = json.loads(next((self.root / 'build/hil-manual').glob('rig_jlink-restore-*/result.json')).read_text())
        self.assertEqual(result, out)

    def test_restore_release_releases_before_an_interrupt_propagates(self):
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True)
        with mock.patch.object(H, 'restore', side_effect=KeyboardInterrupt), \
                mock.patch.object(H, 'git_identity', return_value=('abc', '')), \
                mock.patch.object(H.Tracker, '__init__', fake_tracker_init), \
                mock.patch.object(H, 'release_hold', return_value={'exit': 0}) as release, \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(KeyboardInterrupt):
            H.manual(args)
        release.assert_called_once_with('rig_jlink')

    def test_a_signal_as_the_release_begins_waits_until_it_ran_and_its_verdict_is_out(self):
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True)
        self.A.process.InterruptHold = load_arduino_engine('skills/hil/scripts/hil_process.py').InterruptHold
        prev = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, prev)
        released = []

        def release_hold(name):
            signal.raise_signal(signal.SIGINT)
            released.append(name)
            return {'exit': 0}
        with mock.patch.object(H, 'restore', return_value={'pass': True, 'state': 'echo restored', 'evidence': 'e'}), \
                mock.patch.object(H, 'git_identity', return_value=('abc', '')), \
                mock.patch.object(H.Tracker, '__init__', fake_tracker_init), \
                mock.patch.object(H, 'release_hold', release_hold), \
                contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(KeyboardInterrupt):
            H.manual(args)
        self.assertEqual(released, ['rig_jlink'])
        self.assertEqual(json.loads(out.getvalue())['released'], {'exit': 0})
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def release_restore(self, args, **patches):
        """restore --release under the given patches: (exit, JSON, release_hold mock); an interrupt propagates."""
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(H, 'git_identity', return_value=('abc', '')))
            stack.enter_context(mock.patch.object(H.Tracker, '__init__', patches.pop('tracker', fake_tracker_init)))
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(H, name, value))
            release = stack.enter_context(mock.patch.object(H, 'release_hold', return_value={'exit': 0}))
            out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            try:
                return H.manual(args), json.loads(out.getvalue()), release
            finally:
                release.assert_called_once_with('rig_jlink')

    def test_restore_release_releases_after_a_refused_input_or_setup_and_logs_it(self):
        def no_dir(self, run_dir):
            raise OSError('read-only file system')
        for patches, staged, why in (
                ({'verify_staged': mock.Mock(side_effect=H.Refused('staged tree changed'))}, 'manifest.json',
                 'staged tree changed'), ({'tracker': no_dir}, None, 'read-only file system')):
            with self.subTest(why):
                self.lock.logged.clear()
                args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True,
                                 staged=staged)
                code, out, _ = self.release_restore(args, **patches)
                self.assertEqual(code, H.RESTORE_FAILED)
                self.assertIn(why, out['error'])
                self.assertEqual(len(self.lock.logged), 1)
                self.assertIn(why, self.lock.logged[0][1])

    def test_an_unlogged_restore_failure_says_so(self):
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True)
        with mock.patch.object(self.lock, 'log_cleanup_failure', side_effect=OSError('disk full')):
            code, out, _ = self.release_restore(args, restore=mock.Mock(side_effect=H.Refused('stale')))
        self.assertEqual(code, H.RESTORE_FAILED)
        self.assertIn('cleanup log not written: disk full', out['error'])

    def test_restore_release_propagates_an_interrupt_with_pending_children(self):
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=True)

        def interrupted(*a):
            a[-1].pending.append({'receipt': {'pid': 7}})
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.release_restore(args, restore=interrupted)
        self.assertEqual([r for _, _, r in self.lock.logged], [[{'pid': 7}]])

    def test_a_passing_manual_restore_marks_the_earlier_failure_restored(self):
        self.lock.failures['rig_jlink'] = [{'id': 'f1', 'receipts': []}]
        args = self.held(cmd='restore', build_record=str(self.record()), report=None, release=False)
        with mock.patch.object(H, 'restore', return_value={'pass': True, 'state': 'echo restored', 'evidence': 'e'}), \
                mock.patch.object(H, 'git_identity', return_value=('abc', '')), \
                mock.patch.object(H.Tracker, '__init__', fake_tracker_init), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(H.manual(args), 0)
        self.assertEqual(self.lock.restored, [('rig_jlink', 'f1')])
        self.assertEqual(json.loads(out.getvalue())['previousCleanupFailure']['id'], 'f1')

    def test_release_ends_only_a_hold_under_its_reason_and_restores_nothing(self):
        self.lock.records['rig_jlink'] = {'reason': 'other', 'pid': 1}
        argv = ['release', '-b', 'rig_jlink', '--under-hold', 'mine']
        old = signal.getsignal(signal.SIGHUP)
        self.addCleanup(signal.signal, signal.SIGHUP, old)
        with mock.patch.object(H, 'release_hold', return_value={'exit': 0}) as release, \
                mock.patch.object(H, 'restore', side_effect=AssertionError('restored')):
            self.assertEqual(self.main(argv)[0], H.NOT_HELD)
            self.lock.records['rig_jlink'] = 'unreadable'
            self.assertEqual(self.main(argv)[0], 2)
            release.assert_not_called()
            self.held()
            self.assertEqual(self.main(argv), (0, {'pass': True, 'board': 'rig_jlink', 'released': {'exit': 0}}))
            release.assert_called_once_with('rig_jlink')
            release.return_value = {'exit': 1}
            self.assertEqual(self.main(argv)[0], 1)

    def test_restore_takes_clean_records_only(self):
        args = self.held(build_record=str(self.record(experimental=True)), report=None, release=False)
        with mock.patch.object(H, 'git_identity', return_value=('abc', '')), \
                self.assertRaisesRegex(H.Refused, 'experimental'):
            H.op_restore(args, None, self.dir / 'run', None, None)

    def test_exec_takes_the_argv_after_the_roster(self):
        a = H.parse(['exec', '-b', 'rig_jlink', '--under-hold', 'r', 'ci.json', '--', 'ls', '-l'])
        self.assertEqual((a.roster, a.argv, a.timeout, a.staged), ('ci.json', ['ls', '-l'], 60, None))

    def test_sigterm_unwinds_a_session_command_as_an_interrupt(self):
        old = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in old.items()])

        def manual(args):   # SIG_DFL would end the harness past _manual's pending bookkeeping
            self.assertTrue(callable(signal.getsignal(signal.SIGTERM)))
            signal.raise_signal(signal.SIGTERM)
        with mock.patch.object(H, 'manual', manual), self.assertRaises(KeyboardInterrupt):
            H.main(['exec', '-b', 'rig_jlink', '--under-hold', 'r', 'ci.json', '--', 'true'])

    def test_sigterm_unwinds_run_and_commission_as_an_interrupt(self):
        old = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in old.items()])

        def command(args):   # SIG_DFL would skip run_board's finally and cmd_commission's hand-over
            self.assertTrue(callable(signal.getsignal(signal.SIGTERM)))
            signal.raise_signal(signal.SIGTERM)
        for cmd, argv in (('cmd_run', ['run', 'ci.json']), ('cmd_commission', ['commission', '-b', 'b', 'ci.json'])):
            signal.signal(signal.SIGHUP, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            with self.subTest(cmd), mock.patch.object(H, cmd, command), self.assertRaises(KeyboardInterrupt):
                H.main(argv)
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_DFL)

    def test_gdb_runs_openocd_on_a_pipe_pinned_to_the_probe(self):
        self.A.flash.openocd_cmd_base = lambda p: [
            'openocd', '-c', 'gdb_port disabled', '-c', f'adapter serial {p["uid"]}',
            *(['-c', f'adapter usb vid_pid {p["vid_pid"]}'] if 'vid_pid' in p else []), *shlex.split(p['args'])]
        argv = H.gdb_argv('rig_ocd', self.board('rig_ocd'), 'fw.elf', ['info symbol main', 'bt'])
        self.assertEqual(argv[:4], ['gdb-multiarch', '-batch', '-nx', '-ex'])
        self.assertEqual(argv[-5:], ['-ex', 'info symbol main', '-ex', 'bt', 'fw.elf'])
        pipe = shlex.split(argv[4].removeprefix('target extended-remote | '))
        self.assertEqual(pipe[-8:], ['-c', 'gdb port pipe', '-c', 'gdb memory_map disable',
                                     '-c', 'gdb breakpoint_override hard', '-c',
                                     'foreach t [target names] { $t configure -event gdb-detach '
                                     '{ foreach u [target names] { $u arp_poll }; resume } }'])
        self.assertIn('adapter serial E66', pipe)
        self.assertIn('adapter usb vid_pid 0x2e8a 0x000c', pipe)
        self.assertIn('target/rp2040.cfg', pipe)
        pipe = shlex.split(H.gdb_argv('rig_jlink', self.board('rig_jlink'), 'fw.elf', [])[4]
                           .removeprefix('target extended-remote | '))
        self.assertIn('interface/jlink.cfg', pipe)
        self.assertEqual(pipe[-1], 'foreach t [target names] { $t configure -event gdb-detach { resume } }')
        self.assertFalse(any('vid_pid' in w for w in pipe))
        rp2350 = shlex.split(H.gdb_argv('rig_host', self.board('rig_host'), 'fw.elf', [])[4]
                             .removeprefix('target extended-remote | '))
        self.assertIn('target/rp2350.cfg', rp2350)
        self.assertEqual(rp2350[-1], 'foreach t [target names] { $t configure -event gdb-detach '
                                     '{ foreach u [target names] { $u arp_poll }; resume } }')

    def test_gdb_takes_a_registered_boards_route_from_the_registry(self):
        self.BP.BOARDS['metro_m4_express'] = {'fqbn': 'vend:arch:metro', 'family': 'fb', 'filters': 'dev_b',
                                              'span': (0x4000, 0x80000)}
        metro = {'name': 'metro_m4_express', 'uid': 'MUID', 'probe': '000063728691', 'arduino': {'tests': ['echo']}}
        roster = self.dir / 'registered.json'
        roster.write_text(json.dumps({'boards': [metro]}))
        self.A.flash.openocd_cmd_base = lambda p: ['openocd', '-c', f'adapter serial {p["uid"]}',
                                                   *(['vid_pid'] if 'vid_pid' in p else []), *shlex.split(p['args'])]
        argv = H.gdb_argv('metro_m4_express', H.load_roster(roster)['metro_m4_express'], 'fw.elf', [])
        self.assertEqual(shlex.split(argv[4].removeprefix('target extended-remote | ')), [
            'openocd', '-c', 'adapter serial 000063728691', '-f', 'interface/jlink.cfg', '-c', 'transport select swd',
            '-c', 'adapter speed 4000', '-f', 'target/atsame5x.cfg', *H.GDB_SERVER,
            '-c', 'foreach t [target names] { $t configure -event gdb-detach { resume } }'])
        roster.write_text(json.dumps({'boards': [{**metro, 'debug': {'openocd': '-f interface/jlink.cfg'}}]}))
        with self.assertRaisesRegex(H.Refused, "metro_m4_express: debug .* differs from agentrc's board registry"):
            H.load_roster(roster)

    def test_gdb_needs_a_debug_route(self):
        args = self.held(cmd='gdb', build_record='r.json', sketch='echo', ex=[], timeout=5)
        with self.assertRaisesRegex(H.Refused, r"neither agentrc's board registry nor .* gives rig_jlink a debug route"):
            H.op_gdb(args, {**self.board('rig_jlink'), 'debug': {}}, self.dir, None, None)

    def test_foreign_or_missing_hold_refused(self):
        with self.assertRaisesRegex(H.NotHeld, 'not held'):
            H.held_by('rig_jlink', 'mine')
        self.lock.records['rig_jlink'] = {'reason': 'someone else', 'pid': 1}
        with self.assertRaisesRegex(H.NotHeld, 'not held'):
            H.held_by('rig_jlink', 'mine')
        self.lock.records['rig_jlink'] = {'reason': 'mine', 'pid': 1, 'cleanupOwed': True}
        with self.assertRaisesRegex(H.NotHeld, 'not held'):     # a protected task's record kept for the next take
            H.held_by('rig_jlink', 'mine')
        self.lock.records['rig_jlink'] = {'reason': 'mine', 'pid': 1}
        H.held_by('rig_jlink', 'mine')
        with mock.patch.object(self.lock, 'is_locked', return_value=False):   # a second read, unreadable
            H.held_by('rig_jlink', 'mine')   # the one record read decides owner and liveness

    def test_a_session_command_not_held_exits_not_held_unless_the_record_is_unreadable(self):
        argv = ['exec', '-b', 'rig_jlink', '--under-hold', 'mine', str(self.roster), '--', 'true']
        with mock.patch.object(H, 'git_identity', return_value=('abc', '')):
            self.assertEqual(self.main(argv)[0], H.NOT_HELD)   # its holder gone: a restore released it, or it died
            self.lock.records['rig_jlink'] = 'unreadable'   # the flock may still be held: unknown, not "not held"
            code, out = self.main(argv)
            self.assertEqual(code, 2)
            self.assertIn('unreadable', out['error'])
            del self.lock.records['rig_jlink']
            self.lock.pending[('rig_jlink', H.PENDING_KIND)] = [{'receipt': {'pid': 7}}]
            self.A.process.recheck.return_value = 'pending'
            self.assertEqual(self.main(argv)[0], H.NOT_HELD)   # an older engine's pending record refuses nothing

    def test_check_runs_a_device_test_without_flashing(self):
        args = argparse.Namespace(board='rig_ocd', test=None)
        image = {'vidPid': '239a:cafe', 'uid': 'OUID'}
        self.HP.TEST_FUNCS['echo'] = lambda *a: (True, 'echoed')
        with mock.patch.object(H, 'admit_sketch', return_value=({'record': 'r'}, image, {})) as admitted, \
                mock.patch.object(H, 'dut_devices', return_value=[{'busport': '21-1.3'}]), \
                mock.patch.object(H, 'flash') as flashed:
            row = H.op_check(args, self.board('rig_ocd'), self.dir, mock.Mock(), None)
        self.assertEqual((row['pass'], row['test'], row['device']['busport']), (True, 'echo', '21-1.3'))
        self.assertEqual(admitted.call_args[0][1], 'echo')
        flashed.assert_not_called()
        args.test = 'inout'
        with mock.patch.object(H, 'admit_sketch', return_value=({}, image, {})) as admitted, \
                mock.patch.object(H, 'dut_devices', return_value=[]):
            self.assertEqual(H.op_check(args, self.board('rig_ocd'), self.dir, mock.Mock(), None)['detail'],
                             '239a:cafe with serial OUID not enumerated')
        self.assertEqual(admitted.call_args[0][1], 'inout')
        args.board = 'rig_host'
        with self.assertRaisesRegex(H.Refused, 'host board'):
            H.op_check(args, self.board('rig_host'), self.dir, mock.Mock(), None)


class ReleaseHelper(unittest.TestCase):
    """release_hold's `hil_lock.py release` survives a signal to its caller's process group (agentrc#477): a tty
    Ctrl-C, or `timeout` without --foreground, would kill it before it signalled the holder."""

    HELPER = ('import os, pathlib, sys, time\n'
              'd = pathlib.Path(__file__).parent\n'
              '(d / "started").write_text(str(os.getpid()))\n'
              'time.sleep(1)\n'
              '(d / "released").write_text(" ".join(sys.argv[1:]))\n')
    CALLER = ('import json, signal, sys\n'
              'from pathlib import Path\n'
              'sys.path.insert(0, sys.argv[2])\n'
              'from helpers import load_arduino_engine\n'
              'H = load_arduino_engine("skills/arduino/scripts/arduino_hil.py")\n'
              'H.A.root = Path(sys.argv[1])\n'
              'signal.signal(signal.SIGINT, signal.default_int_handler)\n'
              'try:\n'
              '    H.release_hold("rig_jlink")\n'
              'except KeyboardInterrupt:\n'
              '    print("interrupted", (Path(sys.argv[1]) / H.LOCK_SCRIPT).with_name("released").exists(), flush=True)\n')

    def released_through(self, sig):
        """Signal the caller's whole group once the helper started; (caller's output, its exit, helper's argv)."""
        root = tmpdir(self)
        script = root / H.LOCK_SCRIPT
        script.parent.mkdir(parents=True)
        script.write_text(self.HELPER)
        caller = subprocess.Popen([sys.executable, '-c', self.CALLER, str(root), str(Path(__file__).resolve().parent)],
                                  stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(caller.stdout.close)
        self.addCleanup(kill_quietly, caller.pid, signal.SIGKILL)
        started, deadline = script.with_name('started'), time.monotonic() + 30
        while not started.exists() or not started.read_text():
            self.assertIsNone(caller.poll(), 'the caller exited before its helper started')
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        os.killpg(caller.pid, sig)
        out = caller.stdout.read()
        code = caller.wait(timeout=30)
        helper, deadline = int(started.read_text()), time.monotonic() + 10
        while pid_alive(helper):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        released = script.with_name('released')
        return out, code, released.read_text() if released.exists() else None

    def test_a_group_sigint_waits_for_the_release_then_interrupts(self):
        self.assertEqual(self.released_through(signal.SIGINT), ('interrupted True\n', 0, 'release rig_jlink'))

    def test_a_group_sigterm_ends_the_caller_but_not_the_release(self):
        out, code, released = self.released_through(signal.SIGTERM)
        self.assertEqual((code, released), (-signal.SIGTERM, 'release rig_jlink'))


class Commission(Base):
    def args(self, board):
        return argparse.Namespace(board=board, roster=str(self.roster), record_dir=str(self.dir))

    def commission(self, board, image, **patches):
        ino = [0]

        def bump(*a):
            ino[0] += 1
            return ''
        image = {'uid': self.board(board)['uid'], **image}   # admit()'s, under the rig FQBN
        patches = {'admit': mock.Mock(return_value=({}, {'echo': image})), 'detach': mock.Mock(), 'flash': bump,
                   'reset': bump, **patches}
        with contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(H, name, value))
            stack.enter_context(mock.patch.object(H.time, 'sleep'))
            out = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            code = H.cmd_commission(self.args(board))
        return code, json.loads(out.getvalue().splitlines()[-1]), ino

    def test_refuses_a_host_board(self):
        with self.assertRaisesRegex(H.Refused, 'host board'):
            H.cmd_commission(self.args('rig_host'))
        self.assertEqual(self.lock.taken, [])

    def serial_devices(self, ino, *extra):
        """The DUT re-enumerating at 21-1.3 with the roster serial, beside other devices of the same VID:PID."""
        def scan(vid_pid=None, serial=None):
            devs = [{'serial': 'OUID', 'busport': '21-1.3', 'ino': ino[0]}, *[dict(d, ino=ino[0]) for d in extra]]
            return [d for d in devs if serial is None or d['serial'] == serial]
        self.A.usb.usb_scan.side_effect = scan

    def test_by_serial_runs_the_profiles_restore_test(self):
        ino = [0]
        self.serial_devices(ino)
        self.HP.RESTORE_TEST = {'device': 'inout', 'host': 'info'}
        test = mock.Mock(return_value=(True, 'echoed'))
        self.HP.TEST_FUNCS['inout'] = test

        def bump(*a):
            ino[0] += 1
            return ''
        code, result, _ = self.commission('rig_ocd', {'vidPid': '239a:cafe'}, flash=bump, reset=bump)
        self.assertEqual((code, result['serial'], result['matchesRoster'], result['cleanup']), (0, 'OUID', True,
                                                                                             'echoed'))
        self.assertEqual(test.call_args[0][5], self.board('rig_ocd'))

    def test_two_serials_re_enumerating_are_ambiguous(self):
        ino = [0]
        self.serial_devices(ino, {'serial': 'OTHER', 'busport': '21-1.4'})

        def bump(*a):
            ino[0] += 1
            return ''
        code, result, _ = self.commission('rig_ocd', {'vidPid': '239a:cafe'}, flash=bump, reset=bump)
        self.assertEqual(code, 4)   # two serials re-enumerated: ambiguous, and the board stays held
        self.assertIn('ambiguous', result['error'])

    def test_a_serial_other_than_the_rosters_is_a_mismatch(self):
        ino = [0]

        def scan(vid_pid=None, serial=None):   # the DUT, replugged at another port, reports its MAC
            devs = [{'serial': '30:ED:A0:E0:C9:02', 'busport': '21-2.1', 'ino': ino[0]}]
            return [d for d in devs if serial is None or d['serial'] == serial]
        self.A.usb.usb_scan.side_effect = scan

        def bump(*a):
            ino[0] += 1
            return ''
        code, result, _ = self.commission('rig_ocd', {'vidPid': '239a:cafe'}, flash=bump, reset=bump)
        self.assertEqual((code, result['rosterUid'], result['serial'], result['matchesRoster']),
                         (1, 'OUID', '30:ED:A0:E0:C9:02', False))
        self.assertEqual(self.lock.verdicts, ['restored'])   # the restoration sketch still passed

    def test_a_serial_two_devices_carry_is_refused(self):
        ino = [0]
        self.serial_devices(ino, {'serial': 'ouid', 'busport': '21-1.4'})
        with self.assertRaisesRegex(H.Refused, r"several 239a:cafe devices carry the serials \['ouid'\]"):
            self.commission('rig_ocd', {'vidPid': '239a:cafe'})
        self.assertEqual(self.lock.verdicts, ['clean'])   # before the board was touched
        scans = [0]

        def scan(vid_pid=None, serial=None):   # a second board with the serial shows up after the flash
            scans[0] += 1
            devs = [{'serial': 'OUID', 'busport': '21-1.3', 'ino': ino[0]}]
            if scans[0] > 1:
                devs.append({'serial': 'OUID', 'busport': '21-1.4', 'ino': 9})
            return [d for d in devs if serial is None or d['serial'] == serial]
        self.A.usb.usb_scan.side_effect = scan

        def bump(*a):
            ino[0] += 1
            return ''
        code, result, _ = self.commission('rig_ocd', {'vidPid': '239a:cafe'}, flash=bump, reset=bump)
        self.assertEqual(code, 4)
        self.assertIn("RuntimeError: several 239a:cafe devices carry the serials ['ouid']", result['error'])
        self.assertEqual(self.lock.verdicts, ['clean', 'failed'])

    def test_a_failed_flash_names_the_base_state(self):
        def flash(f, image, *a):
            image['base']['state'] = 'matched'
            return 'J-Link flash: x'
        code, result, _ = self.commission('rig_jlink', {'vidPid': '1234:5678', 'base': {'state': None}}, flash=flash,
                                          scan=mock.Mock(return_value=[]))
        self.assertEqual((code, result['base'], result['error']),
                         (4, 'matched', 'RuntimeError: flash: J-Link flash: x'))

    def test_unclean_commission_logs_its_children_and_keeps_a_report(self):
        def detach(*a):
            a[-1]._note('pending', {'pid': 7}, ['JLinkExe'])
            a[-1].check()
        code, result, _ = self.commission('rig_jlink', {'vidPid': '1234:5678'}, detach=detach,
                                          scan=mock.Mock(return_value=[]))
        self.assertEqual(code, 4)
        self.assertEqual((self.lock.ended[0][2], self.lock.pending), ([{'pid': 7}], {}))
        self.A.process.recheck.return_value = 'pending'
        report = next(self.root.glob('build/hil-manual/commission-rig_jlink-*/result.json'))
        self.assertTrue(json.loads(report.read_text())['results'][0]['cleanup']['released'])
        restore = argparse.Namespace(board='rig_jlink', report=str(report))
        with self.assertRaisesRegex(H.Refused, 'not proven ended'):
            H.op_restore(restore, None, self.dir / 'run', None, None)

    def test_a_passing_restore_check_past_an_unproven_child_fails_the_commission(self):
        ino = [0]
        self.serial_devices(ino)

        def bump(*a):
            ino[0] += 1
            return ''

        def echo(dev, nonce, deadline, tracker, *a):
            tracker._note('unknown', {'pid': 7}, ['probe-tool'])
            return True, 'echoed'
        self.HP.TEST_FUNCS['echo'] = echo
        code, result, _ = self.commission('rig_ocd', {'vidPid': '239a:cafe'}, flash=bump, reset=bump)
        self.assertEqual((code, self.lock.verdicts, self.lock.ended[0][2]), (4, ['failed'], [{'pid': 7}]))
        self.assertEqual(result['error'], 'Unclean: probe-tool: cleanup unknown')
        self.assertEqual(result['results'][0]['cleanup']['pending'], [{'receipt': {'pid': 7}}])

    def test_a_busy_or_unjudged_probe_refuses_commissioning_before_hardware(self):
        flash = mock.Mock(side_effect=AssertionError('flashed'))
        for outcome, why in (({'return_value': [{'pid': 7, 'cmd': 'JLinkExe'}]},
                              'board busy: rig_jlink in use by pid 7 (JLinkExe)'),
                             ({'side_effect': RuntimeError('fds unreadable')}, 'rig_jlink: probe check: RuntimeError')):
            with self.subTest(why=why):
                self.A.flash.probe_users.configure_mock(**outcome)
                with self.assertRaisesRegex(H.Refused, re.escape(why)):
                    self.commission('rig_jlink', {'vidPid': '1234:5678'}, flash=flash)
        self.assertEqual((self.lock.verdicts, len(self.lock.released), self.lock.ended), (['refused'] * 2, 2, []))

    def test_a_refusal_before_any_hardware_is_a_clean_end(self):
        with self.assertRaisesRegex(H.Refused, 'stale'):
            self.commission('rig_jlink', {'vidPid': '1234:5678'}, admit=mock.Mock(side_effect=H.Refused('stale')))
        self.assertEqual((self.lock.verdicts, self.lock.ended), (['clean'], []))

    def test_a_refusal_whose_lock_did_not_end_cleanly_is_a_blocker_not_a_refusal(self):
        self.lock.uncleared = True
        flash = mock.Mock(side_effect=AssertionError('flashed'))
        for name, patches in (('busy', {}), ('inconclusive', {}),
                              ('stale record', {'admit': mock.Mock(side_effect=H.Refused('stale'))})):
            with self.subTest(name):
                self.A.flash.probe_users.configure_mock(
                    return_value=[{'pid': 7, 'cmd': 'JLinkExe'}] if name == 'busy' else [],
                    side_effect=RuntimeError('fds unreadable') if name == 'inconclusive' else None)
                code, out, _ = self.commission('rig_jlink', {'vidPid': '1234:5678'}, flash=flash, **patches)
                self.assertEqual((code, out['lock']), (4, 'rig_jlink: fake lock'))
                self.assertIn({'busy': 'board busy', 'inconclusive': 'probe check', 'stale record': 'stale'}[name],
                              out['error'])
                results = sorted(self.root.glob('build/hil-manual/commission-rig_jlink-*/result.json'))
                self.assertEqual(json.loads(results[-1].read_text()), out)
                for r in results:
                    r.unlink()

    def test_an_unusable_run_dir_refuses_before_the_lock(self):
        with mock.patch.object(H, 'Tracker', side_effect=PermissionError('chmod')), \
                self.assertRaisesRegex(H.Refused, 'run dir .*chmod'):
            H.cmd_commission(self.args('rig_jlink'))
        self.assertEqual(self.lock.taken, [])

    def test_interrupt_after_the_release_is_not_a_held_board(self):
        ino = [0]

        def detach(*a):
            ino[0] += 1

        def release(fh):   # SIGTERM lands as the lock goes: the task replays it once its end is complete
            self.lock.released.append(fh)
            raise KeyboardInterrupt
        with mock.patch.object(self.lock, 'release_board_lock', release), self.assertRaises(KeyboardInterrupt):
            self.commission('rig_jlink', {'vidPid': '1234:5678'}, detach=detach, flash=mock.Mock(return_value=''),
                            reset=mock.Mock(return_value=''), scan=lambda *a: [{'serial': 'JUID', 'ino': ino[0]}])
        self.assertEqual((len(self.lock.released), self.lock.ended), (1, []))
        self.assertFalse(list(self.root.glob('build/hil-manual/commission-rig_jlink-*/result.json')))


def in_function(frame, fn) -> bool:
    """Whether frame runs fn or a function nested in it."""
    return frame.f_code.co_qualname.split('.<locals>.')[0] == fn.__qualname__


class BoardTaskOnTheRealLock(Base):
    """run_board and cmd_commission on agentrc's real hil_lock.board_task and hil_process, in a temp lock dir; the busy
    check (hil_flash.probe_users) stubbed."""

    def setUp(self):
        super().setUp()
        self.locks = self.dir / 'locks'
        self.patch(REAL.lock, 'BOARD_LOCK_DIR', str(self.locks))
        self.patch(self.A, 'lock', REAL.lock)
        self.patch(self.A, 'process', REAL.process)

    def run_board(self, restore=None, admit=None, step=None):
        rec = ({'source': {'head': 'abc'}, 'fqbn': 'f', 'platform': {}, 'sketches': {}},
               {'echo': {'sha256': {}, 'fqbn': 'f'}})
        with mock.patch.object(H, 'probe_present', return_value=''), \
                mock.patch.object(H, 'admit', admit or mock.Mock(return_value=rec)), \
                mock.patch.object(H, 'step', step or mock.Mock(return_value={'test': 'echo', 'pass': True,
                                                                            'detail': 'ok'})), \
                mock.patch.object(H, 'restore', restore or mock.Mock(return_value={'pass': True,
                                                                                    'state': 'echo restored',
                                                                                    'evidence': 'ok'})):
            return H.run_board('rig_jlink', self.board('rig_jlink'), ['echo'], self.dir / 'rec.json', self.roster,
                               self.dir / 'run', None)

    def assert_released(self):
        fh = REAL.lock.take_board_lock('rig_jlink', 'selftest')
        REAL.lock.release_board_lock(fh)

    def test_a_busy_probe_refuses_with_nothing_logged_and_the_board_released(self):
        users = [{'pid': 7, 'cmd': 'JLinkExe -USB 123'}]
        self.A.flash.probe_users.return_value = users
        earlier = REAL.lock.log_cleanup_failure('rig_jlink', 'earlier', detail='restore failed')
        row = self.run_board(admit=mock.Mock(side_effect=AssertionError('admitted')))
        self.assertEqual((row['locked'], H.verdict(row), row['probeUsers'], row['cleanup']['released']),
                         (True, 'not-run', users, True))    # its lock, taken for the check, released again
        self.assertEqual((row['detail'], row['cleanup']['state']),
                         ('board busy: rig_jlink in use by pid 7 (JLinkExe -USB 123)', 'untouched'))
        self.assertEqual(row['previousCleanupFailure']['id'], earlier['id'])
        self.assertEqual([e['id'] for e in REAL.lock.cleanup_events('rig_jlink')], [earlier['id']])
        self.A.flash.probe_users.assert_called_once_with(self.board('rig_jlink')['flasher'])
        self.assert_released()

    def test_an_inconclusive_probe_check_refuses_with_nothing_logged(self):
        self.A.flash.probe_users.side_effect = RuntimeError('cannot list /proc')
        row = self.run_board(admit=mock.Mock(side_effect=AssertionError('admitted')))
        self.assertEqual((row['locked'], row['detail']), (False, 'refused: probe check: cannot list /proc'))
        self.assertEqual(REAL.lock.cleanup_events('rig_jlink'), [])
        self.assert_released()

    def test_a_passing_restore_marks_the_earlier_failure_restored_while_the_board_is_still_held(self):
        failure = REAL.lock.log_cleanup_failure('rig_jlink', 'earlier', detail='restore failed')
        held, resolve_restored = [], REAL.lock.resolve_restored

        def resolve(board, failures, **evidence):
            held.append(REAL.lock.is_locked(board))
            return resolve_restored(board, failures, **evidence)
        with mock.patch.object(REAL.lock, 'resolve_restored', resolve):
            row = self.run_board()
        self.assertEqual((H.verdict(row), row['previousCleanupFailure']['id'], held), ('pass', failure['id'], [True]))
        self.assertEqual((REAL.lock.open_cleanup_failures('rig_jlink'), row['cleanup']['released']), ([], True))
        self.assert_released()

    def test_a_failed_restore_logs_the_failure_and_releases(self):
        row = self.run_board(restore=mock.Mock(return_value={'pass': False, 'state': 'unknown', 'evidence': 'no echo'}))
        self.assertEqual((H.verdict(row), row['cleanup']['released'], H.exit_code([row])), ('blocker', True, 4))
        self.assertNotIn('lock', row['cleanup'])
        failure = REAL.lock.open_cleanup_failures('rig_jlink')[-1]
        self.assertEqual((failure['detail'], failure['task']['runDir']), ('no echo', str(self.dir / 'run/rig_jlink')))
        self.assert_released()

    def test_a_commission_refused_busy_whose_record_was_not_cleared_exits_4_naming_its_lock(self):
        self.A.flash.probe_users.return_value = [{'pid': 7, 'cmd': 'JLinkExe -USB 123'}]
        args = argparse.Namespace(board='rig_jlink', roster=str(self.roster), record_dir=str(self.dir))
        with mock.patch.object(REAL.lock, 'clear_record', return_value=False), \
                mock.patch.object(H, 'admit', side_effect=AssertionError('admitted')), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = H.cmd_commission(args)
        out = json.loads(out.getvalue().splitlines()[-1])
        self.assertEqual(code, 4)
        self.assertEqual(out['error'], 'board busy: rig_jlink in use by pid 7 (JLinkExe -USB 123)')
        self.assertIn('rig_jlink: lock released', out['lock'])
        self.assertIn('record not cleared', out['lock'])

    def test_a_signal_as_the_verdict_is_collected_still_logs_the_pending_receipt(self):
        """A real SIGINT as BoardTask calls give_verdict, its collector: deferred by the task's hold, the verdict still
        carries the child not proven ended, then the interrupt propagates."""
        fired = self.signal_at_call(H.give_verdict)

        def step(*a):
            a[-1].pending.append({'receipt': {'unrecheckable': ['JLinkExe'], 'at': 1.0}})
            raise H.Unclean('JLinkExe: cleanup unknown')
        row = self.run_board(step=step)
        sys.settrace(None)
        self.assertEqual((fired, row['interrupted'], H.verdict(row), row['cleanup']['released']),
                         ([1], True, 'blocker', True))
        failure = REAL.lock.open_cleanup_failures('rig_jlink')[-1]
        self.assertEqual((failure['detail'], failure['receipts']),
                         ('JLinkExe: cleanup unknown', [{'unrecheckable': ['JLinkExe'], 'at': 1.0}]))
        self.assertEqual(row['cleanup']['pending'], [{'receipt': failure['receipts'][0]}])
        self.assert_released()

    def test_a_retained_session_is_logged_and_holds_the_failure_open_until_it_reads_ended(self):
        """An openocd_esp session the battery left running goes to the cleanup log as retained (hil_lock's own
        contract): a later passing restore leaves that failure open while the session is not ended, and closes it
        once its receipt reads ended."""
        receipt = self.dir / 'receipt.json'
        write_session_receipt(receipt, False)

        def step(*a):
            a[-1].pending.append({'retained': str(receipt)})
            a[-1].unclean = 'openocd_esp: cleanup pending'
            raise H.Unclean(a[-1].unclean)
        row = self.run_board(step=step)
        self.assertEqual((H.verdict(row), row['cleanup']['pending']), ('blocker', [{'retained': str(receipt)}]))
        failure = REAL.lock.open_cleanup_failures('rig_jlink')[-1]
        self.assertEqual((failure['receipts'], failure['retained']), ([], [str(receipt)]))
        self.run_board()
        self.assertEqual([f['id'] for f in REAL.lock.open_cleanup_failures('rig_jlink')], [failure['id']])
        write_session_receipt(receipt, True, 'done')
        self.run_board()
        self.assertEqual(REAL.lock.open_cleanup_failures('rig_jlink'), [])
        self.assert_released()

    def signal_at_call(self, fn):
        """A real SIGINT, once, as fn is called. Returns what fired; the tracer goes at cleanup."""
        prev = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, prev)
        fired = []

        def tracer(frame, event, arg):
            if not fired and event == 'call' and frame.f_code is fn.__code__:
                fired.append(1)
                signal.raise_signal(signal.SIGINT)
        prev_trace = sys.gettrace()
        sys.settrace(tracer)
        self.addCleanup(sys.settrace, prev_trace)
        return fired

    def signal_past(self, fn, text, k, collector):
        """A real SIGINT, once, at the k-th line event of fn, its nested functions or the task's `collector`, counted
        from the first of fn's own past its `text` line or the collector's first: every point between the body's end
        and its verdict, and after. Returns the line it fired at; the tracer goes at cleanup."""
        prev = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, prev)
        lines, first = inspect.getsourcelines(fn)
        after = first + next(i for i, line in enumerate(lines) if line.strip() == text)
        seen, fired = [], []

        def local(frame, event, arg):
            ours = frame.f_code is fn.__code__
            if event == 'line' and not fired and (seen or ours and frame.f_lineno > after
                                                  or frame.f_code is collector.__code__):
                seen.append(frame.f_lineno)
                if len(seen) > k:
                    fired.append(frame.f_lineno)
                    signal.raise_signal(signal.SIGINT)
            return local
        prev_trace = sys.gettrace()
        sys.settrace(lambda frame, event, arg: local if in_function(frame, fn) or frame.f_code is collector.__code__
                     else None)
        self.addCleanup(sys.settrace, prev_trace)
        return fired

    def test_a_signal_anywhere_from_the_batterys_end_to_its_verdict_still_logs_the_pending_child(self):
        """From each handler's first line on, its own lines before it fails the cleanup included."""
        def unclean(*a):
            a[-1]._note('unknown', None, ['JLinkExe'])
            a[-1].check()

        def crash(*a):   # a child not proven ended, then a harness bug
            a[-1]._note('unknown', None, ['JLinkExe'])
            raise RuntimeError('harness bug')
        for handler, step in (('except Unclean as e:', unclean),
                              ("except BaseException as e:   # interrupted or a harness bug: the board's state is "
                               "unknown", crash)):
            for k in range(100):
                with self.subTest(handler=handler, k=k):
                    fired = self.signal_past(H.battery, handler, k, H.give_verdict)
                    before = len(REAL.lock.open_cleanup_failures('rig_jlink'))
                    row = self.run_board(step=step)
                    sys.settrace(None)
                    if not fired:
                        break
                    self.assertEqual((row['interrupted'], H.verdict(row), row['cleanup']['released']),
                                     (True, 'blocker', True))
                    logged = REAL.lock.open_cleanup_failures('rig_jlink')[before:]
                    self.assertEqual(len(logged), 1, 'this run logged its own failure')
                    failure = logged[0]
                    self.assertEqual([r['unrecheckable'] for r in failure['receipts']], [['JLinkExe']])
                    self.assertRegex(REAL.lock.resolve_restored('rig_jlink', [failure], evidence='restored')[0],
                                     'stays open')
                    self.assert_released()
            self.assertGreater(k, 3, 'the sweep reached past the verdict')

    def test_a_signal_anywhere_from_a_commissions_end_to_its_verdict_still_logs_its_pending_child(self):
        def detach(*a):
            a[-1]._note('unknown', None, ['JLinkExe'])
            a[-1].check()
        for k in range(100):
            with self.subTest(k=k):
                fired = self.signal_past(H.commission, "ledger['error'] = e", k, H.commission_verdict)
                self.commission(detach, interrupted=None)
                if not fired:
                    break
                failure = REAL.lock.open_cleanup_failures('rig_jlink')[-1]
                self.assertEqual((failure['detail'][:34], [r['unrecheckable'] for r in failure['receipts']]),
                                 ('Unclean: JLinkExe: cleanup unknown', [['JLinkExe']]))
                self.assertRegex(REAL.lock.resolve_restored('rig_jlink', [failure], evidence='restored')[0],
                                 'stays open')
                self.assert_released()
        self.assertGreater(k, 3, 'the sweep reached past the verdict')

    def commission(self, detach, interrupted=True):
        """cmd_commission on rig_jlink, its DUT re-enumerating at each flash and reset; the interrupt propagates
        (`interrupted` None: it may, or not)."""
        ino = [0]

        def bump(*a):
            ino[0] += 1
            return ''
        args = argparse.Namespace(board='rig_jlink', roster=str(self.roster), record_dir=str(self.dir))
        with mock.patch.object(H, 'admit', return_value=({}, {'echo': {'vidPid': '1234:5678', 'uid': 'JUID'}})), \
                mock.patch.object(H, 'detach', detach), mock.patch.object(H, 'flash', bump), \
                mock.patch.object(H, 'reset', bump), mock.patch.object(H.time, 'sleep'), \
                mock.patch.object(H, 'scan', lambda *a: [{'serial': 'JUID', 'ino': ino[0]}]), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(KeyboardInterrupt) if interrupted else contextlib.suppress(KeyboardInterrupt):
            H.cmd_commission(args)
        sys.settrace(None)

    def test_a_signal_as_a_failed_commissions_verdict_is_collected_still_logs_its_pending_child(self):
        def detach(*a):
            a[-1]._note('unknown', None, ['JLinkExe'])
            a[-1].check()
        fired = self.signal_at_call(H.commission_verdict)
        self.commission(detach)
        failure = REAL.lock.open_cleanup_failures('rig_jlink')[-1]
        self.assertEqual((fired, failure['detail'][:34], [r['unrecheckable'] for r in failure['receipts']]),
                         ([1], 'Unclean: JLinkExe: cleanup unknown', [['JLinkExe']]))
        self.assertRegex(REAL.lock.resolve_restored('rig_jlink', [failure], evidence='restored')[0], 'stays open')
        self.assert_released()

    def test_a_signal_as_a_passing_commissions_verdict_is_collected_still_restores(self):
        earlier = REAL.lock.log_cleanup_failure('rig_jlink', 'earlier', detail='restore failed')
        fired = self.signal_at_call(H.commission_verdict)
        self.commission(mock.Mock())
        self.assertEqual(fired, [1])
        self.assertEqual([e['id'] for e in REAL.lock.cleanup_events('rig_jlink') if e['event'] == 'failed'],
                         [earlier['id']], 'no failure logged for it')
        self.assertEqual(REAL.lock.open_cleanup_failures('rig_jlink'), [])
        self.assert_released()

    def test_an_interrupt_as_the_tasks_exit_is_entered_exits_it_again(self):
        calls = interrupt_first_exit(self, REAL.lock.BoardTask)
        row = self.run_board()
        self.assertEqual((calls, row['interrupted'], row['cleanup']['released'], H.verdict(row)),
                         ([False, False], True, True, 'pass'))
        self.assertEqual(REAL.lock.cleanup_events('rig_jlink'), [], 'its restored verdict stood')
        self.assert_released()


class CoreProvenance(unittest.TestCase):
    def setUp(self):
        self.platform = {'id': 'vend:arch', 'version': '1.0', 'install_dir': '/build-machine/core',
                         'git': {'commit': 'a' * 40, 'dirty': False, 'content': 'b' * 64}}

    def test_git_commit_and_content(self):
        self.assertEqual(H.core_provenance(self.platform),
                         'vend:arch 1.0, commit aaaaaaaaaaaa, content bbbbbbbbbbbb')

    def test_modified_is_the_recorded_dirty_flag(self):
        self.platform['git']['dirty'] = True
        self.assertEqual(H.core_provenance(self.platform),
                         'vend:arch 1.0, commit aaaaaaaaaaaa, modified, content bbbbbbbbbbbb')

    def test_unavailable_content_shows_its_error(self):
        self.platform['git'].update(content=None, contentError='an input\nwas unreadable')
        self.assertEqual(H.core_provenance(self.platform),
                         'vend:arch 1.0, commit aaaaaaaaaaaa, content unavailable: an input was unreadable')
        del self.platform['git']['contentError']
        self.assertEqual(H.core_provenance(self.platform), 'vend:arch 1.0, commit aaaaaaaaaaaa, content unavailable')

    def test_non_git_id_and_version_only(self):
        self.platform['git'] = None
        self.assertEqual(H.core_provenance(self.platform), 'vend:arch 1.0, non-git: id/version only')

    def test_untrusted_fields_never_raise_or_claim_more_than_recorded(self):
        git = {'commit': 'a' * 40, 'dirty': False, 'content': 'b' * 64}
        cases = (
            ({'id': 1, 'version': None, 'git': {**git, 'commit': 7}}, '? ?, commit ?, content bbbbbbbbbbbb'),
            ({'id': 'vend:arch', 'version': '1.0', 'git': 'a' * 40}, 'vend:arch 1.0, malformed git provenance'),
            ({'id': 'vend:arch', 'version': '1.0', 'git': []}, 'vend:arch 1.0, malformed git provenance'),
            ({'id': 'vend:arch', 'version': '1.0'}, 'vend:arch 1.0, malformed git provenance'),
            ({'id': 'vend:arch', 'version': '1.0', 'git': {**git, 'dirty': 'false'}},
             'vend:arch 1.0, commit aaaaaaaaaaaa, dirty ?, content bbbbbbbbbbbb'),
            ({'id': 'vend:arch', 'version': '1.0', 'git': {**git, 'dirty': 1}},
             'vend:arch 1.0, commit aaaaaaaaaaaa, dirty ?, content bbbbbbbbbbbb'),
            ({'id': 'vend:arch', 'version': '1.0', 'git': {**git, 'content': 5, 'contentError': {'x': 1}}},
             'vend:arch 1.0, commit aaaaaaaaaaaa, content unavailable: ?'),
            (['vend:arch'], 'malformed core provenance'),
        )
        for platform, want in cases:
            with self.subTest(platform=platform):
                self.assertEqual(H.core_provenance(platform), want)


class Report(Base):
    def test_render_shows_each_recorded_core_and_allows_missing_firmware(self):
        self.A.report.table.return_value = 'table'
        row = {'board': 'git-board', 'ran': True, 'pass': True, 'locked': False, 'tests': [],
               'cleanup': {'pass': True, 'state': 'restored'}, 'detail': '',
               'firmware': {'platform': {'id': 'vend:arch', 'version': '1.0',
                                         'git': {'commit': 'a' * 40, 'dirty': True, 'content': 'b' * 64}}}}
        other = {**row, 'board': 'non-git-board', 'firmware': {'platform': {'id': 'other:arch', 'version': '2.0',
                                                                         'git': None}}}
        absent = {k: v for k, v in row.items() if k != 'firmware'}
        absent.update(board='not-run', ran=False)
        md = H.render({'pass': True, 'caveat': '', 'exitCode': 0, 'results': [row, other, absent]})
        self.assertIn('- git-board core: vend:arch 1.0, commit aaaaaaaaaaaa, modified, content bbbbbbbbbbbb\n', md)
        self.assertIn('- non-git-board core: other:arch 2.0, non-git: id/version only\n', md)
        self.assertNotIn('- not-run core:', md)

    def test_render_verdicts_and_exit(self):
        self.A.report.table = lambda headers, rows: '|'.join(headers) + '\n' + '\n'.join('|'.join(r) for r in rows)
        row = {'board': 'b', 'ran': True, 'pass': False, 'locked': False, 'recoveryBlocker': False,
               'tests': [{'test': 'echo', 'pass': False, 'detail': 'no echo'}],
               'cleanup': {'pass': True, 'state': 'echo restored'}, 'detail': ''}
        md = H.render({'pass': False, 'caveat': 'aborted', 'exitCode': 1, 'results': [row]})
        self.assertIn('b echo: no echo', md)
        self.assertIn('caveat: aborted', md)
        self.assertEqual((H.verdict(row), H.exit_code([row]), H.exit_code([])), ('fail', 1, 1))
        self.assertNotIn('bundled copy', md)
        row['firmware'] = {'driftedHeaders': ['src/a.h', 'src/b.h']}
        self.assertIn('- b: its core\'s bundled copy of the library differs from the checkout in src/a.h, src/b.h; '
                      'the result covers that mix', H.render({'pass': True, 'caveat': '', 'exitCode': 0,
                                                             'results': [row]}))

    def test_schema_is_the_profiles(self):
        self.A.report.BodySchema = lambda **kw: kw
        sch = H.schema()
        self.assertEqual((sch['name'], sch['stem']), ('fake-usb-hil', 'hil_report'))
        with self.assertRaisesRegex(ValueError, 'report body: no caveat, exitCode, results'):
            sch['check']({'pass': True})

    def test_requested_boards_come_from_the_recorded_selection(self):
        self.A.report.read_document.return_value = argparse.Namespace(
            outcome='valid', meta={'selection': ['rig_jlink', 'rig_ocd'], 'termination': 'aborted'},
            body={'caveat': 'aborted by a signal', 'results': []})
        self.A.report.apply_run_rules.side_effect = lambda sch, req, rows, term, cav: {
            'verdict': 'blocker', 'rows': [{'board': b, 'verdict': 'blocker', 'detail': 'missing'} for b in req]}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            H.cmd_report(argparse.Namespace(run_dir=str(self.dir), board=None))
        got = json.loads(out.getvalue())
        self.assertEqual(self.A.report.apply_run_rules.call_args[0][1], ['rig_jlink', 'rig_ocd'])
        self.assertEqual((got['pass'], got['wedged'], [r['verdict'] for r in got['results']]),
                         (False, [], ['blocker', 'blocker']))


if __name__ == '__main__':
    unittest.main()
