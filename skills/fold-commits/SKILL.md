---
name: fold-commits
description: Fold a branch's unpublished commits into few related units for human review, the tip tree proven unchanged. Use as the last step before reporting a change task done or making its first push, when its commits are plan steps, review-round repairs and fixups rather than a review path; never on commits a remote already holds.
---

# Folding commits for review

`scripts/fold.py` is the only way a fold moves a branch; its docstring
defines the checks, the groups file, the receipt and the exit codes.

```bash
F="${AGENTRC_DIR:-$HOME/.claude}/skills/fold-commits/scripts/fold.py"
python3 "$F" plan --base <sha>       # what may be folded, read against every remote
python3 "$F" apply --groups <file>   # {"base", "head", "groups": [{"commits": [...], "message"}]}
python3 "$F" recover --head <sha>    # what that apply did, when no JSON line came back; <sha> the plan's head
```

`apply` runs the commit hooks once per group, often a whole test suite: run
it in the background and wait for its exit, or give the call a timeout
above the hooks' time times the groups. A Bash call's default is too short.

No JSON line came back (a timeout, a kill, a lost shell): do not run `apply`
again or remove anything by hand. Run `recover` with the plan's `head`. It
prints the receipt if the branch moved, else refuses saying where the branch
is, and removes the temporary worktree that run left. While it says an apply
is still running, wait and run it again; when that does not end,
`fuser -v` on the lock file it names shows what a hook left running: report
it. On Windows only the apply and its git command hold the file it names:
where a timeout or a kill ended that git too, see that no hook it started
still runs before `recover`. `left` names what could not be removed. Only
once it says the branch holds the old tip, plan again.

## Judgment

- **When.** Once, after the tip's reviews and validation are accepted,
  as the user rules' Fold for review places it; never while working. A
  published rewrite is the user's decision, made by hand, never through
  this script.
- **`--base` is your word.** The newest commit you know was ever published
  or is not the task's, usually the task base. A fork a PR is pushed to
  must be among the plan's `remotes`, or be where a push of the branch goes
  by its config (a push URL, `pushRemote`, `pushDefault`), which the script
  reads too; what neither brings is protected by `--base` alone. A refusal
  about a remote's refspecs, or about where a push goes, means nothing here
  records what that place holds: fix the config or the access, or plan
  again when a ref moved under it.
- **Grouping is the user rules' Coding style rule:** as few commits as
  leave each one related unit a reviewer judges whole. Read each commit's
  diff before placing it; `paths` alone do not say what it repairs.
- **A commit that mixes units is split first.** `fold.py` moves whole
  commits. Split by hand into unpublished commits, check
  `git rev-parse <old>^{tree}` equals the new tip's, then plan again.
- **A series already a review path is left alone,** and grouping you
  cannot decide is reported, not guessed.
- **The branch is yours alone while `apply` runs:** no push of it, no
  commit to it, from any session.
- **A refusal changes nothing,** unless its error says the branch holds
  something other than the old tip: then report that error verbatim and
  move nothing. A conflict means that order does not hold: keep
  dependent commits in order or in one group. A hook failing on a
  rebuilt commit means that commit does not stand alone: regroup until
  each passes, or leave the series and report it. A `core.hooksPath`
  refusal means the script cannot prove the rebuilt commits run the
  checkout's hooks: leave the series and report it. Never bypass a hook,
  and never finish a refused fold by hand.
- **A person's credit survives the fold.** The group's message must carry
  every `Co-authored-by` line its commits give a person; a refusal names the
  missing one: give the group a message that has it. An agent's line is
  refused, so leave it out.
- **`alsoOn`** names local branches that still hold the old commits, a
  cowork lane's say: merge or finish them first, or they diverge.
- **The receipt, verbatim.** Report `old` and `new`, and never relabel a
  run or review of `old` as made on `new`. `backup` keeps `old` reachable;
  once the branch is merged, delete it with `git update-ref -d <backup>
  <old>`, which refuses if a later fold of the same name has moved it.
