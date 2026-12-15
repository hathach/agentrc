#!/usr/bin/env python3
"""The Arduino build mechanics a library's or a core's build contract runs (agentrc `arduino` skill): selection,
arduino-cli compiles against the checkout, dependency and header provenance, image span checks and the HIL build
record. Stdlib only.

A library's `check_build.py` is its profile: it defines the names below and calls run(profile) from its own entry
point, loading this file from the pinned agentrc (its `agentrc_pin.py`). One profile per process (bind()).

  ROOT                  the library checkout (Path)
  LIBRARY_NAME          library.properties `name=`: how arduino-cli's used_libraries names it
  BOARDS                {board: {fqbn, family, [filters, span, role, chip, fixture, base, base_exclude]}}; a rig
                        board has `span`; `base` (feature 'base') is the checkout-relative Intel HEX files a J-Link
                        rig board must hold under its sketches, `base_exclude` the address ranges [lo, hi) of them
                        never checked or written (SKILL.md, Base image)
  REPRESENTATIVES       {family: [boards]} a change to that family's code builds
  HIL_SKETCHES          {role: (sketches, the first the restoration image)}: each a sketch dir, or (feature
                        'named') {name: (sketch dir, menu options)}, a build of that dir under its own name, FQBN
                        options (`k=v,...`) overriding the board's: the name keys its build dir, record sketch and
                        fqbn(), and a change to the dir builds every name it has
  SMOKE_BOARDS          boards whose restoration sketch a build-contract change builds (one per image kind)
  CONTRACT_TESTS        {name: test script}; a change to `.claude/test/test_<name>.py` runs it, a HIL change
                        every one but `build`. `agentrc_pin` runs as the bootstrap's `agentrc_pin.py test` from ROOT
                        instead of its script: the canonical-copy and conformance checks, then all of .claude/test,
                        so a selected .claude/test/test_*.py is not run again (run_tests)
  NOTHING               path prefixes that build nothing (docs, agent and repo metadata)
  EXTRA_DEPENDENCIES    libraries the examples use beyond library.properties `depends=` (CI's install list)
  CONTRACT_FILES        library files a HIL record binds by sha256 (the wrapper scripts, the agentrc pin)
  classify_source(path) (effect, detail, reason) for the library's own source, or None for the common rules
  vid_pid(build_dir, board, roster_entry)  the VID:PID a device sketch enumerates with, or None (unresolved)
  record_check(board, row, build_dir, roster_entry)  optional: (extra sketch fields or None, error or '')
  AGENTRC               {commit, root, files, sha256, dirty, source}: the agentrc this process loaded (the library's
                        agentrc_pin.py): its checkout's HEAD, the closure (agentrc-relative) and each file's sha256 as
                        loaded, whether the closure differs from HEAD, and installed, pin or staged

A core's profile (an Arduino platform checkout, e.g. adafruit:samd) adds these, all optional for a library:

  PLATFORM              'vendor:arch': core mode. Sketches compile through an isolated sketchbook whose
                        hardware/<vendor>/<arch> is ROOT; LIBRARY_NAME is the platform's name (platform.txt `name=`)
  SKETCH_ROOTS          dirs whose *.ino sketch dirs are the examples (a library: ('examples',))
  exclude(board, example)  True drops a sketch the core's CI never builds on that board, beside the
                        .all.test.skip / .<filters>.test.skip / .<filters>.test.only markers its build_all.py reads
                        (honoured in a library too)
  fqbn(board, example)  the FQBN a sketch builds with on `board` (default the board's): one rig board, two menus
  SOURCE_DIRS           path prefixes where an untracked file refuses a HIL record, as it would be missing from the
                        record's patch (a library: src/, examples/, test/hil/; a core: its whole tree)

PLATFORM picks the mechanics, Library or Core (M()); the rest of this file never tests the mode.

PROFILE_API is the profile interface the three engines implement; a library's bootstrap refuses any other unloaded.
PROFILE_FEATURES names the additive capabilities a bootstrap may require of these engines ('core': core mode,
'base': a rig board's base image, 'named': named HIL builds, 'battery': arduino_hil's shared core battery).

The JSON contract (stdout's last line, exits 0 pass, 1 failed, 2 usage or a missing prerequisite, 3 uncovered) is
the library's build SKILL.md.
"""

import argparse
import concurrent.futures
import contextlib
import errno
import functools
import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
FILES = ('skills/hil/boards.json', 'skills/hil/scripts/agentrc_source.py', 'skills/hil/scripts/hil_boards.py',
         'skills/hil/scripts/hil_load.py', 'skills/hil/scripts/usb_observe.py')
SELF = 'skills/arduino/scripts/arduino_build.py'
SCHEMA = 3
PROFILE_API = 1   # bump on a change a library profile must follow, arduino_hil's and arduino_remote's included
PROFILE_FEATURES = ('core', 'base', 'named', 'battery')
COMPILE_TIMEOUT = 900
BUILD_SCRIPTS = '.claude/skills/build/scripts/'
HIL_CONTROL = ('.claude/skills/hil-contract/scripts/', 'test/hil/')
PIN_TEST = 'agentrc_pin'
PIN_BOOTSTRAP = HIL_CONTROL[0] + 'agentrc_pin.py'
# what the bootstrap's `test` runs too: unittest discover -s .claude/test -p 'test_*.py', which skips a name
# its VALID_MODULE_NAME ([_a-z]\w*\.py) refuses, such as test_build-extra.py
DISCOVERED = r'\.claude/test/test_\w*\.py'
SOURCE_DIRS = ('src/', 'examples/', 'test/hil/')   # an untracked file here would be missing from a record's patch
# what the HIL harness flashes per flasher: openocd_esp programs the same flash_args images esptool writes
IMAGE_KIND = {'openocd': 'elf', 'jlink': 'hex', 'esptool': 'esptool', 'openocd_esp': 'esptool'}
BOOT_APP0 = 'tools/partitions/boot_app0.bin'   # the ESP core's otadata image its flash_args name, under the platform
# top-level dirs arduino-cli never compiles from (src/ recursively, or the root and utility/ flat): task worktrees,
# build and HIL output; a library's own run there must not read as dependency drift. A header there is still
# reachable by an include path, so undigested_inputs() fails a build whose .d files name one.
UNDIGESTED = ('.worktrees', 'build', '.hil-remote')

P = None   # the bound profile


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
hil_boards = hil_load.load_file('skills/hil/scripts/hil_boards.py')
agentrc_source = hil_load.load_file('skills/hil/scripts/agentrc_source.py')   # binding, drift and admission


def bind(profile):
    """Bind the library profile this process builds for; a second, different one is refused, as is a HIL_SKETCHES
    table hil_sketch_problems() faults."""
    global P
    if P is not None and P is not profile:
        raise RuntimeError(f'arduino_build is bound to another profile ({P.ROOT}), not {profile.ROOT}\'s')
    problems = hil_sketch_problems(profile.HIL_SKETCHES)
    if problems:
        raise RuntimeError(f'{profile.ROOT}: HIL_SKETCHES: {"; ".join(problems)}')
    P = profile
    return sys.modules[__name__]


def M():
    """The bound profile's mechanics: Core for an Arduino platform checkout (it sets PLATFORM), else Library. Every
    place the two differ asks this; nothing else tests the mode."""
    return Core if getattr(P, 'PLATFORM', None) else Library


NAMED_ID = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.+-]*')   # one build dir under <root>/<board>/, never . or .. or hidden


def _entry_ok(e):
    if isinstance(e, str):
        return True
    if not (isinstance(e, dict) and len(e) == 1):
        return False
    (name, value), = e.items()
    return (isinstance(name, str) and bool(NAMED_ID.fullmatch(name)) and isinstance(value, tuple) and len(value) == 2
            and all(isinstance(x, str) for x in value) and all('=' in o for o in value[1].split(',') if o))


def hil_sketch_problems(table):
    """What makes a HIL_SKETCHES table ambiguous: an entry neither a sketch dir nor {name: (sketch dir, menu
    options)} with a plain file name, a build id listed twice in one role, or one id defined two ways across roles
    (two named builds, or a name and a sketch dir)."""
    bad = [repr(e) for entries in table.values() for e in entries if not _entry_ok(e)]
    if bad:
        return [f'entries neither a sketch dir nor {{name: (sketch dir, menu options)}}: {", ".join(bad)}']
    problems, defined = [], {}
    for role_, entries in table.items():
        ids = [sketch_id(e) for e in entries]
        problems += [f'{role_!r} lists {i} twice' for i in dict.fromkeys(ids) if ids.count(i) > 1]
        for e in entries:
            i = sketch_id(e)
            how = e if isinstance(e, str) else e[i]
            if defined.setdefault(i, how) != how:
                problems.append(f'{i} is defined two ways: {defined[i]!r} and {how!r}')
    return list(dict.fromkeys(problems))


def role(board):
    return P.BOARDS[board].get('role', 'device')


def sketch_id(entry):
    """A HIL_SKETCHES entry's build id: its sketch dir, or a named build's name."""
    return entry if isinstance(entry, str) else next(iter(entry))


def hil_sketches(board):
    """The build ids of the HIL sketches the board's role runs, the restoration one first."""
    return tuple(sketch_id(e) for e in P.HIL_SKETCHES[role(board)])


def named_builds():
    """{name: (sketch dir, menu options)} of the profile's named HIL builds."""
    return {n: v for entries in P.HIL_SKETCHES.values() for e in entries if isinstance(e, dict) for n, v in e.items()}


def source_of(example):
    """The sketch dir a build id compiles: a named build's, else the id itself."""
    return named_builds().get(example, (example,))[0]


def with_named(source):
    """`source` and every named build of it: what a change to that sketch dir builds."""
    return [source, *(n for n, (src, _) in named_builds().items() if src == source)]


def fixtures():
    return {b['fixture'] for b in P.BOARDS.values() if 'fixture' in b}


