#!/usr/bin/env python3
"""The Arduino HIL harness mechanics a library's HIL contract runs (agentrc `arduino` skill). Linux only.

A library's `hil_test.py` is its profile: it defines the names below, keeps its own entry point and calls
run(profile, argv), loading this file from the pinned agentrc (its `agentrc_pin.py`). One profile per process
(bind()).

  ROOT                  the library checkout (Path)
  BUILD                 the library's build profile (its check_build module; agentrc arduino_build.py)
  TESTS                 {test: the sketch name (its dir's basename, a named build's name) it runs}
  ROLE_TESTS            {role: (tests a board of that role may run)}
  RESTORE_TEST          {role: the test that checks the role's restoration sketch (the first HIL sketch)}
  TEST_FUNCS            {device test: fn(dev, nonce, deadline, tracker, run_dir, board) -> (ok, detail)}
  CORE_TESTS            optional (feature 'battery'): {device test: (kind, stack)}, a test of the shared core battery
                        below in place of a TEST_FUNCS entry; kind 'cdc' or 'timing', stack the INFO stack= it expects
  REPORT_SCHEMA         the run report's schema name
  check_board(name, entry, path)   optional: the library's roster checks; raise Refused
  step_host(name, board, image, test, run_dir, tracker)  required when a roster board has role host

The usage, exits and report are the library's HIL SKILL.md; the shared rules are agentrc's `hil` and `arduino`
skills. Locks and the board's cleanup log are agentrc's `hil_lock.py`, the same for every library, so two libraries
on one physical board exclude each other. A run or commission is one hil_lock.board_task, whose busy check is
hil_flash.probe_users on the board's probe: its lock ends with it, on its cleanup verdict, a failed cleanup logged
(agentrc#464). A session command under the caller's hold takes the hold's session mutex and runs the same busy check
itself. PENDING_KIND names the pending-session record an older engine kept: reported, never a refusal.

The core battery (an Arduino core's shared host side, agentrc#488) talks to a HIL sketch over the DUT's USB CDC, one
command line out and one reply line back carrying the command's nonce:
  INFO <n>             HIL_INFO <n> stack=<stack> chip=<chip> f_cpu=<hz> [k=v...]
  ECHO <n> <len><bytes>  the bytes back, then HIL_RESULT <n> echo PASS len=<len> crc=<crc32, 8 hex>
  TIME <n>             HIL_RESULT <n> time PASS ms=<millis()> us=<micros()>
  DELAY <n> <ms>       HIL_RESULT <n> delay PASS us=<micros() across delay(ms)>
Its constants are the profile's, each optional: ECHO_LENGTHS (default 1, 63, 64, 65, 1000), TIMING_SPAN (3.0 s),
DELAY_MS (1000), TIMING_TOLERANCE (0.01, a coarse functional bound, no clock-accuracy claim) and INFO_DETAIL
(INFO fields a timing detail also names). The board's chip is its BUILD.BOARDS `chip`, else its `family`.
A core-only test reuses the pieces: core_session(), core_info_problem(), core_timed(), core_timing_check().
"""

import argparse
import contextlib
import functools
import glob
import hashlib
import importlib.util
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath

HERE = os.path.dirname(os.path.abspath(__file__))
LOCK_SCRIPT = 'skills/hil/scripts/hil_lock.py'
SCRIPTS = (LOCK_SCRIPT, 'skills/hil/scripts/hil_flash.py', 'skills/hil/scripts/hil_process.py',
           'skills/hil/scripts/hil_report_core.py', 'skills/hil/scripts/usb_observe.py',
           'skills/hil/scripts/hil_openocd_esp.py')
FILES = ('skills/arduino/scripts/arduino_build.py', 'skills/hil/boards.json', 'skills/hil/scripts/agentrc_source.py',
         'skills/hil/scripts/esptool_session.py', 'skills/hil/scripts/hil_boards.py', 'skills/hil/scripts/hil_flash.py',
         'skills/hil/scripts/hil_load.py',
         'skills/hil/scripts/hil_lock.py', 'skills/hil/scripts/hil_openocd_esp.py',
         'skills/hil/scripts/openocd_esp_route.py',
         'skills/hil/scripts/hil_openocd_esp_receipt.py', 'skills/hil/scripts/hil_process.py',
         'skills/hil/scripts/hil_report_core.py', 'skills/hil/scripts/hil_report_notice.py',
         'skills/hil/scripts/pyocd/run_pyocd.py', 'skills/hil/scripts/pyocd/user_script.py',
         'skills/hil/scripts/usb_observe.py', 'skills/target-debug/scripts/esp_session.py')
DETACH_WAIT = 5
FLASH_TIMEOUT, VERIFY_TIMEOUT, ENUM_TIMEOUT, TEST_TIMEOUT, SETTLE = 120, 60, 20, 30, 2
CONSOLE_MAX = 120   # one console capture, seconds
BOARD_BUDGET = 900
EXEC_MAX = 600   # one session exec or gdb child
NOT_HELD = 3   # a readable holder record shows no live hold under the caller's reason
RELEASE_FAILED = 5   # restore --release: the hold may still stand
RESTORE_FAILED = 6   # restore --release: the restore failed or was refused, the hold released
GDB_SERVER = ['-c', 'gdb port pipe', '-c', 'gdb memory_map disable', '-c', 'gdb breakpoint_override hard']
# An RP2040/RP2350 SMP resume restores core1 only after each core is polled (target-debug gdb.md; verified on the
# Pico and Pico 2: rp2350.cfg makes cm0/cm1 an smp pair by default, and a bare resume left cm1 halted)
SMP_DETACH_RESUME = '{ foreach u [target names] { $u arp_poll }; resume }'
GDB_DETACH_RESUME = {'target/rp2040.cfg': SMP_DETACH_RESUME, 'target/rp2350.cfg': SMP_DETACH_RESUME}   # by debug cfg
# Espressif's gdb per chip whose datasheet names its core, Xtensa or RISC-V (hil-farm-setup farm.toml installs them):
# gdb-multiarch has no Xtensa ESP target
ESP_GDB = {'esp32': 'xtensa-esp32-elf-gdb', 'esp32s2': 'xtensa-esp32s2-elf-gdb', 'esp32s3': 'xtensa-esp32s3-elf-gdb',
           'esp32c3': 'riscv32-esp-elf-gdb', 'esp32c6': 'riscv32-esp-elf-gdb', 'esp32p4': 'riscv32-esp-elf-gdb'}
# Probe commands, by the openocd flasher's target cfg, that take the DUT off the bus before a flash or console reset.
# A probe reset leaves the RP2040/RP2350 USB controller out of reset, and a USB stack's init resets and reconnects it
# within microseconds, so without this the host never sees the new image arrive: clear SIE_CTRL.PULLUP_EN
# (USBCTRL_REGS_BASE 0x50110000 + 0x4c, bit 16) through its atomic clear alias (+0x3000). RP2040 datasheet 2.1.2,
# 4.1.4 (SIE_CTRL); RP2350 datasheet 2.1.3, 12.7.5 (same layout).
DETACH = {'target/rp2040.cfg': ['mww 0x5011304c 0x00010000'], 'target/rp2350.cfg': ['mww 0x5011304c 0x00010000']}
REAP = 10   # agentrc hil_process.REAP_GRACE, per tracked child
STEP_MAX = VERIFY_TIMEOUT + DETACH_WAIT + FLASH_TIMEOUT + VERIFY_TIMEOUT + ENUM_TIMEOUT + TEST_TIMEOUT + \
    4 * (REAP + SETTLE)
CLEANUP_RESERVE = STEP_MAX   # the restore is one more such step
BASE_MAX = 2 * VERIFY_TIMEOUT   # a base image's check and rewrite before a flash (ensure_base), added per step
PENDING_KIND = 'arduino-hil'   # an older engine's pending-session record, every Arduino library's
# The FQBN menu whose option picks a roster `uids` identity: an ESP32 core's USB stack, TinyUSB on the OTG or the
# USB-Serial/JTAG, which share the S3's one internal PHY (ESP32-S3 TRM 33.3.1, 33.4.1) and report different serials
IDENTITY_MENU = 'USBMode'
# chips whose USB-Serial/JTAG shares the one internal PHY with the OTG TinyUSB takes (ESP32-S3 TRM 33.4.1)
USJ_SHARES_OTG_PHY = ('esp32s3',)


def _hil_load():
    """hil_load.py from this agentrc, the process's one `agentrc_hil_load`."""
    spec = importlib.util.spec_from_file_location('agentrc_hil_load', os.path.join(HERE, '..', '..', 'hil',
                                                                                    'scripts', 'hil_load.py'))
    if spec.name not in sys.modules:
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules.setdefault(spec.name, mod)
    return sys.modules[spec.name].load(spec.name, os.path.realpath(spec.origin))


hil_load = _hil_load()
hil_load.require(__file__, FILES)
B = hil_load.load_file('skills/arduino/scripts/arduino_build.py')
A = argparse.Namespace(lock=hil_load.load_file(SCRIPTS[0]), flash=hil_load.load_file(SCRIPTS[1]),
                       process=hil_load.load_file(SCRIPTS[2]), report=hil_load.load_file(SCRIPTS[3]),
                       usb=hil_load.load_file(SCRIPTS[4]), esp=lambda: hil_load.load_file(SCRIPTS[5]),
                       root=Path(hil_load.ROOT))
P = None   # the bound profile


def bind(profile):
    """Bind the library's HIL profile (and its BUILD profile to arduino_build); a second, different one is refused."""
    global P
    if P is not None and P is not profile:
        raise RuntimeError(f'arduino_hil is bound to another profile ({P.ROOT}), not {profile.ROOT}\'s')
    problems = [f'RESTORE_TEST {r!r} runs {profile.TESTS.get(t)!r}, not the first HIL sketch {first!r}'
                for r in profile.ROLE_TESTS for t in [profile.RESTORE_TEST.get(r)]
                for first in [Path(B.sketch_id(profile.BUILD.HIL_SKETCHES[r][0])).name]
                if profile.TESTS.get(t) != first]
    if set(profile.TESTS) != {t for tests in profile.ROLE_TESTS.values() for t in tests}:
        problems.append('TESTS and the union of ROLE_TESTS name different tests')
    core = getattr(profile, 'CORE_TESTS', {})
    bad = {t: spec for t, spec in core.items() if not (isinstance(spec, tuple) and len(spec) == 2 and
                                                       spec[0] in CORE_KINDS and isinstance(spec[1], str))}
    if bad:
        problems.append(f'CORE_TESTS entries neither (cdc|timing, stack): {bad}')
    if set(core) & set(profile.TEST_FUNCS):
        problems.append(f'CORE_TESTS and TEST_FUNCS both define {sorted(set(core) & set(profile.TEST_FUNCS))}')
    if set(profile.TEST_FUNCS) | set(core) != set(profile.ROLE_TESTS.get('device', ())):
        problems.append('TEST_FUNCS with CORE_TESTS and ROLE_TESTS["device"] name different tests')
    if problems:
        raise RuntimeError(f'{profile.ROOT}: profile tables disagree: {"; ".join(problems)}')
    B.bind(profile.BUILD)
    P = profile
    return sys.modules[__name__]


class Refused(Exception):
    """Refused before any hardware access."""


class NotHeld(Refused):
    """The board's holder record is readable and is no live hold under the caller's reason: exit NOT_HELD."""


class NotAdmitted(Refused):
    """one_session_command refused: another command under the hold runs, or its session mutex is unusable."""


class Unclean(Exception):
    """A child's end is not proven: nothing more may touch the board."""


def emit(obj):
    print(json.dumps(obj), flush=True)


# ---- roster, staged manifest, build record

def role(board):
    return B.role(board)


def restore_sketch(name):
    return Path(B.hil_sketches(name)[0]).name


def load_roster(path):
    try:
        boards = B.rig_roster(path)
    except ValueError as e:
        raise Refused(str(e))
    for name, b in boards.items():
        flasher = b['flasher']['name']
        if flasher not in B.IMAGE_KIND:
            raise Refused(f'roster {path}: {name}: flasher must be one of {sorted(B.IMAGE_KIND)}')
        esp = B.IMAGE_KIND[flasher] == 'esptool'
        if esp != ('chip' in B.P.BOARDS[name]):
            raise Refused(f'roster {path}: {name}: esptool and openocd_esp flash exactly the boards with an ESP chip '
                          'profile')
        if flasher == 'openocd_esp':
            esp_admit(path, name, b['flasher'])
        wrong = set(b.get('arduino', {}).get('tests', [])) - set(P.ROLE_TESTS[role(name)])
        if wrong:
            raise Refused(f'roster {path}: {name}: tests {sorted(wrong)} are not {role(name)} tests')
        if role(name) == 'host' and not getattr(P, 'step_host', None):
            raise Refused(f'roster {path}: {name}: a host board, and this harness has no host step')
        if 'usb_port' in b and not A.usb.BUSPORT_RE.fullmatch(b['usb_port']):
            raise Refused(f'roster {path}: {name}: usb_port {b["usb_port"]!r} is not a sysfs bus port')
        if b.get('no_serial') and 'usb_port' not in b:
            raise Refused(f'roster {path}: {name}: no_serial needs usb_port, the only identity left')
        if esp and 'usb_port' not in b:
            # Arduino on ESP32 enumerates without an iSerial: the DUT is the device at its port
            raise Refused(f'roster {path}: {name}: an {flasher} board needs usb_port')
        uids = b.get('uids')
        if uids is not None:
            if not (isinstance(uids, dict) and uids and
                    all(isinstance(k, str) and k and isinstance(v, str) and v.strip() for k, v in uids.items())):
                raise Refused(f'roster {path}: {name}: uids maps each {IDENTITY_MENU} option to the serial its image '
                              f'enumerates with')
            serials = [v.lower() for v in uids.values()]
            if b.get('no_serial') or len(set(serials)) != len(serials) or b['uid'].lower() not in serials:
                raise Refused(f'roster {path}: {name}: uids must name distinct serials, uid among them, and no '
                              f'no_serial')
        dbg = b.get('debug', {})
        if not isinstance(dbg, dict):
            raise Refused(f'roster {path}: {name}: debug must be an object, or absent for no GDB route')
        tool = dbg.get('tool', 'openocd')
        if tool not in ('openocd', 'openocd-esp32') or (tool == 'openocd-esp32') != ('uid' in dbg):
            raise Refused(f'roster {path}: {name}: debug.tool is openocd, or openocd-esp32 with the debug '
                          f'probe\'s debug.uid')
        chip = B.P.BOARDS[name].get('chip')
        if tool == 'openocd-esp32' and ('vid_pid' in dbg or dbg.get('openocd') != f'-f board/{chip}-builtin.cfg' or
                                        not A.usb.usb_location_ok(dbg.get('usb_port', ''))):
            # the USB-Serial/JTAG is pinned by its bus-port, never by vid_pid
            raise Refused(f'roster {path}: {name}: an openocd-esp32 debug route is "-f board/{chip}-builtin.cfg", '
                          f'debug.uid and debug.usb_port (its bus-port), with no vid_pid')
        if dut_port_debug_mode(b) == '':
            raise Refused(f'roster {path}: {name}: a debug route on the DUT\'s own usb_port needs a uids entry '
                          f'naming debug.uid, the image identity it enumerates under')
        if getattr(P, 'check_board', None):
            P.check_board(name, b, path)
    return boards


