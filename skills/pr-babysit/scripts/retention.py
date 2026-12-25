#!/usr/bin/env python3
"""List the launch states and pr-review ledgers this host keeps, and with --apply delete those nothing needs.

  retention.py --older-than DAYS [--checkout DIR]... [--ledgers] [--apply]

Reads launch_result.py's kept states (its STATES directory) and the pr-review ledgers in the git common dir of each
--checkout, a checkout of a repository whose PRs the records are of. Without --ledgers a ledger is neither listed nor
deleted, but its age still counts for its PR's other records. Prints one line per record listed, `removable`, `stays`
or, under --apply, `removed`: its size, age, PR, path and why. The last stdout line is one JSON object, {"states":
{removable|stays|removed: {files, bytes}}, "ledgers": ...}. Nothing is deleted without --apply, which deletes what its
own listing calls removable, and nothing runs this by itself.

A record is removable only when all of this holds; anything else, a record that does not read included, stays:
- it is a regular file in the form its writer gives it (a state: named by its digest and content, with a pinned PR);
- it holds nothing unanswered: in a state an unpublished candidate, comment debt, handoffs, held findings or people's
  comments waiting; in a ledger an unsettled review, an unpublished answer, a resolve left, an unconfirmed resolve or
  an unconfirmed repair note;
- it and every other record of its PR were last written over DAYS days ago;
- GitHub says the PR is merged or closed, so a launch on it only stops;
- no worktree a launch or an unfinished task on it would run in is left: the state's checkoutDir is gone, and no
  worktree of the --checkout clones naming its repository has the PR's head branch, a branch tracking one of that name
  or pr-review-<N> checked out, or a detached HEAD, which names no task: one keeps every record of its repository. A
  worktree git still registers counts, its directory gone or not, until `git worktree prune`. A record whose
  repository no --checkout names stays, and a clone not given is not looked at.
--apply reads each record again before it goes, a ledger under its lock: one changed since the listing stays.
A ledger's <N>/ directory of prepare's files is not touched.

Exit 0 listed or applied; 2 with {"error": ...} as that line, nothing deleted, for a bad argument or --checkout.
"""
import contextlib
import hashlib
import json
import re
import stat
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import launch_result  # noqa: E402
from facts import Parser, Unusable, attempt, github_repo, locked, report, run  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'pr-review' / 'scripts'))
import ledger  # noqa: E402

DAY = 86400
BATCH = 100                 # PRs one GraphQL query asks for
LOCK_WAIT = 5               # seconds --apply waits for a ledger another process holds
STATE_NAME = re.compile(r'([0-9a-f]{8})-([0-9a-f]{16})\.json')
PR_URL = re.compile(r'https://github\.com/([^/]+/[^/]+)/pull/([1-9][0-9]*)')


class Stays(Exception):
    """Why a record is not removable."""


def read(path):
    """(signature, bytes) of a regular file: the signature changes with any rewrite, one of the same bytes too."""
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise Stays('not a regular file')
        raw = path.read_bytes()
    except OSError as e:
        raise Stays(f'unreadable: {e.strerror}') from None
    return (st.st_ino, st.st_mtime_ns, hashlib.sha256(raw).hexdigest()), raw


def read_state(path, raw):
    """((repository, number), checkoutDir, what is unanswered) of a state launch_result.py kept."""
    name = STATE_NAME.fullmatch(path.name)
    if not name or hashlib.sha256(raw).hexdigest()[:16] != name[2]:
        raise Stays('unclassified: not a copy launch_result.py named by its content')
    try:
        result = json.loads(raw)['result']
        state = result['state']
        url = PR_URL.fullmatch((state['pin'] or {}).get('prUrl') or '')
        if result['stateDigest'] != name[1]:
            raise Stays('unclassified: its state has another digest than its name')
        if not url:
            raise Stays('unclassified: its launch stopped before it pinned a PR')
        owed = [what for what, held in (
            ('an unpublished candidate', state['pending']), ('comment debt', state['debt']),
            ('handoffs', result.get('handoffs')), ('held findings', result.get('held')),
            ("people's comments waiting", result.get('humanWaiting'))) if held]
        return (url[1], int(url[2])), state['config']['checkoutDir'], owed
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise Stays(f'unclassified: no launch state ({type(e).__name__}: {e})') from None


