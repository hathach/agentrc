"""AI-agent attribution in outgoing text: a line that credits an agent, model or tool, names its session or links one.
The human is the sole author. attribution_in() finds such a line anywhere and counts any co-author; agent_credit_in()
finds it anywhere too but lets a human co-author pass; offending() finds it only in the footer (the last paragraph,
and earlier ones while every later one holds only `Key: value` or refused lines; never a commit's title), outside code
and quotes, and lets a human co-author pass. Stdlib only.

A script reaches it through its resolved path, as it reaches lib/windows.py:
`sys.path.insert(0, str(Path(__file__).resolve().parents[N] / 'lib'))`, then `import attribution`."""
import re
from itertools import groupby

RULE = 'never add AI-agent attribution or session trailers; the user is the sole author'

# ASCII on purpose: \b ends at a non-ASCII letter, and Unicode case folds (ſession) are not recognized spellings.
FLAGS = re.I | re.ASCII
SESSION_LINK = r'claude\.ai/code/session_|chatgpt\.com/(c|codex|share)/'
CO_AUTHOR = re.compile(r'^[ \t]*co-authored-by[ \t]*:[ \t]*(.*)', FLAGS)
LINES = (
    CO_AUTHOR,
    re.compile(r'^[ \t]*(([a-z]+-)+session(-[a-z]+)*|session-(url|id|link))[ \t]*:', FLAGS),
    re.compile(r'^[ \t]*(🤖[ \t]*generated\b|(🤖[ \t]*)?(generated|authored|written|created|made)[ \t-]*(with|by|using)'
               r'[ \t]*:?[ \t]*\[?(claude|codex|chatgpt|gpt|copilot|openai|anthropic|an? (ai|llm|agent))\b)', FLAGS),
    re.compile(SESSION_LINK, FLAGS),
)
# Co-authors offending() and agent_credit_in() refuse: an agent's own address or product name, never a person's name or employer's domain.
# The lookahead pins the address before the name is sought, so neither scan backtracks: linear on any line.
AGENT_ADDRESS = re.compile(r'<(noreply@(anthropic|openai)\.com>|(?=[^<>]*@users\.noreply\.github\.com>)'
                           r'[^<>]*?(\b(claude|codex|chatgpt|copilot|openai|anthropic)\b|\[bot\]))', FLAGS)
AGENT_NAME = re.compile(r'(claude code|claude ([\d.]+ )?(opus|sonnet|haiku|fable)\b.*|(openai )?codex|(github )?copilot|chatgpt|'
                        r'gpt-?\d.*)', FLAGS)
# offending() counts a session link only alone on its line: bare, in <>, or as a bare Markdown link
ALONE = re.compile(rf'<?(https?://)?({SESSION_LINK})[^\s<>]*>?|\[[^\]]*\]\((https?://)?({SESSION_LINK})[^\s)]*\)', FLAGS)
KEY = re.compile(r'[A-Za-z0-9-]+[ \t]*:')
FENCE = re.compile(r' {0,3}(`{3,}|~{3,})')
# An ATX heading or a thematic break, never paragraph text: neither it nor a list item continues a quote's paragraph
# lazily. BLOCK adds a setext underline, which ends the paragraph text it follows; a lazy line is never one.
BREAK = re.compile(r' {0,3}(#{1,6}([ \t]|$)|([-*_])([ \t]*\3){2,}[ \t]*$)')
BLOCK = re.compile(BREAK.pattern + r'| {0,3}(=+|-+)[ \t]*$')
LIST_ITEM = re.compile(r' {0,3}([-*+]|\d{1,9}[.)])([ \t]|$)')
QUOTE_MARKS = re.compile(r' {0,3}>([ \t]*>)* ?')
# The list markers before a fence opened on an item's line; their end is the item's content indent. Spelled so no space
# can fall to two repetitions: a line of markers with no fence after them fails in linear time, not exponential.
LIST_FENCE = re.compile(r' *([-*+]|\d{1,9}[.)])( {1,4}([-*+]|\d{1,9}[.)]))* {1,4}(?=`{3}|~{3})')
# An item whose markers 5 or more spaces follow: its content indent is one past them, and the rest is indented code.
ITEM_CODE = re.compile(r'([-*+]|\d{1,9}[.)])( {1,4}([-*+]|\d{1,9}[.)]))* (?= {4,}\S)')
# An item's markers before its paragraph text: an underline indented less than their end is lazy text, never setext.
LIST_TEXT = re.compile(r' {0,3}([-*+]|\d{1,9}[.)])( +([-*+]|\d{1,9}[.)]))* {1,4}')
# An item with no text after its markers: it opens no paragraph.
EMPTY_ITEM = re.compile(r' {0,3}([-*+]|\d{1,9}[.)])( +([-*+]|\d{1,9}[.)]))* *$')


