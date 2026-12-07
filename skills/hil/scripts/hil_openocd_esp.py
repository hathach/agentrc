#!/usr/bin/env python3
"""The `openocd_esp` flasher (`hil` skill, Flashers): an Espressif chip's built-in
USB-Serial/JTAG (USJ), or an FTDI JTAG adapter wired to its pads, driven by openocd-esp32.
Linux only, stdlib only.

A flasher is {"name": "openocd_esp", "uid": "<USJ serial>", "args": "-f board/<chip>-builtin.cfg"},
or args "-f interface/esp_usb_jtag.cfg -f target/<chip>.cfg"; an FTDI route is
{"name": "openocd_esp", "uid": "<FTDI serial>", "args": "-f <one of FTDI_BOARDS>"}, selected by
its bus-port and serial as a USJ is below. Any other args, a `vid_pid` or an openocd that is not
the verified openocd-esp32 build is refused before anything runs.

Selection: the USJ's bus-port is resolved from sysfs by its serial, exactly one match, and
passed as `adapter usb location` before `adapter serial`, both before init. esp_usb_jtag_init
opens through jtag_libusb_open, which skips a device outside the location before libusb_open
but compares the serial only after opening (libusb_helper.c:272-286), so the serial alone
would open every 303a:1001 ahead of the board's in libusb order. esp_usb_jtag_revive_device
(esp_usb_jtag.c:313-350, on a transfer error) finds the device again through
jtag_libusb_find_device, which opens every 303a:1001 to read its serial and ignores the location
(libusb_helper.c:500-540). Every open is behind the cfg's VID/PID match, so no device of any
other id is ever opened, and usbtest, whose testusb ioctl is the wedge a convoy starts from,
never binds 303a:1001, so both routes are convoy-safe (hil_flash.convoy_safe). A 303a:1001
whose serial cannot be read is not ruled out,
since it may hold the board's serial, unless it has no serial at all and a product that
is not the USJ's (USJ_PRODUCT): an app on Espressif's default ids, which no serial compare can
match. openocd-esp32 source citations are at tag v0.12.0-esp32-20260703.

Session: one openocd server per operation, started with `noinit` in its own session (the
terminal's SIGINT never reaches it) and driven over a Tcl port that must first answer this
session's token (target-debug's esp_session.py Tcl). A command fails when it answers an error
or when its own log lines show a target event hook that failed (`Execution of event <name>
failed:`, such as reset-assert-post during a reset): target_handle_event logs the hook's
error and does not propagate it (target.c), so the command still answers success. Its pid,
start time, argv, port, token and log are written to <dir>/receipt.json, in esp_session.py's
receipt format, before an interrupt can be acted on. It is never signalled or killed. The
reviewed end is `reset run`, then `shutdown` and its exit confirmed within CLEANUP_TIMEOUT;
it follows success and a command that failed and returned. An init that failed, a command
still outstanding (timed out, interrupted, its connection lost or answered by a foreign
server) or a reset run that failed gets no reset and no shutdown: the operation's cleanup is
`pending` and its receipt names the server left running, for the caller's cleanup log. A
server that exited on its own leaves cleanup `unknown` (`done` when it exited before init was
asked, so no adapter was opened). There is no bare init/shutdown: examining a running app
built with the end-of-stack watchpoint panics it, and only the reset run brings it back.

The session holds an exclusive flock on <dir>/receipt.json.lock, a file never replaced, from
before the spawn until its operation is built; the openocd child never inherits it. The
receipt is replaced atomically and also records `init` (sent, ok, failed) and `submitted`,
the sequence number of the last command sent, persisted before it is sent; every command sets
the server's Tcl global `hil_done` to its number once it has run. `end` (below) ends a pending
session from its receipt:

  hil_openocd_esp.py end --receipt <dir>/receipt.json [--timeout S]
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import glob
import hashlib
import importlib.util
import json
import os
import pwd
import re
import shlex
import secrets
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ('skills/hil/scripts/hil_load.py', 'skills/hil/scripts/usb_observe.py', 'skills/hil/scripts/hil_process.py',
         'skills/hil/scripts/hil_flash.py', 'skills/hil/scripts/pyocd/run_pyocd.py',
         'skills/hil/scripts/pyocd/user_script.py', 'skills/target-debug/scripts/esp_session.py',
         'skills/hil/scripts/esptool_session.py', 'skills/hil/scripts/hil_openocd_esp_receipt.py',
         'skills/hil/scripts/hil_lock.py')
ESPTOOL_SESSION = os.path.join(HERE, 'esptool_session.py')   # read_security's child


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
usb_observe = hil_load.load_file('skills/hil/scripts/usb_observe.py')
hil_process = hil_load.load_file('skills/hil/scripts/hil_process.py')
hil_flash = hil_load.load_file('skills/hil/scripts/hil_flash.py')
# Tcl token check, receipts and process identity
esp_session = hil_load.load_file('skills/target-debug/scripts/esp_session.py')
receipt_state = hil_load.load_file('skills/hil/scripts/hil_openocd_esp_receipt.py')
session_state, session_observation, _int = receipt_state.session_state, receipt_state.session_observation, receipt_state._int
receipt_kind, describe = receipt_state.receipt_kind, receipt_state.describe
hil_lock = hil_load.load_file('skills/hil/scripts/hil_lock.py')

# The build whose program_esp, flash write_image/read_bank, esp_usb_jtag and shutdown paths were
# read; another build is refused until its source is checked again. The pin also covers the `esp`
# subcommands the writes use (compression, encrypt_binary, flash_stub_clock_boost,
# verify_bank_hash): C commands of this build, which `info commands` does not list.
VERIFIED_OPENOCD = 'v0.12.0-esp32-20260703'
OPENOCD_ENV = 'HIL_OPENOCD_ESP'
USJ_VID_PID = ('303a', '1001')       # interface/esp_usb_jtag.cfg's `adapter usb vid_pid`
# The ROM's product string of every chip's USB-Serial/JTAG, which always reports its MAC as a serial;
# an app reusing Espressif's default 303a:1001 (TinyUSB's, Arduino's) reports its own product.
USJ_PRODUCT = 'USB JTAG/serial debug unit'
# The FTDI JTAG routes: board cfg -> (chip, the interface cfg it sources, that cfg's lines at
# VERIFIED_OPENOCD, comments dropped): channel 0, its pin layout and speed, no selector and no command.
# mpsse.c:162-183 libusb_opens every FTDI of these ids before comparing location and serial, so another
# adapter is opened, never claimed; the location still pins which one is used.
_FTDI_COMMON = ('adapter driver ftdi', 'adapter usb vid_pid 0x0403 0x6010 0x0403 0x6014', 'ftdi channel 0')
FTDI_BOARDS = {
    'board/esp32s3-ftdi.cfg': ('esp32s3', 'interface/ftdi/esp_ftdi.cfg', (
        *_FTDI_COMMON, 'ftdi layout_init 0x0008 0xf00b', 'ftdi layout_signal LED -data 0x1000',
        'ftdi layout_signal LED2 -data 0x2000', 'ftdi layout_signal LED3 -data 0x4000',
        'ftdi layout_signal LED4 -data 0x8000', 'transport select jtag', 'adapter speed 20000')),
    'board/esp32s2-kaluga-1.cfg': ('esp32s2', 'interface/ftdi/esp32s2_kaluga_v1.cfg', (
        *_FTDI_COMMON, 'ftdi layout_init 0x0008 0x180b', 'ftdi layout_signal LED -ndata 0x0800',
        'ftdi layout_signal LED2 -ndata 0x1000', 'transport select jtag', 'adapter speed 20000')),
}
FTDI_VID_PIDS = (('0403', '6010'), ('0403', '6014'))     # those interface cfgs' `adapter usb vid_pid`
FTDI_IDS_TEXT = ', '.join(':'.join(i) for i in FTDI_VID_PIDS)

CLEANUP_TIMEOUT = 30                 # seconds for the reviewed end: reset run, shutdown, exit
# seconds from the call to resolving the USJ and starting the server. An empirical workaround, not a
# silicon rule: on the htpc P4 rev v1.0 a session whose init came within ms of another tool's hard reset
# failed every reset-assert-post hook, one ~150 ms or more later passed (#160). The P4 TRM, errata and
# datasheets give no post-reset debug window; the TRM says only that SRST does not reset the USJ
# controller itself (book 4889, v1.3 TRM §49.3.3 p2467), not that the USJ survives every hard reset.
BOOT_SETTLE = 1.0

_PATH_RE = re.compile(r'/[A-Za-z0-9_./+-]*')    # a path that reaches a Tcl command unquoted
_CHIP = r'esp32[a-z0-9]*'


def refusal(*, retains_lock=False) -> str:
    """Why an openocd_esp session, or board access preparing one (read_security, a consumer's own
    esptool session), is refused in this process ('' when admitted): a caller that does not
    declare `retains_lock=True`, that it holds the board lock through each operation and logs a
    session left pending in the board's cleanup log (end_failed's `retained`). Deny by default:
    anything but True refuses."""
    if retains_lock is not True:
        return ('openocd_esp is refused to a caller that does not declare retains_lock=True: a session it leaves '
                "running must be logged in the board's cleanup log by its lock's holder, which this caller has "
                'not undertaken')
    return ''


def _admit_session(retains_lock):
    if why := refusal(retains_lock=retains_lock):
        raise RuntimeError(why)


# A per-serial record of what an openocd_esp operation left not proven ended (#214): a session the
# reviewed `end` has not ended, or read_security's esptool child whose recheck is not `done`. Every
# board access here refuses while one is listed, whatever process, run dir or project asks. A
# session is listed before its server is spawned (Session.start), so even a SIGKILL leaves it listed.
PENDING_KIND = 'openocd-esp'
_LEGACY_PORT = 'jtag-port_'


def pending(serial: str):
    """hil_lock.PendingSessions of the probe with `serial`: usj-<serial>.openocd-esp-pending.json in
    BOARD_LOCK_DIR for a USJ (its MAC, hil_flash.USJ_SERIAL; ':' written '_', which a lock name
    cannot hold), jtag-<serial>.openocd-esp-pending.json for an FTDI JTAG adapter, and one
    ftdi-serialless record, a name no serial gives, for every port uid: `port:any` and
    `port:<bus-port>` can name the same serial-less adapter, so neither may miss what the other
    left. A serial whose record would be an earlier version's port record (_legacy_records) is
    ValueError: a port uid's access moves that record's entries away."""
    if not isinstance(serial, str) or not hil_flash.UID_RE.fullmatch(serial):
        raise ValueError(f'probe serial {serial!r}: want letters, digits and _ . : + -')
    if is_port_uid(serial):
        return hil_lock.PendingSessions('ftdi-serialless', PENDING_KIND)
    kind = 'usj-' if hil_flash.USJ_SERIAL.fullmatch(serial) else 'jtag-'
    name = kind + serial.replace(':', '_')
    if name.startswith(_LEGACY_PORT) and usb_observe.BUSPORT_RE.fullmatch(name[len(_LEGACY_PORT):]):
        raise ValueError(f'probe serial {serial!r}: its record {name} is the name an earlier version gave a port '
                         "uid's record, whose entries a port uid's access moves away")
    return hil_lock.PendingSessions(name, PENDING_KIND)


def _probe_key(serial: str) -> str:
    """The probe `serial` names, as pending() keys its record: one for every port uid."""
    return PORT_ANY if is_port_uid(serial) else serial


def _legacy_records(serial: str) -> list:
    """The records an earlier version kept per port uid, jtag-port_<bus-port>, before ftdi-serialless
    (pending): `port:<bus-port>`'s own, or for PORT_ANY, which may resolve to any port, every one in
    BOARD_LOCK_DIR. OSError when that dir cannot be listed."""
    if not is_port_uid(serial):
        return []
    if serial != PORT_ANY:
        return [hil_lock.PendingSessions(_LEGACY_PORT + serial[len(PORT_UID):], PENDING_KIND)]
    suffix = f'.{PENDING_KIND}{hil_lock.PENDING}'
    try:
        files = os.listdir(hil_lock.BOARD_LOCK_DIR)
    except FileNotFoundError:
        return []
    ports = sorted(f[len(_LEGACY_PORT):-len(suffix)] for f in files
                   if f.startswith(_LEGACY_PORT) and f.endswith(suffix))
    return [hil_lock.PendingSessions(_LEGACY_PORT + p, PENDING_KIND) for p in ports
            if usb_observe.BUSPORT_RE.fullmatch(p)]


def _move_legacy(serial, record):
    """None once every entry of port uid `serial`'s earlier records (_legacy_records) is listed in
    `record` and gone from them, else (where, why) it stopped. An entry is listed in `record`
    before it leaves the old one, so no read in between misses it."""
    where = hil_lock.BOARD_LOCK_DIR
    try:
        for old in _legacy_records(serial):
            where = str(old)
            sessions = old.read()
            if sessions is None:
                return where, 'unparseable, or a malformed entry'
            if sessions:
                record.add(sessions)
            for e in sessions:
                old.withdraw(e['receipt'])
    except (OSError, hil_lock.PendingRefused) as e:
        return where, str(e)
    return None


def _legacy_refusal(serial, record) -> str:
    """'' once _move_legacy has moved `serial`'s earlier records into `record`, else why not."""
    if moved := _move_legacy(serial, record):
        return (f"{moved[0]}, an earlier version's record, is unreadable or cannot be moved into {record} "
                f'({moved[1]}): a session may still run on {serial}; {NEEDS_RECOVERY}, then '
                f'`hil_openocd_esp.py pending --serial {serial} --note <recovery>`')
    return ''


