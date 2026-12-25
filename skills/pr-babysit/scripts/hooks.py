#!/usr/bin/env python3
"""Run the repository's pre-commit hooks on the given paths and report what they did.

  hooks.py [--env NAME=VALUE ...] [--deadline-seconds N] [--evidence FILE] PATH...
  hooks.py [--env NAME=VALUE ...] --job DIR --wait-seconds S --timeout-seconds T [--abandon-seconds A] PATH...

Run from the checkout's top level. Prints the tree status and a snapshot of
PATH plus every path the status names, runs `pre-commit run --files PATH...`
when .pre-commit-config.yaml exists (once more if it failed after a hook
modified files), then the status and snapshot again. All runs, the HEAD reruns
below and --evidence's `pre-commit --version` included, get N seconds (default
540) from the start, and removing HEAD's tree after them CLEANUP (20) more,
inside the 600 a relay's Bash call allows;
past N the pre-commit process tree is killed: on the first pass the result is an
error, and on a later pass the failure `(pre-commit)`. A HEAD rerun the deadline
or an error cuts short leaves its hook and those after it in notRerun. Status
lines are `git status --porcelain -z` records, each untracked file its own;
snapshot lines are `<644|755> <blob> <path>` or `absent - <path>`.

stdout ends with one JSON line {ran, passed, modifiedBy, failed, baselineFailed,
notRerun, before, after, snapshotBefore, snapshotAfter, seal} (seal:
facts.sealed): passed is the exit status of the first pass (the run and its
retry), modifiedBy the ids of the hooks whose files pre-commit itself found
modified in any run. Without a config: ran false, passed true, and the lists empty.

What each hook did is pre-commit's own account, never read off its stdout: every
run goes through hook_runner.py under pre-commit's own interpreter, named by the
#! line of pre-commit's entry script, or on Windows of the archive pip's
pre-commit.exe launcher carries, as an absolute path to a python, when that
entry only calls pre-commit's main() as pip writes it; it records the
hooks pre-commit selected once the config and manifests are resolved and, per
hook, whether it ran, failed or modified files, and its whole output. A run
through any other pre-commit, such as a wrapper (it then runs as is), or whose records are
missing, partial, inconsistent or from a pre-commit version hook_runner.py does
not support, names no hook: when it failed, failed holds `(pre-commit)` saying
why, modifiedBy nothing from it, and it gets no retry.

failed and baselineFailed explain a failure: failed, {hook, error, tail} for each
hook the first pass's last run failed, error the line of its output naming the
failure (pytest's first FAILED or ERROR line, else the first line after its short
test summary, else the first line with a word that is no test runner's banner,
such as pytest-xdist's `bringing up nodes...`) and tail the last TAIL_LINES lines
with a word in it, empty for a failure no hook owns; and baselineFailed, the ids
among those that, rerun alone in a detached worktree of HEAD on the same PATHs (on all of HEAD's files instead for a hook
HEAD's config passes no filenames that none of PATH selected there), fail there
with the output they printed in that run (comparable: its lines in any order, the tree's path read as the
checkout's, and each number standing alone, such as a duration, line number,
count, pid or address, each time, worker number and temporary name masked), so
they are no evidence against the change (#378). The change's side is the
original ordered run, never a later lone run, so a failure caused by what an
earlier hook left is judged as it happened. A hook that ever modified files is
never rerun there, nor one SKIP naming it would not select alone (it cannot
name an id with a comma, or the padding the config gives it) among the hooks the
run selected and those pre-commit resolves at any stage, aliases a remote
manifest gives included (the commit's SKIP skips a commit-msg hook too, and a
fail_fast stop at one leaves the rest unchecked), nor any when hook_runner.py's
record of every stage's hooks is missing or malformed; notRerun is {hook, why} for each
failed hook not rerun there; failed's error and tail lines and notRerun's why hold
no terminal escapes or control characters, as commits.py's detail. Each rerun gets a clean HEAD tree, checked out and reset without the repository's git hooks; removing it
removes its own registration, no other, and stderr names what stays. The tree
has only what HEAD tracks: a hook that needs the checkout's ignored files
(fetched dependencies) fails there differently and stays counted. There
pre-commit must select that hook alone, by its id, before running it, and the
hook must fail without modifying files. A change that leaves a hook's output the
same once masked is still excused: a hook that prints only a count of its
violations, or a new violation replacing one of HEAD's that differs from it only
in numbers; CI runs the hook on the pushed head. When every failure is excused
and a hook may stop the run early (fail_fast on the config or a hook as
pre-commit resolved it, a remote manifest's included), the hooks run once
more on the change, with its retry, and SKIP naming the excused ones, as the
commit will, so a fail_fast stop cannot hide a hook the change breaks: what
fails there joins failed and is rerun on HEAD in turn, the hooks running again
while every new failure is excused, and a failed run that names no hook adds the
failure `(pre-commit)`.
pre-commit runs without the GIT_*_PATHSPECS variables, as commits.py's commit
runs the hooks (#415), and with core.abbrev pinned at the length HEAD
abbreviates to when the first run starts (#377), possibly a digit over git's default, which
the hooks' own git commands inherit. git still lengthens an abbreviation a
hook's new object makes ambiguous, so rarely a hook that changed nothing is in
modifiedBy.
--env sets NAME for the hooks on the change and on HEAD alike (commits.py's
given_env()); the commit takes the same option.

--evidence writes FILE, which must not exist: sealed evidence of these runs for
`commits.py commit --evidence`, so an installed pre-commit hook need not run the
same hooks again. Each run on the change then has GIT_INDEX_FILE name a private
index of HEAD plus PATH, as that commit gives its hooks, so one that reads the
index judges the change; the checkout's index stays as it is. The evidence
holds what the runs are bound to: HEAD; PATH; contents, PATH
and all else the status names as git would record it right before the last run on
the change (contents(), its modes git's, so a symlink is never the file it names),
and after, the same once all ran, IDE metadata left out of both;
the hook configuration's digest; the pre-commit on PATH, its interpreter and
version; the --env values as given, so no secret belongs there; and every other
variable the hooks inherit, by name with a digest of its value, but for those
that change with each shell call (PER_CALL). It also holds passed, {id, stages} of
each hook that last run did not fail and SKIP can name alone, and excused, the
baselineFailed ids that failed on the same contents. The line then also has
evidence, FILE, and covers, the ids of both. covered() checks it all again for
the commit and says what it leaves to run. The evidence cannot cover what git does
not see: files the repository ignores (node_modules, a build tree, a tool's cache)
or marks assume-unchanged or skip-worktree,
files outside it (a configuration in HOME, pre-commit's hook environments, the
programs PATH finds, a dependency checked out elsewhere), what an untracked
repository nested in it holds, the network, the host and the time. A hook whose
verdict one of those changed between its run and the commit is skipped all the
same; CI runs it on the pushed head. A submodule with uncommitted changes refuses
the evidence.

With --job, the runs outlive the call: DIR, S, T and A are build.py's, the runs
stopped T seconds after they start as N stops them, their evidence always
written, to DIR/evidence.json. A call that sees them finish prints the line with
evidence, covers, `state` `done` and revision, the HEAD they ran on (timedOut:
the runs outlived even their own stop; then only state and revision); one that
does not prints {state: running, revision, elapsed, seal}, and the next call
with the same arguments waits again. A deadline on the first pass is the same
error as without --job. Finished runs whose evidence no longer holds are set
aside and made again; a `pre-commit --version` that keeps a call from telling
is killed VERSION_GRACE (30) seconds past S, an error that leaves them as they are.
Exit 0 with that line; exit 2 with {"error": ...} when the facts cannot be
collected or a run's records on the change say a hook failed while pre-commit
exited 0.
"""

