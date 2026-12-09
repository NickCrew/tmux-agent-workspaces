"""On-demand tmux workspace observations with optional metadata adapters."""

from __future__ import annotations

import argparse
import collections
import hashlib
from contextlib import closing
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional

REQUEST_SCHEMA = "tmux-agent-workspaces/request/1"
PROVIDER_SCHEMA = "tmux-agent-workspaces/provider/1"
MAP_SCHEMA = "tmux-agent-workspaces/map/1"
CREATE_REQUEST = "tmux-agent-workspaces/create-request/1"
CREATE_PLAN = "tmux-agent-workspaces/create-plan/1"
CREATE_PREVIEW = "tmux-agent-workspaces/create-preview/1"
CREATE_RESULT = "tmux-agent-workspaces/create-result/1"
PROVIDER_TIMEOUT = 2.0
PROVIDER_LIMIT = 131072
META_FIELDS = ("provider", "conversation_id", "task", "attention")
PANE_FIELDS = (
    "pane_id", "session_id", "window_id", "session_name", "window_name",
    "pane_index", "pane_current_path", "pane_current_command", "pane_title",
    "@agent_kind", "@agent_session_id", "@agent_pane_alert", "@agent_task",
)
VIEWS = {
    "alt-v": ("review", "@agent_review_command", "tmux-agent-review/scripts/agent-review"),
    "alt-h": ("handoff", "@agent_handoff_command", "tmux-agent-handoff/scripts/agent-handoff"),
    "alt-r": ("resources", "@agent_resources_command", "tmux-agent-resources/scripts/agent-resources"),
}


class MapError(Exception):
    pass


def clean(value: str) -> str:
    return "".join(c if c.isprintable() else " " for c in value)


def run(argv: List[str], timeout: float = 2.0) -> str:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MapError(f"{Path(argv[0]).name} unavailable or timed out") from exc
    if result.returncode:
        raise MapError(f"{Path(argv[0]).name} exited {result.returncode}")
    return result.stdout.rstrip("\n")


def tmux(*args: str) -> str:
    return run(["tmux", *args])


def option(name: str) -> str:
    return tmux("show-option", "-gqv", name)


