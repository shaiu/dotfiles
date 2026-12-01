#!/usr/bin/env bash
# Render the deepseek-review LaunchAgent and (when configured) load it.
# usage: install-deepseek-review.sh <plist-template>
# Env: HOME (target home), DSR_LAUNCHCTL (launchctl binary; tests point it at a stub).
set -euo pipefail

TEMPLATE="${1:?usage: install-deepseek-review.sh <plist-template>}"
LABEL="com.shaiungar.deepseek-review"
LAUNCHCTL="${DSR_LAUNCHCTL:-launchctl}"
AGENT_DIR="$HOME/Library/LaunchAgents"
PLIST="$AGENT_DIR/$LABEL.plist"

mkdir -p "$AGENT_DIR" "$HOME/.local/state/deepseek-review"

# Render to a temp file next to the target, replace only when the content changed. A copy, not a symlink.
TMP=$(mktemp "$AGENT_DIR/.$LABEL.XXXXXX")
trap 'rm -f "$TMP"' EXIT
sed "s#@HOME@#$HOME#g" "$TEMPLATE" > "$TMP"
chmod 0644 "$TMP"
if [ -f "$PLIST" ] && [ ! -L "$PLIST" ] && cmp -s "$TMP" "$PLIST"; then
  echo "    $LABEL.plist unchanged"
else
  mv -f "$TMP" "$PLIST"
  echo "    wrote $PLIST"
fi

# Start only once the App id is configured (config.local is not in the repo).
if [ -f "$HOME/.config/deepseek-review/config.local" ]; then
  "$LAUNCHCTL" bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  "$LAUNCHCTL" bootstrap "gui/$(id -u)" "$PLIST"
  echo "    $LABEL loaded"
else
  echo "deepseek-review: not started; finish setup (config.local with app_id), then re-run install.sh"
fi
