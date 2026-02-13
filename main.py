"""
main.py - Punto de entrada y orquestador del bot de arbitraje triangular.

Flujo principal:
1. Inicializar exchange (Binance Testnet o Producción)
2. Descubrir triángulos válidos
3. Iniciar streams de Order Book vía WebSocket
4. Escanear oportunidades en cada actualización
5. Ejecutar trades cuando se detecta oportunidad rentable

Uso:
    python main.py
    python main.py --dry-run       # Solo detectar, no ejecutar
    python main.py --scan-only     # Solo mostrar triángulos encontrados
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
    """Crea y configura la instancia de Binance (Testnet o Producción)."""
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
        # Alternativa: usar sandbox mode de ccxt
        options["sandbox"] = True

    exchange = ccxt.binance(options)

    env_label = "🧪 TESTNET" if USE_TESTNET else "🔴 PRODUCCIÓN"
    logger.info("Exchange creado: Binance %s", env_label)

    return exchange


async def scan_only_mode(exchange: ccxt.binance):
    """Modo scan-only: muestra los triángulos encontrados y sale."""
    logger.info("=== Modo SCAN ONLY ===")

    markets = await load_markets(exchange)
    triangles = find_triangles(markets)

    print(f"\n{'='*70}")
    print(f"  Triángulos de arbitraje encontrados: {len(triangles)}")
    print(f"  Moneda base: {BASE_CURRENCY}")
    print(f"{'='*70}\n")

    for i, tri in enumerate(triangles, 1):
        legs_str = " -> ".join(
            f"{leg.symbol} ({leg.side.value.upper()})"
            for leg in tri.legs
        )
        print(f"  {i:3d}. {tri.id}")
        print(f"       {legs_str}")

    symbols = get_all_symbols(triangles)
    print(f"\n  Símbolos únicos: {len(symbols)}")
    print(f"{'='*70}\n")


class ArbitrageBot:
    """Orquestador principal del bot de arbitraje.

    Coordina todos los componentes: exchange, order books,
    scanner de arbitraje y executor de trades.
    """

    def __init__(self, dry_run: bool = False):
        """
        Args:
            dry_run: Si True, detecta pero no ejecuta trades.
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
        """Inicia el bot completo."""
        self._start_time = time.time()
        self._running = True

        logger.info("=" * 60)
        logger.info("  🔺 Bot de Arbitraje Triangular - Binance")
        logger.info("=" * 60)
        logger.info("  Entorno:         %s", "Testnet" if USE_TESTNET else "PRODUCCIÓN")
        logger.info("  Moneda base:     %s", BASE_CURRENCY)
        logger.info("  Monto por trade: %.2f %s", TRADE_AMOUNT, BASE_CURRENCY)
        logger.info("  Fee por trade:   %.3f%%", FEE_PCT * 100)
        logger.info("  Min profit:      %.3f%%", MIN_PROFIT_PCT * 100)
        logger.info("  Modo dry-run:    %s", "SÍ" if self._dry_run else "NO")
        logger.info("=" * 60)

        try:
            # 1. Crear exchange
            self._exchange = create_exchange()

            # 2. Cargar mercados y encontrar triángulos
            logger.info("Cargando mercados de Binance...")
            markets = await load_markets(self._exchange)

            logger.info("Buscando triángulos de arbitraje...")
            triangles = find_triangles(markets)

            if not triangles:
                logger.error(
                    "No se encontraron triángulos válidos para %s",
                    BASE_CURRENCY,
                )
                return

            # 3. Obtener símbolos únicos
            all_symbols = get_all_symbols(triangles)

            # 4. Inicializar executor
            self._executor = TradeExecutor(self._exchange)
            await self._executor.initialize()

            # 5. Inicializar Order Book Manager
            # El callback del scanner se conecta al OB manager
            self._scanner = ArbitrageScanner(
                triangles=triangles,
                ob_manager=None,  # Se asigna después
                on_opportunity=self._on_opportunity,
            )

            self._ob_manager = OrderBookManager(
                symbols=all_symbols,
                on_update=self._scanner.on_book_update,
            )

            # Ahora conectar el scanner al OB manager
            self._scanner._ob_manager = self._ob_manager

            # 6. Iniciar streaming de Order Books
            logger.info("Iniciando streams de Order Book...")
            await self._ob_manager.start()

        except asyncio.CancelledError:
            logger.info("Bot cancelado")
        except KeyboardInterrupt:
            logger.info("Bot interrumpido por el usuario")
        except Exception as e:
            logger.error("Error fatal: %s", e, exc_info=True)
        finally:
            await self.stop()

    async def stop(self):
        """Detiene el bot limpiamente."""
        self._running = False
        logger.info("Deteniendo bot...")

        if self._ob_manager:
            await self._ob_manager.stop()

        if self._exchange:
            await self._exchange.close()

        elapsed = time.time() - self._start_time if self._start_time else 0
        stats = self._executor.stats if self._executor else {}

        logger.info("=" * 60)
        logger.info("  📊 Resumen de sesión")
        logger.info("  Tiempo activo:          %.1f minutos", elapsed / 60)
        logger.info(
            "  Oportunidades detectadas: %d", self._opportunities_detected
        )
        logger.info(
            "  Trades ejecutados:       %d", stats.get("total_executions", 0)
        )
        logger.info(
            "  Ganancia acumulada:      %.6f %s",
            stats.get("total_profit", 0),
            BASE_CURRENCY,
        )
        logger.info("=" * 60)

    async def _on_opportunity(self, opportunity: ArbitrageOpportunity):
        """Callback cuando el scanner detecta una oportunidad.

        En modo dry-run solo registra. En modo real, ejecuta.
        """
        self._opportunities_detected += 1

        if self._dry_run:
            logger.info(
                "🏷️  [DRY RUN] Oportunidad #%d: %s | "
                "Ganancia neta: %.4f%% (%.6f %s)",
                self._opportunities_detected,
                opportunity.triangle.id,
                opportunity.net_profit_pct,
                opportunity.expected_profit_amount,
                BASE_CURRENCY,
            )
            return

        # Modo real: ejecutar
        logger.info(
            "💰 Intentando ejecutar oportunidad #%d: %s",
            self._opportunities_detected,
            opportunity.triangle.id,
        )

        execution = await self._executor.execute_arbitrage(opportunity)

        if execution and execution.fully_executed:
            logger.info(
                "✅ Ejecución exitosa: ganancia real %.6f %s (%.4f%%)",
                execution.actual_profit_amount,
                BASE_CURRENCY,
                execution.actual_profit_pct,
            )
        elif execution:
            logger.warning("⚠️ Ejecución parcial - revisar posiciones manualmente")


def parse_args() -> argparse.Namespace:
    """Parsea argumentos de línea de comando."""
    parser = argparse.ArgumentParser(
        description="Bot de Arbitraje Triangular para Binance",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Detectar oportunidades sin ejecutar trades",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="Solo mostrar triángulos encontrados y salir",
    )
    return parser.parse_args()


async def main():
    """Función principal async."""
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

    # Manejar señales de terminación
    loop = asyncio.get_event_loop()

    def signal_handler():
        logger.info("Señal de terminación recibida")
        asyncio.ensure_future(bot.stop())

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, signal_handler)
        except NotImplementedError:
            # Windows no soporta add_signal_handler
            pass

    await bot.start()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBot detenido por el usuario.")
        sys.exit(0)
