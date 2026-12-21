"""Risk management: position sizing and safety limits."""
import time


class RiskManager:
    def __init__(self, cfg: dict):
        self.r = cfg["risk"]
        self.day = None
        self.day_start_equity = None
        self.last_trade_at: dict[str, float] = {}

    def new_day_check(self, equity: float):
        today = time.strftime("%Y-%m-%d", time.gmtime())
        if today != self.day:
            self.day, self.day_start_equity = today, equity

    def trading_halted(self, equity: float) -> str | None:
        self.new_day_check(equity)
        if self.day_start_equity:
            dd = 1 - equity / self.day_start_equity
            if dd >= self.r["max_daily_loss_pct"]:
                return f"daily loss limit hit ({dd:.1%})"
        return None

    def can_open(self, symbol: str, open_positions: dict) -> str | None:
        if symbol in open_positions:
            return "already in position"
        if len(open_positions) >= self.r["max_open_positions"]:
            return "max open positions"
        last = self.last_trade_at.get(symbol)
        if last and time.time() - last < self.r["symbol_cooldown_min"] * 60:
            return "cooldown"
        return None

    def size(self, equity: float, entry: float, sl: float) -> tuple[float, int]:
        """Return (quantity, leverage). Risk a fixed % of equity per trade."""
        risk_usd = equity * self.r["risk_per_trade_pct"]
        per_unit = abs(entry - sl)
        if per_unit <= 0:
            return 0.0, 1
        qty = risk_usd / per_unit
        notional = qty * entry
        max_notional = equity * self.r["max_position_pct"] * self.r["max_leverage"]
        if notional > max_notional:
            qty = max_notional / entry
            notional = max_notional
        margin_budget = equity * self.r["max_position_pct"]
        lev = max(1, min(self.r["max_leverage"], int(-(-notional // margin_budget))))
        return qty, lev

    def mark_trade(self, symbol: str):
        self.last_trade_at[symbol] = time.time()