def esp_admit(path, name, flasher):
    """An openocd_esp flasher the provider admits, for the chip of the board's profile, named by its serial: a `port:`
    uid (a serial-less FTDI) serves no Arduino board."""
    esp = A.esp()
    try:
        chip, _ = esp.admit(flasher)
    except ValueError as e:
        raise Refused(f'roster {path}: {name}: {e}')
    if esp.is_port_uid(flasher['uid']):
        raise Refused(f'roster {path}: {name}: an openocd_esp flasher is named by its serial here, not '
                      f'{flasher["uid"]!r}')
    if chip != B.P.BOARDS[name]['chip']:
        raise Refused(f'roster {path}: {name}: its openocd_esp route is an {chip}, the board is an '
                      f'{B.P.BOARDS[name]["chip"]}')


def selection(roster, boards, tests):
    """{board: its tests} for -b/-t: the roster's battery, or with -t the named tests of each board's role, boards with
    none dropped; Refused when nothing is left."""
    names = boards or list(roster)
    unknown = [b for b in names if b not in roster]
    if unknown:
        raise Refused(f'not in the roster: {unknown}')
    picked = {b: [t for t in tests if t in P.ROLE_TESTS[role(b)]] if tests else
              roster[b].get('arduino', {}).get('tests', []) for b in names}
    picked = {b: ts for b, ts in picked.items() if ts}
    if not picked:
        raise Refused(f'no selected board runs any of {tests or "its tests"}')
    return picked


def refuse_unsafe_paths(root, files):
    """Refused unless every entry of a manifest's `files` names a digest at a plain path inside `root` reached through
    no link, the file itself included: an absolute or drive path, `..` or a link would hash, or run, a file the
    manifest does not pin. CI admission (arduino_ci) asks the same of a packed tree."""
    if not isinstance(files, dict):
        raise Refused(f'the manifest\'s files are no JSON object: {type(files).__name__}')
    outside, links = [], []
    for rel, digest in files.items():
        if (not isinstance(rel, str) or not isinstance(digest, str) or not rel or PureWindowsPath(rel).anchor
                or '..' in PurePosixPath(rel).parts or '..' in PureWindowsPath(rel).parts):
            outside.append(rel)
            continue
        p = Path(root)
        for part in PurePosixPath(rel).parts:
            p = p / part
            if p.is_symlink():
                links.append(rel)
                break
    if outside:
        raise Refused(f'manifest paths outside the tree or malformed: {outside[:5]}')
    if links:
        raise Refused(f'manifest paths through links: {links[:5]}')


def verify_staged(manifest_path):
    """A rig tree staged by hil_remote.py: every staged file must hash as the manifest written on the dev PC says."""
    m = json.loads(Path(manifest_path).read_text())
    refuse_unsafe_paths(P.ROOT, m.get('files') if isinstance(m, dict) else None)
    bad = [rel for rel, digest in m['files'].items()
           if not (P.ROOT / rel).is_file() or B.sha256(P.ROOT / rel) != digest]
    if bad:
        raise Refused(f'staged files differ from the manifest: {bad[:5]}')
    return m


def git_identity():
    def git(*a):
        return subprocess.run(['git', '-C', str(P.ROOT), *a], capture_output=True, text=True).stdout
    return git('rev-parse', 'HEAD').strip(), B.worktree_status().strip()


def record_problems(rec, board, head, experimental_ok, where):
    """Why a build record is not admissible for `board` built at `head` (None: any head), its images aside; [] when
    it is. hil_remote.py asks the same before staging."""
    if rec.get('kind') != 'arduino-hil-build' or rec.get('version') != B.SCHEMA:
        return [f'not a version {B.SCHEMA} arduino-hil-build record: rebuild it with the build contract\'s --record']
    why = []
    if rec.get('library') != B.P.LIBRARY_NAME:
        why.append(f'it is a {rec.get("library")} record, this harness is {B.P.LIBRARY_NAME}\'s')
    drift = B.agentrc_source.drift(B.P.AGENTRC)
    if drift:
        return [f'agentrc {", ".join(drift)} changed since this process loaded it; rerun']
    current = B.contract_digests()
    changed = sorted(f for f in {*rec.get('contract', {}), *current}
                     if rec.get('contract', {}).get(f) != current.get(f))
    if changed:
        why.append(f'the contract files {changed} differ from the ones it was built with: rebuild it')
    mismatch = B.agentrc_mismatch(rec.get('agentrc'), check_drift=False)   # the commit is provenance only
    if mismatch:
        why.append(f'{mismatch}: rebuild it')
    if rec['board'] != board:
        why.append(f'it is for {rec["board"]}, not {board}')
    if rec['experimental'] and not experimental_ok:
        why.append('it is experimental: the battery and restore take clean records only')
    want, have = sorted(B.P.BOARDS.get(board, {}).get('base') or ()), sorted((rec.get('base') or {}).get('files', {}))
    if want != have:
        why.append(f'its base image {have} is not the profile\'s {want}: rebuild it')
    if head is not None and rec['source']['head'] != head:
        why.append(f'it was built at {rec["source"]["head"][:12]}, the {where} is at {head[:12]}: rebuild it')
    return why


def admit(record_path, board, roster_path, run_dir, *, manifest=None, experimental_ok=False, base=None):
    """The record's images (checkout-relative paths, under `base` for a staged bundle) copied into the run dir once
    they hash as recorded, each with the DUT identity its FQBN picks (`uid`, image_uid), or Refused."""
    try:
        rec = json.loads(Path(record_path).read_text())
    except (OSError, ValueError) as e:
        raise Refused(f'build record {record_path}: {e}')
    head, status, where = None, '', 'checkout'
    if manifest is not None:
        head, where = manifest['head'], 'staged tree'
    else:
        head, status = git_identity()
        if rec.get('experimental'):   # same HEAD, a dirty tree allowed: its diff is saved beside the record
            status = ''
    why = record_problems(rec, board, head, experimental_ok, where)
    if why:
        raise Refused(f'{record_path}: {"; ".join(why)}')
    if status:
        raise Refused(f'the checkout has changes since the record: {status.splitlines()[:5]}')
    if B.sha256(roster_path) != rec['roster']['sha256']:
        raise Refused(f'{roster_path} changed since the record was built: rebuild it')
    entry = load_roster(roster_path)[board]
    flasher = entry['flasher']['name']
    want = B.IMAGE_KIND[flasher]
    if rec.get('role', 'device') != role(board):
        raise Refused(f'{record_path}: a {rec.get("role", "device")} record, {board} is a {role(board)} board')
    images = {}
    for name, s in rec['sketches'].items():
        if s.get('image') != want:
            raise Refused(f'{record_path}: {name} records a {s.get("image")} image, a {flasher} board flashes the '
                          f'{want}: rebuild against this roster')
        dest = Path(run_dir) / 'images' / name
        for rel, digest in s['sha256'].items():
            pinned_copy(Path(base or P.ROOT) / rel, digest, dest / Path(rel).name, rel)
        fqbn = s.get('fqbn', rec['fqbn'])
        images[name] = {'elf': str(dest / Path(s['elf']).name),
                        'hex': str(dest / Path(s['hex']).name) if s.get('hex') else None,
                        'vidPid': s['vidPid'], 'sha256': s['sha256'], 'dir': str(dest), 'fqbn': fqbn,
                        'uid': image_uid(board, entry, fqbn),
                        'segments': s.get('segments'), 'chip': rec.get('chip')}
    if why := usj_dropped(board, entry, images):
        raise Refused(f'{record_path}: {why}')
    if rec.get('base'):
        base_image = admit_base(rec, board, Path(base or P.ROOT), Path(run_dir))
        for image in images.values():
            image['base'] = base_image
    return rec, images


def usj_dropped(name, board, images):
    """'' unless the board's openocd_esp flasher is a USB-Serial/JTAG on the DUT's own PHY (its chip's USJ shares the
    OTG's, or the roster names that serial as the DUT's; a no_serial board's uid names nothing) and an image
    enumerates as another serial, as every image of a no_serial board does (the USJ reports its MAC): once that image
    boots its stack takes the PHY, the USJ leaves the bus and no later flash or restore reaches the board."""
    fl = board['flasher']
    if fl['name'] != 'openocd_esp' or A.esp().is_ftdi(fl):
        return ''
    usj, uids = fl['uid'].lower(), board.get('uids') or {}
    named = [] if board.get('no_serial') else [board['uid'], *uids.values()]
    if B.P.BOARDS[name].get('chip') not in USJ_SHARES_OTG_PHY and usj not in {u.lower() for u in named}:
        return ''
    off = sorted(n for n, image in images.items() if board.get('no_serial') or image['uid'].lower() != usj)
    if not off:
        return ''
    mode = next((m for m, u in uids.items() if u.lower() == usj), None)
    keep = f'{IDENTITY_MENU}={mode}' if mode else f'the {IDENTITY_MENU} whose uids entry is {fl["uid"]}'
    return (f'{off} enumerate as another serial than the USB-Serial/JTAG {fl["uid"]} its openocd_esp flasher uses, '
            f'which shares the DUT\'s PHY: once one boots the USJ leaves the bus and no later flash or restore reaches '
            f'the board. Build every sketch with {keep}, or flash through an independent probe (an FTDI JTAG adapter)')


def pinned_copy(src, digest, dest, name):
    """Copy src to dest once its bytes hash as `digest`, so the copy is the bytes checked; Refused naming `name`."""
    data = src.read_bytes() if src.is_file() else None
    if data is None or hashlib.sha256(data).hexdigest() != digest:
        raise Refused(f'{name} is missing or changed since the record')
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


def admit_base(rec, board, root, run_dir):
    """The record's base image prepared in run_dir/base: {'hex' (its runs outside the excluded ranges), 'bins'
    [(start, file)], 'state' (set by ensure_base)}, parsed from the run dir's copies of its files once those hash as
    recorded and their runs are the recorded segments; Refused otherwise."""
    out = run_dir / 'base'
    for rel_path, digest in rec['base']['files'].items():
        pinned_copy(root / rel_path, digest, out / 'files' / rel_path, f'base image {rel_path}')
    runs, why = B.base_runs(board, root=out / 'files')
    if why or runs is None:
        raise Refused(f'base image: {why or "the profile names none"}')
    if [[s, s + len(d)] for s, d in runs] != rec['base']['segments']:
        raise Refused('base image runs differ from the record\'s segments: rebuild it')
    B.write_hex(runs, out / 'base.hex')
    return {'hex': str(out / 'base.hex'), 'bins': write_bins(runs, out / 'base'), 'state': None}


def write_bins(runs, prefix):
    """[(start, file)]: each run as <prefix>-<start>.bin, what a verifybin compares."""
    bins = []
    for start, data in runs:
        path = Path(f'{prefix}-{start:08x}.bin')
        path.write_bytes(data)
        bins.append((start, str(path)))
    return bins


# ---- tracked children and flashing

