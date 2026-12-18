"""Settings, read from environment variables. Everything that changes risk lives here."""
import os
from dataclasses import dataclass

# Hard ceilings enforced in code. Env values above these are clamped, not trusted.
HARD_MAX_LEVERAGE = 5.0
HARD_MAX_RISK_TARGET = 0.90


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    risk_target: float = 0.15        # the risk dial: annualized volatility target (0.15 = 15%)
    max_leverage: float = 1.0        # hard cap on position size as a multiple of equity
    instrument: str = "spot"         # "spot" (no funding, cap forced to 1x) or "perp"
    fee_rate: float = 0.0025         # fee per unit of notional traded
    rebalance_band: float = 0.08     # only trade when target differs from current by more than this
    start_equity: float = 100.0
    max_drawdown_halt: float = 0.30  # go flat and stop if equity falls this far from its peak
    maintenance_margin: float = 0.025
    mode: str = "paper"              # "live" is a request; real orders also need the locks below
    broker: str = "paper"            # "paper" (built-in simulator) or "sim" (dry run of the live path)
    data_dir: str = "./data"
    symbol: str = "BTC-PERPETUAL"    # Deribit instrument used as the price source
    run_token: str = ""              # required for POST /api/run when set
    telegram_token: str = ""
    telegram_chat_id: str = ""
    guard_loss: float = 0.0          # intraday guard: act if the account is down this much since the daily check (0 = off)
    guard_keep: float = 0.5          # share of the position the guard keeps (0.5 = cut to half, 0 = go flat)
    live_enabled: bool = False       # second lock for real orders (LIVE_ENABLED=true)
    dashboard_password: str = ""     # protects the dashboard and its controls

    @property
    def live_venue(self) -> bool:
        """True only when a real exchange module is selected. None ships in this repo."""
        return self.broker not in ("paper", "sim")

    @property
    def live_ok(self) -> bool:
        """Real orders need all four: live requested, lock opened, a real venue, and a dashboard password."""
        return self.mode == "live" and self.live_enabled and self.live_venue and bool(self.dashboard_password)

    @staticmethod
    def from_env() -> "Settings":
        instrument = os.environ.get("INSTRUMENT", "spot").lower()
        if instrument not in ("spot", "perp"):
            raise ValueError("INSTRUMENT must be 'spot' or 'perp'")
        mode = os.environ.get("MODE", "paper").lower()
        if mode not in ("paper", "live"):
            raise ValueError("MODE must be 'paper' or 'live'")
        max_lev = min(_f("MAX_LEVERAGE", 1.0), HARD_MAX_LEVERAGE)
        if instrument == "spot":
            max_lev = min(max_lev, 1.0)
        return Settings(
            risk_target=max(0.0, min(_f("RISK_TARGET", 0.15), HARD_MAX_RISK_TARGET)),
            max_leverage=max(0.0, max_lev),
            instrument=instrument,
            fee_rate=_f("FEE_RATE", 0.0025 if instrument == "spot" else 0.0005),
            rebalance_band=_f("REBALANCE_BAND", 0.08),
            start_equity=_f("START_EQUITY", 100.0),
            max_drawdown_halt=_f("MAX_DRAWDOWN_HALT", 0.30),
            maintenance_margin=_f("MAINTENANCE_MARGIN", 0.025),
            mode=mode,
            broker=os.environ.get("BROKER", "paper").lower(),
            data_dir=os.environ.get("DATA_DIR", "./data"),
            symbol=os.environ.get("SYMBOL", "BTC-PERPETUAL"),
            run_token=os.environ.get("RUN_TOKEN", ""),
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
            guard_loss=max(0.0, _f("GUARD_LOSS", 0.12 if instrument == "perp" else 0.0)),
            guard_keep=max(0.0, min(_f("GUARD_KEEP", 0.5), 1.0)),
            live_enabled=os.environ.get("LIVE_ENABLED", "").lower() == "true",
            dashboard_password=os.environ.get("DASHBOARD_PASSWORD", ""),
        )