def git_observation(directory: str) -> Optional[Dict]:
    if not shutil.which("git"):
        return None
    base = ["git", "--no-optional-locks", "-C", directory]
    try:
        probe = subprocess.run(base + ["rev-parse", "--show-toplevel"], capture_output=True,
                               text=True, timeout=2, env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MapError("Git checkout unavailable or timed out") from exc
    if probe.returncode:
        if "not a git repository" in probe.stderr:
            return None
        raise MapError("Git checkout unavailable")
    root = probe.stdout.rstrip("\n")
    git_dir = run(base + ["rev-parse", "--absolute-git-dir"])
    try:
        head = run(base + ["rev-parse", "--verify", "HEAD"])
    except MapError:
        head = None
    try:
        branch = run(base + ["symbolic-ref", "--quiet", "--short", "HEAD"])
    except MapError:
        branch = None
    dirty = bool(run(base + ["status", "--porcelain", "--untracked-files=normal"]))
    return {"root": str(Path(root).resolve()), "git_dir": str(Path(git_dir).resolve()),
            "branch": branch, "head": head, "dirty": dirty}


def provider_output(argv: List[str], request: Dict, timeout: float = PROVIDER_TIMEOUT,
                    cwd: Optional[str] = None, env: Optional[Dict] = None) -> Dict:
    """Bound adapter time/output and clean up only its own process group."""
    payload = json.dumps(request).encode()
    if len(payload) > PROVIDER_LIMIT:
        raise MapError("provider request exceeds 128 KiB")
    scratch = Path.home() / "tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryFile(dir=str(scratch)) as input_file:
        input_file.write(payload)
        input_file.seek(0)
        try:
            process = subprocess.Popen(argv, stdin=input_file, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True, cwd=cwd, env=env)
        except OSError as exc:
            raise MapError("provider executable unavailable") from exc
        output = bytearray()
        total = 0
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, True)
                selector.register(process.stderr, selectors.EVENT_READ, False)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MapError("provider timed out")
                    for key, _ in selector.select(min(remaining, 0.1)):
                        chunk = os.read(key.fileobj.fileno(), 8192)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        total += len(chunk)
                        if total > PROVIDER_LIMIT:
                            raise MapError("provider output exceeds 128 KiB")
                        if key.data:
                            output.extend(chunk)
            try:
                code = process.wait(timeout=max(0.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                raise MapError("provider timed out") from exc
            if code:
                raise MapError(f"provider exited {code}")
            try:
                result = json.loads(output)
            except (ValueError, UnicodeDecodeError) as exc:
                raise MapError("provider returned invalid JSON") from exc
            return result
        finally:
            # A child retaining a pipe cannot outlive the adapter deadline.
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            process.stdout.close()
            process.stderr.close()


def command_argv(raw: str) -> List[str]:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise MapError("provider command must be a JSON argument array") from exc
    if not isinstance(value, list) or not value or len(value) > 32 or any(
        not isinstance(v, str) or not v or len(v) > 4096 or "\0" in v for v in value
    ):
        raise MapError("provider command must contain 1 to 32 non-empty arguments")
    return value


def enrich(rows: List[Dict], packet: Dict, source: str, warnings: List[str]) -> None:
    """Adapters may enrich known panes; tmux and Git identities remain authoritative."""
    if not isinstance(packet, dict) or packet.get("schema") != PROVIDER_SCHEMA or not isinstance(packet.get("panes"), list):
        raise MapError("provider response schema is invalid")
    known = collections.defaultdict(list)
    for row in rows:
        known[row["pane_id"]].append(row)
    validated = []
    seen = set()
    for item in packet["panes"]:
        if not isinstance(item, dict) or not isinstance(item.get("pane_id"), str) or item["pane_id"] in seen:
            raise MapError("provider pane records must have unique string identities")
        seen.add(item["pane_id"])
        if item["pane_id"] not in known:
            warnings.append(f"{source}: stale or unknown pane ignored")
            continue
        values = {}
        for name in META_FIELDS:
            if name not in item:
                continue
            value = item[name]
            if value is not None and (not isinstance(value, str) or len(value) > 400):
                raise MapError(f"provider {name} must be a string up to 400 characters or null")
            if name == "attention" and value not in (None, "blocked", "done", "working", "idle", "unknown"):
                raise MapError("provider attention value is invalid")
            values[name] = clean(value) if value is not None else None
        validated.append((known[item["pane_id"]], values))
    for matches, values in validated:
        for row in matches:
            row.update(values)
            row["sources"].append(source)


def agent_status_labels() -> Dict:
    """Borrow Agent Status's read-only label lookup, without importing its plugin."""
    root = Path(os.environ.get("AGENT_RESUME_STATE_DIR", str(
        Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))) /
        "tmux-agent-status/resume")))
    path = root / "sessions.sqlite3"
    if not path.exists():
        return {}
    deadline = time.monotonic() + 0.2
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        return {(provider, sid): label for provider, sid, label in db.execute(
            "SELECT provider, id, label FROM sessions")
            if all(isinstance(value, str) for value in (provider, sid, label))}


