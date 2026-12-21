"""Price-action knowledge, implemented from the classic methods (own implementation):

  swings & market structure ......... Dow theory as taught by Murphy, Edwards & Magee
  support / resistance zones ........ Murphy, Edwards & Magee (levels touched repeatedly)
  Japanese candlesticks ............. Nison (patterns only count at the right location)
  chart patterns + measured targets . Edwards & Magee, Bulkowski (breakout must CLOSE beyond)
  RSI divergence .................... Murphy, Elder

Functions work on numpy arrays with an end index `e` (exclusive) so they can be run
bar by bar in the backtest. A swing point needs `right` candles after it before it
exists, so nothing here looks into the future.
"""
import numpy as np

CANDLE_NAMES = {
    "hammer": "مطرقة (Hammer)", "hanging_man": "الرجل المشنوق (Hanging Man)",
    "inverted_hammer": "مطرقة مقلوبة", "shooting_star": "النجم الساقط (Shooting Star)",
    "bull_engulfing": "ابتلاع شرائي (Bullish Engulfing)", "bear_engulfing": "ابتلاع بيعي (Bearish Engulfing)",
    "piercing": "الاختراق (Piercing Line)", "dark_cloud": "السحابة السوداء (Dark Cloud Cover)",
    "bull_harami": "هارامي شرائي", "bear_harami": "هارامي بيعي",
    "morning_star": "نجمة الصباح (Morning Star)", "evening_star": "نجمة المساء (Evening Star)",
    "three_soldiers": "الجنود الثلاثة البيض", "three_crows": "الغربان الثلاثة السود",
    "tweezer_bottom": "قاع الملقاط (Tweezer Bottom)", "tweezer_top": "قمة الملقاط (Tweezer Top)",
    "dragonfly_doji": "دوجي اليعسوب", "gravestone_doji": "دوجي شاهد القبر", "doji": "دوجي (تردد)",
}
PATTERN_NAMES = {
    "double_bottom": "قاع مزدوج", "double_top": "قمة مزدوجة",
    "inv_head_shoulders": "رأس وكتفين مقلوب", "head_shoulders": "رأس وكتفين",
    "asc_triangle": "مثلث صاعد", "desc_triangle": "مثلث هابط", "sym_triangle": "مثلث متماثل",
    "bull_flag": "علم صاعد", "bear_flag": "علم هابط", "range": "نطاق عرضي (مستطيل)",
}


# ---------------------------------------------------------------- swings
def zigzag(h, l, e, left=3, right=3, lookback=200):
    """Alternating swing highs/lows [(index, 'H'|'L', price)] up to bar e-1."""
    s = max(0, e - lookback)
    hh, ll = h[s:e], l[s:e]
    pts = []
    for i in range(left, len(hh) - right):
        wh = hh[i - left:i + right + 1]
        if np.argmax(wh) == left:
            pts.append((i + s, "H", float(hh[i])))
        wl = ll[i - left:i + right + 1]
        if np.argmin(wl) == left:
            pts.append((i + s, "L", float(ll[i])))
    pts.sort(key=lambda p: p[0])
    zz = []
    for p in pts:
        if zz and zz[-1][1] == p[1]:
            if (p[1] == "H" and p[2] >= zz[-1][2]) or (p[1] == "L" and p[2] <= zz[-1][2]):
                zz[-1] = p
        else:
            zz.append(p)
    return zz


def structure(zz, close):
    """Dow theory: higher highs + higher lows = up, lower highs + lower lows = down.
    Also reports a break of structure (close beyond the last swing against the trend)."""
    hs = [p for p in zz if p[1] == "H"]
    ls = [p for p in zz if p[1] == "L"]
    st = "unknown"
    if len(hs) >= 2 and len(ls) >= 2:
        if hs[-1][2] > hs[-2][2] and ls[-1][2] > ls[-2][2]:
            st = "up"
        elif hs[-1][2] < hs[-2][2] and ls[-1][2] < ls[-2][2]:
            st = "down"
        else:
            st = "range"
    bos = None
    if hs and close > hs[-1][2] and st != "up":
        bos = "up"
    elif ls and close < ls[-1][2] and st != "down":
        bos = "down"
    return st, bos