import contextlib
import functools
import hashlib
import io
import json
import ntpath
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import detached  # noqa: E402
from commits import bounded as copyable, given_env, hook_env, leading, with_skip  # noqa: E402
from facts import IDE_DRIFT, Parser, Unusable, checkout_top, git, report, sealed, status  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
import windows  # noqa: E402

CONFIG = '.pre-commit-config.yaml'
DEADLINE = 540
RUNNER = Path(__file__).resolve().with_name('hook_runner.py')
ERROR_CHARS = 200
# The last lines of a failed hook's output kept beside its error, each bounded as the error is.
TAIL_LINES = 10
# pytest's account of a failed test, in its short test summary.
PYTEST_FAILURE = re.compile(r'(?:FAILED|ERROR) ')
PYTEST_SUMMARY = 'short test summary info'
# What a test runner prints before any result: pytest's session header, pytest-xdist's worker lines, and a progress
# line of result letters, such as pytest's `..F.s  [ 40%]` or unittest's `..F`.
BANNER = re.compile(r'=+ test session starts =+$|platform \S+ -- Python |(?:cachedir|rootdir|configfile|testpaths|plugins): '
                    r'|bringing up nodes|created: \d+/\d+ workers?$|\d+ workers? \[\d+ items?\]$|collect(?:ing|ed) '
                    r'|[.sxXfFEw]+(?: +\[ *\d+%\])?$')
# Seconds past the deadline the HEAD worktree's removal may take.
CLEANUP = 20
# Seconds past --wait-seconds, which may be 0, that `pre-commit --version` may take in a --job call.
VERSION_GRACE = 30
# Seconds a stopped job's hooks.py gets to take HEAD's tree down before SIGKILL.
JOB_GRACE = CLEANUP + 10
OPTIONS = ('--env', '--deadline-seconds', '--evidence', '--scratch', '--job', '--wait-seconds', '--timeout-seconds',
           '--abandon-seconds', '--stop-grace-seconds')
USAGE = ('usage: hooks.py [--env NAME=VALUE ...] [--deadline-seconds N] [--evidence FILE] PATH... | '
         'hooks.py [--env NAME=VALUE ...] --job DIR --wait-seconds S --timeout-seconds T [--abandon-seconds A] PATH...')
# Where a job has its runs keep their temporary files, so its runner can remove what a kill left; None: the temp dir.
SCRATCH = None
# The inherited variables evidence leaves out: what a shell sets anew per call or directory, the text of Claude Code's own
# command, a relay's files for one script, and detached.py's mark on the job that ran the hooks, in upper case on Windows.
PER_CALL = re.compile(r'(?:_|SHLVL|PWD|OLDPWD|__CLAUDE_CC_COMMAND_TEXT|AGENTRC_EMIT.*|AGENTRC_STDIN.*'
                      rf'|{detached.MARK}[0-9a-fA-F]+)\Z')
# The hook types besides pre-commit a `git commit` runs, all under its one SKIP.
LATER_STAGES = ('prepare-commit-msg', 'commit-msg', 'post-commit')
# In every hook script `pre-commit install` writes, whose INSTALL_PYTHON and ARGS lines name what it runs.
INSTALLED = 'File generated by pre-commit'
# Any CPython or PyPy build's name: python3, python3.12, python3.13t, python3-dbg, pypy3, python.exe.
SHEBANG_PYTHON = re.compile(r'(?:python|pypy)[\w.-]*')
# The #! line pip's Windows launcher (distlib's ScriptMaker) puts between its stub and the archive it runs.
LAUNCHER_SHEBANG = re.compile(rb'#!([^\r\n]+)\r?\n(?=PK\x03\x04)')
# What follows the #! line of the console script pip (distlib) and installer write for pre-commit's main(), quotes as
# distlib's: the only entry hook_runner.py stands in for, as it does nothing else; a wrapper may set up more.
ENTRY_SCRIPT = ("import re\nimport sys\nfrom pre_commit.main import main\nif __name__ == '__main__':\n"
                "    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])\n    sys.exit(main())\n")
# pip's own template in place of distlib's (wheel.py PipScriptMaker), from pip 25.2 and from 26.0; the same in the
# __main__.py of its Windows launcher.
PIP_ENTRY_SCRIPTS = (
    "import sys\nfrom pre_commit.main import main\nif __name__ == '__main__':\n"
    "    if sys.argv[0].endswith('.exe'):\n        sys.argv[0] = sys.argv[0][:-4]\n    sys.exit(main())\n",
    "import sys\nfrom pre_commit.main import main\nif __name__ == '__main__':\n"
    "    sys.argv[0] = sys.argv[0].removesuffix('.exe')\n    sys.exit(main())\n")
# Each exact form of them an installer writes: distlib's quotes or installer's, a coding line or not, LF or CRLF.
ENTRY_SCRIPTS = {(coding + body).replace('\n', eol).encode()
                 for body in (ENTRY_SCRIPT, ENTRY_SCRIPT.replace("'", '"'), *PIP_ENTRY_SCRIPTS)
                 for coding in ('', '# -*- coding: utf-8 -*-\n') for eol in ('\n', '\r\n')}
# Bytes past which an entry script is no standard one.
ENTRY_MAX = 1024
# The failure a run that failed naming no hook adds: not a hook id, so never excused or skipped.
UNOWNED = '(pre-commit)'
# What points git at a repository or its index; set by a caller, it would send HEAD's tree's resets and reruns to the
# caller's checkout. The object store stays: HEAD's tree shares it, and resolves HEAD only there.
OTHER_REPO = ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE')
# A C-quoted string from its opening quote to its closing one, each escape one quote.c unquote_c_style accepts.
C_QUOTED = re.compile(r'"((?:[^"\\]|\\(?:[abfnrtv"\\]|[0-3][0-7]{2}))*)"', re.DOTALL)
C_ESCAPES = {b'a': b'\a', b'b': b'\b', b'f': b'\f', b'n': b'\n', b'r': b'\r', b't': b'\t', b'v': b'\v'}
# What differs between two runs of the same failure: a number standing alone (a duration with its units, a line
# number, a count, a pid, an address), an ISO 8601 time or a pytest-xdist worker's number. Any other digit inside a word
# (usb2.c, E501) names a file, rule or symbol, so it stays.
UNIT = r'(?:[hm]|min|sec|[mµun]?s)'
VARYING = re.compile(r'\b\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:[.,]\d+)?)?Z?'
                     rf'|\b(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)*(?:{UNIT}(?:\d+(?:\.\d+)?{UNIT})*)?)\b|(?<=\[gw)\d+(?=\])')
# A name tempfile or mktemp made, as any component of an absolute path outside the checkout, since a source such as
# src/tmpcounter1.c reads alike; the path runs to a space or quote, so a name past a space in it stays. A gcc name is
# masked only directly in the temp dir (temp_gcc()), as a source such as cc2640r2.c or ccdriver.c reads alike.
ABSOLUTE = re.compile(r'''(?<![\w.~/\\<>-])(?:[A-Za-z]:)?[/\\][^\s'"<>]*''')
TEMP_NAME = re.compile(r'(?<=[/\\])tmp(?:[a-z0-9_]{8}|\.[A-Za-z0-9]{10})\b')


