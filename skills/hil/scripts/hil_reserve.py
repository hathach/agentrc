#!/usr/bin/env python3
"""Host-wide reservation for a root-port, hub-port or controller operation on a HIL host (`hil`
skill, Board locks): every board lock of every supplied roster, taken by one process around the
one supported mutation, after a coverage check of what the operation reaches.

  hil_reserve.py check <busport> [--scope root|hub] --roster FILE ...
  hil_reserve.py check <hub busport> --scope target --hub-id VID:PID --hub-board LOCK ... --roster FILE ...
  hil_reserve.py check <pciaddr> --scope controller --roster FILE ...
  hil_reserve.py run root-cycle|hub-cycle <busport> --roster FILE ... --reason TEXT
  hil_reserve.py run hub-authorize <hub busport> --hub-id VID:PID --hub-board LOCK ... --roster FILE ... --reason TEXT
  hil_reserve.py run pci-rebind <pciaddr> --roster FILE ... --reason TEXT
  hil_reserve.py run pci-bind <pciaddr> [--driver NAME] --roster FILE ... --reason TEXT

A roster is a project's HIL roster JSON (`boards` and `boards-skip`; a parked board is still
on the hub). An entry with `probe` locks as its registered board's name, any other as its
own `name` (hil_boards.lock_name). Identities are every `uid`, `uart_uid` and `serial` string and
every value of a `uids` map (the serial each image enumerates with) in an entry outside its
`dev_attached` lists (devices on the board's own USB host port, which this host never sees, some
with serials as weak as "0"), compared in the form udev's
usb_id gives a serial (whitespace runs and unsafe characters as `_`), case-insensitively; two
roster identities that become one that way are refused. A `jlink` flasher's all-digit uid also
matches a SEGGER (1366) node whose serial is it zero-padded, as a J-Link reports it (the registry
keys 683944004, the probe serves 000683944004; usb_observe.jlink_serial_match), unless the walk
shows that number spelled two ways; a roster identity equal to it but for that padding is refused.
The contract's Hosts/rosters is the roster list: the check refuses what
the rosters do not explain, it never infers an inventory.

check (read-only, exit 0 covered / 1 refused / 2 usage): walks the device directories under
the busport's root port (`--scope hub`: its parent hub, which hub-cycle uses; `--scope target`:
the hub at the busport itself, below) twice within one budget. A node's identity is its sysfs
`serial`, or, when that read does not answer (a wedged device serves it under the lock the wedge
holds), udev's record of it (`ID_SERIAL_SHORT`, written when the device was added and read
without touching it). A node is covered when its class is readable and its identity matches
a roster identity, or when it is a hub (bDeviceClass 09) whose children are all covered. An
empty hub, an unreadable class, a node without an identity, an unmatched identity, a tree
that differs between the walks, or a walk over budget refuses, naming each. Exit 0 says covered,
not that `run` takes the busport: for the root and hub scopes the last line says whether
root-cycle or hub-cycle does. Both bind the command to the target's serial, so a hub without one,
as a root port's often is, is covered but no target (hub-cycle takes no hub at all): pass the
probe's own busport, which that line lists.

run: the work is a keeper's, a child in its own session (exec'd afresh without hil_lock.ENV_DROP
when it started with one, so neither hc nor a runner's job-end cleanup ends it) and a child
subreaper, which outlives this foreground: the foreground only relays the keeper's output
(through unlinked spool files, never a pipe a descendant could hold), forwards SIGINT, SIGTERM
and SIGHUP to it, gives it the go, and exits with the status it reports. The keeper checks
(hub-cycle: under the parent hub, and the target must not be a hub; hub-authorize: the target
hub, below), takes every lock on the
host (all-or-nothing): every roster's and every name already in the lock dir, with lock
admission closed (hil_lock.close_admission) so no taker running that hil_lock creates one until
it ends; checks again, refusing a name created meanwhile by an older one; arms the host fence
(hil_lock.arm_fence, phase `command`) and, once the foreground's go arrives within ACK_WAIT, runs
`sudo -n <usb-kernel-recover>/scripts/usb_recover.sh <verb> <busport> <serial>` (the rig's
/usr/local/sbin/usb_recover when installed) with
the target's sysfs serial, or its udev one when sysfs did not answer (the script then warns
and proceeds, as its own guard says). A root-cycle is a forced re-enumeration, not a power cycle:
the script waits 5 s between its power-off and power-on, but the kernel re-powers the port once it
handles the disconnect (hub_port_connect, Linux v6.12 drivers/usb/core/hub.c), about 2.4 s at most
in the run measured (agentrc#703). Then it reaps for one budget until no child is left
(ECHILD: every orphan of the command reparents to it, so that proves the subtree ended) and
validates: the command exited 0 and the subtree is
back: every pre-operation node with its sysfs serial readable and matching its identity (a
udev record is admission evidence, never restoration evidence), nothing new, all of it
covered. That restoration check repeats twice a second until it holds or one more budget has
passed, every read bounded by that same deadline, since siblings
re-enumerate one after another after the target. Only a restored subtree releases the
locks cleanly, and only restoration gaps may clear by waiting: a non-zero exit or
a signal stays a blocker, except that an exit 3 (the script refused before its first
mutation) with an unchanged subtree, no survivor and no noted signal releases and refuses.
With no descendant left, any other outcome is a blocker that ends with this run (agentrc#464):
the fence is cleared, the BLOCKER line names the problems, hil_lock.end_failed logs them in
every board's cleanup log, which the next task on each board reports, and every lock is
released.

A descendant still alive after the first budget (a survivor, named from /proc; agentrc#586), or
a fence that cannot be cleared, keeps the host instead, whatever else happened, after one
restoration look at most: the blocker is logged on every board, a survivor as an
`unrecheckable` receipt with its pid and start time, so it stays open until an operator acknowledges
it (`hil_lock.py resolve`); every record is rewritten once as a cleanup holder, so every taker
refuses at once (hil_lock.RecoveryBlocked); the fence's phase becomes `survivors`, naming them; the
BLOCKER line names its token; and the keeper reports exit 1 and keeps every flock, admission and the fence.
The fence alone records the phase: once the keeper reaped every descendant it marks it `ended`
(retried with backoff while everything stays held), which a process ending does not prove
restored. Only `hil_lock.py release --token <token>` then releases, after checking the fence,
and the keeper, checking again, clears the records, then the fence, then the flocks and
admission; a release that fails there restores the records and the `ended` fence, retried the
same way, and waits for the next. The fence refuses every take, of an existing lock name or a new one, once its keeper
is gone (hil_lock.FenceHeld): a keeper killed before `ended` leaves the host refusing until it
reboots, one killed after until that token release clears it. The fence lives in the lock dir,
which hil-farm-setup exempts from tmpfiles aging (`x /tmp/tinyusb-hil-locks`); a host without
that exemption ages it out of /tmp after 10 days. A keeper killed before arming it, or a
reservation of a helper before it, leaves its records, which the next task on each board logs.
Exit 0 released, 1 blocker or refused, 2 usage, 130 a signal before the command.

Target hub (`--scope target`, hub-authorize): the walk spans the hub at the busport and every
device under it, and the hub is declared per call: `--hub-id`, its VID:PID as sysfs prints it,
and each `--hub-board`, a lock of the rosters whose entries name one probe between them (a
flasher's uid, a registered board's probe serial; the same one in several rosters is one),
expected under it; an unknown lock, one without a probe or with two refuses. The target must read
class 09 and that VID:PID; it may be serial-less or empty, the one node exempt from those
refusals, while every descendant is judged as above. Its object (st_dev, st_ino, VID:PID, busnum,
devnum) is part of what the two walks compare. hub-authorize runs on it: before any lock,
`sudo -n <usb_recover> verbs` must end within VERBS_WAIT s, exit 0 and list `hub-authorize` on a
line of its own (an older helper, exit 2 or no such line, refuses, naming it for a refresh
through hil-farm-setup; a sudo that fails, cannot start or hangs refuses, named as such); the
recheck under the hold compares the object too, and the command is `sudo -n <usb_recover>
hub-authorize <busport> <st_dev:st_ino:idVendor:idProduct:busnum:devnum>` from that latest look,
which the helper checks again inside the hub's directory before it writes 0, then 1, to its
`authorized`. Its children re-enumerate, so restored means, from a fresh sysfs-only walk: the
same hub object (st_dev:st_ino, VID:PID, class 09) with `authorized` 1; every pre-operation
descendant back with its sysfs serial (a serial-less hub: its class and VID:PID); every declared
probe beneath it on exactly one node, by its sysfs serial (J-Link padding as above); everything
under it covered, a new node included. A declared probe missing, as from a hub still empty, is a
gap. The rest (exit 3, blockers, survivors, cleanup logs, exit codes) is as for the other port
operations.

Controller (pci-rebind, pci-bind; agentrc#236): the target is a PCI function, refused unless it
is a USB controller (class 0x0c03) whose vendor, device, subsystem ids and class read, with a
driver bound for pci-rebind and none for pci-bind. The walk spans every bus it owns: the usbN
root hubs in its PCI directory, covered by the controller itself, and every device on those
buses, under the same coverage rules. An unbind/bind renumbers those buses (17 and 18 came back
as 1 and 2), so each node is keyed by its root hub's speed and its port path (`480M-2.7`), and
two root hubs of one speed, or one whose speed does not read, refuse. A dead controller may show
few devices or none, so its walk cannot reveal a missing roster; the hold is every lock on the
host, as for every verb: while the run lasts no new lock file is created by a taker running that
hil_lock (hil_lock.AdmissionClosed, a BoardLocked a board task waits out), so the inventory is
complete for those. A taker on an older hil_lock, a consumer pinned before it, can still create a
name: the recheck under the hold refuses one it sees, and one created after the recheck goes
unheld, and it never checks the fence, so every consumer on the host must be pinned at or after
this agentrc before any `run`.
`sudo -n <usb_recover> <verb> <pciaddr> [driver]` (pci-bind's `--driver`, else the helper tries
xhci-pci-renesas, then xhci_hcd) is never signalled: SIGINT/SIGTERM/SIGHUP during it are
noted and ignored, since a rebind cut between its unbind and bind strands the controller, and
one still running after CONTROLLER_COMMAND_BUDGET s (a write stuck in the kernel) is left
running as a survivor while the run goes on to its outcome. Restored means the same PCI ids, a
driver bound (pci-rebind: the one bound before), a bus registered, every pre-operation node back
under its key with its sysfs serial matching, and everything now on its buses covered; a node
new since is no gap when covered, since a dead controller's fixtures return with it. When
nothing but root hubs was on its buses before (pci-bind always), its buses must also look the
same for CONTROLLER_SETTLE s, since the hub driver scans its ports after the bind returns, so a
--budget under CONTROLLER_SETTLE + RESTORE_POLL refuses before any lock is taken. The output
maps each bus's number before to its number now: re-derive every busport on them. The rest
(exit 3, blockers, cleanup logs, exit codes) is as for the port operations. Prerequisite: a
rig's root-owned /usr/local/sbin/usb_recover, which wins over the checkout's, must be refreshed
(hil-farm-setup) from an agentrc with exit 3 for pci refusals; an older copy exits 1 for a
refusal before the unbind, which ends as a blocker on every board, naming that helper.

Signals, as the foreground forwards them to the keeper: SIGINT/SIGTERM/SIGHUP before the
command release the untouched reservation and exit 130, a `verbs` listing still running ended
with its group first (within VERBS_REAP); during a port command SIGINT/SIGTERM
are forwarded to its process group (a controller command's never are, above), while SIGHUP (a
lost terminal or SSH session, not a request to abort) is noted and ignored so the mutation
completes; afterwards all three are noted and ignored, so the reconciliation completes and its
outcome is logged. A foreground killed outright leaves the keeper to finish on its own: before
the go it runs nothing and releases. The command starts with no signal blocked, stdin
/dev/null, so its own traps see what is forwarded. A command that cannot be started at all
releases the reservation and refuses.
"""
import argparse
import codecs
import glob
import importlib.util
import json
import os
import re
import secrets
import select
import signal
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ('skills/hil/scripts/hil_load.py', 'skills/hil/scripts/hil_lock.py', 'skills/hil/scripts/hil_process.py',
         'skills/hil/scripts/usb_observe.py', 'skills/usb-kernel-recover/scripts/usb_recover.sh',
         'skills/usb-kernel-recover/scripts/root_port_cycle.py', 'skills/hil/scripts/hil_root.py',
         'skills/hil/scripts/hil_boards.py', 'skills/hil/boards.json')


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
hil_lock = hil_load.load_file('skills/hil/scripts/hil_lock.py')
uo = hil_load.load_file('skills/hil/scripts/usb_observe.py')
hil_root = hil_load.load_file('skills/hil/scripts/hil_root.py')
hil_boards = hil_load.load_file('skills/hil/scripts/hil_boards.py')
hil_process = hil_load.load_file('skills/hil/scripts/hil_process.py')