def sr_zones(zz, atr, tol=0.5):
    """Cluster swing prices into support/resistance zones; touches = how many swings."""
    zones = []
    for pr in sorted(p[2] for p in zz):
        if zones and pr - zones[-1]["hi"] <= tol * atr:
            z = zones[-1]
            z["hi"], z["n"], z["sum"] = pr, z["n"] + 1, z["sum"] + pr
        else:
            zones.append({"lo": pr, "hi": pr, "n": 1, "sum": pr})
    return [{"price": z["sum"] / z["n"], "lo": z["lo"], "hi": z["hi"], "touches": z["n"]} for z in zones]


def nearest_levels(zones, price):
    below = [z for z in zones if z["hi"] < price]
    above = [z for z in zones if z["lo"] > price]
    sup = max(below, key=lambda z: z["price"]) if below else None
    res = min(above, key=lambda z: z["price"]) if above else None
    return sup, res


# ---------------------------------------------------------------- candlesticks
def candles(o, h, l, c, e, atr):
    """Japanese candlestick patterns ending on bar e-1 (Nison). Reversal patterns only
    count after a move in the opposite direction. Crypto trades 24/7 without gaps, so
    the classic 'gap' conditions are relaxed to 'opens near the previous close'."""
    if e < 12 or atr <= 0:
        return []
    i1, i2, i3 = e - 1, e - 2, e - 3

    def body(i):
        return abs(c[i] - o[i])

    def rng(i):
        return max(h[i] - l[i], 1e-12)

    def upper(i):
        return h[i] - max(o[i], c[i])

    def lower(i):
        return min(o[i], c[i]) - l[i]

    def bull(i):
        return c[i] > o[i]

    def bear(i):
        return c[i] < o[i]

    avg_body = float(np.mean(np.abs(c[e - 12:e - 1] - o[e - 12:e - 1]))) or 1e-12

    def long_(i):
        return body(i) >= max(1.1 * avg_body, 0.4 * atr)

    down_before = c[i2] < c[e - 7]
    up_before = c[i2] > c[e - 7]
    out = []

    def add(name, direction, strength):
        out.append({"name": name, "dir": direction, "strength": strength})

    b, r = body(i1), rng(i1)
    # --- one candle
    if b <= 0.1 * r:
        if lower(i1) >= 0.6 * r and down_before:
            add("dragonfly_doji", "bull", 1)
        elif upper(i1) >= 0.6 * r and up_before:
            add("gravestone_doji", "bear", 1)
        else:
            add("doji", "neutral", 0)
    elif lower(i1) >= 2 * b and upper(i1) <= 0.1 * r:
        if down_before:
            add("hammer", "bull", 2)
        elif up_before:
            add("hanging_man", "bear", 1)
    elif upper(i1) >= 2 * b and lower(i1) <= 0.1 * r:
        if up_before:
            add("shooting_star", "bear", 2)
        elif down_before:
            add("inverted_hammer", "bull", 1)
    # --- two candles
    if bear(i2) and bull(i1) and c[i1] >= o[i2] and o[i1] <= c[i2] and body(i1) > body(i2) and down_before:
        add("bull_engulfing", "bull", 3 if long_(i1) else 2)
    if bull(i2) and bear(i1) and c[i1] <= o[i2] and o[i1] >= c[i2] and body(i1) > body(i2) and up_before:
        add("bear_engulfing", "bear", 3 if long_(i1) else 2)
    mid2 = (o[i2] + c[i2]) / 2
    if bear(i2) and long_(i2) and bull(i1) and o[i1] <= c[i2] + 0.1 * atr and mid2 < c[i1] < o[i2] and down_before:
        add("piercing", "bull", 2)
    if bull(i2) and long_(i2) and bear(i1) and o[i1] >= c[i2] - 0.1 * atr and o[i2] < c[i1] < mid2 and up_before:
        add("dark_cloud", "bear", 2)
    if long_(i2) and body(i1) <= 0.5 * body(i2) and max(o[i1], c[i1]) <= max(o[i2], c[i2]) \
            and min(o[i1], c[i1]) >= min(o[i2], c[i2]):
        if bear(i2) and down_before:
            add("bull_harami", "bull", 1)
        elif bull(i2) and up_before:
            add("bear_harami", "bear", 1)
    if abs(l[i1] - l[i2]) <= 0.1 * atr and bear(i2) and bull(i1) and down_before:
        add("tweezer_bottom", "bull", 1)
    if abs(h[i1] - h[i2]) <= 0.1 * atr and bull(i2) and bear(i1) and up_before:
        add("tweezer_top", "bear", 1)
    # --- three candles
    mid3 = (o[i3] + c[i3]) / 2
    if bear(i3) and long_(i3) and body(i2) <= 0.35 * body(i3) and bull(i1) and c[i1] > mid3 and c[i3] < c[e - 8]:
        add("morning_star", "bull", 3)
    if bull(i3) and long_(i3) and body(i2) <= 0.35 * body(i3) and bear(i1) and c[i1] < mid3 and c[i3] > c[e - 8]:
        add("evening_star", "bear", 3)
    trio = (i3, i2, i1)
    if all(bull(i) for i in trio) and c[i3] < c[i2] < c[i1] and \
            all((c[i] - l[i]) >= 0.7 * rng(i) for i in trio) and o[i2] >= o[i3] and o[i1] >= o[i2]:
        add("three_soldiers", "bull", 2)
    if all(bear(i) for i in trio) and c[i3] > c[i2] > c[i1] and \
            all((h[i] - c[i]) >= 0.7 * rng(i) for i in trio) and o[i2] <= o[i3] and o[i1] <= o[i2]:
        add("three_crows", "bear", 2)
    return out


