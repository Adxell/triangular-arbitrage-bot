"""
models.py - Dataclasses and types used throughout the system.

Defines the data structures for arbitrage triangles,
Order Book snapshots, detected opportunities, and
execution results.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class TradeSide(str, Enum):
    """Direction of a trade within the triangle."""
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True, slots=True)
class TriangleLeg:
    """A single step (leg) within an arbitrage triangle.

    Attributes:
        symbol: Trading pair on Binance (e.g. "ETHUSDT").
        side: Whether to buy or sell this pair.
        base: Base currency of the pair (e.g. "ETH").
        quote: Quote currency of the pair (e.g. "USDT").
    """
    symbol: str
    side: TradeSide
    base: str
    quote: str


@dataclass(frozen=True, slots=True)
class Triangle:
    """Complete 3-pair triangle for arbitrage.

    Example: USDT -> ETH (buy ETHUSDT) -> BTC (sell ETHBTC) -> USDT (sell BTCUSDT)

    Attributes:
        id: Human-readable identifier (e.g. "USDT>ETH>BTC>USDT").
        legs: Tuple of exactly 3 TriangleLeg.
        symbols: Set of the 3 symbols involved (for fast lookup).
    """
    id: str
    legs: tuple[TriangleLeg, TriangleLeg, TriangleLeg]
    symbols: frozenset[str]


@dataclass(slots=True)
class OrderBookSnapshot:
    """Snapshot of the order book for a pair.

    Stores the best bid and ask with their quantities
    for arbitrage calculations.

    Attributes:
        symbol: Trading pair.
        best_bid: Best buy price (what someone is willing to pay).
        best_bid_qty: Quantity available at the best bid.
        best_ask: Best sell price (what someone is asking for).
        best_ask_qty: Quantity available at the best ask.
        timestamp: Time of last update (monotonic).
    """
    symbol: str
    best_bid: float = 0.0
    best_bid_qty: float = 0.0
    best_ask: float = 0.0
    best_ask_qty: float = 0.0
    timestamp: float = field(default_factory=time.monotonic)

    @property
    def is_valid(self) -> bool:
        """Check that the snapshot has usable data."""
        return (
            self.best_bid > 0
            and self.best_ask > 0
            and self.best_bid < self.best_ask
            and self.best_bid_qty > 0
            and self.best_ask_qty > 0
        )

    @property
    def spread_pct(self) -> float:
        """Spread of the pair as a percentage."""
        if self.best_bid <= 0:
            return float("inf")
        return (self.best_ask - self.best_bid) / self.best_bid


@dataclass(slots=True)
class ArbitrageOpportunity:
    """Detected arbitrage opportunity.

    Attributes:
        triangle: The triangle involved.
        gross_profit_pct: Gross profit before fees (%).
        net_profit_pct: Net profit after fees (%).
        expected_profit_amount: Expected profit in base currency.
        input_amount: Initial amount in base currency.
        intermediate_amounts: Expected amounts at each step.
        prices_used: Bid/ask prices used for calculation.
        detected_at: Detection timestamp.
    """
    triangle: Triangle
    gross_profit_pct: float
    net_profit_pct: float
    expected_profit_amount: float
    input_amount: float
    intermediate_amounts: tuple[float, float, float] = (0.0, 0.0, 0.0)
    prices_used: tuple[float, float, float] = (0.0, 0.0, 0.0)
    detected_at: float = field(default_factory=time.time)


@dataclass(slots=True)
class TradeResult:
    """Result of executing a single triangle leg.

    Attributes:
        symbol: Executed pair.
        side: Buy or sell.
        expected_price: Expected price at signal time.
        executed_price: Actual execution price.
        quantity: Executed quantity.
        cost: Total cost (price x quantity).
        fee: Fee paid.
        slippage_pct: Actual slippage vs. expected.
        order_id: Order ID on Binance.
        latency_ms: Execution time in milliseconds.
        success: Whether the order executed successfully.
        error: Error message if failed.
    """
    symbol: str
    side: TradeSide
    expected_price: float = 0.0
    executed_price: float = 0.0
    quantity: float = 0.0
    cost: float = 0.0
    fee: float = 0.0
    slippage_pct: float = 0.0
    order_id: Optional[str] = None
    latency_ms: float = 0.0
    success: bool = False
    error: Optional[str] = None


@dataclass(slots=True)
class ArbitrageExecution:
    """Complete result of a triangle execution.

    Attributes:
        opportunity: The opportunity that triggered the execution.
        trades: Results of the 3 trades.
        total_latency_ms: Total latency of all 3 orders.
        actual_profit_pct: Actual profit obtained.
        actual_profit_amount: Actual profit in base currency.
        fully_executed: Whether all 3 trades completed.
    """
    opportunity: ArbitrageOpportunity
    trades: list[TradeResult] = field(default_factory=list)
    total_latency_ms: float = 0.0
    actual_profit_pct: float = 0.0
    actual_profit_amount: float = 0.0
    fully_executed: bool = False