def collect(providers: Optional[List[str]] = None, agent_status: bool = True,
            session: Optional[str] = None) -> Dict:
    socket = tmux("display-message", "-p", "#{socket_path}")
    use_status = agent_status and option("@agent-workspaces-agent-status") != "off"
    fmt = "\x1f".join("#{" + field + "}" if use_status or not field.startswith("@agent_") else ""
                       for field in PANE_FIELDS)
    args = ["list-panes"] + (["-s", "-t", "=" + session] if session else ["-a"])
    listing = tmux(*args, "-F", fmt)
    rows = []
    warnings = []
    if not shutil.which("git"):
        warnings.append("git unavailable; checkout data is unknown")
    git_cache = {}
    for line in listing.splitlines():
        values = line.split("\x1f")
        if len(values) != len(PANE_FIELDS):
            warnings.append("tmux: malformed pane metadata ignored")
            continue
        pane, sess, window, sname, wname, index, cwd, command, title, kind, conversation, attention, explicit_task = values
        if not (re.fullmatch(r"%\d+", pane) and re.fullmatch(r"\$\d+", sess) and re.fullmatch(r"@\d+", window)):
            warnings.append("tmux: invalid pane identity ignored")
            continue
        row = dict(zip(("pane_id", "session_id", "window_id", "session", "window", "index", "directory", "command", "title"),
                       (pane, sess, window, sname, wname, index, cwd, command, title)))
        row.update({field: None for field in META_FIELDS})
        row["sources"] = []
        if use_status and kind:
            row.update(provider=clean(kind), conversation_id=clean(conversation) or None,
                       attention=attention if attention in ("blocked", "done") else None)
            row["sources"].append("agent-status")
        if use_status and explicit_task:
            row["task"] = clean(explicit_task)
            if "agent-status" not in row["sources"]:
                row["sources"].append("agent-status")
        # An executable name is only an observation, not a task or attention signal.
        if row["provider"] is None and command in ("claude", "codex"):
            row["provider"] = command
            row["sources"].append("process-name")
        if cwd not in git_cache:
            try:
                git_cache[cwd] = git_observation(cwd)
            except MapError as exc:
                git_cache[cwd] = None
                warnings.append(f"git: {clean(str(exc))}")
        row["git"] = git_cache[cwd]
        rows.append(row)
    if use_status and any(row["conversation_id"] and not row["task"] for row in rows):
        try:
            labels = agent_status_labels()
        except (OSError, sqlite3.Error):
            labels = {}
            warnings.append("agent-status: registry labels unavailable; live pane observations retained")
        for row in rows:
            label = labels.get((row["provider"], row["conversation_id"].lower())) if row["conversation_id"] else None
            if not row["task"] and label:
                row["task"] = clean(label)
                row["sources"].append("resume-registry")
    configured = option("@agent-workspaces-providers")
    commands = list(providers or [])
    if configured:
        try:
            extras = json.loads(configured)
            if not isinstance(extras, list):
                raise ValueError()
            commands = [json.dumps(item) for item in extras] + commands
        except ValueError:
            warnings.append("configured provider list must be a JSON array of argument arrays")
    request = {"schema": REQUEST_SCHEMA, "socket_path": socket, "panes": rows}
    if len(commands) > 16:
        warnings.append("only the first 16 provider commands are used")
    for index, raw in enumerate(commands[:16]):
        source = f"command:{index}"
        try:
            enrich(rows, provider_output(command_argv(raw), request), source, warnings)
        except MapError as exc:
            warnings.append(f"{source}: {exc}")
    # Linked windows can appear in several sessions; count unique agent pane IDs.
    agents = collections.defaultdict(set)
    for row in rows:
        if row["provider"] and row["git"]:
            agents[row["git"]["git_dir"]].add(row["pane_id"])
    for row in rows:
        row["shared_checkout"] = bool(row["provider"] and row["git"] and len(agents[row["git"]["git_dir"]]) > 1)
    return {"schema": MAP_SCHEMA, "socket_path": socket, "panes": rows, "warnings": warnings}


def row_label(row: Dict) -> str:
    checkout = row["git"] or {}
    branch = checkout.get("branch") or ("branch unknown" if checkout else "git unknown")
    dirty = " dirty" if checkout.get("dirty") else ""
    shared = " SHARED" if row["shared_checkout"] else ""
    task = row["task"] or "task unknown"
    return clean(f'{row["session"]}:{row["window"]}.{row["index"]} | {row["provider"] or row["command"]} | {task} | {branch}{dirty}{shared} | {row["attention"] or "attention unknown"} | {checkout.get("root") or row["directory"]}')


