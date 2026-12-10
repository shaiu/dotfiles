#!/bin/bash
# Install the Herdr sub-agents hook for Claude Code:
#   1. copy claude/.claude/hooks/claude-subagents.py to ~/.claude/hooks/
#   2. register it for SubagentStart, SubagentStop, SessionStart and SessionEnd in ~/.claude/settings.json
#
# Copied, not stowed, and settings.json edited in place, for the same reasons as install-herdr-resume.sh.
# Each event gets its one entry, once.
set -euo pipefail
DOTFILES_DIR=$(cd "$(dirname "$0")/.." && pwd)
SRC="$DOTFILES_DIR/claude/.claude/hooks/claude-subagents.py"
DEST_DIR="$HOME/.claude/hooks"
DEST="$DEST_DIR/claude-subagents.py"
SETTINGS="$HOME/.claude/settings.json"

mkdir -p "$DEST_DIR"
install -m 755 "$SRC" "$DEST"

/usr/bin/python3 - "$SETTINGS" "$DEST" <<'PY'
import json, os, sys, tempfile

settings_path, hook_path = sys.argv[1], sys.argv[2]
command = f"/usr/bin/python3 '{hook_path}'"
events = {
    "SubagentStart": None,
    "SubagentStop": None,
    "SessionStart": "^(startup|resume)$",
    "SessionEnd": None,
}

try:
    with open(settings_path) as f:
        settings = json.load(f)
except FileNotFoundError:
    settings = {}

hooks = settings.setdefault("hooks", {})
added = []
for event, matcher in events.items():
    groups = hooks.setdefault(event, [])
    if any(h.get("command") == command for g in groups for h in g.get("hooks", [])):
        continue
    group = {"hooks": [{"type": "command", "command": command, "timeout": 10}]}
    if matcher:
        group = {"matcher": matcher, **group}
    groups.append(group)
    added.append(event)

if not added:
    print("    claude-subagents hook already registered")
    sys.exit(0)

d = os.path.dirname(settings_path) or "."
fd, tmp = tempfile.mkstemp(dir=d, prefix=".settings.", suffix=".json")
with os.fdopen(fd, "w") as f:
    json.dump(settings, f, indent=2, ensure_ascii=False)
    f.write("\n")
if os.path.exists(settings_path):
    os.chmod(tmp, os.stat(settings_path).st_mode & 0o777)
os.replace(tmp, settings_path)
print("    claude-subagents hook registered for " + ", ".join(added))
PY
