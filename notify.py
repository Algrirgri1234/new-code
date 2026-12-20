"""Telegram alerts (falls back to the log when no token is set).

If the saved chat id is wrong (for example the bot's own number), the bot fixes it by
itself: it reads the bot's recent messages and uses the chat of whoever wrote to it.
So the user only has to send the bot any message.
"""
import logging
import os
import re
import time

import requests

log = logging.getLogger("bot")
ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def _chat_problem(desc):
    w = (desc or "").lower()
    return any(k in w for k in ("to the bot", "to bots", "chat not found", "chat_id", "initiate", "blocked"))


def _save_chat(chat):
    try:
        lines = open(ENV_PATH, encoding="utf-8").read().splitlines() if os.path.exists(ENV_PATH) else []
        for i, line in enumerate(lines):
            if re.match(r"\s*TELEGRAM_CHAT_ID\s*=", line):
                lines[i] = f"TELEGRAM_CHAT_ID={chat}"
                break
        else:
            lines.append(f"TELEGRAM_CHAT_ID={chat}")
        with open(ENV_PATH, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError as e:
        log.warning("could not save the chat id to .env: %s", e)


class Notifier:
    def __init__(self, cfg):
        self.token = cfg.TELEGRAM_TOKEN
        self.chat = str(cfg.TELEGRAM_CHAT_ID or "")
        self.enabled = bool(self.token)
        self.base = f"https://api.telegram.org/bot{self.token}"
        self.broken = self.enabled and (not self.chat or self.chat == self.token.split(":", 1)[0])
        self.last_heal = 0.0
        self.waiting_noted = False

    def _clean(self, e):
        return str(e).replace(self.token, "<token>") if self.token else str(e)

    def _post(self, method, data, files=None, timeout=15):
        r = requests.post(f"{self.base}/{method}", data=data, files=files, timeout=timeout)
        if r.ok:
            return True, ""
        try:
            return False, r.json().get("description", r.text[:200])
        except ValueError:
            return False, r.text[:200]

    def _failed(self, desc):
        log.warning("telegram refused: %s", desc)
        if _chat_problem(desc):
            if not self.broken:
                log.warning("the saved chat id doesn't work; send any message to the bot in Telegram and it will fix itself")
            self.broken = True

    def text(self, msg):
        log.info("ALERT | %s", msg.replace("\n", " | "))
        if not self.enabled or self.broken:
            return
        try:
            ok, desc = self._post("sendMessage", {"chat_id": self.chat, "text": msg[:4000],
                                                  "disable_web_page_preview": "true"})
            if not ok:
                self._failed(desc)
        except Exception as e:
            log.warning("telegram send failed: %s", self._clean(e))

    def photo(self, path, caption):
        log.info("CARD  | %s | %s", path, caption.replace("\n", " | "))
        if not self.enabled or self.broken:
            return
        try:
            with open(path, "rb") as f:
                ok, desc = self._post("sendPhoto", {"chat_id": self.chat, "caption": caption[:1000]},
                                      files={"photo": f}, timeout=30)
            if not ok:
                self._failed(desc)
                if not self.broken:
                    self.text(caption)
        except Exception as e:
            log.warning("telegram photo failed: %s", self._clean(e))
            self.text(caption)

    def find_chat(self):
        """Chat id of the latest message sent to the bot (read without consuming it)."""
        r = requests.get(f"{self.base}/getUpdates", params={"timeout": 0}, timeout=15).json()
        for upd in reversed(r.get("result") or []):
            for key in ("message", "edited_message", "my_chat_member", "channel_post"):
                chat = (upd.get(key) or {}).get("chat") or {}
                if chat.get("id"):
                    return str(chat["id"])
        return ""

    def maintain(self, now=None):
        """Called every loop. Returns True when a broken chat id was just fixed."""
        now = time.time() if now is None else now
        if not (self.enabled and self.broken) or now - self.last_heal < 60:
            return False
        self.last_heal = now
        try:
            chat = self.find_chat()
        except Exception as e:
            log.warning("chat lookup failed: %s", self._clean(e))
            return False
        if not chat:
            if not self.waiting_noted:
                self.waiting_noted = True
                log.info("waiting for you to send any message to the bot in Telegram")
            return False
        try:
            ok, desc = self._post("sendMessage", {"chat_id": chat,
                                                  "text": "✅ Telegram connected · perps desk is running"})
        except Exception as e:
            log.warning("telegram send failed: %s", self._clean(e))
            return False
        if not ok:
            log.warning("still refused for chat %s: %s", chat, desc)
            return False
        if chat != self.chat:
            _save_chat(chat)
        self.chat, self.broken = chat, False
        log.info("telegram chat id set to %s", chat)
        return True
