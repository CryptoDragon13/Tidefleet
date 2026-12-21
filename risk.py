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

    def _drawdown(self, key: str, period: str, equity: float) -> float:
        recs = storage.get(key, {}) or {}
        rec = recs.get(self.e.mode)
        if not rec or rec.get("period") != period or not rec.get("start"):
            rec = {"period": period, "start": equity}
            recs[self.e.mode] = rec
            storage.put(key, recs)
        return 1 - equity / rec["start"]

    def trading_halted(self, equity: float) -> str | None:
        """Daily loss limit, and Elder's 6% rule: stop opening trades for the rest of the
        month once the account is down 6% from the start of the month."""
        dd = self._drawdown("risk_day", time.strftime("%Y-%m-%d", time.gmtime()), equity)
        if dd >= self.r["max_daily_loss_pct"]:
            return f"وصلت لحد الخسارة اليومي ({dd:.1%})، التداول واقف لآخر اليوم"
        mdd = self._drawdown("risk_month", time.strftime("%Y-%m", time.gmtime()), equity)
        if mdd >= self.r.get("max_monthly_loss_pct", 1.0):
            return f"قاعدة Elder للـ 6%: الحساب نازل {mdd:.1%} من أول الشهر، التداول واقف لآخر الشهر"
        return None

    def losing_streak(self) -> int:
        n = 0
        try:
            for t in storage.closed_trades(20, self.e.mode):
                r = t.get("R")
                if r is None:
                    r = t.get("pnl")
                if r is None:
                    continue
                if r < 0:
                    n += 1
                else:
                    break
        except Exception:
            pass
        return n

    def risk_pct(self) -> tuple[float, str]:
        """Risk per trade after Elder's 2% cap and the losing-streak cut."""
        pct = min(self.r["risk_per_trade_pct"], self.r.get("max_risk_cap", 0.02))
        streak = self.losing_streak()
        if streak >= self.r.get("losing_streak", 99):
            return pct * self.r.get("streak_risk_factor", 0.5), f"{streak} خسارات ورا بعض، المخاطرة اتقسمت نصين"
        return pct, ""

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
        risk_usd = equity * self.risk_pct()[0]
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
