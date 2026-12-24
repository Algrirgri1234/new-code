"""Telegram command center: buttons in the owner's chat to close everything, pause futures or spot, and get the
daily performance report.

Security
- Only the configured chat (TELEGRAM_CHAT_ID) can command the bot. Anything from any other chat or user is ignored
  and logged (without its content), never answered, so a stranger can't even learn that the bot listens.
- PANIC CLOSE ALL asks "are you sure?" first; the confirmation button only works for 2 minutes.
- The poller thread only reads Telegram and queues actions; the engine's own loop carries them out, so nothing
  touches trading state from another thread.
- The update offset is saved, so an old button press is never executed again after a restart.
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections import defaultdict
from typing import Callable, Dict, List, Optional

log = logging.getLogger("engine.telegram")
CONFIRM_MS = 120_000


class TelegramClient:
    def __init__(self, token: str, post: Optional[Callable[[str, dict, float], dict]] = None):
        self.token = token
        self._post = post or self._http

    def _http(self, method: str, payload: dict, timeout: float) -> dict:
        import requests
        r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}", json=payload, timeout=timeout)
        return r.json()

    def call(self, method: str, payload: dict, timeout: float = 15.0) -> dict:
        try:
            return self._post(method, payload, timeout) or {}
        except Exception as e:                       # the token is in the URL: never log the exception text
            log.warning("telegram %s failed: %s", method, type(e).__name__)
            return {}


class Poller(threading.Thread):
    """Long-polls getUpdates and queues commands from the owner's chat only."""

    def __init__(self, client: TelegramClient, owner_chat: str, out: "queue.Queue", offset_path: Optional[str]):
        super().__init__(daemon=True)
        self.client, self.owner, self.out, self.offset_path = client, str(owner_chat), out, offset_path
        self.offset = 0
        if offset_path and os.path.exists(offset_path):
            try:
                self.offset = int(open(offset_path).read().strip() or 0)
            except (OSError, ValueError):
                self.offset = 0
        self.stop_flag = threading.Event()
        self.ignored = 0

    def handle(self, upd: dict) -> None:
        if "callback_query" in upd:
            cq = upd["callback_query"]
            chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
            if chat != self.owner or str((cq.get("from") or {}).get("id", "")) != self.owner:
                self.ignored += 1
                log.warning("ignored a button press from an unknown chat")
                return
            self.out.put({"kind": "button", "data": str(cq.get("data", ""))[:64], "callback_id": cq.get("id"),
                          "message_id": (cq.get("message") or {}).get("message_id")})
        elif "message" in upd:
            m = upd["message"]
            if str((m.get("chat") or {}).get("id", "")) != self.owner:
                self.ignored += 1
                log.warning("ignored a message from an unknown chat")
                return
            self.out.put({"kind": "text", "text": str(m.get("text", ""))[:200]})

    def poll_once(self, timeout: int = 50) -> int:
        r = self.client.call("getUpdates", {"offset": self.offset, "timeout": timeout,
                                            "allowed_updates": ["message", "callback_query"]}, timeout=timeout + 10)
        updates = r.get("result") or []
        for upd in updates:
            self.offset = max(self.offset, int(upd.get("update_id", 0)) + 1)
            self.handle(upd)
        if updates and self.offset_path:
            with open(self.offset_path, "w") as f:
                f.write(str(self.offset))
        return len(updates)

    def run(self) -> None:
        while not self.stop_flag.is_set():
            if self.poll_once() == 0:
                time.sleep(1)


# ---------------------------------------------------------------- what the buttons do
def menu_markup(control) -> dict:
    fut = "▶️ تشغيل العقود الآجلة" if control.state["futures"]["paused"] else "⏸️ إيقاف العقود الآجلة"
    spot = "▶️ تشغيل السبوت" if control.state["spot"]["paused"] else "⏸️ إيقاف السبوت"
    return {"inline_keyboard": [
        [{"text": "🛑 إغلاق كل شي الحين", "callback_data": "panic"}],
        [{"text": fut, "callback_data": "pause_futures"}, {"text": spot, "callback_data": "pause_spot"}],
        [{"text": "📊 تقرير الأداء", "callback_data": "report"}, {"text": "📈 الحالة", "callback_data": "status"}]]}


