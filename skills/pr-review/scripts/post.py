#!/usr/bin/env python3
"""Publish the pending pr-review draft on the ledger as a pending GitHub review, or submit it under auto-post, and
settle what the human did with it.

  post.py --pr N --expected-head SHA [--repo OWNER/NAME]           # a pending review for the human to finish
  post.py --pr N --expected-head SHA --auto [--defer-answers] [--repo OWNER/NAME]  # submit it
  post.py --pr N --sync [--repo OWNER/NAME]
  post.py --pr N --expected-head SHA --fixed FILE [--launch ID] [--repo OWNER/NAME]   # auto-fix: notes and resolves for a pushed repair

Uses only the draft ledger.py saved for that head, never a regenerated one. Its review body ends with the marker
<!-- agentrc-pr-review:<head>:<draft digest> -->. Before creating anything it refuses unless the PR head is still
the expected head, looks for a review of ours carrying the marker (one found is read back instead of created
again, so a relaunch after a crash or a lost response never creates two) and refuses while any other pending
review of ours is on the PR, as GitHub allows one.

By default the review is created PENDING, with no event: body, inline comments, commit_id the head. Each thread answer
of its findings not yet published goes into it as a reply on our own earlier thread (GraphQL
addPullRequestReviewThreadReply), only while the thread's pushback is still the one it was judged on and the answer
still matches its digest. Nothing is public until the human submits it on GitHub, choosing the event; deleting a
comment or reply before that declines it. The review is `drafted`.

Once the review is on GitHub (read back), each run that posts it, --auto too, resolves the threads its recheck found
settled (resolve_settled(): the draft's resolves, a finding the recheck verified fixed or a due resolve it reconfirmed),
with no reply and nothing added to the review, whatever the human later does with it: while the PR is open on the
draft's head, the thread is open, its root comment reads as the recheck judged it, nobody pushed back since the
replies the recheck judged (none, when it judged none), and no resolve mark or repair record of ours holds it; a
finding withdrawn or na, not fixed, also needs a published reply of ours on the thread. The thread and the PR are read
again just before each resolve, deferring it on a reply, an edit of a comment on the thread, a push or a close since.
Each is marked in receipts.resolved once per review, as below; one deferred is due again on the next review (ledger.py's
resolve_due), and one held (an earlier resolve of ours unconfirmed or reopened since, a review the human deleted
included, unless its finding stood again on the PR since: ledger.py's resolve_marks; or a repair record's hold) is never
resolved again by itself. A run that stops before its resolves leaves them to the next while the review is still
pending (ledger.py's resolves_left, which ledger.py next posts again for, a recheck's too), an --auto rerun on a review
handed over included. The output's `resolved` lists the review's marks. A draft saved
while reviews still drafted fix notes keeps them in draft.replies: none is posted, each note's thread is resolved the
same way; a pending review an older run made with fix notes resolves each published note's thread once submitted, as
below, unless a resolve mark holds it (the review's own from its post, or another publication's).

A body line whose first line no check verified (firstLineUnchecked) is named for the human to check and holds
--auto; it is read afresh from the saved draft on every run, so no retry submits it: the pending review is handed over.

--auto takes the same path, refusing APPROVE: the pending review (never its answers) and its resolves, then, while the
head is still the draft's, a submit with the draft's event (its intent stored first, never sent twice) and the same
settling as a human's submit. Held text (that body line, or a standing finding of the last
review on the PR whose text no longer reads as the ledger holds it, ledger.py's stale: edited or deleted since the
prepare reconciled it, or never placed, so the recheck judged other text; or a finding the draft raises again on a new
comment whose earlier thread is open again as the submit is about to be sent, reopened since the recheck read it, so it
already states it), a moved head, a pending review an earlier run left (only the human sees it, so it may have changed) or a submit whose outcome cannot be read hands the
pending review to the human instead (handedOver, exit 1), who finishes it like any draft; a later post.py run then
publishes its answers. Thread answers are never submitted: the review's are put in an answer publication on it
(ledger.py's add_answers), stored with the review's send intent, and the same run publishes that as a pending review for
the human. --defer-answers, for auto-fix, keeps it stored (answers deferred, exit 0): the pending review would block the
repair (ledger.py's fixable, GitHub's review replies) and the recheck, so a plain post.py run publishes it afterwards
while the head is still the review's. Each run takes only the expected head's publications, so one left on an earlier
head is never published. A run whose sync finds that publication submitted or deleted since an earlier run made it
pending (the human finished it, a post that stopped before its resolves included) reports it posted or declined, exit 0,
and makes nothing: its resolves left are due again on the next review.

--sync, run by prepare.py first, settles each drafted or uncertain review from GitHub. Deleted: declined. Still
pending: left, and prepare refuses to start another; a verified auto one is handed to the human (an unverified one is
left for --auto to recover by its marker). Submitted: posted, with the event the human chose. There:
- a deleted inline comment drops its finding, and an edited one keeps it with the text published;
- a reply is published, edited, rejected (deleted before submitting) or lost (never confirmed);
- a concession withdraws its finding only when published unedited (ledger.py holds the withdrawal until then);
- the threads of published concessions are resolved while the PR is open on the review's head, a published reply of
  ours is on the thread, nobody has pushed back since and the thread is open; otherwise the next review finds the
  resolve due again.
Each resolve, at post or at submit, is marked (with its seq, ledger.py's next_seq, the order resolve_marks reads marks
in) sent before the mutation, then resolved, deferred, observed (already resolved) or held: one left sent (its answer unconfirmed), or resolved and reopened since, is never resolved again by
itself, nor one whose repair note was deleted or edited before its resolve, whatever older answer of ours the thread
holds.
A posted review is never settled again; prepare.py runs reconcile() after --sync, so the next recheck judges the last
posted review's inline comments as the PR shows them (reconcile() has the rule).

--fixed FILE, once an auto-fix repair is pushed and the PR head is SHA: FILE is {"reviewedHead": the last review's
head, which must be submitted, "findings": [{id, claimDigest, verdict: "verified", checkedSha: SHA, note, evidence}]},
each row a fix check that verified that finding's repair on SHA, its claimDigest the one ledger.py show --fixable gives.
A bad row refuses the whole file before anything is sent. For each finding it posts `Fixed in <SHA>: <note>` as a reply
on its thread (no review), reads it back, then resolves the thread; a fresh read of the PR before each send and each
resolve skips or defers it on a closed or merged PR, a moved head, a resolved thread, a changed claim, a deleted or
edited root or note, a disputed finding, pushback since our last answer, or, for a new note only, a pending review of
ours; on a PR closed or merged, or a head other than SHA, before the run it sends and resolves nothing, skips each new
note and still reads back and reports the rest. One record per
finding and root (ledger.py's repairs) across runs and heads: a rerun returns it, retries a deferred resolve only on a
fix check of the same claim, never resends an unconfirmed note, and holds a resolve left sent or a thread reopened since.
A body-moved finding has no thread to note. A later review posts no note of its own; its recheck only resolves the
thread, under the repair record's holds. A run with --launch
records that pr-babysit launch (its stateRef digest) in the review's fixedLaunches, so ledger.py next asks once a launch.

A write is stored as sent before it is sent, so a run that dies in it only looks for it afterwards (a review by
its marker, a reply by its thread and body digest), never sends it twice. A review's body and inline comments are
compared with what GitHub returns as gh reads them (lib/gh_reads.py): gh rewrites control escapes in every
response, so a comment citing `\\u001b` reads back `\\^[`.
A POST GitHub itself refused (its rate limit or Validation Failed, on a 403, 422 or
429) whose marker does not read back right after created nothing: the review stays pending and unsent, reported
failed, and a later run may POST it again; one that does read back is recovered. Any other error stays sent. stdout ends with
one JSON line; exit 0 when drafted, posted, declined (by the human, as above), synced or repaired (--fixed: every row noted and resolved), 1 when failed, partial, uncertain or handed over,
2 with {"error": ...} when nothing was attempted.

No text that carries AI-agent attribution or a session link in its footer (lib/attribution.py) is sent: a review
summary, moved or inline comment refuses the review before its POST (exit 2), each judged as written, an answer is
skipped with the line as its error, and a fix note refuses the --fixed file. A refused review stays pending and unsent,
refused again on every retry: `ledger.py withdraw`, which the error names, frees its head for a review saved anew.
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ledger import (DRAFTS, ONLINE, OPEN, SETTLED, UNSETTLED, add_answers, answer_root, answered_ids, answers_of, claim,  # noqa: E402
                    holder, last, live_digest, mark_hold, moved_section, note_hold, read_digest, open_answers, owner_of, publications, published_at,
                    next_seq, pushback, reached, receipted, repair_hold, repairs, resolve_marks, resolves_left, stale, submitted_last,
                    thread_roots, digest as ledger_digest, ledger_path, load, locked, repo_of, store)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'pr-babysit' / 'scripts'))
from facts import FULL_SHA, Parser, Unusable, attempt  # noqa: E402
from harvest import digest, gh_json, pages  # noqa: E402
from threads import record, snapshot, threads  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
import attribution  # noqa: E402

STATE = {'APPROVE': 'APPROVED', 'REQUEST_CHANGES': 'CHANGES_REQUESTED', 'COMMENT': 'COMMENTED', None: 'PENDING'}
EVENT = {v: k for k, v in STATE.items()}
ADD_REPLY = ('mutation($r:ID!,$t:ID!,$b:String!){addPullRequestReviewThreadReply('
             'input:{pullRequestReviewId:$r,pullRequestReviewThreadId:$t,body:$b}){comment{databaseId}}}')
RESOLVE = 'mutation($t:ID!){resolveReviewThread(input:{threadId:$t}){thread{isResolved}}}'
THREAD = ('query($t:ID!){node(id:$t){...on PullRequestReviewThread{isResolved comments(first:100){nodes{databaseId body}}'
          'pullRequest{headRefOid state}}}}')


def draft_refusal(draft):
    """Why the draft may not go out: its summary, a comment moved into the body or an inline comment carrying
    attribution (lib/attribution.py), each judged as written, before the moved ones followed the summary."""
    moved = draft.get('moved', [])
    # A draft saved before renderedLine was stored gets anchor()'s line rebuilt from its comment.
    lines = [{'renderedLine': f"- `{c['path']}:{c['line']}` {c['body'].split(chr(10))[0]}"} | c for c in moved]
    summary = draft['body'].removesuffix(moved_section(lines)).removesuffix('\n\n')
    texts = [('the review body', summary)] + [(f"the comment on {c['path']}:{c['line']}", c['body'])
                                               for c in moved + draft['comments']]
    return next(filter(None, (attribution.refusal(what, text) for what, text in texts)), None)


def marker(review):
    return f"<!-- agentrc-pr-review:{review['head']}:{review['draft']['digest']} -->"


def body_of(review):
    body = review['draft']['body']
    return f"{body}\n\n{marker(review)}" if body else marker(review)


def review_comments(repo, pr, rid):
    return {c['id']: c for c in pages(f'repos/{repo}/pulls/{pr}/reviews/{rid}/comments')}


def pr_head(repo, pr):
    return gh_json('pr', 'view', str(pr), '--repo', repo, '--json', 'headRefOid')['headRefOid']


def head_if_open(repo, pr):
    """(head, None) while the PR is open, else (head, why no fix note or resolve may land on it)."""
    v = gh_json('pr', 'view', str(pr), '--repo', repo, '--json', 'headRefOid,state')
    return v['headRefOid'], None if v.get('state') == 'OPEN' else f"the PR is {str(v.get('state')).lower()}"


def read_back(repo, pr, rid, review):
    """(True, comment ids by draft position, node id) on a match, (False, why, None) on a mismatch, (None, why, None)
    unread. A pending review's replies on earlier threads are among its comments: only its own threads count."""
    try:
        got = gh_json('api', f'repos/{repo}/pulls/{pr}/reviews/{rid}')
        comments = [c for c in review_comments(repo, pr, rid).values() if not c.get('in_reply_to_id')]
    except (Unusable, ValueError):
        return None, 'read-back failed', None
    if got.get('state') != 'PENDING' or digest(got.get('body')) != live_digest(body_of(review)):
        return False, f"read back state {got.get('state')}, body digest {digest(got.get('body'))}", None
    # GitHub gives a pending review's comments no line until it is submitted.
    key = lambda c: (c.get('path'), digest(c.get('body')))  # noqa: E731
    want = [(c['path'], live_digest(c['body'])) for c in review['draft']['comments']]
    if sorted(want) != sorted(key(c) for c in comments):
        return False, f'inline comments differ: {len(comments)} read back, {len(want)} drafted', None
    by_key = {}
    for c in comments:
        by_key.setdefault(key(c), []).append(c.get('id'))
    if len(set(want)) < len(want):
        # Same path and body on two lines: which is which shows once submitted, when submitted() matches them.
        return True, None, got.get('node_id')
    return True, [by_key[k].pop(0) for k in want], got.get('node_id')


