#!/usr/bin/env bash
# Set or fix the Telegram bot token / chat id, then restart the bot.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
./venv/bin/python setup_env.py </dev/tty || ./venv/bin/python setup_env.py
bash "$DIR/run.sh"
