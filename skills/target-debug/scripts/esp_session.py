#!/usr/bin/env python3
"""One bounded openocd-esp32 session on an Espressif chip, as one JSON object plus transcripts
(the target-debug skill's espressif.md, Attach and Leave).

  esp_session.py inspect --out <new dir> <route> --rtos FreeRTOS|none --gdb <arch gdb> --elf <flashed.elf> \
                 (--anchor <console capture file> | --no-anchor <reason>) [--expr EXPR ...] [--timeout S]
  esp_session.py budget  --out <new dir> <route> --rtos FreeRTOS|none --gdb <arch gdb> --elf <flashed.elf> \
                 (--anchor <file> | --no-anchor <reason>) --at <location> [--at ...] [--timeout S]
  esp_session.py recover --out <new dir> <route> [--timeout S]
  esp_session.py leave   --receipt <dir>/receipt.json

  <route>: --board-cfg board/<chip>-builtin.cfg --adapter-serial <MAC-with-colons>
         | --board-cfg board/esp32s3-ftdi.cfg --adapter-serial <FTDI serial>
         | --interface-cfg interface/ftdi/<board>.cfg (--adapter-serial S | --usb-location L) --target-cfg target/<chip>.cfg
         [--adapter-speed kHz]

The configuration is generated in one order: the gdb, telnet and Tcl ports (free ones, picked
here, so a second openocd on the host is never the one driven), `set ESP_FLASH_SIZE 0` and
`set ESP_RTOS`, before the first -f (esp_common.cfg reads both when it is sourced; flash support
off means no flash breakpoints and no reset at the gdb attach through the memory-protection path),
then the route with its selector: after a board file, between the interface and target files.
A selector after a board file that sources an FTDI interface without a serial is untested, so
--usb-location goes with --interface-cfg only. ESP_SESSION_OPENOCD names openocd when it is not
`openocd` on PATH; its banner must name an esp32 build.

inspect: the server examines the cores (recorded from its log, then each core's state over the
Tcl port), gdb connects (which halts them; recorded from the log), reads `info threads`, a
backtrace and the caller's expressions (may-write-memory, may-write-registers, may-call-functions
and may-insert-breakpoints off), resumes and detaches. budget: gdb sets `breakpoint
always-inserted on` and inserts one `hbreak` per --at location in order, so each insertion is tried
at once; the budget is the count of distinct addresses inserted before the first refusal, or a lower
bound when none was refused. A location gdb cannot place (no such symbol) is reported unresolved,
and one at an address an earlier location already holds is reported duplicate (gdb inserts one
breakpoint per address); neither asks the hardware for a slot. A location gdb resolves to several
addresses takes a slot each and leaves no budget, as does any other gdb failure at a location (no
connection, no hardware breakpoint support): both fail the run. The firmware can hold triggers of
its own (espressif.md, "Breakpoint budgets").

Whatever gdb does, the session ends from this script over the Tcl port: every breakpoint and
watchpoint removed, each halted core resumed, each core's state read, then `shutdown`, never a
kill (a killed openocd leaves RISC-V chips in the Breakpoint boot loop: espressif.md, Leave). Each
Tcl connection must first answer the session token this script gave its openocd (`set
ESPS_SESSION`), and the commands follow on that connection, so a server that took the port
meanwhile is never driven. A shutdown that fails leaves the
server running and its receipt open: `leave --receipt` ends that server only, after checking the
process (argv and start time) and the token. Removal errors, from the end or in openocd's log,
fail the run with the `recover` hint. `recover` is the separately chosen `init; shutdown` session
(espressif.md, "After an abnormal end"), bounded by --timeout and never killed. Nothing here
resets, reflashes or kills on its own.

On Windows openocd starts in a process group and a console of its own (POSIX: a session of its own), so no Ctrl-C,
Ctrl-Break or close of this script's console reaches it, and `leave` identifies the process by its image file
and creation time (GetProcessTimes) where POSIX reads argv and start time from /proc. A bare tool name is looked up
there on PATH's absolute directories only, as .exe, never in the working directory. Unverified on a board there (#130).

--anchor names the console capture already running (console_capture.py's --out file): its
size is recorded at the start and the end, so the bytes printed during the session can be read
from it and its .times file. --no-anchor states why there is none.

Output: one JSON object on stdout; <out> keeps openocd.log, gdb.log (values), gdb.err (errors
and monitor output; budget writes both into gdb.log to keep their order) and receipt.json.

Exit: 0 done and every core running at the end; 1 done, but an expression failed or a budget
location was refused or unresolved (reported); 2 bad usage; 3 openocd, gdb or the Tcl port failed (a
budget location gdb could not ask about or resolved to several addresses included; gdb exiting
non-zero or by a signal leaves no budget), the run was interrupted, a core was left halted, removal
is unchecked or failed, or the shutdown failed.

Loaded by path by agentrc's skills/hil/scripts/hil_openocd_esp.py (and listed in hil_flash.py's FILES) and staged
by tinyusb's hil-contract hil_remote.py: a rename or CLI change needs those consumers updated. Staged without
agentrc's lib/, it keeps its own Windows helpers.
"""
import argparse
import contextlib
import functools
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import PureWindowsPath

