import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import git_env, guard_survivors  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'install.py'
USER_MD = ROOT / 'instructions' / 'user.md'
SKILLS = sorted(p.name for p in (ROOT / 'skills').iterdir() if (p / 'SKILL.md').is_file())
spec = importlib.util.spec_from_file_location('install', SCRIPT)
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)
SKILL = SKILLS[0]
SKILL_HOOKS = [s for s in SKILLS if (ROOT / 'hooks' / s / 'hooks.json').exists()]


def guard_command(script):
    """The settings command of a Python hook as entry_command() reads it: on Windows exec form under the installing
    interpreter, which Claude Code spawns with no shell."""
    command = shlex.quote(script.as_posix())
    return f'{shlex.quote(Path(sys.executable).as_posix())} {command}' if os.name == 'nt' else command


def gate_command(hooks):
    """The simplify gate's settings command: its sh wrapper, or on Windows its Python script."""
    gate = hooks / 'simplify-gate'
    return guard_command(gate / 'simplify_gate.py') if os.name == 'nt' else shlex.quote((gate / 'simplify-gate').as_posix())


def entry_command(hook):
    """A settings entry's command line, an exec-form entry's argument vector joined as bash quotes it."""
    return shlex.join([hook['command'], *hook['args']]) if 'args' in hook else hook['command']


