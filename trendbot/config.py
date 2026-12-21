"""Settings, read from environment variables. Everything that changes risk lives here."""
import os
from dataclasses import dataclass

# Hard ceilings enforced in code. Env values above these are clamped, not trusted.
HARD_MAX_LEVERAGE = 5.0
HARD_MAX_RISK_TARGET = 0.90


# Strategy settings may also live in settings.env at the repo root, so they are versioned with the code.
# A Railway variable of the same name always wins. Secrets and the live-trading locks are never read from the file.
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "settings.env")
FILE_KEYS = {"INSTRUMENT", "RISK_TARGET", "MAX_LEVERAGE", "MAX_DRAWDOWN_HALT", "REBALANCE_BAND", "GUARD_LOSS",
             "GUARD_KEEP", "FEE_RATE", "START_EQUITY", "MAINTENANCE_MARGIN", "SYMBOL", "PRICE_SOURCE", "MIN_ORDER_USD", "SLIPPAGE"}


def file_settings(path: str | None = None) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        with open(path or SETTINGS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if "=" in line:
                    k, v = (x.strip() for x in line.split("=", 1))
                    if k in FILE_KEYS and v:
                        out[k] = v
    except FileNotFoundError:
        pass
    return out


def _env(name: str, default=None, _file: dict | None = None):
    """Railway variable first, then settings.env, then the built-in default."""
    if name in os.environ and os.environ[name] != "":
        return os.environ[name]
    return (file_settings() if _file is None else _file).get(name, default)


def _f(name: str, default: float) -> float:
    return float(_env(name, default))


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
    price_source: str = "deribit"    # "deribit", or "polymarket" for that venue's public prices and funding (read-only)
    min_order_usd: float = 0.0       # skip trades smaller than this, as a venue would reject them
    slippage: float = 0.0            # paper fills are this much worse than the daily close (0.0005 = 0.05%)
    heartbeat: bool = True           # one phone message after every daily check, even with no trade
    sharpe_token: str = ""           # lets the SHARPE hub read /api/summary and nothing else (24+ characters)
    account_label: str = "levtrend-paper"
    public_url: str = ""

    @property
    def live_venue(self) -> bool:
        """True only when a real exchange module is selected (kalshi is the one that ships)."""
        return self.broker not in ("paper", "sim")

    @property
    def account_tag(self) -> str:
        """Names the account the saved state belongs to. When it changes, the old records are archived."""
        if self.broker == "kalshi" and self.live_ok:
            return "kalshi-" + (os.environ.get("KALSHI_ENV", "demo") or "demo").lower()
        return f"paper:{self.start_equity:g}"        # with any live lock closed the bot is on its paper simulator

    @property
    def real_money(self) -> bool:
        return self.live_ok and self.account_tag == "kalshi-prod"

    @property
    def live_ok(self) -> bool:
        """Real orders need all four: live requested, lock opened, a real venue, and a dashboard password."""
        return self.mode == "live" and self.live_enabled and self.live_venue and bool(self.dashboard_password)

    @staticmethod
    def from_env() -> "Settings":
        instrument = str(_env("INSTRUMENT", "spot")).lower()
        if instrument not in ("spot", "perp"):
            raise ValueError("INSTRUMENT must be 'spot' or 'perp'")
        mode = os.environ.get("MODE", "paper").lower()
        if mode not in ("paper", "live"):
            raise ValueError("MODE must be 'paper' or 'live'")
        price_source = str(_env("PRICE_SOURCE", "deribit")).lower()
        if price_source not in ("deribit", "polymarket"):
            raise ValueError("PRICE_SOURCE must be 'deribit' or 'polymarket'")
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
            symbol=str(_env("SYMBOL", "BTC-PERPETUAL")),
            run_token=os.environ.get("RUN_TOKEN", ""),
            telegram_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID", ""),
            guard_loss=max(0.0, _f("GUARD_LOSS", 0.12 if instrument == "perp" else 0.0)),
            guard_keep=max(0.0, min(_f("GUARD_KEEP", 0.5), 1.0)),
            live_enabled=os.environ.get("LIVE_ENABLED", "").lower() == "true",
            dashboard_password=os.environ.get("DASHBOARD_PASSWORD", ""),
            price_source=price_source,
            min_order_usd=max(0.0, _f("MIN_ORDER_USD", 0.0)),
            slippage=max(0.0, min(_f("SLIPPAGE", 0.0), 0.02)),
            heartbeat=os.environ.get("HEARTBEAT", "on").lower() not in ("off", "false", "0"),
            sharpe_token=os.environ.get("SHARPE_TOKEN", "").strip(),
            account_label=os.environ.get("ACCOUNT_LABEL", "levtrend-paper").strip() or "levtrend-paper",
            public_url=os.environ.get("PUBLIC_URL", "").strip(),
        )
