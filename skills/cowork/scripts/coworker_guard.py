#!/usr/bin/env python3
"""PreToolUse hook on Bash, declared in agents/coworker.md so it runs wherever that agent does: every command
the relay runs must begin with the line that exports COWORK_READ_ONLY and makes it readonly, so cowork.py keeps
send, reset and kill to read-only lanes, checked under each lane's lock, whatever flags the relay passed, and a
later unset or assignment in the same shell fails and leaves it set. The hook checks the line and never adds it:
auto mode refuses a call whose input a hook changed after its review. A guard against a relay's mistakes, not
isolation: deliberately unexporting it (env -u, export -n, an unset in a child shell) gets past it. Exit 2 denies;
Claude Code lets an erroring hook pass, which would run the command unmarked, so any error denies too.
"""
import json
import os
import sys

MARKER = 'COWORK_READ_ONLY'
PREFIX = f'export {MARKER}=1; readonly {MARKER}'
MISSING = 'the marker first line is missing'   # agents/coworker.md retries on this phrase only


def crashed(kind, value, tb):
    try:
        print(f'coworker guard: the check failed ({value!a}), so the call is denied', file=sys.stderr)
        sys.stderr.flush()
    finally:
        os._exit(2)


def main():
    command = json.load(sys.stdin.buffer)['tool_input']['command']
    if command.startswith(f'{PREFIX}\n'):
        return 0
    print(f'coworker guard: {MISSING}: issue the call once more with this first line\n{PREFIX}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.excepthook = crashed
    sys.exit(main())
