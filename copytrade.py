"""Follow the most profitable futures wallets on Hyperliquid.

Hyperliquid is an on-chain perpetual futures exchange, so every wallet's open
positions are public. Its leaderboard (traders who opted in) gives PnL, ROI
and volume per day / week / month / all time.

Selection (config: copy):
  * account >= min_account_value, profitable this week, this month AND all time
  * month ROI >= min_roi_month
  * not a market maker / HFT bot (month volume / account <= max_month_turnover)
  * top `top_wallets` by month PnL (or ROI), plus wallets you add by hand

Every poll we read each wallet's positions and report what changed:
a NEW position (or a flip) is an "open" event, a position gone is "close".
"""
import logging
import multiprocessing as mp
import os
import time
from concurrent.futures import ProcessPoolExecutor

import requests

log = logging.getLogger("copytrade")

LEADERBOARD_URL = os.getenv("HL_LEADERBOARD_URL", "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard")
INFO_URL = "https://api.hyperliquid.xyz/info"


def hl_coin_to_base(coin: str) -> str:
    """Hyperliquid 'kPEPE' (1000 units) -> exchange base '1000PEPE'."""
    if len(coin) > 1 and coin[0] == "k" and coin[1:].isupper():
        return "1000" + coin[1:]
    return coin


def base_to_hl_coin(base: str) -> str:
    if base.startswith("1000") and len(base) > 4 and not base[4:].isdigit():
        return "k" + base[4:]
    return base


def short_addr(a: str) -> str:
    return f"{a[:6]}…{a[-4:]}"


def qualify(rows: list, c: dict) -> list[dict]:
    picked = []
    for row in rows:
        try:
            av = float(row["accountValue"])
            perf = {wnd: {k: float(v) for k, v in d.items()} for wnd, d in row["windowPerformances"]}
        except Exception:
            continue
        m, wk, al = perf.get("month"), perf.get("week"), perf.get("allTime")
        if av < c["min_account_value"] or not (m and wk and al):
            continue
        if m["pnl"] <= 0 or wk["pnl"] <= 0 or al["pnl"] <= 0:
            continue
        if m["roi"] < c["min_roi_month"] or wk["vlm"] <= 0:
            continue
        if m["vlm"] / av > c["max_month_turnover"]:
            continue                      # market maker / HFT, impossible to copy
        picked.append({"address": row["ethAddress"].lower(), "name": row.get("displayName") or "",
                       "account": av, "pnl_month": m["pnl"], "roi_month": m["roi"],
                       "pnl_week": wk["pnl"], "roi_week": wk["roi"],
                       "pnl_all": al["pnl"], "roi_all": al["roi"]})
    key = "roi_month" if c.get("rank_by") == "roi_month" else "pnl_month"
    picked.sort(key=lambda x: x[key], reverse=True)
    return picked


def fetch_qualified(c: dict) -> tuple[int, list[dict]]:
    """Runs in a short-lived child process: the 40 MB leaderboard is parsed
    there, so its memory is returned to the system when the child exits."""
    r = requests.get(LEADERBOARD_URL, timeout=120)
    r.raise_for_status()
    picked = qualify(r.json().get("leaderboardRows", []), c)
    return len(picked), picked[: c["top_wallets"]]


