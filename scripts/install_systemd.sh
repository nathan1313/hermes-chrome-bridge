#!/usr/bin/env bash
# Linux: run the relay as a systemd *user* service (starts at login, restarts if it dies).
#   scripts/install_systemd.sh            install + start
#   scripts/install_systemd.sh uninstall  stop + remove
# Optional: EXTENSION_ID=abc... scripts/install_systemd.sh   (or run `hermes-bridge secure` afterwards)
# NOTE: written for Linux but not exercised on a Linux machine by the project's tests.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
UNIT="hermes-chrome-bridge"
DEST="${XDG_DATA_HOME:-$HOME/.local/share}/hermes-chrome-bridge"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
LOG="${XDG_STATE_HOME:-$HOME/.local/state}/hermes-chrome-bridge.log"

if [[ "${1:-}" == "uninstall" ]]; then
  systemctl --user disable --now "$UNIT.service" 2>/dev/null || true
  rm -f "$UNIT_DIR/$UNIT.service"; rm -rf "$DEST"
  systemctl --user daemon-reload
  echo "removed $UNIT"; exit 0
fi

command -v systemctl >/dev/null || { echo "systemctl not found: this script needs systemd" >&2; exit 1; }
PY="$(command -v python3)"
mkdir -p "$UNIT_DIR" "$DEST/relay" "$(dirname "$LOG")"
cp "$HERE/relay/server.py" "$HERE/relay/__init__.py" "$DEST/relay/"
EXT=""; [[ -n "${EXTENSION_ID:-}" ]] && EXT=" --extension-id $EXTENSION_ID"
cat > "$UNIT_DIR/$UNIT.service" <<UNIT
[Unit]
Description=Hermes Chrome Bridge relay
After=default.target

[Service]
ExecStart=$PY $DEST/relay/server.py --log-file $LOG$EXT
WorkingDirectory=$DEST
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now "$UNIT.service"
echo "installed $UNIT (log: $LOG); keep it running after logout with: loginctl enable-linger $USER"
