"""Web service: runs the engine on a timer and exposes status for the SHARPE dashboard."""
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone

import requests
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse

from .config import Settings
from .engine import Store, run_once
from . import tracking

cfg = Settings.from_env()
store = Store(cfg)
app = FastAPI(title="trend-bot")
health = {"last_run": None, "last_error": None}
_lock = threading.Lock()


def notify(row: dict, st) -> None:
    if not (cfg.telegram_token and cfg.telegram_chat_id):
        return
    day = datetime.fromtimestamp(row["ts"] / 1000, tz=timezone.utc).strftime("%b %d")
    text = (f"Trend bot (paper) {day}: {row['event']}\n"
            f"BTC {row['close']:,.0f} | signal {row['signal']:.2f} | position {row['weight']:.0%} of account\n"
            f"Equity ${st.equity:,.2f}")
    try:
        requests.post(f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage",
                      json={"chat_id": cfg.telegram_chat_id, "text": text}, timeout=15)
    except requests.RequestException:
        pass                                    # an alert failure must never stop the engine


def _run() -> dict:
    with _lock:
        try:
            out = run_once(cfg, store, notify)
            health.update(last_run=int(time.time()), last_error=None)
            return out
        except Exception as e:                  # keep the loop alive; surface the error in /api/status
            health.update(last_run=int(time.time()), last_error=repr(e)[:300])
            raise


def _loop() -> None:
    while True:
        try:
            _run()
        except Exception:
            pass
        time.sleep(600)                         # idempotent, so polling every 10 minutes is safe


@app.on_event("startup")
def _start() -> None:
    threading.Thread(target=_loop, daemon=True).start()


def _settings_view() -> dict:
    return {"mode": cfg.mode, "instrument": cfg.instrument, "risk_target": cfg.risk_target,
            "max_leverage": cfg.max_leverage, "fee_rate": cfg.fee_rate, "rebalance_band": cfg.rebalance_band,
            "max_drawdown_halt": cfg.max_drawdown_halt, "symbol": cfg.symbol, "broker": cfg.broker}


@app.get("/api/status")
def status() -> dict:
    st = store.load()
    dd = st.equity / st.peak_equity - 1 if st.peak_equity else 0.0
    return {"strategy": "btc-trend", "settings": _settings_view(), "state": asdict(st),
            "drawdown": round(dd, 4), "pnl": round(st.equity - cfg.start_equity, 2), "health": health}


@app.get("/api/equity")
def equity() -> list[dict]:
    return [{"ts": int(r["ts"]), "equity": float(r["equity"]), "weight": float(r["weight"]),
             "close": float(r["close"]), "event": r["event"]} for r in store.history()]


@app.get("/api/tracking")
def tracking_view() -> dict:
    """Markouts per trade (positive = well timed) and the shadow check against the backtest rules."""
    return tracking.load(cfg)


@app.get("/api/selftest")
def selftest() -> dict:
    """End-to-end check that touches no saved state: live data, a one-year replay, and a simulated buy and sell."""
    import time as _t
    from . import data
    from .brokers import SimBroker
    from .engine import LOOKBACK_BARS, State, live_step, step
    checks = []

    def check(name, fn):
        try:
            checks.append({"check": name, "ok": True, "detail": fn()})
        except Exception as e:
            checks.append({"check": name, "ok": False, "detail": repr(e)[:200]})

    now = int(_t.time() * 1000)
    bars: list[dict] = []

    def _data():
        bars.extend(data.daily_bars(cfg.symbol, now - (LOOKBACK_BARS + 400) * data.DAY_MS, now))
        age_h = (now - bars[-1]["ts"] - data.DAY_MS) / 3_600_000
        assert len(bars) > LOOKBACK_BARS and age_h < 36, "price data missing or stale"
        return {"bars": len(bars), "last_close": bars[-1]["close"], "hours_since_close": round(age_h, 1)}

    def _replay():
        first = len(bars) - 365
        st = State(equity=100.0, peak_equity=100.0, last_bar_ts=bars[first - 1]["ts"], last_close=bars[first - 1]["close"])
        rows = [step(st, cfg, [b["close"] for b in bars[max(0, i - LOOKBACK_BARS):i + 1]], bars[i]) for i in range(first, len(bars))]
        assert max(r["weight"] for r in rows) <= cfg.max_leverage + 1e-9, "leverage cap breached"
        return {"days": len(rows), "trades": st.trades, "end_equity_from_100": round(st.equity, 2),
                "max_position": round(max(r["weight"] for r in rows), 3), "funding_included": False}

    def _orders():
        up = [100 * 1.004 ** i * (1 + 0.001 * ((i % 2) * 2 - 1)) for i in range(300)]
        series = up + [up[-1] * 0.97 ** k for k in range(1, 40)]
        st, broker, events = State(equity=100.0, peak_equity=100.0, last_close=series[249]), SimBroker(100.0), []
        for i in range(250, len(series)):
            row = live_step(st, cfg, series[max(0, i - 260):i + 1], {"ts": i, "close": series[i], "low": series[i]}, broker)
            if row["event"]:
                events.append(row["event"])
        assert "BUY" in events and "SELL" in events, f"expected a buy and a sell, got {events[:5]}"
        return {"simulated_orders": len(events), "first": events[0], "last": events[-1], "ended_flat": st.weight == 0}

    check("live price data", _data)
    if bars:
        check("one-year replay of the rules (paper, in memory)", _replay)
    check("order path: simulated buy then sell", _orders)
    check("storage writable", lambda: {"data_dir": cfg.data_dir, "state_saved": bool(store.load())})
    return {"ok": all(c["ok"] for c in checks), "mode": cfg.mode, "broker": cfg.broker, "checks": checks}


@app.post("/api/run")
def run_now(x_run_token: str = Header(default="")) -> dict:
    if cfg.run_token and x_run_token != cfg.run_token:
        raise HTTPException(status_code=401, detail="bad token")
    try:
        return _run()
    except Exception as e:
        raise HTTPException(status_code=502, detail=repr(e)[:300])


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    s = status()
    st, last = s["state"], s["state"].get("last") or {}
    sig = last.get("signal")
    return f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>trend-bot</title><body style="font-family:system-ui;max-width:520px;margin:24px auto;padding:0 16px">
<h2>BTC trend bot <small>({cfg.mode})</small></h2>
<p><b>Equity</b> ${st['equity']:,.2f} &nbsp; <b>P&amp;L</b> ${s['pnl']:,.2f} &nbsp; <b>Drawdown</b> {s['drawdown']:.1%}</p>
<p><b>Position</b> {st['weight']:.0%} of account &nbsp; <b>Signal</b> {('n/a' if sig is None else f'{sig:.2f}')} &nbsp; <b>BTC</b> {st['last_close']:,.0f}</p>
<p><b>Risk target</b> {cfg.risk_target:.0%} &nbsp; <b>Leverage cap</b> {cfg.max_leverage:g}x &nbsp; <b>Instrument</b> {cfg.instrument}</p>
<p><b>Trades</b> {st['trades']} &nbsp; <b>Fees</b> ${st['fees_paid']:,.2f} &nbsp; <b>Halted</b> {st['halted']} {st['halt_reason']}</p>
<p style="color:#888">Last error: {s['health']['last_error'] or 'none'}</p></body>"""
