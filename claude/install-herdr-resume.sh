#!/bin/bash
# Install the Herdr resume hook for Claude Code:
#   1. copy claude/.claude/hooks/herdr-resume.py to ~/.claude/hooks/
#   2. register it as a SessionStart hook in ~/.claude/settings.json
#
# The hook is copied, not stowed: ~/.claude is Claude Code's own data folder, and
# stowing into it risks folding the whole folder into this repo.
# settings.json is not tracked here either: Claude Code, Herdr mods and plugins
# all edit it live. This script only adds its one entry, and adds it once.
set -euo pipefail
DOTFILES_DIR=$(cd "$(dirname "$0")/.." && pwd)
SRC="$DOTFILES_DIR/claude/.claude/hooks/herdr-resume.py"
DEST_DIR="$HOME/.claude/hooks"
DEST="$DEST_DIR/herdr-resume.py"
SETTINGS="$HOME/.claude/settings.json"

mkdir -p "$DEST_DIR"
install -m 755 "$SRC" "$DEST"

/usr/bin/python3 - "$SETTINGS" "$DEST" <<'PY'
import json, os, sys, tempfile

settings_path, hook_path = sys.argv[1], sys.argv[2]
command = f"/usr/bin/python3 '{hook_path}'"

try:
    with open(settings_path) as f:
        settings = json.load(f)
except FileNotFoundError:
    settings = {}

groups = settings.setdefault("hooks", {}).setdefault("SessionStart", [])
if any(h.get("command") == command for g in groups for h in g.get("hooks", [])):
    print("    herdr-resume hook already registered")
    sys.exit(0)

groups.append({
    "matcher": "^(startup|resume|clear|compact|fork)$",
    "hooks": [{"type": "command", "command": command, "timeout": 10}],
})

d = os.path.dirname(settings_path) or "."
fd, tmp = tempfile.mkstemp(dir=d, prefix=".settings.", suffix=".json")
with os.fdopen(fd, "w") as f:
    json.dump(settings, f, indent=2, ensure_ascii=False)
    f.write("\n")
if os.path.exists(settings_path):
    os.chmod(tmp, os.stat(settings_path).st_mode & 0o777)
os.replace(tmp, settings_path)
print("    herdr-resume hook registered in settings.json")
PY
