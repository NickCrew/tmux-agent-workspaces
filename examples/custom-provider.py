#!/usr/bin/env python3
"""An explicit example adapter, not an automatically discovered integration."""
import json
import sys

request = json.load(sys.stdin)
if request.get("schema") != "tmux-agent-workspaces/request/1":
    raise SystemExit("unsupported request schema")
# Demonstrate the contract on the first pane without installing agent hooks.
panes = request["panes"][:1]
print(json.dumps({"schema": "tmux-agent-workspaces/provider/1", "panes": [
    {"pane_id": pane["pane_id"], "provider": "my-tool", "task": "Example task", "attention": "working"}
    for pane in panes
]}))
