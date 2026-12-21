"""Encrypted storage for exchange API keys entered from Telegram.

1st choice: Supabase Vault (same place the Telegram BOT_TOKEN lives). Vault
encrypts secrets with a key that is not stored in the database tables.
2nd choice: Fernet encryption with ENCRYPTION_KEY from Railway Variables.
Keys are never written in plain text and never logged.
"""
import base64
import hashlib
import json
import logging
import os

import storage

log = logging.getLogger("secrets")
PREFIX = "tradebot_account_"


def _fernet():
    key = os.getenv("ENCRYPTION_KEY")
    if not key:
        return None
    from cryptography.fernet import Fernet
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def _name(env: str, venue: str) -> str:
    return f"{PREFIX}{venue}_{env}"


def save_account(env: str, creds: dict) -> str:
    """Store an account ({exchange, ...keys}) per venue and environment.
    Returns where it was stored."""
    name = _name(env, creds["exchange"])
    text = json.dumps(creds)
    if storage.DB:
        try:
            with storage.connect() as db:
                row = db.execute("SELECT id FROM vault.secrets WHERE name=%s", (name,)).fetchone()
                if row:
                    db.execute("SELECT vault.update_secret(%s, %s)", (row[0], text))
                else:
                    db.execute("SELECT vault.create_secret(%s, %s, %s)",
                               (text, name, "Trading bot exchange account"))
            storage.delete("secret:" + name)
            return "Supabase Vault"
        except Exception as e:
            log.warning("vault save failed: %s", type(e).__name__)
    f = _fernet()
    if f:
        storage.put("secret:" + name, f.encrypt(text.encode()).decode())
        return "تشفير ENCRYPTION_KEY"
    raise RuntimeError("مفيش مكان آمن أخزن فيه المفاتيح: Supabase Vault مش متاح "
                       "ومفيش ENCRYPTION_KEY في Railway Variables")


def _load(name: str) -> dict | None:
    if storage.DB:
        try:
            with storage.connect() as db:
                row = db.execute("SELECT decrypted_secret FROM vault.decrypted_secrets "
                                 "WHERE name=%s", (name,)).fetchone()
            if row and row[0]:
                return json.loads(row[0])
        except Exception as e:
            log.warning("vault read failed: %s", type(e).__name__)
    blob = storage.get("secret:" + name)
    f = _fernet()
    if blob and f:
        try:
            return json.loads(f.decrypt(blob.encode()))
        except Exception:
            log.warning("could not decrypt stored account %s (ENCRYPTION_KEY changed?)", name)
    return None


def exists(env: str, venue: str) -> bool:
    """True if a secret is already stored under this name. Raises if storage can't be read,
    so a caller never overwrites a wallet key just because the database hiccuped."""
    name = _name(env, venue)
    if storage.DB:
        with storage.connect() as db:
            if db.execute("SELECT 1 FROM vault.secrets WHERE name=%s", (name,)).fetchone():
                return True
    return storage.get("secret:" + name) is not None


def load_account(env: str, venue: str) -> dict | None:
    acct = _load(_name(env, venue))
    if acct is None:                     # older single-account format
        legacy = _load(PREFIX + env)
        if legacy and legacy.get("exchange") == venue:
            acct = legacy
    return acct


def delete_account(env: str, venue: str):
    names = [_name(env, venue)]
    legacy = _load(PREFIX + env)
    if legacy and legacy.get("exchange") == venue:
        names.append(PREFIX + env)
    for name in names:
        if storage.DB:
            try:
                with storage.connect() as db:
                    db.execute("DELETE FROM vault.secrets WHERE name=%s", (name,))
            except Exception as e:
                log.warning("vault delete failed: %s", type(e).__name__)
        storage.delete("secret:" + name)


def env_account(exchange_id: str) -> dict | None:
    """Fallback: keys from Railway Variables (EXCHANGE_API_KEY / SECRET / PASSWORD)."""
    key, secret = os.getenv("EXCHANGE_API_KEY"), os.getenv("EXCHANGE_API_SECRET")
    if key and secret:
        return {"exchange": exchange_id, "key": key, "secret": secret,
                "password": os.getenv("EXCHANGE_API_PASSWORD")}
    return None


def self_test() -> str:
    """Check at startup whether API keys can be stored (logged, no secret involved)."""
    if storage.DB:
        name = PREFIX + "selftest"
        try:
            with storage.connect() as db:
                db.execute("DELETE FROM vault.secrets WHERE name=%s", (name,))
                db.execute("SELECT vault.create_secret(%s, %s, %s)", ("ok", name, "tradebot self test"))
                db.execute("DELETE FROM vault.secrets WHERE name=%s", (name,))
            return "vault ok"
        except Exception as e:
            log.warning("vault write test failed: %s", type(e).__name__)
    return "encryption key ok" if _fernet() else "NO SECURE STORAGE (set ENCRYPTION_KEY)"
