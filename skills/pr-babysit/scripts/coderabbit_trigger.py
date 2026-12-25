#!/usr/bin/env python3
"""Tick CodeRabbit's "Trigger review" box on PR N when it skipped HEAD for a manual review,
or, with --request, ask it to review once its rate limit on HEAD has reset, when no tick asked for a skipped HEAD, when
its review of HEAD failed, or, with a full review, when it skipped HEAD with no files to review.

  coderabbit_trigger.py --pr N --head SHA [--request [--not-before ISO] [--register]] [--repo OWNER/NAME]

A repository below CodeRabbit's open-source threshold gets, on each push, a
CodeRabbit status "Review skipped: manual review required ...", or a skipped check
run titled so, or one whose summary comment holds an unticked "Trigger review" box
or says the repository gets no automatic reviews, read as harvest.py reads them;
ticking the box starts the review.
Run from the PR checkout; PR N is --repo's, else the checkout's one repository
(facts.bind_repo). The outcome:

  ticked    the box was unticked; the comment was edited to tick it and read back
  already   the box is already ticked
  notDue    another PR's turn (below): nothing edited, and again is the time
            to call next
  notSkipped  CodeRabbit's newest status or check run on SHA is not that skip,
            cannot be told (undated, or a tie that reads differently), or SHA is
            not PR N's open head: nothing to do
  failed    a read or the edit failed, its read-back disagrees, not exactly
            one CodeRabbit comment holds the box, or the owner's turn record
            did not read, was not written or stayed locked; detail says which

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

Every ask, a tick included, goes by the turn record this host's launches
share for the repository owner's allowance (coderabbit_turn.py, #664): the
call registers the head in the owner's record, and the box is ticked or the
request posted only once the record gives this PR the turn, the record's lock
held from that read to the write's read-back for at most about LOCK_HELD
seconds. A limited head waits its turn; any other waits only while another PR
waits out a limit, and else asks at once. Each ask is recorded as the window's.
A head read here as closed, moved, reviewed or settled with nothing to ask gives
up its place, never the window an ask of it spent; one CodeRabbit is working on,
or whose state cannot be told, keeps it and holds no other back. A limited line adds again, the time the
record gives this PR to ask: notDue when it is still ahead, whether the reset,
--not-before or another PR's turn holds it, and the next one on requested and
already. Any other head's line adds again only on notDue.
  notLimited  the PR is not open, SHA is not its head (both read again just
              before posting), or CodeRabbit is neither rate-limited on it,
              skipped it for a manual review or with no files to review, nor
              failed its review
  failed      a read before the post, the post or its read-back failed, the
              owner's record did not read, was not written or stayed locked
              for LOCK_WAIT seconds, or on a skip or a failed review a
              standing comment cannot be placed against an unknown head
              event time

and the line adds retryAt, the reset it read, null when it read none.

--register, with --request, only registers the head: it joins the order or
refreshes its wait, and nothing is posted whatever is read, so a lost line of it
asked nothing. A head --request would ask about is answered notDue, its turn
come or not: again at or before at means --request may ask now, and no again
that nothing was registered, a limit having neither a reset nor --not-before.
notLimited and failed read as they do without it, phase always `read`.

A failed line, a tick's too, adds phase, what became of the write (the edit or
the POST):
  read     it was never sent: a read, the turn record or the budget failed
           first, and the same call may succeed later
  box      it was never sent: no one box is left to tick, which no retry mends;
           --request asks instead
  refused  GitHub answered it with a 4xx other than 408 (facts.refused), a rate
           limit's included: nothing was written, and the window is given back.
           A refused tick keeps the head's turn for --request, which may follow
           at once. A refused request gives up its place in the order, and again
           is an hour and a minute later: until then the caller does not ask,
           and then the head joins at the back
  post     it, its read-back or its record failed: it may stand, or does, and
           the window stays claimed

The whole script keeps within BUDGET seconds, the reads and the wait for the
record's lock included: no gh command, a write among them, starts past it, and
each is cut off at it, a cut-off write as phase `post`. A line that never came
back proves nothing by itself, but under --register.

detail names the comment ("comment N") on ticked, already and requested, and
commentId is its id there; at is the UTC time the script finished, or the
request comment's time on requested and already. stdout ends with one JSON line
{outcome, detail, at, commentId?, seal} (seal: facts.sealed). Exit 2 with {"error": ...} when the arguments are wrong or
name no repository: nothing was read or sent. A rerun after a lost line reports `already`.
"""

