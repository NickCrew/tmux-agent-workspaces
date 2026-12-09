# tmux-agent-workspaces


See which terminal belongs to which checkout before switching back to an agent.
The map shows live tmux panes, exact Git worktrees, branches, dirty state, and
optional task and attention metadata. Multiple registered agent panes sharing
one checkout get a `SHARED` indicator.

The plugin works on its own. Agent Status is an optional metadata source, and a
custom command can supply the same fields. Stagehand, ThreadKeeper, and any
particular agent CLI are not required. There is no background collector or
additional Python package dependency.

## Requirements

- Python 3.9 or newer and tmux 3.2 or newer on macOS, Linux, or WSL.
- Git for checkout observations. Without it, pane navigation still works.
- fzf for the interactive picker. The text and JSON views work without it.

## Install with TPM

Add the plugin above TPM's run line, then press prefix followed by `I`:

```tmux
set -g @plugin 'NickCrew/tmux-agent-workspaces'
```

No keys are claimed by default. Choose an unused key before TPM loads:

```tmux
set -g @agent-workspaces-key 'A'
```

Prefix followed by `A` opens the workspace picker. Enter jumps to the selected
pane; Escape closes it without changing focus. The preview shows its current
window, directory, and command. Selection uses tmux IDs and the originating
client rather than names that can change while the picker is open.

### Open a view for the highlighted workspace

Inside the picker, **Alt+v** opens checkout review, **Alt+h** opens handoffs,
and **Alt+r** opens resource inspection. Exit the view with its normal `q`/Escape
to return to the map with the same query and highlighted row. Enter still jumps
to the pane. View actions don't switch panes or clients.

These actions use the optional `tmux-agent-review`, `tmux-agent-handoff`, and
`tmux-agent-resources` plugins. Each is resolved from its existing exported
command path (`@agent_review_command`, `@agent_handoff_command`, or
`@agent_resources_command`), then from `TMUX_PLUGIN_MANAGER_PATH` or
`~/.config/tmux/plugins`. Missing tools and tool failures stay visible in the
picker header; navigation remains available. No executable is discovered from
a repository or supplied by a metadata provider.

Review and handoff receive the selected pane's directory as explicit context;
resources receives its stable pane ID. The map rechecks the server, pane,
directory, and exact Git worktree before dispatch, and rejects moved, closed,
or changed workspaces. A view reads fresh data; the map retains its original
observations until you reopen it. Handoff providers decide which documents to
return for that directory, so a retained listing can still include other tasks.
Opening a handoff doesn't select a conversation or resume an agent automatically.

### Create a workspace

Press **Alt+n** on a checkout to create another workspace through your configured
tool. Enter a branch and optionally a destination, review the destination,
planned commit, adapter invocation, and tool-reported steps, then answer `y`.
The result is checked against live tmux and Git observations before focusing
your originating client. Cancellation returns to the map with its selection.

Creation is disabled until you choose an adapter. The included Git/tmux example
requires no additional packages:

```tmux
set -g @agent-workspaces-creator-command '["/absolute/path/to/python3", "/path/to/tmux-agent-workspaces/examples/git-worktree-tmux.py"]'
```

The example creates a Git worktree and detached shell session. It defaults to
the repository's `.worktrees/` directory and recorded remote default branch,
with the selected commit as the fallback. Other adapters choose their own tools
and conventions. See the [creation contract](docs/creation.md) for CLI preview
and apply, limits, partial failures, and adapter schemas.

### Close a workspace

Press **Alt+x** on a workspace, then choose session-only closure or worktree
removal. Review the whole-session plan and type `close` to confirm. The local
branch is retained. Active processes and other attached clients block closure;
removal also blocks on changes (including ignored files), commits absent from
recorded remote refs, and other panes using the worktree.

Closure is independently opt-in:

```tmux
set -g @agent-workspaces-closer-command '["/absolute/path/to/python3", "/path/to/tmux-agent-workspaces/examples/close-worktree-tmux.py"]'
```

The [closure contract](docs/closure.md) explains protected worktrees, client
movement, CLI preview/apply, process visibility limits, and partial failures.

The plugin does not change your theme, status formats, agent hooks, or shell
configuration. TPM loads one executable and exports its command path as
`@agent_workspaces_command` for custom bindings.

## Use the command directly

From a clone or the TPM directory:

```bash
./scripts/workspace-map list
./scripts/workspace-map list --json
./scripts/workspace-map list --session work
./scripts/workspace-map pick
./scripts/workspace-map create --directory /work/project --branch feature/task
./scripts/workspace-map close --pane %12 --mode session
```

Each row shows location, agent or observed command, task, branch and dirty/shared
indicators, attention, and checkout path. Unknown task and attention values stay
unknown. A `SHARED` indicator describes registered agent panes in one checkout,
not exclusive ownership or a guarantee that they are writing files.

Ordinary shell panes are included so the standalone view is useful. Linked panes
can appear under several sessions; they count once when calculating sharing.
Separate Git worktrees remain distinct even when they share a repository.

## Use your own tools

A provider is an executable command that reads a versioned JSON request from
stdin and returns metadata for known pane IDs. It can supply `provider`,
`conversation_id`, `task`, and `attention`. It cannot replace tmux locations or
Git observations.

Try the example without installing another tool:

```bash
./scripts/workspace-map list --json --no-agent-status \
  --provider-command '["python3", "examples/custom-provider.py"]'
```

Or configure commands in tmux using JSON argument arrays:

```tmux
set -g @agent-workspaces-providers '[["/path/to/my-workspace-adapter", "--metadata"]]'
```

Commands run only when the map is requested. There is no shell evaluation of
provider arguments and no discovery of executable commands from a repository.
Treat configured executables as your own trusted tools. Failed adapters leave
base rows available with a diagnostic. See the [provider contract](docs/providers.md).

## Optional Agent Status integration

When present, existing `@agent_kind`, `@agent_session_id`, and
`@agent_pane_alert` metadata enriches the rows. Task labels use `@agent_task`
first, then the registered conversation name for that provider and session ID.
This is the same precedence as Agent Status's attention queue. An explicit task
also works on a pane without an agent kind or conversation ID.

Conversation names come from Agent Status's existing `sessions.sqlite3`, using
a read-only connection. The default directory is
`$XDG_STATE_HOME/tmux-agent-status/resume`, or
`~/.local/state/tmux-agent-status/resume`; `AGENT_RESUME_STATE_DIR` overrides it.
A lookup never creates, migrates, or copies a registry. A missing registry leaves
tasks unknown; an unreadable, locked, or incompatible registry adds a warning
while live pane and Git observations remain available. Each invocation rereads
names, so renames appear on the next map without another cache or registry.

Configured workspace providers run afterward and can override or clear task
labels. No hooks are installed, and no agent provider is polled. Disable all
Agent Status metadata and registry reads with `--no-agent-status` or:

```tmux
set -g @agent-workspaces-agent-status 'off'
```

A direct `claude` or `codex` process name can also identify the observed program.
It supplies neither a conversation ID nor a task or attention state. Source
labels remain visible in JSON. The map does not infer success from terminal
output or establish that a registered agent is currently editing files.

## Development

Mise pins the Python used for development. Runtime use does not require mise.
Install mise following its [official guide](https://mise.jdx.dev/getting-started.html),
activate it in your shell, then run:

```bash
mise trust
mise run install
mise run check
```

There is no package installation or compilation step for consumers. TPM uses
the source checkout. [CONTRIBUTING.md](CONTRIBUTING.md) explains checks and the
source-ref release profile. [Documentation](docs/NAVIGATOR.md) covers the adapter
contract and tests.
