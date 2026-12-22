#!/usr/bin/env python3
"""Tick CodeRabbit's "Trigger review" box on PR N when it skipped HEAD for a manual review,
or, with --request, ask it to review once its rate limit on HEAD has reset, when no tick asked for a skipped HEAD, when
its review of HEAD failed, or, with a full review, when it skipped HEAD with no files to review.

  coderabbit_trigger.py --pr N --head SHA [--request [--not-before ISO]] [--repo OWNER/NAME]

A repository below CodeRabbit's open-source threshold gets, on each push, a
CodeRabbit status "Review skipped: manual review required ...", or a skipped check
run titled so, or one whose summary comment holds an unticked "Trigger review" box
or says the repository gets no automatic reviews, read as harvest.py reads them;
ticking the box starts the review.
Run from the PR checkout; PR N is --repo's, else the checkout's one repository
(facts.bind_repo). The outcome:

  ticked    the box was unticked; the comment was edited to tick it and read back
  already   the box is already ticked
  notSkipped  CodeRabbit's newest status or check run on SHA is not that skip,
            cannot be told (undated, or a tie that reads differently), or SHA is
            not PR N's head: nothing to do
  failed    the edit failed, its read-back disagrees, or not exactly one
            CodeRabbit comment holds the box; detail says which

With --request, CodeRabbit is read as harvest.py reads it, and a rate-limit
notice leaves no box to tick (CodeRabbit's docs: comment `@coderabbitai review`
after the reset); nor does a manual-review skip whose summary lost its box, or
whose tick failed (#274), nor a review of HEAD that failed (#499), nor a check
run skipped as "No files to review" (#577), such as on a merge of the base whose
net diff CodeRabbit reviewed on an earlier head. That skip is asked with
`@coderabbitai full review`, every other request with `@coderabbitai review`:
CodeRabbit's docs make `review` incremental, from the last reviewed commit, and
`full review` review every file of the PR again. A limit after a `full review`
ask, the newest ask since the head event (any, when that time is unknown), is
retried with `full review` too. The outcome:

  requested   it is limited on HEAD and its reset plus a minute has passed, it
              skipped HEAD for a manual review and no box is ticked, its
              review of HEAD failed, or it found no files to review on HEAD;
              the comment was posted and read back
  already     such a comment (the same body) was posted at or after the reset,
              or, on a skip or a failed review, at or after the head event
              (harvest.py's), or on a manual-review skip the box is ticked
  notDue      the reset plus a minute is still ahead (retryAt), or no reset
              time can be read (retryAt null) and no --not-before stands in:
              nothing posted

--not-before, the caller's own deadline for this limit (pr-babysit's: an hour
after its last request, or after it first saw a limit with no reset time),
moves the reset later, never earlier: a request is posted only once both have
passed, and only one posted at or after both counts as already.

A limited head also takes its turn among this host's launches that share the
repository owner's allowance (coderabbit_turn.py, #664): the call registers
the wait in the owner's record, and the request is posted only once the
record gives this PR the turn, the record's lock held from that read to the
comment's read-back, and each gh command under it given what is left of
BUDGET seconds. A limited line adds again, the time the record gives this PR
to ask: notDue when it is still ahead, whether the reset, --not-before or
another PR's turn holds it, and the next one on requested and already.
  notLimited  the PR is not open, SHA is not its head (both read again just
              before posting), or CodeRabbit is neither rate-limited on it,
              skipped it for a manual review or with no files to review, nor
              failed its review
  failed      a read before the post, the post or its read-back failed, the
              owner's record did not read, was not written or stayed locked
              for LOCK_WAIT seconds, or on a skip or a failed review a
              standing comment cannot be placed against an unknown head
              event time

and the line adds retryAt, the reset it read, null when it read none. A failed
line adds phase: `read` when it failed before the POST, so nothing was posted;
`post` when the POST or its read-back failed, so the comment may stand.

detail names the comment ("comment N") on ticked, already and requested, and
commentId is its id there; at is the UTC time the script finished, or the
request comment's time on requested and already. stdout ends with one JSON line
{outcome, detail, at, commentId?, seal} (seal: facts.sealed). Exit 2 with {"error": ...} when the arguments are wrong or
GitHub's answer cannot be read (with --request, a read that fails before the POST is a failed line instead). A rerun
after a lost line reports `already`.
"""

import json
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import coderabbit_turn as turn  # noqa: E402
import facts  # noqa: E402
from facts import FULL_SHA, NOT_STARTED, Parser, Unusable, attempt, bind_repo, locked, report, write_record  # noqa: E402
from harvest import CR_TRIGGER_BOX as BOX, coderabbit, gh_json, observe, pages, stamp  # noqa: E402