import errno
import json
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import coderabbit_turn as turn  # noqa: E402
import facts  # noqa: E402
from facts import FULL_SHA, NOT_STARTED, OutOfTime, Parser, Unusable, attempt, bind_repo, locked, refused, report, write_record  # noqa: E402
from harvest import CR_TRIGGER_BOX as BOX, coderabbit, gh_json, observe, pages, stamp  # noqa: E402

SKIP = 'review skipped: manual review required'
NO_FILES = 'check run skipped: no files to review'
REQUEST = '@coderabbitai review'
FULL_REQUEST = '@coderabbitai full review'
# Seconds the whole script may take, of its relay's 600 s shell timeout; and within them an ask waits for the owner's turn
# record, and its gh commands under that lock may take in all: LOCK_HELD is under coderabbit_turn.GRACE, which a claim
# whose POST was cut short blocks beyond its hour.
BUDGET = 300
LOCK_WAIT = 60
LOCK_HELD = 60
# The errnos of an attempt() whose command never started: no pipe for it could be opened, or its fork or exec was
# refused. Others may also come from one that did: ENOMEM from poll(), EACCES from a timeout's kill on Windows.
UNSTARTED = (errno.EMFILE, errno.ENFILE, errno.EAGAIN, errno.ETXTBSY)


class Failed(Exception):
    """A failed line: why, its phase (above) and, on a refused request, again."""
    def __init__(self, why, phase='post', again=None):
        super().__init__(why)
        self.phase, self.again = phase, again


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


def holds_box(c):
    """Whether comment C is CodeRabbit's with exactly one Trigger review box."""
    return by_coderabbit(c) and len(BOX.findall(c.get('body') or '')) == 1


def state_of(cr):
    return f"CodeRabbit is {cr['state']}{'/' + cr['kind'] if cr['kind'] else ''}"


def skipped(cr, prefix):
    """Whether harvest.py's reading CR is a skip whose reason starts with PREFIX."""
    return (cr['state'], cr['kind']) == ('settled', 'skipped') and cr['reason'].lower().startswith(prefix)


def askable(cr):
    """Whether --request asks about a head CR reads so."""
    return cr['state'] == 'settled' and cr['kind'] in ('limited', 'failed') or skipped(cr, SKIP) or skipped(cr, NO_FILES)


@contextmanager
def owner_record(repo):
    """(path, record) of REPO's owner's turn record, its lock held for the block and gh's commands in it within LOCK_HELD."""
    path = turn.record_path(repo)
    with locked(path, timeout=min(LOCK_WAIT, max(facts.time_left(), 0))), budget(LOCK_HELD):
        yield path, turn.load(path)


def unasked(outcome, why, repo, pr, live, cr=None):
    """OUTCOME, nothing to ask for WHY, PR's entry in the turn record first settled by what was read: LIVE the head it is
    open at, None when closed, and CR CodeRabbit's reading there, if read. The entry goes, but one for a head that may yet
    be limited keeps its place out of the others' way. A record that cannot be changed is named, not failed on: the entry
    ages out of it."""
    out = {'outcome': outcome, 'detail': why}
    if cr and askable(cr) or not turn.record_path(repo).exists():
        return out
    key = f'{repo}#{pr}'
    try:
        with owner_record(repo) as (path, record):
            entry = record['entries'].get(key)
            if not entry or not cr and entry['head'] == live:
                return out
            if entry['head'] == live and cr['state'] not in ('reviewed', 'settled'):
                entry.update(limited=False, done=True)
            else:
                del record['entries'][key]
            write_record(path, record)
    except (Unusable, OSError) as e:
        out['detail'] += f'; its turn is not given up ({e})'
    return out


def trigger(repo, pr, head):
    pull, why = pull_at(pr, head)
    if why:
        return unasked('notSkipped', why, repo, pr, live_head(pull))
    statuses = pages(f'repos/{{owner}}/{{repo}}/commits/{head}/statuses')
    checks = pages(f'repos/{{owner}}/{{repo}}/commits/{head}/check-runs', 'check_runs')
    comments = pages(f'repos/{{owner}}/{{repo}}/issues/{pr}/comments')
    # No head event: a SHA-less notice newer than the status or run cannot be placed, and reads unknown.
    cr = coderabbit(head, statuses, checks, comments, None)
    if not skipped(cr, SKIP):
        return unasked('notSkipped', f"{state_of(cr)}: {cr['reason']}", repo, pr, head, cr)
    holders = [c for c in comments if holds_box(c)]
    if len(holders) != 1:
        raise Failed(f'{len(holders)} CodeRabbit comments hold one Trigger review box, not 1', 'box')
    if BOX.search(holders[0]['body'])['mark'] != ' ':
        return on_comment('already', holders[0])
    path = f'repos/{{owner}}/{{repo}}/issues/comments/{holders[0]["id"]}'

    def fresh():
        # Read again under the lock: a body from before its wait would write over what CodeRabbit edited since.
        c = gh_json('api', path)
        if not holds_box(c):
            raise Failed(f"comment {c['id']} no longer holds one Trigger review box", 'box')
        if BOX.search(c['body'])['mark'] != ' ':
            return on_comment('already', c), None
        return lambda: tick(path, c)

    return in_turn(repo, pr, head, fresh, tick=True)