LOCK_NAME_RE = hil_boards.LOCK_NAME_RE
UDEV_UNSAFE_RE = re.compile(r'[^A-Za-z0-9#+.:=@_-]')   # what usb_id turns into '_' after whitespace runs
IDENTITY_KEYS = ('uid', 'uart_uid', 'serial')
IMAGE_UIDS = 'uids'       # {image: the serial it enumerates with}: each value is the DUT's identity (arduino_hil)
JLINK_VID = '1366'        # hil_flash.PROBE_VIDS['jlink']: the only vendor whose serial may be zero-padded
HUB_CLASS = '09'
VERB_SCOPE = {'root-cycle': 'root', 'hub-cycle': 'hub', 'hub-authorize': 'target', 'pci-rebind': 'controller',
              'pci-bind': 'controller'}
SCOPE_NAME = {'root': 'root port', 'hub': 'hub', 'target': 'target hub', 'controller': 'controller'}
REFUSED_UNWRITTEN = 3     # usb_recover.sh, every verb run here: refused before its first mutation
SYS_PCI_DEVICES = '/sys/bus/pci/devices'
SYS_PCI_DRIVERS = '/sys/bus/pci/drivers'
PCI_RE = re.compile(r'^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-9]$')   # usb_recover.sh's PCI_RE
PCI_IDENTITY = ('vendor', 'device', 'subsystem_vendor', 'subsystem_device', 'class')
USB_CONTROLLER_CLASS = '0x0c03'   # base class 0x0c serial bus, subclass 0x03 USB, as usb_recover.sh requires
ROOT_HUB_RE = re.compile(r'^usb([0-9]+)$')
CONTROLLER_COMMAND_BUDGET = 120.0   # s before a controller command is left running as a survivor
# s a controller's buses must look the same when no device was on them before: hub_activate(HUB_INIT)
# scans its ports from delayed work after the bind returns, and each connect debounces for up to 2 s
# (hub.c HUB_DEBOUNCE_TIMEOUT) before its device appears
CONTROLLER_SETTLE = 5.0
PCI_BIND_DRIVERS = ('xhci-pci-renesas', 'xhci_hcd')   # usb_recover.sh's pci-bind candidates, in its order
DRIVER_RE = re.compile(r'^[A-Za-z0-9_-]+$')     # usb_recover.sh's DRIVER_RE
DEFAULT_BUDGET = 60.0
PROGRESS_EVERY = 60.0
WAIT_POLL = 0.05           # s between looks at whether the command has ended
RESTORE_POLL = 0.5         # between restoration looks; a node back later than this before the deadline is missed
# the one command `run` builds; a test points this at a stub through the module, never the CLI.
# A rig's root-owned copy, pinned with the rig, wins over this checkout's, even a broken entry (hil_root.present).
INSTALLED_RECOVER = '/usr/local/sbin/usb_recover'
RECOVER_SCRIPT = INSTALLED_RECOVER if hil_root.present(INSTALLED_RECOVER) else \
    os.path.normpath(os.path.join(HERE, '..', '..', 'usb-kernel-recover', 'scripts', 'usb_recover.sh'))
VERBS_WAIT = 5.0           # s for the helper's read-only `verbs` listing, asked before any lock
VERBS_REAP = 1.0           # s to end its group once timed out: a read-only listing has nothing to finish
HANDLED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
PUBLISH_RETRY = (0.5, 30.0)  # s between a retained keeper's tries at publishing `ended`: first, then at most
ACK_WAIT = 10.0             # s the keeper, holding everything, waits for the foreground's go before giving it back
SPAWN_SIGDEF = (signal.SIGPIPE, signal.SIGXFSZ)     # what Python ignores and Popen restores in a child


class Refused(Exception):
    pass


class Interrupted(BaseException):
    """SIGINT, SIGTERM or SIGHUP in the keeper before its hold, unwound to exit 130."""


class OverBudget(Refused):
    """A walk that ran out of its deadline; the only refusal a restoration look does not retry."""


def identity(serial):
    """A serial in the form udev's usb_id records it (systemd udev-util.c udev_replace_whitespace
    and udev_replace_chars), lower-cased, so a sysfs serial and its udev record compare equal."""
    return UDEV_UNSAFE_RE.sub('_', re.sub(r'\s+', '_', serial.strip())).lower()


