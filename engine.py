"""Trading engine: settings, exchange connection, analysis, copy trading, execution.

Settings priority: config.yaml < Railway Variables < changes made from Telegram
(stored in Supabase, applied immediately without a redeploy).
"""
import copy
import logging
import os
import threading
import time

import requests

import evm
import storage
import secrets_store
from copytrade import CopyTrader, base_to_hl_coin, hl_coin_to_base, short_addr
from exchange import (ENV_LABEL, NEEDS_PASSWORD, SUPPORTED, LiveBroker, Market,
                      PaperBroker, make_ccxt)
from risk import RiskManager
from strategy import FACTORS, make_signal, score_frame, trend_flags

log = logging.getLogger("engine")
LIVE_CONFIRM = "I_UNDERSTAND_THE_RISK"
HL_INFO = "https://api.hyperliquid.xyz/info"
HL_INFO_TESTNET = "https://api.hyperliquid-testnet.xyz/info"


class MainWalletKey(Exception):
    """Someone sent the MetaMask (master) private key instead of an API wallet key."""


class AgentNotApproved(Exception):
    """The API wallet has not been authorized by a MetaMask wallet on Hyperliquid yet."""
SOURCE_LABEL = {"analysis": "📐 تحليل", "copy": "🐋 نسخ", "manual": "✋ يدوي"}


def deep_set(d: dict, path: str, value):
    keys = path.split(".")
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    d[keys[-1]] = value


def fmt_price(x) -> str:
    return f"{float(x):.6g}" if x is not None else "-"


def fmt_signal(sig: dict) -> str:
    arrow = "🟢 LONG" if sig["side"] == "long" else "🔴 SHORT"
    lines = [f"{sig['symbol']} {arrow} | قوة {sig['score']:.0f}/100",
             f"دخول {fmt_price(sig['entry'])} | وقف {fmt_price(sig['sl'])} | هدف {fmt_price(sig['tp'])}"]
    if sig.get("factors"):
        lines.append("✅ " + "، ".join(FACTORS[k] for k in sig["factors"][:5]))
    return "\n".join(lines)