def performance_text(closed: List[list], equity_points: List[list], equity: float, start_equity: float,
                     positions: Dict[str, dict], balances: Dict[str, float], now_ms: int) -> str:
    """closed: [[t, symbol, pnl after fees], ...] from the venue; equity_points: [[t, equity], ...]."""
    day0 = now_ms - now_ms % 86_400_000
    lines = ["📊 تقرير الأداء (تداول تجريبي)"]
    for label, rows in (("اليوم", [c for c in closed if c[0] >= day0]), ("من البداية", closed)):
        pnl = [float(c[2]) for c in rows]
        if pnl:
            wins = sum(1 for x in pnl if x > 0)
            lines.append(f"{label}: {len(pnl)} صفقة مقفلة · نسبة الربح {100 * wins / len(pnl):.0f}% · "
                         f"صافي {sum(pnl):+,.2f}$")
        else:
            lines.append(f"{label}: ما فيه صفقات مقفلة")
    peak, mdd = None, 0.0
    for _, e in equity_points:
        peak = e if peak is None else max(peak, e)
        mdd = max(mdd, 1 - e / peak if peak else 0.0)
    lines.append(f"رأس المال {equity:,.2f}$ ({100 * (equity / start_equity - 1):+.2f}%) · أكبر هبوط {100 * mdd:.2f}%")
    by: Dict[str, float] = defaultdict(float)
    for c in closed:
        by[c[1]] += float(c[2])
    for s, p in positions.items():
        by[s] += p.get("upnl", 0.0)
    if by:
        lines.append("الربح حسب العملة (المقفل + المفتوح):")
        for s, v in sorted(by.items(), key=lambda kv: -abs(kv[1]))[:12]:
            lines.append(f"  {s}: {v:+,.2f}$")
    lines.append("المحافظ: " + " · ".join(f"{k} {v:,.2f}$" for k, v in balances.items()))
    return "\n".join(lines)


class CommandCenter:
    """Runs in the engine loop. `actions` gives it what it needs from the engine without importing it."""

    def __init__(self, client: TelegramClient, owner_chat: str, control, actions: Dict[str, Callable]):
        self.client, self.chat, self.control, self.a = client, str(owner_chat), control, actions
        self.panic_asked_at = 0

    def send(self, text: str, markup: Optional[dict] = None) -> dict:
        p = {"chat_id": self.chat, "text": text[:4000], "disable_web_page_preview": True}
        if markup:
            p["reply_markup"] = markup
        return self.client.call("sendMessage", p)

    def edit(self, message_id, text: str, markup: Optional[dict] = None) -> None:
        p = {"chat_id": self.chat, "message_id": message_id, "text": text[:4000]}
        if markup:
            p["reply_markup"] = markup
        self.client.call("editMessageText", p)

    def handle(self, cmd: dict, now_ms: int) -> str:
        if cmd["kind"] == "text":
            self.send("لوحة التحكم بالبوت (تجريبي):", menu_markup(self.control))
            return "menu"
        data, mid = cmd["data"], cmd.get("message_id")
        if cmd.get("callback_id"):
            self.client.call("answerCallbackQuery", {"callback_query_id": cmd["callback_id"]})
        if data == "panic":
            self.panic_asked_at = now_ms
            self.edit(mid, "⚠️ متأكد؟ بيلغي كل الأوامر، ويقفل كل المراكز بسعر السوق، ويوقف التداول لين تشغّله.",
                      {"inline_keyboard": [[{"text": "✅ نعم، أقفل كل شي", "callback_data": "panic_yes"},
                                            {"text": "↩️ لا", "callback_data": "menu"}]]})
            return "panic_asked"
        if data == "panic_yes":
            if not self.panic_asked_at or now_ms - self.panic_asked_at > CONFIRM_MS:
                self.edit(mid, "انتهت مهلة التأكيد. اضغط 🛑 مرة ثانية إذا تبغى.", menu_markup(self.control))
                return "panic_expired"
            self.panic_asked_at = 0
            for m in ("futures", "spot"):
                self.control.set(m, True, "panic close from Telegram")
            res = self.a["panic"]()
            self.edit(mid, f"🛑 تم: ألغيت {res.get('orders', 0)} أمر، وأرسلت إغلاق {res.get('positions', 0)} مركز بسعر السوق. "
                           f"التداول موقف. للتشغيل: اضغط ▶️.", menu_markup(self.control))
            return "panic_done"
        if data in ("pause_futures", "pause_spot"):
            m = data.split("_", 1)[1]
            on = self.control.toggle(m, "paused from Telegram")
            name = "العقود الآجلة" if m == "futures" else "السبوت"
            note = "" if self.a["has_market"](m) else " (ما فيه سوق سبوت مفعّل للحين)"
            self.edit(mid, f"{'⏸️ أوقفت' if on else '▶️ شغّلت'} {name}{note}. "
                           f"{'ما ينفتح مركز جديد، والإغلاق مسموح.' if on else ''}", menu_markup(self.control))
            return f"{m}_{'paused' if on else 'resumed'}"
        if data == "report":
            self.send(self.a["report"]())
            return "report"
        if data == "status":
            self.send(self.a["status"](), menu_markup(self.control))
            return "status"
        if data == "menu":
            self.panic_asked_at = 0
            self.edit(mid, "لوحة التحكم بالبوت (تجريبي):", menu_markup(self.control))
            return "menu"
        return "unknown"