# --- rosters -------------------------------------------------------------------------------
def _identities(obj, out):
    """The raw identity strings of an entry, stripped and lower-cased."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in IDENTITY_KEYS and isinstance(v, str) and v.strip():
                out.add(v.strip().lower())
            elif k == IMAGE_UIDS and isinstance(v, dict):
                out.update(s.strip().lower() for s in v.values() if isinstance(s, str) and s.strip())
            elif k != 'dev_attached':
                _identities(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _identities(v, out)


def load_rosters(paths):
    """[roster file] -> {'locks': sorted lock names, 'identities': {identity: {locks}}, 'jlink':
    {digits without leading zeros: identity}}. Each entry is resolved
    through agentrc's board registry (hil_boards), so its probe serial is an identity too, and a
    registered board's lock is the registry's. A DUT uid, any image's `uids` serial included, under
    two lock names is a conflict; any other identity may serve several. `jlink` carries the
    module docstring's J-Link padding rule; `probes` is {lock: the identities of its entries' flasher uids}."""
    locks, ids, duts, raw_of, jlinks, probes = set(), {}, {}, {}, set(), {}
    for path in paths:
        try:
            with open(path) as f:
                roster = json.load(f)
        except (OSError, ValueError) as e:
            raise Refused(f'roster {path}: {e}')
        entries = [e for key in ('boards', 'boards-skip') for e in roster.get(key, [])] if isinstance(roster, dict) else []
        if not entries:
            raise Refused(f'roster {path}: no boards')
        for e in entries:
            if not isinstance(e, dict) or not isinstance(e.get('name'), str) or not e['name']:
                raise Refused(f'roster {path}: an entry without a name')
            try:
                lock = hil_boards.lock_name(e)
                if not LOCK_NAME_RE.match(lock):
                    raise Refused(f'roster {path}: {e["name"]}: lock name {lock!r} is not a plain file name')
                e = hil_boards.resolve(e, roster=path)
            except ValueError as err:
                raise Refused(f'roster {path}: {err}')
            locks.add(lock)
            dut = set()
            _identities({'uid': e['uid'], IMAGE_UIDS: e.get(IMAGE_UIDS)}, dut)
            for uid in sorted(dut):
                if duts.setdefault(uid, lock) != lock:
                    raise Refused(f'uid {uid} names two boards: {duts[uid]} and {lock}')
            flasher = e.get('flasher') or {}
            found = set()
            _identities(e, found)
            for raw in found:
                i = identity(raw)
                if raw_of.setdefault(i, raw) != raw:
                    raise Refused(f'identities {raw_of[i]!r} and {raw!r} are one and the same to udev')
                ids.setdefault(i, set()).add(lock)
            if isinstance(flasher.get('uid'), str) and flasher['uid'].strip():
                probes.setdefault(lock, set()).add(identity(flasher['uid']))
                if flasher.get('name') == 'jlink':
                    jlinks.add(identity(flasher['uid']))
    padded = {number: j for j in sorted(jlinks) if (number := uo.jlink_number(j))}
    for i in sorted(ids):
        if (j := padded.get(uo.jlink_number(i))) and i != j:
            raise Refused(f'identities {raw_of[j]!r} and {raw_of[i]!r} are one J-Link serial (zero padding)')
    return {'locks': sorted(locks), 'identities': ids, 'jlink': padded, 'probes': probes}


def declared_probes(rosters, boards):
    """{lock: probe identity} of the boards declared under a hub (--hub-board): each a lock of the
    rosters whose entries name one probe between them; Refused naming one that is not."""
    out = {}
    for b in boards:
        if b not in rosters['locks']:
            raise Refused(f'--hub-board {b}: no board of the rosters given locks as {b}')
        probes = sorted(rosters['probes'].get(b, ()))
        if not probes:
            raise Refused(f'--hub-board {b}: no probe identity in the rosters given')
        if len(probes) > 1:
            raise Refused(f'--hub-board {b}: its entries name {len(probes)} probes ({", ".join(probes)}), '
                          f'so which one belongs under the hub is unknown')
        out[b] = probes[0]
    return out


# --- coverage ------------------------------------------------------------------------------
def _bounded(path, deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise OverBudget('coverage check over budget: subtree uninspectable')
    return uo.read_sysfs(path, min(uo.SYSFS_READ_GRACE, left))


def top(busport, scope):
    """What an operation on the busport can reach: its root port for `root`, its parent hub
    (the hub and everything under it) for `hub`, the device itself and everything under it for `target`."""
    if scope == 'root':
        return busport.split('.')[0]
    if scope == 'target':
        return busport
    if '.' not in busport:
        raise Refused(f'{busport} is on a root port: no hub above it to scope to')
    return busport.rsplit('.', 1)[0]


def _read_node(d, name, deadline, cached):
    """One device directory's {serial, udev, identity, cls, vid, pid, dev, ino} (`dev` its st_dev);
    None when it vanished mid-walk (the second walk reports the difference)."""
    try:
        st = os.stat(d + '/')
    except FileNotFoundError:
        return None
    except OSError as e:
        raise Refused(f'{name}: cannot inspect ({e.strerror})')
    cls = _bounded(os.path.join(d, 'bDeviceClass'), deadline)
    vid, pid = (_bounded(os.path.join(d, a), deadline) for a in ('idVendor', 'idProduct'))
    serial = _bounded(os.path.join(d, 'serial'), deadline)
    udev = None
    if serial is None and cached:
        bus, dev = (_bounded(os.path.join(d, a), deadline) for a in ('busnum', 'devnum'))   # lock-free
        if bus and dev and bus.isdigit() and dev.isdigit():
            udev = uo.udev_serial(int(bus), int(dev))
    ident = identity(serial) if serial else identity(udev) if udev else None
    return {'serial': serial, 'udev': udev, 'identity': ident or None, 'cls': cls, 'vid': vid, 'pid': pid,
            'dev': st.st_dev, 'ino': st.st_ino}


def walk(busport, rosters, deadline, cached=True, scope='root', hub_id=None):
    """The subtree `top(busport, scope)` heads: {name: _read_node's fields plus covered and why},
    judged against load_rosters' `rosters`. `serial` is the sysfs read; `udev` its
    record, consulted only when sysfs did not answer and `cached` allows it (admission, never
    restoration). Raises Refused on a budget overrun; the target itself must be present, and with
    `hub_id` be that declared hub (_declared_hub)."""
    root = top(busport, scope)
    nodes = {}
    for d in sorted(glob.glob(os.path.join(uo.SYS_USB_DEVICES, f'{root}*'))):
        name = os.path.basename(d)
        if ':' in name or not (name == root or name.startswith(root + '.')):
            continue
        if (n := _read_node(d, name, deadline, cached)) is not None:
            nodes[name] = n
    if time.monotonic() > deadline:
        raise OverBudget('coverage check over budget: subtree uninspectable')
    if busport not in nodes:
        raise Refused(f'no device at {busport}')
    _judge(nodes, rosters)
    if hub_id is not None:
        _declared_hub(nodes, busport, hub_id, deadline)
    return nodes


def _declared_hub(nodes, busport, hub_id, deadline):
    """The target of a `target` walk as the hub declared `hub_id` (vid:pid): class 09 and that
    VID:PID, else Refused. Its `object` is usb_recover.sh hub-authorize's token (st_dev, st_ino,
    idVendor, idProduct, busnum, devnum), and it is the one node an empty hub or a missing serial
    does not refuse; its descendants are judged as ever."""
    n = nodes[busport]
    if n['cls'] != HUB_CLASS:
        raise Refused(f'{busport} is not a hub (class {n["cls"] or "unreadable"})')
    if f'{n["vid"]}:{n["pid"]}' != hub_id:
        raise Refused(f'{busport} is {n["vid"] or "?"}:{n["pid"] or "?"}, not the declared hub {hub_id}')
    bus, dev = (_bounded(os.path.join(uo.SYS_USB_DEVICES, busport, a), deadline) for a in ('busnum', 'devnum'))
    if not (bus and dev and bus.isdigit() and dev.isdigit()):
        raise Refused(f'{busport}: busnum or devnum unreadable')
    n['object'] = (str(n['dev']), str(n['ino']), n['vid'], n['pid'], bus, dev)
    if not n['covered'] and not any(c.startswith(busport + '.') for c in nodes):
        n['covered'], n['why'] = ['declared hub'], ''


def _jlink_number(n):
    return uo.jlink_number(n['identity']) if n['vid'] == JLINK_VID and n['identity'] else None


def _judge(nodes, rosters):
    """Sets each port node's `covered` (the locks or 'hub' explaining it, None when nothing
    does) and `why`; a node already judged (a root hub) is left as it is."""
    identities, padded = rosters['identities'], rosters['jlink']
    spellings = {}
    for n in nodes.values():
        if (number := _jlink_number(n)) in padded:
            spellings.setdefault(number, set()).add(n['identity'])
    for name in sorted(nodes, key=lambda n: -n.count('.')):   # leaves first, so a hub sees its children judged
        n = nodes[name]
        if 'covered' in n:
            continue
        sn = n['identity']
        children = [c for c in nodes if c.startswith(name + '.') and c.count('.') == name.count('.') + 1]
        number = _jlink_number(n)
        if n['cls'] is None:
            n['covered'], n['why'] = None, 'class unreadable'
        elif number in padded and len(spellings[number]) > 1:
            n['covered'], n['why'] = None, (f'serials {", ".join(sorted(spellings[number]))} are one J-Link '
                                            f'serial but for zero padding')
        elif sn and sn in identities:
            n['covered'], n['why'] = sorted(identities[sn]), ''
        elif number in padded:
            n['covered'], n['why'] = sorted(identities[padded[number]]), ''
        elif n['cls'] == HUB_CLASS and children and all(nodes[c]['covered'] for c in children):
            n['covered'], n['why'] = ['hub'], ''
        elif n['cls'] == HUB_CLASS and not children:
            n['covered'], n['why'] = None, 'empty hub, nothing identifies it'
        elif n['cls'] == HUB_CLASS:
            n['covered'], n['why'] = None, 'hub with an uncovered child'
        elif sn is None:
            n['covered'], n['why'] = None, 'no identity: serial unreadable or absent, none recorded by udev'
        else:
            n['covered'], n['why'] = None, f'serial {n["serial"] or n["udev"]} matches no roster identity'
    return nodes


def shown(n):
    return n['serial'] or (f'{n["udev"]} (udev)' if n['udev'] else '-')


def snapshot(nodes):
    return {name: (n['identity'], n['ino'], n.get('object')) for name, n in nodes.items()}


def _carries(n, ident, rosters):
    """Whether node `n`'s identity is `ident`, or, on a SEGGER node, a roster J-Link's number
    spelled with other zero padding (as _judge covers it)."""
    match = uo.jlink_serial_match(ident, n['identity']) if n['identity'] else None
    return match == 'exact' or (match == 'padded' and n['vid'] == JLINK_VID
                                and uo.jlink_number(ident) in rosters['jlink'])


def probe_nodes(probe, nodes, busport, rosters):
    """Every node below `busport` that carries the probe identity `probe`."""
    return sorted(name for name, n in nodes.items() if name != busport and _carries(n, probe, rosters))


def gaps(nodes):
    return [f'{name}: {n["why"]}' for name, n in sorted(nodes.items()) if not n['covered']]


def check(busport, rosters, budget, scope='root', hub_id=None):
    """Two walks within one budget; returns the nodes or raises Refused naming every gap."""
    deadline = time.monotonic() + budget
    first = walk(busport, rosters, deadline, scope=scope, hub_id=hub_id)
    second = walk(busport, rosters, deadline, scope=scope, hub_id=hub_id)
    if snapshot(first) != snapshot(second):
        raise Refused('the subtree changed during the check')
    bad = gaps(second)
    if bad:
        raise Refused(f'uncovered under {SCOPE_NAME[scope]} {top(busport, scope)}:\n  ' + '\n  '.join(bad))
    return second


def describe(rosters, nodes):
    lines = [f'locks ({len(rosters["locks"])}): ' + ' '.join(rosters['locks'])]
    for name, n in sorted(nodes.items()):
        lines.append(f'  {name}: serial {shown(n)} -> {",".join(n["covered"])}')
    return '\n'.join(lines)


def target_refusal(verb, busport, n):
    """Why `run` refuses the covered node `n` at `busport` as the target of root-cycle or hub-cycle, or ''."""
    if n['identity'] is None:
        return f'{busport} has no serial, in sysfs or recorded by udev, to bind the command to'
    if verb == 'hub-cycle' and n['cls'] == HUB_CLASS:
        return f'{busport} is a hub: hub-cycle cycles a leaf only'
    return ''


def describe_target(verb, busport, rosters, nodes):
    """Whether `run <verb>` takes the checked busport, else the probes' busports under it to pass instead."""
    n = nodes[busport]
    if why := target_refusal(verb, busport, n):
        probes = sorted({name for ids in rosters['probes'].values() for p in ids
                         for name in probe_nodes(p, nodes, busport, rosters) if name.startswith(busport + '.')})
        why += "; pass the probe's own busport" + (f' ({", ".join(probes)})' if probes else '')
    elif verb == 'hub-cycle' and n['serial'] is None:       # usb_recover.sh refuses it, before any write
        why = 'its serial does not answer in sysfs'
    return f'run {verb} {busport}: ' + (f'refused, {why}' if why else 'a valid target')