def attribution_in(text):
    """The first line of text that credits an agent or links a session, stripped; None when there is none."""
    return next((line.strip() for line in text.split('\n') if any(p.search(line) for p in LINES)), None)


def credits(line):
    m = CO_AUTHOR.match(line)
    if m:
        name = m[1].split('<')[0].strip()
        return bool(AGENT_ADDRESS.search(m[1]) or AGENT_NAME.fullmatch(name))
    return any(p.search(line) for p in LINES[1:3]) or bool(ALONE.fullmatch(line.strip()))


def co_authors(text):
    """Each co-author line of text, stripped, the indented lines that continue it joined to it as git unfolds a trailer."""
    found, folding = [], False
    for line in text.split('\n'):
        if CO_AUTHOR.match(line):
            found.append(line.strip())
            folding = True
        elif folding and line[:1] in (' ', '\t') and line.strip():
            found[-1] += ' ' + line.strip()
        else:
            folding = False
    return found


def agent_credit_in(text):
    """A line of text that attribution_in would find, stripped, but of the co-author lines only one naming an agent."""
    found = (line.strip() for line in text.split('\n') if any(p.search(line) for p in LINES[1:]))
    return next(found, None) or next((line for line in co_authors(text) if credits(line)), None)


def interrupting(cols, at=0):
    """LIST_TEXT's match at column at if its item can interrupt paragraph text: not empty, and ordered only from 1."""
    m = LIST_TEXT.match(cols, at)
    return m if m and len(cols.split()) > 1 and (m[1] in ('-', '*', '+') or int(m[1][:-1]) == 1) else None


def item_after_text(cols, lead, text_indent):
    """The item a line opens after paragraph text: left of the text's indent it starts a sibling or outer item, which no
    paragraph restricts; else it must interrupt that paragraph."""
    return LIST_TEXT.match(cols, lead) if lead < text_indent else interrupting(cols, lead)


def inner(cols, item):
    """The content indents an item line's inner markers start at: each one's outer item's."""
    return [j for j in range(item.end(1), item.end()) if cols[j] != ' ' and cols[j - 1] == ' ']


def held(depth, items, empty=False):
    """The quote's state after a line that leaves items, list items' content indents, open at depth, the innermost one
    empty if it opened on that line with no text: None for none."""
    return (None, depth, 0, items, empty) if items else None


