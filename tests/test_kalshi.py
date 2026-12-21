import base64
import json
import os
from dataclasses import replace

import pytest

from trendbot import kalshi
from trendbot.config import Settings
from trendbot.engine import State, Store, _brokers, flatten, live_step, run_once
from trendbot.kalshi import KalshiBroker, KalshiError, UncertainOrder
from test_dashboard import DAY, at, bars, world  # noqa: F401

TICKER = "KXBTCPERP"


class Exchange:
    """A tiny stand-in for Kalshi's /margin API: one market, one account, immediate fills at the touch."""

    def __init__(self, equity=125.0, bid=449.5, ask=450.5, step_fractional=True):
        self.cash, self.pos, self.bid, self.ask = equity, 0.0, bid, ask
        self.fractional, self.enabled, self.status, self.halts, self.open = step_fractional, True, "active", [], True
        self.others, self.calls, self.orders, self.fail, self.fee_rate = [], [], [], None, 0.001

    @property
    def mid(self):
        return (self.bid + self.ask) / 2

    def equity(self):
        return self.cash + self.pos * self.mid

    def __call__(self, method, path, params, body):
        self.calls.append((method, path))
        if path == "/margin/enabled":
            return 200, {"enabled": self.enabled}
        if path == "/margin/markets":
            return 200, {"markets": [{"ticker": TICKER, "title": "Bitcoin perpetual"}, {"ticker": "KXETHPERP", "title": "Ether"}]}
        if path == f"/margin/markets/{TICKER}":
            return 200, {"market": {"ticker": TICKER, "title": "Bitcoin perpetual", "status": self.status, "halt_sources": self.halts,
                                    "schedule": None if self.open else {"is_open": False}, "bid": f"{self.bid:.4f}", "ask": f"{self.ask:.4f}",
                                    "tick_size": "0.0100", "fractional_trading_enabled": self.fractional, "market_version": 3,
                                    "liquidation_mark_price": {"price": f"{self.mid:.4f}", "ts_ms": 1}, "leverage_estimate": 6.0,
                                    "contract_size": "0.010000", "underlying_multiplier": "1"}}
        if path == "/margin/balance":
            return 200, {"subaccount_balances": [{"subaccount": 0, "account_equity": f"{self.equity():.6f}"}], "settled_funds": "0"}
        if path == "/margin/risk":
            rows = [{"subaccount": 0, "market_ticker": TICKER, "position": f"{self.pos:.2f}", "mark_price": f"{self.mid:.4f}",
                     "estimated_liquidation_price": "300.0000"}] if self.pos else []
            return 200, {"positions": rows + self.others}
        if method == "POST" and path == "/margin/orders":
            if self.fail == "timeout":
                raise TimeoutError("read timed out")
            if self.fail:
                return self.fail
            self.orders.append(body)
            n, px = float(body["count"]), float(body["price"])
            buy = body["side"] == "bid"
            touch = self.ask if buy else self.bid
            if (buy and px < touch) or (not buy and px > touch):
                return 201, {"order_id": "o", "fill_count": "0.00", "remaining_count": "0.00"}
            if body.get("reduce_only"):
                n = min(n, max(self.pos, 0))
            fee = n * touch * self.fee_rate
            signed = n if buy else -n
            self.pos += signed
            self.cash -= signed * (touch - self.mid) + fee          # equity = cash + pos * mid, so a fill costs the half spread and the fee
            self.cash -= signed * self.mid
            return 201, {"order_id": "o", "fill_count": f"{n:.2f}", "remaining_count": "0.00", "client_order_id": body["client_order_id"],
                         "average_fill_price": f"{touch:.4f}", "average_fee_paid": f"{touch * self.fee_rate:.6f}"}
        return 404, {"code": "not_found", "message": path}


CFG = Settings(instrument="perp", risk_target=0.75, max_leverage=3.75, broker="kalshi", mode="live", live_enabled=True,
               dashboard_password="x", rebalance_band=0.0)