def describe_probes(probes, nodes, busport, rosters):
    return '\n'.join(f'  declared {lock}: probe {p} at {", ".join(probe_nodes(p, nodes, busport, rosters)) or "none"}'
                     for lock, p in sorted(probes.items()))


def describe_controller(addr, state, rosters, nodes):
    locks = host_locks(rosters)
    extra = sorted(set(locks) - set(rosters['locks']))
    ids = state['ids']
    lines = [f'controller {addr}: {ids["vendor"]}:{ids["device"]} subsystem {ids["subsystem_vendor"]}:'
             f'{ids["subsystem_device"]} class {ids["class"]}, driver {state["driver"] or "none"}',
             f'locks ({len(locks)}): ' + ' '.join(locks)]
    if extra:
        lines.append('  of them in no roster given: ' + ' '.join(extra))
    for name, n in sorted(nodes.items()):
        lines.append(f'  {name} ({n["key"]}): serial {shown(n)} -> {",".join(n["covered"])}')
    return '\n'.join(lines)


# --- processes -----------------------------------------------------------------------------
def survivors(pgid):
    """Live descendants after the command was reaped, as [{pid, start}] by pid: our remaining children
    (orphans reparent to a subreaper) plus anything still in the command's process group."""
    me, group = str(os.getpid()), str(pgid)
    found = []
    for p in os.listdir(uo.PROC_ROOT):
        st = uo._proc_stat(p) if p.isdigit() else None
        if st and st[1] not in ('Z', 'X') and (st[3] == me or st[4] == group):
            found.append({'pid': int(p), 'start': st[2]})
    # confirmed once more: a blocker must not rest on a process that was already leaving
    return sorted((h for h in found if uo.proc_holds(h)), key=lambda h: h['pid'])


def require_helper_verb(verb):
    """Refused unless the helper `run` starts lists `verb` in its read-only `verbs` (an older copy
    prints its usage, exit 2). Asked before any lock, and before this process is a subreaper that
    would adopt what a timed-out sudo leaves."""
    argv = ['sudo', '-n', RECOVER_SCRIPT, 'verbs']
    shown_argv = ' '.join(argv)
    try:
        r = hil_process.run_cmd(argv, timeout=VERBS_WAIT, split_stderr=True, quiet=True, reap_grace=VERBS_REAP)
    except OSError as e:
        raise Refused(f'cannot start `{shown_argv}`: {e}; nothing locked or run') from None
    if r.returncode == 124:
        raise Refused(f'`{shown_argv}` did not end within {VERBS_WAIT:g} s; nothing locked or run')
    if r.returncode == 2 or (r.returncode == 0 and verb not in r.stdout.splitlines()):
        raise Refused(f'{RECOVER_SCRIPT} has no {verb} verb: it needs refreshing through hil-farm-setup; '
                      f'nothing locked or run')
    if r.returncode != 0:
        said = r.stderr.strip().splitlines()[-1:]
        raise Refused(f'`{shown_argv}` failed (exit {r.returncode}{": " + said[0] if said else ""}): sudo or '
                      f'the helper did not answer; nothing locked or run')


def _subreaper():
    try:
        hil_process.become_subreaper()
    except OSError as e:
        raise Refused(str(e))


