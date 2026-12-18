import random

import pytest

from trendbot import data, engine, tracking
from trendbot.brokers import SimBroker, get_broker
from trendbot.config import Settings
from trendbot.engine import State, Store, live_step, run_once, step

DAY = data.DAY_MS
T0 = 1_700_000_000_000 // DAY * DAY + 8 * 3_600_000


def bars(n=420, drift=0.002, vol=0.02, seed=3):
    random.seed(seed)
    p, out = 20_000.0, []
    for i in range(n):
        p *= 1 + random.gauss(drift, vol)
        out.append({"ts": T0 + i * DAY, "close": p, "low": p * 0.99})
    return out


def test_unknown_broker_is_refused():
    with pytest.raises(ValueError):
        get_broker(Settings(broker="some-exchange"))


def test_live_path_tracks_paper_path():
    """The broker-driven path must make the same decisions as the tested simulator."""
    b = bars()
    cfg = Settings(fee_rate=0.0005, risk_target=0.3, max_drawdown_halt=0.99)
    paper = State(equity=100.0, peak_equity=100.0, last_close=b[249]["close"])
    live = State(equity=100.0, peak_equity=100.0, last_close=b[249]["close"])
    broker = SimBroker(cash=100.0, fee_rate=0.0005, slippage=0.0)
    for i in range(250, len(b)):
        closes = [x["close"] for x in b[max(0, i - 260):i + 1]]
        p = step(paper, cfg, closes, b[i])
        l = live_step(live, cfg, closes, b[i], broker)
        assert l["weight"] == pytest.approx(p["weight"], abs=0.02)
    assert live.equity == pytest.approx(paper.equity, rel=0.01)
    assert live.trades > 5


def test_live_path_never_exceeds_cap_and_records_slippage():
    b = bars(vol=0.003, drift=0.003)
    cfg = Settings(instrument="perp", risk_target=0.9, max_leverage=2.0, fee_rate=0.0005, max_drawdown_halt=0.99)
    st = State(equity=100.0, peak_equity=100.0, last_close=b[249]["close"])
    broker = SimBroker(cash=100.0, slippage=0.001)
    rows = [live_step(st, cfg, [x["close"] for x in b[max(0, i - 260):i + 1]], b[i], broker) for i in range(250, len(b))]
    assert max(r["weight"] for r in rows) <= 2.0 + 0.05          # drift between rebalances only
    trades = [r for r in rows if r["traded"]]
    assert trades and all(r["slippage"] == pytest.approx(0.001, abs=1e-6) for r in trades)


def _patch_data(monkeypatch, all_bars):
    monkeypatch.setattr(data, "daily_bars", lambda sym, start, now=None: [x for x in all_bars if x["ts"] + DAY <= now])
    monkeypatch.setattr(data, "funding_by_bar", lambda *a, **k: {})
    monkeypatch.setattr(data, "hourly_close", lambda sym, ts: 21_000.0)


def test_run_once_catches_up_is_idempotent_and_tracks(monkeypatch, tmp_path):
    b = bars()
    _patch_data(monkeypatch, b)
    cfg = Settings(data_dir=str(tmp_path), fee_rate=0.0005, risk_target=0.3, max_drawdown_halt=0.99)
    store = Store(cfg)
    now = b[300]["ts"] + DAY + 60_000
    assert run_once(cfg, store, now_ms=now)["processed"] == 1          # first run: latest bar only
    assert run_once(cfg, store, now_ms=now)["processed"] == 0          # same bar again: nothing
    later = b[340]["ts"] + DAY + 60_000
    out = run_once(cfg, store, now_ms=later)                           # 40 days of downtime
    assert out["processed"] == 40 and out["tracking_error"] is None
    t = tracking.load(cfg)
    assert t["shadow"]["ok"] is True and t["shadow"]["bars_compared"] == 41
    assert t["shadow"]["max_position_gap"] == 0
    assert t["markout_summary"]["trades"] >= 1
    first = next(iter(t["markouts"].values()))
    assert "1d" in first and "1h" in first


def test_markout_sign(monkeypatch, tmp_path):
    cfg = Settings(data_dir=str(tmp_path))
    b = [{"ts": T0 + i * DAY, "close": 100.0 + i, "low": 99.0} for i in range(12)]   # price rises 1 per day
    hist = [{"ts": T0, "close": 100.0, "traded": 0.2, "fill_price": 100.0, "slippage": 0.0},
            {"ts": T0 + DAY, "close": 101.0, "traded": -0.2, "fill_price": 101.0, "slippage": 0.0}]
    t = tracking.update_markouts(cfg, hist, b, now_ms=T0 + 11 * DAY, hourly=lambda ts: None)
    buy, sell = t["markouts"][str(T0)], t["markouts"][str(T0 + DAY)]
    assert buy["1d"] > 0 and buy["7d"] > buy["1d"]      # bought before a rise: good
    assert sell["1d"] < 0                               # sold before a rise: bad


def test_stale_data_is_refused(monkeypatch, tmp_path):
    b = bars()
    _patch_data(monkeypatch, b)
    monkeypatch.setattr(data, "daily_bars", lambda sym, start, now=None: b[:300])
    cfg = Settings(data_dir=str(tmp_path))
    with pytest.raises(RuntimeError, match="stale"):
        run_once(cfg, Store(cfg), now_ms=b[299]["ts"] + 5 * DAY)
