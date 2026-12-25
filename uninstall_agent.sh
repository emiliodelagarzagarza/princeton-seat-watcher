#!/bin/bash
# Stop the watcher and remove the LaunchAgent.
set -uo pipefail
LABEL="local.princeton-seat-watcher"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
rm -f "$DEST"
echo "Removed $LABEL"