def view_command(key: str) -> str:
    """Only trusted tmux exports and the user's TPM directory select tools."""
    name, exported_option, relative = VIEWS[key]
    exported = option(exported_option)
    root = os.environ.get("TMUX_PLUGIN_MANAGER_PATH") or str(Path.home() / ".config/tmux/plugins")
    root = Path(os.path.expandvars(os.path.expanduser(root)))
    candidates = [Path(exported)] if exported else []
    if root.is_absolute():
        candidates.append(root / relative)
    for path in candidates:
        if path.is_absolute() and path.is_file() and os.access(str(path), os.X_OK):
            return str(path)
    raise MapError(f"{name} unavailable; install {relative.split('/')[0]} or set {exported_option}")


def selected_directory(report: Dict, row: Dict) -> str:
    if tmux("display-message", "-p", "#{socket_path}") != report["socket_path"]:
        raise MapError("tmux server changed; reopen the map")
    expected = row["session_id"] + ":" + row["window_id"]
    target = expected + "." + row["pane_id"]
    try:
        actual = tmux("display-message", "-p", "-t", target, "#{session_id}:#{window_id}:#{pane_id}")
        live_directory = tmux("display-message", "-p", "-t", target, "#{pane_current_path}")
    except MapError as exc:
        raise MapError("pane moved or closed; reopen the map") from exc
    if actual != expected + ":" + row["pane_id"]:
        raise MapError("pane moved or closed; reopen the map")
    directory = str(Path(live_directory).resolve(strict=True))
    if directory != row["directory"] or not Path(directory).is_dir():
        raise MapError("pane directory changed; reopen the map")
    return directory


def open_view(report: Dict, row: Dict, key: str) -> None:
    if key not in VIEWS:
        raise MapError("unknown workspace view")
    directory = selected_directory(report, row)
    observed = git_observation(directory)
    recorded = row["git"]
    if bool(observed) != bool(recorded) or (recorded and any(
        observed[field] != recorded[field] for field in ("root", "git_dir")
    )):
        raise MapError("pane checkout changed; reopen the map")
    command = view_command(key)
    if selected_directory(report, row) != directory:
        raise MapError("pane directory changed; reopen the map")
    name = VIEWS[key][0]
    target = ["--pane", row["pane_id"]] if name == "resources" else ["--directory", directory]
    # Foreground view in the existing popup: no nested popup or focus change.
    # Pin the observed server even when the map was started outside tmux.
    result = subprocess.run([command, "view", *target], cwd=directory,
                            env=dict(os.environ, TMUX=report["socket_path"] + ",0,0"))
    if result.returncode:
        raise MapError(f"{name} exited {result.returncode}; workspace navigation remains available")


def creation_command(raw: Optional[str] = None) -> List[str]:
    value = raw if raw is not None else option("@agent-workspaces-creator-command")
    if not value:
        raise MapError("workspace creation unavailable; configure @agent-workspaces-creator-command")
    try:
        argv = command_argv(value)
    except MapError as exc:
        raise MapError('workspace creator command must be a JSON argv array') from exc
    executable = Path(argv[0])
    if not executable.is_absolute() or not executable.is_file() or not os.access(str(executable), os.X_OK):
        raise MapError("workspace creator requires an absolute executable path")
    return argv


def creation_source(directory: str) -> Dict:
    observed = git_observation(directory)
    if not observed or not observed['head']:
        raise MapError("workspace creation requires a Git checkout with a commit")
    root = observed['root']
    creation_text(root, 'repository path')
    common = run(['git', '--no-optional-locks', '-C', root, 'rev-parse', '--git-common-dir'])
    return {key: observed[key] for key in ('root', 'git_dir', 'head', 'branch')} | {
        'common_dir': str((Path(root) / common).resolve(strict=True))}


def creation_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096 or clean(value) != value:
        raise MapError('invalid workspace creation ' + label)
    return value


def creation_destination(value: object) -> str:
    path = Path(creation_text(value, 'destination'))
    if not path.is_absolute():
        raise MapError('workspace destination must be absolute')
    if os.path.lexists(str(path)):
        raise MapError('workspace destination already exists: ' + clean(str(path)))
    resolved = str(path.resolve())
    if os.path.lexists(resolved):
        raise MapError('workspace destination already exists: ' + clean(resolved))
    return resolved


