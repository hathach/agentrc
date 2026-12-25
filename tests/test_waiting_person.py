"""Tests for lib/waiting_person.py: one table of review threads that harvest.py's GraphQL read and reply.py's REST read
must judge alike."""
import importlib.util
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import waiting_person  # noqa: E402
from helpers import guard_survivors  # noqa: E402


def setUpModule():
    guard_survivors(__name__)


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


harvest = load('waiting_harvest', 'skills/pr-babysit/scripts/harvest.py')
reply = load('waiting_reply', 'skills/pr-reply/scripts/reply.py')

# (login, author_association, account type) of a thread's comments; the PR's author is alice, gh acts as runner.
BOT, TRUSTED_BOT = ('coderabbitai', 'NONE', 'Bot'), ('helper', 'MEMBER', 'Bot')
BOB, CAROL, EVE = ('bob', 'COLLABORATOR', 'User'), ('carol', 'MEMBER', 'User'), ('eve', 'CONTRIBUTOR', 'User')
ALICE, RUNNER, DELETED = ('alice', 'OWNER', 'User'), ('runner', 'OWNER', 'User'), (None, 'MEMBER', 'User')
FIRST = 70  # the first comment's id; each later one's is one more

# (name, the thread's comments oldest first, the ids that wait newest first, {author, viewer, resolved} when not the defaults)
THREADS = [
    ('only a bot', [BOT, BOT], [], {}),
    ('a person', [BOT, BOB], [71], {}),
    ('a person who opened the thread', [BOB], [70], {}),
    ('an owner', [('bob', 'OWNER', 'User')], [70], {}),
    ('an untrusted account', [BOT, EVE], [], {}),
    ('no association', [BOT, ('eve', None, 'User')], [], {}),
    ('a bot the repository trusts', [BOT, TRUSTED_BOT], [], {}),
    ('a bot replied after the person', [BOB, BOT, TRUSTED_BOT], [70], {}),
    ('an untrusted account replied after the person', [BOB, EVE], [70], {}),
    ('the author answered', [BOT, BOB, ALICE], [], {}),
    ('the author answered before a bot', [BOB, ALICE, BOT], [], {}),
    ('an author the repository does not trust answered', [BOB, ('alice', 'CONTRIBUTOR', 'User')], [], {}),
    ('the author answered, cased otherwise', [BOB, ('Alice', 'OWNER', 'User')], [], {}),
    ('the author alone, cased otherwise', [('ALICE', 'OWNER', 'User')], [], {}),
    ('a Bot-typed author answers no one', [BOB, ('alice', 'NONE', 'Bot')], [70], {}),
    ('a person after the author', [ALICE, BOB], [71], {}),
    ('two persons', [BOB, CAROL], [71, 70], {}),
    ('a person after the one the author answered', [BOB, ALICE, CAROL, BOT], [72], {}),
    ("the run's own reply answers no one", [BOT, BOB, RUNNER], [71], {}),
    ("the run's own reply, cased otherwise, neither waits nor answers", [BOB, ('Runner', 'OWNER', 'User')], [70], {}),
    ("the run's own reply alone", [BOT, RUNNER], [], {}),
    ('the run is the author: its reply answers no one', [BOB, ALICE], [70], {'viewer': 'alice'}),
    ('the run is the author, cased otherwise', [BOB, ALICE], [70], {'viewer': 'Alice'}),
    ('the run is the author, alone', [BOT, ALICE], [], {'viewer': 'alice'}),
    ('a deleted account is no one', [BOT, DELETED], [], {}),
    ('nor does it hide the person before it', [BOB, DELETED], [70], {}),
    ('resolved', [BOT, BOB], [], {'resolved': True}),
]
# (name, comments, the id our reply is to, the id that holds it back or None, as above): pr-reply before it posts.
POSTS = [
    ('to the person who waits', [BOB], 70, None, {}),
    ('to a bot over a person', [BOT, BOB], 70, 71, {}),
    ('to a person over a later one', [BOB, CAROL], 70, 71, {}),
    ('to a person over an earlier one', [BOB, CAROL], 71, 70, {}),
    ('to a person before the run answered them', [BOB, RUNNER], 70, None, {}),
    ('to a bot once the author answered', [BOT, BOB, ALICE], 70, None, {}),
    ('in a resolved thread', [BOT, BOB], 70, None, {'resolved': True}),
]