def gh_write(method, path, *args, input=None):
    """GitHub's answer to METHOD on PATH; Failed otherwise: phase `read` only when gh never started, `refused` only when
    GitHub's answer says so."""
    try:
        code, out, err = got = attempt('gh', 'api', '-X', method, path, *args, input=input)
    except Unusable as e:  # gh is not installed
        raise Failed(str(e), 'read')
    except OSError as e:
        raise Failed(f'gh api {path}: {e}', 'read' if e.errno in UNSTARTED else 'post')
    if code:
        raise Failed(f'gh api {path}: {err.strip() or f"exit {code}"}',
                     'read' if got == NOT_STARTED else 'refused' if refused(err) else 'post')
    return out


def tick(path, c):
    """Comment C's box ticked at PATH and read back: in_turn's write."""
    body = BOX.sub(lambda m: f"{m['pre']}x{m['post']}", c['body'])
    # On stdin: a long summary comment can pass the kernel's 128 KiB limit on one argument.
    out = gh_write('PATCH', path, '--input', '-', input=json.dumps({'body': body}))
    try:
        m = BOX.search(json.loads(out).get('body') or '')
    except (ValueError, AttributeError):
        m = None
    if not m or m['mark'] == ' ':
        raise Failed(f'comment {c["id"]} reads back without the box ticked')
    return on_comment('ticked', c), None, c['id']


def pull_at(pr, head):
    """(PR N's pull object, None) when it is open at HEAD, else (it, why not)."""
    pull = gh_json('api', f'repos/{{owner}}/{{repo}}/pulls/{pr}')
    if pull['state'] != 'open' or pull['head']['sha'] != head:
        return pull, f"PR {pr} is {pull['state']} at {pull['head']['sha'][:9]}, not open at {head[:9]}"
    return pull, None


def live_head(pull):
    """The head PULL is open at, None when it is closed."""
    return pull['head']['sha'] if pull['state'] == 'open' else None


def request(repo, pr, head, not_before=None, register=False):
    pull, why = pull_at(pr, head)
    if why:
        return unasked('notLimited', why, repo, pr, live_head(pull))
    seen = observe(repo, pr, ['coderabbit'], ['coderabbit'])
    if facts.time_left() <= 0:  # observe reads a notice whose edit history was cut off as unknown
        raise OutOfTime('the time budget ran out while CodeRabbit was read')
    cr, at, event_at = seen['bots'][0], seen['headSha'], seen['headEventAt']
    if at != head or not askable(cr):
        why = f"{state_of(cr)} on {at[:9]}: {cr['reason']}"
        return unasked('notLimited', why, repo, pr, at, cr if at == head else None)
    if cr['kind'] == 'limited':
        return limited(repo, pr, head, seen, not_before, register)
    no_files = skipped(cr, NO_FILES)
    return unasked_skip(repo, pr, head, event_at, register, box=cr['kind'] == 'skipped' and not no_files,
                        ask=FULL_REQUEST if no_files else REQUEST)


@contextmanager
def budget(seconds):
    """Each gh command inside answers within SECONDS, and within the budget around this one (facts.DEADLINE)."""
    outer = facts.DEADLINE
    ends = time.monotonic() + seconds
    facts.DEADLINE = ends if outer is None else min(outer, ends)
    try:
        yield
    finally:
        facts.DEADLINE = outer


