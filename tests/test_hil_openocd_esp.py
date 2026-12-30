"""skills/hil/scripts/hil_openocd_esp.py, the openocd_esp flasher: roster admission, the verified
openocd-esp32 build and its scripts, the USJ's bus-port from a temp sysfs and udev tree, and the
order of the selectors in the server's argv. Fake tools only: no openocd or board is touched."""
import os
import unittest

if os.name == 'nt':
    raise unittest.SkipTest('hil_openocd_esp is Linux only')

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import importlib.util
import io
import json
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import warnings
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import cut_comm_stat, guard_survivors, proc_open, wait_for  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'skills' / 'hil' / 'scripts'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


oe = load('agentrc_hil_openocd_esp', SCRIPTS / 'hil_openocd_esp.py')
hf = load('agentrc_hil_flash', SCRIPTS / 'hil_flash.py')

SERIAL = '30:ED:A0:E0:C9:02'
BOARD = {'name': 'openocd_esp', 'uid': SERIAL, 'args': '-f board/esp32p4-builtin.cfg'}
SECURITY = {'flashEncryption': 'off', 'secureBoot': 'off', 'source': 'esptool transcript /w/security.txt'}
FTDI_SERIAL = '86666369'
FTDI_BOARD = {'name': 'openocd_esp', 'uid': FTDI_SERIAL, 'args': '-f board/esp32s3-ftdi.cfg'}
FTDI_VID_PID = ('0403', '6010')


ROM = {'esptool': 'esptool-5.3.1', 'baud': 921600, 'reap_grace': 7, 'verbose': True}


def read_op(security=SECURITY, cleanup='done', serial=SERIAL, rom=ROM):
    """read_security's Operation as flash_openocd_esp takes it: its evidence, its child's cleanup, its USJ and the
    esptool settings it ran with."""
    return types.SimpleNamespace(security=security, cleanup=cleanup, serial=serial, rom=rom)


def fresh_locks(test):
    """A new BOARD_LOCK_DIR for the pending registry, so one test's latched session refuses no other."""
    root = tempfile.mkdtemp(prefix='locks_')
    test.addCleanup(shutil.rmtree, root, True)
    for p in (mock.patch.object(oe.hil_lock, 'BOARD_LOCK_DIR', root), mock.patch.dict(oe._UNLISTED, clear=True)):
        p.start()
        test.addCleanup(p.stop)
    return root
BANNER = f'Open On-Chip Debugger {oe.VERIFIED_OPENOCD} (2026-07-03-13:49)'


# openocd-esp32 stand-in: the banner, then a server that logs its listening line and answers the
# token query and the wrapped Tcl commands. FAKE_SCRIPT maps a command, its first word, or
# `<first word>#<n>` for the n-th such command, to "ok:<answer>", "err:<message>", "hang" (never
# answers), "die" (exits without answering), "gate:<file>" (logs a `gated` event, then runs the
# command once <file> exists; "gate:<file>;<action>" then acts as `die`, `err:` or `event:` would)
# or "event:<name>" (logs that target event <name> failed, as target_handle_event does, then runs
# the command and answers success). Started without `noinit`,
# it runs init itself once it listens and before it serves a connection, as openocd does, by
# FAKE_SCRIPT's `init`: "err:<message>" logs the error and exits 1, "die" exits without a line,
# "event:<name>" logs the failed hook and goes on, "hang" never serves, "gate:<file>" waits for
# <file>; every connection may then reset. Started `noinit`, only the connection that sent `init`
# may (server.c:68, openocd.c:140,164), any other's reset answers an empty error and logs why
# (command.c:400-420). Otherwise flash write_image,
# esp verify_bank_hash, flash list and flash read_bank work on FAKE_FLASH, a FAKE_BANK_SIZE image:
# the write erases whole sectors and writes, the verify checks only the 4-byte-aligned prefix as
# verify_bank_hash does; FAKE_CORRUPT=tail corrupts an unaligned segment's last byte, =after_verify
# its first byte after the verify. `target names` lists WAB's targets, whose -work-area-backup
# cget and configure read and set (each configure logs a `wab` event). FAKE_EVENTS gets its argv,
# every command and every signal; it never exits on SIGTERM/SIGINT/SIGHUP, so a test sees a signal
# that would have killed openocd.
FAKE_OPENOCD = r'''#!/usr/bin/env python3
import json, os, re, signal, socket, sys, time
argv = sys.argv[1:]
if argv == ['--version']:
    sys.stderr.write(os.environ['FAKE_BANNER'] + '\n')
    sys.exit(0)
def event(**kw):
    with open(os.environ['FAKE_EVENTS'], 'a') as f:
        f.write(json.dumps(kw) + '\n')
for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(sig, lambda n, _f: event(signal=n))
event(pid=os.getpid(), argv=argv,
      fds=[os.readlink(f'/proc/self/fd/{fd}') for fd in os.listdir('/proc/self/fd') if os.path.exists(f'/proc/self/fd/{fd}')])
cs = [argv[i + 1] for i, a in enumerate(argv) if a == '-c']
search = [argv[i + 1] for i, a in enumerate(argv) if a == '-s']
def find(name):
    # configuration.c find_file: absolute or relative to the cwd first, then every -s dir
    for path in [name] + [os.path.join(d, name) for d in search]:
        if os.path.isfile(path):
            return os.path.abspath(path)
def resolve(name, out):
    path = find(name)
    out.append(path)
    if path:
        for inner in re.findall(r'source \[find (\S+)\]', open(path).read()):
            resolve(inner, out)
resolved = []
for i, a in enumerate(argv):
    if a == '-f':
        resolve(argv[i + 1], resolved)
event(cwd=os.getcwd(), cwdEntries=sorted(os.listdir('.')), resolved=resolved)
log = argv[argv.index('-l') + 1]
def say(line):
    with open(log, 'a') as f:
        f.write(line + '\n')
if os.environ.get('FAKE_EXIT_AT_START'):
    sys.exit(int(os.environ['FAKE_EXIT_AT_START']))
token = os.environ.get('FAKE_OTHER_TOKEN') or next(c.split()[2] for c in cs if c.startswith('set ESPS_SESSION '))
port = next(int(c.split()[2]) for c in cs if c.startswith('tcl port '))
script = json.loads(os.environ.get('FAKE_SCRIPT', '{}'))
srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(('127.0.0.1', port)); srv.listen(4)
if os.environ.get('FAKE_NO_LISTEN'):
    time.sleep(120)
say(f'Info : Listening on port {port} for tcl connections')
noinit = 'noinit' in cs
if not noinit:
    action = script.get('init', '')
    event(startup_init=action)
    kind, _, text = action.partition(':')
    if kind == 'err':
        say(f'Error: {text}')
        sys.exit(1)
    if action == 'die':
        os._exit(3)
    if action == 'hang':
        time.sleep(120)
    if kind == 'gate':
        while not os.path.exists(text):
            time.sleep(0.01)
    if kind == 'event':
        say(f'Error: [esp32p4.hp.cpu0] Execution of event {text} failed:')
    say('Info : startup init done')
sent = {}
WRAPPED = re.compile(r'^set hil_r \[catch \{(.*)\} hil_m\]; set hil_done (\d+); if \{\$hil_r\} \{set hil_m "HIL-ERR \$hil_m"\} else \{set hil_m "HIL-OK \$hil_m"\}$', re.S)
DONE_QUERY = 'if {[info exists hil_done]} {set hil_done} else {list}'
done, held, initialized = 0, [], False
FLASH, BANK = os.environ.get('FAKE_FLASH'), int(os.environ.get('FAKE_BANK_SIZE', '0'), 0)
def image():
    with open(FLASH, 'rb') as f:
        return bytearray(f.read())
def store(img):
    with open(FLASH, 'wb') as f:
        f.write(img)
def read(path):
    with open(path, 'rb') as f:
        return f.read()
def write(path, addr):
    data = read(path)
    img, n = image(), len(data)
    end = -(-(addr + n) // 4096) * 4096
    img[addr:end] = b'\xff' * (end - addr)
    img[addr:addr + n] = data
    if os.environ.get('FAKE_CORRUPT') == 'tail' and n % 4:
        img[addr + n - 1] ^= 0xff
    store(img)
    say(f'Info : wrote {n} bytes from file {path}')
    return 'HIL-OK '
def verify(path, addr):
    data, img = read(path), image()
    n = len(data) & ~3
    if img[addr:addr + n] != data[:n]:
        say('Error: hash mismatch')
        return 'HIL-ERR hash mismatch'
    if os.environ.get('FAKE_CORRUPT') == 'after_verify':
        img[addr] ^= 1
        store(img)
    return 'HIL-OK '
WAB = {'esp32p4.hp.cpu0': '1', 'esp32p4.hp.cpu1': '0'}
def model(cmd):
    if m := re.fullmatch(r'flash write_image erase \{(\S+)\} (0x[0-9a-f]+)', cmd):
        return write(m[1], int(m[2], 16))
    if m := re.fullmatch(r'esp verify_bank_hash 0 \{(\S+)\} (0x[0-9a-f]+)', cmd):
        return verify(m[1], int(m[2], 16))
    if cmd == 'target names':
        return 'HIL-OK ' + ' '.join(WAB)
    if m := re.fullmatch(r'(\S+) cget -work-area-backup', cmd):
        return 'HIL-OK ' + WAB[m[1]]
    if m := re.fullmatch(r'(\S+) configure -work-area-backup ([01])', cmd):
        WAB[m[1]] = m[2]
        event(wab=dict(WAB))
        return 'HIL-OK '
    if cmd == 'flash list':
        return ('HIL-OK {\n    name       {esp32p4.hp.cpu0.flash}\n    driver     esp32p4\n    base       0x00000000\n'
                f'    size       0x{BANK:x}\n    bus_width  0\n    chip_width 0\n    target     esp32p4.hp.cpu0\n}}\n'
                '{\n    name       {esp32p4.hp.cpu0.irom}\n    driver     esp32p4\n    base       0x40000000\n'
                '    size       0x0\n}\n')
    if m := re.fullmatch(r'flash read_bank 0 \{(\S+)\} (0x[0-9a-f]+) (\d+)', cmd):
        off, n = int(m[2], 16), int(m[3])
        with open(m[1], 'wb') as f:
            f.write(image()[off:off + n + int(os.environ.get('FAKE_READ_DELTA', '0'))])
        return 'HIL-OK '
    say(f'Info : {cmd} done')
    return 'HIL-OK '
def run(cmd):
    first = cmd.split()[0] if cmd.split() else ''
    sent[first] = sent.get(first, 0) + 1
    action = script.get(cmd, script.get(f'{first}#{sent[first]}', script.get(first)))
    if action is None:
        return model(cmd)
    if action == 'hang':
        time.sleep(120)
    if action == 'die':
        os._exit(3)
    if action == 'defer':
        return None
    kind, _, text = action.partition(':')
    if kind == 'slow':
        time.sleep(float(text))
        return model(cmd)
    if kind == 'gate':
        path, _, action = text.partition(';')
        event(gated=cmd)
        while not os.path.exists(path):
            time.sleep(0.01)
        if not action:
            return model(cmd)
        if action == 'die':
            os._exit(3)
        kind, _, text = action.partition(':')
    if kind == 'err':
        say(f'Error: {text}')
        return f'HIL-ERR {text}'
    if kind in ('event', 'eventerr'):
        say(f'Error: [esp32p4.hp.cpu0] Execution of event {text} failed:')
        say('Traceback (most recent call last):')
        return model(cmd) if kind == 'event' else f'HIL-ERR {text}'
    say(f'Info : {cmd} done')
    return f'HIL-OK {text}'
def reply(conn, text):
    try:
        conn.sendall(text.encode() + b'\x1a')
    except OSError:
        pass                        # the client gave up; the command has run all the same
def serve(conn):
    global done, initialized
    buf, conn_init = b'', not noinit     # in exec mode: every connection after a startup init
    while True:
        try:
            chunk = conn.recv(65536)
        except OSError:
            return                  # reset by a client that died
        if not chunk:
            return
        buf += chunk
        while b'\x1a' in buf:
            raw, buf = buf.split(b'\x1a', 1)
            cmd = raw.decode()
            if 'ESPS_SESSION' in cmd:
                event(tcl='token?')
                reply(conn, token)
                continue
            if cmd == DONE_QUERY:
                event(tcl='done?')
                reply(conn, str(done) if done else '')
                continue
            if cmd == 'shutdown':
                event(tcl='shutdown')
                reply(conn, '')
                if os.environ.get('FAKE_IGNORE_SHUTDOWN'):
                    continue
                conn.close()
                say('shutdown command invoked')
                sys.exit(int(os.environ.get('FAKE_SHUTDOWN_RC', '0')))
            m = WRAPPED.match(cmd)
            event(tcl=m[1] if m else cmd)
            if m and m[1].split()[:1] == ['reset'] and not conn_init:
                say("Error: The 'reset' command must be used after 'init'.")
                answer = 'HIL-ERR '
            elif m and m[1] == 'init' and initialized:      # returns early, mode unchanged (openocd.c:115-117)
                answer = 'HIL-OK '
            else:
                answer = run(m[1]) if m else 'unwrapped'
            if m and m[1] == 'init':
                conn_init = initialized = True
            if answer is None:
                held.append(conn)   # its frame stays unread while the next connection is served
                return
            if m:
                done = int(m[2])
            reply(conn, answer)
while True:
    conn, _ = srv.accept()
    serve(conn)
'''


def executable(path, body):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def fake_install(root, banner=BANNER, chips=('esp32p4', 'esp32c3'), board_body=None, tool=None, ftdi_extra=''):
    """<root>/bin/openocd printing `banner` (or `tool`), and <root>/share/openocd/scripts as an
    install has it, the FTDI_BOARDS routes included."""
    (root / 'bin').mkdir(parents=True, exist_ok=True)
    executable(root / 'bin' / 'openocd', tool or f'#!/bin/sh\necho "{banner}" >&2\n')
    scripts = root / 'share' / 'openocd' / 'scripts'
    for sub in ('board', 'target', 'interface'):
        (scripts / sub).mkdir(parents=True, exist_ok=True)
    (scripts / 'target' / 'esp_common.cfg').write_text('proc check_image_revision {filename exit} {\n}\n')
    (scripts / 'interface' / 'esp_usb_jtag.cfg').write_text('adapter driver esp_usb_jtag\n')
    for chip in chips:
        (scripts / 'target' / f'{chip}.cfg').write_text('source [find target/esp_common.cfg]\n')
        (scripts / 'board' / f'{chip}-builtin.cfg').write_text(
            board_body or f'# example\n\nsource [find interface/esp_usb_jtag.cfg]\nsource [find target/{chip}.cfg]\n')
    (scripts / 'target' / 'esp32.cfg').write_text('')    # a chip without a USJ
    (scripts / 'interface' / 'ftdi').mkdir(exist_ok=True)
    for board, (chip, iface, lines) in oe.FTDI_BOARDS.items():
        (scripts / 'target' / f'{chip}.cfg').write_text('source [find target/esp_common.cfg]\n')
        (scripts / iface).write_text('# example\n' + ''.join(f'{ln}\n' for ln in lines) + ftdi_extra)
        (scripts / board).write_text(f'source [find {iface}]\nsource [find target/{chip}.cfg]\n')
    return root / 'bin' / 'openocd', scripts


def setUpModule():
    guard_survivors(__name__)


class FakeBus:
    """A temp /sys/bus/usb/devices and /run/udev/data, swapped into the module's usb_observe."""

    def __init__(self, test):
        td = tempfile.TemporaryDirectory()
        test.addCleanup(td.cleanup)
        self.sys, self.udev = Path(td.name) / 'sys', Path(td.name) / 'udev'
        self.sys.mkdir()
        self.udev.mkdir()
        for name, path in (('SYS_USB_DEVICES', self.sys), ('UDEV_DATA', self.udev)):
            p = mock.patch.object(oe.usb_observe, name, str(path))
            p.start()
            test.addCleanup(p.stop)

    def add(self, busport, serial=SERIAL, *, vid_pid=oe.USJ_VID_PID, bus=5, dev=14, udev=True, sysfs=True,
            product=None, iserial=None):
        d = self.sys / busport
        d.mkdir()
        # the cached device descriptor: iSerialNumber at offset 16, 0 for a device without a serial string
        if iserial is None:
            iserial = 0 if serial is None else 3
        (d / 'descriptors').write_bytes(bytes(16) + bytes([iserial, 1]))
        if product is not None:
            (d / 'product').write_text(f'{product}\n')
        for name, value in (('idVendor', vid_pid[0]), ('idProduct', vid_pid[1]), ('busnum', bus), ('devnum', dev)):
            (d / name).write_text(f'{value}\n')
        if serial is not None and sysfs:
            (d / 'serial').write_text(f'{serial}\n')
        if serial is not None and udev:
            (self.udev / f'c189:{(bus - 1) * 128 + dev - 1}').write_text(f'E:ID_SERIAL_SHORT={serial}\n')
        return d


class Admit(unittest.TestCase):
    def test_a_board_cfg_or_the_usj_interface_with_a_target(self):
        self.assertEqual(oe.admit(BOARD), ('esp32p4', ['board/esp32p4-builtin.cfg']))
        pair = {**BOARD, 'args': '-f interface/esp_usb_jtag.cfg  -f target/esp32c3.cfg'}
        self.assertEqual(oe.admit(pair), ('esp32c3', ['interface/esp_usb_jtag.cfg', 'target/esp32c3.cfg']))

    def test_anything_that_selects_runs_commands_or_inits_is_refused(self):
        for args in ('', '-f board/esp32p4-builtin.cfg -c init', '-c "adapter serial X" -f board/esp32p4-builtin.cfg',
                     '-f board/esp32p4-builtin.cfg -c "adapter usb location 1-1"', '-s /tmp -f board/esp32p4-builtin.cfg',
                     '-f board/esp32p4-lpcore-builtin.cfg', '-f board/../board/esp32p4-builtin.cfg',
                     '-f board/esp32p4-builtin.cfg -f target/esp32p4.cfg', '-f board/esp32-wrover-kit-3.3v.cfg',
                     '-f interface/ftdi/esp32_devkitj_v1.cfg -f target/esp32.cfg', '-f board/esp32s3-ftdi.cfg -c init',
                     '-f interface/ftdi/esp_ftdi.cfg -f target/esp32s3.cfg', '-f board/../board/esp32s3-ftdi.cfg',
                     '-f target/esp32p4.cfg -f interface/esp_usb_jtag.cfg', '-f board/esp32p4-builtin.cfg -d3',
                     '-f interface/esp_usb_jtag.cfg -f target/esp32p4.cfg -f target/esp32c3.cfg'):
            with self.subTest(args=args), self.assertRaises(ValueError):
                oe.admit({**BOARD, 'args': args})

    def test_an_ftdi_board_cfg_is_its_own_route(self):
        self.assertEqual(oe.admit(FTDI_BOARD), ('esp32s3', ['board/esp32s3-ftdi.cfg']))
        self.assertTrue(oe.is_ftdi(FTDI_BOARD))
        self.assertFalse(oe.is_ftdi(BOARD))
        with self.assertRaises(ValueError):
            oe.is_ftdi({**FTDI_BOARD, 'args': '-f board/esp32s3-ftdi.cfg -c init'})

    def test_a_bus_port_uid_is_refused_on_either_route(self):
        for board in (FTDI_BOARD, BOARD):
            for uid in ('port:5-4.4', 'port:any', '5-4.4'):
                with self.subTest(board=board['args'], uid=uid), self.assertRaisesRegex(ValueError, 'never a bus-port'):
                    oe.admit({**board, 'uid': uid})

    def test_a_vid_pid_another_name_or_an_odd_uid_is_refused(self):
        for f in ({**BOARD, 'vid_pid': '0x303a 0x1001'}, {**BOARD, 'name': 'openocd'}, {**BOARD, 'uid': ''},
                  {**BOARD, 'uid': 'a b'}, {**BOARD, 'uid': 'x;shutdown'}, {**BOARD, 'uid': None}):
            with self.subTest(f=f), self.assertRaises(ValueError):
                oe.admit(f)

    def test_convoy_safe_on_an_admitted_route_only(self):
        self.assertTrue(hf.convoy_safe(BOARD))
        self.assertTrue(hf.convoy_safe({**BOARD, 'args': '-f interface/esp_usb_jtag.cfg -f target/esp32c3.cfg'}))
        self.assertTrue(hf.convoy_safe(FTDI_BOARD))
        self.assertFalse(hf.convoy_safe({**BOARD, 'args': '-f board/unknown.cfg'}))
        self.assertFalse(hf.convoy_safe({**BOARD, 'vid_pid': '0x303a 0x1001'}))


class FindOpenocd(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def test_the_verified_build_and_its_own_scripts(self):
        exe, scripts = fake_install(self.root)
        got = oe.find_openocd(str(exe))
        self.assertEqual(got, {'exe': str(exe), 'banner': BANNER, 'scripts': str(scripts)})

    def test_a_relative_path_is_made_absolute(self):
        exe, _ = fake_install(self.root)
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        self.assertEqual(oe.find_openocd(os.path.join('.', os.path.relpath(exe, self.root)))['exe'], str(exe))

    def test_the_env_override_comes_before_path(self):
        exe, _ = fake_install(self.root)
        with mock.patch.dict(os.environ, {oe.OPENOCD_ENV: str(exe), 'PATH': '/nonexistent'}):
            self.assertEqual(oe.find_openocd()['exe'], str(exe))

    def test_another_build_or_upstream_is_refused(self):
        for banner in ('Open On-Chip Debugger v0.12.0-esp32-20251215 (2025-12-15-10:00)',
                       'Open On-Chip Debugger 0.12.0+dev-01850-geb6f2745b (2026-01-01-00:00)', ''):
            exe, _ = fake_install(self.root, banner=banner)
            with self.subTest(banner=banner), self.assertRaisesRegex(RuntimeError, 'not openocd-esp32'):
                oe.find_openocd(str(exe))

    def test_missing_tool_or_scripts_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, 'not found'):
            oe.find_openocd(str(self.root / 'nope'))
        exe, scripts = fake_install(self.root)
        (scripts / 'target' / 'esp_common.cfg').write_text('# no procs\n')
        with self.assertRaisesRegex(RuntimeError, 'no check_image_revision'):
            oe.find_openocd(str(exe))
        (scripts / 'target' / 'esp_common.cfg').unlink()
        with self.assertRaisesRegex(RuntimeError, 'no openocd-esp32 scripts'):
            oe.find_openocd(str(exe))


class CheckCfgs(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def test_the_installed_usj_route_passes(self):
        _, scripts = fake_install(self.root)
        oe.check_cfgs('esp32p4', ['board/esp32p4-builtin.cfg'], str(scripts))
        oe.check_cfgs('esp32c3', ['interface/esp_usb_jtag.cfg', 'target/esp32c3.cfg'], str(scripts))

    def test_a_chip_without_a_usj_board_cfg_is_refused(self):
        _, scripts = fake_install(self.root)
        with self.assertRaisesRegex(ValueError, 'no board/esp32-builtin.cfg'):
            oe.check_cfgs('esp32', ['interface/esp_usb_jtag.cfg', 'target/esp32.cfg'], str(scripts))

    def test_a_board_cfg_that_does_more_is_refused(self):
        _, scripts = fake_install(self.root, board_body='source [find interface/esp_usb_jtag.cfg]\n'
                                                        'adapter serial X\nsource [find target/esp32p4.cfg]\n')
        with self.assertRaisesRegex(ValueError, 'not the plain USJ board cfg'):
            oe.check_cfgs('esp32p4', ['board/esp32p4-builtin.cfg'], str(scripts))

    def test_a_missing_target_cfg_is_refused(self):
        _, scripts = fake_install(self.root)
        (scripts / 'target' / 'esp32c3.cfg').unlink()
        with self.assertRaisesRegex(ValueError, 'target/esp32c3.cfg is not in'):
            oe.check_cfgs('esp32c3', ['interface/esp_usb_jtag.cfg', 'target/esp32c3.cfg'], str(scripts))


class FtdiCfgs(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)

    def test_the_installed_ftdi_routes_pass(self):
        _, scripts = fake_install(self.root)
        for board, (chip, _, _) in oe.FTDI_BOARDS.items():
            with self.subTest(board=board):
                oe.check_cfgs(chip, [board], str(scripts))

    def test_an_interface_that_differs_from_the_one_read_is_refused(self):
        for extra in ('adapter serial X\n', 'init\n', 'adapter usb location 1-1\n', 'reset_config srst_only\n'):
            _, scripts = fake_install(self.root / str(len(extra)), ftdi_extra=extra)
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, re.escape(repr(extra.strip()))):
                oe.check_cfgs('esp32s3', ['board/esp32s3-ftdi.cfg'], str(scripts))
        _, scripts = fake_install(self.root / 'ch1')
        iface = scripts / 'interface' / 'ftdi' / 'esp_ftdi.cfg'
        iface.write_text(iface.read_text().replace('channel 0', 'channel 1'))
        with self.assertRaisesRegex(ValueError, "'ftdi channel 1' for 'ftdi channel 0'"):
            oe.check_cfgs('esp32s3', ['board/esp32s3-ftdi.cfg'], str(scripts))

    def test_a_board_cfg_that_does_more_or_a_missing_target_is_refused(self):
        _, scripts = fake_install(self.root)
        board = scripts / 'board' / 'esp32s3-ftdi.cfg'
        board.write_text(board.read_text() + 'adapter speed 1000\n')
        with self.assertRaisesRegex(ValueError, 'not the plain FTDI board cfg'):
            oe.check_cfgs('esp32s3', ['board/esp32s3-ftdi.cfg'], str(scripts))
        _, scripts = fake_install(self.root / 'b')
        (scripts / 'target' / 'esp32s3.cfg').unlink()
        with self.assertRaisesRegex(ValueError, 'target/esp32s3.cfg is not in'):
            oe.check_cfgs('esp32s3', ['board/esp32s3-ftdi.cfg'], str(scripts))


class FtdiLocation(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus(self)

    def test_the_one_ftdi_by_serial_and_its_usbfs_node(self):
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, bus=5, dev=52)
        self.bus.add('5-4.6', FTDI_SERIAL, dev=9)                         # same serial, a USJ: not an FTDI
        self.bus.add('5-1', 'OTHER', vid_pid=('0403', '6014'), dev=3)
        self.assertEqual(oe.ftdi_location(FTDI_SERIAL), '5-4.4')
        self.assertEqual(oe.ftdi_node(FTDI_SERIAL), '/dev/bus/usb/005/052')

    def test_a_hidden_serial_attribute_with_a_string_index_is_not_serial_less(self):
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)
        self.bus.add('5-4.2', None, vid_pid=FTDI_VID_PID, dev=15, iserial=3)   # string read failed at enumeration
        with self.assertRaisesRegex(RuntimeError, 'cannot rule out 5-4.2'):
            oe.ftdi_location(FTDI_SERIAL)

    def test_an_ftdi_with_no_serial_string_is_ruled_out(self):
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)
        self.bus.add('5-4.2', None, vid_pid=FTDI_VID_PID, dev=15)         # no `serial` attribute: no EEPROM
        self.assertEqual(oe.ftdi_location(FTDI_SERIAL), '5-4.4')

    def test_missing_ambiguous_or_an_unreadable_serial_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, 'FTDI serial 86666369: no 0403:6010, 0403:6014'):
            oe.ftdi_location(FTDI_SERIAL)
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID)
        d = self.bus.add('5-4.5', None, vid_pid=FTDI_VID_PID, dev=15)
        os.mkfifo(d / 'serial')        # a serial it does not answer: may be any adapter
        with self.assertRaisesRegex(RuntimeError, 'cannot rule out 5-4.5'):
            oe.ftdi_location(FTDI_SERIAL)
        shutil.rmtree(self.bus.sys / '5-4.5')
        self.bus.add('5-4.7', FTDI_SERIAL, vid_pid=('0403', '6014'), dev=16)
        with self.assertRaisesRegex(RuntimeError, 'ambiguous, at 5-4.4, 5-4.7'):
            oe.ftdi_location(FTDI_SERIAL)

    def test_an_admitted_routes_cfgs_pick_the_adapter_to_locate(self):
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)
        self.bus.add('5-3.4', SERIAL, dev=9)
        self.assertEqual(oe.adapter_location(FTDI_SERIAL, ['board/esp32s3-ftdi.cfg']), '5-4.4')
        for cfgs in (['board/esp32p4-builtin.cfg'], ['interface/esp_usb_jtag.cfg', 'target/esp32p4.cfg']):
            with self.subTest(cfgs=cfgs):
                self.assertEqual(oe.adapter_location(SERIAL, cfgs), '5-3.4')
                with self.assertRaisesRegex(RuntimeError, f'USJ serial {FTDI_SERIAL}: no 303a:1001'):
                    oe.adapter_location(FTDI_SERIAL, cfgs)   # a USJ route never takes the FTDI


class JtagSecurity(unittest.TestCase):
    def test_both_fields_decoded_from_the_repeat_data_words(self):
        off = oe.jtag_security('esp32s3', 0xd1f5, 0x400000, source='s')
        self.assertEqual((off['flashEncryption'], off['secureBoot']), ('off', 'off'))
        self.assertIn('EFUSE_RD_REPEAT_DATA1 0x0000d1f5 (SPI_BOOT_CRYPT_CNT 0x0)', off['source'])
        self.assertEqual(oe.admit_security(off), off)
        for d1, d2, want in ((1 << 18, 0, ('on', 'off')), (7 << 18, 0, ('on', 'off')), (0, 1 << 20, ('off', 'on')),
                             (0xffe3ffff, 0xffefffff, ('off', 'off'))):
            got = oe.jtag_security('esp32s2', d1, d2, source='s')
            with self.subTest(d1=hex(d1), d2=hex(d2)):
                self.assertEqual((got['flashEncryption'], got['secureBoot']), want)

    def test_an_even_count_another_chip_or_a_bad_word_is_refused(self):
        for chip, d1, d2, why in (('esp32s3', 3 << 18, 0, 'neither off'), ('esp32p4', 0, 0, 'no checked eFuse base'),
                                  ('esp32s3', -1, 0, '32-bit'), ('esp32s3', 1 << 32, 0, '32-bit'),
                                  ('esp32s3', 0, '0', '32-bit'), ('esp32s3', True, 0, '32-bit')):
            with self.subTest(chip=chip, d1=d1, d2=d2), self.assertRaisesRegex(ValueError, why):
                oe.jtag_security(chip, d1, d2, source='s')


