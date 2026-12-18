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
from fastapi.responses import HTMLResponse, Response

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
    if cfg.dashboard_password and request.url.path != "/healthz":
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


def notify(row: dict, st) -> None:
    day = datetime.fromtimestamp(row["ts"] / 1000, tz=timezone.utc).strftime("%b %d")
    money = "REAL" if cfg.live_ok else "paper"
    sig = "n/a" if row["signal"] is None else f"{row['signal']:.2f}"
    text = (f"BTC trend bot ({money}) {day}: {row['event']}\n"
            f"BTC {row['close']:,.0f} | signal {sig} | position {row['weight']:.0%} of account\n"
            f"Balance ${st.equity:,.2f}")
    log(text.replace("\n", " | "))
    _send(text)


def _run() -> dict:
    with _lock:
        try:
            out = run_once(cfg, store, notify)
            health.update(last_run=int(time.time()), last_error=out.get("tracking_error") and "tracking: " + out["tracking_error"])
            if out["processed"]:
                log(f"Daily check done: {out['processed']} bar(s) processed")
            return out
        except Exception as e:                    # keep the loop alive; surface the error on the dashboard
            if health["last_error"] != repr(e)[:300]:
                log("Error: " + repr(e)[:200])
            health.update(last_run=int(time.time()), last_error=repr(e)[:300])
            raise


def _loop() -> None:
    while True:
        try:
            _run()
        except Exception:
            pass
        time.sleep(600)                           # idempotent, so polling every 10 minutes is safe


@app.on_event("startup")
def _start() -> None:
    log("Service started")
    threading.Thread(target=_loop, daemon=True).start()


# ---- read endpoints ---------------------------------------------------------

def _settings_view(c: Settings) -> dict:
    return {"mode": c.mode, "instrument": c.instrument, "risk_target": c.risk_target,
            "max_leverage": c.max_leverage, "fee_rate": c.fee_rate, "rebalance_band": c.rebalance_band,
            "max_drawdown_halt": c.max_drawdown_halt, "symbol": c.symbol, "broker": c.broker,
            "start_equity": c.start_equity, "hard_max_risk_target": HARD_MAX_RISK_TARGET,
            "hard_max_leverage": HARD_MAX_LEVERAGE}


@app.get("/healthz")
def healthz() -> dict:
    return {"ok": True}


@app.get("/api/status")
def status() -> dict:
    st = store.load()
    eff, _ = controls.effective(cfg)
    dd = st.equity / st.peak_equity - 1 if st.peak_equity else 0.0
    return {"strategy": "btc-trend", "settings": _settings_view(eff), "state": asdict(st),
            "drawdown": round(dd, 4), "pnl": round(st.equity - cfg.start_equity, 2), "health": health}


def _signal_view(eff: Settings) -> dict | None:
    bars = engine.last_bars
    if len(bars) < max(MA_WINDOWS):
        return None
    closes = [b["close"] for b in bars]
    info = target_weight(closes[-(LOOKBACK_BARS + 1):], eff.risk_target, eff.max_leverage)
    mas = [{"days": n, "average": sum(closes[-n:]) / n, "above": closes[-1] > sum(closes[-n:]) / n} for n in MA_WINDOWS]
    return {"price": closes[-1], "bar_ts": bars[-1]["ts"], "averages": mas, "signal": info["signal"],
            "volatility": info["vol"], "target": info["target"]}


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
    checklist = [
        {"item": "Paper run of at least 30 days", "ok": days >= 30, "detail": f"{days:.0f} day(s) so far"},
        {"item": "Rules vs bot check is clean", "ok": shadow.get("ok") is True, "detail": f"{shadow.get('bars_compared', 0)} day(s) compared"},
        {"item": "No errors on the last check", "ok": health["last_run"] is not None and not health["last_error"], "detail": health["last_error"] or ""},
        {"item": "Phone alerts on", "ok": bool(cfg.telegram_token and cfg.telegram_chat_id), "detail": ""},
        {"item": "Dashboard password set", "ok": bool(cfg.dashboard_password), "detail": "", "live": True},
        {"item": "Exchange module installed", "ok": cfg.live_venue, "detail": "none in this build", "live": True},
        {"item": "Live mode requested (MODE=live)", "ok": cfg.mode == "live", "detail": "", "live": True},
        {"item": "Live lock opened (LIVE_ENABLED=true)", "ok": cfg.live_enabled, "detail": "", "live": True},
    ]
    return {
        "money": "live" if cfg.live_ok else "paper",
        "state": asdict(st), "pnl": round(st.equity - cfg.start_equity, 2),
        "drawdown": round(st.equity / st.peak_equity - 1 if st.peak_equity else 0.0, 4),
        "settings": _settings_view(eff), "base_risk_target": cfg.risk_target, "controls": ctl,
        "controls_enabled": bool(cfg.dashboard_password),
        "signal": _signal_view(eff), "next_check": next_close, "health": health,
        "history": [{"ts": int(r["ts"]), "equity": float(r["equity"]), "weight": float(r["weight"]),
                     "close": float(r["close"]), "event": r["event"], "traded": float(r["traded"] or 0),
                     "note": r.get("note", "")} for r in hist],
        "reference": _reference(eff), "tracking": t, "checklist": checklist,
        "alerts_on": bool(cfg.telegram_token and cfg.telegram_chat_id), "activity": activity[-60:][::-1],
    }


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