# ---------------------------------------------------------------- chart patterns
def _fresh_up(c, e, level, recent):
    return c[e - 1] > level and c[e - 1 - recent] <= level


def _fresh_down(c, e, level, recent):
    return c[e - 1] < level and c[e - 1 - recent] >= level


def chart_patterns(h, l, c, e, zz, atr, recent=3):
    """Classic patterns from swing points. A pattern counts only when price has just
    CLOSED beyond its breakout line (within `recent` candles). Target = measured move."""
    out = []
    if atr <= 0 or e < recent + 2:
        return out
    last = len(zz) - 1

    def last_idx(kind):
        for k in range(last, -1, -1):
            if zz[k][1] == kind:
                return k
        return None

    # double bottom / top: L1 - neck(H) - L2, breakout through the neck
    k = last_idx("L")
    if k is not None and k >= 2 and zz[k - 1][1] == "H" and zz[k - 2][1] == "L":
        l1, neck, l2 = zz[k - 2], zz[k - 1], zz[k]
        low = min(l1[2], l2[2])
        if abs(l1[2] - l2[2]) <= 0.6 * atr and neck[2] - low >= 2 * atr and l2[0] - l1[0] >= 8 \
                and _fresh_up(c, e, neck[2], recent):
            out.append({"name": "double_bottom", "dir": "bull", "level": neck[2],
                        "target": neck[2] + (neck[2] - low), "stop": low})
    k = last_idx("H")
    if k is not None and k >= 2 and zz[k - 1][1] == "L" and zz[k - 2][1] == "H":
        h1, neck, h2 = zz[k - 2], zz[k - 1], zz[k]
        high = max(h1[2], h2[2])
        if abs(h1[2] - h2[2]) <= 0.6 * atr and high - neck[2] >= 2 * atr and h2[0] - h1[0] >= 8 \
                and _fresh_down(c, e, neck[2], recent):
            out.append({"name": "double_top", "dir": "bear", "level": neck[2],
                        "target": neck[2] - (high - neck[2]), "stop": high})

    # head & shoulders (top): LS H, L1, HEAD H, L2, RS H -> close below the neckline
    k = last_idx("H")
    if k is not None and k >= 4 and [p[1] for p in zz[k - 4:k + 1]] == ["H", "L", "H", "L", "H"]:
        ls_, n1, head, n2, rs = zz[k - 4:k + 1]
        if head[2] > max(ls_[2], rs[2]) + 0.5 * atr and abs(ls_[2] - rs[2]) <= 1.0 * atr:
            slope = (n2[2] - n1[2]) / max(n2[0] - n1[0], 1)
            neck_now = n2[2] + slope * (e - 1 - n2[0])
            neck_then = n1[2] + slope * (head[0] - n1[0])
            neck_before = n2[2] + slope * (e - 1 - recent - n2[0])
            if c[e - 1] < neck_now and c[e - 1 - recent] >= neck_before:
                out.append({"name": "head_shoulders", "dir": "bear", "level": neck_now,
                            "target": neck_now - (head[2] - neck_then), "stop": rs[2]})
    k = last_idx("L")
    if k is not None and k >= 4 and [p[1] for p in zz[k - 4:k + 1]] == ["L", "H", "L", "H", "L"]:
        ls_, n1, head, n2, rs = zz[k - 4:k + 1]
        if head[2] < min(ls_[2], rs[2]) - 0.5 * atr and abs(ls_[2] - rs[2]) <= 1.0 * atr:
            slope = (n2[2] - n1[2]) / max(n2[0] - n1[0], 1)
            neck_now = n2[2] + slope * (e - 1 - n2[0])
            neck_then = n1[2] + slope * (head[0] - n1[0])
            neck_before = n2[2] + slope * (e - 1 - recent - n2[0])
            if c[e - 1] > neck_now and c[e - 1 - recent] <= neck_before:
                out.append({"name": "inv_head_shoulders", "dir": "bull", "level": neck_now,
                            "target": neck_now + (neck_then - head[2]), "stop": rs[2]})

    # triangles from the last 3 swing highs and lows
    hs = [p for p in zz if p[1] == "H"][-3:]
    ls = [p for p in zz if p[1] == "L"][-3:]
    if len(hs) == 3 and len(ls) == 3 and min(hs[0][0], ls[0][0]) >= e - 150:
        hx, hy = np.array([p[0] for p in hs], float), np.array([p[2] for p in hs])
        lx, ly = np.array([p[0] for p in ls], float), np.array([p[2] for p in ls])
        hs_slope, hs_int = np.polyfit(hx, hy, 1)
        ls_slope, ls_int = np.polyfit(lx, ly, 1)
        nh, nl = hs_slope * 20 / atr, ls_slope * 20 / atr            # change per 20 candles, in ATR
        x0 = min(hx[0], lx[0])
        width0 = (hs_slope * x0 + hs_int) - (ls_slope * x0 + ls_int)
        up_now = hs_slope * (e - 1) + hs_int
        lo_now = ls_slope * (e - 1) + ls_int
        up_bef = hs_slope * (e - 1 - recent) + hs_int
        lo_bef = ls_slope * (e - 1 - recent) + ls_int
        kind = None
        if abs(nh) < 0.5 and nl > 0.5:
            kind = "asc_triangle"
        elif abs(nl) < 0.5 and nh < -0.5:
            kind = "desc_triangle"
        elif nh < -0.3 and nl > 0.3:
            kind = "sym_triangle"
        if kind and width0 >= 2 * atr and up_bef > lo_bef:
            if c[e - 1] > up_now and c[e - 1 - recent] <= up_bef:
                out.append({"name": kind, "dir": "bull", "level": up_now,
                            "target": up_now + width0, "stop": lo_now})
            elif c[e - 1] < lo_now and c[e - 1 - recent] >= lo_bef:
                out.append({"name": kind, "dir": "bear", "level": lo_now,
                            "target": lo_now - width0, "stop": up_now})

    # flags: strong pole, tight shallow pause, breakout of the pause
    look = 30
    s = max(e - look, 0)
    if e - s >= 15:
        hi = s + int(np.argmax(h[s:e - 1]))
        if e - 1 - hi >= 3:
            base = max(hi - 12, 0)
            pole_lo = float(np.min(l[base:hi + 1]))
            pole = h[hi] - pole_lo
            flag_hi, flag_lo = float(np.max(h[hi + 1:e - 1])), float(np.min(l[hi + 1:e - 1]))
            if pole >= 4 * atr and e - 1 - hi <= 15 and h[hi] - flag_lo <= 0.5 * pole \
                    and flag_hi - flag_lo <= 0.5 * pole and c[e - 1] > max(flag_hi, h[hi]) - 1e-12 \
                    and c[e - 2] <= max(flag_hi, h[hi]):
                lvl = max(flag_hi, h[hi])
                out.append({"name": "bull_flag", "dir": "bull", "level": lvl,
                            "target": lvl + pole, "stop": flag_lo})
        lo = s + int(np.argmin(l[s:e - 1]))
        if e - 1 - lo >= 3:
            base = max(lo - 12, 0)
            pole_hi = float(np.max(h[base:lo + 1]))
            pole = pole_hi - l[lo]
            flag_hi, flag_lo = float(np.max(h[lo + 1:e - 1])), float(np.min(l[lo + 1:e - 1]))
            if pole >= 4 * atr and e - 1 - lo <= 15 and flag_hi - l[lo] <= 0.5 * pole \
                    and flag_hi - flag_lo <= 0.5 * pole and c[e - 1] < min(flag_lo, l[lo]) + 1e-12 \
                    and c[e - 2] >= min(flag_lo, l[lo]):
                lvl = min(flag_lo, l[lo])
                out.append({"name": "bear_flag", "dir": "bear", "level": lvl,
                            "target": lvl - pole, "stop": flag_hi})

    # range / rectangle breakout
    box = range_box(zz, atr)
    if box:
        if _fresh_up(c, e, box["top"], recent):
            out.append({"name": "range", "dir": "bull", "level": box["top"],
                        "target": box["top"] + box["height"], "stop": box["bottom"]})
        elif _fresh_down(c, e, box["bottom"], recent):
            out.append({"name": "range", "dir": "bear", "level": box["bottom"],
                        "target": box["bottom"] - box["height"], "stop": box["top"]})
    return out


