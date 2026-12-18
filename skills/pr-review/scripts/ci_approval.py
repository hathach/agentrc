#!/usr/bin/env python3
"""Approve a fork PR's Actions runs held for a maintainer's approval, once the launcher's unit judged them safe.

  ci_approval.py inspect --pr N --expected-head SHA [--source OWNER/REPO@REF]... [--repo OWNER/NAME]
  ci_approval.py approve --pr N --expected-head SHA --assessment FILE --grant FILE [--withhold WHY] [--repo OWNER/NAME]

Both run from a checkout of the repository once prepare.py pinned SHA, whose facts file they read.

inspect reads the head's held runs (lib/check_runs.py's gated_runs); with none it prints `held: []`, status `none`, and
writes nothing. It refuses a PR not open on SHA, one not from a fork, a changed path under .github/ (in any case), and a
base branch whose tip is not the one prepare fetched (refs/pr-review/<N>/base), whose workflows the unit reads. Else it
writes the inspection, ci-approval-<SHA>.json beside prepare's facts: each held run {id, attempt (its run_attempt),
path, name, event, headSha, referencedWorkflows}, the head, base, mergeBase and every changed path, and the
fingerprints an approval rests on: the base and default branch tips (the default branch supplies the workflow_run
consumers) and each --source, a workflow or action pinned at its own ref, this repository's included, as the commit
that ref names. A branch, source or run it cannot resolve refuses. `digest` names the inspection by its content, not its
time, and the assessment quotes it.

approve needs both inputs:
- --assessment: {inspection: that digest, repo, pr, head, runs: [{id, attempt}] exactly the inspection's, verdict:
  "safe", reasons, sources: each OWNER/REPO@REF it relied on, which the inspection must fingerprint};
- --grant: {words: the human's request verbatim, repo, pr, head, restrictions: [each later restriction, verbatim]}.
--withhold is the launcher's reason to approve nothing (a conflict, a restriction ruling a run out). It, a verdict not
"safe", or an assessment or inspection not of this head's runs as they still read (the PR open on SHA, the fingerprints
unchanged, every held run of the head an inspected one at its attempt) refuses: the receipts record the refusal, as
`refused`, and every run withheld for it, and nothing is sent. Otherwise, run by run, it reads the PR, the fingerprints
and the run (id, attempt, path, event, head, still held) again just before POST repos/<repo>/actions/runs/<id>/approve.
Each run ends:
- approved: the POST answered 2xx;
- failed: GitHub answered 4xx (but 408), so nothing was approved, and a later approve may send it again;
- uncertain: no answer to read, and the run, read again, still waits or could not be read;
- no-longer-held: it no longer waits, after an uncertain POST or before one was sent (`sent` false); never claimed as
  our approval;
- withheld: not sent, `why` naming the check that failed; a moved head or a changed fingerprint withholds every run left.
  A run whose earlier POST never settled reads uncertain instead.
A run approved or no longer held is not sent again, nor one whose POST was sent and never settled (uncertain, or a run
that died in it), which is only read again, whatever a later approve withheld. A new run or attempt needs a new
inspection and assessment.

The receipts, ci-approval.jsonl beside the inspection, are appended, never rewritten: each approve's grant, assessment
and refusal, then each run's send intent, stored before its POST, and its outcome, a settled run's included. stdout
ends with one JSON line; exit 0 when inspect read or approve left every run approved, 1 when approve left any otherwise
or refused, 2 with {"error"} when it recorded and sent nothing: inspect's refusals, and approve's without a valid grant
or an assessment of this PR and head.
"""

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ledger import digest, facts_path, ledger_dir, now, repo_of  # noqa: E402
from prepare import gh_json, pr_view, workflow_runs  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'pr-babysit' / 'scripts'))
from facts import FULL_SHA, Parser, Unusable, attempt, fsync_dir, locked, run, write_record  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
from check_runs import awaiting_approval, gated_runs  # noqa: E402

SOURCE = re.compile(r'\A([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@([A-Za-z0-9_./-]+)\Z')
# GitHub's answer refusing the approval; 408 is a timeout, which may have landed.
REFUSED = re.compile(r'\(HTTP 4(?!08)\d\d\)')
SETTLED = ('approved', 'no-longer-held')
UNSETTLED = ('sent', 'uncertain')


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


