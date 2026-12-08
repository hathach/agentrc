#!/usr/bin/python3 -I
"""The runner's job hooks: hold the farm after a job that may have left processes behind.

  job_hook.py start UNIT      before each job (ACTIONS_RUNNER_HOOK_JOB_STARTED), as that runner's user
  job_hook.py complete UNIT   after it (ACTIONS_RUNNER_HOOK_JOB_COMPLETED), an always() post step

`start` refuses the job (exit 1) while the runner unit's cgroup subtree holds any process
besides this hook and its ancestors: what is left from an earlier job, root helpers
included. A marker naming a job that never reached `complete` (a killed worker, a host
crash) is only a warning once that scan is clean: its board locks ended with its processes,
and the next task on each board logs what it left as a failed cleanup (agentrc#464). It decides only at
the next start, after the runner's orphan cleanup, which runs after every post step (runner
v2.338.0 JobExtension.FinalizeJob). `complete` only marks its own job reached. Any doubt (an
unreadable or unsettled cgroup, no job id) refuses.

Once it proceeds, `start` sweeps what earlier jobs left: every top-level /tmp entry and ~/.cache that
the runner user owns, except what cleanup evidence still names. The evidence is every record in the
board lock dir, read as hil_lock reads it: holder records and takeover journals with their
predecessors (one a taker never finished names nothing), <lock>.<kind>-pending.json records, and the
`failed` events of <board>.cleanup.jsonl that no closing event names by their string id, read under
the log's mutex so a torn last line is a dead writer's and ignored; mutexes, *.cleared.jsonl and hidden
names (a replace's staging file, the host fence) are not evidence. An entry one of their absolute
paths falls in, or resolves above, is kept with the record naming it, so a session a cancelled job
left pending can still be ended from its receipt. A reference is followed through its symlinks,
kernel-style, and every entry on the way is kept; an entry is matched as listed and under where /tmp
or the home dir resolves, its own link unfollowed. Relative strings elsewhere (a holder's runDir)
name no /tmp entry. Any doubt (an unreadable, oversized, too deeply nested or half-rewritten record,
a line that is not a JSON object, a string no path can hold, a lock dir that is not root's 1777, a
log mutex held past LOG_WAIT, a symlink loop, an unexpected error resolving a path or listing /tmp,
a relative path where a receipt belongs), or a home dir that is not absolute, skips the sweep for
this job, which proceeds; a failed removal holds. Limit: no barrier, so nothing may publish a
reference into this runner's entries while it sweeps; a reference through a directory this user
cannot search is followed no further, its rest taken as written.

The marker is the runner user's own file, so each runner has its own: a guard against accidents in
trusted jobs, not a boundary.
An operator clears a hold on left processes by checking them and the boards, then ending them, and
any other hold by resolving the reason it names.
"""
import contextlib
import fcntl
import json
import os
import shutil
import stat
import sys
import time
from pathlib import Path

MARKER = Path.home() / '.hil-job-active'
CGROUP_ROOT = Path('/sys/fs/cgroup/system.slice')
PROC = Path('/proc')
DONE = ' done'
TMP = Path('/tmp')
CACHE = Path.home() / '.cache'
LOCK_DIR = Path('/tmp/tinyusb-hil-locks')   # hil_lock.BOARD_LOCK_DIR
LOCK_DIR_UID = 0
RECORD_MAX = 16 << 20                       # bytes read of one record
# hil_lock's names, pinned by the hook's tests
MUTEX = '.mutex'                            # never-replaced mutexes (PENDING_MUTEX, the cleanup log's)
IGNORED = (MUTEX, '.cleared.jsonl')         # PENDING_CLEARED: clears made after a reviewed recovery
CLEANUP_LOG = '.cleanup.jsonl'
HOLDER_RECORDS = ('.lock', '.takeover')
PENDING = '-pending.json'
CLOSING = ('restored', 'acknowledged')      # CLOSING_EVENTS
ACQUIRING, REWRITING, UNLOGGED = b'~', b'#', b'!'   # byte 0 of a holder record being written
LOG_WAIT = 5.0                              # s the cleanup log's mutex is waited for
RECEIPT_PATHS = ('lock', 'record', 'log', 'stateDir', 'aheadLock', 'foreign')  # path fields of a receipt dict


class Hold(Exception):
    advice = 'An operator resolves that reason; the next job starts once it is gone.'


class Survivors(Hold):
    advice = ('An operator checks the named processes and the boards, then ends those processes; the next job '
              'starts once none is left.')


def _raise(e):
    raise e


