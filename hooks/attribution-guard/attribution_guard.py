#!/usr/bin/env python3
"""Claude Code PreToolUse hook on Bash: deny (exit 2) a `git commit` message from -m or -F, or a trailer from --trailer,
or a `gh pr|issue` body from -b or -F, whose footer carries AI-agent attribution (lib/attribution.py). Any text it
cannot read as a literal, and any shell construct it does not model, is allowed (exit 0); a check that fails lets the
call through too (exit 1).
"""
import os
import sys

if __name__ == '__main__':
    RAW = sys.stdin.buffer.read()
    # every Bash call reaches this hook: leave before importing even json unless the command can publish text; quotes,
    # a backslash and a backslash-newline (each JSON-escaped) may split any of its words
    PROBE = RAW.replace(b'\\\\\\n', b'').translate(None, b'\'"\\')
    if not (b'commit' in PROBE or
            (b'gh' in PROBE and any(v in PROBE for v in (b'create', b'edit', b'comment', b'review')))):
        sys.exit(0)
    import json

import re  # noqa: E402
import shlex  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), 'lib'))
import attribution  # noqa: E402

OPS = set(';&|()<>\n')
# a quoted-delimiter here-document, cut out before splitting: its body is literal; it ends at a line that is exactly
# the delimiter, after leading tabs only for <<-
HEREDOC = re.compile(r'<<(-)?[ \t]*([\'"])(\w+)\2([^\n]*)\n((?:[^\n]*\n)*?)(?(1)\t*)\3(?=\n|$)')
# shlex drops the quoting that makes an operator a plain word
QUOTED_OP = re.compile(r'''(['"])[;&|()<>\n]+\1|\\[;&|()<>]''')
CAT = re.compile(r'\$\(\s*cat\s*<<\s*(@@heredoc\d+@@)\s*\)')
ASSIGNMENT = re.compile(r'[A-Za-z_]\w*=')
STDIN = {'<', '<<', '<<<', '<&', '<>'}
IO_NUMBER = re.compile(r'@@fd(\d+)@@')  # a descriptor number written against its `<` or `>`, which shlex splits off
# a command led by one of these runs, or not, as the shell decides
CONSTRUCTS = {'{', '}', 'function', 'if', 'then', 'else', 'elif', 'fi', 'for', 'while', 'until', 'do', 'done', 'case',
              'esac', 'select', '[[', '!', 'eval', 'exec'}
GIT_VALUED = {'-C', '-c', '--git-dir', '--work-tree', '--namespace', '--config-env'}
COMMIT_SHORT = re.compile(r'-[apsneiovqz]*([mFcCt])(.*)', re.S)  # a valued short option after the boolean ones
COMMIT_LONG = {'--message': 'm', '--file': 'F', '--template': '', '--reuse-message': '', '--reedit-message': '',
               '--fixup': '', '--squash': '', '--author': '', '--date': '', '--cleanup': '', '--trailer': 'T',
               '--pathspec-from-file': ''}
GH_BODY = {'-b': 'm', '--body': 'm', '-F': 'f', '--body-file': 'f'}
GH_FLAGS = {'--draft', '--fill', '--fill-first', '--fill-verbose', '--web', '--dry-run', '--no-maintainer-edit',
            '--approve', '--comment', '--request-changes', '--edit-last', '--create-if-none', '--editor',
            '-d', '-e', '-f', '-w'}
GH_REVIEW_FLAGS = GH_FLAGS | {'-a', '-c', '-r'}  # gh pr create takes a value after -a and -r
HELP = {'-h', '--help'}  # as an option, not another option's value: git and gh print usage and publish nothing
ENV_VALUED = {'-u', '--unset'}
GH = {'pr': {'create', 'edit', 'comment', 'review'}, 'issue': {'create', 'edit', 'comment'}}
FILE_MAX = 1 << 20  # bytes


def joined(text):
    """text without its backslash-newlines, which bash keeps only inside single quotes."""
    out, quote, i = [], None, 0
    while i < len(text):
        c = text[i]
        if c == '\\' and quote != "'" and i + 1 < len(text):
            out.append('' if text[i + 1] == '\n' else text[i:i + 2])
            i += 2
            continue
        if c in '\'"' and quote in (None, c):
            quote = None if quote else c
        out.append(c)
        i += 1
    return ''.join(out)


