#!/usr/bin/env python3
"""One pr-babysit launch, condensed for its caller from the launch's saved Workflow output.

    launch_result.py --output FILE [--state-ref FILE:DIGEST] [--checkout DIR] [--keys]

--output is the launch's Workflow output file. It is empty when the launch threw
before returning, and then --state-ref, the stateRef that launch was given, is
the one to continue from. --checkout adds the checkout's branch, HEAD and dirty
paths. A CI failure that needs attention carries the `key` a caller passes back
as acceptedFailures: [{ key, reason, scope }], or, of an unplaced one on a rig
another account owns, as skippedFailures: [{ key, cells, rig, reason }]; a settled one (rig-side or accepted,
complete) is listed by its cell per check, and --keys adds each one's key.

`result` keeps every top-level result field verbatim except history, observation
and state, which are condensed; receipts are kept verbatim, each reply receipt
with its `batch` and `findingVerdicts`, the verdicts of this harvest's findings on
its comment (a refutedPosts reply answers stale findings as well as invalid ones),
and `botAsks` the trigger scripts' comments asking a bot to review (`already`
found one standing, `uncertain` posted one that did not read back).
`stateRef` names a copy of the launch's output kept outside the Workflow task directory, which a
host reset wipes (#340): ${XDG_STATE_HOME:-~/.local/state}/agentrc/pr-babysit/states/<digest>-<content
hash>.json, written once and read back; when it cannot be kept, stateRef names the output itself and a
note says so. Nothing prunes that directory by itself: a copy is needed only while a caller may continue from its
stateRef, and `retention.py` lists the copies of finished PRs and, with --apply, deletes them. `budget` is the returned state's
cyclesUsed and maxCycles; `pinned` its config, the arguments a continuation
passes unchanged, read from the --state-ref output when the launch returned no state. `blockers` lists what the caller must settle before
trusting or continuing the launch, a spent cycle budget and a refused launch
included, the latter with the caller's response, and a stop another launch on the same state would repeat,
with what must change first; `notes` what is absent but harmless.
`findingsTable` is the launch's findings and CI failures as one Markdown table, a row each, with its outcome, commit
and reply, under a coverage line naming a lane the launch did not observe; an older output without rows says so.
A launch that stopped on a merged or closed PR is terminal: a note says so, and a
spent budget is no blocker.
`logs` leaves out lines another field carries whole and folds repeated ones into one.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'lib'))
import windows  # noqa: E402
from facts import IDE_DRIFT, Parser, Unusable, git, report, synced_dirs, unpacked  # noqa: E402
from state_transfer import MAX  # noqa: E402

CONDENSED = ('history', 'observation', 'state')
STATES = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local' / 'state') / 'agentrc' / 'pr-babysit' / 'states'
NOT_FIXING = re.compile(r'^cycle \d+: [\w -]+ CI failure \(not fixing\): ')
# Whole in result.handoffs (commentId, replyId, the error in `why`) and result.settlements, when the record is there.
HANDED = (re.compile(r'^cycle \d+: reply \d+ to comment (?P<c>\d+) exists with the wrong content \(.*\) — handed to the caller, not another reply$', re.S),
          re.compile(r'^cycle \d+: no reply posted to comment (?P<c>\d+) \(.*\) — handed to the caller, who checks the thread for an earlier attempt$', re.S))
SETTLED = re.compile(r"^cycle \d+: comment (?P<c>\d+) settled on the caller's reply (?P<r>\d+)$")
COLLAPSED = (re.compile(r'^(?P<pre>cycle \d+: accepted failure )(?P<value>\S+)(?P<post> matches no failure on this head)$'),
             re.compile(r'^(?P<pre>accepted failure not renewed by this launch, no longer accepted: key )(?P<value>\S+)(?P<post>)$'))
SUMMARY = re.compile(r'^cycle \d+ summary — ')
CUT = 300
ADOPTION_REFUSED = 'the adoption was refused: investigate and report it, never answer it with a reset or a fabricated state'
BASE_FETCH = ('; this one lacks the base: fetch the base branch from the PR\'s base repository (not assuming the push remote, '
              'changing no credentials), then retry the same adoption with the same stateRef and adoptHead; '
              'a base that moved again can need another retry')
REFUSED = {
    'state-transfer-failed': 'the state did not load: keep the output file it came from and report it, never reset or reconstruct the state',
    'state-mismatch': "the PR or its remote differs from the state's pin (compare the result's pin with expected): report it; "
                      "starting over is the user's decision, never a reset or a fresh launch",
    'adopt-head-mismatch': ADOPTION_REFUSED, 'adopt-pending': ADOPTION_REFUSED, 'adopt-audit-failed': ADOPTION_REFUSED,
    'adopt-base-missing': ADOPTION_REFUSED + BASE_FETCH,
    'rebase-refused': 'the re-pin was refused: check out the rebasedHead or resolve the pending candidate, else report it; '
                      'never reset the state',
    'stale-head': "HEAD moved off the state's head since the last launch: commits on top of it rejoin by adoptHead; "
                  'a rewritten history (rebase, force-push) rejoins by rebasedHead naming the PR head, only on the user\'s word; '
                  'report anything else, never reset the state',
    'wrong-head': 'the checkout HEAD is not the PR head: check out the PR head, or, when HEAD is a chain of local commits '
                  "on the PR head (on the state's head, once a launch pinned one), relaunch with adoptHead naming HEAD and "
                  'the same stateRef, if any; report anything else, never reset the state',
    'deferral-refused': 'a deferral was refused: it needs a new decision before it is passed again',
    'pr-conflicting': 'the PR conflicts with its base, so passing checks establish nothing: resolve the conflict in a merge from the base, '
                      "then relaunch with adoptHead naming that merge; rebasedHead is only for a rewrite on the user's word",
    'stale-workflow': "this session's cached workflow definition calls a script the install lacks: relaunch from a fresh session, never by hand",
    'pr-state-unread': 'the PR state could not be read before a GitHub write, so that write did not run: relaunch once `gh pr view` answers',
}
USER_ASKS = ('the user comments `@coderabbitai review` on the PR or accepts the head '
             'unreviewed, and a relaunch helps only once CodeRabbit reviewed the head, or on a new head')
CR_UNREVIEWED = 'CodeRabbit has not reviewed the head, and a coderabbitTrigger launch made its review required for every head of this run'
# A "No files to review" skip (#577) is no review, and once this run asked on the head only the user or a new head moves it.
NOTHING_TO_REVIEW = ('CodeRabbit had nothing to review on {head} (its check run skipped it: No files to review), and a coderabbitTrigger '
                     'launch made its review required for every head of this run')
NOTHING_ASKS = ('the user comments `@coderabbitai full review` on the PR or accepts the head unreviewed, or a new head is pushed; '
                'a relaunch helps only once CodeRabbit reviewed the head, or on a new head')
TOO_MANY_FILES = 'CodeRabbit refused {head} ({reason}), and a coderabbitTrigger launch made its review required for every head of this run'
TOO_MANY_ASKS = ('bring the PR within the file limit (split it, or change its base), or the user accepts the head unreviewed; '
                 'waiting or relaunching on this head brings no review')
# A request whose read failed before its claim posted nothing, and the state keeps the head's one retry (#425).
GREPTILE_RETRY = ('Greptile has not reviewed the head: its request failed on a read before posting, so it posted nothing, and no '
                  'cycle was left to retry it; a relaunch asks Greptile once more on this head from the returned state, once any other '
                  "blocker allows one; shipping the head unreviewed is the user's decision")
ENDED = {'pr-merged': 'the PR is merged; nothing to continue', 'pr-closed': 'the PR is closed; nothing to continue'}
# Stops another launch on the same state repeats: what must change first (chief's rule against relaunching on an unchanged blocker).
STALLED = {
    'ci-red-rig-side': 'CI is red only from rig-side failures: relaunch once they are repaired and re-run, or the user accepts them; '
                       'on a rig another account owns they are skipped for its owner, never repaired or asked about, and stay red '
                       'unless the user accepts them unasked (hil skill, Rig owners)',
    'ci-red-sonar-gate': "the SonarCloud gate fails: relaunch only when markSonar has an answered issue to mark or the gate changed; "
                         "otherwise it is the user's to resolve or accept",
    'ci-red-greptile-gate': "Greptile's confidence check fails: a score below the repository's threshold needs a new Greptile review "
                            "of the head, else the user accepts it by its key; a check that could not be read as one (complete false) "
                            "needs inspecting first",
    'greptile-unreviewed': 'Greptile has not reviewed the head, and a greptileTrigger launch made its review required for every head of '
                           'this run: its request failed, was uncertain (the detail names the attempt record) or ambiguous, or no '
                           'review came within the cap after it; read `bots` and the PR, and relaunch once Greptile reviewed the head; '
                           "shipping the head unreviewed is the user's decision",
    'coderabbit-unreviewed': CR_UNREVIEWED + '; this output does not record its asks, and a failed tick leaves nothing on the PR, '
                             'so a relaunch may not ask again: ' + USER_ASKS,
    'ci-red-unclassified': 'a CI failure is unplaced: investigate it and pass the evidence as ciNotes before relaunching; a '
                           'skippedFailures entry in `skipsVoid` no longer held, and its `why` says what to look at before '
                           'giving it again',
    'ci-red-skipped': 'CI is red from failures skipped for the owner of the rig they ran on (`skipped`), with the reviews settled '
                      'and any rig-side failure beside them left to its rig: report them, still unplaced and red, as skipped; no '
                      'relaunch changes that until their rig re-ran them, and no skip passes the PR: only acceptedFailures, '
                      "the user's decision, does",
    'ci-stuck': 'the same checks stayed pending through two whole CI waits on this head (`unmet` names the required checks not yet '
                'passed: one never registered may be a renamed job or an app that no longer runs), or a re-run named in '
                '`unregistered` never registered within ciWait: observe them once (a hung job, a missing runner) before relaunching; '
                'a run orphaned in queued with no job was cancelled and re-run once by the launch where the blocker on its '
                '`ciRecovery` says so, and is never cancelled or re-run again by hand while its record shows a step sent',
    'required-check-failed': 'a check the base branch requires failed (`requiredFailed`) with no failure left to repair or re-run, '
                             'or only accepted ones, which never cover a required check: fix or re-run it, or change the '
                             "requirement; GitHub refuses the merge until it passes, and that decision is the user's",
    'github-rate-limited': 'GitHub refused a call for a rate limit (`rateLimit`): relaunch from the stateRef after its resetAt, '
                           'or after a few minutes for a secondary limit',
    'coderabbit-rate-limited': 'the head waited `waitHours` hours for CodeRabbit\'s allowance (since `waitingSince`; rate-limited '
                               'itself since `limitedSince`, when set) and they ended before this launch could ask (its turn among '
                               'this host\'s launches: `coderabbitAsk.nextAt`), so nothing more was asked: a relaunch from the stateRef '
                               'stops the same way, and '
                               'waits on only with a larger coderabbitWaitHours, which the user grants by asking to keep waiting; '
                               "shipping the head unreviewed is the user's decision",
    'unactionable': 'the launch found nothing to act on: relaunch only on a named change (a push, a review, a CI result)',
    'fixes-withheld': 'the fixes named in `withheld` needed a path the launch may not change (a protected one) or had no file '
                      'scope it could determine, so no writer got them; the verified fixes beside them, if any, were pushed '
                      '(`receipts.pushes`) and answered as `receipts.replies` records, never on a comment that also holds a withheld '
                      'finding, and nothing is left uncommitted. Fix the withheld ones yourself under the rules for those paths '
                      'before relaunching; a review finding left unfixed goes in `deferrals`, a CI '
                      "failure only in `acceptedFailures`, the user's decision",
    'pending-review': 'the posting account holds a pending review on the PR (`review`, by `login`), and GitHub refuses its replies '
                      'while it does: report it for the human to submit or delete, never submit or delete it yourself, and relaunch '
                      'from the stateRef once it is gone',
    'human-review-pending': "a trusted person's review comment waits for an answer (`humanWaiting`, each listed below): it is the "
                            "human's to settle, never a bot finding to judge, fix, reply to or resolve here; report each, and "
                            'relaunch from the stateRef once the PR\'s author answered it or its thread is resolved (an inline one '
                            'only by the resolve when the run posts as the author)',
    'harvest-failed': "harvest.py failed twice in a row (`detail`): fix what its error names, such as a module the "
                      "launch's interpreter lacks, or relaunch once a passing cause (a head still moving, a GitHub outage) cleared",
    'ci-collect-failed': "collect.py failed the same way on two cycles running (`detail`): fix what its error names, such as an "
                         "expired gh login or a module the launch's interpreter lacks, or relaunch once a passing cause (a GitHub outage) cleared",
    'collector-skew': "collect.py prints another output contract than the launch's workflow script reads (`detail`): the session "
                      'ran a workflow copy older or newer than the installed scripts; relaunch from the installed file (Workflow '
                      'scriptPath "${AGENTRC_DIR:-$HOME/.claude}/workflows/pr-babysit.js", expanded in the shell first), never the same copy again',
    'python-unusable': "the interpreter the launch runs its scripts under cannot import a module its lanes need (`detail`): "
                       'install it for that interpreter, or relaunch with python naming one that has it',
    'hooks-need-bash': "the repository's pre-commit hooks named in `hooks` run bash and the launch's Windows host has none on PATH, so "
                       'no repair made there could be committed, and none was made: no hook is skipped because a build passed. '
                       'Relaunch from the stateRef on a host with Git Bash on PATH, or make the repairs there by hand and rejoin '
                       'them by adoptHead',
    'reviews-stuck': "a review bot's state stayed unreadable, unchanged, for the wait cap: read its evidence in `bots` "
                     '(an artifact harvest.py does not know, a tie, a failed read) and relaunch once it changed or harvest.py reads it',
}


# What settles a blocker that names no stop reason of its own.
REVALIDATED = ('duplicate-finding-ids', 'review-report-unusable')
REVALIDATE = 'a `reviews` or `both` relaunch with the same stateRef runs the validator again; listed again unchanged, report it'
# A relaunch collects a stored CircleCI verdict again only when the workflow marks it `recollect` (#482); an output from
# before that mark names it by CircleCI's status context alone (#319).
CIRCLECI = 'ci/circleci: '
RECOLLECT = 'a relaunch with the same stateRef collects its whole log once and judges it again; listed again, report it'
UNRECOLLECTED = 'a relaunch reads no more of its log: report it'


def withheld_blocker(group):
    """One withheld fix group, by its findings, whatever the stop reason (#608: a dirty checkout was the only blocker)."""
    ids = ', '.join(map(str, group.get('ids') or [])) or '(no id)'
    refused = '; '.join(f"{r.get('path')}: {r.get('why')}" for r in group.get('refused') or [] if isinstance(r, dict))
    return (f"{ids} withheld for the caller, neither fixed nor answered by the launch ({group.get('scope')}): "
            f"{group.get('why')}" + (f' — {cut(refused)}' if refused else ''))


def recollected(failure):
    """Whether a relaunch collects this incomplete failure's log again."""
    if 'recollect' in failure:
        return failure['recollect'] is True
    return str(failure.get('check')).startswith(CIRCLECI)


# What a relaunch can change of an unmarked SonarCloud issue (#481): nothing for sonar.py's `refused`, nor for a
# sonar.py that did not run (`not asked` with its error); any other outcome a later launch asks about again.
SONAR_PERMANENT = 'SonarCloud refused it, which a relaunch cannot change: report it'
SONAR_DOWN = 'sonar.py did not run, which a relaunch alone does not change: report it'
SONAR_RETRY = 'a later `both` launch with markSonar asks again'


def sonar_route(last):
    if last.get('outcome') == 'refused':
        return SONAR_PERMANENT
    return SONAR_DOWN if last.get('outcome') == 'not asked' and last.get('detail') else SONAR_RETRY


ASKS = {'tick': 'a Trigger review tick', 'request': 'an `@coderabbitai review` comment'}
# coderabbit_trigger.py asks a no-files skip for a full review (an incremental one answers the same skip); the run
# marks that ask `full`.
FULL_ASKS = dict(ASKS, request='an `@coderabbitai full review` comment')


def relaunch_ask(ask):
    """Whether a relaunch asks CodeRabbit on the head, from the run's own record of its asks (#243: a relaunch for an ask
    already spent)."""
    deferred, at, ends = ask.get('deferred') is True, ask.get('nextAt'), ask.get('waitEnds')
    what = 'the tick of its Trigger review box' if ask.get('relaunchAsks') == 'tick' else 'the one request for its review'
    behind = "for its turn among this host's launches, behind a PR waiting out CodeRabbit's rate limit"
    if ask.get('pastWait') is True and (deferred or ask.get('relaunchAsks') == 'request'):
        if not deferred:
            why = "it is rate-limited and the run's coderabbitWaitHours ran out before it could ask again"
        elif ask.get('refused') is True:
            why = f"GitHub refused {what}, and the run's coderabbitWaitHours ran out before it could be made again"
        else:
            why = f"{what} waited {behind}, and the run's coderabbitWaitHours ran out first"
        return (f"{why} (its turn: {at}): a relaunch stops coderabbit-rate-limited unless it is given a larger one, "
                "the user's to grant")
    deadline = (f"; the wait ends at {ends}, when the run's coderabbitWaitHours run out: a later relaunch stops coderabbit-rate-limited "
                "without asking unless it is given a larger one, the user's to grant") if ends else ''
    if deferred and ask.get('refused') is True:
        return f'GitHub refused {what}, which so asked nothing: a relaunch with coderabbitTrigger makes it again, after {at}{deadline}'
    if deferred:
        return f'{what} waits {behind}: a relaunch with coderabbitTrigger makes it once, after {at}{deadline}'
    if ask.get('relaunchAsks') == 'tick':
        return 'it skipped the head for a manual review and this run never ticked its box on it: a relaunch with coderabbitTrigger ticks it once'
    if ask.get('relaunchAsks') == 'request' and 'nextAt' in ask:
        asked = sum(a.get('requests') or 0 for a in ask.get('asked') or [] if a.get('ask') == 'request')
        when = f"next after {ask['nextAt']}" if ask['nextAt'] else 'next once a launch dates the limit'
        return (f"it is rate-limited, and a launch with coderabbitTrigger waits it out, commenting `@coderabbitai review` once per "
                f"reset window, {when}" + (f" ({asked} request attempt{'s' if asked > 1 else ''} on this head so far)" if asked else '') + deadline)
    if ask.get('relaunchAsks') == 'request' and ask.get('nothingToReview') is True:
        return ('it skipped the head with no files to review and this run never asked on it: a relaunch with coderabbitTrigger '
                'comments `@coderabbitai full review` once')
    if ask.get('relaunchAsks') == 'request' and ask.get('retryAt') is None:
        return ('it skipped the head for a manual review or failed its review of it, and no tick asked for its review: a relaunch with coderabbitTrigger '
                'comments `@coderabbitai review` once')
    if ask.get('relaunchAsks') == 'request':
        return (f"it is rate-limited until {ask.get('retryAt')} and this run never asked on the head: a relaunch with "
                'coderabbitTrigger after that comments `@coderabbitai review` once')
    asked = '; '.join(f"{(FULL_ASKS if a.get('full') is True else ASKS).get(a.get('ask'), a.get('ask'))} "
                      f"{'at ' + a['at'] if a.get('at') else 'that failed'}"
                      for a in ask.get('asked') or [])
    why = f'this run already used its one ask on the head ({asked})' if asked else "nothing in CodeRabbit's state is ours to ask"
    return f'{why}, so a relaunch will not ask CodeRabbit on this head'


def coderabbit_blocker(ask, head):
    named = head[:7] if isinstance(head, str) and head else 'the head'
    if ask.get('nothingToReview') is True:
        lead, user = NOTHING_TO_REVIEW.format(head=named), NOTHING_ASKS
    elif isinstance(ask.get('tooManyFiles'), str):
        lead, user = TOO_MANY_FILES.format(head=named, reason=ask['tooManyFiles']), TOO_MANY_ASKS
    else:
        lead, user = CR_UNREVIEWED, USER_ASKS
    return f'{lead}; {relaunch_ask(ask)}' + ('' if ask.get('relaunchAsks') in ASKS else f': {user}')


def load_output(path):
    """The saved Workflow output at path, None when empty, its arrays unpacked as the launch built them."""
    try:
        raw = Path(path).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as e:
        raise Unusable(f'cannot read --output {path}: {getattr(e, "strerror", None) or e}')
    if not raw.strip():
        return None
    try:
        output = json.loads(raw)
    except ValueError as e:
        raise Unusable(f'--output {path} is not JSON: {e}')
    if not isinstance(output, dict):
        raise Unusable(f'--output {path} is not a Workflow output object')
    return unpacked(output)


def ci_recovery(r):
    """The ci-stuck blocker on ci_recover.py's attempt (#536): its outcome, and each run's evidence, step and record."""
    runs = [f"run {x.get('runId')} attempt {x.get('attempt')} ({x.get('workflow')}): {x.get('outcome')}, {cut(x.get('reason') or '')}"
            + (f"; evidence: {cut(', '.join(x['evidence']))}" if x.get('evidence') else '')
            + (f"; new attempt {x['newAttempt']}" if x.get('newAttempt') else '') + (f"; record {x['record']}" if x.get('record') else '')
            for x in r.get('runs') or [] if isinstance(x, dict)]
    return (f"orphaned-run recovery {r.get('outcome')}: {cut(r.get('detail') or '')}" + ''.join(f'\n- {x}' for x in runs) +
            '\nEach run attempt is cancelled and re-run at most once, by its record under the checkout\'s git common dir: a relaunch '
            'resumes a cancel that completed since, and sends nothing a record shows sent')


def waiting_comment(w):
    """One human-review-pending comment: who wrote it, where, and its link."""
    where = f" at {w['path']}:{w.get('line')}" if w.get('path') else ''
    return f"{w.get('kind')} comment {w.get('id')} by {w.get('author')}{where} waits for an answer: {w.get('url')}"


def cut(text, limit=CUT):
    text = ' '.join(str(text).split())
    return text if len(text) <= limit else text[:limit] + '…'


def elapsed(progress):
    """Seconds from the first agent's start to the last one's end, or None."""
    spans = [(a['startedAt'], a['startedAt'] + (a.get('durationMs') or 0)) for a in progress or []
             if a.get('type') == 'workflow_agent' and isinstance(a.get('startedAt'), (int, float))]
    return round((max(e for _, e in spans) - min(s for s, _ in spans)) / 1000) if spans else None


def finding_verdicts(findings, comment_id):
    """The verdicts of the findings harvested on one comment."""
    return sorted({f.get('verdict') for f in findings if f.get('commentId') == comment_id})


def unpublished_repair(pending):
    """(push lane, sha, the relaunch that settles it, what the heads blocker adds) for a review or CI repair the state
    holds unpublished after its push failed, went unknown or was held for the people's comments, else None."""
    if not (isinstance(pending, dict) and pending.get('lane') in ('review', 'ci') and pending.get('sha')
            and pending.get('stage') in ('push-failed', 'push-held', 'publication-unknown')):
        return None
    sha, parent = pending['sha'], str(pending.get('parent') or '')
    held = "once the people's comments it was held for are answered, " if pending['stage'] == 'push-held' else ''
    return (f"{pending['lane']}Push", sha,
            f"the {pending['lane']} repair {sha[:8]} on {parent[:8]} is unpublished ({pending['stage']}): {held}relaunch with the same "
            f'stateRef and adoptHead {sha}, the checkout left at it, while the PR head is still {parent[:8]}; '
            f'once the PR heads {sha[:8]}, that launch reconciles it as published; moved elsewhere, it stops adopt-pending',
            f"the checkout holds the unpublished {pending['lane']} repair, settled by its adoptHead relaunch")


def receipts(cycles, findings, unpublished=None):
    """Pushes, replies, bot asks and the adoption every cycle of the launch recorded, verbatim, and what about them blocks.

    A reply batch's `pass` is the workflow's own verdict that every comment it
    owed is settled, its detail naming any that is not; the receipts are evidence.
    A later batch of the same kind supersedes an earlier one's verdict, since it
    retries what that one left unsettled. Each receipt carries the verdicts its
    own cycle harvested, the last harvest where a cycle recorded none. A push the state holds as `unpublished`
    names the relaunch that settles it.
    """
    pushes, replies, asks, blocking, adoption, batches = [], [], [], [], None, {}
    for actions in cycles:
        asks += actions.get('botAsks') or []
        harvest = actions.get('findings', findings)
        for lane in ('reviewPush', 'ciPush'):
            p = actions.get(lane)
            if p:
                pushes.append({'lane': lane, **p})
                if p.get('committed') is False:
                    blocking.append(f'nothing committed or published: {lane}: {cut(p.get("detail", ""))}; the verified fixes are '
                                    'uncommitted in the checkout')
                elif p.get('pass') is not True or p.get('committed') is None:
                    settle = unpublished and unpublished[:2] == (lane, p.get('sha'))
                    blocking.append(f'{"held" if p.get("held") else "uncertain"} publication: {lane}: {cut(p.get("detail", ""))}'
                                    + (f'; {unpublished[2]}' if settle else ''))
        for kind in ('refutedPosts', 'fixNotePosts', 'deferralPosts'):
            posts = actions.get(kind)
            if posts:
                replies += [{'batch': kind, 'findingVerdicts': finding_verdicts(harvest, r.get('commentId')), **r} for r in posts.get('receipts') or []]
                batches[kind] = posts
        adoption = actions.get('adoption') or adoption
    blocking += [f'reply batch did not pass: {kind}: {cut(posts.get("detail", ""))}'
                 for kind, posts in batches.items() if posts.get('pass') is not True]
    if adoption and adoption.get('publication') not in ('pushed', 'already-published', None):
        blocking.append(f'uncertain publication: adoption {adoption.get("from", "")[:8]}..{adoption.get("to", "")[:8]}: {adoption.get("publication")}')
    return {'pushes': pushes, 'replies': replies, 'botAsks': asks, 'adoption': adoption}, blocking


ATTENTION = ('check', 'cell', 'state', 'verdict', 'key', 'complete', 'files')


def ci_summary(ci, keys=False):
    """Counts by verdict, accepted and the gates apart; complete rig-side or accepted failures as their cells per check, or
    with keys as {cell, key}; every other failure by the fields a caller acts on, its firstError cut."""
    failures = ci.get('realFailures') or []
    settled = lambda f: f.get('complete') is True and f.get('state') in ('accepted', 'rigSide')
    cells = {}
    for f in filter(settled, failures):
        cells.setdefault(f.get('check'), []).append({'cell': f.get('cell'), 'key': f.get('key')} if keys else f.get('cell'))
    return {'status': ci.get('status'), 'headSha': ci.get('headSha'), 'infraRerun': ci.get('infraRerun'),
            'verdicts': dict(Counter(f.get('verdict') if f.get('state') in ('rigSide', 'real', 'unclassified') else f.get('state') for f in failures)),
            'settledCells': cells,
            'attention': [{**{k: f.get(k) for k in ATTENTION}, 'firstError': cut(f.get('firstError', ''))}
                          for f in failures if not settled(f)]}


def carried(line, result):
    """Whether the result holds the handoff or settlement record this log line reports."""
    result = result or {}
    m = next(filter(None, (p.match(line) for p in HANDED)), None)
    if m:
        return any(str(h.get('commentId')) == m['c'] for h in result.get('handoffs') or [])
    m = SETTLED.match(line)
    return bool(m) and any(str(st.get('commentId')) == m['c'] and str(st.get('replyId')) == m['r'] and st.get('outcome') == 'settled'
                           for st in result.get('settlements') or [])


def logs(lines, result=None):
    """Every log line cut to CUT, except: "not fixing" CI lines are counted, as ci lists those failures; a line whose record
    the result carries is dropped;
    a cycle summary keeps its header line, its table carried by observation; and the lines of one COLLAPSED pattern become one."""
    kept, counted, groups = [], 0, {}
    for l in lines or []:
        m = next(filter(None, (p.match(l) for p in COLLAPSED)), None)
        if NOT_FIXING.match(l):
            counted += 1
        elif carried(l, result):
            pass
        elif m:
            key = (m['pre'], m['post'])
            if key not in groups:
                groups[key] = []
                kept.append(key)
            groups[key].append(m['value'])
        else:
            head, _, table = l.partition('\n') if SUMMARY.match(l) else (l, '', '')
            l = f'{head} … ({table.count(chr(10)) + 1} more lines in the output\'s logs)' if table else l
            kept.append(l if len(l) <= CUT else f'{l[:CUT]}… ({len(l)} chars; whole line in the output\'s logs)')
    kept = [k if isinstance(k, str) else collapsed(*k, groups[k]) for k in kept]
    return kept + ([f'({counted} "not fixing" CI failure lines, one per failure listed under ci)'] if counted else [])


def collapsed(pre, post, values):
    """One line for a pattern's lines: its distinct values in first-seen order, and how many lines there were."""
    if len(values) == 1:
        return f'{pre}{values[0]}{post}'
    return f'{pre}{{{", ".join(dict.fromkeys(values))}}}{post} ({len(values)} lines)'


def ide_drift(line):
    """The workflow's IDE_DRIFT rule over a `git status --porcelain` line: every path it names lies under an .idea/ directory."""
    return all(IDE_DRIFT.match(p) for p in line[3:].split(' -> '))


def pinned_by(ref, notes):
    """The config of the state a stateRef names, or None with a note saying why."""
    try:
        result = ((load_output(ref['outputFile']) or {}).get('result') or {})
    except Unusable as e:
        notes.append(f'the stateRef\'s pinned arguments are unread: {e}')
        return None
    config = (result.get('state') or {}).get('config')
    if result.get('stateDigest') != ref['digest'] or not isinstance(config, dict):
        notes.append(f"the stateRef's output holds no state of digest {ref['digest']}: its pinned arguments are unread")
        return None
    return config


TABLE_CUT = 90


def md_cell(text, limit=TABLE_CUT):
    """One table cell: cut as cut() does, then its backslashes and pipes escaped."""
    text = cut('' if text is None else text, limit)
    return text.replace('\\', '\\\\').replace('|', '\\|') or '-'


def reply_text(reply):
    if not reply:
        return '-'
    how = {'refutedPosts': 'refutation', 'deferralPosts': 'deferral', 'fixNotePosts': 'fix note'}.get(reply.get('how'), reply.get('how'))
    return ' '.join(x for x in (how, str(reply['replyId']) if reply.get('replyId') else '', 'settled' if reply.get('settled') else
                                f"not settled: {reply.get('error') or 'unknown'}") if x)


def findings_table(rollup):
    """The launch's rows as Markdown under a coverage line; never an empty table read as a clean launch."""
    if not isinstance(rollup, dict):
        return 'findings unavailable'
    if 'rows' not in rollup:
        return 'findings unavailable (older output)'
    rows, observed = rollup.get('rows') or [], rollup.get('observed') or {}
    coverage = []
    for lane, key, name in (('review', 'reviews', 'reviews'), ('ci', 'ci', 'CI')):
        count = sum(r.get('lane') == lane for r in rows)
        coverage.append(f'{name}: {count} row(s)' if count else f'{name}: no findings reported' if observed.get(key) else f'{name} not observed')
    if not rows:
        return '; '.join(coverage)
    head = ['Source', 'Where', 'Finding', 'Verdict', 'Outcome', 'Commit', 'Reply']
    body = [[md_cell(r.get('source'), 24), md_cell(r.get('at') if r.get('lane') == 'review' else r.get('cell'), 40),
             md_cell(r.get('claim') if r.get('lane') == 'review' else r.get('firstError')), md_cell(r.get('verdict'), 12),
             md_cell(r.get('outcome')), md_cell((r.get('repair') or {}).get('sha'), 40), md_cell(reply_text(r.get('reply')), 60)] for r in rows]
    width = [max(len(c) for c in col) for col in zip(head, *body)]
    line = lambda cells: '| ' + ' | '.join(c.ljust(w) for c, w in zip(cells, width)) + ' |'
    return '\n'.join(['; '.join(coverage), '', line(head), line(['-' * w for w in width]), *map(line, body)])


def checkout(path):
    return {'branch': git('-C', path, 'rev-parse', '--abbrev-ref', 'HEAD').strip(),
            'head': git('-C', path, 'rev-parse', 'HEAD').strip(),
            'dirty': [l for l in git('-C', path, 'status', '--porcelain').splitlines() if l]}


def summarize(output, output_path, state_ref=None, tree=None, keys=False):
    blockers, notes = [], []
    summary = {'launch': None, 'result': None, 'stateRef': None, 'budget': None, 'pinned': None, 'observation': None, 'receipts': None,
               'findingsTable': 'findings unavailable', 'logs': [], 'checkout': tree, 'blockers': blockers, 'notes': notes}
    result = output.get('result') if output else None
    if output is None:
        blockers.append('the output file is empty: the launch threw before returning a result (its error is in the Workflow tool result)')
    else:
        summary['launch'] = {'agents': output.get('agentCount'), 'tokens': output.get('totalTokens'), 'secs': elapsed(output.get('workflowProgress'))}
        summary['logs'] = logs(output.get('logs'), output.get('result'))
        if not isinstance(result, dict):
            blockers.append('the output carries no result object')
    if isinstance(result, dict):
        summary['result'] = {k: v for k, v in result.items() if k not in CONDENSED}
        summary['findingsTable'] = findings_table(result.get('rollup'))
        if result.get('state') and result.get('stateDigest'):
            summary['stateRef'] = {'outputFile': output_path, 'digest': result['stateDigest']}
            used, most = result['state'].get('cyclesUsed'), result['state'].get('maxCycles')
            summary['budget'] = {'cyclesUsed': used, 'maxCycles': most}
            summary['pinned'] = result['state'].get('config')
            if result.get('pass') is not True and result.get('reason') not in ENDED and isinstance(used, int) and isinstance(most, int) and used >= most:
                blockers.append(f'cycle budget spent: {used} of {most}; a relaunch needs a larger maxCycles, the user\'s decision')
        if result.get('stateTooLarge'):
            blockers.append(f"the returned state is {result['stateTooLarge']} bytes, over the {MAX} a launch loads: no launch can continue "
                            'from it; keep the output file and report it, never reset or reconstruct the state')
        if result.get('reason') in REFUSED:
            blockers.append(REFUSED[result['reason']])
        if result.get('reason') in ENDED:
            notes.append(ENDED[result['reason']])
        ask = result.get('coderabbitAsk') if isinstance(result.get('coderabbitAsk'), dict) else None
        if ask and result.get('reason') == 'coderabbit-unreviewed':
            blockers.append(coderabbit_blocker(ask, result.get('head')))
        else:
            if result.get('reason') == 'greptile-unreviewed' and result.get('greptileRetry') is True:
                blockers.append(GREPTILE_RETRY)
            elif result.get('reason') in STALLED:
                blockers.append(STALLED[result['reason']])
            if ask and result.get('reason') != 'coderabbit-rate-limited':
                notes.append(f'CodeRabbit has not reviewed the head; {relaunch_ask(ask)}')
        if result.get('reason') == 'ci-stuck' and isinstance(result.get('ciRecovery'), dict):
            blockers.append(ci_recovery(result['ciRecovery']))
        if result.get('reason') == 'ci-awaiting-approval':
            runs = result.get('awaitingApproval') if isinstance(result.get('awaitingApproval'), list) else []
            blockers.append(f"the head's Actions runs {cut(', '.join(map(str, runs))) or '(unnamed)'} wait for a maintainer to approve "
                            "them on GitHub (#545): no failure, and nothing here approves or re-runs them; relaunch once they are approved")
        if result.get('reason') == 'human-review-pending':
            blockers += [waiting_comment(w) for w in result.get('humanWaiting') or [] if isinstance(w, dict)]
        if result.get('reason') == 'held-awaiting-caller':
            blockers += [f"finding {h.get('findingId')} on comment {h.get('commentId')} is held for the caller, and another launch "
                         f"cannot lift it: {cut(h.get('reason') or '')}" for h in result.get('held') or []]
        blockers += [withheld_blocker(w) for w in result.get('withheld') or [] if isinstance(w, dict)]
        obs = result.get('observation') or {}
        reviews, ci, actions = obs.get('reviews') or {}, obs.get('ci'), obs.get('actions') or {}
        summary['observation'] = {
            'lane': obs.get('lane'), 'reviewedHead': obs.get('reviewedHead'), 'fingerprint': reviews.get('fingerprint'),
            'bots': [{'bot': b.get('bot'), 'state': b.get('state'), 'kind': b.get('kind'), 'sha': b.get('sha'),
                      'reason': cut(b.get('reason') or ''), 'evidence': [cut(e) for e in b.get('evidence') or []], 'retryAt': b.get('retryAt')}
                     for b in reviews.get('bots') or []],
            'findings': [{'id': f.get('findingId'), 'digest': f.get('commentDigest'), 'source': f.get('source'), 'verdict': f.get('verdict'),
                          'at': f'{f.get("file")}:{f.get("line")}', **({'held': cut(f['hold'])} if f.get('hold') else {})}
                         for f in reviews.get('findings') or []],
            'ci': ci and ci_summary(ci, keys),
        }
        # A launch that ran several cycles lists each cycle's actions; an older output has the last one only.
        pending = (result.get('state') or {}).get('pending')
        unpublished = unpublished_repair(pending)
        summary['receipts'], blocking = receipts(obs.get('launchActions') or [actions], reviews.get('findings') or [], unpublished)
        blockers += blocking
        if actions.get('error'):
            blockers.append(f'action error: {cut(actions["error"])}' + (f'; {REVALIDATE}' if result.get('reason') in REVALIDATED else ''))
        unsettled = {st.get('commentId'): f"settlement {st.get('outcome')}: {cut(st.get('why') or '')}"
                     for st in result.get('settlements') or [] if st.get('outcome') != 'settled'}
        for h in result.get('handoffs') or []:
            blockers.append(f"comment {h.get('commentId')} is the caller's to answer (chief's reply takeover rule), then to settle through replySettlements: {cut(h.get('why') or '')}"
                            + (f"; draft: {cut(h['draft'])}" if h.get('draft') else '')
                            + (f"; rejudge requested: {cut(h['rejudge'].get('reason') or '')}" if isinstance(h.get('rejudge'), dict) else '')
                            + (f"; {unsettled.pop(h.get('commentId'))}" if h.get('commentId') in unsettled else ''))
        blockers += [f'comment {c}: {why}' for c, why in unsettled.items()]
        if result.get('unreviewed'):
            notes.append('passed with reviewer(s) that did not review the head: ' + '; '.join(
                f"{b.get('bot')} {b.get('state')}{'/' + b['kind'] if b.get('kind') else ''} ({cut(b.get('reason') or '')})" for b in result['unreviewed']))
        for u in result.get('sonarUnmarked') or []:
            last = u.get('last') or {}
            blockers.append(f"SonarCloud issue of comment {u.get('commentId')} not marked false positive: "
                            f"{last.get('outcome', 'not asked')}{': ' + cut(last['detail']) if last.get('detail') else ''}; {sonar_route(last)}")
        for f in (ci or {}).get('realFailures') or []:
            if f.get('complete') is not True:
                blockers.append(f'CI evidence incomplete for {f.get("check")} / {f.get("cell")}: '
                                + (RECOLLECT if recollected(f) else UNRECOLLECTED))
        # reviewedHead is where the last cycle began; a push it made moves the state past it.
        heads = {k: v for k, v in (('result', result.get('head')), ('state', (result.get('state') or {}).get('expectedHead')),
                                   ('checkout', tree and tree['head'])) if v}
        if len(set(heads.values())) > 1:
            # the checkout at the unpublished repair, every other head at its parent
            repair = unpublished and (heads.get('checkout') == unpublished[1]
                                      and {v for k, v in heads.items() if k != 'checkout'} == {pending.get('parent')})
            blockers.append(f'heads disagree: {heads}' + (f'; {unpublished[3]}' if repair else ''))
    dirty = [l for l in (tree or {}).get('dirty') or [] if not ide_drift(l)]
    if tree and len(dirty) < len(tree['dirty']):
        notes.append(f'ignoring {len(tree["dirty"]) - len(dirty)} dirty .idea/ path(s) (IDE metadata)')
    if dirty:
        blockers.append(f'the checkout is dirty: {dirty[:10]}')
    if summary['stateRef'] is None and state_ref:
        summary['stateRef'] = state_ref
        notes.append('this launch returned no new state: continue from the stateRef it was given')
        summary['pinned'] = pinned_by(state_ref, notes)
    return summary


def kept(output_path, digest):
    """A copy of the output at output_path, holding the state of digest, under STATES: its path once read back whole,
    the same name for the same bytes, so a second reading reuses it."""
    if not (isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{8}', digest)):  # it names the file
        raise Unusable(f'the state digest {digest!r} is not 8 hex digits')
    raw = Path(output_path).read_bytes()
    path = STATES / f'{digest}-{hashlib.sha256(raw).hexdigest()[:16]}.json'
    # workflows/pr-babysit.js's stateRef rule: the path goes into a shell command
    if not re.fullmatch(r'(?:[A-Za-z]:)?/(?!/)[A-Za-z0-9._ /-]+', path.as_posix()) or '..' in path.as_posix():
        raise Unusable(f'{path.as_posix()} is not a plain absolute path the workflow takes as a stateRef')
    if not (path.is_file() and path.read_bytes() == raw):
        STATES.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=STATES, prefix=f'.{path.name}.')
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            windows.replace(tmp, path)  # Windows: retried while another reader has it open
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    synced_dirs(STATES)  # also when reusing a copy an earlier attempt renamed in but never synced
    if ((load_output(path) or {}).get('result') or {}).get('stateDigest') != digest:
        raise Unusable(f'{path} does not read back with state digest {digest}')
    return path.as_posix()


def collect(argv):
    p = Parser(prog='launch_result.py', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--output', required=True)
    p.add_argument('--state-ref')
    p.add_argument('--checkout')
    p.add_argument('--keys', action='store_true')
    a = p.parse_args(argv)
    ref = None
    if a.state_ref:
        file, sep, digest = a.state_ref.rpartition(':')
        if not sep or not file or not re.fullmatch(r'[0-9a-f]{8}', digest):
            raise Unusable(f'--state-ref must be FILE:DIGEST with an 8-hex digest, not {a.state_ref!r}')
        ref = {'outputFile': file, 'digest': digest}
    output_path = Path(a.output).resolve().as_posix()
    summary = summarize(load_output(a.output), output_path, ref, checkout(a.checkout) if a.checkout else None, a.keys)
    fresh = summary['stateRef']
    if fresh and fresh['outputFile'] == output_path:
        try:
            fresh['outputFile'] = kept(output_path, fresh['digest'])
        except (OSError, Unusable) as e:
            summary['notes'].append(f'the state is not kept outside the Workflow task directory ({e}): the stateRef names the '
                                    "launch's own output, which a host reset wipes; copy it elsewhere before relying on it")
    return summary


if __name__ == '__main__':
    sys.exit(report(collect, sys.argv[1:]))