def status_paths(records):
    """Every path the records name, a rename's or copy's source included."""
    paths, i = [], 0
    while i < len(records):
        paths.append(records[i][3:])
        if records[i][0] in 'RC':
            i += 1
            paths.append(records[i])
        i += 1
    return paths


def index_mode(f):
    """The mode git add gives f with core.fileMode false, Windows' default (true there is unsupported): a tracked
    file keeps its index mode, a new one is 644. A symlink (120000) checked out as a file stays 644, as os.access
    reports it on POSIX, so it never matches ls-tree's 000 and its commit is refused."""
    for entry in git('--literal-pathspecs', 'ls-files', '-s', '-z', '--', f).split('\0'):
        meta, _, path = entry.partition('\t')
        if path == f and meta.startswith('100'):
            return meta[3:6]
    return '644'


def snapshot(paths, records):
    lines = []
    for f in sorted(set(paths) | set(status_paths(records))):
        if not os.path.lexists(f):
            lines.append(f'absent - {f}')
        elif not os.path.isdir(f):
            mode = index_mode(f) if os.name == 'nt' else '755' if os.access(f, os.X_OK) else '644'
            lines.append(f"{mode} {git('hash-object', '--', f).strip()} {f}")
    return lines


class Unattributed(Exception):
    """Why a run's records attribute nothing to any hook."""


def attributed(text, code):
    """(the roster record, the hook records) hook_runner.py left in text for a run that exited code, checked whole:
    one start of a supported version, the roster, a hook record per roster entry in order up to the end or a fail_fast
    stop at a failed one, and the end with code. Unattributed when they are not; Unusable when they say a hook
    failed and pre-commit exited 0. The roster's everywhere is the hooks record between start and roster, every hook
    at any stage, or None when it is missing or malformed."""
    if text is None:
        raise Unattributed('the pre-commit on PATH is no entry hook_runner.py stands in for, so it ran as is')
    try:
        records = [json.loads(line) for line in text.splitlines()]
        kinds = [r['record'] for r in records]
    except (ValueError, TypeError, KeyError):
        raise Unattributed('its records are malformed')
    if kinds[:1] != ['start']:
        raise Unattributed('it left no records')
    if not records[0].get('supported'):
        raise Unattributed(f"pre-commit {records[0].get('version')} is not a version hook_runner.py supports")
    everywhere = None
    if kinds[1:2] == ['hooks']:
        everywhere = records.pop(1).get('hooks')
        kinds.pop(1)
    if kinds[1:2] != ['roster'] or kinds[-1] != 'end' or set(kinds[2:-1]) - {'hook'}:
        raise Unattributed('its records stop short')
    roster, ran, end = records[1], records[2:-1], records[-1]
    try:
        ids = [h['id'] for h in roster['hooks']]
        if roster.get('refused'):
            raise Unattributed(f"it selected {', '.join(ids) or 'no hook'}, not that hook alone")
        failed = [r['id'] for r in ran if r['failed']]
        if failed and not code:
            raise Unusable(f'pre-commit exited 0 but its records say hook {failed[0]} failed')
        if ([r['index'] for r in ran] != list(range(len(ran))) or [r['id'] for r in ran] != ids[:len(ran)]
                or len(ran) > len(ids) or any(r['modified'] and not r['failed'] for r in ran)):
            raise Unattributed('its records contradict themselves')
        if len(ran) < len(ids) and not (ran and ran[-1]['failed'] and (
                roster['failFast'] or roster['hooks'][len(ran) - 1]['failFast'])):
            raise Unattributed('its records contradict themselves')
        if end['code'] != code or bool(failed) != bool(code):
            raise Unattributed(f"its records contradict pre-commit's exit status {code}")
    except (KeyError, TypeError, IndexError):
        raise Unattributed('its records are malformed')
    whole = isinstance(everywhere, list) and all(
        isinstance(h, dict) and isinstance(h.get('id'), str) and isinstance(h.get('alias'), str)
        and isinstance(h.get('stages'), list) for h in everywhere)
    return {**roster, 'everywhere': everywhere if whole else None}, ran


def worded(output):
    """output's lines with a word, as a relay can copy them; rules such as unittest's `=====` have none."""
    return [t for t in (copyable(line).strip() for line in output.splitlines()) if re.search(r'[^\W_]', t)]


def first_error(record, lines):
    """The line of lines, record's output as worded() gives it, naming what failed the hook, bounded for a relay to
    copy (#558): pytest's first FAILED or ERROR line, else the line after its short test summary banner, else the first
    line with a word that is no runner banner, else the first with a word; what failed it when it printed none."""
    summary = next((i for i, t in enumerate(lines) if PYTEST_SUMMARY in t), len(lines))
    text = next((t for t in lines if PYTEST_FAILURE.match(t)), None) or next(iter(lines[summary + 1:]), None) \
        or next((t for t in lines if not BANNER.match(t)), None) or next(iter(lines), None)
    if text:
        return text[:ERROR_CHARS]
    return 'files were modified by this hook' if record['modified'] else f"exit code: {record['retcode']}"


def results(text, code):
    """(ids of the hooks that modified files, {hook, index, error, tail, output} of each failed hook, attributed()'s
    roster) of one run from its records; a run they cannot attribute modified nothing it can name and, when it failed,
    has one failure UNOWNED says why, with no roster."""
    try:
        roster, ran = attributed(text, code)
    except Unattributed as e:
        return [], [{'hook': UNOWNED, 'error': copyable(f'pre-commit exited {code} naming no hook: {e}'), 'tail': []}] \
            if code else [], None
    failed = []
    for r in ran:
        if r['failed']:
            lines = worded(r['output'])
            failed.append({'hook': r['id'], 'index': r['index'], 'error': first_error(r, lines),
                           'tail': [t[:ERROR_CHARS] for t in lines[-TAIL_LINES:]], 'output': r['output']})
    return [r['id'] for r in ran if r['modified']], failed, roster


def unselected(failure, roster):
    """Why SKIP naming failure's hook would not skip that hook alone, as pre-commit resolved the config and the
    manifests, aliases included: among roster's hooks, those its run selected, and its everywhere, those of every
    stage, which the commit runs with the same SKIP; '' when it would."""
    names = {s.strip() for s in failure['hook'].split(',') if s.strip()}
    selected = [i for i, h in enumerate(roster['hooks']) if h['id'] in names or h['alias'] in names]
    if failure['index'] not in selected:
        return 'SKIP cannot name it'
    # The run's hooks are among every stage's: none named there is a record that contradicts the run.
    named = sum(h['id'] in names or h['alias'] in names for h in roster['everywhere'] or ())
    if not named:
        return "hook_runner.py's record of the hooks at every stage is missing or malformed"
    if len(selected) > 1 or named > 1:
        return 'SKIP would skip another hook by it'
    return ''


def may_stop(roster):
    """Whether a hook may stop roster's run early: fail_fast on the config, the run or a hook as pre-commit resolved
    it, a remote manifest's included."""
    return roster['failFast'] or any(h['failFast'] for h in roster['hooks'])


def kill_tree(proc):
    if os.name == 'nt':
        windows.kill_tree(proc, 10)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@functools.cache
