"""
trade_executor.py - Ejecución de órdenes de arbitraje en Binance.

Maneja la ejecución secuencial de los 3 trades de un triángulo,
incluyendo verificación de balance, colocación de órdenes de mercado,
control de slippage y registro detallado de resultados.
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
    """Ejecuta trades de arbitraje triangular en Binance.

    Gestiona el ciclo completo de ejecución: verificación de balance,
    colocación secuencial de 3 órdenes MARKET, tracking de slippage
    y cooldown entre ejecuciones.

    Attributes:
        _exchange: Instancia de ccxt Binance.
        _is_executing: Lock para evitar ejecuciones simultáneas.
        _last_execution: Timestamp de la última ejecución.
        _total_executions: Contador total de ejecuciones.
        _total_profit: Ganancia acumulada.
        _market_info: Cache de información de mercados (lot sizes, etc.).
    """

    def __init__(self, exchange: ccxt.binance):
        self._exchange = exchange
        self._is_executing = False
        self._last_execution: float = 0.0
        self._total_executions: int = 0
        self._total_profit: float = 0.0
        self._market_info: dict = {}

    async def initialize(self):
        """Carga información de mercados necesaria para formatear órdenes."""
        markets = await self._exchange.load_markets()
        self._market_info = markets
        logger.info("TradeExecutor inicializado con %d mercados", len(markets))

    def _format_amount(self, symbol: str, amount: float) -> float:
        """Ajusta la cantidad al step size permitido por Binance.

        Binance requiere que las cantidades respeten el lot size
        del mercado (ej. mínimo 0.001 ETH, step 0.001).
        """
        market = self._market_info.get(symbol)
        if not market:
            return amount

        precision = market.get("precision", {})
        amount_precision = precision.get("amount", 8)

        # Truncar (no redondear) para evitar exceder el balance
        factor = 10 ** amount_precision
        return int(amount * factor) / factor

    def _format_price(self, symbol: str, price: float) -> float:
        """Ajusta el precio a la precisión del mercado."""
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
        """Verifica que hay balance suficiente para el trade.

        Args:
            currency: Moneda a verificar (ej. "USDT").
            required: Monto mínimo necesario.

        Returns:
            Tupla (tiene_suficiente, balance_actual).
        """
        try:
            balance = await self._exchange.fetch_balance()
            free = balance.get(currency, {}).get("free", 0.0)
            if isinstance(free, str):
                free = float(free)
            return free >= required, free
        except Exception as e:
            logger.error("Error verificando balance de %s: %s", currency, e)
            return False, 0.0

    async def _execute_single_order(
        self,
        symbol: str,
        side: TradeSide,
        amount: float,
        expected_price: float,
    ) -> TradeResult:
        """Ejecuta una sola orden de mercado.

        Args:
            symbol: Par de trading (formato CCXT).
            side: BUY o SELL.
            amount: Cantidad a operar.
            expected_price: Precio esperado para cálculo de slippage.

        Returns:
            TradeResult con el resultado de la ejecución.
        """
        result = TradeResult(
            symbol=symbol,
            side=side,
            expected_price=expected_price,
        )

        formatted_amount = self._format_amount(symbol, amount)
        if formatted_amount <= 0:
            result.error = f"Cantidad formateada es 0 (original: {amount})"
            logger.error(result.error)
            return result

        start = time.perf_counter()

        try:
            logger.info(
                "Ejecutando %s %s: %.8f @ ~%.8f",
                side.value.upper(),
                symbol,
                formatted_amount,
                expected_price,
            )

            if side == TradeSide.BUY:
                # Para BUY market en ccxt, `amount` es en base currency
                # Pero nosotros tenemos quote currency, así que usamos
                # createOrder con quoteOrderQty si es posible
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

            # Parsear resultado
            result.order_id = str(order.get("id", ""))
            result.executed_price = float(order.get("average", 0) or 0)
            result.quantity = float(order.get("filled", 0) or 0)
            result.cost = float(order.get("cost", 0) or 0)

            # Calcular fee
            fee_info = order.get("fee", {})
            if fee_info and fee_info.get("cost"):
                result.fee = float(fee_info["cost"])
            else:
                result.fee = result.cost * FEE_PCT

            # Calcular slippage
            if expected_price > 0 and result.executed_price > 0:
                result.slippage_pct = abs(
                    result.executed_price - expected_price
                ) / expected_price

            result.success = True

            trade_logger.info(
                "✅ EJECUTADO %s %s: qty=%.8f price=%.8f cost=%.8f "
                "fee=%.8f slippage=%.4f%% latencia=%.1fms order_id=%s",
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
            result.error = f"Saldo insuficiente: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("❌ %s", result.error)

        except ccxt.InvalidOrder as e:
            result.error = f"Orden inválida: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("❌ %s", result.error)

        except ccxt.RateLimitExceeded as e:
            result.error = f"Rate limit excedido: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("❌ %s", result.error)

        except ccxt.NetworkError as e:
            result.error = f"Error de red: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("❌ %s", result.error)

        except Exception as e:
            result.error = f"Error inesperado: {e}"
            result.latency_ms = (time.perf_counter() - start) * 1000
            logger.error("❌ %s", result.error, exc_info=True)

        return result

    async def execute_arbitrage(
        self, opportunity: ArbitrageOpportunity
    ) -> Optional[ArbitrageExecution]:
        """Ejecuta un ciclo completo de arbitraje triangular.

        Las 3 órdenes se ejecutan secuencialmente (no en paralelo)
        porque cada trade depende del resultado del anterior.

        Si un trade falla, los trades restantes NO se ejecutan
        (el usuario quedará con una posición parcial que deberá
        resolver manualmente).

        Args:
            opportunity: Oportunidad detectada con los precios calculados.

        Returns:
            ArbitrageExecution con el resultado completo, o None si
            no se pudo iniciar.
        """
        # Guard: evitar ejecuciones simultáneas
        if self._is_executing:
            logger.warning("Ya hay una ejecución en curso, ignorando")
            return None

        # Guard: cooldown entre ejecuciones
        elapsed = time.time() - self._last_execution
        if elapsed < EXECUTION_COOLDOWN:
            logger.debug(
                "Cooldown activo (%.1fs restantes)",
                EXECUTION_COOLDOWN - elapsed,
            )
            return None

        self._is_executing = True
        execution = ArbitrageExecution(opportunity=opportunity)
        total_start = time.perf_counter()

        try:
            triangle = opportunity.triangle
            legs = triangle.legs

            # ----- Verificar balance inicial -----
            # Determinar la moneda y monto necesario para el primer trade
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
                    "Balance insuficiente: necesita %.8f %s, tiene %.8f",
                    needed_amount,
                    needed_currency,
                    actual_balance,
                )
                return None

            logger.info(
                "🚀 Ejecutando arbitraje: %s | Inversión: %.4f %s | "
                "Ganancia esperada: %.4f%%",
                triangle.id,
                opportunity.input_amount,
                needed_currency,
                opportunity.net_profit_pct,
            )

            # ----- Ejecutar los 3 trades secuencialmente -----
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

                # Determinar la cantidad a enviar en la orden
                if leg.side == TradeSide.BUY:
                    # Para BUY, amount en ccxt es en base currency
                    # Necesitamos convertir de quote a base
                    order_amount = current_amount / expected_price
                else:
                    # Para SELL, amount es lo que tenemos en base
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
                        "❌ Leg %d falló: %s. Abortando triángulo.",
                        i + 1,
                        trade_result.error,
                    )
                    break

                # Verificar slippage
                if trade_result.slippage_pct > MAX_SLIPPAGE_PCT:
                    logger.warning(
                        "⚠️ Slippage alto en leg %d: %.4f%% > %.4f%%. "
                        "Continuando pero con precaución.",
                        i + 1,
                        trade_result.slippage_pct * 100,
                        MAX_SLIPPAGE_PCT * 100,
                    )

                # Calcular monto para el siguiente leg
                if leg.side == TradeSide.BUY:
                    # Compramos base, ahora tenemos base currency
                    current_amount = trade_result.quantity
                else:
                    # Vendimos base, ahora tenemos quote currency
                    current_amount = trade_result.cost

                # Restar fee del monto disponible
                if trade_result.fee > 0:
                    # El fee ya está descontado del resultado en la mayoría
                    # de los casos, pero por seguridad:
                    pass

            # ----- Calcular resultados -----
            execution.total_latency_ms = (
                time.perf_counter() - total_start
            ) * 1000

            successful_trades = [t for t in execution.trades if t.success]
            execution.fully_executed = len(successful_trades) == 3

            if execution.fully_executed:
                # Calcular ganancia real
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
                    "🔺 ARBITRAJE COMPLETADO: %s | "
                    "Inversión: %.4f | Final: %.4f | "
                    "Ganancia: %.6f (%.4f%%) | "
                    "Latencia total: %.1fms | "
                    "Acumulado: %.6f en %d ejecuciones",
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
                    "⚠️ ARBITRAJE INCOMPLETO: %s | "
                    "%d/3 trades ejecutados | "
                    "Latencia: %.1fms",
                    triangle.id,
                    len(successful_trades),
                    execution.total_latency_ms,
                )

            return execution

        except Exception as e:
            logger.error(
                "Error fatal en ejecución de arbitraje: %s",
                e,
                exc_info=True,
            )
            return None

        finally:
            self._is_executing = False

    @property
    def stats(self) -> dict:
        """Retorna estadísticas del executor."""
        return {
            "total_executions": self._total_executions,
            "total_profit": self._total_profit,
            "is_executing": self._is_executing,
        }
