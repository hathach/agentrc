#!/usr/bin/env python3
"""Trim old remote HIL attempts: drop their firmware and staged inputs, keep their records, reports and logs.
Run daily as the admin by hil-trim-runs.timer (setup.sh, on a host whose file sets trim_runs).

  trim_runs.py ROOT             list what would go
  trim_runs.py ROOT --delete    trim

An attempt is ROOT/<project>/<id> with its token and its lease ROOT/<project>/<id>.lease (agentrc's hil_remote_core);
anything else under ROOT is left alone. One is trimmed when it was created at least 30 days ago, which its token file
shows, and holds no newer file. A staged file keeps its older source mtime, so staging alone does not renew it.

In INPUTS, the trees an attempt was staged with, every file goes but KEEP's; elsewhere only FIRMWARE goes (a flash
readback is a .bin), so an unknown file outside those trees stays. The attempt's dir, token, lease and .attempt stay:
its id is still used, and its status and logs can still be collected.

Skipped as in use: a lease or driver lock someone holds, an attempt a process names in its arguments (the holder of an
open manual session does) or works in, as far as this user can see: another user's cwd is hidden. The lease is held
through the trim, and an attempt never launched gets its launch claim first, so no client can launch it afterwards.

Exit 0, or 1 when an attempt could not be read or trimmed (the others still are), or when a process could not be ruled
out. A missing ROOT is nothing to do.
"""
import argparse
import contextlib
import fcntl
import os
import re
import stat
import sys
import time
from pathlib import Path

DAYS = 30
TOKEN, RECORDS = '.hil-remote-run', '.attempt'   # hil_remote_core's TOKEN_FILE and RECORDS
INPUTS = {'agentrc', '.agentrc', '.claude', 'bundles', 'driver', 'hosted', 'src', 'test'}
KEEP = ('.err', '.json', '.jsonl', '.log', '.md', '.out')
FIRMWARE = ('.a', '.bin', '.bundle', '.elf', '.hex', '.map', '.o', '.pyc', '.uf2')
PROC, MOUNTS = Path('/proc'), Path('/proc/self/mountinfo')
# same-user processes whose cwd the kernel hides and that never work in an attempt
HIDDEN_CWD = {'(sd-pam)', 'ssh-agent', 'sshd', 'sshd-session', 'systemd'}


class Skip(Exception):
    """This attempt is not to be trimmed now."""


class Recent(Skip):
    pass


class CannotTell(Exception):
    """A live process may be using any attempt."""


def goes(rel, st):
    """Whether the entry at rel (a path in the attempt) is dropped."""
    top = rel.split('/')[0]
    if top == RECORDS:
        return False
    if stat.S_ISLNK(st.st_mode):
        return top in INPUTS
    if not stat.S_ISREG(st.st_mode):
        return False
    return not rel.endswith(KEEP) if top in INPUTS and '/' in rel else rel.endswith(FIRMWARE)


def raising(e):
    raise e


def entries(at, topdown=True):
    """(rel, name, its directory's fd, lstat) of every entry below the directory open at `at`, following no link; an
    unreadable one raises."""
    for path, dirs, files, fd in os.fwalk('.', topdown, raising, follow_symlinks=False, dir_fd=at):
        for name in dirs + files:
            yield os.path.normpath(f'{path}/{name}'), name, fd, os.stat(name, dir_fd=fd, follow_symlinks=False)


def opened(name, held, at=None, flags=os.O_DIRECTORY):
    """The fd, added to held, of name (in the directory open at `at`), itself no link."""
    held.append(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | flags, dir_fd=at))
    return held[-1]


def lock(name, held, at=None):
    """Hold the regular file name exclusively, its fd added to held; Skip when another holds it."""
    fd = opened(name, held, at, os.O_NONBLOCK)   # never waits on a FIFO
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise Skip(f'{os.path.basename(name)} is no regular file')
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Skip(f'{os.path.basename(name)} is held')
    if not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=at, follow_symlinks=False)):
        raise Skip(f'{os.path.basename(name)} is not the lock at its path')


def mounts_in(d):
    points = (re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), ln.split()[4])
              for ln in MOUNTS.read_text(errors='surrogateescape').splitlines())
    return [p for p in points if p == str(d) or p.startswith(f'{d}/')]


def users(d):
    """The processes that name d or a path in it in an argument, or work there. CannotTell when one of this user's
    cannot be read."""
    named = re.compile(re.escape(os.fsencode(d)) + rb'(?![A-Za-z0-9_.-])')
    found = []
    for p in PROC.iterdir():
        if not p.name.isdigit() or int(p.name) == os.getpid():
            continue
        try:
            comm = (p / 'comm').read_text(errors='replace').strip()
            uid = int(re.search(r'^Uid:\s+(\d+)', (p / 'status').read_text(errors='replace'), re.M)[1])
            argv = (p / 'cmdline').read_bytes()
            uses = named.search(argv)
            try:
                uses = uses or named.search(os.fsencode(os.readlink(p / 'cwd')))
            except PermissionError as e:
                if uid == os.getuid() and comm == 'sudo':
                    # what it runs may work anywhere, unseen, but for the systemctl that starts this unit by hand
                    uses = not re.match(rb'sudo\0(-[^\0]*\0)*systemctl\0', argv)
                elif uid == os.getuid() and comm not in HIDDEN_CWD:
                    raise CannotTell(f'process {p.name} ({comm}) hides where it works: {e}')
        except (FileNotFoundError, ProcessLookupError):
            continue   # it ended
        if uses:
            found.append(f'{p.name} ({comm})')
    return found