class UsjLocation(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus(self)

    def test_the_one_match_by_serial(self):
        self.bus.add('5-3.4')
        self.bus.add('5-3.1', 'AA:BB:CC:DD:EE:FF', dev=9)
        self.bus.add('5-2', SERIAL, vid_pid=('239a', '00a5'), dev=3)     # same serial, not a USJ
        (self.bus.sys / '5-3.4:1.0').mkdir()                             # an interface
        self.assertEqual(oe.usj_location(SERIAL), '5-3.4')

    def test_udevs_record_comes_before_the_locked_serial(self):
        d = self.bus.add('5-3.4', sysfs=False)
        os.mkfifo(d / 'serial')        # a read of it would block
        self.assertEqual(oe.usj_location(SERIAL), '5-3.4')

    def test_without_a_udev_record_the_bounded_sysfs_read(self):
        self.bus.add('5-3.4', udev=False)
        self.assertEqual(oe.usj_location(SERIAL), '5-3.4')

    def test_missing_is_refused_without_a_serial_only_fallback(self):
        self.bus.add('5-3.1', 'AA:BB:CC:DD:EE:FF')
        with self.assertRaisesRegex(RuntimeError, 'no 303a:1001 with that serial'):
            oe.usj_location(SERIAL)
        with self.assertRaisesRegex(RuntimeError, 'no 303a:1001'):
            oe.usj_location(SERIAL.lower())     # openocd compares exactly

    def test_ambiguous_is_refused(self):
        self.bus.add('5-3.4')
        self.bus.add('3-1', bus=3, dev=2)
        with self.assertRaisesRegex(RuntimeError, 'ambiguous, at 3-1, 5-3.4'):
            oe.usj_location(SERIAL)

    def test_a_usj_whose_serial_cannot_be_read_is_not_ruled_out(self):
        self.bus.add('5-3.4')
        self.bus.add('5-3.1', None, dev=9)
        with self.assertRaisesRegex(RuntimeError, r'cannot rule out 5-3\.1'):
            oe.usj_location(SERIAL)

    def test_an_app_on_espressifs_default_ids_without_a_serial_is_ruled_out(self):
        """ci.lan: an ESP32-S3 running an Arduino image enumerates as 303a:1001 with no serial."""
        self.bus.add('5-3.4', product=oe.USJ_PRODUCT)
        self.bus.add('11-1.3', None, dev=9, product='ESP32S3_DEV')
        self.assertEqual(oe.usj_location(SERIAL), '5-3.4')
        for busport, kw in (('11-1.4', {'product': oe.USJ_PRODUCT}),     # the USJ's product, its serial unread
                            ('11-1.5', {}),                                 # no product to tell
                            ('11-1.6', {'product': 'ESP32S3_DEV', 'sysfs_serial': True})):  # a serial it did not answer
            with self.subTest(busport=busport):
                d = self.bus.add(busport, None, dev=10 + len(busport), product=kw.get('product'))
                if kw.get('sysfs_serial'):
                    os.mkfifo(d / 'serial')          # present but unanswered (a read would block)
                with mock.patch.object(oe.usb_observe, 'read_sysfs',
                                       lambda path, *a: None if path.endswith('/serial') else
                                       Path(path).read_text().strip() if os.path.exists(path) else None), \
                        self.assertRaisesRegex(RuntimeError, f'cannot rule out {re.escape(busport)}'):
                    oe.usj_location(SERIAL)
                shutil.rmtree(d)

    def test_a_usj_that_disappears_mid_walk_is_refused(self):
        d = self.bus.add('5-3.4')
        (d / 'devnum').unlink()
        with self.assertRaisesRegex(RuntimeError, 'disappeared during the walk'):
            oe.usj_location(SERIAL)

    def test_a_change_between_the_two_walks_is_refused(self):
        self.bus.add('5-3.4')
        walks = iter([[('5-3.4', 5, 14)], [('5-3.4', 5, 15)]])
        with mock.patch.object(oe, '_usj_walk', lambda serial: next(walks)), \
                self.assertRaisesRegex(RuntimeError, 're-enumerated during resolution'):
            oe.usj_location(SERIAL)

    def test_a_location_openocd_would_truncate_is_refused(self):
        self.bus.add('5-1.2.3.4.5.6.17')
        with self.assertRaisesRegex(RuntimeError, 'not a location openocd can match'):
            oe.usj_location(SERIAL)


class ServerArgv(unittest.TestCase):
    TOOL = {'exe': '/opt/ocd/bin/openocd', 'scripts': '/opt/ocd/share/openocd/scripts'}

    def argv(self, cfgs):
        return oe.server_argv(self.TOOL, cfgs, '5-3.4', SERIAL, tcl_port=4444, token='t0k', log='/w/openocd.log')

    def test_location_before_serial_both_after_the_interface_and_init_at_startup(self):
        argv = self.argv(['board/esp32p4-builtin.cfg'])
        self.assertEqual(argv, [
            '/opt/ocd/bin/openocd', '-s', '/opt/ocd/share/openocd/scripts', '-c', 'gdb port disabled',
            '-c', 'telnet port disabled', '-c', 'tcl port 4444', '-c', 'set ESPS_SESSION t0k',
            '-f', '/opt/ocd/share/openocd/scripts/board/esp32p4-builtin.cfg', '-c', 'adapter usb location 5-3.4', '-c', f'adapter serial {SERIAL}',
            '-l', '/w/openocd.log'])

    def test_an_ftdi_gets_its_location_and_serial(self):
        argv = oe.server_argv(self.TOOL, ['board/esp32s3-ftdi.cfg'], '5-4.4', FTDI_SERIAL, tcl_port=4444,
                              token='t0k', log='/w/openocd.log')
        self.assertIn('adapter usb location 5-4.4', argv)
        self.assertIn(f'adapter serial {FTDI_SERIAL}', argv)

    def test_with_a_pair_the_selectors_sit_between_interface_and_target(self):
        argv = self.argv(['interface/esp_usb_jtag.cfg', 'target/esp32c3.cfg'])
        i, scripts = argv.index, self.TOOL['scripts']
        self.assertLess(i(f'{scripts}/interface/esp_usb_jtag.cfg'), i('adapter usb location 5-3.4'))
        self.assertLess(i('adapter usb location 5-3.4'), i(f'adapter serial {SERIAL}'))
        self.assertLess(i(f'adapter serial {SERIAL}'), i(f'{scripts}/target/esp32c3.cfg'))
        self.assertLess(i(f'{scripts}/target/esp32c3.cfg'), i('-l'))
        self.assertFalse({'init', 'noinit'} & set(argv))


def no_time_left_for(text):
    """A patch under which Tcl finds no time left to send a command containing `text`: it is never sent."""
    real = oe.esp_session.Tcl._bound

    def bound(tcl, cmd):
        if text in cmd:
            raise TimeoutError('no time left')
        return real(tcl, cmd)
    return mock.patch.object(oe.esp_session.Tcl, '_bound', bound)


def interrupt_wrapping(name):
    """A patch under which a KeyboardInterrupt lands as command `name` is wrapped, before any of it is sent."""
    real = oe._wrap

    def wrap(cmd, seq):
        if cmd == name:
            raise KeyboardInterrupt('SIGTERM')
        return real(cmd, seq)
    return mock.patch.object(oe, '_wrap', wrap)


class SessionCase(unittest.TestCase):
    """A fake openocd-esp32 install, a temp sysfs with the board's USJ, and a work directory.
    Every fake server still running after a test is SIGKILLed: these are stand-ins, never openocd."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.exe, _ = fake_install(self.root, tool=FAKE_OPENOCD)
        self.bus = FakeBus(self)
        self.bus.add('5-3.4')
        self.work = self.root / 'work'
        self.work.mkdir()
        self.events_file = self.root / 'events.jsonl'
        env = mock.patch.dict(os.environ, {'FAKE_BANNER': BANNER, 'FAKE_EVENTS': str(self.events_file)})
        env.start()
        self.addCleanup(env.stop)
        cleanup = mock.patch.object(oe, 'CLEANUP_TIMEOUT', 3)
        cleanup.start()
        self.addCleanup(cleanup.stop)
        self.locks = fresh_locks(self)
        settle = mock.patch.object(oe, 'BOOT_SETTLE', 0)
        settle.start()
        self.addCleanup(settle.stop)
        self.addCleanup(self.reap)
        # a pending session's Popen is dropped with its server running, by design
        filters = mock.patch.object(warnings, 'filters', list(warnings.filters))
        filters.start()
        self.addCleanup(filters.stop)
        warnings.filterwarnings('ignore', r'subprocess \d+ is still running', ResourceWarning)

    def child_cfg(self, **kw):
        """The argument of a CHILD script on this test's fakes."""
        return {'module': str(SCRIPTS / 'hil_openocd_esp.py'), 'sys': str(self.bus.sys), 'udev': str(self.bus.udev),
                'locks': self.locks, 'board': BOARD, 'work': str(self.work), 'openocd': str(self.exe), **kw}

    def reap(self):
        receipts = [json.loads(r.read_text())['pid'] for r in self.work.glob('*/receipt.json')]
        for pid in {*self.pids(), *receipts}:
            if str(self.exe) not in (oe.esp_session.cmdline(pid) or []):    # gone, or a reused pid
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def events(self):
        if not self.events_file.exists():
            return []
        return [json.loads(line) for line in self.events_file.read_text().splitlines()]

    def pids(self):
        return [e['pid'] for e in self.events() if 'pid' in e]

    def tcl(self):
        return [e['tcl'] for e in self.events() if 'tcl' in e]

    def signals(self):
        return [e['signal'] for e in self.events() if 'signal' in e]

    @staticmethod
    def alive(pid):
        try:
            with open(f'/proc/{pid}/stat') as f:
                return f.read().rsplit(')', 1)[1].split()[0] not in ('Z', 'X')
        except OSError:
            return False

    def run_op(self, op, *, timeout=5, script=None, **env):
        env = {**env, **({'FAKE_SCRIPT': json.dumps(script)} if script else {})}
        with mock.patch.dict(os.environ, env):
            return op(timeout=timeout)

    def session(self, work=lambda s: None, board=BOARD, **kw):
        return self.run_op(lambda timeout: oe._run(board, work, workdir=str(self.work), timeout=timeout,
                                                   openocd=str(self.exe)), **kw)

    def fake_adapter_gone(self, gone=True):
        """adapter_gone, recording each pid it is asked about in self.asked."""
        self.asked = []

        def adapter_gone(pid, pidfd):
            self.asked.append(pid)
            return {'gone': gone, 'evidence': 'every usbfs file it holds (fd 7) reports POLLHUP' if gone
                    else 'its usbfs fd 7 is still connected'}
        return mock.patch.object(oe, 'adapter_gone', adapter_gone)

    @staticmethod
    def unreadable_log(after=0):
        """The module's binary reads of openocd.log raise PermissionError after the first `after`."""
        real, reads = open, [0]

        def guarded(path, mode='r', *a, **kw):
            if str(path).endswith('openocd.log') and mode == 'rb':
                reads[0] += 1
                if reads[0] > after:
                    raise PermissionError(13, 'Permission denied', str(path))
            return real(path, mode, *a, **kw)
        return mock.patch.object(oe, 'open', guarded, create=True)

    def assertPending(self, op):
        a, = op.attempts
        self.assertEqual(a.cleanup, 'pending')
        self.assertEqual(a.receipt, op.session['receipt'])
        rec = json.loads(Path(a.receipt).read_text())
        self.assertFalse(rec['closed'])
        for _ in range(50):         # the fake records its pid once it runs
            if self.pids():
                break
            time.sleep(0.1)
        self.assertEqual(self.pids(), [rec['pid']])
        self.assertTrue(self.alive(rec['pid']), 'a pending session must be left running')
        self.assertEqual(self.signals(), [], 'never signalled')

    def assertEnded(self, op):
        a, = op.attempts
        self.assertEqual(a.cleanup, 'done')
        self.assertIsNone(a.receipt)
        self.assertTrue(json.loads(Path(op.session['receipt']).read_text())['closed'])
        self.assertEqual(self.tcl()[-2:], ['reset run', 'shutdown'])
        self.assertEqual(self.signals(), [])


class Lifecycle(SessionCase):
    def test_the_usj_and_server_wait_out_boot_settle_from_the_call_and_the_timeout_follows(self):
        """A controlled clock in place of the module's `time`: admission's own time counts toward the
        settle, the USJ is resolved after it, and the server's deadline starts where the settle ends."""
        class Clock:
            now = 1000.0

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                order.append(('sleep', seconds))
                self.now += seconds
        real_find, real_usj, clock = oe.find_openocd, oe.usj_location, Clock()

        def find_openocd(openocd):
            tool = real_find(openocd)
            clock.now += admission
            return tool

        def usj_location(serial):
            order.append(('usj', clock.now))
            return real_usj(serial)

        def start(session, deadline):
            order.append(('start', clock.now, deadline))
            raise KeyboardInterrupt     # stops before anything spawns
        for admission in (0, 0.25, 1.0, 1.5):     # binary-exact, so the sleep compares equal
            with self.subTest(admission=admission):
                order, clock.now = [], 1000.0
                with mock.patch.object(oe, 'time', clock), mock.patch.object(oe, 'BOOT_SETTLE', 1.0), \
                        mock.patch.object(oe, 'find_openocd', find_openocd), \
                        mock.patch.object(oe, 'usj_location', usj_location), \
                        mock.patch.object(oe.Session, 'start', start), self.assertRaises(KeyboardInterrupt):
                    self.session(timeout=5)
                at = 1000.0 + max(1.0, admission)
                self.assertEqual(order, [('sleep', max(0, 1.0 - admission)), ('usj', at), ('start', at, at + 5)])

    def test_success_is_init_the_work_then_reset_run_and_a_confirmed_shutdown(self):
        op = self.session(lambda s: s.check('esp foo'))
        self.assertEqual(self.tcl(), ['token?', 'done?', 'esp foo', 'reset run', 'shutdown'])
        self.assertEqual((op.returncode, op.attempts[0].kind, op.session['exit']), (0, 'exited', 0))
        self.assertEnded(op)
        self.assertEqual(op.attempts[0].script, 'init\nesp foo\nreset run\nshutdown\n')
        self.assertEqual([s['outcome'] for s in op.steps], ['ok', 'ok', 'ok', 'sent'])
        self.assertIn('Info : startup init done', op.steps[0]['log'])
        self.assertIn('Info : esp foo done', op.steps[1]['log'])
        argv = self.events()[0]['argv']
        self.assertIn('adapter usb location 5-3.4', argv)
        self.assertEqual(op.session['location'], '5-3.4')
        self.assertEqual(Path(op.session['dir']).parent, self.work)

    def test_a_failed_command_that_returned_gets_the_reviewed_end(self):
        op = self.session(lambda s: (s.check('bad'), s.check('never')), script={'bad': 'err:nope'})
        self.assertEqual(self.tcl(), ['token?', 'done?', 'bad', 'reset run', 'shutdown'])
        self.assertEqual(op.returncode, 1)
        self.assertIn('nope', op.session['failure'])
        self.assertEnded(op)

    def test_a_startup_init_that_fails_exits_the_server_and_leaves_cleanup_unknown(self):
        """openocd exits when its startup init fails (openocd.c:306-310): init is `failed` only when the log shows
        it, and the cleanup is never `done`, even with nothing in the log."""
        for action, state in (('err:esp_usb_jtag: could not find or open device!', 'failed'), ('die', 'sent')):
            with self.subTest(action=action):
                op = self.session(script={'init': action})
                a, = op.attempts
                self.assertEqual((op.returncode, a.cleanup, a.receipt), (1, 'unknown', None))
                self.assertIn('init: ', op.session['failure'])
                rec = json.loads(Path(op.session['receipt']).read_text())
                self.assertEqual((rec['closed'], rec['cleanup'], rec['init'], rec['submitted']),
                                 (True, 'unknown', state, 0))
                self.assertEqual([(st['cmd'], st['outcome']) for st in op.steps], [('init', 'outstanding')])
                self.assertEqual('Error: esp_usb_jtag: could not find or open device!' in op.steps[0]['log'],
                                 state == 'failed')
                self.assertEqual(self.tcl(), [])

    def test_an_empty_error_answer_reports_the_logs_errors(self):
        op = self.session(lambda s: s.check('bad'), script={'bad': 'err:'})
        self.assertEqual(op.session['failure'], "'bad' failed: Error: ")

    def test_a_command_outstanding_at_the_timeout_gets_no_cleanup(self):
        t0 = time.monotonic()
        op = self.session(lambda s: s.check('slow'), timeout=2, script={'slow': 'hang'})
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(self.tcl(), ['token?', 'done?', 'slow'])
        self.assertEqual((op.returncode, op.attempts[0].kind), (124, 'timed_out'))
        self.assertEqual(op.steps[-1]['outcome'], 'outstanding')
        self.assertPending(op)

    def test_a_foreign_tcl_server_is_sent_nothing(self):
        op = self.session(FAKE_OTHER_TOKEN='someone-else')
        self.assertEqual(self.tcl(), ['token?'])
        self.assertIn('another server', op.session['failure'])
        self.assertPending(op)

    def test_a_shutdown_that_leaves_the_server_running_is_pending(self):
        with mock.patch.object(oe, 'CLEANUP_TIMEOUT', 0.5):
            op = self.session(FAKE_IGNORE_SHUTDOWN='1')
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'shutdown'])
        self.assertEqual(op.returncode, 1)
        self.assertIn('still runs after shutdown', op.session['failure'])
        self.assertPending(op)

    def test_a_shutdown_exit_code_fails_an_ended_session(self):
        op = self.session(FAKE_SHUTDOWN_RC='1')
        self.assertEqual((op.returncode, op.session['exit']), (1, 1))
        self.assertEnded(op)

    def test_a_failed_reset_run_is_pending_without_shutdown(self):
        op = self.session(script={'reset run': 'err:target not examined'})
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run'])
        self.assertIn("'reset run' failed", op.session['failure'])
        self.assertPending(op)

    def test_an_event_failure_on_the_ends_reset_run_is_pending_without_shutdown(self):
        op = self.session(script={'reset run': 'event:reset-assert-post'})
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'reset run'])
        why = 'event reset-assert-post failed on esp32p4.hp.cpu0'
        self.assertEqual(op.session['failure'], f"'reset run' failed: {why}; asked again: 'reset run' failed: {why}")
        self.assertPending(op)

    def test_a_reset_run_clean_when_asked_again_ends_the_session_and_the_operation_still_fails(self):
        """#734: the end left openocd running, which held the farm for every job."""
        op = self.session(script={'reset#1': 'event:reset-assert-post'})
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'reset run', 'shutdown'])
        self.assertEqual(op.returncode, 1)
        self.assertEqual(op.session['failure'], "'reset run' failed: event reset-assert-post failed on esp32p4.hp.cpu0")
        self.assertEqual([s['outcome'] for s in op.steps], ['ok', 'error', 'ok', 'sent'])
        self.assertEnded(op)
        rec = json.loads(Path(op.session['receipt']).read_text())
        self.assertEqual((rec['closed'], rec['cleanup'], rec['submitted']), (True, 'done', 2))
        self.assertEqual(oe.pending(SERIAL).read(), [], 'its entry withdrawn')

    def test_a_server_left_running_after_the_second_reset_run_keeps_the_first_failure(self):
        with mock.patch.object(oe, 'CLEANUP_TIMEOUT', 1):
            op = self.session(script={'reset#1': 'event:reset-assert-post'}, FAKE_IGNORE_SHUTDOWN='1')
        self.assertEqual(op.session['failure'], "'reset run' failed: event reset-assert-post failed on esp32p4.hp.cpu0; "
                                                'openocd still runs after shutdown')
        self.assertPending(op)

    def test_a_second_reset_run_that_does_not_return_is_pending(self):
        for action, why in (('hang', 'still outstanding after the timeout'), ('err:no target', "asked again: 'reset run' failed: no target")):
            with self.subTest(action), mock.patch.object(oe, 'CLEANUP_TIMEOUT', 1.5):
                self.reap()
                self.events_file.unlink(missing_ok=True)
                fresh_locks(self)
                op = self.session(script={'reset#1': 'event:reset-assert-post', 'reset#2': action})
                self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'reset run'])
                self.assertIn("'reset run' failed: event reset-assert-post failed", op.session['failure'])
                self.assertIn(why, op.session['failure'])
                self.assertPending(op)

    def test_a_reset_run_that_answers_an_error_is_not_asked_again_whatever_its_log_shows(self):
        op = self.session(script={'reset run': 'eventerr:reset-assert-post'})
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run'])
        self.assertPending(op)

    def test_an_event_failure_fails_a_command_that_answered_success(self):
        op = self.session(lambda s: (s.check('a'), s.check('never')), script={'a': 'event:halted'})
        self.assertEqual(self.tcl(), ['token?', 'done?', 'a', 'reset run', 'shutdown'])
        self.assertEqual((op.steps[1]['outcome'], op.steps[1]['answer']), ('error', ''))
        self.assertIn("'a' failed: event halted failed on esp32p4.hp.cpu0", op.session['failure'])
        self.assertEnded(op)

    def test_an_unreadable_log_fails_the_command_and_the_end_stays_pending(self):
        with self.unreadable_log(after=1):
            op = self.session(lambda s: (s.check('a'), s.check('never')))
        self.assertEqual(self.tcl(), ['token?', 'done?', 'a', 'reset run'], 'not asked again')
        self.assertIn("'a' failed: its log could not be read", op.session['failure'])
        self.assertEqual([s['outcome'] for s in op.steps], ['ok', 'error', 'error'])
        self.assertPending(op)

    def test_an_unreadable_log_during_an_interrupt_keeps_the_interrupt_and_its_operation(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGINT))
        timer.start()
        self.addCleanup(timer.cancel)
        with self.unreadable_log(after=1), self.assertRaises(KeyboardInterrupt) as cm:
            self.session(lambda s: s.check('slow'), timeout=30, script={'slow': 'hang'})
        op = cm.exception.operation
        self.assertEqual(op.steps[-1], {**op.steps[-1], 'cmd': 'slow', 'outcome': 'interrupted', 'log': []})
        self.assertPending(op)

    def test_an_event_failure_during_init_is_a_failed_init(self):
        op = self.session(script={'init': 'event:examine-end'})
        self.assertEqual(self.tcl(), ['token?', 'done?'])
        self.assertEqual(json.loads(Path(op.session['receipt']).read_text())['init'], 'failed')
        self.assertIn('init failed: event examine-end failed', op.session['failure'])
        self.assertPending(op)

    def test_the_deadline_passing_between_commands_still_ends_the_session(self):
        op = self.session(lambda s: (time.sleep(1.5), s.check('late')), timeout=1)
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'shutdown'])
        self.assertEqual(op.returncode, 124)
        self.assertEnded(op)

    def test_a_server_that_dies_mid_command_leaves_cleanup_unknown(self):
        op = self.session(lambda s: s.check('x'), script={'x': 'die'})
        a, = op.attempts
        self.assertEqual((op.returncode, a.cleanup, a.receipt), (1, 'unknown', None))
        self.assertTrue(json.loads(Path(op.session['receipt']).read_text())['closed'])

    def test_a_server_that_exits_before_it_listens_leaves_cleanup_unknown(self):
        op = self.session(FAKE_EXIT_AT_START='2')
        self.assertEqual(self.tcl(), [])
        self.assertEqual((op.returncode, op.attempts[0].cleanup, op.session['exit']), (1, 'unknown', 2))
        self.assertEqual(op.steps, ())
        rec = json.loads(Path(op.session['receipt']).read_text())
        self.assertEqual((rec['init'], rec['startupInit'], rec['cleanup']), ('sent', True, 'unknown'))

    def test_a_startup_init_that_hangs_is_pending_at_the_deadline(self):
        op = self.session(timeout=1.5, script={'init': 'hang'})
        self.assertEqual((op.returncode, self.tcl()), (124, []))
        self.assertEqual([(st['cmd'], st['outcome']) for st in op.steps], [('init', 'outstanding')])
        self.assertEqual(json.loads(Path(op.session['receipt']).read_text())['init'], 'sent')
        self.assertPending(op)

    def test_a_startup_init_whose_event_hook_failed_is_failed_though_it_answered(self):
        op = self.session(lambda s: s.check('never'), script={'init': 'event:examine-end'})
        self.assertEqual(self.tcl(), ['token?', 'done?'])
        st, = op.steps
        self.assertEqual((st['cmd'], st['outcome'], st['events']),
                         ('init', 'error', ['event examine-end failed on esp32p4.hp.cpu0']))
        self.assertPending(op)

    def test_a_server_that_never_listens_is_pending(self):
        op = self.session(timeout=1.5, FAKE_NO_LISTEN='1')
        self.assertEqual((op.returncode, self.tcl()), (124, []))
        self.assertPending(op)

    def test_a_parent_interrupt_leaves_the_outstanding_command_pending(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        timer = threading.Timer(1.0, os.kill, (os.getpid(), signal.SIGINT))
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(KeyboardInterrupt) as cm:
            self.session(lambda s: s.check('slow'), timeout=30, script={'slow': 'hang'})
        op = cm.exception.operation
        self.assertEqual((op.returncode, op.attempts[0].kind), (None, 'interrupted'))
        self.assertEqual(op.steps[-1], {**op.steps[-1], 'cmd': 'slow', 'outcome': 'interrupted'})
        self.assertEqual(self.tcl(), ['token?', 'done?', 'slow'])
        self.assertPending(op)

    def test_an_interrupt_during_the_spawn_is_acted_on_once_registered(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = subprocess.Popen

        def spawn_then_interrupt(args, *a, **kw):
            p = real(args, *a, **kw)
            if '--version' not in args:
                signal.raise_signal(signal.SIGINT)     # deferred until the receipt is written
            return p
        with mock.patch.object(oe.subprocess, 'Popen', spawn_then_interrupt), \
                self.assertRaises(KeyboardInterrupt) as cm:
            self.session()
        op = cm.exception.operation
        self.assertEqual(op.attempts[0].kind, 'interrupted')
        self.assertEqual(op.steps, ())
        self.assertPending(op)
        self.assertEqual(self.tcl(), [])

    def test_cfgs_resolve_only_to_the_verified_scripts_whatever_the_cwd(self):
        planted = self.root / 'planted'
        for cfg in ('board/esp32p4-builtin.cfg', 'target/esp32p4.cfg', 'interface/esp_usb_jtag.cfg'):
            (planted / cfg).parent.mkdir(parents=True, exist_ok=True)
            (planted / cfg).write_text('init\n')
        old = os.getcwd()
        os.chdir(planted)
        self.addCleanup(os.chdir, old)
        op = self.session()
        self.assertEqual(op.returncode, 0)
        ev, = [e for e in self.events() if 'resolved' in e]
        scripts = self.exe.parent.parent / 'share' / 'openocd' / 'scripts'
        self.assertEqual(ev['resolved'], [str(scripts / 'board' / 'esp32p4-builtin.cfg'),
                                          str(scripts / 'interface' / 'esp_usb_jtag.cfg'),
                                          str(scripts / 'target' / 'esp32p4.cfg'),
                                          str(scripts / 'target' / 'esp_common.cfg')])
        self.assertEqual(ev['cwdEntries'], [])
        self.assertTrue(ev['cwd'].startswith(op.session['dir']))

    def test_an_interrupt_while_the_record_is_built_still_carries_it(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = oe.Session.cleanup

        def interrupted(s):
            signal.raise_signal(signal.SIGINT)
            return real(s)
        with mock.patch.object(oe.Session, 'cleanup', interrupted), self.assertRaises(KeyboardInterrupt) as cm:
            self.session(script={'init': 'event:examine-end'})
        op = cm.exception.operation
        self.assertIn('init failed', op.session['failure'])
        self.assertPending(op)

    def test_refusals_raise_before_anything_starts(self):
        spaced = self.root / 'a b'
        spaced.mkdir()
        with self.assertRaisesRegex(ValueError, 'workdir'):
            oe._run(BOARD, lambda s: None, workdir=str(spaced), timeout=5, openocd=str(self.exe))
        with self.assertRaisesRegex(RuntimeError, 'no 303a:1001'):
            oe._run({**BOARD, 'uid': 'AA:BB:CC:DD:EE:FF'}, lambda s: None, workdir=str(self.work), timeout=5,
                    openocd=str(self.exe))
        self.assertEqual(self.events(), [])
        self.assertEqual(list(self.work.iterdir()), [])

    def test_a_closing_receipt_that_cannot_be_written_raises_with_the_operation(self):
        real = oe.esp_session.write_receipt

        def full_disk(path, rec):
            if rec['closed']:
                raise OSError(28, 'No space left on device')
            return real(path, rec)
        with mock.patch.object(oe.esp_session, 'write_receipt', full_disk), \
                self.assertRaisesRegex(OSError, 'No space') as cm:
            self.session(lambda s: s.check('esp foo'))
        op = cm.exception.operation
        self.assertEqual((op.returncode, op.attempts[0].cleanup), (0, 'done'))
        self.assertIn('No space left on device', op.session['receiptError'])
        self.assertEqual(self.tcl()[-2:], ['reset run', 'shutdown'])
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': op.session['receipt'], 'uid': os.geteuid()}],
                         'a receipt that does not prove the end keeps its entry (#620)')


class EventFailures(unittest.TestCase):
    def test_only_the_line_target_handle_event_prints_matches(self):
        # from a P4 session's log (openocd-esp32 v0.12.0-esp32-20260703, 2026-10-20)
        lines = ['Error: [esp32p4.hp.cpu0] Failed to write memory (addr=0x500c2064)',
                 'Error: [esp32p4.hp.cpu0] Execution of event reset-assert-post failed:',
                 '/opt/ocd/share/openocd/scripts/target/esp32p4.cfg:43: Error: ',
                 'Info : [esp32p4.hp.cpu0] Reset cause (3) - (Software core reset)',
                 'Info : [esp32p4.hp.cpu0] Execution of event halted failed:',
                 'Error: Execution of event halted failed:',
                 'Error: [esp32p4.hp.cpu1] Execution of event gdb-attach failed: later']
        self.assertEqual(oe._event_failures(lines), ['event reset-assert-post failed on esp32p4.hp.cpu0'])


class ProgramRecord(unittest.TestCase):
    """_program attaches a segment's `program` only once one of its commands has returned."""
    REC = {'file': '/w/app.bin', 'copy': '/w/out/segment_0_0x8000.bin', 'offset': 0x8000}

    def test_an_expired_deadline_sends_nothing_and_leaves_no_record(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        s = oe.Session([], td.name, 1, 'tok')
        s.rec, s.deadline = {'init': 'ok', 'submitted': 0}, time.monotonic() - 1
        rec = dict(self.REC)
        with self.assertRaises(oe._Stop) as cm:
            oe._program(s, rec)
        self.assertTrue(cm.exception.timed_out)
        self.assertEqual((s.steps, 'program' in rec), ([], False))

    def test_what_returned_before_the_deadline_is_kept(self):
        class Expiring:
            def __init__(self):
                self.steps = []

            def ask(self, cmd):
                if self.steps:
                    raise oe._Stop(f'timed out before {cmd!r}', end=True, timed_out=True)
                self.steps.append({'cmd': cmd, 'log': ['Info : checked']})
                return True, 'ok'
        rec = dict(self.REC)
        with self.assertRaises(oe._Stop):
            oe._program(Expiring(), rec)
        self.assertEqual(rec['program'], {'ok': False, 'answer': 'ok', 'log': ['Info : checked'], 'verified': False})


class TclDeadline(unittest.TestCase):
    """One absolute deadline covers the token check and the command's answer: a server slow at
    each in turn may not get the whole budget twice."""

    def test_the_token_check_and_the_answer_share_one_deadline(self):
        srv = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(srv.close)

        def slow_server():
            conn, _ = srv.accept()
            with conn:
                for reply in (b'tok', b'HIL-OK done'):
                    buf = b''
                    while not buf.endswith(b'\x1a'):
                        chunk = conn.recv(4096)
                        if not chunk:
                            return
                        buf += chunk
                    time.sleep(0.25)
                    conn.sendall(reply + b'\x1a')
                conn.recv(1)
        t = threading.Thread(target=slow_server, daemon=True)
        t.start()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        s = oe.Session([], td.name, srv.getsockname()[1], 'tok')
        s.rec = {'init': None, 'submitted': 0}
        s.deadline = time.monotonic() + 0.4
        with self.assertRaises(oe._Stop) as cm:
            s.ask('x')
        self.assertTrue(cm.exception.timed_out)
        self.assertEqual(s.steps[-1]['outcome'], 'outstanding')
        s.tcl.close()

    def test_a_connection_error_waits_for_the_server_no_longer_than_the_deadline(self):
        """A refused connection during the end: the wait for a dying server stops at the end's deadline."""
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        s = oe.Session([], td.name, oe.esp_session.free_ports(1)[0], 'tok')
        s.proc = subprocess.Popen(['sleep', '30'])
        self.addCleanup(s.proc.wait)
        self.addCleanup(s.proc.kill)
        s.rec = {'init': 'ok', 'submitted': 0}
        t0 = time.monotonic()
        with self.assertRaisesRegex(oe._Stop, "'reset run': .*refused"):
            s.end(time.monotonic() + 0.05)
        self.assertLess(time.monotonic() - t0, 0.5)


class ProgrammingCase(SessionCase):
    """A SessionCase with a three-segment build and a flash image to program."""
    BANK = 0x10000

    def setUp(self):
        super().setUp()
        build = self.root / 'build'
        build.mkdir()
        self.files = {}
        for name, size in (('bootloader.bin', 5000), ('partition-table.bin', 1003), ('app.bin', 4096)):
            self.files[name] = build / name
            self.files[name].write_bytes(os.urandom(size))
        self.segs = [{'offset': 0x0, 'file': str(self.files['bootloader.bin']), 'size': 5000},
                     {'offset': 0x2000, 'file': str(self.files['partition-table.bin']), 'size': 1003},
                     {'offset': 0x8000, 'file': str(self.files['app.bin']), 'size': 4096}]
        self.flash = self.root / 'flash.img'
        self.flash.write_bytes(b'\x5a' * self.BANK)

    def flash_op(self, segs=None, *, bank=None, **kw):
        env = {'FAKE_FLASH': str(self.flash), 'FAKE_BANK_SIZE': hex(self.BANK if bank is None else bank), **kw.pop('env', {})}
        security = kw.pop('security', read_op())
        return self.run_op(lambda timeout: oe.flash_openocd_esp(BOARD, self.segs if segs is None else segs,
                                                                 security=security, workdir=str(self.work),
                                                                 timeout=timeout, openocd=str(self.exe),
                                                                 retains_lock=True),
                           **env, **kw)

    SETUP = ['target names', 'esp32p4.hp.cpu0 cget -work-area-backup', 'esp32p4.hp.cpu0 configure -work-area-backup 0',
             'esp32p4.hp.cpu1 cget -work-area-backup', 'esp32p4.hp.cpu1 configure -work-area-backup 0',
             'esp compression off', 'esp encrypt_binary no', 'esp flash_stub_clock_boost on']
    # the fake's targets start with different values, so restoring index 0 to both would show
    RESTORE = ['esp32p4.hp.cpu0 configure -work-area-backup 1', 'esp32p4.hp.cpu1 configure -work-area-backup 0']

    PREFIX = ['reset init', 'flash probe 0', 'flash list', *SETUP]
    PER_SEGMENT = ('check_image_revision {{{copy}}} 0', 'flash write_image erase {{{copy}}} {offset}',
                   'esp verify_bank_hash 0 {{{copy}}} {offset}')
    WRITE, VERIFY = 1, 2

    def expected(self, copies):
        """The commands from the first `reset init` to the last verify, for (copy, offset) pairs."""
        return [*self.PREFIX, *(t.format(copy=c, offset=o) for c, o in copies for t in self.PER_SEGMENT)]

    @staticmethod
    def copies(op):
        return [(r['copy'], f"0x{r['offset']:x}") for r in op.segments]

    def script_key(self, n, which):
        """FAKE_SCRIPT key of segment n's (from 1) PER_SEGMENT[which] command: its copy's path is
        known only once the session runs, so the key is the command's first word and its
        occurrence in expected()."""
        seq = self.expected([(f'<copy{i}>', f'<offset{i}>') for i in range(1, n + 1)])
        end = len(seq) - len(self.PER_SEGMENT) + which + 1
        first = seq[end - 1].split()[0]
        return f'{first}#{sum(c.split()[0] == first for c in seq[:end])}'

    def read_cmds(self, op):
        return [f"flash read_bank 0 {{{r['readBack']['file']}}} 0x{r['offset']:x} {r['readBack']['length']}"
                for r in op.segments]


class Programming(ProgrammingCase):
    def test_each_segment_programmed_in_order_then_read_back_exactly(self):
        op = self.flash_op()
        self.assertEqual(self.tcl(), ['token?', 'done?', *self.expected(self.copies(op)), *self.RESTORE,
                                      *self.read_cmds(op), 'reset run', 'shutdown'])
        self.assertEqual(op.returncode, 0)
        self.assertEqual([e['wab'] for e in self.events() if 'wab' in e][-1],
                         {'esp32p4.hp.cpu0': '1', 'esp32p4.hp.cpu1': '0'})
        copy = op.segments[0]['copy']
        first = [st for st in op.steps if copy in st['cmd']]
        self.assertEqual(op.segments[0]['program']['log'], [ln for st in first for ln in st['log']])
        self.assertIn(f'Info : wrote 5000 bytes from file {copy}', op.segments[0]['program']['log'])
        self.assertEnded(op)
        img = self.flash.read_bytes()
        for rec, seg in zip(op.segments, self.segs):
            data = Path(seg['file']).read_bytes()
            self.assertEqual(img[seg['offset']:seg['offset'] + seg['size']], data)
            self.assertTrue(rec['program']['verified'])
            self.assertEqual((rec['readBack']['match'], rec['readBack']['firstMismatch']), (True, None))
            self.assertEqual(rec['sha256'], hashlib.sha256(data).hexdigest())
        self.assertEqual([r['readBack']['length'] for r in op.segments], [5000, 1004, 4096])
        self.assertEqual([r['erase'] for r in op.segments], [[0, 0x2000], [0x2000, 0x3000], [0x8000, 0x9000]])

    def test_an_input_replaced_after_admission_is_not_what_is_programmed(self):
        # every write step reopens the file it is given: a grown replacement would erase the next sector
        admitted = self.files['app.bin'].read_bytes()
        real = oe.admit_segments

        def admit_then_replace(segs):
            out = real(segs)
            self.files['app.bin'].write_bytes(os.urandom(2 * oe.SECTOR))
            return out
        with mock.patch.object(oe, 'admit_segments', admit_then_replace):
            op = self.flash_op()
        self.assertEqual(op.returncode, 0)
        self.assertEnded(op)
        img = self.flash.read_bytes()
        self.assertEqual(img[0x8000:0x9000], admitted)
        self.assertEqual(img[0x9000:0xa000], b'\x5a' * 0x1000)
        copy = Path(op.segments[2]['copy'])
        self.assertEqual((copy.parent, copy.read_bytes()), (Path(op.session['dir']), admitted))

    def test_the_callers_security_evidence_is_recorded(self):
        op = self.flash_op()
        self.assertEqual(op.session['security'], SECURITY)

    def test_no_flash_without_security_evidence(self):
        with self.assertRaisesRegex(ValueError, 'security'):
            oe.flash_openocd_esp(BOARD, self.segs, workdir=str(self.work), timeout=5, openocd=str(self.exe),
                                 retains_lock=True)
        for security in (None, {}, {**SECURITY, 'flashEncryption': 'on'}, {**SECURITY, 'secureBoot': 'on'},
                         {**SECURITY, 'secureBoot': False}, {**SECURITY, 'flashEncryption': 'unknown'},
                         {**SECURITY, 'source': ''}, {k: v for k, v in SECURITY.items() if k != 'source'},
                         {**SECURITY, 'extra': 1}, 'off'):
            with self.subTest(security=security), self.assertRaisesRegex(ValueError, 'security'):
                self.flash_op(security=read_op(security))
        self.assertEqual(self.events(), [])

    def test_bare_evidence_or_a_read_whose_child_is_not_proven_ended_is_refused(self):
        """agentrc#213: only read_security's Operation, its child proven ended, admits a flash."""
        for security in (SECURITY, None, 'off'):
            with self.subTest(security=security), self.assertRaisesRegex(ValueError, "read_security's Operation"):
                self.flash_op(security=security)
        for cleanup in ('pending', 'unknown', None):
            with self.subTest(cleanup=cleanup), self.assertRaisesRegex(RuntimeError, 'not proven ended'):
                self.flash_op(security=read_op(cleanup=cleanup))
        self.assertEqual(self.events(), [])

    def test_a_security_read_of_another_usj_is_refused_before_any_access(self):
        """CodeRabbit on #574: a read of any USJ admitted the flash of this one."""
        never = {'side_effect': AssertionError('touched')}
        with mock.patch.object(oe, '_usj_walk', **never), mock.patch.object(oe.subprocess, 'Popen', **never):
            for serial in ('30:ED:A0:E0:C9:03', None):
                with self.subTest(serial=serial), self.assertRaisesRegex(ValueError, 'USJ'):
                    self.flash_op(security=read_op(serial=serial))
            with self.assertRaisesRegex(ValueError, 'USJ'):
                self.flash_op(security=types.SimpleNamespace(security=SECURITY, cleanup='done'))
        self.assertEqual(self.events(), [])
        self.assertEqual(oe.pending(SERIAL).read(), [])
        self.assertEqual(self.flash_op(security=read_op(serial=SERIAL)).returncode, 0)

    def test_a_corrupt_trailing_byte_the_verify_skips_fails_the_read_back(self):
        op = self.flash_op(env={'FAKE_CORRUPT': 'tail'})
        seg = op.segments[1]
        self.assertTrue(seg['program']['verified'])
        self.assertEqual((seg['readBack']['match'], seg['readBack']['firstMismatch']), (False, 1002))
        self.assertNotIn('readBack', op.segments[2])
        self.assertEqual(op.returncode, 1)
        self.assertIn('differs at +0x3ea', op.session['failure'])
        self.assertEnded(op)

    def test_a_read_back_mismatch_after_a_good_verify_fails(self):
        op = self.flash_op(env={'FAKE_CORRUPT': 'after_verify'})
        self.assertEqual(op.segments[0]['readBack']['firstMismatch'], 0)
        self.assertEqual(op.returncode, 1)
        self.assertEnded(op)

    def test_a_short_read_back_fails_where_it_ends(self):
        op = self.flash_op(env={'FAKE_READ_DELTA': '-1'})
        self.assertEqual(op.segments[0]['readBack'], {**op.segments[0]['readBack'], 'match': False,
                                                      'firstMismatch': 4999})
        self.assertEqual(op.returncode, 1)

    def test_a_read_back_of_the_wrong_length_fails_even_when_the_payload_matches(self):
        op = self.flash_op(env={'FAKE_READ_DELTA': '1'})
        self.assertEqual(op.segments[0]['readBack'], {**op.segments[0]['readBack'], 'match': False,
                                                      'firstMismatch': 5000})
        self.assertIn('differs at +0x1388', op.session['failure'])
        self.assertEqual(op.returncode, 1)

    def test_the_first_failed_segment_stops_programming(self):
        op = self.flash_op(script={self.script_key(2, self.VERIFY): 'err:hash mismatch'})
        self.assertEqual(self.tcl(), ['token?', 'done?', *self.expected(self.copies(op)[:2]), 'reset run', 'shutdown'])
        self.assertEqual([r.get('program', {}).get('ok') for r in op.segments], [True, False, None])
        self.assertEqual([r.get('program', {}).get('verified') for r in op.segments], [True, False, None])
        self.assertEqual(op.segments[1]['program']['answer'], 'hash mismatch')
        self.assertEqual(op.returncode, 1)
        self.assertEnded(op)

    def test_an_event_failure_in_a_write_stops_before_the_next_segment(self):
        op = self.flash_op(script={self.script_key(1, self.WRITE): 'event:reset-assert-post'})
        self.assertEqual(self.tcl(), ['token?', 'done?', *self.expected(self.copies(op)[:1])[:-1], 'reset run',
                                      'shutdown'])
        self.assertEqual(op.segments[0]['program'], {**op.segments[0]['program'], 'ok': False, 'verified': False,
                                                     'answer': 'event reset-assert-post failed on esp32p4.hp.cpu0'})
        self.assertNotIn('program', op.segments[1])
        self.assertIn("failed at 'flash write_image erase'", op.session['failure'])
        self.assertEqual(op.returncode, 1)
        self.assertEnded(op)

    def test_an_event_failure_on_the_first_reset_init_then_a_clean_one_proceeds(self):
        op = self.flash_op(script={'reset#1': 'event:reset-assert-post'})
        self.assertEqual(self.tcl()[:5], ['token?', 'done?', 'reset init', 'reset init', 'flash probe 0'])
        self.assertEqual(op.steps[1], {**op.steps[1], 'cmd': 'reset init', 'outcome': 'error',
                                       'events': ['event reset-assert-post failed on esp32p4.hp.cpu0']})
        self.assertEqual(op.returncode, 0)
        self.assertEnded(op)

    def test_an_unreadable_log_after_init_writes_nothing_and_ends_nothing(self):
        with self.unreadable_log(after=1):
            op = self.flash_op()
        self.assertEqual(self.tcl(), ['token?', 'done?', *['reset init'] * oe.RESET_INIT_ATTEMPTS, 'reset run'])
        self.assertIn('its log could not be read', op.session['failure'])
        self.assertEqual([r.get('program') for r in op.segments], [None, None, None])
        self.assertPending(op)

    def test_three_failed_reset_inits_stop_before_any_write(self):
        op = self.flash_op(script={f'reset#{n}': 'event:reset-assert-post' for n in range(1, oe.RESET_INIT_ATTEMPTS + 1)})
        self.assertEqual(self.tcl(), ['token?', 'done?', *['reset init'] * oe.RESET_INIT_ATTEMPTS, 'reset run',
                                      'shutdown'])
        self.assertIn("'reset init' failed 3 times", op.session['failure'])
        self.assertEqual([r.get('program') for r in op.segments], [None, None, None])
        self.assertEqual(op.returncode, 1)
        self.assertEnded(op)

    def test_a_timeout_during_programming_leaves_the_session_pending(self):
        op = self.flash_op(timeout=3, script={self.script_key(2, self.WRITE): 'hang'})
        self.assertEqual(self.tcl()[-1], self.expected(self.copies(op)[:2])[-2])
        # the attempted segment keeps what returned; the next was never attempted
        self.assertEqual(op.segments[1]['program'], {'ok': False, 'answer': '', 'verified': False,
                                                     'log': op.steps[-2]['log']})
        self.assertNotIn('program', op.segments[2])
        self.assertEqual((op.returncode, op.attempts[0].kind), (124, 'timed_out'))
        self.assertNotIn('reset run', self.tcl())
        self.assertPending(op)

    def test_an_interrupt_during_programming_carries_the_segments(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)

        def interrupt_once_the_write_is_outstanding():
            for _ in range(200):
                if any(e.get('gated', '').startswith('flash write_image') for e in self.events()):
                    os.kill(os.getpid(), signal.SIGINT)
                    return
                time.sleep(0.1)
        watcher = threading.Thread(target=interrupt_once_the_write_is_outstanding, daemon=True)
        watcher.start()
        self.addCleanup(watcher.join, 30)
        with self.assertRaises(KeyboardInterrupt) as cm:     # the gate never opens: the write stays outstanding
            self.flash_op(timeout=30, script={self.script_key(1, self.WRITE): f'gate:{self.root / "never"}'})
        op = cm.exception.operation
        self.assertEqual(len(op.segments), 3)
        self.assertEqual((op.segments[0]['program']['ok'], op.segments[0]['program']['verified']), (False, False))
        self.assertNotIn('program', op.segments[1])
        self.assertEqual(op.session['security'], SECURITY)
        self.assertPending(op)

    def test_a_segment_ending_at_the_bank_end_is_accepted(self):
        self.files['app.bin'].write_bytes(os.urandom(0x1000))
        segs = [{'offset': self.BANK - 0x1000, 'file': str(self.files['app.bin']), 'size': 0x1000}]
        op = self.flash_op(segs)
        self.assertEqual(op.returncode, 0)

    def test_a_segment_whose_erase_leaves_the_bank_is_refused_before_any_write(self):
        segs = [self.segs[0], {'offset': self.BANK - 0x1000, 'file': self.segs[1]['file'], 'size': 1003}]
        op = self.flash_op(segs, bank=self.BANK - 0x1000)
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset init', 'flash probe 0', 'flash list', 'reset run',
                                      'shutdown'])
        self.assertIn('leaves bank esp32p4.hp.cpu0.flash', op.session['failure'])
        self.assertEqual(op.returncode, 1)
        self.assertEnded(op)

    def test_an_unprobed_bank_is_refused_before_any_write(self):
        op = self.flash_op(bank=0)
        self.assertFalse([c for c in self.tcl() if c.startswith('flash write_image')])
        self.assertIn('not a probed whole-flash bank', op.session['failure'])
        self.assertEnded(op)


STUB_MAP_FAULT = 'err:Failed to get flash maps: (0x2000) Exception happened during stub execution'


class StubCannotMap(unittest.TestCase):
    @staticmethod
    def op(log, rc=1, cleanup='done', cmd='flash probe 0', outcome='error'):
        return types.SimpleNamespace(returncode=rc, cleanup=cleanup,
                                     steps=({'cmd': 'reset init', 'outcome': 'ok', 'log': []},
                                            {'cmd': cmd, 'outcome': outcome, 'log': log}))

    def test_only_the_probes_stub_fault_in_an_ended_session_counts(self):
        fault = ['Error: Stub exception on hart 0 @ 0x4fc19fac: PMP Load access fault',
                 'Error: Failed to get flash maps: (0x2000) Exception happened during stub execution',
                 'Error: Failed to probe flash, size 0 KB']
        self.assertTrue(oe.stub_cannot_map(self.op(fault)))
        for op in (self.op(['Error: Failed to probe flash, size 0 KB']), self.op(fault, cleanup='pending'),
                   self.op(fault, rc=124), self.op(fault, cmd='flash list'), self.op(fault, outcome='ok')):
            with self.subTest(op=op):
                self.assertFalse(oe.stub_cannot_map(op))


class RomRewrite(ProgrammingCase):
    """A USJ flash whose probe hits the stub's map fault: the ROM loader rewrites the image, then a second session."""

    def rewrite(self, fail=None):
        """oe._rom_session, recording each call and, as the rewrite would, letting the next probe pass."""
        self.calls = []

        def rom_session(serial, **kw):
            self.calls.append((serial, kw))
            os.environ.pop('FAKE_SCRIPT', None)
            if fail:
                raise fail
            return types.SimpleNamespace(security=SECURITY, cleanup='done', serial=serial,
                                         results=tuple({'op': 'write', 'size': 1} for _ in kw['ops']))
        return mock.patch.object(oe, '_rom_session', rom_session)

    def test_a_stub_map_fault_is_rewritten_on_the_rom_loader_then_programmed_and_read_back(self):
        with self.rewrite():
            op = self.flash_op(script={'flash probe 0': STUB_MAP_FAULT})
        (serial, kw), = self.calls
        rewrite = op.session['romRewrite']
        first = Path(rewrite['session'])
        self.assertEqual(serial, SERIAL)
        self.assertEqual((kw['what'], kw['retains_lock'], kw['chip']), ('ROM rewrite', True, 'esp32p4'))
        self.assertEqual({k: kw[k] for k in ROM}, ROM)
        self.assertLess(kw['timeout'], 5)
        self.assertEqual(kw['ops'], [{'op': 'write', 'addr': seg['offset'],
                                      'file': str(first / f"segment_{i}_0x{seg['offset']:x}.bin")}
                                     for i, seg in enumerate(self.segs)])
        for w in kw['ops']:
            self.assertEqual(Path(w['file']).read_bytes(),
                             Path(next(s['file'] for s in self.segs if s['offset'] == w['addr'])).read_bytes())
        self.assertIn('Failed to get flash maps', rewrite['failure'])
        self.assertEqual(len(rewrite['writes']), 3)
        self.assertNotEqual(Path(op.session['dir']), first)
        self.assertEqual(op.returncode, 0)
        self.assertEqual(op.session['security'], SECURITY)
        self.assertTrue(all(r['readBack']['match'] and r['copy'].startswith(op.session['dir']) for r in op.segments))
        tcl = self.tcl()
        self.assertEqual(tcl[:6], ['token?', 'done?', 'reset init', 'flash probe 0', 'reset run', 'shutdown'])
        self.assertEqual(tcl[6:], ['token?', 'done?', *self.expected(self.copies(op)), *self.RESTORE,
                                   *self.read_cmds(op), 'reset run', 'shutdown'])
        self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [], 'retained': [], 'unrecheckable': []})

    def test_any_other_probe_failure_is_returned_with_no_rewrite(self):
        with self.rewrite():
            op = self.flash_op(script={'flash probe 0': 'err:Failed to probe flash, size 0 KB'})
        self.assertEqual((self.calls, op.returncode), ([], 1))
        self.assertNotIn('romRewrite', op.session)
        self.assertEnded(op)

    def test_no_rewrite_once_the_timeout_is_spent(self):
        def spent(op, real=oe.stub_cannot_map):
            time.sleep(2.2)         # past BOOT_SETTLE (0 here) plus the timeout
            return real(op)
        with self.rewrite(), mock.patch.object(oe, 'stub_cannot_map', spent):
            op = self.flash_op(script={'flash probe 0': STUB_MAP_FAULT}, timeout=2)
        self.assertEqual((self.calls, op.returncode), ([], 1))

    def test_a_rewrite_with_no_time_left_to_verify_it_is_returned_on_the_first_operation(self):
        with self.rewrite(), mock.patch.object(oe, 'BOOT_SETTLE', 2.5):
            op = self.flash_op(script={'flash probe 0': STUB_MAP_FAULT}, timeout=2)
        self.assertEqual((len(self.calls), op.returncode), (1, 1))
        self.assertEqual(op.session['romRewrite']['unverified'], 'no time left for the openocd session')
        self.assertEqual(len(op.session['romRewrite']['writes']), 3)
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset init', 'flash probe 0', 'reset run', 'shutdown'])

    def test_a_security_read_without_its_rom_settings_is_refused_before_the_rewrite(self):
        with self.rewrite(), self.assertRaisesRegex(ValueError, 'carries no `rom` settings'):
            self.flash_op(script={'flash probe 0': STUB_MAP_FAULT}, security=read_op(rom=None))
        self.assertEqual(self.calls, [])

    def test_a_failed_rewrite_raises_and_starts_no_second_session(self):
        failure = RuntimeError('esptool_session on /dev/ttyACM3 (rc 1): flash MD5 differs')
        failure.operation = types.SimpleNamespace(returncode=1, cleanup='done')
        with self.rewrite(fail=failure), self.assertRaises(RuntimeError) as cm:
            self.flash_op(script={'flash probe 0': STUB_MAP_FAULT})
        self.assertIs(cm.exception, failure)
        self.assertIs(cm.exception.operation, failure.operation)
        first = cm.exception.rom_rewrite
        self.assertEqual(set(first), {'session', 'failure'})
        self.assertTrue((Path(first['session']) / 'segment_0_0x0.bin').exists(), first)
        self.assertIn('Failed to get flash maps', first['failure'])
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset init', 'flash probe 0', 'reset run', 'shutdown'])


