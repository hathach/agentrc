#!/usr/bin/env python3
"""Print a chief_run.py launch's complete denial evidence as JSON: every permission denial, uncut and past the 50
run.json lists, matched by call id across stream.jsonl.

    denials.py <the launch's --out directory>

`denials`, in stream order: `id`; `tool` and its whole `input`; `by`, as run.json names it; `reason`, the
permission_denied event's, null for a hook's and a Read deny rule's, which stream none, and for a `reissue` the event's
message, which names its cause; `result`, the refusal the caller was given. `incomplete` names what could not be read
or matched; what was read is printed all the same. Whether the task was entitled to a denied action is the reader's
to judge.

Exit 0 when the evidence is complete, 1 when it is not, 2 when the directory is not there. Checked against real
auto-mode runs with hook and safety-check denials; no recorded run has a reissue or more than 50 denials.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chief_run  # noqa: E402

NO_EVENT = {'rule', 'hook'}   # reject reason types claude streams without a permission_denied event


class Evidence(chief_run.Denials):
    """chief_run's reading of the stream, keeping both records of each denial whole."""
    said = staticmethod(lambda tool_input: tool_input)

    def __init__(self):
        super().__init__(None)
        self.found, self.kind, self.answers = {}, None, {}

    def entry(self, kind, e, results):
        self.kind, self.answers = kind, results
        super().entry(kind, e, results)

    def add(self, call, tool, kind, reason):
        if not isinstance(call, str) or not call:
            self.unread = True
            return
        name, given = self.calls.get(call, (None, None))
        rec = self.found.setdefault(call, {'id': call, 'tool': tool or name, 'input': given, 'by': None, 'reason': None,
                                           'result': None, 'called': name is not None})
        if self.kind == 'system':
            rec.update(event=True, by=self.BY.get(kind, kind), reason=reason)
        else:
            rec.update(reject=True, by=rec['by'] or self.BY.get(kind, kind), kind=kind,
                       result=reason if call in self.answers else None)


def gather(out):
    """(the denials, what makes them incomplete)."""
    seen, missing = Evidence(), []
    try:
        run = json.loads((out / 'run.json').read_text(encoding='utf-8'))
        listed = [d['id'] for d in run.get('denials') or []]
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
        missing.append(f'run.json cannot be read: {type(e).__name__}: {e}')
        run, listed = None, []
    try:
        with (out / 'stream.jsonl').open('rb') as f:
            for n, raw in enumerate(f, 1):
                seen.unread = False
                try:
                    seen.event(json.loads(raw))
                except Exception as e:   # noqa: BLE001 - one line of any shape must not lose the rest
                    missing.append(f'stream.jsonl:{n}: {type(e).__name__}: {e}')
                    continue
                if seen.unread:
                    missing.append(f'stream.jsonl:{n}: a permission record this reader cannot read')
    except OSError as e:
        missing.append(f'stream.jsonl cannot be read: {type(e).__name__}: {e}')
    if seen.results and not seen.decisions:
        missing.append('stream.jsonl holds tool results but no permission decision')
    for d in seen.found.values():
        if not d.pop('called'):
            missing.append(f'{d["id"]}: no tool_use with this id, so its input is unknown')
        elif d['input'] is None:
            missing.append(f'{d["id"]}: its tool_use holds no input')
        rejected, kind = d.pop('reject', False), d.pop('kind', None)
        if not rejected:
            missing.append(f'{d["id"]}: no reject permission_decision')
        elif d['result'] is None:
            missing.append(f'{d["id"]}: no tool_result, so its refusal is unknown')
        if not d.pop('event', False) and kind not in NO_EVENT:
            missing.append(f'{d["id"]}: no permission_denied event')
    if run is not None:
        missing += [f'{call}: listed in run.json, not denied in stream.jsonl' for call in listed if call not in seen.found]
        if not run.get('endedAt'):
            missing.append('run.json: the run has not ended, or its launcher was killed')
        elif not isinstance(run.get('denied'), int):
            missing.append('run.json: `denied` holds no verified count')
        elif run['denied'] != len(seen.found):
            missing.append(f'run.json counts {run["denied"]} denials, stream.jsonl holds {len(seen.found)}')
    return list(seen.found.values()), missing


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or not Path(argv[0]).is_dir():
        print("usage: denials.py <a chief_run.py launch's --out directory>", file=sys.stderr)
        return 2
    denials, missing = gather(Path(argv[0]))
    print(json.dumps({'complete': not missing, 'incomplete': missing, 'denied': len(denials), 'denials': denials}, indent=2))
    return 1 if missing else 0


if __name__ == '__main__':
    sys.exit(main())
