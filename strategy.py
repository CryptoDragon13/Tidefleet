"""Analysis engine v2: multi-timeframe, multi-factor scoring.

Every coin gets a LONG score and a SHORT score from 0 to 100. Each factor below
adds its weight (config: strategy.weights) when it agrees with that side:

  trend          4h trend (EMA 50/200)            - also a hard filter
  ema_stack      1h EMA20 > EMA50 and price above them
  momentum       MACD histogram growing in that direction
  rsi            RSI in a healthy zone (not overbought / oversold)
  adx            trend strong (ADX) AND pointing that way (+DI / -DI)
  volume         volume spike on a candle in that direction
  breakout       close beyond the last 20 candles' high / low
  squeeze        Bollinger squeeze just released in that direction
  btc_regime     Bitcoin's 4h trend (alts follow BTC)
  rel_strength   coin stronger / weaker than BTC over 24h
  open_interest  open interest rising with the move (new money entering)
  smart_money    the most profitable Hyperliquid wallets hold that side

Penalties: chasing an over-extended move, crowded funding, smart money on the
other side. Factors whose data is missing are left out of the total, so the
score stays a percentage. Only CLOSED candles are used (no lookahead).
"""
import numpy as np
import pandas as pd

import indicators as ta

FACTORS = {
    "trend": "ترند فريم 4 ساعات",
    "ema_stack": "ترتيب المتوسطات (EMA 20/50)",
    "momentum": "زخم MACD",
    "rsi": "RSI في منطقة صحية",
    "adx": "قوة واتجاه الترند (ADX/DI)",
    "volume": "فوليوم قوي في نفس الاتجاه",
    "breakout": "اختراق آخر 20 شمعة",
    "squeeze": "خروج من انضغاط بولينجر",
    "btc_regime": "اتجاه البيتكوين",
    "rel_strength": "قوة نسبية مقابل BTC",
    "open_interest": "Open Interest بيأكد الحركة",
    "smart_money": "المحافظ الأكثر ربحًا في نفس الاتجاه",
}


def trend_flags(frame: pd.DataFrame):
    e50 = ta.ema(frame["close"], 50)
    e200 = ta.ema(frame["close"], 200)
    up = (frame["close"] > e200) & (e50 > e200)
    down = (frame["close"] < e200) & (e50 < e200)
    return up, down


def align_closed(index: pd.Index, frame: pd.DataFrame, minutes: int, cols: dict) -> pd.DataFrame:
    """Put higher-timeframe values on a lower-timeframe index.
    A higher-timeframe candle is only known once it has CLOSED."""
    right = pd.DataFrame(cols, index=frame.index)
    right["avail_at"] = (pd.DatetimeIndex(frame.index) + pd.Timedelta(minutes=minutes)).as_unit("ns")
    left = pd.DataFrame({"t": pd.DatetimeIndex(index).as_unit("ns")})
    m = pd.merge_asof(left, right.sort_values("avail_at").reset_index(drop=True),
                      left_on="t", right_on="avail_at", direction="backward")
    m.index = index
    return m


def _ser(x, index) -> pd.Series:
    if isinstance(x, pd.Series):
        return x.reindex(index).astype(float).fillna(0.0)
    return pd.Series(float(x), index=index)


