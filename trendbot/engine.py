"""Paper-trading engine. One step per completed daily bar. The backtest replays the same step()."""
import csv
import json
import os
import time
from dataclasses import dataclass, field, asdict

from .config import Settings
from .strategy import target_weight, MA_WINDOWS
from . import controls, data, tracking
from .brokers import Broker, get_broker

LOOKBACK_BARS = max(MA_WINDOWS) + 60
STALE_AFTER_MS = 36 * 3_600_000


@dataclass
class State:
    equity: float
    weight: float = 0.0            # position as a multiple of equity, after the last bar
    peak_equity: float = 0.0
    last_bar_ts: int = 0
    last_close: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    fees_paid: float = 0.0
    funding_paid: float = 0.0
    trades: int = 0
    slippage_paid: float = 0.0
    account: str = ""                 # which account these records belong to (see Settings.account_tag)
    base_equity: float = 0.0          # live accounts: the balance when the bot first read it, for profit and loss
    day_equity: float = 0.0        # balance right after the last daily check; the guard measures losses from here
    guard_bar: int = 0             # daily bar on which the guard last acted (it acts at most once per day)
    last: dict = field(default_factory=dict)


def step(st: State, cfg: Settings, closes: list[float], bar: dict, funding: float = 0.0,
         hold: bool = False, note: str = "") -> dict:
    """Advance one completed bar. `closes` ends with this bar's close. Mutates and returns a log row."""
    event = ""
    close, prev = bar["close"], st.last_close
    # 1) mark the position held through this bar to market
    if st.weight > 0 and prev > 0:
        ret = close / prev - 1
        if cfg.instrument == "perp":
            low_ret = bar["low"] / prev - 1
            if low_ret <= -(1 / st.weight - cfg.maintenance_margin):
                st.equity *= 0.0001                       # margin lost
                st.weight, st.halted, st.halt_reason = 0.0, True, "liquidated"
                event = "LIQUIDATED"
        if not st.halted or event != "LIQUIDATED":
            fund = st.weight * funding if cfg.instrument == "perp" else 0.0
            growth = 1 + st.weight * ret - fund
            st.funding_paid += fund * st.equity
            st.equity *= growth
            st.weight = st.weight * (1 + ret) / growth    # weight drifts with price
    st.peak_equity = max(st.peak_equity, st.equity)
    # 2) drawdown kill switch
    if not st.halted and st.peak_equity > 0 and st.equity / st.peak_equity - 1 <= -cfg.max_drawdown_halt:
        st.halted, st.halt_reason = True, f"drawdown beyond {cfg.max_drawdown_halt:.0%}"
        event = "HALTED"
    # 3) decide the target for the next bar
    info = target_weight(closes, cfg.risk_target, cfg.max_leverage)
    target = 0.0 if st.halted else info["target"]
    traded = 0.0
    if target is not None and not (hold and not st.halted):       # paused: hold the position, but a halt still flattens
        band = cfg.rebalance_band * max(1.0, cfg.max_leverage)
        too_small = abs(target - st.weight) * st.equity < cfg.min_order_usd and target != 0
        if (abs(target - st.weight) > band or (target == 0 and st.weight > 0)) and not too_small:
            traded = target - st.weight
            fee = abs(traded) * cfg.fee_rate * st.equity
            slip = abs(traded) * cfg.slippage * st.equity         # paper fills a little worse than the close
            st.equity -= fee + slip
            st.fees_paid += fee
            st.slippage_paid += slip
            st.weight = target
            st.trades += 1
            event = event or ("BUY" if traded > 0 else "SELL")
    st.last_bar_ts, st.last_close, st.day_equity = bar["ts"], close, st.equity
    fill = close * (1 + cfg.slippage * (1 if traded > 0 else -1)) if traded else None
    row = {"ts": bar["ts"], "close": close, "signal": info["signal"], "vol": info["vol"],
           "target": target, "weight": round(st.weight, 6), "traded": round(traded, 6),
           "equity": round(st.equity, 6), "event": event, "fill_price": fill,
           "slippage": cfg.slippage if traded else 0.0, "note": note}
    st.last = row
    return row