def _recheckable(receipt) -> bool:
    """Whether a tracked receipt has the shape hil_process.recheck reads without raising: string token,
    lock and record, a dict or no supervisor."""
    return all(isinstance(receipt.get(k), str) for k in ('token', 'lock', 'record')) \
        and isinstance(receipt.get('supervisor'), (dict, type(None)))


def receipt_ended(receipt) -> bool:
    """Whether the process a receipt stands for is proven ended: a session's after the reviewed
    end, a tracked child's once its recheck is `done`. Anything else, an unreceipted entry or a
    malformed tracked receipt included, is not: it clears only with a reviewed recovery's note."""
    kind = receipt_kind(receipt)
    if kind == 'session':
        return session_observation(receipt)[0] == 'ended'
    if kind == 'tracked':
        return _recheckable(receipt) and hil_process.recheck(receipt) == 'done'
    if kind == 'trackedDir':      # tidying nothing: a receipt listed apart rechecks from those files
        if not _os_path(receipt['stateDir']):
            return False          # no dir to recheck: it clears only with a reviewed recovery's note
        if 'aheadLock' in receipt and _ahead_held(receipt['aheadLock'], receipt['stateDir']):
            return False          # a live owner, which may not have started its child in the dir yet
        return hil_process.recheck_dir(receipt['stateDir'], keep=hil_process._KeepAll())[0] == 'done'
    return False


def _os_path(path: str) -> bool:
    """Whether a path read from a record reaches the OS without raising: no NUL, and the filesystem
    encoding takes it (JSON decodes a lone surrogate)."""
    try:
        os.fsencode(path)
    except UnicodeEncodeError:
        return False
    return '\0' not in path


_AHEAD_NAME = re.compile(r'ahead_[0-9a-f]+\.lock')


def _ahead_held(path, state) -> bool:
    """Whether trackedDir marker `path` may still be held: while its owner flocks it, while it is
    not a regular ahead_<hex>.lock file directly in `state` (read from a record anyone may write),
    or while it cannot be opened, stated or flocked; False once it is gone or released. Opened
    non-blocking so a planted FIFO cannot hang the probe."""
    if not (isinstance(path, str) and '\0' not in path and _AHEAD_NAME.fullmatch(os.path.basename(path))
            and path == os.path.join(state, os.path.basename(path))):
        return True
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:          # BlockingIOError (held) or ENOLCK and the like: unproven either way
        return True
    finally:
        os.close(fd)
    return False


# What latch could not write to a serial's record (OSError, PendingRefused): held in this process,
# refusing every access here until a later pending_refusal lists it.
_UNLISTED: dict = {}
_UNLISTED_LOCK = threading.Lock()


def _list_unlisted(serial, record):
    """'' once what this process could not list under `serial` is listed, else why not."""
    with _UNLISTED_LOCK:
        entries = list(_UNLISTED.get(_probe_key(serial), ()))
    if not entries:
        return ''
    try:
        record.add(entries)
    except (OSError, hil_lock.PendingRefused) as e:
        return (f'USJ {serial} has {len(entries)} operation(s) not proven ended that {record} could not list ({e}): '
                + '; '.join(describe(x['receipt']) for x in entries[:3]) + f'; {NEEDS_RECOVERY}')
    with _UNLISTED_LOCK:
        left = [x for x in _UNLISTED.get(_probe_key(serial), ()) if x not in entries]
        if left:
            _UNLISTED[_probe_key(serial)] = left
        else:
            _UNLISTED.pop(_probe_key(serial), None)
    return ''


def pending_refusal(serial: str) -> str:
    """Why board access to the USJ with `serial` is refused for what an earlier operation left
    ('' when nothing is pending): a listed receipt not proven ended, one this process could not
    list (retried here first), or a record that cannot be read or cleared. A record whose every
    entry has since ended is cleared. Never raises for the record: a failure to read or clear it
    is a refusal (a malformed serial stays ValueError). A port uid's earlier records are moved into
    its record first (_move_legacy)."""
    record = pending(serial)
    return _legacy_refusal(serial, record) or _list_unlisted(serial, record) or _judge(serial, record)[0]


def _observed(receipt) -> tuple:
    """(receipt_ended, denied) from one read of the receipt: `denied` when this user may not read a session's receipt
    file, which then proves nothing."""
    if receipt_kind(receipt) == 'session':
        state, denied = session_observation(receipt)
        return state == 'ended', denied
    return receipt_ended(receipt), False


def _lister(entry) -> str:
    """Who listed a pending entry, by its optional `uid`: diagnostic only, never authority to clear it."""
    uid = entry.get('uid')
    if not _int(uid) or uid < 0:
        return 'an unknown user'
    try:
        return f'uid {uid} ({pwd.getpwuid(uid).pw_name})'
    except KeyError:
        return f'uid {uid}'


def _described(entry, denied) -> str:
    """describe() of an entry's receipt, saying when this user could not read it (_remedy names who can)."""
    text = describe(entry['receipt'])
    return f'{text} (unreadable by uid {os.geteuid()}: permission denied)' if denied else text


def _judged(record):
    """One read of `record` as (entry, receipt_ended, denied) triples (_observed); None when it is unreadable."""
    sessions = record.read()
    return None if sessions is None else [(e, *_observed(e['receipt'])) for e in sessions]


def _judge(serial, record) -> tuple:
    """(refusal, judged) of pending_refusal from one read of `record` (_judged; None when it was unreadable
    or could not be read), clearing it when every entry that read lists has ended."""
    judged = None
    try:
        judged = _judged(record)
        if judged is None:
            return f'{record} is unreadable: a session may still run on USJ {serial}; {NEEDS_RECOVERY}', None
        left = [(e, denied) for e, ended, denied in judged if not ended]
        if left:
            return (f'USJ {serial} has {len(left)} operation(s) not proven ended ({record}): '
                    + '; '.join(_described(e, denied) for e, denied in left[:3]) + f'; {_remedy(left, serial)}'), judged
        if judged:
            record.clear(lambda e: receipt_ended(e['receipt']))
    except hil_lock.PendingRefused as e:      # an entry listed since the read: ask again
        return f'USJ {serial}: {e}; ask again, or end it', judged
    except OSError as e:
        return (f'{record} cannot be read or cleared ({e}): a session may still run on USJ {serial}; '
                f'{NEEDS_RECOVERY}'), judged
    return '', judged


def _remedy(left, serial) -> str:
    """What ends the refusal for these open (entry, denied) pairs, by kind."""
    kinds = {receipt_kind(e['receipt']) for e, _ in left}
    ways = []
    if listers := sorted({_lister(e) for e, denied in left if denied}):
        ways.append(f"a receipt this user cannot read is rechecked by its owner: `hil_openocd_esp.py pending --serial {serial}` "
                    f"run as {' or '.join(listers)}, or `end --receipt <receipt>` there if its session still runs")
    if 'session' in kinds:
        ways.append('end a session with `hil_openocd_esp.py end --receipt <receipt>`')
    if kinds & {'tracked', 'trackedDir'}:
        ways.append("an esptool child's entry clears by itself once its recheck is done")
    ways.append(f'otherwise {NEEDS_RECOVERY}, then `hil_openocd_esp.py pending --serial {serial} --note <recovery>`')
    return '; '.join(ways)


def pending_entries(serial: str) -> dict:
    """What the USJ with `serial` has open, split for a consumer's cleanup evidence
    (hil_lock.log_cleanup_failure): {'receipts': tracked receipts, which hil_process.recheck
    rechecks, 'retained': session receipts, retained by session_state, 'unrecheckable': what
    nothing can recheck (an unreceipted, unrecognised or malformed entry, a state dir entry whose
    owner's marker is held, or {'unreadable':
    <record>, 'error': why} for a record that cannot be read, or a port uid's earlier record that cannot
    be moved, _move_legacy)}. Only entries not proven ended, this process's
    unlisted ones (latch) included; reads without clearing, and never raises for the record."""
    record = pending(serial)
    out = {'receipts': [], 'retained': [], 'unrecheckable': []}
    if moved := _move_legacy(serial, record):
        out['unrecheckable'].append({'unreadable': moved[0], 'error': moved[1]})
    with _UNLISTED_LOCK:
        entries = list(_UNLISTED.get(_probe_key(serial), ()))
    try:
        sessions = record.read()
        error = 'unparseable, or a malformed entry'
    except OSError as e:
        sessions, error = None, str(e)
    if sessions is None:
        out['unrecheckable'].append({'unreadable': str(record), 'error': error})
    entries += [e for e in sessions or () if e not in entries]
    for e in entries:
        r = e['receipt']
        if receipt_ended(r):
            continue
        if receipt_kind(r) == 'trackedDir':      # its open operations, as recheck_dir finds them
            if not _os_path(r['stateDir']):
                out['unrecheckable'].append(r)
                continue
            # sampled before the scan: an owner releases its marker only after latching its child,
            # whose files the scan then finds; one seen held may start and latch it mid-scan
            held = 'aheadLock' in r and _ahead_held(r['aheadLock'], r['stateDir'])
            found = hil_process.recheck_dir(r['stateDir'], keep=hil_process._KeepAll())[1]
            if held:
                # a live owner whose own child may have no file there yet, whatever else the scan found
                out['unrecheckable'].append(r)
            for o in found:
                if o not in out['receipts'] and o not in out['unrecheckable']:
                    out['unrecheckable' if 'unrecheckable' in o else 'receipts'].append(o)
            continue
        kind = receipt_kind(r)
        if kind == 'tracked' and not _recheckable(r):
            kind = None
        out[{'tracked': 'receipts', 'session': 'retained'}.get(kind, 'unrecheckable')].append(r)
    return out


def _refuse_pending(serial):
    if why := pending_refusal(serial):
        raise RuntimeError(why)


def latch(serial, op, what):
    """List what Operation `op` left not proven ended under `serial`: its receipts, or an
    unreceipted entry naming `what` when it left none; nothing when `op` is None or its cleanup is
    `done`. Returns the entries listed. Public so a consumer's fake provider lists as this one
    does. When the record cannot take them (OSError, hil_lock.PendingRefused) that is raised
    carrying `.operation`, and this process holds the entries, refusing every access to `serial`
    until one lists them (pending_refusal)."""
    if op is None or op.cleanup == 'done':
        return []
    entries = [{'receipt': r} for r in op.receipts] or \
        [{'receipt': {'unreceipted': f'{what}: cleanup {op.cleanup}', 'serial': serial}}]
    try:
        pending(serial).add(entries)
    except BaseException as e:
        with _UNLISTED_LOCK:
            held = _UNLISTED.setdefault(_probe_key(serial), [])
            held.extend(x for x in entries if x not in held)
        if getattr(e, 'operation', None) is None:
            e.operation = op
        raise
    return entries


def pending_main(serial, note=None):
    """(rc, result) of the `pending` command: what the record of the USJ with `serial` lists and
    why access is refused, 0 when nothing is pending and 1 otherwise; with `note`, a separately
    reviewed recovery's, the record is cleared whatever it holds and logged with the note (a blank
    note is refused, rc 1), and so is each earlier record of a port uid (_legacy_records), named in
    `earlier`. The status is judged from one read of the record, once those are moved into it."""
    record = pending(serial)
    result = {'mode': 'pending', 'serial': serial, 'record': str(record)}
    if note is not None:
        if not note.strip():
            return 1, dict(result, outcome='failed', error='--note is blank: name the reviewed recovery that '
                                                           'proved the listed operations ended')
        try:
            earlier = [old.clear(lambda e: receipt_ended(e['receipt']), note=note)['mark']
                       for old in _legacy_records(serial) if os.path.lexists(old.path)]
            cleared = record.clear(lambda e: receipt_ended(e['receipt']), note=note)
        except (OSError, hil_lock.PendingRefused) as e:
            return 1, dict(result, outcome='failed', error=str(e))
        return 0, dict(result, outcome='cleared', sessions=cleared['sessions'], notEnded=cleared['notEnded'],
                       **({'earlier': earlier} if earlier else {}))
    if why := _legacy_refusal(serial, record) or _list_unlisted(serial, record):
        try:
            judged = _judged(record)
        except OSError:
            judged = None
    else:
        why, judged = _judge(serial, record)
    listed = None if judged is None else [{'kind': receipt_kind(e['receipt']), 'describe': _described(e, denied),
                                           'ended': ended} for e, ended, denied in judged]
    return (1 if why else 0), dict(result, outcome='refused' if why else 'clear', refusal=why, sessions=listed)


