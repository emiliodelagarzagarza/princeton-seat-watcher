#!/bin/bash
# Install (or reinstall) the watcher as a per-user LaunchAgent so it starts at login and restarts if it dies.
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL="local.princeton-seat-watcher"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

if [ ! -f "$PROJECT_DIR/config.json" ]; then
  echo "config.json not found. Run:  cp config.example.json config.json  and edit it first." >&2
  exit 1
fi

mkdir -p "$HOME/Library/LaunchAgents" "$PROJECT_DIR/logs"
python3 - "$PROJECT_DIR" "$DEST" "$LABEL" <<'PY'
import sys
from xml.sax.saxutils import escape
proj, dest, label = sys.argv[1:4]
with open("%s/launchd/%s.plist" % (proj, label)) as f:
    src = f.read()
with open(dest, "w") as f:
    f.write(src.replace("__PROJECT_DIR__", escape(proj)))
PY
plutil -lint "$DEST"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
# bootout returns before the old process is gone, and bootstrap fails while it lingers
for _ in $(seq 30); do
  launchctl print "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || break
  sleep 1
done
launchctl enable "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"
launchctl kickstart -k "gui/$(id -u)/$LABEL"
sleep 2
launchctl print "gui/$(id -u)/$LABEL" | grep -E 'state|pid|last exit' | head -5
echo "Installed $DEST"
echo "Your dashboard: http://localhost:$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("web_port", 8274))' "$PROJECT_DIR/config.json")"
echo "Logs: $PROJECT_DIR/logs/watcher.log   Status: python3 $PROJECT_DIR/watcher.py --status"