def creation_packet(packet: Dict, requested: Optional[str]) -> Dict:
    if not isinstance(packet, dict) or packet.get('schema') != CREATE_PLAN:
        raise MapError('workspace creator returned an invalid plan schema')
    directory = creation_destination(packet.get('directory'))
    if requested and directory != requested:
        raise MapError('workspace creator changed the requested destination')
    steps = packet.get('steps')
    if not isinstance(steps, list) or not 1 <= len(steps) <= 16:
        raise MapError('workspace creator must report 1 to 16 preview steps')
    for step in steps:
        creation_text(step, 'preview step')
    head = packet.get('head')
    if not isinstance(head, str) or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', head):
        raise MapError('workspace creator must report the planned commit')
    # Executable fields in a response never select the command we invoke.
    return {'schema': CREATE_PLAN, 'directory': directory, 'head': head, 'steps': steps,
            'data': packet.get('data')}


def creation_digest(preview: Dict) -> str:
    body = {key: value for key, value in preview.items() if key != 'digest'}
    try:
        payload = json.dumps(body, sort_keys=True, allow_nan=False).encode()
    except (ValueError, TypeError) as exc:
        raise MapError('workspace creation plan is not valid JSON') from exc
    return hashlib.sha256(payload).hexdigest()


def creation_plan(directory: str, branch: str, destination: Optional[str], client: Optional[str],
                  raw: Optional[str] = None) -> Dict:
    argv = creation_command(raw)
    if not shutil.which('git'):
        raise MapError('workspace creation requires Git')
    branch = creation_text(branch, 'branch')
    if branch.startswith('-'):
        raise MapError('invalid workspace creation branch')
    try:
        run(['git', 'check-ref-format', '--branch', branch])
    except MapError as exc:
        raise MapError('invalid workspace creation branch') from exc
    source = creation_source(directory)
    socket = tmux('display-message', '-p', '#{socket_path}')
    attached = tmux('list-clients', '-F', '#{client_name}').splitlines()
    if client and client not in attached:
        raise MapError('workspace creation client is no longer attached')
    requested = creation_destination(str(Path(destination).expanduser().absolute())) if destination else None
    request = {'schema': CREATE_REQUEST, 'action': 'plan', 'source': source, 'branch': branch,
               'destination': requested, 'socket_path': socket, 'client': client}
    packet = provider_output(argv, request, cwd=source['root'],
                             env=dict(os.environ, TMUX=socket + ',0,0'))
    preview = {'schema': CREATE_PREVIEW, 'creator': argv, 'request': request,
               'plan': creation_packet(packet, requested)}
    if run(['git', '--no-optional-locks', '-C', source['root'], 'cat-file', '-t', preview['plan']['head']]) != 'commit':
        raise MapError('planned commit is not a commit in the selected repository')
    preview['digest'] = creation_digest(preview)
    return preview