def range_box(zz, atr):
    """Sideways market: the last two swing highs and lows are flat."""
    hs = [p for p in zz if p[1] == "H"][-2:]
    ls = [p for p in zz if p[1] == "L"][-2:]
    if len(hs) < 2 or len(ls) < 2 or atr <= 0:
        return None
    if abs(hs[0][2] - hs[1][2]) <= 0.6 * atr and abs(ls[0][2] - ls[1][2]) <= 0.6 * atr:
        top = (hs[0][2] + hs[1][2]) / 2
        bottom = (ls[0][2] + ls[1][2]) / 2
        if top - bottom >= 2 * atr:
            return {"top": top, "bottom": bottom, "height": top - bottom}
    return None


# ---------------------------------------------------------------- divergence
def divergence(rsi, e, zz, max_age=15):
    """Price makes a new high (low) but RSI does not: momentum is fading."""
    hs = [p for p in zz if p[1] == "H"][-2:]
    ls = [p for p in zz if p[1] == "L"][-2:]
    if len(hs) == 2 and hs[1][0] >= e - max_age and hs[1][2] > hs[0][2] \
            and rsi[hs[1][0]] < rsi[hs[0][0]] - 3:
        return "bear"
    if len(ls) == 2 and ls[1][0] >= e - max_age and ls[1][2] < ls[0][2] \
            and rsi[ls[1][0]] > rsi[ls[0][0]] + 3:
        return "bull"
    return None
