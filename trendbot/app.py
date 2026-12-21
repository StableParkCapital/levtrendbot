"""Web service: runs the engine on a timer, serves the dashboard, and exposes status and controls."""
import base64
import hmac
import os
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone

import requests
from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from . import controls, data, engine, tracking
from .config import Settings, HARD_MAX_LEVERAGE, HARD_MAX_RISK_TARGET
from .engine import LOOKBACK_BARS, State, Store, run_once, step
from .strategy import MA_WINDOWS, target_weight

cfg = Settings.from_env()
store = Store(cfg)
app = FastAPI(title="levtrendbot")
health = {"last_run": None, "last_error": None, "started": int(time.time())}
activity: list[dict] = []
_lock = threading.Lock()
_ref = {"day": None, "rows": []}
WEB = os.path.join(os.path.dirname(__file__), "web", "index.html")


def log(msg: str) -> None:
    activity.append({"t": int(time.time()), "msg": msg})
    del activity[:-200]


# ---- access -----------------------------------------------------------------

def _password_ok(request: Request) -> bool:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        return False
    try:
        supplied = base64.b64decode(auth[6:]).decode().split(":", 1)[1]
    except Exception:
        return False
    return hmac.compare_digest(supplied, cfg.dashboard_password)


@app.middleware("http")
async def guard(request: Request, call_next):
    """With DASHBOARD_PASSWORD set, every page and endpoint needs it (any username)."""
    if cfg.dashboard_password and request.url.path not in ("/healthz", "/api/summary"):   # the summary checks its own token
        token_ok = cfg.run_token and hmac.compare_digest(request.headers.get("x-run-token", ""), cfg.run_token)
        if not (_password_ok(request) or token_ok):
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="levtrendbot"'})
    return await call_next(request)


def _require_control() -> None:
    """Controls change what the bot does, so they only exist when the dashboard is password protected."""
    if not cfg.dashboard_password:
        raise HTTPException(status_code=403, detail="Set DASHBOARD_PASSWORD on the server to enable controls.")


# ---- engine loop ------------------------------------------------------------

def _send(text: str) -> bool:
    if not (cfg.telegram_token and cfg.telegram_chat_id):
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{cfg.telegram_token}/sendMessage",
                          json={"chat_id": cfg.telegram_chat_id, "text": text}, timeout=15)
        return r.status_code == 200
    except requests.RequestException:
        return False                              # an alert failure must never stop the engine


def _money() -> str:
    """Whose money is on the line, for every message and label."""
    if cfg.real_money:
        return "REAL"
    return "Kalshi demo" if cfg.live_ok else "paper"


def _base(st) -> float:
    """The balance profit and loss is measured from: the first balance read from a live account, else the setting."""
    return st.base_equity if (cfg.live_ok and st.base_equity > 0) else cfg.start_equity


_exchange_cache: dict = {"t": 0.0, "v": None}


def _exchange(force: bool = False) -> dict | None:
    """Read-only connection check against the exchange (Kalshi), cached for a minute. Never places an order."""
    if cfg.broker != "kalshi":
        return None
    if force or time.time() - _exchange_cache["t"] > 60:
        try:
            from .kalshi import KalshiBroker
            v = KalshiBroker(cfg).status()
        except Exception as e:
            v = {"venue": "Kalshi perps", "ok": False, "keys_set": False, "problems": [str(e)[:300]]}
        v["orders_allowed"] = cfg.live_ok
        _exchange_cache.update(t=time.time(), v=v)
    return _exchange_cache["v"]


def _sig_text(signal) -> str:
    return "n/a" if signal is None else f"{round(signal * 3)} of 3 averages"


def notify(row: dict, st) -> None:
    day = datetime.fromtimestamp((row["ts"] + data.DAY_MS) / 1000, tz=timezone.utc).strftime("%b %d")
    money = _money()
    text = (f"BTC trend bot ({money}) {day}: {row['event']}\n"
            f"BTC {row['close']:,.0f} | signal {_sig_text(row['signal'])} | position {row['weight']:.0%} of account\n"
            f"Balance ${st.equity:,.2f}")
    log(text.replace("\n", " | "))
    _send(text)


