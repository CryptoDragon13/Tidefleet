"""Backtest the strategy on historical data before risking money.

  python backtest.py --symbols BTC/USDT:USDT ETH/USDT:USDT SOL/USDT:USDT --days 180
  python backtest.py --csv-dir data/          (files: SYMBOL_1h.csv, SYMBOL_4h.csv)
  python backtest.py --synthetic              (self-test, random data)

Rules: signal on a closed candle, enter at NEXT candle's open, fees + slippage
on both sides, if SL and TP are both touched in one candle we assume SL (conservative).
BTC trend and relative strength are included. Open interest, funding and the
smart-money factor have no long history, so they are left out here (live only).
"""
import argparse
import glob
import os

import numpy as np
import pandas as pd
import yaml

from strategy import align_closed, score_frame, trend_flags

TF_MIN = {"15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "1d": 1440}


def fetch_history(symbol, tf, days, cfg):
    import ccxt
    ex = getattr(ccxt, cfg["exchange"]["id"])({"enableRateLimit": True,
                                               "options": {"defaultType": "swap"}})
    since = ex.milliseconds() - days * 86_400_000
    rows = []
    while True:
        batch = ex.fetch_ohlcv(symbol, tf, since=since, limit=1000)
        if not batch:
            break
        rows += batch
        since = batch[-1][0] + 1
        if len(batch) < 2 or since >= ex.milliseconds():
            break
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df = df.drop_duplicates("ts")
    df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    return df.set_index("ts").iloc[:-1]


def synthetic(n_hours=6000, seed=0):
    rng = np.random.default_rng(seed)
    regime = np.repeat(rng.normal(0, 0.0015, n_hours // 300 + 1), 300)[:n_hours]
    r = regime + rng.normal(0, 0.01, n_hours)
    close = 100 * np.exp(np.cumsum(r))
    idx = pd.date_range("2025-01-01", periods=n_hours, freq="h", tz="UTC")
    op = np.r_[close[0], close[:-1]]
    hi = np.maximum(op, close) * (1 + rng.uniform(0, 0.006, n_hours))
    lo = np.minimum(op, close) * (1 - rng.uniform(0, 0.006, n_hours))
    vol = rng.lognormal(10, 0.5, n_hours) * (1 + 5 * np.abs(r))
    ltf = pd.DataFrame({"open": op, "high": hi, "low": lo, "close": close, "volume": vol}, idx)
    htf = ltf.resample("4h").agg({"open": "first", "high": "max", "low": "min",
                                  "close": "last", "volume": "sum"}).dropna()
    return ltf, htf


def btc_ctx(ltf, btc_ltf, btc_htf, htf_min, is_btc=False):
    if btc_ltf is None or btc_htf is None:
        return None
    up, down = trend_flags(btc_htf)
    m = align_closed(ltf.index, btc_htf, htf_min, {"up": up, "down": down})
    ctx = {"btc_up": m["up"].eq(True).astype(float), "btc_down": m["down"].eq(True).astype(float)}
    if not is_btc:
        bclose = btc_ltf["close"].reindex(ltf.index).ffill()
        ctx["rs"] = (ltf["close"].pct_change(24) - bclose.pct_change(24)).fillna(0)
    return ctx


def run_symbol(ltf, htf, cfg, htf_min, ctx=None):
    s, r, b = cfg["strategy"], cfg["risk"], cfg["backtest"]
    df = score_frame(ltf, htf, cfg, htf_min, ctx)
    cost = b["fee_pct"] + b["slippage_pct"]
    trades, pos = [], None
    o, h, l = df["open"].values, df["high"].values, df["low"].values
    ls, ss, atr = df["long_score"].values, df["short_score"].values, df["atr"].values
    for i in range(250, len(df) - 1):
        if pos:
            long = pos["side"] == "long"
            hit_sl = l[i] <= pos["sl"] if long else h[i] >= pos["sl"]
            hit_tp = h[i] >= pos["tp"] if long else l[i] <= pos["tp"]
            if hit_sl or hit_tp:
                px = pos["sl"] if hit_sl else pos["tp"]
                d = 1 if long else -1
                rmult = (d * (px - pos["entry"]) - cost * (pos["entry"] + px)) / pos["risk"]
                trades.append({"time": df.index[i], "side": pos["side"], "R": rmult,
                               "reason": "SL" if hit_sl else "TP"})
                pos = None
            continue
        side = None
        if ls[i] >= s["min_score"] and ls[i] >= ss[i]:
            side = "long"
        elif ss[i] >= s["min_score"]:
            side = "short"
        if not side or not np.isfinite(atr[i]):
            continue
        entry = o[i + 1]
        dist = atr[i] * r["sl_atr_mult"]
        if dist / entry > r["max_sl_pct"]:
            continue
        sl = entry - dist if side == "long" else entry + dist
        tp = entry + dist * r["reward_risk"] if side == "long" else entry - dist * r["reward_risk"]
        pos = {"side": side, "entry": entry, "sl": sl, "tp": tp, "risk": dist}
    return trades


def report(all_trades, cfg):
    if not all_trades:
        print("No trades. Try a lower min_score or more symbols/days.")
        return
    t = pd.DataFrame(all_trades).sort_values("time")
    risk = cfg["risk"]["risk_per_trade_pct"]
    eq = (1 + t["R"] * risk).cumprod()
    dd = (eq / eq.cummax() - 1).min()
    wins = t[t["R"] > 0]
    pf = wins["R"].sum() / abs(t.loc[t["R"] <= 0, "R"].sum() or np.nan)
    print(f"Trades:         {len(t)}")
    print(f"Win rate:       {len(wins)/len(t):.1%}")
    print(f"Avg R / trade:  {t['R'].mean():+.3f}")
    print(f"Profit factor:  {pf:.2f}")
    print(f"Return:         {eq.iloc[-1]-1:+.1%}  (risking {risk:.1%} per trade)")
    print(f"Max drawdown:   {dd:.1%}")
    print(f"Longs/Shorts:   {(t.side=='long').sum()}/{(t.side=='short').sum()}")
    t.to_csv("backtest_trades.csv", index=False)
    print("Saved trades to backtest_trades.csv")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--symbols", nargs="*")
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--csv-dir")
    ap.add_argument("--synthetic", action="store_true")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(a.config))
    tf, htf = cfg["strategy"]["timeframe"], cfg["strategy"]["htf"]
    htf_min = TF_MIN[htf]
    trades = []
    if a.synthetic:
        b1, b4 = synthetic(seed=99)
        for seed in range(5):
            ltf, hdf = synthetic(seed=seed)
            trades += run_symbol(ltf, hdf, cfg, htf_min, btc_ctx(ltf, b1, b4, htf_min))
    elif a.csv_dir:
        for f in glob.glob(os.path.join(a.csv_dir, f"*_{tf}.csv")):
            base = f[: -len(f"_{tf}.csv")]
            rd = lambda p: pd.read_csv(p, parse_dates=["ts"], index_col="ts")
            trades += run_symbol(rd(f), rd(f"{base}_{htf}.csv"), cfg, htf_min)
    else:
        print("fetching BTC/USDT:USDT (market context)")
        b1 = fetch_history("BTC/USDT:USDT", tf, a.days, cfg)
        b4 = fetch_history("BTC/USDT:USDT", htf, a.days + 40, cfg)
        for sym in a.symbols or ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT"]:
            print("fetching", sym)
            l1 = b1 if sym.startswith("BTC/") else fetch_history(sym, tf, a.days, cfg)
            l4 = b4 if sym.startswith("BTC/") else fetch_history(sym, htf, a.days + 40, cfg)
            trades += run_symbol(l1, l4, cfg, htf_min,
                                 btc_ctx(l1, b1, b4, htf_min, is_btc=sym.startswith("BTC/")))
    report(trades, cfg)


if __name__ == "__main__":
    main()
