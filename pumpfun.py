"""pump.fun copy trading from a bot-owned Solana wallet.

- The bot makes its own Solana wallet. Its private key is stored encrypted
  (Supabase Vault) and is never shown. You send it only the SOL you want it to
  trade, and withdrawals go only to the address you choose.
- Every poll the bot reads the newest transactions of the wallets you follow
  (Solana RPC) and finds token buys and sells paid in SOL.
- A big enough buy of a pump.fun token by a followed wallet -> the bot buys a
  fixed SOL amount through PumpPortal's Local API (the bot signs the trade itself).
- Exit: the followed wallet sells, take profit, stop loss, or max holding time.
- Every transaction is simulated before it is sent. A buy that would take more
  SOL than the trade size allows is refused, which protects the wallet from a
  wrong transaction coming back from the API.
"""
import logging
import secrets
from collections import Counter
import pump_risk as risk
import threading
import time
from collections import deque
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests

import secrets_store
import solana
import storage

log = logging.getLogger("pump")
PORTAL = "https://pumpportal.fun/api/trade-local"
DEX = "https://api.dexscreener.com/tokens/v1/solana/"
DEX_BOOSTS = "https://api.dexscreener.com/token-boosts/top/v1"
DEX_BOOSTS_LATEST = "https://api.dexscreener.com/token-boosts/latest/v1"
DEX_PROFILES = "https://api.dexscreener.com/token-profiles/latest/v1"
ST_LEADERBOARD = "https://data.solanatracker.io/v2/pnl/leaderboard/top"
VENUE, ST_VENUE, RPC_VENUE = "pumpfun", "solanatracker", "solrpc"
L = solana.LAMPORTS
EXIT_LABEL = {"PARTIAL": "جني نصف الكمية", "TRAIL": "وقف متحرك", "TP": "🎯 هدف", "SL": "🛑 وقف", "LEADER": "🐋 المحفظة باعت", "TIME": "⏰ خلص الوقت",
              "MANUAL": "✋ يدوي", "GONE": "❔ التوكن مش في المحفظة", "GOAL": "🏁 وصلت لهدف الربح"}


class TradeError(Exception):
    pass


def short(a: str | None) -> str:
    return f"{a[:4]}…{a[-4:]}" if a and len(a) > 10 else (a or "-")


def sol(x) -> str:
    return f"{x:,.4f}" if x is not None else "-"