def abbrev_length():
    """The length of HEAD's unique abbreviation in the checkout, measured at the first run, before any hook writes an
    object: git's default length, or more where HEAD's prefix is ambiguous."""
    return len(git('rev-parse', '--short', 'HEAD').strip())


def pinned_abbrev(env, length):
    """env with core.abbrev at length. pre-commit decides a hook modified files by comparing `git diff` text before
    and after it; git's automatic length follows the packed object count, so a hook that adds a pack mid-run can
    lengthen the unstaged diff's abbreviated `index` hashes at the count's boundary, and that alone failed it (#377).
    Any fixed length skips that count (object-name.c, find_unique_abbrev_r); the checkout's measured one gives the
    hooks' git commands about the abbreviations a commit's hooks get, where 40 would not. Below 40 git still lengthens
    a diffed blob's hash when a hook's new object shares its prefix (about 2 x files x new objects / 16^length)."""
    count = env.get('GIT_CONFIG_COUNT') or '0'
    if not count.isdigit():
        raise Unusable(f'GIT_CONFIG_COUNT is {count!r}, not a count')
    n = int(count)
    return {**env, 'GIT_CONFIG_COUNT': str(n + 1), f'GIT_CONFIG_KEY_{n}': 'core.abbrev',
            f'GIT_CONFIG_VALUE_{n}': str(length)}


def other_repo_env(names=OTHER_REPO):
    """os.environ without names, by default what points git at a repository, so a command run in HEAD's tree finds
    that tree, not the caller's checkout or index; a relative object store it names is made absolute against the
    checkout, as the tree's commands run elsewhere."""
    env = {k: v for k, v in os.environ.items() if k not in names}
    if env.get('GIT_OBJECT_DIRECTORY'):
        env['GIT_OBJECT_DIRECTORY'] = os.path.abspath(env['GIT_OBJECT_DIRECTORY'])
    if env.get('GIT_ALTERNATE_OBJECT_DIRECTORIES'):
        env['GIT_ALTERNATE_OBJECT_DIRECTORIES'] = absolute_alternates(env['GIT_ALTERNATE_OBJECT_DIRECTORIES'])
    return env


def absolute_alternates(value):
    """value, a GIT_ALTERNATE_OBJECT_DIRECTORIES, with each relative entry made absolute. As git parses it
    (object-file.c parse_alt_odb_entry), a C-quoted entry, which may hold the separator, runs to its closing quote
    and one character more, and is read unquoted; one quoted wrongly is a plain entry. A # comment is kept as given."""
    out, pos = [], 0
    while pos < len(value):
        quoted = C_QUOTED.match(value, pos)
        sep = value.find(os.pathsep, pos)
        end = quoted.end() if quoted else len(value) if sep < 0 else sep
        entry = value[pos:end]
        path = c_unquoted(quoted[1]) if quoted else entry
        if path and not entry.startswith('#') and not os.path.isabs(path):
            entry = c_quoted(os.path.abspath(path)) if quoted else os.path.abspath(path)
        out += [entry, value[end:end + 1]]
        pos = end + 1
    return ''.join(out)


def c_unquoted(body):
    """body, what a C-quoted string holds between its quotes, unquoted as git does."""
    return os.fsdecode(re.sub(rb'\\([0-3][0-7]{2}|.)', lambda m: bytes([int(m[1], 8)]) if len(m[1]) == 3
                              else C_ESCAPES.get(m[1], m[1]), os.fsencode(body), flags=re.DOTALL))


def c_quoted(path):
    """path C-quoted, each backslash, quote or control byte an octal escape."""
    return '"' + os.fsdecode(re.sub(rb'[\\"\x00-\x1f\x7f]', lambda m: b'\\%03o' % m[0][0], os.fsencode(path))) + '"'


class Late(Unusable):
    """A command the deadline cut short."""


def bounded(argv, deadline, start, what, cwd=None, env=None, name=None):
    """(exit code, stdout, stderr) of argv, its whole process tree killed once `deadline` seconds from `start` pass
    (Late, naming the command name, by default argv[0])."""
    group = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8',
                            errors='replace', cwd=cwd, env=env, **group)
    try:
        out, err = proc.communicate(timeout=max(deadline - (time.monotonic() - start), 0))
    except subprocess.TimeoutExpired:
        kill_tree(proc)
        late = f'{name or argv[0]} did not finish within {deadline} s ({what})'
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # A descendant in another session outlived the kill and still holds the output pipe.
            raise Late(f'{late}; a process it started survived the kill and may still be running')
        raise Late(f'{late}; its process group was killed, though a process that left it may survive')
    except BaseException:
        # Its own process group spares the hooks the caller's Ctrl-C or kill, so they go down with this run.
        kill_tree(proc)
        raise
    return proc.returncode, out, err


def pre_commit(paths, deadline, start, what, hook=None, cwd=None, skip=(), index=None):
    """(exit code, hook_runner.py's records) of one pre-commit run, skip added to the SKIP it inherits; the records
    None when pre-commit's interpreter is unknown and it ran as is. With hook, only that hook alone runs; paths None
    runs on all files; index is the index file its git commands read in place of the checkout's."""
    # The environment commits.py's commit gives the hooks (hook_env), so what passes here passes there (#415).
    env = pinned_abbrev(hook_env(other_repo_env() if cwd else os.environ), abbrev_length())
    if skip:
        env = with_skip(env, skip)
    if index:
        env['GIT_INDEX_FILE'] = index
    files = ['--files', *paths] if paths is not None else ['--all-files']
    argv = ['run', '--color', 'never', *([hook] if hook else []), *files]
    found = pre_commit_python()
    if not found:
        # The pre-commit judged, by path: Windows' CreateProcess looks a bare name up in its own order (its own
        # directory first, .exe only), not shutil.which's.
        on_path = shutil.which('pre-commit')
        try:
            return bounded([os.path.abspath(on_path) if on_path else 'pre-commit', *argv], deadline, start, what,
                           cwd, env, 'pre-commit')[0], None
        except FileNotFoundError:
            raise Unusable(f'{CONFIG} exists but pre-commit is not installed')
    python, entry = found
    # What the entry script has as sys.path[0]: its directory, or the launcher itself, run as a zip archive.
    path0 = entry if entry.lower().endswith('.exe') else os.path.dirname(entry)
    fd, records = tempfile.mkstemp(prefix='hooks-records-', dir=SCRATCH)
    os.close(fd)
    try:
        code = bounded([*python, str(RUNNER), path0, records, *(['--only', hook] if hook else []), *argv], deadline,
                       start, what, cwd, env, 'pre-commit')[0]
        return code, Path(records).read_text(encoding='utf-8', errors='replace')
    except FileNotFoundError:
        raise Unusable(f"pre-commit's {python[0]} cannot run")
    finally:
        discard(records)


