#!/usr/bin/env python3
"""Approve a fork PR's Actions runs held for a maintainer's approval, once the launcher's unit judged them safe.

  ci_approval.py inspect --pr N --expected-head SHA [--source OWNER/REPO@REF]... [--repo OWNER/NAME]
  ci_approval.py approve --pr N --expected-head SHA --assessment FILE --grant FILE [--withhold WHY] [--repo OWNER/NAME]
  ci_approval.py report --pr N --expected-head SHA [--step-result FILE] [--repo OWNER/NAME]

inspect and approve run from a checkout of the repository once prepare.py pinned SHA, whose facts file they read.

inspect reads the head's held runs (lib/check_runs.py's gated_runs); with none it prints `held: []`, status `none`, and
writes nothing. It refuses a PR not open on SHA, one not from a fork, a changed path under .github/ (in any case), and a
base branch whose tip is not the one prepare fetched (refs/pr-review/<N>/base) and its facts pin, whose workflows the
unit reads. A fork run names no PR, so it also refuses another PR on SHA, open or closed (a closed PR's runs stay held),
a held run created while another PR from the PR's head repository and branch was open, whatever that PR's head now, and
a held run triggered from another head repository or branch, naming another PR or created before the PR opened. A held
run runs the workflows of the base tip GitHub merged the head into before creating it, so inspect also refuses a PR
whose base branch ever changed (its base_ref_changed or automatic_base_change_* events), a base whose .github/ read
otherwise at any tip since the PR opened, the tips read from GitHub's record of each update of the branch (repository
activity, not commit dates; a repeat of an update within a second of it is one), a record it cannot chain back from
the base to before the PR opened, and a head whose .github/ differs both from the base tip's and from its merge base's
with any of those tips: that merge base need not be the facts', whose changed paths may not show the head's .github/
change. Else it writes the inspection, ci-approval-<SHA>.json beside prepare's facts: each held run {id, attempt (its
run_attempt), path, name, event, headSha, headBranch, headRepo, pullRequests, createdAt, referencedWorkflows}, the head,
base, mergeBase and every changed path, and the fingerprints an approval rests on: the base and default branch tips (the
default branch supplies the workflow_run consumers) and each --source, a workflow or action pinned at its own ref, this
repository's included, as the commit that ref names. A branch, source or run it cannot resolve refuses. `digest` names
the inspection by its content, not its time, and the assessment quotes it; `id`, new at each write, names the write, so
an inspection written again with the same content still reads as a later one. It is written under the receipts' lock,
which approve reads it under.

approve needs both inputs:
- --assessment: {inspection: that digest, repo, pr, head, runs: [{id, attempt}] exactly the inspection's, verdict:
  "safe", reasons, sources: each OWNER/REPO@REF it relied on, which the inspection must fingerprint};
- --grant: {words: the human's request verbatim, repo, pr, head, restrictions: [each later restriction, verbatim]}.
--withhold is the launcher's reason to approve nothing (a conflict, a restriction ruling a run out). It, a verdict not
"safe", or an assessment or inspection not of this head's runs as they still read (the PR open on SHA, no other PR on it
or open when a held run was created, the fingerprints unchanged, every held run of the head an inspected one at its
attempt) refuses: the receipts record the refusal, as `refused`, and every run withheld for it, and nothing is sent.
Otherwise, run by run, it reads the PR, the other PRs from its branch, the fingerprints and the run (id, attempt, path,
event, head, head repository and branch, PRs, still held) again just before POST repos/<repo>/actions/runs/<id>/approve,
and the run again after it. Each run ends:
- approved: the POST answered 2xx and the run, read back as the one judged (every field checked before the POST but
  its attempt), reads a later attempt, which the approval starts, or the judged attempt no longer waiting (read up to
  READBACKS times, READBACK_WAIT seconds apart, as GitHub may take a moment to start it);
- failed: GitHub answered 4xx (but 408), or the POST never started (`sent` false), so nothing was approved, and a later
  approve may send it again;
- uncertain: a 2xx whose run, read back, still waits at the judged attempt, reads otherwise (another field, an earlier
  attempt) or could not be read, or no answer to read and the run, read again, still waits or could not be read;
- no-longer-held: it no longer waits, after an uncertain POST or before one was sent (`sent` false); never claimed as
  our approval;
- withheld: not sent, `why` naming the check that failed; a moved head, another PR on it or a changed fingerprint
  withholds every run left. A run whose earlier POST never settled is read again instead: no-longer-held or uncertain.
A run approved or no longer held is not sent again, nor one whose POST may have been sent and never settled (uncertain,
or a run that died in it), which is only read again, whatever a later approve withheld. A new run or attempt needs a new
inspection and assessment.

The receipts, ci-approval.jsonl beside the inspection, are appended, no record ever rewritten or dropped: each approve's
grant, assessment, the inspection it read (`inspection` its digest, `inspected` its id) and refusal, then each run's send
intent, stored before its POST, and its outcome, a settled run's included. A last append cut short (a crash, a full
disk), a last line that still starts with the `~` an append puts in place of its first byte until the whole line is on
disk, was never acted on: it is skipped, and the next append removes it. Any other unreadable line refuses approve and
report until it is settled by hand.

report reads the receipts and the inspection, never GitHub, for the approval's result on SHA (`runs`, each {id, attempt,
name when the inspection holds it, outcome, sent when recorded, why}). --step-result is the step's own JSON line, kept
in FILE, when it ended in an {"error"} or `held: []` (`result` error or none): that is this launch's result, and every
approve record for SHA an earlier launch's, listed apart in `earlier` with its outcomes; under an error each run the
inspection holds is withheld for it, or uncertain when its earlier POST never settled; earlier outcomes stay only in
`earlier`. Without it, an inspection on SHA that the last approve record for SHA did not read, or with none (an approve
that ended before recording, with no output), is `result` not-approved: each inspected run not-processed (`sent` false)
or, when an earlier approve settled it, as that, and every approve record for SHA in `earlier`. Otherwise `result`
approve is the last approve record for SHA, with its `refused` and the outcomes up to the next approve record; with
neither, `result` is not-inspected. An approve that stopped before recording every run of the inspection it read adds
`coverage` incomplete and each run it never reached as not-processed or, when an earlier approve settled it, as that;
`coverage` unknown when that inspection can no longer be read. A run whose last send has no outcome after it but
uncertain or withheld reads uncertain in `runs` whatever else this launch says, `held: []` included.

stdout ends with one JSON line; exit 0 when inspect read, approve left every run approved or report read, 1 when
approve left any otherwise or refused, 2 with {"error"} when it recorded and sent nothing: inspect's refusals,
approve's without a valid grant or an assessment of this PR and head, a receipts line unreadable but for a cut last
append, and an unreadable step result.
"""