# --- reservation ---------------------------------------------------------------------------
class Reservation:
    """The locks of one run, its records, its host fence and the signal policy per phase, in the
    keeper. `forward` False keeps every signal from the command: a controller rebind cut between
    its unbind and bind would strand the controller."""

    def __init__(self, locks, reason, chan, forward=True, admission=None):
        self.locks, self.reason, self.forward, self.admission = locks, reason, forward, admission
        self.chan, chan.res = chan, self
        self.token = secrets.token_hex(8)
        self._own = {}
        self.handles = []
        self.phase = 'pre'          # pre -> spawn -> command -> post
        self.pgid = None
        self.noted = []
        self.deferred = []
        self.retained = False
        self.detail, self.receipts, self.unlogged, self.unmarked = '', [], {}, []

    def install_signals(self):
        for s in HANDLED_SIGNALS:
            signal.signal(s, self._on_signal)

    def _on_signal(self, signum, _):
        if self.phase == 'spawn':        # the group is not known yet: run() replays it
            self.deferred.append(signum)
            return
        name = signal.Signals(signum).name
        if self.phase == 'pre':          # nothing mutated yet: give the locks back and stop
            if why := self.release():
                _say(f'hil_reserve: {why}')
            self.chan.exit(130)
            os._exit(130)
        if self.phase == 'command' and self.forward and signum != signal.SIGHUP:
            try:
                os.killpg(self.pgid, signum)
                self.noted.append(f'{name} forwarded')
            except PermissionError:
                self.noted.append(f'{name} could not be delivered (EPERM)')
            except ProcessLookupError:
                pass
            return
        self.noted.append(f'{name} ignored during {self.phase}')

    def refuse(self, text):
        """Give everything back and raise Refused(text), naming a fence that stayed."""
        why = self.release()
        raise Refused(text + (f'; {why}' if why else ''))

    def acquire(self):
        try:
            self._own = {'tool': 'hil_reserve', **hil_lock.holder_fields(self.token, self.locks)}
        except (OSError, ValueError) as e:
            self.refuse(f'holder fields: {e}')
        try:
            for lock in self.locks:
                self.handles.append(hil_lock.take_board_lock(lock, self.reason, protected=True, **self._own))
        except (hil_lock.BoardLocked, hil_lock.LockUnavailable, ValueError) as e:
            self.refuse(f'{lock}: {e}')

    def arm(self):
        """Before the command: the fence outlives a keeper killed while a descendant may still
        change the rig."""
        try:
            hil_lock.arm_fence(self._fence('command'))
        except OSError as e:
            self.refuse(f'host fence not written: {e}')

    def _fence(self, phase, survivors=()):
        return {'token': self.token, 'pid': os.getpid(), 'start': self._own['start'], 'phase': phase,
                'survivors': list(survivors)}

    def unfence(self) -> str:
        """Clear our host fence; why it could not be, or ''."""
        try:
            hil_lock.clear_fence(self.token)
        except OSError as e:
            return f'host fence not cleared: {e}; every lock on the host refuses until it reboots'
        return ''

    def release(self) -> str:
        """Every lock back, the fence first while the flocks still exclude; why the fence stayed, or ''."""
        why = self.unfence()
        self.drop()
        return why

    def drop(self):
        """Every lock back and admission last, the fence already cleared."""
        for fh in self.handles:
            try:
                hil_lock.release_board_lock(fh)
            except OSError:
                pass
        self.handles = []
        self._open_admission()

    def _open_admission(self):
        """Last, once every lock is given back: new lock names are admitted again."""
        if self.admission is not None:
            try:
                self.admission.close()
            except OSError:
                pass
            self.admission = None

    def run(self, argv, bound=None):
        """argv in its own process group once the foreground gave its go; returns its exit code,
        or None once it outran `bound` seconds (it is left running, never signalled). No go, or a
        command that cannot be started, mutated nothing: the reservation is released and Refused
        raised."""
        if not self.chan.ready():
            self.refuse(f'no go from the foreground within {ACK_WAIT:g} s (gone or stopped): nothing run, '
                        f'locks released')
        # a signal that lands while the child is being spawned waits until its group is known:
        # any thread may take it, but its handler runs here and the 'spawn' phase defers it
        # (glibc blocks every signal around posix_spawn's clone, so the spawn is never
        # interrupted); the child itself starts unblocked, so its traps see a forwarded signal
        self.phase = 'spawn'
        try:
            try:
                pid = os.posix_spawnp(argv[0], argv, os.environ, setpgroup=0, setsigmask=(),
                                      setsigdef=SPAWN_SIGDEF)
            except OSError as e:
                self.phase = 'pre'
                self.refuse(f'cannot start {argv[0]}: {e}')
            self.pgid = pid
            self.phase = 'command'
        finally:
            deferred, self.deferred = self.deferred, []
            for signum in deferred:
                self._on_signal(signum, None)
        start = time.monotonic()
        next_progress = start + PROGRESS_EVERY
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                break
            if bound is not None and time.monotonic() - start >= bound:
                self.phase = 'post'
                return None
            if time.monotonic() >= next_progress:
                next_progress += PROGRESS_EVERY
                try:
                    print(f'hil_reserve: {os.path.basename(argv[2])} still running', flush=True)
                except (OSError, ValueError):
                    pass    # a lost reader never abandons a running mutation
            time.sleep(WAIT_POLL)
        self.phase = 'post'
        return os.waitstatus_to_exitcode(status)    # a signal death stays negative, as Popen's

    def end_blocked(self, problems, receipts=()) -> int:
        """A blocker: named on both streams, logged on every board (hil_lock.end_failed, with
        `receipts`), and every lock released; returns the exit status, 1. A log or output failure
        is reported where possible and never keeps a lock."""
        detail = '; '.join(problems)
        errors = hil_lock.end_failed(dict(zip(self.locks, self.handles)), self.reason, detail=detail,
                                     receipts=receipts, tool='hil_reserve', token=self.token)
        self.handles = []
        self._open_admission()
        unlogged = '; '.join(f'{b}: {", ".join(e)}' for b, e in sorted(errors.items()))
        _say(f'hil_reserve: BLOCKER token {self.token} pid {os.getpid()}: {detail}; restoration not established; '
             f"released {len(self.locks)} lock(s), the blocker logged in each board's cleanup log"
             + (f' (not logged: {unlogged})' if unlogged else ''), both=True)
        return 1

    def retain(self, problems, receipts, left) -> int:
        """A blocker that keeps the host (descendants alive, `left` as survivors() confirmed them, or a
        fence not cleared): logged on every board with its flock kept, every record made a cleanup
        holder once, so a taker refuses at once (RecoveryBlocked), and the fence's phase `survivors`,
        naming `left`. Returns 1."""
        self.retained, self.detail, self.receipts = True, '; '.join(problems), receipts
        for lock, fh in zip(self.locks, self.handles):
            try:
                hil_lock.log_held_failure(lock, fh, self.reason, detail=self.detail, receipts=receipts,
                                          tool='hil_reserve', token=self.token)
            except (OSError, TimeoutError, TypeError, ValueError) as e:
                self.unlogged[lock] = f'cleanup log not written: {e}'
        self.unmarked = self._mark(self.locks)
        try:
            hil_lock.arm_fence(self._fence('survivors', left))
        except OSError:
            pass        # still `command`: no release before `ended` either way
        notes = [f'not logged: {b}: {e}' for b, e in sorted(self.unlogged.items())]
        notes += [f'record not rewritten, retried: {b}' for b in self.unmarked]
        _say(f'hil_reserve: BLOCKER token {self.token} pid {os.getpid()}: {self.detail}; restoration not '
             f'established; holding {len(self.locks)} lock(s), lock admission and the host fence until '
             f'`hil_lock.py release --token {self.token}` once its descendants ended, the blocker logged in each '
             f"board's cleanup log" + (f' ({"; ".join(notes)})' if notes else ''), both=True)
        return 1

    def _mark(self, locks) -> list:
        """The records of `locks` made cleanup holders; the locks whose rewrite failed."""
        failed = []
        for lock, fh in zip(self.locks, self.handles):
            if lock in locks:
                try:
                    hil_lock.write_record(fh, self.reason, **self._own, **{hil_lock.CLEANUP_OWED: True},
                                          role=hil_lock.CLEANUP_ROLE, detail=self.detail)
                except OSError:
                    failed.append(lock)
        return failed

    def keep_until_released(self) -> int:
        """After the exit status went out: reap until no descendant is left, publish `ended`, then
        wait for SIGUSR1 from release_token; a release that fails publishes again. Returns 0 once
        released."""
        while True:
            hil_process.reap_all()
            self._publish_ended()
            signal.sigwaitinfo({signal.SIGUSR1})
            if self._release_retained():
                return 0

    def _publish_ended(self):
        """Every record a cleanup holder and the fence `ended`, retried with backoff while
        everything is kept; a release request before that is dropped."""
        delay = PUBLISH_RETRY[0]
        while True:
            while signal.sigtimedwait({signal.SIGUSR1}, 0) is not None:
                pass
            if self.unmarked:
                self.unmarked = self._mark(self.unmarked)
            try:
                hil_lock.arm_fence(self._fence('ended'))
            except OSError:
                pass
            else:
                if not self.unmarked:
                    return
            time.sleep(delay)
            delay = min(delay * 2, PUBLISH_RETRY[1])

    def _release_retained(self) -> bool:
        if not hil_process.reap_until(time.monotonic()):
            return False                          # a child again: never released on it
        logged = [(lock, fh) for lock, fh in zip(self.locks, self.handles) if lock not in self.unlogged]
        for _, fh in logged:
            hil_lock.clear_record(fh)             # contention from here: a taker waits rather than refuses
        if self.unfence():
            self.unmarked = self._mark([lock for lock, _ in logged])
            return False
        for _, fh in logged:
            try:
                fh.close()
            except OSError:
                pass
        if self.unlogged:      # their failure logged now, or kept in the record for the next take
            hil_lock.end_failed({b: fh for b, fh in zip(self.locks, self.handles) if b in self.unlogged},
                                self.reason, detail=self.detail, receipts=self.receipts, tool='hil_reserve',
                                token=self.token)
        self.handles = []
        self._open_admission()
        return True


def _say(text, both=False):
    """`text` on stdout (and stderr with `both`); a lost reader never stops the keeper."""
    for stream in (sys.stdout, sys.stderr) if both else (sys.stdout,):
        try:
            print(text, file=stream, flush=True)
        except (OSError, ValueError):
            pass


def _not_back(label, n, got):
    """Why the node `n` (pre-operation) is not back as `got` (its fresh sysfs look), or None."""
    if got is None:
        return f'{label} (serial {shown(n)}) not back: absent'
    if n['identity'] is None:
        # a hub without a serial stays without one
        return f'{label} (no serial) not back: serial {got["serial"]}' if got['serial'] is not None else None
    if got['serial'] is None:
        return f'{label} (serial {shown(n)}) not back: serial unreadable'
    if identity(got['serial']) != n['identity']:
        return f'{label} (serial {shown(n)}) not back: serial {got["serial"]}'
    return None


def restoration_gaps(before, busport, rosters, deadline, scope='root'):
    """What keeps the subtree from counting as back: coverage from a fresh sysfs-only walk,
    every pre-operation node present with a readable serial matching its identity, and
    nothing new."""
    try:
        after = walk(busport, rosters, deadline, cached=False, scope=scope)
    except OverBudget:
        raise
    except Refused as e:                  # the target itself absent, or a node uninspectable: a gap, looked at again
        return [str(e)]
    problems = gaps(after)
    problems += [p for name, n in sorted(before.items()) if (p := _not_back(name, n, after.get(name)))]
    problems += [f'{name}: new node (serial {shown(after[name])})' for name in sorted(set(after) - set(before))]
    return problems


def hub_gaps(before, busport, hub_id, probes, rosters, deadline):
    """What keeps the declared hub from counting as back (module docstring, Target hub), from a
    fresh sysfs-only walk; `probes` is declared_probes'."""
    try:
        after = walk(busport, rosters, deadline, cached=False, scope='target', hub_id=hub_id)
    except OverBudget:
        raise
    except Refused as e:                  # absent, not that hub, or a node uninspectable: a gap, looked at again
        return [str(e)]
    problems = []
    was, now = before[busport]['object'], after[busport]['object']
    if now[:2] != was[:2]:
        problems.append(f'{busport}: not the hub checked (st_dev:st_ino {now[0]}:{now[1]}, was {was[0]}:{was[1]})')
    authorized = _bounded(os.path.join(uo.SYS_USB_DEVICES, busport, 'authorized'), deadline)
    if authorized != '1':
        problems.append(f'{busport}: authorized reads {authorized or "nothing"}, not 1')
    problems += gaps(after)
    for name, n in sorted(before.items()):
        if name == busport:
            continue
        got = after.get(name)
        if got and got['serial'] is not None and n['identity'] and n['vid'] == JLINK_VID \
                and _carries(got, n['identity'], rosters):
            continue                      # one J-Link either side, padded or not; anything else is _not_back's
        if p := _not_back(name, n, got):
            problems.append(p)
        elif n['identity'] is None and (got['cls'], got['vid'], got['pid']) != (n['cls'], n['vid'], n['pid']):
            problems.append(f'{name} (no serial) not back: class {got["cls"]} {got["vid"]}:{got["pid"]}, '
                            f'was class {n["cls"]} {n["vid"]}:{n["pid"]}')
    for lock, probe in sorted(probes.items()):
        found = probe_nodes(probe, after, busport, rosters)
        if len(found) != 1:
            problems.append(f'{lock}: probe {probe} ' + (f'on several nodes: {", ".join(found)}' if found
                                                         else f'not under {busport}'))
    return problems


