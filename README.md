# agentrc

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Build](https://github.com/hathach/agentrc/actions/workflows/tests.yml/badge.svg)](https://github.com/hathach/agentrc/actions/workflows/tests.yml)
[![Greptile: The War on Bugs](https://www.greptile.com/badge.svg)](https://www.greptile.com/?utm_source=oss_badge&utm_medium=readme&utm_campaign=greptile_for_open_source)
![CodeRabbit Pull Request Reviews](https://img.shields.io/coderabbit/prs/github/hathach/agentrc?utm_source=oss&utm_medium=github&utm_campaign=hathach%2Fagentrc&labelColor=171717&color=FF570A&link=https%3A%2F%2Fcoderabbit.ai&label=CodeRabbit+Reviews)

Personal agent config shared by Claude Code and Codex, versioned in git. It runs
on Linux and Windows, both tested in CI; [Windows](#windows) lists its setup and
the Linux-only parts. macOS is not supported.

```
install.py     symlinks chosen parts of this checkout into ~/.claude, ~/.codex and ~/.local/bin, or a project's .claude
instructions/  user.md, the user-wide instructions
CLAUDE.md      instructions for work in this repository
AGENTS.md      -> CLAUDE.md, for Codex
skills/        skills for both agents
agents/        <name>.md for both agents, plus <name>.toml for Codex
hooks/         Claude Code hooks, one folder each with a hooks.json
workflows/     saved workflows (Claude only)
bin/           commands for the human, such as lsusbt
statusline/    the Claude Code status line, its Codex usage fetcher and its session-PR helper
lib/           helpers the scripts share through their resolved path: windows.py (Windows runtime), greptile.py
tests/         unit tests for skill scripts, hooks and the installer
bench/         benchmark corpora and their runners; data too large for git is a test-data release asset
```

## Install

Every entry is a symlink, so edits are live. Each flag takes every entry of its kind; nothing is installed by default.
For use in a project, install into its work tree ([Per project](#per-project)):

```sh
git clone git@github.com:hathach/agentrc.git ~/code/agentrc
~/code/agentrc/install.py install --project ~/code/tinyusb --skill --agent --workflow
```

The user-wide install is the owner's personal mode; its `--claude-md` makes
`instructions/user.md`, the owner's own rules (hosts, sudo, document library),
every session's instructions:

```sh
~/code/agentrc/install.py install --skill --agent --workflow --bin --claude-md --statusline --permissions
~/code/agentrc/install.py remove --skill
```

- `--skill`: into `~/.claude/skills` and `~/.codex/skills`. A skill's hook of
  the same name links into `~/.claude/hooks` and its events are registered in
  `~/.claude/settings.json` (backed up the first time).
- `--agent`: the `.md` into `~/.claude/agents` and `~/.codex/agents`, the
  `.toml`, if any, into `~/.codex/agents`.
- `--workflow`: into `~/.claude/workflows`.
- `--bin`: each `bin/` command into `~/.local/bin`, which must be on `PATH`.
  `lsusbt` is `lsusb -t` with device names, serials and the HIL board each
  serial belongs to; its header lists the options.
- `--claude-md`: `instructions/user.md` as `~/.claude/CLAUDE.md`, and
  `~/.codex/AGENTS.md` to it, with the attribution guard (below) that
  enforces its authorship rule, registered as a skill's hook is.
- `--statusline`: the `statusline/` files into `~/.claude`, and `statusLine`
  in `~/.claude/settings.json`; `install` refuses if another one is set. The
  command names `$HOME/.claude`, so another `CLAUDE_CONFIG_DIR` can reuse it.
- `--permissions`: `install.py`'s `PERMISSIONS` rules into `permissions.deny`
  of `~/.claude/settings.json`, after the user's own, which Claude Code refuses
  in every permission mode, `bypassPermissions` too: reading SSH private keys
  and Claude's credentials. `~/.claude/.agentrc-permissions.json` names the
  rules `install` added: `install` takes out one that has left `PERMISSIONS`,
  and `remove` takes out only those, never an identical one the user had.
  Merging a PR, approving one and dismissing a review through `gh` are not
  among them, so an interactive session may do each on the user's word. A
  chief that `chief_run.py` launches, with the agents it starts, is denied
  them typed directly, in the Bash and PowerShell tools, by its `CHIEF_DENY`
  session rules ([headless-chief](skills/headless-chief/SKILL.md)); the
  PowerShell ones follow Claude Code's documented rule form and have not been
  run on native Windows. These session rules do
  not cover an interactive session's subagents and workflows or another
  headless launch (a `cowork` lane); for interactive `claude --agent chief`,
  `chief_guard.py` guards only chief's own calls. They are mistake guards
  with the standing of `chief_guard.py`, not isolation: a rule matches the
  command text, so a script, `bash -c`, `gh.exe`, a reordered command line
  (`gh pr -R o/r merge`), a GraphQL mutation, a hook and Codex all pass.

The target directories stay real, so local entries sit beside the links.
`install` refuses before touching anything if a target is a file or a
nonempty directory; `remove` never deletes one, and leaves CLAUDE.md links
that point elsewhere. Rerun after adding an entry: dead links into this repo
are pruned.

On a host that ran the former `install.py install --herdr-plugin`, run `herdr plugin unlink agentrc.worktree-children`
once to drop herdr's registration of the removed plugin.

Project repos such as tinyusb call these skills by bare name and expect this
install, user-wide or per project.

### A further config dir

`install.py` writes only `~/.claude`. A second `CLAUDE_CONFIG_DIR` (`~/.claude-ada` here) links what that install made,
each refused where something already is:

```sh
d=~/.claude-ada; mkdir -p $d && for e in CLAUDE.md agents skills workflows; do ln -sT ~/.claude/$e $d/$e; done
```

Hooks run from its own `settings.json`: copy the `simplify-gate` and `headless-chief` entries from
`~/.claude/settings.json` as they are, and register the [credit guard](#credit-guard-per-config-dir) and the
[attribution guard](#attribution-guard) by their recipes.

### Per project

`--project <dir>` installs the Claude Code entries into one work tree instead,
and touches nothing under `~/.claude`, `~/.codex` or `~/.local`:

```sh
~/code/agentrc/install.py install --project ~/code/tinyusb --skill --agent --workflow
~/code/agentrc/install.py install --project ~/code/tinyusb/.worktrees/<branch> --skill --agent --workflow
~/code/agentrc/install.py remove --project ~/code/tinyusb --skill --agent --workflow
```

`install.py --help`, its docstring, gives the rules: what links where, the hooks and `AGENTRC_DIR` in
`settings.local.json`, the shared `.git/info/exclude` block, which flags are user-wide only, and what refuses. Beyond
those:

- **Install every worktree** a session starts in, and start sessions at its top level.
- The agentrc paths the agents, workflows and skill recipes name are `"${AGENTRC_DIR:-$HOME/.claude}/..."`
  (`$HOME/.codex` for Codex); a model that reads one by path expands it in the shell first. A skill names a sibling
  skill's page relative to its own directory, its symlink resolved, which reaches this checkout either way.
- `--claude-md` is opt-in: the owner's personal rules and the co-words then hold in that work tree only. A link,
  because an `@`-import of a file outside the project loads only once approved interactively, never in a headless
  session. A Codex coworker needs no `CLAUDE.local.md`: `cowork` sends it its rules.
- Since the exclude block is shared, a project's own untracked file at the path of our link in another worktree is
  hidden from `git status` too.
- `--skip-clashes` also takes out a skipped skill's or `CLAUDE.local.md`'s hook link and registration left by an
  earlier install; when every selected entry is skipped, `install` changes nothing. A directory left with only
  `__pycache__` from a skill the project has since moved out is named as such; delete it.
- A user-wide install on the same host is not supported beside a project
  install: the hooks are registered twice and race, and the `headless-chief`
  shadow check misjudges links into a different checkout. A project install
  leaves a user-wide one in place; remove it as its own step, `install.py
  remove` with the user-wide flags and no `--project`.
- Not supported with a project install either:
  - worktrees of one repository installed from different agentrc checkouts;
  - `install` or `remove` runs at the same time in worktrees of one
    repository;
  - `bench/finding-verify` replay fingerprints, which read the user-wide
    install.

### Windows

Claude Code on Windows runs the Bash tool and the status line through Git Bash
(or MSYS2), and the scripts run on native Windows from there. They read and
write UTF-8 themselves, so no `-X utf8` or `PYTHONUTF8` is needed. `install.py`
registers each hook in exec form, `"command": "<the python that ran install.py>"`
with `"args": ["<hook>.py"]` (the simplify gate's `simplify_gate.py`, not its sh
wrapper): Claude Code spawns it with no shell, so the hooks run with or without
Git Bash, where a shell-form command would fall to PowerShell. Rerun it after
replacing that Python, and name the interpreter the same way in the credit
guard's recipe below. The chief guards also set `"onFailure": "block"`, so a
guard that cannot start or times out blocks the call; that needs Claude Code
v2.1.295 or later, and an older one lets the call through. Bash's `PATH` needs:

- a `python3` that is a native CPython 3.12+ (python.org's install manager or MSYS2's mingw build), not the WindowsApps
  alias and not MSYS2's `/usr/bin/python3`, for the workflows' script calls; PyYAML, pytest and pytest-xdist in it for
  the tests, and PyYAML for `pr-babysit`'s `harvest.py`, which `pr-review` also imports, to date a head by its
  pull_request runs (without it they go unread and the harvest says so).
- `bash`, `cygpath` and `git` from Git for Windows or MSYS2: from Python a bare
  `bash` is System32's WSL launcher, so scripts look it up on `PATH`.
  `chief_guard.py` maps `/tmp`-style paths through `cygpath` and denies them
  without it; it also denies `cmd`, PowerShell and `wsl` outright.
- poppler's `pdfinfo` and `pdftotext` for `read-doc` (MSYS2
  `mingw-w64-x86_64-poppler`); `pdftotext` is taken from beside `pdfinfo`, so
  Git's xpdf earlier on `PATH` does not matter.

Claude Code sets `NoDefaultCurrentDirectoryInExePath`; set it too when running
the scripts from another shell, or Windows runs a `git.exe` or `gh.exe` from the
current directory, a PR checkout for many of them.

Where a workflow's subagents get no Bash tool (no Git Bash), `pr-babysit`, `pr-review` and `code-audit` take
`shell: 'powershell'`, which writes every command a unit runs as Windows PowerShell 5.1 code (`pr-babysit`'s
`ARGUMENTS.md` has the details). Three need Bash, so Git Bash on Windows: `chief` (its tools offer only Bash, and its
guard hook denies PowerShell), the `coworker` agent (its `cowork.py` call and guard hook are Bash-only), and with it
`fix-issue`, whose co-plan goes through `coworker`. A repository whose pre-commit hooks run bash needs it too:
`pr-babysit` commits no repair there without it and stops `hooks-need-bash`.

`pr-babysit`'s build check puts a temp directory into the build command
unquoted, so it refuses a temp dir with a blank or shell syntax in it, as a
profile path such as `C:\Users\First Last` gives; point `TMP` and `TEMP` at a
plain path such as `C:\tmp` there.

`install.py` creates symlinks, which needs Developer Mode or an elevated shell.
Not on Windows yet; [#148](https://github.com/hathach/agentrc/issues/148) has
the skipped tests and notes for a port:

- `hil`'s rig-host scripts (`hil_lock.py`, `hil_reserve.py`, `usb_observe.py`,
  `hil_process.py`, `hil_farm_check.py`, `hil_tt.py`, `hil_usbtest.py`) and
  `usb-kernel-recover`'s `usb_recover.sh` and `jlink_reset.py`: POSIX `flock` and `fork`, `/proc`
  and sysfs.
- `hil`'s `hil_report_notice.py` locks the report writer with `msvcrt` on Windows,
  but its tests and `hil_report_core.py`'s use `fcntl` and skip there.
- `lsusbt`: sysfs.
- `usb-kernel-debug`: kernel dynamic debug and usbmon, which have no Windows
  counterpart to port to.
- the capture scripts of `usb-sniffer` (`sniff.py`) and `target-debug`
  (`etm_capture.py`, `dual_capture.py`): usbfs, `/proc` and POSIX process
  control.
- `target-debug`'s `sysview_record.py`, which refuses there: it drives SystemView
  under Xvfb and tracks its processes through `/proc` and process groups.

The hardware-debug scripts run on Windows but are unverified on a board there
(#130), and their tests skip the cases that drive POSIX stub executables or
ptys. Other skips are for `/proc`, permission bits or file names NTFS refuses.

## Skills

Agent collaboration and PRs:

| Skill | Use it to | Start with |
|---|---|---|
| [`cowork`](skills/cowork/SKILL.md) | hand the other agent (Codex or Claude) a task, question or review headless, in resumed lanes | `cowork.py send --lane L --task -` |
| [`simplify-gate`](skills/simplify-gate/SKILL.md) | switch the per-repository Codex YAGNI check at Stop (below) | `/simplify-gate status\|on\|off` |
| [`pr-reply`](skills/pr-reply/SKILL.md) | post PR review replies from a manifest, read each back, resolve verified review threads | `reply.py --pr N --manifest f.json` |
| [`followup-issue`](skills/followup-issue/SKILL.md) | open a follow-up issue, or comment new evidence on one that covers the topic, read it back, never post twice | `publish.py create --repo o/r --allow-repo o/r --title t --body-file f` |
| [`fold-commits`](skills/fold-commits/SKILL.md) | fold a branch's unpublished commits into few related units for review, the tip tree unchanged and the old tip kept at `refs/fold/<branch>` | `fold.py plan --base <sha>`, `apply --groups f.json`, `recover --head <sha>` |
| [`pr-babysit`](skills/pr-babysit/SKILL.md) | the fact collectors the pr-babysit workflow runs before it commits a fix | `preflight.py --pr N`, `hooks.py <path>...` |
| [`pr-review`](skills/pr-review/SKILL.md) | review someone else's PR in one request, such as `/pr-review N auto-post boards: <ids>`: pin it, run the pr-review workflow on the boards named (none by default), leave a pending review for you to submit (or submit it under auto-post); re-review after a push | `prepare.py --pr N` |
| [`ci-rerun`](skills/ci-rerun/SKILL.md) | read a failed CircleCI job's or Read the Docs build's log, rerun it once after an infra failure | `circleci.py log <job>`, `rerun <job>...`, `rtd.py log <url>` |
| [`headless-chief`](skills/headless-chief/SKILL.md) | launch a headless `chief` and follow its status lines while it runs, its report when it exits | `chief_run.py --out <dir> --worktree <wt> --task-file <task> --task <key>` |
| [`dev-machine-sync`](skills/dev-machine-sync/SKILL.md) | bring a second dev machine up to this one's setup over SSH, one way, from a private list: packages, git checkouts, SDKs, toolchains, Arduino, the Calibre library, udev rules; settings files that hold secrets are only compared | `dev_sync.py diff <target>`, then `apply <target> --proceed <token>` |
| [`repo-audit`](skills/repo-audit/SKILL.md) | audit any repository since its last audit: range, growth, usage, test and firmware evidence, whole-range review, then the record `.claude/audit.json` | `audit.py start --repo . --head origin/main` |
| [`worktree-remove`](skills/worktree-remove/SKILL.md) | remove a worktree when its task is done, run from outside it: check it, gate on pending follow-ups and PR state, close the hc terminals working in it when run from one, then git removes it and `scripts/worktree_children.py` its clean `<name>--*` siblings and its branches whose commits are on their remote or a PR head | `worktree_remove.py [PATH] --dry-run [--pending <item>]`, `--proceed <token>` |

Hardware documentation, from the Calibre library at `~/Documents/calibre-library`
(`CALIBRE_LIBRARY` overrides):

| Skill | Use it to | Start with |
|---|---|---|
| [`read-doc`](skills/read-doc/SKILL.md) | look up hardware manuals, specs and errata in Calibre instead of answering from memory | `search.py --kind reference-manual stm32h7` |
| [`download-doc`](skills/download-doc/SKILL.md) | fetch vendor datasheets, manuals and errata into the library, refresh stale revisions | `sync.py st --family STM32H7 --types datasheet,errata` (dry run; `--apply` imports) |

Board designs, from KiCad schematics in `hathach/pcb`, or EAGLE and KiCad
schematics in a directory you name:

| Skill | Use it to | Start with |
|---|---|---|
| [`read-pcb`](skills/read-pcb/SKILL.md) | answer board-wiring questions (which pin, net, part or revision) from the schematic | `pcb.py find --in <dir> <board>`, then `net <sch> <net>` |

Hardware the user owns, from CSV files in a private repository at
`~/code/inventory` (`INVENTORY_DIR` overrides):

| Skill | Use it to | Start with |
|---|---|---|
| [`inventory`](skills/inventory/SKILL.md) | find a board, probe, sensor or part already owned before buying one, and record new shop orders | `inventory.py find esp32-p4` |

Firmware footprint; the project supplies the launcher, its builds and its CI
baseline through the `Code size` section of its `Build contract:`:

| Skill | Use it to | Start with |
|---|---|---|
| [`code-size`](skills/code-size/SKILL.md) | measure flash/RAM per board, file, section or symbol, and diff it against a base ref or CI's stored snapshots | `<launcher> diff -b <board>` |

Firmware and USB debugging on real hardware; `target-debug` maps which one
answers what, and the project supplies the build variant and board locks
through its `Build contract:` and `HIL contract:` lines:

| Skill | Use it to | Start with |
|---|---|---|
| [`hil`](skills/hil/SKILL.md) | run a project's HIL tests and judge their results: contract sections, board locks, verdicts, retries; a farm check (each board's probe on the bus and resetting it), never a test verdict | the project's `HIL contract:` page |
| [`arduino`](skills/arduino/SKILL.md) | the mechanics an Arduino library's build and HIL contracts share: arduino-cli builds against its checkout, prepared dependencies, the HIL build record, the harness and its remote runs; how a further library adopts them | the library's `Build contract:` and `HIL contract:` pages |
| [`debug-probe`](skills/debug-probe/SKILL.md) | update or recover a debug probe's firmware (WCH-LinkE today) and change a chip's config word (RST pin, debug enable) through its ISP bootloader | `probe.py probes --version` |
| [`hil-farm-setup`](skills/hil-farm-setup/SKILL.md) | provision or update a Debian 13 HIL farm host: CI runners, pinned flashing tools, udev rules, runner firewall, from a root-owned checkout and the host's file in `hosts/` | `setup.sh install --host hosts/<host>.toml --inputs DIR`, then `verify.sh` |
| [`target-debug`](skills/target-debug/SKILL.md) | explain what the firmware did: GDB autopsy, faults, RAM trace, PC sampling, SWO, ETM instruction trace (J-Trace + Ozone), SEGGER SystemView scheduling profiles; Espressif chips over USB-Serial-JTAG or pad JTAG with openocd-esp32 (read its `espressif.md` first) | `pc_sample.py --probe <uid> --device <dev> --interface swd --speed 4000 --elf <elf>` |
| [`rtt`](skills/rtt/SKILL.md) | console or log over a debug probe (SEGGER RTT), live or post-mortem | `rtt.py --backend jlink --probe <serial> --device <dev> --interface swd --speed auto --seconds 20` |
| [`usb-kernel-debug`](skills/usb-kernel-debug/SKILL.md) | capture Linux host URBs (usbmon); kernel dynamic debug on a host or gadget | `usbcap.py <vid:pid> 10`; `sudo usb_dyndbg.sh on\|off usbcore xhci_hcd` |
| [`usb-sniffer`](skills/usb-sniffer/SKILL.md) | what crossed D+/D- with the ataradov sniffer, where usbmon cannot see | `sniff.py capture raw.pcapng --port <port> --seconds 30` |

## Simplify gate (per repository)

`hooks/simplify-gate` snapshots the checkout, the worktrees nested in it and its `<checkout>--*` sibling worktrees
(linked worktrees of any repository; the user rules reserve that prefix for them) when a prompt
arrives and when the session stops, then sends the diff to a read-only
`codex exec` YAGNI challenge at Stop: at most two rounds per user turn, one
retry on Codex failure, then the stop goes through with a notice. One review
runs at a time; edits it did not cover wait for the next turn. The challenge notes that
a peer sharing the checkout may have made part of the diff, and Claude rejects
findings on files it neither wrote nor commissioned.

`--skill` registers the hook; switch the gate on per repository with
`/simplify-gate on` in a Claude session there, or:

```sh
cd ~/code/tinyusb && ~/code/agentrc/skills/simplify-gate/scripts/gate.py on
```

The hook costs one `git rev-parse` per checkout and starts the gate only where
`<git common dir>/simplify-gate` exists, so one marker covers a repository and
its worktrees. `/simplify-gate status` prints the state with the effective
model and effort; `on --model M --effort E` overrides the defaults at the top
of `simplify_gate.py`. Session state lives under
`~/.cache/agentrc/simplify-gate/`.

## Credit guard (per config dir)

`hooks/credit-guard` keeps a session on an account with extra usage enabled
from spending credits. At session start it asks `/api/oauth/usage` once
whether credits are enabled; if not, it stays off for that session. Otherwise,
once any plan limit reaches 100%, the prompt or tool call waits in the hook
until the limits reset, then goes through, so an interactive session and a
headless chief both carry on where they paused; a subagent or Workflow agent
waits at its own next tool call. Usage is re-read on a window that shrinks with
headroom and burn rate (`HEADROOM` in `credit_guard.py`, tuned from
`credit-guard/readings.log`); a read that fails, or a payload it cannot parse,
keeps the last reading, and blocks only when there is none.

A wait sleeps until the latest reset of the full limits, then re-reads usage,
backing off while a limit stays full or another hook holds the usage lock; only
a successful, still-trusted reading below 100% ends it. It is bounded by the hook's registered timeout, passed to
the script as `--timeout N` because a running session keeps the hooks it
started with: up to eight days (`MAX_WAIT`), less a margin, since Claude Code
lets a hook that times out or is killed through. A reset beyond that, a usage
read refused with HTTP 401 or 403 (a login that expires during a long wait
included; nothing in the hook renews it) or a hook registered without
`--timeout` stops the session as before: the prompt is blocked, or the tool
denied and the session ended.

While waiting, the interactive UI shows the hook running, `credit_guard.py
status` lists the waiting hooks and their next quota check, and the session
gets a message when the wait ends; a headless chief's launcher looks every
30 s and logs `launcher: credit-guard waiting` when it finds one of the run's
hooks waiting and `wait over` when a later look finds none, so a short wait,
or one the run ends inside, can go unlogged. Esc cancels the waiting turn without running its
tool; never kill a waiting hook's process, which lets its call through. The
guard cannot stop a model call already running or a subagent's next turn, and
it does not know the session's model.

`install.py` does not register it. Register it per config dir that needs it
(`~/.claude-ada` here); the recipe replaces an earlier registration, and
sessions started before it keep theirs:

```sh
d=~/.claude-ada; mkdir -p $d/hooks && ln -sfn ~/code/agentrc/hooks/credit-guard $d/hooks/credit-guard &&
jq --arg c "$d/hooks/credit-guard/credit_guard.py" --slurpfile h ~/code/agentrc/hooks/credit-guard/hooks.json \
  '.hooks = reduce ($h[0] | to_entries[]) as $e (.hooks // {} | with_entries(.value |= map(if .hooks then
      .hooks |= map(select((.command // "") | contains("credit_guard.py") | not)) | select(.hooks != []) else . end));
    .[$e.key] += [$e.value[] | .hooks |= map(.command = "\($c) --timeout \(.timeout)")])' \
  $d/settings.json > $d/settings.json.new && chmod --reference=$d/settings.json $d/settings.json.new &&
mv $d/settings.json.new $d/settings.json
```

## Attribution guard

`hooks/attribution-guard` denies a Bash `git commit`, or `gh pr|issue create|edit|comment|review`, whose message or body
ends in AI-agent attribution: an agent co-author, a session trailer or link, a generated-by line (`lib/attribution.py`
has the rule). `install.py --claude-md` links and registers it with the instructions whose rule it enforces. A mistake
guard: it judges only literal text it can read; the scripted publishers refuse attribution on their own, and Codex's
direct commands are not covered. A headless chief whose settings do not register it runs all the same, with a warning
in its `progress.log`.

For a further config dir (`~/.claude-ada` here; the recipe replaces an earlier registration):

```sh
d=~/.claude-ada; mkdir -p $d/hooks && ln -sfn ~/code/agentrc/hooks/attribution-guard $d/hooks/attribution-guard &&
jq --arg c "$d/hooks/attribution-guard/attribution_guard.py" --slurpfile h ~/code/agentrc/hooks/attribution-guard/hooks.json \
  '.hooks.PreToolUse = [(.hooks.PreToolUse // [])[] | .hooks |= map(select((.command // "") | contains("attribution_guard.py") | not))
    | select(.hooks != [])] + [$h[0].PreToolUse[] | .hooks |= map(.command = $c)]' \
  $d/settings.json > $d/settings.json.new && chmod --reference=$d/settings.json $d/settings.json.new &&
mv $d/settings.json.new $d/settings.json
```

## Chief session

`agents/chief.md` is the orchestrating main session: it reads and runs short
chores itself, and every worktree edit, long build or investigation and review goes
to the repository's agents, skills and workflows. `hooks/headless-chief/chief_guard.py`
denies chief's own direct `git`/`gh` writes, workflow-only publishers and writes
into its worktree, a guard against mistakes, not isolation: it judges only the command
families it knows, and a program outside them passes by design, even one that runs its
arguments as a command. Its direct Codex exchanges go through `agents/coworker.md`, the
`cowork.py` transport. `workflows/code-audit.js` is its saved review: one `code-verifier`
per directory x dimension, then `finding-verifier` on every finding (on Sonnet for a
scanner-labelled nit)
(`args: { dirs, dimensions, diff? }`, the first two required; `diff: { base, head }`
narrows it to a change); the verifier sets each finding's level by the one
severity scale in `agents/finding-verifier.md`'s Severity section.
`workflows/pr-review.js` reviews a pinned PR head through it. Start it inside the task
worktree:

```sh
~/code/agentrc/install.py install --agent --workflow --skill
git worktree add .worktrees/<branch> -b <branch> <base> && cd .worktrees/<branch> && claude --agent chief
```

From a linked checkout the task worktree is its sibling `<checkout>--<branch>`
instead (`instructions/user.md`, linked checkouts).

Headless, launch it through the [`headless-chief`](skills/headless-chief/SKILL.md)
skill, which runs `claude -p --agent chief` and gives the caller chief's status
lines while it runs and its report when it exits.

A branch whose `.claude/workflows` or `.claude/agents` entries differ from the
same-named agentrc ones installed would run them in their place, since project
scope wins; merge the default branch first. The launcher refuses such a
worktree, and the `headless-chief` hook (`--skill` registers it) denies every
`Workflow` and `Agent` call in it, interactive sessions included; the chief
prompt itself loads before any tool call and is not covered.

For headless PR publishing, follow `agents/chief.md`'s Authorization exception:
the human's request to launch chief to babysit a PR, their yes to the offer, or
their request to open a new PR under the user-wide rule, is the grant, with no
further question. Include that message verbatim (with the offer it answered
when it is a yes, and any later restriction), the PR resolved from it
(repository, PR URL, head repository and branch, expected HEAD, worktree) and
the task scope, and, when a pr-babysit launch continues an
earlier chief's run, that run's last reported `stateRef`. The task scope names
the review scope: the whole PR, or takeover-only (earlier PR commits are context,
the takeover HEAD is the task base) for a task limited to the repairs it
commissions; an offer to launch names that choice when the human has not, and an
unspecified review scope defaults to the whole PR; ask only when the PR,
repository or worktree is ambiguous. A relaunch for the same PR task passes
the same `--task` and copies the grant verbatim from the earlier launch task,
without asking again, until
the task is done, the PR changes, or the human narrows or withdraws it; a
later restriction rides along verbatim. A merge is granted only by the
human's own words asking to merge that PR, under chief's merge exception: the
task then also names the base branch and carries `Merge grant: yes — "<the
words>"`, else `Merge grant: none`, a line a relaunch copies too. A PR review
submits under its own PR review exception, as `skills/pr-review/SKILL.md` asks
it, an auto-fix review with the babysitting of its repairs; its pending reviews
need no grant, under chief's standing exception. A review's `approve-ci` approval of held CI runs happens in the
launching session before the launch (`skills/pr-review/SKILL.md` §1), never in chief, whose task carries only the
path of its receipts, when they exist, and the step's error or `held: []`, when it ended so, for the report.
Leave the checkout to chief until it exits.

## Removed captain agent

An install with `--skill` unregisters the removed captain agent's old Stop and
SessionStart hook from `~/.claude/settings.json` only. Another config dir that
was given them (`~/.claude-ada` here) keeps both `captain_hook.py` entries,
whose script is gone: delete the Stop and SessionStart entries that run
`captain_hook.py` from that dir's `settings.json` by hand.

## Tests

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -X utf8 -P -m pytest -p xdist -n auto --dist worksteal -p no:cacheprovider -q tests
```

Needs PyYAML, pytest and pytest-xdist; `BUILD.md` is the full contract. The pre-commit hook
(`pre-commit install`) runs the same command with `-n 8`, which pr-babysit runs detached and waits
for up to 180 minutes; CI shards it across jobs (`.github/workflows/tests.yml`), and `--shard I/K`
(`tests/conftest.py`) runs one part of it.
The suite turns `core.fsmonitor` off for every git it runs (`tests/helpers.py`), so
Git for Windows' installer option leaves no `git fsmonitor--daemon` behind.
