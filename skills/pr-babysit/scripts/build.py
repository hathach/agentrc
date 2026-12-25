#!/usr/bin/env python3
"""Build pr-babysit's fix batch as the checkout stands and report what ran.

  build.py --path P... --command CMD [--base-sha SHA] [--setup LINES] [--require TOOL ...] [--require-path PATH ...]
           [--shell bash|powershell] [--job DIR --wait-seconds S --timeout-seconds T [--abandon-seconds A]]

Pass values as --flag=VALUE when one may start with a dash. Run from the
checkout's top level. The checkout is built as it stands, uncommitted changes
included, in a fresh build directory that `<BUILD>` in CMD names, removed
afterwards; the log is kept. `snapshot` names the state of PATH, a sha256 over
`git diff --binary HEAD -- PATH` and every untracked file under PATH, taken
before the build and again after it as `snapshotAfter`: a build that rewrote
the batch's sources shows as two different digests. `<BASE>` in CMD names
`git merge-base SHA HEAD`, the PR's base as --base-sha gives it, so a build
that selects its targets from a change diffs against that base, never a local
branch that may lag it (#587); a SHA not in the checkout, or one with no
merge-base, is an error before anything is made. CMD without `<BASE>` ignores
--base-sha.

One shell runs SETUP (the environment the build contract requires, such as
sourcing a toolchain's export script), checks that each TOOL is on PATH and
each PATH there, a directory with something in it (an SDK; a submodule never
checked out is an empty one) or a file, taken literally, no variable expanded,
then runs CMD, so the build sees what setup exported; the log's last line
names what is missing. `stage` names the step the
shell last entered: `setup`, `prerequisite` or `build`. A shell that stopped
before `build` never built: its environment is missing, whatever its status.
The shell is bash (on Windows bash.exe from PATH), or with --shell powershell
Windows PowerShell from System32 (pwsh off Windows), SETUP and CMD then
PowerShell code, for a Windows host that runs no bash: a failed cmdlet stops
the shell wherever it is, and a step's status is otherwise its last native
program's.

stdout ends with one JSON line {revision, snapshot, snapshotAfter, command,
baseSha, base, setup, requires, stage, buildDir, exit, usageError, log,
retained, seal} (seal: facts.sealed): revision is HEAD, command as run, its
<BUILD> and <BASE> expanded, baseSha the --base-sha <BASE> was resolved from
and base what it became (both null without <BASE>), setup and requires as
given ('' and [] without them; requirePaths, as given, only with --require-path),
exit the shell's status,
retained what cleanup had to leave behind. usageError is the line a command
that refused its own arguments printed, else null: one that exited 2 in the
build step and opened its output with argparse's `usage:` (its `<prog>: error:`
line reported when it printed one) or Python's `can't open file`, or printed an
`error:` line (`error: ...` or `<prog>: error: ...`) naming one of the
command's own options, as check_build.py's `error: --worktree needs --base`
for `--worktree`; it built nothing, so its failure says nothing of the change
(#557). A compiler's `error:`, such as rustc's or `clang: error: no such
file`, names no option of the command and is the build's.
Exit 0 with that line, whatever the build did; exit 2 with {"error": ...} when
the build could not be set up, naming anything cleanup had to leave behind.

With --job, the build outlives the call that asks for it, so a caller whose
shell calls are bounded waits it out in several: DIR names it, the first call
starts it in a process of its own and every call, the first included, waits up
to S seconds for it. A call that sees it finish prints its line with `state`
`done`, or `timedOut` when it ran past T seconds and was killed (exit is then
the stopped shell's status, which on Windows, whose tree kill may end the
shell's children before it, can be 0); one that does not prints {state: running,
revision, elapsed, seal}, and the next call with the same arguments and DIR
waits again. A build no call has waited on for A seconds (900) is killed, so a
caller that stops asking leaves nothing running. A stopped build takes every
process below it along, one in a session of its own included (on Linux; on
other POSIX hosts its process group, on Windows its process tree), and one
still running after is an error that no later call builds over while it runs. DIR
holds one request: other arguments, or another HEAD, are an error; a finished
build whose sources have changed since, or that was abandoned, is set aside and
built again. One whose runner died without a receipt is too on Linux, once no
process of it is found; elsewhere it stays an error until DIR is removed by hand
(detached.py).
"""

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import detached  # noqa: E402
from commits import bounded  # noqa: E402
from facts import FULL_SHA, Parser, Unusable, attempt, checkout_top, git, report  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
import windows  # noqa: E402

