#!/bin/bash
# Tests for claude/install-idle-cache-guard.sh. Runs against a fake HOME only.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
HELPER="$ROOT/claude/install-idle-cache-guard.sh"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "ok   $1"; }
bad() { fail=$((fail+1)); echo "FAIL $1"; echo "     $2"; }

count() { /usr/bin/python3 -c '
import json,sys
s=json.load(open(sys.argv[1]))
print(sum(1 for g in s.get("hooks",{}).get("UserPromptSubmit",[]) for h in g.get("hooks",[]) if "idle-cache-guard.py" in h.get("command","")))' "$1"; }

timeout_of() { /usr/bin/python3 -c '
import json,sys
s=json.load(open(sys.argv[1]))
print(*[h.get("timeout") for g in s.get("hooks",{}).get("UserPromptSubmit",[]) for h in g.get("hooks",[]) if "idle-cache-guard.py" in h.get("command","")])' "$1"; }

# 1. fresh HOME: no ~/.claude at all
H="$T/fresh"; mkdir -p "$H"
HOME="$H" bash "$HELPER" >/dev/null
[ -x "$H/.claude/hooks/idle-cache-guard.py" ] && ok "fresh: hook copied and executable" || bad "fresh: hook copied" "missing"
cmp -s "$ROOT/claude/.claude/hooks/idle-cache-guard.py" "$H/.claude/hooks/idle-cache-guard.py" && ok "fresh: copy matches source" || bad "fresh: copy matches" "differs"
[ -x "$H/.claude/hooks/cheap-handoff.py" ] && cmp -s "$ROOT/claude/.claude/hooks/cheap-handoff.py" "$H/.claude/hooks/cheap-handoff.py" && ok "fresh: cheap-handoff copied" || bad "fresh: cheap-handoff copied" "missing or differs"
cmp -s "$ROOT/claude/.claude/commands/cheap-handoff.md" "$H/.claude/commands/cheap-handoff.md" && ok "fresh: stub command copied" || bad "fresh: stub command copied" "missing or differs"
[ "$(timeout_of "$H/.claude/settings.json")" = 180 ] && ok "fresh: timeout 180" || bad "fresh: timeout 180" "$(timeout_of "$H/.claude/settings.json")"
[ "$(count "$H/.claude/settings.json")" = 1 ] && ok "fresh: registered once" || bad "fresh: registered once" "count=$(count "$H/.claude/settings.json")"

# 2. running twice does not duplicate the entry
HOME="$H" bash "$HELPER" >/dev/null
[ "$(count "$H/.claude/settings.json")" = 1 ] && ok "idempotent: still registered once" || bad "idempotent" "count=$(count "$H/.claude/settings.json")"

# 2b. an entry registered earlier with another timeout is updated, not duplicated
/usr/bin/python3 - "$H/.claude/settings.json" <<'PY2'
import json,sys
p=sys.argv[1]; s=json.load(open(p))
for g in s["hooks"]["UserPromptSubmit"]:
    for h in g["hooks"]: h["timeout"]=10
json.dump(s,open(p,"w"))
PY2
HOME="$H" bash "$HELPER" >/dev/null
[ "$(count "$H/.claude/settings.json")" = 1 ] && [ "$(timeout_of "$H/.claude/settings.json")" = 180 ] && ok "old timeout updated in place" || bad "old timeout updated" "count=$(count "$H/.claude/settings.json") timeout=$(timeout_of "$H/.claude/settings.json")"

# 3. existing settings keep their other keys and other UserPromptSubmit hooks
H="$T/existing"; mkdir -p "$H/.claude"
cat > "$H/.claude/settings.json" <<'J'
{"model": "opus", "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo other"}]}], "Stop": [{"hooks": [{"type": "command", "command": "echo stop"}]}]}}
J
chmod 600 "$H/.claude/settings.json"
HOME="$H" bash "$HELPER" >/dev/null
out=$(/usr/bin/python3 -c '
import json,sys
s=json.load(open(sys.argv[1]))
ss=s["hooks"]["UserPromptSubmit"]
print(s["model"], len(ss), ss[0]["hooks"][0]["command"], s["hooks"]["Stop"][0]["hooks"][0]["command"])' "$H/.claude/settings.json")
[ "$out" = "opus 2 echo other echo stop" ] && ok "existing: other keys and hooks kept" || bad "existing: kept" "$out"
[ "$(stat -f %Lp "$H/.claude/settings.json")" = 600 ] && ok "existing: file mode kept" || bad "existing: mode" "$(stat -f %Lp "$H/.claude/settings.json")"

echo "$pass passed, $fail failed"
[ "$fail" = 0 ]