class FtdiProgramming(ProgrammingCase):
    """An FTDI route: no caller's security read; the session reads the eFuses after its reset init."""
    EFUSE = 'read_memory 0x60007034 32 2'

    def setUp(self):
        super().setUp()
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)

    def ftdi_op(self, words='0xd1f5 0x400000', **kw):
        env = {'FAKE_FLASH': str(self.flash), 'FAKE_BANK_SIZE': hex(self.BANK)}
        return self.run_op(lambda timeout: oe.flash_openocd_esp(FTDI_BOARD, self.segs, workdir=str(self.work),
                                                                 timeout=timeout, openocd=str(self.exe),
                                                                 retains_lock=True, **kw),
                           script={'read_memory': f'ok:{words}'}, **env)

    def test_the_eFuses_are_read_after_reset_init_and_before_any_write(self):
        op = self.ftdi_op()
        self.assertEqual(op.returncode, 0)
        self.assertEnded(op)
        tcl = self.tcl()
        self.assertEqual(tcl[2:5], ['reset init', self.EFUSE, 'flash probe 0'])
        argv = next(e['argv'] for e in self.events() if 'argv' in e)
        self.assertIn('adapter usb location 5-4.4', argv)
        self.assertIn(f'adapter serial {FTDI_SERIAL}', argv)
        self.assertEqual((op.session['security']['flashEncryption'], op.session['security']['secureBoot']),
                         ('off', 'off'))
        self.assertIn(f'openocd JTAG read after reset init on {FTDI_SERIAL}', op.session['security']['source'])
        self.assertTrue(all(r['readBack']['match'] for r in op.segments))

    def test_security_on_or_an_unreadable_word_writes_nothing_and_ends_the_session(self):
        before = self.flash.read_bytes()
        for words, why in (('0x40000 0x0', 'flashEncryption'), ('0x0 0x100000', 'secureBoot'),
                           ('0xc0000 0x0', 'neither off'), ('0x0', 'security read'), ('', 'security read')):
            with self.subTest(words=words):
                op = self.ftdi_op(words)
                self.assertEqual(op.returncode, 1)
                self.assertIn(why, op.session['failure'])
                self.assertEqual(self.tcl()[-3:], [self.EFUSE, 'reset run', 'shutdown'])
                self.assertEqual(self.flash.read_bytes(), before)
                self.assertEqual(op.attempts[0].cleanup, 'done')

    def test_a_callers_security_read_is_refused_before_any_access(self):
        with self.assertRaisesRegex(ValueError, 'takes no security'):
            self.ftdi_op(security=read_op(serial=FTDI_SERIAL))
        self.assertEqual(self.events(), [])

    def test_a_pending_ftdi_session_refuses_by_its_own_record(self):
        op = self.run_op(lambda timeout: oe.reset_openocd_esp(FTDI_BOARD, workdir=str(self.work), timeout=timeout,
                                                              openocd=str(self.exe), retains_lock=True),
                         script={'reset': 'hang'}, timeout=2)
        self.assertEqual(op.cleanup, 'pending')
        self.assertIn('jtag-86666369', str(oe.pending(FTDI_SERIAL)))
        self.assertTrue(oe.pending_refusal(FTDI_SERIAL))
        self.assertFalse(oe.pending_refusal(SERIAL))


def getfd_usable(pidfd, fd):
    """Whether the real pidfd_getfd duplicates the child's `fd`: known as syscall 438 yet still deniable
    (ptrace access mode, a seccomp filter)."""
    getfd = oe._pidfd_getfd()
    dup = -1 if getfd is None else getfd(pidfd, fd)
    if dup < 0:
        return False
    os.close(dup)
    return True


