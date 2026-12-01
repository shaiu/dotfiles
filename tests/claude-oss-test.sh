#!/bin/bash
# Tests for claude-oss/.local/libexec/claude-oss/claude with a stub `claude` and a stub `security`.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
L="$ROOT/claude-oss/.local/libexec/claude-oss/claude"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "ok   $1"; }
bad() { fail=$((fail+1)); echo "FAIL $1"; echo "     $2"; }

# stub real claude: prints its argv as JSON
cat > "$T/real-claude" <<'S'
#!/usr/bin/python3
import json, sys; print(json.dumps(sys.argv[1:]))
S
chmod +x "$T/real-claude"
# stub security: item exists unless NO_KEY is set
mkdir -p "$T/bin"; cat > "$T/bin/security" <<'S'
#!/bin/bash
[ -n "${NO_KEY:-}" ] && exit 44; exit 0
S
chmod +x "$T/bin/security"
# repos
git init -q "$T/allowed"; git init -q "$T/other"
git -C "$T/allowed" commit -q --allow-empty -m init
git -C "$T/allowed" worktree add -q "$T/wt" -b lane
mkdir -p "$T/conf"; printf '# c\n%s\n' "$T/allowed" > "$T/conf/allowed-repos"
export CLAUDE_OSS_CONFIG="$T/conf" CLAUDE_OSS_REAL="$T/real-claude" PATH="$T/bin:$PATH"
run() { (cd "$1" && shift && "$L" "$@") 2>"$T/err"; }

out=$(run "$T/allowed" --model sonnet -p hi); rc=$?
[ $rc = 0 ] && echo "$out" | python3 -c 'import json,sys; a=json.load(sys.stdin); assert a.count("--model")==1 and a[a.index("--model")+1]=="deepseek/deepseek-v4.1-flash-1017", a' \
  && ok "allowed repo runs; --model sonnet replaced by the open model" || bad "allowed repo" "rc=$rc out=$out err=$(cat $T/err)"

out=$(run "$T/wt" -p hi); rc=$?
[ $rc = 0 ] && ok "a worktree of an allowed repo runs (resolved to its main checkout)" || bad "worktree" "rc=$rc err=$(cat $T/err)"

out=$(run "$T/other" -p hi); rc=$?
[ $rc = 65 ] && grep -q "not in" "$T/err" && ok "repo not on the list is refused (65)" || bad "other repo" "rc=$rc err=$(cat $T/err)"

out=$(run "$T" -p hi); rc=$?
[ $rc = 64 ] && ok "outside git is refused (64)" || bad "non-git" "rc=$rc err=$(cat $T/err)"

out=$(cd "$T/allowed" && NO_KEY=1 "$L" -p hi 2>"$T/err"); rc=$?
[ $rc = 66 ] && grep -q "Keychain" "$T/err" && ok "missing Keychain item is refused (66)" || bad "no key" "rc=$rc err=$(cat $T/err)"

SH='{"fastMode":false,"permissions":{"allow":["Bash(herdr-task ready:*)"]},"hooks":{"PermissionRequest":[{"hooks":[{"type":"command","command":"x"}]}]},"env":{"CLAUDE_CODE_SUBAGENT_MODEL":"claude-sonnet-5-5","KEEP":"1"}}'
out=$(run "$T/allowed" --settings "$SH" -p hi); rc=$?
echo "$out" | python3 -c '
import json,sys
a=json.load(sys.stdin); s=json.loads(a[a.index("--settings")+1]); e=s["env"]
m="deepseek/deepseek-v4.1-flash-1017"
assert a.count("--settings")==1, "one --settings"
assert s["permissions"]["allow"]==["Bash(herdr-task ready:*)"], "Shepherdr permissions kept"
assert "PermissionRequest" in s["hooks"], "Shepherdr hook kept"
assert s["fastMode"] is False and e["KEEP"]=="1", "other keys kept"
assert e["ANTHROPIC_BASE_URL"]=="https://openrouter.ai/api" and e["ANTHROPIC_API_KEY"]=="", "OpenRouter env"
for k in ["ANTHROPIC_MODEL","ANTHROPIC_DEFAULT_OPUS_MODEL","ANTHROPIC_DEFAULT_SONNET_MODEL","ANTHROPIC_DEFAULT_HAIKU_MODEL","ANTHROPIC_SMALL_FAST_MODEL","CLAUDE_CODE_SUBAGENT_MODEL"]: assert e[k]==m, k
assert s["model"]==m and "find-generic-password" in s["apiKeyHelper"], "model + apiKeyHelper"
assert not any("sk-" in x for x in a), "no key in argv"
' && [ $rc = 0 ] && ok "Shepherdr --settings merged: permissions/hooks kept, every model slot pinned, no key in argv" || bad "merge" "rc=$rc out=$out err=$(cat $T/err)"

out=$(run "$T/allowed" --settings '{}' --settings '{}' -p hi); rc=$?
[ $rc != 0 ] && ok "two --settings are refused" || bad "double settings" "rc=$rc"

out=$(run "$T/allowed" --model=sonnet -p hi); rc=$?
[ $rc != 0 ] && ok "--model=X form is refused (no silent leak)" || bad "--model=" "rc=$rc"

# stdin stays the caller's (not a heredoc): stub reads stdin
cat > "$T/real-claude" <<'S'
#!/bin/bash
read -r line; echo "got:$line"
S
out=$(cd "$T/allowed" && echo from-caller | "$L" 2>"$T/err"); rc=$?
[ "$out" = "got:from-caller" ] && ok "stdin passes through to claude" || bad "stdin" "rc=$rc out=$out err=$(cat $T/err)"

echo "$pass passed, $fail failed"; [ $fail = 0 ]
