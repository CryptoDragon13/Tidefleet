"""Crypto futures trading bot - Railway + Supabase + Telegram.

Loop: scan -> score -> rank -> risk check -> execute -> Telegram alert.
Control from Telegram: /status /positions /scan /history /pause /resume

Local:   python bot.py --scan-only
Railway: runs `python bot.py` from the Dockerfile.
Env overrides (Railway Variables): BOT_MODE, EXCHANGE_ID, AUTO_TRADE.
"""
import argparse
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import yaml

import storage
from exchange import Exchange, PaperBroker
from risk import RiskManager
from strategy import make_signal, score_frame
from telegram_bot import Telegram

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("bot")
STATUS = {"started": time.time(), "last_scan": None, "last_error": None, "signals": 0}


def load_config(path):
    cfg = yaml.safe_load(open(path))
    cfg["mode"] = os.getenv("BOT_MODE", cfg["mode"])
    cfg["exchange"]["id"] = os.getenv("EXCHANGE_ID", cfg["exchange"]["id"])
    if os.getenv("AUTO_TRADE"):
        cfg["execution"]["auto_trade"] = os.getenv("AUTO_TRADE").lower() in ("1", "true", "yes")
    return cfg


def health_server():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            ok = self.path.rstrip("/") in ("", "/health")
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            if ok:
                self.wfile.write(f"ok last_scan={STATUS['last_scan']}".encode())

        def log_message(self, *a):
            pass
    port = int(os.getenv("PORT", "8080"))
    threading.Thread(target=HTTPServer(("0.0.0.0", port), H).serve_forever, daemon=True).start()


def scan(ex: Exchange, cfg: dict) -> list[dict]:
    tf, htf = cfg["strategy"]["timeframe"], cfg["strategy"]["htf"]
    htf_min = ex.ex.parse_timeframe(htf) // 60
    found = []
    for sym in ex.universe():
        try:
            ltf_df = ex.ohlcv(sym, tf, 500)
            htf_df = ex.ohlcv(sym, htf, 500)
            if len(ltf_df) < 250 or len(htf_df) < 210:
                continue
            fr = ex.funding_rate(sym)
            sig = make_signal(score_frame(ltf_df, htf_df, cfg, htf_min, fr).iloc[-1], cfg)
            if sig:
                sig["symbol"], sig["funding"] = sym, fr
                found.append(sig)
        except Exception as e:
            log.warning("scan %s failed: %s", sym, e)
    return sorted(found, key=lambda s: s["score"], reverse=True)


def fmt(sig: dict) -> str:
    fr = f"{sig['funding']*100:.3f}%" if sig.get("funding") is not None else "n/a"
    arrow = "🟢 LONG" if sig["side"] == "long" else "🔴 SHORT"
    return (f"{sig['symbol']} {arrow}  score {sig['score']:.0f}\n"
            f"دخول {sig['entry']:.6g} | وقف {sig['sl']:.6g} | هدف {sig['tp']:.6g}\n"
            f"RSI {sig['rsi']:.0f} | ADX {sig['adx']:.0f} | funding {fr}")


