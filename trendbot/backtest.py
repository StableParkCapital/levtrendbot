"""Replay history through the live engine's step(). Usage: python -m trendbot.backtest [start YYYY-MM-DD]"""
import math
import sys
import time
from datetime import datetime, timezone

from .config import Settings
from .engine import State, step, LOOKBACK_BARS
from . import data


def run(cfg: Settings, start: str = "2019-05-01", bars=None, funding=None) -> tuple[list[dict], dict]:
    now = int(time.time() * 1000)
    if bars is None:
        bars = data.daily_bars(cfg.symbol, int(datetime(2018, 1, 1, tzinfo=timezone.utc).timestamp() * 1000), now)
    if funding is None:
        funding = data.funding_by_bar(cfg.symbol, bars[0]["ts"], now) if cfg.instrument == "perp" else {}
    start_ms = int(datetime.fromisoformat(start).replace(tzinfo=timezone.utc).timestamp() * 1000)
    first = next(i for i, b in enumerate(bars) if b["ts"] >= start_ms)
    st = State(equity=cfg.start_equity, peak_equity=cfg.start_equity,
               last_bar_ts=bars[first - 1]["ts"], last_close=bars[first - 1]["close"])
    rows = []
    for i in range(first, len(bars)):
        closes = [b["close"] for b in bars[max(0, i - LOOKBACK_BARS):i + 1]]
        rows.append(step(st, cfg, closes, bars[i], funding.get(bars[i]["ts"], 0.0)))
    eq = [r["equity"] for r in rows]
    rets = [eq[i] / eq[i - 1] - 1 for i in range(1, len(eq))]
    mean = sum(rets) / len(rets)
    sd = math.sqrt(sum((x - mean) ** 2 for x in rets) / (len(rets) - 1))
    peak, maxdd = eq[0], 0.0
    for v in eq:
        peak = max(peak, v)
        maxdd = min(maxdd, v / peak - 1)
    years = len(eq) / 365
    stats = {"end_equity": round(eq[-1], 2), "cagr": round((eq[-1] / cfg.start_equity) ** (1 / years) - 1, 4),
             "sharpe": round(mean / sd * math.sqrt(365), 2) if sd else 0.0, "max_drawdown": round(maxdd, 4),
             "trades": st.trades, "fees": round(st.fees_paid, 2), "funding": round(st.funding_paid, 2),
             "max_weight": round(max(r["weight"] for r in rows), 2), "halted": st.halted, "halt_reason": st.halt_reason}
    return rows, stats


if __name__ == "__main__":
    cfg = Settings.from_env()
    data.use(cfg.price_source)
    _, stats = run(cfg, sys.argv[1] if len(sys.argv) > 1 else "2019-05-01")
    print(f"instrument={cfg.instrument} risk_target={cfg.risk_target} max_leverage={cfg.max_leverage} fee={cfg.fee_rate}")
    for k, v in stats.items():
        print(f"  {k}: {v}")