class Tracker:
    """Every hardware child runs through agentrc's run_tracked; one not proven ended stops the board."""

    def __init__(self, run_dir):
        self.state_dir = A.process.state_dir(str(run_dir), 'tracked')
        self.receipts, self.pending, self.unclean, self.log = [], [], '', Path(run_dir) / 'hil.log'

    def run(self, argv, timeout, **kw):
        self.check()
        try:
            r = A.process.run_tracked(argv, timeout=timeout, settle=SETTLE, state_dir=self.state_dir, **kw)
        except BaseException as e:
            self._note(getattr(e, 'cleanup', 'unknown'), getattr(e, 'receipt', None), argv)
            raise
        self._note(getattr(r, 'cleanup', 'unknown'), getattr(r, 'receipt', None), argv)
        with open(self.log, 'a') as f:
            f.write(f'$ {" ".join(map(str, argv))}\n[exit {r.returncode}]\n{_text(r.stdout)}{_text(r.stderr)}\n')
        return r

    def _note(self, cleanup, receipt, argv):
        if receipt is not None:
            self.receipts.append(receipt)
        if cleanup != 'done':
            self.unclean = f'{Path(str(argv[0])).name}: cleanup {cleanup}'
            # no receipt (the supervisor died): a session nothing can recheck, so its logged failure stays open
            self.pending.append({'receipt': receipt if receipt is not None else
                                 {'unrecheckable': [str(a) for a in argv], 'at': time.time()}})

    def check(self):
        if self.unclean:
            raise Unclean(self.unclean)

    def note_op(self, op, uid):
        """An openocd_esp Operation's evidence: its tracked children's receipts kept as run()'s are; one not proven
        ended (cleanup not `done`) stops the board as a child that outlived its operation does, with what probe
        `uid`'s pending record lists, where the provider lists the Operation's leftovers, pending: nothing for one
        that ended since."""
        esp = A.esp()
        self.receipts += [r for r in op.receipts or [] if esp.receipt_kind(r) == 'tracked']
        if op.cleanup != 'done':
            self.unclean = f'openocd_esp: cleanup {op.cleanup}'
            self._pend(esp.pending_entries(uid))

    def note_record(self, uid):
        """An interrupt carrying no Operation, one landing after the provider listed it and before it returned: what
        probe `uid`'s pending record lists not proven ended (pending_refusal) stops the board, pending here."""
        esp = A.esp()
        if why := esp.pending_refusal(uid):
            self.unclean = why
            self._pend(esp.pending_entries(uid))

    def latch_pending(self, why, entries):
        """The provider's refusal of a probe whose pending record lists an operation not proven ended: what it lists
        (pending_entries) pending here, nothing more run on the board, Unclean raised."""
        self.unclean = why
        self._pend(entries)
        raise Unclean(why)

    def _pend(self, entries):
        """pending_entries' split as pending entries: a tracked child {'receipt': r}, a session {'retained': r},
        anything else (an unreadable record included) unrecheckable. Empty when all ended since: the latch holds,
        with no evidence invented."""
        describe = A.esp().describe
        self.pending += ([{'receipt': r} for r in entries['receipts']] + [{'retained': r} for r in entries['retained']]
                         + [{'receipt': {'unrecheckable': describe(r)}} for r in entries['unrecheckable']])


def cleanup_evidence(pending):
    """Tracker pending entries as the board's cleanup log takes them: tracked children's receipts, openocd_esp
    sessions retained."""
    return {'receipts': [p['receipt'] for p in pending if 'receipt' in p],
            'retained': [p['retained'] for p in pending if 'retained' in p]}


def _text(b):
    return b.decode(errors='replace') if isinstance(b, bytes) else (b or '')


def jlink_device(flasher):
    words = shlex.split(flasher.get('args') or '')   # as hil_flash splits it for the flash session
    return words[words.index('-device') + 1]


@functools.cache
def esptool_exe():
    return A.flash.esptool_runtime()['exe']   # checked once per invocation, as its docstring asks of a caller


def esptool_setup(flasher):
    """(the bridge tty, the esptool executable), the tty resolved afresh under the board's reservation, or
    RuntimeError."""
    return A.flash.esptool_port(flasher['uid']), esptool_exe()


def flash_esptool(flasher, image, tracker):
    """The build's flash_args through esptool write_flash, whose per-image hash check is the verify."""
    flash_args = ' '.join(Path(image['dir'], 'flash_args').read_text().split())
    why = A.flash.esptool_input_problem(image['chip'], flash_args, image['dir'])
    if why:
        return f'esptool inputs: {why}'
    try:
        port, exe = esptool_setup(flasher)
    except RuntimeError as e:
        return f'esptool: {e}'
    op = A.flash.flash_esptool(flasher, chip=image['chip'], port=port, flash_args=flash_args, cwd=image['dir'],
                               timeout=FLASH_TIMEOUT, run=tracker.run, esptool=exe)
    tracker.check()
    why = A.flash.esptool_problem(op)
    if why:
        return f'esptool flash: {why}'
    verified = (_text(op.stdout) + _text(op.stderr)).count('Hash of data verified.')
    want = len(image['segments'])
    return '' if verified == want else f'esptool verified {verified} of {want} images'


def esp_flash_extra():
    """An openocd_esp flash's seconds beyond FLASH_TIMEOUT, added per step and to the restore's reserve: merge-bin and
    the security read (tracked, VERIFY_TIMEOUT each, with their reap and settle) and the managed session's cleanup and
    boot settle, which run past its own timeout."""
    esp = A.esp()
    return 2 * (VERIFY_TIMEOUT + REAP + SETTLE) + esp.CLEANUP_TIMEOUT + math.ceil(esp.BOOT_SETTLE)


def esp_guard(uid, tracker):
    """Before any openocd_esp access to probe `uid`: this task's latch, then the probe's pending record, a listed
    operation not proven ended latched here (Tracker.latch_pending)."""
    tracker.check()
    esp = A.esp()
    if why := esp.pending_refusal(uid):
        tracker.latch_pending(why, esp.pending_entries(uid))


def esp_session(tracker, uid, label, call):
    """call()'s openocd_esp Operation on probe `uid` and '', or why it failed. The Operation, returned or carried by
    what call() raised, is noted (Tracker.note_op), an interrupt carrying none takes the probe's pending record
    (Tracker.note_record), and an interrupt propagates unchanged; what it leaves not proven ended stops the board
    (Unclean) before anything else runs. SIGINT and SIGTERM reach call() and are held from its
    return (or raise) until the Operation is noted (hil_process.InterruptHold)."""
    hold, why = A.process.InterruptHold(), ''
    try:
        try:
            try:
                hold.deliver()
                op = call()
            except BaseException as e:
                hold.deferring = True   # an attribute store, no interrupt check: deferred from here
                if (failed := getattr(e, 'operation', None)) is not None:
                    tracker.note_op(failed, uid)
                elif not isinstance(e, Exception):
                    tracker.note_record(uid)
                raise
        except (ValueError, RuntimeError) as e:
            why = f'{label}: {e}'
        else:
            hold.deferring = True
            tracker.note_op(op, uid)
    finally:
        hold.release()
    tracker.check()
    if why:
        return None, why
    return op, f'{label} exit {op.returncode}: {op.session.get("failure")}' if op.returncode else ''


def esp_workdir(tracker):
    d = tracker.log.parent / 'openocd_esp'
    d.mkdir(exist_ok=True)
    return str(d)


def flash_openocd_esp(flasher, image, tracker):
    """The record's flash_args images through agentrc's openocd_esp provider, as tinyusb's hil_flash does: merge-bin
    proves openocd writes what esptool would, a USJ route reads the chip's security state first, then one managed
    session programs, verifies and reads back every segment, a mismatch failing it. '' or why it failed; what it
    leaves not proven ended stops the board (Unclean)."""
    esp, uid, chip = A.esp(), flasher['uid'], image['chip']
    esp_guard(uid, tracker)
    try:
        segments = esp.segments_from_flash_args(image['dir'], chip, config_env=False, timeout=VERIFY_TIMEOUT,
                                                run=tracker.run, esptool=esptool_exe())
    except (ValueError, RuntimeError) as e:
        tracker.check()
        return f'openocd_esp segments: {e}'
    tracker.check()   # merge-bin's child proven ended before the provider's own sessions start
    workdir = esp_workdir(tracker)
    read = None
    if not esp.is_ftdi(flasher):
        read, why = esp_session(tracker, uid, 'openocd_esp', lambda: esp.read_security(
            uid, chip=chip, workdir=workdir, timeout=VERIFY_TIMEOUT, retains_lock=True, esptool=esptool_exe(),
            reap_grace=REAP, quiet=True))
        if why:
            return why
    return esp_session(tracker, uid, 'openocd_esp', lambda: esp.flash_openocd_esp(
        flasher, segments, security=read, workdir=workdir, timeout=FLASH_TIMEOUT, retains_lock=True))[1]


def flash(flasher, image, run_dir, tracker):
    """Program and verify one image. Returns '' or why it failed; raises Unclean when a child outlived it."""
    if flasher['name'] == 'esptool':
        return flash_esptool(flasher, image, tracker)
    if flasher['name'] == 'openocd_esp':
        return flash_openocd_esp(flasher, image, tracker)
    if flasher['name'] == 'openocd':
        op = A.flash.flash_openocd(flasher, image['elf'], timeout=FLASH_TIMEOUT, run=tracker.run)
        tracker.check()
        out = _text(op.stdout) + _text(op.stderr)
        if op.returncode:
            return f'openocd exit {op.returncode}: {out.strip().splitlines()[-1:]}'
        need = ['** Programming Finished **'] + (['** Verified OK **'] if flasher.get('verify', True) else [])
        missing = [n for n in need if n not in out]
        return f'openocd transcript lacks {missing}' if missing else ''
    if not image['hex']:
        return 'no HEX for a J-Link flash'
    if image.get('base'):
        why = ensure_base(flasher, image['base'], run_dir, tracker)
        if why:
            return why
    op = A.flash.flash_jlink(flasher, image['hex'], timeout=FLASH_TIMEOUT, run=tracker.run, workdir=str(run_dir))
    tracker.check()
    why = A.flash.jlink_problem(op)
    if why:
        return f'J-Link flash: {why}'
    bins = write_bins(B.hex_runs(image['hex']), Path(run_dir) / f'verify-{Path(image["hex"]).stem}')
    op = jlink_session(flasher, [f'verifybin {path},{addr:#x}' for addr, path in bins] + ['r', 'go'], run_dir,
                       tracker)
    why = A.flash.jlink_problem(op)
    return f'J-Link verify: {why}' if why else ''


def jlink_session(flasher, cmds, run_dir, tracker):
    op = A.flash.run_jlink_commands(flasher, cmds, interface='SWD', speed=4000, autoconnect=True,
                                    device=jlink_device(flasher), timeout=VERIFY_TIMEOUT, run=tracker.run,
                                    workdir=str(run_dir))
    tracker.check()
    return op


def ensure_base(flasher, base, run_dir, tracker):
    """Check the board holds its base image (each run verified in place) and rewrite it only on a proven
    difference, with no reset or go after it (the sketch's flash resets the target); '' or why it failed. A session
    that proves nothing (a read failure, no connection) writes nothing. `state` names this check's outcome, None until
    it has one (the dict is shared by every image and step)."""
    base['state'] = None
    verify = [f'verifybin {path},{start:#x}' for start, path in base['bins']]
    op = jlink_session(flasher, ['halt', *verify], run_dir, tracker)
    why = A.flash.jlink_problem(op)
    if not why:
        base['state'] = 'matched'
        return ''
    differs = A.flash.jlink_verify_differs(op)
    if not differs:
        return f'base check: {why} (nothing written)'
    at = differs.rsplit(',', 1)[1]
    # loadfile resets the target unless told noreset, which needs the address its .hex form ignores (J-Link
    # Commander, LoadFile)
    op = jlink_session(flasher, ['halt', f'loadfile {base["hex"]} 0 noreset', *verify], run_dir, tracker)
    why = A.flash.jlink_problem(op)
    if why:
        return f'base rewrite after the run at {at} differed: {why}'
    base['state'] = f'rewritten: the run at {at} differed'
    return ''


def detach(name, board, vid_pid, tracker):
    """Take the DUT off the bus through the probe, where DETACH names the openocd flasher's target cfg; evidence
    text. A failed write is evidence, not a failure: a firmware without USB has nothing to detach, and the enumeration
    check after the flash decides. vid_pid None (no record, as for a console reset): the DUT is whatever carries its
    serial, any VID; without a `usb_port` the wait covers only the ports carrying it before the detach, so a peer's
    inconclusive serial read elsewhere on the host cannot hold it, and a DUT found at none is evidence, not detached."""
    if board['flasher']['name'] != 'openocd' or role(name) == 'host':
        return ''
    cfgs = shlex.split(board['flasher'].get('args', ''))
    cmds = next((c for cfg, c in DETACH.items() if cfg in cfgs), None)
    if not cmds:
        return ''
    ports = [board.get('usb_port')]
    if not (vid_pid or board.get('usb_port')):
        # usb_scan leaves out a serial read that was inconclusive, so one empty scan is not proof the DUT is gone.
        # DETACH_WAIT limits retries; the sleep and next scan can overrun it.
        deadline = time.monotonic() + DETACH_WAIT
        while not (found := A.usb.usb_scan(serial=board['uid'])) and time.monotonic() < deadline:
            time.sleep(0.2)
        if not found:
            return f'no device {dut_name(board)} on the bus before the detach'
        ports = [d['busport'] for d in found]
    op = A.flash.run_openocd_commands(board['flasher'], cmds, timeout=VERIFY_TIMEOUT, run=tracker.run)
    tracker.check()
    out = _text(op.stdout) + _text(op.stderr)
    if op.returncode or 'Error' in out:
        return f'detach session failed (exit {op.returncode})'
    deadline = time.monotonic() + DETACH_WAIT
    while time.monotonic() < deadline:
        if all(dut_absent(vid_pid, board, port) for port in ports):
            return 'detached'
        time.sleep(0.2)
    return f'still enumerated {DETACH_WAIT}s after the detach'


def flash_and_enumerate(name, board, image, run_dir, tracker):
    """Note the DUT's enumeration, detach, flash, then wait for it to enumerate anew: (why the flash failed or '',
    detach evidence, the new device or None)."""
    before = enumeration_of(image['vidPid'], board)
    detached = detach(name, board, image['vidPid'], tracker)
    why = flash(board['flasher'], image, run_dir, tracker)
    if why:
        return why, detached, None
    flashed = time.monotonic()
    dev = wait_enumerated(image['vidPid'], board, before)
    if dev:   # seconds from the flash's end, the 1 s stability hold included
        dev = {**dev, 'after': round(time.monotonic() - flashed, 1)}
    return '', detached, dev


