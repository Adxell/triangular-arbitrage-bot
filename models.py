"""
models.py - Dataclasses y tipos usados por todo el sistema.

Define las estructuras de datos para triángulos de arbitraje,
snapshots de Order Book, oportunidades detectadas y resultados
de ejecución.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class TradeSide(str, Enum):
    """Dirección de un trade dentro del triángulo."""
    BUY = "buy"
    SELL = "sell"


@dataclass(frozen=True, slots=True)
class TriangleLeg:
    """Un paso (leg) dentro de un triángulo de arbitraje.

    Attributes:
        symbol: Par de trading en Binance (ej. "ETHUSDT").
        side: Si debemos comprar o vender este par.
        base: Moneda base del par (ej. "ETH").
        quote: Moneda cotizada del par (ej. "USDT").
    """
    symbol: str
    side: TradeSide
    base: str
    quote: str


@dataclass(frozen=True, slots=True)
class Triangle:
    """Triángulo completo de 3 pares para arbitraje.

    Ejemplo: USDT -> ETH (comprar ETHUSDT) -> BTC (vender ETHBTC) -> USDT (vender BTCUSDT)

    Attributes:
        id: Identificador legible (ej. "USDT>ETH>BTC>USDT").
        legs: Tupla de exactamente 3 TriangleLeg.
        symbols: Set de los 3 símbolos involucrados (para lookup rápido).
    """
    id: str
    legs: tuple[TriangleLeg, TriangleLeg, TriangleLeg]
    symbols: frozenset[str]


@dataclass(slots=True)
class OrderBookSnapshot:
    """Snapshot del libro de órdenes para un par.

    Almacena el mejor bid y ask con sus cantidades
    para cálculos de arbitraje.

    Attributes:
        symbol: Par de trading.
        best_bid: Mejor precio de compra (lo que alguien paga).
        best_bid_qty: Cantidad disponible al mejor bid.
        best_ask: Mejor precio de venta (lo que alguien pide).
        best_ask_qty: Cantidad disponible al mejor ask.
        timestamp: Momento de la última actualización (monotónico).
    """
    symbol: str
    best_bid: float = 0.0
    best_bid_qty: float = 0.0
    best_ask: float = 0.0
    best_ask_qty: float = 0.0
    timestamp: float = field(default_factory=time.monotonic)

    @property
    def is_valid(self) -> bool:
        """Verifica que el snapshot tiene datos utilizables."""
        return (
            self.best_bid > 0
            and self.best_ask > 0
            and self.best_bid < self.best_ask
            and self.best_bid_qty > 0
            and self.best_ask_qty > 0
        )

    @property
    def spread_pct(self) -> float:
        """Spread del par como porcentaje."""
        if self.best_bid <= 0:
            return float("inf")
        return (self.best_ask - self.best_bid) / self.best_bid


@dataclass(slots=True)
class ArbitrageOpportunity:
    """Oportunidad de arbitraje detectada.

    Attributes:
        triangle: El triángulo involucrado.
        gross_profit_pct: Ganancia bruta antes de comisiones (%).
        net_profit_pct: Ganancia neta después de comisiones (%).
        expected_profit_amount: Ganancia esperada en moneda base.
        input_amount: Monto inicial en moneda base.
        intermediate_amounts: Montos esperados en cada paso.
        prices_used: Precios bid/ask usados para el cálculo.
        detected_at: Timestamp de detección.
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
    """Resultado de la ejecución de un leg del triángulo.

    Attributes:
        symbol: Par ejecutado.
        side: Compra o venta.
        expected_price: Precio esperado al momento de la señal.
        executed_price: Precio real de ejecución.
        quantity: Cantidad ejecutada.
        cost: Costo total (precio × cantidad).
        fee: Comisión pagada.
        slippage_pct: Slippage real vs. esperado.
        order_id: ID de la orden en Binance.
        latency_ms: Tiempo de ejecución en milisegundos.
        success: Si la orden se ejecutó correctamente.
        error: Mensaje de error si falló.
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
    """Resultado completo de la ejecución de un triángulo.

    Attributes:
        opportunity: La oportunidad que originó la ejecución.
        trades: Resultados de los 3 trades.
        total_latency_ms: Latencia total de las 3 órdenes.
        actual_profit_pct: Ganancia real obtenida.
        actual_profit_amount: Ganancia real en moneda base.
        fully_executed: Si los 3 trades se completaron.
    """
    opportunity: ArbitrageOpportunity
    trades: list[TradeResult] = field(default_factory=list)
    total_latency_ms: float = 0.0
    actual_profit_pct: float = 0.0
    actual_profit_amount: float = 0.0
    fully_executed: bool = False
