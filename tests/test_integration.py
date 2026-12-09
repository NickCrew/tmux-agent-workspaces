"""Private-server proof for standalone, companion, and custom tool modes."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import pty
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / 'scripts/workspace-map'
spec = importlib.util.spec_from_file_location('workspace_map_integration', ROOT / 'scripts/workspace_map.py')
wm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wm)


@unittest.skipUnless(shutil.which('tmux') and shutil.which('git'), 'tmux and git required')
class WorkspaceIntegration(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / 'tmp'
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='aw-', dir=str(scratch))
        self.root = Path(self.temp.name)
        self.socket = str(self.root / 's')
        self.repo = self.root / 'repo with space'
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.name', 'Workspace Test')
        self.git('config', 'user.email', 'workspace@example.invalid')
        (self.repo / 'tracked').write_text('baseline\n')
        self.git('add', 'tracked')
        self.git('commit', '-qm', 'baseline')
        self.env = dict(os.environ, TMUX=self.socket + ',0,0', TERM='xterm-256color', AGENT_RESUME_STATE_DIR=str(self.root / 'resume'))
        subprocess.run(['tmux', '-S', self.socket, '-f', '/dev/null', 'new-session', '-d', '-s', 'work', '-n', 'shell', '-c', str(self.repo), '/bin/sh'], check=True)
        self.addCleanup(self.cleanup)
        self.pane = self.tmux('display-message', '-p', '-t', '=work:shell', '#{pane_id}')

    def cleanup(self):
        subprocess.run(['tmux', '-S', self.socket, 'kill-server'], capture_output=True)
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.repo), *args], text=True).strip()

    def tmux(self, *args):
        return subprocess.check_output(['tmux', '-S', self.socket, *args], text=True).strip()

    def report(self, *args):
        return json.loads(subprocess.check_output([str(CLI), 'list', '--json', *args], env=self.env, text=True))

    def test_standalone_and_dirty_checkout(self):
        report = self.report('--no-agent-status')
        row = report['panes'][0]
        self.assertEqual(row['git']['root'], str(self.repo))
        self.assertEqual(row['git']['branch'], 'main')
        self.assertFalse(row['git']['dirty'])
        self.assertIsNone(row['task'])
        self.assertIsNone(row['provider'])
        (self.repo / 'tracked').write_text('changed\n')
        self.assertTrue(self.report()['panes'][0]['git']['dirty'])

    def test_companion_metadata_and_separate_worktree_identity(self):
        self.tmux('split-window', '-d', '-t', self.pane, '-c', str(self.repo), '/bin/sh')
        panes = self.tmux('list-panes', '-t', '=work', '-F', '#{pane_id}').splitlines()
        for pane in panes:
            self.tmux('set-option', '-p', '-t', pane, '@agent_kind', 'codex')
        self.tmux('set-option', '-p', '-t', panes[0], '@agent_pane_alert', 'blocked')
        report = self.report()
        self.assertTrue(all(r['shared_checkout'] for r in report['panes']))
        self.assertEqual(report['panes'][0]['attention'], 'blocked')
        self.assertFalse(any(r['shared_checkout'] for r in self.report('--no-agent-status')['panes']))
        worktree = self.root / 'other'
        self.git('worktree', 'add', '-qb', 'other', str(worktree))
        self.tmux('new-window', '-d', '-t', '=work', '-n', 'other', '-c', str(worktree), '/bin/sh')
        other = self.tmux('display-message', '-p', '-t', '=work:other', '#{pane_id}')
        self.tmux('set-option', '-p', '-t', other, '@agent_kind', 'codex')
        other_row = next(r for r in self.report()['panes'] if r['pane_id'] == other)
        self.assertFalse(other_row['shared_checkout'])
        self.assertEqual(other_row['git']['root'], str(worktree))

    def test_custom_script_and_failure_without_companion(self):
        command = json.dumps([sys.executable, str(ROOT / 'examples/custom-provider.py')])
        report = self.report('--no-agent-status', '--provider-command', command)
        self.assertEqual(report['panes'][0]['provider'], 'my-tool')
        self.assertEqual(report['panes'][0]['task'], 'Example task')
        self.tmux('set-option', '-g', '@agent-workspaces-providers', '[ ["/no/such/provider"] ]')
        degraded = self.report()
        self.assertEqual(len(degraded['panes']), 1)
        self.assertIsNone(degraded['panes'][0]['task'])
        self.assertTrue(degraded['warnings'])

    def test_registry_labels_refresh_and_explicit_tasks_win_on_real_panes(self):
        state = Path(self.env['AGENT_RESUME_STATE_DIR']);state.mkdir()
        path = state / 'sessions.sqlite3'
        with sqlite3.connect(str(path)) as db:
            db.execute('CREATE TABLE sessions (provider TEXT, id TEXT, label TEXT, archived INTEGER)')
            db.execute('INSERT INTO sessions VALUES (?, ?, ?, ?)', ('codex', 'abc', 'Stored task', 0))
        self.tmux('set-option', '-p', '-t', self.pane, '@agent_kind', 'codex')
        self.tmux('set-option', '-p', '-t', self.pane, '@agent_session_id', 'ABC')
        self.assertEqual('Stored task', self.report()['panes'][0]['task'])
        with sqlite3.connect(str(path)) as db:
            db.execute('UPDATE sessions SET label=?, archived=1', ('Renamed task',))
        # Archive affects retained-conversation lists, not labels on live panes.
        self.assertEqual('Renamed task', self.report()['panes'][0]['task'])
        self.tmux('set-option', '-p', '-t', self.pane, '@agent_task', 'Explicit task')
        self.assertEqual('Explicit task', self.report()['panes'][0]['task'])
        command = json.dumps([sys.executable, str(ROOT / 'examples/custom-provider.py')])
        self.assertEqual('Example task', self.report('--provider-command', command)['panes'][0]['task'])
        self.assertIsNone(self.report('--no-agent-status')['panes'][0]['task'])
        self.tmux('set-option', '-pu', '-t', self.pane, '@agent_task')
        with sqlite3.connect(str(path)) as db: db.execute('DELETE FROM sessions')
        self.assertIsNone(self.report()['panes'][0]['task'])
        self.assertFalse(self.report()['panes'][0]['git']['dirty'])

    def test_unborn_repository_has_branch_without_head(self):
        new = self.root / 'unborn'
        subprocess.run(['git', 'init', '-q', '-b', 'new', str(new)], check=True)
        observation = wm.git_observation(str(new))
        self.assertEqual(observation['branch'], 'new')
        self.assertIsNone(observation['head'])

    def test_plugin_loads_without_claiming_keys_or_formats(self):
        self.tmux('bind-key', 'A', 'display-message', 'user-key')
        before = self.tmux('show-option', '-gv', 'window-status-format')
        for _ in range(2): subprocess.run([str(ROOT / 'agent-workspaces.tmux')], env=self.env, check=True)
        self.assertIn('user-key', self.tmux('list-keys', '-T', 'prefix', 'A'))
        self.assertEqual(self.tmux('show-option', '-gv', 'window-status-format'), before)
        self.tmux('set-option', '-g', '@agent-workspaces-key', 'A')
        subprocess.run([str(ROOT / 'agent-workspaces.tmux')], env=self.env, check=True)
        binding = self.tmux('list-keys', '-T', 'prefix', 'A')
        self.assertIn('workspace-map popup', binding)
        self.assertIn('#{q:client_name}', binding)

    @unittest.skipUnless(shutil.which('fzf'), 'optional fzf required')
    def test_picker_jumps_only_selected_client_and_cancel_changes_nothing(self):
        self.tmux('new-window', '-d', '-t', '=work', '-n', 'target', '/bin/sh')
        self.tmux('new-session', '-d', '-s', 'other', '/bin/sh')
        master, slave = pty.openpty()
        env = dict(self.env)
        env.pop('TMUX', None)
        client = subprocess.Popen(['tmux', '-S', self.socket, 'attach', '-t', '=other'], stdin=slave, stdout=slave, stderr=slave, env=env)
        try:
            deadline = time.monotonic() + 5
            while not self.tmux('list-clients', '-F', '#{client_name}') and time.monotonic() < deadline: time.sleep(.05)
            name = self.tmux('list-clients', '-F', '#{client_name}')
            self.assertTrue(name)
            run = subprocess.run
            wanted = 'work:target'
            def filtered(argv, **kwargs):
                if argv[0] == shutil.which('fzf'): argv = [argv[0], '--exact', '--filter=' + wanted] + argv[1:]
                return run(argv, **kwargs)
            with patch.dict(os.environ, self.env), patch.object(wm.subprocess, 'run', side_effect=filtered):
                wm.pick(wm.collect(), name)
                self.assertEqual(self.tmux('list-clients', '-F', '#{session_name}'), 'work')
                before = self.tmux('list-panes', '-a', '-F', '#{pane_id}:#{pane_active}')
                wanted = 'no-such-match'
                self.assertEqual(wm.pick(wm.collect(), name), 'Picker closed')
                self.assertEqual(self.tmux('list-panes', '-a', '-F', '#{pane_id}:#{pane_active}'), before)
        finally:
            client.terminate(); client.wait(timeout=5)
            os.close(master); os.close(slave)


if __name__ == '__main__': unittest.main()
