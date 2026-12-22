---
name: headless-chief
description: Launch a headless `chief` (`claude -p --agent chief`) and follow its status lines and final report from the calling session. Use when handing a task worktree, such as a PR to babysit, to a headless chief.
---

# Headless chief

`scripts/chief_run.py` runs chief with streaming output and keeps what the
caller needs in one new directory per run. Chief begins a message that reports a change
with a status line (the rule in `agents/chief.md`); the script copies those
first lines to `progress.log`, so the caller tails a file.

```bash
R="${AGENTRC_DIR:-$HOME/.claude}/skills/headless-chief/scripts/chief_run.py"
python3 "$R" --out <new dir> --worktree <task worktree> --task-file <task.md> \
  --task <key> --permission-mode bypassPermissions
```

A session that may not use bypass, such as a project thread the desktop app holds to auto mode, passes
`--permission-mode auto`; the script then adds `--settings` with the tracked [`auto-profile.json`](auto-profile.json),
and refuses the launch (exit 2) when that profile is missing or unparsable. The profile keeps every auto-mode default,
adds the environment chief is entitled to, and sets `denyInsteadOfPrompting`, so a call that would wait on a prompt is
denied. The Workflow tool loads a script only from a path chief may read without asking, so the
script passes Read allow rules, never a writable `--add-dir`, for the installed workflows, the directories their links
resolve to and `agentrc-emit` in the worktree's git common dir.

In every mode the script also passes `--disallowedTools` with its `CHIEF_DENY` rules: merging a PR, approving one and
dismissing a review through `gh`, typed directly. They are session rules, so chief, its units and a workflow's agents
are all refused those, each refusal counted in `denied`; pr-babysit's `merge.py` runs `gh` itself and still merges
under a merge grant.
These are mistake guards; see [README](../../README.md)'s `--permissions` limitations.

**Auto-mode pilot.** Bypass stays the documented default until a pilot record shows chief runs in auto mode
unattended: three consecutive clean runs each of a full pr-babysit and a full HIL run, clean meaning no denial of an
action the task was entitled to (the exit line's `denied` count and `run.json`'s `denials` name each) and no turn ended
by the blocked-call limit. Judge it from the listed denials: a guard's or hook's expected refusal is no pilot failure,
only a denial of an action the task was entitled to is, and its fix goes into the profile. When `denied` exceeds the
50 `denials` lists, judge the rest from `stream.jsonl`: each `permission_denied` event and each `reject`
`permission_decision` in a user event's `tool_result_meta`; a run whose rest is not judged is not clean. A listed
entry whose `input` or `reason` ends in `…`, or does not show whether the action was entitled, is judged there too, by
its `id`: the `tool_use` with that id, its `permission_denied` event (a Read deny rule's and a hook's have none) and
its `reject` `permission_decision`. A run with an entry that cannot be matched there is not clean. A `reissue`
entry (in the stream, `decision_reason_code` `auto_mode_reissue_asked`, its `reason` in `message`) is no classifier
judgment: an entitled call it interrupted counts, and its fix follows the cause its `reason` names (for a changed
input, the hook that changed it), not the profile.

1. **Before launching**: take the target from the assignment, formed as the
   Report rule in `agents/chief.md` forms it (`owner/repo#N` and the task),
   asking only when it is ambiguous, and name `--out` after it. `--task` is that target as a key
   (`hathach/agentrc#490:accounting`, `owner/repo#N:babysit`), matched exactly and the same on every
   relaunch of the task, so its launches add up; a launch without one is a task of its own. A task that publishes to a PR carries
   its grant verbatim and its `Merge grant:` line, per the README's headless
   recipe.
2. **Launch** in the foreground: it checks the arguments, starts the
   launcher in its own session, prints its pid and returns. A chief
   runs as long as it needs; a background command would end it at the tool's
   time limit. A refused argument exits 2 at once. So does a worktree whose
   `.claude/workflows` or `.claude/agents` entries differ from the same-named
   agentrc copies installed in the user scope (`$CLAUDE_CONFIG_DIR`, else
   `~/.claude`), which they would shadow (an `install.py --project` link to
   this checkout is no copy); the message names the fix. The
   skill's hook denies `Workflow` and `Agent` calls in such a worktree for
   interactive sessions too. The `launcher: exit` line in `progress.log` is
   the end of the run;
   `kill <launcher pid>` stops it early. On Windows,
   `taskkill /T /F /PID <pid>` on the `launcher: started pid` line's pid
   does (exit line `claude exited 1`), never on the launcher pid, which
   loses the exit line; there only a chief chief_run started in a git
   repository counts as running, and a launcher that loses its run lock to
   another reports its exit 2 only on the `progress.log` exit line, after
   the launch returned 0.