def make(tmp_path, ex=None, **env):
    ex = ex or Exchange()
    cfg = replace(CFG, data_dir=str(tmp_path))
    b = KalshiBroker(cfg, http=ex, env={"KALSHI_TICKER": TICKER, **env})
    return b, ex, cfg


def test_signature_is_what_kalshi_documents():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    for text in (pem, pem.replace("\n", "\\n"), base64.b64encode(pem.encode()).decode()):     # the three ways a key gets pasted
        loaded = kalshi.load_private_key(text)
        sig = base64.b64decode(kalshi.sign(loaded, "1700000000000", "post", "/trade-api/v2/margin/orders?x=1"))
        key.public_key().verify(sig, b"1700000000000POST/trade-api/v2/margin/orders",      # query string is not signed
                                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    ed = ed25519.Ed25519PrivateKey.generate()
    ed.public_key().verify(base64.b64decode(kalshi.sign(ed, "1", "GET", "/trade-api/v2/margin/balance")), b"1GET/trade-api/v2/margin/balance")


def test_account_reads_equity_and_position(tmp_path):
    b, ex, _ = make(tmp_path)
    a = b.account(0)
    assert a.equity == 125.0 and a.position_usd == 0.0
    ex.pos = 0.4
    a = b.account(0)
    assert a.position_usd == pytest.approx(0.4 * 450) and a.equity == pytest.approx(125 + 0.4 * 450)


def test_buy_is_one_ioc_limit_order_near_the_touch(tmp_path):
    b, ex, _ = make(tmp_path)
    fill = b.submit_market(100.0, 45_000.0)
    o = ex.orders[0]
    assert len(ex.orders) == 1 and o["ticker"] == TICKER and o["side"] == "bid" and o["time_in_force"] == "immediate_or_cancel"
    assert o["count"] == "0.22" and "reduce_only" not in o                   # 100 / 450.5 rounded DOWN to 0.01
    assert float(o["price"]) == pytest.approx(450.5 * 1.003, abs=0.011) and float(o["price"]) >= 450.5
    assert o["self_trade_prevention_type"] == "taker_at_cross" and o["market_version"] == 3 and o["client_order_id"].startswith("lt-")
    assert fill.delta_usd == pytest.approx(0.22 * 450.5) and fill.fee == pytest.approx(0.22 * 450.5 * 0.001)
    assert fill.price == pytest.approx(45_000 * 450.5 / 450.0)               # reported on the engine's price scale
    log = [json.loads(x) for x in open(os.path.join(str(tmp_path), "orders.jsonl"))]
    assert log[-1]["status"] == 201 and "KALSHI" not in json.dumps(log) and "PRIVATE" not in json.dumps(log)


def test_caps_shrink_buys_and_never_touch_sells(tmp_path):
    b, ex, _ = make(tmp_path, MAX_ORDER_USD="50", MAX_POSITION_USD="80")
    b.submit_market(400.0, 45_000.0)
    assert ex.orders[-1]["count"] == "0.11"                                  # $50 per order
    b.submit_market(400.0, 45_000.0)
    assert float(ex.orders[-1]["count"]) * 450.5 + 0.11 * 450.5 <= 80        # $80 position cap
    n = len(ex.orders)
    assert b.submit_market(400.0, 45_000.0).delta_usd == 0 and len(ex.orders) == n     # no room left: nothing sent
    ex.pos = 1.0
    b.submit_market(-1000.0, 45_000.0)
    assert ex.orders[-1]["side"] == "ask" and ex.orders[-1]["count"] == "1.00" and ex.orders[-1]["reduce_only"] is True


def test_leverage_cap_limits_the_position_whatever_is_asked(tmp_path):
    b, ex, _ = make(tmp_path, MAX_ORDER_USD="100000", MAX_POSITION_USD="100000")
    b.submit_market(5000.0, 45_000.0)
    assert float(ex.orders[-1]["count"]) * 450.5 <= 125 * 3.75


def test_sell_never_exceeds_the_position_and_never_goes_short(tmp_path):
    b, ex, _ = make(tmp_path)
    ex.pos = 0.30
    b.submit_market(-60.0, 45_000.0)
    assert ex.orders[-1]["count"] == "0.13" and ex.pos == pytest.approx(0.17)
    b.submit_market(-76.0, 45_000.0)                                         # within one step of everything: close it all
    assert ex.pos == pytest.approx(0.0)
    assert b.submit_market(-50.0, 45_000.0).delta_usd == 0                   # flat: a sell sends nothing
    ex.pos = -0.5
    with pytest.raises(KalshiError, match="short"):
        b.submit_market(50.0, 45_000.0)


@pytest.mark.parametrize("setup,match", [
    (lambda ex: setattr(ex, "enabled", False), "not enabled"),
    (lambda ex: setattr(ex, "status", "closed"), "not trading"),
    (lambda ex: setattr(ex, "halts", ["corporate_action"]), "not trading"),
    (lambda ex: setattr(ex, "open", False), "not trading"),
    (lambda ex: setattr(ex, "bid", 0.0), "two-sided"),
    (lambda ex: setattr(ex, "ask", 460.0), "Spread"),
    (lambda ex: ex.others.append({"subaccount": 0, "market_ticker": "KXETHPERP", "position": "1.00", "mark_price": "30"}), "also holds"),
])
def test_unsafe_conditions_refuse_before_any_order(tmp_path, setup, match):
    b, ex, _ = make(tmp_path)
    setup(ex)
    with pytest.raises(KalshiError, match=match):
        b.submit_market(100.0, 45_000.0)
    assert ex.orders == []


def test_contract_too_coarse_for_the_account_is_refused(tmp_path):
    b, ex, _ = make(tmp_path, Exchange(equity=125.0, bid=44_990.0, ask=45_010.0))      # 0.01 contract = $450
    with pytest.raises(KalshiError, match="too coarse"):
        b.submit_market(100.0, 45_000.0)
    b.key_id, b._pem = "id", "pem"
    assert ex.orders == [] and any("too coarse" in p for p in b.status()["problems"])


def test_whole_contract_markets_round_down_to_whole_contracts(tmp_path):
    b, ex, _ = make(tmp_path, Exchange(equity=125.0, bid=9.99, ask=10.01, step_fractional=False))
    b.submit_market(105.0, 45_000.0)
    assert ex.orders[-1]["count"] == "10.00"


def test_unclear_outcomes_raise_and_refusals_say_why(tmp_path):
    b, ex, _ = make(tmp_path)
    ex.fail = "timeout"
    with pytest.raises(UncertainOrder):
        b.submit_market(100.0, 45_000.0)
    ex.fail = (503, {"message": "busy"})
    with pytest.raises(UncertainOrder):
        b.submit_market(100.0, 45_000.0)
    ex.fail = (400, {"code": "insufficient_margin", "message": "not enough margin"})
    with pytest.raises(KalshiError, match="insufficient_margin"):
        b.submit_market(100.0, 45_000.0)
    assert ex.pos == 0


def test_ticker_is_found_when_exactly_one_btc_market_exists(tmp_path):
    ex = Exchange()
    b = KalshiBroker(replace(CFG, data_dir=str(tmp_path)), http=ex, env={})
    assert b.find_ticker() == TICKER
    s = b.status()
    assert s["keys_set"] is False and s["ok"] is False                       # no keys: says so, asks nothing of the exchange


def test_status_is_read_only(tmp_path):
    b, ex, _ = make(tmp_path)
    b.key_id, b._pem = "id", "pem"
    s = b.status()
    assert s["ok"] and s["equity"] == 125.0 and s["step_usd"] == pytest.approx(4.5) and s["margin_enabled"]
    assert all(m == "GET" for m, _ in ex.calls)


def test_live_step_trades_through_kalshi_and_follows_the_exchange_balance(tmp_path):
    b, ex, cfg = make(tmp_path)
    closes = [100 * 1.01 ** i for i in range(300)]
    st = Store(cfg).fresh()
    assert st.equity == 0 and st.account == "kalshi-demo"
    row = live_step(st, cfg, closes, {"ts": 1, "close": closes[-1], "low": closes[-1]}, b)
    assert row["event"] == "BUY" and st.base_equity == 125.0 and 0 < st.weight <= 3.75 + 0.05
    assert st.equity == pytest.approx(ex.equity()) and st.weight == pytest.approx(ex.pos * ex.mid / ex.equity())
    assert st.fees_paid > 0 and 0 < row["slippage"] < 0.01
    down = [closes[-1] * 0.97 ** i for i in range(1, 260)]                   # below every average: must go flat
    row = live_step(st, cfg, (closes + down)[-261:], {"ts": 2, "close": down[-1], "low": down[-1]}, b)
    assert row["event"] == "SELL" and ex.pos == 0 and st.weight == 0


def test_an_order_too_small_to_fill_is_not_logged_as_a_trade(tmp_path):
    b, ex, cfg = make(tmp_path, Exchange(equity=20.0, bid=4.49, ask=4.51), MAX_POSITION_USD="0.03")   # room for less than one step
    closes = [100 * 1.01 ** i for i in range(300)]
    st = Store(cfg).fresh()
    row = live_step(st, cfg, closes, {"ts": 1, "close": closes[-1], "low": closes[-1]}, b)
    assert row["event"] == "" and row["traded"] == 0 and st.trades == 0 and "not filled" in row["note"]


def test_real_orders_need_every_lock_and_demo_is_never_called_real(monkeypatch, tmp_path):
    base = replace(CFG, data_dir=str(tmp_path))
    monkeypatch.delenv("KALSHI_ENV", raising=False)
    assert base.live_ok and base.account_tag == "kalshi-demo" and not base.real_money
    monkeypatch.setenv("KALSHI_ENV", "prod")
    assert base.real_money and base.account_tag == "kalshi-prod"
    for closed in (replace(base, mode="paper"), replace(base, live_enabled=False), replace(base, dashboard_password="")):
        assert not closed.live_ok and not closed.real_money and closed.account_tag.startswith("paper:")
    from trendbot import engine
    assert engine._broker_for(replace(base, live_enabled=False)) is None     # locks closed: the exchange is never built


def test_switching_account_archives_the_old_records(monkeypatch, tmp_path, world):
    b, _, _ = world
    paper = Settings(data_dir=str(tmp_path), start_equity=100.0)
    store = Store(paper)
    run_once(paper, store, now_ms=at(b, 300)); run_once(paper, store, now_ms=at(b, 320))
    assert store.load().account == "paper:100" and store.ensure_account() is None
    monkeypatch.delenv("KALSHI_ENV", raising=False)
    locked = replace(paper, broker="kalshi")                                 # kalshi chosen but locks closed: still the paper account
    assert locked.account_tag == "paper:100" and Store(locked).ensure_account() is None and Store(locked).fresh().equity == 100
    live = replace(locked, mode="live", live_enabled=True, dashboard_password="x")
    moved = Store(live).ensure_account()
    assert moved and os.path.exists(os.path.join(moved, "history.csv")) and not os.path.exists(Store(live).state_path)
    fresh = Store(live).load()
    assert fresh.equity == 0 and fresh.trades == 0 and fresh.account == "kalshi-demo"


def test_new_paper_starting_balance_restarts_an_untouched_paper_account(tmp_path):
    old = Settings(data_dir=str(tmp_path), start_equity=100.0)
    s = Store(old)
    st = State(equity=100.0, peak_equity=100.0)                              # records from before accounts were tagged
    s.save(st, [])
    st.account = ""; json.dump({**st.__dict__}, open(s.state_path, "w"))
    assert Store(replace(old, start_equity=125.0)).ensure_account() is not None
    assert Store(replace(old, start_equity=125.0)).load().equity == 125.0
    st2 = State(equity=140.0, peak_equity=140.0, trades=3)                   # a paper account with real history is kept
    s2 = Store(replace(old, start_equity=125.0)); s2.save(st2, [])
    st2.account = ""; json.dump({**st2.__dict__}, open(s2.state_path, "w"))
    assert s2.ensure_account() is None and s2.load().equity == 140.0 and s2.load().account == "paper:125"