OBSERVER = ['set pagination off', 'set confirm off', 'set width 0', 'set may-write-memory off',
            'set may-write-registers off', 'set may-call-functions off']
TCL_END = b'\x1a'
_MARK_RE = re.compile(r'^ESPS (\S+)-BEGIN *\n(.*?)^ESPS \1-END *$', re.M | re.S)
_EXAMINE_RE = re.compile(r'^.*(Examination succeed|Examined |was reset|Reset cause).*$', re.M)
_CONNECT_RE = re.compile(r"^.*(accepting 'gdb'|New GDB Connection|Target halted|Reset cause|was reset).*$", re.M)
# SIGBREAK: Ctrl-Break at a Windows console
STOP_SIGNALS = tuple(getattr(signal, n) for n in ('SIGTERM', 'SIGINT', 'SIGBREAK') if hasattr(signal, n))
# no console interrupt of ours may reach openocd (Leave): Windows delivers one to every process on the console, so a
# process group alone is not enough there
DETACHED = ({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if os.name == 'nt'
            else {'start_new_session': True})
SHUTDOWN_EXIT_WAIT = 10   # s openocd gets to exit after the Tcl shutdown


class ToolError(RuntimeError):
    pass


class Interrupted(Exception):
    pass


def free_ports(n):
    # same behaviour as rtt.py's; the session token covers a port taken between this and openocd's bind
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(('127.0.0.1', 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def _absolute(directory):
    """Has a drive and a root: '.', 'bin' or '\\bin' name a directory of the working directory or its drive."""
    path = PureWindowsPath(directory)
    return bool(path.drive and path.root)


def which(name):
    """shutil.which, but on Windows a bare name only from PATH's absolute directories, as .exe: shutil.which and
    CreateProcess try the working directory, perhaps a checkout holding an openocd.exe, first."""
    if os.name != 'nt' or os.path.dirname(name):
        return shutil.which(name)
    exe = name if name.lower().endswith('.exe') else name + '.exe'
    for d in os.environ.get('PATH', '').split(os.pathsep):
        d = d.strip('"')
        if _absolute(d) and os.path.isfile(os.path.join(d, exe)):
            return os.path.join(d, exe)
    return None


def tool(env, name):
    exe = which(os.environ.get(env) or name)
    if not exe:
        raise ToolError(f'{os.environ.get(env) or name} not found - install it or set {env}')
    return os.path.abspath(exe)    # the receipt's argv[0]: `leave` may run from another directory


def route_args(a):
    if a.board_cfg:
        r = ['-f', a.board_cfg, '-c', f'adapter serial {a.adapter_serial}']
    else:
        sel = (f'adapter serial {a.adapter_serial}' if a.adapter_serial else f'adapter usb location {a.usb_location}')
        r = ['-f', a.interface_cfg, '-c', sel, '-f', a.target_cfg]
    return r + (['-c', f'adapter speed {a.adapter_speed}'] if a.adapter_speed else [])


def server_command(exe, a, ports, log, token=None):
    """The one place the configuration order is decided."""
    if ports:
        cmd = [exe, '-c', f'gdb port {ports[0]}', '-c', f'telnet port {ports[1]}', '-c', f'tcl port {ports[2]}',
               '-c', f'set ESPS_SESSION {token}']
    else:
        cmd = [exe, '-c', 'gdb port disabled', '-c', 'telnet port disabled', '-c', 'tcl port disabled']
    cmd += ['-c', 'set ESP_FLASH_SIZE 0']
    if a.rtos:
        cmd += ['-c', f'set ESP_RTOS {a.rtos}']
    # openocd runs `log_output <path>` as a Tcl line, where a Windows backslash would be an escape
    return cmd + route_args(a) + ['-l', tcl_word(log.replace(os.sep, '/'))]


def tcl_word(s):
    """s as one literal Tcl word: Jim copies any backslashed character but a letter escape, and a backslashed
    newline would be a space."""
    return re.sub(r'[\s;$\[\]{}\\"]', lambda m: '\\n' if m[0] == '\n' else '\\' + m[0], s)


class Tcl:
    """The port picked here could have been taken by another server meanwhile: a connection must answer
    this session's token before anything else is sent, and every later command goes down that same
    connection. A connection that fails is dropped; the next command opens and checks a new one.

    Each socket operation is bounded by `timeout` seconds, or, when `deadline` (a time.monotonic()
    value, settable between calls) is set, the connect, token check, send and every receive share it
    and TimeoutError is raised once it has passed.

    With `keep_on_interrupt` a command given a sequence number (`seq`) is one transaction, `phase`
    `sending`, then `sent` once fully sent, then `answered` (`seq` its owner). The wait for each
    chunk is a peek outside `hold()` (a zero-argument context-manager factory deferring the
    caller's interrupts); the non-blocking read, its append and the answer's publication run
    inside it, so an interrupt loses no byte read. A KeyboardInterrupt in `sent` or `answered`
    keeps the socket, the bytes read and `seq` for `finish`, and every other command is refused
    until `ack(seq)` releases the answer its owner recorded. Anything else, an interrupt while
    sending, during the token check or in an unnumbered command included, drops the connection as
    without it; so does an EOF or a read holding bytes after an answer's end. openocd is relied on
    for one reply per request: bytes arriving after a complete answer are read as the next one's."""

    def __init__(self, port, token, timeout=10, deadline=None, keep_on_interrupt=False, hold=None):
        self.port, self.token, self.timeout, self.deadline, self.sock = port, token, timeout, deadline, None
        self.keep_on_interrupt, self.hold = keep_on_interrupt, hold or contextlib.nullcontext
        # True from a call (or a caller's earlier set, made before work that precedes the call) until the
        # call's own command's send begins: a call that failed leaving it True sent nothing
        self.unsent = False
        self._reset()

    def _reset(self):
        self.phase = self.seq = self._cmd = self._answer = None
        self._buf = b''

    def _bound(self, cmd):
        if self.deadline is None:
            return self.timeout
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(f'Tcl port {self.port}: no answer to {cmd!r} by the deadline')
        return left

    def _kept(self, numbered, step):
        """step(), dropping the connection on any exception but a KeyboardInterrupt in a numbered
        transaction already sent."""
        try:
            step()
        except KeyboardInterrupt:
            if not (numbered and self.phase in ('sent', 'answered')):
                self.close()
            raise
        except BaseException:
            self.close()
            raise

    def _send(self, cmd, seq):
        self.sock.settimeout(self._bound(cmd))
        self.phase, self.seq, self._cmd, self._buf, self._answer = 'sending', seq, cmd, b'', None
        self.unsent = False
        self.sock.sendall(cmd.encode() + TCL_END)
        self.phase = 'sent'
        self._receive()

    def _receive(self):
        closed = f'Tcl port {self.port} closed before answering {self._cmd!r}'
        while self.phase == 'sent':
            self.sock.settimeout(self._bound(self._cmd))
            if not self.sock.recv(1, socket.MSG_PEEK):
                raise ToolError(closed)
            self.sock.settimeout(0)
            with self.hold():   # lost or answered is decided before a deferred interrupt acts
                try:
                    chunk = self.sock.recv(4096)
                except BlockingIOError:     # readiness that did not last: wait again
                    chunk = None
                if chunk == b'':
                    self.phase = 'lost'
                    raise ToolError(closed)
                if chunk:
                    self._buf += chunk
                    end = self._buf.find(TCL_END)
                    if end == len(self._buf) - 1:
                        self._answer, self.phase = self._buf[:-1].decode(errors='replace'), 'answered'
                    elif end >= 0:
                        self.phase = 'lost'
                        raise ToolError(f'Tcl port {self.port}: bytes after the end of the answer to {self._cmd!r}')

    def _transact(self, cmd, seq):
        self._kept(seq is not None, lambda: self._send(cmd, seq))
        answer = self._answer
        if seq is None:
            self.ack(None)
        return answer

    def finish(self, deadline):
        """(seq, answer) of the transaction an interrupt kept: the rest of a `sent` one read by
        `deadline`, or the answer an `answered` one holds until ack(seq)."""
        if self.phase not in ('sent', 'answered') or self.seq is None:
            raise ToolError(f'Tcl port {self.port}: no transaction to finish')
        self.deadline = deadline
        self._kept(True, self._receive)
        return self.seq, self._answer

    def ack(self, seq):
        """Release the answer of transaction `seq`, recorded by its owner."""
        if self.phase != 'answered' or self.seq != seq:
            raise ToolError(f'Tcl port {self.port}: #{seq} is not the answered transaction (#{self.seq}, '
                            f'{self.phase})')
        self._reset()

    def _ask(self, cmd, seq=None):
        if self.keep_on_interrupt:
            return self._transact(cmd, seq)
        try:
            self.sock.settimeout(self._bound(cmd))
            self.unsent = False
            self.sock.sendall(cmd.encode() + TCL_END)
            buf = b''
            while not buf.endswith(TCL_END):
                self.sock.settimeout(self._bound(cmd))
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise ToolError(f'Tcl port {self.port} closed before answering {cmd!r}')
                buf += chunk
        except BaseException:
            self.close()
            raise
        return buf[:-1].decode(errors='replace')

    def __call__(self, cmd, seq=None):
        self.unsent = True
        if self.phase is not None:
            raise ToolError(f'Tcl port {self.port}: #{self.seq} is unresolved ({self.phase}): {cmd!r} not sent')
        if self.sock is None:
            self.sock = socket.create_connection(('127.0.0.1', self.port), timeout=self._bound(cmd))
            try:
                got = self._ask('if {[info exists ESPS_SESSION]} {set ESPS_SESSION}')
            finally:
                self.unsent = True      # the token check's send was not this command's
            if got != self.token:
                self.close()
                raise ToolError(f'Tcl port {self.port} answers for another server (session {got!r}): nothing sent')
        return self._ask(cmd, seq)

    def close(self):
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        self._reset()

    def states(self):
        out = self('set r {}; foreach t [target names] {append r "$t [$t curstate]\n"}; set r')
        return dict(line.rsplit(' ', 1) for line in out.splitlines() if line.strip())

    def end(self):
        """Remove every breakpoint and watchpoint, resume each halted core, read the states, shut down."""
        rec = {'removed': self('set e {}; foreach t [target names] {targets $t; if {[catch {rbp all} m]} '
                               '{lappend e "$t rbp: $m"}; if {[catch {rwp all} m]} {lappend e "$t rwp: $m"}}; set e')}
        before = self.states()
        for t, state in before.items():
            if state == 'halted':
                self(f'targets {t}; catch {{resume}}')
        rec.update(beforeResume=before, cores=self.states())
        try:
            self('shutdown')
        except (OSError, ToolError):
            pass    # the server closes the connection as it shuts down
        self.close()
        return rec


def read(path):
    with open(path, errors='replace') as f:
        return f.read()


RECOVER_HINT = 'run `recover` before an esptool reset (espressif.md, "After an abnormal end")'


def end_errors(result, log):
    """The verdict on an ended session: cores left not running, and removal errors from the end's
    rbp/rwp or openocd's log; a log that cannot be read is no evidence of a clean removal."""
    errors, end = [], result.get('end') or {}
    halted = [t for t, s in end.get('cores', {}).items() if s != 'running']
    if halted:
        errors.append(f"left not running: {', '.join(halted)}")
    try:
        bad = [ln for ln in read(log).splitlines() if re.search(r'could not remove (break|watch)point', ln, re.I)]
    except OSError as e:
        bad = [f'openocd log unreadable, removal unchecked: {e}']
    if end.get('removed', '').strip():
        bad.append(end['removed'].strip())
    if bad:
        result['removeErrors'] = bad
        errors.append(f'breakpoint/watchpoint removal errors: {RECOVER_HINT}')
    return errors


@functools.cache
def _kernel32():
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD))
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


@contextlib.contextmanager
def _open_process(pid, access):
    """(handle, exited) for pid opened with access, which must include SYNCHRONIZE; handle None when the open failed.
    exited: True once Windows names pid exited (its handle signalled, or no process has pid), False while it runs,
    None when Windows does not say (access denied, a failed wait)."""
    import ctypes
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(access, False, pid)
    if not handle:
        yield None, (True if ctypes.get_last_error() == 87 else None)   # ERROR_INVALID_PARAMETER: no process has pid
        return
    try:
        # WAIT_OBJECT_0, WAIT_TIMEOUT
        yield handle, {0: True, 0x102: False}.get(kernel32.WaitForSingleObject(handle, 0))
    finally:
        kernel32.CloseHandle(handle)


def _windows_exited(pid):
    """True once Windows names pid exited, False while it runs, None when Windows does not say: unknown is no exit."""
    with _open_process(pid, 0x00100000) as (_, exited):   # SYNCHRONIZE
        return exited


def _windows_process(pid):
    """(creation time, image file) of the Windows process pid while it runs; None once it has exited, when no
    process has pid, or when Windows does not say: no identity."""
    import ctypes
    from ctypes import wintypes
    kernel32 = _kernel32()
    with _open_process(pid, 0x1000 | 0x00100000) as (handle, exited):   # PROCESS_QUERY_LIMITED_INFORMATION, SYNCHRONIZE
        if exited is not False:
            return None
        times = [wintypes.FILETIME() for _ in range(4)]
        image, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if not (kernel32.GetProcessTimes(handle, *map(ctypes.byref, times))
                and kernel32.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size))):
            return None
        return str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime), image.value


