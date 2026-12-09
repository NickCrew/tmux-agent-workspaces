# Workspace metadata providers

The map is useful without a provider. Adapters enrich live rows with metadata
from tools a user already has; they do not own pane locations or Git state.

## Invocation

Pass `--provider-command ARGV_JSON` for each command, or set the global tmux
option `@agent-workspaces-providers` to an array of argument arrays. Configured
commands run first, followed by command-line commands, with a maximum of 16.
An argument array contains 1 through 32 non-empty strings, each up to 4096
characters. Use an absolute executable path for bindings used across projects.
The working directory is the caller's directory, which a popup borrows from its
originating pane. Arguments are never interpreted as a shell command string.

Each command reads one JSON request from stdin and writes one JSON response to
stdout. Its time budget is two seconds. Combined stdout/stderr and the input
request are limited to 128 KiB. Unfinished adapters are terminated in their own
process group after a timeout or output-limit failure. Raw stderr is not
included in diagnostics. A background service is not a supported adapter shape.

## Built-in Agent Status metadata

The optional built-in adapter reads live pane options from the selected tmux
server. It uses `@agent_kind`, `@agent_session_id`, and `@agent_pane_alert` for
agent identity and attention. For task labels, `@agent_task` wins over the
conversation name in Agent Status's existing registry, keyed by provider and
conversation ID. As in the attention queue, conversation IDs are lowercased
for lookup. The map never infers task labels from a pane title or directory.

Registry names are read only when a pane has a conversation ID and no explicit
task. The lookup uses `AGENT_RESUME_STATE_DIR`, otherwise
`$XDG_STATE_HOME/tmux-agent-status/resume`, falling back to
`~/.local/state/tmux-agent-status/resume`. It opens `sessions.sqlite3` in SQLite
read-only mode and reads `provider`, `id`, and `label` from `sessions`. It does
not import a companion plugin or create/migrate state. Lock waits are limited
to 0.1 seconds; a progress handler interrupts long queries after a 0.2-second
budget. Registry errors retain the base map and add a diagnostic. A missing
registry is normal and leaves task labels unknown.

Renames appear on the next map invocation. Archive choices affect retained
conversation lists, not names on live panes. Forgetting a registry entry removes
its fallback name, while an explicit live task still takes precedence.
`--no-agent-status` or `@agent-workspaces-agent-status 'off'` disables these
pane metadata and registry reads together. Configured custom adapters remain
independent and run after built-in enrichment, so they can override or clear a
shared name with `task: null`.

## Request: `tmux-agent-workspaces/request/1`

```json
{
  "schema": "tmux-agent-workspaces/request/1",
  "socket_path": "/path/to/the/active/tmux/socket",
  "panes": [
    {
      "pane_id": "%3",
      "session_id": "$1",
      "window_id": "@2",
      "session": "work",
      "window": "api",
      "index": "1",
      "directory": "/work/project",
      "command": "codex",
      "title": "terminal title",
      "provider": null,
      "conversation_id": null,
      "task": null,
      "attention": null,
      "sources": [],
      "git": {
        "root": "/work/project",
        "git_dir": "/work/project/.git",
        "branch": "feature",
        "head": "observed-commit-id",
        "dirty": true
      }
    }
  ]
}
```

`git` is null when Git is absent, unavailable, or the directory is not a
checkout. Unborn branches have a null head; detached checkouts have a null
branch. A title is only a title, not an inferred task. Optional metadata may
already contain observations from Agent Status, a direct program name, or an
earlier configured provider. No terminal scrollback or transcript is supplied.

Pane IDs are scoped to this live tmux server. Map provider results to the
request inventory rather than reusing IDs from a different socket or old run.

## Response: `tmux-agent-workspaces/provider/1`

```json
{
  "schema": "tmux-agent-workspaces/provider/1",
  "panes": [
    {
      "pane_id": "%3",
      "provider": "my-agent-tool",
      "conversation_id": "my-tool-session-id",
      "task": "Fix the API timeout",
      "attention": "blocked"
    }
  ]
}
```

Records must have unique string pane IDs. Each metadata field is optional and
accepts a string of up to 400 characters or null. Attention accepts `blocked`,
`done`, `working`, `idle`, `unknown`, or null. Control characters are replaced
for display. Unknown fields are ignored, including attempts to replace Git or
location fields. The adapter reports observations; its assertions do not become
independent verification.

Unknown or stale pane IDs are ignored with a warning. Malformed packets are
rejected without applying any of their metadata. Each successful provider
updates only the fields it supplied; later providers take precedence, and null
explicitly clears a prior value. Source labels such as `agent-status`,
`resume-registry`, `process-name`, and `command:0` are retained. This list records
contributing sources rather than provenance for each individual field.

## Map report: `tmux-agent-workspaces/map/1`

`list --json` returns the map schema name, socket path, enriched `panes`, and
`warnings`. Each pane includes the request fields plus `shared_checkout`.
Multiple registered agent pane IDs with one canonical Git directory set this
indicator. Linked appearances of one pane are counted once.

A broken adapter, missing executable, timeout, invalid JSON, or unreadable Git
checkout produces an unknown field or diagnostic while the tmux base map stays
available. Failure to enumerate tmux itself is a command error.

The [example adapter](../examples/custom-provider.py) demonstrates the protocol
using the first pane in the supplied request. It is an example, not an installed
agent integration. Independent tools can implement the contract using any
language; no library from this repository is required.
