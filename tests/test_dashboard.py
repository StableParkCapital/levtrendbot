import base64
import csv
import importlib
import random

import pytest

from trendbot import controls, data, engine, tracking
from trendbot.config import Settings
from trendbot.engine import State, Store, flatten, reset_halt, run_once, step

DAY = data.DAY_MS
T0 = 1_700_000_000_000 // DAY * DAY + 8 * 3_600_000


def bars(n=420, drift=0.002, vol=0.02, seed=3):
    random.seed(seed)
    p, out = 20_000.0, []
    for i in range(n):
        p *= 1 + random.gauss(drift, vol)
        out.append({"ts": T0 + i * DAY, "close": p, "low": p * 0.99})
    return out


@pytest.fixture
def world(monkeypatch, tmp_path):
    b = bars()
    monkeypatch.setattr(data, "daily_bars", lambda sym, start, now=None: [x for x in b if x["ts"] + DAY <= now])
    monkeypatch.setattr(data, "funding_by_bar", lambda *a, **k: {})
    monkeypatch.setattr(data, "hourly_close", lambda sym, ts: 21_000.0)
    cfg = Settings(data_dir=str(tmp_path), fee_rate=0.0005, risk_target=0.3, max_drawdown_halt=0.99)
    return b, cfg, Store(cfg)


def at(b, i):
    return b[i]["ts"] + DAY + 60_000


def test_pause_holds_position_and_resume_trades_again(world):
    b, cfg, store = world
    run_once(cfg, store, now_ms=at(b, 300))
    run_once(cfg, store, now_ms=at(b, 310))
    held = store.load().weight
    assert held > 0
    c = controls.load(cfg); c["paused"] = True; controls.save(cfg, c)
    out = run_once(cfg, store, now_ms=at(b, 330))
    rows = store.history()[-out["processed"]:]
    assert all(float(r["traded"]) == 0 and r["note"] == "paused" for r in rows)
    c["paused"] = False; controls.save(cfg, c)
    trades_before = store.load().trades
    run_once(cfg, store, now_ms=at(b, 380))
    assert store.load().trades > trades_before


def test_pause_does_not_block_the_kill_switch():
    cfg = Settings(risk_target=0.9, max_drawdown_halt=0.10)
    up = [100 * 1.004 ** i for i in range(300)]
    series = up + [up[-1] * 0.93 ** k for k in range(1, 8)]
    st = State(equity=100.0, peak_equity=100.0, last_close=series[249])
    for i in range(250, 300):
        step(st, cfg, series[max(0, i - 260):i + 1], {"ts": i, "close": series[i], "low": series[i]})
    assert st.weight > 0
    for i in range(300, len(series)):                       # paused through a crash
        step(st, cfg, series[max(0, i - 260):i + 1], {"ts": i, "close": series[i], "low": series[i]}, hold=True)
    assert st.halted and st.weight == 0


def test_flatten_sells_pauses_and_charges_a_fee(world):
    b, cfg, store = world
    run_once(cfg, store, now_ms=at(b, 300))
    run_once(cfg, store, now_ms=at(b, 310))
    before = store.load()
    out = flatten(cfg, store)
    after = store.load()
    assert out["flattened"] and after.weight == 0 and after.equity < before.equity
    assert controls.load(cfg)["paused"] is True
    assert store.history()[-1]["event"] == "FLATTEN"
    assert flatten(cfg, store)["flattened"] is False        # second call is a no-op


def test_risk_dial_is_clamped_and_applied(world):
    b, cfg, store = world
    with pytest.raises(ValueError):
        controls.set_risk(cfg, 5.0)
    controls.set_risk(cfg, 0.6)
    eff, _ = controls.effective(cfg)
    assert eff.risk_target == 0.6 and eff.max_leverage == cfg.max_leverage    # cap is not a dashboard control
    run_once(cfg, store, now_ms=at(b, 300))
    assert store.history()[-1]["note"] == "risk=0.6"
    controls.set_risk(cfg, None)
    assert controls.effective(cfg)[0].risk_target == cfg.risk_target


def test_reset_halt_restarts_drawdown_from_current_balance(world):
    b, cfg, store = world
    run_once(cfg, store, now_ms=at(b, 300))
    st = store.load(); st.halted, st.halt_reason, st.peak_equity = True, "drawdown", 500.0
    store.save(st, [])
    reset_halt(cfg, store)
    st = store.load()
    assert not st.halted and st.peak_equity == st.equity


def test_shadow_stops_comparing_once_a_manual_control_is_used(world):
    b, cfg, store = world
    run_once(cfg, store, now_ms=at(b, 300))
    run_once(cfg, store, now_ms=at(b, 310))
    c = controls.load(cfg); c["paused"] = True; controls.save(cfg, c)
    run_once(cfg, store, now_ms=at(b, 330))
    sh = tracking.load(cfg)["shadow"]
    assert sh["ok"] is True and sh["bars_compared"] == 11 and sh["manual_since"] == b[311]["ts"]


def test_history_file_from_an_older_version_is_upgraded(world):
    b, cfg, store = world
    old = ["ts", "close", "signal", "vol", "target", "weight", "traded", "equity", "event"]
    with open(store.log_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=old); w.writeheader()
        w.writerow({"ts": b[299]["ts"], "close": 1, "signal": 0, "vol": 0.5, "target": 0, "weight": 0, "traded": 0, "equity": 100, "event": ""})
    run_once(cfg, store, now_ms=at(b, 300))
    h = store.history()
    assert len(h) == 2 and "note" in h[0] and h[1]["note"] == "" and h[0]["equity"] == "100"


def test_live_request_without_a_venue_stays_on_paper(monkeypatch):
    for k, v in {"MODE": "live", "LIVE_ENABLED": "true", "DASHBOARD_PASSWORD": "pw"}.items():
        monkeypatch.setenv(k, v)
    cfg = Settings.from_env()
    assert not cfg.live_venue and not cfg.live_ok and engine._broker_for(cfg) is None


def _client(monkeypatch, tmp_path, password=""):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DASHBOARD_PASSWORD", password)
    import trendbot.app as appmod
    appmod = importlib.reload(appmod)
    monkeypatch.setattr(appmod, "_loop", lambda: None)       # no background network calls in tests
    return TestClient(appmod.app), appmod


def test_controls_are_off_without_a_password(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path)
    assert client.get("/api/overview").status_code == 200
    assert client.post("/api/control/pause").status_code == 403
    assert client.post("/api/control/flatten").status_code == 403


def test_password_guards_everything_and_enables_controls(monkeypatch, tmp_path):
    client, _ = _client(monkeypatch, tmp_path, password="s3cret")
    assert client.get("/").status_code == 401
    assert client.get("/api/overview").status_code == 401
    assert client.post("/api/control/pause").status_code == 401
    assert client.get("/healthz").status_code == 200
    bad = {"Authorization": "Basic " + base64.b64encode(b"me:wrong").decode()}
    assert client.get("/api/overview", headers=bad).status_code == 401
    ok = {"Authorization": "Basic " + base64.b64encode(b"me:s3cret").decode()}
    assert client.get("/", headers=ok).status_code == 200
    assert client.post("/api/control/pause", headers=ok).json()["paused"] is True
    assert client.get("/api/overview", headers=ok).json()["controls"]["paused"] is True
    assert client.post("/api/control/risk", headers=ok, json={"risk_target": 9}).status_code == 400
    assert client.post("/api/control/nonsense", headers=ok).status_code == 404