def reset(flasher, tracker):
    if flasher['name'] == 'openocd_esp':
        esp = A.esp()
        esp_guard(flasher['uid'], tracker)
        return esp_session(tracker, flasher['uid'], 'openocd_esp reset', lambda: esp.reset_openocd_esp(
            flasher, workdir=esp_workdir(tracker), timeout=VERIFY_TIMEOUT, retains_lock=True))[1]
    if flasher['name'] == 'esptool':
        try:
            port, exe = esptool_setup(flasher)
        except RuntimeError as e:
            return f'esptool: {e}'
        op = A.flash.reset_esptool(flasher, port=port, timeout=VERIFY_TIMEOUT, run=tracker.run, esptool=exe)
        tracker.check()
        return A.flash.esptool_problem(op)
    if flasher['name'] == 'openocd':
        op = A.flash.reset_openocd(flasher, timeout=VERIFY_TIMEOUT, run=tracker.run)
        tracker.check()
        return f'openocd reset exit {op.returncode}' if op.returncode else A.flash.reset_problem('openocd', op)
    op = A.flash.reset_jlink(flasher, timeout=VERIFY_TIMEOUT, run=tracker.run)
    tracker.check()
    return A.flash.jlink_problem(op)


# ---- USB

def scan(vid_pid, serial=None):
    return A.usb.usb_scan(vid_pid=tuple(vid_pid.split(':')), serial=serial)


def devices(vid_pid):
    return A.usb.usb_devices(vid_pid=tuple(vid_pid.split(':')))


def no_serial(dev):
    """No cached sysfs `serial` within one enumeration: Arduino on ESP32 points iSerialNumber at an empty string. A
    failed serial read leaves none too, so this picks the candidate; the test run on it is the evidence."""
    gone = not (Path(dev['dir']) / 'serial').exists()
    return gone and A.usb.enumeration_id(dev['dir']) == dev['ino']


def identity_option(fqbn):
    """The FQBN's IDENTITY_MENU option, None when it sets none; Refused for a malformed option."""
    try:
        return B.menus(fqbn).get(IDENTITY_MENU)
    except ValueError as e:
        raise Refused(str(e)) from None


def dut_port_debug_mode(board):
    """For an openocd-esp32 debug route on the DUT's own usb_port, the uids option whose image enumerates as debug.uid
    ('' when uids names none, which load_roster refuses); None for a route elsewhere or none."""
    dbg = board.get('debug', {})
    if dbg.get('tool') != 'openocd-esp32' or dbg['usb_port'] != board.get('usb_port'):
        return None
    return next((m for m, u in (board.get('uids') or {}).items() if u.lower() == dbg['uid'].lower()), '')


def image_uid(name, board, fqbn):
    """The serial an image built with `fqbn` enumerates with: the roster `uids` entry its IDENTITY_MENU option names,
    else the roster `uid`, which is the identity under the rig FQBN's option only; Refused when the roster names
    none for it. Each identity is observed on the board, never derived from another."""
    mode = identity_option(fqbn)
    named = f'{IDENTITY_MENU}={mode}' if mode else f'no {IDENTITY_MENU}'
    uids = board.get('uids')
    if uids is None:
        if mode == identity_option(B.P.BOARDS[name]['fqbn']):
            return board['uid']
        raise Refused(f'{name}: {fqbn} builds {named}, not the rig FQBN\'s, under which the roster uid is the '
                      f'identity: give the board uids, the serial each {IDENTITY_MENU} enumerates with')
    if mode not in uids:
        raise Refused(f'{name}: roster uids names no identity for {named} ({fqbn}): add the serial that image '
                      f'enumerates with, observed on the board')
    return uids[mode]


def imaged(board, image):
    """The roster entry as the DUT runs `image`: its `uid` the one admit() picked for the image."""
    return {**board, 'uid': image['uid']}


def dut_devices(vid_pid, board):
    """The DUT's enumerations with this VID:PID. Two independent roster settings: `no_serial` (the firmware reports
    none: ESP32 under Arduino) picks the serial-less device at `usb_port` (an ESP32-S3's ROM USB-Serial/JTAG,
    303a:1001 with its MAC as serial, shows at the same port while esptool runs); otherwise the serial must be the
    `uid` (the image's under imaged()), and a `usb_port` must hold it too."""
    if board.get('no_serial'):
        return [d for d in devices(vid_pid) if d['busport'] == board['usb_port'] and no_serial(d)]
    found = scan(vid_pid, board['uid'])
    return [d for d in found if d['busport'] == board['usb_port']] if 'usb_port' in board else found


def dut_absent(vid_pid, board, port=None):
    """Whether the DUT is off the bus, any VID when vid_pid is None; vid_pid or a port scopes it. A serial-keyed DUT
    is absent once no candidate (with this VID:PID, at `port`, else its `usb_port`, when set) carries its serial or
    one whose read was inconclusive (missing, timed out, unreadable, or across a re-enumeration): that device could
    be it, as in usb_absent."""
    if board.get('no_serial'):
        return not (dut_devices(vid_pid, board) if vid_pid else
                    [d for d in A.usb.usb_devices() if d['busport'] == board['usb_port']])
    uid, port = board['uid'].lower(), port or board.get('usb_port')
    for d in devices(vid_pid) if vid_pid else A.usb.usb_devices():
        if port and d['busport'] != port:
            continue
        sn = A.usb.read_sysfs(str(Path(d['dir']) / 'serial'))
        if sn is None or A.usb.enumeration_id(d['dir']) != d['ino'] or sn.lower() == uid:
            return False
    return True


def dut_name(board):
    if board.get('no_serial'):
        return f'at {board["usb_port"]} with no serial'
    return f'with serial {board["uid"]}' + (f' at {board["usb_port"]}' if 'usb_port' in board else '')


def wait_enumerated(vid_pid, board, before, timeout=ENUM_TIMEOUT):
    """The DUT with this VID:PID once it enumerated anew (an enumeration id other than `before`) and stayed for a
    second, or None."""
    deadline, seen, since = time.monotonic() + timeout, None, 0
    while time.monotonic() < deadline:
        devs = [d for d in dut_devices(vid_pid, board) if d['ino'] != before]
        if len(devs) == 1:
            if seen and seen['ino'] == devs[0]['ino'] and time.monotonic() - since >= 1:
                return devs[0]
            if not seen or seen['ino'] != devs[0]['ino']:
                seen, since = devs[0], time.monotonic()
        else:
            seen = None
        time.sleep(0.25)
    return None


def enumeration_of(vid_pid, board):
    devs = dut_devices(vid_pid, board)
    return devs[0]['ino'] if len(devs) == 1 else None


def node(dev, pattern, deadline):
    """/dev/<name> of an interface child of `dev` matching the sysfs glob, once it is there and accessible."""
    while time.monotonic() < deadline:
        hits = sorted(glob.glob(os.path.join(dev['dir'], pattern)))
        if hits:
            path = '/dev/' + os.path.basename(hits[0])
            if os.access(path, os.R_OK | os.W_OK):
                return path
        time.sleep(0.2)
    raise TimeoutError(f'no accessible {pattern} under {dev["busport"]} (missing node or permission)')


def openocd_probes(flasher):
    """The openocd probe's enumerations on this host by its serial, pinned to the roster vid_pid ("0xVVVV 0xPPPP")."""
    vid_pid = tuple(v[2:] for v in flasher['vid_pid'].split()) if 'vid_pid' in flasher else None
    return A.usb.usb_scan(vid_pid=vid_pid, serial=flasher['uid'])


def read_console(port, deadline, buf, times, t0, done=None):
    """Append what `port` delivers to `buf` until `deadline` or done(buf); one {t, offset, len} per chunk in `times`,
    t its capture time after t0 (not the wire time: the bridge and the kernel buffer)."""
    while time.monotonic() < deadline and not (done and done(buf)):
        chunk = port.read(4096)
        if chunk:
            times.append({'t': round(time.monotonic() - t0, 3), 'offset': len(buf), 'len': len(chunk)})
            buf += chunk


def pulse_en(port):
    """esptool's hard reset on the open bridge (esptool reset.py HardReset): RTS asserted with DTR released holds EN
    low, 100 ms (well over the S3's and P4's minimum reset pulse); releasing both lets the chip boot from flash. The
    open asserted both lines, which keeps EN high."""
    try:
        port.dtr = False
        port.rts = True
        time.sleep(0.1)
    finally:
        port.rts = False


def console_tty(board, deadline):
    """The board's console: its CMSIS-DAP probe's VCOM (the target's UART0, Serial1), or an esptool board's
    USB-UART bridge (UART0). TimeoutError or RuntimeError naming why not."""
    fl = board['flasher']
    if fl['name'] == 'esptool':
        return A.flash.esptool_port(fl['uid'])
    if fl['name'] == 'openocd_esp':
        raise RuntimeError('no console route for an openocd_esp board')
    if fl['name'] != 'openocd' or 'vid_pid' not in fl:
        raise RuntimeError(f'no console route for a {fl["name"]} probe without vid_pid')
    probes = openocd_probes(fl)
    if len(probes) != 1:
        raise RuntimeError(f'probe {fl["uid"]}: want one on the bus, found {len(probes)}')
    return node(probes[0], '*:*/tty/tty*', deadline)


def base_state(image):
    """The row field naming what the operation's base check did (None: it proved nothing), for a board with one."""
    return {'base': image['base']['state']} if image.get('base') else {}


def step(name, board, image, test, run_dir, tracker):
    """Flash the test's sketch, wait for the DUT to enumerate anew, run the host check. A dict row."""
    if role(name) == 'host':
        row = P.step_host(name, board, image, test, run_dir, tracker)
        tracker.check()
        return row
    started = time.monotonic()
    vid_pid, board = image['vidPid'], imaged(board, image)
    why, detached, dev = flash_and_enumerate(name, board, image, run_dir, tracker)
    if why:
        return {'test': test, 'pass': False, 'detail': why, 'detach': detached, **base_state(image)}
    if not dev:
        others = [d['busport'] for d in devices(vid_pid)]
        return {'test': test, 'pass': False, 'detail': f'no {vid_pid} {dut_name(board)} enumerated anew within '
                                                       f'{ENUM_TIMEOUT}s (that VID:PID at: {others})',
                **base_state(image)}
    ok, detail = run_test(test, dev, tracker, run_dir, board)
    return {'test': test, 'pass': ok, 'detail': detail, 'device': dev['busport'], 'detach': detached,
            'seconds': round(time.monotonic() - started, 1), **base_state(image)}


def run_test(test, dev, tracker, run_dir, board):
    """(ok, detail) of a device test's host check on `dev` within TEST_TIMEOUT."""
    try:
        result = test_func(test)(dev, secrets.token_hex(4), time.monotonic() + TEST_TIMEOUT, tracker, run_dir,
                                 board)
    except Unclean:
        raise
    except Exception as e:   # a host-side failure of the check is the test's, once its children ended
        tracker.check()
        return False, f'{type(e).__name__}: {e}'
    tracker.check()   # a check that returned past a child it ran unclean proves nothing of the board
    return result


def restore(name, board, images, run_dir, tracker):
    sketch = restore_sketch(name)
    row = step(name, board, images[sketch], P.RESTORE_TEST[role(name)], run_dir, tracker)
    return {'pass': row['pass'], 'state': f'{sketch} restored' if row['pass'] else 'unknown',
            'evidence': row['detail'], **({'base': row['base']} if 'base' in row else {})}


def test_func(test):
    """The host check of a device test: the profile's own, or its CORE_TESTS entry's shared one."""
    spec = getattr(P, 'CORE_TESTS', {}).get(test)
    return CORE_KINDS[spec[0]](spec[1]) if spec else P.TEST_FUNCS[test]


# ---- the core battery (module docstring)

class CoreRejected(Exception):
    """A core sketch's reply that is not the PASS the exchange expects."""


class CoreConsole:
    """The DUT's USB CDC tty: one command line out, its reply line (the one carrying the command's nonce) back."""

    def __init__(self, port, deadline, log):
        self.port, self.deadline, self.log = port, deadline, log

    def send(self, data):
        import serial
        self.port.write_timeout = max(0.1, self.deadline - time.monotonic())
        try:
            self.port.write(data)
        except serial.SerialTimeoutException:
            raise TimeoutError(f'write of {data[:40]!r} timed out')

    def read_exact(self, n):
        got = b''
        while len(got) < n and time.monotonic() < self.deadline:
            got += self.port.read(n - len(got))
        return got

    def ask(self, line, nonce):
        self.send(line.encode() + b'\n')
        self.log.append(f'> {line}')
        return self.reply(nonce)

    def reply(self, nonce):
        buf = b''
        while time.monotonic() < self.deadline:
            buf += self.port.read(self.port.in_waiting or 1)   # read(n) blocks for n bytes or the timeout
            while b'\n' in buf:
                raw, buf = buf.split(b'\n', 1)
                text = raw.decode(errors='replace').strip()
                if text:
                    self.log.append(f'< {text}')
                words = text.split()
                if len(words) >= 2 and words[0] in ('HIL_INFO', 'HIL_RESULT') and words[1] == nonce:
                    return words
        raise TimeoutError(f'no reply for nonce {nonce} within the test timeout')


def core_fields(words):
    return dict(w.split('=', 1) for w in words if '=' in w)


def core_passed(words, op):
    """The fields of a `HIL_RESULT <nonce> <op> PASS ...` reply; CoreRejected naming the reply for any other."""
    if words[0] != 'HIL_RESULT' or words[2:4] != [op, 'PASS']:
        raise CoreRejected(f'{op}: {" ".join(words)}')
    return core_fields(words)


def core_chip(board):
    """The chip a core sketch's INFO names for a roster board: its BUILD.BOARDS `chip`, else its `family`."""
    entry = P.BUILD.BOARDS.get(board.get('name'))
    return (entry.get('chip') or entry.get('family')) if entry else None