def find_ours(repo, pr, review, login):
    """Our reviews carrying the draft's marker, and our other pending ones."""
    tag = marker(review)
    mine = [r for r in pages(f'repos/{repo}/pulls/{pr}/reviews') if (r.get('user') or {}).get('login') == login]
    return ([r for r in mine if tag in (r.get('body') or '')],
            [r for r in mine if r.get('state') == 'PENDING' and tag not in (r.get('body') or '')])


def settled(repo, pr, rid, review, sent, recovered):
    ok, got, node = read_back(repo, pr, rid, review)
    return {'sent': sent, 'reviewId': rid, 'nodeId': node, 'verified': ok, 'recovered': recovered,
            'error': None if ok else got, 'commentIds': got if ok else None}


# GitHub's own refusals, which it answers before creating anything; any other error may follow a review created.
REJECTED = re.compile(r'(API rate limit exceeded|secondary rate limit|Validation Failed).*\(HTTP (403|422|429)\)', re.S)


def post_review(repo, pr, review, login, recover_only, persist):
    """Create the review PENDING, or find the one an earlier run created."""
    found, others = find_ours(repo, pr, review, login)
    if len(found) > 1:
        return {'sent': False, 'reviewId': None, 'verified': None, 'recovered': False,
                'error': f'{len(found)} reviews carry this draft\'s marker; reconcile by hand'}
    if found:
        return settled(repo, pr, found[0]['id'], review, sent=False, recovered=True)
    if recover_only:
        # An earlier POST may have landed unseen: posting again could duplicate it.
        return {'sent': True, 'reviewId': None, 'verified': None, 'recovered': False,
                'error': 'an earlier POST was sent unverified and no review carries its marker yet; reconcile by hand'}
    if others:
        raise Unusable(f"your pending review {others[0]['id']} is open on the PR: submit or delete it on GitHub first")
    why = draft_refusal(review['draft'])
    if why:
        # Refused on every retry, as the saved text never changes: only a withdraw frees the head for a new review.
        raise Unusable(f"{why}; nothing was sent: withdraw the draft (ledger.py withdraw --pr {pr} --repo {repo} "
                       f"--head {review['head']} --reason TEXT), then review the head again")
    payload = {'commit_id': review['head'], 'body': body_of(review),
               'comments': [{'path': c['path'], 'line': c['line'], 'side': 'RIGHT', 'body': c['body']}
                            for c in review['draft']['comments']]}
    # Stored before the POST, so a run that dies in it only recovers by the marker.
    persist({'sent': True, 'reviewId': None, 'verified': None, 'recovered': False, 'error': 'sent; not confirmed'})
    code, out, err = attempt('gh', 'api', '--method', 'POST', f'repos/{repo}/pulls/{pr}/reviews', '--input', '-',
                             input=json.dumps(payload))
    try:
        rid = json.loads(out)['id'] if code == 0 else None
    except (ValueError, KeyError, TypeError):
        rid = None
    if rid is None and code != 0 and REJECTED.search(err or ''):
        # GitHub refused it, and the marker read back right after shows nothing: a later run may POST again.
        found, _ = find_ours(repo, pr, review, login)
        if len(found) == 1:
            return settled(repo, pr, found[0]['id'], review, sent=True, recovered=True)
        if not found:
            return {'sent': False, 'reviewId': None, 'verified': None, 'recovered': False, 'error': err.strip()[:300]}
    if rid is None:
        # A lost answer may still have posted: the marker settles it on the next run.
        return {'sent': True, 'reviewId': None, 'verified': None, 'recovered': False,
                'error': (err or out).strip()[:300] or 'no review id in the answer'}
    return settled(repo, pr, rid, review, sent=True, recovered=False)