def heartbeat_text(row: dict, st, prev_equity: float | None, sig: dict | None, paused: bool = False) -> str:
    """The daily 'still alive' message for a day with no trade: where things stand and what would change it."""
    day = datetime.fromtimestamp((row["ts"] + data.DAY_MS) / 1000, tz=timezone.utc).strftime("%b %d")
    money = _money()
    change = "" if prev_equity is None else f" ({st.equity - prev_equity:+,.2f} today)"
    lines = [f"BTC trend bot ({money}) {day}: daily check, no trade" + (" (paused)" if paused else ""),
             f"BTC {row['close']:,.0f} | signal {_sig_text(row['signal'])} | position {row['weight']:.0%} of account",
             f"Balance ${st.equity:,.2f}{change}"]
    if st.halted:
        lines.append(f"Stopped by the kill switch ({st.halt_reason}). Reset it on the dashboard to trade again.")
    elif sig:
        if sig.get("next_up"):
            lines.append(f"Buys more above {sig['next_up']['average']:,.0f} ({sig['next_up']['days']} day average)")
        if sig.get("next_down"):
            lines.append(f"Sells some below {sig['next_down']['average']:,.0f} ({sig['next_down']['days']} day average)")
    return "\n".join(lines)


def _heartbeat(out: dict) -> None:
    """Sent once per daily check that ended without a trade (trades already send their own message)."""
    if not cfg.heartbeat or not out.get("processed") or out["processed"] > 3:
        return
    st = store.load()
    row = st.last or {}
    if not row or row.get("event"):
        return
    hist = [r for r in store.history() if r.get("event") not in ("FLATTEN", "GUARD")]
    prev = float(hist[-2]["equity"]) if len(hist) >= 2 else None
    eff, ctl = controls.effective(cfg)
    _send(heartbeat_text(row, st, prev, _signal_view(eff), bool(ctl.get("paused"))))


def _run() -> dict:
    with _lock:
        try:
            out = run_once(cfg, store, notify)
            health.update(last_run=int(time.time()), last_error=out.get("tracking_error") and "tracking: " + out["tracking_error"])
            if out["processed"]:
                log(f"Daily check done: {out['processed']} bar(s) processed")
                try:
                    _heartbeat(out)
                except Exception as e:            # an alert problem must never count as a failed check
                    log("Heartbeat not sent: " + repr(e)[:120])
            return out
        except Exception as e:                    # keep the loop alive; surface the error on the dashboard
            if health["last_error"] != repr(e)[:300]:
                log("Error: " + repr(e)[:200])
            health.update(last_run=int(time.time()), last_error=repr(e)[:300])
            raise


def _guard() -> None:
    """Between daily checks: cut the position if the account has fallen past the guard level."""
    eff, _ = controls.effective(cfg)
    if eff.guard_loss <= 0:
        return
    with _lock:
        if store.load().weight <= 0:
            return
        row = engine.guard_check(cfg, store, data.last_price(cfg.symbol), notify)
        if row:
            log(f"Intraday guard acted: position cut to {row['weight']:.0%} of account at BTC {row['close']:,.0f}")


def _loop() -> None:
    while True:
        try:
            _run()
        except Exception:
            pass
        try:
            _guard()
        except Exception as e:                    # a failed guard check is reported, never silent
            health["last_error"] = "guard: " + repr(e)[:200]
        time.sleep(600)                           # idempotent, so polling every 10 minutes is safe


@app.on_event("startup")
def _start() -> None:
    data.use(cfg.price_source)
    moved = store.ensure_account()
    if moved:
        log(f"New account ({cfg.account_tag}): earlier records archived to {os.path.basename(moved)}")
    log("Service started" + (" · prices from Polymarket Perps public data" if cfg.price_source == "polymarket" else ""))
    threading.Thread(target=_loop, daemon=True).start()


