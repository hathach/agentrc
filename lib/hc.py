"""Process helpers worktree-remove uses: a process's start time, its parent and its ancestors, from Linux's /proc.

A script reaches it through its resolved path: `sys.path.insert(0, str(Path(__file__).resolve().parents[N] /
'lib'))`, then `import hc`."""
import sys


class Error(Exception):
    """/proc could not be read."""


class Gone(Exception):
    """The process has exited."""


def proc_start(pid):
    """pid's start time in clock ticks since boot (/proc/<pid>/stat field 22), which with the pid names one process
    across pid reuse; None off Linux. Gone once it has exited; Error when /proc cannot be read otherwise."""
    if not sys.platform.startswith('linux'):
        return None
    try:
        with open(f'/proc/{pid}/stat', errors='replace') as f:
            return int(f.read().rsplit(')', 1)[1].split()[19])
    except (FileNotFoundError, ProcessLookupError):
        raise Gone(pid) from None
    except (OSError, IndexError, ValueError) as e:
        raise Error(f'cannot inspect /proc/{pid}/stat: {e!r}') from None


def parent_pid(pid):
    """pid's parent from /proc/<pid>/stat (Linux); OSError, ValueError or IndexError when it cannot be read."""
    with open(f'/proc/{pid}/stat', 'rb') as f:
        return int(f.read().rsplit(b')', 1)[1].split()[1])  # after the parenthesised comm, which may hold anything


def ancestors(pid):
    """pid and every process above it (Linux; [pid] elsewhere)."""
    chain = [pid]
    while sys.platform.startswith('linux') and pid > 1:
        try:
            pid = parent_pid(pid)
        except (OSError, ValueError, IndexError):
            break
        chain.append(pid)
    return chain
