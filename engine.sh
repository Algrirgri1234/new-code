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
#   bash engine.sh paper-install   tests, then the paper engine + the watchdog (the old bot keeps running)
#   bash engine.sh safe-clear      leave Safe Mode after checking why positions disagreed
#   bash engine.sh micro [days]    does order-book imbalance beat the fees? (on our recorded data)
#   bash engine.sh audit-verify    check that no audit line was edited or removed
#   bash engine.sh trades [n]      the last n paper trades (default 20)
#   bash engine.sh info            CPU, memory, uptime of the server
#   bash engine.sh research-bg TF [args]   walk-forward on timeframe TF in the background (low priority)
#   bash engine.sh research-show TF        its progress / result
#   bash engine.sh set-tf TF       switch the paper engine to timeframe TF (writes .env, restarts it)
#   bash engine.sh screen [args]   fast walk-forward screen (seconds to minutes), e.g. screen --tf 1h --years 2
#   bash engine.sh ideas [args]    test trade-quality ideas + the ML filter against the strategy, e.g. ideas --tf 1h
#   bash engine.sh apply NAME      apply engine_data/recommended_NAME.env (from screen) to the paper engine, restart
#   bash engine.sh set-budget 100 ["ZEC:50,BTC:150"]   each coin trades a fixed dollar amount (paper engine restarts)
#   bash engine.sh set-budget off                     back to volatility-based sizing
#   bash engine.sh autodeploy-install   every 5 min: new commits on main are tested, then deployed (Telegram reports)
#   bash engine.sh autodeploy-remove | autodeploy-status | rollback (back to the version before the last auto-deploy)
#   bash engine.sh dashboard-install   live web page (read-only) over an HTTPS tunnel; the link goes to Telegram
#   bash engine.sh dashboard-status | dashboard-link (send the link again) | dashboard-newkey (new secret, old links die)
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
  paper-install)
    bash "$DIR/engine.sh" install keep-old && bash "$DIR/engine.sh" watchdog-install
    ;;
  safe-clear)
    touch "$DIR/engine_data/SAFE_CLEAR" && echo "safe mode will clear within a second"
    ;;
  micro)
    nice -n 10 "$PY" -m engine.research_micro --days "${2:-3}"
    ;;
  trades)
    "$PY" -m engine.obs.trades "${2:-20}"
    ;;
  dashboard-install)
    mkdir -p "$DIR/bin"
    if [ ! -x "$DIR/bin/cloudflared" ]; then
      case "$(uname -m)" in x86_64) A=amd64;; aarch64|arm64) A=arm64;; *) echo "unsupported CPU $(uname -m)"; exit 1;; esac
      echo "downloading cloudflared (official Cloudflare release)..."
      curl -fsSL -o "$DIR/bin/cloudflared.tmp" \
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$A" || { echo "download failed"; exit 1; }
      chmod +x "$DIR/bin/cloudflared.tmp" && mv "$DIR/bin/cloudflared.tmp" "$DIR/bin/cloudflared"
    fi
    "$DIR/bin/cloudflared" --version
    sudo tee /etc/systemd/system/quant-dashboard.service >/dev/null <<UNIT
[Unit]
Description=Read-only live dashboard (local only + Cloudflare tunnel)
After=network-online.target
Wants=network-online.target

[Service]
User=$(whoami)
WorkingDirectory=$DIR
ExecStart=$PY -m engine.dashboard.server
Restart=always
RestartSec=15
Environment=PYTHONUNBUFFERED=1
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
UNIT
    sudo systemctl daemon-reload
    sudo systemctl enable --now quant-dashboard
    sudo systemctl restart quant-dashboard
    echo "waiting 25s for the tunnel..."
    sleep 25
    bash "$DIR/engine.sh" dashboard-status
    ;;
  dashboard-status)
    echo "dashboard: $(systemctl is-active quant-dashboard 2>/dev/null)"
    [ -f "$DIR/engine_data/dashboard_url" ] && echo "address: $(cat "$DIR/engine_data/dashboard_url") (the login link with the secret is on Telegram)"
    sudo journalctl -u quant-dashboard -n 4 --no-pager -o cat 2>/dev/null | grep -v "#k="
    ;;
  dashboard-link)
    "$PY" -m engine.dashboard.server resend
    ;;
  dashboard-newkey)
    rm -f "$DIR/engine_data/dashboard_token" && sudo systemctl restart quant-dashboard
    echo "new secret made: old links and logins stop working. The new link reaches Telegram in ~20s."
    ;;
  info)
    echo "cpu: $(nproc) x $(uname -m)"
    free -m | awk 'NR==2{print "ram: "$3" MB used of "$2" MB, available "$7" MB"}'
    uptime
    ;;
  screen)
    pkill -f "engine.research " 2>/dev/null
    nice -n 15 "$PY" -u -m engine.research_fast "${@:2}"
    ;;
  ideas)
    "$PY" -c "import lightgbm" 2>/dev/null || "$PY" -m pip install -q lightgbm || exit 1
    pkill -f "engine.research " 2>/dev/null
    nice -n 15 "$PY" -u -m engine.research_ideas "${@:2}"
    ;;
  set-budget)
    [ -n "${2:-}" ] || { echo "usage: set-budget 100 [\"ZEC:50,BTC:150\"] | set-budget off"; exit 1; }
    touch "$DIR/.env"; cp "$DIR/.env" "$DIR/.env.bak"
    grep -Ev "^ENGINE_RISK_(SIZING|COIN_BUDGET_USD|COIN_BUDGETS)=" "$DIR/.env" > "$DIR/.env.tmp"
    if [ "$2" = "off" ]; then
      echo "ENGINE_RISK_SIZING=vol_target" >> "$DIR/.env.tmp"
    else
      { echo "ENGINE_RISK_SIZING=fixed_usd"; echo "ENGINE_RISK_COIN_BUDGET_USD=$2"; echo "ENGINE_RISK_COIN_BUDGETS=${3:-}"; } >> "$DIR/.env.tmp"
    fi
    if ! "$PY" -c "from dotenv import dotenv_values; import os; os.environ.update({k: v for k, v in dotenv_values('$DIR/.env.tmp').items() if v is not None}); from engine.config import load, parse_budgets; r = load().risk; print('sizing:', r.sizing, r.coin_budget_usd if r.sizing == 'fixed_usd' else '', parse_budgets(r.coin_budgets) or '')"; then
      rm -f "$DIR/.env.tmp"; echo "settings refused - nothing changed"; exit 1
    fi
    mv "$DIR/.env.tmp" "$DIR/.env"
    sudo systemctl restart quant-engine && echo "paper engine restarted (old settings in .env.bak)"
    ;;
  apply)
    F="$DIR/engine_data/recommended_${2:-1h}.env"
    [ -f "$F" ] || { echo "no $F - run the screen first"; exit 1; }
    touch "$DIR/.env"; cp "$DIR/.env" "$DIR/.env.bak"
    KEYS=$(cut -d= -f1 "$F" | paste -sd'|')
    grep -Ev "^($KEYS)=" "$DIR/.env" > "$DIR/.env.tmp"; cat "$F" >> "$DIR/.env.tmp"
    if ! "$PY" -c "from dotenv import dotenv_values; import os; os.environ.update({k: v for k, v in dotenv_values('$DIR/.env.tmp').items() if v is not None}); from engine.config import load; c = load(); print('settings ok:', c.strategy.tf, c.strategy.lookbacks, c.strategy.er_min, c.strategy.edge_beta)"; then
      rm -f "$DIR/.env.tmp"; echo "settings refused - nothing changed"; exit 1
    fi
    mv "$DIR/.env.tmp" "$DIR/.env"
    sudo systemctl restart quant-engine && echo "paper engine restarted with $(basename "$F") (old settings in .env.bak)"
    ;;
  autodeploy-install)
    sudo tee /etc/systemd/system/autodeploy.service >/dev/null <<UNIT