# --- controller ----------------------------------------------------------------------------
def controller_state(addr, deadline):
    """The PCI function's {ids, driver}: `ids` its PCI_IDENTITY attributes, `driver` the bound
    driver's name or None. Refused when it is absent, unreadable or not a USB controller."""
    d = os.path.join(SYS_PCI_DEVICES, addr)
    if not os.path.isdir(d):
        raise Refused(f'no such pci device: {addr}')
    ids = {a: _bounded(os.path.join(d, a), deadline) for a in PCI_IDENTITY}
    if None in ids.values():
        raise Refused(f'{addr}: ' + ', '.join(a for a, v in ids.items() if v is None) + ' unreadable')
    if not ids['class'].startswith(USB_CONTROLLER_CLASS):
        raise Refused(f'{addr} is not a USB controller (class {ids["class"]})')
    try:
        driver = os.path.basename(os.readlink(os.path.join(d, 'driver')))
    except FileNotFoundError:
        driver = None
    except OSError as e:
        raise Refused(f'{addr}: driver unreadable ({e.strerror})')
    return {'ids': ids, 'driver': driver}


def controller_walk(addr, rosters, deadline, cached=True):
    """Every bus the controller owns, as walk's nodes under their sysfs names, each with a
    `key` that survives a renumbering: its root hub's speed and its port path (`480M-2.7`
    for 17-2.7 under a 480 Mbps usb17). Root hubs are nodes too, covered by the controller."""
    d = os.path.join(SYS_PCI_DEVICES, addr)
    try:
        entries = sorted(os.listdir(d))
    except FileNotFoundError:
        raise Refused(f'no such pci device: {addr}') from None
    except OSError as e:
        raise Refused(f'{addr}: cannot inspect ({e.strerror})')
    nodes, speeds = {}, {}
    for root in entries:
        if not (m := ROOT_HUB_RE.match(root)):
            continue
        try:
            ino = os.stat(os.path.join(d, root) + '/').st_ino
        except FileNotFoundError:
            continue
        except OSError as e:
            raise Refused(f'{root}: cannot inspect ({e.strerror})')
        speed = _bounded(os.path.join(d, root, 'speed'), deadline)
        if not speed:
            raise Refused(f'{root}: speed unreadable, so its bus cannot be told apart across a renumbering')
        if speed in speeds:
            raise Refused(f'{speeds[speed]} and {root} are both {speed} Mbps root hubs of {addr}: '
                          'their buses cannot be told apart across a renumbering')
        speeds[speed] = root
        nodes[root] = {'serial': None, 'udev': None, 'identity': None, 'cls': HUB_CLASS, 'vid': None, 'pid': None,
                       'ino': ino, 'key': f'{speed}M', 'covered': ['controller'], 'why': ''}
        bus = m.group(1)
        for dev in sorted(glob.glob(os.path.join(uo.SYS_USB_DEVICES, f'{bus}-*'))):
            name = os.path.basename(dev)
            if not uo.BUSPORT_RE.match(name) or name.split('-')[0] != bus:
                continue
            if (n := _read_node(dev, name, deadline, cached)) is not None:
                nodes[name] = dict(n, key=f'{speed}M-{name.split("-", 1)[1]}')
    if time.monotonic() > deadline:
        raise OverBudget('coverage check over budget: controller uninspectable')
    return _judge(nodes, rosters)


def check_controller(addr, rosters, budget, verb=None):
    """The controller's state and two walks of its buses within one budget; returns (state,
    nodes) or raises Refused naming every gap. A verb also needs the driver state it acts on."""
    deadline = time.monotonic() + budget
    state = controller_state(addr, deadline)
    if verb == 'pci-rebind' and state['driver'] is None:
        raise Refused(f'no driver bound to {addr}: pci-bind attaches one')
    if verb == 'pci-bind' and state['driver'] is not None:
        raise Refused(f'{addr} already has a driver bound ({state["driver"]})')
    first = controller_walk(addr, rosters, deadline)
    second = controller_walk(addr, rosters, deadline)
    if snapshot(first) != snapshot(second) or controller_state(addr, deadline) != state:
        raise Refused('the controller changed during the check')
    bad = gaps(second)
    if bad:
        raise Refused(f'uncovered on controller {addr}:\n  ' + '\n  '.join(bad))
    return state, second


def host_locks(rosters):
    """Every roster's locks and every lock name already on the host: a dead controller hides
    the boards it reaches, so no topology can show a roster missing from the list."""
    try:
        return sorted(set(rosters['locks']) | set(hil_lock.lock_names()))
    except OSError as e:
        raise Refused(f'{hil_lock.BOARD_LOCK_DIR}: {e}')


def bus_map(before, after):
    """'17 -> 1 (480M), 18 -> 2 (5000M)': each root hub's bus before the operation and now,
    `-` for none before, `gone` for none now."""
    def buses(nodes):
        return {n['key']: name[len('usb'):] for name, n in nodes.items() if ROOT_HUB_RE.match(name)}
    was, now = buses(before), buses(after)
    return ', '.join(f'{was.get(k, "-")} -> {now.get(k, "gone")} ({k})'
                     for k in sorted(set(was) | set(now), key=lambda k: (len(k), k)))   # 480M before 5000M


def controller_gaps(state, before, addr, rosters, deadline, seen):
    """What keeps the controller from counting as back: its PCI identity unchanged, a driver
    bound (pci-rebind: the same one), a bus registered, every pre-operation node back under
    its key, and everything now on its buses covered. A node new since is no gap when
    covered: a dead controller's fixtures come back with it. With no device before, the buses
    must also be unchanged for CONTROLLER_SETTLE s. `seen['after']` keeps the last complete walk."""
    try:
        now = controller_state(addr, deadline)
    except OverBudget:
        raise
    except Refused as e:
        seen.pop('settle', None)                  # an unreadable look breaks the unchanged run
        return [str(e)]
    problems = []
    if now['ids'] != state['ids']:
        problems.append(f'{addr}: PCI identity changed: ' + ', '.join(
            f'{a} {state["ids"][a]} -> {now["ids"][a]}' for a in PCI_IDENTITY if now['ids'][a] != state['ids'][a]))
    if now['driver'] is None:
        seen.pop('settle', None)
        return problems + [f'{addr}: no driver bound (stranded; pci-bind attaches one)']
    if state['driver'] is not None and now['driver'] != state['driver']:
        problems.append(f'{addr}: bound to {now["driver"]}, was {state["driver"]}')
    try:
        after = controller_walk(addr, rosters, deadline, cached=False)
    except OverBudget:
        raise
    except Refused as e:
        seen.pop('settle', None)
        return problems + [str(e)]
    seen['after'] = after
    if not any(ROOT_HUB_RE.match(name) for name in after):
        problems.append(f'{addr}: no bus registered')
    problems += gaps(after)
    by_key = {n['key']: n for n in after.values()}
    problems += [p for name, n in sorted(before.items())
                 if (p := _not_back(f'{name} ({n["key"]})', n, by_key.get(n['key'])))]
    if all(ROOT_HUB_RE.match(name) for name in before):
        # nothing to wait for by name: the first root-hub-only look would pass before any device enumerated
        snap, now_t = snapshot(after), time.monotonic()
        if seen.get('settle', (None,))[0] != snap:
            seen['settle'] = (snap, now_t)
        if (steady := now_t - seen['settle'][1]) < CONTROLLER_SETTLE:
            problems.append(f'{addr}: buses unchanged for {steady:.1f} of {CONTROLLER_SETTLE:g} s')
    return problems


# --- run -----------------------------------------------------------------------------------
def _reserve(rosters, reason, chan, forward=True):
    """The Reservation of every lock on the host (host_locks), taken with lock admission closed,
    so no lock name is created until it ends (by a taker running this hil_lock)."""
    try:
        hil_lock.ensure_lock_files(rosters['locks'])     # before admission closes, which refuses even our creates
        admission = hil_lock.close_admission()
    except (hil_lock.BoardLocked, hil_lock.LockUnavailable, OSError) as e:
        raise Refused(f'lock admission: {e}')
    try:
        locks = host_locks(rosters)
    except Refused:
        admission.close()
        raise
    return Reservation(locks, reason, chan, forward=forward, admission=admission)


def _hold(res, rosters, recheck):
    """Take every lock, then `recheck()` (raising Refused) and refuse a lock name created
    meanwhile, before anything is mutated; show each board's open cleanup failures and arm the
    host fence."""
    res.install_signals()
    res.acquire()
    try:
        recheck()
        if created := sorted(set(host_locks(rosters)) - set(res.locks)):     # by a helper older than ADMISSION
            raise Refused('lock(s) created during the hold, so not held: ' + ' '.join(created))
    except Refused:
        res.release()
        raise
    for lock, fh in zip(res.locks, res.handles):
        if failures := fh.cleanup_failures:
            more = f' ({len(failures) - 1} earlier still open)' if len(failures) > 1 else ''
            print(f'hil_reserve: {lock}: an earlier task\'s cleanup failed: {hil_lock.failure_text(failures[-1])}{more}',
                  flush=True)
    res.arm()


def _holding(res, rosters, argv):
    extra = sorted(set(res.locks) - set(rosters['locks']))
    print('hil_reserve: holding ' + ' '.join(res.locks)
          + (f'\nhil_reserve: of them in no roster given: {" ".join(extra)}' if extra else '')
          + '\nhil_reserve: ' + ' '.join(argv), flush=True)


