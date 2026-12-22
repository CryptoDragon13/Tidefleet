"""Crypto futures trading bot: Railway + Supabase + Telegram.

Threads:
  main      market scan with the analysis engine every scan_interval_sec
  copy      follow the most profitable Hyperliquid wallets every poll_sec,
            and check stops / closed trades
  pump      pump.fun copy trading from the bot's Solana wallet every pump.poll_sec
  telegram  button control panel

Local:   python bot.py --scan-only
Railway: runs `python bot.py` from the Dockerfile.
"""
import argparse
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import yaml

import storage
from engine import Engine, fmt_signal
from telegram_bot import Telegram
from ui import UI

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("urllib3").setLevel(logging.WARNING)
log = logging.getLogger("bot")
ENGINE = {}


def health_server():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            ok = self.path.rstrip("/") in ("", "/health")
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            if ok:
                e = ENGINE.get("e")
                self.wfile.write(f"ok pump_guard=v3 last_scan={e.status['last_scan'] if e else None}".encode())

        def log_message(self, *a):
            pass
    port = int(os.getenv("PORT", "8080"))
    threading.Thread(target=HTTPServer(("0.0.0.0", port), H).serve_forever, daemon=True).start()


def venue_check():
    """One-time startup check that Hyperliquid market data works (logged only)."""
    try:
        import ccxt
        from exchange import Market
        m = Market("hyperliquid")
        uni = m.universe(yaml.safe_load(open("config.yaml")))
        btc = m.symbol_for_base("BTC")
        h1, h4 = m.ohlcv(btc, "1h", 500), m.ohlcv(btc, "4h", 500)
        log.info("hyperliquid check ok: ccxt %s, %d coins, BTC 1h=%d 4h=%d last=%s close=%.1f funding=%s",
                 ccxt.__version__, len(uni), len(h1), len(h4), h1.index[-1], h1["close"].iloc[-1],
                 m.funding_rate(btc))
    except Exception as e:
        log.warning("hyperliquid check failed: %s: %s", type(e).__name__, e)


def copy_loop(engine: Engine):
    while True:
        try:
            engine.copy_cycle()
        except Exception:
            log.exception("copy cycle failed")
        time.sleep(engine.cfg["copy"]["poll_sec"])


def pump_exits(engine):
    # Price checks have their own schedule, independent of discovery and wallet polling.
    while True:
        start = time.monotonic()
        try:
            engine.pump.manage()
        except Exception:
            log.exception("pump exit monitor failed")
        try:
            engine.pump.reconcile()
        except Exception:
            log.exception("pump receipt reconciliation failed")
        time.sleep(max(.3, engine.pump.cfg["price_check_sec"] - (time.monotonic()-start)))


def pump_loop(engine: Engine):
    try:
        engine.pump.auto_scan(force=True)
    except Exception:
        log.exception("initial read-only Pump scan failed")
    while True:
        try:
            engine.pump.cycle()
        except Exception:
            log.exception("pump cycle failed")
        time.sleep(engine.cfg["pump"]["poll_sec"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--scan-only", action="store_true")
    args = ap.parse_args()
    base_cfg = yaml.safe_load(open(args.config))

    if args.scan_only:
        engine = Engine(base_cfg, notify=print)
        for s in engine.scan()[:10]:
            print(fmt_signal(s), "\n")
        return

    health_server()
    try:
        storage.migrate()
    except Exception as e:
        log.error("database migrate failed: %s", type(e).__name__)
    storage.acquire_singleton()        # wait while an older deployment is still running

    import secrets_store
    log.info("key storage: %s", secrets_store.self_test())
    try:
        log.info("database latency: %s", storage.latency_probe())
    except Exception as e:
        log.warning("latency probe failed: %s", e)
    tg = Telegram()
    engine = Engine(base_cfg, notify=tg.notify)
    ENGINE["e"] = engine
    if storage.DB:
        try:
            storage.put("pump:startup", {"guard": 3, "mode": engine.pump.mode,
                                        "revision": os.getenv("RAILWAY_GIT_COMMIT_SHA", "")[:12]})
        except Exception:
            log.warning("Could not record Pump startup")
    ui = UI(engine, tg)
    tg.start()
    threading.Thread(target=engine.warm_up, daemon=True).start()
    threading.Thread(target=copy_loop, args=(engine,), daemon=True).start()
    threading.Thread(target=venue_check, daemon=True).start()
    threading.Thread(target=pump_exits, args=(engine,), daemon=True).start()
    threading.Thread(target=pump_loop, args=(engine,), daemon=True).start()
    threading.Thread(target=engine.pump.pipeline_check, daemon=True).start()
    if engine.cfg.get("diagnostics", {}).get("calibrate"):
        import diagnostics
        threading.Thread(target=diagnostics.calibrate, args=(engine.cfg,), daemon=True).start()
    time.sleep(3)
    ui.home(header="🤖 البوت اشتغل. كل التحكم من الزراير تحت 👇")

    while True:
        try:
            engine.scan_cycle()
        except Exception:
            log.exception("scan cycle failed")
        until = time.time() + engine.cfg["execution"]["scan_interval_sec"]
        while time.time() < until:
            time.sleep(20)
            storage.check_singleton()


if __name__ == "__main__":
    main()
