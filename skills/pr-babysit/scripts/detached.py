"""Work that outlives the call asking for it, waited on over several bounded calls: what `--job DIR` of build.py and
hooks.py does.

DIR holds one request. The first call makes DIR, starts the runner in a process of its own (`SCRIPT --run-job DIR`)
and every call, the first included, waits up to its --wait-seconds. The runner stops work past its limit, or work no
call has waited on for --abandon-seconds. DIR's files:
  request.json  {id, request, work, started, limit, abandon, stopGrace}: request is what a later call must repeat,
                work what the script's prepare() made
  runner.json   {pid, start} of the runner, written by the call that started it and by the runner before anything else
  child.json    {} right before the runner starts the work's process, then its {pid, start}; that process leads a
                session (POSIX) or process group (Windows) of its own
  alive, poll   touched by the runner, and by each waiting call
  receipt.json  the runner's last word: the work's line, or {error, survivors}
  setaside      the claim of the one call that sets DIR aside

A finished job that no longer counts (abandoned, failed, the checkout changed since) is set aside as DIR.<ns>.old and
done again. One whose runner went silent without a receipt is an error that stands, except on Linux, the one place
recovery is automatic: there it is set aside too once /proc shows no process of its run, that is the runner, any in the
child's session, and any whose environment, as far as this user may read it, holds the run's MARK, one in a session of
its own included. A process that left the session and cleared its environment both, or runs as another user, is not
told there. Anywhere else (Windows, macOS, a host without /proc) nothing tells a grandchild whose parents are gone, so
whoever finds that nothing of the run still works on the checkout removes DIR by hand.
"""

import argparse
import contextlib
import ctypes
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from facts import Unusable, git  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
import windows  # noqa: E402

ABANDON = 900  # seconds without a waiting call before a job is killed
ALIVE = 60  # seconds the runner's heartbeat may age before it counts as gone
TICK = 0.2  # seconds between the runner's and a waiting call's looks
STOP_GRACE = 10  # seconds stopped work gets after SIGTERM, then after SIGKILL
REQUEST_WAIT = 10  # seconds an attaching call waits for another call's request.json or set-aside
PR_SET_CHILD_SUBREAPER = 36  # prctl(2)
MARK = 'PR_BABYSIT_JOB_'  # + the run's id: an environment variable its runner and everything below it inherit


class Work:
    """What a script's job does. A call's holds the script's arguments; the runner's has only what prepare() made."""
    script = None  # the file whose `--run-job DIR` calls run()

    def request(self, revision):
        """What a later call must repeat to attach, JSON-able."""
        raise NotImplementedError

    def prepare(self):
        """What the runner needs, JSON-able: `revision`, `top` (where it runs), `uses` (the paths the work may hold) and
        whatever spawn() and finish() read. It leaves nothing behind when it fails."""
        raise NotImplementedError

    def undo(self, made):
        """Remove all prepare() made, for a job that never started."""
        self.release(made)

    def release(self, made):
        """Remove what the work no longer needs once nothing of it runs; what could not be. Again is harmless."""
        raise NotImplementedError

    def spawn(self, made, d, **group):
        raise NotImplementedError

    def finish(self, made, d, code, state):
        """The receipt of work whose process exited code; state done, timedOut or abandoned."""
        raise NotImplementedError

    def stale(self, receipt):
        """Why a finished job no longer speaks for the checkout, or None."""
        raise NotImplementedError


def add_arguments(p, stop_grace=STOP_GRACE):
    p.add_argument('--job')
    p.add_argument('--wait-seconds', type=int)
    p.add_argument('--timeout-seconds', type=int)
    p.add_argument('--abandon-seconds', type=int, default=ABANDON)
    p.add_argument('--stop-grace-seconds', type=int, default=stop_grace, help=argparse.SUPPRESS)  # tests only


def check_arguments(a):
    if (a.job is None) != (a.wait_seconds is None) or (a.job is None) != (a.timeout_seconds is None):
        raise Unusable('usage: --job, --wait-seconds and --timeout-seconds go together')
    if a.job is not None and (a.wait_seconds < 0 or a.timeout_seconds < 1 or a.stop_grace_seconds < 1):
        raise Unusable('usage: --wait-seconds must be >= 0, --timeout-seconds and --stop-grace-seconds >= 1')


