#!/usr/bin/env python3
"""Bring a second dev machine up to this one's setup, one way, over SSH.

    dev_sync.py diff  TARGET [--only ID]...
    dev_sync.py apply TARGET --proceed TOKEN [--only ID]...

TARGET names the private list ${XDG_CONFIG_HOME:-~/.config}/agentrc/dev-machine-sync/TARGET.toml on this machine, and
is the SSH destination unless the list sets `ssh`. Only listed items are read or touched. The target runs its half of
this file from SSH's standard input; nothing is installed there for it.

diff changes nothing on either machine. It prints every item that is not the same, what apply would do, and a token:
the digest of the list and of all it saw (commits, submodules, links, file contents, the apt transaction). apply
computes the diff again with the same --only and refuses another token. --only takes an item's id, or the id of a glob
item for all it expanded to; repeat it.

The list: optional `ssh`, then [[item]] tables with a unique `id` and a `kind`, applied in this order of kinds. Paths
are relative to the home directory, the same on both machines. `needs = [ids]` holds an item back while one it names
is not as here.

  apt      packages: the missing ones are installed from the sources the target has.
  repo     path: a git checkout, or a glob of them. Pinned to this machine's commit, detached, unless
           follow = "remote/branch" fast-forwards that branch to its published tip. Submodules initialized here are
           checked out there too (submodules = false: none). worktree_of = path makes a missing one a worktree of that
           checkout. install = [argv] runs in it through a login shell after an update, until it once succeeded for
           this commit, argv and outputs; outputs = [globs] must exist after it.
  tool     path: a directory or file the target lacks, downloaded there (url, sha256: a tar archive, whose single top
           directory is dropped unless strip = 0) or else copied from here. One that is there is never changed, only
           compared: with the one here, or with what the download left.
  link     path: a symlink, or a glob of them, made as it is here, or to = path.
  arduino  Board URLs, cores and library-manager libraries of ~/.arduino15 and ~/Arduino, at this machine's versions.
  library  path: a Calibre library, replaced as a whole; the old one stays beside it as PATH.old-<time>.
  file     path: a whole file or a glob, which leaves out what a package owns; an absolute path is written through sudo.
           A udev rule waits for the groups it names, and systemd-udevd is restarted after the last one.
  review   path: compared only, for files that mix settings and secrets.
  check    programs: `<program> --version` compared.

Exit 0: all the same, or every change made; 1: something differs, failed or is blocked; 2: usage or a bad list;
3: refused (another token, the wrong machine, no connection), nothing changed.
"""
import argparse
import base64
import collections
import concurrent.futures
import fcntl
import fnmatch
import glob
import hashlib
import json
import os
import platform
import pwd
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
STATE = '.local/state/dev-machine-sync'  # on the target: lock, records, backups, and copies not yet in place
KEPT = 'refs/dev-machine-sync'           # in a checkout there: published commits no other ref holds any more
UDEV = '/etc/udev/rules.d/'
SPARE = 5 << 30                          # bytes left free on the target after a copy
SSH = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=15',
       '-o', 'ServerAliveCountMax=4']
KINDS = {  # kind: (required keys, optional keys), in the order they are applied
    'apt': ({'packages'}, set()),
    'repo': ({'path'}, {'follow', 'submodules', 'worktree_of', 'install', 'outputs'}),
    'tool': ({'path'}, {'url', 'sha256', 'strip'}),
    'link': ({'path'}, {'to'}),
    'arduino': (set(), set()),
    'library': ({'path'}, set()),
    'file': ({'path'}, set()),
    'review': ({'path'}, set()),
    'check': ({'programs'}, set()),
}
TYPES = {'submodules': bool, 'strip': int,  # of the keys that are no string
         **dict.fromkeys(('packages', 'install', 'outputs', 'programs', 'needs'), list)}
# where credentials live: never the path of a file, tool or link item
PRIVATE = ('.ssh', '.gnupg', '.aws', '.docker', '.1password', '.claude', '.claude-*', '.claude.json*', '.codex',
           '.netrc', '.git-credentials', '.password-store', '.config/gh', '.config/op', '.local/share/keyrings',
           '.mozilla', '.config/google-chrome', '.pypirc', '.npmrc')
CREDENTIAL_FILES = {'.env', '.netrc', '.npmrc', '.pypirc', '.git-credentials'}  # reported in a copied tool
SECRET = re.compile(rb'PRIVATE KEY-----|\b\w*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY)\w*["\']?[ \t]*[=:]'
                    rb'[ \t]*["\']?\w', re.I)
KERNEL = re.compile(r'linux-(image|headers|modules|kbuild|base)\b')


class Fail(Exception):
    """One item cannot go on; the message says why. code: the exit code of the command that failed."""
    def __init__(self, why, code=None):
        super().__init__(why)
        self.code = code


class Refuse(Exception):
    """Nothing may be done at all."""


# --- both machines ---------------------------------------------------------------------------------------------------

GIT = ['git', '-c', 'gc.auto=0', '-c', 'maintenance.auto=false']


def run(argv, check=True, env=None, **kw):
    """The finished process; its output captured as text. On failure Fail with its first error line, else its last."""
    p = subprocess.run([str(a) for a in argv], capture_output=True, text=True, errors='replace',
                       stdin=subprocess.DEVNULL, env={**os.environ, 'LC_ALL': 'C.UTF-8', **(env or {})}, **kw)
    if check and p.returncode:
        lines = (p.stderr.strip() or p.stdout.strip() or f'exit {p.returncode}').splitlines()
        why = next((line for line in lines if line.startswith(('error: ', 'fatal: '))), lines[-1])
        shown = ['git', *argv[len(GIT):]] if argv[:len(GIT)] == GIT else argv
        raise Fail(f'{" ".join(map(str, shown[:4]))}: {why}')
    return p


def git(repo, *args, check=True, **kw):
    """git in repo, never prompting, never taking the index lock to refresh it, never leaving a gc behind."""
    env = {'GIT_TERMINAL_PROMPT': '0', 'GIT_OPTIONAL_LOCKS': '0',
           'GIT_SSH_COMMAND': os.environ.get('GIT_SSH_COMMAND', 'ssh -o BatchMode=yes -o ConnectTimeout=15')}
    return run([*GIT, '-C', repo, *args], check=check, env=env, **kw)


def out(repo, *args, check=True):
    return git(repo, *args, check=check).stdout.strip()


def head(repo):
    """The commit checked out, '' before the first."""
    return out(repo, 'rev-parse', '-q', '--verify', 'HEAD', check=False)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def at(path):
    """The path of an item on this machine."""
    return HOME / path  # an absolute path stays itself


def login(argv):
    """argv as a login shell runs it: the PATH of the owner's profile."""
    return ['bash', '-lc', 'exec "$@"', '_', *argv]


def symlinked(path, itself):
    """The first symlink among the directories that lead to path, below the home directory or the root, and with
    itself path too."""
    base = HOME if path.is_relative_to(HOME) else Path('/')
    parts = path.relative_to(base).parts
    here = base
    for part in parts if itself else parts[:-1]:
        here /= part
        if here.is_symlink():
            return str(here)
    return None


def device(path):
    """The filesystem path is or would be on."""
    while not path.exists():
        path = path.parent
    return path.stat().st_dev


