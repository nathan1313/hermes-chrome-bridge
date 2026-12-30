#!/usr/bin/env bash
# Start the relay at login and keep it running (macOS launchd).
#   scripts/install_launchd.sh            install + start
#   scripts/install_launchd.sh uninstall  stop + remove
# Stop any relay you started by hand first (it holds port 9333).
#
# The relay is COPIED to ~/Library/Application Support/hermes-chrome-bridge and
# run from there: launchd jobs are not allowed to read external volumes or
# protected folders (macOS privacy/TCC), which fails with "Operation not
# permitted" if the repo lives on one. Re-run this script after changing
# relay/server.py to refresh the copy.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.hermes.chrome-bridge"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/hermes-chrome-bridge.log"
DOMAIN="gui/$(id -u)"
DEST="$HOME/Library/Application Support/hermes-chrome-bridge"

if [[ "${1:-}" == "uninstall" ]]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  rm -rf "$DEST"
  echo "removed $LABEL"
  exit 0
fi

PY="$(command -v python3)"
# Optional: pin the extension (see the "extension origin" log line for the ID):
#   EXTENSION_ID=abc... scripts/install_launchd.sh
EXT_ARGS=""
if [[ -n "${EXTENSION_ID:-}" ]]; then
  EXT_ARGS="<string>--extension-id</string><string>$EXTENSION_ID</string>"
fi
mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")" "$DEST/relay"
cp "$HERE/relay/server.py" "$HERE/relay/__init__.py" "$DEST/relay/"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>$DEST/relay/server.py</string><string>--log-file</string><string>$LOG</string>
    $EXT_ARGS
  </array>
  <key>WorkingDirectory</key><string>$DEST</string>
  <key>StandardOutPath</key><string>$LOG.out</string>
  <key>StandardErrorPath</key><string>$LOG.out</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
</dict></plist>
PL
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
# bootout is asynchronous: bootstrapping before the old job is gone fails
# with "Input/output error". Wait for it to disappear, then retry briefly.
for _ in $(seq 1 50); do
  launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
  sleep 0.1
done
for attempt in 1 2 3 4 5; do
  if launchctl bootstrap "$DOMAIN" "$PLIST" 2>/dev/null; then break; fi
  [[ $attempt == 5 ]] && { launchctl bootstrap "$DOMAIN" "$PLIST"; exit 1; }
  sleep 1
done
echo "installed $LABEL (log: $LOG)"