import json
import os
import re
import secrets
import sys
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ledger import digest, facts_path, ledger_dir, now, repo_of  # noqa: E402
from prepare import gh_json, pr_view, workflow_runs  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'pr-babysit' / 'scripts'))
from facts import FULL_SHA, NOT_STARTED, Parser, Unusable, attempt, fsync_dir, locked, refused, run, write_record  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
from check_runs import awaiting_approval, gated_runs, stamp  # noqa: E402

SOURCE = re.compile(r'\A([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@([A-Za-z0-9_./-]+)\Z')
SETTLED = ('approved', 'no-longer-held')
UNSETTLED = ('sent', 'uncertain')
# A run's created_at may trail the push it comes of by seconds, so a window of another PR is widened by as much.
SLACK = timedelta(seconds=5)
READBACKS, READBACK_WAIT = 3, 2
# The first byte of a receipts line append() has not stored whole yet, which starts no JSON object.
IN_FLIGHT = b'~'


def inspection_path(repo, pr, head):
    return facts_path(repo, pr, head).with_name(f'ci-approval-{head}.json')


def receipts_path(repo, pr):
    return ledger_dir(repo) / str(pr) / 'ci-approval.jsonl'


def api(path):
    got = gh_json('api', path)[1]
    if not isinstance(got, dict):
        raise Unusable(f'gh api {path} read in a shape ci_approval.py does not')
    return got


def branch_tip(repo, branch):
    obj = api(f'repos/{repo}/git/ref/heads/{branch}').get('object') or {}
    if obj.get('type') != 'commit' or not FULL_SHA.match(str(obj.get('sha'))):
        raise Unusable(f'branch {branch} of {repo} names no commit: {json.dumps(obj)[:200]}')
    return obj['sha']


def source_sha(source):
    m = SOURCE.match(source)
    if not m or '..' in m[2] or m[2].startswith('/'):
        raise Unusable(f'--source takes OWNER/REPO@REF, not {source!r}')
    sha = api(f'repos/{m[1]}/commits/{m[2]}').get('sha')
    if not FULL_SHA.match(str(sha)):
        raise Unusable(f'{source} resolves to no commit')
    return sha


def fingerprints(repo, info, sources):
    default = api(f'repos/{repo}').get('default_branch')
    if not isinstance(default, str) or not default:
        raise Unusable(f'{repo} names no default branch')
    return {'base': {'branch': info['baseRefName'], 'sha': branch_tip(repo, info['baseRefName'])},
            'default': {'branch': default, 'sha': branch_tip(repo, default)},
            'sources': [{'source': s, 'sha': source_sha(s)} for s in sources]}


def moved_fingerprints(repo, info, insp):
    """What of the inspection's fingerprints reads otherwise now, each as `<which> <then> now reads <now>`."""
    want = insp['fingerprints']
    got = fingerprints(repo, info, [s['source'] for s in want['sources']])
    return [f"{k} {want[k]} now reads {got[k]}" for k in ('base', 'default', 'sources') if want[k] != got[k]]


def pr_now(repo, pr, head):
    """(the PR as gh reads it, why it is no longer the PR judged, or None)."""
    info = pr_view(repo, pr)
    if info.get('state') != 'OPEN':
        return info, f"the PR is {str(info.get('state')).lower()}"
    if info.get('headRefOid') != head:
        return info, f"the PR head moved to {info.get('headRefOid')}"
    return info, None


