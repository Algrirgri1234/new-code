#!/usr/bin/env bash
# Apply a ready-made setting and restart the bot:   bash preset.sh careful | balanced | video
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
case "$1" in
  careful)   # fewest losses in the 3-day real-price test: score 80, far targets, 1% risk, trend rating BUY
    bash "$DIR/set.sh" SPEED=fast FAST_MIN_SCORE=80 RISK_MODE=safe TP_MIN_R=1.5 TP_DEFAULT_R=2 TP_MAX_R=3 TREND_RATING=buy ;;
  balanced)  # more trades, more losses in the test
    bash "$DIR/set.sh" SPEED=fast FAST_MIN_SCORE=75 RISK_MODE=safe TP_MIN_R=1.5 TP_DEFAULT_R=2 TP_MAX_R=3 TREND_RATING=buy ;;
  video)     # like the video: many fast trades, the video's leverage, no trend filter
    bash "$DIR/set.sh" SPEED=fast FAST_MIN_SCORE=65 RISK_MODE=video TP_MIN_R=1.0 TP_DEFAULT_R=1.5 TP_MAX_R=2.5 TREND_RATING=off ;;
  *) echo "use: bash preset.sh careful | balanced | video"; exit 1 ;;
esac
bash "$DIR/run.sh"
