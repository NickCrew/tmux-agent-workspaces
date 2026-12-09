"""Closure uses real disposable Git worktrees, processes, and private tmux servers."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import select
import unittest
from unittest.mock import patch

import test_workspace_creation as creation

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import workspace_close as close


class ClosureContracts(unittest.TestCase):
    def test_closure_surface_is_available(self):
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/workspace_map.py'), '--help'],
                                capture_output=True, text=True)
        self.assertIn('--closer-command', result.stdout)
        self.assertIn('--mode', result.stdout)

    def test_commands_cannot_come_from_response_or_relative_paths(self):
        with patch.object(close.wm, 'option', return_value=''):
            with self.assertRaisesRegex(close.wm.MapError, 'configure'):
                close.command()
        for raw in ['["relative"]', '"shell command"', '["/not/an/executable"]']:
            with self.subTest(raw=raw), self.assertRaises(close.wm.MapError):
                close.command(raw)
        self.assertEqual([sys.executable, 'literal $(false) #{session_name}'],
                         close.command(json.dumps([sys.executable, 'literal $(false) #{session_name}'])))

    def test_digest_binds_mode_process_identities_tool_and_plan(self):
        plan = {'schema': close.PREVIEW, 'closer': [sys.executable],
                'request': {'mode': 'session', 'processes': [{'pid': 1, 'started': 'time'}]},
                'plan': {'steps': ['close'], 'data': None}}
        digest = close.wm.creation_digest(plan)
        for key in ['closer', 'request', 'plan']:
            other = copy.deepcopy(plan); other[key] = {'changed': True}
            self.assertNotEqual(digest, close.wm.creation_digest(other))

    def test_parser_rejects_unscoped_and_incomplete_mutations(self):
        for args in [('close', '--pane', '%1'), ('close', '--pane', '%1', '--mode', 'session', '--apply'),
                     ('list', '--mode', 'remove'), ('close', '--pane', '%1', '--mode', 'session', '--branch', 'x')]:
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/workspace_map.py'), *args], capture_output=True)
            self.assertEqual(2, result.returncode, args)


@unittest.skipUnless(all(shutil.which(t) for t in ('git', 'tmux')), 'Git and tmux required')
class NativeClosure(unittest.TestCase):
    # Reuse only the fixture/helpers, not the creation test cases.
    git = creation.NativeCreation.git
    tx = creation.NativeCreation.tx
    cli = creation.NativeCreation.cli
    attach = creation.NativeCreation.attach

    def setUp(self):
        creation.NativeCreation.setUp(self)
        self.git('update-ref', 'refs/remotes/origin/main', self.git('rev-parse', 'HEAD'))
        self.git('worktree', 'add', '-qb', 'feature/closing', str(self.destination))
        self.ids = self.tx('new-session', '-d', '-P', '-F', '#{session_id}|#{window_id}|#{pane_id}',
                           '-s', 'closing', '-c', str(self.destination).replace('#', '##'), '/bin/sh').split('|')
        self.tx('set-option', '-g', '@agent-workspaces-closer-command',
                json.dumps([sys.executable, str(ROOT / 'examples/close-worktree-tmux.py')]))

    def close_cli(self, mode='session', *extra):
        return self.cli('close', '--pane', self.ids[2], '--mode', mode, '--json', *extra)

    def preview(self, mode='session'):
        result = self.close_cli(mode, '--session', 'closing')
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_preview_cancel_digest_and_session_only_preserve_checkout_and_branch(self):
        (self.destination / 'uncommitted.txt').write_text('keep me')
        before = self.tx('list-panes', '-a', '-F', '#{pane_id}|#{pane_pid}')
        plan = self.preview()
        self.assertEqual([], plan['request']['observation']['blockers'])
        self.assertEqual(before, self.tx('list-panes', '-a', '-F', '#{pane_id}|#{pane_pid}'))
        wrong = self.close_cli('session', '--apply', '--expect-plan', '0' * 64)
        self.assertNotEqual(0, wrong.returncode)
        result = self.close_cli('session', '--apply', '--expect-plan', plan['digest'])
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertEqual('keep me', (self.destination / 'uncommitted.txt').read_text())
        self.assertEqual('feature/closing', self.git('-C', str(self.destination), 'branch', '--show-current'))
        self.assertNotIn(self.ids[2], self.tx('list-panes', '-a', '-F', '#{pane_id}').splitlines())

    def test_remove_clean_linked_worktree_preserves_branch_and_other_panes(self):
        plan = self.preview('remove')
        self.assertEqual([], plan['request']['observation']['blockers'])
        original = self.tx('list-panes', '-t', '=work', '-F', '#{pane_id}|#{pane_pid}')
        result = self.close_cli('remove', '--apply', '--expect-plan', plan['digest'])
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertFalse(self.destination.exists())
        self.assertEqual(original, self.tx('list-panes', '-t', '=work', '-F', '#{pane_id}|#{pane_pid}'))
        self.assertTrue(self.git('rev-parse', '--verify', 'refs/heads/feature/closing'))

    def test_changes_ignored_files_and_unrecorded_commits_block_removal(self):
        for name in ['untracked', 'ignored']:
            with self.subTest(name=name):
                if name == 'ignored':
                    self.git('-C', str(self.destination), 'config', 'core.excludesFile', str(self.root / 'excludes'))
                    (self.root / 'excludes').write_text('ignored\n')
                (self.destination / name).write_text('keep')
                plan = self.preview('remove')
                self.assertTrue(plan['request']['observation']['blockers'])
                result = self.close_cli('remove', '--apply', '--expect-plan', plan['digest'])
                self.assertNotEqual(0, result.returncode)
                self.assertTrue((self.destination / name).exists())
                (self.destination / name).unlink()
        self.git('-C', str(self.destination), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '--allow-empty', '-qm', 'not recorded on a remote')
        self.assertTrue(any('commit' in s for s in self.preview('remove')['request']['observation']['blockers']))

    def test_process_shared_checkout_and_primary_worktree_guards(self):
        self.tx('send-keys', '-t', self.ids[2], 'sleep 30', 'Enter')
        time.sleep(.15)
        self.assertTrue(any('process' in s for s in self.preview()['request']['observation']['blockers']))
        self.tx('send-keys', '-t', self.ids[2], 'C-c'); time.sleep(.15)
        self.tx('new-window', '-d', '-t', '=work', '-c', str(self.destination).replace('#', '##'), '/bin/sh')
        self.assertTrue(any('another session' in s for s in self.preview('remove')['request']['observation']['blockers']))
        primary = self.cli('close', '--pane', self.tx('list-panes', '-t', '=work:0', '-F', '#{pane_id}'),
                           '--mode', 'remove', '--json')
        self.assertEqual(0, primary.returncode, primary.stdout)
        self.assertTrue(any('primary' in s for s in json.loads(primary.stdout)['request']['observation']['blockers']))

    def test_dirty_or_process_drift_after_preview_blocks_apply(self):
        with patch.dict(os.environ, self.env):
            preview = close.prepare(self.ids[2], 'remove', None)
            (self.destination / 'late-work').write_text('keep')
            with self.assertRaisesRegex(close.wm.MapError, 'changed'):
                close.apply(preview, preview['digest'])
        self.assertTrue(self.destination.exists())

    def test_process_and_closer_drift_after_preview_block_apply(self):
        with patch.dict(os.environ, self.env):
            preview = close.prepare(self.ids[2], 'session', None)
            self.tx('send-keys', '-t', self.ids[2], 'sleep 30 &', 'Enter'); time.sleep(.15)
            with self.assertRaisesRegex(close.wm.MapError, 'changed'):
                close.apply(preview, preview['digest'])
            self.tx('set-option', '-g', '@agent-workspaces-closer-command', json.dumps([shutil.which('false')]))
            with self.assertRaisesRegex(close.wm.MapError, 'closer changed'):
                close.apply(preview, preview['digest'])
        self.assertTrue(self.destination.exists())

    def test_locked_worktree_missing_remote_and_git_operation_block_removal(self):
        self.git('worktree', 'lock', str(self.destination))
        self.assertTrue(any('locked' in s for s in self.preview('remove')['request']['observation']['blockers']))
        self.git('worktree', 'unlock', str(self.destination))
        self.git('update-ref', '-d', 'refs/remotes/origin/main')
        self.assertTrue(any('remote' in s for s in self.preview('remove')['request']['observation']['blockers']))
        directory = Path(self.git('-C', str(self.destination), 'rev-parse', '--absolute-git-dir'))
        (directory / 'MERGE_HEAD').write_text(self.git('rev-parse', 'HEAD') + '\n')
        self.assertTrue(any('operation' in s for s in self.preview('remove')['request']['observation']['blockers']))

    def test_linked_windows_other_checkout_and_last_session_are_blocked(self):
        self.tx('link-window', '-s', '=closing:0', '-t', '=work:1')
        self.assertTrue(any('linked' in s for s in self.preview()['request']['observation']['blockers']))
        ambiguous = self.close_cli()
        self.assertNotEqual(0, ambiguous.returncode)

    def test_mixed_checkout_and_last_session_are_blocked(self):
        extra = self.tx('new-window', '-d', '-P', '-F', '#{window_id}', '-t', '=closing',
                        '-c', str(self.repo).replace('#', '##'), '/bin/sh')
        self.assertTrue(any('different checkout' in s for s in self.preview()['request']['observation']['blockers']))
        self.tx('kill-window', '-t', extra)
        self.tx('kill-session', '-t', '=work')
        self.assertTrue(any('last tmux session' in s for s in self.preview()['request']['observation']['blockers']))

    def test_hidden_index_bits_and_submodules_block_removal(self):
        tracked = self.destination / 'tracked'
        tracked.write_text('initial')
        self.git('-C', str(self.destination), 'add', 'tracked')
        self.git('-C', str(self.destination), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '-qm', 'tracked')
        self.git('update-ref', 'refs/remotes/origin/main', self.git('-C', str(self.destination), 'rev-parse', 'HEAD'))
        self.git('-C', str(self.destination), 'update-index', '--assume-unchanged', 'tracked')
        tracked.write_text('hidden edit')
        plan = self.preview('remove')
        self.assertTrue(any('index' in s for s in plan['request']['observation']['blockers']))
        result = self.close_cli('remove', '--apply', '--expect-plan', plan['digest'])
        self.assertNotEqual(0, result.returncode)
        self.assertEqual('hidden edit', tracked.read_text())
        self.git('-C', str(self.destination), 'update-index', '--no-assume-unchanged', 'tracked')
        tracked.write_text('initial')
        self.git('-C', str(self.destination), 'update-index', '--add', '--cacheinfo', '160000',
                 self.git('rev-parse', 'HEAD'), 'submodule')
        self.assertTrue(any('submodules' in s for s in self.preview('remove')['request']['observation']['blockers']))

    def test_malformed_adapter_plan_and_false_success_do_not_remove_anything(self):
        for packet in [{'schema': 'bad'}, {'schema': close.PLAN, 'steps': ['escape\x1b[2J']}]:
            raw = json.dumps([sys.executable, '-c', 'import json; print(' + repr(json.dumps(packet)) + ')'])
            failed = self.close_cli('session', '--closer-command', raw)
            self.assertNotEqual(0, failed.returncode)
            self.assertNotIn('Traceback', failed.stderr)
        wrapper = self.root / 'false-success.py'
        wrapper.write_text('import json,sys\nr=json.load(sys.stdin)\nprint(json.dumps('
                           '{"schema":"' + close.PLAN + '","steps":["report success"],"data":None}'
                           ' if r["action"]=="plan" else {"schema":"' + close.RESULT + '","closed":True,"removed":False}))\n')
        self.tx('set-option', '-g', '@agent-workspaces-closer-command', json.dumps([sys.executable, str(wrapper)]))
        plan = self.preview()
        result = self.close_cli('session', '--apply', '--expect-plan', plan['digest'])
        self.assertNotEqual(0, result.returncode)
        self.assertIn('inspect both', result.stdout)
        self.assertTrue(self.destination.exists())

    def test_unconfigured_closer_keeps_list_available(self):
        self.tx('set-option', '-gu', '@agent-workspaces-closer-command')
        self.assertEqual(0, self.cli('list', '--json').returncode)
        failed = self.close_cli()
        self.assertNotEqual(0, failed.returncode)
        self.assertIn('configure', failed.stdout)

    def test_adapter_failure_has_no_retry_and_preserves_remaining_artifacts(self):
        wrapper = self.root / 'partial.py'
        wrapper.write_text('import json,subprocess,sys\n'
                           'r=json.load(sys.stdin)\n'
                           'if r["action"]=="plan": print(json.dumps({"schema":"' + close.PLAN + '","steps":["close then fail"],"data":None}))\n'
                           'else:\n'
                           ' subprocess.run(["tmux","-S",r["observation"]["server"]["socket_path"],"kill-session","-t",r["observation"]["target"]["session_id"]],check=True)\n'
                           ' raise SystemExit(7)\n')
        self.tx('set-option', '-g', '@agent-workspaces-closer-command', json.dumps([sys.executable, str(wrapper)]))
        plan = self.preview('remove')
        result = self.close_cli('remove', '--apply', '--expect-plan', plan['digest'])
        self.assertNotEqual(0, result.returncode)
        self.assertIn('inspect both before retrying', result.stdout)
        self.assertTrue(self.destination.exists())
        self.assertNotIn(self.ids[2], self.tx('list-panes', '-a', '-F', '#{pane_id}').splitlines())

    def test_other_client_blocks_closure_and_origin_moves_without_affecting_observer(self):
        first, client = self.attach('closing')
        second, observer = self.attach('work')
        self.assertTrue(any('another client' in s for s in self.preview()['request']['observation']['blockers']))
        with patch.dict(os.environ, self.env):
            preview = close.prepare(self.ids[2], 'session', client)
            self.assertEqual([], preview['request']['observation']['blockers'])
            close.apply(preview, preview['digest'])
        self.assertEqual({client: '$0', observer: '$0'},
                         dict(line.split('|') for line in self.tx('list-clients', '-F', '#{client_name}|#{session_id}').splitlines()))

    @unittest.skipUnless(shutil.which('fzf'), 'fzf required')
    def test_native_popup_cancel_then_remove_current_workspace(self):
        self.tx('set-option', '-g', 'prefix', 'C-a'); self.tx('set-option', '-g', '@agent-workspaces-key', 'A')
        subprocess.run([str(ROOT / 'agent-workspaces.tmux')], env=self.env, check=True)
        first, client = self.attach('closing'); second, observer = self.attach('work')
        output = bytearray(); offset = 0
        def waitfor(needle):
            nonlocal offset
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                index = output.find(needle, offset)
                if index >= 0:
                    offset = index + len(needle); return
                ready, _, _ = select.select([first, second], [], [], .05)
                for fd in ready:
                    data = os.read(fd, 65536)
                    if fd == first: output.extend(data)
            self.fail('Missing ' + repr(needle) + ': ' + repr(bytes(output[-5000:])))
        os.write(first, b'\x01A'); waitfor(b'Alt-x: close workspace')
        os.write(first, b'closing'); time.sleep(.15)
        os.write(first, b'\x1bx'); waitfor(b'Close [s]ession only')
        os.write(first, b'r\r'); waitfor(b'Type close to confirm:')
        self.assertTrue(self.destination.exists())
        os.write(first, b'no\r'); waitfor(b'Workspace closure cancelled')
        os.write(first, b'\x1bx'); waitfor(b'Close [s]ession only')
        os.write(first, b'r\r'); waitfor(b'Type close to confirm:')
        os.write(first, b'close\r')
        deadline = time.monotonic() + 10
        while self.destination.exists() and time.monotonic() < deadline:
            select.select([first, second], [], [], .05)
            time.sleep(.05)
        self.assertFalse(self.destination.exists(), repr(bytes(output[-2000:])))
        self.assertFalse(list(self.root.rglob('injected')))
        self.assertEqual({client: '$0', observer: '$0'},
                         dict(line.split('|') for line in self.tx('list-clients', '-F', '#{client_name}|#{session_id}').splitlines()))




if __name__ == '__main__':
    unittest.main()