def discard(path, tries=10, pause=0.2):
    """Remove a temporary file this run made, best effort: on Windows a killed child that has not yet been reaped (or
    one that left the group) can still hold it open, and an error here would replace the Late or result the caller
    needs. Retried briefly, then left in the temp dir."""
    for _ in range(tries):
        try:
            os.unlink(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(pause)
    return False


def git_within(deadline, start, *argv, cwd=None):
    """git argv, held to the same deadline as the hooks: a checkout filter or hook of its own can hang it."""
    # `worktree add` checks HEAD out into GIT_INDEX_FILE when set: the caller's index, its staged changes lost.
    env = other_repo_env() if cwd else other_repo_env(('GIT_INDEX_FILE',))
    command = next(a for a in argv if not a.startswith('-') and '=' not in a)
    code, _, err = bounded(['git', *argv], deadline, start, f'git {command}', cwd, env)
    if code:
        # git's own error first: a long temp dir in argv would otherwise push it past what copyable() keeps.
        raise Unusable(f"git {command}: {err.strip()} (git {' '.join(argv)})")


def spellings(path):
    """The ways a hook may print path, longest first: as given and resolved, each native, with forward slashes,
    and on Windows as MSYS's /c/..."""
    found = set()
    for p in (path, os.path.realpath(path)):
        for q in (p, p.replace('\\', '/')):
            found.add(q)
            if re.match(r'[A-Za-z]:/', q):
                found.add(f'/{q[0].lower()}{q[2:]}')
    return sorted(found, key=len, reverse=True)


def as_checkout(text, root):
    """text with root, where the hook ran, read as one placeholder, so HEAD's tree and the checkout compare."""
    for s in spellings(root):
        text = re.sub(re.escape(s), '<checkout>', text, flags=re.IGNORECASE if os.name == 'nt' else 0)
    return text


@functools.cache
def temp_gcc():
    """A gcc temporary name directly in the temp dir this run and its hooks share, where an all-lowercase one is
    gcc's too; the dir as a whole path, not one ending a source path such as src/tmp. Group 1 is the dir."""
    dirs = '|'.join(re.escape(s) for s in spellings(tempfile.gettempdir()))
    return re.compile(rf'(?<![\w.~/\\-])((?:{dirs})[/\\])cc[A-Za-z0-9]{{6}}(?=\.)',
                      re.IGNORECASE if os.name == 'nt' else 0)


def comparable(text, root):
    """What of a hook's output its HEAD rerun must repeat: its lines, in any order (a parallel runner's), with root
    read as the checkout and what VARYING, TEMP_NAME and temp_gcc() name masked: each number standing alone (a
    duration, a line number, a count), a time, a pytest-xdist worker's number and a temporary file's name. A violation
    the change adds is a line more."""
    text = ABSOLUTE.sub(lambda path: TEMP_NAME.sub('#', path[0]), as_checkout(temp_gcc().sub(r'\1#', text), root))
    lines = (VARYING.sub('#', line).strip() for line in text.splitlines())
    return sorted(line for line in lines if line)


def standard_entry(body):
    """Whether body, all an entry runs after its #! line, is one of ENTRY_SCRIPTS, byte for byte."""
    return body in ENTRY_SCRIPTS


def launcher_entry(data):
    """(the #! line pip's pre-commit.exe launcher data carries, the __main__.py of the archive it runs), or None."""
    found = list(LAUNCHER_SHEBANG.finditer(data))
    if not found:
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data[found[-1].end():])) as archive:
            if archive.namelist() != ['__main__.py']:
                return None
            return found[-1][1], archive.read('__main__.py')
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


@functools.cache
def pre_commit_python():
    """(the interpreter and argument the pre-commit on PATH starts, that entry's resolved path), or None when they are
    not known or the entry does more than call pre-commit's main() as pip's own does (standard_entry()): then
    hook_runner.py cannot stand in for it. A POSIX entry script's #! line must name a python by absolute path: not a
    wrapper script, env, or distlib's /bin/sh form for a long or spaced path. pip's pre-commit.exe on Windows runs the
    #! line it carries right before its appended archive, an absolute path to a python.exe, quoted when it holds a
    space."""
    found = shutil.which('pre-commit')
    if not found:
        return None
    entry = os.path.realpath(found)
    launcher = entry.lower().endswith('.exe')
    try:
        with open(entry, 'rb') as f:
            # Read whole: an entry script past ENTRY_MAX is no standard one, whatever its start.
            data = f.read() if launcher else f.read(ENTRY_MAX + 1)
    except OSError:
        return None
    if launcher:
        found = launcher_entry(data)
        if not found:
            return None
        line, body = found
        text = line.decode('utf-8', 'replace').strip()
        if text.startswith('"'):
            python, closed, rest = text[1:].partition('"')
            words = [python, *rest.split(None, 0)] if closed else []
        else:
            words = text.split(None, 1)
        # distlib's launcher pastes the rest into the command line ("<python>" <rest> "<exe>" <args>), which python.exe
        # splits on spaces and tabs; quoting rules are not modelled, so a quote leaves it to the launcher.
        if len(words) == 2:
            words = [] if '"' in words[1] else [words[0], *re.split(r'[ \t]+', words[1])]
        absolute, name = ntpath.isabs, ntpath.basename
    else:
        head, _, body = data.partition(b'\n') if len(data) <= ENTRY_MAX else (b'', b'', b'')
        # The kernel passes what follows the interpreter as one argument.
        words = head[2:].decode('utf-8', 'replace').strip().split(None, 1) if head.startswith(b'#!') else []
        # A #! path is POSIX's: absolute from '/', whatever os.path.isabs says on Windows (3.13+ wants a drive there).
        absolute, name = (lambda p: p.startswith('/')), posixpath.basename
    if not (words and absolute(words[0]) and SHEBANG_PYTHON.fullmatch(name(words[0])) and standard_entry(body)):
        return None
    return words, entry


def registers(admin, tree):
    """Whether admin, an administrative directory, registers tree as a worktree."""
    try:
        gitdir = (admin / 'gitdir').read_text(encoding='utf-8').strip()
    except (OSError, ValueError):  # unreadable or not UTF-8: another worktree's entry
        return False
    # worktree.useRelativePaths writes it relative to the admin dir (git's worktree.c), never the cwd.
    return os.path.normcase(os.path.realpath(admin / gitdir)) == os.path.normcase(
        os.path.realpath(os.path.join(tree, '.git')))


def registered(common, tree):
    """The administrative directory under the git common directory registering tree as a worktree, or None."""
    return next((admin for admin in (common / 'worktrees').glob('*') if registers(admin, tree)), None)


def registration(tree):
    """The administrative directory registering tree as a worktree, or None."""
    try:
        common = Path(git('rev-parse', '--git-common-dir').strip()).resolve()
    except Unusable:
        return None
    return registered(common, tree)


def removed(tmp, tree, admin, seconds):
    """Remove tmp, which holds the worktree tree, and admin, the entry registering tree or None; the paths left. What
    takes longer than seconds, one at least, to delete stays."""
    removal = threading.Thread(target=shutil.rmtree, args=(tmp, True), daemon=True)
    removal.start()
    removal.join(max(seconds, 1))
    # Read again: once its tree is gone, another session's prune and `worktree add` may reuse the entry's name.
    if admin and not os.path.lexists(tree) and registers(admin, tree):
        # What `git worktree prune` does to this entry alone: prune drops every unlocked entry whose tree is missing,
        # another session's moved or unmounted worktree included.
        shutil.rmtree(admin, ignore_errors=True)
    return [str(p) for p in (tmp, admin) if p and os.path.lexists(p)]


