"""
triangle_finder.py - Discovery of valid arbitrage triangles.

Loads all active trading pairs on Binance and builds
the possible triangles that start and end with the base currency
(e.g. USDT -> A -> B -> USDT).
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
    """Load and return the active Binance markets.

    Returns:
        Dictionary of markets indexed by symbol.
    """
    markets = await exchange.load_markets()
    logger.info("Markets loaded: %d total pairs", len(markets))
    return markets


def _build_currency_graph(markets: dict) -> dict[str, set[str]]:
    """Build an adjacency graph: currency -> {connected currencies}.

    Only includes active spot pairs with sufficient liquidity.
    """
    graph: dict[str, set[str]] = defaultdict(set)

    for symbol, market in markets.items():
        if market.get("type") != "spot" or not market.get("active", False):
            continue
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
    """Determine the TriangleLeg needed to go from one currency to another.

    If the pair FROM/TO exists -> buy.
    If the pair TO/FROM exists -> sell.

    Returns:
        TriangleLeg or None if no direct pair exists.
    """
    buy_symbol = f"{to_currency}/{from_currency}"
    if buy_symbol in markets and markets[buy_symbol].get("active", False):
        return TriangleLeg(
            symbol=buy_symbol,
            side=TradeSide.BUY,
            base=to_currency,
            quote=from_currency,
        )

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
    """Find all valid arbitrage triangles.

    Searches for paths: BASE -> A -> B -> BASE where the 3 pairs
    needed to complete the cycle exist.

    Args:
        markets: Binance markets dictionary.

    Returns:
        List of valid Triangles, limited to MAX_TRIANGLES.
    """
    graph = _build_currency_graph(markets)
    base = BASE_CURRENCY

    if base not in graph:
        logger.error("Base currency %s not found in markets", base)
        return []

    # Currencies directly connected to the base
    base_neighbors = graph[base]
    triangles: list[Triangle] = []
    seen_combos: set[frozenset[str]] = set()

    for coin_a in base_neighbors:
        for coin_b in graph[coin_a]:
            # Avoid trivial cycles and duplicates
            if coin_b == base or coin_b == coin_a:
                continue
            if coin_b not in base_neighbors:
                continue

            # Avoid duplicate triangles (A-B is the same as B-A)
            combo = frozenset((coin_a, coin_b))
            if combo in seen_combos:
                continue
            seen_combos.add(combo)

            # Try to build the triangle: BASE -> A -> B -> BASE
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

            # Also try the reverse direction: BASE -> B -> A -> BASE
            leg1_rev = _determine_leg(base, coin_b, markets)
            leg2_rev = _determine_leg(coin_b, coin_a, markets)
            leg3_rev = _determine_leg(coin_a, base, markets)

            if leg1_rev and leg2_rev and leg3_rev:
                tri_id_rev = f"{base}>{coin_b}>{coin_a}>{base}"
                symbols_rev = frozenset(
                    (leg1_rev.symbol, leg2_rev.symbol, leg3_rev.symbol)
                )
                # Only add if it's a different set of symbols
                if symbols_rev != (symbols if leg1 and leg2 and leg3 else frozenset()):
                    triangles.append(
                        Triangle(
                            id=tri_id_rev,
                            legs=(leg1_rev, leg2_rev, leg3_rev),
                            symbols=symbols_rev,
                        )
                    )

    # Limit count if configured
    if MAX_TRIANGLES > 0 and len(triangles) > MAX_TRIANGLES:
        logger.info(
            "Limiting from %d to %d triangles (MAX_TRIANGLES)",
            len(triangles),
            MAX_TRIANGLES,
        )
        triangles = triangles[:MAX_TRIANGLES]

    logger.info(
        "Triangles discovered: %d (base currency: %s)",
        len(triangles),
        base,
    )

    # Sample log
    for tri in triangles[:5]:
        legs_desc = " -> ".join(
            f"{l.symbol}({'BUY' if l.side == TradeSide.BUY else 'SELL'})"
            for l in tri.legs
        )
        logger.debug("  %s: %s", tri.id, legs_desc)

    return triangles


def get_all_symbols(triangles: list[Triangle]) -> set[str]:
    """Extract all unique symbols from a list of triangles.

    Useful to know how many Order Books to subscribe to.
    """
    symbols: set[str] = set()
    for tri in triangles:
        for leg in tri.legs:
            symbols.add(leg.symbol)
    logger.info("Unique symbols to monitor: %d", len(symbols))
    return symbols