def head_repo(info):
    return f"{(info.get('headRepositoryOwner') or {}).get('login')}/{(info.get('headRepository') or {}).get('name')}"


def run_row(r):
    return {'id': r.get('id'), 'attempt': r.get('run_attempt'), 'path': r.get('path'), 'name': r.get('name'),
            'event': r.get('event'), 'headSha': r.get('head_sha'), 'headBranch': r.get('head_branch'),
            'headRepo': (r.get('head_repository') or {}).get('full_name'),
            'pullRequests': [p.get('number') for p in r.get('pull_requests') or []], 'createdAt': r.get('created_at'),
            'referencedWorkflows': r.get('referenced_workflows') or []}


def held_runs(repo, pr, info, head):
    """The head's held runs, each bound to the PR: GitHub leaves a fork run's pull_requests empty, so a run triggered
    from another branch or repository, or naming another PR, refuses."""
    rows = [run_row(r) for r in gated_runs(repo, head, workflow_runs)]
    for r in rows:
        if not isinstance(r['id'], int) or not isinstance(r['attempt'], int) or not isinstance(r['path'], str):
            raise Unusable(f'held run {r["id"]} reads without an id, attempt or workflow path')
        if r['pullRequests'] and r['pullRequests'] != [pr]:
            raise Unusable(f"held run {r['id']} names PRs {r['pullRequests']}, not #{pr} alone: approve by hand or not at all")
        if (r['headRepo'], r['headBranch']) != (head_repo(info), info.get('headRefName')):
            raise Unusable(f"held run {r['id']} was triggered from {r['headRepo']}:{r['headBranch']}, not the PR's "
                           f"{head_repo(info)}:{info.get('headRefName')}: approve by hand or not at all")
        instant(r['createdAt'], f"held run {r['id']}")
    return rows


def pages_of(path, what):
    """Every item a paginated list path names, refusing an answer that is no list of pages."""
    pages = gh_json('api', '--paginate', '--slurp', path)[1]
    if not isinstance(pages, list) or not all(isinstance(p, list) and all(isinstance(x, dict) for x in p) for p in pages):
        raise Unusable(f'{what} read in a shape ci_approval.py does not')
    return [x for p in pages for x in p]


def shared_head(repo, pr, head, info, held):
    """Why another PR may own the head's held runs, or None: one fork branch opened against two bases runs the same
    workflows on the same head, its runs name neither PR, and GitHub keeps a closed PR's runs held. So another PR on
    the head refuses, and so does a held run created while another PR from the branch was open, whatever its head now:
    the branch may have moved on and come back."""
    owner = (info.get('headRepositoryOwner') or {}).get('login')
    if not owner:
        raise Unusable("the PR's head repository names no owner, so the other PRs on its head cannot be read")
    label = f"{owner}:{info['headRefName']}"
    prs = pages_of(f"repos/{repo}/pulls?state=all&head={quote(label, safe='')}&per_page=100", f'the PRs from {label}')
    if not all(isinstance(p.get('number'), int) and isinstance(p.get('head'), dict) for p in prs):
        raise Unusable(f'a PR from {label} reads without a number or head')
    others = sorted((p['number'], p.get('state')) for p in prs if p['head'].get('sha') == head and p['number'] != pr)
    if others:
        return (f"PR {', '.join(f'#{n} ({s})' for n, s in others)} shares head {head}: its held runs cannot be told from "
                f"#{pr}'s, approve by hand or not at all")
    for p in prs:
        if p['number'] == pr:
            continue
        start = instant(p.get('created_at'), f"PR #{p['number']}")
        end = None if p.get('state') == 'open' else p.get('closed_at')
        if p.get('state') != 'open' and not end:
            raise Unusable(f"PR #{p['number']} from {label} is {p.get('state')} and reads no closing time")
        until = instant(end, f"PR #{p['number']}'s closing") if end else None
        during = []
        for r in held:
            at = instant(r['createdAt'], f"held run {r['id']}")
            if start - SLACK <= at and (until is None or at <= until + SLACK):
                during.append(str(r['id']))
        if during:
            return (f"PR #{p['number']} ({p.get('state')}) from {label} was open from {p['created_at']} to {end or 'now'}, when held "
                    f"runs {', '.join(during)} were created: they may be its runs, approve by hand or not at all")
    return None


def instant(t, what):
    try:
        got = stamp(t) if isinstance(t, str) else None
    except ValueError:
        got = None
    if not got:
        raise Unusable(f'{what} reads no time: {t!r}')
    return got


def workflows_at(sha, what='base tip'):
    """The .github/ tree entry of sha as git prints it, empty when it has none."""
    try:
        return run('git', 'ls-tree', '--full-tree', sha, '.github')[1]
    except Unusable as e:
        raise Unusable(f'{what} {sha} cannot be read in this checkout, so neither can its .github/: {e}: '
                       'approve by hand or not at all')


