"""
orderbook_manager.py - Real-time Order Book management via WebSocket.

Maintains an in-memory cache of the best bid/ask for each pair
using the Binance multiplexed stream (@bookTicker).
This is more efficient than subscribing to full Order Books
since we only need the top level for arbitrage.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Callable, Optional

import aiohttp

from config import USE_TESTNET
from models import OrderBookSnapshot

logger = logging.getLogger("arbitrage_bot.orderbook")

# ---------------------------------------------------------------------------
# Binance WebSocket URLs
# ---------------------------------------------------------------------------
WS_BASE_URL = (
    "wss://testnet.binance.vision/ws"
    if USE_TESTNET
    else "wss://stream.binance.com:9443/ws"
)

WS_STREAM_URL = (
    "wss://testnet.binance.vision/stream"
    if USE_TESTNET
    else "wss://stream.binance.com:9443/stream"
)


class OrderBookManager:
    """Manages Order Book snapshots using WebSocket streams.

    Uses the Binance bookTicker stream that sends updates
    whenever the best bid or ask changes for a pair, which is
    ideal for low-latency arbitrage detection.

    Attributes:
        _books: Cache of OrderBookSnapshot per symbol.
        _on_update: Callback invoked on each update.
        _ws: Active WebSocket connection.
        _running: State flag.
        _reconnect_delay: Base delay for exponential reconnection.
    """

    def __init__(
        self,
        symbols: set[str],
        on_update: Optional[Callable[[str], None]] = None,
    ):
        """
        Args:
            symbols: Set of symbols to monitor (CCXT format: "ETH/USDT").
            on_update: Async callback that receives the updated symbol.
        """
        self._symbols = symbols
        self._on_update = on_update
        self._books: dict[str, OrderBookSnapshot] = {}
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._running = False
        self._reconnect_delay = 1.0
        self._max_reconnect_delay = 60.0
        self._update_count = 0
        self._last_stats_time = time.monotonic()

        # Initialize empty snapshots
        for symbol in symbols:
            self._books[symbol] = OrderBookSnapshot(symbol=symbol)

    def get_book(self, symbol: str) -> Optional[OrderBookSnapshot]:
        """Get the most recent snapshot for a pair.

        Args:
            symbol: Symbol in CCXT format (e.g. "ETH/USDT").

        Returns:
            OrderBookSnapshot or None if not found.
        """
        return self._books.get(symbol)

    def has_valid_books(self, symbols: frozenset[str]) -> bool:
        """Check if all symbols have valid data."""
        for sym in symbols:
            book = self._books.get(sym)
            if not book or not book.is_valid:
                return False
        return True

    @property
    def active_books_count(self) -> int:
        """Count of Order Books with valid data."""
        return sum(1 for b in self._books.values() if b.is_valid)

    def _ccxt_to_binance_symbol(self, symbol: str) -> str:
        """Convert CCXT symbol to Binance stream format.

        "ETH/USDT" -> "ethusdt"
        """
        return symbol.replace("/", "").lower()

    def _binance_to_ccxt_symbol(self, binance_symbol: str) -> Optional[str]:
        """Attempt to map a Binance stream symbol to CCXT format.

        Searches registered symbols for a match.
        """
        target = binance_symbol.upper()
        for ccxt_sym in self._symbols:
            if ccxt_sym.replace("/", "") == target:
                return ccxt_sym
        return None

    async def start(self):
        """Start the WebSocket connection and receive loop."""
        self._running = True
        logger.info(
            "Starting OrderBookManager for %d symbols", len(self._symbols)
        )

        while self._running:
            try:
                await self._connect_and_listen()
            except asyncio.CancelledError:
                logger.info("OrderBookManager cancelled")
                break
            except Exception as e:
                logger.error(
                    "WebSocket error: %s. Reconnecting in %.1fs...",
                    e,
                    self._reconnect_delay,
                )
                await asyncio.sleep(self._reconnect_delay)
                # Exponential backoff with cap
                self._reconnect_delay = min(
                    self._reconnect_delay * 2, self._max_reconnect_delay
                )

    async def stop(self):
        """Stop the WebSocket connection gracefully."""
        self._running = False
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()
        logger.info("OrderBookManager stopped")

    async def _connect_and_listen(self):
        """Establish WS connection and process messages.

        Uses the combined streams endpoint to subscribe
        to multiple bookTickers in a single connection.
        """
        # Build stream list: symbol@bookTicker
        streams = [
            f"{self._ccxt_to_binance_symbol(s)}@bookTicker"
            for s in self._symbols
        ]

        # Binance allows up to 1024 streams per connection
        # If we have more, we'd need multiple connections
        if len(streams) > 1024:
            logger.warning(
                "Too many streams (%d). Limiting to 1024.", len(streams)
            )
            streams = streams[:1024]

        # Build URL with combined streams
        streams_param = "/".join(streams)
        url = f"{WS_STREAM_URL}?streams={streams_param}"

        logger.info(
            "Connecting WebSocket to %d streams... (%s)",
            len(streams),
            "testnet" if USE_TESTNET else "production",
        )

        self._session = aiohttp.ClientSession()
        try:
            async with self._session.ws_connect(
                url,
                heartbeat=20,
                max_msg_size=0,  # no limit
            ) as ws:
                self._ws = ws
                self._reconnect_delay = 1.0  # Reset on successful connection
                logger.info("WebSocket connected successfully")

                async for msg in ws:
                    if not self._running:
                        break

                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._handle_message(msg.data)
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        logger.error("WS error: %s", ws.exception())
                        break
                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.CLOSED,
                    ):
                        logger.warning("WebSocket closed by server")
                        break
        finally:
            if self._session and not self._session.closed:
                await self._session.close()

    async def _handle_message(self, raw: str):
        """Process a bookTicker message from the combined stream.

        Expected combined stream format:
        {
            "stream": "ethusdt@bookTicker",
            "data": {
                "u": 12345,        # Order book update ID
                "s": "ETHUSDT",    # Symbol
                "b": "3500.00",    # Best bid price
                "B": "1.234",      # Best bid qty
                "a": "3500.50",    # Best ask price
                "A": "0.567"       # Best ask qty
            }
        }
        """
        try:
            payload = json.loads(raw)

            # Combined stream wraps in {stream, data}
            data = payload.get("data", payload)
            binance_sym = data.get("s", "")

            ccxt_symbol = self._binance_to_ccxt_symbol(binance_sym)
            if not ccxt_symbol:
                return

            # Update snapshot
            book = self._books.get(ccxt_symbol)
            if book is None:
                return

            book.best_bid = float(data["b"])
            book.best_bid_qty = float(data["B"])
            book.best_ask = float(data["a"])
            book.best_ask_qty = float(data["A"])
            book.timestamp = time.monotonic()

            self._update_count += 1

            # Periodic stats log
            now = time.monotonic()
            if now - self._last_stats_time >= 30.0:
                rate = self._update_count / (now - self._last_stats_time)
                logger.info(
                    "OrderBook stats: %d updates (%.0f/s), "
                    "%d/%d active books",
                    self._update_count,
                    rate,
                    self.active_books_count,
                    len(self._symbols),
                )
                self._update_count = 0
                self._last_stats_time = now

            # Notify callback
            if self._on_update:
                # Use create_task to avoid blocking the receive loop
                asyncio.get_event_loop().create_task(
                    self._safe_callback(ccxt_symbol)
                )

        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.debug("Error parsing WS message: %s", e)

    async def _safe_callback(self, symbol: str):
        """Execute the callback safely."""
        try:
            result = self._on_update(symbol)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            logger.error("Error in on_update callback: %s", e)