def facts():
    release = platform.freedesktop_os_release()
    return {'machine': Path('/etc/machine-id').read_text().strip(), 'user': pwd.getpwuid(os.getuid()).pw_name,
            'home': str(HOME), 'release': f'{release.get("ID")} {release.get("VERSION_ID")}',
            'arch': os.uname().machine, 'free': shutil.disk_usage(HOME).free,
            'udev_pending': (HOME / STATE / 'udev-pending').exists()}


def hash_file(path):
    with open(path, 'rb') as f:
        return hashlib.file_digest(f, 'blake2b').hexdigest()


def tree(path):
    """{relative path: entry} of a file or directory: a link's target, or exec bit, size and hash."""
    files, entries = [], {}
    whole = path.is_dir() and not path.is_symlink()
    base = path if whole else path.parent
    for root, dirs, names in os.walk(path) if whole else [(base, [], [path.name])]:
        dirs[:] = [d for d in dirs if d != '__pycache__' or os.path.islink(os.path.join(root, d))]
        for name in names + [d for d in dirs if os.path.islink(os.path.join(root, d))]:
            p = os.path.join(root, name)
            rel = os.path.relpath(p, base)
            if os.path.islink(p):
                entries[rel] = '-> ' + os.readlink(p)
            else:
                st = os.stat(p)
                entries[rel] = [bool(st.st_mode & 0o100), st.st_size]
                files.append((rel, p))
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        for (rel, _), h in zip(files, pool.map(hash_file, [p for _, p in files])):
            entries[rel].append(h)
    return entries


def tree_size(entries):
    return sum(e[1] for e in entries.values() if isinstance(e, list))


# --- repo ---

def gitlinks(repo):
    """{path: commit} of the submodules in repo's index."""
    if not (repo / '.gitmodules').is_file():
        return {}
    return {line.split('\t', 1)[1]: line.split()[1]
            for line in out(repo, 'ls-files', '-s', '-z').split('\0') if line.startswith('160000 ')}


def loose(repo, commit):
    """Whether repo has commit, but on no branch, tag or remote, nor among the published ones we keep."""
    return bool(out(repo, 'rev-list', '-1', commit, '--not', '--branches', '--tags', '--remotes', f'--glob={KEPT}/*',
                    check=False))


def published(repo):
    """Whether a remote's branch, or one of the published commits we keep, contains HEAD."""
    return bool(head(repo)) and not out(repo, 'rev-list', '-1', 'HEAD', '--not', '--remotes', f'--glob={KEPT}/*')


def survey(repo, prefix='', recorded=False):
    """(changed tracked files, commits only a detached HEAD holds, {submodule: [its HEAD, the recorded one]}), with
    every initialized submodule's. recorded: a published commit records HEAD, so it is nobody's own work, though
    plain git, which fetches a submodule's commit by its id, may leave it on no branch."""
    status = out(repo, 'status', '--porcelain=v2', '-z', '--untracked-files=no', '--ignore-submodules=all')
    changed = [prefix + line.split(' ', 8)[-1] for line in status.split('\0') if line[:2] in ('1 ', '2 ', 'u ')]
    if head(repo):
        staged = out(repo, 'diff-index', '--cached', '--ignore-submodules=none', '-z', 'HEAD').split('\0')
        changed += [prefix + path for modes, path in zip(staged[::2], staged[1::2])
                    if '160000' in modes[:14]]  # :<old mode> <new mode>
    git_dir = Path(repo, out(repo, 'rev-parse', '--git-dir'))
    for mark in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'BISECT_LOG', 'rebase-merge', 'rebase-apply'):
        if (git_dir / mark).exists():
            changed.append(f'{prefix}({mark} in progress)')
    stranded = []
    if not recorded and not out(repo, 'branch', '--show-current') and loose(repo, 'HEAD'):
        stranded.append(prefix or '.')
    subs, links = {}, gitlinks(repo)
    recorded = recorded or bool(links) and published(repo)
    for path, want in links.items():
        sub = repo / path
        if (sub / '.git').exists():
            now = head(sub)
            subs[prefix + path] = [now, want]
            spared = recorded and now == want and prefix + path not in changed  # a staged one is not published yet
            c, s, inner = survey(sub, f'{prefix}{path}/', spared)
            changed += c
            stranded += s
            subs.update(inner)
    return changed, stranded, subs


def in_the_way(changed, stranded):
    """Why an update there could lose work survey found, or None."""
    if changed:
        return (f'{len(changed)} changed tracked files there: {", ".join(changed[:4])}'
                + (', ...' if len(changed) > 4 else ''))
    return f'commits no branch holds there, in {", ".join(stranded)}' if stranded else None


def records():
    try:
        return json.loads((HOME / STATE / 'installed.json').read_text())
    except FileNotFoundError:
        return {}


def outputs_missing(item):
    return [o for o in item.get('outputs', []) if not glob.glob(str(at(o)))]


def probe_repo(item, role):
    repo = at(item['path'])
    if not (repo / '.git').exists():
        return {'exists': False,
                'other': repo.is_symlink() or repo.exists() and (not repo.is_dir() or any(repo.iterdir()))}
    changed, stranded, subs = survey(repo)
    names = out(repo, 'remote').splitlines()
    seen = {'exists': True, 'head': head(repo), 'branch': out(repo, 'branch', '--show-current'),
            'unpushed': len(out(repo, 'rev-list', 'HEAD', '--not', '--remotes', check=False).splitlines()),
            'changed': changed, 'stranded': stranded, 'subs': subs,
            'remotes': {n: out(repo, 'remote', 'get-url', n) for n in names}}
    if role == 'target':
        seen['installed'] = records().get(item['id'])
        seen['missing'] = outputs_missing(item)
        return seen
    refs = out(repo, 'for-each-ref', '--contains', 'HEAD', '--format=%(refname:lstrip=2)', 'refs/remotes').splitlines()
    holders = [n for n in names if any(r.startswith(n + '/') for r in refs)]
    upstream = out(repo, 'config', f'branch.{seen["branch"]}.remote', check=False) if seen['branch'] else ''
    seen['remote'] = next((n for n in (upstream, 'origin', *holders) if n in holders), None)
    if follow := item.get('follow'):
        remote = next((n for n in sorted(names, key=len, reverse=True) if follow.startswith(n + '/')), None)
        if not remote:
            raise Fail(f'follow: {follow} names no remote of this checkout')
        branch = follow[len(remote) + 1:]
        tip = out(repo, 'ls-remote', remote, f'refs/heads/{branch}').split()
        if not tip:
            raise Fail(f'{remote} has no branch {branch}')
        seen.update(remote=remote, follow_branch=branch, tip=tip[0])
    return seen


def slug(url):
    """A remote URL without the spelling: git@host:o/r.git and https://host/o/r are one repository."""
    url = re.sub(r'^\w+://(?:[^/@]*@)?', '', url)
    return re.sub(r'^[^/@:]+@', '', url).replace(':', '/', 1).removesuffix('/').removesuffix('.git').lower()


def remote_for(urls, name, url):
    """The remote of a checkout with these {remote: url} that is url's repository, or None to add it as name."""
    found = next((n for n, u in urls.items() if slug(u) == slug(url)), None)
    if not found and name in urls:
        raise Fail(f'remote {name} is another repository there')  # not its URL, which may hold a credential
    return found


# --- the other kinds ---

