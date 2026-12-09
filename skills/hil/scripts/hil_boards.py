#!/usr/bin/env python3
"""The farm's board registry (`skills/hil/boards.json`): how each shared-farm board is flashed, keyed by
the serial of the debug probe it is wired to, never a bus-port. Each board has one probe, so its `flasher` and
`flasher_recover` are farm facts, not a project's; so are `debug`, the openocd route a GDB session
attaches through, and `dev_attached`, the devices wired to its USB host port. A project roster names the
board by `probe` and keeps its own `uid`, the serial its firmware reports, which differs per firmware, and
its tests. Stdlib only.

  {"boards": {"<probe serial>": {"name": <lock name>,
                                 "flasher": {name, args, vid_pid, verify, note},
                                 "flasher_recover": {name, args, vid_pid, verify, note},
                                 "debug": {openocd, note},
                                 "dev_attached": [{vid_pid "vvvv:pppp", serial, is_cdc, is_msc,
                                                   block_size, block_count, msc_inquiry, note}]}}}

A device's `serial` is its iSerialNumber string as the host reads it, kept exactly ("\u0409" for a
drive answering with its language ID). A device with no usable serial recorded omits it: tinyusb's host
examples print "0" both for iSerialNumber 0 and for a failed read, so "0" is no device fact.

`name` is the board's lock name on every host, whatever a roster calls the board: unique, a
plain file name, and renamed only with a migration of the locks and records naming it.

Every board is identified by serials, never a bus-port, which moves (identity_problem): resolve refuses a
roster entry carrying `usb_port` or `no_serial`, or a `debug` carrying `usb_port`; a `uid` that is empty or
"0"; a `uids` (image -> serial) value that is not a non-empty string other than "0"; and a `uid`, `uids`
value, `probe`, flasher `uid` or `debug` `uid` that is `port:...` or bus-port shaped. A probe without a serial
cannot join.

resolve(entry) is a roster entry with its board's `flasher` (its `uid` the probe serial) and
`flasher_recover` filled in, and its registered `debug` and `dev_attached` at the top level, a new dict.
An entry with `probe` that also carries a flasher is refused as a duplicate; one without `probe` (a bench
board, or a rig one project owns) keeps its own, unless its probe is a registered board's. Where the
registry has a board's `debug`, a roster's own `debug` that differs from it (`note` aside) is refused as
drift and an equal one is warned about on stderr; without one the roster's stands. Where the registry
has a board's `dev_attached`, a copy its roster still carries (skills/hil/SKILL.md, Board registry) is
compared with it and warned about on stderr, never refused; resolve(entry, roster=FILE) names the roster
file in that warning. resolve_roster(roster) resolves `boards` and `boards-skip`.
Both raise ValueError naming every problem. board(file, name, parked=) is the resolved entry a roster file
names `name`, refusing a name no entry or several carry and, unless `parked`, one in `boards-skip`.
lock_name(entry) is an entry's board lock.
A flasher is hil_flash.py's (SKILL.md, Flashers) or tinyusb's `wch_uart_loader` (`args` "" or absent); an
`openocd` one may carry `args_program`, the openocd commands tinyusb runs after program or reset.

  hil_boards.py roster FILE         the resolved roster as JSON (exit 1 refused, 2 usage)
  hil_boards.py lock FILE BOARD     the board lock of board(FILE, BOARD, parked=True), resolved, so a
                                    malformed entry is refused
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shlex
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REGISTRY = os.path.join(HERE, '..', 'boards.json')
FILES = ('skills/hil/scripts/hil_load.py', 'skills/hil/scripts/usb_observe.py', 'skills/hil/boards.json')
PHYSICAL = ('flasher', 'flasher_recover')
LOCK_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*\Z')   # also within hil_lock's own grammar
FLASHER_NAMES = ('jlink', 'stlink', 'openocd', 'lm4flash', 'esptool', 'pyocd', 'openocd_esp', 'wch_uart_loader')
_FLASHER_KEYS = {'name', 'uid', 'args', 'args_program', 'vid_pid', 'verify', 'note'}
REGISTERED = (*PHYSICAL, 'debug', 'dev_attached')   # what a registered board's resolved entry takes from here
_ENTRY_KEYS = {'name', *REGISTERED}
_DEBUG_KEYS = {'openocd', 'note'}
_DEBUG_COMMANDS = re.compile(r'adapter speed [0-9]+|transport select swd')
_DEV_KEYS = {'vid_pid', 'serial', 'is_cdc', 'is_msc', 'block_size', 'block_count', 'msc_inquiry', 'note'}
DEV_VID_PID_RE = re.compile(r'[0-9a-f]{4}:[0-9a-f]{4}\Z')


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


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    dup = sorted({k for k in keys if keys.count(k) > 1})
    if dup:
        raise ValueError(f'duplicate key(s) {", ".join(dup)}')
    return dict(pairs)


def flasher_problem(flasher, *, has_uid=True) -> str:
    """Why `flasher` is not a well-formed flasher dict, or ''. A bench board's primary flasher
    names its probe by `uid`; a recovery flasher reaches the board through the primary's probe,
    and a registered flasher's probe is its registry key, so neither has one."""
    if not isinstance(flasher, dict):
        return f'not an object: {flasher!r}'
    extra = set(flasher) - (_FLASHER_KEYS if has_uid else _FLASHER_KEYS - {'uid'})
    if extra:
        return f'unknown key(s) {", ".join(sorted(extra))}'
    if flasher.get('name') not in FLASHER_NAMES:
        return f'name {flasher.get("name")!r} is none of {", ".join(FLASHER_NAMES)}'
    if 'args_program' in flasher and flasher['name'] != 'openocd':
        return f'args_program is openocd\'s, not {flasher["name"]}\'s'
    loader = flasher['name'] == 'wch_uart_loader'
    if loader and flasher.get('args', '') != '':
        return f'args must be "" for wch_uart_loader, got {flasher["args"]!r}'
    for key in ('uid', 'args', 'args_program', 'vid_pid', 'note'):
        if key in flasher and not (isinstance(flasher[key], str) and flasher[key].strip()) \
                and not (loader and key == 'args'):
            return f'{key} must be a non-empty string, got {flasher[key]!r}'
    if has_uid and 'uid' not in flasher:
        return 'no uid (the probe serial)'
    if 'vid_pid' in flasher and not usb_observe.valid_vid_pid(flasher['vid_pid']):
        return f'vid_pid must be "0xVVVV 0xPPPP" pairs, got {flasher["vid_pid"]!r}'
    if 'verify' in flasher and not isinstance(flasher['verify'], bool):
        return f'verify must be true or false, got {flasher["verify"]!r}'
    return ''