def core_session(dev, deadline, run_dir, nonce, check):
    """Open the DUT's CDC tty, run check(console, tty) -> (ok, detail), keep the exchange in the run dir as
    core-<nonce>.log."""
    import serial
    tty = node(dev, '*:*/tty/tty*', deadline)
    port = serial.Serial(tty, 115200, timeout=0.2)
    log = []
    try:
        port.reset_input_buffer()
        return check(CoreConsole(port, deadline, log), tty)
    except CoreRejected as e:
        return False, f'{tty}: {e}'
    finally:
        port.close()
        (Path(run_dir) / f'core-{nonce}.log').write_text('\n'.join(log) + '\n')


def core_info_problem(console, nonce, stack, board):
    """'' when INFO reports `stack` and the board's chip, else why not; the INFO fields."""
    words = console.ask(f'INFO {nonce}', nonce)
    if words[0] != 'HIL_INFO':
        return f'INFO answered {" ".join(words)}', {}
    got = core_fields(words)
    want = {'stack': stack, 'chip': core_chip(board)}
    wrong = {k: got.get(k) for k, v in want.items() if v and got.get(k) != v}
    return (f'INFO {wrong} != {want}' if wrong else ''), got


def core_echo(console, nonce):
    """ECHO each of ECHO_LENGTHS: the bytes come back as sent, then a PASS line with their length and crc32."""
    import zlib
    done = []
    for i, n in enumerate(getattr(P, 'ECHO_LENGTHS', (1, 63, 64, 65, 1000))):
        sub = f'{nonce}e{i}'
        data = os.urandom(n)
        console.send(f'ECHO {sub} {n}\n'.encode() + data)
        got = console.read_exact(n)
        if got != data:
            return False, f'ECHO {n}: {len(got)} bytes back, {"equal" if got == data[:len(got)] else "differing"}'
        f = core_passed(console.reply(sub), 'echo')
        if (f.get('len'), f.get('crc')) != (str(n), f'{zlib.crc32(data):08x}'):
            return False, f'ECHO {n}: result {f} (want len={n} crc={zlib.crc32(data):08x})'
        done.append(n)
    return True, f'echoed {done} bytes'


def core_timed(console, line, nonce, op):
    """(fields of its PASS reply, host send time, host receive time) of one exchange."""
    t0 = time.monotonic()
    words = console.ask(line, nonce)
    return core_passed(words, op), t0, time.monotonic()


def core_timing_problem(dev_ms, host_lo, host_hi):
    """'' when the DUT's elapsed ms lies within the host's bracket [lo, hi] widened by TIMING_TOLERANCE and by the
    1 ms a difference of two whole-ms millis() readings can lose or gain, else why."""
    tol = getattr(P, 'TIMING_TOLERANCE', 0.01)
    lo, hi = host_lo * (1 - tol) - 1, host_hi * (1 + tol) + 1
    return '' if lo <= dev_ms <= hi else f'{dev_ms:.1f} ms outside the host bracket [{lo:.1f}, {hi:.1f}] ms'


def core_timing_check(console, tty, nonce, stack, board):
    """(ok, detail, INFO fields): INFO, then millis() and micros() advance with the host's monotonic clock over
    TIMING_SPAN seconds and agree with each other, and delay(DELAY_MS) measures DELAY_MS within the bound."""
    why, info = core_info_problem(console, nonce + 'i', stack, board)
    if why:
        return False, f'{tty}: {why}', info
    a, a0, a1 = core_timed(console, f'TIME {nonce}a', nonce + 'a', 'time')
    time.sleep(getattr(P, 'TIMING_SPAN', 3.0))
    b, b0, b1 = core_timed(console, f'TIME {nonce}b', nonce + 'b', 'time')
    try:
        ms = (int(b['ms']) - int(a['ms'])) & 0xffffffff
        us = (int(b['us']) - int(a['us'])) & 0xffffffff
    except (KeyError, ValueError):
        return False, f'{tty}: TIME replies {a}, {b}', info
    # the DUT read its clock somewhere inside each exchange: the elapsed host time lies in [b0 - a1, b1 - a0]
    lo, hi = (b0 - a1) * 1000, (b1 - a0) * 1000
    why = core_timing_problem(ms, lo, hi)
    if why:
        return False, f'{tty}: millis() {why}', info
    if abs(us / 1000 - ms) > 2:
        return False, f'{tty}: micros() advanced {us} us while millis() advanced {ms} ms', info
    delay_ms = getattr(P, 'DELAY_MS', 1000)
    d, _, _ = core_timed(console, f'DELAY {nonce}d {delay_ms}', nonce + 'd', 'delay')
    try:
        delay_us = int(d['us'])
    except (KeyError, ValueError):
        return False, f'{tty}: DELAY reply {d}', info
    why = core_timing_problem(delay_us / 1000, delay_ms, delay_ms + 2)   # delay() may run past its last tick
    if why:
        return False, f'{tty}: delay({delay_ms}) {why}', info
    extra = ''.join(f' {k}={info.get(k)}' for k in getattr(P, 'INFO_DETAIL', ()))
    return True, (f'{tty}: f_cpu={info.get("f_cpu")}{extra}: millis {ms} ms over host [{lo:.1f}, {hi:.1f}] ms, '
                  f'micros {us} us, delay({delay_ms}) {delay_us} us'), info


def core_cdc_test(stack):
    """core_cdc under `stack`: INFO names the stack and the chip, ECHO returns every byte across packet bounds."""
    def test(dev, nonce, deadline, tracker, run_dir, board):
        def check(console, tty):
            why, got = core_info_problem(console, nonce + 'i', stack, board)
            if why:
                return False, f'{tty}: {why}'
            ok, detail = core_echo(console, nonce)
            return ok, f'{tty}: {stack} stack, f_cpu={got.get("f_cpu")}: {detail}'
        return core_session(dev, deadline, run_dir, nonce, check)
    return test


def core_timing_test(stack):
    """core_timing: core_timing_check."""
    def test(dev, nonce, deadline, tracker, run_dir, board):
        return core_session(dev, deadline, run_dir, nonce,
                            lambda console, tty: core_timing_check(console, tty, nonce, stack, board)[:2])
    return test


CORE_KINDS = {'cdc': core_cdc_test, 'timing': core_timing_test}


# ---- the battery

def proven_ended(receipt):
    """A run_tracked receipt that rechecks done, an openocd_esp session whose receipt reads ended by the cleanup log's
    own rule (hil_lock.retained_state: closed after the reviewed end, not merely its process gone); an unrecheckable
    entry (Tracker._note) never is."""
    if A.esp().receipt_kind(receipt) == 'session':
        return A.lock.retained_state(receipt) == 'ended'
    return 'unrecheckable' not in receipt and A.process.recheck(receipt) == 'done'


def legacy_pending(name):
    """'' unless an older engine's pending-session record lists children not proven ended (agentrc PendingSessions):
    reported, never a refusal; cleared once they are."""
    try:
        A.lock.PendingSessions(name, PENDING_KIND).clear(lambda s: proven_ended(s['receipt']))
    except (A.lock.PendingRefused, OSError) as e:
        return f'children an older engine recorded pending: {e}'
    return ''


def note_restored(name, failures, evidence):
    """The board was restored: agentrc hil_lock marks restored each open failure this task found whose own evidence is
    resolved and keeps every other open. '' or why some were not marked."""
    try:
        return '; '.join(A.lock.resolve_restored(name, failures, evidence=evidence))
    except Exception as e:
        return f'restorations not logged: {e}'


def log_failure(name, detail, pending):
    """A cleanup this session command (no flock of its own) could not prove; '' or why it was not logged."""
    try:
        A.lock.log_cleanup_failure(name, 'hil_test.py', detail=detail, **cleanup_evidence(pending))
    except Exception as e:
        return f'cleanup log not written: {e}'
    return ''


def probe_busy(board):
    """The board task's busy check (hil_lock.board_task's `busy`): agentrc hil_flash.probe_users on the board's probe,
    whose docstring has what it covers; raises when it cannot tell."""
    return A.flash.probe_users(board['flasher'])


def probe_present(flasher):
    """'' when exactly one probe with the flasher's serial is on this host's bus, else why not."""
    if flasher['name'] == 'esptool':
        try:
            A.flash.esptool_port(flasher['uid'])
            return ''
        except RuntimeError as e:
            return str(e)
    if flasher['name'] == 'openocd_esp':
        esp = A.esp()
        try:
            (esp.ftdi_node if esp.is_ftdi(flasher) else esp.usj_node)(flasher['uid'])
            return ''
        except (RuntimeError, ValueError) as e:
            return str(e)
    if flasher['name'] == 'jlink':
        serials = {d['busport']: d['serial'] for d in A.usb.usb_scan(vid='1366')}
        found = A.usb.jlink_serial_candidates(flasher['uid'], serials)
    else:
        found = [d['busport'] for d in openocd_probes(flasher)]
    if len(found) == 1:
        return ''
    return f'probe {flasher["uid"]} is not on this host\'s bus' if not found else \
        f'probe {flasher["uid"]} is ambiguous: {found}'


def run_board(name, board, tests, record_path, roster_path, run_root, manifest):
    run_dir = Path(run_root) / name
    run_dir.mkdir(parents=True, exist_ok=True)
    row = {'board': name, 'ran': False, 'pass': False, 'locked': False, 'recoveryBlocker': False, 'tests': [],
           'cleanup': {'pass': True, 'state': 'untouched', 'evidence': '', 'released': False, 'receipts': []},
           'firmware': None, 'detail': ''}
    why = probe_present(board['flasher'])
    if why:
        row['detail'] = f'not run: {why}'
        return row
    try:
        tracker = Tracker(run_dir)
    except OSError as e:
        row['detail'] = f'refused: run dir {run_dir}: {e}'
        return row
    task = A.lock.board_task(name, 'hil_test.py', busy=lambda: probe_busy(board), runDir=str(run_dir),
                             verdict=lambda task, exc: give_verdict(task, name, row, tracker))
    entered = False
    try:
        with task:
            entered = True
            battery(name, board, tests, record_path, roster_path, run_dir, manifest, tracker, row)
    except A.lock.BoardBusy as e:
        row.update(locked=True, detail=str(e), probeUsers=e.users)
    except A.lock.RecoveryBlocked as e:
        row.update(locked=True, recoveryBlocker=True, detail=f'recovery blocker: {e}')
    except A.lock.BoardLocked as e:
        row.update(locked=True, detail=f'board locked: {e}')
    except A.lock.LockUnavailable as e:
        row.update(detail=f'board lock unavailable: {e}')
    except KeyboardInterrupt as e:
        row['interrupted'] = True
        task.finish(e)    # an interrupt as its __exit__ was entered left it unrun (BoardTask's limit)
        if not entered:
            row['detail'] = row['detail'] or 'aborted: interrupted before the board was touched'
    except Exception as e:
        row['detail'] = f'refused: probe check: {e}' if not entered else f'aborted: {type(e).__name__}: {e}'
    row.update(A.lock.failure_report(task.cleanup_failures))
    end_row(row, task)
    return row


def battery(name, board, tests, record_path, roster_path, run_dir, manifest, tracker, row):
    """The body of a run's board task: the tests, then the restore, its row the ledger give_verdict reads."""
    started = time.monotonic()
    try:
        if why := legacy_pending(name):
            row['previousPending'] = why
        try:
            rec, images = admit(record_path, name, roster_path, run_dir, manifest=manifest)
        except Refused as e:
            row['detail'] = f'refused: {e}'
            return
        row['firmware'] = {'buildRecord': str(record_path), 'head': rec['source']['head'], 'fqbn': rec['fqbn'],
                           'platform': rec['platform'], 'sketches': {k: v['sha256'] for k, v in images.items()},
                           'fqbns': {k: v['fqbn'] for k, v in images.items()},   # a core's sketches may differ
                           'driftedHeaders': sorted({h['counterpart'] for s in rec['sketches'].values()
                                                     for h in s.get('foreignHeaders', []) if not h['matches']})}
        # each step and the restore may check and rewrite the base, and an openocd_esp flash runs past FLASH_TIMEOUT
        extra = BASE_MAX if rec.get('base') else 0
        if board['flasher']['name'] == 'openocd_esp':
            extra += esp_flash_extra()
        budget, need = BOARD_BUDGET + (len(tests) + 1) * extra, STEP_MAX + CLEANUP_RESERVE + 2 * extra
        for test in tests:
            if budget - (time.monotonic() - started) < need:
                row['tests'].append({'test': test, 'pass': False, 'detail': 'not run: board budget left too small'})
                continue
            row['ran'] = True
            row['cleanup']['state'] = 'unknown'
            row['tests'].append(step(name, board, images[P.TESTS[test]], test, run_dir, tracker))
        if row['ran']:
            row['cleanup'].update(restore(name, board, images, run_dir, tracker))
        row['pass'] = row['ran'] and all(t['pass'] for t in row['tests']) and row['cleanup']['pass']
    except Unclean as e:
        row['cleanup'].update({'pass': False, 'state': 'pending', 'evidence': str(e)})
        row['detail'] = f'a child outlived its operation: {e}'
    except BaseException as e:   # interrupted or a harness bug: the board's state is unknown
        why = f'{type(e).__name__}: {e}'
        row['cleanup'].update({'pass': False, 'state': 'unknown', 'evidence': why})
        row['detail'] = f'aborted: {why}'
        row['interrupted'] = not isinstance(e, Exception)


def give_verdict(task, name, row, tracker):
    """The run's board task's verdict collector, with the tracker's evidence in its row: a failed cleanup over a
    restoration over an untouched board (the `hil` skill's verdicts): a passing restore after a test ran restores, a
    run that never ran a test touched nothing."""
    c = row['cleanup']
    c['receipts'] = list(tracker.receipts)
    if tracker.pending:   # unrecheckable ones included: the board's cleanup log keeps them
        c['pending'] = list(tracker.pending)
        if c['pass']:   # an interrupt landed before the body's handler could fail it
            c.update({'pass': False, 'state': 'pending', 'evidence': tracker.unclean})
    if c['pass'] and c['state'] == 'unknown':   # the body ended inside its handler
        c.update({'pass': False, 'evidence': 'cleanup state unknown: the body ended before its handler failed the '
                                             'cleanup'})
    if not c['pass']:
        task.failed(detail=c['evidence'] or row['detail'], **cleanup_evidence(tracker.pending))
    elif row['ran']:
        task.restored(evidence=f'{name}: {c["state"]}')
    else:
        task.clean()


