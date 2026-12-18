"""Market data from Deribit's public API (no key needed). Daily bars run 08:00 to 08:00 UTC."""
import time
import requests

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
    c = _get("get_tradingview_chart_data", instrument_name=symbol,
             start_timestamp=start_ms, end_timestamp=now_ms, resolution="1D")
    bars = [{"ts": t, "close": cl, "low": lo} for t, cl, lo in zip(c["ticks"], c["close"], c["low"])]
    return [b for b in bars if b["ts"] + DAY_MS <= now_ms]   # drop the bar still forming


def funding_by_bar(symbol: str, start_ms: int, end_ms: int) -> dict[int, float]:
    """Sum of hourly funding (paid by longs when positive) inside each daily bar, keyed by bar open."""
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
    c = _get("get_tradingview_chart_data", instrument_name=symbol,
             start_timestamp=at_ms - 3 * 3_600_000, end_timestamp=at_ms, resolution="60")
    done = [cl for t, cl in zip(c["ticks"], c["close"]) if t + 3_600_000 <= at_ms]
    return done[-1] if done else None


def last_price(symbol: str) -> float:
    """Current mark price, for the intraday guard. The mark is steadier than the last trade during a spike."""
    t = _get("ticker", instrument_name=symbol)
    return float(t.get("mark_price") or t["last_price"])