def publish_review(repo, pr, review, login, recover_only, persist_all):
    """post_review with its receipt kept on the ledger; the review's comment ids go to its findings once verified."""
    rec = review['receipts']
    sent = bool((rec.get('review') or {}).get('sent'))
    if not (rec.get('review') or {}).get('verified'):
        before = review['status']

        def persist(intent):
            rec['review'] = intent
            # From its send intent on, the review may be on GitHub, whatever head the PR has moved to.
            review['status'] = 'uncertain' if review['status'] == 'pending' else review['status']
            persist_all()
        got = post_review(repo, pr, review, login, sent or recover_only, persist)
        # Once sent, always sent: no later receipt may clear it, or a run would POST again.
        rec['review'] = {**got, 'sent': got['sent'] or sent}
        if not rec['review']['sent']:
            review['status'] = before
        persist_all()
    return rec['review'].get('verified') is True


def own_comments(led):
    """Inline comment ids our reviews on the PR posted, as read back: the only threads we answer."""
    return {i for r in reached(led) for i in ((r.get('receipts') or {}).get('review') or {}).get('commentIds') or [] if i}


def live_thread(comments, root):
    """The replies to root, oldest first, as threads.py records them, so ledger.pushback applies unchanged."""
    return [record('review', c) for c in sorted((c for c in comments if c.get('in_reply_to_id') == root),
                                                key=lambda c: (c.get('created_at') or '', c['id']))]


def live_key(thread, login, known):
    """The pushback in the thread, keyed as ledger.py show --head keys its disputes."""
    return ledger_digest([[c['id'], c['digest']] for c in pushback(thread, known, login)])


def graphql(query, **fields):
    """(data, None), or (None, why): a failure goes into the receipt."""
    try:
        got = gh_json('api', 'graphql', '-f', f'query={query}', *(x for k, v in fields.items() for x in ('-f', f'{k}={v}')))
    except Unusable as e:
        return None, str(e)[:300]
    return got.get('data'), '; '.join(e.get('message', '?') for e in got.get('errors') or [])[:300] or None


def replies_of(led, review):
    """What a publication puts on our earlier threads: each unpublished answer of its findings."""
    return [{'kind': 'answer', 'findingId': f['id'], 'commentId': answer_root(f, d), 'body': d['answer']['body'],
             'resolve': d['answer']['resolve'], 'dispute': d} for f, d in answers_of(led, review)]


def sent_digest(led, review, e):
    """read_digest() of the body a staged reply was sent with, found by its identity digest; that digest itself when the
    ledger no longer holds the body (a fix note an older run staged)."""
    bodies = [d['answer']['body'] for f in owner_of(led, review)['findings'] if f['id'] == e['findingId']
              for d in f.get('disputes', []) if d.get('answer')]
    body = next((b for b in bodies if ledger_digest(b) == e['digest']), None)
    return e['digest'] if body is None else read_digest(body)


def refresh(e, comments, final, want):
    """Settle a staged reply against its review's comments as they stand, its live copy matched by `want`
    (sent_digest()); `final` once the review is submitted."""
    if e['state'] not in ('sent', 'staged', 'uncertain'):
        return
    c = comments.get(e.get('replyId'))
    if c is None and e['state'] != 'staged':
        # Only our staging adds replies to our own pending review: identical ones are the answer, duplicated.
        hits = [x for x in comments.values()
                if x.get('in_reply_to_id') == e['commentId'] and ledger_digest(x.get('body') or '') == want]
        c = min(hits, key=lambda x: x['id']) if hits else None
    if c is None:
        # A staged reply gone from the review was deleted by the human; one never confirmed is not re-added.
        e['state'] = 'rejected' if e['state'] == 'staged' else 'lost' if final else 'uncertain'
        return
    e.update(replyId=c['id'], error=None)
    if not final:
        e['state'] = 'staged'
    elif ledger_digest(c.get('body') or '') == want:
        e['state'] = 'published'
    else:
        e.update(state='edited', published=c.get('body'))


