"""Exchange access through ccxt.

Market       public market data (prices, candles, funding, open interest)
PaperBroker  simulated account on real prices, state in Supabase
LiveBroker   real orders on the testnet/demo or the live account
"""
import logging
import time

import pandas as pd

import storage

log = logging.getLogger("exchange")

try:
    import ccxt
except ImportError:  # pragma: no cover
    ccxt = None

SUPPORTED = {"binance": "Binance", "bybit": "Bybit", "okx": "OKX", "bitget": "Bitget",
             "hyperliquid": "Hyperliquid"}
NEEDS_PASSWORD = {"okx", "bitget"}
QUOTE = {"hyperliquid": "USDC"}          # settlement currency per venue (default USDT)
NEEDS_PRICE = {"hyperliquid"}            # market orders need a reference price (slippage cap)
TRADFI_TYPES = {"EQUITY", "COMMODITY", "INDEX", "PREMARKET", "FX", "FOREX", "ETF", "BOND", "STOCK"}
ENV_LABEL = {"paper": "ورقي", "testnet": "تجريبي", "live": "حقيقي"}


def make_ccxt(exchange_id: str, creds: dict | None = None, env: str = "live"):
    if ccxt is None:
        raise RuntimeError("ccxt is not installed")
    opts = {"enableRateLimit": True, "options": {"defaultType": "swap"}}
    if creds and exchange_id == "hyperliquid":
        # API (agent) wallet signs; account data is read from the MetaMask (master) address
        opts["walletAddress"] = creds["wallet"]
        opts["privateKey"] = creds["agent_key"]
    elif creds:
        opts["apiKey"] = creds["key"]
        opts["secret"] = creds["secret"]
        if creds.get("password"):
            opts["password"] = creds["password"]
    ex = getattr(ccxt, exchange_id)(opts)
    if env == "testnet":
        # Binance & Bybit moved their futures testnets to "Demo Trading"
        if exchange_id in ("binance", "bybit") and hasattr(ex, "enable_demo_trading"):
            ex.enable_demo_trading(True)
        else:
            ex.set_sandbox_mode(True)
    return ex


def is_tradfi(market: dict) -> bool:
    """Stock / commodity / index contracts (e.g. Binance TRADIFI_PERPETUAL like SOXL)."""
    info = market.get("info") or {}
    ct = str(info.get("contractType", "")).upper()
    ut = str(info.get("underlyingType", "")).upper()
    return "TRADIFI" in ct or ut in TRADFI_TYPES


