# 🔺 Bot de Arbitraje Triangular para Binance

Bot de trading algorítmico que detecta y ejecuta oportunidades de arbitraje triangular
en Binance usando precios en tiempo real vía WebSockets.

## Arquitectura

```
triangular-arbitrage-bot/
├── .env.example          # Plantilla de variables de entorno
├── requirements.txt      # Dependencias Python
├── config.py             # Configuración centralizada
├── models.py             # Dataclasses y tipos
├── triangle_finder.py    # Descubrimiento de triángulos válidos
├── orderbook_manager.py  # WebSocket manager para Order Books
├── arbitrage_engine.py   # Motor de cálculo de arbitraje
├── trade_executor.py     # Ejecución de órdenes en Binance
├── main.py               # Punto de entrada y orquestador
└── logs/                 # Archivos de log
```

## Flujo de Operación

1. **Inicialización**: Carga pares de trading de Binance y descubre todos los triángulos válidos
2. **Streaming**: Se suscribe a Order Books en tiempo real vía WebSocket multiplexado
3. **Detección**: Calcula spreads en cada actualización de precio usando bid/ask reales
4. **Validación**: Verifica ganancia > MIN_PROFIT después de comisiones (3 trades × 0.1%)
5. **Ejecución**: Lanza 3 órdenes MARKET secuenciales lo más rápido posible
6. **Logging**: Registra cada oportunidad, ejecución, error y latencia

## Setup

```bash
# 1. Crear entorno virtual
python -m venv venv
source venv/bin/activate  # Linux/Mac
# venv\Scripts\activate   # Windows

# 2. Instalar dependencias
pip install -r requirements.txt

# 3. Configurar API Keys
cp .env.example .env
# Editar .env con tus API keys de Binance Testnet

# 4. Ejecutar
python main.py
```

## Configuración

Editar `.env` para ajustar:
- `MIN_PROFIT_PERCENTAGE`: Ganancia mínima para ejecutar (default: 0.2%)
- `TRADE_AMOUNT_USDT`: Capital por operación (default: 100 USDT)
- `USE_BNB_FEE`: Usar BNB para pagar comisiones reducidas (default: false)
- `USE_TESTNET`: Conectar a Testnet (default: true)

## ⚠️ Disclaimer

Este bot es un proyecto educativo. El trading de criptomonedas conlleva riesgo significativo.
Úsalo bajo tu propia responsabilidad. Siempre prueba primero en Testnet.
