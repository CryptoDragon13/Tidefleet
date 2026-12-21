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
from pumpfun import PumpTrader
from exchange import (ENV_LABEL, NEEDS_PASSWORD, SUPPORTED, LiveBroker, Market,
                      PaperBroker, make_ccxt)
from risk import RiskManager
from patterns import CANDLE_NAMES, PATTERN_NAMES
from strategy import (BONUS_NAMES, FACTORS, PENALTY_NAMES, make_signal, price_action,
                      score_frame, trend_flags)

log = logging.getLogger("engine")
LIVE_CONFIRM = "I_UNDERSTAND_THE_RISK"
HL_INFO = "https://api.hyperliquid.xyz/info"
HL_INFO_TESTNET = "https://api.hyperliquid-testnet.xyz/info"


class MainWalletKey(Exception):
    """Someone sent the MetaMask (master) private key instead of an API wallet key."""


class AgentNotApproved(Exception):
    """The API wallet has not been authorized by a MetaMask wallet on Hyperliquid yet."""
SOURCE_LABEL = {"analysis": "📐 تحليل", "copy": "🐋 نسخ", "manual": "✋ يدوي", "pump": "🐸 pump"}


def deep_set(d: dict, path: str, value):
    keys = path.split(".")
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    d[keys[-1]] = value


def fmt_price(x) -> str:
    return f"{float(x):.6g}" if x is not None else "-"


def setup_label(setup: str | None) -> str:
    if not setup:
        return "-"
    if setup.startswith("range_"):
        return "تداول النطاق + " + CANDLE_NAMES.get(setup[6:], setup[6:])
    return (PATTERN_NAMES.get(setup) or CANDLE_NAMES.get(setup) or
            {"trend": "مع الترند", "pullback": "دخول بعد تصحيح"}.get(setup, setup))