def base_workflows_moved(repo, pr, info, base, head, held):
    """Why a held run may run other workflows than base's .github/, or None. A pull_request run runs the workflows of the
    merge GitHub made of the head and the base tip of then, at or after the PR opened and before the run was created,
    so a run created before the PR opened refuses, as does a PR whose base branch ever changed, and a .github/ other
    than base's at any tip of the base branch since the PR opened. Those tips are the repository activity's before and
    after of each update of the branch, chained back from base; activity that does not chain or stops short of the PR's
    opening refuses. Each such merge reads base's .github/ only when the head's is base's or the merge base's: the
    facts' merge base, which the changed paths come of, need not be that of an earlier tip."""
    opened = instant(info.get('createdAt'), 'the PR')
    early = [f"{r['id']} ({r['createdAt']})" for r in held if instant(r['createdAt'], f"held run {r['id']}") < opened]
    if early:
        return f"held runs {', '.join(early)} were created before the PR opened ({info['createdAt']}): approve by hand or not at all"
    # Any retarget refuses, not only one after the first held run: a run created after it may come of an event before it.
    # GitHub's own retarget, when the base branch is merged and deleted, records only automatic_base_change_*.
    retargets = [str(e.get('created_at')) for e in pages_of(f'repos/{repo}/issues/{pr}/events?per_page=100', f'the events of #{pr}')
                 if e.get('event') == 'base_ref_changed' or 'base_change' in str(e.get('event'))]
    if retargets:
        return (f"the PR's base branch changed at {', '.join(retargets)}, and a held run may run the workflows of the branch "
                'it targeted then: approve by hand or not at all')
    branch = info['baseRefName']
    acts = pages_of(f"repos/{repo}/activity?ref={quote('refs/heads/' + branch)}&per_page=100", f'the activity of {repo} {branch}')
    judged, tip, moved, last, last_at = workflows_at(base), base, [], None, None
    tips = [base]
    for act in acts:
        what = f"{branch}'s {act.get('activity_type')} at {act.get('timestamp')}"
        step = (act.get('before'), act.get('after'))
        # GitHub records some updates twice, under distinct ids and at one time: no tip of its own. The same step at
        # another time is another update, the branch's moves between them missing.
        if step == last and abs(instant(act.get('timestamp'), what) - last_at) <= timedelta(seconds=1):
            continue
        if act.get('after') != tip:
            raise Unusable(f"{what} left {act.get('after')}, not {tip}: its activity does not chain back from {base}, "
                           'approve by hand or not at all')
        at = instant(act.get('timestamp'), what)
        if at < opened:
            break
        tip, last, last_at = act.get('before'), step, at
        if not FULL_SHA.match(str(tip)) or tip == '0' * 40:
            raise Unusable(f'{what} names no earlier tip ({tip}), yet the PR opened {info["createdAt"]}: approve by hand or not at all')
        tips.append(tip)
        if workflows_at(tip) != judged:
            moved.append(f'{tip} (until {act["timestamp"]})')
    else:
        raise Unusable(f"the activity of {branch} reaches back to {tip} only, not to the PR's opening at {info['createdAt']}: "
                       'approve by hand or not at all')
    if moved:
        return (f"the base's .github/ read otherwise than at {base} since the PR opened, at {', '.join(moved[:3])}"
                f"{' ...' if len(moved) > 3 else ''}, and a held run may run the workflows of such a tip: approve by hand or not at all")
    ours = workflows_at(head, 'head')
    if ours == judged:
        return None
    for t in tips:
        bases = run('git', 'merge-base', '--all', head, t, ok=(0, 1))[1].split()
        if not bases or any(workflows_at(m, 'merge base') != ours for m in bases):
            return (f"the head's .github/ differs from the base tip's at {base} and from its merge base with base tip {t}, "
                    "and a held run merged there may run the head's: approve by hand or not at all")
    return None


def read_json(path, what):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise Unusable(f'no {what} at {path}')
    except (OSError, ValueError) as e:
        raise Unusable(f'{what} {path} unreadable: {e}')


def prepared(repo, pr, head):
    path = facts_path(repo, pr, head)
    try:
        got = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise Unusable(f'no prepare facts for {head} at {path}: run prepare.py first')
    if got.get('head') != head or not isinstance(got.get('changed'), list) or not FULL_SHA.match(str(got.get('base'))):
        raise Unusable(f'prepare facts {path} are not for {head} or pin no base: run prepare.py again')
    return got


