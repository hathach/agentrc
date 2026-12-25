"""The one rule by which harvest.py and reply.py tell that a person's comment in a review thread waits for an answer.
Stdlib only.

Each caller reads the thread itself, at its own time, leaves a resolved one alone (a resolve by hand settles it), and
feeds its comments newest first.

A script reaches it through its resolved path, as it reaches lib/windows.py:
`sys.path.insert(0, str(Path(__file__).resolve().parents[N] / 'lib'))`, then `import waiting_person`."""
from typing import Any, NamedTuple

# Who a run must not talk over (#591): an account the repository trusts, by GitHub's author_association.
TRUSTED = ('OWNER', 'MEMBER', 'COLLABORATOR')


class Comment(NamedTuple):
    id: int
    login: str | None
    association: str | None
    bot: bool
    raw: Any  # the caller's own record of it


def trusted(login, association, bot, excluded):
    """Whether an account is a person a run waits for: trusted, no Bot, none of the `excluded` logins (lower case)."""
    return association in TRUSTED and not bot and bool(login) and login.lower() not in excluded


def waiting(comments, author, viewer, skip=None):
    """The comments of an unresolved review thread that wait for an answer, newest first, from `comments`, its Comments
    newest first, read no further than needed: each one by a trusted person who is neither the PR's `author` nor `viewer`,
    the account gh acts as, that no later comment by the author answers. Anyone else's comment answers nothing: not a
    Bot account's, the author's included, nor the viewer's, whose comments are the run's own, the author's included when
    the viewer is the author, since GitHub cannot tell the run's reply that raced a person's comment from one that
    answered it. The comment with id `skip` is left out."""
    author, viewer = author.lower(), viewer.lower()
    for c in comments:
        if trusted(c.login, c.association, c.bot, (author, viewer)):
            if c.id != skip:
                yield c
        elif author != viewer and c.login and not c.bot and c.login.lower() == author:
            return
