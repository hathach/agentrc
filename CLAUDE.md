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
  "autoRun": ["coderabbit", "greptile"], "coderabbitTrigger": true,
  "protected": "^(instructions|agents|hooks|workflows|lib)/|^skills/(pr-babysit|pr-reply|pr-review|followup-issue|ci-rerun)/scripts/|^skills/(hil/scripts/gh_pr_comment|cowork/scripts/coworker_guard)[.]py$|^tests/(pr_(babysit|review)_harness|test_(pr_babysit|pr_reply|pr_review|followup_issue|ci_collect|ci_rerun|gh_pr_comment|check_runs|\\w+_(guard|gate)|attribution|waiting_person|pytest_isolation)|helpers[.]py$|emit_stub[.]mjs$|data/(comment_digest|tinyuf2_hil)/)|^(tests/(.*/)?)?conftest[.]py$|^(tests/)?([.]?pytest[.](ini|toml)|pyproject[.]toml|tox[.]ini|setup[.]cfg)$"}`;
  Greptile auto-reviews every push here (its app settings), so it is in
  `autoRun` and `greptileTrigger` stays off. `protected` adds this repo's
  steering and enforcement to pr-babysit's baseline: the instructions, agents,
  hooks, workflows and `lib/`, the publishing skills' scripts, the CI collector,
  the coworker guard and the tests of those gates with the test support they
  load (`helpers.py`, `emit_stub.mjs`, their data) and the files that choose
  which tests run (every `conftest.py` and pytest config file the build's
  `pytest tests` reads); a repair there is chief's, adopted with
  `adoptReviewedProtected`.