def inspect(a, repo):
    head = a.expected_head
    pinned = prepared(repo, a.pr, head)
    info, why = pr_now(repo, a.pr, head)
    if why:
        raise Unusable(f'{why}; prepare pinned {head}')
    held = held_runs(repo, a.pr, info, head)
    if not held:
        return {'status': 'none', 'repo': repo, 'pr': a.pr, 'head': head, 'held': []}
    if not info.get('isCrossRepository'):
        raise Unusable('the PR is not from a fork: its runs are not held for a maintainer, and this step approves none')
    why = shared_head(repo, a.pr, head, info, held)
    if why:
        raise Unusable(why)
    github = [p for p in pinned['changed'] if p.lower().startswith('.github/')]
    if github:
        raise Unusable(f"the PR changes {', '.join(github[:5])}{' ...' if len(github) > 5 else ''} under .github/: approve by hand or not at all")
    fp = fingerprints(repo, info, a.source)
    base = run('git', 'rev-parse', '--verify', '--quiet', f'refs/pr-review/{a.pr}/base', ok=(0, 1))[1].strip()
    # A later prepare may move the ref and fail before it writes facts: the merge base and paths are of the facts' base.
    if not base == pinned['base'] == fp['base']['sha'] or pinned.get('baseBranch') != fp['base']['branch']:
        raise Unusable(f"the base branch {fp['base']['branch']} is at {fp['base']['sha']}, prepare fetched {base or 'nothing'} "
                       f"and its facts pin {pinned.get('baseBranch')} at {pinned['base']}: run prepare.py again")
    why = base_workflows_moved(repo, a.pr, info, base, head, held)
    if why:
        raise Unusable(why)
    record = {'repo': repo, 'pr': a.pr, 'head': head, 'base': base, 'mergeBase': pinned['mergeBase'], 'headRepo': head_repo(info),
              'changed': pinned['changed'], 'runs': held, 'fingerprints': fp}
    record['digest'] = digest(record)
    path = inspection_path(repo, a.pr, head)
    # One writer at a time: write_record replaces the inspection through a single path.tmp.
    with locked(receipts_path(repo, a.pr)):
        write_record(path, {**record, 'at': now(), 'id': secrets.token_hex(8)})
    return {'status': 'held', 'inspection': path.as_posix(), **{k: record[k] for k in ('digest', 'repo', 'pr', 'head', 'base', 'mergeBase')},
            'changed': len(record['changed']), 'held': held, 'fingerprints': fp}


def check_grant(grant, repo, pr, head):
    if not isinstance(grant, dict) or not isinstance(grant.get('words'), str) or not grant['words'].strip():
        raise Unusable("the grant holds no words: the human's request, verbatim")
    if (grant.get('repo'), grant.get('pr'), grant.get('head')) != (repo, pr, head):
        raise Unusable(f"the grant is for {grant.get('repo')}#{grant.get('pr')} at {grant.get('head')}, not {repo}#{pr} at {head}")
    restrictions = grant.get('restrictions')
    if not isinstance(restrictions, list) or not all(isinstance(r, str) for r in restrictions):
        raise Unusable("the grant's restrictions must be a list of the human's words, empty when none")


def check_subject(got, repo, pr, head):
    if not isinstance(got, dict):
        raise Unusable('the assessment is not a JSON object')
    if (got.get('repo'), got.get('pr'), got.get('head')) != (repo, pr, head):
        raise Unusable(f"the assessment is for {got.get('repo')}#{got.get('pr')} at {got.get('head')}, not {repo}#{pr} at {head}")


def check_assessment(got, insp):
    reasons = got.get('reasons')
    if not isinstance(reasons, list) or not reasons or not all(isinstance(r, str) and r.strip() for r in reasons):
        raise Unusable('the assessment gives no reasons for its verdict')
    if got.get('verdict') != 'safe':
        raise Unusable(f"the assessment's verdict is {got.get('verdict')!r}, not 'safe': {'; '.join(reasons)}")
    if got.get('inspection') != insp['digest']:
        raise Unusable(f"the assessment judged inspection {got.get('inspection')}, not the current {insp['digest']}: assess again")
    runs = got.get('runs')
    key = lambda r: json.dumps([r.get('id'), r.get('attempt')])  # noqa: E731
    if not isinstance(runs, list) or not all(isinstance(r, dict) for r in runs) or sorted(map(key, runs)) != sorted(map(key, insp['runs'])):
        raise Unusable(f"the assessment covers runs {json.dumps(runs)}, the inspection holds "
                       f"{json.dumps([[r['id'], r['attempt']] for r in insp['runs']])}: assess again")
    sources = got.get('sources', [])
    if not isinstance(sources, list) or not all(isinstance(s, str) for s in sources):
        raise Unusable('the assessment sources must be a list of OWNER/REPO@REF')
    missing = sorted(set(sources) - {s['source'] for s in insp['fingerprints']['sources']})
    if missing:
        raise Unusable(f"the assessment relied on {', '.join(missing)}, which the inspection did not fingerprint: inspect again "
                       f"with {' '.join('--source ' + s for s in missing)}, then assess again")


def record_of(line):
    """The JSON object a receipts line holds, else None."""
    try:
        r = json.loads(line.decode('utf-8'))
    except ValueError:
        return None
    return r if isinstance(r, dict) else None


def cut_tail(data):
    """The last append of the receipts' bytes when it was cut short, else empty: append() clears a line's mark before
    anything acts on it, so nothing acted on this one. A last line without the mark is never taken for one, however it
    reads: a dropped send would be sent again."""
    last = data.splitlines(keepends=True)[-1:]
    return last[0] if last and last[0].startswith(IN_FLIGHT) else b''


