# Build contract

agentrc has no compiled build: a change is verified by the whole test suite, which also runs the workflow harnesses
under node. Any scope, docs included, runs the same command from the checkout's top level:

```bash
mkdir -p "$HOME/.cache/agentrc-tmp" && TMPDIR="$HOME/.cache/agentrc-tmp" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -X utf8 -P -m pytest -p xdist -n auto --dist worksteal -p no:cacheprovider -q tests
```

- `TMPDIR` on disk: `/tmp` is a small tmpfs on the maintainer's hosts and the suite fills it. On Windows drop the
  `mkdir`/`TMPDIR` part; the default `TEMP` is on disk. In PowerShell set the other variable first:
  `$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = 1; python ...`.
- `-P`, `PYTEST_DISABLE_PLUGIN_AUTOLOAD` and `-p xdist`: no `pytest.py` or plugin entry point (`*.dist-info`) in the
  checkout loads, so neither can drop tests while the run passes. The pre-commit hook and CI, whose pytest is 8.4 or
  later, say it with `--disable-plugin-autoload`. It does not stop what a collected test module does itself: a
  `pytest_plugins` line, patching pytest at import, or a module in `tests/` that shadows an installed one.
- Needs `git`, `node` and a CPython 3.12+ with PyYAML, pytest, pytest-xdist and coverage (the versions
  `.pre-commit-config.yaml` pins, or the distribution's packages). Setup checks them with
  `python -X utf8 -c 'import yaml, pytest, xdist, coverage'`: a host without them is not set up, which is no verdict
  on a change. About a minute with 16 workers (`-n auto` counts physical cores where psutil imports). The serial
  `python -X utf8 -m unittest discover -s tests` runs the same tests many times slower and is no verification, nor is
  a path or `-k` after `tests`: only quicker checks while working.
- A `pre-commit` on PATH, which pr-babysit's hook tests then run, must be a version `hook_runner.py`'s `SUPPORTED`
  lists; CI pins one.
- `buildOk` is true only when the command exits 0 and its last line reports `passed` with no `N failed` or `N error(s)`
  count (`xfailed` and `xpassed` are not failures).
  `notes` quotes that line (`N passed, M skipped ... in Ts`); on a failure, the first failing test's id and its error.
- Never pipe it through `tail` or another filter: the pipeline's status is the filter's, not the suite's.