def task_fields(fields, task):
    """How the board task's lock ended, into a report's cleanup fields."""
    fields['released'] = task.released
    if task.errors:
        fields['logError'] = '; '.join(task.errors)


def end_row(row, task):
    """The run's row once its board task ended: released or not, and a blocker when its lock did not end as its
    verdict said (BoardTask.ended_cleanly), never decided on the text of its errors."""
    c = row['cleanup']
    task_fields(c, task)
    if task.restore_notes:
        c['restoredNote'] = '; '.join(task.restore_notes)
    if not task.ended_cleanly:
        c.update({'pass': False, 'lock': task.describe()})
        row['pass'] = False


REPORT_BODY_KEYS = ('pass', 'caveat', 'exitCode', 'results')


def report_body_error(body, keys):
    """'' when `body` is a JSON object holding `keys` with a list `results`, else what it lacks."""
    if not isinstance(body, dict):
        return f'not a JSON object but a {type(body).__name__}'
    if missing := [k for k in keys if k not in body]:
        return f'no {", ".join(missing)}'
    if not isinstance(body['results'], list):
        return f'results is a {type(body["results"]).__name__}, not a list'
    return ''


def schema():
    def check(body):
        if why := report_body_error(body, REPORT_BODY_KEYS):
            raise ValueError(f'report body: {why}')

    return A.report.BodySchema(name=P.REPORT_SCHEMA, version=1, stem='hil_report', evidence='firmware-validation',
                               check=check, empty=lambda b: not b['results'], render=render)


def core_provenance(platform):
    """Describe a record's core provenance from untrusted fields: a non-string or empty one renders `?`, only
    `dirty is True` is modified (any other non-False value is `dirty ?`), `git` None is a non-git core while any other
    non-object, absent included (records always write it), is malformed, and missing content shows its
    contentError."""
    def text(value, n=None):
        value = ' '.join(value.split())[:n] if isinstance(value, str) else ''
        return value or '?'

    if not isinstance(platform, dict):
        return 'malformed core provenance'
    parts = [f'{text(platform.get("id"))} {text(platform.get("version"))}']
    git = platform.get('git', ...)
    if git is None:
        return ', '.join([*parts, 'non-git: id/version only'])
    if not isinstance(git, dict):
        return ', '.join([*parts, 'malformed git provenance'])
    parts.append(f'commit {text(git.get("commit"), 12)}')
    if git.get('dirty') is True:
        parts.append('modified')
    elif git.get('dirty') is not False:
        parts.append('dirty ?')
    if isinstance(git.get('content'), str) and git['content']:
        parts.append(f'content {text(git["content"], 12)}')
    elif 'contentError' in git:
        parts.append(f'content unavailable: {text(git["contentError"])}')
    else:
        parts.append('content unavailable')
    return ', '.join(parts)


def render(body):
    tests = sorted({t['test'] for r in body['results'] for t in r['tests']})
    mark = {True: '✅', False: '❌', None: '⚪'}
    rows = []
    for r in body['results']:
        cells = {t['test']: mark[t['pass']] for t in r['tests']}
        status = 'locked' if r['locked'] else ('' if r['ran'] else 'not run')
        rows.append([r['board']] + [cells.get(t, '⚪') for t in tests] +
                    [mark[r['cleanup']['pass']] + ' ' + r['cleanup']['state'], status or r['detail'][:80]])
    table = A.report.table(['board'] + tests + ['cleanup', 'note'], rows)
    lines = ['# HIL report', '', table, '', f'pass: {body["pass"]}, exit {body["exitCode"]}']
    if body['caveat']:
        lines.append(f'caveat: {body["caveat"]}')
    for r in body['results']:
        for t in r['tests']:
            if not t['pass']:
                lines.append(f'- {r["board"]} {t["test"]}: {t["detail"]}')
        if r['detail']:
            lines.append(f'- {r["board"]}: {r["detail"]}')
        platform = (r.get('firmware') or {}).get('platform')
        if platform:
            lines.append(f'- {r["board"]} core: {core_provenance(platform)}')
        drifted = (r.get('firmware') or {}).get('driftedHeaders')
        if drifted:
            lines.append(f'- {r["board"]}: its core\'s bundled copy of the library differs from the checkout in '
                         f'{", ".join(drifted)}; the result covers that mix')
    return '\n'.join(lines) + '\n'


def verdict(row):
    """The `hil` skill's verdict of one report row."""
    c = row['cleanup']
    if row['recoveryBlocker'] or not c['pass'] or c['state'] in ('pending', 'unknown') and row['ran']:
        return 'blocker'
    if not row['ran']:
        return 'not-run'
    return 'pass' if row['pass'] else 'fail'


def exit_code(rows):
    if any(not r['cleanup']['pass'] for r in rows):     # a failed cleanup: logged, the board released
        return 4
    return 0 if rows and all(r['pass'] for r in rows) else 1


def cmd_run(args):
    staged = verify_staged(args.staged) if args.staged else None
    roster = load_roster(args.roster)
    picked = selection(roster, args.board, args.test)
    names = list(picked)
    try:
        import serial  # noqa: F401
    except ImportError:
        raise Refused('pyserial is missing (python3 -m pip install pyserial, or the distro package)')
    for b in names:
        name = roster[b]['flasher']['name']
        if name == 'openocd_esp':   # the verified openocd-esp32, and esptool for merge-bin and a USJ's security read
            try:
                A.esp().find_openocd()
                esptool_exe()
            except RuntimeError as e:
                raise Refused(f'{b}: openocd_esp: {e}')
            continue
        tool = {'openocd': 'openocd', 'jlink': 'JLinkExe', 'esptool': 'esptool'}[name]
        if not shutil.which(tool):
            raise Refused(f'{b}: {tool} not on PATH')
    run_root = Path(args.run_dir or P.ROOT / 'build' / 'hil-run' / time.strftime('%Y%m%d-%H%M%S'))
    run_root.mkdir(parents=True, exist_ok=True)
    sch = schema()
    attempt = A.report.start_attempt(run_root, sch, accumulate=False)
    rows, termination = [], 'completed'
    try:
        for b in names:
            record = Path(args.record_dir) / f'{b}.build.json'
            rows.append(run_board(b, roster[b], picked[b], record, Path(args.roster), run_root, staged))
            if rows[-1].pop('interrupted', False):
                termination = 'aborted'
                break
    except KeyboardInterrupt:   # between boards: none is held
        termination = 'aborted'
    code = exit_code(rows) if termination == 'completed' else 4
    body = {'pass': code == 0, 'caveat': '' if termination == 'completed' else 'aborted by a signal',
            'exitCode': code, 'results': rows}
    meta = A.report.make_meta(sch, attempt, termination=termination, invocation=sys.argv, selection=names,
                              host=socket.gethostname(), roster=A.report.roster_identity(args.roster))
    out = dict(body)
    try:
        out['reportPath'] = str(A.report.publish(run_root, sch, body, meta)[0])
    except A.report.ReportError as e:
        recovery = A.report.recover_publish(run_root, sch, attempt, e)
        out['reportPath'] = str(run_root / 'hil_report.json') if recovery.outcome == 'repaired' else None
        out['reportError'] = f'{e}; recovery {recovery.outcome}: {recovery.problems}'
        if recovery.outcome != 'repaired':   # no report of this run stands: it cannot pass
            code = max(code, 1)
            out.update({'pass': False, 'exitCode': code})
    emit(out)
    return code


def cmd_report(args):
    sch = schema()
    reading = A.report.read_document(Path(args.run_dir) / 'hil_report.json', sch)
    if reading.outcome != 'valid':
        raise Refused(f'report in {args.run_dir}: {reading.outcome}')
    body, meta = reading.body, reading.meta
    requested = args.board or list(meta['selection'])
    rows = {r['board']: r for r in body['results']}
    verdicts = [{'board': b, 'verdict': verdict(rows[b]), 'detail': rows[b]['detail'], 'evidence': []}
                for b in requested if b in rows]
    folded = A.report.apply_run_rules(sch, requested, verdicts, meta['termination'], body['caveat'])
    results = [dict(rows.get(v['board'], {'board': v['board'], 'ran': None, 'pass': False}), verdict=v['verdict'],
                    verdictDetail=v['detail']) for v in folded['rows']]
    emit({'pass': folded['verdict'] == 'pass', 'results': results, 'caveat': body['caveat'],
          'wedged': [r['board'] for r in results if r.get('ran') and
                     r.get('cleanup', {}).get('state') in ('pending', 'unknown')],
          'reportPath': str(Path(args.run_dir) / 'hil_report.json')})
    return 0


def held_by(name, reason):
    state, rec = A.lock.record_state(name)
    if state == 'unreadable':   # is_locked reads the record, not the flock: the hold may still stand
        raise Refused(f'{name} has an unreadable holder record: whether {reason!r} holds it is unknown')
    # a protected task's record (cleanupOwed) is never a manual hold: one ended failed keeps it for the next take
    if (state != 'record' or rec.get('reason') != reason or rec.get(A.lock.CLEANUP_OWED)
            or not A.lock.holder_alive(rec)):
        raise NotHeld(f'{name} is not held under reason {reason!r} by a live holder (record: {rec})')


@contextlib.contextmanager
def one_session_command(name):
    """One session command at a time under the board's hold, from any tree or OS user (agentrc hil_lock.session_mutex,
    taken before the hold is validated): the hold admits every command under its reason, and a command a dropped ssh
    left running must finish, its pending children recorded, before the next one starts."""
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(A.lock.session_mutex(name))
    except A.lock.SessionBusy as e:
        raise NotAdmitted(f'another session command on {name} is still running: {e}')
    except A.lock.LockUnavailable as e:
        raise NotAdmitted(f'the session mutex of {name} is unavailable: {e}')
    with stack:
        yield


def manual(args):
    try:
        with one_session_command(args.board):
            return _manual(args)
    except NotAdmitted as e:
        record_refusal(session_run_dir(args), {'pass': False, 'board': args.board, 'error': str(e)})
        raise


def record_refusal(run_dir, out):
    """A refused session command's result.json, which outlives a dropped ssh session as every command's does."""
    with contextlib.suppress(OSError):
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / 'result.json').write_text(json.dumps(out) + '\n')


def _manual(args):
    """A session command on a board the caller holds: OPS[args.cmd](args, board, run_dir, tracker, manifest) -> row.
    The JSON goes to stdout and to result.json in the run dir, which outlives a dropped ssh session."""
    held_by(args.board, args.under_hold)   # first: restore --release releases after any later refusal
    if args.cmd == 'restore' and args.release:
        return _restore_and_release(args)
    out, code, _ = _session_op(args, session_run_dir(args))
    emit(out)
    return code


def _session_inputs(args):
    manifest = verify_staged(args.staged) if args.staged else None
    roster = load_roster(args.roster)
    if args.board not in roster:
        raise Refused(f'{args.board} is not in {args.roster}')
    return roster, manifest


def session_run_dir(args):
    """This invocation's own run dir, created exclusively: <board>-<cmd>-<time>, suffixed -2, -3, ... when another
    invocation has that one, so no command's report or logs replace another's. When it cannot be created, the path
    is returned anyway, for the command's own handling of a dir it cannot make."""
    parent = P.ROOT / 'build' / 'hil-manual'
    stem, n = f'{args.board}-{args.cmd}-{time.strftime("%Y%m%d-%H%M%S")}', 1
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return parent / stem
    while True:
        d = parent / (stem if n == 1 else f'{stem}-{n}')
        try:
            d.mkdir()
            return d
        except FileExistsError:
            n += 1
        except OSError:
            return d


def _session_op(args, run_dir):
    """(the command's JSON, its exit code, the interrupt it turned into exit 4 or None), the JSON also in run_dir's
    result.json. A restore records its outcome in the board's cleanup log: one that failed, was refused or raised as a
    failure, a passing one as the restoration of the failure seen before it ran."""
    found = A.lock.open_cleanup_failures(args.board)
    tracker, extra, interrupt = None, A.lock.failure_report(found), None
    try:
        roster, manifest = _session_inputs(args)
        run_dir.mkdir(parents=True, exist_ok=True)
        tracker = Tracker(run_dir)
        if why := legacy_pending(args.board):
            extra['previousPending'] = why
        refuse_busy(args.board, roster[args.board])
        row = OPS[args.cmd](args, roster[args.board], run_dir, tracker, manifest)
        out, code = {'pass': row['pass'], 'board': args.board, **row, 'survivors': [], 'log': str(tracker.log),
                     **extra}, 0 if row['pass'] else 1
    except BaseException as e:   # an interrupt or crash can leave a child as unproven as Unclean does
        pending = tracker.pending if tracker else []
        if not pending and not isinstance(e, Unclean):
            why = args.cmd == 'restore' and log_failure(
                args.board, f'restore refused or raised: {type(e).__name__}: {e}', [])
            if why and isinstance(e, Refused):
                e.args = (f'{e}; {why}',)   # its type kept
            elif why:
                e.add_note(why)
            if isinstance(e, Refused):
                record_refusal(run_dir, {'pass': False, 'board': args.board, 'error': str(e), **extra})
            raise
        error = f'a child outlived its operation: {type(e).__name__}: {e}'
        out, code = {'pass': False, 'board': args.board, 'error': error, 'survivors': pending,
                     'logError': log_failure(args.board, error, pending),
                     'note': "logged in the board's cleanup log, which the next task on it reports", **extra}, 4
        interrupt = None if isinstance(e, Exception) else e
    else:
        if args.cmd == 'restore':
            why = (note_restored(args.board, found, f'{args.board}: {row.get("state")}') if row['pass'] else
                   log_failure(args.board, f'restore failed: {row.get("evidence")}', tracker.pending))
            if why:
                out['cleanupLog'] = why
    (run_dir / 'result.json').write_text(json.dumps(out) + '\n')
    return out, code, interrupt