def read_ledger(path, raw):
    """read_state's answer for a pr-review ledger, which names no checkoutDir."""
    repo = path.parent.name.replace('__', '/', 1)
    if not re.fullmatch(r'[1-9][0-9]*', path.stem):
        raise Stays('unclassified: not named by a PR number')
    try:
        owed = ledger.owed(ledger.load(path, repo, int(path.stem)))
    except (Unusable, KeyError, TypeError, AttributeError) as e:
        raise Stays(f'unclassified: {e if isinstance(e, Unusable) else f"no ledger ({type(e).__name__}: {e})"}') from None
    return (repo, int(path.stem)), None, owed


READERS = {'states': read_state, 'ledgers': read_ledger}


def clone(directory):
    """({repository its remotes name}, [(worktree, {its branch's name, its upstream's}, empty when detached)], git
    common dir)."""
    at = ('git', '-C', directory)
    urls = run(*at, 'config', '--get-regexp', r'^remote\..+\.url$', ok=(0, 1))[1]
    repos = {github_repo(line.partition(' ')[2]).lower() for line in urls.splitlines()} - {''}
    if not repos:
        raise Unusable(f'--checkout {directory}: no remote names a github.com repository')
    refs = run(*at, 'for-each-ref', '--format=%(refname) %(upstream:remoteref)', 'refs/heads')[1]
    upstream = dict(line.split(' ', 1) for line in refs.splitlines())
    trees = []
    for entry in run(*at, 'worktree', 'list', '--porcelain')[1].strip().split('\n\n'):
        fields = dict(line.partition(' ')[::2] for line in entry.splitlines())
        if 'bare' not in fields:
            ref = fields.get('branch', '')
            trees.append((fields['worktree'], {r.removeprefix('refs/heads/') for r in (ref, upstream.get(ref)) if r}))
    common = run(*at, 'rev-parse', '--path-format=absolute', '--git-common-dir')[1].strip()
    return repos, trees, Path(common)


def pulls(prs):
    """{(repository, number): {state, headRefName}, or the text of why GitHub did not say}."""
    got, prs = {}, sorted(prs)
    for at in range(0, len(prs), BATCH):
        batch = prs[at:at + BATCH]
        fields = []
        for i, (repo, number) in enumerate(batch):
            owner, name = map(json.dumps, repo.split('/'))
            fields.append(f'p{i}:repository(owner:{owner},name:{name}){{pullRequest(number:{number}){{state headRefName}}}}')
        # one PR GitHub cannot resolve fails the call, its answer still holding the others
        _, out, err = attempt('gh', 'api', 'graphql', '-f', f'query=query{{{" ".join(fields)}}}')
        try:
            data = json.loads(out).get('data') or {}
        except (ValueError, AttributeError):
            data = {}
        for i, pr in enumerate(batch):
            got[pr] = (data.get(f'p{i}') or {}).get('pullRequest') or ' '.join(err.split())[:200] or 'no answer'
    return got


def in_use(rec, pull, clones):
    """Why a launch or an unfinished task may still run on the record's PR, None when nothing shows one."""
    repo, number = rec['pr']
    given = [c for c in clones if repo.lower() in c[0]]
    if not given:
        return f'uncertain: no --checkout of {repo} to look for a worktree of the PR in'
    trees = [tree for _, found, _ in given for tree in found]
    for directory, branches in trees:
        for branch in (pull['headRefName'], f'pr-review-{number}'):
            if branch in branches:
                return f'{branch} is still checked out in {directory}'
    for directory, branches in trees:
        if not branches:
            return f'uncertain: the worktree {directory} is detached, so its task is unknown'
    directory = rec['directory']
    if directory not in (None, '.') and Path(directory).exists():
        return f'its checkout {directory} still exists'
    return None


