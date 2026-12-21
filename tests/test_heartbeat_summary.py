from dataclasses import replace

import pytest

from trendbot.config import Settings
from trendbot.engine import State, Store, flatten, guard_cut, run_once, step
from test_dashboard import DAY, _client, at, bars, world  # noqa: F401  (fixtures)

TOKEN = "t" * 32


def _closes(n=300, g=1.01):
    return [100 * g ** i for i in range(n)]


def test_slippage_is_charged_on_every_paper_fill_and_tracked():
    cfg = Settings(instrument="perp", risk_target=0.75, max_leverage=3.75, fee_rate=0.0005, rebalance_band=0.0)
    closes = _closes()
    bar = {"ts": 1, "close": closes[-1], "low": closes[-1]}
    a, b = State(equity=100.0, peak_equity=100.0), State(equity=100.0, peak_equity=100.0)
    ra, rb = step(a, cfg, closes, bar), step(b, replace(cfg, slippage=0.001), closes, bar)
    assert ra["event"] == rb["event"] == "BUY" and ra["slippage"] == 0 and ra["fill_price"] == closes[-1]
    assert rb["fill_price"] == pytest.approx(closes[-1] * 1.001) and rb["slippage"] == 0.001   # buys fill higher
    assert a.equity - b.equity == pytest.approx(rb["weight"] * 0.001 * 100) and b.slippage_paid == pytest.approx(a.equity - b.equity)
    c = replace(cfg, slippage=0.001, guard_loss=0.05)
    before = b.equity
    g = guard_cut(b, c, closes[-1] * 0.95)
    assert g and g["fill_price"] == pytest.approx(closes[-1] * 0.95 * 0.999) and b.slippage_paid > before - a.equity   # sells fill lower


def test_old_state_files_without_the_new_field_still_load(tmp_path):
    cfg = Settings(data_dir=str(tmp_path))
    (tmp_path / "state.json").write_text('{"equity": 123.0, "weight": 0.0, "peak_equity": 123.0}')
    assert Store(cfg).load().slippage_paid == 0.0


def test_flatten_charges_slippage_too(world):
    b, cfg, store = world
    cfg = replace(cfg, slippage=0.002)
    run_once(cfg, store, now_ms=at(b, 300)); run_once(cfg, store, now_ms=at(b, 310))
    st = store.load()
    out = flatten(cfg, store)
    assert out["flattened"] and st.equity - store.load().equity == pytest.approx(st.weight * st.equity * (cfg.fee_rate + 0.002))


def test_heartbeat_goes_out_on_a_quiet_day_but_not_on_a_trade_day(monkeypatch, tmp_path, world):
    b, _, _ = world
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x"); monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    monkeypatch.setenv("REBALANCE_BAND", "0.5")
    client, app = _client(monkeypatch, tmp_path)
    sent = []
    monkeypatch.setattr(app, "_send", lambda text: sent.append(text) or True)
    monkeypatch.setattr(app, "run_once", lambda c, s, n: run_once(c, s, n, now_ms=now[0]))
    now = [at(b, 300)]; app._run()
    quiet = trade = 0
    for i in range(301, 330):
        now[0] = at(b, i); sent.clear(); app._run()
        row = app.store.load().last
        assert len(sent) == 1                                   # exactly one message per daily check
        if row["event"]:
            trade += 1; assert "no trade" not in sent[0] and row["event"] in sent[0]
        else:
            quiet += 1; assert "daily check, no trade" in sent[0] and "Balance $" in sent[0] and "of 3 averages" in sent[0]
    assert quiet > 0
    sent.clear(); app._run()                                    # same bar again: nothing new, so no message
    assert sent == []
    now[0] = at(b, 340); sent.clear(); app._run()               # catching up 10 missed days: no flood
    assert len(sent) == 0


