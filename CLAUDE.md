# agentrc

User-wide rules are in `instructions/user.md`; edit them there, and keep
`~/.codex/AGENTS.md` a symlink to them.

- For both Claude and Codex, run the cowork-routed reviews of a change to
  `cowork` (its instructions, scripts, tests or the `lib/` modules it
  imports) through the installed cowork, in a read-only lane run from the
  task worktree. Before sending and again after collecting the reply, check
  that the installed copy resolves outside the task worktree and that its
  `skills/cowork` and `lib/` hold none of the task's commits and no
  uncommitted edits; if a check fails, or no such copy works, report that
  review as pending.
- Build contract: `BUILD.md`. Verify every change with its command.
- `pr-review` policy for this repo: `REVIEW.md`, read from the PR's base
  branch.
- `pr-babysit` args for this repo:
  `{"pr": <num>, "reviewers": ["coderabbit", "copilot", "greptile"],
  "autoRun": ["coderabbit", "greptile"], "coderabbitTrigger": true}`;
  Greptile auto-reviews every push here (its app settings), so it is in
  `autoRun` and `greptileTrigger` stays off.