LOGS = Path(tempfile.gettempdir()) / 'pr-babysit-builds'
STAGES = ('setup', 'prerequisite', 'build')
# The line the shell prints as the build step starts: what follows is the command's own output.
BUILD_MARK = '--- pr-babysit build.py: build ---'
USAGE_EXIT = 2  # argparse's, and Python's for a script it cannot open
USAGE_ERROR = re.compile(r'(?:[\w.-]+: )?error: ')
NO_SCRIPT = re.compile(r".+: can't open file '")
OPTION = re.compile(r'--?[A-Za-z][\w-]*')  # a command's `-x` or `--xx` word, short of any `=value`
USAGE_LINES = 20  # how far into the output a usage error's `error:` line is looked for


def script(setup, requires, paths, command):
    """One shell for every step, each announcing itself in $PR_BABYSIT_STAGE first."""
    mark = lambda stage: f'echo {stage} > "$PR_BABYSIT_STAGE"\n'
    tools = ''.join(f'command -v {shlex.quote(t)} >/dev/null || {{ echo "missing tool: "{shlex.quote(t)}; exit 127; }}\n'
                    for t in requires)
    held = ''.join(f'[ -e {p} ] && [ -n "$(ls -A -- {p})" ] || {{ echo "missing or empty: "{p}; exit 127; }}\n'
                   for p in map(shlex.quote, paths))
    # setup runs bare, never as a condition, so a `set -e` in it still stops the shell
    return (mark('setup') + (f'{setup}\npr_babysit_setup=$?; [ "$pr_babysit_setup" -eq 0 ] || exit "$pr_babysit_setup"\n' if setup else '') +
            mark('prerequisite') + tools + held + mark('build') + f'echo {shlex.quote(BUILD_MARK)}\n' + command + '\n')


def ps_quote(s):
    """A PowerShell single-quoted literal: ' and the curly single quotes PowerShell also takes for it, each doubled."""
    return "'" + re.sub("['‘’‚‛]", lambda m: m[0] * 2, s) + "'"


def ps_script(setup, requires, paths, command):
    """script() for Windows PowerShell: the same steps and marks. A failed cmdlet stops the shell with status 1
    wherever it is ($ErrorActionPreference Stop: no later success masks it); a step's status is otherwise its last
    native program's, as bash's is its last command's."""
    mark = lambda stage: ("$ErrorActionPreference = 'Stop'\n" if stage == 'setup' else '') + \
        f"[IO.File]::WriteAllText($env:PR_BABYSIT_STAGE, '{stage}')\n"
    # $? first: any statement, the `if` reading LASTEXITCODE too, resets it
    status = ('$pr_babysit_ok = $?\nif ($LASTEXITCODE) { exit $LASTEXITCODE }\n'
              'if (-not $pr_babysit_ok) { exit 1 }\n')
    tools = ''.join(f"if (-not (Get-Command {ps_quote(t)} -ErrorAction SilentlyContinue)) "
                    f"{{ Write-Output ('missing tool: ' + {ps_quote(t)}); exit 127 }}\n" for t in requires)
    held = ''.join(f"if (-not (Test-Path -LiteralPath {p}) -or ((Test-Path -LiteralPath {p} -PathType Container) -and "
                   f"-not (Get-ChildItem -LiteralPath {p} -Force | Select-Object -First 1))) "
                   f"{{ Write-Output ('missing or empty: ' + {p}); exit 127 }}\n" for p in map(ps_quote, paths))
    return (mark('setup') + ('$global:LASTEXITCODE = 0\n' + f'{setup}\n' + status if setup else '') +
            mark('prerequisite') + tools + held + mark('build') + f'Write-Output {ps_quote(BUILD_MARK)}\n' +
            '$global:LASTEXITCODE = 0\n' + command + '\n' + status + 'exit 0\n')


def usage_error(log, stage, build_exit, command):
    """The line command printed in log refusing its own arguments, else None."""
    if stage != 'build' or build_exit != USAGE_EXIT:
        return None
    lines = Path(log).read_text(encoding='utf-8', errors='replace').splitlines()
    # the header shows the marker only inside its `$ echo` line
    printed = lines[lines.index(BUILD_MARK) + 1:] if BUILD_MARK in lines else []
    out = [t for t in (bounded(line).strip() for line in printed) if t]
    if not out:
        return None
    errors = [t for t in out[:USAGE_LINES] if USAGE_ERROR.match(t)]
    if out[0].startswith('usage: '):
        return next(iter(errors), out[0])
    if NO_SCRIPT.match(out[0]):
        return out[0]
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    options = {m[0] for w in words if (m := OPTION.match(w))}
    return next((t for t in errors if any(re.search(rf'(?<![\w-]){re.escape(o)}(?![\w-])', t) for o in options)), None)


