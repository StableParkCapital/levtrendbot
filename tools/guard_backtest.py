"""Hour-by-hour backtest of the intraday guard. Research script, not used by the running bot.

Inputs (CSV, from Deribit's public API): hourly bars (ts,open,high,low,close), daily bars (t,close,...),
hourly funding (timestamp,interest_1h). Usage: python tools/guard_backtest.py HOURLY DAILY FUNDING
"""
import sys
import numpy as np
import pandas as pd

H = 3_600_000


def load(hourly, daily, funding):
    h = pd.read_csv(hourly)
    d = pd.read_csv(daily, parse_dates=["t"]).set_index("t")["close"]
    f = pd.read_csv(funding).drop_duplicates("timestamp").set_index("timestamp")["interest_1h"]
    sig = sum((d > d.rolling(n).mean()).astype(float) for n in (50, 100, 200)) / 3
    vol = d.pct_change().ewm(span=30, min_periods=20).std() * np.sqrt(365)
    return h, d, f, sig, vol


def run(h, d, f, sig, vol, tv=0.75, cap=3.75, band=0.08, fee=0.0005, mmr=0.083, start="2019-05-01",
        kind=None, thr=0.0, keep=0.0, slip=0.003):
    """kind: None (no guard); 'loss' / 'drop' = checked at each hourly close (account loss / BTC drop since the
    daily close); 'stop' = a resting stop order at the exchange, set at the daily check where the account would be
    down `thr`, filled inside the hour at the stop price less `slip`."""
    tgt = (sig * tv / vol).clip(0, cap)
    tgt_at = {int(t.value // 10**6) + 24 * H: v for t, v in tgt.items()}       # decision time = bar open + 24h
    ts, lo, cl = h.ts.values, h.low.values, h.close.values
    fund = f.reindex(ts + H).fillna(0).values                                   # funding stamped at the hour's end
    i0 = int(np.searchsorted(ts, pd.Timestamp(start).value // 10**6 + 8 * H))
    E, q, ref, E_ref, fired, q_ref = 100.0, 0.0, cl[i0 - 1], 100.0, False, 0.0
    daily_eq, liqs, guards, closest = [], [], 0, 0.0
    for i in range(i0, len(ts)):
        prev = cl[i - 1]
        if ts[i] % (24 * H) == 8 * H:                                           # daily check, at the bar that just closed
            daily_eq.append((ts[i], E))
            x = tgt_at.get(int(ts[i]))
            w = q * prev / E if E > 0 else 0.0
            if x is not None and not np.isnan(x) and (abs(x - w) > band * max(1, cap) or (x == 0 and w > 0)):
                E -= abs(x - w) * fee * E
                q = x * E / prev
            ref, E_ref, fired, q_ref = prev, E, False, q
        if q > 0 and kind == "stop" and not fired:
            stop_px = ref * (1 - thr * E_ref / (q_ref * ref)) if q_ref > 0 else 0.0
            if lo[i] <= stop_px:                                                # stop touched inside this hour
                fill = min(stop_px, prev) * (1 - slip)                          # gaps fill at the worse price
                sold = q * (1 - keep)
                E += sold * (fill - prev) - sold * fill * fee
                q, fired, guards = q * keep, True, guards + 1
        if q > 0:
            E_low = E + q * (lo[i] - prev)
            need = mmr * q * lo[i]
            closest = max(closest, (E - E_low) / max(E - need, 1e-9))
            if E_low <= need:                                                   # liquidated inside the hour
                liqs.append(str(pd.Timestamp(ts[i], unit="ms").date())); E, q = E * 0.0001, 0.0
                continue
            E += q * (cl[i] - prev) - q * cl[i] * fund[i]
            if kind in ("loss", "drop") and not fired:
                hit = (E / E_ref - 1 <= -thr) if kind == "loss" else (cl[i] / ref - 1 <= -thr)
                if hit:
                    sold = q * (1 - keep)
                    E -= sold * cl[i] * (slip + fee)                            # crash-condition slippage plus fee
                    q, fired, guards = q * keep, True, guards + 1
    s = pd.Series([e for _, e in daily_eq], index=pd.to_datetime([t for t, _ in daily_eq], unit="ms"))
    r = s.pct_change().dropna()
    yrs = len(s) / 365
    return {"end": s.iloc[-1], "cagr": (max(s.iloc[-1], 1e-9) / 100) ** (1 / yrs) - 1,
            "sharpe": r.mean() / r.std() * np.sqrt(365), "maxdd": (s / s.cummax() - 1).min(), "worst_day": r.min(),
            "var99": np.quantile(r, 0.01), "guards": guards, "guards_per_yr": guards / yrs, "liqs": liqs,
            "closest_call": closest}


if __name__ == "__main__":
    data = load(*sys.argv[1:4])
    variants = [("no guard", {})] + [(f"account loss {int(t*100)}% -> {'flat' if k == 0 else 'half'}", dict(kind="loss", thr=t, keep=k))
                                      for t in (0.08, 0.10, 0.12, 0.15, 0.20) for k in (0.0, 0.5)] + \
               [(f"BTC drop {int(t*100)}% -> flat", dict(kind="drop", thr=t, keep=0.0)) for t in (0.06, 0.08, 0.10)] + \
               [(f"stop order {int(t*100)}% -> {'flat' if k == 0 else 'half'}", dict(kind="stop", thr=t, keep=k, slip=0.005))
                for t in (0.08, 0.10, 0.12, 0.15, 0.20) for k in (0.0, 0.5)] + \
               [(f"stop order {int(t*100)}% -> flat, 2% slip", dict(kind="stop", thr=t, keep=0.0, slip=0.02)) for t in (0.10, 0.15)]
    for name, kw in variants:
        o = run(*data, **kw)
        print(f"{name:28s} end ${o['end']:>7,.0f} CAGR {o['cagr']*100:3.0f}% Sharpe {o['sharpe']:.2f} maxDD {o['maxdd']*100:4.0f}% "
              f"worst day {o['worst_day']*100:4.0f}% VaR99 {o['var99']*100:5.1f}% guards/yr {o['guards_per_yr']:4.1f} "
              f"liq {len(o['liqs'])} closest {o['closest_call']:.2f}")