def stage(repo, pr, led, review, login, persist):
    """Add the review's replies to its pending review, once each; returns the staged entries."""
    rid, node = review['receipts']['review']['reviewId'], review['receipts']['review']['nodeId']
    staged = review['receipts'].setdefault('staged', [])
    todo = replies_of(led, review)
    if staged:
        comments = review_comments(repo, pr, rid)
        for e in staged:
            refresh(e, comments, False, sent_digest(led, review, e))
    new = [r for r in todo if not any((e['kind'], e['findingId']) == (r['kind'], r['findingId']) for e in staged)]
    added = []
    if new:
        own, known = own_comments(led), answered_ids(led)
        public = pages(f'repos/{repo}/pulls/{pr}/comments')
        thread_of = {t['commentIds'][0]: t['threadId'] for t in threads(repo, pr) if t['commentIds']}
    for r in new:
        e = {'kind': r['kind'], 'findingId': r['findingId'], 'commentId': r['commentId'], 'digest': ledger_digest(r['body']),
             'resolve': r['resolve'], 'threadId': thread_of.get(r['commentId']), 'replyId': None}
        staged.append(e)
        added.append(e)
        d = r.get('dispute')
        if r['commentId'] not in own:
            e.update(state='skipped', error='not a comment our reviews posted; not answered')
        elif not e['threadId']:
            e.update(state='skipped', error='no review thread holds the comment')
        elif d and live_key(live_thread(public, r['commentId']), login, known) != d['key']:
            e.update(state='skipped', error='the thread changed since it was judged; review again')
        elif d and d['answer']['digest'] != e['digest']:
            e.update(state='skipped', error='the stored answer no longer matches its digest')
        elif why := attribution.refusal('the answer', r['body']):
            e.update(state='skipped', error=why)
        else:
            # Stored before sending, so a run that dies mid-send looks for it, never adds it again.
            e.update(state='sent', error='sent; not confirmed')
            persist()
            data, err = graphql(ADD_REPLY, r=node, t=e['threadId'], b=r['body'])
            cid = (((data or {}).get('addPullRequestReviewThreadReply') or {}).get('comment') or {}).get('databaseId')
            e.update(state='staged', replyId=cid, error=None) if cid else e.update(state='uncertain', error=err or 'no reply id in the answer')
    if any(e['state'] == 'staged' for e in added):
        comments = review_comments(repo, pr, rid)
        for e in added:
            if e['state'] == 'staged' and ledger_digest((comments.get(e['replyId']) or {}).get('body') or '') != sent_digest(led, review, e):
                e.update(state='uncertain', error='not read back on the pending review')
    return staged


def resolve(thread_id):
    """(True, None) once GitHub answers the thread resolved, else (False, why)."""
    data, err = graphql(RESOLVE, t=thread_id)
    ok = bool((((data or {}).get('resolveReviewThread') or {}).get('thread') or {}).get('isResolved'))
    return ok, None if ok else f'resolve unconfirmed: {err}'


def settle_why(led, review, f, root, t, snap, head, shut, earlier):
    """('observed' | 'held' | 'deferred', why) for a resolve resolve_settled() may not send, else (None, None)."""
    if not f:
        return 'deferred', 'the review holds no such finding'
    if f['status'] in OPEN:
        return 'deferred', 'the finding stands in this review'
    if not t:
        return 'deferred', 'no review thread holds the comment'
    if t['resolved']:
        return 'observed', None
    live = {c['id']: c for c in snap['comments'] if c['kind'] == 'review'}
    fix = repairs(led).get((f['id'], root))
    held = mark_hold(earlier.get((f['id'], root)), t) or (
        fix and (repair_hold(fix, t) or note_hold(fix, {i: c['body'] for i, c in live.items()})))
    if held:
        return 'held', held
    thread, at = [live.get(i) for i in t['commentIds']], published_at(led, f)
    known = answered_ids(led)
    # The pushback the recheck judged on this head (a dispute's key), or none: a reply since is the recheck's to judge.
    judged = next((d['key'] for d in reversed(f.get('disputes', [])) if d.get('judgedHead') == review['head']), None)
    got = [] if None in thread else pushback(thread[1:], known, snap['viewer'])
    why = (shut or (f'the PR head moved to {head} since the review' if head != review['head'] else None) or
           ('no receipt of ours places its comment' if not at or at[:2] != ('review', root) else
            'our comment was deleted' if thread[0] is None else
            'our comment was edited since its recheck' if thread[0]['digest'] != at[2] else
            'the thread was not read whole' if None in thread else
            # A withdrawn or na finding is resolved for the reply of ours that settled it, as a due resolve was.
            'no published reply of ours on the thread' if f['status'] != 'fixed' and not any(c['id'] in known for c in thread[1:]) else
            'new replies since its recheck' if got and ledger_digest([[c['id'], c['digest']] for c in got]) != judged else None))
    return ('deferred', why) if why else (None, None)


def thread_now(t, head, before):
    """settle_why()'s answer for thread `t` read again just before its resolve: a reply, an edit of a comment on it
    (`before`, the snapshot's [id, digest] of each), a push or a close since the snapshot defers it (GitHub's resolve
    takes no precondition, so this only narrows the window to one round trip)."""
    data, err = graphql(THREAD, t=t['threadId'])
    node = (data or {}).get('node') or {}
    pr = node.get('pullRequest') or {}
    if not node or not pr:
        return 'deferred', f"the thread could not be read again: {err or 'no thread in the answer'}"
    if pr.get('state') != 'OPEN':
        return 'deferred', f"the PR is {str(pr.get('state')).lower()}"
    if pr.get('headRefOid') != head:
        return 'deferred', f"the PR head moved to {pr.get('headRefOid')} since the review"
    if node.get('isResolved'):
        return 'observed', None
    now = [[c.get('databaseId'), digest(c.get('body'))] for c in (node.get('comments') or {}).get('nodes') or []]
    if [i for i, _ in now] != t['commentIds']:
        return 'deferred', 'new replies since its recheck'
    return ('deferred', 'a comment on the thread was edited since its recheck') if now != before else (None, None)


def resolve_settled(repo, pr, led, review, login, persist):
    """Resolve each thread ledger.py's resolves_left(review) names, with no reply of ours, as its review is posted: once
    per review, while the guards settle_why() reads afresh pass, and the thread and the PR read again just before
    (thread_now()). Returns the review's marks in receipts.resolved."""
    marks = review['receipts'].setdefault('resolved', [])
    want = resolves_left(review)
    if not want:
        return marks
    snap = snapshot(repo, pr, login, receipted(led))
    head, shut = head_if_open(repo, pr)
    roots, by_id = thread_roots(snap), {f['id']: f for f in review['findings']}
    earlier = resolve_marks(led, skip=review)
    digests = {c['id']: c['digest'] for c in snap['comments'] if c['kind'] == 'review'}
    for seq, (fid, root) in enumerate(want, next_seq(led)):
        t = roots.get(root)
        state, why = settle_why(led, review, by_id.get(fid), root, t, snap, head, shut, earlier)
        if state is None:
            state, why = thread_now(t, review['head'], [[i, digests.get(i)] for i in t['commentIds']])
        mark = {'findingId': fid, 'commentId': root, 'state': state or 'sent', 'error': why, 'seq': seq}
        marks.append(mark)
        if state is None:
            # Stored before the mutation: a resolve not confirmed resolved is never tried again.
            persist()
            ok, err = resolve(t['threadId'])
            mark.update(state='resolved') if ok else mark.update(error=err)
    persist()
    return marks


