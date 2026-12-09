"""Creation contracts and real Git/tmux behavior through a replaceable adapter."""
from __future__ import annotations

import copy
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import pty
import re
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
SPEC = importlib.util.spec_from_file_location('creation_map', ROOT / 'scripts/workspace_map.py')
wm = importlib.util.module_from_spec(SPEC); SPEC.loader.exec_module(wm)
EXAMPLE = ROOT / 'examples/git-worktree-tmux.py'


class CreationContracts(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / 'tmp'; scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='wc-contract-', dir=str(scratch))
        self.addCleanup(self.temp.cleanup); self.root = Path(self.temp.name)

    def packet(self):
        return dict(schema=wm.CREATE_PLAN, directory=str(self.root / 'new'), head='a' * 40,
                    steps=['create the requested checkout'], data={'handle': 'opaque'})

    def test_commands_are_explicit_literal_and_absolute(self):
        with patch.object(wm, 'option', return_value=''):
            with self.assertRaisesRegex(wm.MapError, 'configure'):
                wm.creation_command()
        with self.assertRaisesRegex(wm.MapError, 'absolute executable'):
            wm.creation_command('["relative-command"]')
        literal = "$(touch injected); 'quoted #{session_name}"
        self.assertEqual([sys.executable, literal], wm.creation_command(json.dumps([sys.executable, literal])))
        self.assertFalse((self.root / 'injected').exists())

    def test_invalid_plans_and_existing_paths_are_rejected(self):
        cases = [dict(self.packet(), schema='wrong'), dict(self.packet(), directory='relative'),
                 dict(self.packet(), steps=[]), dict(self.packet(), steps=['escape\x1b[2J']),
                 dict(self.packet(), head='not-a-commit'), dict(self.packet(), steps=['x'] * 17)]
        for value in cases:
            with self.subTest(packet=value), self.assertRaises(wm.MapError):
                wm.creation_packet(value, None)
        with self.assertRaisesRegex(wm.MapError, 'changed the requested'):
            wm.creation_packet(self.packet(), str(self.root / 'different'))
        (self.root / 'new').symlink_to(self.root / 'absent')
        with self.assertRaisesRegex(wm.MapError, 'already exists'):
            wm.creation_packet(self.packet(), None)

    def test_response_cannot_choose_executables_and_digest_binds_reviewed_inputs(self):
        packet = self.packet(); packet['creator'] = ['/bin/false']
        plan = wm.creation_packet(packet, None)
        self.assertNotIn('creator', plan)
        preview = dict(schema=wm.CREATE_PREVIEW, creator=[sys.executable], request={'branch': 'feature'}, plan=plan)
        original = wm.creation_digest(preview)
        self.assertEqual(original, wm.creation_digest(dict(reversed(list(preview.items())))))
        for field in ['creator', 'request', 'plan']:
            changed = copy.deepcopy(preview); changed[field] = {'changed': True}
            self.assertNotEqual(original, wm.creation_digest(changed))
        preview['plan']['data'] = float('nan')
        with self.assertRaisesRegex(wm.MapError, 'valid JSON'):
            wm.creation_digest(preview)