def append(path, record):
    """Store the record as the last line, past a cut or unterminated one, IN_FLIGHT its first byte until the rest is on
    disk; the caller holds the receipts' lock."""
    line = json.dumps(record, sort_keys=True).encode() + b'\n'
    path.touch()
    with open(path, 'r+b') as f:
        data = f.read()
        whole = data.removesuffix(cut_tail(data))
        if whole and not whole.endswith((b'\n', b'\r')):
            f.write(b'\n')
            whole += b'\n'
        f.truncate(len(whole))
        for part in (IN_FLIGHT + line[1:], line[:1]):
            f.seek(len(whole))
            f.write(part)
            f.flush()
            os.fsync(f.fileno())
    fsync_dir(path.parent)


def receipt_records(path):
    """The receipts' records in order but a cut last append, none when the file does not exist yet."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    records = []
    for n, line in enumerate(data.removesuffix(cut_tail(data)).splitlines(), 1):
        r = record_of(line)
        if r is None:
            raise Unusable(f'receipts {path} line {n} unreadable: settle it by hand')
        records.append(r)
    return records


def states_of(records):
    """{(run id, attempt): its last send intent (`sent`) or outcome but `withheld`, which sent nothing and so leaves
    an earlier send unsettled as it was}."""
    states = {}
    for r in records:
        if r.get('kind') == 'send' or r.get('kind') == 'outcome' and r['outcome'] != 'withheld':
            states[(r['run'], r['attempt'])] = 'sent' if r['kind'] == 'send' else r['outcome']
    return states


def last_states(path):
    return states_of(receipt_records(path))


def run_now(repo, row, head, later=False):
    """(the run as GitHub reads it now, why it is no longer the run judged, or None); `later` also takes a later attempt
    of it, which approving a held attempt starts."""
    got = api(f"repos/{repo}/actions/runs/{row['id']}")
    now_row = run_row(got)
    for key in ('attempt', 'path', 'event', 'headSha', 'headBranch', 'headRepo', 'pullRequests'):
        want = head if key == 'headSha' else row.get(key)
        if later and key == 'attempt' and type(now_row[key]) is int and now_row[key] > want:
            continue
        if now_row[key] != want:
            return got, f'its {key} is {now_row[key]}, not the {want} assessed: a new attempt or run needs a new assessment'
    return got, None


def still_held(repo, row, head):
    """True or False, None when the run cannot be read."""
    try:
        return awaiting_approval(run_now(repo, row, head)[0])
    except Unusable:
        return None


def read_back(repo, row, head):
    """(outcome, why) of a run after its POST answered 2xx: approved only once it reads as the run judged, at a later
    attempt or at the judged one no longer held."""
    why = None
    for n in range(READBACKS):
        if n:
            time.sleep(READBACK_WAIT)
        try:
            got, moved = run_now(repo, row, head, later=True)
        except Unusable as e:
            why = f'the POST answered 2xx, yet the run could not be read back: {e}'
            continue
        if moved:
            return 'uncertain', f'the POST answered 2xx, yet the run read back otherwise: {moved}'
        if got.get('run_attempt') != row['attempt'] or not awaiting_approval(got):
            return 'approved', None
        why = f"the POST answered 2xx, yet the run read back {got.get('status')}/{got.get('conclusion')}: it still waits"
    return 'uncertain', why


def send(repo, row, head, receipts):
    """(outcome, why, sent): a POST that never started is failed and unsent, so a later approve sends it again."""
    append(receipts, {'kind': 'send', 'at': now(), 'run': row['id'], 'attempt': row['attempt']})
    try:
        got = attempt('gh', 'api', '--method', 'POST', f"repos/{repo}/actions/runs/{row['id']}/approve")
    except Unusable as e:
        return 'failed', f'not sent: {e}', False
    if got == NOT_STARTED:
        return 'failed', f'not sent: {got[2]}', False
    code, out, err = got
    if code == 0:
        return (*read_back(repo, row, head), True)
    why = (err or out).strip()[:300] or f'gh exited {code}'
    if refused(err or ''):
        return 'failed', why, True
    return ('no-longer-held' if still_held(repo, row, head) is False else 'uncertain'), why, True


def approve_run(repo, pr, head, row, prior, insp, receipts):
    """(outcome, why, sent, whether every later run is withheld too)."""
    info, why = pr_now(repo, pr, head)
    if not why:
        why = '; '.join(moved_fingerprints(repo, info, insp)) or shared_head(repo, pr, head, info, insp['runs'])
    if why:
        return 'withheld', why, False, True
    got, why = run_now(repo, row, head)
    if why:
        return 'withheld', why, False, False
    if not awaiting_approval(got):
        return 'no-longer-held', f"it reads {got.get('status')}/{got.get('conclusion')}, no longer held", False, False
    if prior in UNSETTLED:
        return 'uncertain', 'an earlier POST may have been sent and never settled, and the run still waits: not sent again', False, False
    return (*send(repo, row, head, receipts), False)


def check_current(repo, pr, head, insp):
    info, why = pr_now(repo, pr, head)
    if why:
        raise Unusable(f'{why}: the assessment judged {head}')
    moved = moved_fingerprints(repo, info, insp)
    if moved:
        raise Unusable(f"{'; '.join(moved)}: inspect and assess again")
    why = shared_head(repo, pr, head, info, insp['runs'])
    if why:
        raise Unusable(why)
    inspected = {(r['id'], r['attempt']) for r in insp['runs']}
    new = [f"{r['id']} attempt {r['attempt']}" for r in held_runs(repo, pr, info, head) if (r['id'], r['attempt']) not in inspected]
    if new:
        raise Unusable(f"held runs the inspection does not hold: {', '.join(new)}: inspect and assess again")
    for r in insp['runs']:
        other = api(f"repos/{repo}/actions/runs/{r['id']}").get('head_sha')
        if other != head:
            raise Unusable(f"run {r['id']} belongs to head {other}, not {head}")


def approve(a, repo):
    head = a.expected_head
    grant, assessment = read_json(a.grant, 'grant'), read_json(a.assessment, 'assessment')
    check_grant(grant, repo, a.pr, head)
    check_subject(assessment, repo, a.pr, head)
    receipts = receipts_path(repo, a.pr)
    with locked(receipts):
        insp, refused = None, None
        try:
            insp = read_json(inspection_path(repo, a.pr, head), 'inspection (run inspect first)')
            if a.withhold is not None:
                raise Unusable(f'the launcher withheld it: {a.withhold}')
            check_assessment(assessment, insp)
            check_current(repo, a.pr, head, insp)
        except Unusable as e:
            refused = str(e)
        prior = last_states(receipts)
        append(receipts, {'kind': 'approve', 'at': now(), 'head': head, 'inspection': insp and insp.get('digest'),
                          'inspected': insp and insp.get('id'), 'grant': grant, 'assessment': assessment, **({'refused': refused} if refused else {})})
        rows, stop = [], refused
        for r in (insp or {}).get('runs', []):
            key = (r['id'], r['attempt'])
            row = {'id': r['id'], 'attempt': r['attempt'], 'name': r['name']}
            if prior.get(key) in SETTLED:
                outcome, why, sent = prior[key], 'settled by an earlier approve', False
            elif stop:
                outcome, why, sent = 'withheld', stop, False
            else:
                try:
                    outcome, why, sent, halt = approve_run(repo, a.pr, head, r, prior.get(key), insp, receipts)
                except Unusable as e:
                    # Only the reads before its POST raise: once a run may be approved, no error may end the approve unrecorded.
                    outcome, why, sent, halt = 'withheld', f'a check before its POST could not read: {e}', False, True
                stop = why if halt else None
            if outcome == 'withheld' and prior.get(key) in UNSETTLED:
                if still_held(repo, r, head) is False:
                    outcome, why = 'no-longer-held', ('an earlier POST may have been sent and never settled, and the run no longer waits: '
                                                      f'withheld: {why}')
                else:
                    outcome, why = 'uncertain', f'an earlier POST may have been sent and never settled: not sent again; withheld: {why}'
            append(receipts, {'kind': 'outcome', 'at': now(), 'run': r['id'], 'attempt': r['attempt'], 'outcome': outcome,
                              'sent': sent, 'why': why})
            rows.append({**row, 'outcome': outcome, 'sent': sent, **({'why': why} if why else {})})
    done = not refused and all(r['outcome'] == 'approved' for r in rows)
    return {'status': 'approved' if done else 'incomplete', 'repo': repo, 'pr': a.pr, 'head': head, 'runs': rows,
            'receipts': receipts.as_posix(), **({'refused': refused} if refused else {})}


def approves_of(records, head):
    """[(each approve record for head, the send and outcome records it appended)]: an approve appends its runs' records
    under its lock, after its own."""
    groups = []
    for r in records:
        if r.get('kind') == 'approve':
            groups.append((r, []))
        elif groups:
            groups[-1][1].append(r)
    return [g for g in groups if g[0].get('head') == head]


def run_report(key, names, outcome, why=None, sent=None):
    return {'id': key[0], 'attempt': key[1], **({'name': names[key]} if names.get(key) else {}), 'outcome': outcome,
            **({'sent': sent} if sent is not None else {}), **({'why': why} if why else {})}


def outcomes_of(records):
    """{(run id, attempt): (outcome, why, sent)} of one approve's records, a send with no outcome after it uncertain."""
    got = {}
    for r in records:
        key = (r.get('run'), r.get('attempt'))
        if r.get('kind') == 'send':
            got[key] = ('uncertain', 'its POST may have been sent: no outcome was recorded after it', None)
        elif r.get('kind') == 'outcome':
            got[key] = (r['outcome'], r.get('why'), r.get('sent'))
    return got


