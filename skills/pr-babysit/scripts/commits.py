#!/usr/bin/env python3
"""Commit by path, and read back what commits hold, for pr-babysit to audit before it publishes.

  commits.py commit [--evidence FILE] [--env NAME=VALUE ...] [--receipt FILE --request R] PATH...
    commit exactly PATH, with the message on stdin
  commits.py receipt FILE --request R --parent P PATH...  read back what a `commit --receipt FILE` printed
  commits.py head --parent P PATH...  audit the commit at HEAD, made on P from PATH
  commits.py chain FROM TO --published P --base B --tip T  audit FROM..TO for adoption (full SHAs), P the PR's head,
    B the base head GitHub recorded for it, T its base branch's live tip
  commits.py cited HEAD SHA...  whether a rewritten PR head still holds each commit our fix notes cite

`commit` stages PATH and runs `git commit --only`, so nothing staged beside
it is taken, each PATH as `:(literal)PATH` and the hooks' environment without
PATHSPEC_ENV, as hooks.py runs them; it prints {committed, detail}: committed false, with git's last
lines, when git made no commit (a hook that fails or modifies a file stops it),
when `git add` fails, or before staging anything when the message is blank,
when a PATH is neither in the tree nor tracked (all of it stays uncommitted,
never the rest alone; a deleted tracked PATH is committed as a deletion), or
when the evidence is refused. --evidence adds to the SKIP the commit's hooks see
the ids of the hooks that FILE, which `hooks.py --evidence` (or its --job) wrote,
shows passed on this very content or excused as failing on HEAD, once hooks.py's
covered() finds HEAD, PATH, the content, the hook configuration, pre-commit and
the hook environment as they were; any difference refuses the evidence, naming
it, and nothing is committed. Every other hook runs, a commit-msg stage one included. --env adds NAME=VALUE to the
environment of the commit and its hooks, as the same option gave it to hooks.py
(given_env()). detail
is bounded to DETAIL_MAX characters, terminal escapes and control characters
dropped, so a relay can copy it. With --receipt, FILE must not exist yet; the
line, with R, the parent P (HEAD before) and PATH, is saved there for a caller
whose copy of it was lost, and `receipt` prints it again as {request, parent,
scope, committed, detail, sha} (sha HEAD after, "" without a commit), refusing
a receipt that is absent or for another R, P or PATH. It never commits.

Per commit: sha, parents (every parent), paths (`git diff-tree --no-renames
-r -z`, one string per filename, unquoted; for a merge `-c`, the paths whose
entry differs from both parents, so what the base alone changed is not its)
and message (`%B`).
A link of a chain, or the head commit, is refused when it is a root, does not
sit on the commit before it, touches no path (unless the link is at or before P,
which the PR already has), or has a message line crediting an agent, model, tool
or session or linking a session (facts.attribution_in).
A chain link may be a merge of a commit B or T holds, a merge from the base
branch, which may touch no path; any other merge, and a merge at the head, is
refused.
`chain` follows first parents only, so the base's own commits are no links. It
reports from, to, published, base and tip as given, commits (the SHAs of
FROM..TO, oldest first), paths (each path any of them touches, once),
unpublished (each path the commits after P touch, once; all of them when P is
not a chain commit), mergeOnly (each unpublished path only merge links touch),
changes ({sha, paths} per commit after P, oldest first, so a protected path is
covered commit by commit) and refusal, "" or why the chain cannot be adopted: empty,
not ending at TO, or a link refused.
`head` resolves HEAD once and reads everything from that SHA; HEAD moving while
it reads is an error. It reports parent and scope (PATH) as given, sha, entries
(`git ls-tree -z <sha> -- PATH` lines) and refusal, "" or why the commit cannot
be published: HEAD still at P, the link refused, a path outside PATH, a change
to PATH left uncommitted (`git status --porcelain -z --untracked-files=all -- PATH`), or a blank
message. PATH is never read as an option or as pathspec magic.

`cited` (full SHAs) reports head as given and cited, one {sha, reachable, replacement} per SHA in order:
reachable true when HEAD holds it, null when the checkout lacks the commit, else false, with replacement
the one commit between the fork point and HEAD carrying the same patch (`git patch-id --stable`), null
when none or several do, or the histories share no fork point.

stdout ends with one JSON line: `commit` prints {committed, detail}, `head` {parent, scope, sha, entries,
refusal}, `chain` {from, to, published, base, tip, commits, paths, unpublished,
mergeOnly, changes, refusal}, `cited` {head, cited}, each line but an error one with its `seal` (facts.sealed). Exit 0
with that line; exit 2 with {"error": ...} when git cannot answer or the
arguments are wrong, or when no base in the checkout holds a merge link's
second parent while B or T is not in the checkout.
"""

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from facts import FULL_SHA, Parser, Unusable, attempt, attribution_in, git, report, run, sealed, status, stdin_bytes  # noqa: E402

