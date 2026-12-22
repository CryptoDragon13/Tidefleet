"""Telegram control panel: buttons, settings, exchange connection, analysis, copy trading."""
import html
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import evm
import solana
import storage
from copytrade import short_addr
from engine import SOURCE_LABEL, AgentNotApproved, MainWalletKey, fmt_price, fmt_signal
from exchange import ENV_LABEL, NEEDS_PASSWORD, SUPPORTED
from knowledge import KNOWLEDGE
from telegram_bot import keyboard
from ui_pump import PumpUI

log = logging.getLogger("ui")
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

KEY_HINTS = {
    ("binance", "testnet"): "demo.binance.com ← الصورة الشخصية ← Demo Trading API",
    ("binance", "live"): "binance.com ← الحساب ← API Management",
    ("bybit", "testnet"): "Bybit ← Demo Trading ← API",
    ("bybit", "live"): "Bybit ← الحساب ← API",
    ("okx", "testnet"): "OKX ← Demo trading ← Demo trading API (هتحتاج Passphrase)",
    ("okx", "live"): "OKX ← الحساب ← API (هتحتاج Passphrase)",
    ("bitget", "testnet"): "Bitget ← Demo trading ← API (هتحتاج Passphrase)",
    ("bitget", "live"): "Bitget ← الحساب ← API Management (هتحتاج Passphrase)",
}
HL_APP = {"live": "app.hyperliquid.xyz/API", "testnet": "app.hyperliquid-testnet.xyz/API"}
NEVER_SEND = ("⚠️ عمري ما هطلب منك الكلمات السرية (Secret Recovery Phrase) ولا المفتاح الخاص "
              "بمحفظة MetaMask. أي حد يطلبهم منك نصاب.")

SETTING_TYPES = {
    "risk.risk_per_trade_pct": float, "risk.max_leverage": int, "risk.max_open_positions": int,
    "strategy.min_score": int, "copy.min_wallets_agree": int,
    "execution.auto_trade": bool, "analysis.enabled": bool, "copy.enabled": bool,
    "copy.require_ta_confirmation": bool, "copy.close_with_leaders": bool,
    "universe.crypto_only": bool, "exchange.id": str,
    "strategy.range_playbook": bool, "strategy.elder_veto": bool,
    "pump.enabled": bool, "pump.buy_sol": float, "pump.take_profit_pct": int, "pump.stop_loss_pct": int,
    "pump.max_positions": int, "pump.min_leader_buy_sol": float, "pump.min_wallets_agree": int,
    "pump.sell_with_leader": bool, "pump.auto.enabled": bool, "pump.size_pct": int,
    "pump.daily_loss_trades": int,
}
EVENT_LABEL = {"OPEN": "🟢 فتح", "TP": "🎯 هدف", "SL": "🛑 وقف", "CLOSED": "🔔 اتقفلت",
               "MANUAL": "✋ قفل يدوي", "LEADERS_EXIT": "🐋 قفل مع المحافظ", "BACKUP_SL": "⚠️ حماية",
               "LEADER": "🐋 المحفظة باعت", "TIME": "⏰ خلص الوقت", "GONE": "❔ مش في المحفظة",
               "GOAL": "🏁 هدف الربح"}
MODE_LABEL = {**ENV_LABEL, "pump_paper": "🐸🧪 ورقي", "pump_live": "🐸💰 حقيقي"}


def check(v) -> str:
    return "✅" if v else "⬜"


def mark(cur, val, label) -> str:
    return ("✓ " if cur == val else "") + label


