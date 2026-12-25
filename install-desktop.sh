#!/bin/bash
# Installs the desktop launcher, login recovery, and units; does not enable the weekly timer.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
U="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
AUTOSTART="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"

/usr/bin/python3 - <<'PY'
import ctypes.util

import gi

gi.require_version("Gtk", "3.0")
if not ctypes.util.find_library("ayatana-appindicator3"):
    raise SystemExit("The desktop app requires the Ayatana AppIndicator GTK 3 library.")
PY

command -v bwrap >/dev/null
mkdir -p "$U" "$APPS" "$AUTOSTART"
for unit in proton-cloud-push.service proton-cloud-push.timer proton-cloud-push-resume.service; do
  install -m 0644 "$HERE/$unit" "$U/$unit"
done
ICONS="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor"
install -D -m 0644 "$HERE/icons/proton-cloud-push.svg" "$ICONS/scalable/apps/proton-cloud-push.svg"
for icon in "$HERE"/icons/proton-cloud-push-*symbolic.svg; do  # tray: ready, uploading (3 frames), paused, done, failed
  install -D -m 0644 "$icon" "$ICONS/symbolic/apps/$(basename "$icon")"
done
if command -v gtk-update-icon-cache >/dev/null; then gtk-update-icon-cache -q -f -t "$ICONS" || true; fi
cat > "$APPS/local.proton_cloud_push.Desktop.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Proton Cloud Push
Comment=Monitor your Proton Drive backups
Exec=/usr/bin/python3 -B "$HERE/proton_cloud_push_desktop.py"
Icon=proton-cloud-push
Terminal=false
Categories=Utility;
StartupNotify=true
X-GNOME-UsesNotifications=true
EOF
cat > "$AUTOSTART/local.proton_cloud_push.Desktop.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Proton Cloud Push
Comment=Monitor backups and resume an interrupted backup after login
Exec=/usr/bin/python3 -B "$HERE/proton_cloud_push_desktop.py" --background
Icon=proton-cloud-push
Terminal=false
X-GNOME-Autostart-enabled=true
EOF
systemctl --user daemon-reload
