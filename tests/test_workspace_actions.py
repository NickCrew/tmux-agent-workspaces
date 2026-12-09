"""Selected-workspace views, without a dependency on companion plugins."""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import pty
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('workspace_actions', ROOT / 'scripts/workspace_map.py')
wm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wm)


class ViewContracts(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / 'tmp'; scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='workspace-views-', dir=str(scratch))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\nexit 0\n'); path.chmod(0o755)
        return path

    def test_exports_and_tpm_paths_are_literal_and_relative_paths_are_not_discovered(self):
        plugin = self.executable(self.root / "plugins 'quote #{session_name}" / wm.VIEWS['alt-v'][2])
        exported = self.executable(self.root / "custom $(touch injected) 'review")
        with patch.dict(os.environ, TMUX_PLUGIN_MANAGER_PATH=str(plugin.parents[2])):
            with patch.object(wm, 'option', return_value=str(exported)):
                self.assertEqual(str(exported), wm.view_command('alt-v'))
            with patch.object(wm, 'option', return_value='/stale/command'):
                self.assertEqual(str(plugin), wm.view_command('alt-v'))
        with patch.dict(os.environ, TMUX_PLUGIN_MANAGER_PATH='relative/plugins'), patch.object(wm, 'option', return_value='relative/tool'):
            with self.assertRaisesRegex(wm.MapError, 'unavailable'):
                wm.view_command('alt-v')
        exported.chmod(0o644)
        with patch.dict(os.environ, TMUX_PLUGIN_MANAGER_PATH=str(self.root / 'missing')), patch.object(wm, 'option', return_value=str(exported)):
            with self.assertRaisesRegex(wm.MapError, 'unavailable'):
                wm.view_command('alt-v')
        self.assertFalse((self.root / 'injected').exists())

    def test_unavailable_view_returns_to_picker_and_enter_still_jumps(self):
        row = dict(pane_id='%1', session_id='$1', window_id='@1', session='work', window='shell',
                   index='0', command='sh', provider=None, task=None, attention=None,
                   shared_checkout=False, git=None, directory=str(self.root))
        selected = '\t'.join(['%1', '$1', '@1', wm.row_label(row)])
        results = [subprocess.CompletedProcess([], 0, 'work\nalt-v\n' + selected + '\n'),
                   subprocess.CompletedProcess([], 0, 'work\n\n' + selected + '\n')]
        def run(argv, **kwargs):
            if any(arg.startswith('--filter=') for arg in argv):
                return subprocess.CompletedProcess([], 0, selected + '\n')
            return results.pop(0)
        with patch.object(wm.shutil, 'which', return_value='/fixture/fzf'), patch.object(wm.subprocess, 'run', side_effect=run) as runner, patch.object(wm, 'open_view', side_effect=wm.MapError('review unavailable')), patch.object(wm, 'tmux', return_value='$1:@1') as tmux:
            self.assertEqual('Selected pane: %1', wm.pick({'panes': [row]}, '/dev/client'))
        self.assertIn('--query=work', runner.call_args_list[-1].args[0])
        self.assertIn('--bind=start:pos(1)', runner.call_args_list[-1].args[0])
        self.assertTrue(any('review unavailable' in a for a in runner.call_args_list[-1].args[0]))
        tmux.assert_any_call('switch-client', '-c', '/dev/client', '-t', '$1:@1')


