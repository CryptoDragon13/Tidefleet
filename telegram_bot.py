"""Telegram transport: long polling, buttons, edits, deletes.

Token: env TELEGRAM_TOKEN, or the BOT_TOKEN secret in Supabase Vault.
Only the chat in TELEGRAM_CHAT_ID can use the bot. If it is not set,
/start answers with your chat id so you can add it in Railway Variables.
"""
import logging
import os
import threading
import time

import requests

import storage

log = logging.getLogger("telegram")


def keyboard(rows) -> dict:
    """rows: [[(text, callback_data), ...], ...]"""
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows if row]}


class Telegram:
    def __init__(self):
        self.token = os.getenv("TELEGRAM_TOKEN") or storage.vault_secret("BOT_TOKEN")
        chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.chat = int(chat) if chat.lstrip("-").isdigit() else None
        self.on_message = None        # fn(message dict)
        self.on_callback = None       # fn(callback_query dict)
        self._local = threading.local()

    @property
    def enabled(self):
        return bool(self.token)

    def _http(self) -> requests.Session:
        """One kept-alive HTTPS connection per thread (a new TLS handshake to Telegram
        on every call costs several round trips from the server)."""
        s = getattr(self._local, "s", None)
        if s is None:
            s = self._local.s = requests.Session()
        return s

    def api(self, method, **kw):
        r = self._http().post(f"https://api.telegram.org/bot{self.token}/{method}", json=kw, timeout=40)
        if not r.ok:                  # never log the URL: it contains the token
            desc = ""
            try:
                desc = r.json().get("description", "")
            except Exception:
                pass
            raise RuntimeError(f"Telegram {method} HTTP {r.status_code} {desc}"[:200])
        return r.json()["result"]

    def send(self, text: str, kb=None, chat=None, html: bool = False) -> int | None:
        target = chat or self.chat
        if not (self.enabled and target):
            log.info(text.replace("\n", " | ")[:300])
            return None
        try:
            kw = {"chat_id": target, "text": text[:4000], "disable_web_page_preview": True}
            if html:
                kw["parse_mode"] = "HTML"
            if kb:
                kw["reply_markup"] = kb
            return self.api("sendMessage", **kw)["message_id"]
        except Exception as e:
            log.warning("send failed: %s", e)
            return None

    def notify(self, text: str):
        self.send(text)

    def edit(self, chat, message_id, text: str, kb=None, html: bool = False) -> bool:
        try:
            kw = {"chat_id": chat, "message_id": message_id, "text": text[:4000],
                  "disable_web_page_preview": True}
            if html:
                kw["parse_mode"] = "HTML"
            if kb:
                kw["reply_markup"] = kb
            self.api("editMessageText", **kw)
            return True
        except Exception as e:
            if "not modified" in str(e):
                return True
            return False

    def answer(self, callback_id, text: str | None = None):
        """Stop the button's loading spinner, in the background so the real work starts now."""
        def run():
            try:
                kw = {"callback_query_id": callback_id}
                if text:
                    kw["text"] = text[:190]
                self.api("answerCallbackQuery", **kw)
            except Exception:
                pass
        threading.Thread(target=run, daemon=True).start()

    def delete(self, chat, message_id) -> bool:
        try:
            self.api("deleteMessage", chat_id=chat, message_id=message_id)
            return True
        except Exception:
            return False

    def _dispatch(self, u: dict):
        if "callback_query" in u:
            cq = u["callback_query"]
            chat = (cq.get("message") or {}).get("chat", {}).get("id")
            if self.chat is None or chat != self.chat:
                self.answer(cq["id"])
                return
            if self.on_callback:
                self.on_callback(cq)
            return
        msg = u.get("message")
        if not msg:
            return
        chat_id = msg["chat"]["id"]
        if self.chat is None:
            if (msg.get("text") or "").startswith("/start"):
                self.send(f"chat id بتاعك: {chat_id}\nحطه في Railway Variables باسم TELEGRAM_CHAT_ID "
                          "واعمل Redeploy، بعدها البوت هيرد عليك إنت بس.", chat=chat_id)
            return
        if chat_id != self.chat:
            return                    # ignore everyone else
        if self.on_message:
            self.on_message(msg)

    def _poll(self):
        offset = 0
        try:
            self.api("deleteWebhook")
            self.api("setMyCommands", commands=[
                {"command": "menu", "description": "لوحة التحكم"},
                {"command": "status", "description": "الحالة والرصيد"},
                {"command": "positions", "description": "الصفقات المفتوحة"}])
        except Exception as e:
            log.warning("telegram setup: %s", e)
        while True:
            try:
                for u in self.api("getUpdates", offset=offset, timeout=25,
                                  allowed_updates=["message", "callback_query"]):
                    offset = u["update_id"] + 1
                    t0 = time.time()
                    try:
                        self._dispatch(u)    # in order, so multi-step inputs stay in order
                    except Exception:
                        log.exception("update handling failed")
                    took = time.time() - t0
                    what = (u.get("callback_query") or {}).get("data") or "message"
                    (log.warning if took > 1.5 else log.info)("update %s handled in %.2fs", what, took)
            except Exception as e:
                log.warning("polling error: %s", e if isinstance(e, RuntimeError) else type(e).__name__)
                time.sleep(5)

    def _run(self):
        while not self.token:
            log.warning("No Telegram token yet (TELEGRAM_TOKEN or Vault BOT_TOKEN); retry in 30s")
            time.sleep(30)
            self.token = os.getenv("TELEGRAM_TOKEN") or storage.vault_secret("BOT_TOKEN")
        try:
            log.info("Telegram connected as @%s", self.api("getMe").get("username"))
        except Exception as e:
            log.error("Telegram token rejected: %s", e)
        self._poll()

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