def creation_apply(preview: Dict, expected: str, raw: Optional[str] = None) -> Dict:
    if creation_digest(preview) != expected:
        raise MapError('workspace plan changed; review the new preview')
    request = preview['request']; plan = preview['plan']
    if creation_command(raw) != preview['creator']:
        raise MapError('workspace creator changed; review the new preview')
    if tmux('display-message', '-p', '#{socket_path}') != request['socket_path']:
        raise MapError('tmux server changed; review the workspace plan again')
    if creation_source(request['source']['root']) != request['source']:
        raise MapError('source checkout changed; review the workspace plan again')
    client = request['client']
    if client and client not in tmux('list-clients', '-F', '#{client_name}').splitlines():
        raise MapError('workspace creation client is no longer attached')
    if creation_destination(plan['directory']) != plan['directory']:
        raise MapError('workspace destination changed; review the new preview')
    try:
        packet = provider_output(preview['creator'], dict(request, action='apply', plan=plan),
                                 timeout=60, cwd=request['source']['root'],
                                 env=dict(os.environ, TMUX=request['socket_path'] + ',0,0'))
        if not isinstance(packet, dict) or packet.get('schema') != CREATE_RESULT or any(
            not isinstance(packet.get(field), str) or not re.fullmatch(pattern, packet[field])
            for field, pattern in [('pane_id', r'%[0-9]+'), ('window_id', r'@[0-9]+'), ('session_id', r'\$[0-9]+')]
        ):
            raise MapError('workspace creator returned an invalid result')
        target = packet['session_id'] + ':' + packet['window_id'] + '.' + packet['pane_id']
        identity = tmux('display-message', '-p', '-t', target, '#{session_id}:#{window_id}:#{pane_id}')
        if identity != packet['session_id'] + ':' + packet['window_id'] + ':' + packet['pane_id']:
            raise MapError('created pane moved or closed')
        observed = creation_source(tmux('display-message', '-p', '-t', target, '#{pane_current_path}'))
        if observed['root'] != plan['directory'] or observed['branch'] != request['branch'] or observed['head'] != plan['head'] or observed['common_dir'] != request['source']['common_dir']:
            raise MapError('created pane does not match the planned Git worktree and branch')
        if client:
            if client not in tmux('list-clients', '-F', '#{client_name}').splitlines():
                raise MapError('originating client detached before focus')
            tmux('select-pane', '-t', target)
            tmux('switch-client', '-c', client, '-t', packet['session_id'] + ':' + packet['window_id'])
        return dict(schema=CREATE_RESULT, pane_id=packet['pane_id'], session_id=packet['session_id'],
                    window_id=packet['window_id'], directory=plan['directory'],
                    branch=request['branch'], head=observed['head'])
    except (MapError, OSError, KeyboardInterrupt) as exc:
        reason = 'interrupted' if isinstance(exc, KeyboardInterrupt) else clean(str(exc))
        raise MapError('creation may have changed ' + clean(plan['directory']) +
                       '; inspect it before retrying: ' + reason) from exc


def creation_summary(preview: Dict) -> str:
    request = preview['request']
    return '\n'.join(['Repository: ' + request['source']['root'],
                      'Source commit: ' + request['source']['head'], 'Branch: ' + request['branch'],
                      'Planned commit: ' + preview['plan']['head'],
                      'Destination: ' + preview['plan']['directory'],
                      'Adapter invocation: ' + json.dumps(preview['creator']), 'Tool-reported plan:'] +
                     ['  ' + step for step in preview['plan']['steps']] + ['Plan digest: ' + preview['digest']])


def interactive_creation(report: Dict, row: Dict, client: Optional[str]) -> Optional[Dict]:
    creation_command()
    directory = selected_directory(report, row)
    current = git_observation(directory)
    if not row['git'] or not current or any(current[field] != row['git'][field] for field in ('root', 'git_dir')):
        raise MapError('selected checkout changed or is not a Git worktree; reopen the map')
    try:
        print('\nCreate a workspace from ' + clean(current['root']), flush=True)
        branch = input('Branch (blank cancels): ').strip()
        if not branch:
            return None
        destination = input('Destination (blank uses tool default): ').strip() or None
        preview = creation_plan(directory, branch, destination, client)
        print(creation_summary(preview), flush=True)
        if input('Create workspace? [y/N] ').strip().lower() != 'y':
            return None
        selected_directory(report, row)
    except (EOFError, KeyboardInterrupt):
        return None
    return creation_apply(preview, preview['digest'])