def limited(repo, pr, head, seen, not_before, register):
    """request()'s outcome on a head harvest.py's reading SEEN shows rate-limited."""
    cr = seen['bots'][0]
    reset = {'retryAt': cr['retryAt']}
    reset_at, caller = stamp(cr['retryAt']), not_before and stamp(not_before)
    if not reset_at and not caller:
        return {'outcome': 'notDue', 'detail': cr['reason'], **reset}
    # Posted only a margin past the reset; a request at or after the reset already counts.
    window = max(t for t in (reset_at, caller) if t)
    due = max(t for t in (reset_at and reset_at + turn.MARGIN, caller) if t)

    def fresh():
        comments = pages(f'repos/{{owner}}/{{repo}}/issues/{pr}/comments')
        ask = limited_ask(comments, seen['headEventAt'])
        return standing([c for c in comments if (c.get('body') or '').strip() == ask and stamp(c['created_at']) >= window], pr, ask)

    return in_turn(repo, pr, head, fresh, (due, stamp(seen['observedAt']), cr['reason'], reset), register)


def standing(asked, pr, ask):
    """fresh()'s answer on a request: the ASK comments ASKED stand, or ASK is to be posted on PR N."""
    if asked:
        # One typed by hand, or a lost line's, spent the window too: the newest dates it.
        last = max(asked, key=lambda c: stamp(c['created_at']))
        return on_comment('already', asked[0], at=asked[0]['created_at'], **full(ask)), (stamp(last['created_at']), last['id'])
    return lambda: posted(pr, ask)


def posted(pr, ask):
    """ASK posted on PR N: in_turn's write."""
    comment, back = post(pr, ask)
    return on_comment('requested', comment, at=back['created_at'], **full(ask)), stamp(back['created_at']), comment['id']


def in_turn(repo, pr, head, fresh, limit=None, register=False, tick=False):
    """An ask's outcome by the owner's turn record, its lock held from that read to the write's receipt: notDue with
    `again` while the turn is another head's; else FRESH() reads the PR again and answers the write to make, or (an
    outcome, the (time, comment id) of an ask it found standing or None). The write answers (its outcome, the comment's
    time or None for the time it was sent, the comment id). LIMIT is a limited head's (time it is due, time it was
    observed, reason, members of its line); without it the head waits only behind one that is limited
    (coderabbit_turn.take). REGISTER answers notDue before FRESH is called, so nothing can be written. TICK is the box's
    edit, whose refusal leaves the turn to the request that follows it."""
    key, queued = f'{repo}#{pr}', limit is not None
    with owner_record(repo) as (path, record):
        if queued:
            due, now, reason, members = limit
        else:
            due = now = clock()
            reason, members = None, {}
        again = taken(path, record, key, head, due, now, queued)
        wait = {'outcome': 'notDue', 'detail': reason, **members, 'again': turn.iso(again)}
        if due > now:
            return wait
        wait['detail'] = '; '.join(filter(None, (reason, f"this host's launches ask in turn, this one after {turn.iso(again)}")))
        mine = bool(record['asked']) and (record['asked']['key'], record['asked']['head']) == (key, head)
        # Another head's window: nothing of this PR's to read. Its own claim may be a write whose line was lost.
        if register or again > now and not mine:
            return wait
        write = fresh()
        if not callable(write):
            out, stands = write
            if not stands:
                # Its ask was made at an unknown time: its place is kept for a window from now, holding no one back.
                taken(path, record, key, head, now + turn.HOUR + turn.MARGIN, now, queued, done=True)
                return out
            if not record['asked'] or turn.parsed(record['asked']['at']) < stands[0]:
                turn.claim(record, key, head, *stands)
            return {**out, **members, **turned(path, record, key, head, now, queued)}
        if again > now:
            return wait
        # The reads above take a while: a PR closed or pushed meanwhile is not asked about.
        why = pull_at(pr, head)[1]
        if why:
            left(path, record, key)
            return {'outcome': 'notSkipped' if tick else 'notLimited', 'detail': why}
        # Claimed before the write, at the time it is sent: one whose answer is lost is not asked over by the next PR in turn.
        before, sent = record['asked'], clock()
        turn.claim(record, key, head, sent)
        turned(path, record, key, head, now, queued)
        try:
            out, at, comment = write()
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            raise Failed(f'GitHub answered the write in a shape coderabbit_trigger.py does not read ({e!r})')
        except Failed as e:
            if e.phase == 'post':
                raise
            record['asked'], why = before, str(e)
            again = turn.iso(sent + turn.HOUR + turn.MARGIN) if e.phase == 'refused' and not tick else None
            try:
                if again:
                    left(path, record, key)
                else:
                    taken(path, record, key, head, due, now, queued)
            except OSError as x:
                why += f'; its claim still stands in the turn record ({x})'
            raise Failed(why, e.phase, again)
        try:
            turn.claim(record, key, head, at or sent, comment)
            again = turned(path, record, key, head, now, queued)
        except (Unusable, OSError) as e:
            raise Failed(f"comment {comment} is {'ticked' if tick else 'posted'}, the turn record not written ({e})")
        return {**out, **members, **again}


