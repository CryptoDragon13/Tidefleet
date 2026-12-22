"""Persistent key/value storage.

On Railway the disk is wiped on every deploy, so when DATABASE_URL is set
(the Supabase PostgreSQL URL) state is kept in schema `tradebot`.
Without DATABASE_URL a local JSON file is used.
"""
import json
import logging
import os
import queue
import threading
import time
from contextlib import contextmanager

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


_pool = queue.LifoQueue(maxsize=4)     # reused connections: (conn, last_used)


def _new_conn():
    import psycopg
    return psycopg.connect(DB, connect_timeout=8, prepare_threshold=None, autocommit=True)


@contextmanager
def connect():
    """A pooled, autocommit connection. Opening a new connection to Supabase costs
    several network round trips (TLS + auth), so connections are kept and reused."""
    conn = None
    try:
        conn, last = _pool.get_nowait()
        if conn.closed:
            conn = None
        elif time.time() - last > 60:                     # idle a while: make sure it's alive
            try:
                conn.execute("SELECT 1")
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
    except queue.Empty:
        pass
    if conn is None:
        conn = _new_conn()
    ok = False
    try:
        yield conn
        ok = True
    finally:
        if ok and not conn.closed:
            try:
                _pool.put_nowait((conn, time.time()))
            except queue.Full:
                conn.close()
        else:
            try:
                conn.close()
            except Exception:
                pass


def _retry(fn):
    """Run fn(db); if the connection died, retry once on a fresh one."""
    for attempt in (1, 2):
        try:
            with connect() as db:
                return fn(db)
        except Exception as e:
            dead = type(e).__name__ in ("OperationalError", "InterfaceError") or "closed" in str(e).lower()
            if attempt == 2 or not dead:
                raise
            log.info("db connection dropped, retrying")


def latency_probe() -> str:
    """Measure the cost of a new connection vs a query on a reused one (logged at startup)."""
    if not DB:
        return "no database"
    t0 = time.time()
    c = _new_conn()
    t1 = time.time()
    c.execute("SELECT 1")
    t2 = time.time()
    c.close()
    with connect() as db:
        db.execute("SELECT 1")
    t3 = time.time()
    with connect() as db:
        db.execute("SELECT 1")
    t4 = time.time()
    return (f"new connection {1000 * (t1 - t0):.0f}ms, query {1000 * (t2 - t1):.0f}ms, "
            f"pooled query {1000 * (t4 - t3):.0f}ms")


def migrate():
    if DB:
        with connect() as db:
            db.execute(SCHEMA)


def get(key: str, default=None):
    if DB:
        row = _retry(lambda db: db.execute("SELECT value FROM tradebot.kv WHERE key=%s", (key,)).fetchone())
        return row[0] if row else default
    with _lock:
        if not os.path.exists("state.json"):
            return default
        with open("state.json") as f:
            return json.load(f).get(key, default)


def put(key: str, value):
    if DB:
        from psycopg.types.json import Jsonb
        _retry(lambda db: db.execute("INSERT INTO tradebot.kv(key,value) VALUES(%s,%s) "
                                     "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()",
                                     (key, Jsonb(value))))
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
        _retry(lambda db: db.execute("DELETE FROM tradebot.kv WHERE key=%s", (key,)))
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
        _retry(lambda db: db.execute("INSERT INTO tradebot.trades(mode,symbol,side,event,data) "
                                     "VALUES(%s,%s,%s,%s,%s)", (mode, symbol, side, event, Jsonb(data))))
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


def pump_fill(mode, positions, symbol, side, event, data, paper=None):
    """Commit the position, trade and pending-signature removal together on Postgres."""
    if not DB:
        if paper is not None:
            put('pump:paper_balance',paper)
        put('pump:pos:'+mode, positions)
        log_trade('pump_'+mode,symbol,side,event,data)
        if data.get('sig'):
            pending = get('pump:pending', {})
            pending.pop(data['mint'], None)
            put('pump:pending',pending)
        return
    from psycopg.types.json import Jsonb
    with connect() as db, db.transaction():
        if paper is not None:
            db.execute("INSERT INTO tradebot.kv(key,value) VALUES('pump:paper_balance',%s) ON CONFLICT(key) "
                       "DO UPDATE SET value=excluded.value,updated_at=now()", (Jsonb(paper),))
        if data.get('sig'):
            row = db.execute("UPDATE tradebot.kv SET value=value-%s::text,updated_at=now() "
                             "WHERE key='pump:pending' AND value->%s::text->>'sig'=%s RETURNING key",
                             (data['mint'], data['mint'], data['sig'])).fetchone()
            if not row:
                raise RuntimeError('Pending signature mismatch')
        db.execute("INSERT INTO tradebot.kv(key,value) VALUES(%s,%s) ON CONFLICT(key) "
                   "DO UPDATE SET value=excluded.value,updated_at=now()",
                   ('pump:pos:'+mode, Jsonb(positions)))
        db.execute("INSERT INTO tradebot.trades(mode,symbol,side,event,data) VALUES(%s,%s,%s,%s,%s)",
                   ('pump_'+mode,symbol,side,event,Jsonb(data)))
