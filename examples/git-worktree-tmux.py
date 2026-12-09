#!/usr/bin/env python3
"""Optional creation adapter using Git worktrees and detached tmux sessions."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys


def plan(request):
    source = request['source']
    repository = source['root']
    branch = request['branch']
    base = ['git', '--no-optional-locks', '-C', repository]
    records = subprocess.check_output(base + ['worktree', 'list', '--porcelain', '-z'], text=True).split('\0\0')
    primary = Path(repository)
    for record in records:
        fields = record.split('\0')
        if fields[0].startswith('worktree ') and 'bare' not in fields:
            primary = Path(fields[0][9:]).resolve()
            break
    default = subprocess.run(base + ['symbolic-ref', '--quiet', 'refs/remotes/origin/HEAD'],
                             text=True, capture_output=True)
    reference = default.stdout.strip() if default.returncode == 0 else source['head']
    head = subprocess.check_output(base + ['rev-parse', '--verify', reference + '^{commit}'], text=True).strip()
    label = re.sub(r'[^A-Za-z0-9_-]', '-', branch).strip('-')[:48] or 'workspace'
    directory = str(Path(request['destination'] or (primary / '.worktrees' / label)).resolve())
    if os.path.lexists(directory):
        raise ValueError('destination already exists')
    suffix = hashlib.sha256(directory.encode()).hexdigest()[:10]
    session = 'workspace-' + label + '-' + suffix
    git = ['git', '-C', repository, 'worktree', 'add', '-b', branch, '--', directory, head]
    # -c is a tmux format; double # so directory text remains literal.
    terminal = ['tmux', '-S', request['socket_path'], 'new-session', '-d', '-P', '-F',
                '#{session_id}|#{window_id}|#{pane_id}', '-s', session,
                '-e', 'TMUX_SESSION=' + session, '-c', directory.replace('#', '##'), '/bin/sh']
    return {'schema': 'tmux-agent-workspaces/create-plan/1', 'directory': directory,
            'head': head, 'steps': [shlex.join(git), shlex.join(terminal)],
            'data': {'session_name': session, 'base_ref': reference}}, git, terminal


def main():
    request = json.load(sys.stdin)
    if request.get('schema') != 'tmux-agent-workspaces/create-request/1' or request.get('action') not in ('plan', 'apply'):
        raise ValueError('invalid request')
    expected, git, terminal = plan(request)
    if request['action'] == 'plan':
        print(json.dumps(expected))
        return
    if request.get('plan') != expected:
        raise ValueError('plan changed')
    # No focus change or agent launch; the caller verifies and focuses the result.
    subprocess.run(git, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # If tmux fails, leave the new checkout intact for the user to inspect.
    result = subprocess.check_output(terminal, text=True).strip().split('|')
    if len(result) != 3:
        raise ValueError('invalid tmux result')
    print(json.dumps(dict(schema='tmux-agent-workspaces/create-result/1',
                          session_id=result[0], window_id=result[1], pane_id=result[2])))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
        print('creation adapter: ' + type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
