"""Explicit workspace closure plans and conservative native preconditions."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Dict, Optional

import workspace_map as wm

REQUEST = 'tmux-agent-workspaces/close-request/1'
PLAN = 'tmux-agent-workspaces/close-plan/1'
PREVIEW = 'tmux-agent-workspaces/close-preview/1'
RESULT = 'tmux-agent-workspaces/close-result/1'
OPTION = '@agent-workspaces-closer-command'
SHELLS = ('sh', 'bash', 'zsh', 'fish', 'dash', 'ksh')


def command(raw: Optional[str] = None):
    value = raw if raw is not None else wm.option(OPTION)
    if not value:
        raise wm.MapError('workspace closure unavailable; configure ' + OPTION)
    argv = wm.command_argv(value)
    if not Path(argv[0]).is_absolute() or not Path(argv[0]).is_file() or not os.access(argv[0], os.X_OK):
        raise wm.MapError('workspace closer requires an absolute executable path')
    return argv


def panes():
    fields = ['session_id', 'window_id', 'pane_id', 'pane_pid', 'pane_current_path',
              'pane_current_command', 'pane_dead', 'session_name']
    output = wm.tmux('list-panes', '-a', '-F', '\x1f'.join('#{' + f + '}' for f in fields))
    records = []
    for line in output.splitlines():
        values = line.split('\x1f')
        if len(values) != len(fields):
            raise wm.MapError('cannot verify workspace pane inventory')
        row = dict(zip(fields, values))
        if not all(re.fullmatch(pattern, row[key]) for key, pattern in
                   [('session_id', r'\$\d+'), ('window_id', r'@\d+'), ('pane_id', r'%\d+'), ('pane_pid', r'\d+')]):
            raise wm.MapError('cannot verify workspace pane identities')
        for key in ['pane_current_path', 'session_name', 'pane_current_command']:
            wm.creation_text(row[key], key)
        row['pane_current_path'] = str(Path(row['pane_current_path']).resolve(strict=True))
        records.append(row)
    return records


def clients():
    output = wm.tmux('list-clients', '-F', '#{client_name}\x1f#{session_id}')
    result = {}
    for row in output.splitlines():
        parts = row.split('\x1f')
        if len(parts) != 2 or not re.fullmatch(r'\$\d+', parts[1]):
            raise wm.MapError('cannot verify attached clients')
        result[parts[0]] = parts[1]
    return result


def session_target(name: str) -> str:
    # display-message -t SESSION can have no pane context for linked windows.
    rows = [line.split('\x1f') for line in wm.tmux('list-sessions', '-F', '#{session_name}\x1f#{session_id}').splitlines()]
    found = [row[1] for row in rows if len(row) == 2 and row[0] == name and re.fullmatch(r'\$\d+', row[1])]
    if len(found) != 1:
        raise wm.MapError('selected session is unavailable')
    return found[0]


def processes():
    # Same portable ps identity basis as the resource view: lstart, not arguments.
    output = wm.run(['ps', '-ww', '-axo', 'pid=,ppid=,stat=,lstart=,comm='])
    result = {}
    for line in output.splitlines():
        values = line.split(None, 8)
        if len(values) != 9 or not values[0].isdigit() or not values[1].isdigit():
            raise wm.MapError('cannot verify process inventory')
        pid = int(values[0])
        if pid in result or len(result) >= 20000:
            raise wm.MapError('invalid or oversized process inventory')
        result[pid] = {'pid': pid, 'parent': int(values[1]), 'state': values[2],
                       'started': ' '.join(values[3:8]), 'command': values[8]}
    return result


def process_state(rows):
    inventory = processes()
    observed = []
    blockers = []
    for row in rows:
        pid = int(row['pane_pid'])
        root = inventory.get(pid)
        if not root:
            blockers.append('pane process identity is unavailable: ' + row['pane_id'])
            continue
        descendants = {pid}
        while True:
            found = {p for p, item in inventory.items() if item['parent'] in descendants} | descendants
            if found == descendants:
                break
            descendants = found
        if row['pane_dead'] != '0' or root['state'].startswith('Z') or (
            Path(root['command']).name.lstrip('-') not in SHELLS or row['pane_current_command'] not in SHELLS
        ) or len(descendants) != 1:
            blockers.append('pane has active or unverified processes: ' + row['pane_id'])
        observed.append({'pane_id': row['pane_id'], 'root': {k: root[k] for k in ['pid', 'started', 'command']},
                         'descendants': [{k: inventory[p][k] for k in ['pid', 'parent', 'started', 'command']}
                                         for p in sorted(descendants - {pid})]})
    return observed, blockers


def wait_terminated(roots):
    deadline = time.monotonic() + 2
    while True:
        inventory = processes()
        alive = [p for p in roots if p['root']['pid'] in inventory and
                 inventory[p['root']['pid']]['started'] == p['root']['started'] and
                 not inventory[p['root']['pid']]['state'].startswith('Z')]
        if not alive:
            return
        if time.monotonic() >= deadline:
            raise wm.MapError('selected pane process still exists')
        time.sleep(.05)


def git_state(directory):
    source = wm.creation_source(directory)
    base = ['git', '--no-optional-locks', '-C', source['root']]
    status = wm.run(base + ['status', '--porcelain=v1', '--untracked-files=all',
                            '--ignored=matching', '--ignore-submodules=none'])
    remotes = wm.run(base + ['for-each-ref', '--format=%(refname) %(objectname)', 'refs/remotes/'])
    unpublished = int(wm.run(base + ['rev-list', '--count', 'HEAD', '--not', '--remotes'])) if remotes else None
    worktrees = wm.run(base + ['worktree', 'list', '--porcelain', '-z']).split('\0\0')
    own = None
    for record in worktrees:
        fields = record.split('\0')
        if fields[0].startswith('worktree ') and str(Path(fields[0][9:]).resolve()) == source['root']:
            own = fields
    linked = source['git_dir'] != source['common_dir']
    locked = not own or any(f.startswith(('locked', 'prunable')) for f in own)
    hidden_index = [entry for entry in wm.run(base + ['ls-files', '-v', '-z']).split('\0')
                    if entry and (entry[0].islower() or entry[0] == 'S')]
    submodules = [entry for entry in wm.run(base + ['ls-files', '--stage', '-z']).split('\0')
                  if entry.startswith('160000 ')]
    in_progress = [name for name in ['MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply', 'BISECT_LOG']
                   if (Path(source['git_dir']) / name).exists()]
    return dict(source, status_sha256=hashlib.sha256(status.encode()).hexdigest(),
                changes=status.splitlines()[:20], change_count=len(status.splitlines()),
                remote_refs_sha256=hashlib.sha256(remotes.encode()).hexdigest(),
                unrecorded_commits=unpublished, linked=linked, locked=locked, in_progress=in_progress,
                hidden_index_count=len(hidden_index), submodule_count=len(submodules))


def observe(pane: str, mode: str, client: Optional[str], session_id: Optional[str] = None) -> Dict:
    if not re.fullmatch(r'%\d+', pane) or mode not in ('session', 'remove'):
        raise wm.MapError('close requires a stable pane ID and session or remove mode')
    listing = panes()
    matches = [r for r in listing if r['pane_id'] == pane and (not session_id or r['session_id'] == session_id)]
    if len(matches) != 1:
        raise wm.MapError('selected pane closed or linked ambiguously; specify its session or reopen the map')
    target = matches[0]
    session_id = target['session_id']
    selected = [r for r in listing if r['session_id'] == session_id]
    git = git_state(target['pane_current_path'])
    blockers = []
    if not any(r['session_id'] != session_id for r in listing):
        blockers.append('the last tmux session cannot be closed through this adapter')
    for row in selected:
        path = row['pane_current_path']
        if wm.run(['git', '--no-optional-locks', '-C', path, 'rev-parse', '--absolute-git-dir']) != git['git_dir']:
            blockers.append('session contains a different checkout: ' + row['pane_id'])
        if any(r['pane_id'] == row['pane_id'] and r['session_id'] != session_id for r in listing):
            blockers.append('session contains a window linked into another session')
    roots, busy = process_state(selected)
    blockers.extend(busy)
    attached = clients()
    if client and client not in attached:
        raise wm.MapError('originating client is no longer attached')
    if any(s == session_id and c != client for c, s in attached.items()):
        blockers.append('another client is attached to the selected session')
    fallback = None
    if client and attached[client] == session_id:
        other_sessions = sorted({(r['session_id'], r['session_name']) for r in listing if r['session_id'] != session_id})
        if not other_sessions:
            blockers.append('no other session is available for the originating client')
        else:
            fallback = dict(zip(['session_id', 'session_name'], other_sessions[0]))
    others = sorted({r['pane_id'] for r in listing if r['session_id'] != session_id and
                     (Path(git['root']) == Path(r['pane_current_path']) or
                      Path(git['root']) in Path(r['pane_current_path']).parents)})
    if mode == 'remove':
        if not git['linked']:
            blockers.append('primary checkout cannot be removed')
        if git['locked']:
            blockers.append('worktree is locked, prunable, or unregistered')
        if git['change_count']:
            blockers.append('worktree has changes, untracked files, or ignored files')
        if not git['branch']:
            blockers.append('detached worktree cannot be removed')
        if git['unrecorded_commits'] is None or git['unrecorded_commits']:
            blockers.append('commits are absent from recorded remote refs, or remote evidence is unavailable')
        if git['in_progress']:
            blockers.append('Git operation is in progress')
        if git['hidden_index_count']:
            blockers.append('index has assume-unchanged or skip-worktree entries')
        if git['submodule_count']:
            blockers.append('worktree contains submodules')
        if others:
            blockers.append('another session has panes in this worktree')
    return {'target': target, 'panes': selected, 'processes': roots, 'git': git,
            'other_worktree_panes': others, 'clients': attached, 'fallback': fallback,
            'server': {key: wm.tmux('display-message', '-p', '#{' + key + '}')
                       for key in ['socket_path', 'pid', 'start_time']},
            'blockers': list(dict.fromkeys(blockers))}


def prepare(pane: str, mode: str, client: Optional[str], raw: Optional[str] = None,
            session_id: Optional[str] = None) -> Dict:
    argv = command(raw)
    observation = observe(pane, mode, client, session_id)
    request = {'schema': REQUEST, 'action': 'plan', 'mode': mode, 'client': client,
               'observation': observation}
    packet = wm.provider_output(argv, request, timeout=10, cwd=observation['git']['root'],
                                env=dict(os.environ, TMUX=observation['server']['socket_path'] + ',0,0'))
    if not isinstance(packet, dict) or packet.get('schema') != PLAN or not isinstance(packet.get('steps'), list) or not 1 <= len(packet['steps']) <= 16:
        raise wm.MapError('workspace closer returned an invalid plan')
    for step in packet['steps']:
        wm.creation_text(step, 'closure step')
    preview = {'schema': PREVIEW, 'closer': argv, 'request': request,
               'plan': {'schema': PLAN, 'steps': packet['steps'], 'data': packet.get('data')}}
    preview['digest'] = wm.creation_digest(preview)
    return preview


def summary(preview: Dict) -> str:
    request = preview['request']; observed = request['observation']; git = observed['git']
    fallback = observed['fallback']
    return '\n'.join([
        'Close mode: ' + request['mode'],
        'Session: ' + observed['target']['session_name'] + ' (' + observed['target']['session_id'] + ')',
        'Worktree: ' + git['root'], 'Branch (retained): ' + str(git['branch']), 'Commit: ' + git['head'],
        'Changes including ignored files: ' + str(git['change_count']),
        *['  ' + wm.clean(line) for line in git['changes']],
        'Commits absent from recorded remote refs: ' + str(git['unrecorded_commits']),
        'Pane process roots: ' + str(len(observed['processes'])),
        *['  ' + p['pane_id'] + ': ' + wm.clean(p['root']['command']) + '; descendants: ' + str(len(p['descendants']))
          for p in observed['processes']],
        'Originating client destination: ' + (fallback['session_name'] if fallback else 'unchanged'),
        'Adapter invocation: ' + json.dumps(preview['closer']), 'Tool-reported steps:',
        *['  ' + s for s in preview['plan']['steps']],
        *['BLOCKED: ' + s for s in observed['blockers']],
        'Plan digest: ' + preview['digest']])


def apply(preview: Dict, expected: str, raw: Optional[str] = None) -> Dict:
    if wm.creation_digest(preview) != expected:
        raise wm.MapError('workspace closure plan changed; review the new preview')
    if command(raw) != preview['closer']:
        raise wm.MapError('workspace closer changed; review the new preview')
    request = preview['request']; before = request['observation']; target = before['target']
    current = observe(target['pane_id'], request['mode'], request['client'], target['session_id'])
    if current != before:
        raise wm.MapError('workspace closure state changed; review the new preview')
    if current['blockers']:
        raise wm.MapError('workspace closure blocked: ' + '; '.join(current['blockers']))
    try:
        result = wm.provider_output(preview['closer'], dict(request, action='apply', plan=preview['plan']),
                                    timeout=60, cwd=str(Path(before['git']['common_dir']).parent),
                                    env=dict(os.environ, TMUX=before['server']['socket_path'] + ',0,0'))
        if not isinstance(result, dict) or result.get('schema') != RESULT or result.get('closed') is not True or result.get('removed') is not (request['mode'] == 'remove'):
            raise wm.MapError('workspace closer returned an invalid result')
        remaining = panes()
        if any(r['session_id'] == target['session_id'] or r['pane_id'] in {p['pane_id'] for p in before['panes']} for r in remaining):
            raise wm.MapError('selected session or pane processes remain in tmux')
        wait_terminated(before['processes'])
        root = before['git']['root']
        if request['mode'] == 'remove':
            if os.path.lexists(root):
                raise wm.MapError('worktree directory remains')
            listing = wm.run(['git', '--git-dir=' + before['git']['common_dir'], 'worktree', 'list', '--porcelain', '-z'])
            if 'worktree ' + root + '\0' in listing:
                raise wm.MapError('worktree registration remains')
        elif wm.creation_source(root) != {k: before['git'][k] for k in ['root', 'git_dir', 'head', 'branch', 'common_dir']}:
            raise wm.MapError('retained checkout changed')
        after_clients = clients()
        expected_clients = dict(before['clients'])
        if before['fallback']:
            expected_clients[request['client']] = before['fallback']['session_id']
        if after_clients != expected_clients:
            raise wm.MapError('client destinations do not match the plan')
        if before['git']['branch'] and wm.run(['git', '--git-dir=' + before['git']['common_dir'], 'rev-parse', '--verify',
                                             'refs/heads/' + before['git']['branch']]) != before['git']['head']:
            raise wm.MapError('retained branch changed')
        return dict(schema=RESULT, closed=True, removed=request['mode'] == 'remove',
                    session_id=target['session_id'], directory=root, branch=before['git']['branch'])
    except (wm.MapError, OSError, KeyboardInterrupt) as exc:
        raise wm.MapError('closure may have changed the session or worktree; inspect both before retrying: ' + wm.clean(str(exc))) from exc


def interactive(report: Dict, row: Dict, client: Optional[str]):
    command()
    wm.selected_directory(report, row)
    try:
        print('\nClose selected workspace: ' + wm.clean(row['session']), flush=True)
        mode = input('Close [s]ession only, [r]emove worktree too, or Enter to cancel: ').strip().lower()
        if mode not in ('s', 'r'):
            return None
        preview = prepare(row['pane_id'], 'session' if mode == 's' else 'remove', client,
                          session_id=row['session_id'])
        print(summary(preview), flush=True)
        if preview['request']['observation']['blockers']:
            input('Closure blocked. Press Enter to return to the map: ')
            return None
        if input('Type close to confirm: ').strip() != 'close':
            return None
        wm.selected_directory(report, row)
    except (EOFError, KeyboardInterrupt):
        return None
    return apply(preview, preview['digest'])
