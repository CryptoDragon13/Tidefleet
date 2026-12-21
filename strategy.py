"""Analysis engine v3: confluence of trend, momentum, volume, price action and context.

Score per side (0-100) = weighted % of the BASE factors that agree
                         + price-action BONUSES  - PENALTIES
Base factors (strategy.weights):
  trend          4h trend (EMA 50/200)                      hard filter for trend trades
  daily_trend    daily EMA50 direction (Murphy: trade with the bigger trend)
  ema_stack      1h EMA20 > EMA50 and price above them
  momentum       MACD histogram growing that way
  rsi            RSI in a healthy zone
  adx            trend strong and pointing that way (+DI / -DI)
  elder_impulse  Elder's Impulse: EMA13 slope and MACD-histogram slope agree
  volume         volume spike on a candle in that direction
  obv            On-Balance Volume trending the same way (volume confirms price)
  breakout       close beyond the last 20 candles' high / low
  squeeze        Bollinger squeeze just released that way
  btc_regime     Bitcoin's 4h trend
  rel_strength   coin stronger / weaker than BTC over 24h
  open_interest  open interest rising with the move
  smart_money    the most profitable Hyperliquid wallets hold that side
Bonuses (strategy.bonus): Japanese candle at the right place, confirmed chart pattern,
pullback entry in a trend (Elder / Brooks), strong signal bar (Brooks), RSI divergence,
market structure with you, break of structure, room to the target.
Penalties (strategy.penalty): over-extension, crowded funding, smart money against,
divergence against, failed breakout trap (Brooks), support/resistance blocking the way,
extreme Fear & Greed (Graham's "Mr. Market"), structure against.
Elder's rule: never buy when the Impulse is red, never short when it is green.
"""
import numpy as np
import pandas as pd

import indicators as ta
import patterns as P