class AdapterGone(unittest.TestCase):
    """adapter_gone on a real child's open files through the real pidfd_getfd; which of them count as
    usbfs, and their poll revents, are faked by inode (a usbfs file needs a disconnected device)."""

    def setUp(self):
        self.r1, self.w1 = os.pipe()
        self.r2, self.w2 = os.pipe()
        self.addCleanup(lambda: [os.close(fd) for fd in (self.r1, self.w1, self.r2, self.w2)])
        self.child = subprocess.Popen([sys.executable, '-c', 'import time; print(flush=True); time.sleep(60)'],
                                      pass_fds=(self.r1, self.r2), stdout=subprocess.PIPE)
        self.addCleanup(self.child.wait)
        self.addCleanup(self.child.stdout.close)
        self.addCleanup(self.child.kill)
        self.child.stdout.readline()        # started: no startup file still opening or closing
        self.pidfd = os.pidfd_open(self.child.pid)
        self.addCleanup(os.close, self.pidfd)
        if not getfd_usable(self.pidfd, self.r1):
            self.skipTest('pidfd_getfd is unavailable or denied here')
        self.usbfs = {}         # inode -> revents of a file treated as usbfs
        self.dups = []
        self.real_getfd = oe._pidfd_getfd()

        def getfd():
            def dup(pidfd, fd):
                d = self.real_getfd(pidfd, fd)
                if d >= 0:
                    self.dups.append(d)
                return d
            return dup
        for p in (mock.patch.object(oe, '_pidfd_getfd', getfd),
                  mock.patch.object(oe, '_usbfs_events', lambda fd: self.usbfs.get(os.fstat(fd).st_ino))):
            p.start()
            self.addCleanup(p.stop)

    def mark(self, fd, revents):
        self.usbfs[os.fstat(fd).st_ino] = revents

    def gone(self, pid=None):
        loss = oe.adapter_gone(pid or self.child.pid, self.pidfd)
        self.assertEqual(set(loss), {'gone', 'evidence'})
        return loss['gone'], loss['evidence']

    def assertClosed(self):
        self.assertTrue(self.dups, 'the child was inspected')
        for d in self.dups:
            with self.assertRaises(OSError, msg=f'duplicate {d} left open') as cm:
                os.fstat(d)
            self.assertEqual(cm.exception.errno, errno.EBADF)

    def test_every_usbfs_file_hung_up_is_proof(self):
        for revents in (select.POLLHUP, select.POLLHUP | select.POLLERR):
            with self.subTest(revents=revents):
                self.dups.clear()
                self.mark(self.r1, revents)
                self.mark(self.r2, select.POLLHUP)
                gone, evidence = self.gone()
                self.assertTrue(gone, evidence)
                self.assertIn('reports POLLHUP', evidence)
                self.assertIn(str(self.r1), evidence)
                self.assertClosed()

    def test_a_usbfs_file_not_hung_up_is_no_proof(self):
        for revents in (0, select.POLLERR, select.POLLHUP | select.POLLNVAL, select.POLLOUT):
            with self.subTest(revents=revents):
                self.dups.clear()
                self.mark(self.r1, select.POLLHUP)
                self.mark(self.r2, revents)
                gone, why = self.gone()
                self.assertFalse(gone)
                self.assertIn('still connected', why)
                self.assertClosed()

    def test_no_usbfs_file_is_no_proof(self):
        gone, why = self.gone()
        self.assertEqual((gone, why), (False, 'it holds no usbfs file'))
        self.assertClosed()

    def test_a_file_that_cannot_be_inspected_is_no_proof(self):
        self.mark(self.r1, select.POLLHUP)
        for err in (errno.EPERM, errno.EBADF):
            with self.subTest(err=errno.errorcode[err]):
                calls = []

                def getfd():
                    def dup(pidfd, fd):
                        calls.append(fd)
                        if len(calls) == 2:
                            ctypes.set_errno(err)
                            return -1
                        d = self.real_getfd(pidfd, fd)
                        self.dups.append(d)
                        return d
                    return dup
                self.dups.clear()
                with mock.patch.object(oe, '_pidfd_getfd', getfd):
                    gone, why = self.gone()
                self.assertFalse(gone)
                self.assertIn(os.strerror(err), why)
                self.assertClosed()

    def test_an_unlistable_process_or_unsupported_machine_is_no_proof(self):
        gone, why = self.gone(2 ** 22 + 12345)
        self.assertFalse(gone)
        self.assertIn('could not be listed', why)
        with mock.patch.object(oe, '_pidfd_getfd', lambda: None):
            self.assertEqual(self.gone(), (False, 'pidfd_getfd is not known as syscall 438 on this machine'))

    def test_a_server_that_exits_during_the_inspection_is_no_proof(self):
        self.mark(self.r1, select.POLLHUP)
        with mock.patch.object(oe, '_exited', lambda pidfd, deadline: True):
            self.assertEqual(self.gone(), (False, 'it exited while its files were inspected'))
        self.assertClosed()

    def test_an_inspection_error_is_no_proof(self):
        def bad(fd):
            raise ValueError('char device 189:8192 is outside usbfs')
        with mock.patch.object(oe, '_usbfs_events', bad):
            gone, why = self.gone()
        self.assertFalse(gone)
        self.assertIn('outside usbfs', why)
        self.assertClosed()

    def test_an_interrupt_propagates_and_leaves_no_duplicate(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real_getfd = oe._pidfd_getfd

        def at_acquisition():
            inner = real_getfd()

            def dup(pidfd, fd):
                d = inner(pidfd, fd)
                signal.raise_signal(signal.SIGINT)      # lands between the syscall and its registration
                return d
            return dup

        def during_inspection(fd):
            raise KeyboardInterrupt
        real_close, closes = os.close, []

        def interrupted_close(fd):
            real_close(fd)
            closes.append(fd)
            if len(closes) == 1:
                signal.raise_signal(signal.SIGINT)      # lands mid-cleanup, with duplicates still to close

        for name, patch in (('acquisition', mock.patch.object(oe, '_pidfd_getfd', at_acquisition)),
                            ('inspection', mock.patch.object(oe, '_usbfs_events', during_inspection)),
                            ('cleanup', mock.patch.object(oe.os, 'close', interrupted_close))):
            with self.subTest(name):
                self.dups.clear()
                opened = set(os.listdir('/proc/self/fd'))
                with patch, self.assertRaises(KeyboardInterrupt):
                    self.gone()
                self.assertEqual(set(os.listdir('/proc/self/fd')) - opened, set(), 'no duplicate left open')
        self.assertGreater(len(closes), 1, 'the cleanup case closed more than one duplicate')


class UsbfsEvents(unittest.TestCase):
    """_usbfs_events' identity of a usbfs file: major 189, minors below USB_DEVICE_MAX."""

    def stat(self, mode, major, minor):
        return mock.patch.object(oe.os, 'fstat', lambda fd: types.SimpleNamespace(st_mode=mode,
                                                                                    st_rdev=os.makedev(major, minor)))

    def test_identity(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        with self.stat(stat.S_IFCHR | 0o664, 189, 0):
            self.assertEqual(oe._usbfs_events(r), 0)
        with self.stat(stat.S_IFCHR | 0o664, 189, 64 * 128 - 1):
            self.assertEqual(oe._usbfs_events(r), 0)
        with self.stat(stat.S_IFCHR | 0o664, 189, 64 * 128), self.assertRaisesRegex(ValueError, 'outside usbfs'):
            oe._usbfs_events(r)
        for mode, major in ((stat.S_IFCHR, 1), (stat.S_IFBLK, 189), (stat.S_IFIFO, 0)):
            with self.subTest(mode=mode, major=major), self.stat(mode | 0o664, major, 3):
                self.assertIsNone(oe._usbfs_events(r))

    def test_only_64_bit_x86_or_arm_get_the_syscall(self):
        for machine, ok in (('x86_64', True), ('aarch64', True), ('armv7l', False), ('riscv64', False)):
            with self.subTest(machine=machine), \
                    mock.patch.object(oe.os, 'uname', lambda: types.SimpleNamespace(machine=machine)):
                self.assertEqual(oe._pidfd_getfd() is not None, ok)

    @unittest.skipUnless(os.access('/dev/bus/usb/001/001', os.R_OK), 'no readable usbfs root hub node')
    def test_a_live_usbfs_file_through_the_real_kernel_is_no_proof(self):
        child = subprocess.Popen([sys.executable, '-c', 'import os, time\n'
                                  'fd = os.open("/dev/bus/usb/001/001", os.O_RDONLY); print(fd, flush=True)\n'
                                  'time.sleep(60)'], stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdout.readline()
        pidfd = os.pidfd_open(child.pid)
        self.addCleanup(os.close, pidfd)
        if not getfd_usable(pidfd, 1):
            self.skipTest('pidfd_getfd is unavailable or denied here')
        loss = oe.adapter_gone(child.pid, pidfd)
        self.assertFalse(loss['gone'])
        self.assertRegex(loss['evidence'], r'usbfs fd \d+ is still connected \(poll revents 0x0\)')


class FtdiLoss(SessionCase):
    """An FTDI session whose reset run failed: shutdown alone only when adapter_gone proves the adapter
    disconnected (faked here); the operation still fails."""

    def setUp(self):
        super().setUp()
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)

    def op(self, board=FTDI_BOARD, gone=True,
           script={'reset': 'err:libusb_handle_events() failed with LIBUSB_ERROR_NO_DEVICE'}, **kw):
        with self.fake_adapter_gone(gone):
            return self.run_op(lambda timeout: oe.reset_openocd_esp(board, workdir=str(self.work), timeout=timeout,
                                                                     openocd=str(self.exe), retains_lock=True),
                               script=script, **kw)

    def test_a_lost_adapter_is_shut_down_and_the_operation_still_fails(self):
        op = self.op()
        a, = op.attempts
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'shutdown'])
        self.assertEqual((op.returncode, a.cleanup, a.receipt), (1, 'done', None))
        self.assertIn("'reset run' failed", op.session['failure'])
        self.assertEqual(op.session['adapterLoss']['gone'], True)
        rec = json.loads(Path(op.session['receipt']).read_text())
        self.assertEqual((rec['closed'], rec['cleanup'], rec['end']['targetReset']), (True, 'done', False))
        self.assertIn('POLLHUP', rec['end']['shutdownOnly'])
        self.assertFalse(self.alive(rec['pid']))
        self.assertEqual(self.asked, [rec['pid']])
        self.assertEqual(self.signals(), [])
        self.assertEqual(oe.pending(FTDI_SERIAL).read(), [], 'its entry withdrawn')
        self.assertEqual(oe.pending_refusal(FTDI_SERIAL), '')

    def test_an_adapter_not_proven_lost_stays_pending(self):
        op = self.op(gone=False)
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run'])
        self.assertEqual(op.session['adapterLoss'], {'gone': False, 'evidence': 'its usbfs fd 7 is still connected'})
        self.assertPending(op)
        self.assertTrue(oe.pending_refusal(FTDI_SERIAL))

    def test_a_usj_route_is_never_asked(self):
        op = self.op(board=BOARD)
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run'])
        self.assertEqual((self.asked, op.session['adapterLoss']), ([], None))
        self.assertPending(op)

    def test_a_failed_init_is_never_asked(self):
        op = self.op(script={'init': 'event:examine-end'})
        self.assertEqual((self.tcl(), self.asked), (['token?', 'done?'], []))
        self.assertPending(op)

    def test_a_shutdown_that_leaves_the_server_running_stays_pending(self):
        with mock.patch.object(oe, 'CLEANUP_TIMEOUT', 0.5):
            op = self.op(FAKE_IGNORE_SHUTDOWN='1')
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'shutdown'])
        self.assertIn('still runs after shutdown', op.session['failure'])
        self.assertPending(op)

    def test_an_interrupt_while_asking_propagates_and_leaves_no_pidfd(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real_open = os.pidfd_open

        def interrupted_open(pid):
            pidfd = real_open(pid)
            signal.raise_signal(signal.SIGINT)      # lands between the syscall and the try that closes it
            return pidfd
        session = oe.Session.__new__(oe.Session)
        session.rec, session.proc = {'init': 'ok'}, types.SimpleNamespace(pid=os.getpid())
        opened = set(os.listdir('/proc/self/fd'))
        with self.fake_adapter_gone(False), mock.patch.object(oe, '_receipt_is_ftdi', lambda rec: True), \
                mock.patch.object(oe.os, 'pidfd_open', interrupted_open), self.assertRaises(KeyboardInterrupt):
            session._lost_adapter()
        self.assertEqual(self.asked, [os.getpid()])
        self.assertEqual(set(os.listdir('/proc/self/fd')) - opened, set(), 'no pidfd left open')

    def test_a_withdrawal_that_fails_keeps_the_end(self):
        """The closed receipt stands; the latched run's own recheck (pending_refusal) then retires the entry it
        proves ended, as after any ended session."""
        with mock.patch.object(oe.hil_lock.PendingSessions, 'withdraw', side_effect=OSError(30, 'Read-only file system')):
            op = self.op()
        self.assertEqual(op.attempts[0].cleanup, 'done')
        self.assertIn('Read-only file system', op.session['withdrawError'])
        self.assertEqual(oe.pending_refusal(FTDI_SERIAL), '')


class Reset(SessionCase):
    def reset(self, **kw):
        return self.run_op(lambda timeout: oe.reset_openocd_esp(BOARD, workdir=str(self.work), timeout=timeout,
                                                                 openocd=str(self.exe), retains_lock=True), **kw)

    def test_init_then_reset_run_and_a_confirmed_shutdown(self):
        op = self.reset()
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'shutdown'])
        self.assertEqual(op.returncode, 0)
        self.assertFalse(hasattr(op, 'segments'))
        self.assertEnded(op)

    def test_the_server_starts_without_what_ends_a_process_by_its_environment(self):
        popen, seen = subprocess.Popen, []

        def spy(*a, **kw):
            if a[0][0] == str(self.exe) and kw.get('start_new_session'):
                seen.append(kw.get('env'))
            return popen(*a, **kw)
        drop = dict.fromkeys(oe.hil_lock.ENV_DROP, 'x')
        with mock.patch.object(oe.subprocess, 'Popen', spy):
            self.assertEqual(self.reset(**drop).returncode, 0)
        self.assertEqual(len(seen), 1)
        self.assertFalse(set(drop) & set(seen[0]))
        self.assertEqual(seen[0]['FAKE_EVENTS'], str(self.events_file))

    def test_an_event_failure_on_reset_run_is_pending(self):
        op = self.reset(script={'reset run': 'event:reset-assert-post'})
        self.assertEqual((op.returncode, self.tcl()), (1, ['token?', 'done?', 'reset run', 'reset run']))
        self.assertPending(op)

    def test_an_init_outstanding_at_the_timeout_is_pending(self):
        op = self.reset(timeout=2, script={'init': 'hang'})
        self.assertEqual((op.returncode, self.tcl()), (124, []))
        self.assertPending(op)


class PendingRegistry(SessionCase):
    """agentrc#214: a session left pending is listed under its USJ serial and refuses the next one."""

    def reset(self, **kw):
        return self.run_op(lambda timeout: oe.reset_openocd_esp(BOARD, workdir=str(self.work), timeout=timeout,
                                                                 openocd=str(self.exe), retains_lock=True), **kw)

    def test_a_pending_reset_refuses_the_next_flash_reset_and_read_until_it_ends(self):
        op = self.reset(script={'reset run': 'event:reset-assert-post'})
        self.assertPending(op)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': op.session['receipt'], 'uid': os.geteuid()}])
        app = self.root / 'app.bin'
        app.write_bytes(b'\xe9' + b'\0' * 4095)
        seg = {'offset': 0x10000, 'file': str(app), 'size': 4096}
        tcl = self.tcl()
        for name, call in (('reset', lambda: oe.reset_openocd_esp(BOARD, workdir=str(self.work), timeout=5,
                                                                    openocd=str(self.exe), retains_lock=True)),
                           ('flash', lambda: oe.flash_openocd_esp(BOARD, [seg], security=read_op(), workdir=str(self.work),
                                                                    timeout=5, openocd=str(self.exe),
                                                                    retains_lock=True)),
                           ('security', lambda: oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work),
                                                                 timeout=5, retains_lock=True))):
            with self.subTest(op=name), self.assertRaisesRegex(RuntimeError, 'not proven ended.*openocd_esp session'):
                call()
        self.assertEqual(self.tcl(), tcl, 'a refused operation reaches no server')
        with mock.patch.object(oe, 'session_observation', return_value=('ended', False)):
            self.assertEqual(oe.pending_refusal(SERIAL), '')
        self.assertFalse(os.path.exists(oe.pending(SERIAL).path))

    def test_an_interrupt_after_a_session_is_held_until_it_is_listed(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        op = types.SimpleNamespace(cleanup='pending', receipts=('/w/receipt.json',))
        real = oe.latch

        def latch(*a):
            signal.raise_signal(signal.SIGINT)
            return real(*a)
        with mock.patch.object(oe, '_run', lambda *a, **k: op), mock.patch.object(oe, 'latch', latch), \
                self.assertRaises(KeyboardInterrupt) as cm:
            oe._latched(BOARD, 'reset')
        self.assertIs(cm.exception.operation, op)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': '/w/receipt.json'}])
        self.assertEqual(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_an_interrupt_during_a_flashs_latch_carries_the_operation_and_its_segments(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real, segments = oe.latch, ({'offset': 0, 'file': 'app.bin'},)

        def latch(*a):
            signal.raise_signal(signal.SIGINT)
            return real(*a)

        def failed(*a, **k):
            e = RuntimeError('write failed')
            e.operation = types.SimpleNamespace(cleanup='pending', receipts=('/w/failed.json',))
            raise e
        for name, run in (('returned', lambda *a, **k: types.SimpleNamespace(cleanup='pending',
                                                                              receipts=('/w/receipt.json',))),
                          ('raised', failed)):
            fresh_locks(self)
            with self.subTest(run=name), mock.patch.object(oe, '_run', run), mock.patch.object(oe, 'latch', latch), \
                    self.assertRaises(KeyboardInterrupt) as cm:
                oe._latched(BOARD, 'flash', segments=segments)
            self.assertEqual(cm.exception.operation.segments, segments)
            self.assertEqual(cm.exception.operation.receipts, (oe.pending(SERIAL).read()[0]['receipt'],))

    def test_a_pending_flash_the_record_cannot_list_carries_its_segments(self):
        """CodeRabbit on #214: the Operation a failed success-path latch raised lacked `.segments`."""
        op, segments = types.SimpleNamespace(cleanup='pending', receipts=('/w/receipt.json',)), ({'offset': 0},)
        with mock.patch.object(oe, '_run', lambda *a, **k: op), \
                mock.patch.object(oe.hil_lock.PendingSessions, 'add', side_effect=OSError(errno.ENOSPC, 'full')), \
                self.assertRaises(OSError) as cm:
            oe._latched(BOARD, 'flash', segments=segments)
        self.assertIs(cm.exception.operation, op)
        self.assertEqual(op.segments, segments)

    def test_a_session_the_record_cannot_list_carries_its_operation_and_refuses_until_listed(self):
        """agentrc#214: an ENOSPC from the record's add loses neither the session nor the refusal."""
        op = types.SimpleNamespace(cleanup='pending', receipts=('/w/receipt.json',))
        full = OSError(errno.ENOSPC, 'No space left on device')
        with mock.patch.object(oe, '_run', lambda *a, **k: op), \
                mock.patch.object(oe.hil_lock.PendingSessions, 'add', side_effect=full), \
                self.assertRaises(OSError) as cm:
            oe._latched(BOARD, 'reset')
        self.assertIs(cm.exception.operation, op)
        with mock.patch.object(oe.hil_lock.PendingSessions, 'add', side_effect=full):
            self.assertIn('could not list', oe.pending_refusal(SERIAL))
            with self.assertRaisesRegex(RuntimeError, 'could not list.*receipt /w/receipt.json'):
                oe.reset_openocd_esp(BOARD, workdir=str(self.work), timeout=5, openocd=str(self.exe),
                                     retains_lock=True)
        self.assertIn('not proven ended', oe.pending_refusal(SERIAL), 'listed once the record takes it')
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': '/w/receipt.json'}])
        self.assertEqual(oe._UNLISTED, {})

    def test_an_interrupt_after_the_session_is_built_still_lists_it(self):
        """agentrc#214: a SIGINT landing once _finish has the session's Operation, before _run returns
        it, takes the Operation from the session (box) and lists it."""
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = oe._finish

        def finish(*a, **k):
            op = real(*a, **k)
            if 'error' not in k and len(a) == 1:
                signal.raise_signal(signal.SIGINT)
            return op
        with mock.patch.object(oe, '_finish', finish), self.assertRaises(KeyboardInterrupt) as cm:
            self.reset(script={'reset run': 'event:reset-assert-post'})
        op = cm.exception.operation
        self.assertPending(op)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': op.session['receipt'], 'uid': os.geteuid()}])

    def test_an_interrupt_after_an_ended_session_is_built_leaves_nothing_listed(self):
        """#620: a raised Operation whose session ended withdrew its own entry as its receipt closed, though the
        raised path through _held_run clears nothing."""
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = oe._finish

        def finish(*a, **k):
            op = real(*a, **k)
            if 'error' not in k and len(a) == 1:
                signal.raise_signal(signal.SIGINT)
            return op
        with mock.patch.object(oe, '_finish', finish), self.assertRaises(KeyboardInterrupt) as cm:
            self.reset()
        self.assertEnded(cm.exception.operation)
        self.assertEqual(oe.pending(SERIAL).read(), [])

    def test_a_session_is_listed_before_its_server_is_spawned(self):
        """agentrc#214 (ci.lan P4): a SIGKILL between the spawn and the latch left a live openocd that
        no record listed. Listed write-ahead, the entry is there before the server exists."""
        real, seen = oe.subprocess.Popen, []

        def popen(argv, *a, **k):
            if '--version' not in argv:          # the server
                seen.append(oe.pending(SERIAL).read())
            return real(argv, *a, **k)
        with mock.patch.object(oe.subprocess, 'Popen', popen):
            op = self.reset()
        self.assertEnded(op)
        (listed,), = seen
        self.assertEqual(listed, {'receipt': op.session['receipt'], 'uid': os.geteuid()})
        self.assertEqual(oe.pending(SERIAL).read(), [], 'an ended session clears its entry')

    def test_a_receipt_that_could_not_be_written_is_relisted_by_its_record(self):
        """tinyuf2: with write_receipt failing, the write-ahead path read unreadable for good. A
        pending session is relisted by its record, the path withdrawn."""
        real = oe.esp_session.write_receipt

        def write(path, rec):
            if not rec.get('closed') and rec.get('submitted') == 0 and rec.get('init') == 'sent':
                raise OSError(errno.ENOSPC, 'No space left on device')
            return real(path, rec)
        with mock.patch.object(oe.esp_session, 'write_receipt', write), self.assertRaises(OSError) as cm:
            self.reset()
        op = cm.exception.operation
        (receipt,) = op.receipts
        self.assertIsInstance(receipt, dict)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': receipt, 'uid': os.geteuid()}])
        self.reap()

    def test_a_server_that_exited_with_its_receipt_unwritten_is_listed_once(self):
        def write(path, rec):
            os.waitid(os.P_PID, rec['pid'], os.WEXITED | os.WNOWAIT)
            raise OSError(errno.ENOSPC, 'No space left on device')
        with mock.patch.object(oe.esp_session, 'write_receipt', write), self.assertRaises(OSError) as cm:
            self.reset(FAKE_EXIT_AT_START='1')
        self.assertEqual(cm.exception.operation.cleanup, 'unknown')
        self.assertEqual(oe.pending(SERIAL).read(), [
            {'receipt': {'unreceipted': f'openocd_esp on probe {SERIAL}: cleanup unknown', 'serial': SERIAL}}])

    def test_a_server_that_never_spawned_withdraws_its_entry(self):
        real = oe.subprocess.Popen

        def popen(argv, *a, **k):
            if '--version' not in argv:
                raise FileNotFoundError('openocd')
            return real(argv, *a, **k)
        with mock.patch.object(oe.subprocess, 'Popen', popen), self.assertRaises(FileNotFoundError):
            self.reset()
        self.assertEqual(oe.pending(SERIAL).read(), [])
        self.assertEqual(self.pids(), [])

    def test_a_record_that_cannot_take_the_entry_spawns_nothing(self):
        with mock.patch.object(oe.hil_lock.PendingSessions, 'add', side_effect=OSError(errno.ENOSPC, 'full')), \
                self.assertRaises(OSError):
            self.reset()
        self.assertEqual(self.pids(), [])

    def test_a_session_that_ended_withdraws_its_own_entry_and_leaves_the_rest(self):
        """#620: the owner retires its write-ahead entry once its final receipt proves the end, on any path through
        _run, beside entries it did not list; a record that cannot change keeps it, said in the operation."""
        oe.pending(SERIAL).add([{'receipt': '/w/other.json'}])
        op = self.session()
        self.assertEnded(op)
        self.assertIsNone(op.session['withdrawError'])
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': '/w/other.json'}])
        with mock.patch.object(oe.hil_lock.PendingSessions, 'withdraw', side_effect=OSError(30, 'Read-only file system')):
            op = self.session()
        self.assertEnded(op)
        self.assertIn('Read-only file system', op.session['withdrawError'])
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': '/w/other.json'},
                                                     {'receipt': op.session['receipt'], 'uid': os.geteuid()}])

    def test_an_ended_reset_lists_nothing(self):
        self.assertEnded(self.reset())
        self.assertEqual(oe.pending(SERIAL).read(), [])


class InterruptedEnd(SessionCase):
    """A KeyboardInterrupt (a CI cancel's SIGINT or SIGTERM) while a command's answer is awaited: the
    answer is drained and recorded, then the reviewed end, all within CLEANUP_TIMEOUT of the interrupt,
    which still propagates carrying the Operation. Anything else is left as before."""

    def setUp(self):
        super().setUp()
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        self.gate = self.root / 'gate'

    def when(self, ready, *acts):
        """Once an event matches `ready` (a predicate), after the client has settled on its wait, each act
        in turn: 'int' sends this process SIGINT, 'open' opens the gate, a number sleeps that long."""
        def watch():
            deadline = time.monotonic() + 20
            while not any(ready(e) for e in self.events()):
                if time.monotonic() > deadline:
                    return
                time.sleep(0.02)
            time.sleep(0.1)
            for act in acts:
                if act == 'int':
                    self.interrupted_at = time.monotonic()
                    os.kill(os.getpid(), signal.SIGINT)
                elif act == 'open':
                    self.gate.touch()
                else:
                    time.sleep(act)
        t = threading.Thread(target=watch, daemon=True)
        t.start()
        self.addCleanup(t.join, 30)

    @staticmethod
    def gated(cmd):
        return lambda e: e.get('gated') == cmd

    def interrupted(self, work=lambda s: s.check('work'), *, latched=False, script=None, timeout=30, **env):
        """The KeyboardInterrupt a session (`latched`: through _latched) raised; `work` is gated by default."""
        script = {'work': f'gate:{self.gate}', **(script or {})}
        if latched:
            run = lambda timeout: oe._latched(BOARD, work, workdir=str(self.work), timeout=timeout,  # noqa: E731
                                              openocd=str(self.exe))
        else:
            run = lambda timeout: oe._run(BOARD, work, workdir=str(self.work), timeout=timeout,  # noqa: E731
                                          openocd=str(self.exe))
        with self.assertRaises(KeyboardInterrupt) as cm:
            self.run_op(run, timeout=timeout, script=script, **env)
        return cm.exception

    def fresh(self):
        """A clean fake and record for the next subtest."""
        self.reap()
        self.events_file.unlink(missing_ok=True)
        self.gate.unlink(missing_ok=True)
        fresh_locks(self)

    def step(self, op, cmd):
        st, = [st for st in op.steps if st['cmd'] == cmd]
        return st

    def test_an_interrupt_awaiting_an_answer_drains_it_then_ends_the_session(self):
        for latched in (False, True):
            with self.subTest(latched=latched):
                self.fresh()
                self.when(self.gated('work'), 'int', 0.3, 'open')
                withdrawn, real = [], oe._withdraw_own

                def withdraw(serial, receipt, deadline=None):
                    withdrawn.append(deadline)
                    return real(serial, receipt, deadline)
                with mock.patch.object(oe, '_withdraw_own', withdraw):
                    e = self.interrupted(latched=latched)
                op = e.operation
                self.assertEqual((op.returncode, op.attempts[0].kind), (None, 'interrupted'))
                self.assertEnded(op)
                self.assertEqual(self.tcl(), ['token?', 'done?', 'work', 'reset run', 'shutdown'])
                st = self.step(op, 'work')
                self.assertEqual((st['outcome'], st['seq'], st['answer']), ('ok', 1, ''))
                self.assertIn('Info : work done', st['log'])
                self.assertEqual([s['outcome'] for s in op.steps], ['ok', 'ok', 'ok', 'sent'])
                rec = json.loads(Path(op.session['receipt']).read_text())
                self.assertEqual((rec['closed'], rec['cleanup'], rec['submitted']), (True, 'done', 2))
                (deadline,) = withdrawn
                self.assertAlmostEqual(deadline - self.interrupted_at, oe.CLEANUP_TIMEOUT, delta=0.5,
                                       msg='one deadline from the interrupt bounds the withdrawal too')
                self.assertEqual(oe.pending(SERIAL).read(), [], 'its entry withdrawn, nothing latched')
                self.assertEqual(oe.pending_refusal(SERIAL), '')
                self.assertEqual(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_a_resumed_error_answer_is_recorded_and_the_session_ended(self):
        self.when(self.gated('work'), 'int', 0.3, 'open')
        op = self.interrupted(script={'work': f'gate:{self.gate};err:nope'}).operation
        st = self.step(op, 'work')
        self.assertEqual((st['outcome'], st['answer']), ('error', 'nope'))
        self.assertIn('Error: nope', st['log'])
        self.assertEnded(op)

    def test_an_event_hook_failure_logged_after_the_interrupt_fails_the_step(self):
        self.when(self.gated('work'), 'int', 0.3, 'open')
        op = self.interrupted(script={'work': f'gate:{self.gate};event:reset-assert-post'}).operation
        st = self.step(op, 'work')
        self.assertEqual((st['outcome'], st['events']), ('error', ['event reset-assert-post failed on esp32p4.hp.cpu0']))
        self.assertIn('Error: [esp32p4.hp.cpu0] Execution of event reset-assert-post failed:', st['log'])
        self.assertEnded(op)

    def test_an_answer_lost_to_the_servers_exit_is_not_ended(self):
        self.when(self.gated('work'), 'int', 0.3, 'open')
        op = self.interrupted(script={'work': f'gate:{self.gate};die'}).operation
        self.assertEqual(op.attempts[0].cleanup, 'unknown')
        self.assertEqual(self.step(op, 'work')['outcome'], 'interrupted')
        self.assertEqual(self.tcl(), ['token?', 'done?', 'work'])
        self.assertTrue(json.loads(Path(op.session['receipt']).read_text())['closed'])

    def test_a_drain_past_the_deadline_stays_pending(self):
        with mock.patch.object(oe, 'CLEANUP_TIMEOUT', 1):
            self.when(self.gated('work'), 'int')
            op = self.interrupted().operation
            self.assertLess(time.monotonic() - self.interrupted_at, 1 + 2)
        self.assertEqual(self.step(op, 'work')['outcome'], 'interrupted')
        self.assertEqual(self.tcl(), ['token?', 'done?', 'work'])
        self.assertPending(op)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': op.session['receipt'], 'uid': os.geteuid()}])

    def test_the_drain_and_the_end_share_one_deadline(self):
        """The drain takes 1 s of a 1.5 s CLEANUP_TIMEOUT, so a reset run taking 1 s more runs past it: no
        second CLEANUP_TIMEOUT starts for the end."""
        with mock.patch.object(oe, 'CLEANUP_TIMEOUT', 1.5):
            self.when(self.gated('work'), 'int', 1.0, 'open')
            op = self.interrupted(script={'reset run': 'slow:1'}).operation
            self.assertLess(time.monotonic() - self.interrupted_at, 1.5 + 1)
        self.assertEqual(self.step(op, 'work')['outcome'], 'ok')
        self.assertIn("'reset run' still outstanding after the timeout", op.session['failure'])
        self.assertNotIn('shutdown', self.tcl())
        self.assertPending(op)

    def test_a_second_signal_during_the_end_waits_and_the_first_interrupt_carries_the_operation(self):
        """Direct: the second signal's handler runs once the Operation is built and its KeyboardInterrupt gives way to
        the first. Latched: it runs only after the latch, delivered by _latched's release, carrying the Operation."""
        order = []

        def handler(sig, frame):
            order.append('signal')
            raise KeyboardInterrupt(order.count('signal'))
        signal.signal(signal.SIGINT, handler)
        real = oe.latch

        def latch(*a):
            order.append('latch')
            return real(*a)
        for latched in (False, True):
            with self.subTest(latched=latched):
                self.fresh()
                order.clear()
                self.when(self.gated('work'), 'int', 0.2, 'int', 0.2, 'open')
                with mock.patch.object(oe, 'latch', latch):
                    e = self.interrupted(latched=latched)
                self.assertEnded(e.operation)
                if latched:
                    self.assertEqual(order, ['signal', 'latch', 'signal'])
                    self.assertEqual((e.args, e.__context__.args), ((2,), (1,)))
                    self.assertIs(e.operation, e.__context__.operation)
                else:
                    self.assertEqual((order, e.args), (['signal', 'signal'], (1,)))
                self.assertIs(signal.getsignal(signal.SIGINT), handler)

    def test_a_second_signal_before_eligibility_is_judged_waits_or_carries_the_operation(self):
        """The boundary between the first interrupt and the cleanup hold: a second signal as interruptible() is
        entered is held like any later one, and an exception that still escapes there carries the Operation."""
        order, real = [], oe.Session.interruptible

        def handler(sig, frame):
            order.append('signal')
            raise KeyboardInterrupt(order.count('signal'))
        signal.signal(signal.SIGINT, handler)

        def signalled(s, e):
            signal.raise_signal(signal.SIGINT)
            return real(s, e)

        def raised(s, e):
            raise KeyboardInterrupt('late')
        for latched in (False, True):
            with self.subTest(latched=latched, second='signal'):
                self.fresh()
                order.clear()
                self.when(self.gated('work'), 'int', 0.3, 'open')
                with mock.patch.object(oe.Session, 'interruptible', signalled):
                    e = self.interrupted(latched=latched)
                self.assertEnded(e.operation)
                self.assertEqual(order, ['signal', 'signal'])
                self.assertEqual(e.args, (2,) if latched else (1,))
            with self.subTest(latched=latched, second='raised'):
                self.fresh()
                self.when(self.gated('work'), 'int')
                with mock.patch.object(oe.Session, 'interruptible', raised):
                    e = self.interrupted(latched=latched)
                self.assertEqual(e.args, ('late',))
                self.assertIsNotNone(e.operation)
                self.assertIs(e.operation, e.__context__.operation)
                self.assertPending(e.operation)

    def test_an_interrupt_during_the_ends_reset_run_is_not_ended_again(self):
        self.when(self.gated('reset run'), 'int', 0.2, 'open')
        op = self.interrupted(lambda s: None, script={'reset run': f'gate:{self.gate}'}).operation
        self.assertEqual(self.step(op, 'reset run')['outcome'], 'interrupted')
        self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run'])
        self.assertPending(op)

    def test_a_reset_run_the_deadline_stopped_before_its_send_is_not_left_submitted(self):
        self.when(self.gated('work'), 'int', 0.3, 'open')
        with no_time_left_for('reset run'):
            op = self.interrupted().operation
        self.assertEqual(self.step(op, 'reset run')['outcome'], 'unsent')
        self.assertEqual(self.tcl(), ['token?', 'done?', 'work'])
        self.assertPending(op)
        rec = json.loads(Path(op.session['receipt']).read_text())
        self.assertEqual(rec['submitted'], self.step(op, 'work')['seq'])
        rc, result = oe.end_session(op.session['receipt'], timeout=10)
        self.assertEqual((rc, result['outcome']), (0, 'ended'), 'a later end is not refused for it')
        self.assertEqual(self.tcl()[-2:], ['reset run', 'shutdown'])

    def test_an_interrupt_before_a_command_is_sent_withdraws_it(self):
        def work(s):
            s.check('a')
            s.check('b')
        with interrupt_wrapping('b'):
            op = self.interrupted(work, script={}).operation
        self.assertEqual(self.step(op, 'b')['outcome'], 'unsent')
        self.assertEqual(self.tcl(), ['token?', 'done?', 'a'])
        self.assertPending(op)
        rec = json.loads(Path(op.session['receipt']).read_text())
        self.assertEqual(rec['submitted'], self.step(op, 'a')['seq'])
        self.assertEqual(oe.end_session(op.session['receipt'], timeout=10)[1]['outcome'], 'ended')

    def test_an_interrupt_during_shutdown_is_judged_by_its_exit(self):
        real = oe.esp_session.wait_exit

        def wait_exit(pid, proc, seconds):
            exited = real(pid, proc, seconds)
            signal.raise_signal(signal.SIGINT)
            return exited
        for ignored in (False, True):
            with self.subTest(ignored=ignored):
                self.fresh()
                env = {'FAKE_IGNORE_SHUTDOWN': '1'} if ignored else {}
                with mock.patch.object(oe.esp_session, 'wait_exit', wait_exit), \
                        mock.patch.object(oe, 'CLEANUP_TIMEOUT', 0.5 if ignored else 3):
                    op = self.interrupted(lambda s: None, script={}, **env).operation
                self.assertEqual(self.tcl(), ['token?', 'done?', 'reset run', 'shutdown'])
                if ignored:
                    self.assertPending(op)
                else:
                    self.assertEnded(op)

    def test_an_interrupt_during_the_startup_init_is_not_drained(self):
        self.when(lambda e: 'startup_init' in e, 'int', 0.2, 'open')
        op = self.interrupted(lambda s: s.check('never'), script={'init': f'gate:{self.gate}'}).operation
        self.assertEqual([(st['cmd'], st['outcome']) for st in op.steps], [('init', 'interrupted')])
        self.assertIn(self.tcl(), ([], ['token?']))
        self.assertEqual(json.loads(Path(op.session['receipt']).read_text())['init'], 'sent')
        self.assertPending(op)

    def test_an_interrupt_between_commands_stays_pending(self):
        def work(s):
            s.check('a')
            signal.raise_signal(signal.SIGINT)
            s.check('b')
        op = self.interrupted(work).operation
        self.assertEqual(self.tcl(), ['token?', 'done?', 'a'])
        self.assertEqual(self.step(op, 'a')['outcome'], 'ok')
        self.assertPending(op)

    def test_an_interrupt_after_the_answer_before_ask_records_it(self):
        real, calls = oe._log_since, []

        def log_since(log, mark):
            calls.append(mark)
            got = real(log, mark)
            if len(calls) == 2:         # ask's, after startup_init's
                signal.raise_signal(signal.SIGINT)
            return got
        with mock.patch.object(oe, '_log_since', log_since):
            op = self.interrupted(script={'work': 'ok:fine'}).operation
        st = self.step(op, 'work')
        self.assertEqual((st['outcome'], st['answer']), ('ok', 'fine'))
        self.assertIn('Info : work done', st['log'])
        self.assertEqual(self.tcl(), ['token?', 'done?', 'work', 'reset run', 'shutdown'], 'never sent again')
        self.assertEnded(op)

    def test_an_interrupt_while_sending_stays_pending(self):
        real = socket.create_connection

        class Interrupting:
            def __init__(self, sock):
                self._sock = sock

            def __getattr__(self, name):
                return getattr(self._sock, name)

            def sendall(self, data):
                if b'set hil_done 1;' in data:
                    signal.raise_signal(signal.SIGINT)
                return self._sock.sendall(data)
        with mock.patch.object(oe.esp_session.socket, 'create_connection',
                               lambda *a, **k: Interrupting(real(*a, **k))):
            op = self.interrupted().operation
        self.assertEqual(self.step(op, 'work')['outcome'], 'interrupted')
        self.assertEqual(self.tcl(), ['token?', 'done?'])
        self.assertPending(op)

    def test_only_an_interrupt_for_the_last_steps_kept_transaction_qualifies(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        s = oe.Session([], td.name, 1, 'tok')
        s.receipt_written, s.rec, s.steps = True, {'init': 'ok'}, [{'cmd': 'a', 'seq': 2}]
        s.tcl.phase, s.tcl.seq = 'sent', 2
        self.assertTrue(s.interruptible(KeyboardInterrupt()))
        for name, change in (('a stale answer', lambda: setattr(s.tcl, 'seq', 1)),
                             ('unnumbered', lambda: setattr(s.tcl, 'seq', None)),
                             ('nothing kept', lambda: setattr(s.tcl, 'phase', None)),
                             ('still sending', lambda: setattr(s.tcl, 'phase', 'sending')),
                             ('init unproven', lambda: s.rec.update(init='sent')),
                             ('the end begun', lambda: setattr(s, 'ending', True)),
                             ('the init step last', lambda: s.steps.append({'cmd': 'init'}))):
            with self.subTest(name):
                saved = (s.tcl.phase, s.tcl.seq, dict(s.rec), s.ending, list(s.steps))
                change()
                self.assertFalse(s.interruptible(KeyboardInterrupt()))
                s.tcl.phase, s.tcl.seq, s.rec, s.ending, s.steps = saved
        self.assertFalse(s.interruptible(RuntimeError()))
        self.assertTrue(s.interruptible(type('Cancel', (KeyboardInterrupt,), {})()), 'subclasses too')


class PendingRecord(unittest.TestCase):
    """agentrc#214: the record's refusal never raises, latch is public, and `pending` reads or clears it."""

    def setUp(self):
        fresh_locks(self)
        self.tracked = {'token': 't', 'supervisor': {}, 'lock': '/s/l', 'record': '/s/r.json', 'log': '/s/log'}

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = oe.main(['pending', '--serial', SERIAL, *argv])
        return rc, json.loads(out.getvalue())

    def test_a_receipt_this_user_cannot_read_still_refuses_and_names_who_listed_it(self):
        """#620: a session receipt this user may not read proves nothing, so it still refuses; the refusal says so and
        names the user that listed it, who can recheck it with `pending`, instead of an `end` this user cannot run."""
        me = os.geteuid()
        oe.pending(SERIAL).add([{'receipt': '/w/a/receipt.json', 'uid': me}, {'receipt': '/w/b/receipt.json'},
                                {'receipt': '/w/c/receipt.json', 'uid': True}])
        denied = mock.patch.object(oe.receipt_state, 'open', side_effect=PermissionError(13, 'Permission denied'), create=True)
        named = mock.patch.object(oe.pwd, 'getpwuid', return_value=types.SimpleNamespace(pw_name='tester'))
        with denied, named:
            why = oe.pending_refusal(SERIAL)
            rc, result = self.cli()
        self.assertIn(f'receipt /w/a/receipt.json (unreadable by uid {me}: permission denied)', why)
        self.assertIn(f'receipt /w/c/receipt.json (unreadable by uid {me}: permission denied)', why)
        self.assertIn(f'`hil_openocd_esp.py pending --serial {SERIAL}` run as an unknown user or uid {me} (tester),',
                      why, 'b names no uid and c a bool: both an unknown user')
        with mock.patch.object(oe.pwd, 'getpwuid', side_effect=KeyError(me)):
            self.assertEqual(oe._lister({'uid': me}), f'uid {me}', 'a uid with no passwd entry still names the uid')
        self.assertEqual(len(oe.pending(SERIAL).read()), 3, 'kept: an unreadable receipt proves no end')
        self.assertEqual((rc, result['outcome']), (1, 'refused'))
        self.assertIn('permission denied', result['sessions'][2]['describe'])
        why = oe.pending_refusal(SERIAL)
        self.assertNotIn('permission denied', why, 'a missing receipt is not a permission problem')
        self.assertIn('end a session with', why)

    def test_latch_lists_an_operations_receipts_or_names_what_left_none(self):
        self.assertEqual(oe.latch(SERIAL, None, 'x'), [])
        self.assertEqual(oe.latch(SERIAL, read_op(), 'x'), [])
        op = types.SimpleNamespace(cleanup='pending', receipts=(self.tracked,))
        self.assertEqual(oe.latch(SERIAL, op, 'x'), [{'receipt': self.tracked}])
        bare = types.SimpleNamespace(cleanup='unknown', receipts=())
        self.assertEqual(oe.latch(SERIAL, bare, 'read_security on tty'),
                         [{'receipt': {'unreceipted': 'read_security on tty: cleanup unknown', 'serial': SERIAL}}])
        self.assertEqual(len(oe.pending(SERIAL).read()), 2)

    def test_a_record_that_cannot_be_read_or_cleared_refuses_rather_than_raising(self):
        oe.latch(SERIAL, types.SimpleNamespace(cleanup='pending', receipts=(self.tracked,)), 'x')
        with mock.patch.object(oe.hil_process, 'recheck', return_value='done'), \
                mock.patch.object(oe.hil_lock.PendingSessions, 'clear',
                                  side_effect=oe.hil_lock.PendingRefused('sessions [new] are not ended')):
            self.assertIn('ask again', oe.pending_refusal(SERIAL))
        with mock.patch.object(oe.hil_lock.PendingSessions, 'read', side_effect=PermissionError('denied')):
            self.assertIn('cannot be read or cleared (denied)', oe.pending_refusal(SERIAL))

    def test_pending_entries_split_what_is_open_for_cleanup_evidence(self):
        self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [], 'retained': [], 'unrecheckable': []})
        bare = {'unreceipted': 'read_security on tty: cleanup unknown', 'serial': SERIAL}
        oe.pending(SERIAL).add([{'receipt': self.tracked}, {'receipt': '/w/receipt.json'}, {'receipt': bare},
                                {'receipt': '/w/ended.json'}])
        oe._UNLISTED[SERIAL] = [{'receipt': '/w/unlisted.json'}]
        ended = mock.patch.object(oe, 'session_observation', lambda r: ('ended' if r == '/w/ended.json' else 'running', False))
        with ended, mock.patch.object(oe.hil_process, 'recheck', return_value='running'):
            self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [self.tracked],
                                                          'retained': ['/w/unlisted.json', '/w/receipt.json'],
                                                          'unrecheckable': [bare]})
        self.assertEqual(len(oe.pending(SERIAL).read()), 4, 'read, never cleared')
        Path(oe.pending(SERIAL).path).write_text('{')
        with ended:
            out = oe.pending_entries(SERIAL)
        self.assertEqual(out['unrecheckable'], [{'unreadable': oe.pending(SERIAL).path,
                                                 'error': 'unparseable, or a malformed entry'}])
        self.assertEqual(out['retained'], ['/w/unlisted.json'])

    def test_pending_entries_lists_a_receipt_once_whatever_its_entries_carry(self):
        # a session's write-ahead entry carries its uid; latch holds the same receipt unlisted without one
        oe.pending(SERIAL).add([{'receipt': '/w/session.json', 'uid': os.geteuid()}])
        oe._UNLISTED[SERIAL] = [{'receipt': '/w/session.json'}]
        with mock.patch.object(oe, 'session_observation', lambda r: ('running', False)):
            self.assertEqual(oe.pending_entries(SERIAL)['retained'], ['/w/session.json'])

    def test_a_malformed_tracked_receipt_refuses_and_is_unrecheckable_rather_than_raising(self):
        d = self.enterContext(tempfile.TemporaryDirectory())
        lock = os.path.join(d, 'hil_op_t.lock')
        Path(lock).touch()
        good = {'token': 't', 'supervisor': {}, 'lock': lock, 'record': os.path.join(d, 'hil_op_t.json')}
        for bad in (dict(good, supervisor='x'), dict(good, supervisor=[1]), dict(good, record=5),
                    dict(good, lock=None), dict(good, token=7)):
            fresh_locks(self)
            oe.pending(SERIAL).add([{'receipt': bad}])
            with self.subTest(receipt=bad):
                self.assertIn('not proven ended', oe.pending_refusal(SERIAL))
                self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [], 'retained': [], 'unrecheckable': [bad]})
        fresh_locks(self)
        oe.pending(SERIAL).add([{'receipt': good}])
        with mock.patch.object(oe.hil_process, 'recheck', return_value='done'):
            self.assertEqual(oe.pending_refusal(SERIAL), '', 'a well-formed one still clears by itself')

    def test_each_refusal_names_what_ends_it(self):
        oe.latch(SERIAL, types.SimpleNamespace(cleanup='pending', receipts=('/w/receipt.json', self.tracked)), 'x')
        with mock.patch.object(oe.hil_process, 'recheck', return_value='running'):
            why = oe.pending_refusal(SERIAL)
        self.assertIn('hil_openocd_esp.py end --receipt', why)
        self.assertIn('clears by itself once its recheck is done', why)
        self.assertIn(f'pending --serial {SERIAL} --note', why)
        fresh_locks(self)
        oe.latch(SERIAL, types.SimpleNamespace(cleanup='unknown', receipts=()), 'x')
        why = oe.pending_refusal(SERIAL)
        self.assertNotIn('end --receipt', why)
        self.assertIn('separately reviewed recovery, then `hil_openocd_esp.py pending', why)

    def test_a_blank_note_clears_nothing(self):
        """CodeRabbit on #574: `--note ''` cleared the record as a reviewed recovery would."""
        oe.latch(SERIAL, types.SimpleNamespace(cleanup='unknown', receipts=()), 'read_security on tty')
        listed = oe.pending(SERIAL).read()
        for note in ('', '   ', '\t\n'):
            with self.subTest(note=note):
                rc, out = self.cli('--note', note)
                self.assertEqual((rc, out['outcome']), (1, 'failed'))
                self.assertIn('blank', out['error'])
                self.assertEqual(oe.pending_main(SERIAL, note)[0], 1)
        self.assertEqual((oe.pending(SERIAL).read(), oe.pending(SERIAL).cleared()), (listed, []))

    def test_the_pending_status_reports_one_read_of_the_record(self):
        """CodeRabbit on #574: the outcome came from one read and the sessions from a second, so an
        entry listed between them showed beside `clear`."""
        real, reads = oe.hil_lock.PendingSessions.read, []
        late = {'unreceipted': 'read_security on tty: cleanup unknown', 'serial': SERIAL}

        def read(record):
            got = real(record)
            if not reads:
                record.add([{'receipt': late}])
            reads.append(got)
            return got
        with mock.patch.object(oe.hil_lock.PendingSessions, 'read', read):
            rc, out = self.cli()
        self.assertEqual((rc, out['outcome'], out['refusal'], out['sessions'], len(reads)), (0, 'clear', '', [], 1))
        rc, out = self.cli()
        self.assertEqual((rc, out['outcome'], [s['ended'] for s in out['sessions']]), (1, 'refused', [False]))

    def test_the_pending_command_reports_then_clears_only_with_a_note(self):
        self.assertEqual(self.cli(), (0, {'mode': 'pending', 'serial': SERIAL, 'record': oe.pending(SERIAL).path,
                                          'outcome': 'clear', 'refusal': '', 'sessions': []}))
        oe.latch(SERIAL, types.SimpleNamespace(cleanup='unknown', receipts=()), 'read_security on tty')
        rc, out = self.cli()
        self.assertEqual((rc, out['outcome']), (1, 'refused'))
        self.assertEqual(out['sessions'], [{'kind': 'unreceipted', 'describe': oe.describe(
            {'unreceipted': 'read_security on tty: cleanup unknown', 'serial': SERIAL}), 'ended': False}])
        rc, out = self.cli('--note', 'esptool child gone: ps on ci.lan, 2026-11-22')
        self.assertEqual((rc, out['outcome'], len(out['notEnded'])), (0, 'cleared', 1))
        self.assertEqual(oe.pending(SERIAL).cleared()[-1]['note'], 'esptool child gone: ps on ci.lan, 2026-11-22')
        self.assertEqual(self.cli()[0], 0)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            oe.main(['pending', '--serial', '../x'])


