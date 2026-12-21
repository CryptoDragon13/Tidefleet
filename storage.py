"""Persistent key/value storage.

On Railway the disk is wiped on every deploy, so when DATABASE_URL is set
(the Supabase PostgreSQL URL) state is kept in schema `tradebot`.
Without DATABASE_URL a local JSON file is used.
"""
import json
import logging
import os
import threading
import time

DB = os.getenv("DATABASE_URL")
_lock = threading.Lock()
log = logging.getLogger("storage")
LOCK_ID = 727001          # Postgres advisory lock: only one bot instance trades
_lock_conn = None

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


def delete(key: str):
    if DB:
        with connect() as db:
            db.execute("DELETE FROM tradebot.kv WHERE key=%s", (key,))
        return
    with _lock:
        if os.path.exists("state.json"):
            with open("state.json") as f:
                data = json.load(f)
            data.pop(key, None)
            with open("state.json", "w") as f:
                json.dump(data, f, indent=2)


def _try_lock() -> bool:
    global _lock_conn
    import psycopg
    conn = psycopg.connect(DB, connect_timeout=8, prepare_threshold=None, autocommit=True)
    ok = conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,)).fetchone()[0]
    if ok:
        _lock_conn = conn
    else:
        conn.close()
    return ok


def acquire_singleton():
    """Block until this process is the only active bot.
    During a Railway redeploy the old instance keeps the lock until it stops,
    so two instances never trade (or poll Telegram) at the same time."""
    if not DB:
        return
    waited = False
    while True:
        try:
            if _try_lock():
                log.info("singleton lock acquired")
                return
        except Exception as e:
            log.warning("lock attempt failed: %s", type(e).__name__)
        if not waited:
            log.info("another bot instance is running; waiting for it to stop")
            waited = True
        time.sleep(5)


def check_singleton():
    """Keep the lock connection alive; if it dropped, take the lock again or exit."""
    global _lock_conn
    if not DB:
        return
    try:
        _lock_conn.execute("SELECT 1")
        return
    except Exception:
        log.warning("lock connection lost; re-acquiring")
    for _ in range(12):
        try:
            if _try_lock():
                return
        except Exception:
            pass
        time.sleep(10)
    log.critical("could not re-acquire singleton lock; exiting so Railway restarts us")
    os._exit(1)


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


def closed_trades(limit: int = 500, mode: str | None = None) -> list[dict]:
    """Closing events (TP, SL, MANUAL, ...) newest first, with R and setup when known."""
    if DB:
        q = "SELECT mode,symbol,side,event,data,at FROM tradebot.trades WHERE event <> 'OPEN'"
        args = []
        if mode:
            q += " AND mode=%s"
            args.append(mode)
        q += " ORDER BY id DESC LIMIT %s"
        args.append(limit)
        with connect() as db:
            rows = db.execute(q, args).fetchall()
        return [{"mode": m, "symbol": s_, "side": sd, "event": e, **d, "at": a.isoformat()}
                for m, s_, sd, e, d, a in rows]
    out = [t for t in reversed(get("trade_log", [])) if t.get("event") != "OPEN"
           and (mode is None or t.get("mode") == mode)]
    return out[:limit]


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
