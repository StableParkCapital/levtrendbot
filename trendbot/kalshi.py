"""Kalshi perps order layer (CFTC-regulated, US). Talks to the /margin API described at docs.kalshi.com/margin.

The engine asks for a dollar change in BTC exposure; this module turns that into one immediate-or-cancel limit order
on the BTC perp, with these protections before anything is sent:

  * the account must be margin-enabled and hold nothing except this market (the sizing assumes sole use)
  * the market must be active, open, not halted, and quoted on both sides with a tight spread
  * the order is priced at the touch plus a small allowance, so it cannot fill far from the quote
  * dollar caps on each order and on the resulting position; a cap shrinks the order, it never raises it
  * sells are reduce-only and never larger than the position, so the bot can never end up short
  * if one contract step is too coarse for the account size, it refuses and says so
  * any unclear outcome (timeout, 5xx) raises instead of guessing; the next check re-reads the real position first

Keys come only from environment variables (KALSHI_API_KEY_ID, KALSHI_PRIVATE_KEY). KALSHI_ENV=demo (default) uses
Kalshi's demo exchange with test money; KALSHI_ENV=prod uses real money. Every order and reply is appended to
orders.jsonl in DATA_DIR, without any secret.
"""
import base64
import json
import math
import os
import time
import uuid

import requests

from .brokers import Account, Broker, Fill

HOSTS = {"demo": "https://external-api.demo.kalshi.co", "prod": "https://external-api.kalshi.com"}
PREFIX = "/trade-api/v2"
MAX_STEP_SHARE = 0.25          # one contract step may be at most this share of the account


class KalshiError(RuntimeError):
    """The venue or a safety check refused. Nothing was traded."""


class UncertainOrder(RuntimeError):
    """An order may or may not have reached the exchange. Do not retry blindly; re-read the account first."""