class ReceiptKind(unittest.TestCase):
    def test_recheck_dirs_entries_are_named(self):
        self.assertIn("another user's state dir /s (uid 7)", oe.describe({'token': 'foreign:/s', 'foreign': '/s',
                                                                          'uid': 7}))
        self.assertIn('cannot be rechecked: lock missing', oe.describe({'unrecheckable': 'lock missing', 'files': []}))

    def test_each_receipt_is_told_apart_and_named(self):
        tracked = {'token': 't', 'supervisor': {}, 'lock': '/s/l', 'record': '/s/r.json', 'log': '/s/log'}
        native = {'pid': 4, 'startTime': '99', 'log': '/w/openocd.log'}
        for receipt, kind, text in ((tracked, 'tracked', 'esptool child, record /s/r.json'),
                                    ('/w/receipt.json', 'session', 'receipt /w/receipt.json'),
                                    (native, 'session', 'pid 4 start 99, receipt file unwritten, log /w/openocd.log'),
                                    ({'unreceipted': 'read_security: cleanup unknown'}, 'unreceipted', 'no receipt'),
                                    ({'other': 1}, None, 'unrecognised'), (7, None, 'unrecognised')):
            with self.subTest(kind=kind):
                self.assertEqual(oe.receipt_kind(receipt), kind)
                self.assertIn(text, oe.describe(receipt))
        self.assertFalse(oe.receipt_ended({'other': 1}))

    def test_a_serial_maps_to_one_lock_name(self):
        self.assertEqual(oe.pending('60:55:F9:F9:87:15').name, 'usj-60_55_F9_F9_87_15.openocd-esp-pending.json')
        self.assertEqual(oe.pending(FTDI_SERIAL).name, 'jtag-86666369.openocd-esp-pending.json')
        with self.assertRaises(ValueError):
            oe.pending('../x')


# A process of its own on the test's fake bus, locks and openocd, to be SIGKILLed.
CHILD = r'''
import importlib.util, json, os, signal, sys, time
cfg = json.loads(sys.argv[1])
spec = importlib.util.spec_from_file_location('agentrc_hil_openocd_esp', cfg['module'])
oe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oe)
oe.usb_observe.SYS_USB_DEVICES, oe.usb_observe.UDEV_DATA, oe.hil_lock.BOARD_LOCK_DIR = cfg['sys'], cfg['udev'], cfg['locks']
oe.BOOT_SETTLE = 0
'''

# An owner for End's SIGKILL cases: one `_latched` session, whose work runs `cmds` and then touches
# `ready` and waits to be killed.
OWNER = CHILD + r'''
def work(s):
    for cmd in cfg['cmds']:
        s.check(cmd)
    open(cfg['ready'], 'w').close()
    time.sleep(60)
oe._latched(cfg['board'], work, workdir=cfg['work'], timeout=60, openocd=cfg['openocd'])
'''

# One that SIGKILLs itself at the point `at` names: kill_at(owner, name) dies as that function is called
# (`after`: as it returns), the first time `when` holds for its arguments.
CRASH = CHILD + r'''
def kill_at(owner, name, when=lambda *a, **k: True, after=False):
    real = getattr(owner, name)
    def wrapped(*a, **k):
        if not (hit := when(*a, **k)) or after:
            result = real(*a, **k)
        if hit:
            os.kill(os.getpid(), signal.SIGKILL)
        return result
    setattr(owner, name, wrapped)
def wait_until(ready):
    while not ready():
        time.sleep(0.01)
    return True
def server(argv, *a, **k):
    return '--version' not in argv
def session(work):
    oe._latched(cfg['board'], work, workdir=cfg['work'], timeout=60, openocd=cfg['openocd'])
exec(cfg['at'])
exec(cfg['call'])
'''