def pick(report: Dict, client: Optional[str]) -> str:
    fzf = shutil.which("fzf")
    if not fzf:
        raise MapError("pick requires optional fzf; use list for the standalone text view")
    rows = {"\t".join([r["pane_id"], r["session_id"], r["window_id"], row_label(r)]): r for r in report["panes"]}
    if not rows:
        return "No panes available"
    env = dict(os.environ, FZF_DEFAULT_OPTS="")
    env.pop("FZF_DEFAULT_OPTS_FILE", None)
    preview = shlex.quote(shutil.which("tmux") or "tmux") + " display-message -p -t {1} 'Window: #{session_name}:#{window_name}\nDirectory: #{pane_current_path}\nCommand: #{pane_current_command}'"
    query = ""
    focus = None
    contents = "\n".join(rows) + "\n"
    matching = ["--delimiter=\t", "--with-nth=4..", "--no-multi", "--sort"]
    notice = "SHARED: registered agents in one checkout"
    while True:
        header = ("Enter: jump | Alt-v: review | Alt-h: handoff | Alt-r: resources\n"
                  "Alt-n: create | Alt-x: close workspace | Esc: exit\n" + notice)
        position = []
        if focus:
            # Ask the same matcher for the highlighted row's rank, preserving
            # both the query and selection when returning from a view.
            matches = subprocess.run([fzf, *matching, "--filter=" + query], input=contents,
                                     text=True, stdout=subprocess.PIPE, env=env).stdout.splitlines()
            if focus in matches:
                position = ["--bind=start:pos(" + str(matches.index(focus) + 1) + ")"]
        result = subprocess.run([fzf, *matching, *position, "--sync", "--layout=reverse",
                                 "--prompt=workspace> ", "--header=" + header, "--print-query",
                                 "--expect=" + ",".join([*VIEWS, 'alt-n', 'alt-x']), "--query=" + query,
                                 "--preview", preview, "--preview-window=down:30%:wrap"],
                                input=contents, text=True, stdout=subprocess.PIPE, env=env)
        if result.returncode in (1, 130):
            return "Picker closed"
        parts = result.stdout.removesuffix("\n").split("\n")
        # fzf --filter prints query and row without an expect-key line.
        if len(parts) == 2:
            query, selected = parts
            key = ""
        elif len(parts) == 3:
            query, key, selected = parts
        else:
            raise MapError("picker returned an invalid selection")
        row = rows.get(selected)
        if result.returncode or row is None or key not in ("", *VIEWS, 'alt-n', 'alt-x'):
            raise MapError("picker returned an invalid selection")
        if not key:
            break
        focus = selected
        try:
            if key == 'alt-n':
                created = interactive_creation(report, row, client)
                if created:
                    return 'Created workspace: ' + created['directory'] + ' (pane ' + created['pane_id'] + ')'
                notice = 'Workspace creation cancelled; choose a workspace or another view'
            elif key == 'alt-x':
                import workspace_close
                closed = workspace_close.interactive(report, row, client)
                if closed:
                    return 'Closed workspace session: ' + closed['session_id']
                notice = 'Workspace closure cancelled; choose a workspace or another view'
            else:
                open_view(report, row, key)
                notice = VIEWS[key][0] + " closed; choose a workspace or another view"
        except (MapError, OSError) as exc:
            notice = clean(str(exc))
    expected = row["session_id"] + ":" + row["window_id"]
    if tmux("display-message", "-p", "-t", row["pane_id"], "#{session_id}:#{window_id}") != expected:
        raise MapError("pane moved or closed; pick again")
    tmux("select-pane", "-t", row["pane_id"])
    if client:
        tmux("switch-client", "-c", client, "-t", expected)
    elif os.environ.get("TMUX"):
        tmux("switch-client", "-t", expected)
    else:
        result = subprocess.run(["tmux", "attach-session", "-t", expected])
        if result.returncode:
            raise MapError("tmux attachment failed")
    return f'Selected pane: {row["pane_id"]}'


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="workspace-map", description="Map live tmux panes to agent metadata and exact Git checkouts.")
    parser.add_argument("command", nargs="?", choices=("list", "pick", "create", "close", "popup"), default="list")
    parser.add_argument("--json", action="store_true", help="Print the versioned map report")
    parser.add_argument("--session", help="Restrict to an exact session name")
    parser.add_argument("--client", help="Tmux client for picker navigation")
    parser.add_argument("--no-agent-status", action="store_true", help="Disable optional Agent Status metadata")
    parser.add_argument("--provider-command", action="append", default=[], metavar="ARGV_JSON",
                        help="Explicit metadata command as a JSON argument array; repeatable")
    parser.add_argument('--directory', help='Source checkout for workspace creation')
    parser.add_argument('--branch', help='Branch for the created workspace')
    parser.add_argument('--destination', help='Requested destination; otherwise the creator chooses')
    parser.add_argument('--creator-command', help='Explicit creation adapter as a JSON argument array')
    parser.add_argument('--pane', help='Stable pane ID for workspace closure')
    parser.add_argument('--mode', choices=('session', 'remove'), help='Close the session or also remove its worktree')
    parser.add_argument('--closer-command', help='Explicit closure adapter as a JSON argument array')
    parser.add_argument('--apply', action='store_true', help='Apply the reviewed creation or closure plan')
    parser.add_argument('--expect-plan', help='Required preview digest when applying a plan')
    args = parser.parse_args(argv)
    if args.json and args.command in ('pick', 'popup'):
        parser.error('--json is available with list, create, or close')
    if args.command != 'close' and any((args.pane, args.mode, args.closer_command)):
        parser.error('closure arguments require the close command')
    if args.command == 'create':
        if not args.directory or not args.branch or (args.apply and not args.expect_plan):
            parser.error('create requires --directory and --branch; --apply also requires --expect-plan')
    elif args.command == 'close':
        if not args.pane or not args.mode or (args.apply and not args.expect_plan):
            parser.error('close requires --pane and --mode; --apply also requires --expect-plan')
        if any((args.directory, args.branch, args.destination, args.creator_command)):
            parser.error('creation arguments require the create command')
    elif args.command == 'popup':
        if not args.client or not args.directory or any((args.branch, args.destination, args.creator_command, args.apply, args.expect_plan)):
            parser.error('popup requires only --client and --directory')
    elif any((args.directory, args.branch, args.destination, args.creator_command, args.apply, args.expect_plan)):
        parser.error('creation arguments require the create command')
    try:
        if args.command == 'close':
            import workspace_close
            session_id = workspace_close.session_target(args.session) if args.session else None
            preview = workspace_close.prepare(args.pane, args.mode, args.client, args.closer_command, session_id)
            if args.apply:
                result = workspace_close.apply(preview, args.expect_plan, args.closer_command)
                print(json.dumps(result) if args.json else 'Closed workspace session: ' + result['session_id'])
            else:
                print(json.dumps(preview) if args.json else workspace_close.summary(preview))
            return 0
        if args.command == 'popup':
            launcher = str(Path(__file__).resolve().with_name('workspace-map'))
            command = shlex.join([launcher, 'pick', '--client', args.client])
            return subprocess.run(['tmux', 'display-popup', '-E', '-c', args.client,
                                   '-d', args.directory.replace('#', '##'), '-w', '90%', '-h', '85%', command]).returncode
        if args.command == 'create':
            preview = creation_plan(args.directory, args.branch, args.destination, args.client, args.creator_command)
            if args.apply:
                result = creation_apply(preview, args.expect_plan, args.creator_command)
                print(json.dumps(result) if args.json else 'Created workspace: ' + result['directory'] + ' (pane ' + result['pane_id'] + ')')
            else:
                print(json.dumps(preview) if args.json else creation_summary(preview))
            return 0
        report = collect(args.provider_command, not args.no_agent_status, args.session)
        if args.command == "pick":
            for warning in report["warnings"]:
                print("warning: " + clean(warning), file=sys.stderr)
            print(pick(report, args.client))
        elif args.json:
            print(json.dumps(report, ensure_ascii=True))
        else:
            print("\n".join(row_label(row) for row in report["panes"]) or "No panes available")
            for warning in report["warnings"]:
                print("warning: " + clean(warning))
        return 0
    except (MapError, OSError) as exc:
        print("workspace map: " + clean(str(exc)))
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    # Closure shares this module's runner and exception contract when launched
    # directly, rather than importing a second copy under its module name.
    sys.modules['workspace_map'] = sys.modules[__name__]
    raise SystemExit(main())