# ---- read endpoints ---------------------------------------------------------

def _settings_view(c: Settings) -> dict:
    return {"mode": c.mode, "instrument": c.instrument, "risk_target": c.risk_target,
            "max_leverage": c.max_leverage, "fee_rate": c.fee_rate, "rebalance_band": c.rebalance_band,
            "max_drawdown_halt": c.max_drawdown_halt, "symbol": c.symbol, "broker": c.broker,
            "start_equity": c.start_equity, "guard_loss": c.guard_loss, "guard_keep": c.guard_keep,
            "price_source": c.price_source, "maintenance_margin": c.maintenance_margin, "min_order_usd": c.min_order_usd,
            "slippage": c.slippage, "heartbeat": c.heartbeat, "sharpe_connected": len(c.sharpe_token) >= 24,
            "hard_max_risk_target": HARD_MAX_RISK_TARGET,
            "hard_max_leverage": HARD_MAX_LEVERAGE}


_venue_cache: dict = {"t": 0.0, "v": None}


def _venue() -> dict | None:
    """Live market numbers and contract terms from the venue's public data, cached for a minute. Display only."""
    if cfg.price_source != "polymarket":
        return None
    if time.time() - _venue_cache["t"] > 60:
        try:
            from . import polymarket
            v = polymarket.venue()
            v["matches"] = {"fee": abs(cfg.fee_rate - v["taker_fee"]) < 1e-9,
                            "maintenance_margin": abs(cfg.maintenance_margin - v["maintenance_margin"]) < 1e-9,
                            "min_order": abs(cfg.min_order_usd - v["min_order_usd"]) < 1e-9}
            _venue_cache.update(t=time.time(), v=v)
        except Exception as e:
            _venue_cache.update(t=time.time(), v={"error": repr(e)[:200]})
    return _venue_cache["v"]


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/api/status")
def status() -> dict:
    st = store.load()
    eff, _ = controls.effective(cfg)
    dd = st.equity / st.peak_equity - 1 if st.peak_equity else 0.0
    return {"strategy": "btc-trend", "settings": _settings_view(eff), "state": asdict(st),
            "drawdown": round(dd, 4), "pnl": round(st.equity - _base(st), 2), "health": health}


def _signal_view(eff: Settings) -> dict | None:
    bars = engine.last_bars
    if len(bars) < max(MA_WINDOWS):
        return None
    closes = [b["close"] for b in bars]
    info = target_weight(closes[-(LOOKBACK_BARS + 1):], eff.risk_target, eff.max_leverage)
    mas = [{"days": n, "average": sum(closes[-n:]) / n, "above": closes[-1] > sum(closes[-n:]) / n} for n in MA_WINDOWS]
    for m in mas:
        m["distance"] = m["average"] / closes[-1] - 1          # how far price must move to reach this average
    below = sorted((m for m in mas if not m["above"]), key=lambda m: m["average"])
    above = sorted((m for m in mas if m["above"]), key=lambda m: -m["average"])
    return {"price": closes[-1], "bar_ts": bars[-1]["ts"], "averages": mas, "signal": info["signal"],
            "volatility": info["vol"], "target": info["target"],
            "next_up": below[0] if below else None, "next_down": above[0] if above else None,
            "hours_since_close": round((time.time() * 1000 - bars[-1]["ts"] - data.DAY_MS) / 3_600_000, 1)}


def _price_series() -> list[dict]:
    """Last year of daily closes with the three averages, for the price chart."""
    bars = engine.last_bars
    closes = [b["close"] for b in bars]
    out = []
    for i in range(max(max(MA_WINDOWS) - 1, len(bars) - 365), len(bars)):
        row = {"ts": bars[i]["ts"], "close": closes[i]}
        for w in MA_WINDOWS:
            row[f"ma{w}"] = sum(closes[i - w + 1:i + 1]) / w
        out.append(row)
    return out


