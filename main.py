"""
main.py - Entry point and orchestrator for the triangular arbitrage bot.

Main flow:
1. Initialize exchange (Binance Testnet or Production)
2. Discover valid triangles
3. Start Order Book streams via WebSocket
4. Scan for opportunities on each update
5. Execute trades when a profitable opportunity is detected

Usage:
    python main.py
    python main.py --dry-run       # Detect only, do not execute
    python main.py --scan-only     # Only show discovered triangles
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import time

import ccxt.async_support as ccxt

from config import (
    BINANCE_API_KEY,
    BINANCE_API_SECRET,
    BASE_CURRENCY,
    FEE_PCT,
    MIN_PROFIT_PCT,
    TRADE_AMOUNT,
    USE_TESTNET,
    setup_logging,
)
from models import ArbitrageOpportunity
from triangle_finder import find_triangles, get_all_symbols, load_markets
from orderbook_manager import OrderBookManager
from arbitrage_engine import ArbitrageScanner
from trade_executor import TradeExecutor

logger: logging.Logger = None  # type: ignore


def create_exchange() -> ccxt.binance:
    """Create and configure the Binance instance (Testnet or Production)."""
    options = {
        "apiKey": BINANCE_API_KEY,
        "secret": BINANCE_API_SECRET,
        "enableRateLimit": True,
        "options": {
            "defaultType": "spot",
            "adjustForTimeDifference": True,
        },
    }

    if USE_TESTNET:
        options["urls"] = {
            "api": {
                "public": "https://testnet.binance.vision/api",
                "private": "https://testnet.binance.vision/api",
            },
        }
        # Alternative: use ccxt sandbox mode
        options["sandbox"] = True

    exchange = ccxt.binance(options)

    env_label = "TESTNET" if USE_TESTNET else "PRODUCTION"
    logger.info("Exchange created: Binance %s", env_label)

    return exchange


async def scan_only_mode(exchange: ccxt.binance):
    """Scan-only mode: display discovered triangles and exit."""
    logger.info("=== SCAN ONLY Mode ===")

    markets = await load_markets(exchange)
    triangles = find_triangles(markets)

    print(f"\n{'='*70}")
    print(f"  Arbitrage triangles found: {len(triangles)}")
    print(f"  Base currency: {BASE_CURRENCY}")
    print(f"{'='*70}\n")

    for i, tri in enumerate(triangles, 1):
        legs_str = " -> ".join(
            f"{leg.symbol} ({leg.side.value.upper()})"
            for leg in tri.legs
        )
        print(f"  {i:3d}. {tri.id}")
        print(f"       {legs_str}")

    symbols = get_all_symbols(triangles)
    print(f"\n  Unique symbols: {len(symbols)}")
    print(f"{'='*70}\n")


class ArbitrageBot:
    """Main orchestrator for the arbitrage bot.

    Coordinates all components: exchange, order books,
    arbitrage scanner, and trade executor.
    """

    def __init__(self, dry_run: bool = False):
        """
        Args:
            dry_run: If True, detect but do not execute trades.
        """
        self._dry_run = dry_run
        self._exchange: ccxt.binance = None  # type: ignore
        self._ob_manager: OrderBookManager = None  # type: ignore
        self._scanner: ArbitrageScanner = None  # type: ignore
        self._executor: TradeExecutor = None  # type: ignore
        self._running = False
        self._opportunities_detected = 0
        self._start_time: float = 0

    async def start(self):
        """Start the full bot."""
        self._start_time = time.time()
        self._running = True

        logger.info("=" * 60)
        logger.info("  Triangular Arbitrage Bot - Binance")
        logger.info("=" * 60)
        logger.info("  Environment:     %s", "Testnet" if USE_TESTNET else "PRODUCTION")
        logger.info("  Base currency:   %s", BASE_CURRENCY)
        logger.info("  Amount per trade:%.2f %s", TRADE_AMOUNT, BASE_CURRENCY)
        logger.info("  Fee per trade:   %.3f%%", FEE_PCT * 100)
        logger.info("  Min profit:      %.3f%%", MIN_PROFIT_PCT * 100)
        logger.info("  Dry-run mode:    %s", "YES" if self._dry_run else "NO")
        logger.info("=" * 60)

        try:
            # 1. Create exchange
            self._exchange = create_exchange()

            # 2. Load markets and find triangles
            logger.info("Loading Binance markets...")
            markets = await load_markets(self._exchange)

            logger.info("Searching for arbitrage triangles...")
            triangles = find_triangles(markets)

            if not triangles:
                logger.error(
                    "No valid triangles found for %s",
                    BASE_CURRENCY,
                )
                return

            # 3. Get unique symbols
            all_symbols = get_all_symbols(triangles)

            # 4. Initialize executor
            self._executor = TradeExecutor(self._exchange)
            await self._executor.initialize()

            # 5. Initialize Order Book Manager
            # The scanner callback is connected to the OB manager
            self._scanner = ArbitrageScanner(
                triangles=triangles,
                ob_manager=None,  # Assigned afterwards
                on_opportunity=self._on_opportunity,
            )

            self._ob_manager = OrderBookManager(
                symbols=all_symbols,
                on_update=self._scanner.on_book_update,
            )

            # Now connect the scanner to the OB manager
            self._scanner._ob_manager = self._ob_manager

            # 6. Start Order Book streaming
            logger.info("Starting Order Book streams...")
            await self._ob_manager.start()

        except asyncio.CancelledError:
            logger.info("Bot cancelled")
        except KeyboardInterrupt:
            logger.info("Bot interrupted by user")
        except Exception as e:
            logger.error("Fatal error: %s", e, exc_info=True)
        finally:
            await self.stop()

    async def stop(self):
        """Stop the bot gracefully."""
        self._running = False
        logger.info("Stopping bot...")

        if self._ob_manager:
            await self._ob_manager.stop()

        if self._exchange:
            await self._exchange.close()

        elapsed = time.time() - self._start_time if self._start_time else 0
        stats = self._executor.stats if self._executor else {}

        logger.info("=" * 60)
        logger.info("  Session Summary")
        logger.info("  Uptime:                 %.1f minutes", elapsed / 60)
        logger.info(
            "  Opportunities detected: %d", self._opportunities_detected
        )
        logger.info(
            "  Trades executed:        %d", stats.get("total_executions", 0)
        )
        logger.info(
            "  Accumulated profit:     %.6f %s",
            stats.get("total_profit", 0),
            BASE_CURRENCY,
        )
        logger.info("=" * 60)

    async def _on_opportunity(self, opportunity: ArbitrageOpportunity):
        """Callback when the scanner detects an opportunity.

        In dry-run mode it only logs. In live mode, it executes.
        """
        self._opportunities_detected += 1

        if self._dry_run:
            logger.info(
                "[DRY RUN] Opportunity #%d: %s | "
                "Net profit: %.4f%% (%.6f %s)",
                self._opportunities_detected,
                opportunity.triangle.id,
                opportunity.net_profit_pct,
                opportunity.expected_profit_amount,
                BASE_CURRENCY,
            )
            return

        # Live mode: execute
        logger.info(
            "Attempting to execute opportunity #%d: %s",
            self._opportunities_detected,
            opportunity.triangle.id,
        )

        execution = await self._executor.execute_arbitrage(opportunity)

        if execution and execution.fully_executed:
            logger.info(
                "Execution successful: actual profit %.6f %s (%.4f%%)",
                execution.actual_profit_amount,
                BASE_CURRENCY,
                execution.actual_profit_pct,
            )
        elif execution:
            logger.warning("Partial execution - check positions manually")


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Triangular Arbitrage Bot for Binance",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Detect opportunities without executing trades",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="Only show discovered triangles and exit",
    )
    return parser.parse_args()


async def main():
    """Main async function."""
    global logger
    logger = setup_logging()

    args = parse_args()

    if args.scan_only:
        exchange = create_exchange()
        try:
            await scan_only_mode(exchange)
        finally:
            await exchange.close()
        return

    bot = ArbitrageBot(dry_run=args.dry_run)

    # Handle termination signals
    loop = asyncio.get_event_loop()

    def signal_handler():
        logger.info("Termination signal received")
        asyncio.ensure_future(bot.stop())

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, signal_handler)
        except NotImplementedError:
            # Windows does not support add_signal_handler
            pass

    await bot.start()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBot stopped by user.")
        sys.exit(0)
