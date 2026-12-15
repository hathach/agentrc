#!/usr/bin/env python3
"""Firmware a pull request from a fork built, taken as data on the rig (`hil` skill, Fork pull requests). The rig's
programs come from the default branch; a downloaded artifact supplies only the files the caller names.

admit_files(src, dest, files) copies each {relative path: sha256, or None when nothing records one} from the artifact
dir `src` to the same path under `dest` and returns {path: sha256} of what it wrote. The caller's list is the
allowlist: anything else in `src` is never opened. It raises Refused, a ValueError.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
from pathlib import Path

FILES = ()   # loads nothing by path
MAX_FILE = 64 << 20    # bytes: an ELF with debug info is the largest, a few MiB
MAX_TOTAL = 512 << 20
PART = re.compile(r'[A-Za-z0-9_.][A-Za-z0-9._-]*')   # no leading dash: a name may end up in a tool's argv


class Refused(ValueError):
    pass


def safe_path(rel) -> bool:
    """Whether `rel` is a plain relative path: every part PART, none of them `.` or `..`."""
    return isinstance(rel, str) and all(PART.fullmatch(p) and p not in ('.', '..') for p in rel.split('/'))


def read_file(src, rel, max_file=MAX_FILE) -> bytes:
    """The bytes of the regular file `rel` under the dir `src`, opened through no link (`src` itself included) and
    checked on the open file; Refused otherwise."""
    if not safe_path(rel):
        raise Refused(f'{rel!r}: not a plain relative path')
    *dirs, name = rel.split('/')
    fd = None
    try:
        fd = os.open(src, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        for part in dirs:
            parent, fd = fd, os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(parent)
        # non-blocking: a FIFO's open would wait for its writer
        parent, fd = fd, os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        os.close(parent)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f'{rel}: not a regular file')
        with open(fd, 'rb', closefd=False) as f:
            data = f.read(max_file + 1)
    except OSError as e:
        why = 'reached through a link or no directory' if e.errno in (errno.ELOOP, errno.ENOTDIR) else e.strerror
        raise Refused(f'{rel}: {why or e}') from None
    finally:
        if fd is not None:
            os.close(fd)
    if len(data) > max_file:
        raise Refused(f'{rel}: over the {max_file} bytes limit')
    return data


def admit_files(src, dest, files, *, max_file=MAX_FILE, max_total=MAX_TOTAL) -> dict:
    """See the module docstring. `dest` must hold none of them yet; a refusal may leave it partly filled."""
    out, total = {}, 0
    for rel, want in files.items():
        data = read_file(src, rel, max_file)
        total += len(data)
        if total > max_total:
            raise Refused(f'{rel}: the files pass the {max_total} bytes total limit')
        out[rel] = hashlib.sha256(data).hexdigest()
        if want is not None and want != out[rel]:
            raise Refused(f'{rel}: does not hash as recorded')
        target = Path(dest) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, 'xb') as f:   # the bytes hashed, never a second read
            f.write(data)
    return out