class End(SessionCase):
    """`end` from a pending session's receipt, against the fake server the session left running."""

    def pending(self, script=None, release=True, board=BOARD, **kw):
        """A session that timed out on `work`; by default `work` is gated, and once the fake is known
        to be running it, `release` lets it finish."""
        gate = self.root / 'gate'
        script = {'work': f'gate:{gate}', **(script or {})}
        op = self.session(lambda s: s.check('work'), board=board, timeout=1, script=script, **kw)
        self.assertEqual(op.attempts[0].cleanup, 'pending')
        if script['work'].startswith('gate:'):
            self.assertEqual([e['gated'] for e in self.events() if 'gated' in e], ['work'])
            if release:
                gate.touch()
        return op.session['receipt']

    def receipt(self, path):
        return json.loads(Path(path).read_text())

    def end(self, path, timeout=10):
        return oe.end_session(path, timeout=timeout)

    def after(self, n):
        return self.tcl()[n:]

    def assertKept(self, path, rc):
        self.assertEqual(rc, 1)
        self.assertFalse(self.receipt(path)['closed'])
        pid = self.receipt(path)['pid']
        self.assertTrue(self.alive(pid))
        self.assertEqual(self.signals(), [])

    def test_the_receipt_records_init_and_every_command_submitted(self):
        op = self.session(lambda s: s.check('a'))
        rec = self.receipt(op.session['receipt'])
        self.assertEqual((rec['tool'], rec['startupInit'], rec['init'], rec['submitted'], rec['cleanup']),
                         ('hil_openocd_esp', True, 'ok', 2, 'done'))
        self.assertEqual(sorted(p.name for p in Path(op.session['dir']).glob('.receipt.*')), [])

    def test_a_command_that_finished_after_the_timeout_is_ended_then_idempotent(self):
        path = self.pending()
        n = len(self.tcl())
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome'], result['done']), (0, 'ended', '1'))
        self.assertEqual(self.after(n), ['token?', 'done?', 'reset run', 'shutdown'])
        rec = self.receipt(path)
        self.assertEqual((rec['closed'], rec['cleanup'], rec['submitted']), (True, 'done', 2))
        self.assertTrue(rec['end']['resetRun'].startswith('HIL-OK'))
        self.assertFalse(self.alive(rec['pid']))
        self.assertEqual(self.signals(), [])
        self.assertEqual(self.end(path)[0], 0)
        self.assertEqual(self.end(path)[1]['outcome'], 'alreadyEnded')

    def test_a_reset_run_never_sent_is_withdrawn_so_a_rerun_can_end_it(self):
        path = self.pending()
        before, n = self.receipt(path)['submitted'], len(self.tcl())
        with no_time_left_for('reset run'):
            rc, result = self.end(path)
        self.assertEqual((rc, result['outcome']), (1, 'failed'))
        self.assertEqual(self.receipt(path)['submitted'], before)
        self.assertNotIn('reset run', self.after(n))
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome']), (0, 'ended'))
        self.assertEqual(self.receipt(path)['submitted'], before + 1)

    def test_an_interrupt_before_the_reset_run_is_sent_withdraws_it(self):
        path = self.pending()
        before, n = self.receipt(path)['submitted'], len(self.tcl())
        with interrupt_wrapping('reset run'), self.assertRaises(KeyboardInterrupt):
            self.end(path)
        self.assertEqual(self.receipt(path)['submitted'], before)
        self.assertNotIn('reset run', self.after(n))
        self.assertEqual(self.end(path)[1]['outcome'], 'ended')

    def test_a_withdrawal_that_cannot_be_written_keeps_the_count_and_the_interrupt(self):
        path = self.pending()
        before, real = self.receipt(path)['submitted'], oe.esp_session.write_receipt

        def write_receipt(receipt, rec):
            if rec['submitted'] == before:
                raise OSError(28, 'No space left on device')
            return real(receipt, rec)
        with interrupt_wrapping('reset run'), mock.patch.object(oe.esp_session, 'write_receipt', write_receipt), \
                self.assertRaises(KeyboardInterrupt):
            self.end(path)
        self.assertEqual(self.receipt(path)['submitted'], before + 1, 'a later end refuses it as before')

    def test_end_withdraws_its_entry_from_the_probes_record_and_says_when_it_could_not(self):
        """#620: the owner's `end` retires the write-ahead entry its receipt proves ended, so another user (a CI runner,
        who cannot read the owner's 0600 receipt) is not refused for it; a relative --receipt names the same entry."""
        path = self.pending()
        oe.pending(SERIAL).add([{'receipt': '/w/other.json'}])
        alias = self.root / 'alias'
        alias.symlink_to(self.work)
        aliased = str(alias / Path(path).relative_to(self.work))
        oe.pending(SERIAL).add([{'receipt': aliased}])      # a session given its workdir through a symlink
        rel = os.path.relpath(path)
        rc, result = self.end(rel)
        self.assertEqual((rc, result['outcome'], result['withdrawn']), (0, 'ended', True))
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': '/w/other.json'}], 'only its own entries go, by any path')
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome'], result['withdrawn']), (0, 'alreadyEnded', True), 'absent again: idempotent')
        rec = self.receipt(path)
        legacy = Path(path).with_name('legacy.json')
        legacy.write_text(json.dumps({k: v for k, v in rec.items() if k != 'serial'}))
        rc, result = self.end(str(legacy))
        self.assertEqual((rc, result['outcome'], result['withdrawn']), (0, 'alreadyEnded', False))
        self.assertIn('names no probe serial', result['withdrawError'])
        self.assertIn('pending --serial', result['withdrawError'])
        oe.pending(SERIAL).add([{'receipt': path}])
        with mock.patch.object(oe.hil_lock.PendingSessions, 'withdraw', side_effect=OSError(30, 'Read-only file system')):
            rc, result = self.end(path)
        self.assertEqual((rc, result['outcome'], result['withdrawn']), (0, 'alreadyEnded', False))
        self.assertIn('Read-only file system', result['withdrawError'])
        self.assertIn({'receipt': path}, oe.pending(SERIAL).read(), 'kept, where it refuses as before')

    def test_a_closed_receipt_the_pending_record_reads_as_unreadable_keeps_its_entry(self):
        """`end` judges an already closed receipt as the pending record does (session_observation): a non-bool
        `closed` reads unreadable there, so `end` refuses it and withdraws nothing."""
        path = self.pending()
        self.assertEqual(self.end(path)[0], 0)
        Path(path).write_text(json.dumps({**self.receipt(path), 'closed': 'false'}))
        oe.pending(SERIAL).add([{'receipt': path}])
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome']), (1, 'refused'))
        self.assertIn("closed 'false' with cleanup 'done'", result['error'])
        self.assertNotIn('withdrawn', result)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': path}])

    def test_an_end_racing_the_owners_latch_waits_for_it(self):
        """The owner holds the receipt lock until its timed-out session is listed: an `end` landing between _finish
        and the latch would otherwise end and withdraw it, and the latch then list the ended receipt again."""
        gate, raced = self.root / 'gate', []
        real = oe.latch

        def latch(serial, op, what):
            if op is not None:
                gate.touch()
                raced.append(self.end(op.session['receipt'], timeout=2))
            return real(serial, op, what)
        with mock.patch.object(oe, 'latch', latch):
            op = self.run_op(lambda timeout: oe._latched(BOARD, lambda s: s.check('work'), workdir=str(self.work),
                                                         timeout=timeout, openocd=str(self.exe)),
                             timeout=1, script={'work': f'gate:{gate}'})
        path = op.session['receipt']
        (rc, result), = raced
        self.assertEqual((rc, result['outcome']), (1, 'refused'))
        self.assertIn('still holds the receipt lock', result['error'])
        self.assertEqual(op.attempts[0].cleanup, 'pending')
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': path, 'uid': os.geteuid()}])
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome'], result['withdrawn']), (0, 'ended', True))
        self.assertEqual(oe.pending(SERIAL).read(), [])

    def test_an_end_keeps_its_deadline_while_the_record_is_locked_elsewhere(self):
        """`end --timeout` bounds the withdrawal too: a record mutex held past the deadline keeps the entry, said in
        withdrawError; the end itself stands."""
        path = self.pending()
        fd = os.open(str(oe.pending(SERIAL)) + oe.hil_lock.PENDING_MUTEX, os.O_RDWR | os.O_CREAT, 0o666)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        unlock = threading.Timer(8, fcntl.flock, (fd, fcntl.LOCK_UN))    # a blocking wait still returns, late
        unlock.start()
        self.addCleanup(unlock.join)
        self.addCleanup(unlock.cancel)
        t0 = time.monotonic()
        rc, result = self.end(path, timeout=3)
        self.assertLess(time.monotonic() - t0, 5)
        self.assertEqual((rc, result['outcome'], result['withdrawn']), (0, 'ended', False))
        self.assertIn('held past', result['withdrawError'])
        unlock.cancel()
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': path, 'uid': os.geteuid()}])

    def test_an_interrupt_as_the_lock_is_taken_does_not_keep_it(self):
        path = self.pending()
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = oe._lock

        def lock_then_interrupt(receipt):
            fd = real(receipt)
            signal.raise_signal(signal.SIGINT)      # lands between the flock and the closing try
            return fd
        with mock.patch.object(oe, '_lock', lock_then_interrupt), self.assertRaises(KeyboardInterrupt):
            self.end(path)
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome']), (0, 'ended'))

    def test_a_command_still_executing_is_never_overtaken(self):
        path = self.pending(release=False)
        n = len(self.tcl())
        rc, result = self.end(path, timeout=0.5)
        self.assertEqual(result['outcome'], 'failed')
        self.assertEqual(self.after(n), [])
        self.assertKept(path, rc)

    def test_a_frame_left_unread_on_the_old_connection_is_never_overtaken(self):
        path = self.pending({'work': 'defer'})
        n = len(self.tcl())
        rc, result = self.end(path)
        self.assertEqual((result['outcome'], result['done']), ('refused', ''))
        self.assertIn('#1 is not known to have run (the server has run #none)', result['error'])
        self.assertEqual(self.after(n), ['token?', 'done?'])
        self.assertKept(path, rc)

    def interrupted_before(self, method, script=None):
        """The receipt of a session whose owner was interrupted as `method` began, its server left running."""
        def interrupt(*a, **k):
            raise KeyboardInterrupt
        with mock.patch.dict(os.environ, {'FAKE_SCRIPT': json.dumps(script or {})}), \
                mock.patch.object(oe.Session, method, interrupt), self.assertRaises(KeyboardInterrupt) as cm:
            oe._latched(BOARD, lambda s: s.check('never'), workdir=str(self.work), timeout=5, openocd=str(self.exe))
        return cm.exception.operation.session['receipt']

    def assertEndedByReset(self, path, n, submitted):
        self.assertEqual(self.after(n), ['token?', 'done?', 'reset run', 'shutdown'])
        rec = self.receipt(path)
        self.assertEqual((rec['closed'], rec['cleanup'], rec['init'], rec['submitted']), (True, 'done', 'ok', submitted))
        self.assertTrue(rec['end']['resetRun'].startswith('HIL-OK'))
        self.assertFalse(self.alive(rec['pid']))
        self.assertEqual(self.signals(), [])
        self.assertEqual(oe.pending(SERIAL).read(), [], 'end withdrew its own entry (#620)')

    def test_an_owner_gone_before_its_startup_init_answered_is_proven_then_reset(self):
        """The receipt says init `sent` with nothing submitted: `end` proves the startup init returned by the token's
        answer and its log, persists init ok before anything is submitted, then ends it as any initialised orphan."""
        path = self.interrupted_before('startup_init')
        rec = self.receipt(path)
        self.assertEqual((rec['startupInit'], rec['init'], rec['submitted']), (True, 'sent', 0))
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': path, 'uid': os.geteuid()}])
        n, real, persisted = len(self.tcl()), oe.esp_session.write_receipt, []

        def write(p, r):
            persisted.append((r['init'], r['submitted'], r['closed']))
            return real(p, r)
        with mock.patch.object(oe.esp_session, 'write_receipt', write):
            rc, result = self.end(path)
        self.assertEqual((rc, result['outcome'], result['done'], result['withdrawn']), (0, 'ended', '', True))
        self.assertEqual(persisted, [('ok', 0, False), ('ok', 1, False), ('ok', 1, True)], 'init ok before the reset')
        self.assertIn('no failed event hook', result['init'])
        self.assertEqual(self.receipt(path)['initEvidence'], result['init'])
        self.assertEndedByReset(path, n, 1)

    def test_an_owner_gone_after_init_before_any_command_is_reset(self):
        """Round 3: init ok with nothing submitted, so the server has no hil_done: '' is the zero-command answer."""
        path = self.interrupted_before('ask')
        self.assertEqual((self.receipt(path)['init'], self.receipt(path)['submitted']), ('ok', 0))
        n = len(self.tcl())
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome'], result['done']), (0, 'ended', ''))
        self.assertNotIn('init', result, 'nothing to prove')
        self.assertEndedByReset(path, n, 1)

    def test_a_server_that_ran_a_command_its_receipt_never_submitted_is_refused(self):
        for method in ('startup_init', 'ask'):
            with self.subTest(method=method):
                fresh_locks(self)
                path = self.interrupted_before(method)
                rec = self.receipt(path)
                tcl = oe.esp_session.Tcl(rec['ports'][2], rec['token'], deadline=time.monotonic() + 5)
                tcl(oe._wrap('stray', 1))
                tcl.close()
                n = len(self.tcl())
                rc, result = self.end(path)
                self.assertEqual((result['outcome'], result['done']), ('refused', '1'))
                self.assertIn('no command was submitted, yet the server has run #1', result['error'])
                self.assertEqual(self.after(n), ['token?', 'done?'])
                self.assertEqual(self.receipt(path)['init'], rec['init'], 'not promoted')
                self.assertKept(path, rc)
                self.reap()

    def test_a_startup_init_not_proven_by_its_log_is_refused(self):
        """A failed event hook during the startup init, or a log that cannot be read, leaves init `sent` unproven:
        refused once the server answered, nothing submitted, the receipt as it was."""
        for name, script, log in (('event', {'init': 'event:examine-end'}, contextlib.nullcontext()),
                                  ('unreadable', None, self.unreadable_log())):
            with self.subTest(name), log:
                fresh_locks(self)
                path = self.interrupted_before('startup_init', script)
                before = self.receipt(path)
                n = len(self.tcl())
                rc, result = self.end(path)
                self.assertEqual(result['outcome'], 'refused')
                self.assertIn('the startup init is not proven', result['error'])
                self.assertEqual(self.after(n), ['token?', 'done?'])
                self.assertEqual(self.receipt(path), before)
                self.assertKept(path, rc)
                self.reap()

    def test_a_startup_init_that_failed_or_hung_is_refused(self):
        for script, state in (({'init': 'event:examine-end'}, 'failed'), ({'init': 'hang'}, 'sent')):
            with self.subTest(state=state):
                op = self.session(timeout=1.5, script=script)
                path = op.session['receipt']
                self.assertEqual(self.receipt(path)['init'], state)
                n = len(self.tcl())
                rc, result = self.end(path, timeout=1)
                if state == 'failed':
                    self.assertEqual(result['outcome'], 'refused')
                    self.assertIn('separately reviewed recovery', result['error'])
                else:       # still in init: the token is never answered
                    self.assertEqual(result['outcome'], 'failed')
                self.assertEqual(self.after(n), [])
                self.assertKept(path, rc)
                self.reap()

    def test_contradictory_lifecycle_fields_are_refused(self):
        path = self.pending()
        rec = self.receipt(path)
        for change in ({'startupInit': False}, {'startupInit': 'yes'}, {'startupInit': 1}, {'startupInit': None},
                       {k: v for k, v in rec.items() if k != 'startupInit'}, {'init': None, 'submitted': 0},
                       {'init': 'sent', 'submitted': 1}, {'init': 'failed'}, {'submitted': None},
                       {'submitted': False}, {'submitted': ''}, {'submitted': -1}, {'submitted': 1.0},
                       {'init': 'ok', 'submitted': None}):
            with self.subTest(change=change):
                bad = change if 'argv' in change else {**rec, **change}
                oe.esp_session.write_receipt(path, bad)
                n = len(self.tcl())
                rc, result = self.end(path)
                self.assertEqual(result['outcome'], 'refused')
                self.assertIn(oe.NEEDS_RECOVERY, result['error'])
                self.assertEqual(self.after(n), [])
                self.assertKept(path, rc)
        legacy = self.legacy(['init', 'work'])
        oe.esp_session.write_receipt(legacy, {**self.receipt(legacy), 'startupInit': True})
        n = len(self.tcl())
        rc, result = self.end(legacy)
        self.assertIn("startupInit True contradicts its argv's init mode", result['error'])
        self.assertEqual(self.after(n), [])
        self.assertKept(legacy, rc)

    def killed_owner(self, cmds=(), script=None):
        """The receipt of an OWNER SIGKILLed once its work ran `cmds`, or, with init gated in `script`, once its
        receipt was written, before the startup init answered (the gate then opens)."""
        ready, gate = self.root / 'ready', (script or {}).get('init', '').removeprefix('gate:')
        ready.unlink(missing_ok=True)
        cfg = self.child_cfg(cmds=list(cmds), ready=str(ready))
        env = {**os.environ, 'FAKE_SCRIPT': json.dumps(script or {})}
        owner = subprocess.Popen([sys.executable, '-c', OWNER, json.dumps(cfg)], env=env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(owner.wait, 10)
        self.addCleanup(owner.kill)
        deadline = time.monotonic() + 20
        while not (ready.exists() if not gate else list(self.work.glob('*/receipt.json'))):
            self.assertLess(time.monotonic(), deadline, 'the owner never got there')
            self.assertIsNone(owner.poll())
            time.sleep(0.05)
        owner.kill()
        owner.wait(10)
        if gate:
            # the fake binds its Tcl port before its startup init, which the gate holds
            while not any('startup_init' in e for e in self.events()):
                self.assertLess(time.monotonic(), deadline, 'the fake never listened')
                time.sleep(0.05)
            Path(gate).touch()
        path, = self.work.glob('*/receipt.json')
        return str(path)

    def test_a_sigkilled_owner_is_ended_by_reset_run_wherever_it_stopped(self):
        """Owners killed before their startup init answered (init `sent`, nothing submitted), after init with no
        command (init ok, nothing submitted) and after a command ran: each closed by `end` with the reviewed end."""
        for name, cmds, script, init, done in (('before startup', (), {'init': f'gate:{self.root / "gate"}'}, 'sent', ''),
                                               ('after init', (), None, 'ok', ''),
                                               ('after a command', ('a',), None, 'ok', '1')):
            with self.subTest(name):
                for p in self.work.iterdir():
                    shutil.rmtree(p)
                self.locks = fresh_locks(self)
                path = self.killed_owner(cmds, script)
                rec = self.receipt(path)
                self.assertEqual((rec['init'], rec['submitted'], rec['closed']), (init, len(cmds), False))
                self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': path, 'uid': os.geteuid()}])
                n = len(self.tcl())
                rc, result = self.end(path)
                self.assertEqual((rc, result['outcome'], result.get('done'), result.get('withdrawn')), (0, 'ended', done, True), result)
                self.assertEqual('init' in result, init == 'sent')
                # the dead owner's own token check, still queued behind a gated init, may be served first
                after = self.after(n)
                self.assertEqual(after[-4:], ['token?', 'done?', 'reset run', 'shutdown'])
                self.assertIn(after[:-4], ([], ['token?']) if script else ([],))
                rec = self.receipt(path)
                self.assertEqual((rec['closed'], rec['cleanup'], rec['init'], rec['submitted']),
                                 (True, 'done', 'ok', len(cmds) + 1))
                self.assertFalse(self.alive(rec['pid']))
                self.assertEqual(oe.pending(SERIAL).read(), [])

    def legacy(self, sent=(), board=BOARD, script=None):
        """A server started `noinit` and the receipt this provider wrote for it before startup init (no
        `startupInit`), its gone owner having sent `sent` on its own connection, init first as it did then."""
        tool, cfgs = oe.find_openocd(str(self.exe)), oe.admit(board)[1]
        out = Path(tempfile.mkdtemp(prefix='hil_openocd_esp_', dir=self.work))
        log, path = out / 'openocd.log', str(out / 'receipt.json')
        log.touch()
        port, token = oe.esp_session.free_ports(1)[0], 'legacy-token'
        argv = oe.server_argv(tool, cfgs, oe.adapter_location(board['uid'], cfgs), board['uid'], tcl_port=port,
                              token=token, log=str(log))
        argv[-2:-2] = ['-c', 'noinit']
        env = {**os.environ, 'FAKE_SCRIPT': json.dumps(script or {})}
        proc = subprocess.Popen(argv, cwd=out, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        oe.esp_session.wait_for(proc, str(log), f'Listening on port {port}', time.monotonic() + 10)
        rec = {'pid': proc.pid, 'startTime': oe.esp_session.start_time(proc.pid), 'argv': argv,
               'ports': [None, None, port], 'token': token, 'log': str(log), 'closed': False,
               'tool': 'hil_openocd_esp', 'init': None, 'submitted': 0, 'serial': board['uid']}
        oe.esp_session.write_receipt(path, rec)
        tcl = oe.esp_session.Tcl(port, token, deadline=time.monotonic() + 1)
        try:
            for seq, cmd in enumerate(sent, 1):
                rec.update(submitted=seq, **({'init': 'sent'} if cmd == 'init' else {}))
                oe.esp_session.write_receipt(path, rec)
                try:
                    answer = tcl(oe._wrap(cmd, seq))
                except TimeoutError:
                    break
                if cmd == 'init':
                    rec['init'] = 'ok' if answer.startswith('HIL-OK') else 'failed'
                    oe.esp_session.write_receipt(path, rec)
        finally:
            tcl.close()
        return path

    def test_an_old_noinit_server_left_before_init_is_ended_by_shutdown_alone(self):
        """ci.lan P4: the owner gone before init. A `noinit` server touched no target, so `end` shuts it down
        without `reset run`."""
        path = self.legacy()
        n = len(self.tcl())
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome'], result['done'], result['withdrawn']), (0, 'ended', '', True))
        self.assertEqual(self.after(n), ['token?', 'done?', 'shutdown'])
        rec = self.receipt(path)
        self.assertEqual((rec['closed'], rec['cleanup'], rec['end']['shutdownOnly']), (True, 'done', 'init never sent'))
        self.assertFalse(self.alive(rec['pid']))
        self.assertEqual(self.signals(), [])

    def test_an_old_noinit_receipt_after_a_failed_or_unproven_init_is_refused(self):
        for script, state in (({'init': 'err:no device'}, 'failed'), ({'init': 'hang'}, 'sent')):
            with self.subTest(state=state):
                path = self.legacy(['init'], script=script)
                self.assertEqual(self.receipt(path)['init'], state)
                n = len(self.tcl())
                rc, result = self.end(path, timeout=2)
                self.assertEqual(result['outcome'], 'refused')
                self.assertIn('separately reviewed recovery', result['error'])
                self.assertEqual(self.after(n), [])
                self.assertKept(path, rc)
                self.reap()

    def test_an_old_noinit_orphan_whose_owner_inited_on_its_own_connection_is_not_shut_down(self):
        """init ran on the dead owner's connection, so end's `reset run` is refused before 'init': a
        failed reset run, never followed by shutdown, since the server may still reach the target. A USJ
        route is never asked whether its adapter is gone."""
        path = self.legacy(['init', 'work'])
        n = len(self.tcl())
        with mock.patch.object(oe, 'adapter_gone', side_effect=AssertionError('asked')):
            rc, result = self.end(path)
        self.assertEqual((result['outcome'], result['done']), ('failed', '2'))
        self.assertNotIn('adapterLoss', result)
        self.assertEqual(self.after(n), ['token?', 'done?', 'reset run'])
        self.assertKept(path, rc)

    def ftdi_pending(self, **kw):
        """A timed-out FTDI session left running for `end`."""
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)
        return self.pending(board=FTDI_BOARD, **kw)

    def test_an_ftdi_orphan_whose_adapter_is_gone_is_shut_down_alone(self):
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)
        for name, make, submitted in (('startup', lambda: self.pending(board=FTDI_BOARD), 1),
                                      ('noinit', lambda: self.legacy(['init', 'work'], board=FTDI_BOARD), 2)):
            with self.subTest(name):
                path = make()
                oe.pending(FTDI_SERIAL).add([{'receipt': path}])
                n = len(self.tcl())
                with self.fake_adapter_gone():
                    rc, result = self.end(path)
                self.assertEqual((rc, result['outcome'], result['targetReset'], result['withdrawn']),
                                 (0, 'ended', False, True))
                self.assertEqual(self.after(n), ['token?', 'done?', 'shutdown'], 'no reset run')
                rec = self.receipt(path)
                self.assertEqual(self.asked, [rec['pid']])
                self.assertEqual((rec['closed'], rec['cleanup'], rec['end']['targetReset']), (True, 'done', False))
                self.assertIn('POLLHUP', rec['end']['shutdownOnly'])
                self.assertEqual(rec['submitted'], submitted, 'nothing but shutdown was sent')
                self.assertFalse(self.alive(rec['pid']))
                self.assertEqual(self.signals(), [])
                self.assertEqual(oe.pending(FTDI_SERIAL).read(), [])
                self.assertEqual(self.end(path)[1]['outcome'], 'alreadyEnded')

    def test_an_ftdi_orphan_whose_adapter_is_not_proven_gone_gets_the_ordinary_end(self):
        """A startup-init server lets `end`'s connection reset run; an old `noinit` one refuses it there."""
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)
        for name, make, outcome in (('startup', lambda: self.pending(board=FTDI_BOARD), 'ended'),
                                    ('noinit', lambda: self.legacy(['init', 'work'], board=FTDI_BOARD), 'failed')):
            with self.subTest(name):
                path = make()
                n = len(self.tcl())
                with self.fake_adapter_gone(gone=False):
                    rc, result = self.end(path)
                self.assertEqual((result['outcome'], result['adapterLoss']['gone']), (outcome, False))
                if outcome == 'ended':
                    self.assertEqual((rc, self.after(n)), (0, ['token?', 'done?', 'reset run', 'shutdown']))
                    self.assertFalse(self.alive(self.receipt(path)['pid']))
                else:
                    self.assertEqual(self.after(n), ['token?', 'done?', 'reset run'])
                    self.assertKept(path, rc)

    def test_an_ftdi_orphan_with_a_command_not_known_to_have_run_is_never_asked(self):
        path = self.ftdi_pending(script={'work': 'defer'})
        n = len(self.tcl())
        with mock.patch.object(oe, 'adapter_gone', side_effect=AssertionError('asked')):
            rc, result = self.end(path)
        self.assertEqual(result['outcome'], 'refused')
        self.assertEqual(self.after(n), ['token?', 'done?'])
        self.assertKept(path, rc)

    def test_a_receipts_route_is_read_from_its_argv(self):
        scripts = '/opt/t/share/openocd/scripts'
        ftdi = {'argv': ['/bin/openocd', '-s', scripts, '-c', 'x', '-f', f'{scripts}/board/esp32s3-ftdi.cfg']}
        usj = {'argv': ['/bin/openocd', '-s', scripts, '-f', f'{scripts}/board/esp32p4-builtin.cfg']}
        elsewhere = {'argv': ['/bin/openocd', '-s', scripts, '-f', '/tmp/board/esp32s3-ftdi.cfg']}
        self.assertEqual([oe._receipt_is_ftdi(r) for r in (ftdi, usj, elsewhere, {'argv': ['/bin/openocd']})],
                         [True, False, False, False])

    def test_a_failed_reset_run_is_never_followed_by_shutdown(self):
        path = self.pending({'reset run': 'err:Target not examined yet'})
        n = len(self.tcl())
        rc, result = self.end(path)
        self.assertEqual(result['outcome'], 'failed')
        self.assertEqual(self.after(n), ['token?', 'done?', 'reset run'])
        self.assertKept(path, rc)

    def test_an_event_failure_on_reset_run_is_never_followed_by_shutdown(self):
        path = self.pending({'reset run': 'event:reset-assert-post'})
        n = len(self.tcl())
        rc, result = self.end(path)
        self.assertEqual((result['outcome'], result['events']),
                         ('failed', ['event reset-assert-post failed on esp32p4.hp.cpu0']))
        self.assertTrue(result['resetRun'].startswith('HIL-OK'))
        self.assertEqual(self.after(n), ['token?', 'done?', 'reset run'])
        self.assertNotEqual(self.receipt(path).get('cleanup'), 'done')
        self.assertKept(path, rc)

    def test_an_unreadable_log_for_reset_run_is_never_followed_by_shutdown(self):
        path = self.pending()
        n = len(self.tcl())
        with self.unreadable_log():
            rc, result = self.end(path)
        self.assertEqual(result['outcome'], 'failed')
        self.assertIn("'reset run' failed: its log could not be read", result['error'])
        self.assertEqual(self.after(n), ['token?', 'done?', 'reset run'])
        self.assertNotEqual(self.receipt(path).get('cleanup'), 'done')
        self.assertKept(path, rc)

    def test_a_server_still_running_after_shutdown_keeps_the_receipt(self):
        path = self.pending(FAKE_IGNORE_SHUTDOWN='1')
        rc, result = self.end(path, timeout=1)
        self.assertIn('exit not confirmed after shutdown', result['error'])
        self.assertKept(path, rc)

    def test_another_process_or_a_foreign_server_is_sent_nothing(self):
        path = self.pending()
        rec, n = self.receipt(path), len(self.tcl())
        oe.esp_session.write_receipt(path, {**rec, 'startTime': '1'})
        rc, result = self.end(path)
        self.assertIn('not the openocd this receipt names', result['error'])
        oe.esp_session.write_receipt(path, {**rec, 'token': 'someone-else'})
        rc, result = self.end(path)
        self.assertIn('another server', result['error'])
        self.assertEqual(self.after(n), ['token?'])
        self.assertKept(path, rc)

    def test_a_server_that_is_gone_is_refused(self):
        path = self.pending()
        pid = self.receipt(path)['pid']
        os.kill(pid, signal.SIGKILL)       # a stand-in; gone as a crashed openocd would be
        for _ in range(50):
            if not self.alive(pid):
                break
            time.sleep(0.1)
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome']), (1, 'refused'))
        self.assertFalse(self.receipt(path)['closed'])

    def test_a_receipt_closed_without_the_reviewed_end_is_refused(self):
        op = self.session(lambda s: s.check('x'), script={'x': 'die'})
        rc, result = self.end(op.session['receipt'])
        self.assertEqual((rc, result['outcome']), (1, 'refused'))
        self.assertIn("cleanup 'unknown'", result['error'])

    def test_an_interrupt_propagates_and_keeps_the_receipt(self):
        path = self.pending(release=False)
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        timer = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT))
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(KeyboardInterrupt):
            self.end(path, timeout=30)
        self.assertKept(path, 1)

    def test_a_live_session_owns_its_receipt_until_it_finalizes(self):
        # end must not read `submitted`, query and act while the session can still send a command
        started, go, ops = threading.Event(), threading.Event(), []

        def work(s):
            s.check('a')
            started.set()
            go.wait(20)
            s.check('b')
        t = threading.Thread(target=lambda: ops.append(self.session(work, timeout=30)))
        t.start()
        self.addCleanup(t.join, 30)
        self.addCleanup(go.set)
        self.assertTrue(started.wait(20))
        path = next(self.work.glob('*/receipt.json'))
        n = len(self.tcl())
        rc, result = self.end(str(path), timeout=1)
        self.assertEqual((rc, result['outcome']), (1, 'refused'))
        self.assertIn('still the owner', result['error'])
        self.assertEqual(self.after(n), [])
        go.set()
        t.join(30)
        self.assertEqual(ops[0].returncode, 0)

    def test_an_end_waiting_on_a_session_that_finishes_ends_nothing(self):
        started, go, results = threading.Event(), threading.Event(), []

        def work(s):
            started.set()
            go.wait(20)
        t = threading.Thread(target=lambda: self.session(work, timeout=30))
        t.start()
        self.addCleanup(t.join, 30)
        self.addCleanup(go.set)
        self.assertTrue(started.wait(20))
        path = str(next(self.work.glob('*/receipt.json')))
        e = threading.Thread(target=lambda: results.append(self.end(path, timeout=20)))
        e.start()
        time.sleep(0.5)
        go.set()
        t.join(30)
        e.join(30)
        rc, result = results[0]
        self.assertEqual((rc, result['outcome']), (0, 'alreadyEnded'))
        self.assertEqual(self.tcl().count('reset run'), 1)

    def test_two_concurrent_ends_end_the_session_once(self):
        path = self.pending()
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.end(path, timeout=20))) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(sorted((rc, r['outcome']) for rc, r in results), [(0, 'alreadyEnded'), (0, 'ended')])
        self.assertEqual(self.tcl().count('reset run'), 1)
        self.assertEqual(self.tcl().count('shutdown'), 1)

    def test_the_server_never_inherits_the_receipt_lock(self):
        op = self.session()
        fds, = [e['fds'] for e in self.events() if 'fds' in e]
        self.assertNotIn(op.session['receipt'] + '.lock', fds)

    def test_without_a_pidfd_end_is_refused(self):
        path = self.pending()
        n = len(self.tcl())
        for patch in (mock.patch.object(oe.os, 'pidfd_open', None),
                      mock.patch.object(oe.os, 'pidfd_open', side_effect=OSError(38, 'Function not implemented'))):
            with self.subTest(patch=patch), patch:
                rc, result = self.end(path)
                self.assertEqual(result['outcome'], 'refused')
                self.assertIn('pidfd', result['error'])
        self.assertEqual(self.after(n), [])
        self.assertKept(path, rc)

    def test_an_uncertain_exit_is_not_an_exit(self):
        path = self.pending(FAKE_IGNORE_SHUTDOWN='1')

        class Poller:
            def register(self, fd, events):
                self.fd = fd

            def poll(self, ms):
                return [(self.fd, oe.select.POLLNVAL)]
        with mock.patch.object(oe.select, 'poll', Poller):
            rc, result = self.end(path)
        self.assertIn('exit not confirmed', result['error'])
        self.assertKept(path, rc)

    def test_the_command_line(self):
        path = self.pending()
        cli = [sys.executable, str(SCRIPTS / 'hil_openocd_esp.py'), 'end', '--receipt', path, '--timeout', '10']
        r = subprocess.run(cli, capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, json.loads(r.stdout)['outcome']), (0, 'ended'), r.stderr)
        r = subprocess.run(cli[:-4] + ['--receipt', str(self.work / 'none.json')], capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(r.returncode, 2)


class CrashPoints(SessionCase):
    """#671: a process SIGKILLed where what it leaves on disk or running differs. The next take or `end` reconciles
    it or refuses naming it. test_a_sigkilled_owner_is_ended_by_reset_run_wherever_it_stopped has the points where a
    served session's last command had run."""
    reset, end, receipt, assertKept = PendingRegistry.reset, End.end, End.receipt, End.assertKept
    SPAWN = "kill_at(oe.subprocess, 'Popen', server{})"

    def crash(self, at, call="session(lambda s: s.check('work'))", script=None, **env):
        """Run `call` in a process that SIGKILLs itself at `at`; the session's receipt path."""
        r = subprocess.run([sys.executable, '-c', CRASH, json.dumps(self.child_cfg(at=at, call=call))],
                           env={**os.environ, 'FAKE_SCRIPT': json.dumps(script or {}), **env}, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(r.returncode, -signal.SIGKILL, r.stderr)
        return str(next(self.work.glob('hil_openocd_esp_*'), self.work) / 'receipt.json')

    def assertRefused(self, *named):
        """The next take starts nothing, naming what is left."""
        servers = self.pids()
        with self.assertRaisesRegex(RuntimeError, 'not proven ended') as cm:
            self.reset()
        for text in named:
            self.assertIn(text, str(cm.exception))
        self.assertEqual(self.pids(), servers)

    def test_listed_with_no_server_refuses(self):
        path = self.crash(self.SPAWN.format(''))
        self.assertRefused(path)
        with self.assertRaises(FileNotFoundError):
            self.end(path)
        self.assertEqual(self.pids(), [])

    def test_a_server_with_no_receipt_yet_refuses_and_its_argv_names_the_listed_dir(self):
        path = self.crash(self.SPAWN.format(', after=True'))
        wait_for(self, self.pids, 'the server never ran', 20)
        self.assertRefused(path)
        with self.assertRaises(FileNotFoundError):
            self.end(path)
        pid, = self.pids()
        self.assertIn(str(Path(path).with_name('openocd.log')), oe.esp_session.cmdline(pid))
        self.assertTrue(self.alive(pid))
        self.assertEqual(self.signals(), [])

    def test_a_command_submitted_but_never_sent_refuses(self):
        path = self.crash("kill_at(oe, '_wrap')")
        self.assertRefused(path)
        rc, result = self.end(path)
        self.assertIn('#1 is not known to have run (the server has run #none)', result['error'])
        self.assertKept(path, rc)
        self.assertRefused(path)

    def test_a_command_still_running_refuses_until_it_has_run_then_ends(self):
        gate = self.root / 'gate'
        path = self.crash("events = lambda: open(os.environ['FAKE_EVENTS']).read()\n"
                          "kill_at(oe.esp_session.Tcl, '_receive', lambda tcl: tcl.seq and wait_until(lambda: 'gated' in events()))",
                          script={'work': f'gate:{gate}'})
        self.assertRefused(path)
        rc, result = self.end(path, timeout=0.5)
        self.assertEqual(result['outcome'], 'failed')
        self.assertKept(path, rc)
        gate.touch()
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome'], result['withdrawn']), (0, 'ended', True), result)
        self.assertEqual(oe.pending(SERIAL).read(), [])

    def test_a_server_that_shut_down_before_its_receipt_closed_refuses(self):
        path = self.crash("kill_at(oe.esp_session, 'write_receipt', lambda path, rec: rec['closed'])")
        self.assertEqual(self.tcl()[-1], 'shutdown')
        self.assertRefused(path)
        rc, result = self.end(path)
        self.assertEqual((rc, result['outcome']), (1, 'refused'))
        self.assertIn('gone', result['error'])
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': path, 'uid': os.geteuid()}])

    def test_a_closed_receipt_still_listed_clears_at_the_next_take(self):
        path = self.crash("kill_at(oe, '_withdraw_own')")
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': path, 'uid': os.geteuid()}])
        self.assertEnded(self.reset())
        self.assertEqual(oe.pending(SERIAL).read(), [])

    def test_a_session_whose_receipt_could_not_be_written_refuses(self):
        """Killed before its latch, the server running or exited on its own: the write-ahead path goes only once
        what stands for the session is listed."""
        for name, env, wait, named in (('running', {}, '', 'receipt file unwritten'),
                                       ('exited', {'FAKE_EXIT_AT_START': '1'},
                                        "os.waitid(os.P_PID, rec['pid'], os.WEXITED | os.WNOWAIT)", 'cleanup unknown')):
            with self.subTest(name):
                self.locks = fresh_locks(self)
                self.crash(f"def write(path, rec):\n    {wait}\n    raise OSError(28, 'No space left on device')\n"
                           "oe.esp_session.write_receipt = write\n"
                           "kill_at(oe, 'latch', lambda serial, op, what: op is not None)", **env)
                wait_for(self, self.pids, 'the server never ran', 20)
                self.assertRefused(named)
                self.reap()
                self.events_file.unlink()

    def test_an_end_killed_with_its_reset_run_submitted_but_never_sent_refuses(self):
        path = self.crash('', call="session(lambda s: os.kill(os.getpid(), signal.SIGKILL))")
        self.crash("kill_at(oe, '_wrap')", call=f'oe.end_session({path!r}, timeout=10)')
        rc, result = self.end(path)
        self.assertIn('#1 is not known to have run (the server has run #none)', result['error'])
        self.assertKept(path, rc)
        self.assertRefused(path)

    def read_crash(self, at):
        """read_security's owner killed at `at`, its esptool child a script that touches `started`, then waits for
        `gate`."""
        esptool, self.started, self.gate = (self.root / n for n in ('esptool.py', 'started', 'gate'))
        esptool.write_text(f'import os, time\nopen({str(self.started)!r}, "w").close()\n'
                           f'while not os.path.exists({str(self.gate)!r}):\n    time.sleep(0.01)\n')
        self.addCleanup(self.gate.touch)
        self.crash(f"oe.usj_tty, oe.hil_flash.tool_python = lambda s: '/dev/ttyACM3', lambda t: sys.executable\n"
                   f'oe.ESPTOOL_SESSION, started = {str(esptool)!r}, {str(self.started)!r}\n' + at,
                   call=f"oe.read_security({SERIAL!r}, chip='esp32p4', workdir=cfg['work'], timeout=60, retains_lock=True)")
        return str(self.work / oe.SECURITY_STATE)

    def test_a_security_read_listed_with_no_child_clears_at_the_next_take(self):
        state = self.read_crash("kill_at(oe.hil_process, 'run_tracked')")
        entry, = oe.pending(SERIAL).read()
        self.assertEqual(entry['receipt']['stateDir'], state)
        self.assertEnded(self.reset())
        self.assertEqual(oe.pending(SERIAL).read(), [])

    def test_a_security_read_killed_before_its_supervisor_started_refuses(self):
        state = self.read_crash("kill_at(oe.hil_process.subprocess, 'Popen')")
        self.assertRefused(f'esptool children in state dir {state}')
        self.assertFalse(self.started.exists())

    def test_a_security_read_whose_child_runs_on_refuses_until_it_ends(self):
        state = self.read_crash("kill_at(oe.hil_process, '_follow', lambda *a: wait_until(lambda: os.path.exists(started)))")
        self.assertRefused(f'esptool children in state dir {state}')
        self.gate.touch()
        wait_for(self, lambda: not oe.pending_refusal(SERIAL), 'the ended child still refuses', 20)
        self.assertEqual(oe.pending(SERIAL).read(), [])


class Segments(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.f = Path(td.name) / 'app.bin'
        self.f.write_bytes(b'\x01' * 0x1001)

    def seg(self, **kw):
        return {'offset': 0x10000, 'file': str(self.f), 'size': 0x1001, **kw}

    def test_admitted_segments_keep_their_order_and_bytes(self):
        g = Path(str(self.f) + '2')
        g.write_bytes(b'\x02' * 4)
        got = oe.admit_segments([self.seg(), self.seg(offset=0x2000, file=str(g), size=4, encrypted='false')])
        self.assertEqual([(r['offset'], r['erase'], d[:1]) for r, d in got],
                         [(0x10000, [0x10000, 0x12000], b'\x01'), (0x2000, [0x2000, 0x3000], b'\x02')])

    def test_guards(self):
        for segs, why in (([], 'no segments'), (None, 'no segments'), ([self.seg(size=0)], 'positive'),
                          ([self.seg(size=0x1000)], '4097 bytes, the segment says 4096'),
                          ([self.seg(offset=0x10004)], 'multiple of 0x1000'), ([self.seg(offset=-0x1000)], 'multiple'),
                          ([self.seg(offset=True)], 'multiple'), ([self.seg(size='0x1001')], 'positive'),
                          ([self.seg(compress=True)], 'nothing but'), ([{'offset': 0, 'file': str(self.f)}], 'want'),
                          ([self.seg(encrypted=True)], 'encrypted writes'), ([self.seg(encrypted='true')], 'encrypted'),
                          ([self.seg(file=str(self.f) + 'x')], 'No such file'),
                          ([self.seg(), self.seg(offset=0x11000)], 'overlap'), ([('0', str(self.f), 1)], 'want')):
            with self.subTest(segs=segs, why=why), self.assertRaisesRegex(ValueError, why):
                oe.admit_segments(segs)

    def test_a_file_openocd_would_load_as_elf_ihex_or_srecord_is_refused(self):
        # image.c autodetect_image_type reads these by their embedded addresses, not at the offset
        for head in (b'\x7fELF\x01\x01\x01\x00\x00', b':020000040800F2\r\n', b':10010000214601360121470136007EFE09\r\n',
                     b'S00F000068656C6C6F202020202000003C\r\n', b'S1137AF00A0A0D0000000000000000000000000061\r\n'):
            self.f.write_bytes(head.ljust(0x1001, b'\x00'))
            with self.subTest(head=head), self.assertRaisesRegex(ValueError, 'would load it as'):
                oe.admit_segments([self.seg()])

    def test_raw_binaries_that_only_resemble_those_are_admitted(self):
        # an ESP image, files under 9 bytes, a record type past 05, a non-digit S type, a broken ELF magic
        for head, pad in ((b'\xe9\x03\x02\x4f', True), (b':0200000', False), (b'S113', False),
                          (b':02000006xx', True), (b'SA13000000', True), (b'\x7fEL\x00', True)):
            self.f.write_bytes(head.ljust(0x1001, b'\x00') if pad else head)
            with self.subTest(head=head):
                self.assertEqual(len(oe.admit_segments([self.seg(size=self.f.stat().st_size)])), 1)

    def test_a_path_that_would_reach_tcl_unquoted_is_refused(self):
        odd = self.f.parent / 'a b.bin'
        odd.write_bytes(b'\x00' * 4)
        with self.assertRaisesRegex(ValueError, 'reaches Tcl'):
            oe.admit_segments([{'offset': 0, 'file': str(odd), 'size': 4}])

    def test_adjacent_erase_extents_are_fine(self):
        self.assertEqual(len(oe.admit_segments([self.seg(), self.seg(offset=0x12000)])), 2)


class RetainedLock(SessionCase):
    """Deny by default: no openocd_esp session, and no board access preparing one, runs for a
    caller that does not declare it keeps the board lock through a pending cleanup."""

    def test_every_entry_point_refuses_an_undeclared_caller_before_any_access(self):
        never = {'side_effect': AssertionError('touched')}
        guards = [mock.patch.object(oe.subprocess, 'Popen', **never), mock.patch.object(oe.subprocess, 'run', **never),
                  mock.patch.object(oe, 'usj_tty', **never), mock.patch.object(oe, '_usj_walk', **never),
                  mock.patch.object(oe.hil_flash, 'tool_python', **never),
                  mock.patch.object(oe.hil_flash, '_once', **never)]
        for g in guards:
            g.start()
            self.addCleanup(g.stop)
        ops = {'flash': lambda **kw: oe.flash_openocd_esp(BOARD, [], security=read_op(), workdir=str(self.work),
                                                           timeout=5, **kw),
               'reset': lambda **kw: oe.reset_openocd_esp(BOARD, workdir=str(self.work), timeout=5, **kw),
               'security': lambda **kw: oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=5,
                                                         **kw)}
        for name, op in ops.items():
            for kw in ({}, {'retains_lock': False}, {'retains_lock': 'yes'}, {'retains_lock': 1},
                       {'retains_lock': None}):
                with self.subTest(op=name, kw=kw), self.assertRaisesRegex(RuntimeError, 'retains_lock=True'):
                    op(**kw)
        self.assertEqual((self.events(), list(self.work.iterdir())), ([], []))

    def test_refusal_is_the_check_a_consumer_makes_before_its_own_sessions(self):
        self.assertIn('retains_lock=True', oe.refusal())
        self.assertEqual(oe.refusal(retains_lock=True), '')
        with mock.patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'RUNNER_TRACKING_ID': 'x'}):
            self.assertEqual(oe.refusal(retains_lock=True), '')


