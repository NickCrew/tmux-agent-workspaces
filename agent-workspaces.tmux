#!/usr/bin/env bash
# Export the command; a key belongs to the user until explicitly configured.
set -euo pipefail
current_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
command_path="$current_dir/scripts/workspace-map"
tmux set-option -g @agent_workspaces_command "$command_path"
key=$(tmux show-option -gqv @agent-workspaces-key)
if [[ -n "$key" ]]; then
	printf -v launcher '%q' "$command_path"
	launcher=${launcher//\#/##}
	# run-shell expands the originating context; popup shell commands don't.
	tmux bind-key -N 'Browse agent workspaces' "$key" run-shell -b \
	  "$launcher popup --client #{q:client_name} --directory #{q:pane_current_path}"
fi
