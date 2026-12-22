"""Telegram screens for pump.fun copy trading (callbacks start with "f:")."""
import html
import threading
import time

import solana
import storage
from pumpfun import EXIT_LABEL, TradeError, short
from telegram_bot import keyboard

PUMP_MODE = {"paper": "🧪 ورقي (فلوس وهمية)", "live": "💰 حقيقي"}
_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹٫", "01234567890123456789.")


def parse_usd(text: str) -> float | None:
    """'100', '100$', '$ 100', '١٠٠ دولار' -> 100.0"""
    t = (text or "").translate(_DIGITS)
    for junk in ("$", "دولار", "usd", "USD", ",", "،"):
        t = t.replace(junk, "")
    try:
        v = float(t.strip())
    except ValueError:
        return None
    return v if 1 <= v <= 1_000_000 else None


def who(leader: str) -> str:
    return "🤖 اختيار البوت" if leader == "auto" else f"المحفظة {short(leader)}"


def recent_line(t, ts, ev, what) -> str:
    if ev.get("leader") == "auto":
        return f"{t(ts)} 🤖 البوت لقى {html.escape(str(ev.get('symbol') or short(ev['mint'])))} ← {html.escape(what)}"
    kind = "اشترت" if ev["type"] == "buy" else "باعت"
    return (f"{t(ts)} {short(ev['leader'])} {kind} {short(ev['mint'])} بـ {ev['sol']:.2f} SOL ← "
            f"{html.escape(what)}")


def _ago(ts) -> str:
    m = int((time.time() - ts) / 60)
    return "دلوقتي" if m < 1 else (f"من {m} دقيقة" if m < 120 else f"من {m // 60} ساعة")


