#!/usr/bin/env bash
# Run in Oracle Cloud Shell: update the server, run the tests there, then run an engine.sh command on it.
#   bash engine_deploy.sh                    phase 1: install the data recorder (default)
#   bash engine_deploy.sh collect-status     check it
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IP="$(cat "$DIR/.server_ip" 2>/dev/null)"
[ -n "$IP" ] || { echo "No server address saved - run: bash ~/new-code/server.sh"; exit 1; }
ssh -i ~/.ssh/perps_desk_rsa -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "ubuntu@$IP" \
  "cd ~/new-code && git pull -q --ff-only && bash engine.sh ${*:-collect-install}"