def _interface_cfgs(words):
    return [v for f, v in zip(words, words[1:]) if f == '-f' and v.startswith('interface/')]


def debug_problem(debug, flasher=None) -> str:
    """Why `debug` is not a well-formed registry debug route, or ''. Its `openocd` is the arguments a GDB
    session starts openocd with on the board's own probe, so it carries no uid: only `-f FILE` and `-c COMMAND`
    pairs, each command one of _DEBUG_COMMANDS, and on an openocd `flasher` its probe's interface cfgs."""
    if not isinstance(debug, dict):
        return f'not an object: {debug!r}'
    if set(debug) - _DEBUG_KEYS:
        return f'unknown key(s) {", ".join(sorted(set(debug) - _DEBUG_KEYS))}'
    if 'openocd' not in debug:
        return 'no openocd (its -f/-c arguments)'
    for key in ('openocd', 'note'):
        if key in debug and not (isinstance(debug[key], str) and debug[key].strip()):
            return f'{key} must be a non-empty string, got {debug[key]!r}'
    try:
        words = shlex.split(debug['openocd'])
    except ValueError as e:
        return f'openocd {debug["openocd"]!r}: {e}'
    pairs = list(zip(words[::2], words[1::2]))
    if len(words) % 2 or any(f not in ('-f', '-c') or not v or v.startswith('-') for f, v in pairs):
        return f'openocd {debug["openocd"]!r}: only -f FILE and -c COMMAND pairs'
    bad = [v for f, v in pairs if f == '-c' and not _DEBUG_COMMANDS.fullmatch(v)]
    if bad:
        return f'openocd -c {bad[0]!r}: a route\'s commands are only "adapter speed N" and "transport select swd"'
    # malformed args are the flasher's own problem
    if isinstance(flasher, dict) and flasher.get('name') == 'openocd' and isinstance(flasher.get('args', ''), str):
        try:
            own = _interface_cfgs(shlex.split(flasher.get('args', '')))
        except ValueError as e:
            return f'flasher args {flasher.get("args")!r}: {e}'
        if _interface_cfgs(words) != own:
            return f'openocd interface cfgs {_interface_cfgs(words)} are not its flasher\'s {own}'
    return ''


def _identity(device, legacy=False) -> tuple:
    """(vid_pid, serial or None) of a device; in a roster's copy, either vid_pid spelling and a "0" serial."""
    serial = device.get('serial')
    if legacy:
        return device['vid_pid'].lower().replace('_', ':'), None if serial == '0' else serial
    return device['vid_pid'], serial


