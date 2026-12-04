#!/bin/bash
# Install / remove a macOS launchd job that starts the scanner every weekday at 09:00 (Mac local time = IST).
# It preps from 09:00, scans from the first completed bar (09:20 IST) every 5 min until 14:45, then reports.
#   ./scripts/autostart.sh install | uninstall | status | dry-run
set -euo pipefail

LABEL="com.quantedge.scanner"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="$(command -v python3)"
LOGDIR="$PROJECT/logs"

make_plist() {
  local days=""
  for d in 1 2 3 4 5; do
    days+="    <dict><key>Weekday</key><integer>$d</integer><key>Hour</key><integer>9</integer><key>Minute</key><integer>0</integer></dict>"$'\n'
  done
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string>
    <string>-i</string>
    <string>$PYTHON</string>
    <string>-m</string>
    <string>quantedge</string>
    <string>--auto</string>
  </array>
  <key>WorkingDirectory</key><string>$PROJECT</string>
  <key>StartCalendarInterval</key>
  <array>
$days  </array>
  <key>StandardOutPath</key><string>$LOGDIR/quantedge.log</string>
  <key>StandardErrorPath</key><string>$LOGDIR/quantedge.err.log</string>
</dict>
</plist>
EOF
}

DLABEL="com.quantedge.dashboard"
DPLIST="$HOME/Library/LaunchAgents/$DLABEL.plist"

# Dashboard: starts at login and stays up (read-only web page on 127.0.0.1:8080, no credentials needed).
make_dash_plist() {
  cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$DLABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON</string>
    <string>-m</string>
    <string>quantedge.dashboard</string>
  </array>
  <key>WorkingDirectory</key><string>$PROJECT</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOGDIR/dashboard.log</string>
  <key>StandardErrorPath</key><string>$LOGDIR/dashboard.err.log</string>
</dict>
</plist>
EOF
}

case "${1:-}" in
  dry-run-dashboard) make_dash_plist ;;
  install-dashboard)
    mkdir -p "$LOGDIR" "$HOME/Library/LaunchAgents"
    make_dash_plist > "$DPLIST"
    plutil -lint "$DPLIST"
    launchctl bootout "gui/$(id -u)/$DLABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$DPLIST"
    echo "Dashboard installed: http://127.0.0.1:8080  (starts at login, restarts if it stops)" ;;
  uninstall-dashboard)
    launchctl bootout "gui/$(id -u)/$DLABEL" 2>/dev/null || true
    rm -f "$DPLIST"; echo "Dashboard removed." ;;
  dry-run)   make_plist ;;
  install)
    mkdir -p "$LOGDIR" "$HOME/Library/LaunchAgents"
    make_plist > "$PLIST"
    plutil -lint "$PLIST"
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    echo "Installed. Runs Mon-Fri 09:00. Logs: $LOGDIR/quantedge.log"
    echo "Test now (without waiting): launchctl kickstart -k gui/$(id -u)/$LABEL" ;;
  uninstall)
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"; echo "Removed." ;;
  status)    launchctl print "gui/$(id -u)/$LABEL" | head -20 ;;
  *) echo "usage: $0 install|uninstall|status|dry-run | install-dashboard|uninstall-dashboard|dry-run-dashboard"; exit 1 ;;
esac