@unittest.skipUnless(all(shutil.which(tool) for tool in ('tmux', 'git', 'fzf')), 'tmux, git and fzf required')
class NativeViews(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / 'tmp'; scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='workspace-native-', dir=str(scratch))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.socket = str(self.root / 'socket')
        self.env = dict(os.environ, TMUX=self.socket + ',0,0', TERM='xterm-256color',
                        AGENT_RESUME_STATE_DIR=str(self.root / 'no-registry'),
                        TMUX_PLUGIN_MANAGER_PATH=str(self.root / 'no-plugins'))
        self.repo = self.root / "checkout 'quote $(touch injected); #{session_name}"
        subprocess.run(['git', 'init', '-qb', 'main', str(self.repo)], check=True)
        self.tmux('-f', '/dev/null', 'new-session', '-d', '-s', 'work', '-c', str(self.root), '/bin/sh')
        self.addCleanup(lambda: subprocess.run(['tmux', '-S', self.socket, 'kill-server'], capture_output=True))
        self.tmux('new-window', '-d', '-t', '=work', '-n', 'unique-selected', '-c', str(self.repo).replace('#', '##'), '/bin/sh')
        self.pane = self.tmux('display-message', '-p', '-t', '=work:unique-selected', '#{pane_id}')
        self.assertEqual(str(self.repo), self.tmux('display-message', '-p', '-t', self.pane, '#{pane_current_path}'))
        self.capture = self.root / 'captures'; self.capture.mkdir()
        for key, (name, exported, _) in wm.VIEWS.items():
            command = self.root / (name + " 'quoted #{session_name}")
            command.write_text('#!' + sys.executable + '\nimport json,os,sys\nfrom pathlib import Path\n' +
                               'Path(' + repr(str(self.capture / (name + '.json'))) + ').write_text(json.dumps({"argv":sys.argv[1:],"cwd":os.getcwd(),"socket":os.environ.get("TMUX")}))\n' +
                               'print(' + repr('VIEW-' + name) + ',flush=True)\ninput()\n')
            command.chmod(0o755)
            self.tmux('set-option', '-g', exported, str(command))
        with patch.dict(os.environ, self.env):
            self.report = wm.collect(agent_status=False)
        self.row = next(row for row in self.report['panes'] if row['pane_id'] == self.pane)

    def tmux(self, *args):
        return subprocess.check_output(['tmux', '-S', self.socket, *args], env=self.env, text=True).strip()

    def test_stale_pane_directory_checkout_and_server_cannot_launch_views(self):
        with patch.dict(os.environ, self.env):
            for field, value in [('socket_path', '/changed/socket')]:
                changed = dict(self.report, **{field: value})
                with self.assertRaisesRegex(wm.MapError, 'server changed'):
                    wm.open_view(changed, self.row, 'alt-v')
            changed = dict(self.row, directory=str(self.root))
            with self.assertRaisesRegex(wm.MapError, 'directory changed'):
                wm.open_view(self.report, changed, 'alt-h')
            changed = dict(self.row, window_id='@999')
            with self.assertRaisesRegex(wm.MapError, 'pane moved or closed'):
                wm.open_view(self.report, changed, 'alt-r')
            changed = dict(self.row, git=None)
            with self.assertRaisesRegex(wm.MapError, 'checkout changed'):
                wm.open_view(self.report, changed, 'alt-v')
            self.tmux('kill-pane', '-t', self.pane)
            with self.assertRaises(wm.MapError):
                wm.open_view(self.report, self.row, 'alt-r')
        self.assertFalse(list(self.capture.iterdir()))

    def attach(self, session):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 160, 0, 0))
        def terminal():
            os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        env = dict(self.env); env.pop('TMUX', None)
        process = subprocess.Popen(['tmux', '-S', self.socket, 'attach', '-t', '=' + session],
                                   stdin=slave, stdout=slave, stderr=slave, env=env, preexec_fn=terminal)
        name = os.ttyname(slave)
        def cleanup():
            subprocess.run(['tmux', '-S', self.socket, 'detach-client', '-t', name], capture_output=True)
            os.close(master); os.close(slave)
            try: process.wait(timeout=3)
            except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=3)
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 5
        while name not in self.tmux('list-clients', '-F', '#{client_name}') and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertIn(name, self.tmux('list-clients', '-F', '#{client_name}'))
        return master, name

    def test_linked_window_keeps_the_selected_session_appearance(self):
        self.tmux('new-session', '-d', '-s', 'linked', '/bin/sh')
        self.tmux('link-window', '-s', '=work:unique-selected', '-t', '=linked:1')
        with patch.dict(os.environ, self.env):
            report = wm.collect(agent_status=False)
            linked = next(row for row in report['panes'] if row['pane_id'] == self.pane and row['session'] == 'linked')
            self.assertEqual(str(self.repo), wm.selected_directory(report, linked))

    def test_native_picker_opens_each_selected_view_and_returns_without_switching_clients(self):
        self.tmux('new-session', '-d', '-s', 'observer', '/bin/sh')
        self.tmux('set-option', '-g', 'prefix', 'C-a')
        self.tmux('set-option', '-g', '@agent-workspaces-key', 'A')
        subprocess.run([str(ROOT / 'agent-workspaces.tmux')], env=self.env, check=True)
        first, client = self.attach('work'); second, other = self.attach('observer')
        with patch.dict(os.environ, self.env):
            shown = wm.collect(agent_status=False)['panes']
        rank = next(i for i, row in enumerate(shown) if row['pane_id'] == self.pane)
        self.assertGreater(rank, 0)
        before = self.tmux('list-panes', '-a', '-F', '#{pane_id}:#{pane_pid}:#{pane_active}')
        output = bytearray(); offset = 0
        def waitfor(needle):
            nonlocal offset
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                index = output.find(needle, offset)
                if index >= 0: offset = index + len(needle); return
                ready, _, _ = select.select([first, second], [], [], .05)
                for fd in ready:
                    data = os.read(fd, 65536)
                    if fd == first: output.extend(data)
            self.fail('Missing terminal text ' + repr(needle) + ': ' + repr(bytes(output[-1600:])))
        os.write(first, b'\x01A'); waitfor(b'Alt-v: review')
        # With an empty query, input order determines the target rank. Every return
        # must keep that selection instead of silently resetting to the first.
        os.write(first, b'\x1b[B' * rank); time.sleep(.1)
        for key, (name, _, _) in wm.VIEWS.items():
            os.write(first, b'\x1b' + key[-1:].encode()); waitfor(('VIEW-' + name).encode())
            packet = json.loads((self.capture / (name + '.json')).read_text())
            self.assertEqual(str(self.repo), packet['cwd'], name)
            self.assertEqual(['view', '--pane', self.pane] if name == 'resources' else
                             ['view', '--directory', str(self.repo)], packet['argv'])
            self.assertEqual(self.env['TMUX'], packet['socket'])
            os.write(first, b'\r'); waitfor((name + ' closed').encode())
        # Availability is checked again on selection, not cached at map startup.
        Path(self.tmux('show-option', '-gqv', '@agent_review_command')).unlink()
        os.write(first, b'\x1bv'); waitfor(b'review unavailable')
        failed = Path(self.tmux('show-option', '-gqv', '@agent_handoff_command'))
        failed.write_text('#!' + sys.executable + '\nraise SystemExit(7)\n')
        os.write(first, b'\x1bh'); waitfor(b'handoff exited 7')
        os.write(first, b'\x1b'); time.sleep(.2)
        self.assertEqual(before, self.tmux('list-panes', '-a', '-F', '#{pane_id}:#{pane_pid}:#{pane_active}'))
        clients = dict(line.split('|', 1) for line in self.tmux('list-clients', '-F', '#{client_name}|#{session_name}').splitlines())
        self.assertEqual({'work', 'observer'}, {clients[client], clients[other]})
        self.assertEqual('observer', clients[other])
        self.assertFalse(list(self.root.rglob('injected')))


if __name__ == '__main__':
    unittest.main()
