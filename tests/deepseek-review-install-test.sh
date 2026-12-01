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

# stub launchctl: records its argv, one call per line. Behaviour comes from env:
#   STUB_PRINT_RC (default 1 = job not loaded), STUB_BOOTOUT_RC (default 0),
#   STUB_BOOTSTRAP_FAILS (the first N bootstrap calls fail, default 0).
cat > "$T/launchctl" <<'S'
#!/bin/bash
echo "$*" >> "$LAUNCHCTL_LOG"
case "$1" in
  print)     exit "${STUB_PRINT_RC:-1}" ;;
  bootout)   exit "${STUB_BOOTOUT_RC:-0}" ;;
  bootstrap) n=$(cat "$STUB_COUNT" 2>/dev/null || echo 0); n=$((n+1)); echo "$n" > "$STUB_COUNT"
             [ "$n" -le "${STUB_BOOTSTRAP_FAILS:-0}" ] && exit 5; exit 0 ;;
esac
S
chmod +x "$T/launchctl"
export LAUNCHCTL_LOG="$T/launchctl.log" STUB_COUNT="$T/bootstrap.count"
run() { HOME="$H" DSR_LAUNCHCTL="$T/launchctl" DSR_RETRY_SLEEP=0 bash "$HELPER" "$TPL" 2>&1; }
reset() { rm -f "$LAUNCHCTL_LOG" "$STUB_COUNT"; unset STUB_PRINT_RC STUB_BOOTOUT_RC STUB_BOOTSTRAP_FAILS; }
calls() { grep -c "^$1 " "$LAUNCHCTL_LOG" 2>/dev/null || true; }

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

# 5. config.local present, plist unchanged, job not loaded: print, bootout, bootstrap (in that order)
mkdir -p "$H/.config/deepseek-review"; echo '{"app_id": 1}' > "$H/.config/deepseek-review/config.local"
reset
out=$(run); rc=$?
uid=$(id -u)
[ $rc = 0 ] && [ "$(sed -n 1p "$LAUNCHCTL_LOG")" = "print gui/$uid/$LABEL" ] && [ "$(sed -n 2p "$LAUNCHCTL_LOG")" = "bootout gui/$uid/$LABEL" ] \
  && [ "$(sed -n 3p "$LAUNCHCTL_LOG")" = "bootstrap gui/$uid $PLIST" ] && [ "$(wc -l < "$LAUNCHCTL_LOG" | tr -d ' ')" = 3 ] \
  && ok "job not loaded: print, bootout, bootstrap" || bad "launchctl calls" "rc=$rc log=$(cat "$LAUNCHCTL_LOG") out=$out"
echo "$out" | grep -q 'not started' && bad "hint printed although configured" "$out" || ok "configured: no 'not started' hint"
echo "$out" | grep -q "$LABEL loaded" && ok "prints 'loaded'" || bad "loaded message" "$out"

# 5b. unchanged plist and job already loaded: no bootout, no bootstrap
reset; export STUB_PRINT_RC=0
out=$(run); rc=$?
[ $rc = 0 ] && [ "$(calls bootout)" = 0 ] && [ "$(calls bootstrap)" = 0 ] && [ "$(calls print)" = 1 ] \
  && ok "unchanged plist, job loaded: no reload" || bad "needless reload" "rc=$rc log=$(cat "$LAUNCHCTL_LOG") out=$out"

# 5c. changed plist, job loaded: reload
echo '<!-- stale -->' >> "$PLIST"
reset; export STUB_PRINT_RC=0
out=$(run); rc=$?
[ $rc = 0 ] && [ "$(calls bootout)" = 1 ] && [ "$(calls bootstrap)" = 1 ] \
  && ok "changed plist: bootout then bootstrap" || bad "no reload after change" "rc=$rc log=$(cat "$LAUNCHCTL_LOG") out=$out"

# 6. failing bootout is ignored
reset; export STUB_BOOTOUT_RC=3
run >/dev/null && [ "$(calls bootstrap)" = 1 ] && ok "failing bootout is ignored" || bad "bootout failure" "helper exited non-zero"

# 7. bootstrap that fails once (bootout race) is retried
reset; export STUB_BOOTSTRAP_FAILS=1
out=$(run); rc=$?
[ $rc = 0 ] && [ "$(calls bootstrap)" = 2 ] && echo "$out" | grep -q "$LABEL loaded" \
  && ok "bootstrap failing once is retried and succeeds" || bad "retry" "rc=$rc log=$(cat "$LAUNCHCTL_LOG") out=$out"

# 8. bootstrap that always fails: 5 tries, then a warning and exit 0
reset; export STUB_BOOTSTRAP_FAILS=99
out=$(run); rc=$?
[ $rc = 0 ] && [ "$(calls bootstrap)" = 5 ] && echo "$out" | grep -q 'warning' && ! echo "$out" | grep -q "$LABEL loaded" \
  && ok "persistent bootstrap failure: 5 tries, warning, exit 0" || bad "final failure" "rc=$rc log=$(cat "$LAUNCHCTL_LOG") out=$out"

echo; echo "$pass passed, $fail failed"; [ "$fail" = 0 ]
