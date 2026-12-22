"""Replay time-ordered, point-in-time JSONL snapshots. No wallet, network or order API."""

import json
import sys
from datetime import datetime
from zoneinfo import ZoneInfo
import yaml
from pump_risk import budget, exit_rule, screen, signal, valid


def replay(rows, config):
    cfg = config["pump"]
    tz = ZoneInfo(config["display_tz"])
    cost = cfg["paper_cost_pct"] / 100
    cash = cfg["paper_balance"]
    positions, cool, journal = {}, {}, []
    day, realized, last, previous = None, 0, -float("inf"), 0
    for row in rows:
        ts, m, price = row["ts"], row["mint"], row["price"]
        if ts < previous or not valid(price):
            raise ValueError(
                "Expected chronological snapshots with positive SOL prices"
            )
        previous = ts
        date = datetime.fromtimestamp(ts, tz).date()
        if date != day:
            day, realized = date, 0
        if m in positions:
            p = positions[m]
            reason = exit_rule(p, price, ts, cfg)
            if not reason:
                continue
            fraction = 0.5 if reason == "PARTIAL" else 1
            proceeds = fraction * p["tokens"] * price * (1 - cost)
            pnl = proceeds - fraction * p["cost"]
            cash += proceeds
            realized += pnl
            journal.append(dict(ts=ts, mint=m, event=reason, pnl=pnl))
            if fraction == 1:
                del positions[m]
            else:
                p.update(cost=p["cost"] / 2, tokens=p["tokens"] / 2, partial=True)
            cool[m] = ts
            continue
        if (
            "metrics" not in row
            or ts - last < cfg["entry_delay_sec"]
            or ts - cool.get(m, -1e12) < cfg["cooldown_min"] * 60
        ):
            continue
        if signal(row["metrics"], cfg["auto"]) or screen(row.get("report"), m, cfg):
            continue
        eq = cash + sum(p["cost"] for p in positions.values())
        size = (
            round(
                min(
                    cfg["max_buy_sol"],
                    max(cfg["min_buy_sol"], eq * cfg["size_pct"] / 100),
                ),
                4,
            )
            if cfg["size_pct"]
            else cfg["buy_sol"]
        )
        if size > cash or budget(cfg, size, positions, realized, False):
            continue
        entry = price * (1 + cost)
        positions[m] = dict(cost=size, tokens=size / entry, entry=entry, opened=ts)
        journal.append(dict(ts=ts, mint=m, event="OPEN"))
        last = ts
        cash -= size
    return dict(
        events=journal,
        open_count=len(positions),
        cash=cash,
        realized_sol=sum(r.get("pnl", 0) for r in journal),
    )


if __name__ == "__main__":
    with open(sys.argv[1]) as snapshots, open("config.yaml") as config:
        print(
            json.dumps(
                replay(map(json.loads, snapshots), yaml.safe_load(config)), indent=2
            )
        )
