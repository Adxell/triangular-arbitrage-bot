"""
orderbook_manager.py - Gestión de Order Books en tiempo real vía WebSocket.

Mantiene un cache en memoria de los mejores bid/ask de cada par
usando el stream multiplexado de Binance (@bookTicker).
Esto es más eficiente que suscribirse a Order Books completos
ya que solo necesitamos el mejor nivel para arbitraje.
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
# URLs de WebSocket de Binance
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
    """Gestiona snapshots de Order Books usando WebSocket streams.

    Usa el bookTicker stream de Binance que envía actualizaciones
    cada vez que cambia el mejor bid o ask de un par, lo cual es
    ideal para detección de arbitraje de baja latencia.

    Attributes:
        _books: Cache de OrderBookSnapshot por símbolo.
        _on_update: Callback invocado en cada actualización.
        _ws: Conexión WebSocket activa.
        _running: Flag de estado.
        _reconnect_delay: Delay base para reconexión exponencial.
    """

    def __init__(
        self,
        symbols: set[str],
        on_update: Optional[Callable[[str], None]] = None,
    ):
        """
        Args:
            symbols: Conjunto de símbolos a monitorear (formato CCXT: "ETH/USDT").
            on_update: Callback async que recibe el símbolo actualizado.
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

        # Inicializar snapshots vacíos
        for symbol in symbols:
            self._books[symbol] = OrderBookSnapshot(symbol=symbol)

    def get_book(self, symbol: str) -> Optional[OrderBookSnapshot]:
        """Obtiene el snapshot más reciente de un par.

        Args:
            symbol: Símbolo en formato CCXT (ej. "ETH/USDT").

        Returns:
            OrderBookSnapshot o None si no existe.
        """
        return self._books.get(symbol)

    def has_valid_books(self, symbols: frozenset[str]) -> bool:
        """Verifica si todos los símbolos tienen datos válidos."""
        for sym in symbols:
            book = self._books.get(sym)
            if not book or not book.is_valid:
                return False
        return True

    @property
    def active_books_count(self) -> int:
        """Cuenta de Order Books con datos válidos."""
        return sum(1 for b in self._books.values() if b.is_valid)

    def _ccxt_to_binance_symbol(self, symbol: str) -> str:
        """Convierte símbolo CCXT a formato Binance stream.

        "ETH/USDT" -> "ethusdt"
        """
        return symbol.replace("/", "").lower()

    def _binance_to_ccxt_symbol(self, binance_symbol: str) -> Optional[str]:
        """Intenta mapear un símbolo de Binance stream a CCXT.

        Busca en los símbolos registrados para encontrar la coincidencia.
        """
        target = binance_symbol.upper()
        for ccxt_sym in self._symbols:
            if ccxt_sym.replace("/", "") == target:
                return ccxt_sym
        return None

    async def start(self):
        """Inicia la conexión WebSocket y el loop de recepción."""
        self._running = True
        logger.info(
            "Iniciando OrderBookManager para %d símbolos", len(self._symbols)
        )

        while self._running:
            try:
                await self._connect_and_listen()
            except asyncio.CancelledError:
                logger.info("OrderBookManager cancelado")
                break
            except Exception as e:
                logger.error(
                    "Error en WebSocket: %s. Reconectando en %.1fs...",
                    e,
                    self._reconnect_delay,
                )
                await asyncio.sleep(self._reconnect_delay)
                # Backoff exponencial con tope
                self._reconnect_delay = min(
                    self._reconnect_delay * 2, self._max_reconnect_delay
                )

    async def stop(self):
        """Detiene la conexión WebSocket limpiamente."""
        self._running = False
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()
        logger.info("OrderBookManager detenido")

    async def _connect_and_listen(self):
        """Establece conexión WS y procesa mensajes.

        Usa el endpoint combinado de streams para suscribirse
        a múltiples bookTicker en una sola conexión.
        """
        # Construir lista de streams: symbol@bookTicker
        streams = [
            f"{self._ccxt_to_binance_symbol(s)}@bookTicker"
            for s in self._symbols
        ]

        # Binance permite hasta 1024 streams por conexión
        # Si tenemos más, habría que usar múltiples conexiones
        if len(streams) > 1024:
            logger.warning(
                "Demasiados streams (%d). Limitando a 1024.", len(streams)
            )
            streams = streams[:1024]

        # Construir URL con streams combinados
        streams_param = "/".join(streams)
        url = f"{WS_STREAM_URL}?streams={streams_param}"

        logger.info(
            "Conectando WebSocket a %d streams... (%s)",
            len(streams),
            "testnet" if USE_TESTNET else "producción",
        )

        self._session = aiohttp.ClientSession()
        try:
            async with self._session.ws_connect(
                url,
                heartbeat=20,
                max_msg_size=0,  # sin límite
            ) as ws:
                self._ws = ws
                self._reconnect_delay = 1.0  # Reset en conexión exitosa
                logger.info("WebSocket conectado exitosamente")

                async for msg in ws:
                    if not self._running:
                        break

                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await self._handle_message(msg.data)
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        logger.error("Error WS: %s", ws.exception())
                        break
                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.CLOSED,
                    ):
                        logger.warning("WebSocket cerrado por el servidor")
                        break
        finally:
            if self._session and not self._session.closed:
                await self._session.close()

    async def _handle_message(self, raw: str):
        """Procesa un mensaje bookTicker del stream combinado.

        Formato esperado del stream combinado:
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

            # Stream combinado wrappea en {stream, data}
            data = payload.get("data", payload)
            binance_sym = data.get("s", "")

            ccxt_symbol = self._binance_to_ccxt_symbol(binance_sym)
            if not ccxt_symbol:
                return

            # Actualizar snapshot
            book = self._books.get(ccxt_symbol)
            if book is None:
                return

            book.best_bid = float(data["b"])
            book.best_bid_qty = float(data["B"])
            book.best_ask = float(data["a"])
            book.best_ask_qty = float(data["A"])
            book.timestamp = time.monotonic()

            self._update_count += 1

            # Log de estadísticas periódico
            now = time.monotonic()
            if now - self._last_stats_time >= 30.0:
                rate = self._update_count / (now - self._last_stats_time)
                logger.info(
                    "OrderBook stats: %d actualizaciones (%.0f/s), "
                    "%d/%d books activos",
                    self._update_count,
                    rate,
                    self.active_books_count,
                    len(self._symbols),
                )
                self._update_count = 0
                self._last_stats_time = now

            # Notificar al callback
            if self._on_update:
                # Usar create_task para no bloquear el loop de recepción
                asyncio.get_event_loop().create_task(
                    self._safe_callback(ccxt_symbol)
                )

        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.debug("Error parseando mensaje WS: %s", e)

    async def _safe_callback(self, symbol: str):
        """Ejecuta el callback de forma segura."""
        try:
            result = self._on_update(symbol)
            if asyncio.iscoroutine(result):
                await result
        except Exception as e:
            logger.error("Error en callback on_update: %s", e)