class SessionState(unittest.TestCase):
    """session_state: liveness by pid and start time, for keeping a board locked; never the
    identity `end` needs to address the server."""

    def setUp(self):
        self.d = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.p = subprocess.Popen(['sleep', '60'])
        self.addCleanup(self.p.wait)
        self.addCleanup(self.p.kill)
        self.rec = {'pid': self.p.pid, 'startTime': oe.esp_session.start_time(self.p.pid),
                    'argv': ['openocd', '-l', 'x'],
                    'ports': [None, None, 1], 'token': 't', 'log': str(self.d / 'log'), 'closed': False,
                    'tool': 'hil_openocd_esp', 'init': 'ok', 'submitted': 1}

    def write(self, rec):
        path = self.d / 'receipt.json'
        path.write_text(json.dumps(rec))
        return str(path)

    def test_closed_receipts(self):
        self.assertEqual(oe.session_state({**self.rec, 'closed': True, 'cleanup': 'done'}), 'ended')
        for cleanup in ('unknown', 'pending', None):
            self.assertEqual(oe.session_state(self.write({**self.rec, 'closed': True, 'cleanup': cleanup})),
                             'unresolved')

    def test_a_live_pid_with_its_start_time_runs_whatever_its_argv(self):
        self.assertEqual(oe.session_state(self.rec), 'running')
        self.assertEqual(oe.session_state(self.write(self.rec)), 'running')
        self.assertEqual(oe.session_state({**self.rec, 'startTime': int(self.rec['startTime'])}), 'running')
        # liveness says running, yet the process is not the server the receipt names: end must not address it
        self.assertFalse(oe.esp_session.same_process(self.rec))
        rc, result = oe.end_session(self.write(self.rec), timeout=2)
        self.assertEqual((rc, result['outcome']), (1, 'refused'))
        self.assertIn('not the openocd this receipt names', result['error'])
        self.assertIsNone(self.p.poll(), 'never signalled')

    def test_a_reused_pid_or_a_gone_process_is_unresolved(self):
        self.assertEqual(oe.session_state({**self.rec, 'startTime': str(int(self.rec['startTime']) + 1)}),
                         'unresolved')
        self.p.kill()
        self.p.wait()
        self.assertEqual(oe.session_state(self.rec), 'unresolved')

    def test_an_unreadable_proc_entry_is_not_ruled_out(self):
        real = open

        def guarded(path, *a, **kw):
            if str(path) == f'/proc/{self.p.pid}/stat':
                raise PermissionError(13, 'Permission denied', str(path))
            return real(path, *a, **kw)
        with mock.patch.object(oe.receipt_state, 'open', guarded, create=True):
            self.assertEqual(oe.session_state(self.rec), 'running')

    def test_a_comm_cut_mid_character_is_still_running(self):
        stat = cut_comm_stat(self.p.pid, start=self.rec['startTime'])
        with mock.patch.object(oe.receipt_state, 'open', proc_open({f'/proc/{self.p.pid}/stat': stat}), create=True):
            self.assertEqual(oe.session_state(self.rec), 'running')

    def test_a_receipt_that_is_not_well_formed_is_unreadable(self):
        bad = self.d / 'bad.json'
        bad.write_text('{')
        for receipt in (str(self.d / 'none.json'), str(bad), None, {**self.rec, 'pid': 'x'},
                        {**self.rec, 'pid': True}, {**self.rec, 'pid': 0}, {**self.rec, 'closed': 'no'},
                        {**self.rec, 'startTime': None}, {k: v for k, v in self.rec.items() if k != 'pid'}, []):
            with self.subTest(receipt=receipt):
                self.assertEqual(oe.session_state(receipt), 'unreadable')

    def test_a_receipt_this_user_may_not_read_is_told_from_a_missing_one(self):
        with mock.patch.object(oe.receipt_state, 'open', side_effect=PermissionError(13, 'Permission denied'), create=True):
            self.assertEqual(oe.session_observation(str(self.d / 'r.json')), ('unreadable', True))
        self.assertEqual(oe.session_observation(str(self.d / 'none.json')), ('unreadable', False))
        self.assertEqual(oe.session_observation({**self.rec, 'closed': True, 'cleanup': 'done'}), ('ended', False))

    def test_the_receipt_reader_loads_alone_with_every_state(self):
        # a lock keeper loads only the reader, so none of the provider's dependencies may be needed
        self.assertIs(oe.session_state, oe.receipt_state.session_state)
        with tempfile.TemporaryDirectory() as td:
            shutil.copy2(SCRIPTS / 'hil_openocd_esp_receipt.py', td)
            gone = subprocess.Popen(['true'])
            gone.wait()
            cases = [({**self.rec, 'closed': True, 'cleanup': 'done'}, 'ended'),
                     ({**self.rec, 'closed': True, 'cleanup': 'pending'}, 'unresolved'),
                     (self.rec, 'running'),
                     ({**self.rec, 'startTime': str(int(self.rec['startTime']) + 1)}, 'unresolved'),
                     ({**self.rec, 'pid': gone.pid}, 'unresolved'),
                     (self.write(self.rec), 'running'),
                     (str(Path(td) / 'none.json'), 'unreadable'),
                     ({**self.rec, 'pid': True}, 'unreadable')]
            r = subprocess.run(
                [sys.executable, '-I', '-c',
                 'import importlib.util, json, sys\n'
                 'spec = importlib.util.spec_from_file_location("r", sys.argv[1])\n'
                 'mod = importlib.util.module_from_spec(spec)\n'
                 'spec.loader.exec_module(mod)\n'
                 'print(json.dumps([mod.session_state(c) for c in json.loads(sys.argv[2])]))\n'
                 'print(mod.FILES, sorted(n for n in sys.modules if n.startswith("agentrc_")))',
                 str(Path(td) / 'hil_openocd_esp_receipt.py'), json.dumps([c for c, _ in cases])],
                capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        states, loaded = r.stdout.splitlines()
        self.assertEqual(json.loads(states), [want for _, want in cases])
        self.assertEqual(loaded, '() []')


class UsjTtyNode(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus(self)
        self.dev = Path(self.enterContext(tempfile.TemporaryDirectory()))
        p = mock.patch.object(oe, 'DEV_ROOT', str(self.dev))
        p.start()
        self.addCleanup(p.stop)

    def tty(self, busport, name, iface='1.0', node=True):
        d = self.bus.sys / f'{busport}:{iface}' / 'tty' / name
        d.mkdir(parents=True)
        if node:
            (self.dev / name).symlink_to(os.devnull)    # a character device

    def test_the_node_and_the_tty_of_the_one_usj(self):
        self.bus.add('5-3.4')
        self.bus.add('5-3.1', 'AA:BB:CC:DD:EE:FF', dev=9)
        self.tty('5-3.4', 'ttyACM3')
        self.tty('5-3.1', 'ttyACM1')
        self.assertEqual(oe.usj_node(SERIAL), '/dev/bus/usb/005/014')
        self.assertEqual(oe.usj_tty(SERIAL), str(self.dev / 'ttyACM3'))

    def test_a_missing_or_ambiguous_usj_is_refused(self):
        self.bus.add('5-3.4')
        self.bus.add('3-1', bus=3, dev=2)
        for fn in (oe.usj_tty, oe.usj_node):
            with self.subTest(fn=fn.__name__), self.assertRaisesRegex(RuntimeError, 'ambiguous'):
                fn(SERIAL)
            with self.subTest(fn=fn.__name__), self.assertRaisesRegex(RuntimeError, 'no 303a:1001'):
                fn('AA:BB:CC:DD:EE:FF')

    def test_no_tty_two_ttys_or_no_device_node_is_refused(self):
        self.bus.add('5-3.4')
        with self.assertRaisesRegex(RuntimeError, 'want one tty, found none'):
            oe.usj_tty(SERIAL)
        self.tty('5-3.4', 'ttyACM3', node=False)
        with self.assertRaisesRegex(RuntimeError, 'ttyACM3'):
            oe.usj_tty(SERIAL)
        (self.dev / 'ttyACM3').write_text('')
        with self.assertRaisesRegex(RuntimeError, 'not a character device'):
            oe.usj_tty(SERIAL)
        self.tty('5-3.4', 'ttyACM4', iface='1.2')
        with self.assertRaisesRegex(RuntimeError, r"want one tty, found \['ttyACM3', 'ttyACM4'\]"):
            oe.usj_tty(SERIAL)

    def test_a_usj_that_re_enumerates_while_its_tty_is_found_is_refused(self):
        self.bus.add('5-3.4')
        self.tty('5-3.4', 'ttyACM3')
        walks = iter([[('5-3.4', 5, 14)], [('5-3.4', 5, 14)], [('5-3.4', 5, 15)], [('5-3.4', 5, 15)]])
        with mock.patch.object(oe, '_usj_walk', lambda serial: next(walks)), \
                self.assertRaisesRegex(RuntimeError, 're-enumerated while its tty was resolved'):
            oe.usj_tty(SERIAL)



class FtdiTty(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus(self)
        self.dev = Path(self.enterContext(tempfile.TemporaryDirectory()))
        p = mock.patch.object(oe, 'DEV_ROOT', str(self.dev))
        p.start()
        self.addCleanup(p.stop)

    def tty(self, busport, name, iface, node=True):
        d = self.bus.sys / f'{busport}:{iface}' / name     # usb-serial puts ttyUSB<N> right under the interface
        d.mkdir(parents=True)
        if node:
            (self.dev / name).symlink_to(os.devnull)

    def test_the_tty_of_the_named_interface_by_serial(self):
        self.bus.add('5-4.3', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=52)
        self.bus.add('5-4.4', 'OTHER', vid_pid=FTDI_VID_PID, dev=53)
        for busport, base in (('5-4.3', 0), ('5-4.4', 2)):
            self.tty(busport, f'ttyUSB{base}', '1.0')
            self.tty(busport, f'ttyUSB{base + 1}', '1.1')
        self.assertEqual(oe.ftdi_tty(FTDI_SERIAL, 1), str(self.dev / 'ttyUSB1'))
        self.assertEqual(oe.ftdi_tty(FTDI_SERIAL, 0), str(self.dev / 'ttyUSB0'))
        self.assertEqual(oe.ftdi_tty('OTHER', 1), str(self.dev / 'ttyUSB3'))

    def test_a_bad_interface_no_tty_or_no_device_node_is_refused(self):
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=53)
        for ifnum in (None, '1', '*', -1, True):
            with self.subTest(ifnum=ifnum), self.assertRaisesRegex(RuntimeError, 'want an interface number'):
                oe.ftdi_tty(FTDI_SERIAL, ifnum)
        with self.assertRaisesRegex(RuntimeError, 'want one tty, found none'):
            oe.ftdi_tty(FTDI_SERIAL, 1)
        self.tty('5-4.4', 'ttyUSB3', '1.1', node=False)
        with self.assertRaisesRegex(RuntimeError, 'ttyUSB3'):
            oe.ftdi_tty(FTDI_SERIAL, 1)

    def test_an_adapter_that_re_enumerates_while_its_tty_is_resolved_is_refused(self):
        self.bus.add('5-4.4', FTDI_SERIAL, vid_pid=FTDI_VID_PID, dev=53)
        self.tty('5-4.4', 'ttyUSB3', '1.1')
        with mock.patch.object(oe, '_ftdi', side_effect=[('5-4.4', 5, 53), ('5-4.4', 5, 54)]), \
                self.assertRaisesRegex(RuntimeError, 're-enumerated while its tty was resolved'):
            oe.ftdi_tty(FTDI_SERIAL, 1)

OFF = {'flashEncryption': 'off', 'secureBoot': 'off'}


def sec(flags=0, count=0, rom=None, efuse=None, **kw):
    return {'op': 'security', 'flags': flags, 'flashCryptCnt': count, 'rom': dict(rom or OFF),
            'efuse': dict(efuse or OFF), **kw}


class SecurityEvidence(unittest.TestCase):
    """The one reader: evidence only, refused when unknown or contradictory; admit_security
    alone decides that a flash may follow."""

    def test_off_from_every_source_is_admitted(self):
        for chip in ('esp32p4', 'esp32s3'):
            ev = oe.security_evidence(sec(flags=0x40), chip=chip, source='esptool 5.3.1 on /dev/ttyACM3')
            self.assertEqual({k: ev[k] for k in OFF}, OFF)
            self.assertIn('GET_SECURITY_INFO flags 0x00000040, SPI_BOOT_CRYPT_CNT 0x0', ev['source'])
            self.assertEqual(oe.admit_security(ev), ev)

    def test_enabled_evidence_is_returned_and_programming_refused(self):
        on = {'flashEncryption': 'on', 'secureBoot': 'off'}
        for count in (1, 7, 4):
            ev = oe.security_evidence(sec(count=count, rom=on, efuse=on), chip='esp32p4', source='s')
            self.assertEqual(ev['flashEncryption'], 'on')
            with self.assertRaisesRegex(ValueError, 'programming is refused'):
                oe.admit_security(ev)
        sb = {'flashEncryption': 'off', 'secureBoot': 'on'}
        ev = oe.security_evidence(sec(flags=1, rom=sb, efuse=sb), chip='esp32s3', source='s')
        self.assertEqual(ev['secureBoot'], 'on')
        with self.assertRaisesRegex(ValueError, 'programming is refused'):
            oe.admit_security(ev)

    def test_contradictory_evidence_is_refused(self):
        on = {'flashEncryption': 'on', 'secureBoot': 'off'}
        for result in (sec(count=1), sec(count=1, rom=on), sec(count=1, efuse=on), sec(efuse=on), sec(rom=on),
                       sec(flags=1), sec(flags=1, rom={'flashEncryption': 'off', 'secureBoot': 'on'}),
                       sec(count=3, rom=on, efuse=on), sec(count=3), sec(count=5, rom=on, efuse=on), sec(count=6)):
            with self.subTest(result=result), self.assertRaisesRegex(ValueError, 'contradictory|disagree'):
                oe.security_evidence(result, chip='esp32p4', source='s')

    def test_unknown_evidence_is_refused(self):
        for chip in ('esp32s31', 'esp32', 'esp32c3', ''):
            with self.subTest(chip=chip), self.assertRaisesRegex(ValueError, 'no checked eFuse layout'):
                oe.security_evidence(sec(), chip=chip, source='s')
        for result in (None, {}, [], sec(op='md5'), sec(flags='0'), sec(flags=True), sec(flags=-1), sec(flags=1 << 32),
                       sec(count=8), sec(count=None), {**sec(), 'rom': None}, {**sec(), 'efuse': {'secureBoot': 'off'}},
                       {**sec(), 'rom': {**OFF, 'extra': 'off'}}, {k: v for k, v in sec().items() if k != 'efuse'},
                       sec(rom={'flashEncryption': 'unknown', 'secureBoot': 'off'})):
            with self.subTest(result=result), self.assertRaises(ValueError):
                oe.security_evidence(result, chip='esp32p4', source='s')
        with self.assertRaisesRegex(ValueError, 'source'):
            oe.security_evidence(sec(), chip='esp32p4', source=' ')


class ReadSecurity(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.locks = fresh_locks(self)
        for target, value in (('usj_tty', lambda serial: '/dev/ttyACM3'),):
            p = mock.patch.object(oe, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(oe.hil_flash, 'tool_python', lambda tool: f'/py-of-{tool}')
        p.start()
        self.addCleanup(p.stop)

    def read(self, stdout, rc=0, chip='esp32p4', cleanup='done', **kw):
        seen = []

        def run(argv, **k):
            seen.append((argv, k, json.loads(Path(argv[-1]).read_text())))
            r = subprocess.CompletedProcess(argv, rc, stdout, None)
            r.cleanup = cleanup
            return r
        self.locks = fresh_locks(self)     # a read that latched refuses only its own test's next read
        try:
            return oe.read_security(SERIAL, chip=chip, workdir=str(self.work), timeout=30, retains_lock=True,
                                    esptool='esptool-5.3.1', run=run, **kw), seen
        finally:
            self.assertEqual(list(self.work.iterdir()), [])

    def line(self, result, ok=True):
        return 'Connecting...\n' + json.dumps({'ok': ok, 'esptool': '5.3.1', 'results': [result], 'error': 'E'}) + '\n'

    def test_one_session_child_reads_and_hard_resets(self):
        op, seen = self.read(self.line(sec()))
        (argv, kw, ops), = seen
        self.assertEqual(argv[:-1], ['/py-of-esptool-5.3.1', '-B', oe.ESPTOOL_SESSION, '--port', '/dev/ttyACM3',
                                     '--chip', 'esp32p4', '--baud', '921600', '--after', 'hard-reset'])
        self.assertEqual((kw, ops), ({'env': {'NO_COLOR': '1'}, 'timeout': 30}, [{'op': 'security'}]))
        self.assertEqual({k: op.security[k] for k in OFF}, OFF)
        self.assertIn(f'esptool 5.3.1 on /dev/ttyACM3, USJ {SERIAL}', op.security['source'])
        self.assertEqual(oe.admit_security(op.security), op.security)
        self.assertEqual(op.serial, SERIAL)

    def test_a_failed_child_or_unusable_evidence_raises_with_the_operation(self):
        on = {'flashEncryption': 'on', 'secureBoot': 'off'}
        for stdout, rc, exc in ((self.line(sec()), 1, RuntimeError), (self.line(sec(), ok=False), 0, RuntimeError),
                                ('no json\n', 0, RuntimeError), ('', 124, RuntimeError),
                                (self.line(sec(count=1)), 0, ValueError), (self.line(sec(efuse=on)), 0, ValueError),
                                (self.line(None), 0, ValueError)):
            with self.subTest(stdout=stdout, rc=rc), self.assertRaises(exc) as cm:
                self.read(stdout, rc=rc)
            self.assertEqual(cm.exception.operation.returncode, rc)

    def test_every_malformed_result_carries_its_operation(self):
        receipt = {'token': 'r1', 'lock': '/state/hil_op_r1.lock'}

        def tracked_run(stdout, cleanup):
            def run(argv, **kw):
                r = subprocess.CompletedProcess(argv, 0, stdout, None)
                r.cleanup, r.receipt = cleanup, receipt
                return r
            return run
        for cleanup in ('done', 'pending'):     # done: the parse refuses; pending: the cleanup gate first
            for out in ({'ok': True, 'results': {'unexpected': 1}}, {'ok': True, 'results': 7},
                        {'ok': True, 'results': []}, {'ok': True}, {'ok': True, 'results': [7]},
                        {'ok': True, 'results': [None]}, {'ok': True, 'results': [{'op': 'security'}]}, [1, 2], 'ok'):
                fresh_locks(self)
                with self.subTest(cleanup=cleanup, out=out), self.assertRaises((RuntimeError, ValueError)) as cm:
                    oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True,
                                     run=tracked_run(json.dumps(out) + '\n', cleanup))
                op = cm.exception.operation
                self.assertEqual(op.cleanup, cleanup)
                if cleanup == 'done':
                    self.assertNotIn('not proven ended', str(cm.exception))
                else:
                    self.assertEqual(op.receipts, (receipt,))
        self.assertEqual(list(self.work.iterdir()), [])

    def test_no_evidence_until_the_child_is_proven_ended(self):
        """agentrc#213: a usable result line from a child not proven ended is no evidence."""
        for cleanup in ('pending', 'unknown', None):
            with self.subTest(cleanup=cleanup), self.assertRaisesRegex(RuntimeError, 'not proven ended') as cm:
                self.read(self.line(sec()), cleanup=cleanup)
            op = cm.exception.operation
            self.assertEqual(op.cleanup, cleanup if cleanup in ('pending', 'unknown') else 'unknown')
            self.assertFalse(hasattr(op, 'security'))

    def test_by_default_the_child_runs_tracked_with_its_state_in_the_workdir(self):
        seen = []

        def tracked(cmd, cwd=None, **kw):
            seen.append(kw)
            r = subprocess.CompletedProcess(cmd, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'done', None
            return r
        with mock.patch.object(oe.hil_process, 'run_tracked', tracked):
            op = oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True)
        (kw,) = seen
        state = self.work / oe.SECURITY_STATE
        self.assertEqual((kw['settle'], kw['state_dir'], kw['timeout']), (oe.SECURITY_SETTLE, str(state), 30))
        self.assertEqual(oe.hil_process.trusted_dir(str(state)), str(state))
        self.assertEqual({k: op.security[k] for k in OFF}, OFF)
        state.rmdir()       # for the workdir check of the other tests' read()

    def test_a_tracked_child_that_raises_carries_its_receipt(self):
        receipt = {'token': 't', 'lock': '/s/hil_op_t.lock'}

        def tracked(cmd, cwd=None, **kw):
            e = KeyboardInterrupt()
            e.cleanup, e.receipt = 'pending', receipt
            raise e
        with mock.patch.object(oe.hil_process, 'run_tracked', tracked), self.assertRaises(KeyboardInterrupt) as cm:
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True)
        op = cm.exception.operation
        self.assertEqual((op.cleanup, op.receipts), ('pending', (receipt,)))
        (self.work / oe.SECURITY_STATE).rmdir()

    def test_an_interrupt_after_the_child_is_held_until_what_it_left_is_listed(self):
        """agentrc#214: a SIGINT landing between the child's end and its latch (here inside the latch,
        and so before the work dir is removed) is delivered only once the receipt is listed."""
        receipt = {'token': 'r1', 'lock': '/state/hil_op_r1.lock'}
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = oe.latch

        def latch(*a):
            signal.raise_signal(signal.SIGINT)
            return real(*a)

        def run(argv, **kw):
            r = subprocess.CompletedProcess(argv, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'pending', receipt
            return r
        with mock.patch.object(oe, 'latch', latch), self.assertRaises(KeyboardInterrupt) as cm:
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True, run=run)
        self.assertEqual(cm.exception.operation.receipts, (receipt,))
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': receipt}])
        self.assertEqual(list(self.work.iterdir()), [])

    def test_a_child_the_record_cannot_list_carries_its_operation_and_refuses_until_listed(self):
        receipt = {'token': 'r1', 'lock': '/state/hil_op_r1.lock'}

        def run(argv, **kw):
            r = subprocess.CompletedProcess(argv, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'pending', receipt
            return r
        for failure in (OSError(errno.ENOSPC, 'No space left on device'),
                        oe.hil_lock.PendingRefused('unreadable: kept as it is')):
            fresh_locks(self)
            with self.subTest(failure=failure):
                with mock.patch.object(oe.hil_lock.PendingSessions, 'add', side_effect=failure), \
                        self.assertRaises(type(failure)) as cm:
                    oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True,
                                     run=run)
                self.assertEqual(cm.exception.operation.receipts, (receipt,))
                with mock.patch.object(oe.hil_lock.PendingSessions, 'add', side_effect=failure), \
                        self.assertRaisesRegex(RuntimeError, 'could not list'):
                    oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True,
                                     run=run)
                self.assertIn('not proven ended', oe.pending_refusal(SERIAL))
                self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': receipt}])
        self.assertEqual(list(self.work.iterdir()), [])

    def test_an_interrupt_as_the_child_returns_is_listed_with_its_receipt(self):
        """agentrc#214: the earlier window, a SIGINT as the runner's result becomes the attempt."""
        receipt = {'token': 'r1', 'lock': '/state/hil_op_r1.lock'}
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = oe.hil_flash._record

        def record(*a):
            signal.raise_signal(signal.SIGINT)
            return real(*a)

        def run(argv, **kw):
            r = subprocess.CompletedProcess(argv, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'pending', receipt
            return r
        with mock.patch.object(oe.hil_flash, '_record', record), self.assertRaises(KeyboardInterrupt) as cm:
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True, run=run)
        self.assertEqual(cm.exception.operation.receipts, (receipt,))
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': receipt}])
        self.assertEqual(list(self.work.iterdir()), [])

    def test_an_interrupt_after_the_operation_is_built_is_listed_from_its_attempts(self):
        receipt = {'token': 'r1', 'lock': '/state/hil_op_r1.lock'}
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = oe.hil_flash._once

        def once(*a, **k):
            op = real(*a, **k)
            signal.raise_signal(signal.SIGINT)      # past _attempt's hold, before _held_run's
            return op

        def run(argv, **kw):
            r = subprocess.CompletedProcess(argv, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'pending', receipt
            return r
        with mock.patch.object(oe.hil_flash, '_once', once), self.assertRaises(KeyboardInterrupt) as cm:
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True, run=run)
        self.assertEqual(cm.exception.operation.receipts, (receipt,))
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': receipt}])

    def test_an_interrupt_during_the_childs_run_reaches_it(self):
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        seen = []

        def run(argv, **kw):
            try:
                signal.raise_signal(signal.SIGINT)
            except KeyboardInterrupt:
                seen.append('interrupted')
                raise
            seen.append('not interrupted')
        with self.assertRaises(KeyboardInterrupt):
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True, run=run)
        self.assertEqual(seen, ['interrupted'])
        self.assertEqual(signal.getsignal(signal.SIGINT), signal.default_int_handler, 'the hold is released')

    def test_the_default_runs_state_dir_is_listed_before_the_child_starts(self):
        """ci.lan P4: a SIGKILL during a read left nothing listed. The state dir is listed first, and
        refuses while recheck_dir finds an operation there open."""
        seen = []

        def tracked(cmd, cwd=None, **kw):
            seen.append(oe.pending(SERIAL).read())
            r = subprocess.CompletedProcess(cmd, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'done', None
            return r
        with mock.patch.object(oe.hil_process, 'run_tracked', tracked):
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True)
        state = str(self.work / oe.SECURITY_STATE)
        ((entry,),) = seen
        self.assertRegex(entry['receipt'].pop('aheadLock'), rf'^{re.escape(state)}/ahead_[0-9a-f]{{16}}\.lock$')
        self.assertEqual(entry, {'receipt': {'stateDir': state, 'what': 'read_security on /dev/ttyACM3'}})
        self.assertEqual(oe.pending(SERIAL).read(), [], 'a read that ended clears it')
        left = {'token': 't', 'supervisor': {}, 'lock': f'{state}/hil_op_t.lock', 'record': f'{state}/t.json'}
        oe.pending(SERIAL).add([{'receipt': {'stateDir': state, 'what': 'read_security on /dev/ttyACM3'}}])
        with mock.patch.object(oe.hil_process, 'recheck_dir', return_value=('pending', [left])):
            why = oe.pending_refusal(SERIAL)
            self.assertIn(f'esptool children in state dir {state}', why)
            self.assertIn('clears by itself once its recheck is done', why)
            self.assertEqual(oe.pending_entries(SERIAL)['receipts'], [left])
        self.assertEqual(oe.pending_refusal(SERIAL), '')
        (self.work / oe.SECURITY_STATE).rmdir()

    def test_a_live_owners_state_dir_entry_survives_a_status_read_before_its_child_starts(self):
        """Codex on #574: between listing the empty state dir and run_tracked's first file, an unlocked
        `pending` read found it done and cleared it, so an owner dying before its latch left the
        started child unlisted. The owner's marker lock keeps the entry until the child's receipt
        stands for it; the marker goes with the read."""
        seen = []

        def tracked(cmd, cwd=None, **kw):
            seen.append((oe.pending_main(SERIAL), oe.pending(SERIAL).read()))
            r = subprocess.CompletedProcess(cmd, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'done', None
            return r
        with mock.patch.object(oe.hil_process, 'run_tracked', tracked):
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True)
        (((rc, result), listed),) = seen
        state = str(self.work / oe.SECURITY_STATE)
        self.assertEqual((rc, result['outcome'], [s['ended'] for s in result['sessions']]), (1, 'refused', [False]))
        self.assertIn(f'esptool children in state dir {state}', result['refusal'])
        self.assertEqual([e['receipt']['stateDir'] for e in listed], [state])
        self.assertEqual(oe.pending(SERIAL).read(), [], 'a read that ended clears it')
        (self.work / oe.SECURITY_STATE).rmdir()      # the marker is gone too

    def test_a_state_dir_entry_whose_owner_died_before_its_child_or_lacks_a_marker_clears(self):
        """A run that died between listing and spawn released its marker's lock: the empty dir
        reads done as before, with the marker left or gone; a receipt without the field is as before."""
        state = oe.hil_process.state_dir(str(self.work), oe.SECURITY_STATE)
        fd, marker = oe._ahead_marker(state)
        os.close(fd)        # the owner's death releases its flock
        held_fd, held = oe._ahead_marker(state)
        self.addCleanup(os.close, held_fd)
        what = 'read_security on /dev/ttyACM3'
        for receipt in ({'stateDir': state, 'what': what, 'aheadLock': marker},
                        {'stateDir': state, 'what': what, 'aheadLock': f'{state}/ahead_00ff.lock'},
                        {'stateDir': state, 'what': what}):
            with self.subTest(receipt=receipt):
                oe.pending(SERIAL).add([{'receipt': receipt}])
                self.assertTrue(oe.receipt_ended(receipt))
                self.assertEqual(oe.pending_main(SERIAL)[0], 0)
                self.assertEqual(oe.pending(SERIAL).read(), [])
        self.assertFalse(oe.receipt_ended({'stateDir': state, 'what': what, 'aheadLock': held}))
        os.unlink(marker)
        os.unlink(held)
        os.rmdir(state)

    def test_a_marker_that_is_not_a_regular_ahead_file_in_its_state_dir_keeps_refusing_without_hanging(self):
        """The record is anyone's to write: a FIFO, a link, a path outside the state dir, another name,
        a NUL or a non-str reads not ended, and the probe neither blocks on the FIFO nor raises."""
        state = oe.hil_process.state_dir(str(self.work), oe.SECURITY_STATE)
        fifo, outside, link = f'{state}/ahead_ab.lock', str(self.work / 'ahead_cd.lock'), f'{state}/ahead_ef.lock'
        for f in (fifo, outside):
            os.mkfifo(f)
            self.addCleanup(os.unlink, f)
            self.addCleanup(lambda f=f: os.close(os.open(f, os.O_RDWR | os.O_NONBLOCK)))   # frees a blocked open
        fd, marker = oe._ahead_marker(state)
        os.close(fd)
        self.addCleanup(os.unlink, marker)
        os.symlink(marker, link)
        self.addCleanup(os.unlink, link)
        for lock in (fifo, outside, link, f'{state}/other.lock', f'{state}/ahead_ab\0.lock', 7, None):
            with self.subTest(lock=lock):
                seen = []
                t = threading.Thread(target=lambda: seen.append(oe.receipt_ended(
                    {'stateDir': state, 'what': 'read_security on /dev/ttyACM3', 'aheadLock': lock})), daemon=True)
                t.start()
                t.join(5)
                self.assertFalse(t.is_alive(), 'the probe hung')
                self.assertEqual(seen, [False])
        self.assertTrue(oe.receipt_ended({'stateDir': state, 'what': 'x', 'aheadLock': marker}), 'released, as before')

    def test_a_marker_whose_flock_probe_fails_reads_held(self):
        """CodeRabbit on #214: an OSError other than BlockingIOError from the flock probe read released,
        so the empty dir rechecked done and the entry cleared while its owner may still run."""
        state = oe.hil_process.state_dir(str(self.work), oe.SECURITY_STATE)
        fd, marker = oe._ahead_marker(state)
        os.close(fd)
        self.addCleanup(os.rmdir, state)
        self.addCleanup(os.unlink, marker)
        receipt = {'stateDir': state, 'what': 'read_security on /dev/ttyACM3', 'aheadLock': marker}
        with mock.patch.object(oe.fcntl, 'flock', side_effect=OSError(errno.ENOLCK, 'No locks available')):
            self.assertFalse(oe.receipt_ended(receipt))
        self.assertTrue(oe.receipt_ended(receipt), 'released, as before')

    def test_a_live_owners_empty_state_dir_entry_is_unrecheckable_cleanup_evidence(self):
        """CodeRabbit on #214: a held marker over a dir with no child file yet gave pending_entries
        nothing, the same as an idle board; the entry itself is listed instead."""
        state = oe.hil_process.state_dir(str(self.work), oe.SECURITY_STATE)
        fd, marker = oe._ahead_marker(state)
        self.addCleanup(os.rmdir, state)
        self.addCleanup(os.unlink, marker)
        self.addCleanup(os.close, fd)
        receipt = {'stateDir': state, 'what': 'read_security on /dev/ttyACM3', 'aheadLock': marker}
        oe.pending(SERIAL).add([{'receipt': receipt}])
        self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [], 'retained': [], 'unrecheckable': [receipt]})
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': receipt}], 'read, never cleared')

    def test_a_held_marker_keeps_its_receipt_beside_another_usjs_open_child(self):
        """CodeRabbit on #214: two USJs sharing a workdir, the scan found the other's child while this
        owner's marker was held and its child not started; only the other child was listed."""
        state = oe.hil_process.state_dir(str(self.work), oe.SECURITY_STATE)
        fd, marker = oe._ahead_marker(state)
        self.addCleanup(os.rmdir, state)
        self.addCleanup(os.unlink, marker)
        self.addCleanup(os.close, fd)
        receipt = {'stateDir': state, 'what': 'read_security on /dev/ttyACM3', 'aheadLock': marker}
        other = {'token': 'o', 'supervisor': {}, 'lock': f'{state}/hil_op_o.lock', 'record': f'{state}/hil_op_o.json'}
        oe.pending(SERIAL).add([{'receipt': receipt}])
        with mock.patch.object(oe.hil_process, 'recheck_dir', return_value=('pending', [other])):
            out = oe.pending_entries(SERIAL)
        self.assertIn(receipt, out['unrecheckable'])
        self.assertIn(other, out['receipts'])

    def test_an_owner_that_latches_and_releases_mid_scan_still_leaves_cleanup_evidence(self):
        """CodeRabbit on #214: the marker was sampled after the scan, so an owner that started its child,
        latched it, withdrew its entry and released the marker in between left pending_entries nothing."""
        state = oe.hil_process.state_dir(str(self.work), oe.SECURITY_STATE)
        fd, marker = oe._ahead_marker(state)
        self.addCleanup(os.rmdir, state)
        self.addCleanup(os.unlink, marker)
        receipt = {'stateDir': state, 'what': 'read_security on /dev/ttyACM3', 'aheadLock': marker}
        oe.pending(SERIAL).add([{'receipt': receipt}])
        child = {'token': 't', 'supervisor': {}, 'lock': f'{state}/hil_op_t.lock', 'record': f'{state}/hil_op_t.json'}

        def owner_finishes(*a, **kw):
            oe.pending(SERIAL).add([{'receipt': child}])
            oe.pending(SERIAL).withdraw(receipt)
            os.close(fd)
            return 'done', []

        with mock.patch.object(oe.hil_process, 'recheck_dir', side_effect=owner_finishes) as scan:
            self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [], 'retained': [], 'unrecheckable': [receipt]})
        scan.assert_called_once()
        self.assertFalse(oe._ahead_held(marker, state), 'released mid-scan')

    def test_an_empty_state_dir_entry_without_a_held_marker_is_not_unrecheckable(self):
        """Codex on #574: an empty state dir read as a live owner's whatever its marker; only a held
        one keeps the entry as cleanup evidence."""
        state = oe.hil_process.state_dir(str(self.work), oe.SECURITY_STATE)
        self.addCleanup(os.rmdir, state)
        fd, released = oe._ahead_marker(state)
        os.close(fd)
        self.addCleanup(os.unlink, released)
        what = 'read_security on /dev/ttyACM3'
        for receipt in ({'stateDir': state, 'what': what}, {'stateDir': state, 'what': what, 'aheadLock': released}):
            with self.subTest(receipt=receipt):
                fresh_locks(self)
                oe.pending(SERIAL).add([{'receipt': receipt}])
                # its child ended between receipt_ended's recheck and pending_entries' own
                with mock.patch.object(oe, 'receipt_ended', return_value=False):
                    self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [], 'retained': [], 'unrecheckable': []})
        fd, held = oe._ahead_marker(state)
        self.addCleanup(os.unlink, held)
        self.addCleanup(os.close, fd)
        receipt = {'stateDir': state, 'what': what, 'aheadLock': held}
        fresh_locks(self)
        oe.pending(SERIAL).add([{'receipt': receipt}])
        with mock.patch.object(oe, 'receipt_ended', return_value=False):
            self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [], 'retained': [], 'unrecheckable': [receipt]})

    def test_a_state_dir_the_os_cannot_take_refuses_and_lists_unrecheckable_without_raising(self):
        """CodeRabbit on #214: a listed stateDir with a NUL or a lone surrogate (JSON decodes one) made
        recheck_dir raise out of pending_refusal and pending_entries, whose contract is never to."""
        for state in ('/tmp/x\0y', '/tmp/x\ud800y'):
            receipt = {'stateDir': state, 'what': 'read_security on /dev/ttyACM3'}
            for r in (receipt, {**receipt, 'aheadLock': f'{state}/ahead_ab.lock'}):
                with self.subTest(receipt=r):
                    fresh_locks(self)
                    oe.pending(SERIAL).add([{'receipt': r}])
                    self.assertFalse(oe.receipt_ended(r))
                    self.assertIn('not proven ended', oe.pending_refusal(SERIAL))
                    self.assertEqual(oe.pending_entries(SERIAL), {'receipts': [], 'retained': [], 'unrecheckable': [r]})
                    self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': r}])

    def test_a_marker_is_0644_whatever_the_umask(self):
        state = oe.hil_process.state_dir(str(self.work), oe.SECURITY_STATE)
        old = os.umask(0o077)
        try:
            fd, marker = oe._ahead_marker(state)
        finally:
            os.umask(old)
        os.close(fd)
        self.addCleanup(os.unlink, marker)
        self.assertEqual(stat.S_IMODE(os.lstat(marker).st_mode), 0o644)

    def test_a_pending_read_lists_its_receipt_alone_and_checks_the_dir_without_tidying(self):
        """Codex on tinyuf2: checking the trackedDir tidied the done files its own listed receipt
        rechecks from, which then read unknown for good. Once the child's receipt is listed the dir
        entry is withdrawn, and a dir check keeps every file."""
        state = str(self.work / oe.SECURITY_STATE)
        receipt = {'token': 't', 'supervisor': {}, 'lock': f'{state}/hil_op_t.lock', 'record': f'{state}/t.json'}

        def tracked(cmd, cwd=None, **kw):
            r = subprocess.CompletedProcess(cmd, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'pending', receipt
            return r
        with mock.patch.object(oe.hil_process, 'run_tracked', tracked), self.assertRaisesRegex(RuntimeError,
                                                                                               'not proven ended'):
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': receipt}])
        seen = []

        def recheck_dir(path, keep=()):
            seen.append(('any-token' in keep, path))
            return 'done', []
        with mock.patch.object(oe.hil_process, 'recheck_dir', recheck_dir):
            self.assertTrue(oe.receipt_ended({'stateDir': state}))
            oe.pending_entries(SERIAL)
        self.assertEqual(seen, [(True, state)])
        with mock.patch.object(oe.hil_process, 'recheck', return_value='done'):
            self.assertEqual(oe.pending_refusal(SERIAL), '', 'the completed read clears')
        self.assertEqual(oe.pending(SERIAL).read(), [])
        (self.work / oe.SECURITY_STATE).rmdir()

    def test_quiet_goes_to_the_default_run(self):
        seen = []

        def tracked(cmd, cwd=None, **kw):
            seen.append(kw.get('quiet'))
            r = subprocess.CompletedProcess(cmd, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'done', None
            return r
        with mock.patch.object(oe.hil_process, 'run_tracked', tracked):
            for quiet in (False, True):
                kw = {'quiet': True} if quiet else {}
                oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True, **kw)
        self.assertEqual(seen, [False, True])
        (self.work / oe.SECURITY_STATE).rmdir()

    def test_extra_read_ops_share_the_session_and_return_their_results(self):
        snap = [{'op': 'md5', 'addr': 0x10000, 'size': 4096}, {'op': 'read', 'addr': 0, 'size': 16, 'file': '/w/b'}]
        line = 'x\n' + json.dumps({'ok': True, 'esptool': '5.3.1', 'results': [sec(), {'md5': 'ab'}, {'size': 16}]})
        op, seen = self.read(line, ops=snap)
        (_, _, sent), = seen
        self.assertEqual(sent, [{'op': 'security'}, *snap])
        self.assertEqual(op.results, ({'md5': 'ab'}, {'size': 16}))
        with self.assertRaisesRegex(RuntimeError, '1 more'):
            self.read(self.line(sec()), ops=snap[:1])
        for bad in ([{'op': 'write', 'addr': 0}], [{'op': 'security'}], ['md5']):
            with self.subTest(ops=bad), self.assertRaisesRegex(ValueError, 'only esptool_session read and md5'):
                self.read(self.line(sec()), ops=bad)

    def test_reap_grace_and_verbose_reach_the_default_runner(self):
        seen = []

        def tracked(cmd, cwd=None, **kw):
            seen.append(kw)
            r = subprocess.CompletedProcess(cmd, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'done', None
            return r
        with mock.patch.object(oe.hil_process, 'run_tracked', tracked):
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True,
                             reap_grace=7.5, verbose=True)
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True)
        self.assertEqual((seen[0]['reap_grace'], seen[0]['verbose']), (7.5, True))
        self.assertNotIn('reap_grace', seen[1])
        self.assertIs(seen[1]['verbose'], False)
        (self.work / oe.SECURITY_STATE).rmdir()

    def test_a_child_left_not_proven_ended_refuses_every_later_access_until_it_ends(self):
        """agentrc#214: the serial's pending record, not a consumer's dict, refuses the next session."""
        receipt = {'token': 'r1', 'supervisor': {'pid': 9}, 'lock': '/s/hil_op_r1.lock', 'record': '/s/hil_op_r1.json'}

        def run(argv, **kw):
            r = subprocess.CompletedProcess(argv, 0, self.line(sec()), None)
            r.cleanup, r.receipt = 'pending', receipt
            return r
        with self.assertRaisesRegex(RuntimeError, 'not proven ended'):
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True, run=run)
        self.assertEqual(oe.pending(SERIAL).read(), [{'receipt': receipt}])
        touched = mock.patch.object(oe, 'usj_tty', side_effect=AssertionError('touched'))
        with mock.patch.object(oe.hil_process, 'recheck', return_value='pending'), touched, \
                self.assertRaisesRegex(RuntimeError, 'esptool child, record /s/hil_op_r1.json'):
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True, run=run)
        with mock.patch.object(oe.hil_process, 'recheck', return_value='done'):
            self.assertEqual(oe.pending_refusal(SERIAL), '')
        self.assertEqual(oe.pending(SERIAL).read(), [])

    def test_an_operation_that_left_no_receipt_refuses_until_a_reviewed_recovery(self):
        def run(argv, **kw):
            r = subprocess.CompletedProcess(argv, 0, self.line(sec()), None)
            r.cleanup = 'unknown'
            return r
        with self.assertRaisesRegex(RuntimeError, 'not proven ended'):
            oe.read_security(SERIAL, chip='esp32p4', workdir=str(self.work), timeout=30, retains_lock=True, run=run)
        self.assertIn('left no receipt', oe.pending_refusal(SERIAL))
        oe.pending(SERIAL).clear(lambda e: False, note='reviewed: board power-cycled')
        self.assertEqual(oe.pending_refusal(SERIAL), '')

    def test_an_unreadable_record_refuses(self):
        Path(oe.pending(SERIAL).path).write_text('{not json')
        self.assertIn('unreadable', oe.pending_refusal(SERIAL))

    def test_an_unchecked_chip_is_refused_before_any_access(self):
        with mock.patch.object(oe, 'usj_tty', side_effect=AssertionError('touched')), \
                self.assertRaisesRegex(ValueError, 'no checked eFuse layout'):
            self.read(self.line(sec()), chip='esp32s31')


