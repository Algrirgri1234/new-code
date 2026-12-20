#!/usr/bin/env bash
# (Re)start the bot: as the systemd service when it is installed, otherwise in the background.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -f /etc/systemd/system/perps-desk.service ] && command -v systemctl >/dev/null 2>&1 && sudo -n true 2>/dev/null \
   && sudo systemctl restart perps-desk 2>/dev/null; then
  echo "✅ restarted (service)"
else
  pkill -f "$DIR/bot.py" 2>/dev/null
  sleep 1
  nohup "$DIR/venv/bin/python" "$DIR/bot.py" >/dev/null 2>&1 &
  sleep 3
  if pgrep -f "$DIR/bot.py" >/dev/null; then echo "✅ running in the background"; else echo "⚠️ did not start - see: tail -n 30 $DIR/bot.log"; fi
fi