3. **Watch** with Monitor on `tail -n +1 -F <dir>/progress.log`, its
   description, on every arm, the target, such as `chief hathach/tinyusb#3988
   babysit`. Each line is
   `<seq> <HH:MM:SS> <text>`: `launcher:` lines (started, session, a parse
   warning, `credit-guard waiting` and `wait over` when a 30 s look finds
   the README's credit guard holding the run's hooks for a plan limit to
   reset and later finds none, `denied <n>: <tool> <command or path> — <reason>`
   for each tool call a deny rule, the auto-mode classifier, a hook or a prompt nobody can answer refused, chief's or
   a unit's, the first 10 only, then one `denied: further denials are counted` line, exit),
   chief's `chief: <event> · ...` lines, and `note:` lines,
   a progress note, joined onto one line, that the model returned as a `thinking` block
   instead of text; a note can carry an event whose status line never came. An `attention`
   line is chief asking for something; relay it. Every line you relay,
   delivered by Monitor or read later, names the target, so parallel chiefs
   stay apart. Monitor expires after 30
   minutes: re-arm with `tail -n +<last seq received + 1> -F`, a few lines
   earlier when unsure.
4. **On exit**, stop the Monitor and read the lines it had not delivered;
   then read `report.md`, chief's final report, or, when there is none, the
   exit line and `stderr.log`. When it can table the session's cost, the
   launcher writes `scripts/run_cost.py`'s full output, the spend by Workflow run,
   stage and model in claude's own dollars, its breakouts and a time table, to
   `cost.md`, and puts its brief form, the Launches and Usage tables, into the
   report before chief's first `##` section. The exit line ends with `denied <n>`, the session's denial count in
   every permission mode, then the total, or `cost none` and why. `denied ?`, after a warning line, means the stream
   carried tool results but no permission decision, or one this reader cannot read: the count is unverified.
   Open the message that reports the exit, with or without `report.md`, with
   the target, and, unasked, relay verbatim the Launches
   table with its State line and chief's `Worth a look:` line, the Usage table,
   each launch's `Findings` table from chief's report, chief's decisions for
   the user, and a non-zero or `?` `denied` count with the denials `run.json` lists; a row that dwarfs the work it
   did is worth a word.
   The exit code, the number on the `launcher: exit` line, says how the run
   ended, not whether the task passed:

   | Exit | Meaning |
   |---|---|
   | 0 | chief ended with a report |
   | 1 | no final result, an error result, one without text, or one after which the session's end cut off chief's own work (a unit's background command still running, or killed after chief's last message; the exit line and the top of `report.md` name each task) |
   | 2 | bad arguments, `--out` already exists, a chief already runs in the worktree, its run lock cannot be taken (Windows), its `.claude` shadows agentrc's installed copies or cannot be read, or auto mode's profile is missing or unparsable |
   | 127 | `claude` could not start |
   | other | claude's own status; 128 + N when killed by signal N (not on Windows); 1 for a Windows NTSTATUS, named in hex on the exit line |

Leave the worktree to chief until it exits; remaining in-scope work goes into
its task. A signal to the launcher is passed
on to chief (not on Windows, step 2); the launcher still writes the exit
line. A relaunch needs a new `--out` and the same `--task`; its grant follows the README's
headless recipe.

Each launch is accounted for in `run.json` in `--out` and in the run ledger, which outlives it
(`scripts/run_ledger.py` names its path). A launch whose session ran also has, in `run.json` only, `denied`, the true
count (`null` when unverified), and `denials`, the first 50: each one's call `id`, `tool`, `input` (cut to 80
characters), `reason` (to 120) and `by` (`rule`, `classifier`, `prompt`, `hook` or `reissue`, auto mode asking for a
call again because its review no longer covers it, e.g. after a hook changed the input; a reason type claude adds later
passes through as it is). Both are best-effort
and measure only: a lost write can leave a launch missing or unfinished and a warning is attempted, so nothing here
can enforce a budget yet (#490). What a task has spent, from the ledger alone (launches before it, and their
`cost.md`, are not in it):

```bash
python3 "${AGENTRC_DIR:-$HOME/.claude}/skills/headless-chief/scripts/task_cost.py" [--task <key>] [--json]
```

A total is a plain sum only when every launch finished with a known cost and the ledger read whole; otherwise it
says what is known and what is missing: an unfinished launch has no end recorded, which does not mean it still
runs; a partial cost is a lower bound and an unknown one is not zero. The script's docstring has the rest.

The rest of the directory is for autopsy: `stream.jsonl` (every event,
raw), `stderr.log`, and `session`, whose id names the transcript:
`ls "${CLAUDE_CONFIG_DIR:-$HOME/.claude}"/projects/*/<id>.jsonl`.
