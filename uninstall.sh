#!/bin/sh
LABEL="local.sound-guard"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null && echo "остановлено" || echo "не было запущено"
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