def test_heartbeat_can_be_turned_off(monkeypatch, tmp_path, world):
    b, _, _ = world
    monkeypatch.setenv("HEARTBEAT", "off"); monkeypatch.setenv("REBALANCE_BAND", "5")
    client, app = _client(monkeypatch, tmp_path)
    sent = []
    monkeypatch.setattr(app, "_send", lambda text: sent.append(text) or True)
    monkeypatch.setattr(app, "run_once", lambda c, s, n: run_once(c, s, n, now_ms=at(b, 300)))
    app._run()
    assert sent == []


def test_summary_needs_its_own_token_and_opens_nothing_else(monkeypatch, tmp_path, world):
    client, app = _client(monkeypatch, tmp_path, password="s3cret")
    assert client.get("/api/summary").status_code == 404                           # no token set: does not exist
    monkeypatch.setenv("SHARPE_TOKEN", "short")
    client, app = _client(monkeypatch, tmp_path, password="s3cret")
    assert client.get("/api/summary", headers={"Authorization": "Bearer short"}).status_code == 404
    monkeypatch.setenv("SHARPE_TOKEN", TOKEN)
    client, app = _client(monkeypatch, tmp_path, password="s3cret")
    assert client.get("/api/summary").status_code == 401
    assert client.get("/api/summary", auth=("x", "s3cret")).status_code == 401     # the dashboard password is not accepted
    app._summary_hits.clear()
    assert client.get("/api/summary", headers={"Authorization": "Bearer " + "u" * 32}).status_code == 401
    ok = client.get("/api/summary", headers={"Authorization": "Bearer " + TOKEN})
    assert ok.status_code == 200 and TOKEN not in ok.text and "s3cret" not in ok.text
    for path in ("/", "/api/overview", "/api/status"):                             # the token opens only the summary
        assert client.get(path, headers={"Authorization": "Bearer " + TOKEN}).status_code == 401
    assert client.post("/api/control/pause", headers={"Authorization": "Bearer " + TOKEN}).status_code == 401
    app._summary_hits.clear()
    codes = [client.get("/api/summary", headers={"Authorization": "Bearer " + TOKEN}).status_code for _ in range(6)]
    assert codes.count(200) == 4 and codes.count(429) == 2                         # rate limited


def test_summary_matches_the_contract_and_the_books(monkeypatch, tmp_path, world):
    b, _, _ = world
    monkeypatch.setenv("SHARPE_TOKEN", TOKEN); monkeypatch.setenv("PUBLIC_URL", "https://example.up.railway.app")
    monkeypatch.setenv("RISK_TARGET", "0.3"); monkeypatch.setenv("MAX_DRAWDOWN_HALT", "0.99")
    client, app = _client(monkeypatch, tmp_path)
    get = lambda: (app._summary_hits.clear(), client.get("/api/summary", headers={"Authorization": "Bearer " + TOKEN}).json())[1]
    s = get()
    assert s["v"] == 1 and s["mode"] == "paper" and s["positions"] == [] and s["games"] == [] and s["orders"] == 0
    assert s["pnl"] == {"realized": 0.0, "open": 0.0, "trades": 0, "wins": 0, "today": 0.0} and s["account"]["buyingPower"] == app.cfg.start_equity == 125.0
    for i in (300, 310, 330, 360, 400):
        run_once(app.cfg, app.store, now_ms=at(b, i))
    s, st = get(), app.store.load()
    total = st.equity - app.cfg.start_equity
    assert s["pnl"]["realized"] + s["pnl"]["open"] == pytest.approx(total, abs=0.02)   # the two always add up to the books
    assert s["equity"][-1]["v"] == pytest.approx(total, abs=0.01) and len(s["equity"]) <= 300
    assert s["pnl"]["wins"] <= s["pnl"]["trades"] and len(s["rules"]) < 200
    if st.weight > 0:
        p = s["positions"][0]
        assert p["side"] == "long" and p["value"] == pytest.approx(st.weight * st.equity, abs=0.01) and p["pnl"] == s["pnl"]["open"]
    else:
        assert s["positions"] == [] and s["pnl"]["open"] == 0
    assert s["dashboard"] == "https://example.up.railway.app" and s["account"]["label"] == "levtrend-paper"
    assert set(s) >= {"strategy", "name", "started", "now", "liveEnabled", "paused", "stake", "health"}
