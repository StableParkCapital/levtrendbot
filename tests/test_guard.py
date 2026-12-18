import random

import pytest

from trendbot import controls, data, tracking
from trendbot.brokers import SimBroker
from trendbot.config import Settings
from trendbot.engine import State, Store, guard_check, guard_cut, run_once, step

DAY = data.DAY_MS
T0 = 1_700_000_000_000 // DAY * DAY + 8 * 3_600_000
PERP = dict(instrument="perp", risk_target=0.75, max_leverage=3.75, fee_rate=0.0005, max_drawdown_halt=0.99,
            guard_loss=0.12, guard_keep=0.5)


def held(weight=3.0, equity=100.0, price=50_000.0):
    return State(equity=equity, peak_equity=equity, weight=weight, last_bar_ts=T0, last_close=price, day_equity=equity)


def test_defaults_off_for_spot_on_for_perp(monkeypatch):
    monkeypatch.delenv("GUARD_LOSS", raising=False)
    monkeypatch.setenv("INSTRUMENT", "spot")
    assert Settings.from_env().guard_loss == 0.0
    monkeypatch.setenv("INSTRUMENT", "perp")
    cfg = Settings.from_env()
    assert cfg.guard_loss == 0.12 and cfg.guard_keep == 0.5
    monkeypatch.setenv("GUARD_KEEP", "7")
    assert Settings.from_env().guard_keep == 1.0


def test_does_nothing_above_the_threshold_or_when_flat_or_off():
    cfg = Settings(**PERP)
    st = held()
    assert guard_cut(st, cfg, 50_000 * 0.97) is None            # 3x and -3% is a 9% loss: under 12%
    assert st.weight == 3.0 and st.equity == 100.0
    assert guard_cut(held(weight=0.0), cfg, 10_000) is None
    assert guard_cut(held(), Settings(**{**PERP, "guard_loss": 0.0}), 10_000) is None


def test_cuts_to_half_once_per_day_with_exact_accounting():
    cfg = Settings(**PERP)
    st = held()
    price = 50_000 * 0.95                                        # 3x and -5% = 15% loss
    row = guard_cut(st, cfg, price)
    assert row["event"] == "GUARD" and row["traded"] < 0
    eq_before_fee = 100 * (1 + 3.0 * -0.05)                      # 85
    w_drift = 3.0 * 0.95 / 0.85                                  # leverage rose as the price fell
    fee = w_drift * 0.5 * 0.0005 * eq_before_fee
    assert st.equity == pytest.approx(eq_before_fee - fee)
    assert st.weight == pytest.approx(w_drift * 0.5)
    assert st.last_close == price and st.guard_bar == T0
    assert guard_cut(st, cfg, price * 0.8) is None               # already acted on this daily bar


def test_next_daily_check_marks_from_the_guard_price_and_rearms():
    cfg = Settings(**PERP)
    closes = [50_000.0] * 260
    st = held()
    guard_cut(st, cfg, 47_500.0)
    eq, w = st.equity, st.weight
    step(st, cfg, closes + [45_000.0], {"ts": T0 + DAY, "close": 45_000.0, "low": 45_000.0}, hold=True)
    assert st.equity == pytest.approx(eq * (1 + w * (45_000 / 47_500 - 1)))   # only the kept half rode the rest down
    assert st.day_equity == st.equity and st.guard_bar != st.last_bar_ts     # armed again for the new day


def test_keep_zero_goes_flat():
    st = held()
    guard_cut(st, Settings(**{**PERP, "guard_keep": 0.0}), 47_000.0)
    assert st.weight == 0.0


def test_guard_only_ever_reduces_risk():
    random.seed(5)
    cfg = Settings(**PERP)
    for _ in range(300):
        st = held(weight=random.uniform(0.1, 3.75))
        w0 = st.weight
        price = 50_000 * random.uniform(0.6, 1.2)
        before_lev_now = w0 * (price / 50_000) / (1 + w0 * (price / 50_000 - 1)) if 1 + w0 * (price / 50_000 - 1) > 0 else None
        row = guard_cut(st, cfg, price)
        if row:
            assert before_lev_now is not None and st.weight < before_lev_now and row["traded"] < 0
        else:
            assert st.weight == w0


def bars(n=420, seed=3):
    random.seed(seed)
    p, out = 20_000.0, []
    for i in range(n):
        p *= 1 + random.gauss(0.002, 0.012)
        out.append({"ts": T0 + i * DAY, "close": p, "low": p * 0.995})
    return out


def test_bot_guard_is_logged_and_the_rules_replay_still_matches(monkeypatch, tmp_path):
    b = bars()
    monkeypatch.setattr(data, "daily_bars", lambda sym, start, now=None: [x for x in b if x["ts"] + DAY <= now])
    monkeypatch.setattr(data, "funding_by_bar", lambda *a, **k: {})
    monkeypatch.setattr(data, "hourly_close", lambda sym, ts: None)
    cfg = Settings(data_dir=str(tmp_path), **PERP)
    store = Store(cfg)
    at = lambda i: b[i]["ts"] + DAY + 60_000
    run_once(cfg, store, now_ms=at(300))
    run_once(cfg, store, now_ms=at(320))
    st = store.load()
    assert st.weight > 1.0
    assert guard_check(cfg, store, st.last_close * 0.999) is None            # tiny dip: nothing
    row = guard_check(cfg, store, st.last_close * (1 - 0.13 / st.weight))    # a 13% account loss
    assert row and row["event"] == "GUARD"
    assert guard_check(cfg, store, st.last_close * 0.5) is None              # once per day
    assert store.history()[-1]["event"] == "GUARD"
    run_once(cfg, store, now_ms=at(340))
    sh = tracking.load(cfg)["shadow"]
    assert sh["ok"] is True and sh["manual_since"] is None and sh["bars_compared"] == 41
    assert sh["max_position_gap"] < 1e-6 and sh["max_equity_gap"] < 1e-6
    assert any(k.endswith(":guard") for k in tracking.load(cfg)["markouts"])


def test_guard_works_while_paused(tmp_path):
    cfg = Settings(data_dir=str(tmp_path), **PERP)
    store = Store(cfg)
    store.save(held(), [])
    c = controls.load(cfg); c["paused"] = True; controls.save(cfg, c)
    assert guard_check(cfg, store, 50_000 * 0.95)["event"] == "GUARD"


def test_guard_through_a_broker(monkeypatch, tmp_path):
    from trendbot import engine
    cfg = Settings(data_dir=str(tmp_path), broker="sim", **PERP)
    broker = SimBroker(cash=100.0, fee_rate=0.0005, slippage=0.001)
    broker.submit_market(300.0, 50_000.0)                                    # 3x long
    monkeypatch.setitem(engine._brokers, "sim", broker)
    eq0 = broker.account(50_000.0).equity
    store = Store(cfg)
    store.save(State(equity=eq0, peak_equity=eq0, weight=3.0, last_bar_ts=T0, last_close=50_000.0, day_equity=eq0), [])
    assert guard_check(cfg, store, 50_000 * 0.98) is None
    pos_before = broker.account(47_500.0).position_usd
    row = guard_check(cfg, store, 47_500.0)
    assert row["event"] == "GUARD" and row["slippage"] > 0
    assert broker.account(47_500.0).position_usd == pytest.approx(pos_before * 0.5, rel=1e-6)
    assert guard_check(cfg, store, 40_000.0) is None