def settled_or(states, key, outcome, why):
    """(outcome, why, sent) of a run this launch did not process: as an earlier approve settled it, else `outcome`."""
    state = states.get(key)
    return (state, 'settled by an earlier approve', None) if state in SETTLED else (outcome, why, False)


def step_result(path, head):
    got = read_json(path, 'step result')
    if isinstance(got, dict) and isinstance(got.get('error'), str) and got['error'].strip():
        return got
    if isinstance(got, dict) and got.get('held') == [] and got.get('status') == 'none' and got.get('head') == head:
        return got
    raise Unusable(f'the step result {path} is neither an {{"error"}} nor `held: []` for {head}: {json.dumps(got)[:200]}')


def report(a, repo):
    head = a.expected_head
    ended = step_result(a.step_result, head) if a.step_result else None
    receipts = receipts_path(repo, a.pr)
    ours = approves_of(receipt_records(receipts), head)
    path = inspection_path(repo, a.pr, head)
    insp = read_json(path, 'inspection') if path.exists() else {}
    names = {(r.get('id'), r.get('attempt')): r.get('name') for r in insp.get('runs', [])}
    states = states_of(r for _, rs in ours for r in rs)
    out = {'status': 'reported', 'repo': repo, 'pr': a.pr, 'head': head,
           'receipts': receipts.as_posix() if receipts.exists() else None}
    runs = {}
    # Written after the last approve record, or never read by one: this launch's approve ended before recording.
    unread = bool(insp) and (not ours or (ours[-1][0].get('inspection'), ours[-1][0].get('inspected')) !=
                             (insp.get('digest'), insp.get('id')))
    earlier = [{'at': ap.get('at'), 'inspection': ap.get('inspection'), **({'refused': ap['refused']} if ap.get('refused') else {}),
                'runs': [run_report(k, names, *v) for k, v in outcomes_of(rs).items()]}
               for ap, rs in ours] if ended is not None or unread else []
    if ended is None and unread:
        out['result'] = 'not-approved'
        runs = {key: settled_or(states, key, 'not-processed', 'no approve was recorded after the inspection') for key in names}
    elif ended is None and ours:
        approve_record, records = ours[-1]
        out.update(result='approve', **({'refused': approve_record['refused']} if approve_record.get('refused') else {}))
        runs = outcomes_of(records)
        if approve_record.get('inspection') is not None:
            if not insp:
                out['coverage'] = 'unknown'
            elif any(key not in runs for key in names):
                out['coverage'] = 'incomplete'
                for key in names:
                    runs.setdefault(key, settled_or(states, key, 'not-processed', 'the approve stopped before reaching it'))
    elif ended is None:
        out['result'] = 'not-inspected'
    elif 'error' in ended:
        out.update(result='error', error=ended['error'])
        for key in names:
            runs[key] = (('uncertain', f"an earlier POST may have been sent and never settled: not sent again; withheld: {ended['error']}", None)
                         if states.get(key) in UNSETTLED else ('withheld', ended['error'], False))
    else:
        out['result'] = 'none'
    for key, state in states.items():
        if state in UNSETTLED and runs.get(key, ('',))[0] != 'uncertain':
            was = runs.get(key)
            runs[key] = ('uncertain', 'an earlier POST may have been sent and never settled' +
                         (f'; the receipts read {was[0]}: {was[1]}' if was else ''), None)
    return {**out, 'runs': [run_report(k, names, *v) for k, v in runs.items()], 'earlier': earlier}