def judge(records, older_than, clones, unlisted=()):
    """Set each record's `why`: the reason it stays, or None, removable. Of unlisted records only the age counts."""
    newest = {}
    for rec in (*records, *unlisted):
        if rec['pr']:
            key = rec['key'] = (rec['pr'][0].lower(), rec['pr'][1])
            newest[key] = min(rec['age'], newest.get(key, rec['age']))
    for rec in records:
        if rec['why'] is None and newest[rec['key']] <= older_than:
            rec['why'] = (f'not older than {older_than} days' if rec['age'] <= older_than else
                          f'another record of its PR is not older than {older_than} days')
    asked = pulls({rec['key'] for rec in records if rec['why'] is None})
    for rec in records:
        if rec['why'] is None:
            pull = asked[rec['key']]
            state = pull['state'] if isinstance(pull, dict) else None
            rec['why'] = (f'its PR state is unread: {pull}' if state is None else
                          in_use(rec, pull, clones) if state in ('MERGED', 'CLOSED') else f'its PR is {state}')
            rec['state'] = state


def collected(kind, paths, now):
    records = []
    for path in sorted(paths):
        rec = {'kind': kind, 'path': path, 'pr': None, 'directory': None, 'size': 0, 'age': 0, 'why': None}
        records.append(rec)
        try:
            rec['signature'], raw = read(path)
            rec['size'], rec['age'] = len(raw), (now - rec['signature'][1] / 1e9) / DAY
            rec['pr'], rec['directory'], owed = READERS[kind](path, raw)
            if owed:
                rec['why'] = f'holds {", ".join(owed)}'
        except Stays as e:
            rec['why'] = str(e)
    return records


def remove(rec):
    """Delete a removable record unless it changed since it was listed; its `why` says when it stays."""
    try:
        with locked(rec['path'], LOCK_WAIT) if rec['kind'] == 'ledgers' else contextlib.nullcontext():
            if read(rec['path'])[0] != rec['signature']:
                raise Stays('changed since it was listed')
            rec['path'].unlink()
    except (Stays, Unusable, OSError) as e:
        rec['why'] = f'not removed: {e}'


def collect(argv):
    p = Parser(prog='retention.py')
    p.add_argument('--older-than', type=int, required=True, metavar='DAYS')
    p.add_argument('--checkout', action='append', default=[], metavar='DIR')
    p.add_argument('--ledgers', action='store_true')
    p.add_argument('--apply', action='store_true')
    a = p.parse_args(argv)
    if a.older_than < 1:
        p.error('--older-than must be at least 1')
    if a.ledgers and not a.checkout:
        p.error('--ledgers needs --checkout: each names a clone whose ledgers to list')
    clones, now = [clone(d) for d in a.checkout], time.time()
    states = launch_result.STATES
    records = collected('states', states.iterdir() if states.is_dir() else [], now)
    found = {f for _, _, common in clones for f in (common / 'agentrc' / 'pr-review').glob('*/*.json')}
    ledgers = collected('ledgers', found, now)
    if a.ledgers:
        records += ledgers
    judge(records, a.older_than, clones, () if a.ledgers else ledgers)
    totals = {kind: Counter() for kind in ('states', *(['ledgers'] if a.ledgers else []))}
    sizes = {kind: Counter() for kind in totals}
    for rec in records:
        if a.apply and rec['why'] is None:
            remove(rec)
        verdict = 'stays' if rec['why'] else 'removed' if a.apply else 'removable'
        totals[rec['kind']][verdict] += 1
        sizes[rec['kind']][verdict] += rec['size']
        pr = f'{rec["pr"][0]}#{rec["pr"][1]}' if rec['pr'] else '-'
        why = rec['why'] or f'its PR is {rec["state"]}, and no worktree of it was found'
        print(f'{verdict:9} {rec["size"]:>8} B {rec["age"]:>4.0f} d  {pr}  {rec["path"].as_posix()}: {why}')
    return {kind: {v: {'files': n, 'bytes': sizes[kind][v]} for v, n in totals[kind].items()} for kind in totals}


if __name__ == '__main__':
    sys.exit(report(collect, sys.argv[1:]))
