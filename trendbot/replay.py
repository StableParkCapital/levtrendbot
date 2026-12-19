"""Demo replay: made-up price paths run through the real engine, in memory.

The live market can sit below its averages for months, and the bot then does nothing. These scenarios feed the same
step() and guard_cut() the bot uses with invented prices, so every behaviour (scaling in, rebalancing, the intraday
guard, the kill switch, going flat) can be watched on demand. Nothing here reads or writes saved state, and no order
leaves the process. Prices are deterministic: the same scenario and settings always give the same result.
"""
import random
from dataclasses import replace

from .config import Settings
from .engine import State, step, guard_cut, LOOKBACK_BARS

DAY_MS = 86_400_000
T0 = 1_704_096_000_000            # 1 Jan 2024 08:00 UTC; the dates are labels only
WARMUP = LOOKBACK_BARS            # quiet days before the story starts, so the averages exist
FUNDING_PER_DAY = 0.0003          # about 11% a year, close to the long-run BTC perp average

SCENARIOS = {
    "uptrend": {
        "title": "Steady uptrend, then a top",
        "blurb": "BTC climbs out of a flat market for five months, then rolls over. Shows the bot scaling in as each "
                 "average is cleared, trimming and adding as volatility changes, and stepping out on the way down.",
    },
    "shock": {
        "title": "Sudden one-day drop",
        "blurb": "The same uptrend, interrupted by a sharp fall inside a single day. Shows the intraday guard cutting "
                 "the position before the daily check, then the bot rebuilding as the trend resumes.",
    },
    "collapse": {
        "title": "Trend breaks hard",
        "blurb": "The uptrend ends in six heavy down days in a row. Shows the guard and the averages taking the "
                 "position down in stages, and how much is given back before the bot is flat.",
    },
    "gap": {
        "title": "Worst case: gaps at full size",
        "blurb": "Built to be ugly. A calm climb lets the position reach the leverage cap, then the price opens 20% "
                 "lower in one jump, faster than any check can react. Shows the kill switch as the last line of defence.",
    },
}


def _path(name: str) -> list[dict]:
    """Daily bars with an hourly path inside each: {ts, close, low, hours}. Day 0 is the first day after warm-up.
    Segments are (days, daily drift, daily noise, shape). Shape "dip" falls further at midday than at the close;
    shape "gap" makes the whole move at the open, before any check can react."""
    rnd = random.Random(11)
    up = (150, 0.0045, 0.022, "")
    segs: list[tuple[int, float, float, str]] = [(WARMUP, -0.0004, 0.02, "")]
    if name == "uptrend":
        segs += [up, (25, 0.0, 0.028, ""), (95, -0.0075, 0.03, "")]
    elif name == "shock":
        segs += [(110, 0.0045, 0.022, ""), (1, -0.085, 0.0, "dip"), (70, 0.0045, 0.024, ""), (20, 0.0, 0.028, ""),
                 (70, -0.0075, 0.03, "")]
    elif name == "collapse":
        segs += [(120, 0.0045, 0.022, ""), (6, -0.07, 0.01, ""), (60, -0.004, 0.03, "")]
    else:   # gap: a calm, low-volatility climb lets the position reach the cap, then one overnight gap of 20%
        segs += [(140, 0.0040, 0.008, ""), (1, -0.20, 0.0, "gap"), (40, -0.003, 0.03, "")]
    bars, price, day = [], 40_000.0, 0
    for n, mu, sd, shape in segs:
        for _ in range(n):
            ret = mu + rnd.gauss(0, sd)
            close = price * (1 + ret)
            hours = []
            for h in range(1, 25):
                frac = h / 24
                if shape == "dip":
                    p = price * (1 + ret * (1.4 * frac / 0.6 if frac < 0.6 else 1.4 - (frac - 0.6)))
                elif shape == "gap":
                    p = close
                else:
                    p = price + (close - price) * frac                      # straight walk from open to close
                    p *= 1 + rnd.gauss(0, sd * 0.12) * (frac * (1 - frac)) ** 0.5 * 2
                hours.append(p)
            hours[-1] = close
            bars.append({"ts": T0 + (day - WARMUP) * DAY_MS, "close": close, "low": min(hours + [price]),
                         "hours": hours, "day": day - WARMUP})
            price, day = close, day + 1
    return bars