def _serial_ok(value) -> bool:
    """A non-blank serial other than "0", which is no serial (module docstring)."""
    return isinstance(value, str) and bool(value.strip()) and value != '0'


def dev_attached_problem(devices) -> str:
    """Why `devices` is not a well-formed registry `dev_attached` list, or ''."""
    if not (isinstance(devices, list) and devices):
        return f'not a non-empty list: {devices!r}'
    seen = set()
    for i, d in enumerate(devices):
        if not isinstance(d, dict):
            return f'[{i}] not an object: {d!r}'
        if set(d) - _DEV_KEYS:
            return f'[{i}] unknown key(s) {", ".join(sorted(set(d) - _DEV_KEYS))}'
        if not (isinstance(d.get('vid_pid'), str) and DEV_VID_PID_RE.match(d['vid_pid'])):
            return f'[{i}] vid_pid must be lowercase "vvvv:pppp", got {d.get("vid_pid")!r}'
        if 'serial' in d and not _serial_ok(d['serial']):
            return f'[{i}] serial must be a non-empty string other than "0", or absent, got {d["serial"]!r}'
        for key in ('is_cdc', 'is_msc'):
            if key in d and not isinstance(d[key], bool):
                return f'[{i}] {key} must be true or false, got {d[key]!r}'
        for key in ('block_size', 'block_count'):
            if key in d and not (type(d[key]) is int and d[key] > 0):
                return f'[{i}] {key} must be a positive integer, got {d[key]!r}'
        for key in ('msc_inquiry', 'note'):
            if key in d and not (isinstance(d[key], str) and d[key].strip()):
                return f'[{i}] {key} must be a non-empty string, got {d[key]!r}'
        if (ident := _identity(d)) in seen:
            return f'[{i}] {d["vid_pid"]} {d.get("serial")!r} is listed twice'
        seen.add(ident)
    return ''


def identity_problem(entry) -> str:
    """Why a roster entry names its board or a device of it by anything but a serial, or ''."""
    debug = entry['debug'] if isinstance(entry.get('debug'), dict) else {}
    flasher = entry['flasher'] if isinstance(entry.get('flasher'), dict) else {}
    keys = [k for k in ('usb_port', 'no_serial') if k in entry]
    if 'usb_port' in debug:
        keys.append('debug.usb_port')
    if keys:
        return f'{", ".join(keys)}: a board is identified by its serial, never a bus-port; drop {" and ".join(keys)}'
    uid = entry.get('uid')
    if not _serial_ok(uid):
        return ('uid "0" is no serial: want the serial its firmware reports' if uid == '0' else
                'no uid (the serial its firmware reports)')
    uids = entry.get('uids', {})
    if not isinstance(uids, dict):
        return f'uids {uids!r}: want an object of image -> the serial it reports'
    for image, serial in uids.items():
        if not _serial_ok(serial):
            return f'uids.{image} {serial!r}: want the serial that image reports ("0" is no serial)'
    named = [('uid', uid), *((f'uids.{k}', v) for k, v in uids.items()), ('probe', entry.get('probe')),
             ('flasher.uid', flasher.get('uid')), ('debug.uid', debug.get('uid'))]
    for where, value in named:
        if usb_observe.is_bus_port(value):
            return f'{where} {value!r} is a bus-port, which moves: a board is identified by its serial'
    return ''


def _check(boards: dict, path) -> list:
    problems, probes, locks = [], [], {}
    for probe, e in boards.items():
        if not probe.strip():
            problems.append('an empty probe serial')
        if usb_observe.is_bus_port(probe):
            problems.append(f'{probe}: a bus-port is no probe serial (it moves); a probe without a serial cannot join')
        for other in probes:
            if usb_observe.jlink_serial_match(probe, other):
                problems.append(f'{probe}: the same probe as {other}')
        probes.append(probe)
        if not isinstance(e, dict):
            problems.append(f'{probe}: not an object')
            continue
        if set(e) - _ENTRY_KEYS:
            problems.append(f'{probe}: unknown key(s) {", ".join(sorted(set(e) - _ENTRY_KEYS))}')
        name = e.get('name')
        if not (isinstance(name, str) and LOCK_NAME_RE.match(name)):
            problems.append(f'{probe}: name {name!r} is not a plain file name (it is the board lock)')
        elif name.casefold() in locks:
            problems.append(f'{probe}: name {name} is also {locks[name.casefold()]}\'s')
        else:
            locks[name.casefold()] = probe
        if 'flasher' not in e:
            problems.append(f'{probe}: no flasher')
        for key in PHYSICAL:
            if key in e and (why := flasher_problem(e[key], has_uid=False)):
                problems.append(f'{probe}: {key}: {why}')
        if 'debug' in e and (why := debug_problem(e['debug'], e.get('flasher'))):
            problems.append(f'{probe}: debug: {why}')
        if 'dev_attached' in e and (why := dev_attached_problem(e['dev_attached'])):
            problems.append(f'{probe}: dev_attached: {why}')
    return [f'{path}: {p}' for p in problems]


