#!/usr/bin/env bash
# One-shot installer: libraries, Telegram settings, self-test, background service.
# Safe to run again: it keeps your .env, state.json and trades.csv.
set -e
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
say() { printf "\n\033[1;33m==> %s\033[0m\n" "$1"; }

say "1/6 Python"
CLOUDSHELL=0
case "${HOSTNAME:-}" in *cloudshell*) CLOUDSHELL=1;; esac
[ -n "$OCI_CLI_CLOUD_SHELL" ] && CLOUDSHELL=1
pick_python() {
  PY=""
  for c in python3.13 python3.12 python3.11 python3.10 python3.9 python3.8 python3; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys, ensurepip, venv; sys.exit(0 if sys.version_info >= (3, 8) else 1)' >/dev/null 2>&1; then
      PY="$c"; return
    fi
  done
}
pick_python
if [ -z "$PY" ] && [ "$CLOUDSHELL" = 0 ]; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update -qq && sudo apt-get install -y -qq python3-venv python3-pip >/dev/null
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y -q python3.11 python3.11-pip >/dev/null || sudo dnf install -y -q python3 python3-pip >/dev/null
  fi
  pick_python
fi
if [ -z "$PY" ]; then echo "❌ this machine needs Python 3.8 or newer"; exit 1; fi
"$PY" --version

say "2/6 libraries (1-3 minutes)"
[ -x venv/bin/python ] || "$PY" -m venv venv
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

say "6/6 start it"
if [ "$CLOUDSHELL" = 0 ] && command -v systemctl >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
  sudo tee /etc/systemd/system/perps-desk.service >/dev/null <<EOF
[Unit]
Description=Perps desk trading bot
After=network-online.target
Wants=network-online.target

[Service]
User=$(whoami)
WorkingDirectory=$DIR
ExecStart=$DIR/venv/bin/python $DIR/bot.py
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
    printf "\n\033[1;32m✅ perps desk is running as a service (keeps running when you close the app).\033[0m\n"
  else
    echo "⚠️ the service did not start. Last log lines:"
    sudo journalctl -u perps-desk -n 20 --no-pager
  fi
  STOP="sudo systemctl stop perps-desk"
else
  bash "$DIR/run.sh" || true
  STOP="pkill -f $DIR/bot.py"
fi
if [ "$CLOUDSHELL" = 1 ]; then
  printf "\n\033[1;31m⚠️ This is Oracle Cloud Shell, not a server: the bot stops when this Cloud Shell session ends.\033[0m\n"
fi

cat <<TXT

Useful commands:
  logs     : tail -f $DIR/bot.log
  stop     : $STOP
  restart  : bash $DIR/run.sh
  settings : nano $DIR/.env   (then restart)
  update   : bash $DIR/update.sh
Your old bot was not touched.
TXT
