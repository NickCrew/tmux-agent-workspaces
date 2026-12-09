# Contributing

## Profile and distribution

This is a plugin/local tool distributed as a TPM source checkout. Consumers can
pin a Git ref. There is no package registry, runtime package manager, build
artifact, or background service. Automatic semantic versions and a changelog
are deferred until consumers need release tags; source commits and merge
requests identify this first slice. This follows the existing tmux collection's
source-ref distribution pattern rather than adding a release engine to a plugin.

The private engineering baseline applies to project settings, Conventional
Commits, scoped merge requests, and evidence. The source-ref distribution
exception is maintained with this repository by @nick.ferguson; explicit demand
for version-pinned releases is the condition for adding automatic tags.

## Local gate

Mise pins Python 3.13.11 for development. Python 3.9 is the runtime floor.
`install` checks the interpreter; there are no Python dependencies to install.

```bash
mise trust
mise run install
mise run check
```

The gate checks shell syntax and ShellCheck, compiles Python, validates local
Markdown links, runs unit/private-tmux tests, and checks whitespace. CI uses the
same commands and a separate Python 3.9 unit check. Git, tmux, ShellCheck, and
optional fzf are host tools. CI installs them; the runtime CLI does not install
anything. `mise run clean` removes only known Python bytecode directories.

## Boundaries

Keep providers optional, bounded, and explicit. Observation and metadata
providers read existing workspaces. Creation runs only a separately configured
adapter after a reviewed plan is confirmed. The map doesn't send service input,
launch an agent, or invent missing task state.
Provider metadata cannot replace live tmux identities or Git observations.
Configure commands at the user/tmux level, never by discovering executable
configuration in a repository. Do not take over status formats or global hooks.
Keys remain unbound unless configured.

A behavioral change needs focused tests and a real private tmux pass. Provider
changes need standalone, companion-metadata, and custom-script coverage. Keep
the [contract](docs/providers.md), [test guide](tests/README.md), and README
current. Creation changes also update the [creation contract](docs/creation.md)
and preserve cancellation, stale-plan rejection, and client-specific focus.
Closure changes update the [closure contract](docs/closure.md), retain the branch,
and exercise refusal and partial-failure paths on a private server. Keep its
command separate from creation and metadata providers; no force removal.
Use the collection roadmap for sequence and scope rather than creating
a second roadmap in this repository.

## Delivery

Start task branches from `master` in `.worktrees/`. Use the installed Git Fence
preview/expected-tree workflow for scoped commits. Open a draft MR while work or
verification is incomplete. Use a Conventional Commit title; require passing CI
and resolved discussions before squash merging. Preserve unrelated work.