_cache: dict = {}


def registry(path=REGISTRY) -> dict:
    """{probe serial: entry} of the registry at `path`, validated; ValueError naming every problem."""
    path = os.path.realpath(path)
    if path not in _cache:
        try:
            with open(path, encoding='utf-8') as f:
                doc = json.load(f, object_pairs_hook=_no_duplicate_keys)
        except (OSError, ValueError) as e:
            raise ValueError(f'board registry {path}: {e}') from e
        boards = doc.get('boards') if isinstance(doc, dict) and set(doc) == {'boards'} else None
        if not isinstance(boards, dict):
            raise ValueError(f'board registry {path}: expected {{"boards": {{"<probe serial>": {{...}}}}}}')
        problems = _check(boards, path)
        if problems:
            raise ValueError('; '.join(problems))
        _cache[path] = boards
    return _cache[path]


def _registered(entry, path) -> tuple:
    """(the registry entry of a roster entry's `probe`, '') or (None, why)."""
    probe = entry['probe']
    reg = registry(path).get(probe) if isinstance(probe, str) else None
    return (reg, '') if reg else (None, f'{entry.get("name")}: probe {probe!r} is not in agentrc\'s board registry')


LEGACY_COPIES = (('dev_attached',), ('tests', 'dev_attached'), ('arduino', 'dev_attached'))


def _local_copies(entry):
    """[(path, value)] of the `dev_attached` copies a roster entry carries (LEGACY_COPIES)."""
    found = []
    for path in LEGACY_COPIES:
        obj = entry
        for key in path:
            if not isinstance(obj, dict) or key not in obj:
                break
            obj = obj[key]
        else:
            found.append(('.'.join(path), obj))
    return found


def _copy_problem(local, registered) -> str:
    """How a roster's own `dev_attached` differs from the registry's, or ''."""
    if not isinstance(local, list) or not all(isinstance(d, dict) for d in local):
        return 'not a list of objects'
    if not all(isinstance(d.get('vid_pid'), str) and isinstance(d.get('serial', ''), str) for d in local):
        return 'a device without a vid_pid string, or with a serial that is not one'
    by_id = {_identity(d): d for d in registered}
    ids = [_identity(d, legacy=True) for d in local]
    if len(set(ids)) != len(ids):
        return 'a device is listed twice'
    if set(ids) != set(by_id):
        def show(i):
            return sorted(f'{v} {s!r}' if s is not None else f'{v} (no serial)' for v, s in i)
        return f'devices {show(ids)}, the registry\'s {show(by_id)}'
    for i, d in zip(ids, local):
        differ = sorted(k for k in d if k not in ('vid_pid', 'serial') and (k not in by_id[i] or by_id[i][k] != d[k]))
        if differ:
            return f'{i[0]} {i[1]!r}: {", ".join(differ)} differ'
    return ''


_warned: set = set()


def _warn(path, roster, note):
    """`note` on stderr once per registry and roster, asking for the roster's copy to go."""
    if roster is not None:
        note = f'roster {roster}: {note}'
    if (path, note) not in _warned:
        _warned.add((path, note))
        print(f'hil_boards: {note}; drop it from the roster', file=sys.stderr)


def _route(debug):
    return {k: v for k, v in debug.items() if k != 'note'} if isinstance(debug, dict) else debug


