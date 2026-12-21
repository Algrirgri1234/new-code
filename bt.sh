#!/usr/bin/env bash
# Run a backtest in the background (it keeps going if the window closes) and follow its output.
#   bash bt.sh 336 compare4 normal        later, to see it again:  cat ~/new-code/bt.txt
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"
pkill -f "python.*backtest.py" 2>/dev/null
nohup "$DIR/venv/bin/python" -u "$DIR/backtest.py" "$@" > "$DIR/bt.txt" 2>&1 &
sleep 2
tail -n +1 -f "$DIR/bt.txt"