def probe_apt(item, role):
    if role == 'main':
        return {}
    have = {}
    for line in run(['dpkg-query', '-W', '-f', '${binary:Package} ${Package} ${db:Status-Status}\n', *item['packages']],
                    check=False).stdout.splitlines():
        full, name, status = line.split()
        if status == 'installed':
            have[full] = have[name] = True
    missing = [p for p in item['packages'] if p not in have]
    seen = {'missing': missing, 'held': run(['apt-mark', 'showhold']).stdout.split(), 'actions': [], 'refused': None}
    if missing:
        p = run(['apt-get', '-s', '-q', 'install', *missing], check=False)
        if p.returncode:
            errors = [line for line in (p.stdout + p.stderr).splitlines() if line.startswith('E: ')]
            seen['refused'] = '; '.join(errors) or f'apt-get -s exited {p.returncode}'
        seen['actions'] = re.findall(r'^((?:Inst|Remv) .*)$', p.stdout, re.M)
    return seen


def probe_tool(item, role):
    path = at(item['path'])
    if not os.path.lexists(path):
        return {'exists': False}
    entries = tree(path)
    seen = {'exists': True, 'digest': digest(entries), 'files': len(entries), 'size': tree_size(entries),
            'dir': path.is_dir() and not path.is_symlink()}
    if role == 'main':
        bases = spellings(item['path'])
        seen['private'] = [rel for rel in entries if any(private(os.path.join(b, rel)) for b in bases)]
        seen['credential_files'] = sorted(rel for rel in entries if os.path.basename(rel) in CREDENTIAL_FILES)
    else:
        seen['installed'] = records().get(item['id'])
    return seen


def probe_link(item, role):
    path = at(item['path'])
    if path.is_symlink():
        return {'link': os.readlink(path)}
    return {'link': None, 'exists': path.exists(), 'dir': path.is_dir(),
            'file': hash_file(path) if path.is_file() else None}


def board_urls(text):
    """board_manager.additional_urls of an arduino-cli.yaml, each entry split at its commas."""
    m = re.search(r'^ *additional_urls:.*\n(?: *- .*\n?)*', text, re.M)
    return list(dict.fromkeys(re.findall(r'\w+://[^\s,"\'\]]+', m[0]))) if m else []


def probe_arduino(item, role):
    """From the disk: arduino-cli's own listing commands may download tools first."""
    data = HOME / '.arduino15'
    config = data / 'arduino-cli.yaml'
    cores = collections.defaultdict(list)
    for d in sorted(data.glob('packages/*/hardware/*/*')):
        if d.is_dir() and not d.name.startswith('.'):  # an IDE's settings lie beside the versions
            cores[f'{d.parts[-4]}:{d.parts[-2]}'].append(d.name)
    libs, names = {}, collections.defaultdict(list)
    for d in sorted((HOME / 'Arduino/libraries').glob('*')):
        props = d / 'library.properties'
        if props.is_file():
            text = dict(re.findall(r'^(name|version)=(.*?)\s*$', props.read_text(errors='replace'), re.M))
            name = text.get('name', d.name)
            names[name].append(d.name)
            if not d.is_symlink() and not (d / '.git').exists():
                libs[name] = text.get('version', '')
    return {'config': config.is_file(), 'urls': board_urls(config.read_text()) if config.is_file() else [],
            'cores': cores, 'libraries': libs, 'names': names}


def users_of_library():
    """The programs of this user that write a Calibre library or copy one."""
    found = set()
    for d in glob.glob('/proc/[0-9]*'):
        try:
            argv = Path(d, 'cmdline').read_bytes().decode(errors='replace').split('\0')
        except OSError:
            continue
        for a in argv[:2 if re.match('python', os.path.basename(argv[0])) else 1]:
            name = os.path.basename(a)
            if re.fullmatch(r'(calibre|calibredb|ebook-edit)(-[a-z]+)?|FreeFileSync(_x86_64)?', name):
                found.add(name)
    return sorted(found)


def live_library(path):
    """Where the library is: beside its place when a swap was cut short between its two renames."""
    if not path.exists():
        olds = sorted(path.parent.glob(glob.escape(path.name) + '.old-*'))
        if olds:
            return olds[-1]
    return path


def probe_library(item, role):
    path = place = at(item['path'])
    if role == 'target':
        path = live_library(path)
    if path.is_symlink():
        raise Fail(f'{path} is a symlink')
    if not (path / 'metadata.db').is_file():
        return {'exists': False, 'other': path.exists()}
    entries = tree(path)
    by_dir = collections.defaultdict(dict)
    for rel, e in entries.items():
        by_dir[os.path.dirname(rel)][os.path.basename(rel)] = e[-1]
    db = sqlite3.connect(f'{path.joinpath("metadata.db").as_uri()}?mode=ro', uri=True)
    try:
        rows = db.execute('SELECT uuid, title, path, last_modified FROM books').fetchall()
    finally:
        db.close()
    return {'exists': True, 'digest': digest(entries), 'size': tree_size(entries), 'busy': users_of_library(),
            'beside': path.name if path != place else None,
            'open': [n for n in entries if n.startswith('metadata.db-')],
            'books': {u: [title, digest([sorted(by_dir[p].items()), str(when)])] for u, title, p, when in rows}}


def probe_file(item, role):
    path = at(item['path'])
    if path.is_symlink():
        return {'exists': True, 'symlink': True}
    if not path.exists():
        return {'exists': False}
    data, st = path.read_bytes(), path.stat()
    seen = {'exists': True, 'digest': hashlib.sha256(data).hexdigest(), 'mode': f'{st.st_mode & 0o7777:o}'}
    if role == 'main':
        rules = re.sub(r'^\s*#.*$', '', data.decode(errors='replace') if str(path).startswith(UDEV) else '', flags=re.M)
        seen.update(secret=bool(SECRET.search(data)), groups=sorted(set(re.findall(r'GROUP:?="([^"$%]+)"', rules))))
    else:
        seen['owner'] = [st.st_uid, st.st_gid]
    return seen


def version(program):
    try:
        p = run(login([program, '--version']), check=False, timeout=20)
    except subprocess.TimeoutExpired:
        return 'no answer'
    if p.returncode in (126, 127):
        return 'not found'
    if p.returncode:
        return f'exit {p.returncode}'
    return ((p.stdout.strip() or p.stderr.strip()).splitlines() or ['no output'])[0][:80]


def probe_check(item, role):
    return {program: version(program) for program in item['programs']}


PROBES = {'apt': probe_apt, 'repo': probe_repo, 'tool': probe_tool, 'link': probe_link, 'arduino': probe_arduino,
          'library': probe_library, 'file': probe_file, 'review': probe_file, 'check': probe_check}


def probe(items, role):
    """{id: what this machine has}, an item that cannot be read as {'error': why}."""
    def one(item):
        try:
            itself = item['kind'] in ('repo', 'library')
            for path in (item[k] for k in ('path', 'worktree_of') if role == 'target' and k in item):
                if link := symlinked(at(path), itself):
                    raise Fail(f'{link} is a symlink on the target')
            if role == 'target' and item['kind'] in ('tool', 'link', 'library') \
                    and device(at(item['path']).parent) != device(HOME / STATE):
                raise Fail('it is on another filesystem there than the home directory, so nothing can be renamed into it')
            return PROBES[item['kind']](item, role)
        except (Fail, OSError, sqlite3.Error) as e:
            return {'error': str(e)}
    items = sorted(items, key=lambda i: i['kind'] not in ('library', 'tool'))  # the slowest start first
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        return dict(zip([i['id'] for i in items], pool.map(one, items)))