def collect(argv):
    p = Parser(prog='ci_approval.py')
    p.add_argument('command', choices=('inspect', 'approve', 'report'))
    p.add_argument('--pr', type=int, required=True)
    p.add_argument('--repo')
    p.add_argument('--expected-head', required=True)
    p.add_argument('--source', action='append', default=[])
    p.add_argument('--assessment')
    p.add_argument('--grant')
    p.add_argument('--withhold')
    p.add_argument('--step-result')
    a = p.parse_args(argv)
    if not FULL_SHA.match(a.expected_head):
        raise Unusable(f'--expected-head must be a full SHA, not {a.expected_head!r}')
    if a.command != 'approve' and (a.assessment or a.grant or a.withhold is not None):
        raise Unusable('--assessment, --grant and --withhold are for approve')
    if a.step_result is not None and a.command != 'report':
        raise Unusable('--step-result is for report')
    if a.command == 'report' and a.source:
        raise Unusable('--source is for inspect')
    if a.command == 'approve':
        if a.source:
            raise Unusable('--source is for inspect: the assessment names the sources it relied on')
        if not a.assessment or not a.grant:
            raise Unusable("approve needs both --assessment (the unit's verdict) and --grant (the human's words)")
        if a.withhold is not None and not a.withhold.strip():
            raise Unusable('--withhold needs the reason')
    repo = repo_of(a.repo)
    return {'inspect': inspect, 'approve': approve, 'report': report}[a.command](a, repo)


def main(argv):
    try:
        out = collect(argv)
    except Unusable as e:
        print(json.dumps({'error': str(e)}))
        return 2
    print(json.dumps(out))
    return 0 if out['status'] in ('none', 'held', 'approved', 'reported') else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