SKIP = 'review skipped: manual review required'
NO_FILES = 'check run skipped: no files to review'
REQUEST = '@coderabbitai review'
FULL_REQUEST = '@coderabbitai full review'
# Seconds a limited request waits for the owner's turn record, and its gh commands under that lock may take in all:
# BUDGET is under coderabbit_turn.GRACE, which a claim whose POST was cut short blocks beyond its hour.
LOCK_WAIT = 60
BUDGET = 60


class Failed(Exception):
    def __init__(self, why, phase='post'):
        super().__init__(why)
        self.phase = phase


def clock():
    return datetime.now(timezone.utc).replace(microsecond=0)


def utc(text):
    """Whether TEXT is a real UTC time written as GitHub writes one."""
    try:
        turn.parsed(text)
    except ValueError:
        return False
    return True


def on_comment(outcome, c, **members):
    """OUTCOME naming comment C: detail "comment N" unless MEMBERS give one, and commentId."""
    return {'outcome': outcome, 'detail': f"comment {c['id']}", 'commentId': c['id'], **members}


def full(body):
    """The receipt member naming a full-review ask, which the workflow records as the command it sent."""
    return {'full': True} if body == FULL_REQUEST else {}


def by_coderabbit(c):
    return 'coderabbit' in ((c.get('user') or {}).get('login') or '').lower()


def state_of(cr):
    return f"CodeRabbit is {cr['state']}{'/' + cr['kind'] if cr['kind'] else ''}"


def skipped(cr, prefix):
    """Whether harvest.py's reading CR is a skip whose reason starts with PREFIX."""
    return (cr['state'], cr['kind']) == ('settled', 'skipped') and cr['reason'].lower().startswith(prefix)


def manual_skip(pr, head):
    """(None, the PR's comments) when HEAD is PR N's head and CodeRabbit's newest status or check run on it is the
    manual-review skip, (why not, None) otherwise."""
    if gh_json('api', f'repos/{{owner}}/{{repo}}/pulls/{pr}')['head']['sha'] != head:
        return f'{head[:9]} is not the head of PR {pr}', None
    statuses = pages(f'repos/{{owner}}/{{repo}}/commits/{head}/statuses')
    checks = pages(f'repos/{{owner}}/{{repo}}/commits/{head}/check-runs', 'check_runs')
    comments = pages(f'repos/{{owner}}/{{repo}}/issues/{pr}/comments')
    # No head event: a SHA-less notice newer than the status or run cannot be placed, and reads unknown.
    cr = coderabbit(head, statuses, checks, comments, None)
    if not skipped(cr, SKIP):
        return f"{state_of(cr)}: {cr['reason']}", None
    return None, comments


def trigger(pr, head):
    why, comments = manual_skip(pr, head)
    if why:
        return {'outcome': 'notSkipped', 'detail': why}
    holders = [c for c in comments if by_coderabbit(c) and len(BOX.findall(c.get('body') or '')) == 1]
    if len(holders) != 1:
        raise Failed(f'{len(holders)} CodeRabbit comments hold one Trigger review box, not 1')
    c = holders[0]
    if BOX.search(c['body'])['mark'] != ' ':
        return on_comment('already', c)
    body = BOX.sub(lambda m: f"{m['pre']}x{m['post']}", c['body'])
    path = f'repos/{{owner}}/{{repo}}/issues/comments/{c["id"]}'
    # On stdin: a long summary comment can pass the kernel's 128 KiB limit on one argument.
    code, out, err = attempt('gh', 'api', '-X', 'PATCH', path, '--input', '-', input=json.dumps({'body': body}))
    if code:
        raise Failed(f'gh api {path}: {err.strip() or f"exit {code}"}')
    try:
        m = BOX.search(json.loads(out).get('body') or '')
    except (ValueError, AttributeError):
        m = None
    if not m or m['mark'] == ' ':
        raise Failed(f'comment {c["id"]} reads back without the box ticked')
    return on_comment('ticked', c)


def pull_at(pr, head):
    """(PR N's pull object, None) when it is open at HEAD, else (it, why not)."""
    pull = gh_json('api', f'repos/{{owner}}/{{repo}}/pulls/{pr}')
    if pull['state'] != 'open' or pull['head']['sha'] != head:
        return pull, f"PR {pr} is {pull['state']} at {pull['head']['sha'][:9]}, not open at {head[:9]}"
    return pull, None


def unopened(pr, head):
    """None when PR N is open at HEAD, else why not."""
    return pull_at(pr, head)[1]


