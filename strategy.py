"""Multi-timeframe scoring strategy.

Each coin gets a LONG score and a SHORT score from 0 to 100, built from:
  trend (higher timeframe), momentum, trend strength, volume, breakout,
  volatility squeeze release, and funding rate (crowding).
Only the last CLOSED candle is used, so there is no lookahead.
"""
import numpy as np
import pandas as pd

import indicators as ta


def _prep_htf(htf: pd.DataFrame, htf_minutes: int) -> pd.DataFrame:
    h = htf.copy()
    h["ema50"] = ta.ema(h["close"], 50)
    h["ema200"] = ta.ema(h["close"], 200)
    h["htf_up"] = (h["close"] > h["ema200"]) & (h["ema50"] > h["ema200"])
    h["htf_down"] = (h["close"] < h["ema200"]) & (h["ema50"] < h["ema200"])
    # a higher-timeframe candle is only known once it has CLOSED
    h["avail_at"] = h.index + pd.Timedelta(minutes=htf_minutes)
    return h[["avail_at", "htf_up", "htf_down"]]


def score_frame(ltf: pd.DataFrame, htf: pd.DataFrame, cfg: dict,
                htf_minutes: int, funding_rate: float | None = None) -> pd.DataFrame:
    s = cfg["strategy"]
    df = ltf.copy()
    df["ema20"] = ta.ema(df["close"], 20)
    df["ema50"] = ta.ema(df["close"], 50)
    df["rsi"] = ta.rsi(df["close"], 14)
    _, _, df["macd_hist"] = ta.macd(df["close"])
    df["atr"] = ta.atr(df, 14)
    df["adx"] = ta.adx(df, 14)
    df["vol_z"] = ta.zscore(df["volume"], 50)
    bbw = ta.bollinger_width(df["close"])
    df["squeeze"] = bbw < bbw.rolling(100).quantile(0.2)
    lb = s["breakout_lookback"]
    df["hh"] = df["high"].shift(1).rolling(lb).max()
    df["ll"] = df["low"].shift(1).rolling(lb).min()

    # align closed higher-timeframe trend onto lower timeframe
    h = _prep_htf(htf, htf_minutes)
    left = df.reset_index().rename(columns={df.index.name or "index": "ts"})
    left["close_at"] = left["ts"]
    merged = pd.merge_asof(left.sort_values("close_at"), h.sort_values("avail_at"),
                           left_on="close_at", right_on="avail_at", direction="backward")
    merged.index = df.index
    df["htf_up"] = merged["htf_up"].fillna(False).astype(bool).values
    df["htf_down"] = merged["htf_down"].fillna(False).astype(bool).values

    w = s["weights"]
    hist_up = (df["macd_hist"] > 0) & (df["macd_hist"] > df["macd_hist"].shift())
    hist_dn = (df["macd_hist"] < 0) & (df["macd_hist"] < df["macd_hist"].shift())
    strong = (df["adx"] >= s["min_adx"]).astype(float)
    vol = (df["vol_z"].fillna(0).clip(0, 3) / 3)
    sq_release = df["squeeze"].shift(1).fillna(False).astype(bool) & ~df["squeeze"]

    long_s = (
        w["trend"] * df["htf_up"]
        + w["ema_stack"] * ((df["close"] > df["ema20"]) & (df["ema20"] > df["ema50"]))
        + w["momentum"] * hist_up
        + w["rsi"] * df["rsi"].between(s["rsi_long"][0], s["rsi_long"][1])
        + w["adx"] * strong
        + w["volume"] * vol
        + w["breakout"] * (df["close"] > df["hh"])
        + w["squeeze"] * (sq_release & (df["close"] > df["ema20"]))
    )
    short_s = (
        w["trend"] * df["htf_down"]
        + w["ema_stack"] * ((df["close"] < df["ema20"]) & (df["ema20"] < df["ema50"]))
        + w["momentum"] * hist_dn
        + w["rsi"] * df["rsi"].between(s["rsi_short"][0], s["rsi_short"][1])
        + w["adx"] * strong
        + w["volume"] * vol
        + w["breakout"] * (df["close"] < df["ll"])
        + w["squeeze"] * (sq_release & (df["close"] < df["ema20"]))
    )
    total = sum(w.values())
    df["long_score"] = 100 * long_s / total
    df["short_score"] = 100 * short_s / total

    # crowded trades: very positive funding = longs crowded, penalise longs
    if funding_rate is not None:
        f = funding_rate
        lim = s["funding_extreme"]
        if f > lim:
            df["long_score"] -= s["funding_penalty"]
        elif f < -lim:
            df["short_score"] -= s["funding_penalty"]

    # hard filters: never trade against the higher-timeframe trend
    if s.get("require_htf_trend", True):
        df.loc[~df["htf_up"], "long_score"] = 0
        df.loc[~df["htf_down"], "short_score"] = 0
    return df


def make_signal(row: pd.Series, cfg: dict) -> dict | None:
    s = cfg["strategy"]
    r = cfg["risk"]
    thr = s["min_score"]
    side = None
    if row["long_score"] >= thr and row["long_score"] >= row["short_score"]:
        side = "long"
    elif row["short_score"] >= thr:
        side = "short"
    if side is None or not np.isfinite(row["atr"]) or row["atr"] <= 0:
        return None
    entry = float(row["close"])
    dist = float(row["atr"]) * r["sl_atr_mult"]
    if dist / entry > r["max_sl_pct"]:      # too volatile for our stop rules
        return None
    if side == "long":
        sl, tp = entry - dist, entry + dist * r["reward_risk"]
    else:
        sl, tp = entry + dist, entry - dist * r["reward_risk"]
    return {"side": side, "entry": entry, "sl": sl, "tp": tp,
            "score": float(max(row["long_score"], row["short_score"])),
            "rsi": float(row["rsi"]), "adx": float(row["adx"])}