def refuse_busy(name, board):
    """The busy check a session command runs itself, outside any board task: Refused when it names users of the
    board's probe or cannot tell."""
    try:
        users = probe_busy(board)
    except Exception as e:
        raise Refused(f'{name}: probe check: {type(e).__name__}: {e}')
    if users:
        raise Refused(f'board busy: {name} in use by {A.lock.users_text(users):.500}')


def _restore_and_release(args):
    """restore --release: the hold is released whatever the restore did, inside the caller's one_session_command.
    Exit 0 restored and released, RESTORE_FAILED released after a restore that failed or was refused,
    RELEASE_FAILED not released (the hold may still stand); an interrupt propagates once the release ran."""
    out, code, interrupted, hold = {'pass': False, 'board': args.board}, None, None, None
    run_dir = session_run_dir(args)
    try:
        try:
            out, code, interrupted = _session_op(args, run_dir)
        except Exception as e:
            out['error'] = '; '.join([str(e) if isinstance(e, Refused) else f'{type(e).__name__}: {e}',
                                      *getattr(e, '__notes__', ())])
        except BaseException as e:
            out['error'], interrupted = f'{type(e).__name__}: {e}', e
        finally:
            # a signal from here on waits until the release ran and its verdict is out
            hold = A.process.InterruptHold()
            out['released'] = release_hold(args.board)
        restored = code == 0 and out.get('pass') is True
        out['restored'] = restored
        if out['released']['exit'] != 0:
            code = RELEASE_FAILED
        else:
            code = 0 if restored else RESTORE_FAILED
        out['pass'] = code == 0
        try:   # the final verdict, released included, replaces the restore's own result.json
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / 'result.json').write_text(json.dumps(out) + '\n')
        except OSError as e:
            out['resultError'] = f'{run_dir / "result.json"} not written: {e}'
        emit(out)
    finally:
        if hold is not None:
            hold.release()
    if interrupted is not None:
        raise interrupted
    return code


def bundle_root(bundle):
    """The tree-relative dir a session staged a record bundle into (hil_remote.py), or the checkout."""
    if not bundle:
        return P.ROOT
    d = (P.ROOT / bundle).resolve()
    if not d.is_relative_to(P.ROOT.resolve()) or not d.is_dir():
        raise Refused(f'--bundle {bundle} is not a directory inside {P.ROOT}')
    return d


def admit_sketch(args, sketch, run_dir, manifest, experimental_ok):
    base = bundle_root(args.bundle)
    rec, images = admit(base / args.build_record, args.board, args.roster, run_dir, manifest=manifest,
                        experimental_ok=experimental_ok, base=base)
    if sketch not in images:
        raise Refused(f'{args.build_record} has no sketch {sketch}; it has {sorted(images)}')
    return {'record': str(args.build_record), 'experimental': rec['experimental']}, images[sketch], images


def op_flash(args, board, run_dir, tracker, manifest):
    meta, image, _ = admit_sketch(args, args.sketch, run_dir, manifest, True)
    return {**meta, **flash_only(args.board, board, image, run_dir, tracker)}


def failed_report(path):
    """A `restore --report` input: a run report or a commissioning result.json, both with results rows; a session
    command's result.json has none."""
    try:
        failed = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        raise Refused(f'--report {path}: {e}')
    if why := report_body_error(failed, ('results',)):
        raise Refused(f'--report {path} is no run report or commissioning result: {why}')
    if bad := [i for i, row in enumerate(failed['results'])
               if not isinstance(row, dict) or 'board' not in row or not isinstance(row.get('cleanup'), dict)]:
        raise Refused(f'--report {path}: results rows {bad[:5]} have no board and cleanup object')
    return failed


def op_restore(args, board, run_dir, tracker, manifest):
    if args.report:
        failed = failed_report(args.report)
        cleanups = [row['cleanup'] for row in failed['results'] if row['board'] == args.board]
        receipts = [r for c in cleanups for r in c.get('receipts', [])]
        for c in cleanups:
            left = cleanup_evidence(c.get('pending', []))
            receipts += [r for r in left['receipts'] + left['retained'] if r not in receipts]
        open_receipts = [r for r in receipts if not proven_ended(r)]
        if open_receipts:
            raise Refused(f'children of the failed run are not proven ended: {open_receipts}')
    meta, _, images = admit_sketch(args, restore_sketch(args.board), run_dir, manifest, False)
    return {**meta, **restore(args.board, board, images, run_dir, tracker)}


def release_hold(name):
    """End the caller's hold once its board is restored; under the session lock, so no command slips in between.
    The helper runs in its own session and a SIGINT/SIGTERM to the caller waits for it (bounded by its timeout): a
    signal to the caller's group (a tty Ctrl-C, `timeout`) would kill it before it signalled the holder."""
    hold = A.process.InterruptHold()
    try:
        r = subprocess.run([sys.executable, str(A.root / LOCK_SCRIPT), 'release', name],
                           capture_output=True, text=True, timeout=30, start_new_session=True)
    finally:
        hold.release()
    return {'exit': r.returncode, 'output': (r.stdout + r.stderr).strip()[-1000:]}


def cmd_release(args):
    """End a hold its session never saw confirmed (an ssh drop after the holder's ack): only one recorded under the
    session's own reason, so a session that lost the race cannot end the winner's. Nothing ran under it: no restore."""
    with one_session_command(args.board):
        try:
            held_by(args.board, args.under_hold)
        except NotHeld as e:
            emit({'pass': False, 'board': args.board, 'held': False, 'error': str(e)})
            return NOT_HELD
        released = release_hold(args.board)
    emit({'pass': released['exit'] == 0, 'board': args.board, 'released': released})
    return 0 if released['exit'] == 0 else 1


def run_child(argv, timeout, tracker):
    r = tracker.run(argv, timeout=timeout)
    tracker.check()
    out = _text(r.stdout) + _text(r.stderr)
    return {'pass': r.returncode == 0, 'exit': r.returncode, 'output': out[-4000:]}


def op_exec(args, board, run_dir, tracker, manifest):
    return run_child(args.argv, args.timeout, tracker)


def usj_at(dbg):
    """The roster's USB-Serial/JTAG bus-port (debug.usb_port), once the device there is 303a:1001 with serial debug.uid
    within one enumeration (hil_openocd_esp.usj_location pinned to that port)."""
    return A.esp().usj_location(dbg['uid'], dbg['usb_port'])


def esp_openocd(dbg, chip):
    """openocd-esp32 on the board's USB-Serial/JTAG through agentrc's hil_openocd_esp checks: the verified build and its
    own scripts, the USJ pinned by bus-port before its serial (a serial alone opens every 303a:1001 on the host first),
    and ESP_FLASH_SIZE 0 before the target cfg, so gdb-attach skips its `reset halt` for memory protection
    (esp_common.cfg:321). ValueError or RuntimeError when the route cannot be built."""
    esp = A.esp()
    found, cfgs = esp.admit({'name': 'openocd_esp', 'uid': dbg['uid'], 'args': dbg['openocd']})
    if found != chip:
        raise ValueError(f'debug.openocd names {found}, the board is an {chip}')
    tool = esp.find_openocd(dbg['tool'])
    esp.check_cfgs(found, cfgs, tool['scripts'])
    files = [os.path.join(tool['scripts'], c) for c in cfgs]
    return [tool['exe'], '-s', tool['scripts'], '-c', 'tcl port disabled', '-c', 'telnet port disabled',
            '-c', 'set ESP_FLASH_SIZE 0', '-f', files[0], '-c', f'adapter usb location {usj_at(dbg)}',
            '-c', f'adapter serial {dbg["uid"]}', *(w for f in files[1:] for w in ('-f', f))]


def gdb_argv(name, board, elf, commands):
    """gdb in batch mode (gdb-multiarch; Espressif's for the chip on debug.tool openocd-esp32) over an openocd it starts on a pipe, configured by the resolved debug.openocd (the
    board registry's route, else the roster's) and pinned to the board's probe. The firmware must run on once gdb ends:
    - openocd halts the target on gdb's connect and has no default gdb-detach handler, so one resumes it; it runs when
      the connection closes (gdb_server.c gdb_connection_closed), i.e. when gdb exits, not at `detach`;
    - with a memory map openocd probes every flash bank on connect (gdb_server.c gdb_new_connection), and the
      RP2040's probe leaves the QSPI flash out of XIP mode: no map, no probe;
    - without a map gdb takes flash for RAM and would patch a software breakpoint into it, so every breakpoint is
      made a hardware one (openocd.texi, gdb_breakpoint_override).
    debug.tool openocd-esp32 runs Espressif's openocd on the chip's USB-Serial/JTAG (debug.uid, esp_openocd)."""
    dbg = board['debug']
    gdb = 'gdb-multiarch'
    if dbg.get('tool') == 'openocd-esp32':
        chip = B.P.BOARDS[name]['chip']
        openocd = esp_openocd(dbg, chip)
        gdb = ESP_GDB.get(chip)
        if not gdb:
            raise RuntimeError(f'no Espressif gdb listed for {chip} (ESP_GDB)')
        if not shutil.which(gdb):
            raise RuntimeError(f'{gdb}, the {chip} gdb, is not on PATH')
    else:
        probe = {'name': 'openocd', 'uid': board['flasher']['uid'], 'args': dbg['openocd']}
        if board['flasher']['name'] == 'openocd' and 'vid_pid' in board['flasher']:
            probe['vid_pid'] = board['flasher']['vid_pid']
        openocd = A.flash.openocd_cmd_base(probe)
    cfgs = shlex.split(dbg['openocd'])   # the silicon: the RP2350 boards share the rp2040 build family
    handler = next((h for cfg, h in GDB_DETACH_RESUME.items() if cfg in cfgs), '{ resume }')
    openocd += [*GDB_SERVER, '-c', f'foreach t [target names] {{ $t configure -event gdb-detach {handler} }}']
    return [gdb, '-batch', '-nx', '-ex', f'target extended-remote | {shlex.join(openocd)}',
            *(w for c in commands for w in ('-ex', c)), elf]


def op_gdb(args, board, run_dir, tracker, manifest):
    if not board.get('debug', {}).get('openocd'):
        raise Refused(f"neither agentrc's board registry nor {args.roster} gives {args.board} a debug route "
                      f'(debug.openocd)')
    meta, image, _ = admit_sketch(args, args.sketch, run_dir, manifest, True)
    dbg, uid, mode = board['debug'], image['uid'], dut_port_debug_mode(board)
    if mode is not None and uid.lower() != dbg['uid'].lower():
        # the DUT's own port: its USB-Serial/JTAG is there only while an image on that stack runs
        raise Refused(f'{args.board}: its debug route is the USB-Serial/JTAG {dbg["uid"]} on the DUT\'s own usb_port '
                      f'{dbg["usb_port"]}, there only under a {IDENTITY_MENU}={mode} image; {args.sketch} is built '
                      f'{image["fqbn"]} and enumerates as {uid}')
    if dbg.get('tool') == 'openocd-esp32':
        esp_guard(dbg['uid'], tracker)
    try:
        argv = gdb_argv(args.board, board, image['elf'], args.ex)
    except (ValueError, RuntimeError) as e:
        return {**meta, 'pass': False, 'detail': f'debug route: {e}'}
    return {**meta, **run_child(argv, args.timeout, tracker)}


def op_console(args, board, run_dir, tracker, manifest):
    """Capture the board's console for --seconds into console.log, with console.times (one JSON line per chunk, and
    the reset's mark). --reset resets with the console open: an esptool board through its bridge's EN line (pulse_en),
    any other through its probe."""
    import serial
    try:
        tty = console_tty(board, time.monotonic() + 5)
    except (RuntimeError, TimeoutError) as e:
        return {'pass': False, 'detail': f'console: {e}'}
    buf, times, why = bytearray(), [], ''
    try:
        with serial.Serial(tty, args.baud, timeout=0.2) as port:
            t0 = time.monotonic()
            port.reset_input_buffer()
            if args.reset:
                # an RP2040 core reset keeps USBCTRL attached: without the detach the host keeps a dead device
                detached = '' if board['flasher']['name'] == 'esptool' else detach(args.board, board, None, tracker)
                if detached not in ('', 'detached'):
                    why = f'detach: {detached}'
                else:
                    times.append({'t': round(time.monotonic() - t0, 3), 'reset': True})
                    if board['flasher']['name'] == 'esptool':
                        pulse_en(port)
                    else:
                        why = reset(board['flasher'], tracker)
                        why = why and f'reset: {why}'
            if not why:
                read_console(port, time.monotonic() + args.seconds, buf, times, t0)
    except (serial.SerialException, OSError) as e:   # pyserial's line setters raise a bare OSError
        if tracker.pending:
            raise   # a tracked detach's or reset's own error: _session_op records its unproven child
        why = f'{tty}: {e}'   # the capture so far is kept; the hold stays with the caller
    except KeyboardInterrupt:   # SIGTERM too (main): stopping a capture keeps it
        if tracker.pending:
            raise   # _manual records the detach's or reset's unproven child
        why = f'{tty}: interrupted'
    finally:
        log = run_dir / 'console.log'
        log.write_bytes(buf)
        (run_dir / 'console.times').write_text(''.join(json.dumps(t) + '\n' for t in times))
    return {'pass': not why, 'detail': why or f'{tty}: {len(buf)} bytes in {args.seconds:g} s', 'console': str(log),
            'tail': buf.decode(errors='replace')[-2000:]}


