# Review policy

pr-review reads this file from the PR's base branch, never the PR's own copy.

## Dimensions

- correctness: logic, error and edge paths, state machines, resource lifetime
- concurrency: interrupt and thread safety, shared state, ordering, reentrancy
- API, compatibility and conventions: public API and configuration, backward compatibility, tests and docs kept in
  step, the repository's own conventions

## What counts as a defect

- A script that guesses where it should fail explicitly, or silently defaults a value the caller could get wrong.
- A refusal or error path that leaves a lock, a hold, a worktree or a temp file behind.
- A publisher that can post, push, resolve or merge outside its grant, or reports success without reading it back.
- A hook or guard that passes a call where its docstring says it denies, or denies where it says it passes.
- A new or substantially changed script without its test in the suite.
- A test that only exercises stubs, presented as proof of what needs a real rig run.
- A path, quoting or line-ending choice that breaks the suite's Windows job.
- A SKILL.md, docstring or instruction file left saying something its script no longer does.

## Evidence

Every finding names `file:line` and a concrete trigger, the inputs or state that reach it, with its consequence. A
finding with no reproducible path is reported as a question, not a defect.

## Leave to CI

Test failures and shellcheck warnings that the `tests` workflow (BUILD.md's suite, on Linux and Windows) and pre-commit
report are not findings; report what they cannot see.

## Limits

- nits: 5