def admit(flasher: dict) -> tuple:
    """(chip, cfg files) of an `openocd_esp` flasher, or ValueError: `args` names one board cfg
    or the USJ interface and a target cfg, nothing that selects an adapter, runs a command or
    initialises early."""
    if (flasher.get('name') or '') != 'openocd_esp':
        raise ValueError(f'not an openocd_esp flasher: {flasher.get("name")!r}')
    uid = flasher.get('uid')
    if not isinstance(uid, str) or not hil_flash.UID_RE.fullmatch(uid):
        raise ValueError(f'openocd_esp uid {uid!r}: want the USJ or FTDI serial, or port:<bus-port> or '
                         f'{PORT_ANY} for a serial-less FTDI (letters, digits and _ . : + -)')
    if 'vid_pid' in flasher:
        raise ValueError('openocd_esp takes no vid_pid: interface/esp_usb_jtag.cfg selects 303a:1001 and the '
                         'bus-port pins the device')
    args = shlex.split(flasher.get('args') or '')
    if len(args) == 2 and args[0] == '-f' and args[1] in FTDI_BOARDS:
        return FTDI_BOARDS[args[1]][0], [args[1]]
    if is_port_uid(uid):
        raise ValueError(f'openocd_esp uid {uid!r}: a port: uid names only a serial-less FTDI adapter; '
                         'a USJ is named by its serial')
    m = len(args) == 2 and args[0] == '-f' and re.fullmatch(rf'board/({_CHIP})-builtin\.cfg', args[1])
    if m:
        return m[1], [args[1]]
    m = (len(args) == 4 and args[:3] == ['-f', 'interface/esp_usb_jtag.cfg', '-f']
         and re.fullmatch(rf'target/({_CHIP})\.cfg', args[3]))
    if m:
        return m[1], [args[1], args[3]]
    raise ValueError(f'openocd_esp args {flasher.get("args")!r}: want "-f board/<chip>-builtin.cfg", '
                     f'"-f interface/esp_usb_jtag.cfg -f target/<chip>.cfg" or one FTDI board cfg '
                     f'({", ".join(f"-f {b}" for b in FTDI_BOARDS)}) and nothing else')


def _ftdi_route(cfgs) -> bool:
    return cfgs[0] in FTDI_BOARDS


def is_ftdi(flasher: dict) -> bool:
    """Whether an admitted flasher's route is an FTDI JTAG adapter (FTDI_BOARDS), not a USJ."""
    return _ftdi_route(admit(flasher)[1])


def find_openocd(openocd: str | None = None) -> dict:
    """{exe, banner, scripts} of the verified openocd-esp32: `openocd`, else $HIL_OPENOCD_ESP,
    else `openocd` on PATH. Its scripts are the install's own share/openocd/scripts, passed
    with -s, so another install's cfgs are never sourced. RuntimeError otherwise."""
    name = openocd or os.environ.get(OPENOCD_ENV) or 'openocd'
    exe = shutil.which(name)
    if not exe:
        raise RuntimeError(f'{name} not found: pass openocd= or set {OPENOCD_ENV}')
    exe = os.path.abspath(exe)         # the server runs in a private cwd
    try:
        r = subprocess.run([exe, '--version'], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f'{exe} --version: {e}') from None
    lines = (r.stdout + r.stderr).strip().splitlines()
    banner = lines[0] if lines else ''
    if VERIFIED_OPENOCD not in banner.split():
        raise RuntimeError(f'{exe}: banner {banner!r} is not openocd-esp32 {VERIFIED_OPENOCD}, the build this '
                           f'backend was checked against')
    scripts = os.path.normpath(os.path.join(os.path.dirname(os.path.realpath(exe)), '..', 'share', 'openocd',
                                            'scripts'))
    try:
        with open(os.path.join(scripts, 'target', 'esp_common.cfg')) as f:
            common = f.read()
    except OSError as e:
        raise RuntimeError(f'{exe}: no openocd-esp32 scripts beside it ({e})') from None
    if 'proc check_image_revision ' not in common:
        raise RuntimeError(f'{scripts}/target/esp_common.cfg defines no check_image_revision')
    return {'exe': exe, 'banner': banner, 'scripts': scripts}


def _cfg_lines(path) -> list:
    with open(path) as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.lstrip().startswith('#')]


def _check_ftdi_cfgs(board_cfg: str, scripts: str) -> None:
    """An FTDI route's board cfg only sources its interface and the chip's target, and that
    interface holds exactly the lines FTDI_BOARDS read."""
    chip, interface, expected = FTDI_BOARDS[board_cfg]
    try:
        lines = _cfg_lines(os.path.join(scripts, board_cfg))
        iface = _cfg_lines(os.path.join(scripts, interface))
    except OSError as e:
        raise ValueError(f'{board_cfg}: not in {scripts} ({e})') from None
    if lines != [f'source [find {interface}]', f'source [find target/{chip}.cfg]']:
        raise ValueError(f'{board_cfg}: not the plain FTDI board cfg (sources more than {interface} and the target)')
    if iface != list(expected):
        diff = next((f'{a!r} for {b!r}' for a, b in zip(iface + [None], [*expected, None]) if a != b), '')
        raise ValueError(f'{interface}: not the interface cfg this backend read (line {diff})')
    if not os.path.isfile(os.path.join(scripts, 'target', f'{chip}.cfg')):
        raise ValueError(f'target/{chip}.cfg is not in {scripts}')


def check_cfgs(chip: str, cfgs: list, scripts: str) -> None:
    """The route's cfgs exist in the verified scripts, the chip has a USJ board cfg there, and
    that board cfg only sources the USJ interface and the chip's target (no selector, no init);
    an FTDI route's as _check_ftdi_cfgs says."""
    if _ftdi_route(cfgs):
        return _check_ftdi_cfgs(cfgs[0], scripts)
    board = os.path.join(scripts, 'board', f'{chip}-builtin.cfg')
    try:
        lines = _cfg_lines(board)
    except OSError:
        raise ValueError(f'{chip}: openocd-esp32 has no board/{chip}-builtin.cfg, so no built-in USB-JTAG') from None
    if lines != ['source [find interface/esp_usb_jtag.cfg]', f'source [find target/{chip}.cfg]']:
        raise ValueError(f'{board}: not the plain USJ board cfg (sources more than the interface and target)')
    for cfg in cfgs:
        if not os.path.isfile(os.path.join(scripts, cfg)):
            raise ValueError(f'{cfg} is not in {scripts}')


def _attr(d, name):
    # idVendor, idProduct, busnum and devnum are lock-free sysfs_emit reads of cached fields
    with open(os.path.join(d, name)) as f:
        return f.read().strip()


def _not_a_usj(d) -> bool:
    """Whether the 303a:1001 at sysfs dir `d`, whose serial could not be read, is ruled out: it
    has no serial at all (no `serial` attribute, so no string openocd could match) and a readable
    product that is not the USJ's, i.e. an app on Espressif's default ids. Anything unsure is not."""
    if os.path.lexists(os.path.join(d, 'serial')):
        return False                  # a serial it did not answer: may be any USJ
    product = usb_observe.read_sysfs(os.path.join(d, 'product'))
    return product is not None and product != USJ_PRODUCT


def _no_serial(d) -> bool:
    """Whether the device at sysfs dir `d` has no serial string at all, such as an FT2232 without its
    EEPROM (ESP32-S2-Kaluga-1), so it cannot be the adapter asked for: its cached device descriptor
    says iSerialNumber 0 (USB 2.0 9.6.1), and it has no `serial` attribute. An absent attribute
    alone is not proof: the kernel also hides it when reading a nonzero index's string failed."""
    if os.path.lexists(os.path.join(d, 'serial')):
        return False
    try:
        # the cached descriptor, copied without the device lock (v6.12 sysfs.c descriptors_read)
        with open(os.path.join(d, 'descriptors'), 'rb') as f:
            desc = f.read(18)
    except OSError:
        return False
    return len(desc) == 18 and desc[16] == 0


def _walk(serial: str, ids, ruled_out, what: str) -> list:
    """[(busport, bus, dev)] of every device of `ids` whose serial is `serial`; RuntimeError when
    none or several match, or when one whose serial is unreadable is not `ruled_out`."""
    found, unknown = [], []
    for d in sorted(glob.glob(os.path.join(usb_observe.SYS_USB_DEVICES, '*-*'))):
        busport = os.path.basename(d)
        if ':' in busport:
            continue                  # an interface, not a device
        try:
            if (_attr(d, 'idVendor'), _attr(d, 'idProduct')) not in ids:
                continue
        except OSError:
            continue                  # gone before it was identified
        try:
            bus, dev = int(_attr(d, 'busnum')), int(_attr(d, 'devnum'))
        except (OSError, ValueError):
            raise RuntimeError(f'{what} at {busport} disappeared during the walk') from None
        # udev's record first: `serial` is served under the device lock (usb_observe.read_sysfs)
        sn = usb_observe.udev_serial(bus, dev)
        if sn is None:
            sn = usb_observe.read_sysfs(os.path.join(d, 'serial'))
        if sn is None:
            if not ruled_out(d):
                unknown.append(busport)
        elif sn == serial:            # openocd compares exactly (libusb_helper.c string_descriptor_equal)
            found.append((busport, bus, dev))
    ids_text = ', '.join(':'.join(i) for i in ids)
    if unknown:
        raise RuntimeError(f'{what} serial {serial}: cannot rule out {", ".join(unknown)} (serial unreadable)')
    if not found:
        raise RuntimeError(f'{what} serial {serial}: no {ids_text} with that serial')
    if len(found) > 1:
        raise RuntimeError(f'{what} serial {serial}: ambiguous, at {", ".join(f[0] for f in found)}')
    return found


def _usj_walk(serial: str) -> list:
    return _walk(serial, (USJ_VID_PID,), _not_a_usj, 'USJ')


def _ftdi_walk(serial: str) -> list:
    return _walk(serial, FTDI_VID_PIDS, _no_serial, 'FTDI')


def _stable(walk, serial: str, what: str) -> tuple:
    """(busport, bus, dev) of the one device `walk` finds with `serial`, the same in two walks."""
    first = walk(serial)
    if walk(serial) != first:
        raise RuntimeError(f'{what} serial {serial}: moved or re-enumerated during resolution ({first[0][0]})')
    return first[0]


def _usj(serial: str) -> tuple:
    """(busport, bus, dev) of the one USJ with `serial`, the same in two walks."""
    return _stable(_usj_walk, serial, 'USJ')


def _location(serial: str, busport: str, what: str = 'USJ') -> str:
    if not usb_observe.usb_location_ok(busport):
        raise RuntimeError(f'{what} serial {serial}: bus-port {busport!r} is not a location openocd can match')
    return busport


def _usj_at(serial: str, busport: str) -> str:
    """`busport` once the device there is 303a:1001 with `serial` within one enumeration."""
    _location(serial, busport)
    d = os.path.join(usb_observe.SYS_USB_DEVICES, busport)
    ino = usb_observe.enumeration_id(d)
    try:
        ids = _attr(d, 'idVendor'), _attr(d, 'idProduct')
    except OSError:
        ids = None
    # the device's own serial, never udev's record: that is keyed by bus and device number, not enumeration
    sn = usb_observe.read_sysfs(os.path.join(d, 'serial')) if ids == USJ_VID_PID else None
    if ino is None or ids != USJ_VID_PID or sn != serial or usb_observe.enumeration_id(d) != ino:
        raise RuntimeError(f'USJ serial {serial}: no 303a:1001 with it at {busport} (found {ids}, serial {sn!r})')
    return busport


def usj_location(serial: str, busport: str | None = None) -> str:
    """The bus-port of the one USJ with `serial`, for `adapter usb location`; RuntimeError when
    it is missing, ambiguous, unidentifiable or changes between two walks. No serial-only
    fallback. With `busport` (a roster's port) only that port is checked: the device there must
    be 303a:1001 with `serial` within one enumeration, whatever else is on the bus."""
    if busport is not None:
        return _usj_at(serial, busport)
    return _location(serial, _usj(serial)[0])


USBFS_ROOT, DEV_ROOT = '/dev/bus/usb', '/dev'


def usj_node(serial: str) -> str:
    """The usbfs node of the one USJ with `serial`, resolved as usj_location resolves it, such as
    the node an earlier session's openocd may still hold open."""
    _, bus, dev = _usj(serial)
    return os.path.join(USBFS_ROOT, f'{bus:03d}', f'{dev:03d}')


PORT_UID = 'port:'
PORT_ANY = PORT_UID + 'any'


def is_port_uid(uid: str) -> bool:
    """Whether an FTDI route's uid names a serial-less adapter (an FT2232 without its EEPROM, as on
    ESP32-S2-Kaluga-1), which has nothing else to name it by: `port:<bus-port>`, whatever
    serial-less adapter is cabled there, or PORT_ANY, the host's only one wherever it is plugged."""
    return uid == PORT_ANY or (uid.startswith(PORT_UID)
                               and bool(usb_observe.BUSPORT_RE.fullmatch(uid[len(PORT_UID):])))


def _serialless_ftdi() -> str:
    """The bus-port of the host's only FTDI JTAG adapter (FTDI_VID_PIDS) without a serial string;
    RuntimeError when there is none, several, or one whose serial cannot be ruled out."""
    found, unknown = [], []
    for dev in sorted(usb_observe.usb_devices(vid='0403'), key=lambda x: x['busport']):
        if (dev['vid'], dev['pid']) not in FTDI_VID_PIDS or os.path.lexists(os.path.join(dev['dir'], 'serial')):
            continue
        # no `serial` attribute but a string index: the kernel's read of it failed, so it may have one
        (found if _no_serial(dev['dir']) else unknown).append(dev['busport'])
    if unknown:
        raise RuntimeError(f'FTDI {PORT_ANY}: cannot rule out {", ".join(unknown)} (serial unreadable)')
    if len(found) != 1:
        raise RuntimeError(f'FTDI {PORT_ANY}: want one serial-less {FTDI_IDS_TEXT}, found {", ".join(found) or "none"}')
    return found[0]