def fmt_positions(pos: dict) -> str:
    if not pos:
        return "مفيش صفقات مفتوحة."
    lines = []
    for sym, p in pos.items():
        side = p.get("side")
        entry = p.get("entry") or p.get("entryPrice")
        extra = f" | وقف {p['sl']:.6g} هدف {p['tp']:.6g}" if "sl" in p else \
            f" | PnL {float(p.get('unrealizedPnl') or 0):+.2f}"
        lines.append(f"{sym} {side} @ {float(entry):.6g}{extra}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--scan-only", action="store_true")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    cfg = load_config(args.config)

    health_server()
    try:
        storage.migrate()
    except Exception as e:
        log.error("database migrate failed: %s", type(e).__name__)
        STATUS["last_error"] = f"Database: {type(e).__name__}"
    risk = RiskManager(cfg)
    tg = Telegram()
    ctx = {}

    def need_exchange():
        if "broker" not in ctx:
            raise RuntimeError("لسه مش متصل بالمنصة: " + str(STATUS["last_error"]))
        return ctx["ex"], ctx["broker"]

    @tg.command("/status")
    def _status():
        if "broker" not in ctx:
            return f"⏳ البوت شغال بس لسه مش متصل بالمنصة {cfg['exchange']['id']}\nالسبب: {STATUS['last_error']}"
        broker = ctx["broker"]
        paused = storage.get("paused", False)
        last = time.strftime("%H:%M UTC", time.gmtime(STATUS["last_scan"])) if STATUS["last_scan"] else "لسه"
        return (f"الوضع: {cfg['mode']} | المنصة: {cfg['exchange']['id']}\n"
                f"الرصيد: {broker.equity():.2f} USDT\n"
                f"صفقات مفتوحة: {len(broker.open_positions())}/{cfg['risk']['max_open_positions']}\n"
                f"تداول أوتوماتيك: {'متوقف ⏸' if paused else 'شغال ▶️' if cfg['execution']['auto_trade'] else 'تنبيهات بس'}\n"
                f"آخر فحص: {last} | إشارات: {STATUS['signals']}"
                + (f"\nآخر خطأ: {STATUS['last_error']}" if STATUS["last_error"] else ""))

    @tg.command("/positions")
    def _positions():
        return fmt_positions(need_exchange()[1].open_positions())

    @tg.command("/scan")
    def _scan():
        sigs = scan(need_exchange()[0], cfg)[:5]
        return "\n\n".join(fmt(s) for s in sigs) if sigs else "مفيش فرص بالشروط الحالية."

    @tg.command("/history")
    def _history():
        rows = storage.recent_trades(10)
        if not rows:
            return "مفيش عمليات لسه."
        return "\n".join(f"{r['event']} {r['symbol']} {r['side']}"
                         + (f" PnL {r['pnl']:+.2f}" if "pnl" in r else "") for r in rows)

    @tg.command("/pause")
    def _pause():
        storage.put("paused", True)
        return "⏸ وقفت فتح صفقات جديدة. الصفقات المفتوحة وقفها وهدفها لسه شغالين."

    @tg.command("/resume")
    def _resume():
        storage.put("paused", False)
        return "▶️ رجعت أفتح صفقات تاني."

    tg.start()
    tg.send(f"🤖 البوت اشتغل | mode={cfg['mode']} | {cfg['exchange']['id']}\nاكتب /help للأوامر")

    # connect to the exchange without crashing (Telegram keeps answering meanwhile)
    warned = False
    while "broker" not in ctx:
        try:
            ex = Exchange(cfg)
            ctx["ex"] = ex
            ctx["broker"] = PaperBroker(cfg, ex) if cfg["mode"] == "paper" else ex
            STATUS["last_error"] = None
            tg.send(f"✅ اتصلت بـ {cfg['exchange']['id']}")
        except BaseException as e:
            if isinstance(e, KeyboardInterrupt):
                raise
            STATUS["last_error"] = f"{type(e).__name__}: {e}"[:300]
            log.error("exchange connect failed: %s", STATUS["last_error"])
            if not warned:
                tg.send(f"⚠️ مش قادر أتصل بالمنصة {cfg['exchange']['id']}:\n{STATUS['last_error']}\n"
                        "لو الخطأ 451 أو 403 غيّر Region في Railway أو EXCHANGE_ID. هحاول تاني كل دقيقة.")
                warned = True
            time.sleep(60)
    ex, broker = ctx["ex"], ctx["broker"]

    while True:
        try:
            if cfg["mode"] == "paper":
                for m in broker.check_exits():
                    tg.send(m)
            signals = scan(ex, cfg)
            STATUS.update(last_scan=time.time(), signals=len(signals), last_error=None)
            log.info("%d signals", len(signals))
            if args.scan_only:
                for s in signals[:10]:
                    print(fmt(s), "\n")
            elif storage.get("paused", False):
                log.info("paused from Telegram")
            else:
                equity = broker.equity()
                halt = risk.trading_halted(equity)
                if halt:
                    tg.send(f"⚠️ التداول وقف لآخر اليوم: {halt}")
                else:
                    for sig in signals[: cfg["strategy"]["max_new_trades_per_scan"]]:
                        sym = sig["symbol"]
                        why = risk.can_open(sym, broker.open_positions())
                        if why:
                            log.info("skip %s: %s", sym, why)
                            continue
                        qty, lev = risk.size(equity, sig["entry"], sig["sl"])
                        if qty <= 0:
                            continue
                        risk.mark_trade(sym)
                        if cfg["execution"]["auto_trade"]:
                            broker.open_trade(sym, sig["side"], qty, lev, sig["sl"], sig["tp"])
                            storage.log_trade(cfg["mode"], sym, sig["side"], "OPEN",
                                              {"entry": sig["entry"], "sl": sig["sl"],
                                               "tp": sig["tp"], "qty": qty, "lev": lev})
                            tg.send(f"✅ [{cfg['mode'].upper()}] فتحت صفقة x{lev}\n" + fmt(sig))
                        else:
                            tg.send("🔔 فرصة (تنبيه بس)\n" + fmt(sig))
        except Exception as e:
            STATUS["last_error"] = f"{type(e).__name__}: {e}"[:200]
            log.exception("loop error")
        if args.once or args.scan_only:
            break
        time.sleep(cfg["execution"]["scan_interval_sec"])


if __name__ == "__main__":
    main()