def _dd(values: list[float]) -> float:
    peak, worst = (values[0] if values else 0.0), 0.0
    for v in values:
        peak = max(peak, v)
        worst = min(worst, v / peak - 1 if peak else 0.0)
    return worst


def _perf(rows: list[dict], start_equity: float) -> dict | None:
    """Summary of a run: return, worst drop, time in the market, and what holding BTC did over the same days."""
    if not rows:
        return None
    eq = [float(r["equity"]) for r in rows]
    c0, c1 = float(rows[0]["close"]), float(rows[-1]["close"])
    return {"days": len(rows), "start_ts": int(rows[0]["ts"]), "return": eq[-1] / start_equity - 1,
            "max_drawdown": _dd([start_equity] + eq),
            "time_in_market": sum(1 for r in rows if float(r["weight"]) > 0) / len(rows),
            "avg_position": sum(float(r["weight"]) for r in rows) / len(rows),
            "btc_return": c1 / c0 - 1 if c0 else 0.0,
            "btc_max_drawdown": _dd([float(r["close"]) for r in rows])}


def _plan(eff: Settings, sig: dict | None, equity: float) -> list[dict]:
    """What the bot would hold at each signal level, given today's volatility and the risk dial."""
    if not sig or not sig.get("volatility"):
        return []
    out = []
    for n in range(len(MA_WINDOWS) + 1):
        s = n / len(MA_WINDOWS)
        w = max(0.0, min(s * eff.risk_target / sig["volatility"], eff.max_leverage))
        out.append({"averages_above": n, "signal": s, "position": w, "dollars": w * equity})
    return out


def _reference(eff: Settings) -> list[dict]:
    """The rules replayed over the last year from the starting balance. Cached per day."""
    bars = engine.last_bars
    key = (bars[-1]["ts"] if bars else None, eff.risk_target, eff.max_leverage)
    if _ref["day"] != key and len(bars) > LOOKBACK_BARS + 30:
        first = max(LOOKBACK_BARS, len(bars) - 365)
        st = State(equity=cfg.start_equity, peak_equity=cfg.start_equity,
                   last_bar_ts=bars[first - 1]["ts"], last_close=bars[first - 1]["close"])
        ref_cfg = Settings(**{**asdict(eff), "max_drawdown_halt": 0.99})
        rows = [step(st, ref_cfg, [b["close"] for b in bars[max(0, i - LOOKBACK_BARS):i + 1]], bars[i])
                for i in range(first, len(bars))]
        _ref.update(day=key, rows=[{"ts": r["ts"], "equity": r["equity"], "weight": r["weight"], "close": r["close"]} for r in rows])
    return _ref["rows"]


