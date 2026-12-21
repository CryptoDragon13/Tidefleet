"""Exchange access through ccxt, plus a paper-trading broker.

Modes (config: mode):
  paper   - real market data, simulated orders. No API keys needed. DEFAULT.
  testnet - real orders on the exchange's testnet (fake money). Needs testnet keys.
  live    - real money. Needs keys AND env var BOT_LIVE_CONFIRM=I_UNDERSTAND_THE_RISK.
API keys are read ONLY from environment variables, never from the config file.
"""
import logging
import os
import time

import pandas as pd

import storage

log = logging.getLogger("exchange")

try:
    import ccxt
except ImportError:  # pragma: no cover
    ccxt = None


class Exchange:
    def __init__(self, cfg: dict):
        if ccxt is None:
            raise SystemExit("ccxt is not installed: pip install -r requirements.txt")
        self.cfg = cfg
        self.mode = cfg["mode"]
        ex_id = cfg["exchange"]["id"]
        opts = {"enableRateLimit": True,
                "options": {"defaultType": cfg["exchange"].get("market_type", "swap")}}
        if self.mode in ("testnet", "live"):
            opts["apiKey"] = os.getenv("EXCHANGE_API_KEY")
            opts["secret"] = os.getenv("EXCHANGE_API_SECRET")
            if os.getenv("EXCHANGE_API_PASSWORD"):
                opts["password"] = os.getenv("EXCHANGE_API_PASSWORD")
            if not (opts["apiKey"] and opts["secret"]):
                raise SystemExit("Set EXCHANGE_API_KEY and EXCHANGE_API_SECRET env vars.")
        if self.mode == "live" and os.getenv("BOT_LIVE_CONFIRM") != "I_UNDERSTAND_THE_RISK":
            raise SystemExit("Live mode blocked. Set BOT_LIVE_CONFIRM=I_UNDERSTAND_THE_RISK to enable.")
        self.ex = getattr(ccxt, ex_id)(opts)
        if self.mode == "testnet":
            self.ex.set_sandbox_mode(True)
        self.ex.load_markets()

    # ---------- market data ----------
    def universe(self) -> list[str]:
        u = self.cfg["universe"]
        quote = u["quote"]
        syms = [m["symbol"] for m in self.ex.markets.values()
                if m.get("swap") and m.get("linear") and m.get("quote") == quote
                and m.get("active", True)]
        syms = [s for s in syms if s.split("/")[0] not in set(u["blacklist"])]
        tickers = self.ex.fetch_tickers(syms)
        ranked = sorted(syms, key=lambda s: (tickers.get(s) or {}).get("quoteVolume") or 0,
                        reverse=True)
        ranked = [s for s in ranked
                  if ((tickers.get(s) or {}).get("quoteVolume") or 0) >= u["min_24h_volume_usd"]]
        return ranked[: u["top_n_by_volume"]]

    def ohlcv(self, symbol: str, tf: str, limit: int = 500) -> pd.DataFrame:
        rows = self.ex.fetch_ohlcv(symbol, tf, limit=limit)
        df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
        df = df.set_index("ts")
        # drop the still-forming candle
        tf_ms = self.ex.parse_timeframe(tf) * 1000
        if len(df) and (df.index[-1].value // 10**6) + tf_ms > self.ex.milliseconds():
            df = df.iloc[:-1]
        return df

    def funding_rate(self, symbol: str) -> float | None:
        try:
            return float(self.ex.fetch_funding_rate(symbol).get("fundingRate"))
        except Exception:
            return None

    def last_price(self, symbol: str) -> float:
        return float(self.ex.fetch_ticker(symbol)["last"])

    # ---------- account / orders (testnet & live) ----------
    def equity(self) -> float:
        bal = self.ex.fetch_balance()
        q = self.cfg["universe"]["quote"]
        return float(bal.get("total", {}).get(q) or 0)

    def open_positions(self) -> dict:
        out = {}
        for p in self.ex.fetch_positions():
            if float(p.get("contracts") or 0) != 0:
                out[p["symbol"]] = p
        return out

    def open_trade(self, symbol: str, side: str, qty: float, lev: int, sl: float, tp: float):
        mm = self.cfg["risk"].get("margin_mode", "isolated")
        try:
            self.ex.set_margin_mode(mm, symbol)
        except Exception as e:
            log.debug("margin mode: %s", e)
        try:
            self.ex.set_leverage(lev, symbol)
        except Exception as e:
            log.warning("set_leverage failed for %s: %s", symbol, e)
        qty = float(self.ex.amount_to_precision(symbol, qty))
        sl = float(self.ex.price_to_precision(symbol, sl))
        tp = float(self.ex.price_to_precision(symbol, tp))
        order_side = "buy" if side == "long" else "sell"
        close_side = "sell" if side == "long" else "buy"
        params = {"stopLoss": {"triggerPrice": sl}, "takeProfit": {"triggerPrice": tp}}
        try:  # unified SL/TP attached to entry (Binance/Bybit/OKX/Bitget in ccxt)
            return self.ex.create_order(symbol, "market", order_side, qty, None, params)
        except Exception as e:
            log.warning("attached SL/TP not supported (%s), placing separate orders", e)
        order = self.ex.create_order(symbol, "market", order_side, qty)
        try:
            self.ex.create_order(symbol, "market", close_side, qty, None,
                                 {"stopLossPrice": sl, "reduceOnly": True})
            self.ex.create_order(symbol, "market", close_side, qty, None,
                                 {"takeProfitPrice": tp, "reduceOnly": True})
        except Exception as e:
            log.error("SL/TP placement FAILED for %s, closing position: %s", symbol, e)
            self.ex.create_order(symbol, "market", close_side, qty, None, {"reduceOnly": True})
            raise
        return order


class PaperBroker:
    """Simulated account using real prices. State kept in storage (Supabase on Railway)."""

    KEY = "paper_account"

    def __init__(self, cfg: dict, data: Exchange):
        self.cfg, self.data = cfg, data
        self.fee = cfg["backtest"]["fee_pct"]
        self.st = storage.get(self.KEY) or {
            "cash": cfg["paper"]["starting_balance"], "positions": {}}

    def _save(self):
        storage.put(self.KEY, self.st)

    def equity(self) -> float:
        eq = self.st["cash"]
        for sym, p in self.st["positions"].items():
            px = self.data.last_price(sym)
            d = 1 if p["side"] == "long" else -1
            eq += d * (px - p["entry"]) * p["qty"]
        return eq

    def open_positions(self) -> dict:
        return self.st["positions"]

    def open_trade(self, symbol, side, qty, lev, sl, tp):
        px = self.data.last_price(symbol)
        self.st["cash"] -= px * qty * self.fee
        self.st["positions"][symbol] = {"side": side, "qty": qty, "entry": px, "lev": lev,
                                        "sl": sl, "tp": tp, "opened": time.time()}
        self._save()

    def check_exits(self) -> list[str]:
        msgs = []
        for sym, p in list(self.st["positions"].items()):
            px = self.data.last_price(sym)
            long = p["side"] == "long"
            hit = None
            if (long and px <= p["sl"]) or (not long and px >= p["sl"]):
                hit, exit_px = "SL", p["sl"]
            elif (long and px >= p["tp"]) or (not long and px <= p["tp"]):
                hit, exit_px = "TP", p["tp"]
            if hit:
                d = 1 if long else -1
                pnl = d * (exit_px - p["entry"]) * p["qty"] - exit_px * p["qty"] * self.fee
                self.st["cash"] += pnl
                del self.st["positions"][sym]
                self._save()
                storage.log_trade("paper", sym, p["side"], hit,
                                  {"entry": p["entry"], "exit": exit_px, "pnl": round(pnl, 4)})
                msgs.append(f"[PAPER] {hit} {sym} {p['side']} PnL {pnl:+.2f} USDT")
        return msgs
