"""Order layer. The strategy never talks to an exchange directly; it talks to a Broker.

BROKER=paper (default) uses the built-in simulator in engine.step and needs no broker object.
BROKER=sim runs the live execution path against a simulated exchange with slippage (a dry run).
BROKER=kalshi sends real orders to Kalshi perps (trendbot/kalshi.py): its demo exchange by default, real money
only with KALSHI_ENV=prod and every live lock open.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class Account:
    equity: float          # account value in USD
    position_usd: float    # signed BTC exposure in USD (long > 0)


@dataclass
class Fill:
    delta_usd: float       # signed notional traded
    price: float           # average fill price
    fee: float


class Broker(ABC):
    name = "base"

    @abstractmethod
    def account(self, mark_price: float) -> Account:
        """Current equity and position, valued at mark_price where the venue does not supply a mark."""

    @abstractmethod
    def submit_market(self, delta_usd: float, ref_price: float) -> Fill:
        """Buy (delta_usd > 0) or sell (delta_usd < 0) that much notional at market. Must be idempotent-safe:
        raise on any uncertain outcome instead of guessing, so the engine never double-trades."""


class SimBroker(Broker):
    """Simulated exchange for dry runs and tests: fills at ref_price plus slippage, charges a fee."""
    name = "sim"

    def __init__(self, cash: float, fee_rate: float = 0.0005, slippage: float = 0.0005):
        self.cash, self.btc = cash, 0.0
        self.fee_rate, self.slippage = fee_rate, slippage

    def account(self, mark_price: float) -> Account:
        pos = self.btc * mark_price
        return Account(equity=self.cash + pos, position_usd=pos)

    def submit_market(self, delta_usd: float, ref_price: float) -> Fill:
        price = ref_price * (1 + self.slippage * (1 if delta_usd > 0 else -1))
        qty = delta_usd / ref_price
        fee = abs(qty * price) * self.fee_rate
        self.cash -= qty * price + fee
        self.btc += qty
        return Fill(delta_usd=qty * price, price=price, fee=fee)


REGISTRY: dict[str, type[Broker]] = {"sim": SimBroker}


def get_broker(cfg) -> Broker | None:
    if cfg.broker == "paper":
        return None
    if cfg.broker == "sim":
        return SimBroker(cash=cfg.start_equity, fee_rate=cfg.fee_rate)
    if cfg.broker == "kalshi":
        from .kalshi import KalshiBroker
        return KalshiBroker(cfg)
    raise ValueError(f"No broker named '{cfg.broker}' is installed.")
