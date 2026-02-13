"""
arbitrage_engine.py - Triangular arbitrage calculation engine.

Evaluates in real time whether a triangle presents a profitable
opportunity after considering fees, using actual bid/ask prices
from the Order Book (not the last traded price).

Key logic:
- To BUY a pair: we use the ASK price (what someone is asking)
- To SELL a pair: we use the BID price (what someone is offering)
- Each step applies the Binance fee (0.1% or 0.075% with BNB)
"""

from __future__ import annotations

import logging
import time
from typing import Optional

from config import FEE_PCT, MIN_PROFIT_PCT, TRADE_AMOUNT
from models import (
    ArbitrageOpportunity,
    OrderBookSnapshot,
    Triangle,
    TriangleLeg,
    TradeSide,
)
from orderbook_manager import OrderBookManager

logger = logging.getLogger("arbitrage_bot.engine")

# Fee multiplier: what you receive after paying the fee
# If fee is 0.1% (0.001), you receive 99.9% (0.999) of each trade
FEE_MULTIPLIER = 1.0 - FEE_PCT


def _get_price_for_leg(
    leg: TriangleLeg,
    book: OrderBookSnapshot,
) -> float:
    """Get the relevant price for a leg based on its direction.

    - BUY: Use the ASK price (price at which we can buy).
    - SELL: Use the BID price (price at which we can sell).

    Returns:
        The price to use for calculation, or 0 if invalid.
    """
    if leg.side == TradeSide.BUY:
        return book.best_ask
    else:
        return book.best_bid


def _simulate_leg(
    leg: TriangleLeg,
    book: OrderBookSnapshot,
    amount_in: float,
) -> tuple[float, float]:
    """Simulate the execution of a leg and return the resulting amount.

    For BUY (e.g. buy ETH with USDT on ETHUSDT):
        - We have `amount_in` units of quote (USDT)
        - We buy at ASK price
        - We receive: (amount_in / ask_price) * fee_multiplier in base (ETH)

    For SELL (e.g. sell ETH for BTC on ETHBTC):
        - We have `amount_in` units of base (ETH)
        - We sell at BID price
        - We receive: (amount_in * bid_price) * fee_multiplier in quote (BTC)

    Returns:
        Tuple (amount_out, price_used).
    """
    price = _get_price_for_leg(leg, book)
    if price <= 0:
        return 0.0, 0.0

    if leg.side == TradeSide.BUY:
        # Buy base with quote
        amount_out = (amount_in / price) * FEE_MULTIPLIER
    else:
        # Sell base for quote
        amount_out = (amount_in * price) * FEE_MULTIPLIER

    return amount_out, price


def evaluate_triangle(
    triangle: Triangle,
    ob_manager: OrderBookManager,
    input_amount: Optional[float] = None,
) -> Optional[ArbitrageOpportunity]:
    """Evaluate whether a triangle has a profitable arbitrage opportunity.

    Simulates the full path:
    1. BASE -> Coin A (leg 1)
    2. Coin A -> Coin B (leg 2)
    3. Coin B -> BASE (leg 3)

    Calculates net profit after 3 fees and compares
    against MIN_PROFIT_PCT.

    Args:
        triangle: Triangle to evaluate.
        ob_manager: Manager with current Order Books.
        input_amount: Initial amount (default: TRADE_AMOUNT from config).

    Returns:
        ArbitrageOpportunity if profitable, None otherwise.
    """
    if input_amount is None:
        input_amount = TRADE_AMOUNT

    # Verify all books are available and valid
    if not ob_manager.has_valid_books(triangle.symbols):
        return None

    # Simulate the 3 legs
    amounts: list[float] = []
    prices: list[float] = []
    current_amount = input_amount

    for leg in triangle.legs:
        book = ob_manager.get_book(leg.symbol)
        if not book or not book.is_valid:
            return None

        amount_out, price_used = _simulate_leg(leg, book, current_amount)
        if amount_out <= 0:
            return None

        amounts.append(amount_out)
        prices.append(price_used)
        current_amount = amount_out

    # The final amount should be back in the base currency
    final_amount = current_amount

    # Profit calculation
    gross_return = final_amount / input_amount
    # Gross profit is the return without considering that we already deducted fees
    # in _simulate_leg, so we recalculate:
    gross_profit_pct = (gross_return / (FEE_MULTIPLIER ** 3) - 1.0)
    net_profit_pct = gross_return - 1.0  # Already includes all 3 fees
    profit_amount = final_amount - input_amount

    # Only return if profitable
    if net_profit_pct < MIN_PROFIT_PCT:
        return None

    opportunity = ArbitrageOpportunity(
        triangle=triangle,
        gross_profit_pct=gross_profit_pct * 100,  # as percentage
        net_profit_pct=net_profit_pct * 100,
        expected_profit_amount=profit_amount,
        input_amount=input_amount,
        intermediate_amounts=tuple(amounts),
        prices_used=tuple(prices),
        detected_at=time.time(),
    )

    logger.info(
        "OPPORTUNITY: %s | Net: %.4f%% | Profit: %.6f %s | "
        "Prices: [%.8f, %.8f, %.8f]",
        triangle.id,
        opportunity.net_profit_pct,
        opportunity.expected_profit_amount,
        triangle.legs[0].quote if triangle.legs[0].side == TradeSide.BUY
        else triangle.legs[0].base,
        *prices,
    )

    return opportunity


