#!/usr/bin/env bash
# Apply a ready-made setting and restart the bot:
#   bash preset.sh slow | safest | careful | balanced | video [fresh] [KEY=VALUE ...]
#   "fresh" restarts the paper account at $100; KEY=VALUE pairs are applied on top of the preset
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NAME="$1"; shift
FRESH=""; EXTRA=()
for a in "$@"; do if [ "$a" = fresh ]; then FRESH=fresh; else EXTRA+=("$a"); fi; done
case "$NAME" in
  careful)   # fewest losses in the 3-day real-price test: score 80, far targets, 1% risk, trend rating BUY on 15m+1h
    bash "$DIR/set.sh" SPEED=fast FAST_MIN_SCORE=80 RISK_MODE=safe TP_MIN_R=1.5 TP_DEFAULT_R=2 TP_MAX_R=3 TREND_RATING=buy TREND_TFS=15m,1h MAX_COST_R=0 SESSION_STOP_PCT=0 RISK_PER_TRADE_PCT=1 ORDER_TYPE=market ALWAYS_ON=false ;;
  slow)      # only setting with a profit in the 14-day test: 5-minute candles, score 80, trend rating BUY, limit orders, all day
    bash "$DIR/set.sh" SPEED=normal MIN_SCORE=80 RISK_MODE=safe TP_MIN_R=1.5 TP_DEFAULT_R=2 TP_MAX_R=3 TREND_RATING=buy TREND_TFS=15m,1h MAX_COST_R=0 SESSION_STOP_PCT=0 RISK_PER_TRADE_PCT=1 ORDER_TYPE=limit LIMIT_WAIT_MIN=5 ALWAYS_ON=true ;;
  safest)    # smallest losses in the 3-night test: careful + skip fee-heavy trades + stop the night after -2% + 0.5% risk
    bash "$DIR/set.sh" SPEED=fast FAST_MIN_SCORE=80 RISK_MODE=safe TP_MIN_R=1.5 TP_DEFAULT_R=2 TP_MAX_R=3 TREND_RATING=buy TREND_TFS=15m,1h MAX_COST_R=0.6 SESSION_STOP_PCT=2 RISK_PER_TRADE_PCT=0.5 ORDER_TYPE=market ALWAYS_ON=false ;;
  balanced)  # more trades, more losses in the test
    bash "$DIR/set.sh" SPEED=fast FAST_MIN_SCORE=75 RISK_MODE=safe TP_MIN_R=1.5 TP_DEFAULT_R=2 TP_MAX_R=3 TREND_RATING=buy TREND_TFS=15m,1h MAX_COST_R=0 SESSION_STOP_PCT=0 RISK_PER_TRADE_PCT=1 ORDER_TYPE=market ALWAYS_ON=false ;;
  video)     # like the video: many fast trades, the video's leverage, no trend filter
    bash "$DIR/set.sh" SPEED=fast FAST_MIN_SCORE=65 RISK_MODE=video TP_MIN_R=1.0 TP_DEFAULT_R=1.5 TP_MAX_R=2.5 TREND_RATING=off MAX_COST_R=0 SESSION_STOP_PCT=0 RISK_PER_TRADE_PCT=1 ORDER_TYPE=market ALWAYS_ON=false ;;
  *) echo "use: bash preset.sh slow | safest | careful | balanced | video [fresh] [KEY=VALUE ...]"; exit 1 ;;
esac
[ ${#EXTRA[@]} -gt 0 ] && bash "$DIR/set.sh" "${EXTRA[@]}"

# A halted paper account (fell to the stop level) can't trade, so it starts fresh too. Old files are kept as backups.
if [ -f "$DIR/state.json" ] && grep -q '"halted": true' "$DIR/state.json"; then FRESH=fresh; echo "paper account was halted - starting fresh at the start balance"; fi
if [ "$FRESH" = fresh ]; then
  sudo -n systemctl stop perps-desk 2>/dev/null || pkill -f "$DIR/bot.py" 2>/dev/null
  sleep 2
  TS="$(date +%Y%m%d-%H%M)"
  [ -f "$DIR/state.json" ] && mv "$DIR/state.json" "$DIR/state.backup-$TS.json" && echo "old account saved as state.backup-$TS.json"
  [ -f "$DIR/trades.csv" ] && mv "$DIR/trades.csv" "$DIR/trades.backup-$TS.csv"
fi

bash "$DIR/run.sh"
echo "waiting 30s for the bot to start..."
sleep 30
echo
echo "service: $(systemctl is-active perps-desk 2>/dev/null)"
"$DIR/venv/bin/python" - "$DIR/state.json" <<'PY'
import json, sys
try:
    s = json.load(open(sys.argv[1]))
    print(f"paper account: ${s['bankroll']:.2f} (start ${s['start_balance']:.0f}) · trades {s['trades']} · "
          f"{s['wins']}W {s['losses']}L · halted: {s['halted']}")
except Exception:
    print("paper account: new")
PY
grep -v -i token "$DIR/bot.log" 2>/dev/null | tail -n 12
