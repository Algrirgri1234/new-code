#!/usr/bin/env bash
# The new trading engine (paper trading). Run from ~/new-code:
#   bash engine.sh collect-install   PHASE 1: run the tests, then install and start the data recorder (no trading)
#   bash engine.sh collect-status    recorder state, today's data quality, last log lines
#   bash engine.sh watchdog-install  external kill switch as its own service (for when the engine trades)
#   bash engine.sh halt "why" | unhalt   stop / allow new orders by hand (the venue layer enforces it)
#   bash engine.sh experiments        list saved research runs with their data and code fingerprints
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
  collect-install)
    "$PY" -m pip install -q -r requirements.txt || exit 1
    echo "running the unit tests first..."
    if ! "$PY" -m pytest -q tests; then
      echo "❌ tests failed - not starting the recorder"; exit 1
    fi
    sudo tee /etc/systemd/system/md-collector.service >/dev/null <<UNIT
[Unit]
Description=Market data recorder (phase 1, no trading)
After=network-online.target
Wants=network-online.target

[Service]
User=$(whoami)
WorkingDirectory=$DIR
ExecStart=$PY -m engine.collector
Restart=always
RestartSec=20
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload
    sudo systemctl enable --now md-collector
    sudo systemctl restart md-collector
    echo "waiting 45s for data..."
    sleep 45
    bash "$DIR/engine.sh" collect-status
    ;;
  collect-status)
    echo "recorder: $(systemctl is-active md-collector 2>/dev/null)"
    "$PY" -m engine.data.replay 2>/dev/null | grep -v INFO
    df -h "$DIR" | tail -1 | awk '{print "disk free: "$4" of "$2}'
    tail -n 6 "$DIR/engine_data/collector.log" 2>/dev/null | grep -v -i token
    ;;
  watchdog-install)
    sudo tee /etc/systemd/system/risk-watchdog.service >/dev/null <<UNIT
[Unit]
Description=External kill switch (independent of the trading engine)
After=network-online.target

[Service]
User=$(whoami)
WorkingDirectory=$DIR
ExecStart=$PY -m engine.watchdog
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload && sudo systemctl enable --now risk-watchdog
    echo "watchdog: $(systemctl is-active risk-watchdog)"
    ;;
  halt)
    "$PY" -m engine.watchdog halt "${@:2}"
    ;;
  unhalt)
    "$PY" -m engine.watchdog unhalt
    ;;
  probe)
    "$PY" -m engine.data.hyperliquid "${2:-20}"
    ;;
  experiments)
    "$PY" -m engine.backtest.registry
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
    sed -n '2,14p' "$0"
    ;;
esac
