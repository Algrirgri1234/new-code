"""Fills TELEGRAM_TOKEN / TELEGRAM_CHAT_ID in .env.

It looks for the Telegram settings your existing bot already uses on this server,
asks you to confirm, then sends a test message. Nothing leaves this server.
"""
import os
import re
import sys
import time
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
ENV = HERE / ".env"
TOKEN_RE = re.compile(r"(?<![\w:])(\d{8,11}:[A-Za-z0-9_-]{35})(?![\w-])")
CHAT_RE = re.compile(r"(?i)chat[_ ]?id\W{0,8}(-?\d{5,16})")
SKIP_DIRS = {"venv", ".venv", "env", "node_modules", ".git", "__pycache__", ".cache", ".local", "snap",
             ".npm", ".rustup", ".cargo", "site-packages"}
EXTS = {".env", ".py", ".json", ".ini", ".cfg", ".toml", ".yaml", ".yml", ".txt", ".sh", ".service", ".conf", ""}


def read_env():
    vals = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                vals[k.strip()] = v.strip()
    return vals


def write_env(updates):
    lines = ENV.read_text(encoding="utf-8").splitlines() if ENV.exists() else []
    done = set()
    for i, line in enumerate(lines):
        k = line.split("=", 1)[0].strip() if "=" in line else None
        if k in updates:
            lines[i] = f"{k}={updates[k]}"
            done.add(k)
    lines += [f"{k}={v}" for k, v in updates.items() if k not in done]
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")


def candidate_files():
    roots = [Path.home(), Path("/etc/systemd/system"), Path("/opt")]
    for root in roots:
        if not root.exists():
            continue
        base_depth = len(root.parts)
        for dirpath, dirnames, filenames in os.walk(root):
            p = Path(dirpath)
            if HERE == p or HERE in p.parents:
                dirnames[:] = []
                continue
            if len(p.parts) - base_depth >= 4:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                f = p / fn
                if f.suffix.lower() in EXTS or fn.startswith(".env"):
                    try:
                        if f.stat().st_size < 1_000_000:
                            yield f
                    except OSError:
                        pass


def find_existing():
    found = []  # (mtime, token, chat, path)
    for f in candidate_files():
        try:
            text = f.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        toks = TOKEN_RE.findall(text)
        if not toks:
            continue
        chats = CHAT_RE.findall(text)
        found.append((f.stat().st_mtime, toks[0], chats[0] if chats else "", str(f)))
    found.sort(reverse=True)
    # also look for a chat id in sibling files of the token file (e.g. token in .env, chat id in config.py)
    out, seen = [], set()
    for mtime, tok, chat, path in found:
        if tok in seen:
            continue
        seen.add(tok)
        if not chat:
            for g in Path(path).parent.iterdir():
                try:
                    if g.is_file() and g.stat().st_size < 1_000_000:
                        m = CHAT_RE.findall(g.read_text(encoding="utf-8", errors="ignore"))
                        if m:
                            chat = m[0]
                            break
                except OSError:
                    pass
        out.append((tok, chat, path))
    return out


def find_chat_id(token):
    """Reads the bot's recent messages (without consuming them) to find your chat id."""
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", params={"timeout": 0}, timeout=15).json()
    except Exception:
        return ""
    for upd in reversed(r.get("result") or []):
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (upd.get(key) or {}).get("chat") or {}
            if chat.get("id"):
                return str(chat["id"])
    return ""


def mask(tok):
    return tok[:6] + "…" + tok[-4:]


def test_message(token, chat):
    """returns ("ok" | "refused" | "network", reason)"""
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": "✅ perps desk installed on your server · paper mode · starting now"},
                          timeout=15)
        if r.ok:
            return "ok", ""
        try:
            why = r.json().get("description", r.text[:120])
        except ValueError:
            why = r.text[:120]
        return "refused", why
    except Exception as e:
        return "network", str(e).replace(token, mask(token))[:150]


def ask(prompt, default="y"):
    try:
        a = input(prompt).strip().lower()
    except EOFError:
        a = ""
    return (a or default).startswith("y")


def classify(why):
    """What a Telegram refusal means: 'chat' (wrong chat id), 'start' (press Start / unblock) or 'token'."""
    w = why.lower()
    if "to the bot" in w or "to bots" in w or "chat not found" in w or "chat_id" in w:
        return "chat"
    if "forbidden" in w or "blocked" in w or "initiate" in w:
        return "start"
    return "token"