FAKE_ESPTOOL = r'''#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ['FAKE_ESPTOOL_LOG'], 'a') as f:
    f.write(json.dumps({'argv': args, 'cwd': os.getcwd(), 'NO_COLOR': os.environ.get('NO_COLOR')}) + '\n')
if os.environ.get('FAKE_ESPTOOL_RC'):
    sys.exit(int(os.environ['FAKE_ESPTOOL_RC']))
out = args[args.index('-o') + 1]
rest = [a for a in args[args.index('-o') + 2:] if not a.startswith('--')]
image = bytearray()
for off, name in zip(rest[::2], rest[1::2]):
    data = bytearray(open(name, 'rb').read())
    if os.environ.get('FAKE_REWRITE') == off:
        data[3] ^= 0xFF       # the header byte write_flash would set from --flash-size/--flash-freq
    image += b'\xff' * (int(off, 0) - len(image))
    image[int(off, 0):] = data
open(out, 'wb').write(image)
'''


class SegmentsFromFlashArgs(unittest.TestCase):
    """The merge-bin no-rewrite guard: esptool's own merge of the build's flash_args must leave
    every file's bytes unchanged, since openocd writes them as they are."""
    FLASH_ARGS = '--flash_mode dio --flash_freq 80m --flash_size 4MB\n0x2000 bootloader/bootloader.bin\n' \
                 '0x8000 partition_table/partition-table.bin\n0x10000 app.bin\n'

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.build, self.log = root / 'build', root / 'esptool.jsonl'
        for rel, data in (('bootloader/bootloader.bin', b'\xe9\x03\x02\x20' + b'\x01' * 60),
                          ('partition_table/partition-table.bin', b'\xaa\x50' * 16), ('app.bin', b'\xe9\x05' * 300)):
            (self.build / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.build / rel).write_bytes(data)
        (self.build / 'flash_args').write_text(self.FLASH_ARGS)
        (self.build / 'config.env').write_text(json.dumps({'IDF_TARGET': 'esp32p4'}))
        self.esptool = root / 'fake esptool'
        self.esptool.write_text(FAKE_ESPTOOL.replace('{python}', sys.executable))
        self.esptool.chmod(0o755)
        env = mock.patch.dict(os.environ, {'FAKE_ESPTOOL_LOG': str(self.log)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop('FAKE_REWRITE', None)
        os.environ.pop('FAKE_ESPTOOL_RC', None)

    def segments(self, chip='esp32p4', **kw):
        return oe.segments_from_flash_args(str(self.build), chip, timeout=30, esptool=str(self.esptool), **kw)

    def calls(self):
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def test_the_build_s_segments_in_order_with_their_hashes(self):
        segs = self.segments()
        files = ['bootloader/bootloader.bin', 'partition_table/partition-table.bin', 'app.bin']
        self.assertEqual([(s['offset'], s['file'], s['size'], s['sha256']) for s in segs],
                         [(o, str(self.build / f), (self.build / f).stat().st_size,
                           hashlib.sha256((self.build / f).read_bytes()).hexdigest())
                          for o, f in zip((0x2000, 0x8000, 0x10000), files)])
        (call,) = self.calls()
        self.assertEqual(call['argv'][:4], ['--chip', 'esp32p4', 'merge-bin', '-o'])
        self.assertEqual(call['argv'][5:], ['--flash_mode=dio', '--flash_freq=80m', '--flash_size=4MB',
                                            '0x2000', str(self.build / files[0]), '0x8000', str(self.build / files[1]),
                                            '0x10000', str(self.build / files[2])])
        self.assertEqual((call['cwd'], call['NO_COLOR']), (str(self.build), '1'))
        self.assertEqual(len(oe.admit_segments(segs)), 3)

    def test_a_header_esptool_would_rewrite_is_refused(self):
        for off in ('0x2000', '0x10000'):
            with self.subTest(off=off), mock.patch.dict(os.environ, {'FAKE_REWRITE': off}), \
                    self.assertRaisesRegex(ValueError, f'esptool would rewrite .* at {off}'):
                self.segments()

    def test_a_file_changed_after_the_guard_is_not_admitted(self):
        segs = self.segments()
        (self.build / 'app.bin').write_bytes(b'\xe9\x06' * 300)
        with self.assertRaisesRegex(ValueError, 'sha256'):
            oe.admit_segments(segs)

    def test_a_failed_merge_is_refused_with_its_operation(self):
        with mock.patch.dict(os.environ, {'FAKE_ESPTOOL_RC': '2'}), \
                self.assertRaisesRegex(RuntimeError, 'merge-bin exited 2') as cm:
            self.segments()
        self.assertEqual(cm.exception.operation.returncode, 2)

    def test_inputs_are_refused_before_esptool_runs(self):
        for flash_args, chip, why in (
                ('--encrypt 0x10000 app.bin', 'esp32p4', 'not one openocd_esp applies'),
                ('--flash_mode', 'esp32p4', 'has no value'), ('--flash_mode dio', 'esp32p4', 'pairs'),
                ('0x10000 app.bin 0x20000', 'esp32p4', 'pairs'), ('zero app.bin', 'esp32p4', 'zero'),
                ('0x10000 gone.bin', 'esp32p4', 'gone.bin'), ('0x10000 "app.bin', 'esp32p4', 'quotation'),
                (self.FLASH_ARGS, 'esp32s3', "built for 'esp32p4', not 'esp32s3'")):
            with self.subTest(flash_args=flash_args, chip=chip), self.assertRaisesRegex(ValueError, why):
                self.segments(chip=chip, flash_args=flash_args)
        (self.build / 'config.env').unlink()
        with self.assertRaisesRegex(ValueError, 'config.env'):
            self.segments()
        self.assertEqual(self.calls(), [])

    def test_a_build_without_config_env_is_taken_only_when_the_caller_says_so(self):
        (self.build / 'config.env').unlink()
        with self.assertRaisesRegex(ValueError, 'config.env'):
            self.segments()
        self.assertEqual(len(self.segments(config_env=False)), 3)
        (self.build / 'config.env').write_text(json.dumps({'IDF_TARGET': 'esp32s3'}))
        with self.assertRaisesRegex(ValueError, "built for 'esp32s3', not 'esp32p4'"):
            self.segments()
        self.assertEqual(len(self.segments(config_env=False)), 3)   # the caller's binding, not the file's

    def test_the_callers_checked_text_is_used_not_the_file(self):
        (self.build / 'flash_args').write_text('--encrypt 0x10000 app.bin\n')
        segs = self.segments(flash_args='0x10000 app.bin')
        self.assertEqual([s['offset'] for s in segs], [0x10000])

    def test_names_with_spaces_and_metacharacters_stay_literal(self):
        odd = 'app $(touch PWNED);*.bin'
        (self.build / odd).write_bytes(b'\x01' * 8)
        segs = self.segments(flash_args=f"0x10000 '{odd}'")
        self.assertEqual(segs[0]['file'], str(self.build / odd))
        self.assertNotIn('PWNED', os.listdir(self.build))



class FlashArgsTokens(unittest.TestCase):
    """hil_flash.esptool_input_problem and segments_from_flash_args read flash_args alike: each
    input's verdict from both, and what an accepted one pairs with which offset, exactly."""
    PAIRS = 'flash_args: want "<offset> <file>" pairs after the options'
    CASES = (   # flash_args, esptool_input_problem, segments_from_flash_args ((offset, file) pairs, merge-bin args)
        ('0x0 boot.bin 0x10000 app.bin', '',
         ([(0, 'boot.bin'), (0x10000, 'app.bin')], ['0x0', 'boot.bin', '0x10000', 'app.bin'])),
        ('--flash_mode dio --flash_freq 80m --flash_size 4MB 0x0 boot.bin', '',
         ([(0, 'boot.bin')], ['--flash_mode=dio', '--flash_freq=80m', '--flash_size=4MB', '0x0', 'boot.bin'])),
        ('--flash-mode=dio --flash_freq=80m 0x0 boot.bin', '',
         ([(0, 'boot.bin')], ['--flash-mode=dio', '--flash_freq=80m', '0x0', 'boot.bin'])),
        ("--flash_mode 'dio' 0x10000 'odd name.bin'", '',
         ([(0x10000, 'odd name.bin')], ['--flash_mode=dio', '0x10000', 'odd name.bin'])),
        ('--flash_mode dio\n0x0 boot.bin\n0x10000 app.bin\n', '',
         ([(0, 'boot.bin'), (0x10000, 'app.bin')], ['--flash_mode=dio', '0x0', 'boot.bin', '0x10000', 'app.bin'])),
        ('0x10000 "app.bin', "flash_args: ValueError('No closing quotation')", 'No closing quotation'),
        ('--flash_mode', PAIRS, 'flash_args option --flash_mode has no value'),
        ('--flash_mode dio', PAIRS, f'{{build}} {PAIRS}'),
        ('0x10000 app.bin 0x20000', PAIRS, f'{{build}} {PAIRS}'),
        ('', PAIRS, f'{{build}} {PAIRS}'),
        ('zero app.bin', "flash_args: offset 'zero'",
         "{build} flash_args zero app.bin: invalid literal for int() with base 0: 'zero'"),
        ('0x10000 gone.bin', 'flash_args names gone.bin, which is missing from {build}',
         "{build} flash_args 0x10000 gone.bin: [Errno 2] No such file or directory: '{build}/gone.bin'"),
        ('--encrypt 0x10000 app.bin', PAIRS, 'flash_args option --encrypt is not one openocd_esp applies'),
        ('--encrypt=1 0x10000 app.bin', '', 'flash_args option --encrypt=1 is not one openocd_esp applies'),
        ('-z 0x0 boot.bin', PAIRS, 'flash_args option -z is not one openocd_esp applies'),
        ('--flash_mode --flash_freq 80m 0x0 boot.bin', PAIRS, f'{{build}} {PAIRS}'),
        ('--flash_mode dio --bad', PAIRS, 'flash_args option --bad is not one openocd_esp applies'),
        ('0x0 boot.bin --flash_mode dio', "flash_args: offset '--flash_mode'",
         "{build} flash_args --flash_mode dio: [Errno 2] No such file or directory: '{build}/dio'"),
    )

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.build, self.log = root / 'build', root / 'esptool.jsonl'
        self.build.mkdir()
        for name in ('boot.bin', 'app.bin', 'odd name.bin'):
            (self.build / name).write_bytes(b'\x01' * 8)
        (self.build / 'config.env').write_text(json.dumps({'IDF_TARGET': 'esp32p4'}))
        self.esptool = root / 'fake esptool'
        self.esptool.write_text(FAKE_ESPTOOL.replace('{python}', sys.executable))
        self.esptool.chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {'FAKE_ESPTOOL_LOG': str(self.log)}))
        os.environ.pop('FAKE_REWRITE', None)
        os.environ.pop('FAKE_ESPTOOL_RC', None)

    def segments(self, text):
        self.log.unlink(missing_ok=True)
        try:
            segs = oe.segments_from_flash_args(str(self.build), 'esp32p4', timeout=30, flash_args=text,
                                               esptool=str(self.esptool))
        except ValueError as e:
            return str(e).replace(str(self.build), '{build}')
        (call,) = [json.loads(x) for x in self.log.read_text().splitlines()]

        def rel(a):
            return os.path.relpath(a, self.build) if a.startswith(f'{self.build}/') else a
        return [(s['offset'], rel(s['file'])) for s in segs], [rel(a) for a in call['argv'][5:]]

    def test_both_callers_read_every_input_as_before(self):
        for text, problem, segments in self.CASES:
            with self.subTest(flash_args=text):
                self.assertEqual(oe.hil_flash.esptool_input_problem('esp32p4', text, str(self.build))
                                 .replace(str(self.build), '{build}'), problem)
                self.assertEqual(self.segments(text), segments)

if __name__ == '__main__':
    unittest.main()
