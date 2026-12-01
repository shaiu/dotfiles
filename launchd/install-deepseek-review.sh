#!/usr/bin/env bash
# Render the deepseek-review LaunchAgent and (when configured) load it.
# usage: install-deepseek-review.sh <plist-template>
# Env: HOME (target home), DSR_LAUNCHCTL (launchctl binary; tests point it at a stub),
#      DSR_RETRY_SLEEP (seconds between bootstrap retries, default 1; tests use 0).
set -euo pipefail

TEMPLATE="${1:?usage: install-deepseek-review.sh <plist-template>}"
LABEL="com.shaiungar.deepseek-review"
LAUNCHCTL="${DSR_LAUNCHCTL:-launchctl}"
RETRY_SLEEP="${DSR_RETRY_SLEEP:-1}"
AGENT_DIR="$HOME/Library/LaunchAgents"
PLIST="$AGENT_DIR/$LABEL.plist"

mkdir -p "$AGENT_DIR" "$HOME/.local/state/deepseek-review"

# Render to a temp file next to the target, replace only when the content changed. A copy, not a symlink.
TMP=$(mktemp "$AGENT_DIR/.$LABEL.XXXXXX")
trap 'rm -f "$TMP"' EXIT
sed "s#@HOME@#$HOME#g" "$TEMPLATE" > "$TMP"
chmod 0644 "$TMP"
CHANGED=1
if [ -f "$PLIST" ] && [ ! -L "$PLIST" ] && cmp -s "$TMP" "$PLIST"; then
  CHANGED=0
  echo "    $LABEL.plist unchanged"
else
  mv -f "$TMP" "$PLIST"
  echo "    wrote $PLIST"
fi

# Start only once the App id is configured (config.local is not in the repo).
# Reload only when the plist changed or the job is not loaded: bootout is
# asynchronous, so a bootout immediately followed by bootstrap can fail with an
# I/O error. A load problem never fails install.sh (it runs under set -e).
if [ -f "$HOME/.config/deepseek-review/config.local" ]; then
  DOMAIN="gui/$(id -u)"
  if [ "$CHANGED" = 0 ] && "$LAUNCHCTL" print "$DOMAIN/$LABEL" >/dev/null 2>&1; then
    echo "    $LABEL already loaded"
  else
    "$LAUNCHCTL" bootout "$DOMAIN/$LABEL" >/dev/null 2>&1 || true
    LOADED=0
    for attempt in 1 2 3 4 5; do
      if "$LAUNCHCTL" bootstrap "$DOMAIN" "$PLIST"; then
        LOADED=1
        break
      fi
      [ "$attempt" -lt 5 ] && sleep "$RETRY_SLEEP"
    done
    if [ "$LOADED" = 1 ]; then
      echo "    $LABEL loaded"
    else
      echo "deepseek-review: warning: could not load $LABEL after 5 tries; load it later with: launchctl bootstrap $DOMAIN $PLIST"
    fi
  fi
else
  echo "deepseek-review: not started; finish setup (config.local with app_id), then re-run install.sh"
fi
