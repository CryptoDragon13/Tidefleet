"""Pure Pump checks and exit rules. No keys, trading or network access."""

import math
from collections import defaultdict


def valid(x):
    return isinstance(x, (int, float)) and math.isfinite(x) and x > 0


def screen(report, mint, cfg):
    """Fail closed. Include pool accounts in concentration unless independently verified."""
    try:
        if report["mint"] != mint or report["rugged"] is not False:
            return "تقرير العملة غير مطابق أو فيه سحب سيولة"
        token = report["token"]
        if token["mintAuthority"] is not None or token["freezeAuthority"] is not None:
            return "صلاحية سك أو تجميد نشطة"
        creator = report["creator"]
        supply = int(token["supply"])
        balance = int(report["creatorBalance"])
        if not creator or supply <= 0 or balance < 0:
            return "بيانات المطور ناقصة"
        if 100 * balance / supply > cfg["max_creator_pct"]:
            return "حصة المطور كبيرة"
        if any(r["level"].lower() in ("danger", "critical") for r in report["risks"]):
            return "تحذير خطر مرتفع"
        totals = defaultdict(float)
        for h in report["topHolders"]:
            share = float(h["pct"])
            if not h["owner"] or not valid(share) or share > 100:
                return "بيانات الحائزين غير صالحة"
            totals[h["owner"]] += share
        ranked = sorted(totals.values(), reverse=True)
        if (
            len(ranked) < 10
            or ranked[0] > cfg["max_holder_pct"]
            or sum(ranked[:10]) > cfg["max_top10_pct"]
        ):
            return "تركيز ملكية مرتفع أو بيانات غير كافية"
        if totals[creator] > cfg["max_creator_pct"]:
            return "تركيز عند المطور"
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return "تقرير المخاطر ناقص"


def signal(k, a):
    if not all(
        valid(k.get(f))
        for f in (
            "liq",
            "mcap",
            "age_min",
            "vol_h1",
            "ch_m5",
            "ch_h1",
            "b1",
            "b5",
            "s5",
        )
    ):
        return "بيانات ناقصة أو مفيش تداول في الاتجاهين"
    if not a["min_age_min"] <= k["age_min"] <= 60 * a["max_age_hours"]:
        return "عمر العملة"
    if k["liq"] < a["min_liquidity_usd"] or k["vol_h1"] / k["liq"] > a["max_turnover"]:
        return "سيولة قليلة أو دوران غير طبيعي"
    if not a["min_mcap_usd"] <= k["mcap"] <= a["max_mcap_usd"]:
        return "القيمة السوقية"
    if k["vol_h1"] < a["min_volume_h1_usd"] or k["b1"] < a["min_buys_h1"]:
        return "تداول قليل"
    if (
        not a["min_change_h1_pct"] <= k["ch_h1"] <= a["max_change_h1_pct"]
        or k["ch_m5"] > a["max_change_m5_pct"]
    ):
        return "خارج نطاق الزخم"
    if k["b5"] / k["s5"] < a["min_buy_sell_ratio_m5"]:
        return "ضغط بيع"


def budget(cfg, size, positions, realized, live):
    if not valid(size) or not math.isfinite(realized):
        return "تعذر حساب المخاطر"
    # Reserve the entire open principal, even if a stop exists. No leverage from wins.
    exposure = sum(p["cost"] for p in positions.values())
    extra = (
        (size * cfg["slippage_pct"] / 100 + cfg["priority_fee_sol"] + 0.006)
        if live
        else 0
    )
    limit = min(cfg["daily_loss_trades"] * size, cfg["daily_cap_sol"])
    if exposure + size + extra + max(0, -realized) > limit + 1e-10:
        return "حد المخاطر اليومي شامل الصفقات المفتوحة"
    if len(positions) >= cfg["max_positions"]:
        return "عدد المراكز"


def exit_rule(pos, price, now, cfg):
    if valid(price):
        entry = pos["entry"]
        pos["peak"] = max(price, pos.get("peak", entry))
        if price <= entry * (1 - cfg["stop_loss_pct"] / 100):
            return "SL"
        if price >= entry * (1 + cfg["take_profit_pct"] / 100):
            return "TP"
        if pos["peak"] >= entry * (1 + cfg["trail_start_pct"] / 100) and price <= pos[
            "peak"
        ] * (1 - cfg["trail_pct"] / 100):
            return "TRAIL"
    if now - pos["opened"] >= cfg["max_hold_min"] * 60:
        return "TIME"
    if (
        valid(price)
        and not pos.get("partial")
        and price >= pos["entry"] * (1 + cfg["partial_at_pct"] / 100)
    ):
        return "PARTIAL"