def fmt_signal(sig: dict) -> str:
    arrow = "🟢 LONG" if sig["side"] == "long" else "🔴 SHORT"
    lines = [f"{sig['symbol']} {arrow} | قوة {sig['score']:.0f}/100 | {setup_label(sig.get('setup'))}",
             f"دخول {fmt_price(sig['entry'])} | وقف {fmt_price(sig['sl'])} | هدف {fmt_price(sig['tp'])}"]
    why = [FACTORS[k] for k in sig.get("factors", [])[:3]] + [BONUS_NAMES[k] for k in sig.get("bonuses", [])[:3]]
    if why:
        lines.append("✅ " + "، ".join(why))
    if sig.get("penalties"):
        lines.append("⚠️ " + "، ".join(PENALTY_NAMES[k] for k in sig["penalties"][:2]))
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
        self._ov = None
        self._paused = None
        self._snap = None
        self._fng = None
        self._bt_running = False
        self.last_signals = (0.0, [])
        self._cfg = self.build_cfg()
        self.risk = RiskManager(self)
        self.copy = CopyTrader(self)
        self.pump = PumpTrader(self)
        self.connect()

    # ---------------- settings ----------------
    def overrides(self) -> dict:
        """Settings changed from Telegram. Read from the database once, then kept in memory
        (this is the only process that writes them)."""
        if self._ov is None:
            try:
                self._ov = storage.get("settings", {}) or {}
            except Exception:
                return {}
        return dict(self._ov)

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
        self._ov = ov
        self.invalidate()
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
        if self._paused is None:
            try:
                self._paused = bool(storage.get("paused", False))
            except Exception:
                return False
        return self._paused

    def set_paused(self, value: bool):
        storage.put("paused", bool(value))
        self._paused = bool(value)

    # ---------------- fast account view (cached a few seconds) ----------------
    def invalidate(self):
        self._snap = None

    def account_snapshot(self, max_age: float = 8.0):
        """(equity, positions, error) for the buttons, without hitting the exchange on
        every tap."""
        snap = self._snap
        if snap and time.time() - snap[0] < max_age:
            return snap[1], snap[2], snap[3]
        if self.broker is None:
            return None, {}, self.status.get("error")
        try:
            pos = self.broker.positions()
            if isinstance(self.broker, PaperBroker):
                eq = self.broker.st["cash"] + sum(p.get("upnl") or 0 for p in pos.values())
            else:
                eq = self.broker.equity()
            self._snap = (time.time(), eq, pos, None)
            return eq, pos, None
        except Exception as e:
            return None, {}, f"{type(e).__name__}"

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
        if hit and time.time() - hit[0] < 600:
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
                self.invalidate()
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

    def fear_greed(self) -> int | None:
        """Crypto Fear & Greed index (0-100), cached for an hour."""
        now = time.time()
        if self._fng and now - self._fng[0] < 3600:
            return self._fng[1]
        try:
            r = requests.get("https://api.alternative.me/fng/?limit=1", timeout=10)
            value = int(r.json()["data"][0]["value"])
        except Exception as e:
            log.debug("fear & greed: %s", e)
            value = self._fng[1] if self._fng else None
        self._fng = (now, value)
        return value

    def compute(self, sym: str, oi: str = "auto", hard_filter: bool = True):
        """Return (scored dataframe, context, price-action for the last candle) or (None,)*3."""
        s = self._cfg["strategy"]
        ltf = self.market.ohlcv(sym, s["timeframe"], 500)
        htf = self.market.ohlcv(sym, s["htf"], 500)
        if len(ltf) < 250 or len(htf) < 210:
            return None, None, None
        htf_min = self.market.ex.parse_timeframe(s["htf"]) // 60
        ctx = {"funding": self.market.funding_rate(sym), "fng": self.fear_greed()}
        b = self.btc_context()
        if b:
            ctx["btc_up"], ctx["btc_down"] = b["up"], b["down"]
            if self.market.base(sym) != "BTC":
                ctx["rs"] = float(ltf["close"].iloc[-1] / ltf["close"].iloc[-25] - 1) - b["ret24"]
        smart = self.copy.bias(base_to_hl_coin(self.market.base(sym)))
        if smart is not None:
            ctx["smart"] = smart
        df = score_frame(ltf, htf, self._cfg, htf_min, ctx, hard_filter)
        pa = price_action(df, len(df) - 1, self._cfg, hard_filter=hard_filter)
        near = max(pa["long"]["score"], pa["short"]["score"]) >= s["min_score"] - 12
        if oi == "always" or (oi == "auto" and near):
            ctx["oi_change"] = self.market.oi_change(sym, s["oi_hours"])
            if ctx["oi_change"] is not None:
                df = score_frame(ltf, htf, self._cfg, htf_min, ctx, hard_filter)
                pa = price_action(df, len(df) - 1, self._cfg, hard_filter=hard_filter)
        return df, ctx, pa

    def scan(self) -> list[dict]:
        found = []
        for sym in self.market.universe(self._cfg):
            try:
                df, ctx, pa = self.compute(sym)
                if df is None:
                    continue
                sig = make_signal(df.iloc[-1], pa, self._cfg)
                if sig:
                    sig["symbol"] = sym
                    found.append(sig)
            except Exception as e:
                log.warning("scan %s failed: %s", sym, e)
        found.sort(key=lambda x: x["score"], reverse=True)
        self.status.update(last_scan=time.time(), signals=len(found))
        self.last_signals = (time.time(), found)
        return found

    def resolve_symbol(self, text: str) -> str | None:
        t = text.strip().upper().replace(" ", "")
        for junk in (":USDT", "/USDT", ":USDC", "/USDC", "USDT", "USDC", "/", "-PERP", "PERP"):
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
        df, ctx, pa = self.compute(sym, oi="always")
        if df is None:
            return f"❌ مفيش بيانات كفاية عن {sym} (عملة جديدة؟)", None
        row = df.iloc[-1]
        s = self._cfg["strategy"]
        side = "long" if pa["long"]["score"] >= pa["short"]["score"] else "short"
        info = pa[side]
        prefix = "L_" if side == "long" else "S_"
        regime = {"trend": "ترند", "range": "نطاق عرضي", "mixed": "مختلط"}[pa["regime"]]
        st = {"up": "قمم وقيعان صاعدة 📈", "down": "قمم وقيعان هابطة 📉", "range": "عرضي ↔️",
              "unknown": "مش واضح"}[pa["structure"]]
        lines = [f"🧠 تحليل {sym}",
                 f"السعر: {fmt_price(row['close'])} | التذبذب: {row['atr'] / row['close']:.2%} | السوق: {regime}",
                 f"🟢 لونج: {pa['long']['score']:.0f}/100 | 🔴 شورت: {pa['short']['score']:.0f}/100",
                 f"الاتجاه الأقوى: {'لونج 🟢' if side == 'long' else 'شورت 🔴'}", "", "📐 العوامل:"]
        for k, name in FACTORS.items():
            if prefix + k in row.index:
                lines.append(("✅ " if row[prefix + k] >= 0.5 else "❌ ") + name)
            else:
                lines.append("➖ " + name + " (مفيش بيانات)")
        lines += ["", "🕯 الشموع اليابانية: " + ("، ".join(
            f"{CANDLE_NAMES[x['name']]} ({'شرائي' if x['dir'] == 'bull' else 'بيعي' if x['dir'] == 'bear' else 'محايد'})"
            for x in pa["candles"]) or "مفيش نموذج على آخر شمعة")]
        if pa["patterns"]:
            for p in pa["patterns"]:
                lines.append(f"📊 {PATTERN_NAMES[p['name']]} ({'صاعد' if p['dir'] == 'bull' else 'هابط'}): "
                             f"اختراق عند {fmt_price(p['level'])} | الهدف {fmt_price(p['target'])}")
        else:
            lines.append("📊 النماذج الفنية: مفيش نموذج مكتمل دلوقتي")
        lines.append(f"🏗 هيكل السوق: {st}" + (f" | كسر هيكل {'لفوق' if pa['bos'] == 'up' else 'لتحت'}" if pa["bos"] else ""))
        sup, res = pa["support"], pa["resistance"]
        lines.append(f"🧲 دعم: {fmt_price(sup['price']) + ' (' + str(sup['touches']) + ' لمسات)' if sup else '-'} | "
                     f"مقاومة: {fmt_price(res['price']) + ' (' + str(res['touches']) + ' لمسات)' if res else '-'}")
        if info["room_r"] is not None:
            lines.append(f"📏 المساحة لحد أقرب {'مقاومة' if side == 'long' else 'دعم'}: {info['room_r']:.1f}R")
        div = pa["divergence"]
        lines.append("〰️ دايفرجنس RSI: " + ({"bull": "شرائي", "bear": "بيعي"}.get(div) or "مفيش"))
        lines.append("🚦 Elder Impulse: " + {"green": "أخضر (شراء مسموح)", "red": "أحمر (شراء ممنوع)",
                                            "blue": "أزرق (محايد)"}[row["impulse"]])
        fng = ctx.get("fng")
        if fng is not None:
            mood = "خوف شديد" if fng <= 20 else "خوف" if fng < 45 else "محايد" if fng <= 55 else "طمع" if fng < 80 else "طمع شديد"
            lines.append(f"😱 مؤشر الخوف والطمع: {fng} ({mood})")
        fr, oi, sm = ctx.get("funding"), ctx.get("oi_change"), ctx.get("smart")
        lines.append(f"RSI {row['rsi']:.0f} | ADX {row['adx']:.0f}" + (f" | Funding {fr * 100:.3f}%" if fr is not None else ""))
        lines.append(f"Open Interest ({s['oi_hours']} ساعات): {oi:+.1%}" if oi is not None else "Open Interest: مش متاح")
        lines.append(f"المحافظ الأكثر ربحًا: {sm[0]} لونج / {sm[1]} شورت" if sm else "المحافظ الأكثر ربحًا: لسه بتتحمل")
        lines.append("البيتكوين: " + ("صاعد 📈" if ctx.get("btc_up") else "هابط 📉" if ctx.get("btc_down") else "عرضي ↔️"))
        if info["why_bonus"]:
            lines.append("➕ " + "، ".join(BONUS_NAMES[k] for k, _ in info["why_bonus"]))
        if info["why_pen"]:
            lines.append("⚠️ " + "، ".join(PENALTY_NAMES[k] for k in info["why_pen"]))
        if s.get("require_htf_trend", True) and not row["htf_up" if side == "long" else "htf_down"]:
            lines.append("⛔ عكس ترند الـ 4 ساعات (البوت مش بيدخل ترند عكسه)")
        if s.get("elder_veto", True) and row["impulse"] == ("red" if side == "long" else "green"):
            lines.append("⛔ قاعدة Elder: مفيش " + ("شراء والدفع أحمر" if side == "long" else "بيع والدفع أخضر"))
        sig = make_signal(row, pa, self._cfg)
        if sig:
            sig["symbol"] = sym
            tgt = "نسبة ربح/مخاطرة" if sig["target_src"] == "RR" else (
                "حدود النطاق" if sig["target_src"] == "range" else PATTERN_NAMES.get(sig["target_src"], sig["target_src"]))
            lines += ["", f"📌 إشارة {'لونج' if sig['side'] == 'long' else 'شورت'} ({setup_label(sig['setup'])}):",
                      f"دخول {fmt_price(sig['entry'])} | وقف {fmt_price(sig['sl'])} | هدف {fmt_price(sig['tp'])}",
                      f"الوقف ورا آخر قاع/قمة، والهدف من: {tgt}"]
        else:
            lines += ["", f"⏸ مفيش إشارة دخول دلوقتي (المطلوب {s['min_score']}/100)."]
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
                                        source=source, leaders=leaders, setup=sig.get("setup"))
            except Exception as e:
                msg = f"❌ فشل فتح {sym}: {e}"
                log.error(msg)
                if notify:
                    self.notify(msg)
                return msg
            self.risk.mark_trade(sym)
            self.invalidate()
            storage.log_trade(self.mode, sym, sig["side"], "OPEN",
                              {"entry": fill, "sl": sig["sl"], "tp": sig["tp"], "qty": qty,
                               "lev": lev, "source": source, "setup": sig.get("setup"),
                               "score": round(sig.get("score", 0), 1),
                               "reasons": (sig.get("factors") or []) + (sig.get("bonuses") or [])})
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
            finally:
                self.invalidate()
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
        if msgs:
            self.invalidate()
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
                df, _, pa = self.compute(sym, hard_filter=False)
            except Exception as e:
                log.warning("copy analysis %s: %s", sym, e)
                continue
            if df is None:
                continue
            row = df.iloc[-1]
            same, against = pa[side]["score"], pa[other]["score"]
            if c["require_ta_confirmation"] and (same < c["min_ta_score"] or against >= s["min_score"]):
                self._copy_skip[key] = time.time()
                self.notify(f"🐋 {sym}: {note}\n⏭ مانسختهاش لأن التحليل الفني ضدها "
                            f"({same:.0f}/100 معاها، {against:.0f}/100 ضدها).")
                continue
            sig = make_signal(row, pa, self._cfg, force_side=side)
            if not sig:
                self._copy_skip[key] = time.time()
                continue
            sig["symbol"] = sym
            res = self.open_trade(sig, "copy", leaders=holders, note=note)
            if res and res.startswith("⏭"):
                self._copy_skip[key] = time.time()

    def quick_backtest(self, days: int = 120) -> str:
        """Backtest the current settings on real candles of the active venue."""
        if self.market is None:
            return "❌ مش متصل بالمنصة"
        if self._bt_running:
            return "⏳ فيه اختبار شغال دلوقتي، استنى لما يخلص."
        import backtest
        self._bt_running = True
        try:
            uni = self.market.universe(self._cfg)
            core = [self.market.symbol_for_base(b) for b in ("BTC", "ETH", "SOL")]
            syms = [x for x in core if x] + [x for x in uni if x not in core][:3]
            t0 = time.time()
            sm = backtest.quick(self._cfg, self.market, syms, days, log=log.info)
        finally:
            self._bt_running = False
        if not sm:
            return "مفيش صفقات طلعت في الفترة دي بالإعدادات الحالية."
        lines = [f"🧪 نتيجة الاختبار على بيانات حقيقية ({days} يوم، {len(syms)} عملات، "
                 f"{SUPPORTED.get(self.market.id, self.market.id)})",
                 f"صفقات: {sm['trades']} | كسب: {sm['win']:.0%} | متوسط: {sm['avg_r']:+.2f}R",
                 f"معامل الربح: {sm['pf']:.2f} | العائد: {sm['ret']:+.1%} | أقصى نزول: {sm['dd']:.1%}",
                 f"(بمخاطرة {self._cfg['risk']['risk_per_trade_pct']:.1%} للصفقة، بعد العمولات)", "",
                 "حسب نوع الدخول:"]
        for name, r in sm["by_setup"].head(8).iterrows():
            lines.append(f"• {setup_label(name)}: {int(r['count'])} صفقة | كسب {r['win']:.0%} | {r['mean']:+.2f}R")
        verdict = ("✅ الاستراتيجية كسبانة في الفترة دي" if sm["pf"] >= 1.2 and sm["avg_r"] > 0.1 else
                   "⚠️ النتيجة ضعيفة، الأفضل تفضل على الورقي أو تعلّي قوة الإشارة" if sm["avg_r"] > 0 else
                   "❌ خسرانة في الفترة دي، ماتشغلهاش بفلوس حقيقية بالإعدادات دي")
        lines += ["", verdict, f"⏱ {time.time() - t0:.0f} ثانية. الأداء اللي فات مش ضمان للجاي."]
        return "\n".join(lines)

    def warm_up(self):
        """Load slow things in the background right after start (accounts, prices, index)."""
        try:
            self.connected_venues()
            self.account_snapshot()
            self.fear_greed()
        except Exception as e:
            log.debug("warm up: %s", e)

    def performance_text(self) -> str:
        """Trade journal statistics (Douglas: judge the edge over many trades, not one)."""
        rows = [t for t in storage.closed_trades(500) if t.get("R") is not None]
        if not rows:
            return ("🏆 الأداء\nلسه مفيش صفقات مقفولة كفاية. البوت بيسجل كل صفقة بنتيجتها بالـ R "
                    "(الربح أو الخسارة مقسوم على المخاطرة)، وهيطلع الإحصائيات هنا.")

        def block(title, rs):
            n = len(rs)
            wins = [r for r in rs if r > 0]
            loss = abs(sum(r for r in rs if r <= 0))
            pf = (sum(wins) / loss) if loss else float("inf")
            return (f"{title}: {n} صفقة | كسب {len(wins) / n:.0%} | متوسط {sum(rs) / n:+.2f}R | "
                    f"معامل ربح {pf:.2f}" if n else f"{title}: مفيش")

        lines = ["🏆 أداء البوت (من سجل الصفقات)", block("الكل", [t["R"] for t in rows]), ""]
        by_mode, by_src, by_setup = {}, {}, {}
        for t in rows:
            by_mode.setdefault(ENV_LABEL.get(t.get("mode"), t.get("mode")), []).append(t["R"])
            by_src.setdefault(SOURCE_LABEL.get(t.get("source"), "✋ يدوي"), []).append(t["R"])
            by_setup.setdefault(setup_label(t.get("setup")), []).append(t["R"])
        lines += [block(k, v) for k, v in by_mode.items()] + [""]
        lines += [block(k, v) for k, v in by_src.items()] + ["", "حسب نوع الدخول:"]
        for k, v in sorted(by_setup.items(), key=lambda kv: -len(kv[1]))[:8]:
            lines.append(block(k, v))
        streak = self.risk.losing_streak()
        pct, note = self.risk.risk_pct()
        lines += ["", f"خسارات متتالية دلوقتي: {streak} | المخاطرة الحالية: {pct:.2%} للصفقة"]
        if note:
            lines.append("⚠️ " + note)
        if any(t.get("estimated") for t in rows):
            lines.append("ℹ️ صفقات المنصة اللي اتقفلت بالوقف أو الهدف نتيجتها تقديرية.")
        return "\n".join(lines)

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
