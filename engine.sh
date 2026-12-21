#!/usr/bin/env bash
# The new trading engine (paper trading). Run from ~/new-code:
#   bash engine.sh test       run the unit tests
#   bash engine.sh research   download years of Binance data and run the walk-forward test (in the background)
#   bash engine.sh install    run the tests, then install and start the paper engine as a service
#                             (stops the old bot so Telegram gets one stream; add "keep-old" to leave it running)
#   bash engine.sh status     service state, equity, positions, last log lines
#   bash engine.sh stop       stop the engine
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
PY="$DIR/venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

case "$1" in
  test)
    "$PY" -m pip install -q pytest websocket-client >/dev/null 2>&1
    "$PY" -m pytest -q tests
    ;;
  research)
    "$PY" -m pip install -q -r requirements.txt >/dev/null 2>&1
    pkill -f "engine.research" 2>/dev/null
    nohup "$PY" -u -m engine.research "${@:2}" > "$DIR/research.txt" 2>&1 &
    sleep 2
    echo "running in the background - see: cat ~/new-code/research.txt"
    tail -n +1 -f "$DIR/research.txt"
    ;;
  install)
    "$PY" -m pip install -q -r requirements.txt || exit 1
    echo "running the unit tests first..."
    if ! "$PY" -m pytest -q tests; then
      echo "❌ tests failed - not starting the engine"; exit 1
    fi
    if [ "$2" != "keep-old" ] && systemctl list-unit-files 2>/dev/null | grep -q perps-desk; then
      sudo systemctl stop perps-desk 2>/dev/null; sudo systemctl disable perps-desk 2>/dev/null
      echo "old bot stopped (bring it back with: sudo systemctl enable --now perps-desk)"
    fi
    sudo tee /etc/systemd/system/quant-engine.service >/dev/null <<UNIT
[Unit]
Description=Quant engine (paper trading)
After=network-online.target
Wants=network-online.target

[Service]
User=$(whoami)
WorkingDirectory=$DIR
ExecStart=$PY -m engine.app
Restart=always
RestartSec=20
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload
    sudo systemctl enable --now quant-engine
    sudo systemctl restart quant-engine
    sleep 20
    bash "$DIR/engine.sh" status
    ;;
  status)
    echo "service: $(systemctl is-active quant-engine 2>/dev/null)"
    "$PY" -m engine.app status 2>/dev/null | grep -v "INFO"
    tail -n 12 "$DIR/engine_data/engine.log" 2>/dev/null | grep -v -i token
    ;;
  stop)
    sudo systemctl stop quant-engine && echo "engine stopped"
    ;;
  *)
    sed -n '2,9p' "$0"
    ;;
esac
