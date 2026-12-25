#!/usr/bin/env python3
"""The turn order of this host's pr-babysit launches waiting out CodeRabbit's rate limit (#664), which
coderabbit_trigger.py takes each ask's turn from.

Once an account is rate-limited, CodeRabbit's included reviews come one about every hour for all of its repositories, so
launches that each ask at the reset race for it. Launches on one host share a record per repository owner,

  ${XDG_STATE_HOME:-~/.local/state}/agentrc/pr-babysit/coderabbit/<owner>.json

  {"version": 1,
   "asked": {"at", "key", "head", "commentId"} | null,
   "entries": {"<owner>/<repo>#<pr>": {"head", "joined", "seen", "due", "again", "limited"?, "done"?}}}

which the caller reads and writes under facts.locked, held from this read to its POST's receipt. The owner is the
coordination scope, not a reading of CodeRabbit's account mapping: owners that share one allowance still race, and so do
asks typed by hand and launches on another host.

An entry is a PR's wait for a review of `head`: `joined` when its launch first called for that head, which orders the
entries (a call for another head joins again, at the back), `seen` its last call, `due` the earliest time its own clock
lets it ask, `again` the time it was last told to call. `asked` is the last ask a launch here made or found standing.
The front may ask once it is due, each later entry GRACE after the one ahead, and none within an hour and MARGIN of
`asked`. So a front that does not ask (a launch that ended, or is late) costs the rest GRACE: it keeps its place and is
dropped STALE after the later of its last call and `again`; one whose ask was made (`done`, or named by `asked`) GRACE
after the later of those and the end of the window it spent, as one CodeRabbit limits again calls by then and a reviewed
one never does. An entry that returns after it was due to be dropped joins again, at the back. `asked` is written before
the POST with no comment id, so a lost answer is not asked over; such a claim blocks GRACE longer, for a POST that lands
after its script died.

An entry stands for work still to do, `asked` for the account's spent window: the caller drops an entry once its head is
closed, moved or reviewed, or GitHub refused its request, and an entry's going never clears a window that was spent.

`limited` false marks the entry of a head CodeRabbit has not limited: its Trigger-review tick, or the one request of a
skipped head or a failed review. The order binds such an ask only while another entry waits out a limit, which one not
heard from GRACE after its `again` no longer shows; with none, it asks when due, as an account that is not limited
reviews several PRs an hour. Its ask is `asked` all the same; `done`, it holds no one back and keeps its place to the end
of that window, for a limit CodeRabbit answers it with (#721).

Times are UTC as GitHub writes them. A record that does not read in this shape is Unusable: it is never replaced by an
empty one, which would let every launch ask at once.
"""

import os
import re
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from facts import Unusable, read_record, synced_dirs, utc  # noqa: E402
from harvest import stamp  # noqa: E402

VERSION = 1
HOUR = timedelta(hours=1)
# Asked a minute past the reset, not at it, as pr-babysit naps to it.
MARGIN = timedelta(minutes=1)
GRACE = timedelta(minutes=5)
STALE = timedelta(minutes=90)
ISO = re.compile(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ')
OWNER = re.compile(r'[A-Za-z0-9-]+')


def parsed(text):
    """TEXT as a time; ValueError unless it is a real UTC time written as GitHub writes one."""
    if not isinstance(text, str) or not ISO.fullmatch(text):
        raise ValueError(f'not a UTC time: {text!r}')
    return stamp(text)


def iso(at):
    return utc(at.timestamp())


def record_path(repo):
    """The turn record REPO's launches share: one per repository owner."""
    owner = repo.split('/')[0]
    if not OWNER.fullmatch(owner):
        raise Unusable(f'no repository owner to key the CodeRabbit turn record by in {repo!r}')
    state = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state')
    return state / 'agentrc' / 'pr-babysit' / 'coderabbit' / f'{owner.lower()}.json'


def valid(record):
    try:
        asked, entries = record['asked'], record['entries']
        if record['version'] != VERSION or not isinstance(entries, dict):
            return False
        if asked is not None:
            parsed(asked['at'])
            if not isinstance(asked['key'], str) or not isinstance(asked['head'], str) or \
                    not (asked['commentId'] is None or isinstance(asked['commentId'], int)):
                return False
        for e in entries.values():
            if not isinstance(e['head'], str) or not all(isinstance(e.get(m, True), bool) for m in ('limited', 'done')):
                return False
            for member in ('joined', 'seen', 'due', 'again'):
                parsed(e[member])
    except (KeyError, TypeError, ValueError):
        return False
    return True


def load(path):
    """The record at PATH, an empty one when there is none yet, the directories locked() made for it then durable, so a
    first claim survives a host crash; on every such call, as an earlier one may have stopped before its sync."""
    record = read_record(path)
    # A file holding JSON null reads as None too, and is no empty record.
    if record is None and not path.exists():
        synced_dirs(path.parents[1])  # write_record syncs coderabbit/ itself
        return {'version': VERSION, 'asked': None, 'entries': {}}
    if not valid(record):
        raise Unusable(f'{path} does not read as a CodeRabbit turn record: nothing is asked until it is repaired or moved aside')
    return record


def spent_until(asked):
    """When the window ASKED spent is over, None when nothing was asked."""
    if asked is None:
        return None
    return parsed(asked['at']) + HOUR + MARGIN + (GRACE if asked['commentId'] is None else timedelta(0))


def take(record, key, head, due, now, limited=True, done=False):
    """The time KEY may ask for HEAD, its entry refreshed in RECORD at NOW with DUE and the stale entries dropped. A head
    CodeRabbit has not LIMITED asks at DUE unless another entry waits out a limit; DONE, its ask was made."""
    entries, asked = record['entries'], record['asked']
    asker = asked and (asked['key'], asked['head'])
    floor = spent_until(asked)

    def kept_until(k, e):
        last = max(parsed(e['seen']), parsed(e['again']))
        if (k, e['head']) == asker:
            return max(last, floor) + GRACE
        return last + (GRACE if e.get('done') else STALE)
    for k in [k for k, e in entries.items() if kept_until(k, e) <= now]:
        del entries[k]
    mine = entries.get(key)
    joined = mine['joined'] if mine and mine['head'] == head else iso(now)
    mine = entries[key] = {'head': head, 'joined': joined, 'seen': iso(now), 'due': iso(due),
                           **({} if limited else {'limited': False}), **({'done': True} if done else {})}

    def limit_shown(k, e):
        return e.get('limited', True) and (k == key or now < parsed(e['again']) + GRACE)

    def waits(k, e):
        return k == key or e.get('limited', True) or not e.get('done')
    # The order binds only while a limit is in evidence: unlimited, the account reviews several PRs an hour.
    queue = sorted(((k, e) for k, e in entries.items() if waits(k, e)), key=lambda item: (item[1]['joined'], item[0])) \
        if any(limit_shown(k, e) for k, e in entries.items()) else ()
    at = None if queue else due
    for k, e in queue:
        own = max(t for t in (parsed(e['due']), floor) if t)
        at = own if at is None else max(own, at + GRACE)
        if k == key:
            break
    mine['again'] = iso(at)
    return at


def claim(record, key, head, at, comment_id=None):
    """The window spent by KEY's ask for HEAD at AT: before the POST with no comment id, then as the comment reads back."""
    record['asked'] = {'at': iso(at), 'key': key, 'head': head, 'commentId': comment_id}
