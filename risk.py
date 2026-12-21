"""Risk management: position sizing and safety limits (settings are live)."""
import time

import storage


class RiskManager:
    def __init__(self, engine):
        self.e = engine
        self.last_trade_at: dict[str, float] = {}

    @property
    def r(self) -> dict:
        return self.e.cfg["risk"]

    def trading_halted(self, equity: float) -> str | None:
        """Pause new trades for the rest of the UTC day after the daily loss limit."""
        today = time.strftime("%Y-%m-%d", time.gmtime())
        days = storage.get("risk_day", {}) or {}
        rec = days.get(self.e.mode)
        if not rec or rec.get("day") != today or not rec.get("start"):
            rec = {"day": today, "start": equity}
            days[self.e.mode] = rec
            storage.put("risk_day", days)
        dd = 1 - equity / rec["start"]
        if dd >= self.r["max_daily_loss_pct"]:
            return f"وصلت لحد الخسارة اليومي ({dd:.1%})، التداول واقف لآخر اليوم"
        return None

    def can_open(self, symbol: str, side: str, positions: dict, manual: bool = False) -> str | None:
        if symbol in positions:
            return "فيه صفقة مفتوحة على نفس العملة"
        managed = {k: v for k, v in positions.items() if v.get("managed", True)}
        if len(managed) >= self.r["max_open_positions"]:
            return "وصلت لأقصى عدد صفقات مفتوحة"
        same = sum(1 for p in managed.values() if p.get("side") == side)
        if same >= self.r.get("max_same_side", 99):
            return "كفاية صفقات في نفس الاتجاه (العملات بتتحرك مع بعض)"
        last = self.last_trade_at.get(symbol)
        if not manual and last and time.time() - last < self.r["symbol_cooldown_min"] * 60:
            return "العملة دي اتداولت من شوية (فترة انتظار)"
        return None

    def size(self, equity: float, entry: float, sl: float) -> tuple[float, int]:
        """Return (quantity in coins, leverage). Risk a fixed % of equity per trade."""
        risk_usd = equity * self.r["risk_per_trade_pct"]
        per_unit = abs(entry - sl)
        if per_unit <= 0 or equity <= 0:
            return 0.0, 1
        qty = risk_usd / per_unit
        notional = qty * entry
        max_notional = equity * self.r["max_position_pct"] * self.r["max_leverage"]
        if notional > max_notional:
            qty = max_notional / entry
            notional = max_notional
        margin_budget = equity * self.r["max_position_pct"]
        lev = max(1, min(int(self.r["max_leverage"]), int(-(-notional // margin_budget))))
        return qty, lev

    def mark_trade(self, symbol: str):
        self.last_trade_at[symbol] = time.time()