def fail(msg, **extra):
    print(json.dumps({'version': SCHEMA, 'pass': False, 'error': msg, **extra}))
    sys.exit(2)


@functools.cache
def _git_local_vars():
    names = subprocess.run(['git', 'rev-parse', '--local-env-vars'], capture_output=True, text=True).stdout.split()
    if not names:
        fail('git rev-parse --local-env-vars listed nothing: cannot keep a caller\'s GIT_* off the checkout')
    return frozenset(names)


def _git_env():
    """os.environ without the GIT_* that would aim git away from the repository it names."""
    return {k: v for k, v in os.environ.items() if k not in _git_local_vars()}


def git(*args, check=True):
    """git in the checkout, deaf to the GIT_* that would aim it elsewhere (a hook's GIT_DIR, GIT_INDEX_FILE...)."""
    p = subprocess.run(['git', '-C', str(P.ROOT), *args], capture_output=True, text=True, env=_git_env())
    if check and p.returncode:
        fail(f'git {" ".join(args)}: {p.stderr.strip()}')
    return p.stdout


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def rel(path):
    return Path(path).resolve().relative_to(P.ROOT).as_posix()


# ---- examples and ci-arduino's filters

def sketch_roots():
    return tuple(getattr(P, 'SKETCH_ROOTS', ('examples',)))


def is_example(path):
    return path.startswith(tuple(r + '/' for r in sketch_roots()))


@functools.lru_cache(maxsize=None)
def _examples(root, roots):
    return sorted({Path(p.parent).resolve().relative_to(root).as_posix() for r in roots
                   for p in (root / r).rglob('*.ino')})


def examples():
    """Every sketch dir (holding an .ino) under the sketch roots, repo-relative, sorted."""
    return _examples(P.ROOT, sketch_roots())


@functools.lru_cache(maxsize=None)
def _eligible(root, platform, example, skipped):
    """ci-arduino's markers, or a core's tools/build_all.py ones (adafruit SAMD and nRF52): `skipped` is the
    mechanics' own skip marker check (.skip.txt, or .all.test.skip in its place)."""
    folder = root / example
    if (folder / f'.{platform}.test.skip').exists() or skipped(folder, platform):
        return False
    if any(folder.glob('.*.test.only')):
        return (folder / f'.{platform}.test.only').exists()
    return True


def eligible(board, example):
    """ci-arduino build_platform.py test_examples_in_folder (a core: its build_all.py markers) and the profile's
    exclude(), for the board's filter platform. A HIL sketch outside the sketch roots is eligible on the rig boards whose role runs it,
    and nowhere else."""
    if not is_example(example):
        return 'span' in P.BOARDS[board] and example in hil_sketches(board)
    exclude = getattr(P, 'exclude', None)
    return (_eligible(P.ROOT, P.BOARDS[board].get('filters', board), example, M().skipped)
            and not (exclude and exclude(board, example)))


def fqbn(board, example):
    hook = getattr(P, 'fqbn', None)
    base = hook(board, example) if hook else P.BOARDS[board]['fqbn']
    options = named_builds().get(example, (None, ''))[1]
    return with_options(base, options) if options else base


def menus(fqbn_):
    """{menu: option} of an FQBN's `vendor:arch:board:k=v,...` options; ValueError for an option with no `=`."""
    options = [o for o in ':'.join(fqbn_.split(':')[3:]).split(',') if o]
    bad = [o for o in options if '=' not in o]
    if bad:
        raise ValueError(f'{fqbn_}: menu options {bad} have no "="')
    return dict(o.split('=', 1) for o in options)


def with_options(fqbn_, options):
    """`fqbn_` with the menu options `k=v,...` set, each replacing the same menu's value or appended."""
    base = ':'.join(fqbn_.split(':')[:3])
    merged = {**menus(fqbn_), **menus(f'{base}:{options}')}
    return base + ':' + ','.join(f'{k}={v}' for k, v in merged.items())


# ---- selection

def buildable(example):
    return any(eligible(b, example) for b in P.BOARDS)


def unbuildable_examples():
    """Example dirs no board of the profile may build: a library's contract tests pin the list, since no build here
    compiles them."""
    return [e for e in examples() if not buildable(e)]


def hil_sketch_of(path):
    """The HIL sketch dir outside examples/ holding `path`, or None."""
    for sketches in P.HIL_SKETCHES.values():
        for e in sketches:
            s = source_of(sketch_id(e))
            if not is_example(s) and path.startswith(s + '/'):
                return s
    return None


def example_of(path):
    """The example sketch dir holding `path`, or None."""
    return next((ex for ex in examples() if path.startswith(ex + '/')), None)


def classify(path):
    """(effect, detail, reason) for one changed path, first match wins: an example sketch's own files, the profile's
    source rules, then the common ones. effect: family | shared | boards | sketches | example | hil_sketch |
    tests | fixture | hil | nothing | uncovered; `boards` builds every eligible sketch on the boards its detail names,
    `sketches` the sketch dirs its detail names on every representative."""
    ex = example_of(path)
    if ex:
        return 'example', ex, 'example sketch'
    own = P.classify_source(path)
    if own:
        return own
    if path == 'library.properties':
        return 'shared', None, 'name= and depends= decide which libraries every build may use'
    if path.startswith('src/'):
        return 'shared', None, 'shared library code'
    if is_example(path):
        if path.endswith(('.md', '.txt', '.js', '.json', '.py', '.html')):
            return 'nothing', None, 'example documentation or host-side helper'
        return 'uncovered', None, 'under examples/ but in no sketch dir'
    if path.startswith(BUILD_SCRIPTS):
        return 'tests', 'build', 'the build contract; its tests and smoke builds verify it'
    if path in fixtures():
        return 'fixture', path, 'a HIL fixture compiled into every sketch of its rig boards'
    sketch = hil_sketch_of(path)
    if sketch:
        return 'hil_sketch', sketch, 'a HIL sketch: built on its rig boards, the battery on every roster board'
    if path.startswith(HIL_CONTROL):
        return 'hil', None, 'the HIL harness or rosters: its tests, and the battery on every roster board'
    if path.startswith('.claude/test/'):
        name = Path(path).stem.removeprefix('test_')
        return ('tests', name, 'a contract test') if name in P.CONTRACT_TESTS else ('nothing', None, 'test helper')
    if path.endswith('.md') or path.startswith(P.NOTHING):
        return 'nothing', None, 'docs, agent or repo metadata'
    return 'uncovered', None, 'no rule classifies this path'


def select(paths, roster=None, only_examples=None):
    builds, tests, out_paths, uncovered = {}, set(), [], []
    hil_picked, hil_full = set(), False
    reps = [b for f in P.REPRESENTATIVES for b in P.REPRESENTATIVES[f]]

    def add(board, exs):
        builds.setdefault(board, set()).update(e for e in exs if eligible(board, e) and
                                               (only_examples is None or e in only_examples))

    for path in paths:
        effect, detail, reason = classify(path)
        out_paths.append({'path': path, 'rule': effect, 'reason': reason})
        if effect == 'uncovered':
            uncovered.append({'path': path, 'reason': reason})
        elif effect in ('family', 'shared', 'boards'):
            boards = (detail if effect == 'boards' else
                      P.REPRESENTATIVES[detail] if effect == 'family' else reps)
            for b in boards:
                add(b, examples())
            if roster:
                families = {P.BOARDS[b]['family'] for b in boards}
                hil_picked.update(b for b in roster if P.BOARDS[b]['family'] in families)
        elif effect == 'sketches':
            uncovered += [{'path': path, 'reason': f'{s} is eligible on no representative'} for s in detail
                          if not any(eligible(b, s) for b in reps)]
            for b in reps:
                add(b, detail)
        elif effect == 'example':
            if not buildable(detail):
                uncovered.append({'path': path, 'reason': 'sketch eligible on no board this contract builds'})
            named = with_named(detail)
            for b in P.BOARDS:
                add(b, named)
            if roster:
                hil_picked.update(b for b in roster if set(named) & set(hil_sketches(b)))
        elif effect == 'tests':
            tests.add(detail)
            if detail == 'build':
                for b in P.SMOKE_BOARDS:
                    add(b, hil_sketches(b)[:1])
        elif effect == 'fixture':
            boards = [b for b in P.BOARDS if P.BOARDS[b].get('fixture') == detail]
            for b in boards:
                add(b, hil_sketches(b))
            if roster:
                hil_picked.update(b for b in roster if b in boards)
        elif effect == 'hil_sketch':
            named = with_named(detail)
            for b in P.BOARDS:
                add(b, named)
            tests.update(hil_tests())
            hil_full = True
        elif effect == 'hil':
            tests.update(hil_tests())
            hil_full = True
    result = {
        'builds': {b: sorted(e) for b, e in sorted(builds.items()) if e},
        'tests': sorted(tests), 'paths': out_paths, 'uncovered': uncovered,
    }
    if roster is not None:
        result['hil'] = {'boards': sorted(roster) if hil_full else sorted(hil_picked), 'full': hil_full,
                         'uncovered': uncovered_by_roster(paths, roster)}
    return result


def hil_tests():
    """Every contract test but the build's: a change the battery covers can break any HIL script."""
    return {t for t in P.CONTRACT_TESTS if t != 'build'}


def reached_families(effect, detail):
    """The firmware families a change of this effect reaches: a HIL sketch (or an example one) those of the rig
    boards that build and run it, a fixture those of its boards. A harness or roster change (`hil`) reaches none:
    it changes no firmware, and `hil.full` already runs it on every roster board."""
    if effect == 'family':
        return {detail}
    if effect == 'shared':
        return set(P.REPRESENTATIVES)
    if effect == 'boards':
        return {P.BOARDS[b]['family'] for b in detail}
    if effect == 'fixture':
        return {b['family'] for b in P.BOARDS.values() if b.get('fixture') == detail}
    if effect in ('hil_sketch', 'example'):
        named = with_named(detail)
        return {P.BOARDS[b]['family'] for b in P.BOARDS for s in named
                if 'span' in P.BOARDS[b] and s in hil_sketches(b) and eligible(b, s)}
    return set()


