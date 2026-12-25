#!/usr/bin/env python3
"""Fold the current branch's unpublished commits into the groups a caller names, the tip tree unchanged.

  fold.py plan --base SHA
  fold.py apply --groups FILE
  fold.py recover --head SHA

plan fetches every configured remote, one at a time (git 2.41 or later), then lists the commits of the current branch
that neither BASE, a commit one of those fetches reported fetching, nor anything a remote-tracking ref, a tag or another
ref a remote's fetch refspec writes pointed at once that remote was fetched holds: the only ones a fold may rewrite.
BASE is the caller's lower bound, the newest commit it knows was ever published or that is not the task's. A fetch
follows its remote's own refspecs, which may leave a pushed branch out, and a push can go where none reads: another URL
of a remote (pushurl, pushInsteadOf, a second url), or a URL that the branch's pushRemote or remote, or
remote.pushDefault, holds instead of a remote's name. So each place a push goes is listed too, one ls-remote each: what
its refs point at is protected, and its branches' and tags' objects missing here are fetched into no ref. A branch since
deleted, or pushed to a URL no config names, is protected only by BASE.

apply reads {"base": SHA, "head": SHA, "groups": [{"commits": [SHA, ...], "message": "..."}]}, full SHAs as plan printed
them, base and head the ones it was run on. The groups must hold each listed commit exactly once; they become one commit
each, in the file's order, a group's commits picked in the order it names them. A group without "message" keeps its
first commit's; every group keeps its commits' one author and its first commit's author date. The commits are rebuilt by
cherry-pick on the listed range's parent in a temporary worktree, through the commit hooks a commit in the checkout
would run: git's own folder when core.hooksPath is unset, an absolute one as it is, and a relative one as each group's
tree holds it, once that copy is shown to be the checkout's. Making the worktree and picking into it run no hook, so
what a post-checkout hook would prepare there is missing. The branch moves only when the new tip's tree is the old tip's
and a second plan still reads the same; the old tip is kept at refs/fold/<branch>, written in the branch's own ref
transaction. The checkout's index and files are never written, so anything that goes wrong (a conflict, a failing hook,
a hook that rewrites a commit, a group that changes nothing, a backup ref that cannot be written) leaves the branch as
it was, moved back if git had moved it before the backup failed. Only where that cannot be done (another process moved
the branch, a hook blocks the move back) is it elsewhere, and the refusal then says where. Nothing else may push the
branch while apply runs: a push landing after that second plan is not seen.

A SIGINT, SIGTERM or SIGHUP, unless ignored when apply started, ends the git command running, a commit with its hooks,
and refuses; from just before the branch moves it is ignored, so the fold ends with its receipt. Either way the
temporary worktree is removed first, within CLEANUP seconds. A SIGKILL leaves the branch at the old or the new tip, the
same content either way, and the locked temporary worktree. The git command it was running goes on without it, a commit
with its hooks, and keeps the branch held until it has ended, which it does after its hooks. On POSIX every process it
started holds the branch too, a daemon a hook left included. On Windows git hands its hooks no such hold: where that git
command was killed as well, see that none of its hooks still runs before the next recover or apply.

recover tells a caller that got no JSON line what the apply of the groups planned on --head did: SHA is that plan's
head. It prints the receipt apply would have when the branch and its backup are where that fold put them, else it
refuses, with apply's own error if it had one and where the branch is. It reads the record apply keeps for each branch
under fold-commits/ in the common git directory, written before the temporary worktree is made, again before the branch
moves and at the end, and removes what a killed run left: only a worktree with the lock reason that run gave it. It
refuses while an apply on the branch, or what a killed one left running, still runs. The next apply on the branch
replaces the record, removing first what it names, unless the branch moved before that apply held it.

Refused, with nothing changed: a detached HEAD, staged or unstaged changes to tracked files outside .idea/, a remote
that cannot be fetched, a place pushes go that cannot be listed or fetched from, or that insteadOf rewrites to another
URL when it is read, a remote that cannot be listed where a negative refspec is matched against the ref a named source
resolves to, or that no longer has that ref when it is listed, a remote with no fetch refspec, or with one that maps to
no local ref (no destination, or a glob one outside refs/), so that nothing here records what it holds, a merge or an
empty commit in the range, groups that miss, repeat or add a commit, a group of several authors, a message, as given or
as the commit hooks left it, with no subject, an autosquash subject (fixup!, squash!, amend!) or a line crediting an
agent or linking a session (lib/attribution.py's agent_credit_in: a person's Co-authored-by passes), or without the
Co-authored-by of a person that a commit of its group credits, as a trailer git reads where that commit has it as one,
a branch that moved before apply held it, a core.hooksPath that is empty, holds `..`, or is
relative and not a folder HEAD tracks with nothing untracked or ignored under it, with no link or special file on its
way or under it, and the same names, bytes and executability in every group's rebuilt tree as in the checkout (a layout
the script cannot prove is left to the user; what a hook reads outside that folder is not compared), a temporary
worktree that would run another hooks folder than the checkout for any group's commit (a conditional include, a hook
that sets core.hooksPath), a hooks path, the name of a remote or of a ref the fold reads, a fetch refspec, or a commit's
author or message once git re-encodes it, that is not UTF-8, a given message UTF-8 cannot encode (a lone surrogate),
another apply, or what a killed one left, still running on the branch, and git's location variables set (GIT_DIR,
GIT_INDEX_FILE, ...: a hook's environment).

stdout ends with one JSON line. plan: {"outcome": "planned" | "nothing", "branch", "base", "head", "onto", "commits":
[{"sha", "subject", "author", "date", "paths"}], "remotes", "alsoOn"}, onto the parent the range would be rebuilt on,
remotes the ones fetched, alsoOn the other local branches that hold a listed commit and would keep the old one. apply:
{"outcome": "folded" | "nothing", "branch", "onto", "old", "new", "backup", "groups": [{"sha", "subject", "from"}],
"left"}, left the temporary paths, and the temporary worktree's registration, that could not be removed; "nothing" when
every group is one commit kept in place with its message. recover: apply's "folded" line. A refusal is {"outcome":
"refused", "error", "left"}. Exit 0, or 2 on a refusal; a usage error exits 2 with argparse's message and no JSON line.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'pr-babysit' / 'scripts'))
from facts import Busy, IDE_DRIFT, Unusable, locked, read_record, write_record  # noqa: E402
from hooks import registered, removed  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
import attribution  # noqa: E402
import windows  # noqa: E402

if os.name == 'nt':
    import msvcrt

GIT_LOCATION = ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR', 'GIT_OBJECT_DIRECTORY',
                'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_PREFIX', 'GIT_NAMESPACE')
AUTOSQUASH = re.compile(r'(?:fixup|squash|amend)! ')
SHA = re.compile(r'[0-9a-f]{40}(?:[0-9a-f]{24})?')
LOGIN = re.compile(r'(?<=://)\S+(?=@)')
KEPT = 20   # lines of a failed command's output a refusal quotes
SIGNALS = [getattr(signal, name) for name in ('SIGINT', 'SIGTERM', 'SIGHUP') if hasattr(signal, name)]
POLL = 0.2      # seconds between looks for a stop signal while a git command runs
GRACE = 2       # seconds a command asked to end gets before it is killed
CLEANUP = 20    # seconds the removal of the temporary worktree may take


class Refused(Exception):
    left = ()   # what fold's cleanup could not remove

    def __init__(self, why):
        super().__init__(redacted(why))     # git's words, or a command's arguments, may hold a URL's password


def redacted(text):
    """text with what each URL in it holds before an @, a password or token, as ***. git ends the host at an unescaped /
    in one, so what precedes that is a host and a port to it, which its error names again."""
    named = {part for login in LOGIN.findall(text) if '/' in login
             for part in re.split('[:@]', login.split('/')[0]) if part}
    text = LOGIN.sub('***', text)
    for part in named:
        text = re.sub(rf'(?<!\w){re.escape(part)}(?!\w)', '***', text)
    return text


# signal: the first one stoppable() caught; held: from now on one is neither caught nor obeyed
stop = SimpleNamespace(signal=None, held=False)
# the descriptor that holds the branch for alone(), which each git command run under it inherits: the hold outlives a
# kill of this process alone for as long as that command and its hooks run
lock = SimpleNamespace(fd=None)


@contextlib.contextmanager
def stoppable():
    """SIGINT, SIGTERM and SIGHUP, unless ignored, only noted in stop, so that they end the fold between two of its
    steps and never inside one; a no-op off the main thread, where Python runs no handler."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def note(number, _):
        if not stop.held and stop.signal is None:
            stop.signal = number
    before = {s: signal.signal(s, note) for s in SIGNALS if signal.getsignal(s) is not signal.SIG_IGN}
    try:
        yield
    finally:
        for s, handler in before.items():
            signal.signal(s, signal.SIG_DFL if handler is None else handler)
        stop.signal, stop.held = None, False


