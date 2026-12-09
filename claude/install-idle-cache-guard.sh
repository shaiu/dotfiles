#!/bin/bash
# Install the idle-cache-guard hook for Claude Code:
#   1. copy claude/.claude/hooks/{idle-cache-guard,cheap-handoff}.py to ~/.claude/hooks/
#   2. copy the /cheap-handoff stub command to ~/.claude/commands/ (the hook handles it;
#      the stub only makes Claude Code accept the name)
#   3. register the guard as a UserPromptSubmit hook in ~/.claude/settings.json,
#      with a 180 s timeout because /cheap-handoff waits for a Haiku run
#
# The hook is copied, not stowed: ~/.claude is Claude Code's own data folder, and
# stowing into it risks folding the whole folder into this repo.
# settings.json is not tracked here either: Claude Code, Herdr mods and plugins
# all edit it live. This script only adds its one entry, and adds it once.
set -euo pipefail
DOTFILES_DIR=$(cd "$(dirname "$0")/.." && pwd)
SRC_DIR="$DOTFILES_DIR/claude/.claude"
DEST_DIR="$HOME/.claude/hooks"
DEST="$DEST_DIR/idle-cache-guard.py"
SETTINGS="$HOME/.claude/settings.json"

mkdir -p "$DEST_DIR" "$HOME/.claude/commands"
install -m 755 "$SRC_DIR/hooks/idle-cache-guard.py" "$DEST"
install -m 755 "$SRC_DIR/hooks/cheap-handoff.py" "$DEST_DIR/cheap-handoff.py"
install -m 644 "$SRC_DIR/commands/cheap-handoff.md" "$HOME/.claude/commands/cheap-handoff.md"

/usr/bin/python3 - "$SETTINGS" "$DEST" <<'PY'
import json, os, sys, tempfile

settings_path, hook_path = sys.argv[1], sys.argv[2]
command = f"/usr/bin/python3 '{hook_path}'"

try:
    with open(settings_path) as f:
        settings = json.load(f)
except FileNotFoundError:
    settings = {}

TIMEOUT = 180
groups = settings.setdefault("hooks", {}).setdefault("UserPromptSubmit", [])
mine = [h for g in groups for h in g.get("hooks", []) if h.get("command") == command]
if mine and all(h.get("timeout") == TIMEOUT for h in mine):
    print("    idle-cache-guard hook already registered")
    sys.exit(0)
for h in mine:
    h["timeout"] = TIMEOUT
if not mine:
    groups.append({"hooks": [{"type": "command", "command": command, "timeout": TIMEOUT}]})

d = os.path.dirname(settings_path) or "."
fd, tmp = tempfile.mkstemp(dir=d, prefix=".settings.", suffix=".json")
with os.fdopen(fd, "w") as f:
    json.dump(settings, f, indent=2, ensure_ascii=False)
    f.write("\n")
if os.path.exists(settings_path):
    os.chmod(tmp, os.stat(settings_path).st_mode & 0o777)
os.replace(tmp, settings_path)
print("    idle-cache-guard hook registered in settings.json")
PY
