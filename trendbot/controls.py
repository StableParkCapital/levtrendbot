"""Runtime controls set from the dashboard. Stored beside the state so they survive restarts.

Controls can only make the bot more cautious or move the risk dial inside the hard ceilings in config.py.
"""
import dataclasses
import json
import os

from .config import Settings, HARD_MAX_RISK_TARGET


def _path(cfg: Settings) -> str:
    return os.path.join(cfg.data_dir, "controls.json")


def load(cfg: Settings) -> dict:
    c = {"paused": False, "risk_target": None}
    if os.path.exists(_path(cfg)):
        with open(_path(cfg)) as f:
            c.update(json.load(f))
    return c


def save(cfg: Settings, c: dict) -> dict:
    os.makedirs(cfg.data_dir, exist_ok=True)
    tmp = _path(cfg) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(c, f)
    os.replace(tmp, _path(cfg))
    return c


def set_risk(cfg: Settings, value: float | None) -> dict:
    c = load(cfg)
    if value is not None:
        value = float(value)
        if not 0 <= value <= HARD_MAX_RISK_TARGET:
            raise ValueError(f"risk target must be between 0 and {HARD_MAX_RISK_TARGET}")
    c["risk_target"] = value
    return save(cfg, c)


def effective(cfg: Settings) -> tuple[Settings, dict]:
    """Settings with the dashboard's risk dial applied, plus the raw controls."""
    c = load(cfg)
    if c.get("risk_target") is not None:
        cfg = dataclasses.replace(cfg, risk_target=min(float(c["risk_target"]), HARD_MAX_RISK_TARGET))
    return cfg, c