def resolve_threads(repo, pr, led, review, want, login, persist):
    """Resolve each (finding, root comment, kind) thread of a published reply (an answer, or a fix note an older run
    staged) while the PR is open, its head is the review's, a published reply of ours is on it, nobody pushed back
    after the last one and no resolve mark holds it (mark_hold: this review's own, as resolve_settled() left it when the
    review was posted, and for a fix note another publication's too, as resolve_settled() reads them), marking each in
    receipts.resolved; one a mark holds is marked held."""
    if not want:
        return
    head, shut = head_if_open(repo, pr)
    public = pages(f'repos/{repo}/pulls/{pr}/comments')
    by_root = {t['commentIds'][0]: t for t in threads(repo, pr) if t['commentIds']}
    known, marks, fixes = answered_ids(led), review['receipts'].setdefault('resolved', []), repairs(led)
    bodies = {c['id']: c.get('body') or '' for c in public}
    own = {(m['findingId'], m['commentId']): m for m in marks}
    # Not for an answer: a concession may answer a finding that stood again since, which an earlier resolve never holds.
    earlier = resolve_marks(led, skip=review)
    for seq, (f, root, kind) in enumerate(want, next_seq(led)):
        t = by_root.get(root)
        replies = live_thread(public, root)
        fix = fixes.get((f['id'], root))
        held = t and not t['resolved'] and (
            mark_hold(own.get((f['id'], root)), t) or (kind == 'fixnote' and mark_hold(earlier.get((f['id'], root)), t)))
        # A repair's resolve reopened, left unconfirmed or held by an edit of its note is never resolved for an answer:
        # an older answer of ours does not stand in for the note.
        why = held or ('no review thread holds the comment' if not t else None if t['resolved'] else
                       (fix and (repair_hold(fix, t) or note_hold(fix, bodies))) or
                       (shut or f"the PR head moved to {head} since the review" if shut or head != review['head'] else
                        'no published reply of ours on the thread' if not any(c['id'] in known for c in replies) else
                        'new replies since our last one' if pushback(replies, known, login) else None))
        mark = {'findingId': f['id'], 'commentId': root, 'state': 'held' if held else 'deferred' if why else 'observed', 'error': why,
                'seq': seq}
        marks.append(mark)
        if t and not why and not t['resolved']:
            # Stored before the mutation: a resolve not confirmed resolved is never tried again.
            mark.update(state='sent')
            persist()
            ok, err = resolve(t['threadId'])
            mark.update(state='resolved') if ok else mark.update(error=err)


def declined(led, review, reason):
    review.update(status='declined', declineReason=reason)
    try:
        answers = answers_of(led, review) if 'answers' in review else []
    except Unusable:
        answers = []  # the review they answer never reached the PR: nothing of theirs stands on it
    for _, d in answers:
        d['answer']['outcome'] = 'rejected'


def match_roots(drafted, roots):
    """Comment ids by draft position for a review whose creation answer was lost, place (path, line) by place: a
    place one draft comment has takes its one live comment when that still reads as drafted. An edit and a
    replacement look alike, as does any comment on a shared place: unsure while a live comment is left on the
    place, deleted (None) once none is."""
    place = lambda x: (x.get('path'), x.get('line'))  # noqa: E731
    ids, unsure = [None] * len(drafted), set()
    for p in {place(c) for c in drafted}:
        ks = [k for k, c in enumerate(drafted) if place(c) == p]
        live = [r for r in roots if place(r) == p]
        if len(ks) == 1 and len(live) == 1 and digest(live[0].get('body')) == live_digest(drafted[ks[0]]['body']):
            ids[ks[0]] = live[0]['id']
        elif live:
            unsure |= set(ks)
    return ids, unsure


def submitted(repo, pr, led, review, state, login, persist):
    """A pending review the human submitted: what survived of it becomes the record, then its threads resolve."""
    rec = review['receipts']
    got = rec['review']
    comments = review_comments(repo, pr, got['reviewId'])
    by_id = {f['id']: f for f in owner_of(led, review)['findings']}
    unsure = set()
    if got.get('commentIds') is None:
        got['commentIds'], unsure = match_roots(review['draft']['comments'], [c for c in comments.values() if not c.get('in_reply_to_id')])
    ids = []
    for k, (c, cid) in enumerate(zip(review['draft']['comments'], got['commentIds'])):
        f, live = by_id[c['findingId']], comments.get(cid)
        if k in unsure:
            pass  # which comment is its is unknown: the finding stands as it was, with no thread of ours
        elif live is None:
            f['status'] = 'dropped'
        else:
            f['commentId'] = cid
            # A finding raised again keeps the claim the PR shows: its new comment restates the human's edit.
            if digest(live.get('body')) != live_digest(c['body']) or f.get('published'):
                f['published'] = live.get('body')
        ids.append(live and cid)
    inline = {c['findingId'] for c in review['draft']['comments']}
    for c in review['draft'].get('moved', []):
        if c['findingId'] not in inline:
            # Raised again in the body: it has no thread now, and its old one keeps the repair that resolved it.
            by_id[c['findingId']]['commentId'] = None
    got.update(commentIds=ids, submitted=state, event=EVENT.get(state))
    review['status'] = 'posted'
    want = []
    for e in rec.get('staged', []):
        refresh(e, comments, True, sent_digest(led, review, e))
        f = by_id.get(e['findingId'])
        if e['kind'] == 'answer' and f:
            a = next((d['answer'] for d in reversed(f.get('disputes', [])) if (d.get('answer') or {}).get('digest') == e['digest']), None)
            if a and e['state'] in ('published', 'edited', 'rejected', 'lost', 'skipped'):
                a['outcome'] = e['state']
                if e['state'] == 'edited':
                    a['published'] = e['published']
                elif e['state'] == 'published' and a.get('status'):
                    # Only a concession the PR shows as drafted withdraws its finding.
                    f['status'] = a['status']
        # A concession, or a fix note an older run staged.
        if f and e['state'] == 'published' and e['resolve']:
            want.append((f, e['commentId'], e['kind']))
    resolve_threads(repo, pr, led, review, want, login, persist)


def sync(repo, pr, led, persist):
    """Settle every drafted or uncertain pending review of ours from GitHub; the ledger is stored on a change."""
    out, login = [], None

    def me():
        nonlocal login
        login = login or gh_json('api', 'user')['login']
        return login

    for review, _ in list(publications(led)):
        got = review['receipts'].get('review') or {}
        if review['status'] not in ONLINE:
            continue
        if not got.get('reviewId'):
            found, _ = find_ours(repo, pr, review, me())
            if len(found) != 1:
                out.append({'head': review['head'], 'status': review['status'], 'error': f'{len(found)} reviews carry its marker'})
                continue
            got.update(reviewId=found[0]['id'], nodeId=found[0].get('node_id'))
            persist()
        code, state, err = review_state(repo, pr, got['reviewId'])
        if code != 0 and 'HTTP 404' in err:
            declined(led, review, 'deleted on GitHub before it was submitted')
            persist()
        elif state is None:
            raise Unusable(f"review {got['reviewId']} unreadable: {err.strip()[:200]}")
        elif state != 'PENDING':
            submitted(repo, pr, led, review, state, me(), persist)
            persist()
        elif review.get('publish') == 'auto' and got.get('verified'):
            # The run that made it pending is gone: only the human may submit it now; an unverified one is left for
            # --auto to recover by its marker.
            hand_over(review, "the submit's outcome is unknown" if got.get('submitIntent') else EARLIER)
            persist()
        out.append({'head': review['head'], 'status': review['status'], 'event': got.get('event') if review['status'] == 'posted' else None})
    return out