def score_frame(ltf: pd.DataFrame, htf: pd.DataFrame, cfg: dict, htf_minutes: int,
                ctx: dict | None = None, hard_filter: bool = True) -> pd.DataFrame:
    """ctx (all optional): funding (float), btc_up/btc_down (bool or Series),
    rs (float or Series), oi_change (float), smart ((long_n, short_n))."""
    s = cfg["strategy"]
    w = s["weights"]
    ctx = ctx or {}
    df = ltf.copy()
    c = df["close"]
    df["ema20"] = ta.ema(c, 20)
    df["ema50"] = ta.ema(c, 50)
    df["rsi"] = ta.rsi(c, 14)
    _, _, df["macd_hist"] = ta.macd(c)
    df["atr"] = ta.atr(df, 14)
    df["adx"], df["pdi"], df["mdi"] = ta.dmi(df, 14)
    df["vol_z"] = ta.zscore(df["volume"], 50)
    bbw = ta.bollinger_width(c)
    df["squeeze"] = bbw < bbw.rolling(100).quantile(0.2)
    lb = s["breakout_lookback"]
    df["hh"] = df["high"].shift(1).rolling(lb).max()
    df["ll"] = df["low"].shift(1).rolling(lb).min()

    up, down = trend_flags(htf)
    m = align_closed(df.index, htf, htf_minutes, {"up": up, "down": down})
    df["htf_up"] = m["up"].eq(True).values
    df["htf_down"] = m["down"].eq(True).values

    L, S = {}, {}
    L["trend"], S["trend"] = df["htf_up"].astype(float), df["htf_down"].astype(float)
    L["ema_stack"] = ((c > df["ema20"]) & (df["ema20"] > df["ema50"])).astype(float)
    S["ema_stack"] = ((c < df["ema20"]) & (df["ema20"] < df["ema50"])).astype(float)
    h = df["macd_hist"]
    L["momentum"] = ((h > 0) & (h > h.shift())).astype(float)
    S["momentum"] = ((h < 0) & (h < h.shift())).astype(float)
    L["rsi"] = df["rsi"].between(*s["rsi_long"]).astype(float)
    S["rsi"] = df["rsi"].between(*s["rsi_short"]).astype(float)
    strong = df["adx"] >= s["min_adx"]
    L["adx"] = (strong & (df["pdi"] > df["mdi"])).astype(float)
    S["adx"] = (strong & (df["mdi"] > df["pdi"])).astype(float)
    vol = df["vol_z"].fillna(0).clip(0, 3) / 3
    L["volume"] = vol * (c > df["open"])
    S["volume"] = vol * (c < df["open"])
    L["breakout"] = (c > df["hh"]).astype(float)
    S["breakout"] = (c < df["ll"]).astype(float)
    release = df["squeeze"].shift(1).eq(True) & ~df["squeeze"]
    L["squeeze"] = (release & (c > df["ema20"])).astype(float)
    S["squeeze"] = (release & (c < df["ema20"])).astype(float)

    if ctx.get("btc_up") is not None:
        bu, bd = _ser(ctx["btc_up"], df.index), _ser(ctx["btc_down"], df.index)
        L["btc_regime"] = bu + (1 - bu - bd) * 0.5
        S["btc_regime"] = bd + (1 - bu - bd) * 0.5
    if ctx.get("rs") is not None:
        rs = _ser(ctx["rs"], df.index)
        L["rel_strength"] = (rs > 0).astype(float)
        S["rel_strength"] = (rs < 0).astype(float)
    if ctx.get("oi_change") is not None:
        oi_up = float(ctx["oi_change"]) > s["oi_min_change"]
        pc = c.pct_change(s["oi_hours"])
        L["open_interest"] = ((pc > 0) & oi_up).astype(float)
        S["open_interest"] = ((pc < 0) & oi_up).astype(float)
    smart = ctx.get("smart")
    if smart is not None:
        ln, sn = smart
        need = s["smart_min_wallets"]
        L["smart_money"] = _ser(1.0 if ln >= need and ln > sn else 0.0, df.index)
        S["smart_money"] = _ser(1.0 if sn >= need and sn > ln else 0.0, df.index)

    total = sum(w[k] for k in L)
    df["long_score"] = 100 * sum(w[k] * L[k] for k in L) / total
    df["short_score"] = 100 * sum(w[k] * S[k] for k in S) / total
    for k in L:
        df["L_" + k] = L[k]
        df["S_" + k] = S[k]

    # penalties
    df["ext"] = (c - df["ema20"]) / df["atr"].replace(0, np.nan)
    df["pen_long"] = 0.0
    df["pen_short"] = 0.0
    df.loc[df["ext"] > s["max_extension_atr"], "pen_long"] += s["extension_penalty"]
    df.loc[df["ext"] < -s["max_extension_atr"], "pen_short"] += s["extension_penalty"]
    f = ctx.get("funding")
    if f is not None:
        if f > s["funding_extreme"]:
            df["pen_long"] += s["funding_penalty"]
        elif f < -s["funding_extreme"]:
            df["pen_short"] += s["funding_penalty"]
    if smart is not None:
        ln, sn = smart
        need = s["smart_min_wallets"]
        if sn >= need and sn > ln:
            df["pen_long"] += s["smart_opposite_penalty"]
        if ln >= need and ln > sn:
            df["pen_short"] += s["smart_opposite_penalty"]
    df["long_score"] = (df["long_score"] - df["pen_long"]).clip(lower=0)
    df["short_score"] = (df["short_score"] - df["pen_short"]).clip(lower=0)

    # hard filter: never trade against the 4h trend
    if hard_filter and s.get("require_htf_trend", True):
        df.loc[~df["htf_up"], "long_score"] = 0
        df.loc[~df["htf_down"], "short_score"] = 0
    return df


def make_signal(row: pd.Series, cfg: dict, force_side: str | None = None,
                min_score: float | None = None) -> dict | None:
    s, r = cfg["strategy"], cfg["risk"]
    if force_side:
        side = force_side
    else:
        thr = s["min_score"] if min_score is None else min_score
        if row["long_score"] >= thr and row["long_score"] >= row["short_score"]:
            side = "long"
        elif row["short_score"] >= thr:
            side = "short"
        else:
            return None
    atr = float(row["atr"])
    entry = float(row["close"])
    if not np.isfinite(atr) or atr <= 0 or entry <= 0:
        return None
    dist = atr * r["sl_atr_mult"]
    if dist / entry > r["max_sl_pct"]:      # too volatile for our stop rules
        return None
    if side == "long":
        sl, tp = entry - dist, entry + dist * r["reward_risk"]
    else:
        sl, tp = entry + dist, entry - dist * r["reward_risk"]
    prefix = "L_" if side == "long" else "S_"
    passed = [k for k in FACTORS if prefix + k in row.index and row[prefix + k] >= 0.5]
    return {"side": side, "entry": entry, "sl": sl, "tp": tp,
            "score": float(row["long_score"] if side == "long" else row["short_score"]),
            "rsi": float(row["rsi"]), "adx": float(row["adx"]), "factors": passed}