@unittest.skipUnless(all(shutil.which(t) for t in ('git', 'tmux')), 'Git and tmux required')
class NativeCreation(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / 'tmp'; scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='wc-', dir=str(scratch)); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.socket = str(self.root / 's')
        self.repo = self.root / "repo 'quoted $(touch injected) #{session_name} #(touch injected)"
        self.env = dict(os.environ, TMUX=self.socket + ',0,0', TERM='xterm-256color',
                        GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1',
                        AGENT_RESUME_STATE_DIR=str(self.root / 'no-registry'))
        self.git('init', '-qb', 'main', str(self.repo), cwd=self.root)
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '--allow-empty', '-qm', 'initial')
        self.tx('-f', '/dev/null', 'new-session', '-d', '-s', 'work', '-c', str(self.repo).replace('#', '##'), '/bin/sh')
        self.addCleanup(lambda: subprocess.run(['tmux', '-S', self.socket, 'kill-server'], capture_output=True))
        self.tx('set-option', '-g', '@agent-workspaces-creator-command', json.dumps([sys.executable, str(EXAMPLE)]))
        self.destination = self.root / "new 'quoted $(touch injected) #{session_name} #(touch injected)"

    def git(self, *args, cwd=None):
        return subprocess.check_output(['git', *args], cwd=cwd or self.repo, env=self.env, text=True).strip()

    def tx(self, *args):
        return subprocess.check_output(['tmux', '-S', self.socket, *args], env=self.env, text=True).strip()

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/workspace_map.py'), *args],
                              env=self.env, text=True, capture_output=True)

    def test_preview_has_no_writes_apply_checks_digest_and_creates_literal_worktree(self):
        before = self.git('worktree', 'list', '--porcelain')
        panes = self.tx('list-panes', '-a', '-F', '#{pane_id}|#{pane_pid}')
        args = ['create', '--directory', str(self.repo), '--branch', 'feature/created',
                '--destination', str(self.destination), '--json']
        result = self.cli(*args); self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        preview = json.loads(result.stdout)
        self.assertEqual(wm.CREATE_PREVIEW, preview['schema'])
        self.assertFalse(self.destination.exists())
        self.assertEqual(before, self.git('worktree', 'list', '--porcelain'))
        self.assertEqual(panes, self.tx('list-panes', '-a', '-F', '#{pane_id}|#{pane_pid}'))
        wrong = self.cli(*args, '--apply', '--expect-plan', '0' * 64)
        self.assertNotEqual(0, wrong.returncode); self.assertFalse(self.destination.exists())
        applied = self.cli(*args, '--apply', '--expect-plan', preview['digest'])
        self.assertEqual(0, applied.returncode, applied.stdout + applied.stderr)
        created = json.loads(applied.stdout)
        self.assertEqual('feature/created', self.git('-C', str(self.destination), 'branch', '--show-current'))
        self.assertEqual(str(self.destination), self.tx('display-message', '-p', '-t', created['pane_id'], '#{pane_current_path}'))
        self.assertEqual(preview['plan']['data']['session_name'], self.tx('show-environment', '-t', created['session_id'], 'TMUX_SESSION').split('=', 1)[1])
        self.assertTrue(set(panes.splitlines()).issubset(self.tx('list-panes', '-a', '-F', '#{pane_id}|#{pane_pid}').splitlines()))
        self.assertFalse(list(self.root.rglob('injected')))

    def test_source_creator_destination_and_parent_drift_block_apply(self):
        with patch.dict(os.environ, self.env):
            preview = wm.creation_plan(str(self.repo), 'feature/new', str(self.destination), None)
            self.destination.mkdir()
            with self.assertRaisesRegex(wm.MapError, 'already exists'):
                wm.creation_apply(preview, preview['digest'])
            self.destination.rmdir()
            self.tx('set-option', '-g', '@agent-workspaces-creator-command', json.dumps(['/bin/echo']))
            with self.assertRaisesRegex(wm.MapError, 'creator changed'):
                wm.creation_apply(preview, preview['digest'])
            self.tx('set-option', '-g', '@agent-workspaces-creator-command', json.dumps([sys.executable, str(EXAMPLE)]))
            parent = self.root / 'parent'
            alias_preview = wm.creation_plan(str(self.repo), 'feature/new', str(parent / 'checkout'), None)
            other = self.root / 'other'; other.mkdir(); parent.symlink_to(other)
            with self.assertRaisesRegex(wm.MapError, 'destination changed'):
                wm.creation_apply(alias_preview, alias_preview['digest'])
            self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-qm', 'changed')
            with self.assertRaisesRegex(wm.MapError, 'source checkout changed'):
                wm.creation_apply(preview, preview['digest'])
        self.assertEqual('main', self.git('branch', '--show-current'))
        self.assertFalse(self.destination.exists())

    def test_example_uses_primary_checkout_and_recorded_remote_default(self):
        initial = self.git('rev-parse', 'HEAD')
        self.git('update-ref', 'refs/remotes/origin/main', initial)
        self.git('symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/main')
        linked = self.root / 'linked'
        self.git('worktree', 'add', '-qb', 'source-work', str(linked))
        self.git('-C', str(linked), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                 'commit', '--allow-empty', '-qm', 'source feature work')
        with patch.dict(os.environ, self.env):
            preview = wm.creation_plan(str(linked), 'feature/new', None, None)
        self.assertEqual(initial, preview['plan']['head'])
        self.assertNotEqual(initial, preview['request']['source']['head'])
        self.assertEqual(str(self.repo / '.worktrees/feature-new'), preview['plan']['directory'])
        self.assertFalse(Path(preview['plan']['directory']).exists())

    def test_unconfigured_creator_preserves_standalone_listing(self):
        self.tx('set-option', '-gu', '@agent-workspaces-creator-command')
        listing = self.cli('list', '--json', '--no-agent-status')
        self.assertEqual(0, listing.returncode, listing.stdout)
        failed = self.cli('create', '--directory', str(self.repo), '--branch', 'feature/new')
        self.assertNotEqual(0, failed.returncode)
        self.assertIn('configure @agent-workspaces-creator-command', failed.stdout)
        self.assertFalse(self.destination.exists())

    def test_changed_server_blocks_apply(self):
        with patch.dict(os.environ, self.env):
            preview = wm.creation_plan(str(self.repo), 'feature/new', str(self.destination), None)
        other = str(self.root / 'other-socket')
        subprocess.run(['tmux', '-S', other, '-f', '/dev/null', 'new-session', '-d', '-s', 'other', '/bin/sh'], check=True)
        self.addCleanup(lambda: subprocess.run(['tmux', '-S', other, 'kill-server'], capture_output=True))
        subprocess.run(['tmux', '-S', other, 'set-option', '-g', '@agent-workspaces-creator-command', json.dumps([sys.executable, str(EXAMPLE)])], check=True)
        with patch.dict(os.environ, dict(self.env, TMUX=other + ',0,0')):
            with self.assertRaisesRegex(wm.MapError, 'server changed'):
                wm.creation_apply(preview, preview['digest'])
        self.assertFalse(self.destination.exists())

    def test_invalid_result_leaves_created_worktree_for_inspection_without_focus(self):
        _, client = self.attach('work')
        source = dict(zip(['session_id', 'window_id', 'pane_id'], self.tx('display-message', '-p', '-t', '=work', '#{session_id}|#{window_id}|#{pane_id}').split('|')))
        adapter = self.root / 'wrong-result.py'
        adapter.write_text('import json,subprocess,sys\n'
                           'request=json.load(sys.stdin)\n'
                           'packet=json.loads(subprocess.check_output([sys.executable,' + repr(str(EXAMPLE)) + '],input=json.dumps(request),text=True))\n'
                           'if request["action"]=="apply": packet.update(' + repr(source) + ')\n'
                           'print(json.dumps(packet))\n')
        self.tx('set-option', '-g', '@agent-workspaces-creator-command', json.dumps([sys.executable, str(adapter)]))
        with patch.dict(os.environ, self.env):
            preview = wm.creation_plan(str(self.repo), 'feature/new', str(self.destination), client)
            with self.assertRaisesRegex(wm.MapError, 'inspect it before retrying'):
                wm.creation_apply(preview, preview['digest'])
        self.assertTrue(self.destination.is_dir())
        clients = dict(row.split('|', 1) for row in self.tx('list-clients', '-F', '#{client_name}|#{session_name}').splitlines())
        self.assertEqual('work', clients[client])

    def attach(self, session):
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 40, 180, 0, 0))
        def terminal():
            os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        env = dict(self.env); env.pop('TMUX', None)
        process = subprocess.Popen(['tmux', '-S', self.socket, 'attach', '-t', '=' + session],
                                   stdin=slave, stdout=slave, stderr=slave, env=env, preexec_fn=terminal)
        client = os.ttyname(slave)
        def cleanup():
            subprocess.run(['tmux', '-S', self.socket, 'detach-client', '-t', client], capture_output=True)
            os.close(master); os.close(slave)
            try: process.wait(timeout=3)
            except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=3)
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 5
        while client not in self.tx('list-clients', '-F', '#{client_name}') and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertIn(client, self.tx('list-clients', '-F', '#{client_name}'))
        return master, client

    @unittest.skipUnless(shutil.which('fzf'), 'fzf required')
    def test_native_picker_cancel_then_create_focuses_only_originating_client(self):
        self.tx('new-session', '-d', '-s', 'observer', '/bin/sh')
        self.tx('set-option', '-g', 'prefix', 'C-a'); self.tx('set-option', '-g', '@agent-workspaces-key', 'A')
        subprocess.run([str(ROOT / 'agent-workspaces.tmux')], env=self.env, check=True)
        first, client = self.attach('work'); second, other = self.attach('observer')
        with patch.dict(os.environ, self.env):
            shown = wm.collect(agent_status=False)['panes']
        rank = next(i for i, row in enumerate(shown) if row['directory'] == str(self.repo))
        before = self.tx('list-panes', '-a', '-F', '#{pane_id}|#{pane_pid}')
        output = bytearray(); offset = 0
        def waitfor(needle):
            nonlocal offset
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                index = output.find(needle, offset)
                if index >= 0: offset = index + len(needle); return
                ready, _, _ = select.select([first, second], [], [], .05)
                for fd in ready:
                    chunk = os.read(fd, 65536)
                    if fd == first: output.extend(chunk)
            text = re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', output.decode(errors='replace'))
            (Path.home() / 'tmp/workspace-creation-terminal.txt').write_text(text)
            self.fail('Missing ' + repr(needle) + ': ' + text[-5000:])
        os.write(first, b'\x01A'); waitfor(b'Alt-n: create')
        os.write(first, b'\x1b[B' * rank); time.sleep(.1)
        os.write(first, b'\x1bn'); waitfor(b'Branch (blank cancels):')
        os.write(first, b'feature/created\r'); waitfor(b'Destination (blank uses tool default):')
        os.write(first, str(self.destination).encode() + b'\r'); waitfor(b'Create workspace? [y/N]')
        self.assertFalse(self.destination.exists())
        os.write(first, b'n\r'); waitfor(b'Workspace creation cancelled')
        self.assertEqual(before, self.tx('list-panes', '-a', '-F', '#{pane_id}|#{pane_pid}'))
        os.write(first, b'\x1bn'); waitfor(b'Branch (blank cancels):')
        os.write(first, b'feature/created\r'); waitfor(b'Destination (blank uses tool default):')
        os.write(first, str(self.destination).encode() + b'\r'); waitfor(b'Create workspace? [y/N]')
        os.write(first, b'y\r')
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            clients = dict(line.split('|', 1) for line in self.tx('list-clients', '-F', '#{client_name}|#{session_name}').splitlines())
            if clients[client].startswith('workspace-'): break
            time.sleep(.03)
        self.assertTrue(clients[client].startswith('workspace-'), bytes(output[-1800:]))
        self.assertEqual('observer', clients[other])
        self.assertTrue(set(before.splitlines()).issubset(self.tx('list-panes', '-a', '-F', '#{pane_id}|#{pane_pid}').splitlines()))
        self.assertFalse(list(self.root.rglob('injected')))


if __name__ == '__main__':
    unittest.main()
