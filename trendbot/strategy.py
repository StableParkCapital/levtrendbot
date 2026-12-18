"""The strategy itself. Pure functions, no I/O, so backtest and live use identical logic."""
import math

MA_WINDOWS = (50, 100, 200)
VOL_SPAN = 30          # EWMA span (days) for realized volatility
VOL_MIN_PERIODS = 20
DAYS_PER_YEAR = 365    # BTC trades every day


def trend_signal(closes: list[float]) -> float | None:
    """Share of the moving averages that price is above: 0, 1/3, 2/3 or 1."""
    if len(closes) < max(MA_WINDOWS):
        return None
    last = closes[-1]
    above = sum(1 for n in MA_WINDOWS if last > sum(closes[-n:]) / n)
    return above / len(MA_WINDOWS)


def realized_vol(closes: list[float]) -> float | None:
    """Annualized EWMA volatility of daily returns (matches pandas ewm(span, adjust=True).std())."""
    rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
    if len(rets) < VOL_MIN_PERIODS:
        return None
    alpha = 2 / (VOL_SPAN + 1)
    n = len(rets)
    w = [(1 - alpha) ** (n - 1 - i) for i in range(n)]
    sw = sum(w)
    mean = sum(wi * ri for wi, ri in zip(w, rets)) / sw
    var = sum(wi * (ri - mean) ** 2 for wi, ri in zip(w, rets)) / sw
    sw2 = sum(wi * wi for wi in w)
    denom = 1 - sw2 / (sw * sw)          # bias correction, same as pandas
    if denom <= 0:
        return None
    return math.sqrt(var / denom) * math.sqrt(DAYS_PER_YEAR)


def target_weight(closes: list[float], risk_target: float, max_leverage: float) -> dict:
    """Target position as a multiple of equity, using closes up to and including the latest bar."""
    sig = trend_signal(closes)
    vol = realized_vol(closes)
    if sig is None or vol is None or vol <= 0:
        return {"signal": sig, "vol": vol, "target": None}
    raw = sig * risk_target / vol
    return {"signal": sig, "vol": vol, "target": max(0.0, min(raw, max_leverage))}