def _ftdi_port(uid: str) -> tuple:
    """(busport, bus, dev, enumeration) once the device at `uid`'s bus-port, or PORT_ANY's, is an
    FTDI JTAG adapter without a serial string, all read within one enumeration: an adapter with a
    serial is named by it, never by its port."""
    busport = _location(uid, _serialless_ftdi() if uid == PORT_ANY else uid[len(PORT_UID):], 'FTDI')
    d = os.path.join(usb_observe.SYS_USB_DEVICES, busport)
    ino = usb_observe.enumeration_id(d)
    try:
        ids = _attr(d, 'idVendor'), _attr(d, 'idProduct')
        bus, dev = int(_attr(d, 'busnum')), int(_attr(d, 'devnum'))
    except (OSError, ValueError):
        ids = None
    if ino is None or ids not in FTDI_VID_PIDS:
        raise RuntimeError(f'FTDI {uid}: no {FTDI_IDS_TEXT} there (found {ids})')
    no_serial = _no_serial(d)
    if usb_observe.enumeration_id(d) != ino:
        raise RuntimeError(f'FTDI {uid}: re-enumerated during resolution')
    if not no_serial:
        raise RuntimeError(f'FTDI {uid}: the adapter there may have a serial string; name it by that serial')
    return busport, bus, dev, ino


def _same_port_adapter(uid: str, port_id: tuple) -> bool:
    try:
        return _ftdi_port(uid) == port_id
    except RuntimeError:
        return False


def _ftdi(uid: str) -> tuple:
    """(busport, bus, dev) of the FTDI JTAG adapter (FTDI_VID_PIDS) `uid` names: by serial, the one
    with it, as _usj finds a USJ (no serial-only fallback, any FTDI whose serial is unreadable
    refuses); by bus-port (is_port_uid), the serial-less adapter at that port."""
    if is_port_uid(uid):
        return _ftdi_port(uid)[:3]
    return _stable(_ftdi_walk, uid, 'FTDI')


def ftdi_location(uid: str) -> str:
    """The bus-port of the FTDI JTAG adapter `uid` names, for `adapter usb location`."""
    return _location(uid, _ftdi(uid)[0], 'FTDI')


def ftdi_node(uid: str) -> str:
    """The usbfs node of the FTDI JTAG adapter `uid` names, the probe-busy check's."""
    _, bus, dev = _ftdi(uid)
    return os.path.join(USBFS_ROOT, f'{bus:03d}', f'{dev:03d}')


def _one_tty(pattern: str, what: str, name: str) -> str:
    """The one tty node matching the sysfs glob `pattern`, a character device under DEV_ROOT."""
    ttys = sorted({os.path.basename(t) for t in glob.glob(pattern)})
    if len(ttys) != 1:
        raise RuntimeError(f'{what}: want one tty, found {ttys or "none"}')
    tty = os.path.join(DEV_ROOT, ttys[0])
    try:
        is_chr = stat.S_ISCHR(os.stat(tty).st_mode)
    except OSError as e:
        raise RuntimeError(f'{name}: {tty}: {e}') from None
    if not is_chr:
        raise RuntimeError(f'{name}: {tty} is not a character device')
    return tty


def usj_tty(serial: str) -> str:
    """The serial device (ttyACM) of the one USJ with `serial`, found under that device's own
    interfaces in sysfs, never a by-id name: exactly one tty, a character device, and the USJ at
    the same bus-port and number after it was found. RuntimeError otherwise."""
    found = _usj(serial)
    busport = found[0]
    tty = _one_tty(os.path.join(usb_observe.SYS_USB_DEVICES, glob.escape(busport) + ':*', 'tty', '*'),
                   f'USJ serial {serial} at {busport}', f'USJ serial {serial}')
    if _usj(serial) != found:
        raise RuntimeError(f'USJ serial {serial}: re-enumerated while its tty was resolved ({busport})')
    return tty


def ftdi_tty(uid: str, ifnum: int) -> str:
    """The serial device (ttyUSB) of interface `ifnum` of the FTDI bridge `uid` names, by serial or
    by port (is_port_uid), found as usj_tty finds a USJ's: a multi-port bridge's console port. A
    port uid is checked by its enumeration as well, a port number being reusable."""
    if type(ifnum) is not int or ifnum < 0:
        raise RuntimeError(f'FTDI {uid}: want an interface number, got {ifnum!r}')
    resolve = _ftdi_port if is_port_uid(uid) else _ftdi
    found = resolve(uid)
    busport = found[0]
    tty = _one_tty(os.path.join(usb_observe.SYS_USB_DEVICES, f'{glob.escape(busport)}:1.{ifnum}', 'ttyUSB*'),
                   f'FTDI {uid} interface {ifnum}', f'FTDI {uid}')
    if resolve(uid) != found:
        raise RuntimeError(f'FTDI {uid}: re-enumerated while its tty was resolved ({busport})')
    return tty


def server_argv(tool: dict, cfgs: list, location: str, serial: str, *, tcl_port: int, token: str,
                log: str) -> list:
    """The one place the configuration order is decided: ports and the session token, then the
    route with `adapter usb location` and `adapter serial` after the interface cfg (inside a
    board cfg, or before the target cfg) and `noinit`, so init runs only when asked over Tcl.
    Each cfg is named by its path in the verified scripts, never relative to a cwd."""
    selectors = ['-c', f'adapter usb location {location}']
    if not is_port_uid(serial):   # a serial-less adapter has none to match
        selectors += ['-c', f'adapter serial {serial}']
    files = [os.path.join(tool['scripts'], cfg) for cfg in cfgs]
    route = ['-f', files[0], *selectors] + [x for f in files[1:] for x in ('-f', f)]
    return [tool['exe'], '-s', tool['scripts'], '-c', 'gdb port disabled', '-c', 'telnet port disabled',
            '-c', f'tcl port {tcl_port}', '-c', f'set ESPS_SESSION {token}', *route, '-c', 'noinit', '-l', log]


class _Stop(Exception):
    """The work ends here. `end`: nothing is outstanding, so the reviewed end may follow."""

    def __init__(self, reason, *, end=False, timed_out=False):
        super().__init__(reason)
        self.end, self.timed_out = end, timed_out


def _wrap(cmd, seq):
    # the Tcl server answers with a command's result but not its status (tcl_server.c:233-249);
    # hil_done records, on the server, that command number `seq` has run
    return (f'set hil_r [catch {{{cmd}}} hil_m]; set hil_done {seq}; '
            f'if {{$hil_r}} {{set hil_m "HIL-ERR $hil_m"}} else {{set hil_m "HIL-OK $hil_m"}}')


DONE_QUERY = 'if {[info exists hil_done]} {set hil_done} else {list}'
# command.c's refusal of an exec-mode command in a context still in config mode
_MODE_REFUSED = "command must be used after 'init'"

# target_handle_event's LOG_TARGET_ERROR "[%s] Execution of event %s failed:" (pinned build)
_EVENT_FAILED_RE = re.compile(r'Error: \[(\S+)\] Execution of event (\S+) failed:')


def _event_failures(lines) -> list:
    return [f'event {m[2]} failed on {m[1]}' for ln in lines if (m := _EVENT_FAILED_RE.fullmatch(ln))]


def _log_since(log, mark) -> tuple:
    """(lines, events) of the log from byte `mark`; never raises. `events` names each failed
    event hook, or a log that could not be read, which leaves one not ruled out: either fails
    the command."""
    try:
        with open(log, 'rb') as f:
            f.seek(mark)
            lines = f.read().decode(errors='replace').splitlines()
    except OSError as e:
        return [], [f'its log could not be read, so a failed event hook is not ruled out ({e})']
    return lines, _event_failures(lines)


