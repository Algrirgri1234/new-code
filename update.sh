#!/usr/bin/env bash
# Pull the latest version from GitHub and restart the bot. Keeps .env, state.json and trades.csv.
set -e
cd "$(dirname "${BASH_SOURCE[0]}")"
git pull --ff-only
./venv/bin/pip install -q -r requirements.txt
sudo systemctl restart perps-desk
echo "✅ updated and restarted"