def cut(command):
    """(command with each quoted-delimiter here-document whose `<<` stands outside quotes cut to a placeholder,
    {placeholder: its body}); ValueError at a comment."""
    bodies, quote, outer, start, dollar, i = {}, None, [], True, False, 0
    while i < len(command):
        c = command[i]
        if c == '\\' and quote != "'":
            nl = command[i + 1:i + 2] == '\n'  # a backslash-newline joins the word around it, `$` and `(` included
            start, dollar = start and nl, dollar and nl
            i += 2
            continue
        if quote is None and command.startswith('<<<', i):  # a here-string, not a here-document
            start, dollar = True, False
            i += 3
            continue
        m = quote is None and command.startswith('<<', i) and HEREDOC.match(command, i)
        if m:
            key = f'@@heredoc{len(bodies)}@@'
            bodies[key] = re.sub(r'(?m)^\t+', '', m[5]) if m[1] else m[5]
            # the rest of its line stays to be read, and may open the next here-document, whose body follows this one's
            command = f'{command[:i]}<< {key}{m[4]}{command[m.end():]}'
            start, dollar = False, False
            i += len(key) + 3
            continue
        if quote is None and start and c == '#':
            raise ValueError('a comment')
        if c in '\'"' and quote in (None, c):
            quote = None if quote else c
        elif c == '(' and (quote is None or quote == '"' and dollar):  # a `$(` reads its own quotes, even inside "
            outer.append(quote)
            quote = None
        elif c == ')' and quote is None and outer:
            quote = outer.pop()
        start, dollar = quote is None and c in ' \t\n;&|()<>', c == '$'
        i += 1
    return command, bodies


def tokens(command):
    """(the command line's tokens, {placeholder: the here-document body it stands for}); ValueError at a comment, or
    when shlex cannot split it as bash would."""
    command = command.replace('\r\n', '\n')
    if '@@fd' in command or '@@heredoc' in command:  # the caller's own would read as a placeholder
        raise ValueError('a placeholder in the command')
    command, bodies = cut(command)
    text = joined(command)
    if QUOTED_OP.search(text):
        raise ValueError('a quoted operator')
    text = re.sub(r'(?<![^\s;&|()<>])(\d+)(?=[<>])', r'@@fd\1@@', text)  # bash reads one after an operator too
    lex = shlex.shlex(text, posix=True, punctuation_chars=''.join(OPS))
    lex.whitespace, lex.whitespace_split, lex.commenters = ' \t', True, ''
    toks = (t if IO_NUMBER.fullmatch(t) else IO_NUMBER.sub(r'\1', t) for t in lex)  # a quoted one stays literal
    return list(toks), bodies


def value(word, bodies):
    """The literal a word stands for; None when it expands."""
    m = word and CAT.fullmatch(word)
    if m:
        return bodies[m[1]].rstrip('\n')
    return None if word is None or '$' in word or '`' in word else word


def commands(toks, bodies):
    """[(token indices of its words, stdin)] of the simple commands; None when the line holds a here-document HEREDOC
    did not cut (its body would read as commands) or a construct this does not model."""
    found, words, stdin, i = [], [], None, 0
    while i < len(toks):
        t = toks[i]
        if t and set(t) <= OPS:
            if '(' in t or ')' in t:
                return None
            if '<' in t or '>' in t:
                if '<<' in t and t != '<<<' and not (t == '<<' and i + 1 < len(toks) and toks[i + 1] in bodies):
                    return None
                fd = IO_NUMBER.fullmatch(toks[i - 1]) if words and words[-1] == i - 1 else None
                if fd:
                    words.pop()
                if t in STDIN and not (fd and fd[1].strip('0')):  # the last stdin redirection is what the command reads
                    stdin = bodies[toks[i + 1]] if t == '<<' else None
                i += 1
            else:
                found.append((words, stdin))
                words, stdin = [], None
        elif words or not ASSIGNMENT.match(t):
            words.append(i)
        i += 1
    found.append((words, stdin))
    found = [(w, s) for w, s in found if w]
    return None if any(toks[w[0]] in CONSTRUCTS for w, _ in found) else found


def git_globals(args):
    """(the number of git's global option words leading args, whether one of them asks for help)."""
    n, help_ = 0, False
    while n < len(args) and args[n].startswith('-'):
        help_ = help_ or args[n] in HELP
        n += 2 if args[n] in GIT_VALUED else 1
    return n, help_


def commit_parts(args):
    """[('m' message | 'f' file | 't' trailer | 'h' help, raw value)] of git commit's arguments, each valued option's
    value consumed with it; parsing stops at help."""
    parts, i = [], 0
    while i < len(args) and args[i] != '--':
        if args[i] in HELP:
            return parts + [('h', args[i])]
        name, eq, v = args[i].partition('=')
        short = COMMIT_SHORT.fullmatch(args[i])
        long = [k for k in COMMIT_LONG if k.startswith(name)] if name.startswith('--') else []  # git takes a unique prefix
        if short or len(long) == 1:
            kind, v = (short[1], short[2]) if short else (COMMIT_LONG[long[0]], v)
            if not (v or eq):
                i += 1
                v = args[i] if i < len(args) else None
            if kind in ('m', 'F', 'T'):
                parts.append((kind.lower(), v))
        i += 1
    return parts


def gh_parts(args, flags):
    """[('m' body | 'f' file | 'h' help, raw value)] of a gh command's arguments, each option's value consumed with it:
    the word after any option not known to be a flag may be that option's value, so it is never read as a body option;
    parsing stops at help."""
    parts, i = [], 0
    while i < len(args):
        a = args[i]
        while a.startswith('-') and len(a) > 2 and f'-{a[1]}' in flags:  # pflag reads a short cluster's flags one by one
            a = '-' + a[2:]
        if a in HELP:
            return parts + [('h', a)]
        name, eq, v = a.partition('=')
        long = a.startswith('--')
        kind = GH_BODY.get(name if long else a[:2])
        if kind or (a.startswith('-') and not eq and (long or len(a) == 2) and a not in flags):
            v = (v if eq else None) if long else a[2:].removeprefix('=') if len(a) > 2 else None
            if v is None:
                i += 1
                v = args[i] if i < len(args) else None
            if kind:
                parts.append((kind, v))
        i += 1
    return parts


