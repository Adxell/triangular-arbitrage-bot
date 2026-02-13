"""
triangle_finder.py - Descubrimiento de triángulos válidos de arbitraje.

Carga todos los pares de trading activos en Binance y construye
los triángulos posibles que empiezan y terminan en la moneda base
(ej. USDT -> A -> B -> USDT).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from itertools import product as cartesian_product

import ccxt.async_support as ccxt

from config import BASE_CURRENCY, MAX_TRIANGLES, USE_TESTNET
from models import Triangle, TriangleLeg, TradeSide

logger = logging.getLogger("arbitrage_bot.finder")


async def load_markets(exchange: ccxt.binance) -> dict:
    """Carga y retorna los mercados activos de Binance.

    Returns:
        Diccionario de mercados indexado por símbolo.
    """
    markets = await exchange.load_markets()
    logger.info("Mercados cargados: %d pares totales", len(markets))
    return markets


def _build_currency_graph(markets: dict) -> dict[str, set[str]]:
    """Construye un grafo de adyacencia moneda -> {monedas conectadas}.

    Solo incluye pares spot activos con suficiente liquidez.
    """
    graph: dict[str, set[str]] = defaultdict(set)

    for symbol, market in markets.items():
        # Solo mercados spot activos
        if market.get("type") != "spot" or not market.get("active", False):
            continue
        # Ignorar pares apalancados o de futuros
        if any(x in symbol for x in ("UP/", "DOWN/", "BULL/", "BEAR/")):
            continue

        base = market["base"]
        quote = market["quote"]
        graph[base].add(quote)
        graph[quote].add(base)

    return graph


def _determine_leg(
    from_currency: str,
    to_currency: str,
    markets: dict,
) -> TriangleLeg | None:
    """Determina el TriangleLeg necesario para ir de una moneda a otra.

    Si existe el par FROM/TO -> comprar (buy).
    Si existe el par TO/FROM -> vender (sell).

    Returns:
        TriangleLeg o None si no existe un par directo.
    """
    # Intentar par directo: to_currency es base, from_currency es quote
    # Comprar to_currency con from_currency -> BUY to_currency/from_currency
    buy_symbol = f"{to_currency}/{from_currency}"
    if buy_symbol in markets and markets[buy_symbol].get("active", False):
        return TriangleLeg(
            symbol=buy_symbol,
            side=TradeSide.BUY,
            base=to_currency,
            quote=from_currency,
        )

    # Intentar par inverso: from_currency es base, to_currency es quote
    # Vender from_currency por to_currency -> SELL from_currency/to_currency
    sell_symbol = f"{from_currency}/{to_currency}"
    if sell_symbol in markets and markets[sell_symbol].get("active", False):
        return TriangleLeg(
            symbol=sell_symbol,
            side=TradeSide.SELL,
            base=from_currency,
            quote=to_currency,
        )

    return None


def find_triangles(markets: dict) -> list[Triangle]:
    """Encuentra todos los triángulos válidos de arbitraje.

    Busca caminos: BASE -> A -> B -> BASE donde existen los 3 pares
    necesarios para completar el ciclo.

    Args:
        markets: Diccionario de mercados de Binance.

    Returns:
        Lista de Triangle válidos, limitada a MAX_TRIANGLES.
    """
    graph = _build_currency_graph(markets)
    base = BASE_CURRENCY

    if base not in graph:
        logger.error("Moneda base %s no encontrada en los mercados", base)
        return []

    # Monedas directamente conectadas a la base
    base_neighbors = graph[base]
    triangles: list[Triangle] = []
    seen_combos: set[frozenset[str]] = set()

    for coin_a in base_neighbors:
        for coin_b in graph[coin_a]:
            # Evitar ciclos triviales y duplicados
            if coin_b == base or coin_b == coin_a:
                continue
            if coin_b not in base_neighbors:
                continue

            # Evitar triángulos duplicados (A-B es lo mismo que B-A)
            combo = frozenset((coin_a, coin_b))
            if combo in seen_combos:
                continue
            seen_combos.add(combo)

            # Intentar construir el triángulo: BASE -> A -> B -> BASE
            leg1 = _determine_leg(base, coin_a, markets)
            leg2 = _determine_leg(coin_a, coin_b, markets)
            leg3 = _determine_leg(coin_b, base, markets)

            if leg1 and leg2 and leg3:
                tri_id = f"{base}>{coin_a}>{coin_b}>{base}"
                symbols = frozenset((leg1.symbol, leg2.symbol, leg3.symbol))
                triangles.append(
                    Triangle(
                        id=tri_id,
                        legs=(leg1, leg2, leg3),
                        symbols=symbols,
                    )
                )

            # También intentar la dirección inversa: BASE -> B -> A -> BASE
            leg1_rev = _determine_leg(base, coin_b, markets)
            leg2_rev = _determine_leg(coin_b, coin_a, markets)
            leg3_rev = _determine_leg(coin_a, base, markets)

            if leg1_rev and leg2_rev and leg3_rev:
                tri_id_rev = f"{base}>{coin_b}>{coin_a}>{base}"
                symbols_rev = frozenset(
                    (leg1_rev.symbol, leg2_rev.symbol, leg3_rev.symbol)
                )
                # Solo agregar si es un set de símbolos diferente
                if symbols_rev != (symbols if leg1 and leg2 and leg3 else frozenset()):
                    triangles.append(
                        Triangle(
                            id=tri_id_rev,
                            legs=(leg1_rev, leg2_rev, leg3_rev),
                            symbols=symbols_rev,
                        )
                    )

    # Limitar cantidad si está configurado
    if MAX_TRIANGLES > 0 and len(triangles) > MAX_TRIANGLES:
        logger.info(
            "Limitando de %d a %d triángulos (MAX_TRIANGLES)",
            len(triangles),
            MAX_TRIANGLES,
        )
        triangles = triangles[:MAX_TRIANGLES]

    logger.info(
        "Triángulos descubiertos: %d (moneda base: %s)",
        len(triangles),
        base,
    )

    # Log de muestra
    for tri in triangles[:5]:
        legs_desc = " -> ".join(
            f"{l.symbol}({'BUY' if l.side == TradeSide.BUY else 'SELL'})"
            for l in tri.legs
        )
        logger.debug("  %s: %s", tri.id, legs_desc)

    return triangles


def get_all_symbols(triangles: list[Triangle]) -> set[str]:
    """Extrae todos los símbolos únicos de una lista de triángulos.

    Útil para saber a cuántos Order Books suscribirse.
    """
    symbols: set[str] = set()
    for tri in triangles:
        for leg in tri.legs:
            symbols.add(leg.symbol)
    logger.info("Símbolos únicos a monitorear: %d", len(symbols))
    return symbols