def unasked(repo, pr, head, not_before=None):
    """(None, (the comment body, the retryAt member)) when a skip or a failed review is to be asked about now, else (the
    outcome, None), a rate limit's from limited(), which posts its own request; the rest only reads."""
    why = unopened(pr, head)
    if why:
        return {'outcome': 'notLimited', 'detail': why}, None
    seen = observe(repo, pr, ['coderabbit'], ['coderabbit'])
    cr = seen['bots'][0]
    if seen['headSha'] == head and skipped(cr, SKIP):
        return unasked_skip(pr, head, seen['headEventAt'])
    if seen['headSha'] == head and (cr['state'], cr['kind']) == ('settled', 'failed'):
        return unasked_skip(pr, head, seen['headEventAt'], box=False)
    if seen['headSha'] == head and skipped(cr, NO_FILES):
        return unasked_skip(pr, head, seen['headEventAt'], box=False, ask=FULL_REQUEST)
    if seen['headSha'] != head or (cr['state'], cr['kind']) != ('settled', 'limited'):
        return {'outcome': 'notLimited', 'detail': f"{state_of(cr)} on {seen['headSha'][:9]}: {cr['reason']}"}, None
    return limited(repo, pr, head, seen, not_before), None


@contextmanager
def budget(seconds):
    """Each gh command inside answers within what is left of SECONDS (facts.DEADLINE), so a hung one cannot hold a lock."""
    facts.DEADLINE = time.monotonic() + seconds
    try:
        yield
    finally:
        facts.DEADLINE = None


def limited(repo, pr, head, seen, not_before):
    """request()'s outcome on a head harvest.py's reading SEEN shows rate-limited: its turn taken from the owner's record
    and, when it has come, the request posted, all under that record's lock."""
    cr = seen['bots'][0]
    reset = {'retryAt': cr['retryAt']}
    reset_at, caller = stamp(cr['retryAt']), not_before and stamp(not_before)
    if not reset_at and not caller:
        return {'outcome': 'notDue', 'detail': cr['reason'], **reset}
    # Posted only a margin past the reset; a request at or after the reset already counts.
    window = max(t for t in (reset_at, caller) if t)
    due = max(t for t in (reset_at and reset_at + turn.MARGIN, caller) if t)
    now, key, path = stamp(seen['observedAt']), f'{repo}#{pr}', turn.record_path(repo)
    with locked(path, timeout=LOCK_WAIT), budget(BUDGET):
        record = turn.load(path)
        again = taken(path, record, key, head, due, now)
        if due > now:
            return {'outcome': 'notDue', 'detail': cr['reason'], **reset, 'again': turn.iso(again)}
        later = {'outcome': 'notDue', 'detail': f"{cr['reason']}; this host's launches ask in turn, this one after {turn.iso(again)}",
                 **reset, 'again': turn.iso(again)}
        claimed = record['asked'] and (record['asked']['key'], record['asked']['head'])
        # Another head's window: nothing of this PR's to read. Its own claim may be a request whose line was lost.
        if again > now and claimed != (key, head):
            return later
        comments = pages(f'repos/{{owner}}/{{repo}}/issues/{pr}/comments')
        ask = limited_ask(comments, seen['headEventAt'])
        asked = [c for c in comments if (c.get('body') or '').strip() == ask and stamp(c['created_at']) >= window]
        if asked:
            # One typed by hand, or a lost line's, spent the window too: the newest dates it.
            last = max(asked, key=lambda c: stamp(c['created_at']))
            if not record['asked'] or turn.parsed(record['asked']['at']) < stamp(last['created_at']):
                turn.claim(record, key, head, stamp(last['created_at']), last['id'])
            return on_comment('already', asked[0], at=asked[0]['created_at'], **full(ask), **reset, **turned(path, record, key, head, now))
        if again > now:
            return later
        # The reads above take a while: a PR closed or pushed meanwhile is not asked about.
        why = unopened(pr, head)
        if why:
            return {'outcome': 'notLimited', 'detail': why}
        # Claimed before the POST, at the time it is sent: one whose answer is lost is not asked over by the next PR in turn.
        before = record['asked']
        turn.claim(record, key, head, clock())
        turned(path, record, key, head, now)
        try:
            posted, back = post(pr, ask)
        except Failed as e:
            if e.phase == 'read':
                record['asked'] = before
                taken(path, record, key, head, due, now)
            raise
        try:
            turn.claim(record, key, head, stamp(back['created_at']), posted['id'])
            again = turned(path, record, key, head, now)
        except (Unusable, OSError) as e:
            raise Failed(f"comment {posted['id']} is posted, the turn record not written ({e})")
        return on_comment('requested', posted, at=back['created_at'], **full(ask), **reset, **again)


def taken(path, record, key, head, due, now):
    """KEY's turn by RECORD, its wait registered or refreshed as due at DUE and the record written."""
    again = turn.take(record, key, head, due, now)
    write_record(path, record)
    return again