@app.get("/api/overview")
def overview() -> dict:
    st = store.load()
    eff, ctl = controls.effective(cfg)
    hist = store.history()
    t = tracking.load(cfg)
    days = (int(hist[-1]["ts"]) - int(hist[0]["ts"])) / data.DAY_MS + 1 if hist else 0
    now = time.time()
    next_close = (int((now - 8 * 3600) // 86400) + 1) * 86400 + 8 * 3600
    shadow = t.get("shadow") or {}
    sig = _signal_view(eff)
    daily = [r for r in hist if r.get("event") not in ("FLATTEN", "GUARD")]
    ref = _reference(eff)
    c0 = float(hist[0]["close"]) if hist else 0.0
    r0 = ref[0]["close"] if ref else 0.0
    ex = _exchange()
    base = _base(st)
    checklist = [
        {"item": "Paper run of at least 30 days", "ok": days >= 30, "detail": f"{days:.0f} day(s) so far"},
        {"item": "Rules vs bot check is clean", "ok": shadow.get("ok") is True, "detail": f"{shadow.get('bars_compared', 0)} day(s) compared"},
        {"item": "No errors on the last check", "ok": health["last_run"] is not None and not health["last_error"], "detail": health["last_error"] or ""},
        {"item": "Phone alerts on", "ok": bool(cfg.telegram_token and cfg.telegram_chat_id), "detail": ""},
        {"item": "Dashboard password set", "ok": bool(cfg.dashboard_password), "detail": "", "live": True},
        {"item": "Exchange selected (BROKER=kalshi)", "ok": cfg.live_venue, "detail": cfg.broker, "live": True},
        {"item": "Exchange keys set and connection check passes", "ok": bool(ex and ex.get("ok")),
         "detail": "; ".join((ex or {}).get("problems", []))[:200] if ex else "", "live": True},
        {"item": "Live mode requested (MODE=live)", "ok": cfg.mode == "live", "detail": "", "live": True},
        {"item": "Live lock opened (LIVE_ENABLED=true)", "ok": cfg.live_enabled, "detail": "", "live": True},
        {"item": "Real-money exchange (KALSHI_ENV=prod)", "ok": cfg.account_tag == "kalshi-prod",
         "detail": "demo exchange, test money" if cfg.account_tag == "kalshi-demo" else "", "live": True},
    ]
    return {
        "money": "live" if cfg.real_money else ("demo" if cfg.live_ok else "paper"),
        "account": cfg.account_tag, "exchange": ex, "base_equity": base,
        "state": asdict(st), "pnl": round(st.equity - base, 2),
        "drawdown": round(st.equity / st.peak_equity - 1 if st.peak_equity else 0.0, 4),
        "settings": _settings_view(eff), "base_risk_target": cfg.risk_target, "controls": ctl,
        "controls_enabled": bool(cfg.dashboard_password),
        "signal": sig, "next_check": next_close, "health": health,
        "plan": _plan(eff, sig, st.equity), "prices": _price_series(),
        "performance": _perf(daily, base), "reference_performance": _perf(ref, cfg.start_equity),
        "history": [{"ts": int(r["ts"]), "equity": float(r["equity"]), "weight": float(r["weight"]),
                     "close": float(r["close"]), "event": r["event"], "traded": float(r["traded"] or 0),
                     "signal": float(r["signal"]) if r.get("signal") not in (None, "") else None,
                     "target": float(r["target"]) if r.get("target") not in (None, "") else None,
                     "btc_held": base * float(r["close"]) / c0 if c0 else None,
                     "note": r.get("note", "")} for r in hist],
        "reference": [{**r, "btc_held": cfg.start_equity * r["close"] / r0 if r0 else None} for r in ref],
        "tracking": t, "checklist": checklist, "venue": _venue(),
        "alerts_on": bool(cfg.telegram_token and cfg.telegram_chat_id), "activity": activity[-60:][::-1],
    }


@app.get("/api/equity")
def equity() -> list[dict]:
    return [{"ts": int(r["ts"]), "equity": float(r["equity"]), "weight": float(r["weight"]),
             "close": float(r["close"]), "event": r["event"]} for r in store.history()]


@app.get("/api/history.csv")
def history_csv():
    """The full day-by-day record, for your own files."""
    if not os.path.exists(store.log_path):
        raise HTTPException(status_code=404, detail="No history yet")
    return FileResponse(store.log_path, media_type="text/csv", filename="levtrendbot-history.csv")


@app.get("/api/tracking")
def tracking_view() -> dict:
    """Markouts per trade (positive = well timed) and the shadow check against the backtest rules."""
    return tracking.load(cfg)


@app.get("/api/selftest")
def selftest() -> dict:
    """End-to-end check that touches no saved state: live data, a one-year replay, and a simulated buy and sell."""
    from .brokers import SimBroker
    from .engine import live_step
    checks = []

    def check(name, fn):
        try:
            checks.append({"check": name, "ok": True, "detail": fn()})
        except Exception as e:
            checks.append({"check": name, "ok": False, "detail": repr(e)[:200]})

    now = int(time.time() * 1000)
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

    check("Live price data", _data)
    if bars:
        check("One-year replay of the rules (paper, in memory)", _replay)
    check("Order path: simulated buy then sell", _orders)
    check("Storage writable", lambda: {"data_dir": cfg.data_dir, "state_saved": bool(store.load())})
    ok = all(c["ok"] for c in checks)
    log("Self-test " + ("passed" if ok else "FAILED"))
    return {"ok": ok, "mode": cfg.mode, "broker": cfg.broker, "checks": checks}


@app.get("/api/replay")
def replay_view(scenario: str = "uptrend") -> dict:
    """Demo replay: made-up prices through the real engine, using today's risk settings. Touches no saved state."""
    from . import replay
    eff, _ = controls.effective(cfg)
    try:
        return replay.run(eff, scenario)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.get("/api/exchange")
def exchange_view() -> dict:
    """Fresh read-only connection check: keys, perps enabled, market, balance, position, contract step. No orders."""
    return _exchange(force=True) or {"venue": None, "detail": "BROKER is not kalshi; the bot is on its paper simulator."}


# ---- SHARPE hub ---------------------------------------------------------------

_summary_hits: list[float] = []


def _round_trips(hist: list[dict]) -> tuple[int, int, float]:
    """Closed trades (flat to flat), how many made money, and the balance when the open one began."""
    trades = wins = 0
    base = start = _base(store.load())
    was_in = False
    for r in hist:
        w, eq = float(r["weight"]), float(r["equity"])
        if w > 0 and not was_in:
            start, was_in = base, True
        elif w == 0 and was_in:
            trades, wins, was_in = trades + 1, wins + (eq > start), False
        if w == 0:
            base = eq
    return trades, wins, (start if was_in else base)


def build_summary() -> dict:
    """Version 1 of the SHARPE summary contract. Read-only numbers; no settings, tokens or controls."""
    st = store.load()
    eff, ctl = controls.effective(cfg)
    hist = store.history()
    daily = [r for r in hist if r.get("event") not in ("FLATTEN", "GUARD")]
    trades, wins, open_base = _round_trips(hist)
    in_pos = st.weight > 0
    base = _base(st)
    open_pnl = st.equity - open_base if in_pos else 0.0
    today = st.equity - float(daily[-2]["equity"]) if len(daily) >= 2 else 0.0
    sig = _signal_view(eff)
    fresh = sig is not None and sig["hours_since_close"] < 36
    issues = []
    if health["last_error"]:
        issues.append(str(health["last_error"])[:200])
    if st.halted:
        issues.append("stopped by the kill switch: " + st.halt_reason)
    if health["last_run"] is not None and not fresh:
        issues.append("price data is stale")
    last = activity[-1] if activity else None
    pos = []
    if in_pos:
        pos = [{"game": "BTC-USD perp", "market": f"BTC at ${st.last_close:,.0f}, {st.weight:.2f}x of the account (qty is dollars of BTC)",
                "side": "long", "qty": round(st.weight * st.equity), "avgCost": 0, "bid": 0,
                "value": round(st.weight * st.equity, 2), "pnl": round(open_pnl, 2)}]
    guard_txt = f", intraday guard at -{eff.guard_loss:.0%}" if eff.guard_loss > 0 else ""
    return {
        "v": 1, "strategy": "levtrend", "name": "BTC trend (levtrendbot)",
        "rules": (f"Long BTC only while it is above its 50, 100 or 200 day average. Size = signal x {eff.risk_target:.0%} "
                  f"risk dial / volatility, capped at {eff.max_leverage:g}x. Kill switch at -{eff.max_drawdown_halt:.0%}{guard_txt}.")[:199],
        "version": os.environ.get("RAILWAY_GIT_COMMIT_SHA", "")[:7], "started": health["started"], "now": int(time.time()),
        "mode": "live" if cfg.real_money else "paper", "liveEnabled": cfg.live_enabled, "paused": bool(ctl.get("paused")),
        "account": {"label": cfg.account_label, "ok": True, "buyingPower": round(st.equity, 2),
                    "note": "" if cfg.real_money else ("Kalshi demo exchange, test money" if cfg.live_ok else "paper balance, not real money")},
        "stake": f"{eff.risk_target:.0%} risk dial, {eff.max_leverage:g}x cap",
        "pnl": {"realized": round(st.equity - base - open_pnl, 2), "open": round(open_pnl, 2),
                "trades": trades, "wins": wins, "today": round(today, 2)},
        "positions": pos, "orders": 0, "bids": 0, "exits": 0, "games": [],
        "health": {"ok": not issues and health["last_run"] is not None, "issues": issues, "feedOk": fresh,
                   "lastEvent": (last or {}).get("msg", "")[:240], "lastEventAt": (last or {}).get("t", 0)},
        "dashboard": cfg.public_url,
        "equity": [{"t": (int(r["ts"]) + data.DAY_MS) // 1000, "v": round(float(r["equity"]) - base, 2)}
                   for r in daily[-300:]],
    }


@app.get("/api/summary")
def summary(authorization: str = Header(default="")) -> Response:
    """For the SHARPE hub only. Needs SHARPE_TOKEN (24+ characters); without one this address does not exist.
    The dashboard password is not accepted here, and this token opens nothing else."""
    import json
    head = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if len(cfg.sharpe_token) < 24:
        return Response(status_code=404, headers=head)
    now = time.time()
    _summary_hits[:] = [t for t in _summary_hits if now - t < 1]
    if len(_summary_hits) >= 4:
        return Response("too many requests", status_code=429, headers=head)
    _summary_hits.append(now)
    supplied = authorization[7:] if authorization.lower().startswith("bearer ") else ""
    if not hmac.compare_digest(supplied.encode(), cfg.sharpe_token.encode()):
        return Response("token required", status_code=401, headers={**head, "WWW-Authenticate": 'Bearer realm="levtrendbot summary"'})
    return Response(json.dumps(build_summary()), media_type="application/json", headers=head)


# ---- controls ---------------------------------------------------------------

@app.post("/api/run")
def run_now(x_run_token: str = Header(default="")) -> dict:
    if cfg.run_token and not cfg.dashboard_password and x_run_token != cfg.run_token:
        raise HTTPException(status_code=401, detail="bad token")
    try:
        return _run()
    except Exception as e:
        raise HTTPException(status_code=502, detail=repr(e)[:300])


@app.post("/api/control/{action}")
def control(action: str, body: dict = Body(default={})) -> dict:
    _require_control()
    with _lock:
        if action in ("pause", "resume"):
            c = controls.load(cfg)
            c["paused"] = action == "pause"
            controls.save(cfg, c)
            log("Paused: the bot holds its position and places no new trades" if c["paused"] else "Resumed")
            return c
        if action == "flatten":
            out = engine.flatten(cfg, store)
            log("Went flat by hand and paused" if out["flattened"] else "Already flat; paused")
            return out
        if action == "reset_halt":
            log("Kill switch reset by hand")
            return engine.reset_halt(cfg, store)
        if action == "risk":
            try:
                c = controls.set_risk(cfg, body.get("risk_target"))
            except (TypeError, ValueError) as e:
                raise HTTPException(status_code=400, detail=str(e))
            log("Risk dial set to " + ("server default" if c["risk_target"] is None else f"{c['risk_target']:.0%}"))
            return c
    raise HTTPException(status_code=404, detail="unknown action")


@app.post("/api/test_alert")
def test_alert() -> dict:
    _require_control()
    ok = _send("BTC trend bot: test message. Alerts are working.")
    log("Test alert " + ("sent" if ok else "failed"))
    return {"sent": ok}


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    with open(WEB, encoding="utf-8") as f:
        return f.read()
