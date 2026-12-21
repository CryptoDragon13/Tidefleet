"""One-time calibration on real candles (logged). Enabled by config diagnostics.calibrate."""
import copy
import logging
import time

import backtest
from engine import deep_set
from exchange import Market

log = logging.getLogger("calibrate")

BASE2 = {"strategy.range_playbook": False, "risk.reward_risk": 2.5}
VARIANTS = {
    "orig": {},
    "base2": dict(BASE2),
    "b2_score75": {**BASE2, "strategy.min_score": 75},
    "b2_score80": {**BASE2, "strategy.min_score": 80},
    "b2_pullback": {**BASE2, "strategy.entry_mode": "pullback"},
    "b2_pb_s60": {**BASE2, "strategy.entry_mode": "pullback", "strategy.min_score": 60},
    "b2_pb_s75": {**BASE2, "strategy.entry_mode": "pullback", "strategy.min_score": 75},
    "b2_pb_rr3": {**BASE2, "strategy.entry_mode": "pullback", "risk.reward_risk": 3.0},
    "b2_pa_light": {**BASE2, "strategy.bonus.candle": 3, "strategy.bonus.chart_pattern": 4},
}


def _line(name, sm):
    return (f"trades={sm['trades']:4d} win={sm['win'] * 100:.0f}% avgR={sm['avg_r']:+.3f} pf={sm['pf']:.2f} "
            f"ret={sm['ret'] * 100:+.0f}% dd={sm['dd'] * 100:.0f}%")


def calibrate(base_cfg: dict, days: int = 300):
    t0 = time.time()
    m = Market("binance")
    syms = [m.symbol_for_base(b) for b in ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA", "LINK", "AVAX", "LTC")]
    syms = [s for s in syms if s]
    btc = m.symbol_for_base("BTC")
    data = {s: (backtest.fetch_history(m.ex, s, "1h", days), backtest.fetch_history(m.ex, s, "4h", days + 60))
            for s in syms}
    b1, b4 = data[btc]
    log.info("CALIB data: %d symbols, %d x 1h candles, %.0fs", len(syms), len(b1), time.time() - t0)
    for name, ov in VARIANTS.items():
        cfg = copy.deepcopy(base_cfg)
        cfg["risk"]["risk_per_trade_pct"] = 0.01
        for k, v in ov.items():
            deep_set(cfg, k, v)
        trades = []
        for s, (l1, l4) in data.items():
            trades += backtest.run_symbol(l1, l4, cfg, 240, backtest.btc_ctx(l1, b1, b4, 240, s == btc), s)
        sm = backtest.summarize(trades, cfg)
        if not sm:
            log.info("CALIB %-12s no trades", name)
            continue
        mid = b1.index[len(b1) // 2]
        h1 = backtest.summarize([t for t in trades if t["time"] < mid], cfg)
        h2 = backtest.summarize([t for t in trades if t["time"] >= mid], cfg)
        log.info("CALIB %-12s ALL %s | H1 avgR=%+.3f pf=%.2f | H2 avgR=%+.3f pf=%.2f", name, _line(name, sm),
                 h1["avg_r"] if h1 else 0, h1["pf"] if h1 else 0, h2["avg_r"] if h2 else 0, h2["pf"] if h2 else 0)
        if name in ("base2", "b2_pullback"):
            for setup, r in sm["by_setup"].head(15).iterrows():
                log.info("CALIB   setup %-16s n=%3d win=%.0f%% avgR=%+.2f", setup, r["count"], r["win"] * 100, r["mean"])
            for pb, r in sm["by_playbook"].iterrows():
                log.info("CALIB   playbook %-8s n=%3d avgR=%+.2f", pb, r["count"], r["mean"])
    log.info("CALIB done in %.0fs", time.time() - t0)