def _lock(receipt):
    """An fd holding the exclusive flock on the receipt's companion lock file, or None while
    another owner holds it. The fd is not inheritable (PEP 446), so no child keeps the lock;
    callers hold interrupts from this call into the `try` that closes it."""
    fd = os.open(receipt + '.lock', os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise


def _shutdown(tcl):
    try:
        tcl('shutdown')
    except (OSError, esp_session.ToolError):
        pass        # it answers and closes the connection as it shuts down (tcl_server.c:235-240)
    tcl.close()


class Session:
    """One managed openocd-esp32 server (module docstring). `ask` and `check` send one command
    and record it in `steps` with its outcome, answer and the log lines it produced."""

    def __init__(self, argv, out, tcl_port, token, serial=None):
        self.argv, self.out, self.serial = argv, out, serial
        self.log, self.receipt = os.path.join(out, 'openocd.log'), os.path.join(out, 'receipt.json')
        self.lock_fd = None
        self.tcl = esp_session.Tcl(tcl_port, token)
        self.proc = self.rec = self.exit = self.failure = self.receipt_error = self.withdraw_error = None
        self.receipt_written = self.closed = self.timed_out = self.listed = False
        self.steps, self.deadline, self.seq = [], None, 0

    def start(self, deadline):
        self.deadline = deadline
        open(self.log, 'w').close()
        # find_file tries a name relative to the cwd before any -s dir (configuration.c:69-85), and
        # the command line's -s dirs come before the defaults (options.c:350-353): from an empty
        # cwd a cfg's `source [find ...]` reaches only the verified scripts
        cwd = os.path.join(self.out, 'cwd')
        os.mkdir(cwd)
        with open(os.path.join(self.out, 'openocd.out'), 'w') as out:
            hold = hil_process.InterruptHold()
            try:
                self.lock_fd = _lock(self.receipt)
                if self.lock_fd is None:
                    raise RuntimeError(f'{self.receipt}.lock is held by another owner')
                if self.serial is not None:
                    # write-ahead: listed before it exists, so a SIGKILL from here on leaves it refusing
                    # (a receipt not yet written reads unreadable, never ended)
                    pending(self.serial).add([{'receipt': self.receipt, 'uid': os.geteuid()}])
                    self.listed = True
                # without ENV_DROP, so a CI job's end or a terminal's cleanup cannot kill a session left pending
                env = {k: v for k, v in os.environ.items() if k not in hil_lock.ENV_DROP}
                self.proc = subprocess.Popen(self.argv, stdin=subprocess.DEVNULL, stdout=out, cwd=cwd, env=env,
                                             stderr=subprocess.STDOUT, start_new_session=True)
                self.rec = {'pid': self.proc.pid, 'startTime': esp_session.start_time(self.proc.pid),
                            'argv': self.argv, 'ports': [None, None, self.tcl.port], 'token': self.tcl.token,
                            'log': self.log, 'closed': False, 'startedAt': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                            'tool': 'hil_openocd_esp', 'init': None, 'submitted': 0, 'serial': self.serial}
                esp_session.write_receipt(self.receipt, self.rec)
                self.receipt_written = True
            except BaseException:
                if self.proc is None:
                    if self.listed:     # nothing started: its write-ahead entry goes (kept if that fails)
                        with contextlib.suppress(OSError, hil_lock.PendingRefused):
                            pending(self.serial).withdraw(self.receipt)
                    self.release()
                raise
            finally:
                hold.release()     # a signal deferred across the spawn is acted on here, once registered

    def release(self):
        """Give up the receipt: from here `end` may own it."""
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None

    def wait_ready(self):
        # server.c:313 prints this at server_init, before the server loop answers
        try:
            esp_session.wait_for(self.proc, self.log, rf'Listening on port {self.tcl.port} for tcl connections',
                                 self.deadline)
        except esp_session.ToolError as e:
            raise _Stop(str(e), timed_out=self.proc.poll() is None) from None

    @property
    def init_sent(self):
        return self.rec is not None and self.rec['init'] is not None

    def ask(self, cmd) -> tuple:
        """(ok, answer) of one command, failed on an error answer, an event failure in its log lines
        or a log it could not read (`events`); _Stop when it is left outstanding or was never sent."""
        if self.deadline <= time.monotonic():
            raise _Stop(f'timed out before {cmd!r}', end=True, timed_out=True)
        if cmd == 'init':
            self.rec['init'] = 'sent'
        self.seq += 1
        self.rec['submitted'] = self.seq
        esp_session.write_receipt(self.receipt, self.rec)
        mark, step = esp_session.size_of(self.log) or 0, {'cmd': cmd, 'outcome': 'outstanding'}
        self.steps.append(step)
        self.tcl.deadline = self.deadline
        try:
            answer = self.tcl(_wrap(cmd, self.seq))
        except TimeoutError:
            raise _Stop(f'{cmd!r} still outstanding after the timeout', timed_out=True) from None
        except (OSError, esp_session.ToolError) as e:
            esp_session.wait_exit(self.proc.pid, self.proc, 1)    # a dying server's port closes before it is reaped
            raise _Stop(f'{cmd!r}: {e}') from None
        finally:
            step['log'], events = _log_since(self.log, mark)    # never raises over an interrupt
        answered_ok = answer.startswith('HIL-OK')
        step['answer'] = answer.removeprefix('HIL-OK' if answered_ok else 'HIL-ERR').removeprefix(' ')
        ok = answered_ok and not events
        step['outcome'] = 'ok' if ok else 'error'
        if events:
            step['events'] = events
            reason = '; '.join(events)
        elif ok or step['answer']:
            reason = step['answer']
        else:
            # a failed init answers empty; its reason is only in the log
            reason = '; '.join(ln for ln in step['log'] if ln.startswith('Error'))
        if cmd == 'init':
            self.rec['init'] = 'ok' if ok else 'failed'
            esp_session.write_receipt(self.receipt, self.rec)
        return ok, reason

    def check(self, cmd) -> str:
        """The answer of a command that must succeed; its failure ends the work, then the reviewed end."""
        ok, answer = self.ask(cmd)
        if not ok:
            raise _Stop(f'{cmd!r} failed: {answer}', end=True)
        return answer

    def end(self):
        self.deadline = time.monotonic() + CLEANUP_TIMEOUT
        ok, answer = self.ask('reset run')
        if not ok:
            raise _Stop(f"'reset run' failed: {answer}")
        self.steps.append({'cmd': 'shutdown', 'outcome': 'sent'})
        self.tcl.deadline = self.deadline
        _shutdown(self.tcl)
        if not esp_session.wait_exit(self.proc.pid, self.proc, max(self.deadline - time.monotonic(), 0)):
            raise _Stop('openocd still runs after shutdown')
        if self.proc.returncode:
            raise _Stop(f'openocd exited {self.proc.returncode} after shutdown')

    def fail(self, stop):
        self.failure = self.failure or str(stop)
        self.timed_out |= stop.timed_out

    def cleanup(self) -> str:
        if self.proc is not None and self.proc.poll() is None:
            return 'pending'
        orderly = bool(self.steps) and self.steps[-1]['cmd'] == 'shutdown'
        cleanup = 'done' if orderly or not self.init_sent else 'unknown'
        if not self.closed and self.proc is not None:
            self.exit, self.closed = self.proc.returncode, True
            if self.receipt_written:
                try:
                    esp_session.write_receipt(self.receipt, {**self.rec, 'closed': True, 'cleanup': cleanup,
                                                             'exit': self.exit})
                except OSError as e:
                    self.receipt_error = e     # raised by _finish once the operation is built
                else:
                    if self.listed and cleanup == 'done':   # its receipt now proves the end (#620)
                        self.withdraw_error = _withdraw_own(self.serial, self.receipt)
        return cleanup

    def _relist(self, record):
        """The receipt file was never written, so its write-ahead path would read unreadable for
        good: list the session by its in-memory `record` instead (None when it ended, whose
        latch lists what an unproven end needs), then withdraw the path. Kept as it is when the
        record cannot take that: the path still refuses."""
        try:
            if record is not None:
                pending(self.serial).add([{'receipt': record, 'uid': os.geteuid()}])
            pending(self.serial).withdraw(self.receipt)
        except (OSError, hil_lock.PendingRefused):
            pass

    def operation(self, error=None, **extra):
        """hil_flash's Operation of one attempt, the session: argv, the commands sent as its
        script, the log as stdout, rc 0 (all done), 1 (failed), 124 (timed out) or None
        (raised), cleanup and receipt; plus `steps` and `session`."""
        self.tcl.close()    # an outstanding command still completes; the receipt reconnects
        cleanup = self.cleanup()
        receipt = None if cleanup != 'pending' else self.receipt if self.receipt_written else self.rec
        if self.listed and not self.receipt_written and self.proc is not None:
            self._relist(receipt)
        rc = None if error is not None else 124 if self.timed_out else 1 if self.failure else 0
        try:
            with open(self.log, errors='replace') as f:
                text = f.read()
        except OSError:
            text = ''
        script = ''.join(f"{s['cmd']}\n" for s in self.steps)
        result = subprocess.CompletedProcess(self.argv, rc, text, None)
        op = hil_flash.Operation([hil_flash.Attempt(self.argv, script, result, error, cleanup, receipt)])
        op.steps = tuple(self.steps)
        op.session = {**extra, 'dir': self.out, 'log': self.log, 'receipt': self.receipt, 'exit': self.exit,
                      'failure': self.failure,
                      'receiptError': None if self.receipt_error is None else str(self.receipt_error),
                      'withdrawError': self.withdraw_error}
        return op


def _finish(s, error=None, keep_lock=False, **info):
    """s.operation(error) with SIGINT/SIGTERM held until it is built, so an interrupt arriving
    meanwhile still carries the operation and its receipt. A closing receipt that could not be
    written raises its OSError carrying the operation, unless `error` is already on its way.
    The receipt lock is released unless `keep_lock`, whose caller releases it (Session.release)."""
    hold = hil_process.InterruptHold()
    op = None
    try:
        op = s.finished = s.operation(error, **info)
    finally:
        if not keep_lock:
            s.release()
        try:
            hold.release()
        except BaseException as late:
            if op is not None:
                late.operation = op
            raise
    if error is None and s.receipt_error is not None:
        s.receipt_error.operation = op
        raise s.receipt_error
    return op


def _workdir(workdir) -> str:
    path = os.path.abspath(workdir)
    if not _PATH_RE.fullmatch(path) or not os.path.isdir(path):
        raise ValueError(f'workdir {workdir!r}: want an existing directory whose path has letters, digits and '
                         f'_ . / + - only')
    return path


def _run(flasher: dict, work, *, workdir, timeout, openocd=None, record=None, box=None):
    """Admit, resolve and start a session in a new directory under `workdir`, init it, run
    `work(session)` within `timeout` seconds, then end it as the module docstring says; `record`
    joins the operation's `session`. Refusals raise before anything starts; an exception after
    the start carries `.operation`. The USJ is resolved and the server started no earlier than
    BOOT_SETTLE seconds after the call; admission runs inside that window, `timeout` after it.
    `box`, a caller's empty list, gets the Session before it starts: its `finished` is the
    Operation once built (_finish), for a caller whose interrupt landed after that. With `box`
    the receipt lock stays held for the caller to release once it has listed the Operation,
    so no `end` retires the session before its latch."""
    t0 = time.monotonic()
    chip, cfgs = admit(flasher)
    workdir = _workdir(workdir)
    tool = find_openocd(openocd)
    check_cfgs(chip, cfgs, tool['scripts'])
    time.sleep(max(0, t0 + BOOT_SETTLE - time.monotonic()))
    port_id = _ftdi_port(flasher['uid']) if is_port_uid(flasher['uid']) else None
    if port_id is not None:
        location = port_id[0]
    else:
        location = ftdi_location(flasher['uid']) if _ftdi_route(cfgs) else usj_location(flasher['uid'])
    out = tempfile.mkdtemp(prefix='hil_openocd_esp_', dir=workdir)
    port, token = esp_session.free_ports(1)[0], secrets.token_hex(8)
    s = Session(server_argv(tool, cfgs, location, flasher['uid'], tcl_port=port, token=token,
                            log=os.path.join(out, 'openocd.log')), out, port, token, serial=flasher['uid'])
    if box is not None:
        box.append(s)
    info = {'openocd': tool['banner'], 'scripts': tool['scripts'], 'location': location, 'serial': flasher['uid'],
            **(record or {})}
    try:
        s.start(time.monotonic() + timeout)
        s.wait_ready()
        ok, answer = s.ask('init')
        if not ok:
            # init runs once even when it fails (openocd.c:115-119): nothing may follow it
            raise _Stop(f'init failed: {answer}')
        try:
            if port_id is not None and not _same_port_adapter(flasher['uid'], port_id):
                # selected by location alone: the adapter init opened must be the one resolved
                raise _Stop(f'FTDI {flasher["uid"]}: replaced between resolution and init', end=True)
            work(s)
        except _Stop as stop:
            if not stop.end:
                raise
            s.fail(stop)
        s.end()
    except _Stop as stop:
        s.fail(stop)
    except BaseException as e:
        if s.proc is None:
            s.release()
            raise
        for step in s.steps:
            if step['outcome'] == 'outstanding':
                step['outcome'] = 'interrupted'
        e.operation = _finish(s, e, keep_lock=box is not None, **info)
        raise
    return _finish(s, keep_lock=box is not None, **info)


# -------------------------------------------------------------
# Programming
# -------------------------------------------------------------
SECTOR = 4096           # FLASH_SECTOR_SIZE of every esp32*.c flash driver
_SEGMENT_KEYS = {'offset', 'file', 'size', 'encrypted', 'sha256'}


_HEX = frozenset(b'0123456789abcdefABCDEF')


def _loaded_as(head: bytes) -> str | None:
    """What openocd would load a file starting with `head` as, if not a raw binary: the write
    hands the file to `flash write_image erase` without a type, as program_esp does
    (esp_common.cfg:642-663), which autodetects ELF, Intel HEX and S-record (image.c:42-89,
    image_open :956-960) and places their records at their own addresses rather than at the
    segment's offset."""
    if len(head) < 9:
        return None                      # image.c:57-62: under 9 bytes is always binary
    if head[:4] == b'\x7fELF':
        return 'ELF'
    if head[0] == ord(':') and all(c in _HEX for c in head[1:7]) and head[7] == ord('0') \
            and ord('0') <= head[8] < ord('6'):
        return 'Intel HEX'
    if head[0] == ord('S') and all(c in _HEX for c in head[1:4]) and ord('0') <= head[1] < ord('9'):
        return 'S-record'
    return None


def admit_segments(segments) -> list:
    """[(record, bytes)] for the caller's ordered segments ({offset, file, size}), or ValueError.

    An offset is sector-aligned: `flash write_image erase` erases whole sectors around the
    range but pads only its end with data (core.c:516-552, 883-900), so bytes before an
    unaligned offset would be erased. Erase extents may not overlap. A length need not be a
    multiple of 4: verify_bank_hash skips the last length % 4 bytes (esp_flash.c:1726-1730),
    so the read-back covers them. `encrypted` may only be false: the writes run with `esp
    encrypt_binary no` and write plaintext. An optional `sha256` (segments_from_flash_args',
    or a caller's record) must be the admitted bytes' hash. Any other key is an option this
    backend does not apply."""
    if not isinstance(segments, (list, tuple)) or not segments:
        raise ValueError('no segments')
    admitted, extents = [], []
    for seg in segments:
        if not isinstance(seg, dict) or not {'offset', 'file', 'size'} <= set(seg) <= _SEGMENT_KEYS:
            raise ValueError(f'segment {seg!r}: want {{offset, file, size}} and nothing but `encrypted` false '
                             f'and `sha256`')
        if seg.get('encrypted', False) not in (False, 'false'):
            raise ValueError(f'segment {seg!r}: encrypted writes are refused (the writes are plaintext here)')
        offset, size = seg['offset'], seg['size']
        if not _int(offset) or offset < 0 or offset % SECTOR:
            raise ValueError(f'segment {seg!r}: the offset must be a multiple of 0x{SECTOR:x}')
        if not _int(size) or size <= 0:
            raise ValueError(f'segment {seg!r}: the size must be a positive number of bytes')
        path = os.path.abspath(str(seg['file']))
        if not _PATH_RE.fullmatch(path):
            raise ValueError(f'segment file {path!r}: letters, digits and _ . / + - only (it reaches Tcl)')
        try:
            with open(path, 'rb') as f:
                data = f.read()
        except OSError as e:
            raise ValueError(f'segment file {path}: {e}') from None
        if len(data) != size:
            raise ValueError(f'segment file {path}: {len(data)} bytes, the segment says {size}')
        digest = hashlib.sha256(data).hexdigest()
        if 'sha256' in seg and seg['sha256'] != digest:
            raise ValueError(f'segment file {path}: sha256 {digest}, the segment says {seg["sha256"]!r}')
        kind = _loaded_as(data[:9])
        if kind:
            raise ValueError(f'segment file {path}: openocd would load it as {kind}, at its own addresses; '
                             f'give the raw binary')
        end = -(-(offset + size) // SECTOR) * SECTOR
        extents.append((offset, end, path))
        admitted.append(({'offset': offset, 'file': path, 'size': size, 'erase': [offset, end],
                          'sha256': digest}, data))
    extents.sort()
    for (_, a_end, a), (b_start, _, b) in zip(extents, extents[1:]):
        if b_start < a_end:
            raise ValueError(f'segments {a} and {b} overlap in their erased sectors')
    return admitted


_SECURITY_KEYS = {'flashEncryption', 'secureBoot', 'source'}


def admit_security(security) -> dict:
    """The caller's evidence that the chip's flash encryption and secure boot are off, read from
    the chip before programming: {flashEncryption: 'off', secureBoot: 'off', source: <where it was
    read, such as a transcript>}. Anything else is refused: this backend writes plaintext without
    `encrypt` and never decides the chip's security state itself."""
    if not isinstance(security, dict) or set(security) != _SECURITY_KEYS \
            or security['flashEncryption'] != 'off' or security['secureBoot'] != 'off' \
            or not isinstance(security['source'], str) or not security['source'].strip():
        raise ValueError(f'security evidence {security!r}: want {{flashEncryption: "off", secureBoot: "off", '
                         f'source: <where it was read>}}; programming is refused otherwise')
    return dict(security)


# Chips whose eFuse fields the reader relies on were checked in their TRM: SPI_BOOT_CRYPT_CNT
# EFUSE_RD_REPEAT_DATA1_REG[20:18] (odd count of 1s: encryption on) and SECURE_BOOT_EN
# EFUSE_RD_REPEAT_DATA2_REG[20] (1: on), which esptool reads (targets/*.py). ESP32-P4: book 4889
# (v1.3 TRM) p485/p487 and book 6567 (v3.x TRM v0.7) p943-945; ESP32-S3: book 4890 (TRM v1.8)
# p433-434. Not ESP32-S31: its TRM v0.1 (book 6558) has no eFuse chapter yet, and esptool 5.2.0
# and 5.3.1 read different bits there.
SECURITY_CHIPS = ('esp32p4', 'esp32s3')
ESP_BAUD = 921600


def _security_chip(chip: str):
    if chip not in SECURITY_CHIPS:
        raise ValueError(f'{chip}: no checked eFuse layout for its security state (SECURITY_CHIPS)')


def _decode(count: int, secure_boot: int) -> dict:
    """{flashEncryption, secureBoot} from SPI_BOOT_CRYPT_CNT and SECURE_BOOT_EN: off only for a
    count of 0, on for an odd count; a nonzero even count is refused (the ESP32-S3 TRM's XTS-AES
    chapter reads 3 as on, its eFuse chapter as off)."""
    if count and not bin(count).count('1') % 2:
        raise ValueError(f'SPI_BOOT_CRYPT_CNT {count:#x}: neither off (0) nor an odd count; the sources disagree')
    return {'flashEncryption': 'on' if count else 'off', 'secureBoot': 'on' if secure_boot else 'off'}


def security_evidence(result, *, chip: str, source: str) -> dict:
    """admit_security's evidence from esptool_session.py's `security` op `result`, read on the
    ROM loader of `chip`: `flags` and `flashCryptCnt` of the ROM's GET_SECURITY_INFO (esptool
    loader.py: flags bit 0 SECURE_BOOT_EN, the count SPI_BOOT_CRYPT_CNT), the session's own
    reading of them as `rom`, and esptool's eFuse register reading as `efuse`. Off only when
    the count is 0 and bit 0 clear; on only when the count has an odd number of 1s or bit 0 is
    set; each as the eFuse reading says. ValueError for anything else: a chip not in
    SECURITY_CHIPS, a missing or malformed field, a nonzero even count (the ESP32-S3 TRM's
    XTS-AES chapter reads 3 as on, its eFuse chapter as off), or sources that disagree. This
    returns evidence only: whether a flash may follow is admit_security's."""
    _security_chip(chip)
    try:
        flags, count, rom, efuse = result['flags'], result['flashCryptCnt'], result['rom'], result['efuse']
        well_formed = (result.get('op') == 'security' and _int(flags) and 0 <= flags < 1 << 32 and _int(count)
                       and 0 <= count < 8 and all(isinstance(d, dict) and set(d) == {'flashEncryption', 'secureBoot'}
                                                  for d in (rom, efuse)))
    except (TypeError, KeyError, AttributeError):
        well_formed = False
    if not well_formed:
        raise ValueError(f'security evidence {result!r}: not an esptool_session security result')
    read = _decode(count, flags & 1)
    for name, value in read.items():
        if rom[name] != value or efuse[name] != value:
            raise ValueError(f'{name}: GET_SECURITY_INFO reads {value}, the session read {rom[name]!r} from it '
                             f'and {efuse[name]!r} from the eFuse registers; contradictory evidence')
    if not isinstance(source, str) or not source.strip():
        raise ValueError('security evidence needs its source')
    return {**read, 'source': f'{source}: GET_SECURITY_INFO flags {flags:#010x}, SPI_BOOT_CRYPT_CNT {count:#x}; '
                              f'eFuse flash encryption {efuse["flashEncryption"]}, secure boot {efuse["secureBoot"]}'}


# The eFuse controller base an FTDI route reads EFUSE_RD_REPEAT_DATA1/2_REG (+0x34, +0x38) from, the
# fields as SECURITY_CHIPS says. The controller loads those registers on system reset (ESP32-S3 book
# 4890 TRM v1.8 p421; ESP32-S2 book 6572 TRM v1.3 p135), so they hold the eFuses after a `reset init`.
# ESP32-S3: base p408, offsets p423, fields p433-434; ESP32-S2: base (PeriBUS1) and offsets p138,
# SPI_BOOT_CRYPT_CNT [20:18] p145, SECURE_BOOT_EN [20] p146.
JTAG_EFUSE = {'esp32s3': 0x60007000, 'esp32s2': 0x3F41A000}


def jtag_security(chip: str, data1: int, data2: int, *, source: str) -> dict:
    """admit_security's evidence from EFUSE_RD_REPEAT_DATA1/2_REG read over JTAG (_decode);
    ValueError for a chip outside JTAG_EFUSE or a value that is not a 32-bit word."""
    if chip not in JTAG_EFUSE:
        raise ValueError(f'{chip}: no checked eFuse base for a JTAG security read (JTAG_EFUSE)')
    if not all(_int(v) and 0 <= v < 1 << 32 for v in (data1, data2)):
        raise ValueError(f'eFuse words {data1!r}, {data2!r}: want 32-bit values')
    count, secure = (data1 >> 18) & 7, (data2 >> 20) & 1
    return {**_decode(count, secure),
            'source': f'{source}: EFUSE_RD_REPEAT_DATA1 {data1:#010x} (SPI_BOOT_CRYPT_CNT {count:#x}), '
                      f'EFUSE_RD_REPEAT_DATA2 {data2:#010x} (SECURE_BOOT_EN {secure})'}


def _read_security_jtag(s, chip, into: dict) -> None:
    """The halted chip's evidence into `into`; a failed read or a refused reading ends the work."""
    answer = s.check(f'read_memory {JTAG_EFUSE[chip] + 0x34:#x} 32 2')
    try:
        data1, data2 = (int(w, 16) for w in answer.split())
        into.update(jtag_security(chip, data1, data2, source=f'openocd JTAG read after reset init on {s.serial}'))
        admit_security(into)
    except ValueError as e:
        raise _Stop(f'security read {answer!r}: {e}', end=True) from None


SECURITY_SETTLE = 2.0      # s run_tracked waits for the security read's descendants once its child ended
SECURITY_STATE = 'security-ops'


def _ahead_marker(state):
    """(fd, path) of a new marker in run_tracked state dir `state`, flocked for as long as the fd is
    open (never inherited), for a write-ahead entry's `aheadLock`. Not named `hil_op_`, so
    recheck_dir never reads it: a lock-only hil_op_ file means a supervisor died starting."""
    path = os.path.join(state, f'ahead_{secrets.token_hex(8)}.lock')
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        os.fchmod(fd, 0o644)          # umask-proof
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return fd, path


def _drop_marker(marker):
    if marker is not None:
        with contextlib.suppress(OSError):
            os.unlink(marker[1])
        with contextlib.suppress(OSError):
            os.close(marker[0])


def read_security(serial: str, *, chip: str, workdir, timeout, retains_lock=False, esptool: str = 'esptool',
                  run=None, baud: int = ESP_BAUD, ops=(), reap_grace=None, verbose=False, quiet=False):
    """Read the security state of the chip behind the USJ with `serial` before an openocd_esp
    flash: one esptool_session.py child, under the interpreter of `esptool` (hil_flash
    tool_python), on usj_tty(serial), that reads GET_SECURITY_INFO and the eFuses on the ROM
    loader, then hard-resets the chip out of it, run through `run` (hil_flash's), which must report
    the child's cleanup as hil_process.run_tracked does (a plain run_cmd's `unknown` is refused), by
    default run_tracked with SECURITY_SETTLE and its state in `workdir`'s SECURITY_STATE dir,
    which outlives the call while a receipt names it. Refused, before any board access, as
    `refusal(retains_lock=)` refuses and for a chip not in SECURITY_CHIPS. Returns hil_flash's
    Operation of the child with `security`, security_evidence's dict, and `serial`, only once the child is
    proven ended (cleanup `done`): an openocd session started beside a survivor would share the
    USJ with it. Otherwise, as for a failed child or evidence that is unknown or contradictory,
    it raises carrying `.operation`, its cleanup and receipts, and lists what the child left in
    the serial's pending record (pending), which refuses every later access until it ends.

    `ops`: esptool_session.py read or md5 ops run in the same session after the security read,
    so a caller's snapshot of the flash takes no second session; their results are the
    Operation's `results`. `reap_grace`, `verbose` and `quiet` (no COMMAND FAILED banner, for a
    caller that reports the failure itself) go to the default run_tracked. Refused too while the
    serial's pending record lists an operation not proven ended (pending_refusal). SIGINT and
    SIGTERM reach the child's run but are held from its end until what it left is listed
    (hil_process.InterruptHold), then delivered: an interrupt never unwinds past an unlisted child."""
    _admit_session(retains_lock)
    _security_chip(chip)
    ops = list(ops)
    if not all(isinstance(o, dict) and o.get('op') in ('read', 'md5') for o in ops):
        raise ValueError(f'ops {ops!r:.200}: only esptool_session read and md5 ops follow the security read')
    _refuse_pending(serial)
    tty, python = usj_tty(serial), hil_flash.tool_python(esptool)
    what = f'read_security on {tty}'
    ahead = marker = None
    hold, op = hil_process.InterruptHold(), None
    try:
        if run is None:
            state = hil_process.state_dir(_workdir(workdir), SECURITY_STATE)
            grace = {} if reap_grace is None else {'reap_grace': reap_grace}
            # write-ahead: the state dir is listed before the child starts in it, so a SIGKILL from here
            # on leaves it refusing until recheck_dir finds every operation there done; withdrawn once
            # the child's own receipt is listed (_held_run). Until then the marker's flock keeps it
            # from reading done while the dir is still empty.
            marker = _ahead_marker(state)
            ahead = {'stateDir': state, 'what': what, 'aheadLock': marker[1]}
            pending(serial).add([{'receipt': ahead}])

            def run(cmd, cwd=None, **kw):
                return hil_process.run_tracked(cmd, cwd, settle=SECURITY_SETTLE, state_dir=state, verbose=verbose,
                                               quiet=quiet, **grace, **kw)
        with tempfile.TemporaryDirectory(prefix='hil_security_', dir=_workdir(workdir)) as td:
            ops_file = os.path.join(td, 'ops.json')
            with open(ops_file, 'w') as f:
                json.dump([{'op': 'security'}, *ops], f)
            argv = [python, '-B', ESPTOOL_SESSION, '--port', tty, '--chip', chip, '--baud', str(baud),
                    '--after', 'hard-reset', ops_file]
            attempts = []
            op = _held_run(hold, serial, what,
                           lambda: hil_flash._once(run, argv, attempts, env=dict(hil_flash.ESPTOOL_ENV), timeout=timeout),
                           lambda: hil_flash.Operation(attempts) if attempts else None, ahead=ahead)
    except BaseException as e:
        op = getattr(e, 'operation', None) or op
        raise
    finally:
        try:
            _drop_marker(marker)
        finally:
            _release(hold, op)
    try:
        if op.cleanup != 'done':
            raise RuntimeError(f'esptool_session on {tty}: cleanup {op.cleanup}, its child is not proven ended')
        lines = hil_process.cmd_stdout_text(op.stdout).strip().splitlines()
        try:
            out = json.loads(lines[-1]) if lines else None
        except ValueError:
            out = None
        if op.returncode != 0 or not isinstance(out, dict) or out.get('ok') is not True:
            raise RuntimeError(f'esptool_session on {tty} (rc {op.returncode}): '
                               f'{out.get("error") if isinstance(out, dict) else "no result line"}')
        results = out.get('results')
        if not isinstance(results, list) or len(results) != 1 + len(ops):
            raise RuntimeError(f'esptool_session on {tty}: results {results!r:.300}, want the security op\'s and '
                               f'{len(ops)} more')
        op.results = tuple(results[1:])
        op.security = security_evidence(results[0], chip=chip,
                                        source=f'esptool {out.get("esptool")} on {tty}, USJ {serial}, ROM loader')
        op.serial = serial
    except Exception as e:      # every parse failure carries the child's operation, its cleanup and receipt
        e.operation = op
        raise
    return op


# flash_args options esptool applies to an image header as it writes; any other (--encrypt...) is refused
_HEADER_OPTIONS = {f'--flash{sep}{key}' for sep in '-_' for key in ('mode', 'freq', 'size')}


def segments_from_flash_args(build_dir, chip: str, *, timeout, flash_args: str | None = None, run=None,
                             esptool: str = 'esptool') -> list:
    """The ordered {offset, file, size, sha256} segments esptool's write_flash would write from
    an ESP-IDF build's flash_args (`flash_args`, the file's text a caller already checked, else
    read from `build_dir`), for flash_openocd_esp. `chip` must be the build's IDF_TARGET
    (config.env). openocd writes each file as it is, while esptool rewrites an image header to
    the options' flash mode, frequency and size: `esptool merge-bin` with the same options, run
    through `run` (hil_flash's), must reproduce every file's bytes at its offset, or the build
    is refused. The sha256 binds those checked bytes to what flash_openocd_esp admits."""
    build = os.path.abspath(build_dir)
    try:
        with open(os.path.join(build, 'config.env')) as f:
            target = json.load(f).get('IDF_TARGET')
        text = flash_args if flash_args is not None else open(os.path.join(build, 'flash_args')).read()
    except (OSError, ValueError, AttributeError) as e:
        raise ValueError(f'{build}: {e}') from None
    if target != chip:
        raise ValueError(f'{build} is built for {target!r}, not {chip!r}')
    given, pairs = hil_flash.flash_args_tokens(text)
    options = []
    for opt, value in given:
        if opt.split('=', 1)[0] not in _HEADER_OPTIONS:
            raise ValueError(f'flash_args option {opt} is not one openocd_esp applies')
        if '=' not in opt:
            if value is None:
                raise ValueError(f'flash_args option {opt} has no value')
            opt = f'{opt}={value}'
        options.append(opt)
    if pairs is None:
        raise ValueError(f'{build} flash_args: want "<offset> <file>" pairs after the options')
    segments, files = [], []
    for offset, name in pairs:
        path = os.path.join(build, name)
        try:
            with open(path, 'rb') as f:
                data = f.read()
            segments.append({'offset': int(offset, 0), 'file': path, 'size': len(data),
                             'sha256': hashlib.sha256(data).hexdigest()})
        except (OSError, ValueError) as e:
            raise ValueError(f'{build} flash_args {offset} {name}: {e}') from None
        files.append(data)
    with tempfile.TemporaryDirectory(prefix='hil_merge_') as td:
        merged = os.path.join(td, 'merged.bin')
        argv = hil_flash.esptool_argv(esptool, '--chip', chip, 'merge-bin', '-o', merged, *options,
                                      *(x for seg in segments for x in (hex(seg['offset']), seg['file'])))
        op = hil_flash._once(run, argv, cwd=build, env=dict(hil_flash.ESPTOOL_ENV), timeout=timeout)
        try:
            with open(merged, 'rb') as f:
                image = f.read()     # raw, from offset 0 (merge-bin's default --target-offset)
        except OSError:
            image = None
    if op.returncode != 0 or image is None:
        e = RuntimeError(f'esptool merge-bin exited {op.returncode}: what write_flash would write is not known')
        e.operation = op
        raise e
    for seg, data in zip(segments, files):
        if image[seg['offset']:seg['offset'] + seg['size']] != data:
            raise ValueError(f"esptool would rewrite {seg['file']} at 0x{seg['offset']:x} (its header differs from "
                             f"the flash_args settings); openocd_esp programs files as they are")
    return segments


_BANK_RE = re.compile(r'name\s+\{([^}]*)\}\s+driver\s+(\S+)\s+base\s+(0x[0-9a-fA-F]+)\s+size\s+(0x[0-9a-fA-F]+)')


def _bank0(listing: str) -> dict:
    # `flash list` (tcl.c:1454-1475); bank 0 is the whole flash, which verify_bank_hash 0 and
    # read_bank 0 use (esp_common.cfg configure_esp_flash_bank)
    m = _BANK_RE.search(listing)
    if not m or not m[1].endswith('.flash') or int(m[3], 16) != 0 or not int(m[4], 16) \
            or int(m[4], 16) % SECTOR:
        raise _Stop(f'flash bank 0 is not a probed whole-flash bank: {listing[:200]!r}', end=True)
    return {'name': m[1], 'driver': m[2], 'size': int(m[4], 16)}


RESET_INIT_ATTEMPTS = 3
_TARGET_RE = re.compile(r'[A-Za-z0-9_.]+')     # a target name reaches Tcl unquoted


def _reset_init(s):
    """A `reset init` with no failed event hook, within RESET_INIT_ATTEMPTS; nothing is written yet."""
    for _ in range(RESET_INIT_ATTEMPTS):
        ok, answer = s.ask('reset init')
        if ok:
            return
    raise _Stop(f"'reset init' failed {RESET_INIT_ATTEMPTS} times, last: {answer}", end=True)


def _write_setup(s) -> dict:
    """program_esp's setup after its reset (esp_common.cfg:621-652) with this backend's options:
    no work-area backup, no compression, plaintext, flash clock boost on. Returns each target's
    saved -work-area-backup."""
    names = s.check('target names').split()
    if not names or not all(_TARGET_RE.fullmatch(n) for n in names):
        raise _Stop(f'target names {names!r}: want names of letters, digits, _ and .', end=True)
    saved = {}
    for tgt in names:
        saved[tgt] = s.check(f'{tgt} cget -work-area-backup')
        if saved[tgt] not in ('0', '1'):
            raise _Stop(f'{tgt} -work-area-backup is {saved[tgt]!r}, not 0 or 1', end=True)
        s.check(f'{tgt} configure -work-area-backup 0')
    for cmd in ('esp compression off', 'esp encrypt_binary no', 'esp flash_stub_clock_boost on'):
        s.check(cmd)
    return saved


def _program(s, rec):
    """program_esp's checks, write and verify of one segment (esp_common.cfg:577-579, 663-669):
    `check_image_revision`, `flash write_image erase`, `esp verify_bank_hash`, on the session's
    copy and with no reset. `program` is attached once a command has returned and holds the last
    answer and the log of every command that returned; `ok` and `verified` turn true only once
    the verify passed."""
    copy, offset = rec['copy'], f"0x{rec['offset']:x}"
    program = {'ok': False, 'answer': '', 'log': [], 'verified': False}
    for name, cmd in (('check_image_revision', f'check_image_revision {{{copy}}} 0'),
                      ('flash write_image erase', f'flash write_image erase {{{copy}}} {offset}'),
                      ('esp verify_bank_hash', f'esp verify_bank_hash 0 {{{copy}}} {offset}')):
        ok, program['answer'] = s.ask(cmd)
        program['log'] += s.steps[-1]['log']
        rec['program'] = program
        if not ok:
            raise _Stop(f"programming {rec['file']} at {offset} failed at {name!r}: {program['answer']}", end=True)
    program['ok'] = program['verified'] = True


def flash_openocd_esp(flasher: dict, segments, *, security=None, workdir, timeout, openocd=None, retains_lock=False):
    """Program `segments` in order, each verified, stopping at the first failure, then read every
    segment back with `flash read_bank` and compare it byte for byte with the bytes admitted. One
    managed session (module docstring) within `timeout` seconds, files in a new directory under
    `workdir`. The chip must not sit in its ROM loader (the `hil` skill's Flashers).

    `security` is read_security's Operation of the flasher's USJ (its `serial` the `uid`; another
    USJ's read is refused before any access): its child proven ended (cleanup `done`) and its
    `security` evidence that flash encryption and secure boot are off (admit_security), recorded
    as `session['security']`. A bare evidence dict is refused, as it proves no child ended: an
    openocd session started beside a surviving esptool would share the USJ with it (#213).
    Refused too while the USJ's pending record lists an operation not proven ended; a session
    this flash leaves pending is listed there (pending).
    `retains_lock=True` is the caller's declaration that it holds the board lock through the
    operation and logs a session left pending (refusal); without it the flash is refused.

    Nothing is written without a `reset init` whose event hooks all passed, within
    RESET_INIT_ATTEMPTS (_reset_init), nor a segment whose erased sectors leave bank 0; no reset
    runs between that reset and the last write (_write_setup, _program). Returns hil_flash's
    Operation, with `segments`: per segment its offset, file, size, erased range, sha256, `copy`
    (the session's copy of the admitted bytes, the file programmed), `program` once attempted
    (_program) and `readBack` (file, length, match, firstMismatch). Refusals raise ValueError
    or RuntimeError before anything starts.

    An FTDI route (is_ftdi) takes no `security`: its ROM loader is out of reach, so the session
    reads EFUSE_RD_REPEAT_DATA1/2 over JTAG after its `reset init` (_read_security_jtag) and
    writes nothing unless admit_security admits that evidence, recorded as `session['security']`."""
    _admit_session(retains_lock)
    chip, cfgs = admit(flasher)
    ftdi = _ftdi_route(cfgs)
    if ftdi:
        if security is not None:
            raise ValueError(f'FTDI route {flasher.get("uid")!r} takes no security: it reads the eFuses itself')
        security = {}             # filled in session, a refused reading included
    else:
        if getattr(security, 'serial', None) != flasher.get('uid'):
            raise ValueError(f'security read of USJ {getattr(security, "serial", None)!r}: want read_security\'s '
                             f'Operation of the flashed USJ {flasher.get("uid")!r}')
        security = admit_read(security)
    admitted = admit_segments(segments)
    records = [rec for rec, _ in admitted]

    def work(s):
        # each write step reopens its file: program a private copy, so an input replaced after
        # admission cannot write past the checked erase range
        try:
            for i, (rec, data) in enumerate(admitted):
                rec['copy'] = os.path.join(s.out, f'segment_{i}_0x{rec["offset"]:x}.bin')
                with open(rec['copy'], 'xb') as f:
                    f.write(data)
        except OSError as e:
            raise _Stop(f'copying the admitted segments: {e}', end=True) from None
        _reset_init(s)
        if ftdi:
            _read_security_jtag(s, chip, security)
        s.check('flash probe 0')
        bank = _bank0(s.check('flash list'))
        for rec in records:
            if rec['erase'][1] > bank['size']:
                raise _Stop(f"segment {rec['file']} at 0x{rec['offset']:x} leaves bank {bank['name']} "
                            f"(0x{bank['size']:x} bytes)", end=True)
        saved = _write_setup(s)
        for rec in records:
            _program(s, rec)
        # each target its own value: configure_esp_workarea_backups's `incr $index` never advances
        for tgt, value in saved.items():
            s.check(f'{tgt} configure -work-area-backup {value}')
        for i, (rec, data) in enumerate(admitted):
            # esp_algo_flash_read refuses an unaligned offset (esp_flash.c:986-989); the length is
            # rounded up to 4 and only the segment's own bytes compared
            length = -(-rec['size'] // 4) * 4
            path = os.path.join(s.out, f'readback_{i}_0x{rec["offset"]:x}.bin')
            rec['readBack'] = {'file': path, 'length': length, 'match': False, 'firstMismatch': None}
            s.check(f"flash read_bank 0 {{{path}}} 0x{rec['offset']:x} {length}")
            with open(path, 'rb') as f:
                got = f.read()
            diff = None
            if got[:rec['size']] != data:
                diff = next((j for j, (a, b) in enumerate(zip(got, data)) if a != b), min(len(got), rec['size']))
            elif len(got) != length:
                diff = rec['size']
            rec['readBack'].update(match=diff is None, firstMismatch=diff)
            if diff is not None:
                raise _Stop(f"read-back of {rec['file']} at 0x{rec['offset']:x} differs at +0x{diff:x}", end=True)

    return _latched(flasher, work, workdir=workdir, timeout=timeout, openocd=openocd, record={'security': security},
                    segments=tuple(records))


def reset_openocd_esp(flasher: dict, *, workdir, timeout, openocd=None, retains_lock=False):
    """Reset and run the chip through a managed session: init within `timeout` seconds, then the
    reviewed end, `reset run` and a confirmed shutdown within CLEANUP_TIMEOUT. init examines the
    cores, which panics a running app built with the end-of-stack watchpoint; the reset run
    that follows reboots it. An init or a reset run that failed, a failed event hook included,
    leaves the session pending instead. Refused without `retains_lock=True` (refusal).
    Returns hil_flash's Operation, as flash_openocd_esp without `segments`."""
    _admit_session(retains_lock)
    return _latched(flasher, lambda s: None, workdir=workdir, timeout=timeout, openocd=openocd)


def admit_read(read) -> dict:
    """The admitted evidence of read_security's Operation `read`: refused unless its child is
    proven ended (cleanup `done`) and its `security` passes admit_security."""
    if isinstance(read, dict) or not hasattr(read, 'security') or not hasattr(read, 'cleanup'):
        raise ValueError(f'security {type(read).__name__}: want read_security\'s Operation, whose child is proven '
                         f'ended; bare evidence proves no child ended, and programming is refused')
    if read.cleanup != 'done':
        raise RuntimeError(f'the security read\'s cleanup is {read.cleanup}: its child is not proven ended')
    return admit_security(read.security)


def _held_run(hold, serial, what, work, partial, segments=None, ahead=None):
    """work()'s Operation, with what it left listed under `serial` (latch), a raised one's
    included. SIGINT and SIGTERM reach work() through `hold` (hil_process.InterruptHold) and are
    deferred again from the first instruction after it, so none unwinds before the latch; the
    caller's release() delivers them. An exception without `.operation` (one that landed after
    work() had its result, before it returned) takes partial(), the Operation work() recorded
    so far, or None. A latch that fails raises carrying the Operation (latch). `ahead`, a
    write-ahead entry's receipt, is withdrawn once the Operation is listed: from there its own
    receipts stand for it. A returned or raised Operation carries `segments` when given, before
    its latch can fail."""
    try:
        try:
            hold.deliver()
            op = work()
        finally:
            hold.deferring = True       # an attribute store, no interrupt check: deferred from here
            hold.rearm()
    except BaseException as e:
        if getattr(e, 'operation', None) is None and (found := partial()) is not None:
            e.operation = found
        if (failed := getattr(e, 'operation', None)) is not None and segments is not None:
            failed.segments = segments
        latch(serial, failed, what)
        if failed is not None:
            _withdraw_ahead(serial, ahead)
        raise
    if segments is not None:
        op.segments = segments
    latch(serial, op, what)
    _withdraw_ahead(serial, ahead)
    if op.cleanup == 'done':
        pending_refusal(serial)         # clears any entry since ended, its own if cleanup could not withdraw it
    return op


def _withdraw_ahead(serial, ahead):
    """Withdraw write-ahead entry `ahead` (None: none), keeping it when the record cannot be
    changed: it then still refuses until it ends."""
    if ahead is not None:
        with contextlib.suppress(OSError, hil_lock.PendingRefused):
            pending(serial).withdraw(ahead)


def _release(hold, op):
    """hold.release(); a signal it delivers carries `op`, the Operation so far, unless it has one."""
    try:
        hold.release()
    except BaseException as late:
        if op is not None and getattr(late, 'operation', None) is None:
            late.operation = op
        raise


def _latched(flasher, work, *, segments=None, **kw):
    """_run once the USJ's pending record lists nothing open, listing what the session leaves
    pending there, a raised one included, with interrupts and the session's receipt lock held
    until it is listed (_held_run).
    The Operation carries `segments` when given."""
    admit(flasher)
    serial = flasher['uid']
    _refuse_pending(serial)
    hold, box, op = hil_process.InterruptHold(), [], None
    try:
        op = _held_run(hold, serial, f'openocd_esp on probe {serial}', lambda: _run(flasher, work, box=box, **kw),
                       lambda: getattr(box[0], 'finished', None) if box else None, segments)
        return op
    except BaseException as e:
        op = getattr(e, 'operation', None) or op
        raise
    finally:
        if box:
            box[0].release()        # from here `end` may own the receipt: its session is listed, or held (latch)
        _release(hold, op)


# -------------------------------------------------------------
# Ending a pending session
# -------------------------------------------------------------
END_TIMEOUT = 60
_RECEIPT_KEYS = ('pid', 'startTime', 'argv', 'ports', 'token', 'log', 'closed', 'init', 'submitted')
NEEDS_RECOVERY = 'the board stays held and needs a separately reviewed recovery'


def _exited(pidfd, deadline) -> bool:
    """Whether the identified process exited by the deadline: only its pidfd turning readable
    (POLLIN at exit, pidfd_open(2)) counts; any other poll result is no evidence."""
    poller = select.poll()
    poller.register(pidfd, select.POLLIN)
    return any(ev & select.POLLIN for _, ev in poller.poll(max(deadline - time.monotonic(), 0) * 1000))


def end_session(receipt: str, *, timeout: float = END_TIMEOUT) -> tuple:
    """(rc, result) of ending the pending session a receipt names within `timeout` seconds (the
    `hil` skill's Flashers has the caller's contract): 0 ended or already closed after the
    reviewed end, 1 refused or failed with the receipt kept. OSError or ValueError for an
    unreadable or malformed receipt; an interrupt propagates with the receipt kept.

    Invariants: the receipt's lock is held throughout and the receipt read only once it is
    taken, so the session has finalized and no other `end` runs. The process is pinned by a
    pidfd, the only accepted evidence of its exit. `hil_done` must equal `submitted` before
    anything changes the target: an answer alone is no proof, since the server reads a
    connection 256 bytes at a time (tcl_server.c:172-176) and services connections in turn
    (server.c:572-590), so an older command still unread on a dropped connection could run
    after a new connection's, and one still running holds the server, so the query times out."""
    deadline = time.monotonic() + timeout
    os.stat(receipt)
    while True:
        hold, lock = hil_process.InterruptHold(), None
        try:
            lock = _lock(receipt)
            if lock is not None:
                held, hold = hold, None
                held.release()             # an interrupt that arrived meanwhile raises inside this try
                rc, result = _end_owned(receipt, deadline)
                if rc == 0:
                    _retire(result, deadline)
                return rc, result
        finally:
            if hold is not None:
                hold.release()
            if lock is not None:
                os.close(lock)
        if time.monotonic() >= deadline:
            return 1, {'mode': 'end', 'receipt': receipt, 'outcome': 'refused',
                       'error': 'the session still holds the receipt lock: it is still the owner; nothing sent'}
        time.sleep(0.05)


def _withdraw_own(serial, receipt, deadline=None):
    """Withdraw every entry of `serial`'s record naming `receipt` by any path (a session's workdir may be given through
    a symlink) (#620): None, or why the record kept them, where they refuse as before. With a monotonic `deadline`,
    a record mutex held past it keeps them too."""
    real = os.path.realpath(receipt)

    def wait():
        return None if deadline is None else max(deadline - time.monotonic(), 0)
    try:
        record = pending(serial)
        sessions = record.read(wait())
        if sessions is None:
            return f'{record} is unreadable: kept as it is'
        for e in sessions:
            if isinstance(e['receipt'], str) and os.path.realpath(e['receipt']) == real:
                record.withdraw(e['receipt'], wait())
    except (OSError, ValueError, hil_lock.PendingRefused) as e:
        return str(e)
    return None


def _retire(result, deadline):
    """An ended session's entry withdrawn from its probe's pending record by `deadline`, the receipt's lock still held:
    result's `withdrawn` (no entry names it now) and, when not, `withdrawError`. The end itself stands."""
    serial = result['serial']
    why = (_withdraw_own(serial, result['receipt'], deadline) if isinstance(serial, str) else
           'the receipt names no probe serial (an older receipt): its entry clears with '
           '`hil_openocd_esp.py pending --serial <serial>`')
    result['withdrawn'] = why is None
    if why:
        result['withdrawError'] = why


def _end_owned(receipt, deadline) -> tuple:
    with open(receipt) as f:
        rec = json.load(f)
    if not isinstance(rec, dict) or rec.get('tool') != 'hil_openocd_esp' or any(k not in rec for k in _RECEIPT_KEYS):
        raise ValueError('not a hil_openocd_esp session receipt')
    result = {'mode': 'end', 'receipt': receipt, 'pid': rec['pid'], 'serial': rec.get('serial')}

    def stop(outcome, why):
        result.update(outcome=outcome, error=why)
        return 1, result

    if rec['closed']:
        if session_state(rec) == 'ended':       # the pending record's reading, so `end` withdraws only what it clears
            result['outcome'] = 'alreadyEnded'
            return 0, result
        return stop('refused', f"closed {rec['closed']!r} with cleanup {rec.get('cleanup')!r}, which the pending "
                               f'record does not read as the reviewed end: {NEEDS_RECOVERY}')
    if not esp_session.same_process(rec):
        return stop('refused', f"process {rec['pid']} is not the openocd this receipt names (gone or another "
                               f'process): nothing sent; {NEEDS_RECOVERY}')
    pidfd = tcl = None
    try:
        pidfd_open = getattr(os, 'pidfd_open', None)
        if pidfd_open is None:
            return stop('refused', f'no pidfd here, so the exit could not be confirmed: nothing sent; {NEEDS_RECOVERY}')
        try:
            pidfd = pidfd_open(rec['pid'])
        except ProcessLookupError:
            return stop('refused', f"process {rec['pid']} exited: nothing sent; {NEEDS_RECOVERY}")
        except OSError as e:
            return stop('refused', f'pidfd_open: {e}, so the exit could not be confirmed: nothing sent; '
                                   f'{NEEDS_RECOVERY}')
        if not esp_session.same_process(rec):        # the pidfd now names the identified process
            return stop('refused', f"process {rec['pid']} changed while it was identified: nothing sent")
        if rec['init'] is None and rec['submitted'] == 0:
            return _end_uninitialised(receipt, rec, pidfd, deadline, result, stop)
        if rec['init'] != 'ok':
            return stop('refused', f"init {rec['init']}: the ordinary end (reset run, shutdown) is refused after a "
                                   f'failed or unproven init; {NEEDS_RECOVERY}')
        tcl = esp_session.Tcl(rec['ports'][2], rec['token'], deadline=deadline)
        done = tcl(DONE_QUERY)
        result['done'] = done
        if done != str(rec['submitted']):
            return stop('refused', f"command #{rec['submitted']} is not known to have run (the server has run "
                                   f"#{done or 'none'}): nothing sent; rerun later")
        rec['submitted'] += 1
        esp_session.write_receipt(receipt, rec)
        mark = esp_session.size_of(rec['log']) or 0
        answer = tcl(_wrap('reset run', rec['submitted']))
        result['resetRun'] = answer
        lines, events = _log_since(rec['log'], mark)
        if events:
            result['events'] = events
        if answer.startswith('HIL-ERR') and not events and any(_MODE_REFUSED in ln for ln in lines):
            # init ran on the owner's connection, whose command context alone is in exec mode
            # (server.c copies the context per connection; init sets the copy's mode): this
            # connection may not reset, and the refusal touched nothing. Shutdown alone.
            result['targetReset'] = False
            _shutdown(tcl)
            if not _exited(pidfd, deadline):
                return stop('failed', 'openocd exit not confirmed after shutdown (still running?); rerun end')
            esp_session.write_receipt(receipt, {**rec, 'closed': True, 'cleanup': 'done',
                                    'end': {'resetRun': answer, 'shutdownOnly': "reset refused before 'init' on "
                                            "end's connection; the target is left as the session left it",
                                            'at': time.strftime('%Y-%m-%dT%H:%M:%S%z')}})
            result['outcome'] = 'ended'
            return 0, result
        if not answer.startswith('HIL-OK') or events:
            return stop('failed', f"'reset run' failed: {'; '.join(events) or answer}; {NEEDS_RECOVERY}")
        _shutdown(tcl)
        if not _exited(pidfd, deadline):
            return stop('failed', 'openocd exit not confirmed after shutdown (still running?); rerun end')
        esp_session.write_receipt(receipt, {**rec, 'closed': True, 'cleanup': 'done',
                                'end': {'resetRun': answer, 'at': time.strftime('%Y-%m-%dT%H:%M:%S%z')}})
        result['outcome'] = 'ended'
        return 0, result
    except (OSError, esp_session.ToolError) as e:     # TimeoutError included
        return stop('failed', f'{e}; the receipt is kept')
    finally:
        if tcl is not None:
            tcl.close()
        if pidfd is not None:
            os.close(pidfd)


def _end_uninitialised(receipt, rec, pidfd, deadline, result, stop) -> tuple:
    """End a server its owner left before init (started `noinit`, nothing submitted): no target was
    touched, so `shutdown` alone, once the server proves no command ran, then its exit by pidfd.
    openocd-esp32's shutdown still runs esp_common.cfg's pre-shutdown commands, which try to
    examine the never-initialised targets and only log that they could not."""
    tcl = esp_session.Tcl(rec['ports'][2], rec['token'], deadline=deadline)
    try:
        done = tcl(DONE_QUERY)
        result['done'] = done
        if done != '':
            return stop('refused', f'init was never sent, yet the server has run #{done}: nothing sent; '
                                   f'{NEEDS_RECOVERY}')
        _shutdown(tcl)
    finally:
        tcl.close()
    if not _exited(pidfd, deadline):
        return stop('failed', 'openocd exit not confirmed after shutdown (still running?); rerun end')
    esp_session.write_receipt(receipt, {**rec, 'closed': True, 'cleanup': 'done',
                                        'end': {'shutdownOnly': 'init never sent',
                                                'at': time.strftime('%Y-%m-%dT%H:%M:%S%z')}})
    result['outcome'] = 'ended'
    return 0, result


def main(argv=None):
    p = argparse.ArgumentParser(description='End a pending openocd_esp session from its receipt '
                                            "(end_session), or read or clear a USJ's pending record; "
                                            'one JSON object on stdout.')
    sub = p.add_subparsers(dest='mode', required=True)
    e = sub.add_parser('end', help='reset run and shut down the session a receipt names')
    e.add_argument('--receipt', required=True, metavar='FILE')
    e.add_argument('--timeout', type=float, default=END_TIMEOUT, metavar='S',
                   help=f'one bound on the whole end, in seconds (default {END_TIMEOUT})')
    q = sub.add_parser('pending', help="what a USJ's pending record lists and why access is refused; with --note, "
                                       'clear it after a separately reviewed recovery')
    q.add_argument('--serial', required=True, help='the USJ serial, as the board registry uid')
    q.add_argument('--note', help='the reviewed recovery that proved the listed operations ended')
    a = p.parse_args(argv)
    if a.mode == 'pending':
        try:
            rc, result = pending_main(a.serial, a.note)
        except ValueError as err:
            p.error(f'--serial {a.serial}: {err}')
        print(json.dumps(result))
        return rc
    if not (0 < a.timeout < float('inf')):
        p.error('--timeout must be a finite positive number of seconds')
    try:
        rc, result = end_session(a.receipt, timeout=a.timeout)
    except (OSError, ValueError) as err:
        p.error(f'--receipt {a.receipt}: {err}')
    except KeyboardInterrupt:
        rc, result = 1, {'mode': 'end', 'receipt': a.receipt, 'outcome': 'failed',
                         'error': 'interrupted; the receipt is kept'}
    print(json.dumps(result))
    return rc


if __name__ == '__main__':
    sys.exit(main())