class PumpUI:
    """Mixin for ui.UI: needs self.e (engine with .pump), self.tg, self.show, self.spawn, self.t, self.back."""

    pump_cache: list = []
    pump_orphans: list = []

    @property
    def pump(self):
        return self.e.pump

    def _bal_line(self) -> str:
        """Balance from memory only (the loop refreshes it), so the buttons never wait on the network."""
        pf = self.pump
        if not pf.address():
            return ""
        bal, age = pf.cached_balance()
        if age is None or age > 25:
            threading.Thread(target=pf.refresh_balance, kwargs={"every": 5}, daemon=True).start()
        if bal is None:
            return "رصيد محفظة البوت: ⏳ بجيبه… (دوس 🔄 تحديث بعد ثواني)"
        old = f" (من {int(age // 60)} دقيقة)" if age and age > 90 else ""
        return f"رصيد محفظة البوت: {bal:,.4f} SOL{old}"

    # ---------- main ----------
    def pump_home(self, mid=None, header: str = ""):
        pf, c = self.pump, self.pump.cfg
        mode = pf.mode
        addr = pf.address()
        pos = pf.positions(mode)
        lines = ["🐸 pump.fun — نسخ محافظ سولانا", f"الوضع: {PUMP_MODE[mode]}"]
        pending = storage.get("pump:pending", {}) or {}
        if pending:
            lines.append(f"⚠️ {len(pending)} عملية حقيقية قيد المطابقة. الشراء الحقيقي متوقف لحين حسمها.")
        if addr:
            lines.append(f"👛 محفظة البوت (دوس عليها تتنسخ):\n<code>{addr}</code>")
            lines.append(self._bal_line())
        else:
            lines.append("👛 لسه معملتش محفظة البوت.")
        lines.append("كل شراء محتاج موافقتك. البيع الوقائي تلقائي.")
        if mode == "paper":
            lines.append("الشراء ورقي. المراكز الحقيقية السابقة تظل تحت المتابعة.")
            lines.append(f"الرصيد الورقي: {pf.paper_balance():,.4f} SOL")
        n_manual = len([a for a in c.get("wallets") or []])
        n_auto = len(pf.discovered())
        lines += [f"محافظ متابَعة: {len(pf.leaders())} (يدوي {n_manual} + تلقائي {n_auto}) | "
                  f"آخر متابعة: {self.t(pf.last_poll)}",
                  f"صفقات مفتوحة: {len(pos)}/{c['max_positions']} | نتيجة النهارده: {pf.day_pnl():+.4f} SOL",
                  f"كل صفقة {pf.trade_size(network=False):.3f} SOL"
                  + (f" ({c['size_pct']}% من الرصيد)" if c.get("size_pct") else "")
                  + f" | بيع عند +{c['take_profit_pct']}% أو -{c['stop_loss_pct']}%"
                  + (" أو لما المحفظة تبيع" if c.get("sell_with_leader", True) else ""),
                  f"النسخ: {'✅ شغال' if c.get('enabled', True) else '⬜ متوقف'}"]
        gs = pf.goal_status(network=False)
        if gs and gs.get("mode") == mode:
            if gs["done"]:
                lines.append(f"🎯 الهدف ${gs['usd']:,.0f}: ✅ وصلت له. البوت واقف عن الشراء لحد ما تحط هدف جديد.")
            elif gs["pnl_usd"] is not None:
                lines.append(f"🎯 الهدف: ${gs['usd']:,.0f} | وصلت: {gs['pnl_usd']:+,.2f}$ ({gs['pct']:.0f}%)")
            else:
                lines.append(f"🎯 الهدف: ${gs['usd']:,.0f} | وصلت: {gs['pnl_sol']:+.4f} SOL")
        auto_on = (c.get("auto") or {}).get("enabled", False)
        lines.append(f"🤖 الفحص التلقائي: {'✅ شغال' if auto_on else '⬜ متوقف'}"
                     + (f" | آخر فحص: {self.t(pf.auto_last[0])}" if auto_on else ""))
        if not pf.leaders() and not auto_on:
            lines.append("\nℹ️ ضيف محافظ من 👛 المحافظ أو شغّل 🤖 الاختيار التلقائي عشان البوت يبدأ.")
        if mode == "live" and addr:
            bal = pf.cached_balance()[0]
            need = pf.trade_size(network=False) + c["reserve_sol"]
            if bal is not None and bal < need:
                lines.append(f"💰 ابعت SOL لمحفظة البوت عشان يبدأ (أقل حاجة {need:.3f} SOL لصفقة واحدة).")
        if mode == "live" and not self.e.live_allowed():
            lines.append("🔒 الحقيقي مقفول: BOT_LIVE_CONFIRM مش موجود في Railway Variables.")
        if pf.error:
            lines.append(f"⚠️ {html.escape(pf.error)}")
        busy = pf.rpc.public and pf.rpc.busy_at and time.time() - pf.rpc.busy_at < 600
        if busy:
            lines.append("🐢 سيرفرات سولانا العامة زحمة دلوقتي، فالبوت بيبدّل بينها والأوامر ممكن تتأخر. "
                         "دوس ⚡ سرّع البوت.")
        rows = []
        if not addr:
            rows.append([("👛 اعمل محفظة البوت", "f:new")])
        rows += [[("📈 الصفقات", "f:p"), ("👛 المحافظ", "f:w")],
                 [("⚙️ الإعدادات", "f:s"), ("🔄 تحديث", "f:home")],
                 [("🎯 هدف الربح", "f:g"), ("💸 سحب", "f:wd")],
                 [("🔎 فرص الشراء", "f:a"), ("🧾 السجل", "f:h")],
                 [("⚡ سرّع البوت (Helius مجاني)" if pf.rpc.public else "⚡ سيرفر سولانا خاص ✅", "f:rpc")],
                 [(("✅" if (c.get("auto") or {}).get("enabled", False) else "⬜") + " 🤖 فحص تلقائي",
                   "s:pump.auto.enabled:t")],
                 [(("✓ " if mode == "paper" else "") + "🧪 ورقي", "f:m:paper"),
                  (("✓ " if mode == "live" else "") + "💰 حقيقي", "f:m:live")],
                 [("⏸ وقّف النسخ" if c.get("enabled", True) else "▶️ شغّل النسخ", "s:pump.enabled:t")],
                 self.back()]
        text = (html.escape(header) + "\n\n" if header else "") + "\n".join(lines)
        self.show(text, keyboard(rows), mid, html_mode=True)

    def pump_new_wallet(self, mid):
        m = self.show("⏳ بعمل محفظة البوت…", None, mid)

        def job():
            try:
                addr, where = self.pump.create_wallet()
            except Exception as ex:
                return self.show(f"❌ مقدرتش أعمل المحفظة: {ex}", keyboard([[("🔙 رجوع", "f:home")]]), m)
            c = self.pump.cfg
            need = (c["buy_sol"] + 0.0025) * c["max_positions"] + c["reserve_sol"]
            already = where == "existing"
            self.show(("👛 محفظة البوت موجودة بالفعل:\n" if already else "✅ عملت محفظة البوت على سولانا.\n\n")
                      + f"العنوان (دوس عليه يتنسخ):\n<code>{addr}</code>\n\n"
                      "ابعت عليه SOL على شبكة Solana من Phantom أو من Binance (Withdraw ← SOL ← شبكة Solana)، "
                      "بالمبلغ اللي عايز البوت يتداول بيه بس.\n"
                      f"بالإعدادات الحالية ({c['buy_sol']} SOL × {c['max_positions']} صفقات + رسوم) "
                      f"محتاج حوالي {need:.2f} SOL على الأقل.\n\n"
                      + ("" if already else f"🔒 المفتاح الخاص متخزن مشفّر في {html.escape(where)} ومش هيظهر في أي مكان.\n")
                      + "💸 السحب بيرجع لعنوانك إنت بس، من زرار 💸 سحب.",
                      keyboard([[("💰 فعّل الحقيقي", "f:m:live")], [("🐸 pump.fun", "f:home")]]), m, html_mode=True)
        self.spawn(job)

    # ---------- positions ----------
    def pump_positions(self, mid=None):
        pf = self.pump
        m = self.show("⏳ بجيب الصفقات…", None, mid) if mid is None else mid

        def job():
            items = [(mode, mint, p) for mode in ("live", "paper") for mint, p in list(pf.positions(mode).items())]
            info = pf.token_info([mint for _, mint, _ in items]) if items else {}
            self.pump_cache = [(mode, mint) for mode, mint, _ in items]
            lines, rows = ["📈 صفقات pump.fun"], []
            for i, (mode, mint, p) in enumerate(items):
                px = (info.get(mint) or {}).get("price_sol")
                now = f"{(px / p['entry'] - 1) * 100:+.0f}%" if px else "مفيش سعر لسه"
                tag = "🧪" if mode == "paper" else "💰"
                lines.append(f"\n{i + 1}. {tag} {html.escape(p['symbol'])} | دفعت {p['cost']:.4f} SOL | دلوقتي {now}\n"
                             f"   {who(p['leaders'][0])} | {_ago(p['opened'])}\n"
                             f"   <code>{mint}</code>")
                if len(rows) < 8:
                    rows.append([(f"💰 بيع {i + 1}. {p['symbol'][:12]}", f"f:sl:{i}")])
            if not items:
                lines.append("مفيش صفقات مفتوحة.")
            else:
                rows.append([("🛑 بيع الكل", "f:sa")])
            self.pump_orphans = []
            if pf.address():
                try:
                    orph = pf.orphans()
                except Exception:
                    orph = {}
                if orph:
                    self.pump_orphans = list(orph)[:5]
                    lines.append("\n🧹 توكنز في محفظة البوت مش متسجلة كصفقة:")
                    for j, mint in enumerate(self.pump_orphans):
                        lines.append(f"• <code>{mint}</code> ({orph[mint]['ui']:,.0f})")
                        rows.append([(f"🧹 بيع {short(mint)}", f"f:so:{j}")])
            rows.append([("🔄 تحديث", "f:p"), ("🐸 pump.fun", "f:home")])
            self.show("\n".join(lines), keyboard(rows), m, html_mode=True)
        self.spawn(job)

    # ---------- wallets ----------
    def pump_wallets(self, mid=None):
        pf, c = self.pump, self.pump.cfg
        manual = list(c.get("wallets") or [])
        lines = [f"👛 المحافظ اللي البوت بيتابعها ({len(pf.leaders())})"]
        if manual:
            lines.append("\nيدوي:")
            lines += [f"{i + 1}. <code>{a}</code>" for i, a in enumerate(manual)]
        disc = pf.discovered()
        if disc:
            lines.append(f"\nتلقائي (Solana Tracker، أكتر ربح في {c['discovery']['days']} أيام):")
            for i, d in enumerate(disc[:10], 1):
                win = f" | كسب {d['win']:.0f}%" if d.get("win") is not None else ""
                lines.append(f"{i}. {short(d['wallet'])} | ربح ${d['pnl']:,.0f}{win} | {d['trades']} صفقة")
        elif pf.st_key():
            lines.append("\nتلقائي: لسه بجيب القائمة.")
        if pf.disc_error:
            lines.append(f"⚠️ {html.escape(pf.disc_error)}")
        if not manual and not disc:
            lines.append("\nمفيش محافظ لسه. ضيف عنوان محفظة سولانا بنفسك (مثلًا من GMGN أو Solscan)، "
                         "أو ضيف مفتاح Solana Tracker المجاني والبوت يختار أكتر المحافظ ربحًا لوحده.")
        if pf.recent:
            lines.append("\nآخر حركات المحافظ:")
            for ts, ev, what in list(pf.recent)[:8]:
                lines.append(recent_line(self.t, ts, ev, what))
        rows = [[(f"🗑 شيل {i + 1}. {short(a)}", f"f:wr:{i}")] for i, a in enumerate(manual[:6])]
        rows.append([("➕ ضيف محفظة", "f:wa")])
        if pf.st_key():
            rows.append([("🔄 حدّث القائمة التلقائية", "f:dr")])
        else:
            rows.append([("🔑 اختيار تلقائي (Solana Tracker)", "f:k")])
        rows.append([("🐸 pump.fun", "f:home")])
        self.show("\n".join(lines), keyboard(rows), mid, html_mode=True)

    def pump_wallet_input(self, text: str):
        self.state = None
        a = text.strip()
        if not solana.is_address(a):
            return self.tg.send("❌ ده مش عنوان محفظة سولانا صحيح.", keyboard([[("👛 المحافظ", "f:w")]]))
        if a == self.pump.address():
            return self.tg.send("❌ ده عنوان محفظة البوت نفسها.", keyboard([[("👛 المحافظ", "f:w")]]))
        lst = list(self.pump.cfg.get("wallets") or [])
        if a not in lst:
            lst.append(a)
        self.e.set("pump.wallets", lst)
        self.tg.send(f"✅ ضفت المحفظة {short(a)}. البوت هيبدأ يتابع صفقاتها الجديدة من دلوقتي.",
                     keyboard([[("👛 المحافظ", "f:w"), ("🐸 pump.fun", "f:home")]]))

    def pump_key_input(self, msg):
        self.state = None
        text = (msg.get("text") or "").strip()
        deleted = self.tg.delete(msg["chat"]["id"], msg["message_id"])
        warn = "" if deleted else "\n⚠️ مقدرتش أمسح رسالتك، امسحها بإيدك."
        if not text or " " in text or len(text) < 10:
            return self.tg.send("❌ ده مش شكل مفتاح." + warn, keyboard([[("👛 المحافظ", "f:w")]]))
        m = self.tg.send("⏳ بجرّب المفتاح مع Solana Tracker…" + warn)

        def job():
            try:
                n, where = self.pump.save_st_key(text)
            except Exception as ex:
                return self.show(f"❌ المفتاح ماشتغلش: {type(ex).__name__}: {str(ex)[:150]}",
                                 keyboard([[("🔁 جرّب تاني", "f:k"), ("👛 المحافظ", "f:w")]]), m)
            self.show(f"✅ المفتاح شغال ومتخزن مشفّر في {where}.\n"
                      f"البوت اختار {n} محفظة من أكتر المحافظ ربحًا، وهيحدّث القائمة كل "
                      f"{self.pump.cfg['discovery']['refresh_hours']} ساعة.",
                      keyboard([[("👛 المحافظ", "f:w"), ("🐸 pump.fun", "f:home")]]), m)
        self.spawn(job)

    # ---------- settings ----------
    def pump_settings(self, mid=None):
        c = self.pump.cfg
        b, tp, sl = c["buy_sol"], c["take_profit_pct"], c["stop_loss_pct"]
        pct = c.get("size_pct") or 0
        mx, ml, ag = c["max_positions"], c["min_leader_buy_sol"], c.get("min_wallets_agree", 1)

        def mk(cur, val, label):
            return ("✓ " if cur == val else "") + label
        size_line = (f"مبلغ الصفقة: {pct}% من رصيد البوت (دلوقتي ≈ {self.pump.trade_size(network=False):.3f} SOL)، "
                     "بيكبر لما يكسب ويصغر لما يخسر" if pct else f"مبلغ الصفقة: ثابت {b} SOL")
        lines = ["⚙️ إعدادات pump.fun", size_line, f"أقصى صفقات مع بعض: {mx}",
                 f"البيع: +{tp}% ربح | -{sl}% خسارة | بعد {c['max_hold_min']} دقيقة"
                 f" | مع المحفظة {'✅' if c.get('sell_with_leader', True) else '⬜'}",
                 f"تجاهل شراء المحفظة لو أقل من {ml} SOL (عشان الطُعم)",
                 f"اشتري لما {ag} محفظة أو أكتر يشتروا نفس العملة",
                 f"ميزانية المخاطر اليومية شاملة المراكز المفتوحة {min(c['daily_cap_sol'], c['daily_loss_trades']*self.pump.trade_size(network=False)):.4f} SOL",
                 f"بيع نصف الكمية عند +{c['partial_at_pct']}% ووقف متحرك {c['trail_pct']}% من القمة بعد +{c['trail_start_pct']}%",
                 "الوقف يعتمد على توفر السعر والتنفيذ وقد تتجاوزه الخسارة.",
                 f"Slippage {c['slippage_pct']}% | رسوم أولوية {c['priority_fee_sol']} SOL"]
        rows = [
            [(mk(pct, 3, "📈 3%"), "s:pump.size_pct:3"), (mk(pct, 15, "15%"), "s:pump.size_pct:15"),
             (mk(pct, 20, "20%"), "s:pump.size_pct:20"), (mk(pct, 30, "30% من الرصيد"), "s:pump.size_pct:30")],
            [(mk(b if not pct else None, 0.02, "💰 ثابت 0.02"), "f:fixed:0.02"),
             (mk(b if not pct else None, 0.01, "0.01"), "f:fixed:0.01"),
             (mk(b if not pct else None, 0.03, "0.03 SOL"), "f:fixed:0.03")],
            [(mk(tp, 50, "🎯 +50%"), "s:pump.take_profit_pct:50"), (mk(tp, 100, "+100%"), "s:pump.take_profit_pct:100"),
             (mk(tp, 200, "+200%"), "s:pump.take_profit_pct:200")],
            [(mk(sl, 25, "🛑 -25%"), "s:pump.stop_loss_pct:25"), (mk(sl, 40, "-40%"), "s:pump.stop_loss_pct:40"),
             (mk(sl, 15, "-15%"), "s:pump.stop_loss_pct:15")],
            [(mk(mx, 2, "🔢 2 صفقات"), "s:pump.max_positions:2"), (mk(mx, 3, "3"), "s:pump.max_positions:3"),
             (mk(mx, 1, "1"), "s:pump.max_positions:1")],
            [(mk(ml, 0.2, "🐋 0.2"), "s:pump.min_leader_buy_sol:0.2"), (mk(ml, 0.5, "0.5"), "s:pump.min_leader_buy_sol:0.5"),
             (mk(ml, 1.0, "1 SOL"), "s:pump.min_leader_buy_sol:1.0")],
            [(mk(ag, 1, "👥 محفظة 1"), "s:pump.min_wallets_agree:1"), (mk(ag, 2, "2"), "s:pump.min_wallets_agree:2"),
             (mk(ag, 3, "3"), "s:pump.min_wallets_agree:3")],
            [(mk(c["daily_loss_trades"], 2, "🛑 وقف يومي: 2"), "s:pump.daily_loss_trades:2"),
             (mk(c["daily_loss_trades"], 4, "4"), "s:pump.daily_loss_trades:4"),
             (mk(c["daily_loss_trades"], 6, "6 صفقات"), "s:pump.daily_loss_trades:6")],
            [(f"🚪 بيع مع المحفظة {'✅' if c.get('sell_with_leader', True) else '⬜'}", "s:pump.sell_with_leader:t")],
            [("🐸 pump.fun", "f:home")],
        ]
        self.show("\n".join(lines), keyboard(rows), mid)

    # ---------- mode ----------
    def pump_mode(self, mode: str, mid, confirmed=False):
        pf = self.pump
        if mode not in PUMP_MODE:
            return
        if mode == "live":
            if not storage.DB:
                return self.show("يلزم ربط قاعدة البيانات أولاً", keyboard([[("رجوع", "f:home")]]), mid)
            if not pf.address():
                return self.show("❌ اعمل محفظة البوت الأول وابعت عليها SOL.",
                                 keyboard([[("👛 اعمل محفظة البوت", "f:new")], [("🔙 رجوع", "f:home")]]), mid)
            if not self.e.live_allowed():
                return self.show("🔒 الحقيقي مقفول للأمان.\n"
                                 "عشان تفتحه، ضيف المتغير ده بنفسك في Railway ← Tidefleet ← Variables:\n"
                                 "BOT_LIVE_CONFIRM = I_UNDERSTAND_THE_RISK\n"
                                 "وبعد ما Railway يعيد التشغيل (حوالي دقيقتين) ارجع هنا ودوس 💰 حقيقي.",
                                 keyboard([[("🔙 رجوع", "f:home")]]), mid)
            if not confirmed:
                c = pf.cfg
                bal = self._bal_line() or ""
                return self.show(f"⚠️ هتشغّل نسخ pump.fun بفلوس حقيقية.\n{bal}\n"
                                 f"كل شراء محتاج موافقتك والبيع الوقائي تلقائي. حجم الشراء المتوقع {pf.trade_size(network=False):.3f} SOL في الصفقة، "
                                 f"لحد {c['max_positions']} صفقات مع بعض، والخسارة واردة جدًا.\nمتأكد؟",
                                 keyboard([[("✅ أيوه، شغّل الحقيقي", "f:confirm2:live")], [("🔙 لأ، رجوع", "f:home")]]), mid)
        with pf.lock:
            pf.offers.clear()
            pf.confirmations.clear()
            self.e.set("pump.mode", "live_v2" if mode=="live" else mode)
        self.pump_home(mid, header="✅ نسخ pump.fun بقى بفلوس حقيقية." if mode == "live" else "")

    # ---------- the bot's own picks ----------
    def pump_scan_view(self, mid=None):
        pf, a = self.pump, self.pump.cfg.get("auto") or {}
        when, rows_ = pf.auto_last
        lines = ["🔎 فرص الشراء للعملات (🤖 الاختيار التلقائي)",
                 f"الحالة: {'✅ شغال' if a.get('enabled') else '⬜ متوقف'} | آخر فحص: {self.t(when)}",
                 "الفحص بيرتّب العملات حسب النشاط. راجع عنوان العملة والمبلغ قبل تأكيد الشراء.",
                 f"• عمرها من {a.get('min_age_min')} دقيقة لـ {a.get('max_age_hours')} ساعة، "
                 f"وسيولتها ${a.get('min_liquidity_usd', 0):,.0f} أو أكتر",
                 f"• قيمتها السوقية بين ${a.get('min_mcap_usd', 0):,.0f} و ${a.get('max_mcap_usd', 0):,.0f}",
                 f"• تداول ${a.get('min_volume_h1_usd', 0):,.0f} أو أكتر في الساعة، وطالعة بين "
                 f"{a.get('min_change_h1_pct')}% و {a.get('max_change_h1_pct')}% في الساعة، وطالعة آخر 5 دقايق",
                 f"• الشرا أكتر من البيع بـ {a.get('min_buy_sell_ratio_m5')}x آخر 5 دقايق",
                 "⚠️ ده مش ضمان: عملات كتير بتعدّي الشروط دي وبعدين تقع.", ""]
        pnl = pf.day_pnl()
        if pnl <= -pf.cfg["daily_cap_sol"]:
            lines.insert(1, f"⛔ الشراء متوقف بسبب حد الخسارة اليومي. النتيجة {pnl:+.6f} SOL.")
        if not rows_:
            lines.append("لم تصل أسعار صالحة. جرّب فحص جديد." if when else "لسه مفيش فحص.")
        for m, t, why in rows_[:8]:
            k = t.get("k") or {}
            lines.append(f"• {html.escape(str(t.get('symbol')))}: {k.get('ch_h1', 0):+.0f}%/ساعة | "
                         f"${k.get('vol_h1', 0):,.0f} تداول | ${k.get('mcap', 0):,.0f} ← "
                         f"{html.escape(why or '✅ عدّت الشروط')}")
        buttons = []
        for key, ev in pf.opportunities():
            name = str(ev.get('symbol') or short(ev['mint']))[:20]
            buttons.append([(f"مراجعة {name} · {short(ev['mint'])}", "f:review:"+key)])
        if not buttons:
            lines.append("لا توجد فرصة متاحة للموافقة حاليًا.")
        kb = keyboard(buttons + [[("🔄 افحص دلوقتي", "f:an")], [("🐸 pump.fun", "f:home")]])
        self.show("\n".join(lines), kb, mid, html_mode=True)

    # ---------- faster Solana server ----------
    def pump_rpc_view(self, mid=None):
        pf = self.pump
        self.state = {"name": "pump_rpc", "expires": time.time() + 900}
        now = ("✅ البوت شغال دلوقتي على سيرفر خاص بيك." if not pf.rpc.public else
               "البوت شغال دلوقتي على سيرفرات سولانا العامة المجانية، ودي بيستخدمها ناس كتير فبتزحم وترفض طلبات.")
        self.show("⚡ سيرفر سولانا خاص (أسرع وأثبت)\n" + now + "\n\n"
                  "1. ادخل helius.dev واعمل حساب مجاني (Free).\n"
                  "2. من الـ Dashboard انسخ الـ API Key (أو رابط الـ RPC كامل).\n"
                  "3. ابعتهولي هنا، وهمسح رسالتك وأخزنه مشفّر.\n\n"
                  "الخطة المجانية فيها 10 طلبات في الثانية، وده كفاية للبوت.",
                  keyboard([[("إلغاء", "x:cancel")]]), mid)

    def pump_rpc_input(self, msg):
        self.state = None
        text = (msg.get("text") or "").strip()
        deleted = self.tg.delete(msg["chat"]["id"], msg["message_id"])
        warn = "" if deleted else "\n⚠️ مقدرتش أمسح رسالتك، امسحها بإيدك."
        m = self.tg.send("⏳ بجرّب السيرفر…" + warn)

        def job():
            try:
                slot, where = self.pump.save_rpc(text)
            except Exception as ex:
                return self.show(f"❌ مشتغلش: {str(ex)[:150]}", keyboard([[("🔁 جرّب تاني", "f:rpc"),
                                                                           ("🐸 pump.fun", "f:home")]]), m)
            self.show(f"✅ البوت بقى على السيرفر الخاص بيك (slot {slot}). متخزن مشفّر في {where}.",
                      keyboard([[("🐸 pump.fun", "f:home")]]), m)
        self.spawn(job)

    # ---------- profit goal ----------
    def pump_goal_view(self, mid=None, header: str = ""):
        pf, c = self.pump, self.pump.cfg
        gs = pf.goal_status(network=False)
        px = pf._solusd[1] if pf._solusd else None
        lines = ([header, ""] if header else []) + [
            "🎯 هدف الربح",
            "البوت مش بيقدر يختار عملات هتجيب مبلغ معيّن، ومحدش يقدر يتوقع عملات الميم. "
            "الهدف بيحدد للبوت إمتى يقف: لما الربح من الصفقات المقفولة يوصل للرقم ده، "
            "بيبطّل يشتري وبيبيع الصفقات المفتوحة، وبعدها إنت تسحب.", ""]
        size = pf.trade_size(network=False)
        win = size * (c['partial_at_pct'] + c['take_profit_pct']) / 200
        loss = size * c["stop_loss_pct"] / 100
        if px:
            lines += [f"سعر SOL دلوقتي: ${px:,.2f}",
                      f"بالإعدادات الحالية ({size:.3f} SOL في الصفقة"
                      + (f"، {c['size_pct']}% من الرصيد وبتكبر مع المكسب" if c.get("size_pct") else "") + "):",
                      f"• لو بعت نص الكمية عند الهدف الأول والباقي عند +{c['take_profit_pct']}% بتجيب حوالي {win:.3f} SOL ≈ ${win * px:,.2f}",
                      f"• الخسرانة عند -{c['stop_loss_pct']}% بتاكل حوالي {loss:.3f} SOL ≈ ${loss * px:,.2f}",
                      "تقديرات قبل الرسوم والانزلاق، وقد تزيد الخسارة", ""]
        if gs and gs.get("mode") == pf.mode:
            if gs["done"]:
                lines.append(f"✅ وصلت للهدف ${gs['usd']:,.0f}. البوت واقف عن الشراء. حط هدف جديد عشان يكمّل.")
            else:
                got = f"{gs['pnl_usd']:+,.2f}$ ({gs['pct']:.0f}%)" if gs["pnl_usd"] is not None else \
                    f"{gs['pnl_sol']:+.4f} SOL"
                lines.append(f"الهدف الحالي: ${gs['usd']:,.0f} | وصلت: {got}")
                if px and win > 0:
                    left = max(0.0, gs["usd"] - (gs["pnl_usd"] or 0))
                    n = int(-(-left // (win * px)))
                    lines.append(f"الباقي محتاج حوالي {n} صفقة كسبانة صافية (يعني زيادة عن عدد الخسرانة).")
        else:
            lines.append("مفيش هدف دلوقتي: البوت بيفضل شغال لحد ما توقفه.")
        rows = [[("$10", "f:gs:10"), ("$25", "f:gs:25"), ("$50", "f:gs:50"), ("$100", "f:gs:100")],
                [("✏️ رقم تاني", "f:gc")]]
        if gs:
            rows.append([("🗑 من غير هدف", "f:gx")])
        rows.append([("🐸 pump.fun", "f:home")])
        self.show("\n".join(lines), keyboard(rows), mid)

    def pump_goal_input(self, text: str):
        self.state = None
        v = parse_usd(text)
        if v is None:
            return self.tg.send("❌ اكتب رقم بالدولار، مثلًا 100", keyboard([[("🎯 هدف الربح", "f:g")]]))
        self.pump.set_goal(v)
        self.pump_goal_view(header=f"✅ الهدف بقى ${v:,.0f}.")

    # ---------- withdraw ----------
    def pump_withdraw(self, mid=None):
        pf = self.pump
        if not pf.address():
            return self.show("مفيش محفظة بوت لسه.", keyboard([[("🐸 pump.fun", "f:home")]]), mid)
        to = storage.get("pump:withdraw_to")
        if not to:
            self.state = {"name": "pump_wd", "expires": time.time() + 600}
            return self.show("💸 ابعت عنوان محفظتك على سولانا اللي الفلوس هترجعلها "
                             "(Phantom، أو عنوان إيداع SOL من Binance على شبكة Solana).\n"
                             "السحب هيروح للعنوان ده بس.",
                             keyboard([[("إلغاء", "x:cancel")]]), mid)
        note = ""
        if pf.positions("live"):
            note = f"\nعندك صفقات حقيقية مفتوحة، فهسيب {pf.cfg['reserve_sol']} SOL للرسوم. بيعها الأول لو عايز تسحب كله."
        self.show(f"💸 سحب من محفظة البوت\n{self._bal_line()}\n"
                  f"هيتبعت كل الرصيد (ناقص رسوم الشبكة) لـ:\n<code>{to}</code>{html.escape(note)}",
                  keyboard([[("✅ اسحب دلوقتي", "f:wdy")], [("✏️ غيّر العنوان", "f:wdc")],
                            [("🐸 pump.fun", "f:home")]]), mid, html_mode=True)

    def pump_wd_input(self, text: str):
        self.state = None
        a = text.strip()
        if not solana.is_address(a):
            return self.tg.send("❌ ده مش عنوان سولانا صحيح.", keyboard([[("💸 سحب", "f:wd")]]))
        if a == self.pump.address():
            return self.tg.send("❌ ده عنوان محفظة البوت نفسها.", keyboard([[("💸 سحب", "f:wd")]]))
        storage.put("pump:withdraw_to", a)
        self.pump_withdraw()

    def pump_history(self, mid=None):
        rows = [r for r in storage.recent_trades(60) if str(r.get("mode", "")).startswith("pump_")][:15]
        if not rows:
            text = "مفيش عمليات pump.fun لسه."
        else:
            lines = ["🧾 آخر عمليات pump.fun:"]
            for r in rows:
                tag = "🧪" if r["mode"] == "pump_paper" else "💰"
                if r["event"] == "OPEN":
                    lines.append(f"{tag} 🟢 شراء {r['symbol']} | {r.get('sol', 0):.4f} SOL")
                else:
                    pnl = f" | {r['pnl_sol']:+.4f} SOL ({r.get('pct', 0):+.0f}%)" if r.get("pnl_sol") is not None else ""
                    lines.append(f"{tag} 🔴 بيع {r['symbol']} {EXIT_LABEL.get(r['event'], r['event'])}{pnl}")
            text = "\n".join(lines)
        self.show(text, keyboard([[("🔄 تحديث", "f:h"), ("🐸 pump.fun", "f:home")]]), mid)

    # ---------- routing ----------
    def pump_route(self, p: list, mid):
        pf = self.pump
        a = p[1] if len(p) > 1 else "home"
        if a == "home":
            return self.pump_home(mid)
        if a == "new":
            return self.pump_new_wallet(mid)
        if a == "p":
            return self.pump_positions(mid)
        if a == "w":
            return self.pump_wallets(mid)
        if a == "s":
            return self.pump_settings(mid)
        if a == "h":
            return self.pump_history(mid)
        if a in ("m", "confirm2") and len(p) == 3:
            return self.pump_mode(p[2], mid, confirmed=a == "confirm2")
        if a == "a":
            return self.pump_scan_view(mid)
        if a == "rpc":
            return self.pump_rpc_view(mid)
        if a == "fixed" and len(p) == 3:
            try:
                v = float(p[2])
            except ValueError:
                return self.pump_settings(mid)
            self.e.set("pump.buy_sol", v)
            self.e.set("pump.size_pct", 0)
            return self.pump_settings(mid)
        if a == "cancel" and len(p) == 3:
            with pf.lock:
                pf.confirmations.pop(p[2], None)
            return self.pump_scan_view(mid)
        if a in ("review","approve") and len(p) == 3:
            back = [[("🔎 فرص الشراء", "f:a")]]
            if a == "approve":
                self.show("براجع السعر وحدود المخاطر…", None, mid)
                return self.spawn(lambda: self.show(pf.approve(p[2]), keyboard(back), mid))
            result = pf.review(p[2])
            if isinstance(result, str):
                return self.show(result, keyboard(back), mid)
            token, ev, size = result
            c = pf.cfg
            live = ev['checked_mode'] == 'live'
            label = 'حقيقي' if live else 'ورقي'
            cap = size*(1+c['slippage_pct']/100)+c['priority_fee_sol']+.006
            lines = [f"شراء {label} لمرة واحدة", str(ev.get('symbol') or '')[:30], ev['mint'],
                     f"قيمة الطلب {size:.6f} SOL",
                     f"آخر سعر {ev['price_sol']:.9g} SOL لكل توكن"]
            if live:
                lines += [f"حد تكلفة المحاكاة {cap:.7f} SOL شامل احتياطي الرسوم والحساب",
                          f"الانزلاق المسموح {c['slippage_pct']}% وقد يتغير السعر قبل التنفيذ."]
            lines += ["الموافقة صالحة حتى 30 ثانية. البيع الوقائي تلقائي.",
                      "ممكن تخسر كامل المبلغ."]
            return self.show("\n".join(lines), keyboard([[(f"تأكيد شراء {label} {size:g} SOL", "f:approve:"+token)], [("إلغاء", "f:cancel:"+token)]]), mid)
        if a == "an":
            m = self.show("⏳ بفحص العملات…", None, mid)

            def job():
                if not pf.auto_scan(force=True):
                    return self.show("فحص جارٍ بالفعل. حدّث النتيجة بعد لحظات.", keyboard([[("تحديث", "f:a")]]), m)
                self.pump_scan_view(m)
            return self.spawn(job)
        if a == "g":
            return self.pump_goal_view(mid)
        if a == "gs" and len(p) == 3:
            v = parse_usd(p[2])
            if v:
                pf.set_goal(v)
                return self.pump_goal_view(mid, header=f"✅ الهدف بقى ${v:,.0f}.")
            return self.pump_goal_view(mid)
        if a == "gc":
            self.state = {"name": "pump_goal", "expires": time.time() + 300}
            return self.show("اكتب هدف الربح بالدولار (مثلًا 100):", keyboard([[("إلغاء", "x:cancel")]]), mid)
        if a == "gx":
            pf.set_goal(None)
            return self.pump_goal_view(mid, header="تمام، شلت الهدف.")
        if a == "wa":
            self.state = {"name": "pump_wallet", "expires": time.time() + 300}
            return self.show("ابعت عنوان محفظة سولانا اللي عايز البوت ينسخ صفقاتها.",
                             keyboard([[("إلغاء", "x:cancel")]]), mid)
        if a == "wr" and len(p) == 3:
            lst = list(pf.cfg.get("wallets") or [])
            i = int(p[2])
            if i < len(lst):
                lst.pop(i)
                self.e.set("pump.wallets", lst)
            return self.pump_wallets(mid)
        if a == "k":
            self.state = {"name": "pump_key", "expires": time.time() + 600}
            return self.show("🔑 الاختيار التلقائي للمحافظ\n"
                             "1. اعمل حساب مجاني على solanatracker.io\n"
                             "2. من لوحة التحكم انسخ مفتاح الـ Data API\n"
                             "3. ابعتهولي هنا، وهمسح رسالتك فورًا.\n\n"
                             "البوت هيختار أكتر المحافظ ربحًا (مع استبعاد البوتات واللي ربحهم من عملة واحدة محظوظة).",
                             keyboard([[("إلغاء", "x:cancel")]]), mid)
        if a == "dr":
            m = self.show("⏳ بحدّث القائمة…", None, mid)

            def job():
                pf.discover_if_due(force=True)
                self.pump_wallets(m)
            return self.spawn(job)
        if a == "sl" and len(p) == 3:
            i = int(p[2])
            if i >= len(self.pump_cache):
                return self.pump_positions(mid)
            mode, mint = self.pump_cache[i]
            m = self.show("⏳ ببيع…", None, mid)
            return self.spawn(lambda: (self.tg.send(pf.sell(mint, "MANUAL", mode=mode)), self.pump_positions(m)))
        if a == "sa":
            return self.show("متأكد تبيع كل صفقات pump.fun دلوقتي؟",
                             keyboard([[("✅ أيوه بيع الكل", "f:say")], [("🔙 رجوع", "f:p")]]), mid)
        if a == "say":
            m = self.show("⏳ ببيع الكل…", None, mid)
            return self.spawn(lambda: (self.tg.send(pf.sell_all()), self.pump_positions(m)))
        if a == "so" and len(p) == 3:
            i = int(p[2])
            if i >= len(self.pump_orphans):
                return self.pump_positions(mid)
            mint = self.pump_orphans[i]
            m = self.show("⏳ ببيع…", None, mid)
            return self.spawn(lambda: (self.tg.send(pf.sell_orphan(mint)), self.pump_positions(m)))
        if a == "wd":
            return self.pump_withdraw(mid)
        if a == "wdc":
            storage.delete("pump:withdraw_to")
            return self.pump_withdraw(mid)
        if a == "wdy":
            to = storage.get("pump:withdraw_to")
            if not to:
                return self.pump_withdraw(mid)
            m = self.show("⏳ بسحب…", None, mid)

            def job():
                try:
                    sig, amount = pf.withdraw(to)
                except (TradeError, Exception) as ex:
                    return self.show(f"❌ السحب فشل: {ex}", keyboard([[("💸 سحب", "f:wd")]]), m)
                self.show(f"✅ اتبعت {amount:.4f} SOL لـ {short(to)}\nsolscan.io/tx/{sig}",
                          keyboard([[("🐸 pump.fun", "f:home")]]), m)
            return self.spawn(job)
        return self.pump_home(mid)
