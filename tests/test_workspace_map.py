"""Contracts and failure boundaries, without installing any companion tools."""
from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("workspace_map", ROOT / "scripts/workspace_map.py")
wm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wm)


class ProviderContract(unittest.TestCase):
    def test_only_metadata_can_be_enriched_and_linked_panes_agree(self):
        rows = [{"pane_id": "%1", "directory": "/real", "sources": []},
                {"pane_id": "%1", "directory": "/real", "sources": []}]
        wm.enrich(rows, {"schema": wm.PROVIDER_SCHEMA, "panes": [
            {"pane_id": "%1", "task": "A task", "directory": "/spoofed", "git": {"dirty": False}}
        ]}, "custom", [])
        for row in rows:
            self.assertEqual(row["directory"], "/real")
            self.assertEqual(row["task"], "A task")
            self.assertNotIn("git", row)

    def test_bad_packet_is_not_partially_applied(self):
        rows = [{"pane_id": "%1", "task": None, "sources": []}]
        with self.assertRaises(wm.MapError):
            wm.enrich(rows, {"schema": wm.PROVIDER_SCHEMA, "panes": [
                {"pane_id": "%1", "task": "good"}, {"pane_id": "%2", "task": "stale"},
                {"pane_id": "%1", "task": 12}
            ]}, "custom", [])
        self.assertIsNone(rows[0]["task"])

    def test_stale_records_are_ignored(self):
        warnings = []
        wm.enrich([], {"schema": wm.PROVIDER_SCHEMA, "panes": [{"pane_id": "%7", "task": "old"}]}, "custom", warnings)
        self.assertIn("stale", warnings[0])

    def test_wrong_schema_and_argument_strings_are_rejected(self):
        with self.assertRaises(wm.MapError):
            wm.enrich([], {"schema": "other", "panes": []}, "custom", [])
        for value in ('"echo hi"', '[]', '["python", 5]', '["sh", ""]'):
            with self.subTest(value=value), self.assertRaises(wm.MapError):
                wm.command_argv(value)

    def test_control_characters_are_not_terminal_instructions(self):
        rows = [{"pane_id": "%1", "sources": []}]
        wm.enrich(rows, {"schema": wm.PROVIDER_SCHEMA, "panes": [{"pane_id": "%1", "task": "a\x1bb\nc"}]}, "custom", [])
        self.assertNotIn("\x1b", rows[0]["task"])
        self.assertNotIn("\n", rows[0]["task"])

    def test_adapter_timeout_and_output_limit(self):
        for code, expected in [('import time; time.sleep(5)', 'timed out'),
                               ('import sys; sys.stdout.write("x"*200000)', 'exceeds')]:
            started = time.monotonic()
            with self.subTest(expected=expected), self.assertRaisesRegex(wm.MapError, expected):
                wm.provider_output([sys.executable, '-c', code], {"schema": wm.REQUEST_SCHEMA}, timeout=0.3 if expected == 'timed out' else 2)
            self.assertLess(time.monotonic() - started, 2)

    def test_invalid_json_and_missing_executable(self):
        with self.assertRaisesRegex(wm.MapError, "invalid JSON"):
            wm.provider_output([sys.executable, '-c', 'print("bad")'], {})
        with self.assertRaisesRegex(wm.MapError, "unavailable"):
            wm.provider_output(['/no/such/workspace-provider'], {})


