"""Polymarket Perps PUBLIC market data, read-only. No key, no account, no orders.

Used only as a price and funding source for paper trading (PRICE_SOURCE=polymarket), so the paper results reflect that
market's own prices, funding and contract terms. This module calls only the unauthenticated /v1/info/* endpoints and
contains no trading or account code.

The market listed in August 2026, which is too short for a 200 day average, so daily bars before the listing come from
Deribit and bars from the listing onward come from here. Daily bars are built from hourly candles so they close at
08:00 UTC, the same clock the rest of the bot uses.
"""
import time
import requests

BASE = "https://api.perpetuals.polymarket.com"
DAY_MS, HOUR_MS = 86_400_000, 3_600_000
BAR_OFFSET = 8 * HOUR_MS
SYMBOL = "BTC-USD"

_inst: dict | None = None
_hours: dict[int, tuple[float, float]] = {}      # hour open ts -> (close, low), completed hours only
_funding: dict[int, float] = {}                  # funding timestamp (rounded to the hour) -> hourly rate


def _get(path: str, **params):
    last = None
    for attempt in range(4):
        try:
            r = requests.get(BASE + path, params=params, timeout=30)
            if r.status_code == 200:
                return r.json()
            last = f"{r.status_code} {r.text[:200]}"
        except requests.RequestException as e:
            last = repr(e)
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Polymarket public data {path} failed: {last}")


def instrument(symbol: str = SYMBOL) -> dict:
    global _inst
    if _inst is None or _inst.get("symbol") != symbol:
        found = [i for i in _get("/v1/info/instruments") if i.get("symbol") == symbol]
        if not found:
            raise RuntimeError(f"Polymarket has no instrument named {symbol}")
        _inst = found[0]
    return _inst


def ticker(symbol: str = SYMBOL) -> dict:
    found = [t for t in _get("/v1/info/tickers") if t.get("symbol") == symbol]
    if not found:
        raise RuntimeError(f"Polymarket has no ticker for {symbol}")
    return found[0]


def last_price(symbol: str = SYMBOL) -> float:
    return float(ticker(symbol)["mark_price"])


def _load_hours(symbol: str, now_ms: int) -> None:
    inst = instrument(symbol)
    start = max(_hours) + HOUR_MS if _hours else int(inst["ui_live_time"])
    while start < now_ms:
        page = _get("/v1/info/klines", instrument_id=inst["instrument_id"], interval="1h", start_timestamp=start)
        rows = page.get("data") or []
        for ts, _o, _h, low, close, *_ in rows:
            if ts + HOUR_MS <= now_ms:                       # skip the hour still forming
                _hours[int(ts)] = (float(close), float(low))
        if not page.get("more") or not rows:
            break
        start = int(rows[-1][0]) + HOUR_MS


def daily_bars(symbol: str, now_ms: int) -> list[dict]:
    """Completed 08:00-to-08:00 UTC bars since the listing, oldest first. A bar needs all 24 of its hours."""
    _load_hours(symbol, now_ms)
    days: dict[int, list[tuple[float, float]]] = {}
    for ts in sorted(_hours):
        days.setdefault((ts - BAR_OFFSET) // DAY_MS * DAY_MS + BAR_OFFSET, []).append(_hours[ts])
    return [{"ts": d, "close": h[-1][0], "low": min(x[1] for x in h)}
            for d, h in sorted(days.items()) if len(h) >= 23 and d + DAY_MS <= now_ms]


def hourly_close(symbol: str, at_ms: int) -> float | None:
    _load_hours(symbol, at_ms)
    done = [ts for ts in _hours if ts + HOUR_MS <= at_ms]
    return _hours[max(done)][0] if done else None


def funding_by_bar(symbol: str, start_ms: int, end_ms: int) -> dict[int, float]:
    """Sum of hourly funding inside each daily bar, keyed by bar open. The API returns at most 100 rows per call,
    newest first, so history is read in four-day windows and cached."""
    inst = instrument(symbol)
    start_ms = max(start_ms, int(inst["ui_live_time"]))
    s = start_ms
    while s < end_ms:
        e = min(s + 4 * DAY_MS, end_ms)
        missing = any(h not in _funding for h in range(s // HOUR_MS * HOUR_MS + HOUR_MS, e, HOUR_MS))
        if missing:
            for row in _get("/v1/info/funding", instrument_id=inst["instrument_id"], start_timestamp=s,
                            end_timestamp=e).get("data") or []:
                _funding[round(int(row["timestamp"]) / HOUR_MS) * HOUR_MS] = float(row["funding_rate"])
        s = e
    out: dict[int, float] = {}
    for ts, rate in _funding.items():
        if start_ms < ts <= end_ms:                          # a payment stamped at ts covers the hour ending at ts
            bar = ((ts - 1 - BAR_OFFSET) // DAY_MS) * DAY_MS + BAR_OFFSET
            out[bar] = out.get(bar, 0.0) + rate
    return out


def venue(symbol: str = SYMBOL) -> dict:
    """Contract terms and live market numbers for the dashboard and for matching the paper simulator to the venue."""
    inst, t = instrument(symbol), ticker(symbol)
    fees = [f for f in _get("/v1/info/fees").get("fee_schedule", []) if f.get("instrument_type") == "perpetual"]
    fee = next((f for f in fees if f.get("category") == inst.get("category")), fees[0] if fees else {})
    max_lev = float(inst["max_leverage"])
    rate = float(t["funding_rate"])
    return {
        "name": "Polymarket Perps (public data, read-only)", "symbol": symbol,
        "mark_price": float(t["mark_price"]), "index_price": float(t["index_price"]),
        "funding_rate_hour": rate, "funding_rate_year": rate * 24 * 365, "next_funding": int(t["next_funding"]),
        "taker_fee": float(fee.get("taker_fee_rate", 0.0005)), "maker_fee": float(fee.get("maker_fee_rate", 0.0002)),
        "max_leverage": max_lev, "maintenance_margin": 0.5 / max_lev,     # the venue's rule: MMR = 0.5 / max leverage
        "liquidation_fee": float(inst.get("liquidation_fee", 0.01)), "min_order_usd": float(inst.get("min_notional", 10)),
        "listed": int(inst["ui_live_time"]),
    }
