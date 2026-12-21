"""Persistent key/value storage.

On Railway the disk is wiped on every deploy, so when DATABASE_URL is set
(the Supabase PostgreSQL URL) state is kept in schema `tradebot`.
Without DATABASE_URL a local JSON file is used.
"""
import json
import logging
import os
import threading

DB = os.getenv("DATABASE_URL")
_lock = threading.Lock()

SCHEMA = """
CREATE SCHEMA IF NOT EXISTS tradebot;
CREATE TABLE IF NOT EXISTS tradebot.kv (
    key text PRIMARY KEY,
    value jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS tradebot.trades (
    id bigserial PRIMARY KEY,
    mode text NOT NULL,
    symbol text NOT NULL,
    side text NOT NULL,
    event text NOT NULL,
    data jsonb NOT NULL,
    at timestamptz NOT NULL DEFAULT now()
);
"""


def connect():
    import psycopg
    return psycopg.connect(DB, connect_timeout=8, prepare_threshold=None)


def migrate():
    if DB:
        with connect() as db:
            db.execute(SCHEMA)


def get(key: str, default=None):
    if DB:
        with connect() as db:
            row = db.execute("SELECT value FROM tradebot.kv WHERE key=%s", (key,)).fetchone()
        return row[0] if row else default
    with _lock:
        if not os.path.exists("state.json"):
            return default
        with open("state.json") as f:
            return json.load(f).get(key, default)


def put(key: str, value):
    if DB:
        from psycopg.types.json import Jsonb
        with connect() as db:
            db.execute("INSERT INTO tradebot.kv(key,value) VALUES(%s,%s) "
                       "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()",
                       (key, Jsonb(value)))
        return
    with _lock:
        data = {}
        if os.path.exists("state.json"):
            with open("state.json") as f:
                data = json.load(f)
        data[key] = value
        with open("state.json", "w") as f:
            json.dump(data, f, indent=2)


def log_trade(mode: str, symbol: str, side: str, event: str, data: dict):
    if DB:
        from psycopg.types.json import Jsonb
        with connect() as db:
            db.execute("INSERT INTO tradebot.trades(mode,symbol,side,event,data) "
                       "VALUES(%s,%s,%s,%s,%s)", (mode, symbol, side, event, Jsonb(data)))
    else:
        hist = get("trade_log", [])
        hist.append({"mode": mode, "symbol": symbol, "side": side, "event": event, **data})
        put("trade_log", hist[-500:])


def recent_trades(limit: int = 10) -> list[dict]:
    if DB:
        with connect() as db:
            rows = db.execute("SELECT mode,symbol,side,event,data,at FROM tradebot.trades "
                              "ORDER BY id DESC LIMIT %s", (limit,)).fetchall()
        return [{"mode": m, "symbol": s, "side": sd, "event": e, **d, "at": a.isoformat()}
                for m, s, sd, e, d, a in rows]
    return list(reversed(get("trade_log", [])[-limit:]))


def vault_secret(name: str) -> str:
    """Read a secret from Supabase Vault (same place Tidefleet kept BOT_TOKEN)."""
    if not DB:
        return ""
    try:
        with connect() as db:
            row = db.execute("SELECT decrypted_secret FROM vault.decrypted_secrets WHERE name=%s",
                             (name,)).fetchone()
        if not row:
            logging.getLogger("storage").warning("Vault secret %s not found", name)
        return (row[0] or "").strip() if row else ""
    except Exception as e:
        logging.getLogger("storage").warning("Vault read failed: %s", type(e).__name__)
        return ""