def unwrapped(words):
    """words without the `command` and `env` wrappers leading them and their options; from an option it does not model
    on, as given."""
    while words and (wrapper := os.path.basename(words[0])) in ('command', 'env'):
        n = 1
        while n < len(words):
            w = words[n]
            if wrapper == 'env' and w in ENV_VALUED:
                n += 2
            elif wrapper == 'command' and w == '-p' or wrapper == 'env' and (
                    w in ('-i', '-', '--ignore-environment') or w.startswith('--unset=') or ASSIGNMENT.match(w)):
                n += 1
            else:
                break
        words = words[n + (words[n:n + 1] == ['--']):]
    return words


def trailer(v):
    """A --trailer value as git writes it into the footer: `token: value`, its `=` read as `:`."""
    m = re.match(r'([^:=]*)[:=]?(.*)', v, re.S)
    return f'{m[1].strip()}: {m[2].strip()}'


def read(name, stdin, cwd, moved, elsewhere):
    """The text of a file option: stdin's here-document for `-`, else the file; None when it cannot be read, when the
    shell may have changed directory first or when another command of the line names the file (it may write it first)."""
    if name == '-':
        return stdin
    if name is None or '$' in name or '`' in name or name.startswith('~'):  # a `~` may be quoted, so not expanded
        return None
    if moved and not os.path.isabs(name) or os.path.basename(name) in elsewhere:
        return None
    path = os.path.join(cwd, name)
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > FILE_MAX:
            return None
        with open(path, 'rb') as f:
            return f.read().decode('utf-8', 'replace')
    except OSError:
        return None


def texts(command, cwd):
    """[(what, text or None when unread, commit)] the command line would publish."""
    try:
        toks, bodies = tokens(command)
    except ValueError:  # unbalanced quotes: bash would refuse it or read more than this sees
        return []
    line = commands(toks, bodies)
    if line is None:
        return []
    line = [([os.path.basename(words[0]), *words[1:]], set(w), stdin) for w, stdin in line
            if (words := unwrapped([toks[i] for i in w]))]
    moved = any(words[0] in ('cd', 'pushd', 'popd') or words[0] == 'git' and
                any(x.startswith('-C') for x in words[1:1 + git_globals(words[1:])[0]]) for words, _, _ in line)
    out = []
    for words, where, stdin in line:
        if words[0] == 'git':
            n, help_ = git_globals(words[1:])
            if help_ or words[n + 1:n + 2] != ['commit']:
                continue
            commit, parts = True, commit_parts(words[n + 2:])
        elif words[0] == 'gh' and len(words) > 2 and words[2] in GH.get(words[1], ()):
            flags = GH_REVIEW_FLAGS if words[2] == 'review' else GH_FLAGS
            commit, parts = False, gh_parts(words[3:], flags)
        else:
            continue
        if any(kind == 'h' for kind, _ in parts):
            continue
        if not commit:
            parts = parts[-1:]  # gh takes the last body given
        what = 'the commit message' if commit else 'the body'
        messages = [value(v, bodies) for kind, v in parts if kind == 'm']
        if commit and messages:
            out.append((what, None if None in messages else '\n\n'.join(messages), True))
        elif not commit:
            out += [(what, v, False) for v in messages]
        elsewhere = {os.path.basename(t) for i, t in enumerate(toks) if i not in where}
        # git, like gh, takes the last file given
        out += [(what, read(v, stdin, cwd, moved, elsewhere), commit) for v in [v for kind, v in parts if kind == 'f'][-1:]]
        trailers = [value(v, bodies) for kind, v in parts if kind == 't']
        if trailers:  # git adds them to the footer whatever the message, so they are judged as a footer of their own
            out.append((what, None if None in trailers else '\n'.join(map(trailer, trailers)), False))
    return out


def main(payload):
    for what, text, commit in texts(payload['tool_input']['command'], payload.get('cwd') or os.getcwd()):
        why = text is not None and attribution.refusal(what, text, commit)
        if why:
            print(f'attribution guard: {why}', file=sys.stderr)
            return 2
    return 0


if __name__ == '__main__':
    if os.name == 'nt':
        sys.stderr.reconfigure(encoding='utf-8', errors='backslashreplace')   # the reason quotes the text
    try:
        PAYLOAD = json.loads(RAW)
        COMMAND = PAYLOAD['tool_input']['command']
    except (ValueError, KeyError, TypeError):
        sys.exit(0)
    try:
        sys.exit(main(PAYLOAD) if isinstance(COMMAND, str) else 0)
    except Exception as e:  # noqa: BLE001 - a guard that fails lets the call through, saying why
        print(f'attribution guard: the check failed ({e!a}); the call goes through', file=sys.stderr)
        sys.exit(1)