def op_check(args, board, run_dir, tracker, manifest):
    """A device test against the firmware as it runs, no flash: --test (default the restoration test) on the one DUT
    enumerated now with the VID:PID the record gives that test's sketch. It shows the function works, not which image
    is flashed."""
    if role(args.board) == 'host':
        raise Refused(f'{args.board} is a host board: read its console')
    test = args.test or P.RESTORE_TEST['device']
    meta, image, _ = admit_sketch(args, P.TESTS[test], run_dir, manifest, True)
    board = imaged(board, image)
    devs = dut_devices(image['vidPid'], board)
    if len(devs) != 1:
        return {**meta, 'test': test, 'pass': False,
                'detail': f'want one {image["vidPid"]} {dut_name(board)} enumerated, found {len(devs)}'}
    ok, detail = run_test(test, devs[0], tracker, run_dir, board)
    return {**meta, 'test': test, 'pass': ok, 'detail': detail,
            'device': {'busport': devs[0]['busport'], 'devnum': devs[0].get('devnum')}}


OPS = {'flash': op_flash, 'restore': op_restore, 'gdb': op_gdb, 'exec': op_exec, 'console': op_console,
       'check': op_check}


def written(flasher, image):
    """What the flasher wrote: the ELF for openocd, the HEX for J-Link, the flash_args images for esptool and
    openocd_esp."""
    if B.IMAGE_KIND[flasher['name']] == 'esptool':
        return f'{len(image["segments"])} flash_args images'
    return Path(image['hex'] if flasher['name'] == 'jlink' else image['elf']).name


def flash_only(name, board, image, run_dir, tracker):
    what = written(board['flasher'], image)
    if role(name) == 'host':   # no DUT on this host's bus: the console shows what runs
        why = flash(board['flasher'], image, run_dir, tracker)
        return {'pass': not why, 'detail': why or f'flashed {what} (a host board: read its console)',
                **base_state(image)}
    board = imaged(board, image)
    why, detached, dev = flash_and_enumerate(name, board, image, run_dir, tracker)
    if why:
        return {'pass': False, 'detail': why, 'detach': detached, **base_state(image)}
    if not dev:
        return {'pass': True, 'detail': f'flashed {what}; no {image["vidPid"]} {dut_name(board)} enumerated (the '
                                        f'image may not run USB)', **base_state(image)}
    return {'pass': True, 'detail': f'flashed {what}; enumerated as {image["vidPid"]} at {dev["busport"]}',
            'device': {'busport': dev['busport'], 'devnum': dev.get('devnum'), 'after': dev['after']},
            **base_state(image)}


def cmd_commission(args):
    """Find the DUT's identity under Arduino firmware: exactly one device of the record's VID:PID must re-enumerate
    across the flash's reset and again across a probe reset, with one serial (a no_serial board: at one port); the
    restoration sketch left running must then pass its role's restore test."""
    roster = load_roster(args.roster)
    if args.board not in roster:
        raise Refused(f'{args.board} is not in {args.roster}')
    if role(args.board) == 'host':
        raise Refused(f'{args.board} is a host board: no DUT enumerates here, its battery checks the console')
    board = roster[args.board]
    run_dir = P.ROOT / 'build' / 'hil-manual' / f'commission-{args.board}-{time.strftime("%Y%m%d-%H%M%S")}'
    run_dir.mkdir(parents=True, exist_ok=True)
    try:   # before the lock: a failure after it would leave a record the next task logs as a failed cleanup
        tracker = Tracker(run_dir)
    except OSError as e:
        raise Refused(f'run dir {run_dir}: {e}')
    out, entered, refusal = {'board': args.board, 'rosterUid': board['uid']}, False, None
    ledger = {'touched': False, 'done': False, 'error': None, 'failure': None}
    task = A.lock.board_task(args.board, 'hil_test.py commission', busy=lambda: probe_busy(board),
                             verdict=lambda task, exc: commission_verdict(task, exc, args, tracker, out, ledger))
    try:
        with task:
            entered = True
            commission(args, board, run_dir, tracker, out, ledger)
    except A.lock.BoardBusy as e:
        refusal = Refused(str(e))
    except (A.lock.BoardLocked, A.lock.LockUnavailable) as e:
        refusal = Refused(f'{args.board}: {e}')
    except KeyboardInterrupt as e:
        task.finish(e)    # an interrupt as its __exit__ was entered left it unrun (BoardTask's limit)
        raise
    except Exception as e:   # a refusal of the body before any hardware access, or the busy check's
        refusal = e if entered else Refused(f'{args.board}: probe check: {type(e).__name__}: {e}')
    if refusal is not None:
        if task.ended_cleanly:
            raise refusal
        # its lock did not end as its clean end said: a blocker, reported as one
        out['error'] = str(refusal) if isinstance(refusal, Refused) else f'{type(refusal).__name__}: {refusal}'
    out.update(A.lock.failure_report(task.cleanup_failures))
    failure = ledger['failure']
    if failure is not None:
        task_fields(failure['cleanup'], task)
        out['results'] = [failure]   # result.json is a `restore --report` input
    if not task.ended_cleanly:
        out['lock'] = task.describe()
    if failure is not None or not task.ended_cleanly:
        (run_dir / 'result.json').write_text(json.dumps(out) + '\n')
        emit(out)
        return 4
    emit(out)
    return 0 if out.get('matchesRoster') else 1


def commission(args, board, run_dir, tracker, out, ledger):
    """The body of a commission's board task, recording in `ledger` what commission_verdict decides on; a failure
    before touching the board is re-raised."""
    by_port = bool(board.get('no_serial'))

    def enumerated(vid_pid):   # {identity: enumeration id}; a serial board's usb_port, when set, must hold it
        if by_port:
            return {d['busport']: d['ino'] for d in devices(vid_pid) if no_serial(d)}
        return {d['serial']: d['ino'] for d in scan(vid_pid)
                if 'usb_port' not in board or d['busport'] == board['usb_port']}
    try:
        if why := legacy_pending(args.board):
            out['previousPending'] = why
        _, images = admit(Path(args.record_dir) / f'{args.board}.build.json', args.board, args.roster, run_dir)
        image = images[restore_sketch(args.board)]
        board = imaged(board, image)
        out['rosterUid'] = board['uid']
        observed = []
        for action in ('flash', 'reset'):
            before = enumerated(image['vidPid'])
            ledger['touched'] = True
            if action == 'flash':
                detach(args.board, board, image['vidPid'], tracker)
                why = flash(board['flasher'], image, run_dir, tracker)
                out.update(base_state(image))
            else:
                detach(args.board, board, image['vidPid'], tracker)
                why = reset(board['flasher'], tracker)
            if why:
                raise RuntimeError(f'{action}: {why}')
            time.sleep(ENUM_TIMEOUT / 4)
            deadline, changed = time.monotonic() + ENUM_TIMEOUT, set()
            while time.monotonic() < deadline and not changed:
                changed = {k for k, ino in enumerated(image['vidPid']).items() if before.get(k) != ino}
                time.sleep(0.5)
            observed.append(sorted(changed))
        out['observed'] = observed
        found = {s for obs in observed for s in obs}
        if not (all(len(o) == 1 for o in observed) and len(found) == 1):
            raise RuntimeError(f'ambiguous: not exactly one device re-enumerated with one '
                               f'{"port" if by_port else "serial"} both times')
        if by_port:
            out['port'] = found.pop()
            out['matchesRoster'] = out['port'] == board['usb_port']
            dev = next(d for d in devices(image['vidPid']) if d['busport'] == out['port'] and no_serial(d))
        else:
            out['serial'] = found.pop()
            out['matchesRoster'] = out['serial'].lower() == board['uid'].lower()
            devs = [d for d in scan(image['vidPid'], out['serial'])
                    if 'usb_port' not in board or d['busport'] == board['usb_port']]
            if len(devs) != 1:
                raise RuntimeError(f'want one {image["vidPid"]} with serial {out["serial"]}, found {len(devs)}')
            dev = devs[0]
        test = P.RESTORE_TEST['device']
        ok, out['cleanup'] = run_test(test, dev, tracker, run_dir, board)
        if not ok:
            raise RuntimeError(f'{restore_sketch(args.board)} left running fails {test}: {out["cleanup"]}')
        ledger['done'] = True
    except BaseException as e:   # after hardware access: the board's state is unknown, its failure logged
        ledger['error'] = e
    if ledger['error'] is not None and not ledger['touched']:
        raise ledger['error']


def commission_verdict(task, exc, args, tracker, out, ledger):
    """The commission's board task's verdict collector: restored once the restoration sketch left running passed its
    restore test, clean when it failed before touching the board, else failed, its tracker's evidence logged and its
    report row in ledger['failure']."""
    if ledger['done']:
        test = P.RESTORE_TEST['device']
        task.restored(evidence=f'{args.board}: {restore_sketch(args.board)} restored, {test} passed')
    elif not ledger['touched'] and not tracker.pending:
        task.clean()
    else:
        error = ledger['error'] or exc
        out['error'] = f'{type(error).__name__}: {error}' if error is not None else 'interrupted'
        ledger['failure'] = {'board': args.board, 'cleanup': {'evidence': out['error'],
                                                              'receipts': list(tracker.receipts)}}
        if tracker.pending:
            ledger['failure']['cleanup']['pending'] = list(tracker.pending)
        task.failed(detail=out['error'], **cleanup_evidence(tracker.pending))


def cmd_lock(rest):
    os.execv(sys.executable, [sys.executable, str(A.root / LOCK_SCRIPT), *rest])


def parse(argv):
    ap = argparse.ArgumentParser(description=(P.__doc__ or __doc__).split('\n')[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('run')
    r.add_argument('-b', '--board', action='append')
    r.add_argument('-t', '--test', action='append', choices=sorted(P.TESTS))
    r.add_argument('--record-dir', default=str(P.ROOT / 'build' / 'hil'))
    r.add_argument('--run-dir')
    r.add_argument('--staged', help='the manifest of a tree hil_remote.py staged (rig side)')
    r.add_argument('roster')
    c = sub.add_parser('commission')
    c.add_argument('-b', '--board', required=True)
    c.add_argument('--record-dir', default=str(P.ROOT / 'build' / 'hil'))
    c.add_argument('roster')
    for name in OPS:
        m = sub.add_parser(name)
        m.add_argument('-b', '--board', required=True)
        m.add_argument('--under-hold', required=True, metavar='REASON')
        m.add_argument('--staged', help='the manifest of a tree hil_remote.py staged (rig side)')
        if name == 'console':
            m.add_argument('--seconds', type=float, default=10, help=f'at most {CONSOLE_MAX}')
            m.add_argument('--baud', type=int, default=115200)
            m.add_argument('--reset', action='store_true', help='reset the target with the console open')
        if name == 'check':
            m.add_argument('--test', choices=P.ROLE_TESTS['device'], help=f'default {P.RESTORE_TEST["device"]}')
        if name not in ('exec', 'console'):
            m.add_argument('--build-record', required=True)
            m.add_argument('--bundle', help='a staged record bundle (tree-relative); --build-record is inside it')
        if name in ('flash', 'gdb'):
            m.add_argument('--sketch', required=True)
        if name == 'restore':
            m.add_argument('--report', help="a failed run's report: its children must be proven ended first")
            m.add_argument('--release', action='store_true',
                           help='then release the hold whatever the restore did (exit 0 restored, '
                                f'{RESTORE_FAILED} restore failed, {RELEASE_FAILED} not released)')
        if name in ('gdb', 'exec'):
            m.add_argument('--timeout', type=float, default=60, help=f'seconds, at most {EXEC_MAX}')
        if name == 'gdb':
            m.add_argument('--ex', action='append', default=[], help='a gdb command, run in order after the attach')
        m.add_argument('roster')
        if name == 'exec':
            m.add_argument('argv', nargs='+')
    rl = sub.add_parser('release')
    rl.add_argument('-b', '--board', required=True)
    rl.add_argument('--under-hold', required=True, metavar='REASON')
    rp = sub.add_parser('report')
    rp.add_argument('run_dir')
    rp.add_argument('-b', '--board', action='append')
    return ap.parse_args(argv)


def run(profile, argv=None):
    """The library's hil_test.py entry point: bind `profile`, then main()."""
    bind(profile)
    return main(argv)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['lock']:
        return cmd_lock(argv[1:])
    args = parse(argv)
    if args.cmd in ('gdb', 'exec') and not 0 < args.timeout <= EXEC_MAX:
        emit({'pass': False, 'error': f'--timeout must be in (0, {EXEC_MAX}]'})
        return 2
    if args.cmd == 'console' and not 0 < args.seconds <= CONSOLE_MAX:
        emit({'pass': False, 'error': f'--seconds must be in (0, {CONSOLE_MAX}]'})
        return 2
    if args.cmd == 'console' and args.baud <= 0:
        emit({'pass': False, 'error': '--baud must be positive'})
        return 2
    if args.cmd in (*OPS, 'release'):
        # a session command runs over ssh: a dropped link must not end it between a child's start and its proof
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
    if args.cmd in ('run', 'commission', *OPS):
        # SIGTERM unwinds as SIGINT does: run_tracked ends the child, and run_board, cmd_commission and _manual
        # record one it could not prove ended
        signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        if args.cmd == 'run':
            return cmd_run(args)
        if args.cmd == 'commission':
            return cmd_commission(args)
        if args.cmd in OPS:
            return manual(args)
        if args.cmd == 'release':
            return cmd_release(args)
        return cmd_report(args)
    except Refused as e:
        emit({'pass': False, 'error': str(e)})
        return NOT_HELD if isinstance(e, NotHeld) else 2