def live_step(st: State, cfg: Settings, closes: list[float], bar: dict, broker: Broker,
              hold: bool = False, note: str = "") -> dict:
    """Same decision rule as step(), but the account comes from a broker and trades are real orders to it."""
    event, close = "", bar["close"]
    acct = broker.account(close)
    if acct.equity <= 0:
        raise RuntimeError("the exchange account has no balance; nothing to trade")
    st.equity = acct.equity
    st.weight = acct.position_usd / acct.equity if acct.equity > 0 else 0.0
    if st.base_equity <= 0:
        st.base_equity = st.day_equity = acct.equity          # first look at this account
    st.peak_equity = max(st.peak_equity, st.equity)
    if not st.halted and st.peak_equity > 0 and st.equity / st.peak_equity - 1 <= -cfg.max_drawdown_halt:
        st.halted, st.halt_reason, event = True, f"drawdown beyond {cfg.max_drawdown_halt:.0%}", "HALTED"
    info = target_weight(closes, cfg.risk_target, cfg.max_leverage)
    target = 0.0 if st.halted else info["target"]
    traded, fill_price, slippage = 0.0, None, 0.0
    if target is not None and not (hold and not st.halted):
        band = cfg.rebalance_band * max(1.0, cfg.max_leverage)
        if abs(target - st.weight) > band or (target == 0 and st.weight > 0):
            want = min(target, cfg.max_leverage)                     # cap re-checked at the order boundary
            fill = broker.submit_market((want - st.weight) * st.equity, close)
            after = broker.account(close)
            traded = after.position_usd / after.equity - st.weight if after.equity > 0 else 0.0
            st.equity, st.weight = after.equity, after.position_usd / after.equity if after.equity > 0 else 0.0
            if fill.delta_usd == 0:                                  # too small for one contract, or nothing filled
                traded, note = 0.0, (note + " " if note else "") + "order not filled"
            else:
                st.fees_paid += fill.fee
                st.trades += 1
                fill_price = fill.price
                slippage = (fill.price / close - 1) * (1 if fill.delta_usd > 0 else -1)   # positive = cost
                event = event or ("BUY" if fill.delta_usd > 0 else "SELL")
    st.last_bar_ts, st.last_close, st.day_equity = bar["ts"], close, st.equity
    row = {"ts": bar["ts"], "close": close, "signal": info["signal"], "vol": info["vol"],
           "target": target, "weight": round(st.weight, 6), "traded": round(traded, 6),
           "equity": round(st.equity, 6), "event": event, "fill_price": fill_price, "slippage": round(slippage, 6),
           "note": note}
    st.last = row
    return row


def guard_cut(st: State, cfg: Settings, price: float) -> dict | None:
    """Intraday guard on the paper account. If the balance is down `guard_loss` since the daily check, cut the
    position to `guard_keep` of its size at `price`. Acts at most once per daily bar and only ever reduces risk.
    Pure accounting, so the rules-vs-bot replay can apply the same cut."""
    if cfg.guard_loss <= 0 or st.weight <= 0 or st.halted or st.guard_bar == st.last_bar_ts or st.last_close <= 0:
        return None
    base = st.day_equity or st.equity
    growth = 1 + st.weight * (price / st.last_close - 1)
    eq_now = st.equity * growth
    if growth <= 0 or eq_now / base - 1 > -cfg.guard_loss:
        return None
    w_now = st.weight * (price / st.last_close) / growth          # leverage has drifted up as the price fell
    sold = w_now * (1 - cfg.guard_keep)
    fee, slip = sold * cfg.fee_rate * eq_now, sold * cfg.slippage * eq_now
    st.equity, st.weight = eq_now - fee - slip, w_now * cfg.guard_keep
    st.fees_paid += fee
    st.slippage_paid += slip
    st.trades += 1
    st.last_close, st.guard_bar = price, st.last_bar_ts          # the next daily check marks from this price
    row = {"ts": st.last_bar_ts, "close": price, "signal": None, "vol": None, "target": round(st.weight, 6),
           "weight": round(st.weight, 6), "traded": round(-sold, 6), "equity": round(st.equity, 6), "event": "GUARD",
           "fill_price": price * (1 - cfg.slippage), "slippage": cfg.slippage, "note": "guard"}
    st.last = row
    return row