def _f(x, default: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def load_private_key(pem: str):
    from cryptography.hazmat.primitives import serialization
    pem = pem.strip().replace("\\n", "\n")
    if "BEGIN" not in pem:                                   # allow a base64-wrapped PEM, which survives any env editor
        pem = base64.b64decode(pem).decode()
    return serialization.load_pem_private_key(pem.encode(), password=None)


def sign(key, timestamp_ms: str, method: str, path: str) -> str:
    """Kalshi's request signature: timestamp + METHOD + path (with /trade-api/v2, without the query string)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ed25519, padding
    msg = (timestamp_ms + method.upper() + path.split("?")[0]).encode()
    if isinstance(key, ed25519.Ed25519PrivateKey):
        sig = key.sign(msg)
    else:
        sig = key.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                       hashes.SHA256())
    return base64.b64encode(sig).decode()


class KalshiBroker(Broker):
    name = "kalshi"

    def __init__(self, cfg, http=None, env: dict | None = None):
        e = os.environ if env is None else env
        self.cfg = cfg
        self.env = (e.get("KALSHI_ENV", "demo") or "demo").lower()
        if self.env not in HOSTS:
            raise KalshiError("KALSHI_ENV must be 'demo' or 'prod'")
        self.key_id = (e.get("KALSHI_API_KEY_ID", "") or "").strip()
        self._pem = e.get("KALSHI_PRIVATE_KEY", "") or ""
        self._key = None
        self.ticker = (e.get("KALSHI_TICKER", "") or "").strip()
        self.subaccount = int(_f(e.get("KALSHI_SUBACCOUNT"), 0))
        self.max_order_usd = _f(e.get("MAX_ORDER_USD"), 200.0)
        self.max_position_usd = _f(e.get("MAX_POSITION_USD"), 600.0)
        self.max_slip = min(max(_f(e.get("MAX_ORDER_SLIPPAGE"), 0.003), 0.0), 0.02)
        self.max_spread = min(max(_f(e.get("MAX_SPREAD"), 0.005), 0.0), 0.05)
        self._http = http or self._requests_http
        self.log_path = os.path.join(cfg.data_dir, "orders.jsonl")

    # ---- transport ---------------------------------------------------------

    @property
    def configured(self) -> bool:
        return bool(self.key_id and self._pem)

    def _requests_http(self, method: str, path: str, params: dict | None, body: dict | None):
        if not self.configured:
            raise KalshiError("Kalshi keys are not set (KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY)")
        if self._key is None:
            self._key = load_private_key(self._pem)
        ts = str(int(time.time() * 1000))
        headers = {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                   "KALSHI-ACCESS-SIGNATURE": sign(self._key, ts, method, PREFIX + path),
                   "Content-Type": "application/json"}
        r = requests.request(method, HOSTS[self.env] + PREFIX + path, params=params, json=body, headers=headers, timeout=20)
        try:
            payload = r.json()
        except ValueError:
            payload = {"message": r.text[:300]}
        return r.status_code, payload

    def _get(self, path: str, params: dict | None = None) -> dict:
        last = "no reply"
        for attempt in range(3):                              # reads are safe to repeat
            try:
                code, payload = self._http("GET", path, params, None)
            except KalshiError:
                raise
            except Exception as e:
                last = repr(e)[:200]
            else:
                if code == 200:
                    return payload
                last = f"{code} {payload.get('code', '')} {payload.get('message', '')}".strip()
                if code in (400, 401, 403, 404):
                    break
            time.sleep(0.5 * (attempt + 1))
        raise KalshiError(f"Kalshi GET {path} failed: {last}")

    def _record(self, entry: dict) -> None:
        try:
            os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
            with open(self.log_path, "a") as f:
                f.write(json.dumps({"t": int(time.time() * 1000), "env": self.env, **entry}) + "\n")
        except OSError:
            pass                                               # logging must never block an order decision

    # ---- reads -------------------------------------------------------------

    def find_ticker(self) -> str:
        if self.ticker:
            return self.ticker
        markets = self._get("/margin/markets", {"status": "active"}).get("markets", [])
        btc = [m for m in markets if "BTC" in (m.get("ticker", "") + " " + m.get("title", "")).upper()
               or "BITCOIN" in m.get("title", "").upper()]
        if len(btc) != 1:
            names = ", ".join(m.get("ticker", "?") for m in (btc or markets)[:12]) or "none listed"
            raise KalshiError(f"Could not pick the BTC perp automatically ({len(btc)} matches: {names}). Set KALSHI_TICKER.")
        self.ticker = btc[0]["ticker"]
        return self.ticker

    def market(self) -> dict:
        m = self._get(f"/margin/markets/{self.find_ticker()}").get("market") or {}
        bid, ask = _f(m.get("bid")), _f(m.get("ask"))
        sched = m.get("schedule")
        return {"ticker": m.get("ticker", self.ticker), "status": m.get("status"), "halts": m.get("halt_sources") or [],
                "open": True if sched is None else bool(sched.get("is_open")), "bid": bid, "ask": ask,
                "mid": (bid + ask) / 2 if bid > 0 and ask > 0 else 0.0, "tick": _f(m.get("tick_size"), 0.0001) or 0.0001,
                "step": 0.01 if m.get("fractional_trading_enabled") else 1.0, "version": int(_f(m.get("market_version"), 0)),
                "mark": _f((m.get("liquidation_mark_price") or {}).get("price")), "leverage": m.get("leverage_estimate"),
                "contract_size": m.get("contract_size"), "multiplier": m.get("underlying_multiplier"), "title": m.get("title", "")}

    def _equity(self) -> float:
        subs = self._get("/margin/balance").get("subaccount_balances", [])
        mine = [s for s in subs if int(_f(s.get("subaccount"), 0)) == self.subaccount]
        if not mine:
            raise KalshiError(f"Kalshi returned no balance for subaccount {self.subaccount}")
        return _f(mine[0].get("account_equity"))

    def _position(self) -> tuple[float, float, dict]:
        """(signed contracts, mark price per contract, raw risk row) for this market. Refuses a shared account."""
        risk = self._get("/margin/risk")
        mine, row = [p for p in risk.get("positions", []) if int(_f(p.get("subaccount"), 0)) == self.subaccount], {}
        ticker = self.find_ticker()
        others = [p["market_ticker"] for p in mine if p.get("market_ticker") != ticker and abs(_f(p.get("position"))) > 0]
        if others:
            raise KalshiError(f"This account also holds {', '.join(others)}. The bot needs an account (or subaccount) "
                              "of its own, because it sizes from the whole balance.")
        for p in mine:
            if p.get("market_ticker") == ticker:
                row = p
        return _f(row.get("position")), _f(row.get("mark_price")), row

    def account(self, mark_price: float) -> Account:
        equity = self._equity()
        contracts, mark, _ = self._position()
        return Account(equity=equity, position_usd=contracts * mark)

    def status(self) -> dict:
        """Read-only connection check for the dashboard. Never places an order."""
        out: dict = {"venue": "Kalshi perps", "env": self.env, "keys_set": self.configured, "ok": False, "problems": [],
                     "max_order_usd": self.max_order_usd, "max_position_usd": self.max_position_usd}
        if not self.configured:
            out["problems"].append("Add KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY in Railway.")
            return out
        try:
            out["margin_enabled"] = bool(self._get("/margin/enabled").get("enabled"))
            if not out["margin_enabled"]:
                out["problems"].append("Perps are not enabled on this Kalshi account yet.")
            m = self.market()
            out["market"] = m
            equity = self._equity()
            contracts, mark, row = self._position()
            price = m["mid"] or mark or m["mark"]
            out.update(equity=equity, position_contracts=contracts, position_usd=contracts * (mark or price),
                       leverage=(contracts * (mark or price) / equity) if equity > 0 else None,
                       liquidation_price=_f(row.get("estimated_liquidation_price")) or None,
                       step_usd=m["step"] * price, smallest_order_usd=m["step"] * price)
            if m["status"] != "active" or m["halts"] or not m["open"]:
                out["problems"].append("The market is not trading right now.")
            if equity > 0 and m["step"] * price > MAX_STEP_SHARE * equity:
                out["problems"].append(f"One contract step is ${m['step'] * price:,.2f}, too coarse for a ${equity:,.2f} account.")
            if equity <= 0:
                out["problems"].append("The account has no balance.")
            out["ok"] = not out["problems"]
        except Exception as e:
            out["problems"].append(str(e)[:300])
        return out

    # ---- the one write -----------------------------------------------------

    def submit_market(self, delta_usd: float, ref_price: float) -> Fill:
        none = Fill(delta_usd=0.0, price=ref_price, fee=0.0)
        if abs(delta_usd) < 1e-9:
            return none
        buy = delta_usd > 0
        if not self._get("/margin/enabled").get("enabled"):
            raise KalshiError("Perps are not enabled on this Kalshi account")
        m = self.market()
        if m["status"] != "active" or m["halts"] or not m["open"]:
            raise KalshiError(f"Market {m['ticker']} is not trading (status {m['status']}, halts {m['halts']})")
        if m["bid"] <= 0 or m["ask"] <= 0 or m["ask"] < m["bid"]:
            raise KalshiError(f"Market {m['ticker']} has no two-sided quote")
        if (m["ask"] - m["bid"]) / m["mid"] > self.max_spread:
            raise KalshiError(f"Spread is {(m['ask'] - m['bid']) / m['mid']:.2%}, wider than the {self.max_spread:.2%} limit")
        equity = self._equity()
        contracts, mark, _ = self._position()
        if contracts < 0:
            raise KalshiError("The account is short. This bot is long-only; close the short by hand first.")
        touch, step = (m["ask"] if buy else m["bid"]), m["step"]
        if equity > 0 and step * touch > MAX_STEP_SHARE * equity:
            raise KalshiError(f"One contract step is ${step * touch:,.2f}, too coarse for a ${equity:,.2f} account")
        want_usd = abs(delta_usd)
        if buy:                                                                  # caps only ever shrink a buy;
            want_usd = min(want_usd, self.max_order_usd)                         # a sell (less risk) is never capped
            room = min(self.max_position_usd, equity * self.cfg.max_leverage) - contracts * touch
            want_usd = min(want_usd, max(0.0, room))
        count = math.floor(want_usd / touch / step + 1e-9) * step
        if not buy:
            count = min(count, math.floor(contracts / step + 1e-9) * step)     # never sell more than is held
            if abs(delta_usd) >= contracts * touch - step * touch:               # asked to close: close all of it
                count = contracts
        count = round(count, 2)
        if count <= 0:
            self._record({"skipped": "below one contract step or no room under the caps", "asked_usd": delta_usd})
            return none
        raw = touch * (1 + self.max_slip) if buy else touch * (1 - self.max_slip)
        ticks = math.ceil(raw / m["tick"] - 1e-9) if buy else math.floor(raw / m["tick"] + 1e-9)
        limit = round(ticks * m["tick"], 6)
        body = {"ticker": m["ticker"], "client_order_id": "lt-" + uuid.uuid4().hex, "side": "bid" if buy else "ask",
                "count": f"{count:.2f}", "price": f"{limit:.4f}", "time_in_force": "immediate_or_cancel",
                "self_trade_prevention_type": "taker_at_cross", "subaccount": self.subaccount}
        if not buy:
            body["reduce_only"] = True
        if m["version"]:
            body["market_version"] = m["version"]
        sent = time.time()
        try:
            code, reply = self._http("POST", "/margin/orders", None, body)
        except KalshiError:
            raise
        except Exception as e:
            self._record({"order": body, "error": repr(e)[:200], "uncertain": True})
            raise UncertainOrder(f"No reply to the order ({repr(e)[:120]}); the account will be re-read before any retry")
        ms = round((time.time() - sent) * 1000)
        self._record({"order": body, "status": code, "reply": reply, "ms": ms, "bid": m["bid"], "ask": m["ask"]})
        if code >= 500:
            raise UncertainOrder(f"Kalshi answered {code}; the account will be re-read before any retry")
        if code not in (200, 201):
            raise KalshiError(f"Order refused: {code} {reply.get('code', '')} {reply.get('message', '')}".strip())
        filled = _f(reply.get("fill_count"))
        if filled <= 0:
            return none
        avg = _f(reply.get("average_fill_price"), touch)
        fee = _f(reply.get("average_fee_paid")) * filled
        # report the fill on the engine's price scale: reference price moved by the same ratio as fill vs mid
        return Fill(delta_usd=(1 if buy else -1) * filled * avg, price=ref_price * avg / m["mid"], fee=fee)