def write_json(path, value):
    tmp = path.with_name(f'{path.name}.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(value), encoding='utf-8')
    windows.replace(tmp, path)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (FileNotFoundError, NotADirectoryError):
        return None


def age(path):
    try:
        return time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return float('inf')


def stat_fields(pid):
    """/proc/<pid>/stat past the command name (state, ppid, pgrp, session...), None when it cannot be read."""
    try:
        fields = Path(f'/proc/{pid}/stat').read_text(errors='replace').rsplit(')', 1)[1].split()
        return fields if len(fields) > 19 else None
    except (OSError, IndexError):
        return None


def processes():
    """{pid: stat_fields()} of every process, {} without /proc."""
    pids = [int(p.name) for p in Path('/proc').glob('[0-9]*')]
    return {pid: fields for pid in pids if (fields := stat_fields(pid))}


def start_time(pid):
    """pid's start time as /proc gives it, None elsewhere."""
    fields = stat_fields(pid)
    return fields and fields[19]


def identity(pid):
    return {'pid': pid, 'start': start_time(pid)}


def alive(pid):
    if os.name == 'nt':
        return windows.alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # another user's: it exists
        pass
    fields = stat_fields(pid)
    return fields is None or fields[0] not in 'ZX'


def lives(who):
    """Whether the process identity() named still runs; a start time the host does not give leaves it to the pid."""
    now = start_time(who['pid'])
    return alive(who['pid']) and (now is None or who['start'] is None or now == who['start'])


def marked(pid, mark):
    try:
        return mark in Path(f'/proc/{pid}/environ').read_bytes().split(b'\0')
    except OSError:  # gone, or another user's
        return False


def survivors(d, req):
    """The pids of the job's run that still run, after its runner went silent; Unusable when this host or the job's
    records cannot tell."""
    runner, child = read_json(d / 'runner.json'), read_json(d / 'child.json')
    if runner is None or not os.path.isdir('/proc/self'):
        pids = ' and '.join(f"{name} {who['pid']}" for name, who in (('runner', runner), ('child', child)) if who)
        raise Unusable(f"the runner of {d.as_posix()} stopped without a receipt, and "
                       f"{'its records' if runner is None else 'this host'} cannot show whether anything it started still runs: "
                       f"look for {pids or 'its processes'} and what they started, and once nothing of the run works on the "
                       'checkout, remove that directory by hand')
    left = {runner['pid']} if lives(runner) else set()
    if child is None:  # it started nothing
        return sorted(left)
    mark = f"{MARK}{req['id']}=1".encode()
    procs = processes()
    leader = procs.get(child['pid']) if child else None
    # a leader started at another time is a later process that took the pid, its session not the run's
    session = child.get('pid') if not leader or leader[19] == child['start'] else None
    return sorted(left | {pid for pid, fields in procs.items() if fields[0] not in 'ZX' and
                          (int(fields[3]) == session or marked(pid, mark))})


def subreaper():
    """Make every orphaned descendant this process's child (Linux), so a stop still finds one that left the work's
    session; elsewhere the work's process group is all a stop reaches."""
    with contextlib.suppress(OSError, AttributeError, TypeError):
        ctypes.CDLL(None, use_errno=True).prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)


def below():
    """{pid: (ppid, state)} of every process below this one, from /proc ({} without it)."""
    procs = {pid: (int(fields[1]), fields[0]) for pid, fields in processes().items()}
    children = {}
    for pid, (ppid, _) in procs.items():
        children.setdefault(ppid, []).append(pid)
    found, frontier = {}, [os.getpid()]
    while frontier:
        for pid in children.get(frontier.pop(), []):
            if pid not in found:
                found[pid] = procs[pid]
                frontier.append(pid)
    return found


def kill(proc, grace):
    """Stop proc and every process below this runner, one in a session of its own included; the pids that still run
    after."""
    if os.name == 'nt':
        return [] if windows.kill_tree(proc, 30) is not None else [proc.pid]
    # SIGKILL after the grace whatever went: a child that ignores SIGTERM outlives the shell
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
        for pid in below():
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, sig)
        end = time.monotonic() + grace
        while time.monotonic() < end and (proc.poll() is None or running(proc)):
            time.sleep(0.25)
    return running(proc)


def running(proc):
    """The live processes below this one, after reaping the dead ones left to it but proc, whose status is Popen's."""
    procs = below()
    for pid, (ppid, state) in procs.items():
        if state == 'Z' and ppid == os.getpid() and pid != proc.pid:
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
    return [pid for pid, (_, state) in procs.items() if state != 'Z']


def run(work, d):
    """The detached runner: do what d/request.json holds, beating d/alive, then write d/receipt.json."""
    d = Path(d)
    write_json(d / 'runner.json', identity(os.getpid()))
    req = read_json(d / 'request.json')
    made, deadline = req['work'], req['started'] + req['limit']
    state, left, proc = 'done', [], None
    try:
        if os.name != 'nt':
            subreaper()
        group = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
        write_json(d / 'child.json', {})
        proc = work.spawn(made, d, **group)
        write_json(d / 'child.json', identity(proc.pid))
        while proc.poll() is None:
            (d / 'alive').touch()
            if time.time() > deadline:
                state = 'timedOut'
            elif age(d / 'poll') > req['abandon']:
                state = 'abandoned'
            if state != 'done':
                left = kill(proc, req['stopGrace'])
                break
            time.sleep(TICK)
        # Nothing is waited on or removed under a process that outlived its stop: it may still use them.
        if not left:
            try:
                code = proc.wait(ALIVE)
            except subprocess.TimeoutExpired:
                left = [proc.pid]
        if left:
            raise Unusable(f'the work was stopped {state}')
        out = {**work.finish(made, d, code, state), 'state': state}
    except (Unusable, OSError) as e:
        if proc is not None and not left:
            left = kill(proc, req['stopGrace'])
        kept = [] if left else work.release(made)
        # survivors: what a later call checks before it does the work again
        out = {'error': f"{e}, and process(es) {left} still run; what they may use is left: {made['uses']}" if left
               else f'{e}; cleanup left {kept}' if kept else str(e), **({'survivors': left} if left else {})}
    write_json(d / 'receipt.json', out)