def quoted_line(line, fence, para):
    """(the paragraph text a quote's line leaves open, (quote depth, its text's indent) or None, the quote's state after
    it: (the fence open in it or None, quote depth, the fence's content indent, its open list items' content indents,
    innermost last, whether that innermost item opened empty on this line) or None).
    para is that paragraph before the line: a line quoted less continues it lazily, and an underline is setext only at
    its depth and indent. The fence closes with its quote or item, at a line quoted less or indented less. A line
    indents from the content of the innermost item it reaches and closes those it is left of, unless it continues the
    paragraph; a blank line leaves them open."""
    state = fence
    line = line.expandtabs(4)  # columns: a tab after `>` gives one to the marker's optional space, the rest indent
    marks = QUOTE_MARKS.match(line)
    rest, depth = line[marks.end():], marks[0].count('>')
    lead = len(rest) - len(rest.lstrip(' '))
    items = fence[3] if fence and depth == fence[1] else ()
    if items and fence[4] and not rest.strip():  # an item begins with at most one blank line: this one ends it empty
        items = items[:-1]
    reached = tuple(i for i in items if i <= lead) if rest.strip() else items
    if fence and fence[0] and (depth < fence[1] or rest.strip() and lead < fence[2]):
        fence = None
    fence = fence if fence and fence[0] else None
    # indented code never interrupts a paragraph: a line 4 columns past its text continues it, opening no fence
    same = bool(para) and depth == para[0]
    text_indent = para[1] if same else 0
    base = reached[-1] if reached else 0  # the content indent of the item the line is in
    continues = para and depth <= para[0] and lead >= text_indent + 4
    # no item opens in indented code, nor where it cannot interrupt the paragraph
    blocked = continues or lead >= base + 4 or same and not item_after_text(rest, lead, text_indent)
    item = None if fence or blocked else LIST_FENCE.match(rest)
    m = FENCE.match(rest, fence[2] if fence else item.end() if item else base)
    if fence:
        closed = m and m[1][0] == fence[0][0] and len(m[1]) >= len(fence[0]) and not rest[m.end():].strip()
        return None, held(fence[1], fence[3]) if closed else fence
    inside = held(depth, items)  # paragraph text, lazy or not, leaves every item open
    left = held(depth, reached)  # any other block closes the items the line is left of
    if m and not (m[1][0] == '`' and '`' in rest[m.end():]):
        stack = (*reached, *inner(rest, item), item.end()) if item else reached
        return None, (m[1], depth, item.end() if item else base, stack, False)
    if not rest.strip() or BREAK.match(rest, base):
        return None, left
    if para and depth < para[0] and not LIST_ITEM.match(rest):
        return para, state
    if same and not rest[:para[1]].strip() and BLOCK.match(rest, para[1]):
        return None, left
    opened = lead < base + 4 and ITEM_CODE.match(rest, lead)
    if opened and same and not item_after_text(rest, lead, para[1]):
        return para, inside
    if opened:  # indented code opens no paragraph; the next line in its item indents from the item's content
        return None, held(depth, (*reached, *inner(rest, opened), opened.end()))
    # an item that cannot interrupt the paragraph in its own container is paragraph text
    empty = EMPTY_ITEM.match(rest, base)
    if empty and same and not rest[:para[1]].strip() and not interrupting(rest):
        return para, inside
    if empty:  # an item that starts with a blank line: its content one past its last marker, whatever spaces follow
        return None, held(depth, (*reached, *inner(rest, empty), len(rest.rstrip(' ')) + 1), True)
    nested = LIST_TEXT.match(rest, base)
    if nested and not (same and not item_after_text(rest, lead, para[1])):
        return (depth, nested.end()), held(depth, (*reached, *inner(rest, nested), nested.end()))
    if same:
        return para, inside
    if lead >= base + 4:  # indented code opens no paragraph, and the item it runs in stays open
        return None, left
    return (depth, base), left