def _outcome(res, verb, argv, rc, budget, unchanged, look, failed_note=None):
    """After the command, once no descendant is left (ECHILD within one budget): exit 0 with
    every lock released when it exited 0 and `look(deadline)` (restoration gaps, retried for
    another budget) found none; Refused when it refused before writing (exit 3) and `unchanged()`
    holds; else the blocker, a failed exit followed by `failed_note(rc)` when given, which
    releases. A descendant still alive after that budget, or a fence that cannot be cleared,
    retains the reservation instead (Reservation.retain), after one look at most."""
    ended = hil_process.reap_until(time.monotonic() + budget)
    deadline = time.monotonic() + budget      # one deadline for everything that follows
    problems, unproven, left = [], [], []
    if rc is None:
        problems.append(f'command still running after {CONTROLLER_COMMAND_BUDGET:g} s')
    elif rc != 0:
        problems.append(f'command exited {rc}')
        if failed_note and (note := failed_note(rc)):
            problems.append(note)
    if not ended:
        left = survivors(res.pgid)
        problems.append(f'surviving pids {[s["pid"] for s in left]}')
        # a survivor has no receipt to recheck: the marker keeps its logged failure open (resolve_restored)
        unproven.append({'unrecheckable': argv, 'survivors': left})
    refused = False
    if rc == REFUSED_UNWRITTEN and ended and not res.noted:
        # the script refused before its first write: proven only if what it reaches is unchanged
        try:
            refused = unchanged()
        except Refused:
            pass
    if not refused:
        try:
            gaps_left = look(deadline)
        except OverBudget as e:
            gaps_left = [str(e)]
        while ended and gaps_left and (remaining := deadline - time.monotonic()) > 0:
            time.sleep(min(RESTORE_POLL, remaining))
            try:
                gaps_left = look(deadline)
            except OverBudget:
                break                                   # mid-look: the last complete look stands
        if gaps_left:
            gaps_left.append(f'not restored within {budget:g} s' if ended else 'not restored')
        problems += gaps_left
    problems = res.noted + problems       # noted last: a signal can land during the reconciliation
    if not ended:
        return res.retain(problems, unproven, left)
    if why := res.unfence():
        return res.retain(problems + [why], unproven, left)
    if refused:
        res.drop()
        raise Refused(f'{verb} refused before writing anything (its message above); locks released')
    if problems:
        return res.end_blocked(problems, unproven)
    res.drop()
    return 0


def cmd_run_port(args, chan):
    scope, busport = VERB_SCOPE[args.verb], args.target
    rosters = load_rosters(args.roster)
    hub = scope == 'target'
    if hub:
        probes = declared_probes(rosters, args.hub_board)
        require_helper_verb(args.verb)
    nodes = check(busport, rosters, args.budget, scope, args.hub_id)
    if not hub and (why := target_refusal(args.verb, busport, nodes[busport])):
        raise Refused(why)
    _subreaper()
    res = _reserve(rosters, args.reason, chan)
    seen = {}

    def recheck():
        seen['again'] = check(busport, rosters, args.budget, scope, args.hub_id)
        if snapshot(seen['again']) != snapshot(nodes):
            raise Refused('the subtree changed between the check and the hold')
    _hold(res, rosters, recheck)
    target = seen['again'][busport]   # the latest look: a raw sysfs serial over the udev form the script would refuse
    bind = ':'.join(target['object']) if hub else target['serial'] or target['udev']
    argv = ['sudo', '-n', RECOVER_SCRIPT, args.verb, busport, bind]
    _holding(res, rosters, argv)
    rc = res.run(argv)
    if hub:
        def look(deadline):
            return hub_gaps(nodes, busport, args.hub_id, probes, rosters, deadline)
    else:
        def look(deadline):
            return restoration_gaps(nodes, busport, rosters, deadline, scope)
    status = _outcome(res, args.verb, argv, rc, args.budget,
                      lambda: snapshot(check(busport, rosters, args.budget, scope, args.hub_id)) == snapshot(nodes),
                      look)
    if status == 0:
        back = f'{len(set(probes.values()))} declared probe(s)' if hub else f'{len(nodes)} node(s)'
        print(f'hil_reserve: released {len(res.locks)} lock(s); {back} back under {SCOPE_NAME[scope]} '
              f'{top(busport, scope)}')
    return status


def cmd_run_controller(args, chan):
    addr = args.target
    rosters = load_rosters(args.roster)
    state, nodes = check_controller(addr, rosters, args.budget, args.verb)
    floor = CONTROLLER_SETTLE + RESTORE_POLL
    if all(ROOT_HUB_RE.match(name) for name in nodes) and args.budget < floor:
        raise Refused(f'--budget {args.budget:g} s is under {floor:g} s: with no device on its buses before, '
                      f'{addr} counts as back only once they look the same for {CONTROLLER_SETTLE:g} s')
    _subreaper()
    res = _reserve(rosters, args.reason, chan, forward=False)

    def unchanged():
        again_state, again = check_controller(addr, rosters, args.budget, args.verb)
        return again_state == state and snapshot(again) == snapshot(nodes)

    def recheck():
        if not unchanged():
            raise Refused('the controller changed between the check and the hold')
    _hold(res, rosters, recheck)
    argv = ['sudo', '-n', RECOVER_SCRIPT, args.verb, addr, *([args.driver] if args.driver else [])]
    _holding(res, rosters, argv)
    rc = res.run(argv, bound=CONTROLLER_COMMAND_BUDGET)
    seen = {}

    def stale_helper(rc):
        """An exit 1 with nothing changed is what a helper older than its pci exit 3 gives for a
        refusal before its first write: still a blocker, since nothing proves which it was. A pci-bind
        with a bind file to write reached that write in either helper, so its exit 1 is the bind's."""
        if args.verb == 'pci-bind' and any(os.path.exists(os.path.join(SYS_PCI_DRIVERS, d, 'bind'))
                                           for d in ([args.driver] if args.driver else PCI_BIND_DRIVERS)):
            return None
        try:
            same = rc == 1 and unchanged()
        except Refused:
            same = False
        return (f'the controller is unchanged: if {RECOVER_SCRIPT} predates exit 3 for pci refusals '
                f'(agentrc#236; refresh the root-owned copy with hil-farm-setup), this was a refusal '
                f'before its first write') if same else None
    status = _outcome(res, args.verb, argv, rc, args.budget, unchanged,
                      lambda deadline: controller_gaps(state, nodes, addr, rosters, deadline, seen), stale_helper)
    if 'after' in seen:
        print(f'hil_reserve: controller {addr} buses: {bus_map(nodes, seen["after"]) or "none"}; '
              're-derive every busport on them', flush=True)
    if status == 0:
        print(f'hil_reserve: released {len(res.locks)} lock(s); controller {addr} back, '
              f'{len(seen["after"])} node(s) on its buses')
    return status


# --- keeper --------------------------------------------------------------------------------
class Channel:
    """The keeper's side of its foreground: ready() asks for the go before the command starts,
    exit(code) reports the status the foreground exits with, once. A foreground gone gives no
    go and takes no report."""

    def __init__(self, status_fd, ack_fd):
        self.status_fd, self.ack_fd, self.res = status_fd, ack_fd, None

    def _send(self, text) -> bool:
        try:
            os.write(self.status_fd, text.encode())
        except OSError:
            return False
        return True

    def ready(self) -> bool:
        if not self._send('ready\n'):
            return False
        try:
            go = bool(select.select([self.ack_fd], [], [], ACK_WAIT)[0]) and os.read(self.ack_fd, 1) == b'1'
        except OSError:
            go = False
        os.close(self.ack_fd)
        return go

    def exit(self, code) -> None:
        if self.status_fd is None:
            return
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except (OSError, ValueError):
                pass
        self._send(f'exit {code}\n')
        fd, self.status_fd = self.status_fd, None
        try:
            os.close(fd)
        except OSError:
            pass


def _keeper_exit(chan, run):
    """Exit with run()'s code, a failure reported to the foreground: never back into its frames."""
    code = 1
    try:
        code = run()
    except BaseException:
        try:
            os.write(2, traceback.format_exc().encode(errors='replace'))
            chan.exit(1)
        except BaseException:
            pass
    finally:
        os._exit(code)


def _start_keeper(args, argv, status_fd, ack_fd, out_fd, err_fd, close, unblock):
    """The forked keeper: its own session, /dev/null as stdin and the foreground's spool files as
    stdout and stderr; exec'd afresh when it started with one of hil_lock.ENV_DROP, as the hold
    holder is. Never returns."""
    chan = Channel(status_fd, ack_fd)

    def run():
        for fd in close:
            os.close(fd)
        os.setsid()
        devnull = os.open(os.devnull, os.O_RDONLY)
        for src, dst in ((devnull, 0), (out_fd, 1), (err_fd, 2)):
            os.dup2(src, dst)
        for fd in (devnull, out_fd, err_fd):
            os.close(fd)
        if hil_lock._starts_scoped():
            hil_lock.exec_fresh('agentrc_hil_reserve', os.path.abspath(__file__), 'keeper_main',
                                [hil_lock.BOARD_LOCK_DIR, status_fd, ack_fd, sorted(int(s) for s in unblock), argv],
                                (status_fd, ack_fd))
        return _keep(args, chan, unblock)
    _keeper_exit(chan, run)


