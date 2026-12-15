#!/usr/bin/env python3
"""Firmware a pull request from a fork built, taken as data on the rig (`hil` skill, Fork pull requests). The rig's
programs come from the default branch; a downloaded artifact supplies only the files the caller names.

admit_files(src, dest, files) copies each {relative path: sha256, or None when nothing records one} from the artifact
dir `src` to the same path under `dest` and returns {path: sha256} of what it wrote. The caller's list is the
allowlist: anything else in `src` is never opened. check_flash_args(directory) refuses an admitted ESP-IDF flash_args
that would give esptool more than the image layout. Both raise Refused, a ValueError.
"""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import os
import re
import stat
import sys
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ('skills/hil/scripts/hil_load.py', 'skills/hil/scripts/hil_process.py',
         'skills/hil/scripts/pyocd/run_pyocd.py', 'skills/hil/scripts/pyocd/user_script.py',
         'skills/hil/scripts/hil_openocd_esp.py', 'skills/hil/scripts/usb_observe.py',
         'skills/hil/scripts/openocd_esp_route.py', 'skills/hil/scripts/hil_flash.py',
         'skills/target-debug/scripts/esp_session.py', 'skills/hil/scripts/esptool_session.py',
         'skills/hil/scripts/hil_openocd_esp_receipt.py', 'skills/hil/scripts/hil_lock.py')
MAX_FILE = 64 << 20    # bytes: an ELF with debug info is the largest, a few MiB
MAX_TOTAL = 512 << 20
PART = re.compile(r'[A-Za-z0-9_.][A-Za-z0-9._-]*')   # no leading dash: a name may end up in a tool's argv
FLASH_OPTIONS = ('flash_mode', 'flash_freq', 'flash_size')


def _hil_load():
    """hil_load.py from beside this file, the process's one `agentrc_hil_load`."""
    spec = importlib.util.spec_from_file_location('agentrc_hil_load', os.path.join(HERE, 'hil_load.py'))
    if spec.name not in sys.modules:
        if not os.path.isfile(spec.origin):
            raise ImportError(f'{spec.origin} is missing')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules.setdefault(spec.name, mod)
    return sys.modules[spec.name].load(spec.name, spec.origin)


hil_load = _hil_load()
hil_load.require(__file__, FILES)
hil_flash = hil_load.load_file('skills/hil/scripts/hil_flash.py')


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


def check_flash_args(directory) -> None:
    """Refused unless `directory`/flash_args is FLASH_OPTIONS, each at most once with a plain value, then
    "<offset> <file>" pairs of files present under `directory`."""
    try:
        text = ' '.join((Path(directory) / 'flash_args').read_text().split())
        options, pairs = hil_flash.flash_args_tokens(text)
    except (OSError, ValueError) as e:
        raise Refused(f'flash_args: {e}') from None
    seen = set()
    for token, value in options:
        name, eq, joined = token.removeprefix('--').partition('=')
        name, value = name.replace('-', '_'), joined if eq else value
        if not token.startswith('--') or name not in FLASH_OPTIONS or name in seen:
            raise Refused(f'flash_args: option {token!r}: want each of {", ".join(FLASH_OPTIONS)} at most once')
        if not re.fullmatch(r'[A-Za-z0-9]+', value or ''):
            raise Refused(f'flash_args: {name} {value!r}')
        seen.add(name)
    if not pairs:
        raise Refused('flash_args: want "<offset> <file>" pairs after the options')
    for offset, rel in pairs:
        if not re.fullmatch(r'0x[0-9a-fA-F]{1,8}|[0-9]{1,10}', offset):
            raise Refused(f'flash_args: offset {offset!r}')
        if not safe_path(rel) or not (Path(directory) / rel).is_file():
            raise Refused(f'flash_args: {rel!r} is no admitted file')