USAGE = ('usage: commits.py commit [--evidence FILE] [--env NAME=VALUE ...] [--receipt FILE --request R] PATH... | '
         'commits.py receipt FILE --request R --parent P PATH... | commits.py head --parent P PATH... | '
         'commits.py chain FROM TO --published P --base B --tip T | commits.py cited HEAD SHA...')
COMMIT_OPTIONS = ('--evidence', '--env', '--receipt', '--request')
DETAIL_MAX = 500
# What a git command exports to the hooks it runs and that changes how their own git commands read pathspecs: git
# --literal-pathspecs sets the first, and a hook running `git ls-files ':(glob)...'` then matches nothing (#415).
PATHSPEC_ENV = ('GIT_LITERAL_PATHSPECS', 'GIT_GLOB_PATHSPECS', 'GIT_NOGLOB_PATHSPECS', 'GIT_ICASE_PATHSPECS')
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\Z')
ESCAPE = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|.)')


def records(text):
    return [r for r in text.split('\0') if r]


def commit(sha):
    parents = git('show', '-s', '--format=%P', sha).split()
    return {'sha': sha, 'parents': parents,
            'paths': records(git('diff-tree', '--no-commit-id', '--no-renames', '--name-only', '-r', '-z', *(['-c'] if len(parents) > 1 else []), sha)),
            'message': git('log', '-1', '--format=%B', sha)}


def full(sha):
    if not FULL_SHA.match(sha):
        raise Unusable(f'not a full SHA: {sha!r}')
    return sha


def on_base(sha, bases):
    present = [b for b in bases if not attempt('git', 'cat-file', '-e', f'{b}^{{commit}}')[0]]
    if any(run('git', 'merge-base', '--is-ancestor', sha, b, ok=(0, 1))[0] == 0 for b in present):
        return True
    missing = [b for b in bases if b not in present]
    if missing:
        # pr-babysit.js matches this text to stop as adopt-base-missing
        raise Unusable(f"the PR's base {missing[0]} is not in the checkout: fetch it")
    return False


def link_refusal(c, parent, bases=None, published=False):
    """Why link c on parent cannot be adopted, '' when it can; `published`: the PR's head already holds it, so an empty
    single-parent link there is the PR's own history, as an empty commit pushed to resync it is (#429)."""
    sha = c['sha'][:7]
    merge = bases is not None and len(c['parents']) == 2
    if len(c['parents']) != 1 and not merge:
        return f"{sha} has {len(c['parents'])} parents: history this run cannot audit"
    if c['parents'][0] != parent:
        return f"{sha} sits on {c['parents'][0][:7]}, not {parent[:7]}"
    if merge and not on_base(c['parents'][1], bases):
        return f"{sha} merges {c['parents'][1][:7]}, which is not on the PR's base {' or '.join(b[:7] for b in bases)}"
    if not c['paths'] and not merge and not published:
        return f'{sha} touches no path'
    said = attribution_in(c['message'])
    return f'commit message carries attribution: {said}' if said else ''


