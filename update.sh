#!/usr/bin/env bash
# Pull the latest version from GitHub and restart the bot. Keeps .env, state.json and trades.csv.
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
git pull --ff-only
./venv/bin/pip install -q -r requirements.txt
bash "$DIR/run.sh"
