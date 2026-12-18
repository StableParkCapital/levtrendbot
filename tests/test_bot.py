import math
import os
import random

import pytest

from trendbot.config import Settings, HARD_MAX_LEVERAGE, HARD_MAX_RISK_TARGET
from trendbot.engine import State, step
from trendbot.strategy import trend_signal, realized_vol, target_weight


def series(n=400, drift=0.001, vol=0.03, seed=1):
    random.seed(seed)
    p, out = 100.0, []
    for _ in range(n):
        p *= 1 + random.gauss(drift, vol)
        out.append(p)
    return out


def test_signal_values():
    up = [100 * 1.01 ** i for i in range(300)]
    down = [100 * 0.99 ** i for i in range(300)]
    assert trend_signal(up) == 1.0
    assert trend_signal(down) == 0.0
    assert trend_signal(up[:100]) is None            # not enough history


def test_vol_matches_pandas():
    pd = pytest.importorskip("pandas")
    c = series()
    expect = pd.Series(c).pct_change().ewm(span=30, min_periods=20).std().iloc[-1] * math.sqrt(365)
    assert realized_vol(c) == pytest.approx(expect, rel=1e-9)


def test_target_respects_cap_and_never_shorts():
    calm_up = [100 * 1.002 ** i for i in range(300)]
    calm_up = [p * (1 + 0.0005 * ((i % 2) * 2 - 1)) for i, p in enumerate(calm_up)]   # tiny vol
    t = target_weight(calm_up, risk_target=0.9, max_leverage=2.0)
    assert t["target"] == 2.0                        # raw size is huge, cap binds
    assert target_weight([100 * 0.99 ** i for i in range(300)], 0.9, 2.0)["target"] == 0.0


def test_env_clamps(monkeypatch):
    monkeypatch.setenv("INSTRUMENT", "perp")
    monkeypatch.setenv("MAX_LEVERAGE", "50")
    monkeypatch.setenv("RISK_TARGET", "5")
    cfg = Settings.from_env()
    assert cfg.max_leverage == HARD_MAX_LEVERAGE and cfg.risk_target == HARD_MAX_RISK_TARGET
    monkeypatch.setenv("INSTRUMENT", "spot")
    assert Settings.from_env().max_leverage == 1.0   # spot can never be leveraged
    monkeypatch.setenv("MODE", "live")
    monkeypatch.setenv("LIVE_ENABLED", "true")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "x")
    cfg = Settings.from_env()
    assert cfg.mode == "live" and not cfg.live_ok      # no real venue installed, so it stays paper


def _walk(cfg, closes, lows=None, start=250):
    st = State(equity=100.0, peak_equity=100.0, last_close=closes[start - 1])
    rows = []
    for i in range(start, len(closes)):
        bar = {"ts": i, "close": closes[i], "low": (lows[i] if lows else closes[i])}
        rows.append(step(st, cfg, closes[max(0, i - 260):i + 1], bar))
    return st, rows


def test_no_lookahead_first_bar_earns_nothing():
    c = series()
    st, rows = _walk(Settings(), c)
    # flat coming in, so equity after bar 1 can only change by the fee on the first trade
    assert rows[0]["equity"] <= 100.0


def test_weight_never_exceeds_cap():
    cfg = Settings(instrument="perp", max_leverage=2.0, risk_target=0.9, fee_rate=0.0005, max_drawdown_halt=0.99)
    _, rows = _walk(cfg, series(vol=0.004, drift=0.002))
    assert max(r["target"] for r in rows) <= 2.0


def test_drawdown_halt_goes_flat_and_stays_flat():
    c = [100 * 1.004 ** i for i in range(300)] + [0] * 0
    crash = c + [c[-1] * 0.93 ** k for k in range(1, 12)] + [c[-1] * 0.5 * 1.02 ** k for k in range(1, 60)]
    cfg = Settings(risk_target=0.9, max_leverage=1.0, max_drawdown_halt=0.10)
    st, rows = _walk(cfg, crash)
    assert st.halted and st.weight == 0.0
    halted_at = next(i for i, r in enumerate(rows) if r["event"] == "HALTED")
    assert all(r["weight"] == 0 for r in rows[halted_at:])


def test_perp_liquidation_on_intraday_low():
    c = [100 * 1.003 ** i for i in range(300)]
    c = [p * (1 + 0.0005 * ((i % 2) * 2 - 1)) for i, p in enumerate(c)]
    cfg = Settings(instrument="perp", risk_target=0.9, max_leverage=4.0, fee_rate=0.0005, max_drawdown_halt=0.99)
    closes = c + [c[-1], c[-1]]
    lows = closes[:-1] + [closes[-1] * 0.70]         # 30% intraday wick against a 4x long
    st, rows = _walk(cfg, closes, lows)
    assert rows[-1]["event"] == "LIQUIDATED" and st.equity < 1 and st.halted


def test_settings_file_is_used_and_env_wins_and_secrets_are_ignored(monkeypatch, tmp_path):
    from trendbot import config
    f = tmp_path / "settings.env"
    f.write_text("INSTRUMENT=perp  # comment\nRISK_TARGET=0.75\nMAX_LEVERAGE=3.75\nMODE=live\nLIVE_ENABLED=true\n"
                 "BROKER=somewhere\nDASHBOARD_PASSWORD=oops\n")
    monkeypatch.setattr(config, "SETTINGS_FILE", str(f))
    for k in ("INSTRUMENT", "RISK_TARGET", "MAX_LEVERAGE", "MODE", "LIVE_ENABLED", "BROKER", "DASHBOARD_PASSWORD", "GUARD_LOSS"):
        monkeypatch.delenv(k, raising=False)
    cfg = Settings.from_env()
    assert (cfg.instrument, cfg.risk_target, cfg.max_leverage) == ("perp", 0.75, 3.75)
    assert cfg.guard_loss == 0.12                               # perp default follows the file's instrument
    assert cfg.mode == "paper" and not cfg.live_enabled and cfg.broker == "paper" and cfg.dashboard_password == ""
    monkeypatch.setenv("RISK_TARGET", "0.30")
    assert Settings.from_env().risk_target == 0.30              # a Railway variable overrides the file


def test_repo_settings_file_matches_the_chosen_setup(monkeypatch):
    for k in ("INSTRUMENT", "RISK_TARGET", "MAX_LEVERAGE", "MAX_DRAWDOWN_HALT", "MODE", "GUARD_LOSS", "REBALANCE_BAND"):
        monkeypatch.delenv(k, raising=False)
    cfg = Settings.from_env()
    assert (cfg.instrument, cfg.risk_target, cfg.max_leverage, cfg.max_drawdown_halt) == ("perp", 0.75, 3.75, 0.70)
    assert cfg.rebalance_band == 0.08 and cfg.guard_loss == 0.12 and cfg.mode == "paper" and not cfg.live_ok
