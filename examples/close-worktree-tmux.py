#!/usr/bin/env python3
"""Optional closure adapter using only Git, ps, tmux, and the bundled checks."""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import workspace_close as close


def plan(request):
    before = request['observation']; target = before['target']; git = before['git']
    socket = before['server']['socket_path']
    terminal = ['tmux', '-S', socket]
    steps = []
    if before['fallback']:
        steps.append(terminal + ['switch-client', '-c', request['client'], '-t', before['fallback']['session_id']])
    steps.append(terminal + ['kill-session', '-t', target['session_id']])
    if request['mode'] == 'remove':
        steps.append(['git', '--git-dir=' + git['common_dir'], 'worktree', 'remove', '--', git['root']])
    return {'schema': close.PLAN, 'steps': [shlex.join(s) for s in steps], 'data': None}, steps


def main():
    request = json.load(sys.stdin)
    if request.get('schema') != close.REQUEST or request.get('action') not in ('plan', 'apply'):
        raise ValueError('invalid closure request')
    expected, steps = plan(request)
    if request['action'] == 'plan':
        print(json.dumps(expected))
        return
    if request.get('plan') != expected:
        raise ValueError('closure plan changed')
    before = request['observation']; target = before['target']
    if before != close.observe(target['pane_id'], request['mode'], request['client'], target['session_id']) or before['blockers']:
        raise ValueError('workspace changed or closure blocked')
    for argv in steps:
        if argv[0] == 'git':
            close.wait_terminated(before['processes'])
            if close.git_state(before['git']['root']) != before['git']:
                raise ValueError('checkout changed after session closure; keeping worktree')
        subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    print(json.dumps(dict(schema=close.RESULT, closed=True, removed=request['mode'] == 'remove')))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, ValueError, OSError, subprocess.SubprocessError, close.wm.MapError) as exc:
        print('closure adapter: ' + str(exc), file=sys.stderr)
        raise SystemExit(1)