def uncovered_by_roster(paths, roster):
    """Firmware families a change reaches that no roster board on this host runs."""
    reached = set()
    for path in paths:
        reached |= reached_families(*classify(path)[:2])
    covered = {P.BOARDS[b]['family'] for b in roster}
    return [{'family': f, 'reason': 'no roster board of this family on this host'} for f in sorted(reached - covered)]


def changed_paths(args):
    root = P.ROOT
    if args.scope:
        out = []
        for s in args.scope:
            p = (root / s).resolve()
            if p != root and root not in p.parents:
                fail(f'--scope {s} is outside this checkout')
            if p.is_dir():
                for f in p.rglob('*'):
                    if not f.is_file() or '.git' in f.parts:
                        continue
                    target = f.resolve()
                    if root not in target.parents:
                        fail(f'--scope {s}: {f.relative_to(root)} resolves to {target}, outside this checkout')
                    out.append(rel(target))
            else:
                out.append(rel(p))
        return sorted(set(out))
    if args.diff_file:
        return sorted({line.strip() for line in Path(args.diff_file).read_text().splitlines() if line.strip()})
    def names(cmd, *a):   # -z: a path keeps its spaces and is not C-quoted (core.quotePath)
        return {n for n in git(cmd, '-z', *a).split('\0') if n}
    base = git('merge-base', args.base, 'HEAD').strip()
    paths = names('diff', '--name-only', '--no-renames', base, 'HEAD')
    if args.worktree:
        paths |= names('diff', '--name-only', '--no-renames', 'HEAD')
        paths |= names('ls-files', '--others', '--exclude-standard')
    return sorted(paths)


def rig_roster(path):
    """{name: entry} of a HIL roster whose every board has a rig profile here, resolved through hil_boards (a
    registered board's name must be its registry name, its lock); ValueError naming why not."""
    try:
        roster = json.loads(Path(path).read_text())
        unknown = [b['name'] for b in roster['boards'] if b['name'] not in P.BOARDS or 'span' not in P.BOARDS[b['name']]]
        if unknown:
            raise ValueError(f'boards with no rig profile here: {unknown}')
        boards = {b['name']: b for b in hil_boards.resolve_roster(roster)['boards']}
        for name, b in boards.items():
            if (lock := hil_boards.lock_name(b)) != name:
                raise ValueError(f'{name}: its registry name is {lock}')
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ValueError(f'roster {path}: {e}')
    return boards


def load_roster(path):
    try:
        return rig_roster(path)
    except ValueError as e:
        fail(str(e))


# ---- dependencies

def depends(props_path):
    """A library.properties' `depends=` names, version constraints dropped; none when there is no such file."""
    if not Path(props_path).is_file():
        return []
    m = re.search(r'^depends=(.*)$', Path(props_path).read_text(errors='replace'), re.M)
    return [n for n in (re.sub(r'\s*\(.*\)\s*$', '', d).strip() for d in (m.group(1).split(',') if m else [])) if n]


def declared_dependencies():
    """library.properties `depends=` (a core has none) plus the profile's EXTRA_DEPENDENCIES, in order."""
    own = M().own_depends()
    return list(dict.fromkeys([*own, *P.EXTRA_DEPENDENCIES]))