def heed(hold=False):
    """Refuse for a stop signal noted while none was held; with hold, hold them from here on."""
    obeyed, stop.held = not stop.held, stop.held or hold
    if stop.signal is not None and obeyed:
        raise Refused(f'stopped by {signal.Signals(stop.signal).name} before the branch was moved')


def tried(*argv, cwd=None, input=None, strict=False, apart=False, timeout=None):
    """git argv; with strict, a successful stdout that is not UTF-8 refuses. A stop signal ends it and refuses, and
    timeout seconds end it. apart: in a process group of its own, so that its hooks end with it; so is every command
    once signals are held, which one sent to this whole group must not reach."""
    heed()
    apart = apart or stop.held
    group = ({} if not apart else {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt'
             else {'start_new_session': True})
    if lock.fd is not None and os.name == 'nt':
        group['startupinfo'] = subprocess.STARTUPINFO(lpAttributeList={'handle_list': [msvcrt.get_osfhandle(lock.fd)]})
    elif lock.fd is not None:
        group['pass_fds'] = (lock.fd,)
    # A file, not a pipe: communicate() called again after a timeout stops feeding one. Bytes in: a text-mode stdin
    # writes each \n as \r\n on Windows, which git's --stdin protocols refuse.
    with tempfile.TemporaryFile() if input is not None else contextlib.nullcontext() as stdin:
        if input is not None:
            stdin.write(input.encode('utf-8'))
            stdin.seek(0)
        with subprocess.Popen(['git', *argv], cwd=cwd, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'}, **group) as proc:
            out, err = output(proc, apart, timeout)
    heed()
    done = subprocess.CompletedProcess(argv, proc.returncode, out, err)
    # replace: a stray byte in a hook's output must reach the refusal, not raise past it
    done.stderr = done.stderr.decode('utf-8', 'replace')
    try:
        done.stdout = done.stdout.decode('utf-8', 'strict' if strict and not done.returncode else 'replace')
    except UnicodeDecodeError as e:
        raise Refused(f"git {' '.join(argv)}: not UTF-8, so it cannot be used as it is: {e}") from None
    return done


def output(proc, apart, timeout):
    """proc's stdout and stderr once it is done; at a stop signal or past timeout it is asked to end, so that git
    removes its lock files, and past GRACE killed."""
    late, asked = time.monotonic() + (timeout or float('inf')), None
    while True:
        try:
            said = proc.communicate(timeout=POLL)
            if asked is not None and apart:
                end(proc, apart, kill=True)     # a hook that outlived git, its output elsewhere
            return said
        except subprocess.TimeoutExpired:
            now = time.monotonic()
        if asked is None and (stop.signal is not None and not stop.held or now > late):
            asked = now
            end(proc, apart)
        elif asked is not None and now > asked + GRACE:
            end(proc, apart, kill=True)
            try:
                return proc.communicate(timeout=GRACE)
            except subprocess.TimeoutExpired as e:  # a process that left the group holds the pipes
                return e.stdout or b'', e.stderr or b''


def end(proc, apart, kill=False):
    if os.name == 'nt':
        windows.kill_tree(proc, GRACE)
        return
    number = signal.SIGKILL if kill else signal.SIGTERM
    with contextlib.suppress(ProcessLookupError, PermissionError):     # gone, or on macOS a zombie
        if apart:
            os.killpg(proc.pid, number)
        else:
            proc.send_signal(number)


def git(*argv, cwd=None, input=None, strict=False):
    done = tried(*argv, cwd=cwd, input=input, strict=strict)
    if done.returncode:
        raise Refused(f"git {' '.join(argv)}: {said(done)}")
    return done.stdout


def lines_of(out):
    """The lines of git's output, split at a newline alone: a name in one may hold U+0085, U+00A0 or U+2028, where
    splitlines() or split() would cut it."""
    return out.removesuffix('\n').split('\n') if out else []


def metadata(fmt, sha, cwd=None):
    """A commit's author or message as UTF-8, whatever i18n.logOutputEncoding asks git to re-encode it to, without the
    signature check log.showSignature prints before it."""
    return git('show', '-s', '--no-show-signature', '--encoding=UTF-8', f'--format={fmt}', sha, cwd=cwd, strict=True)


def said(done):
    lines = (done.stderr + done.stdout).strip().splitlines()
    return '\n'.join(lines[-KEPT:]) or f'exit {done.returncode}'


def current_branch():
    # In full: --short says heads/<name> when a tag shares the branch's name.
    # strict, as every read of a ref, remote or refspec name: with a byte replaced it names another ref, or none; and
    # only the newline off: strip() would take a U+00A0 the name ends in
    found = tried('symbolic-ref', '--quiet', 'HEAD', strict=True)
    if found.returncode or not found.stdout.startswith('refs/heads/'):
        raise Refused('HEAD is detached: a fold moves a branch')
    return found.stdout.removesuffix('\n').removeprefix('refs/heads/')


def survey(base, details=True):
    """What plan prints, read from the checkout and its remotes as they are now; without details, the commits'
    SHAs alone, which fix the rest."""
    branch = current_branch()
    head = git('rev-parse', 'HEAD').strip()
    found = tried('rev-parse', '--verify', '--quiet', f'{base}^{{commit}}')
    if found.returncode:
        raise Refused(f'--base {base} names no commit')
    base = found.stdout.strip()
    if tried('merge-base', '--is-ancestor', base, head).returncode:
        raise Refused(f'--base {base} is not an ancestor of HEAD {head}')
    # the index and the files apart: a staged change whose file was put back differs from HEAD in the index alone;
    # --no-relative: diff.relative would hide what is outside the current directory
    changed = (git('diff', '--name-only', '--no-relative', '--no-renames', '-z', '--cached')
               + git('diff', '--name-only', '--no-relative', '-z'))
    dirty = sorted({p for p in changed.split('\0') if p and not IDE_DRIFT.match(p)})
    if dirty:
        raise Refused(f"uncommitted changes, so HEAD is not what was reviewed: {', '.join(dirty)}")
    remotes = lines_of(git('remote', strict=True))
    tips = set()
    # One at a time, each one's tips read before the next fetch: a later fetch, or a later ref of the same one, can
    # overwrite, through a shared destination or a symbolic ref, or prune, as pruneTags does any tag, what an earlier
    # one wrote; so what each ref fetched is kept as the fetch reports it (--porcelain, git 2.41). By name: --all would
    # leave out a remote whose skipFetchAll is set.
    for remote in remotes:
        fetched = tried('fetch', '--porcelain', '--verbose', '--', remote)
        if fetched.returncode:
            raise Refused(f'cannot fetch {remote}, so what it holds is unknown: {said(fetched)}')
        # <flag> <old> <new> <ref>; a pruned ref's new is all zeros
        tips |= {sha for line in lines_of(fetched.stdout) if len(fields := line[2:].split(' ')) == 3
                 and SHA.fullmatch(sha := fields[1]) and sha.strip('0')}
        tips |= held_by(remote)
    for source, what in push_sources(branch, remotes).items():
        tips |= listed(source, what)
    parents = {}
    # --: a ref name that is also a file in the checkout would be ambiguous; --stdin: a glob destination can name
    # more refs than a command line holds
    for line in git('rev-list', '--parents', '--stdin', head, '--not', base, '--remotes', '--tags', '--',
                    input=''.join(f'^{tip}\n' for tip in sorted(tips))).splitlines():
        sha, *parents[sha] = line.split()
    chain, onto = [], head
    while onto in parents:
        # base is an ancestor of HEAD, so below a merge-free line there is always a parent, and nothing beside it
        if len(parents[onto]) != 1:
            raise Refused(f'{onto} is a merge: only a line of ordinary commits folds')
        chain.append(onto)
        onto = parents[onto][0]
    commits = []
    for sha in reversed(chain):
        if not details:
            commits.append({'sha': sha})
            continue
        author, date, subject = metadata('%an <%ae>%x00%aI%x00%s', sha).rstrip('\n').split('\0')
        paths = [p for p in git('diff-tree', '--no-commit-id', '--name-only', '-r', '-z', sha).split('\0') if p]
        if not paths:
            raise Refused(f'{sha} is an empty commit')
        commits.append({'sha': sha, 'subject': subject, 'author': author, 'date': date, 'paths': paths})
    also = []
    if commits and details:
        held = git('for-each-ref', '--format=%(refname)', '--contains', commits[0]['sha'], 'refs/heads',
                   strict=True)
        also = [b.removeprefix('refs/heads/') for b in lines_of(held) if b != f'refs/heads/{branch}']
    return {'outcome': 'planned' if commits else 'nothing', 'branch': branch, 'base': base, 'head': head,
            'onto': onto, 'commits': commits, 'remotes': remotes, 'alsoOn': also}


def push_sources(branch, remotes):
    """{what to list: what sends a push there} for every destination of the branch's pushes, those a fetch just read
    too: its refspecs may leave out the pushed branch, or a tag. It is a remote's name where that reads the URL, else
    the URL."""
    fetched, found = {}, {}
    for remote in remotes:
        # a fetch reads the first URL alone, a push writes to every one
        fetched.setdefault(lines_of(git('remote', 'get-url', '--', remote, strict=True))[0], remote)
        for url in lines_of(git('remote', 'get-url', '--push', '--all', '--', remote, strict=True)):
            found.setdefault(url, f'a push to {remote}')
    for key in (f'branch.{branch}.pushRemote', 'remote.pushDefault', f'branch.{branch}.remote'):
        named = tried('config', '--null', '--get', key, strict=True)
        if named.returncode > 1:
            raise Refused(f'cannot read {key}: {said(named)}')
        name = named.stdout.split('\0', 1)[0]
        # git takes a name that is no remote's for a URL; `.` is this repository
        if name and name != '.' and name not in remotes:
            found.setdefault(push_url(name), f'what {key} names')
    for url, what in found.items():
        if url not in fetched and read_url(url) != url:
            raise Refused(f'{what} goes to a URL that insteadOf rewrites to another when it is read, so what it holds '
                          'is unknown')
    return {fetched.get(url, url): what for url, what in found.items()}


def push_url(url):
    """Where git pushes for a bare URL: the longest pushInsteadOf it starts with rewrites it, else insteadOf does."""
    rules = tried('config', '--null', '--get-regexp', r'^url\..*\.pushinsteadof$', strict=True).stdout
    best, base = '', None
    for rule in rules.split('\0'):
        key, _, prefix = rule.partition('\n')
        if len(prefix) > len(best) and url.startswith(prefix):
            best, base = prefix, key.removeprefix('url.').removesuffix('.pushinsteadof')
    return read_url(url) if base is None else base + url[len(best):]


def read_url(url):
    return git('ls-remote', '--get-url', '--', url, strict=True).removesuffix('\n')


def listed(source, what):
    """The objects the refs at source point at that this repository has, once what its branches and tags hold is fetched
    into no ref: one unknown here may be built on commits of this branch. The refusals name what, not the URL."""
    found = tried('ls-remote', '--', source)
    if found.returncode:
        raise Refused(f'cannot list where {what} goes, so what it holds is unknown: {said(found)}')
    refs = [line.partition('\t')[::2] for line in lines_of(found.stdout)]
    held = present(sha for sha, _ in refs)
    if wanted := {sha for sha, name in refs if name.startswith(('refs/heads/', 'refs/tags/'))} - held:
        got = tried('fetch', '--quiet', '--stdin', '--no-tags', '--no-prune', '--no-write-fetch-head',
                    '--no-auto-maintenance', '--no-recurse-submodules', '--', source,
                    input=''.join(f'{sha}\n' for sha in sorted(wanted)))
        if got.returncode:
            raise Refused(f'cannot fetch from where {what} goes, so what it holds is unknown: {said(got)}')
    return held | wanted


def present(names):
    """The objects that names, refs or object names, stand for and this repository has."""
    found = git('cat-file', '--batch-check=%(objectname)', input=''.join(f'{name}\n' for name in names))
    return {sha for sha in lines_of(found) if SHA.fullmatch(sha)}    # `<sha> missing` else


def held_by(remote):
    """The objects that the refs remote's fetch wrote, every remote-tracking ref and every tag point at now."""
    names = fetched_into(remote) + lines_of(git('for-each-ref', '--format=%(refname)', 'refs/remotes', 'refs/tags',
                                                strict=True))
    # cat-file resolves a symbolic ref, and its batch takes more names than a command line holds
    return present(names)


def fetched_into(remote):
    """The refs remote's fetch refspecs write, wherever they write them: each a glob destination matches whose
    source no negative refspec excludes, and a name as git's get_local_ref spells it out, when it
    exists and no negative excludes the remote ref its source resolves to."""
    held = []
    specs = lines_of(tried('config', '--get-all', f'remote.{remote}.fetch', strict=True).stdout)
    negatives = [spec[1:] for spec in specs if spec.startswith('^')]
    positives = [spec for spec in specs if not spec.startswith('^')]
    if not positives:
        # git then fetches the remote's HEAD into FETCH_HEAD alone, or with only negatives nothing
        raise Refused(f'{remote} has no fetch refspec, negative ones aside, so no local ref records what it holds')
    names = None
    for spec in positives:
        src, _, dst = spec.removeprefix('+').partition(':')
        # with no destination git writes FETCH_HEAD alone, and it ignores a glob's "funny ref" outside refs/
        if not dst or '*' in dst and not dst.startswith('refs/'):
            raise Refused(f'{remote} has the fetch refspec {spec}, which maps to no local ref, so none records '
                          'what it fetched')
        if '*' in dst:
            # the glob's own folder: a name that is not UTF-8 elsewhere is no reason to refuse
            refs = lines_of(git('for-each-ref', '--format=%(refname)', dst.partition('*')[0].rpartition('/')[0],
                                strict=True))
            held += [ref for ref in refs if (part := starred(dst, ref)) is not None
                     and not excluded(src.replace('*', part, 1), negatives)]
            continue
        # git matches a negative against the remote ref a named source resolves to; an object name matches none
        if negatives and not SHA.fullmatch(src.lower()):
            if names is None:
                found = tried('ls-remote', '--', remote, strict=True)
                if found.returncode:
                    raise Refused(f'cannot list {remote}, so what its refspec {spec} fetched is unknown: '
                                  f'{said(found)}')
                names = {line.partition('\t')[2] for line in lines_of(found.stdout)}
            if excluded(remote_ref(remote, spec, 'HEAD' if src in ('', '@') else src, names), negatives):
                continue
        if not dst.startswith('refs/'):
            dst = ('refs/' if dst.startswith(('heads/', 'tags/', 'remotes/')) else 'refs/heads/') + dst
        if not tried('show-ref', '--verify', '--quiet', dst).returncode:
            held.append(dst)
    return held


def remote_ref(remote, spec, src, names):
    """The remote ref of names that a refspec's named source stands for: the first of git's ref_rev_parse_rules
    spellings, as its find_ref_by_name_abbrev picks."""
    for rule in ('{}', 'refs/{}', 'refs/tags/{}', 'refs/heads/{}', 'refs/remotes/{}', 'refs/remotes/{}/HEAD'):
        if rule.format(src) in names:
            return rule.format(src)
    raise Refused(f'{remote} no longer has the ref its refspec {spec} fetched, so what that fetch wrote is unknown')


def excluded(src, negatives):
    """Whether a negative refspec keeps the remote's ref src, a full name as git compares it, from being fetched."""
    return any(starred(n, src) is not None if '*' in n else n == src for n in negatives)


def starred(pattern, name):
    """What a refspec pattern's one * stands for in name, as git's match_name_with_pattern reads it, or None."""
    prefix, _, suffix = pattern.partition('*')
    if name.startswith(prefix) and name.endswith(suffix) and len(name) >= len(prefix) + len(suffix):
        return name[len(prefix):len(name) - len(suffix)]
    return None


def read_groups(path):
    try:
        spec = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise Refused(f'--groups {path}: {e}') from None
    groups = spec.get('groups') if isinstance(spec, dict) else None
    if (not isinstance(groups, list) or not all(isinstance(spec.get(k), str) and SHA.fullmatch(spec[k])
                                                 for k in ('base', 'head'))
            or not all(isinstance(g, dict) and isinstance(g.get('commits'), list) and g['commits']
                       and all(isinstance(s, str) and SHA.fullmatch(s) for s in g['commits'])
                       and isinstance(g.get('message', ''), str) for g in groups)):
        raise Refused(f'--groups {path}: expected {{"base": SHA, "head": SHA, "groups": [{{"commits": [SHA, ...], '
                      '"message": "..."}]}, full SHAs')
    return spec['base'], spec['head'], groups


def people(message):
    """{who, spacing aside: the line} for each co-author line of message that names a person."""
    lines = {' '.join(line.partition(':')[2].split()): line for line in attribution.co_authors(message)
             if not attribution.credits(line)}
    return {who: line for who, line in lines.items() if who}


def trailers(message):
    """people() of what git reads as message's trailers; --no-divider: a commit message ends at no ---."""
    return people(git('interpret-trailers', '--parse', '--no-divider', input=message))


def checked(message, n, owed, trailed):
    """message, refused when it cannot stand as group n's; owed is what people() says the group's commits credit,
    trailed what trailers() does."""
    try:
        message.encode('utf-8')
    except UnicodeEncodeError as e:
        # JSON's \ud800 escape names a lone surrogate
        raise Refused(f'group {n}: its message is not valid Unicode: {e}') from None
    subject = message.split('\n', 1)[0].strip()
    if not subject:
        raise Refused(f'group {n}: its message has no subject')
    if AUTOSQUASH.match(subject):
        raise Refused(f'group {n}: "{subject}" is an autosquash subject; give the group a message')
    credit = attribution.agent_credit_in(message)
    if credit:
        raise Refused(f'group {n}: its message credits an agent or links a session: {credit}')
    if dropped := [line for who, line in owed.items() if who not in people(message)]:
        raise Refused(f"group {n}: its message drops a person its commits credit: {'; '.join(dropped)}")
    if trailed:
        read = trailers(message)
        if misplaced := [line for who, line in trailed.items() if who not in read]:
            raise Refused(f'group {n}: its message credits a person where git reads no trailer: '
                          f"{'; '.join(misplaced)}; end the message with a paragraph of trailers alone")
    return message


def hooks_folder(tree):
    """The hooks folder a commit at the top of tree runs, spelled as git opens it: --path-format=absolute would drop
    the `..` of file/../hooks, which reaches nothing."""
    return os.path.join(tree, git('rev-parse', '--git-path', 'hooks', cwd=tree, strict=True).removesuffix('\n'))


def hooks_rule():
    """The core.hooksPath every rebuilt commit runs, the relative folder each group's tree must hold as the
    checkout does and what the checkout holds there, else None for both: git's own folder when unset, an absolute
    path as it is."""
    # strict, here and below: with a byte replaced the path names nothing, and git then runs no hook without a word
    found = tried('config', '--null', '--path', '--get', 'core.hooksPath', strict=True)
    if found.returncode == 1:
        # Absolute: .git/hooks names nothing in a worktree, whose .git is a file, nor a per-worktree config's choice.
        own = git('rev-parse', '--path-format=absolute', '--git-path', 'hooks', strict=True).removesuffix('\n')
        return own, None, None
    if found.returncode:
        raise Refused(f'cannot read core.hooksPath: {said(found)}')
    path = found.stdout.split('\0', 1)[0]
    if not path:
        raise Refused('core.hooksPath is set but empty')
    # Root-only on Windows (\\hooks, which Python 3.12 calls absolute) names another folder on each drive.
    rooted = os.name == 'nt' and path[:1] in ('/', '\\') and path[1:2] not in ('/', '\\')
    if os.path.isabs(path) and not rooted:
        return path, None, None
    parts = [part for part in path.replace(os.sep, '/').split('/') if part not in ('', '.')]
    if os.path.splitdrive(path)[0] or path[:1] in ('/', '\\') or '..' in parts or not parts:
        raise Refused(f'core.hooksPath {path} is neither absolute nor a plain folder under the top level')
    rel = '/'.join(parts)
    top = git('rev-parse', '--show-toplevel', strict=True).removesuffix('\n')
    # Exact case: git applies core.ignoreCase to no pathspec, and a case alias is no folder the tree tracks.
    entry = git('--literal-pathspecs', 'ls-tree', '--full-tree', '-z', 'HEAD', '--', rel).rstrip('\0')
    if not entry.startswith('040000 tree ') or entry.split('\t', 1)[1] != rel:
        raise Refused(f'core.hooksPath {path} is no folder HEAD tracks')
    # No exclude option: ignored files are listed too.
    if untracked := [name for name in git('--literal-pathspecs', 'ls-files', '--others', '-z', '--', rel,
                                          cwd=top).split('\0') if name]:
        raise Refused(f"core.hooksPath {path} holds files HEAD does not track: {', '.join(untracked)}")
    if (held := materialized(top, rel)) is None:
        raise Refused(f'core.hooksPath {path} is tracked but missing from the checkout')
    return path, rel, held


def materialized(top, rel):
    """What git finds at rel under top, no link followed: {name: None for a folder, (bytes, whether it runs) for a
    file}, None when rel is missing. A link or special file on the way or under it refuses."""
    here = top
    for part in rel.split('/'):
        here = os.path.join(here, part)
        if linked(here) or os.path.lexists(here) and not os.path.isdir(here):
            raise Refused(f'core.hooksPath {rel} goes through {os.path.relpath(here, top)}, which is no folder')
        if not os.path.lexists(here):
            return None
    found = {}

    def walk(folder, prefix):
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError as e:
            raise Refused(f'cannot read {rel}/{prefix}: {e.strerror or e}') from None
        for e in entries:
            name = f'{prefix}{e.name}'
            if e.is_dir(follow_symlinks=False) and not linked(e.path):
                found[name] = None
                walk(e.path, f'{name}/')
            elif e.is_file(follow_symlinks=False):
                try:
                    data = Path(e.path).read_bytes()
                except OSError as err:
                    raise Refused(f'cannot read {rel}/{name}: {err.strerror or err}') from None
                # git's own test, access(2); Windows runs any hook file
                found[name] = (data, os.name == 'nt' or os.access(e.path, os.X_OK))
            else:
                raise Refused(f'core.hooksPath {rel} holds {name}, a link or special file')
    walk(here, '')
    return found


def same_folder(a, b):
    """One folder, reached through both paths or through neither: realpath also resolves a path that reaches nothing."""
    return (os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
            and os.path.isdir(a) == os.path.isdir(b))


def linked(path):
    """A symlink, or a Windows junction, which is no symlink to Python and is followed as a folder."""
    return os.path.islink(path) or getattr(os.path, 'isjunction', lambda _: False)(path)


def differs(held, there):
    """The first name whose entry differs between two materialized folders, else None."""
    if there is None:
        return 'the folder itself'
    return next((name for name in sorted(held.keys() | there.keys()) if held.get(name, 0) != there.get(name, 0)), None)


def lock_reason(tmp):
    return f'fold-commits {os.path.basename(tmp)}'


def forget(common, tmp):
    """Remove the temporary worktree in tmp and its registration within CLEANUP; the paths that stay."""
    tree, late = os.path.join(tmp, 'fold'), time.monotonic() + CLEANUP
    tried('worktree', 'remove', '--force', '--force', tree, apart=True, timeout=CLEANUP)
    return removed(tmp, tree, registered(common, tree), late - time.monotonic())


def abandoned(common, tmp):
    """forget() for what an earlier run left, unless the worktree at its path is no longer the one it made."""
    tree = os.path.join(tmp, 'fold')
    admin = registered(common, tree)
    if not admin and not os.path.lexists(tmp):
        return []
    try:
        reason = (admin / 'locked').read_text(encoding='utf-8', errors='replace').strip() if admin else None
    except OSError:
        reason = None
    if reason != lock_reason(tmp) and (reason is not None or os.path.lexists(os.path.join(tree, '.git'))):
        print(f'fold.py: {tree} is another worktree now, left alone', file=sys.stderr)
        return []
    return forget(common, tmp)


def recorded(branch):
    """(the git common directory, the file that records the branch's last apply); a hash, as a ref's name can be
    longer than a file's, or differ from another's in case alone."""
    common = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir', strict=True).removesuffix('\n'))
    return common, common / 'fold-commits' / f"{hashlib.sha256(branch.encode('utf-8')).hexdigest()[:16]}.json"


@contextlib.contextmanager
def inheritable(path):
    """path open, its descriptor for the processes started in the block; Busy while one a killed call started has it. A
    process cannot inherit a Windows file lock (LockFileEx), but it can an open handle, and Windows removes no file that
    is open without FILE_SHARE_DELETE, as os.open leaves it. locked() keeps every other call out meanwhile."""
    def take():
        path.unlink(missing_ok=True)
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        fd = windows.retry(take)
    except PermissionError as e:
        if e.winerror == 32:    # ERROR_SHARING_VIOLATION
            raise Busy(str(path)) from None
        raise
    try:
        os.set_inheritable(fd, True)
        yield fd
    finally:
        os.close(fd)
        with contextlib.suppress(OSError):  # the next call removes it
            windows.retry(path.unlink)


@contextlib.contextmanager
def alone(record, branch):
    """The branch held by the lock beside record, on Windows by a second file there too: the system lets go of both once
    this process, however it ends, and the git command a kill of it alone left running have ended."""
    path = record.with_suffix('.lock')
    with contextlib.ExitStack() as held:
        # around taking it alone: an error of the block is the block's
        try:
            fd = held.enter_context(locked(record, timeout=0)).fileno()
            if os.name == 'nt':
                path = record.with_suffix('.running')
                fd = held.enter_context(inheritable(path))
        except Busy:
            raise Refused(f"an apply on {branch}, or a git command a killed one left, is still running: it holds "
                          f"{path}") from None
        except OSError as e:
            raise Refused(f"cannot lock {path}: {e.strerror or e}") from None
        lock.fd = fd
        try:
            yield
        finally:
            lock.fd = None


def save(record, run):
    """run in record, whole and on disk before this returns."""
    try:
        write_record(record, run)
    except OSError as e:
        raise Refused(f'cannot write {record}: {e.strerror or e}') from None


def load(record):
    """The run record holds, or None."""
    try:
        return read_record(record)
    except Unusable as e:
        raise Refused(f'cannot read what the last apply recorded: {e}') from None


def holds(ref):
    return tried('rev-parse', '--verify', '--quiet', ref).stdout.strip() or 'nothing'


def places(branch):
    """The branch's ref and the one that keeps its old tip."""
    return f'refs/heads/{branch}', f'refs/fold/{branch}'


def standing(ref, now, head):
    return f'{ref} holds {now}, ' + ('the old tip' if now == head else f'not the old tip {head}')


def recover(head):
    """What the apply of the groups planned on head did, told from its record and the refs; what it left is removed."""
    branch = current_branch()
    common, record = recorded(branch)
    ref, backup = places(branch)
    with alone(record, branch):
        heed(hold=True)
        run = load(record)
        now, kept = holds(ref), holds(backup)
        if run is None or run['old'] != head:
            raise Refused(f'no apply of groups planned on {head} got as far as rebuilding a commit of {branch}: '
                          f'{standing(ref, now, head)}')
        left = abandoned(common, run['tmp'])
    out = run.get('receipt')
    if out and (now, kept) == (out['new'], head):
        return {**out, 'left': left}
    into = f" into {out['new']}" if out else ''
    refusal = Refused(f"{run.get('error') or f'the apply was cut short{into}'}\nnow {standing(ref, now, head)}, and "
                      f'{backup} holds {kept}')
    refusal.left = left
    raise refusal


@contextlib.contextmanager
def workplace(branch, head):
    """(a new temporary directory, the run its record holds, what writes that again): the record is there before
    anything is made, and says at the end what the run did. Signals are held while the directory is removed."""
    common, record = recorded(branch)
    ref, _ = places(branch)
    with alone(record, branch):
        # another apply may have ended since the survey: its record is all that recover has of it
        if (now := holds(ref)) != head:
            raise Refused(f'{standing(ref, now, head)}: it moved before this apply held it')
        if (earlier := load(record)) and (left := abandoned(common, earlier['tmp'])):
            raise Refused(f"cannot remove what an earlier apply left: {', '.join(left)}")
        try:
            tmp = tempfile.mkdtemp(prefix='fold-')
        except OSError as e:
            raise Refused(f'cannot make a temporary directory: {e}') from None
        run, refusal = {'old': head, 'tmp': tmp}, None
        try:
            save(record, run)
            yield tmp, run, lambda: save(record, run)
        except Refused as e:
            refusal, run['error'] = e, str(e)
            raise
        finally:
            stop.held = True
            left = forget(common, tmp)
            if left:
                print(f"fold.py: could not remove {', '.join(left)}", file=sys.stderr)
            if refusal:
                refusal.left = left
            if 'receipt' in run:
                run['receipt']['left'] = left
            try:
                save(record, run)
            except Refused as e:
                print(f'fold.py: {e}', file=sys.stderr)     # the refs still tell recover what happened
            stop.held = False


def fold(path):
    base, head, groups = read_groups(path)
    found = survey(base)
    if found['head'] != head:
        raise Refused(f"HEAD is {found['head']}, the groups were planned on {head}")
    by = {c['sha']: c for c in found['commits']}
    named = [sha for g in groups for sha in g['commits']]
    missing = [sha for sha in by if sha not in named]
    wrong = sorted({sha for sha in named if sha not in by or named.count(sha) > 1})
    faults = [f"{what} {', '.join(shas)}" for what, shas in (('missing', missing), ('unplanned or repeated', wrong))
              if shas]
    if faults:
        raise Refused(f"the groups must hold each planned commit once: {'; '.join(faults)}")
    messages, credited = [], []
    for n, g in enumerate(groups, 1):
        authors = sorted({by[sha]['author'] for sha in g['commits']})
        if len(authors) > 1:
            raise Refused(f"group {n} mixes authors: {', '.join(authors)}")
        # format: puts no newline after the message, which --cleanup=verbatim would keep
        texts = [metadata('format:%B', sha) for sha in g['commits']]
        # a blank line: a text's first line continues no trailer; one by one: git reads a message's last paragraph alone
        credited.append((people('\n\n'.join(texts)), {who: line for t in texts for who, line in trailers(t).items()}))
        messages.append(checked(g.get('message', texts[0]), n, *credited[-1]))
    if named == list(by) and all(len(g['commits']) == 1 and 'message' not in g for g in groups):
        return {'outcome': 'nothing', 'branch': found['branch'], 'onto': found['onto'], 'old': head, 'new': head}
    old_tree = git('rev-parse', f'{head}^{{tree}}').strip()
    hooks, rel, held = hooks_rule()
    ref, backup = places(found['branch'])
    made, new = [], found['onto']
    with workplace(found['branch'], head) as (tmp, run, save_run):
        tree = os.path.join(tmp, 'fold')
        # worktree add and the picks run before the tree's hooks folder is checked; tmp holds no hook.
        no_hooks = ('-c', f'core.hooksPath={tmp}')
        # Locked till forget: another session's prune could drop the entry while a hook runs in it.
        git(*no_hooks, 'worktree', 'add', '--lock', '--reason', lock_reason(tmp), '--detach', '--quiet', tree,
            found['onto'])
        for n, (g, message, owed) in enumerate(zip(groups, messages, credited), 1):
            for sha in g['commits']:
                picked = tried(*no_hooks, 'cherry-pick', '--no-commit', sha, cwd=tree)
                if picked.returncode:
                    raise Refused(f'group {n}: {sha} does not apply in this order: {said(picked)}')
            if rel and (name := differs(held, materialized(tree, rel))):
                raise Refused(f'group {n}: core.hooksPath {rel} in its rebuilt tree differs from the checkout\'s '
                              f'at {name}')
            try:
                # newline='': text mode writes each \n as \r\n on Windows, which commit.cleanup=verbatim keeps
                Path(tmp, 'message').write_text(message, encoding='utf-8', newline='')
            except OSError as e:
                raise Refused(f'group {n}: cannot write its message: {e}') from None
            first = by[g['commits'][0]]
            # verbatim: a commit.cleanup of strip would drop a kept message's # lines
            cleanup = () if 'message' in g else ('--cleanup=verbatim',)
            # Compared for every group: an earlier group's hook can set core.hooksPath, a pick can repoint a link on it.
            # Not pinned with -c: git hands it to every process a hook starts (GIT_CONFIG_PARAMETERS), so a hook's own
            # git runs in another repository would run these hooks too.
            if not same_folder(there := hooks_folder(tree), os.path.join(tree, rel) if rel else hooks):
                raise Refused(f'group {n}: the temporary worktree would run the hooks in {there}, not {hooks}')
            # commitEncoding: the message file and the author are UTF-8, whatever the config would label them
            committed = tried('-c', 'i18n.commitEncoding=UTF-8', 'commit', '--quiet',
                              *cleanup, '-F', os.path.join(tmp, 'message'), f"--author={first['author']}",
                              f"--date={first['date']}", cwd=tree, apart=True)
            if committed.returncode:
                raise Refused(f'group {n} was not committed (a hook failed, or its commits change nothing '
                              f'together): {said(committed)}')
            # What a hook left, not what was asked: one can rewrite the message, or the commit itself.
            parent = new
            new, parents, author, date, message = metadata('%H%x00%P%x00%an <%ae>%x00%aI%x00%B', 'HEAD',
                                                           cwd=tree).split('\0', 4)
            if parents.split() != [parent]:
                raise Refused(f"group {n}: a hook left {new} on {', '.join(parents.split()) or 'no parent'}, "
                              f"not on {parent}")
            for what, left, kept in (('author', author, first['author']), ('author date', date, first['date'])):
                if left != kept:
                    raise Refused(f'group {n}: a hook left {new} with {what} {left}, not {kept}')
            message = checked(message, f'{n}, as its hooks left it', *owed)
            made.append({'sha': new, 'subject': message.split('\n', 1)[0].strip(), 'from': g['commits']})
        new_tree = git('rev-parse', f'{new}^{{tree}}').strip()
        if new_tree != old_tree:
            raise Refused(f'the folded tip {new} has tree {new_tree}, HEAD has {old_tree}: a hook or the new order '
                          'changed the content')
        again = survey(base, details=False)
        if (any(again[k] != found[k] for k in ('branch', 'head', 'onto'))
                or [c['sha'] for c in again['commits']] != list(by)):
            raise Refused('the branch, or what its remotes hold, changed while folding')
        heed(hold=True)
        run['receipt'] = {'outcome': 'folded', 'branch': found['branch'], 'onto': found['onto'], 'old': head,
                          'new': new, 'backup': backup, 'groups': made, 'left': []}
        save_run()
        # Compare-and-swap on the ref alone, nothing between it and that second plan: identical trees leave the index
        # and the files as they are. One transaction with the backup: most of what stops it stops both.
        swapped = tried('update-ref', '-m', f'fold-commits: {len(named)} commits into {len(groups)}', '--stdin',
                        input=f'update {ref} {new} {head}\nupdate {backup} {head}\n')
        # Read both back: a hook of the ref transaction can fail the command after the refs moved or drop the backup,
        # and git can move the branch and then fail to write the backup.
        now, kept = holds(ref), holds(backup)
        if (now, kept) != (new, head):
            why = said(swapped)
            if now == new != head:
                undone = tried('update-ref', '-m', 'fold-commits: undone, no backup', ref, head, new)
                now = holds(ref)
                if now != head:
                    why += f'\nnot moved back: {said(undone)}'
            raise Refused(f'not folded into {new}: {standing(ref, now, head)}, and {backup} holds {kept}: {why}')
    return run['receipt']


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('plan').add_argument('--base', required=True)
    sub.add_parser('apply').add_argument('--groups', required=True)
    sub.add_parser('recover').add_argument('--head', required=True)
    args = parser.parse_args(argv)
    # Until the line is printed: one signal more must not cost the receipt.
    with contextlib.nullcontext() if args.command == 'plan' else stoppable():
        try:
            held = [name for name in GIT_LOCATION if name in os.environ]
            if held:
                # `worktree add` would check out into a GIT_INDEX_FILE: the caller's index, its staged changes lost
                raise Refused(f"{', '.join(held)} set: run it outside a git hook")
            out = (survey(args.base) if args.command == 'plan' else fold(args.groups) if args.command == 'apply'
                   else recover(args.head))
        except Refused as e:
            print(json.dumps({'outcome': 'refused', 'error': str(e), 'left': list(e.left)}), flush=True)
            return 2
        print(json.dumps(out), flush=True)
        return 0


if __name__ == '__main__':
    sys.exit(main())
