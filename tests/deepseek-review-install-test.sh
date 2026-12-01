#!/bin/bash
# Tests for the deepseek-review launchd template and launchd/install-deepseek-review.sh.
# Everything runs against a fake HOME and a stub launchctl; the real LaunchAgents are never touched.
set -u
ROOT=$(cd "$(dirname "$0")/.." && pwd)
TPL="$ROOT/launchd/com.shaiungar.deepseek-review.plist.in"
HELPER="$ROOT/launchd/install-deepseek-review.sh"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
pass=0; fail=0
ok()  { pass=$((pass+1)); echo "ok   $1"; }
bad() { fail=$((fail+1)); echo "FAIL $1"; echo "     $2"; }

LABEL=com.shaiungar.deepseek-review
H="$T/home"; mkdir -p "$H"
PLIST="$H/Library/LaunchAgents/$LABEL.plist"

# stub launchctl: records its argv, one call per line
cat > "$T/launchctl" <<'S'
#!/bin/bash
echo "$*" >> "$LAUNCHCTL_LOG"
S
chmod +x "$T/launchctl"
export LAUNCHCTL_LOG="$T/launchctl.log"
run() { HOME="$H" DSR_LAUNCHCTL="$T/launchctl" bash "$HELPER" "$TPL" 2>&1; }

# 1. install.sh stows the package
grep -E '^PACKAGES=.*deepseek-review' "$ROOT/install.sh" >/dev/null \
  && ok "install.sh PACKAGES includes deepseek-review" || bad "PACKAGES" "deepseek-review not on the PACKAGES line"
grep -q 'install-deepseek-review.sh' "$ROOT/install.sh" \
  && ok "install.sh calls the launchd helper" || bad "install.sh helper call" "not found"

# 2. first install, no config.local: render only, no launchctl, setup hint
out=$(run); rc=$?
[ $rc = 0 ] && [ -f "$PLIST" ] && ok "renders the plist into LaunchAgents" || bad "render" "rc=$rc out=$out"
plutil -lint "$PLIST" >/dev/null 2>&1 && ok "rendered plist passes plutil -lint" || bad "plutil -lint" "$(plutil -lint "$PLIST" 2>&1)"
grep -q '@HOME@' "$PLIST" && bad "@HOME@ left behind" "$(grep @HOME@ "$PLIST")" || ok "no @HOME@ left in the plist"
[ "$(plutil -extract StartInterval raw "$PLIST")" = 120 ] && ok "StartInterval is 120" || bad "StartInterval" "$(plutil -extract StartInterval raw "$PLIST")"
[ "$(plutil -extract Label raw "$PLIST")" = "$LABEL" ] && ok "Label is $LABEL" || bad "Label" "$(plutil -extract Label raw "$PLIST")"
[ "$(plutil -extract ProgramArguments.0 raw "$PLIST")" = "$H/.local/libexec/deepseek-review/deepseek-review" ] \
  && [ "$(plutil -extract ProgramArguments.1 raw "$PLIST")" = tick ] && ok "ProgramArguments is the entry script + tick" || bad "ProgramArguments" "$(plutil -p "$PLIST")"
[ "$(plutil -extract RunAtLoad raw "$PLIST")" = false ] && ok "RunAtLoad is false" || bad "RunAtLoad" "x"
[ "$(plutil -extract ProcessType raw "$PLIST")" = Background ] && ok "ProcessType is Background" || bad "ProcessType" "x"
[ "$(plutil -extract StandardOutPath raw "$PLIST")" = "$H/.local/state/deepseek-review/launchd.out.log" ] \
  && [ "$(plutil -extract StandardErrorPath raw "$PLIST")" = "$H/.local/state/deepseek-review/launchd.err.log" ] \
  && ok "stdout/stderr go to ~/.local/state/deepseek-review" || bad "log paths" "$(plutil -p "$PLIST")"
[ -d "$H/.local/state/deepseek-review" ] && ok "state dir created" || bad "state dir" "missing"
[ "$(stat -f %Lp "$PLIST")" = 644 ] && ok "plist mode is 0644" || bad "mode" "$(stat -f %Lp "$PLIST")"
[ -L "$PLIST" ] && bad "plist is a symlink" "must be a copy" || ok "plist is a copy, not a symlink"
[ ! -e "$LAUNCHCTL_LOG" ] && ok "no config.local: launchctl not called" || bad "launchctl called" "$(cat "$LAUNCHCTL_LOG")"
echo "$out" | grep -q 'deepseek-review: not started; finish setup (config.local with app_id), then re-run install.sh' \
  && ok "no config.local: prints the setup hint" || bad "hint" "$out"

# 3. rerun with unchanged content: file is not replaced
touch -t 202001010000 "$PLIST"; before=$(stat -f '%i %m' "$PLIST")
run >/dev/null
[ "$(stat -f '%i %m' "$PLIST")" = "$before" ] && ok "unchanged content: plist not rewritten" || bad "rewrite" "inode/mtime changed"

# 4. changed content: replaced
echo '<!-- stale -->' >> "$PLIST"
run >/dev/null
grep -q stale "$PLIST" && bad "stale plist kept" "content not refreshed" || ok "changed content: plist refreshed"

# 5. config.local present: bootout then bootstrap
mkdir -p "$H/.config/deepseek-review"; echo '{"app_id": 1}' > "$H/.config/deepseek-review/config.local"
out=$(run); rc=$?
uid=$(id -u)
[ $rc = 0 ] && [ "$(sed -n 1p "$LAUNCHCTL_LOG")" = "bootout gui/$uid/$LABEL" ] && [ "$(sed -n 2p "$LAUNCHCTL_LOG")" = "bootstrap gui/$uid $PLIST" ] \
  && [ "$(wc -l < "$LAUNCHCTL_LOG" | tr -d ' ')" = 2 ] && ok "config.local present: bootout then bootstrap" || bad "launchctl calls" "rc=$rc log=$(cat "$LAUNCHCTL_LOG") out=$out"
echo "$out" | grep -q 'not started' && bad "hint printed although configured" "$out" || ok "configured: no 'not started' hint"

# 6. failing bootout is ignored; failing bootstrap is an error
printf '#!/bin/bash\n[ "$1" = bootout ] && exit 3; exit 0\n' > "$T/launchctl"
run >/dev/null && ok "failing bootout is ignored" || bad "bootout failure" "helper exited non-zero"
printf '#!/bin/bash\n[ "$1" = bootstrap ] && exit 5; exit 0\n' > "$T/launchctl"
run >/dev/null && bad "bootstrap failure swallowed" "helper exited 0" || ok "failing bootstrap fails the install"

echo; echo "$pass passed, $fail failed"; [ "$fail" = 0 ]