class Market:
    def __init__(self, exchange_id: str):
        self.id = exchange_id
        self.quote = QUOTE.get(exchange_id, "USDT")
        self.ex = make_ccxt(exchange_id)
        self.ex.load_markets()
        self._uni_log = None

    def base(self, symbol: str) -> str:
        return symbol.split("/")[0]

    def symbol_for_base(self, base: str, quote: str | None = None) -> str | None:
        quote = quote or self.quote
        sym = f"{base}/{quote}:{quote}"
        m = self.ex.markets.get(sym)
        return sym if m and m.get("active", True) is not False else None

    def universe(self, cfg: dict) -> list[str]:
        u = cfg["universe"]
        quote = self.quote
        black = set(u["blacklist"]) | set(u.get("exclude_bases") or [])
        syms, tradfi = [], []
        for m in self.ex.markets.values():
            if not (m.get("swap") and m.get("linear") and m.get("quote") == quote):
                continue
            if m.get("active") is False or m.get("base") in black:
                continue
            if ":" in str(m.get("id")) or (m.get("info") or {}).get("dex"):
                continue                       # Hyperliquid builder-deployed (HIP-3) markets
            if u.get("crypto_only", True) and is_tradfi(m):
                tradfi.append(m["base"])
                continue
            onboard = (m.get("info") or {}).get("onboardDate")
            if onboard and u.get("min_listing_days") and \
                    self.ex.milliseconds() - int(onboard) < u["min_listing_days"] * 86_400_000:
                continue                       # too new: easy to manipulate, no history
            syms.append(m["symbol"])
        tickers = self.ex.fetch_tickers(syms)
        vol = lambda s: (tickers.get(s) or {}).get("quoteVolume") or 0
        min_vol = (u.get("min_volume_by_venue") or {}).get(self.id, u["min_24h_volume_usd"])
        ranked = [s for s in sorted(syms, key=vol, reverse=True) if vol(s) >= min_vol]
        out = ranked[: u["top_n_by_volume"]]
        sig = (len(out), len(tradfi))
        if sig != self._uni_log:
            log.info("universe: %d coins (excluded %d stock/commodity contracts)", *sig)
            self._uni_log = sig
        return out

    def ohlcv(self, symbol: str, tf: str, limit: int = 500) -> pd.DataFrame:
        if self.id == "hyperliquid":       # needs an explicit start time for the latest candles
            since = self.ex.milliseconds() - (limit + 1) * self.ex.parse_timeframe(tf) * 1000
            rows = self.ex.fetch_ohlcv(symbol, tf, since=since, limit=limit + 1)
        else:
            rows = self.ex.fetch_ohlcv(symbol, tf, limit=limit)
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
        df = df.set_index("ts")
        tf_ms = self.ex.parse_timeframe(tf) * 1000
        if len(df) and (df.index[-1].value // 10**6) + tf_ms > self.ex.milliseconds():
            df = df.iloc[:-1]                      # drop the still-forming candle
        return df

    def funding_rate(self, symbol: str) -> float | None:
        try:
            return float(self.ex.fetch_funding_rate(symbol).get("fundingRate"))
        except Exception:
            try:
                return float(self.ex.fetch_funding_rates([symbol])[symbol].get("fundingRate"))
            except Exception:
                return None

    def oi_change(self, symbol: str, hours: int = 8) -> float | None:
        try:
            rows = self.ex.fetch_open_interest_history(symbol, "1h", limit=hours + 1)
            vals = [float(r.get("openInterestValue") or r.get("openInterestAmount") or 0) for r in rows]
            vals = [v for v in vals if v > 0]
            return vals[-1] / vals[0] - 1 if len(vals) >= 2 else None
        except Exception:
            return None

    def last_prices(self, symbols: list[str]) -> dict:
        if not symbols:
            return {}
        try:
            t = self.ex.fetch_tickers(symbols)
            return {s: float(v["last"]) for s, v in t.items() if v.get("last")}
        except Exception:
            out = {}
            for s in symbols:
                try:
                    out[s] = float(self.ex.fetch_ticker(s)["last"])
                except Exception:
                    pass
            return out


class PaperBroker:
    """Simulated account using real prices."""
    KEY = "paper_account"
    env = "paper"

    @property
    def quote(self):
        return self.m.quote

    def __init__(self, engine, market: Market):
        self.e, self.m = engine, market
        self.fee = engine.cfg["backtest"]["fee_pct"]
        self.st = storage.get(self.KEY) or {
            "cash": engine.cfg["paper"]["starting_balance"], "positions": {}}

    def _save(self):
        storage.put(self.KEY, self.st)

    def _prices(self) -> dict:
        return self.m.last_prices(list(self.st["positions"]))

    def equity(self) -> float:
        prices = self._prices()
        eq = self.st["cash"]
        for sym, p in self.st["positions"].items():
            d = 1 if p["side"] == "long" else -1
            eq += d * (prices.get(sym, p["entry"]) - p["entry"]) * p["qty"]
        return eq

    def positions(self) -> dict:
        prices = self._prices()
        out = {}
        for sym, p in self.st["positions"].items():
            px = prices.get(sym, p["entry"])
            d = 1 if p["side"] == "long" else -1
            out[sym] = {**p, "price": px, "upnl": d * (px - p["entry"]) * p["qty"],
                        "source": p.get("source", "analysis"), "managed": True}
        return out

    def open(self, sym, side, qty, lev, sl, tp, source="analysis", leaders=None, setup=None) -> float:
        px = self.m.last_prices([sym]).get(sym)
        if not px:
            raise RuntimeError("مش قادر أجيب السعر")
        self.st["cash"] -= px * qty * self.fee
        self.st["positions"][sym] = {"side": side, "qty": qty, "entry": px, "lev": lev,
                                     "sl": sl, "tp": tp, "opened": time.time(),
                                     "source": source, "leaders": leaders or [], "setup": setup}
        self._save()
        return px

    def close(self, sym, reason="MANUAL", price=None) -> float | None:
        p = self.st["positions"].get(sym)
        if not p:
            return None
        px = price or self.m.last_prices([sym]).get(sym) or p["entry"]
        d = 1 if p["side"] == "long" else -1
        pnl = d * (px - p["entry"]) * p["qty"] - px * p["qty"] * self.fee
        self.st["cash"] += pnl
        del self.st["positions"][sym]
        self._save()
        risk_usd = abs(p["entry"] - p["sl"]) * p["qty"]
        storage.log_trade("paper", sym, p["side"], reason,
                          {"entry": p["entry"], "exit": px, "pnl": round(pnl, 4),
                           "R": round(pnl / risk_usd, 3) if risk_usd else None,
                           "source": p.get("source", "analysis"), "setup": p.get("setup")})
        return pnl

    def sync(self) -> list[str]:
        """Check stop loss / take profit on the latest prices."""
        msgs = []
        if not self.st["positions"]:
            return msgs
        prices = self._prices()
        for sym, p in list(self.st["positions"].items()):
            px = prices.get(sym)
            if px is None:
                continue
            long = p["side"] == "long"
            if (long and px <= p["sl"]) or (not long and px >= p["sl"]):
                pnl = self.close(sym, "SL", price=px)        # filled at the worse real price
                msgs.append(f"🛑 [ورقي] وقف خسارة {sym} | {pnl:+.2f} {self.quote}")
            elif (long and px >= p["tp"]) or (not long and px <= p["tp"]):
                pnl = self.close(sym, "TP", price=p["tp"])
                msgs.append(f"🎯 [ورقي] الهدف اتحقق {sym} | {pnl:+.2f} {self.quote}")
        return msgs


class LiveBroker:
    """Real orders (demo/testnet or live). Only manages trades the bot opened."""

    def __init__(self, engine, market: Market, env: str, creds: dict):
        self.e, self.m, self.env = engine, market, env
        self.xid = creds["exchange"]
        self.quote = QUOTE.get(self.xid, "USDT")
        self.ex = make_ccxt(self.xid, creds, env)
        self.ex.load_markets()
        self.key = f"live_meta:{env}"
        self.meta = storage.get(self.key) or {}
        try:
            self.ex.set_position_mode(False)        # one-way mode
        except Exception as e:
            log.info("position mode: %s", type(e).__name__)

    def _save(self):
        storage.put(self.key, self.meta)

    @property
    def label(self):
        return ENV_LABEL[self.env]

    def equity(self) -> float:
        bal = self.ex.fetch_balance()
        return float((bal.get("total") or {}).get(self.quote) or 0)

    def _exchange_positions(self) -> dict:
        out = {}
        for p in self.ex.fetch_positions():
            if float(p.get("contracts") or 0) != 0:
                out[p["symbol"]] = p
        return out

    def positions(self) -> dict:
        out = {}
        for sym, p in self._exchange_positions().items():
            cs = float(self.ex.market(sym).get("contractSize") or 1)
            meta = self.meta.get(sym, {})
            out[sym] = {"side": p.get("side") or meta.get("side"),
                        "qty": float(p["contracts"]) * cs,
                        "entry": float(p.get("entryPrice") or 0),
                        "price": float(p.get("markPrice") or 0),
                        "upnl": float(p.get("unrealizedPnl") or 0),
                        "lev": p.get("leverage") or meta.get("lev"),
                        "sl": meta.get("sl"), "tp": meta.get("tp"),
                        "source": meta.get("source", "manual"),
                        "leaders": meta.get("leaders", []),
                        "managed": sym in self.meta}
        return out

    def _cancel_all(self, sym):
        if self.ex.id == "binance":     # conditional (SL/TP) orders live in the Algo service
            try:
                self.ex.request("algoOpenOrders", "fapiPrivate", "DELETE",
                                {"symbol": self.ex.market(sym)["id"]})
            except Exception as e:
                log.debug("cancel algo orders %s: %s", sym, e)
        has = getattr(self.ex, "has", None) or {"cancelAllOrders": True}
        if not has.get("cancelAllOrders"):                   # e.g. Hyperliquid
            try:
                ids = [o["id"] for o in self.ex.fetch_open_orders(sym)]
                if ids:
                    self.ex.cancel_orders(ids, sym)
            except Exception as e:
                log.warning("cancel orders %s: %s", sym, e)
            return
        for params in ({}, {"trigger": True}, {"stop": True}):
            try:
                self.ex.cancel_all_orders(sym, params)
            except Exception:
                pass

    def _set_leverage(self, sym, lev):
        mm = self.e.cfg["risk"].get("margin_mode", "isolated")
        if self.xid == "hyperliquid":
            calls = [(self.ex.set_margin_mode, (mm, sym, {"leverage": lev})),
                     (self.ex.set_leverage, (lev, sym, {"marginMode": mm}))]
        else:
            calls = [(self.ex.set_margin_mode, (mm, sym)), (self.ex.set_leverage, (lev, sym))]
        for fn, args in calls:
            try:
                fn(*args)
            except Exception as e:
                log.info("%s %s: %s", fn.__name__, sym, type(e).__name__)

    def _binance_protect(self, sym, close_o, kind, trigger):
        """Binance USDⓈ-M moved STOP_MARKET / TAKE_PROFIT_MARKET to POST /fapi/v1/algoOrder.
        closePosition=true closes the whole position when triggered."""
        return self.ex.request("algoOrder", "fapiPrivate", "POST", {
            "algoType": "CONDITIONAL", "symbol": self.ex.market(sym)["id"],
            "side": close_o.upper(), "type": kind,
            "triggerPrice": self.ex.price_to_precision(sym, trigger),
            "closePosition": "true", "workingType": "MARK_PRICE"})

    def _protect(self, sym, close_o, amount, sl_p, tp_p):
        if self.xid == "hyperliquid":     # trigger market orders; price = slippage reference
            self.ex.create_order(sym, "market", close_o, amount, sl_p,
                                 {"stopLossPrice": sl_p, "reduceOnly": True})
            self.ex.create_order(sym, "market", close_o, amount, tp_p,
                                 {"takeProfitPrice": tp_p, "reduceOnly": True})
            return
        if self.ex.id == "binance":
            try:
                self._binance_protect(sym, close_o, "STOP_MARKET", sl_p)
                self._binance_protect(sym, close_o, "TAKE_PROFIT_MARKET", tp_p)
                return
            except Exception as e:
                log.warning("binance algo order failed (%s), trying unified order", e)
                self._cancel_all(sym)
        self.ex.create_order(sym, "market", close_o, amount, None,
                             {"stopLossPrice": sl_p, "reduceOnly": True})
        self.ex.create_order(sym, "market", close_o, amount, None,
                             {"takeProfitPrice": tp_p, "reduceOnly": True})

    def open(self, sym, side, qty, lev, sl, tp, source="analysis", leaders=None, setup=None) -> float:
        if sym not in self.ex.markets:
            raise RuntimeError("العملة دي مش موجودة على حسابك في المنصة")
        m = self.ex.market(sym)
        cs = float(m.get("contractSize") or 1)
        amount = float(self.ex.amount_to_precision(sym, qty / cs))
        limits = m.get("limits") or {}
        min_amt = (limits.get("amount") or {}).get("min")
        if amount <= 0 or (min_amt and amount < min_amt):
            raise RuntimeError("الكمية أصغر من الحد الأدنى للمنصة (زوّد الرصيد أو نسبة المخاطرة)")
        px = self.m.last_prices([sym]).get(sym) or 0
        if self.xid in NEEDS_PRICE and not px:
            raise RuntimeError("مش قادر أجيب السعر الحالي")
        min_cost = (limits.get("cost") or {}).get("min")
        if min_cost and px and amount * cs * px < min_cost:
            raise RuntimeError(f"قيمة الصفقة أقل من الحد الأدنى للمنصة ({min_cost} USDT)")
        self._set_leverage(sym, lev)
        sl_p = float(self.ex.price_to_precision(sym, sl))
        tp_p = float(self.ex.price_to_precision(sym, tp))
        side_o = "buy" if side == "long" else "sell"
        close_o = "sell" if side == "long" else "buy"
        order = self.ex.create_order(sym, "market", side_o, amount, px if self.xid in NEEDS_PRICE else None)
        try:   # stop loss and take profit live ON the exchange
            self._protect(sym, close_o, amount, sl_p, tp_p)
            if self.xid == "hyperliquid":
                time.sleep(1)
                if sym not in self._exchange_positions():
                    raise RuntimeError("الصفقة اختفت بعد حط الوقف")
        except Exception as e:
            log.error("SL/TP failed for %s: %s", sym, type(e).__name__)
            try:
                self._cancel_all(sym)
                if sym in self._exchange_positions():
                    self.ex.create_order(sym, "market", close_o, amount,
                                         self._ref_price(sym), {"reduceOnly": True})
            except Exception as e2:
                log.critical("could not close unprotected position %s: %s", sym, e2)
                raise RuntimeError(f"⚠️ الصفقة اتفتحت ووقف الخسارة ماتحطش ومقدرتش أقفلها! "
                                   f"اقفل {sym} بإيدك من المنصة فورًا") from e2
            raise RuntimeError(f"قفلت الصفقة فورًا لأن وقف الخسارة ماتحطش ({type(e).__name__})")
        fill = float(order.get("average") or order.get("price") or px)
        self.meta[sym] = {"side": side, "entry": fill, "sl": sl, "tp": tp, "lev": lev,
                          "qty": amount * cs, "source": source, "leaders": leaders or [],
                          "opened": time.time(), "setup": setup}
        self._save()
        return fill

    def _ref_price(self, sym):
        return (self.m.last_prices([sym]).get(sym) or None) if self.xid in NEEDS_PRICE else None

    def close(self, sym, reason="MANUAL", price=None) -> float | None:
        pos = self._exchange_positions().get(sym)
        self._cancel_all(sym)
        pnl = None
        if pos:
            side_o = "sell" if pos.get("side") == "long" else "buy"
            pnl = float(pos.get("unrealizedPnl") or 0)
            self.ex.create_order(sym, "market", side_o, float(pos["contracts"]),
                                 self._ref_price(sym), {"reduceOnly": True})
        meta = self.meta.pop(sym, None) or {}
        self._save()
        storage.log_trade(self.env, sym, meta.get("side") or (pos or {}).get("side", "?"), reason,
                          {"pnl": round(pnl, 4) if pnl is not None else None,
                           "R": self._r_multiple(meta, (pos or {}).get("markPrice")),
                           "source": meta.get("source", "manual"), "setup": meta.get("setup")})
        return pnl

    @staticmethod
    def _r_multiple(meta, exit_px):
        try:
            entry, sl = float(meta["entry"]), float(meta["sl"])
            d = 1 if meta["side"] == "long" else -1
            return round(d * (float(exit_px) - entry) / abs(entry - sl), 3)
        except Exception:
            return None

    def sync(self) -> list[str]:
        """Detect trades closed on the exchange (SL/TP hit) and enforce a backup stop."""
        msgs = []
        if not self.meta:
            return msgs
        live = self._exchange_positions()
        prices = self.m.last_prices(list(self.meta))
        slip = self.e.cfg["risk"].get("backup_stop_slippage", 0.003)
        for sym, meta in list(self.meta.items()):
            if sym not in live:
                self._cancel_all(sym)        # remove the leftover SL or TP order
                self.meta.pop(sym, None)
                self._save()
                px = prices.get(sym)
                long = meta["side"] == "long"
                rr = abs(meta["tp"] - meta["entry"]) / max(abs(meta["entry"] - meta["sl"]), 1e-12)
                if px and ((long and px >= meta["tp"] * 0.997) or (not long and px <= meta["tp"] * 1.003)):
                    r_est = rr                      # most likely the take profit
                elif px and ((long and px <= meta["sl"] * 1.003) or (not long and px >= meta["sl"] * 0.997)):
                    r_est = -1.0                    # most likely the stop loss
                else:
                    r_est = self._r_multiple(meta, px)
                storage.log_trade(self.env, sym, meta["side"], "CLOSED",
                                  {"source": meta.get("source"), "setup": meta.get("setup"),
                                   "R": round(r_est, 3) if r_est is not None else None, "estimated": True})
                msgs.append(f"🔔 [{self.label}] صفقة {sym} اتقفلت على المنصة (وقف أو هدف).")
                continue
            px = prices.get(sym)
            if px is None:
                continue
            long = meta["side"] == "long"
            if (long and px < meta["sl"] * (1 - slip)) or (not long and px > meta["sl"] * (1 + slip)):
                self.close(sym, "BACKUP_SL")
                msgs.append(f"⚠️ [{self.label}] قفلت {sym} بالحماية الاحتياطية: "
                            "السعر عدّى الوقف ووقف المنصة ماشتغلش.")
        return msgs
