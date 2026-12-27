#!/bin/sh
# Автозапуск Sound Guard: работает в фоне, защита включена, пока запущен Discord.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL="local.sound-guard"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/sound-guard.log"

[ -x "$DIR/venv/bin/python" ] || { echo "нет venv: python3.12 -m venv venv && venv/bin/pip install -r requirements.txt"; exit 1; }
[ -f "$DIR/.env" ] || { echo "нет .env (см. .env.example)"; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$DIR/venv/bin/python</string><string>-u</string>
    <string>$DIR/main.py</string><string>daemon</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <!-- без этого macOS притормаживает фоновые процессы и звук заикается -->
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLIST

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "установлено. лог: $LOG"
echo "выключить: ./uninstall.sh"