def _resolve(entry, path, roster=None) -> tuple:
    name = entry.get('name') if isinstance(entry, dict) else None
    label = name or '<unnamed>'
    if not isinstance(entry, dict):
        return None, f'{label}: not an object'
    if why := identity_problem(entry):
        return None, f'{label}: {why}'
    uid = entry['uid']
    inline = [k for k in PHYSICAL if k in entry]
    if 'probe' in entry:
        probe = entry['probe']
        reg, why = _registered(entry, path)
        if why:
            return None, why
        if inline:
            return None, (f'{label}: {" and ".join(inline)} of probe {probe} come from agentrc\'s board registry '
                          f'({reg["name"]}); drop them from the roster')
        if 'debug' in reg and 'debug' in entry:
            if _route(entry['debug']) != _route(reg['debug']):
                return None, (f'{label}: debug {entry["debug"]!r} differs from agentrc\'s board registry '
                              f'({reg["name"]}), whose route is {_route(reg["debug"])!r}; drop it from the '
                              f'roster, or correct the registry\'s')
            _warn(path, roster, f'{label}: debug duplicates agentrc\'s board registry ({reg["name"]})')
        if 'dev_attached' in reg:
            for where, local in _local_copies(entry):
                why = _copy_problem(local, reg['dev_attached'])
                kept = ('the registry\'s replaces it' if where == 'dev_attached'
                        else 'consumers reading it still get the roster\'s')
                _warn(path, roster,
                      f'{label}: {where} differs from agentrc\'s board registry ({reg["name"]}): {why}; {kept}'
                      if why else f'{label}: {where} duplicates agentrc\'s board registry ({reg["name"]})')
        out = copy.deepcopy({**entry, **{k: reg[k] for k in REGISTERED if k in reg}})
        out['flasher']['uid'] = probe
        return out, ''
    if 'flasher' not in entry:
        return None, f'{label}: board {uid} names neither a registered probe nor a flasher of its own'
    for key in inline:
        if why := flasher_problem(entry[key], has_uid=key == 'flasher'):
            return None, f'{label}: {key}: {why}'
    probe = entry['flasher']['uid']
    for key, reg in registry(path).items():
        if usb_observe.jlink_serial_match(probe, key):
            return None, f'{label}: probe {probe} is registered ({reg["name"]}): name it as "probe": "{key}" instead'
    return copy.deepcopy(entry), ''


def lock_name(entry, *, path=REGISTRY) -> str:
    """The board lock of a roster entry: its registered board's `name`, else the entry's `name`."""
    if 'probe' in entry:
        reg, why = _registered(entry, path)
        if why:
            raise ValueError(why)
        return reg['name']
    return entry['name']


def resolve(entry, path=REGISTRY, *, roster=None) -> dict:
    out, why = _resolve(entry, path, roster)
    if why:
        raise ValueError(why)
    return out


def resolve_roster(roster, path=REGISTRY) -> dict:
    if not isinstance(roster, dict) or not isinstance(roster.get('boards'), list):
        raise ValueError('a roster is {"boards": [...]}')
    out, problems = copy.deepcopy(roster), []
    for key in ('boards', 'boards-skip'):
        if key in roster:
            if not isinstance(roster[key], list):
                problems.append(f'{key} is not a list')
                continue
            results = [_resolve(e, path) for e in roster[key]]
            problems += [why for _, why in results if why]
            out[key] = [e for e, _ in results]
    if problems:
        raise ValueError('; '.join(problems))
    return out


def load_roster(roster_file):
    """A roster file's JSON, a UTF-8 BOM allowed, unchecked; OSError when unreadable, ValueError when not JSON."""
    with open(roster_file, encoding='utf-8-sig') as f:
        return json.load(f)


def board(roster_file, name, *, parked: bool, path=REGISTRY) -> dict:
    """The resolved entry of `roster_file` named `name`, a new dict; ValueError for a malformed roster, a name no
    entry or several carry, or a parked one (in `boards-skip`) unless `parked`. OSError when the file is unreadable."""
    roster = load_roster(roster_file)
    if not isinstance(roster, dict) or not isinstance(roster.get('boards'), list) \
            or not isinstance(roster.get('boards-skip', []), list):
        raise ValueError('a roster is {"boards": [...], "boards-skip": [...]}')
    found = []
    for key in ('boards', 'boards-skip'):
        for e in roster.get(key, []):
            if not isinstance(e, dict):
                raise ValueError(f'{key}: not an object: {e!r}')
            if e.get('name') == name:
                found.append((key, e))
    if len(found) != 1:
        raise ValueError(f'{len(found)} entries named {name!r}')
    key, entry = found[0]
    if key == 'boards-skip' and not parked:
        raise ValueError(f'{name} is parked (boards-skip)')
    return resolve(entry, path, roster=roster_file)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not (argv[:1] == ['roster'] and len(argv) == 2 or argv[:1] == ['lock'] and len(argv) == 3):
        print(__doc__.rsplit('\n\n', 1)[-1].rstrip(), file=sys.stderr)
        return 2
    try:
        if argv[0] == 'lock':
            print(lock_name(board(argv[1], argv[2], parked=True)))
            return 0
        print(json.dumps(resolve_roster(load_roster(argv[1])), indent=2))
    except (OSError, ValueError) as e:
        print(f'hil_boards: {argv[1]}: {e}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