def head(parent, paths):
    full(parent)
    sha = git('rev-parse', 'HEAD').strip()
    c = commit(sha)
    leftover = status(*paths)
    entries = records(git('--literal-pathspecs', 'ls-tree', '-z', sha, '--', *paths))
    now = git('rev-parse', 'HEAD').strip()
    if now != sha:
        raise Unusable(f'HEAD moved from {sha} to {now} while it was read')
    strays = [f for f in c['paths'] if f not in paths]
    refusal = ('nothing was committed: HEAD is still the parent' if sha == parent
               else link_refusal(c, parent)
               or (strays and f"the commit carries unowned path(s): {', '.join(strays)}")
               or (leftover and f"the commit left owned change(s) behind: {', '.join(leftover)}")
               or ('the commit has no message' if not c['message'].strip() else ''))
    return {'parent': parent, 'scope': paths, 'sha': sha, 'entries': entries, 'refusal': refusal}


def touched(found):
    return list(dict.fromkeys(p for c in found for p in c['paths']))


def chain(start, end, published, base, tip):
    published, base, tip = full(published), full(base), full(tip)
    bases = list(dict.fromkeys([base, tip]))
    found = [commit(sha) for sha in git('rev-list', '--reverse', '--first-parent', f'{full(start)}..{full(end)}').split()]
    shas = [c['sha'] for c in found]
    after = shas.index(published) + 1 if published in shas else 0
    unpublished = touched(found[after:])
    ordinary = set(touched(c for c in found[after:] if len(c['parents']) == 1))
    return {'from': start, 'to': end, 'published': published, 'base': base, 'tip': tip, 'commits': shas, 'paths': touched(found),
            'unpublished': unpublished, 'mergeOnly': [p for p in unpublished if p not in ordinary],
            'changes': [{'sha': c['sha'], 'paths': c['paths']} for c in found[after:]],
            'refusal': chain_refusal(start, end, bases, found, after)}


def chain_refusal(start, end, bases, found, published=0):
    """Why FROM..TO cannot be adopted, '' when it can; its first `published` links are the PR head's."""
    if not found:
        return f'no commits in {start[:7]}..{end[:7]}'
    if found[-1]['sha'] != end:
        return f"the chain ends at {found[-1]['sha'][:7]}, not {end[:7]}"
    before = start
    for i, c in enumerate(found):
        refusal = link_refusal(c, before, bases, i < published)
        if refusal:
            return refusal
        before = c['sha']
    return ''


def bounded(text):
    """Hook output a relay can copy (#266): no terminal escapes or control characters, at most DETAIL_MAX characters."""
    text = ''.join(c if c.isprintable() else ' ' for c in ESCAPE.sub('', text))
    return text if len(text) <= DETAIL_MAX else text[:DETAIL_MAX - 1] + '…'


def skip_env(ids):
    """The environment with ids added to pre-commit's SKIP, which splits at commas and strips each id: an empty or
    padded id there names no hook, one with a comma others."""
    for i in ids:
        if not i or i != i.strip() or ',' in i:
            raise Unusable(f'{i!r} names no hook SKIP can skip')
    return with_skip(os.environ, ids) if ids else os.environ


def with_skip(env, ids):
    """env with ids added to the SKIP it holds."""
    return {**env, 'SKIP': ','.join([*filter(None, env.get('SKIP', '').split(',')), *ids])}


def hook_env(env):
    """env without PATHSPEC_ENV: the repository's hooks get pathspecs as a human's commit gives them."""
    return {k: v for k, v in env.items() if k not in PATHSPEC_ENV}


def given_env(pairs):
    """The --env NAME=VALUE pairs as a dict, set in this process's environment, so all it runs has them: the hooks on
    the change, on HEAD and in the commit alike. Values are literal, never expanded by a shell."""
    env = {}
    for pair in pairs:
        name, equals, value = pair.partition('=')
        if os.name == 'nt':
            name = name.upper()  # as os.environ holds it: Windows' names ignore case
        if not equals or not ENV_NAME.match(name):
            raise Unusable(f'--env {name!r} is no NAME=VALUE with a variable name')
        if name.startswith(('GIT_', 'AGENTRC_EMIT', 'AGENTRC_STDIN')) or name == 'SKIP':
            raise Unusable(f'--env cannot set {name}: it changes which repository, hooks or files the scripts use')
        if name in env:
            raise Unusable(f'--env names {name} twice')
        env[name] = value
    os.environ.update(env)
    return env