def start_time(pid):
    """pid's start time as a string, None when it cannot be read: /proc's starttime, or on Windows the creation
    FILETIME of a process that still runs."""
    if os.name == 'nt':
        found = _windows_process(pid)
        return found and found[0]
    try:
        with open(f'/proc/{pid}/stat', errors='replace') as f:   # comm may be cut mid-UTF-8 character
            return f.read().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def wait_for(proc, path, pattern, deadline):
    while time.monotonic() < deadline:
        if re.search(pattern, read(path), re.M):
            return
        if proc is not None and proc.poll() is not None:
            raise ToolError(f'openocd exited {proc.returncode}; see {path}')
        time.sleep(0.1)
    raise ToolError(f'openocd did not print {pattern!r} in time; see {path}')


def _exited(pid):
    """Whether pid, not this process's child, is known to have exited: on Windows only Windows' word counts."""
    if os.name == 'nt':
        return _windows_exited(pid) is True
    return not os.path.exists(f'/proc/{pid}')


def wait_exit(pid, proc, seconds):
    """Whether pid (proc, when it is this process's child) exited within seconds; False also when that stays
    unknown."""
    deadline = time.monotonic() + seconds
    while True:
        if proc is not None:
            if proc.poll() is not None:
                return True
        elif _exited(pid):
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(0.1, left))


