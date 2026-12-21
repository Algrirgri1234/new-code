"""Alerts to Telegram (and the log), rate-limited per incident so a flapping problem can't flood the chat."""
from __future__ import annotations

import logging
import threading
from typing import Dict

import requests

from ..core.bus import EventBus
from ..core.events import Alert

log = logging.getLogger("engine.alerts")
ICON = {"info": "ℹ️", "warn": "⚠️", "error": "❗", "critical": "🛑"}


class AlertSink:
    def __init__(self, bus: EventBus, token: str = "", chat: str = "", min_gap_s: float = 600.0, send=None):
        self.token, self.chat, self.min_gap_ms = token, chat, int(min_gap_s * 1000)
        self.last: Dict[str, int] = {}
        self.sent = []
        self._send = send or self._telegram
        bus.subscribe(Alert, self.on_alert)

    def on_alert(self, a: Alert) -> None:
        getattr(log, {"info": "info", "warn": "warning"}.get(a.level, "error"))(a.text)
        key = a.key or a.text[:40]
        if a.level != "critical" and a.t - self.last.get(key, -10**15) < self.min_gap_ms:
            return
        self.last[key] = a.t
        text = f"{ICON.get(a.level, '')} engine: {a.text}"
        self.sent.append(text)
        self._send(text)

    def _telegram(self, text: str) -> None:
        if not self.token or not self.chat:
            return

        def go():
            try:
                requests.post(f"https://api.telegram.org/bot{self.token}/sendMessage",
                              json={"chat_id": self.chat, "text": text[:4000]}, timeout=10)
            except Exception as e:
                log.warning("telegram failed: %s", type(e).__name__)
        threading.Thread(target=go, daemon=True).start()