def setUpModule():
    guard_survivors(__name__)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT.parent if os.name == 'nt' else None)
        self.home = Path(self.tmp.name)
        self.claude, self.codex = self.home / '.claude', self.home / '.codex'

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *argv, cwd=None):
        return subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True, text=True, cwd=cwd,
                              env={**os.environ, 'HOME': str(self.home), 'USERPROFILE': str(self.home)})

    def ok(self, *argv, cwd=None):
        done = self.run_cli(*argv, cwd=cwd)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def settings(self):
        return json.loads((self.claude / 'settings.json').read_text())

    def commands(self, data):
        return TestCommands.of(data)

    def gate_stops(self, data):
        """The simplify gate's Stop commands, other hooks' left out."""
        return [c for c in self.commands(data)['Stop'] if 'simplify-gate' in c]

    # --- selection ------------------------------------------------------------

    def test_nothing_is_selected_by_default_and_bad_selections_are_usage_errors(self):
        for argv in (['install'], ['install', '--skill', SKILL], ['install', '--agent', 'all'],
                     ['install', '--hook'], ['remove'], ['frob', '--skill']):
            done = self.run_cli(*argv)
            self.assertEqual(done.returncode, 2, argv)
        self.assertFalse(self.claude.exists(), 'nothing was created')

    def test_the_removed_herdr_plugin_flag_is_a_usage_error_before_any_change(self):
        done = self.run_cli('install', '--claude-md', '--herdr-plugin')
        self.assertEqual(done.returncode, 2)
        self.assertIn('unrecognized arguments: --herdr-plugin', done.stderr)
        self.assertEqual(os.listdir(self.home), [], 'nothing was linked')
        self.ok('install', '--claude-md')
        done = self.run_cli('remove', '--claude-md', '--herdr-plugin')
        self.assertEqual(done.returncode, 2)
        self.assertIn('unrecognized arguments: --herdr-plugin', done.stderr)
        self.assertTrue((self.claude / 'CLAUDE.md').is_symlink(), 'nothing was unlinked')

    # --- install --------------------------------------------------------------

    def test_skills_link_into_both_cli_dirs_and_nothing_else(self):
        out = self.ok('install', '--skill')
        for d in (self.claude / 'skills', self.codex / 'skills'):
            self.assertTrue(os.path.samefile(d / SKILL, ROOT / 'skills' / SKILL))
            self.assertEqual(sorted(p.name for p in d.iterdir()), SKILLS)
        self.assertEqual(out.count('->'), 2 * len(SKILLS) + len(SKILL_HOOKS), "and each skill's hook")
        self.assertFalse((self.claude / 'CLAUDE.md').exists())
        self.assertFalse((self.claude / 'agents').exists())
        self.assertEqual(self.ok('install', '--skill'), '', 'a rerun is silent')

    def test_each_flag_covers_its_kind_and_a_skill_brings_its_hook(self):
        self.ok('install', '--skill', '--agent', '--workflow', '--bin', '--claude-md')
        self.assertEqual(sorted(p.name for p in (self.codex / 'skills').iterdir()), SKILLS)
        self.assertTrue(os.path.samefile(self.claude / 'agents' / 'pvs-studio.md', ROOT / 'agents' / 'pvs-studio.md'))
        self.assertEqual(sorted(p.name for p in (self.codex / 'agents').iterdir()),
                         sorted(p.name for p in (ROOT / 'agents').iterdir()), 'every agent md and toml')
        self.assertTrue(os.path.samefile(self.claude / 'hooks' / 'simplify-gate', ROOT / 'hooks' / 'simplify-gate'))
        self.assertTrue(os.path.samefile(self.claude / 'workflows' / 'fix-issue.js', ROOT / 'workflows' / 'fix-issue.js'))
        self.assertTrue(os.path.samefile(self.claude / 'workflows' / 'code-audit.js', ROOT / 'workflows' / 'code-audit.js'))
        self.assertFalse((self.codex / 'workflows').exists(), 'workflows are Claude only')
        self.assertTrue(os.path.samefile(self.home / '.local' / 'bin' / 'lsusbt', ROOT / 'bin' / 'lsusbt'))
        self.assertTrue(os.path.samefile(self.claude / 'CLAUDE.md', USER_MD))
        self.assertTrue(os.path.samefile(self.codex / 'AGENTS.md', USER_MD))
        self.assertEqual((self.codex / 'AGENTS.md').read_text(encoding='utf-8'), USER_MD.read_text(encoding='utf-8'))
        self.assertEqual(self.ok('install', '--claude-md'), '', 'relative Codex link is idempotent outside HOME')

    def test_a_link_to_the_old_root_file_moves_to_the_user_file(self):
        self.claude.mkdir()
        os.symlink(ROOT / 'CLAUDE.md', self.claude / 'CLAUDE.md')
        self.ok('install', '--claude-md')
        self.assertTrue(os.path.samefile(self.claude / 'CLAUDE.md', USER_MD))

    def test_claude_md_brings_the_attribution_guard_and_remove_takes_it(self):
        self.ok('install', '--skill')
        self.assertFalse((self.claude / 'hooks' / install.RULE_HOOK).exists(), 'no skill brings it')
        hooks = self.claude / 'hooks'
        os.symlink(ROOT / 'hooks' / 'gone', hooks / 'gone')   # a retired hook, pruned as by --skill
        self.ok('install', '--claude-md')
        guard = hooks / install.RULE_HOOK
        self.assertTrue(os.path.samefile(guard, ROOT / 'hooks' / install.RULE_HOOK))
        self.assertFalse((hooks / 'gone').is_symlink())
        command = guard_command(guard / 'attribution_guard.py')
        self.assertEqual(self.commands(self.settings())['PreToolUse'].count(command), 1)
        self.assertEqual(self.ok('install', '--claude-md'), '', 'a rerun is a no-op')
        self.ok('remove', '--claude-md')
        self.assertFalse(guard.is_symlink())
        self.assertNotIn(command, self.commands(self.settings()).get('PreToolUse', []))
        self.assertTrue((hooks / 'simplify-gate').is_symlink(), "a skill's hook stays")

    def test_a_skill_hook_is_registered_once_with_absolute_quoted_commands(self):
        (self.claude).mkdir()
        before = {'model': 'x', 'hooks': {
            'SessionStart': [{'matcher': '*', 'hooks': [{'type': 'command', 'command': 'other'}]}],
            'Stop': [{'hooks': [{'type': 'command', 'command': 'other-stop'}]}]}}
        (self.claude / 'settings.json').write_text(json.dumps(before))
        self.ok('install', '--skill')
        launcher = gate_command(self.claude / 'hooks')
        guards =[guard_command(self.claude / 'hooks' / 'headless-chief' / g) for g in ('shadow_guard.py', 'chief_guard.py')]
        data = self.settings()
        self.assertEqual(data['model'], 'x')
        self.assertEqual(self.commands(data), {'SessionStart': ['other'], 'Stop': ['other-stop', launcher],
                                               'UserPromptSubmit': [launcher], 'PreToolUse': guards})
        self.assertEqual([g['matcher'] for g in data['hooks']['PreToolUse']], ['Workflow|Agent', 'Bash|Write'])
        stop = data['hooks']['Stop'][-1]['hooks'][0]
        self.assertEqual(stop['timeout'], 650)
        self.assertNotIn('matcher', data['hooks']['Stop'][-1])
        self.assertEqual(json.loads((self.claude / 'settings.json.before-agentrc').read_text()), before)
        self.assertEqual(self.ok('install', '--skill'), '', 'idempotent')
        self.assertEqual(self.settings(), data)

    def test_a_foreign_hook_with_relative_words_survives_a_run_from_inside_the_hooks(self):
        self.claude.mkdir()
        foreign = {'hooks': {'Stop': [{'hooks': [{'type': 'command', 'command': 'bash other-stop.sh'}]}]}}
        (self.claude / 'settings.json').write_text(json.dumps(foreign))
        self.ok('install', '--skill', cwd=ROOT / 'hooks')
        self.ok('remove', '--skill', cwd=ROOT / 'hooks')
        self.assertEqual(self.settings(), foreign)

    def test_a_foreign_exec_hook_naming_a_file_of_ours_survives(self):
        self.claude.mkdir()
        data = (self.claude / 'hooks' / 'headless-chief' / 'policy.json').as_posix()
        foreign = {'hooks': {'PreToolUse': [{'hooks': [
            {'type': 'command', 'command': 'audit.exe', 'args': ['--config', data]},
            {'type': 'command', 'command': 'audit.exe', 'args': [data, '--strict']}]}]}}
        (self.claude / 'settings.json').write_text(json.dumps(foreign))
        self.ok('install', '--skill')
        kept = [h for g in self.settings()['hooks']['PreToolUse'] for h in g['hooks'] if h['command'] == 'audit.exe']
        self.assertEqual(kept, foreign['hooks']['PreToolUse'][0]['hooks'], 'install keeps them')
        self.ok('remove', '--skill')
        self.assertEqual(self.settings(), foreign, 'remove keeps them')

    def test_a_hook_path_with_a_space_is_quoted(self):
        home = self.home / 'my home'
        home.mkdir()
        done = subprocess.run([sys.executable, str(SCRIPT), 'install', '--skill'],
                              capture_output=True, text=True,
                              env={**os.environ, 'HOME': str(home), 'USERPROFILE': str(home)})
        self.assertEqual(done.returncode, 0, done.stderr)
        data = json.loads((home / '.claude' / 'settings.json').read_text())
        gate = home / '.claude' / 'hooks' / 'simplify-gate'
        [command] = self.gate_stops(data)
        if os.name == 'nt':  # exec form: the path is one argument as written, with / separators
            [entry] = [h for g in data['hooks']['Stop'] for h in g['hooks'] if 'args' in h and 'simplify' in h['args'][0]]
            self.assertEqual(entry['args'], [(gate / 'simplify_gate.py').as_posix()])
        else:
            self.assertEqual(command, f"'{(gate / 'simplify-gate').as_posix()}'")

    def test_settings_are_utf8(self):
        self.claude.mkdir()
        before = {'model': 'Zoë ✔ ő'}  # outside the Windows ANSI code pages
        (self.claude / 'settings.json').write_bytes(json.dumps(before, ensure_ascii=False).encode())
        env = {**os.environ, 'HOME': str(self.home), 'USERPROFILE': str(self.home)}
        env.pop('PYTHONUTF8', None)
        done = subprocess.run([sys.executable, str(SCRIPT), 'install', '--skill'], capture_output=True, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads((self.claude / 'settings.json').read_bytes())['model'], before['model'])
        self.assertEqual(json.loads((self.claude / 'settings.json.before-agentrc').read_bytes()), before)

    def test_a_reinstall_replaces_the_entries_an_earlier_version_wrote(self):
        self.claude.mkdir()
        launcher = str(self.claude / 'hooks' / 'simplify-gate' / 'simplify-gate')
        old = [f"'{launcher}'", subprocess.list2cmdline([launcher])]  # backslashes on Windows
        (self.claude / 'settings.json').write_text(json.dumps({'hooks': {'Stop': [
            {'hooks': [{'type': 'command', 'command': command}]} for command in old]}}))
        self.ok('install', '--skill')
        self.assertEqual(self.gate_stops(self.settings()), [gate_command(self.claude / 'hooks')])

    def test_a_home_with_quotes_or_spaces_keeps_one_entry_per_hook(self):
        for name in ("O'Brien", "O'Brien Doe", 'John Doe'):
            with self.subTest(name):
                home = self.home / name
                claude = home / '.claude'
                claude.mkdir(parents=True)
                launcher = claude / 'hooks' / 'simplify-gate' / 'simplify-gate'
                guard = claude / 'hooks' / 'headless-chief' / 'chief_guard.py'
                # forms earlier versions wrote: bash quoting of the native path, and list2cmdline on Windows
                old = [shlex.quote(str(launcher))] + ([subprocess.list2cmdline([str(launcher)])] if os.name == 'nt' else [])
                old_guard = [shlex.quote(str(guard))] + ([subprocess.list2cmdline([str(guard)])] if os.name == 'nt' else [])
                (claude / 'settings.json').write_text(json.dumps({'hooks': {
                    'Stop': [{'hooks': [{'type': 'command', 'command': c}]} for c in old],
                    'PreToolUse': [{'hooks': [{'type': 'command', 'command': c}]} for c in old_guard]}}))
                env = {**os.environ, 'HOME': str(home), 'USERPROFILE': str(home)}
                for _ in range(2):
                    done = subprocess.run([sys.executable, str(SCRIPT), 'install', '--skill'], capture_output=True,
                                          text=True, env=env)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    data = json.loads((claude / 'settings.json').read_text())
                    self.assertEqual(self.gate_stops(data), [gate_command(claude / 'hooks')])
                    self.assertEqual(self.commands(data)['PreToolUse'].count(guard_command(guard)), 1)
                    self.assertEqual(len(self.commands(data)['PreToolUse']), 2, 'each guard once')
                done = subprocess.run([sys.executable, str(SCRIPT), 'remove', '--skill'], capture_output=True,
                                      text=True, env=env)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn('hooks', json.loads((claude / 'settings.json').read_text()))

    @unittest.skipUnless(os.name == 'nt', 'POSIX runs a Python hook by its shebang')
    def test_a_python_hook_is_exec_form_under_this_interpreter_on_windows(self):
        self.ok('install', '--skill')
        guard = self.claude / 'hooks' / 'headless-chief' / 'chief_guard.py'
        entry = self.settings()['hooks']['PreToolUse'][1]['hooks'][0]
        self.assertEqual((entry['command'], entry['args']), (Path(sys.executable).as_posix(), [guard.as_posix()]))
        payload = json.dumps({'tool_name': 'Bash', 'tool_input': {'command': 'ls'}})
        done = subprocess.run([entry['command'], *entry['args']], input=payload, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_chief_guards_block_when_they_fail_and_no_other_hook_does(self):
        self.ok('install', '--skill')
        hooks = self.settings()['hooks']
        entries = {e: [h for g in gs for h in g['hooks']] for e, gs in hooks.items()}
        self.assertEqual([h.get('onFailure') for h in entries['PreToolUse']], ['block', 'block'])
        others = [h for e, hs in entries.items() if e != 'PreToolUse' for h in hs]
        self.assertTrue(others)
        self.assertFalse([h for h in others if 'onFailure' in h])
        self.assertFalse([h for hs in entries.values() for h in hs if 'windows' in h], "hooks.json's own key stays out")

    @unittest.skipUnless(os.name == 'nt', 'POSIX needs no privilege to link')
    def test_no_symlink_privilege_refuses_before_touching_anything(self):
        def no_privilege(*args, **kwargs):
            raise OSError(None, 'A required privilege is not held by the client', None, 1314)

        with mock.patch.dict(os.environ, {'HOME': str(self.home), 'USERPROFILE': str(self.home)}),                 mock.patch.object(install.os, 'symlink', no_privilege), mock.patch('sys.stderr') as err,                 self.assertRaises(SystemExit) as done:
            install.main(['install', '--skill', '--claude-md'])
        self.assertEqual(done.exception.code, 1)
        self.assertIn('Developer Mode', ''.join(c.args[0] for c in err.write.call_args_list))
        self.assertEqual(os.listdir(self.home), [], 'nothing created')

    def test_a_dead_link_of_ours_is_pruned_and_foreign_links_and_content_stay(self):
        (self.claude / 'skills').mkdir(parents=True)
        os.symlink(ROOT / 'skills' / 'gone', self.claude / 'skills' / 'gone')
        os.symlink('/nonexistent/elsewhere', self.claude / 'skills' / 'foreign')
        (self.claude / 'skills' / 'mine').mkdir()
        (self.claude / 'skills' / 'mine' / 'SKILL.md').write_text('x')
        self.ok('install', '--skill')
        names = sorted(p.name for p in (self.claude / 'skills').iterdir())
        self.assertEqual(names, sorted(SKILLS + ['foreign', 'mine']))

    def test_a_hook_that_left_the_repo_is_unregistered_with_its_link(self):
        hooks = self.claude / 'hooks'
        hooks.mkdir(parents=True)
        os.symlink(ROOT / 'hooks' / 'gone', hooks / 'gone')   # a skill's hook since removed from agentrc
        gone = guard_command(hooks / 'gone' / 'gone_hook.py')
        (self.claude / 'settings.json').write_text(json.dumps({'hooks': {
            'Stop': [{'hooks': [{'type': 'command', 'command': 'other-stop'}, {'type': 'command', 'command': gone}]}],
            'SessionStart': [{'matcher': 'compact|clear', 'hooks': [{'type': 'command', 'command': gone}]}]}}))
        self.ok('install', '--skill')
        self.assertFalse((hooks / 'gone').is_symlink())
        commands = self.commands(self.settings())
        self.assertNotIn('SessionStart', commands)
        self.assertEqual(commands['Stop'][0], 'other-stop')
        self.assertNotIn(gone, [c for event in commands.values() for c in event])

    def test_a_hook_whose_directory_outlived_its_hooks_json_is_unregistered_with_its_link(self):
        repo, elsewhere = self.home / 'repo', self.home / 'elsewhere'
        (repo / 'skills').mkdir(parents=True)
        (repo / 'hooks' / 'moved' / '__pycache__').mkdir(parents=True)
        (repo / 'hooks' / 'attribution-guard').mkdir()
        (repo / 'hooks' / 'attribution-guard' / 'hooks.json').write_text(json.dumps(
            {'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': 'attribution_guard.py'}]}]}))
        (repo / 'instructions').mkdir()
        (repo / 'instructions' / 'user.md').write_text('x')
        elsewhere.mkdir()   # a link of the user's own, to a directory without hooks.json too
        hooks = self.claude / 'hooks'
        hooks.mkdir(parents=True)
        os.symlink(repo / 'hooks' / 'moved', hooks / 'moved')
        os.symlink(elsewhere, hooks / 'foreign')
        moved, foreign = (guard_command(hooks / n / 'hook.py') for n in ('moved', 'foreign'))
        (self.claude / 'settings.json').write_text(json.dumps({'model': 'x', 'hooks': {
            'PreToolUse': [{'hooks': [{'type': 'command', 'command': moved}, {'type': 'command', 'command': foreign}]}]}}))
        with mock.patch.object(install, 'REPO', repo), mock.patch.object(Path, 'home', return_value=self.home), \
                contextlib.redirect_stdout(io.StringIO()):
            install.main(['install', '--claude-md'])
        self.assertEqual(sorted(p.name for p in hooks.iterdir()), ['attribution-guard', 'foreign'])
        self.assertEqual(self.settings()['model'], 'x')
        commands = self.commands(self.settings())['PreToolUse']
        self.assertEqual(commands[0], foreign)
        self.assertNotIn(moved, commands)
        self.assertTrue((repo / 'hooks' / 'moved' / '__pycache__').is_dir(), 'the directory itself stays')

    def test_a_failed_settings_write_keeps_a_retired_hook_link_for_the_rerun(self):
        hooks = self.claude / 'hooks'
        hooks.mkdir(parents=True)
        os.symlink(ROOT / 'hooks' / 'gone', hooks / 'gone')
        gone = guard_command(hooks / 'gone' / 'gone_hook.py')
        (self.claude / 'settings.json').write_text(json.dumps({'hooks': {
            'Stop': [{'hooks': [{'type': 'command', 'command': gone}]}]}}))
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'write_settings', side_effect=OSError('disk full')), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
            install.main(['install', '--skill'])
        self.assertTrue((hooks / 'gone').is_symlink(), 'the rerun still finds the retired hook')
        self.ok('install', '--skill')
        self.assertFalse((hooks / 'gone').is_symlink())
        self.assertNotIn(gone, [c for event in self.commands(self.settings()).values() for c in event])

    def test_a_skill_directory_without_skill_md_is_not_linked_and_its_link_is_pruned(self):
        repo = self.home / 'repo'
        (repo / 'skills' / 'kept').mkdir(parents=True)
        (repo / 'skills' / 'kept' / 'SKILL.md').write_text('x')
        (repo / 'skills' / 'moved' / 'scripts' / '__pycache__').mkdir(parents=True)
        (repo / 'skills' / 'odd' / 'SKILL.md').mkdir(parents=True)
        (repo / 'hooks').mkdir()
        for d in (self.claude / 'skills', self.codex / 'skills'):
            d.mkdir(parents=True)
            os.symlink(repo / 'skills' / 'moved', d / 'moved')
            os.symlink(Path(os.path.relpath(repo / 'skills' / 'odd', d)), d / 'odd')
        (self.claude / 'skills' / 'real').mkdir()
        os.symlink(self.home, self.claude / 'skills' / 'foreign')
        with mock.patch.object(install, 'REPO', repo), mock.patch.object(Path, 'home', return_value=self.home), \
                contextlib.redirect_stdout(io.StringIO()):
            install.main(['install', '--skill'])
        self.assertEqual(sorted(p.name for p in (self.claude / 'skills').iterdir()), ['foreign', 'kept', 'real'])
        self.assertEqual(sorted(p.name for p in (self.codex / 'skills').iterdir()), ['kept'])
        self.assertTrue((repo / 'skills' / 'moved' / 'scripts' / '__pycache__').is_dir(), 'the directory itself stays')

    def test_replacing_a_link_never_touches_a_neighbouring_file(self):
        (self.claude / 'skills').mkdir(parents=True)
        os.symlink('/old/target', self.claude / 'skills' / SKILL)
        (self.claude / 'skills' / f'{SKILL}.agentrc-old').write_text('precious')
        self.ok('install', '--skill')
        self.assertEqual((self.claude / 'skills' / f'{SKILL}.agentrc-old').read_text(), 'precious')
        self.assertEqual(sorted(p.name for p in (self.claude / 'skills').iterdir()), sorted(SKILLS + [f'{SKILL}.agentrc-old']),
                         'no staging dir left behind')

    def test_prune_resolves_dot_dot_before_deciding_a_link_is_ours(self):
        (self.claude / 'skills').mkdir(parents=True)
        os.symlink(ROOT / 'skills' / '..' / '..' / 'elsewhere' / 'missing', self.claude / 'skills' / 'tricky')
        os.symlink(Path(os.path.relpath(ROOT / 'skills' / 'gone', self.claude / 'skills')), self.claude / 'skills' / 'gone')
        self.ok('install', '--skill')
        names = sorted(p.name for p in (self.claude / 'skills').iterdir())
        self.assertEqual(names, sorted(SKILLS + ['tricky']), 'a relative dead link of ours goes, a dotted foreign one stays')

    def test_unusable_settings_refuse_before_any_link_or_unlink(self):
        self.claude.mkdir()
        for bad in ('{not json', '{"hooks": []}', '{"hooks": {"Stop": [{"hooks": "x"}]}}'):
            (self.claude / 'settings.json').write_text(bad)
            done = self.run_cli('install', '--skill')
            self.assertEqual(done.returncode, 1, bad)
            self.assertIn('fix it first', done.stderr)
            self.assertFalse((self.claude / 'skills').exists(), bad)
        self.ok('install', '--agent')  # no hook, settings never read
        (self.claude / 'settings.json').unlink()
        self.ok('install', '--skill')
        (self.claude / 'settings.json').write_text('{not json')
        self.assertEqual(self.run_cli('remove', '--skill').returncode, 1)
        self.assertTrue((self.claude / 'hooks' / 'simplify-gate').is_symlink(), 'still linked')
        (self.claude / 'settings.json').write_text('{"model": "x"}')
        self.assertNotIn('updated', self.ok('remove', '--skill'))
        self.assertEqual((self.claude / 'settings.json').read_text(), '{"model": "x"}', 'a no-op keeps the file byte for byte')
        self.assertFalse((self.claude / 'settings.json.before-agentrc').exists())

    def test_statusline_links_its_files_and_sets_the_setting_once(self):
        self.claude.mkdir()
        (self.claude / 'settings.json').write_text(json.dumps({'model': 'x', 'hooks': {}}))
        self.ok('install', '--statusline')
        for name in ('statusline.sh', 'statusline-codex-usage.py', 'statusline-prs.py'):
            # Windows reads an absolute link target back with its \\?\ prefix and \ separators
            self.assertEqual(os.path.normcase(os.readlink(self.claude / name).removeprefix('\\\\?\\')),
                             os.path.normcase(ROOT / 'statusline' / name))
        self.assertEqual(self.settings(), {'model': 'x', 'hooks': {}, 'statusLine': {
            'type': 'command', 'command': 'bash "$HOME/.claude/statusline.sh"'}}, 'hooks untouched')
        self.assertEqual(self.ok('install', '--statusline'), '', 'a rerun is silent')
        self.ok('remove', '--statusline')
        self.assertFalse((self.claude / 'statusline.sh').is_symlink())
        self.assertEqual(self.settings(), {'model': 'x', 'hooks': {}})

    def test_another_statusline_refuses_install_and_survives_remove(self):
        self.claude.mkdir()
        mine = {'statusLine': {'type': 'command', 'command': 'bash ~/.claude/statusline.sh'}}
        (self.claude / 'settings.json').write_text(json.dumps(mine))
        done = self.run_cli('install', '--statusline')
        self.assertEqual(done.returncode, 1)
        self.assertIn('another statusLine', done.stderr)
        self.assertFalse((self.claude / 'statusline.sh').is_symlink(), 'refused before linking')
        os.symlink('/dotfiles/statusline.sh', self.claude / 'statusline.sh')
        self.assertIn('left alone', self.ok('remove', '--statusline'))
        self.assertEqual(self.settings(), mine)
        self.assertEqual(os.readlink(self.claude / 'statusline.sh'), '/dotfiles/statusline.sh', 'the link it runs stays')

    def test_permissions_append_after_the_users_denies_once(self):
        self.claude.mkdir()
        user = ['Bash(rm *)', install.PERMISSIONS[1], 'Read(./.env)']
        before = {'model': 'x', 'permissions': {'allow': ['Bash(ls)'], 'deny': user}}
        (self.claude / 'settings.json').write_text(json.dumps(before))
        self.ok('install', '--permissions')
        data = self.settings()
        added = [rule for rule in install.PERMISSIONS if rule not in user]
        self.assertEqual(data, {'model': 'x', 'permissions': {'allow': ['Bash(ls)'], 'deny': user + added}})
        self.assertEqual(json.loads((self.claude / install.OWNED).read_text()), added, 'the user\'s own is not ours')
        self.assertEqual(json.loads((self.claude / 'settings.json.before-agentrc').read_text()), before)
        text = (self.claude / 'settings.json').read_bytes()
        self.assertEqual(self.ok('install', '--permissions'), '', 'a rerun is silent')
        self.assertEqual((self.claude / 'settings.json').read_bytes(), text, 'and rewrites nothing')

    def test_an_upgrade_retires_the_publishing_rule_install_added_and_keeps_the_users_own(self):
        self.claude.mkdir()
        (ours, users), kept = ('Bash(gh pr merge *)', 'Bash(gh pr review *--approve*)'), list(install.PERMISSIONS)
        self.assertFalse({ours, users} & set(kept), 'a headless chief\'s alone now')
        (self.claude / 'settings.json').write_text(json.dumps({'permissions': {'deny': [ours, users] + kept}}))
        (self.claude / install.OWNED).write_text(json.dumps([ours] + kept))
        self.ok('install', '--permissions')
        self.assertEqual(self.settings()['permissions']['deny'], [users] + kept)
        self.assertEqual(json.loads((self.claude / install.OWNED).read_text()), kept)

    def test_remove_takes_out_only_the_permissions_install_added(self):
        self.claude.mkdir()
        mine = install.PERMISSIONS[0]
        (self.claude / 'settings.json').write_text(json.dumps({'permissions': {'deny': [mine, 'Bash(rm *)']}}))
        self.ok('install', '--permissions')
        self.ok('remove', '--permissions')
        self.assertEqual(self.settings(), {'permissions': {'deny': [mine, 'Bash(rm *)']}}, 'the identical one was mine')
        self.assertFalse((self.claude / install.OWNED).exists())
        self.assertEqual(self.ok('remove', '--permissions'), '', 'nothing left to take out')
        (self.claude / 'settings.json').write_text('{"model": "x"}')
        self.ok('install', '--permissions')
        self.ok('remove', '--permissions')
        self.assertEqual(self.settings(), {'model': 'x'}, 'an emptied deny list and permissions go')

    def test_permissions_and_skill_hooks_are_one_settings_write(self):
        out = self.ok('install', '--skill', '--permissions')
        self.assertEqual(out.count('updated '), 2, 'the record and settings.json once')
        data = self.settings()
        self.assertEqual(data['permissions']['deny'], list(install.PERMISSIONS))
        self.assertIn('PreToolUse', data['hooks'])
        self.assertEqual(self.ok('install', '--skill', '--permissions'), '')
        self.ok('remove', '--skill', '--permissions')
        self.assertEqual(self.settings(), {})
        self.assertFalse((self.claude / install.OWNED).exists())

    def test_permissions_of_the_wrong_shape_refuse_before_any_change(self):
        self.claude.mkdir()
        shapes = ('{"permissions": []}', '{"permissions": {"deny": "Bash(rm *)"}}', '{"permissions": {"deny": [null]}}')
        for action, bad in [('install', bad) for bad in shapes] + [('remove', shapes[0])]:
            (self.claude / 'settings.json').write_text(bad)
            done = self.run_cli(action, '--skill', '--permissions')
            self.assertEqual(done.returncode, 1, (bad, action))
            self.assertIn('fix it first', done.stderr)
            self.assertFalse((self.claude / 'skills').exists(), bad)
            self.assertEqual((self.claude / 'settings.json').read_text(), bad)
            self.assertFalse((self.claude / install.OWNED).exists())
        (self.claude / 'settings.json').unlink()
        for record in ('{not json', '{"rule": 1}', '[1]'):
            (self.claude / install.OWNED).write_text(record)
            done = self.run_cli('install', '--permissions')
            self.assertEqual(done.returncode, 1, record)
            self.assertIn(install.OWNED, done.stderr)
            self.assertFalse((self.claude / 'settings.json').exists(), record)

    def test_a_failed_settings_write_keeps_a_retired_permission_recorded(self):
        self.claude.mkdir()
        retired, record = 'Bash(retired *)', self.claude / install.OWNED
        (self.claude / 'settings.json').write_text(json.dumps({'permissions': {'deny': [retired]}}))
        record.write_text(json.dumps([retired]))
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'write_settings', side_effect=OSError('disk full')), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
            install.main(['install', '--permissions'])
        self.assertEqual(json.loads(record.read_text()), [retired], 'still ours for the rerun, the unwritten ones not')
        self.ok('install', '--permissions')
        self.assertEqual(self.settings()['permissions']['deny'], list(install.PERMISSIONS))
        self.assertEqual(json.loads(record.read_text()), list(install.PERMISSIONS))
        self.ok('remove', '--permissions')
        self.assertEqual(self.settings(), {})

    def test_a_failed_settings_write_records_no_rule_it_left_out(self):
        self.claude.mkdir()
        path, record, mine = self.claude / 'settings.json', self.claude / install.OWNED, install.PERMISSIONS[0]
        path.write_text('{}')
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'write_settings', side_effect=OSError('disk full')), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
            install.main(['install', '--permissions'])
        self.assertFalse(record.exists(), 'none of the rules reached settings.json')
        path.write_text(json.dumps({'permissions': {'deny': [mine]}}))
        self.ok('remove', '--permissions')
        self.assertEqual(self.settings(), {'permissions': {'deny': [mine]}}, 'the user\'s own rule stays')

        def cut_short(before, after):
            path.write_text(after[:5])
            raise OSError('disk full')
        path.write_text('{}')
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'write_settings', side_effect=cut_short), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
            install.main(['install', '--permissions'])
        self.assertEqual(json.loads(record.read_text()), list(install.PERMISSIONS), 'unreadable: still possibly ours')

    def test_a_failed_settings_write_over_empty_settings_records_no_rule(self):
        self.claude.mkdir()
        path, record, mine = self.claude / 'settings.json', self.claude / install.OWNED, install.PERMISSIONS[0]
        path.write_text('')
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'write_settings', side_effect=OSError('disk full')), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
            install.main(['install', '--permissions'])
        self.assertFalse(record.exists(), 'none of the rules reached settings.json')
        path.write_text(json.dumps({'permissions': {'deny': [mine]}}))
        self.ok('remove', '--permissions')
        self.assertEqual(self.settings(), {'permissions': {'deny': [mine]}}, 'the user\'s own rule stays')

    def test_a_failed_settings_write_that_leaves_no_readable_deny_keeps_the_record(self):
        self.ok('install', '--permissions')
        path, record = self.claude / 'settings.json', self.claude / install.OWNED
        for left in ('{"permissions": {"deny": null}}', '{"permissions": {"deny": ""}}'):
            def cut_short(before, after):
                path.write_text(left)
                raise OSError('disk full')
            with mock.patch.object(Path, 'home', return_value=self.home), \
                    mock.patch.object(install, 'write_settings', side_effect=cut_short), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(OSError, 'disk full'):
                install.main(['install', '--skill', '--permissions'])
            self.assertEqual(json.loads(record.read_text()), list(install.PERMISSIONS), repr(left))
            path.write_text(json.dumps({'permissions': {'deny': list(install.PERMISSIONS)}}))

    def test_a_failed_record_update_after_a_failed_settings_write_reports_the_settings_error(self):
        self.claude.mkdir()
        (self.claude / 'settings.json').write_text('{}')
        record, real_write_owned = self.claude / install.OWNED, install.write_owned

        def write_owned(owned):
            if record.exists():
                raise OSError('record write failed')
            real_write_owned(owned)
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'write_settings', side_effect=OSError('disk full')), \
                mock.patch.object(install, 'write_owned', side_effect=write_owned), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(OSError, 'disk full'):
            install.main(['install', '--permissions'])
        self.assertEqual(json.loads(record.read_text()), list(install.PERMISSIONS), 'left pending')

    def test_a_record_write_cut_short_keeps_the_previous_record(self):
        self.claude.mkdir()
        record, before = self.claude / install.OWNED, json.dumps(['Bash(old *)'])
        record.write_text(before)
        real_fdopen = os.fdopen

        def cut_short(fd, *args, **kwargs):
            with real_fdopen(fd, *args, **kwargs) as out:
                out.write('[\n ')
                raise OSError('disk full')
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install.os, 'fdopen', side_effect=cut_short), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(OSError):
            install.write_owned(['Bash(new *)'])
        self.assertEqual(record.read_text(), before)
        self.assertEqual(sorted(path.name for path in self.claude.iterdir()), [install.OWNED], 'no sibling left')

    def test_a_settings_write_cut_short_keeps_the_previous_settings(self):
        self.claude.mkdir()
        path, before, real_fdopen = self.claude / 'settings.json', json.dumps({'model': 'mine'}), os.fdopen
        path.write_text(before)
        opened = []

        def cut_short(fd, *args, **kwargs):  # the backup, opened first, is written whole
            opened.append(fd)
            if len(opened) == 1:
                return real_fdopen(fd, *args, **kwargs)
            with real_fdopen(fd, *args, **kwargs) as out:
                out.write('{\n ')
                raise OSError('disk full')
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install.os, 'fdopen', side_effect=cut_short), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(OSError, 'disk full'):
            install.write_settings(before, '{"permissions": {}}\n')
        self.assertEqual(path.read_text(), before)
        backup = self.claude / 'settings.json.before-agentrc'
        self.assertEqual(backup.read_text(), before, 'cut short in the settings write, not the backup\'s')
        left = sorted(p.name for p in self.claude.iterdir())
        self.assertEqual(left, ['settings.json', 'settings.json.before-agentrc'], 'no sibling left but the backup')

    def held_open(self, fails):
        """install.windows' os as Windows has it, os.replace refused while settings.json is held open for fails
        calls, and the replace calls it saw."""
        calls, real = [], os.replace

        def replace(src, dst):
            if Path(dst).name != 'settings.json':  # the backup's replace
                return real(src, dst)
            calls.append(dst)
            if len(calls) <= fails:
                raise PermissionError(13, 'held open', str(dst))
            return real(src, dst)
        return mock.patch.object(install.windows, 'os', types.SimpleNamespace(name='nt', replace=replace)), calls

    def test_a_settings_write_retries_while_the_settings_are_held_open(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        held, calls = self.held_open(1)
        with mock.patch.object(Path, 'home', return_value=self.home), held, \
                mock.patch.object(install.windows.time, 'sleep'), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual((path.read_text(), len(calls)), (after, 2))
        left = sorted(p.name for p in self.claude.iterdir())
        self.assertEqual(left, ['settings.json', 'settings.json.before-agentrc'], 'no sibling left but the backup')

    def test_settings_held_open_past_the_retries_keep_the_previous_settings(self):
        self.claude.mkdir()
        path, before = self.claude / 'settings.json', json.dumps({'model': 'mine'})
        path.write_text(before)
        held, calls = self.held_open(50)
        with mock.patch.object(Path, 'home', return_value=self.home), held, \
                mock.patch.object(install.windows.time, 'sleep'), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(PermissionError, 'held open'):
            install.write_settings(before, '{"permissions": {}}\n')
        self.assertEqual((path.read_text(), len(calls)), (before, 50))
        left = sorted(p.name for p in self.claude.iterdir())
        self.assertEqual(left, ['settings.json', 'settings.json.before-agentrc'], 'no sibling left but the backup')

    def test_a_read_only_settings_file_held_open_leaves_no_sibling_and_reports_the_replace(self):
        self.claude.mkdir()
        path, before, real_unlink = self.claude / 'settings.json', json.dumps({'model': 'mine'}), os.unlink
        path.write_text(before)
        os.chmod(path, stat.S_IREAD)

        def unlink(name):  # as Windows refuses deleting a read-only file
            if not os.stat(name).st_mode & stat.S_IWRITE:
                raise PermissionError(13, 'read-only', str(name))
            real_unlink(name)
        held, calls = self.held_open(50)
        with mock.patch.object(Path, 'home', return_value=self.home), held, \
                mock.patch.object(install.windows.time, 'sleep'), mock.patch.object(install.os, 'unlink', unlink), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(PermissionError, 'held open'):
            install.write_settings(before, '{"permissions": {}}\n')
        self.assertEqual((path.read_text(), len(calls)), (before, 50))
        left = sorted(p.name for p in self.claude.iterdir())
        self.assertEqual(left, ['settings.json', 'settings.json.before-agentrc'], 'no sibling left but the backup')

    @unittest.skipIf(os.name == 'nt', 'POSIX modes')
    def test_the_settings_backup_is_created_with_a_private_mode(self):
        self.claude.mkdir()
        path, created, real = self.claude / 'settings.json', [], install.copy_access
        path.write_text('{}')
        os.chmod(path, 0o644)

        def copy_access(src, dst):  # a reader opening the backup before it is narrowed keeps reading it
            created.append(stat.S_IMODE(os.stat(dst).st_mode))
            real(src, dst)
        umask = os.umask(0)
        try:
            with mock.patch.object(Path, 'home', return_value=self.home), \
                    mock.patch.object(install, 'copy_access', copy_access), contextlib.redirect_stdout(io.StringIO()):
                install.write_settings('{}', '{"permissions": {}}\n')
        finally:
            os.umask(umask)
        self.assertEqual(created, [0o600, 0o600], 'the backup and the sibling, as created: owner-only')
        self.assertEqual(stat.S_IMODE((self.claude / 'settings.json.before-agentrc').stat().st_mode), 0o644)

    @unittest.skipUnless(hasattr(os, 'getgroups') and set(os.getgroups()) - {os.getgid()}, 'needs a second group')
    def test_a_settings_write_keeps_the_group(self):
        self.claude.mkdir()
        path, group = self.claude / 'settings.json', min(set(os.getgroups()) - {os.getgid()})
        path.write_text('{}')
        os.chown(path, -1, group)
        os.chmod(path, 0o640)
        self.ok('install', '--permissions')
        self.assertEqual(self.settings()['permissions']['deny'], list(install.PERMISSIONS))
        for name in ('settings.json', 'settings.json.before-agentrc'):
            info = (self.claude / name).stat()
            self.assertEqual((info.st_gid, stat.S_IMODE(info.st_mode)), (group, 0o640), name)

    def test_attributes_and_group_refused_still_write_the_settings(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        refused = mock.Mock(side_effect=PermissionError(1, 'not permitted'))
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install.os, 'listxattr', return_value=['security.agentrc'], create=True), \
                mock.patch.object(install.os, 'getxattr', return_value=b'x', create=True), \
                mock.patch.object(install.os, 'setxattr', refused, create=True), \
                mock.patch.object(install.os, 'chown', refused, create=True), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual(path.read_text(), after)
        self.assertEqual(refused.call_count, 4, 'an attribute and the group, for the backup and the settings')

    @unittest.skipUnless(shutil.which('setfacl') and shutil.which('getfacl'), 'needs setfacl and getfacl')
    def test_a_settings_write_keeps_the_access_control_list(self):
        self.claude.mkdir()
        path = self.claude / 'settings.json'
        path.write_text('{}')
        os.chmod(path, 0o640)
        if subprocess.run(['setfacl', '-m', 'g::-,u:root:r', str(path)], capture_output=True).returncode:
            self.skipTest('the test filesystem takes no POSIX ACL')
        acl = subprocess.run(['getfacl', '-cp', str(path)], capture_output=True, text=True, check=True).stdout
        self.ok('install', '--permissions')
        self.assertEqual(self.settings()['permissions']['deny'], list(install.PERMISSIONS))
        for name in ('settings.json', 'settings.json.before-agentrc'):
            self.assertEqual(subprocess.run(['getfacl', '-cp', str(self.claude / name)], capture_output=True,
                                            text=True, check=True).stdout, acl, name)

    @unittest.skipUnless(shutil.which('setfacl') and shutil.which('getfacl'), 'needs setfacl and getfacl')
    def test_a_settings_write_drops_the_access_control_list_the_directory_gives(self):
        self.claude.mkdir()
        if subprocess.run(['setfacl', '-d', '-m', 'u:root:r', str(self.claude)], capture_output=True).returncode:
            self.skipTest('the test filesystem takes no POSIX ACL')
        path, record = self.claude / 'settings.json', self.claude / install.OWNED
        path.write_text('{}')
        record.write_text('[]')
        for name in (path, record):
            subprocess.run(['setfacl', '-b', str(name)], check=True)
            os.chmod(name, 0o640)
        acl = subprocess.run(['getfacl', '-cp', str(path)], capture_output=True, text=True, check=True).stdout
        self.ok('install', '--permissions')
        self.assertEqual(self.settings()['permissions']['deny'], list(install.PERMISSIONS))
        for name in ('settings.json', install.OWNED, 'settings.json.before-agentrc'):
            self.assertEqual(subprocess.run(['getfacl', '-cp', str(self.claude / name)], capture_output=True,
                                            text=True, check=True).stdout, acl, name)

    @unittest.skipUnless(hasattr(os, 'getgroups') and set(os.getgroups()) - {os.getegid()}, 'needs a second group')
    def test_a_settings_write_refused_the_group_grants_the_group_nothing(self):
        self.claude.mkdir()
        path, group = self.claude / 'settings.json', min(set(os.getgroups()) - {os.getegid()})
        before, after = json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        os.chown(path, -1, group)
        os.chmod(path, 0o640)
        refused = mock.Mock(side_effect=PermissionError(1, 'not permitted'))
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install.os, 'chown', refused), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual(path.read_text(), after)
        for name in ('settings.json', 'settings.json.before-agentrc'):
            info = (self.claude / name).stat()
            self.assertNotEqual(info.st_gid, group, name)
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o600, name)

    @unittest.skipUnless(hasattr(os, 'getgroups') and set(os.getgroups()) - {os.getegid()}, 'needs a second group')
    @unittest.skipUnless(shutil.which('setfacl') and shutil.which('getfacl'), 'needs setfacl and getfacl')
    def test_a_settings_write_refused_the_group_and_its_acl_is_owner_only(self):
        self.claude.mkdir()
        path, group = self.claude / 'settings.json', min(set(os.getgroups()) - {os.getegid()})
        before, after = json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        os.chown(path, -1, group)
        os.chmod(path, 0o644)
        if subprocess.run(['setfacl', '-m', 'u:root:-', str(path)], capture_output=True).returncode:
            self.skipTest('the test filesystem takes no POSIX ACL')
        refused = mock.Mock(side_effect=PermissionError(1, 'not permitted'))
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install.os, 'chown', refused), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual(path.read_text(), after)
        for name in ('settings.json', 'settings.json.before-agentrc'):
            mode = stat.S_IMODE((self.claude / name).stat().st_mode)
            self.assertEqual(mode, 0o600, f'{name}: other reads past the ACL')

    @unittest.skipIf(os.name == 'nt', 'POSIX modes')
    def test_an_access_acl_refused_leaves_the_settings_owner_only(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        os.chmod(path, 0o644)
        refused = mock.Mock(side_effect=PermissionError(1, 'not permitted'))
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install.os, 'listxattr', return_value=[install.ACCESS_ACL], create=True), \
                mock.patch.object(install.os, 'getxattr', return_value=b'x', create=True), \
                mock.patch.object(install.os, 'setxattr', refused, create=True), \
                contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual(path.read_text(), after)
        for name in ('settings.json', 'settings.json.before-agentrc'):
            self.assertEqual(stat.S_IMODE((self.claude / name).stat().st_mode), 0o600, name)

    @unittest.skipIf(os.name == 'nt', 'POSIX modes')
    def test_an_inherited_acl_that_stays_costs_the_settings_their_group_bits(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        os.chmod(path, 0o640)

        def listed(name):  # the settings carry no ACL; the siblings written beside them inherit one
            return [] if Path(name) == path else [install.ACCESS_ACL]
        refused = mock.Mock(side_effect=PermissionError(1, 'not permitted'))
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'xattr_names', listed), \
                mock.patch.object(install.os, 'listxattr', create=True), \
                mock.patch.object(install.os, 'removexattr', refused, create=True), \
                contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual(path.read_text(), after)
        self.assertEqual(refused.call_count, 2, 'the backup\'s and the sibling\'s inherited ACL')
        for name in ('settings.json', 'settings.json.before-agentrc'):
            mode = stat.S_IMODE((self.claude / name).stat().st_mode)
            self.assertEqual(mode, 0o600, f'{name}: the mask grants nothing')

    def test_the_settings_access_is_copied_before_any_text_is_written(self):
        self.claude.mkdir()
        path, sizes, real = self.claude / 'settings.json', [], install.copy_access
        before, after = json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)

        def copy_access(src, dst):  # a reader the copied access excludes must find nothing yet
            sizes.append(os.stat(dst).st_size)
            real(src, dst)
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'copy_access', copy_access), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual((path.read_text(), sizes), (after, [0, 0]), 'the backup and the sibling, both empty')

    def test_a_backup_whose_access_copy_failed_is_not_left_behind(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        backup, real = self.claude / 'settings.json.before-agentrc', install.copy_access
        path.write_text(before)

        def copy_access(src, dst):
            if not backup.exists():  # the backup's sibling
                os.chmod(dst, stat.S_IREAD)  # as copy_access leaves a read-only settings file's copy on Windows
                raise OSError('access refused')
            real(src, dst)
        with mock.patch.object(Path, 'home', return_value=self.home), \
                mock.patch.object(install, 'copy_access', copy_access), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(OSError, 'access refused'):
            install.write_settings(before, after)
        self.assertEqual((path.read_text(), sorted(p.name for p in self.claude.iterdir())), (before, ['settings.json']))
        with mock.patch.object(Path, 'home', return_value=self.home), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual((path.read_text(), backup.read_text()), (after, before))

    def test_a_backup_write_killed_before_its_replace_leaves_no_backup(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        backup = self.claude / 'settings.json.before-agentrc'
        path.write_text(before)

        def killed(src, dst):  # as SIGKILL or a power loss would stop the run there, no handler run
            raise SystemExit('killed')
        with mock.patch.object(Path, 'home', return_value=self.home), mock.patch.object(install, 'discard'), \
                mock.patch.object(install.windows, 'replace', killed), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit):
            install.write_settings(before, after)
        left = sorted(p.name for p in self.claude.iterdir())
        self.assertEqual((path.read_text(), left[0][:9], left[1:]), (before, '.agentrc-', ['settings.json']),
                         'a stray sibling, no backup')
        with mock.patch.object(Path, 'home', return_value=self.home), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual((path.read_text(), backup.read_text()), (after, before))

    def test_a_dangling_link_at_the_backup_name_is_left_alone(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        backup, elsewhere = self.claude / 'settings.json.before-agentrc', self.home / 'elsewhere'
        path.write_text(before)
        try:
            backup.symlink_to(elsewhere)
        except OSError:
            self.skipTest('no symlinks here')
        with mock.patch.object(Path, 'home', return_value=self.home), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual((path.read_text(), backup.is_symlink(), elsewhere.exists()), (after, True, False))

    def test_on_windows_the_backup_and_the_sibling_are_born_with_the_settings_dacl(self):
        self.claude.mkdir()
        path, created = self.claude / 'settings.json', []
        before, after = json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)

        def create(name, like=None):  # windows.create stood in for: its DACL is CreateFileW's, tested beside it
            created.append((name.name[:9], like))
            return os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        with mock.patch.object(Path, 'home', return_value=self.home), mock.patch.object(install.os, 'name', 'nt'), \
                mock.patch.object(install.windows, 'create', create), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
            install.write_owned(['Bash(rm:*)'])
        self.assertEqual(path.read_text(), after)
        self.assertEqual(created, [('.agentrc-', path), ('.agentrc-', path), ('.agentrc-', None)],
                         'the backup\'s sibling and the settings\'; a first ownership record has no DACL to take')

    def test_a_sibling_already_in_the_settings_mode_is_not_chmodded(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        os.chmod(path, 0o600)
        refused = mock.Mock(side_effect=PermissionError(13, 'the DACL denies FILE_WRITE_ATTRIBUTES'))
        with mock.patch.object(Path, 'home', return_value=self.home), mock.patch.object(install.os, 'chmod', refused), \
                contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual((path.read_text(), refused.call_count), (after, 0))

    @unittest.skipUnless(os.name == 'nt', 'icacls and a DACL are Windows\'')
    def test_a_settings_write_keeps_a_protected_dacl(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r', f'{os.environ["USERNAME"]}:(F)'],
                       capture_output=True, check=True)

        def dacl(name):  # icacls: the name, then its ACEs one per line, a blank line and a summary
            listed = subprocess.run(['icacls', str(name)], capture_output=True, text=True, check=True).stdout
            return [ace.strip() for ace in listed.replace(str(name), '', 1).split('\n\n')[0].splitlines()]
        acl = dacl(path)
        with mock.patch.object(Path, 'home', return_value=self.home), contextlib.redirect_stdout(io.StringIO()):
            install.write_settings(before, after)
        self.assertEqual(path.read_text(), after)
        for name in ('settings.json', 'settings.json.before-agentrc'):
            self.assertEqual(dacl(self.claude / name), acl, name)

    @unittest.skipUnless(os.name == 'nt', 'only Windows refuses replacing a file another process holds open')
    def test_a_settings_write_waits_out_a_reader_holding_them_open(self):
        self.claude.mkdir()
        path, before, after = self.claude / 'settings.json', json.dumps({'model': 'mine'}), '{"permissions": {}}\n'
        path.write_text(before)
        reader = subprocess.Popen([sys.executable, '-c', 'import sys, time\nwith open(sys.argv[1]):\n'
                                   '    print(flush=True)\n    time.sleep(0.2)', str(path)], stdout=subprocess.PIPE)
        try:
            reader.stdout.readline()
            with mock.patch.object(Path, 'home', return_value=self.home), contextlib.redirect_stdout(io.StringIO()):
                install.write_settings(before, after)
        finally:
            reader.stdout.close()
            reader.wait(10)
        self.assertEqual(path.read_text(), after)

    def test_a_linked_settings_file_keeps_its_link_and_mode(self):
        self.claude.mkdir()
        dotfiles = self.home / 'dotfiles'
        dotfiles.mkdir()
        (dotfiles / 'settings.json').write_text('{}')
        os.chmod(dotfiles / 'settings.json', 0o644)
        os.symlink(dotfiles / 'settings.json', self.claude / 'settings.json')
        self.ok('install', '--permissions')
        self.assertTrue((self.claude / 'settings.json').is_symlink())
        self.assertEqual(self.settings()['permissions']['deny'], list(install.PERMISSIONS))
        if os.name != 'nt':
            self.assertEqual((dotfiles / 'settings.json').stat().st_mode & 0o777, 0o644)
        self.assertEqual(sorted(p.name for p in dotfiles.iterdir()), ['settings.json'], 'no sibling left')

    # --- refusals ---------------------------------------------------------------

    def test_refuses_before_touching_anything(self):
        cases = {
            'content at a destination': lambda: ((self.claude / 'skills' / SKILL).mkdir(parents=True),
                                                 (self.claude / 'skills' / SKILL / 'own').write_text('x')),
            'a file where a link dir goes': lambda: (self.claude.mkdir(), (self.claude / 'agents').write_text('x')),
            'a dangling link dir': lambda: (self.claude.mkdir(), os.symlink('/nonexistent', self.claude / 'hooks')),
            'a real CLAUDE.md': lambda: (self.claude.mkdir(), (self.claude / 'CLAUDE.md').write_text('mine')),
            'a real status line script': lambda: (self.claude.mkdir(), (self.claude / 'statusline.sh').write_text('mine')),
            'a file above a link dir': lambda: (self.home / '.local').write_text('x'),
            'a dangling link above a link dir': lambda: os.symlink('/nonexistent', self.home / '.local'),
        }
        for case, arrange in cases.items():
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                arrange()
                before = sorted(str(p) for p in self.home.rglob('*'))
                done = self.run_cli('install', '--skill', '--agent', '--workflow', '--bin', '--claude-md', '--statusline')
                self.assertEqual(done.returncode, 1, case)
                self.assertIn('move it aside first', done.stderr)
                self.assertEqual(sorted(str(p) for p in self.home.rglob('*')), before, 'nothing changed')

    # --- remove -----------------------------------------------------------------

    def test_remove_unlinks_whatever_the_link_points_to_but_never_content(self):
        self.ok('install', '--skill', '--agent', '--workflow', '--bin')
        os.remove(self.codex / 'skills' / SKILL)
        os.symlink('/somewhere/else', self.codex / 'skills' / SKILL)
        (self.claude / 'agents' / 'pvs-studio.md').unlink()
        (self.claude / 'agents' / 'pvs-studio.md').write_text('my own copy')
        out = self.ok('remove', '--skill', '--agent', '--workflow', '--bin')
        self.assertFalse((self.claude / 'skills' / SKILL).exists())
        self.assertFalse((self.home / '.local' / 'bin' / 'lsusbt').is_symlink())
        self.assertFalse((self.claude / 'workflows' / 'fix-issue.js').exists())
        self.assertFalse((self.codex / 'skills' / SKILL).is_symlink(), 'a foreign link is removed too')
        self.assertEqual((self.claude / 'agents' / 'pvs-studio.md').read_text(), 'my own copy')
        self.assertIn('left alone', out)
        self.assertFalse((self.codex / 'agents' / 'pvs-studio.toml').exists())
        self.assertFalse((self.claude / 'hooks' / 'simplify-gate').exists())
        self.assertNotIn('hooks', self.settings())
        (self.claude / 'settings.json').unlink()
        self.assertEqual(self.ok('remove', '--skill'), '', 'no settings file, nothing to say')
        self.assertFalse((self.claude / 'settings.json').exists())

    def test_remove_claude_md_only_when_it_links_into_this_checkout(self):
        self.ok('install', '--claude-md')
        (self.claude / 'CLAUDE.md').unlink()
        os.symlink('/elsewhere/CLAUDE.md', self.claude / 'CLAUDE.md')
        out = self.ok('remove', '--claude-md')
        self.assertTrue((self.claude / 'CLAUDE.md').is_symlink(), 'someone else\'s link stays')
        self.assertTrue((self.codex / 'AGENTS.md').is_symlink(), 'and the Codex link now resolves through it')
        self.assertEqual(out.count('left alone'), 2)
        (self.claude / 'CLAUDE.md').unlink()
        os.symlink(ROOT / 'CLAUDE.md', self.claude / 'CLAUDE.md')
        self.ok('remove', '--claude-md')
        self.assertFalse((self.claude / 'CLAUDE.md').is_symlink())
        self.assertFalse((self.codex / 'AGENTS.md').is_symlink(), 'the relative Codex link is judged before Claude\'s goes')

    def test_a_user_wide_install_writes_no_agentrc_dir(self):
        self.ok('install', '--skill', '--agent', '--workflow')
        self.assertNotIn('env', self.settings())
        self.assertFalse((self.claude / 'settings.local.json').exists())


AGENTS_MD = sorted(p.name for p in (ROOT / 'agents').glob('*.md'))
WORKFLOWS = sorted(p.name for p in (ROOT / 'workflows').glob('*.js'))


class WorkflowLineEndings(unittest.TestCase):
    """agentrc#528: a checkout that converts text to CRLF (core.autocrlf on Windows) still writes workflows with LF."""

    def git(self, *argv, cwd):
        subprocess.run(['git', *argv], cwd=cwd, env=git_env(), check=True, capture_output=True)

    def test_a_crlf_checkout_keeps_workflows_lf_and_only_them(self):
        with tempfile.TemporaryDirectory() as td:
            src, dst = Path(td) / 'src', Path(td) / 'dst'
            (src / 'workflows').mkdir(parents=True)
            shutil.copy(ROOT / '.gitattributes', src / '.gitattributes')
            (src / 'workflows' / 'w.js').write_bytes(b'export const meta = {}\nconst x = 1\n')
            (src / 'notes.txt').write_bytes(b'a\nb\n')
            self.git('init', '-q', cwd=src)
            self.git('add', '-A', cwd=src)
            self.git('commit', '-qm', 'x', cwd=src)
            self.git('-c', 'core.autocrlf=true', 'clone', '-q', str(src), str(dst), cwd=td)
            self.assertNotIn(b'\r', (dst / 'workflows' / 'w.js').read_bytes())
            self.assertIn(b'\r\n', (dst / 'notes.txt').read_bytes(), 'the control file was not converted: no case')


class ProjectInstallTest(unittest.TestCase):
    """install.py --project: the Claude entries in one work tree's .claude, nothing user-wide."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=ROOT.parent if os.name == 'nt' else None)
        top = Path(self.tmp.name)
        self.home, self.repo, self.wt = top / 'home', top / 'repo', top / 'wt'
        self.home.mkdir()
        self.repo.mkdir()
        # git here and in install.py reads no user or system config: a global ignore would hide what a test commits
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith('GIT_') and k != 'XDG_CONFIG_HOME'},
                    'HOME': str(self.home), 'USERPROFILE': str(self.home), 'GIT_CONFIG_GLOBAL': os.devnull,
                    'GIT_CONFIG_NOSYSTEM': '1'}
        self.git('init', '-q')
        own = self.repo / '.claude' / 'skills' / 'own-skill'
        own.mkdir(parents=True)
        (own / 'SKILL.md').write_text('the project\'s own skill')
        (self.repo / '.claude' / 'settings.json').write_text('{"model": "tracked"}')
        self.git('add', '-A')
        self.git('commit', '-qm', 'init')
        self.exclude = self.repo / '.git' / 'info' / 'exclude'
        self.exclude.parent.mkdir(exist_ok=True)
        self.exclude.write_text('# the user\'s own\n*.local-note\n')

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, cwd=None, input=None):
        done = subprocess.run(['git', '-c', 'core.fsmonitor=false', '-c', 'user.name=t', '-c', 'user.email=t@t',
                               '-c', 'core.autocrlf=false', *args], cwd=cwd or self.repo, capture_output=True, text=True,
                              env=self.env, input=input)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def run_cli(self, *argv):
        return subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True, text=True, env=self.env)

    def ok(self, *argv):
        done = self.run_cli(*argv)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def local(self, tree=None):
        return json.loads(((tree or self.repo) / '.claude' / 'settings.local.json').read_text(encoding='utf-8'))

    def block(self):
        lines = self.exclude.read_bytes().decode('utf-8', 'surrogateescape').split('\n')
        if install.BLOCK[0] not in lines:
            return None
        return lines[lines.index(install.BLOCK[0]) + 1:lines.index(install.BLOCK[1])]

    def status(self, tree=None):
        return self.git('status', '--short', '--untracked-files=all', cwd=tree)

    def snapshot(self):
        return sorted(str(p) for p in Path(self.tmp.name).rglob('*') if '.git' not in p.parts), self.exclude.read_bytes()

    def test_entries_link_into_the_work_tree_and_nothing_user_wide(self):
        out = self.ok('install', '--project', str(self.repo), '--skill', '--agent', '--workflow')
        claude = self.repo / '.claude'
        self.assertEqual(sorted(p.name for p in (claude / 'skills').iterdir()), sorted(SKILLS + ['own-skill']))
        self.assertTrue(os.path.samefile(claude / 'skills' / SKILL, ROOT / 'skills' / SKILL))
        self.assertEqual(sorted(p.name for p in (claude / 'agents').iterdir()), AGENTS_MD, 'the .md only: no Codex toml')
        self.assertEqual(sorted(p.name for p in (claude / 'workflows').iterdir()), WORKFLOWS)
        self.assertEqual(sorted(p.name for p in (claude / 'hooks').iterdir()), SKILL_HOOKS)
        self.assertEqual(os.listdir(self.home), [], 'no ~/.claude, ~/.codex or ~/.local')
        self.assertEqual((claude / 'settings.json').read_text(), '{"model": "tracked"}', 'the tracked settings untouched')
        data = self.local()
        self.assertEqual(data['env'], {'AGENTRC_DIR': ROOT.as_posix()})
        hooks = claude / 'hooks'
        self.assertEqual(TestCommands.of(data), {
            'PreToolUse': [guard_command(hooks / 'headless-chief' / g) for g in ('shadow_guard.py', 'chief_guard.py')],
            'UserPromptSubmit': [gate_command(hooks)],
            'Stop': [gate_command(hooks)]})
        self.assertFalse((claude / 'settings.local.json.before-agentrc').exists())
        self.assertEqual(self.status(), '', 'every link and settings.local.json excluded')
        block = self.block()
        self.assertIn(f'/.claude/skills/{SKILL}', block)
        self.assertIn('/.claude/settings.local.json', block)
        self.assertEqual(len(block), len(SKILLS) + len(AGENTS_MD) + len(WORKFLOWS) + len(SKILL_HOOKS) + 1)
        self.assertTrue(self.exclude.read_text().startswith('# the user\'s own\n*.local-note\n'))
        self.assertIn('updated', out)
        before = self.snapshot()
        self.assertEqual(self.ok('install', '--project', str(self.repo), '--skill', '--agent', '--workflow'), '',
                         'a rerun is silent')
        self.assertEqual(self.snapshot(), before)

    def test_remove_takes_out_links_hooks_env_and_the_block_but_nothing_else(self):
        claude = self.repo / '.claude'
        claude.joinpath('settings.local.json').write_text(json.dumps({'permissions': {'allow': ['Bash(ls)']}}))
        self.ok('install', '--project', str(self.repo), '--skill', '--workflow')
        self.ok('remove', '--project', str(self.repo), '--workflow')
        self.assertEqual(self.local()['env'], {'AGENTRC_DIR': ROOT.as_posix()}, 'the skills still need it')
        self.assertNotIn('/.claude/workflows/pr-babysit.js', self.block())
        self.assertEqual(self.status(), '')
        self.ok('remove', '--project', str(self.repo), '--skill')
        self.assertEqual(self.local(), {'permissions': {'allow': ['Bash(ls)']}}, 'only ours went')
        self.assertEqual(sorted(p.name for p in (claude / 'skills').iterdir()), ['own-skill'])
        self.assertEqual(self.block(), ['/.claude/settings.local.json'], 'the file stays, so does its entry')
        (claude / 'settings.local.json').unlink()
        self.ok('install', '--project', str(self.repo), '--agent')
        self.ok('remove', '--project', str(self.repo), '--agent')
        self.assertFalse((claude / 'settings.local.json').exists(), 'a local file with nothing left goes')
        self.assertEqual(self.exclude.read_text(), '# the user\'s own\n*.local-note\n', 'block gone, the rest kept')
        self.assertEqual(self.status(), '')

    def test_the_exclude_block_is_shared_by_worktrees(self):
        self.git('worktree', 'add', '-q', str(self.wt))
        self.ok('install', '--project', str(self.repo), '--workflow')
        self.ok('install', '--project', str(self.wt), '--workflow')
        self.assertEqual(self.local(self.wt)['env'], {'AGENTRC_DIR': ROOT.as_posix()})
        self.assertFalse((self.wt / '.git' / 'info').exists(), 'a linked worktree uses the common exclude file')
        self.ok('remove', '--project', str(self.repo), '--workflow')
        self.assertEqual(self.status(self.wt), '', 'the worktree still has them: their entries stay')
        self.assertEqual(self.status(), '')
        self.ok('remove', '--project', str(self.wt), '--workflow')
        self.assertIsNone(self.block())

    def test_claude_md_is_the_projects_claude_local_md(self):
        local = self.repo / 'CLAUDE.local.md'
        self.ok('install', '--project', str(self.repo), '--claude-md')
        self.assertTrue(os.path.samefile(local, ROOT / 'instructions' / 'user.md'))
        self.assertIn('/CLAUDE.local.md', self.block())
        self.assertEqual(self.status(), '')
        self.assertEqual(os.listdir(self.home), [], 'no ~/.claude/CLAUDE.md or ~/.codex/AGENTS.md')
        self.ok('remove', '--project', str(self.repo), '--claude-md')
        self.assertFalse(local.is_symlink() or local.exists())
        self.assertIsNone(self.block())
        local.write_text('the user\'s own')
        done = self.run_cli('install', '--project', str(self.repo), '--claude-md')
        self.assertEqual(done.returncode, 1)
        self.assertIn('real file', done.stderr)
        self.assertIn('skipped', self.ok('install', '--project', str(self.repo), '--claude-md', '--skip-clashes'))
        self.assertIn('left alone', self.ok('remove', '--project', str(self.repo), '--claude-md'))
        self.assertEqual(local.read_text(), 'the user\'s own')

    def test_claude_md_brings_the_attribution_guard_into_the_project(self):
        guard = self.repo / '.claude' / 'hooks' / install.RULE_HOOK
        command = guard_command(guard / 'attribution_guard.py')
        self.ok('install', '--project', str(self.repo), '--claude-md')
        self.assertTrue(os.path.samefile(guard, ROOT / 'hooks' / install.RULE_HOOK))
        self.assertEqual(TestCommands.of(self.local())['PreToolUse'], [command])
        self.assertIn(f'/.claude/hooks/{install.RULE_HOOK}', self.block())
        self.assertEqual(self.status(), '')
        self.ok('remove', '--project', str(self.repo), '--claude-md')
        self.assertFalse(guard.is_symlink())
        self.assertFalse((self.repo / '.claude' / 'settings.local.json').exists())
        self.ok('install', '--project', str(self.repo), '--claude-md')
        (self.repo / 'CLAUDE.local.md').unlink()
        (self.repo / 'CLAUDE.local.md').write_text('the user\'s own')
        out = self.ok('install', '--project', str(self.repo), '--claude-md', '--workflow', '--skip-clashes')
        self.assertIn(f'{guard} belongs to the skipped CLAUDE.local.md, skipped', out)
        self.assertFalse(guard.is_symlink(), 'as a skipped skill\'s hook, the guard of a rule the project does not take goes')
        self.assertNotIn('hooks', self.local())

    def test_claude_md_keeps_agentrc_dir_while_it_stays(self):
        self.ok('install', '--project', str(self.repo), '--claude-md', '--workflow')
        self.ok('remove', '--project', str(self.repo), '--workflow')
        self.assertEqual(self.local()['env'], {'AGENTRC_DIR': ROOT.as_posix()}, 'CLAUDE.local.md is still ours')
        self.ok('remove', '--project', str(self.repo), '--claude-md')
        self.assertFalse((self.repo / '.claude' / 'settings.local.json').exists())
        self.assertIsNone(self.block())

    def test_claude_md_alone_refuses_a_claude_dir_it_cannot_write_into(self):
        shutil.rmtree(self.repo / '.claude')
        (self.repo / '.claude').write_text('not a directory')
        before = self.snapshot()
        done = self.run_cli('install', '--project', str(self.repo), '--claude-md')
        self.assertEqual(done.returncode, 1)
        self.assertIn('is not a directory', done.stderr)
        self.assertEqual(self.snapshot(), before, 'no CLAUDE.local.md left behind')

    def test_a_settings_local_file_already_ignored_gets_no_entry(self):
        (self.repo / '.gitignore').write_text('.claude/settings.local.json\n')
        self.git('add', '.gitignore')
        self.git('commit', '-qm', 'ignore')
        self.ok('install', '--project', str(self.repo), '--workflow')
        self.assertNotIn('/.claude/settings.local.json', self.block())
        self.assertEqual(self.status(), '')

    def test_a_clash_refuses_before_any_change_unless_skipped(self):
        def tracked_skill():
            (self.repo / '.claude' / 'skills' / SKILL).mkdir()
            (self.repo / '.claude' / 'skills' / SKILL / 'SKILL.md').write_text('project copy')
            self.git('add', '-A')
            self.git('commit', '-qm', 'clash')

        def tracked_link():
            os.symlink('elsewhere', self.repo / '.claude' / 'skills' / SKILL)
            self.git('add', '-A')
            self.git('commit', '-qm', 'clash')

        def untracked_workflow():
            (self.repo / '.claude' / 'workflows').mkdir()
            (self.repo / '.claude' / 'workflows' / 'pr-babysit.js').write_text('local copy')

        def bytecode_only():
            cache = self.repo / '.claude' / 'skills' / SKILL / 'scripts' / '__pycache__'
            cache.mkdir(parents=True)
            (cache / 'x.cpython-312.pyc').write_bytes(b'')

        def empty_directories_only():
            (self.repo / '.claude' / 'skills' / SKILL / 'scripts' / '__pycache__').mkdir(parents=True)

        cases = {'a tracked skill': (tracked_skill, 'is tracked'), 'a tracked symlink': (tracked_link, 'is tracked'),
                 'an untracked real file': (untracked_workflow, 'real file'),
                 'a leftover bytecode cache': (bytecode_only, 'bytecode caches'),
                 'empty directories only': (empty_directories_only, 'real file or directory')}
        for case, (arrange, why) in cases.items():
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                arrange()
                before, untracked = self.snapshot(), self.status()
                done = self.run_cli('install', '--project', str(self.repo), '--skill', '--agent', '--workflow')
                self.assertEqual(done.returncode, 1, case)
                self.assertIn(why, done.stderr)
                self.assertIn('--skip-clashes', done.stderr)
                self.assertEqual(self.snapshot(), before, 'nothing changed')
                out = self.ok('install', '--project', str(self.repo), '--skill', '--agent', '--workflow', '--skip-clashes')
                self.assertIn('skipped', out)
                clash = self.repo / '.claude' / ('workflows/pr-babysit.js' if case == 'an untracked real file' else f'skills/{SKILL}')
                self.assertFalse(install.ours(clash), 'not linked over')
                self.assertEqual(self.status(), untracked, 'only what the project had shows')
                self.assertNotIn('/' + clash.relative_to(self.repo).as_posix(), self.block())
                self.assertIn('left alone', self.ok('remove', '--project', str(self.repo), '--skill', '--workflow',
                                                    '--agent'))
                self.assertTrue(clash.is_symlink() or clash.exists(), 'the project\'s own stays')

    def test_a_skipped_skill_takes_its_hook_with_it(self):
        own = self.repo / '.claude' / 'skills' / 'headless-chief'
        own.mkdir(parents=True)
        (own / 'SKILL.md').write_text('the project\'s own headless-chief')
        self.git('add', '-A')
        self.git('commit', '-qm', 'own skill')
        out = self.ok('install', '--project', str(self.repo), '--skill', '--skip-clashes')
        self.assertIn('belongs to the skipped skill headless-chief', out)
        self.assertFalse((self.repo / '.claude' / 'hooks' / 'headless-chief').exists())
        self.assertNotIn('PreToolUse', TestCommands.of(self.local()), 'its guards are not registered')
        self.assertIn('Stop', TestCommands.of(self.local()), 'another skill\'s hook still is')

    def test_a_skill_the_project_takes_over_later_loses_agentrcs_hook(self):
        self.ok('install', '--project', str(self.repo), '--skill')
        skill = self.repo / '.claude' / 'skills' / 'headless-chief'
        skill.unlink()
        skill.mkdir()
        (skill / 'SKILL.md').write_text('the project\'s own headless-chief')
        self.ok('install', '--project', str(self.repo), '--skill', '--skip-clashes')
        self.assertFalse((self.repo / '.claude' / 'hooks' / 'headless-chief').is_symlink(), 'the earlier link went')
        self.assertNotIn('PreToolUse', TestCommands.of(self.local()), 'and its registration')
        self.assertNotIn('/.claude/hooks/headless-chief', self.block())

    def test_a_skipped_skills_hook_of_the_projects_own_keeps_its_registration(self):
        skill = self.repo / '.claude' / 'skills' / 'headless-chief'
        skill.mkdir(parents=True)
        (skill / 'SKILL.md').write_text('the project\'s own headless-chief')
        self.git('add', '-A')
        self.git('commit', '-qm', 'own skill')
        own_hook = Path(self.tmp.name) / 'own-hook'
        own_hook.mkdir()
        hook = self.repo / '.claude' / 'hooks' / 'headless-chief'
        hook.parent.mkdir()
        os.symlink(own_hook, hook, target_is_directory=True)
        command = shlex.quote((hook / 'project_guard.py').as_posix())
        (self.repo / '.claude' / 'settings.local.json').write_text(json.dumps(
            {'hooks': {'PreToolUse': [{'matcher': 'Bash', 'hooks': [{'type': 'command', 'command': command}]}]}}))
        self.ok('install', '--project', str(self.repo), '--skill', '--skip-clashes')
        self.assertTrue(os.path.samefile(hook, own_hook), 'the project\'s hook link untouched')
        self.assertIn(command, TestCommands.of(self.local())['PreToolUse'], 'and its registration')

    def test_an_install_that_skips_every_entry_writes_nothing(self):
        for case in ('no settings yet', 'settings from an earlier install'):
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                local = self.repo / 'CLAUDE.local.md'
                if case == 'settings from an earlier install':
                    self.ok('install', '--project', str(self.repo), '--claude-md')
                    local.unlink()
                local.write_text('the user\'s own')
                settings = self.repo / '.claude' / 'settings.local.json'
                before = self.snapshot(), settings.read_bytes() if settings.exists() else None
                self.assertIn('skipped', self.ok('install', '--project', str(self.repo), '--claude-md', '--skip-clashes'))
                self.assertEqual((self.snapshot(), settings.read_bytes() if settings.exists() else None), before,
                                 'no settings.local.json or exclude change')

    @unittest.skipIf(os.name == 'nt' or os.geteuid() == 0, 'needs a directory the user cannot write into')
    def test_an_exclude_file_in_a_read_only_info_directory_is_rewritten_in_place(self):
        info = self.exclude.parent
        info.chmod(0o555)
        try:
            self.ok('install', '--project', str(self.repo), '--workflow')
        finally:
            info.chmod(0o755)
        self.assertIn('/.claude/workflows/pr-babysit.js', self.block())
        self.assertEqual(self.status(), '')

    def test_a_malformed_block_refuses_before_any_change(self):
        start, end = install.BLOCK
        cases = {'a start without an end': [start, '/x'], 'an end without a start': ['/x', end],
                 'a repeated start': [start, start, '/x', end], 'an end before its start': [end, '/x', start],
                 'two blocks': [start, '/x', end, start, '/y', end]}
        for case, block in cases.items():
            with self.subTest(case):
                self.exclude.write_text('# the user\'s own\n' + ''.join(f'{line}\n' for line in block) + '*.after\n')
                before = self.snapshot()
                for action in ('install', 'remove'):
                    done = self.run_cli(action, '--project', str(self.repo), '--workflow')
                    self.assertEqual(done.returncode, 1, action)
                    self.assertIn(os.path.join('info', 'exclude'), done.stderr)
                self.assertEqual(self.snapshot(), before, 'no link made, no line lost')

    def test_the_exclude_file_is_read_as_git_numbers_its_lines(self):
        start, end = install.BLOCK
        rule = b'.claude/settings.local.json\n'  # the user's, after our block
        cases = {'characters str.splitlines also splits on': b'# own\nv\x0bt\x0cf\n',  # 2 lines more would make it ours
                 'bytes that are not UTF-8': b'# caf\xe9\n'}
        for case, own in cases.items():
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                self.exclude.write_bytes(own + f'{start}\n/.claude/workflows/pr-babysit.js\n{end}\n'.encode() + rule)
                self.ok('install', '--project', str(self.repo), '--workflow')
                data = self.exclude.read_bytes()
                self.assertTrue(data.startswith(own) and rule[:-1] in data.split(b'\n'),
                                'the user\'s lines kept byte for byte')
                self.assertNotIn('/.claude/settings.local.json', self.block(), 'the user\'s rule already ignores it')
                self.assertEqual(self.status(), '')

    def test_an_entry_goes_once_no_work_tree_has_our_link_there(self):
        self.ok('install', '--project', str(self.repo), '--workflow')
        workflow = self.repo / '.claude' / 'workflows' / 'pr-babysit.js'
        workflow.unlink()
        os.symlink(Path(self.tmp.name) / 'own.js', workflow)  # the project's own link now
        self.ok('install', '--project', str(self.repo), '--skill')
        self.assertNotIn('/.claude/workflows/pr-babysit.js', self.block())
        self.assertIn('.claude/workflows/pr-babysit.js', self.status(), 'the project\'s own link shows')

    def test_a_project_install_changes_nothing_outside_the_work_tree_and_its_git_dir(self):
        other = Path(self.tmp.name) / 'other'
        other.mkdir()
        self.git('init', '-q', cwd=other)
        (other / 'file').write_text('x')

        def outside():
            return {str(p): p.read_bytes() if p.is_file() else None for p in Path(self.tmp.name).rglob('*')
                    if not p.is_relative_to(self.repo)}

        before = outside()
        self.ok('install', '--project', str(self.repo), '--skill', '--agent', '--workflow', '--claude-md')
        self.assertEqual(outside(), before)
        self.ok('remove', '--project', str(self.repo), '--skill', '--agent', '--workflow', '--claude-md')
        self.assertEqual(outside(), before)
        self.assertEqual(os.listdir(self.home), [])

    @unittest.skipUnless(os.name == 'nt', 'a junction is Windows\' own link')
    def test_a_junction_on_the_way_refuses_before_any_change(self):
        elsewhere = Path(self.tmp.name) / 'elsewhere'
        elsewhere.mkdir()
        subprocess.run(['cmd', '/c', 'mklink', '/J', str(self.repo / '.claude' / 'workflows'), str(elsewhere)],
                       check=True, capture_output=True)
        done = self.run_cli('install', '--project', str(self.repo), '--workflow')
        self.assertEqual(done.returncode, 1)
        self.assertIn('symlink or junction', done.stderr)
        self.assertEqual(os.listdir(elsewhere), [])

    def test_a_tracked_settings_local_file_is_found_in_any_case_where_git_ignores_case(self):
        if self.git('config', '--bool', '--default', 'false', 'core.ignorecase').strip() != 'true':
            self.skipTest('git matches names case-sensitively here')
        blob = subprocess.run(['git', 'hash-object', '-w', '--stdin'], cwd=self.repo, input='{"model": "team"}',
                              capture_output=True, text=True, check=True, env=self.env).stdout.strip()
        self.git('update-index', '--add', '--cacheinfo', f'100644,{blob},.CLAUDE/settings.local.json')  # tracked in other case
        (self.repo / '.claude' / 'settings.local.json').write_text('{"model": "team"}')
        done = self.run_cli('install', '--project', str(self.repo), '--workflow')
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn('tracked or a link', done.stderr)

    def test_each_run_in_one_process_reads_core_ignorecase_afresh(self):
        blob = self.git('hash-object', '-w', '--stdin', input='{"model": "team"}').strip()
        self.git('update-index', '--add', '--cacheinfo', f'100644,{blob},.CLAUDE/settings.local.json')
        err = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(io.StringIO()):
            self.git('config', 'core.ignorecase', 'false')
            install.main(['install', '--project', str(self.repo), '--workflow'])  # another name to git
            self.git('config', 'core.ignorecase', 'true')
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                install.main(['install', '--project', str(self.repo), '--workflow'])
        self.assertIn('tracked or a link', err.getvalue())

    def test_a_tracked_or_linked_settings_local_file_refuses_before_any_change(self):
        def tracked(local, _):
            local.write_text('{"model": "team"}')
            self.git('add', '-A')
            self.git('commit', '-qm', 'tracked local settings')

        for case, arrange in {'tracked': tracked, 'a link': lambda local, elsewhere: os.symlink(elsewhere, local)}.items():
            with self.subTest(case):
                self.tearDown()
                self.setUp()
                local = self.repo / '.claude' / 'settings.local.json'
                elsewhere = Path(self.tmp.name) / 'settings.json'
                elsewhere.write_text('{}')
                arrange(local, elsewhere)
                before = self.snapshot()
                for action in ('install', 'remove'):
                    done = self.run_cli(action, '--project', str(self.repo), '--workflow')
                    self.assertEqual(done.returncode, 1, action)
                    self.assertIn('tracked or a link', done.stderr)
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(elsewhere.read_text(), '{}', 'the file a link names is untouched')

    def test_a_symlinked_directory_on_the_way_refuses_before_any_change(self):
        elsewhere = Path(self.tmp.name) / 'elsewhere'
        elsewhere.mkdir()
        shutil.rmtree(self.repo / '.claude')
        os.symlink(elsewhere, self.repo / '.claude', target_is_directory=True)
        for action in ('install', 'remove'):
            done = self.run_cli(action, '--project', str(self.repo), '--workflow')
            self.assertEqual(done.returncode, 1, action)
            self.assertIn('is a symlink', done.stderr)
        self.assertEqual(os.listdir(elsewhere), [], 'nothing written where the link points')

    def test_pruning_leaves_a_tracked_link_alone(self):
        workflows = self.repo / '.claude' / 'workflows'
        workflows.mkdir()
        os.symlink(ROOT / 'workflows' / 'gone.js', workflows / 'gone.js')
        self.git('add', '-A')
        self.git('commit', '-qm', 'a tracked link into agentrc')
        out = self.ok('install', '--project', str(self.repo), '--workflow')
        self.assertIn('is tracked by the repository, left alone', out)
        self.assertTrue((workflows / 'gone.js').is_symlink())
        self.assertEqual(self.status(), '')

    def test_a_clashing_hook_is_skipped_with_its_registration(self):
        hook = self.repo / '.claude' / 'hooks' / 'headless-chief'
        hook.mkdir(parents=True)
        (hook / 'mine.py').write_text('')
        self.git('add', '-A')
        self.git('commit', '-qm', 'own hook')
        self.ok('install', '--project', str(self.repo), '--skill', '--skip-clashes')
        self.assertEqual(sorted(TestCommands.of(self.local())), ['Stop', 'UserPromptSubmit'],
                         'no PreToolUse guard')

    def test_a_dead_link_of_ours_is_pruned_with_its_entry(self):
        self.ok('install', '--project', str(self.repo), '--workflow')
        gone = self.repo / '.claude' / 'workflows' / 'gone.js'
        os.symlink(ROOT / 'workflows' / 'gone.js', gone)   # a workflow since removed from agentrc
        lines = self.exclude.read_text().splitlines()
        lines.insert(lines.index(install.BLOCK[1]), '/.claude/workflows/gone.js')
        self.exclude.write_text(''.join(f'{line}\n' for line in lines))
        self.ok('install', '--project', str(self.repo), '--workflow')
        self.assertFalse(gone.is_symlink())
        self.assertNotIn('/.claude/workflows/gone.js', self.block())
        self.assertEqual(self.status(), '')

    def test_another_agentrc_dir_refuses(self):
        claude = self.repo / '.claude'
        claude.joinpath('settings.local.json').write_text(json.dumps({'env': {'AGENTRC_DIR': '/other/agentrc'}}))
        done = self.run_cli('install', '--project', str(self.repo), '--workflow')
        self.assertEqual(done.returncode, 1)
        self.assertIn('another checkout', done.stderr)
        self.assertFalse((claude / 'workflows').exists())
        claude.joinpath('settings.local.json').write_text('{"env": []}')
        self.assertIn('fix it first', self.run_cli('install', '--project', str(self.repo), '--workflow').stderr)

    def test_user_wide_flags_and_a_directory_that_is_no_top_level_are_refused(self):
        for flag in ('--bin', '--statusline', '--permissions'):
            done = self.run_cli('install', '--project', str(self.repo), '--skill', flag)
            self.assertEqual(done.returncode, 2, flag)
            self.assertIn('user-wide', done.stderr)
        self.assertEqual(self.run_cli('install', '--skill', '--skip-clashes').returncode, 2)
        done = self.run_cli('install', '--project', str(self.repo / '.claude'), '--skill')
        self.assertEqual(done.returncode, 1)
        self.assertIn('not a work tree top level', done.stderr)
        plain = Path(self.tmp.name) / 'plain'
        plain.mkdir()
        self.assertEqual(self.run_cli('install', '--project', str(plain), '--skill').returncode, 1)
        self.assertEqual(self.run_cli('install', '--project', str(plain / 'missing'), '--skill').returncode, 1)
        self.assertEqual(os.listdir(self.home), [])
        self.assertFalse((self.repo / '.claude' / 'agents').exists())

    def test_a_project_hook_runs_from_its_settings_command(self):
        self.ok('install', '--project', str(self.repo), '--skill')
        entry = self.local()['hooks']['PreToolUse'][0]['hooks'][0]
        if os.name == 'nt':  # exec form: Claude Code spawns it with no shell
            self.assertEqual(entry['args'],
                             [(self.repo / '.claude' / 'hooks' / 'headless-chief' / 'shadow_guard.py').as_posix()])
            argv = [entry['command'], *entry['args']]
        else:
            argv = ['/bin/sh', '-c', entry['command']]
        payload = json.dumps({'tool_name': 'Workflow', 'cwd': str(self.repo)})
        done = subprocess.run(argv, input=payload, capture_output=True, text=True,
                              env={**self.env, 'CLAUDE_PROJECT_DIR': str(self.repo)})
        self.assertEqual(done.returncode, 0, done.stderr)


class TestCommands:
    @staticmethod
    def of(data):
        return {e: [entry_command(h) for g in gs for h in g['hooks']] for e, gs in data.get('hooks', {}).items()}


if __name__ == '__main__':
    unittest.main()