EARLIER = 'an earlier run left it pending, open to changes since'


def reconcile(repo, pr, led):
    """Bring the last review's findings to the PR as it reads now, before a recheck judges them: an inline comment of
    ours edited since our receipts placed it stands with the text published, a deleted one drops its standing finding.
    A settled one (a resolve due, which resolve_settled() sends only for the root text its recheck judged) takes an edit
    only: a deleted root leaves no thread to resolve. The whole listing is read first, so one that cannot be read
    refuses rather than reading as a deletion.
    Review bodies are not reconciled: a finding moved into one keeps its recorded text, and holder() holds it from --auto
    once that body reads otherwise; one no receipt places stays as it is, always held."""
    rev = last(led)
    placed = [(f, at) for f in (rev or {}).get('findings', [])
              for at in [published_at(led, f)] if at and at[0] == 'review']
    if not placed:
        return []
    live = {c['id']: c for c in pages(f'repos/{repo}/pulls/{pr}/comments')}
    out = []
    for f, (_, cid, want) in placed:
        c = live.get(cid)
        if c is None and f['status'] not in OPEN:
            continue
        if c is None:
            f['status'] = 'dropped'
        elif digest(c.get('body')) != want:
            f['published'] = c.get('body')
        else:
            continue
        out.append({'findingId': f['id'], 'commentId': cid, 'change': 'deleted' if c is None else 'edited'})
    return out


def raised_again(review):
    """The findings `review`'s draft states on a new comment that still hold an earlier thread of ours: raised again,
    as the recheck found that thread resolved."""
    drafted = {c.get('findingId') for c in [*review['draft']['comments'], *review['draft'].get('moved', [])]}
    return [f for f in review['findings'] if f['id'] in drafted and f.get('commentId') is not None]


def reopened_text(repo, pr, review):
    """Why an auto post of `review` must go to the human because a finding it raises again has its earlier thread open
    again, read just before the submit: reopened since the recheck read it, so that thread states it already; or ''."""
    again = raised_again(review)
    roots = thread_roots({'threads': threads(repo, pr)}) if again else {}
    reopened = [f['id'] for f in again if (roots.get(f['commentId']) or {}).get('resolved') is False]
    return reopened and f"findings raised again whose earlier thread was reopened since ({', '.join(reopened)})"


def stale_text(repo, pr, led, login):
    """Why an auto post must go to the human because standing findings its recheck judged no longer read on the PR as
    the ledger holds them (ledger.py's stale), or ''."""
    rev = last(led)
    if not rev or not any(f['status'] in OPEN for f in rev.get('findings', [])):
        return ''
    held = stale(led, snapshot(repo, pr, login, receipted(led)))
    return held and f"standing findings whose text the PR no longer shows as judged ({', '.join(f'{i} {w}' for i, w in held)})"


def review_state(repo, pr, rid):
    """(exit code, state or None when unread, stderr) of one of our reviews on GitHub."""
    code, text, err = attempt('gh', 'api', f"repos/{repo}/pulls/{pr}/reviews/{rid}")
    try:
        return code, json.loads(text).get('state') if code == 0 else None, err
    except ValueError:
        return code, None, err


def hand_over(review, why):
    """Leave an auto review pending on GitHub for the human, who finishes it like any draft: nothing is sent again."""
    review.update(publish='draft', status='drafted')
    review['receipts']['review']['handedOver'] = why


def submit(repo, pr, review, event, persist):
    """Submit the pending review with its event, once: the intent is stored first, and only a read-back no longer
    PENDING shows it went through. Returns that state, or None."""
    got = review['receipts']['review']
    got['submitIntent'] = event
    persist()
    attempt('gh', 'api', '--method', 'POST', f"repos/{repo}/pulls/{pr}/reviews/{got['reviewId']}/events", '--input', '-',
            input=json.dumps({'event': event}))
    state = review_state(repo, pr, got['reviewId'])[1]
    return state if state not in (None, 'PENDING') else None


def publish_auto(repo, pr, led, review, event, login, recovering, persist, hold=''):
    """The draft's pending review and its resolves (resolve_settled), submitted with its event; handed to the human
    instead when its text is held (`hold`, why), the head moved or an earlier run left it pending before the submit, or
    when the submit's outcome cannot be read."""
    rec = review['receipts']
    review['publish'] = 'auto'
    answers = open_answers(review['findings'])
    if answers and not any(a.get('auto') for a in review.get('answerPublications', [])):
        # Stored with the review's send intent, so a relaunch after it lands never appends a second bundle.
        add_answers(review, review['head'], answers, auto=True)
    # Only the human sees a pending review: one an earlier run left may have been changed since.
    earlier = bool((rec.get('review') or {}).get('sent'))
    if not publish_review(repo, pr, review, login, recovering, persist):
        if not rec['review'].get('sent'):
            return {'status': 'failed', 'review': rec['review'], 'staged': rec.get('staged', []), 'resolved': rec.get('resolved', [])}
        review['status'] = 'uncertain'
        persist()
        return {'status': 'uncertain', 'review': rec['review'], 'staged': rec.get('staged', []), 'resolved': rec.get('resolved', [])}
    review['status'] = 'drafted'
    persist()
    # Resolved whatever becomes of the review: handed over, submitted, or deleted by the human.
    resolve_settled(repo, pr, led, review, login, persist)
    why = ('the PR head moved before the submit' if recovering or pr_head(repo, pr) != review['head'] else
           EARLIER if earlier else None)
    # Held text goes to the human, and is named first; a reopen is read last, closest to the submit.
    why = '; '.join(x for x in (hold, why, not recovering and reopened_text(repo, pr, review)) if x)
    if not why:
        state = submit(repo, pr, review, event, persist)
        if state:
            submitted(repo, pr, led, review, state, login, persist)
        else:
            why = "the submit's outcome is unknown"
    if why:
        hand_over(review, why)
    persist()
    return {'status': review['status'], 'review': rec['review'], 'staged': rec.get('staged', []),
            'resolved': rec.get('resolved', []), **({'handedOver': why} if why else {})}


def publish_draft(repo, pr, led, review, login, recovering, persist):
    rec = review['receipts']
    review['publish'] = 'draft'
    ok = publish_review(repo, pr, review, login, recovering, persist)
    if not ok and not rec['review'].get('sent'):
        return {'status': 'failed', 'review': rec['review'], 'staged': rec.get('staged', []), 'resolved': rec.get('resolved', [])}
    if ok:
        # Resolved once the review is on GitHub, whatever the human then does with it; after a push, deferred. Stored
        # drafted first, so a run that dies before its resolves leaves them to a rerun (ledger.py's resolves_left).
        review['status'] = 'drafted'
        persist()
        resolve_settled(repo, pr, led, review, login, persist)
    # After a push the review is only found again: answers judged on the old head are not added to it.
    staged = stage(repo, pr, led, review, login, persist) if ok and not recovering else rec.get('staged', [])
    review['status'] = 'drafted' if ok else 'uncertain'
    persist()
    done = ok and not any(e['state'] in ('sent', 'uncertain') for e in staged)
    return {'status': 'drafted' if done else 'partial' if ok else 'uncertain', 'review': rec['review'], 'staged': staged,
            'resolved': rec.get('resolved', [])}


