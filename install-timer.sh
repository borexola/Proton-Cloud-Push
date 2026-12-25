#!/bin/bash
# Turns the weekly proton-cloud-push run on (no sudo). Undo: bash install-timer.sh remove
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd); U=~/.config/systemd/user
if [ "${1:-}" = remove ]; then
  systemctl --user disable --now proton-cloud-push.timer 2>/dev/null || true
  systemctl --user disable --now proton-cloud-push-resume.service 2>/dev/null || true
  rm -f "$U/proton-cloud-push.service" "$U/proton-cloud-push.timer" "$U/proton-cloud-push-resume.service"
  systemctl --user daemon-reload
  echo removed
  exit 0
fi
if ! command -v bwrap >/dev/null; then
  echo "Install bubblewrap (bwrap) before enabling the backup timer." >&2
  exit 1
fi
mkdir -p "$U"
cp "$HERE/proton-cloud-push.service" "$HERE/proton-cloud-push.timer" "$HERE/proton-cloud-push-resume.service" "$U/"
systemctl --user daemon-reload
systemctl --user enable proton-cloud-push-resume.service
systemctl --user enable --now proton-cloud-push.timer
systemctl --user list-timers proton-cloud-push.timer --no-pager
echo "Start a run now:  systemctl --user start --no-block proton-cloud-push.service"
echo "Watch it:         journalctl --user -u proton-cloud-push.service -f"