@contextlib.contextmanager
def signals_held():
    """Ctrl-C and SIGTERM delivered once the block ends, not inside it; a no-op off the main thread, where Python runs
    no handler."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    caught = []
    held = {s: signal.signal(s, lambda n, _: caught.append(n)) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for s, handler in held.items():
            signal.signal(s, signal.SIG_DFL if handler is None else handler)
        if caught:
            signal.raise_signal(caught[0])


def forget(tmp, deadline, start):
    """Remove the HEAD worktree in tmp and its registration, one a kill left half made and locked included, within
    CLEANUP past the deadline, a signal held till done so it cannot cut that short; a failure here never hides the
    run's own result, and stderr names what stays."""
    tree = os.path.join(tmp, 'head')
    with signals_held():
        try:
            git_within(deadline + CLEANUP, start, 'worktree', 'remove', '--force', '--force', tree)
        except Unusable:
            pass
        admin = registration(tree)
        if left := removed(tmp, tree, admin, deadline + CLEANUP - (time.monotonic() - start)):
            print(f"hooks.py: HEAD's worktree could not be removed: {', '.join(left)}", file=sys.stderr)


def baseline(expected, paths, deadline, start):
    """(the ids among expected's ({hook: comparable() of its output in each run it failed on the change}) that fail on
    HEAD as they failed on the change, {hook: why} of those left unjudged): each rerun alone on the same paths in a
    detached worktree of HEAD, so what the host lacks (a compiler, a codepage, /dev/null) fails it there in the same
    words, without the change. HEAD's pre-commit must select that hook alone by its id before running it, and the hook
    fail there without modifying files; never pre-commit refusing an id HEAD's config does not have."""
    failing, judged = [], 0
    tmp = tempfile.mkdtemp(prefix='hooks-base-', dir=SCRATCH)
    try:
        tree = os.path.join(tmp, 'head')
        # tmp holds no hook: a post-checkout or reference-transaction hook would change or fail HEAD's tree.
        no_hooks = ('-c', f'core.hooksPath={tmp}')
        # Locked till forget: another session's prune could drop the entry once the tree goes, and its name be reused.
        git_within(deadline, start, *no_hooks, 'worktree', 'add', '--lock', '--detach', '--quiet', tree, 'HEAD')
        for hook, outputs in expected.items():
            if judged:
                # What an earlier rerun rewrote or left behind could fail the next one: each gets HEAD as is.
                git_within(deadline, start, *no_hooks, 'reset', '--quiet', '--hard', 'HEAD', cwd=tree)
                git_within(deadline, start, 'clean', '-qffdx', cwd=tree)
            ran = pre_commit(paths, deadline, start, f'HEAD {hook}', hook=hook, cwd=tree)
            if unfed(hook, *ran):
                # Its output does not depend on the files passed, and paths only the change adds select none in
                # HEAD's tree (#491): it runs on every file there instead.
                ran = pre_commit(None, deadline, start, f'HEAD {hook} all files', hook=hook, cwd=tree)
            if fails_alike(hook, outputs, *ran, tree):
                failing.append(hook)
            judged += 1
    except Unusable as e:
        # A checkout filter, git or pre-commit failing in HEAD's tree is no verdict on the change: its failures stay.
        why = f'HEAD ran out of time: {e}' if isinstance(e, Late) else f'HEAD could not judge it: {e}'
        return failing, {hook: copyable(why) for hook in list(expected)[judged:]}
    finally:
        forget(tmp, deadline, start)
    return failing, {}


def unfed(hook, code, records):
    """Whether HEAD's run of hook alone skipped it for want of files while HEAD's config passes it no filenames."""
    try:
        roster, ran = attributed(records, code)
    except Unattributed:
        return False
    return ([h['id'] for h in roster['hooks']] == [hook] and roster['hooks'][0].get('passFilenames') is False
            and len(ran) == 1 and not ran[0]['executed'] and not ran[0]['failed'])


def fails_alike(hook, outputs, code, records, tree):
    """Whether HEAD's run of hook alone, which exited code leaving records, failed with each of outputs and modified
    nothing."""
    try:
        roster, ran = attributed(records, code)
    except Unattributed:
        return False
    return ([h['id'] for h in roster['hooks']] == [hook] and len(ran) == 1 and ran[0]['failed']
            and not ran[0]['modified'] and all(comparable(ran[0]['output'], tree) == each for each in outputs))


def git_bytes(*argv, input=None, env=None):
    done = subprocess.run(['git', *argv], input=input, capture_output=True, env=env)
    if done.returncode:
        raise Unusable(f"git {argv[0]}: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def record(paths, env, *how):
    """Put each of paths, as it is on disk, in the index env names. A plain directory is passed over: it holds only
    what other names tell."""
    named = [p for p in paths if os.path.islink(p) or not os.path.isdir(p) or os.path.lexists(os.path.join(p, '.git'))]
    git_bytes('update-index', '--add', '--remove', '--replace', *how, '-z', '--stdin',
              input=b''.join(os.fsencode(p) + b'\0' for p in named), env=env)
    return named


@contextlib.contextmanager
def commit_index(paths):
    """A private index holding what `git commit --only` of paths gives its hooks: HEAD and paths, their blobs written.
    It starts as a copy of the checkout's, as git's own does, for its stat data and skip-worktree marks: without them
    every file differs to `git diff-files`, and those a sparse checkout leaves out are deletions."""
    own = git('rev-parse', '--git-path', 'index').removesuffix('\n')
    # On Windows a process that outlived the kill of its run can still hold it.
    with tempfile.TemporaryDirectory(prefix='hooks-index-', dir=SCRATCH, ignore_cleanup_errors=True) as tmp:
        index = os.path.join(tmp, 'index')
        if os.path.exists(own):
            # copy2: git takes an entry no older than its index for one that may have changed since
            shutil.copy2(own, index)
        env = {**os.environ, 'GIT_INDEX_FILE': index}
        git_bytes('read-tree', '--reset', 'HEAD', env=env)
        record(paths, env, '-q', '--refresh')
        yield index


def contents(paths):
    """What `git commit --only` would record for each of paths and each path the status names, IDE metadata left out:
    `<mode> <object> <path>`, the mode git's (100644, 100755, 120000 for a symlink, its target the object; 160000 for a
    submodule, its commit the object, `-dirty` after it when it holds uncommitted changes), `absent - <path>` for one
    that is gone, `repository - <path>/` for an untracked repository. Read through an index of HEAD's tree, as that
    commit's is, of its own: nothing is staged and no object written."""
    names = sorted(p for p in {*paths, *status_paths(status())} if not IDE_DRIFT.match(p))
    nested = [p for p in names if p.endswith('/')]
    with tempfile.TemporaryDirectory(prefix='hooks-index-', dir=SCRATCH) as tmp:
        env = {**os.environ, 'GIT_INDEX_FILE': os.path.join(tmp, 'index')}
        git_bytes('read-tree', 'HEAD', env=env)
        named = record([p for p in names if p not in nested], env, '--info-only')
        found = {}
        for entry in git_bytes('ls-files', '-s', '-z', env=env).split(b'\0')[:-1]:
            meta, _, path = entry.partition(b'\t')
            found[os.fsdecode(path)] = meta.decode().split()[:2]
    lines = []
    for p in named:
        mode, oid = found.get(p, ('absent', '-'))
        if mode == '160000' and git_bytes('-C', p, 'status', '--porcelain', env=other_repo_env()):
            oid += '-dirty'
        lines.append(f'{mode} {oid} {p}')
    return lines + [f'repository - {p}' for p in nested]


def passing(text, code):
    """{id, stages} of each hook a run's records show unfailed and SKIP can name alone."""
    try:
        roster, ran = attributed(text, code)
    except Unattributed:
        return []
    return [{'id': r['id'], 'stages': next(h['stages'] for h in roster['everywhere'] if h['id'] == r['id'])}
            for r in ran if not r['failed'] and not unselected({'hook': r['id'], 'index': r['index']}, roster)]


class Proof:
    """What the runs on the change show, for evidence: contents before the last one, the hooks it passed, and what each
    hook that ever failed failed on."""

    def __init__(self):
        self.contents, self.passed, self.failed_on = [], [], {}

    def ran(self, before, records, code, failures):
        self.contents, self.passed = before, passing(records, code)
        self.failed_on.update({f['hook']: before for f in failures})

    def covers(self, excused):
        excused = [h for h in excused if self.failed_on[h] == self.contents]
        return {'passed': [h for h in self.passed if h['id'] not in excused], 'excused': excused}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pre_commit_identity(deadline, start):
    """The pre-commit on PATH: its entry, the interpreter hook_runner.py runs under, and the version it prints."""
    found = shutil.which('pre-commit')
    if not found:
        return {}
    entry = os.path.abspath(found)
    return {'entry': entry, 'python': (pre_commit_python() or ([],))[0], 'version': version(deadline, start, entry)}


def version(deadline, start, *pre_commit):
    name = ' '.join(pre_commit)
    try:
        code, out, err = bounded([*pre_commit, '--version'], deadline, start, '--version', name=name)
    except FileNotFoundError:
        raise Unusable(f'{pre_commit[0]} is not installed')
    if code:
        raise Unusable(f'{name} --version: {err.strip()}')
    return out.strip()


def binding(paths, env, deadline, start):
    """What evidence of runs on paths with env given is bound to, the contents apart, as things are now."""
    config = Path(CONFIG).read_bytes() if os.path.exists(CONFIG) else None
    return {'head': git('rev-parse', 'HEAD').strip(), 'paths': sorted(set(paths)),
            'config': digest(config) if config is not None else '',
            'preCommit': pre_commit_identity(deadline, start) if config is not None else {}, 'env': env,
            'inherited': {k: digest(os.fsencode(v)) for k, v in hook_env(os.environ).items()
                          if not PER_CALL.match(k) and k not in env}}


def differing(a, b):
    """The keys of two dicts whose values differ or that one lacks."""
    return sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))


