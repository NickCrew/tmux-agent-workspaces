# Workspace creation adapters

Creation is optional. Configure `@agent-workspaces-creator-command` as a JSON
argument array with an absolute executable path, or pass `--creator-command` to
`create`. The selected tool owns worktree placement, branch policy, and session
creation. Metadata providers cannot select this command.

In the picker, Alt+n uses the highlighted checkout. Enter a branch and an
optional destination, review the plan, then answer `y` to create. A blank branch,
`n`, EOF, or Ctrl+C before execution returns to the same query and highlighted
row. A missing creator leaves ordinary navigation and companion views available.

## Invocation and bounds

The command reads one JSON request on stdin and writes one JSON response on
stdout. Arguments are literal, with no shell evaluation. Its working directory
is the selected Git root, and `TMUX` identifies the observed server. Planning has
a two-second deadline; applying has a 60-second deadline. Each request and the
combined stdout/stderr are limited to 128 KiB. Timed-out processes and children
retaining pipes are terminated as a process group. Long-running services aren't
supported adapters.

Configured tools are trusted executables. `plan` must be read-only, and `apply`
must use the exact plan supplied. The plugin can verify the resulting workspace;
it cannot prove every side effect of an arbitrary user-selected tool. Adapters
that use uncommitted files must bind and recheck those inputs themselves.

## Plan request: `tmux-agent-workspaces/create-request/1`

```json
{
  "schema": "tmux-agent-workspaces/create-request/1",
  "action": "plan",
  "source": {
    "root": "/work/project",
    "git_dir": "/work/project/.git",
    "common_dir": "/work/project/.git",
    "head": "0123456789012345678901234567890123456789",
    "branch": "main"
  },
  "branch": "feature/task",
  "destination": null,
  "socket_path": "/path/to/tmux/socket",
  "client": "/dev/tty1"
}
```

The source is a fresh Git observation, including the common directory that
identifies the repository across worktrees. A null destination lets the tool
choose its own convention. A requested destination is canonical and absolute.
Creation requires a source commit, a valid Git branch name, and the current tmux
server. The optional client is chosen by the caller, never by the adapter.

## Plan response: `tmux-agent-workspaces/create-plan/1`

```json
{
  "schema": "tmux-agent-workspaces/create-plan/1",
  "directory": "/work/project/.worktrees/task",
  "head": "0123456789012345678901234567890123456789",
  "steps": ["Create the Git worktree", "Create a detached tmux session"],
  "data": {"tool_handle": "optional opaque data"}
}
```

`directory` must be an unused absolute path, including no existing dangling
symlink at that path. It must match an explicitly requested destination. `head`
is a full lowercase 40- or 64-character commit ID present in the selected
repository. `steps` contains 1 through 16 printable strings, at most 4096
characters each. These are tool-reported preview steps, not commands executed
by the plugin. `data` is optional JSON passed back unchanged. Executable fields
in a response are ignored.

The preview displays source and planned commits, branch, destination, the
configured adapter argv, and the reported steps. Its digest binds the command,
request, and normalized plan. Source root, Git directory, branch, HEAD, server,
client availability, and destination are rechecked immediately before apply.
The plugin doesn't lock Git against unrelated writers.

## Apply and result

Apply sends the same request with `action: "apply"` and the normalized plan in
`plan`. The adapter returns:

```json
{
  "schema": "tmux-agent-workspaces/create-result/1",
  "session_id": "$2",
  "window_id": "@3",
  "pane_id": "%4"
}
```

The plugin independently checks these live IDs on the original server. The
pane's checkout must match the planned directory, branch, commit, and source
repository's common Git directory. A valid result switches only the originating
client. Active pane/window state is shared by clients in the destination session,
as with ordinary tmux navigation. The CLI leaves focus alone when `--client` is omitted. Its success
report adds the verified directory, branch, and commit.

Apply errors, timeouts, interrupted execution, and invalid results can leave
created files or sessions behind. The map reports the destination for inspection,
keeps navigation available, and doesn't retry or delete anything automatically.

## Command-line preview and apply

```bash
./scripts/workspace-map create --directory /work/project --branch feature/task
./scripts/workspace-map create --directory /work/project --branch feature/task \
  --apply --expect-plan DIGEST_FROM_PREVIEW
```

`--json` returns `tmux-agent-workspaces/create-preview/1`, including the digest,
or the verified result after apply. Applying recomputes the preview and requires
the supplied digest to match, so a CLI adapter should return a stable plan for
unchanged inputs. No approval file or registry is added.

## Included Git/tmux example

The [example adapter](../examples/git-worktree-tmux.py) uses only Python's
standard library, Git, and tmux. Opt into it explicitly with absolute paths:

```tmux
set -g @agent-workspaces-creator-command '["/absolute/path/to/python3", "/path/to/tmux-agent-workspaces/examples/git-worktree-tmux.py"]'
```

Its default destination is `.worktrees/<branch-label>` under the first non-bare
checkout reported by Git. Slashes and other punctuation become hyphens in the
label. It uses the recorded `origin/HEAD` when available, otherwise the selected
source commit; both the chosen commit and commands appear in the preview. It
creates a new branch, refuses an occupied destination, and never fetches.

The detached session has a path-derived suffix and an explicit `TMUX_SESSION`
environment value for tools such as Stagehand. It starts `/bin/sh`. If session
creation fails after Git succeeds, the new checkout remains available for
inspection. Replace the adapter to use other worktree/session tools or policies.
