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
```

## Judgment

- **When.** Once, after the tip's reviews and validation are accepted,
  as the user rules' Fold for review places it; never while working. A
  published rewrite is the user's decision, made by hand, never through
  this script.
- **`--base` is your word.** The newest commit you know was ever published
  or is not the task's, usually the task base. A fork a PR is pushed to
  must be among the plan's `remotes`; what no fetch brings is protected by
  `--base` alone. A refusal about a remote's refspecs means nothing here
  records what that remote holds: fix the remote's config, or plan again
  when a ref moved under it.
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
- **`alsoOn`** names local branches that still hold the old commits, a
  cowork lane's say: merge or finish them first, or they diverge.
- **The receipt, verbatim.** Report `old` and `new`, and never relabel a
  run or review of `old` as made on `new`. `backup` keeps `old` reachable;
  once the branch is merged, delete it with `git update-ref -d <backup>
  <old>`, which refuses if a later fold of the same name has moved it.