# --- the target's changes --------------------------------------------------------------------------------------------

LOCK_FD = None  # inherited by every child: one that outlives a lost connection keeps the lock


def act(argv, cwd=None, env=None):
    """Run a changing command, its output on our stderr, so the owner sees it as it runs."""
    print('+ ' + shlex.join(map(str, argv)), file=sys.stderr, flush=True)
    p = subprocess.run([str(a) for a in argv], cwd=cwd, stdin=subprocess.DEVNULL, stdout=sys.stderr,
                       env={**os.environ, **(env or {})}, pass_fds=(LOCK_FD,))
    if p.returncode:
        raise Fail(f'{shlex.join(map(str, argv))[:120]}: exit {p.returncode}', p.returncode)


def change(repo, *args):
    git(repo, *args, pass_fds=(LOCK_FD,))


def lock():
    global LOCK_FD
    state = HOME / STATE
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    LOCK_FD = os.open(state / 'lock', os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(LOCK_FD, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Fail('an earlier apply still runs on the target; wait for it to end') from None


def staging(path):
    """Where a home-relative path is made ready: in our own directory, so nothing of the owner's is ever there."""
    return f'{STATE}/new/{path}'


def record(name, value):
    done = HOME / STATE / 'installed.json'
    tmp = done.with_suffix('.tmp')
    tmp.write_text(json.dumps({**records(), name: value}, indent=1))
    os.replace(tmp, done)


def backup(path, stamp, sudo=()):
    """A copy of path, owner and mode kept, in the private state directory."""
    dest = HOME / STATE / 'backup' / stamp / str(path).lstrip('/')
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    act([*sudo, 'cp', '-a', '--no-dereference', path, dest])
    return dest


def unchanged(p, look):
    """Fail unless look, the probe of p's kind, still sees what the verdict was made on."""
    if look(p, 'target') != p['have']:
        raise Fail(f'{p["path"]} changed there since diff; run diff and apply again')


def has(repo, commit):
    return git(repo, 'cat-file', '-e', f'{commit}^{{commit}}', check=False).returncode == 0


def keep(repo, commit):
    """Hold this published commit if no ref does, or survey would take it for the target's work."""
    if loose(repo, commit):
        change(repo, 'update-ref', f'{KEPT}/{commit}', commit)


def fetch(repo, remote, commit):
    """Have commit in repo, for HEAD to move to."""
    if head(repo) != commit:
        # the submodule commits survey spares: the fetch may drop the ref that published HEAD, the move drops HEAD
        _, stranded, subs = survey(repo)
        for path, (now, _) in subs.items():
            if f'{path}/' not in stranded:
                keep(repo / path, now)
    # of every worktree, since they share the refs a fetch moves or prunes
    heads = re.findall(r'^HEAD (\w+)\ndetached$', out(repo, 'worktree', 'list', '--porcelain'), re.M)
    held = {h for h in heads if has(repo, h) and not loose(repo, h)}
    for h in held:  # before the fetch, which may take their last ref and then be killed
        change(repo, 'update-ref', f'{KEPT}/{h}', h)
    try:
        if not has(repo, commit):
            change(repo, 'fetch', '--no-recurse-submodules', remote)
        if not has(repo, commit):
            change(repo, 'fetch', '--no-recurse-submodules', remote, commit)
    finally:
        keep(repo, commit)
        for h in held:
            if out(repo, 'for-each-ref', '--count=1', '--contains', h, 'refs/heads', 'refs/tags', 'refs/remotes'):
                change(repo, 'update-ref', '-d', f'{KEPT}/{h}')


def untouched(repo, prefix=''):
    """Fail if there is work in repo an update could lose or an install would build."""
    changed, stranded, _ = survey(repo, prefix)
    if why := in_the_way(changed, stranded):
        raise Fail(why)


def checkout_submodules(repo, paths):
    """Bring the submodules in paths to the commits repo records. git's own `submodule update` would overwrite
    ignored files."""
    for path, want in gitlinks(repo).items():
        if path not in paths:
            continue
        sub = repo / path
        if not (sub / '.git').exists():
            change(repo, 'submodule', 'update', '--init', '--', path)
            keep(sub, want)
        elif head(sub) != want:
            try:
                fetch(sub, 'origin', want)
            except Fail:  # its URL may have moved with the new commit
                change(repo, 'submodule', 'sync', '--', path)
                fetch(sub, 'origin', want)
            untouched(sub, f'{path}/')
            change(sub, 'checkout', '-q', '--no-overwrite-ignore', '--detach', want)
        checkout_submodules(sub, [p[len(path) + 1:] for p in paths if p.startswith(path + '/')])


def still_on(repo, branch):
    """Fail unless repo has branch checked out, or no commit yet."""
    if head(repo) and (on := out(repo, 'branch', '--show-current')) != branch:
        raise Fail(f'it is on {on or "a detached HEAD"} there now, not {branch}')


def do_repo(p):
    repo, want, branch = at(p['path']), p['want'], p['branch']
    fresh = not (repo / '.git').exists()
    if branch and not fresh:
        still_on(repo, branch)
    store = at(p['worktree_of']) if fresh and p['worktree_of'] else repo
    if fresh and store == repo:
        repo.mkdir(parents=True, exist_ok=True)
        change(repo, 'init', '-q')
    urls = {n: out(store, 'remote', 'get-url', n) for n in out(store, 'remote').splitlines()}
    remote = remote_for(urls, p['remote'], p['remotes'][p['remote']])
    for name, url in p['remotes'].items():
        if name not in urls and (fresh or name == p['remote'] and not remote):
            change(store, 'remote', 'add', name, url)
    remote = remote or p['remote']
    fetch(store, remote, want)
    if fresh and store != repo:
        if not branch:
            change(store, 'worktree', 'add', '--detach', repo, want)
        elif out(store, 'for-each-ref', f'refs/heads/{branch}'):
            change(store, 'worktree', 'add', repo, branch)
        else:
            change(store, 'worktree', 'add', '-b', branch, repo, want)
    if branch:
        still_on(repo, branch)  # again: the fetch may have taken minutes
    if not fresh:
        untouched(repo)
    if (now := head(repo)) != want:
        if not branch:
            change(repo, 'checkout', '-q', '--no-overwrite-ignore', '--detach', want)
        elif not now:
            change(repo, 'checkout', '-q', '--no-overwrite-ignore', '-B', branch, want)
        else:
            change(repo, 'merge', '-q', '--ff-only', '--no-overwrite-ignore', want)
    if (now := head(repo)) != want:  # a merge of an ancestor succeeds and moves nothing
        raise Fail(f'it is at {now[:10]} there, which {want[:10]} does not contain; was {branch} rewound?')
    if branch and not out(repo, 'config', f'branch.{branch}.remote', check=False):
        change(repo, 'branch', f'--set-upstream-to={remote}/{branch}', branch)
    checkout_submodules(repo, p['subs'])
    if p['install']:
        if not fresh:
            untouched(repo)  # again: the submodules' fetches may have taken minutes
            if head(repo) != want:
                raise Fail(f'it left {want[:10]} there during the update')
        act(login(p['install']), cwd=repo)
        if gone := outputs_missing(p):
            raise Fail(f'install succeeded but left no {", ".join(gone)}')
        record(p['id'], p['key'])


def do_apt(p):
    act(['sudo', '-n', 'apt-get', 'install', '-y', '--no-remove', '-o', 'Dpkg::Options::=--force-confold',
         *p['packages']], env={'DEBIAN_FRONTEND': 'noninteractive'})


def do_place(p):
    """A finished copy into its place; the digest the record keeps of a download."""
    path, new = at(p['path']), at(staging(p['path']))
    if os.path.lexists(path):
        raise Fail(f'{path} appeared meanwhile')
    if p.get('sha256'):
        record(p['id'], [p['sha256'], digest(tree(new))])
    elif not p['dir'] and new.is_dir() and not new.is_symlink():
        shutil.rmtree(new)  # left by an earlier run; rsync put the file into it, which the digest cannot tell
        raise Fail('a directory was staged in its place, now removed; run diff and apply again')
    elif digest(tree(new)) != p['want']:
        raise Fail('the copy is not what diff saw here; run diff and apply again')
    path.parent.mkdir(parents=True, exist_ok=True)
    os.rename(new, path)


def do_download(p):
    new = at(staging(p['path']))
    archive = Path(f'{new}.download')
    archive.parent.mkdir(parents=True, exist_ok=True)
    curl = ['curl', '-fL', '--retry', '3', '-o', archive, p['url']]
    try:
        act([*curl, '-C', '-'])
    except Fail as e:
        if e.code != 33:  # the server cannot resume what an earlier run left
            raise
        archive.unlink()
        act(curl)
    with open(archive, 'rb') as f:
        got = hashlib.file_digest(f, 'sha256').hexdigest()
    if got != p['sha256']:
        archive.unlink()
        raise Fail(f'{p["url"]} has sha256 {got}, the list says {p["sha256"]}')
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir()
    act(['tar', '-xf', archive, '-C', new, f'--strip-components={p["strip"]}'])
    do_place(p)
    archive.unlink()


def do_link(p):
    path, new = at(p['path']), at(staging(p['path']))
    if not (path.parent / p['to']).exists():
        raise Fail(f'{p["to"]} is not on the target')
    for parent in (path.parent, new.parent):
        parent.mkdir(parents=True, exist_ok=True)
    unchanged(p, probe_link)
    if os.path.lexists(path):
        backup(path, p['stamp'])
    new.unlink(missing_ok=True)
    new.symlink_to(p['to'])
    os.replace(new, path)


def do_arduino(p):
    cli = login(['arduino-cli'])
    if p['urls']:
        if not p['config']:
            act([*cli, 'config', 'init'])
        act([*cli, 'config', 'set', 'board_manager.additional_urls', *p['urls']])
    if p['cores']:
        act([*cli, 'core', 'update-index'])
        act([*cli, 'core', 'install', *p['cores']])
    if p['libraries']:
        act([*cli, 'lib', 'update-index'])
        act([*cli, 'lib', 'install', '--no-deps', *p['libraries']])


def do_file(p):
    path = at(p['path'])
    for group in p['groups']:
        if run(['getent', 'group', group], check=False).returncode:
            raise Fail(f'no group {group} on the target; install the package that makes it first')
    data = base64.b64decode(p['data'])
    sudo = [] if path.is_relative_to(HOME) else ['sudo', '-n']
    staged = HOME / STATE / 'staged'
    staged.write_bytes(data)
    act([*sudo, 'mkdir', '-p', path.parent])
    new = f'{path}.dev-sync-{p["stamp"]}'  # beside it for the rename; udev reads only names ending in .rules
    if os.path.lexists(new):
        raise Fail(f'{new} is in the way')
    unchanged(p, probe_file)
    if str(path).startswith(UDEV):
        (HOME / STATE / 'udev-pending').touch()  # until udevd restarted, whatever stops us
    if path.exists():
        backup(path, p['stamp'], sudo)
        act([*sudo, 'cp', '-a', path, new])
        act([*sudo, 'cp', '--no-preserve=all', staged, new])
    else:
        act([*sudo, 'install', '-m', p['mode'], staged, new])
    act([*sudo, 'mv', '-T', new, path])
    staged.unlink()


def do_udev(p):
    # not a reload: a rule naming a group made after udevd started stays dropped until it restarts
    act(['sudo', '-n', 'systemctl', 'restart', 'systemd-udevd'])
    (HOME / STATE / 'udev-pending').unlink(missing_ok=True)


def do_seed(p):
    """A separate copy of the library to bring up to date, so that only changes cross the network."""
    live, new = live_library(at(p['path'])), at(staging(p['path']))
    new.mkdir(parents=True, exist_ok=True)
    if live.exists():
        act(['rsync', '-a', '--ignore-existing', f'{live}/', f'{new}/'])


def do_swap(p):
    path = at(p['path'])
    new, live = at(staging(p['path'])), live_library(path)
    if digest(tree(new)) != p['want']:
        raise Fail('the new copy is not what the main PC has; run diff and apply again')
    if live.exists():
        if users := users_of_library():
            raise Fail(f'{", ".join(users)} runs on the target')
        if digest(tree(live)) != p['have']:
            raise Fail("the target's library changed since diff")
        if live == path:
            os.rename(path, f'{path}.old-{p["stamp"]}')
    path.parent.mkdir(parents=True, exist_ok=True)
    os.rename(new, path)


def serve():
    """The target's side of one request; its answer is one JSON line on stdout."""
    request = json.load(sys.stdin)
    try:
        if request['do'] == 'probe':
            answer = {'facts': facts(), 'items': probe(request['items'], 'target')}
        else:
            lock()
            answer = {'done': DO[request['do']](request)}
    except (Fail, OSError) as e:
        answer = {'fail': str(e)}
    print(json.dumps(answer))


DO = {'repo': do_repo, 'apt': do_apt, 'download': do_download, 'place': do_place, 'link': do_link,
      'arduino': do_arduino, 'file': do_file, 'udev': do_udev, 'seed': do_seed, 'swap': do_swap}


# --- this machine: the list, the verdicts, the run -------------------------------------------------------------------

def load(target):
    """(ssh destination, items) of the target's list, or SystemExit 2."""
    import tomllib
    config = Path(os.environ.get('XDG_CONFIG_HOME') or HOME / '.config')
    path = config / 'agentrc/dev-machine-sync' / f'{target}.toml'

    def bad(why):
        print(f'{path}: {why}', file=sys.stderr)
        raise SystemExit(2)
    if '/' in target or target.startswith(('-', '.')):
        bad('not a target name')
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        bad(getattr(e, 'strerror', None) or e)
    host, items = data.pop('ssh', target), data.pop('item', [])
    if data:
        bad(f'unknown {", ".join(data)}')
    if not items:
        bad('no [[item]]')
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        bad('item is a list of tables, each under [[item]]')
    if not isinstance(host, str) or host.startswith('-'):
        bad('bad ssh')
    ids = set()
    for item in items:
        name, kind = item.get('id'), item.get('kind')
        if not isinstance(name, str) or not re.fullmatch(r'[\w.+-]+', name) or name in ids:
            bad(f'an item needs a unique id of letters, digits and . _ + -, not {name!r}')
        ids.add(name)
        if not isinstance(kind, str) or kind not in KINDS:
            bad(f'{name}: kind is one of {", ".join(KINDS)}')
        need, may = KINDS[kind]
        if wrong := set(item) - need - may - {'id', 'kind', 'needs'} or need - set(item):
            bad(f'{name}: missing or unknown {", ".join(sorted(wrong))}')
        for key, value in item.items():
            kind_of = TYPES.get(key, str)
            strings = type(value) is list and value and all(type(v) is str and v for v in value)
            if not (strings if kind_of is list else type(value) is kind_of):
                bad(f'{name}: {key} is a {"list of strings" if kind_of is list else kind_of.__name__}')
        for p in [item[k] for k in ('path', 'worktree_of') if k in item]:
            if '..' in Path(p).parts or p.startswith(('~', '//')) or os.path.normpath(p) != p or p == '.':
                bad(f'{name}: {p}: a plain path, relative to the home directory')
            if p.startswith('/') and kind != 'file':
                bad(f'{name}: only a file item takes an absolute path')
        if kind == 'tool' and ('url' in item) != ('sha256' in item):
            bad(f'{name}: url and sha256 go together')
        if re.match(r'(\w+:/+)?[^/]*@', item.get('url', '')):
            bad(f'{name}: its url holds a credential')
        if any(not re.fullmatch(r'[\w.+-]+', p) or p.startswith('-') for p in item.get('programs', [])):
            bad(f'{name}: a program is a bare name')
        if any(not re.fullmatch(r'[a-z0-9][a-z0-9.+:-]*', p) or p.endswith(('-', '+')) and p != 'g++'
               for p in item.get('packages', [])):
            bad(f'{name}: not a package name')
    order = list(KINDS)
    items.sort(key=lambda i: order.index(i['kind']))
    before = set()
    for item in items:
        if wrong := set(item.get('needs', [])) - before:
            bad(f'{item["id"]}: needs {", ".join(sorted(wrong))}, which is not applied before it')
        before.add(item['id'])
    return host, items


def spellings(path):
    """path as written and with its symlinked parents resolved, each relative to the home directory if below it."""
    path = at(path)
    real = Path(os.path.realpath(path.parent), path.name)
    return [str(p.relative_to(home) if p.is_relative_to(home) else p)
            for p, home in ((path, HOME), (real, os.path.realpath(HOME)))]


def private(path):
    parts = Path(path).parts
    return any(fnmatch.fnmatch('/'.join(parts[:p.count('/') + 1]), p) for p in PRIVATE)


def expand(items):
    """The items with each glob path replaced by one item, `<id>:<path>`, per match on this machine; `of` is the id
    in the list."""
    result = []
    for item in items:
        item['of'] = item['id']
        path = item.get('path', '')
        if not re.search(r'[*?\[]', path):
            result.append(item)
            continue
        matches = [Path(m) for m in sorted(glob.glob(str(at(path))))]
        if item['kind'] == 'repo':
            matches = [m for m in matches if (m / '.git').exists() and not m.is_symlink()]
        elif item['kind'] == 'link':
            matches = [m for m in matches if m.is_symlink()]
        elif item['kind'] in ('file', 'review'):
            matches = [m for m in matches if m.is_file() and not m.is_symlink()]
            owned = run(['dpkg', '-S', *matches], check=False).stdout.splitlines() if matches else []
            matches = [m for m in matches if not any(line.endswith(f': {m}') for line in owned)]
        if not matches:
            raise Refuse(f'{item["id"]}: nothing here matches {path}')
        for m in matches:
            rel = str(m.relative_to(HOME) if m.is_relative_to(HOME) else m)
            result.append({**item, 'id': f'{item["id"]}:{rel}', 'path': rel})
    paths = {}
    for item in result:
        if 'path' not in item:
            continue
        item['path'], real = spellings(item['path'])
        if item['kind'] in ('file', 'tool', 'link', 'library') and (private(item['path']) or private(real)):
            raise Refuse(f'{item["id"]}: {item["path"]} holds credentials; the owner logs in on the target instead')
        for other, kind in paths.items():
            a, b = Path(item['path']), Path(other)
            if a == b or (a.is_relative_to(b) or b.is_relative_to(a)) and {'tool', 'library'} & {item['kind'], kind}:
                raise Refuse(f'{item["id"]}: {a} overlaps {b} of another item')
        paths[item['path']] = item['kind']
    return result


def verdict(state, *notes, partial=False, room=0, **request):
    """partial: apply leaves a part of the item as it is. room: bytes it needs on the target."""
    return {'state': state, 'notes': [n for n in notes if n], 'partial': partial, 'room': room,
            'request': request or None}


def judge_apt(item, m, t):
    if not t['missing']:
        return verdict('same')
    changes = [a.split()[1] for a in t['actions']]
    kernel = [n for n in changes if KERNEL.match(n)]
    removed = [a.split()[1] for a in t['actions'] if a.startswith('Remv')]
    held = sorted(set(changes) & set(t['held']))
    upgraded = [a.split()[1] for a in t['actions'] if re.match(r'Inst \S+ \[', a)]
    for names, why in ((kernel, 'changes kernel packages'), (removed, 'removes'), (held, 'changes held')):
        if names:
            return verdict('blocked', f'installing {" ".join(t["missing"])} {why}: {" ".join(names)}')
    if t['refused']:
        return verdict('blocked', t['refused'])
    return verdict('change', f'install {" ".join(t["missing"])} ({len(changes)} packages in all)',
                   upgraded and f'upgrades {" ".join(upgraded)}', do='apt', packages=t['missing'])


def judge_repo(item, m, t):
    if not m['exists']:
        return verdict('blocked', 'no git checkout here')
    if any(re.match(r'https?://[^/]*@', u) for u in m['remotes'].values()):
        return verdict('blocked', 'a remote URL here holds a credential')
    follow = item.get('follow')
    left = [f'{len(m["changed"])} changed files' if m['changed'] else '',
            f'{m["unpushed"]} unpushed commits' if m['unpushed'] else '']
    left = f'stays here: {", ".join(filter(None, left))}' if any(left) else ''
    if not follow and not m['remote']:
        return verdict('blocked', f'{m["unpushed"]} unpushed commits here; name a published branch with follow')
    want = m['tip'] if follow else m['head']
    subs = sorted(m['subs']) if item.get('submodules', True) else []
    key = digest([want, subs, item.get('install'), item.get('outputs')])
    request = {'do': 'repo', 'id': item['id'], 'path': item['path'], 'want': want, 'remote': m['remote'],
               'remotes': m['remotes'], 'branch': m.get('follow_branch'), 'worktree_of': item.get('worktree_of'),
               'subs': subs, 'install': item.get('install'), 'outputs': item.get('outputs', []), 'key': key}
    what = f'{m["remote"]}/{m["follow_branch"]} {want[:10]}' if follow else want[:10]
    install = f'then run {shlex.join(item["install"])}' if item.get('install') else ''
    if not t['exists']:
        if t['other']:
            return verdict('blocked', 'something that is no git checkout is there')
        how = f'clone {m["remotes"][m["remote"]]}'
        if item.get('worktree_of'):
            how = f'add a worktree of {item["worktree_of"]}'
        return verdict('change', f'{how} at {what}', install, left, **request)
    if why := in_the_way(t['changed'], t['stranded']):
        return verdict('blocked', why)
    if follow and t['head']:
        if t['branch'] != m['follow_branch']:
            return verdict('blocked', f'it is on {t["branch"] or "a detached HEAD"} there, not {m["follow_branch"]}')
        if t['unpushed'] and t['head'] != want:
            return verdict('blocked', f'{t["unpushed"]} unpushed commits there')
    try:
        known = remote_for(t['remotes'], m['remote'], m['remotes'][m['remote']])
    except Fail as e:
        return verdict('blocked', str(e))
    adds = '' if known else f'adds the remote {m["remote"]}'
    stale = [s for s in subs if s not in t['subs'] or t['subs'][s][0] != t['subs'][s][1]]
    if t['head'] != want:
        return verdict('change', f'{t["head"][:10] or "unfinished clone"} -> {what}', adds, install, left, **request)
    if stale:
        return verdict('change', f'check out submodules {", ".join(stale)}', install, left, **request)
    if item.get('install') and (t['installed'] != key or t['missing']):
        return verdict('change', f'run {shlex.join(item["install"])}', left, **request)
    return verdict('same', left)


def judge_tool(item, m, t):
    if m['exists'] and m['private']:
        return verdict('blocked', f'it holds credentials: {m["private"][0]}')
    if t['exists']:
        if m['exists'] and m['digest'] == t['digest'] or t['installed'] == [item.get('sha256'), t['digest']]:
            return verdict('same')
        return verdict('differs', f'{t["files"]} files there, {m["files"]} here; left as it is' if m['exists'] else
                       'not what this downloaded; left as it is')
    if 'url' in item:
        return verdict('change', f'download {item["url"]}', do='download', id=item['id'], path=item['path'],
                       url=item['url'], sha256=item['sha256'], strip=item.get('strip', 1))
    if not m['exists']:
        return verdict('blocked', 'not here, and no url')
    names = m['credential_files']
    return verdict('change', f'copy {m["size"] / 1e9:.1f} GB',
                   names and f'copies what may be credential files: {", ".join(names)}',
                   room=m['size'], do='copy', path=item['path'], dir=m['dir'], want=m['digest'])


def judge_link(item, m, t):
    to = str(at(item['to'])) if 'to' in item else m['link']
    if not to:
        return verdict('blocked', 'no symlink here')
    if t['link'] == to:
        return verdict('same')
    if t.get('dir'):
        return verdict('blocked', 'a real directory is there')
    old = f'{t["link"]} -> ' if t['link'] else 'replaces a file: ' if t['exists'] else ''
    return verdict('change', f'{old}{to}', do='link', path=item['path'], to=to, have=t)


def judge_arduino(item, m, t):
    if several := [c for c, v in m['cores'].items() if len(v) > 1]:
        return verdict('blocked', f'more than one version here of {", ".join(several)}')
    urls = [u for u in m['urls'] if u not in t['urls']]
    cores = {c: v[0] for c, v in sorted(m['cores'].items()) if v[0] not in t['cores'].get(c, [])}
    libraries, left = [], []
    for name, wanted in sorted(m['libraries'].items()):
        if name in t['names'] and name not in t['libraries']:
            left.append(f'{name} is a git checkout or link there, left')
        elif t['libraries'].get(name) != wanted:
            libraries.append(f'{name}@{wanted}' if wanted else name)
    left += [f'{name} is there more than once: {", ".join(d)}' for name, d in sorted(t['names'].items()) if len(d) > 1]
    left += [f'{c} has several versions there: {", ".join(t["cores"][c])}' for c in sorted(m['cores'])
             if len(t['cores'].get(c, [])) > 1]
    if not (urls or cores or libraries):
        return verdict('differs', *left) if left else verdict('same')
    install = [f'{c}@{v}' for c, v in cores.items()]
    olds = [f'{c} {" ".join(t["cores"][c])}' for c in cores if c in t['cores']]
    return verdict('change', urls and f'add {len(urls)} board URLs', install and f'install cores {" ".join(install)}',
                   olds and f'replacing {", ".join(olds)}', libraries and f'install libraries {", ".join(libraries)}',
                   *left, partial=bool(left), do='arduino', config=t['config'], urls=t['urls'] + urls if urls else [],
                   cores=install, libraries=libraries)


def judge_library(item, m, t):
    if not m['exists']:
        return verdict('blocked', 'no Calibre library here')
    if t.get('other'):
        return verdict('blocked', 'something that is no Calibre library is there')
    beside = t.get('beside')
    if t['exists'] and t['digest'] == m['digest'] and not beside:
        return verdict('same')
    mine, theirs = m['books'], t.get('books', {})
    notes = [f'{len(mine)} books here, {len(theirs)} there, {len(mine.keys() - theirs.keys())} new']
    if beside:
        notes.append(f'not in its place there, put back starting from {beside}, which stays')
    notes += [f'only there, goes to the old copy: {theirs[u][0]}' for u in sorted(theirs.keys() - mine.keys())]
    notes += [f'differs, the one here wins: {mine[u][0]}' for u in sorted(mine.keys() & theirs.keys())
              if mine[u][1] != theirs[u][1]]
    for where, side in (('here', m), ('there', t)):
        if side.get('busy') or side.get('open'):
            return verdict('blocked', f'close {", ".join(side["busy"] + side["open"])} {where} first', *notes)
    return verdict('change', *notes, room=m['size'], do='library', path=item['path'], want=m['digest'],
                   have=t.get('digest'))


def judge_file(item, m, t):
    if not m['exists'] or m.get('symlink'):
        return verdict('blocked', 'no regular file here')
    if t.get('symlink'):
        return verdict('blocked', 'a symlink is there')
    if t['exists'] and t['digest'] == m['digest']:
        return verdict('same')
    if m['secret']:
        return verdict('blocked', 'it seems to hold a secret; make it a review item')
    return verdict('change', 'replace it, with a backup' if t['exists'] else 'new', do='file', path=item['path'],
                   groups=m['groups'], digest=m['digest'], mode=m['mode'], have=t)


def judge_review(item, m, t):
    if (m['exists'], m.get('digest')) == (t['exists'], t.get('digest')):
        return verdict('same')
    return verdict('differs', 'missing there' if not t['exists'] else 'missing here' if not m['exists'] else
                   'edit it by hand')


def judge_check(item, m, t):
    notes = [f'{p}: {t[p]} there, {m[p]} here' for p in item['programs'] if m[p] != t[p]]
    return verdict('differs', *notes) if notes else verdict('same')


JUDGES = {'apt': judge_apt, 'repo': judge_repo, 'tool': judge_tool, 'link': judge_link, 'arduino': judge_arduino,
          'library': judge_library, 'file': judge_file, 'review': judge_review, 'check': judge_check}


def judge(item, m, t):
    for where, side in (('here', m), ('there', t)):
        if 'error' in side:
            return verdict('blocked', f'{where}: {side["error"]}')
    return JUDGES[item['kind']](item, m, t)


def mismatch(mine, theirs):
    """Why the two machines cannot be synced, or None."""
    if mine['machine'] == theirs['machine']:
        return 'the target is this machine'
    for key in ('user', 'home', 'release', 'arch'):
        if mine[key] != theirs[key]:
            return f'{key} differs: {mine[key]} here, {theirs[key]} there'
    return None


BOOT = 'import sys;n=int(sys.stdin.buffer.readline());s=sys.stdin.buffer.read(n);' \
       'exec(compile(s,"dev_sync.py","exec"),{"__name__":"dev_sync_target"})'


class Target:
    def __init__(self, host):
        self.host = host
        self.source = Path(__file__).read_bytes() + b'\nserve()\n'

    def ask(self, do, **request):
        """The target's answer to one request. Fail when it reports one; Refuse when no answer came back."""
        body = b'%d\n%s%s' % (len(self.source), self.source, json.dumps({'do': do, **request}).encode())
        p = subprocess.run([*SSH, self.host, f'python3 -c {shlex.quote(BOOT)}'], input=body, stdout=subprocess.PIPE)
        try:
            answer = json.loads(p.stdout.splitlines()[-1])
        except (IndexError, ValueError):
            raise Refuse(f'no answer from {self.host} (ssh exit {p.returncode}); what it was doing may still run '
                         f'there: `ssh {self.host} flock -n {STATE}/lock true` exits 1 while it does. Then run diff '
                         'again') from None
        if 'fail' in answer:
            raise Fail(answer['fail'])
        return answer

    def rsync(self, source, dest, *options):
        """rsync to a path under the target's home, holding its lock; what is only there is deleted."""
        locked = f'mkdir -p -m 700 {STATE} && flock -n {STATE}/lock rsync'
        # --partial-dir shields partials from deletion; the risk rule lifts that, after the transfer resumed from them
        argv = ['rsync', '-a', '--checksum', '--partial-dir=.rsync-partial', '--delete-after',
                '--filter=risk .rsync-partial/', '-e', shlex.join(SSH), '--rsync-path', locked, *options, source,
                f'{self.host}:{dest}']
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True, errors='replace')
        if p.returncode:
            raise Fail(f'rsync exit {p.returncode}; run diff and apply again to resume')
        return p.stdout


def compare(target, items):
    """[(item, verdict)] and the token."""
    theirs = target.ask('probe', items=[])['facts']
    if why := mismatch(facts(), theirs):  # before anything slow
        raise Refuse(why)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        there = pool.submit(target.ask, 'probe', items=items)
        here = probe(items, 'main')
        there = there.result()['items']
    rows = [(i, judge(i, here[i['id']], there[i['id']])) for i in items]
    room = sum(row['room'] for _, row in rows)
    unmet = set()
    for n, (item, row) in enumerate(rows):
        if row['room'] and room + SPARE > theirs['free']:
            row = verdict('blocked', f'{theirs["free"] / 1e9:.0f} GB free there, all the copies need '
                          f'{(room + SPARE) / 1e9:.0f}', *row['notes'])
        needs = item.get('needs', [])
        if waits := [i for i in needs if i in unmet]:
            if row['state'] == 'change':
                row = verdict('blocked', f'needs {", ".join(waits)}', *row['notes'])
        elif absent := [i for i in needs if i not in {i['of'] for i in items}]:
            row['notes'].append(f'needs {", ".join(absent)}, not looked at in this run')
        if row['partial'] or row['state'] in ('blocked', 'differs'):
            unmet.add(item['of'])
        rows[n] = item, row
    if theirs['udev_pending']:
        rows.append(({'id': 'udevd', 'of': 'udevd', 'kind': 'file'},
                     verdict('change', 'restart systemd-udevd, which an earlier apply did not', do='udev')))
    who = {k: v for k, v in theirs.items() if k != 'free'}
    return rows, digest([target.host, who, items, here, there, [row for _, row in rows]])[:16]


def show(rows):
    for item, row in rows:
        if row['notes']:
            print(f'{row["state"]:8} {item["kind"]:8} {item["id"]}: ' + '\n                  '.join(row['notes']))
    counts = collections.Counter(row['state'] for _, row in rows)
    print(', '.join(f'{n} {state}' for state, n in sorted(counts.items())))


def copy(target, r):
    """A tool from this machine: made ready in the target's own staging, checked by content, then put into place."""
    slash = '/' if r['dir'] else ''
    target.rsync(f'{at(r["path"])}{slash}', staging(r['path']) + slash, '--mkpath',
                 '--filter=hide __pycache__/')  # what tree() skips; an exclude would keep one already in staging
    target.ask('place', path=r['path'], dir=r['dir'], want=r['want'])


def library(target, r, stamp):
    path = r['path']
    target.ask('seed', path=path)
    target.rsync(f'{at(path)}/', f'{staging(path)}/')
    again = probe_library({'path': path}, 'main')
    if again.get('digest') != r['want'] or again['busy'] or again['open']:
        raise Fail('the library here changed or was opened during the copy; run diff and apply again')
    target.ask('swap', path=path, want=r['want'], have=r['have'], stamp=stamp)


def perform(target, item, r, stamp):
    if r['do'] == 'copy':
        copy(target, r)
    elif r['do'] == 'library':
        library(target, r, stamp)
    elif r['do'] == 'file':
        path = at(r['path'])
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != r['digest']:
            raise Fail('it changed here since diff')
        target.ask(**r, stamp=stamp, data=base64.b64encode(data).decode())
    else:
        target.ask(**r, stamp=stamp)


def apply(target, rows):
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    bad = set()  # ids in the list of what is not as here
    udev = [item['id'] for item, row in rows if row['state'] == 'change' and item['kind'] == 'file'
            and (row['request']['do'] == 'udev' or item['path'].startswith(UDEV))]
    for item, row in rows:
        name = item['id']
        if row['state'] in ('blocked', 'differs'):
            print(f'left     {name}: {row["notes"][0]}')
            bad.add(item['of'])
        if row['state'] != 'change' or row['request']['do'] == 'udev':
            continue
        try:
            if waits := [n for n in item.get('needs', []) if n in bad]:
                raise Fail(f'needs {", ".join(waits)}, which did not succeed')
            perform(target, item, row['request'], stamp)
        except Fail as e:
            bad.add(item['of'])
            print(f'failed   {name}: {e}', flush=True)
            continue
        if row['partial']:
            bad.add(item['of'])
        print(f'{"partly" if row["partial"] else "done":8} {name}', flush=True)
    if udev:
        try:
            target.ask('udev')
            print('done     systemd-udevd restarted; replug a device for a new rule')
        except Fail as e:
            bad.add('udevd')
            print(f'failed   systemd-udevd was not restarted, so the new rules are not in force: {e}')
    return 1 if bad else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('diff', 'apply'):
        p = commands.add_parser(name)
        p.add_argument('target')
        p.add_argument('--only', action='append', metavar='ID')
        if name == 'apply':
            p.add_argument('--proceed', required=True, metavar='TOKEN')
    args = parser.parse_args(argv)
    host, items = load(args.target)
    if args.only:
        if unknown := {o for o in args.only if o.split(':')[0] not in {i['id'] for i in items}}:
            parser.error(f'no item {", ".join(sorted(unknown))}')
    target = Target(host)
    try:
        items = expand(items)
        if args.only:
            items = [i for i in items if {i['id'], i['id'].split(':')[0]} & set(args.only)]
            if not items:
                raise Refuse('--only matches nothing here')
        rows, token = compare(target, items)
        if args.command == 'diff':
            show(rows)
            if any(r['state'] == 'change' for _, r in rows):
                print(f'token {token}')
            return 0 if all(r['state'] == 'same' for _, r in rows) else 1
        if token != args.proceed:
            show(rows)
            raise Refuse(f'the token is now {token}: something changed since that diff, read this one')
        return apply(target, rows)
    except (Refuse, Fail) as e:
        print(f'refused: {e}', file=sys.stderr)
        return 3


if __name__ == '__main__':
    sys.exit(main())
