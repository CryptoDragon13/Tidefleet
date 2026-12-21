"""One-time calibration on real candles (logged). Enabled by config diagnostics.calibrate."""
import copy
import logging
import time

import backtest
from engine import deep_set
from exchange import Market

log = logging.getLogger("calibrate")

VARIANTS = {
    "base": {},
    "score60": {"strategy.min_score": 60},
    "score75": {"strategy.min_score": 75},
    "score80": {"strategy.min_score": 80},
    "no_elder_veto": {"strategy.elder_veto": False},
    "no_range": {"strategy.range_playbook": False},
    "atr_stop": {"risk.sl_mode": "atr"},
    "rr1.5": {"risk.reward_risk": 1.5},
    "rr2.5": {"risk.reward_risk": 2.5},
    "no_htf_filter": {"strategy.require_htf_trend": False},
}


def calibrate(base_cfg: dict, days: int = 180):
    t0 = time.time()
    m = Market("binance")
    syms = [m.symbol_for_base(b) for b in ("BTC", "ETH", "SOL", "XRP", "DOGE", "BNB", "ADA", "LINK")]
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
            log.info("CALIB %-14s no trades", name)
            continue
        log.info("CALIB %-14s trades=%4d win=%.0f%% avgR=%+.3f pf=%.2f ret=%+.0f%% dd=%.0f%% L/S=%d/%d",
                 name, sm["trades"], sm["win"] * 100, sm["avg_r"], sm["pf"], sm["ret"] * 100,
                 sm["dd"] * 100, sm["longs"], sm["shorts"])
        if name == "base":
            for setup, r in sm["by_setup"].head(15).iterrows():
                log.info("CALIB   setup %-16s n=%3d win=%.0f%% avgR=%+.2f", setup, r["count"], r["win"] * 100, r["mean"])
            for pb, r in sm["by_playbook"].iterrows():
                log.info("CALIB   playbook %-8s n=%3d avgR=%+.2f", pb, r["count"], r["mean"])
    log.info("CALIB done in %.0fs", time.time() - t0)
