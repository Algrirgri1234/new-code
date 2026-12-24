#!/usr/bin/env bash
# Auto-deploy: run by a systemd timer every 5 minutes on the server.
# If main on GitHub has new commits: test them in a separate checkout first; only if every test passes,
# fast-forward the live checkout and restart just the services whose code changed. Telegram says what happened.
# A failing update is never deployed; the running bot stays on the last good version.
set -u
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"
PY="$DIR/venv/bin/python"; [ -x "$PY" ] || PY="$(command -v python3)"
SYSTEMCTL="${SYSTEMCTL:-sudo systemctl}"
LOCK="$DIR/engine_data/.autodeploy.lock"
mkdir -p "$DIR/engine_data"
exec 9>"$LOCK"; flock -n 9 || exit 0                       # one run at a time

tg() { "$PY" - "$1" <<'PYEOF' >/dev/null 2>&1 || true
import sys
from engine.dashboard.server import _settings, send_telegram
c = _settings()
send_telegram(c.telegram_token, c.telegram_chat, sys.argv[1])
PYEOF
}

git fetch -q origin main 2>/dev/null || exit 0
OLD=$(git rev-parse HEAD); NEW=$(git rev-parse origin/main)
[ "$OLD" = "$NEW" ] && exit 0
if ! git merge-base --is-ancestor "$OLD" "$NEW"; then
  [ -f "$DIR/engine_data/.autodeploy.diverged" ] || tg "⚠️ تحديث تلقائي: السيرفر فيه تعديلات محلية غير موجودة في GitHub، ما حدّثت شي. يحتاج تدخّل."
  touch "$DIR/engine_data/.autodeploy.diverged"; exit 0
fi
rm -f "$DIR/engine_data/.autodeploy.diverged"
[ "$(cat "$DIR/engine_data/.autodeploy.failed" 2>/dev/null)" = "$NEW" ] && exit 0   # already failed: wait for a fix

SUBJECT=$(git log -1 --format=%s "$NEW" | cut -c1-120)
TEST="$DIR/engine_data/.autodeploy-test"
rm -rf "$TEST"; git worktree prune
git worktree add -q --detach "$TEST" "$NEW" || exit 0
if git diff --name-only "$OLD" "$NEW" | grep -q '^requirements.txt$'; then
  "$PY" -m pip install -q -r "$TEST/requirements.txt" >/dev/null 2>&1
fi
if ! (cd "$TEST" && nice -n 10 "$PY" -m pytest -q -x tests > "$DIR/engine_data/autodeploy-tests.txt" 2>&1); then
  echo "$NEW" > "$DIR/engine_data/.autodeploy.failed"
  tg "❌ تحديث ما انشغّل لأن الاختبارات فشلت (${NEW:0:7}): $SUBJECT
البوت باقي على النسخة السابقة. التفاصيل: engine_data/autodeploy-tests.txt"
  git worktree remove --force "$TEST" >/dev/null 2>&1; exit 0
fi
PASSED=$(grep -Eo '[0-9]+ passed' "$DIR/engine_data/autodeploy-tests.txt" | tail -1)
git worktree remove --force "$TEST" >/dev/null 2>&1
git merge -q --ff-only "$NEW" || exit 0

CHANGED=$(git diff --name-only "$OLD" "$NEW")
restart=()
has() { echo "$CHANGED" | grep -Eq "$1"; }
active() { systemctl is-active --quiet "$1" 2>/dev/null; }
if has '^engine/(core|data|collector\.py|config\.py)'; then active md-collector && restart+=(md-collector); fi
if has '^engine/' ; then active quant-engine && restart+=(quant-engine); fi
if has '^engine/(watchdog\.py|core|config\.py)'; then active risk-watchdog && restart+=(risk-watchdog); fi
if has '^engine/dashboard/'; then active quant-dashboard && restart+=(quant-dashboard); fi
for s in "${restart[@]}"; do $SYSTEMCTL restart "$s"; done
sleep 20
bad=()
for s in "${restart[@]}"; do active "$s" || bad+=("$s"); done
if [ ${#bad[@]} -gt 0 ]; then
  tg "⚠️ تحديث ${NEW:0:7} انشغّل لكن هالخدمات ما اشتغلت: ${bad[*]}. ارجع للنسخة السابقة: bash engine.sh rollback"
else
  tg "✅ تحديث تلقائي (${NEW:0:7}): $SUBJECT
الاختبارات: ${PASSED:-ok} · أعدت تشغيل: ${restart[*]:-ما يحتاج}"
fi
echo "$OLD" > "$DIR/engine_data/.autodeploy.previous"