class PumpTrader:
    def __init__(self, engine, rpc=None, http=None):
        self.e = engine
        self.rpc = rpc or solana.RPC()
        self.http = http or requests.Session()
        self.lock = threading.RLock()
        self.last_poll = None
        self.error = None
        self.disc_error = None
        self.recent = deque(maxlen=12)            # latest followed-wallet trades and what the bot did
        self._addr = None
        self._addr_checked = 0.0
        self._seed = None
        self._seen = None
        self._pos = {}
        self._buys = {}                           # mint -> {leader: time} for the "wallets agree" rule
        self._warned = {}
        self._px = {}                             # mint -> last price in SOL
        self._px_at = 0.0
        self._disc = None
        self._paper = None                        # in-memory copies (this process is the only writer)
        self._day = {}
        self._bal = (0.0, None)
        self._goal = None
        self._solusd = None
        self._auto_at = 0.0
        self._risk_failed = set()
        self.scan_lock = threading.Lock()
        self.offers = {}
        self.confirmations = {}
        self._bal_at_try = 0.0
        self._cleanup_at = time.time()
        self.auto_last = (0.0, [])                # last scan: [(mint, info, reason or None)]

    # ---------------- settings ----------------
    @property
    def cfg(self) -> dict:
        return self.e.cfg["pump"]

    @property
    def mode(self) -> str:
        return "live" if self.cfg.get("mode") == "live_v2" else "paper"

    def _warn(self, key: str, text: str, every: float = 1800):
        if time.time() - self._warned.get(key, 0) > every:
            self._warned[key] = time.time()
            self.e.notify(text)

    # ---------------- bot wallet ----------------
    def address(self) -> str | None:
        if self._addr:
            return self._addr
        if time.time() - self._addr_checked < 60:
            return None
        self._addr_checked = time.time()
        addr = storage.get("pump:address")
        if not addr:                                 # recover the public address from the stored key
            acct = secrets_store.load_account("live", VENUE)
            if acct:
                addr = solana.address(solana.import_secret(acct["secret"]))
                storage.put("pump:address", addr)
        self._addr = addr
        return addr

    def _key(self) -> bytes:
        if self._seed is None:
            acct = secrets_store.load_account("live", VENUE)
            if not acct:
                raise TradeError("مش لاقي مفتاح محفظة البوت في التخزين")
            seed = solana.import_secret(acct["secret"])
            if self.address() and solana.address(seed) != self.address():
                raise TradeError("المفتاح المتخزن مش بتاع عنوان محفظة البوت")
            self._seed = seed
        return self._seed

    def create_wallet(self) -> tuple[str, str]:
        """Make the bot wallet once. Never replaces an existing key (that would lose its funds)."""
        with self.lock:
            self._addr_checked = 0
            if self.address():
                return self._addr, "existing"
            if secrets_store.exists("live", VENUE):
                raise TradeError("فيه مفتاح محفظة متخزن قبل كده ومش قادر أقراه، فمش هعمل واحدة جديدة فوقه.")
            seed = solana.new_seed()
            addr = solana.address(seed)
            where = secrets_store.save_account("live", {"exchange": VENUE, "secret": solana.export_secret(seed),
                                                        "address": addr})
            back = secrets_store.load_account("live", VENUE)
            if not back or solana.import_secret(back["secret"]) != seed:
                raise TradeError("مقدرتش أتأكد إن المفتاح اتخزن صح، فماعملتش المحفظة.")
            storage.put("pump:address", addr)
            self._addr, self._seed = addr, seed
            log.info("pump: bot wallet created (%s)", where)
            return addr, where

    def wallet_balance(self, max_age: float = 5) -> float | None:
        addr = self.address()
        if not addr:
            return None
        at, val = self._bal
        if val is not None and time.time() - at <= max_age:
            return val
        try:
            fresh = self.rpc.balance(addr) / L
        except solana.RpcError:
            if val is not None:
                return val                       # last known value while the server is busy
            raise
        self._bal = (time.time(), fresh)
        return fresh

    def cached_balance(self) -> tuple[float | None, float | None]:
        """(balance, age in seconds) without any network call."""
        at, val = self._bal
        return val, (time.time() - at if val is not None else None)

    def refresh_balance(self, every: float = 30):
        if not self.address() or time.time() - self._bal_at_try < every:
            return
        self._bal_at_try = time.time()
        try:
            self.wallet_balance(max_age=0)
        except Exception as e:
            log.info("balance refresh: %s", e)

    def paper_balance(self) -> float:
        if self._paper is None:
            self._paper = float(storage.get("pump:paper_balance", self.cfg.get("paper_balance", 1.0)))
        return self._paper

    def _set_paper(self, value: float):
        self._paper = value
        storage.put("pump:paper_balance", value)

    def equity(self, mode: str | None = None, network: bool = True) -> float | None:
        """Bot balance in SOL: free SOL plus what is in open trades (at cost)."""
        mode = mode or self.mode
        in_trades = sum(p["cost"] for p in self.positions(mode).values())
        if mode == "paper":
            return self.paper_balance() + in_trades
        if not network:
            bal = self.cached_balance()[0]
        else:
            try:
                bal = self.wallet_balance(max_age=30)
            except Exception:
                return None
        return None if bal is None else bal + in_trades

    def trade_size(self, mode: str | None = None, network: bool = True) -> float:
        """SOL per trade: a share of the bot's balance (grows after wins, shrinks after losses),
        or the fixed buy_sol when size_pct is 0."""
        cfg = self.cfg
        pct = cfg.get("size_pct") or 0
        if pct <= 0:
            return cfg["buy_sol"]
        eq = self.equity(mode, network=network)
        if not eq:
            return cfg["buy_sol"]
        size = eq * pct / 100
        return round(min(max(size, cfg.get("min_buy_sol", 0.01)), cfg.get("max_buy_sol", 0.5)), 4)

    # ---------------- state ----------------
    def positions(self, mode: str | None = None) -> dict:
        mode = mode or self.mode
        with self.lock:
            if mode not in self._pos:
                self._pos[mode] = storage.get(f"pump:pos:{mode}", {}) or {}
            return self._pos[mode]

    def _save_positions(self, mode: str):
        storage.put(f"pump:pos:{mode}", self._pos.get(mode, {}))

    def _seen_map(self) -> dict:
        if self._seen is None:
            self._seen = storage.get("pump:seen", {}) or {}
        return self._seen

    def _day_start(self) -> float:
        """Midnight of today in the owner's time zone (display_tz), as a Unix time."""
        try:
            tz = ZoneInfo(self.e.cfg.get("display_tz") or "UTC")
        except Exception:
            tz = timezone.utc
        return datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    def day_pnl(self, mode: str | None = None) -> float:
        """Today's closed result in SOL (owner's day), from the trade journal. Cached a minute."""
        mode = mode or self.mode
        hit = self._day.get(mode)
        if hit and time.time() - hit[0] < 60 and hit[0] >= self._day_start():
            return hit[1]
        start, total = self._day_start(), 0.0
        try:
            rows = storage.closed_trades(300, f"pump_{mode}")
        except Exception:
            self._risk_failed.add(mode)
            return hit[1] if hit else 0.0
        for t in rows:
            ts = t.get("ts")
            if ts is None and t.get("at"):
                try:
                    ts = datetime.fromisoformat(str(t["at"])).timestamp()
                except ValueError:
                    ts = None
            if ts is not None and ts >= start and t.get("pnl_sol") is not None:
                total += float(t["pnl_sol"])
        self._risk_failed.discard(mode)
        self._day[mode] = (time.time(), total)
        return total

    def _add_day_pnl(self, mode: str, pnl: float):
        self._day.pop(mode, None)                     # the journal has it; re-read next time

    def leaders(self) -> list[str]:
        out, me = [], self._addr
        manual = [a for a in (self.cfg.get("wallets") or []) if solana.is_address(a)]
        for a in manual + [d["wallet"] for d in self.discovered()]:
            if a not in out and a != me:
                out.append(a)
        return out[: self.cfg.get("max_wallets", 20)]

    # ---------------- market data ----------------
    def token_info(self, mints: list[str]) -> dict:
        """{mint: {price_sol, symbol, liq, mcap}} from DexScreener (pairs quoted in SOL)."""
        out = {}
        for i in range(0, len(mints), 30):
            chunk = mints[i:i + 30]
            try:
                r = self.http.get(DEX + ",".join(chunk), timeout=(2, 3))
                if r.status_code != 200:
                    continue
                data = r.json()
            except Exception as e:
                log.info("dexscreener: %s", type(e).__name__)
                continue
            pairs = data if isinstance(data, list) else (data or {}).get("pairs") or []
            for p in pairs:
                base = (p.get("baseToken") or {}).get("address")
                if base not in chunk or (p.get("quoteToken") or {}).get("address") != solana.WSOL:
                    continue
                try:
                    price = float(p.get("priceNative") or 0)
                except ValueError:
                    continue
                liq = float((p.get("liquidity") or {}).get("usd") or 0)
                if not risk.valid(price) or (base in out and out[base]["liq"] >= liq):
                    continue
                out[base] = {"price_sol": price, "symbol": (p.get("baseToken") or {}).get("symbol") or short(base),
                             "liq": liq, "mcap": p.get("marketCap") or p.get("fdv"), "pair": p}
        return out

    def sol_usd(self) -> float | None:
        """SOL price in dollars (most liquid SOL/USDC or SOL/USDT pair on DexScreener), cached 2 minutes."""
        if self._solusd and time.time() - self._solusd[0] < 120:
            return self._solusd[1]
        try:
            r = self.http.get(DEX + solana.WSOL, timeout=15)
            pairs = r.json() if r.status_code == 200 else []
            best = None
            for p in pairs if isinstance(pairs, list) else []:
                if (p.get("baseToken") or {}).get("address") != solana.WSOL:
                    continue
                if (p.get("quoteToken") or {}).get("symbol") not in ("USDC", "USDT"):
                    continue
                liq = float((p.get("liquidity") or {}).get("usd") or 0)
                px = float(p.get("priceUsd") or 0)
                if px > 0 and (best is None or liq > best[0]):
                    best = (liq, px)
            if best:
                self._solusd = (time.time(), best[1])
        except Exception as e:
            log.info("sol price: %s", type(e).__name__)
        return self._solusd[1] if self._solusd else None

    # ---------------- profit goal ----------------
    def goal(self) -> dict | None:
        if self._goal is None:
            self._goal = storage.get("pump:goal") or {}
        return self._goal or None

    def set_goal(self, usd: float | None):
        if usd is None:
            self._goal = {}
            storage.delete("pump:goal")
            return
        self._goal = {"usd": float(usd), "since": time.time(), "pnl_sol": 0.0, "mode": self.mode, "done": False}
        storage.put("pump:goal", self._goal)

    def goal_status(self, network: bool = True) -> dict | None:
        g = self.goal()
        if not g:
            return None
        px = self.sol_usd() if network else (self._solusd[1] if self._solusd else None)
        pnl_usd = g["pnl_sol"] * px if px else None
        return {**g, "pnl_usd": pnl_usd, "pct": (pnl_usd / g["usd"] * 100) if pnl_usd is not None else None}

    def _goal_update(self, mode: str, pnl: float) -> bool:
        """Add a closed trade's result to the goal. True if this trade reached the goal."""
        g = self.goal()
        if not g or g.get("mode") != mode:
            return False
        g["pnl_sol"] = g.get("pnl_sol", 0.0) + pnl
        just = False
        if not g.get("done"):
            px = self.sol_usd()
            if px and g["pnl_sol"] * px >= g["usd"]:
                g["done"], g["done_at"], just = True, time.time(), True
        storage.put("pump:goal", g)
        return just

    # ---------------- wallet discovery (optional) ----------------
    def discovered(self) -> list[dict]:
        if self._disc is None:
            self._disc = storage.get("pump:discovered", {}) or {}
        return self._disc.get("wallets", []) if self.cfg["discovery"].get("enabled", True) else []

    def st_key(self) -> str | None:
        acct = secrets_store.load_account("live", ST_VENUE)
        return acct.get("key") if acct else None

    def fetch_leaderboard(self, key: str) -> list[dict]:
        d = self.cfg["discovery"]
        params = {"days": d["days"], "sort": "realized", "direction": "desc", "minTrades": d["min_trades"],
                  "minWinRate": d["min_win_rate"], "maxSingleTokenPct": d["max_single_token_pct"],
                  "excludeArbitrage": "true", "limit": 100}
        r = self.http.get(ST_LEADERBOARD, params=params, headers={"x-api-key": key}, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Solana Tracker HTTP {r.status_code}")
        out = []
        for t in r.json().get("traders") or []:
            ident = t.get("identity") or {}
            if any(ident.get(k) for k in ("bot", "hacker", "exchange", "spamDusting", "developer")):
                continue
            w = t.get("wallet")
            period = t.get("period") or {}
            trades = (t.get("counts") or {}).get("trades") or 0
            if not solana.is_address(w) or (period.get("realized") or 0) <= 0:
                continue
            if trades / max(1, period.get("tradingDays") or 1) > d["max_trades_per_day"]:
                continue
            win = t.get("winRate")
            if win is not None and win <= 1:
                win *= 100
            out.append({"wallet": w, "pnl": float(period.get("realized") or 0), "win": win,
                        "trades": trades, "name": ident.get("name")})
        out.sort(key=lambda x: -x["pnl"])
        return out[: d["top"]]

    def discover_if_due(self, force: bool = False):
        d = self.cfg["discovery"]
        if not d.get("enabled", True):
            return
        cur = storage.get("pump:discovered", {}) or {}
        if not force and time.time() - cur.get("at", 0) < d["refresh_hours"] * 3600:
            return
        key = self.st_key()
        if not key:
            return
        try:
            wallets = self.fetch_leaderboard(key)
            self._disc = {"at": time.time(), "wallets": wallets}
            self.disc_error = None
            log.info("pump discovery: %d wallets", len(wallets))
        except Exception as e:
            self.disc_error = f"{type(e).__name__}: {str(e)[:120]}"
            log.warning("pump discovery failed: %s", self.disc_error)
            self._disc = {"at": time.time() - d["refresh_hours"] * 3600 + 1800, "wallets": cur.get("wallets", [])}
        storage.put("pump:discovered", self._disc)

    def save_st_key(self, key: str) -> tuple[int, str]:
        wallets = self.fetch_leaderboard(key)            # raises if the key is wrong
        where = secrets_store.save_account("live", {"exchange": ST_VENUE, "key": key})
        self._disc = {"at": time.time(), "wallets": wallets}
        storage.put("pump:discovered", self._disc)
        return len(wallets), where

    # ---------------- the loop ----------------
    def cycle(self):
        cfg = self.cfg
        open_any = any(self.positions(m) for m in ("paper", "live"))
        if not cfg.get("enabled", True) and not open_any:
            return
        try:
            self.discover_if_due()
        except Exception as e:
            log.warning("discovery: %s", e)
        leaders = self.leaders()
        events = self.poll(leaders) if leaders else []
        self.last_poll = time.time()
        for ev in events:
            try:
                self.handle(ev)
            except Exception as e:
                log.exception("pump handle failed")
                self._warn("handle", f"⚠️ pump.fun: {type(e).__name__}: {str(e)[:150]}", 600)
        try:
            self.auto_scan()
        except Exception as e:
            log.exception("pump auto scan failed")
            self._warn("auto", f"⚠️ pump.fun (اختيار تلقائي): {type(e).__name__}: {str(e)[:150]}", 1800)
        self.refresh_balance()
        self.sol_usd()
        with self.lock:
            if (self.mode == "live" and time.time()-self._cleanup_at > 900 and self.address()
                    and not self.positions("live") and not storage.get("pump:pending", {})):
                self._cleanup_at = time.time()
                if not self.rpc.busy_at or time.time() - self.rpc.busy_at > 60:
                    self._close_empty()

    def poll(self, leaders: list[str]) -> list[dict]:
        seen, events, errors = self._seen_map(), [], 0
        changed = False
        for addr in leaders:
            try:
                sigs = self.rpc.signatures(addr, limit=15, until=seen.get(addr))
            except solana.RpcError as e:
                errors += 1
                self.error = f"Solana RPC: {e}"
                continue
            if not sigs:
                continue
            if addr not in seen:              # first look at this wallet: start from now
                seen[addr] = sigs[0]["signature"]
                changed = True
                continue
            last_ok = seen.get(addr)
            for s in reversed(sigs):          # oldest first
                if not s.get("err"):
                    try:
                        tx = self.rpc.transaction(s["signature"])
                    except solana.RpcError as e:
                        errors += 1
                        self.error = f"Solana RPC: {e}"
                        break                 # retry from here next poll
                    for ev in solana.trades_in_tx(tx, addr):
                        ev.update(leader=addr, sig=s["signature"])
                        events.append(ev)
                last_ok = s["signature"]
            if last_ok != seen.get(addr):
                seen[addr] = last_ok
                changed = True
        if changed:
            storage.put("pump:seen", seen)
        if not errors:
            self.error = None
        return events

    def handle(self, ev: dict):
        cfg, mint = self.cfg, ev["mint"]
        if ev["type"] == "sell":
            for mode in ("live", "paper"):
                pos = self.positions(mode).get(mint)
                if pos and ev["leader"] in pos.get("leaders", []) and cfg.get("sell_with_leader", True):
                    frac = ev["tokens"] / ev["before"] if ev.get("before") else 1.0
                    if frac >= 0.5:
                        self.recent.appendleft((time.time(), ev, "🐋 باعت ← هبيع"))
                        self.sell(mint, "LEADER", mode=mode, leader_ev=ev)
            return
        why = self._prepare(ev)
        if not why:
            self._offer(ev)
        self.recent.appendleft((time.time(), ev, why or "بانتظار موافقتك"))
        if why:
            log.info("pump skip %s from %s: %s", short(mint), short(ev["leader"]), why)
            return

    def skip_reason(self, ev: dict) -> str | None:
        cfg, mint, now = self.cfg, ev["mint"], time.time()
        auto = ev.get("leader") == "auto"                 # the bot's own pick, not a copied buy
        pos = self.positions()
        if not auto and ev.get("time") and now - ev["time"] > cfg["max_signal_age_sec"]:
            return "قديمة"
        if cfg.get("pump_only", True) and not mint.endswith("pump"):
            return "مش عملة pump.fun"
        if not auto and ev["sol"] < cfg["min_leader_buy_sol"]:
            return f"شراء صغير ({ev['sol']:.2f} SOL)"
        if mint in pos:
            if not auto and ev["leader"] not in pos[mint].setdefault("leaders", []):
                pos[mint]["leaders"].append(ev["leader"])
                self._save_positions(self.mode)
            return "معايا بالفعل"
        if not auto:
            buys = self._buys.setdefault(mint, {})
            buys[ev["leader"]] = now
        for m in list(self._buys):
            self._buys[m] = {k: t for k, t in self._buys[m].items() if now - t < 900}
            if not self._buys[m]:
                self._buys.pop(m)
        if not cfg.get("enabled", True):
            return "النسخ متوقف"
        g = self.goal()
        if g and g.get("done") and g.get("mode") == self.mode:
            return "وصلت لهدف الربح 🎉"
        if self.e.paused():
            return "التداول متوقف"
        cool = storage.get("pump:cool", {}) or {}
        if now - cool.get(mint, 0) < cfg["cooldown_min"] * 60:
            return "اتداولت قريب"
        if len(pos) >= cfg["max_positions"]:
            return "وصلت لأقصى عدد صفقات"
        size = self.trade_size()
        pnl = self.day_pnl()
        if self.mode in self._risk_failed:
            return "سجل الخسائر غير متاح"
        if self.mode == 'live' and not storage.DB:
            return 'الحقيقي يتطلب قاعدة بيانات لحفظ التنفيذ'
        if self.mode == 'live' and storage.get('pump:pending', {}):
            return 'عملية محتاجة مطابقة'
        rejected = risk.budget(cfg, size, pos, pnl, self.mode == 'live')
        if rejected:
            return rejected
        if now - storage.get('pump:last:' + self.mode, 0) < cfg['entry_delay_sec']:
            return 'فاصل أمان بين المشتريات'
        if any(p.get("retry") or now - p.get("quote_at", 0) > 30 for p in pos.values()):
            return 'مركز بدون سعر حديث أو بانتظار الخروج'
        n = cfg.get("min_wallets_agree", 1)
        if not auto and len(self._buys.get(mint, {})) < n:
            return f"مستني {n} محافظ يشتروها"
        if self.mode == "live":
            if not self.e.live_allowed():
                return "الحقيقي مقفول (BOT_LIVE_CONFIRM)"
            if not self.address():
                return "مفيش محفظة بوت"
            need = size + cfg["reserve_sol"]
            try:
                bal = self.wallet_balance(max_age=20)
            except Exception:
                bal = None
            if bal is None:
                return "تعذر التحقق من الرصيد"
            if not risk.valid(bal) or bal < need:
                self._warn("lowbal", f"💰 pump.fun: رصيد محفظة البوت {bal:.4f} SOL مش كفاية لصفقة جديدة "
                                     f"(محتاج {need:.3f} SOL). ابعت SOL أو قلّل مبلغ الصفقة من ⚙️.", 3600)
                return "الرصيد مش كفاية"
        return None

    # ---------------- the bot's own picks (DexScreener momentum) ----------------
    def _dex_list(self, url: str) -> list[str]:
        try:
            r = self.http.get(url, timeout=15)
            data = r.json() if r.status_code == 200 else []
        except Exception as e:
            log.info("dexscreener list: %s", type(e).__name__)
            return []
        if isinstance(data, dict):
            data = [data]
        return [d["tokenAddress"] for d in data if isinstance(d, dict) and d.get("chainId") == "solana"
                and str(d.get("tokenAddress", "")).endswith("pump")]

    @staticmethod
    def _metrics(p: dict) -> dict:
        tx, ch, vol = p.get("txns") or {}, p.get("priceChange") or {}, p.get("volume") or {}
        m5, h1 = tx.get("m5") or {}, tx.get("h1") or {}
        return {"age_min": (time.time() * 1000 - (p.get("pairCreatedAt") or time.time() * 1000)) / 60000,
                "liq": float((p.get("liquidity") or {}).get("usd") or 0),
                "mcap": float(p.get("marketCap") or p.get("fdv") or 0),
                "vol_h1": float(vol.get("h1") or 0), "ch_m5": float(ch.get("m5") or 0),
                "ch_h1": float(ch.get("h1") or 0), "b5": int(m5.get("buys") or 0), "s5": int(m5.get("sells") or 0),
                "b1": int(h1.get("buys") or 0)}

    def _auto_reject(self, k: dict) -> str | None:
        return risk.signal(k, self.cfg['auto'])

    def _prepare(self, ev):
        with self.lock:
            ev['checked_mode'] = self.mode
            why = self.skip_reason(ev)
        return why or self._screen(ev)

    def _creator_activity(self, creator, mint):
        # A small sample, not an assertion about all wallets controlled by a creator.
        if not solana.is_address(creator):
            return 'عنوان المطور غير صالح'
        rows = self.rpc.signatures(creator, limit=5)
        if not rows:
            return 'لا يوجد سجل متاح للمطور'
        for row in rows:
            if row.get('err') or time.time()-(row.get('blockTime') or time.time()) > 3600:
                continue
            tx = self.rpc.transaction(row['signature'])
            if not tx or not tx.get('meta'):
                return 'تعذر فحص تحركات المطور'
            def quantity(field):
                return sum(int(b['uiTokenAmount']['amount']) for b in tx['meta'][field]
                           if b.get('owner') == creator and b.get('mint') == mint)
            if quantity('preTokenBalances') > quantity('postTokenBalances'):
                return 'المطور قلل حيازته مؤخرًا'

    def _screen(self, ev):
        mint = ev['mint']
        if not solana.is_address(mint):
            return 'عنوان غير صالح'
        try:
            r = self.http.get(f'https://api.rugcheck.xyz/v1/tokens/{mint}/report',
                              timeout=(2, 4), allow_redirects=False)
            if r.status_code != 200:
                return 'تقرير المخاطر غير متاح'
            report = r.json()
            reason = (risk.screen(report, mint, self.cfg) or
                      self._creator_activity(report['creator'], mint))
            if reason:
                return reason
            info = self.token_info([mint]).get(mint)
            if not info:
                return 'لا يوجد سعر حديث'
            metrics = self._metrics(info['pair'])
            reason = self._auto_reject(metrics)
            if reason:
                return reason
            ref = ev.get('price_sol') or ev['sol']/ev['tokens']
            if not risk.valid(ref) or abs(info['price_sol']/ref - 1)*100 > self.cfg['max_quote_jump_pct']:
                return 'تغير السعر قبل الشراء'
            if ev.get('liq') and info['liq'] < ev['liq']*.9:
                return 'هبوط سريع في السيولة'
            ev.update(price_sol=info['price_sol'], metrics=metrics, checked=time.time())
        except (solana.RpcError, requests.RequestException, ValueError, TypeError, KeyError, ZeroDivisionError):
            return 'تعذر فحص مخاطر العملة'

    def _prune(self):
        now = time.monotonic()
        for cache in (self.offers, self.confirmations):
            for key, (expires, ev, _) in list(cache.items()):
                if expires <= now or ev['checked_mode'] != self.mode:
                    del cache[key]

    def _offer(self, ev):
        with self.lock:
            self._prune()
            if self.mode != ev['checked_mode']:
                return
            for key, (_, prior, _) in list(self.offers.items()):
                if prior['mint'] == ev['mint']:
                    del self.offers[key]
            self.offers[secrets.token_hex(10)] = (time.monotonic()+90, dict(ev), None)

    def opportunities(self):
        with self.lock:
            self._prune()
            return [(key, dict(ev)) for key, (_, ev, _) in list(self.offers.items())[-6:]]

    def review(self, key):
        with self.lock:
            self._prune()
            offer = self.offers.pop(key, None)
            if not offer:
                return 'انتهت الفرصة، افحص من جديد'
            expires, ev, _ = offer
            why = self.skip_reason(ev)
            if why:
                return why
            size = self.trade_size()
            if not risk.valid(size):
                return 'تعذر حساب المبلغ'
            token = secrets.token_hex(12)
            self.confirmations[token] = (min(expires, time.monotonic()+30), ev, size)
            return token, dict(ev), size

    def approve(self, token):
        with self.lock:
            self._prune()
            request = self.confirmations.pop(token, None)
            if not request:
                return 'انتهت الموافقة أو سبق استخدامها. افحص من جديد.'
            expires, ev, size = request
            why = self.skip_reason(ev)
            if why:
                return why
        why = self._screen(ev)
        if why:
            return why
        with self.lock:
            if time.monotonic() >= expires or self.mode != ev['checked_mode'] or self.trade_size() != size:
                return 'انتهت المهلة أو تغير الوضع أو المبلغ. افحص من جديد.'
            ev['approval_until'] = expires
            if self._buy(ev, approved_size=size):
                self.offers.clear()
                self.confirmations.clear()
                return 'تم تسجيل الشراء'
            return 'لم يتأكد الشراء. راجع السجل والعمليات المعلقة قبل المحاولة.'

    def auto_scan(self, force=False):
        if not self.scan_lock.acquire(False):
            return False
        try:
            self._scan(force)
            return True
        finally:
            self.scan_lock.release()

    def _scan(self, force):
        """Rank candidates and create short-lived proposals only."""
        a = self.cfg.get("auto") or {}
        if not force and (not a.get("enabled") or not self.cfg.get("enabled", True)):
            return
        if not force and time.time() - self._auto_at < a["scan_sec"]:
            return
        self._auto_at = time.time()
        mints = []
        for url in (DEX_PROFILES, DEX_BOOSTS_LATEST, DEX_BOOSTS):
            for m in self._dex_list(url):
                if m not in mints:
                    mints.append(m)
        info = self.token_info(mints[:60])
        scan = []
        for m, t in info.items():
            k = self._metrics(t["pair"])
            t["k"] = k
            scan.append((m, t, self._auto_reject(k)))
        ok = sorted([x for x in scan if x[2] is None],
                    key=lambda x: -x[1]["k"]["vol_h1"] * x[1]["k"]["b5"] / max(1, x[1]["k"]["s5"]))
        log.info("pump auto scan: %d tokens listed, %d with prices, %d pass", len(mints), len(info), len(ok))
        cool = storage.get("pump:cool", {}) or {}
        held = set(self.positions())
        decided = []
        with self.lock:
            self.offers = {k:v for k,v in self.offers.items() if v[1]['leader'] != 'auto'}
        for m, t, _ in ok[:3]:
            if m in held or time.time() - cool.get(m, 0) < self.cfg["cooldown_min"] * 60:
                decided.append((m, t, "معايا أو اتداولت قريب"))
                continue
            k = t["k"]
            why = (f"+{k['ch_h1']:.0f}% في ساعة، الشراء {k['b5'] / max(1, k['s5']):.1f}x البيع آخر 5 دقايق، "
                   f"تداول ${k['vol_h1']:,.0f} في الساعة، قيمة سوقية ${k['mcap']:,.0f}")
            ev = {"type": "buy", "mint": m, "sol": 0.0, "tokens": 0.0, "leader": "auto", "time": time.time(),
                  "price_sol": t["price_sol"], "liq": t["liq"], "why": why, "symbol": t["symbol"]}
            reason = self._prepare(ev)
            if not reason:
                self._offer(ev)
            self.recent.appendleft((time.time(), ev, reason or "بانتظار موافقتك"))
            decided.append((m, t, reason or "للمراجعة"))
        done = {m for m, _, _ in decided}
        self.auto_last = (time.time(), decided + [(m,t,r or "لم يُفحص بالكامل") for m,t,r in scan if m not in done])
        summary = dict(at=time.time(), mode=self.mode, listed=len(mints), priced=len(scan),
                       matched=len(ok), reasons=dict(Counter(r for _,_,r in self.auto_last[1])),
                       entries="approval", candidates=[str(t.get("symbol"))[:24] for _,t,_ in decided])
        storage.put("pump:last_scan", summary)

    # ---------------- trading ----------------
    def _portal(self, action: str, mint: str, amount, in_sol: bool, slippage: float) -> bytes:
        cfg = self.cfg
        r = self.http.post(PORTAL, data={
            "publicKey": self.address(), "action": action, "mint": mint, "amount": amount,
            "denominatedInSol": "true" if in_sol else "false", "slippage": slippage,
            "priorityFee": cfg["priority_fee_sol"], "pool": cfg.get("pool", "auto")}, timeout=20)
        if r.status_code != 200:
            raise TradeError(f"PumpPortal HTTP {r.status_code}: {r.text[:120]}")
        return r.content

    def _execute(self, raw, pre, max_spend, mint, action, context):
        """Sign, simulate (refuse if it would cost more than max_spend lamports), send, wait.
        Returns (signature, confirmed, error)."""
        try:
            tx = solana.sign_tx(raw, self._key())
        except ValueError as e:
            raise TradeError(f"رفضت أوقّع المعاملة: {e}") from None
        try:
            sim = self.rpc.simulate(tx, self.address())
        except solana.RpcError as e:
            raise TradeError(f"سيرفر سولانا مشغول: {e}") from None
        if sim["err"]:
            raise TradeError(f"المحاكاة رفضت العملية: {str(sim['err'])[:120]}")
        spend = pre - sim["lamports_after"]
        if spend > max_spend:
            raise TradeError(f"العملية كانت هتصرف {spend / L:.4f} SOL (الحد {max_spend / L:.4f})، رفضتها للأمان")
        if action == 'buy' and (self.e.paused() or self.mode != 'live' or not self.e.live_allowed()
                                or time.time()-context['checked'] > 10 or time.monotonic() >= context.get('approval_until',0)):
            raise TradeError('إشارة منتهية أو التداول متوقف')
        if action == 'sell' and (not sim.get('lamports_after') or spend >= 0):
            raise TradeError('المحاكاة لا تظهر عائد بيع موجب')
        sig = solana.tx_signature(tx)
        # Write intent before broadcasting. Ambiguous RPC failures must not trigger another order.
        pending = storage.get('pump:pending', {}) or {}
        if mint in pending:
            raise TradeError("عملية قيد المطابقة")
        pending[mint] = dict(sig=sig, action=action, at=time.time(), context=context)
        storage.put('pump:pending', pending)
        self._bal_at_try = 0
        self._bal = (0.0, None)
        try:
            if self.rpc.send(tx) != sig:
                raise TradeError("توقيع غير مطابق")
            self.rpc.confirm(sig, 8)
        except solana.RpcError:
            pass
        return self._receipt(mint, pending[mint])

    def _clear(self, mint):
        pending = storage.get('pump:pending', {}) or {}
        pending.pop(mint, None)
        storage.put('pump:pending', pending)

    def _receipt(self, mint, item):
        sig = item['sig']
        try:
            tx = self.rpc.transaction(sig)
        except solana.RpcError:
            tx = None
        if not tx or not tx.get('meta') or tx['transaction']['signatures'][0] != sig:
            raise TradeError('بانتظار مطابقة المعاملة ' + sig)
        if tx['meta']['err'] is not None:
            storage.put('pump:failed:'+mint, time.time())
            self._clear(mint)
            raise TradeError('فشلت المعاملة على الشبكة ' + sig)
        matches = [t for t in solana.trades_in_tx(tx, self.address())
                   if t['mint'] == mint and t['type'] == item['action']]
        if len(matches) != 1:
            raise TradeError('المعاملة تحتاج مراجعة يدوية ' + sig)
        t = matches[0]
        # Recoverable token-account rent isn't trading P&L.
        meta = tx['meta']
        indices = {b['accountIndex'] for side in ('preTokenBalances','postTokenBalances')
                   for b in meta[side] if b.get('owner') == self.address() and b['mint'] == mint}
        rent = sum(meta['postBalances'][i]-meta['preBalances'][i] for i in indices)/L
        net = t['sol'] - rent if item['action']=='buy' else t['sol'] + rent
        if not risk.valid(net) or not risk.valid(t['tokens']):
            raise TradeError('صافي غير متوقع، راجع المعاملة ' + sig)
        return dict(sig=sig, cost=net, proceeds=net, tokens=t['tokens'], fee=meta['fee']/L,
                    rent=rent, settled=tx.get('blockTime') or item['at'])

    def reconcile(self):
        with self.lock:
            for mint, item in (storage.get('pump:pending', {}) or {}).items():
                try:
                    res = self._receipt(mint, item)
                    ctx = item['context']
                    pos = self.positions('live').get(mint)
                    if pos and res['sig'] in (pos.get('sig'), pos.get('last_sell')):
                        raise TradeError('راجع حفظ المعاملة '+item['sig'])
                    elif item['action']=='buy' and not pos:
                        self._buy(ctx, receipt=res)
                    elif item['action']=='sell' and pos:
                        self.sell(mint, ctx['reason'], 'live', receipt=res)
                    elif ctx.get('reason') == 'ORPHAN':
                        self._record_orphan(mint, res)
                    else:
                        raise TradeError('راجع السجل قبل أي أمر آخر ' + item['sig'])
                except TradeError as e:
                    self._warn('pending:'+mint, str(e), 180)

    def _balance_now(self) -> int:
        try:
            lam = self.rpc.balance(self.address())
        except solana.RpcError as e:
            raise TradeError(f"سيرفر سولانا مشغول: {e}") from None
        self._bal = (time.time(), lam / L)
        return lam

    def _holding_exists(self, mint):
        return mint in self.rpc.token_accounts(self.address())[0]

    def _live_buy(self, mint, amount, ev) -> dict:
        cfg = self.cfg
        pre = self._balance_now()
        lam = int(amount * L)
        if self._holding_exists(mint):
            raise TradeError('يوجد رصيد سابق للعملة، راجع المحفظة')
        if pre < lam + int((cfg["reserve_sol"]+.006+cfg["priority_fee_sol"]+amount*cfg["slippage_pct"]/100) * L):
            raise TradeError(f"رصيد محفظة البوت {pre / L:.4f} SOL مش كفاية")
        raw = self._portal("buy", mint, amount, True, cfg["slippage_pct"])
        bound = int(lam * (1 + cfg["slippage_pct"] / 100) + cfg["priority_fee_sol"] * L + 0.006 * L)
        if self.e.paused() or self.mode != 'live' or time.time()-ev['checked'] > 10:
            raise TradeError('توقف الشراء أو انتهت صلاحية السعر')
        return self._execute(raw, pre, bound, mint, 'buy', ev)

    def _close_empty(self) -> float:
        """Close empty token accounts and get their rent back (~0.002 SOL each)."""
        try:
            me = self.address()
            _, empty = self.rpc.token_accounts(me)
            if not empty:
                return 0.0
            pre = self.rpc.balance(me)
            tx = solana.close_accounts_tx(self._key(), empty[:8], self.rpc.blockhash())
            if self.rpc.simulate(tx, me)["err"]:
                return 0.0
            ok, _ = self.rpc.confirm(self.rpc.send(tx), 45)
            return max(0.0, (self.rpc.balance(me) - pre) / L) if ok else 0.0
        except Exception as e:
            log.info("close empty accounts: %s", e)
            return 0.0

    def _live_sell(self, mint, reason='ORPHAN'):
        if mint in (storage.get('pump:pending', {}) or {}):
            raise TradeError('عملية قيد المطابقة')
        cfg = self.cfg
        pre = self._balance_now()
        raw = self._portal('sell', mint, '50%' if reason == 'PARTIAL' else '100%', False, cfg['slippage_pct'])
        return self._execute(raw, pre, int(cfg['priority_fee_sol']*L+.01*L), mint, 'sell', {'reason':reason})

    def _commit_fill(self, mode, updated, symbol, side, reason, data):
        paper = None
        if mode == 'paper':
            paper = self.paper_balance() + (1 if side == 'sell' else -1)*data['sol']
        try:
            storage.pump_fill(mode, updated, symbol, side, reason, data, paper)
        except Exception:
            # An interrupted COMMIT may have succeeded. Always reload before retry.
            self._pos.pop(mode, None)
            self._paper = None
            self._day.pop(mode, None)
            raise
        self._pos[mode] = updated
        if paper is not None:
            self._paper = paper

    def _buy(self, ev, receipt=None, approved_size=None):
        # Only approve() can initiate a buy. Receipt recovery never broadcasts.
        cfg, mint, mode = self.cfg, ev['mint'], 'live' if receipt else self.mode
        symbol = ev.get('symbol') or short(mint)
        if not receipt:
            size = self.trade_size(mode)
            if mode != ev.get('checked_mode') or size != approved_size:
                return
            if (time.time()-ev.get('checked', 0)>10 or self.skip_reason(ev)
                    or risk.budget(cfg, size, self.positions(mode), self.day_pnl(mode), mode=='live')):
                return
        if mode == "live":
            try:
                res = receipt or self._live_buy(mint, size, ev)
            except (TradeError, solana.RpcError) as e:
                self.recent.appendleft((time.time(), ev, "❌ الشراء غير مؤكد"))
                log.warning("pump buy %s failed: %s", short(mint), e)
                return self._warn("buy:" + str(e)[:40], f"❌ pump.fun: مقدرتش أشتري {symbol}: {e}", 300)
            cost, tokens, sig = res["cost"], res["tokens"], res["sig"]
        else:
            ref = ev.get("price_sol") or ev["sol"] / ev["tokens"]
            fill = ref * (1 + cfg["paper_cost_pct"] / 100)
            bal = self.paper_balance()
            if bal < size:
                return self._warn("paper_bal", "🧪 pump.fun: الرصيد الورقي خلص.", 3600)
            cost, tokens, sig = size, size / fill, None

        opened = res["settled"] if mode == 'live' else time.time()
        pos = {"mint": mint, "symbol": symbol, "cost": cost, "tokens": tokens, "entry": cost / tokens,
               "opened": opened, "peak": cost/tokens, "quote_at": opened, "leaders": [ev["leader"]], "leader_sol": ev["sol"], "sig": sig}
        storage.put("pump:last:"+mode, opened)
        updated = {**self.positions(mode), mint:pos}
        cool = storage.get("pump:cool", {}) or {}
        cool = {k: t for k, t in cool.items() if time.time() - t < 86400}
        cool[mint] = time.time()
        storage.put("pump:cool", cool)
        log.info("pump %s buy %s (%s) cost %.5f SOL tokens %.0f via %s", mode, symbol, short(mint), cost, tokens,
                 "auto" if ev["leader"] == "auto" else short(ev["leader"]))
        self._commit_fill(mode, updated, symbol, "buy", "OPEN",
                          {"mint": mint, "sol": cost, "leader": ev["leader"], "sig": sig, "source": "pump",
                           "tokens":tokens, "entry":pos["entry"], "metrics":ev.get("metrics"),
                           "ref":ev.get("price_sol"), "ts":opened, "fee":res["fee"] if sig else 0,
                           "rent":res["rent"] if sig else 0})
        tag = "🧪 " if mode == "paper" else ""
        if ev["leader"] == "auto":
            head = (f"{tag}🤖🐸 البوت اختار واشترى {symbol}\n"
                    f"دفعت {sol(cost)} SOL | السبب: {ev.get('why', '')}\n"
                    f"بيع عند +{cfg['take_profit_pct']}% أو -{cfg['stop_loss_pct']}% أو بعد "
                    f"{cfg['max_hold_min'] // 60} ساعات")
        else:
            head = (f"{tag}🐸 نسخت شراء {symbol}\n"
                    f"دفعت {sol(cost)} SOL | المحفظة {short(ev['leader'])} اشترت بـ {ev['sol']:.2f} SOL\n"
                    f"بيع عند +{cfg['take_profit_pct']}% أو -{cfg['stop_loss_pct']}% أو لما تبيع")
        head += f"\nنصف الكمية عند +{cfg['partial_at_pct']}% ووقف متحرك بعد +{cfg['trail_start_pct']}%."
        self.e.notify(head + (f"\nsolscan.io/tx/{sig}" if sig else ""))
        return True

    def sell(self, mint: str, reason: str, mode: str | None = None, leader_ev: dict | None = None, receipt=None) -> str:
        mode = mode or self.mode
        with self.lock:
            pos = self.positions(mode).get(mint)
            if not pos:
                return "الصفقة دي مش مفتوحة."
            cfg, sig = self.cfg, None
            if mode == "live":
                try:
                    res = receipt or self._live_sell(mint, reason)
                except (TradeError, solana.RpcError) as e:
                    log.warning("pump sell %s failed: %s", short(mint), e)
                    if reason not in ("PARTIAL","MANUAL") and pos.get("retry") != reason:
                        pos["retry"] = reason                   # manage() keeps trying this exit
                        self._save_positions(mode)
                    self._warn("sell:" + mint, f"❌ pump.fun: مقدرتش أبيع {pos['symbol']}: {e}\n"
                                               "هحاول تاني في الدورة الجاية.", 300)
                    return f"❌ البيع فشل: {e}"
                proceeds, sig = res["proceeds"], res["sig"]
                sold = res["tokens"]
            else:
                price = (leader_ev["sol"]/leader_ev["tokens"] if leader_ev else
                         self._px.get(mint) if time.time()-pos.get('quote_at',0) < 15 else None)
                if not price:
                    price = self.token_info([mint]).get(mint, {}).get("price_sol")
                if not price:
                    return "❌ لا يوجد سعر حديث للبيع الورقي"
                sold = pos['tokens'] * (.5 if reason == 'PARTIAL' else 1)
                proceeds = sold * price * (1 - cfg["paper_cost_pct"] / 100)

            allocated = pos['cost'] * min(1, sold/pos['tokens'])
            pnl = proceeds - allocated
            pct = pnl / allocated * 100
            updated = dict(self.positions(mode))
            if sold < pos['tokens']*(1-1e-10):
                pos = updated[mint] = dict(pos)
                pos.update(tokens=pos['tokens']-sold, cost=pos['cost']-allocated,
                           partial=True, last_sell=sig)
                pos.pop('retry', None)
            else:
                updated.pop(mint, None)
            cool = storage.get("pump:cool", {}) or {}
            cool[mint] = time.time()
            storage.put("pump:cool", cool)
            log.info("pump %s sell %s (%s) %s pnl %+.5f SOL", mode, pos["symbol"], short(mint), reason, pnl)
            self._commit_fill(mode, updated, pos["symbol"], "sell", reason,
                              {"mint": mint, "sol": proceeds, "pnl_sol": pnl, "pct": pct, "sig": sig,
                               "source": "pump", "ts": res['settled'] if sig else time.time(),
                               "tokens":sold, "cost":allocated, "trigger":pos.get('trigger'),
                               "fee":res["fee"] if sig else 0, "rent":res["rent"] if sig else 0})
            self._add_day_pnl(mode, pnl)
            reached = self._goal_update(mode, pnl)
            tag = "🧪 " if mode == "paper" else ""
            text = (f"{tag}🐸 بعت {pos['symbol']} ({EXIT_LABEL.get(reason, reason)})\n"
                    f"{'✅' if pnl >= 0 else '🔻'} {pnl:+.4f} SOL ({pct:+.0f}%)"
                    + (f"\nsolscan.io/tx/{sig}" if sig else ""))
            self.e.notify(text)
            if reached:
                g = self.goal_status()
                left = list(self.positions(mode))
                usd = f" (≈ ${g['pnl_usd']:,.2f})" if g.get("pnl_usd") is not None else ""
                self.e.notify(f"🎉 pump.fun وصل لهدف الربح ${g['usd']:,.0f}!\n"
                              f"الربح من ساعة ما حطيت الهدف: {g['pnl_sol']:+.4f} SOL{usd}\n"
                              "وقفت الشراء" + (f" وهبيع الـ {len(left)} صفقات المفتوحة" if left else "") +
                              ". تقدر تسحب من 💸 سحب، أو تحط هدف جديد من 🎯.")
                for m in left:
                    self.sell(m, "GOAL", mode=mode)
            return text

    def sell_all(self) -> str:
        out = [self.sell(m, "MANUAL", mode=mode) for mode in ("live", "paper") for m in list(self.positions(mode))]
        return "\n\n".join(out) if out else "مفيش صفقات مفتوحة."

    def manage(self):
        """Take profit, stop loss and max holding time, for open positions of both modes."""
        with self.lock:
            open_ = {m: p for mode in ("live", "paper") for m, p in self.positions(mode).items()}
        if not open_:
            return
        self._px_at = time.time()
        info = self.token_info(list(open_))
        cfg = self.cfg
        for mode in ("live", "paper"):
            for mint, pos in list(self.positions(mode).items()):
                try:
                    with self.lock:
                        if open_.get(mint) and self.positions(mode).get(mint) is pos:
                            self._manage_one(mode, mint, pos, info, cfg)
                except Exception as e:
                    log.warning("pump manage %s: %s: %s", short(mint), type(e).__name__, str(e)[:150])

    def _manage_one(self, mode: str, mint: str, pos: dict, info: dict, cfg: dict):
        p = (info.get(mint) or {}).get("price_sol")
        now = time.time()
        if mode == 'live':
            if mint in (storage.get('pump:pending', {}) or {}):
                return
            if now - storage.get('pump:failed:'+mint, 0) < 15:
                return
        if p:
            self._px[mint] = p
            pos['quote_at'] = now
        elif now-pos.get('quote_at',0)>30:
            self._warn('quote:'+mint, '⚠️ تعذر تسعير '+pos['symbol']+'، راجع المركز فوراً', 90)
        peak = pos.get('peak')
        reason = pos.get('retry') or risk.exit_rule(pos, p, now, cfg)
        if peak != pos.get('peak'):
            self._save_positions(mode)
        if reason:
            if not pos.get('retry') or not pos.get('trigger'):
                pos['trigger'] = dict(at=now, price=p, peak=pos.get('peak'), reason=reason)
            log.info('pump exit trigger %s %s', short(mint), pos['trigger'])
            return self.sell(mint, reason, mode=mode)

    def orphans(self) -> dict:
        """Tokens in the bot wallet that no open position tracks (e.g. a buy that confirmed late).
        Cached a minute to spare the server."""
        if not self.address():
            return {}
        at, held = getattr(self, "_orph", (0.0, None))
        if held is None or time.time() - at > 60:
            held, _ = self.rpc.token_accounts(self.address())
            self._orph = (time.time(), held)
        tracked = set(self.positions("live"))
        return {m: h for m, h in held.items() if m not in tracked}

    def sell_orphan(self, mint: str) -> str:
        with self.lock:
            if mint in self.positions("live"):
                return "الصفقة مسجلة، افتح قائمة الصفقات"
            try:
                res = self._live_sell(mint)
            except TradeError as e:
                return f"❌ البيع فشل: {e}"
            return self._record_orphan(mint,res)

    def _record_orphan(self,mint,res):
        self._orph = (0.0, None)
        storage.log_trade("pump_live", short(mint), "sell", "MANUAL",
                              {"mint": mint, "sol": res["proceeds"], "sig": res["sig"], "source": "pump"})
        self._clear(mint)
        return f"✅ بعت {short(mint)} ورجع {res['proceeds']:+.4f} SOL\nsolscan.io/tx/{res['sig']}"

    def withdraw(self, to: str) -> tuple[str, float]:
        """Send the bot wallet's SOL to the owner's address (keeps a little if positions are open)."""
        with self.lock:
            me = self.address()
            if not me or not solana.is_address(to) or to == me:
                raise TradeError("عنوان السحب مش صحيح")
            bal = self.rpc.balance(me)
            keep = int(self.cfg["reserve_sol"] * L) if self.positions("live") else 0
            amount = bal - 5000 - keep
            if amount <= 0:
                raise TradeError(f"مفيش رصيد كفاية للسحب ({bal / L:.4f} SOL)")
            tx = solana.transfer_tx(self._key(), to, amount, self.rpc.blockhash())
            sim = self.rpc.simulate(tx, me)
            if sim["err"]:
                raise TradeError(f"المحاكاة رفضت التحويل: {str(sim['err'])[:120]}")
            sig = self.rpc.send(tx)
            ok, err = self.rpc.confirm(sig, 60)
            if not ok:
                raise TradeError(f"التحويل ما اتأكدش ({str(err)[:80]}): {sig}")
            self._bal = (0.0, self._bal[1])
            self._bal_at_try = 0.0
            log.info("pump: withdrew %.4f SOL", amount / L)
            return sig, amount / L

    # ---------------- private RPC ----------------
    def load_rpc(self):
        try:
            acct = secrets_store.load_account("live", RPC_VENUE)
        except Exception:
            acct = None
        if acct and acct.get("url"):
            self.rpc.set_private(acct["url"])
            log.info("pump: using the saved private Solana RPC")

    @staticmethod
    def rpc_url_from(text: str) -> str | None:
        t = (text or "").strip()
        if t.startswith("https://") and " " not in t:
            return t
        if 20 <= len(t) <= 80 and all(c.isalnum() or c == "-" for c in t):
            return "https://mainnet.helius-rpc.com/?api-key=" + t
        return None

    def save_rpc(self, text: str) -> tuple[int, str]:
        url = self.rpc_url_from(text)
        if not url:
            raise TradeError("ده مش شكل مفتاح أو رابط RPC")
        r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "getSlot"}, timeout=10)
        out = r.json() if r.ok else {}
        slot = out.get("result")
        if not isinstance(slot, int):
            raise TradeError(f"السيرفر ده مردش صح (HTTP {r.status_code})")
        where = secrets_store.save_account("live", {"exchange": RPC_VENUE, "url": url})
        self.rpc.set_private(url)
        return slot, where

    # ---------------- startup checks (no funds involved) ----------------
    def pipeline_check(self):
        """Ask PumpPortal for a tiny buy with a throwaway, empty key, check the transaction
        shape, sign it and simulate it. Nothing is sent. Logged only."""
        self.load_rpc()
        for url in self.rpc.urls:
            try:
                r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "getSlot"}, timeout=8)
                ok = isinstance((r.json() if r.ok else {}).get("result"), int)
                log.info("pump rpc %s: %s", "private" if url == self.rpc.private else url.split("//")[1].split("/")[0],
                         "ok" if ok else f"HTTP {r.status_code}")
            except Exception as e:
                log.info("pump rpc %s: %s", "private" if url == self.rpc.private else url.split("//")[1].split("/")[0],
                         type(e).__name__)
        try:
            slot = self.rpc.call("getSlot")
            log.info("pump check: solana rpc ok (%s), slot %s", "public" if self.rpc.public else "custom", slot)
        except Exception as e:
            log.warning("pump check: solana rpc failed: %s", e)
            return
        try:
            r = self.http.get(DEX_BOOSTS, timeout=15)
            mint = next((t["tokenAddress"] for t in r.json() if t.get("chainId") == "solana"
                         and str(t.get("tokenAddress", "")).endswith("pump")), None)
            if not mint:
                log.warning("pump check: no pump.fun token found to test with")
                return
            seed = solana.new_seed()
            r = self.http.post(PORTAL, data={"publicKey": solana.address(seed), "action": "buy", "mint": mint,
                                             "amount": 0.001, "denominatedInSol": "true", "slippage": 15,
                                             "priorityFee": 0.0001, "pool": "auto"}, timeout=20)
            if r.status_code != 200:
                log.warning("pump check: pumpportal HTTP %s %s", r.status_code, r.text[:150])
                return
            tx = solana.sign_tx(r.content, seed)
            n, msg = solana.split_tx(tx)
            info = solana.message_info(msg)
            sim = self.rpc.simulate(tx, solana.address(seed))
            log.info("pump check: pumpportal ok, tx v%s keys=%d signed; simulation (empty wallet) -> %s",
                     info["version"], len(info["keys"]), str(sim["err"])[:120])
            px = self.token_info([mint]).get(mint)
            log.info("pump check: dexscreener %s, SOL $%s", "ok" if px else "no price", self.sol_usd())
        except Exception as e:
            log.warning("pump check failed: %s: %s", type(e).__name__, str(e)[:200])
