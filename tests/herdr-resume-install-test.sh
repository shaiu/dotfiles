#!/bin/bash
# Tests for claude/install-herdr-resume.sh. Runs against a fake HOME only.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
HELPER="$ROOT/claude/install-herdr-resume.sh"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "ok   $1"; }
bad() { fail=$((fail+1)); echo "FAIL $1"; echo "     $2"; }

count() { /usr/bin/python3 -c '
import json,sys
s=json.load(open(sys.argv[1]))
print(sum(1 for g in s.get("hooks",{}).get("SessionStart",[]) for h in g.get("hooks",[]) if "herdr-resume.py" in h.get("command","")))' "$1"; }

# 1. fresh HOME: no ~/.claude at all
H="$T/fresh"; mkdir -p "$H"
HOME="$H" bash "$HELPER" >/dev/null
[ -x "$H/.claude/hooks/herdr-resume.py" ] && ok "fresh: hook copied and executable" || bad "fresh: hook copied" "missing"
cmp -s "$ROOT/claude/.claude/hooks/herdr-resume.py" "$H/.claude/hooks/herdr-resume.py" && ok "fresh: copy matches source" || bad "fresh: copy matches" "differs"
[ "$(count "$H/.claude/settings.json")" = 1 ] && ok "fresh: registered once" || bad "fresh: registered once" "count=$(count "$H/.claude/settings.json")"

# 2. running twice does not duplicate the entry
HOME="$H" bash "$HELPER" >/dev/null
[ "$(count "$H/.claude/settings.json")" = 1 ] && ok "idempotent: still registered once" || bad "idempotent" "count=$(count "$H/.claude/settings.json")"

# 3. existing settings keep their other keys and other SessionStart hooks
H="$T/existing"; mkdir -p "$H/.claude"
cat > "$H/.claude/settings.json" <<'J'
{"model": "opus", "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": "echo other"}]}], "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}]}}
J
chmod 600 "$H/.claude/settings.json"
HOME="$H" bash "$HELPER" >/dev/null
out=$(/usr/bin/python3 -c '
import json,sys
s=json.load(open(sys.argv[1]))
ss=s["hooks"]["SessionStart"]
print(s["model"], len(ss), ss[0]["hooks"][0]["command"], s["hooks"]["Stop"][0]["hooks"][0]["command"])' "$H/.claude/settings.json")
[ "$out" = "opus 2 echo other echo stop" ] && ok "existing: other keys and hooks kept" || bad "existing: kept" "$out"
[ "$(stat -f %Lp "$H/.claude/settings.json")" = 600 ] && ok "existing: file mode kept" || bad "existing: mode" "$(stat -f %Lp "$H/.claude/settings.json")"

echo "$pass passed, $fail failed"
[ "$fail" = 0 ]
