"""One-time calibration on real candles (logged). Enabled by config diagnostics.calibrate."""
import copy
import logging
import time

import backtest
from engine import deep_set
from exchange import Market

log = logging.getLogger("calibrate")

BASE2 = {"strategy.range_playbook": False, "risk.reward_risk": 2.5}
CLEAN = {**BASE2, "strategy.bonus.candle": 0, "strategy.bonus.chart_pattern": 0}
VARIANTS = {
    "b2_clean": dict(CLEAN),
    "b2_clean_pb": {**CLEAN, "strategy.entry_mode": "pullback"},
    "b2_clean_pb_s60": {**CLEAN, "strategy.entry_mode": "pullback", "strategy.min_score": 60},
    "4h_clean": {**CLEAN, "tf": "4h"},
    "4h_clean_pb": {**CLEAN, "strategy.entry_mode": "pullback", "tf": "4h"},
    "4h_clean_pb_s60": {**CLEAN, "strategy.entry_mode": "pullback", "strategy.min_score": 60, "tf": "4h"},
    "4h_clean_rr2": {**CLEAN, "risk.reward_risk": 2.0, "tf": "4h"},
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
    sets = {}
    for tf, htf, extra in (("1h", "4h", 60), ("4h", "1d", 400)):
        sets[tf] = {s: (backtest.fetch_history(m.ex, s, tf, days), backtest.fetch_history(m.ex, s, htf, days + extra))
                    for s in syms}
    log.info("CALIB data ready in %.0fs", time.time() - t0)
    for name, ov in VARIANTS.items():
        cfg = copy.deepcopy(base_cfg)
        cfg["risk"]["risk_per_trade_pct"] = 0.01
        tf = ov.get("tf", "1h")
        cfg["strategy"]["timeframe"], cfg["strategy"]["htf"] = tf, {"1h": "4h", "4h": "1d"}[tf]
        htf_min = {"1h": 240, "4h": 1440}[tf]
        for k, v in ov.items():
            if k != "tf":
                deep_set(cfg, k, v)
        data = sets[tf]
        b1, b4 = data[btc]
        trades = []
        for s, (l1, l4) in data.items():
            trades += backtest.run_symbol(l1, l4, cfg, htf_min, backtest.btc_ctx(l1, b1, b4, htf_min, s == btc), s)
        sm = backtest.summarize(trades, cfg)
        if not sm:
            log.info("CALIB %-16s no trades", name)
            continue
        mid = b1.index[len(b1) // 2]
        h1 = backtest.summarize([t for t in trades if t["time"] < mid], cfg)
        h2 = backtest.summarize([t for t in trades if t["time"] >= mid], cfg)
        log.info("CALIB %-16s ALL %s | H1 avgR=%+.3f pf=%.2f n=%d | H2 avgR=%+.3f pf=%.2f n=%d", name, _line(name, sm),
                 h1["avg_r"] if h1 else 0, h1["pf"] if h1 else 0, h1["trades"] if h1 else 0,
                 h2["avg_r"] if h2 else 0, h2["pf"] if h2 else 0, h2["trades"] if h2 else 0)
    log.info("CALIB done in %.0fs", time.time() - t0)