def read_manifest(path, head):
    """--fixed FILE: {"reviewedHead": SHA, "findings": [{id, claimDigest, verdict, checkedSha, note, evidence}]}, each
    row a fix check that verified its finding's repair on `head`."""
    try:
        m = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError) as e:
        raise Unusable(f'--fixed {path} unreadable: {e}')
    if not isinstance(m, dict):
        m = {}
    rows = m.get('findings')
    if not FULL_SHA.match(str(m.get('reviewedHead'))) or not isinstance(rows, list) or not rows:
        raise Unusable('--fixed needs {"reviewedHead": SHA, "findings": [...]} with at least one finding')
    ids = [r.get('id') for r in rows if isinstance(r, dict) and isinstance(r.get('id'), str) and r['id']]
    if len(ids) != len(rows) or len(set(ids)) != len(ids):
        raise Unusable('--fixed names a finding twice, or a row that is not an object with an id')
    for r in rows:
        note = r.get('note')
        why = (f"its fix check is {r.get('verdict')!r}, not 'verified'" if r.get('verdict') != 'verified' else
               f"its fix check judged {r.get('checkedSha')}, not the expected head" if r.get('checkedSha') != head else
               'it names no claimDigest' if not r.get('claimDigest') else
               'its note is not one nonempty line' if not isinstance(note, str) or not note.strip() or '\n' in note.strip() else
               f"its evidence {r.get('evidence')!r} is not a file" if not isinstance(r.get('evidence'), str) or not Path(r['evidence']).is_file()
               else None) or attribution.refusal('its note', note.strip())
        if why:
            raise Unusable(f"{r['id']}: {why}")
    return m


def fix_body(head, note):
    return f'Fixed in {head[:12]}: {note.strip()}'


def our_pending(repo, pr, led, login):
    return any(p['status'] in ONLINE for p, _ in publications(led)) or any(
        r.get('state') == 'PENDING' and (r.get('user') or {}).get('login') == login for r in pages(f'repos/{repo}/pulls/{pr}/reviews'))


def note_reply(snap, x):
    """Our note as the PR shows it: by its recorded id, else the one reply of ours on its thread carrying its text."""
    replies = [c for c in snap['comments'] if c['kind'] == 'review' and c['inReplyTo'] == x['commentId']]
    if x['replyId']:
        return next((c for c in replies if c['id'] == x['replyId']), None)
    hits = [c for c in replies if c['id'] not in x['before'] and c['author'] == snap['viewer'] and ledger_digest(c['body']) == read_digest(x['body'])]
    return hits[0] if len(hits) == 1 else None


def unfit(repo, pr, led, f, want, head, login):
    """(snapshot, why f's thread may not take a note or a resolve now, or None), read afresh: the root and claim as
    the fix check judged them (`want`, its claim digest), no pushback since our last answer, the PR open on the repaired
    head."""
    snap = snapshot(repo, pr, login, receipted(led))
    t = thread_roots(snap).get(f.get('commentId'))
    at, shut = head_if_open(repo, pr)
    return snap, (shut or holder(led, snap)(f) or
                  ('the claim changed since its fix check' if ledger_digest(claim(f)) != want else
                   'no review thread holds the comment' if not t else
                   f'the PR head moved to {at} since the repair' if at != head else None))


def send_note(repo, pr, x, persist):
    # Stored before the POST, so a run that dies in it only looks for the note afterwards, never sends it twice.
    x.update(state='sent', error='sent; not confirmed')
    persist()
    code, out, err = attempt('gh', 'api', '--method', 'POST', f"repos/{repo}/pulls/{pr}/comments/{x['commentId']}/replies",
                             '--input', '-', input=json.dumps({'body': x['body']}))
    try:
        x['replyId'] = json.loads(out)['id'] if code == 0 else None
    except (ValueError, KeyError, TypeError):
        x['replyId'] = None
    if code:
        x['error'] = (err or out).strip()[:300] or 'no reply id in the answer'


def settle_note(repo, pr, led, f, x, row, head, login, persist):
    """Read the note back, then resolve its thread while it still stands as the note answered it and this run's fix
    check (`row`, on `head`) judged that same claim: a note never acknowledges a reply, an edit or a push it was not
    sent against."""
    snap, why = unfit(repo, pr, led, f, x['claimDigest'], head, login)
    c = note_reply(snap, x)
    if x['state'] in ('sent', 'uncertain'):
        if c and ledger_digest(c['body']) == read_digest(x['body']):
            x.update(state='published', replyId=c['id'], error=None)
        else:
            x.update(state='uncertain', error=x['error'] if x['error'] != 'sent; not confirmed' else 'not read back on the thread')
            persist()
            return
    t = thread_roots(snap).get(x['commentId'])
    if t and t['resolved']:
        x.update(resolve='observed', error=None)
        persist()
        return
    why = (why or ('the claim changed since its fix check' if row['claimDigest'] != x['claimDigest'] else
                   note_hold(x, {c['id']: c['body']} if c else {})))
    if why:
        x.update(resolve='deferred', error=why)
        persist()
        return
    # Stored before the mutation: a resolve not confirmed resolved is never tried again. resolveCheck is the fix check
    # the resolve stands on, kept with the note's own head and evidence.
    x.update(resolve='sent', error=None, resolveCheck={'head': head, 'evidence': row['evidence']})
    persist()
    ok, err = resolve(t['threadId'])
    x.update(resolve='resolved') if ok else x.update(error=err)
    persist()