def turned(path, record, key, head, now):
    """The again member once RECORD holds KEY's ask: the time it may ask next."""
    return {'again': turn.iso(taken(path, record, key, head, turn.spent_until(record['asked']), now))}


def limited_ask(comments, event_at):
    """The ask a limited head is retried with: FULL_REQUEST when the newest ask since EVENT_AT (any, when it is unknown)
    was one, as on a no-files skip an incremental retry meets the same skip, else REQUEST."""
    asks = [c for c in comments if (c.get('body') or '').strip() in (REQUEST, FULL_REQUEST)
            and (event_at is None or stamp(c['created_at']) >= stamp(event_at))]
    return FULL_REQUEST if asks and asks[-1]['body'].strip() == FULL_REQUEST else REQUEST


def unasked_skip(pr, head, event_at, box=True, ask=REQUEST):
    """unasked's answer on a manual-review skip: an ask stands when the box is ticked or an ASK comment follows the head
    event; on a failed review or a no-files skip (box False) only the comment counts, as a ticked box may be what started
    the review that failed, and none asks for a no-files skip again."""
    comments = pages(f'repos/{{owner}}/{{repo}}/issues/{pr}/comments')
    reset = {'retryAt': None}
    ticked = [c for c in comments if box and by_coderabbit(c) and any(m['mark'] != ' ' for m in BOX.finditer(c.get('body') or ''))]
    if ticked:
        c = ticked[0]
        return on_comment('already', c, detail=f"comment {c['id']} has its Trigger review box ticked", at=c['updated_at'], **reset), None
    standing = [c for c in comments if (c.get('body') or '').strip() == ask]
    if standing and event_at is None:
        raise Failed(f"the head event time is unknown, so comment {standing[-1]['id']} cannot be placed before or after it: nothing posted", 'read')
    # One at the head event's own second is taken as asked: a duplicate comment is the worse error here.
    asked = [c for c in standing if stamp(c['created_at']) >= stamp(event_at)]
    if asked:
        return on_comment('already', asked[0], at=asked[0]['created_at'], **full(ask), **reset), None
    why = unopened(pr, head)
    if why:
        return {'outcome': 'notLimited', 'detail': why}, None
    return None, (ask, reset)


def request(repo, pr, head, not_before=None):
    try:
        out, ask = unasked(repo, pr, head, not_before)
    except (Unusable, OSError) as e:
        raise Failed(str(e), 'read')
    if out:
        return out
    body, reset = ask
    posted, back = post(pr, body)
    return on_comment('requested', posted, at=back['created_at'], **full(body), **reset)


def post(pr, body):
    """BODY posted as a comment on PR N: (GitHub's answer to the POST, the comment as it reads back)."""
    path = f'repos/{{owner}}/{{repo}}/issues/{pr}/comments'
    code, out, err = sent = attempt('gh', 'api', '-X', 'POST', path, '-f', f'body={body}')
    if code:
        raise Failed(f'gh api {path}: {err.strip() or f"exit {code}"}', 'read' if sent == NOT_STARTED else 'post')
    try:
        posted = json.loads(out)
        back = gh_json('api', f"repos/{{owner}}/{{repo}}/issues/comments/{posted['id']}")
    except (ValueError, KeyError, TypeError, Unusable, OSError) as e:
        raise Failed(f'the posted request does not read back ({e})')
    if (back.get('body') or '').strip() != body:
        raise Failed(f"comment {posted['id']} reads back as another body")
    return posted, back


def collect(argv):
    p = Parser(prog='coderabbit_trigger.py')
    p.add_argument('--pr', type=int, required=True)
    p.add_argument('--head', required=True)
    p.add_argument('--request', action='store_true')
    p.add_argument('--not-before')
    p.add_argument('--repo')
    a = p.parse_args(argv)
    if not FULL_SHA.match(a.head):
        raise Unusable(f'not a full SHA: {a.head!r}')
    if a.not_before is not None and (not a.request or not utc(a.not_before)):
        raise Unusable(f'--not-before takes a UTC time like 2026-10-13T11:00:00Z, with --request: {a.not_before!r}')
    repo = bind_repo(a.repo)
    try:
        out = request(repo, a.pr, a.head, a.not_before) if a.request else trigger(a.pr, a.head)
    except Failed as e:
        out = {'outcome': 'failed', 'detail': str(e), **({'phase': e.phase} if a.request else {})}
    except (KeyError, TypeError, AttributeError) as e:
        raise Unusable(f'gh answered in a shape coderabbit_trigger.py does not read ({e!r})')
    if a.request:
        out = {'retryAt': None, **out}
    return {'at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), **out}


if __name__ == '__main__':
    sys.exit(report(collect, sys.argv[1:], seal=True))