def still_at(d, at):
    """Whether the path d is still the directory open at `at`."""
    try:
        return os.path.samestat(os.fstat(at), os.stat(d, follow_symlinks=False))
    except FileNotFoundError:
        return False


def claim(records, newest):
    """Make an attempt that was never launched unlaunchable: hil_remote_core's launch refuses a claimed one. The claim
    takes the attempt's age, so a trim that fails half way is tried again tomorrow."""
    with contextlib.suppress(FileExistsError):
        fd = os.open('launch.claim', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=records)
        try:
            os.utime(fd, ns=(newest, newest))
        finally:
            os.close(fd)


def drop(at):
    """Remove what goes and every directory left empty, .attempt aside."""
    for rel, name, fd, st in entries(at, topdown=False):
        if stat.S_ISDIR(st.st_mode):
            if rel.split('/')[0] != RECORDS:
                with contextlib.suppress(OSError):   # not empty
                    os.rmdir(name, dir_fd=fd)
        elif goes(rel, st):
            os.unlink(name, dir_fd=fd)


def trim(d, delete, now):
    """The files and bytes that go from the attempt d, or went with delete; Skip when it is not one to trim. Files
    are checked and dropped in the directory opened first; its mounts and users are looked up by path, so that must
    still name it after both."""
    held, oldest = [], (now - DAYS * 86400) * 10**9
    try:
        at = opened(d, held)
        token = os.stat(TOKEN, dir_fd=at, follow_symlinks=False)
        if not stat.S_ISREG(token.st_mode):
            raise Skip(f'{TOKEN} is no regular file')
        if token.st_mtime_ns > oldest:
            raise Recent   # before the lease, which a client may want, and the walk
        lock(f'{d}.lease', held)
        records = opened(RECORDS, held, at)
        with contextlib.suppress(FileNotFoundError):
            lock('driver.lock', held, records)
        found = [(rel, st) for rel, _, _, st in entries(at)]
        newest = max(st.st_mtime_ns for _, st in found if stat.S_ISREG(st.st_mode))   # the token at least
        if newest > oldest:
            raise Recent
        going = [st for rel, st in found if goes(rel, st)]
        if not going:
            return 0, 0
        if mounts := mounts_in(d):
            raise Skip(f'{mounts[0]} is mounted')
        if using := users(d):
            raise Skip(f'in use by {", ".join(using)}')
        if not still_at(d, at):
            raise Skip('moved while it was checked')
        if delete:
            claim(records, newest)
            drop(at)
        return len(going), sum(st.st_blocks * 512 // st.st_nlink for st in going)
    finally:
        for fd in held:
            os.close(fd)


def attempts(project):
    """Its attempts: a directory with a token and, beside it, its lease."""
    names = set(os.listdir(project))   # raises, unlike a glob, when it cannot be read
    for name in sorted(names):
        d = project / name
        if f'{name}.lease' in names and d.is_dir() and not d.is_symlink() and os.path.lexists(d / TOKEN):
            yield d


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('root', type=Path, metavar='ROOT')
    ap.add_argument('--delete', action='store_true')
    a = ap.parse_args(argv)
    if not a.root.is_dir():
        print(f'{a.root} is not there: nothing to trim')
        return 0
    root, now = a.root.resolve(), time.time()
    trimmed = size = recent = unclear = failed = 0

    def failure(what, e):
        nonlocal failed
        failed += 1
        print(f'FAIL  {what.relative_to(root)}: {e}', file=sys.stderr)

    try:
        for project in sorted(p for p in root.iterdir() if p.is_dir() and not p.is_symlink()):
            try:
                found = list(attempts(project))
            except OSError as e:
                failure(project, e)
                continue
            for d in found:
                try:
                    files, freed = trim(d, a.delete, now)
                except Recent:
                    recent += 1
                except Skip as e:
                    unclear += 1
                    print(f'skip  {d.relative_to(root)}: {e}')
                except OSError as e:
                    failure(d, e)
                else:
                    if files:
                        print(f'{"trim" if a.delete else "would trim"}  {d.relative_to(root)}: {files} files, '
                              f'{freed / 2**20:.1f} MB')
                        trimmed, size = trimmed + 1, size + freed
    except CannotTell as e:
        failure(d, f'{e}; nothing more trimmed')
    print(f'{"trimmed" if a.delete else "would trim"} {trimmed} attempts, {size / 2**30:.2f} GB; skipped '
          f'{recent} recent, {unclear} in use or unclear; {failed} failed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