def job_id():
    parts = [os.environ.get(k, '') for k in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT', 'GITHUB_JOB')]
    if not all(parts):
        raise Hold('no GITHUB_RUN_ID/GITHUB_RUN_ATTEMPT/GITHUB_JOB to name this job')
    return '-'.join(parts)


def unit_pids(unit):
    """Every pid in the unit's cgroup and its child cgroups; unreadable is a Hold, never empty."""
    root = CGROUP_ROOT / f'{unit}.service'
    pids = set()
    try:
        for d, _, _ in os.walk(root, onerror=_raise):
            pids |= {int(p) for p in (Path(d) / 'cgroup.procs').read_text().split()}
    except (OSError, ValueError) as e:
        raise Hold(f'cannot read the {unit} cgroup: {e}')
    if not pids:
        raise Hold(f'the {unit} cgroup lists no process, not even this hook')
    return pids


def parent(pid):
    """ppid, or None once the process is gone. comm may hold spaces and ')': parse after the last ')'."""
    try:
        stat = (PROC / str(pid) / 'stat').read_text(errors='replace')
    except FileNotFoundError:
        return None
    return int(stat.rpartition(')')[2].split()[1])


def survivors(unit, rounds=5):
    """Pids in the unit's cgroup that are neither this hook, its ancestors nor its children. A
    candidate whose ancestry breaks off mid-walk counts unless it is gone itself; the listing is
    taken again until no pid joined it while looking, so a child forked by an exiting parent is seen."""
    me = os.getpid()
    mine = set()
    pid = me
    while pid and pid != 1:
        mine.add(pid)
        pid = parent(pid)
        if pid is None:
            raise Hold('an ancestor of this hook vanished while it looked')
    seen = unit_pids(unit)
    for _ in range(rounds):
        left = []
        for pid in sorted(seen - mine):
            p, chain = pid, set()
            while p and p not in (1, me) and p not in chain:
                chain.add(p)
                p = parent(p)
            if p == me:                                  # the hook's own child
                continue
            if p is None and parent(pid) is None:        # the candidate itself exited
                continue
            left.append(pid)
        now = unit_pids(unit)
        if now <= seen:
            return left
        seen |= now
    raise Hold(f'the {unit} cgroup kept gaining processes while it was scanned')


def describe(pids):
    out = []
    for pid in pids:
        try:
            cmd = (PROC / str(pid) / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace').strip()
        except OSError:
            cmd = '?'
        out.append(f'{pid} {cmd}')
    return '; '.join(out)


def held():
    try:
        return MARKER.read_text().strip()
    except FileNotFoundError:
        return None


class SkipSweep(Exception):
    pass


def _read_record(dfd, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    except OSError as e:
        raise SkipSweep(f'{name}: {e.strerror}')
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SkipSweep(f'{name}: not a regular file')
        with os.fdopen(os.dup(fd), 'rb') as f:
            data = f.read(RECORD_MAX + 1)
    except OSError as e:
        raise SkipSweep(f'{name}: {e.strerror}')
    finally:
        os.close(fd)
    if len(data) > RECORD_MAX:
        raise SkipSweep(f'{name}: over {RECORD_MAX} bytes')
    return data


def _decode(name, text):
    try:
        return json.loads(text)
    except (ValueError, RecursionError):        # RecursionError: nested past what the decoder reads
        raise SkipSweep(f'{name}: not JSON')


def _object(name, data):
    rec = _decode(name, data)
    if not isinstance(rec, dict):
        raise SkipSweep(f'{name}: not a JSON object')
    return rec


def _holder(name, data):
    """A holder record or journal predecessor as hil_lock._parse reads it; None for an empty one or one a taker
    never finished."""
    if not data.strip() or data[:1] == ACQUIRING:
        return None
    if data[:1] in (REWRITING, UNLOGGED):
        raise SkipSweep(f'{name}: a record being rewritten')
    return _object(name, data)


def _pending(name, data):
    """A <lock>.<kind>-pending.json record, which must read as hil_lock._sessions_ok accepts it."""
    rec = _object(name, data)
    sessions = rec.get('sessions')
    if not (isinstance(sessions, list) and all(isinstance(e, dict) and isinstance(e.get('receipt'), (str, dict))
                                               for e in sessions)):
        raise SkipSweep(f'{name}: sessions not a list of receipts')
    return rec


@contextlib.contextmanager
def _log_mutex(dfd, name):
    """The cleanup log's mutex (hil_lock._log_locked), so a torn last line is a dead writer's, as hil_lock reads it."""
    try:
        fd = os.open(name + MUTEX, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    except OSError as e:                       # every append creates it first: a log without it is doubt
        raise SkipSweep(f'{name}{MUTEX}: {e.strerror}')
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SkipSweep(f'{name}{MUTEX}: not a regular file')
        deadline = time.monotonic() + LOG_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SkipSweep(f'{name}{MUTEX} held past {LOG_WAIT} s')
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _open_failures(name, data):
    """The open `failed` events of a cleanup log, as hil_lock.open_cleanup_failures: whole lines only, a failure
    open unless a closing event names its string id. A line that is not a JSON object is doubt."""
    events = [_decode(name, line) for line in data[:data.rfind(b'\n') + 1].splitlines() if line.strip()]
    if not all(isinstance(e, dict) for e in events):
        raise SkipSweep(f'{name}: a line is not a JSON object')
    closed = {e['failure'] for e in events if e.get('event') in CLOSING and isinstance(e.get('failure'), str)}
    return [e for e in events if e.get('event') == 'failed'
            and not (isinstance(e.get('id'), str) and e['id'] in closed)]


def _check_receipt(name, receipt):
    """Doubt when a receipt (a path, or a tracked receipt's paths) names a relative path."""
    if isinstance(receipt, str):
        paths = [receipt]
    elif isinstance(receipt, dict):
        files = receipt.get('files', [])
        if not isinstance(files, list):
            raise SkipSweep(f'{name}: a receipt\'s files not a list')
        paths = [receipt.get(k) for k in RECEIPT_PATHS] + files
    else:
        return
    for p in paths:
        if isinstance(p, str) and not os.path.isabs(p):
            raise SkipSweep(f'{name}: relative receipt path {p!r}')


def _paths(name, value, failure=False):
    """Every absolute path string in a decoded record, a journal's predecessors included. A relative path where a
    receipt belongs, or a predecessor that does not read, is doubt."""
    if isinstance(value, dict):
        for key in ('sessions', 'receipts', 'retained'):
            items = value.get(key)                  # a failure's own null falls back to its task's (hil_lock._evidence)
            if key in value and not isinstance(items, list) and not (failure and key != 'sessions' and items is None):
                raise SkipSweep(f'{name}: {key} not a list')
            for item in items or ():
                _check_receipt(name, item.get('receipt') if key == 'sessions' and isinstance(item, dict) else item)
        for key, v in value.items():
            if key == 'predecessor' and isinstance(v, str):
                try:
                    data = v.encode()
                except UnicodeEncodeError:          # a lone surrogate
                    raise SkipSweep(f'{name} predecessor: not encodable')
                v = _holder(f'{name} predecessor', data)
            yield from _paths(name, v)
    elif isinstance(value, list):
        for v in value:
            yield from _paths(name, v)
    elif isinstance(value, str) and value[:1] == '/':
        yield value


def evidence():
    """{absolute path: record naming it} from every record in the lock dir; SkipSweep on any doubt."""
    try:
        dfd = os.open(LOCK_DIR, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        raise SkipSweep(f'lock dir {LOCK_DIR}: {e.strerror}')
    named = {}
    try:
        st = os.fstat(dfd)
        if st.st_uid != LOCK_DIR_UID or stat.S_IMODE(st.st_mode) != 0o1777:
            raise SkipSweep(f'lock dir {LOCK_DIR} is not a 1777 directory of uid {LOCK_DIR_UID}')
        for name in sorted(os.listdir(dfd)):
            # hidden: a _replace_file staging file, the host fence; hil_lock names no record of a board so
            if name.startswith('.') or name.endswith(IGNORED):
                continue
            if name.endswith(CLEANUP_LOG):
                with _log_mutex(dfd, name):
                    records = _open_failures(name, _read_record(dfd, name))
            else:
                data = _read_record(dfd, name)
                read = _holder if name.endswith(HOLDER_RECORDS) else _pending if name.endswith(PENDING) else _object
                records = [read(name, data)]
            try:
                for rec in records:
                    for p in _paths(name, rec, failure=name.endswith(CLEANUP_LOG)):
                        named.setdefault(p, name)
            except RecursionError:
                raise SkipSweep(f'{name}: nested too deep')
    except OSError as e:
        raise SkipSweep(f'lock dir {LOCK_DIR}: {e.strerror}')
    finally:
        os.close(dfd)
    return named


def _reached(path):
    """(every path resolving `path` passes, each link's own location included, as the kernel walks it, `..` after
    a link from its target; where it ends). The walk stops at a component that does not exist or this user cannot
    search, then ends at the rest as written. SkipSweep for a link loop or any other error."""
    # up front: a walk that stops at a missing component never hands lstat the rest
    if '\0' in path:
        raise SkipSweep(f'{path!r}: embedded null character in path')
    try:
        os.fsencode(path)                             # as lstat encodes it: surrogateescape bytes pass
    except UnicodeEncodeError as e:
        raise SkipSweep(f'{path!r}: {e}')
    reached, cur, todo, links = [], '/', path.split('/')[1:], 0
    while todo:
        part = todo.pop(0)
        if part in ('', '.'):
            continue
        nxt = os.path.dirname(cur) if part == '..' else os.path.join(cur, part)
        reached.append(nxt)
        try:
            st = os.lstat(nxt)
            target = os.readlink(nxt) if stat.S_ISLNK(st.st_mode) else None
        except (FileNotFoundError, NotADirectoryError, PermissionError):
            return reached, os.path.join(nxt, *todo)
        except OSError as e:
            raise SkipSweep(f'{path!r}: {nxt}: {e.strerror}')
        if target is None:
            cur = nxt
            continue
        links += 1
        if links > 40:                                # the kernel's MAXSYMLINKS
            raise SkipSweep(f'{path!r}: a symlink loop')
        cur = '/' if target.startswith('/') else cur
        todo = target.split('/') + todo
    return reached, cur


def candidates():
    """[(path, lstat)] of the top-level /tmp entries and ~/.cache that this user owns."""
    me = os.geteuid()
    found = []
    try:
        for path in [TMP / n for n in sorted(os.listdir(TMP))] + [CACHE]:
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                continue
            if st.st_uid == me:
                found.append((str(path), st))
    except OSError as e:
        raise SkipSweep(f'{TMP}: {e.strerror}')
    return found


def _naming(path, inside, above):
    return (inside.get(path) or next((n for r, n in inside.items() if r.startswith(path + '/')), None)
            or next((n for e, n in above.items() if path.startswith(e)), None))


def sweep():
    """Remove this user's top-level /tmp entries and ~/.cache that no cleanup evidence names (module docstring)."""
    try:
        if not CACHE.is_absolute():                   # evidence is absolute; a relative HOME depends on cwd
            raise SkipSweep(f'home {str(CACHE.parent)!r} is not absolute')
        found = candidates()
        if not found:
            return
        inside, above = {}, {}                        # reached paths, and the ends a reference resolves to
        for ref, name in evidence().items():
            reached, end = _reached(ref)
            for r in reached:
                inside.setdefault(r, name)
            for e in (os.path.normpath(ref), end):
                above.setdefault(e.rstrip('/') + '/', name)
        # where /tmp and the home dir resolve: references are matched there too, the entry's own link left unfollowed
        real = {str(d): _reached(str(d))[1] for d in (TMP, CACHE.parent)}
    except SkipSweep as e:
        print(f'HIL farm: /tmp sweep skipped: {e}; this job proceeds', file=sys.stderr)
        return
    for path, st in found:
        head, entry = os.path.split(path)
        # a reference, or a link on its way, is the entry or inside it; or one resolves to above it, as /tmp is
        why = _naming(path, inside, above) or _naming(os.path.join(real[head], entry), inside, above)
        if why:
            print(f'HIL farm: kept {path}: {LOCK_DIR / why} names it', file=sys.stderr)
            continue
        try:
            now = os.lstat(path)
        except FileNotFoundError:
            continue
        if not os.path.samestat(now, st) or stat.S_IFMT(now.st_mode) != stat.S_IFMT(st.st_mode):
            continue                                # replaced since it was listed: not the entry judged
        if stat.S_ISDIR(now.st_mode):
            shutil.rmtree(path)
        else:
            os.unlink(path)


def start(unit):
    prev = held()
    left = survivors(unit)
    if left:
        raise Survivors(f'processes left from an earlier job: {describe(left)}')
    me = job_id()
    if prev is not None and not prev.endswith(DONE):
        print(f'HIL farm: job {prev} never reached its completed hook; nothing of it runs, so this job proceeds '
              "(the next task on each of its boards logs what it left: hil_lock.py status)", file=sys.stderr)
    MARKER.write_text(me + '\n')
    sweep()


def complete(_unit):        # the unit only keeps main's dispatch uniform
    me = job_id()
    if held() == me:        # a refused job never wrote its id, so it leaves another job's hold alone
        MARKER.write_text(me + DONE + '\n')


def main(argv):
    if len(argv) != 2 or argv[0] not in ('start', 'complete'):
        print('usage: job_hook.py start|complete UNIT', file=sys.stderr)
        return 2
    try:
        (start if argv[0] == 'start' else complete)(argv[1])
    except (Hold, OSError) as e:
        print(f'HIL farm held: {e}. {getattr(e, "advice", Hold.advice)}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