class ArbitrageScanner:
    """Continuous scanner for arbitrage opportunities.

    Maintains an inverted index of symbol -> triangles so that
    when an Order Book updates, only the triangles that include
    that symbol are re-evaluated.

    Attributes:
        _triangles: List of all triangles.
        _symbol_to_triangles: Inverted index for fast lookup.
        _ob_manager: Reference to the OrderBookManager.
        _on_opportunity: Callback when an opportunity is detected.
        _eval_count: Evaluation counter for stats.
    """

    def __init__(
        self,
        triangles: list[Triangle],
        ob_manager: OrderBookManager,
        on_opportunity: Optional[callable] = None,
    ):
        self._triangles = triangles
        self._ob_manager = ob_manager
        self._on_opportunity = on_opportunity
        self._eval_count = 0
        self._opportunity_count = 0
        self._last_stats = time.monotonic()

        # Build inverted index: symbol -> [triangles that use it]
        self._symbol_to_triangles: dict[str, list[Triangle]] = {}
        for tri in triangles:
            for leg in tri.legs:
                if leg.symbol not in self._symbol_to_triangles:
                    self._symbol_to_triangles[leg.symbol] = []
                self._symbol_to_triangles[leg.symbol].append(tri)

        unique_symbols = len(self._symbol_to_triangles)
        logger.info(
            "ArbitrageScanner initialized: %d triangles, %d symbols",
            len(triangles),
            unique_symbols,
        )

    async def on_book_update(self, symbol: str):
        """Callback invoked when an Order Book is updated.

        Only evaluates the triangles that include the updated symbol.

        Args:
            symbol: Symbol whose Order Book was updated.
        """
        affected = self._symbol_to_triangles.get(symbol, [])

        for triangle in affected:
            self._eval_count += 1
            opportunity = evaluate_triangle(triangle, self._ob_manager)

            if opportunity:
                self._opportunity_count += 1
                if self._on_opportunity:
                    try:
                        result = self._on_opportunity(opportunity)
                        if asyncio.iscoroutine(result):
                            await result
                    except Exception as e:
                        logger.error("Error in opportunity callback: %s", e)

        # Periodic stats
        now = time.monotonic()
        if now - self._last_stats >= 60.0:
            elapsed = now - self._last_stats
            eval_rate = self._eval_count / elapsed
            logger.info(
                "Scanner stats: %d evaluations (%.0f/s), "
                "%d opportunities detected in last minute",
                self._eval_count,
                eval_rate,
                self._opportunity_count,
            )
            self._eval_count = 0
            self._opportunity_count = 0
            self._last_stats = now


# Required for await in on_book_update
import asyncio
