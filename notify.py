"""Telegram alerts (falls back to the log when no token is set)."""
import logging

import requests

log = logging.getLogger("bot")


class Notifier:
    def __init__(self, cfg):
        self.token = cfg.TELEGRAM_TOKEN
        self.chat = cfg.TELEGRAM_CHAT_ID
        self.enabled = bool(self.token and self.chat)
        self.base = f"https://api.telegram.org/bot{self.token}"

    def text(self, msg):
        log.info("ALERT | %s", msg.replace("\n", " | "))
        if not self.enabled:
            return
        try:
            r = requests.post(f"{self.base}/sendMessage",
                              data={"chat_id": self.chat, "text": msg[:4000], "disable_web_page_preview": "true"},
                              timeout=15)
            if not r.ok:
                log.warning("telegram error %s: %s", r.status_code, r.text[:200])
        except Exception as e:
            log.warning("telegram send failed: %s", self._clean(e))

    def _clean(self, e):
        return str(e).replace(self.token, "<token>") if self.token else str(e)

    def photo(self, path, caption):
        log.info("CARD  | %s | %s", path, caption.replace("\n", " | "))
        if not self.enabled:
            return
        try:
            with open(path, "rb") as f:
                r = requests.post(f"{self.base}/sendPhoto",
                                  data={"chat_id": self.chat, "caption": caption[:1000]},
                                  files={"photo": f}, timeout=30)
            if not r.ok:
                log.warning("telegram photo error %s: %s", r.status_code, r.text[:200])
                self.text(caption)
        except Exception as e:
            log.warning("telegram photo failed: %s", self._clean(e))
            self.text(caption)
