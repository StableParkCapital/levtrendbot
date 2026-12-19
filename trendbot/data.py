"""Market data (public APIs, no key needed). Daily bars run 08:00 to 08:00 UTC.

SOURCE picks where prices come from. "deribit" (default) uses Deribit for everything. "polymarket" keeps Deribit for
the long history the 200 day average needs, and uses Polymarket Perps public data for every bar since that market
listed, plus its funding and its mark price. Both are read-only price feeds.
"""
import time
import requests

from . import polymarket

SOURCE = "deribit"


def use(source: str) -> None:
    global SOURCE
    if source not in ("deribit", "polymarket"):
        raise ValueError("PRICE_SOURCE must be 'deribit' or 'polymarket'")
    SOURCE = source

BASE = "https://www.deribit.com/api/v2/public/"
DAY_MS = 86_400_000


def _get(method: str, **params):
    last = None
    for attempt in range(4):
        try:
            r = requests.get(BASE + method, params=params, timeout=30)
            if r.status_code == 200:
                return r.json()["result"]
            last = f"{r.status_code} {r.text[:200]}"
        except requests.RequestException as e:  # network hiccup: retry
            last = repr(e)
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Deribit {method} failed: {last}")


def daily_bars(symbol: str, start_ms: int, now_ms: int | None = None) -> list[dict]:
    """Completed daily bars only, oldest first: {ts (bar open, ms), close, low}."""
    now_ms = now_ms or int(time.time() * 1000)
    bars = _deribit_daily_bars(symbol, start_ms, now_ms)
    if SOURCE == "polymarket":
        pm = {b["ts"]: b for b in polymarket.daily_bars(polymarket.SYMBOL, now_ms) if b["ts"] >= start_ms}
        bars = [pm.pop(b["ts"], b) for b in bars]                    # the venue's own close where it has one
        last = bars[-1]["ts"] if bars else 0
        bars += [b for ts, b in sorted(pm.items()) if ts > last]
    return bars


def _deribit_daily_bars(symbol: str, start_ms: int, now_ms: int) -> list[dict]:
    c = _get("get_tradingview_chart_data", instrument_name=symbol,
             start_timestamp=start_ms, end_timestamp=now_ms, resolution="1D")
    bars = [{"ts": t, "close": cl, "low": lo} for t, cl, lo in zip(c["ticks"], c["close"], c["low"])]
    return [b for b in bars if b["ts"] + DAY_MS <= now_ms]   # drop the bar still forming


def funding_by_bar(symbol: str, start_ms: int, end_ms: int) -> dict[int, float]:
    """Sum of hourly funding (paid by longs when positive) inside each daily bar, keyed by bar open."""
    out = _deribit_funding_by_bar(symbol, start_ms, end_ms)
    if SOURCE == "polymarket":
        listed = int(polymarket.instrument()["ui_live_time"])
        out = {ts: v for ts, v in out.items() if ts + DAY_MS <= listed}       # Deribit only before the listing
        out.update(polymarket.funding_by_bar(polymarket.SYMBOL, start_ms, end_ms))
    return out


def _deribit_funding_by_bar(symbol: str, start_ms: int, end_ms: int) -> dict[int, float]:
    out: dict[int, float] = {}
    seen: set[int] = set()
    s = start_ms
    while s < end_ms:
        e = min(s + 30 * DAY_MS, end_ms)
        for row in _get("get_funding_rate_history", instrument_name=symbol, start_timestamp=s, end_timestamp=e):
            ts = row["timestamp"]
            if ts in seen:
                continue
            seen.add(ts)
            # funding stamped at ts covers the hour ending at ts; bars open at 08:00 UTC
            bar = ((ts - 1 - 8 * 3_600_000) // DAY_MS) * DAY_MS + 8 * 3_600_000
            out[bar] = out.get(bar, 0.0) + row["interest_1h"]
        s = e
        time.sleep(0.1)
    return out


def hourly_close(symbol: str, at_ms: int) -> float | None:
    """Close of the hourly bar that ends at (or just before) at_ms. Used for 1-hour markouts."""
    if SOURCE == "polymarket":
        return polymarket.hourly_close(polymarket.SYMBOL, at_ms)
    c = _get("get_tradingview_chart_data", instrument_name=symbol,
             start_timestamp=at_ms - 3 * 3_600_000, end_timestamp=at_ms, resolution="60")
    done = [cl for t, cl in zip(c["ticks"], c["close"]) if t + 3_600_000 <= at_ms]
    return done[-1] if done else None


def last_price(symbol: str) -> float:
    """Current mark price, for the intraday guard. The mark is steadier than the last trade during a spike."""
    if SOURCE == "polymarket":
        return polymarket.last_price()
    t = _get("ticker", instrument_name=symbol)
    return float(t.get("mark_price") or t["last_price"])
