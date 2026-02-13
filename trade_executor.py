"""
trade_executor.py - Arbitrage order execution on Binance.

Handles the sequential execution of the 3 trades in a triangle,
including balance verification, market order placement,
slippage control, and detailed result logging.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Optional

import ccxt.async_support as ccxt

from config import (
    EXECUTION_COOLDOWN,
    FEE_PCT,
    MAX_SLIPPAGE_PCT,
    TRADE_AMOUNT,
    USE_TESTNET,
)
from models import (
    ArbitrageExecution,
    ArbitrageOpportunity,
    TradeResult,
    TradeSide,
)

logger = logging.getLogger("arbitrage_bot.executor")
trade_logger = logging.getLogger("arbitrage_bot.trades")


class TradeExecutor:
    """Executes triangular arbitrage trades on Binance.

    Manages the full execution cycle: balance verification,
    sequential placement of 3 MARKET orders, slippage tracking,
    and cooldown between executions.

    Attributes:
        _exchange: ccxt Binance instance.
        _is_executing: Lock to prevent simultaneous executions.
        _last_execution: Timestamp of the last execution.
        _total_executions: Total execution counter.
        _total_profit: Accumulated profit.
        _market_info: Cache of market information (lot sizes, etc.).
    """

    def __init__(self, exchange: ccxt.binance):
        self._exchange = exchange
        self._is_executing = False
        self._last_execution: float = 0.0
        self._total_executions: int = 0
        self._total_profit: float = 0.0
        self._market_info: dict = {}

    async def initialize(self):
        """Load market information needed to format orders."""
        markets = await self._exchange.load_markets()
        self._market_info = markets
        logger.info("TradeExecutor initialized with %d markets", len(markets))

    def _format_amount(self, symbol: str, amount: float) -> float:
        """Adjust the quantity to the step size allowed by Binance.

        Binance requires quantities to respect the market lot size
        (e.g. minimum 0.001 ETH, step 0.001).
        """
        market = self._market_info.get(symbol)
        if not market:
            return amount

        precision = market.get("precision", {})
        amount_precision = precision.get("amount", 8)

        # Truncate (don't round) to avoid exceeding balance
        factor = 10 ** amount_precision
        return int(amount * factor) / factor

    def _format_price(self, symbol: str, price: float) -> float:
        """Adjust the price to market precision."""
        market = self._market_info.get(symbol)
        if not market:
            return price

        precision = market.get("precision", {})
        price_precision = precision.get("price", 8)

        factor = 10 ** price_precision
        return int(price * factor) / factor

    async def _check_balance(
        self, currency: str, required: float
    ) -> tuple[bool, float]:
        """Verify there is sufficient balance for the trade.

        Args:
            currency: Currency to check (e.g. "USDT").
            required: Minimum amount needed.

        Returns:
            Tuple (has_enough, actual_balance).
        """
        try:
            balance = await self._exchange.fetch_balance()
            free = balance.get(currency, {}).get("free", 0.0)
            if isinstance(free, str):
                free = float(free)
            return free >= required, free
        except Exception as e:
            logger.error("Error checking %s balance: %s", currency, e)
            return False, 0.0

    async def _execute_single_order(
        self,
        symbol: str,
        side: TradeSide,
        amount: float,
        expected_price: float,
    ) -> TradeResult:
        """Execute a single market order.

        Args:
            symbol: Trading pair (CCXT format).
            side: BUY or SELL.
            amount: Quantity to trade.
            expected_price: Expected price for slippage calculation.

        Returns:
            TradeResult with the execution result.
        """
        result = TradeResult(
            symbol=symbol,
            side=side,
            expected_price=expected_price,
        )

        formatted_amount = self._format_amount(symbol, amount)
        if formatted_amount <= 0:
            result.error = f"Formatted amount is 0 (original: {amount})"
            logger.error(result.error)
            return result

        start = time.perf_counter()

        try:
            logger.info(
                "Executing %s %s: %.8f @ ~%.8f",
                side.value.upper(),
                symbol,
                formatted_amount,
                expected_price,
            )

            if side == TradeSide.BUY:
                # For BUY market in ccxt, `amount` is in base currency
                # But we have quote currency, so we use
                # createOrder with quoteOrderQty if possible
                order = await self._exchange.create_order(
                    symbol=symbol,
                    type="market",
                    side="buy",
                    amount=formatted_amount,
                )
            else:
                order = await self._exchange.create_order(
                    symbol=symbol,
                    type="market",
                    side="sell",
                    amount=formatted_amount,
                )

            elapsed_ms = (time.perf_counter() - start) * 1000
            result.latency_ms = elapsed_ms

            # Parse result
            result.order_id = str(order.get("id", ""))
            result.executed_price = float(order.get("average", 0) or 0)
            result.quantity = float(order.get("filled", 0) or 0)
            result.cost = float(order.get("cost", 0) or 0)

            # Calculate fee
            fee_info = order.get("fee", {})
            if fee_info and fee_info.get("cost"):
                result.fee = float(fee_info["cost"])
            else:
                result.fee = result.cost * FEE_PCT

            # Calculate slippage
            if expected_price > 0 and result.executed_price > 0:
                result.slippage_pct = abs(
                    result.executed_price - expected_price
                ) / expected_price

            result.success = True

            trade_logger.info(
                "EXECUTED %s %s: qty=%.8f price=%.8f cost=%.8f "
                "fee=%.8f slippage=%.4f%% latency=%.1fms order_id=%s",
                side.value.upper(),
                symbol,
                result.quantity,
                result.executed_price,
                result.cost,
                result.fee,
                result.slippage_pct * 100,
                result.latency_ms,
                result.order_id,
            )

        except ccxt.InsufficientFunds as e:
            result.error = f"Insufficient funds: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("%s", result.error)

        except ccxt.InvalidOrder as e:
            result.error = f"Invalid order: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("%s", result.error)

        except ccxt.RateLimitExceeded as e:
            result.error = f"Rate limit exceeded: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("%s", result.error)

        except ccxt.NetworkError as e:
            result.error = f"Network error: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("%s", result.error)

        except Exception as e:
            result.error = f"Unexpected error: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("%s", result.error, exc_info=True)

        return result

    async def execute_arbitrage(
        self, opportunity: ArbitrageOpportunity
    ) -> Optional[ArbitrageExecution]:
        """Execute a full triangular arbitrage cycle.

        The 3 orders are executed sequentially (not in parallel)
        because each trade depends on the result of the previous one.

        If a trade fails, the remaining trades are NOT executed
        (the user will be left with a partial position that must
        be resolved manually).

        Args:
            opportunity: Detected opportunity with calculated prices.

        Returns:
            ArbitrageExecution with the complete result, or None if
            it could not be started.
        """
        # Guard: prevent simultaneous executions
        if self._is_executing:
            logger.warning("An execution is already in progress, skipping")
            return None

        # Guard: cooldown between executions
        elapsed = time.time() - self._last_execution
        if elapsed < EXECUTION_COOLDOWN:
            logger.debug(
                "Cooldown active (%.1fs remaining)",
                EXECUTION_COOLDOWN - elapsed,
            )
            return None

        self._is_executing = True
        execution = ArbitrageExecution(opportunity=opportunity)
        total_start = time.perf_counter()

        try:
            triangle = opportunity.triangle
            legs = triangle.legs

            # ----- Check initial balance -----
            # Determine the currency and amount needed for the first trade
            first_leg = legs[0]
            if first_leg.side == TradeSide.BUY:
                needed_currency = first_leg.quote
                needed_amount = opportunity.input_amount
            else:
                needed_currency = first_leg.base
                needed_amount = opportunity.input_amount

            has_balance, actual_balance = await self._check_balance(
                needed_currency, needed_amount
            )

            if not has_balance:
                logger.warning(
                    "Insufficient balance: needs %.8f %s, has %.8f",
                    needed_amount,
                    needed_currency,
                    actual_balance,
                )
                return None

            logger.info(
                "Executing arbitrage: %s | Investment: %.4f %s | "
                "Expected profit: %.4f%%",
                triangle.id,
                opportunity.input_amount,
                needed_currency,
                opportunity.net_profit_pct,
            )

            # ----- Execute the 3 trades sequentially -----
            current_amount = opportunity.input_amount

            for i, (leg, expected_price) in enumerate(
                zip(legs, opportunity.prices_used)
            ):
                logger.info(
                    "--- Leg %d/3: %s %s (amount: %.8f) ---",
                    i + 1,
                    leg.side.value.upper(),
                    leg.symbol,
                    current_amount,
                )

                # Determine the amount to send in the order
                if leg.side == TradeSide.BUY:
                    # For BUY, amount in ccxt is in base currency
                    # Need to convert from quote to base
                    order_amount = current_amount / expected_price
                else:
                    # For SELL, amount is what we have in base
                    order_amount = current_amount

                trade_result = await self._execute_single_order(
                    symbol=leg.symbol,
                    side=leg.side,
                    amount=order_amount,
                    expected_price=expected_price,
                )
                execution.trades.append(trade_result)

                if not trade_result.success:
                    logger.error(
                        "Leg %d failed: %s. Aborting triangle.",
                        i + 1,
                        trade_result.error,
                    )
                    break

                # Check slippage
                if trade_result.slippage_pct > MAX_SLIPPAGE_PCT:
                    logger.warning(
                        "High slippage on leg %d: %.4f%% > %.4f%%. "
                        "Continuing but with caution.",
                        i + 1,
                        trade_result.slippage_pct * 100,
                        MAX_SLIPPAGE_PCT * 100,
                    )

                # Calculate amount for the next leg
                if leg.side == TradeSide.BUY:
                    # Bought base, now we have base currency
                    current_amount = trade_result.quantity
                else:
                    # Sold base, now we have quote currency
                    current_amount = trade_result.cost

                # Subtract fee from available amount
                if trade_result.fee > 0:
                    # The fee is already deducted from the result in most
                    # cases, but for safety:
                    pass

            # ----- Calculate results -----
            execution.total_latency_ms = (
                time.perf_counter() - total_start
            ) * 1000

            successful_trades = [t for t in execution.trades if t.success]
            execution.fully_executed = len(successful_trades) == 3

            if execution.fully_executed:
                # Calculate actual profit
                final_amount = current_amount
                execution.actual_profit_amount = (
                    final_amount - opportunity.input_amount
                )
                execution.actual_profit_pct = (
                    execution.actual_profit_amount / opportunity.input_amount
                ) * 100

                self._total_executions += 1
                self._total_profit += execution.actual_profit_amount
                self._last_execution = time.time()

                trade_logger.info(
                    "ARBITRAGE COMPLETED: %s | "
                    "Investment: %.4f | Final: %.4f | "
                    "Profit: %.6f (%.4f%%) | "
                    "Total latency: %.1fms | "
                    "Accumulated: %.6f in %d executions",
                    triangle.id,
                    opportunity.input_amount,
                    final_amount,
                    execution.actual_profit_amount,
                    execution.actual_profit_pct,
                    execution.total_latency_ms,
                    self._total_profit,
                    self._total_executions,
                )
            else:
                trade_logger.warning(
                    "INCOMPLETE ARBITRAGE: %s | "
                    "%d/3 trades executed | "
                    "Latency: %.1fms",
                    triangle.id,
                    len(successful_trades),
                    execution.total_latency_ms,
                )

            return execution

        except Exception as e:
            logger.error(
                "Fatal error in arbitrage execution: %s",
                e,
                exc_info=True,
            )
            return None

        finally:
            self._is_executing = False

    @property
    def stats(self) -> dict:
        """Return executor statistics."""
        return {
            "total_executions": self._total_executions,
            "total_profit": self._total_profit,
            "is_executing": self._is_executing,
        }
