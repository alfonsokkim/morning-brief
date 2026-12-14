#!/bin/bash
# macOS installer: sets up config and schedules the daily scrape via launchd.
# Usage: ./install.sh [HH:MM]   (default 08:00)
set -euo pipefail

if [[ "$(uname)" != "Darwin" ]]; then
  echo "This installer is macOS-only. On other systems, schedule 'python3 scraper.py'"
  echo "daily with cron / Task Scheduler instead."
  exit 1
fi

DIR="$(cd "$(dirname "$0")" && pwd)"
TIME="${1:-08:00}"
HOUR=$((10#${TIME%%:*}))
MIN=$((10#${TIME##*:}))
PY="$(python3 -c 'import sys; print(sys.executable)')"
LABEL="com.jobbriefing.daily"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

[ -f "$DIR/config.json" ] || cp "$DIR/config.example.json" "$DIR/config.json"
mkdir -p "$DIR/data" "$DIR/briefings" "$HOME/Library/LaunchAgents"

cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
        <string>$DIR/scraper.py</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>$HOUR</integer>
        <key>Minute</key>
        <integer>$MIN</integer>
    </dict>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>StandardOutPath</key>
    <string>$DIR/data/run.log</string>
    <key>StandardErrorPath</key>
    <string>$DIR/data/run.log</string>
</dict>
</plist>
PLIST

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

# applications dashboard: always running at http://localhost:8766
DLABEL="com.jobbriefing.dashboard"
DPLIST="$HOME/Library/LaunchAgents/$DLABEL.plist"
mkdir -p "$DIR/private"
cat > "$DPLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$DLABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PY</string>
        <string>$DIR/dashboard.py</string>
        <string>--no-open</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$DIR</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>$DIR/private/dashboard.log</string>
    <key>StandardErrorPath</key>
    <string>$DIR/private/dashboard.log</string>
</dict>
</plist>
PLIST
launchctl bootout "gui/$(id -u)/$DLABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DPLIST"
"$PY" "$DIR/applier.py" init

echo "Installed. Runs daily at $TIME (or on wake if the Mac was asleep)."
echo "  Configure:  python3 settings_app.py   (or double-click Settings.command)"
echo "  Run now:    python3 scraper.py"
echo "  Logs:       $DIR/data/run.log"
echo "  Dashboard:  http://localhost:8766  (applications; always running)"
echo "  Uninstall:  launchctl bootout gui/\$(id -u)/$LABEL && rm '$PLIST'"
echo "              launchctl bootout gui/\$(id -u)/$DLABEL && rm '$DPLIST'"