def lines_of(text):
    """(text's lines, whether each is code or a quote), judged on the raw lines before a line that starts with a blank,
    outside code, is joined to the prose line before it, as git prints a folded trailer, unless it credits on its own.
    An indented line is code unless it follows paragraph text, as in Markdown; a line in a list item indents from the
    item's content, as do a quote's markers. A fence opened on a list item's line closes at the item's content indent,
    or with the item at a line indented less."""
    lines, code, quote, quote_fence, after_text, text_indent = [], [], None, None, False, 0
    quote_base = 0  # the content indent of the item the open quote is in
    fence, indent, outers = None, 0, [0]  # the open fence, its content indent, and its items' containers', outermost
    floors = [0]  # the content indents of the open list items, each until a line is left of it
    for line in text.removeprefix('\ufeff').replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        cols = line.expandtabs(4)  # indents and the item's content indent count columns, to CommonMark's tab stops
        lead = len(cols) - len(cols.lstrip(' '))
        reached = [o for o in floors if o <= lead] if cols.strip() else floors
        closing = fence and cols.strip() and lead < indent  # the line lands in the innermost container it reaches
        if closing:
            fence, reached = None, sorted({*reached, *(o for o in outers[1:] if o <= lead)})
        base = max(reached)  # the innermost item the line stays in: its blocks start at its content
        floor = max(outers[0], base) if closing else base  # code only 4 past its content
        continues = after_text and lead >= text_indent + 4  # as in a quote
        # no item opens in indented code, nor where it cannot interrupt the paragraph
        blocked = continues or (not item_after_text(cols, lead, text_indent) if after_text else lead >= floor + 4)
        item = None if fence or blocked else LIST_FENCE.match(cols)
        home = max(base, text_indent) if after_text and lead >= text_indent else base  # a fence in the paragraph's item
        m = FENCE.match(cols, indent if fence else item.end() if item else home)
        opened = not (fence or blocked or BREAK.match(cols, base)) and ITEM_CODE.match(cols, lead)
        in_quote, lazy = QUOTE_MARKS.match(cols, base), False
        if fence:
            if m and m[1][0] == fence[0] and len(m[1]) >= len(fence) and not cols[m.end():].strip():
                fence, reached = None, sorted({*reached, *outers[1:], indent})  # its items stay open after it
            quoted = True
        elif m and not (m[1][0] == '`' and '`' in cols[m.end():]):
            fence, indent, quoted, quote = m[1], item.end() if item else home, True, None  # a fence ends the quote
            # its items' containers' content indents: the paragraph's or first marker's, each inner marker's
            outers = [min(item.start(1), text_indent if after_text else floor)] + inner(cols, item) if item else reached
        elif in_quote:
            if base != quote_base:  # a quote in another item: the open one closed with its item
                quote, quote_fence, quote_base = None, None, base
            quoted = True
            quote, quote_fence = quoted_line(cols[base:], quote_fence, quote)
        elif quote and line.strip() and not BREAK.match(cols, base) and not LIST_ITEM.match(cols, base):
            quoted = lazy = True  # a quote's paragraph runs on: Markdown's lazy continuation, every item still open
            reached = floors
        elif (line[:1] in (' ', '\t') and line.strip() and after_text and not opened and not credits(line)
              and (continues or not BREAK.match(cols, home))):  # a heading or break ends the paragraph
            lines[-1] += ' ' + line.strip()
            nested = not continues and item_after_text(cols, lead, text_indent)
            text_indent = nested.end() if nested else text_indent  # a nested item: later lines indent from its text
            floors = sorted({*reached, *inner(cols, nested), nested.end()}) if nested else floors
            continue
        else:
            quote = None  # the quote's paragraph takes no break or item lazily
            quoted = bool(opened) or (lead >= floor + 4 and bool(line.strip()) and not after_text)
            if opened:  # its containers' content indents: the paragraph's, each inner marker's, its own
                paragraph = [text_indent] if after_text and text_indent <= lead else []
                reached = sorted({*reached, *paragraph, *inner(cols, opened), opened.end()})
        quote = quote if quoted and line.strip() else None
        quote_fence = quote_fence if in_quote or lazy else None
        start = max(text_indent, base)
        underline = after_text and not cols[:start].strip() and BLOCK.match(cols, start)
        text = not quoted and bool(line.strip()) and not (BREAK.match(cols, base) or underline)
        items = text and (item_after_text(cols, lead, text_indent) if after_text else LIST_TEXT.match(cols, base))
        if items:
            floors = sorted({*reached, *inner(cols, items), items.end()})
        elif not (after_text and text):  # paragraph text runs on lazily, its items still open
            floors = reached
        text_indent, after_text = items.end() if items else text_indent if after_text else base, text
        lines.append(line)
        code.append(quoted)
    return lines, code


def offending(text, commit=False):
    """The footer lines of text, a body or (commit) a commit message, that credit an agent or link its session,
    stripped, in order; empty when it is clean."""
    lines, code = lines_of(text)
    paras = [list(p) for blank, p in groupby(range(len(lines)), lambda i: not lines[i].strip()) if not blank]
    found = []
    for para in reversed(paras[1:] if commit else paras):  # a commit's title paragraph is never the footer
        seen = [i for i in para if not code[i]]
        found[:0] = [lines[i].strip() for i in seen if credits(lines[i])]
        if len(seen) < len(para) or not all(KEY.match(lines[i]) or credits(lines[i]) for i in seen):
            break
    return found


def refusal(what, text, commit=False):
    """`<what> carries <line>: RULE` for the first offending line of text, None when it is clean."""
    found = offending(text, commit)
    return f'{what} carries {found[0]!r}: {RULE}' if found else None