class Engine:
    def __init__(self, base_cfg: dict, notify):
        self.base = base_cfg
        self.notify = notify
        self.lock = threading.RLock()
        self.status = {"last_scan": None, "error": None, "signals": 0}
        self.market: Market | None = None
        self.broker = None
        self._btc = None
        self._copy_skip: dict = {}
        self._acct_cache: dict = {}
        self._cfg = self.build_cfg()
        self.risk = RiskManager(self)
        self.copy = CopyTrader(self)
        self.connect()

    # ---------------- settings ----------------
    def overrides(self) -> dict:
        try:
            return storage.get("settings", {}) or {}
        except Exception:
            return {}

    def build_cfg(self) -> dict:
        cfg = copy.deepcopy(self.base)
        if os.getenv("BOT_MODE"):
            cfg["mode"] = os.getenv("BOT_MODE")
        if os.getenv("EXCHANGE_ID"):
            cfg["exchange"]["id"] = os.getenv("EXCHANGE_ID")
        if os.getenv("AUTO_TRADE"):
            cfg["execution"]["auto_trade"] = os.getenv("AUTO_TRADE").lower() in ("1", "true", "yes")
        for path, v in self.overrides().items():
            deep_set(cfg, path, v)
        return cfg

    @property
    def cfg(self) -> dict:
        return self._cfg

    @property
    def mode(self) -> str:
        return self._cfg["mode"]

    def set(self, path: str, value):
        ov = self.overrides()
        ov[path] = value
        storage.put("settings", ov)
        self._cfg = self.build_cfg()
        if path in ("mode", "exchange.id"):
            self.connect()

    @property
    def quote(self) -> str:
        """Account currency: USDC on Hyperliquid, USDT elsewhere (paper follows the venue)."""
        if self.broker is not None and getattr(self.broker, "quote", None):
            return self.broker.quote
        return self.market.quote if self.market else "USDT"

    def paused(self) -> bool:
        return bool(storage.get("paused", False))

    def set_paused(self, value: bool):
        storage.put("paused", bool(value))

    def live_allowed(self) -> bool:
        return os.getenv("BOT_LIVE_CONFIRM") == LIVE_CONFIRM

    # ---------------- connection ----------------
    def account(self, env: str, venue: str | None = None) -> dict | None:
        """Connected account for (env, venue). Cached 60s to keep the buttons fast."""
        if env == "paper":
            return None
        venue = venue or self._cfg["exchange"]["id"]
        key = (env, venue)
        hit = self._acct_cache.get(key)
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        acct = secrets_store.load_account(env, venue)
        if acct is None:
            env_acct = secrets_store.env_account(venue)
            acct = env_acct if venue == self._cfg["exchange"]["id"] and env_acct else None
        self._acct_cache[key] = (time.time(), acct)
        return acct

    def connected_venues(self) -> dict:
        """{venue: [envs]} for every connected account."""
        out = {}
        for v in SUPPORTED:
            envs = [env for env in ("testnet", "live") if self.account(env, v)]
            if envs:
                out[v] = envs
        return out

    def connect(self) -> bool:
        with self.lock:
            mode = self._cfg["mode"]
            ex_id = self._cfg["exchange"]["id"]
            try:
                acct = self.account(mode, ex_id) if mode != "paper" else None
                if self.market is None or self.market.id != ex_id:
                    self.market = Market(ex_id)
                    self._btc = None
                if mode == "paper":
                    self.broker = PaperBroker(self, self.market)
                else:
                    if not acct:
                        raise RuntimeError(f"مفيش حساب {ENV_LABEL[mode]} مربوط على {SUPPORTED.get(ex_id, ex_id)}، "
                                           "اربطه من زرار 🔗 ربط المنصة")
                    if mode == "live" and not self.live_allowed():
                        raise RuntimeError("الوضع الحقيقي مقفول: ضيف BOT_LIVE_CONFIRM في Railway Variables")
                    self.broker = LiveBroker(self, self.market, mode, acct)
                self.status["error"] = None
                return True
            except Exception as e:
                self.broker = None
                self.status["error"] = f"{type(e).__name__}: {e}"[:300]
                log.error("connect failed: %s", self.status["error"])
                return False

    def _after_connect(self, venue: str, env: str) -> bool:
        """Make the new account active unless another venue already has one for this env.
        Returns True if the active venue changed."""
        self._acct_cache.clear()
        active = self._cfg["exchange"]["id"]
        if active != venue and not self.account(env, active):
            self.set("exchange.id", venue)
            return True
        if active == venue and self.mode == env:
            self.connect()
        return False

    def connect_account(self, exchange_id: str, env: str, key: str, secret: str,
                        password: str | None = None) -> tuple[float, str]:
        """Validate API keys with a balance call, then store them encrypted."""
        secret = secret.strip()
        if "PRIVATE KEY" in secret:
            secret += "\n"                      # PEM (Ed25519): ccxt signs with it directly
        creds = {"exchange": exchange_id, "key": key.strip(), "secret": secret,
                 "password": (password or "").strip() or None}
        ex = make_ccxt(exchange_id, creds, env)
        ex.load_markets()
        bal = ex.fetch_balance()
        usdt = float((bal.get("total") or {}).get("USDT") or 0)
        where = secrets_store.save_account(env, creds)
        self._after_connect(exchange_id, env)
        return usdt, where

    def connect_hyperliquid(self, env: str, agent_key: str) -> tuple[float, str, str]:
        """Hyperliquid API wallet: find the MetaMask wallet that approved it, check the
        balance, store it encrypted. Returns (USDC balance, storage, MetaMask address)."""
        agent_key = agent_key.strip()
        if not agent_key.startswith("0x"):
            agent_key = "0x" + agent_key
        agent = evm.private_key_to_address(agent_key)
        url = HL_INFO_TESTNET if env == "testnet" else HL_INFO
        r = requests.post(url, json={"type": "userRole", "user": agent.lower()}, timeout=15)
        r.raise_for_status()
        role = r.json() or {}
        if role.get("role") == "user":
            raise MainWalletKey()
        if role.get("role") != "agent":
            raise AgentNotApproved()
        master = (role.get("data") or {}).get("user")
        creds = {"exchange": "hyperliquid", "wallet": master, "agent_key": agent_key,
                 "agent_address": agent}
        ex = make_ccxt("hyperliquid", creds, env)
        ex.load_markets()
        bal = ex.fetch_balance()
        usdc = float((bal.get("total") or {}).get("USDC") or 0)
        where = secrets_store.save_account(env, creds)
        self._after_connect("hyperliquid", env)
        return usdc, where, master

    def disconnect_account(self, env: str, venue: str):
        secrets_store.delete_account(env, venue)
        self._acct_cache.clear()
        if self.mode == env and self._cfg["exchange"]["id"] == venue:
            self.set("mode", "paper")

    # ---------------- analysis ----------------
    def btc_context(self) -> dict | None:
        now = time.time()
        if self._btc and now - self._btc["t"] < 300:
            return self._btc
        try:
            s = self._cfg["strategy"]
            sym = self.market.symbol_for_base("BTC")
            h4 = self.market.ohlcv(sym, s["htf"], 300)
            h1 = self.market.ohlcv(sym, s["timeframe"], 60)
            up, down = trend_flags(h4)
            self._btc = {"t": now, "up": bool(up.iloc[-1]), "down": bool(down.iloc[-1]),
                         "ret24": float(h1["close"].iloc[-1] / h1["close"].iloc[-25] - 1)}
        except Exception as e:
            log.warning("btc context: %s", e)
            self._btc = None
        return self._btc

    def compute(self, sym: str, oi: str = "auto", hard_filter: bool = True):
        """Return (scored dataframe, context) or (None, None)."""
        s = self._cfg["strategy"]
        ltf = self.market.ohlcv(sym, s["timeframe"], 500)
        htf = self.market.ohlcv(sym, s["htf"], 500)
        if len(ltf) < 250 or len(htf) < 210:
            return None, None
        htf_min = self.market.ex.parse_timeframe(s["htf"]) // 60
        ctx = {"funding": self.market.funding_rate(sym)}
        b = self.btc_context()
        if b:
            ctx["btc_up"], ctx["btc_down"] = b["up"], b["down"]
            if self.market.base(sym) != "BTC":
                ctx["rs"] = float(ltf["close"].iloc[-1] / ltf["close"].iloc[-25] - 1) - b["ret24"]
        smart = self.copy.bias(base_to_hl_coin(self.market.base(sym)))
        if smart is not None:
            ctx["smart"] = smart
        df = score_frame(ltf, htf, self._cfg, htf_min, ctx, hard_filter)
        last = df.iloc[-1]
        near = max(last["long_score"], last["short_score"]) >= s["min_score"] - 12
        if oi == "always" or (oi == "auto" and near):
            ctx["oi_change"] = self.market.oi_change(sym, s["oi_hours"])
            if ctx["oi_change"] is not None:
                df = score_frame(ltf, htf, self._cfg, htf_min, ctx, hard_filter)
        return df, ctx

    def scan(self) -> list[dict]:
        found = []
        for sym in self.market.universe(self._cfg):
            try:
                df, ctx = self.compute(sym)
                if df is None:
                    continue
                sig = make_signal(df.iloc[-1], self._cfg)
                if sig:
                    sig["symbol"] = sym
                    found.append(sig)
            except Exception as e:
                log.warning("scan %s failed: %s", sym, e)
        found.sort(key=lambda x: x["score"], reverse=True)
        self.status.update(last_scan=time.time(), signals=len(found))
        return found

    def resolve_symbol(self, text: str) -> str | None:
        t = text.strip().upper().replace(" ", "")
        for junk in (":USDT", "/USDT", "USDT", "/", "-PERP", "PERP"):
            t = t.replace(junk, "")
        for base in (t, "1000" + t, "k" + t, t.replace("1000", "", 1), hl_coin_to_base(text.strip())):
            if base:
                sym = self.market.symbol_for_base(base)
                if sym:
                    return sym
        return None

    def analyze(self, text: str) -> tuple[str, dict | None]:
        if self.market is None:
            return "❌ مش متصل بالمنصة دلوقتي: " + str(self.status["error"]), None
        sym = self.resolve_symbol(text)
        if not sym:
            return f"❌ مش لاقي عقد دائم لـ {text.strip()} على {SUPPORTED.get(self.market.id, self.market.id)}", None
        df, ctx = self.compute(sym, oi="always")
        if df is None:
            return f"❌ مفيش بيانات كفاية عن {sym} (عملة جديدة؟)", None
        row = df.iloc[-1]
        s = self._cfg["strategy"]
        side = "long" if row["long_score"] >= row["short_score"] else "short"
        prefix = "L_" if side == "long" else "S_"
        lines = [f"🧠 تحليل {sym}",
                 f"السعر: {fmt_price(row['close'])} | التذبذب (ATR): {row['atr'] / row['close']:.2%}",
                 f"🟢 لونج: {row['long_score']:.0f}/100 | 🔴 شورت: {row['short_score']:.0f}/100",
                 f"الاتجاه الأقوى: {'لونج 🟢' if side == 'long' else 'شورت 🔴'}", ""]
        for k, name in FACTORS.items():
            if prefix + k in row.index:
                lines.append(("✅ " if row[prefix + k] >= 0.5 else "❌ ") + name)
            else:
                lines.append("➖ " + name + " (مفيش بيانات)")
        pens = []
        if row["pen_" + side] > 0:
            if (side == "long" and row["ext"] > s["max_extension_atr"]) or \
               (side == "short" and row["ext"] < -s["max_extension_atr"]):
                pens.append("السعر بعيد قوي عن المتوسط (دخول متأخر)")
            f = ctx.get("funding")
            if f is not None and abs(f) > s["funding_extreme"]:
                pens.append("التمويل (funding) عالي والصفقة مزدحمة")
            sm = ctx.get("smart")
            if sm and ((side == "long" and sm[1] > sm[0]) or (side == "short" and sm[0] > sm[1])):
                pens.append("المحافظ الكبيرة في الاتجاه العكسي")
        if s.get("require_htf_trend", True) and not row["htf_up" if side == "long" else "htf_down"]:
            pens.append("عكس ترند الـ 4 ساعات (البوت مش بيدخل عكسه)")
        if pens:
            lines += ["", "⚠️ " + " | ".join(pens)]
        fr = ctx.get("funding")
        oi = ctx.get("oi_change")
        sm = ctx.get("smart")
        lines += ["",
                  f"RSI {row['rsi']:.0f} | ADX {row['adx']:.0f} | "
                  f"Funding {fr * 100:.3f}%" if fr is not None else f"RSI {row['rsi']:.0f} | ADX {row['adx']:.0f}",
                  f"Open Interest ({s['oi_hours']} ساعات): {oi:+.1%}" if oi is not None else "Open Interest: مش متاح",
                  f"المحافظ الأكثر ربحًا: {sm[0]} لونج / {sm[1]} شورت" if sm else "المحافظ الأكثر ربحًا: لسه بتتحمل",
                  "البيتكوين: " + ("صاعد 📈" if ctx.get("btc_up") else "هابط 📉" if ctx.get("btc_down") else "عرضي ↔️")]
        tail = df.iloc[-50:]
        lines.append(f"دعم قريب: {fmt_price(tail['low'].min())} | مقاومة قريبة: {fmt_price(tail['high'].max())}")
        sig = make_signal(row, self._cfg)
        if sig:
            sig["symbol"] = sym
            lines += ["", f"📌 إشارة {'لونج' if sig['side'] == 'long' else 'شورت'}: دخول {fmt_price(sig['entry'])}"
                          f" | وقف {fmt_price(sig['sl'])} | هدف {fmt_price(sig['tp'])}"
                          f" (ربح/مخاطرة {self._cfg['risk']['reward_risk']:g})"]
        else:
            lines += ["", f"⏸ مفيش إشارة دخول دلوقتي (المطلوب {s['min_score']}/100 مع الترند)."]
        return "\n".join(lines), sig

    # ---------------- execution ----------------
    def open_trade(self, sig: dict, source: str, leaders=None, manual=False,
                   note: str = "", notify: bool = True) -> str | None:
        sym = sig["symbol"]
        head = SOURCE_LABEL.get(source, source)
        with self.lock:
            if self.broker is None:
                return "❌ مش متصل بحساب تداول: " + str(self.status["error"])
            try:
                positions = self.broker.positions()
                why = self.risk.can_open(sym, sig["side"], positions, manual=manual)
                if why:
                    log.info("skip %s: %s", sym, why)
                    return f"⏭ مافتحتش {sym}: {why}"
                equity = self.broker.equity()
                halt = self.risk.trading_halted(equity)
                if halt:
                    return "⏸ " + halt
                px = self.market.last_prices([sym]).get(sym) or sig["entry"]
                long = sig["side"] == "long"
                if (long and not sig["sl"] < px < sig["tp"]) or (not long and not sig["tp"] < px < sig["sl"]):
                    return f"⏭ مافتحتش {sym}: السعر اتحرك وعدّى الوقف أو الهدف"
                qty, lev = self.risk.size(equity, px, sig["sl"])
                if qty <= 0:
                    return "❌ الرصيد مش كفاية"
                if not self._cfg["execution"]["auto_trade"] and not manual:
                    self.risk.mark_trade(sym)
                    msg = f"🔔 فرصة (التداول الأوتوماتيك مقفول)\n{head} {note}\n" + fmt_signal(sig)
                    if notify:
                        self.notify(msg)
                    return msg
                fill = self.broker.open(sym, sig["side"], qty, lev, sig["sl"], sig["tp"],
                                        source=source, leaders=leaders)
            except Exception as e:
                msg = f"❌ فشل فتح {sym}: {e}"
                log.error(msg)
                if notify:
                    self.notify(msg)
                return msg
            self.risk.mark_trade(sym)
            storage.log_trade(self.mode, sym, sig["side"], "OPEN",
                              {"entry": fill, "sl": sig["sl"], "tp": sig["tp"], "qty": qty,
                               "lev": lev, "source": source})
            msg = (f"✅ [{ENV_LABEL[self.mode]}] فتحت صفقة x{lev} | {head} {note}\n"
                   + fmt_signal({**sig, "entry": fill}))
            if notify:
                self.notify(msg)
            return msg

    def close_trade(self, sym: str, reason: str = "MANUAL") -> str:
        with self.lock:
            if self.broker is None:
                return "❌ مش متصل بحساب تداول"
            try:
                pnl = self.broker.close(sym, reason)
            except Exception as e:
                return f"❌ فشل قفل {sym}: {e}"
        return f"✅ قفلت {sym}" + (f" | {pnl:+.2f} {self.quote}" if pnl is not None else "")

    def close_all(self) -> str:
        if self.broker is None:
            return "❌ مش متصل بحساب تداول"
        out = [self.close_trade(sym) for sym, p in self.broker.positions().items() if p.get("managed")]
        return "\n".join(out) if out else "مفيش صفقات للبوت مفتوحة."

    def scan_cycle(self):
        if self.broker is None or self.market is None:
            if not self.connect() and self.market is None:
                return
        signals = self.scan()
        log.info("%d analysis signals", len(signals))
        if not self._cfg["analysis"]["enabled"] or self.paused() or self.broker is None:
            return
        for sig in signals[: self._cfg["strategy"]["max_new_trades_per_scan"]]:
            self.open_trade(sig, "analysis")

    # ---------------- copy trading ----------------
    def copy_cycle(self):
        c = self._cfg["copy"]
        msgs = []
        positions = {}
        with self.lock:
            if self.broker is not None:
                try:
                    msgs = self.broker.sync()
                    positions = self.broker.positions()
                except Exception as e:
                    log.warning("sync failed: %s", e)
        for m in msgs:
            self.notify(m)
        if not c.get("track_wallets", True) or self.market is None:
            return
        sticky = {a for p in positions.values() if p.get("source") == "copy" for a in p.get("leaders") or []}
        self.copy.refresh(sticky=sticky)
        events = self.copy.poll()
        if self.broker is None:
            return
        if c["close_with_leaders"]:
            self._leader_exits(positions)
        if c["enabled"] and not self.paused():
            self._copy_opens(events, positions)

    def _leader_exits(self, positions: dict):
        for sym, p in positions.items():
            leaders = p.get("leaders") or []
            if p.get("source") != "copy" or not leaders:
                continue
            known = [a for a in leaders if a in self.copy.snap]
            if len(known) < len(leaders):
                continue                  # wait until we have seen every leader's positions
            coin = base_to_hl_coin(self.market.base(sym))
            still = [a for a in known if (self.copy.snap[a].get(coin) or {}).get("side") == p["side"]]
            if not still:
                msg = self.close_trade(sym, "LEADERS_EXIT")
                self.notify(f"🐋 المحافظ اللي نسخناها قفلت {sym}، فقفلت معاهم.\n{msg}")

    def _copy_opens(self, events: list, positions: dict):
        c = self._cfg["copy"]
        s = self._cfg["strategy"]
        seen = set()
        for ev in events:
            if ev["type"] != "open" or ev["pct"] < c["min_position_pct"]:
                continue
            key = (ev["coin"], ev["side"])
            if key in seen or time.time() - self._copy_skip.get(key, 0) < 3600:
                continue
            seen.add(key)
            side, other = ev["side"], "short" if ev["side"] == "long" else "long"
            holders = self.copy.holders(ev["coin"], side)
            opp = self.copy.holders(ev["coin"], other)
            if len(holders) < c["min_wallets_agree"] or len(opp) >= len(holders):
                continue
            sym = (self.market.symbol_for_base(hl_coin_to_base(ev["coin"]))
                   or self.market.symbol_for_base(ev["coin"]))
            if not sym or sym in positions:
                continue
            note = f"({len(holders)} محافظ من الأكثر ربحًا فتحوا {'لونج' if side == 'long' else 'شورت'})"
            try:
                df, _ = self.compute(sym, hard_filter=False)
            except Exception as e:
                log.warning("copy analysis %s: %s", sym, e)
                continue
            if df is None:
                continue
            row = df.iloc[-1]
            same, against = row[f"{side}_score"], row[f"{other}_score"]
            if c["require_ta_confirmation"] and (same < c["min_ta_score"] or against >= s["min_score"]):
                self._copy_skip[key] = time.time()
                self.notify(f"🐋 {sym}: {note}\n⏭ مانسختهاش لأن التحليل الفني ضدها "
                            f"({same:.0f}/100 معاها، {against:.0f}/100 ضدها).")
                continue
            sig = make_signal(row, self._cfg, force_side=side)
            if not sig:
                self._copy_skip[key] = time.time()
                continue
            sig["symbol"] = sym
            res = self.open_trade(sig, "copy", leaders=holders, note=note)
            if res and res.startswith("⏭"):
                self._copy_skip[key] = time.time()

    def wallets_text(self, limit: int = 10) -> str:
        ws = self.copy.wallets
        if not ws:
            return "لسه بجيب قائمة المحافظ من Hyperliquid…" + (f"\n{self.copy.error}" if self.copy.error else "")
        lines = [f"🐋 أكتر المحافظ ربحًا اللي بتابعها ({len(ws)}):"]
        for i, w in enumerate(ws[:limit], 1):
            label = f"{w['name']} ({short_addr(w['address'])})" if w.get("name") else short_addr(w["address"])
            pos = self.copy.snap.get(w["address"], {})
            open_ = " ".join(f"{k}{'🟢' if v['side'] == 'long' else '🔴'}"
                             for k, v in sorted(pos.items(), key=lambda kv: -kv[1]["value"])[:4])
            perf = ""
            if "pnl_month" in w:
                perf = (f"\n   حساب ${w['account']:,.0f} | الشهر {w['pnl_month']:+,.0f}$ "
                        f"({w['roi_month']:+.0%}) | من الأول {w['pnl_all']:+,.0f}$")
            lines.append(f"{i}. {label}{perf}\n   صفقات مفتوحة: {open_ or 'مفيش'}")
        return "\n".join(lines)
