"""job_hook.py's hold decisions against a fake cgroup tree and /proc: the runner's chain is
runsvc.sh 100 -> node 110 -> Runner.Listener 120 -> Runner.Worker 130 -> this hook 500."""
import os
import unittest

if os.name == 'nt':
    raise unittest.SkipTest('the HIL farm setup runs on Debian: bash, fcntl, Linux paths')

import contextlib
import errno
import fcntl
import importlib.util
import json
import shutil
import tempfile
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import cut_comm_stat, guard_survivors  # noqa: E402

FARM = Path(__file__).resolve().parent.parent / 'skills' / 'hil-farm-setup' / 'scripts'
spec = importlib.util.spec_from_file_location('job_hook', FARM / 'job_hook.py')
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
HOOK_LOCK_DIR = hook.LOCK_DIR             # before Sweep points it at a fixture

UNIT = 'hil-runner-tinyusb'
CHAIN = {100: 1, 110: 100, 120: 110, 130: 120, 500: 130}
JOB = {'GITHUB_RUN_ID': '77', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_JOB': 'hil-tinyusb'}


def sweep_roots(case, base):
    """Point the sweep at fixtures under `base`: its /tmp, its lock dir (this user's, 1777, outside that /tmp as root's
    is outside the candidates) and its ~/.cache."""
    roots = {'TMP': base / 'tmp', 'CACHE': base / 'home' / '.cache', 'LOCK_DIR': base / 'locks'}
    roots['TMP'].mkdir()
    roots['CACHE'].parent.mkdir()
    roots['LOCK_DIR'].mkdir()
    roots['LOCK_DIR'].chmod(0o1777)
    for name, value in (*roots.items(), ('LOCK_DIR_UID', os.getuid())):
        p = mock.patch.object(hook, name, value)
        p.start()
        case.addCleanup(p.stop)
    return roots


class JobHook(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.cg = self.tmp / 'cg' / f'{UNIT}.service'
        self.cg.mkdir(parents=True)
        self.proc = self.tmp / 'proc'
        self.procs = dict(CHAIN)
        for name, value in (('CGROUP_ROOT', self.tmp / 'cg'), ('PROC', self.proc), ('MARKER', self.tmp / 'marker')):
            p = mock.patch.object(hook, name, value)
            p.start()
            self.addCleanup(p.stop)
        sweep_roots(self, self.tmp)
        for p in (mock.patch.object(hook.os, 'getpid', lambda: 500), mock.patch.dict(os.environ, JOB)):
            p.start()
            self.addCleanup(p.stop)
        self.sync()

    def sync(self, cgroup=None):
        """Write /proc and the unit's cgroup.procs from self.procs (`cgroup`: which pids are listed)."""
        shutil.rmtree(self.proc, ignore_errors=True)
        for pid, ppid in self.procs.items():
            d = self.proc / str(pid)
            d.mkdir(parents=True)
            (d / 'stat').write_text(f'{pid} (a) b) S {ppid} 1 1 0\n')
            (d / 'cmdline').write_bytes(f'cmd{pid}\0arg\0'.encode())
        listed = sorted(self.procs) if cgroup is None else cgroup
        (self.cg / 'cgroup.procs').write_text(''.join(f'{p}\n' for p in listed))

    def run_hook(self, verb):
        with mock.patch.object(hook.sys, 'stderr') as err:
            rc = hook.main([verb, UNIT])
        return rc, ''.join(c.args[0] for c in err.write.call_args_list)

    def marker(self):
        return (self.tmp / 'marker').read_text().strip() if (self.tmp / 'marker').exists() else None

    def test_a_clean_start_writes_this_jobs_id_and_complete_marks_it(self):
        self.assertEqual(self.run_hook('start'), (0, ''))
        self.assertEqual(self.marker(), '77-1-hil-tinyusb')
        self.assertEqual(self.run_hook('complete')[0], 0)
        self.assertEqual(self.marker(), '77-1-hil-tinyusb done')
        with mock.patch.dict(os.environ, {'GITHUB_RUN_ID': '78'}):
            self.assertEqual(self.run_hook('start')[0], 0)
        self.assertEqual(self.marker(), '78-1-hil-tinyusb')

    def test_a_job_that_never_completed_only_warns_once_nothing_of_it_runs(self):
        (self.tmp / 'marker').write_text('70-1-hil-tinyusb\n')
        rc, err = self.run_hook('start')
        self.assertEqual(rc, 0)
        self.assertIn('job 70-1-hil-tinyusb never reached its completed hook; nothing of it runs', err)
        self.assertEqual(self.marker(), '77-1-hil-tinyusb')

    def test_a_job_that_never_completed_still_holds_on_any_doubt(self):
        def unsettled(unit):
            raise hook.Hold('the cgroup kept gaining processes')
        for why, make, reason in (
                ('a survivor', lambda s: (self.procs.update({900: 1}), self.sync()), 'processes left'),
                ('unsettled', lambda s: s.enter_context(mock.patch.object(hook, 'survivors', unsettled)),
                 'kept gaining'),
                ('no job id', lambda s: os.environ.pop('GITHUB_JOB'), 'no GITHUB_RUN_ID')):
            with self.subTest(why), mock.patch.dict(os.environ, JOB), contextlib.ExitStack() as stack:
                self.procs = dict(CHAIN)
                self.sync()
                (self.tmp / 'marker').write_text('70-1-hil-tinyusb\n')
                make(stack)
                rc, err = self.run_hook('start')
                self.assertEqual(rc, 1, why)
                self.assertIn(reason, err)
                self.assertEqual(self.marker(), '70-1-hil-tinyusb')

    def test_a_refused_jobs_complete_leaves_the_hold(self):
        self.procs = {**CHAIN, 900: 1}
        self.sync()
        (self.tmp / 'marker').write_text('70-1-hil-tinyusb\n')
        self.assertEqual(self.run_hook('start')[0], 1)
        self.assertEqual(self.run_hook('complete')[0], 0)
        self.assertEqual(self.marker(), '70-1-hil-tinyusb')

    def test_one_boards_open_cleanup_without_a_live_process_refuses_no_job(self):
        """ci.lan 2026-12-13: only a live survivor holds the farm. A board's pending session record and open cleanup
        failure (its server since ended) hold that board through hil_lock, not every job, and keep its receipt."""
        receipt = self.tmp / 'tmp' / 'tinyusb-hil-openocd-esp-1001' / 'hil_openocd_esp_x' / 'receipt.json'
        receipt.parent.mkdir(parents=True)
        receipt.write_text('{}')
        locks = self.tmp / 'locks'
        (locks / 'jtag-86666369.openocd-esp-pending.json').write_text(json.dumps({'sessions': [{'receipt': str(receipt)}]}))
        (locks / 'metro_s3.cleanup.jsonl').write_text(json.dumps({'event': 'failed', 'id': '702447f1429348cd',
                                                                  'retained': [str(receipt)]}) + '\n')
        (locks / 'metro_s3.cleanup.jsonl.mutex').write_text('')
        rc, err = self.run_hook('start')
        self.assertEqual(rc, 0)
        self.assertNotIn('held', err)
        self.assertIn(f'kept {receipt.parent.parent}', err)
        self.assertEqual(self.marker(), '77-1-hil-tinyusb')
        self.assertTrue(receipt.exists(), 'kept for its end and the failure')

    def test_a_leftover_process_holds_root_owned_and_orphaned_ones_included(self):
        for left in ({900: 1}, {900: 130}, {900: 1, 901: 900}):
            with self.subTest(left=left):
                self.procs = {**CHAIN, **left}
                self.sync()
                rc, err = self.run_hook('start')
                self.assertEqual(rc, 1)
                self.assertIn('processes left from an earlier job: 900 cmd900 arg', err)
                self.assertIsNone(self.marker())

    def test_a_process_in_a_child_cgroup_counts(self):
        self.procs = {**CHAIN, 900: 1}
        self.sync(cgroup=sorted(CHAIN))
        (self.cg / 'sub').mkdir()
        (self.cg / 'sub' / 'cgroup.procs').write_text('900\n')
        self.assertEqual(self.run_hook('start')[0], 1)

    def test_the_hooks_own_children_and_vanished_pids_do_not(self):
        self.procs = {**CHAIN, 600: 500}
        self.sync(cgroup=sorted(CHAIN) + [600, 950])     # 950 exited between the listing and the look
        self.assertEqual(self.run_hook('start')[0], 0)

    def test_a_live_process_whose_parent_exits_mid_walk_still_counts(self):
        self.procs = {**CHAIN, 900: 901, 901: 1}
        self.sync()
        real = hook.parent

        def parent(pid):
            return None if pid == 901 else real(pid)    # 901 exits between the listing and the walk
        with mock.patch.object(hook, 'parent', parent):
            self.assertEqual(hook.survivors(UNIT), [900])

    def test_a_comm_cut_mid_character_still_gives_the_parent(self):
        self.procs = {**CHAIN, 900: 1}
        self.sync()
        (self.proc / '900' / 'stat').write_bytes(cut_comm_stat(900, ppid=1))
        self.assertEqual(hook.parent(900), 1)
        self.assertEqual(hook.survivors(UNIT), [900])

    def test_a_pid_that_joins_during_the_scan_is_seen(self):
        self.procs = {**CHAIN, 900: 1}
        self.sync(cgroup=sorted(CHAIN))
        listings = iter([set(CHAIN), set(CHAIN) | {900}, set(CHAIN) | {900}])
        with mock.patch.object(hook, 'unit_pids', lambda unit: next(listings)):
            self.assertEqual(hook.survivors(UNIT), [900])

    def test_a_cgroup_that_never_settles_holds(self):
        counter = iter(range(1000, 2000))
        with mock.patch.object(hook, 'unit_pids', lambda unit: set(CHAIN) | {next(counter)}):
            with self.assertRaises(hook.Hold):
                hook.survivors(UNIT)

    def test_doubt_holds(self):
        cases = {'unreadable cgroup': lambda: shutil.rmtree(self.cg),
                 'empty cgroup': lambda: (self.cg / 'cgroup.procs').write_text(''),
                 'no job id': lambda: os.environ.pop('GITHUB_JOB')}
        for why, make in cases.items():
            with self.subTest(why), mock.patch.dict(os.environ, JOB):
                self.cg.mkdir(parents=True, exist_ok=True)
                self.sync()
                make()
                self.assertEqual(self.run_hook('start')[0], 1, why)
                self.assertIsNone(self.marker())

    def test_only_a_survivor_hold_tells_the_operator_to_end_processes(self):
        ending = 'ends those processes'
        self.procs = {**CHAIN, 900: 1}
        self.sync()
        rc, err = self.run_hook('start')
        self.assertEqual(rc, 1)
        self.assertIn(ending, err)
        cases = {'unreadable cgroup': lambda: shutil.rmtree(self.cg),
                 'no job id': lambda: os.environ.pop('GITHUB_JOB'),
                 'OSError': lambda: (self.tmp / 'marker').mkdir()}
        for why, make in cases.items():
            with self.subTest(why), mock.patch.dict(os.environ, JOB):
                self.procs = dict(CHAIN)
                self.cg.mkdir(parents=True, exist_ok=True)
                self.sync()
                make()
                rc, err = self.run_hook('start')
                self.assertEqual(rc, 1, why)
                self.assertNotIn(ending, err)
                self.assertIn('resolves that reason', err)

    def test_only_its_own_units_cgroup_counts(self):
        other = self.tmp / 'cg' / 'hil-runner-tinyuf2.service'
        other.mkdir()
        (other / 'cgroup.procs').write_text('900\n')
        self.procs = {**CHAIN, 900: 1}
        self.sync(cgroup=sorted(CHAIN))
        self.assertEqual(self.run_hook('start'), (0, ''))
        self.assertEqual(hook.survivors('hil-runner-tinyuf2'), [900])

    def test_bad_usage(self):
        self.assertEqual(hook.main(['stop', UNIT]), 2)
        self.assertEqual(hook.main(['start']), 2)


class Sweep(unittest.TestCase):
    """start's sweep of /tmp and ~/.cache around the cleanup evidence in the lock dir."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.base)
        r = sweep_roots(self, self.base)
        self.tmp, self.cache, self.locks = r['TMP'], r['CACHE'], r['LOCK_DIR']

    def entry(self, name):
        d = self.tmp / name
        d.mkdir()
        (d / 'receipt.json').write_text('{}')
        return d

    def record(self, name, value):
        (self.locks / name).write_text(value if isinstance(value, str) else json.dumps(value))

    def sweep(self):
        with mock.patch.object(hook.sys, 'stderr') as err:
            hook.sweep()
        return ''.join(c.args[0] for c in err.write.call_args_list)

    def left(self):
        return sorted(p.name for p in self.tmp.iterdir()) + (['.cache'] if self.cache.exists() else [])

    def test_the_kaluga_receipt_a_cancelled_job_left_pending_is_kept(self):
        # 2026-12-07 on ci.lan: the next job's sweep deleted it, so the session could never be ended
        receipt = self.entry('tinyusb-hil-openocd-esp-1001') / 'receipt.json'
        self.entry('unrelated')
        self.cache.mkdir()
        self.record('ftdi-serialless.openocd-esp-pending.json', {'sessions': [{'receipt': str(receipt)}]})
        err = self.sweep()
        self.assertEqual(self.left(), ['tinyusb-hil-openocd-esp-1001'])
        self.assertIn(f'kept {receipt.parent}: {self.locks}/ftdi-serialless.openocd-esp-pending.json names it', err)

    def test_open_failures_protect_and_closed_ones_do_not(self):
        kept, gone, acked = (self.entry(n) for n in ('kept', 'restored', 'acked'))
        log = [{'event': 'failed', 'id': 'a', 'retained': [str(kept / 'receipt.json')]},
               {'event': 'failed', 'id': 'b', 'retained': [str(gone / 'receipt.json')]},
               {'event': 'failed', 'id': 'c', 'receipts': [{'lock': str(acked / 'op.lock')}]},
               {'event': 'restored', 'failure': 'b'}, {'event': 'acknowledged', 'failure': 'c'}]
        self.record('kaluga.cleanup.jsonl', ''.join(json.dumps(e) + '\n' for e in log))
        self.record('kaluga.cleanup.jsonl.mutex', '')
        self.sweep()
        self.assertEqual(self.left(), ['kept'])

    def test_a_failure_stays_open_unless_a_closing_event_names_its_string_id(self):
        # as hil_lock.open_cleanup_failures: no id, or a closing event without a string failure, closes nothing
        noid, listed, torn = (self.entry(n) for n in ('noid', 'listed', 'torn'))
        log = [{'event': 'failed', 'retained': [str(noid / 'receipt.json')]},
               {'event': 'failed', 'id': ['x'], 'retained': [str(listed / 'receipt.json')]},
               {'event': 'restored'}, {'event': 'acknowledged', 'failure': ['x']}]
        self.record('a.cleanup.jsonl', ''.join(json.dumps(e) + '\n' for e in log)
                    + json.dumps({'event': 'failed', 'retained': [str(torn / 'receipt.json')]}))
        self.record('a.cleanup.jsonl.mutex', '')
        self.entry('free')
        self.sweep()
        self.assertEqual(self.left(), ['listed', 'noid'])   # a torn last line is a dead writer's, as hil_lock reads it

    def test_a_failures_own_null_evidence_falls_back_to_its_task(self):
        task = self.entry('task')
        self.record('a.cleanup.jsonl', json.dumps({'event': 'failed', 'id': 'f', 'retained': None, 'receipts': None,
                                                   'task': {'retained': [str(task / 'receipt.json')]}}) + '\n')
        self.record('a.cleanup.jsonl.mutex', '')
        self.entry('free')
        self.sweep()
        self.assertEqual(self.left(), ['task'])

    def test_a_cleanup_log_mutex_held_past_its_wait_skips(self):
        self.entry('x')
        self.record('a.cleanup.jsonl', '')
        self.record('a.cleanup.jsonl.mutex', '')
        fd = os.open(self.locks / 'a.cleanup.jsonl.mutex', os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(hook, 'LOG_WAIT', 0.1):
            self.assertIn('a.cleanup.jsonl.mutex held past', self.sweep())
        self.assertEqual(self.left(), ['x'])

    def test_a_tracked_receipt_a_holder_record_and_a_journal_predecessor_protect(self):
        ops, held, journal = (self.entry(n) for n in ('ops', 'held', 'journal'))
        self.record('a-pending.json', {'sessions': [{'receipt': {'token': 't', 'lock': str(ops / 'op.lock'),
                                                                 'record': str(ops / 'op.json'), 'log': None}}]})
        self.record('b.lock', {'pid': 1, 'runDir': 'hil-run/b', 'retained': [str(held / 'receipt.json')]})
        self.record('c.takeover', {'predecessor': json.dumps({'receipts': [{'files': [str(journal / 'x')]}]})})
        self.entry('gone')
        self.assertEqual(self.sweep().count('kept '), 3)
        self.assertEqual(self.left(), ['held', 'journal', 'ops'])

    def test_json_escapes_and_a_reference_above_the_entries(self):
        self.entry('esc')
        self.record('a.lock', '{"retained": ["' + str(self.tmp / 'esc' / 'r').replace('/', '\\u002f') + '"]}')
        self.entry('other')
        self.sweep()
        self.assertEqual(self.left(), ['esc'])
        self.entry('other')
        self.record('b.lock', {'note': str(self.tmp)})
        self.sweep()
        self.assertEqual(self.left(), ['esc', 'other'])

    def test_the_cache_is_kept_only_when_named(self):
        self.cache.mkdir()
        (self.cache / 'x').write_text('')
        self.record('a.lock', {'retained': [str(self.cache / 'x')]})
        self.sweep()
        self.assertTrue(self.cache.exists())
        (self.locks / 'a.lock').write_text('')
        self.sweep()
        self.assertFalse(self.cache.exists())

    def test_links_on_the_way_to_a_reference_are_kept_and_a_candidate_link_is_not_followed(self):
        target = self.entry('target')
        (self.tmp / 'hop').mkdir()
        (self.tmp / 'hop' / 'next').symlink_to(target)
        (self.tmp / 'alias').symlink_to(self.tmp / 'hop' / 'next')
        self.record('a.lock', {'retained': [str(self.tmp / 'alias' / 'receipt.json')]})
        outside = self.base / 'outside'
        outside.mkdir()
        (self.tmp / 'stray').symlink_to(outside)
        self.sweep()
        self.assertEqual(self.left(), ['alias', 'hop', 'target'])
        self.assertTrue(outside.exists())

    def test_a_symlinked_tmp_or_home_matches_references_either_side_of_the_link(self):
        for name in ('tmp', 'home'):
            (self.base / name).rename(self.base / f'real{name}')
            (self.base / name).symlink_to(self.base / f'real{name}')
        lexical, physical = self.entry('lexical'), self.entry('physical')
        self.cache.mkdir()
        self.record('a-pending.json', {'sessions': [
            {'receipt': str(lexical / 'receipt.json')},
            {'receipt': str(self.base / 'realtmp' / 'physical' / 'receipt.json')},
            {'receipt': str(self.base / 'realhome' / '.cache' / 'receipt.json')}]})
        self.entry('doomed')
        self.sweep()
        self.assertEqual(self.left(), ['lexical', 'physical', '.cache'])
        self.assertTrue((self.base / 'tmp').is_symlink() and (self.base / 'home').is_symlink())

    def test_doubt_skips_the_whole_sweep(self):
        cases = {
            'not JSON': lambda: self.record('a.lock', '{'),
            'a record being rewritten': lambda: self.record('a.lock', '#{}'),
            'a line is not a JSON object': lambda: (self.record('a.cleanup.jsonl', '[]\n'),
                                                     self.record('a.cleanup.jsonl.mutex', '')),
            'relative receipt path': lambda: self.record('a-pending.json', {'sessions': [{'receipt': 'r.json'}]}),
            "relative receipt path 'state'": lambda: self.record(
                'a-pending.json', {'sessions': [{'receipt': {'token': 't', 'stateDir': 'state'}}]}),
            'predecessor: not JSON': lambda: self.record('a.takeover', {'predecessor': '{"retained": ['}),
            'predecessor: a record being rewritten': lambda: self.record('a.takeover', {'predecessor': '!{}'}),
            'not a regular file': lambda: (self.locks / 'fifo').mkdir(),
            "a.lock: not a JSON object": lambda: self.record('a.lock', 'null'),
            'a-pending.json: not JSON': lambda: self.record('a-pending.json', '~{}'),
            'sessions not a list of receipts': lambda: self.record('a-pending.json', {'sessions': None}),
            'retained not a list': lambda: self.record('a.lock', {'retained': str(self.tmp / 'doomed')}),
            'a.lock: retained not a list': lambda: self.record('a.lock', {'retained': None}),
            'a.cleanup.jsonl: receipts not a list': lambda: (
                self.record('a.cleanup.jsonl', json.dumps({'event': 'failed', 'task': {'receipts': None}}) + '\n'),
                self.record('a.cleanup.jsonl.mutex', '')),
            "files not a list": lambda: self.record(
                'a-pending.json', {'sessions': [{'receipt': {'token': 't', 'files': False}}]}),
            'a-pending.json: not JSON;': lambda: self.record('a-pending.json', ''),
            'a.cleanup.jsonl.mutex: No such file': lambda: self.record('a.cleanup.jsonl', '{"event": "failed"}'),
            'a.cleanup.jsonl.mutex: not a regular file': lambda: (
                self.record('a.cleanup.jsonl', '{"event": "failed"}'), os.mkfifo(self.locks / 'a.cleanup.jsonl.mutex')),
            'symlink loop': lambda: ((self.tmp / 'loop').symlink_to(self.tmp / 'loop'),
                                     self.record('a.lock', {'x': str(self.tmp / 'loop' / 'r')})),
            'is not a 1777 directory': lambda: self.locks.chmod(0o755),
            'No such file': lambda: self.locks.rmdir(),
            'a.takeover predecessor: not encodable': lambda: self.record('a.takeover', {'predecessor': '\ud800'}),
            'surrogates not allowed': lambda: self.record('a.lock', {'retained': ['/\ud800']}),
            'embedded null': lambda: self.record('a.lock', {'retained': ['/a\0b']}),
            'a.lock: not JSON;': lambda: self.record('a.lock', '[' * 100000),
        }
        for why, make in cases.items():
            with self.subTest(why):
                self.setUp()
                self.entry('doomed')
                make()
                err = self.sweep()
                self.assertIn('sweep skipped', err)
                self.assertIn(why, err)
                self.assertIn('doomed', self.left())

    def test_a_string_no_path_can_hold_skips_past_a_missing_component(self):
        for bad, why in (('\0', 'embedded null'), ('\ud800', 'surrogates not allowed')):
            with self.subTest(why):
                self.setUp()
                self.entry('doomed')
                self.record('a.lock', {'retained': [str(self.tmp / 'missing') + '/' + bad]})
                err = self.sweep()
                self.assertIn('sweep skipped', err)
                self.assertIn(why, err)
                self.assertIn('doomed', self.left())

    def test_a_record_nested_deeper_than_it_walks_skips(self):
        depth = 3 * sys.getrecursionlimit()       # the decoder's own limit may stop it first
        self.record('a.lock', '{"k": ' * depth + json.dumps(str(self.tmp / 'x')) + '}' * depth)
        self.entry('doomed')
        self.assertRegex(self.sweep(), r'sweep skipped: a\.lock: (not JSON|nested too deep)')
        self.assertEqual(self.left(), ['doomed'])

    def test_hidden_names_are_not_records(self):
        kept = self.entry('kept')
        self.record('a-pending.json', {'sessions': [{'receipt': str(kept / 'receipt.json')}]})
        self.record('.a-pending.json.123.deadbeef', '{"sessions": [')   # a killed _replace_file's staging file
        self.record('.fence.json', {'token': 't', 'note': str(self.tmp / 'doomed')})
        self.entry('doomed')
        self.assertNotIn('sweep skipped', self.sweep())
        self.assertEqual(self.left(), ['kept'])

    def test_a_relative_home_skips(self):
        self.entry('x')
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.base)                           # its cache exists there, so the sweep would list it
        for home in ('.', 'rel/home'):             # the KeyError, and a cache resolved against cwd
            cache = Path(home) / '.cache'
            cache.mkdir(parents=True, exist_ok=True)
            with self.subTest(home), mock.patch.object(hook, 'CACHE', cache):
                self.assertIn('is not absolute', self.sweep())
                self.assertEqual(self.left(), ['x'])
                self.assertTrue(cache.is_dir())

    def test_an_unexpected_error_resolving_a_reference_or_listing_tmp_skips(self):
        target = self.entry('target')
        self.record('a.lock', {'retained': [str(target / 'receipt.json')]})
        self.entry('doomed')
        real = os.lstat

        def eio(path, *a, **k):
            if str(path) == str(target):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real(path, *a, **k)
        with mock.patch.object(hook.os, 'lstat', eio):
            self.assertIn('sweep skipped', self.sweep())
        with mock.patch.object(hook.os, 'listdir', side_effect=PermissionError(errno.EACCES, 'Permission denied')):
            self.assertIn('sweep skipped', self.sweep())
        self.assertEqual(self.left(), ['doomed', 'target'])

    def test_a_record_a_taker_never_finished_names_nothing(self):
        self.entry('x')
        self.record('a.lock', '~' + json.dumps({'retained': [str(self.tmp / 'x')]}))
        self.record('b.takeover', {'predecessor': '~{'})
        self.record('c.takeover', {'predecessor': ''})
        self.sweep()
        self.assertEqual(self.left(), [])

    def test_a_reference_resolving_to_tmp_itself_keeps_everything(self):
        for alias in ('.', '/', '../tmp'):
            with self.subTest(alias):
                self.setUp()
                self.entry('other')
                (self.tmp / 'alias').symlink_to(alias if alias != '/' else self.tmp)
                self.record('a.lock', {'retained': [str(self.tmp / 'alias')]})
                self.sweep()
                self.assertEqual(self.left(), ['alias', 'other'])

    def test_an_alias_outside_the_candidates_and_dotdot_after_a_link_are_followed(self):
        target, sub = self.entry('target'), self.entry('sub')
        (self.base / 'outside').symlink_to(target)
        (sub / 'up').symlink_to(self.tmp / 'target' / 'receipt.json')
        self.record('a.lock', {'retained': [str(self.base / 'outside' / 'receipt.json'),
                                            str(self.tmp / 'sub' / 'up' / '..' / '..' / 'kept' / 'r')]})
        self.entry('kept')
        self.entry('doomed')
        self.sweep()
        self.assertEqual(self.left(), ['kept', 'sub', 'target'])

    def test_the_hooks_copies_of_hil_lock_names_match(self):
        hil_lock = self.hil_lock()
        self.assertEqual(HOOK_LOCK_DIR, Path(hil_lock.BOARD_LOCK_DIR))
        self.assertEqual(hook.CLOSING, hil_lock.CLOSING_EVENTS)
        self.assertEqual(hook.IGNORED, (hil_lock.PENDING_MUTEX, hil_lock.PENDING_CLEARED))
        self.assertEqual(hook.LOG_WAIT, hil_lock.LOG_WAIT)
        self.assertEqual((hook.ACQUIRING, hook.REWRITING, hook.UNLOGGED),
                         (hil_lock.ACQUIRING, hil_lock.REWRITING, hil_lock.UNLOGGED))
        with mock.patch.object(hil_lock, 'BOARD_LOCK_DIR', str(self.locks)):
            hil_lock.log_cleanup_failure('kaluga', 'hil_test.py', detail='left')
        self.assertTrue((self.locks / f'kaluga{hook.CLEANUP_LOG}').is_file())
        self.assertTrue((self.locks / f'kaluga{hook.CLEANUP_LOG}{hook.MUTEX}').is_file())

    def hil_lock(self):
        sys.path.insert(0, str(FARM.parent.parent / 'hil' / 'scripts'))
        import hil_lock
        return hil_lock

    def test_relative_metadata_and_mutexes_do_not_count(self):
        self.entry('x')
        self.record('a.lock', {'runDir': 'hil-run/a', 'reason': 'hil_test.py'})
        self.record('a.lock.mutex', '')
        self.record('r-pending.json.cleared.jsonl', json.dumps({'sessions': [{'receipt': str(self.tmp / 'x')}]}) + '\n')
        self.sweep()
        self.assertEqual(self.left(), [])

    def test_another_users_entry_and_a_replaced_one_are_left(self):
        self.entry('theirs')
        real = os.lstat
        mine = os.geteuid()
        with mock.patch.object(hook.os, 'geteuid', lambda: mine + 1):
            self.sweep()
        self.assertEqual(self.left(), ['theirs'])
        self.entry('swapped')
        calls = []

        def lstat(path, *a, **k):
            st = real(path, *a, **k)
            if str(path).endswith('swapped'):
                calls.append(path)
                if len(calls) > 1:        # listed once, then replaced before its removal
                    return os.stat_result((st.st_mode, st.st_ino + 1) + tuple(st)[2:])
            return st
        with mock.patch.object(hook.os, 'lstat', lstat):
            self.sweep()
        self.assertIn('swapped', self.left())

    def test_records_written_by_hil_lock_itself_are_honoured(self):
        hil_lock = self.hil_lock()
        with mock.patch.object(hil_lock, 'BOARD_LOCK_DIR', str(self.locks)):
            session = self.entry('session')
            hil_lock.PendingSessions('kaluga', 'openocd-esp').add([{'receipt': str(session / 'receipt.json')}])
            tracked = self.entry('tracked')
            hil_lock.log_cleanup_failure('kaluga', 'hil_test.py', detail='left',
                                         receipts=[{'token': 't', 'lock': str(tracked / 'op.lock')}])
        self.entry('free')
        self.sweep()
        self.assertEqual(self.left(), ['session', 'tracked'])


def setUpModule():
    guard_survivors(__name__)


if __name__ == '__main__':
    unittest.main()
