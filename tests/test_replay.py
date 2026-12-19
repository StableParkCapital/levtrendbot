import os
from dataclasses import replace

import pytest

from trendbot import replay
from trendbot.config import Settings

CFG = Settings(instrument="perp", risk_target=0.75, max_leverage=3.75, fee_rate=0.0005, max_drawdown_halt=0.70,
               guard_loss=0.12, guard_keep=0.5)


def events(name, cfg=CFG):
    return replay.run(cfg, name)["summary"]["events"]


def test_every_scenario_runs_and_is_repeatable():
    for name in replay.SCENARIOS:
        a, b = replay.run(CFG, name), replay.run(CFG, name)
        assert a == b                                   # same settings, same result
        assert a["made_up_prices"] and a["series"] and a["summary"]["days"] == len(a["series"])
        assert all(r["balance"] > 0 for r in a["series"])


def test_uptrend_buys_then_ends_flat():
    out = replay.run(CFG, "uptrend")
    assert out["summary"]["events"].get("BUY") and out["summary"]["events"].get("SELL")
    assert out["series"][-1]["position"] == 0 and not out["summary"]["halted"]


def test_shock_fires_the_guard_and_gap_fires_the_kill_switch():
    assert events("shock").get("GUARD")
    gap = replay.run(CFG, "gap")
    assert gap["summary"]["halted"] and gap["summary"]["events"].get("HALTED") == 1
    assert gap["series"][-1]["position"] == 0


def test_guard_off_means_no_guard_events_and_spot_never_exceeds_one():
    assert not events("shock", replace(CFG, guard_loss=0.0)).get("GUARD")
    spot = replay.run(Settings(), "uptrend")
    assert spot["summary"]["largest_position"] <= 1.0 + 1e-9 and spot["summary"]["funding"] == 0


def test_replay_is_always_paper_and_writes_nothing(tmp_path):
    cfg = replace(CFG, mode="live", live_enabled=True, broker="somevenue", data_dir=str(tmp_path / "d"))
    replay.run(cfg, "uptrend")                           # must not look for a broker or touch the data folder
    assert not os.path.exists(cfg.data_dir)


def test_unknown_scenario_is_rejected():
    with pytest.raises(ValueError):
        replay.run(CFG, "nope")