class SharedRule(unittest.TestCase):
    def harvested(self, comments, author='alice', viewer='runner', resolved=False):
        """The ids human_waiting() reports of the thread, as GraphQL gives it."""
        nodes = [{'databaseId': i, 'author': login and {'__typename': kind, 'login': login}, 'authorAssociation': association, 'url': f'u/{i}',
                  'path': 'a.c', 'line': 1, 'originalLine': 1, 'createdAt': '2026-09-25T09:00:00Z', 'body': 'x'}
                 for i, (login, association, kind) in enumerate(comments, FIRST)]
        page = {'data': {'viewer': {'login': viewer}, 'repository': {'pullRequest': {'reviewThreads': {
            'pageInfo': {'hasNextPage': False, 'endCursor': None},
            'nodes': [{'id': 'T', 'isResolved': resolved, 'comments': {'pageInfo': {'hasPreviousPage': False, 'startCursor': None}, 'nodes': nodes}}]}}}}}
        with mock.patch.object(harvest, 'gh_json', return_value=page):
            return [w['id'] for w in harvest.human_waiting('o/r', 7, author, [], [])]

    def replier(self, comments, author='alice', viewer='runner', resolved=False, newest_first=False):
        """(reply.py's Poster on the thread as REST lists it, its resolves)."""
        listed = [{'id': i, 'in_reply_to_id': FIRST if i > FIRST else None, 'author_association': association,
                   'user': login and {'login': login + ('[bot]' if kind == 'Bot' and login != author else ''), 'type': kind}}
                  for i, (login, association, kind) in enumerate(comments, FIRST)]
        rest = {'user': {'login': viewer}, 'repos/o/r/pulls/7': {'user': {'login': author}},
                'repos/o/r/pulls/7/comments?per_page=100': listed[::-1] if newest_first else listed}
        resolves = []

        def graphql(query, variables):
            if query == reply.RESOLVE_MUTATION:
                resolves.append(variables['id'])
                return {'data': {'resolveReviewThread': {'thread': {'isResolved': True}}}}
            return {'data': {'repository': {'pullRequest': {'reviewThreads': {
                'pageInfo': {'hasNextPage': False, 'endCursor': None},
                'nodes': [{'id': 'T', 'isResolved': resolved, 'comments': {'nodes': [{'databaseId': FIRST}]}}]}}}}}
        for name, fake in (('api', lambda method, path, body=None, paginate=False: rest[path]), ('graphql', graphql)):
            patcher = mock.patch.object(reply, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        return reply.Poster('o/r', 7), resolves

    def named(self, why):
        return why and int(re.match(r'comment (\d+) by ', why)[1])

    def test_both_callers_judge_each_thread_alike(self):
        for name, comments, waits, over in THREADS:
            with self.subTest(name):
                self.assertEqual(self.harvested(comments, **over), waits[:1], 'harvest.py reports the newest')
                for newest_first in (False, True):
                    poster, resolves = self.replier(comments, **over, newest_first=newest_first)
                    self.assertEqual(self.named(poster.resolve({'id': FIRST})), waits[-1] if waits else None, 'reply.py names the first')
                    self.assertEqual(resolves, [] if waits or over.get('resolved') else ['T'])

    def test_the_rule_yields_every_waiting_comment_newest_first(self):
        for name, comments, waits, over in THREADS:
            if over.get('resolved'):
                continue
            with self.subTest(name):
                got = [waiting_person.Comment(i, login, association, kind == 'Bot', None)
                       for i, (login, association, kind) in enumerate(comments, FIRST)]
                self.assertEqual([c.id for c in waiting_person.waiting(reversed(got), 'alice', over.get('viewer', 'runner'))], waits)

    def test_a_reply_is_held_by_any_waiting_comment_but_its_target(self):
        for name, comments, target, held, over in POSTS:
            with self.subTest(name):
                poster, _ = self.replier(comments, **over)
                c = next(c for c in poster.review_comments() if c['id'] == target)
                self.assertEqual(self.named(poster.unanswered(c, 'not posted', post=True)), held)


if __name__ == '__main__':
    unittest.main()