def keeper_main(lock_dir, status_fd, ack_fd, unblock, argv):
    """The keeper in a fresh interpreter (_start_keeper's exec). Never returns."""
    hil_lock.BOARD_LOCK_DIR = lock_dir
    for fd in (status_fd, ack_fd):
        os.set_inheritable(fd, False)          # not the command's to keep open
    chan = Channel(status_fd, ack_fd)
    _keeper_exit(chan, lambda: _keep(_parser().parse_args(argv), chan, {signal.Signals(s) for s in unblock}))


def _keep(args, chan, unblock):
    """The keeper: the whole run (`run`'s check, hold, command and outcome), its status reported
    to the foreground, then, for a retained reservation, the hold until its token release.
    Returns its exit code once it holds nothing."""
    streams = sys.stdout, sys.stderr      # kept: one that owns fd 1 or 2 would close it once collected
    sys.stdout = open(1, 'w', buffering=1, errors='backslashreplace', closefd=False)
    sys.stderr = open(2, 'w', buffering=1, errors='backslashreplace', closefd=False)

    stopping = False

    def before_hold(signum, frame):      # nothing taken yet: unwind, so run_cmd ends the `verbs` listing's group
        if stopping:
            return
        # SIGHUP as SIGINT: run_cmd's InterruptHold defers only SIGINT/SIGTERM across its fork
        if signum == signal.SIGHUP and callable(held := signal.getsignal(signal.SIGINT)):
            return held(signal.SIGINT, frame)
        raise Interrupted
    for s in HANDLED_SIGNALS:
        signal.signal(s, before_hold)
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, unblock)
        # before any thread starts (a stranded read_sysfs reader would take release_token's process-directed SIGUSR1,
        # whose default kills); nothing waits for it before retain, and the command starts with an empty mask
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        code = (cmd_run_controller if VERB_SCOPE[args.verb] == 'controller' else cmd_run_port)(args, chan)
    except Refused as e:
        stopping = True                  # a store, no interrupt check: a later signal cannot cut the report short
        print(f'hil_reserve: refused: {e}', file=sys.stderr)
        code = 1
    except Interrupted:
        stopping = True
        code = 130
    chan.exit(code)
    if chan.res is not None and chan.res.retained:
        code = chan.res.keep_until_released()
    sys.stdout, sys.stderr = streams
    return code


def _spool():
    """(write fd, read fd) of an unlinked temp file for the keeper's output: unlike a pipe, a
    descendant outliving the foreground never blocks on it, gets EPIPE, or holds the foreground's
    own output open."""
    fd, path = tempfile.mkstemp(prefix='hil_reserve.')
    try:
        return fd, os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    finally:
        os.unlink(path)


def _fill_std_fds():
    """/dev/null on each of fds 0-2 that is closed, so no spool or pipe lands there for the keeper's dup2s
    to clobber."""
    while (fd := os.open(os.devnull, os.O_RDWR)) <= 2:
        pass
    os.close(fd)


def cmd_run(args, argv):
    """The foreground of `run`: start the keeper, relay its output, forward SIGINT, SIGTERM and
    SIGHUP to it, give it the go once it holds everything, and return the status it reports.
    The keeper, not this process, holds the locks; one that keeps them for descendants left
    alive outlives it."""
    try:
        _fill_std_fds()
        (out_w, out_r), (err_w, err_r) = _spool(), _spool()
        status_r, status_w = os.pipe()
        ack_r, ack_w = os.pipe()
    except OSError as e:
        raise Refused(f'cannot start the keeper: {e}')
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:      # None: Python started with that fd closed
            stream.flush()
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, HANDLED_SIGNALS)
    old = {}
    try:
        try:
            pid = os.fork()
        except OSError as e:
            raise Refused(f'cannot start the keeper: {e}')
        if pid == 0:
            _start_keeper(args, argv, status_w, ack_r, out_w, err_w, (status_r, ack_w, out_r, err_r),
                          set(HANDLED_SIGNALS) - set(mask))
        for fd in (status_w, ack_r, out_w, err_w):
            os.close(fd)
        go = [True]

        def forward(signum, _):
            go[0] = False
            try:
                os.kill(pid, signum)     # our child: its pid is not reused before we reap it
            except ProcessLookupError:
                pass
        old = {s: signal.signal(s, forward) for s in HANDLED_SIGNALS}
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    try:
        return _relay(pid, status_r, ack_w, ((out_r, sys.stdout), (err_r, sys.stderr)), go)
    finally:
        for s, h in old.items():
            signal.signal(s, h)
        for fd in (status_r, out_r, err_r):
            os.close(fd)


def _relay(pid, status_fd, ack_fd, spools, go):
    """Copy the spools to their streams until the keeper's status arrives, acking its `ready` while `go`."""
    decoders = [codecs.getincrementaldecoder('utf-8')('replace') for _ in spools]

    def emit(stream, text):
        if text and stream is not None:
            try:
                stream.write(text)
                stream.flush()
            except (OSError, ValueError):
                pass

    def copy(final=False):
        """Each spool up to its size at the start: a descendant outrunning the copy waits for the next one."""
        for (fd, stream), dec in zip(spools, decoders):
            left = os.fstat(fd).st_size - os.lseek(fd, 0, os.SEEK_CUR)
            while left > 0 and (chunk := os.read(fd, min(left, 65536))):
                left -= len(chunk)
                emit(stream, dec.decode(chunk))
            if final:
                emit(stream, dec.decode(b'', final=True))
    buf, code = b'', None
    while code is None:
        copy()
        if not select.select([status_fd], [], [], WAIT_POLL)[0]:
            continue
        chunk = os.read(status_fd, 512)
        if not chunk:
            break
        buf += chunk
        while code is None and b'\n' in buf:
            line, _, buf = buf.partition(b'\n')
            if line == b'ready' and ack_fd is not None:
                if go[0]:
                    try:
                        os.write(ack_fd, b'1')
                    except OSError:
                        pass
                os.close(ack_fd)
                ack_fd = None
            elif line.startswith(b'exit '):
                code = int(line[5:])
    if ack_fd is not None:
        os.close(ack_fd)
    copy(final=True)
    if code is None:
        print(f'hil_reserve: its keeper (pid {pid}) ended without a status', file=sys.stderr)
        code = 1
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    return code


def _parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)

    def add_hub_args(p):
        p.add_argument('--hub-id', metavar='VID:PID', help='--scope target and hub-authorize: the target hub\'s '
                                                           'idVendor:idProduct, lower-case as sysfs prints them')
        p.add_argument('--hub-board', action='append', default=[], metavar='LOCK',
                       help='--scope target and hub-authorize: a board of the rosters whose probe belongs under '
                            'the hub (repeatable)')

    def add_roster_args(p):
        p.add_argument('--roster', action='append', required=True, metavar='FILE', help='a roster file')
        p.add_argument('--budget', type=float, default=DEFAULT_BUDGET, help='seconds for the coverage walk')

    p_check = sub.add_parser('check')
    p_check.add_argument('target', metavar='busport|pciaddr')
    p_check.add_argument('--scope', choices=sorted(SCOPE_NAME), default='root',
                         help='what the coverage walk spans: the root port (default), the parent hub, '
                              'the target hub and its descendants, or every bus of the controller at a PCI address')
    add_hub_args(p_check)
    add_roster_args(p_check)
    p_run = sub.add_parser('run')
    p_run.add_argument('verb', choices=sorted(VERB_SCOPE))
    p_run.add_argument('target', metavar='busport|pciaddr')
    p_run.add_argument('--reason', required=True)
    p_run.add_argument('--driver', metavar='NAME',
                       help='pci-bind only: the driver to bind (default: the helper tries xhci-pci-renesas, '
                            'then xhci_hcd)')
    add_hub_args(p_run)
    add_roster_args(p_run)
    return ap


def main(argv=None):
    ap = _parser()
    args = ap.parse_args(argv)
    scope = args.scope if args.cmd == 'check' else VERB_SCOPE[args.verb]
    try:
        if scope == 'controller' and not PCI_RE.match(args.target):
            ap.error(f'bad pci address: {args.target}')
        if scope != 'controller' and not uo.BUSPORT_RE.match(args.target):
            ap.error(f'bad busport: {args.target}')
        if scope == 'target' and not (args.hub_id and hil_boards.DEV_VID_PID_RE.match(args.hub_id)
                                      and args.hub_board):
            ap.error('hub-authorize and the target scope need --hub-id VID:PID (lower-case hex) and at least one '
                     '--hub-board')
        if scope != 'target' and (args.hub_id or args.hub_board):
            ap.error('--hub-id and --hub-board are for hub-authorize and the target scope only')
        if getattr(args, 'driver', None) is not None:
            if args.verb != 'pci-bind':
                ap.error('--driver is for pci-bind only')
            if not DRIVER_RE.match(args.driver):
                ap.error(f'bad driver name: {args.driver}')
        if args.cmd == 'check':
            rosters = load_rosters(args.roster)
            if scope == 'controller':
                state, nodes = check_controller(args.target, rosters, args.budget)
                print(describe_controller(args.target, state, rosters, nodes))
            elif scope == 'target':
                probes = declared_probes(rosters, args.hub_board)
                nodes = check(args.target, rosters, args.budget, scope, args.hub_id)
                print(describe(rosters, nodes))
                print(describe_probes(probes, nodes, args.target, rosters))
            else:
                nodes = check(args.target, rosters, args.budget, scope)
                print(describe(rosters, nodes))
                print(describe_target('hub-cycle' if scope == 'hub' else 'root-cycle', args.target, rosters, nodes))
            return 0
        return cmd_run(args, sys.argv[1:] if argv is None else list(argv))
    except Refused as e:
        print(f'hil_reserve: refused: {e}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