def _say(event: str, row: dict, before: float, cfg: Settings) -> str:
    w, n = row["weight"], round((row["signal"] or 0) * 3)
    if event == "BUY":
        return (f"Bought. BTC is above {n} of 3 averages; position {before:.0%} to {w:.0%} of the account."
                if before > 0 else f"Entered. BTC closed above {n} of 3 averages; position now {w:.0%} of the account.")
    if event == "SELL":
        return ("Sold everything. BTC is below all three averages." if w == 0
                else f"Trimmed. Position {before:.0%} to {w:.0%} (BTC above {n} of 3 averages).")
    if event == "GUARD":
        did = "the position was closed" if cfg.guard_keep == 0 else f"the position was cut to {cfg.guard_keep:.0%} of its size"
        return (f"Intraday guard. The account was down more than {cfg.guard_loss:.0%} since the daily check, so {did} "
                f"without waiting for the close. It is now {w:.0%} of the smaller account.")
    if event == "HALTED":
        return f"Kill switch. Balance fell {cfg.max_drawdown_halt:.0%} from its peak; the bot went flat and stopped."
    if event == "LIQUIDATED":
        return "Liquidated. The price fell far enough inside one day to wipe out the margin."
    return event


def run(cfg: Settings, name: str = "uptrend") -> dict:
    if name not in SCENARIOS:
        raise ValueError(f"unknown scenario '{name}'")
    cfg = replace(cfg, broker="paper", mode="paper", live_enabled=False)     # a replay is always paper
    bars = _path(name)
    st = State(equity=cfg.start_equity, peak_equity=cfg.start_equity,
               last_bar_ts=bars[WARMUP - 1]["ts"], last_close=bars[WARMUP - 1]["close"], day_equity=cfg.start_equity)
    series, events = [], []
    btc0 = bars[WARMUP - 1]["close"]
    peak, worst, max_w = cfg.start_equity, 0.0, 0.0

    def note(row, before):
        events.append({"day": bar["day"], "ts": bar["ts"], "event": row["event"], "price": round(row["close"], 2),
                       "position": row["weight"], "balance": round(row["equity"], 2),
                       "text": _say(row["event"], row, before, cfg)})

    for i in range(WARMUP, len(bars)):
        bar = bars[i]
        if cfg.instrument == "perp":
            for p in bar["hours"][:-1]:                                      # the guard watches between daily checks
                before = st.weight
                g = guard_cut(st, cfg, p)
                if g:
                    note(g, before)
        before = st.weight
        closes = [b["close"] for b in bars[max(0, i - LOOKBACK_BARS):i + 1]]
        row = step(st, cfg, closes, bar, FUNDING_PER_DAY if cfg.instrument == "perp" else 0.0)
        if row["event"]:
            note(row, before)
        peak = max(peak, st.equity)
        worst = min(worst, st.equity / peak - 1)
        max_w = max(max_w, st.weight)
        series.append({"day": bar["day"], "ts": bar["ts"], "close": round(bar["close"], 2),
                       "balance": round(st.equity, 4), "position": round(st.weight, 4),
                       "btc_held": round(cfg.start_equity * bar["close"] / btc0, 4)})
    counts: dict[str, int] = {}
    for e in events:
        counts[e["event"]] = counts.get(e["event"], 0) + 1
    return {
        "scenario": name, **SCENARIOS[name], "made_up_prices": True,
        "settings": {"instrument": cfg.instrument, "risk_target": cfg.risk_target, "max_leverage": cfg.max_leverage,
                     "guard_loss": cfg.guard_loss, "max_drawdown_halt": cfg.max_drawdown_halt},
        "summary": {"days": len(series), "start": cfg.start_equity, "end": round(st.equity, 2),
                    "return": round(st.equity / cfg.start_equity - 1, 4),
                    "btc_return": round(bars[-1]["close"] / btc0 - 1, 4), "worst_drop": round(worst, 4),
                    "largest_position": round(max_w, 4), "trades": st.trades, "fees": round(st.fees_paid, 2),
                    "funding": round(st.funding_paid, 2), "halted": st.halted, "halt_reason": st.halt_reason,
                    "events": counts},
        "series": series, "events": events,
    }


if __name__ == "__main__":
    import sys
    out = run(Settings.from_env(), sys.argv[1] if len(sys.argv) > 1 else "uptrend")
    print(out["title"], out["summary"])
    for e in out["events"]:
        print(f"  day {e['day']:>3}  {e['event']:<10} ${e['price']:>10,.0f}  pos {e['position']:.2f}  bal ${e['balance']:.2f}  {e['text']}")