def fix_notes(repo, pr, led, m, head, persist, launch=None):
    """A fix note and a resolve on each repaired finding's thread of the last review, which must be the one submitted on
    the reviewed head; per finding, one record across runs and heads (ledger.py's repairs). Each send and each resolve
    reads the PR afresh first."""
    rev = submitted_last(led, m['reviewedHead'])
    at, shut = head_if_open(repo, pr)
    # A closed PR or moved head still reads back and reports what earlier runs left; settle_note's fresh read then
    # sends and resolves nothing.
    stop = shut or (f'the PR head moved to {at}; the repair was checked on {head}' if at != head else None)
    login = gh_json('api', 'user')['login']
    by_id, fixes, out, settled = {f['id']: f for f in rev['findings']}, repairs(led), [], None
    for row in m['findings']:
        f = by_id.get(row['id'])
        x = f and fixes.get((f['id'], f.get('commentId')))
        if x and x['resolve'] in ('sent', *SETTLED):
            # Nothing is sent for these: one read of the PR serves them all.
            settled = settled or thread_roots({'threads': threads(repo, pr)})
            t = settled.get(x['commentId'])
            why = repair_hold(x, t) or (None if t else 'no review thread holds the comment')
            out.append({**receipt(x), 'state': 'held', 'error': why} if why else receipt(x))
            continue
        if not x:
            root = f and f.get('commentId')
            why = stop or ('not a finding of the last review' if not f else 'not standing' if f['status'] not in OPEN else
                           'no thread: it stands in the review body' if root is None else None)
            if not why:
                snap, why = unfit(repo, pr, led, f, row['claimDigest'], head, login)
                t = thread_roots(snap).get(root)
                why = why or ('its thread is resolved' if t['resolved'] else
                              'a pending review of ours is open on the PR' if our_pending(repo, pr, led, login) else None)
            if why:
                out.append({'findingId': row['id'], 'commentId': root, 'state': 'skipped', 'replyId': None, 'resolve': None, 'error': why})
                continue
            body = fix_body(head, row['note'])
            # evidence: the fix check the note stands on, kept for audit.
            x = {'findingId': f['id'], 'commentId': root, 'head': head, 'claimDigest': row['claimDigest'], 'evidence': row['evidence'],
                 'body': body, 'digest': ledger_digest(body), 'before': t['commentIds'], 'state': 'sent', 'replyId': None,
                 'resolve': None, 'error': None}
            rev.setdefault('repairs', []).append(x)
            send_note(repo, pr, x, persist)
        settle_note(repo, pr, led, f, x, row, head, login, persist)
        out.append(receipt(x))
    if launch and launch not in rev.setdefault('fixedLaunches', []):
        rev['fixedLaunches'].append(launch)
        persist()
    done = all(r['resolve'] in SETTLED and r['state'] == 'published' for r in out)
    return {'status': 'repaired' if done else 'partial', 'repairs': out}


def receipt(x):
    return {k: x[k] for k in ('findingId', 'commentId', 'state', 'replyId', 'resolve', 'error')}


def first_line_unchecked(review):
    """Body entries whose first line, all the body shows of them, no check verified states the problem in full; an
    inline comment shows whole."""
    return [f"{c['path']}:{c['line']}" for c in review['draft'].get('moved', []) if c.get('firstLineUnchecked')]


def collect(argv):
    p = Parser(prog='post.py')
    p.add_argument('--pr', type=int, required=True)
    p.add_argument('--expected-head')
    p.add_argument('--repo')
    p.add_argument('--auto', action='store_true')
    p.add_argument('--defer-answers', action='store_true')
    p.add_argument('--sync', action='store_true')
    p.add_argument('--fixed')
    p.add_argument('--launch')
    a = p.parse_args(argv)
    if a.launch and not a.fixed:
        raise Unusable('--launch goes with --fixed')
    if a.fixed and (a.auto or a.sync or a.defer_answers):
        raise Unusable('--fixed takes only --pr, --repo and --expected-head')
    if a.sync and (a.auto or a.expected_head):
        raise Unusable('--sync takes only --pr and --repo')
    if not a.sync and not FULL_SHA.match(a.expected_head or ''):
        raise Unusable('--expected-head must be a full SHA')
    if a.defer_answers and not a.auto:
        raise Unusable('--defer-answers goes with --auto')
    repo = repo_of(a.repo)
    path = ledger_path(repo, a.pr)
    with locked(path):
        led = load(path, repo, a.pr)
        persist = lambda: store(path, led)  # noqa: E731
        if a.sync:
            return {'status': 'synced', 'reviews': sync(repo, a.pr, led, persist)}
        mine = lambda p, r: p['head'] == a.expected_head and (p is r or not a.auto)  # noqa: E731
        online = [p for p, r in publications(led) if mine(p, r) and p['status'] in ONLINE]
        # What the human already submitted or deleted on GitHub is recorded first: it is no longer a draft.
        sync(repo, a.pr, led, persist)
        if a.fixed:
            return fix_notes(repo, a.pr, led, read_manifest(a.fixed, a.expected_head), a.expected_head, persist, a.launch)
        todo = [p for p, r in publications(led) if mine(p, r) and p['status'] in UNSETTLED]
        if not todo:
            done = [p for p in online if p['status'] in ('posted', 'declined')]
            if done:
                # The human finished it since an earlier run made it pending: nothing is left to post.
                return {'status': done[-1]['status'], 'review': done[-1]['receipts'].get('review'),
                        'resolved': done[-1]['receipts'].get('resolved', []), 'firstLineUnchecked': []}
            raise Unusable(f'no pending draft for {a.expected_head} on the ledger')
        review = todo[-1]
        unchecked = first_line_unchecked(review)
        handed = (review['receipts'].get('review') or {}).get('handedOver')
        if a.auto and handed:
            if review['status'] == 'drafted' and resolves_left(review):
                # A run that died before its resolves left the review to be handed over: they are made all the same.
                resolve_settled(repo, a.pr, led, review, gh_json('api', 'user')['login'], persist)
            return {'status': review['status'], 'review': review['receipts']['review'], 'handedOver': handed,
                    'resolved': review['receipts'].get('resolved', []), 'firstLineUnchecked': unchecked}
        mode = 'auto' if a.auto else 'draft'
        if review.get('publish', mode) != mode:
            raise Unusable(f"the draft was published {'with' if review['publish'] == 'auto' else 'without'} --auto: finish it the same way")
        event = review['draft']['event']
        if a.auto and event == 'APPROVE':
            raise Unusable('auto-post never approves; publish it without --auto for the human to submit')
        # Read from the saved draft, which never changes, so every run and retry holds the same text.
        hold = f"comments whose first line no check verified ({', '.join(unchecked)})" if unchecked else ''
        rec = review['receipts']
        sent = bool((rec.get('review') or {}).get('sent')) and not (rec.get('review') or {}).get('verified')
        head = pr_head(repo, a.pr)
        # After a push only a sent-unverified review is touched, and only to find it by its marker: never POSTed again.
        recovering = head != a.expected_head
        if recovering and not sent:
            raise Unusable(f'the PR head moved to {head}; the draft reviewed {a.expected_head}')
        login = gh_json('api', 'user')['login']
        if not a.auto:
            return {**publish_draft(repo, a.pr, led, review, login, recovering, persist), 'firstLineUnchecked': unchecked}
        if not recovering:  # recovery hands the review to the human whatever its text
            hold = '; '.join(x for x in (hold, stale_text(repo, a.pr, led, login)) if x)
        out = {**publish_auto(repo, a.pr, led, review, event, login, recovering, persist, hold), 'firstLineUnchecked': unchecked}
        answers = [p for p in review.get('answerPublications', []) if p.get('auto') and p['status'] in DRAFTS]
        if answers and review['status'] == 'posted' and not recovering:
            out['answers'] = ({'status': 'deferred'} if a.defer_answers else
                              publish_draft(repo, a.pr, led, answers[-1], login, False, persist))
        return out


def main(argv):
    try:
        out = collect(argv)
    except Unusable as e:
        print(json.dumps({'error': str(e)}))
        return 2
    print(json.dumps(out))
    done = out['status'] in ('posted', 'declined', 'drafted', 'synced', 'repaired') and 'handedOver' not in out
    return 0 if done and ('answers' not in out or out['answers']['status'] in ('drafted', 'deferred')) else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
