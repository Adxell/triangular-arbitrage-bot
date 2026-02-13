"""
arbitrage_engine.py - Motor de cálculo de arbitraje triangular.

Evalúa en tiempo real si un triángulo presenta una oportunidad
rentable después de considerar comisiones, usando precios reales
de bid/ask del Order Book (no el último precio cruzado).

Lógica clave:
- Para COMPRAR un par (BUY): usamos el precio ASK (lo que alguien pide)
- Para VENDER un par (SELL): usamos el precio BID (lo que alguien ofrece)
- Cada paso aplica la comisión de Binance (0.1% o 0.075% con BNB)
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

# Fee multiplicador: lo que recibes después de pagar comisión
# Si fee es 0.1% (0.001), recibes 99.9% (0.999) de cada trade
FEE_MULTIPLIER = 1.0 - FEE_PCT


def _get_price_for_leg(
    leg: TriangleLeg,
    book: OrderBookSnapshot,
) -> float:
    """Obtiene el precio relevante para un leg según su dirección.

    - BUY: Usamos el ASK price (precio al que podemos comprar).
    - SELL: Usamos el BID price (precio al que podemos vender).

    Returns:
        El precio a usar para el cálculo, o 0 si no es válido.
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
    """Simula la ejecución de un leg y retorna el monto resultante.

    Para BUY (ej. comprar ETH con USDT en ETHUSDT):
        - Tenemos `amount_in` unidades de quote (USDT)
        - Compramos a precio ASK
        - Recibimos: (amount_in / ask_price) * fee_multiplier en base (ETH)

    Para SELL (ej. vender ETH por BTC en ETHBTC):
        - Tenemos `amount_in` unidades de base (ETH)
        - Vendemos a precio BID
        - Recibimos: (amount_in * bid_price) * fee_multiplier en quote (BTC)

    Returns:
        Tupla (amount_out, price_used).
    """
    price = _get_price_for_leg(leg, book)
    if price <= 0:
        return 0.0, 0.0

    if leg.side == TradeSide.BUY:
        # Compramos base con quote
        amount_out = (amount_in / price) * FEE_MULTIPLIER
    else:
        # Vendemos base por quote
        amount_out = (amount_in * price) * FEE_MULTIPLIER

    return amount_out, price


def evaluate_triangle(
    triangle: Triangle,
    ob_manager: OrderBookManager,
    input_amount: Optional[float] = None,
) -> Optional[ArbitrageOpportunity]:
    """Evalúa si un triángulo tiene una oportunidad de arbitraje rentable.

    Simula el recorrido completo:
    1. BASE -> Coin A (leg 1)
    2. Coin A -> Coin B (leg 2)
    3. Coin B -> BASE (leg 3)

    Calcula la ganancia neta después de 3 comisiones y compara
    contra MIN_PROFIT_PCT.

    Args:
        triangle: Triángulo a evaluar.
        ob_manager: Manager con los Order Books actuales.
        input_amount: Monto inicial (default: TRADE_AMOUNT de config).

    Returns:
        ArbitrageOpportunity si es rentable, None si no.
    """
    if input_amount is None:
        input_amount = TRADE_AMOUNT

    # Verificar que todos los books están disponibles y válidos
    if not ob_manager.has_valid_books(triangle.symbols):
        return None

    # Simular los 3 legs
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

    # El monto final debería estar de vuelta en la moneda base
    final_amount = current_amount

    # Cálculo de ganancias
    gross_return = final_amount / input_amount
    # La ganancia bruta es el retorno sin considerar que ya descontamos fees
    # en _simulate_leg, así que recalculamos:
    gross_profit_pct = (gross_return / (FEE_MULTIPLIER ** 3) - 1.0)
    net_profit_pct = gross_return - 1.0  # Ya incluye los 3 fees
    profit_amount = final_amount - input_amount

    # Solo retornar si es rentable
    if net_profit_pct < MIN_PROFIT_PCT:
        return None

    opportunity = ArbitrageOpportunity(
        triangle=triangle,
        gross_profit_pct=gross_profit_pct * 100,  # como porcentaje
        net_profit_pct=net_profit_pct * 100,
        expected_profit_amount=profit_amount,
        input_amount=input_amount,
        intermediate_amounts=tuple(amounts),
        prices_used=tuple(prices),
        detected_at=time.time(),
    )

    logger.info(
        "🔺 OPORTUNIDAD: %s | Neto: %.4f%% | Ganancia: %.6f %s | "
        "Precios: [%.8f, %.8f, %.8f]",
        triangle.id,
        opportunity.net_profit_pct,
        opportunity.expected_profit_amount,
        triangle.legs[0].quote if triangle.legs[0].side == TradeSide.BUY
        else triangle.legs[0].base,
        *prices,
    )

    return opportunity


class ArbitrageScanner:
    """Escáner continuo de oportunidades de arbitraje.

    Mantiene un índice invertido de símbolo -> triángulos para
    que cuando se actualice un Order Book, solo se re-evalúen
    los triángulos que incluyen ese símbolo.

    Attributes:
        _triangles: Lista de todos los triángulos.
        _symbol_to_triangles: Índice invertido para lookup rápido.
        _ob_manager: Referencia al OrderBookManager.
        _on_opportunity: Callback cuando se detecta oportunidad.
        _eval_count: Contador de evaluaciones para stats.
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

        # Construir índice invertido: símbolo -> [triángulos que lo usan]
        self._symbol_to_triangles: dict[str, list[Triangle]] = {}
        for tri in triangles:
            for leg in tri.legs:
                if leg.symbol not in self._symbol_to_triangles:
                    self._symbol_to_triangles[leg.symbol] = []
                self._symbol_to_triangles[leg.symbol].append(tri)

        unique_symbols = len(self._symbol_to_triangles)
        logger.info(
            "ArbitrageScanner inicializado: %d triángulos, %d símbolos",
            len(triangles),
            unique_symbols,
        )

    async def on_book_update(self, symbol: str):
        """Callback invocado cuando se actualiza un Order Book.

        Solo evalúa los triángulos que incluyen el símbolo actualizado.

        Args:
            symbol: Símbolo cuyo Order Book se actualizó.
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
                        logger.error("Error en callback de oportunidad: %s", e)

        # Stats periódicas
        now = time.monotonic()
        if now - self._last_stats >= 60.0:
            elapsed = now - self._last_stats
            eval_rate = self._eval_count / elapsed
            logger.info(
                "Scanner stats: %d evaluaciones (%.0f/s), "
                "%d oportunidades detectadas en último minuto",
                self._eval_count,
                eval_rate,
                self._opportunity_count,
            )
            self._eval_count = 0
            self._opportunity_count = 0
            self._last_stats = now


# Necesario para el await en on_book_update
import asyncio