def leading(argv, options):
    """(argv's leading options, each with its value, the paths after them, past a `--`): a path may look like any
    option but one of these."""
    i = 0
    while i < len(argv) and argv[i].split('=', 1)[0] in options:
        i += 1 if '=' in argv[i] else 2
    return argv[:i], argv[i + 1:] if argv[i:i + 1] == ['--'] else argv[i:]


def holds(*argv):
    """Whether a git listing names anything."""
    return bool(git('--literal-pathspecs', *argv))


def evidence_skip(file, paths, env):
    import hooks  # hooks.py imports this module
    skip = hooks.covered(file, paths, env)
    print(f"commits.py: hooks not run again, {file} covers them: {', '.join(skip) or 'none'}", file=sys.stderr)
    return skip


def outcome(paths, env=None, evidence=None):
    try:
        # -sig: a leading BOM would hide an attribution first line from attribution_in
        message = stdin_bytes().decode('utf-8-sig')
    except UnicodeDecodeError:
        raise Unusable('the message on stdin is not UTF-8')
    except OSError as e:
        raise Unusable(f'the message file AGENTRC_STDIN names is unreadable: {e}')
    if not message.strip():
        return {'committed': False, 'detail': 'the commit message is blank'}
    gone = [p for p in paths if not os.path.lexists(p)]
    unstaged = [p for p in gone if not holds('ls-files', '-z', '--', p)]
    # A deletion already staged is in neither, yet HEAD tracks it: git add would refuse it, git commit --only takes it.
    unknown = [p for p in unstaged if not holds('ls-tree', '-z', 'HEAD', '--', p)]
    if unknown:
        return {'committed': False, 'detail': bounded('nothing staged or committed: declared path(s) neither in the tree '
                                                      f"nor tracked: {', '.join(unknown)}")}
    hooks_env = os.environ
    if evidence is not None:
        try:
            hooks_env = skip_env(evidence_skip(evidence, paths, env or {}))
        except Unusable as e:
            return {'committed': False, 'detail': bounded(f'nothing staged or committed: the hook evidence is refused: {e}')}
    # Literal: a file named like pathspec magic, such as `:(top)*`, is that file only. The commit takes each path's own
    # :(literal) magic, never --literal-pathspecs, which git would hand its hooks as GIT_LITERAL_PATHSPECS.
    before = git('rev-parse', 'HEAD').strip()
    if to_add := [p for p in paths if p not in unstaged]:
        code, _, err = attempt('git', '--literal-pathspecs', 'add', '--', *to_add)
        if code:
            return {'committed': False, 'detail': bounded(f"nothing committed: git add: {' / '.join(err.strip().splitlines())}")}
    code, out, err = attempt('git', 'commit', '--only', '-F', '-', '--', *(f':(literal){p}' for p in paths), input=message,
                             env=hook_env(hooks_env))
    said = (out + err).strip().splitlines()
    tail = ' / '.join(said[-5:])
    after = git('rev-parse', 'HEAD').strip()
    if code:
        if after != before:
            raise Unusable(f'git commit failed yet HEAD moved from {before} to {after}: {bounded(tail)}')
        return {'committed': False, 'detail': bounded(tail or f'git commit exited {code}')}
    return {'committed': True, 'detail': bounded(said[0] if said else 'committed')}


def make(paths, receipt=None, request=None, **how):
    if receipt is None:
        return outcome(paths, **how)
    if os.path.lexists(receipt):
        raise Unusable(f'receipt {receipt} already exists: a receipt names one commit attempt')
    parent = git('rev-parse', 'HEAD').strip()
    line = outcome(paths, **how)
    sha = git('rev-parse', 'HEAD').strip() if line['committed'] else ''
    saved = {'request': request, 'parent': parent, 'scope': paths, 'line': sealed({**line, 'sha': sha})}
    try:
        Path(receipt + '.tmp').write_text(json.dumps(saved), encoding='utf-8')
        os.replace(receipt + '.tmp', receipt)
    except OSError as e:
        print(f'commits.py: receipt not saved: {e}', file=sys.stderr)
    return line