def taken(path, record, key, head, due, now, queued, done=False):
    """KEY's turn by RECORD, its wait registered or refreshed as due at DUE, or its ask as DONE, and the record written."""
    again = turn.take(record, key, head, due, now, queued, done)
    write_record(path, record)
    return again


def left(path, record, key):
    """KEY's entry out of RECORD and the record written."""
    record['entries'].pop(key, None)
    write_record(path, record)


def turned(path, record, key, head, now, queued):
    """The again member once RECORD holds KEY's ask, the time it may ask next: a limited head's alone, as a head that
    is not limited is free to ask again."""
    again = taken(path, record, key, head, turn.spent_until(record['asked']), now, queued, done=True)
    return {'again': turn.iso(again)} if queued else {}


def limited_ask(comments, event_at):
    """The ask a limited head is retried with: FULL_REQUEST when the newest ask since EVENT_AT (any, when it is unknown)
    was one, as on a no-files skip an incremental retry meets the same skip, else REQUEST."""
    asks = [c for c in comments if (c.get('body') or '').strip() in (REQUEST, FULL_REQUEST)
            and (event_at is None or stamp(c['created_at']) >= stamp(event_at))]
    return FULL_REQUEST if asks and asks[-1]['body'].strip() == FULL_REQUEST else REQUEST


def unasked_skip(repo, pr, head, event_at, register, box, ask):
    """request()'s outcome on a manual-review skip: an ask stands when the box is ticked or an ASK comment follows the
    head event; on a failed review or a no-files skip (box False) only the comment counts, as a ticked box may be what
    started the review that failed, and none asks for a no-files skip again."""
    def fresh():
        comments = pages(f'repos/{{owner}}/{{repo}}/issues/{pr}/comments')
        ticked = [c for c in comments if box and by_coderabbit(c) and any(m['mark'] != ' ' for m in BOX.finditer(c.get('body') or ''))]
        if ticked:
            c = ticked[0]
            return on_comment('already', c, detail=f"comment {c['id']} has its Trigger review box ticked", at=c['updated_at']), None
        asks = [c for c in comments if (c.get('body') or '').strip() == ask]
        if asks and event_at is None:
            raise Failed(f"the head event time is unknown, so comment {asks[-1]['id']} cannot be placed before or after it: nothing posted", 'read')
        # One at the head event's own second is taken as asked: a duplicate comment is the worse error here.
        return standing([c for c in asks if stamp(c['created_at']) >= stamp(event_at)], pr, ask)

    return in_turn(repo, pr, head, fresh, register=register)


def post(pr, body):
    """BODY posted as a comment on PR N: (GitHub's answer to the POST, the comment as it reads back)."""
    path = f'repos/{{owner}}/{{repo}}/issues/{pr}/comments'
    out = gh_write('POST', path, '-f', f'body={body}')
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
    p.add_argument('--register', action='store_true')
    p.add_argument('--repo')
    a = p.parse_args(argv)
    if not FULL_SHA.match(a.head):
        raise Unusable(f'not a full SHA: {a.head!r}')
    if a.not_before is not None and (not a.request or not utc(a.not_before)):
        raise Unusable(f'--not-before takes a UTC time like 2026-10-13T11:00:00Z, with --request: {a.not_before!r}')
    if a.register and not a.request:
        raise Unusable('--register goes with --request')
    with budget(BUDGET):
        repo = bind_repo(a.repo)
        try:
            out = request(repo, a.pr, a.head, a.not_before, a.register) if a.request else trigger(repo, a.pr, a.head)
        except Failed as e:
            out = {'outcome': 'failed', 'detail': str(e), 'phase': e.phase, **({'again': e.again} if e.again else {})}
        # in_turn raises Failed for all that follows a write, so nothing was sent on these.
        except (Unusable, OSError) as e:
            out = {'outcome': 'failed', 'detail': str(e), 'phase': 'read'}
        except (KeyError, TypeError, AttributeError) as e:
            out = {'outcome': 'failed', 'detail': f'gh answered in a shape coderabbit_trigger.py does not read ({e!r})', 'phase': 'read'}
    if a.request:
        out = {'retryAt': None, **out}
    return {'at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), **out}


if __name__ == '__main__':
    sys.exit(report(collect, sys.argv[1:], seal=True))