class UI(PumpUI):
    def __init__(self, engine, tg):
        self.e, self.tg = engine, tg
        self.state = None
        self.pending: dict = {}
        self.pos_cache: list = []
        tg.on_message = self.on_message
        tg.on_callback = self.on_callback
        try:
            self.tz = ZoneInfo(engine.cfg.get("display_tz", "Africa/Cairo"))
        except Exception:
            self.tz = timezone.utc

    # ---------- helpers ----------
    def t(self, ts) -> str:
        return datetime.fromtimestamp(ts, self.tz).strftime("%H:%M") if ts else "لسه"

    def show(self, text, kb=None, mid=None, html_mode: bool = False):
        if mid and self.tg.edit(self.tg.chat, mid, text, kb, html=html_mode):
            return mid
        return self.tg.send(text, kb, html=html_mode)

    def back(self):
        return [("🏠 الرئيسية", "m:home")]

    def remember(self, sig) -> str:
        now = time.time()
        for k in [k for k, (t, _) in self.pending.items() if now - t > 900]:
            self.pending.pop(k, None)
        pid = secrets.token_hex(3)
        self.pending[pid] = (now, sig)
        return pid

    def spawn(self, fn):
        def run():
            try:
                fn()
            except Exception as ex:
                log.exception("ui job failed")
                self.tg.send(f"❌ حصل خطأ: {type(ex).__name__}: {str(ex)[:150]}")
        threading.Thread(target=run, daemon=True).start()

    # ---------- home ----------
    def home_text(self) -> str:
        e, cfg = self.e, self.e.cfg
        ex_id = e.market.id if e.market else cfg["exchange"]["id"]
        lines = ["🤖 لوحة التحكم",
                 f"الوضع: {ENV_LABEL[e.mode]} | المنصة: {SUPPORTED.get(ex_id, ex_id)}"]
        if e.broker:
            eq, pos, err = e.account_snapshot()
            if err or eq is None:
                lines.append(f"⚠️ مش قادر أقرا الحساب: {err}")
            else:
                upnl = sum(p.get("upnl") or 0 for p in pos.values())
                lines.append(f"الرصيد: {eq:,.2f} {e.quote} | مفتوح: {upnl:+.2f}")
                lines.append(f"صفقات مفتوحة: {len(pos)}/{cfg['risk']['max_open_positions']}")
        if e.paused():
            trading = "⏸ متوقف"
        elif not cfg["execution"]["auto_trade"]:
            trading = "🔔 تنبيهات بس"
        else:
            trading = "▶️ شغال أوتوماتيك"
        lines.append(f"التداول: {trading}")
        lines.append(f"التحليل الفني: {check(cfg['analysis']['enabled'])} | "
                     f"نسخ المحافظ: {check(cfg['copy']['enabled'])} ({len(e.copy.wallets)} محفظة)")
        lines.append(f"آخر فحص للسوق: {self.t(e.status['last_scan'])} | "
                     f"آخر متابعة للمحافظ: {self.t(e.copy.last_poll)}")
        pf = getattr(e, "pump", None)
        if pf is not None:
            pc = pf.cfg
            lines.append(f"🐸 pump.fun: {'💰 حقيقي' if pf.mode == 'live' else '🧪 ورقي'} | "
                         f"{len(pf.positions())} صفقة | {len(pf.leaders())} محفظة"
                         + ("" if pc.get("enabled", True) else " | ⬜ متوقف"))
        if e.status.get("error"):
            lines.append(f"⚠️ {e.status['error']}")
        return "\n".join(lines)

    def home_kb(self):
        return keyboard([
            [("📊 تحديث", "m:home"), ("📈 صفقاتي", "m:pos")],
            [("🔍 أفضل الفرص", "m:scan"), ("🧠 حلل عملة", "m:an")],
            [("🐋 نسخ المحافظ", "m:copy"), ("🐸 pump.fun", "f:home")],
            [("⚙️ الإعدادات", "m:set")],
            [("🔗 ربط المنصة", "m:con"), ("🧾 السجل", "m:hist")],
            [("🏆 الأداء", "m:perf"), ("📚 المعرفة", "m:know")],
            [("🧪 اختبار الاستراتيجية", "m:bt")],
            [("▶️ تشغيل التداول", "m:resume")] if self.e.paused() else [("⏸ إيقاف التداول", "m:pause")],
        ])

    def home(self, mid=None, header: str = ""):
        self.show((header + "\n\n" if header else "") + self.home_text(), self.home_kb(), mid)

    # ---------- positions ----------
    def positions_view(self, mid=None):
        e = self.e
        if not e.broker:
            return self.show("❌ مش متصل بحساب تداول.\n" + str(e.status["error"]),
                             keyboard([self.back()]), mid)
        _, pos, err = e.account_snapshot(max_age=3)
        if err:
            return self.show(f"⚠️ مش قادر أقرا الصفقات: {err}", keyboard([[("🔄 تحديث", "m:pos")], self.back()]), mid)
        self.pos_cache = list(pos)
        if not pos:
            return self.show("مفيش صفقات مفتوحة.", keyboard([[("🔄 تحديث", "m:pos")], self.back()]), mid)
        lines = [f"📈 الصفقات المفتوحة ({ENV_LABEL[e.mode]})"]
        rows = []
        for i, (sym, p) in enumerate(pos.items()):
            arrow = "🟢 LONG" if p["side"] == "long" else "🔴 SHORT"
            managed = p.get("managed", True)
            src = SOURCE_LABEL.get(p.get("source"), "✋ يدوي") if managed else "مش من البوت"
            lines.append(f"\n{i + 1}. {sym} {arrow} x{p.get('lev') or '-'}\n"
                         f"   دخول {fmt_price(p['entry'])} | الآن {fmt_price(p.get('price'))} | "
                         f"{(p.get('upnl') or 0):+.2f} {e.quote}\n"
                         f"   وقف {fmt_price(p.get('sl'))} | هدف {fmt_price(p.get('tp'))} | {src}")
            if managed and len(rows) < 8:
                rows.append([(f"❌ اقفل {i + 1}. {sym.split('/')[0]}", f"p:c:{i}")])
        rows.append([("🛑 اقفل كل صفقات البوت", "p:all")])
        rows.append([("🔄 تحديث", "m:pos")] + self.back())
        self.show("\n".join(lines), keyboard(rows), mid)

    # ---------- scan & analysis ----------
    def _scan_result(self, sigs, when, m):
        age = f"آخر فحص: {self.t(when)}"
        if not sigs:
            return self.show(f"مفيش فرص بالشروط الحالية (المطلوب {self.e.cfg['strategy']['min_score']}/100).\n{age}",
                             keyboard([[("🔄 فحص دلوقتي", "m:scan_new")], self.back()]), m)
        lines, rows = [f"🔍 أقوى الفرص ({age}):"], []
        for i, s in enumerate(sigs[:5], 1):
            lines.append(f"\n{i}. " + fmt_signal(s))
            rows.append([(f"✅ افتح {i}. {s['symbol'].split('/')[0]}", f"t:o:{self.remember(s)}")])
        rows.append([("🔄 فحص دلوقتي", "m:scan_new")] + self.back())
        self.show("\n".join(lines), keyboard(rows), m)

    def scan(self, mid=None, fresh=False):
        when, sigs = self.e.last_signals
        if not fresh and when and time.time() - when < 20 * 60:     # the bot scans every 15 min
            return self._scan_result(sigs, when, mid)
        m = self.show("⏳ بفحص أعلى العملات سيولة… (حوالي دقيقة)", None, mid)

        def job():
            if self.e.market is None:
                return self.show("❌ مش متصل بالمنصة: " + str(self.e.status["error"]),
                                 keyboard([self.back()]), m)
            sigs = self.e.scan()[:5]
            return self._scan_result(sigs, time.time(), m)

        self.spawn(job)

    def ask_symbol(self, mid=None):
        self.state = {"name": "symbol", "expires": time.time() + 300}
        self.show("🧠 اكتب اسم العملة اللي عايز أحللها (مثال: BTC أو SOL أو PEPE)",
                  keyboard([[("إلغاء", "x:cancel")]]), mid)

    def do_analyze(self, text: str):
        m = self.tg.send(f"⏳ بحلل {text.strip().upper()[:15]}…")

        def job():
            report, sig = self.e.analyze(text)
            rows = []
            if sig:
                rows.append([("✅ افتح الصفقة دي", f"t:o:{self.remember(sig)}")])
            rows.append([("🧠 عملة تانية", "m:an")] + self.back())
            self.show(report, keyboard(rows), m)
        self.spawn(job)

    def open_pending(self, pid: str):
        item = self.pending.pop(pid, None)
        if not item or time.time() - item[0] > 900:
            return self.tg.send("⌛ الإشارة دي قديمة، اعمل فحص أو تحليل جديد.")
        self.spawn(lambda: self.tg.send(self.e.open_trade(item[1], "manual", manual=True, notify=False)
                                        or "تمام"))

    # ---------- copy trading ----------
    def copy_view(self, mid=None):
        c, cp = self.e.cfg["copy"], self.e.copy
        lines = ["🐋 نسخ صفقات أكتر المحافظ ربحًا (Hyperliquid)",
                 f"الحالة: {'✅ شغال' if c['enabled'] else '⬜ متوقف'}",
                 f"محافظ متابَعة: {len(cp.wallets)} | آخر تحديث للقائمة: {self.t(cp.last_refresh)}",
                 f"البوت بيدخل لما {c['min_wallets_agree']} محافظ أو أكتر يفتحوا نفس الصفقة",
                 f"تأكيد بالتحليل الفني: {check(c['require_ta_confirmation'])} | "
                 f"اقفل لما هما يقفلوا: {check(c['close_with_leaders'])}",
                 "",
                 f"الاختيار: ربحانين الأسبوع والشهر ومن الأول، حسابهم فوق ${c['min_account_value']:,.0f}، "
                 "ومش بوتات سرعة. الدخول بإدارة المخاطرة بتاعتك مش بتاعتهم."]
        if cp.error:
            lines.append(f"⚠️ {cp.error}")
        n = c["min_wallets_agree"]
        kb = keyboard([
            [("✅ النسخ شغال" if c["enabled"] else "⬜ النسخ متوقف", "s:copy.enabled:t")],
            [(mark(n, 1, "👥 محفظة 1"), "s:copy.min_wallets_agree:1"),
             (mark(n, 2, "👥 2"), "s:copy.min_wallets_agree:2"),
             (mark(n, 3, "👥 3"), "s:copy.min_wallets_agree:3")],
            [(f"🧠 تأكيد بالتحليل {check(c['require_ta_confirmation'])}", "s:copy.require_ta_confirmation:t"),
             (f"🚪 اقفل معاهم {check(c['close_with_leaders'])}", "s:copy.close_with_leaders:t")],
            [("📋 المحافظ", "w:list"), ("🔄 تحديث القائمة", "w:ref")],
            [("➕ ضيف محفظة", "w:add")] + self.back(),
        ])
        self.show("\n".join(lines), kb, mid)

    def wallets_view(self, mid=None):
        manual = self.e.cfg["copy"].get("manual_wallets") or []
        rows = [[(f"🗑 شيل {short_addr(a)}", f"w:rm:{i}")] for i, a in enumerate(manual[:5])]
        rows.append([("🔙 رجوع", "m:copy")] + self.back())
        self.show(self.e.wallets_text(10), keyboard(rows), mid)

    def on_wallet_input(self, text: str):
        self.state = None
        a = text.strip()
        if not ADDR_RE.match(a):
            return self.tg.send("❌ ده مش عنوان محفظة صحيح (لازم يبدأ بـ 0x وطوله 42 حرف).",
                                keyboard([[("🔙 رجوع", "m:copy")]]))
        lst = [x.lower() for x in self.e.cfg["copy"].get("manual_wallets") or []]
        if a.lower() not in lst:
            lst.append(a.lower())
        self.e.set("copy.manual_wallets", lst)
        self.tg.send(f"✅ ضفت المحفظة {short_addr(a)}، البوت هيتابعها من الدورة الجاية.",
                     keyboard([[("📋 المحافظ", "w:list"), ("🔙 رجوع", "m:copy")]]))

    # ---------- settings ----------
    def settings_view(self, mid=None):
        cfg = self.e.cfg
        r, s = cfg["risk"], cfg["strategy"]
        ex_id = cfg["exchange"]["id"]
        lines = ["⚙️ الإعدادات",
                 f"الوضع: {ENV_LABEL[self.e.mode]} | المنصة: {SUPPORTED.get(ex_id, ex_id)}",
                 f"المخاطرة: {r['risk_per_trade_pct']:.1%} من الحساب في الصفقة | أقصى رافعة: {r['max_leverage']}x",
                 f"أقصى صفقات: {r['max_open_positions']} | قوة الإشارة المطلوبة: {s['min_score']}/100",
                 "",
                 "المنصة النشطة: اللي البوت بيحلل ويتداول عليها دلوقتي.",
                 "🧪 ورقي: فلوس وهمية جوه البوت",
                 "🧪 تجريبي: حساب Demo على المنصة",
                 "💰 حقيقي: فلوسك الحقيقية"]
        m, rp = self.e.mode, r["risk_per_trade_pct"]
        lev, mx, ms = r["max_leverage"], r["max_open_positions"], s["min_score"]
        venues = [v for v in SUPPORTED if v == ex_id or v in self.e.connected_venues()]
        kb = keyboard([
            [(mark(ex_id, v, SUPPORTED[v]), f"s:exchange.id:{v}") for v in venues],
            [(mark(m, "paper", "🧪 ورقي"), "s:mode:paper"), (mark(m, "testnet", "🧪 تجريبي"), "s:mode:testnet"),
             (mark(m, "live", "💰 حقيقي"), "s:mode:live")],
            [(f"🤖 أوتوماتيك {check(cfg['execution']['auto_trade'])}", "s:execution.auto_trade:t"),
             (f"📐 التحليل {check(cfg['analysis']['enabled'])}", "s:analysis.enabled:t")],
            [(mark(rp, 0.005, "⚠️ 0.5%"), "s:risk.risk_per_trade_pct:0.005"),
             (mark(rp, 0.01, "1%"), "s:risk.risk_per_trade_pct:0.01"),
             (mark(rp, 0.02, "2%"), "s:risk.risk_per_trade_pct:0.02")],
            [(mark(lev, 3, "🎚 3x"), "s:risk.max_leverage:3"), (mark(lev, 5, "5x"), "s:risk.max_leverage:5"),
             (mark(lev, 10, "10x"), "s:risk.max_leverage:10")],
            [(mark(mx, 3, "🔢 3 صفقات"), "s:risk.max_open_positions:3"),
             (mark(mx, 5, "5"), "s:risk.max_open_positions:5"), (mark(mx, 8, "8"), "s:risk.max_open_positions:8")],
            [(mark(ms, 60, "🎯 60"), "s:strategy.min_score:60"), (mark(ms, 70, "70"), "s:strategy.min_score:70"),
             (mark(ms, 80, "80"), "s:strategy.min_score:80")],
            [(f"📦 تداول النطاق {check(s.get('range_playbook', True))}", "s:strategy.range_playbook:t"),
             (f"🚦 قاعدة Elder {check(s.get('elder_veto', True))}", "s:strategy.elder_veto:t")],
            [(f"🪙 كريبتو بس (من غير أسهم) {check(cfg['universe'].get('crypto_only', True))}",
              "s:universe.crypto_only:t")],
            self.back(),
        ])
        self.show("\n".join(lines), kb, mid)

    def _get(self, path):
        d = self.e.cfg
        for k in path.split("."):
            d = d.get(k) if isinstance(d, dict) else None
        return d

    def on_setting(self, path: str, raw: str, mid):
        if path in ("mode", "modeok"):
            return self.change_mode(raw, mid, confirmed=path == "modeok")
        typ = SETTING_TYPES.get(path)
        if not typ:
            return
        if path == "exchange.id":
            if raw not in SUPPORTED:
                return
            if self.e.mode != "paper" and not self.e.account(self.e.mode, raw):
                return self.show(f"❌ مفيش حساب {ENV_LABEL[self.e.mode]} على {SUPPORTED[raw]}. اربطه الأول "
                                 "أو حوّل للورقي.", keyboard([[("🔗 ربط المنصة", "m:con")], [("🔙 رجوع", "m:set")]]), mid)
        value = (not bool(self._get(path))) if raw == "t" else typ(raw)
        self.e.set(path, value)
        if path.startswith("pump."):
            return (self.pump_home if path in ("pump.enabled", "pump.auto.enabled") else self.pump_settings)(mid)
        (self.copy_view if path.startswith("copy.") else self.settings_view)(mid)

    def change_mode(self, mode: str, mid, confirmed=False):
        if mode not in ENV_LABEL:
            return
        if mode != "paper" and not self.e.account(mode):
            return self.show(f"❌ مفيش حساب {ENV_LABEL[mode]} مربوط. اربطه الأول.",
                             keyboard([[("🔗 ربط المنصة", "m:con")], [("🔙 رجوع", "m:set")]]), mid)
        if mode == "live" and not self.e.live_allowed():
            return self.show("🔒 الوضع الحقيقي مقفول للأمان.\n"
                             "عشان تفتحه، ضيف المتغير ده بنفسك في Railway Variables:\n"
                             "BOT_LIVE_CONFIRM = I_UNDERSTAND_THE_RISK\n"
                             "وبعد ما Railway يعيد التشغيل ارجع هنا ودوس 💰 حقيقي.",
                             keyboard([[("🔙 رجوع", "m:set")]]), mid)
        if mode == "live" and not confirmed:
            return self.show("⚠️ هتحوّل للتداول بفلوسك الحقيقية.\n"
                             "البوت هيفتح ويقفل صفقات لوحده بالرافعة، والخسارة واردة.\nمتأكد؟",
                             keyboard([[("✅ أيوه، فعّل الحقيقي", "s:modeok:live")],
                                       [("🔙 لأ، رجوع", "m:set")]]), mid)
        self.e.set("mode", mode)
        if self.e.status.get("error"):
            self.tg.send(f"⚠️ اتحولت لل{ENV_LABEL[mode]} بس فيه مشكلة في الاتصال:\n{self.e.status['error']}")
        self.settings_view(mid)

    # ---------- exchange connection ----------
    def connect_view(self, mid=None):
        active = self.e.cfg["exchange"]["id"]
        linked = self.e.connected_venues()
        lines = ["🔗 ربط المنصات", f"المنصة النشطة: {SUPPORTED.get(active, active)}", ""]
        if linked:
            for v, envs in linked.items():
                lines.append(f"✅ {SUPPORTED[v]}: " + " و ".join(ENV_LABEL[x] for x in envs))
        else:
            lines.append("مفيش حسابات مربوطة لسه.")
        lines += ["", "اختار اللي عايز تربطه:"]
        rows = [[("Binance", "c:x:binance"), ("Bybit", "c:x:bybit")],
                [("OKX", "c:x:okx"), ("Bitget", "c:x:bitget")],
                [("🦊 Hyperliquid (MetaMask)", "c:x:hyperliquid")]]
        dels = [(f"🗑 {SUPPORTED[v]} {ENV_LABEL[x]}", f"c:d:{v}:{x}") for v, envs in linked.items() for x in envs]
        for i in range(0, len(dels), 2):
            rows.append(dels[i:i + 2])
        rows.append(self.back())
        self.show("\n".join(lines), keyboard(rows), mid)

    def choose_env(self, ex: str, mid):
        if ex == "hyperliquid":
            text = ("🦊 Hyperliquid منصة عقود آجلة على البلوكتشين. فلوسك بتفضل في محفظتك MetaMask، "
                    "والبوت بيتداول من خلال API Wallet إنت بتوافق عليها من MetaMask. "
                    "الـ API Wallet تقدر تفتح وتقفل صفقات بس، ومتقدرش تسحب فلوس.\n\n"
                    "🧪 تجريبي: Hyperliquid Testnet\n💰 حقيقي: فلوسك الحقيقية")
        else:
            text = (f"نوع الحساب على {SUPPORTED[ex]}؟\n"
                    "🧪 تجريبي: فلوس وهمية على المنصة (Demo)، ابدأ بيه\n"
                    "💰 حقيقي: فلوسك الحقيقية")
        self.show(text, keyboard([[("🧪 تجريبي", f"c:e:{ex}:testnet"), ("💰 حقيقي", f"c:e:{ex}:live")],
                                  [("🔙 رجوع", "m:con")]]), mid)

    # ---------- Hyperliquid (MetaMask) ----------
    def start_hyperliquid(self, env: str, mid):
        key = evm.new_private_key()
        addr = evm.private_key_to_address(key)
        self.state = {"name": "hl", "env": env, "agent_key": key, "agent": addr,
                      "expires": time.time() + 1800}
        self.show(f"🦊 ربط Hyperliquid (ال{ENV_LABEL[env]}) بمحفظة MetaMask\n\n"
                  "عملتلك API Wallet جديدة. مفتاحها السري فاضل عندي، وإنت هتوافق عليها بس من MetaMask:\n\n"
                  "1. افتح تطبيق MetaMask ← Browser، وادخل على:\n"
                  f"<code>{HL_APP[env]}</code>\n"
                  "2. دوس Connect واختار MetaMask. ولو لسه، اعمل Deposit لـ USDC.\n"
                  "3. في صفحة API اكتب اسم (مثلًا TradeBot)، وفي خانة العنوان الصق ده بدل ما تدوس Generate:\n"
                  f"<code>{addr}</code>\n"
                  "4. دوس Authorize API Wallet، واختار المدة MAX، ووقّع من MetaMask.\n"
                  "5. ارجع هنا ودوس ✅ عملت Authorize.\n\n"
                  + html.escape(NEVER_SEND),
                  keyboard([[("✅ عملت Authorize", f"h:chk:{env}")],
                            [("Hyperliquid عملّي المفتاح بنفسه", f"h:own:{env}")],
                            [("إلغاء", "x:cancel")]]), mid, html_mode=True)

    def ask_hl_key(self, env: str, mid):
        self.state = {"name": "hl_key", "env": env, "expires": time.time() + 900}
        self.show("تمام. لو Hyperliquid عملّك الـ API Wallet بزرار Generate، هيكون ورّاك الـ Private Key "
                  "بتاعها (بيبدأ بـ 0x وطوله 66 حرف).\n"
                  "ابعتهولي هنا، وهمسح رسالتك فورًا.\n\n"
                  "❗ ابعت مفتاح الـ API Wallet بس، مش مفتاح محفظة MetaMask نفسها.\n" + NEVER_SEND,
                  keyboard([[("إلغاء", "x:cancel")]]), mid)

    def finish_hyperliquid(self, env: str, agent_key: str, m, keep_state: bool):
        def job():
            try:
                usdc, where, master = self.e.connect_hyperliquid(env, agent_key)
            except MainWalletKey:
                self.state = None
                return self.show("🚨 ده المفتاح الخاص بمحفظتك الأساسية، مش مفتاح API Wallet!\n"
                                 "ماخزنتهوش ومسحت الرسالة. المفتاح ده بيدّي أي حد يشوفه تحكم كامل في فلوسك، "
                                 "فلو كنت بعته أو لصقته في أي مكان تاني، انقل فلوسك لمحفظة جديدة.\n\n"
                                 "ارجع لـ 🔗 ربط المنصة واعمل API Wallet.",
                                 keyboard([[("🔗 ربط المنصة", "m:con")], self.back()]), m)
            except AgentNotApproved:
                if keep_state:
                    return self.show("⏳ لسه مش لاقي موافقة على الـ API Wallet دي من أي محفظة.\n"
                                     "اتأكد إنك لصقت العنوان صح، ودوست Authorize، ووقّعت من MetaMask، "
                                     "وبعدين دوس ✅ تاني.",
                                     keyboard([[("✅ عملت Authorize", f"h:chk:{env}")],
                                               [("إلغاء", "x:cancel")]]), m)
                return self.show("❌ الـ API Wallet دي مش متوافق عليها من أي محفظة على Hyperliquid.",
                                 keyboard([[("🔗 ربط المنصة", "m:con")], self.back()]), m)
            except Exception as err:
                return self.show(f"❌ حصل خطأ: {type(err).__name__}: {str(err)[:150]}",
                                 keyboard([[("🔗 ربط المنصة", "m:con")], self.back()]), m)
            self.state = None
            rows = []
            if self.e.cfg["exchange"]["id"] != "hyperliquid":
                rows.append([("خلّي Hyperliquid المنصة النشطة", "s:exchange.id:hyperliquid")])
            if self.e.mode != env:
                rows.append([(f"🔀 حوّل لل{ENV_LABEL[env]}", f"s:mode:{env}")])
            rows.append(self.back())
            self.show(f"✅ اتربط Hyperliquid ال{ENV_LABEL[env]}.\n"
                      f"محفظة MetaMask: {short_addr(master)}\n"
                      f"رصيد USDC: {usdc:,.2f}\n"
                      f"مفتاح الـ API Wallet متخزن مشفّر في: {where}", keyboard(rows), m)
        self.spawn(job)

    def start_keys(self, ex: str, env: str, mid):
        self.state = {"name": "keys", "step": "key", "exchange": ex, "env": env, "data": {},
                      "expires": time.time() + 600}
        self.show(f"🔐 ربط {SUPPORTED[ex]} (ال{ENV_LABEL[env]})\n\n"
                  f"1. اعمل API Key من: {KEY_HINTS[(ex, env)]}\n"
                  "2. فعّل صلاحية التداول (Futures) بس، واقفل صلاحية السحب (Withdraw) تمامًا.\n"
                  "3. ابعتلي الـ API Key هنا في رسالة.\n\n"
                  "🔒 هحذف أي رسالة فيها مفتاح أول ما أقراها، والمفاتيح بتتخزن مشفّرة.",
                  keyboard([[("إلغاء", "x:cancel")]]), mid)

    def start_ed25519(self, ex: str, env: str, mid):
        """Binance: the bot makes an Ed25519 key pair. You register only the PUBLIC key
        on Binance, so no secret ever passes through Telegram, and Binance allows
        trading on self-generated keys without a fixed IP."""
        from cryptography.hazmat.primitives import serialization as ser
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        k = Ed25519PrivateKey.generate()
        priv = k.private_bytes(ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption()).decode()
        pub = k.public_key().public_bytes(ser.Encoding.PEM, ser.PublicFormat.SubjectPublicKeyInfo).decode()
        self.state = {"name": "keys", "mode": "ed25519", "step": "key", "exchange": ex, "env": env,
                      "data": {"secret": priv}, "expires": time.time() + 1800}
        self.show(f"🔐 ربط Binance (ال{ENV_LABEL[env]}) بمفتاح Ed25519\n\n"
                  "عملتلك مفتاح أمان. الجزء السري فاضل عندي ومش هيتبعت لأي حد، "
                  "وإنت هتدي Binance الجزء العام بس:\n\n"
                  "1. اتأكد إن حساب العقود (Futures) مفعّل على Binance الأول.\n"
                  "2. 👛 محفظة العقود USDⓈ-M هي محفظة البوت: حوّل لها من Spot المبلغ اللي عايز البوت "
                  "يتداول بيه بس (Assets ← Transfer). البوت مش هيقدر يلمس أي فلوس برّاها.\n"
                  "3. من موقع Binance: الحساب ← API Management ← Create API ← <b>Self-generated</b>.\n"
                  "4. الصق المفتاح العام ده (دوس عليه يتنسخ):\n"
                  f"<pre>{html.escape(pub.strip())}</pre>\n"
                  "5. فعّل <b>Enable Futures</b> بس. متفعّلش السحب (Withdrawals) ولا التحويل (Universal Transfer).\n"
                  "6. Binance هيديك API Key، ابعتهولي هنا.\n\n"
                  "⏳ المفتاح ده صالح 30 دقيقة. لو لغيت، هعملك واحد جديد.",
                  keyboard([[("🔑 عندي مفتاح عادي و IP ثابت", f"c:h:{ex}:{env}")],
                            [("إلغاء", "x:cancel")]]), mid, html_mode=True)

    def on_keys_input(self, msg):
        st = self.state
        text = (msg.get("text") or "").strip()
        deleted = self.tg.delete(msg["chat"]["id"], msg["message_id"])
        warn = "" if deleted else "\n⚠️ مقدرتش أمسح رسالتك، امسحها بإيدك."
        cancel = keyboard([[("إلغاء", "x:cancel")]])
        if not text or " " in text or len(text) < 8:
            return self.tg.send("❌ ده مش شكل مفتاح، ابعته تاني." + warn, cancel)
        st["data"][st["step"]] = text
        if st["step"] == "key" and st.get("mode") == "ed25519":
            pass                                   # private key already made by the bot
        elif st["step"] == "key":
            st["step"] = "secret"
            return self.tg.send("✅ استلمت الـ API Key ومسحت الرسالة.\nابعت الـ Secret Key دلوقتي." + warn, cancel)
        if st["step"] == "secret" and st["exchange"] in NEEDS_PASSWORD:
            st["step"] = "password"
            return self.tg.send("✅ استلمت الـ Secret.\nابعت الـ Passphrase اللي عملتها مع المفتاح." + warn, cancel)
        self.state = None
        data, ex, env = st["data"], st["exchange"], st["env"]
        priv = data.get("secret") if st.get("mode") == "ed25519" else None
        m = self.tg.send("⏳ بتأكد من المفاتيح مع المنصة…" + warn)

        def job():
            try:
                usdt, where = self.e.connect_account(ex, env, data["key"], data["secret"], data.get("password"))
            except Exception as err:
                if priv:      # keep the same key pair so the user can fix permissions and resend
                    self.state = {"name": "keys", "mode": "ed25519", "step": "key", "exchange": ex,
                                  "env": env, "data": {"secret": priv}, "expires": time.time() + 1800}
                    return self.show(f"❌ Binance رفض المفتاح:\n{type(err).__name__}: {str(err)[:150]}\n\n"
                                     "اتأكد إنك لصقت المفتاح العام كامل وفعّلت Enable Futures، "
                                     "وبعدين ابعتلي الـ API Key تاني (نفس المفتاح العام لسه شغال).",
                                     keyboard([[("إلغاء", "x:cancel")]]), m)
                return self.show(f"❌ المنصة رفضت المفاتيح أو حصل خطأ:\n{type(err).__name__}: {str(err)[:150]}\n\n"
                                 f"اتأكد إن المفتاح {ENV_LABEL[env]} ومن {SUPPORTED[ex]}، وإن صلاحية Futures مفعّلة.",
                                 keyboard([[("🔁 جرّب تاني", f"c:e:{ex}:{env}")], self.back()]), m)
            finally:
                data.clear()
            rows = []
            if self.e.mode != env:
                rows.append([(f"🔀 حوّل لل{ENV_LABEL[env]} دلوقتي", f"s:mode:{env}")])
            rows.append(self.back())
            wallet = "رصيد محفظة العقود (محفظة البوت)" if ex == "binance" else "رصيد USDT"
            self.show(f"✅ اتربط حساب {SUPPORTED[ex]} ال{ENV_LABEL[env]}.\n"
                      f"{wallet}: {usdt:,.2f} USDT\nالمفاتيح متخزنة مشفّرة في: {where}\n"
                      "البوت يقدر يتداول بس، وميقدرش يسحب أو يحوّل فلوس.", keyboard(rows), m)
        self.spawn(job)

    # ---------- knowledge / performance / strategy test ----------
    def knowledge_view(self, mid=None):
        self.show(KNOWLEDGE, keyboard([self.back()]), mid)

    def performance_view(self, mid=None):
        self.show(self.e.performance_text(), keyboard([[("🔄 تحديث", "m:perf")], self.back()]), mid)

    def backtest_view(self, mid=None):
        m = self.show("🧪 بختبر الإعدادات الحالية على آخر 120 يوم من البيانات الحقيقية… "
                      "(ممكن ياخد دقيقتين)", None, mid)
        self.spawn(lambda: self.show(self.e.quick_backtest(), keyboard([[("🔁 اختبر تاني", "m:bt")], self.back()]), m))

    # ---------- history ----------
    def history_view(self, mid=None):
        rows = storage.recent_trades(15)
        if not rows:
            text = "مفيش عمليات لسه."
        else:
            lines = ["🧾 آخر العمليات:"]
            for r in rows:
                pnl = f" | {r['pnl']:+.2f}$" if r.get("pnl") is not None else ""
                if r.get("pnl_sol") is not None:
                    pnl = f" | {r['pnl_sol']:+.4f} SOL"
                src = SOURCE_LABEL.get(r.get("source"), "")
                rr = f" | {r['R']:+.2f}R" if r.get("R") is not None else ""
                lines.append(f"{EVENT_LABEL.get(r['event'], r['event'])} {r['symbol'].split('/')[0]} "
                             f"{r['side']} {src}{pnl}{rr} [{MODE_LABEL.get(r.get('mode'), r.get('mode'))}]")
            text = "\n".join(lines)
        self.show(text, keyboard([[("🔄 تحديث", "m:hist")], self.back()]), mid)

    # ---------- routing ----------
    def on_message(self, msg):
        text = (msg.get("text") or "").strip()
        st = self.state
        if st and time.time() > st.get("expires", 0):
            self.state = st = None
        if evm.looks_like_seed_phrase(text) or solana.looks_like_secret(text) or (
                evm.is_private_key(text) and not (st and st["name"] in ("keys", "hl_key"))):
            self.tg.delete(msg["chat"]["id"], msg["message_id"])
            return self.tg.send("🚨 مسحت رسالتك لأنها شكلها كلمات سرية أو مفتاح خاص لمحفظة.\n"
                                "متبعتش الحاجات دي لأي حد ولا لأي بوت. ولو كانت بتاعة محفظة فيها فلوس "
                                "وحد ممكن يكون شافها، انقل فلوسك لمحفظة جديدة.")
        if st and text and not text.startswith("/"):
            if st["name"] == "hl_key":
                self.tg.delete(msg["chat"]["id"], msg["message_id"])
                if not evm.is_private_key(text):
                    return self.tg.send("❌ ده مش شكل مفتاح (لازم 64 حرف hex، ممكن يبدأ بـ 0x).",
                                        keyboard([[("إلغاء", "x:cancel")]]))
                env = st["env"]
                self.state = None
                m = self.tg.send("⏳ بتأكد من المفتاح مع Hyperliquid…")
                return self.finish_hyperliquid(env, text, m, keep_state=False)
            if st["name"] == "keys":
                return self.on_keys_input(msg)
            if st["name"] == "symbol":
                self.state = None
                return self.do_analyze(text)
            if st["name"] == "wallet":
                return self.on_wallet_input(text)
            if st["name"] == "pump_wallet":
                return self.pump_wallet_input(text)
            if st["name"] == "pump_wd":
                return self.pump_wd_input(text)
            if st["name"] == "pump_key":
                return self.pump_key_input(msg)
            if st["name"] == "pump_goal":
                return self.pump_goal_input(text)
            if st["name"] == "pump_rpc":
                return self.pump_rpc_input(msg)
        self.state = None
        cmd = text.split()[0].split("@")[0].lower() if text else ""
        if cmd == "/positions":
            return self.positions_view()
        return self.home()

    def on_callback(self, cq):
        data = cq.get("data") or ""
        mid = (cq.get("message") or {}).get("message_id")
        self.tg.answer(cq["id"])
        if data.startswith(("f:review:", "f:approve:")):
            chat = (cq.get("message") or {}).get("chat") or {}
            if (chat.get("type") != "private" or chat.get("id") != self.tg.chat
                    or (cq.get("from") or {}).get("id") != self.tg.chat):
                return
        try:
            self.route(data, mid)
        except Exception as ex:
            log.exception("callback %s failed", data)
            self.tg.send(f"❌ حصل خطأ: {type(ex).__name__}: {str(ex)[:150]}")

    def route(self, data: str, mid):
        p = data.split(":")
        simple = {"m:home": self.home, "m:pos": self.positions_view, "m:scan": self.scan,
                  "m:an": self.ask_symbol, "m:copy": self.copy_view, "m:set": self.settings_view,
                  "m:con": self.connect_view, "m:hist": self.history_view, "m:perf": self.performance_view,
                  "m:know": self.knowledge_view, "m:bt": self.backtest_view}
        if data == "m:scan_new":
            return self.scan(mid=mid, fresh=True)
        if data in simple:
            return simple[data](mid=mid)
        if data in ("m:pause", "m:resume"):
            self.e.set_paused(data == "m:pause")
            return self.home(mid=mid)
        if data == "x:cancel":
            self.state = None
            return self.home(mid=mid)
        if p[0] == "s" and len(p) == 3:
            return self.on_setting(p[1], p[2], mid)
        if p[0] == "f":
            return self.pump_route(p, mid)
        if p[0] == "c" and len(p) >= 3:
            if p[1] == "x" and p[2] in SUPPORTED:
                return self.choose_env(p[2], mid)
            if p[1] in ("e", "h") and len(p) == 4 and p[2] in SUPPORTED and p[3] in ("testnet", "live"):
                if p[2] == "hyperliquid":
                    return self.start_hyperliquid(p[3], mid)
                if p[1] == "e" and p[2] == "binance" and p[3] == "live":
                    return self.start_ed25519(p[2], p[3], mid)
                return self.start_keys(p[2], p[3], mid)
            if p[1] in ("d", "dy") and len(p) == 4 and p[2] in SUPPORTED and p[3] in ("testnet", "live"):
                v, env = p[2], p[3]
                if p[1] == "d":
                    return self.show(f"متأكد تفصل {SUPPORTED[v]} ال{ENV_LABEL[env]}؟ المفاتيح هتتمسح من التخزين.",
                                     keyboard([[("✅ أيوه افصل", f"c:dy:{v}:{env}")], [("🔙 رجوع", "m:con")]]), mid)
                self.e.disconnect_account(env, v)
                return self.connect_view(mid)
        if p[0] == "h" and len(p) == 3 and p[2] in ("testnet", "live"):
            if p[1] == "own":
                return self.ask_hl_key(p[2], mid)
            if p[1] == "chk":
                st = self.state
                if not st or st.get("name") != "hl" or st["env"] != p[2]:
                    return self.show("⌛ العملية دي انتهت. ابدأ من جديد من 🔗 ربط المنصة.",
                                     keyboard([[("🔗 ربط المنصة", "m:con")]]), mid)
                m = self.show("⏳ بدوّر على الموافقة على Hyperliquid…", None, mid)
                return self.finish_hyperliquid(p[2], st["agent_key"], m, keep_state=True)
        if p[0] == "p":
            if p[1] in ("c", "cy"):
                i = int(p[2])
                sym = self.pos_cache[i] if i < len(self.pos_cache) else None
                if not sym:
                    return self.positions_view(mid)
                if p[1] == "c":
                    return self.show(f"متأكد تقفل {sym} دلوقتي بسعر السوق؟",
                                     keyboard([[("✅ أيوه اقفل", f"p:cy:{i}")], [("🔙 رجوع", "m:pos")]]), mid)
                self.tg.send(self.e.close_trade(sym))
                return self.positions_view(mid)
            if p[1] == "all":
                return self.show("متأكد تقفل كل الصفقات اللي البوت فاتحها بسعر السوق؟",
                                 keyboard([[("✅ أيوه اقفل الكل", "p:ally")], [("🔙 رجوع", "m:pos")]]), mid)
            if p[1] == "ally":
                self.tg.send(self.e.close_all())
                return self.positions_view(mid)
        if p[0] == "t" and p[1] == "o":
            return self.open_pending(p[2])
        if p[0] == "w":
            if p[1] == "list":
                return self.wallets_view(mid)
            if p[1] == "ref":
                self.e.copy.last_refresh = 0
                return self.tg.send("🔄 هحدّث قائمة المحافظ في الدورة الجاية (أقل من دقيقة).")
            if p[1] == "add":
                self.state = {"name": "wallet", "expires": time.time() + 300}
                return self.show("ابعت عنوان المحفظة على Hyperliquid (بيبدأ بـ 0x)",
                                 keyboard([[("إلغاء", "x:cancel")]]), mid)
            if p[1] == "rm":
                lst = list(self.e.cfg["copy"].get("manual_wallets") or [])
                i = int(p[2])
                if i < len(lst):
                    lst.pop(i)
                    self.e.set("copy.manual_wallets", lst)
                return self.wallets_view(mid)
