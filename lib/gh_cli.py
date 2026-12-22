"""One run of `gh ARGS` with its exit code and output, for a script that reads gh's errors itself. Stdlib only.

A script reaches it through its resolved path, as it reaches lib/windows.py:
`sys.path.insert(0, str(Path(__file__).resolve().parents[N] / 'lib'))`, then `from gh_cli import gh`."""
import subprocess


def gh(args, stdin=None):
    # replace: a stray byte must reach the error and read-back paths, not raise past them
    r = subprocess.run(['gh', *args], input=stdin, capture_output=True, encoding='utf-8', errors='replace')
    return r.returncode, r.stdout, r.stderr
