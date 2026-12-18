"""Execution-quality tracking: markouts after each trade, and a shadow check against the backtest rules.

Nothing here can affect trading. run_once calls it inside a try/except and only records the result.
"""
import json
import os

from .config import Settings
from . import data

HOUR_MS = 3_600_000
HORIZONS = {"1h": HOUR_MS, "1d": data.DAY_MS, "3d": 3 * data.DAY_MS, "7d": 7 * data.DAY_MS}


def _path(cfg: Settings) -> str:
    return os.path.join(cfg.data_dir, "tracking.json")


def load(cfg: Settings) -> dict:
    if os.path.exists(_path(cfg)):
        with open(_path(cfg)) as f:
            return json.load(f)
    return {"markouts": {}, "shadow": {}}


def _save(cfg: Settings, t: dict) -> None:
    tmp = _path(cfg) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(t, f)
    os.replace(tmp, _path(cfg))


def update_markouts(cfg: Settings, history: list[dict], bars: list[dict], now_ms: int, hourly=None) -> dict:
    """For each trade: where did price go afterwards, signed so that positive = the trade was well timed.

    A trade decided on bar i executes at that bar's close (time ts + 1 day). The 1d/3d/7d markouts use later
    daily closes; the 1h markout uses an hourly bar. Each value is filled in once its horizon has passed.
    """
    t = load(cfg)
    close_at = {b["ts"] + data.DAY_MS: b["close"] for b in bars}       # close time -> price
    hourly = hourly or (lambda ts: data.hourly_close(cfg.symbol, ts))
    for r in history:
        traded = float(r["traded"] or 0)
        if traded == 0:
            continue
        key = str(int(r["ts"])) + {"FLATTEN": ":manual", "GUARD": ":guard"}.get(r.get("event"), "")
        exec_ts, px = int(r["ts"]) + data.DAY_MS, float(r.get("fill_price") or r["close"])
        m = t["markouts"].setdefault(key, {"ts": int(r["ts"]), "side": "buy" if traded > 0 else "sell", "price": px,
                                           "size": abs(traded), "slippage": float(r.get("slippage") or 0)})
        sign = 1 if traded > 0 else -1
        for name, h in HORIZONS.items():
            if name in m or exec_ts + h > now_ms:
                continue
            later = hourly(exec_ts + h) if name == "1h" else close_at.get(exec_ts + h)
            if later:
                m[name] = round(sign * (later / px - 1), 6)
    rows = list(t["markouts"].values())
    t["markout_summary"] = {"trades": len(rows), **{
        name: (round(sum(v) / len(v), 6) if (v := [m[name] for m in rows if name in m]) else None)
        for name in HORIZONS}, "avg_slippage": round(sum(m["slippage"] for m in rows) / len(rows), 6) if rows else None}
    _save(cfg, t)
    return t


def shadow_check(cfg: Settings, history: list[dict], bars: list[dict], funding: dict) -> dict:
    """Replay the backtest rules over the same days the bot has been running and compare, bar by bar.

    Any gap in position means the live path did something the tested rules would not have done.
    """
    from .engine import State, step, LOOKBACK_BARS      # local import avoids a cycle
    t = load(cfg)
    if not history:
        return t
    idx = {b["ts"]: i for i, b in enumerate(bars)}
    first = idx.get(int(history[0]["ts"]))
    if first is None or first == 0:
        t["shadow"] = {"ok": None, "note": "history starts before the available price window"}
        _save(cfg, t)
        return t
    st = State(equity=cfg.start_equity, peak_equity=cfg.start_equity,
               last_bar_ts=bars[first - 1]["ts"], last_close=bars[first - 1]["close"])
    from .engine import guard_cut
    live, guards, manual_since = {}, {}, None
    for r in history:                       # manual actions (pause, risk change, go flat) end the comparison
        if r.get("event") == "GUARD":       # the guard is part of the rules: replay the same cut
            guards[int(r["ts"])] = float(r["fill_price"])
            continue
        if r.get("note"):
            manual_since = int(r["ts"])
            break
        live[int(r["ts"])] = r
    max_w, max_e, n, worst = 0.0, 0.0, 0, None
    for i in range(first, len(bars)):
        ts = bars[i]["ts"]
        if ts not in live:
            break
        row = step(st, cfg, [b["close"] for b in bars[max(0, i - LOOKBACK_BARS):i + 1]], bars[i], funding.get(ts, 0.0))
        dw = abs(row["weight"] - float(live[ts]["weight"]))
        de = abs(row["equity"] / float(live[ts]["equity"]) - 1) if float(live[ts]["equity"]) else 0.0
        if dw > max_w:
            max_w, worst = dw, ts
        max_e, n = max(max_e, de), n + 1
        if ts in guards:
            guard_cut(st, cfg, guards[ts])
    t["shadow"] = {"bars_compared": n, "max_position_gap": round(max_w, 6), "max_equity_gap": round(max_e, 6),
                   "worst_bar_ts": worst, "ok": max_w <= cfg.rebalance_band * max(1.0, cfg.max_leverage),
                   "manual_since": manual_since}
    _save(cfg, t)
    return t
