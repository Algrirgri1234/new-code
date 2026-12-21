#!/usr/bin/env bash
# Run in Oracle Cloud Shell: update the bot on your server and apply a preset.
#   bash deploy.sh slow   (or safest | careful | balanced | video)   [fresh] [KEY=VALUE ...] are passed on to preset.sh
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IP="$(cat "$DIR/.server_ip" 2>/dev/null)"
[ -n "$IP" ] || { echo "No server address saved - run: bash ~/new-code/server.sh"; exit 1; }
ssh -i ~/.ssh/perps_desk_rsa -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "ubuntu@$IP" \
  "cd ~/new-code && git pull -q --ff-only && ./venv/bin/pip install -q -r requirements.txt && bash preset.sh ${*:-careful}"
