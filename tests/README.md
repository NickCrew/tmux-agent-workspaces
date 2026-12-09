# Tests

Run `mise run check`, or `python3 -m unittest discover -s tests -p 'test_*.py'`.
The suite requires no agent CLI, credentials, companion plugin, or Python test
framework.

`test_workspace_actions.py` covers optional exported/TPM command paths and
literal arguments, missing executables, relative-path refusal, and navigation
after an unavailable view. Native private-server tests open all three views
from a nonfirst selected row, retain the query/highlight across returns, and
preserve pane processes and a second client's session. They recheck availability
after a command is removed and show a failing tool's status in the picker.
Stale server, pane, directory, and checkout identities cannot launch a view;
linked windows retain their selected session appearance. Fixture directories
and executables contain quotes, shell punctuation, and tmux format syntax.
The tests use fixture views and an isolated plugin directory, with no installed
companion requirement, browser, provider call, or real agent resume.
A separate local manual pass opened all three installed companion views on a
private server and returned to the map with the pane processes/focus preserved.
That pass left check and handoff providers unconfigured and launched no agent.

`test_workspace_map.py` verifies provider contracts, protected base fields,
linked-pane enrichment, stale records, terminal-control sanitizing, malformed
packets, executable failures, bounded output/time, and missing optional tools.
Label coverage exercises explicit-task precedence, provider-qualified registry
identity, disabled integration, missing/corrupt/incompatible/locked databases,
custom overrides and clearing, terminal-control sanitizing, and unchanged
registry bytes with no new files. Registry assertions also work without Git and
distinguish registry diagnostics from other optional-tool warnings.

`test_integration.py` uses private tmux servers and throwaway Git checkouts under
`~/tmp`. It covers standalone Git state, unborn branches, Agent Status metadata,
shared checkout detection, separate worktrees, registry-name refresh after
rename, live labels for archived conversations, explicit tasks, forgotten-name
removal, a custom provider script, broken configured integrations, repeatable
plugin loading, opt-in keys, client-aware
navigation, and cancellation without focus changes. The optional fzf case skips
when fzf is absent; CI installs it.

Agent Status integration tests set the documented pane metadata directly and
create a synthetic SQLite registry under the test's temporary directory. They
prove compatibility with that data shape, not that a provider's live hooks ran.
The normal workspace demo can inspect already-registered panes without changing
those hooks. Tests do not generate live model requests or edit a user's tmux
configuration.

`test_workspace_creation.py` covers explicit command selection, literal argv,
malformed plans, unused destinations including broken symlinks, plan digests,
source/creator/path drift, and primary-checkout/default-branch placement. Native
tests run the real Git/tmux example: preview leaves worktrees and panes intact;
apply creates the requested worktree and session with literal special-character
paths and `TMUX_SESSION`. A two-client popup pass cancels, returns to the same
selection, then creates and focuses the result while the observer and existing
pane processes remain unchanged. The popup launcher resolves the originating
client before opening the picker, rather than passing a literal tmux format.

`test_workspace_closure.py` exercises the optional closure command, plan digests,
and incomplete CLI requests. Native tests preview without mutation, close a
session while retaining changes, and remove a clean linked worktree while
retaining its branch and other panes. Refusal cases cover active/background
processes, state/tool drift, ignored and untracked files, unrecorded commits,
missing remote evidence, primary or locked worktrees, Git operations, hidden
index flags, linked windows, mixed checkouts, and the last session. Broken tools
and false success reports leave visible errors without automatic retries.
Two-client checks preserve the observer while moving the originating client.
A real popup cancels to the same query, then removes its own current workspace.
All fixtures live under `~/tmp`; no real project, user session, or agent is closed.
Linux CI installs procps for the native process checks; closure refuses to run
when ps is unavailable rather than treating missing process evidence as idle.