def run_row(r):
    return {'id': r.get('id'), 'attempt': r.get('run_attempt'), 'path': r.get('path'), 'name': r.get('name'),
            'event': r.get('event'), 'headSha': r.get('head_sha'), 'referencedWorkflows': r.get('referenced_workflows') or []}


def held_runs(repo, head):
    rows = [run_row(r) for r in gated_runs(repo, head, workflow_runs)]
    for r in rows:
        if not isinstance(r['id'], int) or not isinstance(r['attempt'], int) or not isinstance(r['path'], str):
            raise Unusable(f'held run {r["id"]} reads without an id, attempt or workflow path')
    return rows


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
    if got.get('head') != head or not isinstance(got.get('changed'), list):
        raise Unusable(f'prepare facts {path} are not for {head}: run prepare.py again')
    return got


def inspect(a, repo):
    head = a.expected_head
    pinned = prepared(repo, a.pr, head)
    info, why = pr_now(repo, a.pr, head)
    if why:
        raise Unusable(f'{why}; prepare pinned {head}')
    held = held_runs(repo, head)
    if not held:
        return {'status': 'none', 'repo': repo, 'pr': a.pr, 'head': head, 'held': []}
    if not info.get('isCrossRepository'):
        raise Unusable('the PR is not from a fork: its runs are not held for a maintainer, and this step approves none')
    github = [p for p in pinned['changed'] if p.lower().startswith('.github/')]
    if github:
        raise Unusable(f"the PR changes {', '.join(github[:5])}{' ...' if len(github) > 5 else ''} under .github/: approve by hand or not at all")
    fp = fingerprints(repo, info, a.source)
    base = run('git', 'rev-parse', '--verify', '--quiet', f'refs/pr-review/{a.pr}/base', ok=(0, 1))[1].strip()
    if base != fp['base']['sha']:
        raise Unusable(f"the base branch {fp['base']['branch']} is at {fp['base']['sha']}, prepare fetched {base or 'nothing'}: "
                       'run prepare.py again')
    record = {'repo': repo, 'pr': a.pr, 'head': head, 'base': base, 'mergeBase': pinned['mergeBase'],
              'headRepo': f"{(info.get('headRepositoryOwner') or {}).get('login')}/{(info.get('headRepository') or {}).get('name')}",
              'changed': pinned['changed'], 'runs': held, 'fingerprints': fp}
    record['digest'] = digest(record)
    path = inspection_path(repo, a.pr, head)
    write_record(path, {**record, 'at': now()})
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


def append(path, record):
    with open(path, 'a', encoding='utf-8', newline='\n') as f:
        f.write(json.dumps(record, sort_keys=True) + '\n')
        f.flush()
        os.fsync(f.fileno())
    fsync_dir(path.parent)


def last_states(path):
    """{(run id, attempt): its last send intent (`sent`) or outcome but `withheld`, which sent nothing and so leaves
    an earlier send unsettled as it was}."""
    states = {}
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return states
    for n, line in enumerate(lines, 1):
        try:
            r = json.loads(line)
        except ValueError:
            raise Unusable(f'receipts {path} line {n} unreadable: settle it by hand')
        if r.get('kind') == 'send' or r.get('kind') == 'outcome' and r['outcome'] != 'withheld':
            states[(r['run'], r['attempt'])] = 'sent' if r['kind'] == 'send' else r['outcome']
    return states


def run_now(repo, row, head):
    """(the run as GitHub reads it now, why it is no longer the run judged, or None)."""
    got = api(f"repos/{repo}/actions/runs/{row['id']}")
    for field, key, want in (('run_attempt', 'attempt', row['attempt']), ('path', 'path', row['path']),
                             ('event', 'event', row['event']), ('head_sha', 'head', head)):
        if got.get(field) != want:
            return got, f'its {key} is {got.get(field)}, not the {want} assessed: a new attempt or run needs a new assessment'
    return got, None


def still_held(repo, row, head):
    """True or False, None when the run cannot be read."""
    try:
        return awaiting_approval(run_now(repo, row, head)[0])
    except Unusable:
        return None