def _cli_json(*args):
    try:
        p = subprocess.run(['arduino-cli', *args, '--format', 'json'], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        fail(f'arduino-cli not usable: {e}', remedy='install arduino-cli on PATH')
    if p.returncode:
        fail(f'arduino-cli {" ".join(args)}: {p.stderr.strip()}')
    return json.loads(p.stdout or '{}')


def tree_digest(root):
    """sha256 over a library dir's files (relative path and the bytes they resolve to, symlinked files and dirs
    followed, each dir once, a symlinked dir's target bound too, .git and the top-level UNDIGESTED dirs excluded):
    what a dependency's identity binds, dirty or not, git checkout or not; a build that read an excluded file fails
    (undigested_inputs). Schema 3 records carry this digest; a schema 2 record's bound those dirs too and is refused
    for a rebuild."""
    h, seen = hashlib.sha256(), set()
    root = Path(root)
    root_real = os.path.realpath(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=True):
        real = os.path.realpath(dirpath)
        if dirpath != str(root) and os.path.islink(dirpath):
            # retargeting a link to an already-walked dir changes what compiles through it
            h.update(b'link\0' + Path(dirpath).relative_to(root).as_posix().encode() + b'\0' +
                     os.path.relpath(real, root_real).encode() + b'\0')
        if real in seen:
            dirnames[:] = []
            continue
        seen.add(real)
        dirnames[:] = sorted(d for d in dirnames if d != '.git' and not (dirpath == str(root) and d in UNDIGESTED))
        for name in sorted(filenames):
            f = Path(dirpath) / name
            h.update(f.relative_to(root).as_posix().encode() + b'\0')
            h.update(f.read_bytes() if f.is_file() else b'<dangling>')
            h.update(b'\0')
    return h.hexdigest()


def _lib_identity(lib):
    entry = {'name': lib['name'], 'version': lib.get('version'), 'dir': lib['install_dir'],
             'location': lib.get('location'), 'sha256': tree_digest(lib['install_dir'])}
    git = platform_git(lib['install_dir'])
    if git:
        entry['git'] = git
    return entry


def core_bundled_names():
    """Names of the libraries any installed core bundles (arduino-cli's packages and the sketchbook's hardware/)."""
    dirs = _cli_json('config', 'dump').get('config', {}).get('directories', {})
    cores = []
    if dirs.get('data'):
        cores += Path(dirs['data']).glob('packages/*/hardware/*/*')
    if dirs.get('user'):
        cores += Path(dirs['user']).glob('hardware/*/*')
    return {name for d in cores for name in bundled_libraries(str(d))}


def prepared_dependencies():
    """{name: identity} of the declared dependencies and everything their own library.properties `depends=` names,
    transitively, as installed in the user's libraries, checked once before any compile; exit 2 naming the
    `arduino-cli lib install` line when one is missing. A user copy of a library a core bundles joins too, marked
    `shadowOnly` (unexplained_libraries admits it per build), so it is hashed before any compile like the rest.
    In a core a library it bundles is its own: never a user copy, its depends= read from the bundled one.
    Nothing is installed here: the environment is prepared beforehand, never during parallel builds."""
    installed = {}
    for item in _cli_json('lib', 'list').get('installed_libraries', []):
        lib = item.get('library', {})
        if lib.get('location') == 'user' and lib.get('name'):
            installed.setdefault(lib['name'], lib)
    own = M().own_bundled()
    order, missing, todo, seen_own = [], [], declared_dependencies(), set()
    while todo:
        name = todo.pop(0)
        if name in order or name in missing or name == P.LIBRARY_NAME or name in seen_own:
            continue
        if name in own:
            seen_own.add(name)
            props = Path(own[name]) / 'library.properties'
            todo += depends(props)
            continue
        if name not in installed:
            missing.append(name)
            continue
        order.append(name)
        todo += depends(Path(installed[name]['install_dir']) / 'library.properties')
    if missing:
        fail(f'dependencies not installed: {missing}',
             remedy='arduino-cli lib install ' + ' '.join(f'"{n}"' for n in missing))
    prepared = {n: _lib_identity(installed[n]) for n in order}
    for n in M().shadow_candidates(installed, order):
        prepared[n] = {**_lib_identity(installed[n]), 'shadowOnly': True}
    return prepared


def used_dependencies(prepared, rows):
    """The prepared dependencies the run binds: every declared one, and each shadowing user copy a build used, its
    `shadows` the core copy (the first by path when builds differ)."""
    shadows = {}
    for r in rows:
        for name, core_copy in r.get('shadows', {}).items():
            shadows[name] = min(shadows.get(name, core_copy), core_copy)
    return {n: ({k: v for k, v in dep.items() if k != 'shadowOnly'} | {'shadows': shadows[n]}
                if dep.get('shadowOnly') else dep)
            for n, dep in prepared.items() if not dep.get('shadowOnly') or n in shadows}


def undigested_inputs(deps, prepared):
    """The files a build read (`deps`, its dep_paths) under a prepared dependency's UNDIGESTED dirs, which its
    digest does not bind: `#include "build/x.h"` from a flat library's root or `"../build/x.h"` from src/."""
    excluded = [os.path.join(dep['dir'], d) for dep in prepared.values() for d in UNDIGESTED]
    lexical, real = {os.path.normpath(x) for x in excluded}, {os.path.realpath(x) for x in excluded}
    resolved = functools.lru_cache(maxsize=None)(os.path.realpath)

    def hit(token):
        # any dir prefix, as written (`..` resolved physically) or normalised, that is or resolves to an excluded
        # dir: catches aliases of the dependency, symlinked dirs at any level and a symlinked final file
        prefixes = {*Path(token).parents, *Path(os.path.normpath(token)).parents}
        return any(str(q) in lexical or resolved(str(q)) in real for q in prefixes)
    return sorted(t for t in deps if hit(t))


def dependency_drift(deps):
    """The dependencies whose files changed since they were resolved."""
    return [n for n, dep in deps.items() if tree_digest(dep['dir']) != dep['sha256']]


@functools.lru_cache(maxsize=None)
def bundled_libraries(platform_dir):
    """{name: dir} of the libraries a core ships under its libraries/."""
    out = {}
    for props in sorted(Path(platform_dir).glob('libraries/*/library.properties')):
        m = re.search(r'^name=(.*)$', props.read_text(errors='replace'), re.M)
        if m:
            out[m.group(1).strip()] = str(props.parent)
    return out


def within(path, dirs):
    """True when `path` sits inside one of `dirs` (None entries skipped)."""
    where = Path(path).resolve()
    return any(d and Path(d).resolve() in where.parents for d in dirs)


def unexplained_libraries(used, prepared, platform_dirs):
    """(bad, shadows): the used_libraries entries that are neither this library from its checkout, a prepared
    dependency from its installed dir, nor one bundled with a core the build used; and {name: core copy} of the
    prepared `shadowOnly` user copies this build used in place of its own core's (arduino-cli prefers the user's: the
    samd core's SPI includes Adafruit_ZeroDMA). Only this build's cores admit a shadow, so the verdict does not
    depend on what other builds ran."""
    bad, shadows = [], {}
    for lib in used:
        name, where = lib.get('name'), Path(lib.get('install_dir', '')).resolve()
        if name == P.LIBRARY_NAME:
            continue   # compile_sketch checks it came from the checkout
        if within(where, platform_dirs):
            continue
        dep = prepared.get(name)
        if dep and Path(dep['dir']).resolve() == where:
            if not dep.get('shadowOnly'):
                continue
            core_copy = next((c for d in platform_dirs if d for c in [bundled_libraries(d).get(name)] if c), None)
            if core_copy:
                shadows[name] = core_copy
                continue
        bad.append(f'{name} from {lib.get("install_dir")}')
    return bad, shadows


# ---- the two mechanics (M() picks one)

def _skip_listed(folder, platform):
    skip_txt = folder / '.skip.txt'
    return skip_txt.exists() and any(line.strip() == platform for line in skip_txt.read_text().splitlines())


class Library:
    """An Arduino library checkout: identified by library.properties, compiled with `--library ROOT` against the
    user's environment, so a core's bundled copy of a dependency may be shadowed by a user copy, and a header from
    another copy of the library is a warning."""
    IDENTITY_FILE = 'library.properties'
    ISOLATED = False      # no private arduino-cli config: compile_sketch reaches the checkout with --library
    FOREIGN_FAILS = False
    SOURCE_DIRS = SOURCE_DIRS   # an untracked file here would be missing from a record's patch

    @staticmethod
    def skipped(folder, platform):
        return _skip_listed(folder, platform)

    @staticmethod
    def own_depends():
        return depends(P.ROOT / 'library.properties')

    @staticmethod
    def own_bundled():
        return {}

    @staticmethod
    def shadow_candidates(installed, order):
        """User copies of libraries a core bundles, beyond the declared ones: prepared `shadowOnly`."""
        return sorted(set(installed) & core_bundled_names() - set(order) - {P.LIBRARY_NAME})

    @staticmethod
    def not_this_checkout(platform, build_platform, used_libs):
        used = [lib for lib in used_libs if lib.get('name') == P.LIBRARY_NAME]
        if not used or Path(used[0]['install_dir']).resolve() != P.ROOT:
            return f'{P.LIBRARY_NAME} came from {used[0]["install_dir"] if used else "nowhere"}, not this checkout'
        return None

    @staticmethod
    def build_key(example):
        return Path(example).name


class Core:
    """An Arduino platform checkout (the profile sets PLATFORM): identified by platform.txt, compiled through an
    isolated sketchbook linking to ROOT (cli_env), its bundled libraries its own; a header from another copy of the
    core fails the sketch, since the isolated environment reaches none."""
    IDENTITY_FILE = 'platform.txt'
    ISOLATED = True
    FOREIGN_FAILS = True
    SOURCE_DIRS = ('',)   # a core's whole tree is its source

    @staticmethod
    def skipped(folder, platform):
        return (folder / '.all.test.skip').exists()

    @staticmethod
    def own_depends():
        return []

    @staticmethod
    def own_bundled():
        return bundled_libraries(str(P.ROOT))

    @staticmethod
    def shadow_candidates(installed, order):
        return []

    @staticmethod
    def not_this_checkout(platform, build_platform, used_libs):
        wrong = [f'{p.get("id")} from {p.get("install_dir")}' for p in (platform, build_platform)
                 if not p.get('install_dir') or Path(p['install_dir']) != P.ROOT]
        return f'the platform came from {wrong}, not this checkout' if wrong else None

    @staticmethod
    def build_key(example):
        """Bundled libraries share example names: an example keys on its whole path (HIL sketches keep the basename
        the record keys on)."""
        return example.replace('/', '--') if is_example(example) else Path(example).name


# ---- build

def tool_version():
    return _cli_json('version').get('VersionString')


def foreign_headers(deps, cores=()):
    """Headers a build took (`deps`, its dep_paths) from another copy of this library (a core's bundled one, another
    checkout), or in a core from another copy of the core, each with its counterpart path here, whether the bytes
    match and whether it lies in one of the build's `cores`."""
    found, roots = {}, {}
    for token in deps:
        p = Path(os.path.realpath(token))   # a core's isolated sketchbook links to ROOT
        if P.ROOT in p.parents:
            continue
        root = library_root(p, roots)
        if root:
            counterpart = P.ROOT / p.relative_to(root)
            digest, exists = sha256(p), counterpart.exists()
            found[token] = {'path': token, 'counterpart': rel(counterpart) if exists else
                            p.relative_to(root).as_posix(), 'sha256': digest,
                            'matches': exists and digest == sha256(counterpart), 'core': within(p, cores)}
    return sorted(found.values(), key=lambda h: h['path'])


def dep_paths(build_dir):
    """The absolute paths, POSIX or drive-letter, a build's .d files name, each once, in no particular order."""
    seen = set()
    for dfile in Path(build_dir).rglob('*.d'):
        text = dfile.read_text(errors='replace').replace('\\\n', ' ')
        for token in make_words(text):
            if not token.endswith(':') and (token.startswith('/') or re.match(r'[A-Za-z]:[\\/]', token)):
                seen.add(token)
    return list(seen)


def make_words(text):
    """The file names of a .d file's text, GCC's Make quoting (libcpp/mkdeps munge(), 7.3 through master) undone:
    2N+1 backslashes before a space or tab are N and the blank, 2N before one are N ending the name, `\\#` is `#`
    and `$$` is `$`; any other backslash is literal."""
    words, word, i = [], [], 0
    while i < len(text):
        c = text[i]
        if c == '\\':
            j = i
            while j < len(text) and text[j] == '\\':
                j += 1
            n, nxt = j - i, text[j:j + 1]
            if nxt in (' ', '\t'):
                word.append('\\' * (n // 2) + (nxt if n % 2 else ''))
                i = j + n % 2
            elif nxt == '#':
                word.append('\\' * (n - 1) + '#')
                i = j + 1
            else:
                word.append('\\' * n)
                i = j
        elif c == '$' and text[i + 1:i + 2] == '$':
            word.append('$')
            i += 2
        elif c.isspace():
            if word:
                words.append(''.join(word))
                word = []
            i += 1
        else:
            word.append(c)
            i += 1
    if word:
        words.append(''.join(word))
    return words


def core_tinyusb(deps):
    """[{root, version, ref, headers}] per copy of the TinyUSB an ESP32 core bundles (esp32-arduino-lib-builder's
    include/arduino_tinyusb) that a build's `deps` (its dep_paths) name: its tusb_option.h TUSB_VERSION, the
    lib-builder's versions.txt `tinyusb:` line, each None when unreadable, and the headers taken from it.
    Informational only."""
    copies = {}
    for token in deps:
        parts = Path(token).parts
        if 'arduino_tinyusb' in parts:
            root = Path(*parts[:parts.index('arduino_tinyusb') + 1])
            copies.setdefault(root, []).append(token)
    return [{'root': str(root), 'version': _tusb_version(root / 'tinyusb/src/tusb_option.h'),
             'ref': _versions_txt(root.parent.parent / 'versions.txt', 'tinyusb'), 'headers': sorted(headers)}
            for root, headers in sorted(copies.items())]


def _read_text(path):
    """The file's text, None when it cannot be read."""
    try:
        return Path(path).read_text(errors='replace')
    except OSError:
        return None


def _tusb_version(option_h):
    text = _read_text(option_h)
    if text is None:
        return None
    parts = [re.search(rf'^\s*#\s*define\s+TUSB_VERSION_{k}\s+(\d+)\b', text, re.M)
             for k in ('MAJOR', 'MINOR', 'REVISION')]
    return '.'.join(m.group(1) for m in parts) if all(parts) else None


def _versions_txt(path, name):
    text = _read_text(path)
    if text is None:
        return None
    m = re.search(rf'^{re.escape(name)}:\s*(.+?)\s*$', text, re.M)
    return m.group(1) if m else None


def library_root(path, cache):
    """The root of the copy of this library (a core: of this platform, by platform.txt `name=`) that `path` sits in,
    or None."""
    walked, root = [], None
    for parent in path.parents:
        if parent in cache:
            root = cache[parent]
            break
        walked.append(parent)
        props = parent / M().IDENTITY_FILE
        if props.exists():
            name = re.search(r'^name=(.*)$', props.read_text(errors='replace'), re.M)
            root = parent if name and name.group(1).strip() == P.LIBRARY_NAME else None
            break
    for d in walked:   # every dir walked resolves to the same answer, a root or none
        cache[d] = root
    return root


def sketch_source(board, example, build_dir):
    """The sketch dir to compile: the example, or for a board with a `fixture` a copy of it beside the build dir with
    the fixture added (examples stay untouched), one per build key and named as the sketch, as arduino-cli needs."""
    fixture, source = P.BOARDS[board].get('fixture'), source_of(example)
    if not fixture:
        return P.ROOT / source
    copy = build_dir.parent / '.sketch' / build_dir.name / Path(source).name
    shutil.rmtree(copy, ignore_errors=True)
    shutil.copytree(P.ROOT / source, copy)
    shutil.copy2(P.ROOT / fixture, copy / Path(fixture).name)
    return copy


def cli_env(at, prepared):
    """A core's isolated arduino-cli environment under `at`: a config whose directories.user is a sketchbook with
    hardware/<vendor>/<arch> linked to ROOT and libraries/ holding links to the prepared dependencies only, so no user
    copy shadows a library the core bundles and no other copy of the core is in reach; data (toolchains) and
    downloads stay the user's. Returns the config path."""
    vendor, arch = P.PLATFORM.split(':')
    shutil.rmtree(at, ignore_errors=True)
    (at / 'sketchbook' / 'hardware' / vendor).mkdir(parents=True)
    (at / 'sketchbook' / 'hardware' / vendor / arch).symlink_to(P.ROOT, target_is_directory=True)
    libs = at / 'sketchbook' / 'libraries'
    libs.mkdir()
    for dep in prepared.values():
        (libs / Path(dep['dir']).name).symlink_to(Path(dep['dir']).resolve(), target_is_directory=True)
    config = _cli_json('config', 'dump').get('config', {})
    config.setdefault('directories', {})['user'] = str(at / 'sketchbook')
    path = at / 'arduino-cli.yaml'
    path.write_text(json.dumps(config))   # JSON is YAML
    return path


PREFIX_MAP_KEYS = ('compiler.c.extra_flags', 'compiler.cpp.extra_flags', 'compiler.S.extra_flags')
_resolved = {}


def prefix_mapped(fqbn_, sketch, config, properties):
    """`properties` with -ffile-prefix-map (GCC 8 or later) appended to the FQBN's resolved per-language extra flags
    (PREFIX_MAP_KEYS, as arduino-cli resolves them with `properties`, none lost), mapping the isolated environment's
    per-process dir (config's) to `.arduino-cli`: a __FILE__ the image embeds (SPI.cpp's assert) and the debug paths
    then name no PID. A platform whose recipes leave those keys out gets no mapping. RuntimeError when arduino-cli
    cannot resolve them."""
    key = (fqbn_, str(config), tuple(properties))
    if key not in _resolved:
        cmd = ['arduino-cli', 'compile', '--fqbn', fqbn_, '--config-file', str(config), '--show-properties=unexpanded',
               '--format', 'json', *[a for prop in properties for a in ('--build-property', prop)], str(sketch)]
        listed = None
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if not p.returncode:
                listed = json.loads(p.stdout).get('builder_result', {}).get('build_properties')
        except (OSError, subprocess.TimeoutExpired, ValueError) as e:
            raise RuntimeError(f'arduino-cli --show-properties: {e}')
        if not isinstance(listed, list):
            why = (p.stderr.strip().splitlines() or ['no properties listed'])[-1]
            raise RuntimeError(f'arduino-cli --show-properties: {why}')
        _resolved[key] = dict(prop.partition('=')[::2] for prop in listed)
    flag = f'"-ffile-prefix-map={Path(config).parent}=.arduino-cli"'
    return [prop for prop in properties if prop.partition('=')[0] not in PREFIX_MAP_KEYS] + \
        [f'{k}=' + ' '.join(v for v in (_resolved[key].get(k, ''), flag) if v) for k in PREFIX_MAP_KEYS]


def compile_sketch(board, example, build_dir, properties, prepared, config=None):
    shutil.rmtree(build_dir, ignore_errors=True)
    build_dir.mkdir(parents=True)
    fqbn_ = fqbn(board, example)
    sketch = sketch_source(board, example, build_dir)
    if config:
        try:
            properties = prefix_mapped(fqbn_, sketch, config, properties)
        except RuntimeError as e:
            return {'board': board, 'example': example, 'status': 'error', 'buildDir': rel(build_dir),
                    'firstError': str(e)}
    cmd = ['arduino-cli', 'compile', '--clean', '--format', 'json', '--warnings', 'all', '--fqbn', fqbn_,
           *(['--config-file', str(config)] if config else ['--library', str(P.ROOT)]), '--build-path', str(build_dir)]
    for prop in properties:
        cmd += ['--build-property', prop]
    cmd.append(str(sketch))
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=COMPILE_TIMEOUT)
    except OSError as e:
        return {'board': board, 'example': example, 'status': 'error', 'buildDir': rel(build_dir),
                'firstError': f'arduino-cli: {e}', 'remedy': 'install arduino-cli on PATH'}
    except subprocess.TimeoutExpired:
        return {'board': board, 'example': example, 'status': 'failed', 'buildDir': rel(build_dir),
                'firstError': f'arduino-cli timed out after {COMPILE_TIMEOUT}s'}
    log = build_dir / 'check_build.log'
    log.write_text(' '.join(cmd) + '\n' + p.stdout + '\n' + p.stderr)
    row = {'board': board, 'example': example, 'buildDir': rel(build_dir), 'log': rel(log)}
    try:
        out = json.loads(p.stdout)
    except ValueError:
        out = {}
    err = (out.get('compiler_err') or '') + p.stderr
    if p.returncode or not out.get('success'):
        missing = re.search(r'(Platform .* is not found|platform not installed|Error resolving FQBN[^\n]*)', err)
        if missing:
            row.update(status='error', firstError=missing.group(0),
                       remedy=f'arduino-cli core install {":".join(fqbn_.split(":")[:2])}')
        else:
            lines = [ln for ln in err.splitlines() if 'error' in ln.lower()]
            row.update(status='failed', firstError=(lines or err.strip().splitlines()[-1:] or ['(no output)'])[0])
        return row
    result = out.get('builder_result', {})
    used_libs = result.get('used_libraries', [])
    platform = result.get('board_platform') or {}
    build_platform = result.get('build_platform') or {}
    # a core's platform is reported through the isolated sketchbook's link to ROOT: name the dir it resolves to
    platform, build_platform = ({**p, 'install_dir': os.path.realpath(p['install_dir'])} if p.get('install_dir')
                                else p for p in (platform, build_platform))
    wrong = M().not_this_checkout(platform, build_platform, used_libs)
    if wrong:
        row.update(status='failed', firstError=wrong)
        return row
    cores = [platform.get('install_dir'), build_platform.get('install_dir')]
    bad, shadows = unexplained_libraries(used_libs, prepared, cores)
    if bad:
        row.update(status='failed', firstError=f'compiled against libraries outside the prepared dependencies and '
                   f'the core: {bad}', remedy='add them to library.properties depends= or the profile\'s '
                   'EXTRA_DEPENDENCIES, then arduino-cli lib install them')
        return row
    if 'chip' in P.BOARDS[board]:
        # flash_args names the core's boot_app0.bin beside the build's images: snapshot it into the build dir
        boot_app0 = Path(platform.get('install_dir', '')) / BOOT_APP0
        if not boot_app0.is_file():
            row.update(status='failed', firstError=f'{boot_app0} missing: the ESP core layout changed')
            return row
        shutil.copy2(boot_app0, build_dir / boot_app0.name)
    deps = dep_paths(build_dir)
    unbound = undigested_inputs(deps, prepared)
    if unbound:
        row.update(status='failed', firstError=f'compiled dependency files under {"/, ".join(UNDIGESTED)}/, which '
                   f'its digest does not bind: {unbound[:3]}', remedy='move them out of those dirs')
        return row
    headers = foreign_headers(deps, cores)
    if M().FOREIGN_FAILS and headers:
        row.update(status='failed', foreignHeaders=headers,
                   firstError=f'compiled against another copy of the core: {[h["path"] for h in headers][:3]}')
        return row
    row.update(status='ok', fqbn=fqbn_, platform=platform, buildPlatform=build_platform, shadows=shadows,
               vidPid=P.vid_pid(build_dir, board, None), foreignHeaders=headers,
               coreTinyUSB=core_tinyusb(deps),
               libraries=[{'name': lib.get('name'), 'version': lib.get('version'), 'dir': lib.get('install_dir')}
                          for lib in used_libs],
               artifacts=sorted(rel(f) for f in build_dir.glob('*.ino.*') if f.suffix in ('.elf', '.hex', '.bin',
                                                                                            '.uf2', '.map')))
    return row


def build_key(example):
    """The build dir name of a sketch under <root>/<board>/: its basename, or in a core, whose bundled libraries
    share example names, its whole path for an example (HIL sketches keep the basename the record keys on)."""
    return M().build_key(example)


def basename_clashes(plan):
    """Pairs of one board's sketches sharing a build key: both would build into, and the HIL record key on,
    <root>/<board>/<key>, the second replacing the first."""
    clashes = []
    for board, exs in plan.items():
        seen = {}
        for e in exs:
            first = seen.setdefault(build_key(e), e)
            if first != e:
                clashes.append(f'{board}: {first} and {e}')
    return clashes


def build_all(jobs, plan, root, properties, prepared, config=None):
    clashes = basename_clashes(plan)
    if clashes:
        fail(f'sketches sharing a basename would build into one dir: {"; ".join(clashes)}; rename one')
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(compile_sketch, b, e, root / b / build_key(e), properties, prepared, config)
                   for b, exs in plan.items() for e in exs]
        for f in concurrent.futures.as_completed(futures):
            rows.append(f.result())
    return sorted(rows, key=lambda r: (r['board'], r['example']))


def run_tests(names):
    """One row per selected test. With PIN_TEST selected and its bootstrap there, a selected DISCOVERED script is not
    run again: the bootstrap's `test` ran it, and its row (coveredBy) carries that run's status."""
    covering = PIN_TEST in names and (P.ROOT / PIN_BOOTSTRAP).exists()
    rows = []
    for name in names:
        if name == PIN_TEST:
            script, argv, cwd = P.ROOT / PIN_BOOTSTRAP, ['test'], P.ROOT
        else:
            script, argv, cwd = P.ROOT / P.CONTRACT_TESTS[name], [], None
        if not script.exists():
            rows.append({'test': name, 'status': 'error', 'firstError': f'{rel(script)} missing'})
        elif covering and name != PIN_TEST and re.fullmatch(DISCOVERED, P.CONTRACT_TESTS[name]):
            rows.append({'test': name, 'coveredBy': PIN_TEST})
        else:
            p = subprocess.run([sys.executable, str(script), *argv], capture_output=True, text=True, timeout=600, cwd=cwd)
            rows.append({'test': name, 'status': 'ok' if p.returncode == 0 else 'failed',
                         'firstError': '' if p.returncode == 0 else (p.stderr.strip().splitlines() or ['?'])[-1]})
    pin = next((r for r in rows if r['test'] == PIN_TEST), None)
    for r in rows:
        if 'coveredBy' in r:
            r.update(status=pin['status'], firstError=pin['firstError'])
    return rows


# ---- images

MAX_PHNUM = 64   # a linked firmware has a handful; elf_section_spans scans them all for each section


def _elf32(path):
    data = Path(path).read_bytes()
    if data[:4] != b'\x7fELF' or data[4] != 1 or data[5] != 1:
        raise ValueError(f'{path}: not a little-endian ELF32')
    return data


def _segments(data):
    """(p_offset, p_paddr, p_filesz) of every PT_LOAD with file bytes."""
    phoff, = struct.unpack_from('<I', data, 28)
    phentsize, phnum = struct.unpack_from('<HH', data, 42)
    if phnum > MAX_PHNUM:
        raise ValueError(f'{phnum} ELF program headers, more than {MAX_PHNUM}')
    out = []
    for i in range(phnum):
        p_type, p_offset, _, p_paddr, p_filesz = struct.unpack_from('<IIIII', data, phoff + i * phentsize)
        if p_type == 1 and p_filesz:
            out.append((p_offset, p_paddr, p_filesz))
    return out


def elf_load_spans(path):
    """[(start, end)] the ELF's PT_LOAD segments write, by physical (load) address: what an ELF flash writes, ELF
    headers and padding included when a segment starts below the first section (the SAMD core's does, at 0)."""
    return merge(sorted((pa, pa + n) for _, pa, n in _segments(_elf32(path))))


def elf_section_spans(path):
    """[(start, end)] of the allocated sections with file bytes, at their load addresses: what objcopy puts in a
    HEX or BIN."""
    data = _elf32(path)
    segments = _segments(data)
    shoff, = struct.unpack_from('<I', data, 32)
    shentsize, shnum = struct.unpack_from('<HH', data, 46)
    spans = []
    for i in range(shnum):
        _, sh_type, sh_flags, _, sh_offset, sh_size = struct.unpack_from('<IIIIII', data, shoff + i * shentsize)
        if sh_flags & 0x2 and sh_type != 8 and sh_size:   # SHF_ALLOC, not SHT_NOBITS
            for off, pa, n in segments:
                if off <= sh_offset and sh_offset + sh_size <= off + n:
                    spans.append((pa + sh_offset - off, pa + sh_offset - off + sh_size))
                    break
    return merge(sorted(spans))


def elf_symbols(path, names):
    """{name: value} of the ELF32's .symtab symbols named in `names` (absent ones left out)."""
    data = _elf32(path)
    shoff, = struct.unpack_from('<I', data, 32)
    shentsize, shnum = struct.unpack_from('<HH', data, 46)
    headers = [struct.unpack_from('<IIIIIIIIII', data, shoff + i * shentsize) for i in range(shnum)]
    out, want = {}, set(names)
    for h in headers:
        if h[1] != 2:   # SHT_SYMTAB
            continue
        strtab = headers[h[6]]
        for off in range(h[4], h[4] + h[5], 16):
            st_name, st_value = struct.unpack_from('<II', data, off)
            end = data.index(b'\0', strtab[4] + st_name)
            name = data[strtab[4] + st_name:end].decode(errors='replace')
            if name in want:
                out[name] = st_value
    return out


def hex_runs(path):
    """[(start, bytes)] contiguous runs of an Intel HEX file."""
    runs, base = [], 0   # [(start, bytearray)]
    for line in Path(path).read_text().splitlines():
        rec = bytes.fromhex(line.strip()[1:])
        if sum(rec) & 0xff:
            raise ValueError(f'{path}: bad checksum')
        addr, kind, payload = int.from_bytes(rec[1:3], 'big'), rec[3], rec[4:4 + rec[0]]
        if kind == 0:
            start = base + addr
            if runs and runs[-1][0] + len(runs[-1][1]) == start:
                runs[-1][1].extend(payload)
            else:
                runs.append((start, bytearray(payload)))
        elif kind == 2:
            base = int.from_bytes(payload, 'big') << 4
        elif kind == 4:
            base = int.from_bytes(payload, 'big') << 16
        elif kind == 1:
            break
    return [(start, bytes(data)) for start, data in runs]


def write_hex(runs, path):
    """Intel HEX of [(start, bytes)] runs (hex_runs' inverse): extended linear address records, 16 data bytes a line."""
    lines, upper = [], None
    for start, data in runs:
        for off in range(0, len(data), 16):
            addr, chunk = start + off, data[off:off + 16]
            if addr >> 16 != upper:
                upper = addr >> 16
                lines.append(bytes([2, 0, 0, 4]) + upper.to_bytes(2, 'big'))
            lines.append(bytes([len(chunk)]) + (addr & 0xffff).to_bytes(2, 'big') + b'\0' + chunk)
    lines.append(bytes([0, 0, 0, 1]))
    Path(path).write_text(''.join(f':{r.hex().upper()}{(-sum(r)) & 0xff:02X}\n' for r in lines))


def base_runs(board, root=None):
    """([(start, bytes)] of the board's base HEX files (BOARDS `base`) outside its `base_exclude` ranges, sorted, or
    None (no base), and '' or why they cannot be a base: no run outside the excluded ranges, a run partly excluded, two
    runs overlapping or one inside the board's span, where its sketches load."""
    files = P.BOARDS[board].get('base')
    if not files:
        return None, ''
    exclude = [tuple(r) for r in P.BOARDS[board].get('base_exclude', ())]
    lo, hi = P.BOARDS[board]['span']
    runs = []
    for f in files:
        for start, data in hex_runs(Path(root or P.ROOT) / f):
            end = start + len(data)
            if any(a <= start and end <= b for a, b in exclude):
                continue
            if any(start < b and a < end for a, b in exclude):
                return None, f'{f}: [{start:#x}, {end:#x}) is partly inside an excluded range {exclude}'
            if start < hi and lo < end:
                return None, f'{f}: [{start:#x}, {end:#x}) overlaps the board span [{lo:#x}, {hi:#x})'
            runs.append((start, data))
    if not any(data for _, data in runs):   # nothing to verify would pass as matched
        return None, f'{", ".join(files)}: no runs outside the excluded ranges'
    runs.sort()
    for (a, da), (b, _) in zip(runs, runs[1:]):
        if a + len(da) > b:
            return None, f'base runs at {a:#x} and {b:#x} overlap'
    return runs, ''


def esp_segments(build_dir, lo):
    """([(offset, file)], '') of the build's flash_args (the ESP core writes it: a line of options, then one
    "<offset> <file>" per line), or (None, why): no image on the options line, every file present in the build dir,
    offsets ascending and not overlapping."""
    try:
        lines = (Path(build_dir) / 'flash_args').read_text().splitlines()
    except OSError as e:
        return None, f'flash_args: {e}'
    options = lines[0].split() if lines else []
    if len(options) % 2 or not all(w.startswith('--') for w in options[::2]):
        return None, f'flash_args first line {lines[:1]}: want only "--option value" pairs'
    segments, end = [], lo
    for line in lines[1:]:
        words = line.split()
        if not words:
            continue
        if len(words) != 2 or not re.fullmatch(r'0x[0-9a-fA-F]+', words[0]):
            return None, f'flash_args line {line!r}: want "<offset> <file>"'
        off, name = int(words[0], 16), words[1]
        path = Path(build_dir) / name
        if '/' in name or not path.is_file():
            return None, f'flash_args names {name}, which is not a file in the build dir'
        if off < end:
            return None, f'flash_args {name} at {off:#x} overlaps the previous image (ends {end:#x})'
        segments.append((off, name))
        end = off + path.stat().st_size
    if not segments:
        return None, 'flash_args names no image'
    return segments, ''


def merge(spans):
    out = []
    for s, e in spans:
        if out and out[-1][1] == s:
            out[-1] = (out[-1][0], e)
        else:
            out.append((s, e))
    return out


# ---- HIL record

def worktree_status(subs=None):
    """`git status --porcelain` of the checkout, plus `~<state> <path>` for each submodule (`subs`, by default
    submodules()), at any depth, not at its gitlink (state + - U) or whose own worktree has changes (~~): an `ignore`
    setting at any level hides both from the superproject's status."""
    status = git('status', '--porcelain', '--untracked-files=all')
    status += ''.join(f'~{"~" if s["state"] == " " else s["state"]} {s["path"]}\n'
                      for s in (submodules() if subs is None else subs) if s['state'] != ' ' or s['dirty'])
    return status


def untracked_source():
    """Untracked files under SOURCE_DIRS, which a record's patch (`git diff HEAD`) leaves out; -z: a path keeps its
    spaces and is not C-quoted (core.quotePath)."""
    dirs = getattr(P, 'SOURCE_DIRS', M().SOURCE_DIRS)
    return [n for n in git('ls-files', '--others', '--exclude-standard', '-z').split('\0') if n and n.startswith(dirs)]


def source_identity():
    subs = submodules()
    status = worktree_status(subs)
    diff = git('diff', 'HEAD', '--binary')
    ident = {'head': git('rev-parse', 'HEAD').strip(), 'dirty': bool(status.strip()),
             'diffSha256': hashlib.sha256(diff.encode()).hexdigest(), 'status': status}
    if subs:
        ident['submodules'] = subs
    return ident, diff


def _submodule_status(line):
    """(state, commit, path) of one `git submodule status` line, None when it is not one."""
    m = re.match(r'^([ +\-U])([0-9a-f]+) (.+)$', line)
    if not m:
        return None
    state, commit, path = m.groups()
    if state in ' +':   # git appends ` (<describe>)` to these only; the path itself may hold spaces
        path = re.sub(r' \([^ ]*\)$', '', path)
    return state, commit, path


def submodules():
    """[{path, commit, state}] of the checkout's submodules, recursive: state is git's status prefix, ' ' at the
    gitlink, '-' not initialised, '+' at another commit, 'U' conflicted. A core bundles libraries this way."""
    out = []
    for line in git('submodule', 'status', '--recursive').splitlines():
        parsed = _submodule_status(line)
        if parsed:
            state, commit, path = parsed
            dirty = False
            if state != '-':   # =dirty: nested worktrees are their own entries; a gitlink staged here still shows
                dirty = bool(git('-C', path, 'status', '--porcelain', '--untracked-files=all',
                                 '--ignore-submodules=dirty').strip())
            out.append({'path': path, 'commit': commit, 'state': state, 'dirty': dirty})
    return out


def submodule_problems(ident):
    """Why the checkout's submodules keep a record from binding their bytes, [] when they do not: each must be
    initialised at its gitlink, and clean (the record's patch carries no submodule content)."""
    subs = ident.get('submodules', [])
    return [f'{s["path"]} is {"not initialised" if s["state"] == "-" else "not at its gitlink"}'
            for s in subs if s['state'] != ' '] + [f'{s["path"]} has changes' for s in subs
                                                   if s['state'] == ' ' and s['dirty']]


def _git_at(where, *args):
    return subprocess.run(['git', '-C', str(where), *args], capture_output=True, env=_git_env())


def platform_git(install_dir, content=False):
    """{commit, dirty} of the git checkout at install_dir, None when it is not one. With `content`, also `content`:
    a sha256 over what its bytes add to that commit (content_digest), or None with `contentError` naming the input
    it could not read. `dirty` excludes untracked files. Records read this after compilation, not from an input
    snapshot; a non-git Board Manager core has id/version provenance only."""
    p = _git_at(install_dir, 'rev-parse', 'HEAD')
    if p.returncode:
        return None
    dirty = _git_at(install_dir, 'status', '--porcelain', '--untracked-files=no').stdout.strip()
    out = {'commit': p.stdout.decode().strip(), 'dirty': bool(dirty)}
    if content:
        try:
            out['content'] = content_digest(install_dir)
        except (OSError, RuntimeError) as e:
            out.update(content=None, contentError=str(e))
    return out


def content_digest(top):
    """sha256 over a git checkout's bytes beyond its HEAD, from structured inputs only (no diff text, so no git
    presentation setting enters it): each submodule's state, commit and path (`git submodule status --recursive`),
    then for the checkout and each initialised submodule every tracked path that differs from its own HEAD (status,
    mode, current bytes; a link by its target text, not the referenced bytes) and every untracked file not ignored,
    each field length-framed.
    Ignored files are not bound. RuntimeError or OSError when an input cannot be read."""
    def run(where, *args):
        p = _git_at(where, *args)
        if p.returncode:
            raise RuntimeError(f'git -C {where} {" ".join(args)}: {p.stderr.decode(errors="replace").strip()}')
        return p.stdout

    h = hashlib.sha256()

    def frame(*fields):
        for f in fields:
            h.update(len(f).to_bytes(8, 'big') + f)

    def entry(f):
        if f.is_symlink():
            return b'link', os.fsencode(os.readlink(f))
        if f.is_dir():
            raise RuntimeError(f'{f}: an untracked repository, its bytes unbound')
        return b'file', f.read_bytes()

    top = Path(top)
    repos = ['.']
    for line in os.fsdecode(run(top, 'submodule', 'status', '--recursive')).splitlines():
        parsed = _submodule_status(line)
        if not parsed:
            raise RuntimeError(f'git -C {top} submodule status: unparsed line {line!r}')
        state, commit, path = parsed
        frame(b'submodule', state.encode(), commit.encode(), os.fsencode(path))
        if state != '-':   # not initialised: no worktree
            repos.append(path)
    for repo in repos:
        where = top / repo
        frame(b'repo', os.fsencode(repo))
        raw = run(where, 'diff', 'HEAD', '--raw', '-z', '--no-renames', '--no-ext-diff', '--ignore-submodules=all')
        fields = raw.split(b'\0')
        # ":<old mode> <new mode> <old> <new> <status>", path; by path, as diff.orderFile reorders them
        for meta, name in sorted(zip(fields[0::2], fields[1::2]), key=lambda e: e[1]):
            _, mode, _, _, status = meta.split()
            frame(b'tracked', name, status, mode, *((b'deleted', b'') if status == b'D' else
                                                     entry(where / os.fsdecode(name))))
        for name in sorted(n for n in run(where, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0')
                           if n):
            frame(b'untracked', name, *entry(where / os.fsdecode(name)))
    return h.hexdigest()


def contract_digests():
    return {f: sha256(P.ROOT / f) for f in P.CONTRACT_FILES if (P.ROOT / f).is_file()}


def contract_identity():
    """What a HIL record binds besides its images: the library's contract files by sha256, and the agentrc closure
    this process loaded in agentrc_source's portable form, {commit, sha256} (the digests as loaded). The harness
    admits a record only when the contract files and the agentrc closure's bytes match; the commit is provenance."""
    return {'contract': contract_digests(), 'agentrc': agentrc_source.binding(P.AGENTRC)}


def agentrc_mismatch(recorded, *, check_drift=True):
    """Why a record's agentrc binding is not this process's closure ('' when it is): agentrc_source.mismatch on the
    bytes, the commit provenance only."""
    return agentrc_source.mismatch(recorded, P.AGENTRC, commit=False, check_drift=check_drift)


def image_fields(image, build_dir, root, lo, hi):
    """(the record fields of the sketch built in `build_dir`, its paths `root`-relative, what `image` flashes and writes
    read from the files themselves, '') or (None, why): one it needs is missing, or it writes outside [lo, hi)."""
    elf, hexfile = next(build_dir.glob('*.ino.elf'), None), next(build_dir.glob('*.ino.hex'), None)
    if not elf:
        return None, 'the build made no ELF'
    files, segments = [elf] + ([hexfile] if hexfile else []), None
    if image == 'elf':
        spans = elf_load_spans(elf)
    elif image == 'esptool':
        segments, why = esp_segments(build_dir, lo)
        if why:
            return None, why
        spans = [[off, off + (build_dir / name).stat().st_size] for off, name in segments]
        files += [build_dir / 'flash_args'] + [build_dir / name for _, name in segments]
    elif not hexfile:
        return None, 'a J-Link board flashes the HEX, and this build made none'
    else:
        spans = merge([(s, s + len(b)) for s, b in hex_runs(hexfile)])
        if spans != elf_section_spans(elf):
            return None, f'HEX runs {spans} differ from the ELF sections {elf_section_spans(elf)}'
    if not spans or any(s < lo or e > hi for s, e in spans):
        return None, f'the {image.upper()} writes {[(hex(s), hex(e)) for s, e in spans]} outside the board span ' \
                     f'[{lo:#x}, {hi:#x})'
    paths = {f: f.relative_to(root).as_posix() for f in files}
    return {'elf': paths[elf], 'hex': paths[hexfile] if hexfile else None, 'image': image,
            'loadSpans': [[s, e] for s, e in spans], 'sha256': {p: sha256(f) for f, p in paths.items()},
            **({'segments': [[o, n] for o, n in segments]} if segments else {})}, ''


def board_image(board, flasher):
    """(the image kind `flasher` writes on `board`, base_runs(board)'s runs, '') or (None, None, why)."""
    if flasher not in IMAGE_KIND:
        return None, None, f'{board}: flasher {flasher!r} has no image kind; must be one of {sorted(IMAGE_KIND)}'
    base, why = base_runs(board)
    if why:
        return None, None, f'{board}: base image: {why}'
    if base is not None and flasher != 'jlink':
        return None, None, f'{board}: a base image is checked and written through J-Link only, this roster flashes ' \
                           f'it with {flasher}'
    return IMAGE_KIND[flasher], base, ''


def checkout_fields(board, roster_path, base):
    """The record fields this checkout decides, whoever built the images: `base` is base_runs(board)'s."""
    return {'library': P.LIBRARY_NAME, 'board': board, 'fqbn': P.BOARDS[board]['fqbn'],
            'roster': {'path': rel(roster_path), 'sha256': sha256(roster_path)}, **contract_identity(),
            'agentrcSource': {'source': P.AGENTRC['source'], 'dirty': P.AGENTRC['dirty']},
            'span': list(P.BOARDS[board]['span']), 'role': role(board),
            **({'chip': P.BOARDS[board]['chip']} if 'chip' in P.BOARDS[board] else {}),
            **({'base': {'files': {f: sha256(P.ROOT / f) for f in P.BOARDS[board]['base']},
                         'segments': [[s, s + len(d)] for s, d in base]}} if base is not None else {})}


def make_record(args, board, rows, before, diff, roster_path, prepared):
    """The HIL's build record, or (None, error)."""
    after, _ = source_identity()
    if {k: before[k] for k in ('head', 'diffSha256', 'status')} != {k: after[k] for k in ('head', 'diffSha256',
                                                                                          'status')}:
        return None, 'the source changed while building'
    lo, hi = P.BOARDS[board]['span']
    entry = rig_roster(roster_path)[board]
    image, base, why = board_image(board, entry['flasher']['name'])
    if why:
        return None, why
    host = role(board) == 'host'
    sketches = {}
    for row in rows:
        build_dir = P.ROOT / row['buildDir']
        vid_pid = None if host else P.vid_pid(build_dir, board, entry)
        if not vid_pid and not host:
            return None, f'{row["example"]}: its VID:PID could not be resolved (the profile\'s vid_pid)'
        fields, why = image_fields(image, build_dir, P.ROOT, lo, hi)
        if why:
            return None, f'{row["example"]}: {why}'
        if not args.experimental:
            # a core's bundled copy lags the library between core releases: recorded, the report shows the drift
            bad = [h['path'] for h in row['foreignHeaders'] if not h['matches'] and not h['core']]
            if bad:
                return None, f'{row["example"]}: compiled against headers outside the core that differ from this ' \
                             f'checkout: {bad}'
        extra = {}
        if getattr(P, 'record_check', None):
            extra, why = P.record_check(board, {**row, 'loadSpans': [tuple(x) for x in fields['loadSpans']]}, build_dir, entry)
            if why:
                return None, f'{row["example"]}: {why}'
        if Path(row['example']).name in sketches:
            return None, f'{row["example"]}: another sketch of this record has its basename'
        sketches[Path(row['example']).name] = {
            'example': row['example'], 'fqbn': row.get('fqbn', P.BOARDS[board]['fqbn']), 'buildDir': row['buildDir'],
            **fields, 'vidPid': vid_pid, 'foreignHeaders': row['foreignHeaders'], 'libraries': row.get('libraries', []),
            **({'source': source_of(row['example'])} if row['example'] in named_builds() else {}),
            **(extra or {}),
        }
    platform = rows[0]['platform']
    try:
        own = checkout_fields(board, roster_path, base)
    except agentrc_source.SourceError as e:
        return None, f'{e}; build again'
    record = {
        'version': SCHEMA, 'kind': 'arduino-hil-build', **own, 'experimental': bool(args.experimental),
        'source': {k: before[k] for k in ('head', 'dirty', 'diffSha256', 'submodules') if k in before},
        'buildProperties': args.build_property, 'arduinoCli': tool_version(),
        'platform': {**platform, 'git': platform_git(platform['install_dir'], content=True)},
        'dependencies': list(prepared.values()), 'sketches': sketches,
        **({'fixture': {'path': P.BOARDS[board]['fixture'], 'sha256': sha256(P.ROOT / P.BOARDS[board]['fixture'])}}
           if 'fixture' in P.BOARDS[board] else {}),
    }
    if args.experimental:
        patch = Path(args.record).with_suffix('.patch')
        patch.parent.mkdir(parents=True, exist_ok=True)
        patch.write_text(diff)
        record['patch'] = {'path': rel(patch), 'sha256': sha256(patch)}
    return record, None


# ---- main

def parse(argv, doc):
    ap = argparse.ArgumentParser(description=(doc or __doc__).split('\n')[0])
    src = ap.add_mutually_exclusive_group()
    src.add_argument('--scope', nargs='+')
    src.add_argument('--base')
    src.add_argument('--diff-file')
    src.add_argument('--board', action='append')
    ap.add_argument('--worktree', action='store_true')
    ap.add_argument('--select-only', action='store_true')
    ap.add_argument('--hil-config')
    ap.add_argument('--example', action='append', help='narrow to these sketch dirs (examples/...)')
    ap.add_argument('--shared', action='store_true', help='keep build/hil/<board>/<sketch> (flash, HIL)')
    ap.add_argument('--record', help='write the HIL build record here (with --board B --shared --hil-config)')
    ap.add_argument('--experimental', action='store_true', help='a record from a dirty tree or with properties')
    ap.add_argument('--build-property', action='append', default=[], metavar='K=V')
    ap.add_argument('-j', '--jobs', type=int, default=4)
    args = ap.parse_args(argv)
    if not (args.scope or args.base or args.diff_file or args.board):
        fail('give --scope, --base, --diff-file or --board')
    if args.worktree and not args.base:
        fail('--worktree goes with --base')
    if args.select_only and args.board:
        fail('--select-only takes --scope, --base or --diff-file')
    if args.record and not (args.board and len(args.board) == 1 and args.shared and args.hil_config):
        fail('--record needs one --board, --shared and --hil-config')
    if args.experimental and not args.record:
        fail('--experimental only qualifies a --record')
    if args.record and args.build_property and not args.experimental:
        fail('a record with --build-property must be --experimental')
    if args.record and P.ROOT not in Path(args.record).resolve().parents:
        fail('--record must be inside this checkout (build/hil/<board>.build.json)')
    if args.record and args.example:
        fail('a record carries every HIL sketch; drop --example')
    for e in args.example or []:
        if e.rstrip('/') not in examples():
            fail(f'no sketch dir {e}')
    return args


def run(profile, argv=None):
    """The library's check_build.py entry point: bind `profile`, then main()."""
    bind(profile)
    return main(argv)


@contextlib.contextmanager
def build_lock(path):
    """Hold the shared build directory for the block; BlockingIOError while another process holds it."""
    with open(path, 'a+b') as lock:   # opening a contender must not truncate a locked file on Windows
        if os.name != 'nt':
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
            return
        import msvcrt
        os.lseek(lock.fileno(), 0, os.SEEK_SET)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as e:
            if e.errno not in (errno.EACCES, errno.EDEADLK):
                raise
            raise BlockingIOError(e.errno, e.strerror) from e
        try:
            yield
        finally:   # Windows frees a closed handle's locks only eventually, so a waiting build could still be refused
            os.lseek(lock.fileno(), 0, os.SEEK_SET)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def main(argv=None):
    with contextlib.ExitStack() as resources:
        return _main(argv, resources)


def _main(argv, resources):
    args = parse(argv if argv is not None else sys.argv[1:], getattr(P, '__doc__', None))
    roster = load_roster(args.hil_config) if args.hil_config else None
    # deduplicated: two workers on one sketch would share its build dir
    only = list(dict.fromkeys(e.rstrip('/') for e in args.example)) if args.example else None
    if args.board:
        unknown = [b for b in args.board if b not in P.BOARDS]
        if unknown:
            fail(f'unknown board(s) {unknown}; known: {sorted(P.BOARDS)}')
        sel = {'builds': {}, 'tests': [], 'paths': [], 'uncovered': []}
        for b in args.board:
            if args.record and b not in (roster or []):
                fail(f'{b} is not in {args.hil_config}')
            want = list(hil_sketches(b)) if args.record else (only or examples())
            sel['builds'][b] = [e for e in want if args.record or eligible(b, e)]
    else:
        sel = select(changed_paths(args), roster, only)
    # --board or --example sets what builds by hand; a record is a HIL build, not a check of a change
    narrowed = bool(args.board or args.example)
    if args.select_only:
        print(json.dumps({'version': SCHEMA, 'pass': True, 'narrowed': narrowed, 'build': sel,
                          **({'hil': sel.pop('hil')} if 'hil' in sel else {})}))
        return 0

    before, diff = source_identity()
    if args.record:
        if before['dirty'] and not args.experimental:
            fail('a HIL record needs a clean tree (commit first), or --experimental', dirty=before['status'])
        untracked = untracked_source()
        if untracked:
            fail(f'untracked source would be missing from the record patch: {untracked}')
        stale = submodule_problems(before)
        if stale:
            fail(f'a HIL record binds submodules at their gitlinks, clean: {stale}',
                 remedy='git submodule update --init --recursive')
    prepared = prepared_dependencies() if any(sel['builds'].values()) else {}
    build_root = P.ROOT / 'build'
    shared = build_root / 'hil'
    root = shared if args.shared else build_root / f'agent-{os.getpid()}'
    if args.shared:
        shared.mkdir(parents=True, exist_ok=True)
        try:
            resources.enter_context(build_lock(shared / '.lock'))
        except BlockingIOError:
            fail(f'{rel(shared)} is in use by another build or HIL run (its .lock is held)')
    cli_dir = build_root / f'.arduino-cli-{os.getpid()}' if M().ISOLATED and any(sel['builds'].values()) else None
    try:
        config = cli_env(cli_dir, prepared) if cli_dir else None
        rows = build_all(args.jobs, sel['builds'], root, args.build_property, prepared, config)
    finally:
        if cli_dir:
            shutil.rmtree(cli_dir, ignore_errors=True)
    tests = run_tests(sel['tests'])
    record_error, record_path = None, None
    deps = used_dependencies(prepared, rows)
    drift = dependency_drift(deps)
    if drift:
        record_error = f'dependencies changed during the build: {drift}'
    if args.record and not record_error and all(r['status'] == 'ok' for r in rows):
        record, record_error = make_record(args, args.board[0], rows, before, diff, Path(args.hil_config), deps)
        if record:
            record_path = Path(args.record)
            record_path.parent.mkdir(parents=True, exist_ok=True)
            record_path.write_text(json.dumps(record, indent=1) + '\n')
    if not args.shared:
        for r in rows:
            if r['status'] == 'ok':
                shutil.rmtree(P.ROOT / r['buildDir'], ignore_errors=True)
                r['removed'] = True
        if root.exists() and not any(root.rglob('check_build.log')):
            shutil.rmtree(root, ignore_errors=True)

    errors = [r for r in rows + tests if r['status'] == 'error']
    failed = [r for r in rows + tests if r['status'] == 'failed']
    warnings = sorted({h['path'] for r in rows for h in r.get('foreignHeaders', []) if not h['matches']})
    first = (errors or failed or [{}])[0]
    out = {
        'version': SCHEMA, 'pass': not errors and not failed and not record_error and not sel['uncovered'],
        'input': {k: before[k] for k in ('head', 'dirty', 'submodules') if k in before}, 'narrowed': narrowed,
        'boards': rows, 'tests': tests,
        'paths': sel['paths'], 'uncovered': sel['uncovered'],
        'dependencies': list(deps.values()),
        'nothingToBuild': not rows and not tests,
        'firstError': record_error or first.get('firstError', ''),
        'warnings': [f'compiled against a foreign copy that differs from this checkout: {h}' for h in warnings] +
                    (['explicit --board/--example selection: automatic change selection was not verified']
                     if narrowed and not args.record else []),
    }
    if record_path:
        out['record'] = rel(record_path)
    if errors:
        out['error'] = errors[0].get('remedy') or errors[0]['firstError']
    print(json.dumps(out))
    return 2 if errors else 1 if failed or record_error else 3 if sel['uncovered'] else 0