class CopyTrader:
    def __init__(self, engine):
        self.e = engine
        self.http = requests.Session()
        self.wallets: list[dict] = []
        self.snap: dict[str, dict] = {}       # address -> {coin: position}
        self.last_refresh = 0.0
        self.last_poll = None
        self.error = None
        self.isolate = True          # parse the big leaderboard in a child process
        self.last_attempt = 0.0

    @property
    def c(self) -> dict:
        return self.e.cfg["copy"]

    def ready(self) -> bool:
        return bool(self.snap)

    # ---------- wallet selection ----------
    def refresh(self, force: bool = False, sticky: set | None = None):
        c = self.c
        due = time.time() - self.last_refresh > c["refresh_hours"] * 3600
        manual = [a.lower() for a in c.get("manual_wallets") or []]
        retry_ok = time.time() - self.last_attempt > 600      # after a failure, retry every 10 min
        if not (force or (due and retry_ok) or (not self.wallets_top() and retry_ok)):
            self._merge(self.wallets_top(), manual, sticky)
            return
        self.last_attempt = time.time()
        try:
            n = top = None
            if self.isolate:
                try:
                    with ProcessPoolExecutor(max_workers=1, mp_context=mp.get_context("spawn")) as pool:
                        n, top = pool.submit(fetch_qualified, dict(c)).result(timeout=300)
                except Exception as e:
                    log.warning("leaderboard child process failed (%s), parsing in-process", type(e).__name__)
            if top is None:
                r = self.http.get(LEADERBOARD_URL, timeout=120)
                r.raise_for_status()
                picked = qualify(r.json().get("leaderboardRows", []), c)
                n, top = len(picked), picked[: c["top_wallets"]]
            self._top = top
            self.last_refresh = time.time()
            self.error = None
            log.info("leaderboard: %d wallets qualify, tracking top %d", n, len(top))
        except Exception as e:
            self.error = f"leaderboard: {type(e).__name__}"
            log.warning("leaderboard refresh failed: %s", e)
        self._merge(self.wallets_top(), manual, sticky)

    def wallets_top(self) -> list[dict]:
        return getattr(self, "_top", [])

    def _merge(self, top, manual, sticky):
        out, seen = [], set()
        for a in manual:
            if a not in seen:
                prev = next((w for w in top if w["address"] == a), {})
                out.append({**prev, "address": a, "manual": True, "name": prev.get("name") or "يدوي"})
                seen.add(a)
        for w in top:
            if w["address"] not in seen:
                out.append(w)
                seen.add(w["address"])
        for a in sticky or ():
            if a not in seen:          # keep watching leaders of trades we still hold
                out.append({"address": a, "name": "متابَع لصفقة مفتوحة", "sticky": True})
                seen.add(a)
        self.wallets = out
        for a in list(self.snap):
            if a not in seen:
                del self.snap[a]

    # ---------- positions ----------
    def fetch_state(self, addr: str):
        r = self.http.post(INFO_URL, json={"type": "clearinghouseState", "user": addr}, timeout=15)
        r.raise_for_status()
        d = r.json()
        av = float((d.get("marginSummary") or {}).get("accountValue") or 0)
        pos = {}
        for ap in d.get("assetPositions") or []:
            p = ap.get("position") or {}
            coin, szi = p.get("coin"), float(p.get("szi") or 0)
            if not coin or szi == 0 or ":" in coin:
                continue
            value = abs(float(p.get("positionValue") or 0))
            pos[coin] = {"side": "long" if szi > 0 else "short", "size": abs(szi),
                         "entry": float(p.get("entryPx") or 0), "value": value,
                         "pct": value / av if av > 0 else 0,
                         "lev": (p.get("leverage") or {}).get("value")}
        return av, pos

    def poll(self) -> list[dict]:
        events = []
        for w in list(self.wallets):
            addr = w["address"]
            try:
                av, pos = self.fetch_state(addr)
            except Exception as e:
                log.debug("poll %s: %s", addr, e)
                continue
            w["account"] = av
            prev = self.snap.get(addr)
            self.snap[addr] = pos
            if prev is None:
                continue                     # first look = baseline, don't copy old trades
            for coin, p in pos.items():
                q = prev.get(coin)
                if q is None or q["side"] != p["side"]:
                    events.append({"type": "open", "wallet": addr, "coin": coin, **p})
            for coin, q in prev.items():
                if coin not in pos or pos[coin]["side"] != q["side"]:
                    events.append({"type": "close", "wallet": addr, "coin": coin, "side": q["side"]})
            time.sleep(0.05)
        self.last_poll = time.time()
        return events

    def holders(self, coin: str, side: str, among=None) -> list[str]:
        min_pct = self.c["min_position_pct"]
        out = []
        for addr, pos in self.snap.items():
            if among is not None and addr not in among:
                continue
            p = pos.get(coin)
            if p and p["side"] == side and p["pct"] >= min_pct:
                out.append(addr)
        return out

    def bias(self, coin: str) -> tuple[int, int] | None:
        if not self.snap:
            return None
        return len(self.holders(coin, "long")), len(self.holders(coin, "short"))