def send(repo, row, head, receipts):
    append(receipts, {'kind': 'send', 'at': now(), 'run': row['id'], 'attempt': row['attempt']})
    code, out, err = attempt('gh', 'api', '--method', 'POST', f"repos/{repo}/actions/runs/{row['id']}/approve")
    if code == 0:
        return 'approved', None
    why = (err or out).strip()[:300] or f'gh exited {code}'
    if REFUSED.search(err or ''):
        return 'failed', why
    return ('no-longer-held' if still_held(repo, row, head) is False else 'uncertain'), why


def approve_run(repo, pr, head, row, prior, insp, receipts):
    """(outcome, why, sent, whether every later run is withheld too)."""
    info, why = pr_now(repo, pr, head)
    if not why:
        why = '; '.join(moved_fingerprints(repo, info, insp))
    if why:
        return 'withheld', why, False, True
    got, why = run_now(repo, row, head)
    if why:
        return 'withheld', why, False, False
    if not awaiting_approval(got):
        return 'no-longer-held', f"it reads {got.get('status')}/{got.get('conclusion')}, no longer held", False, False
    if prior in UNSETTLED:
        return 'uncertain', 'an earlier POST was sent and never settled, and the run still waits: not sent again', False, False
    return (*send(repo, row, head, receipts), True, False)


def check_current(repo, pr, head, insp):
    info, why = pr_now(repo, pr, head)
    if why:
        raise Unusable(f'{why}: the assessment judged {head}')
    moved = moved_fingerprints(repo, info, insp)
    if moved:
        raise Unusable(f"{'; '.join(moved)}: inspect and assess again")
    inspected = {(r['id'], r['attempt']) for r in insp['runs']}
    new = [f"{r['id']} attempt {r['attempt']}" for r in held_runs(repo, head) if (r['id'], r['attempt']) not in inspected]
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
                          'grant': grant, 'assessment': assessment, **({'refused': refused} if refused else {})})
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
                outcome, why = 'uncertain', f'an earlier POST was sent and never settled: not sent again; withheld: {why}'
            append(receipts, {'kind': 'outcome', 'at': now(), 'run': r['id'], 'attempt': r['attempt'], 'outcome': outcome,
                              'sent': sent, 'why': why})
            rows.append({**row, 'outcome': outcome, 'sent': sent, **({'why': why} if why else {})})
    done = not refused and all(r['outcome'] == 'approved' for r in rows)
    return {'status': 'approved' if done else 'incomplete', 'repo': repo, 'pr': a.pr, 'head': head, 'runs': rows,
            'receipts': receipts.as_posix(), **({'refused': refused} if refused else {})}


def collect(argv):
    p = Parser(prog='ci_approval.py')
    p.add_argument('command', choices=('inspect', 'approve'))
    p.add_argument('--pr', type=int, required=True)
    p.add_argument('--repo')
    p.add_argument('--expected-head', required=True)
    p.add_argument('--source', action='append', default=[])
    p.add_argument('--assessment')
    p.add_argument('--grant')
    p.add_argument('--withhold')
    a = p.parse_args(argv)
    if not FULL_SHA.match(a.expected_head):
        raise Unusable(f'--expected-head must be a full SHA, not {a.expected_head!r}')
    if a.command == 'inspect' and (a.assessment or a.grant or a.withhold is not None):
        raise Unusable('--assessment, --grant and --withhold are for approve')
    if a.command == 'approve':
        if a.source:
            raise Unusable('--source is for inspect: the assessment names the sources it relied on')
        if not a.assessment or not a.grant:
            raise Unusable("approve needs both --assessment (the unit's verdict) and --grant (the human's words)")
        if a.withhold is not None and not a.withhold.strip():
            raise Unusable('--withhold needs the reason')
    repo = repo_of(a.repo)
    return inspect(a, repo) if a.command == 'inspect' else approve(a, repo)


def main(argv):
    try:
        out = collect(argv)
    except Unusable as e:
        print(json.dumps({'error': str(e)}))
        return 2
    print(json.dumps(out))
    return 0 if out['status'] in ('none', 'held', 'approved') else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
