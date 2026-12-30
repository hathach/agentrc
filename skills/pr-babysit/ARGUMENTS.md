# pr-babysit arguments

The `args` object `workflows/pr-babysit.js` takes (installed as `"${AGENTRC_DIR:-$HOME/.claude}/workflows/pr-babysit.js"`).
A key not listed here throws before anything runs.

- `pr` (number, required).
- `repo`: `OWNER/NAME`, the repository `pr` belongs to (a fork PR's base
  repository); every script's gh call names it. Omitted, a resumed launch takes
  its state's, and a first launch the one the checkout's remotes name alone:
  the remote marked `gh-resolved` (`gh repo set-default`), else the only GitHub
  repository any remote names; with several and none marked, preflight stops
  rather than guess. A state continues only its own repository: another refuses
  the launch. Per launch.
- `python`: the interpreter every script runs under, a path or command name,
  the `stateRef` load included. Omitted, the load and preflight run `python3`,
  and every later script the absolute path that interpreter reports; nothing
  searches for another. Preflight checks it imports what the lanes need (PyYAML
  while a bot is waited on) and stops `python-unusable` naming what is missing.
  Per launch.
- `shell`: `bash` (default) or `powershell`, the shell every relay command is
  written for. `powershell` is for a Windows host that runs no bash (no Git
  Bash): each command is Windows PowerShell 5.1 code the relay runs in its
  PowerShell tool, a script's input file handed over in `AGENTRC_STDIN` (no
  `<`), `python` defaults to `python` (a python.org install has no
  `python3.exe`), and `build.py` runs the build in Windows PowerShell, so a
  `build` command, and the contract a resolver reads for one, is PowerShell
  code. A relay without the tool its launch's shell needs stops the launch at
  `emit:dir`, naming the other value. A `powershell` launch's state pins it: a
  continuation passes it again (`launch_result.py`'s `pinned`).
- `reviewers`: of `copilot`, `coderabbit`, `greptile`, `code-scanning`;
  default `['coderabbit', 'greptile', 'code-scanning']`; `[]` runs no review lane.
  Either way harvest.py reads the comments of the people the repository trusts
  each cycle, again right before each push and the fix notes after it, before
  the refutations and before the deferrals are posted, before settling on the
  caller's `replySettlements`, before a CI recovery cancels and re-runs
  orphaned runs, and before an adoption's push: one that waits for an
  answer stops
  `human-review-pending` before anything more is asked, fixed, answered or
  pushed, listing it in `humanWaiting` for the human to settle; a repair it
  holds stays committed, unpublished, as the state's `pending` candidate at
  stage `push-held`.
- `autoRun`: the reviewers that run on every push and gate done; default
  `reviewers` without `copilot` and `code-scanning`, which are only harvested.
  Every reviewer is reported with its state; only these are waited on, which is
  not a review: a pass lists each reviewer whose state was read and is not a
  review of the head in `unreviewed`. Only a trigger switch makes one required.
- `maxCycles`: cycle ceiling, default 32, counting a cycle that only waited on
  CI or bots, but not one that, under `coderabbitTrigger`, only waited out
  CodeRabbit's rate limit or an ask's turn behind another PR's; a resumed
  launch defaults to its state's.
- `autoPush` (default false, a dry run: fixes left uncommitted, nothing posted)
  and `markSonar` (needs `autoPush` and `SONAR_TOKEN`: marks the SonarCloud
  issue behind a refuted code-scanning comment, or a fixed one SonarCloud still
  flags, false positive): per launch, never restored from a state.
- `coderabbitTrigger` (boolean, default false): set in the repository's
  `CLAUDE.md` when CodeRabbit skips every push for a manual review (a
  repository below its open-source threshold). Once per head, ticks
  the "Trigger review" box of CodeRabbit's summary comment when the head was
  skipped that way (a status or check run titled `Review skipped: manual review
  required`, or a bare skip whose summary holds the box or says so), then waits
  for the review up to the silent-bot cap. Once
  per head too, it comments `@coderabbitai review` instead when that tick
  failed (a summary with no box to tick, a failed edit), unless the box reads
  ticked or such a comment follows the head event, when GitHub refused that
  tick, when CodeRabbit's
  review of the head failed (such as a `Review failed` check run), and
  `@coderabbitai full review` when it skipped the head with no files to review
  (a `No files to review` check run, such as on an adopted merge of the base
  whose net diff it reviewed on an earlier head; an incremental `review` would
  answer the same skip), each unless such a comment follows the head event.
  That skip is never read as a review. A rate limit leaves no box: once
  limited, the account's repositories share one included review about every
  hour, so the launch waits the limit out, up to `coderabbitWaitHours`, commenting
  `@coderabbitai review` when its turn comes, no earlier than a minute past
  the later of the reset (an hour after it first saw the limit when no reset
  reads) and an hour after its last attempt, then waiting for the review up to
  the cap. One user's launches on one host take turns (#664):
  `coderabbit_trigger.py` keeps a record per repository owner under
  `${XDG_STATE_HOME:-~/.local/state}/agentrc/pr-babysit/coderabbit/`, a head
  joins it when its limit is first seen, and one request is posted in a
  window, by the head that has waited longest; a head that does not call
  within five minutes of its turn is passed, and a record that does not read
  blocks every ask, the tick included, until it is repaired or moved aside.
  The tick and the once-per-head requests above go by the record too: each is
  recorded as the window's ask, and while another PR waits out a limit there
  it is deferred to its turn, which is no ask of the head and is waited for
  like a limit, up to `coderabbitWaitHours`; with no limit waited out it is
  made at once, as an account that is not limited reviews several PRs an hour.
  A head with nothing left to ask gives its place up, by one call that posts
  nothing, when it reads reviewed or paused, was replaced or its PR ended.
  While another reviewer is still waited on, that one sets the pace and the
  waiting ask makes no call before its time.
  The order holds only there: another host or user and a request typed by hand
  on another PR spend the same quota outside it, and no request is timed to a
  fresh reset. A tick or request that failed before its write asked nothing
  and is not counted: it is tried once more in the launch, a limited head's
  request once more in each window, and else left for a relaunch, which asks
  it. A request GitHub refused is made again no earlier than the script says,
  an hour on, up to `coderabbitWaitHours` (`refused: true` beside `deferred`
  below). One that may have posted, its answer lost included, counts, and
  waits for the next window. A tick that failed before this
  fallback existed, recorded in a state, still gets its one comment from a
  relaunch. The first launch with the switch latches the run, as
  `greptileTrigger` does: every later head needs CodeRabbit's review, a launch
  without the switch waits on an earlier ask and asks nothing, and a head left
  unreviewed (a failed tick and request, no review within the cap, a skip with
  nothing more to ask) stops `coderabbit-unreviewed`, never a pass. That stop,
  and any other with CodeRabbit's last reading of the head no review, returns
  `coderabbitAsk`: the asks made on the head, the one a relaunch would still
  make, if any, for a limit `nextAt`, when the next request is due, with
  `pastWait: true` when that is past `coderabbitWaitHours`, the same two with
  `deferred: true` for a tick or request still waiting for its turn, and
  `nothingToReview: true` when the reading is a no-files skip, or
  `tooManyFiles`, its reason, when the PR is over CodeRabbit's file limit,
  which no ask or wait changes; beside `nextAt`, `waitEnds` is when
  `coderabbitWaitHours` run out.
  Needs `autoPush` and `coderabbit` in `autoRun`; the switch itself is never
  restored from a state.
- `coderabbitWaitHours` (integer >= 1, default 6; a resumed launch defaults
  to its state's): how long a head may wait out CodeRabbit's rate limit under
  `coderabbitTrigger`, counted from the run's first sight of the limit on that
  head, or from the first deferral of its tick or request when that came
  first. When the head's next turn to ask falls later, nothing more is asked
  and no wait begun, though the review a request already made may have started
  is still waited for up to the cap: once no other reviewer is waited on, the
  launch stops `coderabbit-rate-limited`, never a pass, with `waitingSince`,
  `limitedSince` (null on a head never limited itself) and `waitHours`, that
  turn in `coderabbitAsk.nextAt`. A relaunch from its
  state stops the same way; only a larger value, the user's to grant, waits
  on.
- `greptileTrigger` (boolean, default false): set in the repository's
  `CLAUDE.md` when Greptile reviews only on PR open, so a pushed head is
  reviewed only on request. Greptile is then waited on, as if in `autoRun`.
  Once per head, when Greptile has stayed absent for 2 minutes, comments
  exactly `@greptileai` (`greptile_trigger.py`), then waits for the review up
  to the silent-bot cap counted from the request. A head Greptile already
  reviewed or is scoring is never asked about. The first launch with the switch
  latches the run: its state requires Greptile's review of every later head,
  so a launch without the switch keeps waiting on Greptile, asking nothing. A
  request whose read failed before it claimed the head, so posted nothing, is
  asked once more on that head, by the next cycle or, with none left, a
  relaunch from the state (that stop carries `greptileRetry: true`); any other
  failed, uncertain or ambiguous request, or no review within the
  cap, stops `greptile-unreviewed`, never a pass. A rate-limited Greptile (its pause
  notice; the limit is monthly) is not waited for: the pass lists it in
  `unreviewed`. Greptile posts that notice on one PR only, so an absent
  Greptile is read against the newest one on the PRs it last reviewed, until
  a newer Greptile review on any PR updated since or the date the notice says
  reviews resume, and is asked nothing while it stands; with more such PRs
  than one search page holds it reads unknown. Needs `autoPush` and `greptile` in
  `reviewers`; the switch itself is never restored from a state.
- `checkoutDir`: the PR checkout, default the session directory. Dirty `.idea/`
  paths are ignored; any other pre-existing edit refuses the start. A resume
  that leaves it out continues in the state's `checkoutDir` when that is the
  session directory's worktree; one that names another refuses.
- `protected`: regex over repo-relative paths, or a list of them, that adds to a baseline applied
  with or without it, the checks that gate the PR: everything under
  `.github/workflows/`; in any directory, since Claude Code and Codex read
  nested ones too, `.claude` and `.agents`, each as a bare name (a tracked
  symlink) or anything under it, `CLAUDE.md`, `AGENTS.md` and
  `REVIEW.md`; and the top-level `.pre-commit-config.yaml`. A path in either
  is protected: kept out of every fix scope (a review fix needing one is
  withheld, a CI fix's guess at one dropped) and never committed or
  published; an adopted chain may carry one only in commits the PR already
  has, in a merge from the base that takes either parent's version of it, or
  as `adoptProtected` or `adoptReviewedProtected` permits.
  A withheld fix, like one with no file scope, holds back none beside it: the
  verified rest is built, checked, pushed and answered, except a comment that
  also holds a withheld finding, which gets no fix note, and the launch stops
  `fixes-withheld`, the push in that cycle's `history` entry (`reviewPush` or
  `ciPush`). Any stop of that cycle names the withheld fixes in `withheld`;
  they are never fixed, answered or held for the caller. A state records the
  regexes passed as a list, never the baseline, and it only grows: a
  continuation gives the pinned value (`launch_result.py`'s `pinned`) or any
  regex, whatever the state lacks is added, and none it holds is dropped.
  One that gives none while the state holds some is refused, naming them. A
  state from before the list (`null`, or one regex) continues the same way,
  its cycles, answers, clocks and caches kept.
- `reserved`: `[{ area, paths?, symbols? }]`, design areas the caller keeps
  for its own decision, one entry per `area` (what it covers, in words), with
  any plain repo-relative `paths` and `symbols` in them that help place it. A
  finding-verifier judges each valid finding's fix against them before any
  writer runs: one whose fix would change an area, or that it cannot judge
  outside them, is held for the caller like a caller hold, never fixed or
  published, and its row and the `held-awaiting-caller` stop carry its
  `proposedFix`. The caller lifts a hold by deferring the finding or narrowing
  the areas. Kept in the state: a launch that names none keeps the last given.
- `generated`: regex over repo-relative paths a fixer's build regenerates; a
  plain modification to one is admitted into the commit on the caller's word
  that the repository hooks validate it.
- `build`: verify command, `<BUILD>` for a fresh build directory and `<BASE>`
  for the merge-base of HEAD and the PR's base as GitHub records it
  (`baseRefOid`), carrying any environment setup it needs; a base not in the
  checkout stops `build-unverifiable`: fetch it. Default the repository's build
  contract, its setup and the tools it requires resolved with it, every built
  target's or board family's included, a missing one stopping
  `build-unverifiable` rather than failing the batch; per launch. A resolved
  command selecting its targets from a change takes `<BASE>` for its base: one
  whose `--base X` or `--base=X`, the only base syntax checked, names anything
  but a whole `<BASE>` is a resolution failure, `build-unverifiable`, and
  a given `build` is run as given. Only a tool the resolver names is checked
  before the build: one only a build wrapper invokes and the contract never
  names still fails the build as unverified. The resolver also names each
  board family the command builds, with its setup, tools and the SDK or
  submodule directories it needs, a missing or empty one stopping
  `build-unverifiable` too; Espressif's export script and `idf.py` are added
  whatever it gave. Its families are checked against the list the contract or
  its tool prints, when there is one; the log says when there is none, and a
  family it then missed can still fail the batch. The build runs detached and is
  waited on over calls of at most nine minutes each, up to 180 minutes; one
  past that is stopped, process tree included, and stops `build-unverifiable`
  with `timedOut: true`, apart from a build that failed. A command that exits 2
  refusing its own arguments (build.py's `usageError`) built nothing and stops
  `build-unverifiable` too. Every `build-unverifiable` and
  `fix-verification-failed` stop leaves the fixes uncommitted for the caller's
  review and names the paths their writers were given in `uncommitted`.
- `hooksEnv`: `{ NAME: value }`, environment the repository's hooks need, for
  the hook runs, on the fix and on HEAD, for the commit that runs the rest of
  them, and for preflight's look for the bash they need on Windows; `build`
  keeps its own setup. A value is literal, no variable or `~` expanded, so a
  path is absolute, and never a secret: it is stored in the evidence and
  request files. `SKIP`, `GIT_*`, `AGENTRC_EMIT*` and
  `AGENTRC_STDIN*` are refused. Per launch.
  The hooks run detached like the build, up to 180 minutes, and the commit
  takes the sealed evidence of that run instead of running them again; other
  content, paths or environment than it covers commits nothing. Files a hook
  regenerates join the commit after a second run over all of its paths, which
  must change nothing more. A refused commit leaves the verified fixes
  uncommitted (`push-failed`, `committed: false`). Under
  `shell: 'powershell'`, a local hook that runs bash, by its `entry`, a `.sh`
  file or a shell shebang, stops `hooks-need-bash` before any writer when the
  host has none, naming the hooks in `hooks`: make the repair by hand and
  rejoin it by `adoptHead`, or launch where bash is. A hook that calls bash
  only inside another program is not seen and fails as that hook.
- `ciWait`: minutes to wait on pending checks, default 30. CodeRabbit's own
  check is left out when coderabbit is in `autoRun` and the review lane runs:
  the review lane waits on it. A head with no other check registered settles
  green at the CI wait's next slice boundary after the review lane's pass
  (normally within 3 minutes, a later slice up to 9), not after the whole
  wait; that pass is a grace period for checks that register late, not proof.
  An Actions run on the head that is unfinished with no pending job registered
  (one a concurrency group holds, a re-run not yet started) counts as a
  pending check, so it is waited on. Runs held for a maintainer's approval
  (completed/action_required, a fork PR's) are never green and never re-run:
  beside other pending work they are waited on with it, and a failure is
  handled first; once they are all that is left, accepted failures aside
  (which pass nothing while they stand), the CI lane stops
  `ci-awaiting-approval`, naming them in `awaitingApproval`, after the review
  lane's work settles; a review-lane push supersedes them, the new head read
  again. The launch approves nothing. Where the same checks stay pending through
  two whole waits (`ci-stuck`), the launch first runs `ci_recover.py` once per
  head: a run still `queued` with no job past `ciWait`, after which a newer
  run in the repository completed, and that no concurrency group can be
  holding, is cancelled and re-run whole, each step once per run attempt
  under a record in the git common dir. A recovery, or a run that completed
  rather than cancelled (`completed`, not re-run), re-arms the CI wait and is
  never green; any other outcome stops `ci-stuck` with `ciRecovery`: its
  outcome, and each run's evidence, step and record. A GitHub rate limit on
  its reads (`limited` when nothing was sent, else `uncertain`) stops
  `github-rate-limited`, and a relaunch after the reset runs it again.
- `ciNotes`: what the caller established about this PR's CI, handed to the
  judge verbatim; it never revises a placed verdict stored on the head, while
  a stored unclassified failure is judged again once the notes change.
- `acceptedFailures`: `[{ key, reason, scope }]`, `key` the 16-hex one the
  result shows beside a failure: never fixed, and a run red only from them
  passes, listing them. A key covers every failure shown with it, such as
  two HIL cells failing the same way. Per launch.
- `skippedFailures`: `[{ key, cells, rig, reason }]`, unplaced
  (`unclassified`) failures left to the owner of the rig they ran on, `key` as
  above and `cells` every cell it covers now, `null` for a failure with none.
  A skipped failure is not placed, judged again for new `ciNotes`, fixed or
  passed: it waits for the reviews, lets a gate stop as its own, then stops
  `ci-red-skipped`, listed in `skipped`. It holds only for a failure the state
  brought, on the same head, run and evidence: judged in this launch, changed
  since, placed by the watcher, incomplete, or covering other cells than
  `cells`, it is void, and the failure stops `ci-red-unclassified` as without
  it, `skipsVoid` saying why. Only `acceptedFailures` passes it, a key never
  in both. Per launch.
- `deferrals`: `[{ findingId, commentDigest, issueUrl, reason }]`: valid
  findings left to an existing issue, answered with it, on the caller's word
  that the issue covers the finding; without `issueUrl`,
  left as is by the PR owner's decision, answered with its reason. Kept in
  the state while the comment body stands. `{ issueUrl, reason }` alone is an
  out-of-scope topic, passed on every launch: a valid finding no deferral
  names is held from the fixer, unanswered, unless judged outside every
  topic's issue; the caller defers a held one by id.
- `replySettlements`: `[{ commentId, commentDigest, replyId, bodyDigest, headSha }]`:
  the caller's verified reply on a comment the result handed off, judged to
  answer it whole at `headSha`, `bodyDigest` as `reply.py`'s receipt or
  inspection gives it. Under `autoPush`, a cycle that harvests
  reviews settles it when `headSha` is the expected HEAD after any adoption,
  no point of the comment is held, and `reply.py --reuse` returns a settling
  receipt: both digests read back and, in a review thread, the thread
  resolved. The result's `settlements` say which settled and why the rest did
  not. An entry's `sonar: { how: 'refutation' | 'fixNote', note }`, `note` the
  reply body `bodyDigest` digests, makes a settled code-scanning comment owe
  its SonarCloud marking under `markSonar`, unless our earlier answer still
  owes one. Per launch.
- `yieldAfterCycle`: run one cycle and return the state for the next launch.
- `yieldOnChange`: run cycles up to `maxCycles` with both lanes, pausing (status
  `paused`, reason `yielded`) only after a cycle that pushed a repair, changed
  the handoffs, recorded a correction, or ended with no usable observation; a
  cycle that only waited (CI settling, bots pending, owed replies, a SonarCloud
  re-read) goes on in the same launch. A stop and the last cycle end the launch
  as without it. Not with `yieldAfterCycle` or a single lane.
- `lane`: `both` (default) or `reviews`; `reviews` runs the review lane alone,
  needs `yieldAfterCycle` and never declares the PR done.
- `state` or `stateRef: { outputFile, digest }`: a previous launch's state, or
  the saved output holding it and its `stateDigest`, loaded whole from the file
  `state_transfer.py` emits and checked against that digest. A `stateRef`
  loads a state of up to 8 MiB (compact ASCII JSON), past 384 KiB in parts
  that each fit a Workflow script file, an inline `state` one of up to 64 KiB;
  a launch whose returned state is larger says so (`stateTooLarge`), and
  nothing trims its decisions or debt. An array anywhere in a launch's result
  longer than the 4096 entries the runtime carries out of a workflow is saved
  as `{"#chunks": [runs of 4096]}`: a load joins the state's back before its
  digest is checked, and `launch_result.py` and `merge.py` read the output
  whole.
  `launch_result.py`'s `stateRef` names a copy it keeps outside the Workflow
  task directory, so a host reset does not take the state with it. Nothing
  prunes those copies by itself: one is needed only while a caller may
  continue from its `stateRef`; `retention.py` lists a finished PR's and
  deletes them with `--apply`. A candidate the state
  holds unpublished (a repair or an adoption whose push failed or went
  unread, or a repair whose push the people's comments held) that the live PR
  head now is exactly was published after all:
  preflight records it so, its failure kept as the evidence in the state's
  `last.reconciled`, and continues from it, debt, answers and decisions kept.
  Ancestry or a `rebasedHead` proves nothing: any other unpublished candidate
  still stops a resume `stale-head`, an adoption `adopt-pending` and a re-pin
  `rebase-refused`.
- `adoptHead`: full SHA of audited commits on top of the state's
  `expectedHead` (a caller's repair, or a push made outside the workflow):
  the chain is audited, published under `autoPush`, and the run continues
  from it; per launch. Without a pinned state (a first launch, or the state
  of one that stopped before its pin, such as `wrong-head`), the chain's base
  is the live PR head. A merge from the PR's base branch is one link, its
  paths those it leaves unlike both parents; it is from the base when the
  branch's live tip or the base GitHub recorded holds its second parent. That
  record is stale until the head is pushed, so a merge newer than it needs the
  live tip in the checkout (fetch the base branch), or the audit stops with
  `fetch it`. An empty commit is a link only when the PR head already has
  it, such as one pushed to resync the head. A PR that conflicts with its base
  stops `pr-conflicting`; the merge that resolves it rejoins by `adoptHead`.
  An `adoptHead` naming a repair reconciled as published has nothing left to
  adopt; a reconciled adoption retried is audited from its own base and read
  `already-published`.
- `adoptProtected`: exact repository-relative protected paths that a base
  merge in the `adoptHead` chain may change, such as a conflict resolved in a
  protected roster or a CI workflow; only with `adoptHead`, per launch. A path
  an unpublished ordinary commit of the chain also touches stays refused
  unless `adoptReviewedProtected` names every unpublished commit changing it,
  and writers and hooks stay bound by every protected path.
- `adoptReviewedProtected`: `[{ sha, paths }]`, `sha` a full 40-hex commit of
  the `adoptHead` chain and `paths` the exact protected paths it changes: the
  caller's word that those changes passed the review the paths require (such
  as the peer review a repository's `CLAUDE.md` asks for). Each unpublished
  commit changing a protected path needs its own entry naming that path, a
  rename both its names, a base merge included; approving one commit approves
  no other. Only with `adoptHead`, per launch; writers and hooks stay bound by
  every protected path.
- `rebasedHead`: full SHA of the PR head after a history rewrite (rebase,
  force-push) the user authorized: with the checkout at it and no unpublished
  candidate (one it names is reconciled as published, leaving nothing to
  re-pin), the state is re-pinned to it unaudited, keeping cycles used,
  answers, decisions, holds and deferrals; passed only on the user's word,
  never with `adoptHead`; per launch. Each fix note of ours whose cited commit
  the new head no longer holds, or whose commit no state recorded, comes back
  as a `rejudge` would, its reason naming the commit now carrying the same
  patch when exactly one does.
- `rejudge`: `[{ commentId, reason }]`: answered comments for the caller to
  judge again, such as replies citing code a rewrite dropped, resolved threads
  included; passed on the user's word, or under chief's rule for a reply of
  ours it has evidence is stale or wrong. Each must have
  an answer of ours in the state. It is handed off, `rejudge: { reason }` on
  the handoff beside any repair or edit, and stays so across launches until a
  `replySettlements` entry settles the comment; omit it once settled, since
  passing it again asks again. Per launch.
