"""Telegram control panel for the trading bot.

Token: env TELEGRAM_TOKEN, or the BOT_TOKEN secret in Supabase Vault.
Only the chat in TELEGRAM_CHAT_ID can control the bot. Send /start once to
learn your chat id, put it in Railway Variables, and redeploy.

Commands: /status /scan /positions /history /pause /resume /help
"""
import logging
import os
import threading
import time

import requests

import storage

log = logging.getLogger("telegram")

HELP = ("الأوامر:\n"
        "/status - حالة البوت والرصيد\n"
        "/positions - الصفقات المفتوحة\n"
        "/scan - أقوى الفرص دلوقتي\n"
        "/history - آخر 10 عمليات\n"
        "/pause - إيقاف فتح صفقات جديدة\n"
        "/resume - تشغيل فتح الصفقات تاني")


class Telegram:
    def __init__(self):
        self.token = os.getenv("TELEGRAM_TOKEN") or storage.vault_secret("BOT_TOKEN")
        chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.chat = int(chat) if chat.lstrip("-").isdigit() else None
        self.handlers = {}

    @property
    def enabled(self):
        return bool(self.token)

    def _call(self, method, **kw):
        r = requests.post(f"https://api.telegram.org/bot{self.token}/{method}", json=kw, timeout=40)
        if not r.ok:  # never log the URL: it contains the token
            raise RuntimeError(f"Telegram {method} HTTP {r.status_code}")
        return r.json()["result"]

    def send(self, text: str, chat=None):
        log.info(text.replace("\n", " | "))
        target = chat or self.chat
        if not (self.enabled and target):
            return
        try:
            self._call("sendMessage", chat_id=target, text=text[:4000])
        except Exception as e:
            log.warning("send failed: %s", e)

    def command(self, name):
        def deco(fn):
            self.handlers[name] = fn
            return fn
        return deco

    def _handle(self, msg):
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        chat_id = msg["chat"]["id"]
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/start" and self.chat is None:
            self.send(f"chat id بتاعك: {chat_id}\nحطه في Railway Variables باسم TELEGRAM_CHAT_ID "
                      "واعمل Redeploy، بعدها البوت هيرد عليك إنت بس.", chat=chat_id)
            return
        if chat_id != self.chat:
            return  # ignore everyone else
        fn = self.handlers.get(cmd)
        if cmd in ("/start", "/help") or fn is None:
            self.send(HELP)
            return
        try:
            self.send(fn())
        except Exception as e:
            log.exception("command %s failed", cmd)
            self.send(f"حصل خطأ: {type(e).__name__}")

    def _poll(self):
        offset = 0
        try:
            self._call("deleteWebhook")
            self._call("setMyCommands", commands=[
                {"command": c.strip("/"), "description": d} for c, d in [
                    ("/status", "حالة البوت والرصيد"), ("/positions", "الصفقات المفتوحة"),
                    ("/scan", "أقوى الفرص دلوقتي"), ("/history", "آخر العمليات"),
                    ("/pause", "إيقاف الصفقات الجديدة"), ("/resume", "تشغيل الصفقات")]])
        except Exception as e:
            log.warning("telegram setup: %s", e)
        while True:
            try:
                for u in self._call("getUpdates", offset=offset, timeout=25,
                                    allowed_updates=["message"]):
                    offset = u["update_id"] + 1
                    if u.get("message"):
                        threading.Thread(target=self._handle, args=(u["message"],),
                                         daemon=True).start()
            except Exception as e:
                log.warning("polling error: %s", e if isinstance(e, RuntimeError) else type(e).__name__)
                time.sleep(5)

    def _run(self):
        while not self.token:  # Vault may be unreachable for a moment; keep trying
            log.warning("No Telegram token yet (TELEGRAM_TOKEN or Vault BOT_TOKEN); retry in 30s")
            time.sleep(30)
            self.token = os.getenv("TELEGRAM_TOKEN") or storage.vault_secret("BOT_TOKEN")
        try:
            me = self._call("getMe")
            log.info("Telegram connected as @%s", me.get("username"))
        except Exception as e:
            log.error("Telegram token rejected: %s", e)
        self._poll()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