def check_format(tok):
    """Explains what is wrong with a typed token, or returns '' when it looks right."""
    if not tok:
        return "it is empty"
    if ":" not in tok:
        return "the colon (:) is missing"
    left, right = tok.split(":", 1)
    if not left.isdigit():
        return "the part before ':' must be numbers only"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", right):
        return "the part after ':' has a character a token can't have"
    if not 30 <= len(right) <= 40:
        return f"the part after ':' should be about 35 characters, you typed {len(right)}"
    return ""


def main():
    env = read_env()
    token, chat = env.get("TELEGRAM_TOKEN", ""), env.get("TELEGRAM_CHAT_ID", "")
    if os.environ.get("PERPS_NONINTERACTIVE"):   # set up from a script: check, never ask
        if not token:
            print("No Telegram token yet. Later run: bash telegram.sh")
            return
        status, why = test_message(token, chat) if chat else ("refused", "no chat id yet")
        if status == "ok":
            print("Telegram works ✅")
        else:
            print(f"Telegram isn't connected yet ({why}). Send any message to your bot in Telegram; it connects by itself.")
        return
    if token and chat:
        status, why = test_message(token, chat)
        if status in ("ok", "network"):
            print(f"Telegram already set ({mask(token)} -> {chat}) · test message: {status} {why}")
            return
        print(f"The saved Telegram settings don't work ({why}). Let's fix them.")
        kind = classify(why)
        if kind == "chat":
            chat = ""
        elif kind == "token":
            token = ""

    if not token:
        print("Looking for your existing Telegram bot settings on this machine…")
        cands = find_existing()
        if cands:
            for i, (tok, ch, path) in enumerate(cands[:5], 1):
                print(f"  [{i}] bot {mask(tok)} · chat {ch or '?'} · found in {path}")
            pick = 1
            if len(cands) > 1:
                try:
                    pick = int(input(f"Which one is your bot? [1-{min(5, len(cands))}, Enter = 1]: ") or 1)
                except (ValueError, EOFError):
                    pick = 1
            tok, ch, _ = cands[max(1, min(pick, len(cands))) - 1]
            if ask(f"Use bot {mask(tok)} with chat {ch or '?'}? [Y/n]: "):
                token, chat = tok, ch or chat
        else:
            print("  none found - type it below.")

    last = (token, chat)
    started = False
    for attempt in range(6):
        if not token:
            print("Get the token from BotFather in Telegram: /mybots -> your bot -> API Token.")
            token = input("Type your bot token, then Enter: ").strip().replace(" ", "")
            problem = check_format(token)
            if problem:
                print(f"That doesn't look like a bot token ({problem}). It looks like 1234567890:AAH... Try again.")
                token = ""
                continue
        if chat and token and chat == token.split(":", 1)[0]:
            print("That chat id is your bot's own number (the first part of the token), not yours.")
            chat = ""
        if not chat:
            chat = find_chat_id(token)
            if not chat:
                try:
                    input("Open your bot in Telegram, send it any message (like hi), then press Enter here... ")
                except EOFError:
                    pass
                chat = find_chat_id(token)
            if chat:
                print(f"Found your chat id: {chat}")
            else:
                chat = input("Couldn't find it. Type your chat id (numbers), then Enter: ").strip()
        last = (token, chat)
        status, why = test_message(token, chat)
        if status == "ok":
            write_env({"TELEGRAM_TOKEN": token, "TELEGRAM_CHAT_ID": chat})
            print("Test message sent ✅  check your Telegram.")
            return
        if status == "network":
            write_env({"TELEGRAM_TOKEN": token, "TELEGRAM_CHAT_ID": chat})
            print(f"⚠️ Couldn't reach Telegram right now ({why}). Saved these settings; the bot will use them.")
            return
        print(f"Telegram refused it: {why}")
        kind = classify(why)
        if kind == "chat":
            print("That chat id is wrong (it may be a bot's number). Finding yours…")
            chat = ""
        elif kind == "start" and not started:
            started = True
            try:
                input("Open your bot in Telegram, press Start (or unblock it), then press Enter here… ")
            except EOFError:
                pass
        elif kind == "start":
            chat = ""  # still refused after Start: look the chat id up again
        else:
            print("The token is wrong. Check it in BotFather and type it again.")
            token = ""
    write_env({"TELEGRAM_TOKEN": token or last[0], "TELEGRAM_CHAT_ID": chat or last[1]})
    print("⚠️ Not working yet. To try again: bash telegram.sh")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
