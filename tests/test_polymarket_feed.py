import re
from dataclasses import replace
from pathlib import Path

import pytest

from trendbot import data, polymarket as pm
from trendbot.config import Settings
from trendbot.engine import State, step

H, D = pm.HOUR_MS, pm.DAY_MS
LIST = 1_785_542_400_000                       # 1 Aug 2026 00:00 UTC
BAR0 = LIST + 8 * H                            # first 08:00 UTC bar after the listing


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(pm, "_inst", None)
    monkeypatch.setattr(pm, "_hours", {})
    monkeypatch.setattr(pm, "_funding", {})
    calls = []

    def get(path, **q):
        calls.append(path)
        if path == "/v1/info/instruments":
            return [{"instrument_id": 6, "symbol": "BTC-USD", "category": "crypto", "ui_live_time": LIST,
                     "max_leverage": 50, "liquidation_fee": "0.01", "min_notional": "10"}]
        if path == "/v1/info/tickers":
            return [{"symbol": "BTC-USD", "mark_price": "45000.5", "index_price": "44990", "funding_rate": "0.0000125",
                     "next_funding": LIST}]
        if path == "/v1/info/fees":
            return {"fee_schedule": [{"instrument_type": "perpetual", "category": "crypto", "taker_fee_rate": "0.0005",
                                      "maker_fee_rate": "0.0002"}]}
        if path == "/v1/info/klines":
            start = q["start_timestamp"]
            rows = [[t, "0", "0", str(100 + (t - LIST) // H - 1), str(100 + (t - LIST) // H), "1", 1]
                    for t in range(start, LIST + 80 * H, H)][:30]            # small pages, to exercise paging
            return {"data": rows, "more": bool(rows) and rows[-1][0] + H < LIST + 80 * H}
        if path == "/v1/info/funding":
            rows = [{"funding_rate": "0.00001", "timestamp": t + 23}
                    for t in range(LIST + H, LIST + 80 * H, H) if q["start_timestamp"] <= t <= q["end_timestamp"]]
            return {"data": rows[::-1], "more": False}
        raise AssertionError(path)

    monkeypatch.setattr(pm, "_get", get)
    return calls


def test_daily_bars_close_at_0800_utc_and_drop_unfinished_days(fake):
    now = LIST + 80 * H
    bars = pm.daily_bars("BTC-USD", now)
    assert [b["ts"] for b in bars] == [BAR0, BAR0 + D, BAR0 + 2 * D]       # the first 8 hours are not a full day
    assert bars[0]["close"] == 100 + 31 and bars[0]["low"] == 100 + 8 - 1   # last hour's close, lowest hourly low
    assert pm.hourly_close("BTC-USD", LIST + 10 * H) == 100 + 9


def test_funding_is_summed_into_the_bar_it_was_paid_in(fake):
    f = pm.funding_by_bar("BTC-USD", LIST, LIST + 80 * H)
    assert f[BAR0] == pytest.approx(24 * 0.00001)                           # hours ending 09:00 .. 08:00 next day
    assert sum(f.values()) == pytest.approx(79 * 0.00001)
    n = len(fake)
    pm.funding_by_bar("BTC-USD", LIST, LIST + 76 * H)                       # already cached: no new history calls
    assert fake[n:].count("/v1/info/funding") == 0


def test_venue_terms_follow_the_published_rule(fake):
    v = pm.venue()
    assert v["maintenance_margin"] == pytest.approx(0.01) and v["taker_fee"] == 0.0005 and v["min_order_usd"] == 10
    assert v["funding_rate_year"] == pytest.approx(0.0000125 * 24 * 365) and pm.last_price() == 45000.5


def test_price_source_splices_venue_bars_onto_the_long_history(fake, monkeypatch):
    old = [{"ts": BAR0 + k * D, "close": 1.0, "low": 1.0} for k in range(-5, 2)]
    monkeypatch.setattr(data, "_deribit_daily_bars", lambda s, a, b: list(old))
    monkeypatch.setattr(data, "SOURCE", "polymarket")
    bars = data.daily_bars("BTC-PERPETUAL", BAR0 - 10 * D, LIST + 80 * H)
    assert [b["ts"] for b in bars] == [BAR0 + k * D for k in range(-5, 3)]  # sorted, no gaps, one extra venue bar
    assert all(b["close"] == 1.0 for b in bars[:5]) and all(b["close"] > 100 for b in bars[5:])
    monkeypatch.setattr(data, "SOURCE", "deribit")
    assert data.daily_bars("BTC-PERPETUAL", BAR0 - 10 * D, LIST + 80 * H) == old
    with pytest.raises(ValueError):
        data.use("binance")


def test_module_is_read_only_public_data():
    src = Path(pm.__file__).read_text()
    paths = set(re.findall(r'"(/v1/[^"]+)"', src))
    assert paths and all(p.startswith("/v1/info/") for p in paths)          # public market data only
    for word in ("requests.post", "requests.put", "requests.delete", "api_key", "secret", "signature", "/v1/account",
                 "/v1/order", "private"):
        assert word not in src.lower(), word


def test_orders_below_the_venue_minimum_are_skipped():
    cfg = Settings(instrument="perp", risk_target=0.75, max_leverage=3.75, fee_rate=0.0005, rebalance_band=0.0)
    closes = [100 * 1.01 ** i for i in range(300)]
    bar = {"ts": 1, "close": closes[-1], "low": closes[-1]}
    big, small = State(equity=100.0, peak_equity=100.0), State(equity=1.0, peak_equity=1.0)
    assert step(big, replace(cfg, min_order_usd=10), closes, bar)["event"] == "BUY"
    assert step(small, replace(cfg, min_order_usd=10), closes, bar)["event"] == ""      # under $10: no trade
    assert step(State(equity=1.0, peak_equity=1.0), cfg, closes, bar)["event"] == "BUY"