class Store:
    """State as JSON plus an append-only CSV log, in DATA_DIR (mount a volume there)."""

    def __init__(self, cfg: Settings):
        os.makedirs(cfg.data_dir, exist_ok=True)
        self.state_path = os.path.join(cfg.data_dir, "state.json")
        self.log_path = os.path.join(cfg.data_dir, "history.csv")
        self.cfg = cfg

    def load(self) -> State:
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                return State(**json.load(f))
        return self.fresh()

    def fresh(self) -> State:
        if self.cfg.live_ok:                    # a live account's balance comes from the exchange, not a setting
            return State(equity=0.0, peak_equity=0.0, account=self.cfg.account_tag)
        return State(equity=self.cfg.start_equity, peak_equity=self.cfg.start_equity, account=self.cfg.account_tag)

    def ensure_account(self) -> str | None:
        """Keep one account's records from mixing with another's. When the account changes (paper to Kalshi demo,
        demo to real money, or a new paper starting balance with no trades yet), the old state, history and tracking
        files move to an archive folder and the bot starts clean. Returns the archive folder when that happened."""
        tag = self.cfg.account_tag
        if not os.path.exists(self.state_path):
            return None
        st = self.load()
        legacy_paper = st.account == "" and not self.cfg.live_ok
        if st.account == tag:
            return None
        if legacy_paper and not (st.trades == 0 and abs(st.equity - self.cfg.start_equity) > 1e-9):
            st.account = tag                    # records from before accounts were tagged: adopt them as they are
            with open(self.state_path, "w") as f:
                json.dump(asdict(st), f)
            return None
        dest = os.path.join(self.cfg.data_dir, f"archive-{(st.account or 'paper').replace(':', '-')}-{int(time.time())}")
        os.makedirs(dest, exist_ok=True)
        for name in ("state.json", "history.csv", "tracking.json", "controls.json"):
            src = os.path.join(self.cfg.data_dir, name)
            if os.path.exists(src):
                os.replace(src, os.path.join(dest, name))
        return dest

    def save(self, st: State, rows: list[dict]) -> None:
        st.account = st.account or self.cfg.account_tag
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(asdict(st), f)
        os.replace(tmp, self.state_path)          # atomic: never a half-written state file
        if rows:
            fields = list(rows[0].keys())
            old = self.history()
            if old and list(old[0].keys()) != fields:         # columns changed in an upgrade: rewrite once
                tmp = self.log_path + ".tmp"
                with open(tmp, "w", newline="") as f:
                    w = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
                    w.writeheader()
                    w.writerows(old)
                os.replace(tmp, self.log_path)
            new = not os.path.exists(self.log_path)
            with open(self.log_path, "a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields)
                if new:
                    w.writeheader()
                w.writerows(rows)

    def history(self) -> list[dict]:
        if not os.path.exists(self.log_path):
            return []
        with open(self.log_path) as f:
            return list(csv.DictReader(f))


_brokers: dict[str, Broker] = {}


last_bars: list[dict] = []          # most recent price window, kept for the dashboard


def _broker_for(cfg: Settings) -> Broker | None:
    if cfg.broker == "paper" or (cfg.live_venue and not cfg.live_ok):
        return None                 # a real venue stays untouched until every live lock is open
    if cfg.broker not in _brokers:
        _brokers[cfg.broker] = get_broker(cfg)
    return _brokers[cfg.broker]


def run_once(cfg: Settings, store: Store, notify=None, now_ms: int | None = None) -> dict:
    """Process every completed bar not yet seen. Safe to call repeatedly; catches up after downtime."""
    now_ms = now_ms or int(time.time() * 1000)
    store.ensure_account()
    st = store.load()
    cfg, ctl = controls.effective(cfg)
    hold = bool(ctl.get("paused"))
    note = ("paused" if hold else "") or (f"risk={cfg.risk_target:g}" if ctl.get("risk_target") is not None else "")
    bars = data.daily_bars(cfg.symbol, now_ms - (LOOKBACK_BARS + 400) * data.DAY_MS, now_ms)
    if not bars:
        raise RuntimeError("no price data returned")
    if now_ms - (bars[-1]["ts"] + data.DAY_MS) > STALE_AFTER_MS:
        raise RuntimeError("price data is stale; refusing to act on it")
    last_bars[:] = bars
    if st.last_bar_ts == 0:
        # first run: start from the latest completed bar, flat, no back-filled trades
        st.last_bar_ts, st.last_close = bars[-2]["ts"], bars[-2]["close"]
    todo = [i for i, b in enumerate(bars) if b["ts"] > st.last_bar_ts]
    broker = _broker_for(cfg)
    if broker is not None:
        todo = todo[-1:]            # a real account can only act on the latest bar, never on missed ones
    rows = []
    if todo:
        funding = {}
        if cfg.instrument == "perp" and broker is None:
            funding = data.funding_by_bar(cfg.symbol, bars[todo[0]]["ts"], bars[todo[-1]]["ts"] + data.DAY_MS)
        for i in todo:
            closes = [b["close"] for b in bars[max(0, i - LOOKBACK_BARS):i + 1]]
            if broker is None:
                row = step(st, cfg, closes, bars[i], funding.get(bars[i]["ts"], 0.0), hold, note)
            else:
                row = live_step(st, cfg, closes, bars[i], broker, hold, note)
            rows.append(row)
            if notify and row["event"] and len(todo) <= 3:      # no alert flood when catching up after downtime
                notify(row, st)
        store.save(st, rows)
    # tracking is observational only: a failure here must never block or alter trading
    track_error = None
    try:
        hist = store.history()
        pending = any(float(r["traded"] or 0) != 0 for r in hist)
        if rows or pending:
            tracking.update_markouts(cfg, hist, bars, now_ms)
        if rows:
            fund = {}
            if cfg.instrument == "perp" and hist:
                fund = data.funding_by_bar(cfg.symbol, int(hist[0]["ts"]), bars[-1]["ts"] + data.DAY_MS)
            tracking.shadow_check(cfg, hist, bars, fund)
    except Exception as e:
        track_error = repr(e)[:200]
    return {"processed": len(rows), "state": asdict(st), "tracking_error": track_error}


def flatten(cfg: Settings, store: Store) -> dict:
    """Manual 'go flat': close the position at the latest price and pause, so the bot does not re-enter."""
    st = store.load()
    broker = _broker_for(cfg)
    traded, fee, price = 0.0, 0.0, st.last_close
    if broker is not None:
        acct = broker.account(price)
        if abs(acct.position_usd) > 0:
            before = acct.position_usd / acct.equity if acct.equity > 0 else 0.0
            fill = broker.submit_market(-acct.position_usd, price)
            fee, price = fill.fee, fill.price
            after = broker.account(st.last_close)
            st.equity = after.equity
            st.weight = after.position_usd / after.equity if after.equity > 0 else 0.0   # what the exchange now shows
            traded = st.weight - before
    elif st.weight > 0:
        fee, slip = st.weight * cfg.fee_rate * st.equity, st.weight * cfg.slippage * st.equity
        price = st.last_close * (1 - cfg.slippage)
        st.slippage_paid += slip
        traded, st.equity, st.weight = -st.weight, st.equity - fee - slip, 0.0
    rows = []
    if traded:
        st.fees_paid += fee
        st.trades += 1
        rows = [{"ts": st.last_bar_ts, "close": st.last_close, "signal": None, "vol": None, "target": 0.0,
                 "weight": round(st.weight, 6),
                 "traded": round(traded, 6), "equity": round(st.equity, 6), "event": "FLATTEN", "fill_price": price,
                 "slippage": 0.0, "note": "manual"}]
        st.last = rows[0]
    c = controls.load(cfg)
    c["paused"] = True
    controls.save(cfg, c)
    store.save(st, rows)
    return {"flattened": bool(traded) and st.weight == 0, "paused": True, "equity": st.equity, "weight": st.weight}


def reset_halt(cfg: Settings, store: Store) -> dict:
    """Clear the kill switch and restart drawdown measurement from the current balance."""
    st = store.load()
    st.halted, st.halt_reason, st.peak_equity = False, "", st.equity
    store.save(st, [])
    return {"halted": False, "peak_equity": st.peak_equity}


def guard_check(cfg: Settings, store: Store, price: float, notify=None) -> dict | None:
    """Run between daily checks. Uses the dashboard's risk settings, and works while paused."""
    cfg, _ = controls.effective(cfg)
    st = store.load()
    broker = _broker_for(cfg)
    if broker is None:
        row = guard_cut(st, cfg, price)
    else:
        row = None
        if cfg.guard_loss > 0 and not st.halted and st.guard_bar != st.last_bar_ts and st.day_equity > 0:
            acct = broker.account(price)
            if acct.position_usd > 0 and acct.equity / st.day_equity - 1 <= -cfg.guard_loss:
                fill = broker.submit_market(-acct.position_usd * (1 - cfg.guard_keep), price)
                if fill.delta_usd == 0:
                    raise RuntimeError("the guard tried to cut the position but nothing filled; it will try again")
                after = broker.account(price)
                w = after.position_usd / after.equity if after.equity > 0 else 0.0
                traded = w - (acct.position_usd / acct.equity if acct.equity > 0 else 0.0)
                st.equity, st.weight, st.guard_bar = after.equity, w, st.last_bar_ts
                st.fees_paid += fill.fee
                st.trades += 1
                row = {"ts": st.last_bar_ts, "close": price, "signal": None, "vol": None, "target": round(w, 6),
                       "weight": round(w, 6), "traded": round(traded, 6), "equity": round(st.equity, 6), "event": "GUARD",
                       "fill_price": fill.price, "slippage": round(1 - fill.price / price, 6), "note": "guard"}
                st.last = row
    if row:
        store.save(st, [row])
        if notify:
            notify(row, st)
    return row