def mismatch(bound, paths, env, deadline, start):
    """What changed since evidence bound to `bound` was made, '' when nothing."""
    now = binding(paths, env, deadline, start)
    if bound['head'] != now['head']:
        return f"HEAD is {now['head']}, not {bound['head']}, which the hooks ran on"
    if bound['paths'] != now['paths']:
        return f"the hooks ran on {', '.join(bound['paths'])}, not {', '.join(now['paths'])}"
    if bound['config'] != now['config']:
        return f'{CONFIG} changed since the hooks ran'
    if bound['preCommit'] != now['preCommit']:
        return f"pre-commit is {json.dumps(now['preCommit'])}, not {json.dumps(bound['preCommit'])}, which ran the hooks"
    # names only: a value may be the caller's secret
    if names := differing(bound['env'], env):
        return f"--env gives another {', '.join(names)} than the hooks ran with"
    if names := differing(bound['inherited'], now['inherited']):
        return f"the environment's {', '.join(names)} changed since the hooks ran"
    by_path = [{line.split(' ', 2)[2]: line for line in lines} for lines in (bound['contents'], contents(paths))]
    if names := differing(*by_path):
        return f"content changed since the hooks last ran on it: {', '.join(names)}"
    return ''


def write_evidence(file, bound, covers):
    with open(file, 'x', encoding='utf-8') as f:
        json.dump(sealed({**bound, **covers}), f)


