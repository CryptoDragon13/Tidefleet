"""Backtest the strategy on historical data before risking money.

  python backtest.py --symbols BTC/USDT:USDT ETH/USDT:USDT SOL/USDT:USDT --days 180
  python backtest.py --synthetic              (self-test, random data)
  From Telegram: 🧪 اختبار الاستراتيجية (runs quick() on the active venue)

Rules: signal on a closed candle, enter at the NEXT candle's open, fees + slippage on
both sides, if SL and TP are both touched in one candle we assume SL (conservative).
Included: every base factor except open interest / funding / smart money / Fear & Greed
(no long history), plus candles, chart patterns, structure, divergence, S/R room and the
range playbook.
"""
import argparse
import time

import numpy as np
import pandas as pd
import yaml

from strategy import align_closed, arrays, make_signal, price_action, score_frame, trend_flags

TF_MIN = {"15m": 15, "30m": 30, "1h": 60, "2h": 120, "4h": 240, "1d": 1440}


def fetch_history(ex, symbol, tf, days):
    """Page through candles with an existing ccxt instance."""
    tf_ms = ex.parse_timeframe(tf) * 1000
    since = ex.milliseconds() - days * 86_400_000
    rows = []
    while since < ex.milliseconds() - tf_ms:
        batch = ex.fetch_ohlcv(symbol, tf, since=since, limit=1000)
        if not batch:
            break
        rows += batch
        nxt = batch[-1][0] + tf_ms
        if nxt <= since:
            break
        since = nxt
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"]).drop_duplicates("ts")
    df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    df = df.set_index("ts").sort_index()
    return df[df.index.astype("int64") // 10**6 + tf_ms <= ex.milliseconds()]   # closed candles only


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


def run_symbol(ltf, htf, cfg, htf_min, ctx=None, symbol=""):
    s, b = cfg["strategy"], cfg["backtest"]
    df = score_frame(ltf, htf, cfg, htf_min, ctx)
    arr = arrays(df)
    cost = b["fee_pct"] + b["slippage_pct"]
    trades, pos = [], None
    o, h, l = arr["open"], arr["high"], arr["low"]
    ls, ss = df["long_score"].to_numpy(), df["short_score"].to_numpy()
    adx, rsi = arr["adx"], arr["rsi"]
    thr = s["min_score"]
    for i in range(250, len(df) - 1):
        if pos:
            long = pos["side"] == "long"
            hit_sl = l[i] <= pos["sl"] if long else h[i] >= pos["sl"]
            hit_tp = h[i] >= pos["tp"] if long else l[i] <= pos["tp"]
            if hit_sl or hit_tp:
                px = pos["sl"] if hit_sl else pos["tp"]
                d = 1 if long else -1
                rmult = (d * (px - pos["entry"]) - cost * (pos["entry"] + px)) / pos["risk"]
                trades.append({"time": df.index[i], "symbol": symbol, "side": pos["side"], "R": rmult,
                               "reason": "SL" if hit_sl else "TP", "setup": pos["setup"],
                               "playbook": pos["playbook"]})
                pos = None
            continue
        cand = max(ls[i], ss[i]) >= thr - 25 or (
            s.get("range_playbook", True) and adx[i] < 20 and (rsi[i] < 45 or rsi[i] > 55))
        if not cand:
            continue
        pa = price_action(df, i, cfg, arr)
        sig = make_signal(df.iloc[i], pa, cfg)
        if not sig:
            continue
        entry = o[i + 1]
        shift = entry - sig["entry"]
        sl, tp = sig["sl"] + shift, sig["tp"] + shift
        risk = abs(entry - sl)
        if risk <= 0:
            continue
        pos = {"side": sig["side"], "entry": entry, "sl": sl, "tp": tp, "risk": risk,
               "setup": sig["setup"], "playbook": sig["playbook"]}
    return trades


def summarize(all_trades, cfg) -> dict | None:
    if not all_trades:
        return None
    t = pd.DataFrame(all_trades).sort_values("time")
    risk = cfg["risk"]["risk_per_trade_pct"]
    eq = (1 + t["R"] * risk).cumprod()
    wins = t[t["R"] > 0]
    loss_sum = abs(t.loc[t["R"] <= 0, "R"].sum())
    by_setup = (t.groupby("setup")["R"].agg(["count", "mean", lambda x: (x > 0).mean()])
                .rename(columns={"<lambda_0>": "win"}).sort_values("count", ascending=False))
    return {"trades": len(t), "win": len(wins) / len(t), "avg_r": float(t["R"].mean()),
            "pf": float(wins["R"].sum() / loss_sum) if loss_sum else float("inf"),
            "ret": float(eq.iloc[-1] - 1), "dd": float((eq / eq.cummax() - 1).min()),
            "longs": int((t.side == "long").sum()), "shorts": int((t.side == "short").sum()),
            "by_setup": by_setup, "by_playbook": t.groupby("playbook")["R"].agg(["count", "mean"]),
            "frame": t}


def report(all_trades, cfg):
    sm = summarize(all_trades, cfg)
    if not sm:
        print("No trades. Try a lower min_score or more symbols/days.")
        return
    print(f"Trades:         {sm['trades']}")
    print(f"Win rate:       {sm['win']:.1%}")
    print(f"Avg R / trade:  {sm['avg_r']:+.3f}")
    print(f"Profit factor:  {sm['pf']:.2f}")
    print(f"Return:         {sm['ret']:+.1%}  (risking {cfg['risk']['risk_per_trade_pct']:.1%} per trade)")
    print(f"Max drawdown:   {sm['dd']:.1%}")
    print(f"Longs/Shorts:   {sm['longs']}/{sm['shorts']}")
    print("By setup:\n", sm["by_setup"].head(12).round(3).to_string())
    print("By playbook:\n", sm["by_playbook"].round(3).to_string())
    sm["frame"].to_csv("backtest_trades.csv", index=False)


def quick(cfg, market, symbols, days=120, log=None) -> dict | None:
    """Backtest on real candles of the active venue (used from Telegram)."""
    ex = market.ex
    s = cfg["strategy"]
    tf, htf = s["timeframe"], s["htf"]
    htf_min = TF_MIN[htf]
    btc = market.symbol_for_base("BTC")
    b1 = fetch_history(ex, btc, tf, days)
    b4 = fetch_history(ex, btc, htf, days + 60)
    trades = []
    for sym in symbols:
        t0 = time.time()
        l1 = b1 if sym == btc else fetch_history(ex, sym, tf, days)
        l4 = b4 if sym == btc else fetch_history(ex, sym, htf, days + 60)
        if len(l1) < 300 or len(l4) < 210:
            continue
        trades += run_symbol(l1, l4, cfg, htf_min, btc_ctx(l1, b1, b4, htf_min, is_btc=sym == btc), sym)
        if log:
            log(f"backtest {sym}: {len(l1)} candles, {time.time() - t0:.1f}s")
    return summarize(trades, cfg)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--symbols", nargs="*")
    ap.add_argument("--days", type=int, default=180)
    ap.add_argument("--synthetic", action="store_true")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(a.config))
    htf_min = TF_MIN[cfg["strategy"]["htf"]]
    if a.synthetic:
        b1, b4 = synthetic(seed=99)
        trades = []
        for seed in range(5):
            ltf, hdf = synthetic(seed=seed)
            trades += run_symbol(ltf, hdf, cfg, htf_min, btc_ctx(ltf, b1, b4, htf_min), f"SYN{seed}")
        return report(trades, cfg)
    from exchange import Market
    m = Market(cfg["exchange"]["id"])
    sm = quick(cfg, m, a.symbols or [m.symbol_for_base(x) for x in ("BTC", "ETH", "SOL")], a.days, print)
    report(sm["frame"].to_dict("records") if sm else [], cfg)


if __name__ == "__main__":
    main()
