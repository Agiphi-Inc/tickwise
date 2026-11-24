"""Kalshi trading fees (fee schedule: ceil(rate * C * P * (1 - P)) to the cent, per order).

Taker rate 0.07. Makers pay nothing on series with fee type `quadratic` and 0.0175 on
`quadratic_with_maker_fees`. The series' fee type comes from Kalshi's /series endpoint.
"""
import math

TAKER_RATE = 0.07
MAKER_RATE_WITH_MAKER_FEES = 0.0175


def order_fee(price: float, contracts: float, *, taker: bool, fee_type: str = "quadratic") -> float:
    if taker:
        rate = TAKER_RATE
    elif fee_type == "quadratic_with_maker_fees":
        rate = MAKER_RATE_WITH_MAKER_FEES
    else:
        return 0.0
    p = min(0.99, max(0.01, float(price)))
    raw = rate * float(contracts) * p * (1.0 - p)
    return math.ceil(round(raw * 100, 6)) / 100.0 if raw > 0 else 0.0
