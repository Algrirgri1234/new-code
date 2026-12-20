#!/usr/bin/env bash
# One-shot installer: libraries, Telegram settings, self-test, background service.
# Safe to run again: it keeps your .env, state.json and trades.csv.
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
say() { printf "\n\033[1;33m==> %s\033[0m\n" "$1"; }

say "1/6 Python"
if ! python3 -c "import ensurepip, venv" >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv python3-pip >/dev/null
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y -q python3 python3-pip >/dev/null
  fi
fi
python3 --version

say "2/6 libraries (1-3 minutes)"
[ -x venv/bin/python ] || python3 -m venv venv
./venv/bin/pip install -q --upgrade pip
./venv/bin/pip install -q -r requirements.txt
echo "done"

say "3/6 Telegram (uses the same bot as your current one)"
[ -f .env ] || cp .env.example .env
./venv/bin/python setup_env.py </dev/tty || ./venv/bin/python setup_env.py

say "4/6 self-test (one simulated night, offline)"
./venv/bin/python selftest.py 2>/dev/null | grep -E "selftest OK|markets loaded|^trades" || echo "self-test printed nothing - see above for errors"

say "5/6 live market data"
./venv/bin/python - <<'PY'
from config import Config
from venues import HyperliquidData, BinanceData, match_markets
cfg = Config()
try:
    data = BinanceData() if cfg.DATA_SOURCE == "binance" else HyperliquidData()
    found = match_markets(data.universe(), cfg)
    print(f"markets found: {len(found)}/11 -> {', '.join(found)}")
except Exception as e:
    print(f"⚠️ could not reach market data right now ({type(e).__name__}); the bot will keep retrying")
PY

say "6/6 background service (keeps running when you close the app)"
if command -v systemctl >/dev/null 2>&1; then
  sudo tee /etc/systemd/system/perps-desk.service >/dev/null <<EOF
[Unit]
Description=Perps desk trading bot
After=network-online.target
Wants=network-online.target

[Service]
User=$(whoami)
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python bot.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=20

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable perps-desk >/dev/null 2>&1
  sudo systemctl restart perps-desk
  sleep 6
  if systemctl is-active --quiet perps-desk; then
    printf "\n\033[1;32m✅ perps desk is running. Your Telegram will get the start-up message now.\033[0m\n"
  else
    echo "⚠️ the service did not start. Last log lines:"
    sudo journalctl -u perps-desk -n 20 --no-pager
  fi
else
  nohup ./venv/bin/python bot.py >/dev/null 2>&1 &
  echo "✅ started in the background (no systemd on this server)"
fi

cat <<TXT

Useful commands:
  logs     : sudo journalctl -u perps-desk -f
  stop     : sudo systemctl stop perps-desk
  restart  : sudo systemctl restart perps-desk
  settings : nano $DIR/.env   (then restart)
  update   : bash $DIR/update.sh
Your old bot was not touched.
TXT