def read_receipt(path, request, parent, paths):
    try:
        saved = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise Unusable(f'no receipt at {path}: the commit script saved none')
    except (OSError, ValueError) as e:
        raise Unusable(f'receipt {path} is unreadable: {e}')
    line = saved.get('line') if isinstance(saved, dict) else None
    if not isinstance(line, dict) or not {'committed', 'detail', 'sha', 'seal'} <= set(line):
        raise Unusable(f'receipt {path} is malformed')
    for name, want in (('request', request), ('parent', parent), ('scope', paths)):
        if saved.get(name) != want:
            raise Unusable(f'receipt {path} is for another {name}: {json.dumps(saved.get(name))[:200]}')
    facts = {k: line[k] for k in ('committed', 'detail', 'sha')}
    if sealed(facts)['seal'] != line['seal']:
        raise Unusable(f'receipt {path} does not match its seal')
    return {'request': request, 'parent': parent, 'scope': paths, **facts}


def patch_ids(*revs):
    """{commit: git's stable patch id} of the non-merge commits `git log revs` lists, one pipeline for them all;
    a commit with no patch (an empty one) has none."""
    log = git('log', '--no-merges', '-p', '--format=commit %H', *revs)
    status, out, err = attempt('git', 'patch-id', '--stable', input=log)
    if status:
        raise Unusable(f'git patch-id: {err.strip()}')
    return {commit: pid for pid, commit in (line.split() for line in out.splitlines() if line)}


def cited(head, shas):
    """#361: our fix notes cite repair commits; a rewrite may have replaced them."""
    head, found, ranges = full(head), [], {}
    for sha in map(full, shas):
        reachable, replacement = None, None
        if not attempt('git', 'cat-file', '-e', f'{sha}^{{commit}}')[0]:
            reachable = run('git', 'merge-base', '--is-ancestor', sha, head, ok=(0, 1))[0] == 0
        mine = reachable is False and patch_ids('-1', sha).get(sha)
        fork = mine and run('git', 'merge-base', sha, head, ok=(0, 1))[1].strip()
        if fork:  # none for unrelated histories, which share no range to search
            if fork not in ranges:
                ranges[fork] = patch_ids(f'{fork}..{head}')
            same = [c for c, pid in ranges[fork].items() if pid == mine]
            replacement = same[0] if len(same) == 1 else None
        found.append({'sha': sha, 'reachable': reachable, 'replacement': replacement})
    return {'head': head, 'cited': found}


def commit_paths(argv):
    p = Parser(prog='commits.py commit')
    # append: a second one would otherwise silently replace the first
    for option in COMMIT_OPTIONS:
        p.add_argument(option, action='append', default=[])
    options, paths = leading(argv, COMMIT_OPTIONS)
    a = p.parse_args(options)
    single = (a.evidence, a.receipt, a.request)
    if not paths or any(len(v) > 1 for v in single) or len(a.receipt) != len(a.request):
        raise Unusable(USAGE)
    evidence, receipt, request = (v[0] if v else None for v in single)
    return make(paths, receipt, request, env=given_env(a.env), evidence=evidence)


def collect(argv):
    if argv[:1] == ['commit']:
        return commit_paths(argv[1:])
    if len(argv) > 6 and argv[0] == 'receipt' and argv[2] == '--request' and argv[4] == '--parent':
        return read_receipt(argv[1], argv[3], full(argv[5]), argv[6:])
    if len(argv) > 3 and argv[:2] == ['head', '--parent']:
        return head(argv[2], argv[3:])
    if len(argv) == 9 and argv[0] == 'chain' and argv[3] == '--published' and argv[5] == '--base' and argv[7] == '--tip':
        return chain(argv[1], argv[2], argv[4], argv[6], argv[8])
    if len(argv) > 2 and argv[0] == 'cited':
        return cited(argv[1], argv[2:])
    raise Unusable(USAGE)


if __name__ == '__main__':
    sys.exit(report(collect, sys.argv[1:], seal=True))
