"""Prediction-market trading fees.

Kalshi: ceil(rate * C * P * (1 - P)) to the cent, per order.
  Taker rate 0.07. Makers pay nothing on `quadratic` and 0.0175 on `quadratic_with_maker_fees`.

Polymarket (2026 schedule): C * theta * P * (1 - P) for takers; 0% for makers.
  `polymarket_005` (theta=0.05: sports, finance, tech, elections, 5m/15m crypto, general),
  `polymarket_001` (theta=0.01: economics, weather, culture, other crypto),
  `polymarket_free` (theta=0.00: fee-free markets).
"""
import math

TAKER_RATE = 0.07
MAKER_RATE_WITH_MAKER_FEES = 0.0175

POLYMARKET_TAKER_RATES = {
    "polymarket_005": 0.05,
    "polymarket_001": 0.01,
    "polymarket_free": 0.0,
}


def order_fee(price: float, contracts: float, *, taker: bool, fee_type: str = "quadratic") -> float:
    p = min(0.99, max(0.01, float(price)))
    if fee_type in POLYMARKET_TAKER_RATES:
        if not taker:
            return 0.0
        rate = POLYMARKET_TAKER_RATES[fee_type]
        raw = rate * float(contracts) * p * (1.0 - p)
        return round(raw, 4) if raw > 0 else 0.0
    if taker:
        rate = TAKER_RATE
    elif fee_type == "quadratic_with_maker_fees":
        rate = MAKER_RATE_WITH_MAKER_FEES
    else:
        return 0.0
    raw = rate * float(contracts) * p * (1.0 - p)
    return math.ceil(round(raw * 100, 6)) / 100.0 if raw > 0 else 0.0