def snapshot(paths):
    """The uncommitted state of paths, as one digest."""
    h = hashlib.sha256()
    diff = subprocess.run(['git', '--literal-pathspecs', 'diff', '--binary', 'HEAD', '--', *paths], capture_output=True)
    if diff.returncode != 0:
        raise Unusable(f"git diff: {diff.stderr.decode(errors='replace').strip()}")
    h.update(diff.stdout)
    for f in sorted(p for p in git('--literal-pathspecs', 'ls-files', '--others', '--exclude-standard', '-z', '--', *paths).split('\0') if p):
        h.update(f.encode() + b'\0')
        h.update(Path(f).read_bytes() if Path(f).is_file() else b'')
    return h.hexdigest()


def bash():
    """'bash'; on Windows bash.exe from PATH alone: not the cwd, the PR's checkout, nor System32's WSL launcher."""
    if found := windows.bash():
        return found
    raise Unusable('no bash.exe on PATH (System32 holds only the WSL launcher)')


def powershell():
    if found := windows.powershell():
        return found
    raise Unusable('no Windows PowerShell in System32' if os.name == 'nt' else 'no pwsh on PATH')


def merge_base(sha):
    """What <BASE> names: sha's merge-base with HEAD; Unusable when sha is not in the checkout or has none."""
    if attempt('git', 'cat-file', '-e', f'{sha}^{{commit}}')[0]:
        raise Unusable(f"the PR's base {sha} is not in the checkout: fetch it")
    code, out, err = attempt('git', 'merge-base', sha, 'HEAD')
    if code:
        raise Unusable(f"the PR's base {sha} has no merge-base with HEAD" + (f': {err.strip()}' if err.strip() else ''))
    return out.strip()