[Unit]
Description=Test and deploy new commits from GitHub main

[Service]
Type=oneshot
User=$(whoami)
WorkingDirectory=$DIR
ExecStart=/bin/bash $DIR/engine/autodeploy.sh
UNIT
    sudo tee /etc/systemd/system/autodeploy.timer >/dev/null <<UNIT
[Unit]
Description=Check GitHub for bot updates every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
UNIT
    sudo systemctl daemon-reload && sudo systemctl enable --now autodeploy.timer
    echo "autodeploy: $(systemctl is-active autodeploy.timer) (checks GitHub every 5 minutes)"
    ;;
  autodeploy-remove)
    sudo systemctl disable --now autodeploy.timer && echo "autodeploy off"
    ;;
  autodeploy-status)
    echo "timer: $(systemctl is-active autodeploy.timer 2>/dev/null) · server at $(git -C "$DIR" log -1 --format='%h %s' | cut -c1-80)"
    [ -f "$DIR/engine_data/.autodeploy.failed" ] && echo "last failed update: $(cut -c1-7 "$DIR/engine_data/.autodeploy.failed") (see engine_data/autodeploy-tests.txt)"
    sudo journalctl -u autodeploy -n 5 --no-pager -o cat 2>/dev/null
    ;;
  rollback)
    P=$(cat "$DIR/engine_data/.autodeploy.previous" 2>/dev/null) || { echo "no previous version recorded"; exit 1; }
    sudo systemctl disable --now autodeploy.timer
    git -C "$DIR" checkout -q --detach "$P" && echo "back on ${P:0:7}; autodeploy paused (autodeploy-install to resume)"
    for s in md-collector quant-engine risk-watchdog quant-dashboard; do systemctl is-active --quiet $s && sudo systemctl restart $s; done
    ;;
  research-bg)
    TF="${2:-1h}"; shift 2
    pkill -f "engine.research" 2>/dev/null
    ENGINE_TF="$TF" WF_PROCS="${WF_PROCS:-1}" nohup nice -n 19 "$PY" -u -m engine.research "$@" \
      > "$DIR/research-$TF.txt" 2>&1 < /dev/null &
    echo "started $TF in the background. progress: bash engine.sh research-show $TF"
    ;;
  research-show)
    tail -n "${3:-30}" "$DIR/research-${2:-1h}.txt" 2>/dev/null || echo "no results yet"
    pgrep -f "engine.research" >/dev/null && echo "(still running)" || echo "(finished)"
    ;;
  set-tf)
    case "$2" in 15m|1h|4h|1d) ;; *) echo "timeframe must be one of 15m 1h 4h 1d"; exit 1;; esac
    touch "$DIR/.env"
    grep -v "^ENGINE_TF=" "$DIR/.env" > "$DIR/.env.tmp"; echo "ENGINE_TF=$2" >> "$DIR/.env.tmp"; mv "$DIR/.env.tmp" "$DIR/.env"
    sudo systemctl restart quant-engine && echo "paper engine now on $2"
    ;;
  audit-verify)
    "$PY" -c "
import glob, sys
from engine.obs.audit import verify_chain
bad = 0
for p in sorted(glob.glob('$DIR/engine_data/audit/audit-*.jsonl')):
    r = verify_chain(p)
    print(p.split('/')[-1], 'intact' if r is None else f'BROKEN at line {r}')
    bad += r is not None
sys.exit(1 if bad else 0)"
    ;;
  *)
    sed -n '2,14p' "$0"
    ;;
esac