def block(name, cmd, newline=''):
    return [f'echo ESPS {name}-BEGIN \\n', cmd, f'echo {newline}ESPS {name}-END \\n']


def gdb_commands(mode, port, exprs, locations):
    cmds = OBSERVER + (['set may-insert-breakpoints off'] if mode == 'inspect' else
                       ['set breakpoint always-inserted on'])
    cmds += [f'target extended-remote :{port}']
    if mode == 'inspect':
        cmds += block('THREADS', 'info threads') + block('BT', 'bt 16')
        for i, e in enumerate(exprs):
            cmds += block(f'EXPR{i}', f'output {e}', newline='\\n')
    else:
        for i, loc in enumerate(locations):
            cmds += block(f'AT{i}', f'hbreak {loc}')
        cmds += ['delete']
    return cmds + ['monitor resume', 'detach']


def stop(proc):
    if proc is None or proc.poll() is not None:
        return
    if os.name == 'nt':    # SIGTERM is TerminateProcess there, which leaves the process's own children running
        system_root = os.environ.get('SystemRoot', '')
        if _absolute(system_root):   # never a taskkill.exe of the working directory
            taskkill = os.path.join(system_root, 'System32', 'taskkill.exe')
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run([taskkill, '/T', '/F', '/PID', str(proc.pid)], capture_output=True, timeout=5,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(5)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        proc.send_signal(sig)
        try:
            proc.wait(5)
            return
        except subprocess.TimeoutExpired:
            continue


def size_of(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def write_receipt(path, rec):
    """Replace the receipt atomically: a reader sees the old record or the new one, never part."""
    fd, tmp = tempfile.mkstemp(prefix='.receipt.', dir=os.path.dirname(path) or '.')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(rec, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def cmdline(pid):
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            return [x.decode(errors='replace') for x in f.read().split(b'\0') if x]
    except OSError:
        return None


def same_process(rec):
    """Whether rec's pid is still the process rec names: same argv (a script stand-in runs under its
    interpreter, which /proc lists first, so the argv's tail) and start time. Windows gives no other process's
    argv: the image file is argv[0]'s, and the creation time is the same."""
    if os.name == 'nt':
        found = _windows_process(rec['pid'])
        if found is None or found[0] != rec.get('startTime'):
            return False
        try:
            return os.path.samefile(found[1], rec['argv'][0])
        except OSError:
            return False
    running = cmdline(rec['pid'])
    return running is not None and running[-len(rec['argv']):] == rec['argv'] \
        and start_time(rec['pid']) == rec.get('startTime')


def leave(receipt_path):
    with open(receipt_path) as f:
        rec = json.load(f)
    result = {'mode': 'leave', 'receipt': receipt_path, 'pid': rec.get('pid')}
    if rec.get('closed'):
        result['error'] = 'the receipt is closed: that server already shut down'
        return result, 2
    if not same_process(rec):
        result['error'] = (f"process {rec['pid']} is not the openocd this receipt names (gone, or another "
                           f'process): nothing sent')
        return result, 2
    try:
        result['end'] = Tcl(rec['ports'][2], rec['token']).end()
    except (OSError, ToolError) as e:
        result['error'] = f'Tcl port {rec["ports"][2]}: {e}'
        return result, 3
    if not wait_exit(rec['pid'], None, SHUTDOWN_EXIT_WAIT):
        result['error'] = 'openocd still runs after shutdown, or its exit is unconfirmed'
        return result, 3
    write_receipt(receipt_path, {**rec, 'closed': True})
    errors = end_errors(result, rec.get('log', ''))
    if errors:
        result['error'] = '; '.join(errors)
        return result, 3
    return result, 0


def parse_inspect(result, blocks, exprs, gdb_err):
    result['threads'] = blocks.get('THREADS', '').splitlines() or None
    result['backtrace'] = blocks.get('BT', '').splitlines() or None
    result['exprs'] = []
    for i, e in enumerate(exprs):
        out = blocks.get(f'EXPR{i}')
        result['exprs'].append({'expr': e, 'output': out.strip('\n')} if out and out.strip() else
                               {'expr': e, 'error': 'not reached' if out is None else 'no value; its error is in gdbStderr'})
    err_lines = [ln for ln in read(gdb_err).splitlines() if ln.strip()] if os.path.exists(gdb_err) else []
    if err_lines:
        result['gdbStderr'] = err_lines
    return any('error' in r for r in result['exprs'])


def parse_budget(result, blocks, locations):
    """Each location in order: inserted, refused (the budget is the count inserted before it),
    unresolved (gdb found no such location and asked the hardware nothing), or duplicate (an address
    already held: gdb inserts one breakpoint per address, and -batch prints no "also set at" note).
    gdb failing another way (no connection, no hardware breakpoint support) anywhere, or a location
    not reached or resolved to several addresses before the first refusal, leaves no budget and is
    returned as the problem."""
    rows, budget, inserted, problem, held = [], None, 0, None, set()
    for i, loc in enumerate(locations):
        out = blocks.get(f'AT{i}')
        lines = out.strip().splitlines() if out else []
        placed = re.search(r'^Hardware assisted breakpoint \d+ at (0x[0-9a-fA-F]+)', out or '', re.M)
        if out is None:
            row = {'at': loc, 'result': 'not reached'}
        elif placed and re.search(r'\(\d+ locations\)', out):
            row = {'at': loc, 'result': 'several addresses', 'output': lines}
        elif placed and re.search(r'Cannot insert|Could not insert|Remote failure', out):
            row = {'at': loc, 'result': 'refused', 'output': lines}
        elif placed:
            row = {'at': loc, 'result': 'duplicate' if placed[1] in held else 'inserted', 'address': placed[1]}
            held.add(placed[1])
        elif re.search(r'not defined|No symbol|No source file named|No line \d+|malformed linespec', out):
            row = {'at': loc, 'result': 'unresolved', 'output': lines}
        else:
            row = {'at': loc, 'result': 'failed', 'output': lines}
        rows.append(row)
        if problem is not None:
            continue
        if row['result'] == 'failed' or row['result'] == 'not reached' and budget is None:
            problem = f'gdb did not ask the hardware for {loc!r}'
        elif row['result'] == 'several addresses' and budget is None:
            problem = f'{loc!r} resolved to several addresses, a slot each: give one address per --at'
        elif budget is None:
            if row['result'] == 'inserted':
                inserted += 1
            elif row['result'] == 'refused':
                budget = {'exactly': inserted}
    if problem is not None:
        budget = None
    elif budget is None:
        budget = {'atLeast': inserted}
    result['locations'], result['budget'] = rows, budget
    return any(r['result'] not in ('inserted', 'duplicate') for r in rows), problem


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('mode', choices=['inspect', 'budget', 'recover', 'leave'])
    p.add_argument('--out', metavar='DIR', help='new directory for the transcripts and the receipt')
    p.add_argument('--receipt', metavar='FILE', help='leave: the receipt.json an earlier run wrote')
    p.add_argument('--board-cfg', metavar='CFG')
    p.add_argument('--interface-cfg', metavar='CFG')
    p.add_argument('--target-cfg', metavar='CFG')
    p.add_argument('--adapter-serial', metavar='S', help='the USJ MAC with colons, or the FTDI EEPROM serial')
    p.add_argument('--usb-location', metavar='L', help='bus-port[.port...] of an FTDI without a serial')
    p.add_argument('--adapter-speed', metavar='KHZ', help='only when the cfg files do not set it')
    p.add_argument('--rtos', choices=['FreeRTOS', 'none'], help='ESP_RTOS: none for the ROM and the bootloader')
    p.add_argument('--gdb', metavar='PATH', help="the chip architecture's gdb (espressif.md, the chips table)")
    p.add_argument('--elf', metavar='FILE', help='the ELF that is flashed')
    p.add_argument('--anchor', metavar='FILE', help="the running console capture's --out file")
    p.add_argument('--no-anchor', metavar='REASON', help='why there is no console capture')
    p.add_argument('--expr', action='append', default=[], metavar='EXPR', help='inspect: read-only gdb expression')
    p.add_argument('--at', action='append', default=[], metavar='LOCATION', help='budget: hbreak location, in order')
    p.add_argument('--timeout', type=float, default=60,
                   help='bound on the gdb session, or on recover, in seconds (default 60)')
    a = p.parse_args(argv)
    if a.mode == 'leave':
        if not a.receipt or a.out:
            p.error('leave takes --receipt only')
        try:
            result, rc = leave(a.receipt)
        except (OSError, ValueError, KeyError) as e:
            p.error(f'--receipt {a.receipt}: {e}')
        print(json.dumps(result))
        return rc
    if not a.out:
        p.error(f'{a.mode} needs --out')
    if bool(a.board_cfg) == bool(a.interface_cfg or a.target_cfg):
        p.error('give --board-cfg, or --interface-cfg with --target-cfg')
    if a.interface_cfg and not a.target_cfg or a.target_cfg and not a.interface_cfg:
        p.error('--interface-cfg and --target-cfg go together')
    if bool(a.adapter_serial) == bool(a.usb_location):
        p.error('give exactly one selector: --adapter-serial or --usb-location')
    if a.board_cfg and a.usb_location:
        p.error('--usb-location goes with --interface-cfg (a selector after a board file is untested)')
    if a.adapter_speed and not re.fullmatch(r'[1-9][0-9]*', a.adapter_speed):
        p.error('--adapter-speed is kHz')
    for v in (a.board_cfg, a.interface_cfg, a.target_cfg, a.adapter_serial, a.usb_location):
        if v and not re.fullmatch(r'[A-Za-z0-9_./:+-]+', v):
            p.error(f'{v!r}: letters, digits and _ . / : + - only (it reaches an openocd command)')
    if not (math.isfinite(a.timeout) and a.timeout > 0):
        p.error('--timeout must be a finite positive number of seconds')
    session = a.mode in ('inspect', 'budget')
    if session:
        if not (a.rtos and a.gdb and a.elf):
            p.error(f'{a.mode} needs --rtos, --gdb and --elf')
        if bool(a.anchor) == bool(a.no_anchor):
            p.error('give --anchor <console capture file> or --no-anchor <reason>')
        if a.anchor and not os.path.isfile(a.anchor):
            p.error(f'--anchor {a.anchor}: no such file (start console_capture.py first)')
        if not os.path.isfile(a.elf):
            p.error(f'--elf {a.elf}: no such file')
        for e in a.expr + a.at:
            if not e.strip() or '\n' in e:
                p.error(f'{e!r}: one non-empty line')
        if a.mode == 'budget' and (not a.at or a.expr):
            p.error('budget takes --at locations and no --expr')
        if a.mode == 'inspect' and a.at:
            p.error('--at is for budget')
    elif a.rtos or a.gdb or a.elf or a.anchor or a.no_anchor or a.expr or a.at:
        p.error('recover takes the route only')
    try:
        exe = tool('ESP_SESSION_OPENOCD', 'openocd')
        gdb = which(a.gdb) if session else None
        if session and not gdb:
            raise ToolError(f'--gdb {a.gdb}: not found')
        banner = subprocess.run([exe, '--version'], capture_output=True, text=True, timeout=10)
        if '-esp32-' not in banner.stdout + banner.stderr:
            raise ToolError(f'{exe} is not openocd-esp32 (its banner names no esp32 build)')
        os.mkdir(a.out)
    except FileExistsError:
        p.error(f'--out {a.out}: exists; give a new directory')
    except (OSError, ToolError, subprocess.TimeoutExpired) as e:
        print(json.dumps({'mode': a.mode, 'error': str(e)}))
        return 3
    version = (banner.stdout + banner.stderr).strip().splitlines()[0]
    log = os.path.join(a.out, 'openocd.log')
    result = {'mode': a.mode, 'openocd': version, 'out': a.out}
    if a.mode == 'recover':
        cmd = server_command(exe, a, None, log) + ['-c', 'init', '-c', 'shutdown']
        result['server'] = cmd
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                                **DETACHED)
        try:
            proc.wait(a.timeout)
        except subprocess.TimeoutExpired:
            # never killed: a killed openocd is what recover exists to clean up after
            result.update(pid=proc.pid, error=f'init; shutdown still runs after {a.timeout:.0f} s (pid {proc.pid}, '
                                              f'not killed); see {log}')
            print(json.dumps(result))
            return 3
        result['exit'] = proc.returncode
        errors = [f'openocd exited {proc.returncode}; see {log}'] if proc.returncode else []
        try:
            result['examination'] = [m.group(0) for m in _EXAMINE_RE.finditer(read(log))]
        except OSError as e:
            errors.append(f'openocd log unreadable: {e}')
        errors += end_errors(result, log)
        if errors:
            result['error'] = '; '.join(errors)
        print(json.dumps(result))
        return 3 if errors else 0
    ports, token = free_ports(3), secrets.token_hex(8)
    tcl = Tcl(ports[2], token)
    cmd = server_command(exe, a, ports, log, token)
    receipt = os.path.join(a.out, 'receipt.json')
    result.update(server=cmd, ports=ports, receipt=receipt,
                  anchor={'file': a.anchor, 'sizeAtStart': size_of(a.anchor)} if a.anchor else
                  {'none': a.no_anchor})
    signals, armed = [], True

    def on_signal(signum, _frame):
        nonlocal armed
        signals.append(signum)
        if armed:
            armed = False
            raise Interrupted(f'interrupted by signal {signum}')

    @contextlib.contextmanager
    def held():
        """A signal inside is acted on once the block has recorded what it started."""
        nonlocal armed
        armed = False
        try:
            yield
        finally:
            armed = not signals    # one pending stays disarmed, as on_signal leaves it, so cleanup is not cut short
        if signals:
            raise Interrupted(f'interrupted by signal {signals[0]}')

    server = gdb_proc = None
    gdb_log, gdb_err = os.path.join(a.out, 'gdb.log'), os.path.join(a.out, 'gdb.err')
    errors = []
    try:
        for sig in STOP_SIGNALS:
            signal.signal(sig, on_signal)
        open(log, 'w').close()
        with held():
            server = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      stdin=subprocess.DEVNULL, **DETACHED)
            receipt_rec = {'pid': server.pid, 'startTime': start_time(server.pid), 'argv': cmd, 'ports': ports,
                           'token': token, 'log': os.path.abspath(log), 'closed': False,
                           'startedAt': time.strftime('%Y-%m-%dT%H:%M:%S%z')}
            write_receipt(receipt, receipt_rec)
        wait_for(server, log, rf'Listening on port {ports[0]} for gdb connections', time.monotonic() + 30)
        text = read(log)
        result['examination'] = {'log': [m.group(0) for m in _EXAMINE_RE.finditer(text)], 'cores': tcl.states()}
        mark = len(text)
        argv = [gdb, '-nx', '-batch', a.elf]
        for c in gdb_commands(a.mode, ports[0], a.expr, a.at):
            argv += ['-ex', c]
        with open(gdb_log, 'w') as out, open(gdb_err, 'w') as err:
            with held():
                gdb_proc = subprocess.Popen(argv, stdout=out, stderr=out if a.mode == 'budget' else err,
                                            stdin=subprocess.DEVNULL)
            try:
                gdb_proc.wait(a.timeout)
            except subprocess.TimeoutExpired:
                errors.append(f'gdb did not finish within {a.timeout:.0f} s; see {gdb_log}')
            else:
                # -batch exits non-zero only when its last command (detach) failed
                if gdb_proc.returncode < 0:
                    errors.append(f'gdb was killed by signal {-gdb_proc.returncode}; see {gdb_log}')
                elif gdb_proc.returncode:
                    errors.append(f'gdb exited {gdb_proc.returncode} (detach failed); see {gdb_log}')
        result['connect'] = [m.group(0) for m in _CONNECT_RE.finditer(read(log)[mark:])]
    except (ToolError, OSError, Interrupted) as e:
        errors.append(str(e))
    finally:
        armed = False
        stop(gdb_proc)
    if gdb_proc is not None:
        result['gdbExit'] = gdb_proc.returncode
    try:
        if server is not None and server.poll() is None:
            result['end'] = tcl.end()
            if wait_exit(server.pid, server, SHUTDOWN_EXIT_WAIT):
                write_receipt(receipt, {**receipt_rec, 'closed': True})
            else:
                errors.append(f'openocd still runs after shutdown; end it with: esp_session.py leave --receipt {receipt}')
        elif server is not None:
            errors.append(f'openocd exited {server.returncode} during the session; see {log}')
            write_receipt(receipt, {**receipt_rec, 'closed': True})
    except (OSError, ToolError) as e:
        errors.append(f'ending the session over the Tcl port: {e}; the server is left running: '
                      f'esp_session.py leave --receipt {receipt}')
    gdb_text = read(gdb_log) if os.path.exists(gdb_log) else ''
    blocks = dict(_MARK_RE.findall(gdb_text))
    if a.mode == 'inspect':
        failed = parse_inspect(result, blocks, a.expr, gdb_err)
        if result['backtrace'] is None and not errors:
            errors.append(f'gdb session incomplete (no backtrace); see {gdb_log} and {gdb_err}')
    else:
        failed, problem = parse_budget(result, blocks, a.at)
        if result.get('gdbExit') != 0:
            result['budget'] = None    # a gdb that timed out, was interrupted or failed its detach
        if problem and not errors:
            errors.append(f'{problem}; see {gdb_log}')
    if a.anchor:
        result['anchor']['sizeAtEnd'] = size_of(a.anchor)
    errors += end_errors(result, log)
    if signals:
        errors.append(f"interrupted by signal {', '.join(map(str, signals))}")
    if errors:
        result['error'] = '; '.join(dict.fromkeys(errors))
    print(json.dumps(result))
    return 3 if errors else (1 if failed else 0)

if __name__ == '__main__':
    sys.exit(main())