def prepare(a):
    """Everything a build needs before its shell runs, as one JSON-able record."""
    sh = powershell() if a.shell == 'powershell' else bash()
    # <BUILD> goes into the command unquoted: a temp dir with a blank or shell syntax in it would split or run
    if os.name == 'nt' and re.search(r'[\s\'"$`;&|<>()*?[\]{}!#]', Path(tempfile.gettempdir()).as_posix()):
        raise Unusable(f'the temp dir {tempfile.gettempdir()} holds a blank or shell syntax: point TMP and TEMP at a plain path')
    # PowerShell also takes the curly quotes U+2018..U+201E for string delimiters
    if a.shell == 'powershell' and re.search('[‘-„]', tempfile.gettempdir()):
        raise Unusable(f'the temp dir {tempfile.gettempdir()} holds a PowerShell quote: point TMP and TEMP at a plain path')
    top = checkout_top()
    base = a.base_sha and merge_base(a.base_sha)

    LOGS.mkdir(exist_ok=True)
    b = {'sh': sh, 'top': top, 'log': None, 'stageFile': None, 'scriptFile': None, 'buildDir': None, 'paths': a.path,
         'baseSha': a.base_sha, 'base': base, 'setup': a.setup or '', 'requires': a.require, 'requirePaths': a.require_path}
    try:
        fd, b['log'] = tempfile.mkstemp(prefix='candidate-', suffix='.log', dir=LOGS)
        os.close(fd)
        fd, b['stageFile'] = tempfile.mkstemp(prefix='stage-', dir=LOGS)
        os.close(fd)
        b['buildDir'] = Path(tempfile.mkdtemp(prefix='pr-babysit-build-')).as_posix()  # C:/... survives an unquoted <BUILD>
        b['uses'] = [b['buildDir'], Path(b['log']).as_posix()]
        b['command'] = a.command.replace('<BUILD>', b['buildDir']).replace('<BASE>', base or '')
        if a.shell == 'powershell':
            b['shell'] = ps_script(a.setup, a.require, a.require_path, b['command'])
            # a file, -File: -Command would take the script's own quotes as the command line's; a BOM, which Windows
            # PowerShell 5.1 needs to read the file as UTF-8
            fd, b['scriptFile'] = tempfile.mkstemp(prefix='build-', suffix='.ps1', dir=LOGS)
            with os.fdopen(fd, 'w', encoding='utf-8-sig', newline='\n') as f:
                f.write(b['shell'])
            b['argv'] = [sh, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', b['scriptFile']]
        else:
            b['shell'] = script(a.setup, a.require, a.require_path, b['command'])
            b['argv'] = [sh, '-c', b['shell']]
        b['revision'], b['snapshot'] = git('rev-parse', 'HEAD').strip(), snapshot(a.path)
        with open(b['log'], 'ab') as out:
            out.write(''.join(f'$ {line}\n' for line in b['shell'].splitlines()).encode())
    except BaseException as e:
        retained = undo(b)
        if isinstance(e, (Unusable, OSError)):
            fail(e, retained)
        raise
    return b


def cleanup(b):
    """Remove what the build used but its log, which is kept; what stays."""
    if b['buildDir']:
        shutil.rmtree(b['buildDir'], ignore_errors=True)
    for f in (b['stageFile'], b['scriptFile']):
        if f:
            Path(f).unlink(missing_ok=True)
    return [b['buildDir']] if b['buildDir'] and os.path.exists(b['buildDir']) else []


def undo(b):
    """Remove all of a build that never ran; what stays."""
    if b['log']:
        Path(b['log']).unlink(missing_ok=True)
    return cleanup(b)


def fail(e, retained):
    raise Unusable(f'{e}; cleanup left {retained}' if retained else str(e))


def spawn(b, **kw):
    with open(b['log'], 'ab') as out:
        return subprocess.Popen(b['argv'], cwd=b['top'], stdout=out, stderr=subprocess.STDOUT,
                                env={**os.environ, 'PR_BABYSIT_STAGE': b['stageFile']}, **kw)


def finish(b, build_exit):
    stage = Path(b['stageFile']).read_text().strip()
    if stage not in STAGES:
        raise Unusable(f'the build shell left no stage: {stage!r}')
    after = snapshot(b['paths'])
    usage = usage_error(b['log'], stage, build_exit, b['command'])
    return {'revision': b['revision'], 'snapshot': b['snapshot'], 'snapshotAfter': after, 'command': b['command'],
            'baseSha': b['baseSha'], 'base': b['base'], 'setup': b['setup'], 'requires': b['requires'],
            **({'requirePaths': b['requirePaths']} if b['requirePaths'] else {}), 'stage': stage,
            'buildDir': b['buildDir'], 'exit': build_exit, 'usageError': usage, 'log': Path(b['log']).as_posix(), 'retained': cleanup(b)}


def parse(argv):
    p = Parser(prog='build.py')
    p.add_argument('--path', action='append', required=True)
    p.add_argument('--command', required=True)
    p.add_argument('--base-sha')
    p.add_argument('--setup')
    p.add_argument('--require', action='append', default=[])
    p.add_argument('--require-path', action='append', default=[])
    p.add_argument('--shell', choices=('bash', 'powershell'), default='bash')
    detached.add_arguments(p)
    a = p.parse_args(argv)
    if '<BASE>' in a.command and not (a.base_sha and FULL_SHA.match(a.base_sha)):
        raise Unusable('usage: <BASE> in --command needs --base-sha, a full commit SHA')
    if '<BASE>' not in a.command:
        a.base_sha = None  # a command without <BASE> ignores it
    detached.check_arguments(a)
    return a


def request_of(a, revision):
    return {'paths': a.path, 'command': a.command, **({'baseSha': a.base_sha} if a.base_sha else {}),
            'setup': a.setup or '', 'requires': a.require, **({'requirePaths': a.require_path} if a.require_path else {}),
            'timeoutSeconds': a.timeout_seconds, 'revision': revision, **({'shell': a.shell} if a.shell != 'bash' else {})}


class Build(detached.Work):
    """The build as a job (detached.py): build.py's arguments in a call, nothing in the runner."""
    script = Path(__file__).resolve()

    def __init__(self, a=None):
        self.a = a

    def request(self, revision):
        return request_of(self.a, revision)

    def prepare(self):
        return prepare(self.a)

    def undo(self, made):
        undo(made)

    def release(self, made):
        return cleanup(made)

    def spawn(self, made, d, **group):
        return spawn(made, **group)

    def finish(self, made, d, code, state):
        return finish(made, code)

    def stale(self, receipt):
        return 'the sources changed since' if snapshot(self.a.path) != receipt['snapshotAfter'] else None


def collect(argv):
    a = parse(argv)
    if a.job is not None:
        return detached.wait(Build(a), a)
    b = prepare(a)
    try:
        proc = spawn(b)
    except OSError as e:
        fail(e, undo(b))
    try:
        return finish(b, proc.wait())
    except (Unusable, OSError) as e:
        fail(e, cleanup(b))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--run-job']:
        sys.exit(detached.run(Build(), sys.argv[2]))
    sys.exit(report(collect, sys.argv[1:], seal=True))