class BasicView(unittest.TestCase):
    def test_missing_git_is_optional(self):
        with patch.object(wm.shutil, 'which', return_value=None):
            self.assertIsNone(wm.git_observation('/a/path'))

    def test_picker_without_fzf_keeps_text_mode_available(self):
        with patch.object(wm.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(wm.MapError, 'use list'):
                wm.pick({'panes': []}, None)

    def test_base_view_survives_bad_custom_provider(self):
        line = '\x1f'.join(['%1', '$0', '@0', 's', 'w', '0', '/outside', 'sh', 'title', '', '', '', ''])
        def tmux(*args):
            if args[0] == 'display-message': return '/socket'
            if args[0] == 'list-panes': return line
            return ''
        with patch.object(wm, 'tmux', side_effect=tmux), patch.object(wm, 'git_observation', return_value=None):
            report = wm.collect(['["/no/such/provider"]'], agent_status=False)
        self.assertEqual(len(report['panes']), 1)
        self.assertIsNone(report['panes'][0]['task'])
        self.assertTrue(report['warnings'])


class AgentStatusLabels(unittest.TestCase):
    def setUp(self):
        scratch = Path.home() / 'tmp'
        scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='aw-labels-', dir=str(scratch))
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / 'state'
        env = patch.dict(os.environ, AGENT_RESUME_STATE_DIR=str(self.state))
        env.start(); self.addCleanup(env.stop)

    def database(self):
        self.state.mkdir()
        path = self.state / 'sessions.sqlite3'
        with sqlite3.connect(str(path)) as db:
            db.execute('CREATE TABLE sessions (provider TEXT, id TEXT, label TEXT)')
            db.executemany('INSERT INTO sessions VALUES (?, ?, ?)',
                           [('codex', 'abc', 'Registered name'), ('claude', 'abc', 'Other provider')])
        return path

    def collect(self, metadata, enabled=True, option_off=False, providers=None):
        lines = ['\x1f'.join(['%' + str(i), '$0', '@0', 's', 'w', str(i), '/outside', 'sh', 'Unrelated title', *item])
                 for i, item in enumerate(metadata, 1)]
        def tmux(*args):
            if args[0] == 'display-message': return '/socket'
            if args[0] == 'list-panes':
                self.inventory_format = args[-1]
                return '\n'.join(lines)
            if args[-1] == '@agent-workspaces-agent-status' and option_off: return 'off'
            return ''
        with patch.object(wm, 'tmux', side_effect=tmux), patch.object(wm, 'git_observation', return_value=None):
            return wm.collect(providers, agent_status=enabled)

    def test_explicit_task_precedes_registry_name_and_identity_includes_provider(self):
        self.database()
        rows = self.collect([['codex', 'abc', 'blocked', 'Explicit task'],
                             ['codex', 'ABC', '', ''], ['claude', 'abc', '', ''],
                             ['codex', 'missing', '', ''], ['', '', '', 'Tool task']])['panes']
        self.assertEqual(['Explicit task', 'Registered name', 'Other provider', None, 'Tool task'],
                         [row['task'] for row in rows])
        self.assertNotIn('resume-registry', rows[0]['sources'])
        self.assertIn('resume-registry', rows[1]['sources'])
        self.assertEqual(['agent-status'], rows[4]['sources'])

    def test_missing_registry_does_not_create_state_or_guess_a_task(self):
        report = self.collect([['codex', 'missing', '', '']])
        self.assertIsNone(report['panes'][0]['task'])
        self.assertFalse(any('registry' in warning for warning in report['warnings']))
        self.assertFalse(self.state.exists())

    def test_disabled_integration_never_reads_tasks_or_registry(self):
        for enabled, option_off in [(False, False), (True, True)]:
            with self.subTest(enabled=enabled), patch.object(wm, 'agent_status_labels') as reader:
                row = self.collect([['codex', 'abc', 'blocked', 'Explicit']], enabled, option_off)['panes'][0]
                reader.assert_not_called()
                self.assertNotIn('@agent_', self.inventory_format)
                self.assertTrue(all(row[key] is None for key in wm.META_FIELDS))

    def test_corrupt_or_incompatible_registry_preserves_pane_and_explicit_task(self):
        self.state.mkdir();path = self.state / 'sessions.sqlite3'
        for corrupt in (True, False):
            if path.exists(): path.unlink()
            if corrupt: path.write_bytes(b'not a database')
            else:
                with sqlite3.connect(str(path)) as db: db.execute('CREATE TABLE other (id TEXT)')
            before = path.read_bytes()
            report = self.collect([['codex', 'abc', 'blocked', 'Explicit'], ['codex', 'abc', '', '']])
            self.assertEqual(['Explicit', None], [row['task'] for row in report['panes']])
            self.assertEqual('blocked', report['panes'][0]['attention'])
            self.assertTrue(any('registry labels unavailable' in warning for warning in report['warnings']))
            self.assertEqual(before, path.read_bytes())

    def test_locked_registry_fails_quickly_without_losing_base_rows(self):
        path = self.database()
        with sqlite3.connect(str(path)) as writer:
            writer.execute('BEGIN EXCLUSIVE')
            start = time.monotonic()
            report = self.collect([['codex', 'abc', '', '']])
            self.assertLess(time.monotonic() - start, 1)
            self.assertIsNone(report['panes'][0]['task'])
            self.assertTrue(any('registry labels unavailable' in warning for warning in report['warnings']))

    def test_custom_adapter_can_override_or_clear_shared_labels(self):
        self.database()
        for value in ('Custom task', None):
            packet = {'schema': wm.PROVIDER_SCHEMA, 'panes': [{'pane_id': '%1', 'task': value}]}
            with patch.object(wm, 'provider_output', return_value=packet):
                row = self.collect([['codex', 'abc', '', '']], providers=['["custom-reader"]'])['panes'][0]
            self.assertEqual(value, row['task'])
            self.assertEqual(['agent-status', 'resume-registry', 'command:0'], row['sources'])

    def test_shared_labels_are_sanitized_and_database_stays_unchanged(self):
        path = self.database()
        with sqlite3.connect(str(path)) as db:
            db.execute('UPDATE sessions SET label=?', ('name\x1bwith\ncontrols',))
        before = path.read_bytes()
        row = self.collect([['codex', 'abc', '', '']])['panes'][0]
        self.assertEqual('name with controls', row['task'])
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(['sessions.sqlite3'], [p.name for p in self.state.iterdir()])


if __name__ == '__main__':
    unittest.main()