def read_evidence(file):
    try:
        found = json.loads(Path(file).read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise Unusable(f'{file} is unreadable: {e}')
    shape = {'head': str, 'paths': list, 'contents': list, 'after': list, 'config': str, 'preCommit': dict, 'env': dict, 'inherited': dict,
             'passed': list, 'excused': list, 'seal': str}
    if not isinstance(found, dict) or any(not isinstance(found.get(k), t) for k, t in shape.items()):
        raise Unusable(f'{file} holds no hook evidence')
    seal = found.pop('seal')
    if sealed(found)['seal'] != seal:
        raise Unusable(f'{file} does not match its seal')
    return found


def installed(hook_type):
    """The hook script git runs for hook_type here, None without one."""
    script = Path(git('rev-parse', '--git-path', 'hooks').strip()) / hook_type
    return script if script.exists() else None


def other_pre_commit(bound, deadline, start):
    """Why the installed pre-commit hook would not run what bound's evidence is of, '' when it would, or when it is not
    a script pre-commit wrote."""
    script = installed('pre-commit')
    text = script.read_text(encoding='utf-8', errors='replace') if script else ''
    if INSTALLED not in text:
        return ''
    line = {name: re.search(rf'^{name}=(.*)$', text, re.MULTILINE) for name in ('INSTALL_PYTHON', 'ARGS')}
    if not all(line.values()):
        return f'{script} does not say which pre-commit it runs'
    config = next((w.partition('=')[2] for w in shlex.split(line['ARGS'][1].strip('()')) if w.startswith('--config=')), CONFIG)
    if config != CONFIG:
        return f'the installed pre-commit hook reads {config}, not {CONFIG}'
    python = ''.join(shlex.split(line['INSTALL_PYTHON'][1]))
    # The script falls back to the pre-commit on PATH, which mismatch() compares.
    if not os.access(python, os.X_OK) or not bound['preCommit'] or python in bound['preCommit']['python']:
        return ''
    runs = version(deadline, start, python, '-mpre_commit')
    return '' if runs == bound['preCommit']['version'] else f"the installed hook runs {runs}, not {bound['preCommit']['version']}"


def covered(file, paths, env):
    """The ids of the hooks file, evidence of an earlier run, lets a commit of paths with env given skip. Unusable, saying
    why, when it is evidence of anything but what that commit would hold and run."""
    start = time.monotonic()
    bound = read_evidence(file)
    if why := mismatch(bound, paths, env, DEADLINE, start):
        raise Unusable(why)
    if dirty := [line.split(' ', 2)[2] for line in bound['contents'] if line.split(' ', 2)[1].endswith('-dirty')]:
        raise Unusable(f"the hooks saw uncommitted changes in submodule(s) {', '.join(dirty)}, which it does not bind")
    # The hooks saw the tree, tracked changes the commit leaves out included; its own hooks would not.
    changed = git('--literal-pathspecs', 'diff', '--name-only', '--no-renames', '-z', 'HEAD').split('\0')
    if left := [p for p in changed if p and p not in paths and not IDE_DRIFT.match(p)]:
        raise Unusable(f"the hooks ran beside changes the commit leaves out: {', '.join(left)}")
    if why := other_pre_commit(bound, DEADLINE, start):
        raise Unusable(why)
    later = {stage for stage in LATER_STAGES if installed(stage)}
    # SKIP reaches every hook type the commit runs: a hook that also runs at a later one never passed there.
    return bound['excused'] + [h['id'] for h in bound['passed'] if not later & set(h['stages'])]


def passes(paths, deadline, start, what, skip=(), proof=None):
    """(exit code, ids of the hooks that modified files, the last run's failures, its roster) of pre-commit on paths,
    run once more when it failed after a hook modified files. With proof, each run gets commit_index()'s index, made anew
    as the run before may have rewritten files: a hook reading the index judges there what the commit will hold."""
    ids = []
    for n in (1, 2):
        before = contents(paths) if proof else None
        with commit_index(paths) if proof else contextlib.nullcontext() as index:
            code, records = pre_commit(paths, deadline, start, f'{what} {n}', skip=skip, index=index)
        modified, failures, roster = results(records, code)
        if proof:
            proof.ran(before, records, code, failures)
        ids += [h for h in modified if h not in ids]
        # A rerun repairs what a hook rewrote; the same failure again only spends another pass (#140).
        if not code or not modified:
            break
    return code, ids, failures, roster


def run_hooks(paths, deadline=DEADLINE, start=None, proof=None):
    if not os.path.exists(CONFIG):
        return False, True, [], [], [], []
    start = time.monotonic() if start is None else start
    code, ids, failures, roster = passes(paths, deadline, start, 'run', proof=proof)
    found, excused, not_rerun = failures, [], {}
    while True:
        expected = {}
        for f in found:
            if f['hook'] == UNOWNED:
                continue
            # A hook that rewrote files is judged by what it wrote.
            why = 'it modified files' if f['hook'] in ids else unselected(f, roster)
            if why:
                not_rerun.setdefault(f['hook'], why)
            elif f['hook'] not in excused:
                expected.setdefault(f['hook'], []).append(comparable(f['output'], os.getcwd()))
        newly, late = baseline(expected, paths, deadline, start) if expected else ([], {})
        excused += newly
        for hook, why in late.items():
            not_rerun.setdefault(hook, why)
        if not newly or not {f['hook'] for f in found} <= set(excused) or not may_stop(roster):
            break
        # fail_fast may have stopped the run at an excused hook: every other hook must pass on the change, as the
        # commit will run them with the same SKIP, or fail on HEAD too.
        try:
            _, more, found, roster = passes(paths, deadline, start, 'without the excused', skip=excused, proof=proof)
        except Late as e:
            failures.append({'hook': UNOWNED, 'error': copyable(str(e)), 'tail': []})
            break
        ids += [h for h in more if h not in ids]
        failures += found
    return True, not code, ids, failures, excused, [{'hook': h, 'why': w} for h, w in not_rerun.items()]


class HooksJob(detached.Work):
    """The runs as a job (detached.py): this script's own form without --job, in a process of its own; the parsed
    arguments and the time.monotonic() it began in a call, nothing in the runner."""
    script = Path(__file__).resolve()

    def __init__(self, a=None, start=None):
        self.a, self.start = a, start

    def request(self, revision):
        return {'paths': self.a.path, 'env': self.a.env, 'timeoutSeconds': self.a.timeout_seconds, 'revision': revision}

    def prepare(self):
        revision = git('rev-parse', 'HEAD').strip()
        scratch = tempfile.mkdtemp(prefix='pr-babysit-hooks-')
        return {'revision': revision, 'top': os.getcwd(), 'scratch': scratch, 'uses': [scratch],
                'paths': self.a.path, 'env': self.a.env, 'deadline': self.a.timeout_seconds}

    def release(self, made):
        # HEAD's tree and records file, when a kill kept hooks.py from removing its own
        for tmp in Path(made['scratch']).glob('hooks-base-*'):
            forget(str(tmp), 0, time.monotonic())
        shutil.rmtree(made['scratch'], ignore_errors=True)
        return [made['scratch']] if os.path.lexists(made['scratch']) else []

    def spawn(self, made, d, **group):
        argv = [sys.executable, str(self.script), f"--deadline-seconds={made['deadline']}", f"--scratch={made['scratch']}",
                f"--evidence={d / 'evidence.json'}", *(f'--env={k}={v}' for k, v in made['env'].items()), '--', *made['paths']]
        with open(d / 'hooks.out', 'wb') as out:
            return subprocess.Popen(argv, cwd=made['top'], stdout=out, **group)

    def finish(self, made, d, code, state):
        done = {'revision': made['revision']}
        if state == 'done':
            printed = (d / 'hooks.out').read_text(encoding='utf-8', errors='replace').splitlines()
            try:
                line = json.loads(printed[-1])
            except (IndexError, ValueError):
                raise Unusable(f"hooks.py exited {code} without its line; see {(d / 'runner.log').as_posix()}")
            if 'error' in line:
                raise Unusable(line['error'])
            del line['seal']
            done.update(line)
        self.release(made)
        return done

    def stale(self, receipt):
        if receipt['state'] != 'done':
            return None
        bound = read_evidence(receipt['evidence'])
        # a hook may have changed the contents the evidence is bound to: runs made again would only do so again
        return mismatch({**bound, 'contents': bound['after']}, self.a.path, self.a.env,
                        self.a.wait_seconds + VERSION_GRACE, self.start) or None


def parse(argv):
    options, paths = leading(argv, OPTIONS)
    p = Parser(prog='hooks.py')
    p.add_argument('--env', action='append', default=[])
    p.add_argument('--deadline-seconds', type=int)
    p.add_argument('--evidence')
    p.add_argument('--scratch')  # a job's own
    detached.add_arguments(p, JOB_GRACE)
    a = p.parse_args(options)
    a.path = paths
    if not paths or (a.deadline_seconds is not None and a.deadline_seconds < 1):
        raise Unusable(USAGE)
    if a.job is not None and (a.deadline_seconds is not None or a.evidence):
        raise Unusable('usage: with --job, --timeout-seconds is the deadline and DIR holds the evidence')
    detached.check_arguments(a)
    a.env = given_env(a.env)
    return a


def collect(argv):
    global SCRATCH
    a = parse(argv)
    paths = a.path
    start = time.monotonic()
    checkout_top()
    if a.job is not None:
        # hooks.py stops its hooks itself at the deadline; the runner stops only one that fails to
        return detached.wait(HooksJob(a, start), a, limit=a.timeout_seconds + JOB_GRACE)
    SCRATCH = a.scratch
    if a.evidence and os.path.lexists(a.evidence):
        raise Unusable(f'{a.evidence} already exists: evidence is of one run')
    deadline = a.deadline_seconds or DEADLINE
    before = status()
    snapshot_before = snapshot(paths, before)
    proof = Proof() if a.evidence else None
    if proof:
        bound = binding(paths, a.env, deadline, start)
        proof.contents = contents(paths)
    ran, passed, ids, failures, base_failed, not_rerun = run_hooks(paths, deadline, start, proof)
    after = status()
    failed = [{'hook': f['hook'], 'error': f['error'], 'tail': f['tail']} for f in failures]
    out = {'ran': ran, 'passed': passed, 'modifiedBy': ids, 'failed': failed, 'baselineFailed': base_failed,
           'notRerun': not_rerun, 'before': before, 'after': after, 'snapshotBefore': snapshot_before,
           'snapshotAfter': snapshot(paths, after)}
    if proof:
        covers = proof.covers(base_failed)
        write_evidence(a.evidence, {**bound, 'contents': proof.contents, 'after': contents(paths)}, covers)
        out.update(evidence=Path(a.evidence).as_posix(), covers=[*covers['excused'], *(h['id'] for h in covers['passed'])])
    return out


if __name__ == '__main__':
    if sys.argv[1:2] == ['--run-job']:
        sys.exit(detached.run(HooksJob(), sys.argv[2]))
    # SIGTERM unwinds like Ctrl-C, through pre_commit's kill of the hook group.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))
    sys.exit(report(collect, sys.argv[1:], seal=True))