def start(work, d, a, limit):
    """Record the request in d, which this call just made, and start its runner; on any failure nothing of it stays."""
    made = None
    try:
        made = work.prepare()
        req = {'id': secrets.token_hex(8), 'request': work.request(made['revision']), 'work': made, 'started': time.time(),
               'limit': limit, 'abandon': a.abandon_seconds, 'stopGrace': a.stop_grace_seconds}
        write_json(d / 'request.json', req)
        (d / 'alive').touch()
        (d / 'poll').touch()
        # Windows: a console of its own with no window, not none (DETACHED_PROCESS): the work and every console
        # program below it would each open a visible console, and closing one stops it (0xC000013A)
        detach = ({'creationflags': subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt'
                  else {'start_new_session': True})
        with open(d / 'runner.log', 'ab') as err:
            runner = subprocess.Popen([sys.executable, str(work.script), '--run-job', str(d)], cwd=made['top'],
                                      env={**os.environ, f"{MARK}{req['id']}": '1'}, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.DEVNULL, stderr=err, close_fds=True, **detach)
    except BaseException:
        if made is not None:
            work.undo(made)
        shutil.rmtree(d, ignore_errors=True)
        raise
    # For a runner that dies before it records itself; one that lives does.
    with contextlib.suppress(OSError):
        write_json(d / 'runner.json', identity(runner.pid))
    return req


def over(work, d, req):
    """Why the job in d no longer counts, None while it does; Unusable while what is left of a silent runner's run
    still runs."""
    receipt = read_json(d / 'receipt.json')
    if receipt is None:
        if age(d / 'alive') <= ALIVE:
            return None
        if left := survivors(d, req):
            raise Unusable(f'the runner of {d.as_posix()} went silent without a receipt, and process(es) {left} of its run still run')
        return 'its runner stopped without a receipt'
    if 'error' in receipt:
        return None if any(alive(p) for p in receipt.get('survivors', [])) else receipt['error']
    return 'no call waited on it' if receipt['state'] == 'abandoned' else work.stale(receipt)


def set_aside(work, d, req):
    """Whether this call set the job req aside; not when another call claimed that, or d holds a job that counts."""
    claim = d / 'setaside'
    try:
        os.close(os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except (FileExistsError, FileNotFoundError):
        return False
    renamed = False
    try:
        # Read again: another call may have replaced the job req was read from, or its runner written a receipt.
        if read_json(d / 'request.json') != req or (why := over(work, d, req)) is None:
            return False
        receipt = read_json(d / 'receipt.json')
        windows.retry(lambda: d.rename(d.with_name(f'{d.name}.{time.time_ns()}.old')))
        renamed = True
    finally:
        if not renamed:
            claim.unlink(missing_ok=True)
    print(f'{work.script.name}: {d.as_posix()} set aside: {why}', file=sys.stderr)
    if receipt is None or 'error' in receipt:
        work.release(req['work'])
    return True


def attach(work, d, a, limit, revision):
    """The request of the job in d, started by this call when d holds none or one that no longer counts."""
    end = time.monotonic() + REQUEST_WAIT
    while True:
        try:
            d.mkdir()
        except FileExistsError:
            pass
        else:
            return start(work, d, a, limit)
        req = read_json(d / 'request.json')  # written right after its call's mkdir
        if req is not None:
            if req['request'] != work.request(revision):
                raise Unusable(f'{d.as_posix()} holds another request: {json.dumps(req["request"])}')
            if over(work, d, req) is None:
                return req
            if set_aside(work, d, req):
                continue
        if time.monotonic() >= end:
            raise Unusable(f'{d.as_posix()} holds no request' if req is None else
                           f"another call's claim {(d / 'setaside').as_posix()} stays: remove it if that call is gone")
        time.sleep(TICK)


def wait(work, a, limit=None):
    """The job's receipt once its runner wrote one, or {state: running, revision, elapsed} when a.wait_seconds pass
    first; the runner stops the work limit seconds (a.timeout_seconds) after it started."""
    end = time.monotonic() + a.wait_seconds
    d = Path(a.job)
    d.parent.mkdir(parents=True, exist_ok=True)
    revision = git('rev-parse', 'HEAD').strip()
    find = lambda: attach(work, d, a, limit or a.timeout_seconds, revision)
    req = find()
    while True:
        try:
            (d / 'poll').touch()
        except FileNotFoundError:  # another call set the job aside
            req = find()
        if (out := read_json(d / 'receipt.json')) is not None:
            if 'error' in out:
                raise Unusable(out['error'])
            return out
        if age(d / 'alive') > ALIVE:
            req = find()
        if time.monotonic() >= end:
            return {'state': 'running', 'revision': req['request']['revision'], 'elapsed': int(time.time() - req['started'])}
        time.sleep(TICK)