FACTORS = {
    "trend": "ترند فريم 4 ساعات", "daily_trend": "الترند اليومي",
    "ema_stack": "ترتيب المتوسطات (EMA 20/50)", "momentum": "زخم MACD",
    "rsi": "RSI في منطقة صحية", "adx": "قوة واتجاه الترند (ADX/DI)",
    "elder_impulse": "نظام الدفع لـ Elder", "volume": "فوليوم قوي في نفس الاتجاه",
    "obv": "OBV بيأكد (الفوليوم ورا السعر)", "breakout": "اختراق آخر 20 شمعة",
    "squeeze": "خروج من انضغاط بولينجر", "btc_regime": "اتجاه البيتكوين",
    "rel_strength": "قوة نسبية مقابل BTC", "open_interest": "Open Interest بيأكد الحركة",
    "smart_money": "المحافظ الأكثر ربحًا في نفس الاتجاه",
}
BONUS_NAMES = {
    "candle": "شمعة يابانية في مكانها", "chart_pattern": "نموذج فني مؤكد",
    "pullback": "دخول بعد تصحيح في ترند", "signal_bar": "شمعة إشارة قوية",
    "divergence": "دايفرجنس RSI معاك", "structure": "هيكل السوق معاك (قمم وقيعان)",
    "bos": "كسر هيكل السوق", "room": "مساحة كفاية للهدف",
}
PENALTY_NAMES = {
    "extension": "السعر بعيد قوي عن المتوسط (دخول متأخر)", "funding": "التمويل عالي (صفقة مزدحمة)",
    "smart_opposite": "المحافظ الكبيرة عكسك", "divergence": "دايفرجنس RSI ضدك",
    "failed_breakout": "اختراق فاشل (فخ)", "blocked": "دعم/مقاومة قريب بيسد الطريق",
    "fear_greed": "السوق في طمع أو خوف شديد", "structure_against": "هيكل السوق عكسك",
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
    """Vectorized base score + vectorized bonuses/penalties for every candle.
    ctx (optional): funding, btc_up/btc_down, rs, oi_change, smart, fng."""
    s = cfg["strategy"]
    w, bn, pn = s["weights"], s["bonus"], s["penalty"]
    ctx = ctx or {}
    df = ltf.copy()
    c, o = df["close"], df["open"]
    df["ema13"] = ta.ema(c, 13)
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
    rng = (df["high"] - df["low"]).replace(0, np.nan)

    up, down = trend_flags(htf)
    m = align_closed(df.index, htf, htf_minutes, {"up": up, "down": down})
    df["htf_up"] = m["up"].eq(True).values
    df["htf_down"] = m["down"].eq(True).values

    L, S = {}, {}
    L["trend"], S["trend"] = df["htf_up"].astype(float), df["htf_down"].astype(float)
    daily = htf.resample("1D").agg({"open": "first", "high": "max", "low": "min",
                                    "close": "last", "volume": "sum"}).dropna()
    if len(daily) >= 55:
        de = ta.ema(daily["close"], 50)
        d_up = (daily["close"] > de) & (de > de.shift(3))
        d_dn = (daily["close"] < de) & (de < de.shift(3))
        md = align_closed(df.index, daily, 1440, {"up": d_up, "down": d_dn})
        L["daily_trend"] = md["up"].eq(True).astype(float).values
        S["daily_trend"] = md["down"].eq(True).astype(float).values
        L["daily_trend"] = pd.Series(L["daily_trend"], index=df.index)
        S["daily_trend"] = pd.Series(S["daily_trend"], index=df.index)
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
    green = (df["ema13"].diff() > 0) & (h.diff() > 0)        # Elder Impulse
    red = (df["ema13"].diff() < 0) & (h.diff() < 0)
    df["impulse"] = np.where(green, "green", np.where(red, "red", "blue"))
    L["elder_impulse"], S["elder_impulse"] = green.astype(float), red.astype(float)
    vol = df["vol_z"].fillna(0).clip(0, 3) / 3
    L["volume"] = vol * (c > o)
    S["volume"] = vol * (c < o)
    obv = (np.sign(c.diff()).fillna(0) * df["volume"]).cumsum()
    obv_e = ta.ema(obv, 20)
    L["obv"] = (obv_e > obv_e.shift(5)).astype(float)
    S["obv"] = (obv_e < obv_e.shift(5)).astype(float)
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
    need = s["smart_min_wallets"]
    if smart is not None:
        ln, sn = smart
        L["smart_money"] = _ser(1.0 if ln >= need and ln > sn else 0.0, df.index)
        S["smart_money"] = _ser(1.0 if sn >= need and sn > ln else 0.0, df.index)

    total = sum(w[k] for k in L)
    df["long_base"] = 100 * sum(w[k] * L[k] for k in L) / total
    df["short_base"] = 100 * sum(w[k] * S[k] for k in S) / total
    for k in L:
        df["L_" + k] = L[k]
        df["S_" + k] = S[k]

    # vectorized price-action bonuses (Elder/Brooks pullback, Brooks signal bar)
    fi2 = ta.ema(c.diff() * df["volume"], 2)                 # Elder Force Index (2)
    touch_l = df["low"].rolling(5).min() <= df["ema20"] + 0.3 * df["atr"]
    touch_s = df["high"].rolling(5).max() >= df["ema20"] - 0.3 * df["atr"]
    dip = fi2.rolling(3).min() < 0
    pop = fi2.rolling(3).max() > 0
    df["B_pullback_L"] = (df["htf_up"] & (touch_l | dip) & (c > df["high"].shift(1)) & (c > df["ema20"])).astype(float)
    df["B_pullback_S"] = (df["htf_down"] & (touch_s | pop) & (c < df["low"].shift(1)) & (c < df["ema20"])).astype(float)
    df["B_signal_bar_L"] = (((c - df["low"]) >= 0.75 * rng) & ((c - o) >= 0.4 * rng)).astype(float)
    df["B_signal_bar_S"] = (((df["high"] - c) >= 0.75 * rng) & ((o - c) >= 0.4 * rng)).astype(float)
    df["bonus_long"] = bn["pullback"] * df["B_pullback_L"] + bn["signal_bar"] * df["B_signal_bar_L"]
    df["bonus_short"] = bn["pullback"] * df["B_pullback_S"] + bn["signal_bar"] * df["B_signal_bar_S"]

    # vectorized penalties
    df["ext"] = (c - df["ema20"]) / df["atr"].replace(0, np.nan)
    df["P_extension_L"] = (df["ext"] > s["max_extension_atr"]).astype(float)
    df["P_extension_S"] = (df["ext"] < -s["max_extension_atr"]).astype(float)
    df["P_failed_breakout_L"] = ((df["high"] > df["hh"]) & (c < df["hh"]) &
                                 ((df["high"] - c) >= 0.5 * rng)).astype(float)
    df["P_failed_breakout_S"] = ((df["low"] < df["ll"]) & (c > df["ll"]) &
                                 ((c - df["low"]) >= 0.5 * rng)).astype(float)
    df["pen_long"] = pn["extension"] * df["P_extension_L"] + pn["failed_breakout"] * df["P_failed_breakout_L"]
    df["pen_short"] = pn["extension"] * df["P_extension_S"] + pn["failed_breakout"] * df["P_failed_breakout_S"]
    df["P_funding_L"] = df["P_funding_S"] = 0.0
    f = ctx.get("funding")
    if f is not None:
        if f > s["funding_extreme"]:
            df["pen_long"] += pn["funding"]
            df["P_funding_L"] = 1.0
        elif f < -s["funding_extreme"]:
            df["pen_short"] += pn["funding"]
            df["P_funding_S"] = 1.0
    df["P_smart_opposite_L"] = df["P_smart_opposite_S"] = 0.0
    if smart is not None:
        ln, sn = smart
        if sn >= need and sn > ln:
            df["pen_long"] += pn["smart_opposite"]
            df["P_smart_opposite_L"] = 1.0
        if ln >= need and ln > sn:
            df["pen_short"] += pn["smart_opposite"]
            df["P_smart_opposite_S"] = 1.0
    df["P_fear_greed_L"] = df["P_fear_greed_S"] = 0.0
    fng = ctx.get("fng")
    if fng is not None:
        lo, hi = s["fear_greed_extreme"]
        if fng >= hi:
            df["pen_long"] += pn["fear_greed"]
            df["P_fear_greed_L"] = 1.0
        elif fng <= lo:
            df["pen_short"] += pn["fear_greed"]
            df["P_fear_greed_S"] = 1.0

    df["long_score"] = (df["long_base"] + df["bonus_long"] - df["pen_long"]).clip(0, 100)
    df["short_score"] = (df["short_base"] + df["bonus_short"] - df["pen_short"]).clip(0, 100)
    if hard_filter and s.get("require_htf_trend", True):
        df.loc[~df["htf_up"], "long_score"] = 0
        df.loc[~df["htf_down"], "short_score"] = 0
    if s.get("elder_veto", True):
        df.loc[df["impulse"] == "red", "long_score"] = 0
        df.loc[df["impulse"] == "green", "short_score"] = 0
    return df


def arrays(df: pd.DataFrame) -> dict:
    return {k: df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close", "rsi", "atr", "adx")}


def _structure_stop(zz, close, atr, side, cfg):
    """Stop beyond the last swing point (Murphy / Brooks), but never tighter than the ATR
    stop and never wider than 3 ATR."""
    r = cfg["risk"]
    if side == "long":
        sl_atr = close - r["sl_atr_mult"] * atr
        lows = [p[2] for p in zz if p[1] == "L" and p[2] < close]
        sl = sl_atr
        if lows and r.get("sl_mode", "structure") == "structure":
            sl = min(sl_atr, lows[-1] - 0.25 * atr)
        return max(sl, close - 3 * atr)
    sl_atr = close + r["sl_atr_mult"] * atr
    highs = [p[2] for p in zz if p[1] == "H" and p[2] > close]
    sl = sl_atr
    if highs and r.get("sl_mode", "structure") == "structure":
        sl = max(sl_atr, highs[-1] + 0.25 * atr)
    return min(sl, close + 3 * atr)


def price_action(df: pd.DataFrame, i: int, cfg: dict, arr: dict | None = None,
                 hard_filter: bool = True) -> dict:
    """Event-based knowledge for candle i (live: the last closed candle).
    Returns details plus the FINAL long/short scores."""
    s = cfg["strategy"]
    bn, pn = s["bonus"], s["penalty"]
    arr = arr or arrays(df)
    o, h, l, c = arr["open"], arr["high"], arr["low"], arr["close"]
    e = i + 1
    close, atr, adx = c[i], arr["atr"][i], arr["adx"][i]
    zz = P.zigzag(h, l, e)
    st, bos = P.structure(zz, close)
    zones = P.sr_zones(zz, atr) if atr > 0 else []
    sup, res = P.nearest_levels(zones, close)
    cs = P.candles(o, h, l, c, e, atr)
    pats = P.chart_patterns(h, l, c, e, zz, atr)
    div = P.divergence(arr["rsi"], e, zz)
    box = P.range_box(zz, atr)
    regime = "trend" if adx >= 25 and st in ("up", "down") else ("range" if adx < 20 or box else "mixed")
    row = df.iloc[i]
    out = {"zz": zz, "structure": st, "bos": bos, "zones": zones, "support": sup, "resistance": res,
           "candles": cs, "patterns": pats, "divergence": div, "box": box, "regime": regime}
    for side, d, opp in (("long", "bull", "bear"), ("short", "bear", "bull")):
        bonus, pen, why_b, why_p = 0.0, 0.0, [], []
        near_level = (sup and close - sup["price"] <= 1.0 * atr) if side == "long" else \
                     (res and res["price"] - close <= 1.0 * atr)
        mine = [x for x in cs if x["dir"] == d]
        if mine:
            best = max(mine, key=lambda x: x["strength"])
            bonus += bn["candle"] * best["strength"] / 3 * (1.0 if near_level else 0.6)
            why_b.append(("candle", best["name"]))
        pp = [p for p in pats if p["dir"] == d]
        if pp:
            bonus += bn["chart_pattern"]
            why_b.append(("chart_pattern", pp[0]["name"]))
        if div == d:
            bonus += bn["divergence"]
            why_b.append(("divergence", None))
        elif div == opp:
            pen += pn["divergence"]
            why_p.append("divergence")
        want = "up" if side == "long" else "down"
        if st == want:
            bonus += bn["structure"]
            why_b.append(("structure", None))
        elif st in ("up", "down"):
            pen += pn["structure_against"]
            why_p.append("structure_against")
        if bos == want:
            bonus += bn["bos"]
            why_b.append(("bos", None))
        sl = _structure_stop(zz, close, atr, side, cfg)
        risk = abs(close - sl)
        level = res if side == "long" else sup
        room_r = None
        if risk > 0 and level:
            room_r = ((level["lo"] - close) if side == "long" else (close - level["hi"])) / risk
        if room_r is None or room_r >= 2:
            bonus += bn["room"]
            why_b.append(("room", None))
        elif room_r < cfg["risk"].get("min_room_r", 1.0):
            pen += pn["blocked"]
            why_p.append("blocked")
        tag = "L" if side == "long" else "S"
        for k in ("pullback", "signal_bar"):
            if row.get(f"B_{k}_{tag}", 0) >= 0.5:
                why_b.append((k, None))
        for k in ("extension", "failed_breakout", "funding", "smart_opposite", "fear_greed"):
            if row.get(f"P_{k}_{tag}", 0) >= 0.5:
                why_p.append(k)
        final = float(row[f"{side}_score"])          # base + vector bonus - vector penalty, filtered
        if final > 0 or not hard_filter:
            base_total = float(row[f"{side}_base"] + row[f"bonus_{side}"] - row[f"pen_{side}"])
            final = min(100.0, max(0.0, base_total + bonus - pen))
            if hard_filter and s.get("require_htf_trend", True) and not row["htf_up" if side == "long" else "htf_down"]:
                final = 0.0
            if s.get("elder_veto", True) and row["impulse"] == ("red" if side == "long" else "green"):
                final = 0.0
        out[side] = {"score": final, "bonus": bonus, "pen": pen, "why_bonus": why_b,
                     "why_pen": why_p, "sl": sl, "room_r": room_r, "patterns": pp}
    return out


def _range_signal(row, pa, cfg):
    """Sideways market playbook: buy near range support / sell near range resistance
    with a reversal candle (Nison) and RSI stretched, stop just outside the range."""
    box, atr, close, rsi = pa["box"], float(row["atr"]), float(row["close"]), float(row["rsi"])
    if not box or atr <= 0:
        return None
    s = cfg["strategy"]
    for side, d in (("long", "bull"), ("short", "bear")):
        at_edge = close <= box["bottom"] + 0.6 * atr if side == "long" else close >= box["top"] - 0.6 * atr
        stretched = rsi < 45 if side == "long" else rsi > 55
        cands = [x for x in pa["candles"] if x["dir"] == d]
        against = row["htf_down"] and row["adx"] >= 25 if side == "long" else row["htf_up"] and row["adx"] >= 25
        if not (at_edge and stretched and cands) or against:
            continue
        if side == "long":      # stop outside the range, at least 1 ATR away (fees!)
            sl, tp = min(box["bottom"] - 0.5 * atr, close - atr), box["top"] - 0.2 * atr
        else:
            sl, tp = max(box["top"] + 0.5 * atr, close + atr), box["bottom"] + 0.2 * atr
        risk = abs(close - sl)
        if risk <= 0 or abs(tp - close) / risk < 1.5:
            continue
        best = max(cands, key=lambda x: x["strength"])
        score = 55 + 8 * best["strength"] + (10 if pa["divergence"] == d else 0) + \
            (7 if (rsi < 35 if side == "long" else rsi > 65) else 0)
        if score < s["min_score"]:
            continue
        return {"side": side, "entry": close, "sl": sl, "tp": tp, "score": float(min(score, 100)),
                "rsi": rsi, "adx": float(row["adx"]), "factors": [], "playbook": "range",
                "setup": "range_" + best["name"], "target_src": "range"}
    return None


def make_signal(row: pd.Series, pa: dict, cfg: dict, force_side: str | None = None,
                min_score: float | None = None) -> dict | None:
    s, r = cfg["strategy"], cfg["risk"]
    thr = s["min_score"] if min_score is None else min_score
    ls, ss = pa["long"]["score"], pa["short"]["score"]
    if force_side:
        side = force_side
    elif ls >= thr and ls >= ss:
        side = "long"
    elif ss >= thr:
        side = "short"
    else:
        return _range_signal(row, pa, cfg) if s.get("range_playbook", True) and pa["regime"] == "range" else None
    atr, entry = float(row["atr"]), float(row["close"])
    if not np.isfinite(atr) or atr <= 0 or entry <= 0:
        return None
    info = pa[side]
    sl = info["sl"]
    risk = abs(entry - sl)
    if risk <= 0 or risk / entry > r["max_sl_pct"]:
        return None
    rr = r["reward_risk"]
    tp = entry + rr * risk if side == "long" else entry - rr * risk
    target_src = "RR"
    for p in info["patterns"]:                       # measured move, if nearer but still >= 1.5R
        dist = (p["target"] - entry) if side == "long" else (entry - p["target"])
        if 1.5 * risk <= dist < abs(tp - entry):
            tp, target_src = p["target"], p["name"]
    if not force_side and s.get("entry_mode", "any") == "pullback" and \
            not any(k == "pullback" for k, _ in info["why_bonus"]):
        return None                                  # only enter on pullbacks inside the trend
    prefix = "L_" if side == "long" else "S_"
    passed = [k for k in FACTORS if prefix + k in row.index and row[prefix + k] >= 0.5]
    setup = "trend"
    for kind, name in info["why_bonus"]:
        if kind in ("chart_pattern", "candle"):
            setup = name
            break
    else:
        if any(k == "pullback" for k, _ in info["why_bonus"]):
            setup = "pullback"
    return {"side": side, "entry": entry, "sl": sl, "tp": tp, "score": float(info["score"]),
            "rsi": float(row["rsi"]), "adx": float(row["adx"]), "factors": passed,
            "bonuses": [k for k, _ in info["why_bonus"]], "penalties": info["why_pen"],
            "playbook": "trend", "setup": setup, "target_src": target_src}
