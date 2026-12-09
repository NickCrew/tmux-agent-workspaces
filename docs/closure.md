# Close a workspace

Press **Alt+x** on a selected workspace. Choose `s` to close its tmux session
while keeping the checkout, or `r` to also remove the Git worktree. Read the
session, branch, changes, process observations, client destination, and adapter
steps. Type `close` to confirm. Enter, EOF, or Ctrl+C before execution returns to
the same map query and selection.

Closure is disabled until you configure a trusted command. The example uses
the bundled checks and existing Git, ps, and tmux tools:

```tmux
set -g @agent-workspaces-closer-command '["/absolute/path/to/python3", "/path/to/tmux-agent-workspaces/examples/close-worktree-tmux.py"]'
```

The action closes the **whole selected session**, including its windows and
panes. It keeps the local branch. Session-only closure keeps tracked,
untracked, and ignored files on disk, including unpushed work. No agent history,
resume registry, or recovery checkpoint is deleted. Restoring an older recovery
checkpoint can therefore recreate a closed session.

## What blocks closure

Both modes require a readable Git checkout with a commit and verified idle
shells in every selected-session pane. A child process, editor, agent, dead or
unreadable process identity, mixed checkouts, or windows linked into another
session blocks execution. Run the command from the popup or another session;
running it as a child of the target shell also counts as active work.

Another attached client blocks closure. If the originating client is attached
to the target session, the plan names an existing session to move it to first.
Other clients aren't moved. The last session is retained rather than shutting
down the server. Closing a session doesn't select a pane or window in the
destination session.

Worktree removal also requires:

- A registered, unlocked linked worktree. The primary checkout is protected.
- No tracked changes, untracked files, or ignored files. This includes local
  environment files and build output; remove or move them yourself first.
- All HEAD commits reachable from locally recorded remote-tracking refs.
  Missing remote evidence blocks removal. No fetch runs, so this reports local
  evidence rather than verifying the current remote or whether an MR merged.
- No detached HEAD, Git operation in progress, submodules, or index entries
  marked assume-unchanged or skip-worktree.
- No pane in another session located in the worktree or beneath it.

There is no force option. Shell variables, unsent terminal input, and detached
or external processes aren't saved or fully observable. Process identities use
ps start times with one-second resolution. Checks and mutations aren't atomic;
avoid concurrent work during confirmation. These checks don't establish global
filesystem ownership.

## Command-line preview and apply

Use stable pane IDs. Specify `--session NAME` when a pane appears through linked
windows in more than one session; the preview still reports the blocking link.

```bash
./scripts/workspace-map close --pane %12 --mode session
./scripts/workspace-map close --pane %12 --mode remove --json
./scripts/workspace-map close --pane %12 --mode remove \
  --apply --expect-plan DIGEST_FROM_PREVIEW
```

`--closer-command ARGV_JSON` explicitly overrides the tmux option. `--client`
identifies the originating client when a move is necessary. Without it, any
attached client on the target blocks closure.

Apply obtains a new preview and requires the exact reviewed digest, then
rechecks the tool, server identity, session/pane identities, Git observations,
process identities, and client destinations. A blocked preview is useful output,
but apply returns failure without invoking the mutation. After an adapter
succeeds, the plugin checks session/pane absence, root-process termination,
worktree retention or removal, branch retention, and client destinations.

The example moves the originating client when required, closes the session,
then runs `git worktree remove` without force. If the final step fails, the
session can already be closed while the worktree remains. Timeouts, malformed
results, interrupted applies, or failed postconditions report possible partial
changes. Inspect both before retrying; there is no automatic retry, rollback,
recursive deletion, or branch deletion.

## Bring your own closure tool

The option is a JSON argv array with an absolute executable. Commands are run
literally, without shell evaluation or repository-discovered configuration.
Metadata providers and adapter responses cannot select the executable. Trusted
adapters can run their own code; the plugin doesn't sandbox them.

The tool reads one request on stdin and writes one JSON object to stdout.
Requests and combined stdout/stderr are limited to 128 KiB. Plan has a ten-second
limit and apply has a sixty-second limit. A timeout cleans up the adapter's own
process group, but cannot undo effects already performed. The observed server is
pinned in `TMUX`; apply runs outside the directory being removed.

Both requests have schema `tmux-agent-workspaces/close-request/1`, `action`
(`plan` or `apply`), `mode` (`session` or `remove`), `client` (string or null),
and `observation`. Observations contain the selected `target`, all session
`panes`, pane `processes`, `git`, `other_worktree_panes`, attached `clients`,
optional `fallback`, server socket/PID/start identity, and `blockers`. The JSON
preview exposes those fields for adapter authors; paths and IDs are data.

Plan must be read-only. Return:

```json
{
  "schema": "tmux-agent-workspaces/close-plan/1",
  "steps": ["Close the selected session, retaining its branch"],
  "data": null
}
```

`steps` contains one to sixteen printable strings, each at most 4096 characters.
Optional `data` is opaque JSON. Apply receives that normalized object as `plan`.
The preview schema is `tmux-agent-workspaces/close-preview/1`; its digest covers
the trusted argv, request, and plan. Native blockers cannot be cleared by a
response. The example also rechecks the full observation before its first write.

Return `tmux-agent-workspaces/close-result/1` after execution, with `closed: true`
and `removed: true` only for remove mode (`false` for session mode). A success
report alone isn't sufficient; the plugin observes the planned postconditions.
Custom tools must honor the same target and retention contract. Creation and
closure have separate options, so users can install either feature independently.
